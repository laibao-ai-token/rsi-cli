"""Controlled execution harness: env guards, contract/probe checks, and greedy queue runner."""
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import statistics
import subprocess
import time

from ..node_probe import is_local_node, probe_node, run_host
from ..node_probe import parse_clock_info as parse_clock_info, parse_hy_smi as parse_hy_smi
from ..workspace.install_ifb import TEMPLATE
from . import prefill
from .unit import (
    apply_unit,
    commit_unit,
    container_git_env,
    deep_merge,
    kept_lanes_from_git,
    load_manifest,
    reconcile_worktrees,
    snapshot_assets,
    verify_assets_unchanged,
    write_json_atomic,
)
from .verdict import (
    build_summary,
    evaluate_interleaved,
    evaluate_screening,
    load_lane_results,
    render_summary_md,
    write_lane_result,
)


def check_env(node, container, require_gpu=None, require_manual_mhz=None, max_vram_pct=5, runner=None):
    run_cmd = runner or run_host
    checks = probe_node(node, require_gpu, require_manual_mhz, max_vram_pct, runner=run_cmd)
    dock = run_cmd(node, f"docker inspect -f '{{{{.State.Running}}}}' {shlex.quote(container)} 2>/dev/null", timeout=15)
    running = dock.returncode == 0 and dock.stdout.strip() == 'true'
    checks['container'] = {'ok': running, 'reason': 'running' if running else 'container not running'}
    return {'node': node, 'container': container, 'checks': checks,
            'ok': all(check['ok'] for check in checks.values())}


def validate_contract(result, contract):
    if not isinstance(result, dict):
        return False, 'missing_result'
    if contract.get('require_passed', True) and not result.get('passed'):
        return False, 'passed_flag_false'
    for key in ('completed', 'failed', 'wrong_usage'):
        if key in contract and result.get(key) != contract[key]:
            return False, f'{key}_mismatch({result.get(key)}!={contract[key]})'
    hit = result.get('cache_hit_pct')
    if 'min_cache_hit_pct' in contract and (not isinstance(hit, (int, float)) or hit < contract['min_cache_hit_pct']):
        return False, f'cache_hit_too_low({hit})'
    if 'max_cache_hit_pct' in contract and (not isinstance(hit, (int, float)) or hit > contract['max_cache_hit_pct']):
        return False, f'cache_hit_too_high({hit})'
    return True, 'ok'


def check_probe(probe, log_text='', scenarios_map=None):
    """Verify the candidate code path actually ran. Returns None when no probe is configured."""
    if not probe:
        return None, 'no_probe'
    if 'log_regex' in probe:
        matched = bool(re.search(probe['log_regex'], log_text or ''))
        return matched, 'matched' if matched else f'log_regex_not_found({probe["log_regex"]})'
    if 'json_equals' in probe:
        spec = probe['json_equals']
        sc = (scenarios_map or {}).get(spec['scenario']) or {}
        actual = sc.get(spec['field'])
        matched = actual == spec['value']
        return matched, 'matched' if matched else f'json_mismatch({actual}!={spec["value"]})'
    return False, f'unsupported_probe({sorted(probe)})'


def _normalize_result(raw):
    mr = raw.get('multi_round') or {}
    return {
        'passed': raw.get('passed'),
        'completed': raw.get('completed'),
        'failed': raw.get('failed'),
        'wrong_usage': len(raw.get('wrong_usage_indices') or []),
        'cache_hit_pct': raw.get('cache_hit_rate_pct'),
        'duration': raw.get('duration'),
        'rps': raw.get('request_throughput'),
        'mean_ttft_ms': raw.get('mean_ttft_ms'),
        'p95_ttft_ms': raw.get('p95_ttft_ms'),
        'warmup_durations': mr.get('warmup_durations'),
        'formal_durations': mr.get('formal_durations'),
        'formal_rps': mr.get('formal_rps'),
        'spread_pct': mr.get('spread_pct'),
    }


