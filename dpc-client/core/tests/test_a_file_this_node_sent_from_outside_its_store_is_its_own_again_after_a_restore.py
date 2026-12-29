"""A file this node sent from outside its store is its own again when its record comes back.

Seen live on 2026-12-13 (Mike #357): on the Ubuntu node a `logs.zip` sent in a
one-to-one chat from `~/.dpc/`, outside the chat's `files` folder. A one-to-one
history is not kept on disk by default, so after a restart it came back from
the peer, whose copy names the peer's disk; option A of card
A-SYNCED-ATTACHMENT-PATH-CAN-MAKE-THIS-NODE-SERVE-ANY-FILE-ON-ITS-DISK holds an
arriving path to the chat's folder, and the sender saw its own file as "Not on
this node / Request file", the record drawn as an incoming one.

Mike chose option B (#364): this node remembers the files it sent (`sent_files`)
and points its own record at the remembered path, never at the record's. What is
checked here:

- the send notes the file (FileCompleteHandler), one-to-one and in a group;
- a restored own record whose path is foreign gets the local path back, and the
  UI-facing availability is "here"; its role is this node's (`user`);
- a record claiming a path this node never sent, a record by another author
  with the same file, a remembered file deleted or changed in size, a file sent
  in another chat: no remap;
- serving: the member of the chat it was sent in gets the file, another peer
  asking for it through its own chat with this node is `not_held`.
"""

import asyncio
import hashlib
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dpc_client_core import sent_files
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.managers.file_request import mark_availability
from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.service import CoreService
from tests.test_a_group_file_crosses_a_full_mesh_once import GROUP, _ids, _make_node, records, send
from tests.test_a_synced_record_without_its_file_can_be_requested_from_a_peer_online import (
    _outcome, _RequestNetwork,
)

FOREIGN = "C:\\Users\\<user>\\.dpc\\conversations\\{peer}\\files\\{name}"


@pytest.fixture
def home(tmp_path, monkeypatch):
    from dpc_client_core import service as service_mod
    home = tmp_path / "home"
    (home / ".dpc").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", home / ".dpc")
    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))
    return home


def _monitor(conversation_id, me, others):
    participants = [{"node_id": me, "name": "me", "context": "local"}] + [
        {"node_id": o, "name": o[9:13], "context": "peer"} for o in others]
    return ConversationMonitor(conversation_id=conversation_id, participants=participants,
                               llm_manager=None)


def _outside_file(root, name="logs.zip", data=b"PK\x03\x04 the node's logs"):
    """A file where it lay, outside every conversation folder (`~/.dpc/logs.zip`)."""
    path = root / "where-it-lay" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _att(path, data, **over):
    att = {"type": "file", "filename": Path(path).name, "size_bytes": len(data),
           "size_mb": 0.0, "hash": hashlib.sha256(data).hexdigest(),
           "mime_type": "application/zip", "transfer_id": "t-1", "status": "completed",
           "file_path": str(path)}
    att.update(over)
    return att


def _peers_copy(record_id, author, att, role="assistant"):
    """The peer's record as REQUEST_CHAT_HISTORY hands it over: the peer's role and path."""
    return {"id": record_id, "role": role, "content": f"Received file: {att['filename']}",
            "sender_node_id": author, "sender_name": "Mike",
            "timestamp": "2026-12-13T10:00:00+00:00", "attachments": [att]}


async def _send_one_to_one(net, a, c, path):
    """A sends a plain file to C, and C's person presses Accept."""
    transfer_id = await a.manager.send_file(c.me, path, sign_description=True)
    await net.settle()
    c.service.hub_client = None
    await P2PCoordinator(c.service).accept_file_transfer(transfer_id)
    await net.settle()
    assert not net.errors, net.errors
    return transfer_id


# --- the case seen live, end to end -------------------------------------------------

