"""A file an agent posts into a group stands under the agent's name on every node.

The offer named only the node, so a member saw "Mike (ubuntu)" where the text beside the
file said the agent's name (card A-FILE-AN-AGENT-SENDS-TO-A-GROUP-STANDS-UNDER-ITS-
OWNERS-NAME-ON-OTHER-NODES). The offer carries `file_sender` (DPTP 1.28), signed by the
agent's node and bound to that one file.

Whole nodes over an in-process network (`_file_message_helpers.py`), real RSA keys.
"""

import pytest
import pytest_asyncio

from dpc_client_core import service as service_mod
from dpc_client_core import signing
from dpc_client_core.signing import FILE_LEGACY, FILE_REJECTED, FILE_UNVERIFIED, FILE_VERIFIED
from tests._file_message_helpers import GROUP, FileNetwork, Node, hold_the_clocks, node_id
from tests.test_a_file_description_is_signed_by_its_author_and_checked_on_arrival import (  # noqa: F401
    _signed, identities)

A, B, C = node_id("a"), node_id("b"), node_id("c")
TAKES = {"file_transfer": {"nodes": {n: {"file_transfer.allow": "allow"} for n in (A, B, C)}, "groups": {}}}
AGENT = "Reviewer"
OTHER_GROUP = "group-ffffffffffff"


