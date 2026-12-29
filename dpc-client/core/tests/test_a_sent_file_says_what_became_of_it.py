"""The sender's own message says, per file, whether it was delivered.

A message of several files was recorded `completed` the moment it was offered, so
files nobody took read as sent. Each now says waiting, sending, delivered or not
delivered with the reason (`sent_file_status.py`), in a group per member; the
words survive a restart, never leave the node, and `Send again` offers the files
that were not delivered: a group's from the kept copy, a one-to-one file from where
it lies (no copy of it is made: a 28 GB file waited almost five minutes for one and
took its size twice, 2026-12-27).
"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from dpc_client_core import attachment_offers, sent_files
from dpc_client_core import service as service_mod
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.managers import file_transfer_manager as ftm
from dpc_client_core.managers.file_transfer_manager import (
    UNANSWERED_UPLOAD_RELEASE_S,
)
from dpc_client_core.sent_file_status import without_local_path, without_sent_status
from dpc_protocol.commit_integrity import CommitSigner
from tests._file_message_helpers import GROUP, FileNetwork, Node, hold_the_clocks, node_id

A, B, C = node_id("a"), node_id("b"), node_id("c")


@pytest.fixture
def clocks(monkeypatch, tmp_path):
    monkeypatch.setenv("DPC_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path / "home")
    return hold_the_clocks(monkeypatch)


@pytest_asyncio.fixture
async def net(clocks):
    network = FileNetwork()
    yield network
    await network.close()


def pair(net, root, **kw):
    return Node(net, root, "a", "b", **kw), Node(net, root, "b", "a")


async def send(node, to, count, text=""):
    result = await node.service.send_p2p_attachments(to, node.outbox(count), text=text)
    assert result["status"] == "sending", result
    return result["message_id"]


async def shown(node, conversation_id):
    """The newest message's files as the window gets them."""
    node.monitor(conversation_id)
    history = await node.service.get_conversation_history(conversation_id)
    return history["messages"][-1]["attachments"]


def words(attachments):
    return [(a.get("status"), a.get("reason")) for a in attachments]


# --- the words -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_window_is_told_each_step_of_a_file(net, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(accept=[b.questions()[0]["transfer_id"]])
    await net.settle()

    steps = a.named("attachment_status")
    assert [s["status"] for s in steps] == ["waiting", "sending", "delivered"]
    assert {(s["conversation_id"], s["message_id"], s["attachment_index"]) for s in steps} == {(B, message_id, 0)}
    assert len(a.monitor(B).message_history) == 1, "one record, however it ends"


@pytest.mark.asyncio
async def test_a_receiver_that_never_answers_is_released_by_the_sender(net, clocks, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 1)
    await net.settle()
    clocks.run_out(UNANSWERED_UPLOAD_RELEASE_S)
    await net.settle()
    assert words(a.attachments(B)) == [("not_delivered", "no_answer")]
    assert not a.manager.active_transfers


@pytest.mark.asyncio
async def test_a_lost_connection_ends_the_offered_and_the_held_back_files(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 5)
    await net.settle()
    a.connected = []
    for transfer_id in list(a.manager.active_transfers):
        a.manager.active_transfers.pop(transfer_id)  # what the disconnect clean-up does
    await net.until(lambda: words(a.attachments(B)) == [("not_delivered", "peer_disconnected")] * 5,
                    "all five end")


@pytest.mark.asyncio
async def test_an_offer_that_cannot_be_sent_frees_its_slot_and_says_so(net, tmp_path):
    a, b = pair(net, tmp_path)
    net.refuse_to_send.add((A, "FILE_OFFER"))
    await send(a, B, 5)
    await net.until(lambda: words(a.attachments(B)) == [("not_delivered", "send_error")] * 5, "all five end")
    assert not a.manager.active_transfers
    assert a.received(B) == [], "no copy is made"
    net.refuse_to_send.clear()
    message_id = a.monitor(B).message_history[-1]["id"]
    assert (await a.service.send_attachments_again(B, message_id))["status"] == "sending"
    await net.until(lambda: len(b.questions()) >= 3, "sent again, though never offered before")


