import logging
import zlib
from contextlib import asynccontextmanager, contextmanager
from time import monotonic

import httpx


log = logging.getLogger("app.api")
API_CONTEXT = "partyup_api"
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
        api_issue(provider, operation, str(error))
        raise httpx.DecodingError(str(error), request=response.request) from None


def api_issue(provider, operation, reason):
    log.warning("provider=%s operation=%s error=%s", provider, operation, reason)


def api_skipped(provider, operation, reason):
    log.info("provider=%s operation=%s skipped=%s", provider, operation, reason)


@contextmanager
def log_network_errors(provider, operation, method):
    start = monotonic()
    try:
        yield start
    except (httpx.RequestError, httpx.InvalidURL) as error:
        log.warning(
            "provider=%s operation=%s method=%s error=%s elapsed_ms=%.0f",
            provider, operation, method, type(error).__name__, (monotonic() - start) * 1000,
        )
        raise


def log_response(response, provider, operation, method, start):
    response.extensions[API_CONTEXT] = (provider, operation)
    retry_after = response.headers.get("Retry-After", "")
    retry = f" retry_after_s={retry_after}" if (
        len(retry_after) <= 9 and retry_after.isascii() and retry_after.isdecimal()
    ) else ""
    log.log(
        logging.WARNING if response.is_error else logging.INFO,
        "provider=%s operation=%s method=%s status=%d elapsed_ms=%.0f%s",
        provider, operation, method, response.status_code, (monotonic() - start) * 1000, retry,
    )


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
    with log_network_errors(provider, operation, method) as start:
        async with client.stream(method, url, headers=headers, follow_redirects=False, **kwargs) as response:
            log_response(response, provider, operation, method, start)
            yield response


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
