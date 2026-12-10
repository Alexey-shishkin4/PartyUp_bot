"""Continuous spike/soak schedule and chunked Prometheus export (benchmark only)."""

import argparse
import asyncio
import json
from bisect import bisect_left
from contextlib import asynccontextmanager
from pathlib import Path

MAX_DURATION = 2700  # keep one-shot lobby fixtures and signed initData within their lifetime
MAX_ARRIVALS = 100_000
SCRAPE_CHUNK_SECONDS = 120


def parse_profile(value):
    try:
        profile = tuple(tuple(map(int, segment.split(':'))) for segment in value.split(','))
        if not profile or any(len(segment) != 2 for segment in profile):
            raise ValueError
        if any(not 1 <= rate <= 160 or not 1 <= seconds <= MAX_DURATION for rate, seconds in profile):
            raise ValueError
        if sum(seconds for _, seconds in profile) > MAX_DURATION:
            raise ValueError
        if sum(rate * seconds for rate, seconds in profile) > MAX_ARRIVALS:
            raise ValueError
    except (ValueError, TypeError) as error:
        raise argparse.ArgumentTypeError('Use RPS:seconds[,RPS:seconds...] (1–160 RPS, <=2700s, <=100000 arrivals)') from error
    return profile


def arrival_offsets(profile):
    offsets = []
    elapsed = 0
    for rate, seconds in profile:
        offsets.extend(elapsed + i / rate for i in range(rate * seconds))
        elapsed += seconds
    return offsets


def profile_summary(profile, samples, summarize):
    """Attribution by planned arrival; also count actual completions and in-flight work.

    Arrival-cohort successful_rps uses the segment length as denominator, not
    completion throughput. completion_goodput measures completions in the window,
    including requests scheduled in earlier windows.
    """
    ordered = sorted(samples, key=lambda row: row.index)
    expected = sum(rate * duration for rate, duration in profile)
    if len(ordered) != expected or any(row.index != i for i, row in enumerate(ordered)):
        raise ValueError('Traffic profile samples do not cover each arrival exactly once')
    starts = sorted(row.scheduled_s + row.schedule_lag_ms / 1000 for row in ordered if row.sent)
    ends = sorted(row.scheduled_s + row.scheduled_latency_ms / 1000 for row in ordered
                  if row.sent and row.scheduled_latency_ms is not None)
    good = sorted(row.scheduled_s + row.scheduled_latency_ms / 1000 for row in ordered
                  if row.ok and row.scheduled_latency_ms is not None)

    def describe(start, end, rows, rate, routes=False):
        duration = end - start
        result = summarize(rows, duration, duration)
        result.update(start_s=start, end_s=end, target_rps=rate,
                      completion_goodput=(bisect_left(good, end) - bisect_left(good, start)) / duration,
                      inflight_at_end=bisect_left(starts, end) - bisect_left(ends, end))
        if routes:
            result['routes'] = {route: summarize([row for row in rows if row.route == route], duration, duration)
                                for route in sorted({row.route for row in rows})}
        return result

    segments, windows = [], []
    start = index = 0
    width = 60 if len(profile) == 1 and profile[0][1] >= 600 else 10
    for rate, duration in profile:
        end = start + duration
        stop = index + rate * duration
        segments.append(describe(start, end, ordered[index:stop], rate, routes=True))
        for left in range(start, end, width):
            right = min(left + width, end)
            lo = index + (left - start) * rate
            hi = index + (right - start) * rate
            windows.append(describe(left, right, ordered[lo:hi], rate))
        start, index = end, stop
    return {'segments': segments, 'windows': windows, 'window_seconds': width,
            'completion_goodput_definition': 'successful completions inside window / window seconds; excludes final drain',
            'segment_latency_definition': 'requests grouped by planned arrival; includes completions after segment end'}


@asynccontextmanager
async def incremental_samples(path, samples, writer):
    """Keep a best-effort partial CSV every minute, without blocking the scheduler."""
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    done = asyncio.Event()

    async def checkpoint():
        offset = 0
        while True:
            try:
                await asyncio.wait_for(done.wait(), timeout=60)
            except TimeoutError:
                pass
            batch = samples[offset:]
            if batch:
                await asyncio.to_thread(writer, path, batch)
                offset += len(batch)
            if done.is_set():
                # More completions may have arrived while the background write ran.
                batch = samples[offset:]
                if batch:
                    await asyncio.to_thread(writer, path, batch)
                return

    task = asyncio.create_task(checkpoint())
    try:
        yield
    finally:
        done.set()
        await task


async def export_profile(client, instance, phase, start, end, baseline, path):
    """Bound the size of each raw Prometheus response; preserve original timestamps.

    The index points to separate raw matrices, not downsampled or lookback-filled data.
    """
    from scripts.bench_prometheus import MAX_SCRAPE_GAP, export_phase

    path = Path(path)
    parts = []
    last = start
    fresh = 0
    gap = 0.0
    valid = True
    health_bad = {}
    health_samples = {}
    health_last = {}
    start_times = set()
    left = start
    while left < end:
        right = min(end, left + SCRAPE_CHUNK_SECONDS)
        # A tiny final remainder cannot be required to contain its own scrape.
        # Merge it into the preceding chunk; still check the global scrape gap.
        if 0 < end - right <= MAX_SCRAPE_GAP:
            right = end
        part = path.with_stem(f'{path.stem}-part-{len(parts) + 1:03d}')
        report = await export_phase(client, instance, phase, left, right, baseline, part)
        data = json.loads(part.read_text(encoding='utf-8'))
        for row in data['series']:
            labels = row['metric']
            name = labels.get('__name__')
            if name == 'process_start_time_seconds':
                start_times.update(value for _, value in row['values'])
            if name not in {'up', 'alttab_ready', 'alttab_db_up', 'alttab_worker_up'}:
                continue
            key = name + (':' + labels['worker'] if 'worker' in labels else '')
            for stamp, value in row['values']:
                if stamp <= health_last.get(key, float('-inf')):
                    continue
                health_last[key] = stamp
                health_samples[key] = health_samples.get(key, 0) + 1
                if float(value) != 1:
                    health_bad[key] = health_bad.get(key, 0) + 1
        stamps = sorted({stamp for row in data['series'] if row['metric'].get('__name__') == 'up'
                         for stamp, value in row['values'] if value == '1'})
        for stamp in stamps:
            if stamp > last:
                fresh += 1
                gap = max(gap, stamp - last)
                last = stamp
            elif stamp == start and fresh == 0:
                fresh += 1
        valid = valid and report['valid']
        parts.append({'file': part.name, **report})
        left = right
    gap = max(gap, end - last)
    result = {'kind': 'chunked_raw', 'phase': phase, 'start_epoch': start, 'end_epoch': end,
              'ready_scrape_epoch': baseline, 'parts': parts, 'fresh_samples': fresh,
               'max_scrape_gap_seconds': gap, 'valid': valid and fresh > 0 and gap <= MAX_SCRAPE_GAP,
              'health_samples': health_samples, 'health_bad_samples': health_bad,
              'process_start_times': sorted(start_times)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result
