"""One agent's sleep for a second group waits for the first, instead of being dropped.

2026-12-08: Sleep in DPC Project (Ark, Warren, Johnny, Forge), then Sleep in Neon
Margolus Lab (Ark, Johnny) 25 s later. The second group's runs answered
already_sleeping, because the "sleeping" state is one file per agent; nothing was
posted, the interface was told "awake", and the second group's old briefs had
already been deleted. Mike's call the same day: queue it. A second press in the
same group stays a duplicate.

The pipeline body is faked here (`_run_one_sleep`); what is under test is the
admission and the order around it, and the service's handling of a duplicate.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.dpc_agent import sleep_pipeline
from dpc_client_core.dpc_agent.sleep_pipeline import run_sleep, sleep_pending

AGENT = "agent_001"
OTHER = "agent_johnny"
G1 = "group-aaa"
G2 = "group-bbb"


@pytest.fixture(autouse=True)
def _fresh_queue():
    sleep_pipeline._SLEEP_PIPELINE_LOCK = asyncio.Lock()
    sleep_pipeline._PENDING_SLEEPS.clear()
    sleep_pipeline._AGENT_SLEEP_LOCKS.clear()
    yield
    sleep_pipeline._PENDING_SLEEPS.clear()
    sleep_pipeline._AGENT_SLEEP_LOCKS.clear()


class _Body:
    """Stands in for one pipeline run: holds until released, then writes awake as the real one does."""

    def __init__(self):
        self.started: list = []
        self.gates: dict = {}

    def gate(self, agent, group):
        return self.gates.setdefault((agent, group or ""), asyncio.Event())

    async def __call__(self, conversation_dir, llm_manager, agent_id="", group_id=None, **kwargs):
        self.started.append((agent_id, group_id or ""))
        await self.gate(agent_id, group_id).wait()
        sleep_pipeline._write_sleep_state(conversation_dir, {"status": "awake"})
        return {"status": "completed", "group": group_id}


def _dir(tmp_path: Path, agent: str = AGENT) -> Path:
    conv = tmp_path / agent
    conv.mkdir(parents=True, exist_ok=True)
    return conv


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_second_group_waits_for_the_first_and_then_runs(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)
    conv = _dir(tmp_path)

    first = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G1))
    await _settle()
    second = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G2))
    await _settle()

    assert body.started == [(AGENT, G1)], "the second group must not start beside the first"
    assert not second.done(), "the second group must wait, not answer already_sleeping"
    assert sleep_pending(AGENT, G1) and sleep_pending(AGENT, G2)

    body.gate(AGENT, G1).set()
    assert (await first)["group"] == G1
    await _settle()
    assert body.started == [(AGENT, G1), (AGENT, G2)]
    # The first run wrote awake on its way out; the agent is still asleep for G2.
    assert sleep_pipeline._read_sleep_state(conv)["status"] == "sleeping"

    body.gate(AGENT, G2).set()
    assert (await second)["group"] == G2
    assert sleep_pipeline._read_sleep_state(conv)["status"] == "awake"
    assert not sleep_pipeline._PENDING_SLEEPS and not sleep_pipeline._AGENT_SLEEP_LOCKS


@pytest.mark.asyncio
async def test_a_second_press_in_the_same_group_is_a_duplicate(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)
    conv = _dir(tmp_path)

    first = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G1))
    await _settle()
    assert await run_sleep(conv, None, agent_id=AGENT, group_id=G1) == {"status": "already_sleeping"}
    assert sleep_pending(AGENT, G1), "the duplicate must not end the running one"

    body.gate(AGENT, G1).set()
    await first
    assert body.started == [(AGENT, G1)]


@pytest.mark.asyncio
async def test_the_agents_own_sleep_queues_behind_a_group_one_too(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)
    conv = _dir(tmp_path)

    group_run = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G1))
    await _settle()
    own_run = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT))
    await _settle()
    assert body.started == [(AGENT, G1)] and not own_run.done()

    body.gate(AGENT, G1).set()
    body.gate(AGENT, None).set()
    await group_run
    assert (await own_run)["status"] == "completed"
    assert body.started == [(AGENT, G1), (AGENT, "")]


@pytest.mark.asyncio
async def test_another_agent_in_the_same_group_is_not_held_by_this_agents_queue(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)

    a = asyncio.create_task(run_sleep(_dir(tmp_path), None, agent_id=AGENT, group_id=G1))
    b = asyncio.create_task(run_sleep(_dir(tmp_path, OTHER), None, agent_id=OTHER, group_id=G1))
    await _settle()
    # Between agents the pipeline lock inside the body orders them; the per-agent queue does not.
    assert set(body.started) == {(AGENT, G1), (OTHER, G1)}

    body.gate(AGENT, G1).set()
    body.gate(OTHER, G1).set()
    await asyncio.gather(a, b)


@pytest.mark.asyncio
async def test_the_queued_group_tells_the_interface_it_is_queued(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)
    conv = _dir(tmp_path)
    phases: list = []

    async def _progress(current, total, phase, archive_file):
        phases.append(phase)

    first = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G1))
    await _settle()
    second = asyncio.create_task(
        run_sleep(conv, None, agent_id=AGENT, group_id=G2, progress_callback=_progress))
    await _settle()
    assert phases == ["queued"]

    body.gate(AGENT, G1).set()
    body.gate(AGENT, G2).set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_a_queued_group_cancelled_while_waiting_leaves_nothing_behind(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)
    conv = _dir(tmp_path)

    first = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G1))
    await _settle()
    second = asyncio.create_task(run_sleep(conv, None, agent_id=AGENT, group_id=G2))
    await _settle()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert not sleep_pending(AGENT, G2) and sleep_pending(AGENT, G1)

    body.gate(AGENT, G1).set()
    await first
    assert body.started == [(AGENT, G1)]
    assert sleep_pipeline._read_sleep_state(conv)["status"] == "awake"
    assert not sleep_pipeline._AGENT_SLEEP_LOCKS


@pytest.mark.asyncio
async def test_a_fresh_sleeping_state_left_by_an_earlier_process_still_refuses(tmp_path, monkeypatch):
    body = _Body()
    monkeypatch.setattr(sleep_pipeline, "_run_one_sleep", body)
    conv = _dir(tmp_path)
    from datetime import datetime, timezone
    sleep_pipeline._write_sleep_state(conv, {
        "status": "sleeping", "started_at": datetime.now(timezone.utc).isoformat()})

    assert await run_sleep(conv, None, agent_id=AGENT, group_id=G2) == {"status": "already_sleeping"}
    assert body.started == []


# --- the service side -------------------------------------------------------

NODE = "dpc-node-" + "a" * 32


class _Api:
    def __init__(self):
        self.events: list = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, dict(payload)))


def _group(tmp_path, agents):
    conversations = tmp_path / ".dpc" / "conversations"
    group_dir = conversations / G2
    group_dir.mkdir(parents=True)
    (group_dir / "metadata.json").write_text(json.dumps(
        {"agents": {NODE: agents}, "agent_names": {NODE: {a: a for a in agents}}}), encoding="utf-8")
    for a in agents:
        agent_dir = tmp_path / ".dpc" / "agents" / a
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.json").write_text(json.dumps({"name": a}), encoding="utf-8")


async def _trigger(tmp_path, monkeypatch, run_sleep_fake):
    from dpc_client_core import service as service_module
    from dpc_client_core.service import CoreService

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sleep_pipeline, "run_sleep", run_sleep_fake)
    svc = CoreService.__new__(CoreService)
    svc.p2p_manager = SimpleNamespace(node_id=NODE)
    svc.local_api = _Api()
    svc.llm_manager = SimpleNamespace(providers={}, default_provider=None)
    svc._delete_group_briefs = AsyncMock(return_value=0)
    svc.send_group_agent_message = AsyncMock(return_value="m" * 16)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(service_module.asyncio, "sleep", AsyncMock())
    result = await svc.trigger_group_sleep(G2)
    for _ in range(50):
        await real_sleep(0)
    return svc, result


@pytest.mark.asyncio
async def test_a_press_while_this_groups_sleep_is_pending_touches_nothing(tmp_path, monkeypatch):
    _group(tmp_path, [AGENT, OTHER])
    sleep_pipeline._PENDING_SLEEPS.add((AGENT, G2))  # Ark's sleep for this group is queued
    fake = AsyncMock(return_value={"status": "no_new_sessions", "sessions_analyzed": 0})

    svc, result = await _trigger(tmp_path, monkeypatch, fake)

    assert result["agents"] == [OTHER] and result["already_sleeping"] == [AGENT]
    assert [c.kwargs["agent_id"] for c in fake.call_args_list] == [OTHER]
    deleted_for = {c.kwargs.get("agent_id") for c in svc._delete_group_briefs.call_args_list}
    assert deleted_for == {OTHER}, "the pending agent's old briefs must stay until its run replaces them"
    assert all(p["agent_id"] == OTHER for _, p in svc.local_api.events)


@pytest.mark.asyncio
async def test_a_pending_sleep_in_another_group_does_not_skip_this_one(tmp_path, monkeypatch):
    _group(tmp_path, [AGENT])
    sleep_pipeline._PENDING_SLEEPS.add((AGENT, G1))  # asleep for the other group
    fake = AsyncMock(return_value={"status": "no_new_sessions", "sessions_analyzed": 0})

    _, result = await _trigger(tmp_path, monkeypatch, fake)

    assert result["agents"] == [AGENT] and "already_sleeping" not in result
    assert fake.call_args_list[0].kwargs["group_id"] == G2


@pytest.mark.asyncio
async def test_a_duplicate_answer_broadcasts_no_awake(tmp_path, monkeypatch):
    _group(tmp_path, [AGENT])
    fake = AsyncMock(return_value={"status": "already_sleeping"})

    svc, _ = await _trigger(tmp_path, monkeypatch, fake)

    statuses = [p["status"] for name, p in svc.local_api.events if name == "sleep_state_changed"]
    assert statuses == ["sleeping"], "an awake here removed a still-running agent from the header"
    svc.send_group_agent_message.assert_not_called()
