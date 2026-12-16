"""From the repository root run python -m recommendation.tools.check_bot with both sets of dependencies."""
import json
from pathlib import Path

from app.domain.games import VALORANT_GAME_ID
from app.persistence.models import User, UserGame
from app.services.ml_profiles import bot_game_id, ml_profile
from recommendation.partyup_recommender import Recommender


def main():
    ml = Recommender(Path(__file__).resolve().parents[1] / "models")
    users = [
        User(id=1, bio="Ищу спокойную компанию для вечерних игр",
             games=[UserGame(app_id=VALORANT_GAME_ID, selected=True, reported_hours=900)]),
        User(id=2, games=[UserGame(app_id=VALORANT_GAME_ID, selected=True, reported_hours=120)]),
        User(id=3, bio="Люблю спокойные вечерние игры в хорошей компании"),
        User(id=4, games=[UserGame(app_id=VALORANT_GAME_ID, selected=True)]),
        User(id=5, banned=True, games=[UserGame(app_id=VALORANT_GAME_ID, selected=True)]),
    ]
    rows = json.loads(json.dumps([ml_profile(u) for u in users], allow_nan=False))
    snapshot = ml.snapshot(ml.prepare_profiles(rows))
    allowed = [2, 3, 4]
    for mode in ("games", "dual", "catboost"):
        result = ml.recommend(1, snapshot, allowed_ids=allowed, mode=mode, debug=True)
        json.dumps(result, allow_nan=False)
        items = result["recommendations"]
        ids = [row["user_id"] for row in items]
        assert sorted(ids) == ([2] if mode == "games" else allowed)
        assert not result["tail_games"] and not result["tail_bio"]
        shared = next(row["common_games"] for row in items if row["user_id"] == 2)
        assert bot_game_id(shared[0]["game_id"]) == VALORANT_GAME_ID
        print(mode, ids)


if __name__ == "__main__":
    main()
