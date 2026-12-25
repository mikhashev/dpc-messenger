"""An agent registered in a group is marked as an agent there, and says whether a peer may write to it directly.

The mark is in the group's synced metadata beside the agent's name; the choice is the owner's, off until turned
on, and turning it on or off tells every group the agent is in.

Real `CoreService` methods and `GroupManager` in tmp_path.
"""

import pytest

from dpc_client_core import agent_profiles
from dpc_client_core.managers.group_manager import GroupManager, GroupMetadata
from dpc_client_core.service import CoreService

SELF = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32


class _P2P:
    node_id = SELF


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_profiles, "_path", lambda: tmp_path / "agent_profiles.json")
    s = CoreService.__new__(CoreService)
    s.group_manager = GroupManager(tmp_path / "dpc", SELF)
    s.p2p_manager = _P2P()
    s.local_api = _Api()
    s.agent_service = None
    s.sent = []

    async def broadcast(group_id, message):
        s.sent.append((group_id, message))

    s._broadcast_to_group = broadcast
    return s


def test_an_agent_takes_no_direct_messages_until_its_owner_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_profiles, "_path", lambda: tmp_path / "agent_profiles.json")

    assert agent_profiles.profile_of("agent_001") == {"kind": "agent", "dm": False}
    agent_profiles.set_dm_available("agent_001", True)
    assert agent_profiles.profile_of("agent_001") == {"kind": "agent", "dm": True}
    assert agent_profiles.profile_of("agent_002")["dm"] is False


@pytest.mark.asyncio
async def test_registering_agents_in_a_group_marks_each_and_syncs_the_mark(service):
    group = service.group_manager.create_group("Room", "", [FRIEND])

    result = await CoreService.set_group_agents(service, group.group_id, ["ext:CC"])

    assert result["status"] == "success"
    held = service.group_manager.get_group(group.group_id)
    assert held.agent_profiles[SELF] == {"ext:CC": {"kind": "agent", "dm": False}}
    (_, message), = service.sent
    assert message["payload"]["agent_profiles"][SELF]["ext:CC"]["kind"] == "agent"


@pytest.mark.asyncio
async def test_turning_direct_messages_on_tells_every_group_the_agent_is_in_and_no_other(service):
    one = service.group_manager.create_group("One", "", [FRIEND])
    two = service.group_manager.create_group("Two", "", [FRIEND])
    other = service.group_manager.create_group("Other", "", [FRIEND])
    await CoreService.set_group_agents(service, one.group_id, ["ext:CC"])
    await CoreService.set_group_agents(service, two.group_id, ["ext:CC", "ext:Ark"])
    await CoreService.set_group_agents(service, other.group_id, ["ext:Ark"])
    service.sent.clear()

    result = await CoreService.set_agent_profile(service, "ext:CC", True)

    assert result == {"status": "success", "agent_id": "ext:CC", "dm_available": True, "aliases": []}
    assert {group_id for group_id, _ in service.sent} == {one.group_id, two.group_id}
    assert service.group_manager.get_group(one.group_id).agent_profiles[SELF]["ext:CC"]["dm"] is True
    assert service.group_manager.get_group(two.group_id).agent_profiles[SELF]["ext:Ark"]["dm"] is False
    assert service.group_manager.get_group(other.group_id).agent_profiles[SELF]["ext:Ark"]["dm"] is False


def test_an_agent_that_left_the_registration_takes_its_mark_with_it(service):
    group = service.group_manager.create_group("Room", "", [FRIEND])
    service.group_manager.set_node_agents(group.group_id, SELF, ["a", "b"], {"a": "A", "b": "B"},
                                          {"a": {"kind": "agent", "dm": False}, "b": {"kind": "agent", "dm": True}})
    service.group_manager.set_node_agents(group.group_id, SELF, ["a"], None, {"a": {"kind": "agent", "dm": False}, "b": {"kind": "agent", "dm": True}})

    assert list(service.group_manager.get_group(group.group_id).agent_profiles[SELF]) == ["a"]


def test_the_mark_survives_the_trip_a_peer_receives_it_by_and_an_old_record_has_none():
    record = GroupMetadata(group_id="group-1", name="Room", agents={SELF: ["a"]},
                           agent_profiles={SELF: {"a": {"kind": "agent", "dm": True}}})

    assert GroupMetadata.from_dict(record.to_dict()).agent_profiles == record.agent_profiles
    old = record.to_dict()
    del old["agent_profiles"]
    assert GroupMetadata.from_dict(old).agent_profiles == {}
