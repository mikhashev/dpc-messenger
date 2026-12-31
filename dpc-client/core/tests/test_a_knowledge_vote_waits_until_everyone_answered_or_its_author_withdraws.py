"""A knowledge vote has no deadline: it ends with the last answer or with its author's withdrawal.

Ten minutes ended a vote while a participant was still reading twenty entries (2026-12-31), and
a proposal sent again rebuilt the session, dropping the votes and opening the dialog anew.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.consensus_manager import ConsensusManager, RESULT_OUTCOMES
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.local_api import ALLOWED_COMMANDS, GROUP_BRIDGE_COMMANDS
from dpc_client_core.service import CoreService
from dpc_protocol.knowledge_commit import KnowledgeCommitProposal
from dpc_protocol.pcm_core import KnowledgeEntry

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
OTHER = "dpc-node-" + "c" * 32
GROUP = "group-0a52389f2bb6"
SECOND_GROUP = "group-1b52389f2bb6"


@pytest.fixture(autouse=True)
def _votes_are_unsigned(monkeypatch):
    from dpc_client_core import signing
    monkeypatch.setattr(signing, "node_signer", lambda: None)


def _proposal(by=ME, proposal_id="proposal-1", chat=GROUP, summary="s", content="a fact",
              participants=(ME, PEER, OTHER), **more):
    return KnowledgeCommitProposal(
        proposal_id=proposal_id, conversation_id=chat, topic="t", summary=summary,
        entries=[KnowledgeEntry(content=content, tags=["x"])], participants=list(participants),
        proposed_by=by, timestamp="2026-12-31T10:00:00+00:00", **more)


def _node(connected=(PEER, OTHER)):
    """A KnowledgeService over a real ConsensusManager of node ME; nothing touches the disk."""
    consensus = ConsensusManager(ME, SimpleNamespace(), consensus_threshold=0.75)
    consensus._apply_commit = AsyncMock(return_value=True)
    consensus.on_result_broadcast = AsyncMock()
    svc = KnowledgeService.__new__(KnowledgeService)
    svc.p2p_manager = SimpleNamespace(
        node_id=ME, peers={p: object() for p in connected}, send_message_to_peer=AsyncMock())
    svc.group_manager = SimpleNamespace(get_group=lambda gid: (
        SimpleNamespace(members=[ME, PEER, OTHER]) if gid in (GROUP, SECOND_GROUP) else None))
    svc.consensus_manager = consensus
    svc.local_api = SimpleNamespace(broadcast_event=AsyncMock(return_value=["ui"]))
    svc._judged_proposals = {}
    consensus.peer_proposal_roster = svc._local_roster_for_peer_proposal
    consensus.on_proposal_received = svc._on_proposal_received_from_peer
    consensus.on_vote_missing = svc._send_own_vote_again
    return svc, consensus


def _shown(svc):
    return [c.args[1]["proposal_id"] for c in svc.local_api.broadcast_event.await_args_list
            if c.args[0] == "knowledge_commit_proposed"]


def _sent(svc):
    return [(c.args[0], c.args[1]["command"]) for c in svc.p2p_manager.send_message_to_peer.await_args_list]


def _vote(voter, vote="approve"):
    return {"proposal_id": "proposal-1", "voter_node_id": voter, "vote": vote, "comment": None,
            "timestamp": "2026-12-31T10:01:00+00:00"}


# --- no deadline ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_proposal_travels_without_a_deadline_and_starts_no_timer():
    _svc, consensus = _node()
    before, sent = asyncio.all_tasks(), AsyncMock()
    session = await consensus.propose_commit(_proposal(), sent)
    assert session.deadline is None
    assert sent.await_args.args[0]["payload"]["vote_deadline"] is None
    assert asyncio.all_tasks() == before


@pytest.mark.asyncio
async def test_a_revision_has_no_deadline_either():
    _svc, consensus = _node()
    session = await consensus.propose_commit(_proposal(), AsyncMock())
    session.status = "revision_needed"
    before = asyncio.all_tasks()
    assert await consensus.revise_proposal("proposal-1", "new text", None, AsyncMock())
    assert session.deadline is None and session.proposal.vote_deadline is None
    assert asyncio.all_tasks() == before


@pytest.mark.asyncio
async def test_a_deadline_check_on_a_vote_without_one_ends_nothing():
    _svc, consensus = _node()
    session = await consensus.propose_commit(_proposal(), AsyncMock())
    await consensus._handle_vote_deadline("proposal-1")
    assert session.status == "voting"


@pytest.mark.asyncio
async def test_a_deadline_that_was_asked_for_still_ends_the_vote():
    _svc, consensus = _node()
    consensus.vote_timeout_minutes = 0
    session = await consensus.propose_commit(_proposal(), AsyncMock())
    await asyncio.sleep(0.1)
    assert session.status == "timeout"
    assert "withdrawn" not in consensus.on_result_broadcast.await_args.args[0]


def test_the_service_sets_no_deadline():
    import inspect
    assert "vote_timeout_minutes" not in inspect.getsource(KnowledgeService)


# --- the author withdraws ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [(), (PEER,)])
async def test_the_author_withdraws_with_and_without_votes(answered):
    svc, consensus = _node()
    session = await consensus.propose_commit(_proposal(), AsyncMock())
    for voter in answered:
        await consensus.handle_vote_message(voter, _vote(voter))
    assert (await svc.withdraw_knowledge_proposal("proposal-1"))["status"] == "success"
    result = consensus.on_result_broadcast.await_args.args[0]
    assert result["withdrawn"] is True and result["vote_tally"]["total"] == len(answered)
    # An older node drops a result whose status it does not know
    assert result["status"] == session.status == "timeout" and result["status"] in RESULT_OUTCOMES
    consensus._apply_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_second_withdrawal_and_an_unknown_proposal_are_refused():
    svc, consensus = _node()
    await consensus.propose_commit(_proposal(), AsyncMock())
    await svc.withdraw_knowledge_proposal("proposal-1")
    assert (await svc.withdraw_knowledge_proposal("proposal-1"))["reason"] == "already_decided"
    assert (await svc.withdraw_knowledge_proposal("proposal-9"))["status"] == "error"
    assert consensus.on_result_broadcast.await_count == 1


@pytest.mark.asyncio
async def test_only_the_author_withdraws():
    svc, consensus = _node()
    await consensus.handle_proposal_message(PEER, _proposal(by=PEER).to_dict())
    assert (await svc.withdraw_knowledge_proposal("proposal-1"))["reason"] == "not_the_author"
    assert consensus.sessions["proposal-1"].status == "voting"


def test_the_window_may_withdraw_and_the_group_bridge_may_not():
    assert "withdraw_knowledge_proposal" in ALLOWED_COMMANDS
    assert "withdraw_knowledge_proposal" not in GROUP_BRIDGE_COMMANDS


# --- the same proposal again ------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_proposal_again_keeps_the_votes_and_shows_nothing():
    svc, consensus = _node()
    offer = _proposal(by=PEER).to_dict()
    await consensus.handle_proposal_message(PEER, offer)
    await consensus.handle_vote_message(OTHER, _vote(OTHER))
    assert await consensus.handle_proposal_message(PEER, offer) is True
    assert set(consensus.sessions["proposal-1"].votes) == {OTHER}
    assert _shown(svc) == ["proposal-1"]
    assert _sent(svc) == []  # this node has not voted, so there is no vote to send again


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"summary": "another"}, {"content": "another fact"}])
async def test_a_changed_text_starts_the_votes_over_and_is_shown(change):
    svc, consensus = _node()
    await consensus.handle_proposal_message(PEER, _proposal(by=PEER).to_dict())
    await consensus.cast_vote("proposal-1", "approve")
    await consensus.handle_proposal_message(PEER, _proposal(by=PEER, **change).to_dict())
    assert consensus.sessions["proposal-1"].votes == {}
    assert _shown(svc) == ["proposal-1", "proposal-1"]
    assert _sent(svc) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("again_from", [PEER, OTHER])
async def test_a_vote_lost_with_the_link_goes_once_more_to_whoever_offers_the_proposal(again_from):
    """The author, or the member relaying for an author this node has no link to."""
    svc, consensus = _node()
    offer = _proposal(by=PEER).to_dict()
    await consensus.handle_proposal_message(PEER, offer)
    await consensus.cast_vote("proposal-1", "approve")
    await consensus.handle_proposal_message(again_from, offer)
    assert _sent(svc) == [(again_from, "VOTE_KNOWLEDGE_COMMIT")]


@pytest.mark.asyncio
async def test_a_new_proposal_through_a_relay_closes_the_one_that_came_directly():
    svc, consensus = _node()
    await consensus.handle_proposal_message(PEER, _proposal(by=PEER, proposal_id="proposal-0").to_dict())
    waiting = asyncio.create_task(asyncio.sleep(60))
    svc._pending_vote_store()["proposal-0"] = {"vote": "approve", "timeout_task": waiting}
    await consensus.handle_proposal_message(OTHER, _proposal(by=PEER).to_dict())
    assert consensus.sessions["proposal-0"].status == "timeout"
    assert svc._pending_vote_store() == {}
    await asyncio.sleep(0)
    assert waiting.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier,ends_as", [
    ({}, "timeout"),                          # the same author in the same chat: it restarted
    ({"chat": SECOND_GROUP}, "voting"),
    ({"by": OTHER}, "voting"),
])
async def test_an_authors_new_proposal_closes_its_earlier_one_in_the_chat(earlier, ends_as):
    _svc, consensus = _node()
    old = _proposal(**{"by": PEER, "proposal_id": "proposal-0", **earlier})
    await consensus.handle_proposal_message(old.proposed_by, old.to_dict())
    await consensus.handle_proposal_message(PEER, _proposal(by=PEER).to_dict())
    assert consensus.sessions["proposal-0"].status == ends_as
    assert consensus.sessions["proposal-1"].status == "voting"


# --- who is offered it again --------------------------------------------------


@pytest.mark.asyncio
async def test_another_node_connecting_offers_nothing_to_one_that_stayed():
    svc, consensus = _node()
    await consensus.propose_commit(_proposal(), AsyncMock())
    svc._proposal_sent_to("proposal-1", [PEER, OTHER], svc.p2p_manager.peers)
    svc.p2p_manager.peers["dpc-node-" + "d" * 32] = object()
    assert await svc.resend_open_proposals(PEER) == 0


@pytest.mark.asyncio
async def test_every_return_is_offered_it_again():
    """Also one that crashed and dialled again before its old connection was given up: the
    entry in `peers` is replaced and the node is never absent."""
    svc, consensus = _node()
    await consensus.propose_commit(_proposal(), AsyncMock())
    svc._proposal_sent_to("proposal-1", [PEER, OTHER], svc.p2p_manager.peers)
    for _ in range(2):
        svc.p2p_manager.peers[PEER] = object()
        assert await svc.resend_open_proposals(PEER) == 1
        assert await svc.resend_open_proposals(PEER) == 0
    assert await svc.resend_open_proposals(OTHER) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("voted", [False, True])
async def test_this_nodes_own_vote_goes_with_the_proposal(voted):
    """A participant that restarted holds no vote and would wait for the author's."""
    svc, consensus = _node()
    await consensus.propose_commit(_proposal(), AsyncMock())
    if voted:
        await consensus.cast_vote("proposal-1", "approve")
    await svc.resend_open_proposals(PEER)
    assert _sent(svc) == [(PEER, "PROPOSE_KNOWLEDGE_COMMIT")] + [(PEER, "VOTE_KNOWLEDGE_COMMIT")] * voted


