from .deadlock import RANKS as DEADLOCK_RANKS
from .dota import DOTA_APP_ID, RANK_NAMES as DOTA_RANKS
from .games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from .riot import LEAGUE_FLEX, LEAGUE_SOLO
from .steam import CS2_APP_ID, DEADLOCK_APP_ID, PUBG_APP_ID

_ROMAN_DIVISIONS = ("i", "ii", "iii", "iv", "v", "vi")
_BASIC_TIERS = ("bronze", "silver", "gold", "platinum", "diamond")
MODE_RANK_GAMES = (FORTNITE_GAME_ID, PUBG_APP_ID)


def _division_scale(tiers, divisions, *, top=(), tier_only=False):
    ranks = {}
    width = len(divisions)
    for index, name in enumerate(tiers):
        tier = name.casefold()
        start = index * width
        for offset, division in enumerate(divisions):
            ranks[f"{tier} {division}"] = ranks[f"{tier} {_ROMAN_DIVISIONS[division - 1]}"] = start + offset
        if tier_only:
            ranks[tier] = start + (width - 1) / 2
    ranks.update({name.casefold(): len(tiers) * width + index for index, name in enumerate(top)})
    return ranks


RANK_SCALES = {
    CS2_APP_ID: {f"faceit {level}": level - 1 for level in range(1, 11)} | {"faceit challenger": 10},
    VALORANT_GAME_ID: _division_scale(("iron", *_BASIC_TIERS, "ascendant", "immortal"), (1, 2, 3), top=("radiant",)),
    LEAGUE_GAME_ID: _division_scale(
        ("iron", *_BASIC_TIERS[:-1], "emerald", "diamond"), (4, 3, 2, 1),
        top=("master", "grandmaster", "challenger"), tier_only=True,
    ),
    DOTA_APP_ID: _division_scale(DOTA_RANKS[:-1], (1, 2, 3, 4, 5), top=DOTA_RANKS[-1:], tier_only=True),
    DEADLOCK_APP_ID: _division_scale(DEADLOCK_RANKS[1:], (1, 2, 3, 4, 5, 6), tier_only=True),
    FORTNITE_GAME_ID: _division_scale(
        (*_BASIC_TIERS, "elite", "champion", "unreal"), (1, 2, 3), top=("unreal legend",),
    ),
    # Older PUBG snapshots can still contain division V.
    PUBG_APP_ID: _division_scale(
        (*_BASIC_TIERS[:-1], "crystal", "diamond"), (5, 4, 3, 2, 1), top=("master", "survivor"), tier_only=True,
    ),
}
RANK_SCALES[FORTNITE_GAME_ID]["unreal"] = RANK_SCALES[FORTNITE_GAME_ID]["unreal i"]
RANK_SPANS = {game_id: max(scale.values()) - min(scale.values()) for game_id, scale in RANK_SCALES.items()}


def rank_position(game_id, label):
    if not isinstance(label, str):
        return None
    name = label.partition("·")[0].casefold().replace("_", " ").replace("-", " ")
    return RANK_SCALES.get(game_id, {}).get(" ".join(name.split()))


def ranked_positions(game_id, label, scope, mode_ranks):
    if game_id not in MODE_RANK_GAMES:
        position = rank_position(game_id, label)
        queue = scope if game_id == LEAGUE_GAME_ID and scope in (LEAGUE_SOLO, LEAGUE_FLEX) else None
        return {queue: position} if position is not None else {}
    if not isinstance(mode_ranks, dict):
        return {}
    positions = {}
    for mode, value in mode_ranks.items():
        # Fortnite stores a record per mode, while PUBG stores its display label including RP.
        rank = value.get("rank") if isinstance(value, dict) else value
        if (position := rank_position(game_id, rank)) is not None:
            positions[mode] = position
    return positions
