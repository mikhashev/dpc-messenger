"""
DPC Agent — Core Tools.

Provides essential file and memory operations for the embedded agent:
- File reading/listing (sandboxed to ~/.dpc/agent/)
- Memory management (scratchpad, identity)
- Knowledge base operations
- DPC context integration

All file operations are restricted to the agent's sandbox directory.
"""

from __future__ import annotations

import json
import logging
import stat
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .registry import ToolEntry, ToolContext, agent_display_name, conversation_origin
from ._tool_calls_view import tool_call_lines
from ..run_gate import turn_waits_for
from ...process_registry import SPAWN_ORIGIN, get_registry
from ..memory import _BACKFILL_SKIP
from ..utils import AUTO_COMMIT_GIT_TIMEOUT_SEC, auto_commit_agent_change, clip_text
from ...action_ledger import record_and_log

log = logging.getLogger(__name__)


def _safe_asker_label(ctx: Any) -> Optional[str]:
    try:
        from ..owner_approval import turn_asker
        return turn_asker(ctx).label()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# File Operations (sandboxed)
# ---------------------------------------------------------------------------

def _paginate_content(content: str, path: str, offset: int | None, limit: int | None, fallback_truncate: int) -> str:
    """Apply line-based pagination or fallback truncation to file content."""
    lines = content.splitlines(keepends=True)
    total = len(lines)

    if offset is not None or limit is not None:
        start = offset or 0
        end = start + limit if limit is not None else total
        selected = lines[start:end]
        result = "".join(selected)
        shown_start = start + 1  # 1-based for display
        shown_end = min(end, total)
        return f"[Lines {shown_start}-{shown_end} of {total} total | {path}]\n{result}"

    # No pagination — truncate, and say so where it will be read. The old
    # notice sat after the content, counted characters while the reader
    # counts lines, and named no way to continue: a reader who took the
    # first page for the whole file got its size right and its extent
    # wrong, then reasoned on a quarter of the document.
    if len(content) > fallback_truncate:
        # Cut on a line boundary, so the offset offered below resumes exactly
        # where this page stops. A character cut lands mid-line and the
        # advertised offset would skip its remainder.
        shown = 0
        size = 0
        for line in lines:
            if size + len(line) > fallback_truncate:
                break
            size += len(line)
            shown += 1
        head = "".join(lines[:shown])
        return (
            f"[Lines 1-{shown} of {total} | truncated at {size} "
            f"of {len(content)} chars | continue: offset={shown}]\n{head}"
        )
    return content


def _dpc_home() -> Path:
    """$DPC_HOME, else ~/.dpc: the home the shared-knowledge read gate and
    get_dpc_context both resolve (2026-09-18: one answer, not two)."""
    from dpc_protocol.paths import dpc_home
    return dpc_home()


# ---------------------------------------------------------------------------
# Who may open what (ADR-048; Mike's call, 2026-11-08, review by Zcode, Johnny, Ark)
# ---------------------------------------------------------------------------
#
# A separate check, not part of validate_extended_path: run_shell's path gate calls
# that one, and run_shell stays as it is (Mike, 2026-11-08: a separate story).

# Inside the agent root, closed on a turn that may not see L5.
_L5_DIRS = frozenset({"memory", "knowledge"})
# Stores that mix every layer (the word index holds EXT and L6 text, the logs and
# task results quote whatever a turn read): closed on every turn that is not the owner's.
# transcripts/ (transcribe_audio_file writes there) and output/ hold what a turn produced
# from whatever it read: closed the same way (Zcode's review of ADR-053).
_MIXED_DIRS = frozenset({"state", "logs", "task_results", "transcripts", "output"})
_MIXED_PREFIXES = ("knowledge_graph", "config.json")


def turn_audience(ctx: ToolContext) -> Optional[tuple]:
    """(turn class, open layers) of this call's turn, or None for a bare context.

    DpcAgent.process sets both on every turn. A context that carries a source but no
    class is classed by the source alone; one with neither is a test or a probe
    (agent._extended_path_allowed) and is not gated here.
    """
    from ..agent import DEFAULT_LAYER_AUDIENCE, open_layers, turn_class
    cls = getattr(ctx, "turn_class", None)
    layers = getattr(ctx, "open_layers", None)
    if cls is not None and layers is not None:
        return cls, frozenset(layers)
    source = getattr(ctx, "message_source", None)
    if cls is None and source is None:
        return None
    cls = cls or turn_class(source)
    return cls, (frozenset(layers) if layers is not None
                 else open_layers(cls, DEFAULT_LAYER_AUDIENCE))


def _not_owner(ctx: ToolContext) -> Optional[tuple]:
    """turn_audience, but None also when the turn is the owner's (nothing to gate)."""
    from ..agent import OWNER_TURN
    audience = turn_audience(ctx)
    if audience is None or audience[0] == OWNER_TURN:
        return None
    return audience


# The folder of each chat in the agent's sandbox (ADR-049 Decision 4): named by the chat's
# conversation_id, the id resolve_store_dir is keyed by, never its slug, so a renamed group
# keeps one folder.
CHATS_DIR = "chats"


def chat_folder(ctx: ToolContext) -> Optional[Path]:
    """This turn's chat folder in the sandbox, `chats/<conversation_id>/`, or None when
    the turn names no chat or its id is not safe as a folder name. Never creates it."""
    from dpc_client_core import conversation_paths
    conv = getattr(ctx, "conversation_id", None)
    if not isinstance(conv, str) or not conv or not conversation_paths.is_safe_conversation_id(conv):
        return None
    return ctx.agent_root / CHATS_DIR / conv


def _in_own_chat_folder(ctx: ToolContext, rel_parts: tuple) -> bool:
    """Is this path inside this turn's own chat folder? Case is ignored where the file
    system ignores it (os.path.normcase), and only there."""
    import os
    conv = getattr(ctx, "conversation_id", None)
    return (isinstance(conv, str) and bool(conv) and len(rel_parts) >= 2
            and os.path.normcase(rel_parts[0]) == os.path.normcase(CHATS_DIR)
            and os.path.normcase(rel_parts[1]) == os.path.normcase(conv)
            and chat_folder(ctx) is not None)


def _current_tool_results(ctx: ToolContext, rel_parts: tuple) -> bool:
    """Is this path the current turn's own tool-output directory (loop.TOOL_OUTPUT_DIR)?"""
    turn = getattr(ctx, "tool_output_turn", None)
    return bool(turn) and rel_parts[:3] == ("state", "tool_results", turn)


def closed_to_this_turn(ctx: ToolContext, resolved: Path) -> Optional[str]:
    """Why this turn may not open `resolved`, in one line, or None when it may.

    Strangers (telegram, discord, no source): nothing in the agent root but this
    turn's own tool results, no extended path, no shared knowledge. A group with
    another node: in the agent root only this turn's tool results and, when L5 is
    marked shared, the agent's memory (ADR-048 Amendment 1: work folders held copies
    of private files); extended paths and shared knowledge as their marks say. Owner and
    own-node turns: nothing is closed here. A group's knowledge folder (ADR-056) is
    open only to a turn that may read that group, whatever its class.
    """
    group_reason = _group_knowledge_closed(ctx, resolved)
    if group_reason is not None:
        return group_reason or None
    audience = _not_owner(ctx)
    if audience is None:
        return None
    from ..agent import STRANGER_TURN
    cls, layers = audience
    root = ctx.agent_root.resolve()
    try:
        rel_parts = resolved.relative_to(root).parts
    except ValueError:
        rel_parts = None
    if rel_parts is not None:
        shown = "/".join(rel_parts) or "the agent directory"
        if _current_tool_results(ctx, rel_parts):
            return None
        if cls == STRANGER_TURN:
            return (f"this turn is not the owner's; {shown} is inside the agent's own "
                    f"directory, which only the owner's turns open")
        if _in_own_chat_folder(ctx, rel_parts):
            # What the agent makes for this chat stays here (ADR-049 Decision 4).
            return None
        top = (rel_parts[0] if rel_parts else "").lower()  # Windows paths ignore case
        if top in _L5_DIRS:
            if "L5" in layers:
                return None
            return f"this turn is not the owner's; {shown} is in the agent's private memory"
        if top in _MIXED_DIRS or top.startswith(_MIXED_PREFIXES):
            return (f"this turn is not the owner's; {shown} is one of the agent's stores "
                    f"that mix private memory with the rest")
        own = chat_folder(ctx)
        hint = (f"; this chat's own folder is {CHATS_DIR}/{own.name}/" if own is not None else "")
        return (f"this turn is not the owner's; {shown} is in the agent's own directory, "
                f"which a group with another node does not open (its files are the "
                f"owner's work){hint}")
    try:
        resolved.relative_to((_dpc_home() / "knowledge").resolve())
        in_shared = True
    except ValueError:
        in_shared = False
    if in_shared:
        if "L6" in layers:
            return None
        return f"this turn is not the owner's; {resolved} is shared knowledge, not open to it"
    if "EXT" in layers:
        return None
    return f"this turn is not the owner's; {resolved} is an extended path, private to the owner"


def _group_knowledge_closed(ctx: ToolContext, resolved: Path) -> Optional[str]:
    """For a path in a group's knowledge folder: "" when this turn may read it, the
    refusal when not. None for any other path, or a bare context (no turn computed its
    open groups), left to the rules below."""
    open_groups = getattr(ctx, "open_groups", None)
    if open_groups is None:
        return None
    from ..group_knowledge import in_group_knowledge, readable_group_file
    try:
        if not in_group_knowledge(resolved):
            return None
        if readable_group_file(resolved, open_groups):
            return ""
    except OSError:
        pass
    return (f"{resolved} is the group knowledge of a group this turn may not read "
            f"(only its own group's, or on the owner's turns the groups that list this agent)")


def note_non_owner_open(ctx: ToolContext, resolved: Path, how: str = "opened") -> None:
    """INFO for a work file a non-owner turn opens in the agent root, without content.

    A week of these decides an allow-list (Johnny's review, 2026-11-08)."""
    if _not_owner(ctx) is None:
        return
    try:
        rel = resolved.relative_to(ctx.agent_root.resolve())
    except ValueError:
        return
    if _current_tool_results(ctx, rel.parts):
        return
    log.info("non-owner turn %s %s (agent %s, %s)", how, rel.as_posix() or ".",
             ctx.agent_root.name, getattr(ctx, "message_source", None))


def owner_setting_reason(resolved: Path) -> Optional[str]:
    """Why an agent may not change this file on any turn, or None (ADR-049, Zcode #120):
    the firewall's rules and a chat's settings.json, which holds the chat's audience
    mark. Only the owner sets those; the owner's own turn does not change that, since
    the turn is the agent's, not the owner's hand."""
    try:
        home = _dpc_home().resolve()
        target = resolved.resolve()
    except (OSError, ValueError):
        return None
    import os
    import sys

    def fold(p: Path) -> str:
        # macOS volumes ignore case too, and normcase leaves it there (Anti #127).
        text = os.path.normcase(str(p))
        return text.casefold() if sys.platform in ("darwin", "win32") else text

    def same(a: Path, b: Path) -> bool:
        return fold(a) == fold(b)
    if same(target, home / "privacy_rules.json"):
        return f"{target} holds the firewall's rules, which only the owner changes"
    if (fold(Path(target.name)) == fold(Path("settings.json"))
            and same(target.parent.parent, home / "conversations")):
        return (f"{target} holds a chat's settings, its audience mark among them, which only "
                f"the owner changes")
    return None


def _second_name_reason(resolved: Path) -> Optional[str]:
    """Why a write may not go to this file: it has another name somewhere (a hard link),
    which the resolved path cannot see; through one, a chat folder rewrote the firewall's
    rules (Zcode #128). None for a new file, one with one name, and a folder: on Linux and
    macOS every folder counts its `.` and each subfolder's `..` as names."""
    try:
        st = resolved.stat()
    except (OSError, ValueError):
        return None
    if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
        links = st.st_nlink
        return (f"{resolved} has {links} names (a hard link), and a file with another name is "
                f"not written through this one")
    return None


def gate_path(ctx: ToolContext, resolved: Path, how: str = "opened",
              shown: Optional[str] = None) -> Path:
    """`resolved` if this turn may open it (noting a non-owner open), else PermissionError.

    `shown`: the path as the agent gave it. The refusal names that instead of `resolved`,
    so a relative chat-file path (ToolContext.sandbox_or_chat_file) does not come back as
    the absolute one, with the machine's user name in it; the log keeps the real target."""
    reason = closed_to_this_turn(ctx, resolved)
    if not reason and how in ("wrote", "deleted"):
        reason = owner_setting_reason(resolved) or _second_name_reason(resolved)
    if reason:
        agent_id = getattr(getattr(ctx, "agent_root", None), "name", None) or "unknown"
        record_and_log(
            log,
            level=logging.WARNING,
            who=agent_id,
            surface="firewall",
            action="path_gate",
            target=str(resolved),
            correlation_id=getattr(ctx, "current_task_id", None) or None,
            outcome="denied",
            agent_id=agent_id,
            asker=_safe_asker_label(ctx),
            reason=reason[:200],
            meta={
                "how": how,
                "message_source": getattr(ctx, "message_source", None),
                "conversation_id": getattr(ctx, "conversation_id", None) or None,
            },
        )
        if shown is not None:
            reason = reason.replace(str(resolved), shown)
        err = PermissionError(reason)
        setattr(err, "_action_recorded", True)
        raise err
    note_non_owner_open(ctx, resolved, how)
    return resolved


def l5_closed_refusal(ctx: ToolContext, what: str) -> Optional[str]:
    """The one-line refusal of a memory write on a turn that may not see L5, else None."""
    audience = _not_owner(ctx)
    if audience is None or "L5" in audience[1]:
        return None
    return (f"⚠️ Not written: this turn is not the owner's, and {what} is the agent's "
            f"private memory; it is written only on the owner's turns.")


def _is_shared_knowledge_read(ctx: ToolContext, path: str) -> bool:
    """Is this a read of the shared human knowledge layer the agent already indexes?

    L6 lives at $DPC_HOME/knowledge, outside every agent sandbox, and is admitted to
    an agent's index by can_agent_access_context('knowledge') — not by the extended
    path list. So an agent can hold a document in its index, be offered it by Active
    Recall, and then be refused the read, purely because the directory was never added
    to a second, unrelated list. Honour the same permission that put it there.

    Which is the whole justification, and it bounds the gate: the indexer takes the
    top-level `.md` files of that directory and nothing else, so a file deeper in the
    tree or of another type was never offered and this rule was never about it. It
    used to admit any file at any depth — wider than its own reason, and quietly, since
    the two sets happen to coincide today (measured 2026-08-02: 301 files, all `.md`,
    no subdirectories). A refusal here is logged rather than silent, because the day
    the sets stop coinciding is the day someone needs to know which rule to change.

    Reads only. Write access to the shared layer stays where it was.
    """
    if not ctx.firewall:
        return False
    knowledge_dir = (_dpc_home() / "knowledge").resolve()
    try:
        resolved = Path(path).expanduser().resolve()
        resolved.relative_to(knowledge_dir)
    except (ValueError, OSError):
        return False
    if resolved.parent != knowledge_dir or resolved.suffix.lower() != ".md":
        log.info("shared knowledge read refused: %s is under the shared layer but is not "
                 "what the indexer admits (top-level .md)", resolved)
        return False
    profile = getattr(getattr(ctx, "_agent", None), "_firewall_profile", None)
    return bool(ctx.firewall.can_agent_access_context("knowledge", profile_name=profile))


def _resolve_file_path(ctx: ToolContext, path: str, require_write: bool = False) -> Path:
    """Resolve path to a file: relative → sandbox, absolute → firewall-checked extended path.

    Then the audience gate (closed_to_this_turn): what the gates above admit, a turn
    that is not the owner's may still not open."""
    import os
    how = "wrote" if require_write else "opened"
    shown = None if os.path.isabs(path) else path
    return gate_path(ctx, _resolve_file_path_ungated(ctx, path, require_write), how, shown)


def shown_path(ctx: ToolContext, given: str, resolved: Path) -> str:
    """The path a tool's answer names: as given when a relative path opened a chat's file
    under the DPC home (ToolContext.sandbox_or_chat_file), so the answer does not hand the
    absolute path, with the machine's user name, to the prompt; else the resolved one."""
    import os
    from ..utils import is_path_in_sandbox
    if not os.path.isabs(given) and not is_path_in_sandbox(resolved, ctx.agent_root):
        return given
    return str(resolved)


def glued_chat_file(ctx: ToolContext, path: str) -> Optional[str]:
    """The marker's `conversations/<chat>/files/...` inside an absolute path a model built
    from it, or None.

    The marker says to pass that path as written; a model still glues its own folder in
    front of it, and the file was "not found" (Forge, 2026-12-11 and 12-12). Such a path is
    read as its tail, through sandbox_or_chat_file and its gate. None when the path is
    relative, lies outside the agent's folder, has no such tail, or exists as given.

    Either separator: on Linux and macOS a backslash is an ordinary file-name character, so
    `<agent folder>\\conversations\\...` is one long name beside the folder, not a path in it;
    the tail is looked for again with the backslashes read as separators (the tail still
    goes through the chat-file gate, so nothing outside the agent's chats opens this way)."""
    import os
    from .registry import names_chat_files
    if not os.path.isabs(path):
        return None
    given = Path(path).expanduser()
    if given.exists():
        return None
    root = Path(ctx.agent_root)
    for spelling in dict.fromkeys((path, path.replace("\\", "/"))):
        try:
            tail = Path(spelling).expanduser().relative_to(root).as_posix()
        except ValueError:
            continue
        return tail if names_chat_files(tail) else None
    return None


def chat_file_hint(path: str) -> str:
    """A sentence for a "not found" answer on a path that names a chat's files, else ""."""
    from .registry import CHAT_FILES_ROOT, _relative_parts
    if CHAT_FILES_ROOT not in _relative_parts(path):
        return ""
    return (f". A file sent into a chat opens by the path its history marker gives, "
            f"`{CHAT_FILES_ROOT}/<chat folder>/files/...`, passed exactly as written: "
            f"relative, with no folder in front of it")


