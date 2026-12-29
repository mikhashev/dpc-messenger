# dpc-protocol/dpc_protocol/message_signing.py
"""Canonical preimage for a signed DPTP message.

A signature is only worth what it covers. The first preimage in this project
covered four fields joined by "|", which left `group_id` (replay a message
into another group), `sender_name` (rename the author), `sender_type` (present
a human as an agent) and `tool_calls` (rewrite an agent's audit trail) outside
it — each forgeable while the signature still verified.

Two properties are deliberate here:

**Length prefixes, not separators.** ``"|".join`` was injective only because
the field count was fixed: four fields always meant three separators, so no
field could absorb the boundary of the next. That is a property of the field
count, not of the encoding — the first optional field would have ended it
silently. ``len(bytes) + ":" + bytes`` is injective on its own terms, so the
field set can grow without anyone re-deriving the argument.

**One implementation, both ends.** Signer and verifier that each build the
preimage from their own view of the fields will eventually disagree about the
spelling of the same message, and every disagreement rejects an honest one.
Timestamp normalisation is the likeliest place — Python writes UTC as
``+00:00``, other stacks write ``Z``, and both are the same instant — so it is
absorbed here rather than left to whoever writes the caller.

**v2 signs a digest of the tool calls, not the calls.** A verifier that must
hold the field is a verifier the field has to travel to, which replicated an
agent's tool inputs and outputs to every group member (ADR-042). The digest
keeps the audit trail bound to its author while the calls stay on the node that
ran them. v1 records keep verifying under the old rule for good — the version
tag opens the preimage precisely so both can be read.

**v3 appends `mention_depth`.** A peer's agent post may wake an agent on the
receiving node only while its `mention_depth` is below the bound
(specs/dptp_v1.md §4.3), so a relay that could lower the number would lift the
bound. v1 and v2 records keep verifying under their own field sets.

See specs/dptp_v1.md §4.1.
"""

import base64
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Optional

PREIMAGE_VERSION = "dptp-msg-v3"
# Oldest first: a record that carries no version tag is read as v1, and the
# callers take that default from index 0.
LEGACY_PREIMAGE_VERSIONS = ("dptp-msg-v1", "dptp-msg-v2")

__all__ = [
    "PREIMAGE_VERSION",
    "LEGACY_PREIMAGE_VERSIONS",
    "digest_of_tool_calls",
    "message_preimage",
    "message_content_hash",
    "VOTE_PREIMAGE_VERSION",
    "vote_preimage",
    "vote_content_hash",
    "GOSSIP_PREIMAGE_VERSION",
    "gossip_preimage",
    "gossip_content_hash",
    "HELLO_PREIMAGE_VERSION",
    "hello_preimage",
    "hello_content_hash",
    "FILE_SENDER_PREIMAGE_VERSION",
    "FILE_PREIMAGE_VERSION",
    "file_preimage",
    "file_sender_content_hash",
    "file_sender_preimage",
    "file_content_hash",
    "VISION_PREIMAGE_VERSION",
    "vision_preimage",
    "vision_content_hash",
    "EVENT_PREIMAGE_VERSION",
    "event_preimage",
    "event_content_hash",
]


def _length_prefixed(fields) -> bytes:
    """``len(bytes) + ":" + bytes`` for each field, in order — see the module doc."""
    out = bytearray()
    for field in fields:
        encoded = field.encode("utf-8")
        out += f"{len(encoded)}:".encode("utf-8")
        out += encoded
    return bytes(out)


def _canonical_timestamp(timestamp: Optional[str]) -> str:
    """The same instant, spelled one way, whatever the sender's platform.

    An unparseable value is passed through rather than dropped: it is still
    part of the message, and silently excluding it would put a field outside
    the signature — the exact failure this module exists to end.
    """
    if not timestamp:
        return ""
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return timestamp
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical_json(value: Any) -> str:
    """Structured fields, spelled one way.

    Sorted keys and tight separators so that two nodes holding the same call
    produce the same bytes; ``ensure_ascii=False`` so the bytes are the UTF-8
    the rest of the preimage already uses.
    """
    if value is None or value == [] or value == {}:
        return ""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(value)


