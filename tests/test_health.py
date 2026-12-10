import asyncio
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.methods import GetMe, GetUpdates
from sqlalchemy import event
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.config import Settings
from app.health import DB_STALE_AFTER, WORKER_FAILURE_THRESHOLD, initialize_database, probe_database
from app.miniapp import create_web_app
from app.overload import OverloadProtection
from app.persistence.database import Database
from app.shutdown import ShutdownBudget
from app.telemetry import Telemetry
from app.telegram.party_notices import party_notifications
from app.telegram.polling import (
    STARTUP_ATTEMPTS,
    STARTUP_MAX_DELAY,
    WorkerStopped,
    profile_alerts,
    record_polling_request,
    retry_startup,
    stop_telegram,
    supervise_workers,
)


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(.01)


async def read_json(client, path, status):
    async with client.get(path) as response:
        assert response.status == status
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json()


def started_worker(health, name, **options):
    worker = health.register(name, **options)
    worker.running = True
    worker.succeeded()
    return worker


async def test_health_endpoints_and_metrics_use_the_same_cached_snapshot():
    telemetry = Telemetry()
    health = telemetry.health
    clock = health.clock = Clock()
    async with TestClient(TestServer(telemetry.metrics_app())) as client:
        assert await read_json(client, "/health/live", 200) == {"live": True}
        assert await read_json(client, "/health/ready", 503) == {
            "ready": False, "phase": "starting", "database": False, "polling": False, "workers": {},
            "worker_consecutive_failures": {},
        }
        health.phase = "running"
        database = started_worker(health, "database_probe")
        started_worker(health, "telegram_polling")
        profile = started_worker(health, "profile_alerts")
        with profile.iteration():
            clock.now += .5
        profile.failed()
        assert (await read_json(client, "/health/ready", 200))["workers"] == {
            "database_probe": True, "telegram_polling": True, "profile_alerts": True,
        }
        sample = telemetry.registry.get_sample_value
        assert sample("alttab_ready") == sample("alttab_db_up") == 1
        labels = {"worker": "profile_alerts"}
        assert sample("alttab_worker_up", labels) == 1
        assert sample("alttab_worker_failures_total", labels) == 1
        assert sample("alttab_worker_consecutive_failures", labels) == 1
        assert sample("alttab_worker_last_success_timestamp_seconds", labels) > 0
        assert sample("alttab_worker_iteration_duration_seconds_sum", labels) == .5
        for _ in range(WORKER_FAILURE_THRESHOLD - 1):
            profile.failed()
        failing = await read_json(client, "/health/ready", 503)
        assert failing["workers"]["profile_alerts"] and failing["database"]
        assert failing["worker_consecutive_failures"]["profile_alerts"] == WORKER_FAILURE_THRESHOLD
        assert sample("alttab_worker_up", labels) == 1
        profile.succeeded()
        assert (await read_json(client, "/health/ready", 200))["worker_consecutive_failures"]["profile_alerts"] == 0
        assert sample("alttab_worker_consecutive_failures", labels) == 0
        assert sample("alttab_worker_failures_total", labels) == WORKER_FAILURE_THRESHOLD
        clock.now += DB_STALE_AFTER
        stale = await read_json(client, "/health/ready", 503)
        assert stale["workers"]["database_probe"] and not stale["database"]
        assert sample("alttab_worker_heartbeat_age_seconds", labels) == DB_STALE_AFTER
        assert sample("alttab_ready") == sample("alttab_db_up") == 0
        database.succeeded()
        assert (await read_json(client, "/health/ready", 200))["ready"]
        health.stop()
        assert (await read_json(client, "/health/ready", 503))["phase"] == "stopping"
        assert (await read_json(client, "/health/live", 200))["live"]


async def test_health_routes_are_private_and_can_be_disabled(monkeypatch):
    telemetry = Telemetry()
    async with TestClient(TestServer(create_web_app(telemetry=telemetry))) as public:
        for path in ("/health/live", "/health/ready", "/metrics"):
            async with public.get(path) as response:
                assert response.status == 404

    def forbidden(*args, **kwargs):
        pytest.fail("No listener should be created when METRICS_PORT=0")

    monkeypatch.setattr("app.telemetry.web.TCPSite", forbidden)
    async with telemetry.serve(0):
        assert telemetry.health.phase == "starting"


