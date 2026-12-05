from sqlalchemy import select

from app.domain.errors import DomainError
from app.domain.xbox import XboxTitleData
from app.persistence.game_stats import replace_account, upsert_titles, writable_user
from app.persistence.models import GameAccount, XboxTitle


class XboxProfiles:
    def __init__(self, db):
        self.db = db

    async def get(self, user_id):
        async with self.db.session() as session:
            return await session.scalar(select(GameAccount).where(
                GameAccount.user_id == user_id, GameAccount.platform == "xbox",
            ))

    async def titles(self, account_id):
        async with self.db.session() as session:
            rows = await session.execute(select(
                XboxTitle.title_id, XboxTitle.name, XboxTitle.platforms, XboxTitle.last_played,
                XboxTitle.minutes, XboxTitle.minutes_retry_at, XboxTitle.stats_activity,
            ).where(XboxTitle.account_id == account_id))
            return [XboxTitleData(*row) for row in rows]

    async def save(self, user_id, snapshot, *, expected):
        async with self.db.session.begin() as session:
            user = await writable_user(session, user_id)
            account = user.game_account("xbox")
            version = (account.id, account.checked_at) if account else None
            if version != expected:
                raise DomainError("Привязка Xbox уже изменилась. Открой «Добавить игры» ещё раз.")
            await self.store(session, user, snapshot)

    @staticmethod
    async def store(session, user, snapshot):
        account = await replace_account(session, user, "xbox", snapshot.xuid)
        account.display_name = snapshot.gamertag
        account.checked_at = snapshot.checked_at
        await upsert_titles(session, account, XboxTitle.__table__, snapshot.titles)

    async def disconnect(self, user_id):
        async with self.db.session.begin() as session:
            user = await writable_user(session, user_id)
            account = user.game_account("xbox")
            if account:
                user.accounts.remove(account)
