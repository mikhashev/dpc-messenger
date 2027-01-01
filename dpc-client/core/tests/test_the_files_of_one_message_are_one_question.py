"""The files of one message are asked about once, and none of their offers is lost.

2026-12-22: five files in one message reached a node that asks before it takes a
file. The window kept one offer at a time, so four could not be answered, and the
sender's upload slots (3) let the last two out only after the first had lapsed.

Now every offer of the message carries `attachment_list` (DPTP 1.23), the person
answers all the files at once, and the answer covers the offers still to come:
the same sender, chat, message and list, each file once and exactly as shown.

Two whole nodes over an in-process network (`_file_message_helpers.py`).
"""

import asyncio
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio

from dpc_client_core import service as service_mod
from dpc_client_core.managers.file_transfer_manager import OFFER_ANSWER_DEADLINE_S
from dpc_client_core.managers.offer_answers import OfferAnswers, read_attachment_list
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


async def send(node, to, count=5, text="", size=1000):
    result = await node.service.send_p2p_attachments(to, node.outbox(count, size), text=text)
    assert result["status"] == "sending", result
    return result


async def answer(node, accept=(), reject=(), accept_listed=(), reject_listed=(), **kw):
    result = await node.service.answer_file_offers(
        list(accept), list(reject), list(accept_listed), list(reject_listed), **kw)
    assert result["status"] == "success" and "failed" not in result, result
    return result


def open_rows(question_events):
    """What the card would answer with: the open offers, and the listed files not offered yet."""
    offered = {q["attachment_index"]: q["transfer_id"] for q in question_events}
    listed = [f["attachment_index"] for f in question_events[0]["attachment_list"]]
    return offered, [i for i in listed if i not in offered]


# --- five files --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_five_files_accepted_at_once_all_arrive_after_one_question(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 5, text="the clips")
    await net.settle()

    questions = b.questions()
    assert len(questions) == 3, "the upload slots let three offers out"
    for q in questions:
        assert [f["filename"] for f in q["attachment_list"]] == [f"clip{i}.mp4" for i in range(5)]
        assert (q["attachment_count"], q["text"]) == (5, "the clips")
        assert q["answer_seconds_left"] == OFFER_ANSWER_DEADLINE_S
    assert a.statuses(B) == ["waiting"] * 5

    offered, to_come = open_rows(questions)
    assert to_come == [3, 4]
    await answer(b, accept=offered.values(), accept_listed=to_come)
    await net.until(lambda: a.statuses(B) == ["delivered"] * 5, "five files delivered")
    await net.settle()

    assert len(b.questions()) == 3, "the last two were not asked about again"
    assert b.received(A) == [f"clip{i}.mp4" for i in range(5)]
    assert [m["content"] for m in b.monitor(A).message_history] == ["the clips"], "one message"
    assert not a.manager.active_transfers and not b.manager.active_transfers


@pytest.mark.asyncio
async def test_five_files_nobody_answers_all_say_so_and_leave_the_slots_free(net, clocks, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 5)
    await net.settle()

    clocks.run_out(OFFER_ANSWER_DEADLINE_S)
    await net.until(lambda: a.statuses(B) == ["not_delivered"] * 5, "all five end")
    await net.settle()

    assert {f["reason"] for f in a.attachments(B)} == {"no_answer"}
    assert len(net.sent(A, "FILE_OFFER")) == 3, "two more minutes of the same question help nobody"
    assert not a.manager.active_transfers and not b.manager.active_transfers
    assert b.manager.open_file_offers() == []
    # And the next message goes out at once
    await send(a, B, 1)
    await net.settle()
    assert len(net.sent(A, "FILE_OFFER")) == 4


