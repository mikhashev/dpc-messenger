"""Handlers for group chat commands."""

import asyncio
import hashlib
import time
import uuid
from typing import Dict, Any, Optional
from datetime import datetime, timedelta, timezone
from . import MessageHandler
from dpc_protocol.message_signing import (
    LEGACY_PREIMAGE_VERSIONS,
    PREIMAGE_VERSION,
    message_content_hash,
)
from ..conversation_monitor import (
    Message as ConvMessage,
    BOUNDARY_CLOCK_SKEW,
    LIVE_HISTORY_BOUNDARY_KEY,
    accepted_peer_boundary,
    authors_that_differ_between,
    history_status_for,
    later_boundary,
    live_history_boundary_of,
    parse_moment,
    reject_unsigned_is_on,
    same_moment,
)
from .. import rejected_records
from ..author_kind import arrival_author_kind, merge_stamp_for
from .voice_transcription_handler import settle_parked_transcriptions
from .group_access import may_share_group, off_the_roster, refuse_group_access
from ..firewall import is_blocked_by


_PREIMAGES_WITHOUT_MENTION_DEPTH = ("dptp-msg-v1", "dptp-msg-v2")

# A mention merged by history sync wakes only within this age of its own
# timestamp; past it the conversation has moved on (Mike's call, 2026-10-30).
SYNCED_MENTION_MAX_AGE = timedelta(hours=1)


def _is_blocked(service, *node_ids) -> Optional[str]:
    """The first of `node_ids` this node blocks (`blocked_nodes`), else None.

    Read from the block list, never from membership: a third member's roster
    may list the node again, and that roster is the group's state.
    """
    firewall = getattr(service, "firewall", None)
    for node_id in node_ids:
        if node_id and is_blocked_by(firewall, node_id):
            return node_id
    return None


def agent_file_record(record: Dict[str, Any]) -> bool:
    """Is this group record an agent's file post (a file attachment, written by an agent)?
    Its words wake nobody, on the sending node and on every node that syncs it (ADR-051
    D50 G, Zcode #176)."""
    is_agent = (record.get("sender_type") == "agent"
                or record.get("is_agent", record.get("isAgent")) is True)
    if not is_agent:
        return False
    attachments = record.get("attachments") or []
    return any(isinstance(a, dict) and a.get("type") == "file" for a in attachments)


def _peer_display_name(service, node_id: str) -> str:
    """A node's name as the settings panel shows it (`CoreService._peer_name`:
    live metadata, then the peer cache, then a 16-character stub).

    The fallback serves test doubles built without `_peer_name` (a running
    service always has it), and some of their assertions rest on it, so it
    keeps the same order without the cache: live metadata, then the stub.
    """
    peer_name = getattr(service, "_peer_name", None)
    if callable(peer_name):
        return peer_name(node_id)
    return (service.peer_metadata.get(node_id) or {}).get("name") or node_id[:16]


def signed_mention_depth(payload: Dict[str, Any], verification: str):
    """(is_agent_post, mention_depth) of a GROUP_TEXT from another node.

    Read only from what the author signed when the post is `verified` over a
    preimage that covers both (v3 on): the signed `sender_type` says whether
    an agent wrote it, the signed `mention_depth` how many cross-node agent
    mentions stand behind it. The unsigned `is_agent` is not read there.

    Anything else — v1/v2, unverified, legacy — keeps the earlier rule
    (specs/dptp_v1.md §4.3): an agent post, by either flag, wakes nobody,
    which a depth of None says.
    """
    version = payload.get("preimage_version")
    if verification == "verified" and version not in _PREIMAGES_WITHOUT_MENTION_DEPTH:
        if payload.get("sender_type") != "agent":
            return False, 0
        raw = payload.get("mention_depth")
        if raw in (None, ""):
            return True, 0
        # Only a whole number counts: int() would read a signed 0.5 as 0 and wake
        # an agent, where the send door refuses anything but a whole number.
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return True, None
        return True, raw
    if payload.get("is_agent", False) or payload.get("sender_type") == "agent":
        return True, None
    return False, 0


async def send_history_status(service, peer: str, group_id: str, log=None) -> bool:
    """Open the digest exchange for one group with one peer.

    The only door a group's history uses: the peer answers with its own status,
    each side asks for what differs, and what arrives is merged. Sent only
    while both nodes are in our roster, so a status never tells an outsider
    our count or digest.
    """
    group = service.group_manager.get_group(group_id) if group_id else None
    if group is None or service.p2p_manager.node_id not in group.members:
        return False
    if not may_share_group(service.group_manager, group_id, peer):
        return False
    payload = history_status_for(group_id, service.conversation_monitors.get(group_id))
    await service.p2p_manager.send_message_to_peer(peer, {
        "command": "GROUP_HISTORY_STATUS",
        "payload": payload,
    })
    if log is not None:
        log.info(
            "Sent GROUP_HISTORY_STATUS for %s to %s (count=%d)",
            group_id, peer[:20], payload.get("message_count", 0),
        )
    return True


