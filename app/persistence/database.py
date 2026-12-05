import json
from asyncio import to_thread

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import RESOURCES, ROOT

from .models import Game


class Database:
    def __init__(self, url: URL | str):
        url = make_url(url)
        if url.get_backend_name() != "postgresql":
            raise ValueError("PartyUp использует PostgreSQL")
        connect_args = {"timeout": 10}
        if search_path := url.query.get("search_path"):
            connect_args["server_settings"] = {"search_path": search_path}
        self.engine = create_async_engine(
            url.set(drivername="postgresql+asyncpg").difference_update_query(["search_path"]),
            pool_size=8, max_overflow=4, pool_timeout=10, pool_pre_ping=True, connect_args=connect_args,
        )
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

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
