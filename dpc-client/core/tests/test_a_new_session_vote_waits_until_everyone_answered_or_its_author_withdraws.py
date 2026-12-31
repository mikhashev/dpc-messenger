"""A New Session vote has no deadline (Mike's call, 2027-01-01).

It ends when every participant answered or its author withdraws it, and it survives a
participant's lost connection or restart. The nodes here are real vote managers; only the
wire between them is short.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from dpc_client_core.local_api import ALLOWED_COMMANDS, GROUP_BRIDGE_COMMANDS
from dpc_client_core.message_handlers.session_handler import NewSessionResultHandler, ProposeNewSessionHandler
from dpc_client_core.service import CoreService
from dpc_client_core.session_manager import NewSessionProposalManager

ANNA, BOB, CAROL, DAVE = ("dpc-node-" + c * 32 for c in "abcd")
GROUP = "group-1234567890ab"
T1 = "2026-12-01T10:00:00+00:00"


async def _noop(*_args):
    return None


class Node:
    def __init__(self, net, node_id):
        self.net, self.node_id = net, node_id
        self.cleared, self.events, self.markers, self.kept_after, self.history = [], [], [], [], []
        self.p2p_manager = SimpleNamespace(node_id=node_id, peers={}, send_message_to_peer=self._send)
        self.local_api = SimpleNamespace(broadcast_event=self._event)
        self.firewall = SimpleNamespace(get_history_settings=lambda _chat: (True, 0))
        self.group_manager = SimpleNamespace(
            get_group=lambda _g: SimpleNamespace(is_discord_bridge=True, members=list(net)),
            set_session_marker=lambda chat, moment, **_k: self.markers.append(moment))
        self._group_agent_context, self._processed_message_ids = {}, set()
        self.start()

    def start(self):
        """A restart: what the manager held in memory is gone."""
        self.session_manager = NewSessionProposalManager(self)
        self.session_manager.on_proposal_received = lambda p: self._event("new_session_proposed", p)
        self.session_manager.on_result_broadcast = lambda p, who: CoreService._broadcast_session_result(self, p, who)

    def _get_or_create_conversation_monitor(self, chat):
        return SimpleNamespace(message_history=self.history,
                               reset_conversation=lambda **_k: self.cleared.append(chat),
                               clear_before=lambda moment, **_k: self.kept_after.append(moment))

    async def _event(self, name, payload):
        await asyncio.sleep(0)    # a real window is told over a socket, and other work runs meanwhile
        self.events.append((name, payload))

    async def _send(self, to, message):
        if to not in self.p2p_manager.peers:
            raise ConnectionError(to)
        await self.net[to].receive(self.node_id, message)

    async def receive(self, sender, message):
        command, payload = message["command"], message["payload"]
        if command == "PROPOSE_NEW_SESSION":
            await self.session_manager.handle_proposal_message(sender, payload)
        elif command == "VOTE_NEW_SESSION":
            await self.session_manager.handle_vote_message(sender, payload, payload["voter_node_id"])
        else:
            await NewSessionResultHandler(self).handle(sender, payload)

    async def vote(self, pid, answer=True):
        return await CoreService.vote_new_session(self, pid, answer)

    def open(self):
        return list(self.session_manager.active_sessions)

    def results(self):
        return [p for name, p in self.events if name == "new_session_result"]


def _net(monkeypatch, *ids):
    monkeypatch.setattr("dpc_client_core.signing.sign_vote", lambda **k: {
        "signature": "s", "signer_node_id": k["voter_node_id"], "timestamp": k["timestamp"]})
    net = {}
    for node_id in ids:
        net[node_id] = Node(net, node_id)
    for a in ids:
        for b in ids:
            if a < b:
                _link(net, a, b)
    return [net[i] for i in ids]


def _link(net, a, b):
    net[a].p2p_manager.peers[b] = object()
    net[b].p2p_manager.peers[a] = object()


def _cut(a, b):
    a.p2p_manager.peers.pop(b.node_id, None)
    b.p2p_manager.peers.pop(a.node_id, None)


async def _meet(a, b):
    """A new connection, and what both sides then do in the peer-list hook."""
    _link(a.net, a.node_id, b.node_id)
    await a.session_manager.offer_open_votes(b.node_id)
    await b.session_manager.offer_open_votes(a.node_id)


async def _propose(node, *others, chat=GROUP):
    answer = await node.session_manager.propose_new_session(chat, {node.node_id, *(o.node_id for o in others)})
    return answer["proposal_id"]


@pytest.mark.asyncio
async def test_a_silent_member_does_not_end_the_vote_and_its_late_yes_does(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    before = asyncio.all_tasks()
    pid = await _propose(anna, bob, carol)
    await bob.vote(pid)

    assert asyncio.all_tasks() == before, "nothing waits to end the vote by itself"
    assert all(n.open() == [pid] and not n.cleared for n in (anna, bob, carol))

    await carol.vote(pid)
    for node in (anna, bob, carol):
        assert node.open() == [] and node.cleared == [GROUP]
        assert [r["result"] for r in node.results()] == ["approved"]


@pytest.mark.asyncio
async def test_a_no_ends_it_once_everyone_answered_and_the_window_learns_whose(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(anna, bob, carol)
    await bob.vote(pid, False)
    assert anna.open() == [pid]
    await carol.vote(pid)

    (result,) = anna.results()
    assert result["result"] == "rejected" and "withdrawn" not in result
    # Bob's result may overtake Carol's vote; the tally then still counts it.
    assert result["votes"][BOB] is False and result["vote_tally"] == {"approve": 2, "reject": 1, "total": 3}
    assert anna.cleared == bob.cleared == carol.cleared == []


@pytest.mark.asyncio
async def test_a_vote_from_outside_neither_counts_nor_completes(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(anna, bob, carol)
    await bob.vote(pid)
    await anna.session_manager.handle_vote_message(DAVE, {"proposal_id": pid, "vote": True}, DAVE)
    assert anna.open() == [pid]


@pytest.mark.asyncio
async def test_only_the_author_withdraws_and_it_ends_for_everyone(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(anna, bob, carol)
    await bob.vote(pid)

    assert (await CoreService.withdraw_new_session(bob, pid))["reason"] == "not_the_author"
    assert (await CoreService.withdraw_new_session(anna, pid))["status"] == "success"
    assert (await CoreService.withdraw_new_session(anna, pid))["reason"] == "already_decided"

    for node in (anna, bob, carol):
        assert node.open() == [] and node.cleared == []
        (result,) = node.results()
        # "rejected" is what a node on older code acts on.
        assert result["result"] == "rejected" and result["withdrawn"] is True
    assert (await carol.vote(pid))["status"] == "error"
    assert "withdraw_new_session" in ALLOWED_COMMANDS
    assert "withdraw_new_session" not in GROUP_BRIDGE_COMMANDS


@pytest.mark.asyncio
async def test_a_withdrawn_vote_of_a_pair_names_the_chat_as_each_side_does(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob, chat=BOB)
    await CoreService.withdraw_new_session(anna, pid)
    # A 1:1 chat is named by the other node on each side.
    assert anna.results()[0]["conversation_id"] == BOB
    assert bob.results()[0]["conversation_id"] == ANNA


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["voter", "one that had answered", "author"])
async def test_a_node_that_restarted_gets_the_vote_and_the_answers_back(monkeypatch, who):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(anna, bob, carol)
    await bob.vote(pid)
    node = {"voter": carol, "one that had answered": bob, "author": anna}[who]
    others = [n for n in (anna, bob, carol) if n is not node]
    for other in others:
        _cut(node, other)
    node.start()
    for other in others:
        await _meet(other, node)

    session = node.session_manager.active_sessions[pid]
    assert session.proposal.votes == {ANNA: True, BOB: True}
    assert session.is_initiator is (node is anna)
    if node is anna:
        assert (await CoreService.withdraw_new_session(anna, pid))["status"] == "success"
        return
    await carol.vote(pid)
    assert all(n.cleared == [GROUP] for n in (anna, bob, carol))


@pytest.mark.asyncio
async def test_a_yes_lost_with_the_connection_arrives_on_the_next_one(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob, chat=BOB)
    _cut(anna, bob)
    await bob.vote(pid)
    assert bob.cleared == [ANNA] and anna.open() == [pid]

    await _meet(anna, bob)
    assert anna.open() == [] and anna.cleared == [BOB]
    assert bob.cleared == [ANNA], "the vote it had already ended is not opened again"


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [True, False])
async def test_the_result_right_behind_the_last_vote_does_not_overtake_it(monkeypatch, last):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob)
    vote = {"proposal_id": pid, "vote": last, "voter_node_id": BOB, "conversation_id": GROUP}
    result = {"proposal_id": pid, "conversation_id": GROUP, "clear_history": last,
              "result": "approved" if last else "rejected"}
    await asyncio.gather(anna.receive(BOB, {"command": "VOTE_NEW_SESSION", "payload": vote}),
                         anna.receive(BOB, {"command": "NEW_SESSION_RESULT", "payload": result}))
    assert anna.cleared == ([GROUP] if last else []) and len(anna.markers) == len(anna.cleared)
    assert len(anna.results()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("away_s,written", [(3600, True), (5, True), (3600, False)])
async def test_a_node_that_learns_of_the_approval_later_keeps_the_new_sessions_messages(monkeypatch, away_s, written):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob)
    voted = (datetime.now(timezone.utc) - timedelta(seconds=away_s)).isoformat()
    anna.history += [{"timestamp": T1}, {"content": "no time"}]
    if written:
        anna.history.append({"timestamp": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
    session = anna.session_manager.active_sessions[pid]
    session.proposal.signed_votes[ANNA]["timestamp"] = "2020-01-01T00:00:00+00:00"
    await anna.session_manager.handle_vote_message(
        BOB, {"proposal_id": pid, "vote": True, "signature": "s", "timestamp": voted}, BOB)
    assert anna.markers == [voted], "every node dates the session by its last vote"
    assert (anna.kept_after, anna.cleared) == (([voted], []) if written else ([], [GROUP]))
    told = [name for name, _ in anna.events if name in ("new_session_result", "group_history_synced")]
    assert told == ["new_session_result", "group_history_synced"][:1 + written], "the window empties the chat first"


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", [None, "not a time", "2999-01-01T00:00:00+00:00"])
async def test_a_vote_without_a_usable_time_dates_the_session_now(monkeypatch, stamp):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob)
    before = datetime.now(timezone.utc)
    await anna.session_manager.handle_vote_message(
        BOB, {"proposal_id": pid, "vote": True, "signature": "s", "timestamp": stamp}, BOB)
    assert before <= datetime.fromisoformat(anna.markers[0]) <= datetime.now(timezone.utc)
    assert anna.cleared == [GROUP]


@pytest.mark.asyncio
async def test_a_withdrawal_missed_while_away_is_learned_on_return(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob)
    _cut(anna, bob)
    await CoreService.withdraw_new_session(anna, pid)
    assert bob.open() == [pid]
    await _meet(anna, bob)
    assert bob.open() == [] and bob.cleared == [] and bob.results()[0]["withdrawn"] is True


@pytest.mark.asyncio
async def test_the_vote_is_offered_once_per_connection(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    await _propose(anna, bob)
    assert await anna.session_manager.offer_open_votes(BOB) == 0    # the proposal itself went over it
    await _meet(anna, bob)
    assert await anna.session_manager.offer_open_votes(BOB) == 0
    _link(anna.net, ANNA, BOB)                                      # dialled again, never left `peers`
    assert await anna.session_manager.offer_open_votes(BOB) == 1
    assert await anna.session_manager.offer_open_votes(DAVE) == 0


@pytest.mark.asyncio
async def test_an_author_that_lost_its_vote_and_asks_again_has_one_vote_open(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    first = await _propose(anna, bob, carol)
    old = dict(bob.session_manager.open_votes(GROUP)[0]["proposal"])
    with pytest.raises(ValueError, match="already open"):
        await _propose(anna, bob, carol)
    anna.start()
    second = await _propose(anna, bob, carol)
    assert second != first and bob.open() == carol.open() == [second]

    late = {**old, "proposal_id": "earlier", "timestamp": "2020-01-01T00:00:00+00:00"}
    await anna.session_manager.handle_proposal_message(CAROL, late)
    await bob.session_manager.handle_proposal_message(CAROL, late)
    assert anna.open() == bob.open() == [second]


@pytest.mark.asyncio
async def test_two_votes_in_one_chat_end_together_when_one_is_approved(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    first = await _propose(anna, bob)
    await bob.session_manager.handle_proposal_message(ANNA, {
        "proposal_id": "p2", "initiator_node_id": ANNA, "conversation_id": "group-other",
        "timestamp": T1, "participants": [ANNA, BOB]})
    crossed = {"proposal_id": "p3", "initiator_node_id": BOB, "conversation_id": GROUP,
               "timestamp": T1, "participants": [ANNA, BOB]}
    await anna.session_manager.handle_proposal_message(BOB, crossed)
    await bob.session_manager.handle_proposal_message(BOB, crossed)
    await bob.vote(first)
    assert anna.open() == [] and bob.open() == ["p2"]
    assert anna.cleared == bob.cleared == [GROUP]


@pytest.mark.asyncio
async def test_nobody_says_yes_for_this_node_by_naming_it_the_author(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    await anna.session_manager.handle_proposal_message(BOB, {
        "proposal_id": "forged", "initiator_node_id": ANNA, "conversation_id": GROUP,
        "timestamp": T1, "participants": [ANNA, BOB]})
    await anna.session_manager.handle_vote_message(BOB, {"proposal_id": "forged", "vote": True}, BOB)
    assert anna.open() == ["forged"] and anna.cleared == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,change", [
    (DAVE, {}),
    (BOB, {"initiator_node_id": DAVE}),
    (BOB, {"initiator_node_id": None}),
    (BOB, {"participants": [ANNA, BOB]}),
    (BOB, {"participants": [ANNA, BOB, CAROL, DAVE]}),
    (BOB, {"participants": None}),
    (BOB, {"conversation_id": ANNA}),
    (BOB, {"conversation_id": CAROL, "initiator_node_id": BOB, "participants": [BOB, CAROL]}),
    (BOB, {"timestamp": None}),
    (BOB, {"timestamp": "not a time"}),
    (BOB, {"timestamp": "2999-01-01T00:00:00Z"}),
])
async def test_a_proposal_that_is_not_of_this_chat_opens_nothing_and_closes_nothing(monkeypatch, sender, change):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(bob, anna, carol)
    now = datetime.now(timezone.utc).isoformat()
    sent = []

    async def _send(to, message):
        sent.append(to)
    anna.p2p_manager.send_message_to_peer = _send
    await ProposeNewSessionHandler(anna).handle(sender, {
        "proposal_id": "wrong", "initiator_node_id": BOB, "conversation_id": GROUP,
        "timestamp": now, "participants": [ANNA, BOB, CAROL], **change})
    assert anna.open() == [pid] and sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("second,replaces", [
    ("2026-12-01T10:00:00.5Z", True), ("2026-12-01T12:00:01+02:00", True), ("2026-12-01T11:59:59+02:00", False)])
async def test_which_of_two_votes_of_an_author_is_later_is_read_from_the_time_not_its_spelling(
        monkeypatch, second, replaces):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    for pid, moment in (("first", T1), ("second", second)):
        await anna.session_manager.handle_proposal_message(BOB, {
            "proposal_id": pid, "initiator_node_id": BOB, "conversation_id": GROUP,
            "timestamp": moment, "participants": [ANNA, BOB]})
    assert anna.open() == (["second"] if replaces else ["first"])


@pytest.mark.asyncio
async def test_whoever_received_the_proposal_does_not_send_it_back_or_on(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    await _propose(anna, bob, carol)
    for node in (bob, carol):
        for peer in (ANNA, BOB, CAROL):
            assert await node.session_manager.offer_open_votes(peer) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawn", [True, False])
async def test_a_vote_that_ended_does_not_open_again_on_a_node_that_forgot_the_end(monkeypatch, withdrawn):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(anna, bob, carol)
    _cut(carol, anna)
    _cut(carol, bob)
    if withdrawn:
        await CoreService.withdraw_new_session(anna, pid)
    else:
        await anna.receive(BOB, {"command": "NEW_SESSION_RESULT", "payload": {
            "proposal_id": pid, "conversation_id": GROUP, "result": "rejected"}})
    bob.start()
    bob._processed_message_ids.clear()

    await _meet(carol, bob)
    assert bob.open() == [], "the author remembers, and is asked at once"
    assert carol.open() == [], "and the answer is passed on"


@pytest.mark.asyncio
async def test_a_result_that_outran_the_last_vote_clears_the_chat_as_this_node_names_it(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob, chat=BOB)
    await bob.receive(ANNA, {"command": "NEW_SESSION_RESULT", "payload": {
        "proposal_id": pid, "conversation_id": BOB, "result": "approved", "clear_history": True, "timestamp": T1}})
    assert bob.cleared == [ANNA] and bob.results()[0]["conversation_id"] == ANNA


@pytest.mark.asyncio
async def test_an_older_nodes_timer_ends_the_vote_and_the_window_can_say_who_was_silent(monkeypatch):
    anna, bob, carol = _net(monkeypatch, ANNA, BOB, CAROL)
    pid = await _propose(anna, bob, carol)
    await anna.receive(BOB, {"command": "NEW_SESSION_RESULT", "payload": {
        "proposal_id": pid, "conversation_id": GROUP, "result": "rejected", "clear_history": False,
        "timestamp": "t", "vote_tally": {"approve": 1, "reject": 0, "total": 1}}})
    (result,) = anna.results()
    assert anna.open() == [] and anna.cleared == []
    assert set(result["participants"]) - set(result["votes"]) == {BOB, CAROL}


@pytest.mark.asyncio
async def test_the_open_votes_of_a_chat_are_told_to_the_window_and_not_to_the_bridge(monkeypatch):
    anna, bob = _net(monkeypatch, ANNA, BOB)
    pid = await _propose(anna, bob, chat=BOB)
    for node, chat in ((anna, BOB), (bob, ANNA)):
        node.knowledge_service = SimpleNamespace(open_proposals=lambda _chat: [])
        node._bridge_vote_refusal = lambda _chat: None
        answer = await CoreService.get_open_proposals(node, chat)
        (row,) = answer["new_session"]
        assert row["proposal"]["proposal_id"] == pid and row["votes"] == {ANNA: True}
        assert (await CoreService.get_open_proposals(node, "dpc-node-other"))["new_session"] == []
        assert "new_session" not in await CoreService.get_open_proposals(node, chat, from_bridge=True)