@pytest.mark.parametrize("refused", [(0, 1), (1, 4)], ids=["both offered", "one still to come"])
@pytest.mark.asyncio
async def test_two_of_five_refused(net, tmp_path, refused):
    a, b = pair(net, tmp_path)
    await send(a, B, 5)
    await net.settle()

    offered, to_come = open_rows(b.questions())
    await answer(
        b, accept=[t for i, t in offered.items() if i not in refused],
        reject=[t for i, t in offered.items() if i in refused],
        accept_listed=[i for i in to_come if i not in refused],
        reject_listed=[i for i in to_come if i in refused])
    want = ["not_delivered" if i in refused else "delivered" for i in range(5)]
    await net.until(lambda: a.statuses(B) == want, "three delivered, two refused")
    await net.settle()

    assert {a.attachments(B)[i]["reason"] for i in refused} == {"user_rejected"}
    assert len(b.questions()) == 3
    assert b.received(A) == [f"clip{i}.mp4" for i in range(5) if i not in refused]


@pytest.mark.asyncio
async def test_a_single_file_is_asked_about_as_before(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 1)
    await net.settle()

    [q] = b.questions()
    assert (q["filename"], q["attachment_count"], len(q["attachment_list"])) == ("clip0.mp4", 1, 1)
    await b.service.accept_file_transfer(q["transfer_id"])  # the command older windows use
    await net.settle()
    assert (a.statuses(B), b.received(A)) == (["delivered"], ["clip0.mp4"])


@pytest.mark.asyncio
async def test_two_messages_from_two_senders_are_two_questions_and_one_answer_is_not_the_others(net, tmp_path):
    a = Node(net, tmp_path, "a", "b")
    c = Node(net, tmp_path, "c", "b")
    b = Node(net, tmp_path, "b", "ac")
    await asyncio.gather(send(a, B, 5), send(c, B, 4))
    await net.settle()
    from_a = [q for q in b.questions() if q["node_id"] == A]
    from_c = [q for q in b.questions() if q["node_id"] == C]
    assert (len(from_a), len(from_c)) == (3, 3), "every offer reached the window"

    offered, to_come = open_rows(from_a)
    await answer(b, accept=offered.values(), accept_listed=to_come)
    await net.until(lambda: a.statuses(B) == ["delivered"] * 5, "the answered sender's files")
    await net.settle()
    assert c.statuses(B) == ["waiting"] * 4
    assert len(b.manager.open_file_offers()) == 3

    offered, to_come = open_rows(from_c)
    await answer(b, reject=offered.values(), reject_listed=to_come)
    await net.until(lambda: c.statuses(B) == ["not_delivered"] * 4, "the other sender is told")


# --- what the answer does not cover ---------------------------------------------------


@pytest.mark.parametrize("change", [
    {"size_bytes": 900_000_000}, {"filename": "other.mp4"}, {"mime_type": "application/x-msdownload"},
], ids=["larger", "renamed", "another type"])
@pytest.mark.asyncio
async def test_a_later_file_that_is_not_the_one_shown_is_asked_about_and_not_taken(net, tmp_path, change):
    a, b = pair(net, tmp_path)
    net.change_offer[A] = lambda p: dict(p, **change) if p["attachment_index"] == 3 else p
    await send(a, B, 5)
    await net.settle()
    offered, to_come = open_rows(b.questions())
    await answer(b, accept=offered.values(), accept_listed=to_come)
    await net.until(lambda: len(b.questions()) == 4, "the changed file is asked about")
    await net.settle()

    asked = b.questions()[-1]
    assert asked["attachment_index"] == 3
    assert "attachment_list" not in asked, "a list that does not name its own file is not shown"
    assert "clip3.mp4" not in b.received(A)
    assert b.received(A) == ["clip0.mp4", "clip1.mp4", "clip2.mp4", "clip4.mp4"]


@pytest.mark.asyncio
async def test_a_changed_list_is_a_new_question(net, tmp_path):
    """The larger file is in the list as well: the list is then not the one answered."""
    a, b = pair(net, tmp_path)

    def grown(p):
        if p["attachment_index"] != 3:
            return p
        listed = [dict(f, size_bytes=5000) if f["attachment_index"] == 3 else f for f in p["attachment_list"]]
        return dict(p, size_bytes=5000, attachment_list=listed)

    net.change_offer[A] = grown
    await send(a, B, 4)
    await net.settle()
    offered, to_come = open_rows(b.questions())
    await answer(b, accept=offered.values(), accept_listed=to_come)
    await net.until(lambda: len(b.questions()) == 4, "asked again")
    assert "clip3.mp4" not in b.received(A)


