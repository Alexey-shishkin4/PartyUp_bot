"""Local smoke test, isolated from Telegram. Prints aggregate counts only."""
import csv
import json
from time import perf_counter
from check_parity import DATA, ROOT, dto, Recommender


def main():
    csv.field_size_limit(16_000_000)
    engine = Recommender(ROOT/"models")
    with (DATA/"partyup_3000_backend.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = [dto(row) for row in csv.DictReader(stream)]
    assert len(rows) == 3000
    start = perf_counter()
    people = engine.prepare_profiles(rows)
    viewer = engine.prepare_profile(dict(user_id=-1, bio="Ищу пати для игры по вечерам с голосом",
                                         games=[dict(game_id="570", hours=950, recent_minutes=250)]))
    snap = engine.snapshot([viewer, *people])
    print("Prepared", len(people), "in seconds", round(perf_counter()-start, 2))
    for mode in ("games", "dual", "catboost"):
        start = perf_counter()
        result = engine.recommend(-1, snap, mode=mode, debug=True)
        elapsed = perf_counter()-start
        json.dumps(result, allow_nan=False)
        ids = [r["user_id"] for r in result["recommendations"]] + result["tail_bio"] + result["tail_games"]
        assert -1 not in ids and len(ids) == len(set(ids)) and result["head_size"] == 300
        print(mode, len(ids), "unique, ms", round(elapsed*1000, 2))


if __name__ == "__main__":
    main()
