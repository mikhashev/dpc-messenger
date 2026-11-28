"""The history gate refuses a live record this node cannot check.

`[history] reject_unsigned` closed only the synced paths: a merge, an import,
a repair refused a record with no signature (or one over a preimage this
build cannot recompute) and kept it as a rejected record, while the same
record arriving live as a GROUP_TEXT was stored `legacy` whatever the setting
said — the gate closed the path where a record reaches the person late and
left open the one where it reaches the agents at once. With the setting on,
the live path now refuses both classes too, keeps them as rejected records
(reasons `unsigned` and `unknown_preimage`) and shows the red row; with it off
(the default) nothing changes. One reader of the setting serves both paths
(`reject_unsigned_is_on`), and a service without settings — every older test
double — reads off.

The harness is the live-refusal file's
(test_a_refused_live_record_is_kept_and_shown_and_never_enters_history),
with the receiver carrying a settings object as the merge tests' `_Settings`
(test_a_refusal_on_the_one_to_one_import_route_is_kept_with_its_deliverer).
"""

import logging

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from dpc_protocol.commit_integrity import CommitSigner
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.message_signing import PREIMAGE_VERSION
from dpc_client_core import rejected_records
from dpc_client_core.conversation_monitor import (
    ConversationMonitor, reject_unsigned_is_on,
)
from dpc_client_core.message_handlers.group_handler import GroupTextHandler


GROUP = "group-1234"
RELAY = "dpc-node-86cdcd262c7f81bb58f48adbccdc86e3"
SELF = "dpc-node-" + "5" * 32
OUTSIDER = "dpc-node-" + "7" * 32
TIMESTAMP = "2026-11-28T00:00:00+00:00"
HANDLER_LOGGER = "dpc_client_core.message_handlers.GroupTextHandler"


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


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _P2P:
    """The transport: nothing is ever answered back, and the test can see it."""

    def __init__(self, node_id):
        self.node_id = node_id
        self.peers = {}
        self.sent = []

    async def send_message_to_peer(self, node_id, message):
        self.sent.append((node_id, message))


class _Receiver:
    """The far side: a real monitor, a real handler; stubbed collaborators.

    Built with no `settings` attribute at all unless the test passes one —
    the shape of every older test double — so the handler's gate reads off
    exactly as it does for them.
    """

    def __init__(self, node_id, author_node_id, monkeypatch, settings=None):
        self.node_id = node_id
        self.p2p_manager = _P2P(node_id)
        self.group_manager = self
        self.members = [node_id, author_node_id]
        self.local_api = _Api()
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        if settings is not None:
            self.settings = settings
        monkeypatch.setattr(ConversationMonitor, "save_history", lambda self: True)
        # A legacy arrival has no signature fields, so the receiver mints a
        # hash and would reach for the machine's own key: nothing here reads a
        # signature, and ~/.dpc stays untouched.
        monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)

    def get_group(self, group_id):
        if group_id != GROUP:
            return None
        return type("Group", (), {"group_id": GROUP, "members": self.members,
                                  "agents": {}})()

    def _get_or_create_conversation_monitor(self, conversation_id):
        if conversation_id not in self.conversation_monitors:
            self.conversation_monitors[conversation_id] = ConversationMonitor(
                conversation_id=conversation_id,
                participants=[{"node_id": self.node_id, "name": "self", "context": "local"}],
                llm_manager=None,
            )
        return self.conversation_monitors[conversation_id]


def _author_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_id = generate_node_id(key.public_key())
    return node_id, key


def _unsigned_payload(author_node_id, text="no mentions here"):
    """A GROUP_TEXT with no signature fields: a node that predates ADR-036."""
    return {
        "group_id": GROUP, "text": text, "sender_name": "Mike (linux)",
        "sender_type": "human", "sender_node_id": author_node_id, "agent_owner": None,
        "message_id": "m-live-1", "timestamp": TIMESTAMP, "mentions": [],
    }


