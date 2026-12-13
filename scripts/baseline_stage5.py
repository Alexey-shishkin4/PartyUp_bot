"""Reproduce or aggregate the Stage 5.2 serial benchmark matrix."""

import argparse
import csv
import json
import math
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from scripts.bench_workload import BASELINE_SUITE
from scripts.seed_load import DATASETS


def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    failed = []
    for size in args.datasets:
        directory = args.output / str(size)
        cmd = [sys.executable, "-m", "scripts.bench_stack", "--output", str(directory), "--dataset", str(size),
               "--seed", "42", "--actors", str(args.actors), "--concurrency", *map(str, args.concurrency),
               "--repetitions", str(args.repetitions), "--requests", str(args.cycles * len(BASELINE_SUITE)),
               "--baseline-mixed-requests", str(args.mixed_requests), "--scenarios", "baseline-suite"]
        if size >= 50000:
            cmd.append("--baseline-snapshot")
        if args.as_of:
            cmd.extend(("--as-of", args.as_of))
        if subprocess.run(cmd, check=False).returncode:
            failed.append(size)
        if (directory / "summary.json").is_file():
            results = json.loads((directory / "summary.json").read_text(encoding="utf-8"))["summary"]
            if any(not eligible(case) for case in results):
                failed.append(size)
        else:
            failed.append(size)
    if failed:
        raise SystemExit(f"Incomplete or invalid dataset results: {sorted(set(failed))}")


def eligible(case):
    prom = case.get("prometheus", {})
    return (case["capacity"]["valid"] and prom.get("valid") and prom.get("fresh_samples", 0) > 0
            and case["recovery"]["ok"] and all(case["invariants"].values()) and not case["check_failures"])


def percentile(values, q, minimum):
    if len(values) < minimum:
        return None
    values = sorted(values)
    return values[math.ceil(len(values) * q) - 1]


def latency(values):
    return {name: percentile(values, q, threshold) for name, q, threshold in (
        ("p50", .5, 1), ("p95", .95, 60), ("p99", .99, 300),
    )}


def phase_lag(path):
    artifact = json.loads(path.read_text(encoding="utf-8"))
    buckets = Counter()
    for series in artifact["series"]:
        labels, values = series["metric"], series["values"]
        if labels.get("__name__") != "alttab_event_loop_lag_seconds_bucket" or len(values) < 2:
            continue
        delta = float(values[-1][1]) - float(values[0][1])
        if delta >= 0:
            buckets[float(labels["le"])] += delta
    return buckets


def histogram_p95(buckets):
    observations = buckets.get(math.inf, 0)
    if observations < 20:
        return None
    rank = observations * .95
    lower, count = 0, 0
    for bound, upper_count in sorted(buckets.items()):
        if upper_count >= rank:
            return (1000 * (lower if math.isinf(bound) else lower + (bound - lower) * (rank - count) / (upper_count - count)))
        lower, count = bound, upper_count
    return None


