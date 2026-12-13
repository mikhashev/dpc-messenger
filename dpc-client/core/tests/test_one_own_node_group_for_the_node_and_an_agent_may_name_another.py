"""One own node group for the node, and an agent may name another (ADR-048 Amendment 2).

To count a second node of the owner as his, Mike had to put it in a node group and then
pick that group in every agent's profile, one save per agent; a new agent started
without it. Mike's call, 2026-12-13 (#331): `dpc_agent.memory.own_node_group` names the
node's own node group for every agent without a value of its own; a profile value
replaces it (never merges), and a broken value fails closed. The four readers (the
agent, the node's knowledge, the group header with and without an agent) go through
`firewall.get_own_node_group`.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.agent import ASKER_HUMAN, OTHER_NODE_TURN, OWNER_TURN, Asker, DpcAgent
from dpc_client_core.dpc_agent import chat_kind as ck
from dpc_client_core.firewall import ContextFirewall, get_own_node_group
from dpc_client_core.knowledge_service import KnowledgeService

THIS = "dpc-node-" + "a" * 32
LINUX = "dpc-node-" + "b" * 32
OLD_PC = "dpc-node-" + "c" * 32
FRIEND = "dpc-node-" + "d" * 32
GID = "group-own"
NODE_GROUPS = {"home-boxes": [LINUX, OLD_PC], "work-boxes": [OLD_PC], "nobody": [],
               "friends": [FRIEND]}


def _firewall(tmp_path, node=None, profiles=None, node_groups=None):
    """A real firewall; `node` is the dpc_agent.memory block, `profiles` id -> memory block."""
    rules = {
        "dpc_agent": {"enabled": True, **({"memory": node} if node is not None else {})},
        "node_groups": NODE_GROUPS if node_groups is None else node_groups,
        "agent_profiles": {pid: ({"memory": mem} if mem is not None else {})
                           for pid, mem in (profiles or {}).items()},
    }
    path = tmp_path / "privacy_rules.json"
    path.write_text(json.dumps(rules), encoding="utf-8")
    return ContextFirewall(path)


def _group(*members, agents=None, gid=GID):
    return SimpleNamespace(group_id=gid, name=gid, members=list(members), is_discord_bridge=False,
                           agents=agents or {})


class _Groups:
    def __init__(self, *groups):
        self.node_id = THIS
        self._g = {g.group_id: g for g in groups}

    def get_group(self, gid):
        return self._g.get(gid)

    def get_all_groups(self):
        return list(self._g.values())


def _agent(tmp_path, firewall, profile, groups=None):
    agent = DpcAgent.__new__(DpcAgent)
    agent.agent_root = tmp_path / "agents" / profile
    agent._firewall = firewall
    agent._firewall_profile = profile
    agent._service = SimpleNamespace(group_manager=groups or _Groups())
    return agent


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path / ".dpc"))


# -- the reader -------------------------------------------------------------------------------

def test_the_nodes_value_alone_gives_every_agent_that_groups_nodes(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {}, "agent_warren": None})
    for profile in ("agent_ark", "agent_warren", "agent_not_configured", None):
        own = get_own_node_group(fw, profile)
        assert own.nodes == frozenset({LINUX, OLD_PC}) and own.source == "node" and not own.why, profile


def test_a_profiles_value_replaces_the_nodes_and_does_not_add_to_it(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {"own_node_group": "work-boxes"}, "agent_warren": {}})
    ark = get_own_node_group(fw, "agent_ark")
    assert (ark.name, ark.nodes, ark.source) == ("work-boxes", frozenset({OLD_PC}), "profile")
    assert LINUX not in ark.nodes
    assert get_own_node_group(fw, "agent_warren").nodes == frozenset({LINUX, OLD_PC})


@pytest.mark.parametrize("memory", [{}, {"own_node_group": None}, None, {"enabled": True}])
def test_a_profile_with_null_or_no_value_takes_the_nodes(tmp_path, memory):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"}, profiles={"agent_ark": memory})
    own = get_own_node_group(fw, "agent_ark")
    assert own.source == "node" and own.nodes == frozenset({LINUX, OLD_PC})


@pytest.mark.parametrize("value,why", [
    ("home_boxes", "'home_boxes' is not in node_groups"),   # a typo of the node's group
    ("_comment", "'_comment' is not in node_groups"),       # a comment key, even if a double holds it
    ("", "memory.own_node_group is not a group name"),
    (5, "memory.own_node_group is not a group name"),
])
def test_a_broken_profile_value_fails_closed_and_never_falls_back_to_the_nodes(tmp_path, value, why):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {"own_node_group": value}})
    fw.node_groups["_comment"] = [LINUX]  # a test double could hold it; the real parse drops it
    own = get_own_node_group(fw, "agent_ark")
    assert own.nodes == frozenset() and own.source == "profile" and own.why == why


def test_a_node_value_naming_a_missing_group_gives_none_to_the_agents_that_take_it(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "gone"},
                   profiles={"agent_ark": {}, "agent_warren": {"own_node_group": "work-boxes"}})
    ark = get_own_node_group(fw, "agent_ark")
    assert ark.nodes == frozenset() and ark.source == "node" and "'gone' is not in node_groups" in ark.why
    assert get_own_node_group(fw, "agent_warren").nodes == frozenset({OLD_PC})


def test_nothing_set_anywhere_gives_no_own_nodes(tmp_path):
    own = get_own_node_group(_firewall(tmp_path, profiles={"agent_ark": {}}), "agent_ark")
    assert own == (None, frozenset(), "none", "memory.own_node_group is not set")
    assert get_own_node_group(None, "agent_ark").source == "none"


def test_an_empty_group_in_a_profile_opts_that_agent_out(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {"own_node_group": "nobody"}, "agent_warren": {}})
    ark = get_own_node_group(fw, "agent_ark")
    assert ark.nodes == frozenset() and ark.why == "" and ark.source == "profile"
    assert get_own_node_group(fw, "agent_warren").nodes == frozenset({LINUX, OLD_PC})


# -- the agent --------------------------------------------------------------------------------

def test_an_agent_without_its_own_value_counts_the_nodes_group_as_the_owner(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {}, "agent_quiet": {"own_node_group": "nobody"}})
    groups = _Groups(_group(THIS, LINUX))
    ark = _agent(tmp_path, fw, "agent_ark", groups)
    assert ark.turn_audience("group", GID)[0] == OWNER_TURN
    laptop = Asker(ASKER_HUMAN, "Mike", LINUX, False, True)
    assert ark.resolve_asker(laptop, "group").is_owner
    quiet = _agent(tmp_path, fw, "agent_quiet", groups)
    assert quiet.turn_audience("group", GID)[0] == OTHER_NODE_TURN
    assert not quiet.resolve_asker(laptop, "group").is_owner


def test_a_save_of_the_nodes_value_applies_to_the_next_turn(tmp_path):
    fw = _firewall(tmp_path, profiles={"agent_ark": {}})
    ark = _agent(tmp_path, fw, "agent_ark", _Groups(_group(THIS, LINUX)))
    assert ark.turn_audience("group", GID)[0] == OTHER_NODE_TURN
    fw.rules["dpc_agent"]["memory"] = {"own_node_group": "home-boxes"}
    assert ark.turn_audience("group", GID)[0] == OWNER_TURN


# -- the node's knowledge ---------------------------------------------------------------------

def _knowledge(fw):
    fake = SimpleNamespace(firewall=fw)
    return KnowledgeService._own_nodes(fake)


def test_knowledge_counts_the_nodes_group_with_no_agent_profile_at_all(tmp_path):
    assert _knowledge(_firewall(tmp_path, node={"own_node_group": "work-boxes"})) == frozenset({OLD_PC})
    assert _knowledge(_firewall(tmp_path)) == frozenset()


def test_knowledge_takes_the_union_of_the_nodes_group_and_every_profiles(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "work-boxes"},
                   profiles={"agent_ark": {"own_node_group": "friends"}, "agent_typo": {"own_node_group": "x"}})
    assert _knowledge(fw) == frozenset({OLD_PC, FRIEND})


# -- the group header -------------------------------------------------------------------------

def _service(group, fw):
    from dpc_client_core.service import CoreService
    service = CoreService.__new__(CoreService)
    service.group_manager = SimpleNamespace(node_id=THIS, get_group=lambda gid: group)
    service.p2p_manager = SimpleNamespace(node_id=THIS)
    service.firewall = fw
    return service


def test_a_group_with_no_agent_of_this_node_is_judged_by_the_nodes_group(tmp_path):
    group = _group(THIS, LINUX, agents={THIS: ["ext:CC"]})
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {"own_node_group": "nobody"}})
    answer = _service(group, fw)._group_chat_kind(GID)
    assert answer["roster_kind"] == ck.PERSONAL_GROUP and answer["own_nodes"] == sorted([LINUX, OLD_PC])
    fw.rules["dpc_agent"]["memory"] = {"own_node_group": "gone"}
    assert _service(group, fw)._group_chat_kind(GID)["roster_kind"] == ck.GROUP_WITH_OTHER_NODES


def test_an_agent_in_the_group_without_its_own_value_takes_the_nodes_group(tmp_path):
    group = _group(THIS, LINUX, agents={THIS: ["agent_ark", "agent_warren"]})
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {}, "agent_warren": None})
    assert _service(group, fw)._group_chat_kind(GID)["kind"] == ck.PERSONAL_GROUP
    fw.rules["agent_profiles"]["agent_warren"] = {"memory": {"own_node_group": "work-boxes"}}
    assert _service(group, fw)._group_chat_kind(GID)["kind"] == ck.GROUP_WITH_OTHER_NODES


# -- the save check ---------------------------------------------------------------------------

def _config(node_memory):
    return {"node_groups": {"home-boxes": [LINUX]}, "dpc_agent": {"memory": node_memory}}


@pytest.mark.parametrize("node_memory", [
    {"own_node_group": "home_boxes"},
    {"own_node_group": "_comment"},
    {"own_node_group": ""},
    {"own_node_group": 5},
    {"own_node_group": ["home-boxes"]},
    ["own_node_group"],
])
def test_save_refuses_a_node_value_that_names_no_node_group(node_memory):
    ok, errors = ContextFirewall.validate_config(_config(node_memory))
    assert not ok and any("dpc_agent.memory" in e for e in errors), (node_memory, errors)


@pytest.mark.parametrize("node_memory", [
    {"own_node_group": "home-boxes"}, {"own_node_group": None}, {}, {"include_group_knowledge": False},
])
def test_save_takes_a_known_node_value_null_or_none(node_memory):
    ok, errors = ContextFirewall.validate_config(_config(node_memory))
    assert ok, errors
    ok, errors = ContextFirewall.validate_config({"node_groups": {}, "dpc_agent": {}})
    assert ok, errors


# -- the startup lines ------------------------------------------------------------------------

def _agent_line(caplog, agent):
    with caplog.at_level(logging.INFO, logger="dpc_client_core.dpc_agent.agent"):
        agent._log_own_nodes()
    lines = [r.getMessage() for r in caplog.records if "layer audience" in r.getMessage()]
    assert len(lines) == 1, lines
    caplog.clear()
    return lines[0]


def test_the_agent_line_says_where_its_own_group_came_from(tmp_path, caplog):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes"},
                   profiles={"agent_ark": {}, "agent_warren": {"own_node_group": "work-boxes"},
                             "agent_typo": {"own_node_group": "x"}})
    assert "own node group 'home-boxes' (2 nodes) from the node" in _agent_line(
        caplog, _agent(tmp_path, fw, "agent_ark"))
    assert "own node group 'work-boxes' (1 node) from its profile" in _agent_line(
        caplog, _agent(tmp_path, fw, "agent_warren"))
    assert "no own nodes ('x' is not in node_groups; from its profile)" in _agent_line(
        caplog, _agent(tmp_path, fw, "agent_typo"))


def _node_lines(caplog, fw):
    with caplog.at_level(logging.INFO, logger="dpc_client_core.firewall"):
        fw.log_own_node_group()
    lines = [r for r in caplog.records if "Node's own node group" in r.getMessage()]
    caplog.clear()
    return lines


def test_the_node_line_names_its_group_and_how_many_nodes_it_holds(tmp_path, caplog):
    [line] = _node_lines(caplog, _firewall(tmp_path, node={"own_node_group": "home-boxes"}))
    assert line.levelno == logging.INFO and "'home-boxes' (2 nodes)" in line.getMessage()
    [line] = _node_lines(caplog, _firewall(tmp_path, node={"own_node_group": "nobody"}))
    assert line.levelno == logging.INFO and "'nobody' (0 nodes)" in line.getMessage()
    [line] = _node_lines(caplog, _firewall(tmp_path, node={"own_node_group": "work-boxes"}))
    assert line.levelno == logging.INFO and "'work-boxes' (1 node)" in line.getMessage()


def test_the_node_line_warns_when_its_group_is_missing(tmp_path, caplog):
    [line] = _node_lines(caplog, _firewall(tmp_path, node={"own_node_group": "gone"}))
    assert line.levelno == logging.WARNING
    assert "'gone' is not in node_groups" in line.getMessage() and "no own nodes" in line.getMessage()
    [line] = _node_lines(caplog, _firewall(tmp_path))
    assert line.levelno == logging.INFO and "not set" in line.getMessage()


def test_the_node_line_warns_when_its_value_names_an_underscore_key(tmp_path, caplog):
    fw = _firewall(tmp_path, node={"own_node_group": "_comment"})
    fw.node_groups["_comment"] = [LINUX]  # a test double could hold it; the real parse drops it
    [line] = _node_lines(caplog, fw)
    assert line.levelno == logging.WARNING and "'_comment' is not in node_groups" in line.getMessage()


# -- a profile the server creates -------------------------------------------------------------

def test_a_profile_created_from_the_nodes_block_leaves_the_value_to_the_node(tmp_path):
    fw = _firewall(tmp_path, node={"own_node_group": "home-boxes", "include_group_knowledge": False})
    assert fw.create_agent_profile("agent_new", copy_from_global=True)
    profile = fw.rules["agent_profiles"]["agent_new"]
    assert "own_node_group" not in profile["memory"] and profile["memory"]["include_group_knowledge"] is False
    assert fw.rules["dpc_agent"]["memory"]["own_node_group"] == "home-boxes"
    own = get_own_node_group(fw, "agent_new")
    assert own.source == "node" and own.nodes == frozenset({LINUX, OLD_PC})
    fw.rules["dpc_agent"]["memory"]["own_node_group"] = "work-boxes"
    assert get_own_node_group(fw, "agent_new").nodes == frozenset({OLD_PC})
    del fw.rules["dpc_agent"]["memory"]["own_node_group"]
    assert get_own_node_group(fw, "agent_new").nodes == frozenset()


def test_a_profile_created_from_a_node_block_without_memory_still_works(tmp_path):
    fw = _firewall(tmp_path)
    assert fw.create_agent_profile("agent_new", copy_from_global=True)
    assert get_own_node_group(fw, "agent_new").source == "none"
