"""Summarize Stage 5.3 artifacts and optionally render its load curves."""

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from itertools import islice
from pathlib import Path
from statistics import median

from scripts.baseline_stage5 import histogram_p95, latency, percentile
from scripts.bench_stress_policy import SLO_MS, assess_stress, is_admission_rejection
from scripts.bench_stress_workload import STRESS_ROUTES


def http_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        yield from (row for row in csv.DictReader(file) if row["recovery"] == "False")


def values(rows, name):
    return [float(row[name]) for row in rows if row[name]]


def limits(name, rows):
    successful = [row for row in rows if row["ok"] == "True"]
    count = len(successful)
    p95 = percentile(values(successful, "ms"), .95, 1)
    target = SLO_MS.get(name)
    return {"n": len(rows), "sent": sum(row["sent"] == "True" for row in rows), "success": count,
            "latency_ms": latency(values(successful, "ms")), "empirical_p95_ms": p95,
            "below_latency_target": p95 is not None and p95 <= target if target else None,
            "success_fraction": count / len(rows), "latency_target_ms": target}


def counter_delta(samples):
    values = [float(value) for _, value in samples]
    return sum(right - left if right >= left else right for left, right in zip(values, values[1:]))


def telemetry(path):
    prom = json.loads(path.read_text(encoding="utf-8"))
    histograms = defaultdict(Counter)
    maxima = defaultdict(dict)
    minima = defaultdict(dict)
    deltas = defaultdict(Counter)
    labels_by_metric = {
        "alttab_admission_peak_waiting": ("lane",), "alttab_admission_active": ("lane",),
        "alttab_db_pool_peak_checked_out": (), "alttab_worker_up": ("worker",),
        "alttab_ready": (), "alttab_db_up": (),
        "alttab_worker_heartbeat_age_seconds": ("worker",), "alttab_worker_failures_total": ("worker",),
        "alttab_provider_requests_total": ("provider", "operation", "status", "outcome"),
        "alttab_provider_imports_total": ("provider", "operation", "outcome"),
        "alttab_admission_rejections_total": ("source", "lane", "reason"),
    }
    for series in prom["series"]:
        labels, samples = series["metric"], series["values"]
        name = labels["__name__"]
        if name in {"alttab_event_loop_lag_seconds_bucket", "alttab_db_pool_acquisition_seconds_bucket",
                    "alttab_db_query_duration_seconds_bucket"} and len(samples) >= 2:
            histograms[name][float(labels["le"])] += counter_delta(samples)
        if name in labels_by_metric:
            key = "/".join(labels.get(label, "") for label in labels_by_metric[name])
            if name.endswith("_total"):
                deltas[name][key] += counter_delta(samples)
            else:
                maxima[name][key] = max(float(value) for _, value in samples)
                minima[name][key] = min(float(value) for _, value in samples)
    return {"fresh": prom["fresh_samples"], "gap_seconds": prom["max_scrape_gap_seconds"],
            "histogram_p95_ms": {name: histogram_p95(buckets) for name, buckets in histograms.items()},
            "maxima": maxima, "minima": minima, "counter_deltas": deltas}


