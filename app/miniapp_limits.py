from asyncio import timeout
from aiohttp import web
from sqlalchemy.exc import TimeoutError as PoolTimeout

from .integrations.discord import CALLBACK_PATH
from .overload import AdmissionRejected

WEBAPP_USER = getattr(web, "RequestKey", str)("authenticated_webapp_user")
HEAVY = {"bootstrap", "feed", "react", "undo", "party_state", "party_start", "party_change"}
EXTERNAL = {"import_registration_account", "manage_game_account", "update_photo", "photo", "contact"}
READ_DEADLINE = {"me", "game_accounts", "matches", "likes", "achievements", "party_state",
                 "party_unread", "contact", "get_settings", "photo"}
READ_METHODS = {"GET", "HEAD", "OPTIONS"}
SIDE_EFFECTING_GET = {"bootstrap", "feed", "callback"}


def temporary_failure(reason, *, uncertain=False, performed=False):
    outcome = "unknown" if uncertain else "timeout" if performed else "rejected"
    message = (
        "Результат операции неизвестен. Обнови данные перед повтором."
        if uncertain else "Сервис временно недоступен. Попробуй чуть позже."
    )
    return web.HTTPServiceUnavailable(text=message, headers={
        "Retry-After": "1", "X-AltTab-Reason": reason, "X-AltTab-Outcome": outcome,
    })


def http_admission(protection, authenticate, bot, debug):
    @web.middleware
    async def admission(request, handler):
        callback = request.path == CALLBACK_PATH
        if request.match_info.http_exception is not None or (
            not callback and not request.path.startswith("/miniapp/api/")
        ):
            return await handler(request)
        name = request.match_info.route.handler.__name__
        mutation = request.method not in READ_METHODS
        uncertain = mutation or name in SIDE_EFFECTING_GET or callback
        if callback or name in EXTERNAL:
            lane = "external"
        else:
            lane = "heavy" if name in HEAVY or (name == "edit" and request.method == "POST") else "light"
        group = "media" if name == "photo" else "external" if lane == "external" else "write" if mutation else lane

        # Budget validation before parsing signed data or consulting the database.
        if not protection.admits_authentication("callback" if callback else lane):
            protection.reject("http", lane, "ingress")
            raise temporary_failure("ingress")
        if not callback:
            try:
                if debug:
                    if request.headers.get("X-PartyUp-Debug") != "1":
                        raise web.HTTPUnauthorized()
                    ident = debug.miniapp_debug_telegram_id
                else:
                    user = authenticate(request, bot)
                    request[WEBAPP_USER] = user
                    ident = user.id
            except web.HTTPUnauthorized:
                protection.reject("http", lane, "authentication")
                raise
            retry, reason = protection.quotas.take(ident, group)
            if retry:
                protection.reject("http", lane, reason)
                cls = web.HTTPTooManyRequests if reason == "rate_limit" else web.HTTPServiceUnavailable
                raise cls(text="Слишком много запросов. Попробуй чуть позже.", headers={
                    "Retry-After": str(retry), "X-AltTab-Reason": reason, "X-AltTab-Outcome": "rejected",
                })

        try:
            async with protection.admit("http", lane):
                if name in READ_DEADLINE and request.method in READ_METHODS:
                    async with timeout(protection.read_timeout):
                        return await handler(request)
                return await handler(request)
        except AdmissionRejected as error:
            raise temporary_failure(error.reason) from None
        except PoolTimeout:
            protection.reject("http", lane, "pool_timeout")
            raise temporary_failure("pool_timeout", uncertain=uncertain) from None
        except TimeoutError:
            protection.reject("http", lane, "execution_timeout")
            raise temporary_failure("execution_timeout", uncertain=uncertain, performed=True) from None

    return admission
