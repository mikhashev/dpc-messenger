"""A group text must be persisted to disk before it is relayed to peers.

`GroupTextHandler.handle` previously relayed incoming `GROUP_TEXT` frames to
connected group members before calling `monitor.on_message` and `save_history()`.
A process stop between relay and save left a peer holding the first record
while this node's disk held nothing, so a later rewrite under the same
`message_id` passed `held_copy_conflicts` and both dedups.

Real `GroupTextHandler`, real disk-backed `ConversationMonitor` (real
`save_history()` writing `history.json` under `tmp_path`), real RSA keys with
`CommitSigner`, and `RejectedRecordStore`.
"""

import asyncio
import datetime
import errno
import json
import logging
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from dpc_protocol import commit_integrity
from dpc_protocol.commit_integrity import CommitSigner
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.message_signing import PREIMAGE_VERSION, message_content_hash
from dpc_client_core import conversation_monitor as conversation_monitor_mod
from dpc_client_core import rejected_records
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.message_handlers.group_handler import GroupTextHandler


GROUP = "group-1234"
RELAY = "dpc-node-" + "1" * 32
EDGE = "dpc-node-" + "2" * 32
TIMESTAMP = "2026-11-30T12:00:00+00:00"


class _ProcessStopped(BaseException):
    """Simulates an abrupt process stop during relay (not caught by except Exception)."""


class _Firewall:
    def __init__(self, *blocked):
        self.blocked = set(blocked)

    def is_blocked(self, node_id):
        return node_id in self.blocked


class _Api:
    def __init__(self):
        self.events = []
        self.on_broadcast = None

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))
        if self.on_broadcast is not None:
            self.on_broadcast(name, payload)


class _P2P:
    def __init__(self, node_id, peers=()):
        self.node_id = node_id
        self.peers = {peer_id: object() for peer_id in peers}
        self.sent = []
        self.edge_received = []
        self.stop_on_relay = False
        self.on_send = None
        self.on_send_async = None

    async def send_message_to_peer(self, node_id, message):
        self.sent.append((node_id, message))
        if message.get("command") == "GROUP_TEXT":
            self.edge_received.append(message["payload"]["text"])
        if self.on_send is not None:
            self.on_send(node_id, message)
        if self.on_send_async is not None:
            await self.on_send_async(node_id, message)
        if self.stop_on_relay:
            self.stop_on_relay = False
            raise _ProcessStopped("process stopped mid-relay")


