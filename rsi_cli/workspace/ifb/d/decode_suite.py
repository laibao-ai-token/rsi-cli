"""Run Decode performance first, then take independent DP8 profiler windows."""

import json
import math
import os
import signal
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.request import Request, urlopen

from decode_trace import inspect_window


class Scenario(NamedTuple):
    input_len: int
    concurrency: int
    prompts: int

    @property
    def name(self):
        return f"{self.input_len // 1024}k_c{self.concurrency}"


SCENARIOS = (
    Scenario(4096, 16, 48),
    Scenario(4096, 64, 96),
    Scenario(131072, 64, 96),
    Scenario(4096, 128, 192),
)
METRICS = ('mean_tpot_ms', 'p95_tpot_ms', 'p95_itl_ms', 'output_throughput', 'request_throughput')
BASE_URL = 'http://127.0.0.1:6543'
TIMEOUT = 900


def save(path, data):
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n')
    tmp.replace(path)


def command(common, directory, case, output_len, *, warmup=False):
    directory.mkdir(parents=True)
    dataset = directory / 'decode_token_ids.jsonl'
    with dataset.open('w') as stream:
        for i in range(case.prompts):
            record = dict(timestamp=0, input_length=case.input_len, output_length=output_len,
                          hash_ids=[i + 1000000 if warmup else i])
            print(json.dumps(record), file=stream)
    args = [*common, '--dataset-path', str(dataset), '--timed-trace-chunk-hash-size', str(case.input_len),
            '--num-prompts', str(case.prompts), '--max-concurrency', str(case.concurrency),
            '--seed', '1' if warmup else '0', '--result-dir', str(directory),
            '--result-filename', 'bench_result.json']
    (directory / 'bench_cmd.txt').write_text('\n'.join(args) + '\n')
    print(f'{directory.parent.name}/{directory.name}: {case.name} out{output_len} x {case.prompts}')
    return args


@contextmanager
def client(args, directory):
    with (directory / 'bench.log').open('w') as log:
        proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            (directory / 'bench.exit').write_text(f'{proc.returncode}\n')


def load_batch(directory, case, output_len):
    result = json.loads((directory / 'bench_result.json').read_text())
    expected = dict(completed=case.prompts, failed=0, max_concurrency=case.concurrency,
                    total_input_tokens=case.input_len * case.prompts,
                    total_output_tokens=output_len * case.prompts)
    for key, target in expected.items():
        if result.get(key) != target:
            raise ValueError(f'{directory}: {key}={result.get(key)}, expected {target}')
    return result


def run_round(common, directory, case, output_len, *, warmup=False):
    args = command(common, directory, case, output_len, warmup=warmup)
    with client(args, directory) as proc:
        if proc.wait(timeout=TIMEOUT):
            raise RuntimeError(f'Benchmark failed, see {directory}/bench.log')
    return load_batch(directory, case, output_len)


def performance(common, root, case, mode):
    directory = root / 'performance' / case.name
    if os.environ.get('BENCH_WARMUP', '1') == '1':
        warm = Scenario(case.input_len, int(os.getenv('BENCH_WARMUP_CONCURRENCY', case.concurrency)),
                        int(os.getenv('BENCH_WARMUP_PROMPTS', case.concurrency)))
        run_round(common, directory / 'warmup', warm, int(os.getenv('BENCH_WARMUP_OUTPUT_LEN', 32)),
                  warmup=True)
    rounds = []
    for number in range(1, 4):
        result = run_round(common, directory / f'round_{number}', case, 1024)
        for key in METRICS:
            if not math.isfinite(result[key]) or result[key] < 0:
                raise ValueError(f'{case.name}: invalid {key} in round {number}')
        rounds.append(result)
    medians = {key: statistics.median(r[key] for r in rounds) for key in METRICS}
    print(f'{case.name} medians: {medians}')
    # Keep one internally consistent, unprofiled 128K batch for legacy readers.
    if case.name == '128k_c64':
        output = root / 'bench_result.json' if mode == 'bench_d' else root / 'test/test_result.json'
        output.parent.mkdir(exist_ok=True)
        save(output, next(r for r in rounds if r['mean_tpot_ms'] == medians['mean_tpot_ms']))
    return medians


