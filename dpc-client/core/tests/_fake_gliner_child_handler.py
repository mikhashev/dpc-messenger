"""Stdlib-only fake GLiNER handler for `model_child` subprocess tests (ADR-055 S3).

No model is loaded. Behaviour is chosen by `DPC_FAKE_GLINER_MODE` (read at load, inherited when
the child starts) and by markers in a text (`MODE__crash`, `MODE__slow`, `MODE__fail`). Each answer
names the device and pid that computed it in the entity text, `Ada@<device>@<pid>`, so a test reads
from the results which child ran each text. `DPC_FAKE_GLINER_LOG`, when set, gets one line per load
(and one per text with its length when `DPC_FAKE_GLINER_NOTE_TEXT` is set); `DPC_FAKE_GLINER_LOAD_S`
makes a load take that long.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Tuple

from dpc_client_core.model_child.errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)

_STATE: Dict[str, Any] = {"model": "", "device": None}


def _note(line: str) -> None:
    path = os.environ.get("DPC_FAKE_GLINER_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _load(params: Dict[str, Any]) -> bool:
    model = str(params.get("model_name") or "")
    device = str(params.get("device") or "cpu")
    if _STATE["device"] is not None:
        if (_STATE["model"], _STATE["device"]) == (model, device):
            return True
        raise ChildInvalidRequestError(f"this child already holds {_STATE['model']} on {_STATE['device']}")
    mode = os.environ.get("DPC_FAKE_GLINER_MODE", "normal")
    stage = {"stage": "load"}
    if mode == "not_cached":
        raise ChildNotCachedError(f"GLiNER model '{model}' not found in cache", model_name=model, details=stage)
    if mode == "missing_extra":
        raise ChildMissingExtraError("GLiNER entity extraction needs the graph-ner extra", details=stage)
    if mode == "oom_load":
        raise ChildOomError("out of memory while loading", details=stage)
    if mode == "load_failed":
        raise ChildLoadError("synthetic load failure", details=stage)
    if mode == "no_cuda" and device == "cuda":
        raise ChildLoadError("torch in this child sees no card", details={"stage": "load", "no_cuda": True})
    load_s = float(os.environ.get("DPC_FAKE_GLINER_LOAD_S", "0") or 0)
    if load_s > 0:
        time.sleep(load_s)
    _STATE["model"], _STATE["device"] = model, device
    _note(f"load {os.getpid()} {device} {os.environ.get('CUDA_VISIBLE_DEVICES', '')}")
    return False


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
        return ({"loaded": True, "device": _STATE["device"], "load_s": 0.01, "already_loaded": already}, b"")
    if op == "predict":
        _load(params)
        text = str(params.get("text") or "")
        device = _STATE["device"]
        if os.environ.get("DPC_FAKE_GLINER_NOTE_TEXT"):
            _note(f"text {len(text)}")
        if "MODE__crash" in text or (device == "cuda" and os.environ.get("DPC_FAKE_GLINER_MODE") == "crash_on_card"):
            os._exit(41)
        if "MODE__slow" in text:
            time.sleep(float(os.environ.get("DPC_FAKE_GLINER_SLOW_S", "0.4")))
        if "MODE__fail" in text:
            raise ChildLoadError("synthetic prediction failure", details={"stage": "predict"})
        return ({
            "entities": [
                {"text": f"Ada@{device}@{os.getpid()}", "label": "person", "score": 0.9},
                {"text": "x", "label": "concept", "score": 0.6},
            ],
            "device": device,
        }, b"")
    raise ChildInvalidRequestError(f"unknown op: {op!r}")
