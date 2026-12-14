"""Tests for Card 4: approval decisions and security denials in the action ledger."""

from __future__ import annotations

import logging
import threading
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dpc_client_core import firewall as firewall_mod
from dpc_client_core.action_ledger import (
    FORBIDDEN_CONTENT_KEYS,
    ActionLedger,
    RepeatCollapser,
    approval_caller,
)
from dpc_client_core.coordinators.discord_coordinator import DiscordCoordinator
from dpc_client_core.dpc_agent import owner_approval
from dpc_client_core.dpc_agent.tools import core as core_tools
from dpc_client_core.dpc_agent.tools import shell as shell_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext, ToolEntry, ToolRegistry
from dpc_client_core.firewall import ContextFirewall, suppress_extended_path_denial_log
from dpc_client_core.managers.agent_telegram_bridge import AgentTelegramBridge
from dpc_client_core.managers.discord_manager import DiscordBotManager
from dpc_client_core.service import CoreService


@pytest.fixture(autouse=True)
def _isolated_dpc_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    core_tools._pending_schedule_approvals.clear()
    shell_tools._pending_approvals.clear()
    yield tmp_path
    core_tools._pending_schedule_approvals.clear()
    shell_tools._pending_approvals.clear()


def _rows() -> list[dict]:
    return list(ActionLedger().rows())


def _assert_no_forbidden_keys(rows: list[dict]) -> None:
    for row in rows:
        meta = row.get("meta")
        if isinstance(meta, dict):
            assert not (set(meta.keys()) & FORBIDDEN_CONTENT_KEYS)


def _service(node_id: str = "dpc-node-test-owner", display_name: str = "Mike") -> CoreService:
    svc = CoreService.__new__(CoreService)
    svc.p2p_manager = types.SimpleNamespace(node_id=node_id, get_display_name=lambda: display_name)
    svc.announce_schedule_approval_closed = AsyncMock()
    svc.announce_shell_approval_closed = AsyncMock()
    return svc


@pytest.mark.asyncio
async def test_resolve_schedule_approval_records_approve_reject_and_expired(caplog):
    svc = _service()
    caplog.set_level(logging.INFO)

    core_tools._pending_schedule_approvals["sched-1"] = {
        "event": threading.Event(),
        "approved": False,
        "decided": False,
        "turn_id": "t1",
        "agent_id": "agent_001",
        "task_type": "check_back",
        "asker": "tg:999",
        "conversation_id": "conv-1",
        "tool": "check_back",
    }
    res1 = await svc.resolve_schedule_approval("sched-1", True)
    assert res1["status"] == "success"

    core_tools._pending_schedule_approvals["sched-2"] = {
        "event": threading.Event(),
        "approved": False,
        "decided": False,
        "turn_id": "t2",
        "agent_id": "agent_002",
        "task_type": "music",
        "asker": "peer-abc",
        "conversation_id": "conv-2",
        "tool": "music_propose_job",
    }
    with approval_caller("tg:429727247", resolved_via="telegram"):
        res2 = await svc.resolve_schedule_approval("sched-2", False)
    assert res2["status"] == "success"

    res3 = await svc.resolve_schedule_approval("sched-missing", True)
    assert res3["status"] == "error"

    rows = _rows()
    assert len(rows) == 3

    r1, r2, r3 = rows
    assert r1["surface"] == "approval"
    assert r1["action"] == "resolve_schedule_approval"
    assert r1["who"] == "dpc-node-test-owner"
    assert r1["outcome"] == "approved"
    assert r1["agent_id"] == "agent_001"
    assert r1["asker"] == "tg:999"
    assert r1["target"] == "check_back"
    assert r1["correlation_id"] == "sched-1"
    assert r1["meta"]["resolved_via"] == "desktop"

    assert r2["who"] == "tg:429727247"
    assert r2["outcome"] == "rejected"
    assert r2["agent_id"] == "agent_002"
    assert r2["target"] == "music_propose_job"
    assert r2["meta"]["resolved_via"] == "telegram"

    assert r3["outcome"] == "expired"
    assert r3["reason"] == "not_found_or_expired"
    assert "[ACTION] surface=approval action=resolve_schedule_approval" in caplog.text
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_resolve_shell_approval_and_whitelist_redact_secrets_and_record(caplog):
    svc = _service()
    rules = {"agent_profiles": {}}
    saved = []
    svc.firewall = types.SimpleNamespace(
        rules=rules,
        save_rules_from_dict=lambda r: (saved.append(r) or True, "ok", []),
    )
    caplog.set_level(logging.INFO)

    secret_token = "ghp_1234567890abcdefghijklmnopqr"
    shell_tools._pending_approvals["sh-1"] = {
        "command": f"curl -H 'Authorization: Bearer {secret_token}' https://example.com",
        "reason": "tier1_subshell",
        "agent_name": "agent_001",
        "agent_profile": "agent_001",
        "agent_id": "agent_001",
        "asker": "peer:alice",
        "conversation_id": "group-1",
        "event": threading.Event(),
    }

    with approval_caller("tg:429727247", resolved_via="telegram"):
        res_ok = await svc.resolve_shell_approval(
            "sh-1", approved=True, resolved_via="telegram", add_to_whitelist=True
        )
    assert res_ok["status"] == "ok"

    shell_tools._pending_approvals["sh-2"] = {
        "command": "rm -rf /tmp/scratch",
        "reason": "tier1",
        "agent_name": "agent_001",
        "agent_profile": "agent_001",
        "agent_id": "agent_001",
        "asker": "owner",
        "conversation_id": "agent_001",
        "event": threading.Event(),
    }
    res_rej = await svc.resolve_shell_approval("sh-2", approved=False, resolved_via="desktop")
    assert res_rej["status"] == "ok"

    res_exp = await svc.resolve_shell_approval("sh-gone", approved=True, resolved_via="desktop")
    assert res_exp["status"] == "error"

    rows = _rows()
    assert [r["action"] for r in rows] == [
        "resolve_shell_approval",
        "shell_add_to_whitelist",
        "resolve_shell_approval",
        "resolve_shell_approval",
    ]
    assert secret_token not in str(rows)
    assert secret_token not in caplog.text

    r_app, r_wl, r_rej, r_exp = rows
    assert r_app["who"] == "tg:429727247"
    assert r_app["outcome"] == "approved"
    assert r_app["agent_id"] == "agent_001"
    assert r_app["asker"] == "peer:alice"
    assert r_app["meta"]["add_to_whitelist"] is True

    assert r_wl["who"] == "tg:429727247"
    assert r_wl["outcome"] == "ok"
    assert r_wl["agent_id"] == "agent_001"
    assert r_wl["meta"]["already_present"] is False

    assert r_rej["who"] == "dpc-node-test-owner"
    assert r_rej["outcome"] == "rejected"
    assert r_rej["target"] == "rm -rf /tmp/scratch"

    assert r_exp["outcome"] == "expired"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_shell_add_to_whitelist_duplicate_and_save_error():
    svc = _service()
    rules = {"agent_profiles": {"agent_1": {"tool_settings": {"run_shell": {"tier1_whitelist": ["git status"]}}}}}
    svc.firewall = types.SimpleNamespace(
        rules=rules,
        save_rules_from_dict=lambda r: (True, "ok", []),
    )
    res_dup = await svc.shell_add_to_whitelist("agent_1", "git status")
    assert res_dup["status"] == "ok"

    svc.firewall.save_rules_from_dict = lambda r: (False, "disk_full", ["err"])
    res_err = await svc.shell_add_to_whitelist("agent_1", "pytest")
    assert res_err["status"] == "error"

    rows = _rows()
    assert len(rows) == 2
    assert rows[0]["outcome"] == "ok"
    assert rows[0]["meta"]["already_present"] is True
    assert rows[1]["outcome"] == "error"
    assert rows[1]["reason"] == "disk_full"


