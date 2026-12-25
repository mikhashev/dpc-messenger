"""Message events: reactions, read marks, edits and deletions of group records.

A group record is signed by its author and never changes. What people do to it
afterwards is a separate object, an event, signed by whoever made the change and
laid over the record by each node that holds both. The record stays as its author
wrote it; an edit is shown, not applied to it.

The rules live here, apart from the transport, so one function decides whether an
event counts and the same decision is made for an event this node makes, one it
receives live, and one it replays from its own file.
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

REACTION = "reaction"
READ = "read"
EDIT = "edit"
DELETE = "delete"
EVENT_TYPES = (REACTION, READ, EDIT, DELETE)

MAX_REACTIONS_PER_USER = 3
MAX_EMOJI_CHARS = 32
MAX_EDIT_CHARS = 65536
MAX_ID_CHARS = 128
MAX_SIGNATURE_CHARS = 2048
# An index past what a JavaScript number holds exactly is no index
MAX_INDEX = 2 ** 53 - 1
# Reactions of one actor to records this node does not hold. Some are honest, an event can come
# before its record; without a bound a member could fill the store with made-up ids.
MAX_UNHELD_REACTIONS = 500
# The file is rewritten to the winning events when it holds this many superseded ones, at load and while running
COMPACT_AFTER = 1000
# A timestamp ahead of the clock would win every later tie for good.
MAX_CLOCK_SKEW = timedelta(minutes=5)

EVENTS_FILE = "message_events.jsonl"

APPLIED = "applied"
DUPLICATE = "duplicate"
STALE = "stale"

VERIFIED = "verified"
UNVERIFIED = "unverified"
REJECTED = "rejected"

SIGNATURE_FIELDS = {"event_hash": MAX_ID_CHARS, "signature": MAX_SIGNATURE_CHARS,
                    "event_preimage_version": MAX_ID_CHARS}


class EventRefused(ValueError):
    """The event does not count: malformed, from a non-member, or not its author's to make."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS


def clean_reply_to(value: Any) -> Optional[str]:
    """The record a post answers, or None. It is a pointer, so anything but an id is dropped."""
    return value if _is_id(value) else None


