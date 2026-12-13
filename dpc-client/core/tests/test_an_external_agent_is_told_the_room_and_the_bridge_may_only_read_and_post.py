"""ADR-049 Amendment 1: an external agent is told the room it reads, by who is in it, and the
group bridge may call only the block read and the post.

- The bridge's reply and the mention event carry `room`: the kind by the roster (the audience
  mark left out, as for the owner's logged-in tools), the mark as stored, the node groups and
  the rule line; an unknown kind gets the strict line.
- A client named `group_bridge` or `group_bridge:<tag>` is refused every other command, and
  the refusal is recorded.
- In a room with another person's node a bridge post carries only an external-agent tag this
  node registered there: neither the transitional CC display name nor an embedded agent's name.
- The bridge prints a [ROOM] line; with no room it says to treat the room as a mixed one.
"""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

import cc_group_chat_bridge as bridge
from dpc_client_core.action_ledger import ActionLedger
from dpc_client_core.dpc_agent import chat_kind as ck
from dpc_client_core.local_api import LocalApiServer, is_group_bridge_client
from dpc_client_core.service import EXTERNAL_ROOM_RULE_STRICT

ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32
GID = "group-0a52389f2bb6"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    folder = tmp_path / "conversations" / f"{GID}-friends"
    folder.mkdir(parents=True)
    (folder / "settings.json").write_text(json.dumps({"persist_history": True}), encoding="utf-8")
    return folder


def _group(*members, agents=None, names=None):
    return SimpleNamespace(group_id=GID, name="friends", members=list(members), is_discord_bridge=False,
                           agents=agents or {}, agent_names=names or {})


def _service(group):
    from dpc_client_core.service import CoreService
    service = CoreService.__new__(CoreService)
    service.group_manager = SimpleNamespace(node_id=ME, get_group=lambda gid: group if gid == GID else None)
    service.p2p_manager = SimpleNamespace(node_id=ME)
    service.firewall = SimpleNamespace(rules={}, node_groups={"friends": [FRIEND]})
    service.get_cc_display_name = lambda: "CC"
    service._get_agent_display_name = lambda aid: {"agent_ark": "Ark"}.get(aid, aid)
    return service


# -- the room ----------------------------------------------------------------------------------

def test_a_room_with_another_node_gets_the_strict_line_and_names_its_node_groups(home):
    room = _service(_group(ME, FRIEND))._group_room(GID)
    assert room["kind"] == ck.GROUP_WITH_OTHER_NODES
    assert room["rule"] == EXTERNAL_ROOM_RULE_STRICT and "open for an answer only" in room["rule"]
    assert room["node_groups"] == ["friends"] and room["audience"] is None


def test_the_private_mark_does_not_change_the_room_but_is_shown(home):
    ck.set_chat_audience(GID, "private")
    room = _service(_group(ME, FRIEND))._group_room(GID)
    assert room["kind"] == ck.GROUP_WITH_OTHER_NODES and room["audience"] == "private"
    assert room["rule"] == EXTERNAL_ROOM_RULE_STRICT


def test_a_room_of_the_owners_own_nodes_says_so_and_an_unknown_group_has_none(home):
    service = _service(_group(ME))
    room = service._group_room(GID)
    assert room["kind"] == ck.PERSONAL_GROUP and room["rule"] == "only the owner's own nodes are in this room"
    assert service._group_room("group-ffffffffffff") is None


def test_a_kind_that_cannot_be_read_gets_the_strict_line(home, monkeypatch):
    service = _service(_group(ME))

    def broken(_gid):
        raise RuntimeError("no roster")

    monkeypatch.setattr(service, "_group_chat_kind", broken)
    assert service._group_room(GID)["rule"] == EXTERNAL_ROOM_RULE_STRICT


