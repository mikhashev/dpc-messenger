"""A refused live record is kept and shown, and never enters the history.

The live group path (`GroupTextHandler.handle`) refused a bad signature by
returning None: the record was gone, and only a log line said it had ever
arrived. Now every refusal is also kept in the rejected-records store as one
row and told to the open chat as one `group_record_rejected` event, while the
record itself still never enters `message_history` and nothing is answered to
the sender (the earlier card THE-VERDICT-OF-A-LIVE-RECORD-IS-BROADCAST-AND-
NEVER-STORED was the same gap for the verdict).

The receiver here is the real handler over a stub service with a real
`ConversationMonitor` — the seam the neighbouring handler tests use — with the
store pointed at the test's tmp_path.
"""

import datetime
import json

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from dpc_protocol import commit_integrity
from dpc_protocol.commit_integrity import CommitSigner
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.message_signing import PREIMAGE_VERSION, message_content_hash
from dpc_client_core import rejected_records
from dpc_client_core.conversation_monitor import ConversationMonitor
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
    """The far side: a real monitor, a real handler; stubbed collaborators."""

    def __init__(self, node_id, author_node_id, monkeypatch):
        self.node_id = node_id
        self.p2p_manager = _P2P(node_id)
        self.group_manager = self
        self.members = [node_id, author_node_id]
        self.local_api = _Api()
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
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


def _cert_bytes(node_id, key):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def _cache_the_certificate(tmp_path, monkeypatch, author_node_id, key):
    """Point the verifier's home at the test's folder and cache the author's
    certificate there, so the signature it checks is the author's own."""
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(
        _cert_bytes(author_node_id, key))


def _signed_payload(author_node_id, signer, text="no mentions here", **overrides):
    """A GROUP_TEXT as the author's node would send it."""
    payload = {
        "group_id": GROUP, "text": text, "sender_name": "Mike (linux)",
        "sender_type": "human", "sender_node_id": author_node_id, "agent_owner": None,
        "message_id": "m-live-1", "timestamp": TIMESTAMP,
        "mentions": [],
    }
    payload["content_hash"] = message_content_hash(
        conversation_id=GROUP, message_id=payload["message_id"],
        sender_node_id=author_node_id, sender_name="Mike (linux)", sender_type="human",
        agent_owner=None, timestamp=TIMESTAMP, content=text,
        tool_calls=None,
    )
    payload["signature"] = signer.sign_commit(payload["content_hash"])
    payload["signer_node_id"] = author_node_id
    payload["preimage_version"] = PREIMAGE_VERSION
    payload.update(overrides)
    return payload


async def _receive(payload, transport_node_id, author_node_id, monkeypatch, tmp_path):
    """One GROUP_TEXT through the real handler; the receiver and its wire."""
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    receiver = _Receiver(RELAY, author_node_id, monkeypatch)
    # Held before the arrival, as a group this node keeps always is: the
    # assertion below reads what the refusal left in it.
    receiver._get_or_create_conversation_monitor(GROUP)
    await GroupTextHandler(service=receiver).handle(transport_node_id, payload)
    return receiver


def _one_row(store):
    rows = store.for_conversation(GROUP)
    assert len(rows) == 1, f"exactly one store row, not {len(rows)}"
    return rows[0]


def _rejected_events(receiver):
    return [payload for name, payload in receiver.local_api.events
            if name == rejected_records.UI_EVENT]


def _by_way_of_signer_mismatch(author_node_id, key):
    payload = _signed_payload(author_node_id, CommitSigner(author_node_id, key))
    payload["sender_node_id"] = RELAY  # claims the relay wrote it
    return payload, RELAY


def _by_way_of_hash_mismatch(author_node_id, key):
    payload = _signed_payload(author_node_id, CommitSigner(author_node_id, key))
    payload["text"] = "transfer denied"  # hash and signature left intact
    return payload, RELAY


def _by_way_of_a_raising_check(author_node_id, key):
    return _signed_payload(author_node_id, CommitSigner(author_node_id, key)), RELAY


def _by_way_of_an_invalid_signature(author_node_id, key):
    other_id, other_key = _author_key()
    payload = _signed_payload(author_node_id, CommitSigner(author_node_id, key))
    # Signed by somebody else's key over the correct hash: the author's cached
    # certificate makes the check fail rather than say "cannot check yet".
    payload["signature"] = CommitSigner(other_id, other_key).sign_commit(payload["content_hash"])
    return payload, RELAY


