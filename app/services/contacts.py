from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.domain.errors import DomainError
from app.domain.party_search import contact_link
from app.persistence.models import User

CONTACT_MODES = ("telegram", "discord", "both")


@dataclass(frozen=True)
class DiscordIdentity:
    id: int
    username: str

    def payload(self):
        return {"id": str(self.id), "username": self.username}


class ContactService:
    def __init__(self, db=None, lock=None, *, discord_enabled=False):
        self.db = db
        self.lock = lock
        self.discord_enabled = discord_enabled

    @staticmethod
    def identity(user):
        if user and user.discord_id and user.discord_username:
            return DiscordIdentity(user.discord_id, user.discord_username)
        return None

    def mode(self, user):
        if self.discord_enabled and user and user.share_discord and self.identity(user):
            return "both" if user.share_username else "discord"
        return "telegram"

    def permits_telegram(self, user):
        return self.mode(user) != "discord"

    def can_like(self, user, username):
        return bool(username) or self.mode(user) in {"discord", "both"}

    def channels(self, user, username=None, *, lobby=False):
        mode = self.mode(user)
        return {
            "telegram": contact_link(user.telegram_id, username) if mode != "discord" and (username or lobby) else None,
            "discord": self.identity(user).payload() if mode != "telegram" else None,
        }

    @staticmethod
    def validate_mode(mode, identity):
        if mode not in CONTACT_MODES:
            raise DomainError("Выбери Telegram, Discord или оба способа связи.")
        if mode != "telegram" and identity is None:
            raise DomainError("Сначала привяжи и подтверди Discord.")

    def apply(self, session, user, *, mode=None, identity=None, unlink=False):
        if not self.discord_enabled:
            raise DomainError("Привязка Discord пока недоступна.")
        mode = self.mode(user) if mode is None else mode
        if unlink and mode == "discord":
            raise DomainError("Сначала выбери Telegram в способах связи.")
        if unlink:
            mode = "telegram"
        stored = None if unlink else identity or self.identity(user)
        self.validate_mode(mode, stored)
        if identity:
            self.check_available(session, user.telegram_id, identity)
        user.discord_id = stored.id if stored else None
        user.discord_username = stored.username if stored else None
        user.share_username = mode in {"telegram", "both"}
        user.share_discord = mode in {"discord", "both"}
        try:
            session.flush()
        except IntegrityError as error:
            if getattr(getattr(error.orig, "diag", None), "constraint_name", None) == "uq_users_discord_id":
                raise DomainError("Этот Discord уже привязан к другой анкете.") from None
            raise

    @staticmethod
    def check_available(session, telegram_id, identity):
        owner = session.scalar(select(User.telegram_id).where(User.discord_id == identity.id))
        if owner is not None and owner != telegram_id:
            raise DomainError("Этот Discord уже привязан к другой анкете.")

    def update(self, telegram_id, **changes):
        with self.lock, self.db.session.begin() as session:
            user = session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
            if not user or user.banned or user.is_test:
                raise DomainError("Анкета недоступна.")
            self.apply(session, user, **changes)
            return user
