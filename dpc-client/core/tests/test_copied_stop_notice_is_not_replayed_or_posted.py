"""Prevent agents from copying and reposting `⚠️ Stopped by` notices from history."""

from __future__ import annotations

import pytest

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
