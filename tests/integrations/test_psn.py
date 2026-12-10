import asyncio
import gzip
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from requests import Request, Response, Session
from requests.adapters import HTTPAdapter

from app.domain.errors import DomainError
from app.integrations.http import RejectedBody
from app.integrations.psn import PsnAdapter, PsnClient, PsnImport
from app.overload import ProviderTimeout
from app.provider_telemetry import observe_request, observed_fetch
from app.telemetry import correlation_id


async def test_psn_resolves_online_id_and_follows_next_offset(monkeypatch):
    profiles, requests = [], []
    pages = {
        0: {
            "titles": [{
                "titleId": "PPSA00001", "name": "First", "category": "ps5_native_game",
                "playDuration": "PT2H3M4S", "lastPlayedDateTime": "2026-11-30T21:30:00+03:00",
            }],
            "nextOffset": 200,
        },
        200: {"titles": [
            {"titleId": "CUSA00002", "name": "Second", "playDuration": "PT0S"},
            {"titleId": "CUSA00003", "name": "Third"},
        ]},
    }

    def user(online_id):
        profiles.append(online_id)
        return SimpleNamespace(account_id="1234", online_id="PlayerPS")

    def get(*, url, params, allow_redirects):
        requests.append((url, params))
        assert not allow_redirects
        return SimpleNamespace(json=lambda: pages[params["offset"]])

    with Session() as session:
        fake = SimpleNamespace(
            user=user,
            authenticator=SimpleNamespace(get=get, request_builder=SimpleNamespace(session=session)),
        )
        monkeypatch.setattr("app.integrations.psn.PSNAWP", lambda _: fake)
        psn = PsnClient("test-npsso")
        profile = await psn.fetch("playerps")
        assert profile.account_id == "1234" and profile.online_id == "PlayerPS"
        assert [title.playtime_seconds for title in profile.titles] == [7384, 0, None]
        assert profile.titles[0].last_played == datetime(2026, 11, 30, 18, 30)
        assert profile.titles[0].category == "ps5_native_game"
        await psn.fetch(profile.online_id, account_id=profile.account_id)
        assert profiles == ["playerps"]
        assert requests == [
            ("https://m.np.playstation.com/api/gamelist/v2/users/1234/titles", {"limit": 200, "offset": offset})
            for offset in (0, 200, 0, 200)
        ]

        pages[200]["nextOffset"] = 200
        with pytest.raises(DomainError, match="временно"):
            await psn.fetch(profile.online_id, account_id=profile.account_id)
        psn.close()


async def test_psn_metrics_cover_initial_sdk_authorization(provider_telemetry, monkeypatch, tmp_path):
    monkeypatch.setattr("psnawp_api.core.request_builder.get_temp_db_path", lambda: tmp_path / "limiter.sqlite")
    monkeypatch.setattr("psnawp_api.core.request_builder.Limiter.try_acquire", lambda *_: True)
    methods = []

    def send(_adapter, request, **_):
        assert isinstance(_adapter, PsnAdapter), "SDK sent HTTP before the instrumented adapter was installed"
        response = Response()
        response.request = request
        response.url = request.url
        methods.append(request.method)
        body = b'{"titles":[]}'
        response.status_code = 200
        if "/oauth/authorize?" in request.url:
            response.status_code = 302
            response.headers["Location"] = "com.example://redirect?code=private-authorization-code"
        elif request.url.endswith("/oauth/token"):
            body = b'{"access_token":"private-token","expires_in":3600,"refresh_token_expires_in":7200}'
        response.raw = SimpleNamespace(read1=Mock(side_effect=[body, b""]), close=Mock(), release_conn=Mock())
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    client = PsnClient("private-npsso")
    try:
        assert (await client.fetch("demo", account_id="123")).titles == []
    finally:
        client.close()
    assert methods == ["GET", "POST", "GET"]
    sample = provider_telemetry.registry.get_sample_value
    for operation, status, outcome in (("authorization", "3xx", "redirect"), ("authorization", "2xx", "ok"),
                                       ("title_history", "2xx", "ok")):
        assert sample("alttab_provider_requests_total", {
            "provider": "psn", "operation": operation, "status": status, "outcome": outcome,
        }) == 1


