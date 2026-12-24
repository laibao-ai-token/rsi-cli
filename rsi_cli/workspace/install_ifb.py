"""Install the same allowlisted IFB snapshot in Base, Lane and verification workspaces."""
from pathlib import Path
import shutil
import subprocess
import tempfile

TEMPLATE = Path(__file__).resolve().with_name('ifb')
FILES = {
    'p': ('p/bench_p.sh', 'p/serve_p.sh', 'p/bench_prefix90.py', 'p/rsipod_trial.py',
          'assets/prof_p/P_static64.ds2.c5.vllm.json'),
    'd': ('d/bench_d.sh', 'd/serve_d.sh', 'd/decode_suite.py', 'd/decode_trace.py',
          'd/rsipod_trial.py', 'd/rsipod_graph_trial.py'),
}


def install_ifb(root, stage, dest, apply):
    if dest.resolve() != dest or dest.exists() or dest.is_symlink():
        raise ValueError(f'目标存在或包含软链接，拒绝覆盖：{dest}')
    sides = 'pd' if stage == 'base' else stage[0]
    files = ['runtime.sh', *(name for side in sides for name in FILES[side])]
    source = root / 'base/workspace/ifb'
    if stage == 'base' or not source.exists():
        source = TEMPLATE
    elif stage == 'decode' and not (source / 'd/decode_suite.py').exists():
        files = [name for name in files if name not in ('d/decode_suite.py', 'd/decode_trace.py')]
    for name in files:
        src = source / name
        if not src.is_file() or src.resolve() != src:
            raise ValueError(f'IFB 模板 缺失或包含软链接：{src}')
    plan = dict(source=str(source), target=str(dest), dry_run=not apply,
                git_worktree_created=False, files=files)
    if not apply:
        return plan

    if stage == 'base':
        for side in ('prefill', 'decode'):
            lanes = root / 'feat' / side / 'lanes'
            if lanes.resolve() != lanes:
                raise ValueError(f'Lane 路径包含软链接：{lanes}')
            lanes.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.ifb.', dir=dest.parent) as tmp:
        staging = Path(tmp) / 'ifb'
        for name in files:
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
            target.chmod(0o755 if name.endswith('.sh') else 0o644)
        # Same filesystem, no replacement even if a competing init wins the race.
        result = subprocess.run(['mv', '-nT', '--', staging, dest], capture_output=True, text=True)
        if result.returncode or staging.exists():
            raise ValueError(result.stderr.strip() or f'目标已被其他任务创建：{dest}')
    return plan
