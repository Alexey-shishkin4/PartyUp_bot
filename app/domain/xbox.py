from dataclasses import dataclass
from datetime import datetime

from .errors import DomainError


def parse_gamertag(value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= 32 or not value.isprintable() or any(char in value for char in "/\\?()"):
        raise DomainError("Пришли Gamertag Xbox без ссылки. Если есть суффикс #, укажи его тоже.")
    return value


@dataclass(frozen=True)
class XboxTitleData:
    title_id: int
    name: str
    platforms: list[str]
    last_played: datetime | None
    minutes: int | None = None
    minutes_retry_at: datetime | None = None
    stats_activity: datetime | None = None


@dataclass(frozen=True)
class XboxSnapshot:
    xuid: str
    gamertag: str
    checked_at: datetime
    titles: list[XboxTitleData]
    incomplete_stats: bool = False


def xbox_highlights(titles, limit=5):
    played = (title for title in titles if title.last_played is not None or (title.minutes or 0) > 0)
    return list(dict.fromkeys(title.name for title in sorted(
        played, key=lambda title: (title.last_played or datetime.min, title.minutes or 0, title.title_id),
        reverse=True,
    )))[:limit]
