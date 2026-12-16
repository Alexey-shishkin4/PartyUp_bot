"""Backend-facing API. No file-backed profile store or training dependencies."""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path

import numpy as np

from .bio_game_evidence import Catalog
from .encoder import Encoder
from .dto import Profile, Result
from .features import lexical_row, FEATURES, EXTRA_FEATURES
from .ranker import Snapshot, normalized, load_ranker
from .rules import bio_signals, game_profile, weighted_games, BioSignals, GameEvidence


@dataclass(frozen=True)
class PreparedProfile:
    user_id: int
    version: str
    bio: str
    embedding: np.ndarray
    signal: BioSignals
    evidence: GameEvidence
    lexical: tuple
    hours: dict
    lifetime: dict
    recent: dict
    names: dict


def game_key(value):
    if type(value) not in (int, str) or not str(value).strip():
        raise ValueError("Expected a game ID")
    return str(value).strip()


class Recommender:
    def __init__(self, model_dir, *, lexical_path=None, threads=2):
        folder = Path(model_dir)
        manifest = json.loads(Path(__file__).with_name("sha256.json").read_bytes())
        for name, expected in manifest.items():
            with (folder / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Unexpected artifact: {name}")
        raw = Path(lexical_path or folder / "lexical_vocab.json").read_bytes()
        vocab = json.loads(raw)
        self.model_version = "dual-590-" + vocab["version"] + "-" + hashlib.sha256(raw).hexdigest()[:12]
        self.names = vocab["names"]
        self.catalog = Catalog(self.names)
        self.vocabulary = {w: (i, weight) for i, (w, weight) in enumerate(vocab["weights"].items())}
        self.model = load_ranker(folder / "catboost_dual_continued.cbm")
        self.encoder = Encoder(folder / "e5_small", threads)

    def encode_bio(self, bio):
        return self.encoder.encode([bio])[0]

    def prepare_profiles(self, rows):
        rows = list(rows)
        vectors = self.encoder.encode([r.get("bio") for r in rows])
        return [self.prepare_profile(row, embedding=v) for row, v in zip(rows, vectors, strict=True)]

    def prepare_profile(self, user_data: Profile, *, embedding=None) -> PreparedProfile:
        uid = user_data["user_id"]
        if type(uid) is not int:
            raise ValueError("Expected integer user_id")
        games, recent, names = [], {}, {}
        for game in user_data.get("games", ()):
            key = game_key(game["game_id"])
            games.append((key, game["hours"]))
            recent[key] = game.get("recent_minutes", 0)
            if game.get("name"):
                names[key] = str(game["name"])
        row = normalized(dict(id=uid, bio=user_data.get("bio"), games=games,
                              recent=recent, manual=[game_key(x) for x in user_data.get("manual", ())]))
        bio = row["bio"]
        vector = self.encode_bio(bio) if embedding is None else np.array(embedding, np.float32, copy=True)
        if vector.shape != (384,) or not np.isclose(np.linalg.norm(vector), float(bool(bio)), atol=1e-4):
            raise ValueError("Expected unit E5 vector or zeros for absent bio")
        vector.setflags(write=False)
        signal = bio_signals(bio, self.catalog)
        evidence = replace(game_profile(row, self.catalog), manual=row["manual"])
        life, recent = weighted_games(row)
        return PreparedProfile(uid, self.model_version, bio, vector, signal, evidence,
                               lexical_row(signal, self.vocabulary), dict(row["games"]), life, recent, names)

    def snapshot(self, profiles):
        profiles = list(profiles)
        snap = Snapshot(profiles, len(self.vocabulary), self.model_version)
        snap.names = [p.names for p in profiles]
        return snap

    def retrieve(self, viewer, candidates, *, allowed_ids=None, mode="catboost"):
        if mode not in ("games", "dual", "catboost"):
            raise ValueError("Unknown mode")
        if isinstance(candidates, Snapshot):
            snap = candidates
            if type(viewer) is not int or viewer not in snap.index:
                raise ValueError("Pass a viewer ID present in the snapshot")
            uid = viewer
        else:
            uid = viewer.user_id
            snap = self.snapshot([viewer] + [p for p in candidates if p.user_id != uid])
        if snap.version != self.model_version:
            raise ValueError("Incompatible snapshot")
        return snap.inputs(uid, snap.ids if allowed_ids is None else allowed_ids, mode)

    def rank(self, retrieval, *, limit=None, debug=False) -> Result:
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("Expected a nonnegative limit")
        r = retrieval
        snap, q, X = r.snapshot, r.viewer_index, r.matrix
        if snap.version != self.model_version:
            raise ValueError("Incompatible retrieval")
        order = np.arange(len(X))
        scores = None
        if r.mode == "catboost" and len(X):
            scores = self.model.predict(X, thread_count=1)
            if not np.isfinite(scores).all():
                raise ValueError("Invalid CatBoost scores")
            order = np.argsort(-scores, kind="stable")
        elif r.mode == "games":
            scores = X[:, 0]
        results = []
        for pos, j in enumerate(order[:limit], 1):
            i = r.peers[j]
            shared = snap.libraries[q] & snap.libraries[i]
            keys = sorted(shared, key=lambda k: (-min(snap.hours[q][k], snap.hours[i][k]), k))
            item = dict(user_id=snap.ids[i], position=pos, retrieval_position=int(j)+1,
                        score=None if scores is None else float(scores[j]),
                        channel="bio" if X[j, -2] else "games",
                        common_games=[dict(game_id=k, name=snap.names[q].get(k) or
                                           snap.names[i].get(k) or self.names.get(k, k)) for k in keys])
            if debug:
                item["features"] = {k: float(x) if np.isfinite(x) else None
                                    for k, x in zip(FEATURES + EXTRA_FEATURES, X[j], strict=True)}
            results.append(item)
        return dict(model_version=self.model_version, mode=r.mode, recommendations=results,
                    head_size=len(X), tail_bio=list(r.tail_bio), tail_games=list(r.tail_games))

    def recommend(self, viewer, candidates, *, limit=None, debug=False, **kwargs) -> Result:
        return self.rank(self.retrieve(viewer, candidates, **kwargs), limit=limit, debug=debug)
