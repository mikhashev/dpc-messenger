"""The refusals this node has made, kept where only this node reads them.

A group record refused on arrival — its signature is wrong, the
`reject_unsigned` setting refuses a record with no signature this node can
check, arriving live or in a synced history, or a member relayed a post
whose author is not on the group's roster —
is dropped: it never enters `message_history`, is never exported and
never reaches an agent. Before this store the drop left one log line, and
nobody could later ask what came, from where, when and why. Now every such
refusal is also kept here as one row, and the open chat is told (`UI_EVENT`),
so the UI can show it as a red row in the conversation at the record's own
time.

The live file is `<dpc home>/state/rejected_records.json`, NOT beside the
conversations' `history.json`: an agent sandbox can read the conversation
folders, and none can read `state/`.

Nothing is deleted. When the live file holds more than `PER_NODE_CAP` rows
from one delivering node, or more than `TOTAL_CAP` rows in all, the rows with
the oldest `last_seen` move to `rejected_records.archive.jsonl` beside it —
created 0600 like the live file, for it holds the same refused texts —
appended FIRST, and only then is the live file rewritten, so a crash between
the two loses a duplicate at worst. The archive is never read, trimmed or
deleted at runtime. A row that went to the archive and arrives again later
starts a fresh live row; the archive keeps its earlier history.

A reset of the conversation moves rows too. When an approved New Session (or
any other reset) clears a chat's history, `archive_conversation` moves every
live row of that chat to the same archive, by the same order — appended
first, the live file rewritten after — and raises the chat's `archived` count
by the number moved, so the chat shows only the "N more refused records are in
the archive" line and no stale red rows. Nothing is deleted; a chat with no
live rows writes nothing.

Text is kept only where history is kept. A refusal is a security fact (who,
when, why, the hashes, the signer), not correspondence, and a one-to-one chat
whose `persist_history` is off keeps no messages on disk — so the keeper passes
`keep_text=False` for it and the row is stored without its text, marked
`text_kept: false` so the screen can say why the text is absent. A row of a
chat that keeps history carries `text_kept: true` (a row written before the
field existed has none, and reads as kept). Rows of a chat whose history is
off lose their text in the archive copy too, when a reset moves them
(`drop_text`). The identity of a refusal (`_identity_of`) never reads the
text, so a repeat with or without text is the same row.

The live file is a window, not a log, so its own header carries `archived`:
per conversation, how many of that chat's rows the caps have moved to the
archive. Without the count a forger who changed the content every time made
a new row every time, the older rows slid past the window, and nothing said
how many had left. The count is a convenience, not a promise: the archive
line is appended before the live file is rewritten, so a crash between the
two loses that step's increments while the rows themselves are safe in the
archive.

A keeper that cannot write, and a reader that cannot read, used to be one
log line each: the red rows stopped and nobody could tell the protection
was off. `note_failure` now holds the latest such failure for
`get_rejected_records` to carry to the chat (`store_error`), and the next
successful `record_many` write clears it.

A repeat of the same refusal — the same conversation, record id, reason,
delivering node and both content hashes (`_identity_of`) — is counted on the
row it already has, never appended again.

One reason is not an accusation. `conflict` names an arriving record whose
`id` this node already holds with a different content — its text, or its
`content_hash` when both copies carry one, for a re-signed record is a new
record and not an edit (ADR-042, open question 1). The held copy is kept
exactly as it is; the row's text is the arriving copy's, the one nobody
stored, so the two can be told apart on the screen. This node can see that the
copies differ and cannot know which side moved, so the word blames
nobody — it says the id now names two things.

`unnamed` is the reason of last resort: the record was refused, and this
build did not name why. The keepers read the reason as
`refused.get("reason") or "unnamed"`, so a refusal whose dict carries no
reason (a check answered by a bare refusal, a hand-edited row, a path added
without its word) is still kept — a refusal is never lost for want of a name.

`arrived` says which of the three paths kept the row: `"live"` (a GROUP_TEXT
this node checked itself), `"sync"` (a record a history merge or import
refused) or `"repair"` (the repair that folds a split conversation folder
found it on this disk; no node handed it over, and the row names none).

`key` is unique within the live file only. The archive can hold earlier rows
of the same `key` — a row that moved there and arrives again starts a fresh
live row — so a refusal's history is identified by `(key, first_seen)`,
never by `key` alone.

This module imports nothing from `dpc_client_core` itself: both
`conversation_monitor` and the group handler import it, and a cycle would
break every import.
"""

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from dpc_protocol.paths import dpc_home, resolve_module_home

