import asyncio
import gzip
import json
from types import SimpleNamespace

import httpx
import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import GetUpdates, SendMessage
from prometheus_client import generate_latest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError

from app.domain.errors import DomainError
from app.domain.riot import RiotGame, RiotId, RiotStats
from app.integrations.http import InvalidAPIResponse, api_issue, read_api_body, read_json, request_api, stream_api
from app.persistence.database import Database
from app.persistence.transactions import retry_transaction
from app.provider_telemetry import observed_fetch, provider_metrics
from app.services.game_accounts import GameAccounts
from app.telemetry import JSONFormatter, Telemetry
from app.telegram.api_logging import log_telegram_request


def requests(telemetry, status, outcome, *, provider="xbox", operation="profile"):
    return telemetry.registry.get_sample_value("alttab_provider_requests_total", {
        "provider": provider, "operation": operation, "status": status, "outcome": outcome,
    })


async def test_http_metrics_wait_for_streaming_gzip_and_separate_invalid_json(provider_telemetry):
    entered, finish = asyncio.Event(), asyncio.Event()

    class SlowGzip(httpx.AsyncByteStream):
        async def __aiter__(self):
            data = gzip.compress(b"private-invalid-JSON")
            yield data[:10]
            entered.set()
            await finish.wait()
            yield data[10:]

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=SlowGzip(),
    ))) as client:
        async def load():
            result = await request_api(client, "xbox", "profile", "GET", "https://example.test/private-identifier")
            return read_json(result, dict)

        task = asyncio.create_task(observed_fetch("xbox", load)())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert requests(provider_telemetry, "2xx", "ok") is None
        finally:
            finish.set()
            with pytest.raises(InvalidAPIResponse):
                await asyncio.wait_for(task, 2)
    sample = provider_telemetry.registry.get_sample_value
    labels = {"provider": "xbox", "operation": "profile"}
    assert requests(provider_telemetry, "2xx", "ok") == 1
    assert sample("alttab_provider_request_duration_seconds_count", {**labels, "status": "2xx", "outcome": "ok"}) == 1
    assert sample("alttab_provider_issues_total", {**labels, "reason": "invalid_json"}) == 1
    assert sample("alttab_provider_imports_total", {**labels, "operation": "sync", "outcome": "error"}) == 1
    assert b"private-" not in generate_latest(provider_telemetry.registry)


async def test_stream_body_failure_is_recorded_when_consumer_translates_exception(provider_telemetry):
    response = httpx.Response(200, content=b"too large")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(DomainError):
            async with stream_api(client, "steam_community", "library", "GET", "https://example.test") as upstream:
                try:
                    await read_api_body(upstream, 2)
                except httpx.DecodingError as error:
                    raise DomainError("Too large") from error
    assert requests(provider_telemetry, "2xx", "too_large", provider="steam_community", operation="library") == 1