def _cleanup_vllm(node, container):
    run_host(
        node,
        f"docker exec {container} bash -c "
        "'pkill -TERM -f \"[v]llm serve.*1659\" 2>/dev/null || true; sleep 2; "
        "pkill -KILL -f \"[v]llm serve.*1659\" 2>/dev/null || true; "
        "pkill -KILL -f \"[V]LLM::\" 2>/dev/null || true'",
        timeout=25,
    )


def _decode_cases(scenarios):
    cases = {}
    directories = set()
    for sc in scenarios:
        shape = [sc['input_len'], sc['max_concurrency'], sc['num_prompts'], sc.get('output_len', 1024)]
        if not all(type(x) is int and x > 0 for x in shape) or sc.get('cached_tokens', 0):
            raise ValueError('Decode 要求正整数参数、零命中')
        key = (shape[0] // 1024, shape[1], shape[3])
        if key in directories:
            raise ValueError('重复的 Decode 场景目录')
        directories.add(key)
        cases[sc['name']] = shape
    return cases


def _decode_results(directory, plan):
    summary = json.loads((directory / 'summary.json').read_text())
    if not summary['completed']:
        raise ValueError('Decode 压测未完成')
    results = {}
    for name, (length, concurrency, prompts, output_len) in _decode_cases(plan['scenarios']).items():
        legacy = directory / 'performance' / f'{length // 1024}k_c{concurrency}'
        case = legacy.with_name(legacy.name + f'_out{output_len}')
        if output_len == 1024 and not case.is_dir():
            case = legacy
        rounds = [json.loads((case / f'round_{i}/bench_result.json').read_text()) for i in range(1, 4)]
        if any(row['completed'] != prompts or row['failed'] for row in rounds):
            raise ValueError(f'{name}: Decode 请求未全部成功')
        if any(row.get('total_output_tokens', prompts * 1024) != prompts * output_len for row in rounds):
            raise ValueError(f'{name}: Decode 输出长度不匹配')
        row = dict(summary['performance'][name])
        row.update(passed=True, completed=prompts, failed=0, rps=row['request_throughput'])
        metric = plan['gate']['metric']
        key = 'request_throughput' if metric == 'rps' else metric
        values = [r[key] for r in rounds]
        mid = statistics.median(values)
        if mid <= 0:
            raise ValueError(f'{name}: 无效 Decode 指标 {metric}')
        row.update(spread_pct=(max(values) - min(values)) * 100 / mid)
        row[metric] = mid
        results[name] = row
    return results


def _abort_pattern(node, container, log, patterns):
    try:
        content = log.read_text(errors='replace')
    except FileNotFoundError:
        return None
    except PermissionError:
        # IFB can assign the directory to the runner while root owns the log.
        for pattern in patterns:
            cmd = shlex.join(['docker', 'exec', container, 'grep', '-Fq', '--', pattern, str(log)])
            try:
                if run_host(node, cmd).returncode == 0:
                    return pattern
            except subprocess.TimeoutExpired:
                return None
        return None
    return next((pattern for pattern in patterns if pattern in content), None)


def _default_exec_trial(verify_dir, plan, label, env_map, add_cfg, source_dir=None):
    target = plan['target']
    gate = plan['gate']
    node = target['node']
    container = target['container']
    is_prefill = plan['stage'] == 'prefill'
    hot = target['backend'] == 'hot'
    merged_env = dict(env_map)
    source_dir = Path(source_dir or verify_dir).resolve()
    merged_env.update(container_git_env(source_dir))
    merged_env['PRELOAD_WEIGHTS'] = '1' if target.get('preload_weights') else '0'
    cfg_path = Path(verify_dir) / 'runs/_configs' / label / 'additional_config.json'
    write_json_atomic(cfg_path, add_cfg)
    if is_prefill:
        suite = prefill.trial_args(verify_dir, plan, source_dir)
        # The CLI wrapper applies the batch preload setting to legacy Lane scripts.
        for filename in ('bench_p.sh', 'bench_prefix90.py'):
            shutil.copyfile(TEMPLATE / 'p' / filename, cfg_path.parent / filename)
        suite = ['bash', str(cfg_path.parent / 'bench_p.sh'), suite[-1], suite[1]]
    else:
        # Pin the benchmark client for Base and all Lanes, including legacy
        # checkouts whose local bench_d.sh hardcodes four workloads.
        client = cfg_path.parent
        for filename in ('bench_d.sh', 'decode_suite.py', 'decode_trace.py'):
            shutil.copyfile(TEMPLATE / 'd' / filename, client / filename)
        d_mode = {'acc': 'acc_d', 'prof': 'prof_d', 'test_prof': 'test_prof_d'}.get(plan['mode'], 'test_d')
        suite = ['bash', str(client / 'bench_d.sh'), d_mode, str(source_dir / 'workspace/ifb/d/bench_d.sh')]
        merged_env['IFB_DECODE_SCENARIOS'] = json.dumps(_decode_cases(plan['scenarios']))
        merged_env['IFB_DECODE_REUSE_CLIENT'] = '1' if target.get('reuse_client') else '0'
        if 'warmup_output_len' in target:
            merged_env['BENCH_WARMUP'] = '1'
            merged_env['BENCH_WARMUP_OUTPUT_LEN'] = str(target['warmup_output_len'])
        if 'round_timeout_s' in gate:
            merged_env['IFB_DECODE_ROUND_TIMEOUT_S'] = str(gate['round_timeout_s'])
    log_path = Path(verify_dir) / 'runs/_logs' / f'{label}.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    merged_env.update(IFB_RSIPOD='0', IFB_CLIENT_ONLY='1' if hot else '0',
                      IFB_ADDITIONAL_CONFIG_FILE=str(cfg_path))
    assignments = [f'{key}={value}' for key, value in sorted(merged_env.items())]
    timeout_s = int(gate.get('timeout_s', 1200))
    if not is_prefill and not hot:
        # Give IFB its own process group and time for its EXIT trap to stop the server.
        suite = ['timeout', '--kill-after=75s', str(timeout_s), *suite]
        timeout_s += 90
    inner = shlex.join(['env', *assignments, *suite])
    docker_cmd = shlex.join(['docker', 'exec', container, 'bash', '-lc', inner])
    cmd = (['bash', '-lc', docker_cmd] if is_local_node(node)
           else ['ssh', '-o', 'ConnectTimeout=10', '-o', 'BatchMode=yes', node, docker_cmd])
    abort_patterns = gate.get('abort_on_log') or []
    t0 = time.time()
    aborted = None
    with log_path.open('w', encoding='utf-8') as handle:
        proc = subprocess.Popen(cmd, stdout=handle, stderr=subprocess.STDOUT)
        run_dir = None
        while proc.poll() is None:
            if time.time() - t0 > timeout_s:
                aborted = f'TIMEOUT({timeout_s}s)'
                proc.kill()
                proc.wait()
                if hot:
                    raise ValueError(f'热更客户端超时，停止本次验证 {log_path}')
                if is_prefill:
                    _cleanup_vllm(node, container)
                break
            if not run_dir and log_path.is_file():
                m = re.search(r'(?m)^Run directory: (.+)$', log_path.read_text(errors='replace'))
                if m:
                    run_dir = m.group(1)
            if run_dir and abort_patterns and not hot:
                srv_log = Path(run_dir) / 'vllm_server.log'
                pat = _abort_pattern(node, container, srv_log, abort_patterns)
                if pat is not None:
                    aborted = f'ABORT_PATTERN({pat})'
                    if is_prefill:
                        proc.kill()
                        proc.wait()
                        _cleanup_vllm(node, container)
                    else:
                        # Only signal the timeout supervising this exact batch and lane.
                        pattern = re.escape(' '.join(suite))
                        stop = shlex.join(['docker', 'exec', container, 'pkill', '-TERM', '-fx', '--', pattern])
                        run_host(node, stop)
                        proc.wait(timeout=90)
                    break
            time.sleep(5)
    log_text = log_path.read_text(errors='replace')
    m = re.search(r'(?m)^Run directory: (.+)$', log_text)
    run_dir = m.group(1) if m else None
    failure = aborted or (f'EXIT({proc.returncode})' if proc.returncode else None)
    profiling = plan.get('mode') == 'test_prof' or plan.get('profile_after_perf')
    if not run_dir or (failure and not profiling):
        return {'ok': False, 'error': failure or 'MISSING_RUN_DIR', 'log_text': log_text, 'scenarios': {}}
    run_host(node, f'docker exec {shlex.quote(container)} chmod -R a+rX {shlex.quote(run_dir)}', timeout=15)
    if plan.get('mode') in ('acc', 'prof'):
        return {'ok': not failure, 'run_dir': run_dir, 'log_text': log_text,
                'error': failure, 'scenarios': {}}
    if profiling and is_prefill:
        try:
            raw, profile, probe_log = prefill.read_profiled_trial(
                Path(run_dir), plan['scenarios'], log_text, failure)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return {'ok': False, 'error': failure or str(exc), 'log_text': log_text, 'scenarios': {}}
        write_json_atomic(Path(verify_dir) / 'runs/_profiles' / f'{label}.json', profile)
        return {'ok': True, 'run_dir': run_dir, 'elapsed_s': round(time.time() - t0, 1),
                'log_text': probe_log, 'profile': profile,
                'scenarios': {name: _normalize_result(row) for name, row in raw.items()}}
    srv_log = Path(run_dir) / 'vllm_server.log'
    full_log = log_text + ('\n' + srv_log.read_text(errors='replace') if srv_log.is_file() else '')
    if profiling and not is_prefill:
        try:
            results = _decode_results(Path(run_dir), plan)
            report = json.loads((Path(run_dir) / 'summary.json').read_text(encoding='utf-8'))
            profile = {'ok': bool(report.get('profiles')), 'run_dir': run_dir,
                       'profiles': report.get('profiles', {})}
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return {'ok': False, 'error': failure or str(exc), 'log_text': full_log, 'scenarios': {}}
        write_json_atomic(Path(verify_dir) / 'runs/_profiles' / f'{label}.json', profile)
        return {'ok': not failure and profile['ok'], 'run_dir': run_dir,
                'log_text': full_log, 'profile': profile, 'scenarios': results,
                'error': failure or (None if profile['ok'] else 'profile_missing')}
    if not is_prefill:
        try:
            results = _decode_results(Path(run_dir), plan)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return {'ok': False, 'error': str(exc), 'log_text': full_log, 'scenarios': {}}
        return {'ok': True, 'run_dir': run_dir, 'log_text': full_log, 'scenarios': results}
    scenarios = {}
    for index, sc in enumerate(plan['scenarios']):
        result_dir = Path(run_dir) if index == 0 else Path(run_dir) / '4k'
        res_file = result_dir / 'smoke_result.json'
        if not res_file.is_file():
            return {'ok': False, 'error': f'MISSING_RESULT({sc["name"]})', 'log_text': full_log, 'scenarios': scenarios}
        try:
            raw = prefill.performance_result(res_file, sc)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return {'ok': False, 'error': str(exc), 'log_text': full_log, 'scenarios': scenarios}
        scenarios[sc['name']] = _normalize_result(raw)
    return {'ok': True, 'run_dir': run_dir, 'elapsed_s': round(time.time() - t0, 1),
            'log_text': full_log, 'scenarios': scenarios}


