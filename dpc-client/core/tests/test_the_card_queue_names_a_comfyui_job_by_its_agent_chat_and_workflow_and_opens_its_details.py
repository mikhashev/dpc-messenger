"""THE-CARD-QUEUE-NAMES-A-COMFYUI-JOB-ONLY-BY-ITS-ID-SO-NOBODY-CAN-SEE-WHOSE-JOB-HOLDS-THE-CARD-OR-WHAT-IT-RUNS.

Mike's order, team chat 350 (b). The lease use of a DPC ComfyUI job carries the job's agent and chat
(so the Agent map reads "for <agent> in <chat>"), its purpose names the workflow beside the job id,
and `get_card_lease_status` answers `comfyui_jobs`: the record DPC keeps of the running job and of the
last ended ones, which the map's rows open. Before this change a job's lease request carried no hold,
so a person's Stop in the chat did not touch a queued job; naming it by a hold keeps that
(Mike's call, team chat 444, 2026-12-17).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

import pytest

from dpc_client_core.card_lease_commands import CardLeaseCommandsMixin
from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.comfyui_card import ComfyUIJob, new_comfyui_job
from tests._card_lease_helpers import BOUND, until, whisper
from tests.test_stop_busy_comfyui_interrupts_render_and_frees_card import (  # noqa: F401
    LOCAL_URL,
    WORKFLOW,
    _InterruptAwareComfyServer,
    _coordinator,
    _isolated_env,
)

HOLDER = "external:comfyui-local"
FORGE = "agent_forge"


class _Host(CardLeaseCommandsMixin):
    pass


def _job(label: str = "render.json", agent_id: str = FORGE, conversation_id: str = "chat-1") -> ComfyUIJob:
    return new_comfyui_job(
        api_url=LOCAL_URL, workflow_api=dict(WORKFLOW), workflow_label=label,
        agent_id=agent_id, conversation_id=conversation_id, turn_id="turn-1",
    )


def _comfy_holder() -> Dict[str, Any]:
    rows = [h for h in card_lease.queue_snapshot()["holders"] if h["client"] == HOLDER]
    assert len(rows) == 1, rows
    return rows[0]


def _finish(server: _InterruptAwareComfyServer, job: ComfyUIJob) -> None:
    server.queue_running = [r for r in server.queue_running if r[1] != job.prompt_id]
    server.history[job.prompt_id] = {
        "status": {"status_str": "success", "completed": True, "messages": []}, "outputs": {}}


async def _running(coord, job: ComfyUIJob) -> None:
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    await coord.enqueue(job)
    await until(lambda: job.state == "running" and bool(job.prompt_id))


# -- who holds the card, and what it runs ----------------------------------------------------


@pytest.mark.asyncio
async def test_the_lease_of_a_comfyui_job_carries_its_agent_chat_and_workflow(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        job = _job("render.json")
        await _running(coord, job)
        row = _comfy_holder()
        assert (row["agent_id"], row["conversation_id"]) == (FORGE, "chat-1")
        assert row["purpose"] == f"comfyui job {job.job_id} · render.json"
        assert row["uses"] == [row["purpose"]]
        # Neighbour: the entry in "Earlier" names them too.
        granted = [r for r in card_lease.queue_snapshot()["recent"]
                   if r["event"] == "granted" and r["client"] == HOLDER]
        assert granted and granted[-1]["agent_id"] == FORGE and granted[-1]["conversation_id"] == "chat-1"
        assert granted[-1]["purpose"] == row["purpose"]
        _finish(server, job)
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_comfyui_job_without_an_agent_names_no_agent_and_keeps_its_id_and_workflow(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        job = _job("by-hand.json", agent_id="", conversation_id="")
        await _running(coord, job)
        row = _comfy_holder()
        assert row["agent_id"] is None and row["conversation_id"] is None
        assert row["purpose"] == f"comfyui job {job.job_id} · by-hand.json"
        jobs = await _Host().get_card_lease_status()
        mine = [j for j in jobs["comfyui_jobs"] if j["job_id"] == job.job_id]
        assert mine and mine[0]["agent_id"] is None and mine[0]["conversation_id"] is None
        _finish(server, job)
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_job_with_no_workflow_label_is_named_by_its_id_alone(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        job = _job("   ")
        await _running(coord, job)
        assert _comfy_holder()["purpose"] == f"comfyui job {job.job_id}"
        _finish(server, job)
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_persons_stop_in_the_chat_does_not_take_a_queued_comfyui_job_out_of_the_line(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    holder = whisper()
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold():
        async with holder.lease.use("dictation", wait_s=BOUND):
            entered.set()
            await release.wait()

    task = asyncio.create_task(hold())
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        await asyncio.wait_for(entered.wait(), BOUND)
        job = _job("queued.json")
        await coord.enqueue(job)
        await until(lambda: any(w["client"] == HOLDER for w in card_lease.queue_snapshot()["waiters"]))
        waiter = [w for w in card_lease.queue_snapshot()["waiters"] if w["client"] == HOLDER][0]
        assert waiter["agent_id"] == FORGE and waiter["conversation_id"] == "chat-1"
        assert card_lease._chat_leaves_the_lease_line("chat-1") == 0
        assert card_lease._chat_leaves_the_lease_line("another-chat") == 0
        assert job.state == "queued"
    finally:
        release.set()
        await task
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_use_without_a_hold_on_the_warm_lease_names_no_earlier_agent(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        job = _job("render.json")
        await _running(coord, job)
        _finish(server, job)
        await until(lambda: job.state == "done")
        lease = coord.card_lease
        await until(lambda: lease._granted and not lease._uses)
        assert lease._grant_agent_id == FORGE  # the warm grant still remembers who asked for it
        # What the watcher of jobs not queued through DPC does: a use that carries no hold.
        async with lease.use("2 jobs not queued through DPC", wait_s=BOUND):
            row = _comfy_holder()
            assert row["uses"] == ["2 jobs not queued through DPC"]
            assert row["agent_id"] is None and row["conversation_id"] is None
        # Neighbour: a use that carries a hold names its own agent and chat, not the earlier ones.
        async with base_mod.card_held_for(None, "comfyui_job", agent_id="agent_other", conversation_id="chat-2"):
            async with lease.use("comfyui job comfy_x", wait_s=BOUND):
                row = _comfy_holder()
                assert (row["agent_id"], row["conversation_id"]) == ("agent_other", "chat-2")
        # The "Earlier" entry of the first grant still names the agent that asked for it.
        granted = [r for r in card_lease.queue_snapshot()["recent"]
                   if r["event"] == "granted" and r["client"] == HOLDER]
        assert granted and granted[-1]["agent_id"] == FORGE
    finally:
        await coord.shutdown()


# -- the record the rows open ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_card_answer_carries_the_running_jobs_record_and_its_last_progress(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        job = _job("render.json")
        await _running(coord, job)
        # No progress read yet: none shown, never a made-up zero.
        record = [j for j in (await _Host().get_card_lease_status())["comfyui_jobs"]
                  if j["job_id"] == job.job_id][0]
        assert record["state"] == "running" and record["workflow_label"] == "render.json"
        assert record["prompt_id"] == job.prompt_id and record["progress"] is None
        assert record["agent_id"] == FORGE and record["conversation_id"] == "chat-1"
        assert isinstance(record["created_at"], float) and record["finished_at"] is None
        # A sample of this prompt is shown; a sample of another prompt is not.
        monkeypatch.setitem(cf._LAST_PROGRESS, LOCAL_URL, (7, 30, 0.0, job.prompt_id))
        assert coord.job_details_view()[0]["progress"] == {"step": 7, "max": 30}
        monkeypatch.setitem(cf._LAST_PROGRESS, LOCAL_URL, (7, 30, 0.0, "another-prompt"))
        assert coord.job_details_view()[0]["progress"] is None
        _finish(server, job)
        await until(lambda: job.state == "done")
        done = [j for j in coord.job_details_view() if j["job_id"] == job.job_id][0]
        assert done["state"] == "done" and done["finished_at"] is not None
        assert done["failed_node_id"] is None and done["error"] is None
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("read_through", [LOCAL_URL + "/", LOCAL_URL])
async def test_a_progress_read_through_a_url_with_or_without_a_slash_is_found_for_the_job(
        monkeypatch, read_through):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        monkeypatch.setattr(cf, "_LAST_PROGRESS", {})
        job = _job("render.json")
        await _running(coord, job)
        cf._format_progress_timing([(5, 20, 1.0)], read_through, job.prompt_id)
        assert coord.job_details_view()[0]["progress"] == {"step": 5, "max": 20}
        _finish(server, job)
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_the_card_answer_carries_a_failed_jobs_duration_failed_node_and_error(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        now = time.time()
        failed = _job("broken.json")
        failed.state, failed.prompt_id = "failed", "pid-failed"
        failed.started_at, failed.finished_at, failed.execution_duration_s = now - 30, now - 5, 12.5
        failed.failed_node_id, failed.failed_node_type = "7", "KSampler"
        failed.exception_type, failed.exception_message = "OutOfMemoryError", "x" * 5000
        failed.error = "CUDA out of memory"
        # Neighbour: an ended job with no recorded duration gets it from its own two times.
        timed = _job("timed.json")
        timed.state = "done"
        timed.started_at, timed.finished_at = now - 100, now - 40
        # Neighbour: a cancelled job that never started has no times and no failed node.
        cancelled = _job("cancelled.json")
        cancelled.state, cancelled.finished_at, cancelled.error = "cancelled", now - 1, "Cancelled by the owner."
        for j in (failed, timed, cancelled):
            coord._jobs_by_id[j.job_id] = j
        rows: List[Dict[str, Any]] = (await _Host().get_card_lease_status())["comfyui_jobs"]
        by_id = {r["job_id"]: r for r in rows}
        f = by_id[failed.job_id]
        assert (f["state"], f["duration_s"], f["failed_node_id"], f["failed_node_type"]) == (
            "failed", 12.5, "7", "KSampler")
        assert f["exception_type"] == "OutOfMemoryError" and f["error"] == "CUDA out of memory"
        assert len(f["exception_message"]) < 1000 and f["prompt_id"] == "pid-failed"
        assert by_id[timed.job_id]["duration_s"] == pytest.approx(60.0)
        c = by_id[cancelled.job_id]
        assert c["duration_s"] is None and c["started_at"] is None and c["failed_node_id"] is None
        assert c["error"] == "Cancelled by the owner."
        # Newest ended first; a queued job is not in this list (it is in comfyui_waiting).
        assert [r["job_id"] for r in rows][:3] == [cancelled.job_id, failed.job_id, timed.job_id]
        queued = _job("waiting.json")
        coord._jobs_by_id[queued.job_id] = queued
        assert queued.job_id not in [r["job_id"] for r in coord.job_details_view()]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_only_the_last_ended_jobs_are_sent(monkeypatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        now = time.time()
        for i in range(15):
            j = _job(f"old{i}.json")
            j.state, j.finished_at = "done", now - 100 + i
            coord._jobs_by_id[j.job_id] = j
        rows = coord.job_details_view()
        assert len(rows) == 10 and rows[0]["workflow_label"] == "old14.json"
        assert len(coord.job_details_view(finished=0)) == 0
    finally:
        await coord.shutdown()