@pytest.mark.asyncio
async def test_the_firewall_is_asked_before_an_earlier_answer(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 5)
    await net.settle()
    offered, to_come = open_rows(b.questions())
    rules = {"file_transfer": {"nodes": {A: {"file_transfer.allow": "deny"}}, "groups": {}}}
    b.service.firewall.rules = rules
    await answer(b, accept=offered.values(), accept_listed=to_come)
    await net.until(lambda: a.statuses(B)[3:] == ["not_delivered"] * 2, "refused by the rules")
    assert {f["reason"] for f in a.attachments(B)[3:]} == {"firewall_denied"}


@pytest.mark.asyncio
async def test_an_answer_ends_with_the_connection_it_was_given_on(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 5)
    await net.settle()
    first = b.manager.active_transfers[b.questions()[0]["transfer_id"]]
    assert b.manager.offer_answers.answer_listed(first, [3, 4], "accepted") == [3, 4]
    b.manager.offer_answers.forget_peer(A)
    assert b.manager.offer_answers.answer_listed(first, [3, 4], "accepted") == []


# --- nodes that predate the list ------------------------------------------------------


@pytest.mark.asyncio
async def test_an_older_sender_is_asked_about_offer_by_offer_and_none_is_lost(net, tmp_path):
    a, b = pair(net, tmp_path)
    net.change_offer[A] = lambda p: {k: v for k, v in p.items() if k != "attachment_list"}
    await send(a, B, 5)
    await net.settle()
    for q in b.questions():
        assert "attachment_list" not in q
        assert q["attachment_count"] == 5, "the card says how many the message has"

    answered = 0
    while answered < 5:
        await net.until(lambda: len(b.questions()) > answered, "the next question")
        q = b.questions()[answered]
        answered += 1
        await answer(b, accept=[q["transfer_id"]])
    await net.until(lambda: a.statuses(B) == ["delivered"] * 5, "every file")
    assert len(b.questions()) == 5


@pytest.mark.asyncio
async def test_a_sender_with_no_bundle_fields_at_all_keeps_every_offer(net, tmp_path):
    a, b = pair(net, tmp_path)
    bundle = ("attachment_list", "bundle_message_id", "attachment_index", "attachment_count")
    net.change_offer[A] = lambda p: {k: v for k, v in p.items() if k not in bundle}
    await send(a, B, 3)
    await net.settle()

    assert len(b.manager.open_file_offers()) == 3
    assert not any("bundle_message_id" in q for q in b.questions())
    await answer(b, accept=[q["transfer_id"] for q in b.questions()])
    await net.until(lambda: a.statuses(B) == ["delivered"] * 3, "every file")


@pytest.mark.asyncio
async def test_an_older_receiver_that_answers_offer_by_offer_gets_every_file(net, tmp_path):
    """It ignores the list and knows no answer in advance: each offer waits for its own accept."""
    a, b = pair(net, tmp_path)
    b.manager.offer_answers.answer_for = lambda transfer: None
    await send(a, B, 5)
    for n in range(5):
        await net.until(lambda: len(b.questions()) > n, "the next question")
        await b.service.accept_file_transfer(b.questions()[n]["transfer_id"])
    await net.until(lambda: a.statuses(B) == ["delivered"] * 5, "every file")


@pytest.mark.parametrize("value", [
    None, "x", [], [{"attachment_index": 0}],
    [{"attachment_index": 0, "filename": "a", "size_bytes": 1, "mime_type": "t"}] * 2,
    [{"attachment_index": 5, "filename": "a", "size_bytes": 1, "mime_type": "t"}],
    [{"attachment_index": 1, "filename": "b", "size_bytes": 1, "mime_type": "t"}],
    [{"attachment_index": 0, "filename": "a", "size_bytes": True, "mime_type": "t"}],
], ids=["none", "not a list", "empty", "no fields", "twice", "out of range", "not its own file", "a bool size"])
def test_a_malformed_list_is_read_as_no_list(value):
    assert read_attachment_list(value, count=2, index=0, filename="a", size_bytes=1, mime_type="t") is None


