import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rsi_cli.issue import feishu as db, recall, store, sync


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'RSI_ISSUE_DB': str(Path(temp.name) / 'issues.db')})
        env.start()
        self.addCleanup(env.stop)
        self.rows = [
            dict(record_id='r1', 工单编号='TRA-1', 标题='旧工单', 状态=['Backlog'],
                 已归档=False, 负责人=None, 父工单=None, 优先级=None, 项目='P', 代码产物=None, 正文='正文'),
            dict(record_id='r2', 工单编号='TRA-2', 标题='子工单', 状态=['Todo'],
                 已归档=False, 负责人=None, 父工单='TRA-1', 优先级=None, 项目='P', 代码产物=None, 正文='正文'),
        ]
        self.events = []
        self.calls = []
        self.next_id = 0
        self.fail_after_update = False
        for obj, key, value in [(recall, 'feishu', self.read), (db, 'call', self.call)]:
            p = patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)

    def read(self, table, fields=None, raw=False):
        return copy.deepcopy(self.rows if table == db.ISSUES else self.events), 1

    def call(self, table, cmd, *args):
        if cmd == '+field-list':
            fields = {k: dict(name=k, type='text') for k in db.FIELDS[table]}
            if table == db.EVENTS:
                fields['关联工单'].update(type='link', link_table=db.ISSUES)
                fields['动态类型'].update(type='select', options=[dict(name='评论')])
            else:
                fields['状态'].update(type='select', options=[dict(name=s) for s in db.STATES])
            return dict(fields=list(fields.values()))
        payload = json.loads(args[args.index('--json') + 1])
        self.calls.append((table, cmd, payload))
        if cmd == '+record-batch-update':
            for record_id, fields in payload['update_records'].items():
                row = next(row for row in self.rows if row['record_id'] == record_id)
                row.update(fields)
            if self.fail_after_update:
                self.fail_after_update = False
                raise RuntimeError('write timeout')
            return {}
        if cmd == '+record-batch-create':
            ids = []
            target = self.rows if table == db.ISSUES else self.events
            for entry in payload['create_records']:
                self.next_id += 1
                record_id = f'new-{self.next_id}'
                target.append(dict(entry, record_id=record_id))
                ids.append(record_id)
            return {'record_id_list': ids}
        raise AssertionError('unexpected command: ' + cmd)

    def local_update(self, number, fields):
        snap = store.snapshot()
        row = next(r for r in snap['issues'][0] if r['工单编号'] == number)
        rev = snap['issues'][1]
        plan = store.write_issue(fields, [rev, store.digest(row)], False, number=number)
        store.write_issue(fields, [rev, store.digest(row)], plan['preview_key'], number=number)

    def local_create(self, fields):
        snap = store.snapshot()
        rev = snap['issues'][1]
        number = fields['工单编号']
        plan = store.write_issue(fields, [rev], False, number=number, create=True)
        store.write_issue(fields, [rev], plan['preview_key'], number=number, create=True)

    def local_event(self, number, fields):
        snap = store.snapshot()
        rev = snap['events'][1]
        plan = store.write_event(fields, [rev], False, issue_number=number)
        store.write_event(fields, [rev], plan['preview_key'], issue_number=number)

    def event_fields(self, number, uid, body):
        return {
            '工单编号': number,
            '关联工单': [{'id': self.issue_record(number)}],
            '动态类型': ['评论'],
            '动态摘要': '[comment] ' + body,
            '正文': body,
            '记录人': 'demo',
            '来源事件 ID': uid,
        }

    def issue_record(self, number):
        return next(r['record_id'] for r in store.issue_rows() if r['工单编号'] == number)

    def test_pull_and_backlog_display(self):
        self.events.append(dict(record_id='e1', 关联工单=[{'id': 'r1'}], 动态摘要='[comment] hi', 正文='hi',
                                发生时间='2026-12-01 10:00'))
        report = sync.once('pull')
        self.assertTrue(report['ok'])
        self.assertEqual(store.stats()['issues'], 2)
        self.assertEqual(store.stats()['events'], 1)
        self.assertEqual(store.issue_rows()[0]['状态'], ['Todo'])
        self.assertEqual(store.read_issues(store.connect())[0]['data']['状态'], ['Backlog'])
        self.assertEqual(store.read_events(store.connect())[0]['issue_number'], 'TRA-1')
        self.assertEqual(store.stats()['dirty_issues'], 0)

    def test_local_change_pushes_diff_only(self):
        sync.once('pull')
        self.local_update('TRA-1', {'负责人': 'agent'})
        report = sync.once('both')
        self.assertTrue(report['ok'])
        updates = [payload for table, cmd, payload in self.calls if cmd == '+record-batch-update']
        self.assertEqual(updates, [{'update_records': {'r1': {'负责人': 'agent'}}}])
        self.assertEqual(store.stats()['dirty_issues'], 0)
        self.assertEqual(next(r for r in self.rows if r['record_id'] == 'r1')['负责人'], 'agent')

    def test_remote_change_conflict_skips_push(self):
        sync.once('pull')
        self.local_update('TRA-1', {'状态': ['In Progress']})
        self.rows[0]['标题'] = '远端改名'
        report = sync.once('both')
        self.assertTrue(report['ok'])
        self.assertIn('TRA-1', [c['number'] for c in report['conflicts'] if c['kind'] == 'issue'])
        self.assertFalse(any(cmd == '+record-batch-update' for _, cmd, _ in self.calls))
        self.assertEqual(store.stats()['dirty_issues'], 1)
        local = next(r for r in store.issue_rows() if r['工单编号'] == 'TRA-1')
        self.assertEqual(local['标题'], '旧工单')
        self.assertEqual(local['状态'], ['In Progress'])

    def test_create_issue_and_event_push_binds_ids(self):
        sync.once('pull')
        self.local_create({'工单编号': 'TRA-3', '标题': '新工单', '状态': ['Todo'],
                           '项目': 'P', '正文': '正文'})
        local_record = self.issue_record('TRA-3')
        self.local_event('TRA-3', self.event_fields('TRA-3', 'rsi:evt1', 'hello'))
        report = sync.once('both')
        self.assertTrue(report['ok'])
        issue = next(r for r in store.issue_rows() if r['工单编号'] == 'TRA-3')
        self.assertFalse(issue['record_id'].startswith(store.LOCAL_PREFIX))
        event = store.event_rows()[0]
        self.assertFalse(event['record_id'].startswith(store.LOCAL_PREFIX))
        self.assertEqual(event['关联工单'], [{'id': issue['record_id']}])
        creates = [(table, payload) for table, cmd, payload in self.calls if cmd == '+record-batch-create']
        event_payload = [payload for table, payload in creates if table == db.EVENTS][0]
        self.assertEqual(event_payload['create_records'][0]['关联工单'], [{'id': issue['record_id']}])
        self.assertNotEqual(local_record, issue['record_id'])
        self.assertEqual(store.stats()['dirty_issues'], 0)
        self.assertEqual(store.stats()['dirty_events'], 0)

    def test_reply_pushed_after_ask_with_real_parent_id(self):
        sync.once('pull')
        ask = self.event_fields('TRA-1', 'rsi:ask', 'question')
        self.local_event('TRA-1', ask)
        local_question = next(e['record_id'] for e in store.event_rows() if e['来源事件 ID'] == 'rsi:ask')
        reply = self.event_fields('TRA-1', 'rsi:answer', 'answer')
        reply.update({'动态摘要': '[answer] answer', '上级评论 ID': local_question})
        self.local_event('TRA-1', reply)
        report = sync.once('both')
        self.assertTrue(report['ok'])
        events = store.event_rows()
        question = next(e for e in events if e['来源事件 ID'] == 'rsi:ask')
        answer = next(e for e in events if e['来源事件 ID'] == 'rsi:answer')
        self.assertFalse(question['record_id'].startswith(store.LOCAL_PREFIX))
        self.assertEqual(answer['上级评论 ID'], question['record_id'])
        create_calls = [payload for table, cmd, payload in self.calls
                        if cmd == '+record-batch-create' and table == db.EVENTS]
        self.assertEqual(len(create_calls), 2)
        self.assertEqual(create_calls[1]['create_records'][0]['上级评论 ID'], question['record_id'])
        self.assertEqual(store.stats()['dirty_events'], 0)

    def test_push_failure_reconciles_remote_write(self):
        sync.once('pull')
        self.local_update('TRA-1', {'负责人': 'agent'})
        self.fail_after_update = True
        report = sync.once('both')
        self.assertFalse(report['ok'])
        self.assertIn('write timeout', report['error'])
        self.assertEqual(store.stats()['dirty_issues'], 0)
        local = next(r for r in store.issue_rows() if r['工单编号'] == 'TRA-1')
        self.assertEqual(local['负责人'], 'agent')
