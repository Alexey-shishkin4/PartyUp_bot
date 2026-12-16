"""Private offline check only. Run from recommendation/."""
import csv
import json
from pathlib import Path
import sys
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from partyup_recommender import Recommender  # noqa: E402

DATA = ROOT.parent / "backend_data"


def dto(row):
    recent = json.loads(row["playtime_2weeks"] or "{}")
    games = json.loads(row["games"])
    for game in games:
        game["recent_minutes"] = recent.get(str(game["game_id"]), 0)
    return dict(user_id=int(row["user_id"]), bio=row["bio"], games=games)


def check():
    csv.field_size_limit(16_000_000)
    with (DATA/"partyup_3000_parity.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = {int(r["user_id"]): r for r in csv.DictReader(stream)}
    with np.load(DATA/"golden.npz") as pack:
        gold = dict(pack)
    with np.load(DATA/"e5_test.npz") as cache:
        np.testing.assert_array_equal(cache["ids"], gold["ids"])
        vectors = cache["vectors"]
    inputs = [dto(rows[i]) for i in gold["ids"]]
    for path in (DATA/"lexical_vocab.json", None):
        engine = Recommender(ROOT/"models", lexical_path=path)
        if path:
            np.testing.assert_allclose(engine.encoder.encode([x["bio"] for x in inputs[:32]]),
                                       vectors[:32], atol=2e-5, rtol=0)
        snap = engine.snapshot(engine.prepare_profile(x, embedding=v)
                               for x, v in zip(inputs, vectors, strict=True))
        if path and "--local-reference" in sys.argv:
            sys.path.insert(0, str(ROOT.parent))
            from checks.input_data import load
            from partyup_v1.ranker import Snapshot
            reference = Snapshot(*load()[:3])
        overlap, metrics = [], []
        pools = features = scores = full = top = 0
        for q, uid in enumerate(snap.ids):
            a, b = gold["offsets"][q:q+2]
            r = engine.retrieve(uid, snap)
            items = engine.rank(r)["recommendations"]
            if path and "--local-reference" in sys.argv:
                queue, peers, X, y_ref = reference.build(uid, snap.ids, engine.model, diagnostics=True)
                np.testing.assert_array_equal(r.peers, peers)
                np.testing.assert_array_equal(r.matrix, X)
                np.testing.assert_array_equal([x["score"] for x in sorted(items, key=lambda x:x["retrieval_position"])], y_ref)
                assert tuple(x["user_id"] for x in items) == queue.main
                assert (r.tail_bio, r.tail_games) == (queue.tail_bio, queue.tail_games)
            order = [snap.index[x["user_id"]] for x in items]
            expected = gold["order"][a:b].tolist()
            overlap.append(len(set(order[:10]) & set(expected[:10])))
            truth = set(map(int,json.loads(rows[uid]["target"]))) & snap.index.keys()
            if truth:
                hits = [j for j,i in enumerate(order[:10]) if snap.ids[i] in truth]
                dcg = sum(1/np.log2(2+j) for j in hits)
                ideal = sum(1/np.log2(2+j) for j in range(min(10,len(truth))))
                metrics.append((dcg/ideal, len(hits)/len(truth)))
            full += order == expected
            top += order[:10] == expected[:10]
            if np.array_equal(r.peers, gold["retrieved"][a:b]):
                pools += 1
                features += int(np.allclose(r.matrix, gold["X"][a:b], atol=2e-6, rtol=0, equal_nan=True))
                y = [x["score"] for x in sorted(items, key=lambda x:x["retrieval_position"])]
                scores += int(np.allclose(y, gold["scores"][a:b], atol=1e-7, rtol=0))
        print(engine.model_version, len(snap.ids), pools, features, scores, full, top)
        print("Mean overlap, query count, nDCG@10, Recall@10", np.mean(overlap), len(metrics), *np.mean(metrics,axis=0))
        if path and (top < 0.98*len(snap.ids) or pools < 0.90*len(snap.ids) or features != pools):
            raise AssertionError("Control mismatch")


if __name__ == "__main__":
    check()
