import unicodedata
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, Field

from .dota import DOTA_APP_ID, dota_rank_name
from .games import FORTNITE_GAME_ID
from .steam import PUBG_APP_ID

PLAYTIME_LEVELS = {"low": "Мало", "medium": "Средне", "high": "Много"}
MAX_PLAYTIME_HOURS = 1_000_000
CONSOLE_GAME_ID_BASE = 2**48


class ReportedPlaytime(BaseModel):
    level: Literal["low", "medium", "high"] | None = None
    hours: int | None = Field(default=None, ge=0, le=MAX_PLAYTIME_HOURS, strict=True)


def title_key(name):
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def registration_games(catalog, steam, links):
    names = {game.app_id: game.name for game in catalog}
    by_name = {}
    for game in sorted(catalog, key=lambda item: (item.app_id < 0, item.app_id)):
        for name in (game.name, *(game.aliases or [])):
            by_name.setdefault(title_key(name), game.app_id)
    found = {}

    def add(game_id, name, minutes, rank=None):
        if game_id not in found:
            found[game_id] = {"id": game_id, "name": name, "minutes": minutes, "rank": rank}
            return
        game = found[game_id]
        if minutes is not None and (game["minutes"] is None or minutes > game["minutes"]):
            game["minutes"] = minutes
        if rank:
            game["rank"] = rank

    ranks = links.game_ranks()
    ranks[DOTA_APP_ID] = dota_rank_name(steam.get("dota_rank_tier"))
    for row in steam.get("games", []):
        game_id = row["appid"]
        name = names.setdefault(game_id, row.get("name") or f"Steam {game_id}")
        by_name.setdefault(title_key(name), game_id)
        total = row.get("playtime_forever") or None
        if total or row.get("playtime_2weeks") or ranks.get(game_id):
            add(game_id, name, total, ranks.get(game_id))
    if estimate := steam.get("dota_match_minutes"):
        if not found.get(DOTA_APP_ID, {}).get("minutes"):
            add(DOTA_APP_ID, names.get(DOTA_APP_ID, "Dota 2"), estimate)
    if links.fortnite and links.fortnite.playtime:
        add(FORTNITE_GAME_ID, names[FORTNITE_GAME_ID], links.fortnite.playtime.total_minutes)
    if links.pubg and links.pubg.data.playtime:
        seconds = sum(links.pubg.data.playtime.mode_seconds.values())
        add(PUBG_APP_ID, names[PUBG_APP_ID], seconds // 60)
    for game_id, rank in ranks.items():
        if game_id in names and (rank or game_id != DOTA_APP_ID):
            add(game_id, names[game_id], None, rank)
    for snapshot, is_psn in ((links.xbox, False), (links.psn, True)):
        if snapshot is None:
            continue
        for title in snapshot.titles:
            minutes = title.minutes if not is_psn else (
                None if title.playtime_seconds is None else title.playtime_seconds // 60
            )
            reported_duration = title.playtime_seconds if is_psn else title.minutes
            if not (title.last_played or reported_duration):
                continue
            key = title_key(title.name)
            if not key:
                continue
            game_id = by_name.get(key)
            if game_id is None:
                digest = sha256(key.encode()).hexdigest()
                # Keep generated IDs outside the Steam range and safe to represent in JS.
                game_id = -(CONSOLE_GAME_ID_BASE + int(digest[:12], 16))
            add(game_id, names.get(game_id, title.name[:160]), minutes)

    return sorted(found.values(), key=lambda row: (
        row["minutes"] is None, -(row["minutes"] or 0), row["name"].casefold(), row["id"],
    ))
