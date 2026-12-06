"""Pre-start host RAM, Windows commit, and primed CPU core check for local engines."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence, Tuple

from .. import resource_snapshot
from .commit_memory import read_free_commit_or_physical

logger = logging.getLogger(__name__)

DEFAULT_MIN_FREE_RAM_MIB = 2048
DEFAULT_MIN_FREE_COMMIT_MIB = 4096
DEFAULT_MIN_FREE_CPU_CORES = 1
DEFAULT_CPU_WINDOW_S = 0.2

_SETTINGS: Optional[Any] = None
_BYPASS_FOR_TESTS: bool = False


@dataclass(frozen=True)
class PrestartThresholds:
    """Minimum free host resources required before launching a local engine."""

    min_free_ram_mib: int
    min_free_commit_mib: int
    min_free_cpu_cores: int


@dataclass(frozen=True)
class PrestartCheckResult:
    """Outcome and formatted log details of a pre-start host resource check."""

    allowed: bool
    reasons: Tuple[str, ...]
    log_line: str
    ram_free_mib: Optional[int]
    ram_total_mib: Optional[int]
    commit_free_mib: Optional[int]
    commit_total_mib: Optional[int]
    cores_free: Optional[int]
    cores_busy: Optional[int]
    cores_total: Optional[int]
    cpu_percent: Optional[float]
    cpu_window_s: Optional[float]
    thresholds: PrestartThresholds


def bind_settings(settings: Optional[Any]) -> None:
    """Bind the live Settings instance used by pre-start checks; None unbinds."""
    global _SETTINGS
    _SETTINGS = settings


def _clamp_non_negative_int(value: Any, default: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def current_thresholds(settings: Optional[Any] = None) -> PrestartThresholds:
    """Read active pre-start thresholds from bound or supplied Settings."""
    source = settings if settings is not None else _SETTINGS
    if source is None:
        return PrestartThresholds(
            min_free_ram_mib=DEFAULT_MIN_FREE_RAM_MIB,
            min_free_commit_mib=DEFAULT_MIN_FREE_COMMIT_MIB,
            min_free_cpu_cores=DEFAULT_MIN_FREE_CPU_CORES,
        )
    try:
        ram = _clamp_non_negative_int(
            source.get_local_engine_min_free_ram_mib(), DEFAULT_MIN_FREE_RAM_MIB
        )
    except Exception:
        ram = DEFAULT_MIN_FREE_RAM_MIB
    try:
        commit = _clamp_non_negative_int(
            source.get_local_engine_min_free_commit_mib(), DEFAULT_MIN_FREE_COMMIT_MIB
        )
    except Exception:
        commit = DEFAULT_MIN_FREE_COMMIT_MIB
    try:
        cores = _clamp_non_negative_int(
            source.get_local_engine_min_free_cpu_cores(), DEFAULT_MIN_FREE_CPU_CORES
        )
    except Exception:
        cores = DEFAULT_MIN_FREE_CPU_CORES
    return PrestartThresholds(
        min_free_ram_mib=ram,
        min_free_commit_mib=commit,
        min_free_cpu_cores=cores,
    )


def _cpu_read_failed() -> Dict[str, Any]:
    return {
        "ok": False,
        "cpu_percent": None,
        "cores_busy": None,
        "cores_free": None,
        "cores_total": None,
        "window_s": None,
    }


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
    window_s: float = DEFAULT_CPU_WINDOW_S,
    sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    psutil_module: Optional[Any] = None,
) -> Dict[str, Any]:
    """Prime psutil's per-CPU delta counter at start and measure load after window_s."""
    ps = psutil_module
    if ps is None:
        try:
            import psutil as _psutil

            ps = _psutil
        except Exception:
            return _cpu_read_failed()

    try:
        with resource_snapshot._CPU_LOCK:
            primed = ps.cpu_percent(interval=None, percpu=True)
            if _extract_finite_per_cpu(primed) is None:
                return _cpu_read_failed()
            t0 = time.monotonic()
            resource_snapshot._cpu_primed = True
            resource_snapshot._last_cpu_sample_at = t0

        if window_s > 0:
            await (sleep or asyncio.sleep)(window_s)

        with resource_snapshot._CPU_LOCK:
            measured = ps.cpu_percent(interval=None, percpu=True)
            vals = _extract_finite_per_cpu(measured)
            if vals is None:
                return _cpu_read_failed()
            t1 = time.monotonic()
            resource_snapshot._cpu_primed = True
            resource_snapshot._last_cpu_sample_at = t1

        cores_total = len(vals)
        cores_busy = sum(
            1 for v in vals if v >= resource_snapshot.CORE_BUSY_THRESHOLD_PCT
        )
        cores_free = cores_total - cores_busy
        cpu_percent = round(sum(vals) / cores_total, 1)
        actual_window_s = round(max(0.0, t1 - t0), 2)
        return {
            "ok": True,
            "cpu_percent": cpu_percent,
            "cores_busy": cores_busy,
            "cores_free": cores_free,
            "cores_total": cores_total,
            "window_s": actual_window_s,
        }
    except Exception:
        return _cpu_read_failed()