class _ReceiverOnDisk:
    """Real ConversationMonitor backed by history.json in tmp_path."""

    def __init__(self, node_id, members, monkeypatch, history_path, *,
                 peers=(), blocked=()):
        self.node_id = node_id
        self.p2p_manager = _P2P(node_id, peers=peers)
        self.group_manager = self
        self.members = list(members)
        self.local_api = _Api()
        self.firewall = _Firewall(*blocked)
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        self._history_path = history_path
        monkeypatch.setattr(
            ConversationMonitor, "consolidate_split_stores", lambda self: {"merged": 0}
        )
        monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)

    def get_group(self, group_id):
        if group_id != GROUP:
            return None
        return SimpleNamespace(group_id=GROUP, members=self.members, agents={})

    def _get_or_create_conversation_monitor(self, conversation_id):
        if conversation_id not in self.conversation_monitors:
            monitor = ConversationMonitor(
                conversation_id=conversation_id,
                participants=[{"node_id": self.node_id, "name": "self", "context": "local"}],
                llm_manager=None,
            )
            monitor._get_history_path = lambda: self._history_path
            self.conversation_monitors[conversation_id] = monitor
            monitor.load_history()
        return self.conversation_monitors[conversation_id]


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Isolate home/DPC paths under tmp_path before RejectedRecordStore binds."""
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("DPC_HOME", str(tmp_path / "home" / ".dpc"))
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    monkeypatch.setattr(rejected_records, "DPC_HOME_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def store(isolated_home):
    """Per-test rejected-records store under tmp_path."""
    installed = rejected_records.RejectedRecordStore(
        isolated_home / "rejected-records" / rejected_records.FILE_NAME
    )
    rejected_records.set_store(installed)
    yield installed
    rejected_records.set_store(None)


@pytest.fixture
def author(isolated_home):
    """Real RSA identity with certificate cached under tmp_path/peers."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_id = generate_node_id(key.public_key())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    peers_dir = isolated_home / "peers"
    peers_dir.mkdir(parents=True, exist_ok=True)
    (peers_dir / f"{node_id}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return node_id, CommitSigner(node_id, key)


def _signed_payload(author_node_id, signer, text, *, message_id="m-1"):
    payload = {
        "group_id": GROUP,
        "text": text,
        "sender_name": "Mike (linux)",
        "sender_type": "human",
        "sender_node_id": author_node_id,
        "agent_owner": None,
        "message_id": message_id,
        "timestamp": TIMESTAMP,
        "mentions": [],
    }
    payload["content_hash"] = message_content_hash(
        conversation_id=GROUP,
        message_id=message_id,
        sender_node_id=author_node_id,
        sender_name="Mike (linux)",
        sender_type="human",
        agent_owner=None,
        timestamp=TIMESTAMP,
        content=text,
        tool_calls=None,
    )
    payload["signature"] = signer.sign_commit(payload["content_hash"])
    payload["signer_node_id"] = author_node_id
    payload["preimage_version"] = PREIMAGE_VERSION
    return payload


def _read_disk_messages(history_path):
    return json.loads(history_path.read_text(encoding="utf-8"))["messages"]


@pytest.mark.asyncio
async def test_a_stop_during_relay_leaves_the_first_copy_on_disk_so_a_rewrite_is_a_conflict(
    tmp_path, monkeypatch, store, author
):
    author_id, signer = author
    history_path = tmp_path / "on-disk" / "history.json"
    receiver = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path, peers=[EDGE]
    )
    receiver.p2p_manager.stop_on_relay = True

    first = _signed_payload(author_id, signer, "transfer approved", message_id="m-1")
    rewrite = _signed_payload(author_id, signer, "transfer denied", message_id="m-1")

    with pytest.raises(_ProcessStopped):
        await GroupTextHandler(service=receiver).handle(author_id, first)

    # Simulate restart: clear volatile in-memory monitor and dedup set.
    receiver.conversation_monitors.clear()
    receiver._processed_message_ids.clear()

    await GroupTextHandler(service=receiver).handle(author_id, rewrite)

    assert receiver.p2p_manager.edge_received == ["transfer approved"]
    assert "transfer denied" not in receiver.p2p_manager.edge_received

    rows = store.for_conversation(GROUP)
    assert len(rows) == 1
    assert rows[0]["reason"] == "conflict"
    assert rows[0]["text"] == "transfer denied"

    assert history_path.exists()
    disk_messages = _read_disk_messages(history_path)
    assert [m["id"] for m in disk_messages] == ["m-1"]
    assert disk_messages[0]["content"] == "transfer approved"

    monitor = receiver.conversation_monitors[GROUP]
    assert [m["id"] for m in monitor.message_history] == ["m-1"]
    assert monitor.message_history[0]["content"] == "transfer approved"


