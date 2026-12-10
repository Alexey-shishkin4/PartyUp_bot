from asyncio import timeout
from contextlib import aclosing
from contextvars import ContextVar
from time import monotonic

from aiohttp import ClientError, ClientResponseError
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    ClientDecodeError, TelegramAPIError, TelegramBadRequest, TelegramConflictError, TelegramEntityTooLarge,
    TelegramForbiddenError, TelegramNetworkError, TelegramNotFound, TelegramRetryAfter, TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import GetUpdates

from app.provider_telemetry import observe_request, provider_event

update_api_deadline = ContextVar("telegram_update_api_deadline", default=None)
API_ERRORS = {
    TelegramBadRequest: 400, TelegramUnauthorizedError: 401, TelegramForbiddenError: 403, TelegramNotFound: 404,
    TelegramConflictError: 409,
}


class ObservedTelegramSession(AiohttpSession):
    async def stream_content(self, *args, **kwargs):
        with observe_request("telegram", "DownloadFile") as attempt:
            try:
                async with aclosing(super().stream_content(*args, **kwargs)) as stream:
                    async for chunk in stream:
                        yield chunk
            except ClientResponseError as error:
                attempt.status = error.status
                raise
            except TimeoutError:
                raise
            except ClientError:
                attempt.outcome = "transport_error"
                raise
            attempt.status = "2xx"


async def log_telegram_request(make_request, bot, method, *, deadline=None):
    operation = type(method).__name__
    polling = isinstance(method, GetUpdates)
    provider = "telegram_polling" if polling else "telegram"
    if polling:
        deadline = None
    elif (update_deadline := update_api_deadline.get()) is not None:
        remaining = update_deadline - monotonic()
        if remaining <= 0:
            provider_event(provider, operation, "request_budget", skipped=True)
            raise TimeoutError
        deadline = remaining if deadline is None else min(deadline, remaining)
    with observe_request(provider, operation, log_success=not polling) as attempt:
        try:
            async with timeout(deadline):
                result = await make_request(bot, method)
        except TelegramRetryAfter as error:
            attempt.status = 429
            if 0 <= error.retry_after < 10**9:
                attempt.retry_after = error.retry_after
            raise
        except TelegramEntityTooLarge:
            attempt.status = 413
            raise
        except TelegramNetworkError as error:
            attempt.outcome = "timeout" if isinstance(error.__cause__, TimeoutError) else "transport_error"
            raise
        except TelegramServerError:
            attempt.status = "5xx"
            raise
        except TelegramAPIError as error:
            attempt.status = API_ERRORS.get(type(error), "none")
            attempt.outcome = "http_error"
            raise
        except ClientDecodeError:
            attempt.outcome = "invalid_response"
            provider_event(provider, operation, "unexpected_payload")
            raise
        attempt.status = "2xx"
        return result
