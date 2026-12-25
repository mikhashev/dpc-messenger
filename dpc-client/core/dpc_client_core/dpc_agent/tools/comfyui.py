"""
DPC Agent — ComfyUI tools (comfyui_capabilities, comfyui_submit, comfyui_check, comfyui_wait,
comfyui_convert, ...).

HTTP client tools for submitting workflows to a local ComfyUI server
and retrieving results. Transport layer for Phase 1 Forge spike.
comfyui_convert wraps ffmpeg for WEBP→MP4 conversion. comfyui_capabilities (ADR-057 D2) tells an
agent what the server can do, so it never reads `/object_info` or the model folders itself.

A call that names no `api_url` speaks to this node's ComfyUI address, `[comfyui] api_url`, set
in the UI (Mike, DPC Project #173); `DEFAULT_API_URL` is only that key's documented default.
`comfyui_submit` takes a batch of graphs in one call, so an agent never needs to POST to
ComfyUI itself (Mike, DPC Project #182).
"""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone
import inspect
import json
import logging
import pathlib
import re
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import httpx

from .registry import ToolEntry, ToolContext

if TYPE_CHECKING:
    from ...managers.comfyui_card import ComfyUIJob

log = logging.getLogger(__name__)

# The documented default of `[comfyui] api_url` only (Mike #173); a call reads the setting
# through `_resolve_api_url`. Pinned equal to `comfyui_card.DEFAULT_COMFYUI_API_URL` and the seed.
DEFAULT_API_URL = "http://127.0.0.1:8188"
# The most graphs one comfyui_submit batch takes; each becomes one DPC job in the card queue.
MAX_BATCH_GRAPHS = 64
POLL_INTERVAL_SEC = 3
POLL_MAX_ITERATIONS = 120
_STOP_CHECK_S = 0.2
_SUBMIT_READY_WAIT_S = 25.0
# ADR-057 Open Question 11, Mike's call 2026-12-13: the oldest upstream tag whose server
# has every call ADR-057 relies on; `/interrupt` with a `prompt_id` came last (v0.3.57).
MIN_COMFYUI_VERSION = "0.3.57"
# comfyui_capabilities: an agent's context is small, so the answer gives totals and is cut here.
_CAPABILITIES_MAX_CHARS = 10000
_CAPABILITIES_SECTION_CHARS = 2500
# node_class="<category>" is the agent's only way to a package's class names (it may not read
# /object_info itself), and such an answer holds little else: it gets most of the limit.
_CAPABILITIES_CATEGORY_CHARS = 9000
_CAPABILITIES_READ_S = 5.0
_OBJECT_INFO_READ_S = 15.0
_MAX_NODE_CLASSES = 4
# ComfyUI lists these beside the model folders; they hold no models.
_NOT_MODEL_FOLDERS = frozenset({"custom_nodes", "configs"})

COMFYUI_CARD_TOOL_NAMES = frozenset({"comfyui_submit", "comfyui_check", "comfyui_wait"})
COMFYUI_CARD_COST_LINE = (
    "Uses the GPU card (local ComfyUI): an idle local LLM engine yields the card "
    "while ComfyUI renders and reloads when done."
)
REMOTE_COMFYUI_COST_LINE = "Uses a remote ComfyUI server (does not occupy the local GPU card)."
_JOB_ID_IN_TEXT_RE = re.compile(r"(?<![0-9A-Za-z_])comfy_[0-9a-f]{12}(?![0-9A-Za-z_])")
_UNFINISHED_STATES = frozenset({"queued", "running"})

_client: Optional[httpx.AsyncClient] = None
_client_lock = threading.Lock()


def _resolve_api_url(api_url: Any = "") -> str:
    """`api_url` as given, else this node's ComfyUI address (`[comfyui] api_url`, set in the
    UI), else the documented default."""
    text = str(api_url or "").strip()
    if text:
        return text
    from ...managers.comfyui_card import get_comfyui_api_url
    return get_comfyui_api_url(default=DEFAULT_API_URL)


def _unreachable(api_url: str, detail: str = "") -> str:
    """The answer when ComfyUI does not answer at all: marked as an error for the agent loop
    (`loop.is_a_refusal_result` reads the warning mark), with what to check."""
    tail = f" ({detail})" if detail else ""
    return (f"⚠️ Error: cannot connect to ComfyUI at {api_url}{tail}. Is it running there? "
            f"This node's ComfyUI address is set in Settings ([comfyui] api_url); "
            f"do not retry in a loop, tell the owner.")


async def _start_comfyui_if_down(api_url: str) -> Any:
    """ADR-057 D1: the first ComfyUI call of an agent starts this node's ComfyUI when DPC
    supervises the address and nothing answers there; never waits for it, asks no approval. The
    supervisor's `ServerReadiness`; `not_supervised` (no install configured, or not this node's
    loopback address) leaves the tool as it was before S1."""
    from ...managers.comfyui_server_supervisor import get_comfyui_server_supervisor

    return await get_comfyui_server_supervisor().ensure(api_url, wait=False)


def _starting_text(api_url: str) -> str:
    return (f"ComfyUI was not running at {api_url}, so it holds no queue and no history now; DPC is "
            f"starting it (a start takes about a minute). Queue renders through comfyui_submit: a job "
            f"waits in DPC's queue until ComfyUI answers. Do not start ComfyUI yourself.")


# A graph in UI format is converted with ComfyUI's node list (/object_info), which a ComfyUI still
# starting cannot give, so the fixed converter was used and refused it.
_STARTING_CONVERT_HINT = ("\nComfyUI is starting now (DPC started it; about a minute): a graph in UI "
                          "format converts fully once it answers, so submit it again then, or pass "
                          "the graph in API format.")


async def _not_answering(api_url: str, detail: str = "") -> str:
    """The answer when nothing answers at `api_url`: DPC's ComfyUI is started when it supervises
    the address (ADR-057 D1), else the unreachable error as before."""
    ready = await _start_comfyui_if_down(api_url)
    if ready.state == "starting":
        return _starting_text(api_url)
    if ready.state == "failed":
        return _unreachable(api_url, ready.message)
    return _unreachable(api_url, detail)


def _get_client() -> httpx.AsyncClient:
    """Lazy-init module-level httpx client for connection reuse."""
    global _client
    with _client_lock:
        if _client is None or _client.is_closed:
            _client = httpx.AsyncClient(timeout=30.0, trust_env=False)
        return _client


# ── /object_info schema (drives generic UI->API conversion) ──────────────────
# object_info is large (~MBs) and only changes when custom nodes are added or
# ComfyUI restarts, so memoize per api_url for the life of the process.
_OBJECT_INFO_CACHE: Dict[str, dict] = {}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _looks_like_object_info(data: Any) -> bool:
    """True when `data` looks like ComfyUI's `{class_type: {input: ...}}` schema map,
    not an unrelated endpoint's `{queue_running: ...}` or error payload."""
    if not isinstance(data, dict) or not data:
        return False
    return any(
        isinstance(v, dict) and ("input" in v or "input_order" in v or "output" in v)
        for v in data.values()
    )


async def _fetch_object_info(
    client: httpx.AsyncClient,
    api_url: str,
    *,
    allow_fetch: bool = True,
    force_refresh: bool = False,
) -> dict:
    """Fetch + memoize ComfyUI /object_info (map class_type -> node schema).

    Returns {} on failure or when `allow_fetch=False` and the cache is empty,
    so callers can degrade cleanly. `force_refresh=True` bypasses the cache once
    (e.g. when a graph references a custom node installed after DPC started).
    """
    key = api_url.rstrip("/")
    if not force_refresh:
        cached = _OBJECT_INFO_CACHE.get(key)
        if cached:
            return cached
    if not allow_fetch:
        return {}
    try:
        resp = await client.get(f"{key}/object_info", timeout=30.0)
        resp.raise_for_status()
        data = resp.json()
        if _looks_like_object_info(data):
            _OBJECT_INFO_CACHE[key] = data
            return data
    except Exception as e:  # noqa: BLE001 - degraded mode, not fatal
        log.warning("comfyui _fetch_object_info failed: %s", e)
    return {}


async def _fetch_logs(client: httpx.AsyncClient, api_url: str, keyword: str = "", max_lines: int = 100) -> str:
    """Fetch ComfyUI server logs (GET /internal/logs), filter, tail, strip ANSI."""
    resp = await client.get(f"{api_url.rstrip('/')}/internal/logs")
    resp.raise_for_status()
    text = resp.text
    lines: List[str] = []
    try:
        parsed = resp.json()
        if isinstance(parsed, str):
            lines = parsed.split("\n")
        elif isinstance(parsed, dict) and isinstance(parsed.get("entries"), list):
            lines = [e.get("m", "") if isinstance(e, dict) else str(e) for e in parsed["entries"]]
        else:
            lines = text.split("\n")
    except Exception:  # noqa: BLE001 - non-JSON body, treat as raw text
        lines = text.split("\n")
    lines = [ln for ln in lines if ln]
    if keyword:
        kw = keyword.lower()
        lines = [ln for ln in lines if kw in ln.lower()]
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    return "\n".join(_ANSI_RE.sub("", ln) for ln in lines)


# ── Schema-driven widget/link classification ─────────────────────────────────
# A COMBO input's type-spec[0] is a list of choices, caught by the isinstance
# check below. Scalar/upload widget types are named strings. KNOWN GAP: an
# exotic custom widget type whose type-spec[0] is a string NOT in this set would
# be misread as a link. IMAGEUPLOAD (LoadImage file picker) is included; if a
# future node uses another bare widget-type string, add it here.
_WIDGET_SCALAR_TYPES = frozenset(
    {"INT", "FLOAT", "STRING", "BOOLEAN", "COMBO", "IMAGEUPLOAD", "COMFY_DYNAMICCOMBO_V3"}
)
_SKIP_UI_TYPES = frozenset({"Reroute", "Note", "MarkdownNote", "PrimitiveNode"})


def _input_spec(node_def: dict, name: str):
    inp = node_def.get("input", {}) or {}
    return (inp.get("required") or {}).get(name) or (inp.get("optional") or {}).get(name)


def _is_widget_input(spec) -> bool:
    """A ComfyUI input is a widget (value) when its type-spec[0] is a list of
    choices (COMBO) or a scalar widget type; otherwise it's a link (MODEL/CLIP/…)."""
    if not spec:
        return False
    type_spec = spec[0]
    if isinstance(type_spec, list):
        return True
    return type_spec in _WIDGET_SCALAR_TYPES


def _has_control_after_generate(spec) -> bool:
    """seed/noise_seed carry a phantom 'fixed'/'randomize' entry in widgets_values
    that maps to no named input — detect it so we can skip that slot."""
    if not spec or len(spec) < 2 or not isinstance(spec[1], dict):
        return False
    return spec[1].get("control_after_generate") is True


def _ordered_input_names(node_def: dict) -> List[str]:
    names: List[str] = []
    order = node_def.get("input_order")
    if order:
        names += list(order.get("required", []) or [])
        names += list(order.get("optional", []) or [])
    else:
        inp = node_def.get("input", {}) or {}
        names += list((inp.get("required") or {}).keys())
        names += list((inp.get("optional") or {}).keys())
    return names


def _required_input_names(node_def: dict) -> List[str]:
    """Ordered required input names from `input_order.required` plus `input.required`."""
    names: List[str] = []
    seen = set()
    order = node_def.get("input_order")
    if isinstance(order, dict):
        for n in order.get("required", []) or []:
            if isinstance(n, str) and n not in seen:
                seen.add(n)
                names.append(n)
    inp_req = (node_def.get("input") or {}).get("required") or {}
    if isinstance(inp_req, dict):
        for n in inp_req:
            if isinstance(n, str) and n not in seen:
                seen.add(n)
                names.append(n)
    return names


def _dynamic_combo_options(spec: Any) -> List[dict]:
    """Options list for a `COMFY_DYNAMICCOMBO_V3` input spec, or [] otherwise."""
    if not isinstance(spec, list) or len(spec) < 2:
        return []
    if spec[0] != "COMFY_DYNAMICCOMBO_V3" or not isinstance(spec[1], dict):
        return []
    opts = spec[1].get("options")
    if not isinstance(opts, list):
        return []
    return [o for o in opts if isinstance(o, dict)]


def _format_missing_input_hint(spec: Any) -> str:
    """Short non-filling hint naming valid choices for combo/dynamic-combo inputs."""
    dyn_opts = _dynamic_combo_options(spec)
    if dyn_opts:
        keys = [str(o.get("key")) for o in dyn_opts if o.get("key") is not None]
        if keys:
            shown = ", ".join(keys[:6]) + (", ..." if len(keys) > 6 else "")
            return f" (options: {shown})"
        return ""
    if isinstance(spec, list) and spec and isinstance(spec[0], list):
        choices = [str(c) for c in spec[0] if isinstance(c, (str, int, float, bool))]
        if choices:
            shown = ", ".join(choices[:6]) + (", ..." if len(choices) > 6 else "")
            if len(shown) <= 100:
                return f" (choices: {shown})"
    return ""


def _validate_graph_against_object_info(graph: Dict[str, Any], object_info: dict) -> List[str]:
    """Check every API-graph node against `/object_info` without mutating `graph`.

    Catches unknown node classes and missing `required` inputs (including
    nested required inputs selected by a `COMFY_DYNAMICCOMBO_V3` value such as
    SaveVideo `format`) before queueing so ComfyUI cannot accept a graph that
    fails at the end of a long render. Never fills defaults (Mike's call).
    """
    errors: List[str] = []
    for node_id, node in graph.items():
        if not isinstance(node, dict):
            continue
        ct = node.get("class_type")
        if not ct or not isinstance(ct, str):
            errors.append(f"node {node_id}: missing class_type")
            continue
        node_def = object_info.get(ct)
        if not isinstance(node_def, dict):
            errors.append(
                f"node {node_id} ({ct}): unknown node class (not in /object_info — custom node not installed?)"
            )
            continue
        raw_inputs = node.get("inputs")
        if raw_inputs is None:
            inputs: Dict[str, Any] = {}
        elif not isinstance(raw_inputs, dict):
            errors.append(f"node {node_id} ({ct}): 'inputs' must be an object")
            continue
        else:
            inputs = raw_inputs

        inp_req = (node_def.get("input") or {}).get("required") or {}
        for req_name in _required_input_names(node_def):
            spec = inp_req.get(req_name) if isinstance(inp_req, dict) else None
            # IMAGEUPLOAD is a synthetic UI button widget paired with LoadImage.image.
            if isinstance(spec, list) and spec and spec[0] == "IMAGEUPLOAD":
                continue
            val = inputs.get(req_name)
            if req_name not in inputs or val is None:
                errors.append(
                    f"node {node_id} ({ct}): missing required input '{req_name}'"
                    + _format_missing_input_hint(spec)
                )
                continue
            dyn_opts = _dynamic_combo_options(spec)
            if dyn_opts and not isinstance(val, list):
                matched = next((o for o in dyn_opts if o.get("key") == val), None)
                if matched is not None:
                    sub_req = (matched.get("inputs") or {}).get("required") or {}
                    if isinstance(sub_req, dict):
                        for sub_name, sub_spec in sub_req.items():
                            if isinstance(sub_spec, list) and sub_spec and sub_spec[0] == "IMAGEUPLOAD":
                                continue
                            flat_ok = sub_name in inputs and inputs[sub_name] is not None
                            dotted_key = f"{req_name}.{sub_name}"
                            dotted_ok = dotted_key in inputs and inputs[dotted_key] is not None
                            if not (flat_ok or dotted_ok):
                                errors.append(
                                    f"node {node_id} ({ct}): missing required input '{sub_name}' "
                                    f"(required when {req_name}={val!r})"
                                    + _format_missing_input_hint(sub_spec)
                                )
    return errors


def _format_validation_refusal(val_errors: Sequence[str]) -> str:
    """Consistent refusal message for both submit-time and dispatch-time validation."""
    return (
        "Graph validation failed (nothing queued; no defaults were filled):\n  "
        + "\n  ".join(val_errors)
        + "\nFix the graph and call comfyui_submit again; nothing ran."
    )


