import unittest
from rsi_cli.verification.routing import route


def ticket():
    return dict(id='TRA-2', type='Performance', stage='prefill', module='Indexer',
                problem_key='wide-topk', baseline='base1', candidate='v1', gate_version='test1',
                history=dict(complete=True, ref='search/1', items=[]), evidence={})


def record(t, result='pass'):
    d = route(t)
    t['evidence'][d['gate']] = dict(scope=d['scope'], previous=d['previous'],
                                    result=result, ref='run/' + d['gate'])


class TestRules(unittest.TestCase):
    def test_incomplete_search(self):
        t = ticket()
        t['history']['complete'] = False
        self.assertEqual(route(t)['action'], 'recall')

    def test_parent_and_reuse(self):
        t = ticket()
        t['parent'] = 'TRA-1'
        self.assertEqual(route(t)['action'], 'recall')
        t['history']['items'] = [{'id':'TRA-1'}, {'id':'TRA-2'},
                                 {'id':'B', 'problem_key':'wide-topk'},
                                 {'id':'C', 'module':'Indexer', 'stage':'prefill'}]
        d = route(t)
        self.assertEqual(d['action'], 'review_reuse')
        self.assertEqual(d['hits'], ['B', 'C', 'TRA-1'])
        t['reuse'] = dict(decision='extend', ref='note/1', key=d['key'])
        self.assertEqual(route(t)['gate'], 'correctness')
        t['history']['ref'] = 'search/2'
        self.assertEqual(route(t)['action'], 'review_reuse')

    def test_pass_order(self):
        for stage, side in [('prefill','p'), ('decode','d')]:
            t = ticket()
            t['stage'] = stage
            for action in ['check_correctness','test_prof_'+side,'bench_'+side,'acc_'+side]:
                self.assertEqual(route(t)['action'], action)
                record(t)
            self.assertEqual(route(t)['action'], 'record_lesson')
            t['lesson'] = dict(key=route(t)['key'], ref='asset/1')
            self.assertEqual(route(t)['action'], 'ready_for_review')

    def test_fail_stops_and_records(self):
        for passed in range(4):
            t = ticket()
            for _ in range(passed):
                record(t)
            record(t, 'fail')
            self.assertEqual(route(t)['action'], 'record_lesson')
            t['lesson'] = dict(key=route(t)['key'], ref='failure/1')
            self.assertEqual(route(t)['action'], 'return_to_development')

    def test_stale_or_uncertain(self):
        for k in ['candidate', 'baseline', 'gate_version']:
            t = ticket()
            record(t)
            t[k] = 'changed'
            self.assertEqual(route(t)['action'], 'check_evidence')
        t = ticket()
        record(t)
        record(t, 'unknown')
        self.assertEqual(route(t)['action'], 'check_evidence')
        t['evidence']['dev_gain'].update(result='pass', previous='other')
        self.assertEqual(route(t)['action'], 'check_evidence')

    def test_unclassified(self):
        self.assertEqual(route({'type':'Bug'})['action'], 'manual_review')
        self.assertEqual(route({'type':'Performance'})['action'], 'clarify')
