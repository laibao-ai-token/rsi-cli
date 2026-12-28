"""One CLI for ticketing, isolated workspace preparation and verification."""
import argparse
from importlib import import_module
import json
import subprocess
import sys

COMMANDS = {
    'issue': '.issue.commands',
    'workspace': '.workspace.commands',
    'verify': '.verification.commands',
    'resource': '.resource.commands',
}


def parser(group=None):
    root = argparse.ArgumentParser(prog='rsi', description='RSI：工单、工作区、验证与资源池。支持 --json。')
    groups = root.add_subparsers(dest='group', required=True)
    # Keep full help for top-level usage, load only the selected group otherwise.
    modules = [COMMANDS[group]] if group in COMMANDS else COMMANDS.values()
    for module in modules:
        import_module(module, __package__).register(groups)
    return root


def display(data, machine):
    if machine:
        return json.dumps(data, ensure_ascii=False, allow_nan=False)
    if isinstance(data, str):
        return data.rstrip()
    if isinstance(data, list) and data and isinstance(data[0], dict) and '标题' in data[0]:
        return '\n'.join(f"{d['工单编号']}\t{','.join(d['状态'] or [])}\t{d['负责人'] or '-'}\t{d['标题']}" for d in data)
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    machine = '--json' in argv
    if machine:
        argv.remove('--json')
    cmd = parser(argv[0] if argv else None)
    a = cmd.parse_args(argv)
    try:
        if hasattr(a, 'handler'):
            result = a.handler(a)
        else:
            from .issue.commands import run
            result = run(a)
        if getattr(a, 'action', None) == 'template' and a.list and not machine:
            result = chr(10).join(f"{k:16} {v['name']}" for k, v in result.items())
        print(display(result, machine))
        if a.group == 'workspace' and result.get('ok') is False:
            return 1
        return 0
    except (KeyError, ValueError, RuntimeError, OSError, TypeError, subprocess.TimeoutExpired) as exc:
        message = '外部命令超时，请核实远端状态后再重试' if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        print(display({'error': message}, machine), file=sys.stderr)
        return 2
