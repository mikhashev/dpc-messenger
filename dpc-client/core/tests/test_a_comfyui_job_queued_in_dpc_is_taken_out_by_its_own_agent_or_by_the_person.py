"""A-COMFYUI-JOB-QUEUED-IN-DPC-CANNOT-BE-TAKEN-OUT-BY-THE-AGENT-THAT-QUEUED-IT-OR-BY-THE-PERSON.

Mike's call, 2026-12-16: both the agent and the person take a DPC-queued ComfyUI job out.
`ComfyUICardCoordinator.cancel_jobs` cancels by id or every job still queued in DPC, recording
`cancelled_by` ("agent" or "owner"); a job already in ComfyUI is stopped by its own prompt id
only. The agent's tool `comfyui_cancel_job` touches only its own jobs of its own chat and wakes
nobody; the person's `cancel_comfyui_job` (the Agent map's card queue) wakes each agent once per
batch. A job not queued through DPC is never touched.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from urllib.parse import urlparse

import httpx
import pytest

from dpc_client_core.card_lease_commands import CardLeaseCommandsMixin
from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.comfyui_card import (
    AGENT_CANCEL_ERROR,
    OWNER_QUEUE_CANCEL_ERROR,
    ComfyUIJob,
    ComfyUIWakeEvent,
    ComfyUIWakeJobSummary,
    format_comfyui_wake_prompt,
    new_comfyui_job,
)
from tests._card_lease_helpers import BOUND, until, whisper
from tests.test_stop_busy_comfyui_interrupts_render_and_frees_card import (  # noqa: F401
    LOCAL_URL,
    WORKFLOW,
    _InterruptAwareComfyServer,
    _coordinator,
    _isolated_env,
)

FORGE, MUSE = "agent_forge", "agent_muse"
NOT_YOURS = "no job of yours in this chat has this id"


class _Server(_InterruptAwareComfyServer):
    """The fake ComfyUI, with a tripwire: every /interrupt body is kept, and one without a
    prompt_id (a global interrupt, which would stop a render not queued through DPC) is kept
    apart. The base server's own assert alone would be swallowed by the caller's except."""

    def __init__(self) -> None:
        super().__init__()
        self.global_interrupts: List[Dict[str, Any]] = []
        self.touched_paths: List[str] = []

    def make_client(self) -> httpx.AsyncClient:
        inner = super().make_client()
        transport = inner._transport

        async def handler(request: httpx.Request) -> httpx.Response:
            path = urlparse(str(request.url)).path
            if request.method == "POST":
                self.touched_paths.append(path)
            if path == "/interrupt":
                body = json.loads(request.content.decode("utf-8")) if request.content else {}
                if not body.get("prompt_id"):
                    self.global_interrupts.append(body)
            response = await transport.handle_async_request(request)
            await response.aread()
            return httpx.Response(response.status_code, content=response.content,
                                  headers=response.headers)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


def _job(label: str, agent_id: str = FORGE, conversation_id: str = "chat-1") -> ComfyUIJob:
    return new_comfyui_job(
        api_url=LOCAL_URL, workflow_api=dict(WORKFLOW), workflow_label=label,
        agent_id=agent_id, conversation_id=conversation_id, turn_id=f"turn-{label}",
    )


def _ctx(tmp_path: Path, agent_id: str = FORGE, conversation_id: str = "chat-1") -> SimpleNamespace:
    root = tmp_path / agent_id
    root.mkdir(exist_ok=True)
    return SimpleNamespace(agent_root=root, agent_event_loop=asyncio.get_running_loop(),
                           conversation_id=conversation_id, turn_id=f"turn-cancel-{agent_id}",
                           turn_stop_event=None, turn_kill_event=None)


async def _tool(ctx: SimpleNamespace, **kwargs: Any) -> str:
    return await asyncio.wait_for(asyncio.to_thread(cf.comfyui_cancel_job, ctx, **kwargs), BOUND * 3)


class _Host(CardLeaseCommandsMixin):
    pass


def _finish(server: _Server, job: ComfyUIJob) -> None:
    server.queue_running = [r for r in server.queue_running if r[1] != job.prompt_id]
    server.history[job.prompt_id] = {
        "status": {"status_str": "success", "completed": True, "messages": []}, "outputs": {}}


def _posted_for(server: _Server, job: ComfyUIJob) -> bool:
    return any(body.get("client_id") == f"dpc:{job.job_id}" for body in server.prompt_requests)


async def _hold_the_card():
    """A busy holder of the card, so DPC's ComfyUI jobs stay queued behind it."""
    holder = whisper()
    entered, release = asyncio.Event(), asyncio.Event()

    async def run():
        async with holder.lease.use("dictation", wait_s=BOUND):
            entered.set()
            await release.wait()

    task = asyncio.create_task(run())
    await asyncio.wait_for(entered.wait(), BOUND)
    return task, release