class GroupCreateHandler(MessageHandler):
    """Handles GROUP_CREATE messages (group invite from creator)."""

    @property
    def command_name(self) -> str:
        return "GROUP_CREATE"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_CREATE message.

        Creator is inviting this node to a new group. Store metadata locally
        and notify UI for acceptance.

        Args:
            sender_node_id: Node ID of group creator
            payload: Group metadata dict (group_id, name, topic, members, etc.)
        """
        group_id = payload.get("group_id")
        name = payload.get("name", "")

        if _is_blocked(self.service, sender_node_id):
            self.logger.info("Ignoring GROUP_CREATE for %s from blocked node %s",
                             group_id, sender_node_id)
            return None

        self.logger.info(
            "Received GROUP_CREATE from %s: group=%s name='%s'",
            sender_node_id[:20], group_id, name
        )

        # The id names folders from here on (the store, the history hash sent
        # back below), and the inviting peer chooses it.
        from ..managers.group_manager import is_valid_group_id
        if not is_valid_group_id(group_id):
            self.logger.warning(
                "Refusing GROUP_CREATE from %s: %r is not a group id",
                sender_node_id[:20], group_id,
            )
            return None

        # A deleted group stays deleted, whoever offers it back: the registry
        # is what this node knows, and no sender outranks it.
        if group_id and self.service.group_manager.is_group_deleted(group_id):
            self.logger.warning(
                "Refusing GROUP_CREATE from %s for group %s: it is in this node's "
                "deleted-groups registry",
                sender_node_id[:20], group_id,
            )
            return None

        # Only the creator sends GROUP_CREATE (create_group_chat, add_group_member).
        # For a group held here any other sender is ignored whole: apply_sync
        # keeps only the roster from a non-creator, so `topic`, `agents` and the
        # version would ride in from any connected peer, member or not. A group
        # not held here goes on to apply_sync, which takes it only from the
        # creator it names.
        #
        # A held group with an empty `created_by` (a copy written before the
        # field existed) has no creator, so no sender passes this test: nobody
        # rewrites its roster, the same rule as `_creator_pin_holds`. The cost:
        # a member that lost such a copy is not given it back. First sight of a
        # no-creator group would be taken from any sender, but nothing sends it:
        # GROUP_CREATE comes only from the creator, GROUP_SYNC and the history
        # exchange refuse a group this node does not hold, and nobody may add a
        # member to a group with no creator. No path in the code gives the copy back.
        held = self.service.group_manager.get_group(group_id)
        if held is not None and sender_node_id != held.created_by:
            self.logger.warning(
                "Ignoring GROUP_CREATE for %s from %s: this node holds the group, and only "
                "its creator %s sends GROUP_CREATE",
                group_id, sender_node_id[:20], held.created_by or "(none)",
            )
            return None

        # Apply via sync (creates local copy)
        group = self.service.group_manager.apply_sync(payload, sender_node_id)
        if group:
            # The whole record, as get_groups sends it: a members-only event left
            # the @-list without the group's agents until a reload.
            # The creator is the node in created_by (GLOSSARY "creator"); a group
            # with none names its sender. _peer_name also reads the peer cache,
            # as the settings panel does, so a restart does not show a bare id.
            creator = group.created_by or sender_node_id
            await self.service.local_api.broadcast_event("group_invite_received", {
                **group.to_dict(),
                "creator_name": _peer_display_name(self.service, creator),
            })

        # Also when apply_sync kept our copy: a re-add sends GROUP_SYNC first,
        # so the create that follows applies nothing, and a node that kept its
        # history would otherwise never compare it. Merged, never replaced.
        if group_id:
            await send_history_status(self.service, sender_node_id, group_id, self.logger)

        return None


class GroupTextHandler(MessageHandler):
    """Handles GROUP_TEXT messages (text messages in group chat)."""

    # Running total of GROUP_TEXT frames dropped because this node holds no
    # group with that id. On the class, not the instance: the history merge
    # builds a second handler, and the process has one service.
    dropped_not_held = 0
    # The drop comes before any signature check, so whoever is connected can
    # cause it at will: it is logged at WARNING only on the first drop for a
    # (sender, group) and then once every DROP_LOG_EVERY drops, DEBUG between.
    # A sender that rotates ids is held by its own total instead once it has
    # had DROP_LOG_DISTINCT_GROUPS_PER_SENDER groups announced. Both tables are
    # bounded; the oldest entry goes first. The group id is the stranger's
    # choice, so it is cut to 20 characters, like the sender, in the line and
    # in the table key.
    DROP_LOG_EVERY = 100
    DROP_LOG_DISTINCT_GROUPS_PER_SENDER = 10
    _DROP_TABLE_LIMIT = 4096
    _dropped_by_pair: Dict[tuple, int] = {}
    _dropped_by_sender: Dict[str, list] = {}  # sender -> [drops, groups announced]

    @classmethod
    def _note_drop_not_held(cls, sender_node_id: str, group_id) -> tuple:
        """Count one drop; (log at WARNING?, drops for the pair, drops for the sender)."""
        cls.dropped_not_held += 1
        for table, key in ((cls._dropped_by_pair, (sender_node_id, group_id)),
                           (cls._dropped_by_sender, sender_node_id)):
            if key not in table and len(table) >= cls._DROP_TABLE_LIMIT:
                del table[next(iter(table))]
        pair = cls._dropped_by_pair[(sender_node_id, group_id)] = (
            cls._dropped_by_pair.get((sender_node_id, group_id), 0) + 1)
        sender = cls._dropped_by_sender.setdefault(sender_node_id, [0, 0])
        sender[0] += 1
        if pair == 1 and sender[1] < cls.DROP_LOG_DISTINCT_GROUPS_PER_SENDER:
            sender[1] += 1
            return True, pair, sender[0]
        loud = pair % cls.DROP_LOG_EVERY == 0 or (
            sender[1] >= cls.DROP_LOG_DISTINCT_GROUPS_PER_SENDER and sender[0] % cls.DROP_LOG_EVERY == 0)
        return loud, pair, sender[0]

    @property
    def command_name(self) -> str:
        return "GROUP_TEXT"

    def _authenticate_author(self, transport_node_id, payload, refused=None):
        """Decide who authored this, and how sure we are.

        Returns (author_node_id, verification, signature_fields), where
        verification is one of:
          verified   — the signature checks out against the claimed author
          unverified — cannot check yet (peer certificate not cached); kept,
                       flagged, and re-checkable later. Rejecting here would be
                       a denial of service against ourselves on first contact.
          legacy     — no signature fields at all, or a preimage this build
                       cannot recompute; a node that predates or outruns it.
                       Author falls back to the transport, because a claimed
                       sender_node_id with nothing behind it is worth less than
                       the socket it came from. With `reject_unsigned` on —
                       the gate the history routes read too (`reject_unsigned_is_on`,
                       off by default) — both are refused instead, `unsigned`
                       and `unknown_preimage`, and kept as rejected records.
          rejected   — a signature that is present and wrong.

        `refused`, when the caller passes a dict, is filled at every rejection
        site with the machine's word for why (`reason`, one of
        `rejected_records.REASONS`, and `computed_content_hash` at the
        hash-mismatch site) so the refusal can be kept as a rejected record.
        The log lines say the same thing for a human; this is the row's copy.
        """
        def reject(reason):
            if refused is not None:
                refused["reason"] = reason
            return transport_node_id, "rejected", None

        claimed = payload.get("sender_node_id")
        content_hash = payload.get("content_hash")
        signature = payload.get("signature")
        signer = payload.get("signer_node_id")
        # The same reader of the setting the history routes use. A service
        # without settings — the test doubles — reads off, and both classes
        # below keep the verdict they always had.
        gate = reject_unsigned_is_on(getattr(self.service, "settings", None))

        if not (content_hash and signature and signer):
            if gate:
                self.logger.warning(
                    "Rejecting group message %s from %s: no signature and reject_unsigned is on",
                    str(payload.get("message_id"))[:8], str(claimed)[:20]
                )
                return reject("unsigned")
            return transport_node_id, "legacy", None

        version = payload.get("preimage_version")
        if version not in (PREIMAGE_VERSION, *LEGACY_PREIMAGE_VERSIONS):
            # Signed over a preimage we do not know how to recompute. Treated
            # as legacy rather than rejected: this is what a node one version
            # ahead or behind looks like, and cutting it off is not a security
            # decision, it is an outage — so the gate alone (`reject_unsigned`,
            # off by default) may refuse it, as it refuses a record with no
            # signature, and the refusal is kept for the person to see.
            if gate:
                self.logger.warning(
                    "Rejecting group message %s from %s: preimage %s cannot be recomputed "
                    "and reject_unsigned is on",
                    str(payload.get("message_id"))[:8], str(claimed)[:20], str(version)[:20]
                )
                return reject("unknown_preimage")
            return transport_node_id, "legacy", None

        if signer != claimed:
            self.logger.warning(
                "Rejecting group message %s: signed by %s but claims %s",
                str(payload.get("message_id"))[:8], str(signer)[:20], str(claimed)[:20]
            )
            return reject("signer_mismatch")

        try:
            expected = message_content_hash(
                conversation_id=payload.get("group_id"),
                message_id=payload.get("message_id"),
                sender_node_id=claimed,
                sender_name=payload.get("sender_name"),
                sender_type=payload.get("sender_type"),
                agent_owner=payload.get("agent_owner"),
                timestamp=payload.get("timestamp"),
                content=payload.get("text") or "",
                # v2 carries the digest and not the calls, so a peer verifies what
                # it was sent rather than what it was never given (ADR-042).
                tool_calls=payload.get("tool_calls"),
                tool_calls_digest=payload.get("tool_calls_digest"),
                mention_depth=payload.get("mention_depth"),
                version=version,
            )
        except UnicodeEncodeError:
            # A text that cannot be encoded as UTF-8 cannot be the text the
            # stated hash was made over — the signer's own hash call raises on
            # it, so no honestly signed record carries one — so it is refused
            # as a hash mismatch and kept like any other refusal, rather than
            # crashing the handler with a wire escape nobody can have signed.
            self.logger.warning(
                "Rejecting group message %s from %s: content does not match its hash",
                str(payload.get("message_id"))[:8], str(claimed)[:20]
            )
            return reject("content_hash_mismatch")
        if expected != content_hash:
            self.logger.warning(
                "Rejecting group message %s from %s: content does not match its hash",
                str(payload.get("message_id"))[:8], str(claimed)[:20]
            )
            if refused is not None:
                refused["computed_content_hash"] = expected
            return reject("content_hash_mismatch")

        try:
            from dpc_protocol.commit_integrity import CommitSigner
            result = CommitSigner.verify_signature(signer, content_hash, signature)
        except Exception as e:
            self.logger.warning(
                "Rejecting group message %s: signature check failed: %s",
                str(payload.get("message_id"))[:8], e
            )
            return reject("signature_check_failed")

        if result is False:
            self.logger.warning(
                "Rejecting group message %s: invalid signature from %s",
                str(payload.get("message_id"))[:8], str(signer)[:20]
            )
            return reject("invalid_signature")

        fields = {
            "content_hash": content_hash,
            "signature": signature,
            "signer_node_id": signer,
            "preimage_version": version,
            "tool_calls_digest": payload.get("tool_calls_digest"),
        }
        if result is None:
            self.logger.info(
                "Storing group message %s from %s unverified: no cached certificate",
                str(payload.get("message_id"))[:8], str(signer)[:20]
            )
            return claimed, "unverified", fields

        return claimed, "verified", fields

    def _delivered_by_member(self, group_id, transport_node_id) -> bool:
        """Whether the node that handed this frame over is on the group's roster.

        The same membership the author check reads a few lines below. A red
        row is a member's handover only: a connected node outside the group
        must not put its own text into the chat as a refused record, so both
        refusal sites (the signature's and the conflict's) ask this first.
        """
        return transport_node_id in self.service.group_manager.get_group(group_id).members

    async def _keep_rejected_record(self, transport_node_id, group_id, payload, text, refused) -> None:
        """Keep a refused record in the rejected-records store and tell the UI.

        The row names the node that handed the record over (`transport_node_id`,
        which for a relayed message is not the claimed author) beside what the
        record claims about itself. The reason is read as
        `refused.get("reason") or "unnamed"`: a refusal whose dict carries no
        word is still kept, named `unnamed` — refused, and this build did not
        say why. Nothing is answered to the sender and no other node is told;
        the open chat gets one `group_record_rejected` event so it can show
        the red row. Not news twice: when this node already holds a record of
        that id with that very content, the record stands in the history, so
        the refusal makes no row and no event. A store that fails must not
        break the handler — the refusal stands either way — so every failure
        is logged and swallowed.
        """
        # The group's monitor, loaded if the group was never opened this
        # session: the same get-or-create the conflict check makes below. Read
        # out of the map with `.get`, «already held» answered «no» until some
        # other path loaded the group, and a refused copy of this node's own
        # record stood as a red row.
        monitor = self.service._get_or_create_conversation_monitor(group_id)
        if monitor.holds_identical(payload.get("message_id"), payload):
            return
        try:
            entry, _is_new = await asyncio.to_thread(
                rejected_records.get_store().record,
                conversation_id=group_id,
                reason=refused.get("reason") or "unnamed",
                arrived="live",
                transport_node_id=transport_node_id,
                record_id=payload.get("message_id"),
                claimed_content_hash=payload.get("content_hash"),
                computed_content_hash=refused.get("computed_content_hash"),
                record_timestamp=payload.get("timestamp"),
                claimed_sender_node_id=payload.get("sender_node_id"),
                claimed_sender_name=payload.get("sender_name"),
                claimed_sender_type=payload.get("sender_type"),
                claimed_agent_owner=payload.get("agent_owner"),
                signer_node_id=payload.get("signer_node_id"),
                signature=payload.get("signature"),
                preimage_version=payload.get("preimage_version"),
                text=text,
            )
        except Exception as exc:
            rejected_records.note_failure(exc)
            self.logger.exception(
                "The refused group record %s could not be kept in the rejected-records store",
                str(payload.get("message_id"))[:8],
            )
            return
        await self.service.local_api.broadcast_event(rejected_records.UI_EVENT, entry)

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_TEXT message.

        Routes message to group conversation, deduplicates, broadcasts to UI,
        and feeds to conversation monitor for knowledge extraction.

        Args:
            sender_node_id: Node ID of message sender
            payload: Contains group_id, text, sender_name, message_id (v0.20.0+)
        """
        group_id = payload.get("group_id")
        text = payload.get("text")
        sender_name = payload.get("sender_name", sender_node_id)
        # The node that handed this frame over, kept before `sender_node_id`
        # is reassigned to the author a signature names further down. The
        # refused-record row names this one, and so does the conflict check.
        transport_node_id = sender_node_id

        # A group this node does not hold: dropped before anything else, so the
        # id never names a folder, a 1:1 history or a wake. The member check
        # needs the author, so it follows the signature check below.
        if not group_id or self.service.group_manager.get_group(group_id) is None:
            shown_group = str(group_id)[:20]
            loud, for_pair, for_sender = self._note_drop_not_held(sender_node_id, shown_group)
            (self.logger.warning if loud else self.logger.debug)(
                "Dropped GROUP_TEXT from %s for group %s this node does not hold "
                "(%d for this group from this sender, %d from this sender, %d dropped so far)",
                sender_node_id[:20], shown_group, for_pair, for_sender, type(self).dropped_not_held,
            )
            return None

        # Who wrote this, as opposed to who handed it over. In a star the two
        # differ: a relayed message arrives on the relay's socket, and taking
        # the author from the transport recorded seven of nine messages under
        # the wrong node on the edges (measured 2026-08-06). A signature the
        # relay cannot forge is what tells them apart.
        refused: Dict[str, Any] = {}
        author_node_id, verification, signature_fields = self._authenticate_author(
            sender_node_id, payload, refused
        )
        if verification == "rejected":
            # A red row is a member's handover only: the node that handed the
            # refused record over is judged by the roster first, exactly as a
            # post's author is below, or a connected node outside the group
            # could put its own text into the chat as a red row and push
            # members' rows into the archive. What is not a member's is what
            # it was before the store existed: dropped with its log line, no
            # row, no event, and none of the record's text in this one.
            if not self._delivered_by_member(group_id, transport_node_id):
                self.logger.warning(
                    "Dropped the refused group record %s handed over by %s: "
                    "that node is not a member of %s",
                    str(payload.get("message_id"))[:8], str(transport_node_id)[:20], group_id,
                )
                return None
            await self._keep_rejected_record(transport_node_id, group_id, payload, text, refused)
            return None
        # A post is a member's: an author off our roster is refused before
        # dedup, relay and storage. Answered only when the author handed it
        # over itself; a relaying member is not the one refused, and the
        # word would tell it so.
        if author_node_id not in self.service.group_manager.get_group(group_id).members:
            if author_node_id == sender_node_id:
                await refuse_group_access(
                    self.service.p2p_manager, sender_node_id, group_id, "GROUP_TEXT", self.logger,
                )
            else:
                self.logger.warning(
                    "Dropped GROUP_TEXT %s in group %s relayed by %s: its author %s is not a member (%s)",
                    str(payload.get("message_id"))[:8], group_id, sender_node_id[:20],
                    str(author_node_id)[:20], verification,
                )
                # A member's handover only, like every red row: what a node
                # outside the roster hands over is dropped as it always was,
                # or that node could put its own text into the chat as a row.
                # The row names the member that relayed the post, not the
                # author as a fault — the claimed author is the record's
                # say-so; the member is what this node watched hand it over.
                if self._delivered_by_member(group_id, transport_node_id):
                    await self._keep_rejected_record(
                        transport_node_id, group_id, payload, text, {"reason": "not_a_member"})
            return None
        if verification == "unverified" and author_node_id != sender_node_id:
            # Stored anyway — refusing on first contact would be a denial of
            # service against ourselves — but ask, so "unverified" is a state
            # this record passes through rather than one it retires in.
            await self._ask_for_certificate(author_node_id, sender_node_id)
        sender_node_id = author_node_id
        # Kept and shown as any record (the UI folds it), never passed on.
        blocked_author = _is_blocked(self.service, sender_node_id, payload.get("agent_owner"))

        # v0.20.0: Use sender-provided message_id if available, else generate for backwards compat
        message_id = payload.get("message_id")
        if not message_id:
            # Fallback for older clients
            message_id = hashlib.sha256(
                f"{group_id}:{sender_node_id}:{text}:{int(time.time() * 1000)}".encode()
            ).hexdigest()[:16]

        # The group's monitor, loaded here rather than read out of the map:
        # the conflict check and the on-disk dedup below both read what this
        # node already holds, and a `.get` left both blind until some other
        # path happened to load the group — two records of one id entered the
        # history, the rewrite was relayed, and no row named it. The same call
        # the store step below makes, so at most one monitor is built.
        monitor = self.service._get_or_create_conversation_monitor(group_id)

        # A record this node already holds under that id, with a different
        # content, is not a duplicate: a node can rewrite an old record of its
        # own, sign the new content with its own key, and every check passes —
        # so the content is what has to be looked at, before either dedup can
        # drop the frame in silence. The held copy stands exactly as it is; the
        # arriving one is kept as a rejected record (reason `conflict`) and
        # shown as the red row, stored nowhere, relayed never, answered nothing.
        # The same id with the same content stays the duplicate it always was.
        # A member's handover only, like every red row: an outsider's rewrite
        # falls to the dedup below, as it did before there was a conflict.
        if monitor.held_copy_conflicts(
                message_id, payload.get("text"), payload.get("content_hash")):
            if not self._delivered_by_member(group_id, transport_node_id):
                self.logger.warning(
                    "Dropped the conflicting group record %s handed over by %s: "
                    "that node is not a member of %s",
                    str(message_id)[:8], str(transport_node_id)[:20], group_id,
                )
            else:
                await self._keep_rejected_record(
                    transport_node_id, group_id, payload, text, {"reason": "conflict"})
                return None

        # Deduplication: runtime set (survives within session)
        dedup_key = f"{group_id}:{message_id}"
        if dedup_key in self.service._processed_message_ids:
            self.logger.debug("Duplicate group message from %s, skipping", sender_node_id)
            return None

        # Deduplication: check history on disk (survives across restarts)
        if message_id in monitor.message_ids:
            self.logger.debug("Duplicate group message %s (already in history), skipping", message_id[:8])
            self.service._processed_message_ids.add(dedup_key)
            return None

        self.service._processed_message_ids.add(dedup_key)  # bounds itself, oldest out first

        group = self.service.group_manager.get_group(group_id)

        # Use sender-provided timestamp if available (v0.20.0)
        timestamp = payload.get("timestamp", datetime.now(timezone.utc).isoformat())

        # Persist first, then broadcast to UI, then relay. Storing before
        # broadcasting and relaying ensures a stop during relay leaves the
        # first copy on disk so a later rewrite under the same message_id hits
        # held_copy_conflicts, assigns msg_index before broadcast_event runs,
        # and delivers UI events in msg_index order without waiting on relay.
        msg_index = None
        persisted = False
        was_dirty = getattr(monitor, "_history_dirty", None)
        try:
            conv_message = ConvMessage(
                message_id=message_id,
                conversation_id=group_id,
                sender_node_id=sender_node_id,
                sender_name=sender_name,
                text=text,
                timestamp=timestamp,  # v0.20.0: Use sender-provided timestamp
                sender_type=payload.get("sender_type"),
                agent_owner=payload.get("agent_owner"),
                # Covered by the carried hash; stored without them, the copy
                # fails its own signature on re-export. [] hashes as None.
                tool_calls=payload.get("tool_calls") or None,
                signature_fields=signature_fields,
                # What `_authenticate_author` concluded above. It used to ride
                # the broadcast below and stop there, so a record this node
                # still held said nothing about its own check after a reload
                # (the readers' "legacy" default is a guess, not a verdict).
                # Stored for verified, unverified and legacy alike: `legacy`
                # names the check that found nothing to recompute, and leaving
                # it off would let add_message mark a peer's record "own".
                verification=verification,
                # The writer's kind, decided against the group's registrations
                # as this node holds them at arrival and never re-derived.
                # Only an external agent needs a stored fact; everything else
                # is read off `sender_type` when the line is rendered.
                author_kind=arrival_author_kind(
                    group, sender_node_id, sender_name, payload.get("sender_type")),
                # Only where the author's signature covers it.
                mention_depth=(
                    payload.get("mention_depth")
                    if signature_fields
                    and signature_fields.get("preimage_version") not in _PREIMAGES_WITHOUT_MENTION_DEPTH
                    else None
                ),
            )

            # Buffer message for manual extraction
            await monitor.on_message(conv_message)
            saved = monitor.save_history()
            persisted = saved is not False

            history = monitor.get_message_history()
            if history and history[-1].get("id") == message_id:
                msg_index = history[-1].get("msg_index")
        except Exception as e:
            self.logger.error("Error in group conversation monitoring: %s", e, exc_info=True)
            persisted = False

        if not persisted:
            self.service._processed_message_ids.discard(dedup_key)
            rollback = getattr(monitor, "rollback_unsaved_message", None)
            if callable(rollback):
                rollback(message_id, previous_dirty=was_dirty)
            if blocked_author:
                self.logger.warning(
                    "Group message %s in %s by blocked node %s was not persisted: "
                    "dropped, not relayed, wakes nobody",
                    str(message_id)[:8], group_id, blocked_author,
                )
            else:
                self.logger.warning(
                    "Skipped broadcast and relay for group message %s in %s: history was not persisted",
                    str(message_id)[:8], group_id,
                )
            return None

        # Broadcast to UI before relaying so UI receives messages in persisted msg_index order
        await self.service.local_api.broadcast_event("group_text_received", {
            "group_id": group_id,
            "sender_node_id": sender_node_id,
            "sender_name": sender_name,
            "sender_type": payload.get("sender_type", "human"),
            "agent_owner": payload.get("agent_owner"),
            "text": text,
            "message_id": message_id,
            "timestamp": timestamp,
            "mentions": payload.get("mentions", []),
            "verification": verification,
            "msg_index": msg_index,
        })

        # Relay to group members the sender may not be directly connected to.
        # In a star topology (B<->A<->C, but B!->C), A must relay B's message to C.
        # Dedup key already set above prevents relay loops.
        if blocked_author:
            self.logger.info(
                "Group message %s in %s is by blocked node %s: stored, not relayed, wakes nobody",
                str(message_id)[:8], group_id, blocked_author,
            )
        elif group:
            relay_msg = {"command": "GROUP_TEXT", "payload": payload}
            for member_id in group.members:
                if member_id == self.service.p2p_manager.node_id:
                    continue  # Skip self
                if member_id == sender_node_id:
                    continue  # Skip original sender
                if member_id in self.service.p2p_manager.peers:
                    try:
                        await self.service.p2p_manager.send_message_to_peer(member_id, relay_msg)
                        self.logger.debug(
                            "Relayed GROUP_TEXT %s from %s to %s",
                            message_id[:8], sender_node_id[:20], member_id[:20]
                        )
                    except Exception as e:
                        self.logger.error(
                            "Failed to relay group message to %s: %s", member_id[:20], e
                        )

        # Detect @Ark / @CC mentions and route to agents
        if not blocked_author:
            await self._handle_agent_mentions(group_id, payload, text, sender_name, sender_node_id,
                                              verification=verification)

        return None

    async def _handle_agent_mentions(
        self,
        group_id: str,
        payload: Dict[str, Any],
        text: str,
        sender_name: str,
        sender_node_id: str,
        verification: str = "legacy",
    ) -> None:
        """Detect @agent and @CC mentions and route to respective agents.

        A human's post routes as on the send path. An agent's post routes only
        while its signed `mention_depth` is below the bound (Mike's call,
        2026-10-20, "A, depth 1"; specs/dptp_v1.md §4.3), never by `@all`, and
        the agent it wakes answers one level deeper — so the reply to a
        cross-node agent mention wakes nobody on another node.
        """
        from dpc_client_core.service import (
            CROSS_NODE_MENTION_DEPTH_LIMIT,
            EXTERNAL_AGENT_PREFIX,
            external_agents_to_wake,
            group_agents_to_wake,
            mentions_in_order,
        )

        message_id = payload.get("message_id")
        is_agent_post, depth = signed_mention_depth(payload, verification)
        if is_agent_post and (depth is None or depth >= CROSS_NODE_MENTION_DEPTH_LIMIT):
            self.logger.debug(
                "Agent post %s from peer %s in group %s wakes nobody: %s",
                str(message_id)[:8], sender_name, group_id,
                f"mention_depth {depth} is not below {CROSS_NODE_MENTION_DEPTH_LIMIT}"
                if depth is not None else
                f"no signed mention_depth (verdict {verification}, "
                f"preimage {payload.get('preimage_version')})")
            return
        reply_depth = depth + 1 if is_agent_post else 0
        # Who asked (ADR-053 step 1, D-a): the author node, the verdict and the signed
        # sender_type. Not verified is foreign and of unknown kind, whatever node it claims.
        from dpc_client_core.dpc_agent.agent import peer_post_asker
        asker = peer_post_asker(sender_node_id, sender_name, verification, is_agent_post,
                                getattr(self.service.p2p_manager, "node_id", None))

        mentions_list = mentions_in_order(text)
        mention_names = set(mentions_list)
        self.logger.debug(
            "_handle_agent_mentions (peer path): mentions=%s in group %s (sender=%s)",
            mention_names, group_id, sender_name)
        if not mention_names:
            return
        # The signature's verdict is on every wake line (ADR-053 D-a): an asker is an own
        # node only when it is `verified`.
        if is_agent_post:
            wake_line = ("Group @%s mention from peer agent %s at mention_depth " + str(depth)
                         + f" (signature {verification})" + " — %s in group %s")
        else:
            wake_line = ("Group @%s mention from peer %s" + f" (signature {verification})"
                         + " — %s in group %s")
        sender_lower = sender_name.lower() if sender_name else ""

        # Get allowed agents for this group from metadata
        group = self.service.group_manager.get_group(group_id) if self.service.group_manager else None
        node_id = self.service.p2p_manager.node_id
        allowed_agents = set(group.agents.get(node_id, [])) if group else set()

        # Every embedded agent listed for this node, matched and ordered as on the send
        # path (service.group_agents_to_wake); until 2026-12-14 only the default agent was
        # asked, so a peer's @mention of any other agent here woke nobody, silently. A peer's
        # `@all` wakes no embedded agent here: it never did, and this does not widen it.
        woken_agents = group_agents_to_wake(self.service, allowed_agents, mentions_list,
                                            mention_all=False, sender_name=sender_name)
        for aid, _aname, matched in woken_agents:
            self.logger.info(wake_line, matched, sender_name, f"invoking agent {aid}", group_id)
            await self._invoke_agent(group_id, text, sender_name,
                                     message_id, mention_depth=reply_depth,
                                     sender_node_id=sender_node_id, asker=asker,
                                     agent_id=aid)
        # A name no listed agent answers to, so the next silence explains itself.
        answered = {m for _aid, _aname, m in woken_agents} | {
            a[len(EXTERNAL_AGENT_PREFIX):].lower() for a in allowed_agents
            if a.startswith(EXTERNAL_AGENT_PREFIX)}
        for name in mentions_list:
            if name != "all" and name != sender_lower and name not in answered:
                self.logger.debug("Skipping @%s — no embedded agent listed for this node in "
                                  "metadata.agents for %s answers to it (listed: %s)",
                                  name, group_id, sorted(allowed_agents))

        # External agents. The embedded path above asks whether the agent is
        # registered to THIS node; until 2026-09-03 this path asked nothing at all,
        # so one `@CC` woke every machine running a bridge under that name — each
        # with a different working tree and a different memory, and the reply from
        # the one that could not do the work looked exactly like the reply from the
        # one that could.
        #
        # Transitional on purpose (Mike, 2026-09-03, chose this over a migration).
        # Nothing was registrable before the Group Settings field existed, so gating
        # on registration from the first run would have left `@CC` waking nobody,
        # silently, everywhere. Instead: once this node has registered at least one
        # external agent for this group, registration decides; until then the old
        # behaviour stands and says so. The gate arrives per group, on the day
        # somebody fills the field, rather than on a release date.
        cc_name = self.service.get_cc_display_name().lower()
        # Same rule as the send path: @all is a human's word. A post whose signature did not
        # verify is of unknown kind (ADR-053 D-a, Zcode's review): it may name an agent, whose
        # turn then has a foreign asker, but it does not speak for every agent at once.
        mention_all = "all" in mention_names and not is_agent_post and verification == "verified"
        room_of = getattr(self.service, "_group_room", None)
        room_kind = ((room_of(group_id) or {}) if callable(room_of) else {}).get("kind")
        woken, warn = external_agents_to_wake(
            allowed_agents, mention_names, cc_name,
            mention_all=mention_all,
            sender_name=sender_lower,
            fallback_allowed=room_kind in (None, "personal_group"),
        )
        if warn:
            self.logger.warning(
                "@%s answered in %s by name alone — nothing is registered for this "
                "node in that group, so every node carrying this name answers. "
                "Register it in Group Settings to address one machine.",
                cc_name, group_id)

        chat_context = self._group_chat_context(group_id) if woken else None
        room_of = getattr(self.service, "_group_room", None)
        room = room_of(group_id) if woken and callable(room_of) else None
        for tag in sorted(woken):
            # Broadcast event — the MCP server bridge subscribes and queues it.
            # `agent_tag` says which name was matched: with several external agents
            # on one node, the bridge cannot tell from the text alone.
            # `mention_depth` is the depth its reply carries — the value the
            # embedded agent above is given — so a bridge on each of two nodes
            # cannot reset the count at every crossing (specs/dptp_v1.md §4.3).
            self.logger.info(wake_line, tag, sender_name,
                             "broadcasting cc_group_mention", group_id)
            await self.service.local_api.broadcast_event("cc_group_mention", {
                "group_id": group_id,
                "text": text,
                "sender_name": sender_name,
                "sender_node_id": sender_node_id,
                "agent_tag": tag,
                "mention_depth": reply_depth,
                # The block the embedded agent above gets.
                "chat_context": chat_context,
                # The room the external agent reads (ADR-049 Amendment 1); printed as [ROOM].
                "room": room,
                # Who asked (ADR-053), as an approval card names it; for the bridge to read.
                "asker": asker.card_fields(),
            })

    def _group_chat_context(self, group_id: str) -> Optional[Dict[str, Any]]:
        """The service's group block (service._group_chat_context); None when it has none."""
        builder = getattr(self.service, "_group_chat_context", None)
        return builder(group_id) if callable(builder) else None

    async def _invoke_agent(self, group_id: str, text: str, sender_name: str,
                            trigger_message_id: Optional[str] = None,
                            mention_depth: int = 0,
                            sender_node_id: Optional[str] = None,
                            asker: Optional[Any] = None,
                            agent_id: Optional[str] = None) -> None:
        """Invoke `agent_id` (the node's default agent when None) and post its response
        to the group. `get_manager` creates the manager when none is loaded yet.

        `asker` (ADR-053) goes to the agent and with its post: an own agent the post
        wakes on this node inherits it (Q2)."""
        try:
            dpc_provider = self.service.llm_manager.providers.get("dpc_agent")
            if not dpc_provider:
                self.logger.warning("_invoke_agent: dpc_agent provider not found")
                return
            agent_id = agent_id or self.service._get_default_agent_id()
            manager = dpc_provider.get_manager(agent_id)
            prompt = f"[Group chat — {sender_name} says]: {text}"
            response = await manager.process_message(
                message=prompt,
                conversation_id=group_id,
                sender_name=sender_name,
                chat_context=self._group_chat_context(group_id),
                _skip_history=True,
                trigger_message_id=trigger_message_id,
                message_source="group",
                sender_node_id=sender_node_id,
                asker=asker,
            )
            if response:
                agent_display = self.service._get_agent_display_name(agent_id)
                agent = getattr(manager, "_last_used_agent", None)
                trace = getattr(agent, "_last_trace", None) or {}
                # The Stop lines of a stopped turn, and who pressed Stop (service._invoke_agent_in_group).
                take = getattr(manager, "take_stop_notes", None)
                stop_notes = take(group_id) if callable(take) else []
                await self.service.send_group_agent_message(group_id, agent_display, response,
                                                            mention_depth=mention_depth,
                                                            asker=asker,
                                                            turn_end=trace.get("turn_end"),
                                                            stop_notes=stop_notes or None,
                                                            unbacked_claim=trace.get("unbacked_claim"),
                                                            stopped_by=next((n.get("who") for n in stop_notes
                                                                             if n.get("who")), None))
        except Exception as e:
            self.logger.error("Agent group response failed: %s", e, exc_info=True)


