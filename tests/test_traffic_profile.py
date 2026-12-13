import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from scripts.bench_traffic_profile import (
    arrival_offsets, export_profile, incremental_samples, parse_profile, profile_summary,
)
from scripts.run_stage54 import batches


def test_exact_arrivals_at_spike_boundaries():
    profile = parse_profile('2:2,4:1,1:2')
    assert arrival_offsets(profile) == [0, .5, 1, 1.5, 2, 2.25, 2.5, 2.75, 3, 4]


@pytest.mark.parametrize('bad', ['0:20', '161:1', '1:2701', '1:1,1:2700', '1:0', '1.5:2',
                                 '2:2:', '1:1,', '160:1000', ''])
def test_invalid_profiles(bad):
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        parse_profile(bad)


def row(index, scheduled, duration, ok=True, sent=True):
    return SimpleNamespace(index=index, scheduled_s=scheduled, schedule_lag_ms=0,
                           scheduled_latency_ms=duration, route='me', ok=ok, sent=sent)


def summarize(rows, duration, elapsed):
    assert elapsed == duration
    return {'offered': len(rows), 'successful': sum(r.ok for r in rows)}


def test_window_cohorts_and_completion_goodput_are_distinct():
    profile = parse_profile('1:1,2:1,1:1')
    rows = [row(3, 2, 100), row(2, 1.5, None, False, False), row(1, 1, 100), row(0, 0, 1500)]
    result = profile_summary(profile, rows, summarize)
    a, b, c = result['segments']
    assert [a['offered'], b['offered'], c['offered']] == [1, 2, 1]
    assert [a['completion_goodput'], b['completion_goodput'], c['completion_goodput']] == [0, 2, 1]
    assert [a['inflight_at_end'], b['inflight_at_end'], c['inflight_at_end']] == [1, 0, 0]


def test_duplicate_or_missing_arrivals_fail():
    profile = parse_profile('2:1')
    with pytest.raises(ValueError):
        profile_summary(profile, [row(0, 0, 1), row(0, .5, 1)], summarize)
    with pytest.raises(ValueError):
        profile_summary(profile, [row(0, 0, 1)], summarize)


def test_default_batches_fit_one_shot_write_fixtures():
    for suite in ('pilot', 'spike', 'soak'):
        for _, _, spec, _ in batches(suite, 2700):
            plan = parse_profile(spec)
            # MIXED has 200 slots, each lobby route exactly one slot.
            assert (len(arrival_offsets(plan)) + 199) // 200 <= 840 // 6


def test_incremental_samples_flushes_on_failure(tmp_path):
    path = tmp_path / 'partial.csv'
    samples = []

    def write(path, batch):
        with path.open('a') as file:
            file.write(','.join(map(str, batch)))

    async def run():
        with pytest.raises(RuntimeError, match='example'):
            async with incremental_samples(path, samples, write):
                samples.extend([1, 2])
                raise RuntimeError('example')

    asyncio.run(run())
    assert path.read_text() == '1,2'


def test_export_chunks_preserve_cross_boundary_gap_and_health(tmp_path, monkeypatch):
    from scripts import bench_traffic_profile as profile

    monkeypatch.setattr(profile, 'SCRAPE_CHUNK_SECONDS', 5)
    calls = []

    async def export(client, instance, phase, left, right, baseline, path):
        calls.append((left, right))
        stamps = [0, 1, 2, 8, 9, 10]  # 6s gap across chunk boundary
        values = [[s, '1'] for s in stamps if left <= s <= right]
        data = {'series': [{'metric': {'__name__': 'up'}, 'values': values},
                           {'metric': {'__name__': 'alttab_worker_up', 'worker': 'polling'},
                            'values': [[s, '0' if s == 8 else '1'] for s, _ in values]}]}
        path.write_text(json.dumps(data))
        return {'valid': True, 'fresh_samples': len(values)}

    monkeypatch.setitem(sys.modules, 'scripts.bench_prometheus',
                        SimpleNamespace(MAX_SCRAPE_GAP=3, export_phase=export))
    path = tmp_path / 'case.json'
    result = asyncio.run(export_profile(None, 'instance', 'phase', 0, 10, -1, path))
    assert calls == [(0, 5), (5, 10)]
    assert result['fresh_samples'] == 6
    assert result['max_scrape_gap_seconds'] == 6
    assert result['health_bad_samples'] == {'alttab_worker_up:polling': 1}
    assert not result['valid']
    assert all((tmp_path / part['file']).exists() for part in result['parts'])


async def test_run_load_continuous_schedule(tmp_path):
    import httpx
    from scripts import load_backend

    args = SimpleNamespace(seed=42, arrival_rate=2, duration=2, requests=None, hot_user=False,
                           max_schedule_lag=1, traffic_profile=((1, 1), (3, 1)))

    async def answer(request):
        return httpx.Response(200, json={'registered': True})

    async with httpx.AsyncClient(base_url='http://127.0.0.1', transport=httpx.MockTransport(answer)) as client:
        rows, result = await load_backend.run_load(
            client, '123:fake', [(1, 2)], {}, args, 'stress-mixed', 8,
            plan=[('me', 'ordinary')] * 4, schedule=arrival_offsets(args.traffic_profile),
            progress_path=tmp_path / 'partial.csv',
        )
    assert len(rows) == result['successful'] == 4
    assert [round(row.scheduled_s, 3) for row in rows] == [0, 1, 1.333, 1.667]
    assert [segment['offered'] for segment in result['traffic_profile']['segments']] == [1, 3]
    assert (tmp_path / 'partial.csv').is_file()


@pytest.mark.parametrize('tail', [0.0017, 0.162, 2.9])
@pytest.mark.parametrize('missing_tail', [False, True])
def test_export_merges_short_tail_without_hiding_gaps(tmp_path, monkeypatch, tail, missing_tail):

    calls = []
    end = 360 + tail
    # One successful scrape every second, offset from the chunk boundary.
    stamps = [i + .5 for i in range(363) if i + .5 <= end]
    if missing_tail:
        stamps = [stamp for stamp in stamps if stamp < 355]

    async def export(client, instance, phase, left, right, baseline, path):
        calls.append((left, right))
        selected = [stamp for stamp in stamps if left <= stamp <= right]
        edges = [left, *selected, right]
        gap = max(b - a for a, b in zip(edges, edges[1:]))
        path.write_text(json.dumps({'series': [
            {'metric': {'__name__': 'up'}, 'values': [[stamp, '1'] for stamp in selected]},
        ]}))
        return {'valid': bool(selected) and gap <= 3, 'fresh_samples': len(selected)}

    monkeypatch.setitem(sys.modules, 'scripts.bench_prometheus',
                        SimpleNamespace(MAX_SCRAPE_GAP=3, export_phase=export))
    result = asyncio.run(export_profile(None, 'instance', 'phase', 0, end, -1, tmp_path / 'case.json'))
    assert calls == [(0, 120), (120, 240), (240, end)]
    assert result['fresh_samples'] == len(stamps)
    assert result['valid'] is not missing_tail