logger = logging.getLogger(__name__)

REASONS = ("signer_mismatch", "content_hash_mismatch", "signature_check_failed",
           "invalid_signature", "unsigned", "unknown_preimage", "conflict",
           "not_a_member", "unnamed")
PER_NODE_CAP = 100
TOTAL_CAP = 1000
TEXT_LIMIT = 2000        # characters of the refused record's text that are kept
SIGNATURE_LIMIT = 1024   # the signature as it arrived, cut
FIELD_LIMIT = 512        # every other string field from the record, cut
FILE_NAME = "rejected_records.json"
ARCHIVE_NAME = "rejected_records.archive.jsonl"
UI_EVENT = "group_record_rejected"

_INITIAL_DPC_HOME = dpc_home()
DPC_HOME_DIR = _INITIAL_DPC_HOME

# How often the replace is tried when the platform refuses it (Windows: a
# reader holds the file open). The card lease's writer taught the recipe; this
# is a copy of the retry, not an import, so the store pulls no other module.
_REPLACE_TRIES = 5
# The live file is this node's alone (POSIX mode bits; ignored on Windows).
_LIVE_FILE_MODE = 0o600


def _dpc_home() -> Path:
    return resolve_module_home(DPC_HOME_DIR, _INITIAL_DPC_HOME)


def default_path() -> Path:
    """`<dpc home>/state/rejected_records.json`, the home honoured as elsewhere."""
    return _dpc_home() / "state" / FILE_NAME


