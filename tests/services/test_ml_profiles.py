import unittest

from app.domain.games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from app.persistence.models import Game, GameAccount, GameStats, User, UserGame
from app.services.ml_profiles import bot_game_id, ml_game_id, ml_profile


class MLProfileTests(unittest.TestCase):
    def test_partial_steam_and_fallback(self):
        user = User(id=11, telegram_id=1234, bio="hello", games=[
            UserGame(app_id=570, minutes=0, dota_match_minutes=150, game=Game(name="Dota 2")),
            UserGame(app_id=730, minutes=120, dota_match_minutes=999, recent_minutes=90),
            UserGame(app_id=440, recent_minutes=180),
            UserGame(app_id=42, selected=False, reported_hours=99),
        ])
        self.assertEqual(ml_profile(user), {
            "user_id": 11, "bio": "hello", "manual": [],
            "games": [
                {"game_id": "440", "hours": 3, "recent_minutes": 180},
                {"game_id": "570", "hours": 2.5, "recent_minutes": 0, "name": "Dota 2"},
                {"game_id": "730", "hours": 2, "recent_minutes": 90},
            ],
        })

    def test_external_games(self):
        user = User(id=11, games=[
            UserGame(app_id=VALORANT_GAME_ID, selected=True, reported_hours=120),
            UserGame(app_id=LEAGUE_GAME_ID, selected=True),
            UserGame(app_id=FORTNITE_GAME_ID, selected=True, reported_hours=10),
        ])
        stat = GameStats(account=GameAccount(user_id=11), game_id=FORTNITE_GAME_ID,
                         playtime_minutes=1200, details={"recent_minutes": {"reload": 250}})
        result = ml_profile(user, [stat])
        self.assertEqual(result["manual"], ["riot:league-of-legends"])
        self.assertEqual(result["games"], [
            {"game_id": "epic:fortnite", "hours": 20, "recent_minutes": 0},
            {"game_id": "riot:valorant", "hours": 120, "recent_minutes": 0},
        ])
        with self.assertRaises(ValueError):
            ml_profile(User(id=12), [stat])

    def test_catalog(self):
        for app_id in (570, FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID):
            self.assertEqual(bot_game_id(ml_game_id(app_id)), app_id)
        with self.assertRaises(ValueError):
            bot_game_id("other:game")
