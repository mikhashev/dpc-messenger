"""The files this node sent, and where each lay when it was sent.

Card A-SYNCED-ATTACHMENT-PATH-CAN-MAKE-THIS-NODE-SERVE-ANY-FILE-ON-ITS-DISK,
option B (Mike's call, 2026-12-13, DPC Project #364). A one-to-one file is sent
from where it lies and is not copied into the chat's `files` folder: a large
file would be kept twice. A one-to-one history is not kept on disk by default
(`PERSISTED_BY_DEFAULT_PREFIXES`), so after a restart it comes back from the
peer (REQUEST_CHAT_HISTORY), and the peer's copy of this node's record names the
peer's disk. Option A holds an arriving path to the chat's own `files` folder,
so the sender's own file read "Not on this node" on its own sender (seen live
on 2026-12-13 with a `logs.zip` sent from `~/.dpc/`).

So this node remembers, for each file it sent: the chat (`conversation_id`:
the peer's node id, or the group id), the file's identity as the send computed
it (`size_bytes`, the SHA-256 `hash` when the send had one, and the
`transfer_ids` of its offers, which the receiver's record carries too) and the
local `file_path`. An own record that comes back without its file in the chat's
folder is pointed at that path (`ConversationMonitor._remap_attachment_paths`),
and the file may be served to a member of that chat (`FileRequests.
_served_attachment`, which still checks the hash).

What keeps holding:

- only a path written here at send time is ever used; a record's own
  `file_path` is never taken from it, whatever it names;
- an entry is used for the chat it was sent in and no other;
- an entry whose file is gone, or whose file no longer has the size it was sent
  with, answers nothing. The file is not hashed again on lookup: that is a full
  read of a file that may be gigabytes, on the event loop, for a record being
  imported. Serving it hashes it (in a worker thread) before any byte leaves.

Kept in `<dpc home>/state/sent_files.json`, beside `rejected_records.json` and
for its reason: an agent sandbox can read the conversation folders and none can
read `state/`. Mode 0600 on POSIX. Never on the wire. Bounded: at most
`MAX_ENTRIES` entries, the oldest dropped first, and an entry whose file is
gone is dropped at the next write. An entry with neither a hash nor an offer is of
a file that was not offered yet, or whose offer was cancelled: it answers nothing,
and says that the file may still be sent again. A new session in a one-to-one chat drops the
entries of that chat. The web client's bridge (`dpcd`) reads this list to tell
which of the files a page brought to it are still needed.

This module imports nothing from `dpc_client_core`: the conversation monitor,
the file request holder and the FILE_COMPLETE handler all import it.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dpc_protocol.paths import dpc_home, resolve_module_home

logger = logging.getLogger(__name__)

FILE_NAME = "sent_files.json"
MAX_ENTRIES = 1000
# One file sent again in the same chat is one entry; its offers' ids are kept,
# the newest last, up to this many.
MAX_TRANSFER_IDS = 32

_INITIAL_DPC_HOME = dpc_home()
DPC_HOME_DIR = _INITIAL_DPC_HOME

_REPLACE_TRIES = 5
_FILE_MODE = 0o600
_LOCK = threading.Lock()


def default_path() -> Path:
    """`<dpc home>/state/sent_files.json`, the home honoured as elsewhere."""
    return resolve_module_home(DPC_HOME_DIR, _INITIAL_DPC_HOME) / "state" / FILE_NAME


def _real_hash(value: Any) -> Optional[str]:
    if isinstance(value, str) and value and value != "none" and len(value) <= 128:
        return value.lower()
    return None


def _size(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _resolved(path: Any) -> Optional[Path]:
    if not isinstance(path, (str, os.PathLike)) or not str(path):
        return None
    try:
        return Path(path).resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _same_path(a: Optional[Path], b: Optional[Path]) -> bool:
    return (a is not None and b is not None
            and os.path.normcase(str(a)) == os.path.normcase(str(b)))


def _current_size(path: Path) -> Optional[int]:
    """The size of the regular file at `path`, or None when there is none."""
    try:
        if not path.is_file():
            return None
        return path.stat().st_size
    except (OSError, ValueError):
        return None


def _read(path: Path) -> List[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning("sent files: %s could not be read, taken as empty: %s", path, exc)
        return []
    entries = data.get("files") if isinstance(data, dict) else None
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _write(path: Path, entries: List[Dict[str, Any]]) -> None:
    """Replace the file in one step: a temp file in the same folder, then `os.replace`.

    Never `open(path, "w")` on the file itself, which truncates it before the
    new text is written; Windows refuses the replace while a reader holds the
    file, so it is tried a few times.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps({"version": 1, "files": entries}, ensure_ascii=False, indent=2)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                 _FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text + "\n")
    try:
        for attempt in range(_REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _is_bare(entry: Dict[str, Any]) -> bool:
    """Whether the entry has nothing an attachment could be matched by."""
    return not entry.get("transfer_ids") and _real_hash(entry.get("hash")) is None


def remember_sent_file(conversation_id: Optional[str], file_path: Any, *,
                       size_bytes: Optional[int], file_hash: Optional[str] = None,
                       transfer_id: Optional[str] = None,
                       store: Optional[Path] = None) -> bool:
    """Note that this node sent the file at `file_path` in `conversation_id`.

    Called by the send path when a one-to-one message is recorded (its files wait for
    an upload slot, or their offer may fail: no hash and no `transfer_id` then), when a
    one-to-one file is offered (`FileTransferManager.send_file`) and once the peer has a file
    (FileCompleteHandler), from the transfer this node made: never from a
    record. Nothing is noted
    for a file that is not here or whose size is not `size_bytes`. Answers
    whether the note was written; a failure to write is logged, never raised,
    since the send itself has succeeded.
    """
    size_bytes = _size(size_bytes)
    where = _resolved(file_path)
    if not conversation_id or size_bytes is None or where is None:
        return False
    if _current_size(where) != size_bytes:
        return False
    file_hash = _real_hash(file_hash)
    not_offered = file_hash is None and not transfer_id
    store = store or default_path()
    # Before the wait for the list: a new session may begin meanwhile, and this was sent before it.
    sent_at = datetime.now(timezone.utc).isoformat()
    try:
        with _LOCK:
            kept: List[Dict[str, Any]] = []
            entry: Optional[Dict[str, Any]] = None
            for e in _read(store):
                e_path = _resolved(e.get("file_path"))
                if e_path is None or _current_size(e_path) is None:
                    continue  # its file is gone: the entry can answer nothing
                if (entry is None and e.get("conversation_id") == conversation_id
                        and _same_path(e_path, where) and _size(e.get("size_bytes")) == size_bytes
                        and (_real_hash(e.get("hash")) == file_hash or not_offered or _is_bare(e))):
                    entry = e
                    continue
                kept.append(e)
            if entry is None:
                entry = {"conversation_id": conversation_id, "file_path": str(where),
                         "size_bytes": size_bytes, "hash": file_hash, "transfer_ids": []}
            entry["hash"] = file_hash or entry.get("hash")
            ids = [t for t in entry.get("transfer_ids") or [] if isinstance(t, str)]
            if isinstance(transfer_id, str) and transfer_id and transfer_id not in ids:
                ids.append(transfer_id)
            entry["transfer_ids"] = ids[-MAX_TRANSFER_IDS:]
            entry["sent_at"] = sent_at
            kept.append(entry)  # the newest last, so the cap drops the oldest
            _write(store, kept[-MAX_ENTRIES:])
        return True
    except OSError as exc:
        logger.warning("sent files: could not note %s for %s: %s",
                       where.name, conversation_id, exc)
        return False


def forget_sent_file(transfer_id: str, store: Optional[Path] = None) -> None:
    """Take back the note of one offer, for a file its sender cancelled.

    A peer can ask for a file this node noted (FILE_REQUEST); what the sender took
    back is not to be had that way. The entry stays, matching nothing once no offer is
    left: the message still offers to send the file again.
    """
    store = store or default_path()
    try:
        with _LOCK:
            entries = _read(store)
            kept = []
            for e in entries:
                ids = [t for t in e.get("transfer_ids") or [] if isinstance(t, str)]
                if transfer_id in ids:
                    ids.remove(transfer_id)
                    e = {**e, "transfer_ids": ids, "hash": e.get("hash") if ids else None}
                kept.append(e)
            if kept != entries:
                _write(store, kept)
    except OSError as exc:
        logger.warning("sent files: could not take back %s: %s", transfer_id, exc)


def forget_sent_files_of(conversation_id: str, store: Optional[Path] = None,
                         until: Optional[datetime] = None) -> None:
    """Drop the notes of a chat whose records are gone on both sides (a new session).
    What was sent after `until` belongs to the new one and stays.

    No record names those files any more, so none can come back and none can be asked
    for. The files themselves are not touched: they lie where their owner keeps them.
    """
    store = store or default_path()
    try:
        with _LOCK:
            entries = _read(store)
            kept = [e for e in entries if e.get("conversation_id") != conversation_id
                    or (until and _is_after(e.get("sent_at"), until))]
            if len(kept) != len(entries):
                _write(store, kept)
    except OSError as exc:
        logger.warning("sent files: could not drop those of %s: %s", conversation_id, exc)


def _is_after(sent_at: Any, moment: datetime) -> bool:
    """False too for a time that is missing or cannot be read; one without a zone is UTC."""
    try:
        sent = datetime.fromisoformat(sent_at)
    except (TypeError, ValueError):
        return False
    return (sent if sent.tzinfo else sent.replace(tzinfo=timezone.utc)) > moment


def _matches(entry: Dict[str, Any], attachment: Dict[str, Any]) -> bool:
    """Whether `entry` is the send `attachment` records, by the strongest field it has.

    The offer's transfer id when the attachment carries one (a one-to-one
    record carries it on both sides), else the SHA-256. Name and size alone
    match nothing. A size or a hash both sides have must agree as well.
    """
    want_size = _size(attachment.get("size_bytes"))
    if want_size is not None and want_size != _size(entry.get("size_bytes")):
        return False
    want_hash = _real_hash(attachment.get("hash"))
    have_hash = _real_hash(entry.get("hash"))
    if want_hash and have_hash and want_hash != have_hash:
        return False
    transfer_id = attachment.get("transfer_id")
    if isinstance(transfer_id, str) and transfer_id:
        return transfer_id in (entry.get("transfer_ids") or ())
    return bool(want_hash and have_hash)


def sent_file_path(conversation_id: Optional[str], attachment: Any,
                   store: Optional[Path] = None) -> Optional[Path]:
    """Where the file `attachment` records lies, when this node sent it in this chat.

    The path this node noted at send time (`remember_sent_file`), and only
    while a regular file is there with the size it was sent with. None for any
    other chat, any other file, or a file that is gone or changed size. The
    attachment's own `file_path` is not read.
    """
    if not conversation_id or not isinstance(attachment, dict):
        return None
    entry = _entry_of(conversation_id, attachment, store)
    return _resolved(entry["file_path"]) if entry else None


def sent_file_hash(conversation_id: Optional[str], attachment: Any,
                   store: Optional[Path] = None) -> Optional[str]:
    """The SHA-256 the file `attachment` records had when this node sent it, if it was taken.

    The sender's own one-to-one record carries none, and the file lies where its owner
    may write to it, so whoever serves it compares the bytes with this.
    """
    if not conversation_id or not isinstance(attachment, dict):
        return None
    entry = _entry_of(conversation_id, attachment, store)
    return _real_hash(entry.get("hash")) if entry else None


def _entry_of(conversation_id: str, attachment: Dict[str, Any],
              store: Optional[Path]) -> Optional[Dict[str, Any]]:
    """The newest entry of this file in this chat whose file is still there, by its size."""
    store = store or default_path()
    with _LOCK:
        entries = _read(store)
    for entry in reversed(entries):
        if entry.get("conversation_id") != conversation_id or not _matches(entry, attachment):
            continue
        where = _resolved(entry.get("file_path"))
        if where is not None and _current_size(where) == _size(entry.get("size_bytes")):
            return entry
    return None


def is_sent_file(conversation_id: Optional[str], attachment: Any,
                 store: Optional[Path] = None) -> bool:
    """Whether `attachment`'s `file_path` is the file this node sent in this chat."""
    if not isinstance(attachment, dict):
        return False
    where = sent_file_path(conversation_id, attachment, store)
    return _same_path(where, _resolved(attachment.get("file_path")))
