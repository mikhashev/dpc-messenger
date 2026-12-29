"""One way to reach this node's signing key.

The key was being loaded independently in a couple of places, each with its own
error handling and its own idea of where the node id comes from. That is the
shape of defect this codebase keeps producing: a correct implementation in one
module and an older one beside it, because a fix landed where somebody was
looking and not on its neighbours. So there is one loader here and callers ask
it.

Returns None rather than raising when there is no key on disk: a node without an
identity file can still read, and refusing to start would be a worse answer than
sending unsigned.

Deliberately not cached here. The first version held the signer in a module
global and two history-sync tests started failing depending on the order they
ran in: they point `Path.home()` at their own directory, and a cache filled by
an earlier test handed them the wrong key. Caching belongs to the caller that
knows its own lifetime — `ConversationMonitor` keeps one per instance — and a
vote is signed rarely enough that reading the file costs nothing.
"""

import logging
import unicodedata
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def node_signer():
    """The CommitSigner for this node's key, or None if there is no key."""
    try:
        from cryptography.hazmat.primitives import serialization
        from dpc_protocol.commit_integrity import CommitSigner
        from dpc_protocol.paths import dpc_home

        home = dpc_home()
        key_path = home / "node.key"
        if not key_path.exists():
            return None
        with open(key_path, "rb") as f:
            private_key = serialization.load_pem_private_key(f.read(), password=None)
        node_id_path = home / "node.id"
        node_id = node_id_path.read_text().strip() if node_id_path.exists() else ""
        return CommitSigner(node_id, private_key)
    except Exception as e:  # noqa: BLE001 — an unusable key is not a crash
        logger.debug("CommitSigner init failed: %s", e)
        return None


def quorum_is_proven(
    *,
    proposal_id: str,
    conversation_id: Optional[str],
    participants,
    votes: dict,
) -> bool:
    """Do these signed votes show every participant approving that proposal?

    This is what makes a `session_started_at` marker checkable by a node that
    kept nothing older than it: the votes travel with the marker, so the check
    needs no history at all.

    Unanimity, matching the rule a reset already runs under: the marker is a
    statement about the whole group, so it needs the whole group's agreement
    (GROUP_CHAT.md, Session Reset). A signature that cannot be checked for want of a
    certificate counts as not proven: the marker will be adopted later, when the
    certificate arrives, rather than on trust now.
    """
    from dpc_protocol.commit_integrity import CommitSigner
    from dpc_protocol.message_signing import VOTE_PREIMAGE_VERSION, vote_content_hash

    wanted = set(participants or ())
    if not wanted:
        return False

    for node_id in wanted:
        vote = (votes or {}).get(node_id)
        if not isinstance(vote, dict):
            return False
        if vote.get("vote") not in (True, "approve", "yes"):
            return False
        if vote.get("vote_preimage_version") != VOTE_PREIMAGE_VERSION:
            return False
        if vote.get("signer_node_id") != node_id:
            return False
        expected = vote_content_hash(
            proposal_id=proposal_id,
            conversation_id=conversation_id,
            voter_node_id=node_id,
            vote=vote.get("vote"),
            timestamp=vote.get("timestamp"),
        )
        if expected != vote.get("vote_hash"):
            return False
        try:
            if CommitSigner.verify_signature(
                node_id, vote["vote_hash"], vote.get("signature")
            ) is not True:
                return False
        except Exception:  # noqa: BLE001
            return False
    return True


def sign_vote(
    *,
    proposal_id: str,
    conversation_id: Optional[str],
    voter_node_id: str,
    vote,
    timestamp: Optional[str] = None,
) -> dict:
    """Signature fields for a vote, or {} when this node cannot sign.

    Empty rather than partial: a receiver treats a vote with no signature fields
    as legacy and falls back to the transport, which is safe. Half a set would
    look like a signature and fail verification, which is not.
    """
    from dpc_protocol.message_signing import VOTE_PREIMAGE_VERSION, vote_content_hash

    signer = node_signer()
    if signer is None:
        return {}
    vote_hash = vote_content_hash(
        proposal_id=proposal_id,
        conversation_id=conversation_id,
        voter_node_id=voter_node_id,
        vote=vote,
        timestamp=timestamp,
    )
    try:
        signature = signer.sign_commit(vote_hash)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not sign vote for %s: %s", str(proposal_id)[:8], e)
        return {}
    return {
        "vote_hash": vote_hash,
        "signature": signature,
        "signer_node_id": signer.node_id,
        "vote_preimage_version": VOTE_PREIMAGE_VERSION,
        "timestamp": timestamp,
    }


# --- ADR-047 phase 1: the author-signed file description ----------------------

