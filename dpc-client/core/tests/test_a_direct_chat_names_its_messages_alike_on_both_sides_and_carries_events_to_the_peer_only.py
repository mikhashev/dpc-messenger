"""A direct chat gets what a group has: ids both sides share, replies and message events.

A message travels with an id of the sender's making, which the receiver stores it under, so a reply
or a reaction can name it. Each node knows the chat by its peer's node id, so on the wire it is `dm:`
and the two node ids in order, and an event goes to the peer alone.

The collaborators are stubs; the service, the store and the handlers are real.
"""

import pytest

from dpc_client_core.message_event_service import COMMAND, MessageEventService, dm_wire_id
from dpc_client_core.message_handlers.message_event_handler import MessageEventHandler
from dpc_client_core.message_handlers.text_handler import SendTextHandler
from dpc_client_core.service import CoreService

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
THIRD = "dpc-node-" + "c" * 32
WIRE = dm_wire_id(ME, PEER)


class _Monitor:
    def __init__(self, directory):
        self.directory = directory
        self.seen = []
        self.history = [
            {"id": "mine", "sender_node_id": ME},
            {"id": "theirs", "sender_node_id": PEER},
        ]

    def _get_conversation_dir(self):
        return self.directory

    def get_message_history(self):
        return self.history

    def buffer_message(self, message):
        self.seen.append(message)

    async def on_message(self, message):
        self.buffer_message(message)

    async def detect_knowledge(self):
        return None

    def save_history(self):
        return True

    def get_last_msg_index(self):
        return len(self.history) + len(self.seen)


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _P2P:
    node_id = ME

    def __init__(self):
        self.peers = {PEER: object()}
        self.sent = []

    async def send_message_to_peer(self, peer_id, message):
        self.sent.append((peer_id, message))


class _Coordinator:
    def __init__(self):
        self.calls = []

    async def send_message(self, target, text, message_id=None, reply_to_message_id=None):
        self.calls.append((target, text, message_id, reply_to_message_id))


class _Host:
    def __init__(self, tmp_path):
        self.group_manager = type("GM", (), {"get_group": staticmethod(lambda _: None)})()
        self.local_api = _Api()
        self.p2p_manager = _P2P()
        self.p2p_coordinator = _Coordinator()
        self.peer_metadata = {PEER: {"name": "Mike"}}
        self._processed_message_ids = set()
        self.monitor = _Monitor(tmp_path)
        self.message_events = MessageEventService(self)

    def _get_or_create_conversation_monitor(self, _):
        return self.monitor


@pytest.fixture
def host(tmp_path):
    return _Host(tmp_path)


def _event(actor, kind, target, data, conversation=WIRE, event_id=None, seconds=0):
    from datetime import datetime, timedelta, timezone
    return {
        "event_id": event_id or f"{kind}-{actor[-2:]}-{target}",
        "conversation_id": conversation,
        "event_type": kind,
        "target_message_id": target,
        "actor_node_id": actor,
        "timestamp": (datetime.now(timezone.utc) - timedelta(minutes=5) + timedelta(seconds=seconds)).isoformat(),
        "data": data,
    }


def test_both_sides_give_a_direct_chat_the_same_wire_name():
    assert dm_wire_id(ME, PEER) == dm_wire_id(PEER, ME) == f"dm:{ME}:{PEER}"


@pytest.mark.asyncio
async def test_a_reaction_in_a_direct_chat_goes_to_the_peer_alone_under_the_shared_name(host):
    result = await CoreService.react_to_message(host, PEER, "theirs", ["👍"])

    assert result["outcome"] == "applied"
    (peer, message), = host.p2p_manager.sent
    assert peer == PEER and message["command"] == COMMAND
    assert message["payload"]["conversation_id"] == WIRE
    assert host.local_api.events[0][1]["conversation_id"] == PEER


@pytest.mark.asyncio
async def test_a_peers_reaction_is_counted_when_the_peer_hands_it_over_itself(host):
    event = _event(PEER, "reaction", "mine", {"emojis": ["❤"]})

    await MessageEventHandler(host).handle(PEER, {"conversation_id": WIRE, "events": [event]})

    state = await CoreService.get_message_events(host, PEER)
    assert state["reactions"]["mine"][PEER]["emojis"] == ["❤"]