def _resolve_file_path_ungated(ctx: ToolContext, path: str, require_write: bool = False) -> Path:
    import os
    if not require_write:
        tail = glued_chat_file(ctx, path)
        if tail is not None:
            return ctx.sandbox_or_chat_file(tail)
    if os.path.isabs(path):
        if not require_write and _is_shared_knowledge_read(ctx, path):
            return Path(path).expanduser().resolve()
        # ADR-056 Decision 7: a group's knowledge file opens by Decision 4, with no
        # extended path; the write refusal is in validate_extended_path.
        if not require_write:
            from .archive import reads_group_knowledge
            resolved = Path(path).expanduser().resolve()
            if reads_group_knowledge(ctx, resolved):
                return resolved
        # Check extended path access gates (S31) — per-agent profile aware (S110 fix)
        if ctx.firewall:
            profile = getattr(getattr(ctx, "_agent", None), "_firewall_profile", None)
            if require_write and not ctx.firewall.get_extended_write_enabled(profile):
                raise PermissionError("Extended path write access is disabled. Enable it in Agent Permissions → Extended Paths.")
            if not require_write and not ctx.firewall.get_extended_read_enabled(profile):
                raise PermissionError("Extended path read access is disabled. Enable it in Agent Permissions → Extended Paths.")
        return ctx.validate_extended_path(path, require_write=require_write)
    if require_write:
        from .registry import CHAT_FILES_ROOT, names_chat_files
        if names_chat_files(path):
            # Reads of that spelling go to the chat (sandbox_or_chat_file); a write there
            # would only make a sandbox copy that later reads take for the chat's file.
            raise PermissionError(
                f"path '{path}' names a chat's files under {CHAT_FILES_ROOT}/, which agents "
                f"only read; write it elsewhere in the agent directory")
        return ctx.repo_path(path)
    # A marker's `conversations/<chat>/files/...` opens as written (Mike's call, 2026-12-11).
    return ctx.sandbox_or_chat_file(path)


# What read_file refuses: binary documents, containers and images come back as
# UTF-8-with-replacement garbage (measured 2026-09-29: .docx/.epub 37-44% U+FFFD, no
# Cyrillic word surviving). .fb2 and .rtf are text on disk but belong to the document
# route (read_document), so they are refused by suffix only.
_PDF_KIND = "a PDF/DjVu document"
_OFFICE_KIND = "an office/ebook document"
_IMAGE_KIND = "an image"
_ARCHIVE_KIND = "an archive"