@pytest.mark.parametrize(("kind", "status", "outcome"), [
    ("429", "429", "rate_limited"), ("403", "4xx", "http_error"), ("500", "5xx", "http_error"),
    ("timeout", "none", "timeout"), ("transport", "none", "transport_error"),
    ("cancel", "2xx", "cancelled"), ("gzip", "2xx", "invalid_body"),
])
async def test_http_observes_one_terminal_outcome_on_every_path(provider_telemetry, kind, status, outcome):
    started = asyncio.Event()

    class CancelledBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a"
            started.set()
            await asyncio.Future()

    def handle(request):
        if kind == "timeout":
            raise httpx.ReadTimeout("private timeout", request=request)
        if kind == "transport":
            raise httpx.ConnectError("private error", request=request)
        if kind == "cancel":
            return httpx.Response(200, stream=CancelledBody())
        if kind == "gzip":
            return httpx.Response(200, stream=InvalidGzip(), headers={"Content-Encoding": "gzip"})
        return httpx.Response(int(kind))

    class InvalidGzip(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"broken gzip header"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        call = request_api(client, "xbox", "profile", "GET", "https://example.test/private-id")
        if kind == "cancel":
            task = asyncio.create_task(call)
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        elif kind.isdecimal():
            assert (await call).status_code == int(kind)
        else:
            with pytest.raises(httpx.RequestError):
                await call
    assert requests(provider_telemetry, status, outcome) == 1
    assert sum(sample.value for family in provider_telemetry.registry.collect() for sample in family.samples
               if sample.name == "alttab_provider_requests_total") == 1


async def test_provider_registries_and_structured_fields_are_isolated(caplog):
    barrier = asyncio.Barrier(2)

    async def report(telemetry, reason):
        token = provider_metrics.set(telemetry.providers)
        try:
            await barrier.wait()
            api_issue("xbox", "profile", reason)
        finally:
            provider_metrics.reset(token)

    first, second = Telemetry(), Telemetry()
    await asyncio.gather(report(first, "invalid_json"), report(second, "private-user-token"))
    assert b'invalid_json' in generate_latest(first.registry)
    payload = generate_latest(second.registry)
    assert b'invalid_json' not in payload and b'reason="other"' in payload
    record = next(record for record in caplog.records if getattr(record, "reason", None) == "other")
    line = JSONFormatter().format(record)
    assert "private-user-token" not in line
    assert json.loads(line)["provider"] == "xbox" and json.loads(line)["reason"] == "other"


async def test_telegram_polling_and_rate_limit_are_counted_separately(provider_telemetry):
    async def send(_bot, method):
        if isinstance(method, GetUpdates):
            return []
        raise TelegramRetryAfter(method, "private-id", retry_after=3)

    assert await log_telegram_request(send, None, GetUpdates()) == []
    with pytest.raises(TelegramRetryAfter):
        await log_telegram_request(send, None, SendMessage(chat_id=123, text="private message"))
    assert requests(provider_telemetry, "2xx", "ok", provider="telegram_polling", operation="GetUpdates") == 1
    assert requests(provider_telemetry, "429", "rate_limited", provider="telegram", operation="SendMessage") == 1


async def test_riot_partial_and_cached_noop_are_logical_imports(provider_telemetry):
    account = RiotId("Demo", "Test")

    async def fetch(game, region, account):
        if game is RiotGame.LEAGUE:
            raise DomainError("League unavailable")
        return RiotStats(account, "Gold 1", 42, "ranked", "henrik", region)

    accounts = GameAccounts(SimpleNamespace(protection=None), riot=fetch)
    assert await accounts.fetch_riot(account, {}) == ({}, {})
    found, errors = await accounts.fetch_riot(account, {RiotGame.LEAGUE: "RU", RiotGame.VALORANT: "eu"})
    assert list(found) == [RiotGame.VALORANT] and list(errors) == [RiotGame.LEAGUE]
    labels = {"provider": "riot", "operation": "sync", "outcome": "partial"}
    assert provider_telemetry.registry.get_sample_value("alttab_provider_imports_total", labels) == 1
    assert provider_telemetry.registry.get_sample_value("alttab_provider_import_duration_seconds_count", labels) == 1


async def test_sql_queries_and_real_commit_rollback_are_scoped_to_work_engine(postgres_url):
    telemetry = Telemetry()
    db = Database(postgres_url)
    db.bind_telemetry(telemetry.database)
    db.bind_telemetry(telemetry.database)
    health = db.health_engine()
    try:
        async with health.connect() as connection:
            await connection.execute(text("SELECT 1"))
        async with db.engine.begin() as connection:
            await connection.execute(text("CREATE TEMP TABLE private_table (v int UNIQUE DEFERRABLE INITIALLY DEFERRED)"))
            await connection.execute(text("INSERT INTO private_table VALUES (:v)"), [{"v": 1}, {"v": 2}])
        async with db.engine.connect() as connection:
            await connection.execute(text("SELECT CAST(:v AS text)"), {"v": "private-parameter"})
            with pytest.raises(ProgrammingError):
                await connection.execute(text("SELECT private_missing_column"))
        with pytest.raises(IntegrityError):
            async with db.engine.begin() as connection:
                await connection.execute(text("INSERT INTO private_table VALUES (1)"))
    finally:
        await db.engine.dispose()
        await health.dispose()
    sample = telemetry.registry.get_sample_value
    for operation, mode, outcome in (("select", "single", "ok"), ("select", "single", "statement_error"),
                                     ("insert", "batch", "ok")):
        labels = {"operation": operation, "mode": mode, "outcome": outcome}
        assert sample("alttab_db_queries_total", labels) == 1
        assert sample("alttab_db_query_duration_seconds_count", labels) == 1
    for operation, outcome in (("commit", "ok"), ("commit", "integrity_error"), ("rollback", "ok")):
        labels = {"operation": operation, "outcome": outcome}
        assert sample("alttab_db_transactions_total", labels) == 1
        assert sample("alttab_db_transaction_duration_seconds_count", labels) == 1
    assert b"private" not in generate_latest(telemetry.registry)


async def test_sql_cancellation_finishes_timer_without_leaking_into_next_query(postgres_url):
    telemetry = Telemetry()
    db = Database(postgres_url)
    db.bind_telemetry(telemetry.database)
    started = asyncio.Event()

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def before(_conn, _cursor, statement, *_):
        if "pg_sleep" in statement:
            started.set()

    async def slow_query():
        async with db.engine.connect() as connection:
            await connection.execute(text("SELECT pg_sleep(30)"))

    task = asyncio.create_task(slow_query())
    try:
        try:
            await asyncio.wait_for(started.wait(), 3)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        async with db.engine.begin() as connection:
            await connection.execute(text("SELECT 1"))
    finally:
        await db.engine.dispose()
    sample = telemetry.registry.get_sample_value
    assert sample("alttab_db_queries_total", {"operation": "select", "mode": "single", "outcome": "cancelled"}) == 1
    assert sample("alttab_db_queries_total", {"operation": "select", "mode": "single", "outcome": "ok"}) == 1
    assert sample("alttab_db_transactions_total", {"operation": "rollback", "outcome": "connection_error"}) == 1


@pytest.mark.parametrize(("sqlstate", "reason", "failures", "terminal"), [
    ("40P01", "deadlock", 1, "success"), ("40001", "serialization_failure", 3, "exhausted"),
])
async def test_transaction_retry_metrics_count_real_retries_and_final_outcome(sqlstate, reason, failures, terminal):
    telemetry = Telemetry()
    remaining = failures
    source = SimpleNamespace(db=SimpleNamespace(telemetry=telemetry.database))

    class PostgresConflict(Exception):
        pass

    error = PostgresConflict("private detail")
    error.sqlstate = sqlstate

    @retry_transaction
    async def operation(_):
        nonlocal remaining
        if remaining:
            remaining -= 1
            raise DBAPIError(None, None, error)
        return 42

    if terminal == "success":
        assert await operation(source) == 42
    else:
        with pytest.raises(DBAPIError):
            await operation(source)
    sample = telemetry.registry.get_sample_value
    assert sample("alttab_db_transaction_retries_total", {"reason": reason, "outcome": "retry"}) == min(failures, 2)
    assert sample("alttab_db_transaction_retries_total", {"reason": reason, "outcome": terminal}) == 1
    assert b"private detail" not in generate_latest(telemetry.registry)
