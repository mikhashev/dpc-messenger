"""An agent sets a short status of its own as it works, and the node says "Thinking" until it does.

The line goes to this node's UI, and in a group to the other member nodes (AGENT_STATUS, unsigned, never kept).
A receiver counts it only from a member, for an agent that member registered in the group, as one short plain line.
The node's own "Thinking" never takes the place of a line the agent chose, and the turn's end takes it down.

The service is a stub; `AgentStatus`, the handler and the `set_status` tool are real.
"""

import types

import pytest

from dpc_client_core import agent_status
from dpc_client_core.agent_status import AgentStatus, clean
from dpc_client_core.dpc_agent.tools import status as status_tool
from dpc_client_core.message_handlers.agent_status_handler import AgentStatusHandler

ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "b" * 32
STRANGER = "dpc-node-" + "c" * 32
GROUP = "group-1234"


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _Group:
    members = [ME, FRIEND]
    agent_names = {FRIEND: {"agent_001": "Ark"}, ME: {"agent_002": "Anti"}}


class _Firewall:
    def __init__(self, blocked=()):
        self.blocked = set(blocked)

    def is_blocked(self, node_id):
        return node_id in self.blocked


class _Service:
    def __init__(self, blocked=()):
        self.local_api = _Api()
        self.p2p_manager = types.SimpleNamespace(node_id=ME)
        self.firewall = _Firewall(blocked)
        self.sent = []
        self.group_manager = types.SimpleNamespace(get_group=lambda group_id: _Group() if group_id == GROUP else None)

    async def _broadcast_to_group(self, group_id, message):
        self.sent.append((group_id, message))


def texts(service):
    return [payload["text"] for name, payload in service.local_api.events if name == agent_status.EVENT]


def test_a_status_is_one_short_plain_line_whatever_it_was_given():
    assert clean("  Reading   the\tlogs\n") == "Reading the logs"
    assert clean("a\x00b c\x1bd") == "a b c d"
    assert clean("x" * 200) == "x" * agent_status.MAX_CHARS
    assert clean("x" * 59 + " tail") == "x" * 59
    for nothing in ("", "   ", "\n\t", None, 5, ["a"], {"a": 1}):
        assert clean(nothing) == ""


@pytest.mark.asyncio
async def test_a_status_reaches_the_ui_and_in_a_group_the_other_nodes_and_clearing_tells_both_once():
    service = _Service()
    status = AgentStatus(service)

    assert await status.set("agent_002", "Anti", GROUP, "Running the tests") == "Running the tests"
    (name, payload), = service.local_api.events
    assert name == "agent_status"
    assert payload == {"conversation_id": GROUP, "node_id": ME, "agent_id": "agent_002", "agent_name": "Anti",
                       "text": "Running the tests"}
    (group_id, message), = service.sent
    assert group_id == GROUP and message == {
        "command": "AGENT_STATUS", "payload": {"group_id": GROUP, "agent_name": "Anti", "text": "Running the tests"}}

    await status.clear("agent_002", "Anti", GROUP)
    await status.clear("agent_002", "Anti", GROUP)  # nothing is held now: nothing is said again
    assert texts(service) == ["Running the tests", ""]
    assert [m["payload"]["text"] for _, m in service.sent] == ["Running the tests", ""]


@pytest.mark.asyncio
async def test_an_agent_chat_is_told_to_this_nodes_ui_only():
    service = _Service()
    await AgentStatus(service).set("agent_002", "Anti", "agent_002", "Thinking", by_agent=False)

    assert texts(service) == ["Thinking"]
    assert service.sent == []


@pytest.mark.asyncio
async def test_the_nodes_thinking_never_takes_the_place_of_a_line_the_agent_chose_and_the_agent_may_replace_it():
    service = _Service()
    status = AgentStatus(service)

    await status.set("a", "Anti", GROUP, agent_status.DEFAULT_TEXT, by_agent=False)
    await status.set("a", "Anti", GROUP, agent_status.DEFAULT_TEXT, by_agent=False)  # twice is once
    await status.set("a", "Anti", GROUP, "Reading the logs")
    await status.set("a", "Anti", GROUP, agent_status.DEFAULT_TEXT, by_agent=False)  # a new round, the agent's line stays
    await status.set("a", "Anti", GROUP, "Reading the logs")  # the same line again is not said again
    await status.set("a", "Anti", GROUP, "   ")  # an empty one takes it down
    await status.set("a", "Anti", GROUP, agent_status.DEFAULT_TEXT, by_agent=False)

    assert texts(service) == ["Thinking", "Reading the logs", "", "Thinking"]