@pytest.mark.asyncio
async def test_the_author_is_not_offered_its_own_proposal():
    svc, consensus = _node()
    await consensus.handle_proposal_message(PEER, _proposal(by=PEER).to_dict())
    svc._offered_proposals().clear()
    assert await svc.resend_open_proposals(PEER) == 0
    assert await svc.resend_open_proposals(OTHER) == 1


# --- what the window asks -----------------------------------------------------


def _core(svc):
    core = CoreService.__new__(CoreService)
    core.knowledge_service, core.group_manager = svc, svc.group_manager
    core.session_manager = SimpleNamespace(open_votes=lambda _chat: [])
    return core


@pytest.mark.asyncio
async def test_the_window_reads_an_open_vote_of_any_chat():
    svc, consensus = _node()
    await consensus.propose_commit(_proposal(), AsyncMock())
    await consensus.propose_commit(
        _proposal(proposal_id="proposal-2", chat="local_ai", participants=(ME,)), AsyncMock())
    await consensus.cast_vote("proposal-1", "approve")
    core = _core(svc)
    [row] = (await core.get_open_proposals(GROUP))["proposals"]
    assert (row["my_vote"], row["seconds_left"]) == ("approve", None)
    [row] = (await core.get_open_proposals("local_ai"))["proposals"]
    assert row["proposal"]["proposal_id"] == "proposal-2"
    assert (await core.get_open_proposals("group-ffffffffffff"))["status"] == "error"


@pytest.mark.asyncio
async def test_a_one_to_one_vote_is_read_in_the_chat_with_its_author(monkeypatch):
    """The author names the 1:1 chat by our node id, the window by the author's."""
    svc, consensus = _node()
    monkeypatch.setattr(svc, "_own_nodes", lambda: frozenset({PEER}))
    await consensus.handle_proposal_message(
        PEER, _proposal(by=PEER, chat=ME, participants=(PEER, ME)).to_dict())
    assert [r["proposal"]["proposal_id"] for r in svc.open_proposals(PEER)] == ["proposal-1"]
    assert svc.open_proposals(OTHER) == []
