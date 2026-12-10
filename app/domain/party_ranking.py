from statistics import fmean

from .ranks import RANK_SPANS


def rank_distance(game_id, viewer, members):
    distances = []
    if viewer:
        for ranks in members:
            common = viewer.keys() & ranks.keys()
            if common:
                distances.append(fmean(abs(viewer[mode] - ranks[mode]) for mode in common))
    return fmean(distances) / RANK_SPANS[game_id] if distances else float("inf")


def lobby_sort_key(lobby, viewer_id, rankings):
    game_id = lobby["game_id"]
    distance = rank_distance(
        game_id, rankings.get((viewer_id, game_id)),
        (rankings.get((member["id"], game_id), {}) for member in lobby["members"]),
    )
    return distance, -lobby["id"]