@pytest.mark.asyncio
async def test_two_agents_and_two_chats_keep_their_own_lines():
    service = _Service()
    status = AgentStatus(service)

    await status.set("a", "Anti", GROUP, "one")
    await status.set("b", "Ark", GROUP, "two")
    await status.set("a", "Anti", "agent_a", "three")
    await status.clear("a", "Anti", GROUP)

    assert status.held("a", GROUP) is None
    assert status.held("b", GROUP) == "two"
    assert status.held("a", "agent_a") == "three"


@pytest.mark.asyncio
async def test_a_peers_status_counts_for_a_member_and_an_agent_it_registered_and_as_one_line():
    service = _Service()
    handler = AgentStatusHandler(service)

    await handler.handle(FRIEND, {"group_id": GROUP, "agent_name": "Ark", "text": "  Reading\nthe   logs  "})

    (name, payload), = service.local_api.events
    assert (name, payload["conversation_id"], payload["node_id"], payload["agent_name"], payload["text"]) == (
        "agent_status", GROUP, FRIEND, "Ark", "Reading the logs")


@pytest.mark.asyncio
async def test_a_status_from_a_stranger_for_an_agent_of_another_node_for_no_group_or_from_a_blocked_node_is_dropped():
    service = _Service(blocked=[FRIEND])
    handler = AgentStatusHandler(service)

    await handler.handle(FRIEND, {"group_id": GROUP, "agent_name": "Ark", "text": "x"})       # blocked
    service.firewall.blocked.clear()
    await handler.handle(STRANGER, {"group_id": GROUP, "agent_name": "Ark", "text": "x"})     # not a member
    await handler.handle(FRIEND, {"group_id": GROUP, "agent_name": "Anti", "text": "x"})      # an agent of this node's
    await handler.handle(FRIEND, {"group_id": GROUP, "agent_name": "Nobody", "text": "x"})    # not registered
    await handler.handle(FRIEND, {"group_id": "group-9999", "agent_name": "Ark", "text": "x"})  # not held here
    for bad in ({}, {"group_id": GROUP}, {"group_id": 1, "agent_name": "Ark"}, {"group_id": GROUP, "agent_name": ["Ark"]}):
        await handler.handle(FRIEND, bad)

    assert service.local_api.events == []


@pytest.mark.asyncio
async def test_a_receiver_takes_a_status_down_when_the_peer_sends_none_and_never_stores_a_non_string():
    service = _Service()
    handler = AgentStatusHandler(service)

    await handler.handle(FRIEND, {"group_id": GROUP, "agent_name": "Ark", "text": ""})
    await handler.handle(FRIEND, {"group_id": GROUP, "agent_name": "Ark", "text": {"x": 1}})

    assert texts(service) == ["", ""]


def _ctx(service, conversation_id=GROUP):
    return types.SimpleNamespace(dpc_service=service, conversation_id=conversation_id,
                                 agent_root=types.SimpleNamespace(name="agent_002"), agent=None)


@pytest.mark.asyncio
async def test_the_set_status_tool_sets_and_clears_the_line_of_the_chat_the_turn_runs_in(monkeypatch):
    monkeypatch.setattr(status_tool, "agent_display_name", lambda ctx: "Anti")
    service = _Service()
    service.agent_status = AgentStatus(service)

    assert "Reading the logs" in await status_tool.set_status(_ctx(service), "Reading the logs")
    assert texts(service) == ["Reading the logs"]
    assert "cleared" in await status_tool.set_status(_ctx(service), "")
    assert texts(service) == ["Reading the logs", ""]

    # a run with no chat behind it, and a node with no status registry, set nothing and say so
    assert "nothing was set" in await status_tool.set_status(_ctx(service, conversation_id=""), "x")
    assert "nothing was set" in await status_tool.set_status(_ctx(_Service()), "x")
    assert texts(service) == ["Reading the logs", ""]


