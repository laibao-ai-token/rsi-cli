import copy
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

from rsi_cli import cli
from rsi_cli.issue import templates, recall, feishu as db, store, sync


def example(kind):
    options = dict(stage='Prefill', category='算子优化') if kind == 'Performance' else {}
    draft = templates.render(kind, **options).replace('<阶段或模块>', 'Prefill').replace('<要完成的事>', '示例测试')
    draft = re.sub(r'<!--.*?-->', '', draft, flags=re.S)
    return re.sub('<[^<>\n]+>', '样例', draft)


class TestCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.file = self.tmp / 'case.md'
        self.file.write_text(example('Performance'))
        self.rows = [dict(record_id='r1', 工单编号='TRA-1', 标题='旧工单', 状态=['Todo'],
                          已归档=False, 负责人=None, 父工单=None, 正文='旧格式'),
                     dict(record_id='r2', 工单编号='TRA-2', 标题='子工单', 正文='旧格式', 状态=['Todo'], 已归档=False, 负责人=None, 父工单='TRA-1')]
        self.events = []
        self.rev = 1
        env = patch.dict(os.environ, {'RSI_ISSUE_DB': str(self.tmp / 'issues.db')})
        env.start()
        self.addCleanup(env.stop)
        for obj, key, value in [(recall, 'feishu', self.read), (db, 'call', self.call),
                                (recall, 'lanes', lambda a: []), (Path, 'home', lambda: self.tmp),
                                (recall, 'run', self.fail)]:
            p = patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)
        sync.once('pull')

    def read(self, table, fields=None, raw=False):
        return copy.deepcopy(self.rows if table == db.ISSUES else self.events), self.rev

    def call(self, table, cmd, *args):
        if cmd == '+field-list':
            fields = {k: dict(name=k, type='text') for k in db.FIELDS[table]}
            if table == db.EVENTS:
                fields['关联工单'].update(type='link', link_table=db.ISSUES)
                fields['动态类型'].update(type='select', options=[dict(name='评论')])
            else:
                fields['状态'].update(type='select', options=[dict(name=s) for s in db.STATES])
            return dict(fields=list(fields.values()))
        raise AssertionError('unexpected feishu write: ' + cmd)

    def pull(self):
        sync.once('pull')

    def issue(self, number):
        for row in store.issue_rows():
            if row['工单编号'] == number:
                return row
        return None

    def invoke(self, *args, error=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, '--json'])
        self.assertEqual(code, 2 if error else 0, err.getvalue())
        return json.loads((err if error else out).getvalue())

    def test_templates(self):
        self.assertEqual(len(self.invoke('issue', 'template', '--list')), 8)
        for kind in templates.TYPES:
            self.assertEqual(self.invoke('issue', 'template', kind), templates.render(kind))
            self.file.write_text(example(kind))
            self.invoke('issue', 'validate', '--file', str(self.file), '--type', kind)
            self.file.write_text(example(kind).replace(templates.TYPES[kind]['required'][0] + '：', 'X：'))
            self.invoke('issue', 'validate', '--file', str(self.file), error=True)
        self.assertEqual(store.stats()['dirty_issues'], 0)
        self.assertEqual(store.stats()['dirty_events'], 0)

    def test_read(self):
        rev = store.stats()['rev']
        self.invoke('issue', 'check')
        self.assertEqual(self.invoke('issue', 'show', 'TRA-1')['标题'], '旧工单')
        self.assertEqual(self.invoke('issue', 'show', 'TRA-1', '--history')['history'], [])
        self.assertEqual(self.invoke('issue', 'status', 'TRA-1'), ['Todo'])
        self.assertEqual(len(self.invoke('issue', 'list', '--query', '旧')), 1)
        self.assertEqual(self.invoke('issue', 'recall', '子工单')['issues'][0]['id'], 'TRA-2')
        self.invoke('issue', 'validate', 'TRA-1', error=True)
        self.assertEqual(store.stats()['rev'], rev)

    def test_performance_options(self):
        self.assertEqual(templates.CATEGORIES, ['算子优化', '通信优化', '调度优化', '内存优化', '特性优化'])
        for stage in ('Prefill', 'Decode', 'P/D', 'Common'):
            for category in templates.CATEGORIES:
                draft = self.invoke('issue', 'template', 'Performance', '--stage', stage.lower(),
                                    '--category', category)
                self.assertTrue(draft.startswith(f'# [Performance][{stage}][{category}] '))
                title = draft.splitlines()[0].replace('<要完成的事>', '示例测试')
                templates.validate(title + '\n' + example('Performance').partition('\n')[2])
        self.invoke('issue', 'template', 'Bug', '--category', '算子优化', error=True)
        for kind in set(templates.TYPES) - {'Performance'}:
            self.assertTrue(templates.render(kind).startswith(f'# [{kind}][<阶段或模块>] '))

    def test_invalid_performance_prefix(self):
        for prefix in ('[Prefill]', '[Prefill][Fusion]', '[Indexer][算子优化]',
                       '[Prefill][算子优化][TopK]', '[Prefill][]'):
            text = example('Performance').replace('[Prefill][算子优化]', prefix)
            with self.assertRaises(ValueError):
                templates.validate(text)

    def test_legacy_ticket_read_only(self):
        parts = example('Performance').split('## ')
        headings = ('主目标', '回归与门控', '性能', '正确性与精度', '交付')
        parts[5] = parts[5].partition('\n')[0] + '\n' + ''.join(
            f'- [ ] **{h}**：待评审的指标\n' for h in headings)
        text = '## '.join(parts).replace('[算子优化]', '')
        title, _, body = text.partition('\n')
        self.rows[0].update(标题=title.removeprefix('# '), 正文=body)
        self.pull()
        self.assertIn('历史双层', self.invoke('issue', 'validate', 'TRA-1')['提示'])
        self.file.write_text(text)
        self.invoke('issue', 'validate', '--file', str(self.file), error=True)
        self.invoke('issue', 'create', '--id', 'TRA-3', '--file', str(self.file), error=True)
        self.assertEqual(store.stats()['dirty_issues'], 0)

    def test_category_does_not_change_identity(self):
        title = '[Performance][Prefill][算子优化] 示例测试'
        self.rows[0]['标题'] = title.replace('[算子优化]', '')
        self.pull()
        result = self.invoke('issue', 'recall', title)
        self.assertEqual(result['terms'], ['示例测试'])
        self.assertIn('same_title', result['issues'][0]['reasons'])
        self.invoke('issue', 'recall', title, '--stage', 'decode', error=True)
        result = self.invoke('issue', 'create', '--file', str(self.file), '--id', 'TRA-3', error=True)
        self.assertIn('已存在', result['error'])

    def test_create(self):
        args = ['issue', 'create', '--file', str(self.file), '--id', 'TRA-3']
        draft = self.invoke(*args)
        self.assertEqual(store.stats()['dirty_issues'], 0)
        self.assertNotIn('创建人', draft['plan']['fields'])
        self.assertEqual(draft['plan']['fields']['状态'], ['Todo'])
        self.invoke(*args, '--apply', draft['preview_key'])
        self.assertEqual(store.stats()['dirty_issues'], 1)
        created = self.issue('TRA-3')
        self.assertTrue(created['record_id'].startswith(store.LOCAL_PREFIX))
        self.invoke(*args[:-1], 'TRA-1', error=True)
        self.invoke(*args, '--parent', 'TRA-1', error=True)
        self.file.write_text(example('Performance').replace('示例测试', '另一测试'))
        more = ['issue', 'create', '--file', str(self.file), '--id', 'TRA-4',
                '--parent', 'TRA-1', '--reason', '新增场景']
        preview = self.invoke(*more)
        self.assertIn('历史复用判断：新增场景', preview['plan']['fields']['正文'])

    def test_preview_stale(self):
        args = ['issue', 'update', 'TRA-1', '--owner', 'agent']
        plan = self.invoke(*args, '--dry-run')
        other = self.invoke('issue', 'update', 'TRA-1', '--priority', 'High')
        self.invoke('issue', 'update', 'TRA-1', '--priority', 'High', '--apply', other['preview_key'])
        self.invoke(*args, '--apply', plan['preview_key'], error=True)
        self.assertIsNone(self.issue('TRA-1')['负责人'])

    def test_update(self):
        args = ['issue', 'update', 'TRA-1', '--file', str(self.file)]
        plan = self.invoke(*args, '--owner', 'agent')
        self.assertEqual(plan['plan']['fields']['负责人'], 'agent')
        self.invoke(*args, '--owner', 'agent', '--apply', plan['preview_key'])
        self.assertEqual(self.issue('TRA-1')['负责人'], 'agent')
        self.invoke('issue', 'status', 'TRA-1', '--set', 'In Progress')
        self.invoke('issue', 'status', 'TRA-1', '--set', 'Done', error=True)
        self.rows[1]['已归档'] = True
        self.pull()
        self.invoke('issue', 'update', 'TRA-2', '--owner', 'agent', error=True)

    def test_events(self):
        args = ['issue', 'comment', 'TRA-1', '--actor', 'demo']
        comment = self.invoke(*args, '--body', 'test')
        self.assertEqual(comment['plan']['fields']['动态摘要'], '[comment] test')
        ask = [*args, '--ask', 'test']
        plan = self.invoke(*ask)
        self.invoke(*ask, '--apply', plan['preview_key'])
        events = store.event_rows()
        self.assertEqual(len(events), 1)
        question = events[0]
        self.assertTrue(question['record_id'].startswith(store.LOCAL_PREFIX))
        self.assertEqual(question['动态摘要'], '[ask] test')
        self.assertTrue(self.invoke(*ask)['duplicate'])
        self.invoke(*args, '--body', 'answer', '--reply', 'missing', error=True)
        reply = [*args, '--body', 'answer', '--reply', question['record_id']]
        answer = self.invoke(*reply)['plan']['fields']
        self.assertEqual(answer['动态摘要'], '[answer] answer')
        self.assertEqual(answer['上级评论 ID'], question['record_id'])
        self.invoke(*reply, '--apply', self.invoke(*reply)['preview_key'])
        self.invoke(*reply, error=True)
        history = self.invoke('issue', 'show', 'TRA-1', '--history')['history']
        self.assertEqual([e['动态摘要'] for e in history], ['[ask] test', '[answer] answer'])
        self.assertEqual(len(store.event_rows()), 2)

    def test_links(self):
        args = ['issue', 'link', 'TRA-1', 'TRA-2', '--relation']
        self.invoke(*args, 'parent', error=True)
        self.invoke(*args, 'related', '--actor', 'demo')
        self.invoke('issue', 'link', 'TRA-2', 'TRA-1', '--relation', 'parent', '--remove')
        self.assertEqual(store.stats()['dirty_events'], 0)

    def test_report(self):
        args = ['issue', 'report', 'TRA-1', '--actor', 'agent', '--file', str(self.file)]
        self.file.write_text('{"result":"pass","summary":"ok"}')
        self.invoke(*args, error=True)
        self.file.write_text('{"result":"progress","summary":"ok"}')
        self.invoke(*args)
        self.assertEqual(store.stats()['dirty_events'], 0)
