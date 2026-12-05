from asyncio import sleep
from functools import wraps

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


async def lock_key(session, namespace, key):
    await session.execute(text(
        "SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':' || :namespace || ':' || :key, 0))"
    ), {"namespace": namespace, "key": str(key)})


def retry_transaction(operation):
    """Retry a complete DB transaction after PostgreSQL has rolled it back."""
    @wraps(operation)
    async def run(*args, **kwargs):
        for attempt in range(3):
            try:
                return await operation(*args, **kwargs)
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) not in {"40001", "40P01"} or attempt == 2:
                    raise
                await sleep(0.01 * 2**attempt)

    return run