@pytest.mark.parametrize("cancel", [False, True])
async def test_psn_deadline_or_cancellation_does_not_queue_another_worker(monkeypatch, cancel, provider_telemetry):
    client = PsnClient("test", timeout=.05 if not cancel else 2)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), Event()
    calls, worker_ids = [], []

    def wait_in_sdk(online_id, account_id):
        calls.append(online_id)
        if online_id == "first":
            with observe_request("psn", "profile") as result:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                result.status = 200
        worker_ids.append(correlation_id.get())
        return online_id

    monkeypatch.setattr(client, "load", wait_in_sdk)
    assert client.metrics_snapshot()["psn_operation_timeout_total"] == 0
    token = correlation_id.set("first-request")
    try:
        first = asyncio.create_task(observed_fetch("psn", client.fetch)("first"))
    finally:
        correlation_id.reset(token)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        future = client.pending
        active = client.metrics_snapshot()
        assert active["psn_worker_busy"] == 1
        if cancel:
            first.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else ProviderTimeout):
            await first
        assert client.current_import.stopped.is_set()
        with pytest.raises(DomainError, match="ещё выполняется"):
            await client.fetch("second")
        assert calls == ["first"] and not future.done()
        during_stop = client.metrics_snapshot()
        assert during_stop["psn_worker_busy"] == 1
        assert during_stop["psn_operation_timeout_total"] == (0 if cancel else 1)
        assert during_stop["psn_worker_active_seconds"] >= active["psn_worker_active_seconds"]
        sample = provider_telemetry.registry.get_sample_value
        provider_request = {"provider": "psn", "operation": "profile", "status": "2xx", "outcome": "ok"}
        assert sample("alttab_provider_requests_total", provider_request) is None
        assert sample("alttab_provider_imports_total", {
            "provider": "psn", "operation": "sync", "outcome": "cancelled" if cancel else "timeout",
        }) == 1
        release.set()
        assert await asyncio.wait_for(asyncio.shield(future), 2) == "first"
        assert sample("alttab_provider_requests_total", provider_request) == 1
        assert client.metrics_snapshot() == {
            "psn_worker_busy": 0,
            "psn_operation_timeout_total": 0 if cancel else 1,
            "psn_worker_active_seconds": 0,
        }
        assert await client.fetch("third") == "third"
        assert worker_ids == ["first-request", None]
    finally:
        release.set()
        client.close()


@pytest.mark.parametrize("outcome", ["cancelled", "timeout"])
async def test_psn_adapter_records_why_a_stopped_worker_abandoned_the_response(
    monkeypatch, provider_telemetry, outcome,
):
    client = PsnClient("test", timeout=.25 if outcome == "timeout" else 2)
    loop = asyncio.get_running_loop()
    reading, release = asyncio.Event(), Event()

    def read(*_, **__):
        loop.call_soon_threadsafe(reading.set)
        assert release.wait(5)
        return b"{}"

    def send(_adapter, request, **_):
        response = Response()
        response.request = request
        response.status_code = 200
        response.raw = SimpleNamespace(read1=read, close=Mock(), release_conn=Mock())
        return response

    def load(*_):
        return PsnAdapter(client).send(Request("GET", "https://example.test/psn").prepare())

    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.setattr(client, "load", load)
    fetch = asyncio.create_task(client.fetch("test"))
    try:
        await asyncio.wait_for(reading.wait(), 2)
        work = client.pending
        if outcome == "cancelled":
            fetch.cancel()
        with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else ProviderTimeout):
            await fetch
        assert not work.done() and client.metrics_snapshot()["psn_worker_busy"] == 1
        sample = provider_telemetry.registry.get_sample_value
        labels = {"provider": "psn", "operation": "profile", "status": "2xx", "outcome": outcome}
        assert sample("alttab_provider_requests_total", labels) is None
        release.set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(work), 2)
        assert sample("alttab_provider_requests_total", labels) == 1
        assert sample("alttab_provider_request_duration_seconds_count", labels) == 1
        other = "timeout" if outcome == "cancelled" else "cancelled"
        assert sample("alttab_provider_requests_total", {**labels, "outcome": other}) is None
        assert client.metrics_snapshot()["psn_worker_busy"] == 0
    finally:
        release.set()
        client.close()
        await asyncio.gather(fetch, return_exceptions=True)


