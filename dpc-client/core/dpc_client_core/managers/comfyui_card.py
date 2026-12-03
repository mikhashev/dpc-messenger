"""
Card-lease coordinator for local ComfyUI servers (ADR-052).

ComfyUI runs outside DPC's process tree, so DPC cannot stop it as a child
process. Instead, `ComfyUICardCoordinator` holds one `CardLease`
(`"external:comfyui-local"`, kind `"external"`, engine `"comfyui"`,
`waits_for_engines=True`), submits queued jobs one at a time onto the card,
monitors `/history/{prompt_id}` and `/queue`, and yields or idles off the
card via `POST /free` (`{"unload_models": True, "free_memory": True}`)
verified against free VRAM readings.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import inspect
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Callable, Deque, Dict, List, Optional, Set, Tuple

import httpx

from ..dpc_agent.provider_facts import url_host_scope
from ..process_registry import ProcessRegistryClosed
from . import commit_memory as _commit_memory
from . import llama_server_supervisor as _sup
from .card_lease import CardLease, LeaseRefusal, YieldOutcome, holders_in_the_way

logger = logging.getLogger(__name__)

DEFAULT_IDLE_UNLOAD_S = 300.0
VRAM_FREE_TIMEOUT_S = 15.0
VRAM_FREE_POLL_S = 0.5
VRAM_FREE_MIN_DROP_MIB = 256
VRAM_FREE_TOLERANCE_MIB = 1024
VRAM_FREE_MIN_RECOVERY_FRACTION = 0.75
COMFYUI_IDLE_TORCH_VRAM_MIB = 2048
URL_SWITCH_WAIT_TIMEOUT_S = 60.0
HISTORY_RECOVERY_MAX_ITEMS = 64
COMFYUI_UNKNOWN_ETA_S = 120
CHECK_BACK_COLD_START_S = 25
UNRESPONSIVE_TIMEOUT_S = 30.0
UNRESPONSIVE_MAX_POLLS = 5
IDLE_RETRY_S = 30.0

_MAX_RETAINED_JOBS = 200
_TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})

_idle_unload_s_source: Optional[Callable[[], float]] = None
_own_addresses_source: Optional[Callable[[], Any]] = None
_job_failed_listener: Optional[Callable[["ComfyUIJob"], Any]] = None


def set_comfyui_idle_unload_source(fn: Optional[Callable[[], float]]) -> None:
    """Register where ComfyUI reads `[comfyui] idle_unload_s` (seconds, 0 = never)."""
    global _idle_unload_s_source
    _idle_unload_s_source = fn


def set_comfyui_own_addresses_source(fn: Optional[Callable[[], Any]]) -> None:
    """Register where ComfyUI reads this node's `OwnAddresses` registry."""
    global _own_addresses_source
    _own_addresses_source = fn


def set_comfyui_job_failed_listener(fn: Optional[Callable[["ComfyUIJob"], Any]]) -> None:
    """Register a callback invoked when a local ComfyUI job fails."""
    global _job_failed_listener
    _job_failed_listener = fn


class _LanAddressesAdapter:
    """Lazy `contains(ip)` adapter over `own_addresses.lan_addresses()`."""

    def __init__(self) -> None:
        self._ips: Optional[Set[str]] = None

    def contains(self, ip: Optional[str]) -> bool:
        if not ip:
            return False
        if self._ips is None:
            from ..own_addresses import lan_addresses

            self._ips = set(lan_addresses())
        return ip in self._ips


def get_comfyui_idle_unload_s() -> float:
    """Return configured ComfyUI idle unload delay in seconds (`0.0` = never)."""
    if _idle_unload_s_source is None:
        return DEFAULT_IDLE_UNLOAD_S
    try:
        value = float(_idle_unload_s_source())
        if not math.isfinite(value):
            raise ValueError(f"non-finite idle_unload_s: {value!r}")
    except Exception:
        logger.warning(
            "ComfyUI: [comfyui] idle_unload_s is unreadable; using %g s",
            DEFAULT_IDLE_UNLOAD_S,
        )
        return DEFAULT_IDLE_UNLOAD_S
    return value if value > 0.0 else 0.0


def is_local_comfyui_url(api_url: str, own_addresses: Any = None) -> bool:
    """Return True iff `api_url` targets this machine (loopback or local host address)."""
    if not api_url or not isinstance(api_url, str):
        return False
    text = api_url.strip()
    if not text:
        return False
    own = own_addresses
    if own is None and _own_addresses_source is not None:
        try:
            own = _own_addresses_source()
        except Exception:
            logger.debug("ComfyUI: own_addresses source failed", exc_info=True)
            own = None
    if own is None:
        own = _LanAddressesAdapter()
    try:
        return url_host_scope(text, own_addresses=own) == "this_machine"
    except Exception:
        return False


def collect_outputs_from_history_entry(entry: Dict[str, Any]) -> List[str]:
    """Extract output filenames (`subfolder/filename` or `filename`) from a /history entry."""
    if not isinstance(entry, dict):
        return []
    outputs_map = entry.get("outputs")
    if not isinstance(outputs_map, dict):
        return []
    outputs: List[str] = []
    for node_output in outputs_map.values():
        if not isinstance(node_output, dict):
            continue
        for key in ("images", "gifs", "videos", "audio"):
            items = node_output.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                filename = item.get("filename") or ""
                if not filename:
                    continue
                subfolder = item.get("subfolder") or ""
                outputs.append(f"{subfolder}/{filename}" if subfolder else filename)
    return outputs


@dataclass
class ComfyUIJob:
    """One ComfyUI workflow submission tracked by `ComfyUICardCoordinator`."""

    job_id: str
    api_url: str
    workflow_api: Dict[str, Any]
    workflow_label: str
    effective_params_note: str
    agent_id: str
    conversation_id: str
    turn_id: str
    eta_s: Optional[float] = None
    state: str = "queued"
    state_reason: Optional[str] = None
    card_wait: Optional[Dict[str, Any]] = None
    prompt_id: Optional[str] = None
    outputs: List[str] = field(default_factory=list)
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)


def new_comfyui_job(
    api_url: str,
    workflow_api: Dict[str, Any],
    workflow_label: str = "",
    effective_params_note: str = "",
    agent_id: str = "",
    conversation_id: str = "",
    turn_id: str = "",
    eta_s: Optional[float] = None,
    job_id: Optional[str] = None,
) -> ComfyUIJob:
    """Construct a queued `ComfyUIJob` with a generated `comfy_<hex>` id."""
    return ComfyUIJob(
        job_id=job_id or f"comfy_{uuid.uuid4().hex[:12]}",
        api_url=(api_url or "").rstrip("/"),
        workflow_api=workflow_api,
        workflow_label=workflow_label,
        effective_params_note=effective_params_note,
        agent_id=agent_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        eta_s=eta_s,
    )


def _default_client_getter() -> httpx.AsyncClient:
    from ..dpc_agent.tools.comfyui import _get_client

    return _get_client()


def _accepts_while_stopping(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "while_stopping":
            return True
    return False


def _set_event_threadsafe(ev: asyncio.Event, loop: Optional[asyncio.AbstractEventLoop]) -> None:
    if loop is not None and not loop.is_closed() and loop.is_running():
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is not loop:
            try:
                loop.call_soon_threadsafe(ev.set)
                return
            except RuntimeError:
                pass
    ev.set()


def _queue_has_prompt(queue_data: Any, prompt_id: str) -> bool:
    if not isinstance(queue_data, dict):
        return False
    for section in ("queue_running", "queue_pending"):
        entries = queue_data.get(section)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[1]) == prompt_id:
                return True
    return False


