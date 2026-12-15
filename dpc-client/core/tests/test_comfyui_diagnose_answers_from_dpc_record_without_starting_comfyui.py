"""comfyui_diagnose answers from DPC's saved job record without starting ComfyUI.

Covers COMFYUI-DIAGNOSE-AFTER-THE-IDLE-STOP-STARTS-COMFYUI-AND-STILL-HAS-NO-HISTORY-OF-THE-JOB:
1. Finished (`done`) DPC job diagnosed by `job_id` or `prompt_id` after idle stop
   (`ConnectError`): returns status, duration, outputs from DPC's saved record and never
   calls `_start_comfyui_if_down`.
2. Failed (`failed`) DPC job diagnosed after idle stop (`ConnectError`): returns
   `failed_node`, `exception_type`, `exception`, `duration`, `error`, and starts nothing.
3. Restarted ComfyUI returning `{}` on `/history/{prompt_id}`: falls back to DPC's saved
   record for known jobs (by `job_id` or `prompt_id`), states ComfyUI had no history,
   and still includes server logs for single-node owners (withheld beside another node).
4. Unknown `prompt_id` when ComfyUI is stopped (`ConnectError`): returns the unreachable
   refusal stating DPC has no saved record and ComfyUI was not started.
5. Empty `prompt_id=""` when ComfyUI is stopped (`ConnectError`): uses the latest finished
   DPC job on that `api_url` if present, or refuses without starting ComfyUI if none.
6. Job that failed before ComfyUI assigned a `prompt_id` (`job.prompt_id is None`):
   diagnoses directly from DPC's saved record without starting ComfyUI.
7. Persistence round-trip (`to_persisted_dict` -> `from_persisted_dict`) preserves
   diagnostic fields (`execution_duration_s`, `failed_node_id`, `failed_node_type`,
   `exception_type`, `exception_message`) while stripping raw inputs/outputs/traceback.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import List

import httpx
import pytest

from dpc_client_core.dpc_agent.agent import OWNER_TURN
from dpc_client_core.dpc_agent.loop import is_a_refusal_result
from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.managers import comfyui_card as comfyui_card_mod
from dpc_client_core.managers.comfyui_card import ComfyUIJob, new_comfyui_job
from tests._card_lease_helpers import until
from tests.test_comfyui_card_queue_and_swap import (  # noqa: F401  (autouse fixture)
    _install_coordinator,
    _isolated_card_env,
    _make_ctx,
)


def _forbid_start(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    calls: List[str] = []

    async def boom(api_url: str):
        calls.append(api_url)
        raise AssertionError(f"comfyui_diagnose must not start ComfyUI ({api_url})")

    monkeypatch.setattr(cf, "_start_comfyui_if_down", boom)
    return calls


def _down_client() -> httpx.AsyncClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(refuse), trust_env=False)


@pytest.mark.asyncio
async def test_diagnose_done_job_after_idle_stop_uses_dpc_record_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)
    seen_urls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(request.url.path)
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "p-done-1"})
        if request.url.path == "/history/p-done-1":
            return httpx.Response(
                200,
                json={
                    "p-done-1": {
                        "status": {
                            "status_str": "success",
                            "completed": True,
                            "messages": [
                                ["execution_start", {"timestamp": 1_000_000}],
                                ["execution_success", {"timestamp": 1_012_500}],
                            ],
                        },
                        "outputs": {
                            "9": {"images": [{"filename": "render_00001_.png", "subfolder": "dpc"}]},
                        },
                    }
                },
            )
        return httpx.Response(200, json={"queue_running": [], "queue_pending": []})

    live_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    coord, _ = _install_coordinator(
        monkeypatch,
        live_client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    try:
        job = new_comfyui_job(
            cf.DEFAULT_API_URL,
            {"1": {"class_type": "KSampler", "inputs": {}}},
            workflow_label="txt2img_fast",
            agent_id="agent-a",
            conversation_id="chat-1",
            wake_requested=False,
        )
        await coord.enqueue(job)
        await until(lambda: job.state == "done")
    finally:
        await live_client.aclose()

    # Now ComfyUI has stopped after idle timeout.
    down_client = _down_client()
    monkeypatch.setattr(cf, "_get_client", lambda: down_client)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        for query in (job.job_id, "p-done-1"):
            out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, query)
            assert start_calls == []
            assert not is_a_refusal_result("comfyui_diagnose", out), out
            assert "DPC saved job record" in out
            assert "not started" in out
            assert job.job_id in out
            assert "p-done-1" in out
            assert "done (success)" in out
            assert "duration=12.50s" in out
            assert "render_00001_.png" in out
            assert "txt2img_fast" in out
    finally:
        await coord.shutdown()
        await down_client.aclose()


@pytest.mark.asyncio
async def test_diagnose_failed_job_after_idle_stop_reports_node_and_exception_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "p-fail-1"})
        if request.url.path == "/history/p-fail-1":
            return httpx.Response(
                200,
                json={
                    "p-fail-1": {
                        "status": {
                            "status_str": "error",
                            "completed": False,
                            "messages": [
                                ["execution_start", {"timestamp": 2_000_000}],
                                [
                                    "execution_error",
                                    {
                                        "timestamp": 2_004_250,
                                        "node_id": "12",
                                        "node_type": "SaveVideo",
                                        "exception_type": "KeyError",
                                        "exception_message": "missing required input format",
                                        "current_inputs": {"secret_prompt": ["DO_NOT_SAVE"]},
                                        "traceback": ["secret_traceback_line"],
                                    },
                                ],
                            ],
                        },
                        "outputs": {},
                    }
                },
            )
        return httpx.Response(200, json={"queue_running": [], "queue_pending": []})

    live_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    coord, _ = _install_coordinator(
        monkeypatch,
        live_client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    try:
        job = new_comfyui_job(
            cf.DEFAULT_API_URL,
            {"1": {"class_type": "SaveVideo", "inputs": {}}},
            workflow_label="wan_video",
            agent_id="agent-a",
            conversation_id="chat-1",
            wake_requested=False,
        )
        await coord.enqueue(job)
        await until(lambda: job.state == "failed")
    finally:
        await live_client.aclose()

    down_client = _down_client()
    monkeypatch.setattr(cf, "_get_client", lambda: down_client)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, job.job_id)
        assert start_calls == []
        assert not is_a_refusal_result("comfyui_diagnose", out), out
        assert "DPC saved job record" in out
        assert "failed (error)" in out
        assert "duration=4.25s" in out
        assert "failed_node=12 (SaveVideo)" in out
        assert "exception_type=KeyError" in out
        assert "exception=missing required input format" in out
        assert "\nerror=" not in out
        assert "DO_NOT_SAVE" not in out
        assert "secret_traceback_line" not in out
    finally:
        await coord.shutdown()
        await down_client.aclose()


@pytest.mark.asyncio
async def test_diagnose_after_comfyui_restart_falls_back_to_dpc_record_and_fetches_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)
    history_paths: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/history"):
            history_paths.append(request.url.path)
            return httpx.Response(200, json={})
        if request.url.path == "/internal/logs":
            return httpx.Response(200, text="Server started cleanly\n")
        return httpx.Response(200, json={})

    restarted_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    coord, _ = _install_coordinator(
        monkeypatch,
        restarted_client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    job = ComfyUIJob(
        job_id="comfy_1234567890ab",
        api_url=cf.DEFAULT_API_URL,
        workflow_api={},
        workflow_label="ltx_clip",
        effective_params_note="",
        agent_id="agent-a",
        conversation_id="chat-1",
        turn_id="turn-1",
        state="done",
        prompt_id="p-restarted-99",
        outputs=["clip_00001_.mp4"],
        execution_duration_s=42.0,
        started_at=1000.0,
        finished_at=1042.0,
    )
    coord._jobs_by_id[job.job_id] = job
    coord._jobs_by_prompt[job.prompt_id] = job

    monkeypatch.setattr(cf, "_get_client", lambda: restarted_client)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, job.job_id, True)
        assert start_calls == []
        # Looked up ComfyUI's prompt_id (not raw job_id) first.
        assert history_paths == ["/history/p-restarted-99"]
        assert "DPC saved job record" in out
        assert "ComfyUI has no history for this prompt" in out
        assert "done (success)" in out
        assert "duration=42.00s" in out
        assert "clip_00001_.mp4" in out
        assert "Server started cleanly" in out
    finally:
        await coord.shutdown()
        await restarted_client.aclose()


@pytest.mark.asyncio
async def test_diagnose_unknown_prompt_when_comfyui_down_refuses_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)
    down_client = _down_client()
    coord, _ = _install_coordinator(
        monkeypatch,
        down_client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    monkeypatch.setattr(cf, "_get_client", lambda: down_client)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, "unknown-prompt-id")
        assert start_calls == []
        assert is_a_refusal_result("comfyui_diagnose", out), out
        assert "no saved record" in out
        assert "was not started" in out
    finally:
        await coord.shutdown()
        await down_client.aclose()


@pytest.mark.asyncio
async def test_diagnose_empty_prompt_when_comfyui_down_uses_latest_finished_dpc_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)
    down_client = _down_client()
    coord, _ = _install_coordinator(
        monkeypatch,
        down_client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    older = ComfyUIJob(
        job_id="comfy_aaaaaaaaaaaa",
        api_url=cf.DEFAULT_API_URL,
        workflow_api={},
        workflow_label="older_wf",
        effective_params_note="",
        agent_id="agent-a",
        conversation_id="chat-1",
        turn_id="turn-1",
        state="done",
        prompt_id="p-older",
        outputs=["old.png"],
        finished_at=100.0,
    )
    newer = ComfyUIJob(
        job_id="comfy_bbbbbbbbbbbb",
        api_url=cf.DEFAULT_API_URL,
        workflow_api={},
        workflow_label="newer_wf",
        effective_params_note="",
        agent_id="agent-a",
        conversation_id="chat-1",
        turn_id="turn-2",
        state="failed",
        prompt_id="p-newer",
        error="CUDA out of memory",
        failed_node_id="3",
        failed_node_type="KSampler",
        exception_type="OutOfMemoryError",
        exception_message="CUDA out of memory",
        finished_at=200.0,
    )
    for j in (older, newer):
        coord._jobs_by_id[j.job_id] = j
        coord._jobs_by_prompt[j.prompt_id] = j

    monkeypatch.setattr(cf, "_get_client", lambda: down_client)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, "")
        assert start_calls == []
        assert not is_a_refusal_result("comfyui_diagnose", out), out
        assert "comfy_bbbbbbbbbbbb" in out
        assert "newer_wf" in out
        assert "OutOfMemoryError" in out
        assert "older_wf" not in out
    finally:
        await coord.shutdown()
        await down_client.aclose()


@pytest.mark.asyncio
async def test_diagnose_job_without_prompt_id_reports_dpc_record_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)
    down_client = _down_client()
    coord, _ = _install_coordinator(
        monkeypatch,
        down_client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    job = ComfyUIJob(
        job_id="comfy_cccccccccccc",
        api_url=cf.DEFAULT_API_URL,
        workflow_api={},
        workflow_label="bad_submit",
        effective_params_note="",
        agent_id="agent-a",
        conversation_id="chat-1",
        turn_id="turn-3",
        state="failed",
        prompt_id=None,
        error="ComfyUI rejected workflow (HTTP 400): prompt_outputs_failed_validation",
        finished_at=300.0,
    )
    coord._jobs_by_id[job.job_id] = job

    monkeypatch.setattr(cf, "_get_client", lambda: down_client)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, job.job_id)
        assert start_calls == []
        assert "DPC saved job record" in out
        assert "prompt_id=(not assigned)" in out
        assert "prompt_outputs_failed_validation" in out
    finally:
        await coord.shutdown()
        await down_client.aclose()


def test_persisted_job_round_trip_keeps_diagnosis_fields_and_strips_raw_inputs():
    job = ComfyUIJob(
        job_id="comfy_dddddddddddd",
        api_url=cf.DEFAULT_API_URL,
        workflow_api={"1": {"inputs": {"text": "TOP_SECRET_PROMPT"}}},
        workflow_label="portrait",
        effective_params_note="",
        agent_id="agent-a",
        conversation_id="chat-1",
        turn_id="turn-4",
        state="failed",
        prompt_id="p-roundtrip",
        error="ComfyUI workflow failed: node=KSampler#5: ValueError: bad step",
        execution_duration_s=18.75,
        failed_node_id="5",
        failed_node_type="KSampler",
        exception_type="ValueError",
        exception_message="bad step",
        started_at=1000.0,
        finished_at=1018.75,
    )
    dumped = job.to_persisted_dict()
    assert "TOP_SECRET_PROMPT" not in str(dumped)
    restored = ComfyUIJob.from_persisted_dict(dumped)
    assert restored is not None
    assert restored.execution_duration_s == 18.75
    assert restored.failed_node_id == "5"
    assert restored.failed_node_type == "KSampler"
    assert restored.exception_type == "ValueError"
    assert restored.exception_message == "bad step"
    # Backwards compatibility when older state files lack the new fields.
    for key in (
        "execution_duration_s",
        "failed_node_id",
        "failed_node_type",
        "exception_type",
        "exception_message",
    ):
        dumped.pop(key)
    legacy_restored = ComfyUIJob.from_persisted_dict(dumped)
    assert legacy_restored is not None
    assert legacy_restored.execution_duration_s is None
    assert legacy_restored.failed_node_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("comfy_mode", ["down", "restarted"])
async def test_diagnose_own_job_in_multi_node_room_when_comfyui_down_or_restarted_withholds_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, comfy_mode: str
):
    loop = asyncio.get_running_loop()
    start_calls = _forbid_start(monkeypatch)
    log_calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if comfy_mode == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if request.url.path == "/internal/logs":
            log_calls.append(request.url.path)
            return httpx.Response(200, text="SECRET_LOG_LINE\n")
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    coord, _ = _install_coordinator(
        monkeypatch,
        client,
        state_path=tmp_path / "comfy_state.json",
        wake_handler=lambda _ev: True,
        is_local_model_fn=lambda _a, _p: False,
    )
    me = "dpc-node-" + "a" * 32
    friend = "dpc-node-" + "c" * 32
    gid = "group-0a52389f2bb6"
    job = ComfyUIJob(
        job_id="comfy_eeee11112222",
        api_url=cf.DEFAULT_API_URL,
        workflow_api={},
        workflow_label="room_wf",
        effective_params_note="",
        agent_id="agent_ark",
        conversation_id=gid,
        turn_id="turn-9",
        state="failed",
        prompt_id="p-room-1",
        error="ComfyUI workflow failed: node=KSampler#7: RuntimeError: oom",
        execution_duration_s=5.5,
        failed_node_id="7",
        failed_node_type="KSampler",
        exception_type="RuntimeError",
        exception_message="oom",
    )
    coord._jobs_by_id[job.job_id] = job
    coord._jobs_by_prompt[job.prompt_id] = job

    root = tmp_path / "agent_ark"
    root.mkdir(exist_ok=True)
    group = SimpleNamespace(group_id=gid, members=[me, friend], is_discord_bridge=False)
    service = SimpleNamespace(group_manager=SimpleNamespace(node_id=me, get_group=lambda g: group))
    ctx = ToolContext(
        agent_root=root,
        message_source="group",
        turn_class=OWNER_TURN,
        open_layers=frozenset({"L5", "L6", "EXT"}),
        conversation_id=gid,
        dpc_service=service,
        agent_event_loop=loop,
    )
    monkeypatch.setattr(cf, "_get_client", lambda: client)
    try:
        out = await asyncio.to_thread(cf.comfyui_diagnose, ctx, job.job_id, True)
        assert start_calls == []
        assert log_calls == []
        assert "SECRET_LOG_LINE" not in out
        assert not is_a_refusal_result("comfyui_diagnose", out), out
        assert "DPC saved job record" in out
        assert "failed_node=7 (KSampler)" in out
        assert "exception_type=RuntimeError" in out
        assert "exception=oom" in out
        assert "duration=5.50s" in out
        assert "\nerror=" not in out
        assert "Server logs not shown: another person's node" in out
        if comfy_mode == "down":
            assert "not started" in out
        else:
            assert "ComfyUI has no history for this prompt" in out

        # Neighbour: empty prompt_id in a multi-node room is still refused before reading DPC records.
        refused = await asyncio.to_thread(cf.comfyui_diagnose, ctx, "", True)
        assert start_calls == []
        assert refused.startswith("⚠️") and "another person's node" in refused
    finally:
        await coord.shutdown()
        await client.aclose()
