"""Renaming a group is the creator's, like its topic, and travels in a GROUP_SYNC.

The name is part of the synced metadata and of its content hash, so the rename
bumps the version and every member receives the whole record.

Real `CoreService` methods and `GroupManager` in tmp_path.
"""

import pytest

from dpc_client_core.managers.group_manager import GroupManager
from dpc_client_core.service import CoreService

SELF = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32
OTHER = "dpc-node-" + "d" * 32


class _P2P:
    def __init__(self):
        self.node_id = SELF
        self.peers = {}


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


@pytest.fixture
def service(tmp_path):
    s = CoreService.__new__(CoreService)
    s.group_manager = GroupManager(tmp_path / "dpc", SELF)
    s.p2p_manager = _P2P()
    s.local_api = _Api()
    s.broadcasts = []

    async def broadcast(group_id, message):
        s.broadcasts.append((group_id, message))

    s._broadcast_to_group = broadcast
    return s


def _group(service, created_by=SELF):
    group = service.group_manager.create_group("Old name", "topic", [FRIEND])
    group.created_by = created_by
    return group


@pytest.mark.asyncio
async def test_the_creator_renames_and_every_member_is_synced(service):
    group = _group(service)
    version = group.version

    result = await service.update_group_name(group.group_id, "  New name  ")

    assert result == {"status": "success", "name": "New name"}
    assert service.group_manager.get_group(group.group_id).name == "New name"
    assert service.group_manager.get_group(group.group_id).version == version + 1
    (group_id, message), = service.broadcasts
    assert message["command"] == "GROUP_SYNC" and message["payload"]["name"] == "New name"
    assert service.local_api.events[0][0] == "group_updated"


@pytest.mark.asyncio
async def test_a_member_who_did_not_create_the_group_cannot_rename_it(service):
    group = _group(service, created_by=OTHER)

    result = await service.update_group_name(group.group_id, "Hijacked")

    assert result["status"] == "error"
    assert service.group_manager.get_group(group.group_id).name == "Old name"
    assert not service.broadcasts


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", "x" * 129])
async def test_an_empty_or_overlong_name_is_refused(service, name):
    group = _group(service)

    result = await service.update_group_name(group.group_id, name)

    assert result["status"] == "error"
    assert service.group_manager.get_group(group.group_id).name == "Old name"


@pytest.mark.asyncio
async def test_a_name_of_the_limit_length_is_accepted(service):
    group = _group(service)

    result = await service.update_group_name(group.group_id, "x" * 128)

    assert result["status"] == "success"


@pytest.mark.asyncio
async def test_an_unknown_group_is_an_error(service):
    result = await service.update_group_name("group-nope", "Name")

    assert result["status"] == "error"