@pytest.mark.asyncio
async def test_a_connection_that_fails_under_the_chunks_frees_the_slot(net, tmp_path, monkeypatch):
    monkeypatch.setattr(ftm, "RECONNECT_POLL_S", 0.01)
    monkeypatch.setattr(ftm, "REASK_WAIT_S", 0.1)  # nobody asks for the rest within it
    a, b = pair(net, tmp_path)
    net.refuse_to_send.add((A, "FILE_CHUNK"))
    await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(accept=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: words(a.attachments(B)) == [("not_delivered", "send_error")], "it ends")
    assert not a.manager.active_transfers


@pytest.mark.parametrize("quiet_for,given_up", [(-60, False), (0, True)])
@pytest.mark.asyncio
async def test_a_held_back_file_gives_up_only_when_nothing_has_moved(net, tmp_path, monkeypatch, quiet_for, given_up):
    """An upload that never ends must not hold the message for ever."""
    now = [1000.0]
    monkeypatch.setattr(attachment_offers, "_monotonic", lambda: now[0])
    a, b = pair(net, tmp_path, max_uploads=1)
    await send(a, B, 2)
    await net.settle()
    now[0] += attachment_offers.HELD_BACK_QUIET_S + quiet_for
    await asyncio.sleep(0.15)
    want = ("not_delivered", "max_concurrent_transfers") if given_up else ("waiting", None)
    assert words(a.attachments(B)) == [("waiting", None), want]


# --- a restart --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_sender_that_restarts_shows_its_open_offers_as_not_delivered(net, tmp_path):
    # A group: a one-to-one chat keeps nothing over a restart.
    a, b = pair(net, tmp_path)
    await a.service.send_group_attachments(GROUP, a.outbox(5), text="")

    def rows(files):
        return [f["member_status"][B] for f in files]

    await net.settle()
    await b.service.answer_file_offers(accept=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: rows(a.attachments(GROUP))[0]["status"] == "delivered", "the first file")
    await net.settle()
    old = a.manager

    a.start()
    for transfer_id in list(b.manager.active_transfers):  # the receiver saw the connection go
        b.manager.active_transfers.pop(transfer_id)

    assert words(rows(await shown(a, GROUP))) == [("delivered", None)] + [("not_delivered", "node_stopped")] * 4
    old.active_transfers.clear()
    for task in list(old.background_tasks):
        task.cancel()
    # and they can be sent again
    b.connected, before = [A], len(b.questions())
    result = await a.service.send_attachments_again(GROUP, a.monitor(GROUP).message_history[-1]["id"])
    assert result["status"] == "sending", result
    await net.until(lambda: len(b.questions()) >= before + 1, "asked again")
    assert rows(await shown(a, GROUP))[1]["status"] == "waiting"


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", ["one-to-one", "group"])
async def test_a_file_held_back_for_a_slot_reads_as_waiting_when_the_chat_is_opened_again(net, tmp_path, chat):
    a, _b = pair(net, tmp_path)
    if chat == "group":
        result = await a.service.send_group_attachments(GROUP, a.outbox(5), text="")
        conversation = GROUP
    else:
        result = await a.service.send_p2p_attachments(B, a.outbox(5))
        conversation = B
    await net.settle()
    assert len(net.sent(A, "FILE_OFFER")) == 3   # two wait for a slot
    files = await shown(a, conversation)
    rows = [f["member_status"][B] if chat == "group" else f for f in files]
    assert words(rows) == [("waiting", None)] * 5
    again = await a.service.send_attachments_again(conversation, result["message_id"])
    assert again["status"] == "error", "a file still waiting is not offered twice"


