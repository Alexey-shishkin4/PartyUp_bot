"""Подбор по общим играм, игровому времени и жанрам."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from app.persistence.models import User

VERSION = "steam-playtime-v2"
PLAYTIME_CAP_HOURS = 500
MANUAL_SHARE = 0.10
MANUAL_ONLY_WEIGHT = 0.45
CARD_GAME_LIMIT = 5
PLAYTIME_CAP_LOG = math.log1p(PLAYTIME_CAP_HOURS)


def steam_card_game_ids(games):
    """Rank (app ID, lifetime minutes, recent minutes) for display on a card."""

    def rank(game):
        app_id, lifetime, recent = game
        # Recent minutes are a lower bound when Steam omits lifetime playtime.
        lifetime = max(lifetime, recent)
        history = lifetime / (lifetime + 50 * 60)
        activity_bonus = 1 + 2 * recent / (recent + 5 * 60)
        return (-history * activity_bonus, -recent, -lifetime, app_id)

    played = (game for game in games if game[1] > 0 or game[2] > 0)
    return [game[0] for game in sorted(played, key=rank)[:CARD_GAME_LIMIT]]


def compatible(a: User, b: User) -> bool:
    return (
        a.id != b.id
        and a.active
        and b.active
        and not a.banned
        and not b.banned
        and a.language == b.language
        and a.age_min <= b.age <= a.age_max
        and b.age_min <= a.age <= b.age_max
        and (a.looking_for == "any" or a.looking_for == b.gender)
        and (b.looking_for == "any" or b.looking_for == a.gender)
        and (a.purpose == b.purpose or a.purpose == "both" or b.purpose == "both")
    )


def weights(user: User) -> dict[int, float]:
    return library_weights(game_inputs(user))


def game_inputs(user: User):
    return ((entry.app_id, entry.effective_minutes, entry.recent_minutes, entry.selected)
            for entry in user.games)


def library_weights(games):
    played = {}
    manual = []
    for app_id, minutes, recent_minutes, selected in games:
        if (playtime := max(minutes, recent_minutes)) > 0:
            played[app_id] = playtime
        elif selected:
            manual.append(app_id)
    total = sum(played.values())
    manual_share = (MANUAL_SHARE if total else MANUAL_ONLY_WEIGHT) if manual else 0.0
    # Keep absolute playtime in the signal even when the library contains only one game.
    result = {
        app_id: (1 - manual_share)
        * minutes
        / total
        * min(1.0, math.log1p(minutes / 60) / PLAYTIME_CAP_LOG)
        for app_id, minutes in played.items()
    }
    if manual:
        result.update({app_id: manual_share / len(manual) for app_id in manual})
    return result


def genre_weights(game_weights, games):
    result = defaultdict(float)
    for app_id, weight in game_weights.items():
        genres = games[app_id]
        for genre in genres:
            result[genre] += weight / len(genres)
    return result


def library_signals(games, genres):
    game_weights = library_weights(games)
    return game_weights, genre_weights(game_weights, genres)


@lru_cache(maxsize=2048)
def cached_library_signals(columns, genres):
    return library_signals(zip(*columns), dict(zip(columns[0], genres)))


def schedule_slots(user: User, now: datetime) -> frozenset[int]:
    """Daily local intervals converted at each actual UTC date (including DST).

    Half-hour resolution handles non-integer time-zone offsets. An interval that
    crosses midnight belongs to both local dates; the schedule repeats daily.
    """
    if not user.schedule_set:
        return frozenset()
    base = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return _schedule_slots(user.timezone, user.start_hour, user.end_hour, base)


@lru_cache(maxsize=256)
def _schedule_slots(timezone_name, start, end, base):
    slots = set()
    zone = ZoneInfo(timezone_name)
    for index in range(7 * 48):
        local = (base + timedelta(minutes=30 * index)).astimezone(zone)
        hour = local.hour + local.minute / 60
        inside = start <= hour < end if start < end else hour >= start or hour < end
        if inside:
            slots.add(index)
    return frozenset(slots)


@dataclass(slots=True)
class MatchScore:
    score: float
    time: float
    main_game: float
    other_games: float
    genres: float
    common_game_ids: list[int]
    shared_slots: frozenset[int]

    def payload(self, names, now, timezone_name):
        return {
            "score": self.score,
            "components": {
                "games": round((2 * self.main_game + self.other_games) / 3, 3),
                "main_game": round(self.main_game, 3),
                "other_games": round(self.other_games, 3),
                "genres": round(self.genres, 3),
                "time": self.time,
            },
            "common_games": [names[app_id] for app_id in self.common_game_ids],
            "common_game_ids": self.common_game_ids,
            "next_overlap": next_overlap(self.shared_slots, now, timezone_name),
            "algorithm": VERSION,
            "model": VERSION,
        }


class Matcher:
    def __init__(self, *, library, schedule, now):
        self.now = now
        self.game_weights, self.genre_weights = library
        self.slots = schedule_slots(schedule, now)

    def score(self, library, schedule):
        wb, tb = library
        wa, ta = self.game_weights, self.genre_weights
        shared_games = {app_id: min(wa[app_id], wb[app_id]) for app_id in wa.keys() & wb.keys()}
        common = sorted(shared_games, key=lambda app_id: (-shared_games[app_id], app_id))
        main_score = shared_games[common[0]] if common else 0.0
        other_score = sum(shared_games[app_id] for app_id in common[1:])
        genres_score = sum(min(ta[genre], tb[genre]) for genre in ta.keys() & tb.keys())
        slots = schedule_slots(schedule, self.now)
        shared = self.slots & slots
        time_score = len(shared) / max(len(self.slots), len(slots), 1)
        total = 0.60 * main_score + 0.30 * other_score + 0.10 * genres_score
        return MatchScore(round(100 * total, 1), round(time_score, 3), main_score,
                          other_score, genres_score, common[:5], shared)


def next_overlap(shared, now, timezone_name):
    if not shared:
        return None
    # Choose the next shared window. Group adjacent half-hour slots in UTC,
    # then convert its endpoints to the viewer's time zone.
    base = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    current_slot = int((now - base).total_seconds() // 1800)
    first = min((index for index in shared if index >= current_slot), default=None)
    if first is None:
        return None
    last = first
    while last + 1 in shared:
        last += 1
    zone = ZoneInfo(timezone_name)
    start = (base + timedelta(minutes=30 * first)).astimezone(zone)
    end = (base + timedelta(minutes=30 * (last + 1))).astimezone(zone)
    return {
        "start": start.strftime("%H:%M"),
        "end": end.strftime("%H:%M"),
        "day_offset": (start.date() - now.astimezone(zone).date()).days,
        "ongoing": start <= now,
    }


def score(a: User, b: User, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    catalog = {entry.app_id: entry.game for user in (b, a) for entry in user.games}
    genres = {key: set(game.genres) for key, game in catalog.items()}
    matcher = Matcher(library=library_signals(game_inputs(a), genres), schedule=a, now=now)
    result = matcher.score(library_signals(game_inputs(b), genres), b)
    return result.payload({key: game.name for key, game in catalog.items()}, now, a.timezone)
