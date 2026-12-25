"""A turn a peer's direct message starts (`peer_dm`) has the limits of a group with another node.

The owner's logins and jobs are refused outright (ADR-049 Decision 9), a tool closed to groups is
closed, and the agent's own history names the node that asked, not this one.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core import agent_dm
from dpc_client_core.dpc_agent.agent import DpcAgent
from dpc_client_core.dpc_agent.owner_approval import is_multi_node_group
from dpc_client_core.dpc_agent.tools.browser import _room_login_refusal
from dpc_client_core.dpc_agent.tools.comfyui import _room_refusal
from dpc_client_core.managers.agent_manager import DpcAgentManager

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
CHAT = agent_dm.asker_conversation_id(PEER)


def _ctx(source, conversation_id):
    return SimpleNamespace(conversation_id=conversation_id, message_source=source, turn_class=None, dpc_service=None,
                           current_task_id=None, agent_root=SimpleNamespace(name="agent_001"))


@pytest.mark.parametrize("source, conversation_id, other", [
    ("peer_dm", CHAT, True),
    ("peer_dm", None, True),
    (None, CHAT, True),            # a task scheduled from it carries the chat and no source
    ("ui", "agent_001", False),
    ("telegram", "agent_001", False),
])
def test_the_room_is_another_persons_by_the_source_or_the_chat(source, conversation_id, other):
    ctx = _ctx(source, conversation_id)
    assert is_multi_node_group(ctx) is other
    assert bool(_room_login_refusal(ctx, "browse_page")) is other
    if other:
        assert _room_refusal(ctx, "comfyui_diagnose")


class _Firewall:
    dpc_agent_enabled = True

    def __init__(self, settings=None):
        self.settings = settings or {}

    def get_allowed_agent_tools(self):
        return {"run_shell", "read_file", "search_web"}

    def get_tool_setting(self, tool, name, profile_name=None, default=None):
        return self.settings.get((tool, name), default)


@pytest.mark.parametrize("settings, allowed", [
    ({}, {"read_file", "search_web"}),
    ({("search_web", "group_allowed"): False}, {"read_file"}),
    ({("run_shell", "group_allowed"): True}, {"run_shell", "read_file", "search_web"}),
])
def test_a_tool_closed_to_groups_is_closed_there_and_open_to_the_owner(settings, allowed):
    agent = DpcAgent.__new__(DpcAgent)
    agent._firewall, agent._firewall_profile = _Firewall(settings), None
    assert agent._firewall_allowed_tools("peer_dm", CHAT) == allowed
    assert agent._firewall_allowed_tools(None, CHAT) == allowed
    assert agent._firewall_allowed_tools("group", "group-1") == allowed
    assert agent._firewall_allowed_tools("ui", "agent_001") == {"run_shell", "read_file", "search_web"}


def test_the_prompt_is_recorded_under_the_node_that_asked_and_any_other_under_this_one():
    kept = []
    monitor = SimpleNamespace(add_message=lambda **k: kept.append(k["sender_node_id"]), save_history=lambda: None)
    owner = SimpleNamespace(service=SimpleNamespace(p2p_manager=SimpleNamespace(node_id=ME)))
    DpcAgentManager._record_prompt(owner, monitor, "hi", "Peer", message_source="peer_dm", sender_node_id=PEER)
    DpcAgentManager._record_prompt(owner, monitor, "hi", "Me", message_source="ui")
    assert kept == [PEER, ME]