def _unknown_preimage_payload(author_node_id, key):
    """A GROUP_TEXT signed over a preimage this build cannot recompute."""
    payload = {
        "group_id": GROUP, "text": "no mentions here", "sender_name": "Mike (linux)",
        "sender_type": "human", "sender_node_id": author_node_id, "agent_owner": None,
        "message_id": "m-live-1", "timestamp": TIMESTAMP, "mentions": [],
        # Present and honestly made, so the refusal is the version's alone: the
        # branch refuses before any hash is recomputed or signature checked.
        "content_hash": "ab" * 32,
        "signature": CommitSigner(author_node_id, key).sign_commit("ab" * 32),
        "signer_node_id": author_node_id,
        "preimage_version": "dptp-msg-v99",
    }
    assert "dptp-msg-v99" != PREIMAGE_VERSION
    return payload


async def _receive(payload, receiver):
    """One GROUP_TEXT through the real handler, on a receiver already holding
    the group's monitor (as a group this node keeps always is)."""
    receiver._get_or_create_conversation_monitor(GROUP)
    await GroupTextHandler(service=receiver).handle(RELAY, payload)
    return receiver


def _one_row(store):
    rows = store.for_conversation(GROUP)
    assert len(rows) == 1, f"exactly one store row, not {len(rows)}"
    return rows[0]


def _rejected_events(receiver):
    return [payload for name, payload in receiver.local_api.events
            if name == rejected_records.UI_EVENT]


# ---------------------------------------------------------------------------
# The gate on: both classes the verdict `legacy` named are refused, kept and
# shown — the same promise the synced routes already made.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_on_the_live_route_a_frame_with_no_signature_is_refused_and_kept(
        tmp_path, monkeypatch, store, caplog):
    author_node_id, key = _author_key()
    payload = _unsigned_payload(author_node_id)
    caplog.set_level(logging.WARNING, logger=HANDLER_LOGGER)
    receiver = _Receiver(RELAY, author_node_id, monkeypatch, settings=_Settings(True))

    await _receive(payload, receiver)

    row = _one_row(store)
    assert row["reason"] == "unsigned"
    assert row["live_count"] == 1 and row["sync_count"] == 0, "arrived live"
    assert row["transport_node_id"] == RELAY, "the row names the member that delivered it"
    assert row["claimed_sender_node_id"] == author_node_id, (
        "the claimed author is the record's say-so, unchanged")
    assert row["record_id"] == "m-live-1"
    assert row["text"] == payload["text"]
    events = _rejected_events(receiver)
    assert len(events) == 1, f"one UI event, not {len(events)}"
    assert events[0] == row, "the event carries the row the store kept"
    assert receiver.conversation_monitors[GROUP].message_history == [], (
        "the refused record never entered the history")
    assert receiver.p2p_manager.sent == [], "nothing was answered or relayed"
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("m-live-1" in w for w in warnings), "one warning names the record's id"
    assert all(payload["text"] not in w for w in warnings), "the record's text is nowhere in the log"


@pytest.mark.asyncio
async def test_on_the_live_route_a_frame_over_an_unknown_preimage_is_refused_and_kept(
        tmp_path, monkeypatch, store, caplog):
    author_node_id, key = _author_key()
    payload = _unknown_preimage_payload(author_node_id, key)
    caplog.set_level(logging.WARNING, logger=HANDLER_LOGGER)
    receiver = _Receiver(RELAY, author_node_id, monkeypatch, settings=_Settings(True))

    await _receive(payload, receiver)

    row = _one_row(store)
    assert row["reason"] == "unknown_preimage"
    assert row["live_count"] == 1 and row["sync_count"] == 0
    assert row["transport_node_id"] == RELAY
    assert row["claimed_sender_node_id"] == author_node_id
    assert row["preimage_version"] == "dptp-msg-v99"
    assert row["text"] == payload["text"]
    events = _rejected_events(receiver)
    assert len(events) == 1 and events[0] == row
    assert receiver.conversation_monitors[GROUP].message_history == []
    assert receiver.p2p_manager.sent == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("m-live-1" in w for w in warnings)
    assert all(payload["text"] not in w for w in warnings)


