import asyncio
import json
import logging
from io import StringIO
from uuid import UUID

import pytest
from pydantic import ValidationError
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import text

from app.config import Settings
from app.miniapp import create_web_app
from app.overload import OverloadProtection
from app.telemetry import JSONFormatter, Telemetry, correlation_id
from tests.telegram.harness import Harness


def test_json_logging_redacts_credentials_and_library_payloads():
    formatter = JSONFormatter(["configured-demo-value"])
    token = correlation_id.set("correlated")
    try:
        record = logging.LogRecord("app.api", logging.WARNING, __file__, 1,
                                   "provider=test Authorization: Bearer synthetic-auth npsso='synthetic-psn' "
                                   "url=https://example.test/?q=synthetic-query configured-demo-value "
                                   "Cookie: session=synthetic-cookie; refresh=synthetic-refresh", (), None)
        try:
            raise RuntimeError("synthetic-exception")
        except RuntimeError as error:
            record.exc_info = type(error), error, error.__traceback__
        record.event = "test"
        record.user_id = "synthetic-user"
        library_record = logging.LogRecord("aiohttp.server", logging.ERROR, __file__, 1, "synthetic-body", (), None)
        line = formatter.format(record)
        assert "synthetic-" not in line and "configured-demo-value" not in line
        payload = json.loads(line)
        assert payload["timestamp"].endswith("+00:00")
        assert payload["message"].startswith("provider=test")
        assert payload["correlation_id"] == "correlated"
        assert payload["error_type"] == "RuntimeError" and payload["event"] == "test"
        assert "synthetic-body" not in formatter.format(library_record)
    finally:
        correlation_id.reset(token)


def test_library_diagnostics_keep_error_origin_without_private_traceback_content():
    def failed_call(request_token):
        local_account = "private-person@example.test"
        raise RuntimeError(f"{local_account} using {request_token}")

    try:
        failed_call("source-literal-secret")
    except RuntimeError as error:
        record = logging.LogRecord(
            "aiogram.dispatcher", logging.ERROR, "C:/Users/private-directory/dispatcher.py", 230,
            "Failed to fetch updates - %s: %s", ("untrusted-error-name", error), None, "_listen_updates",
        )
        record.exc_text = "cached-secret-exception"
        record.stack_info = "private-stack-info"
        line = JSONFormatter().format(record)

    payload = json.loads(line)
    assert payload["message"] == "Telegram update polling failed"
    assert payload["location"] == {"module": "dispatcher", "function": "_listen_updates", "line": 230}
    assert payload["error_type"] == "RuntimeError"
    assert payload["error_location"] == payload["traceback"][-1] == {
        "module": __name__, "function": "failed_call", "line": failed_call.__code__.co_firstlineno + 2,
    }
    assert all(set(frame) == {"module", "function", "line"} for frame in payload["traceback"])
    for private in ("private-person", "source-literal-secret", "private-directory", "local_account", "request_token",
                    "untrusted-error-name", "cached-secret-exception", "private-stack-info"):
        assert private not in line

    record = logging.LogRecord("aiohttp.server", logging.ERROR, __file__, 1,
                               "Error handling request from %s", ("192.0.2.6",), None)
    line = JSONFormatter().format(record)
    assert json.loads(line)["message"] == "HTTP server request handling failed"
    assert "192.0.2.6" not in line


