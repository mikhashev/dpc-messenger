"""`version`, `commit` and `modified` in HELLO and HELLO_ACK (DPTP 1.26).

A node tells a peer which code it runs only when its own rules name that peer, and
what the peer says is kept on the connection. Loopback TLS through the real
`start_server` and `connect_directly`; every file in tmp_path, never ~/.dpc.
"""

import json
import subprocess
from types import SimpleNamespace

import pytest

import dpc_client_core.p2p_manager as p2p_module
from dpc_client_core import running_code as code_module
from dpc_client_core.cli import _peer_line, _peer_row, cmd_status
from dpc_client_core.firewall import NODE_ALLOW_LISTS, ContextFirewall
from dpc_client_core.message_handlers.hello_handler import HelloHandler
from dpc_client_core.running_code import code_line, read_code, stated_code
from dpc_client_core.service import CoreService
from tests.test_a_hello_carries_the_senders_local_addresses import _manager
from tests.test_a_peer_row_in_the_status_says_it_is_connected import _status_stub
from tests.test_local_addresses_go_only_to_a_known_peer import _close, _handshake

COMMIT = "31f552a4b084c7c530b08ff287bda5e9c39efdb3"
OURS = {"version": "0.32.0", "commit": COMMIT, "modified": True}
FIELDS = ("version", "commit", "modified")
PEER = "dpc-node-" + "a" * 32
OTHER = "dpc-node-" + "b" * 32


def _firewall(tmp_path, rules, name="rules"):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(rules), encoding="utf-8")
    return ContextFirewall(path)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(p2p_module, "running_code", lambda: dict(OURS))
    return _manager(tmp_path, "a", []), _manager(tmp_path, "b", [])


@pytest.mark.asyncio
async def test_two_nodes_that_name_each_other_learn_it_both_ways(pair, tmp_path, monkeypatch):
    a, b = pair
    a.firewall = _firewall(tmp_path, {"node_groups": {"own": [b.node_id]}}, "a_rules")
    b.firewall = _firewall(tmp_path, {"compute": {"allow_nodes": [a.node_id]}}, "b_rules")
    try:
        hello, ack = await _handshake(a, b, monkeypatch)

        assert {k: hello["payload"][k] for k in FIELDS} == OURS
        assert {k: ack[k] for k in FIELDS} == OURS
        assert a.peers[b.node_id].stated_code == OURS
        assert b.peers[a.node_id].stated_code == OURS
    finally:
        await _close(a, b)


@pytest.mark.asyncio
async def test_a_stranger_is_told_nothing_and_still_connects(pair, tmp_path, monkeypatch):
    a, b = pair
    a.firewall = _firewall(tmp_path, {"node_groups": {"own": [b.node_id]}}, "a_rules")
    b.firewall = _firewall(tmp_path, {"node_groups": {"own": [OTHER]}}, "b_rules")
    try:
        hello, ack = await _handshake(a, b, monkeypatch)

        assert not set(FIELDS) & set(ack)
        assert a.peers[b.node_id].stated_code == {}
        # Each side decides for itself: the dialler does name the listener.
        assert b.peers[a.node_id].stated_code == OURS
    finally:
        await _close(a, b)


@pytest.mark.asyncio
async def test_a_listener_the_dialler_does_not_name_is_told_nothing(pair, tmp_path, monkeypatch):
    a, b = pair
    a.firewall = _firewall(tmp_path, {}, "a_rules")
    b.firewall = _firewall(tmp_path, {"node_groups": {"own": [a.node_id]}}, "b_rules")
    try:
        hello, ack = await _handshake(a, b, monkeypatch)

        assert not set(FIELDS) & set(hello["payload"])
        assert b.peers[a.node_id].stated_code == {}
        assert a.peers[b.node_id].stated_code == OURS
    finally:
        await _close(a, b)


@pytest.mark.asyncio
async def test_a_later_hello_changes_nothing_the_handshake_stated():
    """The post-connect HELLO (Hub, relay, a change of name) is not where the fields are read."""
    async def on_peer_list_change():
        return None

    direct = SimpleNamespace(stated_code=dict(OURS))
    hub = SimpleNamespace(stated_code={})
    service = SimpleNamespace(
        p2p_manager=SimpleNamespace(peers={PEER: direct, OTHER: hub}, _pending_webrtc={}),
        relay_manager=None, set_peer_metadata=lambda *a, **k: None,
        peer_metadata={}, set_peer_username=lambda *a: None,
        on_peer_list_change=on_peer_list_change,
    )
    handler = HelloHandler(service)
    await handler.handle(PEER, {"node_id": PEER, "name": "renamed"})
    await handler.handle(OTHER, {"node_id": OTHER, "name": "x", **OURS})
    assert direct.stated_code == OURS
    assert hub.stated_code == {}


