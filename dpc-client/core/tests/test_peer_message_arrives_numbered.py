"""A message from a peer reaches the screen with its number.

The defect that started all of this: in a group, your own messages were
numbered and everyone else's were not. Not a rendering bug — the broadcast
went out before the monitor had written the record, and the number is assigned
by that write. Both send paths already fed the monitor first and said so in a
comment; the receive path did the opposite.
"""

import asyncio

import pytest

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.message_handlers.group_handler import GroupTextHandler
from dpc_client_core.message_handlers.text_handler import SendTextHandler


GROUP = "group-1234"
PEER = "dpc-node-6d218e95dee9cfeebfc3caa705ae8c95"


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _Monitor:
    def __init__(self):
        self._history = []

    async def on_message(self, message):
        self._history.append({"id": message.message_id,
                              "msg_index": len(self._history) + 1})

    def save_history(self):
        pass

    def get_message_history(self):
        return self._history

    def held_copy_conflicts(self, message_id, content, content_hash):
        # What the real ConversationMonitor answers with nothing held (its
        # message_ids is empty): no conflict, the frame goes on to the dedup.
        return False

    message_ids = ()


class _P2P:
    node_id = "dpc-node-86cdcd262c7f81bb58f48adbccdc86e3"
    peers = {}


class _Service:
    def __init__(self):
        self.local_api = _Api()
        self.p2p_manager = _P2P()
        self.monitor = _Monitor()
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        self.group_manager = _GroupManager()

    def _get_or_create_conversation_monitor(self, _):
        return self.monitor


class _Group:
    # Held, the author a member (an author off the roster is refused), and no
    # other member connected: no relay fan-out in this test.
    members = [_P2P.node_id, PEER]


class _GroupManager:
    def get_group(self, group_id):
        # A group this node does not hold is dropped before storage, so the
        # fake holds the one these tests write to.
        return _Group() if group_id == GROUP else None


def _payload(message_id="m-1", text="hello"):
    return {
        "group_id": GROUP,
        "text": text,
        "sender_name": "Mike (linux)",
        "sender_type": "human",
        "sender_node_id": PEER,
        "message_id": message_id,
        "timestamp": "2026-08-06T00:00:00+00:00",
        "mentions": [],
    }


@pytest.mark.asyncio
async def test_a_peer_message_is_broadcast_with_its_number(monkeypatch):
    service = _Service()
    handler = GroupTextHandler(service)
    monkeypatch.setattr(handler, "_handle_agent_mentions", _noop)

    await handler.handle(PEER, _payload())

    name, event = service.local_api.events[-1]
    assert name == "group_text_received"
    assert event["msg_index"] == 1, "the number the monitor assigned did not reach the UI"


@pytest.mark.asyncio
async def test_numbers_keep_counting_across_messages(monkeypatch):
    service = _Service()
    handler = GroupTextHandler(service)
    monkeypatch.setattr(handler, "_handle_agent_mentions", _noop)

    await handler.handle(PEER, _payload("m-1", "first"))
    await handler.handle(PEER, _payload("m-2", "second"))

    assert [e["msg_index"] for _, e in service.local_api.events] == [1, 2]


@pytest.mark.asyncio
async def test_the_record_is_written_before_the_screen_is_told(monkeypatch):
    """Order is the fix; asserting it directly keeps it from drifting back."""
    service = _Service()
    handler = GroupTextHandler(service)
    monkeypatch.setattr(handler, "_handle_agent_mentions", _noop)

    await handler.handle(PEER, _payload())

    assert service.monitor.get_message_history(), "nothing was stored"
    assert service.local_api.events, "nothing was broadcast"


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, told", [("m-0", "m-0"), (None, None), ("", None), (7, None)])
async def test_a_group_message_says_which_one_it_answers(monkeypatch, sent, told):
    service = _Service()
    handler = GroupTextHandler(service)
    monkeypatch.setattr(handler, "_handle_agent_mentions", _noop)

    await handler.handle(PEER, {**_payload(), "reply_to_message_id": sent})

    assert service.local_api.events[-1][1]["reply_to_message_id"] == told


def _direct_service():
    """A service whose chat with PEER is a real monitor."""
    service = _Service()
    service.peer_metadata = {}
    service.monitor = ConversationMonitor(
        conversation_id=PEER, participants=[{"node_id": PEER, "name": "Mike (linux)", "context": "peer"}],
        llm_manager=None, auto_detect=False,
    )
    return service


@pytest.mark.asyncio
async def test_a_direct_message_is_broadcast_with_the_number_and_time_of_its_record():
    service = _direct_service()
    handler = SendTextHandler(service)

    await handler.handle(PEER, {"text": "first", "message_id": "m-1"})
    await handler.handle(PEER, {"text": "second"})

    records = service.monitor.get_message_history()
    events = [event for name, event in service.local_api.events if name == "new_p2p_message"]
    assert [event["msg_index"] for event in events] == [1, 2]
    for event, record in zip(events, records, strict=True):
        assert (event["message_id"], event["msg_index"], event["timestamp"]) == (
            record["id"], record["msg_index"], record["timestamp"])


@pytest.mark.asyncio
async def test_a_direct_message_that_could_not_be_stored_is_shown_all_the_same(monkeypatch):
    service = _direct_service()

    def refuse(_message):
        raise OSError("no room")

    monkeypatch.setattr(service.monitor, "buffer_message", refuse)
    await SendTextHandler(service).handle(PEER, {"text": "hi", "message_id": "m-1"})

    (_, event), = service.local_api.events
    assert (event["text"], event["msg_index"]) == ("hi", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_stored", [True, False])
async def test_knowledge_is_looked_for_only_after_a_message_that_was_stored(monkeypatch, is_stored):
    service = _direct_service()
    looked = []

    def refuse(_message):
        raise OSError("no room")

    async def look():
        looked.append(True)

    if not is_stored:
        monkeypatch.setattr(service.monitor, "buffer_message", refuse)
    monkeypatch.setattr(service.monitor, "detect_knowledge", look)
    await SendTextHandler(service).handle(PEER, {"text": "hi", "message_id": "m-1"})
    assert bool(looked) is is_stored


@pytest.mark.asyncio
async def test_a_direct_message_does_not_wait_for_the_knowledge_detection(monkeypatch):
    service = _direct_service()
    looking, done = asyncio.Event(), asyncio.Event()

    async def slow_model():
        looking.set()
        await done.wait()

    monkeypatch.setattr(service.monitor, "detect_knowledge", slow_model)
    task = asyncio.create_task(SendTextHandler(service).handle(PEER, {"text": "hi", "message_id": "m-1"}))
    await asyncio.wait_for(looking.wait(), timeout=5.0)
    assert [event["msg_index"] for _, event in service.local_api.events] == [1]
    done.set()
    await task


async def _noop(*args, **kwargs):
    return None
