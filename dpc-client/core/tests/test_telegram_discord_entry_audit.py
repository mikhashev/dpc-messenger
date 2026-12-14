"""Tests for Telegram and Discord entry-point audit trail and open-allowlist warning."""

from __future__ import annotations

import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.action_ledger import FORBIDDEN_CONTENT_KEYS, ActionLedger, RepeatCollapser
from dpc_client_core.coordinators.discord_coordinator import DiscordCoordinator
from dpc_client_core.coordinators.telegram_coordinator import TelegramBridge
from dpc_client_core.managers.agent_telegram_bridge import AgentTelegramBridge
from dpc_client_core.managers.discord_manager import DiscordBotManager
from dpc_client_core.managers.telegram_manager import TelegramBotManager
from dpc_client_core.telegram_service import TelegramService


@pytest.fixture(autouse=True)
def _isolated_dpc_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    # Owner Telegram handlers import `InlineKeyboardButton` / `Bot` from `telegram` lazily
    # on some branches; ensure no real network calls happen and `telegram` stub exists if needed.
    if "telegram" not in sys.modules:
        fake_tg = types.ModuleType("telegram")
        fake_tg.Bot = object
        fake_tg.InlineKeyboardButton = lambda *a, **k: SimpleNamespace(text=a, kwargs=k)
        fake_tg.InlineKeyboardMarkup = lambda rows: rows
        monkeypatch.setitem(sys.modules, "telegram", fake_tg)
    yield tmp_path


def _rows() -> list[dict]:
    return list(ActionLedger().rows())


def _assert_no_forbidden_keys(rows: list[dict]) -> None:
    for row in rows:
        meta = row.get("meta")
        if isinstance(meta, dict):
            assert not (set(meta.keys()) & FORBIDDEN_CONTENT_KEYS), row


def _tg_msg_update(chat_id: int, user_id: int, text: str = "hello", username: str = "mike_tg"):
    user_obj = SimpleNamespace(
        id=user_id,
        username=username,
        first_name=f"User {user_id}",
        full_name=f"User {user_id}",
    )
    return SimpleNamespace(
        update_id=1001,
        effective_chat=SimpleNamespace(id=chat_id, type="private"),
        effective_user=user_obj,
        message=SimpleNamespace(
            message_id=501,
            chat_id=chat_id,
            text=text,
            caption=None,
            date=datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc),
            from_user=user_obj,
            reply_text=AsyncMock(),
        ),
    )