@pytest.mark.asyncio
async def test_rules_that_cannot_be_read_tell_nothing_and_the_handshake_completes(pair, monkeypatch):
    a, b = pair

    def broken(node_id):
        raise RuntimeError("rules unreadable")

    a.firewall = SimpleNamespace(names_node=broken, is_blocked=lambda n: False, blocked_nodes=set())
    b.firewall = a.firewall
    try:
        hello, ack = await _handshake(a, b, monkeypatch)
        assert not set(FIELDS) & (set(ack) | set(hello["payload"]))
        assert a.node_id in b.peers
    finally:
        await _close(a, b)


@pytest.mark.parametrize("rules, named", [
    ({"node_groups": {"friends": [PEER]}}, True),
    ({"music": {"allow_nodes": [PEER]}}, True),
    ({"nodes": {PEER: {"personal.json:profile.*": "allow"}}}, True),
    ({"file_transfer": {"nodes": {PEER: {"file_transfer.allow": "allow"}}}}, True),
    ({"transcription": {"send_to_nodes": [PEER]}}, True),
    ({"file_transfer": {"allow_nodes": [PEER]}}, True),
    ({"nodes": {PEER: {"*": "deny", "personal.json:profile.name": "ALLOW"}}}, True),
    ({}, False),
    ({"node_groups": {"friends": [OTHER]}}, False),
    ({"node_groups": {"friends": PEER}}, False),
    ({"nodes": [PEER]}, False),
    ({"file_transfer": {"nodes": {PEER: {"file_transfer.allow": "ask"}}}}, False),
    ({"nodes": {PEER: {"*": "false"}}}, False),
    ({"nodes": {PEER: {"_note": "allow"}}}, False),
    ({"music": {"deny_nodes": [PEER], "blocked_nodes": [PEER]}}, False),
    ({"node_groups": {"_friends": [PEER]}}, False),
    ({"nodes": {PEER: {}}}, False),
    ({"nodes": {PEER: {"*": "deny"}}}, False),
    ({"file_transfer": {"nodes": {PEER: {"file_transfer.allow": "deny",
                                         "file_transfer.max_size_mb": 100}}}}, False),
    ({"blocked_nodes": [PEER]}, False),
    ({"blocked_nodes": [PEER], "node_groups": {"friends": [PEER]}}, False),
])
def test_what_counts_as_named_in_the_rules(tmp_path, rules, named):
    assert _firewall(tmp_path, rules).names_node(PEER) is named


@pytest.mark.parametrize("bad", [None, "", 7, ["x"], "allow", "deny", "friends", "clipboard",
                                 "dpc-node-example-abc123", PEER.upper(), PEER[:-1], PEER + "\n"])
def test_a_value_that_is_no_node_id_is_not_named(tmp_path, bad):
    # The rules file a fresh node writes for itself.
    assert ContextFirewall(tmp_path / "fresh.json").names_node(bad) is False
    assert _firewall(tmp_path, {"compute": {"allow_nodes": [bad]}}).names_node(bad) is False


def test_every_list_of_nodes_in_the_default_rules_is_accounted_for(tmp_path):
    """A new `*_nodes` key fails here until somebody says whether it names a node."""
    def keys(rules):
        if isinstance(rules, dict):
            for key, value in rules.items():
                if not key.startswith("_") and key.endswith("nodes"):
                    yield key
                yield from keys(value)

    found = set(keys(ContextFirewall(tmp_path / "fresh.json").rules))
    assert found == {*NODE_ALLOW_LISTS, "blocked_nodes", "free_nodes", "nodes"}


@pytest.mark.parametrize("fields, kept", [
    (OURS, OURS),
    ({**OURS, "modified": False}, {**OURS, "modified": False}),
    ({"version": "0.33.0-rc.1"}, {"version": "0.33.0-rc.1"}),
    ({"version": "0.32.0", "modified": True}, {"version": "0.32.0"}),
    ({"version": "0.32.0", "commit": COMMIT[:8]}, {"version": "0.32.0"}),
    ({"version": "0.32.0", "commit": COMMIT + "\n"}, {"version": "0.32.0"}),
    ({"version": "1\nFAKE LOG LINE", "commit": COMMIT}, {"commit": COMMIT}),
    ({"version": "9" * 33}, {}),
    ({"version": "unknown"}, {}),
    ({"version": 32, "commit": ["x"], "modified": "yes"}, {}),
    ({"commit": COMMIT, "modified": 1}, {"commit": COMMIT}),
    ({}, {}),
    (None, {}),
    ("0.32.0", {}),
])
def test_a_received_value_of_another_shape_is_dropped(fields, kept):
    assert stated_code(fields) == kept