def _fsync_directory(folder: Path) -> None:
    """fsync `folder` after a rename into it, on POSIX (Windows cannot open a
    directory for it). Best effort: a failure is logged, never raised."""
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError as exc:
        logger.debug("rejected: the folder %s could not be opened to fsync: %s", folder, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.debug("rejected: the folder %s could not be fsynced: %s", folder, exc)
    finally:
        os.close(fd)


def _write_live_file(path: Path, records: List[Dict[str, Any]],
                     archived: Optional[Dict[str, int]] = None) -> None:
    """Replace the live file in one step, so a reader sees the old rows or the
    new ones, never half of either.

    `archived` is the header's per-conversation count of the rows the caps
    moved to the archive, written with every live write — the live file is a
    window, and the header is the only place the size of what slid past it is
    kept (the archive itself is never read at runtime).

    A temp file in the same folder, then `os.replace`, retried a few times when
    Windows refuses because a reader holds the file. Raises whatever the
    platform raised after the last try — the caller logs it, and any rows
    already appended to the archive stay there. The same recipe as the card
    lease's writer (`card_lease_state.write_atomically`), copied rather than
    imported: the store must stand on its own.
    """
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"version": 1, "archived": archived or {}, "records": records},
                      ensure_ascii=False, indent=2)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                 _LIVE_FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    try:
        for attempt in range(_REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                _fsync_directory(path.parent)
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


#: The sanitizer's table: every surrogate code point to one U+FFFD each.
_SURROGATES_TO_FFFD = {code: "\ufffd" for code in range(0xD800, 0xE000)}


def _clean(text: str) -> str:
    """Each surrogate replaced with U+FFFD, everything else untouched.

    On the wire a lone surrogate is the JSON escape `\\ud800`, and
    `json.loads` turns it into a lone surrogate inside the Python str — which
    utf-8 cannot encode, so one escape in a refused record's text used to make
    the live-file write raise and the red row vanish: a forger dodged the store
    with it. A Python str holds an astral character (an emoji, \\U0001F600) as
    one code point of its own, so anything outside U+D800..U+DFFF is real text
    and survives byte for byte; any surrogate in a str is unpaired by
    construction, and each becomes one U+FFFD."""
    return text.translate(_SURROGATES_TO_FFFD)


def _cut(value: Any, limit: int) -> Optional[str]:
    """A field off a refused record as a bounded string: None stays None,
    anything else becomes its `str()`, surrogates sanitised (`_clean`), cut at
    `limit`. The id fields are kept exactly as they arrived up to the cut,
    never re-formatted."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return _clean(text)[:limit]


def _identity_of(conversation_id: str, record_id: Optional[str], reason: str,
                 transport_node_id: Optional[str], claimed_content_hash: Optional[str],
                 computed_content_hash: Optional[str]) -> list:
    """What makes two refusals the same one: the room, the record's id, the
    verdict, the node that handed it over and the two hashes (stated and
    recomputed). Everything else about a repeat only moves its counters."""
    return [conversation_id, record_id or "", reason, transport_node_id or "",
            claimed_content_hash or "", computed_content_hash or ""]


def _key_of(identity: list) -> str:
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]


#: The four counts a row carries; `_load` gives every loaded row all of them.
_COUNTERS = ("repeat_count", "live_count", "sync_count", "repair_count")


def _as_count(value: Any) -> int:
    """A row's counter as an int: a hand-edited file can hold anything, and one
    bad row must never cost a refusal — `int(value)` or 0."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class RejectedRecordStore:
    """One node's refused records: a live file of bounded rows and an archive
    beside it that only grows. Nothing is created on disk until the first
    record is kept."""

    def __init__(self, file_path, *, per_node_cap: int = PER_NODE_CAP,
                 total_cap: int = TOTAL_CAP, text_limit: int = TEXT_LIMIT):
        self.file_path = Path(file_path)
        self.per_node_cap = per_node_cap
        self.total_cap = total_cap
        self.text_limit = text_limit
        # One lock around every read-modify-write, the archive append included.
        self._lock = threading.RLock()
        self._records: Optional[List[Dict[str, Any]]] = None  # loaded on first use
        # The header's per-conversation archive counts, loaded beside the rows.
        self._archived: Optional[Dict[str, int]] = None

    # -- reading --

    def _load(self) -> List[Dict[str, Any]]:
        """The live rows, oldest `last_seen` first; a missing file is empty.

        A file that cannot be read or parsed is moved aside rather than
        overwritten: it holds refusals this node made, and losing them to a
        torn write is exactly the silence the store exists to end.

        Every loaded row leaves with its four counters: a hand-edited file can
        hold a row without them (or with something that is not a number), and
        a repeat of that row used to raise KeyError inside the caller's
        `except Exception` — one bad row cost a refusal.

        The header's `archived` counts are loaded beside the rows and just as
        forgiving: a file written before the header existed loads `{}`, a
        header that is not a mapping loads `{}` too, and a count that is not
        a number reads as `int(value)` or 0 — the row counters' own rule —
        for one hand-edited value must cost neither the rows nor the counts.
        """
        if self._records is not None:
            return self._records
        records: List[Dict[str, Any]] = []
        archived: Dict[str, int] = {}
        try:
            try:
                raw = self.file_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                self._archived = archived
                return records  # nothing kept yet: empty, and nothing to move aside
            data = json.loads(raw) if raw.strip() else {}
            rows = data.get("records") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise ValueError("the live file does not hold {version, records}")
            records = [row for row in rows if isinstance(row, dict) and row.get("key")]
            header = data.get("archived")
            if isinstance(header, dict):
                archived = {str(room): _as_count(count) for room, count in header.items()}
        except (OSError, ValueError) as exc:
            self._move_unreadable_aside(exc)
            records = []
            archived = {}
        for row in records:
            for name in _COUNTERS:
                row[name] = _as_count(row.get(name))
        records.sort(key=lambda row: str(row.get("last_seen", "")))
        self._records = records
        self._archived = archived
        return records

    def _move_unreadable_aside(self, exc: Exception) -> None:
        """Rename the unreadable live file in place, named with the moment, and
        say so: the rows are not lost, only out of the live list. A rename that
        itself fails is raised — overwriting the file silently is the one thing
        forbidden here."""
        logger.warning("The rejected-records file %s could not be read (%s); "
                       "it is moved aside and the store starts empty", self.file_path, exc)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        os.replace(self.file_path,
                   self.file_path.with_name(f"rejected_records.unreadable-{stamp}.json"))

    def for_conversation(self, conversation_id: str) -> List[Dict[str, Any]]:
        """The live rows of one conversation, as copies. The archive is never
        read at runtime; what moved there is history, not the red rows."""
        with self._lock:
            return [dict(row) for row in self._load()
                    if row.get("conversation_id") == conversation_id]

    def archived_count(self, conversation_id: str) -> int:
        """How many of this conversation's rows the caps have moved to the
        archive. The live file's own header says it — the window's note of the
        size of what slid past it — for the archive is never read at runtime.
        The count is a convenience (see the module docstring): a crash between
        the archive append and the live rewrite can leave it behind the truth."""
        with self._lock:
            self._load()
            return self._archived.get(conversation_id, 0)

    # -- writing --

    def _archive_path(self) -> Path:
        return self.file_path.with_name(ARCHIVE_NAME)

    def _append_archive(self, rows: List[Dict[str, Any]]) -> None:
        """The victims as JSON lines, appended in ONE open of the archive; the
        file is created 0600 like the live file, because it holds the same
        refused texts (a plain `open` would take the umask's mode). Flushed and
        fsynced before the handle closes: the live file is fsynced too, and
        after a power loss an archived line still in the OS cache while the
        live file no longer holds the row is a refusal lost by the move that
        was meant to keep it."""
        path = self._archive_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # O_BINARY where it exists: without it the Windows CRT turns the
        # newline into CRLF on the way out (`node_ledger.NodeLedger.append`
        # measured it; the live file's writer does the same).
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, _LIVE_FILE_MODE)
        with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _row_past_the_caps(self, records: List[Dict[str, Any]]) -> Optional[int]:
        """The INDEX of the row the caps move next, or None. The per-node cap
        first: while one delivering node holds more than its share, that
        node's oldest row goes. Then the total cap: the oldest row overall,
        across nodes. `None` as a transport id is a bucket of its own. An
        index, not the row: `list.remove` compares dicts by value, and the
        position is the only honest handle on a list that may hold a
        hand-edited look-alike."""
        counts: Dict[Any, int] = {}
        for row in records:
            bucket = row.get("transport_node_id")
            counts[bucket] = counts.get(bucket, 0) + 1
        for bucket, held in counts.items():
            if held > self.per_node_cap:
                # The list is kept sorted by `last_seen`, so the first row of
                # the bucket is that node's oldest.
                for index, row in enumerate(records):
                    if row.get("transport_node_id") == bucket:
                        return index
        if len(records) > self.total_cap:
            return 0
        return None

    #: The keyword arguments `record` takes — and the only keys a row of
    #: `record_many` may carry. Anything else is a caller's typo, and it is
    #: refused before anything is written, as `record`'s own binding always did.
    _ROW_KEYS = frozenset({
        "conversation_id", "reason", "arrived", "transport_node_id", "record_id",
        "claimed_content_hash", "computed_content_hash", "record_timestamp",
        "claimed_sender_node_id", "claimed_sender_name", "claimed_sender_type",
        "claimed_agent_owner", "signer_node_id", "signature", "preimage_version",
        "text", "keep_text", "now",
    })

    def record(
        self,
        *,
        conversation_id: str,
        reason: str,
        arrived: str,
        transport_node_id: Optional[str] = None,
        record_id: Optional[str] = None,
        claimed_content_hash: Optional[str] = None,
        computed_content_hash: Optional[str] = None,
        record_timestamp: Optional[str] = None,
        claimed_sender_node_id: Optional[str] = None,
        claimed_sender_name: Optional[str] = None,
        claimed_sender_type: Optional[str] = None,
        claimed_agent_owner: Optional[str] = None,
        signer_node_id: Optional[str] = None,
        signature: Optional[str] = None,
        preimage_version: Optional[str] = None,
        text: Optional[str] = None,
        keep_text: bool = True,
        now: Optional[Any] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """Keep one refusal, or count it on the row it already made.

        Returns `(entry, is_new)`. `arrived` is `"live"` (a GROUP_TEXT this
        node checked itself), `"sync"` (a record a history merge or import
        refused) or `"repair"` (the repair that folds a split conversation
        folder found the record on this disk). The reason `conflict` is not an
        accusation: the record's `id` was already held with a different
        content, the held copy is kept exactly as it is, and the row's `text`
        is the arriving copy's — the one nobody stored. The reason `unnamed`
        is the keeper's last resort: the record was refused, and this build
        did not name why. `now` is an injectable clock returning an aware UTC
        datetime. A `reason` outside `REASONS` or an `arrived` outside the
        three words raises `ValueError` before anything is written.
        `keep_text=False` stores the row without its text (the chat keeps no
        history, so the refused text is not kept either); the row says so with
        `text_kept: false`.
        """
        return self.record_many([dict(
            conversation_id=conversation_id,
            reason=reason,
            arrived=arrived,
            transport_node_id=transport_node_id,
            record_id=record_id,
            claimed_content_hash=claimed_content_hash,
            computed_content_hash=computed_content_hash,
            record_timestamp=record_timestamp,
            claimed_sender_node_id=claimed_sender_node_id,
            claimed_sender_name=claimed_sender_name,
            claimed_sender_type=claimed_sender_type,
            claimed_agent_owner=claimed_agent_owner,
            signer_node_id=signer_node_id,
            signature=signature,
            preimage_version=preimage_version,
            text=text,
            keep_text=keep_text,
            now=now,
        )])[0]

    def record_many(self, rows: Iterable[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], bool]]:
        """Keep a batch of refusals in ONE write of the live file.

        Every row is validated first — a `reason` outside `REASONS`, an
        `arrived` outside the three words or an unknown key raises (ValueError
        for the first two, TypeError for the third) before anything is
        written, so a bad batch costs nothing. Then, under the lock: one load,
        one upsert per row (a repeat inside the batch counts on the row the
        row before it made, exactly as N single records would), one sort, the
        caps run once with every victim appended to the archive in ONE open,
        and the live file written once. An empty batch writes nothing and
        creates nothing. Returns `[(entry, is_new), ...]` in the rows' order.
        """
        checked: List[Dict[str, Any]] = []
        for index, row in enumerate(rows):
            reason = row.get("reason")
            if reason not in REASONS:
                raise ValueError(f"row {index}: reason={reason!r} is not one of {REASONS}")
            arrived = row.get("arrived")
            if arrived not in ("live", "sync", "repair"):
                raise ValueError(
                    f"row {index}: arrived={arrived!r} is neither 'live', 'sync' nor 'repair'")
            unknown = set(row) - self._ROW_KEYS
            if unknown:
                raise TypeError(f"row {index}: unknown field(s) {sorted(unknown)}")
            checked.append(dict(row))
        if not checked:
            return []

        prepared = [self._prepared(row) for row in checked]
        results: List[Tuple[Dict[str, Any], bool]] = []
        with self._lock:
            records = self._load()
            for p in prepared:
                entry = next((row for row in records if row.get("key") == p["key"]), None)
                if entry is None:
                    entry = {
                        "key": p["key"],
                        "conversation_id": p["room"],
                        "record_id": p["entry_id"],
                        "reason": p["reason"],
                        "transport_node_id": p["transport_node_id"],
                        "claimed_sender_node_id": p["claimed_sender_node_id"],
                        "claimed_sender_name": p["claimed_sender_name"],
                        "claimed_sender_type": p["claimed_sender_type"],
                        "claimed_agent_owner": p["claimed_agent_owner"],
                        "signer_node_id": p["signer_node_id"],
                        "claimed_content_hash": p["claimed_content_hash"],
                        "computed_content_hash": p["computed_content_hash"],
                        "signature": p["signature"],
                        "preimage_version": p["preimage_version"],
                        "record_timestamp": p["record_timestamp"],
                        "first_seen": p["seen"],
                        "last_seen": p["seen"],
                        "repeat_count": 1,
                        "live_count": 1 if p["arrived"] == "live" else 0,
                        "sync_count": 1 if p["arrived"] == "sync" else 0,
                        "repair_count": 1 if p["arrived"] == "repair" else 0,
                        "text": p["kept_text"],
                        "text_truncated": len(p["raw_text"]) > len(p["kept_text"]),
                        "text_kept": p["text_kept"],
                    }
                    records.append(entry)
                    is_new = True
                else:
                    # A repeat: counted, never a second row, and the text and the
                    # first sighting are the ones the row was born with. The
                    # counters are read through `int(... or 0)`: a row loaded from
                    # a hand-edited file carries its four counters, but a store
                    # built before that normalization (or another process's older
                    # build) must not lose the refusal to a KeyError either.
                    entry["repeat_count"] = int(entry.get("repeat_count", 0) or 0) + 1
                    entry[f"{p['arrived']}_count"] = (
                        int(entry.get(f"{p['arrived']}_count", 0) or 0) + 1)
                    entry["last_seen"] = p["seen"]
                    is_new = False
                results.append((dict(entry), is_new))
            records.sort(key=lambda row: str(row.get("last_seen", "")))
            victims: List[Dict[str, Any]] = []
            while True:
                index = self._row_past_the_caps(records)
                if index is None:
                    break
                victims.append(records.pop(index))
            if victims:
                self._append_archive(victims)
                # Only after the lines are on disk: the header's counts are the
                # note of what the archive holds, and a failed append must not
                # count rows that never left the live list.
                for victim in victims:
                    room = victim.get("conversation_id")
                    self._archived[room] = int(self._archived.get(room, 0) or 0) + 1
            _write_live_file(self.file_path, records, self._archived)
            _note_recovery()
            return results

    def archive_conversation(self, conversation_id: str, *, drop_text: bool) -> int:
        """Move every live row of one conversation to the archive; how many.

        What a reset of the chat calls: the old red rows leave the window and
        the chat's `archived` count grows by the number moved. The order is the
        caps' own — the archive lines are appended first, then the live file is
        rewritten — so a crash between the two leaves a duplicate at worst. The
        in-memory rows change only after the rewrite succeeded, so a failed
        write leaves the live rows where they were. `drop_text` stores the
        archived copies without their text (the chat keeps no history). Rows of
        other conversations are untouched; with nothing to move nothing is
        written and nothing is created.
        """
        with self._lock:
            records = self._load()
            moving = [row for row in records if row.get("conversation_id") == conversation_id]
            if not moving:
                return 0
            stay = [row for row in records if row.get("conversation_id") != conversation_id]
            moved_at = datetime.now(timezone.utc).isoformat()
            copies = []
            for row in moving:
                copy = dict(row)
                if drop_text:
                    copy["text"] = ""
                    copy["text_truncated"] = False
                    copy["text_kept"] = False
                copy["archived_at"] = moved_at
                copy["archived_by"] = "reset"
                copies.append(copy)
            self._append_archive(copies)
            archived = dict(self._archived)
            archived[conversation_id] = int(archived.get(conversation_id, 0) or 0) + len(moving)
            _write_live_file(self.file_path, stay, archived)
            self._records = stay
            self._archived = archived
            _note_recovery()
            return len(moving)

    def _prepared(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """One validated row's derived values: its moment, its cut fields, its
        key, its kept text. Nothing here touches the file, so it runs before
        the lock."""
        moment = row["now"]() if row.get("now") is not None else datetime.now(timezone.utc)
        seen = moment.astimezone(timezone.utc).isoformat()
        text = row.get("text")
        text_kept = row.get("keep_text", True) is not False
        raw_text = ("" if text is None or not text_kept
                    else _clean(text if isinstance(text, str) else str(text)))
        return {
            "seen": seen,
            "reason": row["reason"],
            "arrived": row["arrived"],
            "room": _cut(row.get("conversation_id"), FIELD_LIMIT),
            "entry_id": _cut(row.get("record_id"), FIELD_LIMIT),
            "transport_node_id": _cut(row.get("transport_node_id"), FIELD_LIMIT),
            "claimed_sender_node_id": _cut(row.get("claimed_sender_node_id"), FIELD_LIMIT),
            "claimed_sender_name": _cut(row.get("claimed_sender_name"), FIELD_LIMIT),
            "claimed_sender_type": _cut(row.get("claimed_sender_type"), FIELD_LIMIT),
            "claimed_agent_owner": _cut(row.get("claimed_agent_owner"), FIELD_LIMIT),
            "signer_node_id": _cut(row.get("signer_node_id"), FIELD_LIMIT),
            "claimed_content_hash": _cut(row.get("claimed_content_hash"), FIELD_LIMIT),
            "computed_content_hash": _cut(row.get("computed_content_hash"), FIELD_LIMIT),
            "signature": _cut(row.get("signature"), SIGNATURE_LIMIT),
            "preimage_version": _cut(row.get("preimage_version"), FIELD_LIMIT),
            "record_timestamp": _cut(row.get("record_timestamp"), FIELD_LIMIT),
            "key": _key_of(_identity_of(
                _cut(row.get("conversation_id"), FIELD_LIMIT),
                _cut(row.get("record_id"), FIELD_LIMIT),
                row["reason"],
                _cut(row.get("transport_node_id"), FIELD_LIMIT),
                _cut(row.get("claimed_content_hash"), FIELD_LIMIT),
                _cut(row.get("computed_content_hash"), FIELD_LIMIT),
            )),
            "raw_text": raw_text,
            "text_kept": text_kept,
            "kept_text": raw_text[:self.text_limit],
        }


_store: Optional[RejectedRecordStore] = None
_store_home: Optional[Path] = None
# Guards the two globals above: two threads building the store at once would
# give two in-memory copies of one file, and one of their writes is lost.
_store_lock = threading.Lock()


def get_store() -> RejectedRecordStore:
    """The process-wide store, built on `default_path()` for the home in force.

    Rebuilt whenever the module home moved: the test suite re-points
    `DPC_HOME_DIR` per test, and two tests must never share a store.
    """
    global _store, _store_home
    home = _dpc_home()
    with _store_lock:
        if _store is None or _store_home != home:
            _store = RejectedRecordStore(default_path())
            _store_home = home
        return _store


def set_store(store: Optional[RejectedRecordStore]) -> None:
    """Install an explicit store (tests). None resets to build-on-next-use."""
    global _store, _store_home
    with _store_lock:
        _store = store
        _store_home = None if store is None else _dpc_home()


#: The latest store failure a keeper noted (`note_failure`): when the red rows
#: stop, this is the only thing that says why. A dict with the aware UTC
#: moment (`at`) and the exception's class name and message cut to 200
#: characters (`error`), or None while the store is thought healthy.
_last_failure: Optional[Dict[str, str]] = None


def note_failure(exc: Exception) -> None:
    """Hold the latest failure to read or write the store, for the keepers'
    `except` blocks: the refusal itself still stands, but the protection the
    store gives is off until a write succeeds again, and `last_failure` is
    how the chat learns that (`get_rejected_records` carries it as
    `store_error`). The exception's class name and message are kept as one
    string, sanitised (`_clean`, for a message may carry the surrogate that
    broke the write) and cut at 200 characters — a note, not a log."""
    global _last_failure
    _last_failure = {
        "at": datetime.now(timezone.utc).isoformat(),
        "error": _clean(f"{type(exc).__name__}: {exc}")[:200],
    }


def last_failure() -> Optional[Dict[str, str]]:
    """The failure `note_failure` holds, or None: `get_rejected_records`
    answers it beside the rows so the UI can say when they may be
    incomplete. Only a successful `record_many` write clears the slot — a
    read that works says nothing about whether the next write will."""
    return _last_failure


def _note_recovery() -> None:
    """Clear the failure slot: one live-file write has succeeded since the
    failure was noted, so the protection is back on."""
    global _last_failure
    _last_failure = None