@pytest.mark.asyncio
async def test_a_restored_own_record_of_a_file_sent_from_outside_the_store_finds_it_again(home):
    net = _RequestNetwork()
    a_id, c_id = _ids(2)
    a = _make_node(net, home.parent, a_id, [c_id], [a_id, c_id])
    c = _make_node(net, home.parent, c_id, [a_id], [a_id, c_id])
    sent = _outside_file(home.parent)

    transfer_id = await _send_one_to_one(net, a, c, sent)

    (noted,) = sent_files._read(sent_files.default_path())
    assert noted["conversation_id"] == c_id and noted["transfer_ids"] == [transfer_id]
    assert Path(noted["file_path"]) == sent.resolve()
    # The peer's record of it: role `assistant`, this node as author, the peer's path.
    (peer_record,) = c.monitors[a_id].message_history
    assert peer_record["sender_node_id"] == a_id and peer_record["role"] == "assistant"
    peer_att = dict(peer_record["attachments"][0],
                    file_path=FOREIGN.format(peer=a_id, name="logs.zip"))
    restored = dict(peer_record, attachments=[peer_att], sender_name="Mike",
                    timestamp="2026-12-13T10:00:00+00:00")

    # A restarts with no one-to-one history and gets the peer's copy back.
    monitor = _monitor(c_id, a_id, [c_id])
    monitor.import_history([restored], transport_node_id=c_id)

    (stored,) = monitor.message_history
    assert Path(stored["attachments"][0]["file_path"]) == sent.resolve()
    assert "available" not in mark_availability(dict(stored["attachments"][0])), "here"
    assert stored["role"] == "user", "this node's own record reads as its own"


@pytest.mark.asyncio
async def test_a_group_send_is_noted_as_well(home):
    net = _RequestNetwork()
    a_id, b_id = _ids(2)
    a = _make_node(net, home.parent, a_id, [b_id], [a_id, b_id])
    _make_node(net, home.parent, b_id, [a_id], [a_id, b_id])

    await send(a, "file", home.parent)
    await net.settle()

    assert not net.errors, net.errors
    (authors_record,) = records(a)
    (noted,) = sent_files._read(sent_files.default_path())
    assert noted["conversation_id"] == GROUP
    assert Path(noted["file_path"]) == Path(authors_record["attachments"][0]["file_path"]).resolve()


def test_a_group_record_of_this_nodes_comes_back_to_the_file_it_sent(home):
    a_id, b_id = _ids(2)
    data = b"%PDF the minutes"
    sent = _outside_file(home.parent, "minutes.pdf", data)
    assert sent_files.remember_sent_file(GROUP, sent, size_bytes=len(data),
                                         file_hash=hashlib.sha256(data).hexdigest())
    monitor = _monitor(GROUP, a_id, [b_id])
    # The author's own group record carries no transfer id: found by its hash.
    own = _peers_copy("g-1", a_id, _att(FOREIGN.format(peer=b_id, name="minutes.pdf"), data,
                                        filename="minutes.pdf", transfer_id=None), role="user")
    own["attachments"][0].pop("transfer_id")

    assert monitor.merge_history([own]) == 1

    assert Path(monitor.message_history[-1]["attachments"][0]["file_path"]) == sent.resolve()


# --- neighbours: nothing this node did not send itself, in that chat ----------------

def _remembered(home, conversation_id, data=b"PK\x03\x04 the node's logs"):
    sent = _outside_file(home.parent, data=data)
    assert sent_files.remember_sent_file(conversation_id, sent, size_bytes=len(data),
                                         file_hash=hashlib.sha256(data).hexdigest(),
                                         transfer_id="t-1")
    return sent, data


def test_a_record_naming_a_file_this_node_never_sent_stays_not_on_this_node(home):
    a_id, c_id = _ids(2)
    sent, data = _remembered(home, c_id)
    monitor = _monitor(c_id, a_id, [c_id])
    other = b"bytes this node never sent, any."
    foreign = FOREIGN.format(peer=a_id, name="other.zip")
    record = _peers_copy("m-1", a_id, _att(foreign, other, filename="other.zip",
                                           transfer_id="t-unknown"))

    monitor.import_history([record], transport_node_id=c_id)

    att = monitor.message_history[0]["attachments"][0]
    assert att["file_path"] == foreign
    assert mark_availability(dict(att))["available"] is False


def test_a_record_naming_the_sent_files_own_path_is_not_taken_for_it(home):
    """The path the record carries is never read: only the transfer id or hash can find a send."""
    a_id, c_id = _ids(2)
    sent, data = _remembered(home, c_id)
    other = b"another file of this very length."[:len(data)]
    monitor = _monitor(c_id, a_id, [c_id])
    record = _peers_copy("m-1", a_id, _att(sent, other, transfer_id="t-unknown"))

    monitor.import_history([record], transport_node_id=c_id)

    att = monitor.message_history[0]["attachments"][0]
    assert Path(att.get("file_path") or "").resolve() != sent.resolve()


