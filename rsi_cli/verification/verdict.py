"""Plan validation, four-state verdicts with interleaved confirmation, and independent per-lane results."""
import json
from pathlib import Path
import statistics

import yaml

from .unit import ChangeUnit, NAME_RE, STAGES, deep_merge, write_json_atomic

PRESET_DIR = Path(__file__).with_name('presets')
VERDICTS = ('PASS', 'FAIL', 'INCONCLUSIVE', 'SKIP')


def load_preset(stage):
    path = PRESET_DIR / f'{stage}.yaml'
    if not path.is_file():
        return None
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def load_plan(plan_path, *, mode=None, profile_after_perf=False, backend=None, strategy=None):
    raw = yaml.safe_load(Path(plan_path).read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('plan 必须是 YAML/JSON 对象')
    target = raw.get('target') or {}
    stage = raw.get('stage') or target.get('stage')
    if stage not in STAGES:
        raise ValueError('plan.target.stage 必须为 prefill 或 decode')
    selected_mode = mode or raw.get('mode') or ('test_prof' if raw.get('profile_after_perf') else 'test')
    if selected_mode not in ('test', 'prof', 'test_prof', 'acc'):
        raise ValueError('mode 必须是 test、prof、test_prof 或 acc')
    if type(raw.get('profile_after_perf', False)) is not bool:
        raise ValueError('profile_after_perf 必须为布尔值')
    profile_after_perf = profile_after_perf or raw.get('profile_after_perf', False) or selected_mode == 'test_prof'
    preset_data = {}
    preset_name = raw.get('preset')
    if preset_name:
        preset_path = PRESET_DIR / f'{preset_name}.yaml'
        if not preset_path.is_file():
            # Allow shorthand like prefill_dual -> prefill.yaml when name matches inside yaml.
            loaded = load_preset(stage)
            if loaded and loaded.get('name') == preset_name:
                preset_data = loaded
            else:
                raise ValueError(f'未知 preset：{preset_name}')
        else:
            preset_data = yaml.safe_load(preset_path.read_text(encoding='utf-8'))
        if preset_data.get('stage') != stage:
            raise ValueError(f'preset {preset_name} 与阶段 {stage} 不匹配')
    elif not raw.get('scenarios'):
        preset_data = load_preset(stage) or {}

    merged_target = deep_merge(preset_data.get('target') or {}, target)
    merged_target['stage'] = stage
    for req in ('node', 'container'):
        if not isinstance(merged_target.get(req), str) or not merged_target[req].strip():
            raise ValueError(f'plan.target.{req} 必填')
    backend = backend or target.get('backend') or raw.get('backend') or preset_data.get('backend') or 'cold'
    if backend not in ('cold', 'hot'):
        raise ValueError('backend 必须是 cold 或 hot')
    merged_target['backend'] = backend
    for key in ('require_gpu', 'require_manual_clock_mhz', 'max_vram_pct'):
        if key in merged_target:
            raise ValueError(f'target.{key} 由资源池管理，请在 rsi resource acquire 时指定')
    if type(merged_target.setdefault('preload_weights', False)) is not bool:
        raise ValueError('target.preload_weights 必须为布尔值')
    if 'reuse_client' in merged_target:
        if stage != 'decode' or type(merged_target['reuse_client']) is not bool:
            raise ValueError('target.reuse_client 仅适用于 Decode，必须为布尔值')
    if 'warmup_output_len' in merged_target:
        length = merged_target['warmup_output_len']
        if stage != 'decode' or type(length) is not int or length <= 0:
            raise ValueError('target.warmup_output_len 仅适用于 Decode，必须为正整数')

    scenarios = raw.get('scenarios') or preset_data.get('scenarios')
    if not isinstance(scenarios, list) or (not scenarios and selected_mode in ('test', 'test_prof')):
        raise ValueError('plan 缺少 scenarios')
    scenarios = scenarios or []
    sc_names = set()
    for sc in scenarios:
        if not isinstance(sc, dict) or not sc.get('name') or not NAME_RE.fullmatch(str(sc['name'])):
            raise ValueError(f'无效 scenario 名称：{sc}')
        if sc['name'] in sc_names:
            raise ValueError(f'重复 scenario 名称：{sc["name"]}')
        sc_names.add(sc['name'])
        if stage == 'decode':
            output_len = sc.get('output_len', 1024)
            if type(output_len) is not int or output_len <= 0:
                raise ValueError('Decode output_len 必须为正整数')

    gate = deep_merge(preset_data.get('gate') or {}, raw.get('gate') or {})
    if stage == 'decode' and gate.get('metric') == 'rps' and 'higher_is_better' not in (raw.get('gate') or {}):
        gate['higher_is_better'] = True
    if selected_mode in ('test', 'test_prof'):
        required_gate = ('metric', 'min_gain_pct', 'max_regress_pct', 'max_spread_pct')
    else:
        required_gate = ()
    for key in required_gate:
        if key not in gate:
            raise ValueError(f'plan.gate 缺少必填项：{key}')
    gate['strategy'] = strategy or gate.get('strategy', 'isolated')
    if gate['strategy'] not in ('isolated', 'greedy'):
        raise ValueError('plan.gate.strategy 必须为 isolated 或 greedy')
    gate.setdefault('higher_is_better', True)
    if required_gate:
        gate.setdefault('confirm_zone_min_pct', gate['max_regress_pct'])
        gate.setdefault('confirm_zone_max_pct', max(3.0, float(gate['min_gain_pct']) * 2))
    gate.setdefault('interleave_pairs', 2)
    gate.setdefault('max_attempts', 3)
    gate.setdefault('timeout_s', 1200)
    if 'round_timeout_s' in gate:
        seconds = gate['round_timeout_s']
        if type(seconds) is not int or seconds <= 0 or seconds > int(gate['timeout_s']):
            raise ValueError('round_timeout_s 必须为正整数且不能超过 timeout_s')
    gate.setdefault('abort_on_log', ['WorkerProc hit an exception'])

    base_cfg = deep_merge(preset_data.get('base_additional_config') or {}, raw.get('base_additional_config') or {})
    candidates_raw = raw.get('candidates')
    if not isinstance(candidates_raw, list) or not candidates_raw:
        raise ValueError('plan.candidates 必须是非空列表')
    seen_lanes = set()
    units = []
    for entry in candidates_raw:
        if not isinstance(entry, dict) or not entry.get('lane'):
            raise ValueError(f'无效候选：{entry}')
        lane = str(entry['lane'])
        if not NAME_RE.fullmatch(lane):
            raise ValueError(f'无效 lane 名称：{lane}')
        if lane in seen_lanes:
            raise ValueError(f'重复候选 lane：{lane}')
        seen_lanes.add(lane)
        sc_override = entry.get('scenarios')
        if sc_override is not None:
            unknown = set(sc_override) - sc_names
            if unknown:
                raise ValueError(f'{lane} 引用了未知场景：{sorted(unknown)}')
            sc_override = tuple(sc_override)
        hot = entry.get('hot')
        skip = entry.get('skip_reason')
        if backend == 'hot' and isinstance(hot, dict):
            skip = skip or hot.get('skip_reason')
        units.append(ChangeUnit(
            lane=lane,
            tier=str(entry.get('tier', 'default')),
            env={str(k): str(v) for k, v in (entry.get('env') or {}).items()},
            add_cfg=entry.get('add_cfg') or {},
            probe=entry.get('probe'),
            skip_reason=skip,
            scenarios=sc_override,
            hot=hot,
        ))
    if backend == 'hot':
        from .hot import validate_units
        validate_units(units, stage)
    if selected_mode == 'test_prof' and stage == 'prefill':
        preset = load_preset('prefill')
        if merged_target['backend'] != 'cold' or scenarios != preset['scenarios']:
            raise ValueError('同服采样要求 cold 和 prefill_dual 默认双场景及合同')
        for key in ('strategy', 'metric', 'higher_is_better', 'min_gain_pct', 'max_regress_pct'):
            if gate[key] != preset['gate'][key]:
                raise ValueError(f'同服采样要求 prefill_dual 门槛：{key}')
        if int(gate['interleave_pairs']) < 1 or any(u.scenarios and set(u.scenarios) != sc_names for u in units):
            raise ValueError('同服采样要求双场景交错复测')
    return {
        'mode': selected_mode,
        'profile_after_perf': profile_after_perf,
        'stage': stage,
        'target': merged_target,
        'scenarios': scenarios,
        'gate': gate,
        'base_additional_config': base_cfg,
        'candidates': units,
    }


def compute_deltas(candidate_scenarios, baseline_scenarios, metric, higher_is_better=True, only_scenarios=None):
    names = list(only_scenarios) if only_scenarios else list(baseline_scenarios.keys())
    deltas = {}
    for name in names:
        cand = candidate_scenarios.get(name) or {}
        base = baseline_scenarios.get(name) or {}
        c_val = cand.get(metric)
        b_val = base.get(metric)
        if not isinstance(c_val, (int, float)) or not isinstance(b_val, (int, float)) or b_val == 0:
            raise ValueError(f'场景 {name} 缺少有效指标 {metric}')
        raw_pct = (c_val / b_val - 1.0) * 100.0
        deltas[name] = round(raw_pct if higher_is_better else -raw_pct, 4)
    return deltas


def _max_spread(scenarios_map, only_scenarios=None):
    names = list(only_scenarios) if only_scenarios else list(scenarios_map.keys())
    spreads = []
    for name in names:
        val = (scenarios_map.get(name) or {}).get('spread_pct')
        if isinstance(val, (int, float)):
            spreads.append(float(val))
    return max(spreads) if spreads else 0.0


def evaluate_screening(candidate_scenarios, baseline_scenarios, gate, probe_ok=True, only_scenarios=None):
    """Single screening pass verdict before optional interleaved confirmation."""
    if probe_ok is False:
        return {
            'status': 'INCONCLUSIVE',
            'reason': 'probe_not_triggered',
            'needs_interleave': False,
            'deltas_pct': {},
            'max_spread_pct': _max_spread(candidate_scenarios, only_scenarios),
        }
    deltas = compute_deltas(
        candidate_scenarios,
        baseline_scenarios,
        gate['metric'],
        gate.get('higher_is_better', True),
        only_scenarios,
    )
    spread = _max_spread(candidate_scenarios, only_scenarios)
    if spread > float(gate['max_spread_pct']):
        return {
            'status': 'INCONCLUSIVE',
            'reason': f'high_spread({spread:.2f}%>{gate["max_spread_pct"]}%)',
            'needs_interleave': True,
            'deltas_pct': deltas,
            'max_spread_pct': spread,
        }
    best_gain = max(deltas.values())
    worst = min(deltas.values())
    min_gain = float(gate['min_gain_pct'])
    max_regress = float(gate['max_regress_pct'])
    zone_min = float(gate.get('confirm_zone_min_pct', max_regress))
    zone_max = float(gate.get('confirm_zone_max_pct', max(3.0, min_gain * 2)))
    if best_gain >= min_gain and worst >= max_regress:
        return {
            'status': 'CANDIDATE_PASS',
            'reason': 'passes_screening_needs_interleave',
            'needs_interleave': True,
            'deltas_pct': deltas,
            'max_spread_pct': spread,
        }
    if worst >= max_regress and zone_min <= best_gain <= zone_max:
        return {
            'status': 'INCONCLUSIVE',
            'reason': 'gray_zone_needs_interleave',
            'needs_interleave': True,
            'deltas_pct': deltas,
            'max_spread_pct': spread,
        }
    return {
        'status': 'FAIL',
        'reason': 'below_gate',
        'needs_interleave': False,
        'deltas_pct': deltas,
        'max_spread_pct': spread,
    }


def evaluate_interleaved(pairs, gate, probe_ok=True, only_scenarios=None):
    """Decide final PASS/FAIL/INCONCLUSIVE from interleaved (base, cand) trial pairs."""
    if probe_ok is False:
        return {'verdict': 'INCONCLUSIVE', 'reason': 'probe_not_triggered', 'deltas_pct': {}, 'pairs': len(pairs)}
    if not pairs:
        return {'verdict': 'INCONCLUSIVE', 'reason': 'no_interleaved_pairs', 'deltas_pct': {}, 'pairs': 0}
    per_scenario = {}
    max_spread = 0.0
    for base_sc, cand_sc in pairs:
        d = compute_deltas(cand_sc, base_sc, gate['metric'], gate.get('higher_is_better', True), only_scenarios)
        for key, value in d.items():
            per_scenario.setdefault(key, []).append(value)
        max_spread = max(max_spread, _max_spread(base_sc, only_scenarios), _max_spread(cand_sc, only_scenarios))
    med_deltas = {k: round(statistics.median(v), 4) for k, v in per_scenario.items()}
    if max_spread > float(gate['max_spread_pct']):
        return {
            'verdict': 'INCONCLUSIVE',
            'reason': f'high_spread({max_spread:.2f}%>{gate["max_spread_pct"]}%)',
            'deltas_pct': med_deltas,
            'pair_deltas': per_scenario,
            'max_spread_pct': max_spread,
            'pairs': len(pairs),
        }
    min_gain = float(gate['min_gain_pct'])
    max_regress = float(gate['max_regress_pct'])
    best_gain = max(med_deltas.values())
    worst = min(med_deltas.values())
    if best_gain >= min_gain and worst >= max_regress:
        # Require every winning scenario to stay positive in every pair.
        winning = [k for k, v in med_deltas.items() if v >= min_gain]
        consistent = all(all(x > 0 for x in per_scenario[k]) for k in winning)
        if not consistent:
            return {
                'verdict': 'INCONCLUSIVE',
                'reason': 'mixed_pair_direction',
                'deltas_pct': med_deltas,
                'pair_deltas': per_scenario,
                'max_spread_pct': max_spread,
                'pairs': len(pairs),
            }
        return {
            'verdict': 'PASS',
            'reason': 'interleaved_confirmed',
            'deltas_pct': med_deltas,
            'pair_deltas': per_scenario,
            'max_spread_pct': max_spread,
            'pairs': len(pairs),
        }
    return {
        'verdict': 'FAIL',
        'reason': 'below_gate_after_interleave',
        'deltas_pct': med_deltas,
        'pair_deltas': per_scenario,
        'max_spread_pct': max_spread,
        'pairs': len(pairs),
    }


def write_lane_result(verify_dir, lane, record):
    path = Path(verify_dir) / 'runs' / lane / 'result.json'
    write_json_atomic(path, record)
    return path


def load_lane_results(verify_dir):
    runs_dir = Path(verify_dir) / 'runs'
    if not runs_dir.is_dir():
        return []
    rows = []
    for path in sorted(runs_dir.glob('*/result.json')):
        if path.parent.name.startswith('_'):
            continue
        rows.append(json.loads(path.read_text(encoding='utf-8')))
    rows.sort(key=lambda r: (r.get('order', 10**9), r.get('lane', '')))
    return rows


def build_summary(verify_dir, kept_lanes=None):
    verify_dir = Path(verify_dir)
    base_path = verify_dir / 'runs/_base/result.json'
    base = json.loads(base_path.read_text(encoding='utf-8')) if base_path.is_file() else None
    rows = load_lane_results(verify_dir)
    counts = {v: 0 for v in VERDICTS}
    for row in rows:
        verdict = row.get('verdict')
        if verdict in counts:
            counts[verdict] += 1
    if kept_lanes is None:
        kept_lanes = [r['lane'] for r in rows if r.get('verdict') == 'PASS']
    profiles = {}
    if base and base.get('profile_after_perf'):
        for path in sorted((verify_dir / 'runs/_profiles').glob('*.json')):
            profiles[path.stem] = json.loads(path.read_text(encoding='utf-8'))
    return {
        **({'profiles': profiles} if profiles else {}),
        'verify_dir': str(verify_dir),
        'base': base,
        'kept': list(kept_lanes),
        'counts': counts,
        'rows': rows,
    }


def render_summary_md(summary):
    lines = [
        f'# 验证汇总（{Path(summary["verify_dir"]).name}）',
        '',
        f'保留：{", ".join(summary["kept"]) if summary["kept"] else "仅 base"}',
        f'统计：PASS={summary["counts"]["PASS"]} FAIL={summary["counts"]["FAIL"]} '
        f'INCONCLUSIVE={summary["counts"]["INCONCLUSIVE"]} SKIP={summary["counts"]["SKIP"]}',
        '',
        '| # | Lane | 级别 | 裁决 | Δ% | 最大波动% | 探针 | 原因 |',
        '|---:|---|---|---|---:|---:|---|---|',
    ]
    for idx, row in enumerate(summary['rows'], 1):
        deltas = row.get('deltas_pct') or {}
        d_str = ', '.join(f'{k}:{v:+.2f}%' for k, v in deltas.items()) if deltas else '-'
        sp = row.get('max_spread_pct')
        sp_str = f'{sp:.2f}%' if isinstance(sp, (int, float)) else '-'
        probe = row.get('probe_ok')
        p_str = '-' if probe is None else ('ok' if probe else 'miss')
        lines.append(
            f'| {idx} | `{row.get("lane")}` | {row.get("tier", "-")} | **{row.get("verdict")}** '
            f'| {d_str} | {sp_str} | {p_str} | {row.get("reason", "")} |'
        )
    if summary.get('profiles'):
        lines.extend(['', '## 同服采样（独立诊断）', ''])
        for label, report in summary['profiles'].items():
            state = 'OK' if report['ok'] else report['error']
            lines.append(f'- {label} {state} {report["run_dir"]}')
    return '\n'.join(lines) + '\n'