class GroupLeaveHandler(MessageHandler):
    """Handles GROUP_LEAVE messages (member departing group)."""

    @property
    def command_name(self) -> str:
        return "GROUP_LEAVE"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_LEAVE message.

        Remove departing member from local group metadata.

        Args:
            sender_node_id: Node ID of member leaving
            payload: Contains group_id
        """
        group_id = payload.get("group_id")

        self.logger.info(
            "Received GROUP_LEAVE from %s for group %s",
            sender_node_id[:20], group_id
        )

        # A member removing itself: the one roster change that needs no
        # creator. The manager refuses anything else, the creator leaving too.
        held = self.service.group_manager.get_group(group_id)
        was_member = held is not None and sender_node_id in held.members
        group = self.service.group_manager.remove_member(group_id, sender_node_id, sender_node_id)
        # Only a sender that was on the roster has left: the manager returns
        # the group unchanged for one that never was.
        if group and was_member and sender_node_id not in group.members:
            await self.service.local_api.broadcast_event("group_member_left", {
                "group_id": group_id,
                "node_id": sender_node_id,
                "member_name": _peer_display_name(self.service, sender_node_id),
                "remaining_members": group.members,
                "version": group.version,
            })

        return None


class GroupDeleteHandler(MessageHandler):
    """Handles GROUP_DELETE messages (creator deleting group)."""

    @property
    def command_name(self) -> str:
        return "GROUP_DELETE"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_DELETE message.

        Creator deleted the group. Remove local copy and clean up.

        Args:
            sender_node_id: Node ID of creator who deleted
            payload: Contains group_id
        """
        group_id = payload.get("group_id")

        self.logger.info(
            "Received GROUP_DELETE from %s for group %s",
            sender_node_id[:20], group_id
        )

        # Verify sender is the creator
        group = self.service.group_manager.get_group(group_id)
        if group is None:
            # Not held here: there is nothing to remove and no deletion to
            # announce, so a stranger cannot raise `group_deleted` for an id.
            self.logger.debug(
                "Ignoring GROUP_DELETE from %s for group %s this node does not hold",
                sender_node_id[:20], group_id
            )
            return None
        if group.created_by != sender_node_id:
            self.logger.warning(
                "Ignoring GROUP_DELETE from non-creator %s (creator: %s)",
                sender_node_id, group.created_by
            )
            return None

        # Capture group name before deletion for UI notification
        group_name = group.name

        # Remove local group data
        self.service.group_manager.handle_group_deleted(group_id)

        # Clean up conversation monitor
        if group_id in self.service.conversation_monitors:
            del self.service.conversation_monitors[group_id]

        # Notify UI
        await self.service.local_api.broadcast_event("group_deleted", {
            "group_id": group_id,
            "deleted_by": sender_node_id,
            "group_name": group_name,
        })

        return None