def _matches_prompt_tuple(
    item: Any,
    prompt_id: str,
    *,
    exclude_prompt_ids: AbstractSet[str] = frozenset(),
    expected_client_id: str,
) -> bool:
    if not prompt_id or prompt_id in exclude_prompt_ids or not expected_client_id:
        return False
    if not isinstance(item, (list, tuple)) or len(item) < 4:
        return False
    extra = item[3] if isinstance(item[3], dict) else None
    item_client_id = extra.get("client_id") if extra is not None else None
    if not item_client_id:
        return False
    return str(item_client_id) == expected_client_id


def _find_matching_prompt_in_queue(
    queue_data: Any,
    *,
    exclude_prompt_ids: AbstractSet[str] = frozenset(),
    expected_client_id: str,
    expected_prompt_id: Optional[str] = None,
) -> Optional[str]:
    if not isinstance(queue_data, dict):
        return None
    for section in ("queue_running", "queue_pending"):
        entries = queue_data.get(section)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, (list, tuple)) or len(item) < 2 or not item[1]:
                continue
            pid = str(item[1])
            if expected_prompt_id and pid == expected_prompt_id and pid not in exclude_prompt_ids:
                return pid
            if _matches_prompt_tuple(
                item,
                pid,
                exclude_prompt_ids=exclude_prompt_ids,
                expected_client_id=expected_client_id,
            ):
                return pid
    return None


def _format_prompt_error(status_code: int, data: Any) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if err:
            if isinstance(err, dict):
                etype = err.get("type") or ""
                emsg = err.get("message") or str(err)
                return f"ComfyUI validation failed (HTTP {status_code}): {etype}: {emsg}".strip(": ")
            return f"ComfyUI validation failed (HTTP {status_code}): {err}"
        if status_code >= 400:
            return f"ComfyUI /prompt failed (HTTP {status_code}): {data}"
        return f"ComfyUI response missing prompt_id: {data}"
    return f"ComfyUI /prompt failed (HTTP {status_code})"


