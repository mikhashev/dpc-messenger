"""
DPC Agent — Git Tools.

Provides git operations for the embedded agent:
- Status checking
- Diff viewing
- Commit operations (within sandbox only)

All git operations are restricted to the agent's sandbox directory.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from .registry import ToolEntry, ToolContext
from .process import run_supervised, timeout_details

# Conventional commits: type(optional-scope): description
# Types: feat fix docs style refactor perf test chore build ci revert
_CONVENTIONAL_COMMIT_RE = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|chore|build|ci|revert)"
    r"(\([^)]+\))?"
    r"!?:"
    r" .+",
    re.IGNORECASE,
)

log = logging.getLogger(__name__)


def _run_git(ctx: ToolContext, args: List[str], cwd: Optional[str] = None) -> Dict[str, Any]:
    """
    Run a git command and return result.

    Args:
        ctx: Tool context
        args: Git command arguments
        cwd: Working directory (defaults to agent_root)

    Returns:
        Dict with success, output, and error fields
    """
    import os
    from pathlib import Path

    work_dir = Path(cwd) if cwd else ctx.agent_root

    # If path is relative, join with agent_root before resolving
    if cwd and not work_dir.is_absolute():
        work_dir = ctx.agent_root / work_dir

    # Ensure working directory is within sandbox
    try:
        resolved = work_dir.resolve()
        if not str(resolved).startswith(str(ctx.agent_root.resolve())):
            return {
                "success": False,
                "error": f"Sandbox violation: '{cwd}' is outside agent directory",
            }
    except Exception as e:
        return {"success": False, "error": f"Invalid path: {e}"}

    try:
        # `subprocess.run(timeout=...)` was here, and on Windows that call is
        # the defect: on TimeoutExpired it kills the direct child only, then
        # calls communicate() again with NO timeout. git detaches `gc --auto`,
        # a credential helper and LFS, all holding the inherited pipe, so EOF
        # never arrives. run_supervised kills the tree, bounds the drain, and
        # applies the memory ceiling this path never had.
        result = run_supervised(
            ["git"] + args,
            launcher="git_tool(sandbox)",
            cwd=str(work_dir),
            timeout=30,
        )

        if result.exceeded_mb:
            # Without this the caller sees a non-zero exit and an empty stderr:
            # the tree was killed under it, and nothing said so.
            return {"success": False,
                    "error": f"Git and everything it started reached {result.exceeded_mb} MB, "
                             f"over the {result.ceiling_mb} MB ceiling - {result.killed}"}
        if result.timed_out:
            return {"success": False,
                    "error": "\n".join([f"Git command timed out (30s) - {result.killed}.",
                                        *timeout_details(result, tool="git_tool")])}

        return {
            "success": result.returncode == 0,
            "output": result.stdout.strip() if result.stdout else "",
            "error": result.stderr.strip() if result.stderr else None,
            "return_code": result.returncode,
        }

    except FileNotFoundError:
        return {"success": False, "error": "Git not found. Please install git."}
    except Exception as e:
        return {"success": False, "error": f"Git error: {e}"}


def _run_git_external(repo_path: str, args: List[str], timeout: int = 30) -> Dict[str, Any]:
    """
    Run a read-only git command in an external (non-sandbox) repository.

    Security requirements:
    - repo_path must be an absolute path (rejects relative paths and traversal)
    - repo_path must exist and contain a .git directory
    - Only called from read-only tools (git_log, git_diff, git_branch, git_checkout)

    Args:
        repo_path: Absolute path to the external git repository
        args: Git command arguments

    Returns:
        Dict with success, output, and error fields
    """
    from pathlib import Path

    p = Path(repo_path)

    if not p.is_absolute():
        return {"success": False, "error": f"repo_path must be an absolute path, got: {repo_path!r}"}

    try:
        resolved = p.resolve()
    except Exception as e:
        return {"success": False, "error": f"Invalid repo_path: {e}"}

    if not resolved.exists():
        return {"success": False, "error": f"Path does not exist: {resolved}"}

    if not (resolved / ".git").exists():
        return {"success": False, "error": f"Not a git repository (no .git found): {resolved}"}

    try:
        # Same reason as the sandbox variant above; this is the one git_push
        # runs on, where a credential prompt is not hypothetical.
        result = run_supervised(
            ["git"] + args,
            launcher="git_tool(external)",
            cwd=str(resolved),
            timeout=timeout,
        )
        if result.exceeded_mb:
            # Without this the caller sees a non-zero exit and an empty stderr:
            # the tree was killed under it, and nothing said so.
            return {"success": False,
                    "error": f"Git and everything it started reached {result.exceeded_mb} MB, "
                             f"over the {result.ceiling_mb} MB ceiling - {result.killed}"}
        if result.timed_out:
            return {"success": False,
                    "error": "\n".join([f"Git command timed out ({timeout}s) - {result.killed}.",
                                        *timeout_details(result, tool="git_tool")])}
        return {
            "success": result.returncode == 0,
            "output": result.stdout.strip() if result.stdout else "",
            "error": result.stderr.strip() if result.stderr else None,
            "return_code": result.returncode,
        }
    except FileNotFoundError:
        return {"success": False, "error": "Git not found. Please install git."}
    except Exception as e:
        return {"success": False, "error": f"Git error: {e}"}


def _option_refusal(**named) -> Optional[str]:
    """The refusal of a path, ref, file or name that starts with `-`, else None.

    Git reads such a word as an option: `path="--all"` made git_log show every branch's
    history past the closed-layer check, which judged it as a file name, and `--output=`
    writes a file. A pathspec also goes after `--`; a ref, a remote or a tag name has no
    such slot, so the word is refused outright."""
    for label, value in named.items():
        for word in ([value] if isinstance(value, str) else (value or [])):
            if isinstance(word, str) and word.startswith("-"):
                return (f"⚠️ Not run: {label} {word!r} starts with '-', which git reads as an "
                        f"option, not a name.")
    return None


def _closed_git_read(ctx: ToolContext, path: str, repo_path: Optional[str],
                     whole_repo: bool = False) -> Optional[str]:
    """The refusal of a git read this turn may not make (ADR-048), else None.

    An external repository is an extended path. In the agent's own repository a
    read of the whole tree (status, or diff/log of the root) shows the agent's
    memory, so a turn that is not the owner's reads only a path its file tools
    may open.
    """
    from pathlib import Path
    from .core import _not_owner, closed_to_this_turn, note_non_owner_open
    open_groups = getattr(ctx, "open_groups", None)
    if repo_path is not None and open_groups is not None:
        # Every turn, the owner's too (ADR-056 Decision 7): a repository in or above a
        # closed group's knowledge folder shows it in its log and diffs (Anti's review).
        from ..group_knowledge import holds_closed_group_knowledge
        repo = Path(repo_path).expanduser().resolve()
        reason = closed_to_this_turn(ctx, repo)
        if not reason and holds_closed_group_knowledge(repo, open_groups, above_home=True):
            reason = (f"{repo} holds the group knowledge of a group this turn may not read")
        if reason:
            return f"⚠️ Access denied: {reason}"
    if _not_owner(ctx) is None:
        return None
    if repo_path is not None:
        reason = closed_to_this_turn(ctx, Path(repo_path).expanduser().resolve())
        return f"⚠️ Access denied: {reason}" if reason else None
    root = ctx.agent_root.resolve()
    target = (ctx.agent_root / (path or ".")).resolve()
    if whole_repo or target == root:
        return ("⚠️ Access denied: this turn is not the owner's; the agent directory's git "
                "history as a whole spans its private memory. Name a work folder instead.")
    reason = closed_to_this_turn(ctx, target)
    if reason:
        return f"⚠️ Access denied: {reason}"
    note_non_owner_open(ctx, target, "read the git history of")
    return None


def _repo_of(target, root):
    """The repository a sandbox path belongs to: the nearest folder below the agent
    root that holds .git, else the agent root's own repository."""
    for folder in (target, *target.parents):
        if folder == root:
            return root
        if (folder / ".git").exists():
            return folder
    return root  # outside the root: _run_git refuses it anyway


