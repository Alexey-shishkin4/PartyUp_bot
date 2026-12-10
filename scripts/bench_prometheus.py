"""Read raw scrape samples for one benchmark phase, without PromQL's lookback fill."""

import asyncio
import json
import math
import time

import httpx

MARKER = "alttab_bench_phase_info"
HEALTH_METRICS = f"up|alttab_ready|{MARKER}"
METRICS = (f"{HEALTH_METRICS}|alttab_(admission_.+|event_loop_lag_.+|db_.+|provider_.+|worker_.+)"
           "|alttab_user_quota_entries|process_(cpu_seconds_total|resident_memory_bytes|virtual_memory_bytes|open_fds|max_fds|start_time_seconds)")
# Allow one missed 1 s scrape and clock/scheduling jitter, but require an actual sample in the window.
MAX_SCRAPE_GAP = 3.0


async def raw_samples(client, instance, start, end, names):
    # The range selector returns original scrape timestamps. query_range would repeat old samples.
    span_ms = max(1, math.ceil((end - start) * 1000) + 2)
    selector = f'{{job="alttab",instance="{instance}",__name__=~"{names}"}}[{span_ms}ms]'
    response = await client.get("/api/v1/query", params={"query": selector, "time": f"{end:.6f}"})
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "success" or payload["data"]["resultType"] != "matrix":
        raise ValueError("Expected a raw Prometheus matrix")
    return payload["data"]["result"]


def phase_series(rows, phase, start, end):
    def in_window(values):
        return [[stamp, value] for stamp, value in values if start <= stamp <= end]

    timestamps = {stamp for row in rows if row["metric"].get("__name__") == MARKER
                  and row["metric"].get("phase") == phase
                  for stamp, value in in_window(row["values"]) if value == "1"}
    series = []
    for row in rows:
        labels = row["metric"]
        name = labels.get("__name__")
        if name == MARKER and labels.get("phase") != phase:
            continue
        values = [[stamp, value] for stamp, value in in_window(row["values"])
                  if stamp in timestamps or name == "up" and value == "0"]
        if values:
            series.append({"metric": labels, "values": values})
    successful = sorted(stamp for row in series if row["metric"].get("__name__") == "up"
                        for stamp, value in row["values"] if value == "1")
    return series, successful


async def wait_for_scrape(client, instance, phase, *, timeout=12):
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    response = await client.get("/-/ready")
                    response.raise_for_status()
                    end = time.time()
                    start = end - MAX_SCRAPE_GAP
                    series, successful = phase_series(
                        await raw_samples(client, instance, start, end, HEALTH_METRICS), phase, start, end,
                    )
                    latest_up = max((sample for row in series if row["metric"].get("__name__") == "up"
                                     for sample in row["values"]), default=None)
                    if successful and latest_up == [successful[-1], "1"] and any(
                        row["metric"].get("__name__") == "alttab_ready" and row["values"][-1] == latest_up
                        for row in series
                    ):
                        return successful[-1]
                except (httpx.HTTPError, KeyError, ValueError):
                    pass
                await asyncio.sleep(.2)
    except TimeoutError as exc:
        raise RuntimeError("Prometheus did not scrape the current ready backend before load") from exc


async def export_phase(client, instance, phase, start, end, baseline, path):
    result = {"phase": phase, "start_epoch": start, "end_epoch": end, "ready_scrape_epoch": baseline,
              "fresh_samples": 0, "max_scrape_gap_seconds": None, "valid": False, "series": []}
    try:
        # A scrape timestamp is taken at its start. An in-window scrape can still be ingesting at 'end'.
        await asyncio.sleep(.6)
        series, timestamps = phase_series(await raw_samples(client, instance, start, end, METRICS), phase, start, end)
        window = [start, *timestamps, end]
        max_gap = max(right - left for left, right in zip(window, window[1:]))
        result.update(series=series, fresh_samples=len(timestamps), max_scrape_gap_seconds=max_gap,
                      valid=bool(timestamps) and max_gap <= MAX_SCRAPE_GAP)
        if not result["valid"]:
            result["error"] = "No fresh in-window scrapes or scrape coverage gap"
    except (httpx.HTTPError, KeyError, ValueError) as error:
        result["error"] = type(error).__name__
    finally:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    return {key: value for key, value in result.items() if key != "series"}
