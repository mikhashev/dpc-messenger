"""
File Transfer Manager - Chunked P2P File Transfers

This module implements chunked file transfer functionality for D-PC Messenger.
Files are split into chunks, transferred with hash verification, and support
progress tracking and cancellation.

Architecture:
- Chunked transfer. The sender picks the chunk size per file, before the
  fingerprint, from the file's size, the connection tier and the rate measured
  to that peer (chunk_window.py; ADR-047 phase 0), and streams the chunks in
  windows on the connection's data lane, behind chat (send_lanes.py). The
  receiver writes each verified chunk at its offset (index * the offer's
  chunk_size) into a temporary file beside the final one, so its memory grows
  with the number of chunks, not with the file
- Per-chunk CRC32 (re-asked through FILE_CHUNK_RETRY), SHA256 of the whole file
  read back from disk at the end
- The author's signed `file_description` (ADR-047 phase 1, DPTP §4.4) rides the
  offer, relays and holders copy it byte for byte, and the receiver checks it
  (`offer_file_description`) and, at the end, binds the bytes to its hash and
  `chunks_hash` whatever `verify_hash` says
- A chunk that has not arrived is re-asked after a silence; after a bounded
  number of fruitless rounds the receiver gives up with `missing_chunks`
- A transfer under way outlives a lost connection: both sides keep it for
  TRANSFER_RECONNECT_WAIT_S, and once the peer is back the receiver asks for the
  first chunk it lacks and the sender goes on from there. A transfer that ends
  (cancel, restart, failure, a peer that stayed away) deletes its temporary file
  and starts over from the beginning next time
- Progress callbacks for UI updates
- Firewall-gated: node or group entry, else the direct-connection entry (ask by
  default: a proved key is not an acquaintance), else the user is asked
- An offer that waits for a person has a deadline on both sides (see
  OFFER_ANSWER_DEADLINE_S, UNANSWERED_UPLOAD_RELEASE_S)

Transfer Flow:
1. Sender: Compute hash, create FILE_OFFER
2. Receiver: Check firewall, prompt user, send FILE_ACCEPT
3. Sender: Send FILE_CHUNK messages (with progress)
4. Receiver: Write each chunk to the temporary file, verify hash, rename it onto
   a free name (a taken one gets `_N`; nothing on disk is replaced), send FILE_COMPLETE
5. Both: Update conversation history with attachment metadata

Features:
- No size limit in this module; the receiver's firewall may set one. The
  offer still carries one CRC per chunk, which grows with the file
- Direct TLS preferred for >100MB (fallback to WebRTC/relay for smaller)
- Per-peer storage: ~/.dpc/conversations/{peer_id}/files/
- Metadata references in conversation history (not full content)

Privacy:
- A sender no rule names is put to the user, a directly connected one included
  unless the owner set `file_transfer.proved_connection` to allow
- Optional per-peer size limits
- Optional MIME type restrictions
"""

import asyncio
import contextlib
import logging
import hashlib
import os
import re
import secrets
import base64
import time
import uuid
import zlib  # For CRC32 checksums
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Optional, Dict, Callable, List, Any, NamedTuple, Tuple, TYPE_CHECKING
from dataclasses import dataclass, field
from enum import Enum

from ..firewall import FILE_TRANSFER_PROVED_CONNECTION_DEFAULT, FILE_TRANSFER_PROVED_CONNECTION_KEY, is_blocked_by
from ..message_events import clean_reply_to
from ..p2p_manager import peer_proof
from ..send_lanes import DataWindowResult
from .chunk_window import (
    ChunkWindow, PeerLinkRates, choose_chunk_size, parse_chunk_delay_setting, parse_chunk_size_setting,
    MAX_CHUNKS_PER_OFFER, SMALL_FILE_CHUNK_BYTES, description_chunk_size,
)
from .transfer_speed import TransferSpeed
from ..sent_files import forget_sent_file, remember_sent_file
from ..sent_file_status import (
    DELIVERED, NOT_DELIVERED, PEER_DISCONNECTED_REASON, SENDING, WAITING, note_transfer,
)

if TYPE_CHECKING:
    from ..p2p_manager import P2PManager
    from ..firewall import ContextFirewall
    from ..settings import Settings

logger = logging.getLogger(__name__)

# Preparation progress reaches the UI over its local websocket. At disk speed a
# fixed byte interval emitted ~13 events a second on a 47 GB file and the socket
# died on its keepalive ping, so progress is limited by time, not by volume.
PREPARATION_PROGRESS_MIN_INTERVAL_S = 0.5

# One read of the file serves both digests; the block is a multiple of the chunk size.
HASH_READ_BLOCK_BYTES = 8 * 1024 * 1024
# How many such blocks are read ahead of the threads that hash them: this times the
# block is all the memory a hash takes, whatever the size of the file.
HASH_READ_AHEAD_BLOCKS = 4

_monotonic = time.monotonic  # Indirection so a test can drive the clock
_answer_sleep = asyncio.sleep  # Indirection so a test can hold the answer clocks
_reconnect_sleep = asyncio.sleep  # The same for the wait for a lost peer


def _discard_result(future) -> None:
    """Retrieve a finished future's outcome nobody waits for, so asyncio logs nothing."""
    if not future.cancelled():
        future.exception()

# Receiving. The sender streams chunks back to back, so a silence means the
# stream has ended or lost something, not that it is slow: 30 s of nothing is
# 64 KB at ~2 KB/s, slower than any relay we route through. A sender of this
# build keeps one chunk well inside it (chunk_window.py: at most 1 MiB until it
# has measured the link, then what the link moves in CHAT_WAIT_SLO_S).
RECEIVE_STALL_TIMEOUT_S = 30.0
# From this size on the sender first looks for a better interface to the peer (a cable
# beside Wi-Fi, P2PManager.move_to_better_interface): less than this is gone sooner.
BETTER_INTERFACE_MIN_BYTES = 4 * 1024 * 1024
# Indices re-asked per round: 64 chunks (4 MB at the default size) keeps one
# re-ask from flooding the sender, which answers each with its own file read.
RECEIVE_REASK_BATCH = 64
# Sending. Timed-out windows in a row that handed nothing to the transport
# before the upload ends with `send_error` (each waits at least
# chunk_window.DRAIN_TIMEOUT_FLOOR_S), and how long that FILE_CANCEL may wait
# on a connection that is not taking data.
SEND_STALL_WINDOWS = 3
SEND_CANCEL_TIMEOUT_S = 5.0
# How long both sides keep a transfer under way whose connection was lost. Long
# enough for a router restart or a laptop's short sleep; bounded, because it holds
# an upload slot here and a partial file there. A receiver of an older build
# gives up by itself after about 120 s.
TRANSFER_RECONNECT_WAIT_S = 600.0
# Once the peer is connected, how long the sender waits for its ask before it
# takes the download for gone (the receiver restarted). Two silences of an older
# receiver, which asks only after RECEIVE_STALL_TIMEOUT_S, and a margin.
REASK_WAIT_S = 75.0
# A receiver that has every chunk asks for none and reads the whole file back
# before it says FILE_COMPLETE: a slow disk's rate, added to the wait above.
RECEIVER_CHECK_BYTES_PER_S = 20_000_000
# How often a waiting side looks whether the peer is back.
RECONNECT_POLL_S = 1.0
# Connections in a row after which the receiver asked again for nothing further than
# before: a peer that only comes and goes must not keep a transfer, and its slot, for good.
MAX_FRUITLESS_ASKS = 10
# Rounds in a row with no new chunk before the receiver gives up. With the
# timeout above a chunk that is never sent ends the transfer within
# (rounds + 1) * timeout = 120 s of the last chunk that did arrive.
RECEIVE_STALL_ROUNDS = 3
# FILE_CANCEL reason for a receive that cannot be written to the local disk
# (disk full, permission). No word in DPTP §3.11 covered it: this one is new.
RECEIVE_ERROR_REASON = "receive_error"
# Ended transfers remembered for `file_transfer_state`, the oldest out first.
ENDED_TRANSFERS_KEPT = 500
# FILE_CANCEL reason for a group file offer this node already has under the
# same identity: received, still receiving, or sent it itself. The sender takes
# it as a quiet success. Mike's word, 2026-10-25.
ALREADY_RECEIVED_REASON = "already_received"
INVALID_BUNDLE_REASON = "invalid_bundle"
MAX_BUNDLE_ATTACHMENTS = 10
MAX_VL_DESCRIPTION_CHARS = 4000
MAX_VL_ERROR_CHARS = 300
VL_ERROR_CATEGORIES = frozenset({"card_busy", "no_vision_provider", "engine_refused", "empty", "failed"})


def sanitize_peer_vl_error(value: Any) -> Optional[str]:
    """Return `value` only when it is a known fixed VL error category; drop arbitrary strings."""
    if isinstance(value, str) and value in VL_ERROR_CATEGORIES:
        return value
    return None


def verified_vision_result(transfer: Any) -> Optional[Dict[str, Any]]:
    """The author's signed description of a received group image, or None.

    Only a description signed for this very file counts: its message id,
    author, hash and name must be those of the file's own verified
    `file_description`, and its signature must verify against that author's
    certificate. An unsigned `vision_result`, a relay's edit or a description
    moved from another image is never shown or handed to agents as the
    author's.
    """
    from ..signing import FILE_VERIFIED, VISION_DESCRIPTION_FIELDS, vision_description_verdict

    meta = getattr(transfer, "image_metadata", None) or {}
    signed = meta.get("vision_signed") if isinstance(meta, dict) else None
    fd = getattr(transfer, "file_description", None)
    if not (getattr(transfer, "group_id", None) and getattr(transfer, "file_verdict", None) == FILE_VERIFIED
            and isinstance(fd, dict) and isinstance(signed, dict)
            and all(key in signed for key in VISION_DESCRIPTION_FIELDS)):
        return None
    signed = {key: signed[key] for key in VISION_DESCRIPTION_FIELDS}
    verdict = vision_description_verdict(
        signed, transfer.group_id, message_id=fd.get("message_id"),
        sender_node_id=fd.get("sender_node_id"), hash=fd.get("hash"), filename=fd.get("filename"),
    )
    return signed if verdict == FILE_VERIFIED else None


def wire_file_sender(value: Any) -> Optional[Dict[str, Any]]:
    """A `file_sender` as it travels: exactly `signing.FILE_SENDER_FIELDS`, or None."""
    from ..signing import FILE_SENDER_FIELDS
    if not isinstance(value, dict) or any(key not in value for key in FILE_SENDER_FIELDS):
        return None
    return {key: value[key] for key in FILE_SENDER_FIELDS}


def verified_file_sender(transfer: Any) -> Optional[Dict[str, Any]]:
    """The signed `file_sender` of a received group file, or None.

    Only beside a verified description of the same file, and with the words the
    sender signed. An agent's file carries no image or voice metadata, whose own
    words the signature would not cover. Otherwise the file is
    shown under the node it came from, as before the field, until the author's
    own signed record arrives.
    """
    from ..signing import FILE_VERIFIED, file_sender_verdict

    signed = getattr(transfer, "file_sender", None)
    if not signed or not transfer.group_id or transfer.file_verdict != FILE_VERIFIED:
        return None
    if transfer.image_metadata or transfer.voice_metadata:
        return None
    verdict = file_sender_verdict(signed, transfer.group_id, transfer.file_description, transfer.text)
    if verdict == FILE_VERIFIED:
        return signed
    logger.warning("The agent named on %s is not taken (%s); it shows under its node",
                   transfer.filename, verdict)
    return None


def apply_received_vision(attachment: Dict[str, Any], transfer: Any) -> None:
    """Put on a received attachment what may be shown of its description: a verified signed
    description, or a known failure category; nothing a peer wrote unsigned."""
    signed = verified_vision_result(transfer)
    if signed:
        attachment["vision_analyzed"] = True
        attachment["vision_result"] = signed["vision_result"]
        attachment["vision_verified"] = True
        attachment["vision_signed"] = signed
        return
    meta = getattr(transfer, "image_metadata", None) or {}
    ve_code = sanitize_peer_vl_error(meta.get("vision_error")) if isinstance(meta, dict) else None
    if ve_code:
        attachment["vision_analyzed"] = False
        attachment["vision_error"] = ve_code


# FILE_CANCEL reason for an offer whose author-signed `file_description`
# (ADR-047 phase 1, specs/dptp_v1.md §4.4) does not hold: the signature fails
# (another signer, another chat, an altered field) or the offer's name, size,
# hash or MIME type is not the description's. Pending Mike as a name.
FILE_SIGNATURE_REJECTED_REASON = "file_signature_rejected"
# How many CERT_REQUESTs for file authors, and waits for their certificates, a
# node keeps at once (each also expires after the answer wait): the author id
# is the offer's to choose, so a peer naming made-up authors must not grow them.
CERTIFICATE_WAITS_MAX = 256
# How long, and for how many ids, a receiver remembers a FILE_CANCEL it sent. A
# sender that kept streaming (its loop had not seen the cancel yet) is answered
# once more with the same reason per window, not once per chunk.
CANCEL_MEMORY_S = 600.0
CANCEL_MEMORY_MAX = 256
# An identity field read off a peer's offer becomes a record id here: bounded.
_MAX_IDENTITY_CHARS = 128

# FILE_CANCEL reason for an offer nobody answered in time. The receiver sends it
# when its person did not answer within OFFER_ANSWER_DEADLINE_S; the sender sends
# it when it released an upload that got neither FILE_ACCEPT nor FILE_CANCEL
# within UNANSWERED_UPLOAD_RELEASE_S. Either way it means "the offer expired
# unanswered": not a refusal and not a failure. Mike's word, 2026-10-25.
NO_ANSWER_REASON = "no_answer"
# How long a receiver lets an offer wait for its person (the question "allow
# files from X?" and the accept button of an ordinary file alike) before it
# refuses on its own with NO_ANSWER_REASON. Not a setting: the sender's release
# below is derived from it. Mike's call, 2026-10-25.
OFFER_ANSWER_DEADLINE_S = 120.0
# How long a sender keeps an upload that has had neither FILE_ACCEPT nor
# FILE_CANCEL before it frees the slot by itself. Longer than the receiver's
# deadline by the transit time of its NO_ANSWER_REASON plus a margin, so a
# current receiver answers first; it exists for an older receiver that never
# sends the word, so that no peer can hold an upload slot for good.
UNANSWERED_UPLOAD_RELEASE_S = 180.0

# The receiver's answer to an offer. Explicit entries win in this order: the
# node entry, then the sender's first group that has an entry (allow or deny
# alike), then `file_transfer.proved_connection` when the sender is on a
# proved (direct TLS) connection; a sender none of these names, or whose
# proved_connection entry says "ask" (the default), is ASKed — the offer waits
# for the user instead of being refused. Mike's call, 2026-10-25.
FILE_TRANSFER_ALLOW = "allow"
FILE_TRANSFER_DENY = "deny"
FILE_TRANSFER_ASK = "ask"
FIREWALL_DENIED_TEXT = "File transfer not permitted by firewall rules"
# `denial_reason` of the FILE_CANCEL the sender gets when the user declines an
# offer that was put to them; the `reason` word stays the one the UI sends.
ASKED_OFFER_DECLINED_TEXT = "The receiver declined this file"
# FILE_CANCEL reason when the receiving user declines an offer (DPTP §3.11).
USER_REJECTED_REASON = "user_rejected"


class FileTransferDecision(NamedTuple):
    """`outcome` is FILE_TRANSFER_ALLOW / _DENY / _ASK — a word, never a truth value.

    `basis` names what decided: `node`, `group`, `proved_connection` (also for an
    ASK when that entry says "ask"), or `none` for an ASK no entry caused.
    `reason` is the sentence a FILE_CANCEL carries as `denial_reason`.
    """
    outcome: str
    reason: Optional[str]
    basis: str


class _ChunkCrcs:
    """The CRC32 of every `size` slice of a file fed block by block; a slice may span blocks."""

    def __init__(self, size: int):
        self._size = size
        self._running = 0
        self._filled = 0
        self._values: List[str] = []

    def feed(self, block: bytes) -> None:
        view = memoryview(block)
        pos = 0
        while pos < len(block):
            take = min(self._size - self._filled, len(block) - pos)
            self._running = zlib.crc32(view[pos:pos + take], self._running)
            self._filled += take
            pos += take
            if self._filled == self._size:
                self._close_slice()

    def _close_slice(self) -> None:
        self._values.append(f"{self._running & 0xffffffff:08x}")
        self._running = 0
        self._filled = 0

    def values(self) -> List[str]:
        """The list, the short last slice included. Called once, after the last block."""
        if self._filled:
            self._close_slice()
        return self._values


class _SliceDigests:
    """The SHA-256 of the SHA-256 digests of every `size` slice; a slice may span blocks."""

    def __init__(self, size: int):
        self._size = size
        self._digests = hashlib.sha256()
        self._slice = hashlib.sha256()
        self._filled = 0

    def feed(self, block: bytes) -> None:
        view = memoryview(block)
        pos = 0
        while pos < len(block):
            take = min(self._size - self._filled, len(block) - pos)
            self._slice.update(view[pos:pos + take])
            self._filled += take
            pos += take
            if self._filled == self._size:
                self._close_slice()

    def _close_slice(self) -> None:
        self._digests.update(self._slice.digest())
        self._slice = hashlib.sha256()
        self._filled = 0

    def hexdigest(self) -> str:
        """The short last slice included. Called once, after the last block."""
        if self._filled:
            self._close_slice()
        return self._digests.hexdigest()