def test_owner_approval_open_gate_records_all_outcomes(tmp_path: Path, monkeypatch):
    agent_dir = tmp_path / "agent_gate"
    agent_dir.mkdir(parents=True)
    ctx = ToolContext(
        agent_root=agent_dir,
        turn_class="telegram_other",
        message_source="telegram",
        conversation_id="tg-chat-99",
        current_task_id="task-99",
    )

    refuse_entry = types.SimpleNamespace(
        name="run_shell",
        owner_approval_for_others=True,
        approval_check=lambda c, a: owner_approval.Refuse("closed path"),
    )
    g1 = owner_approval.open_gate(refuse_entry, ctx, {"command": "cat secret"})
    assert g1.refusal == "closed path"

    ask_entry = types.SimpleNamespace(
        name="music_propose_job",
        owner_approval_for_others=True,
        approval_check=lambda c, a: owner_approval.Ask("compose track"),
    )
    monkeypatch.setattr(owner_approval, "_reserve", lambda c, n: "Another card is pending")
    g2 = owner_approval.open_gate(ask_entry, ctx, {})
    assert g2.refusal == "Another card is pending"

    monkeypatch.setattr(owner_approval, "_reserve", lambda c, n: None)
    monkeypatch.setattr(owner_approval, "_release", lambda c: None)

    monkeypatch.setattr(owner_approval, "await_owner_approval", lambda *a: (False, "the user declined"))
    owner_approval.open_gate(ask_entry, ctx, {})

    monkeypatch.setattr(owner_approval, "await_owner_approval", lambda *a: (False, "nobody answered within 60s"))
    owner_approval.open_gate(ask_entry, ctx, {})

    monkeypatch.setattr(owner_approval, "await_owner_approval", lambda *a: (True, ""))
    g5 = owner_approval.open_gate(ask_entry, ctx, {})
    g5.close()

    rows = _rows()
    assert [r["outcome"] for r in rows] == ["denied", "denied", "rejected", "expired", "approved"]
    assert all(r["surface"] == "approval" and r["action"] == "owner_approval_gate" for r in rows)
    assert all(r["agent_id"] == "agent_gate" for r in rows)
    assert rows[1]["reason"] == "another_approval_pending"
    assert rows[2]["who"] == "owner"
    assert rows[4]["who"] == "owner"
    _assert_no_forbidden_keys(rows)