async def test_probe_database_recovers_after_connection_failure_with_busy_application_pool(postgres_url, monkeypatch):
    settings = Settings(_env_file=None, postgres_pool_size=1, postgres_max_overflow=0)
    db = Database(postgres_url, settings=settings)
    engine = db.health_engine()
    monkeypatch.setattr(db, "health_engine", lambda: engine)
    refused = True
    queries = []

    @event.listens_for(engine.sync_engine, "do_connect")
    def connect(*_):
        if refused:
            raise ConnectionRefusedError("postgresql://private-user:private-password@private-host/private-schema")

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def query(_conn, _cursor, statement, *_):
        queries.append(statement)

    telemetry = Telemetry()
    health = telemetry.health
    health.phase = "running"
    worker = started_worker(health, "database_probe")
    started_worker(health, "telegram_polling")
    async with TestClient(TestServer(telemetry.metrics_app())) as client:
        try:
            async with db.engine.connect():
                task = asyncio.create_task(probe_database(db, worker, interval=.05, timeout=1))
                try:
                    await until(lambda: worker.failures > 0)
                    for _ in range(3):
                        payload = await read_json(client, "/health/ready", 503)
                        assert not payload["database"] and "private" not in str(payload)
                        assert await read_json(client, "/health/live", 200) == {"live": True}
                        async with client.get("/metrics") as response:
                            assert "private" not in await response.text()
                    assert not queries and db.pool_snapshot()["checked_out"] == 1
                    refused = False
                    await until(lambda: worker.last_result is True)
                    assert (await read_json(client, "/health/ready", 200))["database"]
                    assert queries and set(queries) == {"SELECT 1"}
                    assert db.pool_snapshot()["checked_out"] == 1
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
        finally:
            await db.engine.dispose()


async def test_database_probe_timeout_releases_connection_before_retry():
    attempts, active = 0, 0
    disposed = False

    @asynccontextmanager
    async def connect():
        nonlocal active, attempts
        attempts += 1
        active += 1
        assert active == 1

        async def execute(_):
            if attempts == 1:
                await asyncio.Future()

        try:
            yield SimpleNamespace(execute=execute)
        finally:
            active -= 1

    async def dispose():
        nonlocal disposed
        disposed = True

    engine = SimpleNamespace(connect=connect, dispose=dispose)
    worker = Telemetry().health.register("database_probe")
    task = asyncio.create_task(probe_database(SimpleNamespace(health_engine=lambda: engine), worker,
                                             interval=.01, timeout=.03))
    try:
        await until(lambda: worker.last_result is True)
        assert worker.failures == 1 and attempts >= 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert disposed and not active


async def test_startup_retries_connection_refusal_but_surfaces_nontransient_errors(monkeypatch):
    delay = AsyncMock()
    monkeypatch.setattr("app.health.asyncio.sleep", delay)
    initialize = AsyncMock(side_effect=[ConnectionRefusedError(), None, ValueError("invalid schema"), FileNotFoundError()])
    db = SimpleNamespace(initialize=initialize)
    await initialize_database(db)
    assert initialize.await_count == 2
    delay.assert_awaited_once_with(1)
    with pytest.raises(ValueError, match="invalid schema"):
        await initialize_database(db)
    with pytest.raises(FileNotFoundError):
        await initialize_database(db)


@pytest.mark.parametrize("mode", ["return", "exception", "cancel"])
async def test_unexpected_worker_exit_is_fatal_and_drains_peers(mode):
    health = Telemetry().health
    for name in ("telegram_polling", "profile_alerts", "runtime_monitor"):
        health.register(name)
    terminate, telegram_closed, peer_closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def telegram(worker):
        await terminate.wait()
        telegram_closed.set()

    async def shutdown(_task):
        assert health.phase == "stopping"
        terminate.set()

    async def peer(worker):
        try:
            await asyncio.Future()
        finally:
            peer_closed.set()

    async def broken(worker):
        if mode == "exception":
            raise ValueError("private error")
        if mode == "cancel":
            raise asyncio.CancelledError

    with pytest.raises(WorkerStopped, match="profile_alerts"):
        await supervise_workers(health, {"telegram_polling": telegram, "runtime_monitor": peer, "profile_alerts": broken},
                                shutdown_telegram=shutdown)
    assert telegram_closed.is_set() and peer_closed.is_set()
    assert health.workers["profile_alerts"].failures == 1
    assert not any(health.snapshot()["workers"].values())


