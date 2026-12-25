"""What a GROUP_SYNC may change beside the roster (ADR-038, amendment of 2026-12-25).

The name is the creator's; a node's `agent_profiles` slot is that node's. The record itself still
rides its version, so a refused name or mark does not cost the rest. `GroupManager` is real.
"""

import pytest

from dpc_client_core import agent_profiles
from dpc_client_core.managers.group_manager import GroupManager, GroupMetadata

CREATOR = "dpc-node-" + "c" * 32
SELF = "dpc-node-" + "a" * 32
MEMBER = "dpc-node-" + "e" * 32
GID = "group-0123456789ab"
AGENTS = {SELF: ["agent_001"], MEMBER: ["agent_009"]}


def _record(**over):
    fields = dict(group_id=GID, name="work", topic="", created_by=CREATOR,
                  members=[CREATOR, SELF, MEMBER], agents=AGENTS, version=3)
    fields.update(over)
    return GroupMetadata(**fields).to_dict()


@pytest.fixture
def manager(tmp_path):
    manager = GroupManager(dpc_home=tmp_path, node_id=SELF)
    assert manager.apply_sync(_record(), CREATOR) is not None
    return manager


def _held(manager):
    return manager.get_group(GID)


@pytest.mark.parametrize("sender", [MEMBER, None])
def test_a_members_name_is_not_taken_and_the_rest_of_its_record_is(manager, sender):
    manager.apply_sync(_record(name="hijacked", topic="new topic", version=9), sender)
    assert (_held(manager).name, _held(manager).topic, _held(manager).version) == ("work", "new topic", 9)


def test_a_members_name_cannot_win_an_equal_version(manager):
    for i in range(64):
        assert manager.apply_sync(_record(name=f"hijacked {i}"), MEMBER) is None
    assert (_held(manager).name, _held(manager).version) == ("work", 3)


@pytest.mark.parametrize("version, ends_at", [(4, 4), (3, 4), (2, 4)])
def test_the_creators_name_is_taken_at_any_version(manager, version, ends_at):
    assert manager.apply_sync(_record(name="renamed", version=version), CREATOR) is not None
    assert (_held(manager).name, _held(manager).version) == ("renamed", ends_at)


def test_a_group_without_a_creator_keeps_its_name(tmp_path):
    manager = GroupManager(dpc_home=tmp_path, node_id=SELF)
    manager.apply_sync(_record(created_by=""), MEMBER)
    manager.apply_sync(_record(created_by="", name="renamed", version=9), MEMBER)
    assert _held(manager).name == "work"


def _mark(*aliases, dm=False):
    mark = {"kind": "agent", "dm": dm}
    if aliases:
        mark["aliases"] = list(aliases)
    return mark


def test_a_member_writes_its_own_agents_mark_and_nobody_elses(manager):
    manager.set_node_agents(GID, SELF, ["agent_001"], {"agent_001": "Ark"}, {"agent_001": _mark("ark two")})

    manager.apply_sync(_record(version=9, agent_profiles={
        SELF: {"agent_001": _mark("the", dm=True)}, MEMBER: {"agent_009": _mark("zed", dm=True)}}), MEMBER)
    assert _held(manager).agent_profiles == {
        SELF: {"agent_001": _mark("ark two")}, MEMBER: {"agent_009": _mark("zed", dm=True)}}

    # the creator is no exception, and a record without the field takes nothing of another node's away
    manager.apply_sync(_record(version=10, agent_profiles={MEMBER: {"agent_009": _mark("other")}}), CREATOR)
    manager.apply_sync(_record(version=11), CREATOR)
    assert _held(manager).agent_profiles[MEMBER] == {"agent_009": _mark("zed", dm=True)}
    assert _held(manager).agent_profiles[SELF] == {"agent_001": _mark("ark two")}

    # its own node takes it back
    manager.apply_sync(_record(version=12), MEMBER)
    assert MEMBER not in _held(manager).agent_profiles


@pytest.mark.parametrize("version", [3, 2, 1])
def test_a_nodes_own_mark_is_taken_from_its_record_of_the_same_or_an_older_version(manager, version):
    """Another member changed the group at the same moment: the versions met, the marks must not stay split."""
    manager.apply_sync(_record(agent_profiles={MEMBER: {"agent_009": _mark("old")}}), MEMBER)
    before = _held(manager).version

    for i in range(16):  # whichever way the hash of the rest falls
        fresh = {MEMBER: {"agent_009": _mark(f"new {i}")}}
        stale = _record(version=version, topic=f"topic {i}" if i else "", agent_profiles=fresh)
        assert manager.apply_sync(stale, MEMBER) is not None
        assert _held(manager).agent_profiles == fresh
    assert _held(manager).version > before
    assert _held(manager).created_by == CREATOR and _held(manager).name == "work"

    # told again, it changes nothing: two nodes do not bump each other for ever
    held = _held(manager).version
    assert manager.apply_sync({**stale, "version": 1}, MEMBER) is None and _held(manager).version == held