def _closed_git_write(ctx: ToolContext, path: str, repo_path: Optional[str],
                      init: bool = False) -> Optional[str]:
    """The refusal of a git write this turn may not make (ADR-048), else None.

    A write in the agent's own repository (add, commit, checkout, reset, merge) moves
    the whole tree, memory included, so a turn that is not the owner's writes only in
    a repository of its own below the root that the file gate opens to it. An
    external repository is an extended path.
    """
    from pathlib import Path
    from .core import _not_owner, closed_to_this_turn, note_non_owner_open
    if repo_path is not None:
        # ADR-056 Decision 7, every turn: a repository in a group's knowledge folder, or
        # one above it in the DPC home, would write into it; agents never do.
        from ..group_knowledge import holds_group_knowledge, in_group_knowledge
        repo = Path(repo_path).expanduser().resolve()
        if in_group_knowledge(repo) or holds_group_knowledge(repo):
            return ("⚠️ Access denied: a git write there reaches a group's knowledge folder, "
                    "which agents never write (a group commit is made by a vote).")
    if _not_owner(ctx) is None:
        return None
    if repo_path is not None:
        reason = closed_to_this_turn(ctx, Path(repo_path).expanduser().resolve())
        return f"⚠️ Access denied: {reason}" if reason else None
    root = ctx.agent_root.resolve()
    target = (ctx.agent_root / (path or ".")).resolve()
    repo = target if init else _repo_of(target, root)
    if repo == root:
        return ("⚠️ Access denied: this turn is not the owner's; a git write in the agent "
                "directory's own repository moves its private memory too.")
    reason = closed_to_this_turn(ctx, repo)
    if reason:
        return f"⚠️ Access denied: {reason}"
    note_non_owner_open(ctx, repo, "wrote with git in")
    return None


