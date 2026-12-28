"""One isolated, preloaded RSI Box service per greedy validation queue."""
import ast
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
import uuid

from ..node_probe import is_local_node
from .unit import apply_unit, commit_unit, container_git_env, write_json_atomic


ROOTS = {'hcu_vllm_das': 'vllm-hcu/adapter_extension/src', 'hcu_adapter': 'adapter-das'}
RANKS = set(range(8))


def validate_units(units, stage):
    anchors = set()
    keys = set()
    for unit in units:
        if unit.skip_reason:
            continue
        rule = unit.hot
        if not isinstance(rule, dict) or not all(isinstance(rule.get(k), str) and rule[k].strip()
                                                 for k in ('module', 'guard', 'hit')):
            raise ValueError(f'{unit.lane}: hot 需要 module、guard 和 hit，初始化或图内变更请用 cold')
        module = rule['module']
        targets = {(module, rule['guard']), (module, rule['hit'])}
        if len(targets) != 2 or targets.intersection(anchors):
            raise ValueError(f'{unit.lane}: 每个热更分支必须独立')
        if (module.split('.')[0] not in ROOTS or not all(p.isidentifier() for p in module.split('.'))
                or unit.add_cfg or keys.intersection(unit.env)
                or type(rule.get('invert', False)) is not bool):
            raise ValueError(f'{unit.lane}: 热更要求独立开关，不能动态改启动配置')
        if stage == 'decode' and rule.get('graph_external') is not True:
            raise ValueError(f'{unit.lane}: DP8 热更只接受明确标记 graph_external 的 Worker 路径')
        keys.update(unit.env)
        anchors.update(targets)


def instrument(source, rule, switch=None):
    """Gate one unique runtime branch and count a separate actual-use branch."""
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    prefix_name = f'{switch}.' if switch else ''
    if (switch or '_rsi_verify_') in source:
        raise ValueError('重复插入热更开关')
    function_nodes = {id(node) for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                      for node in ast.walk(fn) if isinstance(node, ast.If)}
    for field in ('guard', 'hit'):
        matches = [n for n in ast.walk(tree) if isinstance(n, ast.If)
                   and lines[n.lineno - 1].strip() == rule[field]]
        if len(matches) != 1 or id(matches[0]) not in function_nodes:
            raise ValueError(f"{rule['module']}: {field} 分支无法唯一定位")
        node = matches[0]
        if not rule[field].startswith('if ') or not rule[field].endswith(':') or node.lineno == node.body[0].lineno:
            raise ValueError('热更锚点必须为单行 if 条件')
        indent = ' ' * node.col_offset
        condition = rule[field][3:-1]
        if field == 'guard':
            enabled = prefix_name + '_rsi_verify_enabled()'
            prefix = f'not {enabled} or ' if rule.get('invert') else f'{enabled} and '
            lines[node.lineno - 1] = f'{indent}if {prefix}({condition}):\n'
        else:
            # Return the original condition exactly once, including for cache misses.
            lines[node.lineno - 1] = f'{indent}if {prefix_name}_rsi_verify_check({condition}):\n'
    positive = 'not value' if rule.get('invert') else 'value'
    helper = f'''

def _rsi_verify_enabled():
    return False


def _rsi_verify_hit():
    return False


def _rsi_verify_check(value):
    if {positive}:
        _rsi_verify_hit()
    return value
'''
    if switch:
        # Stable, separate RSI transaction targets even when several lanes edit one reader.
        lines.append(f'\nfrom . import {switch}\n')
        code = ''.join(lines)
        compile(code, rule['module'], 'exec')
        return code, helper, helper.replace('return False', 'return True')
    off = ''.join(lines) + helper
    on = ''.join(lines) + helper.replace('return False', 'return True')
    compile(off, rule['module'], 'exec')
    return off, on


def module_path(module):
    return Path(ROOTS[module.split('.')[0]], *module.split('.')).with_suffix('.py')