@pytest.mark.asyncio
async def test_each_way_of_refusing_a_live_record_keeps_one_row_and_one_event(
        tmp_path, monkeypatch, store):
    # (how the refusal is made, the reason code, what the record claims about
    # its author — the signer-mismatch way claims the relay wrote it).
    ways = [
        (_by_way_of_signer_mismatch, "signer_mismatch", "the relay"),
        (_by_way_of_hash_mismatch, "content_hash_mismatch", "the author"),
        (_by_way_of_an_invalid_signature, "invalid_signature", "the author"),
    ]
    for build, expected_reason, claim in ways:
        author_node_id, key = _author_key()
        monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
        (tmp_path / "peers").mkdir(exist_ok=True)
        (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(
            _cert_bytes(author_node_id, key))
        # One fresh store per way: each refusal is judged on its own rows.
        fresh = rejected_records.RejectedRecordStore(
            tmp_path / "stores" / f"{expected_reason}.json")
        rejected_records.set_store(fresh)
        payload, transport = build(author_node_id, key)
        receiver = await _receive(payload, transport, author_node_id, monkeypatch, tmp_path)

        row = _one_row(fresh)
        assert row["reason"] == expected_reason
        assert row["live_count"] == 1 and row["sync_count"] == 0
        assert row["transport_node_id"] == RELAY
        assert row["claimed_sender_node_id"] == (
            RELAY if claim == "the relay" else author_node_id)
        assert row["record_id"] == "m-live-1"
        assert row["text"] == payload["text"]
        events = _rejected_events(receiver)
        assert len(events) == 1, f"{expected_reason}: one UI event, not {len(events)}"
        assert events[0] == row, "the event carries the row the store kept"
        monitor = receiver.conversation_monitors[GROUP]
        assert monitor.message_history == [], "the refused record never entered the history"
        assert receiver.p2p_manager.sent == [], "nothing was answered or relayed"


@pytest.mark.asyncio
async def test_a_raising_signature_check_is_kept_as_signature_check_failed(
        tmp_path, monkeypatch, store):
    author_node_id, key = _author_key()
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(_cert_bytes(author_node_id, key))

    def raising_verify(*args, **kwargs):
        raise RuntimeError("the verifier exploded")

    monkeypatch.setattr(CommitSigner, "verify_signature", staticmethod(raising_verify))
    payload, transport = _by_way_of_a_raising_check(author_node_id, key)
    receiver = await _receive(payload, transport, author_node_id, monkeypatch, tmp_path)

    row = _one_row(store)
    assert row["reason"] == "signature_check_failed"
    assert "the verifier exploded" not in __import__("json").dumps(row), (
        "the reason is a code, never the exception's text"
    )
    assert len(_rejected_events(receiver)) == 1
    assert receiver.conversation_monitors[GROUP].message_history == []


@pytest.mark.asyncio
async def test_a_store_that_fails_on_the_live_path_leaves_its_failure_noted(
        tmp_path, monkeypatch, store):
    """A store that fails was silence: the refusal still stood, the red row
    just never came, and nobody could tell the protection was off. The keeper
    swallows the failure as before — the handler must not break — but notes
    it, for `get_rejected_records` to carry to the chat."""
    monkeypatch.setattr(rejected_records, "_last_failure", None)
    author_node_id, key = _author_key()
    _cache_the_certificate(tmp_path, monkeypatch, author_node_id, key)

    def broken(*args, **kwargs):
        raise OSError("the disk is full")

    monkeypatch.setattr(store, "record", broken)
    payload, transport = _by_way_of_an_invalid_signature(author_node_id, key)
    receiver = await _receive(payload, transport, author_node_id, monkeypatch, tmp_path)

    assert store.for_conversation(GROUP) == []
    assert _rejected_events(receiver) == [], "no row was kept, so no event for one"
    noted = rejected_records.last_failure()
    assert noted is not None, "the swallowed exception left its note"
    assert "OSError" in noted["error"]
    assert "the disk is full" in noted["error"]
    assert receiver.conversation_monitors[GROUP].message_history == []


@pytest.mark.asyncio
async def test_a_hash_mismatch_row_carries_the_recomputed_hash(tmp_path, monkeypatch, store):
    author_node_id, key = _author_key()
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(_cert_bytes(author_node_id, key))
    payload, transport = _by_way_of_hash_mismatch(author_node_id, key)
    await _receive(payload, transport, author_node_id, monkeypatch, tmp_path)

    row = _one_row(store)
    expected = message_content_hash(
        conversation_id=GROUP, message_id="m-live-1", sender_node_id=author_node_id,
        sender_name="Mike (linux)", sender_type="human", agent_owner=None,
        timestamp=TIMESTAMP, content="transfer denied", tool_calls=None,
    )
    assert row["claimed_content_hash"] == payload["content_hash"]
    assert row["computed_content_hash"] == expected


@pytest.mark.asyncio
async def test_a_relayed_forgery_names_both_the_relay_and_the_claimed_author(
        tmp_path, monkeypatch, store):
    """The transport is not the author, and the row says so: they differ."""
    author_node_id, key = _author_key()
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(_cert_bytes(author_node_id, key))
    payload, transport = _by_way_of_hash_mismatch(author_node_id, key)
    receiver = await _receive(payload, RELAY, author_node_id, monkeypatch, tmp_path)

    row = _one_row(store)
    assert row["transport_node_id"] == RELAY
    assert row["claimed_sender_node_id"] == author_node_id
    assert row["transport_node_id"] != row["claimed_sender_node_id"]
    assert receiver.p2p_manager.sent == []


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_a_forged_record_carrying_an_unpaired_surrogate_is_kept_anyway(
        tmp_path, monkeypatch, store):
    """The wire escape \\ud800 becomes a lone surrogate in the str, which utf-8
    cannot encode: the live-file write used to raise inside the store, the
    handler swallowed it, and one escape was enough to dodge the red row. The
    store sanitises every string, so the refusal is kept and shown.

    The route is the signer mismatch, which refuses before the hash is
    recomputed: a surrogate in `text` on the hash route raises inside the
    preimage encode instead, and never reaches the store at all."""
    author_node_id, key = _author_key()
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(_cert_bytes(author_node_id, key))
    payload, transport = _by_way_of_signer_mismatch(author_node_id, key)
    payload["text"] = json.loads('"transfer \\ud800 denied"')
    receiver = await _receive(payload, transport, author_node_id, monkeypatch, tmp_path)

    row = _one_row(store)
    assert row["text"] == "transfer \ufffd denied"
    events = _rejected_events(receiver)
    assert len(events) == 1, "the red row is shown, not silenced by the escape"
    assert events[0] == row
    assert receiver.conversation_monitors[GROUP].message_history == []


@pytest.mark.asyncio
async def test_a_signed_record_whose_text_cannot_be_encoded_is_refused_not_crashed(
        tmp_path, monkeypatch, store):
    """A lone surrogate in `text` used to raise inside the preimage encode
    (`message_content_hash`) before any verdict was reached: `handle` crashed
    out to the router's "Error handling GROUP_TEXT" and the refusal was
    neither kept nor shown. No honestly signed record can carry such a text —
    the signer's own hash call raises on it — so it is refused as a hash
    mismatch and kept like any other forgery."""
    author_node_id, key = _author_key()
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(_cert_bytes(author_node_id, key))
    payload = _signed_payload(author_node_id, CommitSigner(author_node_id, key))
    payload["text"] = json.loads('"transfer approved \\ud800 now"')
    payload["content_hash"] = "ab" * 32  # a forger cannot compute the real one
    payload["signature"] = "bm90LWEtc2lnbmF0dXJl"  # arbitrary bytes; never verified
    receiver = await _receive(payload, RELAY, author_node_id, monkeypatch, tmp_path)

    row = _one_row(store)
    assert row["reason"] == "content_hash_mismatch"
    assert row["text"] == "transfer approved \ufffd now"
    assert not any(0xD800 <= ord(cp) <= 0xDFFF for cp in row["text"])
    assert row["computed_content_hash"] is None, "there is no hash this node could recompute"
    assert row["claimed_content_hash"] == "ab" * 32
    events = _rejected_events(receiver)
    assert len(events) == 1, "the refusal by crash became a refusal kept and shown"
    assert events[0] == row
    assert receiver.conversation_monitors[GROUP].message_history == []
    assert receiver.p2p_manager.sent == [], "nothing was answered or relayed"


@pytest.mark.asyncio
async def test_a_store_that_fails_does_not_break_the_handler(tmp_path, monkeypatch, store):
    author_node_id, key = _author_key()
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    (tmp_path / "peers").mkdir(exist_ok=True)
    (tmp_path / "peers" / f"{author_node_id}.crt").write_bytes(_cert_bytes(author_node_id, key))

    def refusing_record(*args, **kwargs):
        raise RuntimeError("the store is on fire")

    monkeypatch.setattr(rejected_records.RejectedRecordStore, "record", refusing_record)
    payload, transport = _by_way_of_hash_mismatch(author_node_id, key)
    receiver = await _receive(payload, transport, author_node_id, monkeypatch, tmp_path)

    assert receiver.conversation_monitors[GROUP].message_history == []
    assert receiver.local_api.events == [], "no row was kept, so no event"
    assert not store.file_path.exists(), "nothing was stored"


def test_the_two_modules_import_without_a_cycle():
    import importlib
    import sys

    conversation_monitor = importlib.import_module("dpc_client_core.conversation_monitor")
    group_handler = importlib.import_module("dpc_client_core.message_handlers.group_handler")

    assert "dpc_client_core.rejected_records" in sys.modules
    assert conversation_monitor.rejected_records is group_handler.rejected_records


# ---------------------------------------------------------------------------
# A row only from a member: the node that handed the refused record over is
# judged by the roster before any row or event is made of its text.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_refused_record_from_a_node_outside_the_group_makes_no_row(
        tmp_path, monkeypatch, store, caplog):
    """The keeper used to run before the member check, so any connected node
    could put a red row — with its own text inside — into a group it is not
    in, and push members' rows into the archive. What is not a member's is
    what it was before the store existed: dropped with its log line, no row,
    no event, and none of the record's text in the warning."""
    import logging

    author_node_id, key = _author_key()
    payload = _signed_payload(author_node_id, CommitSigner(author_node_id, key))
    payload["sender_node_id"] = OUTSIDER  # claims the outsider wrote it: refused
    caplog.set_level(logging.WARNING, logger=HANDLER_LOGGER)

    receiver = _Receiver(SELF, author_node_id, monkeypatch)  # members: SELF, author
    receiver._get_or_create_conversation_monitor(GROUP)  # held, as a kept group always is
    await GroupTextHandler(service=receiver).handle(OUTSIDER, payload)

    assert store.for_conversation(GROUP) == [], "no row for a stranger's handover"
    assert receiver.local_api.events == [], "and nothing to the chat about it"
    drops = [r.getMessage() for r in caplog.records
             if "not a member" in r.getMessage()]
    assert len(drops) == 1, "one warning, naming the node and the id"
    assert OUTSIDER[:20] in drops[0] and "m-live-1" in drops[0]
    assert all(payload["text"] not in (r.getMessage() or "") for r in caplog.records), (
        "the record's text is nowhere in the log"
    )
    assert receiver.conversation_monitors[GROUP].message_history == []

    # The same record relayed by a member: one row, naming the member.
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    member_receiver = _Receiver(RELAY, author_node_id, monkeypatch)  # members: RELAY, author
    await GroupTextHandler(service=member_receiver).handle(RELAY, payload)

    rows = store.for_conversation(GROUP)
    assert len(rows) == 1
    assert rows[0]["transport_node_id"] == RELAY, "the row names the member that relayed it"
    assert rows[0]["reason"] == "signer_mismatch"
    events = _rejected_events(member_receiver)
    assert len(events) == 1 and events[0] == rows[0]


