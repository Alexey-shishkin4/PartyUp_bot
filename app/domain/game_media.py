"""Stable artwork keys for the rank labels already stored by the integrations."""

import re

from .deadlock import RANKS as DEADLOCK_RANKS
from .dota import DOTA_APP_ID, RANK_NAMES as DOTA_RANKS, STARS
from .games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from .steam import CS2_APP_ID, DEADLOCK_APP_ID, PUBG_APP_ID


def divisions(tiers, suffixes):
    return {f"{tier} {suffix}": f"{tier}-{code}" for tier in tiers for suffix, code in suffixes}


_THREE = tuple((str(i), str(i)) for i in range(1, 4))
_BASIC = ("bronze", "silver", "gold", "platinum", "diamond")
_FORTNITE_DIVISIONS = ("i", "ii", "iii")
_FORTNITE = divisions((*_BASIC, "elite", "champion"), tuple(zip(_FORTNITE_DIVISIONS, _FORTNITE_DIVISIONS)))
for _number, _roman in enumerate(_FORTNITE_DIVISIONS, 1):
    for _tier in (*_BASIC, "elite", "champion"):
        _FORTNITE[f"{_tier} {_number}"] = f"{_tier}-{_roman}"

_RANK_CODES = {
    CS2_APP_ID: {f"faceit {level}": str(level) for level in range(1, 11)} | {"faceit challenger": "challenger"},
    VALORANT_GAME_ID: divisions(("iron", *_BASIC, "ascendant", "immortal"), _THREE) | {"radiant": "radiant"},
    LEAGUE_GAME_ID: {
        f"{tier} {division}": tier
        for tier in ("iron", *_BASIC, "emerald") for division in ("i", "ii", "iii", "iv")
    } | {rank: rank for rank in ("master", "grandmaster", "challenger")},
    DOTA_APP_ID: {
        " ".join((name.casefold(), stars.casefold())).strip(): str(tier)
        for tier, name in enumerate(DOTA_RANKS, 1) for stars in ("", *STARS)
        if tier != len(DOTA_RANKS) or not stars
    },
    FORTNITE_GAME_ID: _FORTNITE | {"unreal": "unreal", "unreal legend": "unreal-legend"},
    PUBG_APP_ID: divisions(_BASIC, tuple((str(i), str(i)) for i in range(1, 6)))
    | divisions(_BASIC, tuple((roman.casefold(), str(i)) for i, roman in enumerate(STARS, 1)))
    | {f"crystal {division}": "crystal" for division in ("1", "2", "3", "4", "i", "ii", "iii", "iv")}
    | {rank: rank for rank in (*_BASIC, "master", "crystal", "survivor")},
    DEADLOCK_APP_ID: {
        " ".join((name.casefold(), division)).strip(): str(tier)
        for tier, name in enumerate(DEADLOCK_RANKS) if tier
        for division in ("", *map(str, range(1, 7)))
    },
}


def rank_entry(game_id, label):
    if not label:
        return None
    key = " ".join(re.sub(r"[_-]", " ", label.casefold()).split())
    return {"id": _RANK_CODES.get(game_id, {}).get(key), "label": label}


def game_entry(game_id, name, rank=None):
    return {"id": game_id if isinstance(game_id, int) else None, "name": name, "rank": rank_entry(game_id, rank)}
