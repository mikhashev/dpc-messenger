"""Tests that comfyui_submit validates graphs against /object_info before queueing.

Covers:
1. Missing required input (including SaveVideo's COMFY_DYNAMICCOMBO_V3 `format`)
   is refused before queueing, naming node id, class and input, with no defaults filled.
2. Nested required sub-inputs selected by a V3 dynamic combo (e.g. `format="mp4"`
   requiring `codec`) are checked, accepting either flat or dotted keys.
3. Links, falsy scalars (0, False, ""), absent optional/hidden inputs, and synthetic
   `IMAGEUPLOAD` UI buttons pass.
4. Unknown node classes (custom node not installed) are refused loudly.
5. UI-format graphs converted via `/object_info` are validated too.
6. End-to-end `comfyui_submit`: single & batch refusal (0 queued), `/object_info`
   unreachable graceful fallback with warning, and cold-start behavior with and
   without cached `/object_info`.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from urllib.parse import urlparse

import httpx
import pytest

from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.managers.comfyui_card import (
    ComfyUICardCoordinator,
    ComfyUIWakeEvent,
    get_comfyui_coordinator,
    reset_comfyui_coordinator_for_tests,
)

REMOTE_URL = "http://198.51.100.10:8188"
LOCAL_URL = "http://127.0.0.1:8188"


def _sample_object_info() -> Dict[str, Any]:
    """Minimal ComfyUI /object_info schema including V3 COMFY_DYNAMICCOMBO_V3 SaveVideo."""
    return {
        "LoadImage": {
            "input": {
                "required": {
                    "image": [["start.png"], {"image_upload": True}],
                    "choose file to upload": ["IMAGEUPLOAD"],
                },
                "optional": {},
            },
            "input_order": {"required": ["image", "choose file to upload"], "optional": []},
        },
        "KSampler": {
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "seed": ["INT", {"default": 0, "control_after_generate": True}],
                    "steps": ["INT", {"default": 20}],
                    "cfg": ["FLOAT", {"default": 7.0}],
                    "denoise": ["FLOAT", {"default": 1.0}],
                    "latent_image": ["LATENT"],
                },
                "optional": {
                    "extra_note": ["STRING", {"default": ""}],
                },
                "hidden": {
                    "unique_id": "UNIQUE_ID",
                },
            },
            "input_order": {
                "required": ["model", "seed", "steps", "cfg", "denoise", "latent_image"],
                "optional": ["extra_note"],
            },
        },
        "SaveVideo": {
            "input": {
                "required": {
                    "video": ["VIDEO"],
                    "filename_prefix": ["STRING", {"default": "video/ComfyUI"}],
                    "format": [
                        "COMFY_DYNAMICCOMBO_V3",
                        {
                            "options": [
                                {"key": "auto", "inputs": {"required": {}, "optional": {}}},
                                {
                                    "key": "mp4",
                                    "inputs": {
                                        "required": {
                                            "codec": [["auto", "h264"], {"default": "auto"}],
                                        },
                                        "optional": {},
                                    },
                                },
                            ]
                        },
                    ],
                },
                "optional": {"fps": ["FLOAT", {"default": 24.0}]},
            },
            "input_order": {
                "required": ["video", "filename_prefix", "format"],
                "optional": ["fps"],
            },
        },
    }


def _valid_save_video_graph() -> Dict[str, Any]:
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": "start.png"}},
        "13": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["1", 0],
                "filename_prefix": "clip",
                "format": "auto",
            },
        },
    }


@pytest.fixture(autouse=True)
def _isolate_object_info_cache(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cf, "_OBJECT_INFO_CACHE", {})
    reset_comfyui_coordinator_for_tests()
    yield
    reset_comfyui_coordinator_for_tests()


def _make_ctx(tmp_path: Path, loop: asyncio.AbstractEventLoop) -> ToolContext:
    root = tmp_path / "agents" / "agent-a"
    (root / "logs").mkdir(parents=True, exist_ok=True)
    ctx = ToolContext(
        agent_root=root,
        current_task_id="chat-1",
        conversation_id="chat-1",
        turn_class="owner",
        message_source="ui",
        agent_event_loop=loop,
    )
    ctx.turn_id = "turn-1"
    return ctx


class _MockComfyServer:
    def __init__(self, *, object_info: Any = None, object_info_status: int = 200) -> None:
        self.object_info = _sample_object_info() if object_info is None else object_info
        self.object_info_status = object_info_status
        self.seen_paths: List[str] = []
        self.prompt_requests: List[Dict[str, Any]] = []
        self._seq = 0

    def make_client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            path = urlparse(str(request.url)).path
            self.seen_paths.append(path)
            if path == "/system_stats":
                return httpx.Response(200, json={"system": {"comfyui_version": "0.3.0"}, "devices": []})
            if path == "/queue":
                return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
            if path == "/object_info":
                if self.object_info_status >= 400:
                    return httpx.Response(self.object_info_status, json={"error": "down"})
                return httpx.Response(200, json=self.object_info)
            if path == "/prompt":
                body = json.loads(request.content.decode("utf-8"))
                self.prompt_requests.append(body)
                self._seq += 1
                return httpx.Response(200, json={"prompt_id": f"pid-{self._seq}"})
            return httpx.Response(404, json={})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)


# --- unit checks on _validate_graph_against_object_info ----------------------


def test_missing_dynamic_combo_required_input_is_refused_and_never_filled():
    graph = _valid_save_video_graph()
    del graph["13"]["inputs"]["format"]
    snapshot = copy.deepcopy(graph)

    errors = cf._validate_graph_against_object_info(graph, _sample_object_info())

    assert len(errors) == 1
    assert "node 13" in errors[0]
    assert "SaveVideo" in errors[0]
    assert "format" in errors[0]
    assert "auto" in errors[0] and "mp4" in errors[0]
    assert graph == snapshot, "defaults must never be filled in silently"


def test_dynamic_combo_nested_required_input_checked_flat_or_dotted():
    info = _sample_object_info()
    missing_codec = _valid_save_video_graph()
    missing_codec["13"]["inputs"]["format"] = "mp4"
    errs = cf._validate_graph_against_object_info(missing_codec, info)
    assert len(errs) == 1
    assert "codec" in errs[0] and "SaveVideo" in errs[0]

    flat = copy.deepcopy(missing_codec)
    flat["13"]["inputs"]["codec"] = "auto"
    assert cf._validate_graph_against_object_info(flat, info) == []

    dotted = copy.deepcopy(missing_codec)
    dotted["13"]["inputs"]["format.codec"] = "h264"
    assert cf._validate_graph_against_object_info(dotted, info) == []


def test_links_falsy_scalars_absent_optional_hidden_and_imageupload_pass():
    graph = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "start.png"}},
        "2": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "seed": 0,          # falsy 0 is valid
                "steps": 1,
                "cfg": 0.0,         # falsy 0.0 is valid
                "denoise": 1.0,
                "latent_image": ["1", 0],
            },
        },
    }
    assert cf._validate_graph_against_object_info(graph, _sample_object_info()) == []


def test_unknown_node_class_is_refused():
    graph = {"7": {"class_type": "MissingCustomNode", "inputs": {"x": 1}}}
    errors = cf._validate_graph_against_object_info(graph, _sample_object_info())
    assert len(errors) == 1
    assert "node 7" in errors[0]
    assert "MissingCustomNode" in errors[0]


@pytest.mark.asyncio
async def test_ui_format_graph_converted_and_validated():
    server = _MockComfyServer()
    client = server.make_client()
    try:
        # UI SaveVideo missing `format` (only filename_prefix given in widgets_values).
        bad_ui = {
            "nodes": [
                {"id": 1, "type": "LoadImage", "widgets_values": ["start.png"], "inputs": []},
                {
                    "id": 13,
                    "type": "SaveVideo",
                    "widgets_values": ["clip"],
                    "inputs": [{"name": "video", "type": "VIDEO", "link": 1}],
                },
            ],
            "links": [[1, 1, 0, 13, 0, "VIDEO"]],
        }
        graph, _, _, err = await cf._prepare_graph(client, REMOTE_URL, bad_ui, "", "")
        assert graph is None
        assert err and "node 13" in err and "SaveVideo" in err and "format" in err

        # Providing `format` makes the UI graph pass conversion + validation.
        good_ui = copy.deepcopy(bad_ui)
        good_ui["nodes"][1]["widgets_values"] = ["clip", "auto"]
        graph2, _, warns, err2 = await cf._prepare_graph(client, REMOTE_URL, good_ui, "", "")
        assert err2 is None
        assert graph2 is not None and graph2["13"]["inputs"]["format"] == "auto"
        assert warns == []

        # Choosing `mp4` maps its nested `codec` sub-widget too.
        mp4_ui = copy.deepcopy(bad_ui)
        mp4_ui["nodes"][1]["widgets_values"] = ["clip", "mp4", "h264"]
        graph3, _, warns3, err3 = await cf._prepare_graph(client, REMOTE_URL, mp4_ui, "", "")
        assert err3 is None
        assert graph3 is not None
        assert graph3["13"]["inputs"]["format"] == "mp4"
        assert graph3["13"]["inputs"]["codec"] == "h264"
        assert warns3 == []
    finally:
        await client.aclose()


# --- end-to-end comfyui_submit tests -----------------------------------------


@pytest.mark.asyncio
async def test_comfyui_submit_refuses_missing_required_input_before_queueing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer()
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("not_supervised"))

    broken = _valid_save_video_graph()
    del broken["13"]["inputs"]["format"]

    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
    out = await asyncio.to_thread(
        cf.comfyui_submit, ctx, workflow_json=broken, api_url=REMOTE_URL
    )
    assert out.startswith("Error: Graph validation failed")
    assert "node 13" in out and "SaveVideo" in out and "format" in out
    assert "Fix the graph and call comfyui_submit again; nothing ran." in out
    assert server.prompt_requests == []


@pytest.mark.asyncio
async def test_comfyui_submit_batch_refuses_all_when_one_item_fails_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer()
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("not_supervised"))

    good = _valid_save_video_graph()
    bad = _valid_save_video_graph()
    del bad["13"]["inputs"]["format"]

    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
    out = await asyncio.to_thread(
        cf.comfyui_submit,
        ctx,
        batch=[{"workflow_json": good}, {"workflow_json": bad}],
        api_url=REMOTE_URL,
    )
    assert out.startswith("Error: nothing queued")
    assert "item 2" in out and "SaveVideo" in out and "format" in out
    assert server.prompt_requests == []


@pytest.mark.asyncio
async def test_comfyui_submit_degrades_with_warning_when_object_info_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer(object_info_status=500)
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("not_supervised"))

    broken = _valid_save_video_graph()
    del broken["13"]["inputs"]["format"]

    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
    out = await asyncio.to_thread(
        cf.comfyui_submit, ctx, workflow_json=broken, api_url=REMOTE_URL
    )
    assert out.startswith("Queued. prompt_id=pid-1")
    assert "/object_info was unreachable" in out
    assert len(server.prompt_requests) == 1


@pytest.mark.asyncio
async def test_cold_start_uses_cached_object_info_and_skips_fetch_when_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer()
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("starting"))

    # The queued job is re-checked against a live /object_info by the card's worker right before
    # POST /prompt (_submit_and_poll), by design. Hold the worker at that door so what the server
    # saw is what comfyui_submit itself asked for: without the gate the worker could run the job
    # before the check below (CI run 49566486821 saw '/object_info' from the worker).
    worker_gate = asyncio.Event()
    submit_and_poll = ComfyUICardCoordinator._submit_and_poll

    async def gated_submit_and_poll(self: ComfyUICardCoordinator, job: Any, api_url: str) -> None:
        await worker_gate.wait()
        await submit_and_poll(self, job, api_url)

    monkeypatch.setattr(ComfyUICardCoordinator, "_submit_and_poll", gated_submit_and_poll)

    broken = _valid_save_video_graph()
    del broken["13"]["inputs"]["format"]
    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())

    try:
        # Cold start with empty cache: does not try to fetch /object_info yet, queues with notice.
        out_empty = await asyncio.to_thread(
            cf.comfyui_submit, ctx, workflow_json=broken, api_url=LOCAL_URL
        )
        await asyncio.sleep(0.2)  # room for the worker to reach the gate: it must not get past it
        assert out_empty.startswith("Queued for GPU card")
        assert "validation did not run" in out_empty
        assert "/object_info" not in server.seen_paths
        assert len(get_comfyui_coordinator()._jobs_by_id) == 1

        # Cold start with cached /object_info: still refuses the broken graph immediately.
        cf._OBJECT_INFO_CACHE[LOCAL_URL] = _sample_object_info()
        out_cached = await asyncio.to_thread(
            cf.comfyui_submit, ctx, workflow_json=broken, api_url=LOCAL_URL
        )
        assert out_cached.startswith("Error: Graph validation failed")
        assert "SaveVideo" in out_cached and "format" in out_cached
        assert len(get_comfyui_coordinator()._jobs_by_id) == 1
    finally:
        worker_gate.set()
        await get_comfyui_coordinator().shutdown()


@pytest.mark.asyncio
async def test_stale_cache_refreshes_once_and_accepts_newly_installed_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    live_info = _sample_object_info()
    live_info["BrandNewCustomNode"] = {
        "input": {"required": {"text": ["STRING", {"default": ""}]}},
        "input_order": {"required": ["text"], "optional": []},
    }
    server = _MockComfyServer(object_info=live_info)
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("not_supervised"))

    # Stale cache from before the custom node was installed lacks BrandNewCustomNode.
    cf._OBJECT_INFO_CACHE[REMOTE_URL] = _sample_object_info()
    graph = {"1": {"class_type": "BrandNewCustomNode", "inputs": {"text": "ok"}}}

    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
    out = await asyncio.to_thread(
        cf.comfyui_submit, ctx, workflow_json=graph, api_url=REMOTE_URL
    )
    assert out.startswith("Queued. prompt_id=pid-1")
    assert server.seen_paths.count("/object_info") == 1
    assert len(server.prompt_requests) == 1


@pytest.mark.asyncio
async def test_stale_cache_refreshes_once_and_refuses_genuinely_unknown_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer(object_info=_sample_object_info())
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("not_supervised"))

    cf._OBJECT_INFO_CACHE[REMOTE_URL] = _sample_object_info()
    graph = {"1": {"class_type": "StillMissingNode", "inputs": {}}}

    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
    out = await asyncio.to_thread(
        cf.comfyui_submit, ctx, workflow_json=graph, api_url=REMOTE_URL
    )
    assert out.startswith("Error: Graph validation failed")
    assert "StillMissingNode" in out
    assert "Fix the graph and call comfyui_submit again; nothing ran." in out
    assert server.seen_paths.count("/object_info") == 1
    assert server.prompt_requests == []


@pytest.mark.asyncio
async def test_cold_start_empty_cache_catches_missing_input_at_dispatch_and_wakes_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer(object_info=_sample_object_info())
    client = server.make_client()
    monkeypatch.setattr(cf, "_get_client", lambda: client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("starting"))

    wake_events: List[ComfyUIWakeEvent] = []
    wake_seen = asyncio.Event()

    async def on_wake(ev: ComfyUIWakeEvent) -> None:
        wake_events.append(ev)
        wake_seen.set()

    coord = ComfyUICardCoordinator(
        client_getter=lambda: client,
        vram_free_fn=lambda while_stopping=False: 30000,
        poll_s=0.05,
        vram_free_timeout_s=0.5,
        vram_poll_s=0.02,
        no_probe_grace_s=0.02,
        wake_handler=on_wake,
    )
    reset_comfyui_coordinator_for_tests(coordinator=coord)
    try:
        broken = _valid_save_video_graph()
        del broken["13"]["inputs"]["format"]

        ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
        sub_out = await asyncio.to_thread(
            cf.comfyui_submit, ctx, workflow_json=broken, api_url=LOCAL_URL
        )
        assert sub_out.startswith("Queued for GPU card")
        assert "validation did not run" in sub_out

        await asyncio.wait_for(wake_seen.wait(), timeout=5.0)
        jobs = list(coord._jobs_by_id.values())
        assert len(jobs) == 1
        assert jobs[0].state == "failed"
        assert jobs[0].error and "SaveVideo" in jobs[0].error and "format" in jobs[0].error
        assert "Fix the graph and call comfyui_submit again; nothing ran." in jobs[0].error
        assert "/object_info" in server.seen_paths
        assert server.prompt_requests == []
        assert len(wake_events) == 1
        assert wake_events[0].reason == "job_failed"
        assert "SaveVideo" in wake_events[0].text
        assert any("SaveVideo" in (j.error or "") for j in wake_events[0].jobs)
    finally:
        await coord.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_non_schema_object_info_response_is_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = _MockComfyServer(object_info={"queue_running": [], "queue_pending": []})
    monkeypatch.setattr(cf, "_get_client", server.make_client)
    monkeypatch.setattr(cf, "_start_comfyui_if_down", _fake_ready("not_supervised"))

    ctx = _make_ctx(tmp_path, asyncio.get_running_loop())
    out = await asyncio.to_thread(
        cf.comfyui_submit, ctx, workflow_json=_valid_save_video_graph(), api_url=REMOTE_URL
    )
    assert out.startswith("Queued. prompt_id=pid-1")
    assert REMOTE_URL not in cf._OBJECT_INFO_CACHE
    assert "/object_info was unreachable" in out


def _fake_ready(state: str):
    async def _ensure(_api_url: str):
        return SimpleNamespace(state=state, message="")

    return _ensure