# ---------------------------------------------------------------------------
# The gate off — and a service with no settings at all: both frames stay what
# they were, `legacy`, stored with the transport as the author.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_the_gate_off_a_frame_with_no_signature_is_stored_legacy_as_today(
        tmp_path, monkeypatch, store):
    author_node_id, key = _author_key()
    payload = _unsigned_payload(author_node_id)
    for settings in (_Settings(False), None):  # off explicitly, and no settings at all
        receiver = _Receiver(RELAY, author_node_id, monkeypatch, settings=settings)
        await _receive(payload, receiver)

        assert store.for_conversation(GROUP) == [], "no row"
        assert _rejected_events(receiver) == [], "no event"
        history = receiver.conversation_monitors[GROUP].message_history
        assert [m["id"] for m in history] == ["m-live-1"], "stored, as it always was"
        assert history[0]["verification"] == "legacy"
        assert history[0]["sender_node_id"] == RELAY, (
            "the author falls back to the transport, the legacy rule")


@pytest.mark.asyncio
async def test_with_the_gate_off_a_frame_over_an_unknown_preimage_is_stored_legacy_as_today(
        tmp_path, monkeypatch, store):
    author_node_id, key = _author_key()
    payload = _unknown_preimage_payload(author_node_id, key)
    receiver = _Receiver(RELAY, author_node_id, monkeypatch, settings=_Settings(False))

    await _receive(payload, receiver)

    assert store.for_conversation(GROUP) == []
    assert _rejected_events(receiver) == []
    history = receiver.conversation_monitors[GROUP].message_history
    assert [m["id"] for m in history] == ["m-live-1"]
    assert history[0]["verification"] == "legacy"
    assert history[0]["sender_node_id"] == RELAY


# ---------------------------------------------------------------------------
# The member gate holds for these reasons too: a stranger's handover is no row.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_on_the_live_route_an_unsigned_frame_from_outside_the_group_makes_no_row(
        tmp_path, monkeypatch, store, caplog):
    author_node_id, key = _author_key()
    payload = _unsigned_payload(author_node_id)
    caplog.set_level(logging.WARNING, logger=HANDLER_LOGGER)
    receiver = _Receiver(SELF, author_node_id, monkeypatch, settings=_Settings(True))
    receiver._get_or_create_conversation_monitor(GROUP)

    await GroupTextHandler(service=receiver).handle(OUTSIDER, payload)

    assert store.for_conversation(GROUP) == [], "no row for a stranger's handover"
    assert receiver.local_api.events == [], "and nothing to the chat about it"
    drops = [r.getMessage() for r in caplog.records if "not a member" in r.getMessage()]
    assert len(drops) == 1, "one warning, naming the node and the id"
    assert OUTSIDER[:20] in drops[0] and "m-live-1" in drops[0]
    assert all(payload["text"] not in (r.getMessage() or "") for r in caplog.records)
    assert receiver.conversation_monitors[GROUP].message_history == []


# ---------------------------------------------------------------------------
# Not news twice: a copy of a record this node already holds makes no row.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_unsigned_frame_identical_to_a_held_record_is_not_news_twice(
        tmp_path, monkeypatch, store):
    author_node_id, key = _author_key()
    payload = _unsigned_payload(author_node_id)
    settings = _Settings(False)
    receiver = _Receiver(RELAY, author_node_id, monkeypatch, settings=settings)

    await _receive(payload, receiver)  # gate off: stored as today
    assert receiver.conversation_monitors[GROUP].message_history, "the premise: it is held"

    settings._reject = True  # the gate comes on; nothing else is cleared
    await GroupTextHandler(service=receiver).handle(RELAY, dict(payload))

    assert store.for_conversation(GROUP) == [], (
        "a refused copy of a record this node holds is not news twice")
    assert _rejected_events(receiver) == []
    history = receiver.conversation_monitors[GROUP].message_history
    assert [m["id"] for m in history] == ["m-live-1"], "the held record stands alone"


# ---------------------------------------------------------------------------
# The one reader of the setting, shared by both paths.
# ---------------------------------------------------------------------------

class _RaisingSettings:
    def get_reject_unsigned_history(self):
        raise RuntimeError("the config is unreadable")


def test_reject_unsigned_is_on_reads_the_setting_and_failing_is_off():
    assert reject_unsigned_is_on(None) is False
    assert reject_unsigned_is_on(object()) is False, "no getter reads off"
    assert reject_unsigned_is_on(_RaisingSettings()) is False, "a raising getter reads off"
    assert reject_unsigned_is_on(_Settings(True)) is True
    assert reject_unsigned_is_on(_Settings(False)) is False