def _check_all_contracts(scenarios_map, scenario_defs, only_names=None):
    allowed = set(only_names) if only_names else None
    for sc in scenario_defs:
        if allowed is not None and sc['name'] not in allowed:
            continue
        ok, reason = validate_contract(scenarios_map.get(sc['name']), sc.get('contract') or {})
        if not ok:
            return False, f'{sc["name"]}:{reason}'
    return True, 'ok'


def _run_with_attempts(exec_fn, env_checker, verify_dir, plan, label, env_map, add_cfg, only_names=None):
    max_attempts = int(plan['gate'].get('max_attempts', 3))
    target = plan['target']
    last_err = 'unknown'
    for _ in range(1 if plan['target']['backend'] == 'hot' else max_attempts):
        env_res = env_checker(
            target['node'],
            target['container'],
            require_gpu=target.get('require_gpu'),
            require_manual_mhz=target.get('require_manual_clock_mhz'),
            max_vram_pct=target.get('max_vram_pct', 5),
        )
        if not env_res['ok']:
            return {'ok': False, 'env_blocked': True, 'error': env_res['checks'], 'scenarios': {}}
        trial = exec_fn(verify_dir, plan, label, env_map, add_cfg)
        if trial.get('ok'):
            c_ok, c_reason = _check_all_contracts(trial['scenarios'], plan['scenarios'], only_names)
            if not c_ok:
                return {'ok': False, 'error': f'CONTRACT({c_reason})',
                        'log_text': trial.get('log_text', ''), 'scenarios': trial['scenarios']}
            return trial
        last_err = trial.get('error', 'trial_failed')
    return {'ok': False, 'error': last_err, 'scenarios': {}}


