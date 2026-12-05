"""ADR-055 S2: LocalWhisperProvider runs Whisper in a supervised model_child process."""

from __future__ import annotations

import asyncio
import configparser
import inspect
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from dpc_client_core import process_registry, resource_snapshot
from dpc_client_core.managers import card_lease
from dpc_client_core.model_child import whisper_handler
from dpc_client_core.model_child.errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)
from dpc_client_core.providers import whisper_provider
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.providers.whisper_provider import (
    MODEL_CHILD_DEFAULT_IDLE_UNLOAD_S,
    LocalWhisperProvider,
    TwinDidNotLoad,
    loaded_whisper_models,
)
from dpc_client_core.service import CoreService
from dpc_client_core.settings import _SEEDED_KEYS, Settings

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_ROOT = Path(__file__).resolve().parents[1]
HANDLER_SPEC = "tests._fake_whisper_child_handler:handle"


def _pid_exists(pid: int) -> bool:
    import psutil

    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _make_provider(
    tmp_path: Path,
    alias: str = "turbo",
    *,
    device: str = "cpu",
    model: str = "openai/whisper-large-v3-turbo",
    idle_unload_s: float = 0.0,
    **extra: Any,
) -> LocalWhisperProvider:
    cfg: Dict[str, Any] = {
        "type": "local_whisper",
        "device": device,
        "model": model,
        "idle_unload_s": idle_unload_s,
        "model_child": True,
        "_child_handler": HANDLER_SPEC,
        "_child_log_dir": tmp_path / "logs",
        "_child_stop_grace_s": 0.5,
    }
    cfg.update(extra)
    return LocalWhisperProvider(alias, cfg)


@pytest.fixture(autouse=True)
def _reset_whisper_handler_state():
    whisper_handler._STATE = whisper_handler._WhisperState()
    yield
    whisper_handler._STATE = whisper_handler._WhisperState()


