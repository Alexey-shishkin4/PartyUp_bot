"""Convert loaded bot records to the v1 worker contract without importing ML libraries."""

from collections.abc import Iterable
from typing import TYPE_CHECKING

from app.domain.games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID

if TYPE_CHECKING:
    from app.persistence.models import GameStats, User


_IDS = {
    FORTNITE_GAME_ID: "epic:fortnite",
    LEAGUE_GAME_ID: "riot:league-of-legends",
    VALORANT_GAME_ID: "riot:valorant",
}
_APP_IDS = {key: app_id for app_id, key in _IDS.items()}


def ml_game_id(app_id: int) -> str:
    return _IDS.get(app_id, str(app_id))


def bot_game_id(key: str) -> int:
    """Map a common_games ID back to the catalog, rejecting unknown namespaces."""
    if key in _APP_IDS:
        return _APP_IDS[key]
    if key.isascii() and key.isdecimal() and 0 < int(key) < 2**32:
        return int(key)
    raise ValueError(f"Unknown game ID: {key}")


def ml_profile(user: "User", stats: Iterable["GameStats"] = ()) -> dict:
    """Use the full loaded User.games and optional joined GameStats.account rows."""
    if type(user.id) is not int:
        raise ValueError("A persisted user ID is required")
    linked = {}
    for stat in stats:
        if stat.account.user_id != user.id:
            raise ValueError("GameStats belongs to a different user")
        if stat.game_id in _IDS and stat.playtime_minutes:
            linked[stat.game_id] = max(linked.get(stat.game_id, 0), stat.playtime_minutes)

    entries = {entry.app_id: entry for entry in user.games}
    games, manual = [], []
    for app_id in sorted(entries.keys() | linked.keys()):
        entry = entries.get(app_id)
        key = ml_game_id(app_id)
        # Fortnite's account activity is per mode over 30 days, not Steam's 14 days.
        recent = (entry.recent_minutes or 0) if entry and app_id not in _IDS else 0
        minutes = linked.get(app_id) or (entry.effective_minutes if entry else 0)
        if not minutes and entry and entry.selected:
            minutes = (entry.reported_hours or 0) * 60
        # Partial Steam imports can provide recent time alone, a lower bound on lifetime.
        minutes = max(minutes, recent)
        if minutes:
            game = {"game_id": key, "hours": minutes / 60, "recent_minutes": recent}
            if entry and entry.game:
                game["name"] = entry.game.name
            games.append(game)
        elif entry and entry.selected:
            manual.append(key)
    return {"user_id": user.id, "bio": user.bio or "", "games": games, "manual": manual}
