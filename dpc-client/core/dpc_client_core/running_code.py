"""Which code this process runs, and which code a peer says it runs (DPTP 1.26).

`version`, `commit` and `modified` in HELLO and HELLO_ACK show which of two nodes
was not updated. They are the sender's own word: a changed node can send any value,
so nothing is allowed or refused by them (Mike's call, 2026-12-26).
"""

import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from .__version__ import __version__

logger = logging.getLogger(__name__)

# None when the package lies too shallow to be inside a checkout.
_REPO = next(iter(Path(__file__).resolve().parents[3:4]), None)

# What the backend process is made of. Docs, tests and the UI do not change what runs.
_BACKEND_PATHS = (
    "dpc-client/core/dpc_client_core",
    "dpc-client/core/run_service.py",
    "dpc-client/core/pyproject.toml",
    "dpc-client/core/VERSION",
    "dpc-protocol/dpc_protocol",
)

_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,31}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _git(repo: Path, *args: str) -> Optional[str]:
    """The output of a read-only git command in `repo`, or None when it did not succeed."""
    from .dpc_agent.tools.process import run_probe

    # A git hook's GIT_DIR would point the command at another repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = run_probe(
        ["git", "--no-optional-locks", *args], launcher="git_helper", timeout=5,
        cwd=str(repo), env=env, encoding="utf-8", errors="replace",
    )
    return done.stdout if done.returncode == 0 else None


def read_code(repo: Optional[Path]) -> Dict[str, Any]:
    """`version`, and from a git checkout `commit` and `modified` (uncommitted changes
    in the backend's own files). A key that cannot be told is left out."""
    code: Dict[str, Any] = {}
    if _VERSION_RE.fullmatch(__version__) and __version__ != "unknown":
        code["version"] = __version__
    if repo is None:
        return code
    try:
        # A copy installed inside somebody else's checkout must not name that checkout's commit.
        if _git(repo, "ls-files", "--error-unmatch", _BACKEND_PATHS[1]) is None:
            return code
        commit = (_git(repo, "rev-parse", "HEAD") or "").strip()
        if not _COMMIT_RE.fullmatch(commit):
            return code
        code["commit"] = commit
        changes = _git(repo, "status", "--porcelain", "--", *_BACKEND_PATHS)
        if changes is not None:
            code["modified"] = bool(changes.strip())
    except Exception as e:  # noqa: BLE001 - no git, a timeout: the version alone is still true
        logger.debug("Could not read the commit this node runs: %s", e)
    return code


@lru_cache(maxsize=1)
def _read_once() -> Dict[str, Any]:
    return read_code(_REPO)


def running_code() -> Dict[str, Any]:
    """`read_code` of this process, read once: a `git pull` without a restart changes the
    files and not the code that runs. `CoreService.start` makes the first call."""
    return dict(_read_once())


def stated_code(fields: Any) -> Dict[str, Any]:
    """The usable `version`, `commit` and `modified` of a received HELLO payload or
    HELLO_ACK; a value of the wrong shape is dropped, `modified` without a commit too."""
    if not isinstance(fields, dict):
        return {}
    code: Dict[str, Any] = {}
    version, commit, modified = (fields.get(k) for k in ("version", "commit", "modified"))
    if isinstance(version, str) and _VERSION_RE.fullmatch(version) and version != "unknown":
        code["version"] = version
    if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit):
        code["commit"] = commit
        if isinstance(modified, bool):
            code["modified"] = modified
    return code


def code_line(code: Dict[str, Any]) -> str:
    """One log line's worth: `0.32.0 31f552a4 modified`."""
    parts = [code.get("version") or "version not stated", (code.get("commit") or "")[:8],
             "modified" if code.get("modified") else ""]
    return " ".join(p for p in parts if p)
