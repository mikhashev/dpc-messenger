"""Before/after host and DPC resource observability (read-only, zero subprocesses).

Provides point-in-time snapshots and structured ``[RESOURCE]`` log lines around
heavy backend operations without modifying any card-queue, slot-queue, or
admission rules.

Stdlib-only at import time (``psutil``, ``ctypes``, and sibling DPC modules are
loaded lazily when read). Every reader is defensive and never raises or spawns
``device_probe`` subprocesses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import sys
import threading
import time
import weakref
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
_NVML_SUCCESS = 0
_NVML_LOCK = threading.Lock()
_NVML_LIBRARIES: Dict[str, Any] = {}

# Re-entrant: a coroutine dropped mid-way is closed by the garbage collector on whatever runs
# then, so its `async_log_operation_resources` exit can take a snapshot from inside this very
# read (seen 2026-12-12: a supervisor's stop finalised inside psutil.cpu_percent, which held a
# plain Lock and hung the thread for good).
_CPU_LOCK = threading.RLock()
_CPU_SAMPLE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)
_cpu_primed = False
_last_cpu_sample_at: Optional[float] = None
_cpu_sample_seq = 0
CORE_BUSY_THRESHOLD_PCT = 50.0

_PROC_CPU_LOCK = threading.RLock()  # re-entrant for the same reason as _CPU_LOCK
_PROC_CPU_HANDLES: Dict[Tuple[int, Optional[float]], Any] = {}


def _sanitize_token(value: Any) -> str:
    """Keep formatted log tokens single-line."""
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def module_tensor_mb(module: Any) -> Optional[float]:
    """Return total tensor bytes (parameters + buffers) of a PyTorch-like module in MB, or None."""
    if module is None:
        return None
    try:
        has_accessor = False
        total_bytes = 0
        for accessor_name in ("parameters", "buffers"):
            accessor = getattr(module, accessor_name, None)
            if not callable(accessor):
                continue
            has_accessor = True
            for tensor in accessor():
                total_bytes += int(tensor.numel()) * int(tensor.element_size())
        if not has_accessor:
            return None
        return round(total_bytes / _MB, 1)
    except Exception:
        return None


def _get_nvml_library(library: str) -> Any:
    """Load and initialize an NVML shared library once per library name; never raises."""
    with _NVML_LOCK:
        if library in _NVML_LIBRARIES:
            return _NVML_LIBRARIES[library]
        lib = None
        try:
            import ctypes

            candidate = ctypes.CDLL(library)
            init = getattr(candidate, "nvmlInit_v2", None) or getattr(candidate, "nvmlInit", None)
            if init is not None and init() == _NVML_SUCCESS:
                lib = candidate
        except Exception:
            lib = None
        _NVML_LIBRARIES[library] = lib
        return lib


def _read_nvml_vram_mib(library: str) -> Tuple[Optional[int], Optional[int]]:
    """Query device 0 free and total VRAM in MiB via NVML ctypes, or (None, None)."""
    lib = _get_nvml_library(library)
    if lib is None:
        return None, None
    try:
        import ctypes

        class _NvmlMemory(ctypes.Structure):
            _fields_ = [
                ("total", ctypes.c_ulonglong),
                ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong),
            ]

        get_handle = getattr(lib, "nvmlDeviceGetHandleByIndex_v2", None) or getattr(
            lib, "nvmlDeviceGetHandleByIndex", None
        )
        get_mem = getattr(lib, "nvmlDeviceGetMemoryInfo", None)
        if get_handle is None or get_mem is None:
            return None, None
        handle = ctypes.c_void_p()
        if get_handle(ctypes.c_uint(0), ctypes.byref(handle)) != _NVML_SUCCESS:
            return None, None
        mem = _NvmlMemory()
        if get_mem(handle, ctypes.byref(mem)) != _NVML_SUCCESS:
            return None, None
        return int(mem.free) >> 20, int(mem.total) >> 20
    except Exception:
        return None, None


def _read_cached_commit_memory_vram() -> Tuple[Optional[int], Optional[int]]:
    """Read already-cached VRAM from commit_memory without ever triggering nvidia-smi."""
    cm = sys.modules.get("dpc_client_core.managers.commit_memory")
    if cm is None:
        return None, None
    try:
        read_at, _ = cm.vram_reading_age()
        if read_at is None:
            return None, None
        with cm._vram_reading_lock:
            return cm._vram_reading.get("free"), cm._vram_reading.get("total")
    except Exception:
        return None, None


def read_card_vram_mib() -> Tuple[Optional[int], Optional[int]]:
    """Return ``(free_mib, total_mib)`` for GPU 0 without spawning subprocesses."""
    try:
        platform = sys.platform
        if platform == "win32":
            free, total = _read_nvml_vram_mib("nvml.dll")
            if free is not None or total is not None:
                return free, total
        elif platform.startswith("linux"):
            free, total = _read_nvml_vram_mib("libnvidia-ml.so.1")
            if free is not None or total is not None:
                return free, total
        return _read_cached_commit_memory_vram()
    except Exception:
        return None, None


def read_per_pid_vram_mib() -> Optional[Dict[int, float]]:
    """Return ``{pid: vram_mib}`` via PDH (Windows) or NVML (Linux), or None."""
    try:
        platform = sys.platform
        if platform == "win32":
            from . import process_registry

            return process_registry.read_vram_windows()
        if platform.startswith("linux"):
            from . import process_registry

            return process_registry.read_vram_nvml()
    except Exception:
        return None
    return None


def _read_cpu_cores() -> Tuple[Optional[float], Optional[int], Optional[int], Optional[float]]:
    """Return `(cpu_percent, cores_busy, cores_total, cpu_window_s)` without blocking."""
    global _cpu_primed, _last_cpu_sample_at, _cpu_sample_seq
    try:
        import psutil
    except Exception:
        return None, None, None, None

    cores_total: Optional[int] = None
    with _CPU_LOCK:
        now = time.monotonic()
        elapsed = (
            round(max(0.0, now - _last_cpu_sample_at), 1)
            if _last_cpu_sample_at is not None
            else None
        )
        try:
            per_cpu = psutil.cpu_percent(interval=None, percpu=True)
            if isinstance(per_cpu, (list, tuple)) and per_cpu:
                cores_total = len(per_cpu)
                _last_cpu_sample_at = now
                _cpu_sample_seq += 1
                if not _cpu_primed:
                    _cpu_primed = True
                    return None, None, cores_total, None
                vals = [float(v) for v in per_cpu]
                cores_busy = sum(1 for v in vals if v >= CORE_BUSY_THRESHOLD_PCT)
                cpu_percent = round(sum(vals) / cores_total, 1)
                return cpu_percent, cores_busy, cores_total, elapsed
        except Exception:
            pass

        try:
            raw_count = psutil.cpu_count(logical=True)
            cores_total = int(raw_count) if raw_count else None
        except Exception:
            cores_total = None

        try:
            pct = psutil.cpu_percent(interval=None)
            if pct is not None:
                _last_cpu_sample_at = now
                _cpu_sample_seq += 1
                if not _cpu_primed:
                    _cpu_primed = True
                    return None, None, cores_total, None
                return round(float(pct), 1), None, cores_total, elapsed
        except Exception:
            pass

    return None, None, cores_total, None


def _extract_finite_per_cpu(raw: Any) -> Optional[Tuple[float, ...]]:
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    vals = []
    for item in raw:
        if isinstance(item, bool):
            return None
        num = float(item)
        if not math.isfinite(num):
            return None
        vals.append(num)
    return tuple(vals)


async def sample_primed_cpu_cores(
    *,
    window_s: float = 0.2,
    sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    psutil_module: Optional[Any] = None,
) -> Dict[str, Any]:
    """Prime per-CPU counters and sample free/busy cores over a serialized async window."""
    global _cpu_primed, _last_cpu_sample_at, _cpu_sample_seq
    failed = {
        "ok": False,
        "cpu_percent": None,
        "cores_busy": None,
        "cores_free": None,
        "cores_total": None,
        "window_s": None,
    }
    ps = psutil_module
    if ps is None:
        try:
            import psutil as _psutil

            ps = _psutil
        except Exception:
            return failed

    loop = asyncio.get_running_loop()
    sample_lock = _CPU_SAMPLE_LOCKS.get(loop)
    if sample_lock is None:
        sample_lock = asyncio.Lock()
        _CPU_SAMPLE_LOCKS[loop] = sample_lock

    async with sample_lock:
        try:
            # Retry once if an uncoordinated `[RESOURCE]` `_read_cpu_cores()` snapshot resets
            # psutil's baseline mid-sleep; if interrupted again, report the actual elapsed span.
            for attempt in range(2):
                with _CPU_LOCK:
                    primed = ps.cpu_percent(interval=None, percpu=True)
                    if _extract_finite_per_cpu(primed) is None:
                        return failed
                    t0 = time.monotonic()
                    _cpu_primed = True
                    _last_cpu_sample_at = t0
                    _cpu_sample_seq += 1
                    seq0 = _cpu_sample_seq

                if window_s > 0:
                    await (sleep or asyncio.sleep)(window_s)

                with _CPU_LOCK:
                    interrupted = (_cpu_sample_seq != seq0) or (_last_cpu_sample_at != t0)
                    if interrupted and attempt == 0 and window_s > 0:
                        continue
                    baseline = (
                        _last_cpu_sample_at
                        if (interrupted and _last_cpu_sample_at is not None)
                        else t0
                    )
                    measured = ps.cpu_percent(interval=None, percpu=True)
                    vals = _extract_finite_per_cpu(measured)
                    if vals is None:
                        return failed
                    t1 = time.monotonic()
                    _cpu_primed = True
                    _last_cpu_sample_at = t1
                    _cpu_sample_seq += 1

                cores_total = len(vals)
                cores_busy = sum(1 for v in vals if v >= CORE_BUSY_THRESHOLD_PCT)
                return {
                    "ok": True,
                    "cpu_percent": round(sum(vals) / cores_total, 1),
                    "cores_busy": cores_busy,
                    "cores_free": cores_total - cores_busy,
                    "cores_total": cores_total,
                    "window_s": round(max(0.0, t1 - baseline), 2),
                }
        except Exception:
            return failed
    return failed


def _read_swap_mib() -> Tuple[Optional[int], Optional[int]]:
    try:
        import psutil

        swap = psutil.swap_memory()
        return int(swap.used) >> 20, int(swap.total) >> 20
    except Exception:
        return None, None


def read_host_resources(
    card_vram_reader: Optional[Callable[[], Tuple[Optional[int], Optional[int]]]] = None,
) -> Dict[str, Any]:
    """Read host RAM, Windows commit, swap, CPU cores/load, loadavg, active CPU jobs, and card VRAM."""
    ram_free_mib = ram_total_mib = commit_free_mib = commit_total_mib = None
    try:
        from .managers.commit_memory import read_free_commit_or_physical

        mem = read_free_commit_or_physical()
        if isinstance(mem, dict):
            ram_free_mib = mem.get("avail_phys_mib")
            ram_total_mib = mem.get("total_phys_mib")
            commit_free_mib = mem.get("avail_page_file_mib")
            commit_total_mib = mem.get("total_page_file_mib")
    except Exception:
        pass

    swap_used_mib, swap_total_mib = _read_swap_mib()
    cpu_percent, cores_busy, cores_total, cpu_window_s = _read_cpu_cores()

    load_avg_1m: Optional[float] = None
    if os.name != "nt" and hasattr(os, "getloadavg"):
        try:
            load_avg_1m = round(float(os.getloadavg()[0]), 2)
        except Exception:
            load_avg_1m = None

    cpu_jobs: List[str] = []
    cpu_work_mod = sys.modules.get("dpc_client_core.cpu_work")
    if cpu_work_mod is not None:
        try:
            cpu_jobs = sorted(cpu_work_mod.computing_now())
        except Exception:
            cpu_jobs = []

    vram_free_mib = vram_total_mib = None
    try:
        reader = card_vram_reader or read_card_vram_mib
        vram_free_mib, vram_total_mib = reader()
    except Exception:
        vram_free_mib = vram_total_mib = None

    return {
        "ram_free_mib": ram_free_mib,
        "ram_total_mib": ram_total_mib,
        "commit_free_mib": commit_free_mib,
        "commit_total_mib": commit_total_mib,
        "swap_used_mib": swap_used_mib,
        "swap_total_mib": swap_total_mib,
        "cpu_percent": cpu_percent,
        "cores_busy": cores_busy,
        "cores_total": cores_total,
        "cpu_window_s": cpu_window_s,
        "load_avg_1m": load_avg_1m,
        "cpu_jobs": cpu_jobs,
        "vram_free_mib": vram_free_mib,
        "vram_total_mib": vram_total_mib,
    }


def _read_proc_mem(proc: Any) -> Tuple[Optional[int], Optional[int]]:
    """Return ``(rss_bytes, private_bytes_or_none)`` for one psutil Process."""
    with proc.oneshot():
        info = proc.memory_info()
        rss = int(info.rss)
        private = getattr(info, "private", None)
        return rss, (int(private) if private is not None else None)


def _sample_proc_cpu_delta(proc: Any, seen_keys: set) -> Optional[float]:
    """Return non-blocking `proc.cpu_percent(interval=None)` delta since last sample, or None on prime."""
    try:
        ct = proc.create_time()
        create_time: Optional[float] = float(ct) if ct is not None else None
    except Exception:
        create_time = None

    key = (proc.pid, create_time)
    seen_keys.add(key)
    with _PROC_CPU_LOCK:
        cached = _PROC_CPU_HANDLES.get(key)
        if cached is not None and type(cached) is type(proc):
            try:
                pct = cached.cpu_percent(interval=None)
                return float(pct) if pct is not None else None
            except Exception:
                _PROC_CPU_HANDLES.pop(key, None)
                return None
        try:
            proc.cpu_percent(interval=None)
            _PROC_CPU_HANDLES[key] = proc
        except Exception:
            pass
        return None


def _sum_optional(items: Sequence[Dict[str, Any]], key: str) -> Optional[float]:
    values = [item[key] for item in items if item.get(key) is not None]
    if not values:
        return None
    return round(sum(values), 1)


def read_dpc_processes(
    per_pid_vram_reader: Optional[Callable[[], Optional[Dict[int, float]]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[float]]]:
    """Read live RSS, commit, VRAM, and non-blocking CPU% delta for backend and open ProcessRegistry entries."""
    per_pid_vram: Optional[Dict[int, float]] = None
    try:
        per_pid_vram = (per_pid_vram_reader or read_per_pid_vram_mib)()
    except Exception:
        per_pid_vram = None

    processes: List[Dict[str, Any]] = []
    own_pid = os.getpid()

    try:
        import psutil
    except Exception:
        return processes, {"rss_mb": None, "commit_mb": None, "vram_mib": None}

    try:
        raw_cores = psutil.cpu_count(logical=True)
        logical_cores = max(1, int(raw_cores)) if raw_cores else max(1, os.cpu_count() or 1)
    except Exception:
        logical_cores = max(1, os.cpu_count() or 1)

    seen_cpu_keys: set = set()

    # Backend's own process only (never its children, so registry entries are not double-counted).
    own_rss_mb: Optional[float] = None
    own_commit_mb: Optional[float] = None
    own_cpu_pct: Optional[float] = None
    try:
        own_proc = psutil.Process(own_pid)
        rss_b, priv_b = _read_proc_mem(own_proc)
        if rss_b is not None:
            own_rss_mb = round(rss_b / _MB, 1)
        if priv_b is not None:
            own_commit_mb = round(priv_b / _MB, 1)
        raw_cpu = _sample_proc_cpu_delta(own_proc, seen_cpu_keys)
        if raw_cpu is not None:
            own_cpu_pct = round(raw_cpu / logical_cores, 1)
    except Exception:
        pass
    own_vram = (
        round(float(per_pid_vram[own_pid]), 1)
        if per_pid_vram and own_pid in per_pid_vram
        else None
    )
    processes.append(
        {
            "pid": own_pid,
            "name": "backend",
            "kind": "backend",
            "rss_mb": own_rss_mb,
            "commit_mb": own_commit_mb,
            "vram_mib": own_vram,
            "cpu_percent": own_cpu_pct,
        }
    )

    try:
        from . import process_registry

        entries = process_registry.get_registry().open_entries()
    except Exception:
        entries = []

    for entry in entries:
        try:
            if process_registry.probe_identity(entry.pid, entry.start_time) != "same":
                continue
            root = psutil.Process(entry.pid)
        except Exception:
            continue

        try:
            children = root.children(recursive=True)
        except Exception:
            children = []

        seen_pids = set()
        tree_pids: List[int] = []
        total_rss = 0
        total_commit = 0
        total_cpu = 0.0
        saw_rss = False
        saw_commit = False
        saw_cpu = False
        for proc in [root] + list(children):
            try:
                p_pid = proc.pid
                if p_pid == own_pid or p_pid in seen_pids:
                    continue
                seen_pids.add(p_pid)
                rss_b, priv_b = _read_proc_mem(proc)
                tree_pids.append(p_pid)
                if rss_b is not None:
                    total_rss += rss_b
                    saw_rss = True
                if priv_b is not None:
                    total_commit += priv_b
                    saw_commit = True
                proc_cpu = _sample_proc_cpu_delta(proc, seen_cpu_keys)
                if proc_cpu is not None:
                    total_cpu += proc_cpu
                    saw_cpu = True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except Exception:
                continue

        if not tree_pids:
            continue

        entry_vram = (
            round(sum(float(per_pid_vram.get(p_pid, 0.0)) for p_pid in tree_pids), 1)
            if per_pid_vram is not None
            else None
        )
        processes.append(
            {
                "pid": entry.pid,
                "name": entry.launcher,
                "kind": entry.launcher_kind,
                "rss_mb": round(total_rss / _MB, 1) if saw_rss else None,
                "commit_mb": round(total_commit / _MB, 1) if saw_commit else None,
                "vram_mib": entry_vram,
                "cpu_percent": round(total_cpu / logical_cores, 1) if saw_cpu else None,
            }
        )

    with _PROC_CPU_LOCK:
        for stale_key in list(_PROC_CPU_HANDLES):
            if stale_key not in seen_cpu_keys:
                del _PROC_CPU_HANDLES[stale_key]

    dpc_totals = {
        "rss_mb": _sum_optional(processes, "rss_mb"),
        "commit_mb": _sum_optional(processes, "commit_mb"),
        "vram_mib": _sum_optional(processes, "vram_mib"),
    }
    return processes, dpc_totals


def _collect_in_process_models() -> List[Dict[str, Any]]:
    models: List[Dict[str, Any]] = []
    inspectors = (
        ("dpc_client_core.providers.whisper_provider", "loaded_whisper_models"),
        ("dpc_client_core.dpc_agent.memory", "loaded_embedding_models"),
        ("dpc_client_core.dpc_agent.knowledge_graph", "loaded_gliner_models"),
    )
    for mod_name, fn_name in inspectors:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            continue
        try:
            items = fn()
            if items:
                models.extend(items)
        except Exception:
            continue
    return models


def read_loaded_models(
    dpc_processes: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Inspect loaded in-process and supervised out-of-process models without importing ML modules."""
    models = _collect_in_process_models()

    proc_by_pid = {
        p["pid"]: p for p in (dpc_processes or ()) if p.get("pid") is not None
    }
    matched_pids = set()

    for entry in models:
        if entry.get("in_process"):
            continue
        pid = entry.get("pid")
        if pid is None:
            continue
        matched_pids.add(pid)
        proc_info = proc_by_pid.get(pid)
        if proc_info is not None:
            vram_mib = proc_info.get("vram_mib")
            rss_mb = proc_info.get("rss_mb")
            if entry.get("ram_mb") is None and rss_mb is not None:
                entry["ram_mb"] = rss_mb
            if entry.get("vram_mib") is None and vram_mib is not None:
                entry["vram_mib"] = vram_mib
            if vram_mib is not None and vram_mib > 0:
                entry["location"] = "vram"

    sup_mod = sys.modules.get("dpc_client_core.managers.llama_server_supervisor")
    if sup_mod is not None:
        try:
            supervisors = list(getattr(sup_mod, "_SUPERVISORS", ()))
        except Exception:
            supervisors = []
        for sup in supervisors:
            try:
                proc = getattr(sup, "_proc", None)
                if proc is None or getattr(proc, "returncode", None) is not None:
                    continue
                pid = getattr(proc, "pid", None)
                proc_info = proc_by_pid.get(pid)
                vram_mib = proc_info.get("vram_mib") if proc_info else None
                rss_mb = proc_info.get("rss_mb") if proc_info else None
                try:
                    on_card = bool(getattr(sup, "on_the_card", lambda: False)())
                except Exception:
                    on_card = False
                location = "vram" if (vram_mib is not None and vram_mib > 0) or on_card else "ram"
                cfg = getattr(sup, "config", None) or {}
                model_name = cfg.get("model") or getattr(sup, "alias", "?")
                if pid is not None:
                    matched_pids.add(pid)
                models.append(
                    {
                        "kind": getattr(sup, "ENGINE", "engine"),
                        "name": getattr(sup, "alias", "?"),
                        "model": model_name,
                        "location": location,
                        "device": "gpu" if location == "vram" else "cpu",
                        "in_process": False,
                        "ram_mb": rss_mb,
                        "vram_mib": vram_mib,
                        "pid": pid,
                    }
                )
            except Exception:
                continue

    if dpc_processes:
        try:
            from . import process_registry

            engines = process_registry.ENGINES
        except Exception:
            engines = ("strata", "llamacpp_server", "acestep_server", "yue2_server", "audiocpp_server",
                       "comfyui_server")
        tracked = set(engines) | {"model_child"}
        for proc in dpc_processes:
            name = proc.get("name")
            pid = proc.get("pid")
            if name in tracked and pid not in matched_pids:
                vram_mib = proc.get("vram_mib")
                location = "vram" if (vram_mib is not None and vram_mib > 0) else "ram"
                models.append(
                    {
                        "kind": name,
                        "name": name,
                        "model": name,
                        "location": location,
                        "device": "gpu" if location == "vram" else "cpu",
                        "in_process": False,
                        "ram_mb": proc.get("rss_mb"),
                        "vram_mib": vram_mib,
                        "pid": pid,
                    }
                )

    return models