@pytest.mark.asyncio
async def test_a_direct_chat_event_from_anyone_but_its_peer_is_dropped(host):
    event = _event(PEER, "reaction", "mine", {"emojis": ["❤"]})

    # relayed by a third node, and for a chat that is not this node's
    assert await host.message_events.receive(THIRD, {"conversation_id": WIRE, "events": [event]}) == 0
    foreign = dm_wire_id(PEER, THIRD)
    assert await host.message_events.receive(PEER, {"conversation_id": foreign, "events": [event]}) == 0
    assert (await CoreService.get_message_events(host, PEER))["reactions"] == {}


@pytest.mark.asyncio
async def test_only_the_author_edits_but_either_side_deletes_in_a_direct_chat(host):
    assert (await CoreService.edit_message(host, PEER, "theirs", "rewritten"))["status"] == "error"
    assert (await CoreService.edit_message(host, PEER, "mine", "fixed"))["outcome"] == "applied"
    assert (await CoreService.delete_message(host, PEER, "theirs"))["outcome"] == "applied"


@pytest.mark.asyncio
async def test_a_read_mark_carries_the_record_id_beside_the_index(host):
    result = await CoreService.mark_conversation_read(host, PEER, 1, "theirs")

    assert result["event"]["data"] == {"up_to_msg_index": 1, "up_to_message_id": "theirs"}
    assert (await CoreService.get_message_events(host, PEER))["reads"][ME]["up_to_message_id"] == "theirs"


@pytest.mark.asyncio
async def test_a_peer_that_was_away_gets_the_winners_once_under_the_shared_name(host):
    await CoreService.react_to_message(host, PEER, "theirs", ["👍"])
    host.p2p_manager.sent.clear()

    await host.message_events.send_winners(PEER, PEER)
    await host.message_events.send_winners(PEER, PEER)

    assert len(host.p2p_manager.sent) == 1
    assert host.p2p_manager.sent[0][1]["payload"]["conversation_id"] == WIRE


@pytest.mark.asyncio
async def test_an_unknown_conversation_is_an_error_not_a_crash(host):
    assert (await CoreService.react_to_message(host, "not-a-node", "m", ["👍"]))["status"] == "error"
    assert (await CoreService.react_to_message(host, ME, "m", ["👍"]))["status"] == "error"


@pytest.mark.asyncio
async def test_a_sent_message_has_one_id_for_the_wire_and_the_store(host):
    result = await CoreService.send_p2p_message(host, PEER, "hello", reply_to_message_id="theirs")

    (target, text, message_id, reply_to), = host.p2p_coordinator.calls
    assert (target, text, reply_to) == (PEER, "hello", "theirs")
    assert message_id == result["message_id"] == host.monitor.seen[0].message_id
    assert host.monitor.seen[0].reply_to_message_id == "theirs"


@pytest.mark.asyncio
@pytest.mark.parametrize("pointer", [5, "", "x" * 129])
async def test_a_sent_reply_pointer_that_is_not_an_id_is_dropped(host, pointer):
    await CoreService.send_p2p_message(host, PEER, "hello", reply_to_message_id=pointer)

    assert host.p2p_coordinator.calls[0][3] is None


@pytest.mark.asyncio
async def test_a_received_message_is_stored_under_the_senders_id_with_its_reply(host):
    await SendTextHandler(host).handle(PEER, {"text": "hi", "message_id": "peer-id-1", "reply_to_message_id": "mine"})

    stored = host.monitor.seen[0]
    assert (stored.message_id, stored.reply_to_message_id) == ("peer-id-1", "mine")
    assert host.local_api.events[0][1]["message_id"] == "peer-id-1"


@pytest.mark.asyncio
async def test_a_message_from_an_older_peer_still_gets_an_id_and_the_same_one_twice_is_dropped(host):
    await SendTextHandler(host).handle(PEER, {"text": "old style"})
    assert host.monitor.seen[0].message_id

    await SendTextHandler(host).handle(PEER, {"text": "again", "message_id": "dup"})
    await SendTextHandler(host).handle(PEER, {"text": "again", "message_id": "dup"})
    assert [m.message_id for m in host.monitor.seen].count("dup") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", ["mine", "theirs"])
async def test_a_message_under_an_id_the_chat_already_holds_is_dropped(host, taken):
    await SendTextHandler(host).handle(PEER, {"text": "not the same message", "message_id": taken})
    assert host.monitor.seen == [] and host.local_api.events == []

    await SendTextHandler(host).handle(PEER, {"text": "a new one", "message_id": taken + "2"})
    assert [m.message_id for m in host.monitor.seen] == [taken + "2"]
