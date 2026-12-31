"""
Session Manager - Mutual New Session Approval

Manages new session proposals and voting for collaborative conversation resets.
Requires mutual consent before clearing conversation history.
"""

import asyncio
import logging
import uuid
from typing import Dict, List, Optional, Set, Callable, Any
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .conversation_monitor import parse_moment
from .managers.group_manager import _marker_refusal

logger = logging.getLogger(__name__)


@dataclass
class NewSessionProposal:
    """Represents a new session proposal initiated by a peer."""
    proposal_id: str           # UUID
    initiator_node_id: str
    conversation_id: str
    timestamp: str             # ISO 8601
    participants: Set[str]     # All node_ids in conversation
    votes: Dict[str, bool] = field(default_factory=dict)  # node_id → approve(True)/reject(False)
    # The signed payloads behind `votes`, kept so an approved reset can carry
    # its own proof (ADR-038 Q3). Without them the marker would be a claim, and
    # the votes that justify it live in the history the reset destroys.
    signed_votes: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass
class VotingSession:
    """Tracks voting state for a new session proposal."""
    proposal: NewSessionProposal
    is_initiator: bool

    def is_complete(self) -> bool:
        """Check if all participants have voted."""
        return not self.not_answered()

    def not_answered(self) -> List[str]:
        """The participants whose vote is not counted here yet."""
        return sorted(p for p in self.proposal.participants if p not in self.proposal.votes)

    def is_approved(self) -> bool:
        """Every participant has to say yes. One rule, whatever the size.

        Majority was tried and is wrong here for a reason that is not about
        fairness: the reset is undone by whoever did not take part. A member
        outvoted or merely absent keeps its history, and hands it straight back
        at the next sync — so a two-of-three reset is not a reset, it is a pause.
        Unanimity is what makes the outcome stick.

        The price is stated rather than hidden: a member that is gone for good
        makes a reset impossible, and there is no override. That is deliberate
        (Mike, 2026-08-06) — the alternative is a reset that silently comes back.

        Counting over participants also covers a vote ended early, by its author or
        by an older node's timer: silence is not consent.
        """
        participants = self.proposal.participants
        if not participants:
            return False
        return all(self.proposal.votes.get(node_id) is True for node_id in participants)


_FINALIZED_KEPT = 64


def session_start(proposal: NewSessionProposal) -> str:
    """When an approved session began: the moment of its last vote, the same on every node.

    A node that was away counts the votes later, and its own clock then would put into the
    archive, on every member, what they wrote in the new session meanwhile.
    """
    now = datetime.now(timezone.utc)
    moments = [parse_moment(v.get("timestamp")) for v in proposal.signed_votes.values()]
    if len(moments) < len(proposal.participants) or None in moments:
        return now.isoformat()
    return min(now, max(moments)).isoformat()


def clear_for_new_session(service: Any, chat_id: str, started_at: Any) -> bool:
    """Archive and clear the session that ended, by this node's own archive settings.

    True when messages of the new session were already here and stay: a group's node may
    learn of the approval after the others began to write.
    """
    monitor = service._get_or_create_conversation_monitor(chat_id)
    firewall = getattr(service, "firewall", None)
    preserve, max_sessions = firewall.get_history_settings(chat_id) if firewall else (True, 0)
    service._group_agent_context.pop(chat_id, None)
    now = datetime.now(timezone.utc)
    started = min(parse_moment(started_at) or now, now)
    if str(chat_id).startswith("group-"):
        moments = (parse_moment(m.get("timestamp")) for m in monitor.message_history)
        if any(moment and moment >= started for moment in moments):
            monitor.clear_before(started.isoformat(), preserve=preserve, max_sessions=max_sessions)
            return True
        monitor.reset_conversation(preserve=preserve, max_sessions=max_sessions,
                                   boundary=started.isoformat())
    else:
        monitor.reset_conversation(preserve=preserve, max_sessions=max_sessions)
    return False


async def tell_window_of_kept_messages(service: Any, chat_id: str) -> None:
    """The window empties the chat on an approval; this makes it read what stayed."""
    await service.local_api.broadcast_event("group_history_synced", {"group_id": chat_id})