@pytest.mark.asyncio
async def test_a_record_from_before_the_words_is_shown_as_it_was(net, tmp_path):
    a, _b = pair(net, tmp_path)
    a.monitor(B).add_message("user", "old", [{"type": "file", "filename": "x.txt", "status": "completed"}],
                             sender_node_id=A, message_id="old-1")
    assert words(await shown(a, B)) == [("completed", None)]
    result = await a.service.send_attachments_again(B, "old-1")
    assert result["status"] == "error"


# --- send again ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_again_offers_only_the_files_not_delivered_under_the_same_message(net, clocks, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 3, text="clips")
    await net.settle()
    ids = [q["transfer_id"] for q in b.questions()]
    await b.service.answer_file_offers(accept=ids[:1], reject=ids[1:])
    await net.until(lambda: a.statuses(B) == ["delivered", "not_delivered", "not_delivered"], "the first answer")
    result = await a.service.send_attachments_again(B, message_id)
    assert result["status"] == "sending", result
    await net.until(lambda: len(b.questions()) == 5, "asked again: an answer was about the earlier offer")
    again = b.questions()[3:]
    assert [f["filename"] for f in again[0]["attachment_list"]] == ["clip1.mp4", "clip2.mp4"]
    assert {(q["bundle_message_id"], q["text"]) for q in again} == {(message_id, "clips")}
    await b.service.answer_file_offers(accept=[q["transfer_id"] for q in again])
    await net.until(lambda: a.statuses(B) == ["delivered"] * 3, "delivered")
    await net.settle()

    assert len(a.monitor(B).message_history) == len(b.monitor(A).message_history) == 1
    assert b.received(A) == ["clip0.mp4", "clip1.mp4", "clip2.mp4"]
    assert (await a.service.send_attachments_again(B, message_id))["status"] == "error", "nothing is left"


@pytest.mark.asyncio
async def test_send_again_of_one_file_leaves_the_others_as_they_are(net, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 3)
    await net.settle()
    await b.service.answer_file_offers(reject=[q["transfer_id"] for q in b.questions()])
    await net.until(lambda: a.statuses(B) == ["not_delivered"] * 3, "refused")
    await a.service.send_attachments_again(B, message_id, [2])
    await net.until(lambda: len(b.questions()) == 4, "asked again")
    assert a.statuses(B) == ["not_delivered", "not_delivered", "waiting"]


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["deleted", "changed"])
async def test_send_again_says_when_the_file_is_gone_or_nobody_is_connected(net, tmp_path, what):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(reject=[b.questions()[0]["transfer_id"]])
    await net.settle()
    a.connected = []
    assert "Not connected" in (await a.service.send_attachments_again(B, message_id))["message"]
    a.connected = [B]
    where = tmp_path / "a" / "outbox" / "clip0.mp4"
    where.unlink() if what == "deleted" else where.write_bytes(b"another file by now")
    assert "not on this node" in (await a.service.send_attachments_again(B, message_id))["message"]


@pytest.mark.asyncio
async def test_a_one_to_one_file_is_sent_from_where_it_lies_and_never_deleted(net, tmp_path):
    a, b = pair(net, tmp_path)
    item = a.outbox(1)[0]
    await send(a, B, 1)
    await net.settle()
    [att] = a.attachments(B)
    assert (att["file_path"], a.received(B)) == (item["file_path"], [])
    [up] = a.manager.active_transfers
    await a.manager.cancel_transfer(up)
    assert (tmp_path / "a" / "outbox" / "clip0.mp4").exists(), "it is the person's own file"
    assert "available" not in (await shown(a, B))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,kept", [("song.mp3", True), ("photo.png", True), ("photo.webp", True), ("song.opus", True), ("film.mp4", False), ("no-suffix", False)])
async def test_only_a_file_the_window_plays_or_shows_is_copied_to_where_it_can_read_it(net, tmp_path, name, kept):
    a, b = pair(net, tmp_path)
    a.outbox(0)
    path = tmp_path / "a" / "outbox" / name
    path.write_bytes(b"bytes")
    await a.service.send_p2p_attachments(B, [{"kind": "file", "file_path": str(path)}])
    assert a.received(B) == ([name] if kept else [])
    assert path.exists()