@pytest.mark.asyncio
async def test_a_group_text_is_persisted_before_it_is_relayed_and_numbered_on_broadcast(
    tmp_path, monkeypatch, store, author
):
    author_id, signer = author
    history_path = tmp_path / "on-disk" / "history.json"
    receiver = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path, peers=[EDGE]
    )

    call_order = []
    disk_ids_at_broadcast = []
    disk_ids_at_relay = []

    orig_save = ConversationMonitor.save_history

    def spy_save(self):
        call_order.append("save_history")
        return orig_save(self)

    monkeypatch.setattr(ConversationMonitor, "save_history", spy_save)

    def on_broadcast(name, _payload):
        if name == "group_text_received":
            call_order.append("broadcast")
            if history_path.exists():
                disk_ids_at_broadcast.extend(m["id"] for m in _read_disk_messages(history_path))

    def on_send(_peer_id, message):
        if message.get("command") == "GROUP_TEXT":
            call_order.append("relay")
            if history_path.exists():
                disk_ids_at_relay.extend(m["id"] for m in _read_disk_messages(history_path))

    receiver.local_api.on_broadcast = on_broadcast
    receiver.p2p_manager.on_send = on_send

    payload = _signed_payload(author_id, signer, "hello edge", message_id="m-1")
    await GroupTextHandler(service=receiver).handle(author_id, payload)

    assert call_order == ["save_history", "broadcast", "relay"]
    assert disk_ids_at_broadcast == ["m-1"]
    assert disk_ids_at_relay == ["m-1"]
    assert receiver.p2p_manager.edge_received == ["hello edge"]

    ui_events = [p for n, p in receiver.local_api.events if n == "group_text_received"]
    assert len(ui_events) == 1
    assert ui_events[0]["message_id"] == "m-1"
    assert ui_events[0]["msg_index"] == 1


@pytest.mark.asyncio
async def test_concurrent_group_texts_broadcast_in_msg_index_order_even_while_relay_waits(
    tmp_path, monkeypatch, store, author
):
    author_id, signer = author
    history_path = tmp_path / "concurrent" / "history.json"
    receiver = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path, peers=[EDGE]
    )

    m1_in_relay = asyncio.Event()
    m2_broadcasted = asyncio.Event()
    timeline = []

    def on_broadcast(name, payload):
        if name == "group_text_received":
            timeline.append(("broadcast", payload["message_id"], payload["msg_index"]))
            if payload["message_id"] == "m-2":
                m2_broadcasted.set()

    async def on_send_async(_peer_id, message):
        if message.get("command") != "GROUP_TEXT":
            return
        msg_id = message["payload"]["message_id"]
        timeline.append(("relay_start", msg_id))
        if msg_id == "m-1":
            m1_in_relay.set()
            await asyncio.wait_for(m2_broadcasted.wait(), timeout=5.0)
        timeline.append(("relay_done", msg_id))

    receiver.local_api.on_broadcast = on_broadcast
    receiver.p2p_manager.on_send_async = on_send_async

    handler = GroupTextHandler(service=receiver)
    p1 = _signed_payload(author_id, signer, "first", message_id="m-1")
    p2 = _signed_payload(author_id, signer, "second", message_id="m-2")

    task1 = asyncio.create_task(handler.handle(author_id, p1))
    await asyncio.wait_for(m1_in_relay.wait(), timeout=5.0)

    # At this point m-1 has persisted and broadcasted, and is suspended inside relay.
    task2 = asyncio.create_task(handler.handle(author_id, p2))
    await asyncio.wait_for(asyncio.gather(task1, task2), timeout=5.0)

    ui_events = [p for n, p in receiver.local_api.events if n == "group_text_received"]
    assert [(e["message_id"], e["msg_index"]) for e in ui_events] == [("m-1", 1), ("m-2", 2)]

    # Verify m-1 broadcasted before its relay completed and m-2 broadcasted before m-1 relay finished.
    assert timeline.index(("broadcast", "m-1", 1)) < timeline.index(("relay_start", "m-1"))
    assert timeline.index(("broadcast", "m-2", 2)) < timeline.index(("relay_done", "m-1"))

    disk_messages = _read_disk_messages(history_path)
    assert [(m["id"], m["msg_index"]) for m in disk_messages] == [("m-1", 1), ("m-2", 2)]
    assert set(receiver.p2p_manager.edge_received) == {"first", "second"}
    assert len(receiver.p2p_manager.edge_received) == 2


