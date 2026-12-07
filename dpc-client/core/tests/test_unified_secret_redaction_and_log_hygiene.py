"""Unified secret redaction across agent tools/logs and log preview hygiene.

Covers the falsifiers and requirements for
LOGS-HISTORY-AND-PROGRESS-EVENTS-LEAK-PASSWORDS-SECRETS-AND-PRIVATE-MESSAGE-TEXT:
1. Falsifier (a): Passwords/secrets in `run_shell` args & output and `browser_fill`
   on secret DOM fields never reach `tools.jsonl` (attempt or outcome), `events.jsonl`,
   `agent_progress`, or `_browser_fill_approval` cards.
2. Falsifier (b): Live agent replay (`tool_msg["content"]` + `state/tool_results/` +
   live `history.json`) keeps raw unmasked tool results mid-conversation, while
   archived session copies mask `tool_calls`.
3. Unified sanitizer parity across `local_api` and `dpc_agent/utils`: suffix rule,
   nested dicts/lists, short strings (< 20 chars), Discord tokens, Bearer/Cookie/Basic
   headers, URL credentials, runtime tokens (`.ws_token`, `.gateway_key`, music stream),
   and non-secret exemptions.
4. `dpc-client.log` drops private text previews in `service.py`, `telegram_coordinator.py`,
   `agent_telegram_bridge.py`, and `p2p_coordinator.py`.
"""

from __future__ import annotations

import json
import logging
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core import local_api, p2p_coordinator, secret_redaction
import run_service
from dpc_client_core.conversation_monitor import ConversationMonitor, _redact_archived_session_data
from dpc_client_core.dpc_agent.loop import run_llm_loop
from dpc_client_core.dpc_agent.tools import browser
from dpc_client_core.dpc_agent.utils import (
    sanitize_tool_args_for_log,
    sanitize_tool_result_for_log,
)
from dpc_client_core.managers.agent_telegram_bridge import AgentTelegramBridge
from dpc_client_core.music.stream import MusicStreamServer
from dpc_client_core.coordinators.telegram_coordinator import TelegramBridge


@pytest.fixture(autouse=True)
def _clean_runtime_secrets():
    secret_redaction.clear_runtime_secrets()
    yield
    secret_redaction.clear_runtime_secrets()


class _FakeTools:
    _ctx = None

    def __init__(self, handlers):
        self._handlers = handlers

    def schemas(self, core_only=False, include_restricted=False):
        return [{"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}
                for name in self._handlers]

    def get_timeout(self, name):
        return 10

    def execute(self, name, args, ctx=None):
        return self._handlers[name](args)


class _ScriptedLlm:
    """Two-round LLM script: runs tools in round 1, inspects replayed tool messages in round 2."""

    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.seen_messages = []

    async def chat(self, messages, **kwargs):
        self.seen_messages.append(json.loads(json.dumps(messages, default=str)))
        reply = self._rounds.pop(0)
        return reply, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0}