# ---------------------------------------------------------------------------
# The monitor is loaded before the conflict check and the on-disk dedup, so a
# held id is seen even when the group's monitor was never opened this session.
# ---------------------------------------------------------------------------

class _ReceiverOnDisk:
    """The receiver whose group monitor lives on disk, as between restarts:
    `_get_or_create_conversation_monitor` loads the history file when it
    builds one (as the real service does for a group), save_history is the
    real one, and the in-memory dedup set is this receiver's own."""

    def __init__(self, node_id, members, monkeypatch, tmp_path):
        self.node_id = node_id
        self.p2p_manager = _P2P(node_id)
        self.group_manager = self
        self.members = list(members)
        self.local_api = _Api()
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        self._history_path = tmp_path / "on-disk" / "history.json"
        # The repair that folds split stores reads the real home's folder
        # names; nothing of this test lives there, and nothing of the real
        # home may be touched from here.
        monkeypatch.setattr(ConversationMonitor, "consolidate_split_stores",
                            lambda self: {"merged": 0})
        monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)

    def get_group(self, group_id):
        if group_id != GROUP:
            return None
        return type("Group", (), {"group_id": GROUP, "members": self.members,
                                  "agents": {}})()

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


@pytest.mark.asyncio
async def test_the_conflict_check_sees_a_held_id_before_the_monitor_is_loaded(
        tmp_path, monkeypatch, store):
    """The conflict check and the on-disk dedup read `conversation_monitors`
    with a plain `.get`, so with no monitor loaded they saw nothing: two
    records of one id entered the history, the rewrite was relayed, and no
    row named it — the promise «not stored, not relayed» did not hold. The
    monitor is taken with the service's get-or-create before both, so the
    held id is seen even on a group whose monitor was never opened this
    session."""
    author_node_id, key = _author_key()
    held = {"group_id": GROUP, "text": "transfer approved", "sender_name": "Mike (linux)",
            "sender_node_id": author_node_id, "message_id": "m-live-1",
            "timestamp": TIMESTAMP, "mentions": []}
    rewrite = _signed_payload(author_node_id, CommitSigner(author_node_id, key),
                              "transfer denied")
    receiver = _ReceiverOnDisk(SELF, [SELF, author_node_id], monkeypatch, tmp_path)

    await GroupTextHandler(service=receiver).handle(author_node_id, held)
    assert receiver.conversation_monitors, "the first frame loaded the group's monitor"
    # As between restarts: the monitor is gone from the map, and the session's
    # dedup set with it. What the node holds lives on disk.
    receiver.conversation_monitors.clear()
    receiver._processed_message_ids.clear()
    assert receiver._history_path.exists(), "the held record is on disk"

    await GroupTextHandler(service=receiver).handle(author_node_id, rewrite)

    rows = store.for_conversation(GROUP)
    assert len(rows) == 1, "the rewrite is named although no monitor was loaded"
    assert rows[0]["reason"] == "conflict"
    assert rows[0]["transport_node_id"] == author_node_id
    assert rows[0]["text"] == "transfer denied"
    events = _rejected_events(receiver)
    assert len(events) == 1 and events[0] == rows[0]
    monitor = receiver.conversation_monitors[GROUP]
    assert [m["id"] for m in monitor.message_history] == ["m-live-1"], (
        "one record of that id in the history, and it is the held copy"
    )
    assert monitor.message_history[0]["content"] == "transfer approved"
    assert receiver.p2p_manager.sent == [], "nothing was answered or relayed"


