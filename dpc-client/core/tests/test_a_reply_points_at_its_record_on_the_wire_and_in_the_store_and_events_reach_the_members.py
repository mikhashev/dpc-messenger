"""A reply is a pointer on the record; reactions and the rest are events sent to the members.

The pointer is outside the signing preimage, so it is checked for being an id and
nothing more. The events go through `MessageEventService` with the group's real
roster rules: a member's count, a stranger's do not, and an edit is its author's.

The collaborators are stubs; the service, the store and the handler are real.
"""

import pytest

from dpc_client_core import message_event_service
from dpc_client_core.message_event_service import COMMAND, MessageEventService, frames_of
from dpc_client_core.message_events import clean_reply_to
from dpc_client_core.message_handlers.message_event_handler import MessageEventHandler
from dpc_client_core.service import CoreService

from tests.test_group_payload_matches_the_record import GROUP, NODE, _Service as _SendService

FRIEND = "dpc-node-" + "b" * 32
STRANGER = "dpc-node-" + "c" * 32


@pytest.mark.parametrize("value", ["m-1", "x" * 128])
def test_an_id_is_kept_as_a_reply_target(value):
    assert clean_reply_to(value) == value


@pytest.mark.parametrize("value", ["", None, 5, ["m"], "x" * 129, {"id": "m"}])
def test_anything_but_an_id_is_dropped(value):
    assert clean_reply_to(value) is None


@pytest.mark.asyncio
async def test_a_reply_is_stored_and_sent_with_its_pointer_and_a_plain_post_has_none():
    service = _SendService()

    await CoreService.send_group_message(service, GROUP, "an answer", reply_to_message_id="m-1")
    await CoreService.send_group_message(service, GROUP, "a post")

    assert service.monitor.seen[0].reply_to_message_id == "m-1"
    assert service.broadcast[0]["payload"]["reply_to_message_id"] == "m-1"
    assert service.monitor.seen[1].reply_to_message_id is None
    assert "reply_to_message_id" not in service.broadcast[1]["payload"]


class _Group:
    group_id = GROUP
    members = [NODE, FRIEND]
    created_by = NODE


class _Monitor:
    def __init__(self, directory):
        self.directory = directory

    def _get_conversation_dir(self):
        return self.directory

    def get_message_history(self):
        return [
            {"id": "mine", "sender_node_id": NODE},
            {"id": "theirs", "sender_node_id": FRIEND},
            {"id": "agent-post", "sender_node_id": FRIEND, "agent_owner": NODE},
        ]


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _P2P:
    node_id = NODE

    def __init__(self):
        self.sent = []

    async def send_message_to_peer(self, peer_id, message):
        self.sent.append((peer_id, message))


class _Host:
    def __init__(self, tmp_path):
        self.group_manager = type("GM", (), {"get_group": staticmethod(lambda g: _Group() if g == GROUP else None)})()
        self.local_api = _Api()
        self.p2p_manager = _P2P()
        self.broadcast = []
        self._monitor = _Monitor(tmp_path)
        self.message_events = MessageEventService(self)

    def _get_or_create_conversation_monitor(self, _):
        return self._monitor

    async def _broadcast_to_group(self, group_id, message):
        self.broadcast.append((group_id, message))


@pytest.fixture
def host(tmp_path):
    return _Host(tmp_path)


@pytest.mark.asyncio
async def test_a_reaction_is_counted_sent_to_the_members_and_announced_to_the_interface(host):
    result = await CoreService.react_to_message(host, GROUP, "theirs", ["👍"])

    assert result["outcome"] == "applied"
    (group_id, message), = host.broadcast
    assert message["command"] == COMMAND and message["payload"]["events"][0]["data"] == {"emojis": ["👍"]}
    assert host.local_api.events[0][0] == "message_event_applied"
    state = (await CoreService.get_message_events(host, GROUP))
    assert state["reactions"]["theirs"][NODE]["emojis"] == ["👍"]


@pytest.mark.asyncio
async def test_a_member_may_not_edit_a_record_that_is_not_its_own(host):
    result = await CoreService.edit_message(host, GROUP, "theirs", "rewritten")

    assert result["status"] == "error"
    assert not host.broadcast


@pytest.mark.asyncio
async def test_an_agent_post_is_edited_by_the_node_that_owns_the_agent(host):
    result = await CoreService.edit_message(host, GROUP, "agent-post", "fixed")

    assert result["outcome"] == "applied"


@pytest.mark.asyncio
async def test_the_creator_deletes_a_members_record_for_everyone(host):
    result = await CoreService.delete_message(host, GROUP, "theirs")

    assert result["outcome"] == "applied"
    assert "theirs" in (await CoreService.get_message_events(host, GROUP))["deleted"]


@pytest.mark.asyncio
async def test_an_event_from_a_stranger_handed_over_by_it_is_dropped(host):
    event = {
        "event_id": "e1", "conversation_id": GROUP, "event_type": "reaction", "target_message_id": "mine",
        "actor_node_id": STRANGER, "timestamp": "2026-01-01T00:00:00+00:00", "data": {"emojis": ["👍"]},
    }

    applied = await host.message_events.receive(STRANGER, {"conversation_id": GROUP, "events": [event]})

    assert applied == 0
    assert (await CoreService.get_message_events(host, GROUP))["reactions"] == {}