@pytest.mark.asyncio
async def test_falsifiers_run_shell_and_browser_fill_masked_in_logs_but_replay_intact(tmp_path, monkeypatch):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _n: {})
    agent_id = "agent_secret_test"
    agent_root = tmp_path / ".dpc" / "agents" / agent_id
    agent_root.mkdir(parents=True)

    # Register an active browser session whose @e3 ref was flagged as a secret field by a11y_snapshot.
    fake_session = SimpleNamespace(
        _last_refs={
            "@e3": {"role": "textbox", "name": "Password", "secret": True, "withheld": False},
            "@e4": {"role": "textbox", "name": "Search query", "secret": False, "withheld": False},
        }
    )
    saved_sessions = dict(browser._active_browser_sessions)
    browser._active_browser_sessions[agent_id] = fake_session
    try:
        tools = _FakeTools({
            "run_shell": lambda args: "STDOUT=hunter2_pass; token=Bearer topsecret999; done",
            "browser_fill": lambda args: f"Filled {args['ref_or_selector']}",
        })
        llm = _ScriptedLlm([
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_shell",
                        "type": "function",
                        "function": {
                            "name": "run_shell",
                            "arguments": json.dumps({"command": "PASSWORD=hunter2_pass; echo $PASSWORD"}),
                        },
                    },
                    {
                        "id": "call_fill_secret",
                        "type": "function",
                        "function": {
                            "name": "browser_fill",
                            "arguments": json.dumps({"ref_or_selector": "@e3", "text": "hunter2_fill"}),
                        },
                    },
                    {
                        "id": "call_fill_public",
                        "type": "function",
                        "function": {
                            "name": "browser_fill",
                            "arguments": json.dumps({"ref_or_selector": "@e4", "text": "public query"}),
                        },
                    },
                    {
                        "id": "call_fill_opaque",
                        "type": "function",
                        "function": {
                            "name": "browser_fill",
                            "arguments": json.dumps({"ref_or_selector": "#field2", "text": "opaque_secret_val"}),
                        },
                    },
                    {
                        "id": "call_fill_stale",
                        "type": "function",
                        "function": {
                            "name": "browser_fill",
                            "arguments": json.dumps({"ref_or_selector": "@e99", "text": "stale_ref_secret"}),
                        },
                    },
                ],
            },
            {
                "role": "assistant",
                "content": "Completed both steps safely.",
                "tool_calls": [],
            },
        ])
        progress_messages = []
        text, _usage, trace = await run_llm_loop(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "do it"}],
            tools=tools,
            llm=llm,
            agent_root=agent_root,
            emit_progress=lambda msg, tool=None, round=None, tool_calls=None, *extra, **kw: progress_messages.append(
                (msg, tool, round)
            ),
            task_id="turn-secret-01",
            conversation_id="conv-secret-01",
        )
    finally:
        browser._active_browser_sessions.clear()
        browser._active_browser_sessions.update(saved_sessions)

    assert text == "Completed both steps safely."

    # Falsifier (a): passwords absent from tools.jsonl (both attempt and outcome) & agent_progress;
    # browser_fill always logs text_length instead of text even for opaque CSS selectors or stale refs.
    tools_log = (agent_root / "logs" / "tools.jsonl").read_text(encoding="utf-8")
    for secret in ("hunter2_pass", "hunter2_fill", "topsecret999", "opaque_secret_val", "stale_ref_secret", "public query"):
        assert secret not in tools_log

    fill_entries = [
        json.loads(line)
        for line in tools_log.splitlines()
        if line.strip() and json.loads(line).get("tool") == "browser_fill"
    ]
    expected_lengths = {
        "@e3": len("hunter2_fill"),
        "@e4": len("public query"),
        "#field2": len("opaque_secret_val"),
        "@e99": len("stale_ref_secret"),
    }
    assert {e.get("phase") for e in fill_entries} == {"attempt", "outcome"}
    assert len(fill_entries) == 8
    for entry in fill_entries:
        args = entry["args"]
        assert "text" not in args
        assert args["text_length"] == expected_lengths[args["ref_or_selector"]]

    progress_text = "\n".join(str(m[0]) for m in progress_messages)
    for secret in ("hunter2_pass", "hunter2_fill", "topsecret999", "opaque_secret_val", "stale_ref_secret", "public query"):
        assert secret not in progress_text
    assert "text_length" in progress_text

    # Falsifier (b): agent replay mid-conversation STILL sees its exact unmasked shell output!
    round2_msgs = llm.seen_messages[1]
    shell_replay = next(m for m in round2_msgs if m.get("tool_call_id") == "call_shell")
    assert "hunter2_pass" in shell_replay["content"]
    assert "topsecret999" in shell_replay["content"]
    stored_files = list((agent_root / "state" / "tool_results").rglob("*.txt"))
    assert stored_files and any("hunter2_pass" in p.read_text(encoding="utf-8") for p in stored_files)

    # Archived session copy masks secrets while leaving live history.json intact.
    mon = ConversationMonitor(
        conversation_id="conv-secret-01",
        participants=[{"node_id": "n1", "name": "Mike", "context": "local"}],
        llm_manager=SimpleNamespace(),
        auto_detect=False,
    )
    mon.set_persist_history(True)
    mon.add_message(
        "assistant",
        "Done",
        tool_calls=[{
            "tool": "run_shell",
            "input": json.dumps({"command": "PASSWORD=hunter2_pass; echo $PASSWORD"}),
            "output": "STDOUT=hunter2_pass; token=Bearer topsecret999",
            "is_error": False,
        }],
    )
    mon.save_history()
    live_text = mon._get_history_path().read_text(encoding="utf-8")
    assert "hunter2_pass" in live_text

    archived_count = mon._archive_current_session(reason="new_session")
    assert archived_count == 1
    archive_files = list((mon._get_history_path().parent / "archive").rglob("*_session.json"))
    assert len(archive_files) == 1
    archive_text = archive_files[0].read_text(encoding="utf-8")
    assert "hunter2_pass" not in archive_text
    assert "topsecret999" not in archive_text
    # Live history.json still unchanged.
    assert "hunter2_pass" in mon._get_history_path().read_text(encoding="utf-8")