def digest_of_tool_calls(tool_calls: Any) -> str:
    """The value v2 signs in place of the calls themselves.

    Empty maps to the empty string, so a message with no calls hashes the same
    whether they arrive as None, [] or an absent digest — the property
    `_canonical_json` already gave the blob.
    """
    canonical = _canonical_json(tool_calls)
    if not canonical:
        return ""
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_depth(value: Any) -> str:
    """`mention_depth`, spelled one way: empty for 0 or absent, decimal otherwise.

    Absent and 0 mean the same thing — no cross-node agent mention behind the
    post — so they hash the same, as an empty tool-call list does. A value
    that is not a whole number is covered verbatim rather than dropped, as the
    timestamp is.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, int) and not isinstance(value, bool):
        return "" if value == 0 else str(value)
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        number = int(text)
        return "" if number == 0 else str(number)
    return str(value)


def message_preimage(
    *,
    conversation_id: Optional[str],
    message_id: Optional[str],
    sender_node_id: Optional[str],
    sender_name: Optional[str] = None,
    sender_type: Optional[str] = None,
    agent_owner: Optional[str] = None,
    timestamp: Optional[str] = None,
    content: str = "",
    tool_calls: Any = None,
    tool_calls_digest: Optional[str] = None,
    mention_depth: Any = None,
    version: str = PREIMAGE_VERSION,
) -> bytes:
    """Build the exact bytes a message signature covers.

    Keyword-only on purpose: a positional call site that later drifts out of
    order would keep signing happily and produce hashes nobody can reproduce.

    Field order is part of the format and must not be reordered. New fields
    append, and appending requires a new PREIMAGE_VERSION — the version tag
    opens the preimage so signatures never cross field sets.
    """
    if version == "dptp-msg-v1":
        # The calls themselves. A verifier had to hold them, which is why they
        # travelled to every group member (ADR-042).
        last = _canonical_json(tool_calls)
    else:
        last = (
            tool_calls_digest
            if tool_calls_digest is not None
            else digest_of_tool_calls(tool_calls)
        )

    fields = [
        version,
        conversation_id or "",
        message_id or "",
        sender_node_id or "",
        sender_name or "",
        sender_type or "",
        agent_owner or "",
        _canonical_timestamp(timestamp),
        content or "",
        last,
    ]
    if version not in LEGACY_PREIMAGE_VERSIONS:
        # v3: the anti-loop count is inside the signature, so a relay cannot
        # lower it to wake an agent the author's post may not wake.
        fields.append(_canonical_depth(mention_depth))

    return _length_prefixed(fields)


def message_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical preimage, hex — the value that gets signed."""
    return hashlib.sha256(message_preimage(**fields)).hexdigest()


VOTE_PREIMAGE_VERSION = "dptp-vote-v1"


def _canonical_vote(vote: Any) -> str:
    """One spelling per decision, and no two decisions sharing one.

    True/"approve"/"yes" are the same yes and must not sign differently.
    False/"reject"/"no" are the same no. Everything else — "request_changes"
    today — keeps its own word, because collapsing a third answer into "no"
    would let it be rewritten in flight without breaking the signature.
    """
    if vote in (True, "approve", "yes"):
        return "yes"
    if vote in (False, "reject", "no", None):
        return "no"
    return str(vote)


def vote_preimage(
    *,
    proposal_id: Optional[str],
    conversation_id: Optional[str],
    voter_node_id: Optional[str],
    vote: Any,
    timestamp: Optional[str] = None,
) -> bytes:
    """The exact bytes a vote signature covers.

    A vote travels relayed — through whoever happens to be connected — and the
    receiver used to credit it to the node that handed it over. Attribution can
    only come from something the voter produced, so the identity is inside the
    signed bytes rather than read off the socket.

    `conversation_id` is covered deliberately: without it a vote captured in one
    group could be replayed into another where the same proposal id was reused.

    `vote` is normalised only where two spellings mean one decision — a session
    vote is a bool, a knowledge vote is a word, and True and "approve" must not
    sign differently. Anything else is carried as written: knowledge voting has
    a third answer, "request_changes", and folding it into "no" would let a
    relay turn a request for changes into a rejection with the signature still
    checking out.

    Own version tag, separate from the message preimage: the two field sets must
    never be confusable, or a signature over one could be presented as the other.
    """
    fields = [
        VOTE_PREIMAGE_VERSION,
        proposal_id or "",
        conversation_id or "",
        voter_node_id or "",
        _canonical_vote(vote),
        _canonical_timestamp(timestamp),
    ]

    return _length_prefixed(fields)