def test_another_authors_record_of_the_same_file_is_not_pointed_at_this_nodes_file(home):
    a_id, c_id = _ids(2)
    sent, data = _remembered(home, c_id)
    monitor = _monitor(c_id, a_id, [c_id])
    foreign = FOREIGN.format(peer=c_id, name="logs.zip")
    record = _peers_copy("m-1", c_id, _att(foreign, data), role="user")

    monitor.import_history([record], transport_node_id=c_id)

    att = monitor.message_history[0]["attachments"][0]
    assert att["file_path"] == foreign
    assert monitor.message_history[0]["role"] == "user", "a peer's record keeps its role"


@pytest.mark.parametrize("change", ["deleted", "grown"])
def test_a_remembered_file_that_is_gone_or_changed_size_is_not_used(home, change):
    a_id, c_id = _ids(2)
    sent, data = _remembered(home, c_id)
    if change == "deleted":
        sent.unlink()
    else:
        sent.write_bytes(data + b"!")
    monitor = _monitor(c_id, a_id, [c_id])
    foreign = FOREIGN.format(peer=a_id, name="logs.zip")

    monitor.import_history([_peers_copy("m-1", a_id, _att(foreign, data))], transport_node_id=c_id)

    assert monitor.message_history[0]["attachments"][0]["file_path"] == foreign


def test_a_file_sent_in_another_chat_is_not_used_in_this_one(home):
    a_id, c_id, d_id = _ids(3)
    sent, data = _remembered(home, c_id)
    monitor = _monitor(d_id, a_id, [d_id])
    foreign = FOREIGN.format(peer=a_id, name="logs.zip")

    monitor.import_history([_peers_copy("m-1", a_id, _att(foreign, data))], transport_node_id=d_id)

    assert monitor.message_history[0]["attachments"][0]["file_path"] == foreign


def test_without_a_transfer_id_the_hash_finds_the_send_and_a_bare_name_does_not(home):
    a_id, c_id = _ids(2)
    sent, data = _remembered(home, c_id)
    by_hash = _att("x", data)
    by_hash.pop("transfer_id")
    bare = dict(by_hash)
    bare.pop("hash")

    assert sent_files.sent_file_path(c_id, by_hash) == sent.resolve()
    assert sent_files.sent_file_path(c_id, bare) is None, "a name and a size alone match nothing"


def test_the_store_is_bounded_and_forgets_files_that_are_gone(home, monkeypatch):
    monkeypatch.setattr(sent_files, "MAX_ENTRIES", 3)
    c_id = _ids(2)[1]
    paths = []
    for i in range(5):
        data = f"file {i}".encode()
        p = _outside_file(home.parent, f"f{i}.bin", data)
        paths.append(p)
        assert sent_files.remember_sent_file(c_id, p, size_bytes=len(data), transfer_id=f"t-{i}")
    kept = sent_files._read(sent_files.default_path())
    assert [Path(e["file_path"]).name for e in kept] == ["f2.bin", "f3.bin", "f4.bin"]

    paths[3].unlink()
    data = b"file 5"
    p5 = _outside_file(home.parent, "f5.bin", data)
    assert sent_files.remember_sent_file(c_id, p5, size_bytes=len(data), transfer_id="t-5")
    kept = sent_files._read(sent_files.default_path())
    assert [Path(e["file_path"]).name for e in kept] == ["f2.bin", "f4.bin", "f5.bin"]

    # The same file sent again in the same chat is one entry with both offers.
    assert sent_files.remember_sent_file(c_id, p5, size_bytes=len(data), transfer_id="t-6")
    kept = sent_files._read(sent_files.default_path())
    assert len(kept) == 3 and kept[-1]["transfer_ids"] == ["t-5", "t-6"]


# --- the role on import: the reader's ------------------------------------------------