def metrics():
    names = ('num_requests_running', 'num_requests_waiting',
             'time_to_first_token_seconds_count', 'request_success_total')
    totals = {}
    with urlopen(BASE_URL + '/metrics', timeout=5) as response:
        for line in response.read().decode().splitlines():
            if not line.startswith('vllm:'):
                continue
            name = line[5:].partition('{')[0]
            if name in names:
                totals[name] = totals.get(name, 0) + int(float(line.split()[-1]))
    if not all(key in totals for key in names):
        raise RuntimeError(f'Incomplete Decode metrics: {totals}')
    return tuple(totals[key] for key in names)


def drain():
    deadline = time.monotonic() + 120
    while True:
        running, waiting, first, done = metrics()
        if not running and not waiting:
            return first, done
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Service still busy: {running} running, {waiting} waiting')
        time.sleep(0.25)


def profile_rpc(action, **body):
    req = Request(BASE_URL + '/' + action, data=json.dumps(body).encode(),
                  headers={'Content-Type': 'application/json'})
    with urlopen(req, timeout=120) as response:
        response.read()
        if response.status != 200:
            raise RuntimeError(f'{action}: HTTP {response.status}')


def capture(proc, root, directory, case, baseline):
    # Two consecutive full samples, then confirm the actual five steps on all ranks.
    first, done = baseline
    deadline = time.monotonic() + TIMEOUT
    consecutive = peak = 0
    while proc.poll() is None:
        running, _, new_first, new_done = metrics()
        active = (new_first - first) - (new_done - done)
        peak = max(peak, active)
        consecutive = consecutive + 1 if active == running == case.concurrency else 0
        if consecutive >= 2:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError('Timed out waiting for full Decode concurrency')
        time.sleep(0.15)
    else:
        return {'ok': False, 'reason': f'no stable c{case.concurrency} window, peak={peak}'}

    source = root / 'torch_profiler'
    dest = directory / 'torch_profiler'
    dest.mkdir()
    prefix = f'{case.name}_{directory.name}'
    print(f'{prefix}: starting profiler at {active} active requests')
    try:
        profile_rpc('start_profile', profile_prefix=prefix, delay_iterations=0, max_iterations=5)
        # The worker exports automatically. Stop synchronizes writers before inspection.
        while proc.poll() is None and len(list(source.glob(f'{prefix}_*.pt.trace.json*'))) < 8:
            if time.monotonic() >= deadline:
                raise TimeoutError(f'{prefix}: profiler did not finish')
            time.sleep(0.15)
    finally:
        profile_rpc('stop_profile')
    for path in source.glob(f'{prefix}_*.pt.trace.json*'):
        path.rename(dest / path.name)
    return inspect_window(dest, case.concurrency)


def profile_case(common, root, case):
    for output_len in (256, 512):
        directory = root / 'prof' / case.name / f'out{output_len}'
        args = command(common, directory, case, output_len)
        baseline = drain()
        with client(args, directory) as proc:
            window = capture(proc, root, directory, case, baseline)
            # Only the diagnostic batch may end early, after the trace is checked.
            if not window['ok']:
                proc.wait(timeout=TIMEOUT)
            status = proc.poll()
            if status is not None:
                if status:
                    raise RuntimeError(f'Profile workload failed, see {directory}/bench.log')
                load_batch(directory, case, output_len)
            window.update(output_len=output_len, ended_early=status is None)
        drain()
        save(directory / 'window.json', window)
        if window['ok']:
            print(f'{case.name}: verified 8 ranks x 5 steps at out{output_len}')
            return str(directory.relative_to(root) / 'window.json')
        print(f'{case.name} out{output_len}: {window["reason"]}')
    raise RuntimeError(f'{case.name}: no valid steady window at out256 or out512')


def run(mode, root, common):
    summary = {'mode': mode, 'completed': False, 'performance': {}, 'profiles': {}}
    try:
        requested = os.getenv('IFB_DECODE_SCENARIOS') if mode == 'bench_d' else None
        cases = json.loads(requested) if requested else {c.name: tuple(c) for c in SCENARIOS}
        for name, shape in cases.items():
            summary['performance'][name] = performance(common, root, Scenario(*shape), mode)
            save(root / 'summary.json', summary)
        if mode == 'test_prof_d':
            for case in SCENARIOS:
                summary['profiles'][case.name] = profile_case(common, root, case)
                save(root / 'summary.json', summary)
        summary['completed'] = True
    except Exception as exc:
        summary['error'] = str(exc)
        raise
    finally:
        save(root / 'summary.json', summary)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3:])
