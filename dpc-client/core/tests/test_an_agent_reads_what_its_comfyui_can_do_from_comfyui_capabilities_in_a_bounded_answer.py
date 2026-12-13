"""ADR-057 D2, slice S2a: comfyui_capabilities, which took in comfyui_queue_status.

One read-only answer, bounded, so an agent builds a graph without reading `/object_info` or the
model folders through the shell: the instance's state (S1) and its queue, the server version and
the minimum DPC relies on (`MIN_COMFYUI_VERSION`, Open Question 11), node types by category with a
`node_class` detail, model files by folder with a `model_folder` detail, the saved workflows
comfyui_submit takes by name, the API (cloud) nodes present, and the limits read where music keeps
them. One endpoint down leaves the rest answered and names what failed; a ComfyUI DPC is starting
is not waited for. A profile that had comfyui_queue_status keeps its value under
comfyui_capabilities at start.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

import httpx
import pytest

from dpc_client_core.dpc_agent.loop import is_a_refusal_result
from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.firewall import LEGACY_TOOL_ALIASES, REPLACED_TOOLS, ContextFirewall
from dpc_client_core.managers.comfyui_card import set_comfyui_api_url_source
from dpc_client_core.managers.comfyui_server_supervisor import (
    STARTING_REASON,
    ServerReadiness,
    reset_comfyui_server_supervisor_for_tests,
)
from tests.test_comfyui_card_queue_and_swap import (  # noqa: F401  (autouse fixture)
    _isolated_card_env,
    _make_ctx,
)

KSAMPLER = {
    "input": {
        "required": {
            "model": ["MODEL", {"tooltip": "the model"}],
            "seed": ["INT", {"default": 0, "min": 0, "max": 18446744073709551615}],
            "steps": ["INT", {"default": 20, "min": 1, "max": 10000}],
            "sampler_name": [["euler", "euler_ancestral", "dpmpp_2m"], {}],
            "scheduler": ["COMBO", {"options": ["normal", "karras"], "default": "normal"}],
            "positive": ["CONDITIONING"],
            "latent_image": ["LATENT"],
        },
        "optional": {"denoise": ["FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0}]},
        "hidden": {"unique_id": "UNIQUE_ID"},
    },
    "input_order": {"required": ["model", "seed", "steps", "sampler_name", "scheduler", "positive",
                                 "latent_image"], "optional": ["denoise"]},
    "output": ["LATENT"], "output_name": ["LATENT"], "category": "sampling", "output_node": False,
}
LOADER = {"input": {"required": {"ckpt_name": [["base.safetensors", "other.safetensors"], {}]}},
          "output": ["MODEL", "CLIP", "VAE"], "output_name": ["MODEL", "CLIP", "VAE"],
          "category": "loaders"}
SAVE = {"input": {"required": {"images": ["IMAGE"], "filename_prefix": ["STRING", {"default": "ComfyUI"}]}},
        "output": [], "category": "image", "output_node": True}
CLOUD = {"input": {"required": {"prompt": ["STRING", {}]}}, "output": ["IMAGE"],
         "category": "api node/image/Example", "api_node": True}
OLD = {"input": {"required": {}}, "output": [], "category": "image", "deprecated": True}


def _object_info() -> Dict[str, Any]:
    return {"KSampler": KSAMPLER, "KSamplerAdvanced": dict(KSAMPLER), "CheckpointLoaderSimple": LOADER,
            "SaveImage": SAVE, "CloudImageNode": CLOUD, "OldImageNode": OLD}


class FakeComfy:
    """The ComfyUI endpoints comfyui_capabilities reads, over httpx.MockTransport."""

    def __init__(self) -> None:
        self.version = "0.37.0"
        self.info: Dict[str, Any] = _object_info()
        self.models: Dict[str, List[str]] = {"checkpoints": ["base.safetensors", "other.safetensors"],
                                             "loras": ["a.safetensors", "sub/b.safetensors", "c.pt"],
                                             "vae": [], "custom_nodes": ["x.py"], "configs": ["v1.yaml"]}
        self.queue: Dict[str, Any] = {"queue_running": [], "queue_pending": []}
        self.down: Dict[str, str] = {}  # path -> "refuse" | "500" | "timeout"
        self.unknown_class_404 = False  # some servers answer an unknown class with 404, not {}
        self.seen: List[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = unquote(urlparse(str(request.url)).path)
        self.seen.append(path)
        how = self.down.get(path) or self.down.get("*")
        if how == "refuse":
            raise httpx.ConnectError("refused", request=request)
        if how == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if how == "500":
            return httpx.Response(500, json={"error": "boom"})
        if path == "/system_stats":
            return httpx.Response(200, json={
                "system": {"comfyui_version": self.version, "os": "win32"},
                "devices": [{"name": "cuda:0 Test GPU", "type": "cuda", "vram_total": 32 * 1024 ** 3,
                             "vram_free": 30 * 1024 ** 3}]})
        if path == "/queue":
            return httpx.Response(200, json=self.queue)
        if path == "/object_info":
            return httpx.Response(200, json=self.info)
        if path.startswith("/object_info/"):
            name = path.split("/object_info/", 1)[1]
            if name not in self.info and self.unknown_class_404:
                return httpx.Response(404)
            return httpx.Response(200, json={name: self.info[name]} if name in self.info else {})
        if path == "/models":
            return httpx.Response(200, json=list(self.models))
        if path.startswith("/models/"):
            folder = path.split("/models/", 1)[1]
            if folder not in self.models:
                return httpx.Response(404)
            return httpx.Response(200, json=self.models[folder])
        return httpx.Response(404, json={"error": f"unmocked {path}"})


class _Service:
    def __init__(self, turn_max: int = 1, queue_max: int = 2) -> None:
        self.turn_max, self.queue_max = turn_max, queue_max

    def _music_turn_jobs_max(self) -> int:
        return self.turn_max

    def _music_agent_queue_max(self) -> int:
        return self.queue_max


@pytest.fixture(autouse=True)
def _fresh_address():
    set_comfyui_api_url_source(None)
    reset_comfyui_server_supervisor_for_tests(None)
    yield
    set_comfyui_api_url_source(None)
    reset_comfyui_server_supervisor_for_tests(None)


@pytest.fixture
def fake(monkeypatch):
    server = FakeComfy()
    client = httpx.AsyncClient(transport=httpx.MockTransport(server.handler), trust_env=False)
    monkeypatch.setattr(cf, "_get_client", lambda: client)
    yield server  # a MockTransport client holds no connection to close


def _workflows(ctx) -> Path:
    folder = Path(ctx.agent_root) / "comfy-ui-workflows"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "still_api.json").write_text(json.dumps({
        "3": {"class_type": "KSampler", "inputs": {}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "x"}, "_meta": {"title": "Positive"}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "p"}},
    }), encoding="utf-8")
    (folder / "sub").mkdir(exist_ok=True)
    (folder / "sub" / "clip_ui.json").write_text(json.dumps({
        "nodes": [{"id": 1, "type": "CLIPTextEncode", "title": "Negative"}, {"id": 2, "type": "SaveImage"}],
        "links": []}), encoding="utf-8")
    (folder / "broken.json").write_text("{not json", encoding="utf-8")
    return folder


async def _call(ctx, **kwargs) -> str:
    return await asyncio.to_thread(cf.comfyui_capabilities, ctx, **kwargs)


# -- the overview ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_arguments_it_gives_state_version_queue_nodes_models_workflows_cloud_nodes_and_limits(
        tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    ctx.dpc_service = _Service()
    _workflows(ctx)
    fake.queue = {"queue_running": [[0, "ext-1", {}, {"client_id": "forge-script"}, []]], "queue_pending": []}
    out = await _call(ctx)
    assert out.startswith("ComfyUI at http://127.0.0.1:8188: not supervised by DPC"), out
    assert "Version: 0.37.0 (DPC relies on ComfyUI 0.3.57 or newer)." in out
    assert "Device: cuda:0 Test GPU, 30.0 of 32.0 GiB VRAM free." in out
    assert "Queue: running=1, pending=0 (DPC's: 0, not queued through DPC: 1)" in out
    assert "RUNNING  ext-1  (unlabeled)  [NOT queued through DPC]" in out
    assert "Node types: 6 (4 in 3 categories below; 1 API (cloud) and 1 deprecated not listed)." in out
    assert "  sampling (2): KSampler, KSamplerAdvanced" in out and "OldImageNode" not in out
    assert ("API (cloud) nodes present: 1: CloudImageNode. A cloud node sends its inputs to an outside "
            "paid service, and today nothing stops a job that uses one: do not use one unless the "
            "owner has allowed it.") in out
    # Node types and model files, which node_class and model_folder detail, come last.
    at = [out.index(s) for s in ("Queue:", "API (cloud) nodes present", "Saved workflows",
                                 "Limits of comfyui_propose_job", "Node types:", "Model files:")]
    assert at == sorted(at), at
    # Folders that hold no models are not read; an empty one is named.
    assert "Model files: 5 in 2 folders: loras 3, checkpoints 2; empty: vae." in out
    assert "/models/custom_nodes" not in fake.seen and "/models/configs" not in fake.seen
    assert "Saved workflows (workflow=\"<name>\" in comfyui_submit, from your comfy-ui-workflows folder): 3" in out
    assert "  still_api.json (API format, 3 nodes, prompt: yes)" in out
    assert "  sub/clip_ui.json (UI format, 2 nodes, prompt: no place)" in out
    assert "  broken.json (unreadable: JSONDecodeError)" in out
    assert "named inputs come with S2b" in out
    assert ("at most 1 per turn, at most 2 of your jobs queued or running at once, counted together "
            "with your music jobs") in out
    assert "Not read" not in out and not is_a_refusal_result("comfyui_capabilities", out)


@pytest.mark.asyncio
@pytest.mark.parametrize("service, turn, queue", [
    (_Service(3, 5), 3, 5),   # read from where music keeps them, not a copy
    (None, 1, 2),             # no service: music's own defaults
])
async def test_the_limits_are_music_ones_as_set(tmp_path, fake, service, turn, queue):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    ctx.dpc_service = service
    out = await _call(ctx)
    assert f"at most {turn} per turn, at most {queue} of your jobs" in out
    assert "Saved workflows: none (no comfy-ui-workflows folder in your agent folder)." in out


# -- node_class and model_folder ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_node_class_gives_its_inputs_with_types_defaults_and_choices_and_its_outputs(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    out = await _call(ctx, node_class="KSampler")
    assert "KSampler [sampling]:" in out
    assert "    seed: INT; default 0; 0..18446744073709551615" in out
    assert "    sampler_name: COMBO; 3 choices: euler, euler_ancestral, dpmpp_2m" in out
    assert "    scheduler: COMBO; default \"normal\"; 2 choices: normal, karras" in out
    assert "    model: MODEL" in out and "  optional:\n    denoise: FLOAT; default 1.0; 0.0..1.0" in out
    assert "unique_id" not in out, "hidden inputs are not the agent's to fill"
    assert "  outputs: LATENT" in out
    # Only the detail: no overview, no full node list read.
    assert "Node types:" not in out and "Saved workflows" not in out and "/object_info" not in fake.seen


@pytest.mark.asyncio
async def test_several_classes_and_a_category_and_an_unknown_name(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    out = await _call(ctx, node_class="CheckpointLoaderSimple, SaveImage,loaders, KSampler2")
    assert "CheckpointLoaderSimple [loaders]:" in out and "  outputs: MODEL, CLIP, VAE" in out
    assert "SaveImage [image] (output node):" in out and "  outputs: none" in out
    assert "Category loaders (1 class): CheckpointLoaderSimple" in out
    assert "KSampler2: no such node class or category on this server; close names: KSampler" in out
    assert fake.seen.count("/object_info") == 1, "the full list is read once for every unknown name"
    # A list works as well as commas; the same class twice is read once.
    out = await _call(ctx, node_class=["KSampler", "KSampler"])
    assert out.count("KSampler [sampling]:") == 1
    # An unknown name with nothing close.
    out = await _call(ctx, node_class="Zzqx")
    assert "Zzqx: no such node class or category on this server (call without node_class" in out


@pytest.mark.asyncio
async def test_more_classes_than_one_call_takes_are_refused_before_any_read(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    names = ",".join(f"N{i}" for i in range(cf._MAX_NODE_CLASSES + 1))
    out = await _call(ctx, node_class=names)
    assert out == f"Error: node_class names {cf._MAX_NODE_CLASSES + 1} classes; one call takes at most {cf._MAX_NODE_CLASSES}."
    assert fake.seen == []
    out = await _call(ctx, node_class=",".join(f"N{i}" for i in range(cf._MAX_NODE_CLASSES)))
    assert not out.startswith("Error"), "the limit itself is taken"


@pytest.mark.asyncio
async def test_a_model_folder_lists_its_files_and_an_unknown_one_names_the_folders(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    out = await _call(ctx, model_folder="loras")
    assert "Model files in loras: 3: a.safetensors, sub/b.safetensors, c.pt" in out
    out = await _call(ctx, model_folder="lora")
    assert "lora: no such model folder on this server; folders: checkpoints, loras, vae." in out
    assert "Not read" not in out
    out = await _call(ctx, model_folder="vae")
    assert "Model files in vae: 0: none" in out


# -- partial failure, ComfyUI down, ComfyUI starting -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("how, said", [("500", "HTTP 500"), ("timeout", "no answer in 15 s")])
async def test_one_endpoint_down_leaves_the_rest_and_names_what_failed(tmp_path, fake, how, said):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.down["/object_info"] = how
    out = await _call(ctx)
    assert "Version: 0.37.0" in out and "Queue: running=0, pending=0" in out and "Model files: 5" in out
    assert "Node types" not in out
    assert f"Not read: /object_info ({said}). The rest was read." in out
    assert out.index("Not read") < out.index("Queue:") < out.index("Model files")
    assert not is_a_refusal_result("comfyui_capabilities", out)


@pytest.mark.asyncio
async def test_one_model_folder_down_is_named_and_the_others_counted(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.down["/models/loras"] = "500"
    out = await _call(ctx)
    assert "Model files: 2 in 1 folders: checkpoints 2; empty: vae." in out
    assert "Not read: /models/loras (HTTP 500)" in out


@pytest.mark.asyncio
async def test_all_endpoints_down_is_the_unreachable_error_with_what_dpc_knows(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    ctx.dpc_service = _Service()
    _workflows(ctx)
    fake.down["*"] = "refuse"
    out = await _call(ctx)
    assert out.startswith("⚠️ Error: cannot connect to ComfyUI at http://127.0.0.1:8188"), out
    assert is_a_refusal_result("comfyui_capabilities", out)
    assert "still_api.json" in out and "Limits of comfyui_propose_job" in out
    # Every endpoint failing some other way is not "nothing answers": it is named.
    fake.down["*"] = "500"
    out = await _call(ctx)
    assert out.startswith("ComfyUI at http://127.0.0.1:8188:") and "Not read: /system_stats (HTTP 500)" in out


@pytest.mark.asyncio
async def test_a_comfyui_dpc_is_starting_is_not_waited_for_and_what_dpc_knows_is_given(tmp_path, fake):
    calls: List[tuple] = []

    class _Starting:
        async def ensure(self, api_url, *, wait=False, **_):
            calls.append((api_url, wait))
            return ServerReadiness("starting", STARTING_REASON)

    reset_comfyui_server_supervisor_for_tests(_Starting())
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    ctx.dpc_service = _Service()
    _workflows(ctx)
    began = time.monotonic()
    out = await _call(ctx)
    assert time.monotonic() - began < 5.0
    assert calls == [("http://127.0.0.1:8188", False)], "the on-demand start, never a wait"
    assert out.startswith("ComfyUI was not running at http://127.0.0.1:8188") and "DPC is starting it" in out
    assert "call comfyui_capabilities again in about a minute" in out
    assert "still_api.json" in out and "Limits of comfyui_propose_job" in out
    assert fake.seen == [], "nothing is read from a ComfyUI that does not answer yet"
    assert not is_a_refusal_result("comfyui_capabilities", out)


@pytest.mark.asyncio
@pytest.mark.parametrize("state, said", [
    ("running", "running, started by DPC"),
    ("adopted", "running, adopted: DPC did not start it, uses it and never stops it"),
])
async def test_the_instance_state_is_the_supervisors(tmp_path, fake, state, said):
    class _Ready:
        async def ensure(self, api_url, *, wait=False, **_):
            return ServerReadiness(state)

    reset_comfyui_server_supervisor_for_tests(_Ready())
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    out = await _call(ctx)
    assert out.startswith(f"ComfyUI at http://127.0.0.1:8188: {said}"), out


# -- the version ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("version, older", [
    ("0.3.20", True),
    ("0.0.0-fake", True),
    ("0.3.56", True),
    ("0.3.57", False),     # the minimum itself
    ("0.37.0", False),     # a two-digit minor is newer, not "0.3.7"
    ("0.10.0", False),     # newer by number, older as text
    ("0.3.100", False),
    ("v0.48.2", False),
])
async def test_a_server_older_than_the_minimum_is_said_and_a_newer_one_is_not(tmp_path, fake, version, older):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.version = version
    out = await _call(ctx, node_class="KSampler")
    assert (f"Version: {version}, OLDER than {cf.MIN_COMFYUI_VERSION}" in out) is older, out
    if not older:
        assert f"Version: {version} (DPC relies on ComfyUI {cf.MIN_COMFYUI_VERSION} or newer)." in out


@pytest.mark.asyncio
async def test_a_version_that_is_not_one_is_said_so(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.version = "nightly"
    out = await _call(ctx, model_folder="vae")
    assert "Version: nightly, which DPC cannot compare" in out
    fake.version = ""
    out = await _call(ctx, model_folder="vae")
    assert "Version: not reported" in out


# -- the bound -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_huge_server_gives_a_bounded_answer_with_its_totals(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    long = "VeryLongCustomNodeClassNameFromSomeNodePack"
    fake.info = {f"{long}{i:05d}": {"input": {"required": {}}, "output": [],
                                    "category": f"pack{i % 300:03d}/sub"} for i in range(3000)}
    fake.info.update({f"Cloud{i:04d}{long}": dict(CLOUD) for i in range(500)})
    fake.models["loras"] = [f"lora_{i:05d}_{long}.safetensors" for i in range(5000)]
    fake.queue = {"queue_running": [], "queue_pending": [[n, f"pid-{n}", {}, {}, []] for n in range(60)]}
    out = await _call(ctx)
    assert len(out) <= cf._CAPABILITIES_MAX_CHARS, len(out)
    assert "Node types: 3500 (3000 in 300 categories below; 500 API (cloud) and 0 deprecated not listed)." in out
    assert "API (cloud) nodes present: 500: " in out and "more. A cloud node sends its inputs" in out
    assert "Model files: 5002 in 2 folders: loras 5000, checkpoints 2" in out
    assert "  ... and 40 more entries" in out, "the queue is bounded too"
    assert "more categories" in out
    node_section = out[out.index("Node types:"):out.index("Model files:")]
    assert len(node_section) <= cf._CAPABILITIES_SECTION_CHARS + 400
    # One folder in full is bounded as well.
    out = await _call(ctx, model_folder="loras")
    assert len(out) <= 5000 and "Model files in loras: 5000: " in out and "more" in out
    # A category of 3000 classes asked by name.
    out = await _call(ctx, node_class="pack001")
    assert out.count("\n") < 20 and len(out) <= cf._CAPABILITIES_MAX_CHARS and "Category pack001 (10 classes)" in out


def test_the_whole_answer_is_cut_at_its_bound_with_a_note():
    text = "x" * (cf._CAPABILITIES_MAX_CHARS * 2)
    cut = cf._capabilities_bounded(text)
    assert len(cut) <= cf._CAPABILITIES_MAX_CHARS
    assert cut.endswith('node_class="<category>" lists a category\'s classes and '
                        'model_folder="<folder>" one folder\'s files)')
    short = "y" * 100
    assert cf._capabilities_bounded(short) == short


# -- registration and the description ------------------------------------------------------------


def test_it_is_registered_off_by_default_asking_the_owner_and_queue_status_is_gone():
    tools = {t.name: t for t in cf.get_tools()}
    assert "comfyui_queue_status" not in tools
    entry = tools["comfyui_capabilities"]
    assert entry.default_enabled is False and entry.owner_approval_for_others is True
    assert entry.approval_check is not None
    props = entry.schema["parameters"]["properties"]
    assert set(props) == {"node_class", "model_folder", "api_url"}
    assert "never from /object_info or the model folders through the shell" in entry.schema["description"]
    assert "comfyui_capabilities" in tools["comfyui_submit"].schema["description"]


# -- the firewall profiles at start ---------------------------------------------------------------


def _rules(global_tools: Dict[str, Any], profile_tools: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    profiles = {"forge": {"tools": dict(profile_tools)}} if profile_tools is not None else {}
    profiles["no_tools"] = {"enabled": True}
    return {"dpc_agent": {"enabled": True, "tools": dict(global_tools)}, "agent_profiles": profiles}


@pytest.mark.parametrize("before, after", [
    ({"comfyui_queue_status": True}, True),
    ({"comfyui_queue_status": False}, False),
    ({}, False),                                                      # absent: the registry default
    ({"comfyui_queue_status": True, "comfyui_capabilities": False}, False),  # the person's newer choice wins
])
def test_a_profile_keeps_its_queue_status_choice_under_capabilities(tmp_path, before, after):
    path = tmp_path / "privacy_rules.json"
    path.write_text(json.dumps(_rules(before, before)), encoding="utf-8")
    firewall = ContextFirewall(path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    for tools in (stored["dpc_agent"]["tools"], stored["agent_profiles"]["forge"]["tools"]):
        assert tools["comfyui_capabilities"] is after
    assert firewall.dpc_agent_tools["comfyui_capabilities"] is after
    assert "tools" not in stored["agent_profiles"]["no_tools"], "no tools block is made"
    _, failures = firewall._get_registered_tool_defaults()
    if not failures:
        assert "comfyui_queue_status" not in stored["dpc_agent"]["tools"], "the old name is pruned"


def test_the_carry_touches_only_a_block_that_names_the_old_tool(tmp_path):
    path = tmp_path / "privacy_rules.json"
    path.write_text(json.dumps(_rules({"list_dir": True}, None)), encoding="utf-8")
    firewall = ContextFirewall(path)
    firewall.rules = _rules({"comfyui_queue_status": True}, {"list_dir": False})
    defaults = {"comfyui_capabilities": False, "list_dir": True}
    assert firewall._carry_replaced_tool_values(defaults) is True
    assert firewall.rules["dpc_agent"]["tools"]["comfyui_capabilities"] is True
    assert "comfyui_capabilities" not in firewall.rules["agent_profiles"]["forge"]["tools"]
    assert firewall._carry_replaced_tool_values(defaults) is False, "a second start changes nothing"
    # A replacing tool the registry does not have is not invented.
    firewall.rules = _rules({"comfyui_queue_status": True}, None)
    assert firewall._carry_replaced_tool_values({"list_dir": True}) is False


def test_the_old_name_is_a_retired_tool_a_skill_is_warned_about():
    assert REPLACED_TOOLS["comfyui_queue_status"] == "comfyui_capabilities"
    assert "comfyui_queue_status" in LEGACY_TOOL_ALIASES


# -- node names on a rich install, a category asked by name, an unknown class, the cut ---------------


def _install(categories: int, per: int, name: str = "Node") -> Dict[str, Any]:
    return {f"{name}{c:03d}_{i:03d}": {"input": {"required": {}}, "output": [],
                                       "category": f"pack{c:03d}/sub"}
            for c in range(categories) for i in range(per)}


@pytest.mark.asyncio
@pytest.mark.parametrize("categories, per, rows_named, names_each",
                         [(110, 12, 40, 1), (60, 20, 60, 1), (30, 40, 30, 2)])
async def test_a_rich_install_still_shows_class_names_across_its_categories(tmp_path, fake, categories,
                                                                           per, rows_named, names_each):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.info = _install(categories, per)
    out = await _call(ctx)
    section = out[out.index("Node types:"):out.index("Model files:")]
    assert len(section) <= cf._CAPABILITIES_SECTION_CHARS + 400
    rows = [r for r in section.splitlines() if r.startswith("  pack")]
    assert len(rows) == categories, "every category is listed with its count"
    named = [r for r in rows if r.count("Node") >= names_each]
    assert len(named) >= rows_named, (len(named), rows[-3:])
    assert all(r.endswith(", ...") for r in rows if "Node" in r), "a category not shown whole says so"


@pytest.mark.asyncio
async def test_a_small_install_shows_every_name_without_dots(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    out = await _call(ctx)
    assert "  sampling (2): KSampler, KSamplerAdvanced\n" in out
    assert "  loaders (1): CheckpointLoaderSimple\n" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("name, shown_at_least", [
    ("VeryLongCustomNodeClassNameFromSomeNodePackNumber", 150),
    ("Short", 300),
])
async def test_a_category_asked_by_name_gets_most_of_the_answer(tmp_path, fake, name, shown_at_least):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.info = {f"{name}{i:03d}": {"input": {"required": {}}, "output": [], "category": "rgthree"}
                 for i in range(300)}
    out = await _call(ctx, node_class="rgthree")
    assert len(out) <= cf._CAPABILITIES_MAX_CHARS
    assert "Category rgthree (300 classes)" in out
    assert out.count(name) >= shown_at_least, out.count(name)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_404", [True, False])
async def test_an_unknown_class_gets_close_names_whether_the_server_says_404_or_nothing(tmp_path, fake,
                                                                                      answer_404):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    fake.unknown_class_404 = answer_404
    out = await _call(ctx, node_class="KSampler2")
    assert "KSampler2: no such node class or category on this server; close names: KSampler" in out
    assert "Not read" not in out
    fake.down["/object_info/KSampler"] = "500"
    out = await _call(ctx, node_class="KSampler")
    assert "Not read: /object_info/KSampler (HTTP 500)" in out, "a real failure is still named"


@pytest.mark.asyncio
async def test_a_full_answer_cut_at_the_limit_keeps_the_workflows_and_the_limits(tmp_path, fake):
    ctx = _make_ctx(tmp_path, loop=asyncio.get_running_loop())
    ctx.dpc_service = _Service()
    folder = Path(ctx.agent_root) / "comfy-ui-workflows"
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(30):
        (folder / f"workflow_with_a_rather_long_name_{i:02d}.json").write_text(json.dumps({
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "x"}}}), encoding="utf-8")
    long = "VeryLongCustomNodeClassNameFromSomeNodePack"
    fake.info = {f"{long}{i:05d}": {"input": {"required": {}}, "output": [],
                                    "category": f"pack{i % 300:03d}/sub"} for i in range(3000)}
    fake.models.update({f"folder_{f:02d}_{long}": [f"model_{i}.safetensors" for i in range(3)]
                        for f in range(40)})
    fake.queue = {"queue_running": [[0, "run-0", {}, {}, []]],
                  "queue_pending": [[n, f"pid-{n}-{long}", {}, {}, []] for n in range(60)]}
    out = await _call(ctx)
    assert len(out) <= cf._CAPABILITIES_MAX_CHARS
    assert "workflow_with_a_rather_long_name_29.json" in out, "every listed workflow survives"
    assert "Limits of comfyui_propose_job" in out