async def test_http_metrics_use_route_templates_and_server_request_ids(caplog):
    telemetry = Telemetry()
    app = create_web_app(telemetry=telemetry)
    caplog.set_level(logging.INFO, logger="app.telemetry")

    async def item(request):
        if request.match_info["id"] == "server-error":
            raise ValueError("synthetic-error")
        if request.match_info["id"] == "limited":
            raise web.HTTPTooManyRequests(headers={"Retry-After": "5"})
        return web.Response(text=correlation_id.get())

    app.router.add_get("/items/{id}", item)
    request_ids = []
    async with TestClient(TestServer(app)) as client:
        for item_id, status in (("private-item", 200), ("other-item", 200), ("limited", 429), ("server-error", 500)):
            async with client.get(f"/items/{item_id}?secret=private-query", headers={"X-Request-ID": "client-input"}) as reply:
                assert reply.status == status
                request_id = reply.headers["X-Request-ID"]
                assert UUID(hex=request_id).version == 4
                request_ids.append(request_id)
                if status == 200:
                    assert await reply.text() == request_id
                if status == 429:
                    assert reply.headers["Retry-After"] == "5"
        async with client.get("/metrics") as reply:
            assert reply.status == 404
    assert len(set(request_ids)) == 4
    sample = telemetry.registry.get_sample_value
    labels = {"method": "GET", "route": "/items/{id}"}
    assert sample("alttab_http_requests_total", {**labels, "status": "200"}) == 2
    for status in ("429", "500"):
        assert sample("alttab_http_requests_total", {**labels, "status": status}) == 1
    assert sample("alttab_http_request_duration_seconds_count", labels) == 4
    assert sample("alttab_http_requests_total", {**labels, "route": "unmatched", "status": "404"}) == 1
    assert correlation_id.get() is None
    assert {record.route for record in caplog.records if record.name == "app.telemetry"} == {"/items/{id}", "unmatched"}


async def test_parallel_http_requests_keep_their_own_log_correlation_id():
    telemetry = Telemetry()
    app = web.Application()
    telemetry.install_http(app)
    barrier = asyncio.Barrier(2)
    logger = logging.getLogger("app.telemetry")
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JSONFormatter())

    async def item(request):
        log_fields = {"route": request.path, "event": "test_handler"}
        logger.info("Entered handler", extra=log_fields)
        await asyncio.wait_for(barrier.wait(), 2)
        logger.info("Resumed handler", extra=log_fields)
        if request.path == "/second":
            raise RuntimeError("private-http-exception")
        return web.Response()

    for path in ("/first", "/second"):
        app.router.add_get(path, item)

    async def get_result(client, path):
        async with client.get(path, headers={"X-Request-ID": "untrusted-client-id"}) as response:
            await response.read()
            return response.status, response.headers["X-Request-ID"]

    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        async with TestClient(TestServer(app)) as client:
            (status_a, id_a), (status_b, id_b) = await asyncio.gather(
                get_result(client, "/first"), get_result(client, "/second"),
            )
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        handler.close()

    assert (status_a, status_b) == (200, 500)
    assert id_a != id_b and "untrusted-client-id" not in (id_a, id_b)
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    for route, request_id in (("/first", id_a), ("/second", id_b)):
        matching = [event for event in events if event["route"] == route]
        assert [event["message"] for event in matching] == ["Entered handler", "Resumed handler", "HTTP request"]
        assert {event["correlation_id"] for event in matching} == {request_id}
    failed = next(event for event in events if event.get("status") == "500")
    assert failed["error_location"]["function"] == "item"
    assert "private-http-exception" not in stream.getvalue()
    assert correlation_id.get() is None


async def test_http_cancellation_is_counted():
    telemetry = Telemetry()
    app = web.Application()
    telemetry.install_http(app)
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def slow(_request):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    app.router.add_get("/slow", slow)
    async with TestClient(TestServer(app)) as client:
        task = asyncio.create_task(client.get("/slow"))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(cancelled.wait(), 2)
    assert telemetry.registry.get_sample_value("alttab_http_requests_total", {
        "method": "GET", "route": "/slow", "status": "cancelled",
    }) == 1


