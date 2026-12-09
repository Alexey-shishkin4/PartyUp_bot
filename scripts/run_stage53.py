"""Run Stage 5.3 on the local, isolated Docker benchmark stack."""

import argparse
import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RATES = (2, 5, 10, 15, 20, 30, 40, 60, 80, 120, 160)


def cases(suite, dataset, rates):
    if suite == "pilot":
        return [
            (10000, "pilot-mixed", [("stress-mixed", 5, 1), ("stress-mixed", 15, 1)], "none", .25),
            (10000, "pilot-provider429", [("stress-providers", 5, 1)], "429", .25),
            (10000, "pilot-provider-timeout", [("stress-providers", 5, 1)], "timeout", .5),
        ]
    if suite in {"main10k", "main100k"}:
        size = 10000 if suite == "main10k" else 100000
        return [(size, suite, [("stress-mixed", rate, 1) for rate in RATES], "none", .25)]
    if suite == "extra":
        return [(size, f"extra-{size}", [("stress-mixed", rate, 1) for rate in (5, 15, 40, 80)], "none", .25)
                for size in (1000, 50000)]
    if suite == "special":
        return [
            (10000, "special-reads-writes", [(route, rate, 1) for route in
             ("stress-heavy", "stress-isolation", "stress-hot") for rate in (20, 80, 160)], "none", .25),
            (10000, "special-provider-slow", [("stress-providers", rate, 1) for rate in (5, 20, 80)], "none", 1),
            (10000, "special-provider429", [("stress-providers", rate, 1) for rate in (5, 20, 80)], "429", .25),
            (10000, "special-provider-timeout", [("stress-providers", rate, 1) for rate in (5, 20, 80)], "timeout", .5),
        ]
    return [(dataset, f"confirm-{dataset}-{'-'.join(f'{rate:g}' for rate in rates)}",
             [("stress-mixed", rate, 3) for rate in rates], "none", .25)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, choices=("pilot", "main10k", "main100k", "extra", "special", "confirm"))
    parser.add_argument("--output", type=Path, default=ROOT / "benchmarks" / "stage53")
    parser.add_argument("--dataset", type=int, choices=(1000, 10000, 50000, 100000))
    parser.add_argument("--rates", type=float, nargs="+")
    parser.add_argument("--duration", type=int)
    args = parser.parse_args()
    if args.suite == "confirm" and (not args.dataset or not args.rates or any(not 0 < r <= 160 for r in args.rates)
                                    or len(set(args.rates)) != len(args.rates)):
        parser.error("confirm requires --dataset and distinct --rates in (0, 160]")
    if args.suite != "confirm" and (args.dataset or args.rates):
        parser.error("--dataset and --rates are only for confirm")
    duration = args.duration if args.duration is not None else (20 if args.suite == "pilot" else 60)
    if not 10 <= duration <= 120:
        parser.error("--duration must be 10–120 seconds")
    if args.suite == "pilot" and duration > 60:
        parser.error("pilot duration must be <=60 seconds")
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if not (ROOT / "compose.benchmark.yaml").is_file():
        raise SystemExit("Place this script in scripts/ of the AltTab repository")
    batches = cases(args.suite, args.dataset, args.rates)
    if any((root / name).exists() or (root / f"{name}.log").exists() for _, name, *_ in batches):
        raise SystemExit("One or more output paths already exist; use a new --output directory (keep old results).")
    incomplete = []
    failed = []
    for size, name, stages, fault, delay in batches:
        output = root / name
        cmd = [sys.executable, "-m", "scripts.bench_stack", "--output", str(output),
               "--dataset", str(size), "--seed", "42", "--actors", "840", "--concurrency", "512",
               "--duration", str(duration), "--provider-fault", fault, "--provider-delay", str(delay),
               "--baseline-snapshot"]
        for scenario, rate, repetitions in stages:
            cmd.extend(("--stress-case", f"{scenario}:{rate:g}:{repetitions}"))
        print(f"\n=== {name} | {size} profiles | {duration}s per phase ===", flush=True)
        with (root / f"{name}.log").open("w", encoding="utf-8") as log:
            log.write("COMMAND: " + subprocess.list2cmdline(cmd) + "\n")
            log.flush()
            with subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace") as process:
                for line in process.stdout:
                    print(line, end="", flush=True)
                    log.write(line)
                    log.flush()
                returncode = process.wait()
        report = output / "summary.json"
        expected = sum(stage[2] for stage in stages)
        completed = 0
        if report.is_file():
            completed = len(json.loads(report.read_text(encoding="utf-8"))["summary"])
        result = {"name": name, "dataset": size, "expected_phases": expected, "completed_phases": completed,
                  "returncode": returncode, "duration_seconds": duration, "fault": fault, "delay": delay}
        (root / f"{name}.run.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"{name}: {completed}/{expected} phases, exit={returncode}", flush=True)
        if completed != expected:
            incomplete.append(name)
            break
        if returncode:
            failed.append(name)
        if returncode and args.suite == "pilot":
            incomplete.append(name)
            break
    if incomplete:
        raise SystemExit(f"Pilot failed or incomplete experiment: {', '.join(incomplete)}. Send logs and artifacts.")
    if failed:
        raise SystemExit(f"Completed but failed benchmark checks: {', '.join(failed)}. Artifacts preserved.")


if __name__ == "__main__":
    main()
