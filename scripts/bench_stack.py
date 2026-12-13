"""Run the isolated benchmark stack on Linux or Docker Desktop, and export its artifacts."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import time

ROOT = Path(__file__).resolve().parents[1]
OUT = "/tmp/alttab-benchmark"


def docker(*args, env=None, quiet=False, check=True, timeout=240):
    return subprocess.run(args, cwd=ROOT, env=env, stdout=subprocess.PIPE if quiet else None,
                          check=check, text=True, encoding="utf-8", timeout=timeout)


def sample_postgres(container, stop, rows):
    while not stop.is_set():
        try:
            value = docker("docker", "stats", "--no-stream", "--format", "{{json .}}", container,
                           quiet=True, timeout=8).stdout
            stats = json.loads(value)
            used, _, limit = stats["MemUsage"].partition(" / ")
            rows.append({"epoch": time(), "cpu_percent_one_core": float(stats["CPUPerc"].rstrip("%")),
                         "memory": used, "memory_limit": limit})
        except (subprocess.SubprocessError, OSError, ValueError, KeyError):
            pass
        stop.wait(.5)


def bytes_from_display(value):
    groups = re.fullmatch(r"([0-9.]+)\s*(B|[KMGT]i?B)", value)
    if groups:
        count, unit = groups.groups()
        power = "BKMGT".index(unit[0])
        return int(float(count) * (1024 if "i" in unit else 1000) ** power)
    return None


def docker_manifest(output, daemon, postgres, rows):
    for path in output.rglob("manifest.json"):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["docker"] = {"engine": daemon, "postgres_limits": postgres}
        path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    for path in output.rglob("summary.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        for case in data["summary"]:
            selected = [row for row in rows if case["measurement_started_epoch"] <= row["epoch"]
                        <= case["measurement_finished_epoch"]]
            cpu = [row["cpu_percent_one_core"] for row in selected]
            ram = [bytes_from_display(row["memory"]) for row in selected]
            case["resources"]["postgres"] = {"samples": len(selected),
                "mean_cpu_percent_one_core": sum(cpu) / len(cpu) if cpu else None,
                "memory_peak_bytes": max((value for value in ram if value is not None), default=None),
                "time_series": selected}
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    (output / "postgres_resources.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--output", type=Path)
    parser.add_argument("-h", "--help", action="store_true")
    args, workload = parser.parse_known_args()
    if args.help or args.output is None:
        print("Usage: python -m scripts.bench_stack --output DIRECTORY --smoke")
        print("Pass any additional load_backend workload flags after --output DIRECTORY.")
        if not args.help:
            parser.error("--output is required")
        return
    output = args.output.resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        parser.error("Choose an empty output directory")
    if any(flag.partition("=")[0] in {"--schema", "--port", "--metrics-port", "--prometheus-port"} for flag in workload):
        parser.error("The Docker stack owns its fresh database, metrics and HTTP ports")

    env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}
    env["ALTTAB_BENCH_COMMIT"] = docker("git", "rev-parse", "HEAD", quiet=True).stdout.strip()
    env["ALTTAB_BENCH_DIRTY"] = str(int(bool(docker("git", "status", "--porcelain", quiet=True).stdout.strip())))
    if docker("docker", "version", "--format", "{{.Server.Version}}", check=False, quiet=True).returncode:
        raise SystemExit("Docker Engine is unavailable. Start Docker before running the benchmark.")
    with TemporaryDirectory(prefix="alttab-benchmark-") as temp:
        empty = Path(temp) / "empty.env"
        empty.touch()
        compose = ["docker", "compose", "--env-file", str(empty), "-f", "compose.benchmark.yaml", "-p",
                   f"alttab-bench-{token_hex(5)}"]
        try:
            docker(*compose, "config", "--quiet", env=env)
            docker(*compose, "up", "--build", "-d", "--wait", "--wait-timeout", "60", env=env, timeout=900)
            container = docker(*compose, "ps", "-q", "bench-db", env=env, quiet=True).stdout.strip()
            # Record only resource limits and version fields, never full docker inspect output.
            daemon = json.loads(docker("docker", "info", "--format",
              '{"cpus":{{.NCPU}},"memory_bytes":{{.MemTotal}},"version":{{json .ServerVersion}}}', quiet=True).stdout)
            postgres = json.loads(docker("docker", "inspect", "--format",
              '{"nano_cpus":{{.HostConfig.NanoCpus}},"memory_bytes":{{.HostConfig.Memory}}}',
              container, quiet=True).stdout)
            docker(*compose, "exec", "-T", "driver", "mkdir", "-p", OUT, env=env)
            stop, rows = Event(), []
            sampler = Thread(target=sample_postgres, args=(container, stop, rows), daemon=True)
            sampler.start()
            try:
                code = docker(*compose, "exec", "-T", "driver", "/app/.venv/bin/python", "-m", "scripts.load_backend",
                              "--output", OUT, "--prometheus-port", "9090", *workload,
                              env=env, check=False, timeout=86400).returncode
            finally:
                stop.set()
                sampler.join(timeout=9)
                failed = sys.exception() is not None
                output.mkdir(parents=True, exist_ok=True)
                copied = docker(*compose, "cp", f"driver:{OUT}/.", str(output), env=env, check=not failed)
                if not copied.returncode:
                    docker_manifest(output, daemon, postgres, rows)
            if code:
                raise SystemExit(code)
        finally:
            failed = sys.exception() is not None
            result = docker(*compose, "down", "--volumes", "--remove-orphans", "--timeout", "5", env=env, check=not failed)
            if result.returncode:
                print(f"Benchmark project {compose[-1]} could not be cleaned up", file=sys.stderr)


if __name__ == "__main__":
    main()
