import io
import subprocess
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rsi_cli import cli
from rsi_cli.workspace.install_ifb import install_ifb


class SystemTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for stage in ('prefill', 'decode'):
            (self.root / 'feat' / stage / 'lanes').mkdir(parents=True)

    def run_cli(self, *args, failure=False):
        output, err = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(err):
            code = cli.main([*args, '--json'])
        self.assertEqual(code, 2 if failure else 0, err.getvalue())
        return json.loads(err.getvalue() if failure else output.getvalue())

    def test_removed_commands_and_incomplete_create(self):
        for args in (['check'], ['recall', 'Indexer'], ['issue', 'history', 'TRA-1'],
                     ['issue', 'assign', 'TRA-1', '--to', 'agent'],
                     ['issue', 'ask', 'TRA-1', '--actor', 'a', '--body', 'q'],
                     ['issue', 'answer', 'TRA-1', '--actor', 'a', '--body', 'a', '--question', 'e1'],
                     ['issue', 'create', '--type', 'Bug']):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parser().parse_args(args)

    def test_policy_is_read_only(self):
        with patch('sys.stdin', io.StringIO('{}')), patch('subprocess.run') as call:
            self.assertEqual(self.run_cli('verify', 'gate')['action'], 'manual_review')
            call.assert_not_called()

    def test_create_reject_escape(self):
        self.run_cli('workspace', 'create', 'decode', '../escape', '--root', str(self.root), failure=True)

    def test_base_default_cannot_submit(self):
        runner = self.root/'rsi/tools/test_run_docker/test.sh'
        runner.parent.mkdir(parents=True)
        runner.write_text("printf '{\"action\":\"%s\"}' \"$3\"")
        for stage in ('p','d','pd'):
            args = ['verify','base',stage,'--root',str(self.root)]
            self.assertEqual(self.run_cli(*args)['action'],'--dry-run')
            self.assertEqual(self.run_cli(*args,'--check')['action'],'--check')


class CreateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ('base/adapter-das', 'base/vllm-hcu', 'rsi/tools/rsibox', 'base/kernels/lightop'):
            repo = self.root / name
            repo.mkdir(parents=True)
            def run(*args):
                subprocess.run(['git', '-C', repo, *args], check=True, capture_output=True)
            run('init', '-q', '-b', 'rsi/base')
            (repo / 'f').write_text('x')
            run('add', 'f')
            run('-c', 'user.email=t@t', '-c', 'user.name=test', 'commit', '-qm', 'init')
        install_ifb(self.root, 'base', self.root / 'base/workspace/ifb', apply=True)

    def run_cli(self, *args, failure=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, '--json'])
        self.assertEqual(code, 2 if failure else 0, err.getvalue())
        return json.loads(err.getvalue() if failure else out.getvalue())

    def test_create_installs_lane_ifb(self):
        for stage in ('prefill', 'decode'):
            side = stage[0]
            opts = ['workspace', 'create', stage, 'TRA-1', '--root', str(self.root)]
            dest = Path(self.run_cli(*opts)['lane_dir']) / 'workspace/ifb'
            self.assertFalse(dest.exists())
            result = self.run_cli(*opts, '--apply')
            self.assertEqual(result['ifb']['source'], str(self.root / 'base/workspace/ifb'))
            self.assertTrue((dest / 'runtime.sh').is_file())
            self.assertTrue((dest / side / f'bench_{side}.sh').is_file())
            self.assertFalse(any(f.is_symlink() for f in dest.rglob('*')))
            self.assertNotIn('ROCBLAS_TENSILE_LIBPATH', (dest / side / f'serve_{side}.sh').read_text())
            self.run_cli(*opts, '--apply', failure=True)
            self.assertTrue(self.run_cli('workspace', 'list', '--root', str(self.root))[stage][0]['ifb'])

    def test_create_shared_rsibox(self):
        shared = self.root / 'rsi/tools/rsibox'
        args = ['workspace', 'create', 'prefill', 'TRA-9', '--root', str(self.root)]
        plan = self.run_cli(*args)
        self.assertEqual(sorted(plan['worktrees']), ['adapter-das', 'vllm-hcu'])
        self.assertEqual(plan['rsibox']['mode'], 'shared')
        self.assertEqual(plan['rsibox']['path'], str(shared))
        decode = self.run_cli('workspace', 'create', 'decode', 'TRA-9', '--root', str(self.root))
        self.assertEqual(decode['rsibox'], plan['rsibox'])
        self.run_cli(*args, '--apply')
        lane = self.root / 'feat/prefill/lanes/TRA-9'
        self.assertEqual((lane / 'workspace/rsibox.path').read_text().strip(),
                         str(shared))
        self.assertTrue((lane / 'adapter-das/.git').exists())
        self.assertFalse((lane / 'rsibox').exists())
        self.assertTrue((lane / 'workspace/lane.json').is_file())
        self.run_cli(*args, '--apply', failure=True)

    def test_create_kernels_optional(self):
        args = ['workspace', 'create', 'decode', 'TRA-9', '--root', str(self.root),
                '--kernel', 'lightop']
        plan = self.run_cli(*args)
        self.assertIn('kernels/lightop', plan['worktrees'])
        self.run_cli(*args, '--apply')
        lane = Path(plan['lane_dir'])
        self.assertTrue((lane / 'kernels/lightop/.git').exists())
        self.assertTrue((lane / 'workspace/ifb/d/bench_d.sh').is_file())
        with self.assertRaises(SystemExit):
            self.run_cli(*args, '--kernel', 'bogus')