UNREADABLE_SUFFIXES: Dict[str, str] = {
    **{s: _PDF_KIND for s in (".pdf", ".djvu", ".djv")},
    **{s: _OFFICE_KIND for s in (
        ".epub", ".fb2", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
        ".odt", ".ods", ".odp", ".rtf")},
    **{s: _IMAGE_KIND for s in (
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff")},
    **{s: _ARCHIVE_KIND for s in (".zip", ".7z", ".rar", ".gz")},
}

# Leading bytes; the check reads 16 bytes, so a renamed file is caught too.
_SIGNATURES: tuple = (
    (b"%PDF", _PDF_KIND),
    (b"AT&TFORM", _PDF_KIND),
    (b"PK\x03\x04", _OFFICE_KIND),  # docx/pptx/xlsx/epub/odt; a plain zip lands here too
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", _OFFICE_KIND),  # OLE: doc/xls/ppt
    (b"\x89PNG", _IMAGE_KIND),
    (b"\xff\xd8\xff", _IMAGE_KIND),
    (b"GIF8", _IMAGE_KIND),
    (b"7z\xbc\xaf\x27\x1c", _ARCHIVE_KIND),
    (b"Rar!", _ARCHIVE_KIND),
    (b"\x1f\x8b", _ARCHIVE_KIND),
)


def _unreadable_kind(file_path: Path) -> Optional[str]:
    """Kind of binary this file is, by suffix then by its first 16 bytes; None for text."""
    kind = UNREADABLE_SUFFIXES.get(file_path.suffix.lower())
    if kind:
        return kind
    with open(file_path, "rb") as fh:
        head = fh.read(16)
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return _IMAGE_KIND
    for magic, found in _SIGNATURES:
        if head.startswith(magic):
            return found
    return None


def _refuse_unreadable(file_path: Path, path: str) -> Optional[str]:
    """The refusal text for a binary file, or None. Starts with the warning prefix the
    agent loop reads as an error (loop.py)."""
    kind = _unreadable_kind(file_path)
    if kind is None:
        return None
    head = f"⚠️ '{path}' is {kind}; read_file reads text files only."
    if kind == _PDF_KIND:
        return f"{head} Use read_document."
    if kind == _IMAGE_KIND:
        return f"{head} Use describe_image."
    if kind == _ARCHIVE_KIND:
        return f"{head} Archives are not read."
    return f"{head} read_document does not support this format yet (PDF and DjVu only)."


def _read_text_decoding_bom(file_path: Path) -> str:
    """Text of a file, honouring a byte-order mark: UTF-16/UTF-32 are decoded, a UTF-8 BOM is dropped.

    Without a BOM the bytes are UTF-8 as before. Decoding happens before pagination,
    so offset/limit count lines of the decoded text, never bytes.
    """
    raw = file_path.read_bytes()
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        codec = "utf-32"
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = "utf-16"
    elif raw.startswith(b"\xef\xbb\xbf"):
        codec = "utf-8-sig"
    else:
        codec = "utf-8"
    return raw.decode(codec, errors="replace")


def read_file(ctx: ToolContext, path: str, offset: int | None = None, limit: int | None = None) -> str:
    """
    Read a file. Relative paths resolve to sandbox, absolute paths
    are checked against firewall (sandbox_extensions).

    Args:
        ctx: Tool context
        path: Relative path (sandbox) or absolute path (firewall-checked)
        offset: Start line (0-based). If provided, enables pagination.
        limit: Number of lines to return. Used with offset for pagination.

    Returns:
        File contents (paginated or full with truncation)
    """
    try:
        file_path = _resolve_file_path(ctx, path)

        if not file_path.exists():
            return f"⚠️ File not found: {path}{chat_file_hint(path)}"

        if not file_path.is_file():
            return f"⚠️ Not a file: {path}"

        refusal = _refuse_unreadable(file_path, path)
        if refusal:
            return refusal

        content = _read_text_decoding_bom(file_path)
        _record_knowledge_read(ctx, file_path)
        import os
        truncate_limit = 100000 if os.path.isabs(path) else 50000
        return _paginate_content(content, path, offset, limit, fallback_truncate=truncate_limit)

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Error reading file: {e}"


def _record_knowledge_read(ctx: ToolContext, file_path: Path) -> None:
    """Credit a read to the document that was read.

    The access registry only covers the agent's own knowledge directory — the shared
    and external layers have no _meta.json to write to, and they are ranked by the
    recall counter instead. Bookkeeping must never be the reason a read fails, so a
    problem here is logged and swallowed: the content is already in hand.
    """
    knowledge_dir = ctx.agent_root / "knowledge"
    try:
        if file_path.parent.resolve() != knowledge_dir.resolve():
            return
        if file_path.name in _BACKFILL_SKIP:
            return
        from ..memory import update_access
        update_access(knowledge_dir, file_path.name)
    except Exception as e:
        log.debug("Could not record read of %s: %s", file_path, e)


# Legacy aliases for backward compatibility
def repo_read(ctx: ToolContext, path: str, offset: int | None = None, limit: int | None = None) -> str:
    return read_file(ctx, path, offset=offset, limit=limit)


# ---------------------------------------------------------------------------
# Walks that stop themselves before the loop gives up on the call
# ---------------------------------------------------------------------------

# The loop abandons a call at its timeout but cannot stop the worker thread, and the model
# then reads "outcome UNKNOWN" (loop.timeout_result_text). A walk with no natural end stops
# itself first and answers with what it saw. The margin covers one directory listing in
# flight and the answer's assembly.
LIST_DIR_TIMEOUT_SEC = 30
LIST_DIR_SHOWN = 200
WALK_MARGIN_MIN_SEC = 5.0
WALK_MARGIN_SHARE = 0.25
_walk_clock = time.monotonic  # one name, so a test can freeze or step it


def walk_time_budget(timeout_sec: float) -> tuple:
    """(seconds this call's walk may take, seconds the call has): the call's deadline as the
    loop set it (approval waits included), or the tool's own timeout outside a loop."""
    from ..owner_approval import call_seconds_left
    left = call_seconds_left()
    if left is None:
        left = float(timeout_sec)
    return max(0.0, left - max(WALK_MARGIN_MIN_SEC, left * WALK_MARGIN_SHARE)), left


class _Walk:
    """os.walk's order (top-down, names sorted) that stops listing once its deadline
    passes, mid-directory included. `cut` tells a stopped walk from a finished one;
    `deadline` may be moved while the walk runs."""

    def __init__(self, top: Path, deadline: float, prune: frozenset = frozenset(),
                 descend: bool = True, sort_key=None):
        self.top, self.deadline, self.prune = top, deadline, prune
        self.descend, self.sort_key, self.cut = descend, sort_key, False

    def past(self) -> bool:
        return _walk_clock() >= self.deadline

    def __iter__(self):
        import os
        stack = [self.top]
        while stack:
            root = stack.pop()
            dirs, links, files = [], set(), []
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if self.past():
                            self.cut = True
                            return
                        try:
                            is_dir = entry.is_dir()
                        except OSError:
                            is_dir = False
                        if not is_dir:
                            files.append(entry.name)
                            continue
                        if entry.name in self.prune:
                            continue
                        dirs.append(entry.name)
                        try:
                            if entry.is_symlink():
                                links.add(entry.name)  # listed, not entered, as os.walk
                        except OSError:
                            pass
            except OSError:
                continue
            dirs.sort(key=self.sort_key)
            files.sort(key=self.sort_key)
            yield Path(root), dirs, files
            if self.descend:
                stack.extend(Path(root) / d for d in reversed(dirs) if d not in links)


def _secs(x: float) -> str:
    """45.0 -> '45', 22.5 -> '22.5': a budget shown as it was set, not rounded."""
    return f"{x:.1f}".removesuffix(".0")


def _seen_per_folder(counts: Dict[str, int], noun: str) -> str:
    """'; <noun> seen per folder: a/ (9), b/ (3), c/ (1)' for the three largest, else ''."""
    if not counts:
        return ""
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    return f"; {noun} seen per folder: " + ", ".join(f"{name}/ ({n})" for name, n in top)


def list_dir(ctx: ToolContext, path: str = ".", recursive: bool = False) -> str:
    """
    List files in a directory. Relative paths list the agent sandbox,
    absolute paths are checked against firewall (sandbox_extensions).

    Args:
        ctx: Tool context
        path: Relative path (sandbox) or absolute path (firewall-checked)
        recursive: List recursively

    Returns:
        Directory listing
    """
    try:
        import os
        if os.path.isabs(path):
            dir_path = ctx.validate_extended_path(path, require_write=False)
            gate_path(ctx, dir_path, "listed")
        else:
            dir_path = ctx.sandbox_or_chat_file(path)
            gate_path(ctx, dir_path, "listed", shown=path)

        if not dir_path.exists():
            return f"⚠️ Directory not found: {path}"
        if not dir_path.is_dir():
            return f"⚠️ Not a directory: {path}"

        items = []
        total = 0
        closed = 0
        per_folder: Dict[str, int] = {}
        # The owner's turn too: a group's knowledge folder is closed to it unless the
        # group is open (ADR-056 Decision 7), and a walk reaches it (Anti's review).
        gated = recursive and (
            _not_owner(ctx) is not None or getattr(ctx, "open_groups", None) is not None)
        budget, _call_secs = walk_time_budget(LIST_DIR_TIMEOUT_SEC)
        started = _walk_clock()
        # Names sort as Path did before: case-blind on Windows.
        walk = _Walk(dir_path, started + budget, descend=recursive, sort_key=os.path.normcase)
        for root, dirnames, filenames in walk:
            names = sorted([(d, True) for d in dirnames] + [(f, False) for f in filenames],
                           key=lambda nd: os.path.normcase(nd[0]))
            for name, is_dir in names:
                if walk.past():
                    walk.cut = True
                    break
                item = root / name
                if gated and closed_to_this_turn(ctx, item):
                    closed += 1  # not even its name: a recursive walk reaches memory/
                    continue
                rel = item.relative_to(dir_path)
                total += 1
                if len(rel.parts) > 1:
                    per_folder[rel.parts[0]] = per_folder.get(rel.parts[0], 0) + 1
                if len(items) >= LIST_DIR_SHOWN:
                    continue  # counted, not shown: no stat for the rest
                shown = str(rel) if recursive else name
                if is_dir:
                    items.append(f"📁 {shown}/")
                else:
                    try:
                        size = item.stat().st_size
                    except OSError:
                        items.append(f"📄 {shown} (size unreadable)")
                        continue
                    items.append(f"📄 {shown} ({size:,} bytes)")
            if walk.cut:
                break

        closed_note = (f"\n\n({closed} entries not listed: this turn is not the owner's)"
                       if closed else "")
        if walk.cut:
            elapsed = _walk_clock() - started
            return ("\n".join(items) + ("\n\n" if items else "")
                    + (f"... (at least {total} items" if total else "... (no items counted in time")
                    + f"; the listing stopped at its {_secs(budget)} s "
                    f"time budget after {elapsed:.1f} s, before the end of the tree — list a "
                    f"subfolder{' or drop recursive' if recursive else ''}"
                    f"{_seen_per_folder(per_folder, 'items')})" + closed_note)
        if not items:
            return f"Directory '{path}' is empty" + closed_note

        return ("\n".join(items) + (f"\n\n... ({total} total items)" if total > LIST_DIR_SHOWN else "")
                + closed_note)

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Error listing directory: {e}"


def write_file(ctx: ToolContext, path: str, content: str) -> str:
    """
    Write a file. Relative paths resolve to sandbox, absolute paths
    are checked against firewall (sandbox_extensions with write access).

    Args:
        ctx: Tool context
        path: Relative path (sandbox) or absolute path (firewall-checked)
        content: Content to write

    Returns:
        Result message
    """
    try:
        import os
        # require_write on a relative path too: the chat-file lookup is for reads only.
        file_path = _resolve_file_path(ctx, path, require_write=True)

        # Size limit for extended paths
        if os.path.isabs(path) and len(content) > 500000:
            return f"⚠️ Content too large ({len(content):,} chars). Maximum is 500,000 chars."

        # Create parent directories if needed
        file_path.parent.mkdir(parents=True, exist_ok=True)

        file_path.write_text(content, encoding="utf-8")

        # Update _meta.json + regenerate smart _index.md for knowledge writes
        if not os.path.isabs(path) and path.startswith("knowledge/") and not path.endswith("_index.md"):
            from ..memory import record_write
            knowledge_dir = ctx.agent_root / "knowledge"
            filename = Path(path).name
            record_write(knowledge_dir, filename, content)
            # Incremental reindex for Active Recall (MEM-3.7)
            try:
                agent = getattr(ctx, '_agent', None)
                provider = getattr(agent, '_embedding_provider', None) if agent else None
                if provider:
                    from ..indexing_pipeline import replace_file_in_index
                    from ..index_writer import write_index
                    from ..index_keys import l5_key
                    index_dir = ctx.agent_root / "state" / "memory_index"
                    if index_dir.exists():
                        # Same key shape as the startup sync, from the same helper, so
                        # the replace below finds the rows that sync wrote.
                        _l5_key = l5_key(file_path, ctx.agent_root / "knowledge")

                        def _add_to_index():
                            # Built inside the writer: a backend made outside it would
                            # have read the index before another mutation wrote it.
                            return replace_file_in_index(
                                ctx.agent_root, file_path, provider, "L5", _l5_key)

                        if write_index(index_dir, _add_to_index):
                            log.info("Incremental reindex: added %s to retrieval backend", file_path.name)
                        else:
                            # The index refused to load, so this document is not in it and
                            # will not be until the next start rebuilds. Said out loud
                            # because the silence is the defect: recall then answers
                            # without it and nothing anywhere reports a gap.
                            log.warning("Incremental reindex skipped for %s — the index would not load",
                                        file_path.name)
            except Exception as e:
                log.warning("Incremental reindex failed for %s: %s", path, e)

        return f"✓ Wrote {len(content):,} chars to {path}"

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Error writing file: {e}"


# Legacy alias
def repo_write(ctx: ToolContext, path: str, content: str) -> str:
    return write_file(ctx, path, content)


def _forget_knowledge_files(ctx: ToolContext, files, path: str) -> None:
    """Drop deleted knowledge files from both index channels and from file_hashes.

    Keyed by l5_key, the name the file was indexed under: a bare-name delete leaves
    the row behind and Active Recall keeps offering a path that no longer exists.
    """
    knowledge_dir = ctx.agent_root / "knowledge"
    index_dir = ctx.agent_root / "state" / "memory_index"
    from ..index_keys import l5_key
    keys = []
    for f in files:
        try:
            f.relative_to(knowledge_dir)
        except ValueError:
            continue
        if f.name != "_index.md":
            keys.append(l5_key(f, knowledge_dir))
    if not keys or not index_dir.exists():
        return
    try:
        from ..index_writer import write_index
        from ..indexing_pipeline import forget_in_index
        write_index(index_dir, lambda: forget_in_index(ctx.agent_root, keys))
        log.info("Removed %d file(s) under %s from retrieval backend", len(keys), path)
    except Exception as e:
        log.warning("Index cleanup failed for %s: %s", path, e)


def repo_delete(ctx: ToolContext, path: str, recursive: bool = False) -> str:
    """
    Delete a file or directory from the agent sandbox.

    Args:
        ctx: Tool context
        path: Path relative to agent root
        recursive: If True, delete directory and all contents

    Returns:
        Result message
    """
    try:
        target = ctx.repo_path(path)
        try:
            gate_path(ctx, target, "deleted")
            if target.is_dir() and _not_owner(ctx) is not None:
                # A folder holding something this turn may not open is not its to delete.
                for f in target.rglob("*"):
                    reason = closed_to_this_turn(ctx, f)
                    if reason:
                        raise PermissionError(reason)
        except PermissionError as e:
            return f"⚠️ Not deleted: {e}"

        if not target.exists():
            return f"⚠️ Not found: {path}"

        if target.is_dir():
            if not recursive:
                return f"⚠️ '{path}' is a directory. Use recursive=true to delete it and all contents."
            import shutil
            files = [f for f in target.rglob("*") if f.is_file()]
            shutil.rmtree(target)
            _forget_knowledge_files(ctx, files, path)
            return f"✓ Deleted directory '{path}' ({len(files)} files)"
        else:
            size = target.stat().st_size
            target.unlink()
            _forget_knowledge_files(ctx, [target], path)
            return f"✓ Deleted '{path}' ({size} bytes)"

    except PermissionError as e:
        return f"⚠️ Sandbox violation: {e}"
    except Exception as e:
        return f"⚠️ Error deleting: {e}"


# ---------------------------------------------------------------------------
# Memory Tools
# ---------------------------------------------------------------------------

def update_scratchpad(ctx: ToolContext, content: str, mode: str = "append") -> str:
    """
    Update the agent's scratchpad (working memory).

    Args:
        ctx: Tool context
        content: Content to add/update
        mode: Update mode - 'append', 'prepend', 'replace', 'deduplicate'
              - append: Add content to end
              - prepend: Add content to beginning
              - replace: Replace entire scratchpad
              - deduplicate: Remove duplicate lines/paragraphs without adding content

    Returns:
        Result message
    """
    refusal = l5_closed_refusal(ctx, "the scratchpad")
    if refusal:
        return refusal
    try:
        scratchpad_path = ctx.memory_path("scratchpad.md")

        if mode == "replace":
            new_content = content
        elif mode == "append":
            existing = ""
            if scratchpad_path.exists():
                existing = scratchpad_path.read_text(encoding="utf-8")
            new_content = existing + "\n\n" + content if existing.strip() else content
        elif mode == "prepend":
            existing = ""
            if scratchpad_path.exists():
                existing = scratchpad_path.read_text(encoding="utf-8")
            new_content = content + "\n\n" + existing if existing.strip() else content
        elif mode == "deduplicate":
            existing = ""
            if scratchpad_path.exists():
                existing = scratchpad_path.read_text(encoding="utf-8")
            # Remove duplicate paragraphs (blocks separated by blank lines)
            paragraphs = existing.split("\n\n")
            seen = set()
            unique_paragraphs = []
            duplicates_removed = 0
            for para in paragraphs:
                para_normalized = para.strip().lower()
                if para_normalized and para_normalized not in seen:
                    seen.add(para_normalized)
                    unique_paragraphs.append(para)
                elif para_normalized:
                    duplicates_removed += 1
            new_content = "\n\n".join(unique_paragraphs)
            if duplicates_removed > 0:
                log.info(f"Scratchpad deduplication removed {duplicates_removed} duplicate paragraphs")
        else:
            return f"⚠️ Unknown mode: {mode}. Use 'append', 'prepend', 'replace', or 'deduplicate'"

        scratchpad_path.parent.mkdir(parents=True, exist_ok=True)
        scratchpad_path.write_text(new_content.strip(), encoding="utf-8")

        msg = f"✓ Updated scratchpad ({mode} mode, {len(new_content)} total chars)"
        if mode == "deduplicate" and duplicates_removed > 0:
            msg += f", removed {duplicates_removed} duplicate(s)"

        return msg

    except Exception as e:
        return f"⚠️ Error updating scratchpad: {e}"


# The identity file as git sees it, relative to the agent sandbox (= `ctx.memory_path("identity.md")`).
IDENTITY_REL_PATH = "memory/identity.md"

# deduplicate_identity refuses to write when it would remove more than this share of the
# file: a duplicate is a small part of it, a larger cut means the ranges are wrong.
DEDUPLICATE_MAX_REMOVED_SHARE = 0.5

# An identity tool writes, then commits (two git calls); its timeout must outlast both,
# or the agent is told "timed out" about a write that still happens and retries it.
IDENTITY_TOOL_TIMEOUT_SEC = 2 * AUTO_COMMIT_GIT_TIMEOUT_SEC + 15


def _split_identity_content(content: str) -> tuple:
    """`content` for an identity section, as (body, stripped headings, inner heading).

    The tool writes the `## <section>` header itself and a section ends at the next
    `## ` line, so a `## ` line of the content's own would double the header on the
    first write and split the section on the next. Leading ones are dropped; one that
    comes after text is returned as `inner` (the caller refuses).
    """
    lines = content.split("\n")
    stripped = []
    while True:
        first = next((i for i, line in enumerate(lines) if line.strip()), None)
        if first is None or not lines[first].lstrip().startswith("## "):
            break
        stripped.append(lines[first].lstrip()[3:].strip())
        del lines[:first + 1]
    inner = next((line.strip() for line in lines if line.startswith("## ")), None)
    return ("\n".join(lines).strip("\n") if stripped else content), stripped, inner


def deduplicate_identity(ctx: ToolContext) -> str:
    """
    Remove duplicate sections from the agent's identity file.

    This tool scans the identity.md file for duplicate section headers
    and removes all but the first occurrence of each section.

    Args:
        ctx: Tool context

    Returns:
        Summary of duplicates removed
    """
    refusal = l5_closed_refusal(ctx, "the identity")
    if refusal:
        return refusal
    try:
        identity_path = ctx.memory_path("identity.md")

        if not identity_path.exists():
            return "⚠️ Identity file does not exist"

        existing = identity_path.read_text(encoding="utf-8")
        original_len = len(existing)
        lines = existing.split("\n")

        # Every range is measured on the original lines, before anything is deleted:
        # a deletion moves the lines after it, and ranges taken after it would point
        # at other text (the lessons block of 21,667 chars went that way, 2026-11-10).
        starts = [i for i, line in enumerate(lines) if line.startswith("## ")]
        ends = starts[1:] + [len(lines)]
        groups: Dict[str, List[tuple]] = {}  # normalized_name -> [(start, end, header), ...]
        for start, end in zip(starts, ends):
            header = lines[start][3:].strip()
            groups.setdefault(header.lower(), []).append((start, end, header))

        duplicates = {k: v for k, v in groups.items() if len(v) > 1}

        if not duplicates:
            return "✓ No duplicate sections found in identity"

        def has_body(rng):
            return any(line.strip() for line in lines[rng[0] + 1:rng[1]])

        # Keep the first copy that carries text (the first one when none does); the
        # rest go. Copies are never merged.
        doomed = []
        sections_cleaned = []
        for occurrences in duplicates.values():
            keep = next((rng for rng in occurrences if has_body(rng)), occurrences[0])
            doomed.extend((s_, e_) for s_, e_, _h in occurrences if s_ != keep[0])
            sections_cleaned.append(keep[2])

        removed_chars = sum(len("\n".join(lines[s_:e_])) + 1 for s_, e_ in doomed)
        if existing and removed_chars / len(existing) > DEDUPLICATE_MAX_REMOVED_SHARE:
            return (
                f"⚠️ Not deduplicated: this would remove {removed_chars} of {original_len} chars "
                f"({removed_chars * 100 // len(existing)}%), more than the "
                f"{int(DEDUPLICATE_MAX_REMOVED_SHARE * 100)}% a duplicate clean-up may take, so nothing was "
                f"written. Rewrite the sections with update_identity, one call per section."
            )

        # Delete from the last range to the first, in one pass over the original lines.
        total_removed = 0
        for start, end in sorted(doomed, reverse=True):
            del lines[start:end]
            total_removed += 1

        # Update timestamp (replace old, don't accumulate)
        for i, line in enumerate(lines):
            if line.strip() == "## Last Updated":
                while i + 1 < len(lines) and lines[i + 1].strip() and not lines[i + 1].startswith("##"):
                    del lines[i + 1]
                lines.insert(i + 1, datetime.now(timezone.utc).isoformat())
                break

        new_content = "\n".join(lines)
        identity_path.write_text(new_content, encoding="utf-8")

        # So a bad clean-up can be rolled back (best-effort, this file only).
        auto_commit_agent_change(ctx.agent_root, "chore(identity): deduplicate sections",
                                 paths=[IDENTITY_REL_PATH])

        return f"✓ Deduplicated identity: removed {total_removed} duplicate section(s) from: {', '.join(sections_cleaned)}\nSize reduced: {original_len} → {len(new_content)} chars ({original_len - len(new_content)} chars saved)"

    except Exception as e:
        return f"⚠️ Error deduplicating identity: {e}"


def update_identity(
    ctx: ToolContext,
    section: str,
    content: str,
    mode: str = "replace",
    commit_message: Optional[str] = None,
) -> str:
    """
    Update a section of the agent's identity file.

    Args:
        ctx: Tool context
        section: Section name (e.g., 'values', 'goals', 'beliefs')
        content: Section content
        mode: Update mode - 'replace' (default), 'append', 'merge', 'deduplicate'
              - replace: Replace the first matching section, remove duplicates
              - append: Add content to existing section (removes duplicates first)
              - merge: Combine content with existing section (removes duplicates first)
              - deduplicate: Just remove duplicate sections without adding content
        commit_message: Conventional commit message for this change
            (e.g. 'chore(identity): refine core values after security audit').
            Defaults to 'chore(identity): update {section}'.

    Returns:
        Result message
    """
    refusal = l5_closed_refusal(ctx, "the identity")
    if refusal:
        return refusal
    try:
        identity_path = ctx.memory_path("identity.md")

        content, stripped_headings, inner_heading = _split_identity_content(content)
        if inner_heading is not None:
            return (
                f"⚠️ Not written: the content has a section heading of its own ('{inner_heading}'). "
                f"Content must not carry `## ` lines; call update_identity once per section, "
                f"with the section name in `section`."
            )
        heading_note = ""
        if stripped_headings:
            if mode != "deduplicate" and not content.strip():
                return (
                    f"⚠️ Not written: the content was only a heading ('{stripped_headings[0]}'). "
                    f"The tool writes `## {section.title()}` itself; send the text for the section."
                )
            heading_note = f" (dropped the content's own heading: {', '.join(repr(h) for h in stripped_headings)}"
            if any(h.strip().lower() != section.strip().lower() for h in stripped_headings):
                heading_note += f"; it differs from section '{section}', which is the one written"
            heading_note += ")"

        if not identity_path.exists():
            # Create initial identity
            initial_content = f"""# Agent Identity

This file tracks the agent's self-understanding and evolving identity.

## Last Updated
{datetime.now(timezone.utc).isoformat()}

## {section.title()}
{content}
"""
            identity_path.parent.mkdir(parents=True, exist_ok=True)
            identity_path.write_text(initial_content, encoding="utf-8")
            return f"✓ Created identity with {section} section{heading_note}"

        existing = identity_path.read_text(encoding="utf-8")
        lines = existing.split("\n")

        # Normalize section name for matching (case-insensitive)
        section_normalized = section.strip().lower()
        section_header = f"## {section.title()}"

        # Find ALL occurrences of the section (for deduplication)
        section_occurrences = []
        for i, line in enumerate(lines):
            # Match section headers case-insensitively
            if line.strip().lower().startswith("## ") and line.strip().lower()[3:] == section_normalized:
                section_occurrences.append(i)

        # Find section boundaries for each occurrence
        def get_section_bounds(start_idx):
            """Get start and end line indices for a section."""
            end_idx = len(lines)
            for i in range(start_idx + 1, len(lines)):
                if lines[i].startswith("## "):
                    end_idx = i
                    break
            return start_idx, end_idx

        # Remove duplicate sections (keep first occurrence)
        duplicates_removed = 0
        if len(section_occurrences) > 1:
            # Remove duplicates from end to start to preserve indices
            for dup_start in reversed(section_occurrences[1:]):
                _, dup_end = get_section_bounds(dup_start)
                del lines[dup_start:dup_end]
                duplicates_removed += 1

            # Recalculate first section bounds after deletions
            section_occurrences = [section_occurrences[0]]  # Keep only first

        # Now handle the content update
        if section_occurrences:
            # Section exists - update it
            section_start = section_occurrences[0]
            _, section_end = get_section_bounds(section_start)
            existing_content = "\n".join(lines[section_start + 1:section_end]).strip()

            if mode == "replace":
                new_section_content = content
            elif mode == "append":
                # Line-level dedup: only append lines not already in section.
                # Prevents duplicates from repeated append calls across sessions.
                # Substring check is fragile (whitespace/newline variance); line-by-line
                # is robust — same approach as merge mode. See S32 fix.
                if existing_content:
                    existing_lines = set(line.strip() for line in existing_content.split("\n") if line.strip())
                    new_lines = [line for line in content.split("\n") if line.strip() and line.strip() not in existing_lines]
                    if new_lines:
                        new_section_content = existing_content + "\n\n" + "\n".join(new_lines)
                    else:
                        new_section_content = existing_content
                else:
                    new_section_content = content
            elif mode == "merge":
                # Merge without duplicating lines that already exist
                existing_lines = set(line.strip() for line in existing_content.split("\n") if line.strip())
                new_lines = [line for line in content.split("\n") if line.strip() and line.strip() not in existing_lines]
                new_section_content = existing_content + "\n" + "\n".join(new_lines) if new_lines else existing_content
            elif mode == "deduplicate":
                new_section_content = existing_content  # Just keep existing, duplicates already removed
            else:
                return f"⚠️ Unknown mode: {mode}. Use 'replace', 'append', 'merge', or 'deduplicate'"

            # Replace section content
            new_lines = lines[:section_start] + [section_header, new_section_content] + lines[section_end:]
        else:
            # Section doesn't exist - add it (unless just deduplicating)
            if mode == "deduplicate":
                new_lines = lines
            else:
                new_lines = lines + ["", section_header, content]

        # Update timestamp (replace old timestamp, don't accumulate)
        timestamp_updated = False
        for i, line in enumerate(new_lines):
            if line.strip() == "## Last Updated":
                # Remove old timestamp line(s) after the header
                while i + 1 < len(new_lines) and new_lines[i + 1].strip() and not new_lines[i + 1].startswith("##"):
                    del new_lines[i + 1]
                new_lines.insert(i + 1, datetime.now(timezone.utc).isoformat())
                timestamp_updated = True
                break

        if not timestamp_updated:
            # Add timestamp section at the beginning after title
            for i, line in enumerate(new_lines):
                if line.startswith("# ") and i == 0:
                    new_lines.insert(i + 2, "")
                    new_lines.insert(i + 3, f"## Last Updated")
                    new_lines.insert(i + 4, datetime.now(timezone.utc).isoformat())
                    break

        new_content = "\n".join(new_lines)
        identity_path.write_text(new_content, encoding="utf-8")

        # Auto-commit identity changes (best-effort)
        msg = commit_message or f"chore(identity): update {section}"
        auto_commit_agent_change(ctx.agent_root, msg, paths=[IDENTITY_REL_PATH])

        msg = f"✓ Updated identity section '{section}'"
        if duplicates_removed > 0:
            msg += f" (removed {duplicates_removed} duplicate(s))"
        msg += heading_note

        return msg

    except Exception as e:
        return f"⚠️ Error updating identity: {e}"


# chat_history with include_tool_calls reads at most this many messages and shows at most this
# many tool calls in all (follow-up 14, Zcode #176): a long session's calls were all printed at
# once. Zcode #184 P4: the caps hold for any `limit` too, a limit above them is lowered to them
# (limit=5000 used to read 5000 messages with all their calls). The newest are kept (the oldest
# from an offset); the output says so.
CHAT_HISTORY_TOOL_CALLS_MESSAGES = 200
CHAT_HISTORY_TOOL_CALLS_TOTAL = 2000


def chat_history(ctx: ToolContext, limit: int = 0, offset: int = -1, include_internals: bool = False,
                 include_tool_calls: bool = False) -> str:
    """
    Read conversation messages (user and assistant turns).

    Use this to review the full conversation, assess context window usage,
    and decide whether to extract knowledge or suggest a session reset.

    Args:
        ctx: Tool context
        limit: Max messages to return. 0 = all messages (default).
        offset: Start position. -1 = from end/newest (default).
                0+ = from start/oldest (e.g. offset=0 returns oldest messages first).
        include_internals: also show the first 500 chars of thinking and raw stream.
        include_tool_calls: also show each assistant message's tool calls (name,
                args, output, round), args and output cut to 300 chars and at most
                20 calls per message, each cut stated. They are the calls of this
                node's agents in this chat: in a group of several of this node's
                agents, one agent sees the others' calls too (Mike's decision: the
                node is the boundary). With include_tool_calls, at most
                CHAT_HISTORY_TOOL_CALLS_MESSAGES messages and
                CHAT_HISTORY_TOOL_CALLS_TOTAL calls whatever `limit` is (a larger
                limit, and 0, are lowered to that), stated in the output.

    Examples:
        chat_history()                    → all messages (full session review)
        chat_history(limit=10)            → last 10 messages (most recent)
        chat_history(limit=1, offset=0)   → first message in session
        chat_history(limit=10, offset=0)  → first 10 messages (oldest)
        chat_history(limit=10, offset=20) → messages 20-29 from start

    Returns:
        Conversation messages with role, sender, timestamp, and content
    """
    if (include_internals or include_tool_calls) and _not_owner(ctx) is not None:
        # Thinking and tool calls stay on this node: a peer's copy of the group record
        # carries neither (service: "the calls are the owner's"), and this turn's answer
        # goes to every member (Anti #69, Mike #77).
        return ("⚠️ Not read: this turn is not the owner's, and the thinking and tool calls "
                "of earlier turns stay on the owner's node. Read the history without "
                "include_internals and include_tool_calls.")
    try:
        limit = int(limit) if limit is not None else 0
        offset = int(offset) if offset is not None else -1

        monitor = getattr(ctx, 'conversation_monitor', None)
        if not monitor:
            return "No conversation monitor available for this session"

        history = monitor.message_history
        if not history:
            return "No conversation history yet"

        if offset >= 0:
            selected = history[offset:offset + limit] if limit > 0 else history[offset:]
        else:
            selected = history[-limit:] if limit > 0 else history

        capped = []
        if include_tool_calls and limit > CHAT_HISTORY_TOOL_CALLS_MESSAGES:
            capped.append(f"limit {limit} lowered to {CHAT_HISTORY_TOOL_CALLS_MESSAGES}: with "
                          f"include_tool_calls, at most {CHAT_HISTORY_TOOL_CALLS_MESSAGES} "
                          f"messages are read")
            limit = CHAT_HISTORY_TOOL_CALLS_MESSAGES
            selected = history[offset:offset + limit] if offset >= 0 else history[-limit:]
        if include_tool_calls and limit <= 0 and len(selected) > CHAT_HISTORY_TOOL_CALLS_MESSAGES:
            dropped = len(selected) - CHAT_HISTORY_TOOL_CALLS_MESSAGES
            if offset >= 0:
                selected = selected[:CHAT_HISTORY_TOOL_CALLS_MESSAGES]
                which = "later"
            else:
                selected = selected[-CHAT_HISTORY_TOOL_CALLS_MESSAGES:]
                which = "older"
            capped.append(f"{dropped} {which} messages not read: with include_tool_calls, at most "
                          f"{CHAT_HISTORY_TOOL_CALLS_MESSAGES} messages are read")
        calls_by_index: Dict[int, List[str]] = {}
        if include_tool_calls:
            budget = CHAT_HISTORY_TOOL_CALLS_TOTAL
            # The newest messages' calls first, unless the read starts from an offset.
            order = range(len(selected)) if offset >= 0 else range(len(selected) - 1, -1, -1)
            withheld = 0
            for i in order:
                lines = tool_call_lines(selected[i])
                shown = sum(1 for line in lines if not line.startswith("  [TOOL] \u2026"))
                if budget is not None and (withheld or shown > budget):
                    withheld += shown
                    continue
                if budget is not None:
                    budget -= shown
                calls_by_index[i] = lines
            if withheld:
                capped.append(f"{withheld} tool calls of {'later' if offset >= 0 else 'older'} "
                              f"messages not shown: with include_tool_calls, at most "
                              f"{CHAT_HISTORY_TOOL_CALLS_TOTAL} tool calls are shown")
        header = f"Conversation ({len(selected)} of {len(history)} total messages)"
        if capped:
            header += f"; {'; '.join(capped)}. Use limit and offset to read the rest"
        output_lines = [header + ":\n"]
        from ..context import answered_marker, records_by_id
        by_id = records_by_id(history)
        for index, msg in enumerate(selected):
            role = msg.get("role", "unknown")
            sender = msg.get("sender_name", role)
            ts = msg.get("timestamp", "")
            content = msg.get("content", "")
            ts_str = f" [{ts[:19]}]" if ts else ""
            answers = answered_marker(msg, by_id)
            output_lines.append(f"{sender}{ts_str}{' ' + answers if answers else ''}: {content}")
            if include_internals:
                thinking = msg.get("thinking")
                streaming_raw = msg.get("streaming_raw")
                if thinking:
                    output_lines.append(f"  [THINKING]: {thinking[:500]}")
                if streaming_raw:
                    output_lines.append(f"  [RAW]: {streaming_raw[:500]}")
            if include_tool_calls:
                output_lines.extend(calls_by_index.get(index, []))

        return "\n".join(output_lines)

    except Exception as e:
        return f"⚠️ Error reading chat history: {e}"


# ---------------------------------------------------------------------------
# Knowledge Tools
# ---------------------------------------------------------------------------

def _memory_search_header(backend, layers, granted, text_ran, vector_ran,
                          vector_skipped, groups=frozenset()) -> str:
    """How many documents in which layers were searched, and which channels ran.

    Counted from the rows of the indexes that ran, through the filters the results
    pass: the layers open on this turn and, for external paths, the grant now; and
    the group knowledge of the groups open to it (ADR-056), counted as `group`."""
    from ..active_recall import (_extended_path_still_allowed, in_open_layers, is_group_row,
                                 layer_of, may_see_row)
    docs: Dict[str, dict] = {}
    listable = False
    for ran, index in ((text_ran, backend.text), (vector_ran, backend.vector)):
        rows = index.source_rows() if ran else None
        if rows is None:
            continue
        listable = True
        for key, metas in rows.items():
            if metas:
                docs.setdefault(key, metas[0])
    order = [layer for layer in ("L5", "L6", "EXT") if layer in layers]
    if groups:
        order.append("group")
    ran_channels = [name for name, ran in (("vector", vector_ran), ("text", text_ran)) if ran]
    said = ", ".join(ran_channels) if ran_channels else "none"
    if not vector_ran:
        said += f" (vector skipped: {vector_skipped})"
    where = ", ".join(order)
    if not listable:
        return f"Searched layers {where}; channels: {said}."
    per_layer = {layer: 0 for layer in order}
    for meta in docs.values():
        if is_group_row(meta):
            if "group" in per_layer and may_see_row(meta, layers, groups):
                per_layer["group"] += 1
            continue
        layer = layer_of(meta)
        if (layer in per_layer and in_open_layers(meta, layers)
                and _extended_path_still_allowed(meta, granted)):
            per_layer[layer] += 1
    counts = ", ".join(f"{layer} {n}" for layer, n in per_layer.items())
    return (f"Searched {sum(per_layer.values())} documents ({counts}) in layers {where}; "
            f"channels: {said}.")


def memory_search(ctx: ToolContext, query: str, top_k: int = 5) -> str:
    """Search across knowledge base using hybrid BM25 + semantic search (ADR-010)."""
    try:
        # Whose turn this is, asked before any index opens: the layers it may see
        # (ADR-048). None open, nothing searched; a bare context is nobody's.
        source = getattr(ctx, "message_source", None)
        audience = turn_audience(ctx)
        layers = audience[1] if audience is not None else frozenset()
        # A group's own knowledge opens to its turns whatever the layer marks (ADR-056).
        groups = frozenset(getattr(ctx, "open_groups", None) or ())
        if not layers and not groups:
            cls = audience[0] if audience is not None else None
            return (f"memory_search answers only the owner; this turn came from "
                    f"{source or 'an unnamed source'}"
                    f"{f' ({cls})' if cls else ''}, and no memory layer is open to it "
                    f"(L5, L6, EXT are private or not shared with this turn).")

        # The memory switch of this agent's own profile, asked before the index opens.
        # No firewall (tests, bare contexts): as before.
        firewall = getattr(ctx, "firewall", None)
        profile = getattr(getattr(ctx, "_agent", None), "_firewall_profile", None)
        if firewall is not None:
            from ..memory_config import get_memory_config
            if not get_memory_config(firewall.get_agent_profile_settings(profile) or {}).enabled:
                return "Memory is off for this agent."

        from ..retrieval import make_backend_for_agent
        import numpy as np

        backend = make_backend_for_agent(ctx.agent_root)

        from dpc_client_core.dpc_agent.memory import DEFAULT_EMBEDDING_MODEL, get_embedding_provider
        from dpc_client_core.providers.base import ModelNotCachedError
        from dpc_client_core.providers.model_sizes import is_model_cached

        # Checked before the vector channel: an index that never built because
        # the model is missing would otherwise report "No memory index yet".
        # get_embedding_provider is lazy, so reading model_name loads nothing.
        embedding_unavailable_model = None
        try:
            candidate_model = get_embedding_provider(local_files_only=True).model_name
        except Exception:
            candidate_model = DEFAULT_EMBEDDING_MODEL
        if not is_model_cached(candidate_model):
            embedding_unavailable_model = candidate_model

        # Each channel fills top_k with rows this turn may see: cut first and filter
        # after, ten rows of a closed group above one of its own answered nothing
        # (Zcode's review of ADR-056).
        from ..active_recall import may_see_row as _may_see
        from ..context import search_visible
        visible = lambda meta: _may_see(meta, layers, groups)  # noqa: E731
        vector_results = []
        vector_stale = False
        vector_ran = False
        vector_skipped = ("embedding model not downloaded"
                          if embedding_unavailable_model is not None else "no vector index")
        if embedding_unavailable_model is None and backend.vector.load():
            vector_skipped = "search failed"
            try:
                provider = get_embedding_provider(local_files_only=True)
                dims = provider.known_dimensions() if hasattr(provider, "known_dimensions") else None
                if dims is None:
                    dims = provider.dimensions
                # The check recall makes: vectors written by another model, window or
                # width would rank by noise, so only the word channel answers.
                vector_stale = backend.vector.needs_rebuild(
                    provider.model_name,
                    max_tokens=int(provider.max_tokens),
                    dimensions=dims,
                )
                if vector_stale:
                    vector_skipped = "stale index"
                else:
                    qvec = np.array(provider.embed(query), dtype=np.float32)
                    vector_results = search_visible(
                        lambda n: backend.vector.search(qvec, n), top_k, visible)
                    vector_ran = True
            except ModelNotCachedError as e:
                log.info("Vector search skipped: embedding model %s not cached", e.model_name)
                embedding_unavailable_model = e.model_name
                vector_skipped = "embedding model not downloaded"
            except Exception as e:
                log.warning("Vector search failed: %s", e)

        # Text-only search still runs — it does not need the embedding model.
        text_results = []
        text_ran = False
        if backend.text.load():
            text_results = search_visible(
                lambda n: backend.text.search(query, n), top_k, visible)
            text_ran = True

        if not vector_results and not text_results and not vector_stale:
            if embedding_unavailable_model:
                return (
                    f"memory search is unavailable: the embedding model "
                    f"({embedding_unavailable_model}) is not downloaded"
                )
            return "No memory index yet. Index builds automatically at startup when memory is enabled. Try again after restart."

        merged = backend.fuser.fuse(vector_results, text_results)

        from ..active_recall import (_excerpt, _extended_path_still_allowed, hint_address,
                                     is_shared_layer, may_see_row, unreadable_action)

        # A path revoked since indexing keeps its rows; read_file's own per-path
        # check drops them before the cut, as recall does.
        def _granted(path: str) -> bool:
            try:
                from ...firewall import suppress_extended_path_denial_log

                with suppress_extended_path_denial_log():
                    ctx.validate_extended_path(path)
                return True
            except Exception:
                return False

        granted = _granted if firewall is not None else None
        merged = [r for r in merged if _extended_path_still_allowed(r.chunk_meta, granted)]
        # Rows of a layer or group this turn may not see go before the count and the cut.
        merged = [r for r in merged if may_see_row(r.chunk_meta, layers, groups)]

        # The two gates recall asks, in the state read_file will ask them, so the
        # address printed here is the one a recall hint would print.
        extended_read = True
        shared_knowledge = True
        if firewall is not None:
            extended_read = firewall.get_extended_read_enabled(profile)
            shared_knowledge = firewall.can_agent_access_context(
                "knowledge", profile_name=profile)
        if not shared_knowledge:
            # The heading and excerpt below are the document's content; a closed
            # shared-knowledge gate is the whole permission for L6, so the row goes
            # whole, as in recall (_has_something_to_offer).
            merged = [r for r in merged if not is_shared_layer(r.chunk_meta)]
            layers = layers - {"L6"}

        shown = merged[:top_k]
        head = f"Found {len(merged)} results for '{query}'"
        if len(shown) < len(merged):
            head += f" (showing {len(shown)})"
        lines = [head + ":"]
        if vector_stale:
            lines.insert(0, "Vector index is stale for the current embedding model/window; "
                            "word matches only.")
        lines.append(_memory_search_header(
            backend, layers, granted, text_ran, vector_ran, vector_skipped, groups))
        lines.append("")
        by_vector = {m.get("source_file", "") for m, _ in vector_results}
        by_text = {m.get("source_file", "") for m, _ in text_results}
        for i, r in enumerate(shown):
            meta = r.chunk_meta
            key = meta.get("source_file", "?")
            heading = " ".join(str(meta.get("heading") or key).split())
            address = hint_address(meta, extended_read, shared_knowledge)
            if address:
                action = f'read_file("{address}")'
            elif not meta.get("source_path"):
                action = "not readable from here — no path was recorded when it was indexed"
            else:
                action = unreadable_action(meta)
            found_by = "+".join(name for name, keys in (("vector", by_vector), ("text", by_text))
                                if key in keys)
            lines.append(f"{i+1}. [{meta.get('source_layer','L5')}] {heading} — {action} "
                         f"(score: {r.score:.4f}; found by: {found_by})")
            if address != key:
                # The key is the document's identity in the index, not a path.
                lines.append(f"    key: {key} (index name; read_file does not take it)")
            if meta.get("text"):
                lines.append(f"    {' '.join(_excerpt(meta).split())}")
        return "\n".join(lines)

    except Exception as e:
        return f"⚠️ Memory search error: {e}"


def knowledge_list(ctx: ToolContext) -> str:
    """
    List all knowledge base topics.

    Args:
        ctx: Tool context

    Returns:
        List of topics
    """
    try:
        knowledge_dir = ctx.agent_root / "knowledge"
        reason = closed_to_this_turn(ctx, knowledge_dir)
        if reason:
            return f"⚠️ Access denied: {reason}"

        if not knowledge_dir.exists():
            return "Knowledge base is empty"

        topics = list(knowledge_dir.glob("*.md"))

        if not topics:
            return "Knowledge base is empty"

        # Filter out index file
        topics = [t for t in topics if t.name != "_index.md"]

        output_lines = [f"Knowledge base topics ({len(topics)}):\n"]
        for topic in sorted(topics):
            name = topic.stem
            stat = topic.stat()
            modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            output_lines.append(f"  • {name} (modified: {modified.strftime('%Y-%m-%d %H:%M')})")

        return "\n".join(output_lines)

    except Exception as e:
        return f"⚠️ Error listing knowledge: {e}"




# ---------------------------------------------------------------------------
# Agent Progress Board Tool
# ---------------------------------------------------------------------------

def get_task_board(ctx: ToolContext) -> str:
    """
    Read your Agent Progress Board — the shared task and learning workspace
    visible to both you and the user in the DPC desktop UI.

    Returns two sections:

    TASK HISTORY — your last 20 completed/failed tasks from logs/events.jsonl.
    This is populated automatically whenever you run tasks; no action needed.

    LEARNING PROGRESS — your current status parsed from the
    ## Progress Tracking section of knowledge/llm_learning_schedule.md.
    You are responsible for keeping this section current.

    IMPORTANT — after every learning session, update llm_learning_schedule.md
    via knowledge_write using this exact format inside ## Progress Tracking:

        ### Task 1.1: Title
        Status: completed | in_progress | pending
        Started: YYYY-MM-DD
        Last Activity: YYYY-MM-DD      (update this every session)
        Session Summary: One sentence.
        Next Step: Specific actionable next step.

    The backend auto-computes 'stalled' when Last Activity is more than 3 days
    old and status is in_progress — do not write 'stalled' yourself.

    Use this tool at the start of a learning session to review where you left off,
    or before scheduling a task to understand what is already queued.
    """
    import re
    from datetime import datetime, timezone

    # Task previews from logs/ and progress from knowledge/: both closed to a turn
    # that is not the owner's.
    reason = closed_to_this_turn(ctx, ctx.agent_root / "logs" / "events.jsonl")
    if reason:
        return f"⚠️ Access denied: {reason}"

    output_parts: list[str] = []

    # --- Task History ---
    try:
        events_path = ctx.logs_path("events.jsonl")
        task_events: list[dict] = []
        if events_path.exists():
            with open(events_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if entry.get("type") in ("task_start", "task_complete", "task_error"):
                            task_events.append(entry)
                    except json.JSONDecodeError:
                        continue

        recent = task_events[-40:]  # up to 40 events = up to 20 task pairs
        if recent:
            lines = ["=== Task History (recent) ==="]
            for ev in recent:
                ts = ev.get("ts", "")[:10]
                etype = ev.get("type", "")
                preview = ev.get("text_preview") or ev.get("response_preview") or ""
                preview = preview[:80].replace("\n", " ")
                lines.append(f"[{ts}] {etype}: {preview}")
            output_parts.append("\n".join(lines))
        else:
            output_parts.append("=== Task History ===\nNo task events found.")
    except Exception as e:
        output_parts.append(f"=== Task History ===\nError reading task history: {e}")

    # --- Learning Progress ---
    try:
        knowledge_dir = ctx.agent_root / "knowledge"
        schedule_path = knowledge_dir / "llm_learning_schedule.md"
        if not schedule_path.exists():
            output_parts.append(
                "=== Learning Progress ===\n"
                "knowledge/llm_learning_schedule.md not found.\n"
                "Create it with a ## Progress Tracking section to use this feature."
            )
        else:
            content = schedule_path.read_text(encoding="utf-8", errors="replace")
            # Extract only the ## Progress Tracking section
            match = re.search(r"##\s+Progress Tracking\s*\n(.*?)(?=\n##\s|\Z)", content, re.DOTALL)
            if not match:
                output_parts.append(
                    "=== Learning Progress ===\n"
                    "No ## Progress Tracking section found in llm_learning_schedule.md."
                )
            else:
                tracking_text = match.group(1).strip()
                now = datetime.now(timezone.utc)
                lines = ["=== Learning Progress ==="]
                for task_block in re.split(r"(?=###\s+Task)", tracking_text):
                    task_block = task_block.strip()
                    if not task_block:
                        continue
                    header_match = re.match(r"###\s+(Task\s+[\d.]+):\s+(.+)", task_block)
                    if not header_match:
                        continue
                    task_id = header_match.group(1)
                    title = header_match.group(2).strip()
                    status_m = re.search(r"^Status:\s*(.+)$", task_block, re.MULTILINE)
                    last_act_m = re.search(r"^Last Activity:\s*(.+)$", task_block, re.MULTILINE)
                    next_step_m = re.search(r"^Next Step:\s*(.+)$", task_block, re.MULTILINE)
                    status = status_m.group(1).strip() if status_m else "unknown"
                    last_activity = last_act_m.group(1).strip() if last_act_m else None
                    next_step = next_step_m.group(1).strip() if next_step_m else None
                    # Stalled detection
                    if status == "in_progress" and last_activity:
                        try:
                            la_date = datetime.strptime(last_activity, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                            days_ago = (now - la_date).days
                            if days_ago > 3:
                                status = f"stalled ({days_ago} days)"
                        except ValueError:
                            pass
                    line = f"  {task_id}: {title}  [{status}]"
                    if next_step and "in_progress" in status or "stalled" in status:
                        line += f"\n    Next: {next_step}"
                    lines.append(line)
                output_parts.append("\n".join(lines))
    except Exception as e:
        output_parts.append(f"=== Learning Progress ===\nError reading learning data: {e}")

    return "\n\n".join(output_parts)


# ---------------------------------------------------------------------------
# DPC Integration Tools
# ---------------------------------------------------------------------------

# Sections of personal.json that are counted, not returned.
_DPC_PERSONAL_SUMMARISED = ("knowledge", "commit_history")
# Below loop.TOOL_RESULT_CHAR_CAP (15000) so the notes after the JSON survive.
_DPC_CONTEXT_BUDGET_CHARS = 12000
_DPC_NOT_READABLE = ("not readable from this agent's sandbox; the human can grant it "
                     "in Agent Permissions, or ask them for what you need")


def _read_file_would_open(ctx: ToolContext, path: Path) -> bool:
    """Would read_file open this path for this agent? Asks the resolver read_file
    itself uses, so a pointer offered here cannot drift from the gate."""
    try:
        _resolve_file_path(ctx, str(path))
        return True
    except Exception:
        return False


def get_dpc_context(ctx: ToolContext, context_type: str = "personal") -> str:
    """
    Read DPC personal or device context with firewall checks.

    This tool provides access to the user's personal.json or device_context.json
    files, enabling context-aware assistance.

    Args:
        ctx: Tool context
        context_type: Type of context - 'personal' or 'device'

    Returns:
        The file as indented JSON; personal without knowledge and
        commit_history, which are counted in notes. Above
        _DPC_CONTEXT_BUDGET_CHARS the JSON is clipped head+tail by clip_text,
        no longer parses, and a note says so. A note names a path only when
        read_file would open it for this agent.
    """
    try:
        # personal.json is the owner's: no turn but his reads it, whatever
        # personal_context_access says (ADR-048).
        if context_type == "personal" and _not_owner(ctx) is not None:
            return ("⚠️ Personal context is not read on this turn: it is not the owner's "
                    "(a group with another node, Telegram, Discord or an unnamed source).")
        # The device context (hardware, paths, software) is the owner's too (ADR-048; Zcode's
        # review of ADR-053).
        if context_type == "device" and _not_owner(ctx) is not None:
            return ("⚠️ Device context is not read on this turn: it is not the owner's "
                    "(a group with another node, Telegram, Discord or an unnamed source).")

        # Check firewall if available via DPC service (per-agent profile if set)
        if ctx.dpc_service and hasattr(ctx.dpc_service, 'firewall'):
            firewall = ctx.dpc_service.firewall
            _profile = getattr(getattr(ctx, "_agent", None), "_firewall_profile", None)

            if not getattr(firewall, 'dpc_agent_enabled', True):
                return "⚠️ DPC Agent is disabled via firewall rules"

            if context_type == "personal" and not firewall.can_agent_access_context("personal", profile_name=_profile):
                return "⚠️ Personal context access is disabled via firewall rules"

            if context_type == "device" and not firewall.can_agent_access_context("device", profile_name=_profile):
                return "⚠️ Device context access is disabled via firewall rules"

        dpc_dir = _dpc_home()

        if context_type == "personal":
            path = dpc_dir / "personal.json"
        elif context_type == "device":
            path = dpc_dir / "device_context.json"
        else:
            return f"⚠️ Unknown context type: {context_type}. Use 'personal' or 'device'"

        if not path.exists():
            return f"⚠️ Context file not found: {path}"

        content = path.read_text(encoding="utf-8")

        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            return f"⚠️ Invalid JSON in {path}"

        # 2026-09-18: this tool reads the file itself; read_file usually cannot
        # (~/.dpc is outside the sandbox). So a path is named only when read_file
        # would open it, and otherwise the note says it is out of reach.
        file_readable = _read_file_would_open(ctx, path)
        header = f"DPC {context_type} context ({path.name}):"
        notes: List[str] = []
        if context_type == "personal" and isinstance(data, dict):
            # knowledge and commit_history are ~99 % of personal.json (707k
            # chars here); the old head-slice returned invalid JSON made of
            # them and never reached the profile. Count them instead.
            data = dict(data)
            for key in _DPC_PERSONAL_SUMMARISED:
                if key not in data:
                    continue
                value = data.pop(key)
                count = len(value) if isinstance(value, (dict, list)) else 0
                if key == "knowledge":
                    kdir = dpc_dir / "knowledge"
                    # The shared-knowledge gate admits top-level .md files only.
                    if _read_file_would_open(ctx, kdir / "topic.md"):
                        where = (f"One topic per top-level .md file in {kdir}; "
                                 f"read them with read_file.")
                    else:
                        where = f"The knowledge files are {_DPC_NOT_READABLE}."
                elif file_readable:
                    where = f'Read the "{key}" field of {path} with read_file.'
                else:
                    where = f"{path.name} is {_DPC_NOT_READABLE}."
                notes.append(f"- {key}: {count} entries, not shown. {where}")

        formatted = json.dumps(data, indent=2, ensure_ascii=False)
        # Clip head+tail with a counted marker, never a bare slice; the loop
        # would cut anything past TOOL_RESULT_CHAR_CAP from the head anyway.
        if len(formatted) > _DPC_CONTEXT_BUDGET_CHARS:
            formatted = clip_text(formatted, _DPC_CONTEXT_BUDGET_CHARS)
            whole = (f"the whole file is {path}, which read_file can open" if file_readable
                     else f"the whole {path.name} is {_DPC_NOT_READABLE}")
            notes.append(f"- The JSON above is clipped and does not parse; {whole}.")

        out = f"{header}\n\n{formatted}"
        if notes:
            out += "\n\n" + "\n".join(notes)
        return out

    except Exception as e:
        return f"⚠️ Error reading DPC context: {e}"


PEER_CONTEXT_WITHHELD = "[context withheld: not shared with inference peer]"


def get_dpc_context_for_peer(service: Any, context_type: str, peer_id: str) -> str:
    """get_dpc_context as the node rules would hand it to `peer_id` over
    REQUEST_CONTEXT, for an agent whose model runs on that peer. Fails closed:
    no context, or a filter that cannot run, gives the placeholder."""
    try:
        if context_type == "device":
            _, data = service._context_for_compute_peer(None, service.device_context, peer_id)
            fname = "device_context.json"
        else:
            context_type, fname = "personal", "personal.json"
            filtered, _ = service._context_for_compute_peer(
                service.p2p_manager.local_context, None, peer_id)
            data = None if filtered is None else {
                k: v for k, v in asdict(filtered).items() if k not in _DPC_PERSONAL_SUMMARISED}
        if data is None:
            return PEER_CONTEXT_WITHHELD
        data = {k: v for k, v in data.items() if v not in (None, "", [], {})}
        formatted = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        if len(formatted) > _DPC_CONTEXT_BUDGET_CHARS:
            formatted = clip_text(formatted, _DPC_CONTEXT_BUDGET_CHARS)
        return (f"DPC {context_type} context ({fname}), as node rules share it "
                f"with inference peer {peer_id}:\n\n{formatted}")
    except Exception:
        log.warning("get_dpc_context could not be filtered for peer %s; withheld",
                    peer_id, exc_info=True)
        return PEER_CONTEXT_WITHHELD


# ---------------------------------------------------------------------------
# Task Queue Tools
# ---------------------------------------------------------------------------

# How many times an agent may hand itself the next wake-up before it has to
# report back to the person instead. Three is enough for "still rendering,
# check again" and short enough that an agent that will never finish says so.
_CHECK_BACK_MAX_DEPTH = 3

# How long a queue request waits for a person. Shorter than the shell gate:
# nothing is blocked meanwhile, and an unanswered "wake me in 20 minutes" is
# better refused than left hanging.
_SCHEDULE_APPROVAL_TTL_SECONDS = 60

# request_id -> {"event": threading.Event, "approved": bool}
_pending_schedule_approvals: dict = {}

# What a person's Kill leaves as the reason (ADR-046, amendment 2026-11-10).
_SCHEDULE_TURN_KILLED = "the turn was killed"

# One step for "has this request been answered" and the write of the answer, taken by
# the person's answer (`resolve_schedule_approval`) and the Kill's
# (`release_schedule_approvals_of_turn`), so neither overwrites the other.
_schedule_decision_lock = threading.Lock()

# What a schedule approval says, by what it asks. The machinery is schedule_task's, but a
# music job (music_propose_job, ADR-051 D47) asks to run a job on the GPU now, not to come back
# later, and its card says that. `heading` follows the agent's name; the outcomes are what the
# surfaces show once it is answered, refused, expired or withdrawn by a Kill.
_SCHEDULE_APPROVAL_WORDS = {
    "": {
        "heading": "wants to come back to this later",
        "approve_label": "Schedule it",
        "refuse_label": "Not now",
        "approved_outcome": "✅ Scheduled.",
        "refused_outcome": "❌ Not scheduled.",
        "expiry_note": "after that it is not scheduled",
        "killed_outcome": "⛔ The turn was killed; this was not scheduled.",
        "stopped_outcome": "⛔ The turn was stopped; this was not scheduled.",
    },
    "music_job": {
        "heading": "asks to run a music job on the GPU",
        "approve_label": "Approve",
        "refuse_label": "Refuse",
        "approved_outcome": "✅ Approved: the music job is queued.",
        "refused_outcome": "❌ Refused: no music job was made.",
        "expiry_note": "after that no music job is made",
        "killed_outcome": "⛔ The turn was killed; no music job was made.",
        "stopped_outcome": "⛔ The turn was stopped; no music job was made.",
    },
    # ADR-053 point 3: a peer's APPLY_KNOWLEDGE_COMMIT for a proposal this node did not vote on.
    "knowledge_commit": {
        "heading": "asks to apply a knowledge commit this node did not vote on",
        "approve_label": "Apply",
        "refuse_label": "Refuse",
        "approved_outcome": "✅ Applied.",
        "refused_outcome": "❌ Not applied.",
        "expiry_note": "after that it is not applied",
        "killed_outcome": "⛔ Not applied.",
        "stopped_outcome": "⛔ Not applied.",
    },
    # ADR-053: a flagged tool asked for by someone who is not the owner (owner_approval.py).
    "owner_approval": {
        "heading": "asks to run a tool for someone who is not the owner",
        "approve_label": "Approve",
        "refuse_label": "Refuse",
        "approved_outcome": "✅ Approved: the tool runs once.",
        "refused_outcome": "❌ Refused: nothing was run.",
        "expiry_note": "after that nothing is run",
        "killed_outcome": "⛔ The turn was killed; nothing was run.",
        "stopped_outcome": "⛔ The turn was stopped; nothing was run.",
    },
}


def schedule_approval_words(task_type: str) -> Dict[str, str]:
    """The words of a schedule approval for `task_type`: a music job's own, else schedule_task's."""
    return dict(_SCHEDULE_APPROVAL_WORDS.get(task_type or "", _SCHEDULE_APPROVAL_WORDS[""]))


def pending_schedule_task_type(request_id: str) -> str:
    """What a pending request asks (its task_type), read before the entry is consumed."""
    entry = _pending_schedule_approvals.get(request_id)
    return (entry or {}).get("task_type", "") or ""


def _schedule_needs_approval(ctx) -> bool:
    """Whether this agent must ask before queueing a wake-up.

    Default is to ask. A fully trusted agent can be exempted by setting
    `schedule_approval: false` in its firewall profile — the same shape as the
    shell gate, so there is one idea to learn rather than two.

    A turn someone other than the owner asked for always asks (ADR-053 D-b): the
    exemption is the owner's for his own requests, and this card is the call's one card.
    """
    from ..owner_approval import asker_is_owner
    if not asker_is_owner(ctx):
        return True
    firewall = getattr(ctx, "firewall", None)
    if firewall is None:
        return True
    getter = getattr(firewall, "get_tool_setting", None)
    if getter is None:
        return True
    try:
        agent_obj = getattr(ctx, "_agent", None)
        profile = getattr(agent_obj, "_firewall_profile", None)
        # Keyword arguments on purpose: the positional order here is
        # (tool_name, setting, profile_name), and getting it wrong reads a
        # setting that does not exist — which fails closed and so looks like
        # it works, while the exemption silently never applies.
        value = getter(
            tool_name="schedule_task",
            setting="approval_required",
            profile_name=profile,
            default=None,
        )
    except Exception:
        return True
    return True if value is None else bool(value)


def _turn_stop_pressed(ctx) -> bool:
    """Whether Stop was pressed on the turn this context runs. A Kill answers the request
    itself (release_schedule_approvals_of_turn), with its own words."""
    event = getattr(ctx, "turn_stop_event", None)
    try:
        return event is not None and event.is_set()
    except Exception:
        return False


_SCHEDULE_STOP_CHECK_S = 0.1
_SCHEDULE_TURN_STOPPED = "the turn was stopped before the person answered"


def _await_schedule_approval(ctx, *, task_type: str, when: str, about: str,
                             music: Optional[Dict[str, Any]] = None,
                             void_on_stop: bool = False,
                             card: Optional[Dict[str, Any]] = None) -> tuple:
    """Ask the person before anything enters the queue.

    The point is not to guard execution — check_back runs the agent's own
    words — but to make sure a human sees what was planned and for when,
    before it is planned. Returns (approved, reason).

    `music` is a music job's request in parts (music_propose_job, ADR-051 D47),
    carried to the interface beside `about`; given only for a music job.
    `void_on_stop`: a Stop while the card is up withdraws it, so a later "yes"
    approves nothing.
    `card`: more fields for the card (ADR-053: `tool`, `details`, `cost`). When someone
    other than the owner asked for the turn, the card also names them (`asker`, D-b).
    """
    import threading
    import uuid

    import asyncio
    from .shell import _approval_watchers as _shell_watchers

    dpc_service = getattr(ctx, "dpc_service", None)
    local_api = getattr(dpc_service, "local_api", None) if dpc_service else None
    # The run's Telegram chat, unless a stranger there could press for the owner (ADR-053).
    from ..owner_approval import telegram_chat_for_card
    telegram_chat_id = telegram_chat_for_card(ctx)
    if dpc_service is None:
        return False, "no service is available to ask for approval"
    # Learned from the headless web-auth gate: broadcast_event drops the
    # message when nobody is listening, so waiting on an absent UI can only
    # end in a timeout that reads like a human refusal.
    # has_clients is a property, not a method — calling it raised
    # "'bool' object is not callable" and killed every check_back before it
    # reached the gate. My own test stubbed it as a lambda, mirroring the
    # wrong call, so the mistake validated itself.
    #
    # And the interface is not the only surface that can answer. Until
    # 2026-08-29 it was the only one asked, so a check_back requested from
    # Telegram was decided by a card on a desktop nobody was looking at and the
    # sixty seconds could only run out — which the agent then reported as a
    # refusal. The shell gate has counted all three surfaces since ADR-030 v2;
    # this is the same list.
    ui_attached = bool(getattr(local_api, "has_clients", False)) if local_api else False
    agent_id = getattr(getattr(ctx, "agent_root", None), "name", "") or ""
    asker_label = _safe_asker_label(ctx)
    target_name = str((card or {}).get("tool") or task_type)
    _origin_id, _origin_title = conversation_origin(ctx)
    if not ui_attached and not telegram_chat_id and not _shell_watchers:
        record_and_log(
            log,
            level=logging.WARNING,
            who="gate",
            surface="approval",
            action="schedule_approval_request",
            target=target_name,
            correlation_id=getattr(ctx, "current_task_id", None) or None,
            outcome="denied",
            agent_id=agent_id or None,
            asker=asker_label,
            reason="no_approval_surface",
            meta={"task_type": task_type, "conversation_id": _origin_id or None},
        )
        return False, (
            "no UI client is connected and this run did not come from Telegram, "
            "so nobody could see the request"
        )

    # The turn this call belongs to, from the origin the dispatcher set on this thread.
    origin = SPAWN_ORIGIN.get()
    turn_id = (origin.turn_id if origin is not None else "") or ""

    request_id = str(uuid.uuid4())[:8]
    event = threading.Event()
    _pending_schedule_approvals[request_id] = {
        "event": event,
        "approved": False,
        "decided": False,
        "turn_id": turn_id,
        # Which agent asked, so the surfaces it was offered on can be found
        # again when it is answered or expires.
        "agent_id": agent_id,
        # What it asks, so the answer's outcome is worded for it (schedule_approval_words).
        "task_type": task_type,
        "asker": asker_label,
        "conversation_id": _origin_id or None,
        "tool": target_name,
    }
    # After the entry is in the queue, so that a Kill is seen by one of the two: it
    # records the turn, then releases the queue, and this reads the record.
    if turn_id and get_registry().turn_was_killed(turn_id):
        _pending_schedule_approvals.pop(request_id, None)
        record_and_log(
            log,
            level=logging.INFO,
            who="turn_kill",
            surface="approval",
            action="schedule_approval_wait",
            target=target_name,
            correlation_id=request_id,
            outcome="cancelled",
            agent_id=agent_id or None,
            asker=asker_label,
            reason="turn_killed_before_ask",
            meta={"task_type": task_type, "conversation_id": _origin_id or None},
        )
        return False, _SCHEDULE_TURN_KILLED

    # `conversation_id` used to be `ctx.current_task_id` — on this path that is
    # the id of the task being scheduled, not the chat the request came from, so
    # the one field shaped like an answer held the wrong quantity and the card
    # rendered it nowhere. The task id is kept under its own name; the chat is
    # now the chat, resolved to something a person recognises.
    main_loop = getattr(ctx, "_event_loop", None)

    def _on_main_loop(coro) -> bool:
        """Hand a coroutine to the service loop from this executor thread."""
        if main_loop is None or not main_loop.is_running():
            coro.close()
            return False
        asyncio.run_coroutine_threadsafe(coro, main_loop)
        return True

    extra = {"music": dict(music)} if music else {}
    for key, value in (card or {}).items():
        if value:
            extra[key] = value
    from ..owner_approval import asker_card_fields
    asker_fields = asker_card_fields(ctx)
    if asker_fields:
        extra["asker"] = asker_fields
    try:
        offered = _on_main_loop(dpc_service.announce_schedule_approval_request(
            request_id=request_id,
            task_type=task_type,
            when=when,
            about=about,
            agent_id=agent_id,
            agent_name=agent_display_name(ctx),
            task_id=getattr(ctx, "current_task_id", None),
            timeout_seconds=_SCHEDULE_APPROVAL_TTL_SECONDS,
            # Empty unless this run came from Telegram — the same field that
            # decides where the agent's answer goes now decides where the
            # question is asked. It was already in scope ten lines below this
            # gate, injected into the task data, and never consulted here.
            telegram_chat_id=telegram_chat_id,
            conversation_id=_origin_id,
            conversation_title=_origin_title,
            **extra,
        ))
        if not offered:
            _pending_schedule_approvals.pop(request_id, None)
            return False, "no running event loop to deliver the approval request"
    except Exception as e:
        _pending_schedule_approvals.pop(request_id, None)
        return False, f"could not deliver the approval request: {e}"

    # Named by what it asks: a music job's card is not a check_back's (follow-up 12, live log).
    log.info("%s approval requested: %s (%s)", task_type, request_id, when)

    # The agent's turn reads `approval` while this thread waits for the answer.
    with turn_waits_for("approval", gate=getattr(getattr(ctx, "_agent", None), "_run_gate", None),
                        conversation_id=getattr(ctx, "conversation_id", None) or None):
        if not void_on_stop:
            signaled = event.wait(timeout=_SCHEDULE_APPROVAL_TTL_SECONDS)
        else:
            signaled = False
            deadline = time.monotonic() + _SCHEDULE_APPROVAL_TTL_SECONDS
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if event.wait(timeout=min(_SCHEDULE_STOP_CHECK_S, left)):
                    signaled = True
                    break
                if _turn_stop_pressed(ctx):
                    pending = _pending_schedule_approvals.get(request_id)
                    with _schedule_decision_lock:
                        if pending is not None and not pending.get("decided"):
                            pending["approved"] = False
                            pending["decided"] = True
                            pending["turn_stopped"] = True
                    signaled = True  # decided now, by the Stop, or a moment ago by the person
                    break
    entry = _pending_schedule_approvals.pop(request_id, None)
    if entry is not None and entry.get("turn_stopped"):
        try:
            _on_main_loop(dpc_service.announce_schedule_approval_closed(
                request_id=request_id,
                agent_id=agent_id,
                outcome=schedule_approval_words(task_type)["stopped_outcome"],
                resolution="superseded",
            ))
        except Exception as e:
            log.warning("Failed to announce schedule_approval_closed: %s", e)
        log.info("%s approval withdrawn by the turn's Stop: %s", task_type, request_id)
        record_and_log(
            log,
            level=logging.INFO,
            who="turn_stop",
            surface="approval",
            action="schedule_approval_wait",
            target=target_name,
            correlation_id=request_id,
            outcome="cancelled",
            agent_id=agent_id or None,
            asker=asker_label,
            reason="turn_stopped",
            meta={"task_type": task_type, "conversation_id": _origin_id or None},
        )
        return False, _SCHEDULE_TURN_STOPPED
    if not signaled or entry is None:
        log.info("%s approval timed out (%ds): %s", task_type, _SCHEDULE_APPROVAL_TTL_SECONDS, request_id)
        try:
            _on_main_loop(dpc_service.announce_schedule_approval_closed(
                request_id=request_id,
                agent_id=agent_id,
                outcome="⌛ Expired — the agent stopped waiting for this one.",
                resolution="expired",
            ))
        except Exception as e:
            log.warning("Failed to announce schedule_approval_closed: %s", e)
        record_and_log(
            log,
            level=logging.INFO,
            who="timeout",
            surface="approval",
            action="schedule_approval_wait",
            target=target_name,
            correlation_id=request_id,
            outcome="expired",
            agent_id=agent_id or None,
            asker=asker_label,
            reason=f"timeout_{_SCHEDULE_APPROVAL_TTL_SECONDS}s",
            meta={"task_type": task_type, "conversation_id": _origin_id or None},
        )
        return False, f"nobody answered within {_SCHEDULE_APPROVAL_TTL_SECONDS}s"
    if entry.get("turn_killed"):
        # The Kill answered, not a person: withdraw the card from the surfaces still
        # showing it. `announce_schedule_approval_closed` has no `resolved_via`.
        try:
            _on_main_loop(dpc_service.announce_schedule_approval_closed(
                request_id=request_id,
                agent_id=agent_id,
                outcome=schedule_approval_words(task_type)["killed_outcome"],
                resolution="superseded",
            ))
        except Exception as e:
            log.warning("Failed to announce schedule_approval_closed: %s", e)
        if not entry.get("_lifecycle_recorded"):
            record_and_log(
                log,
                level=logging.INFO,
                who="turn_kill",
                surface="approval",
                action="schedule_approval_wait",
                target=target_name,
                correlation_id=request_id,
                outcome="cancelled",
                agent_id=agent_id or None,
                asker=asker_label,
                reason="turn_killed",
                meta={"task_type": task_type, "conversation_id": _origin_id or None},
            )
        return False, _SCHEDULE_TURN_KILLED
    if not entry.get("approved"):
        return False, "the user declined"
    # A "yes" after the loop gave up on this call starts nothing (ADR-053 D-c): the model
    # was already told it timed out and nobody would read what it did.
    from ..owner_approval import LATE_APPROVAL_REASON, call_deadline_passed
    if call_deadline_passed():
        log.info("%s approval %s came after the call's deadline; not used", task_type, request_id)
        record_and_log(
            log,
            level=logging.WARNING,
            who="deadline",
            surface="approval",
            action="schedule_approval_wait",
            target=target_name,
            correlation_id=request_id,
            outcome="expired",
            agent_id=agent_id or None,
            asker=asker_label,
            reason="call_deadline_passed",
            meta={"task_type": task_type, "conversation_id": _origin_id or None},
        )
        return False, LATE_APPROVAL_REASON
    return True, ""


def pending_schedule_agent_id(request_id: str) -> str:
    """Whose agent raised this request, read before the entry is consumed."""
    entry = _pending_schedule_approvals.get(request_id)
    return (entry or {}).get("agent_id", "") or ""


def resolve_schedule_approval(request_id: str, approved: bool) -> bool:
    """Answer a pending queue request. Called from the WebSocket API."""
    entry = _pending_schedule_approvals.get(request_id)
    if entry is None:
        return False
    with _schedule_decision_lock:
        if entry.get("decided"):
            # The Kill answered first; there is nothing left to approve.
            return False
        entry["approved"] = bool(approved)
        entry["decided"] = True
    entry["event"].set()
    return True


def release_schedule_approvals_of_turn(turn_id: str) -> int:
    """A person's Kill ended `turn_id`: answer each of its pending queue requests as
    not approved, so the waiting executor thread wakes at once (ADR-046, amendment
    2026-11-10; the shell's twin is `shell.release_approvals_of_turn`). Returns how many.

    A request that already carries an answer is left as it is. The woken thread
    withdraws the card (`superseded`) and `schedule_task` returns that nothing was
    scheduled because the turn was killed."""
    if not turn_id:
        return 0
    released = 0
    for req_id, entry in list(_pending_schedule_approvals.items()):
        if entry.get("turn_id") != turn_id:
            continue
        with _schedule_decision_lock:
            if entry.get("decided"):
                continue
            entry["approved"] = False
            entry["decided"] = True
            entry["turn_killed"] = True
            entry["_lifecycle_recorded"] = True
        record_and_log(
            log,
            level=logging.INFO,
            who="turn_kill",
            surface="approval",
            action="schedule_approval_wait",
            target=str(entry.get("tool") or entry.get("task_type") or req_id),
            correlation_id=req_id,
            outcome="cancelled",
            agent_id=entry.get("agent_id") or None,
            asker=entry.get("asker") or None,
            reason="turn_killed",
            meta={
                "task_type": entry.get("task_type"),
                "conversation_id": entry.get("conversation_id"),
            },
        )
        entry["event"].set()
        released += 1
    return released


def _asker_record(ctx: ToolContext) -> Optional[Dict[str, Any]]:
    """The turn's asker as a scheduled task stores it, or None for a context no turn made."""
    from ..agent import Asker
    asker = Asker.from_record(getattr(ctx, "asker", None))
    return asker.to_record() if asker is not None else None


# What schedule_task answers when the queue it would write to has no running
# processor: nothing was queued, so nothing is promised.
NO_TASK_PROCESSOR_REFUSAL = (
    "⚠️ Not scheduled: this agent has no running task processor, so nothing would run "
    "the task. Nothing was queued.")

NO_REPLY_ADDRESS_REFUSAL = (
    "⚠️ Not scheduled: this turn has no chat behind it (no task id and no conversation id), "
    "so the wake would have nowhere to answer. Nothing was queued.")


def _wake_reply_address(ctx: ToolContext) -> Optional[str]:
    """Where a task scheduled on this turn answers (Zcode #176): the turn's task id, else
    its conversation id. None when the turn has neither, and then nothing is scheduled: a
    wake with no address used to run as its own task id, a chat nobody reads."""
    return (getattr(ctx, "current_task_id", None) or getattr(ctx, "conversation_id", None)
            or None)


def schedule_task(
    ctx: ToolContext,
    task_type: str,
    task_data: str,
    delay_seconds: int = 0,
    priority: str = "normal",
) -> str:
    """
    Schedule a task for future execution.

    Args:
        ctx: Tool context
        task_type: Type of task ('chat', 'improvement', 'review', or custom registered type)
        task_data: JSON string with task payload
        delay_seconds: Delay before execution (0 = immediate)
        priority: 'critical', 'high', 'normal', or 'low'

    Returns:
        Task ID and confirmation
    """
    try:
        # Check if agent has task queue
        if not hasattr(ctx, '_agent') or not hasattr(ctx._agent, 'queue'):
            return "⚠️ Task queue not available"

        # A schedule_task this turn has only because a music or ComfyUI-card tool is (ADR-051 D49,
        # Zcode #67 P1) takes nothing but a check_back to a job this agent proposed that is still
        # queued or running. Read from the turn's context, set by DpcAgent.process.
        from .music import SCHEDULE_RETURN_ONLY_REFUSAL, music_return_text, own_music_job_to_return_to
        from .comfyui import comfyui_check_back_delay_s, comfyui_return_text, own_comfyui_job_to_return_to
        return_only = bool(getattr(ctx, "schedule_task_music_return_only", False))
        if return_only and task_type != "check_back":
            return SCHEDULE_RETURN_ONLY_REFUSAL

        # Check if task type can be handled
        builtin_types = {"chat", "improvement", "review", "reminder", "check_back"}
        custom_handlers = getattr(ctx._agent, '_task_handlers', {})
        if task_type not in builtin_types and task_type not in custom_handlers:
            available = list(builtin_types) + list(custom_handlers.keys())
            return f"⚠️ Unknown task type '{task_type}'. Available types: {available}. Register a handler with agent.register_task_handler('{task_type}', handler)"

        # Parse task data
        try:
            data = json.loads(task_data)
        except json.JSONDecodeError:
            return "⚠️ task_data must be valid JSON"

        # The music or ComfyUI job this check_back returns to, when it is the agent's own and unfinished.
        own_music = own_music_job_to_return_to(ctx, data) if task_type == "check_back" else None
        own_comfy = (
            own_comfyui_job_to_return_to(ctx, data)
            if (task_type == "check_back" and own_music is None)
            else None
        )
        own_job_found = own_music is not None or own_comfy is not None
        if return_only and not own_job_found:
            named = (data.get("music_job_id") or data.get("comfyui_job_id")) if isinstance(data, dict) else None
            why = (f" Job {named!r} is not a job you proposed in this chat that is still queued or running."
                   if named else " The task_data names no music_job_id or comfyui_job_id.")
            return SCHEDULE_RETURN_ONLY_REFUSAL + why
        if not isinstance(data, dict):
            return "⚠️ task_data must be a JSON object"
        # Every key starting with `_` is core's: where the wake answers, who asked, its
        # source, its chain depth, its model (Zcode #154 P2). The model's are dropped here,
        # for every asker: a foreign asker could otherwise name `_reply_conversation_id` of
        # a chat made only of the owner's nodes, and the wake would run with that room's
        # class (all layers open) and post there. No owner-asked schedule targets another
        # chat today (nothing documents or uses it), so there is no owner exception.
        core_keys = sorted(k for k in data if isinstance(k, str) and k.startswith("_"))
        for key in core_keys:
            data.pop(key, None)
        if core_keys:
            log.info("schedule_task: dropped core field(s) the model gave in task_data: %s",
                     ", ".join(core_keys))
        dropped_note = (f" Fields starting with _ are set by core and were not used: "
                        f"{', '.join(core_keys)}." if core_keys else "")

        # A queue no processor runs would take the task and never run it, while
        # this answered «✓ Scheduled» (chat #114: a check_back on a per-alias
        # agent's own queue). Refused before any approval card is shown.
        if not ctx._agent.queue.is_running():
            return NO_TASK_PROCESSOR_REFUSAL
        reply_to = _wake_reply_address(ctx)
        if not reply_to:
            return NO_REPLY_ADDRESS_REFUSAL

        # Map priority string
        from ..task_queue import TaskPriority
        priority_map = {
            "critical": TaskPriority.CRITICAL,
            "high": TaskPriority.HIGH,
            "normal": TaskPriority.NORMAL,
            "low": TaskPriority.LOW,
        }
        task_priority = priority_map.get(priority.lower(), TaskPriority.NORMAL)

        music_return_note = ""
        if task_type == "check_back":
            conv = getattr(ctx, "current_task_id", None)
            depth = int(getattr(ctx, "check_back_depth", 0) or 0)

            # The cap is on the chain, not on the clock: a person asking again
            # starts a fresh chain, an agent postponing itself continues one.
            if depth >= _CHECK_BACK_MAX_DEPTH:
                return (
                    f"⚠️ Already came back {depth} time(s) on this chain — the limit is "
                    f"{_CHECK_BACK_MAX_DEPTH}. Say what is still unfinished and ask the "
                    f"user to trigger the next check."
                )

            # One pending wake-up per conversation. Ten queued "check the render"
            # is the failure this prevents, and it is a different failure from an
            # endless chain — hence a separate guard, not a bigger counter.
            queue = getattr(ctx._agent, "queue", None)
            existing = None
            for task in getattr(queue, "_queue", []) or []:
                if task.task_type != "check_back" or task.status != "pending":
                    continue
                if (task.data or {}).get("_reply_conversation_id") == conv:
                    existing = task
                    break
            if existing is not None:
                return (
                    f"⚠️ A check_back is already queued for this conversation "
                    f"({existing.id}, due {existing.scheduled_at or 'immediately'}). "
                    f"Cancel it first if this one should replace it."
                )

            # ADR-051 D49: a return to a music job this agent proposed and that is still
            # queued or running asks nothing. For local ComfyUI jobs, DPC wakes the agent
            # automatically on queue completion or immediate failure — do not queue an ETA-based
            # check_back timer or ask approval.
            if own_job_found:
                if own_comfy is not None:
                    log.info(
                        "check_back for ComfyUI job %s: automatic wake-once active, no timer queued",
                        own_comfy.job_id,
                    )
                    return (
                        f"✓ Automatic wake-on-completion is already active for ComfyUI job "
                        f"{own_comfy.job_id} — DPC will wake you once when your queued ComfyUI "
                        f"job(s) finish (or immediately on failure), with no timer or approval needed."
                        + dropped_note
                    )
                from .music import check_back_delay_s
                job_kind, job_id_key, job_ref = "music", "music_job_id", own_music.get("id")
                wake_text = music_return_text(own_music)
                computed_delay = check_back_delay_s(own_music)
                given_delay = delay_seconds
                given_text = any(k != job_id_key for k in data)
                data = {job_id_key: job_ref, "text": wake_text}
                delay_seconds = computed_delay
                ignored = []
                if given_delay != delay_seconds:
                    ignored.append(f"delay_seconds={given_delay}")
                if given_text:
                    ignored.append("the text and other task_data fields")
                music_return_note = (
                    f" A return to your own {job_kind} job {job_ref}: core set the delay "
                    f"({delay_seconds}s, the job's expected time on the card plus the cold start) and "
                    f"the wake text"
                    + (f"; what you gave ({', '.join(ignored)}) was not used." if ignored else "."))

            data["_check_back_depth"] = depth + 1

            # Owner's rule, 2026-08-04: a person approves before anything
            # enters the queue, so that what was scheduled — and for when — is
            # visible to a human before it runs. Fail-closed: an unanswered or
            # undeliverable request is a refusal, never a silent schedule.
            # A return to the agent's own unfinished job is the exception above.
            if own_job_found:
                job_ref = own_music.get("id") if own_music is not None else own_comfy.job_id
                log.info("check_back to the agent's own job %s: no approval asked", job_ref)
            elif _schedule_needs_approval(ctx):
                when = f"in {delay_seconds}s" if delay_seconds else "immediately"
                about = str(data.get("text") or data.get("message") or "")[:200]
                # A Stop while the card is up withdraws it, as it does the music job's and the
                # gate's (Zcode #92/#103): before, only a Kill did.
                approved, reason = _await_schedule_approval(
                    ctx, task_type=task_type, when=when, about=about, void_on_stop=True,
                )
                if not approved:
                    return f"⚠️ check_back was not scheduled — {reason}."

        # Inject reply routing so the executor knows where to send the result. Always the
        # context's (the chat the task was scheduled in), never the payload's: the model's
        # `_` keys were dropped above.
        # _reply_conversation_id: the conversation that triggered this schedule call,
        #   so streaming progress and the final result appear in the right chat.
        # _reply_telegram_chat_id: set when the trigger came from Telegram,
        #   so the result is sent back to that Telegram chat automatically.
        data["_reply_conversation_id"] = reply_to
        if getattr(ctx, "reply_telegram_chat_id", None):
            data["_reply_telegram_chat_id"] = ctx.reply_telegram_chat_id
        # _message_source: the task runs as the turn that scheduled it. Always the
        #   context's, never the payload's: the model must not name its own source.
        data["_message_source"] = getattr(ctx, "message_source", None)
        # _asker: who asked for the turn that scheduled it (ADR-053 Decision 2.9), so a wake
        #   keeps its asker and a flagged call in it asks the owner again. The context's,
        #   never the payload's, like the source; a row without one fails closed (D-g).
        data["_asker"] = _asker_record(ctx)

        # Schedule task
        task = ctx._agent.schedule_task(
            task_type=task_type,
            data=data,
            priority=task_priority,
            delay_seconds=delay_seconds,
        )

        return (f"✓ Scheduled task {task.id} (type={task_type}, priority={priority}, delay={delay_seconds}s)"
                + music_return_note + dropped_note)

    except Exception as e:
        return f"⚠️ Error scheduling task: {e}"


def get_task_status(ctx: ToolContext, task_id: str) -> str:
    """
    Get status of a scheduled task.

    Args:
        ctx: Tool context
        task_id: Task ID to check

    Returns:
        Task status information
    """
    try:
        if not hasattr(ctx, '_agent') or not hasattr(ctx._agent, 'queue'):
            return "⚠️ Task queue not available"

        task = ctx._agent.queue.get_task(task_id)
        if not task:
            return f"⚠️ Task not found: {task_id}"

        # A task's result and error quote whatever its run read: not shown on a turn that is
        # not the owner's (ADR-048; Zcode's review of ADR-053).
        if _not_owner(ctx) is not None:
            withheld = "(withheld: this turn is not the owner's)"
            return json.dumps({
                "id": task.id, "type": task.task_type, "status": task.status,
                "created_at": task.created_at, "scheduled_at": task.scheduled_at,
                "started_at": task.started_at, "completed_at": task.completed_at,
                "result": withheld if task.result else None,
                "error": withheld if task.error else None,
                "retry_count": task.retry_count,
            }, indent=2)

        return json.dumps({
            "id": task.id,
            "type": task.task_type,
            "status": task.status,
            "created_at": task.created_at,
            "scheduled_at": task.scheduled_at,
            "started_at": task.started_at,
            "completed_at": task.completed_at,
            "result": task.result[:200] if task.result else None,
            "error": task.error[:200] if task.error else None,
            "retry_count": task.retry_count,
        }, indent=2)

    except Exception as e:
        return f"⚠️ Error getting task status: {e}"


def register_task_type(
    ctx: ToolContext,
    task_type: str,
    description: str,
    execution_prompt: str,
    input_schema: str = "{}",
) -> str:
    """
    Register a custom task type with execution instructions.

    The agent will follow execution_prompt when the task runs,
    with task.data variables substituted into the prompt.

    IMPORTANT: Always register the task type BEFORE scheduling tasks of that type.

    Args:
        ctx: Tool context
        task_type: Unique identifier (e.g., "weather_report"). Use snake_case.
        description: What this task type does (human-readable)
        execution_prompt: Instructions for the agent to follow when executing.
                         Use {variable} placeholders that will be filled from task.data.
        input_schema: JSON schema for validating task.data (optional, as JSON string)

    Returns:
        Confirmation message with task type details

    Example:
        register_task_type(
            task_type="weather_report",
            description="Fetch and summarize weather for a location",
            execution_prompt="Fetch current weather for {location} and provide a summary.
                             Use web search if needed. Include temperature and conditions.",
            input_schema='{"type": "object", "properties": {"location": {"type": "string"}}}'
        )

        Then schedule: schedule_task("weather_report", '{"location": "New York"}', delay_seconds=60)
    """
    try:
        # Check if agent is available
        if not hasattr(ctx, '_agent'):
            return "⚠️ Agent not available in context"

        # Parse input schema
        try:
            schema = json.loads(input_schema) if input_schema else {}
        except json.JSONDecodeError:
            return "⚠️ input_schema must be valid JSON"

        # Validate task_type format
        if not task_type or not task_type.replace("_", "").isalnum():
            return "⚠️ task_type must be alphanumeric with underscores (e.g., 'weather_report')"

        # Check if it conflicts with built-in types
        from ..task_types import BUILTIN_TASK_TYPES
        if task_type in BUILTIN_TASK_TYPES:
            return f"⚠️ Cannot override built-in task type: {task_type}"

        # Register the task type
        definition = ctx._agent.register_task_type(
            task_type=task_type,
            description=description,
            execution_prompt=execution_prompt,
            input_schema=schema,
        )

        return json.dumps({
            "status": "registered",
            "task_type": definition.task_type,
            "description": definition.description,
            "input_schema": definition.input_schema,
            "message": f"✓ Task type '{task_type}' registered. You can now schedule tasks of this type."
        }, indent=2)

    except Exception as e:
        return f"⚠️ Error registering task type: {e}"


def list_task_types(ctx: ToolContext) -> str:
    """
    List all registered task types (custom and built-in).

    Args:
        ctx: Tool context

    Returns:
        JSON list of available task types with their descriptions
    """
    try:
        if not hasattr(ctx, '_agent'):
            return "⚠️ Agent not available in context"

        task_types = ctx._agent.list_task_types()

        result = {
            "task_types": [
                {
                    "task_type": tt,
                    "description": defn.description,
                    "input_schema": defn.input_schema,
                    "is_builtin": tt in ["chat", "improvement", "review"],
                }
                for tt, defn in task_types.items()
            ],
            "total": len(task_types),
        }

        return json.dumps(result, indent=2)

    except Exception as e:
        return f"⚠️ Error listing task types: {e}"


def unregister_task_type(ctx: ToolContext, task_type: str) -> str:
    """
    Unregister a custom task type.

    Args:
        ctx: Tool context
        task_type: Task type to unregister

    Returns:
        Confirmation message
    """
    try:
        if not hasattr(ctx, '_agent'):
            return "⚠️ Agent not available in context"

        # Check if it's a built-in type
        from ..task_types import BUILTIN_TASK_TYPES
        if task_type in BUILTIN_TASK_TYPES:
            return f"⚠️ Cannot unregister built-in task type: {task_type}"

        if ctx._agent.unregister_task_type(task_type):
            return f"✓ Task type '{task_type}' unregistered"
        else:
            return f"⚠️ Task type '{task_type}' not found"

    except Exception as e:
        return f"⚠️ Error unregistering task type: {e}"


# ---------------------------------------------------------------------------
# Extended Sandbox Tools (v0.16.0+)
# ---------------------------------------------------------------------------

def extended_path_read(ctx: ToolContext, path: str, offset: int | None = None, limit: int | None = None) -> str:
    """
    Read a file from an extended sandbox path (outside ~/.dpc/agent/).

    Requires the path to be configured in privacy_rules.json under
    dpc_agent.sandbox_extensions.read_only or read_write.

    Args:
        ctx: Tool context
        path: Absolute file path (must be in extended sandbox)
        offset: Start line (0-based). If provided, enables pagination.
        limit: Number of lines to return. Used with offset for pagination.

    Returns:
        File contents (paginated or full with truncation)
    """
    try:
        file_path = ctx.validate_extended_path(path, require_write=False)

        if not file_path.exists():
            return f"⚠️ File not found: {path}"

        if not file_path.is_file():
            return f"⚠️ Not a file: {path}"

        refusal = _refuse_unreadable(file_path, path)
        if refusal:
            return refusal

        content = _read_text_decoding_bom(file_path)
        return _paginate_content(content, path, offset, limit, fallback_truncate=100000)

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Error reading file: {e}"


def extended_path_write(ctx: ToolContext, path: str, content: str) -> str:
    """
    Write a file to an extended sandbox path (outside ~/.dpc/agent/).

    Requires the path to be configured in privacy_rules.json under
    dpc_agent.sandbox_extensions.read_write.

    Args:
        ctx: Tool context
        path: Absolute file path (must be in extended sandbox with write access)
        content: Content to write

    Returns:
        Confirmation message
    """
    try:
        file_path = ctx.validate_extended_path(path, require_write=True)

        # Create parent directories if needed
        file_path.parent.mkdir(parents=True, exist_ok=True)

        # Check content size
        if len(content) > 500000:
            return f"⚠️ Content too large ({len(content):,} chars). Maximum is 500,000 chars."

        file_path.write_text(content, encoding="utf-8")

        return f"✓ Wrote {len(content):,} chars to {path}"

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Error writing file: {e}"


def list_extended_sandbox_paths(ctx: ToolContext) -> str:
    """
    List all configured extended sandbox paths.

    Returns:
        Formatted list of allowed paths
    """
    try:
        audience = _not_owner(ctx)
        if audience is not None and "EXT" not in audience[1]:
            return ("⚠️ Extended paths are not listed on this turn: it is not the owner's, "
                    "and they are private to the owner.")
        paths = ctx.list_extended_paths()

        lines = ["## Extended Sandbox Paths\n"]

        if paths['read_only']:
            lines.append("### Read-Only Access:")
            for p in paths['read_only']:
                lines.append(f"  📖 {p}")
        else:
            lines.append("### Read-Only Access: (none configured)")

        if paths['read_write']:
            lines.append("\n### Read-Write Access:")
            for p in paths['read_write']:
                lines.append(f"  ✏️ {p}")
        else:
            lines.append("\n### Read-Write Access: (none configured)")

        if not paths['read_only'] and not paths['read_write']:
            lines.append("\n_To add extended paths, edit ~/.dpc/privacy_rules.json:_")
            lines.append("```json")
            lines.append('"dpc_agent": {')
            lines.append('  "sandbox_extensions": {')
            lines.append('    "read_only": ["C:\\\\Users\\\\you\\\\Documents\\\\notes"],')
            lines.append('    "read_write": ["C:\\\\Users\\\\you\\\\projects\\\\myapp"]')
            lines.append('  }')
            lines.append('}')
            lines.append("```")

        return "\n".join(lines)

    except Exception as e:
        return f"⚠️ Error listing paths: {e}"


# ---------------------------------------------------------------------------
# Search Tools (v0.16.0+)
# ---------------------------------------------------------------------------

import os
import re
import subprocess

# Content is read one file at a time and dropped, so the total cap bounds time,
# not memory; 64 MB covers the repository root once vendor trees are pruned.
SEARCH_MAX_FILE_BYTES = 1024 * 1024
SEARCH_MAX_TOTAL_BYTES = 64 * 1024 * 1024
SEARCH_FILES_TIMEOUT_SEC = 60
# Counting what was left unread is held to this after the read stops, so a found answer
# does not wait long for a number; a tree of 236k files counted in 11 s warm (2026-12-11).
SEARCH_COUNT_MAX_SEC = 15.0

# Never the target of a code search; searched only when `path` points inside one.
SEARCH_PRUNED_DIRS = frozenset({
    ".venv", "venv", "node_modules", ".git", "__pycache__", ".mypy_cache",
    ".pytest_cache", "target", "dist", "build",
})

_SEARCH_SKIPPED_SUFFIXES = frozenset({
    '.pyc', '.pyo', '.exe', '.dll', '.so', '.dylib',
    '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.ico',
    '.mp3', '.mp4', '.wav', '.avi', '.mkv', '.webm',
    '.zip', '.tar', '.gz', '.rar', '.7z', '.pdf',
    '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.db', '.sqlite', '.sqlite3',
})


def _search_walk(search_dir: Path, deadline: float = float("inf")) -> "_Walk":
    """The walk a search makes: vendor trees pruned unless `search_dir` is inside one."""
    prune = not any(part in SEARCH_PRUNED_DIRS for part in search_dir.parts)
    return _Walk(search_dir, deadline, prune=SEARCH_PRUNED_DIRS if prune else frozenset())


def _iter_search_candidates(search_dir: Path, include_pattern: str, walk: Optional["_Walk"] = None):
    """Yield (path, relative path) of text candidates in a stable walk order.

    `walk` carries the deadline (_search_walk); without one the walk has none."""
    pattern = include_pattern or "*"
    while pattern.startswith("**/"):
        # rglob treats a leading **/ as "any depth, including none"; match() does not.
        pattern = pattern[3:]
    for root, _dirnames, filenames in (walk if walk is not None else _search_walk(search_dir)):
        for name in filenames:
            file_path = root / name
            if file_path.suffix.lower() in _SEARCH_SKIPPED_SUFFIXES:
                continue
            rel_path = file_path.relative_to(search_dir)
            if pattern != "*" and not rel_path.match(pattern):
                continue
            yield file_path, rel_path


def _search_stop_note(reason: str, *, max_results: int, read_bytes: int, elapsed: float,
                      budget: float, call_secs: float, rest: int, rest_exact: bool,
                      first_unread, per_folder: Dict[str, int]) -> str:
    """Why the walk ended before the tree did, in numbers the agent can act on."""
    if reason == "read_limit":
        why = f"the {SEARCH_MAX_TOTAL_BYTES // (1024 * 1024)} MB read limit"
    elif reason == "result_limit":
        why = f"{max_results} results"
    else:
        why = (f"its {_secs(budget)} s time budget (this call is given up on at "
               f"{_secs(call_secs)} s, the rest is kept for the answer)")
    asides = [f"first unread: {first_unread}"] if first_unread is not None else []
    if rest_exact:
        more = f"before {rest} more files"
    elif rest:
        more = f"before at least {rest} more files"
        if reason != "time_budget":
            asides.append("counting the rest stopped when its time ran out")
    else:
        more = "before files it had no time to count"
    note = (f"the walk stopped at {why} after {elapsed:.1f} s and "
            f"{read_bytes / (1024 * 1024):.1f} MB read, {more}")
    if asides:
        note += f" ({'; '.join(asides)})"
    if reason != "result_limit":
        note += " — narrow `path` or `include_pattern`"
    return note + _seen_per_folder(per_folder, "files")


def search_files(ctx: ToolContext, pattern: str, path: str = "", max_results: int = 50, include_pattern: str = "*") -> str:
    """
    Search for a text pattern in files (grep-like functionality).

    Searches within the agent sandbox by default, or in extended sandbox paths
    if configured and allowed.

    Args:
        ctx: Tool context
        pattern: Regex pattern to search for
        path: Directory to search, or one file to search in (relative to sandbox, or
            absolute for extended); include_pattern does not apply to a file
        max_results: Maximum number of matches to return (default 50)
        include_pattern: Glob pattern for files to include (default "*" for all files)

    Returns:
        Search results with file:line:content format
    """
    try:
        # Determine search directory
        normalized = os.path.expanduser(path) if path.startswith("~") else path
        if normalized and os.path.isabs(normalized):
            # Absolute path - check extended sandbox
            search_dir = ctx.validate_extended_path(normalized, require_write=False)
        else:
            # Relative path - the sandbox, or a file of this agent's own chats
            search_dir = ctx.sandbox_or_chat_file(path) if path else ctx.agent_root
        relative = bool(path) and not (normalized and os.path.isabs(normalized))
        gate_path(ctx, search_dir, "searched", shown=path if relative else None)

        if not search_dir.exists():
            return f"⚠️ Directory not found: {path or 'sandbox root'}"

        # A file is searched as itself (Mike, 2026-12-11): agents named one file here in about
        # 8 % of calls and spent a round on "Not a directory".
        single_file = search_dir.is_file()
        if not single_file and not search_dir.is_dir():
            return f"⚠️ Neither a file nor a directory: {path}"
        if single_file and search_dir.suffix.lower() in _SEARCH_SKIPPED_SUFFIXES:
            return (f"⚠️ {path} is a binary type this search does not read: use read_document "
                    f"for a document, describe_image for an image")

        # Compile regex pattern
        try:
            regex = re.compile(pattern, re.IGNORECASE | re.MULTILINE)
        except re.error as e:
            return f"⚠️ Invalid regex pattern: {e}"

        matches = []
        files_searched = 0
        files_with_matches = 0
        total_bytes_read = 0
        skipped_large_files = 0
        unreadable_files = 0
        stop_reason = None  # "read_limit", "result_limit" or "time_budget"
        first_unread = None
        files_not_searched = 0
        rest_exact = True
        per_folder: Dict[str, int] = {}  # candidates seen per top folder, read or not
        closed_files = 0  # files this turn may not open (ADR-048), skipped unread
        # The owner's turn too: a group's knowledge folder is closed to it unless the
        # group is open (ADR-056 Decision 7), and a walk reaches it (Anti's review).
        gated = _not_owner(ctx) is not None or getattr(ctx, "open_groups", None) is not None

        def seen(rel_path) -> None:
            if len(rel_path.parts) > 1:
                per_folder[rel_path.parts[0]] = per_folder.get(rel_path.parts[0], 0) + 1

        budget, call_secs = walk_time_budget(SEARCH_FILES_TIMEOUT_SEC)
        started = _walk_clock()
        if single_file:
            # Named by the caller: include_pattern does not apply, and nothing is walked.
            walk = _search_walk(search_dir.parent, started + budget)
            candidates = iter([(search_dir, Path(search_dir.name))])
        else:
            walk = _search_walk(search_dir, started + budget)
            candidates = _iter_search_candidates(search_dir, include_pattern, walk)
        for file_path, rel_path in candidates:
            # Time first: a folder of files closed to this turn is skipped one by one too.
            if walk.past():
                stop_reason = "time_budget"
                rest_exact = False
                if not (gated and closed_to_this_turn(ctx, file_path)):
                    seen(rel_path)
                    first_unread = rel_path
                    files_not_searched = 1
                break
            if gated and closed_to_this_turn(ctx, file_path):
                closed_files += 1
                continue
            seen(rel_path)
            try:
                if not file_path.is_file():
                    continue
                file_size = file_path.stat().st_size
            except OSError:
                unreadable_files += 1
                continue
            if file_size > SEARCH_MAX_FILE_BYTES:
                skipped_large_files += 1
                continue
            if total_bytes_read + file_size > SEARCH_MAX_TOTAL_BYTES:
                stop_reason = "read_limit"
                first_unread = rel_path
                files_not_searched = 1
                break

            files_searched += 1

            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                unreadable_files += 1
                continue
            total_bytes_read += file_size  # bytes on disk, the unit the cap is checked in

            file_had_match = False
            for line_num, line in enumerate(content.splitlines(), 1):
                if regex.search(line):
                    display_line = line.strip()[:300]
                    if len(line.strip()) > 300:
                        display_line += "..."
                    matches.append(f"{rel_path}:{line_num}: {display_line}")
                    file_had_match = True
                    if len(matches) >= max_results:
                        break
            if file_had_match:
                files_with_matches += 1
            del content

            if len(matches) >= max_results:
                stop_reason = "result_limit"
                break
        else:
            if walk.cut:
                # The deadline passed while a directory was being listed.
                stop_reason = "time_budget"
                rest_exact = False

        if stop_reason in ("read_limit", "result_limit"):
            # Count the rest within the same budget, and briefly: a tree of hundreds of
            # thousands of files is not cheap to count (the 2026-12-11 incident).
            walk.deadline = min(walk.deadline, _walk_clock() + SEARCH_COUNT_MAX_SEC)
            for _file_path, rel_path in candidates:
                if walk.past():
                    walk.cut = True
                    break
                if gated and closed_to_this_turn(ctx, _file_path):
                    closed_files += 1
                    continue
                seen(rel_path)
                if first_unread is None:
                    first_unread = rel_path
                files_not_searched += 1
            if walk.cut:
                rest_exact = False

        stop_note = None
        if stop_reason is not None and not (
                stop_reason == "result_limit" and rest_exact and not files_not_searched):
            stop_note = _search_stop_note(
                stop_reason, max_results=max_results, read_bytes=total_bytes_read,
                elapsed=_walk_clock() - started, budget=budget, call_secs=call_secs,
                rest=files_not_searched, rest_exact=rest_exact, first_unread=first_unread,
                per_folder=per_folder)

        if not matches:
            if stop_note:
                msg = f"No matches for pattern '{pattern}' in the {files_searched} files searched; {stop_note}"
            else:
                msg = f"No matches found for pattern '{pattern}' in {files_searched} files"
            if skipped_large_files > 0:
                msg += f" ({skipped_large_files} large files skipped)"
            if unreadable_files > 0:
                msg += f" ({unreadable_files} files could not be read)"
            if closed_files:
                msg += f" ({closed_files} files skipped: this turn is not the owner's)"
            if single_file and skipped_large_files:
                msg += "; search_in_file reads a file of any size"
            return msg

        result = [f"## Search Results for '{pattern}'"]
        result.append(f"Found {len(matches)} matches in {files_with_matches} files (searched {files_searched} files)")
        if stop_note:
            result.append(f"_Note: {stop_note}_")
        if skipped_large_files > 0:
            result.append(f"_Note: {skipped_large_files} files >1MB were skipped to conserve memory_")
        if unreadable_files > 0:
            result.append(f"_Note: {unreadable_files} files could not be read_")
        if closed_files:
            result.append(f"_Note: {closed_files} files skipped: this turn is not the owner's_")
        result.append("")

        # Group by file for better readability
        current_file = None
        for match in matches:
            file_name = match.split(":")[0]
            if file_name != current_file:
                result.append(f"\n### {file_name}")
                current_file = file_name
            result.append(f"  {match.split(':', 1)[1]}")

        if len(matches) >= max_results:
            result.append(f"\n_... truncated at {max_results} results_")
        if single_file:
            result.append("\n_For lines of context around each match, use search_in_file._")

        return "\n".join(result)

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Search error: {e}"


SEARCH_IN_FILE_TIMEOUT_SEC = 30
SEARCH_IN_FILE_CHECK_EVERY = 2048  # lines between two looks at the clock


def search_in_file(ctx: ToolContext, pattern: str, file_path: str, context_lines: int = 2) -> str:
    """
    Search for a pattern in a specific file with context.

    Args:
        ctx: Tool context
        pattern: Regex pattern to search for
        file_path: Path to the file (relative to sandbox, or absolute for extended)
        context_lines: Number of lines to show before/after each match

    Returns:
        Matches with surrounding context
    """
    try:
        # Determine file path
        normalized = os.path.expanduser(file_path) if file_path.startswith("~") else file_path
        if os.path.isabs(normalized):
            # Absolute path - check extended sandbox
            full_path = ctx.validate_extended_path(normalized, require_write=False)
        else:
            # Relative path - the sandbox, or a file of this agent's own chats
            full_path = ctx.sandbox_or_chat_file(file_path)
        gate_path(ctx, full_path, "searched", shown=None if os.path.isabs(normalized) else file_path)

        if not full_path.exists():
            return f"⚠️ File not found: {file_path}"

        if not full_path.is_file():
            return f"⚠️ Not a file: {file_path}"

        # Compile regex
        try:
            regex = re.compile(pattern, re.IGNORECASE | re.MULTILINE)
        except re.error as e:
            return f"⚠️ Invalid regex pattern: {e}"

        # Streamed, not read whole: a file of any size answers within the call's time.
        from collections import deque
        budget, call_secs = walk_time_budget(SEARCH_IN_FILE_TIMEOUT_SEC)
        started = _walk_clock()
        context_lines = max(0, int(context_lines))
        before: deque = deque(maxlen=context_lines)
        blocks: list = []  # [lines, after-context still owed], in match order
        matches = []
        lines_read = 0
        stopped = False

        def shown(n: int, text: str, hit: bool) -> str:
            cut = text[:300] + ("..." if len(text) > 300 else "")
            return f"{'>>>' if hit else '   '} {n:4d}: {cut}"

        with open(full_path, encoding="utf-8", errors="ignore") as fh:
            for i, raw in enumerate(fh):
                if i % SEARCH_IN_FILE_CHECK_EVERY == 0 and _walk_clock() >= started + budget:
                    stopped = True
                    break
                line = raw.rstrip("\n")
                lines_read = i + 1
                for block in blocks:
                    block[0].append(shown(i + 1, line, False))
                    block[1] -= 1
                if regex.search(line):
                    blocks.append([[shown(n, t, False) for n, t in before]
                                   + [shown(i + 1, line, True)], context_lines])
                while blocks and blocks[0][1] <= 0:
                    matches.extend(blocks.pop(0)[0])
                before.append((i + 1, line))
        for block in blocks:
            matches.extend(block[0])

        stop_note = ""
        if stopped:
            size_mb = full_path.stat().st_size / (1024 * 1024)
            stop_note = (f"the search stopped at its {_secs(budget)} s time budget (this call is "
                         f"given up on at {_secs(call_secs)} s) after "
                         f"{_walk_clock() - started:.1f} s and {lines_read} lines of a "
                         f"{size_mb:.1f} MB file; the rest was not searched")

        if not matches:
            if stopped:
                return f"No matches for pattern '{pattern}' in the first {lines_read} lines of {file_path}; {stop_note}"
            return f"No matches found for pattern '{pattern}' in {file_path}"

        return (f"## Search in {file_path}\n" + "\n".join(matches)
                + (f"\n\n_Note: {stop_note}_" if stop_note else ""))

    except PermissionError as e:
        return f"⚠️ Access denied: {e}"
    except Exception as e:
        return f"⚠️ Search error: {e}"



# extract_knowledge and get_proposal_result tools removed (ADR-009, S33/S34).
# Agent saves knowledge via write_file() + discipline (P18 session closing ritual).
# Mike's Extract Knowledge button (knowledge_service.end_conversation_session) is unchanged.


# ---------------------------------------------------------------------------
# Tool Registry Export
# ---------------------------------------------------------------------------

def get_tools() -> List[ToolEntry]:
    """Export core tools for registry."""
    return [
        # File operations (unified read_file / write_file — S31)
        ToolEntry(
            name="read_file",
            schema={
                "name": "read_file",
                "description": "Read a text file (source, markdown, json, csv, logs, config). Relative paths read from sandbox, absolute paths are checked against firewall (sandbox_extensions). Supports line-based pagination via offset/limit for large files. Documents and images are refused with a pointer: PDF/DjVu use read_document, images use describe_image; office/ebook formats and archives are not read.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative path (sandbox; a conversations/<chat>/files/... path from a history marker opens as written) or absolute path (firewall-checked)"
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Start line (0-based). Enables pagination when provided."
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Number of lines to return. Use with offset for pagination."
                        }
                    },
                    "required": ["path"]
                }
            },
            handler=read_file,
            timeout_sec=30,
            default_enabled=True,
        ),

        ToolEntry(
            name="list_dir",
            schema={
                "name": "list_dir",
                "description": "List files in a directory. Relative paths list the agent sandbox; absolute paths are checked against firewall (sandbox_extensions). Use recursive=true to descend.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative path (sandbox, default '.') or absolute path (firewall-checked)",
                            "default": "."
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "List recursively",
                            "default": False
                        }
                    },
                    "required": []
                }
            },
            handler=list_dir,
            timeout_sec=LIST_DIR_TIMEOUT_SEC,
            default_enabled=True,
        ),

        ToolEntry(
            name="repo_delete",
            schema={
                "name": "repo_delete",
                "description": "Delete a file or directory from the agent sandbox. Use recursive=true for directories.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path relative to agent root to delete"
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "Delete directory and all contents (required for directories)",
                            "default": False
                        }
                    },
                    "required": ["path"]
                }
            },
            handler=repo_delete,
            timeout_sec=30,
            default_enabled=False,
        ),

        ToolEntry(
            name="write_file",
            schema={
                "name": "write_file",
                "description": "Write a file. Relative paths write to sandbox, absolute paths are checked against firewall (sandbox_extensions with write access).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative path (sandbox) or absolute path (firewall-checked)"
                        },
                        "content": {
                            "type": "string",
                            "description": "Content to write"
                        }
                    },
                    "required": ["path", "content"]
                }
            },
            handler=write_file,
            timeout_sec=30,
            is_code_tool=True,
            default_enabled=False,
        ),

        # Memory tools
        ToolEntry(
            name="update_scratchpad",
            schema={
                "name": "update_scratchpad",
                "description": "Update the agent's working memory (scratchpad). Use mode='deduplicate' to clean up duplicate content.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "Content to add to scratchpad (not required for deduplicate mode)"
                        },
                        "mode": {
                            "type": "string",
                            "description": "Update mode",
                            "enum": ["append", "prepend", "replace", "deduplicate"],
                            "default": "append"
                        }
                    },
                    "required": []
                }
            },
            handler=update_scratchpad,
            timeout_sec=10,
            default_enabled=True,
        ),

        ToolEntry(
            name="update_identity",
            schema={
                "name": "update_identity",
                "description": (
                    "Update a section of the agent's identity (self-understanding). "
                    "Automatically removes duplicate sections. "
                    "Use mode='deduplicate' to just clean up duplicates without adding content. "
                    "Provide commit_message in Conventional Commits format to describe why you made this change "
                    "(e.g. 'chore(identity): refine core values after security audit'). "
                    "You own this commit message — write it to reflect what actually changed and why."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "section": {
                            "type": "string",
                            "description": "Section name (e.g., 'values', 'goals', 'beliefs', 'Operational Protocols')"
                        },
                        "content": {
                            "type": "string",
                            "description": (
                                "Section content, text only. The tool writes the '## <section>' header "
                                "itself, so the content must not carry '## ' heading lines (a leading one "
                                "is dropped, one inside the text rejects the call): call once per section."
                            )
                        },
                        "mode": {
                            "type": "string",
                            "description": "Update mode",
                            "enum": ["replace", "append", "merge", "deduplicate"],
                            "default": "replace"
                        },
                        "commit_message": {
                            "type": "string",
                            "description": (
                                "Conventional Commits message for this change: type(scope): description. "
                                "E.g. 'chore(identity): refine core values after coevolution task'. "
                                "Omit to use the default."
                            )
                        }
                    },
                    "required": ["section"]
                }
            },
            handler=update_identity,
            timeout_sec=IDENTITY_TOOL_TIMEOUT_SEC,
            default_enabled=False,
        ),

        ToolEntry(
            name="deduplicate_identity",
            schema={
                "name": "deduplicate_identity",
                "description": "Remove duplicate sections from the agent's identity file. Use this to clean up when identity.md has grown too large with repeated content.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            },
            handler=deduplicate_identity,
            timeout_sec=IDENTITY_TOOL_TIMEOUT_SEC,
            default_enabled=False,
        ),

        ToolEntry(
            name="chat_history",
            schema={
                "name": "chat_history",
                "description": "Read recent conversation messages (user and assistant turns) from the current session's history",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of entries",
                            "default": 10,
                            "minimum": 1,
                            "maximum": 100
                        },
                        "include_internals": {
                            "type": "boolean",
                            "description": "Include thinking and streaming_raw blocks in output",
                            "default": False
                        },
                        "include_tool_calls": {
                            "type": "boolean",
                            "description": (
                                "Include the past tool calls of this node's agents in this chat "
                                "(yours, and in a group those of this node's other agents) under "
                                "each assistant message: tool name, arguments, a short output "
                                "and the round. Arguments and output are cut to 300 chars, at "
                                "most 20 calls per message; every cut is stated. Whatever the limit, "
                                f"at most {CHAT_HISTORY_TOOL_CALLS_MESSAGES} messages and "
                                f"{CHAT_HISTORY_TOOL_CALLS_TOTAL} calls are read, the newest; "
                                f"a larger limit is lowered to that and the output says so."
                            ),
                            "default": False
                        }
                    },
                    "required": []
                }
            },
            handler=chat_history,
            timeout_sec=10,
            default_enabled=True,
        ),

        # Knowledge tools (knowledge_read/knowledge_write removed — use read_file/write_file)
        ToolEntry(
            name="knowledge_list",
            schema={
                "name": "knowledge_list",
                "description": "List all knowledge base topics",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            },
            handler=knowledge_list,
            timeout_sec=10,
            default_enabled=True,
        ),

        ToolEntry(
            name="get_task_board",
            schema={
                "name": "get_task_board",
                "description": (
                    "Read your Agent Progress Board — task history and learning progress "
                    "visible to both you and the user in the DPC desktop UI. "
                    "Use at the start of a learning session to review where you left off, "
                    "or before scheduling a task to see what is already queued. "
                    "Also documents the required format for updating your learning progress "
                    "in knowledge/llm_learning_schedule.md."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            },
            handler=get_task_board,
            timeout_sec=15,
            default_enabled=True,
        ),

        # extract_knowledge + get_proposal_result removed (ADR-009, S34)

        # DPC integration
        ToolEntry(
            name="get_dpc_context",
            schema={
                "name": "get_dpc_context",
                "description": "Read the user's DPC personal context (profile, preferences; knowledge and commit history are counted, with where to read them when you may) or device context, as JSON clipped with a marker when too long. Neither is in your prompt; this tool is how you see them.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "context_type": {
                            "type": "string",
                            "description": "Type of context to read",
                            "enum": ["personal", "device"],
                            "default": "personal"
                        }
                    },
                    "required": []
                }
            },
            handler=get_dpc_context,
            timeout_sec=10,
            default_enabled=True,
        ),

        # Task queue tools
        ToolEntry(
            name="schedule_task",
            schema={
                "name": "schedule_task",
                "description": "Schedule a task for future or background execution. To come back to your own work later — a render, a build, a long job — use task_type='check_back' with task_data={\"text\": \"what to check and how\"} and delay_seconds: it wakes you up so you can actually look, and answers in this same conversation. You may chain at most 3 of them; after that report what is unfinished and ask the user. Note that 'reminder' does NOT wake you — it only re-sends text, with no LLM, to avoid re-scheduling loops. For custom tasks: 1) First call register_task_type to define execution instructions, 2) Then call schedule_task. For 'chat' tasks: task_data must include 'text' field with the message to process.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_type": {
                            "type": "string",
                            "description": "Type of task. Built-in: 'check_back' (wake yourself up later to check on something and answer here — this is the one for 'I'll look again in 20 minutes'), 'chat' (LLM conversation), 'reminder' (direct message delivery, NO LLM — a notification, it cannot check anything), 'improvement' (self-improvement), 'review' (code review). Custom: any type registered via register_task_type."
                        },
                        "task_data": {
                            "type": "string",
                            "description": "JSON string with task payload. For 'check_back' and 'chat' tasks: {\"text\": \"what to do when you wake up\"}. For 'reminder' tasks: {\"message\": \"reminder text\"}. For custom types: match the input_schema defined in register_task_type."
                        },
                        "delay_seconds": {
                            "type": "integer",
                            "description": "Delay before execution in seconds",
                            "default": 0,
                            "minimum": 0
                        },
                        "priority": {
                            "type": "string",
                            "description": "Task priority",
                            "enum": ["critical", "high", "normal", "low"],
                            "default": "normal"
                        }
                    },
                    "required": ["task_type", "task_data"]
                }
            },
            handler=schedule_task,
            # A check_back waits for a person, so the tool must outlive the
            # wait it performs. At 10s it timed out before anyone could reach
            # the card — the agent got TOOL_TIMEOUT while the approval was
            # still on screen, and the task landed in the queue anyway because
            # a timed-out tool keeps running in its thread. Derived, not typed,
            # so the two cannot drift apart again.
            timeout_sec=_SCHEDULE_APPROVAL_TTL_SECONDS + 30,
            default_enabled=False,
        ),

        ToolEntry(
            name="get_task_status",
            schema={
                "name": "get_task_status",
                "description": "Get status of a scheduled task",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "Task ID to check"
                        }
                    },
                    "required": ["task_id"]
                }
            },
            handler=get_task_status,
            timeout_sec=10,
            default_enabled=True,
        ),

        # Task type management tools
        ToolEntry(
            name="register_task_type",
            schema={
                "name": "register_task_type",
                "description": "Register a custom task type with execution instructions. The agent will follow the execution_prompt when tasks of this type run. MUST call this BEFORE scheduling tasks of a custom type.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_type": {
                            "type": "string",
                            "description": "Unique identifier (e.g., 'weather_report'). Use snake_case."
                        },
                        "description": {
                            "type": "string",
                            "description": "What this task type does (human-readable)"
                        },
                        "execution_prompt": {
                            "type": "string",
                            "description": "Instructions for the agent to follow. Use {variable} placeholders that will be filled from task.data"
                        },
                        "input_schema": {
                            "type": "string",
                            "description": "JSON schema for validating task.data (optional, as JSON string)",
                            "default": "{}"
                        }
                    },
                    "required": ["task_type", "description", "execution_prompt"]
                }
            },
            handler=register_task_type,
            timeout_sec=10,
            default_enabled=False,
        ),

        ToolEntry(
            name="list_task_types",
            schema={
                "name": "list_task_types",
                "description": "List all registered task types (custom and built-in)",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            },
            handler=list_task_types,
            timeout_sec=5,
            default_enabled=True,
        ),

        ToolEntry(
            name="unregister_task_type",
            schema={
                "name": "unregister_task_type",
                "description": "Unregister a custom task type",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_type": {
                            "type": "string",
                            "description": "Task type to unregister"
                        }
                    },
                    "required": ["task_type"]
                }
            },
            handler=unregister_task_type,
            timeout_sec=5,
            default_enabled=False,
        ),

        # Extended sandbox tools (v0.16.0+ — read/write/list merged into read_file/write_file/list_dir)
        ToolEntry(
            name="list_extended_sandbox_paths",
            schema={
                "name": "list_extended_sandbox_paths",
                "description": "List all configured extended sandbox paths (paths outside ~/.dpc/agent/ that the agent can access)",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            },
            handler=list_extended_sandbox_paths,
            timeout_sec=5,
            default_enabled=True,
        ),

        # Search tools (v0.16.0+)
        ToolEntry(
            name="search_files",
            schema={
                "name": "search_files",
                "description": "Search for a text/regex pattern in files (grep-like). Searches sandbox by default, or extended paths if absolute path given. Stops before its timeout and says how many files it searched, why it stopped and how many were left.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {
                            "type": "string",
                            "description": "Regex pattern to search for"
                        },
                        "path": {
                            "type": "string",
                            "description": "Directory to search, or one file to search in (relative to sandbox, or absolute for extended)",
                            "default": ""
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Maximum matches to return",
                            "default": 50,
                            "minimum": 1,
                            "maximum": 200
                        },
                        "include_pattern": {
                            "type": "string",
                            "description": "Glob pattern for files (e.g., '*.py', '*.md')",
                            "default": "*"
                        }
                    },
                    "required": ["pattern"]
                }
            },
            handler=search_files,
            timeout_sec=SEARCH_FILES_TIMEOUT_SEC,
            default_enabled=True,
        ),

        ToolEntry(
            name="search_in_file",
            schema={
                "name": "search_in_file",
                "description": "Search for a pattern in a specific file with surrounding context",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {
                            "type": "string",
                            "description": "Regex pattern to search for"
                        },
                        "file_path": {
                            "type": "string",
                            "description": "File path (relative to sandbox, or absolute for extended)"
                        },
                        "context_lines": {
                            "type": "integer",
                            "description": "Lines to show before/after match",
                            "default": 2,
                            "minimum": 0,
                            "maximum": 10
                        }
                    },
                    "required": ["pattern", "file_path"]
                }
            },
            handler=search_in_file,
            timeout_sec=SEARCH_IN_FILE_TIMEOUT_SEC,
            default_enabled=True,
        ),

        # Memory search (ADR-010)
        ToolEntry(
            name="memory_search",
            schema={
                "name": "memory_search",
                "description": "Search across knowledge base and memory using hybrid BM25 + semantic search",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query"
                        },
                        "top_k": {
                            "type": "integer",
                            "description": "Max results to return",
                            "default": 5,
                            "maximum": 20
                        }
                    },
                    "required": ["query"]
                }
            },
            handler=memory_search,
            timeout_sec=60,
            default_enabled=True,
        ),

    ]