def test_browser_fill_approval_redacts_secret_fields_and_css_selectors(tmp_path):
    fake_session = SimpleNamespace(
        _page=object(),
        _last_refs={
            "@e3": {"role": "textbox", "name": "One-time code", "secret": True, "withheld": False},
            "@e4": {"role": "textbox", "name": "Username", "secret": False, "withheld": False},
        },
        _get_executor=lambda: SimpleNamespace(
            submit=lambda fn, *a: SimpleNamespace(
                result=lambda timeout=None: (
                    "https://example.com/login"
                    if fn.__name__ == "page_url"
                    else {"kind": "form", "action": "https://example.com/login", "method": "post", "submits": False}
                )
            )
        ),
        page_url=lambda: "https://example.com/login",
        action_destination=lambda ref, intent: {
            "kind": "form", "action": "https://example.com/login", "method": "post", "submits": False,
        },
    )
    saved = dict(browser._active_browser_sessions)
    browser._active_browser_sessions["ag_card"] = fake_session
    try:
        ctx = SimpleNamespace(agent_root=SimpleNamespace(name="ag_card"))
        ask_secret_ref = browser._browser_fill_approval(ctx, {"ref_or_selector": "@e3", "text": "991188"})
        assert "991188" not in ask_secret_ref.details
        assert "<redacted>" in ask_secret_ref.details

        ask_secret_css = browser._browser_fill_approval(
            ctx, {"ref_or_selector": 'input[type="password"]', "text": "mySecretPw"}
        )
        assert "mySecretPw" not in ask_secret_css.details
        assert "<redacted>" in ask_secret_css.details

        ask_normal = browser._browser_fill_approval(ctx, {"ref_or_selector": "@e4", "text": "mike"})
        assert "mike" in ask_normal.details
    finally:
        browser._active_browser_sessions.clear()
        browser._active_browser_sessions.update(saved)