def preflight(verify, manifest, plan):
    side = plan['stage'][0]
    for name, marker in [('bench', 'IFB_CLIENT_ONLY'), ('serve', 'IFB_VERIFY_SESSION')]:
        script = verify / f'workspace/ifb/{side}/{name}_{side}.sh'
        if not script.is_file() or marker not in script.read_text():
            raise ValueError(f'热更需要新版 IFB 脚本 {script}')
    if not manifest.get('rsibox') or not (Path(manifest['rsibox']) / 'repos/vllm/livelab/adapter/host.py').is_file():
        raise ValueError('缺少 RSI Box 运行时')
    lanes = Path(manifest['root']) / 'feat' / plan['stage'] / 'lanes'
    for unit in plan['candidates']:
        if not unit.skip_reason:
            source = lanes / unit.lane / module_path(unit.hot['module'])
            instrument(source.read_text(), unit.hot)


def prepare_service(directory, verify, manifest, plan, kept):
    """Freeze imports away from Verify's checkout, which changes during A/B."""
    workspace = directory / 'workspace'
    workspace.mkdir(parents=True)
    shutil.copytree(verify / 'workspace/ifb', workspace / 'ifb', symlinks=True)
    (workspace / 'rsibox.path').write_text(manifest['rsibox'] + '\n')
    for name in manifest['repos']:
        repo = directory / name
        subprocess.run(['git', 'clone', '-q', '--shared', '--no-checkout', str(verify / name), str(repo)], check=True)
        subprocess.run(['git', '-C', repo, 'checkout', '-q', '--detach', 'HEAD'], check=True)
    switches = {}
    env = {}
    for unit in plan['candidates']:
        if unit.skip_reason:
            continue
        env.update(unit.env)
        if unit.lane in kept:
            continue
        ok, reason = apply_unit(directory, manifest['root'], plan['stage'], unit, manifest['repos'])
        if not ok:
            raise ValueError(f'{unit.lane}: 预装失败 {reason}')
        module = unit.hot['module']
        rel = module_path(module)
        path = directory / rel
        original = verify / rel
        if not path.is_file() or (original.exists() and path.read_bytes() == original.read_bytes()):
            raise ValueError(f'{unit.lane}: Lane 没有修改目标模块 {module}')
        switch = '_rsi_switch_' + unit.lane.encode().hex()
        code, off, on = instrument(path.read_text(), unit.hot, switch)
        path.write_text(code)
        with path.with_name(switch + '.py').open('x') as gate:
            gate.write(off)
        target = module.rpartition('.')[0] + '.' + switch
        switches[unit.lane] = {target: {'on': ['worker'], 'source': on,
                                      'base_hash': hashlib.sha256(off.encode()).hexdigest()[:16]}}
        commit_unit(directory, manifest['repos'], unit)
    return switches, env


def worker_ids(stage, ping, fingerprint=None):
    if stage == 'decode':
        rows = {int(k): v['pid'] for k, v in ping['groups'].items()}
    else:
        if ping['parallel']['dp'] != 1 or set(ping['parallel']['expected']) != RANKS:
            raise ValueError('Prefill 拓扑不符合 PCP8')
        ranks = fingerprint['workers']['ranks']
        rows = {row['rank']: row['pid'] for row in ranks if row.get('ok')}
    if set(rows) != RANKS or len(set(rows.values())) != 8 or not all(rows.values()):
        raise ValueError('RSI Box 未返回八个独立进程')
    return rows


def witnessed(stage, module, proof):
    counters = proof['receipt']['witness']
    prefix = module + ':_rsi_verify_hit:'
    for rank in RANKS:
        key = f'workers-dp{rank}/rank0' if stage == 'decode' else f'workers/rank{rank}'
        if not any(k.startswith(prefix) and v > 0 for k, v in counters.get(key, {}).items()):
            return False
    return proof.get('ok') is True


