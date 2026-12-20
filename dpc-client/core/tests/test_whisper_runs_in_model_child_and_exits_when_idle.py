"""ADR-055 S2: LocalWhisperProvider runs Whisper in a supervised model_child process."""

from __future__ import annotations

import asyncio
import configparser
import inspect
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock

import pytest

from dpc_client_core import process_registry, resource_snapshot
from dpc_client_core.managers import card_lease
from dpc_client_core.model_child import whisper_handler
from dpc_client_core.model_child.errors import (
    ChildCancelledError,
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

    def test_background_models_defaults_seed_and_docs_match(self, tmp_path, caplog):
        assert _SEEDED_KEYS[("background_models", "model_child")][0] == "false"
        assert _SEEDED_KEYS[("background_models", "whisper_idle_s")][0] == "30"

        s_fresh = Settings(tmp_path / "fresh")
        assert s_fresh.get_background_models_model_child() is False
        assert s_fresh.get_background_models_whisper_idle_s() == 30.0

        parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
        parser.read(tmp_path / "fresh" / "config.ini", encoding="utf-8")
        assert parser["background_models"]["model_child"] == "false"
        assert parser["background_models"]["whisper_idle_s"] == "30"

        old_dir = tmp_path / "old"
        old_dir.mkdir()
        (old_dir / "config.ini").write_text("[hub]\nurl = http://localhost:8000\n", encoding="utf-8")
        s_old = Settings(old_dir)
        assert s_old.get_background_models_model_child() is False
        assert s_old.get_background_models_whisper_idle_s() == 30.0
        s_old.set("background_models", "model_child", "true")
        s_old.set("background_models", "whisper_idle_s", "0")
        assert s_old.get_background_models_model_child() is True
        assert s_old.get_background_models_whisper_idle_s() == 0.0

        s_old.set("background_models", "model_child", "not-a-bool")
        assert s_old.get_background_models_model_child() is False

        cfg_doc = (REPO_ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
        assert "transcribe_timeout_s" in cfg_doc
        assert "CPU twin" in cfg_doc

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

    @pytest.mark.asyncio
    async def test_model_child_default_false_from_settings_and_throwing_source(self, tmp_path, monkeypatch, caplog):
        settings = Settings(tmp_path / "home")
        monkeypatch.setattr(whisper_provider, "_model_child_source", settings.get_background_models_model_child)
        calls: List[str] = []

        p = LocalWhisperProvider(
            "inproc",
            {
                "type": "local_whisper",
                "device": "cpu",
                "model": "m",
                "idle_unload_s": 0.0,
            },
        )
        monkeypatch.setattr(p, "_load_model", lambda: (calls.append("inproc_load") or True, None, False))

        async def _fake_inproc_transcribe(*_a, **_kw):
            calls.append("inproc_transcribe")
            return {"text": "ok-inproc", "language": "en", "duration": 1.0, "provider": "local_whisper", "segments": []}

        monkeypatch.setattr(p, "_transcribe_loaded", _fake_inproc_transcribe)
        p._settle_finished_load = lambda: None  # keep test focused on routing without side timers
        res = await p.transcribe(str(tmp_path / "a.wav"), audio_s=1.0)
        assert res["text"] == "ok-inproc"
        assert p._child is None
        assert calls == ["inproc_transcribe"] or calls == ["inproc_load", "inproc_transcribe"]

        # Adjacent: turning model_child=true in Settings switches new load onto child process
        settings.set_background_model_settings(model_child=True)
        assert settings.get_background_models_model_child() is True
        p_child = LocalWhisperProvider(
            "child_on",
            {
                "type": "local_whisper",
                "device": "cpu",
                "model": "m",
                "idle_unload_s": 0.0,
                "_child_handler": HANDLER_SPEC,
                "_child_log_dir": tmp_path / "logs",
            },
        )
        try:
            res_child = await p_child.transcribe(str(tmp_path / "b.wav"), audio_s=1.0)
            assert res_child["text"].startswith("child[")
            assert p_child._child is not None and p_child._child.is_running
        finally:
            await p_child.shutdown_unload()

        # Third default place: throwing _model_child_source falls back to False
        def _boom():
            raise RuntimeError("settings gone")

        monkeypatch.setattr(whisper_provider, "_model_child_source", _boom)
        with caplog.at_level("WARNING"):
            assert p_child._use_model_child() is False
        assert any("using False" in rec.message for rec in caplog.records)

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
                await p.transcribe(str(tmp_path / "MODE__crash_on_transcribe.wav"), audio_s=3.0)

            assert not p.is_model_loaded()
            assert not p._card_lease.granted
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_cancel_transcribe_kills_child_and_releases_lease(self, tmp_path):
        p = _make_provider(tmp_path, device="cuda", idle_unload_s=60.0)
        marker = tmp_path / "MODE__slow_sleep.wav"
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
            assert p._child is None and p._child_config_key is None
            assert p._card_lease is not None and not p._card_lease.granted
            reg_entries = [e for e in process_registry.get_registry().entries() if e.pid == sup_pid]
            assert any(e.stop_kind == "cancelled" for e in reg_entries)
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_concurrent_transcribe_cancel_keeps_sibling_alive(self, tmp_path):
        p = _make_provider(tmp_path, device="cpu", idle_unload_s=60.0)
        marker1 = tmp_path / "MODE__short_sleep_1.wav"
        marker2 = tmp_path / "MODE__short_sleep_2.wav"
        try:
            # 1. Cancel queued call while active call runs -> active call finishes cleanly on same child
            task_a = asyncio.create_task(p.transcribe(str(marker1), audio_s=3.0))
            for _ in range(100):
                if marker1.exists():
                    break
                await asyncio.sleep(0.03)
            assert marker1.exists()
            sup_pid = p._child.pid
            task_b = asyncio.create_task(p.transcribe(str(tmp_path / "queued_b.wav"), audio_s=2.0))
            for _ in range(100):
                if len(p._child._queue) == 1:
                    break
                await asyncio.sleep(0.01)
            assert len(p._child._queue) == 1

            task_b.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_b
            res_a = await task_a
            assert res_a["text"].endswith(":MODE__short_sleep_1.wav")
            assert p._child is not None and p._child.is_running and p._child.pid == sup_pid
            assert p.is_model_loaded()

            # 2. Cancel active call while sibling is queued -> sibling still completes without CancelledError
            task_c = asyncio.create_task(p.transcribe(str(marker2), audio_s=3.0))
            for _ in range(100):
                if marker2.exists():
                    break
                await asyncio.sleep(0.03)
            assert marker2.exists()
            task_d = asyncio.create_task(p.transcribe(str(tmp_path / "sibling_d.wav"), audio_s=2.0))
            for _ in range(100):
                if len(p._child._queue) == 1:
                    break
                await asyncio.sleep(0.01)
            assert len(p._child._queue) == 1

            task_c.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_c
            res_d = await task_d
            assert res_d["text"].endswith(":sibling_d.wav")
            assert p._child is not None and p._child.is_running and p._child.pid == sup_pid

            # 3. Translated ChildCancelledError maps to RuntimeError (never asyncio.CancelledError)
            mapped = p._translate_child_error(ChildCancelledError("killed externally"), stage="transcribe")
            assert isinstance(mapped, RuntimeError) and not isinstance(mapped, asyncio.CancelledError)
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
        # 1. Not cached -> ModelNotCachedError, AND child exits with state/lease cleared
        p_nc = _make_provider(tmp_path, device="cuda", model="MODE__not_cached/whisper")
        try:
            spawned_pids: List[int] = []
            orig_ensure = p_nc._ensure_child

            def _track_ensure(*a, **kw):
                c = orig_ensure(*a, **kw)
                return c

            with pytest.raises(ModelNotCachedError):
                await p_nc.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
            assert p_nc._child is None and p_nc._child_config_key is None
            assert not p_nc.is_model_loaded()
            assert p_nc._card_lease is not None and not p_nc._card_lease.granted
            # Verify no live child process remains attached to this alias in registry
            open_cmds = [e.command for e in process_registry.get_registry().open_entries()]
            assert f"model_child:whisper:{p_nc.alias}" not in open_cmds
        finally:
            await p_nc.shutdown_unload()

        # 2. Missing extra -> ImportError, child stopped
        p_ex = _make_provider(tmp_path, model="MODE__missing_extra/whisper")
        try:
            with pytest.raises(ImportError, match="voice-memory"):
                await p_ex.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
            assert p_ex._child is None and not p_ex.is_model_loaded()
        finally:
            await p_ex.shutdown_unload()

        # 3. OOM during transcribe -> GPU VRAM guidance RuntimeError
        p_oom = _make_provider(tmp_path, model="openai/whisper-large-v3-turbo")
        try:
            with pytest.raises(RuntimeError, match="GPU VRAM"):
                await p_oom.transcribe(str(tmp_path / "MODE__oom_transcribe.wav"), audio_s=42.0)
        finally:
            await p_oom.shutdown_unload()

        # 4. CPU twin load failure -> TwinDidNotLoad, child stopped
        p_gpu = _make_provider(tmp_path, device="cuda", model="MODE__load_failed/whisper")
        try:
            twin = p_gpu._the_cpu_twin()
            with pytest.raises(TwinDidNotLoad):
                await twin.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
            assert twin._child is None and not twin.is_model_loaded()
        finally:
            await p_gpu.shutdown_unload()

        # 5. Repeated crashes open circuit breaker across state resets and notify listener
        notices: List[tuple] = []
        orig_cb = whisper_provider._circuit_open_listener
        whisper_provider.set_circuit_open_listener(
            lambda name, count, cd, tail: notices.append((name, count, cd))
        )
        p_crash = _make_provider(
            tmp_path,
            model="MODE__crash_on_load/whisper",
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
    async def test_failed_load_stops_child_and_next_valid_reload_succeeds(self, tmp_path):
        p_fail = _make_provider(tmp_path, alias="w_retry", device="cuda", model="MODE__oom_load/whisper")
        try:
            with pytest.raises(RuntimeError, match="CUDA out of memory"):
                await p_fail.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
            assert p_fail._child is None and p_fail._child_config_key is None
            assert not p_fail.is_model_loaded()
            assert p_fail._card_lease is not None and not p_fail._card_lease.granted
            assert "model_child:whisper:w_retry" not in [
                e.command for e in process_registry.get_registry().open_entries()
            ]

            p_ok = _make_provider(tmp_path, alias="w_retry", device="cuda", model="openai/whisper-large-v3-turbo")
            p_fail.hand_over_to(p_ok)
            try:
                res = await p_ok.transcribe(str(tmp_path / "ok.wav"), audio_s=2.0)
                assert res["text"].endswith(":ok.wav")
                assert p_ok.is_model_loaded() and p_ok._child is not None
            finally:
                await p_ok.shutdown_unload()
        finally:
            await p_fail.shutdown_unload()

    @pytest.mark.asyncio
    async def test_transcribe_timeout_resets_state_releases_lease_and_respawns(self, tmp_path):
        p = _make_provider(
            tmp_path,
            alias="w_timeout",
            device="cuda",
            idle_unload_s=60.0,
            transcribe_timeout_s=1.0,
        )
        marker = tmp_path / "MODE__slow_sleep.wav"
        try:
            await p.transcribe(str(tmp_path / "warm.wav"), audio_s=2.0)
            pid1 = p._child.pid
            assert p.is_model_loaded() and p._card_lease.granted

            with pytest.raises(RuntimeError, match="timed out"):
                await p.transcribe(str(marker), audio_s=2.0)

            assert not _pid_exists(pid1)
            assert p._child is None and p._child_config_key is None
            assert not p.is_model_loaded() and p._loaded_device is None
            assert not p._card_lease.granted

            # Subsequent call must reload cleanly instead of failing with "model not loaded"
            res = await p.transcribe(str(tmp_path / "recovered.wav"), audio_s=2.0)
            assert res["text"].endswith(":recovered.wav")
            assert p.is_model_loaded() and p._child is not None and p._child.pid != pid1
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_hand_over_keeps_child_when_unchanged_and_swaps_when_changed(self, tmp_path):
        old = _make_provider(tmp_path, alias="w_swap", device="cuda", model="m1", idle_unload_s=0.0)
        same = _make_provider(tmp_path, alias="w_swap", device="cuda", model="m1", idle_unload_s=0.0)
        changed = _make_provider(tmp_path, alias="w_swap", device="cuda", model="m2", idle_unload_s=0.0)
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
                if not _pid_exists(pid) and changed._card_lease is not None and not changed._card_lease.granted:
                    break
                await asyncio.sleep(0.05)
            assert not _pid_exists(pid)
            assert changed._card_lease is not None and not changed._card_lease.granted

            # Loading the replacement works cleanly after old child has stopped
            res2 = await changed.transcribe(str(tmp_path / "three.wav"), audio_s=2.0)
            assert res2["text"].endswith(":three.wav")
            assert changed._child is not None and changed._child.pid != pid
        finally:
            await old.shutdown_unload()
            await same.shutdown_unload()
            await changed.shutdown_unload()

    @pytest.mark.asyncio
    async def test_retire_and_failed_load_never_transfers_wrong_child(self, tmp_path):
        # 1. retire() stops GPU child and releases lease
        p_gpu = _make_provider(tmp_path, alias="w_retire", device="cuda", idle_unload_s=60.0)
        try:
            await p_gpu.transcribe(str(tmp_path / "one.wav"), audio_s=2.0)
            pid = p_gpu._child.pid
            lease = p_gpu._card_lease
            assert _pid_exists(pid) and lease is not None and lease.granted
            p_gpu.retire()
            for _ in range(100):
                if not _pid_exists(pid) and not lease.granted:
                    break
                await asyncio.sleep(0.05)
            assert not _pid_exists(pid)
            assert not lease.granted
            assert p_gpu._child is None and p_gpu._child_config_key is None
        finally:
            await p_gpu.shutdown_unload()

        # 2. Failed load on device=cpu does not leave a transferable child for device=cuda reload
        p_cpu_fail = _make_provider(tmp_path, alias="w_nocross", device="cpu", model="MODE__not_cached/whisper")
        p_cuda_ok = _make_provider(tmp_path, alias="w_nocross", device="cuda", model="MODE__not_cached/whisper")
        try:
            with pytest.raises(ModelNotCachedError):
                await p_cpu_fail.transcribe(str(tmp_path / "a.wav"), audio_s=2.0)
            p_cpu_fail.hand_over_to(p_cuda_ok)
            assert p_cuda_ok._child is None and p_cuda_ok._child_config_key is None
            child_cuda = p_cuda_ok._ensure_child(resolved_device="cuda")
            assert child_cuda.config.cpu_only is False
        finally:
            await p_cpu_fail.shutdown_unload()
            await p_cuda_ok.shutdown_unload()

    @pytest.mark.asyncio
    async def test_shutdown_unload_stops_cpu_twin_even_when_primary_times_out(self, tmp_path, monkeypatch):
        from tests._whisper_lease_helpers import host_ram

        host_ram(monkeypatch, 16000.0)
        p = _make_provider(tmp_path, alias="w_shut_twin", device="cuda", idle_unload_s=60.0)
        try:
            twin = p._the_cpu_twin()
            await twin.transcribe(str(tmp_path / "twin.wav"), audio_s=2.0)
            twin_pid = twin._child.pid
            assert twin_pid is not None and _pid_exists(twin_pid)

            p.model_loaded = True

            async def _hang_unload(*_a, **_kw):
                await asyncio.sleep(2.0)
                p.model_loaded = False
                return True

            monkeypatch.setattr(p, "_unload_locked", _hang_unload)
            await p.shutdown_unload(timeout=0.2)
            assert not _pid_exists(twin_pid)
            assert not twin.is_model_loaded()
        finally:
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_loaded_whisper_models_and_resource_snapshot_list_child_once(self, tmp_path):
        p = _make_provider(tmp_path, alias="dictate", idle_unload_s=60.0)
        try:
            await p.transcribe(str(tmp_path / "snap.wav"), audio_s=2.0)
            pid = p._child.pid
            assert pid is not None

            # Only this provider's rows: in a long run other tests' providers may still be listed (a shared registry).
            snap = [m for m in loaded_whisper_models() if m["name"] == "dictate"]
            assert len(snap) == 1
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

    @pytest.mark.asyncio
    async def test_reader_thread_death_and_circuit_open_broadcast_via_owner_event_loop(self, tmp_path):
        loop = asyncio.get_running_loop()
        broadcasts: List[tuple] = []

        class _RecordingApi:
            async def broadcast_event(self, event_name: str, payload: Dict[str, Any]) -> None:
                broadcasts.append((event_name, payload))

        svc = CoreService.__new__(CoreService)
        svc.local_api = _RecordingApi()
        svc._owner_event_loop = loop

        orig_unloaded = whisper_provider._unloaded_listener
        orig_circuit = whisper_provider._circuit_open_listener
        whisper_provider.set_unloaded_listener(svc._on_whisper_unloaded)
        whisper_provider.set_circuit_open_listener(svc._on_model_child_circuit_open)

        p = _make_provider(
            tmp_path,
            alias="reader_evt",
            device="cpu",
            idle_unload_s=60.0,
            _child_max_deaths=2,
            _child_death_window_s=60.0,
            _child_circuit_cooldown_s=60.0,
        )
        try:
            # 1st external kill while idle -> ONLY the reader thread (no event loop) fires callback.
            await p.transcribe(str(tmp_path / "one.wav"), audio_s=2.0)
            proc1 = p._child._state.proc
            proc1.kill()
            for _ in range(100):
                if any(ev == "whisper_model_unloaded" and pay.get("reason") == "child_died" for ev, pay in broadcasts):
                    break
                await asyncio.sleep(0.05)
            assert any(
                ev == "whisper_model_unloaded"
                and pay == {"provider": "reader_evt", "model_name": p.model_name, "reason": "child_died"}
                for ev, pay in broadcasts
            )

            # 2nd external kill reaches max_deaths=2 -> reader thread also emits notice_toast.
            await p.transcribe(str(tmp_path / "two.wav"), audio_s=2.0)
            proc2 = p._child._state.proc
            proc2.kill()
            for _ in range(100):
                if any(ev == "notice_toast" and pay.get("title") == "Voice Transcription Paused" for ev, pay in broadcasts):
                    break
                await asyncio.sleep(0.05)
            assert any(
                ev == "notice_toast" and pay.get("title") == "Voice Transcription Paused"
                for ev, pay in broadcasts
            )

            # Adjacent in-loop call prefers asyncio.get_running_loop() even when _owner_event_loop is None.
            broadcasts.clear()
            svc._owner_event_loop = None
            svc._on_whisper_unloaded("in_loop", p.model_name, "idle")
            pending = list(svc.__dict__.get("_whisper_event_tasks", ()))
            if pending:
                await asyncio.gather(*pending)
            assert broadcasts == [
                ("whisper_model_unloaded", {"provider": "in_loop", "model_name": p.model_name, "reason": "idle"})
            ]
        finally:
            whisper_provider.set_unloaded_listener(orig_unloaded)
            whisper_provider.set_circuit_open_listener(orig_circuit)
            await p.shutdown_unload()

    @pytest.mark.asyncio
    async def test_shutdown_unbinds_owner_event_loop_and_reader_thread_broadcast_is_silent(self, monkeypatch):
        from dpc_client_core.dpc_agent import index_writer

        monkeypatch.setattr(index_writer, "begin_shutdown", lambda: None)
        svc = CoreService.__new__(CoreService)
        svc._background_tasks = set()
        svc.conversation_monitors = {}
        svc.llm_manager = types.SimpleNamespace(providers={}, shutdown=AsyncMock())
        svc.p2p_manager, svc.local_api, svc.hub_client = AsyncMock(), AsyncMock(), AsyncMock()
        svc.file_server = Mock()
        svc.gateway = None
        svc._owner_event_loop = asyncio.get_running_loop()

        await svc.shutdown()
        assert svc._owner_event_loop is None

        errors: List[BaseException] = []

        def _from_reader_thread() -> None:
            try:
                svc._on_whisper_unloaded("after_shutdown", "m", "child_died")
                svc._on_model_child_circuit_open("whisper:after_shutdown", 3, 600.0, "")
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=_from_reader_thread)
        t.start()
        t.join(timeout=5.0)
        await asyncio.sleep(0.05)
        assert errors == []
        svc.local_api.broadcast_event.assert_not_called()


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
