from app.domain.errors import DomainError
from app.persistence.game_stats import replace_account, upsert_titles, writable_user
from app.persistence.models import PsnTitle


class PsnProfiles:
    def __init__(self, db, lock):
        self.db, self.lock = db, lock

    def save(self, user_id, snapshot, *, expected):
        with self.lock, self.db.session.begin() as session:
            user = writable_user(session, user_id)
            account = user.game_account("psn")
            version = (account.id, account.checked_at) if account else None
            if version != expected:
                raise DomainError("Привязка PSN уже изменилась. Открой «Добавить игры» ещё раз.")
            self.store(session, user, snapshot)

    @staticmethod
    def store(session, user, snapshot):
        account = replace_account(session, user, "psn", snapshot.account_id)
        account.display_name = snapshot.online_id
        account.checked_at = snapshot.checked_at
        upsert_titles(
            session, account, PsnTitle.__table__, snapshot.titles,
            keep_if_missing=("category", "last_played", "playtime_seconds"),
        )

    def disconnect(self, user_id):
        with self.lock, self.db.session.begin() as session:
            user = writable_user(session, user_id)
            account = user.game_account("psn")
            if account:
                user.accounts.remove(account)