class GroupSyncHandler(MessageHandler):
    """Handles GROUP_SYNC messages (metadata reconciliation on connect)."""

    @property
    def command_name(self) -> str:
        return "GROUP_SYNC"

    async def _honour_session_marker(self, members_before, marker_before, applied) -> None:
        """Clear what predates a newly learned session boundary.

        This is the half of ADR-038 Q3 that pays for the field. A node that was
        away when the group agreed to start over comes back holding the whole
        history, and the next sync hands its copy to everyone else — the reset
        undone with nobody noticing. Reading the boundary and dropping what is
        older than it ends that, and it ends it symmetrically: whoever was away
        does the clearing, not whoever was present.

        The marker is only obeyed when every member of OUR roster from before
        this sync signed the reset. The evidence's own participant list, and
        the record's members, arrive in the same letter as the marker, so
        checking against either proves only that the sender agreed with itself.
        Unprovable evidence is left alone rather than trusted — the certificate
        may simply not have arrived yet, and the marker will be honoured when it
        does. The roster itself is still unsigned (ADR-038, Pending).
        """
        if applied is None:
            return
        marker = getattr(applied, "session_started_at", None)
        if not marker or same_moment(marker, marker_before):
            return
        # Moments, not strings (apply_sync has already refused a marker that is
        # unreadable or in the future).
        before, after = parse_moment(marker_before), parse_moment(marker)
        if after is None or (before is not None and after <= before):
            return

        if not members_before:
            self.logger.warning(
                "Session marker on %s arrived with no local roster to check it against — history untouched",
                applied.group_id,
            )
            return

        evidence = getattr(applied, "session_reset_evidence", None) or {}
        from dpc_client_core.signing import quorum_is_proven

        if evidence.get("conversation_id") != applied.group_id or not quorum_is_proven(
            proposal_id=evidence.get("proposal_id"),
            conversation_id=applied.group_id,
            participants=members_before,
            votes=evidence.get("votes"),
        ):
            self.logger.warning(
                "Session marker on %s is not backed by a provable quorum — history untouched",
                applied.group_id,
            )
            return

        # Loaded through the factory, not looked up: monitors are created
        # lazily, and nothing else trims by the stored marker, so skipping an
        # unloaded one left the older records on disk for good.
        monitor = self.service._get_or_create_conversation_monitor(applied.group_id)
        dropped = monitor.clear_before(marker)
        if dropped:
            self.logger.info(
                "Session marker on %s: %d message(s) older than %s moved to the archive",
                applied.group_id, dropped, marker,
            )
            await self.service.local_api.broadcast_event(
                "conversation_reset", {"conversation_id": applied.group_id}
            )

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_SYNC message.

        Reconcile group metadata with remote peer. Highest version wins.

        Args:
            sender_node_id: Node ID of sync source
            payload: Group metadata dict with version
        """
        group_id = payload.get("group_id")
        remote_version = payload.get("version", 0)

        if _is_blocked(self.service, sender_node_id):
            self.logger.info("Ignoring GROUP_SYNC for %s from blocked node %s",
                             group_id, sender_node_id)
            return None

        self.logger.info(
            "Received GROUP_SYNC from %s for group %s (v%d)",
            sender_node_id[:20], group_id, remote_version
        )

        # apply_sync decides by "highest version wins" and never learns who
        # sent it, so without this the roster belongs to whoever bids highest —
        # any connected peer, member or not. An invitation is GROUP_CREATE;
        # a sync is not a way into a group we have never heard of.
        local = self.service.group_manager.get_group(group_id) if group_id else None
        if not local:
            self.logger.warning(
                "Ignoring GROUP_SYNC from %s for unknown group %s",
                sender_node_id[:20], group_id
            )
            return None
        if sender_node_id not in local.members:
            self.logger.warning(
                "Ignoring GROUP_SYNC for %s: %s is not a member",
                group_id, sender_node_id[:20]
            )
            return None

        marker_before = local.session_started_at
        members_before = frozenset(local.members)

        result = self.service.group_manager.apply_sync(payload, sender_node_id)
        if result:
            listed = _is_blocked(self.service, *getattr(result, "members", ()))
            if listed:
                self.logger.info(
                    "GROUP_SYNC from %s lists blocked node %s in group %s: roster applied, "
                    "the block still holds", sender_node_id[:20], listed, group_id,
                )
        await self._honour_session_marker(members_before, marker_before, result)
        # Re-added by the same peer that refused us: the standing refusal is
        # spent, and without this the group would stay unasked until a restart.
        if result and self.service.p2p_manager.node_id in getattr(result, "members", ()):
            self.service.clear_group_access_denied(sender_node_id, group_id)
        elif result and self.service.p2p_manager.node_id in members_before:
            self.logger.warning(
                "Group %s: the roster from %s no longer lists this node; it is removed here, "
                "posting is refused, history kept", group_id, sender_node_id[:20],
            )
        if result:
            # Notify UI of updated group
            await self.service.local_api.broadcast_event("group_updated", {
                "group_id": result.group_id,
                "name": result.name,
                "topic": result.topic,
                "created_by": result.created_by,
                "members": result.members,
                "agents": result.agents,
                "agent_names": result.agent_names,
                "version": result.version,
            })

        # Request history if we have no local messages for this group
        if group_id:
            conv_dir = self.service.group_manager._get_conversation_dir(group_id)
            history_path = conv_dir / "history.json" if conv_dir else None
            needs_history = not history_path or not history_path.exists()
            if not needs_history and history_path and history_path.exists():
                try:
                    import json as _json
                    with open(history_path, encoding="utf-8") as f:
                        data = _json.load(f)
                    needs_history = len(data.get("messages", [])) == 0
                except Exception:
                    needs_history = True

            # A node with a boundary emptied its history on purpose; the status
            # exchange brings what lies inside its window, and asking for the
            # whole file here would hand the reset straight back.
            if needs_history and live_history_boundary_of(group_id):
                needs_history = False
            if needs_history and await send_history_status(
                self.service, sender_node_id, group_id
            ):
                self.logger.info("Opened history exchange for group %s with %s (local history empty)", group_id, sender_node_id[:16])

        return None


class GroupHistoryRequestHandler(MessageHandler):
    """Handles GROUP_HISTORY_REQUEST messages (peer requesting group chat history)."""

    @property
    def command_name(self) -> str:
        return "GROUP_HISTORY_REQUEST"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_HISTORY_REQUEST message.

        Send our group conversation history to the requesting peer.

        Args:
            sender_node_id: Node ID of requester
            payload: Contains group_id, and optionally `authors` — the node ids
                the requester found divergent. β has been sending that list
                since `8878a2da`; this handler used to ignore it and answer with
                the whole history, so every sync cost the full file no matter
                how little differed. A peer that predates the field sends none,
                and still gets everything.
        """
        group_id = payload.get("group_id")
        authors = payload.get("authors")
        # Exact records by hash — a voter fetching a proposal's extraction
        # window. Wins over `authors` when both are present.
        content_hashes = payload.get("content_hashes")
        # The pair's window; absent from a peer that predates it.
        since = payload.get("since") if isinstance(payload.get("since"), str) else None

        self.logger.info(
            "Received GROUP_HISTORY_REQUEST from %s for group %s (%s)",
            sender_node_id[:20], group_id,
            f"{len(content_hashes)} content hash(es)" if content_hashes is not None
            else "whole history" if authors is None
            else f"{len(authors)} author(s)",
        )

        if not may_share_group(self.service.group_manager, group_id, sender_node_id):
            await refuse_group_access(
                self.service.p2p_manager, sender_node_id, group_id,
                "GROUP_HISTORY_REQUEST", self.logger,
            )
            return None

        # Get conversation monitor for this group; load from disk if not in memory
        monitor = self.service.conversation_monitors.get(group_id)
        if not monitor:
            monitor = self.service._get_or_create_conversation_monitor(group_id)
        if not monitor:
            self.logger.debug("No conversation history for group %s", group_id)
            return None

        # Export history and send back
        if not hasattr(monitor, "export_history"):
            history = []
        elif content_hashes is not None:
            history = monitor.export_history(content_hashes=content_hashes)
        else:
            history = (monitor.export_history(authors=authors, since=since) if since
                       else monitor.export_history(authors=authors))
        response = {
            "group_id": group_id,
            "history": history,
        }
        if content_hashes is not None:
            response["content_hashes"] = content_hashes
        # Echoed so the asker can tell this answer from an assertion.
        request_id = payload.get("request_id")
        if request_id:
            response["request_id"] = request_id
        # Say what the answer covers. Without it a filtered reply is
        # indistinguishable from a complete one that happens to be short.
        if authors is not None:
            response["authors"] = authors
        await self.service.p2p_manager.send_message_to_peer(sender_node_id, {
            "command": "GROUP_HISTORY_RESPONSE",
            "payload": response,
        })

        return None