class TestIsolationAndConfiguration:
    def test_whisper_handler_imports_only_stdlib_in_fresh_process(self):
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{CORE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(CORE_ROOT)
        code = (
            "import json, sys; "
            "from dpc_client_core.model_child import whisper_handler; "
            "bad = [m for m in ('torch', 'transformers', 'librosa', 'mlx_whisper', "
            "'dpc_client_core.providers', 'dpc_client_core.dpc_agent', "
            "'dpc_client_core.settings', 'dpc_client_core.service') if m in sys.modules]; "
            "print(json.dumps(bad))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=True,
        )
        assert proc.stdout.strip() == "[]"

    def test_background_models_defaults_seed_and_docs_match(self, tmp_path):
        assert _SEEDED_KEYS[("background_models", "model_child")][0] == "true"
        assert _SEEDED_KEYS[("background_models", "whisper_idle_s")][0] == "30"

        s_fresh = Settings(tmp_path / "fresh")
        assert s_fresh.get_background_models_model_child() is True
        assert s_fresh.get_background_models_whisper_idle_s() == 30.0

        parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
        parser.read(tmp_path / "fresh" / "config.ini", encoding="utf-8")
        assert parser["background_models"]["model_child"] == "true"
        assert parser["background_models"]["whisper_idle_s"] == "30"

        old_dir = tmp_path / "old"
        old_dir.mkdir()
        (old_dir / "config.ini").write_text("[hub]\nurl = http://localhost:8000\n", encoding="utf-8")
        s_old = Settings(old_dir)
        assert s_old.get_background_models_model_child() is True
        assert s_old.get_background_models_whisper_idle_s() == 30.0
        s_old.set("background_models", "model_child", "false")
        s_old.set("background_models", "whisper_idle_s", "0")
        assert s_old.get_background_models_model_child() is False
        assert s_old.get_background_models_whisper_idle_s() == 0.0

        sys.path.insert(0, str(REPO_ROOT / "tools"))
        try:
            import config_reference

            monkeypatch_argv = list(sys.argv)
            try:
                sys.argv = ["config_reference.py", "--check"]
                assert config_reference.main() == 0
            finally:
                sys.argv = monkeypatch_argv
        finally:
            sys.path.pop(0)

    def test_core_service_init_registers_model_child_sources(self):
        source = inspect.getsource(CoreService.__init__)
        reg = source.index("set_model_child_source(self.settings.get_background_models_model_child)")
        idle = source.index("set_whisper_child_idle_source(self.settings.get_background_models_whisper_idle_s)")
        inject = source.index("self._inject_service_into_providers()")
        assert source.index("self.settings = Settings(") < reg < inject
        assert source.index("self.settings = Settings(") < idle < inject

    def test_model_child_idle_default_is_30s(self, monkeypatch):
        assert MODEL_CHILD_DEFAULT_IDLE_UNLOAD_S == 30.0
        p = LocalWhisperProvider("w", {"type": "local_whisper", "device": "cpu", "model_child": True})
        assert p._idle_unload_s() == 30.0
        monkeypatch.setattr(whisper_provider, "_whisper_child_idle_source", lambda: 17.5)
        assert p._idle_unload_s() == 17.5


def _worker_pid_from_text(text: str) -> int:
    # text looks like "child[<worker_pid>:<device>:<cuda_env>]:<filename>"
    return int(text.split("[", 1)[1].split(":", 1)[0])


class TestChildLifecycleAndLease:
    @pytest.mark.asyncio
    async def test_lazy_start_warm_reuse_idle_exit_and_respawn(self, tmp_path, monkeypatch):
        events: List[tuple] = []
        monkeypatch.setattr(
            whisper_provider,
            "_unloaded_listener",
            lambda alias, model, reason: events.append((alias, model, reason)),
        )
        p = _make_provider(tmp_path, idle_unload_s=0.25)
        try:
            assert p._child is None
            assert not p.is_model_loaded()

            r1 = await p.transcribe(str(tmp_path / "one.wav"), audio_s=4.0, with_detail=True)
            assert "words" in r1
            pid1 = p._child.pid
            wpid1 = _worker_pid_from_text(r1["text"])
            assert pid1 is not None and _pid_exists(pid1)
            assert p.is_model_loaded()

            r2 = await p.transcribe(str(tmp_path / "two.wav"), audio_s=4.0)
            assert p._child.pid == pid1
            assert _worker_pid_from_text(r2["text"]) == wpid1

            # Wait for 0.25s idle exit to fire cleanly, terminate child, and notify listener.
            for _ in range(100):
                if (
                    not p.is_model_loaded()
                    and not _pid_exists(pid1)
                    and any(e[0] == "turbo" and e[2] == "idle" for e in events)
                ):
                    break
                await asyncio.sleep(0.05)

            assert not p.is_model_loaded()
            assert not _pid_exists(pid1)
            assert any(e[0] == "turbo" and e[2] == "idle" for e in events)

            reg_entries = [e for e in process_registry.get_registry().entries() if e.pid == pid1]
            assert any(e.stop_kind == "idle_unload" for e in reg_entries)

            r3 = await p.transcribe(str(tmp_path / "three.wav"), audio_s=4.0)
            pid2 = p._child.pid
            wpid2 = _worker_pid_from_text(r3["text"])
            assert pid2 is not None and pid2 != pid1
            assert wpid2 != wpid1
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_gpu_child_takes_card_lease_and_yield_stops_child(self, tmp_path):
        p = _make_provider(tmp_path, device="cuda", idle_unload_s=60.0)
        try:
            await p.transcribe(str(tmp_path / "gpu.wav"), audio_s=5.0)
            pid = p._child.pid
            assert pid is not None and _pid_exists(pid)
            lease = p._card_lease
            assert lease is not None and lease.granted

            outcome = await p.yield_card("another job")
            assert outcome == "let_go"
            assert not p.is_model_loaded()
            assert not _pid_exists(pid)
            assert not lease.granted

            reg_entries = [e for e in process_registry.get_registry().entries() if e.pid == pid]
            assert any(e.stop_kind == "swap" for e in reg_entries)
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_unexpected_child_death_releases_card_lease(self, tmp_path):
        p = _make_provider(tmp_path, device="cuda", idle_unload_s=60.0)
        try:
            await p.transcribe(str(tmp_path / "warm.wav"), audio_s=3.0)
            assert p._card_lease is not None and p._card_lease.granted

            with pytest.raises(RuntimeError, match="died"):
                await p.transcribe(str(tmp_path / "MODE:crash_on_transcribe.wav"), audio_s=3.0)

            assert not p.is_model_loaded()
            assert not p._card_lease.granted
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_cancel_transcribe_kills_child_and_releases_lease(self, tmp_path):
        p = _make_provider(tmp_path, device="cuda", idle_unload_s=60.0)
        marker = tmp_path / "MODE:slow_sleep.wav"
        try:
            task = asyncio.create_task(p.transcribe(str(marker), audio_s=5.0))
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(0.05)
            assert marker.exists(), "child never entered transcribe"
            sup_pid = p._child.pid
            pid = int(marker.read_text(encoding="utf-8").split("|", 1)[0])
            assert _pid_exists(pid)

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert not _pid_exists(pid)
            assert not p.is_model_loaded()
            assert p._card_lease is not None and not p._card_lease.granted
            reg_entries = [e for e in process_registry.get_registry().entries() if e.pid == sup_pid]
            assert any(e.stop_kind == "cancelled" for e in reg_entries)
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_cpu_twin_hides_cuda_and_exits_at_shutdown(self, tmp_path, monkeypatch):
        from tests._whisper_lease_helpers import host_ram

        host_ram(monkeypatch, 16000.0)
        p = _make_provider(tmp_path, device="cuda", idle_unload_s=60.0)
        try:
            twin = p._the_cpu_twin()
            assert twin._use_model_child() is True
            # No cpu_idle_unload_s override -> twin follows ADR-055 30s default.
            assert twin._idle_unload_s() == 30.0

            res = await twin.transcribe(str(tmp_path / "twin.wav"), audio_s=2.0)
            twin_pid = twin._child.pid
            assert twin_pid is not None and _pid_exists(twin_pid)
            assert res["text"].endswith(":twin.wav") and ":cpu:-1]:" in res["text"]
            assert twin._card_lease is None

            await p.shutdown_unload()
            assert not _pid_exists(twin_pid)
            assert not twin.is_model_loaded()
        finally:
            await p.shutdown_unload()


class TestErrorsReloadAndObservability:
    @pytest.mark.asyncio
    async def test_closed_error_mapping_and_circuit_breaker(self, tmp_path):
        # 1. Not cached -> ModelNotCachedError
        p_nc = _make_provider(tmp_path, model="MODE:not_cached/whisper")
        try:
            with pytest.raises(ModelNotCachedError):
                await p_nc.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
        finally:
            await p_nc.shutdown_unload()

        # 2. Missing extra -> ImportError
        p_ex = _make_provider(tmp_path, model="MODE:missing_extra/whisper")
        try:
            with pytest.raises(ImportError, match="voice-memory"):
                await p_ex.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
        finally:
            await p_ex.shutdown_unload()

        # 3. OOM during transcribe -> GPU VRAM guidance RuntimeError
        p_oom = _make_provider(tmp_path, model="openai/whisper-large-v3-turbo")
        try:
            with pytest.raises(RuntimeError, match="GPU VRAM"):
                await p_oom.transcribe(str(tmp_path / "MODE:oom_transcribe.wav"), audio_s=42.0)
        finally:
            await p_oom.shutdown_unload()

        # 4. CPU twin load failure -> TwinDidNotLoad
        p_gpu = _make_provider(tmp_path, device="cuda", model="MODE:load_failed/whisper")
        try:
            twin = p_gpu._the_cpu_twin()
            with pytest.raises(TwinDidNotLoad):
                await twin.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
        finally:
            await p_gpu.shutdown_unload()

        # 5. Repeated crashes open circuit breaker and notify listener
        notices: List[tuple] = []
        orig_cb = whisper_provider._circuit_open_listener
        whisper_provider.set_circuit_open_listener(
            lambda name, count, cd, tail: notices.append((name, count, cd))
        )
        p_crash = _make_provider(
            tmp_path,
            model="MODE:crash_on_load/whisper",
            _child_max_deaths=3,
            _child_death_window_s=60.0,
            _child_circuit_cooldown_s=60.0,
        )
        try:
            for _ in range(3):
                with pytest.raises(RuntimeError):
                    await p_crash.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
            assert len(notices) == 1
            assert notices[0][1] == 3
            with pytest.raises(RuntimeError, match="paused"):
                await p_crash.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
        finally:
            whisper_provider.set_circuit_open_listener(orig_cb)
            await p_crash.shutdown_unload()

    @pytest.mark.asyncio
    async def test_hand_over_keeps_child_when_unchanged_and_swaps_when_changed(self, tmp_path):
        old = _make_provider(tmp_path, alias="w", model="m1", idle_unload_s=0.0)
        same = _make_provider(tmp_path, alias="w", model="m1", idle_unload_s=0.0)
        changed = _make_provider(tmp_path, alias="w", model="m2", idle_unload_s=0.0)
        try:
            await old.transcribe(str(tmp_path / "one.wav"), audio_s=2.0)
            pid = old._child.pid
            assert pid is not None and _pid_exists(pid)

            old.hand_over_to(same)
            assert same.is_model_loaded()
            assert same._child is not None and same._child.pid == pid
            assert old._child is None

            await same.transcribe(str(tmp_path / "two.wav"), audio_s=2.0)
            assert same._child.pid == pid

            same.hand_over_to(changed)
            assert not changed.is_model_loaded()
            assert changed._child is None
            for _ in range(100):
                if not _pid_exists(pid):
                    break
                await asyncio.sleep(0.05)
            assert not _pid_exists(pid)
        finally:
            await old.shutdown_unload()
            await same.shutdown_unload()
            await changed.shutdown_unload()

    @pytest.mark.asyncio
    async def test_loaded_whisper_models_and_resource_snapshot_list_child_once(self, tmp_path):
        p = _make_provider(tmp_path, alias="dictate", idle_unload_s=60.0)
        try:
            await p.transcribe(str(tmp_path / "snap.wav"), audio_s=2.0)
            pid = p._child.pid
            assert pid is not None

            snap = loaded_whisper_models()
            assert len(snap) == 1
            assert snap[0]["name"] == "dictate"
            assert snap[0]["in_process"] is False
            assert snap[0]["pid"] == pid

            dpc_procs = [
                {
                    "pid": pid,
                    "name": "model_child",
                    "kind": "subsystem",
                    "rss_mb": 420.5,
                    "commit_mb": 512.0,
                    "vram_mib": None,
                    "cpu_percent": 0.0,
                }
            ]
            combined = resource_snapshot.read_loaded_models(dpc_procs)
            whisper_rows = [m for m in combined if m.get("pid") == pid]
            assert len(whisper_rows) == 1
            assert whisper_rows[0]["name"] == "dictate"
            assert whisper_rows[0]["ram_mb"] == 420.5
        finally:
            await p.shutdown_unload()

    def test_speed_figures_always_uses_load_first_s_for_model_child(self, tmp_path):
        p = _make_provider(tmp_path, device="cuda")
        p._note_load("cuda", 9.5)
        assert p.speed_figures("cuda")["load_s"] == 9.5
        p._note_load("cuda", 10.2)
        assert p.speed_figures("cuda")["load_s"] == 10.2
        assert "load_reload_s" not in p._measured["cuda"]


class TestWhisperHandlerDirect:
    def test_load_and_transcribe_with_mocked_ml_stack(self, monkeypatch, tmp_path):
        seen: Dict[str, Any] = {}

        class FakeModel:
            def to(self, dev):
                seen["moved_to"] = dev
                return self

        class FakeAutoModel:
            @staticmethod
            def from_pretrained(name, **kw):
                seen["model_kw"] = kw
                return FakeModel()

        class FakeAutoProc:
            @staticmethod
            def from_pretrained(name, **kw):
                return types.SimpleNamespace(tokenizer="tok", feature_extractor="fe")

        def fake_pipeline(task_name, **kw):
            seen["pipe_kw"] = kw

            def run(audio_array, **call_kw):
                seen.setdefault("calls", []).append(call_kw)
                if call_kw.get("return_timestamps") == "word":
                    if seen.get("fail_words"):
                        raise RuntimeError("word timestamps unsupported")
                    return {"text": "hello world", "chunks": [{"text": "hello", "timestamp": (0.0, 0.4)}, {"text": "world", "timestamp": (0.4, None)}]}
                return {"text": "hello world", "language": "en", "chunks": [{"text": "hello world", "timestamp": (0.0, None)}]}

            return run

        fake_transformers = types.SimpleNamespace(
            AutoModelForSpeechSeq2Seq=FakeAutoModel,
            AutoProcessor=FakeAutoProc,
            pipeline=fake_pipeline,
        )
        fake_torch = types.SimpleNamespace(
            float16="fp16",
            float32="fp32",
            cuda=types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None),
            backends=types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: False)),
        )
        # 200 seconds -> batch_size 16 // 8 = 2
        fake_librosa = types.SimpleNamespace(
            load=lambda path, sr=16000: ([0.0] * (sr * 200), sr)
        )

        orig_import = whisper_handler.importlib.import_module

        def fake_import(name: str):
            if name == "torch":
                return fake_torch
            if name == "transformers":
                return fake_transformers
            if name == "librosa":
                return fake_librosa
            return orig_import(name)

        monkeypatch.setattr(whisper_handler.importlib, "import_module", fake_import)

        ping_res, _ = whisper_handler.handle("ping", {}, b"")
        assert ping_res["pong"] is True and ping_res["loaded"] is False

        load_res, _ = whisper_handler.handle(
            "load",
            {
                "model_name": "openai/whisper-large-v3-turbo",
                "device": "cpu",
                "cache_dir": str(tmp_path / "hf"),
                "batch_size": 16,
                "generate_kwargs": {"temperature": [0.0, 0.2]},
            },
            b"",
        )
        assert load_res["loaded"] is True and load_res["device"] == "cpu"
        assert seen["pipe_kw"]["generate_kwargs"]["temperature"] == (0.0, 0.2)

        tr1, _ = whisper_handler.handle(
            "transcribe",
            {"audio_path": str(tmp_path / "long.wav"), "audio_s": 200.0},
            b"",
        )
        assert tr1["text"] == "hello world"
        assert tr1["duration"] == 200.0
        assert seen["calls"][-1]["batch_size"] == 2

        tr2, _ = whisper_handler.handle(
            "transcribe",
            {"audio_path": str(tmp_path / "short.wav"), "audio_s": 5.0, "with_detail": True},
            b"",
        )
        assert tr2["words"][-1]["end"] <= 5.0

        seen["fail_words"] = True
        tr3, _ = whisper_handler.handle(
            "transcribe",
            {"audio_path": str(tmp_path / "fallback.wav"), "audio_s": 5.0, "with_detail": True},
            b"",
        )
        assert tr3["words_unavailable"] is True
        assert tr3["segments"][0]["text"] == "hello world"

    def test_handler_error_taxonomy(self, monkeypatch, tmp_path):
        with pytest.raises(ChildInvalidRequestError):
            whisper_handler.handle("unknown", {}, b"")
        with pytest.raises(ChildLoadError):
            whisper_handler.handle("transcribe", {"audio_path": "x.wav"}, b"")

        orig_import = whisper_handler.importlib.import_module

        def missing_transformers(name: str):
            if name in ("torch", "transformers"):
                raise ImportError("no torch")
            return orig_import(name)

        monkeypatch.setattr(whisper_handler.importlib, "import_module", missing_transformers)
        with pytest.raises(ChildMissingExtraError):
            whisper_handler.handle("load", {"model_name": "m", "cache_dir": str(tmp_path)}, b"")

        class CacheMissModel:
            @staticmethod
            def from_pretrained(*_a, **_kw):
                raise OSError("Cannot find the requested files in local_files_only mode")

        fake_tf = types.SimpleNamespace(
            AutoModelForSpeechSeq2Seq=CacheMissModel,
            AutoProcessor=None,
            pipeline=None,
        )
        fake_torch = types.SimpleNamespace(
            float16="fp16",
            float32="fp32",
            cuda=types.SimpleNamespace(is_available=lambda: False),
            backends=types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: False)),
        )
        monkeypatch.setattr(
            whisper_handler.importlib,
            "import_module",
            lambda n: fake_torch if n == "torch" else fake_tf if n == "transformers" else orig_import(n),
        )
        with pytest.raises(ChildNotCachedError):
            whisper_handler.handle("load", {"model_name": "m", "cache_dir": str(tmp_path)}, b"")

        class OomModel:
            @staticmethod
            def from_pretrained(*_a, **_kw):
                raise RuntimeError("CUDA out of memory")

        fake_tf_oom = types.SimpleNamespace(AutoModelForSpeechSeq2Seq=OomModel, AutoProcessor=None, pipeline=None)
        monkeypatch.setattr(
            whisper_handler.importlib,
            "import_module",
            lambda n: fake_torch if n == "torch" else fake_tf_oom if n == "transformers" else orig_import(n),
        )
        with pytest.raises(ChildOomError):
            whisper_handler.handle("load", {"model_name": "m", "cache_dir": str(tmp_path)}, b"")
