from app.domain.errors import DomainError
from app.persistence.game_stats import replace_account, upsert_titles, writable_user
from app.persistence.models import PsnTitle


class PsnProfiles:
    def __init__(self, db):
        self.db = db

    async def save(self, user_id, snapshot, *, expected):
        async with self.db.session.begin() as session:
            user = await writable_user(session, user_id)
            account = user.game_account("psn")
            version = (account.id, account.checked_at) if account else None
            if version != expected:
                raise DomainError("Привязка PSN уже изменилась. Открой «Добавить игры» ещё раз.")
            await self.store(session, user, snapshot)

    @staticmethod
    async def store(session, user, snapshot):
        account = await replace_account(session, user, "psn", snapshot.account_id)
        account.display_name = snapshot.online_id
        account.checked_at = snapshot.checked_at
        await upsert_titles(
            session, account, PsnTitle.__table__, snapshot.titles,
            keep_if_missing=("category", "last_played", "playtime_seconds"),
        )

    async def disconnect(self, user_id):
        async with self.db.session.begin() as session:
            user = await writable_user(session, user_id)
            account = user.game_account("psn")
            if account:
                user.accounts.remove(account)
