import zlib
from contextlib import asynccontextmanager

import httpx

from app.provider_telemetry import observe_request, provider_event, retry_after_seconds

API_CONTEXT = "partyup_api"
API_OBSERVATION = "partyup_api_observation"
READ_CHUNK = 64 * 1024
API_BODY_LIMIT = 4 * 1024 * 1024
API_BODY_LIMITS = {("xbox", "title_history"): 12 * 1024 * 1024,
                   ("xbox", "oauth"): 256 * 1024}


class InvalidAPIResponse(ValueError):
    pass


class RejectedBody(ValueError):
    pass


class BoundedBody:
    """Keep both wire and decoded bytes within the limit, including while inflating gzip."""

    def __init__(self, headers, limit):
        self.limit = limit
        self.wire_bytes = 0
        self.content = bytearray()
        length = headers.get("Content-Length", "").strip()
        if length.isascii() and length.isdecimal():
            length = length.lstrip("0") or "0"
            if len(length) > len(str(limit)) or int(length) > limit:
                raise RejectedBody("response_too_large")
        encoding = headers.get("Content-Encoding", "identity").strip().lower()
        if encoding not in {"", "identity", "gzip"}:
            raise RejectedBody("unsupported_content_encoding")
        self.decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None

    def append(self, chunk):
        self.wire_bytes += len(chunk)
        room = self.limit - len(self.content)
        if self.wire_bytes > self.limit:
            raise RejectedBody("response_too_large")
        if self.decoder is not None:
            try:
                chunk = self.decoder.decompress(chunk, room + 1)
            except zlib.error:
                raise RejectedBody("invalid_gzip") from None
            if self.decoder.unused_data:
                raise RejectedBody("invalid_gzip")
        if len(chunk) > room:
            raise RejectedBody("response_too_large")
        self.content.extend(chunk)

    def finish(self):
        if self.decoder is not None and not self.decoder.eof:
            raise RejectedBody("invalid_gzip")
        return bytes(self.content)


async def read_api_body(response, limit):
    try:
        body = BoundedBody(response.headers, limit)
        if response.is_stream_consumed:
            # HTTPX test transports may return an already buffered response.
            if len(response.content) > limit:
                raise RejectedBody("response_too_large")
            return response.content
        async for chunk in response.aiter_raw():
            body.append(chunk)
        return body.finish()
    except RejectedBody as error:
        provider, operation = response.extensions.get(API_CONTEXT, ("external", "body"))
        if attempt := response.extensions.get(API_OBSERVATION):
            attempt.outcome = "too_large" if str(error) == "response_too_large" else "invalid_body"
        api_issue(provider, operation, str(error))
        raise httpx.DecodingError(str(error), request=response.request) from None


def api_issue(provider, operation, reason):
    provider_event(provider, operation, reason)


def api_skipped(provider, operation, reason):
    provider_event(provider, operation, reason, skipped=True)


async def request_api(client: httpx.AsyncClient, provider: str, operation: str, method: str, url: str, **kwargs):
    async with stream_api(client, provider, operation, method, url, **kwargs) as response:
        # Error handling and cooldowns use status and headers. Skip bodies on those paths.
        content = b""
        if response.is_success and method.upper() != "HEAD" and response.status_code not in {204, 205}:
            content = await read_api_body(response, API_BODY_LIMITS.get((provider, operation), API_BODY_LIMIT))
        headers = response.headers.copy()
        if "Content-Encoding" in headers:
            del headers["Content-Encoding"]
        if "Content-Length" in headers:
            del headers["Content-Length"]
        return httpx.Response(response.status_code, headers=headers, content=content, request=response.request,
                              extensions={API_CONTEXT: (provider, operation)})


@asynccontextmanager
async def stream_api(client: httpx.AsyncClient, provider: str, operation: str, method: str, url: str, **kwargs):
    headers = httpx.Headers(kwargs.pop("headers", None))
    headers["Accept-Encoding"] = "gzip, identity"
    # HTTPX buffers intermediary responses when following redirects. Steam handles its redirects explicitly.
    kwargs.pop("follow_redirects", None)
    with observe_request(provider, operation) as attempt:
        try:
            async with client.stream(method, url, headers=headers, follow_redirects=False, **kwargs) as response:
                attempt.status = response.status_code
                attempt.retry_after = retry_after_seconds(response.headers.get("Retry-After", ""))
                response.extensions[API_CONTEXT] = (provider, operation)
                response.extensions[API_OBSERVATION] = attempt
                yield response
        except httpx.DecodingError:
            if attempt.outcome is None:
                attempt.outcome = "invalid_body"
            raise
        except httpx.TimeoutException:
            attempt.outcome = "timeout"
            raise
        except (httpx.RequestError, httpx.InvalidURL):
            attempt.outcome = "transport_error"
            raise


def read_json(response: httpx.Response, expected: type | None = None):
    provider, operation = response.extensions.get(API_CONTEXT, ("external", "json"))
    try:
        payload = response.json()
    except ValueError:
        api_issue(provider, operation, "invalid_json")
        raise InvalidAPIResponse("Invalid API JSON") from None
    if expected is not None and not isinstance(payload, expected):
        api_issue(provider, operation, "unexpected_payload")
        raise InvalidAPIResponse("Unexpected API payload")
    return payload