def _offered(index, listed, message="m1", group=None):
    files = [{"attachment_index": i, "filename": f"clip{i}.mp4", "size_bytes": 1, "mime_type": "t"} for i in listed]
    return SimpleNamespace(node_id=A, group_id=group, bundle_message_id=message, attachment_index=index,
                           attachment_list=files)


@pytest.mark.parametrize("again", [[0], [0, 1], [4]], ids=["the refused one", "two of them", "one still to come"])
def test_send_again_of_some_files_leaves_the_first_rounds_answers_standing(again):
    answers, first = OfferAnswers(), range(5)
    for index in (0, 1, 2):
        assert answers.answer_for(_offered(index, first)) is None
    answers.answer_listed(_offered(0, first), [3], "accepted")
    answers.answer_listed(_offered(0, first), [4], "rejected")
    assert answers.answer_for(_offered(again[0], again)) is None, "a new question"
    assert answers.answer_for(_offered(3, first)) == "accepted"
    assert answers.answer_for(_offered(4, first)) == "rejected"
    # The same list offered again from its start is a new round: nothing is answered for it.
    answers.answer_listed(_offered(again[0], again), [], "accepted")
    assert answers.answer_for(_offered(0, first)) is None and answers.answer_for(_offered(4, first)) is None


def test_the_answers_kept_at_once_are_bounded():
    from dpc_client_core.managers import offer_answers
    answers = OfferAnswers()
    listed = [{"attachment_index": 0, "filename": "a", "size_bytes": 1, "mime_type": "t"}]
    for n in range(offer_answers.MAX_MESSAGES + 5):
        answers.answer_for(SimpleNamespace(
            node_id=A, group_id=None, bundle_message_id=f"m{n}", attachment_index=0, attachment_list=listed))
    assert len(answers._messages) == offer_answers.MAX_MESSAGES


# --- the window ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_offer_is_a_transfer_in_the_window_only_once_it_is_accepted(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 1)
    await net.settle()
    assert b.named("file_transfer_started") == []

    await answer(b, accept=[b.questions()[0]["transfer_id"]])
    [started] = [e for e in b.named("file_transfer_started") if e["direction"] == "download"]
    assert (started["filename"], started["node_id"]) == ("clip0.mp4", A)


@pytest.mark.asyncio
async def test_a_window_that_reloads_is_given_the_questions_still_open(net, clocks, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 5)
    await net.settle()
    first, *rest = b.questions()
    await answer(b, reject=[first["transfer_id"]])

    result = await b.service.get_file_offers()

    known = {o["transfer_id"]: o for o in result["offers"]}
    assert first["transfer_id"] not in known
    assert {q["transfer_id"] for q in rest} <= set(known)
    assert all(0 < o["answer_seconds_left"] <= OFFER_ANSWER_DEADLINE_S for o in known.values())


@pytest.mark.asyncio
async def test_an_offer_that_lapsed_under_the_click_is_named_and_the_others_are_taken(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 2)
    await net.settle()
    first, second = [q["transfer_id"] for q in b.questions()]
    b.manager.active_transfers.pop(first)
    result = await answer(b, accept=[first, second])
    assert (result["gone"], result["accepted"]) == ([first], [second])


@pytest.mark.asyncio
async def test_always_allow_with_one_file_refused_refuses_it_and_takes_the_rest(net, tmp_path):
    a, b = pair(net, tmp_path)
    await send(a, B, 3)
    await net.settle()
    ids = [q["transfer_id"] for q in b.questions()]
    result = await answer(b, accept=ids[1:], reject=ids[:1], remember=True)
    await net.until(lambda: a.statuses(B) == ["not_delivered", "delivered", "delivered"], "the answer")
    assert result["remembered"] is True


