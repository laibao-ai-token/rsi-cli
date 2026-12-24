"""Lane creation and IFB copying. Never launches services or touches Feishu."""
from pathlib import Path
import json
import re
from .install_ifb import install_ifb
from . import bootstrap

from ..paths import ROOT
from .create import execute as create

STAGES = ('prefill', 'decode')
TARGETS = (*STAGES, 'base')


def register(groups):
    commands = groups.add_parser('workspace', help='工作区与 Lane').add_subparsers(required=True)
    bootstrap.register(commands)
    p = commands.add_parser('list', help='查看 P/D 的 Lane 和 IFB 状态')
    p.set_defaults(handler=list_lanes)
    p.add_argument('--root', type=Path, default=ROOT)
    p = commands.add_parser('create', help='建 Lane：adapter/vllm-hcu 独立 Worktree，rsibox 共享；默认预览')
    p.set_defaults(handler=create)
    p.add_argument('stage', choices=STAGES)
    p.add_argument('lane', help='TRA-序号，可加后缀')
    p.add_argument('--kernel', action='append', choices=('DeepEP', 'deepgemm', 'flashmla', 'lightop'),
                   help='按需创建算子 Worktree，可重复')
    p.add_argument('--base-branch', default='rsi/base', help='Base 仓库的起始分支')
    p.add_argument('--root', type=Path, default=ROOT)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='实际创建；失败保留现场')
    mode.add_argument('--dry-run', action='store_true')
    p = commands.add_parser('init-ifb', help='复制 IFB；base 同时含 P/D，不创建 Git 工作树；默认预览')
    p.set_defaults(handler=init_ifb)
    p.add_argument('stage', choices=TARGETS)
    p.add_argument('lane', nargs='?', help='base 可省略，兼容旧占位参数')
    p.add_argument('--root', type=Path, default=ROOT)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='从内置模板初始化 Base 或从 Base 安装 Lane IFB')
    mode.add_argument('--dry-run', action='store_true')


def list_lanes(a):
    result = {}
    for stage in STAGES:
        directory = a.root / 'feat' / stage / 'lanes'
        result[stage] = [{'lane': lane.name, 'ifb': (lane / 'workspace/ifb/runtime.sh').is_file()}
                         for lane in sorted(directory.glob("*")) if lane.is_dir() and not lane.is_symlink()]
    for stage in STAGES:
        for lane in (a.root / 'feat' / stage / 'lanes').glob('*/workspace/lane.json'):
            entry = next(item for item in result[stage] if item['lane'] == lane.parents[1].name)
            data = json.loads(lane.read_text())
            entry['worktrees'] = data.get('git_worktrees', [])
            entry['rsibox'] = data.get('rsibox', {}).get('mode')
    base = a.root / 'base/workspace/ifb'
    result['base'] = {'ifb': (base / 'runtime.sh').is_file(),
                      'p': (base / 'p/bench_p.sh').is_file(),
                      'd': (base / 'd/bench_d.sh').is_file()}
    return result


def init_ifb(a):
    root = a.root.resolve(strict=True)
    if a.stage == 'base':
        task = root / 'base'
    else:
        if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._-]*', a.lane or ''):
            raise ValueError('缺少或无效的 Lane 名称')
        task = root / 'feat' / a.stage / 'lanes' / a.lane
    return install_ifb(root, a.stage, task / 'workspace/ifb', a.apply)
