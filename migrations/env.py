from asyncio import run

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.persistence.models import Base


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        connection.exec_driver_sql(
            "SELECT pg_advisory_xact_lock(hashtext(current_schema()), hashtext('partyup'))"
        )
        context.run_migrations()


async def run_online():
    settings = Settings()
    engine = create_async_engine(settings.db_url, poolclass=pool.NullPool,
                                 connect_args={"timeout": settings.postgres_connect_timeout})
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(
        url=Settings().db_url,
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
elif "connection" in context.config.attributes:
    migrate(context.config.attributes["connection"])
else:
    run(run_online())
