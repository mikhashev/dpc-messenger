"""Prevent agents from copying and reposting `⚠️ Stopped by` notices from history."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core.coordinators.discord_coordinator import DiscordCoordinator
from dpc_client_core.dpc_agent.context import (
    COPIED_STOP_NOTICE_FALLBACK,
    STOPPED_TEXT_OPENING,
    USER_KILLED_MARK,
    USER_STOPPED_MARK,
    history_body,
)
from dpc_client_core.dpc_agent.loop import run_llm_loop
from dpc_client_core.service import CoreService
from tests.test_a_stop_ends_with_a_summary_and_a_kill_reaches_the_running_tool import (
    _Llm,
    _Tools,
    _says,
)
from tests.test_a_stop_says_what_happens_next_in_the_panel_and_the_replay import (  # noqa: F401
    GROUP,
    _Service,
    author,
)

KILLED_NOTICE = (
    "⚠️ Stopped by Mike Windows 11: killed mid-call in round 1 "
    "(the model's answer was not waited for)."
)


def _rec(idx: int, role: str, content: str, **extra):
    return {
        "id": f"m{idx}",
        "role": role,
        "content": content,
        "msg_index": idx,
        "timestamp": f"2026-12-06T04:19:0{idx}Z",
        "sender_name": "Ark" if role == "assistant" else "Mike",
        **extra,
    }


def test_killed_and_stopped_history_records_replay_mark_without_stopped_by_notice():
    # Direct turn records (carry explicit turn_end)
    assert history_body(_rec(1, "assistant", KILLED_NOTICE, turn_end="killed")) == USER_KILLED_MARK
    assert history_body(_rec(2, "assistant", "⚠️ Stopped by user after 3 rounds.", turn_end="stopped")) == USER_STOPPED_MARK

    # Group history records carry no `turn_end`, only sender_type/role and text
    group_killed = _rec(3, "assistant", KILLED_NOTICE, sender_type="agent")
    assert history_body(group_killed) == USER_KILLED_MARK
    assert STOPPED_TEXT_OPENING not in history_body(group_killed)

    group_stopped_no_sum = _rec(4, "assistant", "⚠️ Stopped by Mike after 2 rounds.", sender_type="agent")
    assert history_body(group_stopped_no_sum) == USER_STOPPED_MARK
    assert STOPPED_TEXT_OPENING not in history_body(group_stopped_no_sum)

    group_stopped_summary = _rec(
        5,
        "assistant",
        "⚠️ Stopped by Mike — summary of where it stopped:\n\nChecked three files.",
        sender_type="agent",
    )
    assert history_body(group_stopped_summary) == f"{USER_STOPPED_MARK}\nChecked three files."
    assert STOPPED_TEXT_OPENING not in history_body(group_stopped_summary)

    # Human quoting the string is left untouched
    assert history_body(_rec(6, "user", KILLED_NOTICE)) == KILLED_NOTICE


@pytest.mark.asyncio
async def test_ordinary_turn_after_two_killed_turns_never_returns_copied_stop_notice(tmp_path, monkeypatch):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _n: {})
    messages = [
        {"role": "user", "content": "first ask"},
        {"role": "assistant", "content": history_body(_rec(1, "assistant", KILLED_NOTICE, turn_end="killed"))},
        {"role": "user", "content": "second ask"},
        {"role": "assistant", "content": history_body(_rec(2, "assistant", KILLED_NOTICE, turn_end="killed"))},
        {"role": "user", "content": "third ask"},
    ]
    assert all(STOPPED_TEXT_OPENING not in m["content"] for m in messages)

    # Even if the model still generates the copied notice (with leading markers), it is blocked.
    llm = _Llm(_says(f"[#127 | 04:45:55 | Ark]\n{USER_KILLED_MARK}\n{KILLED_NOTICE}"))
    text, _usage, trace = await run_llm_loop(
        messages=messages,
        tools=_Tools(),
        llm=llm,
        agent_root=tmp_path / "agent_001",
        emit_progress=lambda *a, **kw: None,
        task_id="t-copy",
        conversation_id=GROUP,
    )
    assert not text.lstrip().startswith(STOPPED_TEXT_OPENING)
    assert text == COPIED_STOP_NOTICE_FALLBACK
    assert trace["turn_end"] == "guard"


@pytest.mark.asyncio
async def test_send_group_agent_message_suppresses_copied_stop_notice_but_allows_real_stop(
    author, monkeypatch
):
    node_id, signer = author
    service = _Service(node_id, signer, monkeypatch)

    # Ordinary turn mimicking a stop notice is blocked from posting as "⚠️ Stopped by..."
    await CoreService.send_group_agent_message(service, GROUP, "Ark", KILLED_NOTICE, turn_end=None)
    ordinary = service.monitor.get_message_history()[-1]["content"]
    assert not ordinary.lstrip().startswith(STOPPED_TEXT_OPENING)
    assert ordinary == COPIED_STOP_NOTICE_FALLBACK

    # Neighbor: real stopped/killed turn still posts with "⚠️ Stopped by <who>..."
    await CoreService.send_group_agent_message(
        service,
        GROUP,
        "Ark",
        "⚠️ Stopped by user after 1 rounds.",
        turn_end="killed",
        stopped_by="Mike Windows 11",
    )
    real_kill = service.monitor.get_message_history()[-1]["content"]
    assert real_kill.startswith("⚠️ Stopped by Mike Windows 11 after 1 rounds.")


def test_stopped_notice_tail_and_killed_attachment_markers_are_preserved():
    guard_tail = (
        "⚠️ Stopped by user while the final answer was being written.\n\n"
        "Guard reason: tool budget reached"
    )
    replayed_guard = history_body(_rec(7, "assistant", guard_tail, turn_end="stopped"))
    assert replayed_guard == f"{USER_STOPPED_MARK}\nGuard reason: tool budget reached"
    assert STOPPED_TEXT_OPENING not in replayed_guard

    no_summary_tail = "⚠️ Stopped by user after 3 rounds.\n\nNo summary: the model's answer was empty."
    replayed_tail = history_body(_rec(8, "assistant", no_summary_tail, turn_end="stopped"))
    assert replayed_tail == f"{USER_STOPPED_MARK}\nNo summary: the model's answer was empty."
    assert STOPPED_TEXT_OPENING not in replayed_tail

    killed_with_image = _rec(
        9,
        "assistant",
        KILLED_NOTICE,
        turn_end="killed",
        attachments=[{"type": "image", "filename": "shot.png", "file_path": ""}],
    )
    replayed_img = history_body(killed_with_image)
    assert replayed_img.startswith(USER_KILLED_MARK)
    assert "[image: shot.png;" in replayed_img
    assert STOPPED_TEXT_OPENING not in replayed_img


@pytest.mark.asyncio
async def test_discord_mirror_forwards_real_stop_turn_end(author, monkeypatch):
    node_id, signer = author
    service = _Service(node_id, signer, monkeypatch)
    service.settings = MagicMock()
    service.settings.get = lambda s, k, fallback=None: GROUP if (s, k) == ("discord", "mirror_group_id") else fallback
    service.send_group_agent_message = lambda *a, **kw: CoreService.send_group_agent_message(service, *a, **kw)

    last_agent = SimpleNamespace(_last_trace={"turn_end": "stopped"})
    manager = SimpleNamespace(
        _agent_display_name="Ark",
        _last_used_agent=last_agent,
        process_message=AsyncMock(return_value="⚠️ Stopped by user after 2 rounds."),
    )
    provider = SimpleNamespace(_managers={"agent_001": manager}, _ensure_manager=AsyncMock())
    coord = object.__new__(DiscordCoordinator)
    coord.service = service
    coord.discord_manager = SimpleNamespace(send_message=AsyncMock())
    coord._check_rate_limit = lambda _uid: None
    coord._check_conversation_ttl = lambda _uid: None
    coord._filter_urls = lambda text: (text, [])
    coord._get_agent_id = lambda: "agent_001"
    coord._get_agent_provider = lambda: provider
    coord.get_user_conversation_id = lambda uid: f"discord-{uid}"
    coord.link = MagicMock()
    coord.get_conversation_id = lambda _cid: None
    coord._trim_conversation = lambda _uid: None
    coord._get_rate_config = lambda: {"delay": 0}
    coord._sanitize_output = lambda text: text

    discord_msg = SimpleNamespace(
        content="check build",
        mentions=[],
        channel=SimpleNamespace(id="ch-1"),
        author=SimpleNamespace(id="u-1", display_name="Mike", name="mike"),
    )
    await coord.handle_mention(discord_msg)

    mirrored = service.monitor.get_message_history()[-1]["content"]
    assert mirrored.startswith(STOPPED_TEXT_OPENING)
    assert mirrored != COPIED_STOP_NOTICE_FALLBACK