# -- the agent's own cancel ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_agent_takes_out_its_own_queued_job_and_never_another_agents(monkeypatch, tmp_path):
    server = _Server()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        running = _job("running.json")
        await coord.enqueue(running)
        await until(lambda: running.state == "running" and bool(running.prompt_id))
        mine, other = _job("mine.json"), _job("muse.json", MUSE, "chat-2")
        await coord.enqueue(mine)
        await coord.enqueue(other)

        answer = await _tool(_ctx(tmp_path), prompt_id=mine.job_id)
        assert f"Cancelled 1 job(s): {mine.job_id} (was queued)" in answer, answer
        assert (mine.state, mine.cancelled_by, mine.error) == ("cancelled", "agent", AGENT_CANCEL_ERROR)
        assert mine.result_observed is True and mine.wake_state == "none"

        refused = await _tool(_ctx(tmp_path), prompt_id=other.job_id)
        assert NOT_YOURS in refused and "Cancelled" not in refused, refused
        assert other.state == "queued" and other.cancelled_by is None

        # The same agent from another chat is not the job's owner either.
        elsewhere = await _tool(_ctx(tmp_path, FORGE, "chat-9"), prompt_id=running.job_id)
        assert NOT_YOURS in elsewhere
        assert running.state == "running" and server.interrupt_requests == []

        _finish(server, running)
        await until(lambda: other.state == "running" and bool(other.prompt_id))
        _finish(server, other)
        await until(lambda: other.state == "done")
        assert not _posted_for(server, mine)
        await until(lambda: coord._worker_task is None and not coord._waking_keys)
        assert all(mine.job_id not in [j.job_id for j in ev.jobs] for ev in wakes), wakes
    finally:
        await coord.shutdown()


