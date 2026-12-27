"""`get_file_transfer`: what a transfer is doing or how it ended, by its id.

The end of a transfer was announced once, as an event. A client that was away at
that moment had no way to learn it: `get_file_offers` lists open questions only.
"""

import json

import pytest
import pytest_asyncio

from dpc_client_core import service as service_mod
from dpc_client_core.local_api import ALLOWED_COMMANDS, READ_ONLY_COMMANDS
from dpc_client_core.managers import file_transfer_manager as ftm
from tests._file_message_helpers import FileNetwork, Node, hold_the_clocks, node_id

A, B = node_id("a"), node_id("b")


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


async def offered(net, root, count=1):
    """Two nodes and `count` files of A waiting for B's answer."""
    a, b = Node(net, root, "a", "b"), Node(net, root, "b", "a")
    result = await a.service.send_p2p_attachments(B, a.outbox(count), text="")
    assert result["status"] == "sending", result
    await net.until(lambda: len(b.questions()) == count, "the questions")
    await net.settle()  # the answer clocks start after the question is shown
    return a, b, [q["transfer_id"] for q in b.questions()]


async def state(node, transfer_id):
    answer = await node.service.get_file_transfer(transfer_id)
    assert answer["status"] == "success", answer
    json.dumps(answer)
    return answer["transfer"]


@pytest.mark.asyncio
async def test_a_completed_transfer_names_the_file_on_both_sides(net, tmp_path):
    a, b, [transfer_id] = await offered(net, tmp_path)
    waiting = await state(b, transfer_id)
    assert (waiting["status"], waiting["file_path"], waiting["ended_at"]) == ("pending", None, None)

    await b.service.answer_file_offers(accept=[transfer_id])
    assert (await state(b, transfer_id))["status"] == "transferring", "accepted and not here yet"
    await net.settle()

    got = await state(b, transfer_id)
    assert (got["status"], got["direction"], got["node_id"], got["filename"]) == (
        "completed", "download", A, "clip0.mp4")
    assert got["ended_at"] and got["reason"] is None
    with open(got["file_path"], "rb") as f:
        assert f.read() == b"A" * 1000
    [done] = [e for e in b.named("file_transfer_complete") if e["transfer_id"] == transfer_id]
    assert done["file_path"] == got["file_path"], "the event names the same file"
    sent = await state(a, transfer_id)
    assert (sent["status"], sent["direction"], sent["node_id"]) == ("completed", "upload", B)
    [told] = [e for e in a.named("file_transfer_complete") if e["transfer_id"] == transfer_id]
    assert told["file_path"] == sent["file_path"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("ends_as", [ftm.TransferStatus.FAILED, ftm.TransferStatus.CANCELLED])
async def test_the_event_of_an_end_carries_the_word_a_later_question_gets(net, tmp_path, ends_as):
    _a, b, [transfer_id] = await offered(net, tmp_path)
    transfer = b.manager.active_transfers[transfer_id]
    await b.manager._fail_download(A, transfer, "why", ends_as)
    [event] = [e for e in b.named("file_transfer_cancelled") if e["transfer_id"] == transfer_id]
    assert event["status"] == (await state(b, transfer_id))["status"] == ends_as.value


@pytest.mark.asyncio
async def test_a_refused_file_says_so_and_names_no_path_at_the_receiver(net, tmp_path):
    a, b, [transfer_id] = await offered(net, tmp_path)
    await b.service.answer_file_offers(reject=[transfer_id])
    await net.settle()
    refused = await state(b, transfer_id)
    assert (refused["status"], refused["file_path"]) == ("cancelled", None)
    sent = await state(a, transfer_id)
    assert (sent["status"], sent["reason"]) == ("cancelled", "user_rejected")


@pytest.mark.asyncio
async def test_an_offer_nobody_answered_ends_as_no_answer(net, clocks, tmp_path):
    _a, b, [transfer_id] = await offered(net, tmp_path)
    clocks.run_out(ftm.OFFER_ANSWER_DEADLINE_S)
    await net.settle()
    ended = await state(b, transfer_id)
    assert (ended["status"], ended["reason"]) == ("cancelled", ftm.NO_ANSWER_REASON)


@pytest.mark.asyncio
async def test_a_lost_connection_is_the_reason_when_nothing_else_is(net, tmp_path):
    _a, b, [transfer_id] = await offered(net, tmp_path)
    b.manager.active_transfers.pop(transfer_id)  # what the disconnect clean-up does
    ended = await state(b, transfer_id)
    assert (ended["status"], ended["reason"]) == ("cancelled", ftm.PEER_DISCONNECTED_REASON)


@pytest.mark.parametrize("transfer_id", ["", "never-was"])
@pytest.mark.asyncio
async def test_an_id_this_run_never_saw_is_unknown(net, tmp_path, transfer_id):
    _a, b, _ids = await offered(net, tmp_path)
    answer = await b.service.get_file_transfer(transfer_id)
    assert (answer["status"], answer["reason"]) == ("error", "unknown_transfer")


@pytest.mark.asyncio
async def test_the_oldest_ends_are_forgotten_first(net, tmp_path, monkeypatch):
    monkeypatch.setattr(ftm, "ENDED_TRANSFERS_KEPT", 2)
    _a, b, ids = await offered(net, tmp_path, count=3)
    await b.service.answer_file_offers(reject=ids[:1])
    await b.service.answer_file_offers(reject=ids[1:2])
    await b.service.answer_file_offers(reject=ids[2:])
    await net.settle()
    known = [(await b.service.get_file_transfer(i))["status"] for i in ids]
    assert known == ["error", "success", "success"]


def test_the_local_api_offers_it_and_knows_it_changes_nothing():
    assert "get_file_transfer" in ALLOWED_COMMANDS & READ_ONLY_COMMANDS