_RPC = '''import json, sys
from adapter.client import send
reply = send(sys.argv[1], json.load(sys.stdin), timeout=180)
print('RSI_REPLY=' + json.dumps(reply))
'''


class HotSession:
    def __init__(self, verify, plan, manifest):
        self.verify = verify
        self.plan = plan
        self.manifest = manifest
        self.stage = plan['stage']
        self.target = plan['target']
        self.directory = verify / 'runs' / '_hot' / uuid.uuid4().hex
        self.service = None
        self.pending = None
        self.winners = {}
        self.sequence = 0
        self.identity = None
        self.participants = ({f'{role}-dp{i}' for role in ('core', 'workers') for i in RANKS}
                             if self.stage == 'decode' else {'core', 'workers'})

    def command(self, args):
        docker = ['docker', 'exec', '-i', self.target['container'], *args]
        if is_local_node(self.target['node']):
            return docker
        return ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                self.target['node'], shlex.join(docker)]

    def rpc(self, op, **fields):
        repo = self.manifest['rsibox']
        paths = f'{repo}/repos/vllm/livelab:{repo}/core/livelab'
        cmd = self.command(['env', 'PYTHONPATH=' + paths, 'python3', '-B', '-c', _RPC, self.control])
        res = subprocess.run(cmd, input=json.dumps(dict(op=op, **fields)), capture_output=True,
                             text=True, timeout=200)
        if res.returncode or 'RSI_REPLY=' not in res.stdout:
            raise ValueError(f'RSI Box {op}: {res.stderr[-500:]}')
        reply = json.loads(res.stdout.rsplit('RSI_REPLY=', 1)[1].splitlines()[0])
        self.sequence += 1
        write_json_atomic(self.directory / f'{self.sequence:04}-{op}.json', reply)
        if (reply.get('held') or reply.get('poison') or reply.get('poisoned')
                or reply.get('recovery_required') or reply.get('in_doubt')
                or (not reply.get('ok') and op != 'prove')):
            raise ValueError(f'RSI Box {op} 失败，检查 {self.directory}')
        return reply

    def check(self, *args, **kwargs):
        if self.service.poll() is not None:
            raise ValueError('RSI Box 服务异常退出')
        ping = self.rpc('ping')
        fp = self.rpc('fingerprint', modules=[]) if self.stage == 'prefill' else None
        current = worker_ids(self.stage, ping, fp)
        if self.identity is not None and current != self.identity:
            raise ValueError('热更新过程中进程发生变化')
        self.identity = current
        return {'ok': True}

    def start(self, kept):
        self.directory.mkdir(parents=True)
        self.runtime = self.directory / 'runtime'
        self.winners = dict.fromkeys(kept)
        self.frozen = {}
        for unit in self.plan['candidates']:
            if not unit.skip_reason:
                self.frozen[unit.lane] = self.lane_digest(unit)
        self.switches, env = prepare_service(self.runtime, self.verify, self.manifest, self.plan, kept)
        config = self.directory / 'base.json'
        write_json_atomic(config, self.plan['base_additional_config'])
        side = self.stage[0]
        script = self.runtime / f'workspace/ifb/{side}/serve_{side}.sh'
        # Old Verify snapshots hardcode the flag. Adapt only the session copy.
        if script.is_symlink() or not script.resolve().is_relative_to(self.runtime.resolve()):
            raise ValueError(f'服务脚本必须位于当前会话内：{script}')
        source = script.read_text()
        updated = re.sub(r'(?m)^PRELOAD_WEIGHTS=[01]$', 'PRELOAD_WEIGHTS="${PRELOAD_WEIGHTS:-0}"', source)
        if updated != source:
            script.write_text(updated)
        env.update(container_git_env(self.runtime))
        env['PRELOAD_WEIGHTS'] = '1' if self.plan['target'].get('preload_weights') else '0'
        env.update(IFB_VERIFY_SESSION='1', IFB_ADDITIONAL_CONFIG_FILE=str(config), IFB_RSIPOD='1')
        args = ['env', *(f'{k}={v}' for k, v in env.items()), 'bash', str(script), 'rsipod']
        log = self.directory / 'service.log'
        with log.open('w') as stream:
            self.service = subprocess.Popen(self.command(['bash', '-lc', shlex.join(args)]),
                                            stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + self.plan['gate']['timeout_s']
        while self.service.poll() is None and time.monotonic() < deadline:
            text = log.read_text(errors='replace')
            ctl = re.search(r'^RSI Box control directory: (.+)$', text, re.M)
            if ctl and 'Server ready:' in text:
                self.control = ctl[1]
                self.check()
                self.rpc('at_base')
                return
            time.sleep(1)
        raise ValueError(f'热更服务启动失败或超时，检查 {log}')

    def lane_digest(self, unit):
        lane = Path(self.manifest['root']) / 'feat' / self.stage / 'lanes' / unit.lane
        digest = hashlib.sha256()
        for name in self.manifest['repos']:
            repo = lane / name
            if not repo.is_dir():
                continue
            cmd = ['git', '-C', repo]
            digest.update(subprocess.check_output([*cmd, 'diff', '--binary', 'HEAD']))
            for rel in subprocess.check_output([*cmd, 'ls-files', '--others', '--exclude-standard', '-z']).split(b'\0'):
                if rel:
                    digest.update(rel)
                    digest.update((repo / rel.decode()).read_bytes())
        return digest.digest()

    def install(self, unit):
        if self.pending or self.lane_digest(unit) != self.frozen[unit.lane]:
            raise ValueError(f'{unit.lane} 预装后源码变化或仍有待决事务')
        txn = uuid.uuid4().hex
        reply = self.rpc('txn', plan={'id': txn, 'modules': self.switches[unit.lane]})
        receipt = reply.get('receipt', {})
        hashes = receipt.get('commit_hashes', {})
        if (reply.get('outcome') != 'committed' or reply.get('txn') != txn
                or set(receipt.get('participants', {})) != self.participants
                or hashes.get('agree') is not True or False in hashes.get('ranks_agree', {}).values()):
            raise ValueError(f'{unit.lane} 热更提交不完整')
        self.pending = (unit.lane, txn)
        write_json_atomic(self.directory / f'{txn}.json', {'lane': unit.lane, 'txn': txn})
        self.check()

    def prove(self):
        self.check()
        lane, txn = self.pending
        reply = self.rpc('prove', txn=txn)
        module, = self.switches[lane]
        return witnessed(self.stage, module, reply)

    def keep(self, unit):
        lane, txn = self.pending
        if lane != unit.lane:
            raise ValueError('热更事务与待保留 Lane 不一致')
        self.winners[lane] = txn
        self.pending = None

    def rollback(self):
        if not self.pending:
            return
        _, txn = self.pending
        reply = self.rpc('undo', txn=txn)
        if reply.get('status') != 'undone' or set(reply.get('participants', {})) != self.participants:
            raise ValueError('热更回退不完整')
        self.pending = None
        self.check()
        active = [key for key in self.winners.values() if key]
        if not active:
            self.rpc('at_base')
        for key in active:
            if self.rpc('status', txn=key).get('state') != 'committed':
                raise ValueError('回退影响了已保留的事务')

    def close(self):
        if self.service:
            self.service.stdin.close()
            try:
                status = self.service.wait(timeout=100)
                if status:
                    raise ValueError(f'服务退出异常 ({status})，检查 {self.directory}')
            except subprocess.TimeoutExpired as error:
                raise ValueError(f'服务退出超时，保留现场 {self.directory}') from error
        if hasattr(self, 'runtime') and self.runtime.is_dir():
            # Keep RPC receipts and the server log, discard only the private clones.
            for name in self.manifest['repos']:
                clone = self.runtime / name
                if clone.is_dir():
                    shutil.rmtree(clone)
