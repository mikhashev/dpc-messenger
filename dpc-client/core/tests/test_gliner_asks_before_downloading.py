"""ADR-055 S0.4: GLiNER asks before downloading, using the same consent flow
as Whisper and bge-m3.

1. `_get_gliner_model` passes `local_files_only=True` and raises
   `ModelNotCachedError` on cache miss without network retry. Unrelated
   `OSError` values are re-raised untouched.
2. `model_sizes.is_model_cached("urchade/gliner_multi-v2.1")` recognizes
   `gliner_config.json` (GLiNER repos do not ship `config.json`), and
   `model_size_bytes` / `model_size_measured_on` return the dated row.
3. `ModelDownloadService` knows GLiNER in `_KNOWN_CONSENT_MODELS`, checks the
   `graph-ner` extra before offering download, downloads files + backbone
   tokenizer via `snapshot_download` without importing `gliner` or `torch`,
   and rebuilds consent payloads on `reset_decline`.
4. `sleep_pipeline.run_sleep` catches `ModelNotCachedError` from GLiNER,
   emits `model_download_required` via `model_download_service`, and completes
   cleanly without aborting sleep.
"""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import json
import sys
import types

import pytest

from dpc_client_core.dpc_agent import knowledge_graph as kg
from dpc_client_core.dpc_agent import sleep_pipeline
from dpc_client_core.model_download_service import GRAPH_NER_COMMAND, ModelDownloadService
from dpc_client_core.providers import model_sizes
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.settings import Settings

# What a fake find_spec answers for a package that is there: a spec with an origin (a bare
# folder without __init__.py has none, and optional_extra_fetcher reads that as missing).
_FOUND_SPEC = types.SimpleNamespace(origin="installed")


class _FakeLocalApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


@pytest.fixture(autouse=True)
def _restore_gliner():
    saved = (kg._GLINER_MODEL, kg._GLINER_DEVICE, kg._GLINER_GATED, kg._GLINER_CARD)
    try:
        yield
    finally:
        kg._GLINER_MODEL, kg._GLINER_DEVICE, kg._GLINER_GATED, kg._GLINER_CARD = saved


def _service(tmp_path):
    return ModelDownloadService(
        llm_manager=None, settings=Settings(tmp_path), local_api=_FakeLocalApi()
    )


def test_gliner_size_row_and_cache_detection(monkeypatch):
    size, source = model_sizes.model_size_bytes(kg.GLINER_MODEL_NAME)
    assert size == 1_160_142_534
    assert source == "measured"
    assert model_sizes.model_size_measured_on(kg.GLINER_MODEL_NAME) == "2026-12-04"

    import huggingface_hub
    # Config alone without weights (or _CACHED_NO_EXIST sentinel) is not cached.
    monkeypatch.setattr(
        huggingface_hub,
        "try_to_load_from_cache",
        lambda name, fname: (
            "/cached/gliner_config.json" if fname == "gliner_config.json"
            else huggingface_hub._CACHED_NO_EXIST
        ),
    )
    assert model_sizes.is_model_cached(kg.GLINER_MODEL_NAME) is False

    # Config + weights means cached.
    monkeypatch.setattr(
        huggingface_hub,
        "try_to_load_from_cache",
        lambda name, fname: (
            f"/cached/{fname}" if fname in ("gliner_config.json", "model.safetensors") else None
        ),
    )
    assert model_sizes.is_model_cached(kg.GLINER_MODEL_NAME) is True


def test_partial_gliner_weights_missing_raises_model_not_cached(monkeypatch):
    class _FakeGLiNER:
        @staticmethod
        def from_pretrained(name, **kwargs):
            raise FileNotFoundError("No model file found in /tmp/snap")

    fake_gliner = types.ModuleType("gliner")
    fake_gliner.GLiNER = _FakeGLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner)
    kg._GLINER_MODEL = None

    with pytest.raises(ModelNotCachedError) as exc_info:
        kg._get_gliner_model("cpu")
    assert exc_info.value.model_name == kg.GLINER_MODEL_NAME


def test_cache_miss_raises_model_not_cached_and_never_retries(monkeypatch):
    calls = []

    class _FakeGLiNER:
        @staticmethod
        def from_pretrained(name, **kwargs):
            calls.append(kwargs)
            if kwargs.get("local_files_only"):
                raise OSError("Cannot find the requested files in local cache; local_files_only=True")
            raise AssertionError("must never retry without local_files_only")

    fake_gliner = types.ModuleType("gliner")
    fake_gliner.GLiNER = _FakeGLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner)
    kg._GLINER_MODEL = None

    with pytest.raises(ModelNotCachedError) as exc_info:
        kg._get_gliner_model("cpu")

    assert exc_info.value.model_name == kg.GLINER_MODEL_NAME
    assert len(calls) == 1
    assert calls[0]["local_files_only"] is True
    assert kg._GLINER_MODEL is None