class NewSessionProposalManager:
    """
    Manages new session proposals and voting lifecycle.

    Features:
    - No deadline: a vote ends when every participant answered or its author
      withdraws it (Mike's call, 2027-01-01)
    - Duplicate proposal prevention
    - Automatic initiator vote as "approve"
    """

    def __init__(self, core_service):
        """
        Initialize session proposal manager.

        Args:
            core_service: Reference to CoreService for sending messages and accessing components
        """
        self.core_service = core_service
        self.active_sessions: Dict[str, VotingSession] = {}  # proposal_id → session
        # What this node decided, kept after the session is gone. A peer's
        # NEW_SESSION_RESULT for a proposal we finalized ourselves is a
        # confirmation, not an instruction, and without this record it is
        # indistinguishable from a stranger naming a conversation to erase.
        # It also answers a participant that offers the vote again, not knowing it ended.
        self.finalized_proposals: Dict[str, Dict[str, Any]] = {}
        # (peer, proposal_id) -> the connection the open vote was sent over. The connection
        # and not the peer's id: a node that crashed and dials again never leaves `peers`.
        self._offered: Dict[tuple, Any] = {}
        self.logger = logging.getLogger(__name__)

        # Callbacks for notifications
        self.on_proposal_received: Optional[Callable] = None  # Called when peer proposal arrives
        self.on_result_broadcast: Optional[Callable] = None   # Called to broadcast voting results

    async def propose_new_session(
        self,
        conversation_id: str,
        participants: Set[str]
    ) -> Dict[str, Any]:
        """
        Initiate a new session proposal.

        Args:
            conversation_id: The conversation to reset
            participants: Set of node_ids participating in conversation

        Returns:
            Dict with status and proposal_id

        Raises:
            ValueError: If a proposal is already pending for this conversation
        """
        # Check for existing proposal
        existing = self.get_pending_proposal(conversation_id)
        if existing:
            raise ValueError(
                "A New Session vote is already open in this chat: it ends when everyone "
                "has answered or its author withdraws it"
            )

        # Generate proposal
        proposal_id = str(uuid.uuid4())
        timestamp = datetime.now(timezone.utc).isoformat()

        proposal = NewSessionProposal(
            proposal_id=proposal_id,
            initiator_node_id=self.core_service.p2p_manager.node_id,
            conversation_id=conversation_id,
            timestamp=timestamp,
            participants=participants,
            votes={},
        )

        # Auto-vote approve for initiator — signed like any other, so the
        # evidence a marker carries is complete rather than "everyone but me".
        me = self.core_service.p2p_manager.node_id
        proposal.votes[me] = True
        try:
            from dpc_client_core.signing import sign_vote
            own = {
                "proposal_id": proposal_id,
                "vote": True,
                "voter_node_id": me,
                "conversation_id": conversation_id,
            }
            own.update(sign_vote(
                proposal_id=proposal_id,
                conversation_id=conversation_id,
                voter_node_id=me,
                vote=True,
                timestamp=timestamp,
            ))
            if own.get("signature"):
                proposal.signed_votes[me] = own
        except Exception as e:  # noqa: BLE001 — unsigned is survivable, crashing is not
            self.logger.warning("Could not sign own proposal vote: %s", e)

        # Create voting session
        session = VotingSession(
            proposal=proposal,
            is_initiator=True,
        )

        # Store session
        self.active_sessions[proposal_id] = session

        self.logger.info(
            "Created new session proposal %s for conversation %s with %d participants",
            proposal_id[:8],
            conversation_id[:20],
            len(participants)
        )

        # Broadcast PROPOSE_NEW_SESSION to all participants (except self)
        await self._broadcast_proposal(proposal)

        return {
            "status": "success",
            "proposal_id": proposal_id,
            "message": "New session proposal sent to peers"
        }

    async def record_vote(
        self,
        proposal_id: str,
        voter_node_id: str,
        approve: bool,
        signed_payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Record a vote for a proposal and check if voting is complete.

        Args:
            proposal_id: UUID of the proposal
            voter_node_id: Node ID of the voter
            approve: True for approve, False for reject
            signed_payload: the vote as it arrived, when it carried a signature.
                Kept so an approved reset can prove itself later without the
                history that is about to be cleared.
        """
        session = self.active_sessions.get(proposal_id)
        if not session:
            if proposal_id in self.finalized_proposals:
                self.logger.debug("Vote received for the ended proposal %s", proposal_id[:8])
            else:
                self.logger.warning("Vote received for unknown proposal %s", proposal_id[:8])
            return
        if voter_node_id not in session.proposal.participants:
            self.logger.warning("Vote from %s, no participant of proposal %s: not counted",
                                voter_node_id[:20], proposal_id[:8])
            return

        # Record vote
        session.proposal.votes[voter_node_id] = approve
        if signed_payload and signed_payload.get("signature"):
            session.proposal.signed_votes[voter_node_id] = dict(signed_payload)

        vote_str = "approve" if approve else "reject"
        self.logger.info(
            "Recorded vote from %s: %s (total: %d/%d)",
            voter_node_id[:20],
            vote_str,
            len(session.proposal.votes),
            len(session.proposal.participants)
        )
        # Check if voting complete (all votes received). No await before it: the peer's result
        # follows its vote at once, and applied first it would end the vote with no session marker.
        if session.is_complete():
            self.logger.info("All votes received for proposal %s, finalizing...", proposal_id[:8])
            await self._finalize_proposal(proposal_id)
        else:
            await self.core_service.local_api.broadcast_event("new_session_vote_received", {
                "proposal_id": proposal_id, "voter_node_id": voter_node_id, "vote": approve,
            })

    async def withdraw_proposal(self, proposal_id: str) -> bool:
        """The author ends its vote; nothing is cleared. False when it already ended."""
        session = self.active_sessions.get(proposal_id)
        if session is None or not session.is_initiator:
            return False
        await self._finalize_proposal(proposal_id, withdrawn=True)
        return True

    def local_chat(self, proposal: NewSessionProposal) -> str:
        """The chat of a proposal on this node.

        `conversation_id` is the peer's node_id from the INITIATOR's perspective; the
        approver keeps the same chat under the initiator's node_id. A group id is the
        same on all sides.
        """
        conversation_id = proposal.conversation_id
        if (str(conversation_id).startswith("dpc-node-")
                and proposal.initiator_node_id != self.core_service.p2p_manager.node_id):
            return proposal.initiator_node_id
        return conversation_id

    def open_votes(self, chat_id: str) -> List[Dict[str, Any]]:
        """The New Session votes still open in one chat of this node."""
        return [
            {"proposal": self._proposal_payload(s.proposal), "votes": dict(s.proposal.votes)}
            for s in self.active_sessions.values() if self.local_chat(s.proposal) == chat_id
        ]

    def ui_result(self, proposal: NewSessionProposal, payload: Dict[str, Any]) -> Dict[str, Any]:
        """The result as this node's window needs it: its own chat id, and who said what."""
        return {
            **payload,
            "conversation_id": self.local_chat(proposal),
            "initiator_node_id": proposal.initiator_node_id,
            "participants": sorted(proposal.participants),
            "votes": dict(proposal.votes),
        }

    def close(self, proposal_id: str, result_payload: Dict[str, Any]) -> None:
        """End a vote on this node and remember how it ended: see finalized_proposals."""
        session = self.active_sessions.pop(proposal_id, None)
        if session is None:
            return
        proposal = session.proposal
        self.finalized_proposals[proposal_id] = {
            "conversation_id": proposal.conversation_id,
            "participants": set(proposal.participants),
            "result": result_payload.get("result"),
            "result_payload": dict(result_payload),
            "signed_votes": dict(proposal.signed_votes),
        }
        for stale in list(self.finalized_proposals)[:-_FINALIZED_KEPT]:
            del self.finalized_proposals[stale]
        for pair in [pair for pair in self._offered if pair[1] == proposal_id]:
            del self._offered[pair]
        if result_payload.get("result") == "approved":
            # Another vote on the session that has just ended has nothing left to decide.
            for other_id, other in list(self.active_sessions.items()):
                if self.local_chat(other.proposal) == self.local_chat(proposal):
                    self._close_unanswered(other_id)

    def _close_unanswered(self, proposal_id: str) -> None:
        """End a vote that another proposal made pointless; the window replaces it by itself."""
        proposal = self.active_sessions[proposal_id].proposal
        self.close(proposal_id, {
            "proposal_id": proposal_id,
            "conversation_id": proposal.conversation_id,
            "result": "rejected",
            "clear_history": False,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "vote_tally": {
                "approve": sum(1 for v in proposal.votes.values() if v),
                "reject": sum(1 for v in proposal.votes.values() if not v),
                "total": len(proposal.votes),
            },
        })

    async def _finalize_proposal(self, proposal_id: str, withdrawn: bool = False) -> None:
        """
        Tally votes and broadcast result.

        Args:
            proposal_id: UUID of the proposal to finalize
            withdrawn: the author ended the vote before everyone answered
        """
        session = self.active_sessions.get(proposal_id)
        if not session:
            self.logger.warning("Cannot finalize unknown proposal %s", proposal_id[:8])
            return

        proposal = session.proposal

        # Tally votes
        total_votes = len(proposal.votes)
        approve_votes = sum(1 for v in proposal.votes.values() if v)
        reject_votes = total_votes - approve_votes

        # Determine result
        is_approved = session.is_approved() and not withdrawn
        result = "approved" if is_approved else "rejected"
        started_at = session_start(proposal) if is_approved else None

        self.logger.info(
            "Finalized proposal %s: %s (approve: %d, reject: %d, total: %d)",
            proposal_id[:8],
            "withdrawn by its author" if withdrawn else result,
            approve_votes,
            reject_votes,
            total_votes
        )

        # Prepare result payload
        result_payload = {
            "proposal_id": proposal_id,
            "conversation_id": proposal.conversation_id,
            "result": result,
            "clear_history": is_approved,
            "timestamp": started_at or datetime.now(timezone.utc).isoformat(),
            "vote_tally": {
                "approve": approve_votes,
                "reject": reject_votes,
                "total": total_votes
            },
            # Beside "rejected" and not a result of its own: an older node knows no other.
            **({"withdrawn": True} if withdrawn else {}),
        }

        is_group = not proposal.conversation_id.startswith("dpc-node-")
        local_conversation_id = self.local_chat(proposal)

        # Before the first await: a vote or a result arriving meanwhile finds it ended.
        self.close(proposal_id, result_payload)

        # A reset is a fact about the group, not a message about it (ADR-038
        # Q3). Written by whoever can show the quorum — here, by everyone who
        # reached this point — and idempotent, so the copies agree. A node that
        # rejoins later reads the boundary and clears what predates it instead
        # of handing its old history back and quietly undoing the reset.
        if is_approved and is_group:
            try:
                group_manager = getattr(self.core_service, "group_manager", None)
                if group_manager:
                    group_manager.set_session_marker(
                        local_conversation_id,
                        started_at,
                        evidence={
                            "proposal_id": proposal_id,
                            "conversation_id": proposal.conversation_id,
                            "participants": sorted(proposal.participants),
                            "votes": dict(proposal.signed_votes),
                        },
                    )
            except Exception as e:  # noqa: BLE001 — a missing marker must not block the reset
                self.logger.error("Could not set session marker for %s: %s",
                                  local_conversation_id, e)

        # If approved: clear local history
        kept = False
        if is_approved:
            self.logger.info("Proposal approved, clearing local conversation history for %s", local_conversation_id[:20] if local_conversation_id else "unknown")
            kept = clear_for_new_session(self.core_service, local_conversation_id, started_at)

        # Broadcast result to all participants (use original conversation_id so initiator can look it up)
        if self.on_result_broadcast:
            await self.on_result_broadcast(result_payload, list(proposal.participants))

        # Emit event to UI with the LOCAL conversation_id so frontend clears the right chat
        await self.core_service.local_api.broadcast_event(
            "new_session_result",
            self.ui_result(proposal, result_payload)
        )
        if kept:
            await tell_window_of_kept_messages(self.core_service, local_conversation_id)

        # GROUP-SLEEP-1: auto-trigger sleep for all agents after group New Session.
        # Not on the node that asked for the reset (Mike's call, 2026-09-07): the
        # person who just pressed the button is at the keyboard, and putting their
        # agents to sleep under them is a surprise. Until every participant counted
        # its own votes this branch was unreachable for an initiator, so excluding
        # it restores what a pair used to do rather than inventing a rule.
        if is_approved and is_group and not session.is_initiator:
            group = self.core_service.group_manager.get_group(local_conversation_id)
            if group and group.is_discord_bridge:
                self.logger.info("Skipping sleep for Discord bridge group: %s", local_conversation_id[:20])
            else:
                try:
                    asyncio.create_task(self.core_service.trigger_group_sleep(local_conversation_id))
                    self.logger.info("Auto-triggered group sleep for %s", local_conversation_id[:20])
                except Exception as e:
                    self.logger.error("Failed to trigger group sleep: %s", e)
        elif is_approved and is_group:
            self.logger.info(
                "Skipping group sleep for %s: this node asked for the reset",
                local_conversation_id[:20],
            )

    @staticmethod
    def _proposal_payload(proposal: NewSessionProposal) -> Dict[str, Any]:
        return {
            "proposal_id": proposal.proposal_id,
            "initiator_node_id": proposal.initiator_node_id,
            "conversation_id": proposal.conversation_id,
            "timestamp": proposal.timestamp,
            "participants": sorted(proposal.participants),
        }

    async def offer_open_votes(self, peer_id: str) -> int:
        """Give a participant on a new connection the open votes with every vote held here.

        Votes live in memory and are sent once: a node that restarted has lost both, and
        without a deadline the others would wait for it for good. A node that still holds
        the vote ignores the copy.
        """
        link = self.core_service.p2p_manager.peers.get(peer_id)
        sent = 0
        for proposal_id, session in list(self.active_sessions.items()):
            proposal = session.proposal
            pair = (peer_id, proposal_id)
            if peer_id not in proposal.participants or (
                    pair in self._offered and self._offered[pair] is link):
                continue
            # Before the send: the peer list may change again while it waits.
            self._offered[pair] = link
            try:
                await self.core_service.p2p_manager.send_message_to_peer(peer_id, {
                    "command": "PROPOSE_NEW_SESSION", "payload": self._proposal_payload(proposal),
                })
                await self._send_votes(peer_id, proposal.signed_votes)
            except Exception as e:  # noqa: BLE001 — tried again on the next connection event
                self.logger.debug("Could not offer %s to %s: %s", proposal_id[:8], peer_id[:20], e)
                self._offered.pop(pair, None)
                continue
            sent += 1
            self.logger.info("Offered the open New Session vote %s to %s again",
                             proposal_id[:8], peer_id[:20])
        return sent

    async def _send_votes(self, peer_id: str, signed_votes: Dict[str, Dict[str, Any]]) -> None:
        for payload in list(signed_votes.values()):
            await self.core_service.p2p_manager.send_message_to_peer(
                peer_id, {"command": "VOTE_NEW_SESSION", "payload": payload})

    async def _tell_how_it_ended(self, peer_id: str, proposal_id: str) -> None:
        """A participant still holding a vote this node saw the end of missed a message."""
        ended = self.finalized_proposals[proposal_id]
        if peer_id not in ended["participants"]:
            return
        try:
            # The votes first: a node that counts them itself also writes the session marker.
            await self._send_votes(peer_id, ended["signed_votes"])
            await self.core_service.p2p_manager.send_message_to_peer(
                peer_id, {"command": "NEW_SESSION_RESULT", "payload": ended["result_payload"]})
        except Exception as e:  # noqa: BLE001
            self.logger.warning("Could not tell %s how %s ended: %s", peer_id[:20], proposal_id[:8], e)

    async def _broadcast_proposal(self, proposal: NewSessionProposal) -> None:
        """
        Broadcast PROPOSE_NEW_SESSION to all participants (except initiator).

        Args:
            proposal: The proposal to broadcast
        """
        message = {
            "command": "PROPOSE_NEW_SESSION",
            "payload": self._proposal_payload(proposal),
        }

        # Send to all participants except self
        for node_id in proposal.participants:
            if node_id == self.core_service.p2p_manager.node_id:
                continue

            if node_id in self.core_service.p2p_manager.peers:
                self._offered[node_id, proposal.proposal_id] = self.core_service.p2p_manager.peers[node_id]
                try:
                    await self.core_service.p2p_manager.send_message_to_peer(node_id, message)
                    # The author's own signed yes: with it a member can give the author its
                    # vote back after a restart.
                    await self._send_votes(node_id, proposal.signed_votes)
                    self.logger.debug("Sent PROPOSE_NEW_SESSION to %s", node_id[:20])
                except Exception as e:
                    self.logger.error("Error sending proposal to %s: %s", node_id[:20], e)
                    self._offered.pop((node_id, proposal.proposal_id), None)

    def _why_refused(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[str]:
        """Why a peer's proposal opens no vote here, or None: the rule a knowledge proposal meets.

        It must name a chat this node shares with the sender, with that chat's roster as this
        node knows it, or the vote would wait for an answer that cannot come.
        """
        me = self.core_service.p2p_manager.node_id
        chat, author = str(payload.get("conversation_id") or ""), payload.get("initiator_node_id")
        if chat.startswith("dpc-node-"):
            # The author names a 1:1 chat by the other node.
            shared = (author, chat) in ((sender_node_id, me), (me, sender_node_id))
            roster = {me, sender_node_id} if shared else set()
        else:
            group = self.core_service.group_manager.get_group(chat)
            roster = set(group.members) if group else set()
        if me not in roster or sender_node_id not in roster:
            return "not a chat this node shares with the sender"
        if author not in roster:
            return "its author is not in this chat"
        if set(payload.get("participants") or ()) != roster:
            return "its participants are not this chat's members here"
        bad_time = _marker_refusal(payload.get("timestamp"))
        return f"its time cannot be used: {bad_time}" if bad_time else None

    async def handle_proposal_message(self, sender_node_id: str, payload: Dict[str, Any]) -> bool:
        """
        Handle incoming PROPOSE_NEW_SESSION message from peer.

        Args:
            sender_node_id: Node ID of the sender
            payload: Proposal payload

        Returns:
            False when the proposal was refused, so it is not to be relayed either.
        """
        proposal_id = payload.get("proposal_id")
        conversation_id = payload.get("conversation_id")

        # The same proposal can arrive twice — relayed by two neighbours, or
        # resent — and rebuilding the session would drop every vote recorded so
        # far, including this node's own, silently. The first arrival wins; a
        # later copy is acknowledged and ignored.
        existing = self.active_sessions.get(proposal_id)
        if existing is not None:
            self.logger.debug(
                "Ignoring duplicate proposal %s from %s: %d vote(s) already recorded",
                proposal_id[:8], sender_node_id[:20], len(existing.proposal.votes)
            )
            return True
        if proposal_id in self.finalized_proposals:
            await self._tell_how_it_ended(sender_node_id, proposal_id)
            return True

        refusal = self._why_refused(sender_node_id, payload)
        if refusal:
            self.logger.warning("Refusing PROPOSE_NEW_SESSION from %s for %s: %s",
                                sender_node_id[:20], str(conversation_id)[:20], refusal)
            return False

        self.logger.info(
            "Received new session proposal %s from %s for conversation %s",
            proposal_id[:8],
            sender_node_id[:20],
            conversation_id[:20]
        )

        # An author has one open vote per chat: a later one means a restart lost the earlier,
        # which a participant that was away may still offer. The times are the author's own.
        initiator = payload.get("initiator_node_id")
        for old_id, old in list(self.active_sessions.items()):
            if (old.proposal.conversation_id, old.proposal.initiator_node_id) != (conversation_id, initiator):
                continue
            if parse_moment(old.proposal.timestamp) > parse_moment(payload["timestamp"]):
                self.logger.info("Ignoring proposal %s: %s of the same author is later",
                                 proposal_id[:8], old_id[:8])
                return True
            self.logger.info("Proposal %s replaces %s of the same author", proposal_id[:8], old_id[:8])
            self._close_unanswered(old_id)

        # This node's own vote coming back after its restart: its yes comes signed with the
        # offer, and is not taken from whoever says this node asked.
        is_initiator = initiator == self.core_service.p2p_manager.node_id

        # Create local proposal object
        proposal = NewSessionProposal(
            proposal_id=proposal_id,
            initiator_node_id=initiator,
            conversation_id=conversation_id,
            timestamp=payload.get("timestamp"),
            participants=set(payload.get("participants", [])),
            votes={} if is_initiator else {initiator: True},  # Initiator already voted approve
        )

        self.active_sessions[proposal_id] = VotingSession(proposal=proposal, is_initiator=is_initiator)

        # The handler relays it to the members connected now, so none needs it again. The author
        # does when another node brought it: it may have ended the vote, and this node forgotten.
        links = self.core_service.p2p_manager.peers
        ask_author = initiator in links and initiator != sender_node_id
        for node_id in proposal.participants & set(links):
            if node_id != initiator or not ask_author:
                self._offered[node_id, proposal_id] = links[node_id]

        # Notify UI via callback
        if self.on_proposal_received:
            await self.on_proposal_received(payload)
        if ask_author:
            await self.offer_open_votes(initiator)
        return True

    async def handle_vote_message(
        self,
        sender_node_id: str,
        payload: Dict[str, Any],
        voter_node_id: Optional[str] = None,
    ) -> None:
        """
        Handle incoming VOTE_NEW_SESSION message from peer.

        Args:
            sender_node_id: the peer that handed us the message — the transport
                hop, which in a star is usually not the voter
            payload: Vote payload
            voter_node_id: who actually cast it, as established by the handler's
                signature check. Falls back to the transport peer only when the
                caller could not establish it, which is the old behaviour and
                the reason a relayed reject was once recorded as the relayer's.
        """
        proposal_id = payload.get("proposal_id")
        vote = payload.get("vote")  # True = approve, False = reject
        voter = voter_node_id or sender_node_id

        self.logger.info(
            "Received vote from %s: %s%s",
            voter[:20],
            "approve" if vote else "reject",
            f" (relayed by {sender_node_id[:20]})" if voter != sender_node_id else "",
        )

        # Record vote
        await self.record_vote(proposal_id, voter, vote, signed_payload=payload)

    def get_pending_proposal(self, conversation_id: str) -> Optional[NewSessionProposal]:
        """
        Get pending proposal for a conversation (for UI button disabling).

        Args:
            conversation_id: The conversation ID to check

        Returns:
            NewSessionProposal if one exists, None otherwise
        """
        for session in self.active_sessions.values():
            if self.local_chat(session.proposal) == conversation_id:
                return session.proposal
        return None

    def confirms_our_own_decision(
        self, proposal_id: str, conversation_id: str, sender_node_id: str
    ) -> bool:
        """Is this result about a proposal this node already decided itself?

        The same three questions the live gate asks — we know the proposal, it
        names the conversation we decided, and the sender took part — answered
        from the record left behind rather than the session that is gone. A
        result that passes has nothing left to do: the history is already
        cleared and the boundary already written.
        """
        decided = self.finalized_proposals.get(proposal_id)
        if decided is None:
            return False
        if conversation_id != decided["conversation_id"]:
            return False
        return sender_node_id in decided["participants"]

    def get_session(self, proposal_id: str) -> Optional[VotingSession]:
        """
        Get voting session by proposal ID.

        Args:
            proposal_id: UUID of the proposal

        Returns:
            VotingSession if found, None otherwise
        """
        return self.active_sessions.get(proposal_id)