def test_psn_adapter_limits_cumulative_body_and_preserves_connection_cleanup(monkeypatch):
    raw = []

    def send(self, request, **kwargs):
        assert kwargs["stream"] and 0 < kwargs["timeout"].total <= 5
        assert request.headers["Accept-Encoding"] == "gzip, identity"
        response = Response()
        response.status_code = 200
        response.raw = Mock(spec=("read1", "close", "release_conn"))
        response.raw.read1.side_effect = [b'{"ok":', b'true}', b""]
        raw.append(response.raw)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    job = PsnImport(monotonic() + 5, budget=20)
    adapter = PsnAdapter(SimpleNamespace(current_import=job, operation="profile"))
    request = Request("GET", "https://example.test/data").prepare()
    try:
        assert adapter.send(request).json() == {"ok": True}
        assert job.budget == 9
        with pytest.raises(RejectedBody, match="response_too_large"):
            adapter.send(request)
        raw[0].close.assert_not_called()
        raw[0].release_conn.assert_called_once_with()
        assert all(read.kwargs == {"decode_content": False} for read in raw[0].read1.call_args_list)
        assert raw[1].mock_calls[-2:] == [call.close(), call.release_conn()]
    finally:
        adapter.close()


@pytest.mark.parametrize(("method", "status", "headers"), [
    ("GET", 302, {"Location": "/next"}),
    ("GET", 401, {}),
    ("GET", 403, {}),
    ("GET", 404, {}),
    ("GET", 429, {"Retry-After": "12"}),
    ("GET", 500, {}),
    ("HEAD", 200, {"Content-Length": "32"}),
    ("GET", 204, {}),
    ("GET", 205, {"Content-Length": "0"}),
])
def test_psn_adapter_closes_skipped_body_before_releasing_connection(monkeypatch, method, status, headers):
    response = Response()
    response.status_code = status
    response.headers.update(headers)
    response.raw = Mock(spec=("read1", "close", "release_conn"))

    def close_unread():
        assert not response._content_consumed

    response.raw.close.side_effect = close_unread
    monkeypatch.setattr(HTTPAdapter, "send", lambda *args, **kwargs: response)
    adapter = PsnAdapter(SimpleNamespace(current_import=PsnImport(monotonic() + 5), operation="profile"))
    try:
        result = adapter.send(Request(method, "https://example.test/data").prepare())
        assert result.status_code == status and dict(result.headers) == headers and result.content == b""
        assert response.raw.mock_calls == [call.close(), call.release_conn()]
    finally:
        adapter.close()


def test_psn_adapter_http11_discards_unread_response_and_reuses_drained_connection():
    release_rate_body = Event()
    clients = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            clients.append(self.client_address)
            rate_limited = self.path == "/rate"
            body = b'{"ok":true}'
            self.send_response(429 if rate_limited else 200)
            if rate_limited:
                self.send_header("Retry-After", "12")
            elif self.path == "/gzip":
                body = gzip.compress(body)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if rate_limited:
                self.wfile.flush()
                # The connection still has an unread body even if no bytes have arrived yet.
                release_rate_body.wait(10)
            try:
                self.wfile.write(body)
            except OSError:
                if not rate_limited:
                    raise

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            with Session() as session:
                session.trust_env = False
                session.mount("http://", PsnAdapter(SimpleNamespace(current_import=PsnImport(monotonic() + 5),
                                                                    operation="profile")))
                limited = session.get(f"{url}/rate")
                assert limited.status_code == 429 and limited.headers["Retry-After"] == "12"
                assert limited.content == b""
                for path in ("/identity", "/gzip"):
                    result = session.get(f"{url}{path}")
                    assert result.status_code == 200 and result.json() == {"ok": True}
            limited_client, identity_client, gzip_client = clients
            assert limited_client != identity_client == gzip_client
        finally:
            release_rate_body.set()
            server.shutdown()
            thread.join(timeout=5)
