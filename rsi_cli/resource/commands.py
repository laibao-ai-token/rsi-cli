"""CLI commands for the independent resource pool."""

from pathlib import Path

from ..paths import ROOT
from .pool import acquire, default_state_path, list_resources, refresh, register_node, release, status, watch


def register(groups):
    commands = groups.add_parser('resource', help='资源发现、资源列表与租约管理').add_subparsers(required=True)

    p = commands.add_parser('add', help='把节点固定属性写入 SQLite')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.add_argument('--node', required=True)
    p.add_argument('--host')
    p.add_argument('--gpu-model')
    p.add_argument('--memory-gb', type=int)
    p.add_argument('--gpu-count', type=int)
    p.add_argument('--lock-mhz', type=int)
    p.set_defaults(handler=cmd_add)

    p = commands.add_parser('refresh', help='扫描 SQLite 中登记的节点并更新状态')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.set_defaults(handler=cmd_refresh)

    p = commands.add_parser('watch', help='按周期扫描节点并更新资源列表')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.add_argument('--interval', type=int, default=30)
    p.set_defaults(handler=cmd_watch)

    p = commands.add_parser('list', help='查看最近一次扫描结果')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.set_defaults(handler=cmd_list)

    p = commands.add_parser('acquire', help='按资源要求申请一个租约')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.add_argument('--owner', default='rsi')
    p.add_argument('--ttl', type=int, default=3600)
    p.add_argument('--freshness', type=int, default=600)
    p.add_argument('--node')
    p.add_argument('--gpu-model')
    p.add_argument('--memory-gb', type=int)
    p.add_argument('--gpu-count', type=int)
    p.add_argument('--lock-mhz', type=int)
    p.set_defaults(handler=cmd_acquire)

    p = commands.add_parser('release', help='释放一个资源租约')
    p.add_argument('lease_id')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.add_argument('--owner')
    p.set_defaults(handler=cmd_release)

    p = commands.add_parser('status', help='查看资源状态和活动租约')
    p.add_argument('--state', type=Path, default=default_state_path(ROOT))
    p.set_defaults(handler=cmd_status)


def cmd_refresh(a):
    return refresh(a.state.resolve())


def cmd_add(a):
    return register_node(a.state.resolve(), a.node, a.host, a.gpu_model, a.memory_gb, a.gpu_count, a.lock_mhz)


def cmd_list(a):
    return list_resources(a.state.resolve())


def cmd_watch(a):
    watch(a.state.resolve(), interval=a.interval)
    return {'stopped': True}


def cmd_acquire(a):
    requirements = {key: value for key, value in {
        'node': a.node, 'gpu_model': a.gpu_model, 'memory_gb': a.memory_gb,
        'gpu_count': a.gpu_count, 'lock_mhz': a.lock_mhz,
    }.items() if value is not None}
    return acquire(a.state.resolve(), requirements, owner=a.owner, ttl=a.ttl, freshness=a.freshness)


def cmd_release(a):
    return release(a.state.resolve(), a.lease_id, owner=a.owner)


def cmd_status(a):
    return status(a.state.resolve())