def vote_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical vote preimage, hex — the value that gets signed."""
    return hashlib.sha256(vote_preimage(**fields)).hexdigest()


GOSSIP_PREIMAGE_VERSION = "dptp-gossip-v1"


def gossip_preimage(
    *,
    message_id: Optional[str],
    source: Optional[str],
    destination: Optional[str],
    payload: Any,
    max_hops: Any,
    created_at: Any,
    ttl: Any,
    priority: Optional[str],
    vector_clock: Any,
) -> bytes:
    """The exact bytes a GOSSIP_MESSAGE origin signature covers.

    Every field the author fixes when it creates the message. `hops` and
    `already_forwarded` are left out because each relay rewrites them; a relay
    can therefore reset them, which is bounded by the signed `created_at` + `ttl`
    and by the receiver's deduplication on `message_id`.

    Numbers go through the canonical JSON so an int stays an int and a float
    keeps its JSON spelling on both ends. Own version tag, like the vote.
    """
    fields = [
        GOSSIP_PREIMAGE_VERSION,
        message_id or "",
        source or "",
        destination or "",
        _canonical_json(payload),
        _canonical_json(max_hops),
        _canonical_json(created_at),
        _canonical_json(ttl),
        priority or "",
        _canonical_json(vector_clock),
    ]
    return _length_prefixed(fields)


def gossip_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical gossip preimage, hex — the value that gets signed."""
    return hashlib.sha256(gossip_preimage(**fields)).hexdigest()


HELLO_PREIMAGE_VERSION = "dptp-hello-v1"


def hello_preimage(
    *,
    nonce: bytes,
    listener_node_id: Optional[str],
    dialer_node_id: Optional[str],
) -> bytes:
    """The exact bytes a direct-TLS HELLO signature covers.

    Both node ids are inside, so a signature made for one listener does not
    verify at another, and the own tag keeps a HELLO hash from ever equalling a
    message, vote or gossip hash signed with the same key. The nonce is in the
    base64 spelling the wire carries.
    """
    fields = [
        HELLO_PREIMAGE_VERSION,
        base64.b64encode(nonce).decode("ascii"),
        listener_node_id or "",
        dialer_node_id or "",
    ]
    return _length_prefixed(fields)


def hello_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical HELLO preimage, hex — the value that gets signed."""
    return hashlib.sha256(hello_preimage(**fields)).hexdigest()


FILE_PREIMAGE_VERSION = "dptp-file-v1"


def _canonical_count(value: Any) -> str:
    """A size in decimal; anything that is not a whole number is covered as written."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return "" if value is None else str(value)


def file_preimage(
    *,
    conversation_id: Optional[str],
    message_id: Optional[str],
    sender_node_id: Optional[str],
    size_bytes: Any,
    chunk_size: Any,
    hash: Optional[str],
    chunks_hash: Optional[str],
    filename: Optional[str],
    mime_type: Optional[str],
) -> bytes:
    """The exact bytes a file description signature covers (ADR-047 §2, phase 1).

    The author binds what a file is to its key: the bytes (`hash`, the
    whole-file SHA-256, lowercase hex with no `sha256:` prefix), its chunks
    (`chunks_hash`, the SHA-256 of the 32-byte SHA-256 digests of every
    `chunk_size` slice, in order), and the name and MIME type the receiver
    shows and opens it by. A second source or a relay that changes any of them
    breaks the signature.

    `conversation_id` (the group id, or for a one-to-one file the recipient's
    node id) and `message_id` (the author's record id) are inside so a
    description cannot be replayed into another chat. The conversation never
    travels with the description: each verifier recomputes it from its own
    state, as §4.2 rule 5 asks of a message.

    `created_at` is left out on purpose: the record's own signed timestamp
    dates the file, and the content never changes, so there is no freshness to
    check (decision M1 of the phase 1 design, pending Mike).

    `filename` is the author's string as carried on the offer, never re-read
    from a disk: macOS NFD names, a trailing dot Windows drops and case-folding
    volumes would otherwise change the bytes between platforms.

    Own version tag, first: `node.key` also signs messages, votes, gossip,
    commits and HELLOs, and the tag keeps a file signature from standing for
    any of them.
    """
    fields = [
        FILE_PREIMAGE_VERSION,
        conversation_id or "",
        message_id or "",
        sender_node_id or "",
        _canonical_count(size_bytes),
        _canonical_count(chunk_size),
        hash or "",
        chunks_hash or "",
        filename or "",
        mime_type or "",
    ]
    return _length_prefixed(fields)