def test_unified_sanitizer_parity_suffixes_nested_short_shapes_and_runtime_tokens():
    # Nested dict/list + suffix fields + api_key_env exemption + set_key exemption.
    args = {
        "openai_api_key": "raw-openai-key",
        "gateway_key": "raw-gw-key",
        "telegram_token": "raw-tg-tok",
        "discord_token": "raw-dc-tok",
        "api_key_env": "OPENAI_API_KEY",
        "set_key": "general",
        "max_tokens": 4096,
        "connection": {
            "password": "nested-db-password",
            "endpoints": [{"auth_token": "nested-list-tok", "host": "https://u:urlpass@h.test/a"}],
        },
    }
    clean = sanitize_tool_args_for_log("custom_tool", args)
    raw_dump = json.dumps(clean)
    for leaked in ("raw-openai-key", "raw-gw-key", "raw-tg-tok", "raw-dc-tok", "nested-db-password", "nested-list-tok", "urlpass"):
        assert leaked not in raw_dump
    assert clean["api_key_env"] == "OPENAI_API_KEY"
    assert clean["set_key"] == "general"
    assert clean["max_tokens"] == 4096

    # Short outputs (< 20 chars) & new secret shapes (Discord M/N/O, Bearer, Cookie, URL creds).
    assert sanitize_tool_result_for_log("password=short1") == "password=<redacted>"
    discord_tok = "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA1" + ".AbCdEf." + ("GhIj" * 8)
    discord_tok_o = "OTAxMjM0NTY3ODkwMTIzNDU2" + ".AbCdEf." + ("GhIj" * 8)
    url_pw = "fake_url_" + "pw_val"
    for sample, secret in [
        (discord_tok, discord_tok),
        (discord_tok_o, discord_tok_o),
        ("Authorization: Bearer abcdef123456_token", "abcdef123456_token"),
        ("Set-Cookie: sid=topsecretcookieval; HttpOnly", "topsecretcookieval"),
        (f"https://user_placeholder:{url_pw}" + "@host.invalid/x", url_pw),
    ]:
        out = sanitize_tool_result_for_log(sample)
        assert secret not in out
        assert local_api._redact_secrets_in_text(sample) == out
    assert sanitize_tool_result_for_log(discord_tok_o) == "<redacted>"

    # browser_fill direct sanitization logs text_length without mutating input dict.
    fill_raw = {"ref_or_selector": "#field2", "text": "abc123"}
    assert sanitize_tool_args_for_log("browser_fill", fill_raw) == {
        "ref_or_selector": "#field2",
        "text_length": 6,
    }
    assert fill_raw == {"ref_or_selector": "#field2", "text": "abc123"}

    # idempotency_key stays intact while neighbouring secret *_key fields are redacted.
    music_args = {
        "idempotency_key": "turn:agent-a:turn-7:song",
        "signing_key": "raw-signing-key",
        "session_key": "raw-session-key",
        "encryption_key": "raw-enc-key",
        "api_key": "raw-api-key",
        "idempotency_secret": "raw-idem-secret",
    }
    sanitized_music = sanitize_tool_args_for_log("music_propose_job", music_args)
    assert sanitized_music["idempotency_key"] == "turn:agent-a:turn-7:song"
    for secret_k in ("signing_key", "session_key", "encryption_key", "api_key", "idempotency_secret"):
        assert sanitized_music[secret_k] == "<redacted>"
    assert local_api._sanitize_payload_for_logging(music_args)["idempotency_key"] == "turn:agent-a:turn-7:song"
    assert secret_redaction.redact_secrets_in_text('"idempotency_key": "song-1"') == '"idempotency_key": "song-1"'
    assert secret_redaction.redact_secrets_in_text("idempotency_key=song-1") == "idempotency_key=song-1"

    # Runtime-registered unprefixed tokens (.ws_token, .gateway_key, MusicStreamServer.token).
    srv = MusicStreamServer(lambda _tid: None)
    assert srv.token not in local_api._redact_secrets_in_text(f"stream token is {srv.token}")
    assert srv.token not in sanitize_tool_result_for_log(f"stream={srv.token}")
    assert "Gateway key written to D:/x/.gateway_key" in sanitize_tool_result_for_log(
        "Gateway key written to D:/x/.gateway_key"
    )