def _checkout(root):
    """A git checkout holding the backend's files, with one commit."""
    core = root / "dpc-client" / "core"
    (core / "dpc_client_core").mkdir(parents=True)
    (core / "dpc_client_core" / "service.py").write_text("x = 1\n")
    (core / "run_service.py").write_text("y = 1\n")
    (root / "README.md").write_text("docs\n")
    _run(root, "init", "-q")
    _run(root, "add", "dpc-client", "README.md")
    _run(root, "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "one")
    return core


def _run(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def test_a_checkout_names_its_commit_and_only_backend_changes_count(tmp_path):
    core = _checkout(tmp_path)
    head = _run(tmp_path, "rev-parse", "HEAD")

    assert read_code(tmp_path) == {"version": code_module.__version__, "commit": head, "modified": False}

    (tmp_path / "README.md").write_text("other docs\n")
    assert read_code(tmp_path)["modified"] is False

    (core / "dpc_client_core" / "new_module.py").write_text("z = 1\n")
    assert read_code(tmp_path)["modified"] is True


def test_a_copy_inside_somebody_elses_checkout_does_not_name_its_commit(tmp_path):
    _checkout(tmp_path)
    inner = tmp_path / "venv"
    (inner / "dpc-client" / "core").mkdir(parents=True)
    (inner / "dpc-client" / "core" / "run_service.py").write_text("y = 1\n")
    assert read_code(inner) == {"version": code_module.__version__}
    assert read_code(None) == {"version": code_module.__version__}


def test_without_git_the_version_alone_is_told(tmp_path, monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(code_module, "_git", no_git)
    assert read_code(tmp_path) == {"version": code_module.__version__}


def test_the_code_is_read_once(monkeypatch):
    reads = []
    monkeypatch.setattr(code_module, "read_code", lambda repo: reads.append(repo) or {"version": "1"})
    code_module._read_once.cache_clear()
    try:
        code_module.running_code()["version"] = "a caller's own change"
        assert code_module.running_code() == {"version": "1"}
        assert len(reads) == 1
    finally:
        code_module._read_once.cache_clear()


def test_the_log_line():
    assert code_line(OURS) == "0.32.0 31f552a4 modified"
    assert code_line({"version": "0.32.0"}) == "0.32.0"
    assert code_line({"commit": COMMIT, "modified": False}) == "version not stated 31f552a4"


@pytest.mark.asyncio
async def test_the_status_carries_the_own_code_and_what_each_peer_says(monkeypatch):
    monkeypatch.setattr("dpc_client_core.service.running_code", lambda: dict(OURS))
    stub = _status_stub({
        PEER: SimpleNamespace(strategy_used="ipv4_direct", stated_code={"version": "0.31.0"}),
        OTHER: SimpleNamespace(strategy_used="hub_webrtc"),
    })

    status = await CoreService.get_status(stub)

    assert (status["commit"], status["modified"]) == (COMMIT, True)
    rows = {row["node_id"]: row["stated_code"] for row in status["peer_info"]}
    assert rows == {PEER: {"version": "0.31.0"}, OTHER: {}}


@pytest.mark.asyncio
async def test_a_node_without_a_window_shows_them_in_the_terminal(monkeypatch):
    status = {"node_id": OTHER, **OURS, "peer_info": [
        {"node_id": PEER, "strategy_used": "ipv4_direct", "stated_code": {"version": "0.31.0", "commit": COMMIT}},
    ]}

    async def answer(api, command, *args):
        return status

    monkeypatch.setattr("dpc_client_core.cli.ok", answer)
    lines = []
    await cmd_status(None, SimpleNamespace(json=False), lines.append)

    assert "version: 0.32.0 31f552a4 modified" in lines
    assert any("says it runs 0.31.0 31f552a4)" in line for line in lines)
    # An older peer, or one that does not name this node, says nothing.
    assert "says it runs" not in _peer_line(_peer_row({"node_id": PEER, "strategy_used": "hub_webrtc"}))
