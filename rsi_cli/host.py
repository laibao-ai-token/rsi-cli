"""Local and SSH shell execution shared by resource and verification."""
import socket
import subprocess


def is_local_node(node):
    if node in ('local', 'localhost', '127.0.0.1'):
        return True
    host = socket.gethostname()
    return node == host or node == host.split('.')[0]


def run_host(node, shell_cmd, timeout=20):
    if is_local_node(node):
        return subprocess.run(['bash', '-lc', shell_cmd], text=True, capture_output=True, timeout=timeout)
    return subprocess.run(
        ['ssh', '-o', 'ConnectTimeout=5', '-o', 'BatchMode=yes', node, shell_cmd],
        text=True, capture_output=True, timeout=timeout,
    )
