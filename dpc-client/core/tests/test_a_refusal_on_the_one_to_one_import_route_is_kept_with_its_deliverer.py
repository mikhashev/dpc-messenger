"""A refusal on the 1:1 import route is kept, with the node that delivered it.

`import_history` is the replacing path a 1:1 chat uses (CHAT_HISTORY_RESPONSE
through `ChatHistoryResponseHandler`): it verified each record through
`_verify_incoming` and refused failures with a count and a WARNING, and kept
nothing — the 1:1 chat had no red rows at all, while the group routes kept
every refusal. Now the refused records of an import are kept in the
rejected-records store (arrived `sync`, the delivering node named) in ONE
`record_many`, left in `last_import_recorded`, and told to the open chat as
one `group_record_rejected` event per row — the wire name is the group's; a
1:1 chat refuses records too.

A wholly refused import leaves its rows as well: the rows are kept before the
«none passed» return. The harness is the merge file's
(test_a_refusal_on_the_chat_history_route_names_its_deliverer_too), adapted to
a 1:1 monitor keyed by the sender's node id.
"""

import types

import pytest

from dpc_client_core import rejected_records
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.message_handlers.chat_history_handlers import (
    ChatHistoryResponseHandler,
    HistoryRequestRegistry,
)

PEER = "dpc-node-" + "b" * 32   # Bob: the other end, and the deliverer
SELF = "dpc-node-" + "d" * 32


@pytest.fixture
def store(tmp_path):
    """The process-wide store, on the test's own folder, for this test only."""
    installed = rejected_records.RejectedRecordStore(
        tmp_path / "rejected-records" / rejected_records.FILE_NAME)
    rejected_records.set_store(installed)
    yield installed
    rejected_records.set_store(None)


class _Settings:
    def __init__(self, reject):
        self._reject = reject

    def get_reject_unsigned_history(self) -> bool:
        return self._reject


def _one_to_one(tmp_path, settings=None):
    """A 1:1 monitor as knowledge_service._build_participants builds it: the
    conversation is keyed by the other node, and `participants[0]` is this
    node."""
    m = ConversationMonitor(
        conversation_id=PEER,
        participants=[
            {"node_id": SELF, "name": "User", "context": "local"},
            {"node_id": PEER, "name": "Peer", "context": "peer"},
        ],
        llm_manager=None,
        settings=settings,
    )
    m._get_history_path = lambda: tmp_path / PEER / "history.json"
    return m


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


def _service(monitor):
    service = types.SimpleNamespace(
        conversation_monitors={PEER: monitor},
        group_manager=types.SimpleNamespace(get_group=lambda gid: None),
        local_api=_Api(),
        history_requests=HistoryRequestRegistry(),
    )
    return service


@pytest.mark.asyncio
async def test_a_refused_record_of_an_import_is_kept_with_its_deliverer(
        tmp_path, store):
    """One event per kept row, the sender named, arrived `sync` — the same
    promise the group routes make, on the route that replaces the history."""
    monitor = _one_to_one(tmp_path, settings=_Settings(True))
    service = _service(monitor)
    service.history_requests.note(PEER, "chat-1", "r-1")

    await ChatHistoryResponseHandler(service).handle(PEER, {
        "conversation_id": "chat-1",   # not a group id: the 1:1 branch
        "request_id": "r-1",
        "messages": [
            {"id": "bad-1", "role": "user", "content": "no signature"},
            {"id": "bad-2", "role": "user", "content": "no signature either"},
        ],
    })

    rows = store.for_conversation(PEER)
    assert [row["record_id"] for row in rows] == ["bad-1", "bad-2"]
    assert all(row["reason"] == "unsigned" for row in rows)
    assert all(row["sync_count"] == 1 for row in rows)
    assert all(row["transport_node_id"] == PEER for row in rows), (
        "the row names the node that handed the batch over"
    )
    red = [payload for name, payload in service.local_api.events
           if name == rejected_records.UI_EVENT]
    assert len(red) == 2, "one event per kept row"
    assert red == monitor.last_import_recorded
    assert any(name == "history_restored" for name, _ in service.local_api.events), (
        "the route's own broadcast is unchanged"
    )


@pytest.mark.asyncio
async def test_an_import_where_nothing_passes_still_leaves_its_rows(
        tmp_path, store):
    """The rows are kept before the «none passed» return: a wholly refused
    import used to leave nothing, and a peer could rewrite a 1:1 history with
    forgeries no red row would ever name."""
    monitor = _one_to_one(tmp_path, settings=_Settings(True))
    service = _service(monitor)
    service.history_requests.note(PEER, "chat-1", "r-2")
    assert monitor.add_message_with_id(
        {"id": "mine-1", "role": "user", "content": "mine"}) == "added"

    await ChatHistoryResponseHandler(service).handle(PEER, {
        "conversation_id": "chat-1",
        "request_id": "r-2",
        "messages": [{"id": "bad-1", "role": "user", "content": "forged"}],
    })

    rows = store.for_conversation(PEER)
    assert len(rows) == 1
    assert rows[0]["record_id"] == "bad-1"
    assert rows[0]["transport_node_id"] == PEER
    red = [payload for name, payload in service.local_api.events
           if name == rejected_records.UI_EVENT]
    assert red == [rows[0]], "the wholly refused import still tells the chat"
    assert [m["content"] for m in monitor.message_history] == ["mine"], (
        "the local history was not replaced by the refused records"
    )





def test_a_refused_copy_of_a_record_this_node_already_holds_is_not_rowed_on_import(
        tmp_path, store):
    """Rule B on the third route: a legacy record the monitor already holds,
    refused only because `reject_unsigned` is on, makes no row — the record
    stands in the history it keeps."""
    monitor = _one_to_one(tmp_path, settings=_Settings(True))
    held = {"id": "m-1", "role": "user", "content": "the plan stands",
            "sender_node_id": PEER, "sender_name": "Peer",
            "timestamp": "2026-11-28T00:00:00+00:00"}
    assert monitor.add_message_with_id(dict(held)) == "added"

    monitor.import_history([dict(held)], transport_node_id=PEER)

    assert store.for_conversation(PEER) == [], "not news twice, on this route too"
    assert monitor.last_import_recorded == []
    assert [m["id"] for m in monitor.message_history] == ["m-1"]


def test_the_batches_refusals_cost_one_write(tmp_path, store, monkeypatch):
    """One `record_many` for the whole import, as the merge route: a batch of
    N refusals is one write of the live file."""
    writes = []
    original = rejected_records._write_live_file
    monkeypatch.setattr(
        rejected_records, "_write_live_file",
        lambda path, records: (writes.append(path), original(path, records))[1],
    )
    monitor = _one_to_one(tmp_path, settings=_Settings(True))

    monitor.import_history(
        [{"id": f"bad-{i}", "role": "user", "content": "no signature"} for i in range(3)],
        transport_node_id=PEER,
    )

    assert len(writes) == 1, f"one write for the whole batch, not {len(writes)}"
    assert [row["record_id"] for row in monitor.last_import_recorded] == [
        "bad-0", "bad-1", "bad-2"]
