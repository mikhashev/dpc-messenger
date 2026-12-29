"""A message with files, or a voice message, keeps the record it answers.

A text carried `reply_to_message_id` and a message with files did not: the answer came
as a plain message at the receiver and in the sender's own history (card
A-REPLY-SENT-WITH-A-FILE-LOSES-WHAT-IT-ANSWERS). FILE_OFFER carries the same field.

Two or three whole nodes over an in-process network (`_file_message_helpers.py`).
"""

import base64

import pytest
import pytest_asyncio

from dpc_client_core import service as service_mod
from dpc_client_core.managers import file_transfer_manager as ftm
from tests._file_message_helpers import GROUP, FileNetwork, Node, hold_the_clocks, node_id
from tests.test_a_file_description_is_signed_by_its_author_and_checked_on_arrival import identities  # noqa: F401

A, B, C = node_id("a"), node_id("b"), node_id("c")
TAKES = {"file_transfer": {"nodes": {n: {"file_transfer.allow": "allow"} for n in (A, B, C)}, "groups": {}}}
VOICE = {"audio_base64": base64.b64encode(b"voice" * 50).decode(), "duration_seconds": 2.0}


@pytest_asyncio.fixture
async def net(monkeypatch, tmp_path):
    monkeypatch.setenv("DPC_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path / "home")
    hold_the_clocks(monkeypatch)
    network = FileNetwork()
    yield network
    await network.close()


def pair(net, root):
    return Node(net, root, "a", "b", rules=TAKES), Node(net, root, "b", "a", rules=TAKES)


async def answer_with(node, kind, to, **reply):
    """Send `kind` from `node` to a peer or to the group."""
    where = {"group_id": to} if to == GROUP else {"node_id": to}
    side = "group" if to == GROUP else "p2p"
    if kind == "voice":
        send = node.service.send_group_voice_message if to == GROUP else node.service.send_voice_message
        return await send(**where, **VOICE, **reply)
    return await getattr(node.service, f"send_{side}_attachments")(
        **where, attachments=node.outbox(2 if kind == "files" else 1), text="here", **reply)


async def arrived(net, node, chat, count=1):
    if chat != GROUP:
        await net.settle()
        for q in node.questions():
            if q["transfer_id"] in node.manager.active_transfers:
                await node.service.accept_file_transfer(q["transfer_id"])
    await net.until(lambda: len(node.monitor(chat).message_history) == count, "the message")
    await net.settle()
    return node.monitor(chat).message_history[-1]


def told(node, chat):
    """What the windows of `node` heard of the messages of `chat`."""
    return [p.get("reply_to_message_id") for p in node.named("group_file_received" if chat == GROUP else "new_p2p_message")]


@pytest.mark.parametrize("to_group", [False, True], ids=["one to one", "group"])
@pytest.mark.parametrize("kind", ["file", "files", "voice"])
@pytest.mark.asyncio
async def test_both_sides_keep_and_tell_what_is_answered(net, tmp_path, kind, to_group):
    a, b = pair(net, tmp_path)
    await answer_with(a, kind, GROUP if to_group else B, reply_to_message_id="m-1")
    theirs = await arrived(net, b, GROUP if to_group else A)
    [ours] = a.monitor(GROUP if to_group else B).message_history
    assert (ours["reply_to_message_id"], theirs["reply_to_message_id"]) == ("m-1", "m-1")
    assert ours["id"] == theirs["id"] or kind == "voice"
    assert len(theirs["attachments"]) == (2 if kind == "files" else 1)
    assert set(told(a, GROUP if to_group else B)) == set(told(b, GROUP if to_group else A)) == {"m-1"}


@pytest.mark.parametrize("to_group", [False, True], ids=["one to one", "group"])
@pytest.mark.parametrize("kind", ["file", "voice"])
@pytest.mark.parametrize("value", [None, "", "x" * 129, 5])
@pytest.mark.asyncio
async def test_a_message_that_answers_nothing_says_nothing(net, tmp_path, kind, to_group, value):
    a, b = pair(net, tmp_path)
    await answer_with(a, kind, GROUP if to_group else B, reply_to_message_id=value)
    theirs = await arrived(net, b, GROUP if to_group else A)
    [ours] = a.monitor(GROUP if to_group else B).message_history
    assert "reply_to_message_id" not in ours and "reply_to_message_id" not in theirs
    assert all("reply_to_message_id" not in p for p in net.sent(A, "FILE_OFFER"))


@pytest.mark.parametrize("value", ["x" * 129, 5, {"id": "m-1"}])
@pytest.mark.asyncio
async def test_what_is_no_id_on_the_wire_is_read_as_absent(net, tmp_path, value):
    a, b = pair(net, tmp_path)
    net.change_offer[A] = lambda p: dict(p, reply_to_message_id=value)
    await answer_with(a, "file", GROUP, reply_to_message_id="m-1")
    theirs = await arrived(net, b, GROUP)
    assert "reply_to_message_id" not in theirs and len(theirs["attachments"]) == 1


@pytest.mark.parametrize("kind", ["files", "voice"])
@pytest.mark.asyncio
async def test_a_relay_passes_it_on(net, tmp_path, kind):
    """A and C have no link: C gets the files from B."""
    a = Node(net, tmp_path, "a", "bc", rules=TAKES)
    a.connected = [B]
    Node(net, tmp_path, "b", "ac", rules=TAKES)
    c = Node(net, tmp_path, "c", "ba", rules=TAKES)
    await answer_with(a, kind, GROUP, reply_to_message_id="m-1")
    # Unsigned files of one message are kept apart when a relay brings them.
    await arrived(net, c, GROUP, count=2 if kind == "files" else 1)
    assert {f for _to, f, name, _p in net.frames if _to == C and name == "FILE_OFFER"} == {B}
    assert {r["reply_to_message_id"] for r in c.monitor(GROUP).message_history} == {"m-1"}


@pytest.mark.asyncio
async def test_a_relay_passes_it_on_with_signed_files_kept_together(net, tmp_path, identities, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ftm.FileTransferManager, "_peer_supports_bundles", lambda self, _node: True)
    identities.know(A)
    identities.signing_as = A
    a = Node(net, tmp_path, "a", "bc", rules=TAKES)
    a.connected = [B]
    Node(net, tmp_path, "b", "ac", rules=TAKES)
    c = Node(net, tmp_path, "c", "ba", rules=TAKES)
    await answer_with(a, "files", GROUP, reply_to_message_id="m-1")
    await net.until(lambda: len(c.received(GROUP)) == 2, "both files")
    theirs = await arrived(net, c, GROUP)
    assert (len(theirs["attachments"]), theirs["reply_to_message_id"]) == (2, "m-1")


@pytest.mark.parametrize("to_group", [False, True], ids=["one to one", "group"])
@pytest.mark.asyncio
async def test_send_again_still_says_it_after_a_restart(net, tmp_path, to_group):
    a, b = pair(net, tmp_path)
    chat = GROUP if to_group else B
    net.refuse_to_send.add((A, "FILE_OFFER"))
    sent = await answer_with(a, "file", chat, reply_to_message_id="m-1")
    await net.settle()
    net.refuse_to_send.clear()
    if to_group:
        a.start()  # what it answers is read off the history on disk
    assert (await a.service.send_attachments_again(chat, sent["message_id"]))["status"] == "sending"
    theirs = await arrived(net, b, GROUP if to_group else A)
    assert theirs["reply_to_message_id"] == "m-1"
