"""Verification workspace isolation, named verify branches, and atomic ChangeUnits."""
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from ..workspace.install_ifb import install_ifb

CORE_REPOS = ('adapter-das', 'vllm-hcu')
KERNELS = ('DeepEP', 'deepgemm', 'flashmla', 'lightop')
STAGES = ('prefill', 'decode')
NAME_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]*$')
ADDITIONAL_CONFIG_RE = re.compile(
    r'(--additional-config\s+)(?:"(?:\\.|[^"])*"|\'[^\']*\'|\S+)'
)
TRAILER_PREFIX = 'Verify-Lane: '


@dataclass(frozen=True)
class ChangeUnit:
    lane: str
    tier: str = 'default'
    env: dict = field(default_factory=dict)
    add_cfg: dict = field(default_factory=dict)
    probe: dict | None = None
    skip_reason: str | None = None
    scenarios: tuple[str, ...] | None = None
    hot: dict | None = None


def deep_merge(dst, src):
    out = json.loads(json.dumps(dst))
    for key, value in (src or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def write_json_atomic(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f'.{target.name}.tmp.{os.getpid()}')
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    with tmp.open('w', encoding='utf-8') as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)


def _git(repo, *args, check=True, input_bytes=None):
    cmd = ['git', '--no-optional-locks', '-C', str(repo), *args]
    if input_bytes is not None:
        return subprocess.run(cmd, input=input_bytes, capture_output=True, check=check)
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def container_git_env(directory):
    """Trust only the two host-owned worktrees for this container invocation."""
    env = {'GIT_CONFIG_COUNT': str(len(CORE_REPOS))}
    for index, repo in enumerate(CORE_REPOS):
        env[f'GIT_CONFIG_KEY_{index}'] = 'safe.directory'
        env[f'GIT_CONFIG_VALUE_{index}'] = str(Path(directory) / repo)
    return env


def _branch_name(stage, batch):
    return f'rsi/verify-{stage[0]}-{batch}'


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_assets(assets_dir):
    root = Path(assets_dir)
    if not root.exists():
        return {'present': False, 'files': {}, 'links': {}}
    files = {}
    links = {}
    for entry in sorted(root.rglob('*')):
        rel = str(entry.relative_to(root))
        if entry.is_symlink():
            target = os.path.realpath(entry)
            links[rel] = {'target': target, 'exists': os.path.exists(target)}
        elif entry.is_file():
            files[rel] = {'size': entry.stat().st_size, 'sha256': _sha256_file(entry)}
    return {'present': True, 'files': files, 'links': links}


def verify_assets_unchanged(expected, actual):
    if expected == actual:
        return True, []
    diffs = []
    for bucket in ('files', 'links'):
        exp_map = (expected or {}).get(bucket, {})
        act_map = (actual or {}).get(bucket, {})
        for key in sorted(set(exp_map) | set(act_map)):
            if exp_map.get(key) != act_map.get(key):
                diffs.append(f'{bucket}:{key}')
    return False, diffs


def init_workspace(root, stage, batch, base_branch='rsi/base', kernels=(), apply=False):
    if stage not in STAGES:
        raise ValueError('stage 必须为 prefill 或 decode')
    if not NAME_RE.fullmatch(batch):
        raise ValueError('无效的 batch 名称')
    root = Path(root).resolve(strict=True)
    stage_root = root / 'feat' / stage
    verify_dir = root / 'verify' / batch
    if verify_dir.exists() or verify_dir.is_symlink():
        raise ValueError(f'验证目录已存在，拒绝覆盖：{verify_dir}')
    unknown = sorted(set(kernels) - set(KERNELS))
    if unknown:
        raise ValueError('未知算子仓库：' + ', '.join(unknown))
    repos = [*CORE_REPOS, *(f'kernels/{name}' for name in dict.fromkeys(kernels))]
    branch = _branch_name(stage, batch)
    worktrees = {}
    commands = []
    for name in repos:
        source = root / 'base' / name
        if not source.is_dir():
            source = stage_root / name
        target = verify_dir / name
        if not source.is_dir():
            raise ValueError(f'缺少阶段基线仓库：{source}')
        if _git(source, 'show-ref', '--verify', '--quiet', f'refs/heads/{branch}', check=False).returncode == 0:
            raise ValueError(f'验证分支已存在：{branch}（{name}）')
        base_sha = _git(source, 'rev-parse', base_branch).stdout.strip()
        cmd = ['git', '--no-optional-locks', '-C', str(source), 'worktree', 'add', '-b', branch, str(target), base_branch]
        commands.append(cmd)
        worktrees[name] = {'path': str(target), 'branch': branch, 'base': base_sha, 'base_branch': base_branch}
    rsibox_path = root / 'rsi/tools/rsibox'
    if not rsibox_path.is_dir():
        rsibox_path = stage_root / 'rsibox'
    plan = {
        'batch': batch,
        'stage': stage,
        'verify_dir': str(verify_dir),
        'branch': branch,
        'worktrees': worktrees,
        'repos': repos,
        'rsibox': str(rsibox_path) if rsibox_path.is_dir() else None,
        'dry_run': not apply,
    }
    ifb_dir = verify_dir / 'workspace/ifb'
    plan['ifb'] = install_ifb(root, stage, ifb_dir, apply=False)
    if not apply:
        return plan
    try:
        for cmd in commands:
            subprocess.run(cmd, check=True, text=True, capture_output=True)
        plan['ifb'] = install_ifb(root, stage, ifb_dir, apply=True)
        assets = snapshot_assets(ifb_dir / 'assets')
        (verify_dir / 'workspace').mkdir(parents=True, exist_ok=True)
        if plan['rsibox']:
            (verify_dir / 'workspace/rsibox.path').write_text(plan['rsibox'] + '\n', encoding='utf-8')
        manifest = {k: v for k, v in plan.items() if k != 'dry_run'}
        manifest['root'] = str(root)
        manifest['assets_fingerprint'] = assets
        write_json_atomic(verify_dir / 'verify.json', manifest)
        plan['manifest'] = str(verify_dir / 'verify.json')
        plan['assets_fingerprint'] = assets
        return plan
    except (subprocess.CalledProcessError, ValueError, OSError) as exc:
        detail = getattr(exc, 'stderr', None) or str(exc)
        raise ValueError(f'初始化失败，保留现场以便核对：{str(detail).strip()[:400]}')


