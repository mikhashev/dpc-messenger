"""An owner gives an agent other names; a person saying one in a group wakes it, with no @.

Only a person's words count: agents name each other in their reports all the time. An agent with no alias wakes
as before, by its name, its id or its tag. An alias that anything in the room already answers to is refused when
it is set and when its agent joins the room, since owners set theirs apart from each other.

`AgentProfiles`, `alias_mentions`, `taken_in` and the real `CoreService` commands are used; the rest is a stub.
"""

import types

import pytest

from dpc_client_core import agent_profiles
from dpc_client_core.managers.group_manager import GroupManager
from dpc_client_core.service import CoreService, alias_mentions, group_agents_to_wake

ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_profiles, "_path", lambda: tmp_path / "agent_profiles.json")
    return tmp_path


def names(agent_id):
    return {"agent_001": "Ark", "agent_002": "Johnny"}.get(agent_id, agent_id)


def wakes(text, agents=("agent_001", "agent_002")):
    return alias_mentions(agents, text, agent_profiles.aliases_of, names)


def test_aliases_are_kept_clean_in_any_case_and_refused_when_they_cannot_be_words():
    assert agent_profiles.clean_aliases(["  Клод ", "клод", "Claude  Code", ""]) == ["Клод", "Claude Code"]
    assert agent_profiles.clean_aliases(None) == []
    assert agent_profiles.clean_aliases([]) == []
    for bad in (["all"], ["ALL"], ["x" * 33], ["a@b"], ["#tag"], [" - "], "claude", ["a", "b", "c", "d", "e", "f"]):
        with pytest.raises(ValueError):
            agent_profiles.clean_aliases(bad)
    assert agent_profiles.clean_aliases(["x" * 32]) == ["x" * 32]
    assert agent_profiles.clean_aliases(["a", "b", "c", "d", "e"]) == ["a", "b", "c", "d", "e"]


def test_an_alias_wakes_its_agent_as_a_whole_word_in_any_case_and_a_name_that_merely_contains_it_does_not(home):
    agent_profiles.set_aliases("agent_001", ["клод", "Claude"])

    assert wakes("клод, посмотри") == ["ark"]
    assert wakes("а что скажет КЛОД?") == ["ark"]
    assert wakes("Claude: look") == ["ark"]
    assert wakes("ask claude") == ["ark"]
    # not a word of its own: a longer word, a form it is not, a part of another name
    for text in ("клодом", "claudette", "unclaude", "клоды", "", "nothing here"):
        assert wakes(text) == [], text
    # code is not speech
    assert wakes("```\nclaude\n```") == []
    # an agent with no alias wakes only as before
    assert wakes("johnny, look") == []


def test_an_external_agent_is_woken_by_its_tag_and_a_hand_edited_alias_with_regex_characters_matches_only_itself(home):
    agent_profiles.set_aliases("ext:CC", ["си-си"])
    assert alias_mentions(["ext:CC"], "ping си-си please", agent_profiles.aliases_of, names) == ["cc"]

    # the store is a file a person may edit: what is in it is a word, never a pattern
    by_hand = lambda aid: ["c.c", "(a+)+$"]
    assert alias_mentions(["ext:CC"], "c.c here", by_hand, names) == ["cc"]
    assert alias_mentions(["ext:CC"], "cxc here", by_hand, names) == []
    assert alias_mentions(["ext:CC"], "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa!", by_hand, names) == []


def test_two_agents_with_aliases_in_one_message_are_both_named_once_in_the_order_of_the_agents(home):
    agent_profiles.set_aliases("agent_001", ["клод"])
    agent_profiles.set_aliases("agent_002", ["джонни", "клод"])

    assert wakes("клод, клод и джонни") == ["ark", "johnny"]


def test_an_alias_reaches_the_wake_choice_by_the_name_the_wake_function_already_matches(home):
    agent_profiles.set_aliases("agent_001", ["клод"])
    service = types.SimpleNamespace(_get_agent_display_name=names)

    mentions = wakes("клод, посмотри")
    woken = group_agents_to_wake(service, {"agent_001", "agent_002"}, mentions, mention_all=False, sender_name="Me")

    assert [(aid, matched) for aid, _name, matched in woken] == [("agent_001", "ark")]
    # the sender is never woken by its own name, even through an alias
    assert group_agents_to_wake(service, {"agent_001"}, mentions, mention_all=False, sender_name="Ark") == []


class _Group:
    def __init__(self):
        self.name = "Room"
        self.agent_names = {ME: {"agent_001": "Ark"}, FRIEND: {"agent_009": "Claude", "agent_008": "Zed"}}
        self.agent_profiles = {FRIEND: {"agent_008": {"kind": "agent", "dm": False, "aliases": ["зед", "Z"]}}}


def test_an_alias_is_taken_by_another_agents_name_or_alias_in_the_room_and_not_by_the_agents_own(home):
    group = _Group()

    assert agent_profiles.taken_in(group, ME, "agent_001", "claude") == "the agent Claude"
    assert agent_profiles.taken_in(group, ME, "agent_001", "ЗЕД") == "an alias of Zed"
    assert agent_profiles.taken_in(group, ME, "agent_001", "all") == "the word that wakes every agent"
    assert agent_profiles.taken_in(group, ME, "agent_001", "ark") is None     # its own name
    assert agent_profiles.taken_in(group, ME, "agent_001", "free") is None
    group.agent_profiles[ME] = {"agent_001": {"aliases": ["mine"]}}
    assert agent_profiles.taken_in(group, ME, "agent_001", "mine") is None    # its own alias
    assert agent_profiles.taken_in(group, FRIEND, "agent_008", "mine") == "an alias of Ark"