async def test_worker_shutdown_deadline_reports_tasks_that_ignore_cancellation(caplog):
    health = Telemetry().health
    for name in ("telegram_polling", "profile_alerts"):
        health.register(name)
    both_running = asyncio.Event()
    release = asyncio.Event()
    release_polling = asyncio.Event()
    stop_requested = asyncio.Event()
    cancelled = asyncio.Event()
    polling_cancelled = asyncio.Event()
    workers = []

    async def telegram(worker):
        workers.append(asyncio.current_task())
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            polling_cancelled.set()
            await release_polling.wait()
            raise

    async def alerts(worker):
        workers.append(asyncio.current_task())
        both_running.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    async def stop_polling():
        stop_requested.set()
        await release.wait()

    dispatcher = SimpleNamespace(stop_polling=stop_polling)
    started = asyncio.Event()
    started.set()
    budget = ShutdownBudget(timeout=.08)
    app = asyncio.create_task(supervise_workers(
        health, {"telegram_polling": telegram, "profile_alerts": alerts}, shutdown=budget,
        shutdown_telegram=lambda task: stop_telegram(dispatcher, task, started),
    ))
    try:
        await asyncio.wait_for(both_running.wait(), 2)
        app.cancel()
        await asyncio.wait_for(polling_cancelled.wait(), 2)
        assert cancelled.is_set() and stop_requested.is_set()
        assert len(workers) == 2 and not any(task.done() for task in workers)
        assert budget.unfinished_workers == ("profile_alerts", "telegram_polling", "telegram_stop")
        assert health.phase == "stopping"
        assert "Unfinished tasks after worker shutdown: profile_alerts, telegram_polling, telegram_stop" in caplog.text
        app.cancel()
        await asyncio.sleep(0)
        assert not app.done()
        release_polling.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(app, 2)
        assert workers[0].done() and not workers[1].done()
    finally:
        release.set()
        release_polling.set()
        await asyncio.wait_for(asyncio.gather(*workers, app, return_exceptions=True), 2)


async def test_stop_telegram_before_dispatcher_startup_cancels_the_outer_task():
    stop_polling = AsyncMock()
    task = asyncio.create_task(asyncio.sleep(60))
    try:
        await stop_telegram(SimpleNamespace(stop_polling=stop_polling), task, asyncio.Event())
        with pytest.raises(asyncio.CancelledError):
            await task
        stop_polling.assert_not_awaited()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_global_shutdown_watchdog_bounds_lingering_executor_threads():
    script = """
from threading import Event, Thread
from app.shutdown import ShutdownBudget, force_exit

Thread(target=Event().wait).start()
budget = ShutdownBudget(timeout=.1, on_timeout=force_exit)
budget.begin()
"""
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", script, stderr=asyncio.subprocess.PIPE)
    try:
        _, error = await asyncio.wait_for(process.communicate(), 5)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 1
    assert b"Graceful shutdown deadline exceeded" in error


async def test_worker_stale_during_stall_and_healthy_across_long_batch_and_idle():
    health = Telemetry().health
    clock = health.clock = Clock()
    health.phase = "running"
    started_worker(health, "database_probe", stall_after=1000)
    started_worker(health, "telegram_polling", stall_after=1000)
    worker = started_worker(health, "party_notifications", stall_after=10)
    entered, release = asyncio.Event(), asyncio.Event()
    iterations = 0

    async def tick(*, batch_size, admit):
        nonlocal iterations
        iterations += 1
        for _ in range(4):
            async with admit():
                clock.now += 6
                health.workers["database_probe"].succeeded()
                assert health.snapshot()["ready"]
        async with admit():
            entered.set()
            await release.wait()

    party = SimpleNamespace(changed=asyncio.Event(), tick=tick, take_notice=AsyncMock(return_value=None))
    task = asyncio.create_task(party_notifications(None, party, worker=worker))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        clock.now += 11
        health.workers["database_probe"].succeeded()
        assert not health.snapshot()["workers"]["party_notifications"]
        assert iterations == 1 and not task.done()
        release.set()
        await until(lambda: party.take_notice.await_count == 1 and health.snapshot()["ready"])
        clock.now += 15  # 10 seconds of planned idle plus the normal checkpoint budget.
        health.workers["database_probe"].succeeded()
        assert health.snapshot()["ready"] and iterations == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_polling_temporary_failure_and_idle_long_poll():
    telemetry = Telemetry()
    health = telemetry.health
    clock = health.clock = Clock()
    health.phase = "running"
    database = started_worker(health, "database_probe")
    worker = started_worker(health, "telegram_polling", stall_after=15)
    settings = Settings(_env_file=None)
    bot = SimpleNamespace(session=SimpleNamespace(timeout=60))
    method = GetUpdates(timeout=10)

    def run(make_request):
        return record_polling_request(make_request, bot, method, worker=worker, settings=settings)

    for failures in range(1, WORKER_FAILURE_THRESHOLD + 1):
        with pytest.raises(TelegramNetworkError):
            await run(AsyncMock(side_effect=TelegramNetworkError(method, "private upstream failure")))
        assert worker.failures == failures and worker.consecutive_failures == failures
        assert health.snapshot()["polling"] is (failures < WORKER_FAILURE_THRESHOLD)
    assert await run(AsyncMock(return_value=[])) == []
    assert health.snapshot()["ready"]

    async def idle(*_):
        clock.now += 70
        database.succeeded()
        assert health.snapshot()["ready"]
        return []

    await run(idle)
    sample = telemetry.registry.get_sample_value
    assert worker.failures == WORKER_FAILURE_THRESHOLD and health.snapshot()["ready"]
    assert worker.consecutive_failures == 0
    labels = {"worker": "telegram_polling"}
    assert sample("alttab_worker_iteration_duration_seconds_count", labels) == WORKER_FAILURE_THRESHOLD + 2