@pytest.mark.parametrize("author,extra,expected", [
    ("me", {}, "user"),
    ("me", {"sender_type": "agent", "agent_owner": "me"}, "assistant"),
    ("peer", {}, "assistant"),
])
def test_an_imported_one_to_one_record_takes_this_nodes_role(home, author, extra, expected):
    a_id, c_id = _ids(2)
    monitor = _monitor(c_id, a_id, [c_id])
    record = {"id": "m-1", "role": "assistant", "content": "hello",
              "sender_node_id": a_id if author == "me" else c_id,
              "timestamp": "2026-12-13T10:00:00+00:00", **extra}

    monitor.import_history([record], transport_node_id=c_id)

    assert monitor.message_history[0]["role"] == expected


# --- serving: the chat it was sent in, and nobody else -------------------------------

@pytest.mark.asyncio
async def test_the_member_of_the_chat_gets_the_file_and_another_peer_does_not(home):
    net = _RequestNetwork()
    a_id, c_id, d_id = _ids(3)
    a = _make_node(net, home.parent, a_id, [c_id, d_id], [a_id, c_id, d_id])
    c = _make_node(net, home.parent, c_id, [a_id], [a_id, c_id])
    d = _make_node(net, home.parent, d_id, [a_id], [a_id, d_id])
    sent, data = _remembered(home, c_id)
    own = _att(sent, data)
    # A's own record (as the restore left it) in its chat with C, and the same
    # record planted in its chat with D.
    for peer in (c_id, d_id):
        a.service._get_or_create_conversation_monitor(peer).message_history.append(
            {"id": "a-side", "role": "user", "sender_node_id": a_id, "attachments": [dict(own)]})
    for node in (c, d):
        node.service._get_or_create_conversation_monitor(a_id).message_history.append(
            _peers_copy("their-side", a_id, dict(own, file_path=FOREIGN.format(
                peer=a_id, name="logs.zip"))))

    asked_by_c = await CoreService.request_attachment(c.service, a_id, "their-side")
    final_c = await _outcome(net, c, asked_by_c["request_id"])
    asked_by_d = await CoreService.request_attachment(d.service, a_id, "their-side")
    final_d = await _outcome(net, d, asked_by_d["request_id"])

    assert not net.errors, net.errors
    assert final_c["state"] == "received", final_c
    got = c.monitors[a_id].message_history[0]["attachments"][0]["file_path"]
    assert Path(got).read_bytes() == data
    assert final_d["state"] == "not_held", final_d
    assert net.offers_to(d_id) == [], "no byte of the file went to a peer it was not sent to"


@pytest.mark.asyncio
async def test_a_record_by_another_author_naming_the_sent_file_is_not_served(home):
    net = _RequestNetwork()
    a_id, c_id = _ids(2)
    a = _make_node(net, home.parent, a_id, [c_id], [a_id, c_id])
    c = _make_node(net, home.parent, c_id, [a_id], [a_id, c_id])
    sent, data = _remembered(home, c_id)
    own = _att(sent, data)
    a.service._get_or_create_conversation_monitor(c_id).message_history.append(
        {"id": "a-side", "role": "assistant", "sender_node_id": c_id, "attachments": [dict(own)]})
    c.service._get_or_create_conversation_monitor(a_id).message_history.append(
        _peers_copy("their-side", c_id, dict(own, file_path=FOREIGN.format(
            peer=c_id, name="logs.zip")), role="user"))

    asked = await CoreService.request_attachment(c.service, a_id, "their-side")
    final = await _outcome(net, c, asked["request_id"])

    assert final["state"] == "not_held", final
    assert net.offers_to(c_id) == []


# --- a new session: nothing names the files of that chat any more ---------------------

@pytest.mark.parametrize("preserve", [True, False])
def test_a_new_session_with_one_person_drops_what_was_sent_to_that_person_only(home, preserve):
    me, bob, carol = _ids(3)
    path = _outside_file(home.parent)
    size = path.stat().st_size
    for chat in (bob, carol, GROUP):
        assert sent_files.remember_sent_file(chat, path, size_bytes=size, transfer_id=f"t-{chat}")

    _monitor(bob, me, [bob]).reset_conversation(preserve=preserve)

    left = [e["conversation_id"] for e in sent_files._read(sent_files.default_path())]
    assert left == [carol, GROUP]
    assert path.is_file(), "the person's own file is not this node's to remove"


