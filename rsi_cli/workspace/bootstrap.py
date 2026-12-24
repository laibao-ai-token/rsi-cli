"""Initialize a pinned Base and inspect existing workspaces."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import yaml

from ..paths import ROOT
from .create import CORE, KERNELS, branch_for
from .install_ifb import FILES, TEMPLATE, install_ifb

SHARED = 'rsi/tools/rsibox'
BASE = (*CORE, *(f'kernels/{name}' for name in KERNELS))
REPOS = (*(f'base/{name}' for name in BASE), SHARED)
STAGES = ('prefill', 'decode')
IFB = 'base/workspace/ifb'
CONFIG = Path(__file__).with_name('baseline.yaml')


def register(commands):
    for name, handler, description in (
        ('init', initialize, '准备 Base 六仓、共享 rsibox、双侧 IFB 和空 Lane 目录'),
        ('check', check, '只读检查基线、IFB 和已有 Lane'),
    ):
        parser = commands.add_parser(name, help=description)
        parser.set_defaults(handler=handler)
        parser.add_argument('--root', type=Path, default=ROOT)
        parser.add_argument('--config', type=Path, help='指定七仓 baseline.yaml')
        if name == 'init':
            parser.add_argument('--source-root', type=Path, help='从现有 worktrees_rsi 离线获取指定提交')
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument('--apply', action='store_true', help='只补缺失项')
            mode.add_argument('--dry-run', action='store_true', help='默认只预览')


def baseline(args, root):
    config = args.config or root / 'rsi/config/baseline.yaml'
    if not args.config and not config.exists():
        config = CONFIG
    try:
        specs = yaml.safe_load(config.read_text())
    except yaml.YAMLError as exc:
        raise ValueError(f'无法解析基线配置：{config}') from exc
    if not isinstance(specs, dict) or set(specs) != set(REPOS):
        raise ValueError('基线配置必须包含 Base 六仓和共享 rsibox')
    for name, spec in specs.items():
        branch = 'HEAD' if name == SHARED else 'rsi/base'
        if (not isinstance(spec, dict) or spec.get('branch') != branch
                or not isinstance(spec.get('commit'), str) or not re.fullmatch('[0-9a-f]{40}', spec['commit'])
                or not isinstance(spec.get('url'), str) or not spec['url'].strip()):
            raise ValueError(f'{name} 需要 url、branch={branch} 和完整 commit')
    return specs


def git(repo, *args):
    result = subprocess.run(['git', '--no-optional-locks', '-C', str(repo), *args],
                            capture_output=True, text=True, timeout=600 if args[0] == 'fetch' else 60,
                            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    if result.returncode:
        raise ValueError(f'{repo}：git {args[0]} 失败，退出码 {result.returncode}')
    return result.stdout.strip()


def revision(path):
    if not (path / '.git').exists() or Path(git(path, 'rev-parse', '--show-toplevel')) != path:
        raise ValueError(f'缺少独立 Git 工作树：{path}')
    return git(path, 'rev-parse', '--abbrev-ref', 'HEAD'), git(path, 'rev-parse', 'HEAD')


def inspect_base(root, specs):
    errors, missing, repos = [], [], {}
    files = ['runtime.sh', *FILES['p'], *FILES['d']]
    decoder = root / IFB / 'd/bench_d.sh'
    if decoder.is_file() and decoder.resolve() == decoder and 'decode_suite.py' not in decoder.read_text():
        files = [name for name in files if name not in ('d/decode_suite.py', 'd/decode_trace.py')]
    entries = [*REPOS, *(f'feat/{stage}/lanes' for stage in STAGES), *(f'{IFB}/{name}' for name in files)]
    for name in entries:
        path = root / name
        if path.resolve() != path or path.is_symlink():
            errors.append(f'{name} 路径包含软链接')
        elif not path.exists():
            missing.append(name)
        elif name.startswith(IFB + '/'):
            if not path.is_file() or not path.stat().st_size:
                errors.append(f'{name} 文件异常')
        elif not path.is_dir():
            errors.append(f'{name} 应为目录')
        elif name in specs:
            try:
                branch, commit = revision(path)
                dirty = bool(git(path, 'status', '--porcelain'))
                repos[name] = dict(branch=branch, commit=commit, dirty=dirty)
                if branch != specs[name]['branch'] or commit != specs[name]['commit'] or dirty:
                    errors.append(f'{name} 工作树有改动或版本不符，预期 {specs[name]["branch"]} {specs[name]["commit"]}')
            except ValueError as exc:
                errors.append(str(exc))
    return dict(root=str(root), repositories=repos, missing=missing, errors=errors)


def checkout(dest, spec, source):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.rsi-init-') as tmp:
        repo = Path(tmp) / 'repo'
        git(Path(tmp), 'init', '-q', str(repo))
        git(repo, 'remote', 'add', 'origin', spec['url'])
        git(repo, 'fetch', '--depth=1', '--no-tags', '--', str(source), spec['commit'])
        mode = ['--detach'] if spec['branch'] == 'HEAD' else ['-b', spec['branch']]
        git(repo, 'checkout', '-q', *mode, spec['commit'])
        if revision(repo) != (spec['branch'], spec['commit']):
            raise ValueError(f'{dest} 版本校验失败')
        result = subprocess.run(['mv', '-nT', '--', repo, dest], capture_output=True)
        if result.returncode or repo.exists():
            raise ValueError(f'无法安装或目录已存在：{dest}')


def initialize(args):
    root = args.root.expanduser().resolve()
    specs = baseline(args, root)
    report = inspect_base(root, specs)
    report.update(dry_run=not args.apply, ok=not report['errors'],
                  versions={key: specs[key]['commit'] for key in REPOS})
    if not args.apply or report['errors']:
        return report
    for name in report['missing']:
        dest = root / name
        if name in specs:
            source = args.source_root.resolve(strict=True) / name if args.source_root else specs[name]['url']
            checkout(dest, specs[name], source)
        elif name.endswith('/lanes'):
            dest.mkdir(parents=True, exist_ok=True)
    if not (root / IFB).exists():
        install_ifb(root, 'base', root / IFB, True)
    else:
        for name in report['missing']:
            if name.startswith(IFB + '/'):
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                source = TEMPLATE / dest.relative_to(root / IFB)
                with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                    staged = Path(tmp) / dest.name
                    shutil.copy(source, staged)
                    os.link(staged, dest)
    result = inspect_base(root, specs)
    result.update(ok=not (result['errors'] or result['missing']), created=report['missing'], dry_run=False)
    return result


def inspect_lane(lane, stage, root):
    workspace = lane / 'workspace'
    for name in ('lane.json', 'rsibox.path'):
        path = workspace / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f'{name} 路径异常')
    data = json.loads((workspace / 'lane.json').read_text())
    if data['stage'] != stage or data['lane'] != lane.name or Path(data['lane_dir']) != lane:
        raise ValueError('Lane 清单路径或阶段不符')
    repos = data['worktrees']
    if not isinstance(repos, dict) or not set(CORE) <= set(repos) <= set(BASE):
        raise ValueError('Lane 仓库清单不完整')
    for name, entry in repos.items():
        path = lane / name
        if path.resolve() != path or Path(entry['path']) != path:
            raise ValueError(f'{name} 路径不符')
        branch, _ = revision(path)
        if branch != branch_for(stage, lane.name) or branch != entry['branch']:
            raise ValueError(f'{name} 分支不符')
    side = stage[0]
    for name in ('runtime.sh', f'{side}/bench_{side}.sh', f'{side}/serve_{side}.sh'):
        path = workspace / 'ifb' / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f'IFB 文件异常：{name}')
    if Path((workspace / 'rsibox.path').read_text().strip()) != root / SHARED:
        raise ValueError('共享 rsibox 路径不符')


def check(args):
    root = args.root.expanduser().resolve()
    report = inspect_base(root, baseline(args, root))
    report['lanes'] = {}
    for stage in STAGES:
        directory = root / 'feat' / stage / 'lanes'
        if directory.resolve() != directory or not directory.is_dir():
            continue
        lanes = sorted(path for path in directory.iterdir() if path.is_dir() or path.is_symlink())
        report['lanes'][stage] = len(lanes)
        for lane in lanes:
            try:
                inspect_lane(lane, stage, root)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
                report['errors'].append(f'{stage}/{lane.name}：{exc}')
    report['ok'] = not (report['errors'] or report['missing'])
    return report
