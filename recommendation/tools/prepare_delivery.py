"""Offline export from the frozen v1 snapshot. Run from recommendation/."""
import csv
import hashlib
import json
import random
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from partyup_recommender.bio_game_evidence import Catalog  # noqa: E402
from partyup_recommender.rules import STOP_WORDS, bio_signals, clean  # noqa: E402

SOURCE = ROOT.parent
OUT = SOURCE / 'backend_data'
CSV = SOURCE / 'data/partyup_ranking_bio_games_3000_with_target.csv'
AGE_REVIEW = re.compile(
    r'\b(?:1[0-7]|20(?:0[89]|1[0-9])|несовершеннолет\w*|малолет\w*|школьни\w*|'
    r'шестнадцат\w*|семнадцат\w*|пятнадцат\w*|четырнадцат\w*|тринадцат\w*)\b|'
    r'\b(?:мне|скоро)\s*(?:нет\s*)?1[0-7]|(?:нет|меньше|до)\s*18\b', re.I)


def freeze(rows, directory, version):
    names = {str(g['game_id']): g['name'] for row in rows for g in json.loads(row['games'])}
    catalog = Catalog(names)
    counts = Counter()
    for row in rows:
        text = bio_signals(clean(row['bio']), catalog).text
        counts.update(set(re.findall(r'[^\W\d_]{3,}', text)) - STOP_WORDS)
    weights = {word: float(np.log1p(len(rows)/df)) for word, df in sorted(counts.items()) if df >= 2}
    payload = {'version': version, 'names': names, 'weights': weights}
    (directory/'lexical_vocab.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf8')
    print(version, len(rows), len(weights), 'tokens', len(names), 'games')


def main():
    csv.field_size_limit(16_000_000)
    OUT.mkdir(exist_ok=True)
    with CSV.open(encoding='utf-8-sig', newline='') as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == len({row['user_id'] for row in rows}) == 3000
    shutil.copyfile(CSV, OUT/'partyup_3000_parity.csv')
    split = json.loads((SOURCE/'data/split_ids.json').read_text())
    for tag, folder in [('train', ROOT/'models'), ('test', OUT)]:
        members = set(split[tag])
        freeze([row for row in rows if int(row['user_id']) in members], folder, 'v1-'+tag)
    rng = random.Random(261216)
    genders = ['male']*2100 + ['female']*900
    rng.shuffle(genders)
    fields = ['user_id', 'gender', 'age', 'playtime_2weeks', 'games', 'bio', 'bio_review_required']
    flagged = 0
    with (OUT/'partyup_3000_backend.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row, gender in zip(rows, genders, strict=True):
            bio = clean(row['bio'])
            review = bool(AGE_REVIEW.search(bio))
            flagged += review
            writer.writerow(dict(user_id=row['user_id'], gender=gender, age=rng.randint(18, 35),
                                 games=row['games'], playtime_2weeks=row['playtime_2weeks'],
                                 bio='' if review else bio, bio_review_required=int(review)))
    print('Review flags:', flagged)
    for file in ('golden.npz', 'e5_test.npz'):
        shutil.copyfile(SOURCE/'checks'/file, OUT/file)
    checksums = {}
    for path in (ROOT/'models').rglob('*'):
        if path.is_file() and path.name != 'sha256.json':
            with path.open('rb') as stream:
                checksums[path.relative_to(ROOT/'models').as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    (ROOT/'models/sha256.json').write_text(json.dumps(checksums, indent=2), encoding='utf8')


if __name__ == '__main__':
    main()
