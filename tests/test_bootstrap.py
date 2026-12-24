import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from rsi_cli.workspace.bootstrap import REPOS, SHARED


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'new'
        self.config = Path(temp.name) / 'baseline.yaml'
        source = Path(temp.name) / 'seed'
        source.mkdir()
        subprocess.run(['git', 'init', '-q', str(source)], check=True)
        subprocess.run(['git', '-C', source, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'fixture', '--allow-empty'], check=True)
        commit = subprocess.check_output(['git', '-C', source, 'rev-parse', 'HEAD'], text=True).strip()
        specs = {name: dict(url=str(source), branch='HEAD' if name == SHARED else 'rsi/base', commit=commit)
                 for name in REPOS}
        self.config.write_text(yaml.safe_dump(specs))

    def invoke(self, *args, expected=0):
        cli = Path(__file__).resolve().parents[1] / 'bin/rsi'
        result = subprocess.run([cli, 'workspace', *args, '--root', self.root, '--config', self.config,
                                 '--json'], capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def test_init_repair_and_conflict(self):
        self.assertTrue(self.invoke('init')['dry_run'])
        self.assertFalse(self.root.exists())
        self.assertEqual(len(self.invoke('init', '--apply')['repositories']), 7)
        self.assertTrue(self.invoke('check')['ok'])
        self.assertEqual(self.invoke('init', '--apply')['created'], [])
        missing = 'base/workspace/ifb/runtime.sh'
        (self.root / missing).unlink()
        self.assertIn(missing, self.invoke('check', expected=1)['missing'])
        self.assertEqual(self.invoke('init', '--apply')['created'], [missing])
        marker = self.root / 'base/adapter-das/local-change'
        marker.write_text('keep')
        self.assertFalse(self.invoke('init', '--apply', expected=1)['ok'])
        self.assertEqual(marker.read_text(), 'keep')
        self.assertFalse(self.invoke('check', expected=1)['ok'])

    def test_reject_symlink_before_writing(self):
        self.root.mkdir()
        (self.root / 'base').symlink_to(self.root.parent, target_is_directory=True)
        self.assertFalse(self.invoke('init', '--apply', expected=1)['ok'])
        self.assertFalse((self.root / 'feat').exists())
        self.assertFalse((self.root.parent / 'adapter-das').exists())