async def validate_graph_live(
    client: httpx.AsyncClient,
    api_url: str,
    graph: Dict[str, Any],
    *,
    allow_fetch: bool = True,
    allow_refresh_on_error: Optional[bool] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Validate `graph` against cached/live `/object_info`, returning `(refusal, warning)`.

    Refreshes `/object_info` at most once when an error occurs against a previously
    cached schema so newly installed custom nodes do not stick as stale unknowns.
    """
    key = api_url.rstrip("/")
    was_cached = bool(_OBJECT_INFO_CACHE.get(key))
    object_info = await _fetch_object_info(client, api_url, allow_fetch=allow_fetch)
    if not object_info:
        warn = (
            "ComfyUI is starting and /object_info is not cached yet — required-input validation did not run."
            if not allow_fetch else
            "/object_info was unreachable — required-input validation did not run."
        )
        return None, warn
    val_errors = _validate_graph_against_object_info(graph, object_info)
    can_refresh = (was_cached if allow_refresh_on_error is None else allow_refresh_on_error) and allow_fetch
    if val_errors and can_refresh:
        fresh = await _fetch_object_info(client, api_url, allow_fetch=True, force_refresh=True)
        if fresh:
            val_errors = _validate_graph_against_object_info(graph, fresh)
    if val_errors:
        return _format_validation_refusal(val_errors), None
    return None, None


def _convert_ui_to_api_schema(wf: dict, object_info: dict) -> Tuple[dict, List[str]]:
    """Generic UI/graph -> API conversion driven by /object_info.

    Unlike the fixed-whitelist _convert_ui_to_api, this maps ANY installed node
    (incl. custom nodes) by reading its input schema: each input is classified
    widget-vs-link from object_info, widgets_values are mapped positionally to the
    widget inputs (skipping the phantom control_after_generate slot), and linked
    inputs come from the node's inputs[] array. Nodes absent from object_info are
    warned + skipped (never raised). Returns (api_graph, warnings).
    """
    nodes = wf.get("nodes", [])
    links = wf.get("links", [])
    if not nodes:
        return wf, []

    link_map: Dict[int, Tuple[str, int]] = {}
    for link in links:
        if isinstance(link, list) and len(link) >= 3:
            link_map[link[0]] = (str(link[1]), link[2])

    node_ids = {str(n.get("id")) for n in nodes}
    api: Dict[str, Any] = {}
    warnings: List[str] = []

    for node in nodes:
        nid = str(node.get("id"))
        ct = node.get("class_type") or node.get("type", "")
        if not ct or ct in _SKIP_UI_TYPES:
            continue
        node_def = object_info.get(ct)
        if not node_def:
            warnings.append(
                f"node {nid} ({ct}): not in /object_info — custom node not installed? skipped"
            )
            continue

        inputs: Dict[str, Any] = {}

        # Linked inputs first (by name), so a widget converted-to-input is detected below.
        for inp in node.get("inputs", []) or []:
            if isinstance(inp, dict) and inp.get("link") is not None:
                li = link_map.get(inp["link"])
                if li and li[0] in node_ids:
                    inputs[inp["name"]] = [li[0], li[1]]

        # Widget inputs positionally from widgets_values, skipping any already wired
        # as a link (converted-to-input widget carries no widgets_values slot).
        wv = node.get("widgets_values", []) or []
        wi = 0
        for name in _ordered_input_names(node_def):
            spec = _input_spec(node_def, name)
            if not _is_widget_input(spec):
                continue
            if name in inputs:  # converted to input (linked) — no widget value present
                continue
            if wi >= len(wv):
                break
            val = wv[wi]
            inputs[name] = val
            wi += 1
            if _has_control_after_generate(spec) and wi < len(wv):
                wi += 1  # skip phantom control_after_generate value
            dyn_opts = _dynamic_combo_options(spec)
            if dyn_opts:
                matched = next((o for o in dyn_opts if o.get("key") == val), None)
                if matched is not None:
                    sub_groups = matched.get("inputs") or {}
                    for group_key in ("required", "optional"):
                        sub_dict = sub_groups.get(group_key) or {}
                        if not isinstance(sub_dict, dict):
                            continue
                        for sub_name, sub_spec in sub_dict.items():
                            if not _is_widget_input(sub_spec):
                                continue
                            if sub_name in inputs or f"{name}.{sub_name}" in inputs:
                                continue
                            if wi >= len(wv):
                                break
                            inputs[sub_name] = wv[wi]
                            wi += 1
                            if _has_control_after_generate(sub_spec) and wi < len(wv):
                                wi += 1
        # NB: leftover widgets_values here is NOT a reliable "unknown widget type"
        # signal — a widget converted-to-input keeps its stale default in
        # widgets_values while we (correctly) take the link, so the slot is left
        # over benignly. The _WIDGET_SCALAR_TYPES known-gap stays a documented
        # limitation rather than a noisy runtime warning.

        api[nid] = {"class_type": ct, "inputs": inputs}
        title = node.get("title") or (node.get("_meta") or {}).get("title")
        if title and title != ct:
            api[nid]["_meta"] = {"title": title}

    return api, warnings


def _format_node_errors(node_errors: dict) -> str:
    """Format ComfyUI node_errors into a readable string for the agent."""
    lines = []
    for node_id, errs in node_errors.items():
        cls = errs.get("class_type", node_id)
        for err in errs.get("errors", []):
            msg = err.get("message", str(err))
            lines.append(f"  node {node_id} ({cls}): {msg}")
    return "\n".join(lines) if lines else str(node_errors)


def _collect_outputs(entry: dict) -> List[str]:
    """Extract all output file paths from a ComfyUI history entry."""
    outputs = []
    for _node_id, node_output in entry.get("outputs", {}).items():
        for key in ("images", "videos", "audio", "gifs"):
            for item in node_output.get(key, []):
                filename = item.get("filename", "")
                subfolder = item.get("subfolder", "")
                if subfolder:
                    outputs.append(f"{subfolder}/{filename}")
                else:
                    outputs.append(filename)
    return outputs


# Node class_types whose widgets_values this converter knows how to map to
# named API inputs. A UI-format node OUTSIDE this set that carries
# widgets_values would silently lose them (e.g. LoadImage's image filename),
# producing an invalid graph. _convert_ui_to_api raises instead of dropping —
# the caller should export such workflows in API format ("Save (API Format)").
_HANDLED_WIDGET_TYPES = {
    "UNETLoader", "CLIPLoader", "VAELoader", "CLIPTextEncode",
    "EmptyLatentImage", "EmptySD3LatentImage", "EmptyHunyuanLatentVideo",
    "KSampler", "SaveImage", "SaveAnimatedWEBP", "CreateVideo",
    "SaveVideo", "SaveWEBM",
}


def _convert_ui_to_api(wf: dict) -> dict:
    """Convert ComfyUI UI/graph format (nodes+links) to API prompt format.

    Raises ValueError if the graph contains node types whose widget values
    cannot be mapped (the converter only knows a fixed set; custom nodes like
    Bernini-R are unsupported). Callers should export those in API format.
    """
    nodes = wf.get("nodes", [])
    links = wf.get("links", [])
    if not nodes:
        return wf

    link_map = {}
    for link in links:
        link_id, src_node, src_slot = link[0], link[1], link[2]
        link_map[link_id] = (str(src_node), src_slot)

    api = {}
    unconvertible = set()
    for node in nodes:
        nid = str(node["id"])
        ct = node.get("class_type") or node.get("type", "")
        wv = node.get("widgets_values", [])
        inp_defs = node.get("inputs", [])

        if wv and ct not in _HANDLED_WIDGET_TYPES:
            unconvertible.add(ct)

        inputs = {}
        for inp in inp_defs:
            if isinstance(inp, dict) and inp.get("link") is not None:
                link_id = inp["link"]
                if link_id in link_map:
                    inputs[inp["name"]] = list(link_map[link_id])

        if ct == "UNETLoader":
            inputs["unet_name"] = wv[0] if len(wv) > 0 else ""
            inputs["weight_dtype"] = wv[1] if len(wv) > 1 else "default"
        elif ct == "CLIPLoader":
            inputs["clip_name"] = wv[0] if len(wv) > 0 else ""
            inputs["type"] = wv[1] if len(wv) > 1 else "stable_diffusion"
        elif ct == "VAELoader":
            inputs["vae_name"] = wv[0] if len(wv) > 0 else ""
        elif ct == "CLIPTextEncode":
            inputs["text"] = wv[0] if len(wv) > 0 else ""
        elif ct in ("EmptyLatentImage", "EmptySD3LatentImage"):
            inputs["width"] = wv[0] if len(wv) > 0 else 512
            inputs["height"] = wv[1] if len(wv) > 1 else 512
            inputs["batch_size"] = wv[2] if len(wv) > 2 else 1
        elif ct == "EmptyHunyuanLatentVideo":
            inputs["width"] = wv[0] if len(wv) > 0 else 832
            inputs["height"] = wv[1] if len(wv) > 1 else 480
            inputs["length"] = wv[2] if len(wv) > 2 else 41
            inputs["batch_size"] = wv[3] if len(wv) > 3 else 1
        elif ct == "KSampler":
            inputs["seed"] = wv[0] if len(wv) > 0 else 0
            if len(wv) > 1 and isinstance(wv[1], str):
                inputs["control_after_generate"] = wv[1]
            inputs["steps"] = wv[2] if len(wv) > 2 else 20
            inputs["cfg"] = wv[3] if len(wv) > 3 else 7.0
            inputs["sampler_name"] = wv[4] if len(wv) > 4 else "euler"
            inputs["scheduler"] = wv[5] if len(wv) > 5 else "normal"
            inputs["denoise"] = wv[6] if len(wv) > 6 else 1.0
        elif ct == "SaveImage":
            inputs["filename_prefix"] = wv[0] if len(wv) > 0 else "ComfyUI"
        elif ct == "SaveAnimatedWEBP":
            inputs["filename_prefix"] = wv[0] if len(wv) > 0 else "ComfyUI"
            inputs["fps"] = wv[1] if len(wv) > 1 else 6.0
            inputs["lossless"] = wv[2] if len(wv) > 2 else True
            inputs["quality"] = wv[3] if len(wv) > 3 else 80
            inputs["method"] = wv[4] if len(wv) > 4 else "default"
        elif ct == "CreateVideo":
            inputs["fps"] = wv[0] if len(wv) > 0 else 8.0
        elif ct == "SaveVideo":
            inputs["filename_prefix"] = wv[0] if len(wv) > 0 else "video/ComfyUI"
            inputs["format"] = wv[1] if len(wv) > 1 else "auto"
            inputs["codec"] = wv[2] if len(wv) > 2 else "auto"
        elif ct == "SaveWEBM":
            inputs["filename_prefix"] = wv[0] if len(wv) > 0 else "ComfyUI"
            inputs["codec"] = wv[1] if len(wv) > 1 else "vp9"
            inputs["fps"] = wv[2] if len(wv) > 2 else 24.0
            inputs["crf"] = wv[3] if len(wv) > 3 else 32.0

        api[nid] = {"class_type": ct, "inputs": inputs}

    if unconvertible:
        raise ValueError(
            "UI-format workflow contains node types this tool cannot convert "
            "(their widget values would be lost): "
            + ", ".join(sorted(unconvertible))
            + ". Re-export it in API format via ComfyUI 'Save (API Format)' and "
            "submit that file (or pass it as workflow_json) — API-format graphs "
            "are submitted as-is with no lossy conversion."
        )

    return api


def _is_ui_format(wf: dict) -> bool:
    """Detect if workflow is in UI/graph format (has nodes array) vs API format."""
    return "nodes" in wf and isinstance(wf["nodes"], list)


def _resolve_workflow_path(ctx: ToolContext, workflow: str) -> Optional[pathlib.Path]:
    """Resolve a workflow filename to an existing path.

    Order: (1) absolute path as given, (2) path as given relative to cwd,
    (3) under <agent_root>/comfy-ui-workflows/. Returns None if not found.
    Absolute paths let agents reference workflows kept outside the sandbox
    (e.g. a project repo's comfy-workflows/ dir).
    """
    p = pathlib.Path(workflow)
    if p.is_absolute() and p.exists():
        return p
    if p.exists():
        return p
    if ctx.agent_root:
        candidate = pathlib.Path(ctx.agent_root) / "comfy-ui-workflows" / workflow
        if candidate.exists():
            return candidate
    return None


# Source-node fields (in priority order) that hold the prompt text when the
# positive CLIPTextEncode's `text` is fed by a link (e.g. SimplePromptBatcher).
_PROMPT_SOURCE_FIELDS = ("prompts", "text", "prompt", "string", "value")


def _inject_prompt(graph: dict, prompt: str) -> Optional[str]:
    """Inject `prompt` into the positive prompt source of an API-format graph.

    Handles two shapes:
    - positive CLIPTextEncode.text is a direct widget string -> set it;
    - positive CLIPTextEncode.text is a link -> follow one hop to the source node
      (SimplePromptBatcher, a text/primitive node, …) and set its first string
      field named prompts/text/prompt/string/value.

    Returns a warning string if the prompt could not be placed, else None.
    """
    target = None
    for node in graph.values():
        if isinstance(node, dict) and node.get("class_type") == "CLIPTextEncode":
            title = str((node.get("_meta") or {}).get("title", "")).lower()
            if "negative" in title:
                continue
            target = node
            break
    if target is None:
        return None  # no positive CLIPTextEncode — nothing to inject into

    inputs = target.get("inputs", {})
    text_val = inputs.get("text")

    # Direct widget string on the encoder.
    if isinstance(text_val, str):
        inputs["text"] = prompt
        return None

    # Linked source: [source_node_id, slot] -> trace one hop.
    if isinstance(text_val, list) and text_val:
        src = graph.get(str(text_val[0]))
        if not isinstance(src, dict):
            return f"prompt not injected: text link points to missing node {text_val[0]}"
        src_inputs = src.get("inputs", {})
        for key in _PROMPT_SOURCE_FIELDS:
            if isinstance(src_inputs.get(key), str):
                src_inputs[key] = prompt
                return None
        return (
            f"prompt not injected: source node {text_val[0]} "
            f"({src.get('class_type')}) has no string text field "
            f"(looked for {'/'.join(_PROMPT_SOURCE_FIELDS)})"
        )

    return None


def _set_save_prefix(graph: dict, save_prefix: str) -> Optional[str]:
    """Set filename_prefix on every save node in the API graph (SaveImage,
    TS_SaveSVGString, SaveVideo/SaveWEBM/SaveAnimatedWEBP, …). Lets sequential or
    batch runs write named files (icon_brain_….svg) instead of colliding on a
    shared default name. Returns a warning if no save node was found."""
    n = 0
    for node in graph.values():
        if isinstance(node, dict):
            inp = node.get("inputs")
            if isinstance(inp, dict) and "filename_prefix" in inp:
                inp["filename_prefix"] = save_prefix
                n += 1
    if n == 0:
        return "save_prefix given but no save node with a filename_prefix field was found"
    return None


def _effective_params(graph: dict) -> str:
    """Scan the final submitted graph for the LoadImage.image filename and the
    first frame-count field, duck-typed by input name (video node class_types
    differ across LTX/Wan/Bernini workflows, but all use a 'length' input) —
    same style as the filename_prefix scan in _set_save_prefix. Returns a
    ' | image=... | length=... frames' suffix, omitting a part not found.
    Makes a silently-stale image/length visible in the first Queued message
    instead of only after the render completes."""
    image_val = None
    length_val = None
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if image_val is None and node.get("class_type") == "LoadImage":
            img = inputs.get("image")
            if isinstance(img, str) and img:
                image_val = img
        if length_val is None and "length" in inputs:
            length_val = inputs.get("length")
    parts = []
    if image_val is not None:
        parts.append(f"image={image_val}")
    if length_val is not None:
        parts.append(f"length={length_val} frames")
    return " | " + " | ".join(parts) if parts else ""


def _ctx_dict(ctx: ToolContext, name: str) -> Dict[str, Any]:
    """Per-context dict kept across tool calls in the same turn."""
    value = getattr(ctx, name, None)
    if not isinstance(value, dict):
        value = {}
        setattr(ctx, name, value)
    return value


def _turn_context(ctx: ToolContext) -> Tuple[str, str, str]:
    """Return `(agent_id, conversation_id, turn_id)` for this ToolContext."""
    from ...process_registry import SPAWN_ORIGIN

    origin = SPAWN_ORIGIN.get()
    agent = getattr(ctx, "_agent", None)
    agent_root = getattr(agent, "agent_root", None) or getattr(ctx, "agent_root", None)
    agent_id = (
        getattr(agent_root, "name", None)
        or (origin.agent_id if origin is not None else "")
        or "unknown"
    )
    conversation_id = (
        getattr(ctx, "conversation_id", None)
        or getattr(ctx, "current_task_id", None)
        or (origin.conversation_id if origin is not None else "")
        or ""
    )
    turn_id = (
        getattr(ctx, "turn_id", None)
        or (origin.turn_id if origin is not None else "")
        or ""
    )
    return str(agent_id), str(conversation_id), str(turn_id)


def _local_alias_held() -> Optional[str]:
    """The local alias this turn holds the GPU card on, or None."""
    from ...managers.llama_server_supervisor import current_card_hold

    hold = current_card_hold()
    if hold is None or not getattr(hold, "live", False):
        return None
    alias = getattr(hold, "alias", None)
    return alias if isinstance(alias, str) and alias else None


def _turn_stopped(ctx: ToolContext) -> bool:
    """Whether Stop or Kill has been requested on this turn."""
    for name in ("turn_stop_event", "turn_kill_event"):
        event = getattr(ctx, name, None)
        try:
            if event is not None and event.is_set():
                return True
        except Exception:
            continue
    _, _, turn_id = _turn_context(ctx)
    if turn_id:
        try:
            from ...process_registry import get_registry
            return bool(get_registry().turn_was_killed(turn_id))
        except Exception:
            return False
    return False


def _wake_routing_context(ctx: ToolContext) -> Dict[str, Any]:
    """Capture agent alias, Telegram reply chat, source, ADR-053 asker, and depth for wake-once."""
    agent = getattr(ctx, "_agent", None)
    raw_alias = getattr(agent, "_wake_alias", None)
    provider_alias = str(raw_alias) if isinstance(raw_alias, str) and raw_alias else None
    raw_tg = getattr(ctx, "reply_telegram_chat_id", None)
    reply_tg = str(raw_tg) if raw_tg else None
    raw_source = getattr(ctx, "message_source", None)
    message_source = str(raw_source) if raw_source else None
    asker = None
    try:
        from .core import _asker_record
        asker = _asker_record(ctx)
    except Exception:
        asker = None
    try:
        wake_depth = max(0, int(getattr(ctx, "check_back_depth", 0) or 0))
    except (TypeError, ValueError):
        wake_depth = 0
    return {
        "provider_alias": provider_alias,
        "reply_telegram_chat_id": reply_tg,
        "message_source": message_source,
        "asker": asker,
        "wake_depth": wake_depth,
    }


def _job_owner_kwargs(ctx: ToolContext) -> Dict[str, Any]:
    """Owner identity fields checked before inline check/wait can suppress a job's wake."""
    agent_id, conversation_id, _ = _turn_context(ctx)
    routing = _wake_routing_context(ctx)
    return {
        "agent_id": agent_id,
        "conversation_id": conversation_id,
        "asker": routing.get("asker"),
    }


def _is_job_owner(ctx: ToolContext, job: Any) -> bool:
    if job is None:
        return False
    from ...managers.comfyui_card import ComfyUICardCoordinator

    return ComfyUICardCoordinator._caller_owns_job(job, **_job_owner_kwargs(ctx))


def _comfyui_wake_notice(job_id: str, reason_prefix: str = "", *, wake_requested: bool = True, max_depth: int = 3) -> str:
    prefix = f"{reason_prefix} " if reason_prefix else ""
    if not wake_requested:
        return (
            f"Automatic wake limit ({max_depth}) reached on this chain (job_id={job_id}) — "
            f"{prefix}tell the user what is still queued and ask them to check later."
        )
    return (
        f"Queued for automatic wake-on-completion (job_id={job_id}). "
        f"{prefix}Do NOT poll or schedule a timed check_back (ETA estimates are unreliable): "
        f"you can queue any remaining renders now and finish your reply; DPC will wake you once "
        f"automatically when your ComfyUI queue finishes (or immediately if a job fails)."
    )


def _register_comfyui_turn(ctx: ToolContext, coordinator: Any, job: Any) -> None:
    """Register `turn_id` in `ctx._comfyui_turns` and on `coordinator` with `job`'s chat key."""
    from ...managers.comfyui_card import _wake_key

    _, _, turn_id = _turn_context(ctx)
    if not turn_id:
        return
    finished = getattr(ctx, "_comfyui_finished_turns", None)
    if isinstance(finished, dict) and turn_id in finished:
        return
    agent_id = getattr(job, "agent_id", "") or _turn_context(ctx)[0]
    _ctx_dict(ctx, "_comfyui_turns")[turn_id] = agent_id
    if getattr(ctx, "_comfyui_managed_turn", False):
        coordinator.mark_turn_active(turn_id, _wake_key(job))


def finish_comfyui_turn(ctx: Optional[ToolContext], turn_id: str) -> None:
    """Release turn-level ComfyUI batch guard when `turn_id` ends in `run_llm_loop`."""
    if not turn_id:
        return
    from ...managers import comfyui_card as _cc

    if ctx is not None:
        finished = _ctx_dict(ctx, "_comfyui_finished_turns")
        finished.pop(turn_id, None)
        finished[turn_id] = True
        while len(finished) > _cc._MAX_FINISHED_TURNS:
            finished.pop(next(iter(finished)), None)
    turns = getattr(ctx, "_comfyui_turns", None) if ctx is not None else None
    if isinstance(turns, dict) and turn_id in turns:
        _cc.get_comfyui_coordinator().finish_turn(turn_id)
    elif _cc._coordinator is not None:
        _cc._coordinator.finish_turn(turn_id)


def comfyui_check_back_delay_s(job: "ComfyUIJob") -> int:
    """When to come back to `job`: its expected duration plus cold-start reload."""
    from ...managers.comfyui_card import CHECK_BACK_COLD_START_S, COMFYUI_UNKNOWN_ETA_S

    eta = getattr(job, "eta_s", None)
    return int(round((eta or COMFYUI_UNKNOWN_ETA_S) + CHECK_BACK_COLD_START_S))


def comfyui_return_text(job: "ComfyUIJob") -> str:
    """Wake text for an approval-free check_back to `job`."""
    return (
        f"Check back on ComfyUI job {job.job_id}, which you submitted: "
        f"call comfyui_check with prompt_id \"{job.job_id}\" for its state and outputs."
    )


def _own_unfinished_comfyui_job(ctx: ToolContext, job_id: str) -> Optional["ComfyUIJob"]:
    """Return `job_id` when this agent proposed it in this chat and it is still queued or running."""
    from ...managers.comfyui_card import get_comfyui_coordinator

    try:
        job = get_comfyui_coordinator().get_job(job_id)
    except Exception:
        log.debug("check_back: ComfyUI job %s could not be read", job_id, exc_info=True)
        return None
    if job is None or getattr(job, "state", None) not in _UNFINISHED_STATES:
        return None
    agent_id, conversation_id, _ = _turn_context(ctx)
    if not agent_id or agent_id == "unknown" or not conversation_id:
        return None
    if getattr(job, "agent_id", None) != agent_id or getattr(job, "conversation_id", None) != conversation_id:
        return None
    return job


def own_comfyui_job_to_return_to(ctx: ToolContext, data: Any) -> Optional["ComfyUIJob"]:
    """The ComfyUI job a check_back's task_data names when owned by this agent in this chat and unfinished."""
    if not isinstance(data, dict):
        return None
    if "comfyui_job_id" in data:
        job_id = data.get("comfyui_job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            return None
        return _own_unfinished_comfyui_job(ctx, job_id.strip())
    named: List[str] = []
    for value in data.values():
        if isinstance(value, str):
            named.extend(m for m in _JOB_ID_IN_TEXT_RE.findall(value) if m not in named)
    found = [job for job in (_own_unfinished_comfyui_job(ctx, jid) for jid in named) if job is not None]
    return found[0] if len(found) == 1 else None


def cancel_comfyui_jobs_of_stopped_turn(ctx: Optional[ToolContext], turn_id: str) -> int:
    """Cancel queued local ComfyUI jobs proposed in stopped turn `turn_id`."""
    turns = getattr(ctx, "_comfyui_turns", None) if ctx is not None else None
    if not turn_id or not isinstance(turns, dict) or turn_id not in turns:
        return 0
    agent_id = turns[turn_id]
    from ...managers.comfyui_card import get_comfyui_coordinator

    cancelled = get_comfyui_coordinator().cancel_queued_of_turn(turn_id, agent_id)
    count = int(cancelled or 0)
    if count:
        log.info("Stop of turn %s: cancelled %d queued ComfyUI job(s)", turn_id, count)
    return count


def _owner_stop_tool_message(job: Any) -> str:
    """Tool answer matching the owner-stop wake prompt so waiting calls do not auto-resubmit."""
    from ...managers.comfyui_card import owner_cancel_words

    jid = getattr(job, "job_id", "") or ""
    suffix = f"; job_id={jid}" if jid else ""
    return (
        f"Cancelled by the owner ({owner_cancel_words(getattr(job, 'error', None))}{suffix}). "
        "The owner stopped this ComfyUI render from DPC. Do not re-submit it automatically; "
        "report the stop to the user."
    )


def _agent_cancel_tool_message(job: Any) -> str:
    jid = getattr(job, "job_id", "") or ""
    return f"Cancelled by you (comfyui_cancel_job; job_id={jid})."


def _is_stopped_from_dpc(job: Any) -> bool:
    """Whether the owner or the job's agent asked DPC to stop `job`."""
    return job is not None and (
        getattr(job, "cancelled_by", None) in ("owner", "agent")
        or bool(getattr(job, "_owner_stop_requested", False))
        or bool(getattr(job, "_owner_stop_sent", False))
    )


def _cancel_all_flag(value: Any) -> bool:
    """`all_queued` as the model may send it: a bool, or "true" / "1" / "yes"."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value is True


def _end_stopped_from_dpc(job: Any, may_write: bool) -> str:
    """The answer for a job DPC was asked to stop and that ComfyUI ended; `may_write` (the
    caller owns the job) records the end if the coordinator has not yet."""
    from ...managers.comfyui_card import _mark_cancelled_from_dpc

    if may_write and getattr(job, "state", None) in _UNFINISHED_STATES:
        _mark_cancelled_from_dpc(job)
    # Before the coordinator records the end, the stop's asker says who (Anti's review).
    if (getattr(job, "cancelled_by", None) or getattr(job, "_stop_requested_by", None)) == "agent":
        return _agent_cancel_tool_message(job)
    return _owner_stop_tool_message(job)


def _terminal_job_message(job: Any) -> Optional[str]:
    """Format terminal ComfyUIJob state (`done` / `failed` / `cancelled`), or None if unfinished."""
    state = getattr(job, "state", None)
    if state == "done":
        outputs = getattr(job, "outputs", None) or []
        if not outputs:
            return "Done but no output files found in workflow result."
        return "Done. outputs=" + ", ".join(outputs)
    if state == "failed":
        return f"Error: {getattr(job, 'error', None) or 'ComfyUI job failed.'}"
    if state == "cancelled":
        if getattr(job, "cancelled_by", None) == "owner":
            return _owner_stop_tool_message(job)
        if getattr(job, "cancelled_by", None) == "agent":
            return _agent_cancel_tool_message(job)
        return f"Cancelled: {getattr(job, 'error', None) or 'cancelled before execution.'}"
    return None


def _is_self_wait(job: Any, alias: Optional[str]) -> bool:
    """Whether `job` cannot advance while this turn holds local model `alias`."""
    if not alias or job is None:
        return False
    state = getattr(job, "state", None)
    if state == "queued":
        return True
    if state in _UNFINISHED_STATES:
        card_wait = getattr(job, "card_wait", None)
        holders = card_wait.get("holders") if isinstance(card_wait, dict) else None
        if any(str(h) == alias for h in (holders or ())):
            return True
        reason = str(getattr(job, "state_reason", "") or "")
        return alias in reason
    return False


def _gated_file(ctx: ToolContext, path: str, write: bool) -> pathlib.Path:
    """`path` through the file tools' own gate (`tools.core._resolve_file_path`: the sandbox,
    the profile's extended paths, what is closed to the turn, the owner's settings and hard
    links), on every turn: a relative path is the sandbox's, an absolute one inside the
    sandbox is checked as the relative path it is. PermissionError when refused."""
    from .core import _resolve_file_path
    given = pathlib.Path(path).expanduser()
    target = str(path)
    if given.is_absolute():
        absolute = given.resolve()
        try:
            target = absolute.relative_to(pathlib.Path(ctx.agent_root).resolve()).as_posix()
        except ValueError:
            target = str(absolute)
    return _resolve_file_path(ctx, target, require_write=write)


# ADR-049 Decision 9: while a node that is not one of the owner's is in the room, the owner's
# ComfyUI queue, history and server log are not shown, whoever asks and whatever the chat's
# audience mark says. A job started in this chat stays checkable by its id.
_ROOM_CLOSED_TOOLS = frozenset({"comfyui_check", "comfyui_wait", "comfyui_capabilities",
                                "comfyui_diagnose", "comfyui_cancel_job"})
_ROOM_OWN_JOB_TOOLS = frozenset({"comfyui_check", "comfyui_wait", "comfyui_diagnose",
                                 "comfyui_cancel_job"})


def _job_of_this_chat(ctx: ToolContext, prompt_id: str, api_url: str) -> bool:
    """Whether `prompt_id` names a local job this agent started in this chat."""
    if not prompt_id:
        return False
    from ...managers.comfyui_card import get_comfyui_coordinator, is_local_comfyui_url
    if not is_local_comfyui_url(_resolve_api_url(api_url)):
        return False
    job = get_comfyui_coordinator().get_job(str(prompt_id))
    agent_id, conversation_id, _ = _turn_context(ctx)
    return (job is not None and bool(conversation_id)
            and job.agent_id == agent_id and job.conversation_id == conversation_id)


def _room_refusal(ctx: ToolContext, tool: str, prompt_id: str = "",
                  api_url: str = "") -> Optional[str]:
    """Why `tool` may not answer in this room, or None (ADR-049 Decision 9)."""
    if tool not in _ROOM_CLOSED_TOOLS:
        return None
    from ..owner_approval import is_multi_node_group
    if not is_multi_node_group(ctx):
        return None
    if tool in _ROOM_OWN_JOB_TOOLS and _job_of_this_chat(ctx, prompt_id, api_url):
        return None
    log.info("%s refused: a node that is not the owner's is in this room", tool)
    verb = "cancelled" if tool == "comfyui_cancel_job" else "checked"
    return (f"⚠️ {tool} was not run: another person's node is in this chat, and the owner's "
            f"ComfyUI queue, history and server log are not shown here, whoever asks. A job "
            f"started in this chat can be {verb} by its id.")


async def _is_prompt_in_queue(client: httpx.AsyncClient, api_url: str, prompt_id: str) -> Optional[bool]:
    """Return True if `prompt_id` is in /queue, False if confirmed absent, None on request error."""
    try:
        q_resp = await client.get(f"{api_url.rstrip('/')}/queue")
        q_resp.raise_for_status()
        q_data = q_resp.json()
        for bucket in ("queue_running", "queue_pending"):
            for item in q_data.get(bucket, []) or []:
                if isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id:
                    return True
        return False
    except Exception:
        return None


def _load_workflow(ctx: ToolContext, workflow: str, workflow_json: Any) -> Tuple[Optional[dict], Optional[str]]:
    """The graph a submit names, read from `workflow` (a file) or taken as `workflow_json`, or
    the error text (without the leading 'Error: ')."""
    wf_data = workflow_json if not workflow else None
    if workflow:
        wf_path = _resolve_workflow_path(ctx, workflow)
        if wf_path is None:
            return None, (
                f"workflow file not found: {workflow} "
                f"(searched: absolute path, cwd, <agent_root>/comfy-ui-workflows/). "
                f"Pass an absolute path for workflows kept elsewhere."
            )
        try:
            wf_data = json.loads(wf_path.read_text(encoding="utf-8"))
        except Exception as e:
            return None, f"reading workflow: {e}"
    if not wf_data:
        return None, "provide either workflow (filename) or workflow_json (dict)."
    if not isinstance(wf_data, dict):
        return None, "workflow must be a JSON object."
    return wf_data, None


async def _prepare_graph(
    client: httpx.AsyncClient, api_url: str, wf_data: dict, prompt: str, save_prefix: str,
    *, starting: bool = False,
) -> Tuple[Optional[Dict[str, Any]], str, List[str], Optional[str]]:
    """`(graph in API format with str keys, effective-params note, warnings, error)`.

    UI/graph format -> API format: the generic /object_info-driven converter (any installed
    custom node), or the fixed whitelist converter when object_info is unreachable. Then the
    prompt goes into the positive prompt source and `save_prefix` onto every save node, and
    the resulting API graph is validated against memoized `/object_info` (when available) so
    missing required inputs and unknown node classes fail before any GPU time. The graph
    given is copied first: two batch items may be the same object, and each keeps its own
    prompt and prefix."""
    graph = copy.deepcopy(wf_data)
    conv_warnings: List[str] = []
    had_cache_before = bool(_OBJECT_INFO_CACHE.get(api_url.rstrip("/")))
    ui_fetched = False
    ui_object_info: dict = {}
    if _is_ui_format(graph):
        ui_fetched = True
        ui_object_info = await _fetch_object_info(client, api_url, allow_fetch=not starting)
        if ui_object_info:
            graph, conv_warnings = _convert_ui_to_api_schema(graph, ui_object_info)
        else:
            try:
                graph = _convert_ui_to_api(graph)
            except ValueError as e:
                return None, "", conv_warnings, str(e) + (_STARTING_CONVERT_HINT if starting else "")
    if prompt:
        inject_warn = _inject_prompt(graph, prompt)
        if inject_warn:
            conv_warnings.append(inject_warn)
    if save_prefix:
        sp_warn = _set_save_prefix(graph, save_prefix)
        if sp_warn:
            conv_warnings.append(sp_warn)
    wf_str_keys = {str(k): v for k, v in graph.items()}
    if ui_fetched and not ui_object_info:
        conv_warnings.append(
            "ComfyUI is starting and /object_info is not cached yet — required-input validation did not run."
            if starting else
            "/object_info was unreachable — required-input validation did not run."
        )
    else:
        val_err, val_warn = await validate_graph_live(
            client,
            api_url,
            wf_str_keys,
            allow_fetch=not starting,
            allow_refresh_on_error=had_cache_before and not starting,
        )
        if val_err is not None:
            return None, "", conv_warnings, val_err
        if val_warn:
            conv_warnings.append(val_warn)
    return wf_str_keys, _effective_params(wf_str_keys), conv_warnings, None


def _batch_items(batch: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The batch as a list of item dicts, or why it is refused."""
    if not isinstance(batch, list) or not batch:
        return [], "batch must be a non-empty list of graphs."
    if len(batch) > MAX_BATCH_GRAPHS:
        return [], (f"batch has {len(batch)} graphs; one call takes at most {MAX_BATCH_GRAPHS}. "
                    f"Submit the rest in a second call.")
    known = {"workflow", "workflow_json", "prompt", "save_prefix"}
    items: List[Dict[str, Any]] = []
    for n, item in enumerate(batch, 1):
        if not isinstance(item, dict):
            return [], f"batch item {n} is not an object."
        unknown = sorted(set(item) - known)
        if unknown:
            return [], (f"batch item {n} has unknown field(s) {', '.join(unknown)}; an item takes "
                        f"workflow or workflow_json, and optionally prompt and save_prefix.")
        if item.get("workflow") and item.get("workflow_json"):
            return [], f"batch item {n} gives both workflow and workflow_json; give one."
        items.append(item)
    return items, None


def comfyui_submit(ctx: ToolContext, workflow: str = "", prompt: str = "", workflow_json: dict = None,
                   save_prefix: str = "", api_url: str = "", batch: list = None) -> str:
    """Submit a ComfyUI workflow. Pass workflow filename + prompt, or raw workflow_json, or a
    `batch` of such graphs (each with its own prompt and save_prefix)."""
    # The second check (Zcode #154 P3): a direct call bypasses the registry's gate, so a
    # foreign asker runs only with the gate's per-call approval of this very call.
    from ..owner_approval import may_run_owner_tool, turn_asker
    if not may_run_owner_tool(ctx):
        who = turn_asker(ctx).label()
        log.warning("comfyui_submit refused: a call of %s the owner did not approve", who)
        return (f"⚠️ Not run: comfyui_submit on a request of {who}, who is not the owner, "
                f"runs only after the owner approves this very call.")
    api_url = _resolve_api_url(api_url)
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available (agent_event_loop not set)."

    if batch is not None:
        if workflow or workflow_json or prompt or save_prefix:
            return ("Error: pass either batch or workflow/workflow_json; inside a batch each item "
                    "carries its own prompt and save_prefix.")
        return _submit_batch(ctx, loop, batch, api_url)

    wf_data, load_error = _load_workflow(ctx, workflow, workflow_json)
    if load_error:
        return f"Error: {load_error}" if not load_error.startswith("reading") else f"Error {load_error}"

    async def _submit():
        try:
            client = _get_client()
            server = await _start_comfyui_if_down(api_url)
            if server.state == "failed":
                return _unreachable(api_url, server.message)
            starting = server.state == "starting"
            wf_str_keys, effective_params, conv_warnings, prep_error = await _prepare_graph(
                client, api_url, wf_data, prompt, save_prefix, starting=starting
            )
            if prep_error is not None:
                return f"Error: {prep_error}"
            warnings_suffix = (
                "\nWarnings:\n  " + "\n  ".join(conv_warnings)
                if conv_warnings else ""
            )

            from ...managers.comfyui_card import (
                COMFYUI_MAX_WAKE_DEPTH,
                get_comfyui_coordinator,
                is_local_comfyui_url,
                new_comfyui_job,
            )
            from ...managers.comfyui_server_supervisor import STARTING_REASON

            if is_local_comfyui_url(api_url):
                if _turn_stopped(ctx):
                    return "Cancelled before ComfyUI started."
                agent_id, conversation_id, turn_id = _turn_context(ctx)
                routing = _wake_routing_context(ctx)
                wake_requested = routing["wake_depth"] < COMFYUI_MAX_WAKE_DEPTH
                coordinator = get_comfyui_coordinator()
                job = new_comfyui_job(
                    api_url=api_url,
                    workflow_api=wf_str_keys,
                    workflow_label=workflow or "workflow_json",
                    effective_params_note=effective_params,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    wake_requested=wake_requested,
                    **routing,
                )
                if starting:
                    job.state_reason = STARTING_REASON
                _register_comfyui_turn(ctx, coordinator, job)
                enq = coordinator.enqueue(job)
                if inspect.iscoroutine(enq):
                    await enq
                if not wake_requested:
                    coordinator.notify_wake_depth_cap(job)

                notice = _comfyui_wake_notice(
                    job.job_id,
                    wake_requested=wake_requested,
                    max_depth=COMFYUI_MAX_WAKE_DEPTH,
                )
                if starting:
                    # ADR-057 D1, cold start: no wait for ComfyUI here; the job waits in DPC's queue.
                    return (
                        f"Queued for GPU card (job_id={job.job_id}; {STARTING_REASON}: DPC started it "
                        f"now, a start takes about a minute, and the job runs once it answers). "
                        + notice
                        + effective_params
                        + warnings_suffix
                    )
                alias = _local_alias_held()
                if alias:
                    return (
                        f"Queued for GPU card (job_id={job.job_id}). This turn runs on the local model '{alias}' "
                        f"and holds the card, so ComfyUI will swap in and run as soon as this turn ends. "
                        + notice
                        + effective_params
                        + warnings_suffix
                    )

                await coordinator.wait_for_ready(
                    job,
                    _SUBMIT_READY_WAIT_S,
                    stop_event=getattr(ctx, "turn_stop_event", None),
                    kill_event=getattr(ctx, "turn_kill_event", None),
                )
                owner_kw = _job_owner_kwargs(ctx)
                if job.state == "cancelled" and job.cancelled_by == "owner":
                    coordinator.mark_job_observed(job.job_id, **owner_kw)
                    return _owner_stop_tool_message(job)
                if job.prompt_id:
                    return (
                        f"Queued. prompt_id={job.prompt_id} (job_id={job.job_id}). "
                        + notice
                        + effective_params
                        + warnings_suffix
                    )
                if job.state == "failed":
                    coordinator.mark_job_observed(job.job_id, **owner_kw)
                    if str(job.error or "").startswith("ComfyUI unreachable"):
                        return _unreachable(api_url)
                    return f"Error: {job.error}"
                if job.state == "cancelled":
                    coordinator.mark_job_observed(job.job_id, **owner_kw)
                    return "Cancelled before ComfyUI started."
                return (
                    f"Queued for GPU card (job_id={job.job_id}; {job.state_reason or 'waiting for card'}). "
                    + notice
                    + effective_params
                    + warnings_suffix
                )

            payload: Dict[str, Any] = {"prompt": wf_str_keys}
            resp = await client.post(f"{api_url.rstrip('/')}/prompt", json=payload)
            data = resp.json()

            err = data.get("error")
            node_errs = data.get("node_errors")
            if err or (resp.status_code >= 400):
                parts = [f"Error: ComfyUI validation failed (HTTP {resp.status_code})"]
                if err:
                    parts.append(f"  {err.get('type', '')}: {err.get('message', str(err))}")
                if node_errs:
                    parts.append(_format_node_errors(node_errs))
                if conv_warnings:
                    parts.append("Warnings:\n  " + "\n  ".join(conv_warnings))
                return "\n".join(parts)

            prompt_id = data.get("prompt_id")
            if not prompt_id:
                return f"Error: ComfyUI response missing prompt_id: {data}"

            result = f"Queued. prompt_id={prompt_id}" + effective_params
            if node_errs:
                result += f"\nWarnings:\n{_format_node_errors(node_errs)}"
            result += warnings_suffix
            return result
        except httpx.ConnectError:
            return await _not_answering(api_url)
        except Exception as e:
            log.warning("comfyui_submit failed: %s", e)
            return f"Error: {e}"

    future = asyncio.run_coroutine_threadsafe(_submit(), loop)
    return future.result(timeout=45)


def _submit_batch(ctx: ToolContext, loop: Any, batch: Any, api_url: str) -> str:
    """comfyui_submit's batch: every graph is loaded and prepared first, and nothing is queued
    when one of them fails; then each becomes one DPC job in the card queue (local ComfyUI) and
    the agent is woken once when its queue in this chat has finished, as for several submits in
    one turn (Mike, DPC Project #182)."""
    items, refusal = _batch_items(batch)
    if refusal:
        return f"Error: nothing queued: {refusal}"
    loaded: List[Tuple[Dict[str, Any], dict]] = []
    errors: List[str] = []
    for n, item in enumerate(items, 1):
        wf_data, load_error = _load_workflow(ctx, str(item.get("workflow") or ""), item.get("workflow_json"))
        if load_error:
            errors.append(f"  item {n}: {load_error}")
        else:
            loaded.append((item, wf_data))
    if errors:
        return "Error: nothing queued; fix these batch items:\n" + "\n".join(errors)

    async def _run() -> str:
        try:
            client = _get_client()
            server = await _start_comfyui_if_down(api_url)
            if server.state == "failed":
                return _unreachable(api_url, server.message)
            starting = server.state == "starting"
            prepared: List[Tuple[Dict[str, Any], Dict[str, Any], str, List[str]]] = []
            prep_errors: List[str] = []
            for n, (item, wf_data) in enumerate(loaded, 1):
                graph, note, warns, err = await _prepare_graph(
                    client, api_url, wf_data, str(item.get("prompt") or ""),
                    str(item.get("save_prefix") or ""), starting=starting,
                )
                if err is not None:
                    prep_errors.append(f"  item {n}: {err}")
                else:
                    prepared.append((item, graph, note, warns))
            if prep_errors:
                return "Error: nothing queued; fix these batch items:\n" + "\n".join(prep_errors)

            from ...managers.comfyui_card import (
                COMFYUI_MAX_WAKE_DEPTH,
                get_comfyui_coordinator,
                is_local_comfyui_url,
                new_comfyui_job,
            )

            def _item_line(n: int, item: Dict[str, Any], head: str, note: str, warns: List[str]) -> str:
                name = item.get("workflow") or "workflow_json"
                prefix = f" save_prefix={item['save_prefix']}" if item.get("save_prefix") else ""
                line = f"  {n}. {head} {name}{prefix}{note}"
                if warns:
                    line += " (warnings: " + "; ".join(warns) + ")"
                return line

            if not is_local_comfyui_url(api_url):
                lines: List[str] = []
                queued = 0
                for n, (item, graph, note, warns) in enumerate(prepared, 1):
                    resp = await client.post(f"{api_url.rstrip('/')}/prompt", json={"prompt": graph})
                    data = resp.json()
                    pid = data.get("prompt_id") if isinstance(data, dict) else None
                    err = data.get("error") if isinstance(data, dict) else None
                    if err or resp.status_code >= 400 or not pid:
                        detail = err.get("message", str(err)) if isinstance(err, dict) else (err or f"HTTP {resp.status_code}")
                        lines.append(_item_line(n, item, "NOT queued:", f" | {detail}", warns))
                    else:
                        queued += 1
                        lines.append(_item_line(n, item, f"prompt_id={pid}", note, warns))
                return (f"Batch sent to the remote ComfyUI at {api_url}: {queued} of {len(prepared)} "
                        f"queued (a remote server does not use this node's card).\n" + "\n".join(lines))

            if _turn_stopped(ctx):
                return "Cancelled before ComfyUI started."
            agent_id, conversation_id, turn_id = _turn_context(ctx)
            routing = _wake_routing_context(ctx)
            wake_requested = routing["wake_depth"] < COMFYUI_MAX_WAKE_DEPTH
            coordinator = get_comfyui_coordinator()
            jobs = []
            for item, graph, note, _warns in prepared:
                job = new_comfyui_job(
                    api_url=api_url,
                    workflow_api=graph,
                    workflow_label=str(item.get("workflow") or "workflow_json"),
                    effective_params_note=note,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    wake_requested=wake_requested,
                    **routing,
                )
                if starting:
                    from ...managers.comfyui_server_supervisor import STARTING_REASON
                    job.state_reason = STARTING_REASON
                # Every job is registered with the turn before any is queued, so the batch
                # finishes as one: the wake waits for the turn and for every job of this chat.
                _register_comfyui_turn(ctx, coordinator, job)
                jobs.append(job)
            for job in jobs:
                enq = coordinator.enqueue(job)
                if inspect.iscoroutine(enq):
                    await enq
            if not wake_requested:
                coordinator.notify_wake_depth_cap(jobs[0])

            if wake_requested:
                notice = (
                    "Queued for automatic wake-on-completion: DPC wakes you once when this whole "
                    "batch (and anything else you queued in this chat) has finished, or at once if a "
                    "job fails. Do NOT poll or schedule a timed check_back, and never POST to ComfyUI "
                    "yourself: finish your reply."
                )
            else:
                notice = _comfyui_wake_notice(jobs[0].job_id, wake_requested=False,
                                              max_depth=COMFYUI_MAX_WAKE_DEPTH)
            alias = _local_alias_held()
            if not alias and not starting:
                await coordinator.wait_for_ready(
                    jobs[0],
                    _SUBMIT_READY_WAIT_S,
                    stop_event=getattr(ctx, "turn_stop_event", None),
                    kill_event=getattr(ctx, "turn_kill_event", None),
                )
                first = jobs[0]
                if first.state == "failed" and not first.prompt_id:
                    if str(first.error or "").startswith("ComfyUI unreachable"):
                        return _unreachable(api_url, f"the first of {len(jobs)} batch jobs failed")
            lines = []
            for n, (job, (item, _g, note, warns)) in enumerate(zip(jobs, prepared), 1):
                if job.prompt_id:
                    head = f"job_id={job.job_id} prompt_id={job.prompt_id} ({job.state})"
                elif job.state in ("failed", "cancelled"):
                    head = f"job_id={job.job_id} {job.state}: {job.error or ''}".rstrip()
                else:
                    head = f"job_id={job.job_id} queued for the card"
                lines.append(_item_line(n, item, head, note, warns))
            if alias:
                header = (f"Queued a batch of {len(jobs)} ComfyUI jobs for the GPU card. This turn runs on "
                          f"the local model '{alias}' and holds the card, so ComfyUI swaps in and runs "
                          f"them one by one as soon as this turn ends.")
            else:
                header = (f"Queued a batch of {len(jobs)} ComfyUI jobs in DPC's card queue; DPC hands "
                          f"them to ComfyUI one by one.")
            if starting and not alias:
                header += (" ComfyUI is starting: DPC started it now, a start takes about a minute, and "
                           "the first job runs once it answers.")
            return header + " " + notice + "\n" + "\n".join(lines)
        except httpx.ConnectError:
            return await _not_answering(api_url)
        except Exception as e:
            log.warning("comfyui_submit batch failed: %s", e)
            return f"Error: {e}"

    future = asyncio.run_coroutine_threadsafe(_run(), loop)
    return future.result(timeout=45)


def comfyui_check(ctx: ToolContext, prompt_id: str, api_url: str = "") -> str:
    """Single non-blocking status check. Returns pending/done/error immediately."""
    api_url = _resolve_api_url(api_url)
    room = _room_refusal(ctx, "comfyui_check", prompt_id, api_url)
    if room:
        return room
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available (agent_event_loop not set)."

    async def _check():
        try:
            from ...managers.comfyui_card import (
                collect_outputs_from_history_entry,
                get_comfyui_coordinator,
                is_local_comfyui_url,
            )

            resolved_id = prompt_id
            if is_local_comfyui_url(api_url):
                coordinator = get_comfyui_coordinator()
                job = coordinator.get_job(prompt_id)
                if job is not None:
                    owner_kw = _job_owner_kwargs(ctx)
                    if coordinator._caller_owns_job(job, **owner_kw):
                        _register_comfyui_turn(ctx, coordinator, job)
                    if job.state == "queued":
                        reason = f" ({job.state_reason})" if getattr(job, "state_reason", None) else ""
                        alias = _local_alias_held()
                        hint = (
                            f" Local model '{alias}' holds the GPU card during this turn — "
                            f"finish your reply; DPC will wake you automatically when your ComfyUI queue completes "
                            f"(or immediately if a job fails)."
                            if alias else ""
                        )
                        return f"Status: queued (job_id={job.job_id}){reason}.{hint}"
                    terminal = _terminal_job_message(job)
                    if terminal is not None:
                        coordinator.mark_job_observed(job.job_id, **owner_kw)
                        return terminal
                    if not job.prompt_id:
                        reason = f"; {job.state_reason}" if getattr(job, "state_reason", None) else ""
                        return f"Status: {job.state} (job_id={job.job_id}{reason})."
                    resolved_id = job.prompt_id

            client = _get_client()
            resp = await client.get(f"{api_url.rstrip('/')}/history/{resolved_id}")
            resp.raise_for_status()
            data = resp.json()
            if resolved_id not in data:
                in_queue = await _is_prompt_in_queue(client, api_url, resolved_id)
                if in_queue is True:
                    return "Status: pending"
                if in_queue is False:
                    return (
                        "Status: not_found (prompt is neither in ComfyUI queue nor history — "
                        "cancelled or server restarted)"
                    )
                return "pending"

            entry = data[resolved_id]
            status_info = entry.get("status", {})
            status_str = status_info.get("status_str", "")

            if status_str == "error":
                msgs = status_info.get("messages", [])
                return f"Error: workflow failed: {msgs}"

            if status_str != "success":
                return f"pending (status={status_str})"

            outputs = collect_outputs_from_history_entry(entry)
            if not outputs:
                return "Done but no output files found in workflow result."
            return "Done. outputs=" + ", ".join(outputs)

        except httpx.ConnectError:
            return await _not_answering(api_url)
        except Exception as e:
            log.warning("comfyui_check failed: %s", e)
            return f"Error: {e}"

    future = asyncio.run_coroutine_threadsafe(_check(), loop)
    return future.result(timeout=15)


def comfyui_wait(ctx: ToolContext, prompt_id: str, timeout: int = 300, api_url: str = "") -> str:
    """Blocking wait for workflow completion. Agent controls timeout."""
    api_url = _resolve_api_url(api_url)
    room = _room_refusal(ctx, "comfyui_wait", prompt_id, api_url)
    if room:
        return room
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available (agent_event_loop not set)."
    timeout = max(30, min(timeout, 600))

    async def _wait():
        try:
            from ...managers.comfyui_card import (
                collect_outputs_from_history_entry,
                get_comfyui_coordinator,
                is_local_comfyui_url,
            )

            deadline = time.monotonic() + timeout
            resolved_id = prompt_id
            coordinator = None
            job = None
            entered_waiter = False
            owner_kw = _job_owner_kwargs(ctx)
            is_owner = False
            try:
                if is_local_comfyui_url(api_url):
                    coordinator = get_comfyui_coordinator()
                    job = coordinator.get_job(prompt_id)
                    if job is not None:
                        is_owner = coordinator._caller_owns_job(job, **owner_kw)
                        if is_owner:
                            _register_comfyui_turn(ctx, coordinator, job)
                        terminal = _terminal_job_message(job)
                        if terminal is not None:
                            if is_owner:
                                coordinator.mark_job_observed(job.job_id, **owner_kw)
                            return terminal
                        alias = _local_alias_held()
                        if is_owner and _is_self_wait(job, alias):
                            return (
                                f"Cannot wait in-turn for job_id={job.job_id}: local model '{alias}' "
                                f"holds the card during this turn. Finish your reply without scheduling "
                                f"a timer — DPC will wake you automatically once your ComfyUI queue "
                                f"finishes (or immediately if a job fails)."
                            )
                        if is_owner:
                            entered_waiter = bool(coordinator.enter_waiter(job.job_id, **owner_kw))
                        if job.state == "queued" or (job.state in _UNFINISHED_STATES and not job.prompt_id):
                            remaining = max(0.0, deadline - time.monotonic())
                            await coordinator.wait_for_ready(
                                job,
                                remaining,
                                stop_event=getattr(ctx, "turn_stop_event", None),
                                kill_event=getattr(ctx, "turn_kill_event", None),
                            )
                            if _turn_stopped(ctx):
                                return "Stopped while waiting for ComfyUI."
                            terminal = _terminal_job_message(job)
                            if terminal is not None:
                                if is_owner:
                                    coordinator.mark_job_observed(job.job_id, **owner_kw)
                                return terminal
                            if not job.prompt_id:
                                return (
                                    f"Still queued after {timeout}s (job_id={job.job_id}) — "
                                    f"do not poll in a loop; end your reply and DPC will wake you "
                                    f"automatically once the render finishes (or immediately if it fails)."
                                )
                        resolved_id = job.prompt_id or prompt_id

                client = _get_client()
                while time.monotonic() < deadline:
                    if _turn_stopped(ctx):
                        return "Stopped while waiting for ComfyUI."
                    if job is not None:
                        terminal = _terminal_job_message(job)
                        if terminal is not None:
                            if coordinator is not None and is_owner:
                                coordinator.mark_job_observed(job.job_id, **owner_kw)
                            return terminal

                    resp = await client.get(f"{api_url.rstrip('/')}/history/{resolved_id}")
                    resp.raise_for_status()
                    data = resp.json()
                    if resolved_id in data:
                        entry = data[resolved_id]
                        status_info = entry.get("status", {})
                        status_str = status_info.get("status_str", "")

                        if status_str == "error":
                            msgs = status_info.get("messages", [])
                            interrupted = any(
                                isinstance(m, list) and m and m[0] == "execution_interrupted"
                                for m in msgs
                            )
                            if interrupted and _is_stopped_from_dpc(job):
                                answer = _end_stopped_from_dpc(job, is_owner)
                                if coordinator is not None and job is not None and is_owner:
                                    coordinator.mark_job_observed(job.job_id, **owner_kw)
                                return answer
                            if coordinator is not None and job is not None and is_owner:
                                coordinator.mark_job_observed(job.job_id, **owner_kw)
                            return f"Error: workflow failed: {msgs}"

                        if status_str == "success":
                            outputs = collect_outputs_from_history_entry(entry)
                            if coordinator is not None and job is not None and is_owner:
                                coordinator.mark_job_observed(job.job_id, **owner_kw)
                            if not outputs:
                                return "Done but no output files found in workflow result."
                            return "Done. outputs=" + ", ".join(outputs)

                        if status_str:
                            if coordinator is not None and job is not None and is_owner:
                                coordinator.mark_job_observed(job.job_id, **owner_kw)
                            return f"Error: ComfyUI finished with status '{status_str}'"
                    else:
                        in_queue = await _is_prompt_in_queue(client, api_url, resolved_id)
                        if in_queue is False:
                            if _is_stopped_from_dpc(job):
                                answer = _end_stopped_from_dpc(job, is_owner)
                                if coordinator is not None and job is not None and is_owner:
                                    coordinator.mark_job_observed(job.job_id, **owner_kw)
                                return answer
                            if (
                                is_owner
                                and job is not None
                                and getattr(job, "state", None) in _UNFINISHED_STATES
                            ):
                                job.state = "cancelled"
                                job.external_cancel = True
                                job.error = "prompt disappeared from ComfyUI queue (cancelled or server restarted)"
                            if coordinator is not None and job is not None and is_owner:
                                coordinator.mark_job_observed(job.job_id, **owner_kw)
                            return "Error: prompt disappeared from ComfyUI queue (cancelled or server restarted)."

                    slice_end = min(deadline, time.monotonic() + POLL_INTERVAL_SEC)
                    while time.monotonic() < slice_end:
                        if _turn_stopped(ctx):
                            return "Stopped while waiting for ComfyUI."
                        await asyncio.sleep(min(_STOP_CHECK_S, max(0.0, slice_end - time.monotonic())))

                if coordinator is not None and job is not None:
                    return (
                        f"Still rendering after {timeout}s (job_id={job.job_id}) — "
                        f"do not poll in a loop; end your reply and DPC will wake you "
                        f"automatically once the render finishes (or immediately if it fails)."
                    )
                return f"Error: timeout waiting for ComfyUI ({timeout}s)."
            finally:
                if entered_waiter and coordinator is not None and job is not None:
                    coordinator.exit_waiter(job.job_id, **owner_kw)

        except httpx.ConnectError:
            return await _not_answering(api_url)
        except Exception as e:
            log.warning("comfyui_wait failed: %s", e)
            return f"Error: {e}"

    future = asyncio.run_coroutine_threadsafe(_wait(), loop)
    return future.result(timeout=timeout + 10)


_CANCEL_REFUSED_WORDS = {
    "empty_id": "no id was given",
    "unknown": ("no job of yours in this chat has this id (only jobs you queued through DPC in "
                "this chat can be cancelled)"),
    "not_yours": ("no job of yours in this chat has this id (only jobs you queued through DPC in "
                  "this chat can be cancelled)"),
}


def _cancel_answer(result: Dict[str, Any], terminal_words: Dict[str, str], all_queued: bool) -> str:
    """The tool's answer from `ComfyUICardCoordinator.cancel_jobs`: what was cancelled, what not, why."""
    from ...managers.comfyui_card import CANCEL_RUNNING_WAIT_S

    done = result.get("cancelled") or []
    refused = result.get("not_cancelled") or []
    lines: List[str] = []
    if done:
        lines.append(f"Cancelled {len(done)} job(s): "
                     + ", ".join(f"{r['job_id']} (was {r.get('was')})" for r in done)
                     + ". You get no wake for them; do not re-submit unless the person asks.")
    elif all_queued and not refused:
        lines.append("Nothing to cancel: none of your jobs in this chat is still queued in DPC.")
    if refused:
        lines.append("Not cancelled:")
    for r in refused:
        jid = r.get("job_id") or "(none)"
        reason = r.get("reason", "")
        if reason == "finished":
            why = f"already finished: {terminal_words.get(jid, r.get('state'))}"
        elif reason == "cannot_stop":
            why = f"ComfyUI cannot stop only this render: {r.get('message', '')}"
        elif reason == "stopping":
            why = (f"the stop was sent and ComfyUI had not ended it after {int(CANCEL_RUNNING_WAIT_S)} s; "
                   f"check it with comfyui_check")
        else:
            why = _CANCEL_REFUSED_WORDS.get(reason, reason)
        lines.append(f"- {jid}: {why}")
    return "\n".join(lines)


def comfyui_cancel_job(ctx: ToolContext, prompt_id: str = "", all_queued: Any = False,
                       api_url: str = "") -> str:
    """Cancel a ComfyUI job this agent queued through DPC in this chat, or all of them still queued."""
    api_url = _resolve_api_url(api_url)
    all_queued = _cancel_all_flag(all_queued)
    # "All queued" names no job of this chat, so a room with another person's node refuses it
    # even when an id of this chat rides along (ADR-049 Decision 9; Anti's review).
    room = _room_refusal(ctx, "comfyui_cancel_job", "" if all_queued else str(prompt_id or ""), api_url)
    if room:
        return room
    from ...managers.comfyui_card import is_local_comfyui_url

    if not is_local_comfyui_url(api_url):
        return (f"Not cancelled: {api_url} is not this node's ComfyUI, and only jobs queued through "
                f"DPC on this node's own ComfyUI can be cancelled.")
    ident = str(prompt_id or "").strip()
    if not ident and not all_queued:
        return ("Error: nothing was cancelled. Pass prompt_id (the job_id comfy_... or prompt_id "
                "comfyui_submit gave), or all_queued=true for all your jobs still queued in DPC.")
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available (agent_event_loop not set)."
    owner_kw = _job_owner_kwargs(ctx)

    async def _cancel() -> str:
        from ...managers.comfyui_card import get_comfyui_coordinator

        coordinator = get_comfyui_coordinator()
        result = await coordinator.cancel_jobs(
            "agent", [ident] if ident else [], all_queued=bool(all_queued), **owner_kw)
        terminal_words: Dict[str, str] = {}
        for row in result.get("not_cancelled") or []:
            job = coordinator.get_job(row.get("job_id") or "") if row.get("reason") == "finished" else None
            if job is not None:
                terminal_words[row["job_id"]] = _terminal_job_message(job) or job.state
                coordinator.mark_job_observed(job.job_id, **owner_kw)
        return _cancel_answer(result, terminal_words, bool(all_queued))

    import concurrent.futures

    try:
        return asyncio.run_coroutine_threadsafe(_cancel(), loop).result(timeout=25)
    except concurrent.futures.TimeoutError:
        # The cancel goes on after this answer (Zcode's review): say so, not a bare TimeoutError.
        log.warning("comfyui_cancel_job: no answer within 25 s; the cancel goes on")
        return ("The cancel is still going on: ComfyUI did not answer within 25 s. Call comfyui_check "
                "with the id before you submit the job again.")
    except Exception as e:
        log.warning("comfyui_cancel_job failed: %s", e)
        return f"Error: {e or type(e).__name__}"


def _queue_item_label(item) -> tuple:
    """From a /queue entry ``[number, prompt_id, prompt, ...]`` return
    ``(prompt_id, label)`` identifying *which* job it is.

    The input frame (``LoadImage.image``, e.g. 'C3_00012.png') is preferred
    as the label because it differs per clip. The fallback is a save node's
    ``filename_prefix`` — detected by duck-typing (any node carrying that
    input), not a hardcoded class-name list, so new/custom save nodes are
    picked up without drift. Note the prefix is often a constant across
    clips (e.g. 'BerniniR_i2v_1.3B'), which is why the input frame wins.

    Returns ('', '') on any malformed item — the queue display degrades to
    counts rather than raising. The full prompt_id is preserved (not
    truncated) so the agent can feed it straight into comfyui_check/_wait.
    """
    prompt_id = ""
    input_label = ""
    save_label = ""
    try:
        if isinstance(item, (list, tuple)) and len(item) > 1:
            prompt_id = str(item[1])
        prompt = item[2] if isinstance(item, (list, tuple)) and len(item) > 2 else None
        if isinstance(prompt, dict):
            for node in prompt.values():
                if not isinstance(node, dict):
                    continue
                inputs = node.get("inputs", {})
                if not isinstance(inputs, dict):
                    continue
                if not input_label and node.get("class_type") == "LoadImage":
                    img = inputs.get("image")
                    if isinstance(img, str) and img:  # str = a filename, not a [node,slot] link
                        input_label = img
                elif not save_label and isinstance(inputs.get("filename_prefix"), str):
                    fp = inputs.get("filename_prefix")
                    if fp:
                        save_label = fp
    except Exception:
        pass
    return prompt_id, (input_label or save_label)


def _queue_lines(data: Any, api_url: str, max_entries: Optional[int] = None) -> List[str]:
    """ComfyUI's `/queue` answer as lines: the counts and, for every entry, its full prompt_id and
    label (`_queue_item_label`). On this node's own ComfyUI each entry is marked DPC's (with its
    job id) or not queued through DPC, and DPC's jobs still waiting for the card are listed
    (Mike #182). `max_entries` bounds the entry lines."""
    if not isinstance(data, dict):
        raise ValueError("the /queue answer is not an object")
    running = data.get("queue_running", []) or []
    pending = data.get("queue_pending", []) or []
    from ...managers.comfyui_card import get_comfyui_coordinator, is_local_comfyui_url
    coordinator = get_comfyui_coordinator() if is_local_comfyui_url(api_url) else None
    whose: Dict[str, Optional[str]] = {}
    if coordinator is not None:
        whose = {row["prompt_id"]: row["job_id"] for row in coordinator.split_queue(data)}
    outside = sum(1 for job_id in whose.values() if job_id is None)
    head = f"running={len(running)}, pending={len(pending)}"
    if coordinator is not None:
        head += f" (DPC's: {len(whose) - outside}, not queued through DPC: {outside})"
    lines = [head]

    def _mark(pid: str) -> str:
        if coordinator is None or pid not in whose:
            return ""
        job_id = whose[pid]
        return f"  [DPC job {job_id}]" if job_id else "  [NOT queued through DPC]"

    entries = [("RUNNING", item) for item in running] + [("PENDING", item) for item in pending]
    shown = entries if max_entries is None else entries[:max_entries]
    for kind, item in shown:
        pid, label = _queue_item_label(item)
        lines.append(f"  {kind}  {pid or '?'}  {label or '(unlabeled)'}{_mark(pid)}")
    if len(shown) < len(entries):
        lines.append(f"  ... and {len(entries) - len(shown)} more entries")
    if running:
        lines.append("  (call comfyui_progress for live step X/Y + ETA)")
    if coordinator is not None:
        lines.extend(_dpc_waiting_lines(coordinator))
        if outside:
            view = coordinator.outside_jobs_view()
            if view["holds_the_card"]:
                card = "DPC holds the GPU card for them until they finish"
            elif view["waits_for"]:
                card = ("DPC asks the GPU card for them, behind " + ", ".join(view["waits_for"])
                        + " (they run on the card all the same)")
            else:
                card = "DPC takes the GPU card for them at its next read of this queue"
            lines.append(
                f"{outside} job(s) here were not queued through DPC (a script, curl or "
                f"ComfyUI's own page): {card}, and DPC cannot stop them. Queue your renders "
                f"through comfyui_submit (a batch if many), never POST to ComfyUI directly."
            )
    return lines


def _dpc_waiting_lines(coordinator: Any) -> List[str]:
    waiting = coordinator.waiting_jobs()
    if not waiting:
        return []
    return [f"DPC's card queue: {len(waiting)} job(s) not yet handed to ComfyUI: "
            + ", ".join(j.job_id for j in waiting[:20])
            + (" ..." if len(waiting) > 20 else "")]


# -- comfyui_capabilities (ADR-057 D2) --------------------------------------------------------------


def _version_tuple(text: Any) -> Optional[Tuple[int, int, int]]:
    """`0.37.0`, `v0.3.57` or `0.4` as a comparable triple; None when it is not a version."""
    match = re.match(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _fit(items: List[str], budget: int, sep: str = ", ") -> str:
    """`items` joined while they fit in `budget` characters, then how many were left out."""
    out: List[str] = []
    used = 0
    for n, item in enumerate(items):
        cost = len(item) + (len(sep) if out else 0)
        if out and used + cost > budget:
            return sep.join(out) + f"{sep}+{len(items) - n} more"
        out.append(item)
        used += cost
    return sep.join(out)


def _cut(text: str, budget: int, what: str) -> str:
    if len(text) <= budget:
        return text
    return text[:budget].rstrip() + f"\n  ... ({what} cut at {budget} characters)"


def _read_error(exc: BaseException, timeout: float) -> str:
    if isinstance(exc, httpx.ConnectError):
        return "not answering"
    if isinstance(exc, httpx.TimeoutException):
        return f"no answer in {timeout:g} s"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, ValueError):
        return "not a JSON answer"
    return f"{type(exc).__name__}: {exc}"


async def _read_json(client: httpx.AsyncClient, url: str, timeout: float) -> Tuple[Any, Optional[str]]:
    """`(the JSON, None)` or `(None, why not)`; every read is bounded by `timeout`."""
    try:
        resp = await client.get(url, timeout=timeout)
        resp.raise_for_status()
        return resp.json(), None
    except Exception as exc:  # noqa: BLE001 - one endpoint down is reported, not fatal
        return None, _read_error(exc, timeout)


def _instance_line(api_url: str, ready: Any) -> str:
    """What S1's supervisor said of the ComfyUI at `api_url`."""
    state = getattr(ready, "state", "")
    if state == "running":
        who = ("running, started by DPC (DPC stops it after [comfyui] idle_unload_s with nothing "
               "queued, and the next ComfyUI call starts it again)")
    elif state == "adopted":
        who = "running, adopted: DPC did not start it, uses it and never stops it"
        if getattr(ready, "message", ""):
            who += f" (DPC cannot start one itself: {ready.message})"
    else:
        who = ("not supervised by DPC (no ComfyUI install set in Settings, or not this node's own "
               "address): used as it answers")
    return f"ComfyUI at {api_url}: {who}."


def _server_lines(stats: Any) -> List[str]:
    system = stats.get("system") if isinstance(stats, dict) else None
    version = str(system.get("comfyui_version") or "").strip() if isinstance(system, dict) else ""
    found = _version_tuple(version)
    floor = f"DPC relies on ComfyUI {MIN_COMFYUI_VERSION} or newer"
    if not version:
        lines = [f"Version: not reported ({floor})."]
    elif found is None:
        lines = [f"Version: {version}, which DPC cannot compare ({floor})."]
    elif found < _version_tuple(MIN_COMFYUI_VERSION):
        lines = [f"Version: {version}, OLDER than {MIN_COMFYUI_VERSION}, the oldest DPC relies on: some "
                 f"answers below may be missing (the cloud-node marks need 0.3.30). Tell the owner to "
                 f"update ComfyUI."]
    else:
        lines = [f"Version: {version} ({floor})."]
    devices = stats.get("devices") if isinstance(stats, dict) else None
    if isinstance(devices, list) and devices and isinstance(devices[0], dict):
        dev = devices[0]
        name = str(dev.get("name") or dev.get("type") or "?")
        try:
            gib = 1024 ** 3
            lines.append(f"Device: {name}, {int(dev['vram_free']) / gib:.1f} of "
                         f"{int(dev['vram_total']) / gib:.1f} GiB VRAM free.")
        except (KeyError, TypeError, ValueError):
            lines.append(f"Device: {name}.")
    return lines


def _top_category(node: dict) -> str:
    return str(node.get("category") or "uncategorized").split("/", 1)[0] or "uncategorized"


def _node_list_lines(info: Dict[str, Any]) -> List[str]:
    """Node classes by top category, bounded: totals first, then as many names per category as
    fit; API (cloud) nodes and deprecated ones are counted, not listed."""
    nodes = {name: d for name, d in info.items() if isinstance(d, dict)}
    api = {n for n, d in nodes.items() if d.get("api_node") is True}
    deprecated = {n for n, d in nodes.items() if d.get("deprecated") is True} - api
    groups: Dict[str, List[str]] = {}
    for name in sorted(nodes):
        if name not in api and name not in deprecated:
            groups.setdefault(_top_category(nodes[name]), []).append(name)
    listed = sum(len(v) for v in groups.values())
    head = (f"Node types: {len(nodes)} ({listed} in {len(groups)} categories below; "
            f"{len(api)} API (cloud) and {len(deprecated)} deprecated not listed).")
    budget = _CAPABILITIES_SECTION_CHARS
    cats = sorted(groups, key=str.lower)
    shown: Dict[str, List[str]] = {cat: [] for cat in cats}

    def row_of(cat: str) -> str:
        names, some = groups[cat], shown[cat]
        row = f"  {cat} ({len(names)})"
        if some:
            row += ": " + ", ".join(some) + (", ..." if len(some) < len(names) else "")
        return row

    # Every category with its count first, then one name per category per round while the
    # section has room: with many categories each still shows a name or two, not none.
    used = sum(len(row_of(c)) + 1 for c in cats)
    for depth in range(8):
        added = False
        for cat in cats:
            if len(groups[cat]) <= depth:
                continue
            before = len(row_of(cat))
            shown[cat].append(groups[cat][depth])
            grow = len(row_of(cat)) - before
            if used + grow > budget:
                shown[cat].pop()
                continue
            used += grow
            added = True
        if not added:
            break
    rows = [row_of(c) for c in cats]
    kept: List[str] = []
    used = 0
    for row in rows:
        if used + len(row) + 1 > budget:
            kept.append(f"  ... and {len(rows) - len(kept)} more categories")
            break
        kept.append(row)
        used += len(row) + 1
    return [head, *kept,
            f'  Detail: node_class="KSampler" (up to {_MAX_NODE_CLASSES}, comma-separated) gives a '
            f'class\'s inputs and outputs; node_class="<category>" lists the classes in a category.']


def _api_node_line(info: Dict[str, Any]) -> str:
    api = sorted(n for n, d in info.items() if isinstance(d, dict) and d.get("api_node") is True)
    tail = ("A cloud node sends its inputs to an outside paid service, and today nothing stops a job "
            "that uses one: do not use one unless the owner has allowed it. The setting (off by "
            "default) and the red mark on the approval card come with S2b (ADR-057 Open Question 5).")
    if not api:
        return "API (cloud) nodes present: none."
    return f"API (cloud) nodes present: {len(api)}: {_fit(api, 600)}. {tail}"


def _input_line(name: str, spec: Any) -> str:
    if not isinstance(spec, (list, tuple)) or not spec:
        return f"    {name}: (no type given)"
    kind = spec[0]
    opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    choices = None
    if isinstance(kind, list):
        choices, kind = kind, "COMBO"
    elif kind == "COMBO" and isinstance(opts.get("options"), list):
        choices = opts["options"]
    parts = [str(kind)]
    if "default" in opts:
        parts.append("default " + json.dumps(opts["default"], ensure_ascii=False, default=str)[:80])
    if "min" in opts or "max" in opts:
        parts.append(f"{opts.get('min', '')}..{opts.get('max', '')}")
    if choices is not None:
        parts.append(f"{len(choices)} choices: " + _fit([str(c) for c in choices], 600))
    return f"    {name}: " + "; ".join(parts)


def _node_detail(name: str, node: dict) -> str:
    """A class's inputs (required, optional) with types, defaults and choices, and its outputs."""
    marks = [m for m, on in (("output node", node.get("output_node")),
                             ("API (cloud) node", node.get("api_node")),
                             ("deprecated", node.get("deprecated"))) if on is True]
    lines = [f"{name} [{node.get('category') or 'uncategorized'}]" + (f" ({', '.join(marks)})" if marks else "") + ":"]
    inputs = node.get("input") if isinstance(node.get("input"), dict) else {}
    order = node.get("input_order") if isinstance(node.get("input_order"), dict) else {}
    for part in ("required", "optional"):
        specs = inputs.get(part)
        if not isinstance(specs, dict) or not specs:
            continue
        lines.append(f"  {part}:")
        names = [n for n in (order.get(part) or []) if n in specs]
        names += [n for n in specs if n not in names]
        lines.extend(_input_line(n, specs[n]) for n in names)
    outputs = node.get("output") if isinstance(node.get("output"), (list, tuple)) else []
    out_names = node.get("output_name") if isinstance(node.get("output_name"), (list, tuple)) else []
    shown = []
    for n, kind in enumerate(outputs):
        label = str(out_names[n]) if n < len(out_names) else str(kind)
        shown.append(str(kind) if label == str(kind) else f"{label}: {kind}")
    lines.append("  outputs: " + (", ".join(shown) if shown else "none"))
    return _cut("\n".join(lines), _CAPABILITIES_SECTION_CHARS, name)


def _category_or_unknown(name: str, info: Dict[str, Any]) -> str:
    """For a `node_class` that is no class: the classes of the category it names, or close names."""
    import difflib

    nodes = {n: d for n, d in info.items() if isinstance(d, dict)}
    want = name.strip().lower().rstrip("/")
    in_cat = sorted(n for n, d in nodes.items()
                    if str(d.get("category") or "").lower() == want
                    or str(d.get("category") or "").lower().startswith(want + "/"))
    if in_cat:
        return _cut(f"Category {name} ({len(in_cat)} class{'' if len(in_cat) == 1 else 'es'}): "
                    f"{_fit(in_cat, _CAPABILITIES_CATEGORY_CHARS)}",
                    _CAPABILITIES_CATEGORY_CHARS, name)
    same_case = [n for n in nodes if n.lower() == want]
    close = same_case + [n for n in difflib.get_close_matches(name, list(nodes), n=5, cutoff=0.6)
                         if n not in same_case]
    if close:
        return f"{name}: no such node class or category on this server; close names: {', '.join(close)}."
    return f"{name}: no such node class or category on this server (call without node_class for the list)."


def _model_lines(folders: Any, counts: Dict[str, Optional[list]]) -> List[str]:
    if not isinstance(folders, list):
        return []
    held = [(f, len(files)) for f, files in counts.items() if files]
    empty = sorted(f for f, files in counts.items() if files == [])
    total = sum(n for _, n in held)
    held.sort(key=lambda fn: (-fn[1], fn[0]))
    line = f"Model files: {total} in {len(held)} folders: " + _fit([f"{f} {n}" for f, n in held], 1000)
    if empty:
        line += "; empty: " + _fit(empty, 300)
    return [line + '. model_folder="<folder>" lists one folder\'s files.']


def _folder_lines(folder: str, files: Any, folders: Any) -> List[str]:
    if isinstance(files, list):
        names = [str(f) for f in files]
        return [_cut(f"Model files in {folder}: {len(names)}: " + (_fit(names, 4000) if names else "none"),
                     4200, folder)]
    known = [f for f in folders if f not in _NOT_MODEL_FOLDERS] if isinstance(folders, list) else []
    return [f"{folder}: no such model folder on this server" + (f"; folders: {', '.join(known)}." if known else ".")]


def _prompt_slot(graph: dict, ui: bool) -> str:
    """Whether comfyui_submit's `prompt` has a place in `graph`: a CLIPTextEncode not titled
    negative (`_inject_prompt`'s rule)."""
    if ui:
        found = any(isinstance(n, dict) and n.get("type") == "CLIPTextEncode"
                    and "negative" not in str(n.get("title") or "").lower() for n in graph.get("nodes", []))
        return "prompt: yes" if found else "prompt: no place"
    has_encoder = any(isinstance(n, dict) and n.get("class_type") == "CLIPTextEncode"
                      and "negative" not in str((n.get("_meta") or {}).get("title", "")).lower()
                      for n in graph.values())
    if not has_encoder:
        return "prompt: no place"
    warn = _inject_prompt(copy.deepcopy(graph), "x")
    return "prompt: yes" if warn is None else "prompt: not placed (" + warn + ")"


def _workflow_lines(ctx: ToolContext) -> List[str]:
    """The saved workflows comfyui_submit's `workflow` resolves by name: the agent's
    `comfy-ui-workflows/` folder. Named inputs do not exist yet (ADR-057 D3, S2b)."""
    folder = pathlib.Path(ctx.agent_root) / "comfy-ui-workflows" if ctx.agent_root else None
    tail = ("comfyui_submit fills two things in any of them: prompt (the first CLIPTextEncode not "
            "titled negative) and save_prefix (every save node's filename_prefix); a workflow's own "
            "named inputs come with S2b. A graph can also be given as workflow_json.")
    if folder is None or not folder.is_dir():
        return ["Saved workflows: none (no comfy-ui-workflows folder in your agent folder). " + tail]
    files = sorted((p for p in folder.rglob("*.json") if p.is_file()), key=lambda p: p.as_posix().lower())
    rows: List[str] = []
    for path in files[:30]:
        rel = path.relative_to(folder).as_posix()
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                rows.append(f"  {rel} (over 4 MB, not read here)")
                continue
            graph = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            rows.append(f"  {rel} (unreadable: {type(exc).__name__})")
            continue
        if not isinstance(graph, dict):
            rows.append(f"  {rel} (not a workflow: not a JSON object)")
            continue
        ui = _is_ui_format(graph)
        count = len(graph["nodes"]) if ui else sum(1 for v in graph.values() if isinstance(v, dict))
        rows.append(f"  {rel} ({'UI' if ui else 'API'} format, {count} nodes, {_prompt_slot(graph, ui)})")
    if len(files) > 30:
        rows.append(f"  ... and {len(files) - 30} more")
    head = f"Saved workflows (workflow=\"<name>\" in comfyui_submit, from your comfy-ui-workflows folder): {len(files)}"
    return [head, *rows, "  " + tail]


def _limit_lines(ctx: ToolContext) -> List[str]:
    """The limits of an agent's media jobs, read where music keeps them (ADR-051 D45; shared by
    every media_kind, ADR-057 amendment of 2026-12-13)."""
    from ...music.jobs import DEFAULT_AGENT_QUEUE_MAX, DEFAULT_TURN_JOBS_MAX
    from .music import _limit_of

    turn_max = _limit_of(ctx, "_music_turn_jobs_max") or DEFAULT_TURN_JOBS_MAX
    queue_max = _limit_of(ctx, "_music_agent_queue_max") or DEFAULT_AGENT_QUEUE_MAX
    return [f"Limits of comfyui_propose_job (S2b), as for music jobs: one job per call, at most {turn_max} "
            f"per turn, at most {queue_max} of your jobs queued or running at once, counted together with "
            f"your music jobs; a batch is one job. Until it lands, comfyui_submit takes up to "
            f"{MAX_BATCH_GRAPHS} graphs per call, each its own job in DPC's card queue."]


def _node_class_names(node_class: Any) -> Tuple[List[str], Optional[str]]:
    if node_class is None or node_class == "":
        return [], None
    if isinstance(node_class, str):
        names = [part.strip() for part in node_class.split(",")]
    elif isinstance(node_class, list):
        names = [str(part).strip() for part in node_class]
    else:
        return [], "node_class is a node class name, or several separated by commas."
    names = list(dict.fromkeys(n for n in names if n))
    if len(names) > _MAX_NODE_CLASSES:
        return [], f"node_class names {len(names)} classes; one call takes at most {_MAX_NODE_CLASSES}."
    return names, None


def _capabilities_bounded(text: str) -> str:
    if len(text) <= _CAPABILITIES_MAX_CHARS:
        return text
    note = (f"\n... (answer cut at {_CAPABILITIES_MAX_CHARS} characters: node types and model files "
            f"come last; node_class=\"<category>\" lists a category's classes and "
            f"model_folder=\"<folder>\" one folder's files)")
    return text[:_CAPABILITIES_MAX_CHARS - len(note)].rstrip() + note


def comfyui_capabilities(ctx: ToolContext, node_class: Any = "", model_folder: str = "",
                         api_url: str = "") -> str:
    """What this node's ComfyUI can do (ADR-057 D2): its state and queue, its version, node types,
    model files, the saved workflows, the cloud nodes present and the limits. With `node_class`
    or `model_folder` only that detail. Every read is bounded; an endpoint that fails is named and
    the rest is answered. A ComfyUI DPC is starting is not waited for."""
    api_url = _resolve_api_url(api_url)
    room = _room_refusal(ctx, "comfyui_capabilities", "", api_url)
    if room:
        return room
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available."
    classes, refusal = _node_class_names(node_class)
    if refusal:
        return f"Error: {refusal}"
    folder = str(model_folder or "").strip()
    overview = not classes and not folder
    # DPC's own side, read here (files and settings), never on the event loop.
    dpc_side = (_workflow_lines(ctx) + _limit_lines(ctx)) if overview else []

    async def _read() -> str:
        from urllib.parse import quote

        ready = await _start_comfyui_if_down(api_url)
        if ready.state == "starting":
            lines = [_starting_text(api_url)]
            from ...managers.comfyui_card import get_comfyui_coordinator, is_local_comfyui_url
            if is_local_comfyui_url(api_url):
                lines += _dpc_waiting_lines(get_comfyui_coordinator())
            lines.append(f"Version, node types and model files are read once it answers: call "
                         f"comfyui_capabilities again in about a minute (DPC relies on ComfyUI "
                         f"{MIN_COMFYUI_VERSION} or newer).")
            return "\n".join(lines + dpc_side)
        if ready.state == "failed":
            return "\n".join([_unreachable(api_url, ready.message)] + dpc_side)

        client = _get_client()
        base = api_url.rstrip("/")
        reads: Dict[str, Tuple[str, float]] = {"/system_stats": ("/system_stats", _CAPABILITIES_READ_S)}
        if overview:
            reads["/queue"] = ("/queue", _CAPABILITIES_READ_S)
            reads["/object_info"] = ("/object_info", _OBJECT_INFO_READ_S)
            reads["/models"] = ("/models", _CAPABILITIES_READ_S)
        for name in classes:
            reads[f"/object_info/{name}"] = (f"/object_info/{quote(name, safe='')}", _CAPABILITIES_READ_S)
        if folder:
            reads["/models"] = ("/models", _CAPABILITIES_READ_S)
            reads[f"/models/{folder}"] = (f"/models/{quote(folder, safe='')}", _CAPABILITIES_READ_S)
        keys = list(reads)
        got = await asyncio.gather(*(_read_json(client, base + reads[k][0], reads[k][1]) for k in keys))
        answers = {k: data for k, (data, err) in zip(keys, got) if err is None}
        failed = {k: err for k, (_d, err) in zip(keys, got) if err is not None}
        for name in classes:
            if failed.get(f"/object_info/{name}") == "HTTP 404":
                del failed[f"/object_info/{name}"]  # no such class: said below, with close names
                answers[f"/object_info/{name}"] = {}
        if folder and failed.get(f"/models/{folder}") == "HTTP 404":
            del failed[f"/models/{folder}"]  # no such folder: said below, with the folders there are
        if failed and not answers and all(err == "not answering" for err in failed.values()):
            return "\n".join([await _not_answering(api_url)] + dpc_side)

        lines = [_instance_line(api_url, ready)]
        if "/system_stats" in answers:
            lines += _server_lines(answers["/system_stats"])
        failed_at = len(lines)  # the "Not read" line goes here, ahead of anything a cut drops
        info = answers.get("/object_info")
        if overview:
            # The queue, the cloud nodes, the workflows and the limits come first: no argument
            # asks for them alone. Node types and model files, which node_class and
            # model_folder detail, come last, where a cut at the limit falls.
            if "/queue" in answers:
                try:
                    lines += ["Queue: " + "\n".join(_queue_lines(answers["/queue"], api_url, 20))]
                except Exception as exc:  # noqa: BLE001
                    failed["/queue"] = _read_error(exc, _CAPABILITIES_READ_S)
            if isinstance(info, dict):
                lines.append(_api_node_line(info))
            lines += dpc_side
            if isinstance(info, dict):
                lines += _node_list_lines(info)
            folders = answers.get("/models")
            if isinstance(folders, list):
                wanted = [f for f in folders if isinstance(f, str) and f not in _NOT_MODEL_FOLDERS]
                listed = await asyncio.gather(*(_read_json(client, f"{base}/models/{quote(f, safe='')}",
                                                           _CAPABILITIES_READ_S) for f in wanted))
                counts: Dict[str, Optional[list]] = {}
                for f, (files, err) in zip(wanted, listed):
                    if err is not None:
                        failed[f"/models/{f}"] = err
                    elif isinstance(files, list):
                        counts[f] = files
                lines += _model_lines(folders, counts)
        full_info: Optional[Dict[str, Any]] = None
        for name in classes:
            found = answers.get(f"/object_info/{name}")
            if isinstance(found, dict) and isinstance(found.get(name), dict):
                lines.append(_node_detail(name, found[name]))
            elif f"/object_info/{name}" in answers:
                # No such class: the full list says whether it names a category, or what is close.
                if full_info is None:
                    full_info, err = await _read_json(client, f"{base}/object_info", _OBJECT_INFO_READ_S)
                    if err is not None or not isinstance(full_info, dict):
                        failed["/object_info"] = err or "not an object"
                        full_info = {}
                if full_info:
                    lines.append(_category_or_unknown(name, full_info))
                else:
                    lines.append(f"{name}: no such node class on this server.")
        if folder and (f"/models/{folder}" in answers or "/models" in answers):
            lines += _folder_lines(folder, answers.get(f"/models/{folder}"), answers.get("/models"))
        if failed:
            lines.insert(failed_at, "Not read: " + "; ".join(f"{k} ({v})" for k, v in failed.items())
                         + ". The rest was read.")
        return "\n".join(lines)

    future = asyncio.run_coroutine_threadsafe(_read(), loop)
    try:
        return _capabilities_bounded(future.result(timeout=40))
    except Exception as e:  # noqa: BLE001
        future.cancel()
        log.warning("comfyui_capabilities failed: %s", e)
        return f"Error: {type(e).__name__}: {e}"


# Last progress sample per api_url: (step, max, loop_time, prompt_id). Lets a
# poll estimate sec/iteration + ETA across calls when a single snapshot only
# catches one step (common on slow renders). Loop time is monotonic and
# comparable across calls because the agent reuses one event loop. The
# prompt_id is stored so the cross-call rate can be REJECTED when the stored
# sample belongs to a different render (the queue advanced to the next clip
# between polls) — otherwise a huge wall gap / tiny step delta yields a bogus
# inflated s/it. Module-level and keyed only by api_url: two agents polling the
# same URL concurrently could race here — acceptable while one agent drives
# renders; revisit (per-agent state) if concurrent generation lands.
_LAST_PROGRESS: dict = {}


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    return f"{sec}s" if sec < 90 else f"{sec // 60}m{sec % 60:02d}s"


def _format_progress_timing(samples: list, api_url: str, prompt_id: str = "") -> str:
    """Build a 'timing:' line (step, sec/it, ETA) from progress samples.

    ``samples`` are (step, max, loop_time) tuples collected this call.
    Rate comes from within-call samples when >=2 are seen (always accurate:
    two real sampler steps timed in one call). The cross-call fallback (using
    the last stored sample) is trusted ONLY when that sample belongs to the
    SAME ``prompt_id`` — otherwise the two samples straddle a clip switch (the
    queue advanced to the next job: tail of the previous clip + VAE decode +
    model reload + partial next clip), and dividing that large wall gap by the
    tiny step delta produces a wildly inflated s/it (the ~250/384-per-step
    ghost that made a healthy 28 s/step render look "stuck"). A different or
    unknown prompt_id -> no cross-call rate (report step only, ask to re-poll).
    Returns '' when nothing is known.
    """
    if not samples:
        return ""
    api_url = (api_url or "").rstrip("/")  # the one key; `comfyui_card._last_progress_of` reads it so
    cur_step, cur_max, cur_t = samples[-1]
    rate = None  # seconds per step
    if len(samples) >= 2:
        s0, _, t0 = samples[0]
        if cur_step - s0 > 0:
            rate = (cur_t - t0) / (cur_step - s0)
    if rate is None:
        prev = _LAST_PROGRESS.get(api_url)
        # Same render only: prev is (step, max, loop_time, prompt_id).
        if prev and len(prev) >= 4 and prompt_id and prev[3] == prompt_id:
            p_step, _, p_t, _ = prev
            if cur_step - p_step > 0 and cur_t - p_t > 0:
                rate = (cur_t - p_t) / (cur_step - p_step)
    _LAST_PROGRESS[api_url] = (cur_step, cur_max, cur_t, prompt_id)
    parts = [f"step {cur_step}/{cur_max}"]
    if rate:
        eta = max(0, (cur_max or 0) - cur_step) * rate
        parts.append(f"~{rate:.1f}s/it")
        parts.append(f"ETA ~{_fmt_dur(eta)}")
    else:
        parts.append("(poll again in a few s for s/it & ETA)")
    return "timing: " + " | ".join(parts)


def comfyui_progress(ctx: ToolContext, timeout: int = 10, api_url: str = "") -> str:
    """Report ComfyUI generation progress, waiting for a real sampler step.

    Slow models (Bernini ~27s/step) emit a 'progress' event only once per
    step, so a short fixed window would catch only the periodic status
    heartbeat (queue_remaining) and no step — useless to the agent. This
    keeps listening until it actually sees a progress step (or the run
    ends), then grabs one more sample for an s/it + ETA estimate. ``timeout``
    is the *minimum* listen window once a step is seen; a hard cap
    (HARD_CAP) bounds the wait so it never hangs even between slow steps.
    """
    api_url = _resolve_api_url(api_url)
    from ..owner_approval import is_multi_node_group
    room_closed = is_multi_node_group(ctx)
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available."
    timeout = max(3, min(timeout, 60))
    # Must exceed TWO slow steps (~28s each) so the accurate within-call
    # 2-sample rate can be captured in one call when the agent asks for a long
    # enough window (timeout ~= 60) — otherwise only 1 step fits and we fall
    # back to the (prompt_id-guarded) cross-call estimate.
    HARD_CAP = 65.0

    async def _progress():
        import websockets
        ws_url = api_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url.rstrip('/')}/ws?clientId=dpc-forge-progress"
        events = []
        prog_samples = []
        cur_prompt_id = ""  # which render these samples belong to
        try:
            async with websockets.connect(ws_url, close_timeout=3) as ws:
                start = asyncio.get_event_loop().time()
                while True:
                    elapsed = asyncio.get_event_loop().time() - start
                    # Stop when: hard cap hit (safety); we have a step AND the
                    # nominal window elapsed; or we have 2 samples (step+rate).
                    if elapsed >= HARD_CAP:
                        break
                    if prog_samples and elapsed >= timeout:
                        break
                    if len(prog_samples) >= 2:
                        break
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        data = json.loads(raw)
                        msg_type = data.get("type", "")
                        msg_data = data.get("data", {})
                        # ComfyUI tags most events with the prompt_id of the
                        # running job; capture it so the timing estimator can
                        # tell one clip's samples from the next.
                        pid = msg_data.get("prompt_id")
                        if pid:
                            cur_prompt_id = pid
                        if msg_type == "progress":
                            val = msg_data.get("value", 0)
                            mx = msg_data.get("max", 0)
                            prog_samples.append((val, mx, asyncio.get_event_loop().time()))
                            events.append(f"progress: step {val}/{mx}")
                        elif msg_type == "executing":
                            node = msg_data.get("node", "")
                            if node:
                                events.append(f"executing: node {node}")
                            else:
                                events.append("executing: done (all nodes finished)")
                                break
                        elif msg_type == "executed":
                            events.append(f"executed: node {msg_data.get('node', '?')}")
                        elif msg_type == "execution_error":
                            events.append(f"error: {msg_data.get('exception_message', str(msg_data))}")
                            break
                        elif msg_type == "status":
                            q = msg_data.get("status", {}).get("exec_info", {})
                            remaining_q = q.get("queue_remaining", 0)
                            # Heartbeat only — keep as context, not a stop signal.
                            events.append(f"queue_remaining={remaining_q}")
                    except asyncio.TimeoutError:
                        continue
        except Exception as e:
            if not events:
                if isinstance(e, OSError):
                    return await _not_answering(api_url, f"WebSocket: {e}")
                return f"Error: cannot connect to ComfyUI WebSocket: {e}"
            events.append(f"(connection closed: {e})")

        # ADR-049 Decision 9 (Mike #150): beside another person's node only the progress of a
        # job started in this chat is shown; the running job may be anyone's.
        if room_closed and not _job_of_this_chat(ctx, cur_prompt_id, api_url):
            log.info("comfyui_progress refused: the running job is not one of this chat's, "
                     "and a node that is not the owner's is in this room")
            return ("⚠️ comfyui_progress was not shown: another person's node is in this chat, and "
                    "the job running on ComfyUI is not one started in this chat.")
        timing = _format_progress_timing(prog_samples, api_url, cur_prompt_id)
        if timing:
            # We have a real step/ETA: drop the heartbeat noise so the agent
            # sees the signal, not 'queue_remaining=1' lines, then append it.
            events = [e for e in events if not e.startswith("queue_remaining=")]
            events.append(timing)
        if not events:
            return (
                "No sampler step seen within the wait window — the running job "
                "may be between nodes (model load / VAE decode) or the queue is "
                "idle. Call again in a few seconds."
            )
        return "\n".join(events)

    future = asyncio.run_coroutine_threadsafe(_progress(), loop)
    return future.result(timeout=HARD_CAP + 10)


def comfyui_convert(ctx: ToolContext, input_path: str, output_path: str = "", fps: int = 16, codec: str = "libx264") -> str:
    """Convert ComfyUI animated WEBP output to MP4 via Pillow frame extraction + ffmpeg."""
    import shutil
    import tempfile

    # Both paths go through the file tools' gate on every turn, the owner's too: the output
    # was written wherever it named, the DPC home included (Zcode, 2026-12-10).
    try:
        src = _gated_file(ctx, input_path, write=False)
    except PermissionError as e:
        return f"⚠️ Not run: {e}"
    except (OSError, ValueError) as e:
        return f"⚠️ Not run: the path {input_path} could not be checked ({e})."
    if not src.exists():
        return f"Error: input file not found: {input_path}"

    if not output_path:
        output_path = str(src.with_suffix(".mp4"))
    try:
        dst = _gated_file(ctx, output_path, write=True)
    except PermissionError as e:
        return f"⚠️ Not run: {e}"
    except (OSError, ValueError) as e:
        return f"⚠️ Not run: the path {output_path} could not be checked ({e})."
    dst.parent.mkdir(parents=True, exist_ok=True)

    tmp_dir = None
    try:
        from PIL import Image
        img = Image.open(str(src))
        n_frames = getattr(img, "n_frames", 1)
        if n_frames < 2:
            return "Error: input is not an animated WEBP (single frame)."

        tmp_dir = tempfile.mkdtemp(prefix="comfyui_convert_")
        for i in range(n_frames):
            img.seek(i)
            frame = img.convert("RGB")
            frame.save(pathlib.Path(tmp_dir) / f"frame_{i:05d}.png")

        pattern = str(pathlib.Path(tmp_dir) / "frame_%05d.png")
        cmd = [
            "ffmpeg", "-y",
            "-framerate", str(fps),
            "-i", pattern,
            "-c:v", codec,
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(dst),
        ]
        # `-y` above already answers ffmpeg's only prompt, but the child still
        # inherits the service console; closing stdin costs nothing and keeps
        # the rule the same in all three places that spawn a process.
        result = subprocess.run(
            cmd, capture_output=True, encoding="utf-8", errors="replace",
            timeout=120, stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            stderr = result.stderr[-500:] if result.stderr else ""
            return f"Error: ffmpeg exit {result.returncode}: {stderr}"
        if not dst.exists():
            return "Error: ffmpeg completed but output file not found."
        size_mb = dst.stat().st_size / (1024 * 1024)
        return f"Done. output={dst}, size={size_mb:.1f}MB, frames={n_frames}, fps={fps}"
    except ImportError:
        return "Error: Pillow not installed (pip install Pillow)."
    except FileNotFoundError:
        return "Error: ffmpeg not found in PATH."
    except subprocess.TimeoutExpired:
        return "Error: ffmpeg timed out after 120s."
    except Exception as e:
        return f"Error: {e}"
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _find_message(messages: list, event: str):
    """Return the data payload of the first [event, data] message, or None."""
    for m in messages:
        if isinstance(m, list) and m and m[0] == event:
            return m[1] if len(m) > 1 else {}
    return None


def _format_history_entry(prompt_id: str, entry: dict) -> str:
    """Parse a /history entry's status.messages into a readable diagnosis:
    status, duration, cached nodes, failed-node exception + traceback, outputs."""
    lines: List[str] = []
    status = entry.get("status", {}) or {}
    lines.append(f"## Execution {prompt_id}")
    lines.append(f"status={status.get('status_str', '?')} completed={status.get('completed')}")

    messages = status.get("messages", []) or []
    start = _find_message(messages, "execution_start")
    end = _find_message(messages, "execution_success") or _find_message(messages, "execution_error")
    if isinstance(start, dict) and isinstance(end, dict) and "timestamp" in start and "timestamp" in end:
        try:
            lines.append(f"duration={((end['timestamp'] - start['timestamp']) / 1000.0):.2f}s")
        except Exception:  # noqa: BLE001
            pass

    cached = _find_message(messages, "execution_cached")
    if isinstance(cached, dict) and cached.get("nodes"):
        lines.append(f"cached_nodes={', '.join(map(str, cached['nodes']))}")

    err = _find_message(messages, "execution_error")
    if isinstance(err, dict):
        lines.append("")
        lines.append("### Error")
        if err.get("node_id") is not None:
            lines.append(f"failed_node={err.get('node_id')} ({err.get('node_type', '?')})")
        if err.get("exception_type"):
            lines.append(f"exception_type={err['exception_type']}")
        if err.get("exception_message"):
            lines.append(f"exception={err['exception_message']}")
        tb = err.get("traceback")
        if isinstance(tb, list) and tb:
            lines.append("traceback:")
            lines.append("".join(tb))

    if _find_message(messages, "execution_interrupted") is not None:
        lines.append("(execution interrupted/cancelled)")

    outputs = _collect_outputs(entry)
    if outputs:
        lines.append(f"outputs={', '.join(outputs)}")
    return "\n".join(lines)


def _format_utc_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:  # noqa: BLE001
        return None


def _format_dpc_job_diagnosis(job: "ComfyUIJob", reason: str) -> str:
    """Format a post-run diagnosis from DPC's saved `ComfyUIJob` record."""
    job_state = getattr(job, "state", "unknown") or "unknown"
    prompt_id_val = getattr(job, "prompt_id", None)
    job_id_val = getattr(job, "job_id", "?")
    workflow_label = getattr(job, "workflow_label", "")
    started_at = getattr(job, "started_at", None)
    finished_at = getattr(job, "finished_at", None)
    dur = getattr(job, "execution_duration_s", None)
    failed_node_id = getattr(job, "failed_node_id", None)
    failed_node_type = getattr(job, "failed_node_type", None)
    exception_type = getattr(job, "exception_type", None)
    exception_message = getattr(job, "exception_message", None)
    error_val = getattr(job, "error", None)
    state_reason = getattr(job, "state_reason", None)
    outputs = getattr(job, "outputs", None) or []

    status_map = {
        "done": "done (success)",
        "failed": "failed (error)",
        "cancelled": "cancelled",
    }
    status_label = status_map.get(job_state, job_state)
    lines: List[str] = [
        f"## Execution {prompt_id_val or job_id_val}",
        f"source=DPC saved job record ({reason})",
    ]
    meta = [
        f"job_id={job_id_val}",
        f"prompt_id={prompt_id_val}" if prompt_id_val else "prompt_id=(not assigned)",
    ]
    if workflow_label:
        meta.append(f"workflow={workflow_label}")
    lines.append(" ".join(meta))
    lines.append(f"status={status_label} completed={job_state == 'done'}")

    started_iso = _format_utc_ts(started_at)
    finished_iso = _format_utc_ts(finished_at)
    if started_iso:
        lines.append(f"started_at={started_iso}")
    if finished_iso:
        lines.append(f"finished_at={finished_iso}")

    if dur is None and started_at is not None and finished_at is not None:
        raw_dur = finished_at - started_at
        if raw_dur >= 0:
            dur = raw_dur
    if dur is not None:
        lines.append(f"duration={dur:.2f}s")

    if job_state == "failed" or (error_val and job_state != "cancelled"):
        lines.append("")
        lines.append("### Error")
        has_structured = False
        if failed_node_id is not None or failed_node_type:
            lines.append(f"failed_node={failed_node_id or '?'} ({failed_node_type or '?'})")
            has_structured = True
        if exception_type:
            lines.append(f"exception_type={exception_type}")
            has_structured = True
        if exception_message:
            lines.append(f"exception={exception_message}")
            has_structured = True
        if error_val and not has_structured:
            lines.append(f"error={error_val}")
    elif job_state == "cancelled":
        lines.append("(execution interrupted/cancelled)")
        if error_val:
            lines.append(f"error={error_val}")

    if job_state in _UNFINISHED_STATES and state_reason:
        lines.append(f"state_reason={state_reason}")

    if outputs:
        lines.append(f"outputs={', '.join(outputs)}")
    return "\n".join(lines)


def comfyui_diagnose(ctx: ToolContext, prompt_id: str = "", include_logs: bool = True,
                     log_keyword: str = "", api_url: str = "") -> str:
    """Post-failure diagnosis: parse a prompt's execution history (exception,
    failed node, traceback, timing) + optionally tail the server logs. Falls back
    to DPC's saved job record without starting ComfyUI when the server is stopped
    or has restarted and cleared its in-memory history."""
    api_url = _resolve_api_url(api_url)
    room = _room_refusal(ctx, "comfyui_diagnose", prompt_id, api_url)
    if room:
        return room
    logs_withheld = False
    if include_logs:
        from ..owner_approval import is_multi_node_group
        # The server log is the whole server's, not this chat job's (ADR-049 Decision 9).
        logs_withheld = is_multi_node_group(ctx)
        include_logs = not logs_withheld
    loop = ctx.agent_event_loop
    if loop is None:
        return "Error: no event loop available (agent_event_loop not set)."

    from ...managers.comfyui_card import get_comfyui_coordinator
    coord = get_comfyui_coordinator()
    normalized_url = api_url.rstrip("/")
    job = coord.get_job(prompt_id) if prompt_id else None
    if job is not None:
        job_url = getattr(job, "api_url", None)
        if job_url and str(job_url).rstrip("/") != normalized_url:
            job = None
    job_prompt_id = getattr(job, "prompt_id", None) if job is not None else None
    job_state = getattr(job, "state", None) if job is not None else None
    lookup_pid = (job_prompt_id or prompt_id) if job is not None else prompt_id

    async def _diag():
        out: List[str] = []
        client = _get_client()
        latest_fn = getattr(coord, "latest_finished_job", None)

        if job is not None and not job_prompt_id and job_state in {"done", "failed", "cancelled"}:
            out.append(_format_dpc_job_diagnosis(job, "job ended before ComfyUI assigned a prompt_id"))
        else:
            try:
                path = f"/history/{lookup_pid}" if lookup_pid else "/history"
                resp = await client.get(f"{normalized_url}{path}")
                resp.raise_for_status()
                hist = resp.json()
                if isinstance(hist, dict) and lookup_pid and lookup_pid in hist:
                    out.append(_format_history_entry(lookup_pid, hist[lookup_pid]))
                elif isinstance(hist, dict) and not lookup_pid and hist:
                    pid, entry = list(hist.items())[-1]  # most recent execution
                    out.append(_format_history_entry(pid, entry))
                else:
                    fallback_job = (
                        job
                        if job is not None
                        else (latest_fn(api_url=normalized_url) if not prompt_id and callable(latest_fn) else None)
                    )
                    if fallback_job is not None:
                        out.append(
                            _format_dpc_job_diagnosis(
                                fallback_job,
                                "ComfyUI has no history for this prompt — likely restarted",
                            )
                        )
                    elif hist and isinstance(hist, dict) and job is None and prompt_id:
                        pid, entry = list(hist.items())[-1]
                        out.append(_format_history_entry(pid, entry))
                    else:
                        out.append(f"No history for prompt {prompt_id}." if prompt_id else "No execution history.")
            except httpx.ConnectError:
                fallback_job = (
                    job
                    if job is not None
                    else (latest_fn(api_url=normalized_url) if not prompt_id and callable(latest_fn) else None)
                )
                if fallback_job is not None:
                    out.append(_format_dpc_job_diagnosis(fallback_job, "ComfyUI is not running; not started"))
                    if include_logs:
                        out.append("")
                        out.append("(Server logs unavailable while ComfyUI is stopped; ComfyUI was not started.)")
                    elif logs_withheld:
                        out.append("")
                        out.append("(Server logs not shown: another person's node is in this chat, and the "
                                   "log is the whole server's.)")
                    return "\n".join(out)
                detail = (
                    f"ComfyUI is not running and DPC has no saved record for '{prompt_id}'; ComfyUI was not started"
                    if prompt_id
                    else "ComfyUI is not running and DPC has no saved job record; ComfyUI was not started"
                )
                return _unreachable(api_url, detail)
            except Exception as e:  # noqa: BLE001
                log.warning("comfyui_diagnose history failed: %s", e)
                out.append(f"Error reading history: {e}")
                if job is not None:
                    out.append("")
                    out.append(_format_dpc_job_diagnosis(job, f"ComfyUI history error: {e}"))

        if include_logs:
            try:
                logs = await _fetch_logs(client, api_url, log_keyword, 100)
                if logs:
                    header = "### Server logs" + (f" (filter='{log_keyword}')" if log_keyword else "")
                    out.append("")
                    out.append(header)
                    out.append(logs)
            except httpx.ConnectError:
                out.append("")
                out.append("(Server logs unavailable while ComfyUI is stopped; ComfyUI was not started.)")
            except Exception as e:  # noqa: BLE001
                out.append(f"(log fetch failed: {e})")
        elif logs_withheld:
            out.append("")
            out.append("(Server logs not shown: another person's node is in this chat, and the "
                       "log is the whole server's.)")

        return "\n".join(out)

    future = asyncio.run_coroutine_threadsafe(_diag(), loop)
    return future.result(timeout=30)


def get_tools() -> List[ToolEntry]:
    configured = _resolve_api_url("")
    api_url_doc = (
        "ComfyUI API URL. Omit it: the tool then uses this node's ComfyUI address, set by the "
        f"owner in Settings ([comfyui] api_url; {configured} when these tools were loaded)."
    )
    return [
        ToolEntry(
            name="comfyui_submit",
            schema={
                "name": "comfyui_submit",
                "description": (
                    "Submit a ComfyUI workflow for generation. "
                    "Pass workflow (filename or absolute path) + prompt (text); the tool "
                    "reads the file, injects prompt into the positive CLIPTextEncode node, submits. "
                    "UI/graph-format workflows are converted to API format generically using "
                    "the server's /object_info schema, so custom nodes (Bernini-R, SVG nodes, "
                    "etc.) convert as long as they are installed; nodes missing from /object_info "
                    "are skipped with a warning. API-format graphs are submitted as-is. "
                    "Alternative: pass workflow_json directly (a dict already in API format). "
                    "Many graphs (one per shot, a pack of stills): pass them all at once in batch, "
                    "each item with its own workflow or workflow_json, prompt and save_prefix; each "
                    "becomes one job in DPC's card queue and you are woken once for the batch. "
                    "For local ComfyUI, coordinates GPU card access (an idle local LLM engine yields "
                    "the card and reloads when done) and returns prompt_id and/or job_id; DPC wakes "
                    "you once automatically when your queued local ComfyUI render(s) finish (or "
                    "immediately if a job fails) — no polling or timed check_back is needed. "
                    "Always queue through this tool: never POST to ComfyUI's HTTP API yourself (a "
                    "script, curl, run_shell). Such jobs skip DPC's card queue; DPC then sees them "
                    "in ComfyUI's queue, treats ComfyUI as holding the GPU card, and cannot stop "
                    "them or wake you for them. "
                    "Node types, their inputs, model files and the saved workflows come from "
                    "comfyui_capabilities; never read /object_info or the model folders yourself. "
                    "How-to: docs/agent/DPC_AGENT_COMFYUI.md."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workflow": {
                            "type": "string",
                            "description": (
                                "Workflow JSON filename resolved under <agent_root>/comfy-ui-workflows/, "
                                "OR an absolute path to a workflow kept elsewhere "
                                "(e.g. a project repo's comfy-workflows/ dir)."
                            ),
                        },
                        "prompt": {
                            "type": "string",
                            "description": "Text prompt to inject into the positive CLIPTextEncode node.",
                        },
                        "workflow_json": {
                            "type": "object",
                            "description": "Raw ComfyUI workflow JSON in API format (submitted as-is).",
                        },
                        "save_prefix": {
                            "type": "string",
                            "description": (
                                "Optional. Overrides filename_prefix on every save node "
                                "(SaveImage/SaveVideo/TS_SaveSVGString/…) so outputs are named "
                                "(e.g. 'icon_brain' -> icon_brain_*.svg) instead of colliding on a "
                                "shared default. Use a distinct value per run for batch packs."
                            ),
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                        "batch": {
                            "type": "array",
                            "maxItems": MAX_BATCH_GRAPHS,
                            "description": (
                                f"Optional, instead of workflow/workflow_json: up to {MAX_BATCH_GRAPHS} "
                                "graphs queued in one call. Nothing is queued if any item cannot be "
                                "read or converted; the answer lists every item's job_id."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "workflow": {
                                        "type": "string",
                                        "description": "Workflow filename or absolute path, as for workflow.",
                                    },
                                    "workflow_json": {
                                        "type": "object",
                                        "description": "A graph in API format, as for workflow_json.",
                                    },
                                    "prompt": {
                                        "type": "string",
                                        "description": "Text injected into this graph's positive prompt.",
                                    },
                                    "save_prefix": {
                                        "type": "string",
                                        "description": "filename_prefix for this graph's save nodes.",
                                    },
                                },
                            },
                        },
                    },
                    "required": [],
                },
            },
            handler=comfyui_submit,
            is_code_tool=False,
            timeout_sec=45,
            is_core=False,
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
        ToolEntry(
            name="comfyui_check",
            schema={
                "name": "comfyui_check",
                "description": (
                    "Non-blocking single check of ComfyUI workflow status. "
                    "Pass either the prompt_id or the local job_id (comfy_...) in the prompt_id parameter; there is no job_id parameter. "
                    "Returns queued/pending/not_found, 'Done. outputs=...', 'Cancelled: ...', or 'Error: ...'. "
                    "For long local renders, do not poll in a loop — DPC wakes you once automatically "
                    "when your queue finishes (or immediately on failure)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "prompt_id": {
                            "type": "string",
                            "description": "The prompt_id or job_id (comfy_...) returned by comfyui_submit.",
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                    },
                    "required": ["prompt_id"],
                },
            },
            handler=comfyui_check,
            is_code_tool=False,
            timeout_sec=15,
            is_core=False,
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
        ToolEntry(
            name="comfyui_wait",
            schema={
                "name": "comfyui_wait",
                "description": (
                    "Blocking wait for ComfyUI workflow completion. Pass either the prompt_id or the local job_id "
                    "(comfy_...) in the prompt_id parameter; there is no job_id parameter. "
                    "Waits for the local GPU card swap if needed and returns output filenames on success. "
                    "On a local-LLM turn holding the card, returns immediately because DPC wakes you "
                    "once automatically once the render queue finishes (or immediately if a job fails). "
                    "Use timeout parameter to control wait time (default 300s, max 600s). "
                    "Use comfyui_check for non-blocking status checks."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "prompt_id": {
                            "type": "string",
                            "description": "The prompt_id or job_id (comfy_...) returned by comfyui_submit.",
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Max seconds to wait (default 300, min 30, max 600). Use 180 for warm start, 420 for cold/heavy tasks.",
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                    },
                    "required": ["prompt_id"],
                },
            },
            handler=comfyui_wait,
            is_code_tool=False,
            timeout_sec=610,
            is_core=False,
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
        ToolEntry(
            name="comfyui_cancel_job",
            schema={
                "name": "comfyui_cancel_job",
                "description": (
                    "Cancel a ComfyUI job you queued through DPC in this chat: by its id, or all of "
                    "your jobs still queued in DPC (all_queued=true). A job still waiting in DPC's "
                    "card queue is taken out at once; one already in ComfyUI is stopped by its own "
                    "prompt_id only, never anything else on the server. Only your own jobs from "
                    "this chat: another agent's job, a job from another chat and a job not queued "
                    "through DPC are never touched. The answer lists what was cancelled and what "
                    "was not, and why. You get no wake for a job you cancelled."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "prompt_id": {
                            "type": "string",
                            "description": "The job_id (comfy_...) or prompt_id returned by comfyui_submit.",
                        },
                        "all_queued": {
                            "type": "boolean",
                            "description": (
                                "Cancel all your jobs of this chat still queued in DPC (not yet "
                                "handed to ComfyUI); a running render is left alone."
                            ),
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                    },
                    "required": [],
                },
            },
            handler=comfyui_cancel_job,
            is_code_tool=False,
            timeout_sec=30,
            is_core=False,
            # Mike's call, DPC Project team chat 309, 2026-12-16: on by default, an exception to
            # the S148 rule. It touches only the calling agent's own jobs in its own chat, so an
            # agent can take back its own mistake at once.
            default_enabled=True,
            owner_approval_for_others=True,  # ADR-053, as its siblings
        ),
        ToolEntry(
            name="comfyui_capabilities",
            schema={
                "name": "comfyui_capabilities",
                "description": (
                    "What this node's ComfyUI can do, in one compact answer: whether DPC started it, "
                    "adopted it or is starting it; its queue (each job's prompt_id and label, DPC's "
                    "jobs marked with their job_id and the jobs not queued through DPC marked, plus "
                    "DPC's jobs still waiting for the card); its version and the minimum DPC relies "
                    "on; node types by category with totals; model files by folder with counts; the "
                    "saved workflows comfyui_submit takes by name; the API (cloud) nodes present; "
                    "and the job limits. With node_class, a class's inputs (types, defaults, "
                    "choices) and outputs, enough to build a graph; with model_folder, one "
                    "folder's file names. Read node types, models and workflows here, never "
                    "from /object_info or the model folders through the shell or a script. While "
                    "any job not queued through DPC is in the queue, DPC treats ComfyUI as holding "
                    "the GPU card and cannot stop it: queue your renders only through comfyui_submit "
                    "(a batch if many), never by POSTing to ComfyUI directly."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "node_class": {
                            "type": "string",
                            "description": (
                                f"Optional. A node class name (e.g. 'KSampler'), or up to "
                                f"{_MAX_NODE_CLASSES} separated by commas: their inputs and "
                                f"outputs. A category name (e.g. 'loaders') lists its classes."
                            ),
                        },
                        "model_folder": {
                            "type": "string",
                            "description": (
                                "Optional. A model folder (e.g. 'checkpoints', 'loras', 'vae'): "
                                "its file names, as a workflow's loader nodes take them."
                            ),
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                    },
                    "required": [],
                },
            },
            handler=comfyui_capabilities,
            is_code_tool=False,
            timeout_sec=45,
            is_core=False,
            # Read-only, but it reads the owner's model and queue outside the sandbox and starts
            # ComfyUI on demand (ADR-057 D1): off by default, as comfyui_queue_status was.
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
        ToolEntry(
            name="comfyui_progress",
            schema={
                "name": "comfyui_progress",
                "description": (
                    "One-shot WebSocket snapshot of ComfyUI generation progress. "
                    "Shows current step (e.g. step 5/20), which node is executing, "
                    "queue status, and errors. Use during long generations to check status. "
                    "Reports s/it + ETA. IMPORTANT for the s/it to be accurate: the "
                    "reported rate is a real per-step delta only when either two steps are "
                    "seen in one call, or the previous poll was of the SAME running job. "
                    "On slow models (>~22s/step, e.g. Bernini ~28s) pass timeout=60 so two "
                    "real steps are captured in a single call — a short poll catches one step "
                    "and, right after a clip finishes in a batch, cannot compute a trustworthy "
                    "rate (it says 'poll again') rather than emitting an inflated number. "
                    "It blocks the turn while it listens (up to about 65 s): to see what is queued "
                    "and whose it is, call comfyui_capabilities instead; after comfyui_submit do "
                    "not poll at all, DPC wakes you when your queue finishes."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "timeout": {
                            "type": "integer",
                            "description": "Seconds to listen for events (default 10, max 60). Use 60 on slow models to capture two steps and get an accurate s/it in one call.",
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                    },
                    "required": [],
                },
            },
            handler=comfyui_progress,
            is_code_tool=False,
            timeout_sec=80,
            is_core=False,
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
        ToolEntry(
            name="comfyui_convert",
            schema={
                "name": "comfyui_convert",
                "description": (
                    "Convert ComfyUI animated WEBP output to MP4 via ffmpeg (fallback). "
                    "Use only if SaveVideo node is unavailable. Preferred path: SaveVideo in workflow. "
                    "Uses libx264 + yuv420p for universal compatibility."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "input_path": {
                            "type": "string",
                            "description": (
                                "Path to animated WEBP file from ComfyUI output: relative to the "
                                "sandbox, or an absolute path the agent's extended paths allow."
                            ),
                        },
                        "output_path": {
                            "type": "string",
                            "description": (
                                "Path for MP4 output, under the same rule (an absolute one needs "
                                "extended write access). Default: same name with .mp4 extension."
                            ),
                        },
                        "fps": {
                            "type": "integer",
                            "description": "Output framerate (default: 16, matching ComfyUI SaveAnimatedWEBP).",
                        },
                        "codec": {
                            "type": "string",
                            "description": "Video codec (default: libx264). Use libx265 for smaller files.",
                        },
                    },
                    "required": ["input_path"],
                },
            },
            handler=comfyui_convert,
            is_code_tool=False,
            timeout_sec=120,
            is_core=False,
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
        ToolEntry(
            name="comfyui_diagnose",
            schema={
                "name": "comfyui_diagnose",
                "description": (
                    "Diagnose a ComfyUI execution after it finishes or fails. Parses the prompt's "
                    "history into a readable report: status, duration, cached nodes, and on "
                    "failure the exception type/message, which node failed, and the Python "
                    "traceback. Optionally tails the server logs (keyword-filterable). If "
                    "ComfyUI has stopped or restarted and cleared its history, answers from "
                    "DPC's saved job record without starting ComfyUI. Call once after "
                    "comfyui_check/comfyui_wait returns an error — not in a poll loop."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "prompt_id": {
                            "type": "string",
                            "description": "prompt_id or DPC job_id (comfy_...) to diagnose. Omit to use the most recent execution.",
                        },
                        "include_logs": {
                            "type": "boolean",
                            "description": "Also tail the ComfyUI server logs (default true).",
                        },
                        "log_keyword": {
                            "type": "string",
                            "description": "Case-insensitive filter for log lines (e.g. 'error', 'VRAM', a node name).",
                        },
                        "api_url": {
                            "type": "string",
                            "description": api_url_doc,
                        },
                    },
                    "required": [],
                },
            },
            handler=comfyui_diagnose,
            is_code_tool=False,
            timeout_sec=30,
            is_core=False,
            default_enabled=False,
            owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
        ),
    ]


# ADR-053: the ComfyUI tools ask the owner when someone else asked for the turn (they were
# owner_only, ADR-051 D43). owner_only was their only guard, and they take paths and a server
# URL as given (Zcode's review): on a foreign request every path goes through the file
# tools' own gate first (`tools.core._resolve_file_path`: the sandbox, the profile's grants
# and what is closed to the turn) and only the default local server is spoken to, before
# any card. A submit runs a workflow on the GPU, so its card states the cost.
def _comfyui_foreign_refusal(ctx: ToolContext, args: Dict[str, Any]) -> Optional[str]:
    """Why this foreign-request call is refused before any card, or None."""
    api_url = args.get("api_url")
    configured = _resolve_api_url("")
    if api_url and str(api_url).strip().rstrip("/") != configured.rstrip("/"):
        return (f"⚠️ Not run: on a request of someone who is not the owner only the local "
                f"ComfyUI server set for this node ({configured}) is used, not {api_url}.")
    paths = []
    workflows = [args.get("workflow")]
    batch = args.get("batch")
    if isinstance(batch, list):
        workflows += [item.get("workflow") for item in batch if isinstance(item, dict)]
    for workflow in workflows:
        if not workflow:
            continue
        found = _resolve_workflow_path(ctx, str(workflow))
        if found is not None:
            paths.append((str(found.resolve()), False))
    if args.get("input_path"):
        paths.append((str(args["input_path"]), False))
    if args.get("output_path"):
        paths.append((str(args["output_path"]), True))
    for path, write in paths:
        try:
            # The same gate comfyui_convert itself passes its paths through.
            _gated_file(ctx, path, write)
        except PermissionError as e:
            return f"⚠️ Not run: {e}"
        except (OSError, ValueError) as e:
            return f"⚠️ Not run: the path {path} could not be checked ({e})."
    return None


def _comfyui_approval(name: str = "", cost: str = ""):
    def check(ctx: ToolContext, args: Dict[str, Any]):
        from ..owner_approval import Ask, Refuse, default_details
        # The room before any card: a card would ask the owner for what is not shown here.
        room_id = ("" if name == "comfyui_cancel_job" and _cancel_all_flag(args.get("all_queued"))
                   else str(args.get("prompt_id") or ""))
        refusal = (_room_refusal(ctx, name, room_id, _resolve_api_url(args.get("api_url")))
                   or _comfyui_foreign_refusal(ctx, args))
        if refusal:
            return Refuse(refusal)
        return Ask(default_details(args), cost=cost)
    return check


def _comfyui_submit_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import Ask, Refuse, clip
    from ...managers.comfyui_card import is_local_comfyui_url
    refusal = _comfyui_foreign_refusal(ctx, args)
    if refusal:
        return Refuse(refusal)
    api_url = _resolve_api_url(args.get("api_url"))
    cost = COMFYUI_CARD_COST_LINE if is_local_comfyui_url(api_url) else REMOTE_COMFYUI_COST_LINE
    batch = args.get("batch")
    if isinstance(batch, list) and batch:
        names = [str((item or {}).get("workflow") or "a raw workflow") if isinstance(item, dict)
                 else "(not a graph)" for item in batch]
        return Ask(clip(f"run a batch of {len(batch)} ComfyUI workflows: " + ", ".join(names)),
                   cost=cost)
    what = args.get("workflow") or ("a raw workflow" if args.get("workflow_json") else "(no workflow)")
    prompt = str(args.get("prompt") or "")
    return Ask(clip(f"run ComfyUI workflow {what}" + (f" with the prompt: {prompt}" if prompt else "")),
               cost=cost)


_get_comfyui_tools_unflagged = get_tools


def get_tools() -> List[ToolEntry]:  # noqa: F811
    from .registry import mark_owner_approval
    entries = _get_comfyui_tools_unflagged()
    checks: Dict[str, Any] = {e.name: _comfyui_approval(e.name) for e in entries}
    checks["comfyui_submit"] = _comfyui_submit_approval
    return mark_owner_approval(entries, checks)