def read_cases(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    cases = json.loads((directory / "summary.json").read_text(encoding="utf-8"))["summary"]
    if len(cases) != len(manifest["cases"]):
        raise ValueError(f"Expected one stress phase per case in {directory}")
    reader = http_rows(directory / "samples.csv")
    for case, meta in zip(cases, manifest["cases"]):
        if "experiment" not in case:
            case["experiment"], case["backend_checks"] = assess_stress(
                case["capacity"], case["check_failures"], case.get("prometheus_scraping"),
            )
        rows = list(islice(reader, case["offered"]))
        identity = case["scenario"], str(case["repetition"])
        if (len(rows) != case["offered"] or sum(row["sent"] == "True" for row in rows) != case["sent"]
                or sum(row["ok"] == "True" for row in rows) != case["successful"]
                or any((row["scenario"], row["repetition"]) != identity for row in rows)
                or case["arrival_rate"] != meta["arrival_rate"]):
            raise ValueError(f"CSV phase and manifest do not agree in {directory}: {identity}")
        case["artifact_directory"] = directory.name
        case["dataset"] = meta["dataset"]["users"]
        case["provider_delay"] = manifest["workload"]["provider_delay_seconds"]
        case["telemetry"] = telemetry(directory / case["prometheus"]["artifact"])
        case["client_quantiles"] = {
            "successful_ms": latency(values([row for row in rows if row["ok"] == "True"], "ms")),
            "rejected_ms": latency(values([row for row in rows if is_admission_rejection(row["status"], row["reason"], row["outcome"], row["route"])
                                           and row.get("expected_provider_fault") != "True"], "ms")),
            "schedule_ms": latency(values(rows, "schedule_lag_ms")),
        }
        attributed = [row for row in rows if row["ok"] == "True" and row["route"] != "telegram"]
        case["client_quantiles"].update({key: latency(values(attributed, column))
                                         for key, column in (("sql_count", "sql"), ("sql_ms", "sql_ms"),
                                                             ("pool_ms", "acquire_ms"))})
        case["unhealthy_samples"] = {name: [label for label, value in entries.items() if value == 0]
                                     for name, entries in case["telemetry"]["minima"].items()
                                     if name in {"alttab_ready", "alttab_db_up", "alttab_worker_up"}
                                     and 0 in entries.values()}
        intervals = [0] * math.ceil(case["offer_seconds"] / 10)
        inflight = []
        for row in rows:
            scheduled = float(row["scheduled_s"])
            if row["sent"] == "True":
                inflight.append((scheduled + float(row["schedule_lag_ms"]) / 1000, 1))
                inflight.append((scheduled + float(row["scheduled_latency_ms"]) / 1000, -1))
            if row["ok"] == "True":
                completion = scheduled + float(row["scheduled_latency_ms"]) / 1000
                if completion < case["offer_seconds"]:
                    intervals[int(completion / 10)] += 1
        active = peak = 0
        for _, change in sorted(inflight):
            active += change
            peak = max(active, peak)
        case["client_peak_inflight"] = peak
        case["success_per_10s"] = intervals
        yield case, rows, manifest, meta
    if next(reader, None) is not None:
        raise ValueError(f"CSV contains unmanifested samples in {directory}")


def environment(manifest, meta):
    result = {k: manifest[k] for k in ("commit", "processor", "python", "docker", "container_limits")}
    return {**result, "postgresql": meta["postgresql"], "settings": meta["pool_admission_settings"]}


def summarize(directories):
    compared = None
    groups = defaultdict(list)
    for directory in directories:
        for case, samples, manifest, meta in read_cases(directory):
            current = environment(manifest, meta)
            if compared is not None and compared != current:
                raise ValueError(f"Incomparable test environments: {directory}")
            compared = current
            key = (case["dataset"], case["scenario"], case["arrival_rate"], case["provider_fault"], case["provider_delay"],
                   case["offer_seconds"], case["concurrency"], meta["dataset"]["actors"], manifest["workload"]["seed"])
            groups[key].append((case, samples))
    result = []
    for key, cases in sorted(groups.items()):
        dataset, scenario, rate, fault, delay, duration, concurrency, actors, seed = key
        route_rows = defaultdict(list)
        only_valid = [case for case, _ in cases if case["experiment"]["valid"]]
        for case, samples in cases:
            if case["experiment"]["valid"]:
                for row in samples:
                    route_rows[row["route"]].append(row)
        routes = {route: limits(route, rows) for route, rows in sorted(route_rows.items())}
        failed = [name for name, row in routes.items() if row["latency_target_ms"] and (
            row["success_fraction"] < .99 or not row["below_latency_target"]
        )]
        missing = sorted((STRESS_ROUTES[scenario] & SLO_MS.keys()) - routes.keys())
        insufficient = sorted(set(missing) | {name for name, row in routes.items()
                              if row["latency_target_ms"] and row["latency_ms"]["p95"] is None})
        # Check every repetition, not just the pooled route statistics.
        per_run_failed = []
        for case, samples in cases:
            by_route = defaultdict(list)
            for row in samples:
                by_route[row["route"]].append(row)
            for name, rows in by_route.items():
                stats = limits(name, rows)
                if name in SLO_MS and (stats["success_fraction"] < .99 or not stats["below_latency_target"]):
                    per_run_failed.append({"repetition": case["repetition"], "route": name})
        candidate = bool(only_valid) and len(only_valid) == len(cases) and all(
            case["backend_checks"]["ok"] and case["experiment"]["telemetry_complete"]
            and case["successful"] >= .99 * case["offered"] and case["recovery"]["seconds"] <= 3
            and not case["unhealthy_samples"] for case in only_valid
        ) and not failed and not per_run_failed and not missing
        result.append({"dataset": dataset, "scenario": scenario, "rate": rate, "provider_fault": fault, "provider_delay": delay,
                       "duration_seconds": duration, "concurrency": concurrency, "actors": actors, "seed": seed,
                       "valid_repetitions": len(only_valid), "repetitions": len(cases), "empirical_slo_met": candidate,
                       "confirmed_slo_met": candidate and not insufficient and len(only_valid) >= 3,
                       "failed_routes": failed, "per_run_failed_routes": per_run_failed,
                       "low_sample_routes": insufficient, "routes": routes,
                       "backend_failed_repetitions": sum(not case["backend_checks"]["ok"] for case in only_valid),
                       "expected_provider_failures": sum(case.get("expected_provider_failures", 0) for case in only_valid),
                       "median_valid_goodput": median([case["successful_rps"] for case in only_valid]) if only_valid else None,
                       "cases": [case for case, _ in cases]})
    return {"environment": compared, "groups": result}


def markdown(result):
    def fmt(value, decimals=1):
        return "—" if value is None else f"{value:.{decimals}f}"

    def middle(cases, metric):
        samples = [value for case in cases if (value := metric(case)) is not None]
        return median(samples) if samples else None

    lines = ["## Realistic mixed", "", "В таблице медианы по измерительно валидным повторам, включая отказы backend. Счётчики суммированы по тем же повторам.", "",
             "| Анкет | Цель, RPS | Валидно | Offered / sent | Sent / success RPS | Успех, % | p50 / p95 / p99, мс | 429 / 503 |",
             "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for row in result["groups"]:
        if row["scenario"] != "stress-mixed":
            continue
        valid = [case for case in row["cases"] if case["experiment"]["valid"]]
        prefix = f"| {row['dataset']} | {row['rate']:g} | {len(valid)}/{len(row['cases'])} |"
        if not valid:
            lines.append(f"{prefix} — | — | — | — | — |")
            continue
        offered, sent, good = (sum(case[key] for case in valid) for key in ("offered", "sent", "successful"))
        percentiles = " / ".join(fmt(middle(valid, lambda case: case["client_quantiles"]["successful_ms"][q]))
                                 for q in ("p50", "p95", "p99"))
        rejections = " / ".join(str(sum(case["rejected"][status] for case in valid)) for status in ("429", "503"))
        sent_rps = middle(valid, lambda case: case["sent_rps"])
        lines.append(f"{prefix} {offered}/{sent} | {fmt(sent_rps)} / {fmt(row['median_valid_goodput'])} | "
                     f"{100 * good / offered:.2f} | {percentiles} | {rejections} |")
    return "\n".join(lines) + "\n"


def plot(result, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    figure, (goodput, delay) = plt.subplots(2, 1, figsize=(9, 8), sharex=True, layout="constrained")
    for dataset in (10000, 100000):
        points = [row for row in result["groups"] if row["dataset"] == dataset and row["scenario"] == "stress-mixed"]
        if not points:
            continue
        xs = [row["rate"] for row in points]
        goodput.plot(xs, [row["median_valid_goodput"] for row in points], "o-", label=f"{dataset:,}")
        quantiles = [[case["client_quantiles"]["successful_ms"]["p95"] for case in row["cases"]
                      if case["experiment"]["valid"] and case["client_quantiles"]["successful_ms"]["p95"] is not None]
                     for row in points]
        delay.plot(xs, [median(samples) if samples else None for samples in quantiles], "o-", label=f"{dataset:,}")
    goodput.set(title="AltTab Stage 5.3 · open-loop realistic mixed", ylabel="Successful requests / s")
    delay.set(xlabel="Offered requests / s", ylabel="Successful p95 (ms)")
    for axis in (goodput, delay):
        axis.legend(title="Profiles")
        axis.grid(alpha=.23)
    figure.savefig(path, dpi=150)
    plt.close(figure)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", type=Path, nargs="+")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--markdown", type=Path)
    parser.add_argument("--plot", type=Path)
    args = parser.parse_args()
    result = summarize(args.directories)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(markdown(result), encoding="utf-8")
    if args.plot:
        plot(result, args.plot)


if __name__ == "__main__":
    main()