def test_registry_and_gate_path_record_security_denials(tmp_path: Path):
    agent_dir = tmp_path / "agent_reg"
    agent_dir.mkdir(parents=True)

    def _raise_perm(ctx: ToolContext) -> str:
        raise PermissionError("Sandbox violation: blocked")

    def _raise_gate_path(ctx: ToolContext) -> str:
        core_tools.gate_path(ctx, tmp_path / "knowledge" / "secret.md")
        return "ok"

    ctx = ToolContext(
        agent_root=agent_dir,
        tool_whitelist={"allowed_tool"},
        turn_class="telegram_other",
        message_source="telegram",
        current_task_id="task-sec",
    )
    reg = ToolRegistry(agent_root=agent_dir)
    reg.set_context(ctx)
    reg.register(ToolEntry(
        name="blocked_tool",
        schema={"name": "blocked_tool", "parameters": {"type": "object", "properties": {}}},
        handler=lambda ctx: "nope",
    ))
    reg.register(ToolEntry(
        name="allowed_tool",
        schema={"name": "allowed_tool", "parameters": {"type": "object", "properties": {}}},
        handler=lambda ctx: "nope",
        owner_only=True,
    ))
    out_wl = reg.execute("blocked_tool", {}, ctx=ctx)
    assert "not in the allowed tools list" in out_wl
    out_oo = reg.execute("allowed_tool", {}, ctx=ctx)
    assert out_oo.startswith("⚠️")

    owner_ctx = ToolContext(
        agent_root=agent_dir,
        tool_whitelist={"perm_tool", "gate_tool"},
        turn_class="owner",
        current_task_id="task-sec-2",
    )
    reg.register(ToolEntry(
        name="perm_tool",
        schema={"name": "perm_tool", "parameters": {"type": "object", "properties": {}}},
        handler=_raise_perm,
    ))
    reg.register(ToolEntry(
        name="gate_tool",
        schema={"name": "gate_tool", "parameters": {"type": "object", "properties": {}}},
        handler=_raise_gate_path,
    ))
    out_perm = reg.execute("perm_tool", {}, ctx=owner_ctx)
    assert "SANDBOX_VIOLATION" in out_perm

    non_owner_ctx = ToolContext(
        agent_root=agent_dir,
        tool_whitelist={"gate_tool"},
        turn_class="discord",
        message_source="discord",
        current_task_id="task-sec-3",
    )
    out_gate = reg.execute("gate_tool", {}, ctx=non_owner_ctx)
    assert "SANDBOX_VIOLATION" in out_gate

    rows = _rows()
    # Expect 4 distinct denials: tool_whitelist, owner_only_tool, sandbox_violation, path_gate (no duplicate for gate_path!)
    assert [r["action"] for r in rows] == [
        "tool_whitelist",
        "owner_only_tool",
        "sandbox_violation",
        "path_gate",
    ]
    assert all(r["surface"] == "firewall" and r["outcome"] == "denied" for r in rows)
    _assert_no_forbidden_keys(rows)


def test_firewall_is_extended_path_allowed_denials_and_probe_suppression(tmp_path: Path):
    import json

    ro_dir = tmp_path / "ro_ext"
    ro_dir.mkdir()
    other_dir = tmp_path / "outside"
    other_dir.mkdir()

    rules_file = tmp_path / "privacy_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "dpc_agent": {
                    "enabled": True,
                    "sandbox_extensions": {"read_only": [str(ro_dir)], "read_write": []},
                }
            }
        ),
        encoding="utf-8",
    )
    fw = ContextFirewall(rules_file)

    assert fw.is_extended_path_allowed(str(ro_dir / "file.txt"), require_write=False) is True
    assert _rows() == []

    assert fw.is_extended_path_allowed(str(ro_dir / "file.txt"), require_write=True) is False
    assert fw.is_extended_path_allowed(str(other_dir / "file.txt"), require_write=False) is False

    with suppress_extended_path_denial_log():
        assert fw.is_extended_path_allowed(str(other_dir / "probe.txt"), require_write=False) is False

    fw.dpc_agent_enabled = False
    assert fw.is_extended_path_allowed(str(ro_dir / "file.txt")) is False

    rows = _rows()
    assert [(r["action"], r["outcome"], r["reason"]) for r in rows] == [
        ("extended_path_access", "denied", "write_on_read_only_path"),
        ("extended_path_access", "denied", "path_not_in_extended_sandbox"),
        ("extended_path_access", "denied", "dpc_agent_disabled"),
    ]