@pytest.mark.asyncio
async def test_the_bridges_reply_carries_the_room_beside_the_block(home, monkeypatch):
    service = _service(_group(ME, FRIEND))
    monkeypatch.setattr(service, "_group_chat_context", lambda gid: {"chat_type": "group"})
    monkeypatch.setattr(service, "_group_token_usage_for_bridge", lambda gid: None)
    reply = await service.get_group_chat_context(GID)
    assert reply["room"]["kind"] == ck.GROUP_WITH_OTHER_NODES
    assert "room" not in reply["chat_context"], "the block embedded agents get keeps its keys"


# -- the post ----------------------------------------------------------------------------------

@pytest.mark.parametrize("members,agents,name,refused", [
    ([ME, FRIEND], {ME: ["ext:CC"]}, "CC", False),           # a registered tag in a mixed room
    ([ME, FRIEND], {ME: ["agent_ark"]}, "CC", True),         # the transitional display name there
    ([ME, FRIEND], {ME: ["agent_ark", "ext:CC"]}, "Ark", True),  # an embedded agent's name there
    ([ME], {ME: ["agent_ark"]}, "CC", False),                # the owner's own nodes: as before
])
def test_a_bridge_post_beside_another_node_needs_a_registered_external_tag(home, members, agents, name, refused):
    group = _group(*members, agents=agents)
    refusal = _service(group)._external_post_refusal(group, GID, name)
    assert (refusal is not None) is refused, refusal
    if refused:
        assert "another person's node" in refusal["message"]


def test_a_registered_tag_counts_under_its_display_name_too(home):
    group = _group(ME, FRIEND, agents={ME: ["ext:cc_mike"]}, names={ME: {"ext:cc_mike": "CC Mike"}})
    service = _service(group)
    assert service._external_post_refusal(group, GID, "CC Mike") is None
    assert service._external_post_refusal(group, GID, "cc_mike") is None


# -- the local API -----------------------------------------------------------------------------

class _FakeWS:
    def __init__(self, frames):
        self._frames = list(frames)
        self.remote_address = ("127.0.0.1", 51234)
        self.sent = []
        self.closed = None

    async def recv(self):
        return self._frames.pop(0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


class _Core:
    def __init__(self):
        self.calls = []

    async def get_group_chat_context(self, group_id):
        self.calls.append(("get_group_chat_context", group_id))
        return {"status": "success", "chat_context": {}}

    async def send_group_agent_message(self, group_id, agent_name, text, mention_depth=0, from_bridge=False):
        self.calls.append(("send_group_agent_message", from_bridge))
        return {"status": "success"}

    async def set_group_audience(self, group_id, audience=None):
        self.calls.append(("set_group_audience", audience))
        return {"status": "success"}


def _frames(client, *commands):
    out = [json.dumps({"id": "auth", "command": "auth", "token": "tok", "client": client})]
    for i, (command, payload) in enumerate(commands):
        out.append(json.dumps({"id": f"c{i}", "command": command, "payload": payload}))
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["group_bridge:Zcode", "group_bridge"])
async def test_the_group_bridge_may_only_read_the_block_and_post(tmp_path, caplog, client):
    core = _Core()
    ledger = ActionLedger(tmp_path / "ledger")
    server = LocalApiServer(core, port=0, action_ledger=ledger)
    server._auth_token = "tok"
    ws = _FakeWS(_frames(client,
                         ("set_group_audience", {"group_id": GID, "audience": "private"}),
                         ("get_group_chat_context", {"group_id": GID}),
                         ("send_group_agent_message", {"group_id": GID, "agent_name": "Zcode", "text": "hi",
                                                       "from_bridge": False})))
    with caplog.at_level(logging.INFO, logger="dpc_client_core.local_api"):
        await server._handler(ws)
        await asyncio.sleep(0.05)
    assert ("set_group_audience", "private") not in core.calls
    assert core.calls == [("get_group_chat_context", GID), ("send_group_agent_message", True)], \
        "the post is marked as a bridge's by the server, whatever the client sent"
    refused = next(m for m in ws.sent if m.get("id") == "c0")
    assert refused.get("status") != "OK" and "may not call set_group_audience" in json.dumps(refused)
    rows = {r.get("correlation_id"): r for r in ledger.rows()}
    assert rows["c0"]["outcome"] == "denied" and rows["c0"]["reason"] == "group_bridge_command"