@pytest.mark.asyncio
async def test_agent_telegram_bridge_records_all_allowed_commands_and_error_neighbors(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.INFO)
    service = SimpleNamespace(
        propose_new_session=AsyncMock(
            side_effect=[
                {"status": "success"},
                {"status": "error", "message": "busy"},
            ]
        ),
        end_conversation_session=AsyncMock(
            side_effect=[
                {"status": "success", "proposal_id": "prop-1"},
                RuntimeError("boom"),
            ]
        ),
        toggle_sleep=AsyncMock(return_value={"status": "sleeping"}),
        consensus_manager=SimpleNamespace(sessions={}),
    )
    bridge = AgentTelegramBridge(
        bot_token="123:abc",
        allowed_chat_ids=["111"],
        owner_user_id="111",
        agent_id="agent_tg",
    )
    bridge._agent_manager = SimpleNamespace(
        service=service,
        agent_id="agent_tg",
        get_status=lambda: {"initialized": True, "agent": {"queue_enabled": True}},
        has_active_loop=lambda cid: False,
    )

    upd = _tg_msg_update(111, 429727247, text="/cmd", username="mike_owner")
    await bridge._handle_start_command(upd, None)
    await bridge._handle_help_command(upd, None)
    await bridge._handle_status_command(upd, None)
    await bridge._handle_newsession_command(upd, None)
    await bridge._handle_newsession_command(upd, None)  # error neighbor
    await bridge._handle_stop_command(upd, None)
    await bridge._handle_extract_knowledge_command(upd, None)
    await bridge._handle_extract_knowledge_command(upd, None)  # exception neighbor
    await bridge._handle_sleep_command(upd, None)
    bridge._agent_manager = None
    await bridge._handle_sleep_command(upd, None)  # missing service error neighbor

    assert "user 429727247 in chat 111" in caplog.text

    rows = _rows()
    assert [(r["action"], r["outcome"]) for r in rows] == [
        ("command_start", "ok"),
        ("command_help", "ok"),
        ("command_status", "ok"),
        ("command_newsession", "ok"),
        ("command_newsession", "error"),
        ("command_stop", "ok"),
        ("command_extract_knowledge", "ok"),
        ("command_extract_knowledge", "error"),
        ("command_sleep", "ok"),
        ("command_sleep", "error"),
    ]
    assert all(r["who"] == "tg:429727247" for r in rows)
    assert all(r["target"] == "chat:111" for r in rows)
    assert all(r["agent_id"] == "agent_tg" for r in rows)
    assert all(r["surface"] == "telegram" for r in rows)
    assert all((r.get("meta") or {}).get("username") == "mike_owner" for r in rows)
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_agent_telegram_bridge_records_callbacks_and_messages(tmp_path: Path):
    service = SimpleNamespace(
        vote_knowledge_commit=AsyncMock(return_value={"status": "success"}),
        resolve_shell_approval=AsyncMock(
            side_effect=[{"status": "ok"}, {"status": "expired", "message": "closed"}]
        ),
        resolve_schedule_approval=AsyncMock(return_value={"status": "ok"}),
        p2p_manager=SimpleNamespace(node_id="dpc-node-local"),
        _check_agent_cc_mention=AsyncMock(),
    )
    monitor = SimpleNamespace(add_message=lambda **k: None, save_history=lambda: None)
    bridge = AgentTelegramBridge(
        bot_token="123:abc",
        allowed_chat_ids=["111"],
        owner_user_id="111",
        agent_id="agent_tg",
    )
    bridge._agent_manager = SimpleNamespace(
        service=service,
        agent_id="agent_tg",
        _get_or_create_agent_monitor=lambda cid: monitor,
    )
    bridge._message_handler = AsyncMock()
    bridge._show_chat_action = AsyncMock()
    bridge._run_bursts = AsyncMock()

    def _cb(data: str):
        return SimpleNamespace(
            callback_query=SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=111, username="mike_owner"),
                message=SimpleNamespace(chat=SimpleNamespace(id=111, type="private")),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
        )

    await bridge._handle_vote_callback(_cb("vote:prop-9:approve"), None)
    await bridge._handle_vote_callback(_cb("vote:bad"), None)
    await bridge._handle_shell_callback(_cb("shell:req-1:reject"), None)
    await bridge._handle_shell_callback(_cb("shell:req-2:approve"), None)
    await bridge._handle_shell_callback(_cb("shell:bad"), None)
    await bridge._handle_schedule_callback(_cb("schedule:sch-1:approve"), None)
    await bridge._handle_schedule_callback(_cb("schedule:bad"), None)

    await bridge._handle_message(_tg_msg_update(111, 111, text="@CC check this"), None)
    await bridge._handle_message(_tg_msg_update(111, 111, text="normal turn message"), None)

    voice_upd = _tg_msg_update(111, 111)
    voice_upd.message.voice = SimpleNamespace(duration=4, file_size=2048, file_id="vf1")
    bridge._transcribe_voice = AsyncMock(side_effect=["voice text", None])
    await bridge._handle_voice_message(voice_upd, None)
    await bridge._handle_voice_message(voice_upd, None)

    photo_upd = _tg_msg_update(111, 111)
    photo_upd.message.caption = "look at this"
    photo_upd.message.photo = [SimpleNamespace(file_id="pf1")]
    bridge._bot = SimpleNamespace(
        get_file=AsyncMock(
            return_value=SimpleNamespace(download_as_bytearray=AsyncMock(return_value=b"IMG"))
        )
    )
    bridge._keep_incoming_photo = lambda cid, raw, mid: {"path": str(tmp_path / "p.jpg")}
    await bridge._handle_photo_message(photo_upd, None)
    bridge._message_handler = None
    await bridge._handle_photo_message(photo_upd, None)

    rows = _rows()
    assert [(r["action"], r["outcome"]) for r in rows] == [
        ("callback_vote", "ok"),
        ("callback_vote", "error"),
        ("callback_shell", "rejected"),
        ("callback_shell", "expired"),
        ("callback_shell", "error"),
        ("callback_schedule", "approved"),
        ("callback_schedule", "error"),
        ("message_text", "ok"),
        ("message_text", "ok"),
        ("message_voice", "ok"),
        ("message_voice", "error"),
        ("message_photo", "ok"),
        ("message_photo", "error"),
    ]
    assert rows[0]["correlation_id"] == "prop-9"
    assert rows[7]["meta"]["cc_only"] is True
    assert rows[8]["meta"]["chars"] == len("normal turn message")
    assert rows[11]["meta"]["has_caption"] is True
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_owner_telegram_bridge_records_unauthorized_and_allowed_messages(
    tmp_path: Path,
):
    now = [500.0]
    conv_monitor = SimpleNamespace(on_message=AsyncMock())
    service = SimpleNamespace(
        conversation_monitors={"telegram-111": conv_monitor},
        settings=SimpleNamespace(
            get=lambda *a, **k: "",
            set=lambda *a, **k: None,
            get_telegram_owner_contact=lambda: "",
            get_telegram_access_denied_message=lambda: "",
            set_telegram_last_update_id=lambda cid, uid: None,
        ),
        llm_manager=SimpleNamespace(providers={}, voice_provider=None),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
        instruction_set=SimpleNamespace(default="default"),
        send_ai_query=AsyncMock(),
    )
    tg_mgr = TelegramBotManager(service, {"allowed_chat_ids": ["111"]})
    tg_mgr._running = True
    tg_mgr.application = SimpleNamespace(
        bot=SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(
                    download_to_drive=AsyncMock(
                        side_effect=lambda p, **k: Path(p).write_bytes(b"data")
                    )
                )
            )
        )
    )
    bridge = TelegramBridge(service, tg_mgr)
    bridge._denial_collapser = RepeatCollapser(window_seconds=60.0, clock=lambda: now[0])
    bridge._transcribe_voice_and_notify = AsyncMock(return_value=("hello voice", "whisper"))

    # Unauthorized calls across all 5 handlers keep from_user.id and username
    unauth = _tg_msg_update(999, 77001, text="secret text", username="stranger_tg")
    unauth.message.voice = SimpleNamespace(duration=3, file_size=512, file_id="vf")
    unauth.message.photo = [SimpleNamespace(file_id="pf", file_size=100)]
    unauth.message.document = SimpleNamespace(file_id="df", file_name="a.txt", mime_type="text/plain", file_size=10)
    unauth.message.video = SimpleNamespace(file_id="vid", file_name="v.mp4", mime_type="video/mp4", file_size=20, duration=2)

    await bridge.handle_text_message(unauth, None)
    await bridge.handle_voice_message(unauth, None)
    await bridge.handle_photo_message(unauth, None)
    await bridge.handle_document_message(unauth, None)
    await bridge.handle_video_message(unauth, None)

    tg_svc = TelegramService.__new__(TelegramService)
    tg_svc.telegram_manager = None
    tg_svc.telegram_bridge = bridge
    await tg_svc.stop()

    # Allowed calls across all 5 handlers
    ok_upd = _tg_msg_update(111, 4201, text="allowed hello", username="mike_owner")
    ok_upd.message.voice = SimpleNamespace(duration=2, file_size=256, file_id="vf2")
    ok_upd.message.photo = [SimpleNamespace(file_id="pf2", file_size=333)]
    ok_upd.message.document = SimpleNamespace(file_id="df2", file_name="doc.txt", mime_type="text/plain", file_size=44)
    ok_upd.message.video = SimpleNamespace(file_id="vid2", file_name="clip.mp4", mime_type="video/mp4", file_size=55, duration=3)
    await bridge.handle_text_message(ok_upd, None)
    await bridge.handle_voice_message(ok_upd, None)
    await bridge.handle_photo_message(ok_upd, None)
    await bridge.handle_document_message(ok_upd, None)
    await bridge.handle_video_message(ok_upd, None)

    rows = _rows()
    denied_rows = [r for r in rows if r["who"] == "tg:77001"]
    assert denied_rows[0]["action"] == "owner_message_text"
    assert denied_rows[0]["outcome"] == "denied"
    assert denied_rows[0]["reason"] == "chat_not_allowed"
    assert denied_rows[0]["meta"]["username"] == "stranger_tg"
    assert denied_rows[1]["meta"]["repeats"] == 4
    assert len(denied_rows[1]["meta"]["actions"]) == 5

    allowed_rows = [r for r in rows if r["who"] == "tg:4201"]
    assert [r["action"] for r in allowed_rows] == [
        "owner_message_text",
        "owner_message_voice",
        "owner_message_photo",
        "owner_message_document",
        "owner_message_video",
    ]
    assert all(r["outcome"] == "ok" for r in allowed_rows)
    assert all(r["target"] == "chat:111" for r in allowed_rows)
    assert all(r["meta"]["username"] == "mike_owner" for r in allowed_rows)

    # Neighbor: voice download failure after retries must still write owner_message_voice error row
    bridge._fetch_voice_with_retry = AsyncMock(return_value=None)
    await bridge.handle_voice_message(ok_upd, None)
    failed_voice = [
        r for r in _rows()
        if r["action"] == "owner_message_voice" and r["outcome"] == "error"
    ]
    assert len(failed_voice) == 1
    assert failed_voice[0]["who"] == "tg:4201"
    assert failed_voice[0]["target"] == "chat:111"
    assert failed_voice[0]["reason"] == "download_failed"
    _assert_no_forbidden_keys(_rows())