@pytest.mark.asyncio
async def test_a_plain_duplicate_is_still_skipped_before_the_monitor_is_loaded(
        tmp_path, monkeypatch, store):
    """The get-or-create opens no second door: a frame whose id is held with
    the same content falls to the dedup, as it always did, and one record
    stays in the history."""
    author_node_id, key = _author_key()
    held = {"group_id": GROUP, "text": "transfer approved", "sender_name": "Mike (linux)",
            "sender_node_id": author_node_id, "message_id": "m-live-1",
            "timestamp": TIMESTAMP, "mentions": []}
    receiver = _ReceiverOnDisk(SELF, [SELF, author_node_id], monkeypatch, tmp_path)

    await GroupTextHandler(service=receiver).handle(author_node_id, dict(held))
    receiver.conversation_monitors.clear()
    receiver._processed_message_ids.clear()

    await GroupTextHandler(service=receiver).handle(author_node_id, dict(held))

    assert store.for_conversation(GROUP) == [], "a plain duplicate is not an accusation"
    assert _rejected_events(receiver) == []
    monitor = receiver.conversation_monitors[GROUP]
    assert [m["id"] for m in monitor.message_history] == ["m-live-1"]
    assert receiver.p2p_manager.sent == []


@pytest.mark.asyncio
async def test_a_refused_frame_of_a_record_this_node_holds_makes_no_row_before_the_monitor_is_loaded(
        tmp_path, monkeypatch, store):
    """The live keeper asked «already held?» through `conversation_monitors.get`,
    and it runs before any get-or-create: with no monitor loaded the answer was
    always «no», and a refused copy of a record this node holds stood as a red
    row beside its own shown twin. The keeper loads the group's monitor the way
    the conflict check does, and asks plainly."""
    author_node_id, key = _author_key()
    stranger_id, stranger_key = _author_key()
    _cache_the_certificate(tmp_path, monkeypatch, author_node_id, key)
    held = {"group_id": GROUP, "text": "transfer approved", "sender_name": "Mike (linux)",
            "sender_node_id": author_node_id, "sender_type": "human", "message_id": "m-live-1",
            "timestamp": TIMESTAMP, "mentions": []}
    receiver = _ReceiverOnDisk(SELF, [SELF, author_node_id], monkeypatch, tmp_path)

    await GroupTextHandler(service=receiver).handle(author_node_id, dict(held))
    held_hash = receiver.conversation_monitors[GROUP].message_history[0].get("content_hash")
    assert held_hash, "the premise: the held record carries the hash the frame will name"
    # As between restarts: no monitor, no dedup set; what the node holds is on disk.
    receiver.conversation_monitors.clear()
    receiver._processed_message_ids.clear()

    # The same record again, its hash signed by somebody else's key: the
    # signature does not verify, so the frame is refused.
    refused = dict(held, content_hash=held_hash, signer_node_id=author_node_id,
                   preimage_version=PREIMAGE_VERSION,
                   signature=CommitSigner(stranger_id, stranger_key).sign_commit(held_hash))
    await GroupTextHandler(service=receiver).handle(author_node_id, refused)

    assert receiver.conversation_monitors, "the keeper loaded the group's monitor to ask"
    assert store.for_conversation(GROUP) == [], (
        "a refused copy of a record this node holds is not news twice")
    assert _rejected_events(receiver) == []
    assert [m["id"] for m in receiver.conversation_monitors[GROUP].message_history] == ["m-live-1"]
    assert receiver.p2p_manager.sent == []


