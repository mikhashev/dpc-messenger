"""Tests for STOP-COMFYUI-ON-THE-AGENT-MAP-ARMS-A-CONFIRMATION-AND-THEN-REFUSES-A-BUSY-COMFYUI-SO-A-RENDER-CANNOT-BE-STOPPED-FROM-DPC.

Covers:
1. Confirm Stop (force=True) on a busy ComfyUI interrupts the running prompt via
   POST /interrupt, frees the card via POST /free, passes the card immediately to the next
   waiter, marks the interrupted job cancelled by owner (external_cancel=False), and leaves
   queued DPC jobs queued behind the waiter.
2. Owner stop wakes the owning agent once with reason="job_interrupted" and a wake prompt
   that names the owner stop and tells the agent not to auto-resubmit.
3. Idle ComfyUI still stops without POST /interrupt (for both force=False and force=True).
4. Stop while a job is still submitting (before POST /prompt) cancels it before POST /prompt
   is sent, wakes the agent, and frees the card.
5. Non-forced Stop (force=False) on a busy ComfyUI still refuses with LeaseBusy and leaves
   the running render untouched.
6. Forced Stop (force=True) refuses when ComfyUI holds the card only for outside (browser)
   jobs not queued through DPC.
7. Stop arriving while POST /prompt is in flight interrupts the prompt once its prompt_id
   returns, marks it cancelled by owner, and frees the card.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx
import pytest

from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import comfyui_card as comfyui_card_mod
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.comfyui_card import (
    ComfyUICardCoordinator,
    ComfyUIJob,
    ComfyUIWakeEvent,
    ComfyUIWakeJobSummary,
    format_comfyui_wake_prompt,
    new_comfyui_job,
    reset_comfyui_coordinator_for_tests,
    set_comfyui_idle_unload_source,
    set_comfyui_job_failed_listener,
    set_comfyui_local_model_checker,
    set_comfyui_own_addresses_source,
    set_comfyui_quiet_done_listener,
    set_comfyui_state_path,
    set_comfyui_task_queued_checker,
    set_comfyui_vram_stuck_listener,
    set_comfyui_wake_handler,
)
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from dpc_client_core.service import CoreService
from tests._card_lease_helpers import BOUND, music, swap, until, whisper

LOCAL_URL = "http://127.0.0.1:8189"
WORKFLOW = {
    "1": {"class_type": "KSampler", "inputs": {}},
    "2": {"class_type": "SaveImage", "inputs": {}},
}


class _InterruptAwareComfyServer:
    """In-memory ComfyUI server supporting /prompt, /interrupt, /queue, /history, /free, /system_stats, /api/jobs/*/cancel."""

    def __init__(self) -> None:
        self.prompt_requests: List[Dict[str, Any]] = []
        self.interrupt_requests: List[Dict[str, Any]] = []
        self.job_cancel_requests: List[str] = []
        self.queue_delete_requests: List[Dict[str, Any]] = []
        self.free_requests: List[Dict[str, Any]] = []
        self.queue_running: List[Any] = []
        self.queue_pending: List[Any] = []
        self.history: Dict[str, Any] = {}
        self.prompt_seq: int = 0
        self.comfyui_version: Any = "0.3.57"
        self.system_stats_status: int = 200
        self.system_stats_timeout: bool = False
        self.queue_get_status: int = 200
        self.enqueue_as_pending: bool = False
        self.support_jobs_cancel: bool = False
        self.free_status_code: int = 200
        self.prompt_gate: Optional[asyncio.Event] = None
        self.prompt_entered: Optional[asyncio.Event] = None
        self.on_prompt: Optional[Callable[[str, Dict[str, Any], "_InterruptAwareComfyServer"], None]] = None
        self.on_interrupt: Optional[Callable[[Optional[str], "_InterruptAwareComfyServer"], None]] = None
        self.on_queue_delete: Optional[Callable[[List[str], "_InterruptAwareComfyServer"], None]] = None

    def make_client(self) -> httpx.AsyncClient:
        async def handler(request: httpx.Request) -> httpx.Response:
            path = urlparse(str(request.url)).path
            if path == "/object_info":
                return httpx.Response(
                    200,
                    json={
                        "KSampler": {"input_order": {"required": []}, "input": {"required": {}}},
                        "SaveImage": {"input_order": {"required": []}, "input": {"required": {}}},
                    },
                )
            if path == "/system_stats":
                if self.system_stats_timeout:
                    raise httpx.ReadTimeout("stats timeout")
                if self.system_stats_status != 200:
                    return httpx.Response(self.system_stats_status, json={"error": "stats error"})
                sys_obj: Dict[str, Any] = {}
                if self.comfyui_version is not None:
                    sys_obj["comfyui_version"] = self.comfyui_version
                return httpx.Response(
                    200,
                    json={
                        "system": sys_obj,
                        "devices": [{"type": "cuda", "torch_vram_total": 0}],
                    },
                )
            if path == "/prompt":
                body = json.loads(request.content.decode("utf-8"))
                self.prompt_requests.append(body)
                if self.prompt_entered is not None:
                    self.prompt_entered.set()
                if self.prompt_gate is not None:
                    await self.prompt_gate.wait()
                self.prompt_seq += 1
                pid = body.get("prompt_id") or f"pid-{self.prompt_seq}"
                entry = [0, pid, body.get("prompt", {}), {"client_id": body.get("client_id")}, []]
                if self.enqueue_as_pending:
                    self.queue_pending.append(entry)
                else:
                    self.queue_running.append(entry)
                if self.on_prompt is not None:
                    self.on_prompt(pid, body, self)
                return httpx.Response(200, json={"prompt_id": pid})
            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                pid = path.split("/api/jobs/", 1)[1].rsplit("/cancel", 1)[0]
                self.job_cancel_requests.append(pid)
                if not self.support_jobs_cancel:
                    return httpx.Response(404, json={"error": "not found"})
                was_running = any(len(r) >= 2 and r[1] == pid for r in self.queue_running)
                self.queue_running = [r for r in self.queue_running if r[1] != pid]
                self.queue_pending = [r for r in self.queue_pending if r[1] != pid]
                if was_running:
                    self.history[pid] = {
                        "status": {
                            "status_str": "error",
                            "completed": False,
                            "messages": [["execution_interrupted", {"prompt_id": pid}]],
                        },
                        "outputs": {},
                    }
                return httpx.Response(200, json={})
            if path == "/interrupt":
                body = json.loads(request.content.decode("utf-8")) if request.content else {}
                assert body.get("prompt_id"), "Global POST /interrupt without prompt_id is forbidden"
                self.interrupt_requests.append(body)
                pid = body.get("prompt_id")
                if self.on_interrupt is not None:
                    self.on_interrupt(pid, self)
                else:
                    # ComfyUI >= 0.3.57 only interrupts a prompt currently running, ignoring pending IDs.
                    is_running = any(len(r) >= 2 and r[1] == pid for r in self.queue_running)
                    if pid and is_running:
                        self.queue_running = [r for r in self.queue_running if r[1] != pid]
                        self.history[pid] = {
                            "status": {
                                "status_str": "error",
                                "completed": False,
                                "messages": [["execution_interrupted", {"prompt_id": pid}]],
                            },
                            "outputs": {},
                        }
                return httpx.Response(200, json={})
            if path == "/queue":
                if request.method == "POST":
                    body = json.loads(request.content.decode("utf-8")) if request.content else {}
                    self.queue_delete_requests.append(body)
                    delete_ids = [str(x) for x in (body.get("delete") or [])]
                    if self.on_queue_delete is not None:
                        self.on_queue_delete(delete_ids, self)
                    elif delete_ids:
                        del_set = set(delete_ids)
                        self.queue_pending = [
                            r for r in self.queue_pending
                            if not (isinstance(r, (list, tuple)) and len(r) >= 2 and str(r[1]) in del_set)
                        ]
                    return httpx.Response(200, json={})
                if self.queue_get_status != 200:
                    return httpx.Response(self.queue_get_status, json={"error": "queue error"})
                return httpx.Response(
                    200,
                    json={
                        "queue_running": list(self.queue_running),
                        "queue_pending": list(self.queue_pending),
                    },
                )
            if path.startswith("/history/"):
                pid = path.split("/history/", 1)[1]
                data = {pid: self.history[pid]} if pid in self.history else {}
                return httpx.Response(200, json=data)
            if path == "/free":
                body = json.loads(request.content.decode("utf-8")) if request.content else {}
                self.free_requests.append(body)
                return httpx.Response(self.free_status_code, json={})
            return httpx.Response(404, json={"error": f"unmocked path {path}"})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "dpc-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr(base_mod, "DPC_HOME", home)
    monkeypatch.setattr(base_mod, "_total_vram_mib", lambda: None)
    monkeypatch.setattr(base_mod, "_free_vram_mib", lambda **_: 30000)
    monkeypatch.setattr(card_lease, "_LEASE_POLL_S", 0.005)
    monkeypatch.setattr(base_mod, "_LEASE_ASK_AGAIN_S", 0.02)
    monkeypatch.setattr(base_mod, "_SWAP_POLL_S", 0.005)
    monkeypatch.setattr(cf, "_STOP_CHECK_S", 0.02)
    monkeypatch.setattr(cf, "POLL_INTERVAL_SEC", 0.02)

    swap(True)
    _ACTIVE_SUPERVISORS.clear()
    base_mod._CARD_CLAIMS.clear()
    card_lease._CARD_LEASES.pop("external:comfyui-local", None)
    set_comfyui_idle_unload_source(lambda: 0.0)
    set_comfyui_own_addresses_source(None)
    set_comfyui_job_failed_listener(None)
    set_comfyui_vram_stuck_listener(None)
    set_comfyui_quiet_done_listener(None)
    set_comfyui_state_path(None)
    set_comfyui_task_queued_checker(None)
    set_comfyui_local_model_checker(None)
    set_comfyui_wake_handler(None)
    reset_comfyui_coordinator_for_tests()

    yield

    reset_comfyui_coordinator_for_tests()
    card_lease._CARD_LEASES.pop("external:comfyui-local", None)
    set_comfyui_idle_unload_source(None)
    set_comfyui_own_addresses_source(None)
    set_comfyui_job_failed_listener(None)
    set_comfyui_vram_stuck_listener(None)
    set_comfyui_quiet_done_listener(None)
    set_comfyui_state_path(None)
    set_comfyui_task_queued_checker(None)
    set_comfyui_local_model_checker(None)
    set_comfyui_wake_handler(None)
    base_mod._CARD_CLAIMS.clear()
    _ACTIVE_SUPERVISORS.clear()
    base_mod.bind_local_engine_settings(None)
    base_mod.bind_owner_loop(None)


def _coordinator(
    monkeypatch: pytest.MonkeyPatch,
    server: _InterruptAwareComfyServer,
    *,
    wake_handler=None,
    vram_free_fn=None,
) -> ComfyUICardCoordinator:
    client = server.make_client()
    monkeypatch.setattr(cf, "_get_client", lambda: client)
    coord = ComfyUICardCoordinator(
        client_getter=lambda: client,
        vram_free_fn=vram_free_fn or (lambda while_stopping=False: 30000),
        poll_s=0.5,
        vram_free_timeout_s=0.5,
        vram_poll_s=0.01,
        no_probe_grace_s=0.01,
        wake_handler=wake_handler,
        is_local_model_fn=lambda _aid, _alias: False,
        wake_handoff_timeout_s=0.0,
    )
    reset_comfyui_coordinator_for_tests(coordinator=coord)
    return coord


def _make_job(label: str, *, turn_id: str = "turn-1") -> ComfyUIJob:
    return new_comfyui_job(
        api_url=LOCAL_URL,
        workflow_api=dict(WORKFLOW),
        workflow_label=label,
        effective_params_note="",
        agent_id="agent_forge",
        conversation_id="chat-1",
        turn_id=turn_id,
    )


@pytest.mark.asyncio
async def test_confirm_stop_on_busy_comfyui_interrupts_running_prompt_frees_card_and_keeps_queued_jobs(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=lambda ev: wakes.append(ev))
    contender = whisper()
    waiter_entered = asyncio.Event()
    contender_release = asyncio.Event()

    async def contender_run():
        async with contender.lease.use("dictation", wait_s=BOUND):
            waiter_entered.set()
            await contender_release.wait()

    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job1 = _make_job("render_1.json", turn_id="turn-1")
        job2 = _make_job("render_2.json", turn_id="turn-2")
        await coord.enqueue(job1)
        await until(lambda: job1.state == "running" and bool(job1.prompt_id))

        # Queue job2 AND stand a waiting card holder in line behind busy ComfyUI.
        await coord.enqueue(job2)
        contender_task = asyncio.create_task(contender_run())
        await asyncio.sleep(0.02)
        assert not waiter_entered.is_set()

        # Non-forced stop still refuses with LeaseBusy.
        busy_resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", force=False
        )
        assert busy_resp["status"] == "error"
        assert "busy with" in busy_resp["message"]
        assert server.interrupt_requests == []
        assert job1.state == "running"

        # Confirm Stop (force=True) interrupts prompt_id, frees card, and hands card to waiter.
        stop_resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", force=True
        )
        assert stop_resp["status"] == "success", stop_resp
        assert server.interrupt_requests == [{"prompt_id": job1.prompt_id}]
        assert len(server.free_requests) >= 1

        # Next card waiter acquires the card immediately before job2 can run.
        await asyncio.wait_for(waiter_entered.wait(), BOUND)
        assert job1.state == "cancelled"
        assert job1.cancelled_by == "owner"
        assert job1.external_cancel is False
        assert job2.state == "queued"
        assert len(server.prompt_requests) == 1

        # Waiter finishes and releases card -> queued job2 is preserved and runs normally.
        contender_release.set()
        await asyncio.wait_for(contender_task, BOUND)
        await until(lambda: job2.state == "running" and bool(job2.prompt_id))
        server.queue_running.clear()
        server.history[job2.prompt_id] = {
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {},
        }
        await until(lambda: job2.state == "done")
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_owner_stop_wakes_agent_with_job_interrupted_naming_owner_stop(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=lambda ev: wakes.append(ev))
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job1 = _make_job("render_1.json", turn_id="turn-1")
        job2 = _make_job("render_2.json", turn_id="turn-2")
        await coord.enqueue(job1)
        await until(lambda: job1.state == "running" and bool(job1.prompt_id))
        await coord.enqueue(job2)

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "success", resp
        await until(lambda: len(wakes) == 1)
        await asyncio.sleep(0.05)
        assert len(wakes) == 1

        ev = wakes[0]
        assert ev.reason == "job_interrupted"
        assert ev.jobs[0].job_id == job1.job_id
        assert ev.jobs[0].cancelled_by == "owner"
        assert "stopped by the owner" in ev.text
        assert "cancelled by the owner" in ev.text
        assert "Do not re-submit it automatically" in ev.text
        assert job2.job_id in [j.job_id for j in ev.remaining_jobs]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_idle_comfyui_still_stops_without_interrupt(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("idle_warm.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))
        server.queue_running.clear()
        server.history[job.prompt_id] = {
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {},
        }
        await until(lambda: job.state == "done")
        assert coord.card_lease.granted is True
        assert not coord.card_lease._busy_for_the_card(coord.card_lease.state)

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", force=True
        )
        assert resp["status"] == "success", resp
        assert server.interrupt_requests == []
        assert len(server.free_requests) >= 1
        assert coord.card_lease.granted is False
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_stop_while_submitting_cancels_before_post_prompt(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=lambda ev: wakes.append(ev))
    val_entered = asyncio.Event()
    val_release = asyncio.Event()

    async def slow_validate(_client, _api_url, _workflow, allow_fetch=True, **_kw):
        if coord._active_job is not None:
            val_entered.set()
            await val_release.wait()
        return None, None

    monkeypatch.setattr(cf, "validate_graph_live", slow_validate)
    contender = whisper()
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("before_prompt.json")
        await coord.enqueue(job)
        await asyncio.wait_for(val_entered.wait(), BOUND)

        stop_task = asyncio.create_task(
            CoreService.stop_local_engine(SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True)
        )
        await until(lambda: job._owner_stop_requested)
        val_release.set()

        resp = await asyncio.wait_for(stop_task, BOUND)
        assert resp["status"] == "success", resp
        assert server.prompt_requests == []
        assert server.interrupt_requests == []
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is False

        async with contender.lease.use("after-cancel", wait_s=BOUND):
            assert contender.lease.granted is True

        await until(lambda: len(wakes) == 1)
        assert wakes[0].reason == "job_interrupted"
        assert wakes[0].jobs[0].cancelled_by == "owner"
    finally:
        val_release.set()
        await coord.shutdown()


@pytest.mark.asyncio
async def test_forced_stop_refuses_outside_browser_comfyui_job(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.queue_running = [[0, "ext-1", {}, {"client_id": "browser-ui"}, []]]
    coord = _coordinator(
        monkeypatch, server, vram_free_fn=lambda while_stopping=False: None
    )
    coord._queue_poll_s_override = 0.02
    coord._api_url_fn = lambda: LOCAL_URL
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        coord.start_outside_watch()
        await until(lambda: coord.outside_jobs_view()["holds_the_card"])

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        assert "not queued through DPC" in resp["message"]
        assert server.interrupt_requests == []
        assert coord.card_lease.granted is True
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_stop_while_post_prompt_in_flight_interrupts_once_prompt_id_known(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.prompt_entered = asyncio.Event()
    server.prompt_gate = asyncio.Event()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("inflight_prompt.json")
        await coord.enqueue(job)
        await asyncio.wait_for(server.prompt_entered.wait(), BOUND)

        stop_task = asyncio.create_task(
            CoreService.stop_local_engine(SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True)
        )
        await until(lambda: job._owner_stop_requested)
        server.prompt_gate.set()

        resp = await asyncio.wait_for(stop_task, BOUND)
        assert resp["status"] == "success", resp
        assert len(server.prompt_requests) == 1
        assert len(server.interrupt_requests) >= 1
        assert server.interrupt_requests[-1]["prompt_id"] == job.prompt_id
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is False
    finally:
        if server.prompt_gate is not None:
            server.prompt_gate.set()
        await coord.shutdown()


@pytest.mark.asyncio
async def test_pending_dpc_prompt_in_comfyui_queue_uses_queue_delete_and_preserves_outside_render(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.enqueue_as_pending = True
    server.queue_running = [[0, "outside-1", {}, {"client_id": "browser-ui"}, []]]
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("pending_behind_outside.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))
        assert any(r[1] == job.prompt_id for r in server.queue_pending)

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        # Pending DPC prompt was deleted from ComfyUI's queue without touching the running outside render;
        # the card stays held while ComfyUI still runs outside-1.
        assert resp["status"] == "error"
        assert server.queue_delete_requests == [{"delete": [job.prompt_id]}]
        assert server.interrupt_requests == []
        assert [r[1] for r in server.queue_running] == ["outside-1"]
        assert server.queue_pending == []
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is True

        # Once the outside render ends, Stop frees the idle card.
        server.queue_running.clear()
        resp2 = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp2["status"] == "success", resp2
        assert coord.card_lease.granted is False
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_pending_dpc_prompt_deleted_on_next_poll_when_interrupt_landed_before_start(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.enqueue_as_pending = True
    server.prompt_entered = asyncio.Event()
    server.prompt_gate = asyncio.Event()
    coord = _coordinator(monkeypatch, server)
    coord._poll_s = 0.02
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("pending_after_prompt.json")
        await coord.enqueue(job)
        await asyncio.wait_for(server.prompt_entered.wait(), BOUND)

        stop_task = asyncio.create_task(
            CoreService.stop_local_engine(
                SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
            )
        )
        await until(lambda: job._owner_stop_requested)
        server.prompt_gate.set()

        resp = await asyncio.wait_for(stop_task, BOUND)
        assert resp["status"] == "success", resp
        assert any(job.prompt_id in req.get("delete", []) for req in server.queue_delete_requests)
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is False
    finally:
        if server.prompt_gate is not None:
            server.prompt_gate.set()
        await coord.shutdown()


@pytest.mark.asyncio
async def test_forced_stop_refuses_comfyui_below_prompt_interrupt_version_floor(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.comfyui_version = "0.3.56"
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("old_comfyui.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        assert "0.3.57" in resp["message"]
        assert server.interrupt_requests == []
        assert job.state == "running"
        assert job._owner_stop_requested is False
        assert coord.card_lease.granted is True
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_forced_stop_checks_outside_jobs_before_interrupting_dpc_job(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("dpc_beside_outside.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        coord._outside_jobs = [{"prompt_id": "browser-1", "where": "running", "client_id": "browser-ui"}]
        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        assert "not queued through DPC" in resp["message"]
        assert server.interrupt_requests == []
        assert server.queue_delete_requests == []
        assert job.state == "running"
        assert job._owner_stop_requested is False
    finally:
        coord._outside_jobs = []
        await coord.shutdown()


@pytest.mark.asyncio
async def test_comfyui_submit_waiting_on_validation_reports_owner_stop_and_skips_duplicate_wake(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    server = _InterruptAwareComfyServer()
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=lambda ev: wakes.append(ev))
    val_entered = asyncio.Event()
    val_release = asyncio.Event()

    async def slow_validate(_client, _api_url, _workflow, allow_fetch=True, **_kw):
        if coord._active_job is not None:
            val_entered.set()
            await val_release.wait()
        return None, None

    async def ready_server(_url: str):
        return SimpleNamespace(state="running", message="")

    from dpc_client_core.dpc_agent import owner_approval

    monkeypatch.setattr(owner_approval, "may_run_owner_tool", lambda _ctx: True)
    monkeypatch.setattr(cf, "validate_graph_live", slow_validate)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", ready_server)
    try:
        loop = asyncio.get_running_loop()
        base_mod.bind_owner_loop(loop)
        agent_root = tmp_path / "agent_forge"
        agent_root.mkdir(exist_ok=True)
        ctx = SimpleNamespace(
            agent_root=agent_root,
            agent_event_loop=loop,
            agent_id="agent_forge",
            conversation_id="chat-1",
            turn_id="turn-submit-stop",
            turn_stop_event=None,
            turn_kill_event=None,
        )
        submit_task = asyncio.create_task(
            asyncio.to_thread(
                cf.comfyui_submit,
                ctx,
                workflow_json=dict(WORKFLOW),
                api_url=LOCAL_URL,
            )
        )
        await asyncio.wait_for(val_entered.wait(), BOUND)

        stop_task = asyncio.create_task(
            CoreService.stop_local_engine(
                SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
            )
        )
        await until(lambda: coord._active_job is not None and coord._active_job._owner_stop_requested)
        val_release.set()

        stop_resp = await asyncio.wait_for(stop_task, BOUND)
        answer = await asyncio.wait_for(submit_task, BOUND)
        assert stop_resp["status"] == "success", stop_resp
        assert "Cancelled by the owner" in answer
        assert "The owner stopped this ComfyUI render from DPC" in answer
        assert "Do not re-submit it automatically" in answer
        await until(lambda: coord._worker_task is None and not coord._waking_keys)
        assert wakes == []
    finally:
        val_release.set()
        await coord.shutdown()


@pytest.mark.asyncio
async def test_failed_stop_rearms_idle_unload_timer_when_card_remains_held(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.free_status_code = 500
    coord = _coordinator(monkeypatch, server)
    set_comfyui_idle_unload_source(lambda: 30.0)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("rearm_idle.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        assert coord.card_lease.granted is True
        await until(lambda: coord._idle_task is not None)
    finally:
        await coord.shutdown()


def test_mixed_failed_and_owner_stopped_wake_keeps_do_not_resubmit():
    ev = ComfyUIWakeEvent(
        agent_id="agent_forge",
        conversation_id="chat-1",
        reason="job_failed",
        jobs=[
            ComfyUIWakeJobSummary(
                job_id="comfy_fail",
                prompt_id="pid-fail",
                workflow_label="fail.json",
                effective_params_note="",
                state="failed",
                error="oom",
            ),
            ComfyUIWakeJobSummary(
                job_id="comfy_stop",
                prompt_id="pid-stop",
                workflow_label="stop.json",
                effective_params_note="",
                state="cancelled",
                cancelled_by="owner",
            ),
        ],
        remaining_jobs=[],
        vram_cleared=True,
    )
    text = format_comfyui_wake_prompt(ev)
    assert "comfyui_diagnose" in text
    assert "Do not re-submit it automatically" in text


@pytest.mark.asyncio
async def test_non_comfyui_holders_ignore_or_refuse_force_stop(monkeypatch: pytest.MonkeyPatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    w = whisper("turbo-test")
    m = music("yue2-test")
    w_hold = asyncio.Event()
    m_hold = asyncio.Event()

    async with w.lease.use("dictation", wait_s=BOUND):
        resp_w = await CoreService.stop_local_engine(
            SimpleNamespace(), w.lease.alias, timeout=BOUND, force=True
        )
        assert resp_w["status"] == "error"
        assert "busy with" in resp_w["message"]
        assert w.lease.granted is True
    card_lease._CARD_LEASES.pop(w.lease.alias, None)

    async with m.lease.use("song", wait_s=BOUND):
        resp_m = await CoreService.stop_local_engine(
            SimpleNamespace(), m.lease.alias, timeout=BOUND, force=True
        )
        assert resp_m["status"] == "error"
        assert "busy with" in resp_m["message"]
        assert m.lease.granted is True
    card_lease._CARD_LEASES.pop(m.lease.alias, None)

    stopped_by_hand: List[tuple] = []

    async def fake_stop_by_hand(supervisor, *, timeout=None, reopen=True):
        stopped_by_hand.append((supervisor, timeout, reopen))
        return None

    from dpc_client_core.providers import llamacpp_server_provider as lsp

    monkeypatch.setattr(lsp, "stop_by_hand", fake_stop_by_hand)
    monkeypatch.setattr(lsp, "take_card_queue_place", lambda _alias: None)
    sup = SimpleNamespace(ENGINE="strata")
    _ACTIVE_SUPERVISORS["strata-test"] = sup
    try:
        resp_s = await CoreService.stop_local_engine(
            SimpleNamespace(), "strata-test", timeout=2.5, force=True
        )
        assert resp_s["status"] == "success", resp_s
        assert stopped_by_hand == [(sup, 2.5, True)]
    finally:
        _ACTIVE_SUPERVISORS.pop("strata-test", None)
        w_hold.set()
        m_hold.set()


@pytest.mark.asyncio
async def test_two_concurrent_forced_stops_serialize_cleanly(monkeypatch: pytest.MonkeyPatch):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("concurrent_stop.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        r1, r2 = await asyncio.gather(
            CoreService.stop_local_engine(
                SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
            ),
            CoreService.stop_local_engine(
                SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
            ),
        )
        assert r1["status"] == "success", r1
        assert r2["status"] == "success", r2
        assert len(server.interrupt_requests) == 1
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is False
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_ignored_interrupt_timeout_resets_stop_flags_and_resumes_job(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.on_interrupt = lambda _pid, _srv: None
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("ignored_interrupt.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=0.15, force=True
        )
        assert resp["status"] == "error"
        assert coord._owner_stop_in_progress is False
        assert job._owner_stop_requested is False
        assert job.state == "running"

        server.queue_running.clear()
        server.history[job.prompt_id] = {
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {},
        }
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()


def test_job_from_dict_without_cancelled_by_loads_with_none():
    restored = ComfyUIJob.from_persisted_dict(
        {
            "job_id": "comfy_legacy_1",
            "api_url": LOCAL_URL,
            "workflow_api": WORKFLOW,
            "workflow_label": "legacy.json",
            "state": "cancelled",
            "external_cancel": True,
        }
    )
    assert restored is not None
    assert restored.cancelled_by is None
    assert restored.external_cancel is True


@pytest.mark.parametrize(
    ("version", "stats_status", "stats_timeout", "should_stop"),
    [
        ("0.38.2", 200, False, True),
        ("v0.3.57", 200, False, True),
        ("0.4", 200, False, True),
        ("0.10.0", 200, False, True),
        ("0.3.57-rc1", 200, False, True),
        ("0.3.56", 200, False, False),
        ("0.3", 200, False, False),
        ("", 200, False, False),
        (None, 200, False, False),
        ("0.38.2", 404, False, False),
        ("0.38.2", 200, True, False),
    ],
)
@pytest.mark.asyncio
async def test_prompt_interrupt_version_floor_matrix(
    monkeypatch: pytest.MonkeyPatch,
    version: Any,
    stats_status: int,
    stats_timeout: bool,
    should_stop: bool,
):
    server = _InterruptAwareComfyServer()
    server.comfyui_version = version
    server.system_stats_status = stats_status
    server.system_stats_timeout = stats_timeout
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("version_check.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        if should_stop:
            assert resp["status"] == "success", resp
            assert len(server.interrupt_requests) == 1
            assert job.state == "cancelled"
            assert job.cancelled_by == "owner"
        else:
            assert resp["status"] == "error", resp
            assert server.interrupt_requests == []
            assert job.state == "running"
            assert job._owner_stop_requested is False
    finally:
        await coord.shutdown()


@pytest.mark.parametrize("mode", ["running_interrupt", "pending_delete"])
@pytest.mark.asyncio
async def test_comfyui_wait_in_flight_reports_owner_stop_without_duplicate_wake(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
):
    from dpc_client_core.dpc_agent import owner_approval

    server = _InterruptAwareComfyServer()
    if mode == "pending_delete":
        server.enqueue_as_pending = True
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=lambda ev: wakes.append(ev))
    hist_checked = asyncio.Event()
    real_make = server.make_client()

    async def instrumented_handler(request: httpx.Request) -> httpx.Response:
        path = urlparse(str(request.url)).path
        resp = await real_make._transport.handle_async_request(request)
        if path.startswith("/history/"):
            hist_checked.set()
        return httpx.Response(resp.status_code, headers=resp.headers, content=resp.read())

    monkeypatch.setattr(owner_approval, "may_run_owner_tool", lambda _ctx: True)
    try:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(instrumented_handler), trust_env=False
        )
        monkeypatch.setattr(cf, "_get_client", lambda: client)
        coord._client_getter = lambda: client

        loop = asyncio.get_running_loop()
        base_mod.bind_owner_loop(loop)
        agent_root = tmp_path / "agent_forge"
        agent_root.mkdir(exist_ok=True)
        job = _make_job(f"wait_{mode}.json", turn_id=f"turn-wait-{mode}")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        ctx = SimpleNamespace(
            agent_root=agent_root,
            agent_event_loop=loop,
            agent_id="agent_forge",
            conversation_id="chat-1",
            turn_id=f"turn-wait-{mode}",
            turn_stop_event=None,
            turn_kill_event=None,
        )
        wait_task = asyncio.create_task(
            asyncio.to_thread(
                cf.comfyui_wait,
                ctx,
                prompt_id=job.job_id,
                api_url=LOCAL_URL,
                timeout=BOUND,
            )
        )
        await until(lambda: job.active_waiters == 1)
        hist_checked.clear()
        await asyncio.wait_for(hist_checked.wait(), BOUND)

        stop_resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert stop_resp["status"] == "success", stop_resp
        answer = await asyncio.wait_for(wait_task, BOUND)
        assert "Cancelled by the owner" in answer
        assert "The owner stopped this ComfyUI render from DPC" in answer
        assert "Do not re-submit it automatically" in answer
        assert "disappeared" not in answer.lower()
        assert job.cancelled_by == "owner"
        assert job.external_cancel is False
        assert "Do not re-submit it automatically" in (cf._terminal_job_message(job) or "")

        await until(lambda: coord._worker_task is None and not coord._waking_keys)
        assert wakes == []
    finally:
        await coord.shutdown()
        await real_make.aclose()


@pytest.mark.asyncio
async def test_late_landing_interrupt_after_timeout_keeps_owner_attribution(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.on_interrupt = lambda _pid, _srv: None
    wakes: List[ComfyUIWakeEvent] = []
    coord = _coordinator(monkeypatch, server, wake_handler=lambda ev: wakes.append(ev))
    coord._poll_s = 0.02
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("late_interrupt.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=0.1, force=True
        )
        assert resp["status"] == "error"
        assert job._owner_stop_requested is False
        assert job._owner_stop_sent is True
        assert len(server.interrupt_requests) == 1

        # Wait a couple of polls and confirm no more interrupts are sent while waiting after timeout.
        await asyncio.sleep(0.06)
        assert len(server.interrupt_requests) == 1

        # Late interrupt arrives in ComfyUI and writes execution_interrupted.
        pid = job.prompt_id
        server.queue_running.clear()
        server.history[pid] = {
            "status": {
                "status_str": "error",
                "completed": False,
                "messages": [["execution_interrupted", {"prompt_id": pid}]],
            },
            "outputs": {},
        }
        await until(lambda: job.state == "cancelled")
        assert job.cancelled_by == "owner"
        assert job.external_cancel is False
        await until(lambda: len(wakes) == 1)
        assert wakes[0].reason == "job_interrupted"
        assert "Do not re-submit it automatically" in wakes[0].text
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_next_poll_catches_pending_to_running_transition_and_interrupts_once(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.enqueue_as_pending = True

    def promote_on_delete(delete_ids: List[str], srv: _InterruptAwareComfyServer) -> None:
        # Simulate race: between GET /queue and POST /queue delete, ComfyUI moved it to running.
        moved = [r for r in srv.queue_pending if str(r[1]) in set(delete_ids)]
        srv.queue_pending = [r for r in srv.queue_pending if str(r[1]) not in set(delete_ids)]
        srv.queue_running.extend(moved)

    server.on_queue_delete = promote_on_delete
    interrupt_gate = asyncio.Event()

    def deferred_interrupt(_pid: Optional[str], _srv: _InterruptAwareComfyServer) -> None:
        interrupt_gate.set()

    server.on_interrupt = deferred_interrupt
    coord = _coordinator(monkeypatch, server)
    coord._poll_s = 0.02
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("pending_to_running.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        stop_task = asyncio.create_task(
            CoreService.stop_local_engine(
                SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
            )
        )
        # First delete missed (prompt became running); next poll sees queue_running and interrupts ONCE.
        await asyncio.wait_for(interrupt_gate.wait(), BOUND)
        await asyncio.sleep(0.08)
        assert len(server.interrupt_requests) == 1

        pid = job.prompt_id
        server.queue_running.clear()
        server.history[pid] = {
            "status": {
                "status_str": "error",
                "completed": False,
                "messages": [["execution_interrupted", {"prompt_id": pid}]],
            },
            "outputs": {},
        }
        resp = await asyncio.wait_for(stop_task, BOUND)
        assert resp["status"] == "success", resp
        assert len(server.interrupt_requests) == 1
        assert job.cancelled_by == "owner"
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_atomic_jobs_cancel_endpoint_stops_prompt_without_legacy_interrupt(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.comfyui_version = "0.38.2"
    server.support_jobs_cancel = True
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("atomic_cancel.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "success", resp
        assert server.job_cancel_requests == [job.prompt_id]
        assert server.interrupt_requests == []
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is False
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_stop_during_ambiguous_prompt_recovery_interrupts_matched_prompt(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    coord._poll_s = 0.02
    prompt_seen = asyncio.Event()
    recover_gate = asyncio.Event()
    real_client = server.make_client()

    class _AmbiguousClient:
        async def post(self, url: str, **kw: Any) -> httpx.Response:
            if url.endswith("/prompt"):
                body = kw.get("json") or {}
                pid = body.get("prompt_id")
                server.queue_running.append(
                    [0, pid, body.get("prompt", {}), {"client_id": body.get("client_id")}, []]
                )
                prompt_seen.set()
                await recover_gate.wait()
                raise httpx.ReadTimeout("ambiguous timeout")
            return await real_client.post(url, **kw)

        async def get(self, url: str, **kw: Any) -> httpx.Response:
            return await real_client.get(url, **kw)

    try:
        amb_client = _AmbiguousClient()
        coord._client_getter = lambda: amb_client
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("ambiguous_recovery.json")
        await coord.enqueue(job)
        await asyncio.wait_for(prompt_seen.wait(), BOUND)

        stop_task = asyncio.create_task(
            CoreService.stop_local_engine(
                SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
            )
        )
        await until(lambda: job._owner_stop_requested)
        recover_gate.set()

        resp = await asyncio.wait_for(stop_task, BOUND)
        assert resp["status"] == "success", resp
        assert len(server.interrupt_requests) == 1
        assert server.interrupt_requests[0]["prompt_id"] == job.prompt_id
        assert job.state == "cancelled"
        assert job.cancelled_by == "owner"
        assert coord.card_lease.granted is False
    finally:
        recover_gate.set()
        await coord.shutdown()
        await real_client.aclose()


@pytest.mark.asyncio
async def test_outside_watch_on_refuses_pending_dpc_prompt_behind_outside_render(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    server.queue_running = [[0, "ext-run", {}, {"client_id": "browser-ui"}, []]]
    coord = _coordinator(
        monkeypatch, server, vram_free_fn=lambda while_stopping=False: None
    )
    coord._queue_poll_s_override = 0.02
    coord._api_url_fn = lambda: LOCAL_URL
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        coord.start_outside_watch()
        await until(lambda: coord.outside_jobs_view()["holds_the_card"])

        job = _make_job("pending_under_outside_watch.json")
        job.prompt_id = "dpc-pending-1"
        job.requested_prompt_id = "dpc-pending-1"
        server.queue_pending = [[1, "dpc-pending-1", {}, {"client_id": f"dpc:{job.job_id}"}, []]]

        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        msg = resp["message"]
        assert "not queued through DPC" in msg
        assert msg.lower().count("not queued through dpc") == 1
        assert server.queue_delete_requests == []
        assert server.interrupt_requests == []
    finally:
        await coord.shutdown()


def test_wake_text_mixing_owner_stop_and_external_cancel():
    ev = ComfyUIWakeEvent(
        agent_id="agent_forge",
        conversation_id="chat-1",
        reason="job_interrupted",
        jobs=[
            ComfyUIWakeJobSummary(
                job_id="comfy_ext",
                prompt_id="pid-ext",
                workflow_label="ext.json",
                effective_params_note="",
                state="cancelled",
                error="Workflow execution interrupted in ComfyUI.",
                cancelled_by=None,
            ),
            ComfyUIWakeJobSummary(
                job_id="comfy_own",
                prompt_id="pid-own",
                workflow_label="own.json",
                effective_params_note="",
                state="cancelled",
                cancelled_by="owner",
            ),
        ],
        remaining_jobs=[],
        vram_cleared=True,
    )
    text = format_comfyui_wake_prompt(ev)
    assert "interrupted or stopped by the owner" in text
    assert "cancelled by the owner (Stop ComfyUI)" in text
    assert "Workflow execution interrupted in ComfyUI." in text
    assert "Do not re-submit it automatically" in text


@pytest.mark.asyncio
async def test_n5_queue_get_failure_with_old_version_sends_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("n5_old_version.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        server.queue_get_status = 500
        server.comfyui_version = "0.3.56"
        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        assert "0.3.57" in resp["message"]
        assert server.queue_delete_requests == []
        assert server.interrupt_requests == []
        assert job.state == "running"
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_n6a_outside_job_arriving_after_dpc_stop_reports_dpc_was_stopped(
    monkeypatch: pytest.MonkeyPatch,
):
    server = _InterruptAwareComfyServer()
    coord = _coordinator(monkeypatch, server)
    try:
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        job = _make_job("dpc_then_outside.json")
        await coord.enqueue(job)
        await until(lambda: job.state == "running" and bool(job.prompt_id))

        def inject_outside(_pid: Optional[str], srv: _InterruptAwareComfyServer) -> None:
            srv.queue_running = [[0, "browser-after", {}, {"client_id": "browser-ui"}, []]]
            pid = job.prompt_id
            srv.history[pid] = {
                "status": {
                    "status_str": "error",
                    "completed": False,
                    "messages": [["execution_interrupted", {"prompt_id": pid}]],
                },
                "outputs": {},
            }
            coord._outside_jobs = [
                {"prompt_id": "browser-after", "where": "running", "client_id": "browser-ui"}
            ]

        server.on_interrupt = inject_outside
        resp = await CoreService.stop_local_engine(
            SimpleNamespace(), "external:comfyui-local", timeout=BOUND, force=True
        )
        assert resp["status"] == "error"
        msg = resp["message"]
        assert "DPC's ComfyUI render was stopped" in msg
        assert "not queued through DPC" in msg
        assert msg.lower().count("not queued through dpc") == 1
    finally:
        coord._outside_jobs = []
        await coord.shutdown()
