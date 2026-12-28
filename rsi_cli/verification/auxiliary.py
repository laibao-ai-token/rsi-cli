"""Run the non-performance verification modes and record their evidence."""
import json
from pathlib import Path

from .harness import _default_exec_trial, check_env
from .unit import write_json_atomic


def _root_from_output(output_dir):
    output_dir = Path(output_dir).resolve()
    if output_dir.parent.name != 'verify':
        raise ValueError('验证目录必须位于 worktrees_rsi/verify/<batch>')
    return output_dir.parent.parent


def run_auxiliary(output_dir, plan, resume=False, apply=False, exec_trial=None, env_checker=None):
    output_dir = Path(output_dir).resolve()
    root = _root_from_output(output_dir)
    candidates = []
    for unit in plan['candidates']:
        source = root / 'feat' / plan['stage'] / 'lanes' / unit.lane
        candidates.append((unit, source if source.is_dir() else None))

    if not apply:
        return {
            'dry_run': True,
            'mode': plan['mode'],
            'verify_dir': str(output_dir),
            'candidates': [unit.lane for unit, _ in candidates],
        }
    if output_dir.exists() and not resume:
        raise ValueError(f'验证目录已存在，使用 --resume 继续：{output_dir}')
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / 'runs').mkdir(exist_ok=True)
    checker = env_checker or check_env
    rows = []
    for order, (unit, source) in enumerate(candidates, 1):
        record = {'order': order, 'lane': unit.lane, 'mode': plan['mode']}
        if unit.skip_reason or source is None:
            record.update(verdict='SKIP', reason=unit.skip_reason or 'missing_lane')
        else:
            target = plan['target']
            env = checker(target['node'], target['container'],
                          require_gpu=target.get('require_gpu'),
                          require_manual_mhz=target.get('require_manual_clock_mhz'),
                          max_vram_pct=target.get('max_vram_pct', 5))
            if not env['ok']:
                record.update(verdict='INCONCLUSIVE', reason='environment_blocked', details=env)
            else:
                trial = (exec_trial(output_dir, plan, unit.lane, unit.env, unit.add_cfg)
                         if exec_trial else _default_exec_trial(
                             output_dir, plan, unit.lane, unit.env, unit.add_cfg, source_dir=source))
                record.update(
                    verdict='PASS' if trial.get('ok') else 'FAIL',
                    reason='completed' if trial.get('ok') else trial.get('error', 'trial_failed'),
                    run_dir=trial.get('run_dir'),
                    log=trial.get('log_text', ''),
                )
        write_json_atomic(output_dir / 'runs' / unit.lane / 'result.json', record)
        rows.append(record)
    summary = {
        'mode': plan['mode'],
        'verify_dir': str(output_dir),
        'kept': [],
        'rows': rows,
        'counts': {key: sum(row['verdict'] == key for row in rows)
                   for key in ('PASS', 'FAIL', 'INCONCLUSIVE', 'SKIP')},
    }
    write_json_atomic(output_dir / 'summary.json', summary)
    return summary
