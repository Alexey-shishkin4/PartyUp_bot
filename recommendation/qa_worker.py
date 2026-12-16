"""Local JSON-lines worker. Run with Python 3.12 from the repository root."""
import csv
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from time import perf_counter

import numpy as np

from recommendation.partyup_recommender import Recommender

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "backend_data"
SOURCE = DATA / "partyup_3000_backend.csv"
MODELS = ROOT / "recommendation" / "models"


def read_catalog(path):
    csv.field_size_limit(16_000_000)
    rows = {}
    cards = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for record in csv.DictReader(stream):
            # Private, negative namespace, independent of order in the CSV.
            uid = -int(record["user_id"]) - 1
            if uid >= 0 or uid in rows:
                raise ValueError("Invalid catalog ID")
            bio = record["bio"] if record["bio_review_required"] == "0" else ""
            recent = json.loads(record["playtime_2weeks"] or "{}")
            games = json.loads(record["games"])
            for game in games:
                game["recent_minutes"] = recent.get(str(game["game_id"]), 0)
            rows[uid] = dict(user_id=uid, bio=bio, games=games)
            top = sorted(games, key=lambda g: -g["hours"])[:5]
            cards[uid] = dict(age=int(record["age"]), gender=record["gender"], bio=bio[:500],
                              games=[(str(g["game_id"]), g.get("name"), g["hours"]) for g in top])
    return rows, cards


class Worker:
    def __init__(self):
        self.engine = Recommender(MODELS)
        self.revision = None
        self.last = {}

    def refresh(self):
        with SOURCE.open("rb") as stream:
            revision = hashlib.file_digest(stream, "sha256").hexdigest()
        if revision == self.revision:
            return
        rows, cards = read_catalog(SOURCE)
        cache = DATA / "qa_vectors.npz"
        key = revision + self.engine.model_version
        vectors = None
        if cache.exists():
            with np.load(cache, allow_pickle=False) as pack:
                if str(pack["key"]) == key:
                    vectors = pack["vectors"]
        if vectors is None:
            vectors = self.engine.encoder.encode([r["bio"] for r in rows.values()])
            with tempfile.NamedTemporaryFile(dir=DATA, delete=False) as tmp:
                np.savez(tmp, key=key, vectors=vectors)
            Path(tmp.name).replace(cache)
        profiles = [self.engine.prepare_profile(row, embedding=v)
                    for row, v in zip(rows.values(), vectors, strict=True)]
        for card in cards.values():
            card["games"] = [[key, name or self.engine.names.get(key, key), hours]
                             for key, name, hours in card["games"]]
        self.cards, self.profiles, self.revision = cards, profiles, revision

    def run(self, viewer, filters, blocked):
        start = perf_counter()
        self.refresh()
        uid = viewer["user_id"]
        old = self.last.get(uid)
        embedding = old[1] if old and old[0] == viewer["bio"] else None
        prepared = self.engine.prepare_profile(viewer, embedding=embedding)
        self.last[uid] = viewer["bio"], prepared.embedding
        blocked = set(blocked)
        allowed = [key for key, card in self.cards.items() if key not in blocked
                   and 18 <= card["age"] <= 99 and filters["age_min"] <= card["age"] <= filters["age_max"]
                   and filters["looking_for"] in ("any", card["gender"])]
        snapshot = self.engine.snapshot([prepared, *self.profiles])
        times = {"snapshot": perf_counter() - start}
        results = {}
        for mode in ("games", "dual", "catboost"):
            start = perf_counter()
            results[mode] = self.engine.recommend(uid, snapshot, allowed_ids=allowed, mode=mode, debug=True)
            times[mode] = perf_counter() - start
        return dict(version=self.engine.model_version, catalog=self.revision, allowed=allowed,
                    cards={key: self.cards[key] for key in allowed}, results=results, seconds=times)


if __name__ == "__main__":
    worker = Worker()
    for line in sys.stdin.buffer:
        try:
            response = json.dumps(worker.run(**json.loads(line)), allow_nan=False)
        except Exception as error:
            response = json.dumps({"error": type(error).__name__})
        print(response, flush=True)