def test_a_mark_taken_from_an_older_record_brings_nothing_else_of_it_and_is_saved(manager, tmp_path):
    manager.apply_sync(_record(version=9, topic="newer"), CREATOR)
    manager.apply_sync(_record(version=2, topic="old", members=[SELF, MEMBER],
                               agent_profiles={MEMBER: {"agent_009": _mark("zed")}}), MEMBER)
    restarted = GroupManager(dpc_home=tmp_path, node_id=SELF)
    restarted.load_from_disk()
    for group in (_held(manager), restarted.get_group(GID)):
        assert (group.version, group.topic, len(group.members)) == (10, "newer", 3)
        assert group.agent_profiles == {MEMBER: {"agent_009": _mark("zed")}}


@pytest.mark.parametrize("version", [3, 2])
@pytest.mark.parametrize("sender", [CREATOR, SELF, None])
def test_no_mark_of_another_node_or_of_this_one_comes_with_an_older_or_an_equal_record(manager, version, sender):
    manager.set_node_agents(GID, SELF, ["agent_001"], None, {"agent_001": _mark("ark two")})
    manager.apply_sync(_record(version=5, agent_profiles={MEMBER: {"agent_009": _mark("zed")}}), MEMBER)
    held = _held(manager).to_dict()
    manager.apply_sync(_record(version=held["version"] + version - 3, agent_profiles={
        SELF: {"agent_001": _mark("the")}, MEMBER: {"agent_009": _mark("stale")}}), sender)
    assert _held(manager).agent_profiles == held["agent_profiles"]


def test_an_older_roster_of_the_creator_and_its_own_mark_are_taken_together(manager):
    agents = {**AGENTS, CREATOR: ["agent_005"]}
    manager.apply_sync(_record(version=9, agents=agents), CREATOR)
    manager.apply_sync(_record(version=4, agents=agents, name="renamed",
                               agent_profiles={CREATOR: {"agent_005": _mark("five")}}), CREATOR)
    assert (_held(manager).name, _held(manager).version) == ("renamed", 10)
    assert _held(manager).agent_profiles == {CREATOR: {"agent_005": _mark("five")}}


def test_a_mark_reaches_a_member_through_another_one_where_none_is_held(manager):
    manager.apply_sync(_record(version=9, agent_profiles={MEMBER: {"agent_009": _mark("zed")}}), CREATOR)
    assert _held(manager).agent_profiles == {MEMBER: {"agent_009": _mark("zed")}}


def test_a_mark_goes_with_its_agents_registration(manager):
    manager.apply_sync(_record(version=9, agent_profiles={MEMBER: {"agent_009": _mark("zed")}}), MEMBER)
    manager.apply_sync(_record(version=10, agents={SELF: ["agent_001"], MEMBER: []}), CREATOR)
    assert _held(manager).agent_profiles == {}


@pytest.mark.parametrize("profiles", [
    None, [], "x", {MEMBER: None}, {MEMBER: ["agent_009"]}, {MEMBER: {"agent_009": "agent"}},
    {MEMBER: {"nobody": {"kind": "agent"}}},
])
def test_a_malformed_mark_is_left_out(manager, profiles):
    manager.apply_sync({**_record(version=9), "agent_profiles": profiles}, MEMBER)
    assert _held(manager).version == 9 and _held(manager).agent_profiles == {}


@pytest.mark.parametrize("aliases", [None, 5, "zed", ["all"], ["x" * 33], [{"a": 1}], ["a"] + [f"b{i}" for i in range(9)]])
def test_malformed_aliases_are_left_out_and_the_alias_check_goes_on(manager, aliases):
    manager.apply_sync({**_record(version=9), "agent_profiles": {
        MEMBER: {"agent_009": {"kind": "agent", "dm": "yes", "aliases": aliases, "junk": "x"}}}}, MEMBER)
    assert _held(manager).agent_profiles == {MEMBER: {"agent_009": _mark()}}
    assert agent_profiles.taken_in(_held(manager), SELF, "agent_001", "ark") is None