def test_a_new_session_in_a_group_keeps_its_notes(home):
    me, bob = _ids(2)
    path = _outside_file(home.parent)
    assert sent_files.remember_sent_file(GROUP, path, size_bytes=path.stat().st_size, transfer_id="t")

    _monitor(GROUP, me, [bob]).reset_conversation()

    assert len(sent_files._read(sent_files.default_path())) == 1


@pytest.mark.asyncio
async def test_a_new_session_does_not_wait_for_the_list_and_keeps_what_is_sent_after_it(home):
    me, bob = _ids(2)
    before, after = _outside_file(home.parent, "before.zip"), _outside_file(home.parent, "after.zip")
    size = before.stat().st_size
    assert sent_files.remember_sent_file(bob, before, size_bytes=size, transfer_id="t-1")
    held, let_go = threading.Event(), threading.Event()

    def listed():
        return [Path(e["file_path"]).name for e in sent_files._read(sent_files.default_path())]

    def hold():  # a worker at the list
        with sent_files._LOCK:
            held.set()
            let_go.wait(3)

    worker = threading.Thread(target=hold)
    worker.start()
    assert held.wait(3)
    _monitor(bob, me, [bob]).reset_conversation(preserve=False)
    was_held = sent_files._LOCK.locked()
    let_go.set()
    worker.join()
    assert was_held, "the reset waited for the worker"
    for _ in range(500):
        if listed() == []:
            break
        await asyncio.sleep(0.01)
    assert listed() == []

    moment = datetime.now(timezone.utc)
    await asyncio.sleep(0.05)
    assert sent_files.remember_sent_file(bob, after, size_bytes=size, transfer_id="t-2")
    sent_files.forget_sent_files_of(bob, until=moment)  # the reset's own work came late
    assert listed() == ["after.zip"]
    sent_files.forget_sent_files_of(bob, until=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert listed() == []


@pytest.mark.parametrize("sent_at, stays", [
    (None, False), ("", False), ("yesterday", False),
    ("2026-12-29T09:59:59+00:00", False), ("2026-12-29T10:00:00.5+00:00", True), ("2026-12-29T10:00:01Z", True),
    ("2026-12-29T10:00:01", True), ("2026-12-29T12:30:00+03:00", False), ("2026-12-29T08:30:00-03:00", True),
])
def test_a_new_session_keeps_only_what_is_known_to_be_sent_after_it(home, sent_at, stays):
    _, bob = _ids(2)
    path = _outside_file(home.parent, "a.zip")
    assert sent_files.remember_sent_file(bob, path, size_bytes=path.stat().st_size, transfer_id="t-1")
    store = sent_files.default_path()
    (entry,) = sent_files._read(store)
    entry["sent_at"] = sent_at
    sent_files._write(store, [entry])

    sent_files.forget_sent_files_of(bob, until=datetime(2026, 12, 29, 10, tzinfo=timezone.utc))
    assert len(sent_files._read(store)) == int(stays)


def test_a_file_that_waited_for_the_list_through_a_new_session_belongs_to_the_old_one(home):
    _, bob = _ids(2)
    path = _outside_file(home.parent, "a.zip")
    size = path.stat().st_size
    asked = threading.Event()
    resolve = sent_files.default_path

    def note():
        sent_files.remember_sent_file(bob, path, size_bytes=size, transfer_id="t-1")

    class Lock:
        def __enter__(self):
            asked.set()
            lock.acquire()

        def __exit__(self, *_):
            lock.release()

    lock, held = threading.Lock(), sent_files._LOCK
    lock.acquire()
    sent_files._LOCK = Lock()
    try:
        worker = threading.Thread(target=note)
        worker.start()
        assert asked.wait(3)
        moment = datetime.now(timezone.utc) + timedelta(milliseconds=50)
        while datetime.now(timezone.utc) <= moment:
            asked.clear()
            asked.wait(0.06)
        lock.release()
        worker.join(3)
    finally:
        sent_files._LOCK = held
    assert len(sent_files._read(resolve())) == 1
    sent_files.forget_sent_files_of(bob, until=moment)
    assert sent_files._read(resolve()) == []


def test_a_new_session_with_nothing_sent_writes_no_list(home):
    me, bob = _ids(2)
    _monitor(bob, me, [bob]).reset_conversation()
    assert not sent_files.default_path().exists()