@pytest.mark.asyncio
async def test_another_client_keeps_every_command(tmp_path):
    core = _Core()
    server = LocalApiServer(core, port=0, action_ledger=ActionLedger(tmp_path / "ledger"))
    server._auth_token = "tok"
    ws = _FakeWS(_frames("ui", ("set_group_audience", {"group_id": GID, "audience": "private"}),
                         ("send_group_agent_message", {"group_id": GID, "agent_name": "Ark", "text": "hi"})))
    await server._handler(ws)
    await asyncio.sleep(0.05)
    assert core.calls == [("set_group_audience", "private"), ("send_group_agent_message", False)]


@pytest.mark.parametrize("client,held", [("group_bridge", True), ("group_bridge:CC", True),
                                         ("group_bridges", False), ("agent_bridge:Zcode", False),
                                         ("ui", False)])
def test_the_bridge_label_is_matched_whole(client, held):
    assert is_group_bridge_client(client) is held


# -- the bridge's line -------------------------------------------------------------------------

class _BridgeWS:
    """Answers each command with the reply `answer` builds for it; records what was sent."""

    def __init__(self, sent, answer):
        self.sent, self.answer = sent, answer

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        return json.dumps(self.answer(self.sent[-1]))


def _bridge_home(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    (tmp_path / ".ws_token").write_text("tok", encoding="utf-8")
    group_dir = tmp_path / "conversations" / f"{GID}-friends"
    group_dir.mkdir(parents=True)
    (group_dir / "metadata.json").write_text(json.dumps({"group_id": GID, "members": [ME]}), encoding="utf-8")
    (group_dir / "history.json").write_text(json.dumps({"messages": []}), encoding="utf-8")
    monkeypatch.setattr(bridge, "_this_node_on_roster", lambda _g: True)


@pytest.mark.parametrize("reply,says", [
    ({"chat_context": {}, "room": {"kind": ck.GROUP_WITH_OTHER_NODES, "node_groups": [],
                                   "rule": EXTERNAL_ROOM_RULE_STRICT}},
     "[ROOM] group_with_other_nodes — another person's node"),
    (None, "[ROOM] unknown (the backend gave no reply)"),
])
def test_every_read_prints_the_room_after_the_counter(tmp_path, monkeypatch, capsys, reply, says):
    _bridge_home(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, "_fetch_chat_replies", lambda ids: {GID: reply})
    bridge.main(["--group", GID, "--last", "10", "--as", "CC"])
    lines = capsys.readouterr().out.splitlines()
    tokens = next(i for i, line in enumerate(lines) if line.startswith("[TOKENS]"))
    assert lines[tokens + 1].startswith(says), lines


@pytest.mark.asyncio
async def test_a_send_asks_for_nothing_but_its_post(tmp_path, monkeypatch, capsys):
    import websockets
    sent = []

    def answer(frame):
        if frame.get("command") == "auth":
            return {"status": "OK"}
        return {"id": frame["id"], "status": "OK", "payload": {"status": "success"}}

    _bridge_home(tmp_path, monkeypatch)
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _BridgeWS(sent, answer))
    await bridge.send_group_message(GID, "hello", name="CC")
    assert [f["command"] for f in sent] == ["auth", "send_group_agent_message"]
    assert "[ROOM]" not in capsys.readouterr().out, "seen after the post: the backend's tag rule decides"


