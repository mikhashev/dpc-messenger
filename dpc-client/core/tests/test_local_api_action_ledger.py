"""Local API client identity, action-ledger/INFO logging, and local HTTP refusal tests.

Covers LOCAL-API-DISPATCH-IS-DEBUG-ONLY-AND-ANONYMOUS-SO-HALF-OF-MUTATIONS-AND-ALL-CLI-BRIDGE-CALLERS-LEAVE-NO-RECORD:
1. Command classification invariants (`READ_ONLY_COMMANDS` / `SECRET_READ_COMMANDS` / fail-closed).
2. Client identity propagation from WS auth (`ui`, `cli`, `group_bridge:Anti`, `agent_bridge:Zcode`)
   plus legacy fallback (`unknown`) and failed auth recording.
3. Inline, `@slow_command`, `@sends_own_response` (success + error), disallowed commands,
   and `SECRET_READ_COMMANDS` write structural action rows + `[ACTION]` INFO/WARNING log lines
   with zero message content or secrets, while non-secret reads stay silent.
4. `CoreService.send_cc_agent_response` logs the actual `cc_name`, not hardcoded `"CC"`.
5. Local HTTP 400-403 refusals (`gateway`, `music/stream`, `file_server`) + `file_server` 200/404 logs.
6. Bridges and CLI attach `"client"` on their WebSocket auth frame.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from dpc_client_core import cli, gateway, local_api
from dpc_client_core.action_ledger import ActionLedger
from dpc_client_core.file_server import FileServer
from dpc_client_core.local_api import (
    ALLOWED_COMMANDS,
    READ_ONLY_COMMANDS,
    SECRET_READ_COMMANDS,
    LocalApiServer,
    is_recorded_command,
    sends_own_response,
    slow_command,
)
from dpc_client_core.music.stream import MusicStreamServer
from dpc_client_core.service import CoreService


class _FakeWS:
    def __init__(self, frames, remote_address=("127.0.0.1", 51234)):
        self._frames = list(frames)
        self.remote_address = remote_address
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


def test_command_classification_invariants():
    assert READ_ONLY_COMMANDS <= ALLOWED_COMMANDS
    assert SECRET_READ_COMMANDS == frozenset(
        {"get_providers_config", "get_gateway_client_lines", "get_music_stream_info"}
    )
    assert SECRET_READ_COMMANDS <= ALLOWED_COMMANDS
    assert READ_ONLY_COMMANDS.isdisjoint(SECRET_READ_COMMANDS)

    for cmd in SECRET_READ_COMMANDS:
        assert is_recorded_command(cmd) is True

    mutating_prefixes = (
        "save_", "set_", "create_", "delete_", "remove_", "add_", "send_",
        "link_", "unlink_", "block_", "unblock_", "rotate_", "clear_", "purge_",
        "repair_", "cancel_", "stop_", "start_", "install_", "propose_", "vote_",
        "accept_", "request_", "schedule_", "interrupt_", "resolve_", "shell_",
        "toggle_", "trigger_", "activate_", "reload_", "export_", "download_",
        "preload_", "decline_", "reset_", "execute_", "import_", "end_",
        "connect_", "disconnect_", "login_", "hide_", "unhide_", "rescan_",
        "keep_", "discard_", "reject_", "measure_", "judge_", "backfill_",
        "describe_", "lookup_", "transcribe_", "align_", "write_", "update_",
    )
    for cmd in READ_ONLY_COMMANDS:
        assert not cmd.startswith(mutating_prefixes), f"Mutating command leaked into READ_ONLY_COMMANDS: {cmd}"

    # Fail-closed on unknown/new commands
    assert is_recorded_command("brand_new_mutation") is True
    assert is_recorded_command("get_status") is False


@pytest.mark.asyncio
async def test_client_identity_propagation_auth_failure_and_dispatch_paths(tmp_path, caplog):
    ledger = ActionLedger(tmp_path / "ledger")
    secret_val = "sk-FAKEfake" + "FAKEfakeFAKE0123"
    private_body = "PrivateSecretMessageBody_DoNotLog_9876"

    class FakeCore:
        async def get_status(self):
            return {"status": "success", "node_id": "n1"}

        async def get_providers_config(self):
            return {"status": "success", "providers": [{"api_key": secret_val}]}

        async def send_group_agent_message(self, group_id, agent_name, text, mention_depth=0):
            return {"status": "success"}

        @slow_command
        async def save_firewall_rules(self, rules):
            return {"status": "success"}

        @slow_command
        async def save_network_config(self, config):
            raise RuntimeError("boom network")

        @sends_own_response
        async def execute_ai_query(self, conversation_id, query, command_id=None, _websocket=None):
            return {"status": "success"}

        @sends_own_response
        async def ai_assisted_instruction_creation(self, prompt, command_id=None, _websocket=None):
            raise ValueError("bad template")

    server = LocalApiServer(FakeCore(), port=0, action_ledger=ledger)
    server._auth_token = "tok"

    # 1. Failed auth records denied + WARNING [ACTION]
    bad_ws = _FakeWS([json.dumps({"id": "bad-1", "command": "auth", "token": "wrong", "client": "cli"})])
    with caplog.at_level(logging.INFO, logger="dpc_client_core.local_api"):
        assert await server._authenticate(bad_ws) is False
    assert bad_ws.closed == (1008, "invalid token")

    # 2. Legacy client omitting `client` falls back to "unknown" and reads get_status quietly
    legacy_ws = _FakeWS([
        json.dumps({"id": "a0", "command": "auth", "token": "tok"}),
        json.dumps({"id": "c0", "command": "get_status", "payload": {}}),
        json.dumps({"id": "c-bad", "command": "nonexistent_cmd", "payload": {}}),
    ])
    with caplog.at_level(logging.INFO, logger="dpc_client_core.local_api"):
        await server._handler(legacy_ws)

    # 3. A named bridge client (the 1:1 agent bridge; the group bridge is held to two commands,
    #    ADR-049 Amendment 1) across inline, secret read, slow, and own-response
    bridge_ws = _FakeWS([
        json.dumps({"id": "a1", "command": "auth", "token": "tok", "client": "agent_bridge:Anti"}),
        json.dumps({
            "id": "cid-msg",
            "command": "send_group_agent_message",
            "payload": {"group_id": "group-123", "agent_name": "Anti", "text": private_body},
        }),
        json.dumps({"id": "cid-secret", "command": "get_providers_config", "payload": {}}),
        json.dumps({
            "id": "cid-slow-ok",
            "command": "save_firewall_rules",
            "payload": {"rules": {"allow": True}},
        }),
        json.dumps({
            "id": "cid-slow-err",
            "command": "save_network_config",
            "payload": {"config": {"hub_url": "https://x"}},
        }),
        json.dumps({
            "id": "cid-own-ok",
            "command": "execute_ai_query",
            "payload": {"conversation_id": "agent_001", "query": private_body},
        }),
        json.dumps({
            "id": "cid-own-err",
            "command": "ai_assisted_instruction_creation",
            "payload": {"prompt": private_body},
        }),
    ])
    with caplog.at_level(logging.INFO, logger="dpc_client_core.local_api"):
        await server._handler(bridge_ws)
        await asyncio.sleep(0.05)

    rows = list(ledger.rows())
    actions = {r.get("correlation_id") or r.get("action"): r for r in rows}

    assert actions["bad-1"]["outcome"] == "denied"
    assert actions["bad-1"]["reason"] == "invalid_token"
    assert "c0" not in actions  # get_status is read-only and non-secret

    assert actions["c-bad"]["who"] == "unknown"
    assert actions["c-bad"]["outcome"] == "denied"
    assert actions["c-bad"]["reason"] == "disallowed_command"

    msg_row = actions["cid-msg"]
    assert msg_row["who"] == "agent_bridge:Anti"
    assert msg_row["target"] == "group-123"
    assert msg_row["outcome"] == "ok"
    assert msg_row["meta"]["as_name"] == "Anti"
    assert msg_row["meta"]["payload_keys"] == ["agent_name", "group_id", "text"]

    sec_row = actions["cid-secret"]
    assert sec_row["who"] == "agent_bridge:Anti"
    assert sec_row["action"] == "get_providers_config"
    assert sec_row["meta"]["secret_read"] is True

    assert actions["cid-slow-ok"]["outcome"] == "ok"
    assert actions["cid-slow-err"]["outcome"] == "error"
    assert actions["cid-slow-err"]["reason"] == "RuntimeError"
    assert actions["cid-own-ok"]["outcome"] == "ok"
    assert actions["cid-own-ok"]["target"] == "agent_001"
    assert actions["cid-own-err"]["outcome"] == "error"
    assert actions["cid-own-err"]["reason"] == "ValueError"

    # Zero private bodies or secrets in logs or ledger
    raw_ledger = json.dumps(rows)
    assert private_body not in raw_ledger
    assert secret_val not in raw_ledger
    assert private_body not in caplog.text
    assert secret_val not in caplog.text
    assert "Local API client 'agent_bridge:Anti' authenticated" in caplog.text
    assert "Local API client 'agent_bridge:Anti' connected" in caplog.text
    assert "Local API client 'agent_bridge:Anti' disconnected" in caplog.text
    assert "cid-slow-err" in caplog.text and "agent_bridge:Anti" in caplog.text


@pytest.mark.asyncio
async def test_send_cc_agent_response_logs_sender_name_not_hardcoded_cc(caplog):
    svc = CoreService.__new__(CoreService)
    monitor = SimpleNamespace(
        message_history=[],
        add_message=MagicMock(),
        save_history=MagicMock(),
        get_last_msg_index=MagicMock(return_value=1),
    )
    manager = SimpleNamespace(
        agent_id="agent_001",
        _agent_monitors={"agent_001": monitor},
        get_session_state=MagicMock(return_value={"tokens_after_last_response": 10}),
    )
    svc.llm_manager = SimpleNamespace(
        providers={"dpc_agent": SimpleNamespace(get_manager=MagicMock(return_value=manager))}
    )
    svc.local_api = SimpleNamespace(broadcast_event=AsyncMock())
    svc.telegram_manager = None
    svc.get_cc_display_name = MagicMock(return_value="CC")
    svc._get_agent_display_name = MagicMock(return_value="Ark")

    with caplog.at_level(logging.INFO, logger="dpc_client_core.service"):
        res = await svc.send_cc_agent_response(
            conversation_id="agent_001",
            text="hello from Anti",
            sender_name="Anti",
            _skip_broadcast=True,
        )
    assert res["status"] == "success"
    assert "External agent response from Anti injected into agent_001 (15 chars)" in caplog.text
    assert "hello from Anti" not in caplog.text


@pytest.mark.asyncio
async def test_http_refusals_gateway_stream_and_file_server(tmp_path, caplog):
    ledger = ActionLedger(tmp_path / "ledger")

    # 1. Gateway 400 (bad Host) and 401 (bad key)
    gw_svc = SimpleNamespace(
        llm_manager=SimpleNamespace(providers={}),
        firewall=None,
        p2p_manager=None,
        settings=None,
        get_inference_menu=lambda: [],
    )
    gw = gateway.GatewayServer(gw_svc, host="127.0.0.1", port=0, key_path=tmp_path / ".gateway_key")
    gw.gateway.serving_lists = lambda: None
    gw.gateway.max_image_bytes = lambda: 1024 * 1024
    await gw.start()
    try:
        gw_url = f"http://127.0.0.1:{gw.port}"
        async with aiohttp.ClientSession() as sess:
            with caplog.at_level(logging.WARNING, logger="dpc_client_core.gateway"):
                async with sess.get(f"{gw_url}/v1/models", headers={"Host": "evil.example:9997"}) as resp:
                    assert resp.status == 400
                async with sess.get(f"{gw_url}/v1/models", headers={"Authorization": "Bearer wrong_key_123"}) as resp:
                    assert resp.status == 401
    finally:
        await gw.stop()

    # 2. MusicStreamServer 403 (bad Host and bad token)
    ms = MusicStreamServer(lambda _tid: None, host="127.0.0.1", port=0)
    await ms.start()
    try:
        ms_url = ms.base_url
        async with aiohttp.ClientSession() as sess:
            with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.stream"):
                async with sess.get(f"{ms_url}/music/track/tr1?t=bad", headers={"Host": "evil.example:9996"}) as resp:
                    assert resp.status == 403
                async with sess.get(f"{ms_url}/music/track/tr1?t=wrong_stream_tok") as resp:
                    assert resp.status == 403
    finally:
        await ms.stop()

    # 3. FileServer 403 traversal + 404 + 200 INFO logging with remote
    conv_files = tmp_path / "conversations" / "conv1" / "files"
    conv_files.mkdir(parents=True)
    (conv_files / "hello.txt").write_bytes(b"ok-bytes")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    fs_port = sock.getsockname()[1]
    sock.close()
    fs = FileServer(tmp_path, host="127.0.0.1", port=fs_port)
    fs.start()
    try:
        with caplog.at_level(logging.INFO, logger="dpc_client_core.file_server"):
            def _fetch(path: str) -> int:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{fs_port}{path}", timeout=5) as r:
                        r.read()
                        return r.status
                except urllib.error.HTTPError as err:
                    return err.code

            assert await asyncio.to_thread(_fetch, "/files/conv1/hello.txt") == 200
            assert await asyncio.to_thread(_fetch, "/files/conv1/missing.txt") == 404
            assert await asyncio.to_thread(_fetch, "/files/conv1/..%5Chistory.json") == 403
    finally:
        await asyncio.to_thread(fs.stop)

    rows = list(ledger.rows())
    gw_rows = [r for r in rows if r["surface"] == "http_gateway"]
    ms_rows = [r for r in rows if r["surface"] == "http_music_stream"]
    fs_rows = [r for r in rows if r["surface"] == "http_file_server"]

    assert {r["meta"]["status_code"] for r in gw_rows} == {400, 401}
    assert {r["meta"]["status_code"] for r in ms_rows} == {403}
    assert {r["meta"]["status_code"] for r in fs_rows} == {403}
    for r in (*gw_rows, *ms_rows, *fs_rows):
        assert r["outcome"] == "denied"
        assert "127.0.0.1" in r["meta"]["remote"]
    assert ms.token not in caplog.text and ms.token not in json.dumps(rows)
    assert "wrong_stream_tok" not in caplog.text
    assert any("Served file to 127.0.0.1" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)
    assert any("File not found (404) for 127.0.0.1" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)


@pytest.mark.asyncio
async def test_cli_and_bridges_send_client_identity_on_auth(tmp_path, monkeypatch):
    import cc_agent_bridge
    import cc_group_chat_bridge

    # 1. cli.Api
    (tmp_path / ".ws_token").write_text("tok-cli", encoding="utf-8")
    monkeypatch.setenv("DPC_API_PORT", "9999")
    sent_cli = []

    class _FakeWsConn:
        def __init__(self, sink):
            self._sink = sink

        async def send(self, raw):
            self._sink.append(json.loads(raw))

        async def recv(self):
            return json.dumps({"id": "cli-auth", "command": "auth", "status": "OK", "payload": {}})

        async def close(self):
            pass

    async def _fake_connect(*_a, **_kw):
        return _FakeWsConn(sent_cli)

    import websockets
    monkeypatch.setattr(websockets, "connect", _fake_connect)
    async with cli.Api(tmp_path):
        pass
    assert sent_cli == [{"id": "cli-auth", "command": "auth", "token": "tok-cli", "client": "cli"}]

    # 2. cc_agent_bridge.send_response & cc_group_chat_bridge.send_group_message
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    sent_agent = []
    sent_group = []

    def _ctx_factory(sink):
        class _Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def send(self, raw):
                sink.append(json.loads(raw))

            async def recv(self):
                last = sink[-1]
                return json.dumps({"id": last["id"], "status": "OK", "payload": {}})

        return lambda *_a, **_kw: _Ctx()

    monkeypatch.setattr(websockets, "connect", _ctx_factory(sent_agent))
    await cc_agent_bridge.send_response("hi", conversation_id="agent_001", name="Zcode")
    assert sent_agent[0]["client"] == "agent_bridge:Zcode"

    group_dir = tmp_path / "conversations" / "group-abc-test"
    group_dir.mkdir(parents=True)
    (group_dir / "metadata.json").write_text(json.dumps({"group_id": "group-abc"}), encoding="utf-8")
    monkeypatch.setattr(cc_group_chat_bridge, "_this_node_on_roster", lambda _g: True)
    monkeypatch.setattr(websockets, "connect", _ctx_factory(sent_group))
    await cc_group_chat_bridge.send_group_message("group-abc", "hello", name="Anti")
    assert sent_group[0]["client"] == "group_bridge:Anti"


def test_file_server_handler_without_client_address_refuses_and_records_unknown_remote(tmp_path):
    from dpc_client_core.file_server import FileServerHandler

    handler = FileServerHandler.__new__(FileServerHandler)
    handler.dpc_home_dir = tmp_path
    handler.path = "/files/conv1/.."
    handler.wfile = io.BytesIO()
    answer = {}
    handler.send_error = lambda code, msg=None: answer.setdefault("code", code)
    handler.send_response = lambda code: answer.setdefault("code", code)
    handler.send_header = lambda *a: None
    handler.end_headers = lambda: None

    assert not hasattr(handler, "client_address")
    handler.do_GET()

    assert answer["code"] == 403
    rows = [
        r for r in ActionLedger(tmp_path / "ledger").rows()
        if r.get("surface") == "http_file_server"
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "denied"
    assert row["who"] == "http:unknown"
    assert row["meta"]["remote"] == "unknown"
    assert row["meta"]["status_code"] == 403


@pytest.mark.asyncio
async def test_activate_group_chat_records_only_when_briefs_posted_or_error(tmp_path, caplog):
    ledger = ActionLedger(tmp_path / "ledger")

    async def _activate(group_id: str):
        if group_id == "group-noop":
            return {"status": "ok", "briefs_posted": 0}
        if group_id == "group-posted":
            return {"status": "ok", "briefs_posted": 1}
        if group_id == "group-err-dict":
            return {"status": "error", "message": "corrupt metadata"}
        raise RuntimeError("disk fail")

    core = SimpleNamespace(
        activate_group_chat=_activate,
        save_firewall_rules=AsyncMock(return_value={"status": "ok"}),
    )
    server = LocalApiServer(core_service=core, action_ledger=ledger)
    server._auth_token = "tok"

    ws = _FakeWS([
        json.dumps({"id": "a1", "command": "auth", "token": "tok", "client": "ui"}),
        json.dumps({"id": "cid-noop", "command": "activate_group_chat", "payload": {"group_id": "group-noop"}}),
        json.dumps({"id": "cid-posted", "command": "activate_group_chat", "payload": {"group_id": "group-posted"}}),
        json.dumps({"id": "cid-err-dict", "command": "activate_group_chat", "payload": {"group_id": "group-err-dict"}}),
        json.dumps({"id": "cid-exc", "command": "activate_group_chat", "payload": {"group_id": "group-exc"}}),
        json.dumps({"id": "cid-neighbor", "command": "save_firewall_rules", "payload": {"rules": {}}}),
    ])
    with caplog.at_level(logging.INFO, logger="dpc_client_core.local_api"):
        await server._handler(ws)
        await asyncio.sleep(0.05)

    rows = list(ledger.rows())
    assert "cid-noop" not in [r.get("correlation_id") for r in rows]
    assert "cid-noop" not in caplog.text

    by_cid = {r["correlation_id"]: r for r in rows}
    assert set(by_cid.keys()) == {"cid-posted", "cid-err-dict", "cid-exc", "cid-neighbor"}

    posted = by_cid["cid-posted"]
    assert posted["who"] == "ui"
    assert posted["action"] == "activate_group_chat"
    assert posted["target"] == "group-posted"
    assert posted["outcome"] == "ok"
    assert posted["meta"]["briefs_posted"] == 1

    err_dict = by_cid["cid-err-dict"]
    assert err_dict["outcome"] == "error"
    assert err_dict["reason"] == "corrupt metadata"

    exc = by_cid["cid-exc"]
    assert exc["outcome"] == "error"
    assert exc["reason"] == "RuntimeError"

    assert by_cid["cid-neighbor"]["action"] == "save_firewall_rules"
    assert by_cid["cid-neighbor"]["outcome"] == "ok"
