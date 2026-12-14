"""ADR-049 Decision 3 (Mike's C, #92): in a group with other nodes an agent layer opens only
when the agent marks it `shared` and every node group of every other node in the room lists
it by `"memory_layers:<layer>": "allow"`; the owner's own nodes take no part, a node's own
entry only narrows, a node in no node group opens nothing, and a node group's rules need a
node group of that name.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import chat_kind as ck
from dpc_client_core.dpc_agent.agent import OTHER_NODE_TURN, OWNER_TURN, DpcAgent
from dpc_client_core.firewall import ContextFirewall

ME = "dpc-node-" + "a" * 32
LAPTOP = "dpc-node-" + "b" * 32
COLLEAGUE = "dpc-node-" + "c" * 32
STRANGER = "dpc-node-" + "d" * 32
FRIEND = "dpc-node-" + "e" * 32
GID = "group-0a52389f2bb6"
L6 = frozenset({"L6"})
ALL = frozenset({"L5", "L6", "EXT"})

NODE_GROUPS = {"_comment": "x", "colleagues": [COLLEAGUE, FRIEND], "friends": [FRIEND],
               "mine": [LAPTOP]}
RULES = {"groups": {"colleagues": {"memory_layers:L6": "allow", "memory_layers:EXT": "allow",
                                   "personal.json:profile.name": "allow"},
                    "friends": {"memory_layers:L6": "allow"}},
         "nodes": {}}


def _group(*members, discord=False):
    return SimpleNamespace(group_id=GID, members=list(members), is_discord_bridge=discord)


def test_a_node_may_be_shown_what_every_node_group_listing_it_allows():
    assert ck.node_open_layers(COLLEAGUE, RULES, NODE_GROUPS) == frozenset({"L6", "EXT"})
    # FRIEND is in colleagues and friends: only what both list
    assert ck.node_open_layers(FRIEND, RULES, NODE_GROUPS) == L6
    assert ck.node_open_layers(STRANGER, RULES, NODE_GROUPS) == frozenset()


def test_a_nodes_own_entry_narrows_and_never_widens():
    rules = {**RULES, "nodes": {COLLEAGUE: {"memory_layers:L6": "deny", "memory_layers:L5": "allow"}}}
    assert ck.node_open_layers(COLLEAGUE, rules, NODE_GROUPS) == frozenset({"EXT"})


@pytest.mark.parametrize("members,marks,expected", [
    ((ME, COLLEAGUE), ALL, frozenset({"L6", "EXT"})),
    ((ME, COLLEAGUE), L6, L6),
    ((ME, COLLEAGUE), frozenset(), frozenset()),
    ((ME, COLLEAGUE, FRIEND), ALL, L6),
    ((ME, COLLEAGUE, STRANGER), ALL, frozenset()),
    ((ME, COLLEAGUE, LAPTOP), ALL, frozenset({"L6", "EXT"})),
])
def test_the_room_opens_the_marks_narrowed_by_every_other_node(members, marks, expected):
    got = ck.room_open_layers(marks, _group(*members), ME, {LAPTOP}, None, RULES, NODE_GROUPS)
    assert got == expected


def test_a_discord_bridge_an_unknown_group_and_an_empty_roster_open_nothing():
    for group in (_group(ME, COLLEAGUE, discord=True), None, _group()):
        assert ck.room_open_layers(ALL, group, ME, (), None, RULES, NODE_GROUPS) == frozenset()


def test_a_group_of_own_nodes_marked_shared_opens_the_marks_alone():
    assert ck.room_open_layers(L6, _group(ME, LAPTOP), ME, {LAPTOP}, "shared", RULES, NODE_GROUPS) == L6


def test_an_unknown_node_id_fails_closed():
    assert ck.room_open_layers(ALL, _group(ME, COLLEAGUE), None, (), None, RULES, NODE_GROUPS) == frozenset()


# -- a turn -------------------------------------------------------------------------------------

def _agent(group, marks):
    agent = DpcAgent.__new__(DpcAgent)
    agent._firewall = SimpleNamespace(
        rules=RULES, node_groups=NODE_GROUPS,
        get_agent_profile_settings=lambda profile: {"memory": {"layer_audience": marks}})
    agent._firewall_profile = "agent_ark"
    agent._service = SimpleNamespace(group_manager=SimpleNamespace(node_id=ME, get_group=lambda gid: group))
    return agent


def test_ark_shares_l6_with_a_colleague_and_warren_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    room = _group(ME, COLLEAGUE)
    ark = _agent(room, {"L6": "shared"})
    warren = _agent(room, {"L6": "private"})
    assert ark.turn_audience("group", GID) == (OTHER_NODE_TURN, L6)
    assert warren.turn_audience("group", GID) == (OTHER_NODE_TURN, frozenset())


def test_a_node_in_no_node_group_beside_the_colleague_closes_it_again(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    ark = _agent(_group(ME, COLLEAGUE, STRANGER), {"L6": "shared"})
    assert ark.turn_audience("group", GID) == (OTHER_NODE_TURN, frozenset())


def test_the_owners_turn_is_not_narrowed(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    ark = _agent(_group(ME, COLLEAGUE), {"L6": "shared"})
    assert ark.turn_audience("ui", None) == (OWNER_TURN, ALL)


# -- the rules file -----------------------------------------------------------------------------

def _validate(groups, node_groups):
    return ContextFirewall.validate_config({"node_groups": node_groups, "groups": groups})


def test_a_node_groups_rules_need_a_node_group_of_that_name():
    ok, errors = _validate({"collegues": {"memory_layers:L6": "allow"}}, {"colleagues": [COLLEAGUE]})
    assert not ok and any("collegues" in e and "node_groups" in e for e in errors)
    ok, errors = _validate({"colleagues": {"memory_layers:L6": "allow"}, "_comment": "x"},
                           {"colleagues": [COLLEAGUE]})
    assert ok, errors


@pytest.mark.parametrize("entry", ["memory_layers:L7", "memory_layers:", "skills:all"])
def test_a_malformed_agent_entry_is_refused(entry):
    ok, errors = _validate({"colleagues": {entry: "allow"}}, {"colleagues": [COLLEAGUE]})
    assert not ok and any(entry in e for e in errors)


def test_the_two_agent_entries_are_accepted():
    ok, errors = _validate({"colleagues": {"memory_layers:EXT": "allow", "skills:shareable": "deny"}},
                           {"colleagues": [COLLEAGUE]})
    assert ok, errors
