import io
import subprocess
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rsi_cli import cli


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

    def test_aliases(self):
        for args in (['check'], ['recall','Indexer']):
            self.assertEqual(cli.parser().parse_args(args).action,
                             cli.parser().parse_args(['issue', *args]).action)

    def test_policy_is_read_only(self):
        with patch('sys.stdin', io.StringIO('{}')), patch('subprocess.run') as call:
            self.assertEqual(self.run_cli('verify', 'gate')['action'], 'manual_review')
            call.assert_not_called()

    def test_ifb_preview_copy_and_conflict(self):
        for stage in ('prefill','decode'):
            side = stage[0]
            src = self.root / 'feat' / stage / 'workspace/ifb'
            (src / side).mkdir(parents=True)
            for f in ('runtime.sh', f'{side}/bench_{side}.sh', f'{side}/serve_{side}.sh', f'{side}/test.py'):
                (src / f).write_text('test')
            if side == 'p':
                assets = src / 'assets/prof_p'
                lib = assets / 'dpsk-v41-dp8ep8-lib'
                lib.mkdir(parents=True)
                (lib / 'x').write_text('fake')
                (assets / 'test.json').write_text('{}')
            opts = ['workspace','init-ifb',stage,'TRA-1','--root',str(self.root)]
            dest = Path(self.run_cli(*opts)['target'])
            self.assertFalse(dest.exists())
            self.run_cli(*opts,'--apply')
            self.assertTrue((dest / 'runtime.sh').is_file())
            links = [f for f in dest.rglob('*') if f.is_symlink()]
            self.assertEqual(links, [])
            self.assertNotIn('ROCBLAS_TENSILE_LIBPATH', (dest / side / f'serve_{side}.sh').read_text())
            self.run_cli(*opts,'--apply',failure=True)
            self.assertTrue(self.run_cli('workspace','list','--root',str(self.root))[stage][0]['ifb'])

    def test_ifb_reject_escape(self):
        self.run_cli('workspace','init-ifb','decode','../escape','--root',str(self.root),failure=True)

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
        self.run_cli('workspace', 'init-ifb', 'base', '--root', str(self.root), '--apply')

    def run_cli(self, *args, failure=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, '--json'])
        self.assertEqual(code, 2 if failure else 0, err.getvalue())
        return json.loads(err.getvalue() if failure else out.getvalue())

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
