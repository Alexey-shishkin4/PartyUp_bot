import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetUpdates
from sqlalchemy import event

from app.config import Settings
from app.health import DB_STALE_AFTER, initialize_database, probe_database
from app.miniapp import create_web_app
from app.overload import OverloadProtection
from app.persistence.database import Database
from app.telemetry import Telemetry
from app.telegram.party_notices import party_notifications
from app.telegram.polling import WorkerStopped, profile_alerts, record_polling_request, supervise_workers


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
        assert sample("alttab_worker_last_success_timestamp_seconds", labels) > 0
        assert sample("alttab_worker_iteration_duration_seconds_sum", labels) == .5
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

    with pytest.raises(TelegramNetworkError):
        await run(AsyncMock(side_effect=TelegramNetworkError(method, "private upstream failure")))
    assert worker.failures == 1 and not health.snapshot()["polling"]
    assert await run(AsyncMock(return_value=[])) == []
    assert health.snapshot()["ready"]

    async def idle(*_):
        clock.now += 70
        database.succeeded()
        assert health.snapshot()["ready"]
        return []

    await run(idle)
    sample = telemetry.registry.get_sample_value
    assert worker.failures == 1 and health.snapshot()["ready"]
    assert sample("alttab_worker_iteration_duration_seconds_count", {"worker": "telegram_polling"}) == 3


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
