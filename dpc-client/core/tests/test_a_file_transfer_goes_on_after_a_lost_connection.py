"""A file under way outlives a lost connection and goes on from where it stopped.

Live, 2026-12-27: a 28 GB file to a node on the same network broke at 10.6 % with
WinError 64; the two nodes were connected again two seconds later. The sender had
dropped the upload at the first failed write, while the receiver kept its part and
asked for the missing chunks three times, to `unknown upload`, before it gave up.

Two whole nodes over `FileNetwork`; cutting it is what a dead link does: a send
fails and the frames on their way are gone.
"""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio

from dpc_client_core import service as service_mod
from dpc_client_core.managers import file_transfer_manager as ftm
from dpc_client_core.managers.file_transfer_manager import SMALL_FILE_CHUNK_BYTES, TransferStatus
from tests._file_message_helpers import FileNetwork, Node, hold_the_clocks, node_id

A, B = node_id("a"), node_id("b")
CHUNKS = 20
SIZE = SMALL_FILE_CHUNK_BYTES * CHUNKS - 7


@pytest_asyncio.fixture
async def net(monkeypatch, tmp_path):
    monkeypatch.setenv("DPC_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(ftm, "RECONNECT_POLL_S", 0.01)
    hold_the_clocks(monkeypatch)
    network = FileNetwork()
    yield network
    await network.close()


def pair(net, root):
    a, b = Node(net, root, "a", "b"), Node(net, root, "b", "a")
    for node in (a, b):
        node.service._user_disconnected_peers = set()
        node.service._history_requested_peers = set()
        node.service.history_requests = SimpleNamespace(forget_peer=lambda peer: None)
    return a, b


async def lost(node, peer):
    """What P2PManager does when a link ends: the entry goes, then the callback."""
    node.service.p2p_manager.peers.pop(peer, None)
    await node.service._handle_peer_disconnected(peer)


def connected(node, peer, tell=True):
    node.service.p2p_manager.peers[peer] = SimpleNamespace(node_id=peer, connection_type="webrtc")
    if tell:
        node.manager.peers_changed()


async def sending(net, a, b, stop_at):
    """The file on its way, cut once B holds `stop_at` chunks; (transfer at A, transfer at B)."""
    [item] = a.outbox(1, SIZE)
    assert (await a.service.send_p2p_attachments(B, [item]))["status"] == "sending"
    await net.settle()
    [up], [down] = a.manager.active_transfers.values(), b.manager.active_transfers.values()
    if stop_at is not None:
        down.progress_callback = lambda _tid, got, _total: setattr(net, "cut", net.cut or got == stop_at)
    await b.service.answer_file_offers(accept=[down.transfer_id])
    if stop_at is not None:
        await net.until(lambda: net.cut, "the link is cut")
        await net.until(lambda: up.stream is None, "the sender stops")
        down.progress_callback = None
    return up, down


def chunks_sent(net):
    return [p["chunk_index"] for p in net.sent(A, "FILE_CHUNK")]


def arrived(a, b):
    folder = b.conversation_dir(A) / "files"
    return [p.read_bytes() for p in folder.glob("*")] == [bytes([65]) * SIZE] and a.statuses(B) == ["delivered"]


# --- it goes on ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", [1, 8, CHUNKS - 1])
async def test_a_file_goes_on_from_the_first_missing_chunk_once_both_are_connected(net, tmp_path, stop_at):
    a, b = pair(net, tmp_path)
    up, down = await sending(net, a, b, stop_at)
    await lost(a, B)
    await lost(b, A)
    assert a.statuses(B) == ["sending"] and up.transfer_id in a.manager.active_transfers
    for node in (a, b):
        await net.until(lambda: node.named("file_transfer_progress")[-1].get("peer_disconnected"), "the window is told")
    net.frames.clear()

    net.cut = False
    connected(a, B)
    connected(b, A)
    await net.until(lambda: arrived(a, b), "the file arrives")

    assert [p["chunk_index"] for p in net.sent(B, "FILE_CHUNK_RETRY")] == [stop_at], "one ask, one index"
    assert chunks_sent(net) == list(range(stop_at, CHUNKS)), "nothing B has is sent again"
    assert not a.manager.active_transfers and not b.manager.active_transfers
    assert len(b.monitor(A).message_history) == 1


@pytest.mark.asyncio
async def test_chunks_lost_on_their_way_before_the_break_are_sent_again(net, tmp_path):
    """The sender was past them: it had sent up to 2981 and the receiver had 2976."""
    a, b = pair(net, tmp_path)
    net.lose = lambda frm, command, p: command == "FILE_CHUNK" and p["chunk_index"] in (5, 6)
    up, _down = await sending(net, a, b, 8)
    assert up.unsent_from >= 10
    net.lose, net.cut = None, False
    net.frames.clear()
    connected(a, B)
    connected(b, A)  # neither side was told of a disconnect: the new link replaced the old
    await net.until(lambda: arrived(a, b), "the file arrives")
    assert chunks_sent(net) == list(range(5, CHUNKS))


@pytest.mark.asyncio
async def test_an_older_receiver_that_asks_only_after_a_silence_is_served_too(net, tmp_path, monkeypatch):
    monkeypatch.setattr(ftm, "RECEIVE_STALL_TIMEOUT_S", 0.3)
    a, b = pair(net, tmp_path)
    await sending(net, a, b, 8)
    await lost(a, B)
    net.cut = False
    net.frames.clear()
    connected(a, B)
    connected(b, A, tell=False)  # it knows nothing of the new link
    await net.until(lambda: arrived(a, b), "the file arrives")
    sent = chunks_sent(net)
    assert sorted(set(sent)) == list(range(8, CHUNKS))
    assert len(sent) <= CHUNKS - 8 + 2, f"its batch of asks is not answered beside the stream: {sent}"


@pytest.mark.asyncio
async def test_a_second_break_is_outlived_like_the_first(net, tmp_path):
    a, b = pair(net, tmp_path)
    up, down = await sending(net, a, b, 4)
    for stop_at in (9, None):
        await lost(a, B)
        await lost(b, A)
        if stop_at:
            down.progress_callback = lambda _t, got, _n, at=stop_at: setattr(net, "cut", net.cut or got == at)
        else:
            down.progress_callback = None
        net.cut = False
        connected(a, B)
        connected(b, A)
        if stop_at:
            await net.until(lambda: net.cut, "cut again")
            await net.until(lambda: up.stream is None, "the sender stops")
    await net.until(lambda: arrived(a, b), "the file arrives")


@pytest.mark.asyncio
async def test_a_file_complete_lost_with_the_connection_is_said_again(net, tmp_path):
    a, b = pair(net, tmp_path)
    net.lose = lambda frm, command, p: command == "FILE_COMPLETE"
    await sending(net, a, b, None)
    await net.until(lambda: not b.manager.active_transfers, "B has the file")
    await net.settle()  # its FILE_COMPLETE has been lost, not merely sent
    await lost(a, B)
    await lost(b, A)
    net.lose = None
    assert a.statuses(B) == ["sending"]
    connected(a, B)
    connected(b, A)
    await net.until(lambda: arrived(a, b), "A learns of it")
    connected(b, A)
    await net.settle()
    assert not a.manager.active_transfers


@pytest.mark.asyncio
@pytest.mark.parametrize("back_during_the_check", [False, True])
async def test_a_connection_lost_while_the_file_is_checked_loses_neither_the_file_nor_its_message(
        net, tmp_path, monkeypatch, back_during_the_check):
    # A receiver at its check asks for nothing, however long the check takes
    monkeypatch.setattr(ftm, "REASK_WAIT_S", 0.1)
    monkeypatch.setattr(ftm, "RECEIVER_CHECK_BYTES_PER_S", SIZE / 5)
    a, b = pair(net, tmp_path)
    checking, go_on = asyncio.Event(), asyncio.Event()
    real = b.manager._hash_in_executor
    real_whole = b.manager._compute_file_hash_async

    async def slow(*args, **kw):
        checking.set()
        await go_on.wait()
        return await real(*args, **kw)

    async def slow_whole(*args, **kw):
        checking.set()
        await go_on.wait()
        return await real_whole(*args, **kw)

    monkeypatch.setattr(b.manager, "_hash_in_executor", slow)
    monkeypatch.setattr(b.manager, "_compute_file_hash_async", slow_whole)
    await sending(net, a, b, None)
    await asyncio.wait_for(checking.wait(), 5)
    net.cut = True
    await lost(a, B)
    await lost(b, A)
    if back_during_the_check:
        net.cut = False
        connected(a, B)
        connected(b, A)
        await asyncio.sleep(0.5)
        go_on.set()
        await net.until(lambda: arrived(a, b), "A learns of it")
        return
    go_on.set()
    await net.until(lambda: not b.manager.active_transfers, "B finishes alone")
    assert len(b.monitor(A).message_history) == 1
    net.cut = False
    connected(a, B)
    connected(b, A)
    await net.until(lambda: arrived(a, b), "A learns of it")


# --- it ends ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_peer_that_stays_away_ends_the_transfer_on_both_sides(net, tmp_path, monkeypatch):
    monkeypatch.setattr(ftm, "TRANSFER_RECONNECT_WAIT_S", 0.3)
    monkeypatch.setattr(ftm, "RECEIVE_STALL_TIMEOUT_S", 0.3)
    a, b = pair(net, tmp_path)
    await sending(net, a, b, 8)
    await lost(a, B)
    await lost(b, A)
    await net.until(lambda: not a.manager.active_transfers and not b.manager.active_transfers, "both let go")
    [att] = a.attachments(B)
    assert (att["status"], att["reason"]) == ("not_delivered", "peer_disconnected")
    for node in (a, b):
        await net.until(lambda: node.named("file_transfer_cancelled"), "the window is told")
        assert [e["reason"] for e in node.named("file_transfer_cancelled")] == ["peer_disconnected"]
    assert not list((tmp_path / "b").rglob("*.tmp"))


@pytest.mark.asyncio
async def test_nothing_is_streamed_to_a_peer_that_came_back_without_the_download(net, tmp_path, monkeypatch):
    monkeypatch.setattr(ftm, "REASK_WAIT_S", 0.2)
    a, b = pair(net, tmp_path)
    await sending(net, a, b, 8)
    await lost(a, B)
    b.manager.active_transfers.clear()  # it restarted
    net.cut = False
    net.frames.clear()
    connected(a, B)
    connected(b, A)
    await net.until(lambda: not a.manager.active_transfers, "the slot is free")
    assert chunks_sent(net) == []
    assert a.attachments(B)[0]["reason"] == "peer_disconnected"


@pytest.mark.asyncio
async def test_a_disconnect_by_hand_ends_it_at_once(net, tmp_path):
    a, b = pair(net, tmp_path)
    await sending(net, a, b, 8)
    a.service._user_disconnected_peers.add(B)
    await lost(a, B)
    assert not a.manager.active_transfers
    assert a.attachments(B)[0]["reason"] == "peer_disconnected"


@pytest.mark.asyncio
async def test_a_file_cancelled_while_the_peer_was_away_ends_there_when_it_asks(net, tmp_path):
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    await lost(a, B)
    await lost(b, A)
    await a.manager.cancel_transfer(up.transfer_id)
    net.cut = False
    net.frames.clear()
    connected(a, B)
    connected(b, A)
    await net.until(lambda: not b.manager.active_transfers, "B lets go")
    assert chunks_sent(net) == []
    assert not list((tmp_path / "b").rglob("*.tmp"))


@pytest.mark.asyncio
async def test_a_late_word_of_the_old_connection_does_not_stop_the_new_one(net, tmp_path):
    """The callback comes after a slow status update; the peer may be back before it."""
    a, b = pair(net, tmp_path)
    up, down = await sending(net, a, b, 8)
    net.cut = False
    net.chunks_go.clear()  # or a fast machine sends the rest between two looks
    connected(a, B)
    connected(b, A)
    await net.until(lambda: up.stream is not None, "it goes on")
    await a.service._handle_peer_disconnected(B)
    await b.service._handle_peer_disconnected(A)
    assert up.stream is not None and down.peer_lost_at is None
    net.chunks_go.set()
    await net.until(lambda: arrived(a, b), "the file arrives")


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", [-1, CHUNKS, "3", True, None])
async def test_an_ask_for_no_chunk_of_the_file_starts_nothing(net, tmp_path, asked):
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    await lost(a, B)
    net.cut = False
    net.frames.clear()
    connected(a, B)
    await a.manager.handle_file_chunk_retry(B, {"transfer_id": up.transfer_id, "chunk_index": asked})
    await a.manager.handle_file_chunk_retry(node_id("c"), {"transfer_id": up.transfer_id, "chunk_index": 8})
    assert up.stream is None and up.status == TransferStatus.TRANSFERRING
    assert chunks_sent(net) == []


# --- what the review of 2026-12-27 found --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_peer_only_gone_from_the_list_does_not_keep_the_slot(net, tmp_path, monkeypatch, by_hand):
    """A closed WebRTC connection changes the list and says no more."""
    monkeypatch.setattr(ftm, "TRANSFER_RECONNECT_WAIT_S", 0.3)
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    a.manager._stop_reconnect_wait(up)  # the failed write had not started it
    a.service.p2p_manager.peers.pop(B)
    a.manager.peers_changed({B} if by_hand else ())
    assert (up.reconnect_wait is None) == by_hand, "a disconnect by hand ends it on its own path"
    if not by_hand:
        await net.until(lambda: not a.manager.active_transfers, "the slot is free")


@pytest.mark.asyncio
async def test_a_window_that_cannot_be_told_does_not_keep_the_slot(net, tmp_path, monkeypatch):
    monkeypatch.setattr(ftm, "TRANSFER_RECONNECT_WAIT_S", 0.3)
    a, b = pair(net, tmp_path)
    await sending(net, a, b, 8)
    tell = a.manager.local_api.broadcast_event

    async def broken(name, payload):
        if payload.get("peer_disconnected"):
            raise RuntimeError("the window is gone")
        await tell(name, payload)

    monkeypatch.setattr(a.manager.local_api, "broadcast_event", broken)
    a.manager._stop_reconnect_wait(next(iter(a.manager.active_transfers.values())))
    await lost(a, B)
    await net.until(lambda: not a.manager.active_transfers, "the slot is free")


@pytest.mark.asyncio
@pytest.mark.parametrize("further", [False, True])
async def test_an_upload_asked_for_the_same_chunk_time_and_again_ends(net, tmp_path, monkeypatch, further):
    monkeypatch.setattr(ftm, "MAX_FRUITLESS_ASKS", 3)
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    net.cut, net.lose = False, lambda frm, command, p: command == "FILE_CHUNK"
    for n in range(4):
        assert up.transfer_id in a.manager.active_transfers
        connected(a, B, tell=False)
        await a.manager.handle_file_chunk_retry(
            B, {"transfer_id": up.transfer_id, "chunk_index": 8 + n * further})
    assert (up.transfer_id in a.manager.active_transfers) == further
    if not further:
        assert a.statuses(B) == ["not_delivered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("further", [False, True])
async def test_a_download_no_connection_brings_a_chunk_of_ends(net, tmp_path, monkeypatch, further):
    monkeypatch.setattr(ftm, "MAX_FRUITLESS_ASKS", 3)
    a, b = pair(net, tmp_path)
    _up, down = await sending(net, a, b, 8)
    net.cut, net.lose = False, lambda frm, command, p: command == "FILE_CHUNK"
    for n in range(4):
        assert down.transfer_id in b.manager.active_transfers
        if further:
            down.chunks_received.add(8 + n)
        connected(b, A)
        await net.settle(quiet_s=0.1)
    assert (down.transfer_id in b.manager.active_transfers) == further
    if not further:
        assert b.named("file_transfer_cancelled")[-1]["reason"] == "missing_chunks"


@pytest.mark.asyncio
async def test_a_second_accept_does_not_start_a_waiting_upload_over(net, tmp_path):
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    await lost(a, B)
    net.cut = False
    net.frames.clear()
    connected(a, B)
    await a.manager.handle_file_accept(B, up.transfer_id)
    assert up.stream is None and chunks_sent(net) == []


@pytest.mark.asyncio
async def test_only_the_peer_that_was_offered_a_file_can_accept_it(net, tmp_path):
    a, b = pair(net, tmp_path)
    await a.service.send_p2p_attachments(B, a.outbox(1, SIZE))
    await net.settle()
    [up] = a.manager.active_transfers.values()
    await a.manager.handle_file_accept(node_id("c"), up.transfer_id)
    assert up.status == TransferStatus.PENDING and chunks_sent(net) == []
    await a.manager.handle_file_accept(B, up.transfer_id)
    assert up.status != TransferStatus.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize("now", ["shorter", "other bytes"])
async def test_a_file_changed_while_the_peer_was_away_is_not_sent_on(net, tmp_path, now):
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    if now == "shorter":
        up.chunk_hashes = []  # the length alone has to tell
    await lost(a, B)
    await lost(b, A)
    where = tmp_path / "a" / "outbox" / "clip0.mp4"
    where.write_bytes(bytes([65]) * (SMALL_FILE_CHUNK_BYTES * 10) if now == "shorter" else bytes([90]) * SIZE)
    net.cut = False
    net.frames.clear()
    connected(a, B)
    connected(b, A)
    await net.until(lambda: not a.manager.active_transfers and not b.manager.active_transfers, "both let go")
    assert a.statuses(B) == ["not_delivered"] and b.received(A) == []
    assert [p["reason"] for p in net.sent(A, "FILE_CANCEL")] == ["send_error"]


@pytest.mark.asyncio
async def test_the_pause_is_no_part_of_the_receivers_speed(net, tmp_path, monkeypatch):
    a, b = pair(net, tmp_path)
    _up, down = await sending(net, a, b, 8)
    done, before = down.speed.done, down.speed
    await lost(b, A)
    net.cut, net.lose = False, lambda frm, command, p: command == "FILE_CHUNK"
    connected(b, A)
    await net.until(lambda: down.speed is not before, "it asks again")
    assert down.speed.done == done and down.speed.moved == 0


@pytest.mark.asyncio
async def test_the_waiting_row_counts_only_what_was_handed_over(net, tmp_path):
    a, b = pair(net, tmp_path)
    up, _down = await sending(net, a, b, 8)
    up.unsent_from = CHUNKS  # the window that was cut reached to the end
    await lost(a, B)
    await a.manager._tell_ui_waiting(up)
    assert a.named("file_transfer_progress")[-1]["progress_percent"] == int(up.speed.done / SIZE * 100) < 100
