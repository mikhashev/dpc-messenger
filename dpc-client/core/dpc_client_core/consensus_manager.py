"""
Consensus Manager - Phase 4.3

Manages knowledge commit voting with required dissent to prevent groupthink.
Coordinates multi-party approval with devil's advocate mechanism.
"""

import asyncio
import json
import logging
import random
from pathlib import Path
from typing import List, Dict, Optional, Callable, Any
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta

from dpc_protocol.knowledge_commit import (
    KnowledgeCommitProposal,
    CommitVote,
    KnowledgeCommit
)
from dpc_protocol.pcm_core import PCMCore, PersonalContext

from .action_ledger import record_and_log

logger = logging.getLogger(__name__)


@dataclass
class VotingSession:
    """Active voting session for a commit proposal"""
    proposal: KnowledgeCommitProposal
    votes: Dict[str, CommitVote] = None  # node_id -> vote
    required_dissenter: Optional[str] = None
    deadline: Optional[datetime] = None
    status: str = "voting"  # voting, approved, rejected, timeout
    # The peer that handed us this proposal; None when this node proposed it.
    # Decides whose commit an approval makes (_finalize_vote) and whether this
    # node may revise it (KnowledgeService._agent_auto_revise_proposal).
    received_from: Optional[str] = None
    # Set by withdraw_proposal: the author ended the vote before everyone answered.
    withdrawn: bool = False
    # The signed VOTE_KNOWLEDGE_COMMIT this node cast here, kept to send it once more to an
    # author that lost it with the link.
    own_vote_message: Optional[Dict[str, Any]] = None

    def __post_init__(self):
        if self.votes is None:
            self.votes = {}


VOTE_VALUES = ("approve", "reject", "request_changes", "abstain")
# These answers mean nothing to the others without a word of explanation.
VOTES_THAT_NEED_A_COMMENT = ("abstain", "request_changes")

# The `origin` of a commit this node minted from a proposal a peer made: the
# hash is computed here (every participant computes the same one), but the
# author is the proposer, not this node, and the record says so.
PEER_PROPOSAL_ORIGIN = "peer_proposal"

# What a finalize ends in (_build_result_payload), and so all a peer's result may say.
RESULT_OUTCOMES = ("approved", "rejected", "revision_needed", "timeout")


def _same_text(held: KnowledgeCommitProposal, offered: KnowledgeCommitProposal) -> bool:
    """Whether a proposal offered again says what the one held here says: a revision keeps
    the proposal id and changes the summary or the entries."""
    return held.summary == offered.summary and (
        [asdict(e) for e in held.entries] == [asdict(e) for e in offered.entries])


# --- group knowledge (ADR-056) ---------------------------------------------

def is_group_commit(conversation_id: Any) -> bool:
    """A commit approved in a group chat: written beside the group's history."""
    return isinstance(conversation_id, str) and conversation_id.startswith("group-")


def _dpc_home() -> Path:
    """The home `~/.dpc/knowledge` is resolved against, so the owner's folder and a
    group's folder never sit under two different homes (tests patch this one)."""
    from dpc_protocol import markdown_manager as _mm
    from dpc_protocol.paths import resolve_module_home
    return resolve_module_home(_mm.DPC_HOME_DIR, _mm._INITIAL_DPC_HOME)


def group_knowledge_dir(group_id: str) -> Path:
    """`<conversations>/<store dir>/knowledge`; ValueError for an unsafe id."""
    from . import conversation_paths
    return conversation_paths.group_knowledge_dir(_dpc_home() / "conversations", group_id)


def find_commit_file(folder: Path, commit_id: str) -> Optional[Path]:
    """The `<topic>_<commit_id>.md` in `folder`, matched by name rather than by a
    glob, so a commit id carrying glob characters cannot match another file."""
    if not commit_id or not folder.is_dir():
        return None
    suffix = f"_{commit_id}.md"
    for path in sorted(folder.iterdir()):
        if path.name.endswith(suffix) and path.is_file():
            return path
    return None


def _instant(value: Any) -> datetime:
    """A frontmatter timestamp as an aware datetime; a re-rendered file holds
    `2026-12-08 10:00:00+00:00`, a fresh one `2026-12-08T10:00:00+00:00`."""
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def folder_commits(folder: Path) -> List[Dict[str, Any]]:
    """`{commit_id, topic, timestamp}` of every commit file in `folder`.

    Read with the line parser of `commit_integrity`, which survives a topic
    holding `: ` that a YAML parser refuses."""
    from dpc_protocol.commit_integrity import parse_markdown_with_frontmatter
    found: List[Dict[str, Any]] = []
    if not folder.is_dir():
        return found
    for path in sorted(folder.glob("*_commit-*.md")):
        try:
            frontmatter, _ = parse_markdown_with_frontmatter(path)
        except Exception as e:
            logger.warning("Group knowledge file %s could not be read: %s", path.name, e)
            continue
        commit_id = frontmatter.get("commit_id")
        if not commit_id:
            continue
        found.append({
            "commit_id": str(commit_id),
            "topic": str(frontmatter.get("topic", "")),
            "timestamp": _instant(frontmatter.get("timestamp", "")),
        })
    return found


def newest_commit_id(folder: Path) -> Optional[str]:
    """The parent of the next commit in `folder`: ordered by (timestamp, commit_id),
    so a tie on the timestamp is decided the same way on every node."""
    commits = folder_commits(folder)
    if not commits:
        return None
    return max(commits, key=lambda c: (c["timestamp"], c["commit_id"]))["commit_id"]


