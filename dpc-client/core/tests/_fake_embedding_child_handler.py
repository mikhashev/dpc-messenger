"""Stdlib-only fake embedding handler for `model_child` subprocess tests (ADR-055 S4).

No model is loaded. A text's vector is deterministic: `DPC_FAKE_EMBED_DIM` float32 values (16 by
default), value 0 the text's length, value 1 the pid of the child that computed it, value 2 a device
code (1 cpu, 2 cuda, 3 mps), the rest from the text's SHA-256; so a test reads from a vector which
child computed it and on what. Behaviour is chosen by `DPC_FAKE_EMBED_MODE` (read when the child
starts), by `DPC_FAKE_EMBED_OOM_ABOVE` (a request of more texts answers out of memory) and by markers
in a text (`MODE__crash`, `MODE__slow`). `DPC_FAKE_EMBED_LOG`, when set, gets
one line per load and one per request (`embed <pid> <count> <first text prefix>`);
`DPC_FAKE_EMBED_LOAD_S` makes a load take that long, `DPC_FAKE_EMBED_SLOW_S` each `MODE__slow` text.
"""

from __future__ import annotations

import hashlib
import os
import struct
import time
from typing import Any, Dict, List, Tuple

from dpc_client_core.model_child.errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)

_STATE: Dict[str, Any] = {"model": "", "device": None}
_DEVICE_CODE = {"cpu": 1.0, "cuda": 2.0, "mps": 3.0}


def _note(line: str) -> None:
    path = os.environ.get("DPC_FAKE_EMBED_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _dim() -> int:
    return int(os.environ.get("DPC_FAKE_EMBED_DIM", "16") or 16)


def _load(params: Dict[str, Any]) -> bool:
    model = str(params.get("model_name") or "")
    requested = str(params.get("device") or "cpu")
    device = "cpu" if requested == "auto" else requested
    if _STATE["device"] is not None:
        if (_STATE["model"], _STATE["requested"]) == (model, requested):
            return True
        raise ChildInvalidRequestError(f"this child already holds {_STATE['model']} on {_STATE['device']}")
    mode = os.environ.get("DPC_FAKE_EMBED_MODE", "normal")
    stage = {"stage": "load"}
    if mode == "not_cached":
        raise ChildNotCachedError(f"embedding model '{model}' not found in cache", model_name=model, details=stage)
    if mode == "missing_extra":
        raise ChildMissingExtraError("memory search needs the voice-memory extra", details=stage)
    if mode == "oom_load":
        raise ChildOomError("out of memory while loading", details=stage)
    if mode == "load_failed":
        raise ChildLoadError("synthetic load failure", details=stage)
    if mode == "no_cuda" and device == "cuda":
        raise ChildLoadError("torch in this child sees no card", details={"stage": "load", "no_cuda": True})
    load_s = float(os.environ.get("DPC_FAKE_EMBED_LOAD_S", "0") or 0)
    if load_s > 0:
        time.sleep(load_s)
    _STATE["model"], _STATE["device"], _STATE["requested"] = model, device, requested
    _note(f"load {os.getpid()} {device} {os.environ.get('CUDA_VISIBLE_DEVICES', '')}")
    return False


def _vector(text: str, device: str, dim: int) -> List[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values = [float(len(text)), float(os.getpid()), _DEVICE_CODE.get(device, 0.0)]
    values += [b / 255.0 for b in digest]
    while len(values) < dim:
        values += [b / 255.0 for b in digest]
    return values[:dim]


def handle(op: str, params: Dict[str, Any], payload: bytes) -> Tuple[Dict[str, Any], bytes]:
    del payload
    if op == "ping":
        return ({
            "pong": True,
            "pid": os.getpid(),
            "device": _STATE["device"],
            "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        }, b"")
    if op == "load":
        already = _load(params)
        return ({"loaded": True, "device": _STATE["device"], "dim": _dim(), "load_s": 0.01,
                 "already_loaded": already}, b"")
    if op == "embed":
        _load(params)
        texts = params.get("texts")
        if not isinstance(texts, list) or not texts:
            raise ChildInvalidRequestError("embed requires 'texts'")
        device = _STATE["device"]
        mode = os.environ.get("DPC_FAKE_EMBED_MODE", "normal")
        _note(f"embed {os.getpid()} {len(texts)} {texts[0][:12]!r} {max(len(t) for t in texts)}")
        if any("MODE__crash" in t for t in texts) or (device == "cuda" and mode == "crash_on_card"):
            os._exit(43)
        slow = sum("MODE__slow" in t for t in texts)
        if slow:
            # Per text, as a model's time grows with the batch.
            time.sleep(slow * float(os.environ.get("DPC_FAKE_EMBED_SLOW_S", "0.4")))
        oom_above = int(os.environ.get("DPC_FAKE_EMBED_OOM_ABOVE", "0") or 0)
        if mode == "oom_encode" or (oom_above and len(texts) > oom_above):
            raise ChildOomError("CUDA out of memory (synthetic)", details={"stage": "encode", "count": len(texts)})
        dim = _dim()
        answered_dim = dim + 1 if mode == "wrong_dim" else dim
        rows = [_vector(t, device, answered_dim) for t in texts]
        count = len(rows) - 1 if mode == "short_count" else len(rows)
        raw = b"".join(struct.pack(f"<{answered_dim}f", *row) for row in rows)
        if mode == "short_bytes":
            raw = raw[:-4]
        return ({"count": count, "dim": answered_dim, "dtype": "float32", "device": device}, raw)
    raise ChildInvalidRequestError(f"unknown op: {op!r}")
