import json
from asyncio import to_thread
from time import monotonic

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool

from app.config import RESOURCES, ROOT
from app.overload import Timing

from .models import Game


class MeasuredPool(AsyncAdaptedQueuePool):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.acquisition = Timing()
        self.timeouts = 0
        self.peak_checked_out = 0

    def connect(self):
        started = monotonic()
        try:
            result = super().connect()
            self.peak_checked_out = max(self.peak_checked_out, self.checkedout())
            return result
        except PoolTimeout:
            self.timeouts += 1
            raise
        finally:
            self.acquisition.add(monotonic() - started)


class Database:
    def __init__(self, url: URL | str, *, settings=None):
        url = make_url(url)
        if url.get_backend_name() != "postgresql":
            raise ValueError("PartyUp использует PostgreSQL")
        connect_args = self.connect_args = {"timeout": settings.postgres_connect_timeout if settings else 10}
        pool_size = settings.postgres_pool_size if settings else 8
        max_overflow = settings.postgres_max_overflow if settings else 4
        self.pool_capacity = pool_size + max_overflow
        if search_path := url.query.get("search_path"):
            connect_args["server_settings"] = {"search_path": search_path}
        self.engine = create_async_engine(
            url.set(drivername="postgresql+asyncpg").difference_update_query(["search_path"]),
            poolclass=MeasuredPool, pool_pre_ping=True, connect_args=connect_args,
            pool_size=pool_size, max_overflow=max_overflow,
            pool_timeout=settings.postgres_pool_timeout if settings else 10,
        )
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.telemetry = None

    def bind_telemetry(self, telemetry):
        if self.telemetry is not None:
            if self.telemetry is not telemetry:
                raise RuntimeError("Database already has a telemetry registry")
            return
        telemetry.attach(self.engine.sync_engine)
        self.telemetry = telemetry

    def health_engine(self):
        # A probe owns one transient connection and never borrows capacity from the application pool.
        return create_async_engine(self.engine.url, poolclass=NullPool, connect_args=self.connect_args)

    def pool_snapshot(self):
        pool = self.engine.pool
        return {"checked_out": pool.checkedout(), "peak_checked_out": pool.peak_checked_out,
                "checked_in": pool.checkedin(), "timeouts": pool.timeouts, "acquisition": pool.acquisition.snapshot()}

    async def initialize(self):
        catalog = json.loads(await to_thread((RESOURCES / "catalog.json").read_text, encoding="utf-8"))
        catalog = [{"slug": f"steam-{game['app_id']}", **game} for game in catalog]
        def upgrade(connection):
            config = Config(str(ROOT / "alembic.ini"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

        async with self.engine.begin() as connection:
            await connection.run_sync(upgrade)
            await connection.execute(
                insert(Game).values(catalog).on_conflict_do_nothing(index_elements=[Game.app_id])
            )

    async def catalog(self):
        async with self.session() as session:
            return list(await session.scalars(select(Game).order_by(Game.name)))
