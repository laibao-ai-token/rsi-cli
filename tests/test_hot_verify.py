import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from rsi_cli.verification.harness import _decode_results, run_queue
from rsi_cli.verification.hot import HotSession, instrument, witnessed, worker_ids
from rsi_cli.verification.unit import init_workspace
from rsi_cli.verification.verdict import load_plan
from test_verify_cli import _make_lane, _make_root, _sc


class TestHot(unittest.TestCase):
    def test_gates_and_dp_receipts(self):
        source = '''def read(active, cached):
    if not active:
        return 0
    if cached is None:
        return 1
    return 2
'''
        rule = dict(module='hcu_vllm_das.read', guard='if not active:', hit='if cached is None:', invert=True)
        off, on = instrument(source, rule)
        scope = {}
        exec(off, scope)
        self.assertEqual(scope['read'](True, 1), 0)
        exec(on, scope)
        seen = []
        scope['_rsi_verify_hit'] = lambda: seen.append(1)
        self.assertEqual(scope['read'](True, None), 1)
        self.assertFalse(seen)
        self.assertEqual(scope['read'](True, 1), 2)
        self.assertEqual(seen, [1])
        ping = {'groups': {str(i): {'pid': i + 10} for i in range(8)}}
        self.assertEqual(len(worker_ids('decode', ping)), 8)
        ping['groups']['7']['pid'] = 10
        with self.assertRaises(ValueError):
            worker_ids('decode', ping)
        for stage in ('prefill', 'decode'):
            keys = [f'workers-dp{i}/rank0' if stage == 'decode' else f'workers/rank{i}' for i in range(8)]
            counts = {k: {'demo:_rsi_verify_hit:21': 2} for k in keys}
            receipt = {'ok': True, 'receipt': {'witness': counts}}
            self.assertTrue(witnessed(stage, 'demo', receipt))
            counts[keys[-1]] = {'demo:_rsi_verify_enabled:20': 1}
            self.assertFalse(witnessed(stage, 'demo', receipt))

    def test_shared_reader_switches(self):
        from types import ModuleType
        import sys

        source = """def read(a, b):
    result = []
    if a:
        if a > 1:
            result.append('a')
    if b:
        if b > 1:
            result.append('b')
    return result
"""
        package = ModuleType('reader_fixture')
        switches = {}
        for name in ('a', 'b'):
            rule = dict(module='reader_fixture.reader', guard=f'if {name}:', hit=f'if {name} > 1:')
            source, off, on = instrument(source, rule, '_switch_' + name)
            module = ModuleType(name)
            exec(off, vars(module))
            setattr(package, '_switch_' + name, module)
            switches[name] = (module, off, on)
        scope = {'__package__': package.__name__}
        with patch.dict(sys.modules, {package.__name__: package}):
            exec(source, scope)
        self.assertEqual(scope['read'](2, 2), [])
        for module, off, on in switches.values():
            exec(on, vars(module))
        self.assertEqual(scope['read'](2, 2), ['a', 'b'])
        module, off, _ = switches['b']
        exec(off, vars(module))
        self.assertEqual(scope['read'](2, 2), ['a'])

    def test_queue_one_start_keep_then_reject(self):
        for stage in ('prefill', 'decode'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                root = _make_root(tmp)
                init_workspace(root, stage, 'hot', apply=True)
                verify = root / 'verify/hot'
                candidates = []
                for index in (1, 2, 3):
                    lane = f'TRA-{index}'
                    _make_lane(root, stage, lane, None, untracked=f'opt{index}.py')
                    candidates.append(dict(lane=lane, hot=dict(module=f'hcu_adapter.opt{index}',
                                           guard='if active:', hit='if cached:', graph_external=True)))
                config = dict(stage=stage, backend='hot', target=dict(node='local', container='test'),
                              candidates=candidates, gate=dict(interleave_pairs=1))
                if stage == 'decode':
                    config['scenarios'] = [dict(name='test', input_len=4096, max_concurrency=16, num_prompts=48)]
                    config['gate'].update(metric='mean_tpot_ms', higher_is_better=False, min_gain_pct=1,
                                          max_regress_pct=-1, max_spread_pct=3)
                path = verify / 'plan.yaml'
                path.write_text(yaml.safe_dump(config))
                plan = load_plan(path)
                events = []

                def trial(vdir, plan, label, env, cfg):
                    gain = 1.05 if label.startswith('TRA-1') and not label.endswith('base') else 1
                    if stage == 'prefill':
                        rows = _sc(6 * gain, 12 * gain)
                    else:
                        rows = {'test': dict(passed=True, mean_tpot_ms=10 / gain, spread_pct=0)}
                    return dict(ok=True, scenarios=rows)

                def install(session, unit):
                    events.append(('on', unit.lane))
                    session.pending = (unit.lane, unit.lane)

                def rollback(session):
                    events.append(('off', session.pending[0]))
                    session.pending = None

                with patch.object(HotSession, 'start') as start, patch.object(HotSession, 'close') as close, \
                     patch.object(HotSession, 'check', return_value={'ok': True}), \
                     patch.object(HotSession, 'install', install), patch.object(HotSession, 'rollback', rollback), \
                     patch.object(HotSession, 'prove', side_effect=[True, True, True, False]):
                    summary = run_queue(verify, plan, apply=True, exec_trial=trial,
                                        env_checker=lambda *a, **kw: {'ok': True})
                    start.assert_called_once_with([])
                    close.assert_called_once()
                self.assertEqual(events, [('on', 'TRA-1'), ('off', 'TRA-1'), ('on', 'TRA-1'),
                                          ('on', 'TRA-2'), ('off', 'TRA-2'), ('on', 'TRA-3'), ('off', 'TRA-3')])
                self.assertEqual(summary['kept'], ['TRA-1'])
                self.assertEqual([r['verdict'] for r in summary['rows']], ['PASS', 'FAIL', 'INCONCLUSIVE'])
                self.assertTrue((verify / 'vllm-hcu/opt1.py').exists())
                self.assertFalse((verify / 'vllm-hcu/opt2.py').exists())
                if stage == 'decode':
                    candidates[0]['hot'].pop('graph_external')
                    path.write_text(yaml.safe_dump(config))
                    with self.assertRaisesRegex(ValueError, 'graph_external'):
                        load_plan(path)

    def test_decode_median_and_spread(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = dict(scenarios=[dict(name='small', input_len=4096, max_concurrency=16, num_prompts=48)],
                        gate={'metric': 'mean_tpot_ms'})
            (root / 'summary.json').write_text(json.dumps(dict(completed=True, performance={
                'small': dict(request_throughput=1.2, p95_itl_ms=20)})))
            for i, val in enumerate([10.1, 9.9, 10.0], 1):
                folder = root / f'performance/4k_c16/round_{i}'
                folder.mkdir(parents=True)
                (folder / 'bench_result.json').write_text(json.dumps(dict(completed=48, failed=0, mean_tpot_ms=val)))
            row = _decode_results(root, plan)['small']
            self.assertEqual(row['mean_tpot_ms'], 10)
            self.assertAlmostEqual(row['spread_pct'], 2)
            self.assertEqual(row['p95_itl_ms'], 20)
