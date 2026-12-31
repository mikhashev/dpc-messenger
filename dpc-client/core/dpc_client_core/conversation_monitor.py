"""
Conversation Monitor - Phase 4.2

Monitors group chat conversations in real-time to detect knowledge-worthy content
and propose knowledge commits. Uses AI to analyze conversation patterns and
detect consensus signals.
"""

import asyncio
import functools
import logging
import json
import hashlib
import os
import uuid
from pathlib import Path
from typing import List, Dict, Any, Optional, Set
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dpc_protocol.pcm_core import PersonalContext, KnowledgeEntry, KnowledgeSource

from . import knowledge_routing
from . import conversation_paths
from . import rejected_records
from .managers import kv_snapshots
from .managers.llama_server_supervisor import BackgroundCallSkipped, a_background_call, card_queue_refusal_in
from .p2p_manager import peer_proof
from .resource_snapshot import async_log_operation_resources
from .sent_file_status import without_local_path, without_sent_status


def atomic_write_text(path: Path, text: str) -> None:
    """Replace a file in one step and sync its contents before publishing it.

    A temp file in the same folder and `os.replace`. Windows refuses the replace
    while a reader holds the target, so it is retried briefly before giving up.
    The file is fsynced before the replace; the folder is fsynced afterward on
    POSIX so a power loss cannot lose the new name after a successful save.
    """
    import tempfile
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                _fsync_history_directory(path.parent)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _fsync_history_directory(folder: Path) -> None:
    """Best-effort sync of a replaced history's directory entry on POSIX."""
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError as exc:
        logger.debug("conversation history folder %s could not be opened for fsync: %s", folder, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.debug("conversation history folder %s could not be fsynced: %s", folder, exc)
    finally:
        os.close(fd)


# Conversations whose history is kept in their folder unless the person turns
# it off. `ai_` joined on 2026-10-19: until then an AI chat's only copy was the
# WebView's localStorage, outside ~/.dpc (Mike's call: the backend owns chat
# histories). `local_ai` stays out — it was never stored anywhere, and making
# the built-in scratch chat permanent is a separate decision.
PERSISTED_BY_DEFAULT_PREFIXES = ("group-", "agent_", "discord-", "ai_")

# Why an agent's turn ended without an answer, on the assistant record that
# closes it (Mike's call, 2026-10-27). Closed: the loop sets one of these in the
# branch that knows why it exits, and a record without the field is an answer.
# Such a record stays in the history and is replayed, so the prompt never holds
# two user turns in a row, but it is no material for knowledge or sleep. Outside
# chain_hash and the signed preimage: the bytes of an answer stay what they were.
TURN_END_VALUES = frozenset({"stopped", "killed", "failed", "refused", "guard"})


def chain_hash_for(message: Dict[str, Any], prev_hash: str) -> str:
    """The local chain hash of a message, given its predecessor's.

    One definition. The same expression was written out at three call sites —
    the add path, the loader's verification and the loader's one-time rebuild —
    and a chain formula that exists in several copies is a formula that will
    eventually disagree with itself.
    """
    chain_input = (
        f"{message.get('msg_index', '')}|{message.get('id', '')}|{message.get('role', '')}"
        f"|{message.get('sender_name', '') or ''}|{message.get('content', '') or ''}"
        f"|{message.get('timestamp', '') or ''}|{prev_hash}"
    )
    return hashlib.sha256(chain_input.encode("utf-8")).hexdigest()


def rechain(messages: List[Dict[str, Any]]) -> None:
    """Renumber and re-hash a whole history in place, from genesis."""
    prev_hash = "genesis"
    for i, m in enumerate(messages):
        m["msg_index"] = i + 1
        m["chain_hash"] = chain_hash_for(m, prev_hash)
        prev_hash = m["chain_hash"]


def _names_a_file_here(path: Any) -> bool:
    """Whether `path` names anything on this disk (a file or a folder)."""
    try:
        return Path(path).exists()
    except (OSError, ValueError, TypeError):
        return False


def _plain_file_name(name: Any) -> bool:
    """Whether `name` is one path component: no folder, no drive, not `.` or `..`."""
    if not isinstance(name, str) or name.strip(". ") == "":
        return False
    try:
        candidate = Path(name)
    except (TypeError, ValueError):
        return False
    return (candidate.name == name and not candidate.drive and not candidate.anchor
            and "/" not in name and "\\" not in name)


def attachment_matches(att: Dict[str, Any], filename: Optional[str],
                       size_bytes: Optional[int], file_hash: Optional[str]) -> bool:
    """Same file: same name, then the hash when both sides have a real one,
    else the size. A sender's own record carries no transfer id, and no hash
    until its file has been hashed (`note_attachment_hash`) or when it was
    written before that existed, so then the size is what it is matched on."""
    if not filename or att.get("filename") != filename:
        return False
    mine = att.get("hash")
    if mine and mine != "none" and file_hash and file_hash != "none":
        return mine == file_hash
    return att.get("size_bytes") == size_bytes


def note_attachment_hash(history: List[Dict[str, Any]], message_id: str, filename: str,
                         size_bytes: Optional[int], file_hash: Optional[str],
                         file_description: Optional[Dict[str, Any]] = None) -> bool:
    """Write the file's content hash on the attachment of record `message_id`.

    For the sender's own record of a file it sent (`send_group_file`), written
    before the file was hashed: the hash is noted once it is known, so a node
    that later requests the file (FILE_REQUEST) checks the bytes it gets
    against the hash and not only against the name and size.

    Safe for integrity: no attachment field is inside the signed preimage
    (`message_content_hash`, specs/dptp_v1.md §4.1) or the local `chain_hash`
    (`chain_hash_for`), so patching it after the record was signed and chained
    leaves both verifying, as `attach_received_file` already relies on. It
    follows that the attachment hash is not signed by the author either: like
    the filename and size beside it, a node takes it from whoever synced the
    record to it.

    The attachment is the one of that name and size; a hash it already carries
    is never replaced. Returns True when the hash was written.

    With `file_description` (the author's signed description, ADR-047 phase 1,
    for this same hash) it is written beside the hash, unless the attachment
    already holds one: the author's record then re-serves it to whoever asks
    for the file. Unsigned by the record as the hash is, but signed by itself.
    True also when only the description was written, beside a hash already there.
    """
    if not file_hash or file_hash == "none":
        return False
    if file_description and file_description.get("hash") != file_hash:
        file_description = None
    for record in history:
        if record.get("id") != message_id:
            continue
        for att in record.get("attachments") or ():
            if not isinstance(att, dict) or att.get("filename") != filename:
                continue
            if size_bytes is not None and att.get("size_bytes") != size_bytes:
                continue
            current = att.get("hash")
            if current and current != "none":
                if current != file_hash:
                    logger.warning("Record %s already names another hash for %s; kept",
                                   message_id, filename)
                    return False
                if file_description and not att.get("file_description"):
                    att["file_description"] = dict(file_description)
                    return True
                return False
            att["hash"] = file_hash
            if file_description and not att.get("file_description"):
                att["file_description"] = dict(file_description)
            return True
    return False


def description_fits_record(description: Any, record: Optional[Dict[str, Any]]) -> bool:
    """Whether an author's file description is the one of `record` (ADR-047 phase 1).

    Its author is the record's author and its `message_id` the record's id, so
    a description is never filed under another message. A one-to-one record
    keeps an id of each side's own, so a one-to-one description fits no
    record but the author's here: the receiver writes it on its own note of
    the transfer, never by a merge (`ConversationMonitor._keeps_file_description`
    compares the author alone there).
    """
    if not isinstance(description, dict) or not isinstance(record, dict):
        return False
    if description.get("sender_node_id") != record.get("sender_node_id"):
        return False
    return description.get("message_id") == record.get("id")


def without_file_verdicts(record: Dict[str, Any]) -> Dict[str, Any]:
    """`record` with no `file_verdict` on its attachments; the record itself when none has one.

    The verdict on an author's file description (ADR-047 phase 1) is this
    node's own, computed on use: one that arrives with a record is whatever
    the exporting node wrote, and is never trusted. A copy, so the arriving
    dict is not changed under its caller.
    """
    attachments = record.get("attachments")
    if not isinstance(attachments, list) or not any(
            isinstance(att, dict) and "file_verdict" in att for att in attachments):
        return record
    return dict(record, attachments=[
        {k: v for k, v in att.items() if k != "file_verdict"} if isinstance(att, dict) else att
        for att in attachments])


def merge_received_attachment(target: Dict[str, Any], source: Dict[str, Any],
                              record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Fold what a completed transfer knows into the sender's attachment.

    Path, hash, transfer id and status are the transfer's; a thumbnail or
    dimensions the sender's copy already carries are kept.

    The author's signed `file_description` and this node's `file_verdict` on
    it (ADR-047 phase 1) are folded in only with `record`, the record the
    attachment belongs to, when the description is that record's author's for
    that record (`description_fits_record`), was not rejected here, and the
    attachment holds none yet, or holds one this node has not verified while
    `source`'s is verified: a description that came with a synced record may be
    a stranger's junk under the author's name, and keeping it over the one
    this node checked would have it re-served (found in review by a fresh
    subagent, 2026-11-20).
    """
    # `content_verified: False`: a file requested for a record with no content
    # hash, taken on its name and size alone (managers/file_request.py).
    for key in ("file_path", "hash", "transfer_id", "size_mb", "size_bytes",
                "status", "mime_type", "voice_metadata", "content_verified"):
        value = source.get(key)
        if value in (None, ""):
            continue
        if key == "hash" and value == "none" and target.get("hash"):
            continue
        target[key] = value
    for key in ("thumbnail", "dimensions"):
        if not target.get(key) and source.get(key):
            target[key] = source[key]
    description = source.get("file_description")
    if (record is not None and description and source.get("file_verdict") != "rejected"
            and description_fits_record(description, record)):
        if not target.get("file_description"):
            target["file_description"] = description
            target["file_verdict"] = source.get("file_verdict")
        elif target.get("file_description") == description and source.get("file_verdict"):
            target["file_verdict"] = source["file_verdict"]
        elif source.get("file_verdict") == "verified" and target.get("file_verdict") != "verified":
            target["file_description"] = description
            target["file_verdict"] = "verified"
    return target


def _local_node_id_from_disk() -> Optional[str]:
    """This node's id as the identity file states it, or None when there is none.

    The free digest path has no roster to read the local node id off, but it
    has the same disk `peek_group_messages` reads the history from. Read at
    call time and not cached, for the reason `signing.py` gives: tests point
    `Path.home()` at their own directory, and a module-level cache filled by an
    earlier test hands the next one the wrong identity.
    """
    try:
        from dpc_protocol.paths import dpc_home
        path = dpc_home() / "node.id"
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8").strip() or None
    except OSError as exc:  # an unreadable identity file is not a crash
        logger.debug("Could not read node.id: %s", exc)
        return None


def is_local_file_note(record: Dict[str, Any], local_node_id: Optional[str]) -> bool:
    """A record this node wrote *about* a peer's file: attributed to the peer,
    signed by us.

    The one predicate for that shape, so the export and the digest cannot
    disagree about it: a record the export refuses to ship must not be
    advertised either, or the peer asks for a hash nobody can deliver and the
    difference never closes.

    With no `local_node_id` nothing is a note: two of the three parts of the
    shape are "signed by us" and "not authored by us", so without knowing who
    we are, a peer's genuine record is indistinguishable from our note about
    it, and filtering on a guess would drop real history from both sides.

    The third part is the file. "Signed by us, attributed to somebody else" is
    also what this node stores for a message it did not write but did have to
    sign: one bridged in from Telegram, which `telegram_coordinator` attributes
    to `telegram-bot-<chat_id>`, and a peer's group message that arrived
    unsigned or under a preimage this build cannot recompute, which
    `group_handler._authenticate_author` hands on with no signature fields.
    Neither says anything about a file and neither carries an attachment, so
    the attachment is what tells them from a note — `_drop_local_file_note`
    already matches on one, and a note with no attachment would be a note about
    nothing.

    It does not separate a note from a *bridged* message that carries a file;
    by shape those are the same record, and only a mark made where the note is
    written can part them. `note_local_file_record` is that mark and is not
    enough on its own: it lives in memory, so it is empty after a restart, and
    `file_transfer_manager` fills it for group transfers only.
    """
    return bool(local_node_id) and record.get("signer_node_id") == local_node_id \
        and record.get("sender_node_id") not in (None, local_node_id) \
        and bool(record.get("attachments"))


LIVE_HISTORY_BOUNDARY_KEY = "live_history_boundary"
# How far ahead of our clock a peer's boundary may be before it is ignored.
BOUNDARY_CLOCK_SKEW = timedelta(minutes=5)


def parse_moment(value: Any) -> Optional[datetime]:
    """An ISO-8601 moment as an aware UTC datetime, or None when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def is_before_boundary(record: Dict[str, Any], boundary: Optional[str]) -> bool:
    """True when the record is dated before the boundary.

    A record with no readable timestamp is inside every window (ADR-037,
    amendment 2026-09-23): it cannot be placed, and leaving it out would hide it.
    """
    limit = parse_moment(boundary)
    if limit is None:
        return False
    moment = parse_moment(record.get("timestamp"))
    return moment is not None and moment < limit


def later_boundary(*boundaries: Optional[str]) -> Optional[str]:
    """The latest of the given boundaries; absent or unreadable ones are ignored."""
    best, best_moment = None, None
    for b in boundaries:
        moment = parse_moment(b)
        if moment is not None and (best_moment is None or moment > best_moment):
            best, best_moment = b, moment
    return best


def same_moment(a: Optional[str], b: Optional[str]) -> bool:
    """Two boundaries name the same window; None only equals None."""
    return parse_moment(a) == parse_moment(b)


def accepted_peer_boundary(value: Any, conversation_id: str = "",
                           peer: str = "") -> Optional[str]:
    """A peer's advertised boundary, or None when it must not be used.

    One later than our clock (with some skew) is ignored: taken at its word it
    would empty the window and hide every later divergence for good (ADR-038,
    amendment 2026-09-23, rule 5).
    """
    moment = parse_moment(value)
    if moment is None:
        if value is not None:
            logger.debug(
                "Ignoring unreadable live-history boundary %r from %s for %s",
                value, str(peer)[:20], conversation_id,
            )
        return None
    if moment > datetime.now(timezone.utc) + BOUNDARY_CLOCK_SKEW:
        logger.warning(
            "Ignoring live-history boundary %s from %s for %s: it lies in the future",
            value, str(peer)[:20], conversation_id,
        )
        return None
    return value


def live_history_boundary_of(conversation_id: str) -> Optional[str]:
    """This node's own boundary for a conversation, read from disk without a monitor."""
    from dpc_protocol.paths import dpc_home
    base = dpc_home() / "conversations"
    try:
        store_dir = conversation_paths.resolve_store_dir(base, conversation_id)
    except (OSError, ValueError) as exc:
        logger.debug("Could not read the boundary of %s: %s", conversation_id, exc)
        return None
    return live_history_boundary_in(store_dir)


def live_history_boundary_in(store_dir: Path) -> Optional[str]:
    """The boundary kept in a conversation folder's settings.json, if any."""
    path = store_dir / "settings.json"
    try:
        if not path.exists():
            return None
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        logger.debug("Could not read the boundary in %s: %s", store_dir, exc)
        return None
    value = data.get(LIVE_HISTORY_BOUNDARY_KEY) if isinstance(data, dict) else None
    return value if parse_moment(value) is not None else None


def history_status_for(conversation_id: str, monitor: Any = None,
                       since: Optional[str] = None) -> Dict[str, Any]:
    """The GROUP_HISTORY_STATUS payload for one conversation.

    One builder for every sender. The digest covers the window formed by this
    node's boundary and `since` (the peer's, when known); `digest_since` names
    that window so the receiver can tell whether the two digests are comparable.
    """
    if monitor is not None and hasattr(monitor, "compute_history_hash"):
        boundary = getattr(monitor, "live_history_boundary", None)
        window = later_boundary(boundary, since)
        history_hash = monitor.compute_history_hash()
        count = len(monitor.message_history)
        digest = monitor.history_digest(since=window) if window else monitor.history_digest()
    else:
        messages = ConversationMonitor.peek_group_messages(conversation_id)
        boundary = live_history_boundary_of(conversation_id)
        window = later_boundary(boundary, since)
        history_hash = ConversationMonitor.history_hash_for(messages)
        count = len(messages)
        digest = digest_for(messages, since=window)
    return {
        "group_id": conversation_id,
        "history_hash": history_hash,
        "message_count": count,
        "history_digest": digest,
        LIVE_HISTORY_BOUNDARY_KEY: boundary,
        "digest_since": window,
    }


def digest_for(messages: List[Dict[str, Any]],
               local_node_id: Optional[str] = None,
               since: Optional[str] = None) -> Dict[str, Any]:
    """Per-author counts and digests over a message list.

    A free function so a node can advertise what it holds without loading the
    conversation into memory first: monitors are created lazily, so on connect
    the common case is that no monitor exists yet, and a node that cannot
    produce a digest falls back to comparing chain tips — a comparison that
    never matches between two honest nodes, because the tip covers arrival
    order and the per-reader `role`.

    Records `export_history` will never ship are left out; see
    `is_local_file_note`. `local_node_id` names this node, and when it is
    omitted the identity file answers — so a caller holding only a list of
    messages filters exactly as a loaded monitor does.

    `since` narrows the digest to a pair's window: records dated before it are
    left out, records with no timestamp stay in.
    """
    local = local_node_id if local_node_id is not None else _local_node_id_from_disk()
    by_author: Dict[str, List[str]] = {}
    for msg in messages:
        if is_local_file_note(msg, local):
            continue
        if since and is_before_boundary(msg, since):
            continue
        author = msg.get("sender_node_id") or ""
        key = msg.get("content_hash") or f"id:{msg.get('id', '')}"
        by_author.setdefault(author, []).append(key)

    authors = {}
    for author, keys in by_author.items():
        joined = "|".join(sorted(keys))
        authors[author] = {
            "count": len(keys),
            "digest": "sha256:" + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16],
        }

    if not authors:
        return {"authors": {}, "digest": "sha256:empty"}

    overall = "|".join(
        f"{author}:{authors[author]['count']}:{authors[author]['digest']}"
        for author in sorted(authors)
    )
    return {
        "authors": authors,
        "digest": "sha256:" + hashlib.sha256(overall.encode("utf-8")).hexdigest()[:16],
    }


def authors_that_differ_between(
    local_digest: Dict[str, Any], remote_digest: Dict[str, Any]
) -> List[str]:
    """Which authors two digests disagree about; empty means agreement.

    Free-standing for the same reason as `digest_for`: the comparison must be
    available on a node that has not loaded the conversation.
    """
    mine = (local_digest or {}).get("authors", {})
    theirs = (remote_digest or {}).get("authors", {})
    return sorted(
        author for author in set(mine) | set(theirs)
        if mine.get(author) != theirs.get(author)
    )


def _chronological_key(indexed_message):
    """Sort by timestamp, keeping unparseable ones last in their original order."""
    i, m = indexed_message
    ts = m.get("timestamp")
    if isinstance(ts, str) and ts:
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return (0, parsed, i)
        except ValueError:
            pass
    return (1, None, i)


def _read_messages(history_path: Path) -> List[Dict[str, Any]]:
    try:
        with open(history_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read %s: %s", history_path, exc)
        return []
    messages = data.get("messages")
    return messages if isinstance(messages, list) else []


def _identity(message: Dict[str, Any]):
    """What makes two stored messages the same message.

    `id` is the real key — `export_history` carries it precisely so that
    `merge_history` can deduplicate, and it was present and distinct on every
    message of both halves of the split that prompted this. The fallback triple
    only covers records written before ids existed; it can merge two genuinely
    identical messages sent in the same second, which is the safer of the two
    mistakes available here.
    """
    msg_id = message.get("id")
    if msg_id:
        return ("id", msg_id)
    return (
        "triple",
        message.get("timestamp"),
        message.get("sender_name"),
        message.get("content"),
    )


def persisted_by_default(conversation_id: str) -> bool:
    """Whether a conversation of this id keeps its history unless the person
    turns it off (`PERSISTED_BY_DEFAULT_PREFIXES`; an `ai_` id only when the UI
    could have minted it)."""
    if conversation_id.startswith("ai_"):
        # Only an id the UI could have minted: one with a hyphen would share
        # a folder with the chat whose id is its prefix.
        from .ai_chats import is_ai_chat_id
        return is_ai_chat_id(conversation_id)
    return conversation_id.startswith(PERSISTED_BY_DEFAULT_PREFIXES)


def _history_is_kept_in(store_dir: Path, conversation_id: str) -> bool:
    """`persist_history` of the conversation whose folder is `store_dir`, read
    off its `settings.json` the way `ConversationMonitor.persist_history` reads
    it, for the keepers that hold no monitor (the repair). A missing or
    unreadable file answers the default of the id, and a one-to-one chat is
    never kept."""
    if conversation_id.startswith("dpc-node-"):
        return False
    default = persisted_by_default(conversation_id)
    try:
        data = json.loads((Path(store_dir) / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return bool(data.get("persist_history", default)) if isinstance(data, dict) else default


def copies_differ(held: Dict[str, Any], arriving: Dict[str, Any]) -> bool:
    """Whether two records of one id say different things.

    The texts differ (`content`; None is ""), or both copies carry a
    `content_hash` and the two differ. The hash half is not a false alarm:
    a re-signed record changes the record's hash and so must be treated as a
    new record, not an edit (ADR-042, open question 1) — same words under a
    different hash are two records, and this node keeps the one it holds.
    One hash alone says nothing: the other copy may predate hashes, and a
    legacy record held beside a signed arrival of the same words is the same
    record, not a conflict. Nothing else is compared — the id already
    matched, and this node cannot judge any other field's right to differ.

    Each side is a record dict (`content`, `content_hash`); on the live path
    the arriving side is built from the wire payload.
    """
    if (held.get("content") or "") != (arriving.get("content") or ""):
        return True
    held_hash = held.get("content_hash")
    arriving_hash = arriving.get("content_hash")
    return bool(held_hash and arriving_hash and held_hash != arriving_hash)


def consolidate_conversation_stores(
    base: Path, conversation_id: str, display_name: Optional[str] = None
) -> Dict[str, Any]:
    """Fold every stray folder of one conversation into a single store.

    A conversation whose folder name changed used to leave its old history
    behind, readable by half the code and written by none of it. The resolver
    in `conversation_paths` stops new splits; this repairs the ones on disk.

    Nothing is deleted. Messages are unioned by id, ordered by timestamp and
    re-chained locally, payload files are moved only where the canonical store
    has no file of that name, and the emptied folder is renamed rather than
    removed — it held the only copy of 66 messages for thirteen days once.
    An orphan's record of a known id whose content differs from the canonical
    copy is not folded in and not dropped silently either: it is kept as a
    rejected record (reason `conflict`, arrived `repair`) and counted in the
    summary, and the canonical copy stands.

    Returns a summary; `{"merged": 0}` when there was nothing to do.
    """
    summary = {"merged": 0, "orphans": [], "messages_added": 0, "files_moved": 0,
               "conflicts": 0}
    canonical, orphans = conversation_paths.split_stores(base, conversation_id, display_name)
    if canonical is None or not orphans:
        return summary

    canonical_history = canonical / "history.json"
    messages = _read_messages(canonical_history)
    seen = {_identity(m) for m in messages}
    # The id-keyed records already collected — the canonical store's first,
    # then every orphan's as they fold in — so an orphan's copy of a known id
    # can be compared with the one that stands.
    by_id = {m.get("id"): m for m in messages if m.get("id")}
    added = 0
    conflicts = 0
    files_moved = 0
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")

    for orphan in orphans:
        for m in _read_messages(orphan / "history.json"):
            key = _identity(m)
            if key in seen:
                # A known id with a different content is named, not skipped in
                # silence: the orphan's copy goes to the rejected-records store
                # as a conflict arrived `repair`, and the canonical copy
                # stands. Nothing is deleted for it — the emptied folder is
                # renamed below, not removed — so both copies stay on disk.
                held = by_id.get(m.get("id")) if m.get("id") else None
                if held is not None and copies_differ(held, m):
                    conflicts += 1
                    try:
                        keep_text = _history_is_kept_in(canonical, conversation_id)
                        rejected_records.get_store().record(
                            conversation_id=conversation_id,
                            reason="conflict",
                            arrived="repair",
                            transport_node_id=None,
                            record_id=m.get("id"),
                            claimed_content_hash=m.get("content_hash"),
                            computed_content_hash=None,
                            record_timestamp=m.get("timestamp"),
                            claimed_sender_node_id=m.get("sender_node_id"),
                            claimed_sender_name=m.get("sender_name"),
                            claimed_sender_type=m.get("sender_type"),
                            claimed_agent_owner=m.get("agent_owner"),
                            signer_node_id=m.get("signer_node_id"),
                            signature=m.get("signature"),
                            preimage_version=m.get("preimage_version"),
                            text=m.get("content"),
                            keep_text=keep_text,
                        )
                    except Exception as exc:
                        rejected_records.note_failure(exc)
                        logger.warning(
                            "The conflicting record %s of %s could not be kept in the "
                            "rejected-records store", m.get("id", "?"), conversation_id,
                            exc_info=True,
                        )
                continue
            seen.add(key)
            if m.get("id"):
                by_id[m["id"]] = m
            messages.append(m)
            added += 1
        files_moved += conversation_paths.adopt_payload(
            orphan, canonical, skip=("history.json", ".chain_meta.json")
        )
        summary["orphans"].append(orphan.name)

    if added:
        messages = [m for _, m in sorted(
            list(enumerate(messages)), key=_chronological_key
        )]
        rechain(messages)
        _write_history_messages(canonical_history, conversation_id, messages)

    for orphan in orphans:
        conversation_paths.retire_orphan(orphan, stamp)

    summary["merged"] = len(orphans)
    summary["messages_added"] = added
    summary["files_moved"] = files_moved
    summary["conflicts"] = conflicts
    logger.warning(
        "Consolidated %d stray folder(s) of %s into %s: %d message(s) recovered, "
        "%d file(s) moved, %d conflict(s) kept; the emptied folder(s) were renamed, "
        "not deleted",
        len(orphans), conversation_id, canonical.name, added, files_moved, conflicts,
    )
    return summary


def _write_history_messages(
    path: Path, conversation_id: str, messages: List[Dict[str, Any]]
) -> None:
    """Rewrite a history file's message list, keeping the rest of its envelope."""
    data = {}
    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    data.setdefault("conversation_id", conversation_id)
    data.setdefault("version", 1)
    data["messages"] = messages
    data["message_count"] = len(messages)
    data["last_updated"] = datetime.now(timezone.utc).isoformat()
    # Recomputed by the monitor on its next save; a stale digest here would
    # claim a history that no longer exists.
    data.pop("history_hash", None)

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    last_hash = messages[-1].get("chain_hash", "") if messages else ""
    try:
        with open(path.parent / ".chain_meta.json", "w", encoding="utf-8") as f:
            json.dump({"msg_count": len(messages), "last_chain_hash": last_hash}, f)
    except OSError as exc:
        logger.warning("Could not update the chain anchor beside %s: %s", path, exc)
from dpc_protocol.knowledge_commit import KnowledgeCommitProposal
from dpc_protocol.message_signing import (
    LEGACY_PREIMAGE_VERSIONS,
    PREIMAGE_VERSION,
    digest_of_tool_calls,
    message_content_hash,
)

logger = logging.getLogger(__name__)


def _redact_archived_session_data(data: Dict[str, Any]) -> None:
    """Mask secrets in archived message `tool_calls` without touching live `history.json`."""
    messages = data.get("messages")
    if not isinstance(messages, list):
        return
    from .secret_redaction import extract_secret_literals, redact_secrets_in_text

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for tc in calls:
            if not isinstance(tc, dict):
                continue
            raw_input = tc.get("input")
            extra: list[str] = []
            if isinstance(raw_input, str):
                extra = extract_secret_literals(raw_input)
                tc["input"] = redact_secrets_in_text(raw_input, extra_secrets=extra)
            raw_output = tc.get("output")
            if isinstance(raw_output, str):
                tc["output"] = redact_secrets_in_text(raw_output, extra_secrets=extra)


def reject_unsigned_is_on(settings) -> bool:
    """Whether a record this node cannot check is refused rather than labelled.

    Covers both classes the verdict `legacy` names: no signature fields, and a
    preimage version this node cannot recompute. Read by both paths that meet
    them — the history routes through the monitor, the live group path through
    the handler — so one setting answers both. A settings object without the
    getter (or whose getter raises) reads off: a double or a partial build
    keeps the records, as the default does.
    """
    getter = getattr(settings, "get_reject_unsigned_history", None)
    if not callable(getter):
        return False
    try:
        return bool(getter())
    except Exception:  # noqa: BLE001
        return False


@dataclass
class Message:
    """Represents a chat message"""
    message_id: str
    conversation_id: str
    sender_node_id: str
    sender_name: str
    text: str
    timestamp: str
    attachment_transfer_id: Optional[str] = None  # Link to attachment transfer (v0.14.0)
    sender_type: Optional[str] = None  # "human" or "agent"
    agent_owner: Optional[str] = None  # node_id of agent's owner
    # {content_hash, signature, signer_node_id} as made by the author. Carried
    # so a verified signature survives being stored: without it the monitor
    # signs everything with the local key on the way to disk, and a checked
    # signature is replaced by the checker's own.
    signature_fields: Optional[Dict[str, Any]] = None
    # The verdict reached on those fields by whoever checked them
    # (verified / unverified / legacy; `legacy` is a check that found nothing
    # to recompute, still the checker's word and not the author's). Carried
    # beside the fields so the stored record says what was checked — the live
    # path used to compute it, broadcast it and drop it. Outside every hash,
    # like the record key it becomes.
    verification: Optional[str] = None
    # Inside the signing preimage: an agent's tool calls set after signing
    # produce a record whose hash every peer recomputes differently.
    tool_calls: Optional[List[Dict[str, Any]]] = None
    # Inside the v3 preimage (specs/dptp_v1.md §4.3): how many cross-node
    # agent mentions stand behind an agent post. 0 or None for everything else.
    mention_depth: Optional[int] = None
    # The record this one answers. Outside every hash: a pointer for display, which a relay
    # could rewrite, so nothing but the reply arrow rests on it.
    reply_to_message_id: Optional[str] = None
    # Outside every hash and never from the wire: this node's own agent turn's
    # finished strip (add_message `speed_summary`).
    speed_summary: Optional[Dict[str, Any]] = None
    # Outside every hash and never from the wire, like `speed_summary`: the Stop lines of
    # this node's own agent turn (add_message `stop_notes`).
    stop_notes: Optional[List[Dict[str, Any]]] = None
    # Outside every hash and never from the wire, like `stop_notes`: this node's own agent
    # answer reported actions its turn never performed (add_message `unbacked_claim`).
    unbacked_claim: Optional[Dict[str, Any]] = None
    # Outside every hash and never from the wire, like `verification`: the
    # writer's kind as this node decided it at arrival — "external agent" for a
    # sender registered as an `ext:` agent of the group. Absent for everything
    # else; the kind is then read off `sender_type` at render time
    # (add_message `author_kind`).
    author_kind: Optional[str] = None


class ConversationMonitor:
    """Monitors conversations for knowledge-worthy content

    Runs in background during group chats, analyzing messages for:
    - Substantive information (facts, decisions, insights)
    - Multiple perspectives being discussed
    - Consensus being reached
    - Novel ideas vs casual chat

    When detected, proposes knowledge commits to participants.
    """

    def __init__(
        self,
        conversation_id: str,
        participants: List[Dict[str, str]],  # [{node_id, name, context}]
        llm_manager,  # LLMManager instance
        knowledge_threshold: float = 0.7,  # Minimum score to propose commit
        settings = None,  # Settings instance (optional, for config like cultural_perspectives_enabled)
        ai_query_func = None,  # Callable for AI queries (supports both local and remote inference)
        auto_detect: bool = False,  # Legacy parameter, always False (CLEAN-4: auto-detection removed)
        instruction_set_name: str = "general",  # NEW: Which instruction set to use for this conversation
        display_name: str = None,  # Human-readable name appended to folder (e.g. "Work", "Mike MacOS")
        p2p_manager = None,  # Optional P2PManager, for peer_proof() before retrying a fallback on a peer
    ):
        """Initialize conversation monitor

        Args:
            conversation_id: Unique conversation identifier
            participants: List of participant info dicts
            llm_manager: LLMManager instance for AI analysis (used if ai_query_func is None)
            knowledge_threshold: Score threshold (0.0-1.0) to trigger commit proposal
            settings: Settings instance for configuration (optional)
            ai_query_func: Optional callable for AI queries. Signature: async (prompt, compute_host, model, provider) -> dict
                          If provided, enables remote inference for knowledge detection.
            auto_detect: Legacy parameter, always False. Messages are buffered for manual extraction only (CLEAN-4).
            instruction_set_name: Key of the instruction set to use for AI queries in this conversation (default: "general")
            display_name: Optional human-readable label appended to the conversation folder name for easy navigation
            p2p_manager: Optional P2PManager. When given, a local-inference
                         failure is not retried on a peer that is not on a
                         proved connection (THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL).
                         When None, that check is skipped and the retry behaves
                         as it always did — the monitor cannot fake a check it
                         has no way to make.
        """
        self.conversation_id = conversation_id
        # A conversation is saved to a KV snapshot only if a monitor can clear it.
        try:
            kv_snapshots.note_clearable(conversation_id)
        except Exception as e:  # noqa: BLE001 - a monitor never fails to exist on it
            logger.warning("Monitor %s: not noted as clearable for KV snapshots: %s", conversation_id, e)
        self.display_name = display_name
        self.participants = participants
        self.llm_manager = llm_manager
        self.knowledge_threshold = knowledge_threshold
        self.settings = settings
        self.ai_query_func = ai_query_func  # Enables both local and remote inference
        self.auto_detect = auto_detect  # Controls automatic detection vs manual-only
        self.instruction_set_name = instruction_set_name  # NEW: Track instruction set for this conversation
        self.p2p_manager = p2p_manager  # For peer_proof() — may be None, see __init__ docstring

        # What the last knowledge-extraction fallback did, for the caller to
        # announce (KnowledgeService reads this after generate_commit_proposal()
        # the same way it reads last_consolidation). None when the extraction's
        # primary call succeeded outright, or never ran.
        self.last_compute_refusal: Optional[Dict[str, Any]] = None

        # Message buffer
        self.message_buffer: List[Message] = []  # Cleared after each extraction (for incremental auto-detect)
        self.full_conversation: List[Message] = []  # Never cleared (for manual "End Session" extraction)
        self.knowledge_score: float = 0.0

        # Flag to prevent concurrent knowledge extraction (e.g., auto-detect + end_session running simultaneously).
        # Note: not a proper lock — just a best-effort guard.
        self._extracting: bool = False

        # Tracking
        self.proposals_created: int = 0
        self.last_analysis_time: Optional[str] = None

        # Token tracking (Phase 2)
        self.current_token_count: int = 0
        self.token_limit: int = 100000  # Default limit, will be updated per model
        self.token_warning_threshold: float = 0.8  # Warn at 80%
        # tokens_after_last_response: full LLM context measured immediately after
        # the previous response. Updated AFTER each LLM call completes — so during
        # the current request, this is ONE REQUEST STALE. Pair with the timestamp
        # to compute freshness. Lower bound on current; not a live counter.
        self._tokens_after_last_response: int = 0
        self._tokens_after_last_response_at: Optional[str] = None

        # Conversation history tracking (Phase 7: Conversation History)
        self.message_history: List[Dict[str, str]] = []  # List of {"role": "user/assistant", "content": "..."}
        self.message_ids: Set[str] = set()  # Track unique message IDs for deduplication
        self.last_merge_rejected: List[Dict[str, Any]] = []  # what the last merge_history refused
        # The rows the last merge_history kept in the rejected-records store
        # (rejected_records), one per refused record; the UI event's payload.
        self.last_merge_recorded: List[Dict[str, Any]] = []
        # The rows the last import_history kept the same way (the 1:1 route's
        # copy of last_merge_recorded, read by ChatHistoryResponseHandler).
        self.last_import_recorded: List[Dict[str, Any]] = []
        # How many records the last merge_history kept as conflicts (a known id
        # with a different content); the rows themselves sit in
        # last_merge_recorded, never in last_merge_rejected (retry_votes).
        self.last_merge_conflicts: int = 0
        self._history_dirty: bool = False  # Track unsaved changes
        self._signer = None  # Lazy-loaded CommitSigner for message signing
        self._chain_rebuilt = False  # One-time local repair of a pre-local chain
        # Set by delete_conversation_folder: an answer still in flight holds this
        # monitor and must not write the deleted folder back into existence.
        self.deleted = False
        self._history_unreadable = False  # set when a torn history.json could not be moved aside
        # Ids of «Received file» notes this node wrote for a peer's transfer,
        # to be dropped when the peer's own record of that file arrives.
        self._local_file_notes: set = set()
        self._local_random_file_notes: set = set()
        # What the last folder consolidation did, for the caller to announce.
        self.last_consolidation: Dict[str, Any] = {"merged": 0}
        self.peer_context_hashes: Dict[str, str] = {}  # {node_id: context_hash} for peer cache invalidation

        # Phase 7: Peer context caching (to avoid re-fetching unchanged contexts)
        self.peer_context_cache: Dict[str, Any] = {}  # {node_id: PersonalContext} cached peer contexts
        self.peer_device_context_cache: Dict[str, dict] = {}  # {node_id: device_context_dict} cached device contexts

        # Track last used compute settings for knowledge extraction
        self.last_compute_host: str | None = None  # Track last compute host used
        self.last_model: str | None = None  # Track last model used
        self.last_provider: str | None = None  # Track last provider used
        # Set by KnowledgeService for one extraction: the target resolved once
        # (knowledge_routing.extraction_target), so the call goes where the owner
        # was asked about even if provenance moves meanwhile; and whether a retry
        # elsewhere must refuse unless it needs no question.
        self.extraction_target: Optional[Dict[str, Any]] = None
        self.fallbacks_need_consent: bool = False
        # The owner's remembered yes entries for this press (set beside the pin);
        # a retry to one of them needs no question. The monitor never reads the firewall.
        self.remembered_targets: List[Dict[str, Any]] = []

        # Conversation type classification (v0.9.3)
        self.conversation_type: str = "general"  # Detected type: task/technical/decision/general

    def set_inference_settings(self, compute_host: str | None, model: str | None, provider: str | None):
        """Update inference settings (called after each AI query in this conversation).

        Args:
            compute_host: Node ID for remote inference (None = local)
            model: Model name
            provider: Provider alias
        """
        self.last_compute_host = compute_host
        self.last_model = model
        self.last_provider = provider
        logger.debug(
            "Monitor %s: Updated inference settings (compute_host=%s, model=%s, provider=%s)",
            self.conversation_id,
            compute_host or "local",
            model or "default",
            provider or "default"
        )

    def _get_signer(self):
        """Lazy-load CommitSigner for RSA message signing.

        The loading itself lives in `signing.node_signer` so there is one copy
        of it; this keeps the per-monitor cache the call sites already expect.
        """
        if self._signer is not None:
            return self._signer
        from dpc_client_core.signing import node_signer
        self._signer = node_signer()
        return self._signer

    async def on_message(self, message: Message) -> Optional[KnowledgeCommitProposal]:
        """Process new message in conversation

        Args:
            message: New message to analyze

        Returns:
            KnowledgeCommitProposal if knowledge detected (when auto_detect=True), None otherwise
        """
        self.buffer_message(message)
        return await self.detect_knowledge()

    def buffer_message(self, message: Message) -> None:
        """Put a message into the history and the extraction buffers; it waits for nothing."""
        # Always buffer messages (even if auto_detect is disabled, for manual extraction)
        self.message_buffer.append(message)  # For incremental auto-detection
        self.full_conversation.append(message)  # For manual "End Session" extraction

        # Add to message_history for chat history sync (v0.11.2)
        # Determine role based on sender
        role = "user"  # Default to user
        for participant in self.participants:
            if participant["node_id"] == message.sender_node_id:
                if participant.get("context") == "peer":
                    role = "peer"
                break

        # Extract metadata for proper chat history display (v0.15.3)
        # Use ISO format timestamp from message
        timestamp = message.timestamp if hasattr(message, 'timestamp') else None
        sender_node_id = message.sender_node_id
        sender_name = message.sender_name
        # Extract attachments if present (dynamic attribute for Telegram messages)
        attachments = getattr(message, 'attachments', None)

        sender_type = getattr(message, 'sender_type', None)
        agent_owner = getattr(message, 'agent_owner', None)
        self.add_message(role, message.text, attachments=attachments,
                        timestamp=timestamp, sender_node_id=sender_node_id,
                        sender_name=sender_name, message_id=message.message_id,
                        sender_type=sender_type, agent_owner=agent_owner,
                        tool_calls=getattr(message, "tool_calls", None),
                        signature_fields=getattr(message, "signature_fields", None),
                        verification=getattr(message, "verification", None),
                        mention_depth=getattr(message, "mention_depth", None),
                        reply_to_message_id=getattr(message, "reply_to_message_id", None),
                        speed_summary=getattr(message, "speed_summary", None),
                        stop_notes=getattr(message, "stop_notes", None),
                        unbacked_claim=getattr(message, "unbacked_claim", None),
                        author_kind=getattr(message, "author_kind", None))
        logger.debug(f"Added message to history: role={role}, text_len={len(message.text)}")

    async def detect_knowledge(self) -> Optional[KnowledgeCommitProposal]:
        """Look for knowledge in the messages buffered so far; with auto_detect on it may ask a model."""
        # Only run automatic detection if enabled
        if not self.auto_detect:
            return None

        # Analyze every 5 messages or if buffer gets large
        if len(self.message_buffer) >= 5:
            self.knowledge_score = await self._calculate_knowledge_score()
            self.last_analysis_time = datetime.now(timezone.utc).isoformat()

            # Check if conversation is knowledge-worthy
            if self.knowledge_score > self.knowledge_threshold:
                # Check for consensus signals
                if self._detect_consensus():
                    # Held by the same flag as a press, so it neither runs beside
                    # a press's extraction nor lets one start beside it.
                    if self._extracting:
                        return None
                    self._extracting = True
                    try:
                        # Generate commit proposal (auto-threshold path)
                        proposal = await self._generate_commit_proposal(
                            proposed_by="auto_monitor", initiated_by="auto_monitor"
                        )
                    finally:
                        self._extracting = False

                    # DON'T reset buffer yet - wait for all peers to approve (v0.15.1 fix)
                    # Buffer will be cleared by consensus_manager when proposal is approved
                    self.proposals_created += 1

                    return proposal

        return None

    async def generate_commit_proposal(
        self,
        force: bool = False,
        proposed_by: str = "auto_monitor",
        initiated_by: str = "auto_monitor",
    ) -> Optional[KnowledgeCommitProposal]:
        """Manually generate a knowledge commit proposal

        Args:
            force: If True, generate proposal even if below threshold
            proposed_by: Agent ID or node_id that triggered extraction
            initiated_by: How extraction was triggered: "auto_monitor", "agent_tool",
                          "telegram", or "user_request"

        Returns:
            KnowledgeCommitProposal if knowledge detected (or forced), None otherwise
        """
        if not self.message_buffer:
            return None

        # Best-effort guard against concurrent extractions (e.g., auto-detect racing
        # with end_session).
        if self._extracting:
            logger.warning(
                "generate_commit_proposal called while extraction already in progress for %s — skipping",
                self.conversation_id,
            )
            return "EXTRACTION_IN_PROGRESS"

        self._extracting = True
        try:
            # Calculate score only when needed for the threshold check.
            # Skip when force=True — score is irrelevant and the extra LLM call
            # doubles the extraction time (1-2 min wasted).
            if not force and self.knowledge_score == 0.0:
                self.knowledge_score = await self._calculate_knowledge_score()
                self.last_analysis_time = datetime.now(timezone.utc).isoformat()

            # Check if we should generate proposal
            if force or self.knowledge_score > self.knowledge_threshold:
                try:
                    # Generate proposal
                    proposal = await self._generate_commit_proposal(
                        proposed_by=proposed_by, initiated_by=initiated_by
                    )

                    # DON'T reset buffer yet - wait for all peers to approve (v0.15.1 fix)
                    # Buffer will be cleared by consensus_manager when proposal is approved
                    if proposal is not None:
                        self.proposals_created += 1

                    return proposal
                except Exception as e:
                    # Log error but DON'T clear buffer to allow retry (v0.14.0 fix)
                    logger.error(f"Error generating proposal (buffer preserved for retry): {e}", exc_info=True)
                    raise  # Re-raise so caller knows it failed

            return None
        finally:
            self._extracting = False

    def _guard_fallback_target(
        self, compute_host: Optional[str], alias: Optional[str], cause: BaseException,
        model: Optional[str] = None,
    ) -> None:
        """Raise FallbackNeedsConsent when a guarded extraction's retry would leave this machine.

        `model` is what the retry would send, so a refusal names it rather than
        a default the retry does not ask for.
        """
        if not getattr(self, "fallbacks_need_consent", False):
            return
        own = getattr(getattr(self, "p2p_manager", None), "own_addresses", None)
        target = knowledge_routing.extraction_target(
            getattr(self.llm_manager, "providers", None) or {}, compute_host, alias,
            model=model, own_addresses=own)
        if not knowledge_routing.may_send_unasked(target, getattr(self, "remembered_targets", None)):
            raise knowledge_routing.FallbackNeedsConsent(target, cause)

    def _cold_fallback_alias(self) -> Optional[str]:
        """The alias a retry may use here, or None when there is none."""
        configured = ""
        if self.settings is not None:
            getter = getattr(self.settings, "get_knowledge_cold_fallback_provider", None)
            if getter is not None:
                configured = getter()
        try:
            return knowledge_routing.cold_fallback(
                getattr(self.llm_manager, "providers", None) or {}, configured)
        except knowledge_routing.NoKnowledgeProvider:
            return None

    def _check_peer_proof(self, peer_id: str) -> tuple[Optional[bool], Optional[str]]:
        """Whether `peer_id`'s P2P connection is proved, via the p2p_manager
        this monitor was built with.

        `(None, None)` both when there is no connection to read (see
        `p2p_manager.peer_proof`) and when this monitor has no p2p_manager at
        all — the two are not the same thing, but callers must treat both the
        same way: "cannot tell", never "proved False". Only an explicit
        `False` licenses skipping a retry.
        """
        if self.p2p_manager is None:
            return None, None
        return peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)

    def _note_compute_fallback(
        self,
        *,
        node_id: Optional[str],
        requested_alias: Optional[str],
        reason: str,
        fallback_alias: str,
    ) -> None:
        """Record that a compute call was refused and knowledge extraction
        proceeded anyway on `fallback_alias` — the retry is the right call
        (extraction keeps working), but the refusal must not become invisible
        just because the retry succeeded.

        Read by KnowledgeService after generate_commit_proposal() returns
        (same pattern as `last_consolidation`) and turned into an event for
        the UI. One helper, called from both `_calculate_knowledge_score` and
        `_generate_commit_proposal`, so a third copy of this block cannot
        silently drift from the other two (THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL).
        """
        self.last_compute_refusal = {
            "conversation_id": self.conversation_id,
            "node_id": node_id,
            "requested_alias": requested_alias,
            "reason": reason,
            "fallback_alias": fallback_alias,
        }
        logger.info(
            "Monitor %s: knowledge extraction fell back from %s (%s) to '%s' — "
            "the extraction still ran, but the refusal is not silent",
            self.conversation_id, node_id or "peer", reason, fallback_alias,
        )

    def _infer_inference_settings(self) -> tuple[str | None, str | None, str | None]:
        """Who extracts this conversation, as a chain — see `knowledge_routing`.

        Silence walks the chain; it does not mean the global text default, which
        is what sent whole transcripts to a paid API. Raises NoKnowledgeProvider
        when no step names anything, rather than reaching for that default.

        Returns:
            (compute_host, model, provider) tuple
        """
        pinned = getattr(self, "extraction_target", None)
        if pinned:
            if pinned.get("via_alias"):  # a peer route held by a local alias: the call stays on that alias
                return (None, pinned.get("model"), pinned["via_alias"])
            return (pinned.get("compute_host"), pinned.get("model"), pinned.get("provider_alias"))
        chosen = knowledge_routing.chosen_provider(
            getattr(self.llm_manager, "knowledge_provider", None),
            getattr(self.llm_manager, "providers", None) or {})
        if chosen:
            logger.info("Monitor %s: extracting with '%s' — the configured extraction provider",
                        self.conversation_id, chosen)
            return (None, None, chosen)

        # The conversation's own provenance: whoever has been answering in it.
        # Read from all three fields, not from the host alone — a locally
        # answered conversation has no host and still knows its provider.
        if self.last_provider or self.last_compute_host:
            logger.info(
                "Monitor %s: extracting with the conversation's provenance "
                "(host=%s, model=%s, provider=%s)",
                self.conversation_id, self.last_compute_host or "local",
                self.last_model, self.last_provider)
            return (self.last_compute_host, self.last_model, self.last_provider)

        configured = ""
        if self.settings is not None:
            getter = getattr(self.settings, "get_knowledge_cold_fallback_provider", None)
            if getter is not None:
                configured = getter()
        providers = getattr(self.llm_manager, "providers", None) or {}
        alias = knowledge_routing.cold_fallback(providers, configured)
        logger.info("Monitor %s: nobody has answered here yet — extracting with '%s'",
                    self.conversation_id, alias)
        return (None, None, alias)

    def _detect_conversation_type(self) -> str:
        """Detect conversation type from message content and participant context.

        Uses simple keyword matching on message text. Checks both full_conversation
        (for manual extraction) and message_buffer (for auto-detection).

        Returns:
            Conversation type: "task", "technical", "decision", "general", or
            "self_reflection_candidate" (requires async LLM confirmation before use)
        """
        # Use full_conversation if available (manual extraction), otherwise message_buffer
        messages = self.full_conversation if self.full_conversation else self.message_buffer

        # Combine all message text for analysis
        all_text = " ".join([msg.text.lower() for msg in messages])

        # Task/Planning keywords (highest priority - user's primary use case)
        task_keywords = [
            "task", "deadline", "assigned", "project", "deliverable",
            "milestone", "schedule", "priority", "estimate", "sprint",
            "ticket", "issue", "todo", "action item", "owner"
        ]

        # Technical keywords
        technical_keywords = [
            "code", "implementation", "architecture", "refactor", "bug",
            "api", "database", "function", "class", "module", "library",
            "framework", "algorithm", "performance", "optimization", "test"
        ]

        # Decision keywords
        decision_keywords = [
            "decide", "decision", "choose", "option", "alternative",
            "propose", "vote", "approve", "reject", "consensus",
            "recommend", "suggest", "evaluate", "tradeoff", "pros and cons"
        ]

        # Self-reflection keywords (multi-word phrases for low false-positive rate)
        # Single words like "reflect", "analyze", "behavior" are too common in technical contexts
        self_reflection_keywords = [
            "self-reflection", "self reflection", "retrospective",
            "my habit", "my behavior", "my routine", "my pattern",
            "i tend to", "reflecting on myself", "who am i",
            "my values", "my progress", "lessons learned",
            "context anxiety", "self-analysis"
        ]

        # Count keyword matches
        task_count = sum(1 for kw in task_keywords if kw in all_text)
        technical_count = sum(1 for kw in technical_keywords if kw in all_text)
        decision_count = sum(1 for kw in decision_keywords if kw in all_text)
        self_reflection_count = sum(1 for kw in self_reflection_keywords if kw in all_text)

        # Self-reflection candidate: requires async LLM confirmation (handled in _generate_commit_proposal)
        if self_reflection_count > 0:
            return "self_reflection_candidate"

        # Determine type based on highest count (task has priority for ties)
        if task_count >= technical_count and task_count >= decision_count and task_count > 0:
            return "task"
        elif technical_count > task_count and technical_count >= decision_count:
            return "technical"
        elif decision_count > 0:
            return "decision"
        else:
            return "general"

    async def _is_self_reflection_conversation(self, messages_text: str) -> bool:
        """Use LLM to confirm whether a conversation is a self-reflection.

        Only called when self_reflection keywords matched (pre-filter). Prevents
        false positives where technical language coincidentally matches phrases like
        "this reflects the architecture decision".

        Returns:
            True if LLM confirms self-reflection, False otherwise (falls back to general)
        """
        logger.debug("Monitor %s: Running LLM self-reflection confirmation (keyword pre-filter matched)",
                     self.conversation_id)

        prompt = f"""Analyze this conversation. Is it a SELF-REFLECTION?

SELF-REFLECTION: Discussion of personal behaviors, habits, routines, identity,
emotional patterns, self-performance review ("I tend to...", "My habit is...",
"Who am I", "My values").

NOT self-reflection: Technical discussions (even with "analyze", "reflect"),
task planning (even with "my goals"), external decisions.

Return ONLY: "yes" or "no"

Conversation:
{messages_text}"""

        # The prompt carries the conversation, so it goes to the extraction's own
        # target, never to the global default; a peer target is not asked here.
        pinned = getattr(self, "extraction_target", None)
        if pinned and pinned.get("compute_host") and not pinned.get("via_alias"):
            logger.info("Monitor %s: extraction runs on a peer — self-reflection not confirmed, "
                        "classified general", self.conversation_id)
            return False
        query_kwargs = ({"provider_alias": pinned.get("via_alias") or pinned.get("provider_alias")}
                        if pinned else {})
        try:
            # A step of a person's extraction, with no hold: unmarked it
            # could stop a holder and drop parked conversations for a 10 s classification. With
            # the swap on it neither swaps nor queues (ADR-044, the card queue, rule 10).
            with a_background_call("self_reflection_confirmation"):
                result = await asyncio.wait_for(
                    self.llm_manager.query(prompt=prompt, **query_kwargs),
                    timeout=10.0  # Don't block extraction if LLM is slow
                )
            confirmed = result.strip().lower().startswith("yes")
            logger.debug("Monitor %s: Self-reflection LLM confirmation: %s",
                         self.conversation_id, confirmed)
            return confirmed
        except asyncio.TimeoutError:
            logger.warning("Monitor %s: Self-reflection LLM confirmation timed out — falling back to general",
                           self.conversation_id)
            return False
        except Exception as e:
            # A skip is no failure and the door has said it: general is the answer.
            if not isinstance(card_queue_refusal_in(e), BackgroundCallSkipped):
                logger.warning("Monitor %s: Self-reflection LLM confirmation failed (%s) — falling back to general",
                               self.conversation_id, e)
            return False

    def _get_task_extraction_prompt(self, messages_text: str, cultural_section: str) -> str:
        """Build extraction prompt optimized for task/planning conversations.

        Focuses on: task names, assignments, deadlines, status, decisions.
        """
        json_format = """{
  "topic": "concise_task_or_project_name",
  "summary": "One sentence: who is doing what, by when",
  "entries": [
    {
      "content": "Task name, assignment, deadline, or status fact",
      "tags": ["task_assignment", "deadline", "status"],
      "confidence": 0.9,
      "sources": ["participant_name"],
      "reasoning": "Direct statement or agreed commitment",
      "alternatives": []
    }
  ],
  "devil_advocate": "Any risks or unclear requirements",
  "flagged_assumptions": ["Implicit assumptions about scope or timeline"]
}"""

        rules_section = """EXTRACTION RULES FOR TASK CONVERSATIONS:
1. PRIMARY FOCUS: Extract the main task/project NAME (often in first few messages)
2. WHO: Identify who is assigned (mentioned by name or "you"/"I")
3. WHEN: Extract ALL time references (deadlines, start dates, milestones)
4. STATUS: Capture acceptance/rejection ("yes I can", "will take it", "cannot do")
5. SCOPE: Note any deliverables or requirements mentioned
6. CONFIDENCE: Rate 0.9+ for explicit statements, 0.7 for implicit agreements
7. IGNORE: Procedural questions about availability unless they lead to commitment
8. TOPIC: Use task/project NAME, not meta-conversation labels like "deadline inquiry"

EXAMPLE GOOD EXTRACTION:
Topic: "Core Service Refactoring"
Entry 1: "Mike Windows assigned to core service refactoring task"
Entry 2: "Deadline: 3 days from start (tomorrow as start date)"
Entry 3: "Status: Accepted ('yes I can')"

AVOID: Topics like "Task Deadline Inquiry", "Availability Check"
"""

        return f"""CRITICAL INSTRUCTION: You must respond with ONLY valid JSON. No explanations before or after. No markdown code blocks. Just raw JSON.

CONVERSATION TYPE: Task/Planning (formal work coordination)
{cultural_section}
CONVERSATION:
{messages_text}

TASK: Extract task assignments, deadlines, and commitments. Focus on FACTS, not procedural questions.

REQUIRED JSON FORMAT (output ONLY this, nothing else):
{json_format}

{rules_section}

DO NOT include any explanatory text. DO NOT use markdown. Output ONLY the JSON object."""

    def _get_technical_extraction_prompt(self, messages_text: str, cultural_section: str) -> str:
        """Build extraction prompt optimized for technical discussions.

        Focuses on: architecture, implementation details, technical decisions.
        """
        json_format = """{
  "topic": "technical_topic_name",
  "summary": "One sentence technical summary",
  "entries": [
    {
      "content": "Technical fact, decision, or implementation detail",
      "tags": ["architecture", "implementation", "technical_decision"],
      "confidence": 0.8,
      "sources": ["participant_name"],
      "reasoning": "Technical rationale or evidence",
      "alternatives": ["Alternative technical approach specific to THIS entry"]
    }
  ],
  "devil_advocate": "Technical risks or tradeoffs",
  "flagged_assumptions": ["Technical assumptions to validate"]
}"""

        rules_section = """EXTRACTION RULES FOR TECHNICAL CONVERSATIONS:
1. Focus on: Architecture, implementation details, technical decisions
2. Capture rationale: WHY decisions were made (not just what was decided)
3. Alternative approaches: List other options discussed
4. Tradeoffs: Document pros/cons of chosen approach
5. Technical risks: Flag potential issues or unknowns
6. Confidence: Higher for tested/proven solutions, lower for experimental
"""

        return f"""CRITICAL INSTRUCTION: You must respond with ONLY valid JSON. No explanations before or after. No markdown code blocks. Just raw JSON.

CONVERSATION TYPE: Technical Discussion
{cultural_section}
CONVERSATION:
{messages_text}

TASK: Extract technical knowledge with architectural rationale and tradeoffs.

REQUIRED JSON FORMAT (output ONLY this, nothing else):
{json_format}

{rules_section}

DO NOT include any explanatory text. DO NOT use markdown. Output ONLY the JSON object."""

    def _get_decision_extraction_prompt(self, messages_text: str, cultural_section: str) -> str:
        """Build extraction prompt optimized for decision-making conversations.

        Focuses on: options evaluated, decision made, consensus reached.
        """
        json_format = """{
  "topic": "decision_or_proposal_topic",
  "summary": "One sentence: what was decided and why",
  "entries": [
    {
      "content": "Decision, option evaluated, or consensus point",
      "tags": ["decision", "option_evaluation", "consensus"],
      "confidence": 0.85,
      "sources": ["participant_name"],
      "reasoning": "Evidence or criteria used for decision",
      "alternatives": ["Options that were NOT chosen and why, specific to THIS entry"]
    }
  ],
  "devil_advocate": "Counter-arguments or dissenting views",
  "flagged_assumptions": ["Assumptions underlying the decision"]
}"""

        rules_section = """EXTRACTION RULES FOR DECISION CONVERSATIONS:
1. DECISION: State clearly what was decided
2. OPTIONS: List all alternatives evaluated (chosen and rejected)
3. CRITERIA: Capture decision criteria or evaluation factors
4. CONSENSUS: Note level of agreement (unanimous vs. majority)
5. DISSENT: Preserve any dissenting opinions or concerns
6. NEXT STEPS: Extract any follow-up actions decided
"""

        return f"""CRITICAL INSTRUCTION: You must respond with ONLY valid JSON. No explanations before or after. No markdown code blocks. Just raw JSON.

CONVERSATION TYPE: Decision Making
{cultural_section}
CONVERSATION:
{messages_text}

TASK: Extract decision made, options evaluated, and consensus reached.

REQUIRED JSON FORMAT (output ONLY this, nothing else):
{json_format}

{rules_section}

DO NOT include any explanatory text. DO NOT use markdown. Output ONLY the JSON object."""

    def _get_general_extraction_prompt(self, messages_text: str, cultural_section: str) -> str:
        """Build extraction prompt for general conversations (fallback).

        Uses current v0.9.2 prompt logic (existing implementation).
        """
        # Check if cultural perspectives are enabled
        cultural_perspectives_enabled = False
        if self.settings:
            cultural_perspectives_enabled = self.settings.get_cultural_perspectives_enabled()

        if cultural_perspectives_enabled:
            json_format = """{
  "topic": "brief_topic_name",
  "summary": "One sentence overview",
  "entries": [
    {
      "content": "Knowledge statement",
      "tags": ["tag1", "tag2"],
      "confidence": 0.8,
      "cultural_context": "Universal",
      "sources": ["participant_name"],
      "reasoning": "Why notable",
      "alternatives": ["Alternative perspective specific to THIS entry"]
    }
  ],
  "cultural_perspectives": ["Western individualistic", "Eastern collective"],
  "devil_advocate": "Critical analysis",
  "flagged_assumptions": ["Assumption if any"]
}"""
            rules_section = """RULES:
- Rate confidence 0.0-1.0 for each claim
- Mark cultural_context as "Universal" or "Context: [specific culture]"
- Include devil's advocate critique (one per commit)
- List alternative viewpoints PER ENTRY (each entry gets its own unique alternatives)
- Flag cultural assumptions"""
        else:
            json_format = """{
  "topic": "brief_topic_name",
  "summary": "One sentence overview",
  "entries": [
    {
      "content": "Knowledge statement",
      "tags": ["tag1", "tag2"],
      "confidence": 0.8,
      "sources": ["participant_name"],
      "reasoning": "Why notable",
      "alternatives": ["Alternative perspective specific to THIS entry"]
    }
  ],
  "devil_advocate": "Critical analysis of the overall extraction",
  "flagged_assumptions": ["Assumption if any"]
}"""
            rules_section = """RULES:
- Rate confidence 0.0-1.0 for each claim
- Include devil's advocate critique (one per commit, not per entry)
- List alternative viewpoints PER ENTRY (each entry gets its own unique alternatives)
- Flag problematic assumptions"""

        return f"""CRITICAL INSTRUCTION: You must respond with ONLY valid JSON. No explanations before or after. No markdown code blocks. Just raw JSON.
{cultural_section}
CONVERSATION:
{messages_text}

TASK: Extract structured knowledge with bias mitigation.

REQUIRED JSON FORMAT (output ONLY this, nothing else):
{json_format}

{rules_section}

DO NOT include any explanatory text. DO NOT use markdown. Output ONLY the JSON object."""

    def _get_self_reflection_extraction_prompt(self, messages_text: str, cultural_section: str) -> str:
        """Build extraction prompt optimized for self-reflection conversations.

        Focuses on: behavioral patterns, habits, identity insights, improvement areas.
        Key difference from general: devil's advocate critiques insights, not the process.
        """
        json_format = """{
  "topic": "reflection_topic_name",
  "summary": "One sentence: what was reflected on and the key realization",
  "entries": [
    {
      "content": "Specific behavior, habit, pattern, or identity insight",
      "tags": ["behavior_pattern", "habit", "identity", "emotion", "goal"],
      "confidence": 0.8,
      "sources": ["participant_name"],
      "reasoning": "Context or evidence supporting this insight"
    }
  ],
  "behavioral_patterns": ["Recurring behaviors or habits identified"],
  "identity_insights": ["Insights about values, goals, or self-perception"],
  "improvement_areas": ["Areas mentioned for growth or change"],
  "devil_advocate": "Critique the INSIGHTS themselves — what assumptions might be wrong, what context might be missing — but do NOT question whether reflection was warranted",
  "flagged_assumptions": ["Statements presented as facts that might be projections"]
}"""

        rules_section = """EXTRACTION RULES FOR SELF-REFLECTION CONVERSATIONS:
1. BEHAVIORS: Capture specific recurring behaviors ("I tend to work until 3 AM")
2. HABITS: Extract named habits, routines, or patterns
3. IDENTITY: Note values, self-perception, "who am I" explorations
4. NUANCE: Self-reflection is inherently uncertain — preserve "maybe", "I think", "seems like"
5. IMPROVEMENT: What the person wants to change, grow, or explore
6. DEVIL'S ADVOCATE — CRITICAL RULE:
   - CORRECT: "This insight assumes X is a problem, but what if it's a coping strategy?"
   - CORRECT: "The conclusion may overlook Y factor"
   - WRONG: "Why reflect on this?" / "Trigger threshold too low" / "This doesn't warrant analysis"
   - The devil's advocate should challenge the SUBSTANCE of insights, never the act of reflecting
7. CONFIDENCE: Lower (0.6-0.75) for uncertain self-assessments, higher (0.85+) for clearly stated patterns
"""

        return f"""CRITICAL INSTRUCTION: You must respond with ONLY valid JSON. No explanations before or after. No markdown code blocks. Just raw JSON.

CONVERSATION TYPE: Self-Reflection (personal behavior, habits, identity analysis)
{cultural_section}
CONVERSATION:
{messages_text}

TASK: Extract behavioral patterns, identity insights, and improvement areas from self-reflection.

REQUIRED JSON FORMAT (output ONLY this, nothing else):
{json_format}

{rules_section}

DO NOT include any explanatory text. DO NOT use markdown. Output ONLY the JSON object."""

    async def _calculate_knowledge_score(self) -> float:
        """Calculate knowledge-worthiness score for conversation segment

        Uses LLM to score based on:
        - Substantive information (facts, decisions, insights): +0.3
        - Multiple perspectives discussed: +0.2
        - Consensus reached: +0.2
        - Actionable conclusions: +0.2
        - Novel ideas vs casual chat: +0.1

        Returns:
            Score from 0.0 to 1.0
        """
        # Format messages for analysis
        messages_text = self._format_messages_for_analysis(self.message_buffer[-10:])

        prompt = f"""CRITICAL INSTRUCTION: You must respond with ONLY valid JSON. No explanations, no markdown, no code blocks - just raw JSON.

Task: Analyze this conversation for knowledge-worthiness.

Score 0.0-1.0 based on:
- Substantive information (facts, decisions, insights): +0.3
- Multiple perspectives discussed: +0.2
- Consensus reached: +0.2
- Actionable conclusions: +0.2
- Novel ideas vs casual chat: +0.1

MESSAGES:
{messages_text}

REQUIRED OUTPUT FORMAT (raw JSON only):
{{"score": 0.75, "reasoning": "brief explanation"}}

DO NOT include any text before or after the JSON. DO NOT use markdown code blocks. DO NOT explain your analysis outside the JSON."""

        try:
            # Infer inference settings (uses tracked settings if available, otherwise infers from conversation type)
            compute_host, model, provider = self._infer_inference_settings()

            # Use AI query function if available (supports remote inference), otherwise use llm_manager (local only)
            response = None
            primary_error = None
            if self.ai_query_func:
                try:
                    result = await self.ai_query_func(
                        prompt=prompt,
                        compute_host=compute_host,
                        model=model,
                        provider=provider
                    )
                    response = result["response"]
                except Exception as primary_error:
                    # Try fallback: if primary was remote, try local; if primary was local, try remote
                    fallback_attempted = False

                    # Case 1: Remote failed, retry here — on the cold fallback,
                    # never on the global text default: the retry carries the
                    # same transcript as the call that failed.
                    local_retry = self._cold_fallback_alias() if compute_host else None
                    if local_retry:
                        self._guard_fallback_target(None, local_retry, primary_error)
                        logger.warning("Remote inference failed, retrying on '%s': %s", local_retry, primary_error)
                        fallback_attempted = True
                        try:
                            result = await self.ai_query_func(
                                prompt=prompt,
                                compute_host=None,  # Force local inference
                                model=None,
                                provider=local_retry
                            )
                            response = result["response"]
                            # The retry is right — extraction still ran — but a
                            # peer's refusal (D2) must not read back as a plain
                            # success with nothing saying the peer refused.
                            self._note_compute_fallback(
                                node_id=compute_host,
                                requested_alias=provider,
                                reason=str(primary_error),
                                fallback_alias=local_retry,
                            )
                            primary_error = None  # Success! Clear error
                        except Exception as local_error:
                            logger.error("Local inference fallback also failed: %s", local_error)

                    # Case 2: Local failed (or wasn't configured), try remote as fallback for peer conversations.
                    # Skip the peer entirely when it is known not to be on a proved
                    # connection — the host now refuses an unproved tier (D2), so
                    # dialling it only spends a round trip on a call that was
                    # always going to be refused, logged as a misleading ERROR.
                    elif not compute_host and (self.conversation_id.startswith("dpc-node-") or self.last_compute_host):
                        remote_host = self.last_compute_host or self.conversation_id
                        proved, tier = self._check_peer_proof(remote_host)
                        if proved is False:
                            logger.info(
                                "Not retrying peer %s for knowledge extraction — connection "
                                "is not proved (tier=%s), the host would refuse it: %s",
                                remote_host[:20], tier, primary_error,
                            )
                        else:
                            self._guard_fallback_target(remote_host, None, primary_error, model=self.last_model)
                            logger.warning("Local inference failed, trying remote inference as fallback: %s", primary_error)
                            fallback_attempted = True
                            try:
                                result = await self.ai_query_func(
                                    prompt=prompt,
                                    compute_host=remote_host,  # Try peer compute
                                    model=self.last_model,
                                    provider=None
                                )
                                response = result["response"]
                                primary_error = None  # Success! Clear error
                            except Exception as remote_error:
                                logger.error("Remote inference fallback also failed: %s", remote_error)

                    # If no fallback attempted or both failed, raise original error
                    if primary_error:
                        if not fallback_attempted:
                            logger.error("Inference failed and no fallback available")
                        else:
                            logger.error("Both primary and fallback inference failed")
                        raise primary_error
            else:
                # Fallback to direct llm_manager call (local only)
                response = await self.llm_manager.query(
                    prompt=prompt,
                    provider_alias=provider
                )

            # Try to extract JSON if wrapped in markdown or text
            import json
            import re

            # Try to find JSON in the response
            json_match = re.search(r'\{[^{}]*"score"[^{}]*\}', response)
            if json_match:
                json_str = json_match.group(0)
                result = json.loads(json_str)
                return float(result.get('score', 0.0))
            else:
                # Try parsing the whole response
                result = json.loads(response.strip())
                return float(result.get('score', 0.0))
        except knowledge_routing.FallbackNeedsConsent:
            raise  # a refusal, not a score of 0.0
        except Exception as e:
            logger.error("Error calculating knowledge score: %s", e, exc_info=True)
            logger.error("  LLM Response preview: %s...", response[:200] if 'response' in locals() and response is not None and isinstance(response, str) else 'N/A')
            return 0.0

    def _detect_consensus(self) -> bool:
        """Detect if group has reached agreement

        Looks for consensus signals in recent messages:
        - "sounds good", "agreed", "let's go with"
        - "I'm on board", "works for me"
        - "approved", "✅"

        Returns:
            True if consensus detected, False otherwise
        """
        consensus_signals = [
            "sounds good",
            "agreed",
            "agree",
            "let's go with",
            "i'm on board",
            "works for me",
            "approved",
            "✅",
            "👍",
            "yes",
            "that works",
            "makes sense",
            "good idea"
        ]

        recent_messages = self.message_buffer[-5:]
        consensus_count = 0

        for msg in recent_messages:
            text_lower = msg.text.lower()
            if any(signal in text_lower for signal in consensus_signals):
                consensus_count += 1

        # Need majority of participants to express agreement
        threshold = len(self.participants) * 0.6
        return consensus_count >= threshold

    def _extract_json_object(self, text: str) -> Optional[str]:
        """Extract the first balanced JSON object from text, handling arbitrary nesting.

        Unlike a simple regex, this correctly handles 3+ levels of nesting so that
        the outermost JSON object is always returned, not an inner fragment.
        """
        start = text.find('{')
        if start == -1:
            return None
        depth = 0
        in_string = False
        escape_next = False
        for i, char in enumerate(text[start:], start):
            if escape_next:
                escape_next = False
                continue
            if char == '\\' and in_string:
                escape_next = True
                continue
            if char == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        return None  # Unbalanced braces

    def _escape_control_chars_in_strings(self, s: str) -> str:
        """Escape raw \\n / \\r / \\t that appear inside JSON string values.

        LLMs sometimes emit JSON with literal newlines inside string content,
        which is invalid per RFC 8259. Walk the input char-by-char, track whether
        we are inside a string, and escape control chars only when inside.
        """
        out = []
        in_string = False
        escape_next = False
        for ch in s:
            if escape_next:
                out.append(ch)
                escape_next = False
                continue
            if ch == '\\' and in_string:
                out.append(ch)
                escape_next = True
                continue
            if ch == '"':
                in_string = not in_string
                out.append(ch)
                continue
            if in_string:
                if ch == '\n':
                    out.append('\\n')
                    continue
                if ch == '\r':
                    out.append('\\r')
                    continue
                if ch == '\t':
                    out.append('\\t')
                    continue
            out.append(ch)
        return ''.join(out)

    def _repair_json(self, json_str: str) -> str:
        """Attempt to repair common JSON malformations from LLM responses.

        Handles:
        - Missing closing braces
        - Trailing commas
        - Missing commas between array/object elements
        - Markdown code block wrappers
        - Raw newlines/tabs/CRs inside JSON string values

        Args:
            json_str: Potentially malformed JSON string

        Returns:
            Repaired JSON string (best effort)
        """
        import re

        # Remove markdown code blocks
        json_str = re.sub(r'```(?:json)?\s*', '', json_str)
        json_str = json_str.strip()

        # Escape raw control chars inside string values (LLM emits literal newlines
        # in multi-line summary/content fields — this is the #1 repair-failure cause).
        json_str = self._escape_control_chars_in_strings(json_str)

        # Fix invalid JSON escape sequences (e.g. \U, \e from Windows paths)
        def _fix_escape(m):
            return '\\\\' + m.group(1)
        json_str = re.sub(r'\\([^"\\/bfnrtu])', _fix_escape, json_str)

        # Remove trailing commas before closing brackets/braces
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)

        # Count opening and closing braces
        open_braces = json_str.count('{')
        close_braces = json_str.count('}')
        open_brackets = json_str.count('[')
        close_brackets = json_str.count(']')

        # Add missing closing braces
        if open_braces > close_braces:
            json_str += '}' * (open_braces - close_braces)

        # Add missing closing brackets
        if open_brackets > close_brackets:
            json_str += ']' * (open_brackets - close_brackets)

        # Try to fix missing commas between array elements (heuristic)
        # Example: ["item1" "item2"] -> ["item1", "item2"]
        json_str = re.sub(r'"\s+"', '", "', json_str)

        # Try to fix missing commas between object properties
        # Example: {"a": 1 "b": 2} -> {"a": 1, "b": 2}
        json_str = re.sub(r'([}\]0-9"])\s+"', r'\1, "', json_str)

        return json_str

    async def _generate_commit_proposal(
        self,
        proposed_by: str = "auto_monitor",
        initiated_by: str = "auto_monitor",
    ) -> KnowledgeCommitProposal:
        """Generate knowledge commit proposal from conversation

        Uses bias-aware prompting to extract structured knowledge with:
        - Multi-perspective analysis
        - Cultural assumptions flagged (if enabled)
        - Alternative viewpoints
        - Confidence scores
        - Devil's advocate critique

        Returns:
            KnowledgeCommitProposal object
        """
        # The anchor is read before the model runs, not after: extraction takes
        # seconds to minutes and the conversation keeps moving underneath it.
        # Both the proposal and the error proposal below must name the same
        # window, or two voters could verify against different ones.

        async with async_log_operation_resources("knowledge_extraction", self.conversation_id):
            # Detect conversation type (v0.9.3)
            self.conversation_type = self._detect_conversation_type()
            logger.info("Monitor %s: Detected conversation type: %s",
                       self.conversation_id, self.conversation_type)

            # Get cultural perspectives setting
            cultural_perspectives_enabled = False
            if self.settings:
                cultural_perspectives_enabled = self.settings.get_cultural_perspectives_enabled()

            # Load participant cultural contexts (only if enabled)
            cultural_contexts = []
            if cultural_perspectives_enabled:
                for participant in self.participants:
                    if 'context' in participant:
                        context = participant['context']
                        if hasattr(context, 'cognitive_profile') and context.cognitive_profile:
                            if context.cognitive_profile.cultural_background:
                                cultural_contexts.append(context.cognitive_profile.cultural_background)

            # Format conversation
            # Use full_conversation for manual extraction (includes all messages)
            # Use message_buffer only for automatic incremental extraction
            messages_to_analyze = self.full_conversation if self.full_conversation else self.message_buffer
            _anchor_hashes = self.window_content_hashes(messages_to_analyze)
            messages_text = self._format_messages_for_analysis(messages_to_analyze)

            # Extract voice transcriptions from message_history (v0.13.2+)
            # Includes transcribed text for knowledge extraction
            transcriptions_text = self._extract_transcriptions_from_history()
            messages_text += transcriptions_text

            # Build cultural context section (conditional)
            cultural_section = ""
            if cultural_perspectives_enabled:
                cultural_section = f"""
PARTICIPANTS' CULTURAL CONTEXTS:
{', '.join(cultural_contexts) if cultural_contexts else 'Not specified'}
"""

            # LLM confirmation for self-reflection candidate (keyword pre-filter ran in _detect_conversation_type)
            if self.conversation_type == "self_reflection_candidate":
                confirmed = await self._is_self_reflection_conversation(messages_text)
                self.conversation_type = "self_reflection" if confirmed else "general"

            # Select type-specific prompt builder (v0.9.3)
            if self.conversation_type == "task":
                prompt = self._get_task_extraction_prompt(messages_text, cultural_section)
            elif self.conversation_type == "technical":
                prompt = self._get_technical_extraction_prompt(messages_text, cultural_section)
            elif self.conversation_type == "decision":
                prompt = self._get_decision_extraction_prompt(messages_text, cultural_section)
            elif self.conversation_type == "self_reflection":
                prompt = self._get_self_reflection_extraction_prompt(messages_text, cultural_section)
            else:  # general (fallback)
                prompt = self._get_general_extraction_prompt(messages_text, cultural_section)

            response = None  # the refusal below asks for it, and choosing the model may fail before there is one
            try:
                # Infer inference settings (uses tracked settings if available, otherwise infers from conversation type)
                compute_host, model, provider = self._infer_inference_settings()

                # Use AI query function if available (supports remote inference), otherwise use llm_manager (local only)
                inference_result = None  # Save for metadata extraction
                primary_error = None
                if self.ai_query_func:
                    try:
                        inference_result = await self.ai_query_func(
                            prompt=prompt,
                            compute_host=compute_host,
                            model=model,
                            provider=provider
                        )
                        response = inference_result["response"]
                    except Exception as primary_error:
                        # Try fallback: if primary was remote, try local; if primary was local, try remote
                        fallback_attempted = False

                        # Case 1: Remote failed, retry here — on the cold fallback,
                        # never on the global text default: the retry carries the
                        # same transcript as the call that failed.
                        local_retry = self._cold_fallback_alias() if compute_host else None
                        if local_retry:
                            self._guard_fallback_target(None, local_retry, primary_error)
                            logger.warning("Remote inference failed, retrying on '%s': %s", local_retry, primary_error)
                            fallback_attempted = True
                            try:
                                inference_result = await self.ai_query_func(
                                    prompt=prompt,
                                    compute_host=None,  # Force local inference
                                    model=None,
                                    provider=local_retry
                                )
                                response = inference_result["response"]
                                # Same shape as _calculate_knowledge_score's copy of this
                                # block — a papered-over peer refusal must not go silent
                                # here either (THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL).
                                self._note_compute_fallback(
                                    node_id=compute_host,
                                    requested_alias=provider,
                                    reason=str(primary_error),
                                    fallback_alias=local_retry,
                                )
                                primary_error = None  # Success! Clear error
                            except Exception as local_error:
                                logger.error("Local inference fallback also failed: %s", local_error)

                        # Case 2: Local failed (or wasn't configured), try remote as fallback
                        # Works for peer conversations (dpc-node-) and group conversations (last_compute_host set).
                        # Skipped when the target is known not to be on a proved
                        # connection — see the matching comment in _calculate_knowledge_score.
                        elif not compute_host and (self.conversation_id.startswith("dpc-node-") or self.last_compute_host):
                            remote_host = self.last_compute_host or self.conversation_id
                            proved, tier = self._check_peer_proof(remote_host)
                            if proved is False:
                                logger.info(
                                    "Not retrying %s for knowledge extraction — connection is not "
                                    "proved (tier=%s), the host would refuse it: %s",
                                    remote_host[:20], tier, primary_error,
                                )
                            else:
                                self._guard_fallback_target(remote_host, None, primary_error, model=self.last_model)
                                logger.warning("Local inference failed, trying remote compute %s as fallback: %s", remote_host[:20], primary_error)
                                fallback_attempted = True
                                try:
                                    inference_result = await self.ai_query_func(
                                        prompt=prompt,
                                        compute_host=remote_host,
                                        model=self.last_model,
                                        provider=None
                                    )
                                    response = inference_result["response"]
                                    primary_error = None  # Success! Clear error
                                except Exception as remote_error:
                                    logger.error("Remote inference fallback also failed: %s", remote_error)

                        # If no fallback attempted or both failed, raise original error
                        if primary_error:
                            if not fallback_attempted:
                                logger.error("Inference failed and no fallback available")
                            else:
                                logger.error("Both primary and fallback inference failed")
                            raise primary_error
                else:
                    # Fallback to direct llm_manager call (local only)
                    response = await self.llm_manager.query(
                        prompt=prompt,
                        provider_alias=provider
                    )

                # Try to extract and parse JSON from response (with repair attempts)
                import json
                import re

                # Guard: empty/whitespace-only response means the LLM produced no JSON
                # to parse at all (commonly: thinking-budget exhausted before text
                # generation started, see DPC chat S133 [B2]). Skip the parse loop
                # rather than running repair on an empty string and raising a
                # confusing "Expecting value" error.
                if not response or not response.strip():
                    logger.warning(
                        "LLM returned empty response for %s — skipping proposal generation",
                        self.conversation_id,
                    )
                    raise ValueError("LLM returned empty response (no JSON to parse)")

                result = None
                json_str = None

                # Attempt 1: Extract outermost JSON object with balanced-bracket parser.
                # Handles arbitrary nesting depth — the old regex only handled 2 levels and
                # would capture an inner fragment (e.g. the bias section) when the LLM wraps
                # its output in a 3-level structure like {"analysis": {"entries": [...]}}.
                json_str = self._extract_json_object(response)
                if json_str:
                    try:
                        result = json.loads(json_str)
                    except json.JSONDecodeError:
                        # Attempt 2: Try repairing the extracted JSON
                        try:
                            repaired = self._repair_json(json_str)
                            result = json.loads(repaired)
                            logger.debug("Successfully repaired malformed JSON")
                        except json.JSONDecodeError as e:
                            logger.warning("Failed to repair extracted JSON: %s", e)
                            result = None

                # Attempt 3: Try parsing whole response
                if result is None:
                    try:
                        result = json.loads(response.strip())
                    except json.JSONDecodeError:
                        # Attempt 4: Try repairing the whole response
                        try:
                            repaired = self._repair_json(response.strip())
                            result = json.loads(repaired)
                            logger.debug("Successfully repaired malformed response")
                        except json.JSONDecodeError as e:
                            # All attempts failed
                            raise ValueError(f"Failed to extract valid JSON after repair attempts: {e}")

                # Determine extraction model and host from inference result
                extraction_model_name = model  # From _infer_inference_settings()
                if not extraction_model_name and inference_result:
                    # Try to extract from inference result dict (has model, provider, compute_host)
                    extraction_model_name = inference_result.get('model')

                extraction_host_name = "local" if not compute_host else compute_host

                # Build knowledge entries
                if not result.get('entries'):
                    logger.warning(
                        "Knowledge extraction returned no entries for %s. "
                        "Result keys: %s | Response preview: %.300s",
                        self.conversation_id,
                        list(result.keys()),
                        response,
                    )
                entries = []
                for entry_data in result.get('entries', []):
                    source = KnowledgeSource(
                        type="ai_summary",
                        conversation_id=self.conversation_id,
                        participants=[p['node_id'] for p in self.participants],
                        confidence_score=entry_data.get('confidence', 1.0),
                        sources_cited=entry_data.get('sources', []),
                        cultural_perspectives_considered=result.get('cultural_perspectives', []),
                        extraction_model=extraction_model_name,
                        extraction_host=extraction_host_name
                    )

                    # Handle cultural context (only if enabled)
                    cultural_context = entry_data.get('cultural_context', 'Universal') if cultural_perspectives_enabled else 'Universal'
                    entry = KnowledgeEntry(
                        content=entry_data.get('content', ''),
                        tags=entry_data.get('tags', []),
                        source=source,
                        confidence=entry_data.get('confidence', 1.0),
                        cultural_specific=(cultural_context != 'Universal') if cultural_perspectives_enabled else False,
                        requires_context=[cultural_context] if (cultural_perspectives_enabled and cultural_context != 'Universal') else [],
                        # Per-entry alternatives (S34 fix). Fallback to commit-level for backward compat.
                        alternative_viewpoints=entry_data.get('alternatives', []) or result.get('alternatives', [])
                    )
                    entries.append(entry)

                # Calculate average confidence
                avg_confidence = sum(e.confidence for e in entries) / len(entries) if entries else 1.0

                # Sanitize alternatives (convert objects to strings if needed)
                raw_alternatives = result.get('alternatives', [])
                alternatives = []
                for alt in raw_alternatives:
                    if isinstance(alt, str):
                        alternatives.append(alt)
                    elif isinstance(alt, dict):
                        # Extract string from dict (common AI response pattern)
                        alternatives.append(alt.get('description') or alt.get('text') or alt.get('content') or str(alt))
                    else:
                        alternatives.append(str(alt))

                # Sanitize devil_advocate (convert object to string if needed)
                raw_devil_advocate = result.get('devil_advocate')
                if raw_devil_advocate is None:
                    devil_advocate = None
                elif isinstance(raw_devil_advocate, str):
                    devil_advocate = raw_devil_advocate
                elif isinstance(raw_devil_advocate, dict):
                    # Extract string from dict (common AI response pattern)
                    devil_advocate = (raw_devil_advocate.get('critique') or
                                     raw_devil_advocate.get('analysis') or
                                     raw_devil_advocate.get('text') or
                                     raw_devil_advocate.get('content') or
                                     str(raw_devil_advocate))
                else:
                    devil_advocate = str(raw_devil_advocate)

                # Create proposal (extraction_model_name and extraction_host_name already determined above)
                proposal = KnowledgeCommitProposal(
                    conversation_id=self.conversation_id,
                    topic=result.get('topic', 'conversation_summary'),
                    summary=result.get('summary', 'Knowledge from group discussion'),
                    entries=entries,
                    participants=[p['node_id'] for p in self.participants],
                    based_on_content_hashes=_anchor_hashes,
                    proposed_by=proposed_by,
                    initiated_by=initiated_by,
                    cultural_perspectives=result.get('cultural_perspectives', []),
                    alternatives=alternatives,
                    flagged_assumptions=result.get('flagged_assumptions', []),
                    devil_advocate=devil_advocate,
                    avg_confidence=avg_confidence,
                    extraction_model=extraction_model_name,
                    extraction_host=extraction_host_name,
                    status='proposed'
                )

                return proposal

            except knowledge_routing.FallbackNeedsConsent:
                raise  # a refusal for KnowledgeService to name, not a failed extraction
            except Exception as e:
                logger.error("Error generating commit proposal: %s", e, exc_info=True)
                logger.error("  LLM Response preview: %s...", response[:300] if 'response' in locals() and response is not None and isinstance(response, str) else 'N/A')

                # Determine error message based on exception type
                error_msg = 'Failed to extract knowledge'
                error_str = str(e).lower()

                if 'access denied' in error_str or 'not authorized' in error_str:
                    error_msg += ' - Remote inference denied and no local provider available'
                elif 'not connected' in error_str or 'connection' in error_str:
                    error_msg += ' - Service not available (check if Ollama/AI provider is running)'
                elif 'no providers configured' in error_str or 'provider not found' in error_str:
                    error_msg += ' - No AI provider configured. Add a provider in Settings'
                elif 'connection refused' in error_str or 'timeout' in error_str:
                    error_msg += ' - AI service not responding (is Ollama running?)'
                elif 'model not found' in error_str:
                    error_msg += ' - Model not available. Check your AI provider configuration'
                elif response:
                    error_msg += ' - LLM did not return valid JSON'
                else:
                    error_msg += f' - {str(e)[:100]}'

                # Return empty proposal on error
                return KnowledgeCommitProposal(
                    conversation_id=self.conversation_id,
                    topic='error',
                    summary=error_msg,
                    participants=[p['node_id'] for p in self.participants],
                    based_on_content_hashes=_anchor_hashes,
                )

    def _format_messages_for_analysis(self, messages: List[Message]) -> str:
        """Format messages as text for LLM analysis

        Args:
            messages: List of messages to format

        Returns:
            Formatted string
        """
        lines = []
        for msg in messages:
            # Handle both string and datetime timestamp formats
            if isinstance(msg.timestamp, str):
                timestamp = msg.timestamp.split('T')[1][:8] if 'T' in msg.timestamp else msg.timestamp
            else:
                # datetime object - format as HH:MM:SS
                timestamp = msg.timestamp.strftime('%H:%M:%S')
            lines.append(f"[{timestamp}] {msg.sender_name}: {msg.text}")
        return "\n".join(lines)

    def _extract_transcriptions_from_history(self) -> str:
        """Extract voice transcription text from message_history

        Scans message_history for voice attachments with transcriptions and
        formats them for inclusion in knowledge extraction prompts.

        Returns:
            Formatted string with voice transcriptions, or empty string if none found
        """
        transcriptions = []

        for msg in self.message_history:
            attachments = msg.get("attachments", [])
            for attachment in attachments:
                if attachment.get("type") == "voice":
                    transcription = attachment.get("transcription")
                    if isinstance(transcription, str):
                        # Older Telegram history stored the bare text.
                        transcription = {"text": transcription}
                    if transcription and transcription.get("text"):
                        # Format: "Voice message from [sender]: [transcription text]"
                        role = msg.get("role", "user")
                        sender_label = "You" if role == "user" else "Peer"

                        text = transcription["text"]
                        provider = transcription.get("provider", "unknown")
                        confidence = transcription.get("confidence", 0.0)

                        # Format with metadata for context
                        transcriptions.append(
                            f"{sender_label} (voice message, transcribed by {provider}, "
                            f"confidence: {confidence:.2f}): {text}"
                        )

        if transcriptions:
            return "\n\nVOICE MESSAGE TRANSCRIPTIONS:\n" + "\n".join(transcriptions)
        else:
            return ""

    def reset(self):
        """Reset monitor state"""
        self.message_buffer = []
        self.knowledge_score = 0.0

    def get_stats(self) -> Dict[str, Any]:
        """Get monitor statistics

        Returns:
            Dictionary with stats
        """
        return {
            'conversation_id': self.conversation_id,
            'participants': len(self.participants),
            'messages_buffered': len(self.message_buffer),
            'current_knowledge_score': self.knowledge_score,
            'proposals_created': self.proposals_created,
            'last_analysis': self.last_analysis_time
        }

    # --- Token Tracking Methods (Phase 2) ---

    def set_token_limit(self, limit: int):
        """Set the token limit for this conversation

        Args:
            limit: Maximum tokens for the model's context window
        """
        self.token_limit = limit

    def update_token_count(self, tokens: int):
        """Update the current token count

        Args:
            tokens: Number of tokens to add to the count
        """
        self.current_token_count += tokens

    def set_token_count(self, tokens: int):
        """Set the current token count (replaces instead of adding)

        IMPORTANT: Use this method for prompt tokens, NOT update_token_count(),
        to avoid double-counting conversation history!

        The prompt_tokens from LLM already includes:
        - System instructions
        - Personal/device contexts
        - FULL conversation history
        - Current query

        So we REPLACE the count, not ADD to it.

        Args:
            tokens: Total prompt tokens (from LLM metadata)
        """
        self.current_token_count = tokens

    def get_token_usage(self) -> Dict[str, Any]:
        """Get current token usage statistics

        Returns:
            Dictionary with token usage info
        """
        usage_percent = self.current_token_count / self.token_limit if self.token_limit > 0 else 0.0
        return {
            'conversation_id': self.conversation_id,
            'tokens_used': self.current_token_count,
            'token_limit': self.token_limit,
            'usage_percent': usage_percent,
            'should_warn': usage_percent >= self.token_warning_threshold
        }

    def should_suggest_extraction(self, threshold: Optional[float] = None) -> bool:
        """Check if knowledge extraction should be suggested based on token usage

        Args:
            threshold: Optional custom threshold (uses default if None)

        Returns:
            True if token usage exceeds threshold
        """
        effective_threshold = threshold if threshold is not None else self.token_warning_threshold
        usage_percent = self.current_token_count / self.token_limit if self.token_limit > 0 else 0.0
        return usage_percent >= effective_threshold

    def reset_token_count(self):
        """Reset token count (after knowledge extraction)"""
        self.current_token_count = 0

    # --- Conversation History Methods (Phase 7) ---

    def add_message(self, role: str, content: str, attachments: Optional[List[Dict[str, Any]]] = None,
                    timestamp: Optional[str] = None, sender_node_id: Optional[str] = None,
                    sender_name: Optional[str] = None, message_id: Optional[str] = None,
                    thinking: Optional[str] = None, streaming_raw: Optional[str] = None,
                    source: Optional[str] = None, sender_type: Optional[str] = None,
                    agent_owner: Optional[str] = None,
                    tool_calls: Optional[List[Dict[str, Any]]] = None,
                    signature_fields: Optional[Dict[str, Any]] = None,
                    mention_depth: Optional[int] = None,
                    reply_to_message_id: Optional[str] = None,
                    turn_end: Optional[str] = None,
                    task_type: Optional[str] = None,
                    message_source: Optional[str] = None,
                    telegram_chat_id: Optional[str] = None,
                    speed_summary: Optional[Dict[str, Any]] = None,
                    stop_notes: Optional[List[Dict[str, Any]]] = None,
                    verification: Optional[str] = None,
                    author_kind: Optional[str] = None,
                    unbacked_claim: Optional[Dict[str, Any]] = None):
        """Add a message to the conversation history

        Args:
            role: 'user' or 'assistant' (or 'peer')
            content: Message content
            attachments: Optional list of attachment metadata dicts
                Example: [{"type": "file", "filename": "...", "size_bytes": 123, ...}]
            timestamp: Optional ISO format timestamp (e.g., "2026-01-19T12:34:56Z")
            sender_node_id: Optional sender node ID (for proper attribution in chat history)
            sender_name: Optional sender display name
            message_id: Optional unique message ID (auto-generated if not provided)
            thinking: Optional extended chain-of-thought from reasoning models (persisted to history.json)
            streaming_raw: Optional full streamed text output (persisted to history.json, for UI restore)
            turn_end: One of TURN_END_VALUES when the turn ended without an answer;
                absent on an answer
            task_type: The scheduled task type ('check_back', 'chat') whose run
                wrote this prompt; absent on anything a person or a peer sent
            message_source: The source of the agent turn this record opens or
                answers (ui, telegram, telegram_owner, ...; is_owner_caller), so
                the history shows which turns had the owner's memory
            telegram_chat_id: The Telegram chat a message came from; a reply to
                the turn goes there and nowhere else
            speed_summary: The finished turn's strip of an agent answer
                (`loop.speed_summary_of`), shown again after a reload. Local:
                set after the hashes and the signature, and never exported
            stop_notes: The Stop lines of a turn the user stopped, `[{kind, who, ts,
                text}]` (loop.py STOP_NOTE_KINDS), shown again in the finished
                message's progress block. Local like `speed_summary`: set after the
                hashes and the signature, never exported, never kept from a peer
            unbacked_claim: `{claims, traces}` of an agent answer that reported actions in
                a turn that made no tool call (loop trace `unbacked_claim`), drawn as a mark
                under the answer. Local like `stop_notes`
            verification: The record's signature verdict, as the readers and the
                UI know the word. An own record (no `signature_fields`) is marked
                "own" — this node wrote it, so no signature was checked because
                there was nothing to check. A peer's record takes only the
                verdict the caller checked (verified / unverified / legacy) and
                is never stamped "own" here; without one passed, it gets no key
                at all rather than a guess. An explicit value wins either way.
            author_kind: The writer's kind as this node decided it at arrival:
                "external agent" for a post whose sender is registered as an
                `ext:` agent of the group (the stamp the group paths put on the
                ConvMessage, and the merge callback's answer). Absent for
                everything else — the kind is then read off `sender_type` at
                render time — and never re-derived later, so a tag removed
                after arrival does not relabel old lines. Outside both hashes
                like `verification`, and never exported: it is this node's own
                label, unsigned, and a peer must not be able to plant one in
                this node's prompt.

        Note: This also adds to message_buffer and full_conversation for knowledge extraction.
        thinking and streaming_raw are stored in history.json but excluded from knowledge extraction.
        A record with turn_end is kept out of both buffers.
        """
        import uuid

        if turn_end is not None and turn_end not in TURN_END_VALUES:
            raise ValueError(f"turn_end must be one of {sorted(TURN_END_VALUES)}, got {turn_end!r}")

        # Generate unique message ID if not provided (v0.20.0)
        if not message_id:
            message_id = str(uuid.uuid4())

        # A record with no timestamp cannot be ordered by anything, and the UI
        # then invents one from the clock at load time — so it sorts below every
        # real message, at a place that moves on every reload. Two file notes
        # written that way (2026-08-07) read as "sent just now" days later. The
        # default is here rather than at each caller because the next caller to
        # forget should not be able to produce such a record at all; a timestamp
        # the caller supplies is never touched, since a peer's is covered by
        # their signature.
        if not timestamp:
            timestamp = datetime.now(timezone.utc).isoformat()

        # Add to message_history (for chat history sync)
        message_dict = {"id": message_id, "role": role, "content": content}
        if attachments:
            message_dict["attachments"] = attachments
        message_dict["timestamp"] = timestamp
        if sender_node_id:
            message_dict["sender_node_id"] = sender_node_id
        if sender_name:
            message_dict["sender_name"] = sender_name
        if thinking:
            message_dict["thinking"] = thinking
        if streaming_raw:
            message_dict["streaming_raw"] = streaming_raw
        if source:
            message_dict["source"] = source
        if sender_type:
            message_dict["sender_type"] = sender_type
        if agent_owner:
            message_dict["agent_owner"] = agent_owner
        if tool_calls:
            message_dict["tool_calls"] = tool_calls
        if mention_depth:
            message_dict["mention_depth"] = mention_depth
        if reply_to_message_id:
            message_dict["reply_to_message_id"] = reply_to_message_id
        if turn_end:
            message_dict["turn_end"] = turn_end
        if task_type:
            message_dict["task_type"] = task_type
        if message_source:
            message_dict["message_source"] = message_source
        if telegram_chat_id:
            message_dict["telegram_chat_id"] = str(telegram_chat_id)

        # Track message ID for deduplication (v0.20.0)
        self.message_ids.add(message_id)
        self._history_dirty = True

        # Compute msg_index (1-based) and chain_hash (MSG-CHAIN, S105)
        prev_index = max((m.get("msg_index", 0) for m in self.message_history), default=0)
        msg_index = prev_index + 1 if self.message_history else 1
        message_dict["msg_index"] = msg_index

        prev_hash = self.message_history[-1].get("chain_hash", "genesis") if self.message_history else "genesis"
        message_dict["chain_hash"] = chain_hash_for(message_dict, prev_hash)

        if signature_fields:
            # The author already signed this; keep what was verified. Minting
            # here is how a checked signature became the checker's own, which
            # is why signer_node_id used to name whoever stored the message
            # rather than whoever wrote it.
            for field in ("content_hash", "signature", "signer_node_id",
                          "preimage_version", "tool_calls_digest"):
                if signature_fields.get(field):
                    message_dict[field] = signature_fields[field]
        else:
            # The canonical preimage of specs/dptp_v1.md §4.1 — the same bytes
            # a verifier recomputes. The old four-field string left group_id,
            # sender_name, sender_type, agent_owner and tool_calls outside the
            # signature, and signing one form while checking another rejects
            # honest messages.
            message_dict["content_hash"] = message_content_hash(
                conversation_id=self.conversation_id,
                message_id=message_id,
                sender_node_id=sender_node_id,
                sender_name=sender_name,
                sender_type=sender_type,
                agent_owner=agent_owner,
                timestamp=timestamp,
                content=content,
                tool_calls=tool_calls,
                mention_depth=mention_depth,
            )
            # The value the preimage actually covers under v2. Stored, because a
            # peer receives this and never the calls themselves (ADR-042).
            message_dict["tool_calls_digest"] = digest_of_tool_calls(tool_calls)
            signer = self._get_signer()
            if signer:
                message_dict["signature"] = signer.sign_commit(message_dict["content_hash"])
                message_dict["signer_node_id"] = signer.node_id
                # Stamped so a record can be told from one written before this
                # preimage existed. Without it, every message already on disk —
                # hashed the old four-field way — would be re-exported, fail a
                # verifier's recomputation, and be rejected as tampered.
                message_dict["preimage_version"] = PREIMAGE_VERSION

        # The verdict of the stored record, set after both hashes on purpose:
        # `chain_hash_for` reads six named fields and `message_content_hash`
        # named arguments, so this key enters neither wherever it sits — and a
        # mark inside either would re-hash every record the day it appeared,
        # breaking the chain on this disk and the signature on every peer's.
        # Like the verdict the live path broadcasts, it is this node's
        # judgement of the record, never a fact the author signed; unlike the
        # broadcast, it survives to the next load. A peer's record keeps only
        # what the caller checked — guessing "own" here is how a foreign
        # record would read as this node's.
        if verification is not None:
            message_dict["verification"] = verification
        elif signature_fields is None:
            message_dict["verification"] = "own"

        # The writer's kind, set after both hashes on purpose, like the verdict
        # above: `chain_hash_for` reads six named fields and
        # `message_content_hash` named arguments, so this key enters neither
        # wherever it sits. Decided once here, at arrival, and never from the
        # registrations later — and never exported (export_history ships
        # neither this node's labels nor anything else unsigned).
        if author_kind is not None:
            message_dict["author_kind"] = author_kind

        if speed_summary:
            message_dict["speed_summary"] = dict(speed_summary)
        if stop_notes:
            message_dict["stop_notes"] = [dict(n) for n in stop_notes if isinstance(n, dict)]
        if unbacked_claim:
            message_dict["unbacked_claim"] = {k: list(v) for k, v in dict(unbacked_claim).items()
                                              if k in ("claims", "traces")}

        self.message_history.append(message_dict)

        if turn_end:
            # A stop, a failure or a refusal says nothing about the conversation.
            return

        # Also add to knowledge extraction buffers (v0.13.2 fix for voice messages)
        # Map role to sender info (use different variable names to avoid shadowing)
        if role == "user":
            # User is the local node (first participant is always self)
            km_sender_node_id = self.participants[0]["node_id"] if self.participants else "local"
            km_sender_name = self.participants[0]["name"] if self.participants else "You"
        else:  # role == "assistant" or "peer"
            # Assistant/peer is the conversation partner (second participant)
            km_sender_node_id = self.participants[1]["node_id"] if len(self.participants) > 1 else "peer"
            km_sender_name = self.participants[1]["name"] if len(self.participants) > 1 else "Peer"

        # Create Message object for knowledge extraction (reuse the same message_id)
        message_obj = Message(
            message_id=message_id,
            conversation_id=self.conversation_id,
            sender_node_id=km_sender_node_id,
            sender_name=km_sender_name,
            text=content,
            timestamp=timestamp or datetime.now(timezone.utc).isoformat(),
            attachment_transfer_id=attachments[0].get("transfer_id") if attachments else None  # v0.14.0
        )

        self.message_buffer.append(message_obj)
        self.full_conversation.append(message_obj)

    def rollback_unsaved_message(
        self, message_id: str, *, previous_dirty: Optional[bool] = None
    ) -> bool:
        """Remove an in-memory message whose history save did not succeed.

        Undoes the in-memory mutations performed by `on_message` / `add_message`
        for `message_id` (`message_ids`, `message_history`, `message_buffer`,
        `full_conversation`, and optionally `_history_dirty`) so an in-session
        retry after storage recovers is not dropped as a duplicate or treated
        as an already-held record.

        Returns True if any state for `message_id` was removed.
        """
        if not message_id:
            return False
        removed = False
        if message_id in self.message_ids:
            self.message_ids.discard(message_id)
            removed = True
        before_hist = len(self.message_history)
        self.message_history = [
            m for m in self.message_history if m.get("id") != message_id
        ]
        if len(self.message_history) != before_hist:
            removed = True
        before_buf = len(self.message_buffer)
        self.message_buffer = [
            m for m in self.message_buffer if getattr(m, "message_id", None) != message_id
        ]
        if len(self.message_buffer) != before_buf:
            removed = True
        before_full = len(self.full_conversation)
        self.full_conversation = [
            m for m in self.full_conversation if getattr(m, "message_id", None) != message_id
        ]
        if len(self.full_conversation) != before_full:
            removed = True
        if removed and previous_dirty is not None:
            self._history_dirty = previous_dirty
        return removed

    def get_message_history(self) -> List[Dict[str, str]]:
        """Get the full conversation history

        Returns:
            List of message dicts with 'role' and 'content' keys
        """
        return self.message_history.copy()

    def reverify_author(self, node_id: str) -> int:
        """Re-check this author's signatures now that a certificate exists.

        `unverified` used to be permanent. The flag was written once, on the way
        in, and nothing ever revisited it — so a message that arrived before the
        certificate stayed unproven for good, even after the two nodes finally
        connected. ADR-036 listed the re-check in scope and it was never built.

        The verdict is recomputed rather than trusted from storage, so this also
        repairs records written by the live path, which stored the signature but
        no verdict at all.

        Returns how many records changed.
        """
        if not node_id:
            return 0

        from dpc_protocol.commit_integrity import CommitSigner

        # The file descriptions by this author, kept `unverified` until now,
        # are checked in the same pass (ADR-047 phase 1).
        files_changed = self.reverify_file_descriptions(node_id)

        changed = 0
        for msg in self.message_history:
            if msg.get("signer_node_id") != node_id:
                continue
            content_hash = msg.get("content_hash")
            signature = msg.get("signature")
            if not (content_hash and signature):
                continue
            try:
                result = CommitSigner.verify_signature(node_id, content_hash, signature)
            except Exception:  # noqa: BLE001
                continue
            if result is None:
                continue  # still no certificate; leave it parked
            verdict = "verified" if result else "rejected"
            if msg.get("verification") != verdict:
                msg["verification"] = verdict
                changed += 1

        if changed or files_changed:
            self._history_dirty = True
            self.save_history()
        if changed:
            logger.info(
                "Monitor %s: re-verified %d message(s) from %s",
                self.conversation_id, changed, str(node_id)[:20],
            )
        return changed

    def reverify_file_descriptions(self, node_id: str) -> int:
        """Re-check the file descriptions this author signed, now that its certificate is here.

        A description that arrived before its author's certificate was kept
        `unverified`, and nothing looked at it again: one planted by a member
        under the author's name stayed on the record for good (found in review
        by a fresh subagent, 2026-11-20). Now one that verifies is marked so,
        and one that does not is dropped from the attachment. Does not save:
        `reverify_author` does. Returns how many attachments changed.
        """
        from .signing import FILE_REJECTED, FILE_UNVERIFIED, FILE_VERIFIED

        changed = 0
        for msg in self.message_history:
            for att in msg.get("attachments") or ():
                if not isinstance(att, dict):
                    continue
                description = att.get("file_description")
                if not isinstance(description, dict) or description.get("sender_node_id") != node_id:
                    continue
                if att.get("file_verdict") == FILE_VERIFIED:
                    continue
                verdict = self._file_description_verdict(description)
                if verdict == FILE_VERIFIED:
                    att["file_verdict"] = FILE_VERIFIED
                    changed += 1
                elif verdict == FILE_REJECTED:
                    att.pop("file_description", None)
                    if att.get("file_verdict") == FILE_UNVERIFIED:
                        att.pop("file_verdict", None)
                    logger.warning("Monitor %s: dropped a file description of record %s that "
                                   "does not hold now that %s's certificate is here",
                                   self.conversation_id, msg.get("id"), str(node_id)[:20])
                    changed += 1
        return changed

    def clear_before(self, boundary: str, preserve: bool = True, max_sessions: int = 0) -> int:
        """Archive messages older than a session boundary, keep the rest live.

        A reset agreed while this node was away arrives as a fact rather than a
        command (`session_started_at`, ADR-038 Q3), and the node applies it to
        itself. Wholesale `reset_conversation` would be wrong here: messages
        written *after* the boundary are part of the new session and throwing
        them away would turn a late arrival into a second reset.

        Returns how many left the live history, so the caller can stay quiet
        when the answer is none. They are archived first; a failed archive
        cancels the trim, so a wrong marker hides messages but cannot destroy them.
        `preserve` and `max_sessions` are this node's archive settings, as in
        `reset_conversation`; the caller that applies a synced marker archives always.
        """
        if not boundary:
            return 0

        # Moments, not strings: a record with no readable timestamp stays live and
        # `Z` / `+00:00` spellings order by time, as on every other boundary path.
        kept = [m for m in self.message_history if not is_before_boundary(m, boundary)]
        cut = [m for m in self.message_history if is_before_boundary(m, boundary)]
        dropped = len(cut)
        if not dropped:
            self._advance_live_history_boundary(boundary)
            return 0

        try:
            archive_path = self._archive_messages(cut, reason="marker") if preserve else None
            if archive_path:
                self._prune_archives(self._get_history_path().parent / "archive", max_sessions)
        except Exception as e:  # noqa: BLE001 — any failure keeps the history
            logger.error(
                "Monitor %s: could not archive the %d message(s) predating %s (%s) — nothing dropped",
                self.conversation_id, dropped, boundary, e,
            )
            return 0

        self._advance_live_history_boundary(boundary)
        self.message_history = kept
        kept_ids = {m.get("id") for m in kept}
        self.full_conversation = [
            m for m in self.full_conversation if m.message_id in kept_ids
        ]
        self.message_buffer = [
            m for m in self.message_buffer if m.message_id in kept_ids
        ]
        self.rebuild_message_ids()
        # What the counters measured is gone with the old session.
        self.current_token_count = 0
        self._tokens_after_last_response = 0
        self._tokens_after_last_response_at = None
        self.knowledge_score = 0.0
        self._history_dirty = True
        self.save_history()
        logger.info(
            "Monitor %s: moved %d message(s) predating %s (%s .. %s) to the archive at %s",
            self.conversation_id, dropped, boundary,
            cut[0].get("timestamp"), cut[-1].get("timestamp"), archive_path or "nowhere: not kept by this node's settings",
        )
        return dropped

    @property
    def live_history_boundary(self) -> Optional[str]:
        """This node's own boundary: it keeps no live history older than this.

        Stored in the conversation's settings file, not in history.json (which a
        reset deletes) and not in the group record (which `apply_sync` replaces).
        """
        value = self._load_conversation_settings().get(LIVE_HISTORY_BOUNDARY_KEY)
        return value if parse_moment(value) is not None else None

    def _advance_live_history_boundary(self, moment: str) -> bool:
        """Move the boundary forward to `moment`; never back. True when it moved.

        Every path that clears this conversation comes through here, so the KV
        snapshots of it are deleted first, whether or not the boundary moves
        (ADR-044, KV snapshots amendment, point 7). A clear never fails on it."""
        try:
            kv_snapshots.forget_conversation(self.conversation_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("Monitor %s: KV snapshots of the cleared conversation not forgotten: %s",
                           self.conversation_id, e)
        new = parse_moment(moment)
        if new is None or not self.persist_history:
            return False
        # A folder is not created just to hold a boundary: with nothing stored
        # there is nothing a boundary could keep out.
        if not self._get_settings_path().parent.exists():
            return False
        current = parse_moment(self.live_history_boundary)
        if current is not None and current >= new:
            return False
        settings = self._load_conversation_settings()
        settings[LIVE_HISTORY_BOUNDARY_KEY] = new.astimezone(timezone.utc).isoformat()
        if not self._save_conversation_settings(settings):
            return False
        logger.info(
            "Monitor %s: live-history boundary moved to %s",
            self.conversation_id, settings[LIVE_HISTORY_BOUNDARY_KEY],
        )
        return True

    def _archived_keys(self) -> Set[str]:
        """Ids and content hashes of every record in this conversation's archive."""
        keys: Set[str] = set()
        archive_dir = self._get_history_path().parent / "archive"
        if not archive_dir.exists():
            return keys
        for path in archive_dir.rglob("*_session.json"):
            for msg in _read_messages(path):
                if msg.get("id"):
                    keys.add("id:" + str(msg["id"]))
                if msg.get("content_hash"):
                    keys.add("hash:" + str(msg["content_hash"]))
        return keys

    def _archive_older_arrivals(self, records: List[Dict[str, Any]]) -> int:
        """Archive arrivals older than the boundary, skipping any already archived.

        Without the skip every reconnect that carried older records would write
        the same ones into a new archive file.
        """
        seen = self._archived_keys()
        fresh = []
        for msg in records:
            keys = {k for k in ("id:" + str(msg.get("id") or ""),
                                "hash:" + str(msg.get("content_hash") or ""))
                    if not k.endswith(":")}
            if keys & seen:
                continue
            seen |= keys
            fresh.append(msg)
        if not fresh:
            return 0
        try:
            self._archive_messages(fresh, reason="before_boundary")
        except Exception as e:  # noqa: BLE001
            logger.error(
                "Monitor %s: could not archive %d record(s) older than the boundary: %s",
                self.conversation_id, len(fresh), e,
            )
            return 0
        return len(fresh)

    def _archive_messages(self, messages: List[Dict[str, Any]], reason: str) -> Optional[Path]:
        """Write exactly these messages to archive/ as one session file.

        Unlike `_archive_current_session` this raises instead of logging, so a
        caller about to delete can refuse to, and it archives the span it is
        given rather than the whole file. Returns None when this conversation
        does not persist history — there is nothing on disk to protect.
        """
        if not self.persist_history:
            return None

        import os
        import tempfile

        path = self._get_history_path()
        now = datetime.now(timezone.utc)
        archive_dir = path.parent / "archive" / now.strftime("%Y") / now.strftime("%m")
        archive_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{now.strftime('%Y-%m-%dT%H-%M-%S')}_{reason}"
        archive_path = archive_dir / f"{stem}_session.json"
        n = 1
        while archive_path.exists():
            archive_path = archive_dir / f"{stem}-{n}_session.json"
            n += 1

        data = {
            "conversation_id": self.conversation_id,
            "version": 1,
            "archived_at": now.isoformat(),
            "session_reason": reason,
            "message_count": len(messages),
            "messages": messages,
        }
        fd, tmp = tempfile.mkstemp(dir=archive_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp, archive_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

        self._generate_session_digest(data, archive_path)
        return archive_path

    def window_content_hashes(self, messages: List[Any]) -> List[str]:
        """The `content_hash` of every message an extraction read.

        This replaces an anchor of `(msg_index, chain_hash)`, which could not
        work between nodes and quietly refused every remote vote: `chain_hash`
        covers `role`, and `role` is a rendering — each node calls its own
        messages "user" and everyone else's "peer" — so three honest copies of
        the same five messages produced three different chains. `content_hash`
        is the signing preimage's own value (ADR-036 §4.1) and is identical on
        every node holding the message.

        A set rather than a position, and the difference is not cosmetic. A
        single hash of the last message proves "I have that message"; it does
        not prove the voter has the text the knowledge was drawn from. Somebody
        missing a message in the middle of the window would pass and vote on an
        extraction from a conversation they never saw. Naming the whole window
        asks the question that matters.

        Order is kept and duplicates dropped, so the value reads the way the
        extraction did. Messages with no `content_hash` — written before
        signing existed — are left out rather than faked: they cannot be
        proven, and claiming them would refuse honest voters forever. So are
        records no voter can come to hold: this node's own notes about a peer's
        file (never exported) and, in a group, records by authors off the
        roster (withheld by every receiver).
        """
        local_node = self._local_node_id()
        noted_here = getattr(self, "_local_file_notes", ())
        roster = self._window_roster(local_node)
        by_id = {}
        unprovable = local_notes = off_roster = 0
        for stored in self.message_history:
            content_hash = stored.get("content_hash")
            if not content_hash:
                continue
            if stored.get("id") in noted_here or is_local_file_note(stored, local_node):
                local_notes += 1
                continue
            author = stored.get("sender_node_id")
            if roster is not None and author and author not in roster:
                off_roster += 1
                continue
            if not self._hash_matches_record(stored):
                unprovable += 1
                continue
            by_id[stored.get("id")] = content_hash
        if unprovable:
            logger.info(
                "Window: left out %d record(s) whose stored hash does not recompute "
                "(conversation %s)", unprovable, self.conversation_id,
            )
        if local_notes or off_roster:
            logger.info(
                "Window: left out %d local file note(s) and %d record(s) by authors off "
                "the roster, which no voter can hold (conversation %s)",
                local_notes, off_roster, self.conversation_id,
            )

        seen = set()
        window = []
        for message in messages or []:
            message_id = getattr(message, "message_id", None) or (
                message.get("id") if isinstance(message, dict) else None
            )
            content_hash = by_id.get(message_id)
            if content_hash and content_hash not in seen:
                seen.add(content_hash)
                window.append(content_hash)
        return window

    def _window_roster(self, local_node: Optional[str]) -> Optional[set]:
        """The group's members as this monitor holds them, or None outside a
        group: only a group receiver withholds by roster."""
        if not str(self.conversation_id).startswith("group-"):
            return None
        members = {p.get("node_id") for p in (self.participants or ()) if p.get("node_id")}
        if not members:
            return None
        if local_node:
            members.add(local_node)
        return members

    def _hash_matches_record(self, stored: Dict[str, Any]) -> bool:
        """Can a peer verify this record from the record itself?

        A record signed before its `tool_calls` were stored carries a hash taken
        without them, so every receiver recomputes a different value and refuses
        it. Naming such a record in a window asks voters for something no honest
        node can hold.
        """
        content_hash = stored.get("content_hash")
        if not content_hash:
            return False
        return any(
            content_hash == self._recompute_hash(stored, room)
            for room in self._room_candidates()
        )

    def _recompute_hash(self, record: Dict[str, Any], room: str) -> str:
        """The record's own hash, under the preimage version it declares.

        A v1 record is covered over its tool calls and a v2 record over their
        digest, so the version has to be read from the record rather than
        assumed — a verifier that assumes the current one rejects every record
        written before it.
        """
        version = record.get("preimage_version") or LEGACY_PREIMAGE_VERSIONS[0]
        return message_content_hash(
            conversation_id=room,
            message_id=record.get("id"),
            sender_node_id=record.get("sender_node_id"),
            sender_name=record.get("sender_name"),
            sender_type=record.get("sender_type"),
            agent_owner=record.get("agent_owner"),
            timestamp=record.get("timestamp"),
            content=record.get("content") or "",
            tool_calls=record.get("tool_calls"),
            tool_calls_digest=record.get("tool_calls_digest"),
            mention_depth=record.get("mention_depth"),
            version=version,
        )

    def get_last_msg_index(self) -> int:
        if self.message_history:
            return self.message_history[-1].get("msg_index", 0)
        return 0

    def update_peer_context_hash(self, node_id: str, context_hash: str):
        """Update the stored hash for a peer's context

        Args:
            node_id: Peer node identifier
            context_hash: SHA256 hash of peer's context
        """
        self.peer_context_hashes[node_id] = context_hash

    def has_peer_context_changed(self, node_id: str, new_hash: str) -> bool:
        """Check if a peer's context has changed

        Args:
            node_id: Peer node identifier
            new_hash: Current hash of peer's context

        Returns:
            True if peer context has changed or is new
        """
        old_hash = self.peer_context_hashes.get(node_id, "")
        return new_hash != old_hash

    def _archive_current_session(self, reason: str = "reset", max_sessions: int = 0) -> int:
        """Archive the current history.json to archive/ before clearing.

        Writes to ~/.dpc/conversations/{conversation_id}/archive/{timestamp}_{reason}_session.json
        Keeps all archives by default; when max_sessions > 0, prunes oldest
        beyond that cap.

        Args:
            reason: Label for why the session was archived (e.g. "reset", "new_session")
            max_sessions: Maximum archives to retain. 0 (default) = unlimited.

        Returns:
            Number of archives in the folder after archiving (0 if skipped or error).
        """
        if not self.message_history:
            return 0

        path = self._get_history_path()
        if not path.exists():
            return 0

        try:
            now = datetime.now(timezone.utc)
            ts = now.strftime("%Y-%m-%dT%H-%M-%S")
            # ADR-008: YYYY/MM subdirectory layout for scalable archive storage
            archive_base = path.parent / "archive"
            archive_dir = archive_base / now.strftime("%Y") / now.strftime("%m")
            archive_dir.mkdir(parents=True, exist_ok=True)

            archive_path = archive_dir / f"{ts}_{reason}_session.json"

            # Read current file content, redact secrets on the archived copy,
            # and inject archive metadata (live history.json stays untouched).
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            _redact_archived_session_data(data)
            data["archived_at"] = datetime.now(timezone.utc).isoformat()
            data["session_reason"] = reason
            group = self._group_at_archive(path.parent)
            if group is not None:
                data["group"] = group

            with open(archive_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)

            logger.info(f"Archived session to {archive_path}")

            # Generate incremental session digest (derived data — can be rebuilt from archives)
            self._generate_session_digest(data, archive_path)

            self._prune_archives(archive_base, max_sessions)

            return len(list(archive_base.rglob("*_session.json")))

        except Exception as e:
            logger.warning(f"Failed to archive session for {self.conversation_id}: {e}")
            return 0

    @staticmethod
    def _prune_archives(archive_base: Path, max_sessions: int) -> None:
        """Prune oldest archives beyond max_sessions (rglob for YYYY/MM layout).

        ARCH-19: max_sessions == 0 means unlimited retention — skip prune."""
        archives = sorted(archive_base.rglob("*_session.json"))
        if max_sessions > 0 and len(archives) > max_sessions:
            for old in archives[: len(archives) - max_sessions]:
                old.unlink()
                logger.debug(f"Pruned old archive: {old.name}")
                # Clean up empty YYYY/MM dirs after pruning
                try:
                    old.parent.rmdir()  # only removes if empty
                except OSError:
                    pass

    def _group_at_archive(self, conversation_dir: Path) -> Optional[Dict[str, Any]]:
        """`group_id`, `members` and `version` of this group as its metadata says now.

        Written into the session archive under `group`, so a later reader knows who
        witnessed the session (ARCHIVE-GROUP-ACCESS; Mike's call, 2026-11-09, review by
        Johnny and Zcode). None for a conversation that is not a group, and None with
        one log line when the group's metadata cannot be read.
        """
        if not str(self.conversation_id).startswith("group-"):
            return None
        try:
            with open(conversation_dir / "metadata.json", encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError) as e:
            logger.warning("Archive of %s records no group: its metadata.json could not be read (%s)",
                           self.conversation_id, e)
            return None
        members = meta.get("members") if isinstance(meta, dict) else None
        if (not isinstance(meta, dict) or meta.get("group_id") != self.conversation_id
                or not isinstance(members, list)):
            logger.warning("Archive of %s records no group: its metadata.json does not describe "
                           "this group with a member list", self.conversation_id)
            return None
        return {"group_id": meta["group_id"], "members": list(members),
                "version": meta.get("version", 1)}

    def _generate_session_digest(self, session_data: Dict[str, Any], archive_path: Path) -> None:
        """Generate an incremental session digest and append to digest.jsonl.

        Extracts structured metadata from the archived session via parsing (no LLM).
        The digest is derived data — if lost, it can be rebuilt from session archives.

        Args:
            session_data: The archived session JSON data.
            archive_path: Path to the archive file (for logging).
        """
        try:
            messages = session_data.get("messages", [])
            if not messages:
                return

            # Parse timestamps for duration
            timestamps = [m.get("timestamp", "") for m in messages if m.get("timestamp")]
            duration_mins = 0.0
            if len(timestamps) >= 2:
                try:
                    first = datetime.fromisoformat(timestamps[0].replace("Z", "+00:00"))
                    last = datetime.fromisoformat(timestamps[-1].replace("Z", "+00:00"))
                    duration_mins = round((last - first).total_seconds() / 60, 1)
                except (ValueError, TypeError):
                    pass

            # Count tool calls from tools.jsonl (agent log) by timestamp range
            tool_stats: Dict[str, int] = {}
            tool_durations: Dict[str, list] = {}
            if timestamps and self.conversation_id.startswith("agent_"):
                try:
                    from dpc_protocol.paths import dpc_home
                    tools_path = (
                        dpc_home() / "agents"
                        / self.conversation_id / "logs" / "tools.jsonl"
                    )
                    if tools_path.exists():
                        from .dpc_agent.tool_ledger import is_outcome
                        first_ts = timestamps[0]
                        last_ts = timestamps[-1]
                        with open(tools_path, encoding="utf-8") as tf:
                            for line in tf:
                                try:
                                    entry = json.loads(line.strip())
                                    if not is_outcome(entry):
                                        continue
                                    ts = entry.get("ts", "")
                                    if first_ts <= ts <= last_ts or entry.get("session_id") == self.conversation_id:
                                        name = entry.get("tool", "unknown")
                                        tool_stats[name] = tool_stats.get(name, 0) + 1
                                        dur = entry.get("duration_ms")
                                        if dur is not None:
                                            tool_durations.setdefault(name, []).append(dur)
                                except (json.JSONDecodeError, TypeError):
                                    continue
                except Exception as e:
                    logger.debug(f"Could not read tools.jsonl for digest: {e}")

            # Extract basic topics from user messages (first 5 user messages as topic hints)
            user_messages = [m.get("content", "")[:100] for m in messages
                            if m.get("role") == "user" and m.get("content")]

            # Compute avg duration per tool
            tool_avg_duration: Dict[str, int] = {}
            for name, durations in tool_durations.items():
                if durations:
                    tool_avg_duration[name] = round(sum(durations) / len(durations))

            digest_entry = {
                "date": session_data.get("archived_at", datetime.now(timezone.utc).isoformat()),
                "session_id": self.conversation_id,
                "message_count": len(messages),
                "duration_mins": duration_mins,
                "tool_stats": tool_stats,
                "tool_avg_duration_ms": tool_avg_duration,
                "user_message_previews": user_messages[:5],
                "archive_file": archive_path.name,
            }

            # Write to digest.jsonl in the conversation directory (next to archive/)
            # Use explicit conversation dir instead of parent chain (ADR-008: archive_path
            # is now inside YYYY/MM subdirs, so parent.parent would be wrong)
            conversation_dir = self._get_history_path().parent
            digest_path = conversation_dir / "digest.jsonl"
            with open(digest_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(digest_entry, ensure_ascii=False) + "\n")

            logger.info(f"Session digest appended to {digest_path}")

        except Exception as e:
            # Digest failure must not block archival
            logger.warning(f"Failed to generate session digest: {e}")

    def reset_conversation(self, preserve: bool = True, max_sessions: int = 0,
                           boundary: Optional[str] = None) -> int:
        """Reset conversation history and context tracking (for "New Chat" button).

        Args:
            preserve: If True, archive the current session before clearing.
            max_sessions: Max archives to keep. 0 (default) = unlimited.
            boundary: When the new session began; now, when None. An earlier moment lets
                in what others already wrote in it and this node has not received.

        Returns:
            Archive count after reset (0 if preserve=False or nothing was archived).
        """
        # Archive before wiping
        archive_count = self._archive_current_session(reason="reset", max_sessions=max_sessions) if preserve else 0
        # Without it the next reconnect merges the dropped records straight back.
        self._advance_live_history_boundary(boundary or datetime.now(timezone.utc).isoformat())

        self.message_history = []
        self.message_ids = set()
        self._history_dirty = False
        self.peer_context_hashes = {}
        self.current_token_count = 0
        # Reset both so token counter shows 0 on fresh session
        self._tokens_after_last_response = 0
        self._tokens_after_last_response_at = None
        self.message_buffer = []
        self.full_conversation = []
        self.knowledge_score = 0.0
        # Clear peer context caches
        self.peer_context_cache = {}
        self.peer_device_context_cache = {}

        # Delete persisted history file (v0.20.0)
        path = self._get_history_path()
        if path.exists():
            try:
                path.unlink()
                logger.info(f"Deleted history file on reset: {path}")
            except Exception as e:
                logger.error(f"Failed to delete history file {path}: {e}")

        self._archive_rejected_rows("reset")
        if self.conversation_id.startswith("dpc-node-"):
            # The peer drops its records too, so nothing can ask for these files again.
            # A group keeps its notes: a member may still hold the records.
            from . import sent_files
            forget = functools.partial(
                sent_files.forget_sent_files_of, self.conversation_id, sent_files.default_path(),
                until=datetime.now(timezone.utc))
            try:
                # The list's lock may be held by a worker that stats every file on it
                asyncio.get_running_loop().run_in_executor(None, forget)
            except RuntimeError:  # no loop here
                forget()
        return archive_count

    def _remap_attachment_paths(self, attachments: List[Dict[str, Any]],
                                record: Optional[Dict[str, Any]] = None,
                                descriptions: bool = True) -> List[Dict[str, Any]]:
        """Remap file paths in attachments from peer's filesystem to local filesystem.

        Also, for an attachment that arrives with a record (`record`), what
        ADR-047 phase 1 keeps local: `file_verdict` is the sender's verdict, so
        it is dropped and computed again on use; a `file_description` is kept
        only when it is the record's (`description_fits_record`, the author
        alone in a one-to-one chat) and its signature does not fail here.
        `descriptions=False` leaves both to the caller.

        When importing chat history, voice/file attachments may have file_path
        that points to the peer's filesystem (e.g., C:\\Users\\...\\file.webm on Windows).
        A path is kept only when it is a file inside this conversation's own
        `files` folder; any other is looked up there by name.

        Args:
            attachments: List of attachment dicts (may contain file_path)

        Returns:
            List of attachment dicts with remapped file_path (if file exists locally)
        """
        import os

        # The folder in use, not a folder named after the id: a group store is
        # `{id}-{slug}` when it has a name, and images land one level deeper.
        # Resolved from the bare id, this looked in a folder that did not exist
        # and left every synced screenshot pointing at the sender's disk.
        conv_dir = self._get_conversation_dir()
        files_dirs = [conv_dir / "files"]
        for extra in conversation_paths.store_files_dirs(conv_dir.parent, self.conversation_id):
            if extra not in files_dirs:
                files_dirs.append(extra)
        subdirs = [d for fd in files_dirs for d in (fd / "screenshots", fd)]

        remapped = []
        for attachment in attachments:
            if not isinstance(attachment, dict):
                remapped.append(attachment)
                continue
            # What became of a sent file is the word of the node that sent it.
            att = dict(without_sent_status(attachment))
            if isinstance(record, dict):
                from .managers.file_transfer_manager import sanitize_peer_vl_error

                local_nid = self._local_node_id()
                rec_sender = record.get("sender_node_id")
                is_foreign = (
                    (bool(rec_sender) and rec_sender != "user" and rec_sender != local_nid)
                    or record.get("role") != "user"
                )
                # `vision_verified` is this node's own finding when it received the
                # file; a copy that came in a merge, whoever's id the record claims,
                # proves nothing, and neither does the signed text it covered.
                att.pop("vision_verified", None)
                att.pop("vision_signed", None)
                if is_foreign:
                    att.pop("vision_result", None)
                    att.pop("vision_analyzed", None)
                    att.pop("vision_error_code", None)
                    ve_code = sanitize_peer_vl_error(att.get("vision_error"))
                    if ve_code:
                        att["vision_error"] = ve_code
                    else:
                        att.pop("vision_error", None)
                else:
                    ve = att.get("vision_error")
                    if isinstance(ve, str) and ve.strip():
                        att["vision_error"] = ve.strip()[:300]
                    else:
                        att.pop("vision_error", None)
            if descriptions:
                att.pop("file_verdict", None)
                if "file_description" in att and not self._keeps_file_description(
                        att["file_description"], record):
                    logger.warning("Dropped a file description that is not record %s's",
                                   (record or {}).get("id"))
                    att.pop("file_description", None)
            peer_path = att.get("file_path") or ""
            # Ours only inside this conversation's own `files` folder, symlinks
            # followed (card A-SYNCED-ATTACHMENT-PATH-CAN-MAKE-THIS-NODE-SERVE-
            # ANY-FILE-ON-ITS-DISK). Existing was the test, so a member's record
            # naming `~/.dpc/node.key` was kept as this node's file, offered to
            # whoever asked (FILE_REQUEST) and opened by the UI. A file this
            # node wrote outside the store (a one-to-one file sent from where it
            # lay) is found below in the files this node sent (`sent_files`,
            # option B of the card), never by the path the record carries.
            if peer_path and conversation_paths.is_file_inside(peer_path, files_dirs):
                remapped.append(att)  # already ours
                continue
            names = []
            if peer_path:
                names.append(os.path.basename(str(peer_path).replace("\\", "/")))
            if att.get("filename") and att["filename"] not in names:
                names.append(att["filename"])
            # Held to the same folders: a `filename` of `../../node.key`, or an
            # absolute one that discards the folder it is joined to, finds
            # nothing.
            local = next(
                (d / n for n in names for d in subdirs
                 if n and conversation_paths.is_file_inside(d / n, files_dirs)),
                None,
            )
            sent = self._sent_file_path(att, record) if local is None else None
            if local is not None:
                att["file_path"] = str(local)
                logger.debug(f"Remapped attachment path: {peer_path or '<none>'} -> {local}")
            elif sent is not None:
                # This node's own record of a file it sent from outside the
                # chat's folder: the path this node noted when it sent the file
                # in this chat, while the file is there with its size. The
                # record's own path is not used, whatever it names.
                att["file_path"] = str(sent)
                logger.info("Attachment %s of this node's record %s is the file it sent from %s",
                            names[0] if names else "?", (record or {}).get("id"), sent)
            elif peer_path and _names_a_file_here(peer_path):
                # A file on this disk outside the conversation's files: never
                # this record's. It is pointed at where the file would land
                # here, so the record still reads "not on this node" and can be
                # asked for (FILE_REQUEST). A name that cannot be one, or one
                # whose place holds something the check above refused (a link
                # out of the folder), drops the path.
                name = next((n for n in names if _plain_file_name(n)), "")
                landing = conv_dir / "files" / name if name else None
                if landing is not None and not _names_a_file_here(landing):
                    att["file_path"] = str(landing)
                else:
                    att.pop("file_path", None)
                logger.warning(
                    "Attachment %s of record %s named a file on this disk outside %s; "
                    "the path is not kept",
                    name or "?", (record or {}).get("id"), conv_dir,
                )
            elif peer_path:
                # Kept as it came: the UI falls back to the thumbnail, and the
                # transfer that brings the file may still be on its way. Being
                # no file here, it is neither served nor opened.
                logger.warning(
                    "Attachment %s not found locally under %s; keeping the sender's path",
                    names[0] if names else "?", conv_dir,
                )
            remapped.append(att)

        return remapped

    def _sent_file_path(self, attachment: Dict[str, Any],
                        record: Optional[Dict[str, Any]]) -> Optional[Path]:
        """Where this node's own file lies, when `record` is this node's and it sent the file here.

        Asked only for a record whose author is this node (`_local_node_id`),
        and answered from `sent_files` for this conversation alone: a record by
        anyone else, or naming a file sent in another chat, finds nothing.
        """
        from . import sent_files

        me = self._local_node_id()
        if not me or not isinstance(record, dict) or record.get("sender_node_id") != me:
            return None
        return sent_files.sent_file_path(self.conversation_id, attachment)

    def export_history(
        self,
        authors: Optional[List[str]] = None,
        content_hashes: Optional[List[str]] = None,
        since: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Export conversation history for syncing with peer

        Returns history in serializable format with timestamps added.

        Args:
            authors: node ids to restrict the export to. `None` means the whole
                history, which is what a peer predating the field asks for. An
                empty list means "nothing differs" and exports nothing — it is
                explicitly not the same as `None`, and reading it as falsy would
                turn the cheapest request into the most expensive one.

                β already names the authors it needs (`group_handler.py`), but
                the answering side used to ignore them and send everything, so
                the property "sync asks only for what is missing" held in the
                request and never in the transfer.
            content_hashes: exact records wanted, by `content_hash`. A voter
                whose history lacks messages of a proposal's extraction window
                asks for those and nothing else. Takes precedence over
                `authors`; an empty list exports nothing, as above.
            since: the pair's window. Records dated before it are not
                exported: the asker would only archive them. `None` exports
                every date, which is what a peer predating the field gets.

        Returns:
            List of message dicts with 'role', 'content', 'timestamp', 'attachments'
        """
        wanted = set(authors) if authors is not None else None
        wanted_hashes = set(content_hashes) if content_hashes is not None else None
        exported = []
        skipped_local_notes = 0
        for msg in self.message_history:
            if wanted_hashes is not None:
                if (msg.get("content_hash") or "") not in wanted_hashes:
                    continue
            elif wanted is not None and (msg.get("sender_node_id") or "") not in wanted:
                continue
            if since and is_before_boundary(msg, since):
                continue
            # A note this node wrote about a peer's file is attributed to that
            # peer and signed by us, so every other node refuses it on arrival —
            # see _is_local_file_note. Sending it can only produce a rejection,
            # and it produced one on every sync of one group for five days.
            # Tested by shape rather than by the remembered ids: that set lives
            # in memory and is empty after a restart.
            if self._is_local_file_note(msg):
                skipped_local_notes += 1
                continue
            exported_msg = {
                "id": msg.get("id"),  # Preserve ID so merge_history can deduplicate
                "role": msg["role"],
                "content": msg["content"],
            }
            # Absent stays absent. Substituting "now" here invented a value for
            # a field the signature covers, so the receiver recomputed a
            # different hash and rejected an untouched message as tampered.
            if msg.get("timestamp"):
                exported_msg["timestamp"] = msg["timestamp"]
            if "attachments" in msg:
                exported_msg["attachments"] = self._exported_attachments(msg["attachments"])
            # msg_index and chain_hash are the integrity pair. Dropping them
            # did more than hide the numbering: the receiver's loader mints a
            # hash for any message that arrives without one and then reports
            # "chain integrity verified", so a chain built to detect tampering
            # in transit was re-blessing whatever came off the wire. The index
            # travels with it because the hash is computed over it — recomputed
            # against a positional backfill, it would never match.
            # content_hash/signature/signer_node_id are here because without
            # them merge_history's verification branch was unreachable: the
            # export stripped exactly the fields the check reads, so no message
            # arriving this way was ever verified.
            # msg_index and chain_hash are deliberately absent: both describe
            # this node's copy, not the message, and the receiver recomputes
            # them for its own. Sending them made the receiver's chain break on
            # every load, and they never verified anything on the far side
            # because the hash covers `role`, which differs by reader.
            # tool_calls does not travel: what v2 signs is their digest, and
            # the calls are the owner's (ADR-042). A v1 record's hash does cover
            # them, so a v1 record that has any is unverifiable on the far side
            # either way — the eleven this pair already carries.
            for field in ("sender_node_id", "sender_name", "sender_type", "agent_owner",
                          "isAgent", "mention_depth", "reply_to_message_id"):
                if field in msg:
                    exported_msg[field] = msg[field]
            # Signature fields travel only when they were made over the current
            # preimage. A record predating it carries a hash of a different
            # shape, and shipping it would have the receiver recompute, find a
            # mismatch, and reject a legitimate message as tampered.
            if msg.get("preimage_version") in (PREIMAGE_VERSION, *LEGACY_PREIMAGE_VERSIONS):
                for field in ("content_hash", "signature", "signer_node_id",
                              "preimage_version", "tool_calls_digest"):
                    if field in msg:
                        exported_msg[field] = msg[field]
            exported.append(exported_msg)

        if wanted_hashes is not None:
            logger.info(
                "Exported %d of %d messages, limited to %d content hash(es)",
                len(exported), len(self.message_history), len(wanted_hashes),
            )
        elif wanted is None:
            logger.info(f"Exported {len(exported)} messages from conversation history")
        else:
            logger.info(
                "Exported %d of %d messages, limited to %d author(s)",
                len(exported), len(self.message_history), len(wanted),
            )
        if skipped_local_notes:
            logger.info(
                "Held back %d local file note(s) the peer would refuse", skipped_local_notes
            )
        return exported

    def _file_description_verdict(self, description: Any) -> str:
        """This node's verdict, now, on a file description held in this conversation."""
        from .signing import file_conversation_id, file_description_verdict

        group_id = self.conversation_id if str(self.conversation_id).startswith("group-") else None
        author = description.get("sender_node_id") if isinstance(description, dict) else None
        conversation = file_conversation_id(
            group_id=group_id, my_node_id=self._local_node_id(),
            peer_node_id=None if group_id else self.conversation_id, author=author)
        return file_description_verdict(description, conversation)

    def _exported_attachments(self, attachments: Any) -> Any:
        """The attachments as they travel: a `file_description` only when it verifies here,
        never a take's `music` block, and nothing local to this node: what became of
        a file it sent (`sent_file_status`) and where the file lies on its disk.

        One kept `unverified` (it came before its author's certificate, or with
        a synced record) may be junk under the author's name; exported, it
        would spread to every member that syncs from this one (found in review
        by a fresh subagent, 2026-11-20). A stored `verified` stands: a node id
        is its key's hash. One found verified here is marked so on the record
        (a local field, unsaved until the next save), so the next export does
        not check it again; nothing else on the record changes.
        """
        from .managers.file_transfer_manager import sanitize_peer_vl_error
        from .signing import FILE_VERIFIED

        if not isinstance(attachments, list):
            return attachments
        out = []
        for att in attachments:
            verdict_target = att  # the record's own attachment: a verdict found below is kept on it
            att = without_local_path(without_sent_status(att))
            if (isinstance(att, dict) and "file_description" in att
                    and att.get("file_verdict") != FILE_VERIFIED):
                if self._file_description_verdict(att["file_description"]) == FILE_VERIFIED:
                    verdict_target["file_verdict"] = FILE_VERIFIED
                    att = dict(att, file_verdict=FILE_VERIFIED)
                else:
                    att = {k: v for k, v in att.items() if k != "file_description"}
            if isinstance(att, dict) and "music" in att:
                # A take's block names this node's music library entry (ADR-051 D50 G); a
                # peer has no such entry, so its copy plays as a plain audio file.
                att = {k: v for k, v in att.items() if k != "music"}
            if isinstance(att, dict) and ("vision_error" in att or "vision_error_code" in att):
                exported_code = (
                    sanitize_peer_vl_error(att.get("vision_error_code"))
                    or sanitize_peer_vl_error(att.get("vision_error"))
                    or "failed"
                )
                att = {k: v for k, v in att.items() if k != "vision_error_code"}
                att["vision_error"] = exported_code
            out.append(att)
        return out

    def _keeps_file_description(self, description: Any, record: Optional[Dict[str, Any]]) -> bool:
        """Whether an arriving record's attachment may keep this `file_description`.

        Kept when it is the record's and does not fail here, `unverified`
        included: it binds nothing until it verifies (`FileRequests.offer_mismatch`),
        it is not re-served or exported until then, and once the author's
        certificate is here `reverify_file_descriptions` marks it or drops it.
        """
        from .signing import FILE_REJECTED

        if record is None or not isinstance(description, dict):
            return False
        group_id = self.conversation_id if str(self.conversation_id).startswith("group-") else None
        if group_id:
            if not description_fits_record(description, record):
                return False
        elif description.get("sender_node_id") != record.get("sender_node_id"):
            return False
        return self._file_description_verdict(description) != FILE_REJECTED

    def import_history(self, messages: List[Dict[str, Any]],
                       *, transport_node_id: Optional[str] = None):
        """Import conversation history received from peer

        Replaces current history with received messages.
        Used when reconnecting to restore lost history.

        Args:
            messages: List of message dicts from export_history()
            transport_node_id: The node that handed the batch over, named by
                the refused records this import keeps (the sender of the
                answer, as the merge route names it)

        Each record the checks refuse is also kept in the rejected-records
        store (arrived `sync`) in ONE write, and the rows are left in
        `last_import_recorded` for the caller to tell the UI. A wholly refused
        import leaves its rows too. There is no «not news twice» on this route
        (a merge makes no row for a refused copy of a record this node holds):
        an import REPLACES the history, so that copy is about to leave it with
        the rest, and the row is the only trace it was here and was refused.
        """
        self.last_import_recorded: List[Dict[str, Any]] = []
        if not messages:
            logger.info("No messages to import")
            return

        # This path replaces the whole local history, so every record is
        # checked before anything is thrown away. It had no check at all: the
        # request registry above proves we asked the question, never that the
        # answer is honest. An import that survives nothing is refused, so a
        # peer cannot empty a conversation by answering with records that fail.
        accepted = []
        refused = 0
        refused_rows: List[Dict[str, Any]] = []
        for msg in messages:
            refusal: Dict[str, Any] = {}
            checked, verdict = self._verify_incoming(msg, refusal)
            if checked is None:
                logger.warning("Rejected imported message %s: %s", msg.get("id", "?"), verdict)
                refused += 1
                # No «not news twice» here: this route replaces the history,
                # so a refused copy of a record this node holds is about to
                # leave it — the row is the only trace that it was here.
                refused_rows.append(self._rejected_row(msg, refusal, transport_node_id))
                continue
            accepted.append(checked)

        # Kept before the all-refused return, so an import where nothing
        # passed still leaves its rows; one record_many, so a batch of N
        # refusals costs one write of the live file.
        self.last_import_recorded = self._keep_rejected_many(refused_rows)

        if not accepted:
            logger.error(
                "Refused the whole import into %s: %d record(s) arrived, none passed",
                self.conversation_id, len(messages),
            )
            return
        if refused:
            logger.warning("Import refused %d of %d records", refused, len(messages))

        # The replacing path obeys the boundary too, or a node that reset
        # alone gets its old history back whole on the next reconnect.
        boundary = self.live_history_boundary
        if boundary:
            older = [m for m in accepted if is_before_boundary(m, boundary)]
            if older:
                accepted = [m for m in accepted if not is_before_boundary(m, boundary)]
                archived = self._archive_older_arrivals(older)
                logger.info(
                    "Import into %s: %d record(s) older than the boundary %s kept out of "
                    "the live history (%d newly archived)",
                    self.conversation_id, len(older), boundary, archived,
                )
                if not accepted:
                    return

        # Replace all three message stores (v0.14.0 fix)
        self.message_history = []
        self.message_buffer = []
        self.full_conversation = []

        import uuid

        for msg in accepted:
            # 1. Add to message_history preserving all sender metadata. The
            # role is the reader's, not the record's (outside the signature):
            # the peer's note of a file this node sent reads `assistant` there,
            # and kept as it came this node's own record was drawn as a
            # peer's (Mike #357, 2026-12-13).
            msg = dict(msg, role=self._imported_role(msg))
            imported_msg = {
                "role": msg["role"],
                "content": msg.get("content", "")
            }
            for field in ("sender_name", "sender_node_id", "sender_type", "agent_owner",
                          "timestamp", "id", "isAgent",
                          "content_hash", "signature", "signer_node_id",
                          "preimage_version", "verification", "mention_depth",
                          "reply_to_message_id"):
                if field in msg:
                    imported_msg[field] = msg[field]
            # The digest is what v2 signs, so it has to survive an import or the
            # record fails its own signature on re-export. The calls themselves
            # no longer travel at all (ADR-042); a v1 record that still carries
            # some is kept as it arrived.
            if msg.get("tool_calls"):
                imported_msg["tool_calls"] = msg["tool_calls"]
            if msg.get("tool_calls_digest"):
                imported_msg["tool_calls_digest"] = msg["tool_calls_digest"]
            # msg_index and chain_hash are this node's, not the sender's.
            imported_msg = self._chain_locally(imported_msg)
            if "attachments" in msg:
                imported_msg["attachments"] = self._remap_attachment_paths(msg["attachments"], msg)
            self.message_history.append(imported_msg)

            # 2. Also create Message objects for extraction buffers
            sender_node_id = msg.get("sender_node_id") or (
                self.participants[0]["node_id"] if self.participants else "local"
            ) if msg.get("role") == "user" else msg.get("sender_node_id") or (
                self.participants[1]["node_id"] if len(self.participants) > 1 else "peer"
            )
            sender_name = msg.get("sender_name") or (
                self.participants[0]["name"] if self.participants else "You"
            ) if msg.get("role") == "user" else msg.get("sender_name") or (
                self.participants[1]["name"] if len(self.participants) > 1 else "Peer"
            )

            sender_name = self._buffer_sender_name(sender_name, sender_node_id)

            # Create Message object (same as add_message() does)
            message_obj = Message(
                message_id=str(uuid.uuid4()),
                conversation_id=self.conversation_id,
                sender_node_id=sender_node_id,
                sender_name=sender_name,
                text=msg.get("content", ""),
                timestamp=msg.get("timestamp", datetime.now(timezone.utc).isoformat())
            )

            # Add to both extraction buffers
            self.message_buffer.append(message_obj)
            self.full_conversation.append(message_obj)

        logger.info(f"Imported {len(accepted)} messages into all conversation buffers")

        # The dedup set is a derivative of the history, not a parallel store:
        # this path replaces the history wholesale, so without the rebuild the
        # set keeps the ids of the history it replaced — the next merge_history
        # then stores every imported record a second time, or refuses a
        # legitimate one the set still remembers (backlog: AN-IMPORTED-
        # HISTORY-IS-MISSING-FROM-THE-DEDUP-SET-SO-THE-NEXT-MERGE-STORES-IT-TWICE).
        self.rebuild_message_ids()

        # Written now, as merge_history does, not at the next add_message: a
        # restart in between lost every restored record (41, 2026-09-06).
        self._history_dirty = True
        self.save_history()

    def _imported_role(self, msg: Dict[str, Any]) -> str:
        """The role an imported one-to-one record takes on this node.

        A record whose author is this node's person is `user` here, whatever
        role the exporting node gave it: there it was a peer's message, and a
        received file's note is written `assistant` (`_finalize_download`).
        Everything else keeps its role, an agent's post among it, and so does
        every record of a group, whose roles are derived per reader elsewhere.
        """
        role = msg.get("role", "user")
        if str(self.conversation_id).startswith("group-"):
            return role
        if msg.get("sender_type") == "agent" or msg.get("agent_owner") or msg.get("isAgent"):
            return role
        me = self._local_node_id()
        if me and msg.get("sender_node_id") == me:
            return "user"
        return role

    # Phase 7: Peer context cache management methods
    def cache_peer_context(self, node_id: str, context: Any, device_context: dict = None):
        """Cache peer's personal context and device context locally

        Args:
            node_id: Peer's node ID
            context: PersonalContext object
            device_context: Device context dict (optional)
        """
        self.peer_context_cache[node_id] = context
        if device_context:
            self.peer_device_context_cache[node_id] = device_context

    def get_cached_peer_context(self, node_id: str) -> Optional[Any]:
        """Get cached peer context if available

        Args:
            node_id: Peer's node ID

        Returns:
            PersonalContext object or None if not cached
        """
        return self.peer_context_cache.get(node_id)

    def get_cached_peer_device_context(self, node_id: str) -> Optional[dict]:
        """Get cached peer device context if available

        Args:
            node_id: Peer's node ID

        Returns:
            Device context dict or None if not cached
        """
        return self.peer_device_context_cache.get(node_id)

    def invalidate_peer_context_cache(self, node_id: str):
        """Invalidate cached peer context (when peer notifies of change)

        Args:
            node_id: Peer's node ID
        """
        if node_id in self.peer_context_cache:
            del self.peer_context_cache[node_id]
        if node_id in self.peer_device_context_cache:
            del self.peer_device_context_cache[node_id]
        # Also clear the hash so context will be re-included on next query
        if node_id in self.peer_context_hashes:
            del self.peer_context_hashes[node_id]

    # --- Conversation History Persistence (v0.21.0: Unified storage) ---

    @staticmethod
    def _slugify(name: str) -> str:
        """Convert a display name to a filesystem-safe slug.

        Delegates to `conversation_paths`, the single definition.
        """
        return conversation_paths.slugify(name)

    def _get_folder_name(self) -> str:
        """The folder name a *new* store for this conversation would be given.

        Not the folder in use: that is `_get_conversation_dir`, which prefers
        whatever already exists.
        """
        return conversation_paths.preferred_folder_name(
            self.conversation_id, self.display_name
        )

    def _get_conversation_dir(self) -> Path:
        """Get the conversation folder path.

        An existing store wins over the preferred name, so a display name that
        arrives late — or changes — never moves a live conversation. The
        migration this used to perform (rename the bare folder once a name
        appeared) was gated on the target not existing, and `GroupManager`
        creates that target when it saves `metadata.json`; whichever ran first
        decided where the history went. Now neither can move it.

        Returns:
            Path to ~/.dpc/conversations/{conversation_id}-{slug}/ or
            ~/.dpc/conversations/{conversation_id}/ — created by the caller.
        """
        from dpc_protocol.paths import dpc_home
        base = dpc_home() / "conversations"
        chosen = conversation_paths.resolve_store_dir(
            base, self.conversation_id, self.display_name
        )
        # Adopting the on-disk name keeps `_get_folder_name` and the store in
        # agreement for the rest of this monitor's life.
        prefix = self.conversation_id + "-"
        if not self.display_name and chosen.name.startswith(prefix):
            self.display_name = chosen.name[len(prefix):]
            logger.info(
                "Discovered existing folder for %s: %s", self.conversation_id, chosen.name
            )
        return chosen

    def consolidate_split_stores(self) -> Dict[str, Any]:
        """Fold any stray folder of this conversation into its store.

        Idempotent and cheap when there is nothing to do: one directory
        listing. Runs before every load rather than once at startup, because a
        split can also be created by a peer's node on a version that still has
        the old resolver.
        """
        from dpc_protocol.paths import dpc_home
        base = dpc_home() / "conversations"
        try:
            summary = consolidate_conversation_stores(
                base, self.conversation_id, self.display_name
            )
        except Exception as exc:
            # Never let a repair stop a conversation from loading.
            logger.error("Could not consolidate folders for %s: %s", self.conversation_id, exc)
            summary = {"merged": 0, "error": str(exc)}
        # Kept so the caller can tell peers what changed here. Without an
        # announcement a repaired node waits for the next reconnect before
        # anyone learns it stopped being half a conversation.
        self.last_consolidation = summary
        return summary

    def _get_history_path(self) -> Path:
        """Get path to history file for this conversation

        Returns:
            Path to ~/.dpc/conversations/{conversation_id}/history.json
        """
        return self._get_conversation_dir() / "history.json"

    def _get_settings_path(self) -> Path:
        """Get path to per-conversation settings file.

        Returns:
            Path to ~/.dpc/conversations/{conversation_id}/settings.json
        """
        return self._get_conversation_dir() / "settings.json"

    def _is_group_conversation(self) -> bool:
        """Check if this conversation should persist history by default.

        Returns:
            True for groups, agents, Discord per-user conversations and AI chats
        """
        return persisted_by_default(self.conversation_id)

    def _load_conversation_settings(self) -> Dict[str, Any]:
        """Load per-conversation settings from disk.

        Returns:
            Settings dict with defaults if file doesn't exist
        """
        settings_path = self._get_settings_path()
        defaults = {
            "conversation_id": self.conversation_id,
            "conversation_type": (
                "ai" if self.conversation_id.startswith("ai_")
                else "group" if self._is_group_conversation() else "p2p"
            ),
            "persist_history": self._is_group_conversation(),  # Groups persist by default, P2P don't
            "created_at": datetime.now(timezone.utc).isoformat(),
            "peer_display_name": None
        }

        if not settings_path.exists():
            return defaults

        try:
            with open(settings_path, encoding="utf-8") as f:
                data = json.load(f)
            # Merge with defaults (defaults provide missing keys)
            return {**defaults, **data}
        except Exception as e:
            logger.warning(f"Failed to load conversation settings: {e}, using defaults")
            return defaults

    def _save_conversation_settings(self, settings: Dict[str, Any]) -> bool:
        """Save per-conversation settings to disk.

        Args:
            settings: Settings dict to save

        Returns:
            True if saved successfully
        """
        settings_path = self._get_settings_path()
        try:
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
            logger.debug(f"Saved conversation settings to {settings_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to save conversation settings: {e}")
            return False

    @property
    def persist_history(self) -> bool:
        """Whether this conversation's history is saved to disk. A one-to-one chat with a peer
        never is, whatever its settings.json says (Mike's call, 2026-12-25)."""
        if self.conversation_id.startswith("dpc-node-"):
            return False
        settings = self._load_conversation_settings()
        return settings.get("persist_history", self._is_group_conversation())

    @property
    def agent_chain_unlimited(self) -> bool:
        """Whether the owner lets this node's agents wake each other here past AGENT_CHAIN_LIMIT."""
        return self._load_conversation_settings().get("agent_chain_unlimited") is True

    def set_agent_chain_unlimited(self, unlimited: bool) -> bool:
        """Save the owner's answer; False when it could not be written."""
        settings = self._load_conversation_settings()
        settings["agent_chain_unlimited"] = unlimited
        settings["last_modified"] = datetime.now(timezone.utc).isoformat()
        return self._save_conversation_settings(settings)

    def set_persist_history(self, persist: bool) -> bool:
        """Set whether history should be persisted for this conversation.

        Args:
            persist: True to persist history, False for ephemeral

        Returns:
            True if setting was saved successfully
        """
        settings = self._load_conversation_settings()
        settings["persist_history"] = persist
        settings["last_modified"] = datetime.now(timezone.utc).isoformat()
        return self._save_conversation_settings(settings)

    @staticmethod
    def history_hash_for(messages: List[Dict[str, Any]]) -> str:
        """SHA256 hash of a message list (MSG-CHAIN-aware).

        Uses the last chain_hash if present, else a sorted ID+timestamp hash.
        Single source of truth so disk peeks and loaded monitors agree.
        """
        if not messages:
            return "sha256:empty"
        last_chain = messages[-1].get("chain_hash")
        if last_chain:
            return f"sha256:{last_chain[:16]}"
        sorted_msgs = sorted(
            messages,
            key=lambda m: (m.get("timestamp", ""), m.get("id", ""))
        )
        data = "|".join(
            f"{m.get('id', '?')}:{m.get('timestamp', '?')}"
            for m in sorted_msgs
        )
        return "sha256:" + hashlib.sha256(data.encode()).hexdigest()[:16]

    def history_digest(self, since: Optional[str] = None) -> Dict[str, Any]:
        """What this node holds, in a form two nodes can compare.

        Per author, a count and a digest over the sorted `content_hash` values
        of that author's messages. Two properties matter and neither is
        incidental:

        **Order does not enter it.** The previous comparison hashed the last
        `chain_hash`, which covers `msg_index` and `prev_hash` — both functions
        of the order this node received things in.

        **Nothing per-reader enters it.** `chain_hash` also covers `role`, and
        `role` is a rendering: each node calls its own messages `user` and
        everyone else's `peer`. Measured across three nodes holding an
        identical nine messages, that alone produced three different tips. A
        digest over `content_hash` inherits the signing preimage's field set,
        which excludes `role` deliberately (ADR-031).

        Per author rather than one number for the room, so a mismatch says
        *whose* messages are missing and only those need fetching.

        Records written before `content_hash` existed fall back to their id, so
        a legacy history is compared as best it can be rather than dropped.

        Notes this node wrote about a peer's files are left out, the same ones
        `export_history` holds back — see `is_local_file_note`.
        """
        return digest_for(self.message_history, self._local_node_id(), since=since)

    def authors_that_differ(self, remote_digest: Dict[str, Any]) -> List[str]:
        """Which authors the two sides disagree about; empty means agreement."""
        return authors_that_differ_between(self.history_digest(), remote_digest)

    def compute_history_hash(self) -> str:
        """Compute SHA256 hash of current message history.

        Returns:
            Hash string like "sha256:abc123..." or "sha256:empty" if no messages
        """
        return ConversationMonitor.history_hash_for(self.message_history)

    @staticmethod
    def peek_group_history_stats(conversation_id: str) -> tuple:
        """Read (message_count, history_hash) for a group straight from disk.

        Used by the on-connect GROUP_HISTORY_STATUS exchange so a node advertises
        its real history even when the group's monitor has not been loaded into
        memory yet (chat not opened this session). Read-only: resolves the
        conversation dir without migrating or mutating state.

        This was a fourth resolver with a fourth preference — the bare folder
        first, then any prefixed one with a history in it — so while a group was
        split it advertised whichever half it happened to land on rather than
        the half the monitor was writing. It goes through `conversation_paths`
        like everything else now.
        """
        messages = ConversationMonitor.peek_group_messages(conversation_id)
        if not messages:
            return (0, "sha256:empty")
        return (len(messages), ConversationMonitor.history_hash_for(messages))

    @staticmethod
    def peek_group_messages(conversation_id: str) -> List[Dict[str, Any]]:
        """A group's stored messages, straight from disk, without a monitor."""
        from dpc_protocol.paths import dpc_home
        base = dpc_home() / "conversations"
        path = conversation_paths.resolve_store_dir(base, conversation_id) / "history.json"
        if not path.exists():
            return []
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return []
        messages = data.get("messages", []) if isinstance(data, dict) else []
        return messages if isinstance(messages, list) else []

    def save_history(self) -> bool:
        """Persist message history to disk

        Saves to ~/.dpc/conversations/{conversation_id}/history.json
        Only saves if persist_history setting is True for this conversation.

        Returns:
            True if saved successfully (or skipped due to settings), False on error
        """
        if self._history_unreadable:
            logger.error("Not saving %s over a history file that could not be read",
                         self.conversation_id)
            return False
        if self.deleted:
            logger.info("Not saving %s: the conversation was deleted while this was in flight",
                        self.conversation_id)
            return True

        # Check if history should be persisted for this conversation
        if not self.persist_history:
            logger.debug(f"Skipping history save for {self.conversation_id} (persist_history=False)")
            return True  # Not an error, just skipped

        path = self._get_history_path()
        try:
            # Ensure directory exists
            path.parent.mkdir(parents=True, exist_ok=True)

            data = {
                "conversation_id": self.conversation_id,
                "version": 1,
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "message_count": len(self.message_history),
                "history_hash": self.compute_history_hash(),
                "token_stats": {
                    "current_token_count": self.current_token_count,
                    "token_limit": self.token_limit,
                    "tokens_after_last_response": self._tokens_after_last_response,
                    "tokens_after_last_response_at": self._tokens_after_last_response_at,
                },
                "messages": self.message_history
            }

            # Replaced in one step: a crash mid-write used to leave a torn file
            # that the next load could not parse, and the save after that wrote
            # an empty history over it.
            atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))

            self._history_dirty = False
            logger.info(f"Saved {len(self.message_history)} messages to {path}")

            # Write chain anchor for deletion detection (MSG-CHAIN-2, S105)
            last_hash = self.message_history[-1].get("chain_hash", "") if self.message_history else ""
            meta_path = path.parent / ".chain_meta.json"
            try:
                atomic_write_text(meta_path, json.dumps(
                    {"msg_count": len(self.message_history), "last_chain_hash": last_hash}))
            except Exception:
                pass  # non-critical

            return True

        except Exception as e:
            logger.error(f"Failed to save history to {path}: {e}")
            return False

    def load_history(self) -> bool:
        """Load message history from disk

        Loads from ~/.dpc/conversations/{conversation_id}/history.json
        Also checks legacy path ~/.dpc/groups/{conversation_id}_history.json for migration.

        Returns:
            True if loaded successfully, False if file doesn't exist or on error
        """
        # Before reading: if this conversation was left split across two
        # folders by the old name-dependent path, fold them into one now, so
        # what is read below is the whole history rather than the half that
        # happened to be in the folder the current name points at.
        self.consolidate_split_stores()

        path = self._get_history_path()

        # Check for legacy path (migration support)
        from dpc_protocol.paths import dpc_home
        legacy_path = dpc_home() / "groups" / f"{self.conversation_id}_history.json"
        if not path.exists() and legacy_path.exists():
            logger.info(f"Migrating history from legacy path: {legacy_path}")
            try:
                # Ensure new directory exists
                path.parent.mkdir(parents=True, exist_ok=True)
                # Move file to new location
                legacy_path.rename(path)
                logger.info(f"Migrated history to {path}")
            except Exception as e:
                logger.warning(f"Failed to migrate history, reading from legacy path: {e}")
                path = legacy_path

        if not path.exists():
            logger.debug(f"No history file found at {path}")
            return False

        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
                raise ValueError("not a history document")
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
            # Unparseable is not empty. Left in place, the next save would write
            # this monitor's empty history over it; moved aside, it can still be
            # repaired by hand.
            aside = path.with_name(
                f"{path.name}.corrupt-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
            )
            try:
                path.rename(aside)
                logger.warning("Unreadable history for %s (%s) moved aside to %s; starting empty",
                               self.conversation_id, e, aside)
            except OSError as move_error:
                logger.error("Unreadable history for %s (%s) and could not move it aside: %s; "
                             "not saving over it", self.conversation_id, e, move_error)
                self._history_unreadable = True
            return False
        except OSError as e:
            logger.error(f"Failed to read history from {path}: {e}")
            return False

        try:
            messages = data.get("messages", [])

            # Backfill msg_index + verify chain_hash (MSG-CHAIN, S105)
            chain_ok = True
            minted = 0
            prev_hash = "genesis"
            for i, m in enumerate(messages):
                if "msg_index" not in m:
                    m["msg_index"] = i + 1  # 1-based backfill
                # Through the shared formula: this site used to render a stored
                # `None` as the string "None" while the add path rendered it as
                # "", so any message holding an explicit null in one of the
                # covered fields verified as broken on every load, for ever.
                expected_hash = chain_hash_for(m, prev_hash)
                stored_hash = m.get("chain_hash")
                if stored_hash and stored_hash != expected_hash:
                    logger.warning("Chain broken at message #%d (conversation %s)", m["msg_index"], self.conversation_id)
                    chain_ok = False
                if not stored_hash:
                    # Writing our own hash here is how a message with none
                    # becomes indistinguishable from a verified one. Legitimate
                    # for files written before the chain existed; never a
                    # verification, so it is counted and said out loud rather
                    # than folded into the success line below.
                    m["chain_hash"] = expected_hash
                    minted += 1
                prev_hash = m.get("chain_hash", "genesis")
            if minted:
                logger.warning(
                    "Chain: minted a hash for %d of %d message(s) that arrived "
                    "without one (conversation %s) — those are unverified, not verified",
                    minted, len(messages), self.conversation_id,
                )

            if not chain_ok and not self._chain_rebuilt:
                # A file written before the chain became local carries foreign
                # indices and hashes, appended verbatim by the old merge. Those
                # breaks are ours, they are permanent, and they fire on every
                # load — which is how an alarm stops being read. Rebuilt once,
                # locally, because the chain describes this node's copy.
                #
                # Said out loud rather than quietly: a rebuild also erases the
                # evidence of a genuine local edit, if there was one. It runs
                # once per conversation, and a break reported after it means
                # something.
                logger.warning(
                    "Chain: rebuilding locally for %d message(s) (conversation %s) — "
                    "one-time repair of chains merged before they became local; "
                    "this also clears any earlier local tampering from view",
                    len(messages), self.conversation_id,
                )
                rechain(messages)
                self._chain_rebuilt = True
                chain_ok = True
                self._history_dirty = True

            verified = len(messages) - minted
            if chain_ok and verified and any(m.get("chain_hash") for m in messages):
                logger.info("Chain integrity verified: %d of %d messages OK",
                            verified, len(messages))

            # Check chain anchor for deletion detection (MSG-CHAIN-2, S105)
            meta_path = path.parent / ".chain_meta.json"
            if meta_path.exists():
                try:
                    meta = json.load(open(meta_path, encoding="utf-8"))
                    expected_count = meta.get("msg_count", 0)
                    expected_last = meta.get("last_chain_hash", "")
                    actual_last = messages[-1].get("chain_hash", "") if messages else ""
                    if expected_count and len(messages) != expected_count:
                        logger.warning("Message count mismatch: expected %d, got %d (conversation %s) — possible deletion",
                                       expected_count, len(messages), self.conversation_id)
                    elif expected_last and actual_last != expected_last:
                        logger.warning("Last chain hash mismatch (conversation %s) — history may have been modified",
                                       self.conversation_id)
                except Exception:
                    pass  # meta file corrupt — non-critical

            self.message_history = messages

            # Rebuild message_ids set for deduplication
            self.message_ids = {
                m.get("id") for m in messages
                if m.get("id")
            }

            # Restore token stats so the UI token counter shows correct values after restart
            token_stats = data.get("token_stats", {})
            if token_stats:
                self.current_token_count = token_stats.get("current_token_count", self.current_token_count)
                # An explicit null is unknown too, and `.get`'s default covers only an absent key.
                self.token_limit = token_stats.get("token_limit", self.token_limit) or 0
                self._tokens_after_last_response = token_stats.get("tokens_after_last_response", 0)
                self._tokens_after_last_response_at = token_stats.get("tokens_after_last_response_at")

            # Restore extraction buffers so end_session/extract_knowledge sees historical
            # messages, not only those added in the current in-memory session (S89 regression).
            # Idempotent — repeats are safe (rebuild dedupes by message_id).
            self.rebuild_extraction_buffers_from_history()

            was_rebuilt = self._chain_rebuilt and self._history_dirty
            self._history_dirty = False
            logger.info(f"Loaded {len(messages)} messages from {path}")
            if was_rebuilt:
                # Persisted immediately, or the repair happens again on every
                # start and the warning it prints never stops either.
                self.save_history()
            return True

        except Exception as e:
            logger.error(f"Failed to load history from {path}: {e}")
            return False

    def _buffer_sender_name(self, sender_name: Any, sender_node_id: Any) -> Any:
        """The name an extraction buffer carries for a record's sender.

        "You" is the exporting node's word for its own person; on the buffers it
        would credit another node's words to "You". Only the buffer copy is
        renamed: the stored record keeps the name it was signed under
        (sender_name is inside the preimage). Used by the import and by the
        rebuild after a restart, so both credit the same name. A record with no
        node id (or the legacy "local") is this node's own and keeps its name.
        """
        if (str(sender_name).strip().lower() == "you"
                and sender_node_id and sender_node_id != "local"
                and sender_node_id != self._local_node_id()):
            return next(
                (p.get("name") for p in self.participants
                 if p.get("node_id") == sender_node_id and p.get("name")),
                sender_node_id,
            )
        return sender_name

    def rebuild_extraction_buffers_from_history(self) -> int:
        """Rebuild full_conversation and message_buffer from message_history.

        Called after load_history() to restore the knowledge-extraction buffers
        that are NOT persisted to disk. Without this, end_session extraction
        only sees messages from the current in-memory session, missing all
        historical messages loaded from disk.

        Only adds messages that are not already in full_conversation (by message_id),
        so it is safe to call even when some messages were added via add_message().

        Returns:
            Number of messages added to full_conversation
        """
        import uuid as _uuid
        existing_ids = {msg.message_id for msg in self.full_conversation}
        added = 0
        for msg in self.message_history:
            msg_id = msg.get("id", "")
            if msg_id and msg_id in existing_ids:
                continue  # already present
            if msg.get("turn_end"):
                continue  # kept out of the buffers, as add_message does
            message_obj = Message(
                message_id=msg_id or str(_uuid.uuid4()),
                conversation_id=self.conversation_id,
                sender_node_id=msg.get("sender_node_id", "local"),
                sender_name=self._buffer_sender_name(
                    msg.get("sender_name", msg.get("role", "user").capitalize()),
                    msg.get("sender_node_id")),
                text=msg.get("content", ""),
                timestamp=msg.get("timestamp", datetime.now(timezone.utc).isoformat()),
            )
            self.full_conversation.append(message_obj)
            self.message_buffer.append(message_obj)
            if msg_id:
                existing_ids.add(msg_id)
            added += 1
        if added:
            logger.debug(f"Rebuilt extraction buffers: added {added} historical messages for {self.conversation_id}")
        return added

    def _chain_locally(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """Give an arriving message this node's index and chain hash.

        `chain_hash` covers `msg_index`, `prev_hash` and `role` — a position in
        this node's sequence, the hash before it, and a rendering that differs
        by reader. None of the three is a property of the message, so a chain
        cannot be shared between nodes: measured across three holding an
        identical nine messages, all three tips differed.

        It was carried across the wire (05d646de) to catch tampering in
        transit. The author's signature does that now, keyed to the author and
        computed over fields every reader agrees on — so the chain goes back to
        the one job it can do: detecting a local file edited underneath us.
        """
        chained = {k: v for k, v in message.items()
                   if k not in ("msg_index", "chain_hash")}

        prev_index = max((m.get("msg_index", 0) for m in self.message_history), default=0)
        chained["msg_index"] = prev_index + 1 if self.message_history else 1

        prev_hash = self.message_history[-1].get("chain_hash", "genesis") if self.message_history else "genesis"
        chained["chain_hash"] = chain_hash_for(chained, prev_hash)
        return chained

    def _reject_unsigned(self) -> bool:
        """Whether a record this node cannot check is refused rather than labelled.

        Covers both classes the gate calls `legacy`: no signature fields, and a
        preimage version this node cannot recompute. The one reader of the
        setting, `reject_unsigned_is_on`, which the live group path shares.
        """
        return reject_unsigned_is_on(self.settings)

    def _room_candidates(self) -> tuple:
        """The names this conversation can go by, for recomputing a hash.

        A group is named the same on every node. A 1:1 is not: each side keys
        the monitor by the *other* node, so the author signed under our node id
        and we hold theirs. Both are ours to derive — neither is read off the
        message — so the hash stays bound to a room either way.
        """
        local = self.participants[0].get("node_id") if self.participants else None
        if local and local != self.conversation_id:
            return (self.conversation_id, local)
        return (self.conversation_id,)

    def _local_node_id(self) -> Optional[str]:
        """This node's id, or None when neither the roster nor the disk says.

        A group roster follows member order, so the local node is the entry
        marked `context: local`, not necessarily the first one. A roster that
        marks none answered with its first entry, which is somebody else: the
        Telegram monitors carry one participant and no `context` at all, and a
        group this node has been removed from lists only peers. The identity
        file answers instead, so a monitor and a bare message list filter by
        the same id.
        """
        for p in getattr(self, "participants", None) or ():
            if p.get("context") == "local" and p.get("node_id"):
                return p["node_id"]
        return _local_node_id_from_disk()

    def find_local_file_record_by_message_id(
        self, message_id: str, sender_node_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find a history record by `id` (optionally matching `sender_node_id`), even before all
        attachments of a multi-attachment message have been added to `attachments`."""
        if not message_id:
            return None
        for record in reversed(self.message_history):
            if record.get("id") != message_id:
                continue
            if sender_node_id and record.get("sender_node_id") != sender_node_id:
                continue
            return record
        return None

    def find_file_record(self, sender_node_id: str, filename: str,
                         size_bytes: Optional[int], file_hash: Optional[str],
                         message_id: Optional[str] = None,
                         ) -> Optional[Dict[str, Any]]:
        """The record already holding this file from this sender, if any.

        With `message_id` (a group file's, from its offer), only the record of
        that id holding this file, whoever it names: in a star the file comes
        from the relay, and the record is the author's own, signed by them. A
        record of the same bytes under another id is another message — the
        same file sent twice — and is left alone.
        """
        if message_id:
            for record in self.message_history:
                if record.get("id") != message_id:
                    continue
                if any(attachment_matches(att, filename, size_bytes, file_hash)
                       for att in record.get("attachments") or ()):
                    return record
            return None
        for record in self.message_history:
            if record.get("sender_node_id") != sender_node_id:
                continue
            for att in record.get("attachments") or ():
                if attachment_matches(att, filename, size_bytes, file_hash):
                    return record
        return None

    def note_local_file_record(self, message_id: str, random_id: bool = False) -> None:
        """Remember a «Received file» note this node wrote for a peer's transfer."""
        self._local_file_notes.add(message_id)
        if random_id:
            if not hasattr(self, "_local_random_file_notes"):
                self._local_random_file_notes = set()
            self._local_random_file_notes.add(message_id)

    def _is_local_file_note(self, record: Dict[str, Any]) -> bool:
        """`is_local_file_note` for a loaded monitor, which also remembers the
        notes it wrote this session."""
        if record.get("id") in getattr(self, "_local_file_notes", ()):
            return True
        return is_local_file_note(record, self._local_node_id())

    def _drop_local_file_note(self, arriving: Dict[str, Any]) -> bool:
        """Drop local file notes matching `arriving` without deleting unrelated messages' notes."""
        sender = arriving.get("sender_node_id")
        arriving_id = arriving.get("id")
        theirs_list = list(arriving.get("attachments") or ())
        if not theirs_list:
            return False
        random_notes = getattr(self, "_local_random_file_notes", set())
        keep: List[Dict[str, Any]] = []
        dropped_ids: List[Any] = []
        trimmed_any = False
        consumed_theirs: set[int] = set()
        for record in self.message_history:
            if not self._is_local_file_note(record):
                keep.append(record)
                continue
            rec_id = record.get("id")
            same_id = bool(arriving_id) and rec_id == arriving_id
            if record.get("sender_node_id") != sender and not same_id:
                keep.append(record)
                continue
            # An author-addressed note for a DIFFERENT message id belongs to that other message,
            # even if it carries a file with the same filename and size.
            if not same_id and rec_id not in random_notes and record.get("bundle_attachment_count") is not None:
                keep.append(record)
                continue
            matched = False
            unmatched_mine: List[Dict[str, Any]] = []
            for mine in record.get("attachments") or ():
                hit = False
                for t_idx, theirs in enumerate(theirs_list):
                    if not same_id and t_idx in consumed_theirs:
                        continue
                    if attachment_matches(mine, theirs.get("filename"), theirs.get("size_bytes"),
                                          theirs.get("hash")):
                        merge_received_attachment(theirs, mine, record=arriving)
                        consumed_theirs.add(t_idx)
                        matched = True
                        hit = True
                        break
                if not hit:
                    unmatched_mine.append(mine)
            if not matched:
                keep.append(record)
            elif not unmatched_mine:
                dropped_ids.append(rec_id)
            else:
                # Preserve unmatched extra attachment(s) (e.g., appended by a hop) in a leftover local note.
                leftover = dict(record)
                leftover["attachments"] = unmatched_mine
                leftover.pop("bundle_attachment_count", None)
                if same_id:
                    leftover_id = f"note-{uuid.uuid4().hex[:12]}"
                    while leftover_id in self.message_ids:
                        leftover_id = f"note-{uuid.uuid4().hex[:12]}"
                    leftover["id"] = leftover_id
                    self.message_ids.add(leftover_id)
                    self._local_file_notes.add(leftover_id)
                    random_notes.add(leftover_id)
                    dropped_ids.append(rec_id)
                else:
                    trimmed_any = True
                keep.append(leftover)
        if not dropped_ids and not trimmed_any:
            return False
        self.message_history = keep
        for rid in dropped_ids:
            self.message_ids.discard(rid)
            self._local_file_notes.discard(rid)
            random_notes.discard(rid)
        rechain(self.message_history)
        self._history_dirty = True
        if dropped_ids:
            logger.info("Dropped %d local file note(s) %s: the sender's record %s arrived",
                        len(dropped_ids), dropped_ids, arriving_id)
        return True

    def note_received_attachment_slot(
        self,
        message_id: Optional[str],
        attachment: Dict[str, Any],
        attachment_index: Optional[int],
        attachment_count: Optional[int] = None,
    ) -> None:
        """Persist sender bundle slot (`bundle_index`) and declared count (`bundle_attachment_count`) on a live note."""
        if not message_id or not isinstance(attachment_index, int) or isinstance(attachment_index, bool) or attachment_index < 0:
            return
        attachment["bundle_index"] = attachment_index
        record = self.find_local_file_record_by_message_id(message_id)
        if record is not None and isinstance(attachment_count, int) and not isinstance(attachment_count, bool) and 1 <= attachment_count <= 10:
            record["bundle_attachment_count"] = attachment_count
            self._history_dirty = True
            self.save_history()

    def append_received_attachment(
        self,
        record: Dict[str, Any],
        attachment: Dict[str, Any],
        attachment_index: Optional[int] = None,
    ) -> Optional[int]:
        """Add or patch one received attachment on an existing live local bundle note.

        Refuses to mutate signed/imported sender records or exceed the record's declared
        `bundle_attachment_count`. Orders attachments deterministically by `bundle_index`.
        Returns the 0-based bundle index if accepted, else None.
        """
        if not self._is_local_file_note(record):
            return None
        declared = record.get("bundle_attachment_count")
        if not isinstance(declared, int) or isinstance(declared, bool) or not (1 <= declared <= 10):
            return None
        if not isinstance(attachment_index, int) or isinstance(attachment_index, bool) or not (0 <= attachment_index < declared):
            return None

        atts = record.setdefault("attachments", [])
        for idx, att in enumerate(atts):
            att_slot = att.get("bundle_index")
            if (att_slot == attachment_index or att_slot is None) and attachment_matches(
                att, attachment.get("filename"), attachment.get("size_bytes"), attachment.get("hash")
            ):
                merge_received_attachment(att, attachment, record=record)
                att.setdefault("bundle_index", attachment_index)
                self._history_dirty = True
                self.save_history()
                return attachment_index

        if len(atts) >= declared:
            return None
        if any(a.get("bundle_index") == attachment_index for a in atts):
            return None

        attachment["bundle_index"] = attachment_index
        insert_at = len(atts)
        for idx, existing in enumerate(atts):
            existing_slot = existing.get("bundle_index")
            if isinstance(existing_slot, int) and attachment_index < existing_slot:
                insert_at = idx
                break
        atts.insert(insert_at, attachment)
        self._history_dirty = True
        self.save_history()
        return attachment_index

    def attach_received_file(self, record: Dict[str, Any], attachment: Dict[str, Any]) -> Dict[str, Any]:
        """Complete the sender's record with what the transfer brought.

        The signature covers none of `attachments`, so the record stays the
        sender's and stays verifiable.
        """
        for att in record.get("attachments") or ():
            if attachment_matches(att, attachment.get("filename"), attachment.get("size_bytes"),
                                  attachment.get("hash")):
                merge_received_attachment(att, attachment, record=record)
                self._history_dirty = True
                self.save_history()
                return att
        raise ValueError("record holds no attachment matching the transfer")

    def _verify_incoming(self, message: Dict[str, Any],
                         refused: Optional[Dict[str, Any]] = None) -> tuple[Optional[Dict[str, Any]], str]:
        """Decide what an arriving record is before it can enter history.

        Returns the record to store and its verdict, or `(None, reason)` to
        refuse it. Every path returns a verdict, so a record cannot enter
        unlabelled — the hole this closes was not a forgeable signature but an
        absent one, which used to skip the whole block and store as if checked.

        The `verification` field is always written here and never read off the
        wire: a peer that can label its own forgery "verified" has defeated the
        check by filling it in.

        Verdicts are the live path's (`group_handler._authenticate_author`):
        "verified", "unverified" (signed, certificate not here yet), "legacy"
        (no signature this node can recompute). That path can demote a legacy
        message to its transport author; here there is no equivalent, because
        the peer handing over a history did not write it — so a legacy record
        keeps a claimed author with nothing behind it, and `reject_unsigned`
        is what closes that.

        `refused`, when the caller passes a dict, is filled at every refusal
        site with the machine's word for why (`reason`, one of
        `rejected_records.REASONS`, and `computed_content_hash` at the
        hash-mismatch site) so the refusal can be kept as a rejected record.
        The returned reason strings stay as they were; they have readers.
        """
        def refuse(reason: str, verdict: str, **extra):
            if refused is not None:
                refused["reason"] = reason
                refused.update(extra)
            return None, verdict

        # The reply pointer is outside the signature, so its shape is checked here for every route
        if "reply_to_message_id" in message:
            from .message_events import clean_reply_to
            pointer = clean_reply_to(message["reply_to_message_id"])
            message = {k: v for k, v in message.items() if k != "reply_to_message_id"}
            if pointer:
                message["reply_to_message_id"] = pointer

        sig = message.get("signature")
        content_hash = message.get("content_hash")
        signer = message.get("signer_node_id")
        present = sum(1 for v in (sig, content_hash, signer) if v)

        if present < 3:
            # Predates ADR-036, or was written by a node holding no key — which
            # also produces a hash with nothing signing it. Refusing outright
            # strands what is already on disk, because export_history ships the
            # signature fields only for the current preimage; so it is stored
            # labelled, and `reject_unsigned` turns the label into a refusal
            # once the legacy records are gone.
            if self._reject_unsigned():
                return refuse("unsigned", "unsigned, and reject_unsigned is on")
            return dict(message, verification="legacy"), "legacy"

        if message.get("preimage_version") not in (PREIMAGE_VERSION, *LEGACY_PREIMAGE_VERSIONS):
            # Signed over a preimage we cannot recompute — a node one version
            # ahead or behind. Refusing that is not a security decision, it is
            # an outage, so it is treated as legacy exactly as the live path
            # treats it. Versions we still know how to build are recomputed
            # rather than waved through (ADR-042).
            if self._reject_unsigned():
                return refuse("unknown_preimage",
                              "preimage %s cannot be recomputed" % message.get("preimage_version"))
            return dict(message, verification="legacy"), "legacy"

        # The hash is recomputed rather than read: a hash taken from the
        # message it describes attests nothing, and the signature over it
        # inherits that. The room name comes from us, never from the message —
        # otherwise a signed message from another room verifies happily here.
        rooms = self._room_candidates()
        try:
            recomputed = [self._recompute_hash(message, room) for room in rooms]
        except UnicodeEncodeError:
            # A content utf-8 cannot hold cannot be the content the stated
            # hash was made over — no honest signer could sign it — so it is
            # refused as a hash mismatch and kept, not raised: an exception
            # here used to abort the whole merge and leave every record after
            # the poisoned one unmerged, on every sync. Only this failure is
            # caught; anything else the recompute raises is a separate matter.
            return refuse("content_hash_mismatch", "content does not match its hash")
        if content_hash not in recomputed:
            extra = {"computed_content_hash": recomputed[0]} if rooms else {}
            return refuse("content_hash_mismatch", "content does not match its hash", **extra)
        if signer != message.get("sender_node_id"):
            return refuse(
                "signer_mismatch",
                f"signed by {str(signer)[:20]} but attributed to {str(message.get('sender_node_id'))[:20]}",
            )

        try:
            from dpc_protocol.commit_integrity import CommitSigner
            result = CommitSigner.verify_signature(signer, content_hash, sig)
        except Exception as e:  # noqa: BLE001
            # Was DEBUG-and-accept, which turned a failed check into a silent
            # pass — the opposite of what verify_signature does with the same
            # exceptions.
            return refuse("signature_check_failed", f"signature check failed: {e}")

        if result is False:
            return refuse("invalid_signature", f"invalid signature from {str(signer)[:20]}")
        if result is None:
            # Cannot check yet — the peer's certificate is not cached. Kept and
            # flagged rather than rejected: on first contact rejecting would be
            # a denial of service against ourselves. reverify_author() revisits.
            return dict(message, verification="unverified"), "unverified"
        return dict(message, verification="verified"), "verified"

    def rebuild_message_ids(self):
        self.message_ids = {m.get("id") for m in self.message_history if m.get("id")}

    def add_message_with_id(self, message: Dict[str, Any]) -> str:
        """Add a message to history with duplicate detection

        Unlike add_message(), this method:
        - Checks for duplicate message IDs
        - Sets the dirty flag for auto-save
        - Returns whether the message was actually added

        Args:
            message: Message dict with 'id', 'role', 'content', etc.

        Returns:
            "added", "duplicate" or "conflict". A known id whose content
            differs from the held copy (`copies_differ`) is a "conflict":
            nothing is added and `message_ids` is untouched, because the held
            copy stands. The answer is a word to be compared to a word, never
            used as a bool — "duplicate" is truthy.
        """
        msg_id = message.get("id")

        # Check for duplicate
        if msg_id and msg_id in self.message_ids:
            held = next((m for m in self.message_history if m.get("id") == msg_id), None)
            if held is not None and copies_differ(held, message):
                logger.debug("Conflicting copy of message %s kept out: the held "
                             "copy stands", msg_id)
                return "conflict"
            logger.debug(f"Skipping duplicate message: {msg_id}")
            return "duplicate"

        # Track ID
        if msg_id:
            self.message_ids.add(msg_id)

        # A peer's attachment names a file on the peer's disk. Rebased here,
        # not only in import_history: this is the path group sync takes, and
        # it used to store the foreign path as it came.
        if message.get("attachments") and message.get("sender_node_id") != self._local_node_id():
            message = dict(message, attachments=self._remap_attachment_paths(message["attachments"], message))
        elif message.get("attachments"):
            # A record claiming this node's id keeps its description as it is,
            # and a legacy one is stored unchecked: a `file_verdict` on it is
            # whoever exported it, and a planted `verified` would be taken as
            # this node's (`file_request._held_description`). The verdict is
            # local only.
            message = without_file_verdicts(message)
            # Its path is checked all the same: the id is whatever the exporter
            # wrote, and skipping the check for it let any member plant a path
            # to any file on this disk (card A-SYNCED-ATTACHMENT-PATH-CAN-MAKE-
            # THIS-NODE-SERVE-ANY-FILE-ON-ITS-DISK). Our own records never come
            # through here: `add_message` writes them, and a merge skips an id
            # already held.
            if isinstance(message.get("attachments"), list):
                message = dict(message, attachments=self._remap_attachment_paths(
                    message["attachments"], message, descriptions=False))

        # Add to history, re-chained for this node. A foreign index and hash
        # appended verbatim broke the local chain permanently: the loader
        # recomputes what it expects from the local sequence, finds the
        # imported values, and logs "Chain broken" on every load ever after.
        self.message_history.append(self._chain_locally(message))
        self._history_dirty = True

        return "added"

    def held_copy_conflicts(self, message_id, content, content_hash) -> bool:
        """Whether the live path's arriving payload conflicts with what is held.

        False when the id is not held (`message_ids`), else the first held
        record of that id decides through `copies_differ` — no such record on
        disk, False. The held copy is never changed by the asking; the caller
        keeps the arriving one out and names it a conflict when this answers
        True.

        False for this node's own «Received file» note. The note carries the
        author's message id and other words, and the sender's record of that
        file is no conflict: a merge drops the note first, by the file
        (`_drop_local_file_note`), and a live frame carries no file to match
        by, so here the note only answers "not a conflict" and the frame falls
        to the dedup, as it did before there was a conflict.
        """
        if not message_id or message_id not in self.message_ids:
            return False
        held = next((m for m in self.message_history if m.get("id") == message_id), None)
        if held is None:
            return False
        if self._is_local_file_note(held):
            return False
        return copies_differ(held, {"content": content, "content_hash": content_hash})

    def holds_identical(self, message_id, record: Dict[str, Any]) -> bool:
        """Whether this node already holds a record of that id with that content.

        `copies_differ` decides, so "identical" is its word: the texts match,
        and where both copies carry a `content_hash` the two match. The
        arriving side is whatever the route hands over — a history record
        (`content`) or a live payload (`text`) — and the held copy is never
        changed by the asking. A refusal of a copy this node already holds is
        not news twice: the record stands in the history beside where the row
        would sit, so the refusal makes no row and no event, while the
        refusal itself (log line, counts) stands as before.
        """
        if not message_id or message_id not in self.message_ids:
            return False
        held = next((m for m in self.message_history if m.get("id") == message_id), None)
        if held is None:
            return False
        content = record.get("content")
        if content is None:
            content = record.get("text")
        return not copies_differ(held, {"content": content,
                                        "content_hash": record.get("content_hash")})

    def merge_history(self, remote_messages: List[Dict[str, Any]],
                      *, transport_node_id: Optional[str] = None,
                      author_kind_of=None) -> int:
        """Merge remote messages with local history

        Unlike import_history(), this method:
        - Keeps existing local messages
        - Only adds new messages (by ID)
        - Saves to disk if any messages were added

        Args:
            remote_messages: List of message dicts from peer
            transport_node_id: The node that handed the batch over (None when
                the caller cannot name one, as the 1:1 path cannot)
            author_kind_of: Optional callable(record) -> the writer's kind or
                None, asked once per accepted record by a caller that knows the
                group (GroupHistoryResponseHandler passes one reading the
                group's `ext:` registrations). The monitor knows what a group
                is not; the answer it stores is the record's `author_kind`,
                decided at this arrival and never re-derived. Whatever the
                callback says also overwrites any `author_kind` found on the
                arriving record: the key never travels, so one found there was
                planted by a peer.

        Returns:
            Count of new messages added to the live history. The records
            refused are left in `last_merge_rejected` (id, content_hash, sender,
            verdict), so a caller waiting for a specific record can learn it
            will never come. Each refused record is also kept in the
            rejected-records store (`rejected_records`, arrived `sync`) and its
            row is left in `last_merge_recorded` for the caller to tell the UI —
            except a refusal of a copy this node already holds
            (`holds_identical`), which is not news twice and makes no row. All
            the batch's rows are kept in ONE write after the loop. A record of
            a known id whose content differs from the held copy is
            a conflict, not a refusal: it is kept the same way (reason
            `conflict`) but never listed in `last_merge_rejected`, which
            `retry_votes` would ask the peer for again on every sync; its count
            is left in `last_merge_conflicts`. Records older than this node's
            live-history boundary go to the archive instead; their count is
            left in `last_merge_archived`.
        """
        added = 0
        rejected = 0
        legacy = 0
        dropped = 0
        conflicts = 0
        self.last_merge_rejected: List[Dict[str, Any]] = []
        self.last_merge_recorded: List[Dict[str, Any]] = []
        self.last_merge_archived = 0
        boundary = self.live_history_boundary
        older: List[Dict[str, Any]] = []
        # The batch's kept-refusal rows as keyword dicts, in loop order; ONE
        # record_many after the loop, so a batch of N refusals costs one write
        # of the live file instead of N rewrites on the event loop.
        refused_rows: List[Dict[str, Any]] = []
        for msg in remote_messages:
            refused: Dict[str, Any] = {}
            checked, verdict = self._verify_incoming(msg, refused)
            if checked is None:
                logger.warning("Rejected message %s: %s", msg.get("id", "?"), verdict)
                rejected += 1
                self.last_merge_rejected.append({
                    "id": msg.get("id"),
                    "content_hash": msg.get("content_hash"),
                    "sender_node_id": msg.get("sender_node_id"),
                    "sender_name": msg.get("sender_name"),
                    "verdict": verdict,
                })
                # Not news twice: the id is already held with this very
                # content, so the refusal adds nothing the history does not
                # show. The refusal itself stands — log line and count above
                # are untouched — but no row and no event name it.
                if not self.holds_identical(msg.get("id"), msg):
                    refused_rows.append(self._rejected_row(msg, refused, transport_node_id))
                continue
            # The strip is the storing node's own and unsigned: a peer's is not kept.
            checked.pop("speed_summary", None)
            checked.pop("stop_notes", None)
            checked.pop("unbacked_claim", None)
            # So is a `file_verdict`, and it goes before anything reads it: the
            # merge into our own note below (`_drop_local_file_note`) took a
            # planted `verified` for a checked one and kept the peer's junk
            # description over the one this node verified (found in the second
            # review by a fresh subagent, 2026-11-20).
            checked = without_file_verdicts(checked)
            # The writer's kind, asked of the caller's callback here at arrival
            # and never off the wire: the key never travels (export_history),
            # so one found on an arriving record was put there by a peer, and
            # it goes whatever the callback says.
            kind = author_kind_of(checked) if author_kind_of is not None else None
            if kind is not None:
                checked = dict(checked, author_kind=kind)
            elif "author_kind" in checked:
                checked = {k: v for k, v in checked.items() if k != "author_kind"}
            # Verified first, so a record refused by signature is refused on
            # both routes.
            if boundary and is_before_boundary(checked, boundary):
                if not (checked.get("id") and checked["id"] in self.message_ids):
                    older.append(checked)
                continue
            # The transfer got here before the sender's record of it, and we
            # wrote a note of our own meanwhile. One file, one record.
            #
            # Attempted on every arrival, not only a new one. Gated on novelty,
            # the drop had exactly one chance — the record's first arrival — and
            # if the note was written after that, the record was never new again
            # and the note stayed for good: one group re-synced twenty-eight
            # times a day, merging nothing each time, because of it.
            if checked.get("attachments"):
                if self._drop_local_file_note(checked):
                    dropped += 1
            answer = self.add_message_with_id(checked)
            if answer == "added":
                added += 1
                if verdict == "legacy":
                    legacy += 1
            elif answer == "conflict":
                # Not appended to last_merge_rejected: that list is handed to
                # retry_votes, which would ask the peer for the record again on
                # every sync. The row still reaches the UI through
                # last_merge_recorded, like every refused record's.
                conflicts += 1
                refused_rows.append(
                    self._rejected_row(checked, {"reason": "conflict"}, transport_node_id))

        # The whole batch's rows in one write; the kept entries, in loop order,
        # are what the caller broadcasts. (`conflict` can never be a
        # not-news-twice case: it fired precisely because the copies differ.)
        self.last_merge_recorded = self._keep_rejected_many(refused_rows)

        if rejected:
            logger.warning("Merge refused %d of %d records", rejected, len(remote_messages))
        if conflicts:
            logger.warning(
                "Merge kept %d record(s) of a known id with a different content as "
                "conflicts; the copies held here stand", conflicts,
            )
        if legacy:
            logger.warning(
                "Merged %d unsigned record(s) into %s: stored `verification: legacy`, not checked",
                legacy, self.conversation_id,
            )
        if older:
            self.last_merge_archived = self._archive_older_arrivals(older)
        self.last_merge_conflicts = conflicts
        if added > 0 or dropped > 0:
            self.restore_chronological_order()
            self.save_history()
        if added or older:
            logger.info(
                "Merged %d new message(s) into the live history of %s; %d older than "
                "the boundary %s went to the archive (%d already there)",
                added, self.conversation_id, self.last_merge_archived, boundary,
                len(older) - self.last_merge_archived,
            )

        return added

    def _rejected_row(self, message: Dict[str, Any], refused: Dict[str, Any],
                      transport_node_id: Optional[str]) -> Dict[str, Any]:
        """One refused record's keyword arguments for the store.

        The same mapping the live path keeps (`GroupTextHandler.
        _keep_rejected_record`), arrived `sync`, the text being the record's
        `content`. The reason is read as `refused.get("reason") or "unnamed"`:
        a refusal whose dict carries no word is still kept, named `unnamed` —
        refused, and this build did not say why.
        """
        return dict(
            conversation_id=self.conversation_id,
            reason=refused.get("reason") or "unnamed",
            arrived="sync",
            transport_node_id=transport_node_id,
            record_id=message.get("id"),
            claimed_content_hash=message.get("content_hash"),
            computed_content_hash=refused.get("computed_content_hash"),
            record_timestamp=message.get("timestamp"),
            claimed_sender_node_id=message.get("sender_node_id"),
            claimed_sender_name=message.get("sender_name"),
            claimed_sender_type=message.get("sender_type"),
            claimed_agent_owner=message.get("agent_owner"),
            signer_node_id=message.get("signer_node_id"),
            signature=message.get("signature"),
            preimage_version=message.get("preimage_version"),
            text=message.get("content"),
            # Text only where the chat keeps history (see `rejected_records`).
            keep_text=self.persist_history,
        )

    def _archive_rejected_rows(self, why: str) -> None:
        """Move this chat's live refused records to the archive, after a clear.

        The red rows leave with the history they stood beside; the chat shows
        only the "N more are in the archive" line. A text is not kept in the
        archived copy when the chat keeps no history. A store that fails is
        noted (`note_failure`) and logged, never raised: a reset must not fail
        because of the store.
        """
        try:
            moved = rejected_records.get_store().archive_conversation(
                self.conversation_id, drop_text=not self.persist_history)
            if moved:
                logger.info("Moved %d refused record(s) of %s to the archive (%s)",
                            moved, self.conversation_id, why)
        except Exception as exc:
            rejected_records.note_failure(exc)
            logger.warning("The refused records of %s could not be moved to the archive (%s)",
                           self.conversation_id, why, exc_info=True)

    def _keep_rejected_many(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Keep a batch of refused records in the store, ONE write for all.

        `rows` are `_rejected_row` keyword dicts; the answer is the kept
        entries in the rows' order, for the caller to hand the UI. An empty
        batch writes nothing. A store that fails is logged and swallowed — the
        refusals stand either way — and an empty list comes back so the caller
        broadcasts no rows for them.
        """
        if not rows:
            return []
        try:
            kept = rejected_records.get_store().record_many(rows)
        except Exception as exc:
            rejected_records.note_failure(exc)
            logger.warning("%d refused record(s) could not be kept in the "
                           "rejected-records store", len(rows), exc_info=True)
            return []
        return [entry for entry, _is_new in kept]

    def restore_chronological_order(self) -> bool:
        """Put the history back in time order, re-chaining if anything moved.

        A merge appends: `add_message_with_id` puts each arrival at the end and
        chains it there. That is correct for messages that really are newer, and
        wrong for a history handed over after a gap — the recovered older block
        lands *after* the recent one, and the file becomes two or three
        chronological runs concatenated in arrival order.

        Measured on the live pair: this node's copy was sorted by the folder
        consolidation, the peer's copy was not, and the peer's broke order at
        index 31 and again at 61 — which is what a reader sees as "it stops at
        61". Same messages, same count, different order.

        Returns True when something was actually reordered.
        """
        if len(self.message_history) < 2:
            return False
        ordered = [m for _, m in sorted(
            list(enumerate(self.message_history)), key=_chronological_key
        )]
        if ordered == self.message_history:
            return False
        self.message_history = ordered
        rechain(self.message_history)
        self._history_dirty = True
        logger.info(
            "Reordered %d message(s) of %s into time order after a merge",
            len(ordered), self.conversation_id,
        )
        return True

    def clear_history(self, preserve: bool = True, max_sessions: int = 0) -> int:
        """Clear all message history and delete persisted file.

        Called when a new session is approved.

        Args:
            preserve: If True, archive the current session before clearing.
            max_sessions: Max archives to keep. 0 (default) = unlimited.

        Returns:
            Archive count after clearing (0 if preserve=False or nothing was archived).
        """
        # Archive before wiping
        archive_count = self._archive_current_session(reason="new_session", max_sessions=max_sessions) if preserve else 0
        # Without it the next reconnect merges the dropped records straight back.
        self._advance_live_history_boundary(datetime.now(timezone.utc).isoformat())

        self.message_history = []
        self.message_ids = set()
        self._history_dirty = False

        # Delete persisted file
        path = self._get_history_path()
        if path.exists():
            try:
                path.unlink()
                logger.info(f"Deleted history file: {path}")
            except Exception as e:
                logger.error(f"Failed to delete history file {path}: {e}")

        self._archive_rejected_rows("history cleared")
        return archive_count

    def delete_conversation_folder(self) -> bool:
        """Delete the entire conversation folder including history, settings, and files.

        This is a complete deletion - used when leaving a group or deleting a conversation.

        Returns:
            True if folder was deleted or didn't exist, False on error
        """
        import shutil

        self.deleted = True
        conv_dir = self._get_conversation_dir()
        if not conv_dir.exists():
            logger.debug(f"Conversation folder doesn't exist: {conv_dir}")
            return True

        try:
            shutil.rmtree(conv_dir)
            logger.info(f"Deleted conversation folder: {conv_dir}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete conversation folder {conv_dir}: {e}")
            return False


# Example usage
if __name__ == '__main__':
    print("=== ConversationMonitor Demo ===\n")

    # Mock LLM manager
    class MockLLMManager:
        async def generate(self, prompt: str, temperature: float = 0.7, max_tokens: int = 500) -> str:
            # Simulate LLM response
            if "knowledge-worthiness" in prompt:
                return '{"score": 0.85, "reasoning": "Substantive discussion about game design with consensus"}'
            elif "Extract structured knowledge" in prompt:
                return '''{
                    "topic": "game_design_philosophy",
                    "summary": "Environmental storytelling is powerful for player immersion",
                    "entries": [
                        {
                            "content": "Environmental storytelling allows players to discover narrative through exploration rather than explicit exposition.",
                            "tags": ["game_design", "narrative"],
                            "confidence": 0.90,
                            "cultural_context": "Universal",
                            "sources": ["alice", "bob"],
                            "reasoning": "Both participants agreed and cited examples"
                        }
                    ],
                    "cultural_perspectives": ["Western", "Eastern"],
                    "alternatives": ["Dialogue-heavy approach", "Audio logs"],
                    "devil_advocate": "May not work for complex lore-heavy games",
                    "flagged_assumptions": ["Assumes players enjoy exploration"]
                }'''
            return "{}"

    async def demo():
        participants = [
            {'node_id': 'alice', 'name': 'Alice', 'context': None},
            {'node_id': 'bob', 'name': 'Bob', 'context': None}
        ]

        monitor = ConversationMonitor(
            conversation_id='conv-demo',
            participants=participants,
            llm_manager=MockLLMManager(),
            knowledge_threshold=0.7
        )

        print("1. Creating conversation monitor")
        print(f"   Participants: {[p['name'] for p in participants]}")
        print(f"   Threshold: {monitor.knowledge_threshold}")
        print()

        # Simulate conversation
        messages = [
            Message('m1', 'conv-demo', 'alice', 'Alice', 'What do you think about environmental storytelling?', '2025-01-14T10:00:00'),
            Message('m2', 'conv-demo', 'bob', 'Bob', 'I think it\'s really powerful for immersion', '2025-01-14T10:00:15'),
            Message('m3', 'conv-demo', 'alice', 'Alice', 'Yeah, players discover the narrative themselves', '2025-01-14T10:00:30'),
            Message('m4', 'conv-demo', 'bob', 'Bob', 'Better than explicit exposition in many cases', '2025-01-14T10:00:45'),
            Message('m5', 'conv-demo', 'alice', 'Alice', 'Agreed! Let\'s use this approach', '2025-01-14T10:01:00')
        ]

        print("2. Simulating conversation:")
        for msg in messages:
            print(f"   [{msg.sender_name}] {msg.text}")
            proposal = await monitor.on_message(msg)
            if proposal:
                print(f"\n3. Knowledge commit proposed!")
                print(f"   Topic: {proposal.topic}")
                print(f"   Summary: {proposal.summary}")
                print(f"   Entries: {len(proposal.entries)}")
                print(f"   Confidence: {proposal.avg_confidence:.0%}")
                print(f"   Devil's Advocate: {proposal.devil_advocate}")
                break

        print(f"\n4. Monitor stats:")
        stats = monitor.get_stats()
        for key, value in stats.items():
            print(f"   {key}: {value}")

    asyncio.run(demo())
    print("\n=== Demo Complete ===")