@pytest.mark.asyncio
async def test_telegram_manager_send_methods_audit_allow_and_refusal(tmp_path: Path):
    mgr = TelegramBotManager(SimpleNamespace(), {"allowed_chat_ids": ["111"]})
    mgr._running = True
    f = tmp_path / "sample.bin"
    f.write_bytes(b"abc")

    assert await mgr.send_message("999", "blocked") is False
    assert await mgr.send_message("111", "allowed") is True
    assert await mgr.send_voice("999", f) is False
    assert await mgr.send_voice("111", f, duration=2) is True
    assert await mgr.send_photo("999", f) is False
    assert await mgr.send_photo("111", f) is True
    assert await mgr.send_document("999", f) is False
    assert await mgr.send_document("111", f) is True

    mgr._outgoing_queue = SimpleNamespace(put=AsyncMock(side_effect=RuntimeError("queue down")))
    assert await mgr.send_message("111", "boom") is False

    rows = _rows()
    assert [(r["action"], r["target"], r["outcome"]) for r in rows] == [
        ("send_message", "chat:999", "denied"),
        ("send_voice", "chat:999", "denied"),
        ("send_photo", "chat:999", "denied"),
        ("send_document", "chat:999", "denied"),
        ("send_message", "chat:111", "error"),
    ]
    assert rows[4]["reason"] == "RuntimeError"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_discord_open_allowlist_warning_outgoing_and_mention_reply(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.WARNING)
    bot_user = SimpleNamespace(id=1)

    # Empty allowed_channel_ids logs allowlist_open once loudly
    open_mgr = DiscordBotManager(
        service=SimpleNamespace(),
        config={"allowed_channel_ids": [], "guild_id": "g-open"},
    )
    open_mgr._client = SimpleNamespace(user=bot_user, is_closed=lambda: True)
    open_mgr._on_message_callback = AsyncMock()
    incoming = SimpleNamespace(
        author=SimpleNamespace(id=200, name="u", display_name="U"),
        channel=SimpleNamespace(id=300),
        guild=SimpleNamespace(id="g-open"),
        mentions=[],
        content="hi",
    )
    await open_mgr._handle_incoming_message(incoming)
    await open_mgr._handle_incoming_message(incoming)

    open_rows = [r for r in _rows() if r["action"] == "allowlist_open"]
    assert len(open_rows) == 1
    assert open_rows[0]["surface"] == "discord"
    assert open_rows[0]["reason"] == "allowed_channel_ids_empty"
    assert "allowed_channel_ids_empty" in caplog.text

    # Neighbor: configured allowlist does NOT write allowlist_open
    closed_mgr = DiscordBotManager(
        service=SimpleNamespace(),
        config={"allowed_channel_ids": ["100"]},
    )
    closed_mgr._running = True
    fake_channel = SimpleNamespace(send=AsyncMock())
    closed_mgr._client = SimpleNamespace(
        user=bot_user,
        is_closed=lambda: False,
        get_channel=lambda cid: fake_channel if cid == 100 else None,
        fetch_channel=AsyncMock(return_value=None),
    )
    assert await closed_mgr.send_message("100", "hello discord") is True
    assert await closed_mgr.send_message("999", "missing channel") is False

    thread_msg = SimpleNamespace(
        channel=SimpleNamespace(id=100),
        create_thread=AsyncMock(return_value=SimpleNamespace(send=AsyncMock())),
    )
    assert await closed_mgr.create_thread_and_reply(thread_msg, "thread text") is True
    failing_thread_msg = SimpleNamespace(
        channel=SimpleNamespace(id=100),
        create_thread=AsyncMock(side_effect=RuntimeError("thread err")),
    )
    assert await closed_mgr.create_thread_and_reply(failing_thread_msg, "thread fail") is False
    assert len([r for r in _rows() if r["action"] == "allowlist_open"]) == 1

    # Mention reply allowed + error neighbor
    agent_mgr = SimpleNamespace(
        _agent_display_name="Bot",
        process_message=AsyncMock(return_value="reply text"),
    )
    fake_provider = SimpleNamespace(_managers={"agent_dc": agent_mgr})
    coord = DiscordCoordinator(service=SimpleNamespace(settings=None), discord_manager=closed_mgr)
    coord._check_conversation_ttl = lambda uid: None
    coord._get_rate_config = lambda: {"per_user_max": 10, "per_user_window": 60, "global_max": 60, "global_window": 3600, "delay": 0}
    coord._get_agent_provider = lambda: fake_provider
    coord._get_agent_id = lambda: "agent_dc"
    coord._echo_response_to_mirror = AsyncMock()
    coord._trim_conversation = lambda uid: None

    mention = SimpleNamespace(
        content="<@1> hello agent",
        mentions=[bot_user],
        channel=SimpleNamespace(id=100),
        author=SimpleNamespace(id=777, name="mikedc", display_name="MikeDC"),
    )
    await coord.handle_mention(mention)

    coord._get_agent_id = lambda: None
    await coord.handle_mention(mention)  # error neighbor

    rows = _rows()
    dc_actions = [(r["action"], r["who"], r["target"], r["outcome"]) for r in rows]
    assert not any(
        a in ("send_message", "create_thread_and_reply") and out == "ok"
        for a, _, _, out in dc_actions
    )
    assert ("send_message", "system", "channel:999", "error") in dc_actions
    assert ("create_thread_and_reply", "system", "channel:100", "error") in dc_actions
    assert ("mention_reply", "discord:777", "channel:100", "ok") in dc_actions
    assert ("mention_reply", "discord:777", "channel:100", "error") in dc_actions
    _assert_no_forbidden_keys(rows)