@pytest.mark.asyncio
async def test_an_outsiders_rewrite_of_a_held_record_gets_no_row_a_members_does(
        tmp_path, monkeypatch, store, caplog):
    """The member gate holds for the conflict row too. An outsider's frame can
    pass the signature step unverified and name a member as its author, so the
    author check says yes — and without this gate the outsider's text stood in
    the chat as a red `conflict` row. Relayed by a member, the same rewrite is
    named; relayed by the outsider, it falls to the dedup, as before there was
    a conflict, with one warning that carries none of the text."""
    import logging

    author_node_id, key = _author_key()
    stranger_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    stranger = CommitSigner("dpc-node-" + "c" * 32, stranger_key)
    # Signed by a stranger over the correct hash and claiming the member as
    # its signer: with no certificate cached this passes as `unverified`.
    rewrite = _signed_payload(author_node_id, stranger, "transfer denied")
    assert rewrite["signer_node_id"] == author_node_id
    held = {"group_id": GROUP, "text": "transfer approved", "sender_name": "Mike (linux)",
            "sender_node_id": author_node_id, "message_id": "m-live-1",
            "timestamp": TIMESTAMP, "mentions": []}
    caplog.set_level(logging.WARNING, logger=HANDLER_LOGGER)

    # Relayed by a node outside the roster: no row, no event, one warning.
    outsider_receiver = _Receiver(SELF, author_node_id, monkeypatch)  # members: SELF, author
    await GroupTextHandler(service=outsider_receiver).handle(author_node_id, dict(held))
    await GroupTextHandler(service=outsider_receiver).handle(OUTSIDER, rewrite)

    assert store.for_conversation(GROUP) == [], "no row for an outsider's rewrite"
    assert _rejected_events(outsider_receiver) == []
    drops = [r.getMessage() for r in caplog.records if "not a member" in r.getMessage()]
    assert len(drops) == 1 and "m-live-1" in drops[0]
    assert all("transfer denied" not in (r.getMessage() or "") for r in caplog.records)
    # And the frame fell to the dedup: the held record is the only one stored.
    monitor = outsider_receiver.conversation_monitors[GROUP]
    assert [m["id"] for m in monitor.message_history] == ["m-live-1"]
    assert monitor.message_history[0]["content"] == "transfer approved"
    relayed = [msg for _peer, msg in outsider_receiver.p2p_manager.sent
               if msg.get("command") == "GROUP_TEXT"]
    assert relayed == [], "the outsider's rewrite was relayed to nobody"

    # The same rewrite relayed by a member: one row naming the member.
    member_relay = _Receiver(RELAY, author_node_id, monkeypatch)  # members: RELAY, author
    await GroupTextHandler(service=member_relay).handle(author_node_id, dict(held))
    await GroupTextHandler(service=member_relay).handle(RELAY, rewrite)

    rows = store.for_conversation(GROUP)
    assert len(rows) == 1
    assert rows[0]["reason"] == "conflict"
    assert rows[0]["transport_node_id"] == RELAY
    assert rows[0]["text"] == "transfer denied"
    assert len(_rejected_events(member_relay)) == 1


