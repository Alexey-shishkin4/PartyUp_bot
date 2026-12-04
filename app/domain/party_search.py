import re
from datetime import timedelta

from .dota import DOTA_APP_ID
from .games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from .steam import CS2_APP_ID, DEADLOCK_APP_ID, PUBG_APP_ID

SEARCH_TIME = timedelta(minutes=60)
REMINDER_WINDOW = timedelta(minutes=5)
CONSENT = "После принятия заявки или объединения участники лобби получат твой Telegram и указанный тобой Discord."
MAX_CAPACITY = 5
GAME_IDS = (
    CS2_APP_ID, VALORANT_GAME_ID, DOTA_APP_ID, FORTNITE_GAME_ID, LEAGUE_GAME_ID, PUBG_APP_ID, DEADLOCK_APP_ID,
    1172470, 381210, 440, 548430, 252490, 230410, 1086940, 739630, 1966720, 105600, 892970,
)


def contact_link(telegram_id, username):
    if re.fullmatch(r"[A-Za-z0-9_]{1,64}", username or ""):
        return {"label": f"@{username}", "url": f"https://t.me/{username}"}
    return {"label": "Открыть Telegram", "url": f"tg://user?id={telegram_id}"}


def statistic_labels(stats):
    result = list(stats["ranks"])
    if stats["minutes"] is not None:
        hours, minutes = divmod(stats["minutes"], 60)
        result.append(f"{hours} ч {minutes} мин")
    if stats["matches"] is not None:
        result.append(f"Матчей: {stats['matches']}")
    return result