def take_resource_snapshot(
    *,
    host_reader: Optional[Callable[[], Dict[str, Any]]] = None,
    processes_reader: Optional[Callable[[], Tuple[List[Dict[str, Any]], Dict[str, Optional[float]]]]] = None,
    models_reader: Optional[Callable[[Optional[Sequence[Dict[str, Any]]]], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Capture a complete host + DPC process + loaded model snapshot. Never raises."""
    try:
        host = (host_reader or read_host_resources)()
    except Exception:
        host = {}
    try:
        processes, dpc_totals = (processes_reader or read_dpc_processes)()
    except Exception:
        processes, dpc_totals = [], {}
    try:
        models = (models_reader or read_loaded_models)(processes)
    except Exception:
        models = []
    return {
        "host": host if isinstance(host, dict) else {},
        "processes": list(processes) if processes else [],
        "dpc_totals": dpc_totals if isinstance(dpc_totals, dict) else {},
        "models": list(models) if models else [],
    }


def _diff_field(
    before: Dict[str, Any], after: Dict[str, Any], key: str, *, ndigits: Optional[int] = None
) -> Optional[float]:
    b_val = before.get(key)
    a_val = after.get(key)
    if b_val is None or a_val is None:
        return None
    diff = a_val - b_val
    return round(diff, ndigits) if ndigits is not None else diff


def compute_resource_deltas(
    before: Dict[str, Any], after: Dict[str, Any]
) -> Dict[str, Optional[float]]:
    """Compute numeric before->after deltas for host and DPC totals."""
    b_host = before.get("host") or {}
    a_host = after.get("host") or {}
    b_tot = before.get("dpc_totals") or {}
    a_tot = after.get("dpc_totals") or {}
    return {
        "ram_free_mib": _diff_field(b_host, a_host, "ram_free_mib"),
        "commit_free_mib": _diff_field(b_host, a_host, "commit_free_mib"),
        "swap_used_mib": _diff_field(b_host, a_host, "swap_used_mib"),
        "vram_free_mib": _diff_field(b_host, a_host, "vram_free_mib"),
        "dpc_rss_mb": _diff_field(b_tot, a_tot, "rss_mb", ndigits=1),
        "dpc_commit_mb": _diff_field(b_tot, a_tot, "commit_mb", ndigits=1),
        "dpc_vram_mib": _diff_field(b_tot, a_tot, "vram_mib", ndigits=1),
    }


def _fmt_num(value: Any, *, digits: Optional[int] = None) -> str:
    if value is None:
        return "?"
    if digits is not None:
        return f"{float(value):.{digits}f}"
    return str(value)


def _fmt_delta(value: Any, *, digits: Optional[int] = None) -> str:
    if value is None:
        return "?"
    if digits is not None:
        return f"{float(value):+.{digits}f}"
    return f"{value:+}"


def format_resource_line(
    op: str,
    phase: str,
    snapshot: Dict[str, Any],
    *,
    target: str = "",
    outcome: Optional[str] = None,
    elapsed_s: Optional[float] = None,
    deltas: Optional[Dict[str, Optional[float]]] = None,
) -> str:
    """Format a single-line structured ``[RESOURCE]`` log line."""
    host = snapshot.get("host") or {}
    totals = snapshot.get("dpc_totals") or {}
    processes = snapshot.get("processes") or ()
    models = snapshot.get("models") or ()

    parts = [f"[RESOURCE] op={_sanitize_token(op)} phase={_sanitize_token(phase)}"]
    if target:
        parts.append(f"target={_sanitize_token(target)}")
    if phase == "after":
        if outcome is not None:
            parts.append(f"outcome={_sanitize_token(outcome)}")
        if elapsed_s is not None:
            parts.append(f"elapsed={elapsed_s:.2f}s")

    parts.append(
        f"ram_free={_fmt_num(host.get('ram_free_mib'))}/{_fmt_num(host.get('ram_total_mib'))}MiB"
    )
    parts.append(
        f"commit_free={_fmt_num(host.get('commit_free_mib'))}/{_fmt_num(host.get('commit_total_mib'))}MiB"
    )
    parts.append(
        f"swap_used={_fmt_num(host.get('swap_used_mib'))}/{_fmt_num(host.get('swap_total_mib'))}MiB"
    )
    parts.append(f"cpu={_fmt_num(host.get('cpu_percent'), digits=1)}%")
    parts.append(f"cores={_fmt_num(host.get('cores_busy'))}/{_fmt_num(host.get('cores_total'))}")
    win_s = host.get("cpu_window_s")
    if win_s is not None:
        parts.append(f"cpu_window=since_last({float(win_s):.1f}s)")
    else:
        parts.append("cpu_window=since_last")
    if host.get("load_avg_1m") is not None:
        parts.append(f"load1m={_fmt_num(host.get('load_avg_1m'), digits=2)}")

    cpu_jobs = host.get("cpu_jobs") or []
    jobs_text = ",".join(_sanitize_token(j) for j in cpu_jobs) if cpu_jobs else "none"
    parts.append(f"cpu_jobs={jobs_text}")
    parts.append(
        f"vram_free={_fmt_num(host.get('vram_free_mib'))}/{_fmt_num(host.get('vram_total_mib'))}MiB"
    )
    parts.append(
        "dpc_total=("
        f"rss={_fmt_num(totals.get('rss_mb'), digits=1)}MB "
        f"commit={_fmt_num(totals.get('commit_mb'), digits=1)}MB "
        f"vram={_fmt_num(totals.get('vram_mib'), digits=1)}MiB)"
    )

    proc_items = []
    for p in processes:
        proc_items.append(
            f"{_sanitize_token(p.get('name', '?'))}({p.get('pid', '?')}):"
            f"rss={_fmt_num(p.get('rss_mb'), digits=1)}MB,"
            f"commit={_fmt_num(p.get('commit_mb'), digits=1)}MB,"
            f"vram={_fmt_num(p.get('vram_mib'), digits=1)}MiB,"
            f"cpu={_fmt_num(p.get('cpu_percent'), digits=1)}%"
        )
    parts.append(f"procs=[{'; '.join(proc_items)}]")

    model_items = []
    for m in models:
        model_items.append(
            f"{_sanitize_token(m.get('kind', '?'))}:{_sanitize_token(m.get('name', '?'))}"
            f"@{_sanitize_token(m.get('location', '?'))}"
            f"({_sanitize_token(m.get('device', '?'))},"
            f"ram={_fmt_num(m.get('ram_mb'), digits=1)}MB,"
            f"vram={_fmt_num(m.get('vram_mib'), digits=1)}MiB)"
        )
    parts.append(f"models=[{'; '.join(model_items)}]")

    if deltas is not None:
        parts.append(
            "delta=("
            f"ram_free={_fmt_delta(deltas.get('ram_free_mib'))}MiB "
            f"commit_free={_fmt_delta(deltas.get('commit_free_mib'))}MiB "
            f"swap_used={_fmt_delta(deltas.get('swap_used_mib'))}MiB "
            f"vram_free={_fmt_delta(deltas.get('vram_free_mib'))}MiB "
            f"dpc_rss={_fmt_delta(deltas.get('dpc_rss_mb'), digits=1)}MB "
            f"dpc_commit={_fmt_delta(deltas.get('dpc_commit_mb'), digits=1)}MB "
            f"dpc_vram={_fmt_delta(deltas.get('dpc_vram_mib'), digits=1)}MiB)"
        )

    return " ".join(parts)


def _log_before(op: str, target: str) -> Tuple[Optional[Dict[str, Any]], float]:
    before: Optional[Dict[str, Any]] = None
    try:
        before = take_resource_snapshot()
        logger.info(format_resource_line(op, "before", before, target=target))
    except Exception:
        pass
    return before, time.monotonic()


def _log_after(
    op: str,
    target: str,
    before: Optional[Dict[str, Any]],
    t0: float,
    outcome: str,
) -> None:
    try:
        elapsed_s = time.monotonic() - t0
        after = take_resource_snapshot()
        deltas = compute_resource_deltas(before, after) if before is not None else None
        logger.info(
            format_resource_line(
                op,
                "after",
                after,
                target=target,
                outcome=outcome,
                elapsed_s=elapsed_s,
                deltas=deltas,
            )
        )
    except Exception:
        pass


@contextlib.contextmanager
def log_operation_resources(op: str, target: str = ""):
    """Log before/after host and DPC resource snapshots around a synchronous operation."""
    before, t0 = _log_before(op, target)
    outcome = "ok"
    try:
        yield
    except BaseException as exc:
        outcome = f"error:{type(exc).__name__}"
        raise
    finally:
        _log_after(op, target, before, t0, outcome)


@contextlib.asynccontextmanager
async def async_log_operation_resources(op: str, target: str = ""):
    """Log before/after host and DPC resource snapshots around an async operation."""
    before, t0 = _log_before(op, target)
    outcome = "ok"
    try:
        yield
    except BaseException as exc:
        outcome = f"error:{type(exc).__name__}"
        raise
    finally:
        _log_after(op, target, before, t0, outcome)