# ---------------------------------------------------------------------------
# A post whose author is off the roster: a member's relay of it is kept as a
# rejected record (reason `not_a_member`) naming the member; a relay off the
# roster keeps nothing, and the author itself is answered, not recorded.
# ---------------------------------------------------------------------------

def _a_post_by_an_author_off_the_roster(tmp_path, monkeypatch):
    """A GROUP_TEXT honestly signed by the node it names as its author, whose
    certificate is cached: the signature check says `verified`, so the roster
    alone is what refuses it."""
    author_node_id, key = _author_key()
    _cache_the_certificate(tmp_path, monkeypatch, author_node_id, key)
    return _signed_payload(author_node_id, CommitSigner(author_node_id, key)), author_node_id


@pytest.mark.asyncio
async def test_a_post_relayed_by_a_member_whose_author_is_off_the_roster_is_kept(
        tmp_path, monkeypatch, store):
    """The member check used to drop a relayed copy whose author is off the
    roster with its WARNING and nothing else — the quietest way to push a
    post into a group. A member's handover is now kept as a red row too, so
    the person sees which of their own members passed it; the record itself
    is still stored nowhere, relayed never, and nobody is answered."""
    payload, author_node_id = _a_post_by_an_author_off_the_roster(tmp_path, monkeypatch)

    receiver = _Receiver(SELF, RELAY, monkeypatch)  # members: SELF, RELAY
    receiver._get_or_create_conversation_monitor(GROUP)
    await GroupTextHandler(service=receiver).handle(RELAY, payload)

    row = _one_row(store)
    assert row["reason"] == "not_a_member"
    assert row["transport_node_id"] == RELAY, "the row names the member that relayed it"
    assert row["claimed_sender_node_id"] == author_node_id
    assert row["text"] == payload["text"]
    events = _rejected_events(receiver)
    assert len(events) == 1 and events[0] == row
    assert receiver.conversation_monitors[GROUP].message_history == []
    assert receiver.p2p_manager.sent == [], "nothing was answered or relayed"


