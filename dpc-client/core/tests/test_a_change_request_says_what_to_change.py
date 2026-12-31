"""A vote for changes carries a comment, or this node does not cast it.

Without one the vote ends in "revision needed" and nobody can tell what to revise.
"""

import logging
from types import SimpleNamespace

import pytest

from dpc_client_core import knowledge_service as ks
from dpc_client_core.consensus_manager import ConsensusManager, VotingSession
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_protocol.knowledge_commit import KnowledgeCommitProposal

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
PID = "proposal-chg01"


def _node():
    consensus = ConsensusManager(ME, SimpleNamespace(), consensus_threshold=0.75)
    consensus.sessions[PID] = VotingSession(proposal=KnowledgeCommitProposal(
        proposal_id=PID, conversation_id="group-x", topic="t", summary="s", entries=[],
        participants=[ME, PEER], timestamp="2027-01-01T00:00:00+00:00",
    ))
    sent = []

    async def _broadcast(message):
        sent.append(message)

    svc = KnowledgeService.__new__(KnowledgeService)
    svc.p2p_manager = SimpleNamespace(node_id=ME, peers={})
    svc.consensus_manager = consensus
    svc.conversation_monitors = {}
    svc._judged_proposals = {}
    svc._broadcast_to_peers = _broadcast
    return svc, consensus.sessions[PID], sent


@pytest.mark.asyncio
@pytest.mark.parametrize("comment", [None, "", "  \n "])
async def test_without_a_comment_the_vote_is_not_cast_and_the_person_is_told(comment):
    svc, session, sent = _node()

    result = await svc.vote_knowledge_commit(PID, "request_changes", comment)

    assert result == {"status": "error", "message": ks.CHANGES_NEED_A_COMMENT_MESSAGE}
    assert not await svc.consensus_manager.cast_vote(PID, "request_changes", comment)
    assert session.votes == {} and sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("vote,comment", [
    ("request_changes", "name the source"), ("reject", None), ("approve", ""),
])
async def test_with_a_comment_it_is_cast_and_the_other_answers_need_none(vote, comment):
    svc, session, sent = _node()

    result = await svc.vote_knowledge_commit(PID, vote, comment)

    assert result["status"] == "success"
    assert (session.votes[ME].vote, session.votes[ME].comment) == (vote, comment)
    assert [m["payload"]["comment"] for m in sent] == [comment]


@pytest.mark.asyncio
async def test_a_closed_vote_is_called_closed_not_short_of_a_comment():
    svc, session, _ = _node()
    session.status = "approved"

    result = await svc.vote_knowledge_commit(PID, "request_changes", "")

    assert result["reason"] == "already_decided"


@pytest.mark.asyncio
@pytest.mark.parametrize("comment", [{}, {"comment": ""}, {"comment": None}])
async def test_an_older_nodes_vote_without_a_comment_still_ends_the_vote(comment):
    """Dropped, it would leave a vote without a deadline open for good."""
    svc, session, _ = _node()
    await svc.vote_knowledge_commit(PID, "approve")

    await svc.consensus_manager.handle_vote_message(
        PEER, {"proposal_id": PID, "vote": "request_changes", **comment})

    assert session.status == "revision_needed"
    assert session.votes[PEER].vote == "request_changes"


@pytest.mark.asyncio
@pytest.mark.parametrize("comment,with_comment", [("name the source", 1), (" ", 0), (None, 0)])
async def test_the_log_counts_the_requests_and_those_that_say_something(caplog, comment, with_comment):
    svc, session, _ = _node()
    events = []

    async def _event(name, payload):
        events.append(payload)

    svc.local_api = SimpleNamespace(broadcast_event=_event)
    svc._get_agent_telegram_bridge = lambda _conversation: None
    votes = {PEER: SimpleNamespace(voter_node_id=PEER, vote="request_changes", comment=comment,
                                   is_required_dissent=False)}

    with caplog.at_level(logging.INFO):
        await svc._on_commit_revision_needed(session.proposal, votes)

    assert f"1 change request(s), {with_comment} of them with a comment" in caplog.text
    assert len(events[0]["change_requests"]) == with_comment
