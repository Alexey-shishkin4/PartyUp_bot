import pytest

from app.domain.dota import DOTA_APP_ID
from app.domain.games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from app.domain.party_ranking import lobby_sort_key
from app.domain.ranks import rank_position, ranked_positions
from app.domain.riot import LEAGUE_FLEX, LEAGUE_SOLO
from app.domain.steam import CS2_APP_ID, DEADLOCK_APP_ID, PUBG_APP_ID


@pytest.mark.parametrize(("game_id", "low", "high"), [
    (CS2_APP_ID, "FACEIT 10", "FACEIT Challenger"),
    (VALORANT_GAME_ID, "Diamond 3", "Ascendant 1"),
    (LEAGUE_GAME_ID, "Emerald I", "Diamond IV"),
    (DOTA_APP_ID, "Властелин V", "Божество I"),
    (DEADLOCK_APP_ID, "Ascendant 6", "Eternus 1"),
    (FORTNITE_GAME_ID, "Champion III", "Unreal I"),
    (FORTNITE_GAME_ID, "Unreal III", "Unreal Legend"),
    (PUBG_APP_ID, "Platinum I", "Crystal 4 · 2600 RP"),
    (PUBG_APP_ID, "Gold IV", "Gold 3 · 1920 RP"),
])
def test_rank_scale_preserves_game_specific_tier_and_division_order(game_id, low, high):
    assert rank_position(game_id, low) < rank_position(game_id, high)


def test_rank_positions_keep_modes_and_accept_legacy_labels():
    assert rank_position(VALORANT_GAME_ID, "Iron 1") == 0
    assert rank_position(VALORANT_GAME_ID, "Radiant") == 24
    assert rank_position(LEAGUE_GAME_ID, " emerald_III ") == rank_position(LEAGUE_GAME_ID, "Emerald 3")
    assert rank_position(PUBG_APP_ID, "Gold V") < rank_position(PUBG_APP_ID, "Gold IV")
    assert rank_position(FORTNITE_GAME_ID, "Elite") is None
    assert rank_position(DOTA_APP_ID, "Unranked") is None
    assert rank_position(440, "Gold 1") is None
    assert ranked_positions(FORTNITE_GAME_ID, "Gold I", None, None) == {}
    assert ranked_positions(FORTNITE_GAME_ID, None, None, {
        "reload": {"rank": "Champion III"}, "zero_build": {"rank": None},
    }) == {"reload": rank_position(FORTNITE_GAME_ID, "Champion III")}
    assert ranked_positions(PUBG_APP_ID, "Diamond I", None, {
        "duo-fpp": "Gold 3 · 1920 RP",
    }) == {"duo-fpp": rank_position(PUBG_APP_ID, "Gold III")}


def test_lobby_sort_uses_average_distance_normalized_by_game_and_preserves_newest_on_ties():
    rankings = {
        (1, VALORANT_GAME_ID): {None: 10}, (1, CS2_APP_ID): {None: 0},
        (2, VALORANT_GAME_ID): {None: 6}, (3, VALORANT_GAME_ID): {None: 14},
        (4, VALORANT_GAME_ID): {None: 12}, (5, CS2_APP_ID): {None: 1},
        (6, VALORANT_GAME_ID): {None: 8},
    }
    lobbies = [
        {"id": 1, "game_id": VALORANT_GAME_ID, "members": [{"id": 2}, {"id": 3}]},
        {"id": 2, "game_id": VALORANT_GAME_ID, "members": [{"id": 4, "seats": 1}, {"id": 7, "seats": 3}]},
        {"id": 3, "game_id": CS2_APP_ID, "members": [{"id": 5}]},
        {"id": 4, "game_id": VALORANT_GAME_ID, "members": [{"id": 6}]},
        {"id": 5, "game_id": VALORANT_GAME_ID, "members": [{"id": 8}]},
        {"id": 6, "game_id": 440, "members": [{"id": 9}]},
    ]
    ranked = sorted(lobbies, key=lambda row: lobby_sort_key(row, 1, rankings))
    assert [lobby["id"] for lobby in ranked] == [4, 2, 3, 1, 6, 5]
    unranked = sorted(lobbies, key=lambda row: lobby_sort_key(row, 10, rankings))
    assert [lobby["id"] for lobby in unranked] == [6, 5, 4, 3, 2, 1]


def test_lobby_rank_distance_compares_only_common_modes_and_league_queues():
    ranks = {
        (1, FORTNITE_GAME_ID): {"reload": 12, "zero_build": 20},
        (2, FORTNITE_GAME_ID): {"reload": 14, "zero_build": 24, "og": 12},
        (3, FORTNITE_GAME_ID): {"og": 12},
        (1, LEAGUE_GAME_ID): ranked_positions(LEAGUE_GAME_ID, "Gold II", LEAGUE_SOLO, None),
        (2, LEAGUE_GAME_ID): ranked_positions(LEAGUE_GAME_ID, "Gold II", LEAGUE_FLEX, None),
    }
    lobby = {"id": 1, "game_id": FORTNITE_GAME_ID, "members": [{"id": 2}, {"id": 3}]}
    assert lobby_sort_key(lobby, 1, ranks) == (3 / 24, -1)
    assert lobby_sort_key({**lobby, "game_id": LEAGUE_GAME_ID}, 1, ranks) == (float("inf"), -1)