def test_unrelated_oserror_is_not_mistaken_for_cache_miss(monkeypatch):
    class _FakeGLiNER:
        @staticmethod
        def from_pretrained(name, **kwargs):
            raise OSError("disk is full")

    fake_gliner = types.ModuleType("gliner")
    fake_gliner.GLiNER = _FakeGLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner)
    kg._GLINER_MODEL = None

    with pytest.raises(OSError, match="disk is full"):
        kg._get_gliner_model("cpu")


def test_gliner_consent_flow_decline_and_reset_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)
    svc = _service(tmp_path)

    asked = asyncio.run(svc.maybe_emit_required(
        kg.GLINER_MODEL_NAME,
        purpose="NER",
        consequence_if_declined="skipped",
    ))
    assert asked is True
    payload = svc.local_api.events[0][1]
    assert payload["size_bytes"] == 1_160_142_534
    assert payload["size_source"] == "measured"

    # Decline with remember persists and reset_decline on a fresh service re-emits from registry.
    svc.decline(kg.GLINER_MODEL_NAME, remember=True)
    fresh = _service(tmp_path)
    monkeypatch.setattr("dpc_client_core.model_download_service.is_model_cached", lambda _n: False)
    re_asked = asyncio.run(fresh.reset_decline(kg.GLINER_MODEL_NAME))
    assert re_asked is True
    assert fresh.local_api.events[0][0] == "model_download_required"
    assert fresh.local_api.events[0][1]["purpose"]


def test_consent_not_offered_for_gliner_without_graph_ner_extra(tmp_path, monkeypatch):
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec",
        lambda name, *a, **k: None if name == "gliner" else real_find_spec(name, *a, **k),
    )
    svc = _service(tmp_path)
    offered = asyncio.run(svc.maybe_emit_required(
        kg.GLINER_MODEL_NAME, purpose="NER", consequence_if_declined="skipped",
    ))
    assert offered is False
    assert [n for n, _ in svc.local_api.events] == ["model_download_failed"]
    assert GRAPH_NER_COMMAND in svc.local_api.events[0][1]["error"]