def _fmt_num(value: Optional[int]) -> str:
    return "?" if value is None else str(value)


def _sanitize_token(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def format_prestart_line(
    engine: str,
    decision: str,
    mem: Optional[Dict[str, Any]],
    cpu: Dict[str, Any],
    thresholds: PrestartThresholds,
    reasons: Sequence[str] = (),
) -> str:
    """Format a single-line structured [PRESTART] log line."""
    mem_dict = mem if isinstance(mem, dict) else {}
    ram_free = mem_dict.get("avail_phys_mib")
    ram_total = mem_dict.get("total_phys_mib")
    commit_free = mem_dict.get("avail_page_file_mib")
    commit_total = mem_dict.get("total_page_file_mib")

    parts = [
        f"[PRESTART] engine={_sanitize_token(engine)}",
        f"decision={_sanitize_token(decision)}",
        (
            f"ram_free={_fmt_num(ram_free)}/{_fmt_num(ram_total)}MiB"
            f"(min={thresholds.min_free_ram_mib}MiB)"
        ),
        (
            f"commit_free={_fmt_num(commit_free)}/{_fmt_num(commit_total)}MiB"
            f"(min={thresholds.min_free_commit_mib}MiB)"
        ),
    ]

    if (
        cpu.get("ok")
        and cpu.get("cores_free") is not None
        and cpu.get("cores_total") is not None
    ):
        cores_busy = _fmt_num(cpu.get("cores_busy"))
        cpu_pct = cpu.get("cpu_percent")
        win_s = cpu.get("window_s")
        cpu_pct_text = f"{float(cpu_pct):.1f}%" if cpu_pct is not None else "?%"
        win_text = f"{float(win_s):.2f}s" if win_s is not None else "?s"
        parts.append(
            f"cores={cpu['cores_free']}/{cpu['cores_total']}_free"
            f"(busy={cores_busy},cpu={cpu_pct_text},window=primed({win_text}))"
        )
    else:
        parts.append("cores=?")

    parts.append(f"min_free_cores={thresholds.min_free_cpu_cores}")
    if reasons:
        clean_reasons = "; ".join(_sanitize_token(r) for r in reasons)
        parts.append(f"reasons=[{clean_reasons}]")
    return " ".join(parts)


def evaluate_prestart_resources(
    engine: str,
    mem: Optional[Dict[str, Any]],
    cpu: Dict[str, Any],
    thresholds: PrestartThresholds,
) -> PrestartCheckResult:
    """Evaluate host RAM, Windows free commit, and free CPU cores against thresholds."""
    mem_dict = mem if isinstance(mem, dict) else {}
    ram_free = mem_dict.get("avail_phys_mib")
    ram_total = mem_dict.get("total_phys_mib")
    commit_free = mem_dict.get("avail_page_file_mib")
    commit_total = mem_dict.get("total_page_file_mib")

    cores_free = cpu.get("cores_free") if cpu.get("ok") else None
    cores_busy = cpu.get("cores_busy") if cpu.get("ok") else None
    cores_total = cpu.get("cores_total") if cpu.get("ok") else None
    cpu_percent = cpu.get("cpu_percent") if cpu.get("ok") else None
    cpu_window_s = cpu.get("window_s") if cpu.get("ok") else None

    reasons = []
    if (
        thresholds.min_free_ram_mib > 0
        and ram_free is not None
        and ram_free < thresholds.min_free_ram_mib
    ):
        total_txt = _fmt_num(ram_total)
        reasons.append(
            f"free physical RAM {ram_free} of {total_txt} MiB < minimum {thresholds.min_free_ram_mib} MiB"
        )

    if (
        thresholds.min_free_commit_mib > 0
        and commit_free is not None
        and commit_free < thresholds.min_free_commit_mib
    ):
        limit_txt = _fmt_num(commit_total)
        reasons.append(
            f"Windows free commit {commit_free} of {limit_txt} MiB < minimum {thresholds.min_free_commit_mib} MiB"
        )

    if (
        thresholds.min_free_cpu_cores > 0
        and cores_free is not None
        and cores_free < thresholds.min_free_cpu_cores
    ):
        busy_pct = int(resource_snapshot.CORE_BUSY_THRESHOLD_PCT)
        avg_txt = f"{float(cpu_percent):.1f}%" if cpu_percent is not None else "?%"
        win_txt = f"{float(cpu_window_s):.2f}s" if cpu_window_s is not None else "?s"
        reasons.append(
            f"free CPU cores {cores_free}/{cores_total} (busy={cores_busy} at >={busy_pct}%, "
            f"cpu={avg_txt}, window={win_txt}) < minimum {thresholds.min_free_cpu_cores}"
        )

    reasons_tuple = tuple(reasons)
    decision = "allow" if not reasons_tuple else "refuse"
    log_line = format_prestart_line(
        engine, decision, mem_dict, cpu, thresholds, reasons_tuple
    )
    return PrestartCheckResult(
        allowed=not reasons_tuple,
        reasons=reasons_tuple,
        log_line=log_line,
        ram_free_mib=ram_free,
        ram_total_mib=ram_total,
        commit_free_mib=commit_free,
        commit_total_mib=commit_total,
        cores_free=cores_free,
        cores_busy=cores_busy,
        cores_total=cores_total,
        cpu_percent=cpu_percent,
        cpu_window_s=cpu_window_s,
        thresholds=thresholds,
    )


async def check_engine_prestart_resources(
    engine: str,
    *,
    thresholds: Optional[PrestartThresholds] = None,
    mem_reader: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
    cpu_sampler: Optional[Callable[[], Awaitable[Dict[str, Any]]]] = None,
    window_s: float = DEFAULT_CPU_WINDOW_S,
    sleep: Optional[Callable[[float], Awaitable[None]]] = None,
) -> Optional[PrestartCheckResult]:
    """Run the pre-start check unless bypassed by tests; logs the result and returns it."""
    if _BYPASS_FOR_TESTS:
        return None

    active = thresholds if thresholds is not None else current_thresholds()
    cpu = await (
        cpu_sampler()
        if cpu_sampler is not None
        else sample_primed_cpu_cores(window_s=window_s, sleep=sleep)
    )
    try:
        mem = (mem_reader or read_free_commit_or_physical)()
    except Exception:
        mem = None

    result = evaluate_prestart_resources(engine, mem, cpu, active)
    if result.allowed:
        logger.info("%s", result.log_line)
    else:
        logger.warning("%s", result.log_line)
    return result


def format_refusal_message(engine: str, result: PrestartCheckResult) -> str:
    """Format a user-facing refusal message for InsufficientHostResourcesError / MusicEngineError."""
    reasons_text = "; ".join(result.reasons)
    return (
        f"{engine} start refused due to low host resources: {reasons_text} "
        f"(tune [local_engines] min_free_ram_mib / min_free_commit_mib / min_free_cpu_cores, 0 = off)"
    )
