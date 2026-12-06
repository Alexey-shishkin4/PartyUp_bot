import asyncio
import logging
import re
from collections import OrderedDict
from contextlib import nullcontext
from hashlib import sha256
from time import monotonic, time

from aiohttp import web
from sqlalchemy.exc import TimeoutError as PoolTimeout

from .integrations.discord import CALLBACK_PATH
from .overload import AdmissionRejected, ProviderTimeout
from .telegram.ui import MAX_PHOTO_SIZE

WEBAPP_USER = getattr(web, "RequestKey", str)("authenticated_webapp_user")
HEAVY = {"bootstrap", "feed", "react", "undo", "party_state"}
CRITICAL = {"edit", "party_start", "party_change"}
EXTERNAL = {"import_registration_account", "manage_game_account", "update_photo", "contact"}
READ_METHODS = {"GET", "HEAD", "OPTIONS"}
SIGNED_HASH = re.compile(r"(?:^|&)hash=[0-9a-f]{64}(?:&|$)")
log = logging.getLogger(__name__)


def photo_lane(request):
    query = request.query
    if "party" in query or "match" in query or query.get("liked") == "1":
        return "light"
    # Both the prefetch and the default visibility check can run DiscoveryService.feed.
    return "heavy"


def photo_upload_request(request):
    limit = MAX_PHOTO_SIZE + 1
    return request if request.client_max_size == limit else request.clone(client_max_size=limit)


def temporary_failure(reason, *, uncertain=False, performed=False, retry=1):
    outcome = "unknown" if uncertain else "timeout" if performed else "rejected"
    message = (
        "Результат операции неизвестен. Обнови данные перед повтором."
        if uncertain else "Сервис временно недоступен. Попробуй чуть позже."
    )
    return web.HTTPServiceUnavailable(text=message, headers={
        "Retry-After": str(retry), "X-AltTab-Reason": reason, "X-AltTab-Outcome": outcome,
    })


async def finish_write(handler, request, writes):
    # Admission remains owned by the request until the write settles, including after disconnect.
    work = asyncio.create_task(handler(request))
    writes.add(work)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not work.cancelled() and (error := work.exception()) and not isinstance(error, web.HTTPException):
            log.warning("Disconnected HTTP write ended with %s", type(error).__name__)
        raise
    finally:
        writes.discard(work)


def verified_user(request, bot, authenticate, protection, cache):
    scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
    if scheme != "tma" or not raw or len(raw) > 8192 or not SIGNED_HASH.search(raw):
        raise web.HTTPUnauthorized(text="Открой Mini App заново через Telegram.")
    key = sha256(raw.encode()).digest()
    cached = cache.get(key)
    now = monotonic()
    if cached and now < cached[2] and -30 <= time() - cached[1] <= 3600:
        cache.move_to_end(key)
        return cached[0]

    # Only the transport peer is trusted here. A valid signature refunds the per-peer token.
    transport = request.transport
    socket_peer = transport.get_extra_info("peername") if transport else None
    peer = socket_peer[0] if isinstance(socket_peer, tuple) else None
    peers = protection.uncached_peers
    retry, reason = peers.take(peer, "peer")
    tracked = not retry or reason != "quota_store_full"
    if retry and tracked:
        raise temporary_failure("preauth_peer", retry=retry)
    if not protection.admits_authentication("unverified"):
        if tracked:
            peers.refund(peer, "peer")
        raise temporary_failure("preauth_global")
    data = authenticate(request, bot)
    if tracked:
        peers.refund(peer, "peer")
    cache[key] = (data.user, data.auth_date.timestamp(), now + protection.settings.auth_cache_ttl)
    cache.move_to_end(key)
    if len(cache) > protection.settings.auth_cache_capacity:
        cache.popitem(last=False)
    return data.user


def http_admission(protection, authenticate, bot, debug, *, writes=None):
    cache = OrderedDict()
    writes = set() if writes is None else writes

    @web.middleware
    async def admission(request, handler):
        callback = request.path == CALLBACK_PATH
        if request.match_info.http_exception is not None or (
            not callback and not request.path.startswith("/miniapp/api/")
        ):
            return await handler(request)
        name = request.match_info.route.handler.__name__
        mutation = request.method not in READ_METHODS or callback
        if (name in {"import_registration_account", "manage_game_account"} and request.method != "DELETE"
                and request.match_info.get("provider") == "psn"):
            lane = "psn"
        elif callback or name in EXTERNAL:
            lane = "external"
        elif name == "photo":
            lane = photo_lane(request)
        elif name in CRITICAL:
            lane = "critical"
        else:
            lane = "heavy" if name in HEAVY else "light"
        group = "media" if name == "photo" else "external" if lane in {"external", "psn"} else "write" if mutation else lane

        if not callback:
            try:
                if debug:
                    if request.headers.get("X-PartyUp-Debug") != "1":
                        raise web.HTTPUnauthorized()
                    ident = debug.miniapp_debug_telegram_id
                else:
                    user = verified_user(request, bot, authenticate, protection, cache)
                    request[WEBAPP_USER] = user
                    ident = user.id
            except web.HTTPUnauthorized:
                protection.reject("http", lane, "authentication")
                raise
            except web.HTTPServiceUnavailable as error:
                protection.reject("http", lane, error.headers["X-AltTab-Reason"])
                raise
            retry, reason = protection.quotas.take(ident, group)
            if retry:
                protection.reject("http", lane, reason)
                cls = web.HTTPTooManyRequests if reason == "rate_limit" else web.HTTPServiceUnavailable
                raise cls(text="Слишком много запросов. Попробуй чуть позже.", headers={
                    "Retry-After": str(retry), "X-AltTab-Reason": reason, "X-AltTab-Outcome": "rejected",
                })
        if not protection.admits_authentication("callback" if callback else lane):
            protection.reject("http", lane, "ingress")
            raise temporary_failure("ingress")

        try:
            # Photo switches between visibility and media I/O without nesting permits.
            async with nullcontext() if name == "photo" else protection.admit("http", lane):
                if mutation:
                    if not callback and request.can_read_body:
                        body_timeout = protection.settings.admission_body_timeout
                        if name == "update_photo" and request.method == "PUT":
                            request = photo_upload_request(request)
                            body_timeout = protection.settings.admission_upload_timeout
                        try:
                            async with asyncio.timeout(body_timeout):
                                await request.read()
                        except TimeoutError:
                            protection.reject("http", lane, "body_timeout")
                            raise temporary_failure("body_timeout") from None
                    return await finish_write(handler, request, writes)
                async with asyncio.timeout(protection.read_timeout):
                    return await handler(request)
        except AdmissionRejected as error:
            raise temporary_failure(error.reason) from None
        except PoolTimeout:
            protection.reject("http", lane, "pool_timeout")
            raise temporary_failure("pool_timeout", uncertain=mutation) from None
        except (TimeoutError, ProviderTimeout):
            protection.reject("http", lane, "execution_timeout")
            raise temporary_failure("execution_timeout", uncertain=mutation, performed=True) from None

    return admission