@pytest.mark.parametrize("by", ["prompt_id", "job_id"])
@pytest.mark.asyncio
async def test_the_agent_stops_its_own_running_job_by_its_prompt_id_only(monkeypatch, tmp_path, by):
    server = _Server()
    server.queue_pending = [[9, "ext-pending", {}, {"client_id": "browser-ui"}, []]]
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("running.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        ident = job.prompt_id if by == "prompt_id" else job.job_id
        answer = await _tool(_ctx(tmp_path), prompt_id=ident)

        assert f"Cancelled 1 job(s): {job.job_id} (was running)" in answer, answer
        assert server.interrupt_requests == [{"prompt_id": job.prompt_id}]
        assert server.global_interrupts == []
        assert server.queue_delete_requests == []
        assert [r[1] for r in server.queue_pending] == ["ext-pending"]
        assert (job.state, job.cancelled_by, job.external_cancel) == ("cancelled", "agent", False)
        assert "Cancelled by you (comfyui_cancel_job" in cf._terminal_job_message(job)
        await until(lambda: coord._worker_task is None and not coord._waking_keys)
        await asyncio.sleep(0.05)
        assert wakes == []
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_comfyui_too_old_to_stop_one_prompt_is_named_and_its_render_goes_on(monkeypatch, tmp_path):
    server = _Server()
    server.comfyui_version = "0.3.50"
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("running.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        answer = await _tool(_ctx(tmp_path), prompt_id=job.job_id)

        assert "Not cancelled:" in answer and "ComfyUI cannot stop only this render" in answer, answer
        assert "0.3.57" in answer
        assert server.interrupt_requests == [] and server.global_interrupts == []
        assert job.state == "running" and job._owner_stop_requested is False
        assert job._stop_requested_by is None
    finally:
        await coord.shutdown()


@pytest.mark.parametrize("flag", [True, "true"])
@pytest.mark.asyncio
async def test_the_agents_own_cancel_of_all_queued_wakes_nobody(monkeypatch, tmp_path, flag):
    server = _Server()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    holder_task, release = None, None
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        holder_task, release = await _hold_the_card()
        first, second = _job("a.json"), _job("b.json")
        theirs = _job("muse.json", MUSE, "chat-2")
        for job in (first, second, theirs):
            await coord.enqueue(job)
        await until(lambda: first.card_wait is not None)

        answer = await _tool(_ctx(tmp_path), all_queued=flag)

        assert "Cancelled 2 job(s)" in answer and first.job_id in answer and second.job_id in answer
        assert theirs.state == "queued"
        assert [j.job_id for j in coord.waiting_jobs()] == [theirs.job_id]
        await asyncio.sleep(0.2)
        assert wakes == []
        again = await _tool(_ctx(tmp_path), all_queued=flag)
        assert "Nothing to cancel" in again, again
    finally:
        if release is not None:
            release.set()
            await asyncio.wait_for(holder_task, BOUND)
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_finished_job_answers_that_it_is_already_finished(monkeypatch, tmp_path):
    server = _Server()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("done.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))
        server.history[job.prompt_id] = {
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {"9": {"images": [{"filename": "out_00001_.png"}]}},
        }
        server.queue_running.clear()
        await until(lambda: job.state == "done")

        answer = await _tool(_ctx(tmp_path), prompt_id=job.job_id)
        assert "already finished: Done. outputs=" in answer, answer
        assert job.state == "done" and job.cancelled_by is None and job.result_observed is True

        owner = await _Host().cancel_comfyui_job(job_id=job.job_id)
        assert owner["cancelled"] == [] and owner["not_cancelled"][0]["reason"] == "finished"
        assert server.interrupt_requests == []
    finally:
        await coord.shutdown()


@pytest.mark.parametrize("ident", ["comfy_000000000000", "not-an-id", "  "])
@pytest.mark.asyncio
async def test_an_unknown_or_empty_id_cancels_nothing(monkeypatch, tmp_path, ident):
    server = _Server()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        answer = await _tool(_ctx(tmp_path), prompt_id=ident)
        if ident.strip():
            assert NOT_YOURS in answer and "Cancelled" not in answer, answer
        else:
            assert answer.startswith("Error: nothing was cancelled"), answer
        owner = await _Host().cancel_comfyui_job(job_id=ident)
        if ident.strip():
            assert owner["status"] == "success" and owner["cancelled"] == []
            assert owner["not_cancelled"] == [{"job_id": ident, "reason": "unknown"}]
        else:
            assert owner["status"] == "error" and "job_id or all_queued" in owner["message"]
        assert server.touched_paths == []
    finally:
        await coord.shutdown()


# -- a job not queued through DPC ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_job_not_queued_through_dpc_is_never_touched(monkeypatch, tmp_path):
    server = _Server()
    server.queue_running = [[0, "ext-run", {}, {"client_id": "browser-ui"}, []]]
    server.queue_pending = [[1, "ext-pending", {}, {"client_id": "curl"}, []]]
    coord = _coordinator(monkeypatch, server)
    holder_task, release = None, None
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        holder_task, release = await _hold_the_card()
        queued = _job("queued.json")
        await coord.enqueue(queued)

        for ident in ("ext-run", "ext-pending"):
            assert NOT_YOURS in await _tool(_ctx(tmp_path), prompt_id=ident)
            owner = await _Host().cancel_comfyui_job(job_id=ident)
            assert owner["not_cancelled"] == [{"job_id": ident, "reason": "unknown"}]
        everything = await _Host().cancel_comfyui_job(all_queued=True)
        assert [r["job_id"] for r in everything["cancelled"]] == [queued.job_id]

        assert server.touched_paths == []
        assert [r[1] for r in server.queue_running] == ["ext-run"]
        assert [r[1] for r in server.queue_pending] == ["ext-pending"]
    finally:
        if release is not None:
            release.set()
            await asyncio.wait_for(holder_task, BOUND)
        await coord.shutdown()


# -- the person's cancel from the card queue -------------------------------------------------


@pytest.mark.asyncio
async def test_the_persons_cancel_of_one_and_of_all_queued_hands_the_card_to_the_next_waiter(
    monkeypatch, tmp_path,
):
    server = _Server()
    coord = _coordinator(monkeypatch, server)
    contender = whisper()
    entered, release = asyncio.Event(), asyncio.Event()

    async def contender_run():
        async with contender.lease.use("dictation", wait_s=BOUND * 2):
            entered.set()
            await release.wait()

    contender_task = None
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        running = _job("running.json")
        await coord.enqueue(running)
        await until(lambda: running.state == "running" and bool(running.prompt_id))
        one, two, three = _job("one.json"), _job("two.json"), _job("three.json", MUSE, "chat-2")
        for job in (one, two, three):
            await coord.enqueue(job)
        status = await _Host().get_card_lease_status()
        assert [r["job_id"] for r in status["comfyui_waiting"]] == [one.job_id, two.job_id, three.job_id]
        assert status["comfyui_waiting"][0]["workflow_label"] == "one.json"
        assert status["comfyui_waiting"][2]["agent_id"] == MUSE
        contender_task = asyncio.create_task(contender_run())
        await asyncio.sleep(0.05)
        assert not entered.is_set()

        single = await _Host().cancel_comfyui_job(job_id=one.job_id)
        assert single["status"] == "success"
        assert [r["job_id"] for r in single["cancelled"]] == [one.job_id]
        assert [r["job_id"] for r in single["comfyui_waiting"]] == [two.job_id, three.job_id]
        assert (one.state, one.cancelled_by, one.error) == ("cancelled", "owner", OWNER_QUEUE_CANCEL_ERROR)

        rest = await _Host().cancel_comfyui_job(all_queued=True)
        assert sorted(r["job_id"] for r in rest["cancelled"]) == sorted([two.job_id, three.job_id])
        assert rest["comfyui_waiting"] == []
        assert running.state == "running" and server.interrupt_requests == []

        # Nothing of DPC's is left queued: when the render ends the waiter gets the card.
        _finish(server, running)
        await asyncio.wait_for(entered.wait(), BOUND)
        assert not any(_posted_for(server, j) for j in (one, two, three))
    finally:
        release.set()
        if contender_task is not None:
            await asyncio.wait_for(contender_task, BOUND * 2)
        await coord.shutdown()


@pytest.mark.asyncio
async def test_the_persons_cancel_of_all_queued_wakes_each_agent_once(monkeypatch, tmp_path):
    server = _Server()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    holder_task, release = None, None
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        holder_task, release = await _hold_the_card()
        forge_jobs = [_job(f"shot{i}.json") for i in range(3)]
        muse_job = _job("muse.json", MUSE, "chat-2")
        for job in (*forge_jobs, muse_job):
            await coord.enqueue(job)
        await until(lambda: forge_jobs[0].card_wait is not None)

        answer = await _Host().cancel_comfyui_job(all_queued=True)
        assert len(answer["cancelled"]) == 4 and answer["comfyui_waiting"] == []

        await until(lambda: len(wakes) == 2)
        await asyncio.sleep(0.2)
        assert len(wakes) == 2, [(ev.agent_id, [j.job_id for j in ev.jobs]) for ev in wakes]
        by_agent = {ev.agent_id: ev for ev in wakes}
        forge = by_agent[FORGE]
        assert sorted(j.job_id for j in forge.jobs) == sorted(j.job_id for j in forge_jobs)
        assert forge.reason == "job_interrupted" and forge.remaining_jobs == []
        assert "cancelled by the owner (Cancel in the Agent map's card queue)" in forge.text
        assert "Do not re-submit it automatically" in forge.text
        assert [j.job_id for j in by_agent[MUSE].jobs] == [muse_job.job_id]
        # The ComfyUI job that waited for the card left the line.
        assert not [w for w in card_lease.queue_snapshot()["waiters"] if w["client"] == "external:comfyui-local"]
        assert server.prompt_requests == []
    finally:
        if release is not None:
            release.set()
            await asyncio.wait_for(holder_task, BOUND)
        await coord.shutdown()


# -- the words, the room, the registration ---------------------------------------------------


def _summary(error: str) -> ComfyUIWakeJobSummary:
    return ComfyUIWakeJobSummary(job_id="comfy_aaaaaaaaaaaa", prompt_id=None, workflow_label="w.json",
                                 effective_params_note="", state="cancelled", error=error,
                                 cancelled_by="owner")


@pytest.mark.parametrize("error, words", [
    (OWNER_QUEUE_CANCEL_ERROR, "cancelled by the owner (Cancel in the Agent map's card queue)"),
    ("Cancelled by the owner (Stop ComfyUI).", "cancelled by the owner (Stop ComfyUI)"),
    (None, "cancelled by the owner (Stop ComfyUI)"),
])
def test_the_wake_names_how_the_owner_cancelled(error, words):
    event = ComfyUIWakeEvent(agent_id=FORGE, conversation_id="chat-1", reason="job_interrupted",
                             jobs=[_summary(error)], remaining_jobs=[], vram_cleared=False)
    text = format_comfyui_wake_prompt(event)
    assert words in text and "Do not re-submit it automatically" in text


def test_the_tool_is_on_by_default_asks_for_others_and_keeps_the_room_rule(tmp_path, monkeypatch):
    from dpc_client_core.dpc_agent.agent import OWNER_TURN
    from dpc_client_core.dpc_agent.owner_approval import Refuse
    from dpc_client_core.managers import comfyui_card

    entry = {e.name: e for e in cf.get_tools()}["comfyui_cancel_job"]
    assert entry.default_enabled is True and entry.owner_approval_for_others is True
    assert entry.approval_check is not None

    me, friend, gid = "dpc-node-" + "a" * 32, "dpc-node-" + "c" * 32, "group-0a52389f2bb6"
    group = SimpleNamespace(group_id=gid, members=[me, friend], is_discord_bridge=False)
    service = SimpleNamespace(group_manager=SimpleNamespace(node_id=me, get_group=lambda _gid: group))
    root = tmp_path / FORGE
    root.mkdir()
    ctx = SimpleNamespace(agent_root=root, message_source="group", turn_class=OWNER_TURN,
                          conversation_id=gid, dpc_service=service, agent_event_loop=None)
    own = SimpleNamespace(job_id="comfy_" + "1" * 12, prompt_id="p-own", agent_id=FORGE,
                          conversation_id=gid)
    monkeypatch.setattr(comfyui_card, "get_comfyui_coordinator",
                        lambda: SimpleNamespace(get_job=lambda pid: own if pid in ("p-own", own.job_id) else None))

    refused = cf.comfyui_cancel_job(ctx, all_queued=True)
    assert refused.startswith("⚠️") and "can be cancelled by its id" in refused, refused
    assert cf.comfyui_cancel_job(ctx, prompt_id="p-other").startswith("⚠️")
    # The agent's own job of this chat passes the room (and stops at the missing loop here).
    assert "no event loop" in cf.comfyui_cancel_job(ctx, prompt_id="p-own")
    assert isinstance(entry.approval_check(ctx, {"all_queued": True}), Refuse)
    # Anti's review: an id of this chat riding along does not open "all queued" in this room,
    # whether the flag comes as a bool or as text.
    for flag in (True, "true"):
        both = cf.comfyui_cancel_job(ctx, prompt_id="p-own", all_queued=flag)
        assert both.startswith("⚠️") and "can be cancelled by its id" in both, both
        assert isinstance(entry.approval_check(ctx, {"prompt_id": "p-own", "all_queued": flag}), Refuse)
    assert not isinstance(entry.approval_check(ctx, {"prompt_id": "p-own", "all_queued": False}), Refuse)


def test_the_persons_cancel_is_a_slow_ui_command_that_writes():
    from dpc_client_core.local_api import ALLOWED_COMMANDS, READ_ONLY_COMMANDS
    from dpc_client_core.service import CoreService

    assert "cancel_comfyui_job" in ALLOWED_COMMANDS
    assert "cancel_comfyui_job" not in READ_ONLY_COMMANDS
    assert asyncio.iscoroutinefunction(CoreService.cancel_comfyui_job)
    assert getattr(CoreService.cancel_comfyui_job, "dpc_slow", False) is True


@pytest.mark.asyncio
async def test_the_owners_stop_after_an_agents_unfinished_cancel_is_recorded_as_the_owners(
    monkeypatch, tmp_path,
):
    """CC's review: an agent's cancel that did not end in time left the job marked as the
    agent's, so a later Stop ComfyUI by the owner was recorded as the agent's and woke nobody."""
    from dpc_client_core.service import CoreService

    server = _Server()
    server.on_interrupt = lambda _pid, _srv: None  # the render does not stop at once
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("slow-to-stop.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        result = await coord.cancel_jobs("agent", [job.job_id], agent_id=FORGE,
                                         conversation_id="chat-1", wait_s=0.1)
        assert [r["reason"] for r in result["not_cancelled"]] == ["stopping"]

        await CoreService.stop_local_engine(SimpleNamespace(), "external:comfyui-local",
                                            timeout=0.3, force=True)
        # The interrupt lands late.
        server.queue_running = [r for r in server.queue_running if r[1] != job.prompt_id]
        server.history[job.prompt_id] = {
            "status": {"status_str": "error", "completed": False,
                       "messages": [["execution_interrupted", {"prompt_id": job.prompt_id}]]},
            "outputs": {}}
        await until(lambda: job.state == "cancelled")
        assert job.cancelled_by == "owner"
        await until(lambda: len(wakes) == 1)
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_an_agents_cancel_after_the_owners_stop_leaves_the_stop_the_owners(monkeypatch, tmp_path):
    """Anti's review: the owner pressed Stop ComfyUI, the render had not ended yet, and the
    agent's own cancel of the same job took the record over, so the owner's wake never came."""
    from dpc_client_core.service import CoreService

    server = _Server()
    server.on_interrupt = lambda _pid, _srv: None  # the render does not stop at once
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("owner-first.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        await CoreService.stop_local_engine(SimpleNamespace(), "external:comfyui-local",
                                            timeout=0.3, force=True)
        assert job._owner_stop_sent is True
        task = asyncio.create_task(coord.cancel_jobs(
            "agent", [job.job_id], agent_id=FORGE, conversation_id="chat-1", wait_s=BOUND))
        await asyncio.sleep(0.2)
        # The interrupt lands.
        server.queue_running = [r for r in server.queue_running if r[1] != job.prompt_id]
        server.history[job.prompt_id] = {
            "status": {"status_str": "error", "completed": False,
                       "messages": [["execution_interrupted", {"prompt_id": job.prompt_id}]]},
            "outputs": {}}
        result = await asyncio.wait_for(task, BOUND * 2)
        assert (job.state, job.cancelled_by) == ("cancelled", "owner")
        assert [r["job_id"] for r in result["cancelled"]] == [job.job_id]
        await until(lambda: len(wakes) == 1)
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_a_refused_stop_puts_back_a_stop_that_was_already_asked(monkeypatch, tmp_path):
    """Anti's review: a ComfyUI too old to stop one prompt refused the agent's cancel, and the
    rollback cleared a stop flag the job carried from before the call."""
    server = _Server()
    server.comfyui_version = "0.3.50"
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("already-asked.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))
        job._owner_stop_requested = True  # asked before this call

        result = await coord.cancel_jobs("agent", [job.job_id], agent_id=FORGE,
                                         conversation_id="chat-1", wait_s=0.1)
        assert [r["reason"] for r in result["not_cancelled"]] == ["cannot_stop"]
        assert job._owner_stop_requested is True and job._stop_requested_by is None
    finally:
        await coord.shutdown()


@pytest.mark.parametrize("stamped, expected", [
    ({"cancelled_by": None, "_stop_requested_by": "agent"}, "Cancelled by you"),
    ({"cancelled_by": "agent", "_stop_requested_by": None}, "Cancelled by you"),
    ({"cancelled_by": None, "_stop_requested_by": None}, "Cancelled by the owner"),
])
def test_an_answer_before_the_end_is_recorded_names_who_asked(stamped, expected):
    """Anti's review: a caller that may not write saw the agent's stop before the coordinator
    recorded it and was told the owner stopped it."""
    job = SimpleNamespace(job_id="comfy_" + "2" * 12, state="cancelled",
                          error=None, **stamped)
    assert expected in cf._end_stopped_from_dpc(job, may_write=False)


def test_a_cancel_that_outlasts_the_tools_wait_says_it_goes_on(tmp_path, monkeypatch):
    """Zcode's review: a cancel still running at 25 s answered a bare 'Error: TimeoutError'
    while the coroutine went on and could take the job out after the answer."""
    import concurrent.futures

    class _Slow:
        def result(self, timeout=None):
            raise concurrent.futures.TimeoutError()

    def _never(coro, loop):
        coro.close()
        return _Slow()

    monkeypatch.setattr(cf.asyncio, "run_coroutine_threadsafe", _never)
    ctx = SimpleNamespace(agent_root=tmp_path, agent_event_loop=object(), conversation_id="chat-1",
                          turn_id="t", turn_stop_event=None, turn_kill_event=None)
    answer = cf.comfyui_cancel_job(ctx, prompt_id="comfy_" + "3" * 12)
    assert "still going on" in answer and "comfyui_check" in answer, answer
    assert "TimeoutError" not in answer


@pytest.mark.parametrize("by", ["job_id", "prompt_id"])
@pytest.mark.asyncio
async def test_the_persons_cancel_leaves_a_job_already_in_comfyui_running(monkeypatch, tmp_path, by):
    """Mike's call, team chat 361 (Zcode's review): the row may be up to 5 s stale, so the
    person's Cancel takes out only what is still queued in DPC; a render already in ComfyUI is
    answered in_comfyui and stopped only by Stop ComfyUI, with its confirmation."""
    server = _Server()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=wakes.append)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _job("already-running.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        ident = job.job_id if by == "job_id" else job.prompt_id
        answer = await _Host().cancel_comfyui_job(job_id=ident)

        assert answer["status"] == "success"
        assert answer["cancelled"] == []
        assert [r["reason"] for r in answer["not_cancelled"]] == ["in_comfyui"]
        assert server.interrupt_requests == [] and server.job_cancel_requests == []
        assert job.state == "running" and job._owner_stop_requested is False
        _finish(server, job)
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()
