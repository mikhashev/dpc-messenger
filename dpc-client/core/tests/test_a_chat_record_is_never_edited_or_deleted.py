"""A message in a chat can be neither edited nor deleted, by anybody.

Test builds had an `edit` and a `delete` event. A peer on one still sends them, and a node that ran one
has them in its file: both are passed over, and the reactions and read marks beside them still count.

The collaborators are stubs; the service, the store, the handler and the local API are real.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from dpc_client_core import message_events
from dpc_client_core.action_ledger import ActionLedger
from dpc_client_core.local_api import ALLOWED_COMMANDS, LocalApiServer
from dpc_client_core.message_event_service import dm_wire_id
from dpc_client_core.message_events import EVENTS_FILE, EventRefused, EventStore
from dpc_client_core.message_handlers.message_event_handler import MessageEventHandler
from dpc_client_core.service import CoreService

from tests.test_a_reply_points_at_its_record_on_the_wire_and_in_the_store_and_events_reach_the_members import (
    FRIEND, GROUP, NODE, _Group, _Host,
)
from tests.test_an_external_agent_is_told_the_room_and_the_bridge_may_only_read_and_post import _FakeWS, _frames

THIRD = "dpc-node-" + "d" * 32
START = datetime.now(timezone.utc) - timedelta(hours=1)
WITHDRAWN = [("edit", {"text": "rewritten"}), ("delete", {})]


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(_Group, "members", [NODE, FRIEND, THIRD])
    return _Host(tmp_path)


def _event(kind, target, data, actor=FRIEND, n=0, conversation=GROUP):
    return {"event_id": f"{kind}-{actor[-1]}-{n}", "conversation_id": conversation, "event_type": kind,
            "target_message_id": target, "actor_node_id": actor,
            "timestamp": (START + timedelta(seconds=n)).isoformat(), "data": data}


def _reaction(n=0, **extra):
    return _event("reaction", "mine", {"emojis": ["x"]}, n=n, **extra)


def _read(n=0, **extra):
    return _event("read", "", {"up_to_msg_index": 2}, n=n, **extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, data", WITHDRAWN)
@pytest.mark.parametrize("actor, creator, target", [
    (THIRD, NODE, "theirs"), (FRIEND, NODE, "theirs"), (FRIEND, FRIEND, "mine"),
], ids=["a-member", "the-author", "the-creator"])
async def test_an_edit_or_a_deletion_is_refused_whoever_sends_it(
        host, tmp_path, monkeypatch, kind, data, actor, creator, target):
    monkeypatch.setattr(_Group, "created_by", creator)
    event = _event(kind, target, data, actor=actor)

    assert await host.message_events.receive(actor, {"conversation_id": GROUP, "events": [event]}) == 0

    assert await CoreService.get_message_events(host, GROUP) == {
        "status": "success", "conversation_id": GROUP, "reactions": {}, "reads": {}}
    assert host.local_api.events == [] and not (tmp_path / EVENTS_FILE).exists()
    with pytest.raises(EventRefused, match="unknown event type"):
        message_events.check_shape(event, GROUP)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, data", WITHDRAWN)
async def test_neither_side_of_a_direct_chat_edits_or_deletes(host, kind, data):
    wire = dm_wire_id(NODE, FRIEND)
    event = _event(kind, "theirs", data, conversation=wire)

    assert await host.message_events.receive(FRIEND, {"conversation_id": wire, "events": [event]}) == 0
    assert (await host.message_events.make(FRIEND, kind, "mine", data))["status"] == "error"
    assert host.local_api.events == [] and host.p2p_manager.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [1, -1], ids=["refused-first", "refused-last"])
async def test_the_other_events_of_a_frame_count_and_the_refused_ones_do_not_flood_the_log(host, caplog, order):
    withdrawn = [_event(kind, "theirs", data, n=n) for n in range(50) for kind, data in WITHDRAWN]
    frame = (withdrawn + [_reaction(), _read()])[::order]

    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.message_event_service"):
        await MessageEventHandler(host).handle(FRIEND, {"conversation_id": GROUP, "events": frame})

    state = await CoreService.get_message_events(host, GROUP)
    assert state["reactions"]["mine"][FRIEND]["emojis"] == ["x"] and state["reads"][FRIEND]["up_to_msg_index"] == 2
    assert {payload["event"]["event_type"] for _, payload in host.local_api.events} == {"reaction", "read"}
    line, = [r for r in caplog.records if r.name == "dpc_client_core.message_event_service"]
    assert line.levelno == logging.DEBUG and "100" in line.getMessage()


def _old_file(tmp_path):
    kept = [_reaction(n=1), _read(n=3)]
    lines = [_event("edit", "theirs", {"text": "v1"}, n=0), kept[0], _event("delete", "mine", {}, n=2), kept[1],
             _event("edit", "theirs", {"text": "v2"}, n=4)]
    (tmp_path / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in lines), encoding="utf-8")
    return kept


def test_a_file_of_a_test_build_loads_its_reactions_and_reads_alone_and_quietly(tmp_path, caplog):
    kept = _old_file(tmp_path)

    store = EventStore(GROUP, tmp_path)

    assert store.all_events() == kept
    assert set(store.state()) == {"reactions", "reads"}
    assert store.state()["reactions"]["mine"][FRIEND]["emojis"] == ["x"]
    assert store.state()["reads"][FRIEND]["up_to_msg_index"] == 2
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("bound, lines", [(3, 2), (4, 5)], ids=["at-the-bound", "under-it"])
def test_the_lines_of_a_test_build_count_as_superseded(tmp_path, monkeypatch, bound, lines):
    kept = _old_file(tmp_path)
    monkeypatch.setattr(message_events, "COMPACT_AFTER", bound)

    EventStore(GROUP, tmp_path)

    held = [json.loads(x) for x in (tmp_path / EVENTS_FILE).read_text(encoding="utf-8").splitlines()]
    assert len(held) == lines
    assert [e for e in held if e["event_type"] in ("reaction", "read")] == kept


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["edit_message", "delete_message"])
async def test_the_local_api_has_no_command_that_edits_or_deletes_a_message(tmp_path, command):
    assert command not in ALLOWED_COMMANDS and not hasattr(CoreService, command)
    server = LocalApiServer(object(), port=0, action_ledger=ActionLedger(tmp_path / "ledger"))
    server._auth_token = "tok"
    ws = _FakeWS(_frames("ui", (command, {"conversation_id": GROUP, "message_id": "mine", "text": "x"})))
    await server._handler(ws)
    answer, = [m for m in ws.sent if m.get("id") == "c0"]
    assert answer["status"] == "ERROR" and "Unknown" in json.dumps(answer)
