"""What a peer can make this node keep with MESSAGE_EVENT.

A made-up conversation makes nothing here, a direct chat's events never reach the disk, only an
event's own fields are kept, and reactions to records that do not exist run into a bound.
The service and the store are real; the collaborators are stubs.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from dpc_client_core import message_events
from dpc_client_core.message_event_service import MessageEventService, dm_wire_id
from dpc_client_core.message_events import APPLIED, EventRefused, EventStore

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
THIRD = "dpc-node-" + "c" * 32
GROUP = "group-0123456789ab"
WIRE = dm_wire_id(ME, PEER)
START = datetime.now(timezone.utc) - timedelta(hours=1)


class _Host:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.made = {}
        self.told = []
        group = SimpleNamespace(members=[ME, PEER], created_by=ME)
        self.group_manager = SimpleNamespace(get_group=lambda cid: group if cid == GROUP else None)
        self.p2p_manager = SimpleNamespace(node_id=ME, peers={})
        self.local_api = SimpleNamespace(broadcast_event=self._tell)
        self.message_events = MessageEventService(self)

    async def _tell(self, name, payload):
        self.told.append(payload)

    def _get_or_create_conversation_monitor(self, cid):
        directory = self.tmp / cid
        return self.made.setdefault(cid, SimpleNamespace(
            _get_conversation_dir=lambda: directory,
            get_message_history=lambda: [{"id": "held", "sender_node_id": ME}]))


@pytest.fixture
def host(tmp_path):
    return _Host(tmp_path)


def _reaction(conversation, target, n=0, actor=PEER, **extra):
    return {"event_id": f"e{n}", "conversation_id": conversation, "event_type": "reaction",
            "target_message_id": target, "actor_node_id": actor,
            "timestamp": (START + timedelta(seconds=n)).isoformat(), "data": {"emojis": ["x"]}, **extra}


def _files(tmp_path):
    return list(tmp_path.rglob("message_events*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [THIRD, PEER, ME, "group-unknown", "", "x", None, 5, "dm:", f"dm:{ME}:{ME}"])
async def test_a_conversation_that_is_not_this_chats_name_makes_nothing_here(host, tmp_path, name):
    batch = [_reaction(name, "held"), _reaction(dm_wire_id(ME, THIRD), "held", 1)]
    assert await host.message_events.receive(PEER, {"conversation_id": name, "events": batch}) == 0
    assert host.made == {} and host.message_events._stores == {} and _files(tmp_path) == []


@pytest.mark.asyncio
async def test_a_node_outside_the_group_hands_over_nothing_in_it(host):
    batch = [_reaction(GROUP, "held")]
    assert await host.message_events.receive(THIRD, {"conversation_id": GROUP, "events": batch}) == 0
    assert host.made == {}
    assert await host.message_events.receive(PEER, {"conversation_id": GROUP, "events": batch}) == 1


@pytest.mark.asyncio
async def test_a_direct_chats_event_counts_and_is_not_written_and_a_groups_is(host, tmp_path):
    assert await host.message_events.receive(PEER, {"conversation_id": WIRE, "events": [_reaction(WIRE, "held")]}) == 1
    assert host.message_events.state(PEER)["reactions"]["held"][PEER]["emojis"] == ["x"]
    assert _files(tmp_path) == []

    assert await host.message_events.receive(PEER, {"conversation_id": GROUP, "events": [_reaction(GROUP, "held")]}) == 1
    assert [f.parent.name for f in _files(tmp_path)] == [GROUP]


@pytest.mark.asyncio
async def test_only_an_events_own_fields_reach_the_store_the_disk_and_the_ui(host, tmp_path):
    event = _reaction(GROUP, "held", junk="x" * 1000)
    event["data"]["junk"] = "y" * 1000
    assert await host.message_events.receive(PEER, {"conversation_id": GROUP, "events": [event]}) == 1
    (file,) = _files(tmp_path)
    assert "junk" not in file.read_text(encoding="utf-8")
    assert "junk" not in json.dumps(host.told)


@pytest.mark.parametrize("field, value", [("signature", ["x"]), ("signature", "x" * 2049), ("event_hash", 5),
                                          ("event_preimage_version", "v" * 129)])
def test_a_malformed_signature_field_is_refused(field, value):
    with pytest.raises(EventRefused):
        message_events.check_shape(_reaction(GROUP, "held", **{field: value}), GROUP)
    assert message_events.check_shape(_reaction(GROUP, "held", **{field: "x"}), GROUP)[field] == "x"


def test_a_read_mark_past_any_real_index_is_refused():
    with pytest.raises(EventRefused):
        message_events.clean_data("read", {"up_to_msg_index": 2 ** 53}, "")
    assert message_events.clean_data("read", {"up_to_msg_index": 2 ** 53 - 1}, "")


def _rules(held):
    return dict(is_member=lambda actor: True, author_of=lambda m: ME if m in held else None)


def test_reactions_to_records_not_held_stop_at_the_bound_and_go_on_once_the_records_came(monkeypatch):
    monkeypatch.setattr(message_events, "MAX_UNHELD_REACTIONS", 3)
    held = {"held"}
    store = EventStore(GROUP)
    for n in range(3):
        assert store.apply(_reaction(GROUP, f"later-{n}", n), **_rules(held)) == APPLIED
    with pytest.raises(EventRefused):
        store.apply(_reaction(GROUP, "one-more", 3), **_rules(held))
    # a held record, a changed reaction to a counted one and another member are not stopped by it
    assert store.apply(_reaction(GROUP, "held", 4), **_rules(held)) == APPLIED
    assert store.apply(_reaction(GROUP, "later-0", 5), **_rules(held)) == APPLIED
    assert store.apply(_reaction(GROUP, "one-more", 6, actor=THIRD), **_rules(held)) == APPLIED

    held.add("later-1")
    assert store.apply(_reaction(GROUP, "one-more", 7), **_rules(held)) == APPLIED


def test_a_file_full_of_replaced_events_is_rewritten_to_the_ones_that_count(tmp_path, monkeypatch):
    monkeypatch.setattr(message_events, "COMPACT_AFTER", 5)
    store = EventStore(GROUP, tmp_path)
    for n in range(5):
        store.apply(_reaction(GROUP, "held", n), **_rules({"held"}))
    file = tmp_path / message_events.EVENTS_FILE

    EventStore(GROUP, tmp_path)
    assert len(file.read_text(encoding="utf-8").splitlines()) == 5  # four replaced: under the bound

    store.apply(_reaction(GROUP, "held", 9), **_rules({"held"}))
    again = EventStore(GROUP, tmp_path)
    assert len(file.read_text(encoding="utf-8").splitlines()) == 1
    assert again.state() == store.state() == EventStore(GROUP, tmp_path).state()
    assert [f.name for f in _files(tmp_path)] == [message_events.EVENTS_FILE]
