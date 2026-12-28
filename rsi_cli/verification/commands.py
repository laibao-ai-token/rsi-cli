"""Verification CLI: greedy initialization, environment checks, runs, status, and gates."""
import json
from pathlib import Path
import subprocess
import sys

from ..paths import ROOT
from .auxiliary import run_auxiliary
from .harness import check_env, run_queue
from .isolated import run_isolated
from .routing import gate
from .unit import KERNELS, STAGES, init_workspace, kept_lanes_from_git, load_manifest, write_json_atomic
from .verdict import build_summary, load_plan, render_summary_md

def register(groups):
    commands = groups.add_parser('verify', help='验证工作区、队列执行与门禁决策').add_subparsers(required=True)

    p = commands.add_parser('init', help='仅为 greedy 路线创建独立验证工作区与命名分支')
    p.add_argument('stage', choices=STAGES)
    p.add_argument('batch')
    p.add_argument('--base-branch', default='rsi/base')
    p.add_argument('--kernel', action='append', choices=KERNELS)
    p.add_argument('--root', type=Path, default=ROOT)
    p.add_argument('--apply', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(handler=cmd_init)

    p = commands.add_parser('check-env', help='只读校验机型、manual 锁频、8 卡 VRAM 与容器状态')
    p.add_argument('--node', required=True)
    p.add_argument('--container', required=True)
    p.add_argument('--gpu')
    p.add_argument('--lock-mhz', type=int)
    p.add_argument('--max-vram-pct', type=int, default=5)
    p.set_defaults(handler=cmd_check_env)

    p = commands.add_parser('run', help='执行隔离或串行累加验证；默认隔离')
    p.add_argument('--dir', type=Path, required=True)
    p.add_argument('--plan', type=Path, required=True)
    p.add_argument('--resume', action='store_true')
    p.add_argument('--backend', choices=('cold', 'hot'), help='冷启动或常驻 RSI Box 热更新')
    p.add_argument('--strategy', choices=('isolated', 'greedy'), help='隔离或串行累加，默认 isolated')
    p.add_argument('--mode', choices=('test', 'prof', 'test_prof', 'acc'), help='验证模式，默认 test')
    p.add_argument('--profile-after-perf', action='store_true',
                   help='Prefill 双场景正式性能全部完成后同服采样，默认只测性能')
    p.add_argument('--detach', action='store_true')
    p.add_argument('--apply', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(handler=cmd_run)

    p = commands.add_parser('status', help='只读汇总 runs/*/result.json 与 Git 分支留存状态')
    p.add_argument('--dir', type=Path, required=True)
    p.add_argument('--write', action='store_true', help='原子写出 summary.json 与 summary.md')
    p.set_defaults(handler=cmd_status)

    p = commands.add_parser('gate', help='候选产出后的验证门禁判断（纯决策，不执行）')
    p.add_argument('--file', default='-', help='默认从 stdin 读取')
    p.set_defaults(handler=cmd_gate)


def cmd_init(a):
    return init_workspace(
        a.root,
        a.stage,
        a.batch,
        base_branch=a.base_branch,
        kernels=tuple(a.kernel or ()),
        apply=bool(a.apply and not a.dry_run),
    )


def cmd_check_env(a):
    return check_env(
        a.node,
        a.container,
        require_gpu=a.gpu,
        require_manual_mhz=a.lock_mhz,
        max_vram_pct=a.max_vram_pct,
    )


def cmd_run(a):
    plan = load_plan(a.plan, mode=a.mode, profile_after_perf=a.profile_after_perf,
                     backend=a.backend, strategy=a.strategy)
    apply = bool(a.apply and not a.dry_run)
    if a.detach and apply:
        verify_dir = a.dir.resolve()
        log_path = verify_dir / 'runs/_runner.log'
        pid_path = verify_dir / 'runs/_runner.pid'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # A wheel has the console entry point but no source-tree bin/rsi.
        entry = 'from rsi_cli.cli import main; raise SystemExit(main())'
        cmd = [sys.executable, '-B', '-c', entry, 'verify', 'run',
               '--dir', str(verify_dir), '--plan', str(a.plan.resolve()), '--apply']
        if a.mode:
            cmd.extend(['--mode', a.mode])
        if a.strategy:
            cmd.extend(['--strategy', a.strategy])
        if a.backend:
            cmd.extend(['--backend', a.backend])
        if a.profile_after_perf:
            cmd.append('--profile-after-perf')
        if a.resume:
            cmd.append('--resume')
        with log_path.open('a', encoding='utf-8') as handle:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=handle,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    cwd=Path(__file__).resolve().parents[2])
        pid_path.write_text(f'{proc.pid}\n', encoding='utf-8')
        return {'detached': True, 'pid': proc.pid, 'log': str(log_path), 'pid_file': str(pid_path)}
    if plan['mode'] in ('prof', 'acc'):
        result = run_auxiliary(a.dir, plan, resume=a.resume, apply=apply)
    else:
        result = (run_isolated(a.dir, plan, resume=a.resume, apply=apply)
                  if plan['gate']['strategy'] == 'isolated'
                  else run_queue(a.dir, plan, resume=a.resume, apply=apply))
    if isinstance(result, dict) and result.get('stopped'):
        raise ValueError(json.dumps(result, ensure_ascii=False))
    return result


def cmd_status(a):
    verify_dir = a.dir.resolve()
    if not (verify_dir / 'verify.json').is_file():
        summary = verify_dir / 'summary.json'
        if not summary.is_file():
            raise ValueError(f'缺少验证汇总：{summary}')
        return json.loads(summary.read_text(encoding='utf-8'))
    manifest = load_manifest(verify_dir)
    base_map = {name: info['base'] for name, info in manifest['worktrees'].items()}
    kept = kept_lanes_from_git(verify_dir, manifest['repos'], base_map)
    summary = build_summary(verify_dir, kept)
    summary['branch'] = manifest['branch']
    if a.write:
        write_json_atomic(verify_dir / 'summary.json', summary)
        (verify_dir / 'summary.md').write_text(render_summary_md(summary), encoding='utf-8')
    return summary


def cmd_gate(a):
    data = json.load(sys.stdin) if a.file == '-' else json.loads(Path(a.file).read_text(encoding='utf-8'))
    return gate(data)