@pytest.mark.asyncio
async def test_telegram_bridge_records_unauthorized_calls_and_propagates_caller():
    svc = _service()
    core_tools._pending_schedule_approvals["sch-tg"] = {
        "event": threading.Event(),
        "approved": False,
        "decided": False,
        "turn_id": "t-tg",
        "agent_id": "agent_tg",
        "task_type": "check_back",
        "tool": "check_back",
    }

    bridge = AgentTelegramBridge(
        bot_token="123:abc",
        allowed_chat_ids=["111"],
        owner_user_id="111",
        agent_id="agent_tg",
    )
    bridge._agent_manager = types.SimpleNamespace(service=svc, agent_id="agent_tg")

    def _unauth(uid: int):
        return types.SimpleNamespace(
            effective_chat=types.SimpleNamespace(id=uid, type="private"),
            effective_user=types.SimpleNamespace(id=uid),
            message=types.SimpleNamespace(text="hello", reply_text=AsyncMock()),
        )

    await bridge._handle_start_command(_unauth(901), None)
    await bridge._handle_help_command(_unauth(902), None)
    await bridge._handle_status_command(_unauth(903), None)
    await bridge._handle_newsession_command(_unauth(904), None)
    await bridge._handle_stop_command(_unauth(905), None)
    await bridge._handle_extract_knowledge_command(_unauth(906), None)
    await bridge._handle_sleep_command(_unauth(907), None)
    await bridge._handle_message(_unauth(908), None)
    await bridge._handle_voice_message(_unauth(909), None)
    await bridge._handle_photo_message(_unauth(910), None)

    non_owner_query = types.SimpleNamespace(
        data="shell:r1:approve",
        from_user=types.SimpleNamespace(id=222),
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=111, type="group")),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await bridge._handle_shell_callback(types.SimpleNamespace(callback_query=non_owner_query), None)

    unauth_cb_query = types.SimpleNamespace(
        data="vote:p1:approve",
        from_user=types.SimpleNamespace(id=999),
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=999, type="private")),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await bridge._handle_vote_callback(types.SimpleNamespace(callback_query=unauth_cb_query), None)

    owner_sched_query = types.SimpleNamespace(
        data="schedule:sch-tg:approve",
        from_user=types.SimpleNamespace(id=111),
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=111, type="private")),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await bridge._handle_schedule_callback(types.SimpleNamespace(callback_query=owner_sched_query), None)

    rows = _rows()
    tg_denials = [r for r in rows if r["surface"] == "telegram" and r["outcome"] == "denied"]
    assert [r["action"] for r in tg_denials] == [
        "command_start",
        "command_help",
        "command_status",
        "command_newsession",
        "command_stop",
        "command_extract_knowledge",
        "command_sleep",
        "message_text",
        "message_voice",
        "message_photo",
        "callback_shell",
        "callback_vote",
    ]
    assert tg_denials[10]["who"] == "tg:222"
    assert tg_denials[10]["reason"] == "not_owner"
    assert tg_denials[11]["who"] == "tg:999"
    assert tg_denials[11]["reason"] == "chat_not_allowed"

    sched_rows = [r for r in rows if r["action"] == "resolve_schedule_approval"]
    assert len(sched_rows) == 1
    assert sched_rows[0]["who"] == "tg:111"
    assert sched_rows[0]["outcome"] == "approved"
    assert sched_rows[0]["meta"]["resolved_via"] == "telegram"
    tg_sched_cb = [
        r for r in rows if r["surface"] == "telegram" and r["action"] == "callback_schedule"
    ]
    assert len(tg_sched_cb) == 1
    assert tg_sched_cb[0]["who"] == "tg:111"
    assert tg_sched_cb[0]["outcome"] == "approved"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_discord_manager_and_coordinator_record_denials_and_rate_limits():
    bot_user = types.SimpleNamespace(id=1)
    mgr = DiscordBotManager(
        service=types.SimpleNamespace(),
        config={"allowed_channel_ids": ["100"]},
    )
    mgr._client = types.SimpleNamespace(user=bot_user)
    mgr._on_message_callback = AsyncMock()
    mgr.send_message = AsyncMock(return_value=True)

    # Ambient non-mention chatter in disallowed guild channel must not flood ledger
    ambient_msg = types.SimpleNamespace(
        author=types.SimpleNamespace(id=555, name="chatter", display_name="chatter"),
        channel=types.SimpleNamespace(id=999),
        guild=types.SimpleNamespace(id=777),
        mentions=[],
        content="just chatting",
    )
    await mgr._handle_incoming_message(ambient_msg)
    assert _rows() == []

    # Direct mention in disallowed guild channel must be recorded
    mention_msg = types.SimpleNamespace(
        author=types.SimpleNamespace(id=555, name="chatter", display_name="chatter"),
        channel=types.SimpleNamespace(id=999),
        guild=types.SimpleNamespace(id=777),
        mentions=[bot_user],
        content="<@1> hello",
    )
    await mgr._handle_incoming_message(mention_msg)
    mgr._on_message_callback.assert_not_awaited()

    coord = DiscordCoordinator(service=types.SimpleNamespace(), discord_manager=mgr)
    coord._check_rate_limit = lambda uid: "Rate limit exceeded"
    rate_msg = types.SimpleNamespace(
        content="<@1> ping",
        mentions=[bot_user],
        channel=types.SimpleNamespace(id=100),
        author=types.SimpleNamespace(id=888, name="spammer", display_name="spammer"),
    )
    await coord.handle_mention(rate_msg)

    coord._check_rate_limit = lambda uid: None
    coord._check_conversation_ttl = lambda uid: None
    coord._get_url_whitelist = lambda: ["trusted.example.com"]
    coord._get_agent_id = lambda: None
    url_msg = types.SimpleNamespace(
        content="<@1> check https://evil.example.org/payload",
        mentions=[bot_user],
        channel=types.SimpleNamespace(id=100),
        author=types.SimpleNamespace(id=889, name="linkuser", display_name="linkuser"),
    )
    await coord.handle_mention(url_msg)

    rows = _rows()
    denials = [r for r in rows if r["outcome"] in ("denied", "rate_limited")]
    assert [(r["surface"], r["action"], r["who"], r["target"], r["outcome"]) for r in denials] == [
        ("discord", "channel_access", "discord:555", "channel:999", "denied"),
        ("discord", "mention_rate_limit", "discord:888", "channel:100", "rate_limited"),
        ("discord", "url_whitelist", "discord:889", "channel:100", "denied"),
    ]
    assert denials[2]["meta"]["blocked_count"] == 1
    mention_errors = [r for r in rows if r["action"] == "mention_reply"]
    assert len(mention_errors) == 1 and mention_errors[0]["outcome"] == "error"
    _assert_no_forbidden_keys(rows)