@pytest.mark.asyncio
async def test_the_same_post_from_a_relay_off_the_roster_too_keeps_nothing(
        tmp_path, monkeypatch, store):
    """Neither the author nor the node that handed the post over is on the
    roster: no row, no event, nothing sent — what it was before the reason
    existed."""
    payload, _author_node_id = _a_post_by_an_author_off_the_roster(tmp_path, monkeypatch)

    receiver = _Receiver(SELF, SELF, monkeypatch)  # members: SELF only
    receiver._get_or_create_conversation_monitor(GROUP)
    await GroupTextHandler(service=receiver).handle(OUTSIDER, payload)

    assert store.for_conversation(GROUP) == []
    assert receiver.local_api.events == []
    assert receiver.p2p_manager.sent == []


@pytest.mark.asyncio
async def test_the_author_itself_off_the_roster_is_answered_and_never_recorded(
        tmp_path, monkeypatch, store):
    """The author-delivered case is what it always was: answered
    GROUP_ACCESS_DENIED in the words `refuse_group_access` sends — a denial
    is an answer, not a red row — and no row, no event, nothing else sent."""
    payload, author_node_id = _a_post_by_an_author_off_the_roster(tmp_path, monkeypatch)

    receiver = _Receiver(SELF, RELAY, monkeypatch)  # members: SELF, RELAY
    receiver._get_or_create_conversation_monitor(GROUP)
    await GroupTextHandler(service=receiver).handle(author_node_id, payload)

    assert receiver.p2p_manager.sent == [
        (author_node_id, {"command": "GROUP_ACCESS_DENIED",
                          "payload": {"group_id": GROUP, "reason": "not_a_member"}}),
    ], "refused to the author only, in the words the wire already uses"
    assert store.for_conversation(GROUP) == []
    assert receiver.local_api.events == []
