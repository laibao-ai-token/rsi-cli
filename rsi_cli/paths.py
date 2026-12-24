import os
from pathlib import Path

checkout = Path(__file__).resolve().parents[2]
default_project = checkout.parent if checkout.name == 'worktrees_rsi' else Path.cwd()
PROJECT = Path(os.environ.get('RSI_PROJECT_ROOT') or default_project).expanduser().resolve()
ROOT = PROJECT / 'worktrees_rsi'
TOOLS = Path('rsi/tools')


def stage_repo(root, stage, name):
    if name == 'rsibox' and (root / TOOLS).is_dir():
        return root / TOOLS / name
    if name != 'rsibox' and (root / 'base' / name).is_dir():
        return root / 'base' / name
    return root / 'feat' / stage / name