class ComfyUICardCoordinator:
    """Serializes local ComfyUI jobs behind an ADR-052 `CardLease` and yields via `POST /free`."""

    def __init__(
        self,
        *,
        client_getter: Optional[Callable[[], httpx.AsyncClient]] = None,
        vram_free_fn: Optional[Callable[..., Optional[int]]] = None,
        poll_s: float = 2.0,
        vram_free_timeout_s: float = VRAM_FREE_TIMEOUT_S,
        vram_poll_s: float = VRAM_FREE_POLL_S,
        vram_min_drop_mib: int = VRAM_FREE_MIN_DROP_MIB,
        vram_tolerance_mib: int = VRAM_FREE_TOLERANCE_MIB,
        no_probe_grace_s: float = 0.5,
        unresponsive_timeout_s: float = UNRESPONSIVE_TIMEOUT_S,
        unresponsive_max_polls: int = UNRESPONSIVE_MAX_POLLS,
        url_switch_timeout_s: float = URL_SWITCH_WAIT_TIMEOUT_S,
        on_job_failed: Optional[Callable[[ComfyUIJob], Any]] = None,
        holder: str = "external:comfyui-local",
    ) -> None:
        self._client_getter = client_getter or _default_client_getter
        self._vram_free_fn = vram_free_fn if vram_free_fn is not None else _sup._free_vram_mib
        self._vram_fn_takes_while_stopping = _accepts_while_stopping(self._vram_free_fn)
        self._poll_s = max(0.05, float(poll_s))
        self._vram_free_timeout_s = max(0.0, float(vram_free_timeout_s))
        self._vram_poll_s = max(0.02, float(vram_poll_s))
        self._vram_min_drop_mib = int(vram_min_drop_mib)
        self._vram_tolerance_mib = int(vram_tolerance_mib)
        self._no_probe_grace_s = max(0.0, float(no_probe_grace_s))
        self._unresponsive_timeout_s = max(0.0, float(unresponsive_timeout_s))
        self._unresponsive_max_polls = max(1, int(unresponsive_max_polls))
        self._url_switch_timeout_s = max(0.0, float(url_switch_timeout_s))
        self._on_job_failed = on_job_failed

        self._jobs_by_id: Dict[str, ComfyUIJob] = {}
        self._jobs_by_prompt: Dict[str, ComfyUIJob] = {}
        self._pending: Deque[ComfyUIJob] = collections.deque()
        self._active_job: Optional[ComfyUIJob] = None
        self._warm_urls: Dict[str, None] = {}
        self._last_api_url: Optional[str] = None
        self._vram_free_before_use: Optional[int] = None
        self._warm_loaded: bool = False
        self._shutting_down: bool = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._idle_task: Optional[asyncio.Task] = None
        self._idle_epoch: int = 0

        self.card_lease = CardLease(
            holder,
            kind="external",
            engine="comfyui",
            display="ComfyUI",
            vram_mib=None,
            yield_cost="engine",
            on_yield=self._yield_card,
            waits_for_engines=True,
            stop_hint="ComfyUI holds the card; it yields between renders via POST /free.",
            yield_bound_s=float(vram_free_timeout_s) + 5.0,
            eta_s=self._current_eta_s,
        )

    def _current_eta_s(self) -> Optional[float]:
        job = self._active_job
        if job is None or job.eta_s is None:
            return None
        if job.started_at is not None:
            remaining = float(job.eta_s) - max(0.0, time.time() - job.started_at)
            return remaining if remaining > 0.0 else None
        return float(job.eta_s) if job.eta_s > 0.0 else None

    async def _read_vram_free(self, *, while_stopping: bool) -> Optional[int]:
        def _call() -> Optional[int]:
            if self._vram_fn_takes_while_stopping:
                return self._vram_free_fn(while_stopping=while_stopping)
            return self._vram_free_fn()

        try:
            value = await asyncio.to_thread(_call)
        except ProcessRegistryClosed:
            return None
        except Exception as exc:
            logger.debug("ComfyUI: free VRAM probe failed: %s", exc)
            return None
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else None

    def _trim_completed_jobs(self) -> None:
        if len(self._jobs_by_id) <= _MAX_RETAINED_JOBS:
            return
        for jid in list(self._jobs_by_id.keys()):
            if len(self._jobs_by_id) <= _MAX_RETAINED_JOBS:
                break
            job = self._jobs_by_id.get(jid)
            if job is not None and job is not self._active_job and job.state in _TERMINAL_STATES:
                self._jobs_by_id.pop(jid, None)
                if job.prompt_id:
                    self._jobs_by_prompt.pop(job.prompt_id, None)

    def _cancel_idle_task(self) -> None:
        self._idle_epoch += 1
        task, self._idle_task = self._idle_task, None
        if task is not None and not task.done():
            with contextlib.suppress(RuntimeError):
                task.cancel()

    @_sup.on_the_owner_loop
    async def enqueue(self, job: ComfyUIJob) -> ComfyUIJob:
        """Queue a `ComfyUIJob` and ensure the coordinator worker is running on the owner loop."""
        self._loop = asyncio.get_running_loop()
        if self._shutting_down:
            job.state = "failed"
            job.error = "ComfyUI coordinator is shutting down."
            job.finished_at = time.time()
            job.ready_event.set()
            return job
        job.api_url = (job.api_url or "").rstrip("/")
        self._jobs_by_id[job.job_id] = job
        self._trim_completed_jobs()
        self._pending.append(job)
        self._cancel_idle_task()
        if self._worker_task is None or self._worker_task.done():
            # Fresh context so the background worker never inherits the calling turn's
            # `_CARD_HOLD` or `_PEER_CALL` (would trigger `LeaseWouldWaitOnItself`).
            self._worker_task = self._loop.create_task(
                self._worker_loop(), context=contextvars.Context()
            )
        return job

    def get_job(self, job_or_prompt_id: str) -> Optional[ComfyUIJob]:
        """Look up a job by `job_id` or ComfyUI `prompt_id`."""
        return self._jobs_by_id.get(job_or_prompt_id) or self._jobs_by_prompt.get(job_or_prompt_id)

    def cancel_queued_of_turn(self, turn_id: str, agent_id: Optional[str] = None) -> int:
        """Cancel queued (not running) jobs belonging to `turn_id` (and `agent_id` if given)."""
        if not turn_id:
            return 0
        cancelled = 0
        now = time.time()
        for job in list(self._jobs_by_id.values()):
            if job.state != "queued":
                continue
            if job.turn_id != turn_id:
                continue
            if agent_id is not None and job.agent_id != agent_id:
                continue
            job.state = "cancelled"
            job.state_reason = None
            job.card_wait = None
            job.error = "Cancelled when turn stopped."
            job.finished_at = now
            _set_event_threadsafe(job.ready_event, self._loop)
            cancelled += 1
        return cancelled

    async def wait_for_ready(
        self,
        job: ComfyUIJob,
        timeout_s: float,
        *,
        stop_event: Any = None,
        kill_event: Any = None,
    ) -> None:
        """Wait up to `timeout_s` for `job.ready_event`, polling `stop_event`/`kill_event` every 0.1s."""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        try:
            here: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        same_loop = (self._loop is None or self._loop is here) and _sup._foreign_owner_loop() is None
        while not job.ready_event.is_set():
            if (stop_event is not None and stop_event.is_set()) or (
                kill_event is not None and kill_event.is_set()
            ):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            step = min(0.1, remaining)
            if same_loop:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(job.ready_event.wait(), timeout=step)
            else:
                await asyncio.sleep(step)

    async def _worker_loop(self) -> None:
        current = asyncio.current_task()
        try:
            while self._pending and not self._shutting_down:
                job = self._pending.popleft()
                if job.state != "queued":
                    continue
                await self._run_one_job(job)
        finally:
            if self._worker_task is current:
                self._worker_task = None
            if (
                not self._pending
                and self._active_job is None
                and not self._shutting_down
                and self.card_lease.granted
                and self._idle_task is None
            ):
                if self._warm_urls:
                    self._schedule_idle_unload(next(reversed(self._warm_urls)))
                elif not self._warm_loaded:
                    self._vram_free_before_use = None
                    self.card_lease.release_when_empty("comfyui_cancelled")

    def _notify_job_failed(self, job: ComfyUIJob) -> None:
        """Log a warning and notify registered failure listeners safely."""
        logger.warning(
            "ComfyUI job %s failed (prompt_id=%s, api_url=%s): %s",
            job.job_id,
            job.prompt_id,
            job.api_url,
            job.error,
        )
        for cb in (self._on_job_failed, _job_failed_listener):
            if cb is None:
                continue
            try:
                cb(job)
            except Exception:
                logger.debug("ComfyUI job_failed listener raised", exc_info=True)

    def _record_warm_url(self, api_url: str) -> None:
        clean = (api_url or "").rstrip("/")
        if not clean:
            return
        self._warm_urls[clean] = None
        self._last_api_url = clean
        self._warm_loaded = True

    def _sync_warm_state(self, *, clear_baseline: bool = False) -> None:
        self._warm_loaded = bool(self._warm_urls)
        self._last_api_url = next(reversed(self._warm_urls), None)
        if clear_baseline or not self._warm_urls:
            self._vram_free_before_use = None

    def _drop_warm_url(self, api_url: str) -> None:
        clean = (api_url or "").rstrip("/")
        if clean:
            self._warm_urls.pop(clean, None)
        self._sync_warm_state()

    async def _ensure_other_warm_urls_cleared(self, job: ComfyUIJob, api_url: str) -> bool:
        """Wait until warm URLs other than `api_url` finish active work and clear VRAM."""
        wait_since: Optional[float] = None
        stuck_deadline: Optional[float] = None
        while not self._shutting_down:
            if job.state != "queued":
                return False
            other_urls = [u for u in self._warm_urls if u != api_url]
            if not other_urls:
                job.card_wait = None
                job.state_reason = None
                return True
            outcome = await self._free_warm_urls(
                while_stopping=False,
                why=f"switch_comfyui_url:{api_url}",
                target_urls=other_urls,
            )
            if job.state != "queued" or self._shutting_down:
                return False
            remaining = [u for u in self._warm_urls if u != api_url]
            if outcome in ("let_go", "nothing_to_give") or not remaining:
                stuck_deadline = None
                continue
            if outcome == "refused":
                stuck_deadline = None
            else:
                if stuck_deadline is None:
                    stuck_deadline = time.monotonic() + self._url_switch_timeout_s
                if time.monotonic() >= stuck_deadline:
                    job.card_wait = None
                    job.state_reason = None
                    job.state = "failed"
                    job.error = (
                        f"Timed out after {self._url_switch_timeout_s:.1f}s waiting for other ComfyUI "
                        f"server(s) to clear the GPU card ({', '.join(remaining)}; last outcome={outcome}); "
                        "GPU card lease remains held."
                    )
                    job.finished_at = time.time()
                    job.ready_event.set()
                    self._notify_job_failed(job)
                    return False
            if wait_since is None:
                wait_since = time.time()
            job.card_wait = {"holders": remaining, "since": wait_since}
            job.state_reason = (
                f"waiting for other ComfyUI server(s) to clear the card: {', '.join(remaining)}"
            )
            await asyncio.sleep(self._poll_s)
        return False

    async def _run_one_job(self, job: ComfyUIJob) -> None:
        wait_cancelled_by_check = False

        async def check() -> None:
            nonlocal wait_cancelled_by_check
            if job.state != "queued" or self._shutting_down:
                wait_cancelled_by_check = True
                raise asyncio.CancelledError()

        def on_wait(info: Dict[str, Any]) -> None:
            raw_holders = info.get("holders")
            if raw_holders is None:
                raw_holders = info.get("behind")
            if raw_holders:
                holders = [str(h) for h in raw_holders]
            else:
                holders = [
                    str(h.get("alias"))
                    for h in holders_in_the_way(self.card_lease)
                    if h.get("alias")
                ]
            job.card_wait = {"holders": holders, "since": time.time()}
            if holders:
                job.state_reason = f"waiting for the card: {', '.join(holders)} hold it"
            else:
                job.state_reason = "waiting for the card"

        api_url = (job.api_url or "").rstrip("/")
        try:
            # Never await card_lease.use while holding a coordinator lock (ADR-052 invariant).
            async with self.card_lease.use(
                f"comfyui job {job.job_id}",
                wait_s=None,
                check=check,
                on_wait=on_wait,
            ):
                job.card_wait = None
                job.state_reason = None
                if job.state != "queued" or self._shutting_down:
                    if job.state == "queued":
                        job.state = "cancelled"
                        job.error = "Cancelled before ComfyUI submission."
                        job.finished_at = time.time()
                    job.ready_event.set()
                    return
                if not await self._ensure_other_warm_urls_cleared(job, api_url):
                    job.card_wait = None
                    job.state_reason = None
                    if job.state == "queued":
                        job.state = "cancelled"
                        job.error = (
                            "Cancelled on shutdown."
                            if self._shutting_down
                            else "Cancelled before ComfyUI submission."
                        )
                        job.finished_at = time.time()
                    job.ready_event.set()
                    return
                if self._vram_free_before_use is None:
                    self._vram_free_before_use = await self._read_vram_free(while_stopping=False)
                # Re-check after awaiting _read_vram_free (to_thread yields the loop so Stop can run).
                if job.state != "queued" or self._shutting_down:
                    if job.state == "queued":
                        job.state = "cancelled"
                        job.error = "Cancelled before ComfyUI submission."
                        job.finished_at = time.time()
                    job.ready_event.set()
                    return
                self._active_job = job
                try:
                    await self._submit_and_poll(job, api_url)
                finally:
                    self._active_job = None
        except asyncio.CancelledError:
            job.card_wait = None
            job.state_reason = None
            if wait_cancelled_by_check and not self._shutting_down:
                job.ready_event.set()
                return
            if job.state == "queued":
                job.state = "cancelled"
                job.error = "Cancelled on shutdown."
                job.finished_at = time.time()
            job.ready_event.set()
            raise
        except LeaseRefusal as exc:
            job.card_wait = None
            job.state_reason = None
            job.state = "failed"
            job.error = str(exc)
            job.finished_at = time.time()
            job.ready_event.set()
            self._notify_job_failed(job)
        except Exception as exc:
            logger.warning("ComfyUI job %s failed unexpectedly: %s", job.job_id, exc, exc_info=True)
            job.card_wait = None
            job.state_reason = None
            job.state = "failed"
            job.error = str(exc)
            job.finished_at = time.time()
            job.ready_event.set()
            self._notify_job_failed(job)
        finally:
            if not self._pending and self.card_lease.granted and not self._shutting_down:
                if not self._warm_urls and not self._warm_loaded:
                    # Nothing was ever submitted or loaded onto the card.
                    self._vram_free_before_use = None
                    reason = (
                        "comfyui_cancelled"
                        if job.state == "cancelled"
                        else "comfyui_cold_error"
                    )
                    self.card_lease.release_when_empty(reason)
                elif api_url and api_url in self._warm_urls:
                    self._schedule_idle_unload(api_url)
                elif self._warm_urls:
                    self._schedule_idle_unload(next(reversed(self._warm_urls)))

    def _apply_history_terminal_entry(self, job: ComfyUIJob, entry: Any) -> bool:
        """Apply terminal status from a `/history` entry; return True if terminal."""
        status_info = (entry.get("status") or {}) if isinstance(entry, dict) else {}
        status_str = status_info.get("status_str", "")
        completed = status_info.get("completed")
        msgs = status_info.get("messages") or []
        if status_str == "error":
            interrupted = any(
                isinstance(m, list) and m and m[0] == "execution_interrupted"
                for m in msgs
            )
            if interrupted:
                job.state = "cancelled"
                job.error = "Workflow execution interrupted in ComfyUI."
            else:
                job.state = "failed"
                job.error = f"ComfyUI workflow failed: {msgs}"
            job.finished_at = time.time()
            if job.state == "failed":
                self._notify_job_failed(job)
            return True
        if status_str == "success" or (completed is True and status_str != "error"):
            job.outputs = collect_outputs_from_history_entry(entry)
            job.state = "done"
            job.finished_at = time.time()
            return True
        return False

    async def _submit_and_poll(self, job: ComfyUIJob, api_url: str) -> None:
        client = self._client_getter()
        if job.state != "queued" or self._shutting_down:
            if job.state == "queued":
                job.state = "cancelled"
                job.error = "Cancelled before ComfyUI submission."
                job.finished_at = time.time()
            job.ready_event.set()
            return
        # Flip to "running" synchronously before POST /prompt leaves the process so
        # cancel_queued_of_turn() cannot report a queued cancellation on an in-flight submit.
        job.state = "running"
        requested_prompt_id = str(uuid.uuid4())
        try:
            resp = await client.post(
                f"{api_url}/prompt",
                json={
                    "prompt": job.workflow_api,
                    "client_id": f"dpc:{job.job_id}",
                    "prompt_id": requested_prompt_id,
                },
                timeout=30.0,
            )
        except httpx.ConnectError as exc:
            job.state = "failed"
            job.error = f"ComfyUI unreachable at {api_url}: {exc}"
            job.finished_at = time.time()
            job.ready_event.set()
            self._notify_job_failed(job)
            self._drop_warm_url(api_url)
            if not self._warm_urls:
                self._warm_loaded = False
                self._vram_free_before_use = None
                self.card_lease.release("comfyui_disconnected")
            return
        except Exception as exc:
            self._record_warm_url(api_url)
            await self._recover_after_ambiguous_prompt(
                client, job, api_url, exc, requested_prompt_id=requested_prompt_id
            )
            return

        try:
            data = resp.json()
        except Exception:
            data = None

        prompt_id = data.get("prompt_id") if isinstance(data, dict) else None
        has_err = isinstance(data, dict) and bool(data.get("error"))
        if resp.status_code < 400 and prompt_id and not has_err:
            pass
        elif (400 <= resp.status_code < 500) or (
            resp.status_code < 400 and has_err and not prompt_id
        ):
            job.state = "failed"
            job.error = _format_prompt_error(resp.status_code, data)
            job.finished_at = time.time()
            job.ready_event.set()
            self._notify_job_failed(job)
            return
        else:
            self._record_warm_url(api_url)
            await self._recover_after_ambiguous_prompt(
                client,
                job,
                api_url,
                RuntimeError(_format_prompt_error(resp.status_code, data)),
                requested_prompt_id=requested_prompt_id,
            )
            return

        self._record_warm_url(api_url)
        job.prompt_id = str(prompt_id)
        self._jobs_by_prompt[job.prompt_id] = job
        job.state = "running"
        job.started_at = time.time()
        job.ready_event.set()

        await self._poll_running_job(client, job, api_url)

    async def _find_matching_prompt_in_history(
        self,
        client: httpx.AsyncClient,
        api_url: str,
        *,
        exclude_prompt_ids: AbstractSet[str] = frozenset(),
        expected_client_id: str,
        expected_prompt_id: Optional[str] = None,
    ) -> Tuple[str, Optional[Tuple[str, Dict[str, Any]]]]:
        if expected_prompt_id and expected_prompt_id not in exclude_prompt_ids:
            try:
                p_resp = await client.get(f"{api_url}/history/{expected_prompt_id}", timeout=5.0)
                if p_resp.status_code == 200:
                    pdata = p_resp.json()
                    if isinstance(pdata, dict):
                        entry = pdata.get(expected_prompt_id)
                        if isinstance(entry, dict):
                            return ("ok", (expected_prompt_id, entry))
            except Exception:
                pass

        try:
            resp = await client.get(
                f"{api_url}/history",
                params={"max_items": HISTORY_RECOVERY_MAX_ITEMS},
                timeout=5.0,
            )
        except Exception:
            return ("error", None)
        if resp.status_code != 200:
            return ("error", None)
        try:
            data = resp.json()
        except Exception:
            return ("error", None)
        if not isinstance(data, dict):
            return ("error", None)
        for pid, entry in data.items():
            if not isinstance(pid, str) or pid in self._jobs_by_prompt or not isinstance(entry, dict):
                continue
            if expected_prompt_id and pid == expected_prompt_id and pid not in exclude_prompt_ids:
                return ("ok", (pid, entry))
            if _matches_prompt_tuple(
                entry.get("prompt"),
                pid,
                exclude_prompt_ids=exclude_prompt_ids,
                expected_client_id=expected_client_id,
            ):
                return ("ok", (pid, entry))
        return ("ok", None)

    async def _recover_after_ambiguous_prompt(
        self,
        client: httpx.AsyncClient,
        job: ComfyUIJob,
        api_url: str,
        prompt_exc: Exception,
        *,
        requested_prompt_id: Optional[str] = None,
    ) -> None:
        silent_polls = 0
        silent_since: Optional[float] = None
        all_connect_errors = True
        hist_err_polls = 0
        hist_err_since: Optional[float] = None
        not_found_polls = 0

        while not self._shutting_down:
            queue_ok = False
            qdata: Any = None
            try:
                q_resp = await client.get(f"{api_url}/queue", timeout=5.0)
                if q_resp.status_code == 200:
                    parsed = q_resp.json()
                    if isinstance(parsed, dict):
                        qdata = parsed
                        queue_ok = True
                    else:
                        all_connect_errors = False
                else:
                    all_connect_errors = False
            except httpx.ConnectError:
                pass
            except Exception as exc:
                all_connect_errors = False
                logger.debug("ComfyUI /queue recovery poll error: %s", exc)

            if queue_ok:
                silent_polls = 0
                silent_since = None
                all_connect_errors = True

                expected_client_id = f"dpc:{job.job_id}"
                exclude_pids = set(self._jobs_by_prompt.keys())
                matched_pid = _find_matching_prompt_in_queue(
                    qdata,
                    exclude_prompt_ids=exclude_pids,
                    expected_client_id=expected_client_id,
                    expected_prompt_id=requested_prompt_id,
                )
                if matched_pid is not None:
                    job.prompt_id = matched_pid
                    self._jobs_by_prompt[matched_pid] = job
                    job.state = "running"
                    if job.started_at is None:
                        job.started_at = time.time()
                    job.ready_event.set()
                    await self._poll_running_job(client, job, api_url)
                    return

                hist_status, matched_hist = await self._find_matching_prompt_in_history(
                    client,
                    api_url,
                    exclude_prompt_ids=exclude_pids,
                    expected_client_id=expected_client_id,
                    expected_prompt_id=requested_prompt_id,
                )
                if hist_status == "ok" and matched_hist is not None:
                    pid, entry = matched_hist
                    job.prompt_id = pid
                    self._jobs_by_prompt[pid] = job
                    if job.started_at is None:
                        job.started_at = time.time()
                    job.ready_event.set()
                    if self._apply_history_terminal_entry(job, entry):
                        return
                    await self._poll_running_job(client, job, api_url)
                    return

                if hist_status == "error":
                    hist_err_polls += 1
                    now = time.monotonic()
                    if hist_err_since is None:
                        hist_err_since = now
                    if (
                        hist_err_polls >= self._unresponsive_max_polls
                        or (now - hist_err_since) >= self._unresponsive_timeout_s
                    ):
                        await self._handle_unresponsive_teardown(
                            client, api_url, was_connect_error=False
                        )
                        job.state = "failed"
                        job.error = (
                            f"ComfyUI /prompt failed ambiguously ({prompt_exc}) and /history "
                            f"could not be verified for {hist_err_polls} polls; GPU card lease "
                            "remains held until ComfyUI responds idle or is restarted."
                        )
                        job.finished_at = time.time()
                        job.ready_event.set()
                        self._notify_job_failed(job)
                        return
                    await asyncio.sleep(self._poll_s)
                    continue

                hist_err_polls = 0
                hist_err_since = None

                has_active = bool(
                    (qdata.get("queue_running") or []) or (qdata.get("queue_pending") or [])
                )
                if not has_active:
                    job.state = "failed"
                    job.error = (
                        f"ComfyUI /prompt failed ambiguously ({prompt_exc}); "
                        "no job appeared in queue or history."
                    )
                    job.finished_at = time.time()
                    job.ready_event.set()
                    self._notify_job_failed(job)
                    return

                not_found_polls += 1
                if not_found_polls >= 2:
                    self._record_warm_url(api_url)
                    job.state = "failed"
                    job.error = (
                        f"ComfyUI /prompt failed ambiguously ({prompt_exc}); "
                        "job was not found in queue or history while another job was active; "
                        "GPU card lease remains held."
                    )
                    job.finished_at = time.time()
                    job.ready_event.set()
                    self._notify_job_failed(job)
                    return
            else:
                not_found_polls = 0
                silent_polls += 1
                now = time.monotonic()
                if silent_since is None:
                    silent_since = now
                if (
                    silent_polls >= self._unresponsive_max_polls
                    or (now - silent_since) >= self._unresponsive_timeout_s
                ):
                    await self._handle_unresponsive_teardown(
                        client, api_url, was_connect_error=all_connect_errors
                    )
                    job.state = "failed"
                    if all_connect_errors:
                        job.error = (
                            f"ComfyUI /prompt failed ambiguously ({prompt_exc}) and became "
                            f"unreachable at {api_url} for {silent_polls} polls."
                        )
                    else:
                        job.error = (
                            f"ComfyUI /prompt failed ambiguously ({prompt_exc}) and stayed "
                            f"unresponsive for {silent_polls} polls; GPU card lease remains held "
                            "until ComfyUI responds idle or is restarted."
                        )
                    job.finished_at = time.time()
                    job.ready_event.set()
                    self._notify_job_failed(job)
                    return

            await asyncio.sleep(self._poll_s)

        if self._shutting_down and job.state == "running":
            job.state = "cancelled"
            job.error = "Cancelled on shutdown."
            job.finished_at = time.time()
            job.ready_event.set()

    async def _final_unresponsive_recheck(
        self, client: httpx.AsyncClient, job: ComfyUIJob, api_url: str
    ) -> Tuple[str, bool, str]:
        """Last check of /history and /queue before failing an unresponsive poll loop."""
        hist_alive = False
        connect_only = True
        last_err = ""

        try:
            hist_resp = await client.get(f"{api_url}/history/{job.prompt_id}", timeout=5.0)
            if hist_resp.status_code == 200:
                try:
                    hist = hist_resp.json()
                except Exception as exc:
                    hist = None
                    connect_only = False
                    last_err = f"/history invalid JSON: {exc}"
                if isinstance(hist, dict):
                    hist_alive = True
                    if job.prompt_id in hist and self._apply_history_terminal_entry(
                        job, hist[job.prompt_id]
                    ):
                        return ("terminal", connect_only, last_err)
                elif hist is not None:
                    connect_only = False
                    last_err = "/history returned non-dict JSON"
            else:
                connect_only = False
                last_err = f"/history HTTP {hist_resp.status_code}"
        except httpx.ConnectError as exc:
            last_err = str(exc) or type(exc).__name__
        except Exception as exc:
            connect_only = False
            last_err = str(exc) or type(exc).__name__

        try:
            q_resp = await client.get(f"{api_url}/queue", timeout=5.0)
            if q_resp.status_code == 200:
                try:
                    qdata = q_resp.json()
                except Exception as exc:
                    qdata = None
                    connect_only = False
                    last_err = f"/queue invalid JSON: {exc}"
                if isinstance(qdata, dict):
                    return ("alive", connect_only, last_err)
                if qdata is not None:
                    connect_only = False
                    last_err = "/queue returned non-dict JSON"
            else:
                connect_only = False
                last_err = f"/queue HTTP {q_resp.status_code}"
        except httpx.ConnectError as exc:
            last_err = str(exc) or type(exc).__name__
        except Exception as exc:
            connect_only = False
            last_err = str(exc) or type(exc).__name__

        if hist_alive:
            return ("alive", connect_only, last_err)
        return ("dead", connect_only, last_err)

    async def _poll_running_job(
        self, client: httpx.AsyncClient, job: ComfyUIJob, api_url: str
    ) -> None:
        missing_polls = 0
        silent_polls = 0
        silent_since: Optional[float] = None
        queue_silent_polls = 0
        queue_silent_since: Optional[float] = None
        queue_last_err = ""
        all_connect_errors = True
        last_err = ""

        while not self._shutting_down:
            hist_ok = False
            queue_ok = False
            poll_connect_only = True

            try:
                hist_resp = await client.get(f"{api_url}/history/{job.prompt_id}", timeout=10.0)
                if hist_resp.status_code == 200:
                    try:
                        hist = hist_resp.json()
                    except Exception as exc:
                        hist = None
                        poll_connect_only = False
                        last_err = f"/history invalid JSON: {exc}"
                    if isinstance(hist, dict):
                        hist_ok = True
                        if job.prompt_id in hist and self._apply_history_terminal_entry(
                            job, hist[job.prompt_id]
                        ):
                            return
                    elif hist is not None:
                        poll_connect_only = False
                        last_err = "/history returned non-dict JSON"
                else:
                    poll_connect_only = False
                    last_err = f"/history HTTP {hist_resp.status_code}"
            except httpx.ConnectError as exc:
                last_err = str(exc) or type(exc).__name__
            except Exception as exc:
                poll_connect_only = False
                last_err = str(exc) or type(exc).__name__
                logger.debug("ComfyUI /history/%s poll error: %s", job.prompt_id, exc)

            qdata: Any = None
            try:
                q_resp = await client.get(f"{api_url}/queue", timeout=5.0)
                if q_resp.status_code == 200:
                    try:
                        parsed_q = q_resp.json()
                    except Exception as exc:
                        parsed_q = None
                        poll_connect_only = False
                        queue_last_err = f"/queue invalid JSON: {exc}"
                        last_err = queue_last_err
                    if isinstance(parsed_q, dict):
                        qdata = parsed_q
                        queue_ok = True
                    elif parsed_q is not None:
                        poll_connect_only = False
                        queue_last_err = "/queue returned non-dict JSON"
                        last_err = queue_last_err
                else:
                    poll_connect_only = False
                    queue_last_err = f"/queue HTTP {q_resp.status_code}"
                    last_err = queue_last_err
            except httpx.ConnectError as exc:
                queue_last_err = str(exc) or type(exc).__name__
                last_err = queue_last_err
            except Exception as exc:
                poll_connect_only = False
                queue_last_err = str(exc) or type(exc).__name__
                last_err = queue_last_err
                logger.debug("ComfyUI /queue poll error: %s", exc)

            if hist_ok or queue_ok:
                silent_polls = 0
                silent_since = None
                all_connect_errors = True
                if queue_ok:
                    queue_silent_polls = 0
                    queue_silent_since = None
                    queue_last_err = ""
                    if not _queue_has_prompt(qdata, job.prompt_id):
                        missing_polls += 1
                        if missing_polls >= 2:
                            # Re-check /history once in case completion landed between polls.
                            try:
                                recheck = await client.get(
                                    f"{api_url}/history/{job.prompt_id}", timeout=10.0
                                )
                                if recheck.status_code == 200:
                                    rhist = recheck.json()
                                    if isinstance(rhist, dict) and job.prompt_id in rhist:
                                        entry = rhist[job.prompt_id]
                                        if not self._apply_history_terminal_entry(job, entry):
                                            job.outputs = collect_outputs_from_history_entry(entry)
                                            job.state = "done"
                                            job.finished_at = time.time()
                                        return
                            except Exception:
                                pass
                            job.state = "cancelled"
                            job.error = "Job cancelled or cleared from ComfyUI queue."
                            job.finished_at = time.time()
                            return
                    else:
                        missing_polls = 0
                else:
                    queue_silent_polls += 1
                    now = time.monotonic()
                    if queue_silent_since is None:
                        queue_silent_since = now
                    if (
                        queue_silent_polls >= self._unresponsive_max_polls
                        or (now - queue_silent_since) >= self._unresponsive_timeout_s
                    ):
                        try:
                            h_recheck = await client.get(
                                f"{api_url}/history/{job.prompt_id}", timeout=5.0
                            )
                            if h_recheck.status_code == 200:
                                hdata = h_recheck.json()
                                if (
                                    isinstance(hdata, dict)
                                    and job.prompt_id in hdata
                                    and self._apply_history_terminal_entry(
                                        job, hdata[job.prompt_id]
                                    )
                                ):
                                    return
                        except Exception:
                            pass

                        queue_recovered = False
                        try:
                            q_recheck = await client.get(f"{api_url}/queue", timeout=5.0)
                            if q_recheck.status_code == 200 and isinstance(q_recheck.json(), dict):
                                queue_recovered = True
                            elif q_recheck.status_code != 200:
                                queue_last_err = f"/queue HTTP {q_recheck.status_code}"
                        except Exception as exc:
                            queue_last_err = str(exc) or type(exc).__name__

                        if queue_recovered:
                            queue_silent_polls = 0
                            queue_silent_since = None
                            queue_last_err = ""
                            await asyncio.sleep(self._poll_s)
                            continue

                        await self._handle_unresponsive_teardown(
                            client, api_url, was_connect_error=False
                        )
                        job.state = "failed"
                        job.error = (
                            f"ComfyUI /queue became unresponsive at {api_url} "
                            f"after {queue_silent_polls} polls ({queue_last_err}); "
                            "GPU card lease remains held until ComfyUI responds idle or is restarted."
                        )
                        job.finished_at = time.time()
                        job.ready_event.set()
                        self._notify_job_failed(job)
                        return
            else:
                silent_polls += 1
                if not poll_connect_only:
                    all_connect_errors = False
                now = time.monotonic()
                if silent_since is None:
                    silent_since = now
                if (
                    silent_polls >= self._unresponsive_max_polls
                    or (now - silent_since) >= self._unresponsive_timeout_s
                ):
                    recovered, final_connect_only, final_err = await self._final_unresponsive_recheck(
                        client, job, api_url
                    )
                    if recovered == "terminal":
                        return
                    if recovered == "alive":
                        silent_polls = 0
                        silent_since = None
                        all_connect_errors = True
                        missing_polls = 0
                        await asyncio.sleep(self._poll_s)
                        continue
                    if not final_connect_only:
                        all_connect_errors = False
                    if final_err:
                        last_err = final_err
                    await self._handle_unresponsive_teardown(
                        client, api_url, was_connect_error=all_connect_errors
                    )
                    job.state = "failed"
                    if all_connect_errors:
                        job.error = f"ComfyUI unreachable at {api_url}: {last_err}"
                    else:
                        job.error = (
                            f"ComfyUI became unresponsive at {api_url} "
                            f"after {silent_polls} polls ({last_err}); "
                            "GPU card lease remains held until ComfyUI responds idle or is restarted."
                        )
                    job.finished_at = time.time()
                    job.ready_event.set()
                    self._notify_job_failed(job)
                    return

            await asyncio.sleep(self._poll_s)

        if self._shutting_down and job.state == "running":
            job.state = "cancelled"
            job.error = "Cancelled on shutdown."
            job.finished_at = time.time()

    @staticmethod
    def _is_torch_vram_released(before_mib: int, after_mib: int) -> bool:
        return after_mib <= COMFYUI_IDLE_TORCH_VRAM_MIB or (
            before_mib > 0
            and after_mib <= int(before_mib * (1.0 - VRAM_FREE_MIN_RECOVERY_FRACTION))
        )

    async def _read_server_torch_vram_mib(
        self, client: httpx.AsyncClient, api_url: str
    ) -> Optional[int]:
        """Read non-cpu/non-mps GPU `torch_vram_total` (MiB) from `GET {api_url}/system_stats`."""
        try:
            resp = await client.get(f"{api_url}/system_stats", timeout=3.0)
        except Exception:
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except Exception:
            return None
        devices = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices, list) or not devices:
            return None
        total_bytes = 0
        found_gpu = False
        for dev in devices:
            if not isinstance(dev, dict):
                continue
            dev_type = str(dev.get("type", "")).strip().lower()
            if dev_type in ("", "cpu", "mps"):
                continue
            raw_vram = dev.get("torch_vram_total")
            if (
                isinstance(raw_vram, (int, float))
                and not isinstance(raw_vram, bool)
                and raw_vram >= 0
            ):
                total_bytes += int(raw_vram)
                found_gpu = True
        if not found_gpu:
            return None
        return total_bytes // (1024 * 1024)

    async def _wait_for_server_torch_vram_release(
        self, client: httpx.AsyncClient, torch_before_by_url: Dict[str, int]
    ) -> Set[str]:
        """Poll per-server `/system_stats` until each server has `<=2 GiB` or `<=25%` remaining."""
        pending = set(torch_before_by_url.keys())
        verified: Set[str] = set()
        if not pending:
            return verified
        last_after: Dict[str, Optional[int]] = {}
        deadline = time.monotonic() + self._vram_free_timeout_s

        while pending:
            for u in list(pending):
                after = await self._read_server_torch_vram_mib(client, u)
                last_after[u] = after
                if after is not None and self._is_torch_vram_released(
                    torch_before_by_url[u], after
                ):
                    pending.remove(u)
                    verified.add(u)
            if not pending:
                _commit_memory.forget_vram_reading()
                return verified
            if time.monotonic() >= deadline:
                details = ", ".join(
                    f"{u}: before={torch_before_by_url[u]} MiB, after={last_after.get(u)} MiB"
                    for u in sorted(pending)
                )
                logger.warning(
                    "ComfyUI did not release torch VRAM within %.1fs after POST /free (%s)",
                    self._vram_free_timeout_s,
                    details,
                )
                if verified:
                    _commit_memory.forget_vram_reading()
                return verified
            await asyncio.sleep(self._vram_poll_s)
        return verified

    async def _wait_for_vram_release(
        self, free_before: Optional[int], *, partial: bool = False
    ) -> bool:
        """Poll global free VRAM (fallback for servers without discrete GPU `/system_stats`)."""
        if free_before is None:
            if self._no_probe_grace_s > 0.0:
                await asyncio.sleep(self._no_probe_grace_s)
            _commit_memory.forget_vram_reading()
            return True

        deadline = time.monotonic() + self._vram_free_timeout_s
        baseline = self._vram_free_before_use
        if baseline is not None and not partial:
            used_delta = max(0, baseline - free_before)
            required_drop = max(
                self._vram_min_drop_mib,
                int(used_delta * VRAM_FREE_MIN_RECOVERY_FRACTION),
            )
            idle_floor_tol = max(self._vram_tolerance_mib, COMFYUI_IDLE_TORCH_VRAM_MIB)
        else:
            required_drop = self._vram_min_drop_mib
            idle_floor_tol = self._vram_tolerance_mib
        after: Optional[int] = None
        while True:
            after = await self._read_vram_free(while_stopping=True)
            if after is not None:
                if after >= free_before + required_drop:
                    _commit_memory.forget_vram_reading()
                    return True
                if baseline is not None and after >= baseline - idle_floor_tol:
                    _commit_memory.forget_vram_reading()
                    return True
            if time.monotonic() >= deadline:
                logger.warning(
                    "ComfyUI did not release VRAM within %.1fs after POST /free "
                    "(free_before=%s MiB, after=%s MiB, baseline=%s MiB, required_drop=%d MiB)",
                    self._vram_free_timeout_s,
                    free_before,
                    after,
                    baseline,
                    required_drop,
                )
                return False
            await asyncio.sleep(self._vram_poll_s)

    async def _handle_unresponsive_teardown(
        self, client: httpx.AsyncClient, api_url: str, *, was_connect_error: bool
    ) -> None:
        """Release the card lease only when ComfyUI is gone (connect error)."""
        if was_connect_error:
            self._drop_warm_url(api_url)
            if not self._warm_urls:
                self._warm_loaded = False
                self._vram_free_before_use = None
                self.card_lease.release("comfyui_disconnected")
            return

        # ComfyUI timed out or errored on /history and /queue, so DPC cannot confirm
        # whether a render or large-model load finished; keep the lease held instead
        # of calling /free or releasing blindly (even when VRAM probes return None or baseline).
        self._record_warm_url(api_url)
        logger.warning(
            "ComfyUI at %s is unresponsive and render completion could not be confirmed; "
            "keeping card lease held until ComfyUI responds idle or is restarted.",
            api_url,
        )

    async def _free_warm_urls(
        self,
        *,
        while_stopping: bool,
        why: str,
        target_urls: Optional[List[str]] = None,
    ) -> YieldOutcome:
        """Check `/queue` on target/warm ComfyUI servers, then `POST /free` and verify VRAM drop."""
        if target_urls is not None:
            urls = [
                u.rstrip("/")
                for u in target_urls
                if u and u.rstrip("/") in self._warm_urls
            ]
            if not urls:
                return "nothing_to_give"
        else:
            urls = list(self._warm_urls.keys())
            if not urls and self._last_api_url:
                urls = [self._last_api_url.rstrip("/")]
            if not urls:
                self._warm_loaded = False
                self._vram_free_before_use = None
                return "nothing_to_give"

        client = self._client_getter()
        busy_urls: List[str] = []
        idle_urls: List[str] = []
        errored_urls: List[str] = []

        # Step A: probe /queue on EVERY warm server and partition into busy / idle / errored.
        for u in urls:
            try:
                resp = await client.get(f"{u}/queue", timeout=3.0)
            except httpx.ConnectError:
                self._drop_warm_url(u)
                continue
            except Exception as exc:
                logger.debug("ComfyUI /queue check failed for %s (%s): %s", u, why, exc)
                errored_urls.append(u)
                continue

            if resp.status_code >= 400:
                logger.warning("ComfyUI GET %s/queue returned HTTP %s (%s)", u, resp.status_code, why)
                errored_urls.append(u)
                continue
            try:
                qdata = resp.json()
            except Exception as exc:
                logger.warning("ComfyUI GET %s/queue returned invalid JSON (%s): %s", u, why, exc)
                errored_urls.append(u)
                continue
            if not isinstance(qdata, dict):
                errored_urls.append(u)
                continue
            if (qdata.get("queue_running") or []) or (qdata.get("queue_pending") or []):
                busy_urls.append(u)
            else:
                idle_urls.append(u)

        if busy_urls and not errored_urls:
            return "refused"

        if not idle_urls:
            if errored_urls:
                return "could_not_let_go"
            if busy_urls:
                return "refused"
            self._sync_warm_state()
            return "nothing_to_give"

        # Step B: measure per-server torch VRAM via /system_stats (and global VRAM for fallback URLs).
        torch_before_by_url: Dict[str, Optional[int]] = {}
        for u in idle_urls:
            torch_before_by_url[u] = await self._read_server_torch_vram_mib(client, u)
        free_before = (
            await self._read_vram_free(while_stopping=while_stopping)
            if any(v is None for v in torch_before_by_url.values())
            else None
        )

        # Step C: POST /free to every server in idle_urls.
        freed_urls: List[str] = []
        failed_urls: List[str] = []
        for u in idle_urls:
            try:
                resp = await client.post(
                    f"{u}/free",
                    json={"unload_models": True, "free_memory": True},
                    timeout=10.0,
                )
                if resp.status_code >= 400:
                    logger.warning("ComfyUI POST %s/free returned HTTP %s", u, resp.status_code)
                    failed_urls.append(u)
                else:
                    freed_urls.append(u)
            except httpx.ConnectError:
                self._drop_warm_url(u)
            except Exception as exc:
                logger.warning("ComfyUI POST %s/free failed: %s", u, exc)
                failed_urls.append(u)

        if not freed_urls:
            if errored_urls or failed_urls:
                return "could_not_let_go"
            if busy_urls:
                return "refused"
            self._sync_warm_state()
            return "nothing_to_give"

        # Step D: verify VRAM drop before removing each verified URL from _warm_urls.
        stats_before = {
            u: int(torch_before_by_url[u])
            for u in freed_urls
            if torch_before_by_url.get(u) is not None
        }
        fallback_urls = [u for u in freed_urls if torch_before_by_url.get(u) is None]

        verified_stats: Set[str] = (
            await self._wait_for_server_torch_vram_release(client, stats_before)
            if stats_before
            else set()
        )
        unverified_stats = set(stats_before.keys()) - verified_stats
        fallback_ok = (
            await self._wait_for_vram_release(
                free_before,
                partial=bool(errored_urls or failed_urls or busy_urls or unverified_stats),
            )
            if fallback_urls
            else True
        )

        verified_urls = set(verified_stats) | (set(fallback_urls) if fallback_ok else set())
        if verified_urls:
            for u in verified_urls:
                self._warm_urls.pop(u, None)
            self._sync_warm_state()

        if unverified_stats or not fallback_ok:
            return "could_not_let_go"
        if errored_urls or failed_urls:
            return "could_not_let_go"
        if busy_urls:
            return "refused"
        return "let_go"

    async def _yield_card(self, why: str) -> YieldOutcome:
        if self._active_job is not None:
            return "refused"
        return await self._free_warm_urls(while_stopping=self._shutting_down, why=why)

    def _schedule_idle_unload(self, api_url: str, *, delay_s: Optional[float] = None) -> None:
        self._cancel_idle_task()
        if self._shutting_down:
            return
        configured = get_comfyui_idle_unload_s()
        if configured <= 0.0:
            return
        delay = configured if delay_s is None else max(0.0, float(delay_s))
        if delay <= 0.0:
            return
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        self._idle_epoch += 1
        epoch = self._idle_epoch
        self._idle_task = loop.create_task(
            self._idle_unload_after(api_url.rstrip("/"), delay, epoch),
            context=contextvars.Context(),
        )

    async def _idle_unload_after(self, api_url: str, delay: float, epoch: int) -> None:
        current = asyncio.current_task()
        try:
            await asyncio.sleep(delay)
            if (
                epoch != self._idle_epoch
                or self._shutting_down
                or self._active_job is not None
                or self._pending
                or not self.card_lease.granted
            ):
                return
            outcome = await self._free_warm_urls(while_stopping=False, why="idle_unload")
            if (
                epoch != self._idle_epoch
                or self._shutting_down
                or self._active_job is not None
                or self._pending
            ):
                return
            if outcome in ("let_go", "nothing_to_give"):
                self.card_lease.release_when_empty("idle_unload")
            elif outcome in ("refused", "could_not_let_go") and self.card_lease.granted:
                if self._idle_task is current:
                    self._idle_task = None
                retry_url = next(reversed(self._warm_urls), api_url)
                self._schedule_idle_unload(retry_url, delay_s=IDLE_RETRY_S)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.warning("ComfyUI idle unload failed", exc_info=True)
        finally:
            if self._idle_task is current:
                self._idle_task = None

    async def shutdown(self) -> None:
        """Stop queued jobs, cancel background tasks, free ComfyUI VRAM if idle, and release lease."""
        self._shutting_down = True
        now = time.time()
        while self._pending:
            job = self._pending.popleft()
            if job.state == "queued":
                job.state = "cancelled"
                job.state_reason = None
                job.card_wait = None
                job.error = "Cancelled on shutdown."
                job.finished_at = now
                _set_event_threadsafe(job.ready_event, self._loop)
        for job in list(self._jobs_by_id.values()):
            if job.state == "queued":
                job.state = "cancelled"
                job.state_reason = None
                job.card_wait = None
                job.error = "Cancelled on shutdown."
                job.finished_at = now
                _set_event_threadsafe(job.ready_event, self._loop)

        try:
            running_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        idle_task = self._idle_task
        self._cancel_idle_task()
        if idle_task is not None and not idle_task.done() and idle_task.get_loop() is running_loop:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await idle_task

        worker = self._worker_task
        self._worker_task = None
        if worker is not None and not worker.done():
            worker.cancel()
            if worker.get_loop() is running_loop:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await worker

        if self.card_lease.granted:
            if self._active_job is None and (self._warm_urls or self._last_api_url):
                try:
                    await self._free_warm_urls(while_stopping=True, why="shutdown")
                except Exception as exc:
                    logger.debug("ComfyUI POST /free during shutdown failed: %s", exc)
            self._warm_urls.clear()
            self._last_api_url = None
            self._warm_loaded = False
            self._vram_free_before_use = None
            self.card_lease.release("shutdown")


_coordinator_lock = threading.Lock()
_coordinator: Optional[ComfyUICardCoordinator] = None


def get_comfyui_coordinator() -> ComfyUICardCoordinator:
    """Return the process-wide `ComfyUICardCoordinator` singleton."""
    global _coordinator
    with _coordinator_lock:
        if _coordinator is None:
            _coordinator = ComfyUICardCoordinator()
        return _coordinator


def reset_comfyui_coordinator_for_tests(
    *, coordinator: Optional[ComfyUICardCoordinator] = None
) -> None:
    """Replace or clear the global `ComfyUICardCoordinator` singleton in unit tests."""
    global _coordinator
    with _coordinator_lock:
        old = _coordinator
        _coordinator = coordinator
    if old is not None and old is not coordinator:
        old._shutting_down = True
        old._cancel_idle_task()
        if old._worker_task is not None and not old._worker_task.done():
            with contextlib.suppress(RuntimeError):
                old._worker_task.cancel()
        old.card_lease.release("test_reset")


async def shutdown_comfyui_card() -> None:
    """Shut down the global `ComfyUICardCoordinator` if it was created."""
    with _coordinator_lock:
        coord = _coordinator
    if coord is not None:
        await coord.shutdown()
