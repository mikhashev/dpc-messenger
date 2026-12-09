"""ADR-049 Decision 6 (Mike #112: by default nobody has access). A turn of a group with other
nodes sees a skill only when it is marked `sharing.shareable: true` and every node group of the
other nodes in the room holds `"skills:shareable": "allow"`; a stranger sees none, the owner
all. The list in the prompt and execute_skill follow the same rule, and a foreign asker's
execute_skill of a skill the room may not see is refused before the owner's card.

Also Decision 8 (Mike #123, option B): the header names the narrowest kind among this node's
agents in the group, each with its own own_node_group.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import chat_kind as ck
from dpc_client_core.dpc_agent.agent import OTHER_NODE_TURN, OWNER_TURN, STRANGER_TURN, DpcAgent
from dpc_client_core.dpc_agent.context import _build_skills_section
from dpc_client_core.dpc_agent.owner_approval import Ask, Refuse
from dpc_client_core.dpc_agent.tools.skills import _execute_skill, _execute_skill_approval

ME = "dpc-node-" + "a" * 32
LAPTOP = "dpc-node-" + "b" * 32
COLLEAGUE = "dpc-node-" + "c" * 32
STRANGER = "dpc-node-" + "d" * 32
GID = "group-0a52389f2bb6"
NODE_GROUPS = {"colleagues": [COLLEAGUE], "mine": [LAPTOP]}
RULES = {"groups": {"colleagues": {"skills:shareable": "allow"}}}


def _group(*members, discord=False, agents=None):
    return SimpleNamespace(group_id=GID, members=list(members), is_discord_bridge=discord,
                           agents=agents or {})


@pytest.mark.parametrize("cls,group,own,audience,rules,expected", [
    (OWNER_TURN, _group(ME, COLLEAGUE), (), None, {}, ck.SKILLS_ALL),
    (STRANGER_TURN, None, (), None, RULES, ck.SKILLS_NONE),
    (OTHER_NODE_TURN, _group(ME, COLLEAGUE), (), None, RULES, ck.SKILLS_SHAREABLE),
    (OTHER_NODE_TURN, _group(ME, COLLEAGUE), (), None, {}, ck.SKILLS_NONE),
    (OTHER_NODE_TURN, _group(ME, COLLEAGUE, STRANGER), (), None, RULES, ck.SKILLS_NONE),
    (OTHER_NODE_TURN, _group(ME, COLLEAGUE, LAPTOP), {LAPTOP}, None, RULES, ck.SKILLS_SHAREABLE),
    (OTHER_NODE_TURN, _group(ME, COLLEAGUE, discord=True), (), None, RULES, ck.SKILLS_NONE),
    (OTHER_NODE_TURN, None, (), None, RULES, ck.SKILLS_NONE),
    (OTHER_NODE_TURN, _group(ME, LAPTOP), {LAPTOP}, "shared", {}, ck.SKILLS_SHAREABLE),
])
def test_the_rooms_skill_visibility(cls, group, own, audience, rules, expected):
    assert ck.room_skill_visibility(cls, group, ME, own, audience, rules, NODE_GROUPS) == expected


def test_a_nodes_own_deny_closes_the_shared_skills():
    rules = {**RULES, "nodes": {COLLEAGUE: {"skills:shareable": "deny"}}}
    assert ck.room_skill_visibility(OTHER_NODE_TURN, _group(ME, COLLEAGUE), ME, (), None,
                                    rules, NODE_GROUPS) == ck.SKILLS_NONE


class _Store:
    def list_skills(self):
        return [{"name": "code-review", "description": "review code"},
                {"name": "bank-report", "description": "the owner's bank report"}]

    def list_shareable_skills(self):
        return [{"name": "code-review"}]

    def list_skill_names(self):
        return ["code-review", "bank-report"]

    def load_skill_body(self, name):
        return f"BODY-OF-{name}"


@pytest.mark.parametrize("visibility,shown,hidden", [
    (None, {"code-review", "bank-report"}, set()),
    ("all", {"code-review", "bank-report"}, set()),
    ("shareable", {"code-review"}, {"bank-report"}),
    ("none", set(), {"code-review", "bank-report"}),
])
def test_the_prompt_lists_what_the_turn_may_see(visibility, shown, hidden):
    text = _build_skills_section(_Store(), visibility=visibility)
    for name in shown:
        assert name in text
    for name in hidden:
        assert name not in text


def _ctx(visibility):
    return SimpleNamespace(skill_store=_Store(), skill_visibility=visibility)


@pytest.mark.parametrize("visibility,skill,loads", [
    ("all", "bank-report", True), (None, "bank-report", True),
    ("shareable", "code-review", True), ("shareable", "bank-report", False),
    ("none", "code-review", False),
])
def test_execute_skill_loads_only_what_the_turn_may_see(visibility, skill, loads):
    answer = _execute_skill(_ctx(visibility), skill)
    assert (f"BODY-OF-{skill}" in answer) is loads, answer


def test_a_foreign_askers_closed_skill_is_refused_before_the_card_and_an_open_one_asks():
    assert isinstance(_execute_skill_approval(_ctx("shareable"), {"skill_name": "bank-report"}), Refuse)
    asked = _execute_skill_approval(_ctx("shareable"), {"skill_name": "code-review", "request": "x"})
    assert isinstance(asked, Ask) and "code-review" in asked.details


def _agent(group, profiles=None):
    agent = DpcAgent.__new__(DpcAgent)
    agent._firewall = SimpleNamespace(rules={**RULES, "agent_profiles": profiles or {}},
                                      node_groups=NODE_GROUPS,
                                      get_agent_profile_settings=lambda p: {})
    agent._firewall_profile = "agent_ark"
    agent._service = SimpleNamespace(group_manager=SimpleNamespace(node_id=ME, get_group=lambda gid: group))
    return agent


def test_a_turn_gets_its_visibility_from_the_room(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    agent = _agent(_group(ME, COLLEAGUE))
    assert agent.turn_skill_visibility("group", GID, OTHER_NODE_TURN) == ck.SKILLS_SHAREABLE
    assert agent.turn_skill_visibility("ui", None, OWNER_TURN) == ck.SKILLS_ALL
    assert agent.turn_skill_visibility("telegram", "telegram-5", STRANGER_TURN) == ck.SKILLS_NONE


# -- the header: the narrowest kind among the group's agents (Mike #123, B) --------------------

def _service(group, profiles):
    from dpc_client_core.service import CoreService
    service = CoreService.__new__(CoreService)
    service.group_manager = SimpleNamespace(node_id=ME, get_group=lambda gid: group)
    service.p2p_manager = SimpleNamespace(node_id=ME)
    service.firewall = SimpleNamespace(rules={"agent_profiles": profiles}, node_groups=NODE_GROUPS)
    return service


def test_the_header_says_the_narrowest_kind_among_the_groups_agents(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    group = _group(ME, LAPTOP, agents={ME: ["agent_ark", "agent_warren", "ext:CC"]})
    ark_only = {"agent_ark": {"memory": {"own_node_group": "mine"}}}
    assert _service(group, ark_only)._group_chat_kind(GID)["kind"] == ck.GROUP_WITH_OTHER_NODES
    both = {"agent_ark": {"memory": {"own_node_group": "mine"}},
            "agent_warren": {"memory": {"own_node_group": "mine"}}}
    assert _service(group, both)._group_chat_kind(GID)["kind"] == ck.PERSONAL_GROUP


def test_a_group_with_no_agent_of_this_node_is_judged_with_no_own_nodes(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    assert _service(_group(ME), {})._group_chat_kind(GID)["kind"] == ck.PERSONAL_GROUP
    assert _service(_group(ME, LAPTOP), {})._group_chat_kind(GID)["kind"] == ck.GROUP_WITH_OTHER_NODES
