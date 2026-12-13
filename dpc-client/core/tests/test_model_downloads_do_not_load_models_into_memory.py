"""ADR-055 S0.3: model downloads fetch files without loading weights into memory.

`LocalWhisperProvider.download_model_async` and
`ModelDownloadService.download_embedding_model` use `huggingface_hub.snapshot_download`
directly instead of instantiating `AutoModelForSpeechSeq2Seq`, `AutoProcessor`,
`SentenceTransformer`, or importing `torch`.
"""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import sys
import types

import pytest

from dpc_client_core.model_download_service import ModelDownloadService, VOICE_MEMORY_COMMAND
from dpc_client_core.providers import model_sizes
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider
from dpc_client_core.settings import Settings

# What a fake find_spec answers for a package that is there: a spec with an origin (a bare
# folder without __init__.py has none, and optional_extra_fetcher reads that as missing).
_FOUND_SPEC = types.SimpleNamespace(origin="installed")


class _FakeLocalApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


def _forbid_imports(monkeypatch, forbidden_roots):
    for mod in list(sys.modules):
        if any(mod == r or mod.startswith(r + ".") for r in forbidden_roots):
            monkeypatch.delitem(sys.modules, mod, raising=False)

    real_import = builtins.__import__
    attempts = []

    def guarded(name, globals=None, locals=None, fromlist=(), level=0):
        if any(name == r or name.startswith(r + ".") for r in forbidden_roots):
            attempts.append(name)
            raise AssertionError(f"Download must not import {name!r}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded)
    return attempts


def test_whisper_download_uses_snapshot_download_without_loading_model_or_torch(tmp_path, monkeypatch):
    _forbid_imports(monkeypatch, ("torch", "transformers"))
    monkeypatch.setattr(model_sizes, "hf_cache_path", lambda: str(tmp_path / "hf"))
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)

    calls = []

    def fake_snapshot_download(**kwargs):
        calls.append(kwargs)
        snap = tmp_path / "snap"
        snap.mkdir(exist_ok=True)
        (snap / "model.safetensors").write_bytes(b"weights")
        return str(snap)

    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

    p = LocalWhisperProvider("whisper1", {
        "type": "local_whisper",
        "model": "openai/whisper-large-v3-turbo",
        "device": "auto",
    })
    res = asyncio.run(p.download_model_async())

    assert res["success"] is True
    assert p.model_loaded is False
    assert p.pipeline is None
    assert len(calls) == 1
    assert calls[0]["repo_id"] == "openai/whisper-large-v3-turbo"
    assert calls[0]["local_files_only"] is False
    assert "pytorch_model*.bin" in calls[0]["ignore_patterns"]
    assert "model.fp32*.safetensors" in calls[0]["ignore_patterns"]
    assert "*.fp32-*.safetensors" in calls[0]["ignore_patterns"]


def test_whisper_download_falls_back_to_bin_when_no_safetensors_present(tmp_path, monkeypatch):
    monkeypatch.setattr(model_sizes, "hf_cache_path", lambda: str(tmp_path / "hf"))
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)

    calls = []
    snap = tmp_path / "snap"
    snap.mkdir(exist_ok=True)

    def fake_snapshot_download(**kwargs):
        calls.append(kwargs)
        if "pytorch_model*.bin" not in (kwargs.get("ignore_patterns") or []):
            (snap / "pytorch_model.bin").write_bytes(b"bin")
        return str(snap)

    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

    p = LocalWhisperProvider("whisper_custom", {
        "type": "local_whisper",
        "model": "openai/whisper-small",
        "device": "cpu",
    })
    res = asyncio.run(p.download_model_async())

    assert res["success"] is True
    assert len(calls) == 2
    assert "pytorch_model*.bin" not in calls[1]["ignore_patterns"]


def test_whisper_download_failure_returns_error_dict(tmp_path, monkeypatch):
    monkeypatch.setattr(model_sizes, "hf_cache_path", lambda: str(tmp_path / "hf"))
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)

    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **_kw: (_ for _ in ()).throw(OSError("network down")))

    p = LocalWhisperProvider("whisper1", {
        "type": "local_whisper",
        "model": "openai/whisper-large-v3-turbo",
        "device": "cpu",
    })
    res = asyncio.run(p.download_model_async())

    assert res["success"] is False
    assert "network down" in res["message"]
    assert p.model_loaded is False


def test_embedding_download_uses_snapshot_download_without_loading_model_or_torch(tmp_path, monkeypatch):
    _forbid_imports(monkeypatch, ("torch", "sentence_transformers"))
    monkeypatch.setattr("dpc_client_core.model_download_service.hf_cache_path", lambda: str(tmp_path / "hf"))
    monkeypatch.setattr("dpc_client_core.model_download_service.model_size_bytes", lambda _n: (1000, "measured"))
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)

    calls = []
    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.snapshot_download = lambda **kwargs: calls.append(kwargs) or str(tmp_path / "snap")
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    api = _FakeLocalApi()
    svc = ModelDownloadService(llm_manager=None, settings=Settings(tmp_path), local_api=api)
    res = asyncio.run(svc.download_embedding_model("BAAI/bge-m3"))

    assert res == {"status": "success", "model_name": "BAAI/bge-m3"}
    assert len(calls) == 1
    assert calls[0]["repo_id"] == "BAAI/bge-m3"
    assert calls[0]["local_files_only"] is False
    assert "onnx/*" in calls[0]["ignore_patterns"]
    event_names = [n for n, _ in api.events]
    assert event_names[0] == "model_download_started"
    assert event_names[-1] == "model_download_completed"


def test_embedding_download_emits_failed_when_voice_memory_package_missing(tmp_path, monkeypatch):
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec",
        lambda name, *a, **k: None if name == "sentence_transformers" else real_find_spec(name, *a, **k),
    )
    monkeypatch.setattr("dpc_client_core.model_download_service.hf_cache_path", lambda: str(tmp_path / "hf"))
    monkeypatch.setattr("dpc_client_core.model_download_service.model_size_bytes", lambda _n: (1000, "measured"))

    snapshot_called = []
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **kw: snapshot_called.append(kw))

    api = _FakeLocalApi()
    svc = ModelDownloadService(llm_manager=None, settings=Settings(tmp_path), local_api=api)
    res = asyncio.run(svc.download_embedding_model("BAAI/bge-m3"))

    assert res["status"] == "error"
    assert VOICE_MEMORY_COMMAND in res["error"]
    assert snapshot_called == []
    assert any(n == "model_download_failed" for n, _ in api.events)
