import unittest
from rsi_cli.verification.routing import gate


def ticket():
    return dict(id='TRA-177', type='Performance', stage='prefill', module='Indexer',
                problem_key='wide-topk', baseline='base1', candidate='v1', gate_version='perf/2',
                evidence={})


def record(t, result='pass'):
    d = gate(t)
    t['evidence'][d['gate']] = dict(scope=d['scope'], previous=d['previous'],
                                    result=result, ref='run/' + d['gate'])


class TestGate(unittest.TestCase):
    def test_pass_order_without_issue_recall_or_placeholder_correctness(self):
        for stage, side in [('prefill', 'p'), ('decode', 'd')]:
            t = ticket()
            t['stage'] = stage
            for action in ['test_prof_' + side, 'bench_' + side, 'acc_' + side]:
                self.assertEqual(gate(t)['action'], action)
                record(t)
            self.assertEqual(gate(t)['action'], 'record_lesson')
            t['lesson'] = dict(key=gate(t)['key'], ref='asset/1')
            self.assertEqual(gate(t)['action'], 'ready_for_review')

    def test_inconclusive_retries_same_gate(self):
        t = ticket()
        record(t)
        record(t, 'inconclusive')
        d = gate(t)
        self.assertEqual(d['action'], 'bench_p')
        self.assertEqual(d['gate'], 'bench')

    def test_fail_stops_and_records(self):
        for passed in range(3):
            t = ticket()
            for _ in range(passed):
                record(t)
            record(t, 'fail')
            self.assertEqual(gate(t)['action'], 'record_lesson')
            t['lesson'] = dict(key=gate(t)['key'], ref='failure/1')
            self.assertEqual(gate(t)['action'], 'return_to_development')

    def test_stale_or_uncertain(self):
        for k in ['candidate', 'baseline', 'gate_version']:
            t = ticket()
            record(t)
            t[k] = 'changed'
            self.assertEqual(gate(t)['action'], 'check_evidence')
        t = ticket()
        record(t)
        record(t, 'unknown')
        self.assertEqual(gate(t)['action'], 'check_evidence')
        t['evidence']['bench'].update(result='pass', previous='other')
        self.assertEqual(gate(t)['action'], 'check_evidence')

    def test_unclassified_or_incomplete(self):
        self.assertEqual(gate({'type': 'Bug'})['action'], 'manual_review')
        self.assertEqual(gate({'type': 'Performance'})['action'], 'clarify')
