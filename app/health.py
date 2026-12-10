"""Process-local readiness and worker progress. Serving a snapshot performs no I/O."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from errno import EHOSTUNREACH, ENETDOWN, ENETUNREACH
from socket import gaierror
from time import monotonic, time

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError, TimeoutError as PoolTimeout

log = logging.getLogger(__name__)
DB_INTERVAL = 5
DB_TIMEOUT = 1
DB_STALE_AFTER = 15
WORKER_FAILURE_THRESHOLD = 3


@dataclass
class WorkerHealth:
    observe_duration: Callable[[float], None]
    clock: Callable[[], float]
    stall_after: float
    running: bool = False
    heartbeat: float | None = None
    deadline: float = 0
    last_result: bool | None = None
    last_result_at: float = 0
    last_success: float = 0
    failures: int = 0
    consecutive_failures: int = 0

    def checkpoint(self, grace=0):
        self.heartbeat = self.clock()
        self.deadline = self.heartbeat + self.stall_after + grace

    def up(self, now):
        return self.running and self.heartbeat is not None and now < self.deadline

    def succeeded(self):
        self.last_result = True
        self.last_result_at = self.clock()
        self.last_success = time()
        self.consecutive_failures = 0
        self.checkpoint()

    def failed(self):
        self.last_result = False
        self.last_result_at = self.clock()
        self.failures += 1
        self.consecutive_failures += 1
        self.checkpoint()

    @contextmanager
    def iteration(self):
        started = self.clock()
        self.checkpoint()
        try:
            yield
        finally:
            self.observe_duration(self.clock() - started)

    def admission(self, admit):
        # Each admission is a new bounded unit of work, including within a paginated batch.
        self.checkpoint()
        return admit()


class Health:
    def __init__(self, iteration_duration, *, clock=monotonic):
        self.iteration_duration = iteration_duration
        self.clock = clock
        self.phase = "starting"
        self.workers = {}

    def register(self, name, *, stall_after=45):
        if name in self.workers:
            raise RuntimeError(f"Worker already registered: {name}")
        worker = WorkerHealth(self.iteration_duration.labels(name).observe, self.clock, stall_after)
        self.workers[name] = worker
        return worker

    def stop(self):
        self.phase = "stopping"

    def snapshot(self):
        now = self.clock()
        workers = {name: worker.up(now) for name, worker in self.workers.items()}
        streaks = {name: worker.consecutive_failures for name, worker in self.workers.items()}
        db = self.workers.get("database_probe")
        db_up = bool(db and db.last_result and db.up(now) and now - db.last_result_at < DB_STALE_AFTER)
        polling = self.workers.get("telegram_polling")
        polling_up = bool(polling and polling.last_success and workers["telegram_polling"]
                          and streaks["telegram_polling"] < WORKER_FAILURE_THRESHOLD)
        ready = (self.phase == "running" and db_up and polling_up and all(workers.values())
                 and all(failures < WORKER_FAILURE_THRESHOLD for failures in streaks.values()))
        return {"ready": ready, "phase": self.phase, "database": db_up, "polling": polling_up, "workers": workers,
                "worker_consecutive_failures": streaks}


def temporary_database_error(error):
    if isinstance(error, (ConnectionError, TimeoutError, gaierror, PoolTimeout)):
        return True
    if isinstance(error, OSError):
        return error.errno in {EHOSTUNREACH, ENETDOWN, ENETUNREACH}
    if isinstance(error, DBAPIError):
        sqlstate = getattr(error.orig, "sqlstate", "") or ""
        return error.connection_invalidated or sqlstate.startswith("08") or sqlstate in {
            "40001", "40P01", "53300", "55P03", "57P01", "57P02", "57P03",
        }
    return False


async def initialize_database(db):
    """Keep the process alive through a temporary PostgreSQL outage during startup."""
    delay = 1
    while True:
        try:
            await db.initialize()
            return
        except (OSError, DBAPIError, PoolTimeout) as error:
            if not temporary_database_error(error):
                raise
        log.warning("PostgreSQL temporarily unavailable during startup")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 15)


async def probe_database(db, worker, *, interval=DB_INTERVAL, timeout=DB_TIMEOUT):
    engine = db.health_engine()
    try:
        while True:
            with worker.iteration():
                try:
                    async with asyncio.timeout(timeout), engine.connect() as connection:
                        await connection.execute(text("SELECT 1"))
                except (SQLAlchemyError, OSError, TimeoutError):
                    worker.failed()
                else:
                    worker.succeeded()
            worker.checkpoint(interval)
            await asyncio.sleep(interval)
    finally:
        await engine.dispose()
