from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StorageKey
from sqlalchemy import JSON, cast, select
from sqlalchemy.dialects.postgresql import JSONB, insert

from app.persistence.models import FSMRecord


class DatabaseStorage(BaseStorage):
    """Interaction state survives restarts and is deleted with the profile."""

    def __init__(self, db):
        self.db = db
        self.builder = DefaultKeyBuilder(with_bot_id=True, with_destiny=True)

    async def set_state(self, key: StorageKey, state=None):
        value = state.state if hasattr(state, "state") else state
        statement = insert(FSMRecord).values(key=self.builder.build(key), telegram_id=key.user_id, state=value)
        async with self.db.session.begin() as session:
            await session.execute(statement.on_conflict_do_update(
                index_elements=[FSMRecord.key], set_={"state": statement.excluded.state},
            ))

    async def get_state(self, key: StorageKey):
        async with self.db.session() as session:
            return await session.scalar(select(FSMRecord.state).where(FSMRecord.key == self.builder.build(key)))

    async def set_data(self, key: StorageKey, data):
        statement = insert(FSMRecord).values(key=self.builder.build(key), telegram_id=key.user_id, data=dict(data))
        async with self.db.session.begin() as session:
            await session.execute(statement.on_conflict_do_update(
                index_elements=[FSMRecord.key], set_={"data": statement.excluded.data},
            ))

    async def get_data(self, key: StorageKey):
        async with self.db.session() as session:
            data = await session.scalar(select(FSMRecord.data).where(FSMRecord.key == self.builder.build(key)))
            return dict(data) if data else {}

    async def update_data(self, key: StorageKey, data):
        statement = insert(FSMRecord).values(key=self.builder.build(key), telegram_id=key.user_id, data=dict(data))
        merged = cast(FSMRecord.data, JSONB).op("||")(cast(statement.excluded.data, JSONB))
        async with self.db.session.begin() as session:
            return await session.scalar(statement.on_conflict_do_update(
                index_elements=[FSMRecord.key], set_={"data": cast(merged, JSON)},
            ).returning(FSMRecord.data))

    async def close(self):
        pass
