"""Synthetic workload identities, write fixtures and database invariant checks."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from time import time

from sqlalchemy import insert, select, text

from app.persistence.models import Event, PartyLobby, PartyMember, PartyOffer, User
from scripts.seed_load import BASE

PREFIX = "/miniapp/api/"
ROUTES = {
    "bootstrap": ("GET", "bootstrap"), "feed": ("GET", "feed"), "me": ("GET", "me"),
    "party": ("GET", "party"), "party-filter": ("GET", "party?game=730"),
    "party-poll": ("GET", "party?catalog=0"), "notices": ("GET", "party/notices"),
    "matches": ("GET", "matches"), "patch": ("PATCH", "me"), "react": ("POST", "react"),
    "party-create": ("POST", "party"), "party-join": ("POST", "party/join/{id}"),
    "party-accept": ("POST", "party/accept/{id}"), "party-leave": ("POST", "party/leave/{id}"),
    "party-resize": ("POST", "party/resize/{id}"), "slow-provider": ("PUT", "accounts/fortnite"),
    "telegram": ("POST", "/__bench/telegram"),
}
BASELINE_SUITE = tuple(name for name in ROUTES if name != "slow-provider")
MIXES = {
    "baseline-suite": BASELINE_SUITE,
    "mixed": ["party-poll"] * 5 + ["feed"] * 4 + ["telegram"] * 3 + [
        "party", "party-filter", "bootstrap", "me", "matches", "patch", "notices", "react", "party-create",
        "party-join", "party-accept", "party-leave", "party-resize", "slow-provider",
    ],
    "overload-mixed": ["party-poll"] * 5 + ["feed"] * 2 + ["notices"] * 3,
    "admission-mixed": ["feed"] * 5 + ["bootstrap", "party-poll", "notices", "me", "patch", "party-resize"],
    "hot-user": ["party-poll", "feed", "me", "telegram"],
}
ROUTE_CLASSES = {
    "heavy_read": {"feed", "bootstrap", "party", "party-filter", "party-poll"},
    "light_read": {"notices", "me", "matches"},
    "critical_write": {"patch", "party-create", "party-join", "party-accept", "party-leave", "party-resize"},
    "reaction": {"react"}, "provider": {"slow-provider"}, "telegram": {"telegram"},
}
USER_INTERVALS = {"party-poll": 8, "notices": 8, "slow-provider": 8}
LOBBY_ROUTES = {"party-create", "party-join", "party-accept", "party-leave", "party-resize"}


@dataclass(frozen=True)
class Job:
    index: int
    route: str
    actor: int
    user: int
    target: int | None = None
    audience: str = "ordinary"

    def request(self):
        method, endpoint = ROUTES[self.route]
        path = endpoint if self.route == "telegram" else PREFIX + endpoint.format(id=self.target)
        payload = None
        if self.route == "telegram":
            payload = {"update_id": self.index + 1, "message": {
                "message_id": self.index + 1, "date": int(time()),
                "chat": {"id": self.actor, "type": "private"},
                "from": {"id": self.actor, "is_bot": False, "first_name": "Bench", "username": f"player{self.actor}"},
                "text": "/plusone" if self.index % 3 == 0 else "/id",
                "entities": [{"type": "bot_command", "offset": 0, "length": 8 if self.index % 3 == 0 else 3}],
            }}
        elif self.route == "patch":
            payload = {"bio": f"Synthetic update {self.index}"}
        elif self.route == "react":
            payload = {"target": self.target, "kind": "skip" if self.index % 4 else "like"}
        elif self.route == "party-create":
            payload = {"game_id": 730, "seats": 1, "wanted": 3, "consent": True, "description": "Synthetic bench lobby"}
        elif self.route == "party-join":
            payload = {"seats": 1, "consent": True}
        elif self.route == "party-resize":
            payload = {"seats": 2}
        elif self.route == "slow-provider":
            payload = {"identity": f"Bench{self.actor - BASE:05x}{self.index:05x}"}
        return method, path, payload


class Workload:
    def __init__(self, actors, fixtures, hot=False):
        self.actors = actors
        self.fixtures = fixtures
        self.hot = hot
        self.positions = Counter()
        self.next_allowed = {}

    def pick(self, index, route, now, *, reserve=True):
        position = self.positions[route]
        self.positions[route] += 1
        if route in self.fixtures:
            fixtures = self.fixtures[route][:1] if self.hot else self.fixtures[route]
            if position >= len(fixtures):
                return None, "fixture_exhausted"
            user, actor, target = fixtures[position]
        else:
            user, actor = self.actors[0 if self.hot else position % len(self.actors)]
            target = None
            if route == "react":
                shift = position + 1 if self.hot else position // len(self.actors) + 1
                if shift > 16 or shift >= len(self.actors):
                    return None, "fixture_exhausted"
                target = self.actors[(shift if self.hot else position + shift) % len(self.actors)][0]
        interval = USER_INTERVALS.get(route)
        if interval and not self.hot:
            key = actor, route
            if self.next_allowed.get(key, 0) > now:
                return None, "user_interval"
            if reserve:
                self.next_allowed[key] = now + interval
        return Job(index, route, actor, user, target), None

    def retry_after(self, job, seconds, now):
        if not self.hot and job.route in USER_INTERVALS and seconds:
            key = job.actor, job.route
            self.next_allowed[key] = max(self.next_allowed.get(key, 0), now + seconds)


async def prepare(db, count, routes, now, *, reserve_first=False):
    fixtures = {}
    acceptances = {}
    async with db.session.begin() as session:
        actors = (await session.execute(select(User.id, User.telegram_id).where(
            User.telegram_id >= BASE, User.telegram_id < BASE + count,
        ).order_by(User.telegram_id))).all()
        if len(actors) != count:
            raise RuntimeError("Benchmark actors do not match the seed manifest")
        fixture_actors = actors[1:] if reserve_first else actors
        if routes & LOBBY_ROUTES:
            size = len(fixture_actors) // 6
            if not size:
                raise ValueError("Lobby workloads require at least six actors")
            makers, applicants, leaders, leavers, acceptors, joiners = (fixture_actors[i*size:(i+1)*size] for i in range(6))
            lobbies = list(await session.scalars(insert(PartyLobby).returning(
                PartyLobby.id, sort_by_parameter_order=True), [
                dict(leader_id=user, game_id=730, capacity=5, description="Synthetic write fixture",
                     expires_at=now + timedelta(hours=1)) for user, _ in (*leaders, *acceptors)
            ]))
            await session.execute(insert(PartyMember), [
                dict(user_id=user, lobby_id=lobby, seats=1, joined_at=now, username=f"player{actor}")
                for (user, actor), lobby in (*zip(leaders, lobbies[:size]), *zip(leavers, lobbies[:size]),
                                             *zip(acceptors, lobbies[size:]))
            ])
            offers = list(await session.scalars(insert(PartyOffer).returning(
                PartyOffer.id, sort_by_parameter_order=True), [
                dict(sender_id=user, target_id=lobby, seats=1, created_at=now, username=f"player{actor}")
                for (user, actor), lobby in zip(joiners, lobbies[size:])
            ]))
            acceptances = {offer: (uid, lobby) for offer, (uid, _), lobby in zip(offers, joiners, lobbies[size:])}
            fixtures = {
                "party-create": [(uid, actor, None) for uid, actor in makers],
                "party-join": [(uid, actor, lobby) for (uid, actor), lobby in zip(applicants, lobbies[:size])],
                "party-accept": [(uid, actor, offer) for (uid, actor), offer in zip(acceptors, offers)],
                "party-leave": [(uid, actor, lobby) for (uid, actor), lobby in zip(leavers, lobbies[:size])],
                "party-resize": [(uid, actor, lobby) for (uid, actor), lobby in zip(leaders, lobbies[:size])],
            }
        if "react" in routes:
            for offset in range(0, len(fixture_actors), 300):
                await session.execute(insert(Event), [
                    dict(actor_id=actor[0], target_id=fixture_actors[(i + shift) % len(fixture_actors)][0],
                         kind="impression", created_at=now)
                    for i, actor in enumerate(fixture_actors[offset:offset+300], offset)
                    for shift in range(1, min(17, len(fixture_actors)))
                ])
    return actors, fixtures, acceptances


async def verify_writes(db, samples, acceptances):
    outcomes = {}
    for sample in samples:
        if sample.ok and sample.route in LOBBY_ROUTES | {"react", "patch"}:
            outcomes.setdefault(sample.route, []).append((sample.user, sample.target, sample.result_id))
    queries = {
        "lobby_capacity": """SELECT count(*) FROM (
          SELECT l.id FROM party_lobbies l LEFT JOIN party_members m ON m.lobby_id = l.id
          GROUP BY l.id HAVING COALESCE(sum(m.seats), 0) NOT BETWEEN 1 AND l.capacity
          OR count(*) FILTER (WHERE m.user_id = l.leader_id) <> 1
        ) invalid""",
        "match_has_mutual_likes": """SELECT count(*) FROM matches m WHERE NOT EXISTS (
          SELECT 1 FROM reactions a JOIN reactions b ON a.actor_id = b.target_id AND a.target_id = b.actor_id
          WHERE a.actor_id = m.low_id AND a.target_id = m.high_id AND a.kind = 'like' AND b.kind = 'like'
        )""",
    }
    effects = {
        "react": "EXISTS(SELECT 1 FROM reactions WHERE actor_id = e.uid AND target_id = e.target)",
        "patch": "EXISTS(SELECT 1 FROM users WHERE id = e.uid AND bio LIKE 'Synthetic update %')",
        "party-create": "EXISTS(SELECT 1 FROM party_lobbies WHERE leader_id = e.uid AND id = e.result)",
        "party-join": "EXISTS(SELECT 1 FROM party_offers WHERE sender_id = e.uid AND id = e.result)",
        "party-accept": "NOT EXISTS(SELECT 1 FROM party_offers WHERE id = e.target) AND "
                        "EXISTS(SELECT 1 FROM party_members WHERE user_id = e.peer AND lobby_id = e.lobby)",
        "party-leave": "NOT EXISTS(SELECT 1 FROM party_members WHERE user_id = e.uid AND lobby_id = e.target)",
        "party-resize": "EXISTS(SELECT 1 FROM party_members WHERE user_id = e.uid AND lobby_id = e.target AND seats = 2)",
    }
    async with db.session() as session:
        checks = {name: await session.scalar(text(sql)) == 0 for name, sql in queries.items()}
        for route, rows in outcomes.items():
            expectations = []
            for uid, target, result in set(rows):
                peer, lobby = acceptances.get(target, (None, None)) if route == "party-accept" else (None, None)
                expectations.append(dict(uid=uid, target=target, result=result, peer=peer, lobby=lobby))
            sql = text(f"SELECT bool_and({effects[route]}) FROM jsonb_to_recordset(CAST(:rows AS jsonb)) "
                       "AS e(uid int, target int, result int, peer int, lobby int)")
            checks[route] = await session.scalar(sql, {"rows": json.dumps(expectations)}) is True
    return checks
