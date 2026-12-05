from statistics import fmean

from .ranks import RANK_SPANS


def lobby_sort_key(lobby, viewer_id, rankings):
    game_id = lobby["game_id"]
    viewer = rankings.get((viewer_id, game_id))
    distances = []
    if viewer:
        for member in lobby["members"]:
            ranks = rankings.get((member["id"], game_id), {})
            common = viewer.keys() & ranks.keys()
            if common:
                distances.append(fmean(abs(viewer[mode] - ranks[mode]) for mode in common))
    distance = fmean(distances) / RANK_SPANS[game_id] if distances else float("inf")
    return distance, -lobby["id"]
