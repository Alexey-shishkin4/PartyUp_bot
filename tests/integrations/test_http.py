import gzip

import httpx
import pytest

from app.config import Settings
from app.integrations.http import request_api
from app.integrations.xbox_auth import XboxAuth


class TrackedStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize(("headers", "chunks", "read"), [
    ({"Content-Length": "65"}, [b"small"], 0),
    ({}, [b"a" * 40, b"b" * 25, b"c"], 2),
    ({"Content-Encoding": "gzip"}, [gzip.compress(b" " * 96 + b"{}")], 1),
])
async def test_api_stops_and_closes_at_the_response_budget(monkeypatch, headers, chunks, read, provider_telemetry):
    monkeypatch.setattr("app.integrations.http.API_BODY_LIMIT", 64)
    stream = TrackedStream(chunks)

    def handle(request):
        assert request.headers["Accept-Encoding"] == "gzip, identity"
        return httpx.Response(200, stream=stream, headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.DecodingError, match="response_too_large"):
            await request_api(client, "test", "read", "GET", "https://example.test/data")
    assert stream.read == read and stream.closed
    sample = provider_telemetry.registry.get_sample_value
    assert sample("alttab_provider_requests_total", {"provider": "other", "operation": "other", "status": "2xx",
                                                    "outcome": "too_large"}) == 1
    assert sample("alttab_provider_issues_total", {"provider": "other", "operation": "other",
                                                  "reason": "response_too_large"}) == 1


async def test_api_decodes_a_valid_gzip_response_and_preserves_provider_headers():
    stream = TrackedStream([gzip.compress(b'{"ok":true}')])
    response = httpx.Response(200, headers={"Content-Encoding": "gzip", "x-ms-continuation": "next"}, stream=stream)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        result = await request_api(client, "xbox", "title_history", "GET", "https://example.test/data")
    assert stream.closed and result.json() == {"ok": True}
    assert result.headers["x-ms-continuation"] == "next"


async def test_api_keeps_rate_limit_status_without_reading_error_body():
    stream = TrackedStream([b"unused"])
    response = httpx.Response(429, headers={"Retry-After": "5"}, stream=stream)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        result = await request_api(client, "test", "read", "GET", "https://example.test/data")
    assert (result.status_code, result.headers["Retry-After"], stream.read, stream.closed) == (429, "5", 0, True)


async def test_xbox_sdk_token_exchange_uses_bounded_reader(provider_telemetry):
    stream = TrackedStream([b"unused"])
    response = httpx.Response(200, headers={"Content-Length": "262145"}, stream=stream)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        auth = XboxAuth(client, Settings(_env_file=None, xbox_client_id="test"))
        with pytest.raises(httpx.DecodingError, match="response_too_large"):
            await auth.manager.request_oauth_token("test")
    assert stream.read == 0 and stream.closed
    assert provider_telemetry.registry.get_sample_value("alttab_provider_requests_total", {
        "provider": "xbox", "operation": "oauth", "status": "2xx", "outcome": "too_large",
    }) == 1
