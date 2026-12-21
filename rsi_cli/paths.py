import os
from pathlib import Path


PROJECT = Path(os.environ.get('RSI_PROJECT_ROOT', Path.cwd())).expanduser().resolve()
ROOT = Path(os.environ.get('RSI_WORKTREES_ROOT', PROJECT / 'worktrees_rsi')).expanduser().resolve()
TOOLS = Path(os.environ.get('RSI_TOOLS_DIR', 'rsi/tools'))


def stage_repo(root, stage, name):
    if name == 'rsibox' and (root / TOOLS).is_dir():
        return root / TOOLS / name
    return root / 'feat' / stage / name
