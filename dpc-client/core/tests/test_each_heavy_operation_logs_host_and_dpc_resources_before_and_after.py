"""Tests for structured before/after host and DPC resource logging across heavy operations."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core import cpu_work, process_registry as pr, resource_snapshot as rs


def _resource_records(caplog, op: str | None = None):
    out = [r for r in caplog.records if "[RESOURCE]" in r.getMessage()]
    if op is not None:
        out = [r for r in out if f"op={op} " in r.getMessage() or r.getMessage().endswith(f"op={op}")]
    return out


class _FakeTensor:
    def __init__(self, numel: int, element_size: int):
        self._numel = numel
        self._element_size = element_size

    def numel(self) -> int:
        return self._numel

    def element_size(self) -> int:
        return self._element_size


class _FakeTorchModule:
    def __init__(self, params=(), bufs=()):
        self._params = list(params)
        self._bufs = list(bufs)

    def parameters(self):
        return iter(self._params)

    def buffers(self):
        return iter(self._bufs)


# ---------------------------------------------------------------------------
# 1. Host resource snapshot (Windows & POSIX, NVML, CPU priming, zero probes)
# ---------------------------------------------------------------------------


def test_host_resources_windows_nvml_cpu_priming_and_zero_probes(monkeypatch):
    registry = pr.ProcessRegistry(path=None)
    monkeypatch.setattr(pr, "get_registry", lambda: registry)

    # Reset NVML cache
    monkeypatch.setattr(rs, "_NVML_LIBRARIES", {})

    # Fake commit_memory
    from dpc_client_core.managers import commit_memory as cm

    monkeypatch.setattr(
        cm,
        "read_free_commit_or_physical",
        lambda: {
            "avail_phys_mib": 12000,
            "total_phys_mib": 32768,
            "avail_page_file_mib": 18000,
            "total_page_file_mib": 40000,
            "source": "GlobalMemoryStatusEx",
        },
    )
    monkeypatch.setattr(
        cm,
        "read_vram_mib",
        lambda *a, **kw: pytest.fail("read_vram_mib must never be called (spawns nvidia-smi)"),
    )

    # Fake psutil swap & short-window per-core cpu_percent
    import psutil

    monkeypatch.setattr(
        psutil,
        "swap_memory",
        lambda: SimpleNamespace(used=512 << 20, total=4096 << 20),
    )
    cpu_calls = []

    def _fake_cpu_percent(interval=None, percpu=False):
        cpu_calls.append((interval, percpu))
        return [90.0, 75.0, 10.0, 5.0] if percpu else 45.0

    monkeypatch.setattr(psutil, "cpu_percent", _fake_cpu_percent)

    # Fake Windows NVML via ctypes.CDLL
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt", raising=False)

    class _FakeNvmlLib:
        def nvmlInit_v2(self):
            return 0

        def nvmlDeviceGetHandleByIndex_v2(self, idx, out_handle):
            assert idx.value == 0
            return 0

        def nvmlDeviceGetMemoryInfo(self, handle, out_mem):
            struct_obj = out_mem._obj
            struct_obj.total = 24576 << 20
            struct_obj.free = 20000 << 20
            struct_obj.used = 4576 << 20
            return 0

    cdll_calls = []

    def _fake_cdll(name):
        cdll_calls.append(name)
        return _FakeNvmlLib()

    monkeypatch.setattr(ctypes, "CDLL", _fake_cdll)

    with cpu_work.computing_on_the_cpu("gliner", on_cpu=True):
        first = rs.read_host_resources()
        second = rs.read_host_resources()

    assert cdll_calls == ["nvml.dll"]  # cached once per library name
    assert first["ram_free_mib"] == 12000
    assert first["ram_total_mib"] == 32768
    assert first["commit_free_mib"] == 18000
    assert first["commit_total_mib"] == 40000
    assert first["swap_used_mib"] == 512
    assert first["swap_total_mib"] == 4096
    assert cpu_calls == [(rs.CPU_SAMPLE_WINDOW_S, True), (rs.CPU_SAMPLE_WINDOW_S, True)]
    assert first["cpu_percent"] == 45.0
    assert first["cores_busy"] == 2
    assert first["cores_total"] == 4
    assert second["cpu_percent"] == 45.0
    assert first["load_avg_1m"] is None
    assert first["cpu_jobs"] == ["gliner"]
    assert first["vram_free_mib"] == 20000
    assert first["vram_total_mib"] == 24576
    assert registry.open_entries() == []
    assert registry.list_processes() == []


def test_host_resources_posix_and_cached_vram_fallback_never_spawns(monkeypatch):
    monkeypatch.setattr(rs, "_NVML_LIBRARIES", {})

    from dpc_client_core.managers import commit_memory as cm

    monkeypatch.setattr(
        cm,
        "read_free_commit_or_physical",
        lambda: {
            "avail_phys_mib": 8000,
            "total_phys_mib": 16384,
            "avail_page_file_mib": None,
            "total_page_file_mib": None,
            "source": "psutil",
        },
    )
    monkeypatch.setattr(
        cm,
        "read_vram_mib",
        lambda *a, **kw: pytest.fail("commit_memory.read_vram_mib must never be called"),
    )

    # Cached VRAM present in commit_memory, while NVML fails on Linux
    monkeypatch.setattr(cm, "vram_reading_age", lambda now=None: (1000.0, 2.0))
    monkeypatch.setattr(
        cm, "_vram_reading", {"at": 10.0, "wall": 1000.0, "free": 6100, "total": 8192}
    )

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "name", "posix", raising=False)
    monkeypatch.setattr(os, "getloadavg", lambda: (1.257, 1.1, 0.9), raising=False)
    monkeypatch.setattr(ctypes, "CDLL", lambda name: (_ for _ in ()).throw(OSError("no nvml")))

    import psutil

    monkeypatch.setattr(
        psutil, "swap_memory", lambda: SimpleNamespace(used=128 << 20, total=2048 << 20)
    )
    monkeypatch.setattr(
        psutil,
        "cpu_percent",
        lambda interval=None, percpu=False: [20.0, 10.0] if percpu else 15.0,
    )

    host = rs.read_host_resources()
    assert host["commit_free_mib"] is None
    assert host["commit_total_mib"] is None
    assert host["ram_free_mib"] == 8000
    assert host["cpu_percent"] == 15.0
    assert host["cores_busy"] == 0
    assert host["cores_total"] == 2
    assert host["load_avg_1m"] == 1.26
    assert host["vram_free_mib"] == 6100
    assert host["vram_total_mib"] == 8192

    # When cache is cold (None), read_card_vram_mib returns (None, None) without probing
    monkeypatch.setattr(cm, "vram_reading_age", lambda now=None: (None, None))
    assert rs.read_card_vram_mib() == (None, None)


# ---------------------------------------------------------------------------
# 2. DPC processes snapshot (backend + open_entries, live tree, no double-count)
# ---------------------------------------------------------------------------


def test_read_dpc_processes_live_tree_and_no_double_counting(monkeypatch):
    own_pid = os.getpid()
    child_pid = own_pid + 10001
    grandchild_pid = own_pid + 10002
    stale_pid = own_pid + 10003

    registry = pr.ProcessRegistry(path=None)
    entry_live = SimpleNamespace(
        pid=child_pid,
        start_time=123.0,
        launcher="llamacpp_server",
        launcher_kind="subsystem",
    )
    entry_stale = SimpleNamespace(
        pid=stale_pid,
        start_time=456.0,
        launcher="tool_x",
        launcher_kind="tool",
    )
    monkeypatch.setattr(registry, "open_entries", lambda: [entry_live, entry_stale])
    monkeypatch.setattr(pr, "get_registry", lambda: registry)
    monkeypatch.setattr(
        pr,
        "probe_identity",
        lambda pid, st: "same" if pid == child_pid else "reused",
    )

    MB = 1024 * 1024

    class _FakeMem:
        def __init__(self, rss, private=None):
            self.rss = rss
            if private is not None:
                self.private = private

    class _FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def oneshot(self):
            class _CM:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *a):
                    return False

            return _CM()

        def children(self, recursive=True):
            if self.pid == own_pid:
                # Even if psutil lists child_pid as child of backend, backend must NOT walk children
                return [_FakeProc(child_pid)]
            if self.pid == child_pid:
                # Duplicate + own_pid guard
                return [_FakeProc(grandchild_pid), _FakeProc(grandchild_pid), _FakeProc(own_pid)]
            return []

        def memory_info(self):
            if self.pid == own_pid:
                return _FakeMem(100 * MB, 150 * MB)
            if self.pid == child_pid:
                return _FakeMem(200 * MB, 250 * MB)
            if self.pid == grandchild_pid:
                return _FakeMem(50 * MB, 75 * MB)
            raise AssertionError(f"Unexpected pid {self.pid}")

        def cpu_percent(self, interval=None):
            if self.pid == own_pid:
                return 40.0
            if self.pid == child_pid:
                return 120.0
            if self.pid == grandchild_pid:
                return 80.0
            raise AssertionError(f"Unexpected pid {self.pid}")

    import psutil

    monkeypatch.setattr(psutil, "Process", _FakeProc)
    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: 4)
    sleep_calls = []
    monkeypatch.setattr(rs.time, "sleep", lambda s: sleep_calls.append(s))

    vram_map = {own_pid: 0.0, child_pid: 4096.4, grandchild_pid: 512.2}
    procs, totals = rs.read_dpc_processes(per_pid_vram_reader=lambda: vram_map)

    assert sleep_calls == [rs.CPU_SAMPLE_WINDOW_S]
    assert len(procs) == 2
    assert procs[0] == {
        "pid": own_pid,
        "name": "backend",
        "kind": "backend",
        "rss_mb": 100.0,
        "commit_mb": 150.0,
        "vram_mib": 0.0,
        "cpu_percent": 10.0,
    }
    assert procs[1] == {
        "pid": child_pid,
        "name": "llamacpp_server",
        "kind": "subsystem",
        "rss_mb": 250.0,
        "commit_mb": 325.0,
        "vram_mib": 4608.6,
        "cpu_percent": 50.0,
    }
    assert totals == {"rss_mb": 350.0, "commit_mb": 475.0, "vram_mib": 4608.6}


def test_read_dpc_processes_keeps_none_totals_when_all_entries_none(monkeypatch):
    own_pid = os.getpid()
    registry = pr.ProcessRegistry(path=None)
    monkeypatch.setattr(registry, "open_entries", lambda: [])
    monkeypatch.setattr(pr, "get_registry", lambda: registry)

    class _FakeMem:
        rss = 64 * 1024 * 1024

    class _FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def oneshot(self):
            class _CM:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *a):
                    return False

            return _CM()

        def memory_info(self):
            return _FakeMem()

    import psutil

    monkeypatch.setattr(psutil, "Process", _FakeProc)
    procs, totals = rs.read_dpc_processes(per_pid_vram_reader=lambda: None, cpu_window_s=0.0)
    assert len(procs) == 1
    assert procs[0]["commit_mb"] is None
    assert procs[0]["vram_mib"] is None
    assert procs[0]["cpu_percent"] is None
    assert totals == {"rss_mb": 64.0, "commit_mb": None, "vram_mib": None}


# ---------------------------------------------------------------------------
# 3. Resilience & never importing unloaded ML modules
# ---------------------------------------------------------------------------


def test_resilience_failing_readers_never_abort_wrapped_operation(monkeypatch, caplog):
    import psutil

    monkeypatch.setattr(psutil, "swap_memory", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(
        psutil,
        "cpu_percent",
        lambda interval=None, percpu=False: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(psutil, "Process", lambda pid: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(rs, "read_card_vram_mib", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(rs, "read_per_pid_vram_mib", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        with rs.log_operation_resources("test_op", "tgt"):
            result = "completed"

    assert result == "completed"
    recs = _resource_records(caplog, "test_op")
    assert len(recs) == 2
    assert "phase=before" in recs[0].getMessage()
    assert "phase=after" in recs[1].getMessage()
    assert "outcome=ok" in recs[1].getMessage()


def test_take_resource_snapshot_never_imports_unloaded_ml_modules():
    code = (
        "import sys; "
        "from dpc_client_core import resource_snapshot as rs; "
        "snap = rs.take_resource_snapshot(); "
        "forbidden = ["
        "'dpc_client_core.providers.whisper_provider', "
        "'dpc_client_core.dpc_agent.memory', "
        "'dpc_client_core.dpc_agent.knowledge_graph', "
        "'torch']; "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'Unexpectedly imported: {loaded}'; "
        "assert isinstance(snap, dict) and 'host' in snap"
    )
    core_dir = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = "-1"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=core_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


# ---------------------------------------------------------------------------
# 4. Model inspectors (Whisper, Embedding, GLiNER, Supervisors, ENGINES)
# ---------------------------------------------------------------------------


def test_loaded_whisper_models_inspector(monkeypatch):
    from dpc_client_core.providers import whisper_provider as wp

    monkeypatch.setattr(wp, "_LIVE_PROVIDERS", wp.weakref.WeakSet())
    assert wp.loaded_whisper_models() == []

    # Build providers with minimal setup
    gpu_p = wp.LocalWhisperProvider("w_gpu", {"model": "openai/whisper-small", "device": "auto"})
    gpu_p.model_loaded = True
    gpu_p._loaded_device = "cuda"
    gpu_p.pipeline = SimpleNamespace(
        model=_FakeTorchModule(params=[_FakeTensor(1024 * 1024, 2)])  # 2.0 MB
    )

    cpu_twin = wp.LocalWhisperProvider(
        "w_gpu_cpu", {"model": "openai/whisper-small", "device": "cpu", "_cpu_twin_of": "w_gpu"}
    )
    cpu_twin.model_loaded = True
    cpu_twin._loaded_device = "cpu"
    cpu_twin.pipeline = SimpleNamespace(
        model=_FakeTorchModule(params=[_FakeTensor(1024 * 1024, 4)])  # 4.0 MB
    )

    retired_p = wp.LocalWhisperProvider("w_old", {"model": "openai/whisper-tiny", "device": "cpu"})
    retired_p.model_loaded = True
    retired_p._loaded_device = "cpu"
    retired_p._successor = cpu_twin

    unloaded_p = wp.LocalWhisperProvider("w_idle", {"model": "openai/whisper-tiny", "device": "auto"})

    # Ensure _route_device / asks_for_the_card / torch.cuda.is_available are never called
    monkeypatch.setattr(
        wp, "asks_for_the_card", lambda *a, **kw: pytest.fail("asks_for_the_card must not be called")
    )
    for p in (gpu_p, cpu_twin, retired_p, unloaded_p):
        monkeypatch.setattr(
            p, "_route_device", lambda *a, **kw: pytest.fail("_route_device must not be called")
        )

    items = {item["name"]: item for item in wp.loaded_whisper_models()}
    assert set(items.keys()) == {"w_gpu", "w_gpu_cpu"}
    assert items["w_gpu"]["location"] == "vram"
    assert items["w_gpu"]["device"] == "cuda"
    assert items["w_gpu"]["vram_mib"] == 2.0
    assert items["w_gpu"]["ram_mb"] is None
    assert items["w_gpu"]["in_process"] is True

    assert items["w_gpu_cpu"]["location"] == "ram"
    assert items["w_gpu_cpu"]["device"] == "cpu"
    assert items["w_gpu_cpu"]["ram_mb"] == 4.0
    assert items["w_gpu_cpu"]["vram_mib"] is None


def test_loaded_embedding_models_inspector_never_touches_device_or_torch(monkeypatch):
    from dpc_client_core.dpc_agent import memory as mem

    monkeypatch.setattr(mem, "_singleton_providers", {})
    assert mem.loaded_embedding_models() == []

    p = mem.EmbeddingProvider(model_name="BAAI/bge-m3", device=None)
    p._model = _FakeTorchModule(
        params=[_FakeTensor(1024 * 1024, 2)],
        bufs=[_FakeTensor(512 * 1024, 2)],
    )  # 3.0 MB
    p._gated = True
    card = SimpleNamespace(on_gpu=False)
    p._card = card

    # Fail if `.device` property is accessed
    monkeypatch.setattr(
        mem.EmbeddingProvider,
        "device",
        property(lambda self: pytest.fail("EmbeddingProvider.device must not be called")),
    )
    mem._singleton_providers["BAAI/bge-m3"] = p

    cpu_items = mem.loaded_embedding_models()
    assert len(cpu_items) == 1
    assert cpu_items[0]["location"] == "ram"
    assert cpu_items[0]["device"] == "cpu"
    assert cpu_items[0]["ram_mb"] == 3.0
    assert cpu_items[0]["vram_mib"] is None

    card.on_gpu = True
    gpu_items = mem.loaded_embedding_models()
    assert len(gpu_items) == 1
    assert gpu_items[0]["location"] == "vram"
    assert gpu_items[0]["device"] == "cuda"
    assert gpu_items[0]["vram_mib"] == 3.0
    assert gpu_items[0]["ram_mb"] is None


def test_loaded_gliner_models_inspector(monkeypatch):
    from dpc_client_core.dpc_agent import knowledge_graph as kg

    monkeypatch.setattr(kg, "_GLINER_MODEL", None)
    assert kg.loaded_gliner_models() == []

    fake_model = _FakeTorchModule(params=[_FakeTensor(2 * 1024 * 1024, 4)])  # 8.0 MB
    monkeypatch.setattr(kg, "_GLINER_MODEL", fake_model)
    monkeypatch.setattr(kg, "_GLINER_GATED", True)
    card = SimpleNamespace(on_gpu=False)
    monkeypatch.setattr(kg, "_GLINER_CARD", card)

    items = kg.loaded_gliner_models()
    assert len(items) == 1
    assert items[0]["kind"] == "gliner"
    assert items[0]["location"] == "ram"
    assert items[0]["device"] == "cpu"
    assert items[0]["ram_mb"] == 8.0
    assert items[0]["vram_mib"] is None

    card.on_gpu = True
    items = kg.loaded_gliner_models()
    assert items[0]["location"] == "vram"
    assert items[0]["device"] == "cuda"
    assert items[0]["vram_mib"] == 8.0
    assert items[0]["ram_mb"] is None


def test_read_loaded_models_includes_supervisors_and_unmatched_engines(monkeypatch):
    from dpc_client_core.managers import llama_server_supervisor as lss

    sup_gpu = SimpleNamespace(
        ENGINE="llama-server",
        alias="qwen",
        config={"model": "qwen3-8b"},
        _proc=SimpleNamespace(pid=41001, returncode=None),
        on_the_card=lambda: True,
    )
    sup_ram = SimpleNamespace(
        ENGINE="strata",
        alias="strata-cpu",
        config={"model": "strata-m"},
        _proc=SimpleNamespace(pid=41002, returncode=None),
        on_the_card=lambda: False,
    )
    sup_dead = SimpleNamespace(
        ENGINE="llama-server",
        alias="dead",
        config={"model": "m"},
        _proc=SimpleNamespace(pid=41003, returncode=0),
        on_the_card=lambda: True,
    )
    monkeypatch.setattr(lss, "_SUPERVISORS", [sup_gpu, sup_ram, sup_dead])
    monkeypatch.setattr(rs, "_collect_in_process_models", lambda: [])

    dpc_procs = [
        {"pid": 41001, "name": "llamacpp_server", "kind": "subsystem", "rss_mb": 300.0, "commit_mb": 400.0, "vram_mib": 5000.0},
        {"pid": 41002, "name": "strata", "kind": "subsystem", "rss_mb": 2000.0, "commit_mb": 2100.0, "vram_mib": 0.0},
        {"pid": 41004, "name": "acestep_server", "kind": "subsystem", "rss_mb": 500.0, "commit_mb": 600.0, "vram_mib": 3200.0},
    ]
    models = rs.read_loaded_models(dpc_procs)
    by_name = {m["name"]: m for m in models}
    assert set(by_name.keys()) == {"qwen", "strata-cpu", "acestep_server"}
    assert by_name["qwen"]["location"] == "vram"
    assert by_name["qwen"]["vram_mib"] == 5000.0
    assert by_name["strata-cpu"]["location"] == "ram"
    assert by_name["strata-cpu"]["device"] == "cpu"
    assert by_name["acestep_server"]["location"] == "vram"
    assert by_name["acestep_server"]["vram_mib"] == 3200.0


# ---------------------------------------------------------------------------
# 5. Formatting, deltas, exception & cancellation propagation
# ---------------------------------------------------------------------------


def test_format_resource_line_and_deltas_and_exception_propagation(caplog):
    snaps = iter(
        [
            {
                "host": {
                    "ram_free_mib": 10000,
                    "ram_total_mib": 32000,
                    "commit_free_mib": 14000,
                    "commit_total_mib": 40000,
                    "swap_used_mib": 100,
                    "swap_total_mib": 4096,
                    "cpu_percent": 12.5,
                    "cores_busy": 2,
                    "cores_total": 8,
                    "load_avg_1m": None,
                    "cpu_jobs": [],
                    "vram_free_mib": 20000,
                    "vram_total_mib": 24576,
                },
                "processes": [
                    {
                        "pid": 1,
                        "name": "backend",
                        "kind": "backend",
                        "rss_mb": 100.0,
                        "commit_mb": 120.0,
                        "vram_mib": 0.0,
                        "cpu_percent": 12.5,
                    }
                ],
                "dpc_totals": {"rss_mb": 100.0, "commit_mb": 120.0, "vram_mib": 0.0},
                "models": [],
            },
            {
                "host": {
                    "ram_free_mib": 9500,
                    "ram_total_mib": 32000,
                    "commit_free_mib": 13400,
                    "commit_total_mib": 40000,
                    "swap_used_mib": 150,
                    "swap_total_mib": 4096,
                    "cpu_percent": 30.0,
                    "cores_busy": 3,
                    "cores_total": 8,
                    "load_avg_1m": None,
                    "cpu_jobs": ["gliner"],
                    "vram_free_mib": 16000,
                    "vram_total_mib": 24576,
                },
                "processes": [
                    {
                        "pid": 1,
                        "name": "backend",
                        "kind": "backend",
                        "rss_mb": 150.5,
                        "commit_mb": 180.0,
                        "vram_mib": 4000.0,
                        "cpu_percent": 25.0,
                    }
                ],
                "dpc_totals": {"rss_mb": 150.5, "commit_mb": 180.0, "vram_mib": 4000.0},
                "models": [
                    {"kind": "gliner", "name": "g", "location": "vram", "device": "cuda", "ram_mb": None, "vram_mib": 4000.0}
                ],
            },
        ]
    )
    # Monkeypatch take_resource_snapshot cleanly
    orig_take = rs.take_resource_snapshot
    try:
        rs.take_resource_snapshot = lambda: next(snaps)
        with caplog.at_level(logging.INFO, logger=rs.logger.name):
            with pytest.raises(ValueError, match="bad"):
                with rs.log_operation_resources("gliner_pass", "10 texts"):
                    raise ValueError("bad")
    finally:
        rs.take_resource_snapshot = orig_take

    recs = _resource_records(caplog, "gliner_pass")
    assert len(recs) == 2
    before_msg = recs[0].getMessage()
    after_msg = recs[1].getMessage()
    assert "\n" not in before_msg and "\n" not in after_msg
    assert "op=gliner_pass phase=before target=10 texts" in before_msg
    assert "ram_free=10000/32000MiB" in before_msg
    assert "cpu=12.5% cores=2/8" in before_msg
    assert "backend(1):rss=100.0MB,commit=120.0MB,vram=0.0MiB,cpu=12.5%" in before_msg
    assert "op=gliner_pass phase=after target=10 texts outcome=error:ValueError" in after_msg
    assert "delta=(ram_free=-500MiB commit_free=-600MiB swap_used=+50MiB vram_free=-4000MiB dpc_rss=+50.5MB dpc_commit=+60.0MB dpc_vram=+4000.0MiB)" in after_msg

    # Verify asyncio.CancelledError propagates unchanged and logs error:CancelledError
    async def _cancel_test():
        async def _coro():
            async with rs.async_log_operation_resources("sleep", "agent_1"):
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await _coro()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(_cancel_test())
    cancel_recs = _resource_records(caplog, "sleep")
    assert len(cancel_recs) == 2
    assert "outcome=error:CancelledError" in cancel_recs[1].getMessage()


# ---------------------------------------------------------------------------
# 6. Wiring integration tests for ALL 8 operation types + no-op fast paths
# ---------------------------------------------------------------------------


def _stub_snapshot(monkeypatch):
    monkeypatch.setattr(
        rs,
        "take_resource_snapshot",
        lambda: {
            "host": {
                "ram_free_mib": 10000,
                "ram_total_mib": 32000,
                "commit_free_mib": 12000,
                "commit_total_mib": 40000,
                "swap_used_mib": 0,
                "swap_total_mib": 4096,
                "cpu_percent": 10.0,
                "load_avg_1m": None,
                "cpu_jobs": [],
                "vram_free_mib": 20000,
                "vram_total_mib": 24576,
            },
            "processes": [],
            "dpc_totals": {"rss_mb": 100.0, "commit_mb": 120.0, "vram_mib": 0.0},
            "models": [],
        },
    )


def test_wiring_llama_server_start_and_stop_and_noops(monkeypatch, caplog):
    from dpc_client_core.managers.llama_server_supervisor import LlamaServerSupervisor

    _stub_snapshot(monkeypatch)
    sup = LlamaServerSupervisor("test-llama", {"model": "m", "gguf_path": "m.gguf"})

    # No-op fast path: already running -> 0 [RESOURCE] logs
    sup._proc = SimpleNamespace(pid=1234, returncode=None)
    sup.props = {"ok": True}
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        res = asyncio.run(sup._start_if_needed(None))
    assert res == {"ok": True}
    assert _resource_records(caplog, "engine_start") == []

    # Real start path
    sup._proc = None
    sup.props = None
    monkeypatch.setattr("dpc_client_core.managers.llama_server_supervisor.resolve_binary", lambda cfg: Path("llama-server"))
    monkeypatch.setattr(sup, "_clear_unfinished_start", AsyncMock())
    monkeypatch.setattr(sup, "_await_predecessor", AsyncMock())
    monkeypatch.setattr(sup, "_free_the_card", AsyncMock())
    monkeypatch.setattr(sup, "_claim_card", lambda: None)
    monkeypatch.setattr(sup, "_launch_auto_kv", AsyncMock(return_value={"started": True}))
    monkeypatch.setattr(sup, "_launch_pin", lambda launch, fb: launch())
    monkeypatch.setattr(sup, "_launch_unless_left_alone", lambda coro: coro)
    monkeypatch.setattr("dpc_client_core.managers.llama_server_supervisor._free_port", lambda: 18080)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        res = asyncio.run(sup._start_if_needed(None))
    assert res == {"started": True}
    start_recs = _resource_records(caplog, "engine_start")
    assert len(start_recs) == 2
    assert "target=llama-server[test-llama]" in start_recs[0].getMessage()

    # Stop when live -> logs engine_stop
    sup._proc = SimpleNamespace(pid=1234, returncode=None)

    async def _fake_stop_child():
        sup._proc = None

    monkeypatch.setattr(sup, "_stop_child", _fake_stop_child)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(sup.stop())
    stop_recs = _resource_records(caplog, "engine_stop")
    assert len(stop_recs) == 2
    assert "target=llama-server[test-llama]" in stop_recs[0].getMessage()

    # Stop when already stopped -> 0 [RESOURCE] logs
    sup._proc = None
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(sup.stop())
    assert _resource_records(caplog, "engine_stop") == []


def test_wiring_strata_supervisor_start(monkeypatch, caplog, tmp_path):
    from dpc_client_core.managers.strata_supervisor import StrataSupervisor

    _stub_snapshot(monkeypatch)
    sup = StrataSupervisor("test-strata", {"model": "strata", "strata_install_dir": str(tmp_path)})
    monkeypatch.setattr(sup, "install_is_the_pin", lambda: False)
    monkeypatch.setattr(sup, "_clear_unfinished_start", AsyncMock())
    monkeypatch.setattr(sup, "_await_predecessor", AsyncMock())
    monkeypatch.setattr(sup, "_free_the_card", AsyncMock())
    monkeypatch.setattr(sup, "_claim_card", lambda: None)
    monkeypatch.setattr(sup, "python_path", lambda: tmp_path / "python.exe")
    monkeypatch.setattr(sup, "server_script", lambda: tmp_path / "server.py")
    (tmp_path / "python.exe").write_text("", encoding="utf-8")
    (tmp_path / "server.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(sup, "_launch", AsyncMock(return_value={"strata": True}))
    monkeypatch.setattr(sup, "_launch_pin", lambda launch, fb: launch())
    monkeypatch.setattr(sup, "_launch_unless_left_alone", lambda coro: coro)
    monkeypatch.setattr("dpc_client_core.managers.strata_supervisor._free_port", lambda: 18081)

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        res = asyncio.run(sup._start_if_needed(None))
    assert res == {"strata": True}
    recs = _resource_records(caplog, "engine_start")
    assert len(recs) == 2
    assert "target=strata[test-strata]" in recs[0].getMessage()


def test_wiring_music_engine_start_and_stop_and_noops(monkeypatch, caplog, tmp_path):
    from dpc_client_core.music.acestep import AceStepConfig, AceStepServer

    _stub_snapshot(monkeypatch)
    eng = AceStepServer(
        AceStepConfig(binary=tmp_path / "acestep", models_dir=tmp_path / "models"),
        dpc_home=tmp_path,
    )
    eng.card_lease._granted = True
    monkeypatch.setattr(eng, "_running_as_wanted", lambda: False)
    monkeypatch.setattr(eng, "_start_locked", AsyncMock())

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(eng._start_child())
    recs = _resource_records(caplog, "engine_start")
    assert len(recs) == 2
    assert "target=acestep_server[acestep.cpp]" in recs[0].getMessage()

    # Stop when not running -> no-op, 0 [RESOURCE] logs
    eng._proc = None
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        stopped = asyncio.run(eng.stop("ui_stop"))
    assert stopped is False
    assert _resource_records(caplog, "engine_stop") == []

    # Stop when live -> logs engine_stop
    fake_proc = SimpleNamespace(pid=9999, returncode=None)
    eng._proc = fake_proc

    async def _fake_stop_proc(proc, why):
        proc.returncode = 0
        eng._proc = None

    monkeypatch.setattr(eng, "_stop_proc", _fake_stop_proc)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        stopped = asyncio.run(eng.stop("ui_stop"))
    assert stopped is True
    stop_recs = _resource_records(caplog, "engine_stop")
    assert len(stop_recs) == 2
    assert "target=acestep_server[acestep.cpp](ui_stop)" in stop_recs[0].getMessage()


def test_wiring_sleep_pipeline(monkeypatch, caplog, tmp_path):
    from dpc_client_core.dpc_agent import sleep_pipeline as sp

    _stub_snapshot(monkeypatch)
    conv_dir = tmp_path / "conversations" / "agent_1"
    conv_dir.mkdir(parents=True)
    monkeypatch.setattr(sp, "_find_archive_digests", lambda d: [])

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        res = asyncio.run(sp.run_sleep(conv_dir, MagicMock(), agent_id="agent_1"))
    assert res["status"] == "no_new_sessions"
    recs = _resource_records(caplog, "sleep")
    assert len(recs) == 2
    assert "target=agent_1" in recs[0].getMessage()


def test_wiring_knowledge_extraction(monkeypatch, caplog):
    from dpc_client_core.conversation_monitor import ConversationMonitor

    _stub_snapshot(monkeypatch)
    monitor = ConversationMonitor(
        conversation_id="conv-123",
        participants=[{"node_id": "n1", "name": "Alice"}],
        llm_manager=MagicMock(),
    )
    monkeypatch.setattr(monitor, "_detect_conversation_type", lambda: "general")
    monkeypatch.setattr(monitor, "_format_messages_for_analysis", lambda msgs: "hi")
    monkeypatch.setattr(monitor, "_extract_transcriptions_from_history", lambda: "")
    monkeypatch.setattr(monitor, "_infer_inference_settings", lambda: (None, "m", "p"))
    monitor.ai_query_func = AsyncMock(
        return_value={
            "response": '{"topic": "t", "summary": "s", "entries": []}',
            "model": "m",
        }
    )

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        proposal = asyncio.run(monitor._generate_commit_proposal())
    assert proposal.topic == "t"
    recs = _resource_records(caplog, "knowledge_extraction")
    assert len(recs) == 2
    assert "target=conv-123" in recs[0].getMessage()


def test_wiring_embedding_reindex_and_empty_noop(monkeypatch, caplog):
    from dpc_client_core.dpc_agent.indexing_pipeline import bulk_embedding

    _stub_snapshot(monkeypatch)
    fake_provider = MagicMock()

    # Empty list -> zero [RESOURCE] logs
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        with bulk_embedding(fake_provider, [], what="index rebuild"):
            pass
    assert _resource_records(caplog, "embedding_reindex") == []

    # Non-empty list -> before/after logs
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        with bulk_embedding(fake_provider, ["doc1", "doc2"], what="index rebuild"):
            pass
    recs = _resource_records(caplog, "embedding_reindex")
    assert len(recs) == 2
    assert "target=index rebuild (2 texts)" in recs[0].getMessage()


def test_wiring_gliner_pass_and_empty_noop(monkeypatch, caplog, tmp_path):
    from dpc_client_core.dpc_agent import knowledge_graph as kg

    _stub_snapshot(monkeypatch)
    graph = kg.KnowledgeGraph(tmp_path)

    # Empty texts -> zero [RESOURCE] logs
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        assert graph.extract_entities_gliner([]) == []
    assert _resource_records(caplog, "gliner_pass") == []

    # Non-empty texts -> before/after logs
    monkeypatch.setattr(kg, "_get_gliner_model", lambda dev=None: object())
    monkeypatch.setattr(kg, "_gliner_card_client", lambda: None)
    monkeypatch.setattr(
        kg, "_predict_entities", lambda model, card, usable, etypes, n: [{"entity": "Alice", "type": "person"}]
    )

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        out = graph.extract_entities_gliner([{"source_id": "s1", "text": "Alice visited Paris yesterday."}])
    assert len(out) == 1
    recs = _resource_records(caplog, "gliner_pass")
    assert len(recs) == 2
    assert "target=1 texts" in recs[0].getMessage()


def test_wiring_transcription(monkeypatch, caplog):
    from dpc_client_core.providers.whisper_provider import LocalWhisperProvider

    _stub_snapshot(monkeypatch)
    provider = LocalWhisperProvider("w_local", {"model": "openai/whisper-small", "device": "cpu"})
    provider.model_loaded = True
    provider._loaded_device = "cpu"
    monkeypatch.setattr(provider, "_route_for_the_card", AsyncMock(return_value=("cpu", None)))
    monkeypatch.setattr(provider, "_transcribe_loaded", AsyncMock(return_value={"text": "hello"}))

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        res = asyncio.run(provider.transcribe("dummy.wav", purpose="voice_note"))
    assert res == {"text": "hello"}
    recs = _resource_records(caplog, "transcription")
    assert len(recs) == 2
    assert "target=w_local:voice_note" in recs[0].getMessage()


def test_wiring_music_job_and_noop(monkeypatch, caplog, tmp_path):
    from dpc_client_core.music.runner import MusicJobRunner

    _stub_snapshot(monkeypatch)
    runner = MusicJobRunner(
        store=MagicMock(), engines=MagicMock(), library=AsyncMock(), dpc_home=tmp_path
    )

    # Not queued / missing -> 0 [RESOURCE] logs
    monkeypatch.setattr(runner, "_get", AsyncMock(return_value=None))
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(runner.run_job("job-0"))
    assert _resource_records(caplog, "music_job") == []

    # Queued edit job -> logs music_job before/after
    monkeypatch.setattr(
        runner,
        "_get",
        AsyncMock(return_value={"job_id": "job-1", "state": "queued", "type": "edit", "params": {}}),
    )
    monkeypatch.setattr(runner, "runs", lambda job: True)
    monkeypatch.setattr(runner, "_run_edit", AsyncMock())

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(runner.run_job("job-1"))
    recs = _resource_records(caplog, "music_job")
    assert len(recs) == 2
    assert "target=job-1:edit" in recs[0].getMessage()


def test_resource_line_logs_short_window_busy_cores_and_per_process_cpu(monkeypatch, caplog):
    import psutil
    from dpc_client_core.managers import commit_memory as cm

    own_pid = os.getpid()
    engine_pid = own_pid + 20001
    engine_child_pid = own_pid + 20002

    registry = pr.ProcessRegistry(path=None)
    entry = SimpleNamespace(
        pid=engine_pid,
        start_time=555.0,
        launcher="llamacpp_server",
        launcher_kind="subsystem",
    )
    monkeypatch.setattr(registry, "open_entries", lambda: [entry])
    monkeypatch.setattr(pr, "get_registry", lambda: registry)
    monkeypatch.setattr(pr, "probe_identity", lambda pid, st: "same" if pid == engine_pid else "reused")
    monkeypatch.setattr(
        cm,
        "read_free_commit_or_physical",
        lambda: {
            "avail_phys_mib": 16000,
            "total_phys_mib": 32768,
            "avail_page_file_mib": 24000,
            "total_page_file_mib": 40000,
        },
    )
    monkeypatch.setattr(psutil, "swap_memory", lambda: SimpleNamespace(used=64 << 20, total=1024 << 20))
    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: 8)
    monkeypatch.setattr(rs, "read_card_vram_mib", lambda: (18000, 24576))
    monkeypatch.setattr(rs, "read_per_pid_vram_mib", lambda: {own_pid: 0.0, engine_pid: 4000.0})

    cpu_calls = []

    def _frozen_cpu_percent(interval=None, percpu=False):
        cpu_calls.append((interval, percpu))
        assert percpu is True and interval == rs.CPU_SAMPLE_WINDOW_S
        # Three cores >= 50%: 85.0, 60.0, 50.0; mean = 300.0 / 8 = 37.5
        return [85.0, 60.0, 50.0, 49.9, 10.0, 5.0, 0.0, 40.1]

    monkeypatch.setattr(psutil, "cpu_percent", _frozen_cpu_percent)

    class _FrozenProc:
        def __init__(self, pid):
            self.pid = pid
            self._calls = 0

        def oneshot(self):
            class _CM:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *a):
                    return False

            return _CM()

        def children(self, recursive=True):
            return [_FrozenProc(engine_child_pid)] if self.pid == engine_pid else []

        def memory_info(self):
            return SimpleNamespace(rss=128 * 1024 * 1024, private=256 * 1024 * 1024)

        def cpu_percent(self, interval=None):
            assert interval is None
            self._calls += 1
            if self._calls == 1:
                return 0.0  # priming baseline
            if self.pid == own_pid:
                return 80.0  # 80 / 8 = 10.0%
            if self.pid == engine_pid:
                return 160.0  # (160 + 40) / 8 = 25.0%
            if self.pid == engine_child_pid:
                return 40.0
            raise AssertionError(f"Unexpected pid {self.pid}")

    monkeypatch.setattr(psutil, "Process", _FrozenProc)
    sleep_calls = []
    monkeypatch.setattr(rs.time, "sleep", lambda s: sleep_calls.append(s))

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        with rs.log_operation_resources("embed", "batch"):
            pass

    assert sleep_calls == []  # Coordinated window relies on psutil's per-core window once
    assert len(cpu_calls) == 2
    recs = _resource_records(caplog, "embed")
    assert len(recs) == 2
    msg = recs[0].getMessage()
    assert "cpu=37.5% cores=3/8" in msg
    assert f"backend({own_pid}):rss=128.0MB,commit=256.0MB,vram=0.0MiB,cpu=10.0%" in msg
    assert f"llamacpp_server({engine_pid}):rss=256.0MB,commit=512.0MB,vram=4000.0MiB,cpu=25.0%" in msg


def test_resource_line_survives_per_core_failure(monkeypatch, caplog):
    import psutil

    monkeypatch.setattr(psutil, "swap_memory", lambda: SimpleNamespace(used=0, total=1024 << 20))
    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: 8)
    monkeypatch.setattr(rs, "read_card_vram_mib", lambda: (None, None))
    monkeypatch.setattr(rs, "read_per_pid_vram_mib", lambda: None)

    def _failing_percpu(interval=None, percpu=False):
        if percpu:
            raise RuntimeError("percpu unsupported")
        return 22.5

    monkeypatch.setattr(psutil, "cpu_percent", _failing_percpu)

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        with rs.log_operation_resources("percpu_fallback", "t1"):
            pass

    recs = _resource_records(caplog, "percpu_fallback")
    assert len(recs) == 2
    assert "cpu=22.5% cores=?/8" in recs[0].getMessage()
    assert "cpu=22.5% cores=?/8" in recs[1].getMessage()

    # Adjacent: both percpu=True and scalar cpu_percent raise, and cpu_count fails
    caplog.clear()
    monkeypatch.setattr(
        psutil,
        "cpu_percent",
        lambda interval=None, percpu=False: (_ for _ in ()).throw(RuntimeError("all cpu failed")),
    )
    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: (_ for _ in ()).throw(RuntimeError("no count")))
    monkeypatch.setattr(rs.time, "sleep", lambda s: None)

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        with rs.log_operation_resources("percpu_total_fail", "t2"):
            pass

    recs_all_fail = _resource_records(caplog, "percpu_total_fail")
    assert len(recs_all_fail) == 2
    assert "cpu=?% cores=?/?" in recs_all_fail[0].getMessage()
    assert "phase=after" in recs_all_fail[1].getMessage() and "outcome=ok" in recs_all_fail[1].getMessage()


def test_async_resource_snapshot_does_not_block_event_loop_and_sync_worker_works(monkeypatch, caplog):
    import psutil

    monkeypatch.setattr(psutil, "swap_memory", lambda: SimpleNamespace(used=0, total=1024 << 20))
    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: 2)
    monkeypatch.setattr(rs, "read_card_vram_mib", lambda: (None, None))
    monkeypatch.setattr(rs, "read_per_pid_vram_mib", lambda: None)

    in_window = threading.Event()
    release_window = threading.Event()
    use_gate = [True]

    def _blocked_window_cpu_percent(interval=None, percpu=False):
        assert interval == rs.CPU_SAMPLE_WINDOW_S and percpu is True
        if use_gate[0]:
            in_window.set()
            assert release_window.wait(2.0), "sibling coroutine never ran on event loop during snapshot"
            in_window.clear()
            release_window.clear()
        return [80.0, 20.0]  # 1 busy core / 2 total

    monkeypatch.setattr(psutil, "cpu_percent", _blocked_window_cpu_percent)

    async def _run_async():
        ticks = 0
        done = False

        async def _ticker():
            nonlocal ticks
            while not done:
                if in_window.is_set():
                    ticks += 1
                    release_window.set()
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(_ticker())
        try:
            async with rs.async_log_operation_resources("async_offload", "loop"):
                await asyncio.sleep(0.02)
        finally:
            done = True
            await ticker_task
        return ticks

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        ticks = asyncio.run(_run_async())

    assert ticks >= 2  # Loop ticked freely during BOTH before and after snapshots
    recs = _resource_records(caplog, "async_offload")
    assert len(recs) == 2
    assert "cores=1/2" in recs[0].getMessage()
    assert "cores=1/2" in recs[1].getMessage() and "outcome=ok" in recs[1].getMessage()

    # Adjacent 1: external task.cancel() inside async_log_operation_resources still logs outcome=error:CancelledError
    use_gate[0] = False
    caplog.clear()

    async def _cancel_external():
        started = asyncio.Event()

        async def _target():
            async with rs.async_log_operation_resources("async_cancel_ext", "loop"):
                started.set()
                await asyncio.sleep(5.0)

        t = asyncio.create_task(_target())
        await started.wait()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        asyncio.run(_cancel_external())
    cancel_recs = _resource_records(caplog, "async_cancel_ext")
    assert len(cancel_recs) == 2
    assert "outcome=error:CancelledError" in cancel_recs[1].getMessage()

    # Adjacent 2: synchronous log_operation_resources inside a plain worker thread
    caplog.clear()

    def _sync_worker():
        with rs.log_operation_resources("sync_worker_op", "thread"):
            pass

    wt = threading.Thread(target=_sync_worker)
    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        wt.start()
        wt.join(timeout=5.0)
    sync_recs = _resource_records(caplog, "sync_worker_op")
    assert len(sync_recs) == 2
    assert "cores=1/2" in sync_recs[0].getMessage()
    assert "procs=[" in sync_recs[1].getMessage() and "cpu=" in sync_recs[1].getMessage()