def test_the_bridge_prints_the_room_and_a_missing_room_reads_as_a_mixed_one():
    line = bridge.format_room({"kind": ck.GROUP_WITH_OTHER_NODES, "audience": "private",
                               "node_groups": ["friends"], "rule": EXTERNAL_ROOM_RULE_STRICT})
    assert line.startswith("[ROOM] group_with_other_nodes (node groups: friends) [audience mark: private] — ")
    assert line.endswith(EXTERNAL_ROOM_RULE_STRICT)
    assert bridge.format_room({"kind": ck.PERSONAL_GROUP, "node_groups": [],
                               "rule": "only the owner's own nodes are in this room"}) == \
        "[ROOM] personal_group — only the owner's own nodes are in this room"
    missing = bridge.format_room(None, "backend not reached: refused")
    assert missing.startswith("[ROOM] unknown (backend not reached: refused)")
    assert "treat it as a room with another person's node" in missing


# -- Anti's review, #177 ----------------------------------------------------------------------

@pytest.mark.parametrize("allowed,fallback,woken", [
    ([], False, set()),            # a mixed room with nothing registered: the display name sleeps
    ([], True, {"cc"}),            # the owner's own nodes: the transitional name still wakes
    (["ext:CC"], False, {"cc"}),   # a registered tag wakes in a mixed room
])
def test_the_display_name_is_not_woken_where_its_post_would_be_refused(allowed, fallback, woken):
    from dpc_client_core.service import external_agents_to_wake
    got, _warn = external_agents_to_wake(allowed, {"cc"}, "CC", fallback_allowed=fallback)
    assert got == woken
    all_got, _ = external_agents_to_wake(allowed, set(), "CC", mention_all=True, fallback_allowed=fallback)
    assert all_got == woken, "@all follows the same rule"


@pytest.mark.parametrize("client", ["Group_Bridge:CC", "GROUP_BRIDGE"])
def test_the_bridge_label_ignores_case(client):
    assert is_group_bridge_client(client) is True


@pytest.mark.asyncio
async def test_from_bridge_sent_by_another_client_is_dropped(tmp_path):
    core = _Core()
    server = LocalApiServer(core, port=0, action_ledger=ActionLedger(tmp_path / "ledger"))
    server._auth_token = "tok"
    ws = _FakeWS(_frames("ui", ("send_group_agent_message",
                                {"group_id": GID, "agent_name": "Ark", "text": "hi", "from_bridge": True})))
    await server._handler(ws)
    await asyncio.sleep(0.05)
    assert core.calls == [("send_group_agent_message", False)]


LAPTOP = "dpc-node-" + "b" * 32


@pytest.mark.parametrize("node_value,profiles,kind", [
    ("mine", {}, ck.PERSONAL_GROUP),                      # the node's group, no profile at all
    ("mine", {"agent_a": {"memory": {"own_node_group": "other"}}},
     ck.PERSONAL_GROUP),                                  # a profile's override does not decide it
    (None, {"agent_a": {"memory": {"own_node_group": "mine"}}, "agent_b": {"memory": {"own_node_group": "mine"}}},
     ck.GROUP_WITH_OTHER_NODES),                          # profiles agreeing no longer stand in for the node
    ("other", {}, ck.GROUP_WITH_OTHER_NODES),             # the node's group lacks the laptop
    ("gone", {}, ck.GROUP_WITH_OTHER_NODES),              # the node's group is missing: none
    (None, {}, ck.GROUP_WITH_OTHER_NODES),                # nothing set: strict
])
def test_a_group_with_no_embedded_agent_is_judged_by_the_nodes_own_group(home, node_value, profiles, kind):
    group = _group(ME, LAPTOP, agents={ME: ["ext:CC"]})
    service = _service(group)
    node = {"memory": {"own_node_group": node_value}} if node_value else {}
    service.firewall = SimpleNamespace(rules={"agent_profiles": profiles, "dpc_agent": node},
                                       node_groups={"mine": [LAPTOP], "other": []})
    assert service._group_chat_kind(GID)["roster_kind"] == kind
