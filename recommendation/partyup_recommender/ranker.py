"""One-viewer reference implementation. The caller owns eligibility and delivery."""

from dataclasses import dataclass
from pathlib import Path
import math
import numpy as np
from catboost import CatBoostRanker
from scipy.sparse import csr_matrix


from .features import BioFeatures, FEATURES, EXTRA_FEATURES
from .rules import (
    BUDGET,
    GAME_HEAD_SIZE,
    clean,
    game_channel,
    shared_claims,
    interleave,
    ranked,
)


@dataclass(frozen=True)
class Retrieval:
    snapshot: "Snapshot"
    viewer_index: int
    peers: np.ndarray
    matrix: np.ndarray
    tail_bio: tuple[int, ...]
    tail_games: tuple[int, ...]
    mode: str

    @property
    def candidate_ids(self):
        return tuple(self.snapshot.ids[i] for i in self.peers)


def load_ranker(path=None):
    path = path or Path(__file__).resolve().parents[1] / "models/catboost_dual_continued.cbm"
    m = CatBoostRanker().load_model(str(path))
    if m.feature_names_ != FEATURES + EXTRA_FEATURES or m.tree_count_ != 590:
        raise ValueError("Wrong CatBoost artifact or feature order")
    return m


def sparse_rows(maps):
    vocab = {g: j for j, g in enumerate(sorted(set().union(*maps)))}
    data, indices, indptr = [], [], [0]
    for row in maps:
        data.extend(row.values())
        indices.extend(vocab[g] for g in row)
        indptr.append(len(data))
    return csr_matrix(
        (np.asarray(data, np.float32), np.asarray(indices, np.int32), np.asarray(indptr, np.int32)),
        shape=(len(maps), len(vocab)),
    )


def normalized(profile):
    games = [(str(g), float(h)) for g, h in profile.get("games", ())]
    recent = {str(g): float(m) for g, m in profile.get("recent", {}).items()}
    if any(not math.isfinite(x) or x < 0 for x in [h for _, h in games] + list(recent.values())):
        raise ValueError("Invalid playtime")
    if len(dict(games)) != len(games):
        raise ValueError("Canonicalize duplicate game IDs first")
    return dict(
        id=profile["id"],
        bio=clean(profile.get("bio") or ""),
        games=[(g, h) for g, h in games if h > 0],
        recent=recent,
        manual=frozenset(map(str, profile.get("manual", ()))),
    )


class Snapshot:
    """Reuse one snapshot across viewers. No target, reactions or Telegram API here."""

    def __init__(self, profiles, width, version):
        self.version = version
        self.ids = [p.user_id for p in profiles]
        self.index = {uid: i for i, uid in enumerate(self.ids)}
        if not profiles or len(self.index) != len(profiles):
            raise ValueError("Empty catalog or duplicate IDs")
        if any(p.version != version for p in profiles):
            raise ValueError("Incompatible prepared profiles")
        self.vectors = np.stack([p.embedding for p in profiles])
        self.bio = BioFeatures(profiles, width)
        self.evidence = [p.evidence for p in profiles]
        self.hours = [p.hours for p in profiles]
        self.libraries = [set(h) for h in self.hours]
        self.h = [p.lifetime for p in profiles]
        self.r = [p.recent for p in profiles]
        self.H, self.R = sparse_rows(self.h), sparse_rows(self.r)
        self.known = [h.keys() | r.keys() for h, r in zip(self.h, self.r)]
        self.sizes = np.array([len(k) for k in self.known], np.float32)

    def cosines(self, q):
        # Use a small GEMM block to match the float32 reduction order of V @ V.T.
        start = q // 8 * 8
        if len(self.ids) - start == 1 and start:
            start -= 1
        return (self.vectors[start : start + 8] @ self.vectors.T)[q - start]

    def inputs(self, viewer_id, allowed_ids, mode):
        """Return internal row positions for diagnostics and the pre-rank feature matrix."""
        q = self.index[viewer_id]
        allowed = np.zeros(len(self.ids), dtype=bool)
        for uid in allowed_ids:
            if uid in self.index:
                allowed[self.index[uid]] = True
        allowed[q] = False
        life = (self.H[q : q + 1] @ self.H.T).toarray()[0]
        recent = (self.R[q : q + 1] @ self.R.T).toarray()[0]
        g = 0.75 * life + 0.25 * recent
        bridges = np.zeros(len(self.ids), dtype=np.int32)
        for i in np.flatnonzero(allowed):
            bridges[i] = len(shared_claims(self.evidence[q], self.evidence[i]))
        games, head = game_channel(g, bridges, allowed)
        raw = self.cosines(q)
        bios = ranked(raw, allowed & self.bio.informative) if self.bio.informative[q] else []
        peers, lanes = interleave(games, bios, head >= GAME_HEAD_SIZE, count=BUDGET)
        if mode == "games":
            ordered = ranked(g, allowed & (g > 0))
            peers = np.asarray(ordered[:BUDGET], dtype=np.int64)
            lanes = {i: "games" for i in peers}
            games, bios = ordered, []
        used = set(peers)
        tail_bio = [i for i in bios if i not in used]
        used.update(tail_bio)
        tail_games = [i for i in games if i not in used]
        both = self.bio.present[q] & self.bio.present[peers]
        common = [self.h[q].keys() & self.h[i].keys() for i in peers]
        logs = [
            max((math.log1p(min(self.hours[q][k], self.hours[i][k])) for k in shared), default=0.0)
            for i, shared in zip(peers, common)
        ]
        weights = [
            max((min(self.h[q][k], self.h[i][k]) for k in shared), default=0.0)
            for i, shared in zip(peers, common)
        ]
        common_r = [len(self.r[q].keys() & self.r[i].keys()) for i in peers]
        n = np.asarray([len(self.known[q] & self.known[i]) for i in peers], dtype=np.float32)
        a, b = self.sizes[q], self.sizes[peers]

        def ratio(d):
            return np.divide(n, d, out=np.zeros_like(n), where=d > 0)

        # Historical contract: column named binary_cosine receives Jaccard, then vice versa.
        base = np.column_stack(
            (
                g[peers],
                life[peers],
                recent[peers],
                list(map(len, common)),
                logs,
                weights,
                common_r,
                np.where(both, raw[peers], np.nan),
                both,
                n,
                ratio(a + b - n),
                ratio(np.sqrt(a * b)),
                ratio(a),
                ratio(b),
                np.zeros(len(peers)),
                np.zeros(len(peers)),
            )
        ).astype(np.float32)
        shared = np.asarray([not self.libraries[q].isdisjoint(self.libraries[i]) for i in peers], bool)
        extra = self.bio.features(q, peers, bridges, lanes, shared)
        X = np.concatenate((base, extra), axis=1)
        return Retrieval(self, q, peers, X, tuple(self.ids[i] for i in tail_bio),
                         tuple(self.ids[i] for i in tail_games), mode)