def hash_file_in_one_pass(
    file_path: Path,
    chunk_size: int,
    with_sha256: bool = True,
    with_chunk_crcs: bool = True,
    on_progress: Optional[Callable[[int, int], None]] = None,
    min_interval_s: float = PREPARATION_PROGRESS_MIN_INTERVAL_S,
    description_chunk_size: Optional[int] = None,
):
    """
    Read the file once and produce the SHA-256 and the per-chunk CRC32 list.

    Returns ``(sha256_hex or None, [crc32 hex of each chunk_size slice])``. The
    values are the same as hashing the whole file and each ``chunk_size`` read
    separately: the CRC of a slice rolls across read blocks, and only the last
    slice may be short.

    A read is never larger than ``HASH_READ_BLOCK_BYTES``, whatever
    ``chunk_size`` or ``description_chunk_size`` says: at the end of a download
    both come from the peer's offer, and a block of the chunk size let a
    description naming 2^40 have a 4 GB file read into memory whole (found in
    review by a fresh subagent, 2026-11-20).

    With ``description_chunk_size`` the same read also yields the
    ``chunks_hash`` of a signed file description (ADR-047 phase 1): the SHA-256
    of the 32-byte SHA-256 digests of every ``description_chunk_size`` slice,
    in order, and the return value is the triple ``(sha256_hex or None, crcs,
    chunks_hash_hex)``. The per-chunk digest rolls across read blocks, so it
    holds for any wire ``chunk_size``, a pinned 65537 included, whose blocks
    do not line up with the description's slices. An empty file has no
    slices: its ``chunks_hash`` is the SHA-256 of nothing.

    A file longer than one block is hashed in up to three threads, one for each
    value (the SHA-256, the CRCs, the description's digests), while this one
    reads ahead by at most ``HASH_READ_AHEAD_BLOCKS``. On one thread a 28 GB
    file went at 860 MB/s from a disk that reads 3300 (2026-12-27).

    ``on_progress(bytes_done, total_bytes)`` is called at most once per
    ``min_interval_s`` of wall time, plus once at the end (100%); always from
    the calling thread, for blocks that every value has taken in.
    """
    chunk_size = int(chunk_size)
    if chunk_size < 1:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    # A whole number of chunks per read where a chunk fits in a block, so the
    # usual case slices without carrying a CRC over; never more than the block.
    block_size = (chunk_size * (HASH_READ_BLOCK_BYTES // chunk_size)
                  if chunk_size <= HASH_READ_BLOCK_BYTES else HASH_READ_BLOCK_BYTES)
    sha256 = hashlib.sha256() if with_sha256 else None
    crcs = _ChunkCrcs(chunk_size) if with_chunk_crcs else None
    digests = _SliceDigests(int(description_chunk_size)) if description_chunk_size else None
    # Each takes the blocks in file order, so the values are those of one thread.
    feeds = [feed for feed in (sha256 and sha256.update, crcs and crcs.feed,
                               digests and digests.feed) if feed]
    total_size = file_path.stat().st_size
    bytes_done = 0
    last_emit_at = _monotonic()
    last_emit_bytes = -1

    def block_done(size: int) -> None:
        nonlocal bytes_done, last_emit_at, last_emit_bytes
        bytes_done += size
        if on_progress is not None:
            now = _monotonic()
            if now - last_emit_at >= min_interval_s:
                on_progress(bytes_done, total_size)
                last_emit_at = now
                last_emit_bytes = bytes_done

    with open(file_path, 'rb') as f, contextlib.ExitStack() as threads:
        if total_size > block_size:
            # One thread per value: hashlib and zlib let go of the GIL for a block.
            workers = [threads.enter_context(ThreadPoolExecutor(1, "file-hash")) for _ in feeds]
            under_way: Deque[Tuple[int, List[Future]]] = deque()

            def finish_oldest() -> None:
                size, parts = under_way.popleft()
                for part in parts:
                    part.result()
                block_done(size)

            while block := f.read(block_size):
                under_way.append((len(block), [worker.submit(feed, block)
                                               for worker, feed in zip(workers, feeds)]))
                del block  # the workers hold it; it is freed when the last one has read it
                if len(under_way) >= HASH_READ_AHEAD_BLOCKS:
                    finish_oldest()
            while under_way:
                finish_oldest()
        else:
            while block := f.read(block_size):
                for feed in feeds:
                    feed(block)
                block_done(len(block))

    if on_progress is not None and last_emit_bytes != bytes_done:
        on_progress(bytes_done, total_size)  # final 100% event

    file_hash = sha256.hexdigest() if sha256 is not None else None
    chunk_hashes = crcs.values() if crcs is not None else []
    if digests is None:
        return file_hash, chunk_hashes
    return file_hash, chunk_hashes, digests.hexdigest()


class TransferStatus(Enum):
    """File transfer status states."""
    PENDING = "pending"
    TRANSFERRING = "transferring"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Enough for any folder a person keeps; a bound so a folder that answers "taken"
# to every name (a filesystem that refuses the create) ends in an error, not a hang.
FREE_NAME_ATTEMPTS = 10_000

_WINDOWS_FORBIDDEN_IN_NAME = re.compile(r'[<>"|?*\x00-\x1f]')


def claim_free_name(directory: Path, name: str) -> Path:
    """Create an empty file named `name` in `directory`, or `<stem>_N<suffix>` when taken.

    Returns the path created. The claim is the exclusive create itself
    (`open(..., "xb")`, O_CREAT | O_EXCL), never a comparison of names: on a
    case-insensitive volume (NTFS, APFS by default) `Song.mp3` takes `song.mp3`,
    macOS may store a name in another Unicode normalisation, and Windows drops a
    trailing dot, so only the filesystem can say that two names are one file.
    A directory of that name answers PermissionError on Windows and
    FileExistsError on POSIX; both mean taken. The handle is closed before
    returning, because Windows refuses to replace or delete an open file: the
    caller writes into the claimed file or moves another onto it with
    `os.replace`, which on every platform replaces a closed file atomically.
    """
    stem, suffix = Path(name).stem, Path(name).suffix
    for counter in range(FREE_NAME_ATTEMPTS):
        target = directory / (name if counter == 0 else f"{stem}_{counter}{suffix}")
        try:
            open(target, "xb").close()
        except FileExistsError:
            continue
        except PermissionError:
            if os.path.lexists(target):
                continue  # a directory of that name on Windows
            raise
        return target
    raise FileExistsError(f"no free name for {name!r} in {directory} after {FREE_NAME_ATTEMPTS} tries")


def group_file_ui_key(group_id: str, filename: str) -> str:
    """Dedup key shared by the group send paths and FileCompleteHandler.

    The sender seeds it on send; the handler checks it on every FILE_COMPLETE
    echo. `filename` is the on-disk name (what `transfer.filename` carries).
    """
    return f"group_file_ui:{group_id}:{filename}"


def group_file_keys(group_id: str, message_id: Optional[str],
                    file_hash: Optional[str],
                    bundle_message_id: Optional[str] = None,
                    attachment_index: Optional[int] = None) -> Tuple[Optional[str], Optional[str]]:
    """The identity of one group file, as `(by message_id, by hash)`.

    A group file keeps the author's `message_id` across every relay, as a
    GROUP_TEXT does; it is how a member knows a copy it is offered is one it
    already has. When several files travel in one message (`bundle_message_id`),
    their key includes `attachment_index` so attachments 1..N do not collide as
    `already_received`. An offer from a peer that predates the field carries none,
    and then the group and the file's hash stand in.
    """
    if bundle_message_id and attachment_index is not None:
        by_id = f"group_file:{group_id}:{bundle_message_id}:{attachment_index}"
    else:
        by_id = f"group_file:{group_id}:{message_id}" if message_id else None
    by_hash = (f"group_file_hash:{group_id}:{file_hash}"
               if file_hash and file_hash != "none" else None)
    return by_id, by_hash


def wire_file_description(value: Any) -> Optional[Dict[str, Any]]:
    """A `file_description` as it travels: exactly `signing.FILE_DESCRIPTION_FIELDS`, in order.

    None when `value` is not a dict carrying all of them. What a hop added
    beside the signed fields is dropped, so a relay or a holder re-serves the
    author's description byte for byte and nothing unsigned rides along.
    """
    from ..signing import FILE_DESCRIPTION_FIELDS
    if not isinstance(value, dict) or any(key not in value for key in FILE_DESCRIPTION_FIELDS):
        return None
    return {key: value[key] for key in FILE_DESCRIPTION_FIELDS}


def description_offer_mismatch(desc: Dict[str, Any], payload: Dict[str, Any]) -> Optional[str]:
    """Why an offer is not the file its description describes, or None.

    The name, size, content hash and MIME type the receiver acts on are the
    offer's, so each must be the signed one; a group offer's `message_id` and
    `sender_node_id` too, since the receiver files the copy under them.
    """
    for key in ("filename", "size_bytes", "hash", "mime_type"):
        if payload.get(key) != desc.get(key):
            return f"offer {key} {str(payload.get(key))[:80]!r}, described {str(desc.get(key))[:80]!r}"
    if payload.get("group_id"):
        for key in ("message_id", "sender_node_id"):
            if payload.get(key) != desc.get(key):
                return f"offer {key} {str(payload.get(key))[:40]!r}, described {str(desc.get(key))[:40]!r}"
    return None


def offer_identity_field(value: Any) -> Optional[str]:
    """A peer's `message_id` / `sender_node_id`, or None when it is not a usable one."""
    if isinstance(value, str) and value and len(value) <= _MAX_IDENTITY_CHARS:
        return value
    return None


def saves_screenshots_to_disk(firewall) -> bool:
    """The owner's `image_transfer.save_screenshots_to_disk`; true when unset.

    Off, a screenshot is kept on neither side: the receiver never writes it and
    the sender deletes its copy once no upload needs it. The chat then shows the
    thumbnail the record carries, so no record may point at the deleted file.
    """
    rules = getattr(firewall, "rules", None) or {}
    return bool(rules.get("image_transfer", {}).get("save_screenshots_to_disk", True))


@dataclass
class FileTransfer:
    """
    Represents an active file transfer session.

    Attributes:
        transfer_id: Unique transfer identifier
        filename: Original filename
        size_bytes: Total file size in bytes
        hash: SHA256 hash of complete file
        mime_type: MIME type of file
        chunk_size: Size of each chunk in bytes
        node_id: Peer node ID (sender or receiver)
        direction: 'upload' or 'download'
        status: Current transfer status
        chunks_received: Set of received chunk indices
        total_chunks: Total number of chunks
        file_path: Path to file being sent (for uploads)
        progress_callback: Optional callback for progress updates
        chunk_hashes: List of CRC32 hashes for each chunk (v0.11.1)
        chunks_failed: Set of chunk indices that failed verification (v0.11.1)
        retry_count: Dict mapping chunk index to retry attempt count (v0.11.1)
        max_retries: Maximum retry attempts per chunk (default: 3)
        image_metadata: Optional dict with image metadata (dimensions, thumbnail, etc.) for v0.12.0+
        voice_metadata: Optional dict with voice metadata (duration, sample_rate, codec, etc.) for v0.13.0+

    A download holds no file bytes: each chunk goes to `receive_path` at
    index * chunk_size (the offer's chunk_size) and only its index is kept.
    """
    transfer_id: str
    filename: str
    size_bytes: int
    hash: str
    mime_type: str
    chunk_size: int
    node_id: str
    direction: str  # 'upload' or 'download'
    status: TransferStatus
    chunks_received: set
    total_chunks: int
    file_path: Optional[Path] = None
    progress_callback: Optional[Callable[[str, int, int], None]] = None
    chunk_hashes: Optional[list] = None  # CRC32 hashes for integrity
    chunks_failed: Optional[set] = None  # Failed chunk indices
    retry_count: Optional[dict] = None   # Chunk index -> retry count
    max_retries: int = 3                 # Max retries per chunk
    image_metadata: Optional[dict] = None  # Image metadata (dimensions, thumbnail, etc.) v0.12.0+
    voice_metadata: Optional[dict] = None  # Voice metadata (duration, sample_rate, codec) v0.13.0+
    # The words the sender wrote with a plain file, one message with it (the
    # offer's `text`). An image carries its caption in image_metadata["text"].
    text: Optional[str] = None
    # The record the file's message answers, as on GROUP_TEXT: a pointer, unsigned
    reply_to_message_id: Optional[str] = None
    group_id: Optional[str] = None  # Group ID for group file transfers (v0.19.0+)
    # A group file's identity, the GROUP_TEXT words: the member who wrote it and
    # its id there. Every relay carries both unchanged. On a download they are
    # the offer's claim, unsigned, and never decide who the file is credited to.
    sender_node_id: Optional[str] = None
    message_id: Optional[str] = None
    # Multi-attachment bundle identity: shared message_id + position across N attachments
    # in one message (for both group and P2P 1:1 transfers).
    bundle_message_id: Optional[str] = None
    attachment_index: Optional[int] = None
    attachment_count: Optional[int] = None
    # The files of the message this offer belongs to, as the sender listed them
    # (`attachment_list`, DPTP 1.23): what the receiver's one question shows.
    attachment_list: Optional[List[Dict[str, Any]]] = None
    # An upload that passes on a group file this node received, never on the wire:
    # its completion is nobody's message here.
    group_relay: bool = False
    # The FILE_REQUEST this transfer answers (managers/file_request.py): on an
    # upload the holder's, on a download the requester's own. Such a transfer
    # completes a record both sides already have, so neither side adds one, and
    # the requester neither asks its user nor relays the file on.
    request_id: Optional[str] = None
    # A download that answers a FILE_REQUEST for a record with a content hash:
    # that hash. The received bytes must hash to it, whatever the offer
    # declared and whatever `verify_hash` says (managers/file_request.py).
    requested_hash: Optional[str] = None
    # A download whose sender no rule names (FILE_TRANSFER_ASK), until the user
    # answers "allow files from X?"; a decline meanwhile tells the sender why.
    awaiting_permission: bool = False
    # A download that is taken without a question once its sender is allowed: a voice
    # message, a screenshot, a group file, a requested file. Not an ordinary one-to-one file.
    taken_when_allowed: bool = False
    # ADR-047 phase 1: the author's signed description of the file
    # (`wire_file_description`). On an upload the one the offer carries, which a
    # relay or holder re-serves unchanged; on a download the offer's, with this
    # node's verdict on it (signing.FILE_VERIFIED / _UNVERIFIED / _REJECTED;
    # None when the offer carried none, a legacy offer).
    file_description: Optional[Dict[str, Any]] = None
    file_verdict: Optional[str] = None
    # The agent a group file is from, signed by its node (`wire_file_sender`, DPTP
    # 1.28). On a download as the offer brought it: read it by `verified_file_sender`.
    file_sender: Optional[Dict[str, Any]] = None

    # Whether the file stays on disk. A download decides it at the first chunk
    # (a screenshot with save_screenshots_to_disk off is verified chunk by chunk
    # and never written); an upload at the offer (False: the sender's copy is
    # deleted once no upload of it needs it).
    save_to_disk: Optional[bool] = None
    # Receive side only. Decided at the first chunk: where the file goes.
    destination: Optional[Path] = None
    receive_path: Optional[Path] = None  # the temporary file, renamed to `destination` at the end
    receive_file: Any = field(default=None, repr=False, compare=False)  # open handle on receive_path
    quiet_since: float = 0.0             # monotonic time of the last chunk or re-ask
    stall_rounds: int = 0                # re-ask rounds in a row without a new chunk
    reasked: set = field(default_factory=set)  # indices of the current re-ask batch still owed
    stall_watch: Any = field(default=None, repr=False, compare=False)  # asyncio.Task
    finalizing: bool = False
    # The clock of an offer nobody has answered yet: on a download the receiver's
    # deadline (OFFER_ANSWER_DEADLINE_S), on an upload the sender's release
    # (UNANSWERED_UPLOAD_RELEASE_S). Stopped by the answer or by leaving the table.
    answer_timer: Any = field(default=None, repr=False, compare=False)  # asyncio.Task
    answer_by: float = 0.0  # `_monotonic` time that clock runs out
    # The event that put a waiting offer to the person, kept so a reloaded UI can
    # be given its open questions again (`open_file_offers`).
    offer_event: Optional[Dict[str, Any]] = field(default=None, repr=False, compare=False)
    # Why the transfer ended: the FILE_CANCEL word and the receiver's sentence.
    # Set by whoever ends it, read when it leaves the table (`_note_upload_ended`).
    end_reason: Optional[str] = None
    end_denial_reason: Optional[str] = None
    # Whether this node's own message shows this upload's status, so that the UI
    # needs no line of its own about how it ended.
    status_noted: bool = False
    # Bytes moved, speed and progress-event cadence; from the first chunk, either direction.
    speed: Optional[TransferSpeed] = field(default=None, repr=False, compare=False)
    # Upload side only: the chunks in flight per window (chunk_window.py), and
    # the lock that sends re-asked chunks one at a time instead of reading a
    # whole re-ask batch into memory at once.
    window: Optional[ChunkWindow] = field(default=None, repr=False, compare=False)
    resend_lock: Any = field(default=None, repr=False, compare=False)
    # The connection the chunks go over. Another one in its place means that what
    # was on the way over it may be lost.
    link: Any = field(default=None, repr=False, compare=False)
    # Upload: the chunk loop that runs now (None: none does), the first chunk it has
    # not handed over yet, and the wait for a lost peer to come back and ask.
    stream: Any = field(default=None, repr=False, compare=False)
    unsent_from: Optional[int] = None
    reconnect_wait: Any = field(default=None, repr=False, compare=False)  # asyncio.Task
    # Download: `_monotonic` time the peer was lost, None while it is connected.
    peer_lost_at: Optional[float] = None
    # How far it was at the last ask after a lost connection (upload: the chunk asked
    # for; download: the chunks received), and how many asks in a row found it no further.
    asked_at: int = -1
    fruitless_asks: int = 0
    # Upload cancelled by this node's owner: the file is not to be had by asking either.
    withdrawn: bool = False

    def asks_in_vain(self, reached: int) -> bool:
        """Count an ask after a lost connection; True once MAX_FRUITLESS_ASKS brought nothing."""
        self.fruitless_asks = 0 if reached > self.asked_at else self.fruitless_asks + 1
        self.asked_at = max(self.asked_at, reached)
        return self.fruitless_asks >= MAX_FRUITLESS_ASKS


class _TransferTable(dict):
    """`active_transfers`: leaving it, by any path, releases what a receive holds.

    A transfer is dropped from the table in several places, some outside this
    module (the peer-disconnect cleanup in service.py deletes the entry
    directly). Each of them must close the temporary file, delete it and stop
    the stall watch, so the table does it on removal rather than each caller.
    """

    def __init__(self, on_remove: Callable[[Any], None]):
        super().__init__()
        self._on_remove = on_remove

    def __setitem__(self, key, value):
        old = self.get(key)
        super().__setitem__(key, value)
        if old is not None and old is not value:
            self._on_remove(old)

    def __delitem__(self, key):
        old = self[key]
        super().__delitem__(key)
        self._on_remove(old)

    def pop(self, key, *default):
        if key in self:
            old = super().pop(key)
            self._on_remove(old)
            return old
        return super().pop(key, *default)

    def popitem(self):
        key, old = super().popitem()
        self._on_remove(old)
        return key, old

    def clear(self):
        olds = list(self.values())
        super().clear()
        for old in olds:
            self._on_remove(old)


# `reason` of a fan-out's `not_offered` row. The cap's word is the setting's own
# name; every other refusal to make the offer is `send_error`, FILE_CANCEL's word
# for a send that failed, with the exception's text in `detail`.
NOT_OFFERED_UPLOAD_LIMIT = "max_concurrent_transfers"
NOT_OFFERED_SEND_ERROR = "send_error"
UPLOAD_LIMIT_SETTING = "[file_transfer] max_concurrent_transfers"
# How many open uploads the sentence names before it says "and N more".
_UPLOAD_LIMIT_SENTENCE_LISTS = 6
_UPLOAD_STATUS_WORDS = {
    TransferStatus.PENDING.value: "waiting for an answer",
    TransferStatus.TRANSFERRING.value: "sending",
}


def upload_limit_sentence(limit: int, open_uploads: List[Dict[str, Any]]) -> str:
    """The one sentence a sender is told when `send_file` finds every upload slot taken.

    The 1:1 senders get it as the error's text; a group fan-out puts it in the
    result's `upload_limit`, so both screens say the same thing. `open_uploads`
    are the rows `FileTransferManager.open_uploads` returns.
    """
    shown = [
        f"{u['filename']} to {u.get('name') or u['node_id']} "
        f"({_UPLOAD_STATUS_WORDS.get(u['status'], u['status'])})"
        for u in open_uploads[:_UPLOAD_LIMIT_SENTENCE_LISTS]
    ]
    more = len(open_uploads) - len(shown)
    if more > 0:
        shown.append(f"and {more} more")
    return (
        f"Upload limit reached: {len(open_uploads)} uploads are open and the limit is {limit} "
        f"({UPLOAD_LIMIT_SETTING} in config.ini, read at start). "
        f"Open now: {'; '.join(shown)}. "
        "Each stays open until its receiver answers and the transfer ends."
    )


class MaxConcurrentTransfersExceeded(RuntimeError):
    """`send_file` found as many open uploads as `max_concurrent_transfers` allows.

    A `RuntimeError`, as it was before it had a type, so a caller that catches
    that keeps working. `str()` is `upload_limit_sentence`; `limit` and
    `open_uploads` are what it was built from, taken at the moment of the refusal.
    """

    def __init__(self, limit: int, open_uploads: List[Dict[str, Any]]):
        self.limit = limit
        self.open_uploads = open_uploads
        super().__init__(upload_limit_sentence(limit, open_uploads))


class NotOfferedReport:
    """The members of a group fan-out that were not offered the file, and why.

    A fan-out visits the members connected to this node; one that fails is
    recorded here with `record`, and `fields` is what goes into the result next
    to `transfer_ids`. Nothing is added when everyone was offered, so a send
    that went through looks as it always did.
    """

    def __init__(self, label: Callable[[str], Optional[str]] = lambda node_id: None):
        self._label = label
        self.rows: List[Dict[str, Any]] = []
        self._cap: Optional[MaxConcurrentTransfersExceeded] = None

    def record(self, node_id: str, error: BaseException) -> None:
        row: Dict[str, Any] = {"node_id": node_id, "name": self._label(node_id)}
        if isinstance(error, MaxConcurrentTransfersExceeded):
            row["reason"] = NOT_OFFERED_UPLOAD_LIMIT
            self._cap = error  # the last one saw the fullest table
        else:
            row["reason"] = NOT_OFFERED_SEND_ERROR
            row["detail"] = str(error) or type(error).__name__
        self.rows.append(row)

    def fields(self) -> Dict[str, Any]:
        if not self.rows:
            return {}
        out: Dict[str, Any] = {"not_offered": self.rows}
        if self._cap is not None:
            out["upload_limit"] = {
                "limit": self._cap.limit,
                "open_uploads": self._cap.open_uploads,
                "sentence": str(self._cap),
            }
        return out


def _end_word(transfer: FileTransfer) -> str:
    """The `status` of a `file_transfer_cancelled` event, the word `get_file_transfer` answers."""
    return (TransferStatus.FAILED if transfer.status == TransferStatus.FAILED
            else TransferStatus.CANCELLED).value


class FileTransferManager:
    """
    Manages P2P file transfers with chunking, hash verification, and progress tracking.

    Client Mode:
    - send_file() - initiate file transfer to peer
    - cancel_transfer() - cancel active transfer

    Server Mode (receiving):
    - handle_file_offer() - process incoming FILE_OFFER
    - handle_file_chunk() - receive and reassemble chunks
    - handle_file_complete() - verify hash and finalize

    Attributes:
        p2p_manager: P2P manager for sending messages
        firewall: Firewall for permission checks
        settings: Settings for configuration
        active_transfers: Dict of active transfer sessions
        chunk_size: The owner's fixed chunk size when `chunk_size_pinned`, else 64 KiB
            (the hash helpers' default unit); a file's own size is `chunk_size_for`
        chunk_size_pinned: The owner's `[file_transfer] chunk_size`, or None (adaptive)
        chunk_delay: Pause after each window of chunks in seconds (default: 0)
        background_threshold_mb: Threshold for background transfers
        direct_tls_threshold_mb: Threshold for direct TLS requirement
        max_concurrent_transfers: Maximum concurrent transfers
        storage_path: Base path for file storage

    Example:
        >>> # Send file
        >>> transfer_id = await manager.send_file(
        ...     node_id="dpc-node-alice-123",
        ...     file_path=Path("/path/to/file.pdf"),
        ...     progress_callback=lambda id, current, total: print(f"{current}/{total}")
        ... )
        >>>
        >>> # Receive file (automatic via message handlers)
        >>> # User prompted when FILE_OFFER received
    """

    def __init__(
        self,
        p2p_manager: "P2PManager",
        firewall: "ContextFirewall",
        settings: "Settings",
        local_api=None,
        storage_base_path: Optional[Path] = None,
        service=None
    ):
        """
        Initialize file transfer manager.

        Args:
            p2p_manager: P2P manager for sending messages
            firewall: Firewall for permission checks
            settings: Settings for configuration
            local_api: LocalApiServer for broadcasting events to UI (optional)
            storage_base_path: Base path for file storage (default: ~/.dpc)
            service: CoreService instance for accessing peer_metadata (optional)
        """
        self.p2p_manager = p2p_manager
        self.firewall = firewall
        self.settings = settings
        self.local_api = local_api
        self.service = service

        # Active transfers: transfer_id -> FileTransfer
        self.active_transfers: Dict[str, FileTransfer] = _TransferTable(self._release_transfer)
        # Files an upload is reading or a fan-out is about to offer: path -> holders.
        # A screenshot that is not kept is deleted only when nothing holds it.
        self._files_in_use: Dict[Path, int] = {}
        # Group files this node sent or received, by `group_file_keys`, in the
        # order seen (a dict, so the oldest half can go). Memory only: after a
        # restart a copy may be taken again, and its record still lands once.
        self._group_files_held: Dict[str, None] = {}
        self._cancels_sent: Dict[str, tuple] = {}  # transfer_id -> (when, reason)
        # How each ended transfer ended, transfer_id -> its last state. Memory only.
        self._ended_transfers: Dict[str, Dict[str, Any]] = {}
        # ADR-047 phase 1: CERT_REQUESTs sent for a file description's author,
        # (author, hop) -> when, and the waits for a certificate to arrive.
        # Both expire after the answer wait and hold at most
        # CERTIFICATE_WAITS_MAX entries: an author id is the offer's to choose.
        self._certificates_asked: Dict[tuple, float] = {}
        self._certificate_arrivals: Dict[str, Tuple[asyncio.Event, float]] = {}
        self._stray_chunk_ids: Dict[str, float] = {}  # transfer_id -> when first met
        # FILE_COMPLETEs this node sent, transfer_id -> (when, node, connection,
        # payload): one that went into a dying connection is sent again on the next.
        self._completes_sent: Dict[str, tuple] = {}
        # What this run still owes a word on: (conversation, message, attachment
        # index, node). See sent_file_status.py.
        self.open_sent_files: set = set()
        # Where each file of this run's one-to-one messages lies, by the same key
        # without the node: "Send again" reads one that was never offered from here
        # (`sent_files` knows the offered ones, over a restart too).
        self.sent_from: Dict[Tuple[str, str, int], Path] = {}
        self.background_tasks: set = set()  # held so a task is not collected while it runs
        # The person's answers to the files of a message, for the offers still to come.
        from .offer_answers import OfferAnswers
        self.offer_answers = OfferAnswers()
        self._bundle_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
        # FILE_REQUEST, both sides: files this node asked its peers for, and the
        # answers it gives when asked.
        from .file_request import FileRequests
        self.file_requests = FileRequests(self)

        # Configuration (from settings). chunk_size: `auto` (and the legacy
        # 65536 every older config.ini carries) is adaptive; another size is
        # the owner's, used for every file (chunk_window.parse_chunk_size_setting).
        self.chunk_size_pinned = parse_chunk_size_setting(settings.get("file_transfer", "chunk_size", "auto"))
        self.chunk_size = self.chunk_size_pinned or SMALL_FILE_CHUNK_BYTES
        # A pause after each window; 0 (the default since 2026-11-19) is none.
        # The old 1 ms default became ~15.6 ms per chunk on Windows' timer.
        # The legacy 0.001 every older config.ini carries reads as 0, like chunk_size's 65536.
        self.chunk_delay = parse_chunk_delay_setting(settings.get("file_transfer", "chunk_delay", "0"))
        # The rate last measured to each peer, for the next file's chunk size.
        self.link_rates = PeerLinkRates()
        self.background_threshold_mb = int(settings.get("file_transfer", "background_threshold_mb", "50"))
        self.direct_tls_threshold_mb = int(settings.get("file_transfer", "direct_tls_only_threshold_mb", "100"))
        self.max_concurrent_transfers = int(settings.get("file_transfer", "max_concurrent_transfers", "3"))
        self.verify_hash = settings.get("file_transfer", "verify_hash", "true").lower() in ("true", "1", "yes")

        # Storage path: ~/.dpc/conversations/{peer_id}/files/
        if storage_base_path is None:
            from dpc_protocol.paths import dpc_home
            storage_base_path = dpc_home()
        self.storage_base_path = storage_base_path / "conversations"
        self.storage_base_path.mkdir(parents=True, exist_ok=True)

        logger.info(
            f"FileTransferManager initialized (chunk_size="
            f"{self.chunk_size_pinned if self.chunk_size_pinned else 'adaptive'}, "
            f"chunk_delay={self.chunk_delay}s, max_concurrent={self.max_concurrent_transfers})"
        )

    def _connection_type(self, node_id: str) -> Optional[str]:
        _proved, connection_type = peer_proof(getattr(self.p2p_manager, "peers", None), node_id)
        return connection_type

    async def take_better_interfaces(self, file_size: int, node_ids) -> None:
        """Before a large file is offered to these peers: move each connection to a better interface.

        Before `chunk_size_for`, so that the size and the window start from what the new
        link is, and before the offer, so that no frame of this file is on the old one.
        """
        if file_size < BETTER_INTERFACE_MIN_BYTES or not self._has_data_lane():
            return

        async def take(node_id: str) -> None:
            try:
                if await self.p2p_manager.move_to_better_interface(node_id):
                    self.link_rates.forget(node_id)
            except Exception as e:  # noqa: BLE001 - the file goes over the connection there is
                logger.warning("Could not look for a better interface to %s: %s", node_id[:20], e)

        await asyncio.gather(*(take(node_id) for node_id in node_ids))

    def chunk_size_for(self, file_size: int, node_ids) -> int:
        """The chunk size of one file sent to these peers (chunk_window.choose_chunk_size).

        Decided before the fingerprint: the CRC list, the offer and the send
        loop all use it. A fan-out hashes once, so it takes the smallest size
        any of its peers would get.
        """
        sizes = []
        for node_id in node_ids:
            tier = self._connection_type(node_id)
            sizes.append(choose_chunk_size(file_size, tier, self.link_rates.get(node_id, tier),
                                           pinned=self.chunk_size_pinned))
        size = min(sizes) if sizes else choose_chunk_size(file_size, pinned=self.chunk_size_pinned)
        if self.chunk_size_pinned and size != self.chunk_size_pinned:
            # The owner's size, held to the tier cap and the CRC list's bound (chunk_window.pinned_chunk_size)
            logger.info("[file_transfer] chunk_size %d is %d for a file of %d bytes on this link",
                        self.chunk_size_pinned, size, file_size)
        return size

    def _get_peer_storage_path(self, node_id: str, subdir: str = "files") -> Path:
        """Get storage path for peer's files."""
        path = self.storage_base_path / node_id / subdir
        path.mkdir(parents=True, exist_ok=True)
        return path

    # Kept as insurance for older Windows, not because the hazard was observed.
    # The claim first written here — that Windows resolves these to devices
    # whatever the directory, so a file named CON vanishes into one — does not
    # hold on Windows 11 26200: `CON`, `CON.txt`, `NUL.txt` and `aux .log` were
    # each created as ordinary files and listed by `dir` (checked 2026-08-07,
    # three ways). The guard costs one underscore on a name nobody sends by
    # accident, so it stays; the reasoning is corrected rather than the code.
    # Windows also reserves the superscript digits ¹ ² ³ after COM and LPT, and
    # CONIN$ / CONOUT$; the stem is compared with trailing spaces cut, as Win32
    # reads `aux .log` as AUX on the versions that reserve these names.
    _RESERVED_NAMES = frozenset(
        ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
        + [f"COM{i}" for i in [*range(1, 10), "¹", "²", "³"]]
        + [f"LPT{i}" for i in [*range(1, 10), "¹", "²", "³"]]
    )

    # One path component may be 255 bytes on ext4 and APFS and 255 UTF-16 units
    # on NTFS. The temporary file adds `.<12 hex>[.<8 hex>].tmp` and a taken
    # name `_N`, so a name a peer sends is cut to this many UTF-8 bytes: a name
    # of 240 characters used to fail the receive at the temporary file on every
    # platform (checked on Windows 11, 2026-11-19: OSError 22).
    MAX_INCOMING_NAME_BYTES = 200

    @staticmethod
    def _bounded_name(name: str) -> str:
        """`name` cut to MAX_INCOMING_NAME_BYTES, keeping a short suffix."""
        limit = FileTransferManager.MAX_INCOMING_NAME_BYTES
        if len(name.encode("utf-8")) <= limit:
            return name
        stem, suffix = os.path.splitext(name)
        if len(suffix.encode("utf-8")) > 20:
            stem, suffix = name, ""
        budget = limit - len(suffix.encode("utf-8"))
        stem = stem.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip(". ")
        return (stem or "received_file") + suffix

    @staticmethod
    def _safe_incoming_name(filename: str) -> str:
        """A peer sends a name. Everything that makes it a path is removed here.

        The old code replaced `/` and nothing else, which left three ways out of
        the peer's directory on Windows: a backslash still separates
        (`..\\..\\node.key`), an absolute path replaces the base outright
        (`Path(base) / "C:/x"` is `C:\\x`), and a drive-relative prefix (`C:x`)
        resolves against that drive's working directory. A colon also opens an
        NTFS alternate stream. Both separators are cut before taking the last
        segment, so neither platform's convention survives the trip.
        """
        name = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        name = name.replace(":", "_").strip()
        # A name another platform allows and Windows refuses: the characters
        # Win32 forbids and the control characters raise OSError there, and a
        # trailing dot or space is silently dropped, so the record would name a
        # file that is not on disk. Replaced on every platform, so one name
        # lands the same everywhere. The record keeps the peer's name as sent.
        name = _WINDOWS_FORBIDDEN_IN_NAME.sub("_", name).rstrip(". ")
        if not name.strip(". "):
            # "", ".", "..", "..." — a name that would address a directory.
            return "received_file"
        name = FileTransferManager._bounded_name(name)
        if name.split(".")[0].rstrip(" ").upper() in FileTransferManager._RESERVED_NAMES:
            name = "_" + name
        return name

    def _compute_file_hash(self, file_path: Path) -> str:
        """Compute SHA256 hash of file."""
        sha256 = hashlib.sha256()
        with open(file_path, 'rb') as f:
            while chunk := f.read(self.chunk_size):
                sha256.update(chunk)
        return sha256.hexdigest()

    def _compute_chunk_hashes(self, file_path: Path) -> List[str]:
        """
        Compute CRC32 hash for each chunk (v0.11.1).

        Returns list of CRC32 hashes in hex format (8 chars each).
        This enables per-chunk integrity verification without waiting
        for the entire file transfer to complete.

        Args:
            file_path: Path to file

        Returns:
            List of CRC32 hashes as hex strings (e.g., ["a1b2c3d4", "e5f6a7b8", ...])
        """
        chunk_hashes = []
        with open(file_path, 'rb') as f:
            while chunk := f.read(self.chunk_size):
                crc = zlib.crc32(chunk) & 0xffffffff  # Ensure unsigned 32-bit
                chunk_hashes.append(f"{crc:08x}")  # 8-char hex string
        return chunk_hashes

    async def _emit_preparation_progress(self, filename: str, phase: str, percent: int, **kwargs):
        """
        Emit file preparation progress event to UI.

        Args:
            filename: Name of file being prepared
            phase: "hashing_file" or "hashing_chunks"
            percent: Progress percentage (0-100)
            **kwargs: Additional metadata (bytes_processed, chunks_processed, etc.)
        """
        if self.local_api:
            await self.local_api.broadcast_event("file_preparation_progress", {
                "filename": filename,
                "phase": phase,
                "percent": percent,
                **kwargs
            })
            logger.debug(f"File prep progress: {filename} - {phase} {percent}%")

    async def _hash_in_executor(
        self, file_path: Path, phase: str, with_sha256: bool, with_chunk_crcs: bool,
        chunk_size: Optional[int] = None, description_chunk_size: Optional[int] = None,
        conversation_id: Optional[str] = None,
    ):
        """Run `hash_file_in_one_pass` in the thread pool, relaying throttled progress to the UI."""
        loop = asyncio.get_running_loop()
        extra_conv = {"conversation_id": conversation_id} if conversation_id else {}

        def _relay_progress(bytes_done: int, total_size: int):
            percent = 100 if total_size <= 0 else min(int(bytes_done * 100 / total_size), 100)
            # Schedule on the event loop; the worker thread must not wait for the broadcast
            asyncio.run_coroutine_threadsafe(
                self._emit_preparation_progress(
                    file_path.name, phase, percent,
                    bytes_processed=bytes_done, total_bytes=total_size,
                    **extra_conv,
                ),
                loop
            )

        return await loop.run_in_executor(
            None,
            lambda: hash_file_in_one_pass(
                file_path, chunk_size or self.chunk_size,
                with_sha256=with_sha256, with_chunk_crcs=with_chunk_crcs,
                on_progress=_relay_progress, description_chunk_size=description_chunk_size,
            ),
        )

    async def _compute_file_hash_async(self, file_path: Path) -> str:
        """
        Compute SHA256 hash of file asynchronously with throttled progress reporting.

        Emits:
            file_preparation_progress with phase="hashing_file" (at most 2 a second, plus a final 100%)
        """
        file_hash, _ = await self._hash_in_executor(
            file_path, "hashing_file", with_sha256=True, with_chunk_crcs=False
        )
        return file_hash

    async def compute_file_fingerprint(self, file_path: Path,
                                       with_sha256: Optional[bool] = None,
                                       chunk_size: Optional[int] = None,
                                       description_chunk_size: Optional[int] = None,
                                       conversation_id: Optional[str] = None):
        """
        Compute (file hash, per-chunk CRC32 list) of a file to send, in ONE read of the file.

        The hash is "none" when hash verification is off, unless `with_sha256` asks for it
        anyway (an answer to FILE_REQUEST: the requester refuses an offer whose hash is not
        the record's). Emits file_preparation_started / file_preparation_progress /
        file_preparation_completed. A caller that sends the same file to several peers calls
        this once, with the size from `chunk_size_for`, and passes the pair and that same
        `chunk_size` to `send_file`. Without `chunk_size` the CRCs are per `self.chunk_size`.

        With `description_chunk_size` (chunk_window.description_chunk_size) the same read
        also yields the `chunks_hash` of the file's signed description, and the result is
        the triple (file hash, chunk CRCs, chunks_hash).
        """
        if with_sha256 is None:
            with_sha256 = self.verify_hash
        file_size = file_path.stat().st_size
        conv_fields = {"conversation_id": conversation_id} if conversation_id else {}
        if self.local_api:
            await self.local_api.broadcast_event("file_preparation_started", {
                "filename": file_path.name,
                "size_bytes": file_size,
                "size_mb": round(file_size / (1024 * 1024), 2),
                **conv_fields,
            })

        # With the SHA-256 on, the one pass is reported as "hashing_file"; without it only the
        # chunk CRCs are computed ("hashing_chunks", which the UI shows as "Preparing file").
        hashed = await self._hash_in_executor(
            file_path,
            "hashing_file" if with_sha256 else "hashing_chunks",
            with_sha256=with_sha256,
            with_chunk_crcs=True,
            chunk_size=chunk_size,
            description_chunk_size=description_chunk_size,
            conversation_id=conversation_id,
        )
        file_hash, chunk_hashes = hashed[0], hashed[1]
        if file_hash is None:
            file_hash = "none"

        if self.local_api:
            await self.local_api.broadcast_event("file_preparation_completed", {
                "filename": file_path.name,
                "hash": file_hash,
                "total_chunks": len(chunk_hashes),
                **conv_fields,
            })
        if description_chunk_size:
            return file_hash, chunk_hashes, hashed[2]
        return file_hash, chunk_hashes

    async def send_file(
        self,
        node_id: str,
        file_path: Path,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        image_metadata: Optional[Dict[str, Any]] = None,
        voice_metadata: Optional[Dict[str, Any]] = None,
        group_id: Optional[str] = None,
        file_hash: Optional[str] = None,
        chunk_hashes: Optional[List[str]] = None,
        message_id: Optional[str] = None,
        sender_node_id: Optional[str] = None,
        group_relay: bool = False,
        text: Optional[str] = None,
        filename: Optional[str] = None,
        request_id: Optional[str] = None,
        chunk_size: Optional[int] = None,
        file_description: Optional[Dict[str, Any]] = None,
        sign_description: bool = False,
        bundle_message_id: Optional[str] = None,
        attachment_index: Optional[int] = None,
        attachment_count: Optional[int] = None,
        attachment_list: Optional[List[Dict[str, Any]]] = None,
        reply_to_message_id: Optional[str] = None,
        file_sender: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Initiate file transfer to peer.

        Args:
            node_id: Target peer node ID
            file_path: Path to file to send
            progress_callback: Optional callback(transfer_id, chunks_sent, total_chunks)
            image_metadata: Optional image metadata (for image transfers only):
                - dimensions: {width: int, height: int}
                - thumbnail_base64: str (data URL)
                - source: str (e.g., "clipboard")
                - captured_at: str (ISO timestamp)
            voice_metadata: Optional voice metadata (for voice transfers only):
                - duration_seconds: float (recording duration)
                - sample_rate: int (e.g., 48000)
                - channels: int (e.g., 1 for mono)
                - codec: str (e.g., "opus")
                - recorded_at: str (ISO timestamp)
            group_id: Optional group ID (group file transfers)
            file_hash, chunk_hashes: Optional precomputed pair from `compute_file_fingerprint`.
                A fan-out to N members hashes the file once and passes the pair to each call;
                both must be given, otherwise the file is hashed here.
            message_id, sender_node_id: A group file's identity (see `group_file_keys`).
                The author passes its own message_id and leaves sender_node_id to
                default to itself; a relay passes both as it received them.
            group_relay: This upload passes on a group file received from someone else.
            text: What the sender wrote with a plain file. It travels on the offer
                and becomes the text of the one message both sides record for the
                file; empty or None leaves the "Sent/Received file: ..." line.
            filename: The name the offer carries, when it is not the name on disk.
                A relay passes the name it was offered: its own copy may sit under
                `<stem>_N<suffix>` because the name was taken in its folder, and the
                author's record, which every member matches the file against, has
                the author's name.
            request_id: The FILE_REQUEST this offer answers; it travels on the
                offer so the requester matches it to its own record.
            chunk_size: The size the precomputed pair was hashed with (a fan-out's
                `chunk_size_for`). Without a pair it is decided here, per this peer;
                a pair given without it is taken as hashed with `self.chunk_size`.
            file_description: The author's signed description of the file (ADR-047
                phase 1; `signing.sign_file_description`). The author passes the one it
                signed; a relay or a holder passes the one it received, never signing it
                again. It travels unchanged on the offer, and the offer's name, hash and
                MIME type are the described ones, so the receiver can check them. One
                whose size is not the file's, or whose hash is not the one computed
                here, is left off with a warning: the receiver would refuse it.
            sign_description: This node's own one-to-one send (`P2PCoordinator.send_file`):
                sign the file's description here, for this recipient, in the same read
                that makes the fingerprint, under the id the sender's record of the file
                will carry (`FileCompleteHandler`). Nothing is signed without a key, for
                a group, a relay or an answer to FILE_REQUEST, or when a description is given.
            attachment_list: The files of the message being offered (DPTP 1.23), the same
                list on each of their offers, so the receiver asks its user once. Sent
                only with `bundle_message_id`.
            reply_to_message_id: The record the file's message answers, if any; on each
                file of the message, and passed on by a relay as it came.
            file_sender: The agent a group file is from (`signing.sign_file_sender`);
                a relay passes the one it received. It leaves only beside the
                description it was made for.

        Returns:
            transfer_id: Unique transfer identifier

        Raises:
            FileNotFoundError: If file doesn't exist
            PermissionError: If firewall denies file transfer
            MaxConcurrentTransfersExceeded: (a RuntimeError) if every upload slot is taken
        """
        if not file_path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        # Check concurrent transfer limit
        active_uploads = sum(1 for t in self.active_transfers.values() if t.direction == "upload")
        if active_uploads >= self.max_concurrent_transfers:
            raise MaxConcurrentTransfersExceeded(self.max_concurrent_transfers, self.open_uploads())

        # Receiver will check firewall permission upon FILE_OFFER receipt (receiver-only control)
        # Sender-side permission check removed in v0.13.3 - receiver has full control
        # See: file_offer_handler.py:107-123 for receiver-side permission enforcement

        # Compute file metadata
        file_size = file_path.stat().st_size

        description = wire_file_description(file_description) if file_description else None
        if description is not None and description["size_bytes"] != file_size:
            logger.warning("The description of %s names %r bytes and the file has %d; "
                           "sent without it", file_path.name, description["size_bytes"], file_size)
            description = None

        precomputed = file_hash is not None and chunk_hashes is not None
        signs_here = bool(sign_description and description is None and not precomputed
                          and not group_id and not group_relay and not request_id)
        if signs_here:
            from .. import signing
            signer = signing.node_signer()
            signs_here = signer is not None and signer.node_id == self.p2p_manager.node_id
        # One size for the CRCs, the offer and the send loop (ADR-047 phase 0).
        if chunk_size is None:
            if not precomputed:
                await self.take_better_interfaces(file_size, [node_id])
            chunk_size = self.chunk_size if precomputed else self.chunk_size_for(file_size, [node_id])
        chunk_size = max(1, int(chunk_size))
        expected_chunks = (file_size + chunk_size - 1) // chunk_size
        if precomputed and len(chunk_hashes) != expected_chunks:
            logger.warning(
                f"Precomputed chunk hashes ({len(chunk_hashes)}) do not match {expected_chunks} chunks "
                f"of {file_path.name}; hashing again"
            )
            precomputed = False
        chunks_hash = None
        slice_size = description_chunk_size(file_size)
        if not precomputed:
            # One read of the file yields the SHA-256 and the per-chunk CRC32 (v0.11.1).
            # An answer to FILE_REQUEST always carries the SHA-256, verify_hash or not:
            # the requester refuses one whose hash is not its record's. So does a file
            # whose description is signed here, which also needs the chunks_hash.
            fingerprint = await self.compute_file_fingerprint(
                file_path, with_sha256=self.verify_hash or bool(request_id) or signs_here,
                chunk_size=chunk_size, description_chunk_size=slice_size if signs_here else None,
                conversation_id=group_id or node_id)
            file_hash, chunk_hashes = fingerprint[0], fingerprint[1]
            if signs_here:
                chunks_hash = fingerprint[2]

        # Detect MIME type (but override for voice messages to ensure audio/webm)
        if voice_metadata:
            # Force audio MIME type for voice messages (.webm can be detected as video/webm)
            mime_type = "audio/webm"
        else:
            mime_type = self._detect_mime_type(file_path)
        if signs_here and chunks_hash and file_hash not in (None, "", "none"):
            from ..signing import sign_file_description
            me = self.p2p_manager.node_id
            name = filename or file_path.name
            message_id = bundle_message_id or hashlib.sha256(
                f"{me}:file-send:{node_id}:{name}:{int(time.time() * 1000)}".encode()
            ).hexdigest()[:16]
            description = wire_file_description(sign_file_description(
                conversation_id=node_id, message_id=message_id, sender_node_id=me,
                size_bytes=file_size, chunk_size=slice_size, hash=file_hash,
                chunks_hash=chunks_hash, filename=name, mime_type=mime_type))
        if description is not None and file_hash not in (None, "", "none", description["hash"]):
            logger.warning("%s no longer hashes to its description's hash; sent without it",
                           file_path.name)
            description = None
        if description is not None:
            # The offer says what the description says: the receiver refuses an
            # offer whose name, hash or MIME type is not the signed one. The hash
            # is the author's SHA-256 even where this node's verify_hash is off.
            file_hash = description["hash"]
            mime_type = description["mime_type"]
            filename = description["filename"]
        total_chunks = expected_chunks

        logger.info(
            f"Computed {len(chunk_hashes)} chunk hashes ({len(chunk_hashes) * 8} bytes) for {file_path.name}, "
            f"chunk size {chunk_size}"
        )

        # Create transfer session
        transfer_id = str(uuid.uuid4())
        transfer = FileTransfer(
            transfer_id=transfer_id,
            filename=filename or file_path.name,
            size_bytes=file_size,
            hash=file_hash,
            mime_type=mime_type,
            chunk_size=chunk_size,
            node_id=node_id,
            direction="upload",
            status=TransferStatus.PENDING,
            chunks_received=set(),
            total_chunks=total_chunks,
            file_path=file_path,
            progress_callback=progress_callback,
            chunk_hashes=chunk_hashes,  # v0.11.1: Store for retry requests
            image_metadata=image_metadata,  # Store image metadata for screenshots (v0.12.0+)
            voice_metadata=voice_metadata,  # Store voice metadata for voice messages (v0.13.0+)
            group_id=group_id,             # Group ID for group file transfers (v0.19.0+)
            group_relay=group_relay,
            text=text or None,
            reply_to_message_id=clean_reply_to(reply_to_message_id),
            request_id=request_id or None,
            file_description=description,
            file_sender=wire_file_sender(file_sender) if group_id and description else None,
            bundle_message_id=bundle_message_id,
            attachment_index=attachment_index,
            attachment_count=attachment_count,
            attachment_list=attachment_list if bundle_message_id else None,
        )
        if group_id and (message_id or bundle_message_id):
            transfer.message_id = message_id or bundle_message_id
            transfer.sender_node_id = sender_node_id or self.p2p_manager.node_id
        elif bundle_message_id:
            transfer.message_id = bundle_message_id
        transfer.save_to_disk = self._saves_to_disk(transfer)
        self.active_transfers[transfer_id] = transfer
        note_transfer(self, transfer, WAITING)
        if group_id:
            # Before the offer leaves: a copy relayed back here is then refused.
            self._remember_group_file(
                group_id, transfer.message_id, file_hash,
                bundle_message_id=bundle_message_id, attachment_index=attachment_index,
            )

        # Send FILE_OFFER (with optional image_metadata for v0.12.0+ or voice_metadata for v0.13.0+)
        payload = {
            "transfer_id": transfer_id,
            "filename": transfer.filename,
            "size_bytes": file_size,
            "hash": file_hash,
            "mime_type": mime_type,
            "chunk_size": chunk_size,  # this file's own, chosen above; the receiver writes by it
            "chunk_hashes": chunk_hashes  # v0.11.1: CRC32 per chunk for integrity
        }

        # Add image metadata if provided (v0.12.0+: Vision + P2P Image Transfer)
        if image_metadata:
            payload["image_metadata"] = image_metadata

        # Add voice metadata if provided (v0.13.0+: Voice Messages)
        if voice_metadata:
            payload["voice_metadata"] = voice_metadata

        # The words written with the file; a peer that predates the field ignores it
        if transfer.text:
            payload["text"] = transfer.text

        # A peer that predates the field shows the message without what it answers
        if transfer.reply_to_message_id:
            payload["reply_to_message_id"] = transfer.reply_to_message_id

        # The request this offer answers; a receiver that predates it ignores it
        if transfer.request_id:
            payload["request_id"] = transfer.request_id

        # For multi-attachment group bundles, omit legacy message_id and file_description ONLY
        # for older peers without `file_bundles` capability so they fall back to group_id + hash
        # instead of refusing 1..N-1 as `already_received`. New peers get signed descriptions on all items.
        omit_legacy_id = bool(
            group_id
            and bundle_message_id
            and attachment_count
            and attachment_count > 1
            and attachment_index is not None
            and attachment_index >= 1
            and not self._peer_supports_bundles(node_id)
        )
        if group_id:
            payload["group_id"] = group_id
            if transfer.message_id and not omit_legacy_id:
                payload["message_id"] = transfer.message_id
            if transfer.sender_node_id:
                payload["sender_node_id"] = transfer.sender_node_id
        if bundle_message_id:
            payload["bundle_message_id"] = bundle_message_id
            if attachment_index is not None:
                payload["attachment_index"] = attachment_index
            if attachment_count is not None:
                payload["attachment_count"] = attachment_count
            if transfer.attachment_list:
                payload["attachment_list"] = transfer.attachment_list

        # The author's signed description, as signed (ADR-047 phase 1); a
        # receiver that predates it ignores it
        if description is not None and not omit_legacy_id:
            payload["file_description"] = description
            # Whose file it is when an agent posted it; an older receiver ignores
            # it and shows the file under the node
            if transfer.file_sender:
                payload["file_sender"] = transfer.file_sender

        try:
            await self.p2p_manager.send_message_to_peer(node_id, {
                "command": "FILE_OFFER",
                "payload": payload
            })
        except Exception:
            # The offer never left, so nobody will answer it: the slot is free again.
            transfer.status = TransferStatus.FAILED
            transfer.end_reason = NOT_OFFERED_SEND_ERROR
            self.active_transfers.pop(transfer_id, None)
            raise

        logger.info(f"File transfer initiated: {file_path.name} ({file_size} bytes) to {node_id}")
        self._start_answer_timer(transfer, UNANSWERED_UPLOAD_RELEASE_S, self._release_unanswered_upload)
        if not (group_id or request_id or image_metadata or voice_metadata):
            # A one-to-one file goes from where it lies: noted now and not only when it
            # is delivered, so that one not delivered can be sent again after a restart.
            await asyncio.to_thread(
                remember_sent_file, node_id, file_path,
                size_bytes=file_size, file_hash=file_hash, transfer_id=transfer_id)
            if transfer.withdrawn:  # cancelled while the note was being written
                await asyncio.to_thread(forget_sent_file, transfer_id)
        return transfer_id

    @contextlib.asynccontextmanager
    async def _bundle_lock(self, monitor_key: str, bundle_id: str):
        """Per-(conversation, bundle_id) lock serializing concurrent completion merges (pruned on release)."""
        locks = getattr(self, "_bundle_locks", None)
        refs = getattr(self, "_bundle_lock_refs", None)
        if locks is None:
            locks = {}
            self._bundle_locks = locks
        if refs is None:
            refs = {}
            self._bundle_lock_refs = refs
        key = (monitor_key, bundle_id)
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        refs[key] = refs.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = refs.get(key, 1) - 1
            if remaining <= 0:
                refs.pop(key, None)
                locks.pop(key, None)
            else:
                refs[key] = remaining

    def _peer_supports_bundles(self, node_id: str) -> bool:
        """Whether `node_id` advertised `file_bundles` in HELLO / HELLO_ACK (DPTP 1.22)."""
        peers = getattr(self.p2p_manager, "peers", None)
        if isinstance(peers, dict):
            peer = peers.get(node_id)
            if peer is not None and getattr(peer, "supports_file_bundles", False):
                return True
        meta = getattr(self.service, "peer_metadata", None)
        if isinstance(meta, dict) and (meta.get(node_id) or {}).get("file_bundles"):
            return True
        return False

    def peer_label(self, node_id: str) -> Optional[str]:
        """The name this node knows `node_id` by, if it has one."""
        meta = getattr(self.service, "peer_metadata", None) or {}
        entry = meta.get(node_id) or {}
        return entry.get("name") or None

    def open_uploads(self) -> List[Dict[str, Any]]:
        """Every upload that holds a slot: to whom, what, and `pending` (waiting
        for the receiver) or `transferring` (sending)."""
        return [
            {
                "node_id": t.node_id,
                "name": self.peer_label(t.node_id),
                "filename": t.filename,
                "status": t.status.value,
            }
            for t in self.active_transfers.values() if t.direction == "upload"
        ]

    def upload_activity(self) -> frozenset:
        """What the open uploads are at and how far each has got. Two equal answers
        mean nothing moved between them: no slot was freed and no byte was sent."""
        return frozenset(
            (tid, t.status.value, t.speed.done if t.speed is not None else 0)
            for tid, t in self.active_transfers.items() if t.direction == "upload"
        )

    _MAX_GROUP_FILES_HELD = 10000

    def _remember_group_file(self, group_id: str, message_id: Optional[str],
                             file_hash: Optional[str],
                             bundle_message_id: Optional[str] = None,
                             attachment_index: Optional[int] = None) -> None:
        """Note that this node has this group file, under both of its keys.

        Both, so a copy that lost its `message_id` on the way (an older relay)
        is still known by its hash.
        """
        for key in group_file_keys(group_id, message_id, file_hash,
                                   bundle_message_id=bundle_message_id,
                                   attachment_index=attachment_index):
            if key:
                self._group_files_held[key] = None
        if bundle_message_id and attachment_index == 0 and message_id:
            self._group_files_held[f"group_file:{group_id}:{message_id}"] = None
        if len(self._group_files_held) > self._MAX_GROUP_FILES_HELD:
            for key in list(self._group_files_held)[:self._MAX_GROUP_FILES_HELD // 2]:
                del self._group_files_held[key]

    @staticmethod
    def _offer_key(group_id: str, message_id: Optional[str], file_hash: Optional[str],
                   bundle_message_id: Optional[str] = None,
                   attachment_index: Optional[int] = None) -> Optional[str]:
        """The key an offer is judged by: its message_id when it has one, else its hash.

        Not both: a member who sends the same bytes again sends a new message,
        and a hash match must not swallow it.
        """
        by_id, by_hash = group_file_keys(group_id, message_id, file_hash,
                                         bundle_message_id=bundle_message_id,
                                         attachment_index=attachment_index)
        return by_id or by_hash

    def holds_group_file(self, group_id: str, message_id: Optional[str],
                         sender_node_id: Optional[str], file_hash: Optional[str],
                         bundle_message_id: Optional[str] = None,
                         attachment_index: Optional[int] = None) -> bool:
        """Whether a group file offer is one this node already has.

        True when this node wrote it, sent or received it under the same key,
        or is receiving it now. A false claim in the offer can only make this
        node refuse a copy, never credit one: the claim is unsigned.
        """
        if sender_node_id and sender_node_id == self.p2p_manager.node_id:
            return True
        key = self._offer_key(group_id, message_id, file_hash,
                              bundle_message_id=bundle_message_id,
                              attachment_index=attachment_index)
        if not key:
            return False
        if key in self._group_files_held:
            return True
        for t in self.active_transfers.values():
            if (t.direction == "download" and t.group_id == group_id
                    and key in group_file_keys(t.group_id, t.message_id, t.hash,
                                               bundle_message_id=t.bundle_message_id,
                                               attachment_index=t.attachment_index)):
                return True
        return False

    # --- ADR-047 phase 1: the author-signed file description ------------------

    def offer_file_description(self, node_id: str, payload: Dict[str, Any]
                               ) -> Tuple[Optional[Dict[str, Any]], str, Optional[str]]:
        """(description, verdict, why) for an offer `node_id` handed over.

        No `file_description`, or one of a `file_preimage_version` this node
        does not implement: (None, legacy, None), taken as today. Otherwise the
        description must be whole, the offer's name, size, hash and MIME type
        (and a group offer's identity) must be the described ones, and the
        signature must hold for the conversation this node works out itself:
        any failure is `rejected`, with `why` for the log. A certificate this
        node does not hold yet is `unverified`, not a refusal.
        """
        from dpc_protocol.message_signing import FILE_PREIMAGE_VERSION
        from ..signing import FILE_LEGACY, FILE_REJECTED, file_conversation_id, file_description_verdict

        raw = payload.get("file_description")
        if not isinstance(raw, dict) or raw.get("file_preimage_version") != FILE_PREIMAGE_VERSION:
            return None, FILE_LEGACY, None
        desc = wire_file_description(raw)
        if desc is None:
            return None, FILE_REJECTED, "the description lacks a field"
        why = description_offer_mismatch(desc, payload)
        if why is not None:
            return desc, FILE_REJECTED, why
        size, slice_size = desc["size_bytes"], desc["chunk_size"]
        if (not isinstance(size, int) or isinstance(size, bool) or size < 0
                or slice_size != description_chunk_size(size)):
            # One chunk size per file, by its size alone: the author computes
            # it so, and anything else is not an author's description. Checked
            # here, before the signature, so a description no certificate here
            # can check yet cannot name a read size either (the end of the
            # download reads in bounded blocks regardless).
            return desc, FILE_REJECTED, (f"the description's chunk_size {str(slice_size)[:24]!r} "
                                         f"is not the one of a {str(size)[:24]}-byte file")
        if (size + slice_size - 1) // slice_size > MAX_CHUNKS_PER_OFFER:
            # Bounds the chunk list, and the digest loop at the end.
            return desc, FILE_REJECTED, f"the description cuts the file into more than {MAX_CHUNKS_PER_OFFER} chunks"
        conversation = file_conversation_id(
            group_id=payload.get("group_id") or None, my_node_id=self.p2p_manager.node_id,
            peer_node_id=node_id, author=desc["sender_node_id"])
        verdict = file_description_verdict(desc, conversation)
        if verdict == FILE_REJECTED:
            return desc, verdict, "the signature does not hold for this chat and author"
        return desc, verdict, None

    def file_description_verdict_now(self, node_id: str, transfer: FileTransfer) -> str:
        """The verdict on a download's description, checked again (a certificate may have come)."""
        from ..signing import FILE_LEGACY, file_conversation_id, file_description_verdict

        desc = transfer.file_description
        if not desc:
            return FILE_LEGACY
        conversation = file_conversation_id(
            group_id=transfer.group_id or None, my_node_id=self.p2p_manager.node_id,
            peer_node_id=node_id, author=desc.get("sender_node_id"))
        return file_description_verdict(desc, conversation)

    def _certificate_wait_s(self) -> float:
        return float(getattr(self.file_requests, "answer_timeout_s", 10.0) or 10.0)

    def _prune_certificate_waits(self, now: float) -> None:
        """Forget asks older than the answer wait and waits nobody can still be in.

        A wait lives at most `_certificate_wait_s`; one kept twice that long
        has no waiter left. Past CERTIFICATE_WAITS_MAX entries the oldest go
        first, so offers naming made-up authors cannot grow either table.
        """
        wait = self._certificate_wait_s()
        for key in [k for k, when in self._certificates_asked.items() if now - when >= wait]:
            del self._certificates_asked[key]
        for key in [k for k, (_, when) in self._certificate_arrivals.items() if now - when >= 2 * wait]:
            del self._certificate_arrivals[key]
        for table, when_of in ((self._certificates_asked, lambda v: v),
                               (self._certificate_arrivals, lambda v: v[1])):
            excess = len(table) - CERTIFICATE_WAITS_MAX
            if excess > 0:
                for key in sorted(table, key=lambda k: when_of(table[k]))[:excess]:
                    del table[key]

    def _certificate_event(self, node_id: str, now: float) -> asyncio.Event:
        entry = self._certificate_arrivals.get(node_id)
        if entry is None:
            entry = (asyncio.Event(), now)
        else:
            entry = (entry[0], now)  # refreshed by a new ask or wait
        self._certificate_arrivals[node_id] = entry
        return entry[0]

    async def ask_for_certificate(self, author: str, hop: str) -> None:
        """Ask `hop` for `author`'s certificate (CERT_REQUEST), for an unverified description.

        Kept apart from the message path's `pending_certificate_requests`: an
        author added there by a file offer stayed there until its certificate
        came, and while it stayed, no message from it asked again, so a relay
        that withheld one certificate silenced every later ask for it (found
        in review by a fresh subagent, 2026-11-20). The asks here are their
        own, at most once per (author, hop) per answer wait, and expire. The
        answer needs no trust in the hop: a certificate whose key does not
        hash to `author` is refused on arrival (certificate_handler.py).
        """
        from dpc_protocol.crypto import is_valid_node_id
        if not is_valid_node_id(author) or not hop or author == self.p2p_manager.node_id:
            return
        now = _monotonic()
        self._prune_certificate_waits(now)
        if (author, hop) in self._certificates_asked:
            return
        self._certificates_asked[(author, hop)] = now
        # Registered before the ask leaves, so an answer that beats the wait still wakes it.
        self._certificate_event(author, now)
        self._prune_certificate_waits(now)  # the cap, with this ask counted
        try:
            await self.p2p_manager.send_message_to_peer(
                hop, {"command": "CERT_REQUEST", "payload": {"node_id": author}})
            logger.info("Asked %s for the certificate of %s, author of a file", hop[:20], author[:20])
        except Exception as e:  # noqa: BLE001 - the file goes on unverified
            logger.debug("Could not ask %s for a certificate: %s", hop[:20], e)

    def certificate_arrived(self, node_id: str) -> None:
        """A certificate for `node_id` was cached: wake whatever waits for it."""
        entry = self._certificate_arrivals.pop(node_id, None)
        if entry is not None:
            entry[0].set()

    async def wait_for_certificate(self, node_id: str, timeout_s: float) -> bool:
        """Whether a certificate for `node_id` arrived within `timeout_s`."""
        now = _monotonic()
        self._prune_certificate_waits(now)
        event = self._certificate_event(node_id, now)
        mine = self._certificate_arrivals.get(node_id)  # the entry this wait stamped
        self._prune_certificate_waits(now)  # the cap, with this wait counted
        try:
            await asyncio.wait_for(event.wait(), timeout_s)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            entry = self._certificate_arrivals.get(node_id)
            if entry is not None and entry is mine and not event.is_set():
                # Nobody refreshed it meanwhile (a refresh stores a new entry): this wait was the last
                # use. Not decided by the clock: a timer may fire up to one clock tick early (15.6 ms on
                # Windows), and then "a whole timeout has passed" is false and the entry stays behind.
                del self._certificate_arrivals[node_id]

    async def handle_file_accept(self, node_id: str, transfer_id: str):
        """
        Handle FILE_ACCEPT from peer - start sending chunks.

        Args:
            node_id: Peer node ID
            transfer_id: Transfer identifier
        """
        transfer = self.active_transfers.get(transfer_id)
        if not transfer or transfer.direction != "upload":
            logger.warning(f"FILE_ACCEPT for unknown upload: {transfer_id}")
            return
        if transfer.node_id != node_id:
            logger.warning(f"FILE_ACCEPT for {transfer_id} from {node_id}, which was not offered it")
            return

        if transfer.status != TransferStatus.PENDING:
            # Also while it waits for a lost peer: only FILE_CHUNK_RETRY says where to go on
            logger.info(f"FILE_ACCEPT again for {transfer.filename}, already accepted")
            return

        self._stop_answer_timer(transfer)
        transfer.status = TransferStatus.TRANSFERRING
        note_transfer(self, transfer, SENDING)
        logger.info(f"FILE_ACCEPT received, starting chunk transfer: {transfer.filename}")

        # Broadcast file transfer started event to UI
        if self.local_api:
            started = {
                "transfer_id": transfer_id,
                "node_id": node_id,
                "filename": transfer.filename,
                "size_bytes": transfer.size_bytes,
                "direction": "upload",
                "total_chunks": transfer.total_chunks
            }
            if transfer.group_id:
                started["group_id"] = transfer.group_id  # the row names the group it is sent in
            await self.local_api.broadcast_event("file_transfer_started", started)

        await self._stream_chunks(node_id, transfer, 0)

    async def _stream_chunks(self, node_id: str, transfer: FileTransfer, first: int) -> None:
        """Send the chunks from `first` to the end; a lost connection leaves the upload waiting."""
        transfer_id = transfer.transfer_id
        # Before the first await: what a re-ask arriving meanwhile is read against
        stream = transfer.stream = object()
        link = transfer.link = self._peer_of(node_id)
        transfer.unsent_from = first
        self._stop_reconnect_wait(transfer)

        # Send chunks, a window at a time on the data lane (send_lanes.py),
        # behind any chat or control frame. The file is held (using_file)
        # until the loop is done: on Windows a FILE_COMPLETE that arrives
        # during the last window could not delete it, and the error took the
        # sender's own message with it. Each window's chunks are read and
        # framed in a worker thread, the next window's while this one is on
        # the link, so up to 8 MiB of reading and base64 never holds the loop.
        chunk_size = transfer.chunk_size
        total = transfer.total_chunks
        speed = transfer.speed = TransferSpeed(_monotonic(), done=first * chunk_size)
        # A p2p stand-in without the data lane (the test wires) is sent one
        # chunk per window, with a yield after each, as before windows.
        laned = self._has_data_lane()
        tier = self._connection_type(node_id)
        window = None
        if laned:
            window = transfer.window = ChunkWindow(chunk_size, self.link_rates.get(node_id, tier))
        started_at = time.perf_counter()

        def still_sending() -> bool:
            # A cancel (the peer's, or ours) ends the send; the peer knows already
            return (self.active_transfers.get(transfer_id) is transfer
                    and transfer.stream is stream
                    and transfer.status not in (TransferStatus.CANCELLED, TransferStatus.FAILED))

        ready: deque = deque()  # (index, bytes, frame): read and framed, not yet handed over
        next_read = first       # the first chunk not read yet
        prefetch = None         # the worker reading the next window
        stalled_windows = 0     # timed-out windows in a row that handed nothing over

        def read_ahead(count: int):
            nonlocal next_read, prefetch
            count = min(count, total - next_read)
            if count > 0:
                prefetch = asyncio.ensure_future(asyncio.to_thread(
                    self._read_chunk_frames, transfer, next_read, count))
                next_read += count

        try:
            with self.using_file(transfer.file_path):
                chunk_index = first
                while chunk_index < total:
                    if not still_sending():
                        logger.info(
                            f"stopped sending {transfer.filename} at chunk "
                            f"{chunk_index}/{total}: {transfer.status.value}"
                        )
                        break

                    count = min(window.window_chunks() if window else 1, total - chunk_index)
                    # Shielded: a cancel here must not reach the worker's
                    # future, which would read as done while its thread still
                    # holds the file open; `finally` waits for it instead.
                    if prefetch is not None:
                        ready.extend(await asyncio.shield(prefetch))
                        prefetch = None
                    if len(ready) < count:
                        read_ahead(count - len(ready))
                        ready.extend(await asyncio.shield(prefetch))
                        prefetch = None
                    batch = [ready.popleft() for _ in range(count)]
                    read_ahead(count)  # the next window, while this one is on its way

                    if not still_sending():
                        continue  # ended or left waiting while the chunks were read
                    if self._peer_of(node_id) is not link:
                        self._wait_for_the_peer(transfer, f"its connection is gone at chunk {chunk_index}/{total}")
                        break
                    transfer.unsent_from = chunk_index + count
                    try:
                        result = await self._send_data_window(
                            node_id, [frame for _, _, frame in batch], still_sending,
                            drain_timeout_s=window.drain_timeout_s(sum(n for _, n, _ in batch)) if window else None,
                            allowance_bytes=window.allowance_bytes() if window else 0)
                    except Exception as e:  # noqa: BLE001 - each transport fails with its own type
                        if still_sending():
                            if window is not None:
                                window.on_error()
                            self._wait_for_the_peer(
                                transfer, f"sending chunk {chunk_index}/{total} failed: {type(e).__name__}: {e}")
                        break
                    sent = result.frames
                    for item in reversed(batch[sent:]):
                        ready.appendleft(item)  # not handed over: first in the next window
                    sizes = [n for _, n, _ in batch[:sent]]
                    batch = None  # the window's bytes are the transport's now
                    if window is not None:
                        window.on_window(sum(sizes), result.elapsed_s, result.loop_lag_s,
                                         timed_out=result.timed_out, reading=result.reading)

                    now = _monotonic()
                    for offset in range(sent):
                        index = chunk_index + offset
                        if transfer.progress_callback:
                            transfer.progress_callback(transfer_id, index + 1, total)
                        speed.add(sizes[offset], now)
                        # Progress to the UI on a time cadence (transfer_speed.py)
                        if self.local_api and speed.event_due(now, index == total - 1):
                            await self.local_api.broadcast_event("file_transfer_progress", {
                                "transfer_id": transfer_id,
                                "node_id": node_id,
                                "filename": transfer.filename,
                                "direction": "upload",
                                "chunks_sent": index + 1,
                                "total_chunks": total,
                                "progress_percent": int(((index + 1) / total) * 100),
                                **speed.fields(transfer.size_bytes),
                            })
                    chunk_index += sent

                    # A window the transport did not take in time gave up the
                    # lane, and its window is halved; the send goes on with the
                    # next one, which first waits for the transport again. A
                    # peer that takes nothing for SEND_STALL_WINDOWS such
                    # windows in a row (30 s at the least) has stopped reading,
                    # or its connection is dying unnoticed: the sending stops,
                    # and goes on only if the peer asks.
                    if result.timed_out:
                        stalled_windows = 0 if sent else stalled_windows + 1
                        logger.info(
                            "Upload %s to %s: the transport took %d of %d frames within the window's "
                            "timeout; window now %d chunks", transfer.filename, node_id[:20], sent, count,
                            window.chunks if window else 1)
                        if stalled_windows >= SEND_STALL_WINDOWS:
                            if still_sending():
                                if window is not None:
                                    window.on_error()
                                self._wait_for_the_peer(
                                    transfer, f"it took no file data for {stalled_windows} windows in a row")
                            break
                    else:
                        stalled_windows = 0

                    # The owner's pause (chunk_delay, 0 by default). Without
                    # the lane, a yield per chunk as before; with it the data
                    # lane ends every window with a turn of the loop.
                    if self.chunk_delay > 0 or not laned:
                        await asyncio.sleep(self.chunk_delay)
                else:
                    logger.info(f"All chunks sent for {transfer.filename}")

        except Exception as e:
            logger.error(f"Error sending chunks: {e}", exc_info=True)
            transfer.status = TransferStatus.FAILED
            if window is not None:
                window.on_error()
            await self._end_failed_upload(transfer, "send_error")
        finally:
            if transfer.stream is stream:
                transfer.stream = None
            if prefetch is not None:
                # A worker still reading the next window: let it finish its
                # read before the file is released; its frames are not wanted.
                # Never cancelled (the awaits above are shielded), so done()
                # means its thread has closed the file — on Windows a file
                # still open there could not be deleted by _release_upload.
                if not prefetch.done():
                    await asyncio.wait({prefetch})
                _discard_result(prefetch)
            if window is not None:
                self._note_window(node_id, tier, transfer, window, time.perf_counter() - started_at)
            # A completion that came while the file was open left the delete to us
            self._release_upload(transfer)

    async def _end_failed_upload(self, transfer: FileTransfer, reason: str) -> None:
        """Nothing more of this upload will be sent: tell the peer and the UI, free its slot."""
        try:
            # Bounded: on a connection that stopped taking data the cancel
            # would wait behind the file forever.
            await asyncio.wait_for(
                self._send_file_cancel(transfer.node_id, transfer.transfer_id, reason), SEND_CANCEL_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.info(f"FILE_CANCEL for {transfer.filename} could not be sent within "
                        f"{SEND_CANCEL_TIMEOUT_S:.0f}s; the connection is not taking data")
        except Exception as e:  # noqa: BLE001 - a dead transport must not keep the slot
            logger.info(f"FILE_CANCEL for {transfer.filename} could not be sent: {e}")
        if self.active_transfers.get(transfer.transfer_id) is transfer:
            transfer.end_reason = reason
            del self.active_transfers[transfer.transfer_id]
            await self._tell_ui_upload_ended(transfer, reason)

    # --- a connection lost under a transfer ----------------------------------

    def _peer_of(self, node_id: str) -> Any:
        """The connection this node holds with `node_id` now, or None."""
        return (getattr(self.p2p_manager, "peers", None) or {}).get(node_id)

    def keep_for_reconnect(self, node_id: str) -> set:
        """The connection with `node_id` was lost, not closed by the owner: the ids of its
        transfers under way, which now wait for it to come back. An offer nobody has
        accepted is not one of them."""
        kept = set()
        current = self._peer_of(node_id)
        for transfer in list(self.active_transfers.values()):
            if transfer.node_id != node_id:
                continue
            if transfer.direction == "upload":
                if transfer.status != TransferStatus.TRANSFERRING:
                    continue
                # This word can come after the peer is back and has asked
                if transfer.stream is None or current is None or transfer.link is not current:
                    self._wait_for_the_peer(transfer, "the connection was lost")
            elif transfer.finalizing:
                pass  # every chunk is here; it finishes without the peer
            elif transfer.stall_watch is None:
                continue
            elif transfer.peer_lost_at is None and (current is None or transfer.link is not current):
                transfer.peer_lost_at = _monotonic()
                logger.info("Download %s: the connection with %s was lost at %d of %d chunks; keeping them for %.0f s",
                            transfer.filename, node_id[:20], len(transfer.chunks_received),
                            transfer.total_chunks, TRANSFER_RECONNECT_WAIT_S)
                self._in_background(self._tell_ui_waiting(transfer))
            kept.add(transfer.transfer_id)
        return kept

    def peers_changed(self, closed_by_owner=()) -> None:
        """The peer list changed: go on with what a lost connection stopped.

        Called for a new connection that replaced a live one too: whatever was on
        its way over the old one may be lost, and nobody reported a disconnect. Nor
        does a closed WebRTC connection report one; the peer is only gone from the list.
        `closed_by_owner`: the peers whose transfers end with the disconnect instead.
        """
        for node_id in {t.node_id for t in self.active_transfers.values()}:
            if self._peer_of(node_id) is None and node_id not in closed_by_owner:
                self.keep_for_reconnect(node_id)
        for transfer in list(self.active_transfers.values()):
            current = self._peer_of(transfer.node_id)
            if current is None or transfer.link is current:
                continue
            if transfer.direction == "upload":
                # A running stream sees the change itself; a sent file whose
                # FILE_COMPLETE is still out has nobody else to notice it.
                if (transfer.status == TransferStatus.TRANSFERRING and transfer.stream is None
                        and transfer.reconnect_wait is None):
                    self._wait_for_the_peer(transfer, "its connection was replaced")
            elif transfer.stall_watch is not None and not transfer.finalizing:
                transfer.link, transfer.peer_lost_at = current, None  # now: one ask per connection
                self._in_background(self._ask_where_it_stopped(transfer))
        now = _monotonic()
        for tid, (when, node_id, link, payload) in list(self._completes_sent.items()):
            if now - when > TRANSFER_RECONNECT_WAIT_S:
                del self._completes_sent[tid]
                continue
            current = self._peer_of(node_id)
            if current is not None and current is not link:
                self._completes_sent[tid] = (when, node_id, current, payload)
                self._in_background(self._send_file_complete(node_id, payload))

    def _in_background(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    async def _ask_where_it_stopped(self, transfer: FileTransfer) -> None:
        """Ask for the first chunk this download lacks: the sender goes on from it.

        One index and not a batch: the sender sends everything after it anyway. A
        sender that dropped the upload answers nothing, and the stall watch ends it.
        """
        transfer.link = self._peer_of(transfer.node_id)
        transfer.peer_lost_at = None
        transfer.quiet_since = _monotonic()
        transfer.stall_rounds = 0
        transfer.reasked = set()
        received = transfer.chunks_received
        if transfer.speed is not None:  # the pause is not a part of the speed
            transfer.speed = TransferSpeed(_monotonic(), done=transfer.speed.done)
        index = next((i for i in range(transfer.total_chunks) if i not in received), None)
        if index is None:
            return
        if transfer.asks_in_vain(len(received)):
            logger.error("Giving up on %s: %d connections with %s in a row brought no chunk",
                         transfer.filename, MAX_FRUITLESS_ASKS, transfer.node_id[:20])
            await self._fail_download(transfer.node_id, transfer, "missing_chunks")
            return
        logger.info("Connected with %s again: asking for %s from chunk %d of %d",
                    transfer.node_id[:20], transfer.filename, index, transfer.total_chunks)
        await self._send_chunk_retry_request(transfer.node_id, transfer.transfer_id, index)

    def _wait_for_the_peer(self, transfer: FileTransfer, why: str) -> None:
        """Stop sending `transfer` and keep it until its receiver asks for a chunk again."""
        transfer.stream = None
        if transfer.reconnect_wait is not None and not transfer.reconnect_wait.done():
            return
        logger.info("Upload %s to %s stopped: %s; waiting for it to ask where to go on",
                    transfer.filename, transfer.node_id[:20], why)
        transfer.reconnect_wait = asyncio.get_running_loop().create_task(self._watch_for_reask(transfer))

    def _stop_reconnect_wait(self, transfer: Optional[FileTransfer]) -> None:
        task = getattr(transfer, "reconnect_wait", None)
        if task is None:
            return
        transfer.reconnect_wait = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current and not task.done():
            task.cancel()

    async def _watch_for_reask(self, transfer: FileTransfer) -> None:
        """End a waiting upload whose peer does not come back, or comes back and does not ask."""
        node_id = transfer.node_id
        await self._tell_ui_waiting(transfer)
        lost_at = _monotonic()
        connected_at = None
        while True:
            await _reconnect_sleep(RECONNECT_POLL_S)
            if self.active_transfers.get(transfer.transfer_id) is not transfer or transfer.stream is not None:
                return
            now = _monotonic()
            if self._peer_of(node_id) is None:
                connected_at = None
                if now - lost_at < TRANSFER_RECONNECT_WAIT_S:
                    continue
                transfer.status = TransferStatus.CANCELLED
                reason = PEER_DISCONNECTED_REASON
            else:
                connected_at = now if connected_at is None else connected_at
                wait = REASK_WAIT_S
                if (transfer.unsent_from or 0) >= transfer.total_chunks:
                    wait += transfer.size_bytes / RECEIVER_CHECK_BYTES_PER_S
                if now - connected_at < wait:
                    continue
                same_link = self._peer_of(node_id) is transfer.link
                transfer.status = TransferStatus.FAILED if same_link else TransferStatus.CANCELLED
                reason = "send_error" if same_link else PEER_DISCONNECTED_REASON
            logger.warning("Upload %s to %s ends (%s): nobody asked for the rest",
                           transfer.filename, node_id[:20], reason)
            await self._end_failed_upload(transfer, reason)
            return

    async def _tell_ui_waiting(self, transfer: FileTransfer) -> None:
        """The row keeps its percent and says that the peer is gone."""
        if not self.local_api:
            return
        # Not `unsent_from`: that counts the window that was being handed over
        done = transfer.speed.done if transfer.speed is not None else 0
        try:
            await self.local_api.broadcast_event("file_transfer_progress", {
                "transfer_id": transfer.transfer_id,
                "node_id": transfer.node_id,
                "filename": transfer.filename,
                "direction": transfer.direction,
                "progress_percent": min(100, int(done / max(1, transfer.size_bytes) * 100)),
                "peer_disconnected": True,
                "bytes_per_second": 0,
                "seconds_left": None,
            })
        except Exception as e:  # noqa: BLE001 - the wait that ends the upload runs after this
            logger.warning("The window was not told that %s waits: %s", transfer.filename, e)

    async def _send_file_complete(self, node_id: str, payload: Dict[str, Any]) -> None:
        """FILE_COMPLETE, remembered so that a new connection gets it again (`peers_changed`):
        the sender would otherwise end a delivered file as not delivered."""
        tid = payload["transfer_id"]
        when = self._completes_sent.pop(tid, (_monotonic(),))[0]
        while len(self._completes_sent) >= CANCEL_MEMORY_MAX:
            del self._completes_sent[next(iter(self._completes_sent))]
        self._completes_sent[tid] = (when, node_id, self._peer_of(node_id), payload)
        try:
            await self.p2p_manager.send_message_to_peer(
                node_id, {"command": "FILE_COMPLETE", "payload": payload})
        except OSError as e:  # ConnectionError included
            logger.info("FILE_COMPLETE of %s waits for %s to come back: %s", tid, node_id[:20], e)

    @staticmethod
    def _read_chunk_frames(transfer: FileTransfer, first: int, count: int) -> List[Tuple[int, int, Dict[str, Any]]]:
        """Chunks `first`.. `first + count - 1` read and framed: (index, bytes, FILE_CHUNK); in a worker thread.

        Raises OSError for a file that is not the one offered any more: it lies where its
        owner keeps it, and the receiver would wait for chunks that cannot come.
        """
        frames = []
        with open(transfer.file_path, 'rb') as f:
            f.seek(first * transfer.chunk_size)
            for index in range(first, first + count):
                data = f.read(transfer.chunk_size)
                crcs = transfer.chunk_hashes
                if (len(data) != min(transfer.chunk_size, transfer.size_bytes - index * transfer.chunk_size)
                        or (crcs and f"{zlib.crc32(data) & 0xffffffff:08x}" != crcs[index])):
                    raise OSError(f"{transfer.filename} has changed since it was offered (chunk {index})")
                frames.append((index, len(data), FileTransferManager._chunk_frame(transfer, index, data)))
        return frames

    @staticmethod
    def _chunk_frame(transfer: FileTransfer, chunk_index: int, chunk_data: bytes) -> Dict[str, Any]:
        """One FILE_CHUNK: base64 inside JSON, as every receiver reads it (DPTP §3.11)."""
        return {
            "command": "FILE_CHUNK",
            "payload": {
                "transfer_id": transfer.transfer_id,
                "chunk_index": chunk_index,
                "total_chunks": transfer.total_chunks,
                "data": base64.b64encode(chunk_data).decode('utf-8'),
            },
        }

    def _has_data_lane(self) -> bool:
        """Whether the p2p manager is the real one, with `send_data_window`."""
        return getattr(type(self.p2p_manager), "send_data_window", None) is not None

    async def _send_data_window(self, node_id: str, frames: List[Dict[str, Any]],
                                still_sending: Callable[[], bool],
                                drain_timeout_s: Optional[float] = None,
                                allowance_bytes: int = 0) -> DataWindowResult:
        """Hand a window of chunk frames to the peer's data lane (send_lanes.py)."""
        if self._has_data_lane():
            return await self.p2p_manager.send_data_window(
                node_id, frames, still_sending=still_sending, drain_timeout_s=drain_timeout_s,
                allowance_bytes=allowance_bytes)
        started = time.perf_counter()
        sent = 0
        for frame in frames:
            if sent and not still_sending():
                break
            await self.p2p_manager.send_message_to_peer(node_id, frame)
            sent += 1
        return DataWindowResult(sent, time.perf_counter() - started, 0.0)

    def _note_window(self, node_id: str, tier: Optional[str], transfer: FileTransfer,
                     window: ChunkWindow, elapsed_s: float) -> None:
        """Remember the rate this upload measured, and say in one line how it went."""
        rate = window.rate.bytes_per_second() if window.rate.measured else None
        self.link_rates.remember(node_id, tier, rate)
        rtt = getattr(self._peer_of(node_id), "link_rtt_s", None)
        moved = transfer.speed.moved if transfer.speed else 0
        logger.info(
            "Upload %s to %s: %d bytes in %.1fs (%.2f MB/s), chunk %d, window up to %d chunks, "
            "link rate %s, %d of %d windows loop-limited (%d of them found the link behind), "
            "%d timeouts, %d errors, %d halvings, last link RTT %s (%s)",
            transfer.filename, node_id[:20], moved, elapsed_s,
            moved / elapsed_s / 1e6 if elapsed_s > 0 else 0.0,
            transfer.chunk_size, window.peak_chunks,
            f"{rate / 1e6:.2f} MB/s" if rate else "not measured",
            window.loop_limited_windows, window.windows, window.link_behind_windows,
            window.timeouts, window.errors, window.halvings,
            f"{rtt:.3f}s" if isinstance(rtt, (int, float)) else "unknown",
            tier or "unknown tier",
        )

    # --- what stays on disk ------------------------------------------------

    @staticmethod
    def _is_screenshot(transfer: FileTransfer) -> bool:
        return bool(
            transfer.mime_type
            and transfer.mime_type.startswith("image/")
            and transfer.image_metadata is not None
            and transfer.image_metadata.get("source") != "file"
        )

    def _saves_to_disk(self, transfer: FileTransfer) -> bool:
        """False for a screenshot when the owner turned save_screenshots_to_disk off.

        Never for a transfer that answers a FILE_REQUEST: the requester asked for
        the file to be here, and the holder's copy is one its record names.
        """
        if transfer.request_id:
            return True
        if not self._is_screenshot(transfer) or not self.firewall:
            return True
        return saves_screenshots_to_disk(self.firewall)

    class _FileHold:
        def __init__(self, manager: "FileTransferManager", path: Optional[Path]):
            self.manager, self.path = manager, path

        def __enter__(self):
            if self.path is not None:
                held = self.manager._files_in_use
                held[self.path] = held.get(self.path, 0) + 1
            return self

        def __exit__(self, *exc):
            if self.path is not None:
                held = self.manager._files_in_use
                left = held.get(self.path, 1) - 1
                if left > 0:
                    held[self.path] = left
                else:
                    held.pop(self.path, None)
            return False

    def using_file(self, path: Optional[Path]) -> "FileTransferManager._FileHold":
        """Hold `path` so an unsaved screenshot is not deleted under a reader."""
        return self._FileHold(self, path)

    def is_unsaved_screenshot(self, image_metadata: Optional[Dict[str, Any]]) -> bool:
        """An offered image the owner does not keep on disk (`save_screenshots_to_disk`)."""
        return bool(image_metadata and image_metadata.get("source") != "file" and self.firewall
                    and not saves_screenshots_to_disk(self.firewall))

    def delete_unsaved_screenshot(self, path: Optional[Path]) -> bool:
        """Delete a screenshot that is not kept, once no upload of it needs it.

        Called by whichever user of the file finishes last: a transfer leaving
        `active_transfers`, the chunk loop closing it, a fan-out that offered
        it to nobody. Returns True when the file is gone.
        """
        if path is None:
            return False
        if self._files_in_use.get(path):
            return False
        if any(t.direction == "upload" and t.file_path == path
               for t in list(self.active_transfers.values())):
            return False
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Could not delete unsaved screenshot %s: %s", path, e)
            return False
        logger.info(f"Deleted screenshot after upload (save_screenshots_to_disk=false): {path}")
        return True

    def _release_upload(self, transfer: Optional[FileTransfer]) -> None:
        if transfer is None or getattr(transfer, "direction", None) != "upload":
            return
        if transfer.save_to_disk is False:
            self.delete_unsaved_screenshot(transfer.file_path)

    def _release_transfer(self, transfer: Optional[FileTransfer]) -> None:
        """Whatever a transfer leaving `active_transfers` held, by direction."""
        self._stop_answer_timer(transfer)
        self._stop_reconnect_wait(transfer)
        self._release_receive(transfer)
        self._remember_ended(transfer)
        self._note_upload_ended(transfer)
        self._release_upload(transfer)
        if (transfer is not None and getattr(transfer, "request_id", None)
                and transfer.direction == "download"
                and transfer.status != TransferStatus.COMPLETED
                and getattr(self, "file_requests", None) is not None):
            self.file_requests.transfer_ended(transfer.request_id, transfer.transfer_id,
                                              transfer.status.value)

    def _remember_ended(self, transfer: Optional[FileTransfer]) -> None:
        ended = getattr(self, "_ended_transfers", None)
        if ended is None or not isinstance(transfer, FileTransfer):
            return
        row = self._transfer_row(transfer)
        if transfer.status in (TransferStatus.PENDING, TransferStatus.TRANSFERRING):
            # The peer-disconnect cleanup drops the entry and names nothing.
            row["status"] = TransferStatus.CANCELLED.value
            row["reason"] = transfer.end_reason or PEER_DISCONNECTED_REASON
        row["ended_at"] = datetime.now(timezone.utc).isoformat()
        ended.pop(transfer.transfer_id, None)
        ended[transfer.transfer_id] = row
        while len(ended) > ENDED_TRANSFERS_KEPT:
            del ended[next(iter(ended))]

    def _transfer_row(self, transfer: FileTransfer) -> Dict[str, Any]:
        """One transfer for `get_file_transfer`. `file_path` is where the file is: this node's
        own copy of an upload, and a download only once it is complete and on disk."""
        path = transfer.file_path if transfer.direction == "upload" else (
            transfer.destination
            if transfer.status == TransferStatus.COMPLETED and transfer.save_to_disk else None)
        status = transfer.status
        if status == TransferStatus.PENDING and transfer.stall_watch is not None:
            # A download a person accepted stays PENDING inside until its end.
            status = TransferStatus.TRANSFERRING
        return {
            "transfer_id": transfer.transfer_id,
            "node_id": transfer.node_id,
            "group_id": transfer.group_id,
            "direction": transfer.direction,
            "filename": transfer.filename,
            "size_bytes": transfer.size_bytes,
            "mime_type": transfer.mime_type,
            "hash": transfer.hash,
            "file_verdict": transfer.file_verdict,
            "status": status.value,
            "reason": transfer.end_reason,
            "denial_reason": transfer.end_denial_reason,
            "file_path": str(path) if path else None,
            "ended_at": None,
        }

    def file_transfer_state(self, transfer_id: str) -> Optional[Dict[str, Any]]:
        """A transfer that runs, waits or ended in this run of the node; None for any other id."""
        transfer = self.active_transfers.get(transfer_id)
        if transfer is not None:
            return self._transfer_row(transfer)
        row = self._ended_transfers.get(transfer_id)
        return dict(row) if row else None

    def _note_upload_ended(self, transfer: Optional[FileTransfer]) -> None:
        """Write on this node's message what became of the file, by whatever path it ended."""
        if transfer is None or getattr(transfer, "direction", None) != "upload":
            return
        try:
            if transfer.status == TransferStatus.COMPLETED or transfer.end_reason == ALREADY_RECEIVED_REASON:
                transfer.status_noted = note_transfer(self, transfer, DELIVERED)
                return
            # The one path that gives no reason is the peer-disconnect cleanup, which
            # drops the entries of a connection that is gone.
            transfer.status_noted = note_transfer(
                self, transfer, NOT_DELIVERED, transfer.end_reason or PEER_DISCONNECTED_REASON,
                transfer.end_denial_reason)
        except Exception as e:  # noqa: BLE001 - a record that cannot be written must not keep the slot
            logger.error("Could not note how %s ended: %s", transfer.filename, e, exc_info=True)

    async def _tell_ui_upload_ended(self, transfer: FileTransfer, reason: str) -> None:
        """`file_transfer_cancelled` for an upload already out of the table."""
        if not self.local_api:
            return
        event = {
            "transfer_id": transfer.transfer_id,
            "node_id": transfer.node_id,
            "filename": transfer.filename,
            "direction": transfer.direction,
            "reason": reason,
            "status": _end_word(transfer),
        }
        if transfer.group_id:
            event["group_id"] = transfer.group_id
        if transfer.status_noted:
            event["status_noted"] = True
        await self.local_api.broadcast_event("file_transfer_cancelled", event)

    # --- offers nobody has answered ------------------------------------------

    def _stop_answer_timer(self, transfer: Optional[FileTransfer]) -> None:
        if transfer is None:
            return
        task = transfer.answer_timer
        transfer.answer_timer = None
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def _start_answer_timer(self, transfer: FileTransfer, seconds: float, on_silence) -> None:
        """Run `on_silence(transfer)` if `transfer` is still unanswered after `seconds`."""
        self._stop_answer_timer(transfer)
        transfer.answer_by = _monotonic() + seconds
        try:
            transfer.answer_timer = asyncio.get_running_loop().create_task(
                self._answer_clock(transfer, seconds, on_silence)
            )
        except RuntimeError:
            logger.debug("No running loop: the answer clock of %s is not started", transfer.transfer_id)

    def _still_unanswered(self, transfer: FileTransfer) -> bool:
        """The transfer is in the table, pending, and nobody has accepted it."""
        if self.active_transfers.get(transfer.transfer_id) is not transfer:
            return False
        if transfer.status != TransferStatus.PENDING:
            return False
        return transfer.direction != "download" or transfer.stall_watch is None

    async def _answer_clock(self, transfer: FileTransfer, seconds: float, on_silence) -> None:
        try:
            await _answer_sleep(seconds)
            if self._still_unanswered(transfer):
                await on_silence(transfer)
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001 - a clock must not take the loop down
            logger.error("Answer clock of %s failed: %s", transfer.transfer_id, e, exc_info=True)

    def begin_waiting_for_answer(self, transfer_id: str) -> None:
        """Give a download that waits for a person its deadline (idempotent).

        Called for every offer that is neither refused nor accepted on arrival:
        the question "allow files from X?" and the accept button of an ordinary
        file. After OFFER_ANSWER_DEADLINE_S with no answer the receiver refuses
        with NO_ANSWER_REASON, so the sender's slot is not held by a person who
        walked away. An answer (`mark_answered`, or the accept that starts the
        receive) stops the clock.
        """
        transfer = self.active_transfers.get(transfer_id)
        if transfer is None or transfer.direction != "download":
            return
        if transfer.answer_timer is not None and not transfer.answer_timer.done():
            return
        self._start_answer_timer(transfer, OFFER_ANSWER_DEADLINE_S, self._expire_unanswered_offer)

    def open_file_offers(self) -> List[Dict[str, Any]]:
        """The offers waiting for this node's person, each with the seconds it has left."""
        now = _monotonic()
        return [
            dict(t.offer_event, answer_seconds_left=max(0, round(t.answer_by - now)))
            for t in self.active_transfers.values()
            if t.direction == "download" and t.offer_event
            and t.answer_timer is not None and not t.answer_timer.done()
        ]

    def mark_answered(self, transfer: Optional[FileTransfer]) -> None:
        """The person has answered: stop the deadline before the answer is acted on."""
        self._stop_answer_timer(transfer)

    async def _expire_unanswered_offer(self, transfer: FileTransfer) -> None:
        """The receiver's deadline ran out: refuse, tell the sender and the UI, drop the offer."""
        logger.info(
            "Offer %s (%s) from %s went unanswered for %.0f s; refusing it as %s",
            transfer.transfer_id, transfer.filename, transfer.node_id,
            OFFER_ANSWER_DEADLINE_S, NO_ANSWER_REASON,
        )
        await self._fail_download(
            transfer.node_id, transfer, NO_ANSWER_REASON, status=TransferStatus.CANCELLED
        )

    async def _release_unanswered_upload(self, transfer: FileTransfer) -> None:
        """The sender's release: no FILE_ACCEPT and no FILE_CANCEL within
        UNANSWERED_UPLOAD_RELEASE_S. Free the slot, tell the receiver (an older
        one may still be asking its person) and the UI."""
        logger.warning(
            "Upload %s (%s) to %s had no answer for %.0f s; releasing its slot",
            transfer.transfer_id, transfer.filename, transfer.node_id,
            UNANSWERED_UPLOAD_RELEASE_S,
        )
        transfer.status = TransferStatus.CANCELLED
        transfer.end_reason = NO_ANSWER_REASON
        await self._send_file_cancel(transfer.node_id, transfer.transfer_id, NO_ANSWER_REASON)
        if self.active_transfers.get(transfer.transfer_id) is transfer:
            del self.active_transfers[transfer.transfer_id]  # frees the slot
        await self._tell_ui_upload_ended(transfer, NO_ANSWER_REASON)

    # --- receiving ---------------------------------------------------------

    def _incoming_destination(self, node_id: str, transfer: FileTransfer) -> Tuple[Path, bool]:
        """Where a download is meant to land, and whether it is written to disk at all.

        The name asked for, not yet the name it gets: the folder is shared (a
        group's sender keeps its own copy here, an earlier file may hold the
        name), so `_finalize_download` claims a free name at the end.
        """
        is_image = self._is_screenshot(transfer)
        subdir = "files/screenshots" if is_image else "files"

        if transfer.group_id:
            if self.service and hasattr(self.service, '_get_or_create_conversation_monitor'):
                group_monitor = self.service._get_or_create_conversation_monitor(transfer.group_id)
                storage_path = group_monitor._get_conversation_dir() / subdir
            else:
                storage_path = self.storage_base_path / transfer.group_id / subdir
            storage_path.mkdir(parents=True, exist_ok=True)
        else:
            storage_path = self._get_peer_storage_path(node_id, subdir)

        file_path = storage_path / self._safe_incoming_name(transfer.filename)

        return file_path, self._saves_to_disk(transfer)

    @staticmethod
    def _receive_path_for(file_path: Path, transfer_id: str) -> Path:
        """The temporary file beside the final one, unique per transfer.

        Two transfers of one name (a group file from its sender and from a
        relaying member) would otherwise write into one file, and on Windows
        the first rename fails while the other still holds it open. The id is
        the peer's, so it is hashed rather than put into the path.
        """
        tag = hashlib.sha256(str(transfer_id).encode()).hexdigest()[:12]
        return file_path.with_name(f"{file_path.name}.{tag}.tmp")

    # Fresh temporary names tried after the transfer's own is taken.
    RECEIVE_PATH_ATTEMPTS = 16

    @classmethod
    def _claim_receive_path(cls, file_path: Path, transfer_id: str):
        """Create the temporary file exclusively: (path, open handle).

        The transfer's own name first (`_receive_path_for`); when a file or a
        directory already has it, a name with a random part, so a leftover
        never blocks a receive and is never touched.
        """
        first = cls._receive_path_for(file_path, transfer_id)
        for attempt in range(cls.RECEIVE_PATH_ATTEMPTS + 1):
            path = first if attempt == 0 else first.with_name(
                f"{first.name[:-len('.tmp')]}.{secrets.token_hex(4)}.tmp")
            try:
                return path, open(path, "x+b")
            except FileExistsError:
                continue
            except PermissionError:
                if os.path.lexists(path):
                    continue  # a directory of that name on Windows
                raise
        raise FileExistsError(f"no free temporary name beside {file_path}")

    def _open_receive(self, node_id: str, transfer: FileTransfer) -> None:
        """Decide the destination and open the temporary file, sized to the offer.

        Sizing it up front makes a disk that cannot hold the file fail here on
        NTFS (on ext4 the file is sparse and a full disk fails at a write).
        """
        file_path, save_to_disk = self._incoming_destination(node_id, transfer)
        transfer.destination = file_path
        transfer.save_to_disk = save_to_disk
        if not save_to_disk:
            return
        # Exclusive, and recorded only once created: the temporary name is built
        # from the peer's filename and transfer id, so a file already there
        # under it is someone else's, to be neither truncated nor deleted by
        # this transfer's release. Such a file (one left by a crash during the
        # same transfer, or a squatter) no longer fails the receive: the
        # transfer takes a fresh name beside it (Zcode in review, 2026-11-19).
        receive_path, handle = self._claim_receive_path(file_path, transfer.transfer_id)
        transfer.receive_path = receive_path
        try:
            handle.truncate(max(0, int(transfer.size_bytes or 0)))
        except Exception:
            handle.close()
            raise
        transfer.receive_file = handle

    def _close_receive_file(self, transfer: FileTransfer) -> None:
        handle = transfer.receive_file
        transfer.receive_file = None
        if handle is not None:
            handle.close()

    def _release_receive(self, transfer: Optional[FileTransfer]) -> None:
        """Free what a download holds: the stall watch, the handle, the temporary file.

        Called whenever a transfer leaves `active_transfers`. After a completed
        download the temporary file has already been renamed and `receive_path`
        is None, so only an unfinished one is deleted.
        """
        if transfer is None or getattr(transfer, "direction", None) != "download":
            return
        self._stop_stall_watch(transfer)
        try:
            self._close_receive_file(transfer)
        except OSError as e:
            logger.warning("Closing the partial file of %s failed: %s", transfer.transfer_id, e)
        receive_path = transfer.receive_path
        transfer.receive_path = None
        if receive_path is not None:
            try:
                receive_path.unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not delete partial file %s: %s", receive_path, e)

    def _stop_stall_watch(self, transfer: FileTransfer) -> None:
        task = transfer.stall_watch
        transfer.stall_watch = None
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def begin_receiving(self, transfer_id: str) -> None:
        """Start the stall watch of an accepted download (idempotent).

        Called when FILE_ACCEPT goes out, so a sender that never starts is
        noticed too; the first chunk starts it as well when nothing did.
        """
        transfer = self.active_transfers.get(transfer_id)
        if transfer is None or transfer.direction != "download":
            return
        self._stop_answer_timer(transfer)  # accepted: no deadline any more
        if transfer.stall_watch is not None and not transfer.stall_watch.done():
            return
        transfer.link = self._peer_of(transfer.node_id)
        transfer.quiet_since = _monotonic()
        transfer.stall_watch = asyncio.create_task(
            self._watch_receive_stall(transfer.node_id, transfer)
        )

    def _missing_indices(self, transfer: FileTransfer) -> List[int]:
        received = transfer.chunks_received
        return [i for i in range(transfer.total_chunks) if i not in received]

    async def _reask_missing(self, node_id: str, transfer: FileTransfer, missing: List[int]) -> None:
        batch = missing[:RECEIVE_REASK_BATCH]
        transfer.reasked = set(batch)
        transfer.quiet_since = _monotonic()
        logger.info(
            "Re-asking %d of %d missing chunks of %s (round %d/%d)",
            len(batch), len(missing), transfer.filename, transfer.stall_rounds, RECEIVE_STALL_ROUNDS,
        )
        for index in batch:
            await self._send_chunk_retry_request(node_id, transfer.transfer_id, index)

    async def _watch_receive_stall(self, node_id: str, transfer: FileTransfer) -> None:
        """Re-ask what has not arrived after a silence; give up after bounded rounds."""
        tid = transfer.transfer_id
        try:
            while self.active_transfers.get(tid) is transfer and not transfer.finalizing:
                if transfer.peer_lost_at is not None:
                    # Nobody to ask: no round is spent until the peer is back.
                    # `peers_changed` is quicker; this covers a tier that does not call it.
                    if self._peer_of(node_id) is not None:
                        await self._ask_where_it_stopped(transfer)
                    elif _monotonic() - transfer.peer_lost_at >= TRANSFER_RECONNECT_WAIT_S:
                        logger.error("Giving up on %s: %s did not come back within %.0f s",
                                     transfer.filename, node_id[:20], TRANSFER_RECONNECT_WAIT_S)
                        await self._fail_download(node_id, transfer, PEER_DISCONNECTED_REASON,
                                                  status=TransferStatus.CANCELLED)
                        return
                    else:
                        await _reconnect_sleep(RECONNECT_POLL_S)
                    continue
                idle = _monotonic() - transfer.quiet_since
                if idle < RECEIVE_STALL_TIMEOUT_S:
                    await asyncio.sleep(RECEIVE_STALL_TIMEOUT_S - idle)
                    continue
                missing = self._missing_indices(transfer)
                if not missing:
                    return
                if transfer.stall_rounds >= RECEIVE_STALL_ROUNDS:
                    logger.error(
                        "Giving up on %s: %d chunks still missing after %d re-ask rounds",
                        transfer.filename, len(missing), transfer.stall_rounds,
                    )
                    await self._fail_download(node_id, transfer, "missing_chunks")
                    return
                transfer.stall_rounds += 1
                await self._reask_missing(node_id, transfer, missing)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Stall watch of %s failed: %s", tid, e, exc_info=True)

    async def _fail_download(self, node_id: str, transfer: FileTransfer, reason: str,
                             status: TransferStatus = TransferStatus.FAILED) -> None:
        """End a download (FAILED unless `status` says otherwise): tell the sender,
        tell the UI, free the state."""
        transfer.status = status
        transfer.end_reason = reason
        await self._send_file_cancel(node_id, transfer.transfer_id, reason)
        if self.local_api:
            event = {
                "transfer_id": transfer.transfer_id,
                "node_id": node_id,
                "filename": transfer.filename,
                "direction": transfer.direction,
                "reason": reason,
                "status": _end_word(transfer)
            }
            if transfer.group_id:
                event["group_id"] = transfer.group_id
            await self.local_api.broadcast_event("file_transfer_cancelled", event)
        if self.active_transfers.get(transfer.transfer_id) is transfer:
            del self.active_transfers[transfer.transfer_id]  # releases the receive
        else:
            self._release_receive(transfer)

    async def handle_file_chunk(self, node_id: str, payload: dict):
        """
        Handle incoming FILE_CHUNK: verify it and write it at its offset on disk.

        v0.11.1: Added per-chunk CRC32 verification with retry tracking.

        Args:
            node_id: Sender node ID
            payload: FILE_CHUNK payload
        """
        transfer_id = payload["transfer_id"]
        chunk_index = payload["chunk_index"]
        chunk_data = base64.b64decode(payload["data"])

        transfer = self.active_transfers.get(transfer_id)
        if not transfer or transfer.direction != "download":
            await self._stray_chunk(node_id, transfer_id)
            return
        if transfer.finalizing:
            return
        if not isinstance(chunk_index, int) or not 0 <= chunk_index < transfer.total_chunks:
            logger.warning(f"FILE_CHUNK index {chunk_index!r} out of range for {transfer_id}")
            return

        transfer.quiet_since = _monotonic()
        if transfer.stall_watch is None:
            self.begin_receiving(transfer_id)
        if chunk_index in transfer.chunks_received:
            return  # a duplicate (a re-ask crossed the original); it is already on disk
        if transfer.chunks_failed is None:
            transfer.chunks_failed = set()
        if transfer.retry_count is None:
            transfer.retry_count = {}

        # A chunk is chunk_size long except the last, from the offer's numbers
        expected_len = min(transfer.chunk_size, transfer.size_bytes - chunk_index * transfer.chunk_size)

        # v0.11.1: Verify chunk CRC32 if hashes provided
        chunk_verified = len(chunk_data) == expected_len
        if chunk_verified and transfer.chunk_hashes and chunk_index < len(transfer.chunk_hashes):
            expected_hash = transfer.chunk_hashes[chunk_index]
            computed_crc = zlib.crc32(chunk_data) & 0xffffffff
            chunk_verified = f"{computed_crc:08x}" == expected_hash

        if not chunk_verified:
            transfer.chunks_failed.add(chunk_index)
            transfer.retry_count[chunk_index] = transfer.retry_count.get(chunk_index, 0) + 1
            logger.warning(
                f"Chunk {chunk_index} failed verification ({len(chunk_data)} bytes, "
                f"{expected_len} expected). "
                f"Retry attempt {transfer.retry_count[chunk_index]}/{transfer.max_retries}"
            )
            if transfer.retry_count[chunk_index] >= transfer.max_retries:
                logger.error(f"Chunk {chunk_index} failed {transfer.max_retries} times, aborting transfer")
                await self._fail_download(node_id, transfer, "chunk_verification_failed")
            else:
                await self._send_chunk_retry_request(node_id, transfer_id, chunk_index)
            return  # Don't process this chunk further, wait for retry

        if chunk_index in transfer.chunks_failed:
            transfer.chunks_failed.discard(chunk_index)
            logger.info(f"Chunk {chunk_index} verified successfully on retry")

        # Straight to disk at its offset; no await between seek and write, so
        # chunks handled in concurrent tasks cannot interleave here.
        try:
            if transfer.save_to_disk is None:
                self._open_receive(node_id, transfer)
            if transfer.receive_file is not None:
                transfer.receive_file.seek(chunk_index * transfer.chunk_size)
                transfer.receive_file.write(chunk_data)
        except OSError as e:
            logger.error(f"Cannot write {transfer.filename} to disk: {e}")
            await self._fail_download(node_id, transfer, RECEIVE_ERROR_REASON)
            return

        transfer.chunks_received.add(chunk_index)
        transfer.stall_rounds = 0

        # Progress callback
        if transfer.progress_callback:
            transfer.progress_callback(transfer_id, len(transfer.chunks_received), transfer.total_chunks)

        # Decided before the progress event's await, so a chunk handled
        # meanwhile in another task cannot make two tasks finalize.
        complete = len(transfer.chunks_received) == transfer.total_chunks
        # Before the finalize below: it takes the transfer out of the table
        await self._report_receive_progress(node_id, transfer, len(chunk_data))
        if self.active_transfers.get(transfer_id) is not transfer:
            return  # cancelled while the event was on its way

        # Check if complete (all chunks received and verified)
        if complete:
            await self._finalize_download(node_id, transfer)
            return

        # A re-asked batch that has all come in: ask the next one now instead
        # of waiting out another silence.
        if transfer.reasked:
            transfer.reasked.discard(chunk_index)
            if not transfer.reasked:
                missing = self._missing_indices(transfer)
                if missing:
                    await self._reask_missing(node_id, transfer, missing)

    async def _report_receive_progress(self, node_id: str, transfer: FileTransfer, nbytes: int) -> None:
        """Count a written chunk; send `file_transfer_progress` when the time cadence says so."""
        now = _monotonic()
        if transfer.speed is None:
            transfer.speed = TransferSpeed(now)
        speed = transfer.speed
        speed.add(nbytes, now)
        received = len(transfer.chunks_received)
        if not self.local_api or not speed.event_due(now, received == transfer.total_chunks):
            return
        await self.local_api.broadcast_event("file_transfer_progress", {
            "transfer_id": transfer.transfer_id,
            "filename": transfer.filename,
            "node_id": node_id,
            "direction": transfer.direction,
            "progress_percent": round(received / transfer.total_chunks * 100, 1),  # the upload side's name
            "chunks_received": received,
            "total_chunks": transfer.total_chunks,
            "status": "transferring",
            **speed.fields(transfer.size_bytes),
        })

    async def _stray_chunk(self, node_id: str, transfer_id: str, command: str = "FILE_CHUNK",
                           of: str = "download") -> None:
        """A FILE_CHUNK for a download we do not hold, or a FILE_CHUNK_RETRY for such an upload.

        The first one per id and window is logged; when we cancelled the id
        ourselves the sender is told again with the reason we sent. The rest
        are dropped at DEBUG. An id we never sent a FILE_CANCEL for gets no
        answer: no reason word in DPTP §3.11 says "unknown transfer".
        """
        now = _monotonic()
        for memory, when_of in ((self._cancels_sent, lambda v: v[0]), (self._stray_chunk_ids, lambda v: v)):
            for old in [k for k, v in memory.items() if now - when_of(v) > CANCEL_MEMORY_S]:
                del memory[old]
        if transfer_id in self._stray_chunk_ids:
            logger.debug(f"{command} for unknown {of} dropped: {transfer_id}")
            return
        if len(self._stray_chunk_ids) >= CANCEL_MEMORY_MAX:
            del self._stray_chunk_ids[next(iter(self._stray_chunk_ids))]
        self._stray_chunk_ids[transfer_id] = now
        sent = self._cancels_sent.get(transfer_id)
        if sent is None:
            logger.warning(f"{command} for unknown {of}: {transfer_id}")
            return
        reason = sent[1]
        logger.warning(f"{command} for a {of} cancelled here ({reason}): {transfer_id}, telling the peer again")
        await self._send_file_cancel(node_id, transfer_id, reason)

    async def _finalize_download(self, node_id: str, transfer: FileTransfer):
        """Finalize download: verify the hash of the file on disk, rename it into place."""
        logger.info(f"All chunks received for {transfer.filename}, finalizing...")
        transfer.finalizing = True
        self._stop_stall_watch(transfer)
        tid = transfer.transfer_id

        is_image = (
            transfer.mime_type
            and transfer.mime_type.startswith("image/")
            and transfer.image_metadata is not None
            and transfer.image_metadata.get("source") != "file"
        )
        # Assigned here rather than inside the `if self.local_api:` block below,
        # where it used to live: the transcription branch at the end of this
        # method reads it unconditionally, so a manager without a local API
        # raised UnboundLocalError after the file was already on disk.
        is_voice = transfer.voice_metadata is not None

        try:
            if transfer.save_to_disk is None:
                self._open_receive(node_id, transfer)  # no chunk ever came: an empty file
            self._close_receive_file(transfer)
        except OSError as e:
            logger.error(f"Cannot write {transfer.filename} to disk: {e}")
            await self._fail_download(node_id, transfer, RECEIVE_ERROR_REASON)
            return
        file_path = transfer.destination
        save_to_disk = transfer.save_to_disk

        if save_to_disk:
            temp_path = transfer.receive_path
            computed_hash = None
            # A requested file is checked against the requested record's hash,
            # not the offer's own: a holder could declare the right hash and
            # send other bytes, or declare "none" to skip the check.
            expected_hash = transfer.requested_hash or transfer.hash
            expected = set()
            if transfer.requested_hash:
                expected.add(transfer.requested_hash)
            elif self.verify_hash and transfer.hash != "none":
                expected.add(transfer.hash)
            # A description that was not refused binds the bytes whatever
            # verify_hash says (ADR-047 phase 1): its hash, and its chunks_hash,
            # recomputed in the same read.
            from ..signing import FILE_REJECTED, FILE_UNVERIFIED, FILE_VERIFIED
            described = (transfer.file_description
                         if transfer.file_verdict in (FILE_VERIFIED, FILE_UNVERIFIED) else None)
            if described:
                expected.add(described["hash"])
                expected_hash = transfer.requested_hash or described["hash"]
            if expected:
                chunks_hash = None
                try:
                    if described:
                        computed_hash, _, chunks_hash = await self._hash_in_executor(
                            temp_path, "hashing_file", with_sha256=True, with_chunk_crcs=False,
                            chunk_size=described["chunk_size"],
                            description_chunk_size=described["chunk_size"])
                    else:
                        computed_hash = await self._compute_file_hash_async(temp_path)
                except OSError as e:
                    if self.active_transfers.get(tid) is not transfer:
                        return  # cancelled while hashing; the release removed the file
                    logger.error(f"Cannot read back {temp_path}: {e}")
                    await self._fail_download(node_id, transfer, RECEIVE_ERROR_REASON)
                    return
                if self.active_transfers.get(tid) is not transfer:
                    temp_path.unlink(missing_ok=True)  # cancelled while hashing
                    return
                if any(computed_hash != value for value in expected):
                    logger.error(
                        f"Hash mismatch for {transfer.filename}: expected {expected_hash}, "
                        f"got {computed_hash}; every chunk passed its CRC, the whole file is dropped"
                    )
                    if transfer.request_id:
                        # Not the requested file: the request asks the next peer.
                        self.file_requests.wrong_bytes(transfer.request_id, tid, node_id)
                    await self._fail_download(node_id, transfer, "hash_mismatch")
                    return
                if described and chunks_hash != described["chunks_hash"]:
                    # The bytes are the author's; the chunk list it signed is not
                    # theirs. The file is kept, the description is never re-served.
                    logger.warning("%s matches its described hash but not its chunks_hash; "
                                   "kept, its description rejected", transfer.filename)
                    transfer.file_verdict = FILE_REJECTED
                elif described and transfer.file_verdict == FILE_UNVERIFIED:
                    # The certificate asked for at the offer may be here by now.
                    verdict = self.file_description_verdict_now(node_id, transfer)
                    if verdict == FILE_REJECTED and transfer.request_id:
                        logger.warning("The description of requested %s from %s does not hold "
                                       "now that its author's certificate is here; dropped",
                                       transfer.filename, node_id[:20])
                        self.file_requests.wrong_bytes(transfer.request_id, tid, node_id)
                        await self._fail_download(node_id, transfer, FILE_SIGNATURE_REJECTED_REASON)
                        return
                    if verdict == FILE_REJECTED:
                        logger.warning("The description of %s from %s does not hold now that its "
                                       "author's certificate is here; the file is kept, its "
                                       "description rejected", transfer.filename, node_id[:20])
                    elif verdict == FILE_UNVERIFIED:
                        logger.info("%s kept with its description unverified: no certificate for "
                                    "%s arrived", transfer.filename,
                                    str(described.get("sender_node_id"))[:20])
                    transfer.file_verdict = verdict
            else:
                computed_hash = "none"

            # Never onto a file that is there: the folder is shared with this
            # node's own kept copies (a group sender keeps its file here) and
            # with earlier downloads, and a plain os.replace swapped their bytes
            # under the records that name them. A free name is claimed by an
            # exclusive create, then the finished file replaces that empty claim.
            try:
                final_path = claim_free_name(file_path.parent, file_path.name)
            except OSError as e:
                logger.error(f"No name to save {transfer.filename} under in {file_path.parent}: {e}")
                await self._fail_download(node_id, transfer, RECEIVE_ERROR_REASON)
                return
            try:
                os.replace(temp_path, final_path)
            except OSError as e:
                # On Windows a file held open elsewhere cannot be replaced
                logger.error(f"Cannot move {temp_path.name} into place: {e}")
                try:
                    final_path.unlink(missing_ok=True)  # the empty claim
                except OSError as unlink_error:
                    logger.warning("Could not remove the claimed name %s: %s", final_path, unlink_error)
                await self._fail_download(node_id, transfer, RECEIVE_ERROR_REASON)
                return
            if final_path != file_path:
                logger.info("%s was taken in %s; saved as %s",
                            file_path.name, file_path.parent, final_path.name)
            file_path = transfer.destination = final_path
            transfer.receive_path = None
            transfer.status = TransferStatus.COMPLETED
            logger.info(f"{'Screenshot' if is_image else 'File'} saved: {file_path}")
        else:
            computed_hash = "none"
            transfer.status = TransferStatus.COMPLETED
            logger.info(f"Screenshot received but not saved to disk (save_screenshots_to_disk=false): {transfer.filename}")

        if transfer.group_id:
            # From here a copy of this file offered again is `already_received`.
            self._remember_group_file(
                transfer.group_id, transfer.message_id, transfer.hash,
                bundle_message_id=transfer.bundle_message_id,
                attachment_index=transfer.attachment_index,
            )

        # Send FILE_COMPLETE
        await self._send_file_complete(node_id, {
            "transfer_id": transfer.transfer_id,
            "hash": computed_hash
        })

        # Broadcast to UI as chat message (receiver side)
        if self.local_api:
            import time
            # A group file that carries its author's message_id is noted under
            # it: when the author's signed record of it arrives, the merge
            # finds this note by that id and puts the record in its place.
            # Protect bundle lookup + attach/append/add_message + broadcast per (conversation, bundle_id)
            # so two attachments finishing concurrently never both add a new record for one bundle.
            import contextlib
            monitor_key = transfer.group_id if transfer.group_id else node_id
            conversation_monitor = (
                self.service._get_or_create_conversation_monitor(monitor_key)
                if self.service and hasattr(self.service, "_get_or_create_conversation_monitor")
                else None
            )
            lock_cm = (
                self._bundle_lock(monitor_key, transfer.bundle_message_id)
                if transfer.bundle_message_id
                else contextlib.nullcontext()
            )
            async with lock_cm:
                raw_bundle_id = transfer.bundle_message_id
                # For P2P unsolicited offers, transfer.message_id is None (bundle_message_id groups
                # them on receiver, never matched against local sent history by filename+size).
                author_id_candidate = transfer.message_id or raw_bundle_id
                if author_id_candidate:
                    message_id = author_id_candidate
                    used_random_id = False
                else:
                    message_id = hashlib.sha256(
                        f"{node_id}:file-received:{transfer.transfer_id}:{int(time.time() * 1000)}".encode()
                    ).hexdigest()[:16]
                    used_random_id = True

                my_node_id = getattr(self.p2p_manager, "node_id", None)

                def _is_own_record(rec: Dict[str, Any]) -> bool:
                    rec_sender = rec.get("sender_node_id")
                    if my_node_id and rec_sender == my_node_id:
                        return True
                    return rec.get("role") == "user" and rec_sender in (None, "", "user")

                existing_record = None
                existing_local_bundle = None
                finder = getattr(conversation_monitor, "find_file_record", None)
                bundle_finder = getattr(conversation_monitor, "find_local_file_record_by_message_id", None)
                is_local_fn = getattr(conversation_monitor, "_is_local_file_note", None)

                # Group offers & explicit FILE_REQUESTs can complete a synced record or requested slot.
                # Unsolicited P2P offers never match existing sent records (prevents peer overwriting ours).
                if (transfer.group_id or transfer.request_id) and callable(finder):
                    candidate_rec = finder(node_id, transfer.filename, transfer.size_bytes,
                                           transfer.hash, message_id=transfer.message_id)
                    if candidate_rec is not None and (transfer.request_id or not _is_own_record(candidate_rec)):
                        existing_record = candidate_rec
                        message_id = existing_record["id"]

                from ..signing import FILE_LEGACY, FILE_REJECTED, FILE_UNVERIFIED, FILE_VERIFIED, file_description_verdict
                bundle_described_author = (
                    transfer.file_description.get("sender_node_id")
                    if (
                        raw_bundle_id
                        and transfer.file_verdict == FILE_VERIFIED
                        and isinstance(transfer.file_description, dict)
                        and transfer.file_description.get("sender_node_id")
                        and transfer.file_description.get("message_id") == raw_bundle_id
                    )
                    else None
                )
                is_relayed_offer = bool(
                    transfer.group_id
                    and transfer.sender_node_id
                    and transfer.sender_node_id != node_id
                )
                if existing_record is None and raw_bundle_id and not transfer.request_id and callable(bundle_finder):
                    candidate = bundle_finder(raw_bundle_id)
                    if isinstance(candidate, dict) and callable(is_local_fn) and is_local_fn(candidate):
                        cand_sender = candidate.get("sender_node_id")
                        declared_count = candidate.get("bundle_attachment_count")
                        valid_declared = (
                            isinstance(declared_count, int)
                            and not isinstance(declared_count, bool)
                            and 1 <= declared_count <= MAX_BUNDLE_ATTACHMENTS
                        )
                        wrong_desc_id = (
                            transfer.file_description is not None
                            and transfer.file_verdict == FILE_VERIFIED
                            and transfer.file_description.get("message_id") != raw_bundle_id
                        )
                        author_ok = False
                        if wrong_desc_id:
                            author_ok = False
                        elif transfer.group_id:
                            cand_author = candidate.get("_bundle_author")
                            cand_direct = candidate.get("_bundle_direct_peer")
                            if cand_author:
                                author_ok = (bundle_described_author == cand_author) or (
                                    bundle_described_author is None
                                    and transfer.file_description is None
                                    and not is_relayed_offer
                                    and node_id == cand_author
                                )
                            elif bundle_described_author:
                                if cand_direct == bundle_described_author:
                                    candidate["_bundle_author"] = bundle_described_author
                                    author_ok = True
                                else:
                                    for prior_att in candidate.get("attachments") or ():
                                        prior_desc = prior_att.get("file_description") if isinstance(prior_att, dict) else None
                                        if (
                                            isinstance(prior_desc, dict)
                                            and prior_desc.get("message_id") == raw_bundle_id
                                            and prior_desc.get("sender_node_id") == bundle_described_author
                                            and file_description_verdict(prior_desc, transfer.group_id) == FILE_VERIFIED
                                        ):
                                            prior_att["file_verdict"] = FILE_VERIFIED
                                            candidate["_bundle_author"] = bundle_described_author
                                            author_ok = True
                                            break
                            else:
                                # Neither offer carried a verified author proof: allow append only when
                                # both arrived directly (not relayed) over the same proved peer connection.
                                author_ok = (
                                    transfer.file_description is None
                                    and not is_relayed_offer
                                    and cand_direct is not None
                                    and node_id == cand_direct
                                )
                        else:
                            # 1:1 P2P: require same verified peer socket and matching bundle description id if signed.
                            author_ok = cand_sender == node_id

                        if not _is_own_record(candidate) and valid_declared and author_ok:
                            existing_local_bundle = candidate
                            message_id = candidate["id"]

                # Get sender name from peer metadata
                sender_name = node_id
                if self.service and hasattr(self.service, 'peer_metadata'):
                    sender_name = self.service.peer_metadata.get(node_id, {}).get("name") or node_id
                # An agent's file is the agent's here too, by its node's signature. That
                # signature, unlike the offer's bare `sender_node_id`, also credits the
                # author's node when a relay handed the file over.
                credited_node_id = node_id
                agent_fields: Dict[str, Any] = {}
                agent = verified_file_sender(transfer)
                if agent is not None:
                    credited_node_id = agent["sender_node_id"]
                    sender_name = agent["sender_name"]
                    agent_fields = {"sender_type": agent["sender_type"],
                                    "agent_owner": agent["agent_owner"]}

                size_mb = round(transfer.size_bytes / (1024 * 1024), 2)

                attachment = {
                    "type": "image" if is_image else ("voice" if is_voice else "file"),
                    "filename": transfer.filename,
                    "size_bytes": transfer.size_bytes,
                    "size_mb": size_mb,
                    "hash": transfer.hash,
                    "mime_type": transfer.mime_type,
                    "transfer_id": transfer.transfer_id,
                    "status": "completed"
                }
                described_record = bool(
                    transfer.file_verdict == FILE_VERIFIED and transfer.group_id
                    and transfer.file_description
                    and transfer.file_description.get("message_id") == transfer.message_id)
                if transfer.request_id and (
                        (not transfer.requested_hash and not described_record)
                        or transfer.file_verdict == FILE_UNVERIFIED):
                    attachment["content_verified"] = False
                if transfer.file_description and transfer.file_verdict in (FILE_VERIFIED, FILE_UNVERIFIED):
                    attachment["file_description"] = transfer.file_description
                    attachment["file_verdict"] = transfer.file_verdict
                elif transfer.file_verdict == FILE_REJECTED:
                    attachment["file_verdict"] = FILE_REJECTED
                elif not transfer.file_description and not transfer.request_id:
                    attachment["file_verdict"] = FILE_LEGACY

                if not is_image and not is_voice and save_to_disk and file_path:
                    attachment["file_path"] = str(file_path)

                if is_image:
                    if save_to_disk:
                        attachment["file_path"] = str(file_path)
                    if transfer.image_metadata:
                        attachment["dimensions"] = transfer.image_metadata.get("dimensions", {})
                        attachment["thumbnail"] = transfer.image_metadata.get("thumbnail_base64", "")
                        apply_received_vision(attachment, transfer)
                elif transfer.image_metadata and not is_voice:
                    apply_received_vision(attachment, transfer)

                if is_voice:
                    if file_path:
                        attachment["file_path"] = str(file_path)
                    if transfer.voice_metadata:
                        attachment["voice_metadata"] = transfer.voice_metadata

                caption_text = ""
                if is_image and transfer.image_metadata:
                    caption_text = transfer.image_metadata.get("text", "")
                elif not is_image and not is_voice and transfer.text:
                    caption_text = transfer.text

                attachment_index = None
                merged_live_bundle = False
                if existing_record is not None:
                    attachment = conversation_monitor.attach_received_file(existing_record, attachment)
                    attachment_index = next(
                        (i for i, att in enumerate(existing_record.get("attachments") or ())
                         if att is attachment), None)
                    logger.info("Completed the sender's record %s with the received %s",
                                message_id, transfer.filename)
                elif existing_local_bundle is not None and hasattr(conversation_monitor, "append_received_attachment"):
                    appended_idx = conversation_monitor.append_received_attachment(
                        existing_local_bundle, attachment, transfer.attachment_index
                    )
                    if appended_idx is not None:
                        attachment_index = appended_idx
                        merged_live_bundle = True
                        if bundle_described_author and not existing_local_bundle.get("_bundle_author"):
                            existing_local_bundle["_bundle_author"] = bundle_described_author
                        logger.info("Appended attachment %s (index %s) to live bundle record %s",
                                    transfer.filename, attachment_index, message_id)
                    else:
                        # Slot collision / cap exceeded / mismatch: isolate into its own fresh record.
                        existing_local_bundle = None
                        used_random_id = True
                        message_id = hashlib.sha256(
                            f"{node_id}:file-received:{transfer.transfer_id}:{time.time_ns()}".encode()
                        ).hexdigest()[:16]

                if existing_record is None and existing_local_bundle is None:
                    # Never reuse an existing conversation record id (e.g. a peer reusing our or another user's id).
                    existing_ids = getattr(conversation_monitor, "message_ids", ())
                    if (
                        conversation_monitor is not None
                        and not used_random_id
                        and (message_id in existing_ids or (callable(bundle_finder) and bundle_finder(message_id) is not None))
                    ):
                        used_random_id = True
                        message_id = hashlib.sha256(
                            f"{node_id}:file-received:{transfer.transfer_id}:{time.time_ns()}".encode()
                        ).hexdigest()[:16]
                    if raw_bundle_id and not used_random_id and isinstance(transfer.attachment_index, int):
                        attachment_index = transfer.attachment_index

                message_event = {
                    "sender_node_id": credited_node_id,
                    "sender_name": sender_name,
                    **agent_fields,
                    "text": caption_text,
                    "message_id": message_id,
                    "attachments": [attachment]
                }
                if attachment_index is not None:
                    message_event["attachment_index"] = attachment_index
                if transfer.reply_to_message_id:
                    message_event["reply_to_message_id"] = transfer.reply_to_message_id
                if merged_live_bundle:
                    message_event["merge_attachment"] = True

                if transfer.group_id:
                    message_event["group_id"] = transfer.group_id
                    await self.local_api.broadcast_event("group_file_received", message_event)
                else:
                    await self.local_api.broadcast_event("new_p2p_message", message_event)
                logger.debug(f"Broadcasted {'image' if is_image else 'voice' if is_voice else 'file'} received message to UI: {transfer.filename}")

                completion_event = {
                    "transfer_id": transfer.transfer_id,
                    "node_id": node_id,
                    "filename": transfer.filename,
                    "size_bytes": transfer.size_bytes,
                    "size_mb": size_mb,
                    "direction": "download",
                    "hash": transfer.hash,
                    "mime_type": transfer.mime_type,
                    "status": "completed"
                }
                if save_to_disk:
                    completion_event["file_path"] = str(file_path)
                if transfer.group_id:
                    completion_event["group_id"] = transfer.group_id
                await self.local_api.broadcast_event("file_transfer_complete", completion_event)

                if transfer.request_id:
                    await self.file_requests.received(transfer.request_id, attachment, attachment_index)

                if conversation_monitor and existing_record is None and existing_local_bundle is None:
                    if is_voice:
                        message_content = f"Received voice message: {transfer.filename} ({size_mb} MB)"
                    elif raw_bundle_id and not used_random_id and caption_text:
                        message_content = caption_text
                    elif is_image:
                        message_content = f"Received screenshot: {transfer.filename} ({size_mb} MB)"
                    elif caption_text:
                        message_content = caption_text
                    else:
                        message_content = f"Received file: {transfer.filename} ({size_mb} MB)"

                    if agent is not None:
                        # As a group text's: decided once, from the group as it is now.
                        from ..author_kind import arrival_author_kind
                        manager = getattr(self.service, "group_manager", None)
                        agent_fields["author_kind"] = arrival_author_kind(
                            manager.get_group(transfer.group_id) if manager else None,
                            credited_node_id, sender_name, agent_fields["sender_type"])
                    conversation_monitor.add_message(
                        "assistant", message_content, [attachment],
                        timestamp=datetime.now(timezone.utc).isoformat(),
                        sender_node_id=credited_node_id,
                        sender_name=sender_name,
                        message_id=message_id,
                        reply_to_message_id=transfer.reply_to_message_id,
                        **agent_fields,
                    )
                    if raw_bundle_id and not used_random_id and hasattr(conversation_monitor, "note_received_attachment_slot"):
                        conversation_monitor.note_received_attachment_slot(
                            message_id, attachment, transfer.attachment_index, transfer.attachment_count,
                        )
                        rec_obj = bundle_finder(message_id) if callable(bundle_finder) else None
                        if isinstance(rec_obj, dict):
                            if bundle_described_author:
                                rec_obj["_bundle_author"] = bundle_described_author
                            elif not is_relayed_offer:
                                rec_obj["_bundle_direct_peer"] = node_id
                    remember = getattr(conversation_monitor, "note_local_file_record", None)
                    if (transfer.group_id or (raw_bundle_id and not used_random_id)) and callable(remember):
                        try:
                            remember(message_id, random_id=used_random_id)
                        except TypeError:
                            remember(message_id)
                    logger.debug(f"Added received {attachment['type']} to conversation history: {transfer.filename}")

        # Auto-transcribe voice messages if enabled (v0.13.2+ recipient-side)
        if is_voice and transfer.voice_metadata and save_to_disk:
            # The module's asyncio: an `import asyncio` here made the name local
            # to the whole method, and the relay below raised on every file.
            asyncio.create_task(
                self.service._maybe_transcribe_voice_message(
                    transfer_id=transfer.transfer_id,
                    node_id=node_id,
                    file_path=file_path,
                    voice_metadata=transfer.voice_metadata,
                    is_sender=False,  # Recipient-side transcription
                    group_id=transfer.group_id
                )
            )

        # Relay a group file to the members its author may not reach (star
        # topology). Once per file: the key, not the transfer, decides, because
        # every relay is a new transfer and keying on that relayed one file
        # around a full mesh for as long as everyone stayed online.
        blocked_author = (
            transfer.group_id and transfer.sender_node_id
            and is_blocked_by(getattr(self.service, "firewall", None), transfer.sender_node_id)
        )
        if blocked_author:
            logger.info("Group file %s in %s is by blocked node %s: kept, not relayed",
                        transfer.filename, transfer.group_id, transfer.sender_node_id)
        # Not a file this node asked for: it is an old file of the group, not a
        # new one the star needs carried, and a member that lacks it asks too.
        if (transfer.group_id and save_to_disk and file_path and file_path.exists()
                and not blocked_author and not transfer.request_id
                and self.service and hasattr(self.service, 'group_manager')):
            file_key = self._offer_key(
                transfer.group_id, transfer.message_id, transfer.hash,
                bundle_message_id=transfer.bundle_message_id,
                attachment_index=transfer.attachment_index,
            )
            relay_key = f"relay:{file_key or transfer.transfer_id}"
            if relay_key not in self._group_files_held:
                self._group_files_held[relay_key] = None
                group = self.service.group_manager.get_group(transfer.group_id)
                if group:
                    kind = "voice" if is_voice else "image" if is_image else "file"
                    for member_id in group.members:
                        if member_id == self.p2p_manager.node_id:
                            continue
                        if member_id == node_id:  # the hop it came from
                            continue
                        if member_id == transfer.sender_node_id:  # its author
                            continue
                        if member_id in self.p2p_manager.peers:
                            asyncio.create_task(self._relay_group_file(member_id, file_path, transfer, kind))

        # Cleanup: leaving the table releases the receive (the file is already renamed)
        self.active_transfers.pop(transfer.transfer_id, None)
        logger.debug(f"Cleaned up completed download transfer: {transfer.transfer_id}")

    async def _relay_group_file(self, member_id: str, file_path: Path,
                                received: FileTransfer, kind: str) -> None:
        """Offer a received group file to one member, under the identity it came with.

        Runs as its own task, so a refusal here (the upload cap, a dropped
        peer) is logged here: raised, it surfaced only as "Task exception was
        never retrieved".
        """
        from ..signing import FILE_VERIFIED
        # The author's description, byte for byte, never signed again here, and
        # only one that holds here: an unverified one may be a stranger's junk
        # under the author's name, and passed on it would have the next member
        # refuse this copy (found in review by a fresh subagent, 2026-11-20).
        # Checked again, since the certificate may have come since the receive.
        description = None
        if received.file_description and (
                received.file_verdict == FILE_VERIFIED
                or self.file_description_verdict_now(received.node_id, received) == FILE_VERIFIED):
            description = received.file_description
            received.file_verdict = FILE_VERIFIED
        try:
            # Passed on only where it holds here, as the description is.
            file_sender = verified_file_sender(received) if description else None
            await self.send_file(
                node_id=member_id,
                file_path=file_path,
                group_id=received.group_id,
                image_metadata=received.image_metadata,
                voice_metadata=received.voice_metadata,
                message_id=received.message_id,
                sender_node_id=received.sender_node_id,
                group_relay=True,
                text=received.text,
                reply_to_message_id=received.reply_to_message_id,
                filename=received.filename,  # the copy here may be under `_N`
                file_description=description,
                **({"file_sender": file_sender} if file_sender else {}),
                bundle_message_id=received.bundle_message_id,
                attachment_index=received.attachment_index,
                attachment_count=received.attachment_count,
                attachment_list=received.attachment_list,
            )
            logger.info("Relayed group %s %s to %s", kind, received.filename, member_id[:20])
        except Exception as e:  # noqa: BLE001 - one member's failure ends only its relay
            logger.warning("Could not relay group %s %s to %s: %s",
                           kind, received.filename, member_id[:20], e)

    async def handle_file_complete(self, node_id: str, payload: dict):
        """
        Handle FILE_COMPLETE from receiver - transfer finished.

        Args:
            node_id: Receiver node ID
            payload: FILE_COMPLETE payload
        """
        transfer_id = payload["transfer_id"]
        transfer = self.active_transfers.get(transfer_id)

        if not transfer:
            logger.warning(f"FILE_COMPLETE for unknown transfer: {transfer_id}")
            return

        transfer.status = TransferStatus.COMPLETED
        logger.info(f"File transfer completed: {transfer.filename}")

        # Note: FileCompleteHandler broadcasts new_p2p_message and file_transfer_complete
        # for upload direction, so we don't duplicate broadcasts here

        # Cleanup. Leaving the table deletes a screenshot that is not kept, when
        # this was the last upload of it: a group fan-out deleted it on the first
        # member's completion, and the members still to be sent got nothing.
        del self.active_transfers[transfer_id]  # Remove from active transfers
        logger.debug(f"Cleaned up completed upload transfer: {transfer_id}")

    async def cancel_transfer(self, transfer_id: str, reason: str = "user_cancelled"):
        """
        Cancel active transfer.

        Args:
            transfer_id: Transfer to cancel
            reason: Cancellation reason
        """
        transfer = self.active_transfers.get(transfer_id)
        if not transfer:
            logger.warning(f"Cannot cancel unknown transfer: {transfer_id}")
            return

        # Declining an offer that was put to the user: the sender learns why
        # rather than seeing a bare cancel (its UI shows `denial_reason`).
        denial_reason = None
        if transfer.awaiting_permission and transfer.direction == "download":
            denial_reason = ASKED_OFFER_DECLINED_TEXT

        transfer.status = TransferStatus.CANCELLED
        transfer.end_reason = reason
        if transfer.direction == "upload":
            transfer.withdrawn = True
            self._in_background(asyncio.to_thread(forget_sent_file, transfer_id))
        await self._send_file_cancel(transfer.node_id, transfer_id, reason, denial_reason)

        # Cleanup
        self.active_transfers.pop(transfer_id, None)
        logger.info(f"Transfer cancelled: {transfer_id} (reason: {reason})")

    async def _send_file_cancel(self, node_id: str, transfer_id: str, reason: str,
                                denial_reason: Optional[str] = None):
        """Send FILE_CANCEL message to peer (gracefully handles disconnected peer)."""
        payload = {"transfer_id": transfer_id, "reason": reason}
        self._cancels_sent[transfer_id] = (_monotonic(), reason)
        if len(self._cancels_sent) > CANCEL_MEMORY_MAX:
            del self._cancels_sent[next(iter(self._cancels_sent))]
        if denial_reason:
            payload["denial_reason"] = denial_reason
        try:
            await self.p2p_manager.send_message_to_peer(node_id, {
                "command": "FILE_CANCEL",
                "payload": payload
            })
        except OSError:  # ConnectionError, or the socket error of a link that is just dying
            # Peer already disconnected, no need to send FILE_CANCEL
            logger.debug(f"Could not send FILE_CANCEL to {node_id} (already disconnected)")

    async def _send_chunk_retry_request(self, node_id: str, transfer_id: str, chunk_index: int):
        """
        Send FILE_CHUNK_RETRY request to sender (v0.11.1).

        Args:
            node_id: Sender node ID
            transfer_id: Transfer identifier
            chunk_index: Index of chunk to retry
        """
        logger.info(f"Requesting retry for chunk {chunk_index} of transfer {transfer_id}")
        try:
            await self.p2p_manager.send_message_to_peer(node_id, {
                "command": "FILE_CHUNK_RETRY",
                "payload": {
                    "transfer_id": transfer_id,
                    "chunk_index": chunk_index
                }
            })
        except OSError:  # ConnectionError, or the socket error of a link that is just dying
            # Peer disconnected during transfer, retry request not needed
            logger.debug(f"Could not send FILE_CHUNK_RETRY to {node_id} (already disconnected)")

    async def handle_file_chunk_retry(self, node_id: str, payload: dict):
        """
        Handle FILE_CHUNK_RETRY request - resend specific chunk (v0.11.1), or, when
        a lost connection stopped the upload, go on with everything from that chunk.

        Args:
            node_id: Receiver node ID requesting retry
            payload: Contains transfer_id, chunk_index
        """
        transfer_id = payload["transfer_id"]
        chunk_index = payload["chunk_index"]

        transfer = self.active_transfers.get(transfer_id)
        if not transfer or transfer.direction != "upload" or transfer.node_id != node_id:
            # One cancelled while the peer was away: it has not heard of that
            await self._stray_chunk(node_id, transfer_id, "FILE_CHUNK_RETRY", "upload")
            return
        if (not isinstance(chunk_index, int) or isinstance(chunk_index, bool)
                or not 0 <= chunk_index < transfer.total_chunks):
            logger.warning(f"FILE_CHUNK_RETRY index {chunk_index!r} out of range for {transfer_id}")
            return

        if transfer.status == TransferStatus.PENDING:
            # Only a receiver that accepted asks for chunks: its FILE_ACCEPT went into a
            # connection that was being replaced.
            await self.handle_file_accept(node_id, transfer_id)
            return
        if transfer.status == TransferStatus.TRANSFERRING and transfer.unsent_from is None:
            return  # accepted a moment ago: the stream is about to start from the first chunk

        waiting = transfer.reconnect_wait is not None and transfer.stream is None
        if transfer.status == TransferStatus.TRANSFERRING and transfer.unsent_from is not None and (
                waiting or self._peer_of(node_id) is not transfer.link):
            if transfer.asks_in_vain(chunk_index):
                self._stop_reconnect_wait(transfer)
                transfer.stream = None
                transfer.status = TransferStatus.FAILED
                logger.warning("Upload %s to %s ends: %d connections in a row took no chunk",
                               transfer.filename, node_id[:20], MAX_FRUITLESS_ASKS)
                await self._end_failed_upload(transfer, "send_error")
                return
            logger.info("Upload %s to %s goes on from chunk %d of %d",
                        transfer.filename, node_id[:20], chunk_index, transfer.total_chunks)
            await self._stream_chunks(node_id, transfer, chunk_index)
            return
        if transfer.stream is not None and chunk_index >= transfer.unsent_from:
            return  # its turn in the running stream has not come yet

        logger.info(f"Resending chunk {chunk_index} for transfer {transfer_id}")
        # A chunk asked again is a loss: the window halves (chunk_window.py),
        # once per loss event — one stall round re-asks up to
        # RECEIVE_REASK_BATCH chunks, and that is one loss, not 64.
        if transfer.window is not None:
            transfer.window.on_error()
        # One re-asked chunk at a time per transfer: a receiver re-asks up to
        # RECEIVE_REASK_BATCH at once, and each handler used to read and
        # encode its chunk before waiting to send it - 64 chunks of 4 MiB in
        # memory together.
        if transfer.resend_lock is None:
            transfer.resend_lock = asyncio.Lock()

        try:
            async with transfer.resend_lock:
                # Read and send the specific chunk; read and framed off the loop
                with self.using_file(transfer.file_path):
                    ((_, nbytes, frame),) = await asyncio.to_thread(
                        self._read_chunk_frames, transfer, chunk_index, 1)

                    if not nbytes:
                        logger.error(f"Failed to read chunk {chunk_index} from {transfer.file_path}")
                        return

                    # On the data lane, behind chat, like the stream itself
                    window = transfer.window
                    await self._send_data_window(
                        node_id, [frame], lambda: True,
                        drain_timeout_s=window.drain_timeout_s(nbytes) if window else None)

                    logger.debug(f"Resent chunk {chunk_index}/{transfer.total_chunks} for {transfer.filename}")

        except Exception as e:
            logger.error(f"Error resending chunk {chunk_index}: {e}", exc_info=True)
        finally:
            self._release_upload(transfer)

    async def handle_file_cancel(self, node_id: str, payload: dict, denial_reason: Optional[str] = None):
        """Handle FILE_CANCEL from peer. `denial_reason`: its sentence, bounded by the handler."""
        transfer_id = payload["transfer_id"]
        reason = payload.get("reason", "unknown")

        transfer = self.active_transfers.get(transfer_id)
        if transfer:
            transfer.status = TransferStatus.CANCELLED
            transfer.end_reason = str(reason)[:_MAX_IDENTITY_CHARS]
            transfer.end_denial_reason = denial_reason
            if reason == ALREADY_RECEIVED_REASON:
                # Not a failure: the peer has this file already.
                logger.info(f"Peer already has {transfer.filename}, offer withdrawn: {transfer_id}")
            elif reason == NO_ANSWER_REASON:
                # Not a failure either: nobody answered the offer in time. On an
                # upload this frees the slot; on a download it drops the offer a
                # sender gave up on.
                logger.info(f"Offer {transfer_id} ({transfer.filename}) expired unanswered, peer sent {reason}")
            else:
                logger.info(f"Transfer cancelled by peer: {transfer_id} (reason: {reason})")
            del self.active_transfers[transfer_id]

    async def _check_file_transfer_permission(
        self,
        node_id: str,
        file_path_or_name: any = None,
        size_bytes: int = None,
        mime_type: str = None
    ) -> tuple:
        """`_file_transfer_decision` folded to `(allowed, error_message)` for a
        caller that cannot ask the user: an ASK is a no here (fail closed)."""
        decision = await self._file_transfer_decision(node_id, file_path_or_name, size_bytes, mime_type)
        if decision.outcome == FILE_TRANSFER_ALLOW:
            return (True, None)
        return (False, decision.reason or FIREWALL_DENIED_TEXT)

    def _on_proved_connection(self, node_id: str) -> bool:
        """The live connection to `node_id` has its key proved (direct TLS),
        the line the gateway draws for serving peer inference."""
        proved, _connection_type = peer_proof(getattr(self.p2p_manager, "peers", None), node_id)
        return proved is True

    async def _file_transfer_decision(
        self,
        node_id: str,
        file_path_or_name: any = None,
        size_bytes: int = None,
        mime_type: str = None
    ) -> FileTransferDecision:
        """
        Allow, deny or ask for an offer from `node_id`, in the order above
        FILE_TRANSFER_ALLOW. The deciding entry's size and MIME limits apply;
        an ASK has none, because the user sees the file.

        Args:
            node_id: Peer node ID
            file_path_or_name: Path object (for upload) or filename string (for download)
            size_bytes: File size in bytes (optional, for downloads)
            mime_type: MIME type (optional, for downloads)
        """
        file_transfer_rules = self.firewall.rules.get('file_transfer', {}) or {}

        entry = None
        basis = "none"
        node_rules = (file_transfer_rules.get('nodes') or {}).get(node_id, {})
        if node_rules:
            entry, basis = node_rules, "node"
        else:
            group_rules = file_transfer_rules.get('groups') or {}
            for group_name in self.firewall._get_groups_for_node(node_id):
                if group_name in group_rules:
                    entry, basis = group_rules[group_name], "group"
                    break  # the first group with an entry decides, deny included

        if entry is None and self._on_proved_connection(node_id):
            entry = file_transfer_rules.get(
                FILE_TRANSFER_PROVED_CONNECTION_KEY, FILE_TRANSFER_PROVED_CONNECTION_DEFAULT
            )
            basis = FILE_TRANSFER_PROVED_CONNECTION_KEY

        if entry is None:
            reason = f"No File Transfer rule names {node_id}"
            logger.info(f"File transfer from {node_id} is put to the user: {reason}")
            return FileTransferDecision(FILE_TRANSFER_ASK, reason, basis)

        if not isinstance(entry, dict):
            entry = {}  # a hand-edited non-entry decides nothing but deny
        if basis == FILE_TRANSFER_PROVED_CONNECTION_KEY and entry.get('file_transfer.allow') == FILE_TRANSFER_ASK:
            # "Proved" says the peer holds its key, not that anyone knows it: the
            # entry has no answer for this sender, so the user is asked. Only this
            # entry takes the value; on a node or group entry anything but "allow"
            # still reads as a refusal.
            reason = f"{node_id} is on a direct connection and the direct-connection rule says ask"
            logger.info(f"File transfer from {node_id} is put to the user: {reason}")
            return FileTransferDecision(FILE_TRANSFER_ASK, reason, basis)
        allowed = entry.get('file_transfer.allow', 'deny') == 'allow'
        max_size_mb = entry.get('file_transfer.max_size_mb')
        allowed_types = entry.get('file_transfer.allowed_mime_types', ['*'])

        if not allowed:
            error_msg = FIREWALL_DENIED_TEXT
            logger.warning(f"{error_msg} for {node_id} (by its {basis} entry)")
            return FileTransferDecision(FILE_TRANSFER_DENY, error_msg, basis)

        # Get size and mime type
        if isinstance(file_path_or_name, Path):
            # Upload case
            size_mb = file_path_or_name.stat().st_size / (1024 * 1024)
            mime_type = self._detect_mime_type(file_path_or_name)
        else:
            # Download case
            if size_bytes is not None:
                size_mb = size_bytes / (1024 * 1024)
            else:
                size_mb = 0
            if mime_type is None:
                mime_type = "application/octet-stream"

        # Check per-peer size limit (optional)
        # Note: max_size_mb = 0 means unlimited (no limit)
        if max_size_mb and max_size_mb > 0 and size_mb > max_size_mb:
            error_msg = f"File too large: {size_mb:.1f} MB exceeds {max_size_mb} MB limit"
            logger.warning(f"{error_msg} for {node_id}")
            return FileTransferDecision(FILE_TRANSFER_DENY, error_msg, basis)

        # Check MIME type restrictions (optional)
        if allowed_types and "*" not in allowed_types:
            if not any(self._mime_match(mime_type, pattern) for pattern in allowed_types):
                error_msg = f"File type '{mime_type}' not allowed (allowed: {', '.join(allowed_types)})"
                logger.warning(f"{error_msg} for {node_id}")
                return FileTransferDecision(FILE_TRANSFER_DENY, error_msg, basis)

        return FileTransferDecision(FILE_TRANSFER_ALLOW, None, basis)

    def _detect_mime_type(self, file_path: Path) -> str:
        """Detect MIME type from file extension."""
        import mimetypes
        mime_type, _ = mimetypes.guess_type(str(file_path))
        return mime_type or "application/octet-stream"

    def _mime_match(self, mime_type: str, pattern: str) -> bool:
        """Check if MIME type matches pattern (e.g., 'image/*')."""
        if pattern == "*":
            return True
        if pattern.endswith("/*"):
            return mime_type.startswith(pattern[:-2])
        return mime_type == pattern

    def get_transfer_progress(self, transfer_id: str) -> Optional[tuple[int, int]]:
        """
        Get transfer progress.

        Args:
            transfer_id: Transfer to check

        Returns:
            Tuple of (chunks_done, total_chunks) or None if not found
        """
        transfer = self.active_transfers.get(transfer_id)
        if not transfer:
            return None
        return (len(transfer.chunks_received), transfer.total_chunks)

    def cleanup_completed_transfers(self):
        """Remove completed/failed/cancelled transfers from active list."""
        to_remove = [
            tid for tid, t in self.active_transfers.items()
            if t.status in (TransferStatus.COMPLETED, TransferStatus.FAILED, TransferStatus.CANCELLED)
        ]
        for tid in to_remove:
            del self.active_transfers[tid]
        if to_remove:
            logger.debug(f"Cleaned up {len(to_remove)} completed transfers")