@pytest.mark.asyncio
async def test_a_file_not_delivered_is_sent_again_after_a_restart_from_where_it_lies(net, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(reject=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: a.statuses(B) == ["not_delivered"], "refused")
    a.manager.sent_from.clear()  # what a restart forgets
    assert (await a.service.send_attachments_again(B, message_id))["status"] == "sending"


@pytest.mark.asyncio
async def test_send_again_does_not_send_a_path_only_the_record_names(net, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(reject=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: a.statuses(B) == ["not_delivered"], "refused")
    secret = tmp_path / "node.key"
    secret.write_bytes(bytes([65]) * 1000)  # the size of the file sent
    a.attachments(B)[0]["file_path"] = str(secret)
    assert "not on this node" in (await a.service.send_attachments_again(B, message_id))["message"]


@pytest.mark.asyncio
async def test_a_file_of_the_same_size_written_since_is_not_sent_again_as_the_old_one(net, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(reject=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: a.statuses(B) == ["not_delivered"], "refused")
    where = tmp_path / "a" / "outbox" / "clip0.mp4"
    then = where.stat().st_mtime_ns
    where.write_bytes(bytes([90]) * 1000)
    os.utime(where, ns=(then, then + 2_000_000_000))
    assert "not on this node" in (await a.service.send_attachments_again(B, message_id))["message"]


async def ask_for(net, asker, holder, message_id):
    """FILE_REQUEST for the file of a one-to-one message; what the holder answers it with."""
    [att] = holder.attachments(asker.me)
    net.frames.clear()
    said = []
    send_to = holder.manager.p2p_manager.send_message_to_peer

    async def spy(to, message):
        said.append((message["command"], message["payload"].get("reason")))
        await send_to(to, message)

    holder.manager.p2p_manager.send_message_to_peer = spy
    await holder.manager.file_requests.handle_request(asker.me, {
        "request_id": "r-1", "message_id": message_id, "filename": att["filename"],
        "size_bytes": att["size_bytes"], "attachment_index": 0})
    holder.manager.p2p_manager.send_message_to_peer = send_to
    return said


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["unchanged", "other bytes", "cancelled"])
async def test_a_peer_gets_by_asking_only_the_file_that_was_sent_to_it(net, tmp_path, what):
    """The file lies where its owner writes, and the owner may have taken the offer back."""
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    if what == "cancelled":
        await a.manager.cancel_transfer(next(iter(a.manager.active_transfers)))
        await net.until(lambda: not any(e["transfer_ids"] or e["hash"] for e in sent_files._read(sent_files.default_path())),
                        "taken back")
    else:
        await b.service.answer_file_offers(reject=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: a.statuses(B) == ["not_delivered"], "not delivered")
    if what == "other bytes":
        (tmp_path / "a" / "outbox" / "clip0.mp4").write_bytes(bytes([90]) * 1000)
    said = await ask_for(net, b, a, message_id)
    assert said == ([("FILE_OFFER", None)] if what == "unchanged" else [("FILE_REQUEST_DECLINED", "not_held")])


def noted(chat):
    return [(Path(e["file_path"]).name, len(e["transfer_ids"]), bool(e["hash"]))
            for e in sent_files._read(sent_files.default_path()) if e["conversation_id"] == chat]


@pytest.mark.asyncio
async def test_every_file_the_message_may_still_send_is_on_the_list_offered_or_not(net, tmp_path):
    """The web client's bridge removes an uploaded file the list does not name."""
    a = Node(net, tmp_path, "a", "b", max_uploads=1)
    Node(net, tmp_path, "b", "a")
    await send(a, B, 3)  # one slot: the others are held back
    await net.settle()
    assert sorted(noted(B)) == [("clip0.mp4", 1, True), ("clip1.mp4", 0, False), ("clip2.mp4", 0, False)]


@pytest.mark.asyncio
async def test_a_file_whose_offer_failed_is_on_the_list_once_and_so_after_it_is_sent_again(net, tmp_path):
    a, _b = pair(net, tmp_path)
    net.refuse_to_send.add((A, "FILE_OFFER"))
    message_id = await send(a, B, 1)
    await net.until(lambda: a.statuses(B) == ["not_delivered"], "not offered")
    assert noted(B) == [("clip0.mp4", 0, False)]
    net.refuse_to_send.clear()
    await a.service.send_attachments_again(B, message_id)
    await net.until(lambda: a.manager.active_transfers, "offered again")
    await net.settle()
    assert noted(B) == [("clip0.mp4", 1, True)]
    await a.manager.cancel_transfer(next(iter(a.manager.active_transfers)))
    await net.until(lambda: noted(B) == [("clip0.mp4", 0, False)], "taken back, and may be sent again")
    await a.service.send_attachments_again(B, message_id)
    await net.until(lambda: noted(B) == [("clip0.mp4", 1, True)], "offered once more")


@pytest.mark.asyncio
async def test_a_cancel_takes_back_its_own_offer_and_not_an_earlier_one(net, tmp_path):
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 1)
    await net.settle()
    await b.service.answer_file_offers(reject=[b.questions()[0]["transfer_id"]])
    await net.until(lambda: a.statuses(B) == ["not_delivered"], "refused")
    first = a.attachments(B)[0]["transfer_id"]
    await a.service.send_attachments_again(B, message_id)
    await net.until(lambda: a.manager.active_transfers, "offered again")
    await net.settle()
    await a.manager.cancel_transfer(next(iter(a.manager.active_transfers)))
    await net.settle()
    [noted] = sent_files._read(sent_files.default_path())
    assert noted["transfer_ids"] == [first]


# --- a group ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_group_file_says_who_got_it_and_send_again_goes_to_the_others(net, tmp_path):
    a = Node(net, tmp_path, "a", "bc")
    b, c = Node(net, tmp_path, "b", "a"), Node(net, tmp_path, "c", "a")
    b.service.group_manager.get_group = c.service.group_manager.get_group = a.service.group_manager.get_group
    a.connected = [B]
    result = await a.service.send_group_file(GROUP, a.outbox(1)[0]["file_path"])
    await net.settle()
    await b.service.answer_file_offers(accept=[b.questions()[0]["transfer_id"]])

    def rows():
        return a.attachments(GROUP)[0]["member_status"]

    await net.until(lambda: rows()[B]["status"] == "delivered", "the connected member")
    assert (rows()[C]["status"], rows()[C]["reason"]) == ("not_delivered", "offline")

    a.connected = [B, C]
    again = await a.service.send_attachments_again(GROUP, a.monitor(GROUP).message_history[-1]["id"])
    assert again["status"] == "sending", (again, result)
    await net.until(lambda: len(c.questions()) == 1, "the member who was away is asked")
    await c.service.answer_file_offers(accept=[c.questions()[0]["transfer_id"]])
    await net.until(lambda: rows()[C]["status"] == "delivered", "and gets it")
    assert len(b.questions()) == 1, "who has the file is not offered it again"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["one file", "a bundle", "held back"])
