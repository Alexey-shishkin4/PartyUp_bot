"""Stage 5.4: continuous spike and soak on the isolated benchmark stack."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def batches(suite, soak_seconds):
    if suite == 'pilot':
        return [(10000, 'pilot-spike', '5:20,40:10,5:40', 1),
                (10000, 'pilot-soak', '5:150', 1)]
    if suite == 'spike':
        return [(size, f'spike-{size}', f'{base}:60,40:20,{base}:60,80:20,{base}:90,80:20,{base}:90', 2)
                for size, base in ((10000, 5), (100000, 2))]
    return [(size, f'soak-{size}', f'{base}:{soak_seconds}', 1)
            for size, base in ((10000, 5), (100000, 2))]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', required=True, choices=('pilot', 'spike', 'soak'))
    parser.add_argument('--output', type=Path, default=ROOT / 'benchmarks' / 'stage54')
    parser.add_argument('--dataset', type=int, choices=(10000, 100000))
    parser.add_argument('--soak-seconds', type=int, default=2700)
    args = parser.parse_args()
    if not 60 <= args.soak_seconds <= 2700:
        parser.error('--soak-seconds must be 60–2700')
    selected = [batch for batch in batches(args.suite, args.soak_seconds)
                if args.dataset is None or batch[0] == args.dataset]
    if not selected:
        parser.error('No matching batch')
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any((root / name).exists() or (root / f'{name}.log').exists() for _, name, _, _ in selected):
        raise SystemExit('Output already exists; choose a fresh --output directory to preserve previous runs')
    failures = []
    for size, name, profile, repeats in selected:
        output = root / name
        cmd = [sys.executable, '-m', 'scripts.bench_stack', '--output', str(output),
               '--dataset', str(size), '--actors', '840', '--concurrency', '512', '--seed', '42',
               '--scenarios', 'stress-mixed', '--repetitions', str(repeats), '--baseline-snapshot',
               '--traffic-profile', profile]
        print(f'\n=== {name} | {size} profiles | {profile} | {repeats} repetitions ===', flush=True)
        with (root / f'{name}.log').open('w', encoding='utf-8') as log:
            log.write('COMMAND: ' + subprocess.list2cmdline(cmd) + '\n')
            log.flush()
            with subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding='utf-8', errors='replace') as child:
                for line in child.stdout:
                    print(line, end='', flush=True)
                    log.write(line)
                    log.flush()
                returncode = child.wait()
        report = output / 'summary.json'
        completed = len(json.loads(report.read_text(encoding='utf-8'))['summary']) if report.is_file() else 0
        result = {'name': name, 'dataset': size, 'traffic_profile': profile, 'expected_phases': repeats,
                  'completed_phases': completed, 'returncode': returncode}
        (root / f'{name}.run.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
        print(f'{name}: {completed}/{repeats} completed, exit={returncode}', flush=True)
        if completed != repeats or returncode:
            failures.append(name)
            if args.suite == 'pilot' or completed != repeats:
                break
    if failures:
        raise SystemExit(f'Failed or invalid cases: {", ".join(failures)}. Artifacts preserved; send them for review.')


if __name__ == '__main__':
    main()
