"""The folders of interrupted test runs are removed by the next run.

pytest marks a run's folder with a `.lock` that names its process, and a run that was killed leaves the
lock, so pytest keeps that folder for three days whatever its size. Here a folder whose process is gone
is removed at the start of the next run.
"""

import re
from pathlib import Path

import psutil
from _pytest.pathlib import rm_rf

_CLOCK_SLACK = 5.0  # seconds between a process's start and the time stamp of its lock, either way


def _is_abandoned(folder: Path) -> bool:
    """True only when the lock names a process that is gone, or whose number another process has now.
    No lock, or one not written yet, is another run starting or pytest's own business: False."""
    lock = folder / ".lock"
    try:
        pid = int(lock.read_text(encoding="ascii"))
        locked_at = lock.stat().st_mtime
    except (OSError, ValueError):
        return False
    try:
        return psutil.Process(pid).create_time() > locked_at + _CLOCK_SLACK
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


def remove_abandoned_runs(own: Path) -> list[str]:
    """Remove the abandoned run folders beside `own`, this run's folder; the names removed. A folder
    given by `--basetemp` has no such neighbours, and nothing beside it is touched."""
    if not (re.fullmatch(r"pytest-\d+", own.name) and own.parent.name.startswith("pytest-of-")):
        return []
    removed = []
    for folder in sorted(own.parent.iterdir()):
        if folder == own or folder.is_symlink() or not re.fullmatch(r"pytest-\d+", folder.name):
            continue
        if _is_abandoned(folder):
            rm_rf(folder)
            if not folder.exists():
                removed.append(folder.name)
    return removed