async def test_http_exception_without_response_middleware_keeps_its_status():
    telemetry = Telemetry()
    app = web.Application()
    telemetry.install_http(app)

    async def limited(_request):
        raise web.HTTPTooManyRequests(headers={"Retry-After": "5"})

    app.router.add_get("/limited", limited)
    async with TestClient(TestServer(app)) as client:
        async with client.get("/limited") as response:
            assert response.status == 429
            assert response.headers["Retry-After"] == "5"
    assert telemetry.registry.get_sample_value("alttab_http_requests_total", {
        "method": "GET", "route": "/limited", "status": "429",
    }) == 1


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
async def test_private_prometheus_listener(unused_tcp_port, host):
    telemetry = Telemetry()
    telemetry.http_requests.labels("GET", "unmatched", "404").inc()
    port = unused_tcp_port
    settings = Settings(_env_file=None, metrics_host=host, metrics_port=port)
    async with telemetry.serve(port, host=str(settings.metrics_host)), ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{port}/metrics") as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/plain; version=")
            assert response.headers["Cache-Control"] == "no-store"
            assert 'alttab_http_requests_total{method="GET",route="unmatched",status="404"} 1.0' in await response.text()


def test_metrics_defaults_to_loopback_and_rejects_miniapp_port_collision():
    assert str(Settings(_env_file=None).metrics_host) == "127.0.0.1"
    with pytest.raises(ValidationError, match="METRICS_PORT"):
        Settings(_env_file=None, metrics_port=8766)


async def test_telegram_update_metrics_include_admission_rejection(service, caplog):
    telemetry = Telemetry()
    settings = Settings(_env_file=None, admission_heavy_slots=1, admission_heavy_queue=0)
    protection = service.protection = OverloadProtection(settings, telemetry=telemetry)
    harness = Harness(service, telemetry=telemetry)
    caplog.set_level(logging.INFO, logger="app.telemetry")
    await harness.update(12345, "/id")
    async with protection.admit("http", "heavy"):
        await harness.update(12345, "➕ +1")
    assert "Действие не началось" in harness.sent()[-1].text
    sample = telemetry.registry.get_sample_value
    for outcome in ("handled", "rejected"):
        assert sample("alttab_telegram_updates_total", {"update_type": "message", "outcome": outcome}) == 1
    assert sample("alttab_telegram_update_duration_seconds_count", {"update_type": "message"}) == 2
    assert [record.outcome for record in caplog.records if record.name == "app.telemetry"] == ["handled", "rejected"]
    assert correlation_id.get() is None


async def test_existing_runtime_metrics_are_exported(service):
    telemetry = Telemetry()
    protection = OverloadProtection(Settings(_env_file=None), telemetry=telemetry)
    telemetry.bind_runtime(protection, service.db)
    protection.psn_metrics = lambda: {
        "psn_worker_busy": 1, "psn_operation_timeout_total": 2, "psn_worker_active_seconds": 3,
    }
    sample = telemetry.registry.get_sample_value
    async with protection.admit("http", "heavy"), service.db.engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
        assert sample("alttab_admission_active", {"lane": "heavy"}) == 1
        assert sample("alttab_db_pool_checked_out") == 1
    protection.reject("http", "heavy", "queue_full")
    protection.loop_lag.add(.001)
    assert sample("alttab_admission_active", {"lane": "heavy"}) == 0
    assert sample("alttab_db_pool_checked_out") == 0
    assert sample("alttab_db_pool_acquisition_seconds_count") == 1
    assert sample("alttab_db_pool_timeouts_total") == 0
    assert sample("alttab_db_pool_capacity") == 12
    assert sample("alttab_user_quota_entries") == 0
    for name in ("wait", "execution"):
        assert sample(f"alttab_admission_{name}_seconds_count", {"source": "http", "lane": "heavy"}) == 1
    assert sample("alttab_admission_rejections_total", {"source": "http", "lane": "heavy", "reason": "queue_full"}) == 1
    assert sample("alttab_event_loop_lag_seconds_count") == 1
    assert sample("alttab_psn_worker_busy") == 1
    assert sample("alttab_psn_operation_timeout_total") == 2
    assert sample("alttab_psn_worker_active_seconds") == 3
    assert sample("alttab_psn_worker_timeout_seconds") == protection.settings.psn_operation_timeout
