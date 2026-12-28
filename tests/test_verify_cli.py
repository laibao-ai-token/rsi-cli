from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from rsi_cli import cli
from rsi_cli.verification.harness import (
    check_env,
    check_probe,
    parse_clock_info,
    parse_hy_smi,
    run_queue,
    validate_contract,
)
from rsi_cli.verification.unit import (
    ChangeUnit,
    commit_unit,
    init_workspace,
    kept_lanes_from_git,
    render_additional_config_wrapper,
    snapshot_assets,
    verify_assets_unchanged,
)
from rsi_cli.verification.verdict import evaluate_interleaved, evaluate_screening, load_plan


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, text=True, capture_output=True)


def _sc(s1_rps, s2_rps, sp1=0.3, sp2=0.3):
    return {
        's1_64k_hit90': {
            'passed': True, 'completed': 64, 'failed': 0, 'wrong_usage': 0,
            'cache_hit_pct': 89.84, 'rps': s1_rps, 'spread_pct': sp1,
        },
        's2_4k_hit0': {
            'passed': True, 'completed': 128, 'failed': 0, 'wrong_usage': 0,
            'cache_hit_pct': 0.0, 'rps': s2_rps, 'spread_pct': sp2,
        },
    }


def _make_root(tmp_path):
    root = Path(tmp_path).resolve()
    for stage in ('prefill', 'decode'):
        stage_root = root / 'feat' / stage
        (stage_root / 'lanes').mkdir(parents=True)
        for name in ('adapter-das', 'vllm-hcu'):
            origin = root / 'origin' / stage / name
            origin.mkdir(parents=True)
            _git(origin, 'init', '-q', '-b', 'rsi/base')
            _git(origin, 'config', 'user.email', 't@t')
            _git(origin, 'config', 'user.name', 't')
            (origin / 'code.py').write_text('VALUE = 0\n', encoding='utf-8')
            _git(origin, 'add', 'code.py')
            _git(origin, 'commit', '-qm', 'init')
            _git(origin, 'worktree', 'add', '-q', '-b', f'rsi/{stage[0]}', str(stage_root / name))
        ifb = stage_root / 'workspace/ifb'
        side = stage[0]
        (ifb / side).mkdir(parents=True)
        (ifb / 'runtime.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (ifb / side / f'bench_{side}.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (ifb / side / f'serve_{side}.sh').write_text(
            '#!/usr/bin/env bash\n'
            'expert_map_path=/tmp/map.json\n'
            'vllm serve --additional-config "{\\"a\\":1,\\"expert_map_path\\":\\"${expert_map_path}\\"}" \\\n'
            '  --port 1659\n',
            encoding='utf-8',
        )
        if side == 'p':
            prof = ifb / 'assets/prof_p'
            (prof / 'dpsk-v41-dp8ep8-lib').mkdir(parents=True)
            (prof / 'dpsk-v41-dp8ep8-lib/lib.so').write_text('bin', encoding='utf-8')
            (prof / 'map.json').write_text('{"k":1}\n', encoding='utf-8')
    return root


def _make_lane(root, stage, lane, vllm_value, untracked=None):
    lane_dir = root / 'feat' / stage / 'lanes' / lane
    for name in ('adapter-das', 'vllm-hcu'):
        _git(root / 'feat' / stage / name, 'worktree', 'add', '-q', '-b', f'rsi/{stage[0]}-{lane}',
             str(lane_dir / name), 'rsi/base')
    if vllm_value is not None:
        (lane_dir / 'vllm-hcu/code.py').write_text(f'VALUE = {vllm_value}\n', encoding='utf-8')
    if untracked:
        (lane_dir / 'vllm-hcu' / untracked).write_text('extra = 1\n', encoding='utf-8')


class TestVerifyCore(unittest.TestCase):
    def test_parse_hy_smi_and_clock(self):
        free_out = '\n'.join(f'{i} 35 120 0% 0% 0% 100W' for i in range(8))
        self.assertTrue(parse_hy_smi(free_out)['ok'])
        busy_out = free_out.replace('3 35 120 0% 0% 0%', '3 35 120 0% 0% 42%')
        self.assertFalse(parse_hy_smi(busy_out)['ok'])
        self.assertIn('HCU3=42%', parse_hy_smi(busy_out)['reason'])
        self.assertFalse(parse_clock_info('GPU 0: auto\n1200 MHz', expected_mhz=1350)['ok'])
        self.assertFalse(parse_clock_info('GPU 0: manual\n1200 MHz', expected_mhz=1350)['ok'])
        self.assertTrue(parse_clock_info('GPU 0: manual\n1350 MHz', expected_mhz=1350)['ok'])

    def test_check_env_mock(self):
        def ok_runner(node, cmd, timeout=15):
            if 'hy-smi 2>' in cmd:
                return subprocess.CompletedProcess(cmd, 0, '\n'.join(f'{i} 35 120 0% 0% 1% 100W' for i in range(8)), '')
            if 'docker inspect' in cmd:
                return subprocess.CompletedProcess(cmd, 0, 'true\n', '')
            if 'showproductname' in cmd:
                return subprocess.CompletedProcess(cmd, 0, 'BW1101 96G\n', '')
            return subprocess.CompletedProcess(cmd, 0, 'manual 1350 MHz\n', '')
        rep = check_env('nmz18', 'c', require_gpu='BW1101', require_manual_mhz=1350, runner=ok_runner)
        self.assertTrue(rep['ok'])

    def test_contract_and_probe(self):
        contract = {'completed': 64, 'failed': 0, 'wrong_usage': 0, 'min_cache_hit_pct': 89.0}
        sc = _sc(6.5, 12.4)
        self.assertTrue(validate_contract(sc['s1_64k_hit90'], contract)[0])
        sc['s1_64k_hit90']['cache_hit_pct'] = 50.0
        self.assertFalse(validate_contract(sc['s1_64k_hit90'], contract)[0])
        self.assertEqual(check_probe({'log_regex': 'OPT_HIT'}, 'nothing here')[0], False)
        self.assertEqual(check_probe({'log_regex': 'OPT_HIT'}, 'ok OPT_HIT=1')[0], True)
        self.assertIsNone(check_probe(None, 'anything')[0])

    def test_wrapper_eliminates_string_literal_replace_and_passes_bash_n(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'serve_p.sh'
            out = Path(tmp) / 'serve_p_wrapped.sh'
            src.write_text(
                '#!/usr/bin/env bash\n'
                'expert_map_path=/tmp/map.json\n'
                'echo --additional-config "{\\"a\\":1,\\"expert_map_path\\":\\"${expert_map_path}\\"}" \\\n'
                '  --port 1659\n',
                encoding='utf-8',
            )
            render_additional_config_wrapper(src, out)
            self.assertIn('IFB_ADDITIONAL_CONFIG_FILE', out.read_text(encoding='utf-8'))
            self.assertNotIn('IFB_ADDITIONAL_CONFIG_FILE', src.read_text(encoding='utf-8'))
            subprocess.run(['bash', '-n', str(out)], check=True)
            cfg = Path(tmp) / 'cfg.json'
            cfg.write_text(json.dumps({'b': 2, 'expert_map_path': '${expert_map_path}'}), encoding='utf-8')
            env = {'PATH': '/usr/bin:/bin', 'IFB_ADDITIONAL_CONFIG_FILE': str(cfg)}
            res = subprocess.run(['bash', str(out)], env=env, check=True, text=True, capture_output=True)
            self.assertIn('{"b":2,"expert_map_path":"/tmp/map.json"}', res.stdout)

    def test_screening_and_interleaved_verdicts(self):
        gate = {
            'metric': 'rps', 'higher_is_better': True,
            'min_gain_pct': 1.0, 'max_regress_pct': -1.0,
            'max_spread_pct': 3.0, 'confirm_zone_min_pct': -1.0, 'confirm_zone_max_pct': 3.0,
        }
        # High spread becomes INCONCLUSIVE, not FAIL.
        noisy = evaluate_screening(_sc(6.50, 12.10, sp1=0.6, sp2=7.3), _sc(6.47, 12.38), gate)
        self.assertEqual(noisy['status'], 'INCONCLUSIVE')
        self.assertTrue(noisy['needs_interleave'])
        # Clear regression skips interleaving and fails immediately.
        bad = evaluate_screening(_sc(6.0, 11.5), _sc(6.47, 12.38), gate)
        self.assertEqual(bad['status'], 'FAIL')
        self.assertFalse(bad['needs_interleave'])
        # Missing probe becomes INCONCLUSIVE without misleading FAIL.
        miss = evaluate_screening(_sc(6.8, 12.4), _sc(6.47, 12.38), gate, probe_ok=False)
        self.assertEqual(miss['status'], 'INCONCLUSIVE')
        self.assertEqual(miss['reason'], 'probe_not_triggered')
        # Consistent interleaved pairs confirm PASS; mixed directions yield INCONCLUSIVE.
        ok = evaluate_interleaved([(_sc(6.40, 12.30), _sc(6.55, 12.35)),
                                   (_sc(6.42, 12.28), _sc(6.58, 12.32))], gate)
        self.assertEqual(ok['verdict'], 'PASS')
        mixed = evaluate_interleaved([(_sc(6.40, 12.30), _sc(6.60, 12.35)),
                                      (_sc(6.42, 12.28), _sc(6.41, 12.32))], gate)
        self.assertEqual(mixed['verdict'], 'INCONCLUSIVE')
        self.assertEqual(mixed['reason'], 'mixed_pair_direction')


class TestVerifyWorkflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = _make_root(self.tmp.name)

    def _run_cli(self, *args, failure=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, '--json'])
        self.assertEqual(code, 2 if failure else 0, err.getvalue())
        return json.loads(err.getvalue() if failure else out.getvalue())

    def test_init_named_branch_assets_drift_and_queue_with_crash_recovery(self):
        # Preview creates nothing.
        preview = self._run_cli('verify', 'init', 'prefill', 'b1', '--root', str(self.root))
        self.assertTrue(preview['dry_run'])
        self.assertEqual(preview['branch'], 'rsi/verify-p-b1')
        self.assertFalse((self.root / 'verify/b1').exists())

        init_workspace(self.root, 'prefill', 'b1', apply=True)
        verify_dir = self.root / 'verify/b1'
        self.assertTrue((verify_dir / 'verify.json').is_file())
        self.assertEqual(
            _git(verify_dir / 'vllm-hcu', 'branch', '--show-current').stdout.strip(),
            'rsi/verify-p-b1',
        )
        # Asset snapshot detects tampering.
        saved = snapshot_assets(verify_dir / 'workspace/ifb/assets')
        self.assertTrue(verify_assets_unchanged(saved, saved)[0])

        # Prepare lanes: PASS winner, probe-miss INCONCLUSIVE, clear FAIL, CONFLICT, and SKIP.
        _make_lane(self.root, 'prefill', 'TRA-1', 1)
        _make_lane(self.root, 'prefill', 'TRA-2', None, untracked='opt2.py')
        _make_lane(self.root, 'prefill', 'TRA-3', None, untracked='opt3.py')
        _make_lane(self.root, 'prefill', 'TRA-4', 4)

        plan_path = Path(self.tmp.name) / 'plan.yaml'
        plan_path.write_text(yaml.safe_dump({
            'preset': 'prefill_dual',
            'target': {'stage': 'prefill', 'node': 'nmz18', 'container': 'c1'},
            'candidates': [
                {'lane': 'TRA-1', 'tier': 'Pass', 'env': {'OPT_1': '1'}},
                {'lane': 'TRA-2', 'tier': 'Pass', 'probe': {'log_regex': 'OPT2_ON'}},
                {'lane': 'TRA-3', 'tier': 'Fix'},
                {'lane': 'TRA-4', 'tier': 'Fix'},
                {'lane': 'TRA-5', 'tier': 'Skip', 'skip_reason': 'mooncake_2node'},
            ],
        }), encoding='utf-8')
        plan = load_plan(plan_path)
        self.assertEqual(plan['target']['require_gpu'], 'BW1101')

        def fake_exec(vdir, pl, label, env_map, add_cfg):
            if label == 'base':
                return {'ok': True, 'log_text': '', 'scenarios': _sc(6.40, 12.30)}
            if label.startswith('TRA-1_'):
                if label.endswith('_base'):
                    return {'ok': True, 'log_text': '', 'scenarios': _sc(6.40, 12.30)}
                return {'ok': True, 'log_text': '', 'scenarios': _sc(6.60, 12.35)}
            if label.startswith('TRA-2_'):
                return {'ok': True, 'log_text': 'OPT2 did not run', 'scenarios': _sc(6.60, 12.35)}
            if label.startswith('TRA-3_'):
                return {'ok': True, 'log_text': '', 'scenarios': _sc(6.00, 11.00)}
            return {'ok': True, 'log_text': '', 'scenarios': _sc(6.40, 12.30)}

        ok_env = lambda *a, **kw: {'ok': True, 'checks': {}}
        summary = run_queue(verify_dir, plan, apply=True, exec_trial=fake_exec, env_checker=ok_env)
        by_lane = {r['lane']: r for r in summary['rows']}
        self.assertEqual(by_lane['TRA-1']['verdict'], 'PASS')
        self.assertEqual(by_lane['TRA-2']['verdict'], 'INCONCLUSIVE')
        self.assertEqual(by_lane['TRA-2']['reason'], 'log_regex_not_found(OPT2_ON)')
        self.assertEqual(by_lane['TRA-3']['verdict'], 'FAIL')
        self.assertEqual(by_lane['TRA-4']['verdict'], 'SKIP')  # Conflicts with kept TRA-1 code.py.
        self.assertEqual(by_lane['TRA-5']['verdict'], 'SKIP')
        self.assertEqual(summary['kept'], ['TRA-1'])
        self.assertTrue(summary['final_check_recommended'])
        # No shared state.json is created; each candidate owns runs/<lane>/result.json.
        self.assertFalse((verify_dir / 'state.json').exists())
        self.assertTrue((verify_dir / 'runs/TRA-1/result.json').is_file())
        self.assertEqual(
            kept_lanes_from_git(verify_dir, ['adapter-das', 'vllm-hcu']),
            ['TRA-1'],
        )

        # Simulate crash between git commit and writing TRA-1/result.json: resume recovers cleanly.
        (verify_dir / 'runs/TRA-1/result.json').unlink()
        resumed = run_queue(verify_dir, plan, resume=True, apply=True, exec_trial=fake_exec, env_checker=ok_env)
        r_by_lane = {r['lane']: r for r in resumed['rows']}
        self.assertEqual(r_by_lane['TRA-1']['verdict'], 'PASS')
        self.assertEqual(r_by_lane['TRA-1']['reason'], 'recovered_from_git_commit')

        # Status CLI is read-only unless --write is passed.
        st = self._run_cli('verify', 'status', '--dir', str(verify_dir))
        self.assertEqual(st['kept'], ['TRA-1'])
        self.assertEqual(st['branch'], 'rsi/verify-p-b1')

        # Asset mutation blocks future runs to prevent mixed-baseline numbers.
        (verify_dir / 'workspace/ifb/assets/prof_p/map.json').write_text('{"k":2}\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            run_queue(verify_dir, plan, resume=True, apply=True, exec_trial=fake_exec, env_checker=ok_env)

    def test_decode_plan_uses_same_skeleton_with_explicit_scenarios(self):
        plan_path = Path(self.tmp.name) / 'decode.yaml'
        plan_path.write_text(yaml.safe_dump({
            'target': {'stage': 'decode', 'node': 'nmz107', 'container': 'c1'},
            'scenarios': [{'name': 'd_96x1024', 'input_len': 1024, 'cached_tokens': 0,
                           'num_prompts': 96, 'max_concurrency': 64}],
            'gate': {'metric': 'median_tpot_ms', 'higher_is_better': False,
                     'min_gain_pct': 1.0, 'max_regress_pct': -1.0, 'max_spread_pct': 3.0},
            'candidates': [{'lane': 'TRA-206'}],
        }), encoding='utf-8')
        plan = load_plan(plan_path)
        self.assertEqual(plan['stage'], 'decode')
        self.assertFalse(plan['gate']['higher_is_better'])
        self.assertEqual(plan['scenarios'][0]['name'], 'd_96x1024')

    def test_decode_dual_greedy_keeps_gain_and_reverts_regression(self):
        path = self.root / 'plan.yaml'
        path.write_text(yaml.safe_dump({
            'target': {'stage': 'decode', 'node': 'local', 'container': 'test'},
            'candidates': [{'lane': 'TRA-1'}, {'lane': 'TRA-2'}],
        }))
        plan = load_plan(path)
        self.assertEqual(plan['gate']['strategy'], 'isolated')
        self.assertFalse(plan['profile_after_perf'])
        self.assertEqual([(s['input_len'], s['max_concurrency'], s['num_prompts'], s['output_len'])
                          for s in plan['scenarios']], [(4096, 16, 48, 1024), (131072, 64, 96, 1024)])
        plan = load_plan(path, strategy='greedy')
        init_workspace(self.root, 'decode', 'batch', apply=True)
        directory = self.root / 'verify/batch'
        for i in (1, 2):
            _make_lane(self.root, 'decode', f'TRA-{i}', None, untracked=f'opt{i}.py')

        def trial(workspace, plan, label, env, cfg):
            repo = workspace / 'vllm-hcu'
            tpot = 9 if (repo / 'opt1.py').exists() else 10
            if (repo / 'opt2.py').exists():
                self.assertEqual(tpot, 9)
                tpot = 9.5
            return dict(ok=True, scenarios={sc['name']: dict(passed=True, mean_tpot_ms=tpot, spread_pct=0)
                                            for sc in plan['scenarios']})

        summary = run_queue(directory, plan, apply=True, exec_trial=trial,
                            env_checker=lambda *args, **kwargs: {'ok': True})
        self.assertEqual([row['verdict'] for row in summary['rows']], ['PASS', 'FAIL'])
        self.assertEqual(summary['kept'], ['TRA-1'])
        self.assertTrue((directory / 'vllm-hcu/opt1.py').exists())
        self.assertFalse((directory / 'vllm-hcu/opt2.py').exists())

    def test_plan_selects_all_application_modes_from_yaml(self):
        for mode in ('test', 'prof', 'test_prof', 'acc'):
            path = Path(self.tmp.name) / f'{mode}.yaml'
            path.write_text(yaml.safe_dump({
                'stage': 'decode', 'mode': mode,
                'target': {'node': 'local', 'container': 'c1'},
                'candidates': [{'lane': 'TRA-1'}],
            }), encoding='utf-8')
            plan = load_plan(path)
            self.assertEqual(plan['mode'], mode)