def aggregate(directories):
    groups = defaultdict(list)
    excluded = []
    environment = None
    for directory in directories:
        if not (directory / "summary.json").is_file() or not (directory / "manifest.json").is_file():
            excluded.append({"directory": str(directory), "reasons": ["incomplete_artifacts"]})
            continue
        cases = json.loads((directory / "summary.json").read_text(encoding="utf-8"))["summary"]
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if not manifest["cases"]:
            excluded.append({"directory": str(directory), "reasons": ["no_completed_cases"]})
            continue
        identity = {key: manifest.get(key) for key in ("commit", "processor", "machine", "logical_cpus", "docker", "container_limits")}
        identity["postgresql"] = manifest["cases"][0]["postgresql"]
        identity["pool_and_admission"] = {
            key: value for key, value in manifest["cases"][0]["pool_admission_settings"].items()
            if key.startswith(("postgres_", "admission_"))
        }
        if environment is not None and environment != identity:
            raise ValueError(f"Different hardware, backend SHA or pool/admission settings: {directory}")
        environment = identity
        size = manifest["cases"][0]["dataset"]["users"]
        samples = defaultdict(list)
        with (directory / "samples.csv").open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                if row["recovery"] == "False":
                    samples[(row["scenario"], row["phase"], int(row["concurrency"]), int(row["repetition"]))].append(row)
        for case in cases:
            key = case["scenario"], case["phase"] or "", case["concurrency"], case["repetition"]
            label = {"dataset": size, "phase": key[1] or key[0], "concurrency": key[2], "repetition": key[3]}
            if not eligible(case):
                excluded.append({**label, "reasons": case["capacity"]["reasons"], "errors": case["check_failures"]})
                continue
            groups[(size, key[1] or key[0], key[2])].append((case, samples[key], directory))
    output = []
    for (size, phase, concurrency), cases in sorted(groups.items()):
        seconds = sum(case["elapsed_seconds"] for case, _, _ in cases)
        route_samples = defaultdict(list)
        rejected, errors, drops, lag = Counter(), Counter(), Counter(), Counter()
        for case, rows, directory in cases:
            rejected.update(case["rejected"])
            errors.update(case["unexpected_errors"])
            drops.update(case["client_drops"])
            lag.update(phase_lag(directory / case["prometheus"]["artifact"]))
            for row in rows:
                route_samples[row["route"]].append(row)

        def describe(rows):
            good = [row for row in rows if row["ok"] == "True"]
            attributed = [row for row in good if row["route"] != "telegram"]
            return {"n": len(good), "offered": len(rows), "successful_rps": len(good) / seconds,
                    "latency_ms": latency([float(row["ms"]) for row in good]),
                    "sql_count": latency([float(row["sql"]) for row in attributed if row["sql"]]),
                    "sql_ms": latency([float(row["sql_ms"]) for row in attributed if row["sql_ms"]]),
                    "pool_ms": latency([float(row["acquire_ms"]) for row in attributed if row["acquire_ms"]])}

        resource_groups = defaultdict(list)
        for case, _, _ in cases:
            for service, data in case["resources"].items():
                resource_groups[service].append(data)
        resources = {}
        for service, entries in resource_groups.items():
            cpu = [value for entry in entries if (value := entry.get("cpu_percent_one_core", entry.get("mean_cpu_percent_one_core"))) is not None]
            ram = [value for entry in entries if (value := entry.get("rss_peak_bytes", entry.get("memory_peak_bytes"))) is not None]
            resources[service] = {"cpu_percent_one_core_median": median(cpu) if cpu else None, "ram_peak_bytes": max(ram, default=None)}
        output.append({"dataset": size, "phase": phase, "concurrency": concurrency,
                       "repetitions": len(cases), "elapsed_seconds": seconds,
                       "total": describe([row for rows in route_samples.values() for row in rows]),
                       "routes": {name: describe(rows) for name, rows in sorted(route_samples.items())},
                       "rejected": dict(rejected), "errors": dict(errors), "client_drops": dict(drops),
                       "event_loop_p95_ms": histogram_p95(lag), "event_loop_samples": lag.get(math.inf, 0),
                       "resources": resources, "recovery_max_seconds": max(case["recovery"]["seconds"] for case, _, _ in cases)})
    return {"environment": environment, "groups": output, "excluded": excluded}


