"""Deterministic arrival mixes and independent actors for Stage 5.3."""

from collections import Counter
from dataclasses import replace
from math import ceil
from random import Random

from scripts.bench_workload import LOBBY_ROUTES, Workload

HEAVY = {"feed": 4, "bootstrap": 2, "party": 1, "party-filter": 1, "party-poll": 2}
WRITES = dict.fromkeys(("patch", "party-create", "party-join", "party-accept", "party-leave", "party-resize"), 1)
MIXED = {
    "party-poll": 41, "feed": 32, "bootstrap": 12, "party": 9, "party-filter": 9,
    "me": 26, "matches": 12, "notices": 20, "telegram": 18, "react": 5, "patch": 11,
    **{route: weight for route, weight in WRITES.items() if route != "patch"},
}
HOT = {"feed": 4, "party-poll": 3, "me": 2, "telegram": 1}
PROVIDERS = {"slow-provider": 4, "me": 3, "notices": 2, "patch": 1}
STRESS_ROUTES = {
    "stress-mixed": set(MIXED), "stress-heavy": set(HEAVY), "stress-isolation": set(HEAVY | WRITES),
    "stress-hot": set(MIXED | HOT), "stress-providers": set(PROVIDERS),
}


def shuffled_routes(weights, rng):
    routes = [route for route, weight in weights.items() for _ in range(weight)]
    while True:
        rng.shuffle(routes)
        yield from routes


def stress_plan(scenario, rate, duration, seed):
    regular = shuffled_routes({"stress-heavy": HEAVY, "stress-isolation": HEAVY,
                               "stress-providers": PROVIDERS}.get(scenario, MIXED), Random(seed))
    writes = shuffled_routes(WRITES, Random(seed + 1))
    hot = shuffled_routes(HOT, Random(seed + 2))
    last_write = 0
    plan = []
    for index in range(ceil(rate * duration)):
        write = int((index + 1) * min(2, rate) / rate)
        if scenario == "stress-isolation" and write > last_write:
            plan.append((next(writes), "ordinary"))
        elif scenario == "stress-hot" and index % 4 == 3:
            plan.append((next(hot), "hot"))
        else:
            plan.append((next(regular), "ordinary"))
        last_write = write
    return plan


class StressActors(Workload):
    def __init__(self, actors, fixtures, plan):
        hot = any(audience == "hot" for _, audience in plan)
        super().__init__(actors[1:] if hot else actors, fixtures)
        self.hot_actor = Workload(actors[:1], {}, hot=True)
        self.plan = plan
        required = Counter(route for route, audience in plan if audience == "ordinary")
        for route in sorted(LOBBY_ROUTES & required.keys()):
            available = len(fixtures.get(route, ()))
            if required[route] > available:
                raise ValueError(f"{route}: {required[route]} requests exceed {available} independent fixtures")

    def pick(self, index, route, now, *, reserve=True):
        audience = self.plan[index][1]
        if audience == "hot":
            job, reason = self.hot_actor.pick(index, route, now, reserve=reserve)
            return replace(job, audience=audience), reason
        return super().pick(index, route, now, reserve=reserve)

    def retry_after(self, job, seconds, now):
        if job.audience != "hot":
            super().retry_after(job, seconds, now)