def clean_data(event_type: str, data: Any, target_message_id: str) -> Dict[str, Any]:
    """The type's payload in its one accepted shape, or EventRefused."""
    if not isinstance(data, dict):
        raise EventRefused("event data is not an object")
    if event_type == REACTION:
        emojis = data.get("emojis")
        if not isinstance(emojis, list) or len(emojis) > MAX_REACTIONS_PER_USER:
            raise EventRefused("a reaction carries a list of at most %d emoji" % MAX_REACTIONS_PER_USER)
        cleaned: List[str] = []
        for emoji in emojis:
            if not isinstance(emoji, str) or not emoji or len(emoji) > MAX_EMOJI_CHARS:
                raise EventRefused("an emoji is 1 to %d characters" % MAX_EMOJI_CHARS)
            if emoji not in cleaned:
                cleaned.append(emoji)
        return {"emojis": cleaned}
    if event_type == READ:
        index = data.get("up_to_msg_index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= MAX_INDEX:
            raise EventRefused("a read mark carries a whole msg_index")
        cleaned: Dict[str, Any] = {"up_to_msg_index": index}
        # The record's id where the writer had one: an index is each node's own count of a direct chat
        message_id = clean_reply_to(data.get("up_to_message_id"))
        if message_id:
            cleaned["up_to_message_id"] = message_id
        return cleaned
    if event_type == EDIT:
        text = data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_EDIT_CHARS:
            raise EventRefused("an edit carries 1 to %d characters" % MAX_EDIT_CHARS)
        return {"text": text}
    if event_type == DELETE:
        return {}
    raise EventRefused("unknown event type")


def sign_event(
    *,
    conversation_id: str,
    event_type: str,
    target_message_id: str,
    data: Dict[str, Any],
    actor_node_id: str,
    event_id: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> Dict[str, Any]:
    """A signed event, or one without signature fields when this node has no key.

    Without fields a receiver counts it as `unverified`, which it accepts from a
    transport-proven peer and shows as such; half a set would look signed and fail.
    """
    from dpc_protocol.message_signing import EVENT_PREIMAGE_VERSION, event_content_hash
    from .signing import node_signer

    event = {
        "event_id": event_id or str(uuid.uuid4()),
        "conversation_id": conversation_id,
        "event_type": event_type,
        "target_message_id": target_message_id or "",
        "actor_node_id": actor_node_id,
        "timestamp": timestamp or now_iso(),
        "data": clean_data(event_type, data, target_message_id),
    }
    signer = node_signer()
    if signer is None or signer.node_id != actor_node_id:
        return event
    content_hash = event_content_hash(**_hash_fields(event))
    try:
        event["signature"] = signer.sign_commit(content_hash)
    except Exception as e:  # noqa: BLE001 - an unusable key is not a crash
        logger.warning("Could not sign event %s: %s", event["event_id"][:8], e)
        return event
    event["event_hash"] = content_hash
    event["event_preimage_version"] = EVENT_PREIMAGE_VERSION
    return event


def _hash_fields(event: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "conversation_id": event.get("conversation_id"),
        "event_id": event.get("event_id"),
        "event_type": event.get("event_type"),
        "target_message_id": event.get("target_message_id"),
        "actor_node_id": event.get("actor_node_id"),
        "timestamp": event.get("timestamp"),
        "data": event.get("data"),
    }


def event_verdict(event: Dict[str, Any]) -> str:
    """VERIFIED / UNVERIFIED / REJECTED, as a vote's and a file description's are.

    Checked against the actor's certificate, so an event signed by anyone else is
    rejected; the preimage carries the conversation, so one replayed into another
    group is rejected. UNVERIFIED is a signature this node has no certificate to
    check yet, or none at all.
    """
    from dpc_protocol.commit_integrity import CommitSigner
    from dpc_protocol.crypto import is_valid_node_id
    from dpc_protocol.message_signing import EVENT_PREIMAGE_VERSION, event_content_hash

    signature = event.get("signature")
    if not signature or event.get("event_preimage_version") != EVENT_PREIMAGE_VERSION:
        return UNVERIFIED
    actor = event.get("actor_node_id")
    if not is_valid_node_id(actor):
        return REJECTED
    try:
        content_hash = event_content_hash(**_hash_fields(event))
        if event.get("event_hash") not in (None, content_hash):
            return REJECTED
        result = CommitSigner.verify_signature(actor, content_hash, signature)
    except Exception as e:  # noqa: BLE001 - bad base64, unreadable certificate
        logger.warning("Event check failed for %s: %s", str(actor)[:20], e)
        return REJECTED
    if result is True:
        return VERIFIED
    if result is None:
        return UNVERIFIED
    return REJECTED


def check_shape(event: Any, conversation_id: str) -> Dict[str, Any]:
    """The event's own fields with its payload cleaned, or EventRefused. Authority is `apply`'s."""
    if not isinstance(event, dict):
        raise EventRefused("event is not an object")
    if event.get("conversation_id") != conversation_id:
        raise EventRefused("event is for another conversation")
    if not _is_id(event.get("event_id")) or not _is_id(event.get("actor_node_id")):
        raise EventRefused("event has no id or actor")
    event_type = event.get("event_type")
    if event_type not in EVENT_TYPES:
        raise EventRefused("unknown event type")
    target = event.get("target_message_id") or ""
    if event_type == READ:
        target = ""
    elif not _is_id(target):
        raise EventRefused("event has no target message")
    moment = _parse_time(event.get("timestamp"))
    if moment is None:
        raise EventRefused("event has no timestamp")
    if moment > datetime.now(timezone.utc) + MAX_CLOCK_SKEW:
        raise EventRefused("event is dated in the future")
    cleaned = {
        "event_id": event["event_id"],
        "conversation_id": conversation_id,
        "event_type": event_type,
        "target_message_id": target,
        "actor_node_id": event["actor_node_id"],
        "timestamp": event["timestamp"],
        "data": clean_data(event_type, event.get("data"), target),
    }
    for field, longest in SIGNATURE_FIELDS.items():
        value = event.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > longest:
            raise EventRefused("event has a malformed signature")
        cleaned[field] = value
    return cleaned


def _newer(candidate: Dict[str, Any], held: Optional[Dict[str, Any]]) -> bool:
    if held is None:
        return True
    return (candidate["timestamp"], candidate["event_id"]) > (held["timestamp"], held["event_id"])


class EventStore:
    """The events of one conversation and the state they add up to.

    Per key the latest event wins, ties broken by event id, so every node that
    holds the same set of events shows the same state whatever order they came in.
    """

    def __init__(self, conversation_id: str, directory: Optional[Path] = None):
        self.conversation_id = conversation_id
        self._file = Path(directory) / EVENTS_FILE if directory else None
        # actor -> the records it reacted to that this node did not hold then; an actor is counted
        # from the reactions kept here when it first needs the bound, so a restart does not start it over
        self._unheld: Dict[str, set] = {}
        # key -> the winning event
        self._reactions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._reads: Dict[str, Dict[str, Any]] = {}
        self._edits: Dict[str, Dict[str, Any]] = {}
        self._deleted: Dict[str, Dict[str, Any]] = {}
        # lines of the file that no longer count
        self._superseded = 0
        self._load()

    def _load(self) -> None:
        if not self._file or not self._file.exists():
            return
        try:
            lines = self._file.read_text(encoding="utf-8").splitlines()
        except OSError as e:
            logger.error("Could not read %s: %s", self._file, e)
            return
        for line in lines:
            try:
                self._index(json.loads(line))
            except (ValueError, KeyError, TypeError):
                logger.warning("Skipped an unreadable line in %s", self._file)
        self._superseded = len(lines) - self._count()
        self._compact()

    def _count(self) -> int:
        return len(self._reactions) + len(self._reads) + len(self._edits) + len(self._deleted)

    def _compact(self) -> None:
        """Keep only the events that still count once enough do not; the old file stays when the new one
        cannot be written, and the next try waits for as many again."""
        if not self._file or self._superseded < COMPACT_AFTER:
            return
        self._superseded = 0
        fresh = self._file.with_suffix(".tmp")
        try:
            fresh.write_text("".join(self._line(e) for e in self.all_events()), encoding="utf-8")
            os.replace(fresh, self._file)
        except OSError as e:
            logger.error("Could not rewrite %s: %s", self._file, e)

    @staticmethod
    def _line(event: Dict[str, Any]) -> str:
        return json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"

    def _index(self, event: Dict[str, Any]) -> str:
        """Lay one event over the state: STALE when a newer one already holds its key."""
        kind, actor, target = event["event_type"], event["actor_node_id"], event["target_message_id"]
        if kind == REACTION:
            table, key = self._reactions, (actor, target)
        elif kind == READ:
            table, key = self._reads, actor
        elif kind == EDIT:
            table, key = self._edits, target
        else:
            table, key = self._deleted, target
        held = table.get(key)
        if held is not None:
            if held["event_id"] == event["event_id"]:
                return DUPLICATE
            if kind == READ:
                # A read position only moves forward, whatever the clock says
                newer = event["data"]["up_to_msg_index"] > held["data"]["up_to_msg_index"]
            else:
                newer = _newer(event, held)
            if not newer:
                return STALE
        table[key] = event
        return APPLIED

    def _admit_unheld(self, actor: str, target: str, author_of: Callable[[str], Optional[str]]) -> None:
        """Count a reaction to a record not held here, or refuse it past the actor's bound."""
        waiting = self._unheld.get(actor)
        if waiting is None:
            waiting = self._unheld[actor] = {t for a, t in self._reactions if a == actor and author_of(t) is None}
        if target in waiting:
            return
        if len(waiting) >= MAX_UNHELD_REACTIONS:
            waiting = self._unheld[actor] = {t for t in waiting if author_of(t) is None}
            if len(waiting) >= MAX_UNHELD_REACTIONS:
                raise EventRefused("too many reactions to messages not held here")
        waiting.add(target)

    def apply(
        self,
        event: Dict[str, Any],
        *,
        is_member: Callable[[str], bool],
        author_of: Callable[[str], Optional[str]],
        can_moderate: Callable[[str], bool] = lambda actor: False,
    ) -> str:
        """Count one event: APPLIED, DUPLICATE or STALE, or raise EventRefused.

        `is_member` says whether a node is in the conversation; only a member's
        events count. `author_of` names who wrote a record, or None for one this
        node does not hold: an edit is its author's, and a deletion is its
        author's or a moderator's (`can_moderate`, the group's creator).
        """
        event = check_shape(event, self.conversation_id)
        actor, kind, target = event["actor_node_id"], event["event_type"], event["target_message_id"]
        if not is_member(actor):
            raise EventRefused("actor is not a member")
        if kind in (EDIT, DELETE):
            author = author_of(target)
            if author is None:
                raise EventRefused("target message is not held here")
            if kind == EDIT and actor != author:
                raise EventRefused("only the author edits a message")
            if kind == DELETE and actor != author and not can_moderate(actor):
                raise EventRefused("only the author or the group's creator deletes a message")
        if kind == REACTION and author_of(target) is None:
            self._admit_unheld(actor, target, author_of)
        before = self._count()
        outcome = self._index(event)
        if outcome == APPLIED:
            self._persist(event)
            if self._count() == before:
                self._superseded += 1
                self._compact()
        return outcome

    def _persist(self, event: Dict[str, Any]) -> None:
        if not self._file:
            return
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            with open(self._file, "a", encoding="utf-8") as f:
                f.write(self._line(event))
        except OSError as e:
            logger.error("Could not append to %s: %s", self._file, e)

    def all_events(self) -> List[Dict[str, Any]]:
        """Every event that still wins a key: what a peer that missed some needs."""
        winners = [*self._reactions.values(), *self._reads.values(), *self._edits.values(), *self._deleted.values()]
        return sorted(winners, key=lambda e: (e["timestamp"], e["event_id"]))

    def state(self) -> Dict[str, Any]:
        """What the interface shows: per message its reactions, edit and tombstone, and each member's read position."""
        reactions: Dict[str, Dict[str, Any]] = {}
        for (actor, target), event in self._reactions.items():
            if event["data"]["emojis"]:
                reactions.setdefault(target, {})[actor] = {"emojis": event["data"]["emojis"], "at": event["timestamp"]}
        return {
            "reactions": reactions,
            "reads": {
                actor: {**e["data"], "at": e["timestamp"]}
                for actor, e in self._reads.items()
            },
            "edits": {
                target: {"text": e["data"]["text"], "edited_at": e["timestamp"], "by": e["actor_node_id"]}
                for target, e in self._edits.items()
            },
            "deleted": {
                target: {"by": e["actor_node_id"], "at": e["timestamp"]}
                for target, e in self._deleted.items()
            },
        }
