import asyncio
import logging
from contextvars import ContextVar
from time import monotonic
from uuid import uuid4

from aiogram import Dispatcher
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.types.update import UpdateTypeLookupError

from app.telemetry import correlation_id

log = logging.getLogger("app.telemetry")
update_outcome = ContextVar("telegram_update_outcome", default=None)


def mark_update_outcome(outcome):
    if update_outcome.get() is not None:
        update_outcome.set(outcome)


class ObservedDispatcher(Dispatcher):
    def __init__(self, *, telemetry, **kwargs):
        super().__init__(**kwargs)
        self.telemetry = telemetry

    async def feed_update(self, bot, update, **kwargs):
        try:
            kind = update.event_type
        except UpdateTypeLookupError:
            kind = "unknown"
        token = correlation_id.set(uuid4().hex)
        marker = update_outcome.set("handled")
        start = monotonic()
        outcome, error_type = "handled", None
        try:
            result = await super().feed_update(bot, update, **kwargs)
            if result is UNHANDLED:
                outcome = "ignored"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as error:
            outcome, error_type = "error", type(error).__name__
            raise
        finally:
            duration = monotonic() - start
            marked = update_outcome.get()
            if outcome in {"handled", "ignored"} and marked != "handled":
                outcome = marked
            try:
                self.telemetry.telegram_updates.labels(kind, outcome).inc()
                self.telemetry.telegram_duration.labels(kind).observe(duration)
                log.info("Telegram update", extra={"event": "telegram_update", "update_type": kind,
                                                   "outcome": outcome, "duration_ms": round(duration * 1000, 3),
                                                   "error_type": error_type})
            finally:
                update_outcome.reset(marker)
                correlation_id.reset(token)