def run_queue(verify_dir, plan, resume=False, apply=False, exec_trial=None, env_checker=None):
    """Run greedy verification with independent per-lane results and interleaved confirmation."""
    verify_dir = Path(verify_dir).resolve()
    manifest = load_manifest(verify_dir)
    if manifest['stage'] != plan['stage']:
        raise ValueError(f'verify.json stage={manifest["stage"]} 与 plan stage={plan["stage"]} 不匹配')
    profiling = plan.get('profile_after_perf', False)
    if plan['stage'] == 'prefill' and exec_trial is None:
        prefill.trial_args(verify_dir, plan)
    if plan['stage'] == 'decode' and exec_trial is None:
        _decode_cases(plan['scenarios'])
    if plan['target']['backend'] == 'hot' and exec_trial is None:
        from .hot import preflight
        preflight(verify_dir, manifest, plan)
    if not apply:
        return {
            'profile_after_perf': profiling,
            'dry_run': True,
            'verify_dir': str(verify_dir),
            'branch': manifest['branch'],
            'target': plan['target'],
            'scenarios': [s['name'] for s in plan['scenarios']],
            'gate': plan['gate'],
            'candidates': [u.lane for u in plan['candidates']],
            'skipped': {u.lane: u.skip_reason for u in plan['candidates'] if u.skip_reason},
        }
    expected_assets = manifest.get('assets_fingerprint')
    if expected_assets is not None:
        current_assets = snapshot_assets(verify_dir / 'workspace/ifb/assets')
        ok_assets, diffs = verify_assets_unchanged(expected_assets, current_assets)
        if not ok_assets:
            raise ValueError(f'资产快照已变更，拒绝混口径运行：{diffs}')

    backend = plan['target']['backend']
    runs = verify_dir / 'runs'
    runs.mkdir(exist_ok=True)
    with (runs / '.verify.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('该验证工作区已有队列运行中') from exc
        session = None
        if backend == 'hot':
            from .hot import HotSession
            session = HotSession(verify_dir, plan, manifest)
        try:
            return _execute_queue(verify_dir, plan, manifest, resume, exec_trial or _default_exec_trial,
                                  env_checker or check_env, session)
        finally:
            if session:
                try:
                    session.close()
                finally:
                    if session.service is not None:
                        reconcile_worktrees(verify_dir, manifest['repos'])


def _execute_queue(verify_dir, plan, manifest, resume, exec_fn, checker, session):
    repos = manifest['repos']
    base_map = {name: info['base'] for name, info in manifest['worktrees'].items()}
    root = manifest['root']
    gate = plan['gate']
    profiling = plan.get('profile_after_perf', False)
    base_path = verify_dir / 'runs/_base/result.json'
    if base_path.is_file():
        previous = json.loads(base_path.read_text(encoding='utf-8'))
        if previous.get('backend', 'cold') != plan['target']['backend']:
            raise ValueError('验证批次冷热模式已改变，请新建批次')
        if previous.get('profile_after_perf', False) != profiling:
            raise ValueError('验证批次的采样模式已改变，请新建批次')
    reconcile_worktrees(verify_dir, repos)
    kept_git = kept_lanes_from_git(verify_dir, repos, base_map)
    existing = {row['lane']: row for row in load_lane_results(verify_dir)} if resume else {}
    active_env = {}
    active_cfg = dict(plan['base_additional_config'])

    # Rebuild active env/cfg purely from committed git winners (single source of truth).
    unit_by_lane = {u.lane: u for u in plan['candidates']}
    for lane in kept_git:
        unit = unit_by_lane.get(lane)
        if unit:
            active_env.update(unit.env)
            active_cfg = deep_merge(active_cfg, unit.add_cfg)
        if resume and lane not in existing:
            write_lane_result(verify_dir, lane, {
                'lane': lane,
                'tier': unit.tier if unit else 'unknown',
                'verdict': 'PASS',
                'reason': 'recovered_from_git_commit',
                'deltas_pct': {},
                'order': 0,
            })
            existing[lane] = {'lane': lane, 'verdict': 'PASS'}

    if session:
        if any(lane not in unit_by_lane or unit_by_lane[lane].skip_reason for lane in kept_git):
            raise ValueError('热更计划缺少已保留的 Lane')
        target = plan['target']
        result = checker(target['node'], target['container'], require_gpu=target.get('require_gpu'),
                         require_manual_mhz=target.get('require_manual_clock_mhz'),
                         max_vram_pct=target['max_vram_pct'])
        if not result['ok']:
            return {'stopped': True, 'reason': 'ENV_BLOCKED', 'details': result['checks'], 'exit_code': 2}
        session.start(kept_git)
        # A resident service occupies all cards. Check its identity between trials instead.
        checker = session.check

    def restore():
        if session:
            session.rollback()
        reconcile_worktrees(verify_dir, repos)

    if resume and base_path.is_file() and not session:
        base_rec = json.loads(base_path.read_text(encoding='utf-8'))
        best_scenarios = base_rec['scenarios']
    else:
        base_trial = _run_with_attempts(exec_fn, checker, verify_dir, plan, 'base', active_env, active_cfg)
        if base_trial.get('env_blocked'):
            return {'stopped': True, 'reason': 'ENV_BLOCKED', 'details': base_trial['error'], 'exit_code': 2}
        if not base_trial.get('ok'):
            raise ValueError(f'base 基线失败：{base_trial.get("error")}')
        best_scenarios = base_trial['scenarios']
        output = session.directory / 'resumed.json' if session and kept_git else base_path
        write_json_atomic(output, {
            'backend': plan['target']['backend'],
            'id': 'base', 'scenarios': best_scenarios, 'env': active_env, 'add_cfg': active_cfg,
            'profile_after_perf': profiling, 'run_dir': base_trial.get('run_dir'),
        })

    # Restore best_scenarios if resuming after committed winners.
    for lane in kept_git:
        row = existing.get(lane) or {}
        if not session and row.get('kept_scenarios'):
            best_scenarios = row['kept_scenarios']

    new_winners = []
    for order, unit in enumerate(plan['candidates'], 1):
        if unit.lane in kept_git or (resume and unit.lane in existing):
            continue
        if unit.skip_reason:
            write_lane_result(verify_dir, unit.lane, {
                'order': order, 'lane': unit.lane, 'tier': unit.tier,
                'verdict': 'SKIP', 'reason': unit.skip_reason, 'deltas_pct': {},
            })
            continue
        ok_apply, msg = apply_unit(verify_dir, root, plan['stage'], unit, repos)
        if not ok_apply:
            write_lane_result(verify_dir, unit.lane, {
                'order': order, 'lane': unit.lane, 'tier': unit.tier,
                'verdict': 'SKIP', 'reason': f'conflict: {msg}', 'deltas_pct': {},
            })
            continue

        trial_env = dict(active_env)
        trial_env.update(unit.env)
        trial_cfg = deep_merge(active_cfg, unit.add_cfg)
        if session:
            session.install(unit)
        cand_trial = _run_with_attempts(
            exec_fn, checker, verify_dir, plan, f'{unit.lane}_screen', trial_env, trial_cfg, unit.scenarios
        )
        if cand_trial.get('env_blocked'):
            restore()
            summary = build_summary(verify_dir, kept_lanes_from_git(verify_dir, repos, base_map))
            write_json_atomic(verify_dir / 'summary.json', summary)
            (verify_dir / 'summary.md').write_text(render_summary_md(summary), encoding='utf-8')
            return {'stopped': True, 'reason': 'ENV_BLOCKED', 'lane': unit.lane,
                    'details': cand_trial['error'], 'exit_code': 2}
        if not cand_trial.get('ok'):
            restore()
            write_lane_result(verify_dir, unit.lane, {
                'order': order, 'lane': unit.lane, 'tier': unit.tier,
                'verdict': 'FAIL', 'reason': cand_trial.get('error', 'trial_failed'),
                'deltas_pct': {}, 'probe_ok': None,
            })
            continue

        probe_ok, probe_msg = check_probe(unit.probe, cand_trial.get('log_text', ''), cand_trial['scenarios'])
        if session:
            if not session.prove():
                probe_ok, probe_msg = False, 'hot_path_not_witnessed'
            elif probe_ok is None:
                probe_ok = True
        screen = evaluate_screening(cand_trial['scenarios'], best_scenarios, gate,
                                    probe_ok=probe_ok if probe_ok is not None else True,
                                    only_scenarios=unit.scenarios)
        single_shot = int(gate.get('interleave_pairs', 2)) == 0
        if not screen['needs_interleave'] or single_shot:
            if screen['status'] == 'CANDIDATE_PASS' and single_shot:
                final_verdict = 'PASS'
            else:
                final_verdict = 'INCONCLUSIVE' if screen['status'] == 'INCONCLUSIVE' else 'FAIL'
            reason = probe_msg if probe_ok is False else screen['reason']
            record = {
                'order': order, 'lane': unit.lane, 'tier': unit.tier,
                'verdict': final_verdict, 'reason': reason,
                'deltas_pct': screen['deltas_pct'], 'max_spread_pct': screen['max_spread_pct'],
                'probe_ok': probe_ok, 'scenarios': cand_trial['scenarios'],
            }
            if final_verdict == 'PASS':
                record['commits'] = commit_unit(verify_dir, repos, unit)
                if session:
                    session.keep(unit)
                active_env = trial_env
                active_cfg = trial_cfg
                best_scenarios = cand_trial['scenarios']
                record['kept_scenarios'] = best_scenarios
                new_winners.append(unit.lane)
            else:
                restore()
            write_lane_result(verify_dir, unit.lane, record)
            continue

        # Interleaved A/B confirmation for CANDIDATE_PASS, gray zone, or noisy trials.
        pairs = []
        interleave_err = None
        for idx in range(int(gate.get('interleave_pairs', 2))):
            restore()
            base_i = _run_with_attempts(
                exec_fn, checker, verify_dir, plan, f'{unit.lane}_ab{idx}_base', active_env, active_cfg, unit.scenarios
            )
            if base_i.get('env_blocked'):
                summary = build_summary(verify_dir, kept_lanes_from_git(verify_dir, repos, base_map))
                write_json_atomic(verify_dir / 'summary.json', summary)
                (verify_dir / 'summary.md').write_text(render_summary_md(summary), encoding='utf-8')
                return {'stopped': True, 'reason': 'ENV_BLOCKED', 'lane': unit.lane,
                        'details': base_i['error'], 'exit_code': 2}
            if not base_i.get('ok'):
                interleave_err = f'interleave_base_failed({base_i.get("error")})'
                break
            ok_re, msg_re = apply_unit(verify_dir, root, plan['stage'], unit, repos)
            if not ok_re:
                interleave_err = f'interleave_reapply_failed({msg_re})'
                break
            if session:
                session.install(unit)
            cand_i = _run_with_attempts(
                exec_fn, checker, verify_dir, plan, f'{unit.lane}_ab{idx}_cand', trial_env, trial_cfg, unit.scenarios
            )
            if cand_i.get('env_blocked'):
                restore()
                summary = build_summary(verify_dir, kept_lanes_from_git(verify_dir, repos, base_map))
                write_json_atomic(verify_dir / 'summary.json', summary)
                (verify_dir / 'summary.md').write_text(render_summary_md(summary), encoding='utf-8')
                return {'stopped': True, 'reason': 'ENV_BLOCKED', 'lane': unit.lane,
                        'details': cand_i['error'], 'exit_code': 2}
            if not cand_i.get('ok'):
                interleave_err = f'interleave_cand_failed({cand_i.get("error")})'
                break
            p_ok_i, _ = check_probe(unit.probe, cand_i.get('log_text', ''), cand_i['scenarios'])
            if p_ok_i is False or (session and not session.prove()):
                probe_ok = False
                break
            pairs.append((base_i['scenarios'], cand_i['scenarios']))

        if interleave_err:
            restore()
            write_lane_result(verify_dir, unit.lane, {
                'order': order, 'lane': unit.lane, 'tier': unit.tier,
                'verdict': 'INCONCLUSIVE', 'reason': interleave_err,
                'deltas_pct': screen['deltas_pct'], 'probe_ok': probe_ok,
            })
            continue

        result = evaluate_interleaved(pairs, gate,
                                      probe_ok=probe_ok if probe_ok is not None else True,
                                      only_scenarios=unit.scenarios)
        record = {
            'order': order, 'lane': unit.lane, 'tier': unit.tier,
            'verdict': result['verdict'], 'reason': result['reason'],
            'deltas_pct': result['deltas_pct'], 'pair_deltas': result.get('pair_deltas'),
            'max_spread_pct': result.get('max_spread_pct'), 'pairs': result.get('pairs'),
            'probe_ok': probe_ok, 'scenarios': pairs[-1][1] if pairs else cand_trial['scenarios'],
        }
        if result['verdict'] == 'PASS':
            commits = commit_unit(verify_dir, repos, unit)
            if session:
                session.keep(unit)
            active_env = trial_env
            active_cfg = trial_cfg
            best_scenarios = pairs[-1][1]
            record['commits'] = commits
            record['kept_scenarios'] = best_scenarios
            new_winners.append(unit.lane)
        else:
            restore()
        write_lane_result(verify_dir, unit.lane, record)

    summary = build_summary(verify_dir, kept_lanes_from_git(verify_dir, repos, base_map))
    summary['final_check_recommended'] = bool(new_winners)
    write_json_atomic(verify_dir / 'summary.json', summary)
    (verify_dir / 'summary.md').write_text(render_summary_md(summary), encoding='utf-8')
    return summary
