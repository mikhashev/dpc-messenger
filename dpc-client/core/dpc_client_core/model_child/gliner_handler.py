"""Child-side GLiNER handler for ADR-055 S3.

Strict ADR-055 D1 import isolation: this module imports ONLY Python stdlib and
`.errors` at import time. `gliner` and `torch` are imported lazily inside the
handlers, and `dpc_client_core.providers` / `dpc_client_core.dpc_agent` /
`settings` are never imported here.

One child holds one GLiNER model on one device. The backend runs two of them at
most: a CPU child started with the card hidden, and a card child that lives only
for a stint of GLiNER's card lease. A load of another model or device in a child
that already holds one is refused, so a changed setting never puts a second model
into the same process.
"""

from __future__ import annotations

import importlib
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from .errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)

GRAPH_NER_HINT = (
    "GLiNER entity extraction needs the graph-ner extra (not installed); "
    "from dpc-client/core run: uv sync --extra graph-ner --inexact"
)

_CACHE_MISS_MARKERS = (
    "local_files_only",
    "offline mode",
    "cannot find an appropriate cached snapshot",
    "cannot find the requested files",
    "no config file found",
    "no model file found",
    "neither 'model.",
)


class _GlinerState:
    def __init__(self) -> None:
        self.model: Any = None
        self.model_name: str = ""
        self.device: Optional[str] = None


_STATE = _GlinerState()


def _log_child(message: str) -> None:
    sys.stderr.write(f"[gliner_child] {message}\n")
    sys.stderr.flush()


def _is_oom_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    msg = str(exc).lower()
    return "OutOfMemoryError" in name or "out of memory" in msg or isinstance(exc, MemoryError)


def _is_cache_miss(exc: BaseException) -> bool:
    """The same markers `knowledge_graph._is_gliner_cache_miss` reads, plus the hub's own class."""
    if type(exc).__name__ == "LocalEntryNotFoundError":
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _CACHE_MISS_MARKERS)


def _load_details(**extra: Any) -> Dict[str, Any]:
    details: Dict[str, Any] = {"stage": "load"}
    details.update(extra)
    return details


def _ensure_loaded(params: Dict[str, Any]) -> Tuple[bool, float]:
    """Load the model named in `params` on its device unless this child already holds it.

    Returns `(already_loaded, load_s)`. Raises the closed error classes (ADR-055 D4)."""
    model_name = params.get("model_name")
    if not isinstance(model_name, str) or not model_name.strip():
        raise ChildInvalidRequestError("GLiNER load requires a non-empty 'model_name'")
    model_name = model_name.strip()
    device = str(params.get("device") or "cpu").strip().lower() or "cpu"

    if _STATE.model is not None:
        if _STATE.model_name == model_name and _STATE.device == device:
            return True, 0.0
        raise ChildInvalidRequestError(
            f"this child already holds {_STATE.model_name} on {_STATE.device}; "
            f"{model_name} on {device} needs a child of its own"
        )

    started = time.monotonic()
    try:
        gliner_mod = importlib.import_module("gliner")
        torch = importlib.import_module("torch")
    except ImportError as exc:
        raise ChildMissingExtraError(f"{GRAPH_NER_HINT} ({exc})", details=_load_details()) from exc

    if device.startswith("cuda") and not torch.cuda.is_available():
        raise ChildLoadError(
            f"GLiNER was asked to load on {device}, but torch in this child sees no card "
            f"(CUDA_VISIBLE_DEVICES={os.environ.get('CUDA_VISIBLE_DEVICES', '')!r})",
            details=_load_details(no_cuda=True),
        )

    try:
        model = gliner_mod.GLiNER.from_pretrained(model_name, local_files_only=True)
    except OSError as exc:
        if _is_cache_miss(exc):
            raise ChildNotCachedError(
                f"GLiNER model '{model_name}' not found in cache",
                model_name=model_name,
                details=_load_details(),
            ) from exc
        raise ChildLoadError(f"Failed to read GLiNER model '{model_name}': {exc}", details=_load_details()) from exc
    except Exception as exc:
        if _is_cache_miss(exc):
            raise ChildNotCachedError(
                f"GLiNER model '{model_name}' not found in cache",
                model_name=model_name,
                details=_load_details(),
            ) from exc
        if _is_oom_error(exc):
            raise ChildOomError(str(exc), details=_load_details()) from exc
        raise ChildLoadError(f"Failed to load GLiNER model '{model_name}': {exc}", details=_load_details()) from exc

    try:
        model = model.to(device)
    except Exception as exc:
        if _is_oom_error(exc):
            raise ChildOomError(str(exc), details=_load_details()) from exc
        raise ChildLoadError(f"Failed to move GLiNER model to {device}: {exc}", details=_load_details()) from exc

    _STATE.model = model
    _STATE.model_name = model_name
    _STATE.device = device
    load_s = max(0.0, time.monotonic() - started)
    _log_child(f"loaded {model_name} on {device} in {load_s:.1f} s (pid {os.getpid()})")
    return False, load_s


def _handle_load(params: Dict[str, Any]) -> Dict[str, Any]:
    already, load_s = _ensure_loaded(params)
    return {"loaded": True, "device": _STATE.device, "load_s": load_s, "already_loaded": already}


def _entities_of(raw: Any) -> List[Dict[str, Any]]:
    """The fields the backend reads, as plain JSON types (a score may be a numpy float)."""
    out: List[Dict[str, Any]] = []
    for ent in raw or []:
        if not isinstance(ent, dict):
            continue
        try:
            score = float(ent.get("score", 0.0))
        except (TypeError, ValueError):
            score = 0.0
        out.append({
            "text": str(ent.get("text", "")),
            "label": str(ent.get("label", "concept")),
            "score": score,
        })
    return out


def _handle_predict(params: Dict[str, Any]) -> Dict[str, Any]:
    """One text: loads first when this child has no model yet (a fresh or restarted child)."""
    already, load_s = _ensure_loaded(params)
    text = params.get("text")
    if not isinstance(text, str):
        raise ChildInvalidRequestError("GLiNER predict requires a string 'text'")
    labels = params.get("labels")
    if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
        raise ChildInvalidRequestError("GLiNER predict requires 'labels' as a list of strings")
    try:
        threshold = float(params.get("threshold", 0.5))
        max_len = int(params.get("max_len", 5000))
    except (TypeError, ValueError) as exc:
        raise ChildInvalidRequestError(f"GLiNER predict got a bad threshold or max_len: {exc}") from exc

    try:
        raw = _STATE.model.predict_entities(text[:max_len], labels, threshold=threshold)
    except Exception as exc:
        if _is_oom_error(exc):
            raise ChildOomError(str(exc), details={"stage": "predict"}) from exc
        raise ChildLoadError(f"GLiNER prediction failed: {exc}", details={"stage": "predict"}) from exc
    reply: Dict[str, Any] = {"entities": _entities_of(raw), "device": _STATE.device}
    if not already:
        reply["load_s"] = load_s
    return reply


def handle(op: str, params: Dict[str, Any], payload: bytes) -> Tuple[Dict[str, Any], bytes]:
    """Dispatch one framed request inside the GLiNER model_child worker."""
    del payload
    if op == "ping":
        return (
            {
                "pong": True,
                "loaded": _STATE.model is not None,
                "device": _STATE.device,
                "model": _STATE.model_name,
            },
            b"",
        )
    if op == "load":
        return (_handle_load(params), b"")
    if op == "predict":
        return (_handle_predict(params), b"")
    raise ChildInvalidRequestError(f"unknown op: {op!r}")