def git_status(ctx: ToolContext, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Check git status of a directory.

    Args:
        ctx: Tool context
        path: Directory path (relative to agent root)
        repo_path: Optional absolute path to an external git repository.
                   When provided, runs git status there instead of the agent sandbox.

    Returns:
        Git status output
    """
    refusal = _closed_git_read(ctx, path, repo_path, whole_repo=True)
    if refusal:
        return refusal
    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=False)
        result = _run_git_external(repo_path, ["status", "--short", "--branch"])
    else:
        result = _run_git(ctx, ["status", "--short", "--branch"], cwd=path)

    if not result["success"]:
        return f"⚠️ Git status failed: {result.get('error', 'Unknown error')}"

    output = result["output"]
    if not output:
        return "Working directory clean"

    location = repo_path if repo_path is not None else "agent sandbox"
    return f"Git status [{location}]:\n{output}"


def git_diff(ctx: ToolContext, path: str = ".", staged: bool = False, repo_path: Optional[str] = None) -> str:
    """
    View git diff.

    Args:
        ctx: Tool context
        path: Directory or file path (relative, within repo)
        staged: Show staged changes
        repo_path: Optional absolute path to an external git repository.
                   When provided, runs git diff there instead of the agent sandbox.

    Returns:
        Git diff output
    """
    refusal = _option_refusal(path=path) or _closed_git_read(ctx, path, repo_path)
    if refusal:
        return refusal
    args = ["diff"]
    if staged:
        args.append("--staged")
    args += ["--", path]

    if repo_path is not None:
        result = _run_git_external(repo_path, args)
    else:
        result = _run_git(ctx, args)

    if not result["success"]:
        return f"⚠️ Git diff failed: {result.get('error', 'Unknown error')}"

    output = result["output"]
    if not output:
        return "No changes"

    # Truncate large diffs
    if len(output) > 5000:
        output = output[:5000] + f"\n... (truncated, {len(output)} total chars)"

    return f"Git diff:\n{output}"


def git_log(ctx: ToolContext, path: str = ".", count: int = 10, repo_path: Optional[str] = None, branch: Optional[str] = None) -> str:
    """
    View git log.

    Args:
        ctx: Tool context
        path: File or directory path to filter history (relative, within repo)
        count: Number of commits to show
        repo_path: Optional absolute path to an external git repository.
                   When provided, queries history there instead of the agent sandbox.
        branch: Optional branch (or any ref) to query. Reads the current branch when omitted.

    Returns:
        Git log output with full commit subjects and bodies
    """
    refusal = (_option_refusal(path=path, branch=branch)
               or _closed_git_read(ctx, path, repo_path))
    if refusal:
        return refusal
    args = ["log", f"-{count}", "--format=%C(yellow)%h%C(reset) %C(cyan)%D%C(reset)%n%s%n%b"]
    if branch:
        args.append(branch)
    args += ["--", path]

    if repo_path is not None:
        result = _run_git_external(repo_path, args)
    else:
        result = _run_git(ctx, args)

    if not result["success"]:
        return f"⚠️ Git log failed: {result.get('error', 'Unknown error')}"

    output = result["output"]
    if not output:
        return "No commits found"

    location = repo_path if repo_path is not None else "agent sandbox"
    ref = branch or "current branch"
    return f"Git log ({count} most recent, {ref}) [{location}]:\n{output}"


def git_add(ctx: ToolContext, files: List[str], path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Stage files for commit.

    Args:
        ctx: Tool context
        files: List of file paths to stage
        path: Repository root
        repo_path: Optional absolute path to an external git repository.

    Returns:
        Result message
    """
    if not files:
        return "⚠️ No files specified"

    refusal = _option_refusal(file=files) or _closed_git_write(ctx, path, repo_path)
    if refusal:
        return refusal
    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=True)
        result = _run_git_external(repo_path, ["add", "--"] + files)
    else:
        result = _run_git(ctx, ["add", "--"] + files, cwd=path)

    if not result["success"]:
        return f"⚠️ Git add failed: {result.get('error', 'Unknown error')}"

    return f"Staged {len(files)} file(s)"