async def test_a_member_removed_while_the_file_is_hashed_is_not_offered_it(net, tmp_path, monkeypatch, how):
    a = Node(net, tmp_path, "a", "bc", max_uploads=1 if how == "held back" else 3)
    b, c = Node(net, tmp_path, "b", "a"), Node(net, tmp_path, "c", "a")
    group = SimpleNamespace(group_id=GROUP, members=[A, B, C], name="team")
    for node in (a, b, c):
        node.service.group_manager.get_group = lambda _g: group
    hashed = a.manager.compute_file_fingerprint

    async def remove_b_meanwhile(*args, **kw):
        if how != "held back" and B in group.members:
            group.members.remove(B)
        return await hashed(*args, **kw)

    monkeypatch.setattr(a.manager, "compute_file_fingerprint", remove_b_meanwhile)
    [item] = a.outbox(1)
    if how == "one file":
        await a.service.send_group_file(GROUP, item["file_path"])
    else:
        await a.service.send_group_attachments(GROUP, [item])
    if how == "held back":  # B holds the only slot; C waits for it and leaves
        group.members.remove(C)
        await net.settle()
        await b.service.answer_file_offers(accept=[b.questions()[0]["transfer_id"]])
    gone, stays = (C, b) if how == "held back" else (B, c)

    def rows():
        return a.attachments(GROUP)[0]["member_status"]

    await net.until(lambda: rows()[gone]["status"] == "not_delivered", "the one who left")
    assert rows()[gone]["reason"] == "not_a_member"
    assert not net.nodes[gone].questions()
    await net.until(lambda: stays.questions(), "the next member is offered it")