def file_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical file preimage, hex — the value that gets signed."""
    return hashlib.sha256(file_preimage(**fields)).hexdigest()

# --- The agent a group file is from -------------------------------------------

FILE_SENDER_PREIMAGE_VERSION = "dptp-file-sender-v1"


def file_sender_preimage(
    *,
    conversation_id: Optional[str],
    message_id: Optional[str],
    sender_node_id: Optional[str],
    hash: Optional[str],
    sender_name: Optional[str],
    sender_type: Optional[str],
    agent_owner: Optional[str],
    text: Optional[str],
) -> bytes:
    """The exact bytes covered by the signature that names the agent a file is from.

    `sender_name`, `sender_type` and `agent_owner` are the fields a group text
    carries; `text` is the words sent with the file. They are bound to the one
    file and message, so a relay can neither rename the agent, nor move its name
    onto another file, nor put other words under it. A signature of its own beside the file
    description, not a new version of that: a node that knows only
    ``dptp-file-v1`` would take the whole file as unsigned.
    """
    fields = [
        FILE_SENDER_PREIMAGE_VERSION,
        conversation_id or "",
        message_id or "",
        sender_node_id or "",
        hash or "",
        sender_name or "",
        sender_type or "",
        agent_owner or "",
        text or "",
    ]
    return _length_prefixed(fields)


def file_sender_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical file-sender preimage, hex — the value that gets signed."""
    return hashlib.sha256(file_sender_preimage(**fields)).hexdigest()


# --- The author-signed image description for agents (VL) ----------------------

VISION_PREIMAGE_VERSION = "dptp-vision-v1"


def vision_preimage(
    *,
    conversation_id: Optional[str],
    message_id: Optional[str],
    sender_node_id: Optional[str],
    hash: Optional[str],
    filename: Optional[str],
    vision_result: Optional[str],
) -> bytes:
    """The exact bytes an image description's signature covers.

    The author binds the text its vision model wrote to the one image it
    describes: the conversation and message it was sent in, the author, the
    image's whole-file SHA-256 and its name. A relay or a peer that changes the
    text, or moves it onto another image or message, breaks the signature.
    """
    fields = [
        VISION_PREIMAGE_VERSION,
        conversation_id or "",
        message_id or "",
        sender_node_id or "",
        hash or "",
        filename or "",
        vision_result or "",
    ]
    return _length_prefixed(fields)


def vision_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical image-description preimage, hex — the value that gets signed."""
    return hashlib.sha256(vision_preimage(**fields)).hexdigest()


# A message event is a reaction or a read mark, made after a group record was written.
# The record stays as its author signed it; the event is its own object, signed by
# whoever made it.
EVENT_PREIMAGE_VERSION = "dptp-event-v1"


def event_preimage(
    *,
    conversation_id: Optional[str],
    event_id: Optional[str],
    event_type: Optional[str],
    target_message_id: Optional[str],
    actor_node_id: Optional[str],
    timestamp: Optional[str] = None,
    data: Any = None,
) -> bytes:
    """The exact bytes an event signature covers.

    `conversation_id` is covered so an event captured in one group cannot be
    replayed into another, and `actor_node_id` so a relay cannot credit a change
    to someone else. `data` is the type's own payload (the emoji, the read position),
    spelled one way by ``_canonical_json``.

    Own version tag: the field set must never be confusable with a message's.
    """
    fields = [
        EVENT_PREIMAGE_VERSION,
        conversation_id or "",
        event_id or "",
        event_type or "",
        target_message_id or "",
        actor_node_id or "",
        _canonical_timestamp(timestamp),
        _canonical_json(data),
    ]
    return _length_prefixed(fields)


def event_content_hash(**fields: Any) -> str:
    """SHA256 of the canonical event preimage, hex — the value that gets signed."""
    return hashlib.sha256(event_preimage(**fields)).hexdigest()
