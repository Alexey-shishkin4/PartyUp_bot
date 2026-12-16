import json
from pathlib import Path
import unittest

from partyup_recommender import Recommender


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ml = Recommender(Path(__file__).resolve().parents[1] / "models")

    def game(self, uid):
        return self.ml.prepare_profile(dict(user_id=uid, games=[dict(game_id=570, hours=55)]))

    def test_empty(self):
        for mode in ("games", "dual", "catboost"):
            out = self.ml.recommend(self.game(1), [], mode=mode)
            self.assertEqual(out["recommendations"], [])

    def test_filters(self):
        snap = self.ml.snapshot([self.game(i) for i in range(5)])
        for mode in ("games", "dual", "catboost"):
            out = self.ml.recommend(1, snap, mode=mode, allowed_ids=[1, 4, 99], debug=True)
            json.dumps(out, allow_nan=False)
            self.assertEqual(out["head_size"], 1)
            item = out["recommendations"][0]
            self.assertEqual(item["user_id"], 4)
            self.assertEqual(len(item["features"]), 31)
            self.assertEqual(item["common_games"][0]["game_id"], "570")
        self.assertEqual(self.ml.recommend(1, snap, allowed_ids=[])["head_size"], 0)

    def test_manual(self):
        viewer = self.ml.prepare_profile(dict(user_id=2, manual=["570"]))
        result = self.ml.recommend(viewer, [self.game(1)])["recommendations"][0]
        self.assertEqual(result["channel"], "games")
        self.assertNotIn("features", result)

    def test_tail(self):
        snap = self.ml.snapshot(self.game(i) for i in range(305))
        out = self.ml.recommend(0, snap, limit=10)
        self.assertEqual(len(out["recommendations"]), 10)
        self.assertEqual(out["tail_games"], [301,302,303,304])

    def test_bio(self):
        a,b = self.ml.prepare_profiles([dict(user_id=i,bio="Looking for friendly evening teammates") for i in (1,2)])
        out = self.ml.recommend(a, [a,b])
        self.assertEqual(out["recommendations"][0]["channel"], "bio")
        self.assertEqual(self.ml.recommend(a,[b],mode="games")["head_size"], 0)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            self.ml.prepare_profile(dict(user_id=1),embedding=[1]*384)
        with self.assertRaises(ValueError):
            self.ml.prepare_profile(dict(user_id=1,games=[dict(game_id=1,hours=-1)]))
        with self.assertRaises(ValueError):
            self.ml.snapshot([self.game(1),self.game(1)])
