"""A proposal's window leaves out records no voter can come to hold.

proposal-3356fe18 (2026-12-15) named 14 records the other node could never get:
four were this node's own notes about a former member's screenshots, which the
export never ships, and ten were that former member's posts, which every
receiver withholds by roster. Each Approve there became an abstention. The
proposer leaves both kinds out; a voter that still lacks records says which of
them arrived and were withheld, apart from those that never came.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.message_handlers.chat_history_handlers import HistoryRequestRegistry
from dpc_client_core.message_handlers.group_handler import GroupHistoryResponseHandler

GROUP = "group-0000000000wl"
ALICE = "dpc-node-" + "a" * 32
BOB = "dpc-node-" + "b" * 32
CAROL = "dpc-node-" + "c" * 32
SHOT = [{"type": "file", "filename": "paste_1.png", "size_bytes": 10, "hash": "h1"}]


@pytest.fixture(autouse=True)
def _never_touch_disk(monkeypatch):
    monkeypatch.setattr(
        ConversationMonitor, "persist_history", property(lambda self: False)
    )


@pytest.fixture(autouse=True)
def _sign_with_a_test_key(signing_identity):
    """The window is about signed records."""


def _monitor(conversation_id=GROUP, members=(BOB,)):
    participants = [{"node_id": ALICE, "name": "Mike", "context": "local"}]
    participants += [{"node_id": m, "name": m[-4:], "context": "peer"} for m in members]
    m = ConversationMonitor(conversation_id=conversation_id, participants=participants,
                            llm_manager=None)
    m.add_message(role="user", content="mine", sender_node_id=ALICE, sender_name="Mike")
    return m


def _add(monitor, author, content, attachments=None):
    monitor.add_message(role="peer", content=content, sender_node_id=author,
                        sender_name=author[-4:], attachments=attachments)
    return monitor.message_history[-1]


def _window(monitor):
    return monitor.window_content_hashes(list(monitor.message_history))


# --- the proposer ------------------------------------------------------------


def test_this_nodes_note_about_a_peers_file_is_left_out():
    m = _monitor()
    note = _add(m, BOB, "Received screenshot: paste_1.png", attachments=SHOT)
    assert note["signer_node_id"] == ALICE, "the shape under test is a note signed here"

    assert note["content_hash"] not in _window(m)
    assert len(_window(m)) == 1


def test_the_same_peer_record_without_a_file_stays():
    """Signed here and attributed to a peer, but about no file: not a note."""
    m = _monitor()
    record = _add(m, BOB, "relayed text")

    assert record["content_hash"] in _window(m)


def test_the_peers_own_record_of_the_file_stays():
    m = _monitor()
    record = _add(m, BOB, "here is the screenshot", attachments=SHOT)
    record["signer_node_id"] = BOB  # the author's own signature, not a note of ours

    assert record["content_hash"] in _window(m)


def test_a_post_by_a_former_member_is_left_out_of_a_group_window():
    m = _monitor(members=(BOB,))
    gone = _add(m, CAROL, "posted while a member")
    kept = _add(m, BOB, "a member's post")

    window = _window(m)

    assert gone["content_hash"] not in window
    assert kept["content_hash"] in window


def test_the_same_author_back_on_the_roster_is_named_again():
    m = _monitor(members=(BOB,))
    record = _add(m, CAROL, "posted while a member")
    m.participants.append({"node_id": CAROL, "name": "cccc", "context": "peer"})

    assert record["content_hash"] in _window(m)


def test_outside_a_group_the_roster_does_not_filter():
    """A 1:1 receiver withholds nothing by roster, so nothing is left out for it."""
    m = _monitor(conversation_id=BOB, members=(BOB,))
    record = _add(m, CAROL, "relayed")

    assert record["content_hash"] in _window(m)


def test_leaving_records_out_keeps_the_order_of_the_rest():
    m = _monitor(members=(BOB,))
    a = _add(m, BOB, "one")
    _add(m, CAROL, "two")
    _add(m, BOB, "note", attachments=SHOT)
    b = _add(m, BOB, "three")

    assert _window(m) == [m.message_history[0]["content_hash"], a["content_hash"],
                          b["content_hash"]]


# --- the voter ---------------------------------------------------------------


def _service(monitor, window):
    events, votes = [], []

    async def _broadcast(event, payload):
        events.append((event, payload))

    async def _cast_vote(**kwargs):
        votes.append(kwargs)
        return True

    async def _send(node_id, message):
        return None

    svc = KnowledgeService.__new__(KnowledgeService)
    svc.conversation_monitors = {GROUP: monitor}
    svc.consensus_manager = SimpleNamespace(
        sessions={"p1": SimpleNamespace(
            proposal=SimpleNamespace(proposal_id="p1", conversation_id=GROUP,
                                     based_on_content_hashes=window,
                                     participants=[ALICE, BOB]),
            status="voting")},
        cast_vote=_cast_vote,
    )
    svc.p2p_manager = SimpleNamespace(node_id=ALICE, peers={BOB: object()},
                                      send_message_to_peer=_send)
    svc.history_requests = HistoryRequestRegistry()
    svc.local_api = SimpleNamespace(broadcast_event=_broadcast)
    svc.llm_manager = SimpleNamespace(providers={})
    svc._pending_votes = {}
    svc._judged_proposals = {}
    return svc, events, votes


async def _held_vote_missing(count):
    """A voter holding the window minus its last `count` records, vote held."""
    m = _monitor(members=(BOB,))
    for i in range(3):
        _add(m, BOB, f"post {i}")
    window = [r["content_hash"] for r in m.message_history]
    gone = [m.message_history.pop() for _ in range(count)]
    svc, events, votes = _service(m, window)
    await KnowledgeService.vote_knowledge_commit(svc, "p1", "approve")
    return svc, events, votes, gone


def _resolved(events):
    return [p for name, p in events if name == "knowledge_vote_resolved"]


@pytest.mark.asyncio
async def test_records_withheld_by_roster_are_named_as_such():
    svc, events, votes, gone = await _held_vote_missing(2)

    await svc.retry_pending_votes(GROUP, rejected=[], withheld=gone)

    assert [v["vote"] for v in votes] == ["abstain"]
    resolved = _resolved(events)[0]
    assert resolved["reason"] == "author_off_the_roster"
    assert resolved["withheld"] == sorted(r["content_hash"] for r in gone)
    assert resolved["message"].startswith("2 of the missing messages arrived from an author not on")
    assert "did not arrive" not in resolved["message"]


@pytest.mark.asyncio
async def test_withheld_and_never_came_are_counted_apart():
    svc, events, _votes, gone = await _held_vote_missing(2)

    await svc.retry_pending_votes(GROUP, rejected=[], withheld=gone[:1])

    message = _resolved(events)[0]["message"]
    assert message.startswith("1 of the missing messages arrived from an author not on")
    assert "1 more did not arrive" in message


@pytest.mark.asyncio
async def test_a_withheld_record_outside_the_window_changes_nothing():
    svc, events, _votes, _gone = await _held_vote_missing(1)
    unrelated = {"id": "x", "content_hash": "not-in-the-window", "sender_node_id": CAROL}

    await svc.retry_pending_votes(GROUP, rejected=[], withheld=[unrelated])

    resolved = _resolved(events)[0]
    assert resolved["reason"] == "records_not_held"
    assert resolved["message"].startswith("1 of the messages this proposal was read from "
                                          "did not arrive")


@pytest.mark.asyncio
async def test_the_response_handler_hands_the_withheld_records_to_the_vote():
    m = _monitor(members=(BOB,))
    carol = _add(m, CAROL, "posted while a member")
    exported = [r for r in m.export_history() if r["id"] == carol["id"]]
    m.message_history.remove(carol)
    m.message_ids.discard(carol["id"])
    retried = []

    async def _retry(group_id, rejected=None, request_id=None, withheld=None):
        retried.append(withheld)

    registry = HistoryRequestRegistry()
    registry.note(BOB, GROUP, "r1")
    service = SimpleNamespace(
        conversation_monitors={GROUP: m},
        _get_or_create_conversation_monitor=lambda gid: m,
        group_manager=SimpleNamespace(get_group=lambda gid: SimpleNamespace(members=[ALICE, BOB])),
        history_requests=registry,
        knowledge_service=SimpleNamespace(retry_pending_votes=_retry),
    )

    await GroupHistoryResponseHandler(service).handle(
        BOB, {"group_id": GROUP, "history": exported, "request_id": "r1"})

    assert [[r["id"] for r in w] for w in retried] == [[carol["id"]]]