def load_manifest(verify_dir):
    path = Path(verify_dir).resolve() / 'verify.json'
    if not path.is_file():
        raise ValueError(f'缺少 verify.json：{path}')
    return json.loads(path.read_text(encoding='utf-8'))


def reconcile_worktrees(verify_dir, repos):
    verify_dir = Path(verify_dir)
    for name in repos:
        dst = verify_dir / name
        _git(dst, 'reset', '--hard', 'HEAD')
        _git(dst, 'clean', '-fd')


def kept_lanes_from_git(verify_dir, repos, base_map=None):
    """Derive kept ChangeUnits directly from git commit trailers as the single source of truth."""
    verify_dir = Path(verify_dir)
    order = []
    seen = set()
    for name in repos:
        dst = verify_dir / name
        base_sha = (base_map or {}).get(name)
        rev_range = f'{base_sha}..HEAD' if base_sha else 'HEAD'
        out = _git(dst, 'log', '--reverse', '--format=%B%x00', rev_range, check=False).stdout
        for msg in out.split('\x00'):
            for line in msg.splitlines():
                if line.startswith(TRAILER_PREFIX):
                    lane = line[len(TRAILER_PREFIX):].strip()
                    if lane and lane not in seen:
                        seen.add(lane)
                        order.append(lane)
    return order


def apply_unit(verify_dir, root, stage, unit, repos):
    """Apply lane diffs and untracked files onto clean verify worktrees."""
    verify_dir = Path(verify_dir)
    lane_dir = Path(root) / 'feat' / stage / 'lanes' / unit.lane
    if not lane_dir.is_dir():
        return False, f'缺少开发 lane：{lane_dir}'
    reconcile_worktrees(verify_dir, repos)
    for name in repos:
        src = lane_dir / name
        dst = verify_dir / name
        if not src.is_dir():
            continue
        diff = _git(src, 'diff', 'HEAD', check=False)
        if diff.returncode != 0:
            reconcile_worktrees(verify_dir, repos)
            return False, f'{name} diff 失败：{diff.stderr[:200]}'
        patch = diff.stdout.encode('utf-8')
        if patch.strip():
            chk = _git(dst, 'apply', '--check', '-', check=False, input_bytes=patch)
            if chk.returncode != 0:
                reconcile_worktrees(verify_dir, repos)
                return False, f'{name} 补丁冲突：{chk.stderr.decode(errors="replace")[:200]}'
            ap = _git(dst, 'apply', '-', check=False, input_bytes=patch)
            if ap.returncode != 0:
                reconcile_worktrees(verify_dir, repos)
                return False, f'{name} apply 失败：{ap.stderr.decode(errors="replace")[:200]}'
        status = _git(src, 'status', '--porcelain', '-uall', check=False).stdout
        for line in status.splitlines():
            if line.startswith('?? '):
                rel = line[3:]
                src_file = src / rel
                dst_file = dst / rel
                if src_file.is_file():
                    if dst_file.exists():
                        reconcile_worktrees(verify_dir, repos)
                        return False, f'{name} 未跟踪文件冲突：{rel}'
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dst_file)
    return True, 'OK'


def commit_unit(verify_dir, repos, unit):
    """Commit kept changes with a Verify-Lane trailer across touched repos."""
    verify_dir = Path(verify_dir)
    commits = {}
    for name in repos:
        dst = verify_dir / name
        dirty = _git(dst, 'status', '--porcelain').stdout.strip()
        if not dirty:
            continue
        _git(dst, 'add', '-A')
        msg = f'verify-keep: {unit.lane}\n\n{TRAILER_PREFIX}{unit.lane}\n'
        _git(dst, '-c', 'user.name=rsi-verify', '-c', 'user.email=rsi-verify@local', 'commit', '-m', msg)
        commits[name] = _git(dst, 'rev-parse', 'HEAD').stdout.strip()
    return commits


def render_additional_config_wrapper(serve_script_path, output_path):
    """Create a batch-local serve script reading IFB_ADDITIONAL_CONFIG_FILE without mutating templates."""
    src_text = Path(serve_script_path).read_text(encoding='utf-8')
    if 'IFB_ADDITIONAL_CONFIG_FILE' in src_text:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_text(src_text, encoding='utf-8')
        os.chmod(output_path, 0o755)
        return Path(output_path)
    if not ADDITIONAL_CONFIG_RE.search(src_text):
        raise ValueError(f'未在 {serve_script_path} 找到 --additional-config 参数')
    py_expr = (
        'import json,os; '
        'cfg=json.load(open(os.environ["IFB_ADDITIONAL_CONFIG_FILE"])); '
        'em=os.environ.get("EXPERT_MAP_PATH",""); '
        'print(json.dumps(cfg,separators=(",",":")).replace("${expert_map_path}",em))'
    )
    rendered = ADDITIONAL_CONFIG_RE.sub(
        lambda m: f'{m.group(1)}"$(EXPERT_MAP_PATH="${{expert_map_path:-}}" python3 -c \'{py_expr}\')"',
        src_text,
        count=1,
    )
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered, encoding='utf-8')
    os.chmod(out, 0o755)
    return out