class GroupHistoryResponseHandler(MessageHandler):
    """Handles GROUP_HISTORY_RESPONSE messages (receiving group chat history)."""

    @property
    def command_name(self) -> str:
        return "GROUP_HISTORY_RESPONSE"

    def _arrival_author_kind_of(self, group_id):
        """The merge route's stamp: a callback answering the writer's kind of
        each arriving record from the group's registrations as this node holds
        them at the batch's arrival (`author_kind.merge_stamp_for`). The monitor
        knows what a group is not; this handler knows the group manager, and
        the callback is the seam between the two."""
        group = (self.service.group_manager.get_group(group_id)
                 if self.service.group_manager else None)
        return merge_stamp_for(group)

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_HISTORY_RESPONSE message.

        Import received group conversation history.

        Args:
            sender_node_id: Node ID of history provider
            payload: Contains group_id and history array
        """
        group_id = payload.get("group_id")
        history = payload.get("history", [])
        # Present when the answer was limited to the authors we asked about, so
        # a short reply can be told apart from a short history.
        authors = payload.get("authors")

        self.logger.info(
            "Received GROUP_HISTORY_RESPONSE from %s for group %s (%d messages, %s)",
            sender_node_id[:20], group_id, len(history),
            "whole history" if authors is None else f"limited to {len(authors)} author(s)",
        )

        # An answer, not a request — so it is dropped rather than refused out
        # loud. Sending a denial here would answer a message we never invited.
        if not may_share_group(self.service.group_manager, group_id, sender_node_id):
            self.logger.warning(
                "Discarding GROUP_HISTORY_RESPONSE from %s for group %s: "
                "unknown group or sender is not a member",
                sender_node_id[:20], group_id,
            )
            return None

        # A GROUP_HISTORY_RESPONSE merges into a conversation, so an unclaimed
        # one is an assertion rather than a reply. The 1:1 twin has refused
        # unclaimed answers since `3e49b044`; the group path was added by the
        # v0.20.0 hash sync and never got it, so any connected member could push
        # a history nobody asked for. `claim_any` tolerates a peer on the older
        # build that answers without echoing the id.
        request_id = payload.get("request_id")
        claimed = (
            self.service.history_requests.claim(sender_node_id, group_id, request_id)
            if request_id
            else self.service.history_requests.claim_any(sender_node_id, group_id)
        )
        if not claimed:
            self.logger.warning(
                "Discarding unsolicited group history from %s for %s (request_id %s)",
                sender_node_id[:20], group_id, request_id,
            )
            return None

        # A vote waiting on records of this group is re-tried after every
        # answer, including an empty one: "the peer had nothing" is an outcome
        # a deferred vote needs to hear too.
        retry_votes = getattr(
            getattr(self.service, "knowledge_service", None), "retry_pending_votes", None
        )

        if not history:
            if retry_votes is not None:
                await retry_votes(group_id, rejected=[], request_id=request_id)
            return None

        monitor = self.service._get_or_create_conversation_monitor(group_id)
        known = set(getattr(monitor, "message_ids", None) or ())
        history = self._withhold_records_off_the_roster(group_id, sender_node_id, history, known)
        if not history:
            if retry_votes is not None:
                await retry_votes(group_id, rejected=[], request_id=request_id)
            return None

        # v0.20.0: Use merge_history instead of import_history
        # This handles duplicates and saves to disk
        rejected = []
        merged = []
        if hasattr(monitor, "merge_history"):
            # merge_history returns a count; which records it added is read off
            # the ids, with no await between the two reads, so a second answer
            # arriving a few ms later finds them present and adds nothing.
            added = monitor.merge_history(history, transport_node_id=sender_node_id,
                                          author_kind_of=self._arrival_author_kind_of(group_id))
            if added:
                incoming = {m.get("id") for m in history if isinstance(m, dict)}
                merged = [m for m in getattr(monitor, "message_history", [])
                          if m.get("id") and m["id"] in incoming and m["id"] not in known]
            rejected = list(getattr(monitor, "last_merge_rejected", []) or [])
            # The chat's red rows: each record this merge refused and kept is
            # one `group_record_rejected` event, as the live path sends.
            for entry in getattr(monitor, "last_merge_recorded", None) or []:
                await self.service.local_api.broadcast_event(rejected_records.UI_EVENT, entry)
            self.logger.info(
                "Merged %d new messages into group %s history (%d older than the boundary archived)",
                added, group_id, getattr(monitor, "last_merge_archived", 0) or 0,
            )
        elif hasattr(monitor, "import_history"):
            # Fallback for older monitors
            monitor.import_history(history)

        if retry_votes is not None:
            await retry_votes(group_id, rejected=rejected, request_id=request_id)

        # A voice record that came by this answer takes the transcription a member
        # sent ahead of it, and the open chat is told as for a live attach.
        await settle_parked_transcriptions(self.service, group_id)

        # Notify UI to refresh chat
        await self.service.local_api.broadcast_event("group_history_synced", {
            "group_id": group_id,
            "message_count": len(history),
        })

        # No GROUP_TEXT carried these — their node had no link when they were
        # posted — so this is the only place their mentions can be routed.
        await self._wake_merged_mentions(group_id, merged)

        return None

    def _withhold_records_off_the_roster(self, group_id: str, sender_node_id: str,
                                         history: list, held_ids: set) -> list:
        """The records of this answer that may be merged as new.

        A record by an author off our CURRENT roster is not merged as new and
        so wakes nobody; records already held, and records naming no author,
        stay. Trade-off: with no removal time, a post made while a member looks
        like one made after removal, so a former member's old post this node
        never got is withheld too; the other way a stale member hands a removed
        node's post to the creator. Full fix: card
        A-FORMER-MEMBERS-OLD-POST-IS-WITHHELD-FROM-HISTORY-SYNC-WHILE-THE-ROSTER-KEEPS-NO-REMOVAL-TIME.
        """
        group = self.service.group_manager.get_group(group_id)
        kept, withheld = [], []
        for record in history:
            author = record.get("sender_node_id") if isinstance(record, dict) else None
            already_held = isinstance(record, dict) and record.get("id") in held_ids
            (withheld if not already_held and off_the_roster(group, author) else kept).append(record)
        if withheld:
            self.logger.warning(
                "Withheld %d record(s) of group %s from %s's history answer: author(s) %s not on "
                "this node's current roster (a former member's post is not merged as new)",
                len(withheld), group_id, sender_node_id[:20],
                ", ".join(sorted({str(r.get("sender_node_id"))[:20] for r in withheld})),
            )
        return kept

    async def _wake_merged_mentions(self, group_id: str, merged: list) -> None:
        """Route the mentions in records this merge added, once, as live.

        Once: a record already in the history was routed live or by an earlier
        merge, so only what this merge added is read — across restarts too,
        with nothing stored. Only within SYNCED_MENTION_MAX_AGE of the record's
        own timestamp, the sender's clock: ours is "now" for anything synced.
        Who is woken, the verdict and the depth bound are the live path's own
        `_handle_agent_mentions`. Oldest first. A reply by someone else does
        not cancel the wake (Mike's call, 2026-10-30).
        """
        from dpc_client_core.service import mentions_in

        now = datetime.now(timezone.utc)
        processed = getattr(self.service, "_processed_message_ids", None)
        due = []
        for record in merged:
            if not mentions_in(record.get("content")):
                continue
            message_id = record.get("id")
            # A record that names no author is merged (a legacy one carries none,
            # and our own group voice send writes none) but wakes nobody: the roster
            # check below skips an empty id, and an agent must not be started by
            # words nobody is answerable for.
            if not record.get("sender_node_id"):
                self.logger.info("Synced mention %s in group %s wakes nobody: the record names no author",
                                 str(message_id)[:8], group_id)
                continue
            # An agent's file post wakes nobody on its sending node (send_group_agent_file:
            # its caption is a line under a file); the synced copy carries the caption, and
            # it wakes nobody here either (Zcode #176).
            if agent_file_record(record):
                self.logger.info("Synced mention %s in group %s wakes nobody: the caption of "
                                 "an agent's file post", str(message_id)[:8], group_id)
                continue
            blocked = _is_blocked(self.service, record.get("sender_node_id"), record.get("agent_owner"))
            if blocked:
                self.logger.info("Synced mention %s in group %s wakes nobody: by blocked node %s",
                                 str(message_id)[:8], group_id, blocked)
                continue
            # Merged as a member's; the roster may have moved during the awaits since.
            outsider = off_the_roster(self.service.group_manager.get_group(group_id),
                                      record.get("sender_node_id"))
            if outsider:
                self.logger.info("Synced mention %s in group %s wakes nobody: %s is not a member",
                                 str(message_id)[:8], group_id, outsider[:20])
                continue
            moment = parse_moment(record.get("timestamp"))
            # A timestamp ahead of our clock by no more than the clock skew
            # counts as age 0; further ahead it is no age at all, so a node
            # with a fast clock cannot make an old mention fresh.
            if moment is not None and moment > now + BOUNDARY_CLOCK_SKEW:
                moment = None
            age = None if moment is None else max(now - moment, timedelta(0))
            if age is None or age > SYNCED_MENTION_MAX_AGE:
                self.logger.info(
                    "Synced mention %s in group %s wakes nobody: %s",
                    str(message_id)[:8], group_id,
                    "no readable timestamp" if age is None
                    else f"{int(age.total_seconds())}s old, more than "
                         f"{int(SYNCED_MENTION_MAX_AGE.total_seconds())}s")
                continue
            # The live handler marks a GROUP_TEXT here before its first await,
            # so a copy it is still storing is routed there, not twice.
            dedup_key = f"{group_id}:{message_id}"
            if processed is not None:
                if dedup_key in processed:
                    continue
                processed.add(dedup_key)
            due.append(record)

        # Oldest first needs no sort: a merge that added anything leaves the
        # history in time order (restore_chronological_order).
        live = GroupTextHandler(self.service) if due else None
        for record in due:
            sender_node_id = record.get("sender_node_id")
            payload = {
                "message_id": record.get("id"),
                "preimage_version": record.get("preimage_version"),
                "sender_type": record.get("sender_type"),
                "mention_depth": record.get("mention_depth"),
                # The export's spelling of the live payload's `is_agent`.
                "is_agent": record.get("is_agent", record.get("isAgent", False)),
            }
            # `verification` was written by merge_history, never read off the wire.
            await live._handle_agent_mentions(
                group_id, payload, record.get("content") or "",
                record.get("sender_name") or sender_node_id, sender_node_id,
                verification=record.get("verification", "legacy"),
            )


class GroupHistoryStatusHandler(MessageHandler):
    """Handles GROUP_HISTORY_STATUS messages (v0.20.0 hash-based sync).

    Exchange history hashes to determine if sync is needed.
    """

    @property
    def command_name(self) -> str:
        return "GROUP_HISTORY_STATUS"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_HISTORY_STATUS message.

        Compare hashes and request history if peer has newer/different messages.

        Args:
            sender_node_id: Node ID of peer
            payload: Contains group_id, history_hash, message_count
        """
        group_id = payload.get("group_id")
        remote_hash = payload.get("history_hash", "")
        remote_count = payload.get("message_count", 0)
        is_reply = payload.get("is_reply", False)

        self.logger.debug(
            "Received GROUP_HISTORY_STATUS from %s for group %s (hash=%s, count=%d)",
            sender_node_id[:20], group_id, remote_hash[:16], remote_count
        )

        # Before the reply, which would otherwise disclose our count and digest
        # for a group this peer has no part in.
        if not may_share_group(self.service.group_manager, group_id, sender_node_id):
            await refuse_group_access(
                self.service.p2p_manager, sender_node_id, group_id,
                "GROUP_HISTORY_STATUS", self.logger,
            )
            return None

        # Peek disk when the monitor is not loaded this session — which,
        # monitors being lazy, is the usual case. Without a digest both sides
        # fell back to comparing chain tips, which never match between honest
        # nodes.
        monitor = self.service.conversation_monitors.get(group_id)
        own_boundary = (
            getattr(monitor, "live_history_boundary", None) if monitor is not None
            and hasattr(monitor, "compute_history_hash")
            else live_history_boundary_of(group_id)
        )
        peer_boundary = accepted_peer_boundary(
            payload.get(LIVE_HISTORY_BOUNDARY_KEY), group_id, sender_node_id
        )
        # The pair compares only what lies inside the later of the two
        # boundaries (ADR-037, amendment 2026-09-23).
        window = later_boundary(own_boundary, peer_boundary)
        local = history_status_for(group_id, monitor, since=window)
        local_hash = local["history_hash"]
        local_count = local["message_count"]
        local_digest = local["history_digest"]

        # A peer that predates the boundary sends no `digest_since`; its digest
        # covers its whole history and is compared as before.
        # Every status this build sends carries the key, via history_status_for.
        legacy_peer = "digest_since" not in payload
        comparable = legacy_peer or same_moment(payload.get("digest_since"), window)
        if legacy_peer:
            self.logger.debug(
                "Group %s: status from %s carries no digest_since — an older build, "
                "compared over its whole history", group_id, sender_node_id[:20],
            )
        elif peer_boundary is None and payload.get(LIVE_HISTORY_BOUNDARY_KEY) is None:
            self.logger.debug("Group %s: %s has no live-history boundary", group_id, sender_node_id[:20])

        # Reply only to the initiating STATUS, to prevent ping-pong: A sends
        # STATUS, B replies once with is_reply=True, A does not reply again.
        # One exception, sent at most once: the initiator digested over its own
        # boundary alone, so when the peer's boundary is later the peer could
        # not compare it, and gets one more status over the pair's window.
        if not is_reply:
            await self._send_status(sender_node_id, dict(local, is_reply=True))
        elif (not legacy_peer and not payload.get("is_correction")
              and not same_moment(window, own_boundary)):
            await self._send_status(
                sender_node_id, dict(local, is_reply=True, is_correction=True)
            )

        if not comparable:
            self.logger.debug(
                "Group %s: %s digested since %s, the pair's window is %s — not compared",
                group_id, sender_node_id[:20], payload.get("digest_since"), window,
            )
            return None

        remote_digest = payload.get("history_digest")
        if remote_digest and local_digest:
            # The order-independent comparison. `history_hash` below is the tip
            # of a chain covering msg_index, prev_hash and role — the first two
            # follow arrival order and the third is per reader, so between two
            # honest nodes it never matched and the alarm never stopped.
            differing = authors_that_differ_between(local_digest, remote_digest)
            if not differing:
                self.logger.debug("Group %s: histories agree (%d messages)", group_id, local_count)
                return None
            # Not asked for: the answer would be withheld anyway
            # (GroupHistoryResponseHandler._withhold_records_off_the_roster), and
            # asking would repeat at every status for as long as the two differ.
            group = self.service.group_manager.get_group(group_id)
            former = [a for a in differing if off_the_roster(group, a)]
            if former:
                differing = [a for a in differing if a not in former]
                self.logger.info(
                    "Group %s: not asking %s for %d author(s) off the current roster",
                    group_id, sender_node_id[:20], len(former),
                )
                if not differing:
                    return None
            self.logger.info(
                "Requesting history sync for group %s: differs for %d author(s) since %s",
                group_id, len(differing), window,
            )
            await self._request_history(
                sender_node_id, group_id, window, authors=differing
            )
            return None

        # Peer predates the digest: fall back to the old tip comparison, which
        # over-reports but is all a legacy node can answer.
        if remote_hash != local_hash:
            self.logger.info(
                "Requesting history sync for group %s (local: %d, remote: %d)",
                group_id, local_count, remote_count
            )
            await self._request_history(sender_node_id, group_id, window)

        return None

    async def _send_status(self, peer: str, payload: Dict[str, Any]) -> None:
        await self.service.p2p_manager.send_message_to_peer(peer, {
            "command": "GROUP_HISTORY_STATUS",
            "payload": payload,
        })

    async def _request_history(self, peer: str, group_id: str, window: Optional[str],
                               authors: Optional[list] = None) -> None:
        # Two statuses cross when both sides open the exchange (a re-add), and
        # each would ask for the same records twice. A request still in flight
        # that covers these authors over the same window answers this one.
        wanted = None if authors is None else frozenset(authors)
        in_flight = getattr(self, "_in_flight", None)
        if in_flight is None:
            in_flight = self._in_flight = {}
        previous = in_flight.get((peer, group_id))
        if previous is not None:
            prev_id, prev_window, prev_authors = previous
            if (self.service.history_requests.is_outstanding(peer, group_id, prev_id)
                    and same_moment(prev_window, window)
                    and (prev_authors is None or (wanted is not None and wanted <= prev_authors))):
                self.logger.debug(
                    "Group %s: a request to %s covering these authors is in flight",
                    group_id, peer[:20],
                )
                return
        request_id = uuid.uuid4().hex[:8]
        self.service.history_requests.note(peer, group_id, request_id)
        in_flight[(peer, group_id)] = (request_id, window, wanted)
        request: Dict[str, Any] = {"group_id": group_id, "request_id": request_id}
        if authors is not None:
            request["authors"] = authors
        # The answering side exports nothing older than the pair's window.
        if window:
            request["since"] = window
        await self.service.p2p_manager.send_message_to_peer(peer, {
            "command": "GROUP_HISTORY_REQUEST",
            "payload": request,
        })


class GroupDeletedStatusHandler(MessageHandler):
    """Handles GROUP_DELETED_STATUS messages (v0.20.0 offline deletion notification).

    Exchange deleted group IDs to ensure eventually consistent deletion.
    """

    @property
    def command_name(self) -> str:
        return "GROUP_DELETED_STATUS"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle GROUP_DELETED_STATUS message.

        Check if we have any groups that were deleted by the peer and remove them.

        Args:
            sender_node_id: Node ID of peer
            payload: Contains deleted_groups list
        """
        deleted_groups = payload.get("deleted_groups", [])

        if not deleted_groups:
            return None

        self.logger.debug(
            "Received GROUP_DELETED_STATUS from %s with %d deleted groups",
            sender_node_id[:20], len(deleted_groups)
        )

        # Check if we have any of the deleted groups
        removed_count = 0
        for group_id in deleted_groups:
            group = self.service.group_manager.get_group(group_id)
            if group:
                # Verify the deleter was the creator
                if group.created_by == sender_node_id:
                    self.logger.info(
                        "Removing locally deleted group %s (deleted by creator %s)",
                        group_id, sender_node_id[:20]
                    )
                    group_name = group.name

                    # Remove local group data
                    self.service.group_manager.handle_group_deleted(group_id)

                    # Clean up conversation monitor
                    if group_id in self.service.conversation_monitors:
                        del self.service.conversation_monitors[group_id]

                    # Notify UI
                    await self.service.local_api.broadcast_event("group_deleted", {
                        "group_id": group_id,
                        "deleted_by": sender_node_id,
                        "group_name": group_name,
                    })
                    removed_count += 1

        if removed_count > 0:
            self.logger.info("Removed %d groups based on deleted status from %s", removed_count, sender_node_id[:20])

        return None


class GroupAccessDeniedHandler(MessageHandler):
    """A peer answers that we are not in a group our own roster still lists.

    Removal is never announced to the node being removed, so this refusal is
    how it finds out — see THE-REMOVED-MEMBER-IS-THE-ONE-NODE-NOT-TOLD. What it
    is *not* is authority over our roster: a peer cannot delete a group by
    saying no, so nothing is erased here. It stops us asking this peer about
    this group, and it tells the person — `group_access_denied` reaches the UI
    through `services/groups.ts` and `HistorySyncPanel` raises a warning, which
    is the whole of the user-facing half and was missing until Johnny and Ark
    grepped for a listener and found none. Undone the moment that same peer
    syncs a roster we are in again.
    """

    @property
    def command_name(self) -> str:
        return "GROUP_ACCESS_DENIED"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        group_id = payload.get("group_id")
        reason = payload.get("reason", "unspecified")
        self.logger.warning(
            "Access to group %s refused by %s (%s) — our roster still lists it",
            group_id, sender_node_id[:20], reason,
        )
        if not group_id:
            return None

        self.service.note_group_access_denied(sender_node_id, group_id)

        group = self.service.group_manager.get_group(group_id)
        # The creator's "no" marks the group removed here for this session:
        # the send paths refuse (group_access.posting_refusal), history stays.
        if group is not None and group.created_by and group.created_by == sender_node_id:
            self.logger.warning(
                "Group %s marked removed on this node: its creator answered %s; posting is "
                "refused until a roster from the creator lists this node again, history kept",
                group_id, reason,
            )
        await self.service.local_api.broadcast_event("group_access_denied", {
            "group_id": group_id,
            "group_name": getattr(group, "name", None),
            "peer_id": sender_node_id,
            "reason": reason,
        })
        return None
