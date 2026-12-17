"""Adds backend subfolders to sys.path and exposes canonical repo/data paths."""
import os
from pathlib import Path
import sys

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = Path(_BACKEND_DIR)
REPO_ROOT = BACKEND_DIR.parent
DEFAULT_DB_PATH = REPO_ROOT / 'data' / 'ktale.db'

_SUBFOLDERS = ['epub', 'txt', 'glossary', 'quality', 'language', 'utils', 'tests']

for _folder in _SUBFOLDERS:
    _path = os.path.join(_BACKEND_DIR, _folder)
    if _path not in sys.path:
        sys.path.insert(0, _path)


def resolve_repo_path(raw_path: str | os.PathLike) -> Path:
    """Resolve a relative path against REPO_ROOT so CWD never splits paths."""
    path = Path(raw_path)
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.resolve()
