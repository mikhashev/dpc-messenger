"""An agent whose node stopped mid-sleep could never be sent to sleep from its own chat again.

`sleep_state.json` stayed at "sleeping"; `run_sleep` resets such a file once it is older than the
sleep's own limit, but `toggle_sleep` refused on the file alone and never got there. The agents
list also says which chats an agent sleeps for, as a page opened mid-sleep hears no event of it.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from dpc_client_core.dpc_agent import sleep_pipeline
from dpc_client_core.dpc_agent.sleep_pipeline import SLEEP_TIMEOUT_MINUTES, left_asleep, sleeping_for

from tests.test_sleep_does_not_start_while_the_agent_has_a_turn import AGENT, _let_background_finish, _make_service


def _state(tmp_path, **state):
    folder = tmp_path / ".dpc" / "conversations" / AGENT
    folder.mkdir(parents=True, exist_ok=True)
    (folder / sleep_pipeline.SLEEP_STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
    return folder


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [_ago(SLEEP_TIMEOUT_MINUTES + 5), None, "yesterday"])
async def test_a_stale_state_lets_the_agent_sleep(tmp_path, monkeypatch, started):
    svc, run_sleep = _make_service(tmp_path, monkeypatch)
    _state(tmp_path, status="sleeping", started_at=started)

    result = await svc.toggle_sleep(AGENT)
    await _let_background_finish()

    assert result["status"] == "sleeping"
    run_sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_fresh_one_and_a_sleep_under_way_still_refuse(tmp_path, monkeypatch):
    svc, run_sleep = _make_service(tmp_path, monkeypatch)
    _state(tmp_path, status="sleeping", started_at=_ago(1))
    assert (await svc.toggle_sleep(AGENT))["status"] == "already_sleeping"

    # under way for a group, however long ago it began
    _state(tmp_path, status="sleeping", started_at=_ago(SLEEP_TIMEOUT_MINUTES + 5))
    monkeypatch.setattr(sleep_pipeline, "_PENDING_SLEEPS", {(AGENT, "group-1")})
    assert (await svc.toggle_sleep(AGENT))["status"] == "already_sleeping"
    run_sleep.assert_not_called()


def test_an_awake_agent_was_not_left_asleep(tmp_path):
    assert left_asleep(_state(tmp_path, status="awake", started_at=_ago(1)), AGENT) is False
    assert left_asleep(tmp_path / "nothing-here", AGENT) is False
    # a time with no zone is UTC
    naive = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    assert left_asleep(_state(tmp_path, status="sleeping", started_at=naive), AGENT) is True


def test_the_chats_an_agent_sleeps_for(monkeypatch):
    monkeypatch.setattr(sleep_pipeline, "_PENDING_SLEEPS",
                        {(AGENT, "group-2"), (AGENT, ""), ("agent_other_1", "group-1")})
    assert sleeping_for(AGENT) == sorted([AGENT, "group-2"])
    assert sleeping_for("agent_nobody_1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, said", [
    ({"status": "error", "error": "ValueError: x", "reason": "the model answered nothing"}, "the model answered nothing"),
    ({"status": "error", "error": "ValueError: x"}, "ValueError: x"),
    ({"status": "no_new_sessions", "reason": "not a failure"}, None),
])
async def test_a_sleep_that_failed_in_its_own_chat_says_why(tmp_path, monkeypatch, answer, said):
    """In a group the agent posts the reason; here the event is all there is."""
    svc, run_sleep = _make_service(tmp_path, monkeypatch)
    run_sleep.return_value = answer

    await svc.toggle_sleep(AGENT)
    await _let_background_finish()

    name, payload = svc.local_api.events[-1]
    assert name == "sleep_state_changed" and payload["status"] == "awake"
    assert payload.get("error") == said


@pytest.mark.asyncio
@pytest.mark.parametrize("config, shown", [({"name": "Ark"}, "Ark"), ({}, AGENT)])
async def test_the_brief_in_its_own_chat_is_signed_by_name(tmp_path, monkeypatch, config, shown):
    """Signed by the id, it renamed the agent in every client that shows the sender of the last message."""
    svc, run_sleep = _make_service(tmp_path, monkeypatch)
    (tmp_path / ".dpc" / "agents" / AGENT / "config.json").write_text(json.dumps(config), encoding="utf-8")
    run_sleep.return_value = {"status": "completed", "morning_brief": {"summary": "Tests were run."}}
    manager = MagicMock()
    provider = MagicMock(get_manager=MagicMock(return_value=manager))
    svc.llm_manager = MagicMock(providers={"dpc_agent": provider})

    await svc.toggle_sleep(AGENT)
    await _let_background_finish()

    said = manager._get_or_create_agent_monitor.return_value.add_message.call_args
    assert said.kwargs["sender_name"] == shown
    assert said.kwargs["sender_node_id"] == AGENT
