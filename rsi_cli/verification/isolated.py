"""Run each candidate directly from its development Lane against one fixed Base."""

import hashlib
import json
from pathlib import Path
import subprocess

from . import prefill
from .harness import (
    _check_all_contracts,
    _default_exec_trial,
    _run_with_attempts,
    check_env,
    check_probe,
)
from .unit import CORE_REPOS, write_json_atomic
from .verdict import (
    build_summary,
    evaluate_interleaved,
    evaluate_screening,
    render_summary_md,
    write_lane_result,
)


def _git(repo, *args, check=True):
    return subprocess.run(
        ['git', '--no-optional-locks', '-C', str(repo), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def _fingerprint(directory):
    digest = hashlib.sha256()
    for name in CORE_REPOS:
        repo = Path(directory) / name
        if not repo.is_dir() or repo.resolve() != repo:
            raise ValueError(f'缺少独立仓库：{repo}')
        digest.update(name.encode())
        digest.update(_git(repo, 'rev-parse', 'HEAD').stdout.encode())
        digest.update(_git(repo, 'diff', '--binary', 'HEAD').stdout.encode())
        for line in _git(repo, 'status', '--porcelain', '-uall').stdout.splitlines():
            if line.startswith('?? '):
                path = repo / line[3:]
                digest.update(line.encode())
                if path.is_file():
                    digest.update(path.read_bytes())
    return digest.hexdigest()


def _root_from_output(output_dir):
    output_dir = Path(output_dir).resolve()
    if output_dir.parent.name != 'verify':
        raise ValueError('隔离验证的 --dir 必须位于 worktrees_rsi/verify/<batch>')
    return output_dir.parent.parent


def _lane_source(root, stage, lane, base_heads):
    path = root / 'feat' / stage / 'lanes' / lane
    if not path.is_dir() or path.resolve() != path:
        raise ValueError(f'缺少或非法 Lane：{path}')
    manifest_path = path / 'workspace/lane.json'
    if not manifest_path.is_file():
        raise ValueError(f'缺少 Lane 清单：{manifest_path}')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest.get('lane') != lane or manifest.get('stage') != stage:
        raise ValueError(f'{lane} 的 Lane 清单不匹配')
    for name, expected in base_heads.items():
        actual = manifest.get('worktrees', {}).get(name, {}).get('base')
        if actual != expected:
            raise ValueError(f'{lane} 的 {name} 基线不一致，需要 {expected[:8]}')
    return path


def _trial(output_dir, source_dir, plan, label, env, cfg, exec_trial):
    if exec_trial is not None:
        return exec_trial(output_dir, plan, label, env, cfg)
    return _default_exec_trial(output_dir, plan, label, env, cfg, source_dir=source_dir)


def run_isolated(output_dir, plan, resume=False, apply=False, exec_trial=None, env_checker=None):
    """Compare every Lane with the same Base without changing either checkout."""
    output_dir = Path(output_dir).resolve()
    root = _root_from_output(output_dir)
    base = root / 'base'
    base_heads = {}
    for name in CORE_REPOS:
        repo = base / name
        if not repo.is_dir():
            raise ValueError(f'缺少 Base 仓库：{repo}')
        base_heads[name] = _git(repo, 'rev-parse', 'HEAD').stdout.strip()

    candidates = []
    sources = {}
    for unit in plan['candidates']:
        try:
            source = _lane_source(root, plan['stage'], unit.lane, base_heads)
            sources[unit.lane] = source
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            candidates.append((unit, f'基线检查失败：{exc}'))
            continue
        candidates.append((unit, None))

    if not apply:
        return {
            'dry_run': True,
            'strategy': 'isolated',
            'verify_dir': str(output_dir),
            'base': str(base),
            'candidates': [unit.lane for unit, _ in candidates],
            'skipped': {unit.lane: reason for unit, reason in candidates if reason},
        }

    if output_dir.exists() and not resume:
        raise ValueError(f'验证目录已存在，使用 --resume 继续：{output_dir}')
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / 'runs').mkdir(exist_ok=True)
    checker = env_checker or check_env
    if plan['target']['backend'] == 'hot':
        raise ValueError('isolated 直接 Lane 验证暂不支持 hot，请使用 --strategy greedy')

    base_fingerprint = _fingerprint(base)
    base_trial = _run_with_attempts(
        lambda _d, p, label, env, cfg: _trial(output_dir, base, p, label, env, cfg, exec_trial),
        checker, output_dir, plan, 'base', {}, plan.get('base_additional_config', {}),
    )
    if not base_trial.get('ok'):
        raise ValueError(f'Base 基线失败：{base_trial.get("error")}')
    write_json_atomic(output_dir / 'runs/_base/result.json', {
        'strategy': 'isolated', 'id': 'base', 'scenarios': base_trial['scenarios'],
        'run_dir': base_trial.get('run_dir'), 'fingerprint': base_fingerprint,
    })

    rows = []
    for order, (unit, skip_reason) in enumerate(candidates, 1):
        if skip_reason or unit.skip_reason:
            record = {'order': order, 'lane': unit.lane, 'tier': unit.tier,
                      'verdict': 'SKIP', 'reason': skip_reason or unit.skip_reason,
                      'deltas_pct': {}}
            write_lane_result(output_dir, unit.lane, record)
            rows.append(record)
            continue
        source = sources[unit.lane]
        before = _fingerprint(source)
        pairs = []
        probe_ok = None
        error = None
        for index in range(max(1, int(plan['gate'].get('interleave_pairs', 2)))):
            if _fingerprint(base) != base_fingerprint or _fingerprint(source) != before:
                error = 'Base 或 Lane 在验证期间发生变化'
                break
            base_trial_i = _run_with_attempts(
                lambda _d, p, label, env, cfg: _trial(output_dir, base, p, label, env, cfg, exec_trial),
                checker, output_dir, plan, f'{unit.lane}_ab{index}_base', {},
                plan.get('base_additional_config', {}), unit.scenarios,
            )
            candidate_trial = _run_with_attempts(
                lambda _d, p, label, env, cfg: _trial(output_dir, source, p, label, env, cfg, exec_trial),
                checker, output_dir, plan, f'{unit.lane}_ab{index}_candidate', unit.env,
                unit.add_cfg, unit.scenarios,
            )
            if not base_trial_i.get('ok') or not candidate_trial.get('ok'):
                error = f'隔离 A/B 运行失败：{base_trial_i.get("error") or candidate_trial.get("error")}'
                break
            probe_ok, _ = check_probe(unit.probe, candidate_trial.get('log_text', ''), candidate_trial['scenarios'])
            pairs.append((base_trial_i['scenarios'], candidate_trial['scenarios']))
        if error:
            record = {'order': order, 'lane': unit.lane, 'tier': unit.tier,
                      'verdict': 'INCONCLUSIVE', 'reason': error, 'deltas_pct': {}}
        else:
            result = evaluate_interleaved(pairs, plan['gate'], probe_ok=probe_ok if probe_ok is not None else True,
                                          only_scenarios=unit.scenarios)
            record = {'order': order, 'lane': unit.lane, 'tier': unit.tier,
                      'verdict': result['verdict'], 'reason': result['reason'],
                      'deltas_pct': result['deltas_pct'], 'pair_deltas': result.get('pair_deltas'),
                      'max_spread_pct': result.get('max_spread_pct'), 'probe_ok': probe_ok,
                      'scenarios': pairs[-1][1] if pairs else {}}
        if _fingerprint(source) != before:
            raise ValueError(f'{unit.lane} 在验证期间发生修改，结果作废')
        write_lane_result(output_dir, unit.lane, record)
        rows.append(record)

    summary = {'strategy': 'isolated', 'verify_dir': str(output_dir), 'base': json.loads((output_dir / 'runs/_base/result.json').read_text()),
               'kept': [r['lane'] for r in rows if r['verdict'] == 'PASS'], 'rows': rows,
               'counts': {key: sum(r['verdict'] == key for r in rows) for key in ('PASS', 'FAIL', 'INCONCLUSIVE', 'SKIP')}}
    write_json_atomic(output_dir / 'summary.json', summary)
    (output_dir / 'summary.md').write_text(render_summary_md(summary), encoding='utf-8')
    return summary