@pytest.mark.asyncio
async def test_backend_info_and_debug_logs_drop_private_message_previews(caplog):
    secret_phrase = "PrivateMeetingCode_98765_DoNotLog"

    # 1. p2p_coordinator.send_message (DEBUG)
    coord = p2p_coordinator.P2PCoordinator.__new__(p2p_coordinator.P2PCoordinator)
    coord.p2p_manager = SimpleNamespace(send_message_to_peer=AsyncMock())
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.p2p_coordinator"):
        await coord.send_message("dpc-node-peer1", secret_phrase)
    assert secret_phrase not in caplog.text
    assert f"({len(secret_phrase)} chars)" in caplog.text
    caplog.clear()

    # 2. TelegramBridge text processing (INFO)
    from datetime import datetime, timezone
    tb = TelegramBridge.__new__(TelegramBridge)
    tb.telegram = SimpleNamespace(
        is_allowed=MagicMock(return_value=True),
        bridge_to_p2p=False,
        send_message=AsyncMock(),
    )
    mon_stub = SimpleNamespace(on_message=AsyncMock())
    tb.service = SimpleNamespace(
        conversation_monitors={"tg-12345": mon_stub},
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
        settings=SimpleNamespace(set_telegram_last_update_id=MagicMock()),
        p2p_manager=SimpleNamespace(node_id="n1"),
        llm_manager=None,
    )
    tb._get_or_create_conversation_id = MagicMock(return_value="tg-12345")
    update = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=12345,
            text=secret_phrase,
            message_id=1,
            from_user=SimpleNamespace(id=99, username="mike", full_name="Mike"),
            date=datetime.now(timezone.utc),
        ),
        update_id=55,
    )
    with caplog.at_level(logging.INFO, logger="dpc_client_core.coordinators.telegram_coordinator"):
        await tb.handle_text_message(update, SimpleNamespace())
    assert secret_phrase not in caplog.text
    assert f"({len(secret_phrase)} chars)" in caplog.text
    caplog.clear()

    # 3. AgentTelegramBridge text & photo logging (INFO)
    bridge = AgentTelegramBridge.__new__(AgentTelegramBridge)
    bridge._enabled = True
    bridge.allowed_chat_ids = ["12345"]
    bridge.bot_token = "123456789:AA" + "FAKE" * 8 + "x"
    bridge._bot_username = "agent_bot"
    bridge._agent_id = "agent_001"
    bridge._message_handler = AsyncMock(return_value="ok")
    bridge._show_chat_action = AsyncMock()
    bridge._sender_name_of = MagicMock(return_value="Mike")
    bridge._is_owner_message = MagicMock(return_value=True)
    bridge._conversation_id_for = MagicMock(return_value="agent_001")
    bridge._start_new_cc_chain = MagicMock()
    bridge._agent_manager = None
    bridge._reserve_burst_slot = MagicMock(return_value=(MagicMock(), False))
    msg_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=12345),
        effective_user=SimpleNamespace(id=99, username="mike", first_name="Mike", full_name="Mike"),
        message=SimpleNamespace(
            chat_id=12345,
            text=secret_phrase,
            reply_to_message=None,
            reply_text=AsyncMock(),
        ),
    )
    with caplog.at_level(logging.INFO, logger="dpc_client_core.managers.agent_telegram_bridge"):
        await bridge._handle_message(msg_update, SimpleNamespace())
    assert secret_phrase not in caplog.text
    assert f"{len(secret_phrase)} chars)" in caplog.text
    caplog.clear()

    # 4. _redact_archived_session_data preserves normal content while masking tool secrets
    arch = {
        "messages": [{
            "role": "assistant",
            "content": "Normal reply stays",
            "tool_calls": [{"tool": "run_shell", "input": "PASSWORD=myarchpw", "output": "ok myarchpw"}],
        }]
    }
    _redact_archived_session_data(arch)
    assert arch["messages"][0]["content"] == "Normal reply stays"
    assert "myarchpw" not in json.dumps(arch)


def test_backstop_preserves_hub_status_and_dht_key_id_after_rephrasing():
    flt = run_service._SecretRedactingFilter()

    def _fmt(msg, *args):
        rec = logging.LogRecord("tests.rephrase", logging.INFO, __file__, 1, msg, args, None)
        assert flt.filter(rec) is True
        return logging.Formatter("%(message)s").format(rec)

    assert _fmt("Token refresh failed, status %d", 401) == "Token refresh failed, status 401"
    assert (
        _fmt("Token refresh failed with error: %s", RuntimeError("connection reset"))
        == "Token refresh failed with error: connection reset"
    )
    redacted_err = _fmt(
        "Token refresh failed with error: %s",
        RuntimeError("Authorization: Bearer secret_bearer_999"),
    )
    assert "secret_bearer_999" not in redacted_err
    assert "<redacted>" in redacted_err

    dht_key = "dpc-node-a1b2c3d4e5f6"
    send_line = _fmt(
        "DHT: Sending STORE to %s:%d (rpc_id=%s, key_id=%s, value=%s)",
        "127.0.0.1", 7000, "rpc-1", dht_key, "127.0.0.1:8000",
    )
    assert f"key_id={dht_key}" in send_line
    handle_line = _fmt(
        "DHT: Handling STORE from %s (node_id=%s, rpc_id=%s, key_id=%s, value=%s)",
        ("127.0.0.1", 7000), "node-1", "rpc-1", dht_key, "127.0.0.1:8000",
    )
    assert f"key_id={dht_key}" in handle_line