# --- a group -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_group_message_is_one_question_too_and_its_sender_sees_each_member(net, tmp_path):
    a = Node(net, tmp_path, "a", "bc", max_uploads=4)
    b, c = Node(net, tmp_path, "b", "ac", max_uploads=4), Node(net, tmp_path, "c", "ab", max_uploads=4)
    result = await a.service.send_group_attachments(GROUP, a.outbox(4), text="clips")
    assert result["status"] in ("success", "sending"), result
    await net.settle()

    def rows(member):
        return [f["member_status"][member]["status"] for f in a.attachments(GROUP)]

    qb, qc = b.questions(), c.questions()
    assert all(len(q["attachment_list"]) == 4 for q in qb + qc)
    offered, to_come = open_rows(qb)
    await answer(b, accept=offered.values(), accept_listed=to_come)
    offered, to_come = open_rows(qc)
    await answer(c, reject=offered.values(), reject_listed=to_come)
    await net.until(lambda: rows(B) == ["delivered"] * 4 and rows(C) == ["not_delivered"] * 4,
                    "each member's own answer")
    assert all("status" not in f for f in a.attachments(GROUP)), "no word for the whole group"
    assert {f["member_status"][C]["reason"] for f in a.attachments(GROUP)} == {"user_rejected"}


@pytest.mark.asyncio
async def test_a_slow_disk_is_not_a_lost_answer_and_a_lost_answer_is_named(net, tmp_path):
    """The wait of these tests, on the two cases it has to tell apart."""
    a, b = Node(net, tmp_path, "a", "b"), Node(net, tmp_path, "b", "a")

    async def slow_disk():
        for _ in range(6):
            time.sleep(0.15)  # an fsync holds the loop like this
            await asyncio.sleep(0)

    saving = asyncio.create_task(slow_disk())
    await net.until(saving.done, "the last save", limit_s=0.5)

    await a.service.send_group_attachments(GROUP, a.outbox(1), text="")
    await net.settle()
    net.lose = lambda frm, command, payload: command == "FILE_CANCEL"
    await answer(b, reject=open_rows(b.questions())[0].values())
    with pytest.raises(AssertionError, match=r"never happened: the refusal") as lost:
        await net.until(lambda: a.attachments(GROUP)[0]["member_status"][B]["status"] == "not_delivered",
                        "the refusal", limit_s=0.3)
    assert "clip0.mp4: {'b': ('waiting', None)}" in str(lost.value)



@pytest.mark.asyncio
async def test_a_listed_file_refused_with_always_allow_is_refused_in_a_group_too(net, tmp_path):
    a = Node(net, tmp_path, "a", "b")
    b = Node(net, tmp_path, "b", "a")
    await a.service.send_group_attachments(GROUP, a.outbox(5), text="")
    await net.settle()
    offered, to_come = open_rows(b.questions())
    assert to_come == [3, 4]
    # From now on the sender is allowed: its group files are taken without a question...
    await answer(b, accept=offered.values(), accept_listed=[3], reject_listed=[4], remember=True)
    await net.until(lambda: all(f["member_status"][B]["status"] in ("delivered", "not_delivered")
                                for f in a.attachments(GROUP)), "every file ends")
    # ...but the one just refused stays refused.
    assert [f["member_status"][B]["status"] for f in a.attachments(GROUP)] == ["delivered"] * 4 + ["not_delivered"]
    assert b.received(GROUP) == [f"clip{i}.mp4" for i in range(4)]


def _hold_transfers(node):
    """Keep `node`'s accepted uploads open, so its slots stay taken until `go` is called."""
    held, handle = [], node.manager.handle_file_accept

    async def later(peer, transfer_id):
        held.append((peer, transfer_id))

    node.manager.handle_file_accept = later

    async def go():
        node.manager.handle_file_accept = handle
        for peer, transfer_id in held:
            await handle(peer, transfer_id)

    return go