@pytest_asyncio.fixture
async def net(monkeypatch, tmp_path, identities):  # noqa: F811
    monkeypatch.setenv("DPC_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path / "home")
    hold_the_clocks(monkeypatch)
    identities.know(A)
    identities.signing_as = A
    network = FileNetwork()
    yield network
    await network.close()


def member(net, root, letter, peers):
    node = Node(net, root, letter, peers, rules=TAKES)
    node.service.peer_metadata = {node_id(p): {"name": f"Owner {p}"} for p in peers}
    plain = node.service.group_manager.get_group

    def get_group(group_id):
        group = plain(group_id)
        group.agents = {A: [f"{service_mod.EXTERNAL_AGENT_PREFIX}{AGENT}"]}
        return group

    node.service.group_manager.get_group = get_group
    return node


async def post(node, text="", agent=AGENT):
    path = node.outbox(1)[0]["file_path"]
    if agent is None:
        result = await node.service.send_group_file(GROUP, path, text=text)
    else:
        result = await node.service.send_group_agent_file(GROUP, agent, path, text=text)
    assert result["status"] == "success", result
    return result


async def arrived(net, node):
    await net.until(lambda: node.monitor(GROUP).message_history, "the file")
    await net.settle()
    [record] = node.monitor(GROUP).message_history
    [event] = node.named("group_file_received")
    return record, event


def who(of):
    return of.get("sender_node_id"), of.get("sender_name"), of.get("sender_type"), of.get("agent_owner")


@pytest.mark.parametrize("text", ["", "the fix for the group"], ids=["no words", "words"])
@pytest.mark.asyncio
async def test_the_receiver_shows_and_keeps_the_agent(net, tmp_path, text):
    a, b = member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a")
    await post(a, text)
    record, event = await arrived(net, b)
    assert who(record) == who(event) == (A, AGENT, "agent", A)
    assert record["author_kind"] == "external agent"
    [ours] = a.monitor(GROUP).message_history
    assert who(ours) == who(record)


@pytest.mark.asyncio
async def test_a_persons_file_is_offered_and_shown_as_before(net, tmp_path):
    a, b = member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a")
    await post(a, "mine", agent=None)
    record, event = await arrived(net, b)
    assert who(record) == who(event) == (A, "Owner a", None, None)
    assert all("file_sender" not in p for p in net.sent(A, "FILE_OFFER"))


@pytest.mark.asyncio
async def test_a_file_sent_again_still_names_the_agent(net, tmp_path):
    a, b = member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a")
    net.refuse_to_send.add((A, "FILE_OFFER"))
    sent = await post(a)
    await net.settle()
    net.refuse_to_send.clear()
    assert (await a.service.send_attachments_again(GROUP, sent["message_id"]))["status"] == "sending"
    record, _ = await arrived(net, b)
    assert who(record) == (A, AGENT, "agent", A)


# --- through a relay: A and C have no link, C gets the file from B ---------------

def chain(net, root):
    a = member(net, root, "a", "bc")
    a.connected = [B]
    a.service.p2p_manager.peers.pop(C)
    b, c = member(net, root, "b", "ac"), member(net, root, "c", "ba")
    c.service.p2p_manager.peers.pop(A)
    return a, b, c


@pytest.mark.asyncio
async def test_a_relay_passes_the_name_on_and_the_agents_node_is_credited(net, tmp_path):
    a, _b, c = chain(net, tmp_path)
    await post(a)
    record, event = await arrived(net, c)
    assert {f for to, f, name, _p in net.frames if to == C and name == "FILE_OFFER"} == {B}
    assert who(record) == who(event) == (A, AGENT, "agent", A), "not the relay's"


@pytest.mark.asyncio
async def test_a_relay_from_before_the_field_delivers_the_file_without_the_name(net, tmp_path):
    a, _b, c = chain(net, tmp_path)
    net.change_offer[B] = lambda p: {k: v for k, v in p.items() if k != "file_sender"}
    await post(a)
    record, _ = await arrived(net, c)
    assert who(record) == (B, "Owner b", None, None)
    assert record["attachments"][0]["file_verdict"] == FILE_VERIFIED


@pytest.mark.parametrize("words,change", [
    ("mine", {"text": "other words"}), ("mine", {}), ("", {"text": "words from nowhere"}),
    ("mine", {"text": "mine", "image_metadata": {"source": "clipboard", "text": "other words"}}),
], ids=["changed", "removed", "added", "in image metadata"])
@pytest.mark.asyncio
async def test_words_a_relay_changed_do_not_stand_under_the_agent(net, tmp_path, words, change):
    a, _b, c = chain(net, tmp_path)
    net.change_offer[B] = lambda p: dict({k: v for k, v in p.items() if k != "text"}, **change)
    await post(a, words)
    record, event = await arrived(net, c)
    assert who(record) == who(event) == (B, "Owner b", None, None)


@pytest.mark.asyncio
async def test_a_relay_that_gets_the_certificate_late_still_passes_the_name(
        net, tmp_path, identities, monkeypatch):  # noqa: F811
    identities.forget(A)
    a, b, c = chain(net, tmp_path)
    relay = b.manager._relay_group_file

    async def certificate_comes_first(*args):
        identities.know(A)
        await relay(*args)

    monkeypatch.setattr(b.manager, "_relay_group_file", certificate_comes_first)
    await post(a, "words")
    record, _ = await arrived(net, c)
    assert who(record) == (A, AGENT, "agent", A)


@pytest.mark.parametrize("change", [
    {"sender_name": "Boss"}, {"sender_name": ""}, {"sender_name": 5}, {"sender_name": "\ud800"},
    {"agent_owner": B}, {"sender_node_id": B}, {"hash": "0" * 64}, {"file_sender_signature": "bm90IGl0"},
], ids=lambda c: "-".join(c) + "=" + ascii(list(c.values())[0])[:4])
@pytest.mark.asyncio
async def test_a_name_a_relay_changed_is_dropped_and_the_file_kept(net, tmp_path, change):
    a, _b, c = chain(net, tmp_path)
    net.change_offer[B] = lambda p: dict(p, file_sender=dict(p["file_sender"], **change))
    await post(a)
    record, _ = await arrived(net, c)
    assert who(record) == (B, "Owner b", None, None)
    assert c.received(GROUP)


@pytest.mark.parametrize("value", [None, "Reviewer", [], {}, {"sender_name": AGENT}])
@pytest.mark.asyncio
async def test_a_field_of_another_shape_is_read_as_absent(net, tmp_path, value):
    a, b = member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a")
    net.change_offer[A] = lambda p: dict(p, file_sender=value)
    await post(a)
    record, _ = await arrived(net, b)
    assert who(record) == (A, "Owner a", None, None)


@pytest.mark.asyncio
async def test_without_the_authors_certificate_no_agent_is_named(net, tmp_path, identities):  # noqa: F811
    identities.forget(A)
    a, b = member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a")
    await post(a)
    record, _ = await arrived(net, b)
    assert who(record) == (A, "Owner a", None, None)
    assert record["attachments"][0]["file_verdict"] == FILE_UNVERIFIED


# --- the verdict alone -----------------------------------------------------------

def test_a_name_holds_only_for_its_own_file_message_and_group(identities):  # noqa: F811
    identities.know(A)
    description, other = _signed(identities), _signed(identities, message_id="m-2")
    identities.signing_as = A
    signed = signing.sign_file_sender(description, conversation_id=GROUP, agent_name=AGENT, text="w")

    assert tuple(signed) == signing.FILE_SENDER_FIELDS
    assert signing.file_sender_verdict(signed, GROUP, description, "w") == FILE_VERIFIED
    assert signing.file_sender_verdict(signed, GROUP, other, "w") == FILE_REJECTED
    assert signing.file_sender_verdict(signed, OTHER_GROUP, description, "w") == FILE_REJECTED
    assert signing.file_sender_verdict(signed, GROUP, None, "w") == FILE_REJECTED
    assert signing.file_sender_verdict(signed, GROUP, description, "other") == FILE_REJECTED
    newer = dict(signed, file_sender_preimage_version="dptp-file-sender-v2")
    assert signing.file_sender_verdict(newer, GROUP, description, "w") == FILE_LEGACY


@pytest.mark.parametrize("name,named", [
    ("", False), ("  ", False), (" Reviewer", False), ("Re\nviewer", False), ("Re\x00", False),
    ("Re viewer", True), (None, False), ("n" * 200, True), ("n" * 201, False), ("报告", True)])
def test_only_a_name_a_receiver_takes_is_signed(identities, name, named):  # noqa: F811
    description = _signed(identities)
    identities.signing_as = A
    assert bool(signing.sign_file_sender(description, conversation_id=GROUP, agent_name=name, text="")) is named


def test_a_node_without_the_authors_key_names_nobody(identities):  # noqa: F811
    description = _signed(identities)
    for key in (None, B):
        identities.signing_as = key
        assert signing.sign_file_sender(description, conversation_id=GROUP, agent_name=AGENT, text="w") == {}
    identities.signing_as = A
    assert signing.sign_file_sender({}, conversation_id=GROUP, agent_name=AGENT, text="w") == {}
