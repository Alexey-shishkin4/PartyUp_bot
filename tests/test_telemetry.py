import asyncio
import json
import logging
from uuid import UUID

import pytest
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
                                   "url=https://example.test/?q=synthetic-query configured-demo-value", (), None)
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


async def test_private_prometheus_listener(unused_tcp_port):
    telemetry = Telemetry()
    telemetry.http_requests.labels("GET", "unmatched", "404").inc()
    port = unused_tcp_port
    async with telemetry.serve(port), ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{port}/metrics") as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/plain; version=")
            assert response.headers["Cache-Control"] == "no-store"
            assert 'alttab_http_requests_total{method="GET",route="unmatched",status="404"} 1.0' in await response.text()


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
    assert sample("alttab_user_quota_entries") == 0
    for name in ("wait", "execution"):
        assert sample(f"alttab_admission_{name}_seconds_count", {"source": "http", "lane": "heavy"}) == 1
    assert sample("alttab_admission_rejections_total", {"source": "http", "lane": "heavy", "reason": "queue_full"}) == 1
    assert sample("alttab_event_loop_lag_seconds_count") == 1
    assert sample("alttab_psn_worker_busy") == 1
    assert sample("alttab_psn_operation_timeout_total") == 2
    assert sample("alttab_psn_worker_active_seconds") == 3