@pytest.mark.parametrize("chat", ["group", "one-to-one"])
@pytest.mark.asyncio
async def test_send_again_while_files_wait_for_a_slot_does_not_undo_a_refusal(net, tmp_path, chat):
    a, b = pair(net, tmp_path)
    go = _hold_transfers(a)
    if chat == "group":
        room = GROUP
        await a.service.send_group_attachments(GROUP, a.outbox(5), text="")
    else:
        room = B
        await send(a, B, 5)
    await net.settle()
    offered, to_come = open_rows(b.questions())
    assert to_come == [3, 4]
    a.manager.max_concurrent_transfers = 2  # the slot the refusal frees is not used: 3 and 4 stay held back
    kept = b.manager.active_transfers[offered[0]]
    await answer(b, accept=[offered[1], offered[2]], reject=[offered[0]], accept_listed=[3], reject_listed=[4],
                 remember=chat == "group")
    await net.settle()
    # The sender presses Send again for the refused file: a list of one, the same message.
    b.manager.offer_answers.answer_for(SimpleNamespace(
        node_id=A, group_id=kept.group_id, bundle_message_id=kept.bundle_message_id, attachment_index=0,
        attachment_list=[f for f in kept.attachment_list if f["attachment_index"] == 0]))
    def asked():
        return [q["transfer_id"] for q in b.questions() if "answer_seconds_left" in q]

    before = asked()
    await go()

    def words():
        return [(f["member_status"][B] if chat == "group" else f)["status"] for f in a.attachments(room)]

    want = ["not_delivered", "delivered", "delivered", "delivered", "not_delivered"]
    await net.until(lambda: words() == want, "the first round's answers hold")
    await net.settle()
    assert "clip4.mp4" not in b.received(room if chat == "group" else A)
    assert asked() == before, "nothing is asked a second time"


@pytest.mark.asyncio
async def test_always_allow_on_one_message_leaves_the_files_of_another_to_their_own_question(net, tmp_path):
    a, b = pair(net, tmp_path, max_uploads=4)
    await send(a, B, 2)
    await send(a, B, 2)
    await net.settle()
    first, second = b.questions()[:2], b.questions()[2:]
    assert first[0]["bundle_message_id"] != second[0]["bundle_message_id"]

    result = await answer(b, accept=[q["transfer_id"] for q in first], remember=True)

    assert result["remembered"] is True
    assert sorted(result["accepted"]) == sorted(q["transfer_id"] for q in first)
    await net.settle()
    still = {o["transfer_id"] for o in b.manager.open_file_offers()}
    assert still == {q["transfer_id"] for q in second}, "the card not seen yet still asks"


@pytest.mark.asyncio
async def test_always_allow_takes_the_waiting_group_files_an_allowed_sender_needs_no_question_for(net, tmp_path):
    a, b = pair(net, tmp_path, max_uploads=4)
    await a.service.send_group_attachments(GROUP, a.outbox(2), text="")
    await send(a, B, 1)
    await net.settle()
    group_ids = [q["transfer_id"] for q in b.questions() if q.get("group_id")]
    [own] = [q["transfer_id"] for q in b.questions() if not q.get("group_id")]

    result = await answer(b, accept=[own], remember=True)

    assert sorted(result["accepted"]) == sorted([own, *group_ids])


@pytest.mark.asyncio
async def test_every_file_of_a_group_message_is_held_until_the_last_one_is_offered(net, tmp_path):
    """An unsaved screenshot is deleted once nobody uses it: a member's answer may come while the next
    file is being hashed, and the offers to the other members still wait for a slot."""
    a = Node(net, tmp_path, "a", "bc")
    held, seen = a.manager.compute_file_fingerprint, []

    async def hashed(path, **kw):
        seen.append(dict(a.manager._files_in_use))
        return await held(path, **kw)

    a.manager.compute_file_fingerprint = hashed
    Node(net, tmp_path, "b", "ac"), Node(net, tmp_path, "c", "ab")
    await a.service.send_group_attachments(GROUP, a.outbox(3), text="")
    await net.settle()
    assert len(seen) == 3
    for uses in seen:
        assert len(uses) == 3 and all(uses.values()), "every file of the message is held while any is hashed"
