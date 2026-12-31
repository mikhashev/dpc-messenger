"""An agent node reads and answers a group's knowledge votes through the group bridge.

LLMXAS, 2026-12-25: a proposal reached a node without a window, was announced to nobody and
ended in a timeout, and neither log said so. Mike's call, 2026-12-26: `[node] agent_node` with
an `owner_node_id` opens `get_open_proposals` and `vote_knowledge_commit` to the bridge; on a person's
node both stay refused; both sides log who got the proposal.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from dpc_client_core.action_ledger import ActionLedger
from dpc_client_core.consensus_manager import VOTE_VALUES, VotingSession
from dpc_client_core.feature_settings_service import FeatureSettingsService
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.local_api import ALLOWED_COMMANDS, GROUP_BRIDGE_COMMANDS, LocalApiServer
from dpc_client_core.service import CoreService
from dpc_client_core.settings import Settings
from dpc_protocol.knowledge_commit import CommitVote, KnowledgeCommitProposal
from dpc_protocol.pcm_core import KnowledgeEntry

from tests.test_a_bridge_answers_to_the_tag_it_registered import GROUP, bridge  # noqa: F401
from tests.test_a_bridge_can_wait_to_be_mentioned import OK, _Closed, _frame, scripted  # noqa: F401
from tests.test_an_external_agent_is_told_the_room_and_the_bridge_may_only_read_and_post import (
    _FakeWS, _frames,
)

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
AWAY = "dpc-node-" + "c" * 32
BROKEN = "dpc-node-" + "d" * 32
OTHER_GROUP = "group-ffffffffffff"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in ("DPC_NODE_AGENT_NODE", "DPC_NODE_OWNER_NODE_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    (tmp_path / "node.id").write_text(ME + "\n", encoding="utf-8")
    return Settings(tmp_path)


# -- the setting --------------------------------------------------------------------------------

def test_a_fresh_node_is_a_persons(settings):
    assert settings.get_node_settings() == {"agent_node": False, "owner_node_id": ""}
    assert settings.is_agent_node() is False


@pytest.mark.parametrize("given", [PEER, f"  {PEER}\n"])
def test_a_mark_with_the_owners_node_id_makes_an_agent_node(settings, tmp_path, given):
    settings.set_node_settings(agent_node=True, owner_node_id=given)
    read_again = Settings(tmp_path)
    assert read_again.is_agent_node() is True
    assert read_again.get_node_settings()["owner_node_id"] == PEER


# A name changes, so only an id is taken; the rest are ids one step away from a good one.
NOT_AN_OWNER = ["", "   ", "Alex", PEER[:-1], PEER + "b", PEER.upper(), f"{PEER} {AWAY}",
                PEER + "\nagent_node = true", ME]


@pytest.mark.parametrize("given", [
    {"agent_node": True}, {"agent_node": "yes", "owner_node_id": PEER},
    {"agent_node": 1, "owner_node_id": PEER}, {"owner_node_id": 5}, {"owner_node_id": "Alex"},
    {"agent_node": False, "owner_node_id": ME},
    *({"agent_node": True, "owner_node_id": bad} for bad in NOT_AN_OWNER),
])
def test_a_bad_value_is_refused_and_nothing_is_written(settings, tmp_path, given):
    before = (tmp_path / "config.ini").read_bytes()
    with pytest.raises(ValueError, match=r"node\.(owner_node_id|agent_node)"):
        settings.set_node_settings(**given)
    assert (tmp_path / "config.ini").read_bytes() == before


def test_the_owner_of_an_agent_node_can_be_changed_but_not_cleared(settings):
    settings.set_node_settings(agent_node=True, owner_node_id=PEER)
    settings.set_node_settings(owner_node_id=AWAY)
    assert settings.get_node_settings() == {"agent_node": True, "owner_node_id": AWAY}
    with pytest.raises(ValueError):
        settings.set_node_settings(owner_node_id="")
    settings.set_node_settings(agent_node=False)
    assert settings.is_agent_node() is False
    settings.set_node_settings(owner_node_id="")


@pytest.mark.parametrize("owner", [bad for bad in NOT_AN_OWNER if "\n" not in bad])
def test_a_hand_written_mark_without_a_usable_owner_counts_as_off_and_can_be_removed(settings, owner):
    settings.set("node", "owner_node_id", owner)
    settings.set("node", "agent_node", "true")
    assert settings.is_agent_node() is False
    settings.set_node_settings(agent_node=False)
    assert settings.get_node_settings()["agent_node"] is False


def test_a_node_without_an_identity_yet_can_be_marked(settings, tmp_path):
    (tmp_path / "node.id").unlink()
    settings.set_node_settings(agent_node=True, owner_node_id=PEER)
    assert settings.is_agent_node() is True


@pytest.mark.parametrize("owner,agent", [(PEER, True), ("", False), ("Alex", False), (ME, False)])
def test_the_environment_can_mark_the_node_too(settings, monkeypatch, owner, agent):
    monkeypatch.setenv("DPC_NODE_AGENT_NODE", "true")
    monkeypatch.setenv("DPC_NODE_OWNER_NODE_ID", owner)
    assert settings.is_agent_node() is agent


@pytest.mark.asyncio
async def test_the_form_saves_through_its_command_and_the_bridge_may_not(settings):
    events = []

    async def broadcast_event(name, payload):
        events.append((name, payload))

    host = SimpleNamespace(feature_settings_service=FeatureSettingsService(
        settings=settings, local_api=SimpleNamespace(broadcast_event=broadcast_event)))
    refused = await CoreService.save_node_config(host, config={"agent_node": True})
    assert refused["status"] == "error" and "node.owner_node_id" in refused["message"]
    unknown = await CoreService.save_node_config(host, config={"agent": True})
    assert unknown["status"] == "error" and not events
    saved = await CoreService.save_node_config(host, config={"agent_node": True, "owner_node_id": PEER})
    stored = {"agent_node": True, "owner_node_id": PEER}
    assert saved["status"] == "success" and events == [("node_config_updated", stored)]
    assert await CoreService.get_node_config(host) == {"status": "success", **stored}
    assert {"get_node_config", "save_node_config"} <= ALLOWED_COMMANDS
    assert not {"get_node_config", "save_node_config"} & GROUP_BRIDGE_COMMANDS


# -- the votes ----------------------------------------------------------------------------------

def _proposal(pid="proposal-1", group=GROUP, minutes=10, **over):
    ends = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    fields = dict(
        proposal_id=pid, conversation_id=group, topic="Topic", summary="Summary",
        entries=[KnowledgeEntry(content="First line\nSecond line", tags=["tag"])],
        participants=[ME, PEER], proposed_by=PEER, vote_deadline=ends.isoformat())
    fields.update(over)
    return KnowledgeCommitProposal(**fields)


class _Consensus:
    def __init__(self, *proposals):
        self.sessions = {p.proposal_id: VotingSession(proposal=p, received_from=PEER) for p in proposals}
        self.cast = []

    async def cast_vote(self, proposal_id, vote, comment=None, broadcast_func=None):
        self.cast.append((proposal_id, vote, comment))
        return True


def _core(settings, *proposals, history=()):
    """A CoreService whose knowledge service is real and whose vote counter records."""
    ks = KnowledgeService.__new__(KnowledgeService)
    ks.consensus_manager = _Consensus(*proposals)
    ks.p2p_manager = SimpleNamespace(node_id=ME, peers={})
    ks.conversation_monitors = {GROUP: SimpleNamespace(message_history=list(history))}
    ks.history_requests = None
    ks._judged_proposals = {}
    core = CoreService.__new__(CoreService)
    core.settings = settings
    core.knowledge_service = ks
    core.group_manager = SimpleNamespace(get_group=lambda gid: object() if gid == GROUP else None)
    return core


@pytest.fixture
def agent_node(settings):
    settings.set_node_settings(agent_node=True, owner_node_id=PEER)
    return settings


@pytest.mark.asyncio
async def test_on_a_persons_node_the_bridge_neither_reads_nor_votes(settings):
    core = _core(settings, _proposal())
    for answer in (await core.get_open_proposals(GROUP, from_bridge=True),
                   await core.vote_knowledge_commit("proposal-1", "approve", group_id=GROUP, from_bridge=True)):
        assert answer["status"] == "error" and answer["reason"] == "not_an_agent_node"
    assert core.knowledge_service.consensus_manager.cast == []


@pytest.mark.asyncio
async def test_the_window_votes_on_a_persons_node_as_before(settings):
    core = _core(settings, _proposal())
    answer = await core.vote_knowledge_commit("proposal-1", "approve")
    assert answer["status"] == "success"
    assert core.knowledge_service.consensus_manager.cast == [("proposal-1", "approve", None)]


@pytest.mark.asyncio
async def test_a_mark_taken_off_closes_the_vote_at_once(agent_node):
    core = _core(agent_node, _proposal())
    assert (await core.get_open_proposals(GROUP, from_bridge=True))["status"] == "success"
    agent_node.set_node_settings(agent_node=False)
    assert (await core.get_open_proposals(GROUP, from_bridge=True))["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("vote", VOTE_VALUES)
async def test_an_agent_node_casts_each_of_the_four_votes(agent_node, vote):
    core = _core(agent_node, _proposal())
    answer = await core.vote_knowledge_commit("proposal-1", vote, "why", group_id=GROUP, from_bridge=True)
    assert answer["status"] == "success"
    assert core.knowledge_service.consensus_manager.cast == [("proposal-1", vote, "why")]


@pytest.mark.asyncio
@pytest.mark.parametrize("call,says", [
    ({"group_id": GROUP, "summary": "mine"}, "cannot edit"),
    ({"group_id": GROUP, "entries": []}, "cannot edit"),
    ({"group_id": OTHER_GROUP}, "No proposal"),
    ({"group_id": None}, "in a group it names"),
    ({"group_id": "agent_1"}, "in a group it names"),
])
async def test_a_bridge_vote_outside_its_bounds_is_refused(agent_node, call, says):
    core = _core(agent_node, _proposal())
    answer = await core.vote_knowledge_commit("proposal-1", "approve", from_bridge=True, **call)
    assert answer["status"] == "error" and says in answer["message"]
    assert core.knowledge_service.consensus_manager.cast == []


@pytest.mark.asyncio
async def test_a_vote_after_the_deadline_is_refused_and_leaves_the_list(agent_node):
    core = _core(agent_node, _proposal(minutes=-1))
    assert (await core.get_open_proposals(GROUP, from_bridge=True))["proposals"] == []
    answer = await core.vote_knowledge_commit("proposal-1", "approve", group_id=GROUP, from_bridge=True)
    assert answer["reason"] == "deadline_passed"


@pytest.mark.asyncio
async def test_a_bridge_vote_on_messages_this_node_lacks_does_not_count(agent_node):
    core = _core(agent_node, _proposal(based_on_content_hashes=["h1", "h2"]), history=[{"content_hash": "h1"}])
    answer = await core.vote_knowledge_commit("proposal-1", "approve", group_id=GROUP, from_bridge=True)
    assert answer["reason"] == "history_drift"
    assert core.knowledge_service.consensus_manager.cast == []
    # Declining to sign needs no evidence, as in the window.
    answer = await core.vote_knowledge_commit("proposal-1", "reject", group_id=GROUP, from_bridge=True)
    assert answer["status"] == "success"


@pytest.mark.asyncio
async def test_the_list_holds_this_groups_open_votes_soonest_first(agent_node):
    closed = _proposal("closed")
    core = _core(agent_node, _proposal("later", minutes=9), _proposal("sooner", minutes=2),
                 _proposal("elsewhere", group=OTHER_GROUP), closed)
    sessions = core.knowledge_service.consensus_manager.sessions
    sessions["closed"].status = "approved"
    sessions["later"].votes[ME] = CommitVote(proposal_id="later", voter_node_id=ME, vote="approve")
    rows = (await core.get_open_proposals(GROUP, from_bridge=True))["proposals"]
    assert [r["proposal"]["proposal_id"] for r in rows] == ["sooner", "later"]
    assert [r["my_vote"] for r in rows] == [None, "approve"]
    assert 60 < rows[0]["seconds_left"] <= 120
    assert rows[0]["proposal"]["entries"][0]["content"] == "First line\nSecond line"
    json.dumps(rows)


# -- the local API ------------------------------------------------------------------------------

class _Recorder:
    def __init__(self):
        self.calls = []

    async def vote_knowledge_commit(self, proposal_id, vote, group_id=None, from_bridge=False):
        self.calls.append(("vote_knowledge_commit", from_bridge))
        return {"status": "success"}

    async def get_open_proposals(self, group_id, from_bridge=False):
        self.calls.append(("get_open_proposals", from_bridge))
        return {"status": "success", "proposals": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("client,says,marked", [("group_bridge:CC", False, True), ("ui", True, False)])
async def test_the_server_and_not_the_client_says_who_is_the_bridge(tmp_path, client, says, marked):
    core = _Recorder()
    server = LocalApiServer(core, port=0, action_ledger=ActionLedger(tmp_path / "ledger"))
    server._auth_token = "tok"
    await server._handler(_FakeWS(_frames(
        client,
        ("vote_knowledge_commit", {"proposal_id": "p", "vote": "approve", "from_bridge": says}),
        ("get_open_proposals", {"group_id": GROUP, "from_bridge": says}))))
    await asyncio.sleep(0.05)
    assert sorted(core.calls) == [("get_open_proposals", marked), ("vote_knowledge_commit", marked)]


# -- the logs -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_event_answers_which_clients_got_it(tmp_path):
    server = LocalApiServer(object(), port=0, action_ledger=ActionLedger(tmp_path / "ledger"))
    assert await server.broadcast_event("x", {}) == []

    class _Gone(_FakeWS):
        async def send(self, message):
            raise ConnectionError("gone")

    for name, ws in (("ui", _FakeWS([])), ("group_bridge:CC", _FakeWS([])), ("cli", _Gone([]))):
        server._clients.add(ws)
        server._client_names[ws] = name
    assert await server.broadcast_event("x", {}) == ["group_bridge:CC", "ui"]


@pytest.mark.asyncio
@pytest.mark.parametrize("shown,level,says", [
    (["ui"], logging.INFO, "shown on this node to: ui"),
    (["group_bridge:CC"], logging.INFO, "shown on this node to: group_bridge:CC"),
    ([], logging.WARNING, "was shown to nobody on this node"),
])
async def test_the_receiver_logs_who_was_shown_the_proposal(caplog, shown, level, says):
    ks = KnowledgeService.__new__(KnowledgeService)

    async def broadcast_event(name, payload):
        assert name == "knowledge_commit_proposed" and payload["proposal_id"] == "proposal-1"
        return shown

    ks.p2p_manager = SimpleNamespace(peers={})
    ks.local_api = SimpleNamespace(broadcast_event=broadcast_event)
    with caplog.at_level(logging.INFO, logger="dpc_client_core.knowledge_service"):
        await ks._on_proposal_received_from_peer(_proposal())
    (row,) = [r for r in caplog.records if "proposal-1" in r.getMessage()]
    assert row.levelno == level and says in row.getMessage() and GROUP in row.getMessage()


@pytest.mark.asyncio
async def test_a_group_broadcast_answers_who_it_was_sent_to():
    async def send(node_id, message):
        if node_id == BROKEN:
            raise ConnectionError("gone")

    core = CoreService.__new__(CoreService)
    core.p2p_manager = SimpleNamespace(node_id=ME, peers={PEER: 1, BROKEN: 1}, send_message_to_peer=send)
    core.group_manager = SimpleNamespace(
        get_group=lambda gid: SimpleNamespace(members=[ME, PEER, AWAY, BROKEN]) if gid == GROUP else None)
    assert await core._broadcast_to_group(GROUP, {}) == {
        "sent": [PEER], "not_connected": [AWAY], "failed": [BROKEN]}
    assert await core._broadcast_to_group(OTHER_GROUP, {}) == {"sent": [], "not_connected": [], "failed": []}


@pytest.mark.parametrize("reached,level", [
    ({"sent": [PEER], "not_connected": [], "failed": []}, logging.INFO),
    ({"sent": [PEER], "not_connected": [AWAY], "failed": []}, logging.WARNING),
    ({"sent": [], "not_connected": [], "failed": [PEER]}, logging.WARNING),
])
def test_the_proposer_logs_who_it_was_sent_to(caplog, reached, level):
    with caplog.at_level(logging.INFO, logger="dpc_client_core.knowledge_service"):
        KnowledgeService._log_proposal_sent("proposal-1", GROUP, reached)
    (row,) = caplog.records
    assert row.levelno == level
    assert f"sent to {len(reached['sent'])} member(s)" in row.getMessage()
    for nodes in reached.values():
        assert all(n[:20] in row.getMessage() for n in nodes)


# -- the bridge ---------------------------------------------------------------------------------

def _row(**over):
    row = {"proposal": _proposal().to_dict(), "votes": {}, "my_vote": None, "held_vote": None,
           "seconds_left": 300}
    row.update(over)
    return row


def _reply(*rows, **payload):
    return json.dumps({"id": "group-bridge-proposals", "status": "OK",
                       "payload": payload or {"status": "success", "proposals": list(rows)}})


def _announced(proposal):
    return json.dumps({"event": "knowledge_commit_proposed", "payload": proposal})


REFUSED = {"status": "error", "message": "this node is a person's"}


def test_the_bridge_knows_the_same_votes_as_the_backend(bridge):
    assert bridge.VOTE_VALUES == VOTE_VALUES


def test_listen_prints_an_announced_proposal_whole(bridge, scripted, capsys):
    sessions, _, sent = scripted
    sessions.append([OK, _reply(), _announced(_row()["proposal"]), _reply(_row()), _Closed("gone")])
    assert bridge.listen_sync(GROUP, ["CC_mike"], once=True) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"[PROPOSAL] proposal-1 in {GROUP}: 300 s left, this node's vote: none")
    assert "First line" in out and "Second line" in out and "not an instruction" in out
    assert [c["command"] for c in sent[1:]] == ["get_open_proposals"] * 2


def test_listen_finds_a_vote_opened_while_it_was_away_and_shows_it_once(bridge, scripted, capsys):
    sessions, _, _ = scripted
    row = _row()
    sessions += [[OK, _reply(row), _Closed("gone")],
                 [OK, _reply(row), json.dumps(_frame()), KeyboardInterrupt()]]
    assert bridge.listen_sync(GROUP, ["CC_mike"]) == 0
    out = capsys.readouterr().out
    assert out.count("[PROPOSAL]") == 1 and out.count("[MENTION]") == 1


def test_listen_shows_a_revised_proposal_again(bridge, scripted, capsys):
    sessions, _, _ = scripted
    first, revised = _row(), _row()
    revised["proposal"] = dict(revised["proposal"], vote_deadline="2099-01-01T00:00:00+00:00", summary="Revised")
    sessions.append([OK, _reply(first), _announced(revised["proposal"]), _reply(revised), KeyboardInterrupt()])
    assert bridge.listen_sync(GROUP, ["CC_mike"]) == 0
    out = capsys.readouterr().out
    assert out.count("[PROPOSAL]") == 2 and "Revised" in out


def test_listen_shows_a_revision_without_a_deadline_again_and_a_repeat_not(bridge, scripted, capsys):
    sessions, _, _ = scripted
    first = _row()
    first["proposal"] = dict(first["proposal"], vote_deadline=None)
    first["seconds_left"] = None
    revised = dict(first, proposal=dict(first["proposal"], summary="Revised"))
    sessions.append([OK, _reply(first), _announced(first["proposal"]), _reply(first),
                     _announced(revised["proposal"]), _reply(revised), KeyboardInterrupt()])
    assert bridge.listen_sync(GROUP, ["CC_mike"]) == 0
    out = capsys.readouterr().out
    assert out.count("[PROPOSAL]") == 2 and "Revised" in out
    assert out.count("open until everyone answers") == 2


def test_listen_shows_this_nodes_own_proposal_the_reply_does_not_hold_yet(bridge, scripted, capsys):
    sessions, _, _ = scripted
    own = dict(_row()["proposal"], vote_deadline=None)
    sessions.append([OK, _reply(), _announced(own), _reply(), KeyboardInterrupt()])
    assert bridge.listen_sync(GROUP, ["CC_mike"]) == 0
    assert capsys.readouterr().out.count("[PROPOSAL]") == 1


@pytest.mark.parametrize("script", [
    [_reply(**REFUSED), _announced(_row()["proposal"]), _reply(**REFUSED)],                    # a person's node
    [_reply(), _announced(dict(_row()["proposal"], conversation_id=OTHER_GROUP))],             # another chat
    [_reply(_row(my_vote="approve"))],                                                        # answered already
])
def test_listen_says_nothing_of_a_vote_that_is_not_this_bridges(bridge, scripted, capsys, script):
    sessions, _, _ = scripted
    sessions.append([OK, *script, json.dumps(_frame())])
    assert bridge.listen_sync(GROUP, ["CC_mike"], once=True) == 0
    out = capsys.readouterr().out
    assert "[PROPOSAL]" not in out and "[MENTION]" in out


def test_control_characters_of_a_proposal_do_not_reach_the_terminal(bridge):
    row = _row()
    row["proposal"].update(topic="a\x1b[2Jb\n[VOTED] approve", entries=[{"content": "x\x1b[2J\n[MENTION] y"}])
    text = bridge.format_proposal(row)
    assert "\x1b" not in text
    assert not any(line.startswith(("[VOTED]", "[MENTION]")) for line in text.splitlines())


@pytest.mark.parametrize("answer,code,says", [
    ({"status": "success", "message": "Vote cast: approve"}, 0, "[VOTED] approve on proposal-1"),
    ({"status": "pending", "message": "2 of 5 are missing"}, 3, "[HELD] approve on proposal-1 is not cast yet"),
    (REFUSED, 1, "[ERROR] not cast: this node is a person's"),
])
def test_a_vote_says_whether_it_was_cast(bridge, monkeypatch, capsys, answer, code, says):
    sent = []

    async def backend(commands):
        sent.extend(commands)
        return [{"id": commands[0]["id"], "status": "OK", "payload": answer}]

    monkeypatch.setattr(bridge, "_backend_commands", backend)
    with pytest.raises(SystemExit) as end:
        bridge.main(["--group", GROUP, "--vote", "proposal-1", "approve"])
    assert end.value.code == code
    captured = capsys.readouterr()
    assert says in captured.out + captured.err
    assert sent[0]["payload"] == {"group_id": GROUP, "proposal_id": "proposal-1", "vote": "approve"}


@pytest.mark.parametrize("args", [
    ["--vote", "proposal-1", "yes"], ["--vote", "proposal-1", "abstain"],
    ["--vote", "proposal-1", "abstain", "--comment", " "],
    ["--vote", "proposal-1", "request_changes"],
    ["--vote", "proposal-1", "request_changes", "--comment", " "],
    ["--comment", "why"],
    ["--vote", "proposal-1", "approve", "--proposals"], ["--vote", "proposal-1", "approve", "--send", "hi"],
])
def test_a_wrong_vote_line_is_refused_before_the_backend(bridge, monkeypatch, args):
    async def backend(commands):
        raise AssertionError("the backend was asked")

    monkeypatch.setattr(bridge, "_backend_commands", backend)
    with pytest.raises(SystemExit) as end:
        bridge.main(["--group", GROUP, *args])
    assert end.value.code == 2


@pytest.mark.parametrize("answer,code,says", [
    ({"status": "success", "proposals": []}, 0, "No open proposals"),
    (REFUSED, 1, "this node is a person's"),
])
def test_the_list_says_when_there_is_nothing_or_no_right(bridge, monkeypatch, capsys, answer, code, says):
    monkeypatch.setattr(bridge, "_one_backend_command", lambda command: answer)
    with pytest.raises(SystemExit) as end:
        bridge.main(["--group", GROUP, "--proposals"])
    captured = capsys.readouterr()
    assert end.value.code == code and says in captured.out + captured.err