def test_download_model_fetches_gliner_and_backbone_without_loading_weights(tmp_path, monkeypatch):
    for mod in list(sys.modules):
        if mod in ("gliner", "torch") or mod.startswith(("gliner.", "torch.")):
            monkeypatch.delitem(sys.modules, mod, raising=False)

    real_import = builtins.__import__

    def guarded(name, globals=None, locals=None, fromlist=(), level=0):
        if name in ("gliner", "torch") or name.startswith(("gliner.", "torch.")):
            raise AssertionError(f"GLiNER download must not import {name!r}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)
    monkeypatch.setattr("dpc_client_core.model_download_service.hf_cache_path", lambda: str(tmp_path / "hf"))
    monkeypatch.setattr("dpc_client_core.model_download_service.model_size_bytes", lambda _n: (1000, "measured"))

    gliner_dir = tmp_path / "gliner_snap"
    gliner_dir.mkdir()
    (gliner_dir / "model.safetensors").write_bytes(b"weights")
    (gliner_dir / "gliner_config.json").write_text(
        json.dumps({"model_name": "microsoft/mdeberta-v3-base"}), encoding="utf-8"
    )
    backbone_dir = tmp_path / "backbone_snap"
    backbone_dir.mkdir()

    calls = []
    fake_hf = types.ModuleType("huggingface_hub")

    def fake_snapshot(repo_id, **kwargs):
        calls.append((repo_id, kwargs))
        return str(gliner_dir if repo_id == kg.GLINER_MODEL_NAME else backbone_dir)

    fake_hf.snapshot_download = fake_snapshot
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    svc = _service(tmp_path)
    res = asyncio.run(svc.download_model(kg.GLINER_MODEL_NAME))

    assert res == {"status": "success", "model_name": kg.GLINER_MODEL_NAME}
    assert [repo for repo, _ in calls] == [kg.GLINER_MODEL_NAME, "microsoft/mdeberta-v3-base"]
    assert "pytorch_model.bin" in calls[0][1]["ignore_patterns"]
    assert "tokenizer*" in calls[1][1]["allow_patterns"]
    names = [n for n, _ in svc.local_api.events]
    assert names[0] == "model_download_started" and names[-1] == "model_download_completed"


def test_sleep_pipeline_emits_download_required_and_completes_when_gliner_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)
    home_dir = tmp_path / "home"
    (home_dir / "agents" / "agent_sleep" / "knowledge").mkdir(parents=True)
    monkeypatch.setenv("DPC_HOME", str(home_dir))

    conv_dir = tmp_path / "conversations" / "agent_sleep"
    archive_dir = conv_dir / "archive"
    archive_dir.mkdir(parents=True)
    archive_file = "2026-12-04_001_reset_session.json"
    (archive_dir / archive_file).write_text(json.dumps({"messages": []}), encoding="utf-8")

    monkeypatch.setattr(
        sleep_pipeline, "_find_archive_digests",
        lambda _d: [{"archive_file": archive_file, "date": "2026-12-04T00:00:00Z"}],
    )
    monkeypatch.setattr(sleep_pipeline, "_compute_archive_hash", lambda _dg, _cd: "hash1")

    async def _fake_analyze(digest, *_a, **_kw):
        return {"summary": "Discussed Alice and DPC architecture.", "archive_file": digest["archive_file"]}

    monkeypatch.setattr(sleep_pipeline, "_analyze_single_session", _fake_analyze)

    class _FakeLLM:
        default_provider = "cloud"
        providers = {"cloud": types.SimpleNamespace(model="gpt-5")}

        @staticmethod
        def alias_context_window(_alias):
            return 128000

        @staticmethod
        def count_tokens(text, _model=None):
            return max(1, len(text) // 4)

        async def query(self, _prompt, **_kwargs):
            return json.dumps({
                "morning_brief": {"headline": "ok"},
                "sleep_findings": {"observations": []},
            })

    def _raise_missing(self, _texts):
        raise ModelNotCachedError(kg.GLINER_MODEL_NAME, str(tmp_path / "hf"))

    monkeypatch.setattr(kg.KnowledgeGraph, "extract_entities_gliner", _raise_missing)
    svc = _service(home_dir)

    result = asyncio.run(sleep_pipeline.run_sleep(
        conv_dir, _FakeLLM(), agent_id="agent_sleep", model_download_service=svc,
    ))

    assert result["status"] == "completed"
    assert result.get("entities_skipped") == "model_not_cached"
    required = [p for n, p in svc.local_api.events if n == "model_download_required"]
    assert len(required) == 1
    assert required[0]["model_name"] == kg.GLINER_MODEL_NAME


def test_sleep_pipeline_records_entities_skipped_and_warns_on_unexpected_gliner_error(
    tmp_path, monkeypatch, caplog
):
    import logging

    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: _FOUND_SPEC)
    home_dir = tmp_path / "home"
    (home_dir / "agents" / "agent_sleep" / "knowledge").mkdir(parents=True)
    monkeypatch.setenv("DPC_HOME", str(home_dir))

    conv_dir = tmp_path / "conversations" / "agent_sleep"
    archive_dir = conv_dir / "archive"
    archive_dir.mkdir(parents=True)
    archive_file = "2026-12-04_001_reset_session.json"
    (archive_dir / archive_file).write_text(json.dumps({"messages": []}), encoding="utf-8")

    monkeypatch.setattr(
        sleep_pipeline, "_find_archive_digests",
        lambda _d: [{"archive_file": archive_file, "date": "2026-12-04T00:00:00Z"}],
    )
    monkeypatch.setattr(sleep_pipeline, "_compute_archive_hash", lambda _dg, _cd: "hash1")

    async def _fake_analyze(digest, *_a, **_kw):
        return {"summary": "Discussed Alice and DPC architecture.", "archive_file": digest["archive_file"]}

    monkeypatch.setattr(sleep_pipeline, "_analyze_single_session", _fake_analyze)

    class _FakeLLM:
        default_provider = "cloud"
        providers = {"cloud": types.SimpleNamespace(model="gpt-5")}

        @staticmethod
        def alias_context_window(_alias):
            return 128000

        @staticmethod
        def count_tokens(text, _model=None):
            return max(1, len(text) // 4)

        async def query(self, _prompt, **_kwargs):
            return json.dumps({
                "morning_brief": {"headline": "ok"},
                "sleep_findings": {"observations": []},
            })

    def _boom(self, _texts):
        raise RuntimeError("broken weights")

    monkeypatch.setattr(kg.KnowledgeGraph, "extract_entities_gliner", _boom)

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(sleep_pipeline.run_sleep(
            conv_dir, _FakeLLM(), agent_id="agent_sleep",
        ))

    assert result["status"] == "completed"
    assert result.get("entities_skipped", "").startswith("error: RuntimeError: broken weights")
    assert any("GLiNER entity extraction skipped" in r.getMessage() for r in caplog.records)