# ---------------------------------------------------------------------------
# ADR-053: the tools here that ask the owner when someone else asked for the turn
# ---------------------------------------------------------------------------

def _write_file_approval(ctx: ToolContext, args: Dict[str, Any]):
    """write_file: a path the tool would refuse (closed to the turn, outside the sandbox
    and its grants) is refused before any card; otherwise the card names the resolved
    path and the size."""
    from ..owner_approval import Ask, Refuse
    path = str(args.get("path") or "")
    try:
        resolved = _resolve_file_path(ctx, path, require_write=True)
    except PermissionError as e:
        return Refuse(f"⚠️ Not written: {e}")
    except (OSError, ValueError):
        return Ask(f"write to {path}")
    content = args.get("content")
    size = len(content) if isinstance(content, str) else 0
    return Ask(f"write {size} characters to {resolved}")


def _repo_delete_approval(ctx: ToolContext, args: Dict[str, Any]):
    """repo_delete: refused before any card where the tool refuses; else the resolved path."""
    from ..owner_approval import Ask, Refuse
    path = str(args.get("path") or "")
    try:
        target = gate_path(ctx, ctx.repo_path(path), "deleted")
    except PermissionError as e:
        return Refuse(f"⚠️ Not deleted: {e}")
    except (OSError, ValueError):
        return Ask(f"delete {path}")
    how = "the folder and everything in it" if args.get("recursive") else "the file"
    return Ask(f"delete {how}: {target}")


