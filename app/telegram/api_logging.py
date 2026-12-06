import logging
from asyncio import timeout
from contextvars import ContextVar
from time import monotonic

from aiogram.exceptions import ClientDecodeError, TelegramAPIError, TelegramRetryAfter
from aiogram.methods import GetUpdates


log = logging.getLogger("app.api")
update_api_deadline = ContextVar("telegram_update_api_deadline", default=None)


async def log_telegram_request(make_request, bot, method, *, deadline=None):
    operation = type(method).__name__
    start = monotonic()
    try:
        if isinstance(method, GetUpdates):
            deadline = None
        elif (update_deadline := update_api_deadline.get()) is not None:
            remaining = update_deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            deadline = remaining if deadline is None else min(deadline, remaining)
        async with timeout(deadline):
            result = await make_request(bot, method)
    except (TelegramAPIError, ClientDecodeError, TimeoutError) as error:
        retry = f" retry_after_s={error.retry_after}" if isinstance(error, TelegramRetryAfter) else ""
        log.warning(
            "provider=telegram operation=%s error=%s elapsed_ms=%.0f%s",
            operation, type(error).__name__, (monotonic() - start) * 1000, retry,
        )
        raise
    log.log(
        logging.DEBUG if isinstance(method, GetUpdates) else logging.INFO,
        "provider=telegram operation=%s outcome=ok elapsed_ms=%.0f",
        operation, (monotonic() - start) * 1000,
    )
    return result