@pytest.mark.asyncio
async def test_a_failed_save_does_not_relay_the_unpersisted_record(
    tmp_path, monkeypatch, store, author, caplog
):
    author_id, signer = author
    dedup_key = f"{GROUP}:m-1"

    # Case 1: real disk write failure causes save_history() to return False.
    history_path_1 = tmp_path / "case1" / "history.json"
    receiver_1 = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path_1, peers=[EDGE]
    )
    monitor_1 = receiver_1._get_or_create_conversation_monitor(GROUP)

    baseline = _signed_payload(author_id, signer, "baseline", message_id="m-0")
    await GroupTextHandler(service=receiver_1).handle(author_id, dict(baseline))
    assert receiver_1.p2p_manager.edge_received == ["baseline"]
    assert monitor_1._history_dirty is False
    assert [m["id"] for m in _read_disk_messages(history_path_1)] == ["m-0"]

    orig_atomic_write = conversation_monitor_mod.atomic_write_text

    def failing_atomic_write(_path, _text):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(conversation_monitor_mod, "atomic_write_text", failing_atomic_write)

    payload_1 = _signed_payload(author_id, signer, "transfer approved", message_id="m-1")
    await GroupTextHandler(service=receiver_1).handle(author_id, dict(payload_1))

    assert receiver_1.p2p_manager.edge_received == ["baseline"]
    assert dedup_key not in receiver_1._processed_message_ids
    assert "m-1" not in monitor_1.message_ids
    assert [m["id"] for m in monitor_1.message_history] == ["m-0"]
    assert all(m.message_id != "m-1" for m in monitor_1.message_buffer)
    assert all(m.message_id != "m-1" for m in monitor_1.full_conversation)
    assert monitor_1._history_dirty is False
    ui_events_1 = [p for n, p in receiver_1.local_api.events if n == "group_text_received"]
    assert [(e["message_id"], e["msg_index"]) for e in ui_events_1] == [("m-0", 1)]
    assert [m["id"] for m in _read_disk_messages(history_path_1)] == ["m-0"]

    # Recover disk write and retry m-1 in the same session without clearing conversation_monitors.
    monkeypatch.setattr(conversation_monitor_mod, "atomic_write_text", orig_atomic_write)

    await GroupTextHandler(service=receiver_1).handle(author_id, dict(payload_1))

    assert receiver_1.p2p_manager.edge_received == ["baseline", "transfer approved"]
    disk_1 = _read_disk_messages(history_path_1)
    assert [(m["id"], m["msg_index"]) for m in disk_1] == [("m-0", 1), ("m-1", 2)]
    assert disk_1[1]["content"] == "transfer approved"
    ui_events_1_after = [p for n, p in receiver_1.local_api.events if n == "group_text_received"]
    assert [(e["message_id"], e["msg_index"]) for e in ui_events_1_after] == [("m-0", 1), ("m-1", 2)]

    # Verify a fresh monitor loads the persisted chain cleanly without chain errors.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        fresh_monitor = ConversationMonitor(
            conversation_id=GROUP,
            participants=[{"node_id": RELAY, "name": "self", "context": "local"}],
            llm_manager=None,
        )
        fresh_monitor._get_history_path = lambda: history_path_1
        assert fresh_monitor.load_history() is True
    assert fresh_monitor._chain_rebuilt is False
    assert [(m["id"], m["msg_index"]) for m in fresh_monitor.message_history] == [("m-0", 1), ("m-1", 2)]
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []

    # Case 2: monitor.on_message() raises OSError("disk full").
    history_path_2 = tmp_path / "case2" / "history.json"
    receiver_2 = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path_2, peers=[EDGE]
    )
    monitor_2 = receiver_2._get_or_create_conversation_monitor(GROUP)
    orig_on_message = monitor_2.on_message

    async def failing_on_message(_msg):
        raise OSError("disk full")

    monkeypatch.setattr(monitor_2, "on_message", failing_on_message)

    payload_2 = _signed_payload(author_id, signer, "transfer approved", message_id="m-1")
    await GroupTextHandler(service=receiver_2).handle(author_id, dict(payload_2))

    assert receiver_2.p2p_manager.edge_received == []
    assert dedup_key not in receiver_2._processed_message_ids
    assert not history_path_2.exists()

    # Recover and retry immediately in-session (without clearing conversation_monitors).
    monkeypatch.setattr(monitor_2, "on_message", orig_on_message)

    await GroupTextHandler(service=receiver_2).handle(author_id, dict(payload_2))

    assert receiver_2.p2p_manager.edge_received == ["transfer approved"]
    assert history_path_2.exists()
    disk_2 = _read_disk_messages(history_path_2)
    assert [m["id"] for m in disk_2] == ["m-1"]
    assert disk_2[0]["content"] == "transfer approved"
    assert [m["id"] for m in monitor_2.message_history] == ["m-1"]


