"""Prefill trials use the installed IFB entry point, including its service lifecycle."""
import json
from pathlib import Path


def trial_args(verify_dir, plan, source_dir=None):
    side = Path(source_dir or verify_dir) / 'workspace/ifb/p'
    script = side / 'bench_p.sh'
    if (not script.is_file() or 'bench_p_suite)' not in script.read_text()
            or not (side / 'bench_prefix90.py').is_file()):
        raise ValueError('验证工作区缺少新版 Prefill IFB，请用 verify init 新建批次')
    if plan.get('profile_after_perf'):
        return ['bash', str(script), 'test_prof_p']
    args = ['bash', str(script), 'bench_p_suite']
    for sc in plan['scenarios']:
        args.extend(map(str, (
            sc['name'], sc['input_len'], sc['cached_tokens'], sc['num_prompts'],
            sc['max_concurrency'], sc.get('seed', 42), sc.get('timeout_s', 900),
            sc.get('warmup_rounds', 1), sc.get('formal_rounds', 3),
        )))
    return args


def performance_result(path, scenario):
    raw = json.loads(path.read_text())
    if raw.get('profiling') is not False or not raw.get('passed'):
        raise ValueError(f'Invalid performance result: {path}')
    warmups = scenario.get('warmup_rounds', 1)
    rounds = scenario.get('formal_rounds', 3)
    if warmups or rounds > 1:
        summary = raw['multi_round']
        rates = summary['formal_rps']
        if (len(summary['warmup_durations']) != warmups or len(rates) != rounds
                or raw['request_throughput'] != sorted(rates)[rounds // 2]):
            raise ValueError(f'Round count or median mismatch: {path}')
    return raw


def capture_status(directory):
    path = directory / 'prof/bench_result.json'
    try:
        report = json.loads(path.read_text())
        if report.get('profiling') is True and report.get('passed') is True:
            return {'ok': True, 'result': str(path)}
        errors = report.get('errors') or ['Invalid profiler result']
    except (ValueError, OSError, AttributeError) as exc:
        errors = [str(exc)]
    return {'ok': False, 'result': str(path), 'errors': errors}


def read_profiled_trial(root, scenarios, log_text, failure):
    # The boundary is published by the shell only after both clients exited
    # successfully. Never include diagnostic output in candidate log probes.
    server_bytes = int((root / 'performance.complete').read_text())
    log_text = log_text.partition('IFB_PERFORMANCE_COMPLETE')[0]
    with (root / 'vllm_server.log').open('rb') as stream:
        log_text += '\n' + stream.read(server_bytes).decode(errors='replace')
    results = {}
    captures = {}
    for scenario, directory in zip(scenarios, (root, root / '4k'), strict=True):
        name = scenario['name']
        results[name] = performance_result(directory / 'smoke_result.json', scenario)
        captures[name] = capture_status(directory)
    failed = [name for name, capture in captures.items() if not capture['ok']]
    errors = [*failed, *([failure] if failure else [])]
    profile = {'ok': not errors, 'error': ', '.join(errors), 'run_dir': str(root), 'captures': captures}
    return results, profile, log_text