@pytest.mark.asyncio
async def test_an_unsigned_event_a_member_did_not_hand_over_itself_is_dropped(host):
    """A relay cannot put a member's reaction in the group's mouth without the member's signature."""
    event = {
        "event_id": "e2", "conversation_id": GROUP, "event_type": "reaction", "target_message_id": "mine",
        "actor_node_id": FRIEND, "timestamp": "2026-01-01T00:00:00+00:00", "data": {"emojis": ["👍"]},
    }

    applied = await host.message_events.receive(STRANGER, {"conversation_id": GROUP, "events": [event]})

    assert applied == 0


@pytest.mark.asyncio
async def test_a_members_own_unsigned_event_is_counted_and_announced(host):
    event = {
        "event_id": "e3", "conversation_id": GROUP, "event_type": "reaction", "target_message_id": "mine",
        "actor_node_id": FRIEND, "timestamp": "2026-01-01T00:00:00+00:00", "data": {"emojis": ["❤"]},
    }

    applied = await MessageEventHandler(host).handle(FRIEND, {"conversation_id": GROUP, "events": [event]})

    assert applied is None
    assert (await CoreService.get_message_events(host, GROUP))["reactions"]["mine"][FRIEND]["emojis"] == ["❤"]
    assert host.local_api.events[-1][1]["verification"] == "unverified"


@pytest.mark.asyncio
async def test_a_batch_or_a_group_this_node_does_not_hold_is_handled_not_raised(host):
    assert await host.message_events.receive(FRIEND, {"conversation_id": "group-nope", "events": []}) == 0
    assert await host.message_events.receive(FRIEND, {"conversation_id": GROUP, "events": "not a list"}) == 0
    assert await host.message_events.receive(FRIEND, {"conversation_id": GROUP, "events": [5, None]}) == 0


@pytest.mark.asyncio
async def test_the_winners_go_to_a_peer_once_per_link_and_again_after_it_came_back(host):
    await CoreService.react_to_message(host, GROUP, "theirs", ["👍"])

    await host.message_events.send_winners(FRIEND, GROUP)
    await host.message_events.send_winners(FRIEND, GROUP)
    assert len(host.p2p_manager.sent) == 1

    host.message_events.forget_disconnected(set())
    await host.message_events.send_winners(FRIEND, GROUP)
    assert len(host.p2p_manager.sent) == 2


@pytest.mark.parametrize("route", ["import_history", "merge_history"])
def test_a_synced_records_reply_pointer_is_kept_only_when_it_is_an_id(route, tmp_path, monkeypatch):
    from pathlib import Path

    from dpc_client_core.conversation_monitor import ConversationMonitor
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monitor = ConversationMonitor(conversation_id=FRIEND, llm_manager=None, participants=[
        {"node_id": NODE, "name": "me", "context": "local"}, {"node_id": FRIEND, "name": "f", "context": "peer"}])
    pointers = ["m-1", {"id": "m"}, "x" * 129, 5, None]
    getattr(monitor, route)([
        {"id": f"r{i}", "role": "user", "content": f"text {i}", "sender_node_id": FRIEND, "sender_name": "f",
         "timestamp": f"2026-12-25T10:00:0{i}+00:00", "reply_to_message_id": pointer}
        for i, pointer in enumerate(pointers)])

    held = {r["id"]: r.get("reply_to_message_id") for r in monitor.get_message_history()}
    assert held == {"r0": "m-1", "r1": None, "r2": None, "r3": None, "r4": None}


def _ids(host):
    return [[e["event_id"] for e in message["payload"]["events"]] for _, message in host.p2p_manager.sent]


async def _reactions(host, count):
    """`count` events that all still win: this node's reactions to records it does not hold."""
    for n in range(count):
        assert (await CoreService.react_to_message(host, GROUP, f"later-{n}", ["👍"]))["status"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("count, frames", [(3, [3]), (4, [3, 1]), (7, [3, 3, 1])])
async def test_a_peer_that_was_away_gets_every_winner_in_as_many_frames_as_it_takes(host, monkeypatch, count, frames):
    monkeypatch.setattr(message_event_service, "MAX_BATCH", 3)
    await _reactions(host, count)

    await host.message_events.send_winners(FRIEND, GROUP)

    sent = _ids(host)
    assert [len(part) for part in sent] == frames
    winners = host.message_events.store(host.message_events._scope(GROUP)).all_events()
    assert [i for part in sent for i in part] == [e["event_id"] for e in winners]


@pytest.mark.asyncio
async def test_a_link_that_drops_between_two_frames_gets_all_of_them_at_the_next_connect(host, monkeypatch):
    monkeypatch.setattr(message_event_service, "MAX_BATCH", 3)
    await _reactions(host, 7)
    whole = host.p2p_manager.send_message_to_peer

    async def drops_after_one(peer, message):
        if host.p2p_manager.sent:
            raise ConnectionError("gone")
        await whole(peer, message)

    monkeypatch.setattr(host.p2p_manager, "send_message_to_peer", drops_after_one)
    await host.message_events.send_winners(FRIEND, GROUP)
    assert [len(part) for part in _ids(host)] == [3]

    monkeypatch.setattr(host.p2p_manager, "send_message_to_peer", whole)
    host.p2p_manager.sent.clear()
    await host.message_events.send_winners(FRIEND, GROUP)
    assert [len(part) for part in _ids(host)] == [3, 3, 1]


def test_long_edits_fill_a_frame_before_their_number_does_and_one_past_the_size_goes_alone(monkeypatch):
    monkeypatch.setattr(message_event_service, "MAX_BATCH_BYTES", 100)
    events = [{"t": "x" * n} for n in (30, 30, 30, 500, 1)]
    assert [len(part) for part in frames_of(events)] == [2, 1, 1, 1]
    assert [e for part in frames_of(events) for e in part] == events
    assert list(frames_of([])) == []