def _schedule_task_approval(ctx: ToolContext, args: Dict[str, Any]):
    """schedule_task: a check_back asks on its own card (D-b), the return to the agent's own
    unfinished music job asks nothing (D-e), and a music-return-only schedule_task takes
    nothing but that return. Any other task type gets the gate's card."""
    from ..owner_approval import Ask, Exempt, ToolAsks, clip
    if getattr(ctx, "schedule_task_music_return_only", False):
        return Exempt("music-return-only: the tool takes nothing but a return to an own music job")
    task_type = str(args.get("task_type") or "")
    try:
        data = json.loads(args.get("task_data") or "")
    except (TypeError, ValueError):
        return Exempt("task_data is not JSON, which the tool refuses with nothing queued")
    if task_type == "check_back":
        from .comfyui import own_comfyui_job_to_return_to
        from .music import own_music_job_to_return_to
        try:
            if own_music_job_to_return_to(ctx, data) is not None:
                return Exempt("a return to the agent's own unfinished music job (ADR-051 D49)")
            if own_comfyui_job_to_return_to(ctx, data) is not None:
                return Exempt("a return to the agent's own unfinished ComfyUI job (ADR-051 D49)")
        except Exception:
            log.debug("own job lookup failed; check_back asks", exc_info=True)
        return ToolAsks()
    delay = args.get("delay_seconds") or 0
    text = ""
    if isinstance(data, dict):
        text = str(data.get("text") or data.get("message") or "")
    when = f"in {delay}s" if delay else "immediately"
    return Ask(clip(f"schedule a {task_type or 'task'} {when}" + (f": {text}" if text else "")))


_get_core_tools_unflagged = get_tools


def get_tools() -> List[ToolEntry]:  # noqa: F811 (the flags of ADR-053 on the list above)
    """Export core tools for registry, the writes flagged (ADR-053 2.5)."""
    from .registry import mark_owner_approval
    return mark_owner_approval(_get_core_tools_unflagged(), {
        "write_file": _write_file_approval,
        "repo_delete": _repo_delete_approval,
        "schedule_task": _schedule_task_approval,
        "register_task_type": None,
        "unregister_task_type": None,
    }, budget_holds_approval=("schedule_task",))
