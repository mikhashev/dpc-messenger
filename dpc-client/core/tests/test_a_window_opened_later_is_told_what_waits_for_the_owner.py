"""A window opened, or reloaded, after an approval card was announced asks for what still waits.

The cards are broadcast once. The web client loses them with every reload, and the asking agent
then waited its minute for a question nobody could see any more.
"""

import time
from types import SimpleNamespace

import pytest

from dpc_client_core.consensus_manager import VotingSession as KnowledgeSession
from dpc_client_core.dpc_agent.tools import core as core_tools
from dpc_client_core.dpc_agent.tools import shell
from dpc_client_core.local_api import ALLOWED_COMMANDS, GROUP_BRIDGE_COMMANDS
from dpc_client_core.session_manager import NewSessionProposal, VotingSession
from dpc_protocol.knowledge_commit import CommitVote

from tests.test_an_agent_node_votes_through_the_group_bridge_and_a_persons_node_does_not import (  # noqa: F401
    ME, OTHER_GROUP, PEER, _core, _proposal, settings,
)
from tests.test_an_approval_says_where_it_was_decided import FakeLocalApi


@pytest.fixture
def node(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(shell, "_pending_approvals", {})
    monkeypatch.setattr(core_tools, "_pending_schedule_approvals", {})
    core = _core(settings)
    core.local_api = FakeLocalApi()
    core.p2p_manager = SimpleNamespace(node_id=ME, peers={}, get_display_name=lambda: "Mike")
    core.session_manager = SimpleNamespace(active_sessions={})
    core.peer_metadata = {}
    core._get_agent_telegram_bridge = lambda agent_id: None
    return core


async def _ask_shell(core, request_id="s1"):
    shell._pending_approvals[request_id] = {"command": "echo hi", "agent_id": "agent_a", "agent_name": "Ark"}
    await core.announce_shell_approval_request(
        request_id=request_id, command="echo hi", reason="tier1", agent_id="agent_a", agent_name="Ark",
        timeout_seconds=60)


async def _ask_schedule(core, request_id="q1"):
    core_tools._pending_schedule_approvals[request_id] = {"decided": False, "agent_id": "agent_a"}
    await core.announce_schedule_approval_request(
        request_id=request_id, task_type="check_back", when="in 60s", about="look again",
        agent_id="agent_a", agent_name="Ark", timeout_seconds=60)


async def _waiting(core):
    answer = await core.get_pending_approvals()
    assert answer["status"] == "success"
    return answer["approvals"]


def _session(core, votes, left=30.0, proposal_id="p1"):
    core.session_manager.active_sessions[proposal_id] = VotingSession(proposal=NewSessionProposal(
        proposal_id=proposal_id, initiator_node_id=PEER, conversation_id="group-1", timestamp="t",
        participants={ME, PEER}, votes=votes, deadline=time.time() + left), is_initiator=False)


@pytest.mark.asyncio
async def test_nothing_waits_on_a_quiet_node(node):
    assert await _waiting(node) == []


@pytest.mark.asyncio
async def test_a_card_is_told_again_as_it_was_announced_with_the_time_left(node, monkeypatch):
    await _ask_shell(node)
    await _ask_schedule(node)
    announced = {name: payload for name, payload in node.local_api.events}
    clock = time.monotonic() + 20
    monkeypatch.setattr("dpc_client_core.service.time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    rows = await _waiting(node)
    assert [row["event"] for row in rows] == ["shell_approval_request", "schedule_approval_request"]
    for row in rows:
        assert row["payload"].pop("timeout_seconds") in (40, 41)
        told = dict(announced[row["event"]])
        told.pop("timeout_seconds", None)
        assert row["payload"] == told


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["answered", "decided", "gone", "late"])
async def test_a_card_no_longer_waited_for_is_not_told(node, monkeypatch, how):
    await _ask_shell(node)
    await _ask_schedule(node)
    if how == "answered":
        assert (await node.shell_approve_command("s1"))["status"] == "ok"
        await node.announce_schedule_approval_closed("q1", "agent_a", "done")
        assert node._shown_approvals == {}
    elif how == "decided":
        shell._pending_approvals["s1"]["decision"] = "rejected"
        core_tools._pending_schedule_approvals["q1"]["decided"] = True
    elif how == "gone":
        shell._pending_approvals.clear()
        core_tools._pending_schedule_approvals.clear()
    else:
        clock = time.monotonic() + 61
        monkeypatch.setattr("dpc_client_core.service.time", SimpleNamespace(monotonic=lambda: clock, time=time.time))
    assert await _waiting(node) == []


@pytest.mark.asyncio
async def test_a_new_session_is_told_until_this_node_has_voted_or_its_time_is_over(node):
    _session(node, {PEER: True})
    _session(node, {PEER: True, ME: False}, proposal_id="voted")
    _session(node, {PEER: True}, left=-1, proposal_id="late")
    (row,) = await _waiting(node)
    assert row["event"] == "new_session_proposed"
    assert row["payload"]["proposal_id"] == "p1" and row["payload"]["initiator_node_id"] == PEER
    assert sorted(row["payload"]["participants"]) == [ME, PEER]
    assert 0 < row["payload"]["timeout_seconds"] <= 30


@pytest.mark.asyncio
async def test_a_knowledge_proposal_of_any_chat_is_told_until_this_node_has_voted(node):
    sessions = node.knowledge_service.consensus_manager.sessions
    sessions.clear()
    for proposal_id, chat in (("here", "group-1"), ("there", OTHER_GROUP), ("voted", OTHER_GROUP), ("held", OTHER_GROUP),
                              ("closed", OTHER_GROUP), ("not mine", OTHER_GROUP)):
        proposal = _proposal()
        proposal.proposal_id, proposal.conversation_id = proposal_id, chat
        sessions[proposal_id] = KnowledgeSession(proposal=proposal)
    sessions["voted"].votes[ME] = CommitVote(proposal_id="voted", voter_node_id=ME, vote="approve")
    sessions["closed"].status = "approved"
    sessions["not mine"].proposal.participants = [PEER]
    node.knowledge_service._pending_vote_store()["held"] = {"vote": "approve"}

    rows = await _waiting(node)
    assert {row["event"] for row in rows} == {"knowledge_commit_proposed"}
    assert [row["payload"]["proposal_id"] for row in rows] == ["here", "there"]


def test_a_window_may_ask_and_the_group_bridge_may_not():
    assert "get_pending_approvals" in ALLOWED_COMMANDS
    assert "get_pending_approvals" not in GROUP_BRIDGE_COMMANDS


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [{"proposal_id": "p1", "conversation_id": "group-1"}, {}])
async def test_a_commit_that_could_not_be_saved_names_the_card_it_ends(ids):
    from dpc_client_core.knowledge_service import KnowledgeService

    sent = []

    async def broadcast_event(event, payload):
        sent.append((event, payload))

    service = SimpleNamespace(local_api=SimpleNamespace(broadcast_event=broadcast_event))
    commit = SimpleNamespace(topic="Tea", commit_id="c1", **ids)
    await KnowledgeService._on_commit_apply_failed(service, commit, "disk full")

    assert sent == [("knowledge_commit_apply_failed", {
        "topic": "Tea", "commit_id": "c1", "error": "disk full",
        "proposal_id": ids.get("proposal_id"), "conversation_id": ids.get("conversation_id"),
    })]