# The verdicts a file description gets on receipt (specs/dptp_v1.md §4.4), the
# §4.2 words: checked against the author's cached certificate; signed but no
# certificate here yet; no description this node can read (absent, or another
# `file_preimage_version`); present and wrong.
FILE_VERIFIED = "verified"
FILE_UNVERIFIED = "unverified"
FILE_LEGACY = "legacy"
FILE_REJECTED = "rejected"

# Every key of a description, in the order the author writes them. A relay or
# holder re-serves exactly these, so an honest description crosses every hop
# byte for byte, and nothing a hop added rides along unsigned.
FILE_DESCRIPTION_FIELDS = (
    "file_preimage_version", "message_id", "sender_node_id", "size_bytes", "chunk_size",
    "hash", "chunks_hash", "filename", "mime_type", "file_signature",
)

_HEX = frozenset("0123456789abcdef")
_MAX_ID_CHARS = 128


def _is_digest(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def _is_count(value, minimum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def file_conversation_id(*, group_id: Optional[str], my_node_id: Optional[str],
                         peer_node_id: Optional[str], author: Optional[str]) -> Optional[str]:
    """The `conversation_id` a file description must have been signed for, from this node's state.

    A group file: the group. A one-to-one file was signed for its recipient,
    so a node that receives it from its author checks it against its own id,
    and an author that gets its own file back (FILE_REQUEST) against the
    other party's. A one-to-one description whose author is neither party is
    some other chat's: None, which no description verifies against.
    """
    if group_id:
        return group_id
    if author and author == my_node_id:
        return peer_node_id or None
    if author and author == peer_node_id:
        return my_node_id or None
    return None


def file_description_verdict(desc, conversation_id: Optional[str]) -> str:
    """FILE_VERIFIED / _UNVERIFIED / _LEGACY / _REJECTED for one description.

    The signature is checked against `sender_node_id`'s certificate, so a
    description signed by anyone else is rejected; the preimage is rebuilt
    with the caller's `conversation_id`, so one replayed into another chat is
    rejected. Whether the offer carrying it agrees with it is the caller's
    check (`file_transfer_manager.offer_file_description`).

    `sender_node_id` must be a node id exactly as `generate_node_id` writes
    it: it names the certificate file the signature is checked against, so
    `dpc-node-<victim>/../dpc-node-<attacker>` or an upper-case copy would
    load another node's certificate (`is_valid_node_id`). And `chunk_size`
    must be `description_chunk_size(size_bytes)`, the one value per file the
    author computes: a receiver reads the file in blocks of it at the end, so
    a description that names 2^40 for a 4 GB file would have it read whole
    into memory (found in review by a fresh subagent, 2026-11-20).
    """
    from dpc_protocol.commit_integrity import CommitSigner
    from dpc_protocol.crypto import is_valid_node_id
    from dpc_protocol.message_signing import FILE_PREIMAGE_VERSION, file_content_hash
    from .managers.chunk_window import description_chunk_size

    if not isinstance(desc, dict) or desc.get("file_preimage_version") != FILE_PREIMAGE_VERSION:
        return FILE_LEGACY
    message_id = desc.get("message_id")
    author = desc.get("sender_node_id")
    filename = desc.get("filename")
    mime_type = desc.get("mime_type")
    signature = desc.get("file_signature")
    if not (isinstance(message_id, str) and 0 < len(message_id) <= _MAX_ID_CHARS
            and is_valid_node_id(author)
            and _is_count(desc.get("size_bytes"), 0) and _is_count(desc.get("chunk_size"), 1)
            and _is_digest(desc.get("hash")) and _is_digest(desc.get("chunks_hash"))
            and isinstance(filename, str) and isinstance(mime_type, str)
            and isinstance(signature, str) and signature):
        return FILE_REJECTED
    if desc["chunk_size"] != description_chunk_size(desc["size_bytes"]):
        return FILE_REJECTED
    if not conversation_id:
        return FILE_REJECTED
    content_hash = file_content_hash(
        conversation_id=conversation_id,
        message_id=message_id,
        sender_node_id=author,
        size_bytes=desc["size_bytes"],
        chunk_size=desc["chunk_size"],
        hash=desc["hash"],
        chunks_hash=desc["chunks_hash"],
        filename=filename,
        mime_type=mime_type,
    )
    try:
        result = CommitSigner.verify_signature(author, content_hash, signature)
    except Exception as e:  # noqa: BLE001 - bad base64, unreadable certificate
        logger.warning("File description check failed for %s: %s", author[:20], e)
        return FILE_REJECTED
    if result is True:
        return FILE_VERIFIED
    if result is None:
        return FILE_UNVERIFIED
    return FILE_REJECTED


def sign_file_description(
    *,
    conversation_id: str,
    message_id: str,
    sender_node_id: str,
    size_bytes: int,
    chunk_size: int,
    hash: str,
    chunks_hash: str,
    filename: str,
    mime_type: str,
) -> dict:
    """The author's `file_description` for one file, or {} when this node cannot sign.

    Empty rather than partial, as `sign_vote`: an offer without a description
    is read as legacy, which is safe; half of one would be rejected. Also
    empty when the key on disk is not `sender_node_id`'s, so a node never
    signs a description in another node's name.
    """
    from dpc_protocol.message_signing import FILE_PREIMAGE_VERSION, file_content_hash

    signer = node_signer()
    if signer is None:
        return {}
    if signer.node_id != sender_node_id:
        logger.warning("The key on disk is %s's, not %s's: file %s sent without a description",
                       str(signer.node_id)[:20], str(sender_node_id)[:20], filename)
        return {}
    fields = {
        "message_id": message_id,
        "sender_node_id": sender_node_id,
        "size_bytes": size_bytes,
        "chunk_size": chunk_size,
        "hash": hash,
        "chunks_hash": chunks_hash,
        "filename": filename,
        "mime_type": mime_type,
    }
    try:
        signature = signer.sign_commit(file_content_hash(conversation_id=conversation_id, **fields))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not sign the description of %s: %s", filename, e)
        return {}
    return {"file_preimage_version": FILE_PREIMAGE_VERSION, **fields, "file_signature": signature}


# --- The agent a group file is from (DPTP 1.28, specs/dptp_v1.md §4.5) ---------

# Every key of `file_sender`, in the order the author's node writes them. It rides
# the offer of a group file an agent posted, beside `file_description`.
FILE_SENDER_FIELDS = (
    "file_sender_preimage_version", "message_id", "sender_node_id", "hash",
    "sender_name", "sender_type", "agent_owner", "file_sender_signature",
)
MAX_FILE_SENDER_NAME_CHARS = 200


def _is_agent_name(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MAX_FILE_SENDER_NAME_CHARS
            and value == value.strip() and not any(unicodedata.category(c) == "Cc" for c in value))


def sign_file_sender(description: Optional[dict], *, conversation_id: str, agent_name: str,
                     text: Optional[str]) -> dict:
    """The signed `file_sender` for a file this node's agent posts, or {}.

    Made from the file's own signed description, whose message, author and hash
    it names, and the words sent with it, `text`. {} without one, without a key,
    or with a name a receiver would not take: the file then shows under the node,
    as one from an older node does.
    """
    from dpc_protocol.message_signing import FILE_SENDER_PREIMAGE_VERSION, file_sender_content_hash

    if not description or not _is_agent_name(agent_name):
        return {}
    signer = node_signer()
    if signer is None or signer.node_id != description["sender_node_id"]:
        return {}
    fields = {
        "message_id": description["message_id"],
        "sender_node_id": description["sender_node_id"],
        "hash": description["hash"],
        "sender_name": agent_name,
        "sender_type": "agent",
        "agent_owner": description["sender_node_id"],
    }
    try:
        signature = signer.sign_commit(
            file_sender_content_hash(conversation_id=conversation_id, text=text, **fields))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not sign the agent's name on %s: %s", description.get("filename"), e)
        return {}
    return {"file_sender_preimage_version": FILE_SENDER_PREIMAGE_VERSION, **fields,
            "file_sender_signature": signature}


def file_sender_verdict(signed, conversation_id: Optional[str], description: Optional[dict],
                        text: Optional[str]) -> str:
    """FILE_VERIFIED / _UNVERIFIED / _LEGACY / _REJECTED for one `file_sender`.

    `description` is the file's own verified description: a `file_sender` of
    another file, message or author is rejected even when its signature is good.
    `text` is the words the offer brought. An agent is its author's own: a node
    cannot name another node's agent.
    """
    from dpc_protocol.commit_integrity import CommitSigner
    from dpc_protocol.message_signing import FILE_SENDER_PREIMAGE_VERSION, file_sender_content_hash

    if (not isinstance(signed, dict)
            or signed.get("file_sender_preimage_version") != FILE_SENDER_PREIMAGE_VERSION):
        return FILE_LEGACY
    signature = signed.get("file_sender_signature")
    if not (conversation_id and isinstance(description, dict)
            and all(signed.get(key) and signed.get(key) == description.get(key)
                    for key in ("message_id", "sender_node_id", "hash"))
            and _is_agent_name(signed.get("sender_name"))
            and signed.get("sender_type") == "agent"
            and signed.get("agent_owner") == signed["sender_node_id"]
            and isinstance(signature, str) and signature):
        return FILE_REJECTED
    author = signed["sender_node_id"]
    try:
        content_hash = file_sender_content_hash(conversation_id=conversation_id, text=text, **{
            key: signed[key] for key in FILE_SENDER_FIELDS[1:-1]})
        result = CommitSigner.verify_signature(author, content_hash, signature)
    except Exception as e:  # noqa: BLE001 - bad base64, unreadable certificate, half a surrogate pair
        logger.warning("File sender check failed for %s: %s", author[:20], e)
        return FILE_REJECTED
    if result is True:
        return FILE_VERIFIED
    if result is None:
        return FILE_UNVERIFIED
    return FILE_REJECTED


# --- The author-signed image description for agents (VL) ----------------------

# Every key of a signed image description, in the order the author writes them.
# It rides a group image's `image_metadata.vision_signed`; a relay forwards it
# as it came, and a receiver shows and hands its agents only a verified one.
VISION_DESCRIPTION_FIELDS = (
    "vision_preimage_version", "message_id", "sender_node_id", "hash", "filename",
    "vision_result", "vision_signature",
)

# A description longer than this is not one this node signs or accepts: the
# senders cap it at service.MAX_VL_DESCRIPTION_CHARS before signing.
MAX_SIGNED_VISION_CHARS = 4000


def sign_vision_description(
    *,
    conversation_id: str,
    message_id: str,
    sender_node_id: str,
    hash: str,
    filename: str,
    vision_result: str,
) -> dict:
    """The author's signed description of one image, or {} when this node cannot sign.

    Empty, as `sign_file_description`, when there is no key or the key on disk
    is not `sender_node_id`'s, and when the description or the hash is not one
    a receiver would accept: an unsigned description is dropped on receipt,
    which is safe.
    """
    from dpc_protocol.message_signing import VISION_PREIMAGE_VERSION, vision_content_hash

    if not (_is_digest(hash) and isinstance(vision_result, str) and vision_result.strip()
            and len(vision_result) <= MAX_SIGNED_VISION_CHARS):
        return {}
    signer = node_signer()
    if signer is None or signer.node_id != sender_node_id:
        return {}
    fields = {
        "message_id": message_id,
        "sender_node_id": sender_node_id,
        "hash": hash,
        "filename": filename,
        "vision_result": vision_result,
    }
    try:
        signature = signer.sign_commit(vision_content_hash(conversation_id=conversation_id, **fields))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not sign the image description of %s: %s", filename, e)
        return {}
    return {"vision_preimage_version": VISION_PREIMAGE_VERSION, **fields, "vision_signature": signature}


def vision_description_verdict(signed, conversation_id: Optional[str], *, message_id: Optional[str],
                               sender_node_id: Optional[str], hash: Optional[str],
                               filename: Optional[str]) -> str:
    """FILE_VERIFIED / _UNVERIFIED / _LEGACY / _REJECTED for one signed image description.

    The caller passes what it already trusts about the image: the message id,
    author, hash and name of its verified file description. A signed
    description for another image, message or author is rejected even when
    its own signature is good, so a description cannot be moved onto a file
    it was not written for.
    """
    from dpc_protocol.commit_integrity import CommitSigner
    from dpc_protocol.crypto import is_valid_node_id
    from dpc_protocol.message_signing import VISION_PREIMAGE_VERSION, vision_content_hash

    if not isinstance(signed, dict) or signed.get("vision_preimage_version") != VISION_PREIMAGE_VERSION:
        return FILE_LEGACY
    author = signed.get("sender_node_id")
    text = signed.get("vision_result")
    signature = signed.get("vision_signature")
    if not (is_valid_node_id(author) and isinstance(text, str) and text.strip()
            and len(text) <= MAX_SIGNED_VISION_CHARS
            and isinstance(signature, str) and signature and conversation_id):
        return FILE_REJECTED
    if (signed.get("message_id") != message_id or author != sender_node_id
            or signed.get("hash") != hash or signed.get("filename") != filename
            or not message_id or not _is_digest(hash)):
        return FILE_REJECTED
    content_hash = vision_content_hash(
        conversation_id=conversation_id, message_id=message_id, sender_node_id=author,
        hash=hash, filename=filename, vision_result=text,
    )
    try:
        result = CommitSigner.verify_signature(author, content_hash, signature)
    except Exception as e:  # noqa: BLE001 - bad base64, unreadable certificate
        logger.warning("Image description check failed for %s: %s", author[:20], e)
        return FILE_REJECTED
    if result is True:
        return FILE_VERIFIED
    if result is None:
        return FILE_UNVERIFIED
    return FILE_REJECTED