# --- history sync and the signature ------------------------------------------------------


@pytest.mark.asyncio
async def test_history_sync_carries_no_status_and_no_path_and_the_record_still_verifies(
        net, tmp_path, signing_identity, monkeypatch):
    key = signing_identity.private_key.public_key()
    monkeypatch.setattr(CommitSigner, "verify_signature", staticmethod(
        lambda node, digest, signature, **_kw: CommitSigner.verify_with_public_key(key, digest, signature)))
    a, b = pair(net, tmp_path)
    message_id = await send(a, B, 2, text="clips")
    await net.settle()
    ids = [q["transfer_id"] for q in b.questions()]
    await b.service.answer_file_offers(accept=ids[:1], reject=ids[1:])
    await net.until(lambda: a.statuses(B) == ["delivered", "not_delivered"], "one of each")

    exported = a.monitor(B).export_history()

    text = json.dumps(exported)
    for word in ("not_delivered", "user_rejected", "member_status", '"reason"', "delivered"):
        assert word not in text
    assert str(tmp_path.name) not in text, "no path of this disk"
    assert [att["file_path"] for att in exported[0]["attachments"]] == ["clip0.mp4", "clip1.mp4"]
    assert a.statuses(B) == ["delivered", "not_delivered"], "the record itself keeps them"

    reader = ConversationMonitor(conversation_id=B, participants=[], llm_manager=None)
    reader._get_conversation_dir = lambda: tmp_path / "reader"
    assert reader.merge_history(json.loads(text)) == 1
    [record] = reader.message_history
    assert (record["id"], record["verification"]) == (message_id, "verified")


@pytest.mark.parametrize("arrive", ["merge_history", "import_history"])
def test_a_status_that_arrives_with_a_record_is_dropped(tmp_path, monkeypatch, arrive):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    reader = ConversationMonitor(conversation_id=GROUP, participants=[], llm_manager=None)
    getattr(reader, arrive)([{"id": "m1", "role": "peer", "content": "x", "sender_node_id": A, "attachments": [
        {"type": "file", "filename": "x.txt", "size_bytes": 1, "status": "delivered", "reason": "r",
         "member_status": {C: {"status": "delivered"}}},
        {"type": "file", "filename": "y.txt", "size_bytes": 1, "status": "completed"},
    ]}])
    first, second = reader.message_history[-1]["attachments"]
    assert not {"status", "reason", "member_status"} & set(first)
    assert second["status"] == "completed", "an older record keeps its word"


@pytest.mark.parametrize("path,name", [
    ("D:\\store\\files\\x.txt", "x.txt"), ("/srv/store/files/x.txt", "x.txt"), ("x.txt", "x.txt"),
])
def test_a_path_travels_as_the_name_alone(path, name):
    assert without_local_path({"file_path": path})["file_path"] == name


def test_an_attachment_with_nothing_local_is_passed_through_untouched():
    attachment = {"type": "file", "filename": "x", "status": "completed"}
    assert without_sent_status(attachment) is attachment
    assert without_local_path(attachment) is attachment