def test_active_recall_and_memory_search_filter_probes_write_zero_action_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import json
    from dpc_client_core.dpc_agent import active_recall
    from dpc_client_core.dpc_agent import agent as agent_mod
    from dpc_client_core.dpc_agent import retrieval
    from dpc_client_core.providers import model_sizes

    agent_dir = tmp_path / "agent_recall"
    agent_dir.mkdir(parents=True)
    revoked_dir = tmp_path / "revoked_ext"
    revoked_dir.mkdir()
    revoked_file = revoked_dir / "note.md"
    revoked_file.write_text("revoked content", encoding="utf-8")

    rules_file = tmp_path / "privacy_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "dpc_agent": {
                    "enabled": True,
                    "sandbox_extensions": {
                        "extended_read_enabled": True,
                        "read_only": [],
                        "read_write": [],
                    },
                },
                "agent_profiles": {
                    "agent_recall": {
                        "memory": {"enabled": True},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    fw = ContextFirewall(rules_file)

    fake_agent = types.SimpleNamespace(
        agent_root=agent_dir,
        _firewall=fw,
        _firewall_profile="agent_recall",
    )
    assert agent_mod.DpcAgent._extended_path_allowed(fake_agent, str(revoked_file)) is False
    assert (
        active_recall._extended_path_still_allowed(
            {"source_path": str(revoked_file), "source_file": "note.md"},
            lambda p: agent_mod.DpcAgent._extended_path_allowed(fake_agent, p),
        )
        is False
    )
    assert _rows() == []

    hit_meta = {
        "source_path": str(revoked_file),
        "source_file": "note.md",
        "text": "secret hit",
    }
    fake_backend = types.SimpleNamespace(
        vector=types.SimpleNamespace(load=lambda: False, source_rows=lambda: {}),
        text=types.SimpleNamespace(
            load=lambda: True,
            search=lambda q, k: [(hit_meta, 1.0)],
            source_rows=lambda: {"note.md": [hit_meta]},
        ),
        fuser=types.SimpleNamespace(
            fuse=lambda v, t: [types.SimpleNamespace(chunk_meta=m, score=s) for m, s in t]
        ),
    )
    monkeypatch.setattr(retrieval, "make_backend_for_agent", lambda root: fake_backend)
    monkeypatch.setattr(model_sizes, "is_model_cached", lambda name: False)

    ctx = ToolContext(
        agent_root=agent_dir,
        firewall=fw,
        turn_class="owner",
        message_source="ui",
    )
    ctx._agent = fake_agent
    res = core_tools.memory_search(ctx, query="revoked")
    assert "Found 0 results" in res
    assert _rows() == []


def test_read_file_and_registry_forbidden_extended_path_record_exactly_one_row(tmp_path: Path):
    import json

    agent_dir = tmp_path / "agent_read"
    agent_dir.mkdir(parents=True)
    forbidden_dir = tmp_path / "forbidden"
    forbidden_dir.mkdir()
    forbidden_file = forbidden_dir / "secret.txt"
    forbidden_file.write_text("top secret", encoding="utf-8")

    rules_file = tmp_path / "privacy_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "dpc_agent": {
                    "enabled": True,
                    "sandbox_extensions": {
                        "extended_read_enabled": True,
                        "read_only": [],
                        "read_write": [],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    fw = ContextFirewall(rules_file)

    ctx_fw = ToolContext(
        agent_root=agent_dir,
        firewall=fw,
        turn_class="owner",
        tool_whitelist={"read_file", "raw_ext_tool"},
    )
    reg = ToolRegistry(agent_root=agent_dir)
    reg.register(
        ToolEntry(
            name="raw_ext_tool",
            schema={
                "name": "raw_ext_tool",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
            handler=lambda c, path: str(c.validate_extended_path(path)),
        )
    )

    out_rf = reg.execute("read_file", {"path": str(forbidden_file)}, ctx=ctx_fw)
    assert "Access denied: Sandbox violation" in out_rf

    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["surface"] == "firewall"
    assert rows[0]["action"] == "extended_path_access"
    assert rows[0]["outcome"] == "denied"

    # A tool whose PermissionError propagates to ToolRegistry._run_handler must also write
    # exactly 1 row (no duplicate sandbox_violation row on top of extended_path_access).
    out_raw_fw = reg.execute("raw_ext_tool", {"path": str(forbidden_file)}, ctx=ctx_fw)
    assert "SANDBOX_VIOLATION" in out_raw_fw

    rows_mid = _rows()
    assert len(rows_mid) == 2
    assert rows_mid[1]["action"] == "extended_path_access"

    # When no ContextFirewall handles extended check, _run_handler still records sandbox_violation.
    ctx_no_fw = ToolContext(
        agent_root=agent_dir,
        firewall=None,
        turn_class="owner",
        tool_whitelist={"raw_ext_tool"},
    )
    out_raw_no_fw = reg.execute("raw_ext_tool", {"path": str(forbidden_file)}, ctx=ctx_no_fw)
    assert "SANDBOX_VIOLATION" in out_raw_no_fw

    rows_after = _rows()
    assert len(rows_after) == 3
    assert rows_after[2]["surface"] == "firewall"
    assert rows_after[2]["action"] == "sandbox_violation"
    assert rows_after[2]["outcome"] == "denied"
    _assert_no_forbidden_keys(rows_after)


def test_repeat_collapser_100_refusals_from_one_sender_yield_two_rows_and_second_sender_gets_own_row():
    now = [100.0]
    collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    test_log = logging.getLogger("test_repeat_collapser")

    for i in range(100):
        now[0] = 100.0 + (i * 0.5)
        collapser.record_and_log(
            test_log,
            who="tg:999",
            surface="telegram",
            action="message_text",
            target="chat:999",
            outcome="denied",
            reason="chat_not_allowed",
        )
        if i == 10:
            now[0] = 110.0
            collapser.record_and_log(
                test_log,
                who="tg:888",
                surface="telegram",
                action="message_text",
                target="chat:888",
                outcome="denied",
                reason="chat_not_allowed",
            )

    rows_in_window = _rows()
    assert len(rows_in_window) == 2
    assert [r["who"] for r in rows_in_window] == ["tg:999", "tg:888"]

    # Expire window at t=175.0: tg:999 had 99 repeats so gets 1 closing summary row;
    # tg:888 had 0 repeats so emits no extra row.
    now[0] = 175.0
    flushed = collapser.flush_expired()
    assert len(flushed) == 1

    rows_after_flush = _rows()
    sender_999 = [r for r in rows_after_flush if r["who"] == "tg:999"]
    sender_888 = [r for r in rows_after_flush if r["who"] == "tg:888"]
    assert len(sender_999) == 2
    assert sender_999[1]["meta"]["repeats"] == 99
    assert sender_999[1]["meta"]["window_seconds"] == 60
    assert len(sender_888) == 1

    # Subsequent event opens a fresh window.
    now[0] = 180.0
    opened = collapser.record_and_log(
        test_log,
        who="tg:999",
        surface="telegram",
        action="message_text",
        target="chat:999",
        outcome="denied",
        reason="chat_not_allowed",
    )
    assert opened is not None
    assert len([r for r in _rows() if r["who"] == "tg:999"]) == 3


@pytest.mark.asyncio
async def test_telegram_bridge_collapses_100_stranger_messages_into_two_rows():
    now = [1000.0]
    bridge = AgentTelegramBridge(
        bot_token="123:abc",
        allowed_chat_ids=["111"],
        owner_user_id="111",
        agent_id="agent_tg",
    )
    bridge._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])

    stranger_msg = types.SimpleNamespace(
        effective_chat=types.SimpleNamespace(id=999, type="private"),
        effective_user=types.SimpleNamespace(id=999),
        message=types.SimpleNamespace(text="spam", reply_text=AsyncMock()),
    )
    second_msg = types.SimpleNamespace(
        effective_chat=types.SimpleNamespace(id=888, type="private"),
        effective_user=types.SimpleNamespace(id=888),
        message=types.SimpleNamespace(text="hi", reply_text=AsyncMock()),
    )

    for i in range(100):
        now[0] = 1000.0 + i * 0.2
        if i % 2 == 0:
            await bridge._handle_message(stranger_msg, None)
        else:
            await bridge._handle_start_command(stranger_msg, None)

    await bridge._handle_message(second_msg, None)

    rows_mid = _rows()
    assert len([r for r in rows_mid if r["who"] == "tg:999"]) == 1
    assert len([r for r in rows_mid if r["who"] == "tg:888"]) == 1

    await bridge.stop()

    rows_end = _rows()
    r999 = [r for r in rows_end if r["who"] == "tg:999"]
    r888 = [r for r in rows_end if r["who"] == "tg:888"]
    assert len(r999) == 2
    assert r999[1]["meta"]["repeats"] == 99
    assert r999[1]["meta"]["actions"] == ["command_start", "message_text"]
    assert len(r888) == 1
    _assert_no_forbidden_keys(rows_end)


@pytest.mark.asyncio
async def test_discord_manager_and_coordinator_collapse_repeated_refusals():
    now = [2000.0]
    bot_user = types.SimpleNamespace(id=1)
    mgr = DiscordBotManager(
        service=types.SimpleNamespace(),
        config={"allowed_channel_ids": ["100"]},
    )
    mgr._client = types.SimpleNamespace(user=bot_user, is_closed=lambda: True)
    mgr._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    mgr.send_message = AsyncMock(return_value=True)

    spam_mention = types.SimpleNamespace(
        author=types.SimpleNamespace(id=555, name="spam", display_name="spam"),
        channel=types.SimpleNamespace(id=999),
        guild=types.SimpleNamespace(id=777),
        mentions=[bot_user],
        content="<@1> spam",
    )
    other_mention = types.SimpleNamespace(
        author=types.SimpleNamespace(id=556, name="other", display_name="other"),
        channel=types.SimpleNamespace(id=999),
        guild=types.SimpleNamespace(id=777),
        mentions=[bot_user],
        content="<@1> hi",
    )
    for i in range(100):
        now[0] = 2000.0 + i * 0.2
        await mgr._handle_incoming_message(spam_mention)
    await mgr._handle_incoming_message(other_mention)
    await mgr.stop()

    coord = DiscordCoordinator(service=types.SimpleNamespace(), discord_manager=mgr)
    coord._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    coord._check_rate_limit = lambda uid: "Rate limit exceeded"
    rate_msg = types.SimpleNamespace(
        content="<@1> ping",
        mentions=[bot_user],
        channel=types.SimpleNamespace(id=100),
        author=types.SimpleNamespace(id=888, name="spammer", display_name="spammer"),
    )
    for i in range(100):
        now[0] = 2000.0 + i * 0.2
        await coord.handle_mention(rate_msg)
    coord._get_denial_collapser().flush_all()

    rows = _rows()
    d555 = [r for r in rows if r["who"] == "discord:555"]
    d556 = [r for r in rows if r["who"] == "discord:556"]
    d888 = [r for r in rows if r["who"] == "discord:888"]
    assert len(d555) == 2 and d555[1]["meta"]["repeats"] == 99
    assert len(d556) == 1
    assert len(d888) == 2 and d888[1]["meta"]["repeats"] == 99
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_repeat_collapser_auto_flushes_on_asyncio_timer_and_bounds_max_keys():
    import asyncio

    timer_collapser = RepeatCollapser(window_seconds=0.05)
    test_log = logging.getLogger("test_repeat_timer")
    for _ in range(5):
        timer_collapser.record_and_log(
            test_log,
            who="tg:777",
            surface="telegram",
            action="message_text",
            target="chat:777",
            outcome="denied",
            reason="chat_not_allowed",
        )
    assert len([r for r in _rows() if r["who"] == "tg:777"]) == 1

    await asyncio.sleep(0.18)
    rows_777 = [r for r in _rows() if r["who"] == "tg:777"]
    assert len(rows_777) == 2
    assert rows_777[1]["meta"]["repeats"] == 4

    now = [500.0]
    bounded = RepeatCollapser(window_seconds=60.0, max_keys=2, clock=lambda: now[0])
    for _ in range(3):
        bounded.record_and_log(
            test_log,
            who="tg:k1",
            surface="telegram",
            action="message_text",
            target="chat:k1",
            outcome="denied",
            reason="chat_not_allowed",
        )
    bounded.record_and_log(
        test_log,
        who="tg:k2",
        surface="telegram",
        action="message_text",
        target="chat:k2",
        outcome="denied",
        reason="chat_not_allowed",
    )
    # Adding k3 when max_keys=2 evicts k1 and flushes its repeats=2 closing row.
    bounded.record_and_log(
        test_log,
        who="tg:k3",
        surface="telegram",
        action="message_text",
        target="chat:k3",
        outcome="denied",
        reason="chat_not_allowed",
    )
    k1_rows = [r for r in _rows() if r["who"] == "tg:k1"]
    assert len(k1_rows) == 2
    assert k1_rows[1]["meta"]["repeats"] == 2


@pytest.mark.asyncio
async def test_repeat_collapser_separates_different_outcomes_and_reasons_but_collapses_same_reason():
    now = [3000.0]
    bot_user = types.SimpleNamespace(id=1)
    mgr = DiscordBotManager(service=types.SimpleNamespace(), config={"allowed_channel_ids": ["100"]})
    mgr.send_message = AsyncMock(return_value=True)

    coord = DiscordCoordinator(service=types.SimpleNamespace(), discord_manager=mgr)
    coord._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    coord._check_conversation_ttl = lambda uid: None
    coord._get_url_whitelist = lambda: ["trusted.example.com"]
    coord._get_agent_id = lambda: None

    # 1. Blocked URL first (outcome=denied, reason=url_not_whitelisted)
    coord._check_rate_limit = lambda uid: None
    url_msg = types.SimpleNamespace(
        content="<@1> check https://evil.example.org/payload",
        mentions=[bot_user],
        channel=types.SimpleNamespace(id=100),
        author=types.SimpleNamespace(id=444, name="u444", display_name="u444"),
    )
    await coord.handle_mention(url_msg)

    # 2. Same user then trips mention_rate_limit 40 times inside the same window
    coord._check_rate_limit = lambda uid: "Rate limit exceeded"
    rate_msg = types.SimpleNamespace(
        content="<@1> ping",
        mentions=[bot_user],
        channel=types.SimpleNamespace(id=100),
        author=types.SimpleNamespace(id=444, name="u444", display_name="u444"),
    )
    for i in range(40):
        now[0] = 3001.0 + i * 0.5
        await coord.handle_mention(rate_msg)

    mid_rows = [
        r
        for r in _rows()
        if r["who"] == "discord:444" and r["outcome"] in ("denied", "rate_limited")
    ]
    assert [(r["action"], r["outcome"], r["reason"]) for r in mid_rows] == [
        ("url_whitelist", "denied", "url_not_whitelisted"),
        ("mention_rate_limit", "rate_limited", "rate_limit_exceeded"),
    ]

    now[0] = 3065.0
    coord._get_denial_collapser().flush_expired()

    end_rows = [r for r in _rows() if r["who"] == "discord:444"]
    url_rows = [r for r in end_rows if r["action"] == "url_whitelist"]
    rate_rows = [r for r in end_rows if r["action"] == "mention_rate_limit"]
    assert len(url_rows) == 1
    assert len(rate_rows) == 2
    assert rate_rows[1]["outcome"] == "rate_limited"
    assert rate_rows[1]["reason"] == "rate_limit_exceeded"
    assert rate_rows[1]["meta"]["repeats"] == 39

    # Neighboring case: same sender + outcome + reason across different actions still collapses.
    bridge = AgentTelegramBridge(bot_token="123:abc", allowed_chat_ids=["111"], owner_user_id="111")
    bridge._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    msg = types.SimpleNamespace(
        effective_chat=types.SimpleNamespace(id=700, type="private"),
        effective_user=types.SimpleNamespace(id=700),
        message=types.SimpleNamespace(text="spam", reply_text=AsyncMock()),
    )
    await bridge._handle_start_command(msg, None)
    await bridge._handle_message(msg, None)
    now[0] = 3130.0
    bridge._get_denial_collapser().flush_expired()

    tg700 = [r for r in _rows() if r["who"] == "tg:700"]
    assert len(tg700) == 2
    assert tg700[1]["outcome"] == "denied"
    assert tg700[1]["reason"] == "chat_not_allowed"
    assert tg700[1]["meta"]["repeats"] == 1
    assert tg700[1]["meta"]["actions"] == ["command_start", "message_text"]


@pytest.mark.asyncio
async def test_discord_service_stop_flushes_coordinator_denial_collapser():
    from dpc_client_core.discord_service import DiscordService

    now = [4000.0]
    bot_user = types.SimpleNamespace(id=1)
    svc = DiscordService(types.SimpleNamespace(), types.SimpleNamespace())
    mgr = DiscordBotManager(service=svc._core, config={"allowed_channel_ids": ["100"]})
    mgr._client = types.SimpleNamespace(user=bot_user, is_closed=lambda: True)
    mgr.send_message = AsyncMock(return_value=True)
    coord = DiscordCoordinator(service=svc._core, discord_manager=mgr)
    coord._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    coord._check_rate_limit = lambda uid: "Rate limit exceeded"
    svc.discord_manager = mgr
    svc.coordinator = coord

    rate_msg = types.SimpleNamespace(
        content="<@1> ping",
        mentions=[bot_user],
        channel=types.SimpleNamespace(id=100),
        author=types.SimpleNamespace(id=701, name="u701", display_name="u701"),
    )
    for i in range(10):
        now[0] = 4000.0 + i * 0.5
        await coord.handle_mention(rate_msg)

    assert len([r for r in _rows() if r["who"] == "discord:701"]) == 1

    await svc.stop()

    rows_after_stop = [r for r in _rows() if r["who"] == "discord:701"]
    assert len(rows_after_stop) == 2
    assert rows_after_stop[1]["outcome"] == "rate_limited"
    assert rows_after_stop[1]["reason"] == "rate_limit_exceeded"
    assert rows_after_stop[1]["meta"]["repeats"] == 9
    _assert_no_forbidden_keys(rows_after_stop)