def git_commit(ctx: ToolContext, message: str, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Create a git commit.

    Message MUST follow Conventional Commits: type(optional-scope): description
    Valid types: feat, fix, docs, style, refactor, perf, test, chore, build, ci, revert
    Examples:
        "feat(knowledge): add TurboQuant complexity analysis"
        "chore(identity): refine core values after security audit"
        "refactor: consolidate knowledge files by topic"
        "fix: correct outdated GPU model in device context"

    Args:
        ctx: Tool context
        message: Conventional Commits message (type(scope): description)
        path: Repository root
        repo_path: Optional absolute path to an external git repository.

    Returns:
        Result message
    """
    if not message:
        return "⚠️ Commit message required"

    if not _CONVENTIONAL_COMMIT_RE.match(message):
        return (
            "⚠️ Commit message must follow Conventional Commits format: type(scope): description\n"
            "Valid types: feat, fix, docs, style, refactor, perf, test, chore, build, ci, revert\n"
            f"Got: {message!r}"
        )

    refusal = _closed_git_write(ctx, path, repo_path)
    if refusal:
        return refusal

    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=True)
        result = _run_git_external(repo_path, ["commit", "-m", message])
    else:
        result = _run_git(ctx, ["commit", "-m", message], cwd=path)

    if not result["success"]:
        error = result.get("error", "") or ""
        if "nothing to commit" in error.lower():
            return "Nothing to commit (working directory clean)"
        return f"⚠️ Git commit failed: {error}"

    return f"Committed: {result['output']}"


def git_branch(ctx: ToolContext, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    List git branches.

    Args:
        ctx: Tool context
        path: Repository root (used only for sandbox mode)
        repo_path: Optional absolute path to an external git repository.
                   When provided, lists branches there instead of the agent sandbox.

    Returns:
        Branch list
    """
    refusal = _closed_git_read(ctx, path, repo_path)
    if refusal:
        return refusal
    if repo_path is not None:
        result = _run_git_external(repo_path, ["branch", "-a"])
    else:
        result = _run_git(ctx, ["branch", "-a"], cwd=path)

    if not result["success"]:
        return f"⚠️ Git branch failed: {result.get('error', 'Unknown error')}"

    output = result["output"]
    if not output:
        return "No branches found"

    return f"Git branches:\n{output}"


def git_init(ctx: ToolContext, path: str = ".") -> str:
    """
    Initialize a git repository.

    Args:
        ctx: Tool context
        path: Directory to initialize

    Returns:
        Result message
    """
    refusal = _closed_git_write(ctx, path, None, init=True)
    if refusal:
        return refusal
    result = _run_git(ctx, ["init"], cwd=path)

    if not result["success"]:
        return f"⚠️ Git init failed: {result.get('error', 'Unknown error')}"

    return f"Initialized git repository in {path}"


def git_checkout(ctx: ToolContext, branch: str, create: bool = False, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Switch to a branch, or create and switch to a new branch.

    Args:
        ctx: Tool context
        branch: Branch name to switch to
        create: If True, create the branch before switching (-b flag)
        path: Repository root (used only for sandbox mode)
        repo_path: Optional absolute path to an external git repository.
                   When provided, switches branches there instead of the agent sandbox.
                   Note: create=True is not allowed for external repos.

    Returns:
        Result message
    """
    if repo_path is not None and create:
        return "⚠️ Cannot create new branches in external repositories (create=True not allowed with repo_path)"

    refusal = _option_refusal(branch=branch) or _closed_git_write(ctx, path, repo_path)
    if refusal:
        return refusal

    args = ["checkout"]
    if create:
        args.append("-b")
    args.append(branch)

    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=True)  # as its siblings do (Anti #127)
        result = _run_git_external(repo_path, args)
    else:
        result = _run_git(ctx, args, cwd=path)

    if not result["success"]:
        return f"⚠️ Git checkout failed: {result.get('error', 'Unknown error')}"

    return result["output"] or f"Switched to branch '{branch}'"


def git_merge(ctx: ToolContext, branch: str, no_ff: bool = False, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Merge a branch into the current branch.

    Args:
        ctx: Tool context
        branch: Branch name to merge
        no_ff: Use --no-ff to always create a merge commit
        path: Repository root
        repo_path: Optional absolute path to an external git repository.

    Returns:
        Result message (includes conflict details if merge failed)
    """
    refusal = _option_refusal(branch=branch) or _closed_git_write(ctx, path, repo_path)
    if refusal:
        return refusal
    args = ["merge"]
    if no_ff:
        args.append("--no-ff")
    args.append(branch)

    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=True)
        result = _run_git_external(repo_path, args)
    else:
        result = _run_git(ctx, args, cwd=path)

    if not result["success"]:
        output = result.get("output", "") or ""
        error = result.get("error", "") or ""
        if "CONFLICT" in output or "conflict" in error.lower():
            return (
                f"⚠️ Merge conflicts detected:\n{output}\n"
                "Resolve conflicts manually, then git_add the files and git_commit."
            )
        return f"⚠️ Git merge failed: {error}"

    return result["output"] or f"Merged branch '{branch}'"


def git_tag(ctx: ToolContext, name: str, message: Optional[str] = None, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Create a git tag on the current commit.

    Args:
        ctx: Tool context
        name: Tag name (e.g. 'milestone-v1', 'before-cleanup-20260327')
        message: If provided, creates an annotated tag with this message
        path: Repository root
        repo_path: Optional absolute path to an external git repository.

    Returns:
        Result message
    """
    refusal = _option_refusal(name=name) or _closed_git_write(ctx, path, repo_path)
    if refusal:
        return refusal
    if message:
        args = ["tag", "-a", name, "-m", message]
    else:
        args = ["tag", name]

    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=True)
        result = _run_git_external(repo_path, args)
    else:
        result = _run_git(ctx, args, cwd=path)

    if not result["success"]:
        return f"⚠️ Git tag failed: {result.get('error', 'Unknown error')}"

    return f"Created tag '{name}'"


def git_reset(
    ctx: ToolContext,
    ref: str = "HEAD",
    hard: bool = False,
    files: Optional[List[str]] = None,
    path: str = ".",
) -> str:
    """
    Reset files or commits.

    Modes (in order of safety):
    - files provided: restore specific files from ref (safe, no history change)
    - hard=False (default): soft reset — moves HEAD, keeps working tree intact
    - hard=True: hard reset — moves HEAD AND discards working tree changes

    Args:
        ctx: Tool context
        ref: Commit ref to reset to (default: HEAD)
        hard: If True, perform a hard reset (destructive — use with care)
        files: If provided, restore only these specific files from ref
        path: Repository root

    Returns:
        Result message
    """
    refusal = _option_refusal(ref=ref) or _closed_git_write(ctx, path, None)
    if refusal:
        return refusal
    if files:
        # Restore specific files only — safest option
        args = ["checkout", ref, "--"] + files
        result = _run_git(ctx, args, cwd=path)
        if not result["success"]:
            return f"⚠️ Git reset (file restore) failed: {result.get('error', 'Unknown error')}"
        return f"Restored {len(files)} file(s) from {ref}"

    if hard:
        args = ["reset", "--hard", ref]
    else:
        args = ["reset", ref]

    result = _run_git(ctx, args, cwd=path)

    if not result["success"]:
        return f"⚠️ Git reset failed: {result.get('error', 'Unknown error')}"

    return result["output"] or f"Reset to {ref}"


def git_snapshot(ctx: ToolContext, path: str = ".", repo_path: Optional[str] = None) -> str:
    """
    Quick snapshot: stage all changes and commit with a UTC timestamp message.

    Commit message format: 'snapshot: 2026-03-27T14:30:00Z'

    Use this before experiments, restructuring, or any time you want a
    quick save point without thinking about a commit message.

    Args:
        ctx: Tool context
        path: Repository root
        repo_path: Optional absolute path to an external git repository.

    Returns:
        Commit hash and message, or 'nothing to commit' if no changes
    """
    import datetime as _dt

    refusal = _closed_git_write(ctx, path, repo_path)
    if refusal:
        return refusal
    timestamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    message = f"snapshot: {timestamp}"

    if repo_path is not None:
        ctx.validate_extended_path(repo_path, require_write=True)
        add_result = _run_git_external(repo_path, ["add", "-A"])
        commit_result = _run_git_external(repo_path, ["commit", "-m", message]) if add_result["success"] else add_result
    else:
        add_result = _run_git(ctx, ["add", "-A"], cwd=path)
        commit_result = _run_git(ctx, ["commit", "-m", message], cwd=path) if add_result["success"] else add_result

    if not add_result["success"]:
        return f"⚠️ Failed to stage files: {add_result.get('error', 'Unknown error')}"

    if not commit_result["success"]:
        combined = (commit_result.get("output") or "") + (commit_result.get("error") or "")
        if "nothing to commit" in combined.lower():
            return "Nothing to commit (working directory clean)"
        return f"⚠️ Snapshot commit failed: {commit_result.get('error', 'Unknown error')}"

    return f"Snapshot created: {message}\n{commit_result['output']}"


def git_push(ctx: ToolContext, repo_path: str, remote: str = "origin", branch: Optional[str] = None) -> str:
    """
    Push local commits to a remote repository.

    Args:
        ctx: Tool context
        repo_path: Absolute path to the git repository to push from.
        remote: Remote name (default: origin)
        branch: Branch to push (default: current branch)

    Returns:
        Result message
    """
    refusal = (_option_refusal(remote=remote, branch=branch)
               or _closed_git_write(ctx, ".", repo_path))
    if refusal:
        return refusal
    ctx.validate_extended_path(repo_path, require_write=True)

    args = ["push", remote]
    if branch:
        args.append(branch)

    result = _run_git_external(repo_path, args, timeout=55)

    if not result["success"]:
        error = result.get("error", "") or ""
        return f"⚠️ Git push failed: {error}"

    output = result.get("output", "") or result.get("error", "") or ""
    return f"Pushed to {remote}" + (f"/{branch}" if branch else "") + (f"\n{output}" if output else "")


def get_tools() -> List[ToolEntry]:
    """Export git tools for registry."""
    _REPO_PATH_DESC = (
        "Absolute path to an external git repository "
        "(e.g. 'C:\\\\Users\\\\mike\\\\Documents\\\\dpc-messenger'). "
        "When provided, operates there instead of the agent sandbox."
    )
    return [
        # --- Tier 1: read-only (default_enabled=True) ---
        ToolEntry(
            name="git_status",
            schema={
                "name": "git_status",
                "description": (
                    "Check git status (read-only). Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to inspect an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory path (relative to agent root)",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": []
                }
            },
            handler=git_status,
            timeout_sec=30,
            default_enabled=True,
        ),

        ToolEntry(
            name="git_diff",
            schema={
                "name": "git_diff",
                "description": (
                    "View git diff of changes (read-only). Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to inspect an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory or file path (relative, within repo)",
                            "default": "."
                        },
                        "staged": {
                            "type": "boolean",
                            "description": "Show staged changes instead of unstaged",
                            "default": False
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": []
                }
            },
            handler=git_diff,
            timeout_sec=30,
            default_enabled=True,
        ),

        ToolEntry(
            name="git_log",
            schema={
                "name": "git_log",
                "description": (
                    "View git commit history with full subject and body (read-only). "
                    "Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to inspect an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "File or directory path to filter history (relative, within repo)",
                            "default": "."
                        },
                        "count": {
                            "type": "integer",
                            "description": "Number of commits to show",
                            "default": 10,
                            "minimum": 1,
                            "maximum": 50
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        },
                        "branch": {
                            "type": "string",
                            "description": (
                                "Branch or ref to query (e.g. 'main', 'refactor/grand', 'HEAD~5'). "
                                "Reads the currently checked-out branch when omitted."
                            )
                        }
                    },
                    "required": []
                }
            },
            handler=git_log,
            timeout_sec=30,
            default_enabled=True,
        ),

        ToolEntry(
            name="git_branch",
            schema={
                "name": "git_branch",
                "description": (
                    "List git branches (read-only). Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to inspect an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Repository root (used only for sandbox mode)",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": []
                }
            },
            handler=git_branch,
            timeout_sec=30,
            default_enabled=True,
        ),

        # --- Tier 3: write operations (default_enabled=False) ---
        ToolEntry(
            name="git_add",
            schema={
                "name": "git_add",
                "description": (
                    "Stage files for commit. Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to stage in an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of file paths to stage"
                        },
                        "path": {
                            "type": "string",
                            "description": "Repository root",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": ["files"]
                }
            },
            handler=git_add,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_commit",
            schema={
                "name": "git_commit",
                "description": (
                    "Create a git commit. Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to commit in an external repository. "
                    "REQUIRED: message must follow Conventional Commits — "
                    "type(optional-scope): description."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": (
                                "Conventional Commits message: type(optional-scope): description. "
                                "Write a meaningful description — you own this commit message."
                            )
                        },
                        "path": {
                            "type": "string",
                            "description": "Repository root",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": ["message"]
                }
            },
            handler=git_commit,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_init",
            schema={
                "name": "git_init",
                "description": "Initialize a git repository within the agent sandbox",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory to initialize",
                            "default": "."
                        }
                    },
                    "required": []
                }
            },
            handler=git_init,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_checkout",
            schema={
                "name": "git_checkout",
                "description": (
                    "Switch to a branch. Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to switch branches in an external repository. "
                    "Note: create=True is not allowed with repo_path."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "branch": {
                            "type": "string",
                            "description": "Branch name to switch to (e.g. 'main', 'refactor/grand')"
                        },
                        "create": {
                            "type": "boolean",
                            "description": "Create the branch before switching (git checkout -b). Not allowed with repo_path.",
                            "default": False
                        },
                        "path": {
                            "type": "string",
                            "description": "Repository root (used only for sandbox mode)",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": ["branch"]
                }
            },
            handler=git_checkout,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_merge",
            schema={
                "name": "git_merge",
                "description": (
                    "Merge a branch into the current branch. Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to merge in an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "branch": {
                            "type": "string",
                            "description": "Branch name to merge into current branch"
                        },
                        "no_ff": {
                            "type": "boolean",
                            "description": "Always create a merge commit (--no-ff), preserving branch history",
                            "default": False
                        },
                        "path": {
                            "type": "string",
                            "description": "Repository root",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": ["branch"]
                }
            },
            handler=git_merge,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_tag",
            schema={
                "name": "git_tag",
                "description": (
                    "Create a git tag on the current commit. Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) to tag in an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Tag name (e.g. 'milestone-security-audit', 'before-cleanup-20260327')"
                        },
                        "message": {
                            "type": "string",
                            "description": "Optional message for an annotated tag"
                        },
                        "path": {
                            "type": "string",
                            "description": "Repository root",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": ["name"]
                }
            },
            handler=git_tag,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_reset",
            schema={
                "name": "git_reset",
                "description": (
                    "Reset files or commits within the agent sandbox (sandbox-only). "
                    "Safest with 'files' (restores specific files). "
                    "hard=True discards all uncommitted changes — use with care."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "string",
                            "description": "Commit ref to reset to (default: HEAD)",
                            "default": "HEAD"
                        },
                        "hard": {
                            "type": "boolean",
                            "description": "Perform a hard reset, discarding working tree changes (destructive)",
                            "default": False
                        },
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "If provided, restore only these files from ref (safest option)"
                        },
                        "path": {
                            "type": "string",
                            "description": "Repository root",
                            "default": "."
                        }
                    },
                    "required": []
                }
            },
            handler=git_reset,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_snapshot",
            schema={
                "name": "git_snapshot",
                "description": (
                    "Quick save: stage all changes and commit with a UTC timestamp message. "
                    "Defaults to agent sandbox. "
                    "Provide repo_path (absolute path) for an external repository."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Repository root",
                            "default": "."
                        },
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        }
                    },
                    "required": []
                }
            },
            handler=git_snapshot,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="git_push",
            schema={
                "name": "git_push",
                "description": (
                    "Push local commits to a remote repository (e.g. GitHub). "
                    "Requires repo_path — pushing from sandbox is not supported."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "repo_path": {
                            "type": "string",
                            "description": _REPO_PATH_DESC,
                        },
                        "remote": {
                            "type": "string",
                            "description": "Remote name (default: origin)",
                            "default": "origin"
                        },
                        "branch": {
                            "type": "string",
                            "description": "Branch to push (default: current branch)"
                        }
                    },
                    "required": ["repo_path"]
                }
            },
            handler=git_push,
            timeout_sec=60,
            default_enabled=False,
        ),
    ]


# ---------------------------------------------------------------------------
# ADR-053: every git write asks the owner when someone else asked for the turn
# ---------------------------------------------------------------------------

def _git_write_approval(verb: str, init: bool = False):
    """The approval_check of a git write: what `_closed_git_write` refuses is refused before
    any card (ADR-053 2.7, the same gate the tool applies); otherwise the card names the
    repository, resolved, and the rest of the call."""
    def check(ctx: ToolContext, args: Dict[str, Any]):
        import json
        from pathlib import Path
        from ..owner_approval import Ask, Refuse, clip
        path = args.get("path") or "."
        repo_path = args.get("repo_path")
        refusal = _closed_git_write(ctx, path, None if init else repo_path, init=init)
        if refusal:
            return Refuse(refusal)
        try:
            where = (Path(repo_path).expanduser().resolve() if repo_path
                     else (ctx.agent_root / path).resolve())
        except (OSError, ValueError):
            where = repo_path or path
        rest = {k: v for k, v in args.items() if k not in ("path", "repo_path") and v is not None}
        shown = f"git {verb} in {where}"
        if rest:
            shown += ": " + json.dumps(rest, ensure_ascii=False, default=str, sort_keys=True)
        return Ask(clip(shown))
    return check


_get_git_tools_unflagged = get_tools


def get_tools() -> List[ToolEntry]:  # noqa: F811 (the flags of ADR-053 on the list above)
    """Export git tools for registry, with every write flagged (ADR-053 2.5)."""
    from .registry import mark_owner_approval
    return mark_owner_approval(_get_git_tools_unflagged(), {
        "git_add": _git_write_approval("add"),
        "git_commit": _git_write_approval("commit"),
        "git_init": _git_write_approval("init", init=True),
        "git_checkout": _git_write_approval("checkout"),
        "git_merge": _git_write_approval("merge"),
        "git_tag": _git_write_approval("tag"),
        "git_reset": _git_write_approval("reset"),
        "git_snapshot": _git_write_approval("snapshot"),
        "git_push": _git_write_approval("push"),
    })