def markdown(aggregated):
    groups = {(row["dataset"], row["phase"], row["concurrency"]): row for row in aggregated["groups"]}
    sizes = sorted({key[0] for key in groups})

    def fmt(value, digits=1):
        return "—" if value is None else f"{value:.{digits}f}"

    def quantiles(values):
        return " / ".join(fmt(values[key]) for key in ("p50", "p95", "p99"))

    lines = ["## Валидные фазы", "",
             "| Анкет | Фаза | C | Повторы | Успех / предложено | 429 / 503 | Успех/с | p50 / p95 / p99, мс | Lag p95, мс | Recovery max, мс |",
             "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for (size, phase, concurrency), row in groups.items():
        total = row["total"]
        rps = "—" if phase == "cold" else fmt(total["successful_rps"])
        lines.append(f"| {size} | {phase} | {concurrency} | {row['repetitions']} | {total['n']}/{total['offered']} | "
                     f"{row['rejected'].get('429', 0)} / {row['rejected'].get('503', 0)} | {rps} | "
                     f"{quantiles(total['latency_ms'])} | {fmt(row['event_loop_p95_ms'], 2)} | {fmt(row['recovery_max_seconds'] * 1000)} |")

    for concurrency in sorted({key[2] for key in groups}):
        lines += ["", f"### Маршруты при C={concurrency}", "",
                  "Тёплая фаза. В ячейке указаны успешные наблюдения и p50 / p95 / p99 в мс.", "",
                  "| Операция | " + " | ".join(str(size) for size in sizes) + " |",
                  "|---|" + "---:|" * len(sizes)]
        for route in BASELINE_SUITE:
            cells = []
            for size in sizes:
                measurement = groups.get((size, "warm", concurrency), {}).get("routes", {}).get(route)
                cells.append(f"{measurement['n']} · {quantiles(measurement['latency_ms'])}" if measurement else "—")
            lines.append(f"| `{route}` | " + " | ".join(cells) + " |")

    lines += ["", "### Первый проход после запуска", "",
              "Медиана в мс для операций чтения. В каждой ячейке до трёх наблюдений.", "",
              "| Анкет | C | Bootstrap | Feed | Party | Party filter | Party poll |",
              "|---:|---:|---:|---:|---:|---:|---:|"]
    for (size, phase, concurrency), row in groups.items():
        if phase == "cold":
            cells = [fmt(row["routes"].get(route, {}).get("latency_ms", {}).get("p50"))
                     for route in ("bootstrap", "feed", "party", "party-filter", "party-poll")]
            lines.append(f"| {size} | {concurrency} | " + " | ".join(cells) + " |")

    lines += ["", "### SQL и ресурсы тёплой фазы", "",
              "| Анкет | C | SQL p95, запросов | SQL p95, мс | Получение пула p95, мс | CPU backend / PG / генератор, % | RAM backend / PG / генератор, МиБ |",
              "|---:|---:|---:|---:|---:|---:|---:|"]
    for (size, phase, concurrency), row in groups.items():
        if phase != "warm":
            continue
        total = row["total"]
        services = [row["resources"].get(service, {}) for service in ("backend", "postgres", "generator")]
        cpu = " / ".join(fmt(service.get("cpu_percent_one_core_median")) for service in services)
        ram = " / ".join(fmt(value / 2**20) if (value := service.get("ram_peak_bytes")) is not None else "—" for service in services)
        lines.append(f"| {size} | {concurrency} | {fmt(total['sql_count']['p95'], 0)} | {fmt(total['sql_ms']['p95'])} | "
                     f"{fmt(total['pool_ms']['p95'], 2)} | {cpu} | {ram} |")
    if aggregated["excluded"]:
        lines += ["", "### Исключённые фазы", ""]
        for row in aggregated["excluded"]:
            label = row.get("directory") or f"{row['dataset']} / {row['phase']} / C={row['concurrency']} / r={row['repetition']}"
            lines.append(f"- {label}. {', '.join(row['reasons'])}.")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run")
    runner.add_argument("--output", required=True, type=Path)
    runner.add_argument("--datasets", type=int, choices=DATASETS, nargs="+", default=DATASETS)
    runner.add_argument("--concurrency", type=int, choices=(1, 4), nargs="+", default=(1, 4))
    runner.add_argument("--repetitions", type=int, default=3)
    runner.add_argument("--cycles", type=int, default=100)
    runner.add_argument("--mixed-requests", type=int, default=192)
    runner.add_argument("--actors", type=int, default=840)
    runner.add_argument("--as-of")
    summarize = commands.add_parser("summarize")
    summarize.add_argument("directories", nargs="+", type=Path)
    summarize.add_argument("--output", type=Path, required=True)
    summarize.add_argument("--markdown", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        run(args)
    else:
        result = aggregate(args.directories)
        args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
        if args.markdown:
            args.markdown.write_text(markdown(result), encoding="utf-8")


if __name__ == "__main__":
    main()