async def test_party_worker_recovers_from_database_restart_and_surfaces_programming_error():
    class RestartedDatabase(Exception):
        sqlstate = "57P01"

    class InvalidSql(Exception):
        sqlstate = "42601"

    transient = OperationalError(None, None, RestartedDatabase())
    unexpected = ProgrammingError(None, None, InvalidSql())
    tick = AsyncMock(side_effect=[transient, None, unexpected])
    party = SimpleNamespace(changed=asyncio.Event(), tick=tick, take_notice=AsyncMock(return_value=None))
    worker = Telemetry().health.register("party_notifications")
    task = asyncio.create_task(party_notifications(None, party, worker=worker))
    try:
        await until(lambda: worker.consecutive_failures == 1)
        assert not task.done()
        party.changed.set()
        await until(lambda: worker.last_result is True)
        assert worker.consecutive_failures == 0 and worker.failures == 1
        party.changed.set()
        with pytest.raises(ProgrammingError):
            await asyncio.wait_for(task, 2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_startup_retry_is_bounded_and_permanent_failures_pass_through(monkeypatch):
    delay = AsyncMock()
    monkeypatch.setattr("app.telegram.polling.asyncio.sleep", delay)
    for error_type in (TelegramUnauthorizedError, TelegramBadRequest):
        request = AsyncMock(side_effect=error_type(GetMe(), "private response"))
        with pytest.raises(error_type):
            await retry_startup("GetMe", request)
        request.assert_awaited_once()
    assert not delay.called

    request = AsyncMock(side_effect=TelegramNetworkError(GetMe(), "private response"))
    with pytest.raises(TelegramNetworkError):
        await retry_startup("GetMe", request)
    assert request.await_count == STARTUP_ATTEMPTS
    assert [call.args[0] for call in delay.await_args_list] == [1, 2, 4, 8, STARTUP_MAX_DELAY,
                                                              STARTUP_MAX_DELAY, STARTUP_MAX_DELAY]


async def test_startup_retry_is_cancellable_between_attempts(monkeypatch):
    sleeping = asyncio.Event()

    async def sleep(_delay):
        sleeping.set()
        await asyncio.Future()

    monkeypatch.setattr("app.telegram.polling.asyncio.sleep", sleep)
    request = AsyncMock(side_effect=TelegramNetworkError(GetMe(), "private response"))
    task = asyncio.create_task(retry_startup("GetMe", request))
    try:
        await asyncio.wait_for(sleeping.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    request.assert_awaited_once()


async def test_profile_alerts_survives_temporary_postgres_outage():
    settings = Settings(_env_file=None, background_alert_interval=.02)
    protection = OverloadProtection(settings)
    calls = 0

    async def read(**_):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionRefusedError("private DSN")
        return []

    worker = Telemetry().health.register("profile_alerts")
    task = asyncio.create_task(profile_alerts(None, SimpleNamespace(pending_profile_alerts=read),
                                              protection, worker=worker))
    try:
        await until(lambda: worker.last_result is True)
        assert worker.failures == 1 and calls >= 2 and not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