def test_the_tool_is_registered_on_by_default_and_asks_nobody():
    from dpc_client_core.dpc_agent.tools.registry import ToolRegistry

    entry = ToolRegistry()._entries["set_status"]
    assert entry.default_enabled is True
    assert not getattr(entry, "owner_approval_for_others", False)


@pytest.mark.asyncio
async def test_the_agent_manager_says_thinking_for_a_turn_and_takes_every_status_down_when_it_ends():
    import asyncio
    from dpc_client_core.managers.agent_manager import DpcAgentManager

    service = _Service()
    service.agent_status = AgentStatus(service)
    manager = DpcAgentManager.__new__(DpcAgentManager)
    manager.service = service
    manager.agent_id = "agent_002"
    manager._agent_display_name = "Anti"

    await manager._say_status(GROUP, agent_status.DEFAULT_TEXT, by_agent=False)
    await service.agent_status.set("agent_002", "Anti", GROUP, "Writing the reply")
    manager._emit_progress_clear(GROUP)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert texts(service) == ["Thinking", "Writing the reply", ""]
    # a manager on a node with no registry, or whose registry fails, still runs its turn
    bare = DpcAgentManager.__new__(DpcAgentManager)
    bare.service = types.SimpleNamespace()
    bare.agent_id, bare._agent_display_name = "agent_002", "Anti"
    await bare._say_status(GROUP, "x")
    bare._emit_progress_clear(GROUP)


@pytest.mark.asyncio
async def test_an_outside_agent_sets_its_status_in_a_group_only_under_a_name_this_node_registered(monkeypatch):
    from dpc_client_core.service import CoreService

    service = _Service()
    service.agent_status = AgentStatus(service)
    group = _Group()
    group.agent_names = {ME: {"ext:CC": "CC"}, FRIEND: {"agent_001": "Ark"}}
    service.group_manager = types.SimpleNamespace(get_group=lambda group_id: group if group_id == GROUP else None)
    set_status = lambda *a, **k: CoreService.set_agent_status(service, *a, **k)

    assert await set_status(GROUP, "Reading the logs", "CC") == {"status": "success", "text": "Reading the logs"}
    assert [(p["agent_id"], p["agent_name"], p["text"]) for _, p in service.local_api.events] == [("ext:CC", "CC", "Reading the logs")]

    # another node's agent, an unknown name, a name in another case and no name at all are refused: nothing is said
    for name in ("Ark", "Nobody", "cc", ""):
        assert (await set_status(GROUP, "x", name))["status"] == "error"
    assert (await set_status("group-9999", "x", "CC"))["status"] == "error"
    assert len(service.local_api.events) == 1

    assert (await set_status(GROUP, "", "CC")) == {"status": "success", "text": ""}
    assert texts(service) == ["Reading the logs", ""]


@pytest.mark.asyncio
async def test_an_outside_agent_sets_its_status_in_its_own_chat_and_in_no_other(monkeypatch):
    from dpc_client_core.dpc_agent import utils
    from dpc_client_core.service import CoreService

    service = _Service()
    service.agent_status = AgentStatus(service)
    service._get_agent_display_name = lambda agent_id: "Anti"
    monkeypatch.setattr(utils, "AgentRegistry", lambda: types.SimpleNamespace(
        get_agent=lambda agent_id: {"agent_id": agent_id} if agent_id == "agent_002" else None))

    assert (await CoreService.set_agent_status(service, "agent_002", "Thinking hard"))["text"] == "Thinking hard"
    for other in ("agent_999", "ai_123", "local_ai", "", None, 5):
        assert (await CoreService.set_agent_status(service, other, "x"))["status"] == "error"
    assert texts(service) == ["Thinking hard"]
    assert service.sent == []


def test_the_group_bridge_may_set_a_status_and_still_nothing_else_beyond_its_reads_posts_and_votes():
    from dpc_client_core.local_api import GROUP_BRIDGE_COMMANDS

    assert GROUP_BRIDGE_COMMANDS == {"get_group_chat_context", "send_group_agent_message", "set_agent_status",
                                     "send_group_agent_file", "send_group_agent_attachments",
                                     "get_open_proposals", "vote_knowledge_commit"}