def test_the_mark_carries_aliases_only_when_there_are_some(home):
    assert agent_profiles.profile_of("agent_001") == {"kind": "agent", "dm": False}
    agent_profiles.set_aliases("agent_001", ["клод"])
    assert agent_profiles.profile_of("agent_001") == {"kind": "agent", "dm": False, "aliases": ["клод"]}
    agent_profiles.set_aliases("agent_001", [])
    assert agent_profiles.profile_of("agent_001") == {"kind": "agent", "dm": False}


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


@pytest.fixture
def service(home):
    s = CoreService.__new__(CoreService)
    s.group_manager = GroupManager(home / "dpc", ME)
    s.p2p_manager = types.SimpleNamespace(node_id=ME)
    s.local_api = _Api()
    s.agent_service = None
    s.sent = []

    async def broadcast(group_id, message):
        s.sent.append((group_id, message))

    s._broadcast_to_group = broadcast
    return s


@pytest.mark.asyncio
async def test_setting_aliases_syncs_them_to_every_group_the_agent_is_in_and_refuses_one_taken_there(service):
    one = service.group_manager.create_group("One", "", [FRIEND])
    two = service.group_manager.create_group("Two", "", [FRIEND])
    await CoreService.set_group_agents(service, one.group_id, ["ext:CC"])
    await CoreService.set_group_agents(service, two.group_id, ["ext:CC", "ext:Ark"])
    # a friend's agent is already called Claude in the second room only
    service.group_manager.get_group(two.group_id).agent_names[FRIEND] = {"agent_009": "Claude"}
    service.sent.clear()

    refused = await CoreService.set_agent_profile(service, "ext:CC", aliases=["клод", "claude"])
    assert refused["status"] == "error" and "'claude' is already the agent Claude in Two" in refused["message"]
    assert agent_profiles.aliases_of("ext:CC") == []            # nothing was kept
    assert service.sent == []                                   # and nothing was told

    done = await CoreService.set_agent_profile(service, "ext:CC", aliases=["клод", "CC два"])
    assert done == {"status": "success", "agent_id": "ext:CC", "dm_available": False, "aliases": ["клод", "CC два"]}
    assert {group_id for group_id, _ in service.sent} == {one.group_id, two.group_id}
    held = service.group_manager.get_group(one.group_id).agent_profiles[ME]["ext:CC"]
    assert held["aliases"] == ["клод", "CC два"]

    # the other fields stay as they are, whichever is given
    await CoreService.set_agent_profile(service, "ext:CC", dm_available=True)
    assert agent_profiles.aliases_of("ext:CC") == ["клод", "CC два"] and agent_profiles.dm_available("ext:CC")
    await CoreService.set_agent_profile(service, "ext:CC", aliases=[])
    assert agent_profiles.aliases_of("ext:CC") == [] and agent_profiles.dm_available("ext:CC")

    bad = await CoreService.set_agent_profile(service, "ext:CC", aliases=["all"])
    assert bad["status"] == "error" and "all" in bad["message"]


@pytest.mark.asyncio
async def test_an_agent_whose_alias_is_taken_cannot_join_the_room_until_it_is_changed(service):
    room = service.group_manager.create_group("Room", "", [FRIEND])
    service.group_manager.get_group(room.group_id).agent_names[FRIEND] = {"agent_009": "Claude"}
    agent_profiles.set_aliases("ext:CC", ["claude"])        # set while it was in no room

    refused = await CoreService.set_group_agents(service, room.group_id, ["ext:CC"])

    assert refused["status"] == "error" and "'claude'" in refused["message"] and "Claude" in refused["message"]
    assert service.group_manager.get_group(room.group_id).agents.get(ME) in (None, [])

    agent_profiles.set_aliases("ext:CC", ["клод"])
    assert (await CoreService.set_group_agents(service, room.group_id, ["ext:CC"]))["status"] == "success"


@pytest.mark.asyncio
async def test_a_conflict_that_came_later_keeps_no_agent_from_leaving_or_joining(service):
    room = service.group_manager.create_group("Room", "", [FRIEND])
    agent_profiles.set_aliases("ext:CC", ["claude"])
    assert (await CoreService.set_group_agents(service, room.group_id, ["ext:CC", "ext:Ark"]))["status"] == "success"
    # a friend registers an agent by that name afterwards
    service.group_manager.get_group(room.group_id).agent_names[FRIEND] = {"agent_009": "Claude"}

    for wanted in (["ext:CC"], ["ext:CC", "ext:Zed"], ["ext:Zed"]):
        assert (await CoreService.set_group_agents(service, room.group_id, wanted))["status"] == "success", wanted
        assert service.group_manager.get_group(room.group_id).agents[ME] == wanted
    # out of the room it joins like any other
    assert (await CoreService.set_group_agents(service, room.group_id, ["ext:Zed", "ext:CC"]))["status"] == "error"