def group_block(store_dir: Path, group_id: str) -> Optional[Dict[str, Any]]:
    """`{group_id, members, version}` from this node's `metadata.json` of the group,
    or None when it holds none."""
    try:
        data = json.loads((store_dir / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning("Group %s: no readable metadata.json for the commit's group block (%s)",
                       group_id, e)
        return None
    if not isinstance(data, dict):
        logger.warning("Group %s: metadata.json is not an object; no group block", group_id)
        return None
    members = data.get("members")
    if not isinstance(members, list):
        members = []
    try:
        version = int(data.get("version", 1))
    except (TypeError, ValueError):
        version = 1
    return {
        "group_id": str(data.get("group_id") or group_id),
        "members": [str(m) for m in members],
        "version": version,
    }


def _everyone_answered(session) -> bool:
    """Has every participant of this proposal cast a vote?"""
    roster = set(session.proposal.participants or ())
    if not roster:
        return False
    return roster.issubset(set(session.votes or {}))


class ConsensusManager:
    """Manages consensus voting for knowledge commits

    Features:
    - Multi-party voting with configurable thresholds
    - Required dissent mechanism (anti-groupthink)
    - Devil's advocate assignment
    - A vote that stays open until every participant answers or its author withdraws it
    - Automatic commit application on approval
    """

    def __init__(
        self,
        node_id: str,
        pcm_core: PCMCore,
        vote_timeout_minutes: Optional[int] = None,
        consensus_threshold: float = 0.75  # 75% approval required
    ):
        """Initialize consensus manager

        Args:
            node_id: This node's identifier
            pcm_core: PCMCore instance for applying commits
            vote_timeout_minutes: Minutes until vote deadline; None, what the service
                uses, sets no deadline (Mike's call, 2026-12-31: ten minutes ended votes
                while a participant was still reading)
            consensus_threshold: Fraction of votes needed to approve (0.0-1.0)
        """
        self.node_id = node_id
        self.pcm_core = pcm_core
        self.vote_timeout_minutes = vote_timeout_minutes
        self.consensus_threshold = consensus_threshold

        # Active sessions
        self.sessions: Dict[str, VotingSession] = {}  # proposal_id -> session

        # Callbacks for notifications
        self.on_proposal_received: Optional[Callable] = None
        self.on_vote_received: Optional[Callable] = None
        # Called when a node offers a proposal this node has answered already, so that node
        # lacks the vote; args: (the offering node's id, the signed vote message)
        self.on_vote_missing: Optional[Callable] = None
        self.on_commit_approved: Optional[Callable] = None
        self.on_commit_rejected: Optional[Callable] = None
        self.on_commit_revision_needed: Optional[Callable] = None  # Called when revision requested; arg: (proposal, votes)
        self.on_commit_applied: Optional[Callable] = None  # Called after commit is applied to personal.json
        self.on_result_broadcast: Optional[Callable] = None  # Broadcast voting results to participants
        self.on_commit_signed: Optional[Callable] = None    # Called after apply so service can sign+broadcast COMMIT_SIGNED
        self.on_commit_ack: Optional[Callable] = None       # Called after apply so service can broadcast COMMIT_ACK
        self.on_commit_apply_failed: Optional[Callable] = None  # Called when _apply_commit fails (disk error etc); arg: (commit, error_msg)
        self.on_apply_retransmit: Optional[Callable] = None  # Called when the ACK window closes on a silent participant; args: (commit, node_ids)

        # (conversation_id, sender_node_id) -> the voters of that chat as this
        # node knows them, or None when this node and the sender do not share
        # it. Not set means no peer proposal is accepted (fail closed): the
        # roster a proposal carries is written by its sender, and trusting it
        # let one peer be the whole electorate on this node.
        self.peer_proposal_roster: Optional[Callable[[str, str], Optional[List[str]]]] = None

        # Tracks which nodes confirmed successful apply per commit_id (Gap 3 observability)
        self.commit_acks: Dict[str, set] = {}  # commit_id -> set of node_ids that sent COMMIT_ACK

        # How long a participant may stay silent before it is sent the commit itself.
        # A COMMIT_ACK says "I applied it"; silence says nothing about why, and the node
        # that failed its apply is exactly the one that cannot ask. Long enough that an
        # ordinary apply and its ACK have both had time to travel.
        self.ack_retransmit_seconds: float = 60.0
        # Held so the retransmit is not collected mid-sleep: a task nobody references is
        # this board's most frequent defect shape wearing an asyncio hat.
        self._retransmit_tasks: set = set()

    async def propose_commit(
        self,
        proposal: KnowledgeCommitProposal,
        broadcast_func: Callable
    ) -> VotingSession:
        """Start voting on a new commit proposal

        Args:
            proposal: KnowledgeCommitProposal to vote on
            broadcast_func: Async function to broadcast proposal to peers

        Returns:
            VotingSession object
        """
        # Assign required dissenter if 3+ participants (anti-groupthink)
        if len(proposal.participants) >= 3:
            # Randomly assign one person as devil's advocate
            proposal.required_dissenter = random.choice(proposal.participants)

        # Anchor parent commit to proposer's current HEAD so all nodes hash identically.
        # Without this, each node sets parent_commit_id from its own local state at apply
        # time, causing divergent commit_id values for the same logical commit.
        if proposal.parent_commit_id is None and is_group_commit(proposal.conversation_id):
            # ADR-056: a group chains in its own folder, never through personal.json,
            # so one group's commit is never another group's parent.
            try:
                proposal.parent_commit_id = newest_commit_id(
                    group_knowledge_dir(proposal.conversation_id))
            except ValueError as e:
                logger.warning("Proposal %s: no parent read for group %r: %s",
                               proposal.proposal_id, proposal.conversation_id, e)
        elif proposal.parent_commit_id is None:
            try:
                context = self.pcm_core.load_context()
                proposal.parent_commit_id = context.last_commit_id
            except Exception:
                pass  # Leave as None for the first-ever commit

        deadline = self._next_deadline()
        proposal.vote_deadline = deadline.isoformat() if deadline else None
        proposal.status = 'voting'

        # Create session
        session = VotingSession(
            proposal=proposal,
            required_dissenter=proposal.required_dissenter,
            deadline=deadline
        )

        self.sessions[proposal.proposal_id] = session

        # Broadcast to participants
        await broadcast_func({
            'command': 'PROPOSE_KNOWLEDGE_COMMIT',
            'payload': proposal.to_dict()
        })

        record_and_log(
            logger,
            who=self.node_id or "local",
            surface="p2p",
            action="propose_commit",
            target=proposal.proposal_id,
            correlation_id=proposal.proposal_id,
            outcome="ok",
            meta={
                "participants_count": len(proposal.participants),
                "required_dissenter": proposal.required_dissenter,
            },
        )

        if deadline:
            asyncio.create_task(self._handle_vote_deadline(proposal.proposal_id))

        return session

    def _next_deadline(self) -> Optional[datetime]:
        """When a vote opened now ends by itself, or None: it does not."""
        if self.vote_timeout_minutes is None:
            return None
        return datetime.now(timezone.utc) + timedelta(minutes=self.vote_timeout_minutes)

    async def withdraw_proposal(self, proposal_id: str) -> bool:
        """End the vote on a proposal this node made, before everyone has answered.

        It ends as "timeout" with `withdrawn` beside it in the result: a node that does not
        know the field still closes its vote, where a new status would be ignored and leave
        it open. False when there is no such vote here to end.
        """
        session = self.sessions.get(proposal_id)
        if session is None or session.received_from is not None or session.status != "voting":
            return False
        session.withdrawn = True
        session.status = "timeout"
        await self._finalize_vote(session)
        return True

    async def cast_vote(
        self,
        proposal_id: str,
        vote: str,  # one of VOTE_VALUES
        comment: Optional[str] = None,
        broadcast_func: Optional[Callable] = None
    ) -> bool:
        """Cast a vote on a proposal

        Args:
            proposal_id: ID of proposal to vote on
            vote: Vote choice
            comment: Optional comment
            broadcast_func: Optional function to broadcast vote to peers

        Returns:
            True if vote was cast, False if session not found
        """
        if proposal_id not in self.sessions:
            return False

        if vote not in VOTE_VALUES:
            logger.warning("cast_vote: refusing unknown vote value %r", vote)
            return False
        # An abstention counts in the denominator and therefore blocks, so it
        # has to say why; a change request has to say what to change.
        if vote in VOTES_THAT_NEED_A_COMMENT and not (comment or "").strip():
            logger.warning("cast_vote: refusing %s with no comment", vote)
            return False

        session = self.sessions[proposal_id]

        if session.status not in ("voting",):
            logger.debug("cast_vote: session %s is in status '%s', ignoring late vote",
                         proposal_id, session.status)
            return False

        # Check if this voter is required dissenter
        is_required_dissent = (self.node_id == session.required_dissenter)

        # Create vote object
        vote_obj = CommitVote(
            proposal_id=proposal_id,
            voter_node_id=self.node_id,
            vote=vote,
            comment=comment,
            is_required_dissent=is_required_dissent
        )

        # Record vote
        session.votes[self.node_id] = vote_obj
        record_and_log(
            logger,
            who=self.node_id or "local",
            surface="p2p",
            action="cast_vote",
            target=proposal_id,
            correlation_id=proposal_id,
            outcome="ok",
            meta={"vote": vote, "is_required_dissent": is_required_dissent},
        )

        # Broadcast vote if function provided. Signed and carrying its own
        # conversation, for the reasons VOTE_NEW_SESSION is: the vote is relayed
        # through whoever is connected, and a receiver reading identity off the
        # socket credits the carrier. Here that would also put the wrong node
        # inside the commit, because a vote on a commit becomes a signature on it.
        from dpc_client_core.signing import sign_vote

        vote_payload = asdict(vote_obj)
        conversation_id = getattr(session.proposal, "conversation_id", None)
        vote_payload["conversation_id"] = conversation_id
        vote_payload.update(
            sign_vote(
                proposal_id=proposal_id,
                conversation_id=conversation_id,
                voter_node_id=self.node_id,
                vote=vote,
                timestamp=vote_obj.timestamp,
            )
        )
        session.own_vote_message = {'command': 'VOTE_KNOWLEDGE_COMMIT', 'payload': vote_payload}
        if broadcast_func:
            await broadcast_func(session.own_vote_message)

        # Every participant has answered — the deadline has nothing left
        # to add. Votes from outside the roster do not fill a seat.
        if _everyone_answered(session):
            await self._finalize_vote(session)

        # Trigger callback
        if self.on_vote_received:
            await self.on_vote_received(vote_obj)

        return True

    async def revise_proposal(
        self,
        proposal_id: str,
        updated_summary: Optional[str],
        updated_entries: Optional[List],
        broadcast_func: Callable
    ) -> bool:
        """Restart voting on a revised proposal after a revision_needed outcome.

        Clears all previous votes, resets the deadline if there is one, applies content updates,
        and re-broadcasts PROPOSE_KNOWLEDGE_COMMIT to all participants so they
        can vote on the revised version.

        On the receiver side, handle_proposal_message already overwrites the
        existing session when the same proposal_id is received, so no receiver-side
        changes are required.

        Args:
            proposal_id: ID of the proposal to revise (must be in revision_needed state)
            updated_summary: New summary text, or None to keep existing
            updated_entries: New entries list, or None to keep existing
            broadcast_func: Async function to broadcast revised proposal to peers

        Returns:
            True if revision round started, False if session not found or wrong state
        """
        if proposal_id not in self.sessions:
            logger.warning("revise_proposal: unknown proposal %s", proposal_id)
            return False

        session = self.sessions[proposal_id]

        if session.status != "revision_needed":
            logger.warning(
                "revise_proposal: session %s is in status '%s', expected 'revision_needed'",
                proposal_id, session.status
            )
            return False

        # Apply content updates to the proposal
        if updated_summary is not None:
            session.proposal.summary = updated_summary
        if updated_entries is not None:
            session.proposal.entries = updated_entries

        # Clear all votes for a fresh round
        session.votes = {}

        session.own_vote_message = None

        deadline = self._next_deadline()
        session.deadline = deadline
        session.proposal.vote_deadline = deadline.isoformat() if deadline else None

        # Restore voting state
        session.status = "voting"
        session.proposal.status = "voting"

        # Re-broadcast the revised proposal (receivers overwrite their existing session)
        await broadcast_func({
            'command': 'PROPOSE_KNOWLEDGE_COMMIT',
            'payload': session.proposal.to_dict()
        })

        if deadline:
            asyncio.create_task(self._handle_vote_deadline(proposal_id))

        logger.info("Restarted voting on revised proposal %s", proposal_id)
        return True

    async def receive_vote(
        self,
        vote: CommitVote
    ) -> bool:
        """Receive vote from peer

        Args:
            vote: CommitVote object from peer

        Returns:
            True when the vote entered the tally and changed it; False when it
            was dropped (unknown proposal, session not voting, voter outside
            the roster) or repeated an identical verdict already held.
        """
        proposal_id = vote.proposal_id

        if proposal_id not in self.sessions:
            logger.warning("Received vote for unknown proposal %s", proposal_id)
            return False

        session = self.sessions[proposal_id]

        if session.status not in ("voting",):
            logger.debug("receive_vote: session %s is in status '%s', ignoring late vote from %s",
                         proposal_id, session.status, vote.voter_node_id)
            return False

        roster = set(session.proposal.participants or ())
        previous = session.votes.get(vote.voter_node_id)
        counted = True
        if roster and vote.voter_node_id not in roster:
            counted = False
            logger.info("Not counting vote by %s on %s: not a participant",
                        str(vote.voter_node_id)[:20], str(proposal_id)[:8])
        elif previous is not None and previous.vote == vote.vote:
            counted = False
            logger.debug("Not counting vote by %s on %s: duplicate %s",
                         str(vote.voter_node_id)[:20], str(proposal_id)[:8], vote.vote)

        # Record vote
        session.votes[vote.voter_node_id] = vote

        # Every participant has answered — the deadline has nothing left
        # to add. Votes from outside the roster do not fill a seat.
        if _everyone_answered(session):
            await self._finalize_vote(session)

        # Trigger callback
        if self.on_vote_received:
            await self.on_vote_received(vote)

        return counted

    def vote_tally(self, proposal_id: str) -> tuple:
        """(votes from participants, participants) for a session, for log lines.

        A proposal that named nobody has no roster: the pair is (votes, 0), and a
        caller says "no roster" rather than a fraction of nothing."""
        session = self.sessions.get(proposal_id)
        if session is None:
            return (0, 0)
        roster = set(session.proposal.participants or ())
        if not roster:
            return (len(session.votes), 0)
        return (sum(1 for n in session.votes if n in roster), len(roster))

    async def _finalize_vote(self, session: VotingSession) -> None:
        """Finalize voting and determine outcome

        Args:
            session: VotingSession to finalize
        """
        # Guard: prevent double-finalize if called concurrently.
        # Two valid entry states:
        #   "voting"  — vote count reached (cast_vote / receive_vote path)
        #   "timeout" — deadline fired (_handle_vote_deadline sets this before calling us)
        # Any other status means we're already finalizing or done — skip.
        if session.status not in ("voting", "timeout"):
            logger.debug("_finalize_vote called but session %s already in status '%s' — skipping",
                         session.proposal.proposal_id, session.status)
            return
        deadline_fired = session.status == "timeout"
        withdrawn = getattr(session, "withdrawn", False)
        # Mark as finalizing immediately (before any awaits) to block re-entry from the
        # other path. No await between this line and the check above — asyncio guarantees
        # no task switch between consecutive synchronous statements.
        session.status = "finalizing"

        proposal = session.proposal
        # Only the participants decide. A vote relayed by a node the proposal
        # does not name was counted before, on both sides of the fraction.
        roster = set(proposal.participants or ())
        votes = {
            nid: v for nid, v in session.votes.items() if nid in roster
        } if roster else session.votes
        if len(votes) != len(session.votes):
            logger.warning(
                "Proposal %s: %d vote(s) from nodes that are not participants were not counted",
                proposal.proposal_id, len(session.votes) - len(votes),
            )

        # Count votes
        approve_count = sum(1 for v in votes.values() if v.vote == "approve")
        reject_count = sum(1 for v in votes.values() if v.vote == "reject")
        change_count = sum(1 for v in votes.values() if v.vote == "request_changes")
        abstain_count = sum(1 for v in votes.values() if v.vote == "abstain")

        total_votes = len(votes)
        # Participants, not votes cast: otherwise the group shrinks to whoever
        # answered and one voice becomes unanimity.
        participant_count = len(proposal.participants)
        approval_rate = approve_count / participant_count if participant_count else 0

        # No votes cast (timeout with no user action) — expire, don't treat as request_changes
        if total_votes == 0:
            session.status = "timeout"
            proposal.status = "timeout"
            logger.info("Proposal %s %s with no votes cast", proposal.proposal_id,
                        "was withdrawn by its author" if withdrawn else "expired")
            if self.on_commit_rejected:
                await self.on_commit_rejected(proposal, votes)

            # Same helper the main path uses below, so this payload cannot drift
            # from the fields spec §3.7 requires (timestamp, vote_tally.abstain,
            # vote_tally.participants) the way it did before.
            result_payload = self._build_result_payload(
                proposal, "timeout", votes,
                approve_count=0, reject_count=0, change_count=0, abstain_count=0,
                total_votes=0, participant_count=participant_count, approval_rate=0,
                withdrawn=withdrawn,
            )
            if self.on_result_broadcast:
                await self.on_result_broadcast(result_payload, proposal.participants)
            return

        # A deadline can no longer approve: otherwise the rule above is
        # bypassed by waiting.
        if deadline_fired:
            session.status = "timeout"
            proposal.status = "timeout"
            if withdrawn:
                logger.info(
                    "Proposal %s was withdrawn by its author with %d of %d participants answered",
                    proposal.proposal_id, total_votes, participant_count,
                )
            elif participant_count:
                logger.info(
                    "Proposal %s reached its deadline with %d of %d participants answered — "
                    "not approved", proposal.proposal_id, total_votes, participant_count,
                )
            else:
                logger.info(
                    "Proposal %s reached its deadline with %d vote(s), no roster — "
                    "not approved", proposal.proposal_id, total_votes,
                )
            if self.on_commit_rejected:
                await self.on_commit_rejected(proposal, votes)
        elif approval_rate >= self.consensus_threshold:
            # Approved!
            session.status = "approved"
            proposal.status = "approved"

            # A proposal that names nobody (reachable only at a threshold of 0)
            # has no "of N" and nobody to be unanimous among. "majority" because
            # KnowledgeCommit.consensus_type declares only unanimous / majority /
            # disputed; the description is what says there was no roster.
            if participant_count:
                description = f"Approved by {approve_count}/{participant_count} participants"
                consensus_type = "unanimous" if approve_count == participant_count else "majority"
            else:
                description = f"Approved by {approve_count} votes, no roster"
                consensus_type = "majority"

            # Create finalized commit
            commit = KnowledgeCommit(
                summary=proposal.summary,
                description=description,
                topic=proposal.topic,
                entries=proposal.entries,
                conversation_id=proposal.conversation_id,
                participants=proposal.participants,
                consensus_type=consensus_type,
                approved_by=[nid for nid, v in votes.items() if v.vote == "approve"],
                rejected_by=[nid for nid, v in votes.items() if v.vote == "reject"],
                vote_comments={nid: v.comment for nid, v in votes.items() if v.comment},
                proposed_by=proposal.proposed_by,
                initiated_by=proposal.initiated_by,
                cultural_perspectives_considered=proposal.cultural_perspectives,
                confidence_score=proposal.avg_confidence,
                sources_cited=[],  # Could extract from entries
                dissenting_opinion=proposal.devil_advocate,
                extraction_model=proposal.extraction_model,  # Track which model extracted this knowledge
                extraction_host=proposal.extraction_host,  # Track which compute host was used
                # Use the proposer's HEAD anchored in the proposal so all nodes compute
                # the same commit_hash (parent_commit_id is part of the hash input).
                parent_commit_id=proposal.parent_commit_id,
                proposal_id=proposal.proposal_id,
                # The same rule, and the field it was not applied to. `timestamp`
                # is in the hash input too, and its default is this node's clock —
                # so two nodes counting one vote a microsecond apart minted two
                # commit ids for it, and neither could hold the other's signature.
                # The proposal is what every participant already shares.
                timestamp=proposal.timestamp,
            )

            # Apply commit to local context; only fire success callbacks if write succeeded.
            # A peer's proposal is the peer's commit: this node computes the
            # same hash but neither authored it nor, unless it voted, judged it.
            received_from = getattr(session, "received_from", None)
            if received_from is None:
                apply_ok = await self._apply_commit(commit)
            else:
                own_vote = votes.get(self.node_id)
                apply_ok = await self._apply_commit(
                    commit,
                    origin=PEER_PROPOSAL_ORIGIN,
                    judged_here=own_vote is not None and own_vote.vote != "abstain",
                )

            if not apply_ok:
                # Disk write failed — mark session as failed so peers can detect missing ACK,
                # but do NOT broadcast success. on_commit_apply_failed already fired inside
                # _apply_commit to surface the error to the UI.
                session.status = "apply_failed"
                return

            # Trigger callback
            if self.on_commit_approved:
                await self.on_commit_approved(commit)

        elif reject_count > change_count:
            # Rejected
            session.status = "rejected"
            proposal.status = "rejected"

            if self.on_commit_rejected:
                await self.on_commit_rejected(proposal, votes)

        else:
            # Changes requested — fire callback so proposer can revise and call revise_proposal()
            session.status = "revision_needed"
            proposal.status = "revised"

            if self.on_commit_revision_needed:
                await self.on_commit_revision_needed(proposal, votes)

        # Prepare result notification payload
        result_payload = self._build_result_payload(
            proposal, session.status, votes,  # "approved", "rejected", "revision_needed", "timeout"
            approve_count=approve_count, reject_count=reject_count, change_count=change_count,
            abstain_count=abstain_count, total_votes=total_votes,
            participant_count=participant_count, approval_rate=approval_rate,
            commit_id=commit.commit_id if session.status == "approved" else None,
            withdrawn=withdrawn,
        )

        # Fire result_broadcast callback — recipient filtering (self vs remote)
        # happens inside the callback. Log reflects callback invocation, not
        # delivery: callback may emit zero P2P sends for solo-vote conversations.
        if self.on_result_broadcast:
            await self.on_result_broadcast(result_payload, proposal.participants)
            logger.debug(
                "result_broadcast callback fired for proposal %s (participants=%d)",
                proposal.proposal_id, len(proposal.participants),
            )

    def _build_result_payload(
        self,
        proposal: KnowledgeCommitProposal,
        status: str,
        votes: Dict[str, CommitVote],
        *,
        approve_count: int,
        reject_count: int,
        change_count: int,
        abstain_count: int,
        total_votes: int,
        participant_count: int,
        approval_rate: float,
        commit_id: Optional[str] = None,
        withdrawn: bool = False,
    ) -> Dict[str, Any]:
        """Build the KNOWLEDGE_COMMIT_RESULT payload (spec §3.7).

        The no-vote timeout path and the normal finalize path both call this,
        so the timeout payload cannot drift from the fields the main path
        carries — `timestamp`, `vote_tally.abstain`, `vote_tally.participants` —
        the way it used to (THE-SPEC-REQUIRES-A-TIMESTAMP-NOBODY-SENDS...).
        """
        return {
            "proposal_id": proposal.proposal_id,
            "topic": proposal.topic,
            "summary": proposal.summary,
            "status": status,  # "approved", "rejected", "revision_needed", "timeout"
            "vote_tally": {
                "approve": approve_count,
                "reject": reject_count,
                "request_changes": change_count,
                "abstain": abstain_count,
                "total": total_votes,
                "participants": participant_count,
                "threshold": self.consensus_threshold,
                "approval_rate": approval_rate
            },
            "votes": [
                {
                    "node_id": v.voter_node_id,
                    "vote": v.vote,
                    "comment": v.comment,
                    "is_required_dissent": v.is_required_dissent,
                    "timestamp": v.timestamp
                } for v in votes.values()
            ],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **({"commit_id": commit_id} if commit_id is not None else {}),
            **({"withdrawn": True} if withdrawn else {}),
        }

    async def _apply_commit(
        self,
        commit: KnowledgeCommit,
        origin: str = "local",
        judged_here: bool = True,
    ) -> bool:
        """Apply approved commit to local PCM; False on any error.

        `origin` is "local" (a proposal this node made), PEER_PROPOSAL_ORIGIN (a
        peer's proposal this node counted to approval itself), or the verdict
        `verify_provenance()` gave a received commit: one from elsewhere keeps
        the hash it arrived with, and only a hash we could check is signed with
        our key (ADR-036 §4). A commit minted here from a peer's proposal hashes
        itself like a local one but is recorded as the proposer's.
        """
        minted_here = origin in ("local", PEER_PROPOSAL_ORIGIN)
        # A signature is a judgement, not a delivery receipt: a node that could
        # not read the text the knowledge came from applies it and says so,
        # rather than vouching for it.
        attested = (minted_here or origin == "verified") and judged_here
        if not judged_here:
            logger.info(
                "Applying commit %s without signing it: this node did not judge the proposal",
                commit.commit_id[:12],
            )
        try:
            import hashlib
            from dpc_protocol.crypto import load_identity
            from cryptography.hazmat.primitives import serialization

            # ADR-056: a group commit lives in the group's folder and leaves
            # personal.json alone; resolved first, so an unsafe id writes nothing.
            group_dir = None
            if is_group_commit(commit.conversation_id):
                try:
                    group_dir = group_knowledge_dir(commit.conversation_id)
                except ValueError as e:
                    logger.warning(
                        "Group commit %s (proposal %s, topic %r) not written: %s",
                        commit.commit_id, commit.proposal_id, commit.topic, e,
                    )
                    if self.on_commit_apply_failed:
                        await self.on_commit_apply_failed(commit, str(e))
                    return False

            # personal.json is read for a 1:1, agent, local_ai or Telegram commit only.
            context = None if group_dir is not None else self.pcm_core.load_context()

            # 1. parent_commit_id is already set from the proposal (anchored by the proposer
            # at propose time so all nodes compute the same commit_hash). Only fall back to
            # local context.last_commit_id if the proposal pre-dates this fix. A group commit
            # has no fallback: None there is the proposer's "first in this group", and a
            # parent filled in here would mint a commit id nobody else holds.
            if commit.parent_commit_id is None and minted_here and context is not None:
                commit.parent_commit_id = context.last_commit_id

            # 2. Compute hash-based commit ID
            if minted_here:
                commit.compute_hash()  # Sets commit_hash and commit_id
                logger.info("Created commit %s (hash: %s...)", commit.commit_id, commit.commit_hash[:16])
            else:
                logger.info(
                    "Applying %s commit %s (hash: %s...) as received",
                    origin, commit.commit_id, (commit.commit_hash or "")[:16],
                )

            # A commit is written once. The same proposal counted again (a
            # replayed proposal, a session revived after it closed) mints the
            # same id, and applying it twice would duplicate the topic's entries.
            if group_dir is not None:
                already = find_commit_file(group_dir, commit.commit_id) is not None
            else:
                already = any(e.get('commit_id') == commit.commit_id
                              for e in (context.commit_history or []))
            if already:
                logger.warning(
                    "Commit %s is already applied here — not applying it again",
                    commit.commit_id,
                )
                return True

            # 3. Sign commit with our private key
            node_id, key_path, cert_path = load_identity()

            if attested:
                with open(key_path, 'rb') as f:
                    private_key = serialization.load_pem_private_key(
                        f.read(),
                        password=None
                    )

                commit.sign(node_id, private_key)

                logger.info("Signed commit with %s", node_id)

            # 4. Add or update topic
            topic_name = commit.topic
            from dpc_protocol.pcm_core import Topic

            if group_dir is not None:
                # The topic's version counts this group's commits of that topic only.
                same_topic = sum(1 for c in folder_commits(group_dir) if c["topic"] == topic_name)
                topic = Topic(summary=commit.summary, entries=commit.entries,
                              version=same_topic + 1)
            elif topic_name in context.knowledge:
                # Update existing topic
                topic = context.knowledge[topic_name]
                topic.entries.extend(commit.entries)
                topic.version += 1
                topic.last_modified = datetime.now(timezone.utc).isoformat()
            else:
                # Create new topic
                context.knowledge[topic_name] = Topic(
                    summary=commit.summary,
                    entries=commit.entries,
                    version=1
                )

            if group_dir is None:
                topic = context.knowledge[topic_name]

                # 5. Update context metadata
                context.version += 1
                context.last_commit_id = commit.commit_id
                context.last_commit_message = commit.summary
                context.last_commit_timestamp = commit.timestamp

                # 6. Add to commit history with cryptographic fields and parent tracking
                context.commit_history.append({
                    'commit_id': commit.commit_id,
                    'commit_hash': commit.commit_hash,
                    'parent_commit_id': commit.parent_commit_id,  # Track commit ancestry
                    'timestamp': commit.timestamp,
                    'message': commit.summary,
                    'participants': commit.participants,
                    'consensus': commit.consensus_type,
                    'approved_by': commit.approved_by,
                    'signatures': commit.signatures,
                    'provenance': origin
                })

            # 7. Create versioned markdown file with frontmatter
            from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

            # Built on the group's folder for a group commit, so ~/.dpc/knowledge is
            # neither created nor touched by it.
            markdown_manager = MarkdownKnowledgeManager(group_dir)

            # Compute content hash for markdown
            markdown_content = markdown_manager.topic_to_markdown_content(topic)
            content_hash = hashlib.sha256(markdown_content.encode('utf-8')).hexdigest()[:16]

            # Compute canonical_json (the exact bytes used to produce commit_hash).
            # Stored in frontmatter so any node can independently re-derive the hash
            # and detect tampering without needing RSA peer certificates.
            from dpc_protocol.commit_integrity import compute_canonical_json
            import base64 as _b64
            canonical_json_b64 = _b64.b64encode(
                compute_canonical_json(commit).encode('utf-8')
            ).decode('ascii')

            # Create markdown with frontmatter
            safe_topic_name = markdown_manager.sanitize_filename(topic_name)
            markdown_filename = f"{safe_topic_name}_{commit.commit_id}.md"
            markdown_path = markdown_manager.knowledge_dir / markdown_filename

            frontmatter = {
                'topic': topic_name,
                'commit_id': commit.commit_id,
                'commit_hash': commit.commit_hash,
                'parent_commit': commit.parent_commit_id or "",
                'content_hash': content_hash,
                'canonical_json': canonical_json_b64,
                'timestamp': commit.timestamp,
                'version': topic.version,
                'author': node_id if origin == "local" else (commit.proposed_by or "peer"),
                'provenance': origin,
                'verified_by_this_node': bool(judged_here),
                # ADR-056 Decision 3: where the commit came from. Neither key enters
                # compute_canonical_json, so the commit hash does not move.
                'conversation_id': commit.conversation_id or "",
                'participants': commit.participants,
                'approved_by': commit.approved_by,
                'rejected_by': commit.rejected_by,
                'vote_comments': commit.vote_comments,
                'proposed_by': commit.proposed_by,
                'initiated_by': commit.initiated_by,
                'consensus': commit.consensus_type,
                'confidence_score': commit.confidence_score,
                'signatures': commit.signatures,
                'cultural_perspectives': commit.cultural_perspectives_considered,
                'extraction_model': commit.extraction_model or "unknown",
                'extraction_host': commit.extraction_host or "unknown"
            }
            if group_dir is not None:
                block = group_block(group_dir.parent, commit.conversation_id)
                if block is not None:
                    frontmatter['group'] = block

            markdown_manager.write_markdown_with_frontmatter(
                markdown_path,
                frontmatter,
                markdown_content
            )

            if group_dir is None:
                # Update topic reference
                topic.markdown_file = f"knowledge/{markdown_filename}"
                topic.commit_id = commit.commit_id
                topic.entries = []  # Clear entries (markdown is source of truth)

                # 8. Save context
                self.pcm_core.save_context(context)

            logger.info("Applied commit: %s", commit.commit_id)
            logger.info("   Topic: %s", topic_name)
            logger.info("   Markdown: %s", markdown_filename)
            logger.info("   Signatures: %d", len(commit.signatures))

            # 9. Notify callback (for reloading p2p_manager.local_context and broadcasting CONTEXT_UPDATED)
            if self.on_commit_applied:
                await self.on_commit_applied(commit)

            # 10. Let service sign our own copy and broadcast COMMIT_SIGNED to peers
            if self.on_commit_signed and attested:
                await self.on_commit_signed(commit)

            # 11. Broadcast COMMIT_ACK so peers know we successfully applied the commit
            if self.on_commit_ack:
                await self.on_commit_ack(commit)

            # 12. Close the loop on whoever stays silent.
            self.arm_ack_retransmit(commit, origin)

            return True

        except Exception as e:
            logger.error("Error applying commit: %s", e, exc_info=True)
            if self.on_commit_apply_failed:
                await self.on_commit_apply_failed(commit, str(e))
            return False

    async def record_commit_signature(
        self,
        commit_id: str,
        commit_hash: str,
        signer_node_id: str,
        signature_b64: str,
        conversation_id: Optional[str] = None,
    ) -> bool:
        """Record a peer's signature for an already-applied commit.

        Verifies the signature, then updates the markdown frontmatter so the
        file accumulates multi-party signatures over time.

        Args:
            commit_id: Commit the signature covers.
            commit_hash: Hash the signature was made over (must match frontmatter).
            signer_node_id: Node that produced the signature.
            signature_b64: Base64-encoded RSA-PSS signature.
            conversation_id: The commit's chat, when the sender names it (ADR-056
                Decision 8): a group commit is looked for in that group's folder.
                Absent (an older peer), ~/.dpc/knowledge is searched as before.

        Returns:
            True if signature was valid and stored, False otherwise.
        """
        from dpc_protocol.commit_integrity import CommitSigner
        from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

        # Verify signature before touching the file.
        # None = peer cert not cached (unverifiable); False = signature invalid (reject).
        sig_result = CommitSigner.verify_signature(signer_node_id, commit_hash, signature_b64)
        if sig_result is False:
            logger.warning(
                "Rejected invalid COMMIT_SIGNED from %s for commit %s",
                signer_node_id, commit_id[:12]
            )
            return False
        if sig_result is None:
            logger.info(
                "Storing unverified COMMIT_SIGNED from %s for commit %s (peer cert not cached)",
                signer_node_id, commit_id[:12]
            )

        # Locate the markdown file (filename: {topic}_{commit_id}.md)
        if is_group_commit(conversation_id):
            try:
                folder = group_knowledge_dir(conversation_id)
            except ValueError as e:
                logger.warning("COMMIT_SIGNED from %s for commit %s not recorded: %s",
                               signer_node_id, commit_id[:12], e)
                return False
            if not folder.is_dir():
                logger.debug("record_commit_signature: group %s holds no knowledge folder",
                             conversation_id)
                return False
            markdown_manager = MarkdownKnowledgeManager(folder)
        else:
            markdown_manager = MarkdownKnowledgeManager()
        markdown_path = find_commit_file(markdown_manager.knowledge_dir, commit_id)
        if markdown_path is None:
            if conversation_id is None:
                # A sender that names no chat is on a build before ADR-056: a group
                # commit it signed is in that group's folder here, so the signature
                # is lost. Said, so the owner learns a node needs updating.
                logger.warning(
                    "COMMIT_SIGNED from %s for commit %s names no chat and ~/.dpc/knowledge "
                    "holds no such commit: a node on a build before group knowledge "
                    "(ADR-056) signing a group commit? The signature is not recorded; "
                    "update every node of the group", signer_node_id, commit_id[:12])
            else:
                logger.debug("record_commit_signature: no markdown file found for commit %s",
                             commit_id[:12])
            return False

        try:
            frontmatter, content = markdown_manager.parse_markdown_with_frontmatter(markdown_path)

            # Confirm commit_hash matches what's in the file
            # str(): yaml turns an all-digit hash into an integer, and comparing
            # that against the received string always mismatches (see S61).
            stored_hash = str(frontmatter.get('commit_hash') or '')
            if not stored_hash:
                # An unreadable frontmatter parses as {}: rewriting the file from it
                # would keep only `signatures:` and drop the commit's identity.
                logger.warning(
                    "record_commit_signature: %s holds no readable commit_hash; the "
                    "signature from %s is not recorded", markdown_path.name, signer_node_id)
                return False
            if stored_hash != commit_hash:
                logger.warning(
                    "record_commit_signature: commit_hash mismatch for %s (stored=%s, received=%s)",
                    commit_id[:12], stored_hash[:12], commit_hash[:12]
                )
                return False

            # Add signature (skip if already recorded)
            signatures = frontmatter.get('signatures', {})
            if signer_node_id in signatures:
                return True  # already have it

            signatures[signer_node_id] = signature_b64
            frontmatter['signatures'] = signatures

            markdown_manager.write_markdown_with_frontmatter(markdown_path, frontmatter, content)
            logger.info(
                "Recorded signature from %s for commit %s (%d total)",
                signer_node_id, commit_id[:12], len(signatures)
            )
            return True

        except Exception as e:
            logger.error("record_commit_signature error for %s: %s", commit_id[:12], e, exc_info=True)
            return False

    def record_commit_ack(self, commit_id: str, ack_node_id: str, participants: List[str]) -> None:
        """Track that a participant successfully applied a commit (Gap 3 observability).

        Args:
            commit_id: The commit that was applied.
            ack_node_id: Node ID reporting success.
            participants: Expected set of participating nodes (for completion check).
        """
        if commit_id not in self.commit_acks:
            self.commit_acks[commit_id] = set()

        self.commit_acks[commit_id].add(ack_node_id)
        acked = self.commit_acks[commit_id]
        expected = set(participants)

        logger.info(
            "COMMIT_ACK from %s for commit %s (%d/%d participants confirmed)",
            ack_node_id, commit_id[:12], len(acked), len(expected)
        )

        if expected and expected.issubset(acked):
            logger.info(
                "All %d participants confirmed commit %s — convergence complete",
                len(expected), commit_id[:12]
            )
            # Prune old ack set to avoid unbounded memory growth
            if len(self.commit_acks) > 200:
                oldest = next(iter(self.commit_acks))
                del self.commit_acks[oldest]

    def arm_ack_retransmit(self, commit: KnowledgeCommit, origin: str) -> bool:
        """Start the ACK window for a commit we minted, and only for such a commit.

        A commit that arrived over the recovery path is already somebody else's
        retransmit; re-arming it there would have two nodes hand the same commit back
        and forth for as long as one of them stayed quiet.

        Returns whether the window was armed, so the decision can be exercised
        without standing up the whole of `_apply_commit` around it.
        """
        if origin != "local":
            return False
        if not self.on_apply_retransmit or not (commit.participants or []):
            return False
        task = asyncio.create_task(self._retransmit_after_ack_window(commit))
        self._retransmit_tasks.add(task)
        task.add_done_callback(self._retransmit_tasks.discard)
        return True

    def silent_participants(self, commit: KnowledgeCommit) -> List[str]:
        """Participants that never confirmed this commit.

        Our own apply is not an ACK we send to ourselves, so this node is never
        counted among the silent.
        """
        acked = self.commit_acks.get(commit.commit_id, set())
        return [
            node_id for node_id in (commit.participants or [])
            if node_id != self.node_id and node_id not in acked
        ]

    async def _retransmit_after_ack_window(self, commit: KnowledgeCommit) -> None:
        """Send the commit itself to every participant that let the ACK window pass.

        The sender `ApplyKnowledgeCommitHandler` was written for and never had, so a
        node whose apply failed could not learn the commit existed — it cannot ask for
        what it does not know about.
        """
        try:
            await asyncio.sleep(self.ack_retransmit_seconds)
        except asyncio.CancelledError:
            return

        silent = self.silent_participants(commit)
        if not silent:
            logger.debug(
                "All participants confirmed commit %s within the ACK window",
                commit.commit_id[:12]
            )
            return

        logger.info(
            "Commit %s unconfirmed by %d participant(s) after %.0fs — retransmitting: %s",
            commit.commit_id[:12], len(silent), self.ack_retransmit_seconds,
            ", ".join(n[:20] for n in silent)
        )
        if self.on_apply_retransmit:
            await self.on_apply_retransmit(commit, silent)

    async def _handle_vote_deadline(self, proposal_id: str) -> None:
        """Handle vote deadline timeout

        Args:
            proposal_id: Proposal to check
        """
        # Wait until deadline
        if proposal_id not in self.sessions:
            return

        session = self.sessions[proposal_id]
        if not session.deadline:
            return
        now = datetime.now(timezone.utc)
        if session.deadline > now:
            wait_seconds = (session.deadline - now).total_seconds()
            await asyncio.sleep(wait_seconds)

        # Check if still voting
        if proposal_id in self.sessions:
            session = self.sessions[proposal_id]
            if session.status == "voting":
                # Timeout - finalize with current votes
                session.status = "timeout"
                await self._finalize_vote(session)

    def get_session(self, proposal_id: str) -> Optional[VotingSession]:
        """Get voting session by proposal ID

        Args:
            proposal_id: Proposal ID

        Returns:
            VotingSession or None
        """
        return self.sessions.get(proposal_id)

    def get_active_sessions(self) -> List[VotingSession]:
        """Get all active voting sessions

        Returns:
            List of VotingSession objects
        """
        return [s for s in self.sessions.values() if s.status == "voting"]

    def clear_old_sessions(self, max_age_hours: int = 24) -> int:
        """Clear old completed sessions

        Args:
            max_age_hours: Max age in hours

        Returns:
            Number of sessions cleared
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        to_remove = []

        for pid, session in self.sessions.items():
            if session.deadline and session.deadline < cutoff:
                if session.status in ["approved", "rejected", "timeout", "revision_needed", "apply_failed"]:
                    to_remove.append(pid)

        for pid in to_remove:
            del self.sessions[pid]

        return len(to_remove)

    async def handle_proposal_message(self, sender_node_id: str, payload: Dict[str, Any]) -> bool:
        """Handle PROPOSE_KNOWLEDGE_COMMIT message from peer

        Accepted only for a chat this node shares with the sender
        (`peer_proposal_roster`), and counted against that chat's roster as this
        node knows it. A proposal whose own roster names other voters is
        refused rather than corrected: participants are part of the commit
        hash, so a corrected roster would mint a commit nobody else holds.

        Args:
            sender_node_id: the peer that handed us the proposal (the proposer,
                or a group member relaying it)
            payload: Proposal payload (dict format)

        Returns:
            True when a voting session was opened for it; False when refused.
        """
        try:
            # Reconstruct proposal from dict
            proposal = KnowledgeCommitProposal.from_dict(payload)
            conversation_id = proposal.conversation_id or ""

            # This node's proposals start here and never arrive from a peer.
            if proposal.proposed_by == self.node_id:
                logger.warning(
                    "Refusing PROPOSE_KNOWLEDGE_COMMIT from %s for %s: proposal %s claims "
                    "to be this node's own",
                    sender_node_id, conversation_id, proposal.proposal_id,
                )
                return False

            existing = self.sessions.get(proposal.proposal_id)
            if existing is not None and getattr(existing, "received_from", None) is None:
                logger.warning(
                    "Refusing PROPOSE_KNOWLEDGE_COMMIT from %s for %s: proposal %s is "
                    "this node's own and a peer cannot replace it",
                    sender_node_id, conversation_id, proposal.proposal_id,
                )
                return False
            # A revision reopens a session sent back for changes; nothing reopens a closed one.
            if existing is not None and existing.status not in ("voting", "revision_needed"):
                logger.warning(
                    "Refusing PROPOSE_KNOWLEDGE_COMMIT from %s for %s: proposal %s is "
                    "already closed here (%s)",
                    sender_node_id, conversation_id, proposal.proposal_id, existing.status,
                )
                return False

            resolve = self.peer_proposal_roster
            roster = resolve(conversation_id, sender_node_id) if resolve else None
            if not roster or self.node_id not in roster or sender_node_id not in roster:
                logger.warning(
                    "Refusing PROPOSE_KNOWLEDGE_COMMIT from %s for %s: not a chat this "
                    "node shares with the sender",
                    sender_node_id, conversation_id,
                )
                return False

            if set(proposal.participants or ()) != set(roster):
                logger.warning(
                    "Refusing PROPOSE_KNOWLEDGE_COMMIT from %s for %s: its roster %s is "
                    "not this chat's roster here %s",
                    sender_node_id, conversation_id,
                    sorted(proposal.participants or ()), sorted(roster),
                )
                return False

            # The same text offered again, not a revision: rebuilding the session would drop
            # the votes it holds and open the dialog over the person reading it.
            if existing is not None and existing.status == "voting" and _same_text(
                    existing.proposal, proposal):
                logger.debug("Proposal %s offered again by %s: its vote is open here already",
                             proposal.proposal_id, sender_node_id)
                if existing.own_vote_message and self.on_vote_missing:
                    await self.on_vote_missing(sender_node_id, existing.own_vote_message)
                return True

            # The roster this node counts against is its own, not the payload's.
            proposal.participants = list(roster)
            if proposal.required_dissenter not in roster:
                proposal.required_dissenter = None

            # An author has one open vote per chat, so its new proposal means the earlier one
            # ended there: a restart loses a vote and nobody is told. Either may have come
            # through a relaying member.
            for other in self.sessions.values():
                if (other.status == "voting" and other.received_from is not None
                        and other.proposal.proposal_id != proposal.proposal_id
                        and other.proposal.conversation_id == conversation_id
                        and other.proposal.proposed_by == proposal.proposed_by):
                    other.status = "timeout"
                    logger.info("Proposal %s closed: its author now proposes %s in %s",
                                other.proposal.proposal_id, proposal.proposal_id, conversation_id)

            # Create voting session
            session = VotingSession(
                proposal=proposal,
                required_dissenter=proposal.required_dissenter,
                deadline=datetime.fromisoformat(proposal.vote_deadline) if proposal.vote_deadline else None,
                received_from=sender_node_id,
            )

            self.sessions[proposal.proposal_id] = session

            logger.info("Received knowledge commit proposal from %s", sender_node_id)
            logger.info("  - Topic: %s", proposal.topic)
            logger.info("  - Entries: %d", len(proposal.entries))
            logger.info("  - Proposal ID: %s", proposal.proposal_id)

            # Notify callback if registered
            if self.on_proposal_received:
                await self.on_proposal_received(proposal)

            return True

        except Exception as e:
            logger.error("Error handling proposal message from %s: %s", sender_node_id, e, exc_info=True)
            return False

    def is_own_proposal(self, proposal_id: str) -> bool:
        """Did this node make that proposal (rather than receive it from a peer)?"""
        session = self.sessions.get(proposal_id)
        return session is not None and getattr(session, "received_from", None) is None

    def record_peer_result(self, session: VotingSession, sender_node_id: str, status: str) -> bool:
        """Take a KNOWLEDGE_COMMIT_RESULT a peer sent about one of our sessions.

        False when the sender is not a participant, or when the proposal is
        this node's own (this node announces that outcome; a peer's word would
        close the vote and drop the real votes still coming): such a result is
        neither shown nor relayed. Otherwise True, and the status moves only
        from "voting" to an outcome. A result never reopens a session — a
        session back in "voting" counts the next vote to a second finalize.
        """
        if getattr(session, "received_from", None) is None:
            logger.warning(
                "Ignoring KNOWLEDGE_COMMIT_RESULT from %s for %s (%s): the proposal is "
                "this node's own",
                sender_node_id, session.proposal.proposal_id, session.proposal.conversation_id,
            )
            return False
        roster = set(session.proposal.participants or ())
        if sender_node_id not in roster:
            logger.warning(
                "Ignoring KNOWLEDGE_COMMIT_RESULT from %s for %s (%s): not a participant",
                sender_node_id, session.proposal.proposal_id, session.proposal.conversation_id,
            )
            return False
        if session.status == "voting" and status in RESULT_OUTCOMES:
            session.status = status
        elif status != session.status:
            logger.info(
                "Not moving proposal %s from %s to %s on a result from %s",
                session.proposal.proposal_id, session.status, status, sender_node_id,
            )
        return True

    async def handle_vote_message(
        self,
        sender_node_id: str,
        payload: Dict[str, Any],
        voter_node_id: Optional[str] = None,
    ) -> None:
        """Handle VOTE_KNOWLEDGE_COMMIT message from peer

        Args:
            sender_node_id: the peer that handed us the message — the transport
                hop, which in a star is usually not the voter
            payload: Vote payload (dict format)
            voter_node_id: who actually cast it, as established by the handler's
                signature check. Falls back to the transport peer only when the
                caller could not establish it.
        """
        try:
            # A value nobody counts still enters the tally and approves nothing,
            # so it silently blocks the proposal it was sent about.
            if payload.get('vote') not in VOTE_VALUES:
                logger.warning(
                    "Discarding vote from %s: %r is not a vote value",
                    sender_node_id, payload.get('vote'),
                )
                return
            if payload.get('vote') == "abstain" and not (payload.get('comment') or "").strip():
                logger.warning(
                    "Discarding abstention from %s: no reason given", sender_node_id,
                )
                return

            # Reconstruct vote from dict
            vote = CommitVote(
                proposal_id=payload.get('proposal_id'),
                voter_node_id=voter_node_id or sender_node_id,
                vote=payload.get('vote'),
                comment=payload.get('comment'),
                timestamp=payload.get('timestamp', datetime.now(timezone.utc).isoformat()),
                is_required_dissent=payload.get('is_required_dissent', False)
            )

            # Process vote (receive_vote internally triggers on_vote_received callback)
            counted = await self.receive_vote(vote)

            if counted:
                k, n = self.vote_tally(vote.proposal_id)
                logger.info(
                    "Counted %s vote by %s via %s on %s (%s)",
                    vote.vote, vote.voter_node_id, sender_node_id,
                    vote.proposal_id,
                    f"{k}/{n}" if n else f"{k} vote{'' if k == 1 else 's'}, no roster",
                )

        except Exception as e:
            logger.error("Error handling vote message from %s: %s", sender_node_id, e, exc_info=True)


# Example usage
if __name__ == '__main__':
    from dpc_protocol.pcm_core import KnowledgeEntry, KnowledgeSource

    async def demo():
        print("=== ConsensusManager Demo ===\n")

        # Mock PCMCore
        class MockPCMCore:
            def load_context(self):
                from dpc_protocol.pcm_core import Profile, PersonalContext
                return PersonalContext(
                    profile=Profile(name="Test", description="Test user")
                )

            def save_context(self, context):
                print(f"   [PCMCore] Saved context version {context.version}")

        # Mock broadcast function
        async def mock_broadcast(message):
            print(f"   [Broadcast] {message['command']}")

        # Create manager
        manager = ConsensusManager(
            node_id="alice",
            pcm_core=MockPCMCore(),
            vote_timeout_minutes=5,
            consensus_threshold=0.75
        )

        # Create proposal
        entry = KnowledgeEntry(
            content="Environmental storytelling is powerful",
            tags=["game_design"],
            confidence=0.90,
            source=KnowledgeSource(type="ai_summary")
        )

        proposal = KnowledgeCommitProposal(
            conversation_id="conv-demo",
            topic="game_design",
            summary="Add environmental storytelling principle",
            entries=[entry],
            participants=["alice", "bob", "charlie"],
            avg_confidence=0.90
        )

        print("1. Creating proposal:")
        print(f"   Topic: {proposal.topic}")
        print(f"   Participants: {', '.join(proposal.participants)}")
        print()

        # Start voting
        print("2. Starting voting session:")
        session = await manager.propose_commit(proposal, mock_broadcast)
        print(f"   Proposal ID: {proposal.proposal_id}")
        print(f"   Required dissenter: {session.required_dissenter}")
        print(f"   Deadline: {session.deadline}")
        print()

        # Cast votes
        print("3. Casting votes:")

        await manager.cast_vote(
            proposal_id=proposal.proposal_id,
            vote="approve",
            comment="Looks good!",
            broadcast_func=mock_broadcast
        )
        print(f"   [Alice] Voted: approve")

        # Simulate bob's vote
        bob_vote = CommitVote(
            proposal_id=proposal.proposal_id,
            voter_node_id="bob",
            vote="approve",
            comment="Agreed"
        )
        await manager.receive_vote(bob_vote)
        print(f"   [Bob] Voted: approve")

        # Simulate charlie's vote (required dissenter)
        charlie_vote = CommitVote(
            proposal_id=proposal.proposal_id,
            voter_node_id="charlie",
            vote="approve",
            comment="Good, but we should document exceptions",
            is_required_dissent=True
        )
        await manager.receive_vote(charlie_vote)
        print(f"   [Charlie] Voted: approve (as required dissenter)")
        print()

        # Check result
        print("4. Voting result:")
        session = manager.get_session(proposal.proposal_id)
        print(f"   Status: {session.status}")
        print(f"   Votes: {len(session.votes)}/{len(proposal.participants)}")
        print()

        # Stats
        print("5. Active sessions:")
        active = manager.get_active_sessions()
        print(f"   Count: {len(active)}")

    asyncio.run(demo())
    print("\n=== Demo Complete ===")
