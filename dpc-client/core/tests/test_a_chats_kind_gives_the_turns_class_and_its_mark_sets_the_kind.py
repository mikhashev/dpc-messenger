"""ADR-049 Decisions 1 and 2: the chat's kind gives the turn's class, and a group's own
`audience` mark, kept in that chat's settings.json on this node only, sets the kind.

1:1 and a personal group are two kinds of one class (Johnny #107, Zcode #110), so the kind is
what a label names. A Discord bridge ignores the mark; the owner's logged-in tools follow the
roster, not the mark (Decision 9); a GROUP_SYNC cannot carry the mark.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import chat_kind as ck
from dpc_client_core.dpc_agent.agent import (
    ALL_MEMORY_LAYERS, OTHER_NODE_TURN, OWNER_TURN, STRANGER_TURN, DpcAgent, turn_class,
)
from dpc_client_core.managers.group_manager import GroupMetadata

ME = "dpc-node-" + "a" * 32
LAPTOP = "dpc-node-" + "b" * 32
FRIEND = "dpc-node-" + "c" * 32
GID = "group-0a52389f2bb6"


def _group(*members, discord=False):
    return SimpleNamespace(group_id=GID, name="g", members=list(members), is_discord_bridge=discord)


@pytest.mark.parametrize("source", ["ui", "telegram_owner", "external_agent"])
def test_the_owners_doors_are_a_personal_chat(source):
    assert ck.chat_kind(source) == ck.PERSONAL_CHAT
    assert ck.class_of_kind(ck.PERSONAL_CHAT) == OWNER_TURN


@pytest.mark.parametrize("source", ["telegram", "discord", None, "something-new"])
def test_anything_else_outside_a_group_is_a_stranger(source):
    assert ck.chat_kind(source, _group(ME), ME) == ck.STRANGER_CHAT
    assert ck.class_of_kind(ck.STRANGER_CHAT) == STRANGER_TURN


@pytest.mark.parametrize("group,own,kind", [
    (_group(ME), (), ck.PERSONAL_GROUP),
    (_group(ME, LAPTOP), (LAPTOP,), ck.PERSONAL_GROUP),
    (_group(ME, LAPTOP), (), ck.GROUP_WITH_OTHER_NODES),
    (_group(ME, FRIEND), (LAPTOP,), ck.GROUP_WITH_OTHER_NODES),
    (_group(), (), ck.GROUP_WITH_OTHER_NODES),
    (None, (), ck.GROUP_WITH_OTHER_NODES),
    (_group(ME, discord=True), (), ck.DISCORD_BRIDGE),
])
def test_an_unmarked_group_takes_its_kind_from_the_roster(group, own, kind):
    assert ck.chat_kind("group", group, ME, own) == kind


def test_a_group_whose_node_is_unknown_is_a_group_with_other_nodes():
    assert ck.chat_kind("group", _group(ME), None) == ck.GROUP_WITH_OTHER_NODES


@pytest.mark.parametrize("group,audience,kind", [
    (_group(ME, FRIEND), "private", ck.PERSONAL_GROUP),
    (_group(ME), "shared", ck.GROUP_WITH_OTHER_NODES),
    (_group(ME, FRIEND, discord=True), "private", ck.DISCORD_BRIDGE),
    (_group(ME), "nonsense", ck.PERSONAL_GROUP),
    (None, "private", ck.GROUP_WITH_OTHER_NODES),
])
def test_the_mark_sets_the_kind_of_a_group_but_not_of_a_discord_bridge(group, audience, kind):
    assert ck.chat_kind("group", group, ME, (), audience) == kind


def test_turn_class_without_a_mark_answers_as_before():
    assert turn_class("group", _group(ME), ME) == OWNER_TURN
    assert turn_class("group", _group(ME, FRIEND), ME) == OTHER_NODE_TURN
    assert turn_class("group", _group(ME, FRIEND), ME, (), "private") == OWNER_TURN
    assert turn_class("ui") == OWNER_TURN and turn_class("telegram") == STRANGER_TURN


# -- the mark on disk -------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    folder = tmp_path / "conversations" / f"{GID}-friends"
    folder.mkdir(parents=True)
    (folder / "settings.json").write_text(json.dumps({"persist_history": True}), encoding="utf-8")
    return folder


def test_the_mark_is_written_beside_the_other_settings_and_removed_by_none(home):
    assert ck.chat_audience(GID) is None
    ck.set_chat_audience(GID, "private")
    data = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert data == {"persist_history": True, "audience": "private"}
    assert ck.chat_audience(GID) == "private"
    ck.set_chat_audience(GID, None)
    assert json.loads((home / "settings.json").read_text(encoding="utf-8")) == {"persist_history": True}
    assert not list(home.glob(".settings-*"))


def test_a_value_that_is_not_a_mark_is_refused_and_one_on_disk_is_ignored(home):
    with pytest.raises(ValueError):
        ck.set_chat_audience(GID, "public")
    (home / "settings.json").write_text(json.dumps({"audience": "everyone"}), encoding="utf-8")
    assert ck.chat_audience(GID) is None
    (home / "settings.json").write_text("{not json", encoding="utf-8")
    assert ck.chat_audience(GID) is None


def test_a_group_sync_cannot_carry_the_mark():
    record = GroupMetadata.from_dict({"group_id": GID, "name": "g", "members": [ME, FRIEND],
                                      "audience": "private"})
    assert "audience" not in record.to_dict()
    assert not hasattr(record, "audience")


# -- the turn ---------------------------------------------------------------------------------

def _agent(group):
    agent = DpcAgent.__new__(DpcAgent)
    agent._firewall = None
    agent._firewall_profile = "agent_x"
    agent._service = SimpleNamespace(group_manager=SimpleNamespace(
        node_id=ME, get_group=lambda gid: group))
    return agent


def test_a_turn_in_a_mixed_group_marked_private_sees_every_layer(home):
    agent = _agent(_group(ME, FRIEND))
    assert agent.turn_audience("group", GID) == (OTHER_NODE_TURN, frozenset())
    ck.set_chat_audience(GID, "private")
    assert agent.turn_audience("group", GID) == (OWNER_TURN, ALL_MEMORY_LAYERS)


def test_a_turn_in_a_personal_group_marked_shared_sees_only_shared_layers(home):
    agent = _agent(_group(ME))
    assert agent.turn_audience("group", GID)[0] == OWNER_TURN
    ck.set_chat_audience(GID, "shared")
    assert agent.turn_audience("group", GID) == (OTHER_NODE_TURN, frozenset())


def test_the_owners_logged_in_tools_follow_the_roster_not_the_mark(home):
    from dpc_client_core.dpc_agent.owner_approval import is_multi_node_group
    ck.set_chat_audience(GID, "private")
    group = _group(ME, FRIEND)
    ctx = SimpleNamespace(conversation_id=GID, message_source="group", turn_class=OWNER_TURN,
                          dpc_service=SimpleNamespace(group_manager=SimpleNamespace(
                              node_id=ME, get_group=lambda gid: group)), _agent=None)
    assert is_multi_node_group(ctx) is True


# -- the local API commands -------------------------------------------------------------------

def _service(group):
    from dpc_client_core.service import CoreService
    service = CoreService.__new__(CoreService)
    events = []

    async def _broadcast(name, payload):
        events.append((name, payload))

    service.group_manager = SimpleNamespace(node_id=ME, get_group=lambda gid: group if gid == GID else None)
    service.p2p_manager = SimpleNamespace(node_id=ME)
    service.firewall = SimpleNamespace(rules={}, node_groups={})
    service.local_api = SimpleNamespace(broadcast_event=_broadcast)
    return service, events


@pytest.mark.asyncio
async def test_set_group_audience_stores_the_mark_and_answers_the_kind(home):
    service, events = _service(_group(ME, FRIEND))
    assert (await service.get_group_audience(GID))["kind"] == ck.GROUP_WITH_OTHER_NODES
    answer = await service.set_group_audience(GID, "private")
    assert answer == {"status": "success", "kind": ck.PERSONAL_GROUP, "audience": "private",
                      "roster_kind": ck.GROUP_WITH_OTHER_NODES, "node_groups": [], "own_nodes": []}
    assert events and events[0][0] == "group_updated" and events[0][1]["kind"] == ck.PERSONAL_GROUP
    cleared = await service.set_group_audience(GID, "")
    assert cleared["audience"] is None and cleared["kind"] == ck.GROUP_WITH_OTHER_NODES


@pytest.mark.asyncio
async def test_set_group_audience_refuses_a_bad_value_and_an_unknown_group(home):
    service, _ = _service(_group(ME))
    assert (await service.set_group_audience(GID, "public"))["status"] == "error"
    assert (await service.set_group_audience("group-ffffffffffff", "private"))["status"] == "error"
    assert ck.chat_audience(GID) is None


@pytest.mark.asyncio
async def test_get_groups_carries_each_groups_kind_without_putting_it_in_the_record(home):
    from dpc_client_core.managers.group_manager import GroupMetadata
    record = GroupMetadata.from_dict({"group_id": GID, "name": "g", "members": [ME, FRIEND]})
    service, _ = _service(record)
    service.group_manager.get_all_groups = lambda: [record]
    ck.set_chat_audience(GID, "private")
    (group,) = (await service.get_groups())["groups"]
    assert group["kind"] == ck.PERSONAL_GROUP and group["audience"] == "private"
    assert group["roster_kind"] == ck.GROUP_WITH_OTHER_NODES
    assert "audience" not in record.to_dict()
