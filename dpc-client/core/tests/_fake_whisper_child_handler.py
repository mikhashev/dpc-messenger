"""Lightweight stdlib-only fake handler for Whisper `model_child` subprocess tests."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Tuple

from dpc_client_core.model_child.errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)

_STATE: Dict[str, Any] = {
    "loaded": False,
    "model_name": "",
    "device": None,
}


def _mode_for(audio_or_model: str) -> str:
    """Test behavior is signaled cleanly via marker prefix in model/audio path or env var."""
    text = str(audio_or_model or "")
    for prefix in (
        "MODE__not_cached",
        "MODE__missing_extra",
        "MODE__oom_load",
        "MODE__oom_transcribe",
        "MODE__load_failed",
        "MODE__crash_on_load",
        "MODE__crash_on_transcribe",
        "MODE__slow_sleep",
        "MODE__short_sleep",
        "MODE__word_fallback",
        "MODE__with_words",
    ):
        if prefix in text:
            return prefix.split("__", 1)[1]
    return os.environ.get("DPC_FAKE_WHISPER_MODE", "normal")


def handle(op: str, params: Dict[str, Any], payload: bytes) -> Tuple[Dict[str, Any], bytes]:
    del payload
    if op == "ping":
        return (
            {
                "pong": True,
                "pid": os.getpid(),
                "loaded": _STATE["loaded"],
                "device": _STATE["device"],
                "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
            },
            b"",
        )

    if op == "load":
        model_name = str(params.get("model_name") or "")
        mode = _mode_for(model_name)
        if mode == "crash_on_load":
            os._exit(42)
        if mode == "not_cached":
            raise ChildNotCachedError(
                f"Whisper model '{model_name}' not found in cache",
                model_name=model_name,
                details={"cache_path": str(params.get("cache_dir") or "")},
            )
        if mode == "missing_extra":
            raise ChildMissingExtraError("local Whisper transcription needs the voice-memory extra")
        if mode == "oom_load":
            raise ChildOomError("CUDA out of memory while loading")
        if mode == "load_failed":
            raise ChildLoadError("synthetic load failure")

        device = str(params.get("device") or "cpu")
        if device == "auto":
            device = "cpu"
        _STATE["loaded"] = True
        _STATE["model_name"] = model_name
        _STATE["device"] = device
        return (
            {
                "loaded": True,
                "device": device,
                "load_s": 0.05,
                "already_loaded": False,
                "fell_back_to_cpu": False,
                "pid": os.getpid(),
                "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
            },
            b"",
        )

    if op == "transcribe":
        if not _STATE["loaded"]:
            raise ChildLoadError("model not loaded")
        audio_path = str(params.get("audio_path") or "")
        mode = _mode_for(audio_path)
        if mode == "crash_on_transcribe":
            os._exit(43)
        if mode == "oom_transcribe":
            raise ChildOomError("CUDA out of memory", details={"duration_seconds": 42.0})
        if mode == "missing_extra":
            raise ChildMissingExtraError("librosa missing")
        if mode == "slow_sleep":
            marker = Path(audio_path)
            marker.write_text(f"{os.getpid()}|{os.environ.get('CUDA_VISIBLE_DEVICES', '')}", encoding="utf-8")
            time.sleep(30.0)
        if mode == "short_sleep":
            marker = Path(audio_path)
            marker.write_text(f"{os.getpid()}|{os.environ.get('CUDA_VISIBLE_DEVICES', '')}", encoding="utf-8")
            time.sleep(0.5)

        audio_s = float(params.get("audio_s") or 5.0)
        with_detail = bool(params.get("with_detail", False))
        ans: Dict[str, Any] = {
            "text": f"child[{os.getpid()}:{_STATE['device']}:{os.environ.get('CUDA_VISIBLE_DEVICES', '')}]:{Path(audio_path).name}",
            "language": str(params.get("language") or "en") if params.get("language") != "auto" else "en",
            "duration": audio_s,
            "provider": "local_whisper",
            "segments": [{"start": 0.0, "end": audio_s, "text": "hello child"}],
            "elapsed_s": 0.02,
        }
        if with_detail:
            if mode == "word_fallback":
                ans["words_unavailable"] = True
            else:
                ans["words"] = [{"word": "hello", "start": 0.0, "end": 0.5}]
                ans["segments"] = []
        sys.stderr.write(f"transcribed pid={os.getpid()} device={_STATE['device']}\n")
        sys.stderr.flush()
        return (ans, b"")

    raise ChildInvalidRequestError(f"unknown op: {op!r}")
