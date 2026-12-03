import re
from dataclasses import dataclass
from datetime import datetime

from .errors import DomainError


def parse_online_id(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{2,15}", value):
        raise DomainError("Пришли PSN Online ID, который виден в профиле PlayStation.")
    return value


@dataclass(frozen=True)
class PsnTitleData:
    title_id: str
    name: str
    category: str | None
    last_played: datetime | None
    playtime_seconds: int | None


@dataclass(frozen=True)
class PsnSnapshot:
    account_id: str
    online_id: str
    checked_at: datetime
    titles: list[PsnTitleData]


def psn_highlights(titles, limit=5):
    played = (title for title in titles if title.last_played is not None or (title.playtime_seconds or 0) > 0)
    return list(dict.fromkeys(title.name for title in sorted(
        played, key=lambda title: (title.last_played or datetime.min, title.playtime_seconds or 0, title.title_id),
        reverse=True,
    )))[:limit]
