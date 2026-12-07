from asyncio import CancelledError, sleep
from functools import wraps

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from .telemetry import RETRY_REASONS


async def lock_key(session, namespace, key):
    await session.execute(text(
        "SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':' || :namespace || ':' || :key, 0))"
    ), {"namespace": namespace, "key": str(key)})


def retry_transaction(operation):
    """Retry a complete DB transaction after PostgreSQL has rolled it back."""
    @wraps(operation)
    async def run(*args, **kwargs):
        telemetry = getattr(getattr(args[0], "db", None), "telemetry", None) if args else None
        reason, outcome = None, "success"
        try:
            for attempt in range(3):
                try:
                    return await operation(*args, **kwargs)
                except DBAPIError as error:
                    retry = RETRY_REASONS.get(getattr(error.orig, "sqlstate", None))
                    if retry is None:
                        raise
                    reason = retry
                    if attempt == 2:
                        outcome = "exhausted"
                        raise
                    await sleep(0.01 * 2**attempt)
                    if telemetry is not None:
                        telemetry.retries.labels(reason, "retry").inc()
        except CancelledError:
            outcome = "cancelled"
            raise
        except BaseException:
            if outcome != "exhausted":
                outcome = "error"
            raise
        finally:
            if reason is not None and telemetry is not None:
                telemetry.retries.labels(reason, outcome).inc()

    return run
