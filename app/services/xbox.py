from dataclasses import asdict

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert

from app.domain.errors import DomainError
from app.domain.xbox import XboxTitleData
from app.persistence.game_stats import replace_account, writable_user
from app.persistence.models import GameAccount, XboxTitle


class XboxProfiles:
    def __init__(self, db, lock):
        self.db, self.lock = db, lock

    def get(self, user_id):
        with self.db.session() as session:
            return session.scalar(select(GameAccount).where(
                GameAccount.user_id == user_id, GameAccount.platform == "xbox",
            ))

    def titles(self, account_id):
        with self.db.session() as session:
            rows = session.execute(select(
                XboxTitle.title_id, XboxTitle.name, XboxTitle.platforms, XboxTitle.last_played,
                XboxTitle.minutes, XboxTitle.minutes_retry_at, XboxTitle.stats_activity,
            ).where(XboxTitle.account_id == account_id))
            return [XboxTitleData(*row) for row in rows]

    def save(self, user_id, snapshot, *, expected):
        with self.lock, self.db.session.begin() as session:
            user = writable_user(session, user_id)
            account = user.game_account("xbox")
            version = (account.id, account.checked_at) if account else None
            if version != expected:
                raise DomainError("Привязка Xbox уже изменилась. Открой «Добавить игры» ещё раз.")
            self.store(session, user, snapshot)

    @staticmethod
    def store(session, user, snapshot):
        account = replace_account(session, user, "xbox", snapshot.xuid)
        account.display_name = snapshot.gamertag
        account.checked_at = snapshot.checked_at
        if not snapshot.titles:
            return
        session.flush()
        table = XboxTitle.__table__
        query = insert(table)
        fields = {column.name: query.excluded[column.name] for column in table.columns if not column.primary_key}
        session.execute(query.on_conflict_do_update(
            index_elements=[table.c.account_id, table.c.title_id],
            set_=fields,
            where=tuple_(*(table.c[name] for name in fields)).is_distinct_from(tuple_(*fields.values())),
        ), [{"account_id": account.id, **asdict(title)} for title in snapshot.titles])

    def disconnect(self, user_id):
        with self.lock, self.db.session.begin() as session:
            user = writable_user(session, user_id)
            account = user.game_account("xbox")
            if account:
                user.accounts.remove(account)