@pytest.mark.asyncio
async def test_a_blocked_authors_failed_save_does_not_log_stored_and_retries_in_session(
    tmp_path, monkeypatch, store, author, caplog
):
    author_id, signer = author
    dedup_key = f"{GROUP}:m-1"
    history_path = tmp_path / "blocked-fail" / "history.json"
    receiver = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path,
        peers=[EDGE], blocked=[author_id],
    )
    monitor = receiver._get_or_create_conversation_monitor(GROUP)

    orig_atomic_write = conversation_monitor_mod.atomic_write_text

    def failing_atomic_write(_path, _text):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(conversation_monitor_mod, "atomic_write_text", failing_atomic_write)

    payload = _signed_payload(author_id, signer, "@Ark blocked post", message_id="m-1")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await GroupTextHandler(service=receiver).handle(author_id, dict(payload))

    assert all("stored" not in r.getMessage().lower() for r in caplog.records)
    assert not history_path.exists()
    assert receiver.p2p_manager.edge_received == []
    assert receiver.local_api.events == []
    assert "m-1" not in monitor.message_ids
    assert dedup_key not in receiver._processed_message_ids

    # Recover disk write and retry in-session without clearing conversation_monitors.
    monkeypatch.setattr(conversation_monitor_mod, "atomic_write_text", orig_atomic_write)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await GroupTextHandler(service=receiver).handle(author_id, dict(payload))

    assert history_path.exists()
    disk_messages = _read_disk_messages(history_path)
    assert [m["id"] for m in disk_messages] == ["m-1"]
    assert disk_messages[0]["msg_index"] == 1
    ui_events = [p for n, p in receiver.local_api.events if n == "group_text_received"]
    assert len(ui_events) == 1
    assert ui_events[0]["msg_index"] == 1
    assert any("stored, not relayed, wakes nobody" in r.getMessage() for r in caplog.records)
    assert receiver.p2p_manager.edge_received == []


@pytest.mark.asyncio
async def test_a_blocked_authors_post_is_persisted_to_disk_and_never_relayed(
    tmp_path, monkeypatch, store, author
):
    author_id, signer = author
    history_path = tmp_path / "blocked" / "history.json"
    receiver = _ReceiverOnDisk(
        RELAY, [RELAY, author_id, EDGE], monkeypatch, history_path,
        peers=[EDGE], blocked=[author_id],
    )

    payload = _signed_payload(author_id, signer, "@Ark blocked post", message_id="m-1")
    await GroupTextHandler(service=receiver).handle(author_id, payload)

    assert history_path.exists()
    disk_messages = _read_disk_messages(history_path)
    assert [m["id"] for m in disk_messages] == ["m-1"]
    assert disk_messages[0]["msg_index"] == 1
    assert disk_messages[0]["content"] == "@Ark blocked post"

    ui_events = [p for n, p in receiver.local_api.events if n == "group_text_received"]
    assert len(ui_events) == 1
    assert ui_events[0]["message_id"] == "m-1"
    assert ui_events[0]["msg_index"] == 1
    assert receiver.p2p_manager.edge_received == []
