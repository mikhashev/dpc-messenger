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
from typing import Any, Callable, Deque, Dict, List, Optional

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
COMFYUI_UNKNOWN_ETA_S = 120
CHECK_BACK_COLD_START_S = 25

_MAX_RETAINED_JOBS = 200
_TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})

_idle_unload_s_source: Optional[Callable[[], float]] = None


def set_comfyui_idle_unload_source(fn: Optional[Callable[[], float]]) -> None:
    """Register where ComfyUI reads `[comfyui] idle_unload_s` (seconds, 0 = never)."""
    global _idle_unload_s_source
    _idle_unload_s_source = fn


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


def is_local_comfyui_url(api_url: str) -> bool:
    """Return True iff `api_url` targets this machine (loopback or local host address)."""
    if not api_url or not isinstance(api_url, str):
        return False
    text = api_url.strip()
    if not text:
        return False
    try:
        return url_host_scope(text) == "this_machine"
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

        self._jobs_by_id: Dict[str, ComfyUIJob] = {}
        self._jobs_by_prompt: Dict[str, ComfyUIJob] = {}
        self._pending: Deque[ComfyUIJob] = collections.deque()
        self._active_job: Optional[ComfyUIJob] = None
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
        if job.api_url:
            self._last_api_url = job.api_url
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
                if self._vram_free_before_use is None:
                    self._vram_free_before_use = await self._read_vram_free(while_stopping=False)
                if api_url:
                    self._last_api_url = api_url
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
        except Exception as exc:
            logger.warning("ComfyUI job %s failed unexpectedly: %s", job.job_id, exc, exc_info=True)
            job.card_wait = None
            job.state_reason = None
            job.state = "failed"
            job.error = str(exc)
            job.finished_at = time.time()
            job.ready_event.set()
        finally:
            if not self._pending and self.card_lease.granted and not self._shutting_down:
                if not self._warm_loaded:
                    # A cold /prompt validation failure never loaded a workflow onto the card.
                    self._vram_free_before_use = None
                    self.card_lease.release_when_empty("comfyui_cold_error")
                elif api_url:
                    self._schedule_idle_unload(api_url)

    async def _submit_and_poll(self, job: ComfyUIJob, api_url: str) -> None:
        client = self._client_getter()
        try:
            resp = await client.post(
                f"{api_url}/prompt",
                json={"prompt": job.workflow_api},
                timeout=30.0,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            job.state = "failed"
            job.error = f"ComfyUI unreachable at {api_url}: {exc}"
            job.finished_at = time.time()
            job.ready_event.set()
            self._warm_loaded = False
            self._vram_free_before_use = None
            self.card_lease.release("comfyui_disconnected")
            return
        except Exception as exc:
            job.state = "failed"
            job.error = f"ComfyUI /prompt request failed: {exc}"
            job.finished_at = time.time()
            job.ready_event.set()
            return

        try:
            data = resp.json()
        except Exception:
            data = None

        prompt_id = data.get("prompt_id") if isinstance(data, dict) else None
        has_err = isinstance(data, dict) and bool(data.get("error"))
        if resp.status_code >= 400 or has_err or not prompt_id:
            job.state = "failed"
            job.error = _format_prompt_error(resp.status_code, data)
            job.finished_at = time.time()
            job.ready_event.set()
            return

        self._warm_loaded = True
        job.prompt_id = str(prompt_id)
        self._jobs_by_prompt[job.prompt_id] = job
        job.state = "running"
        job.started_at = time.time()
        job.ready_event.set()

        missing_polls = 0
        while not self._shutting_down:
            try:
                hist_resp = await client.get(f"{api_url}/history/{job.prompt_id}", timeout=10.0)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                job.state = "failed"
                job.error = f"ComfyUI unreachable at {api_url}: {exc}"
                job.finished_at = time.time()
                self._warm_loaded = False
                self._vram_free_before_use = None
                self.card_lease.release("comfyui_disconnected")
                return
            except Exception as exc:
                logger.debug("ComfyUI /history/%s poll error: %s", job.prompt_id, exc)
                await asyncio.sleep(self._poll_s)
                continue

            if hist_resp.status_code == 200:
                try:
                    hist = hist_resp.json()
                except Exception:
                    hist = None
                if isinstance(hist, dict) and job.prompt_id in hist:
                    entry = hist[job.prompt_id]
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
                        return
                    if status_str == "success" or (completed is True and status_str != "error"):
                        job.outputs = collect_outputs_from_history_entry(entry)
                        job.state = "done"
                        job.finished_at = time.time()
                        return

            try:
                q_resp = await client.get(f"{api_url}/queue", timeout=5.0)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                job.state = "failed"
                job.error = f"ComfyUI unreachable at {api_url}: {exc}"
                job.finished_at = time.time()
                self._warm_loaded = False
                self._vram_free_before_use = None
                self.card_lease.release("comfyui_disconnected")
                return
            except Exception as exc:
                logger.debug("ComfyUI /queue poll error: %s", exc)
                q_resp = None

            if q_resp is not None and q_resp.status_code == 200:
                try:
                    qdata = q_resp.json()
                except Exception:
                    qdata = None
                if isinstance(qdata, dict) and not _queue_has_prompt(qdata, job.prompt_id):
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
                                    status_info = (entry.get("status") or {}) if isinstance(entry, dict) else {}
                                    if status_info.get("status_str") == "error":
                                        job.state = "failed"
                                        job.error = f"ComfyUI workflow failed: {status_info.get('messages') or []}"
                                    else:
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

            await asyncio.sleep(self._poll_s)

        if self._shutting_down and job.state == "running":
            job.state = "cancelled"
            job.error = "Cancelled on shutdown."
            job.finished_at = time.time()

    async def _yield_card(self, why: str) -> YieldOutcome:
        if self._active_job is not None:
            return "refused"
        api_url = (self._last_api_url or "").rstrip("/")
        if not api_url:
            self._warm_loaded = False
            self._vram_free_before_use = None
            return "nothing_to_give"
        try:
            client = self._client_getter()
            resp = await client.get(f"{api_url}/queue", timeout=3.0)
            if resp.status_code == 200:
                qdata = resp.json()
                if isinstance(qdata, dict):
                    if (qdata.get("queue_running") or []) or (qdata.get("queue_pending") or []):
                        return "refused"
        except (httpx.ConnectError, httpx.ConnectTimeout):
            self._warm_loaded = False
            self._vram_free_before_use = None
            return "nothing_to_give"
        except Exception as exc:
            logger.debug("ComfyUI /queue check failed during yield (%s): %s", why, exc)
        return await self._post_free_and_wait_vram(api_url, while_stopping=self._shutting_down)

    async def _post_free_and_wait_vram(self, api_url: str, *, while_stopping: bool) -> YieldOutcome:
        api_url = api_url.rstrip("/")
        free_before = await self._read_vram_free(while_stopping=while_stopping)
        try:
            client = self._client_getter()
            resp = await client.post(
                f"{api_url}/free",
                json={"unload_models": True, "free_memory": True},
                timeout=10.0,
            )
            if resp.status_code >= 400:
                logger.warning("ComfyUI POST %s/free returned HTTP %s", api_url, resp.status_code)
                return "could_not_let_go"
        except (httpx.ConnectError, httpx.ConnectTimeout):
            self._warm_loaded = False
            self._vram_free_before_use = None
            return "nothing_to_give"
        except Exception as exc:
            logger.warning("ComfyUI POST %s/free failed: %s", api_url, exc)
            return "could_not_let_go"

        if free_before is None:
            if self._no_probe_grace_s > 0.0:
                await asyncio.sleep(self._no_probe_grace_s)
            _commit_memory.forget_vram_reading()
            self._warm_loaded = False
            self._vram_free_before_use = None
            return "let_go"

        deadline = time.monotonic() + self._vram_free_timeout_s
        baseline = self._vram_free_before_use
        after: Optional[int] = None
        while True:
            after = await self._read_vram_free(while_stopping=True)
            released = False
            if after is not None:
                if after >= free_before + self._vram_min_drop_mib:
                    released = True
                elif baseline is not None and after >= baseline - self._vram_tolerance_mib:
                    released = True
            if released:
                _commit_memory.forget_vram_reading()
                self._warm_loaded = False
                self._vram_free_before_use = None
                return "let_go"
            if time.monotonic() >= deadline:
                logger.warning(
                    "ComfyUI at %s did not release VRAM within %.1fs after POST /free "
                    "(free_before=%s MiB, after=%s MiB, baseline=%s MiB)",
                    api_url,
                    self._vram_free_timeout_s,
                    free_before,
                    after,
                    baseline,
                )
                return "could_not_let_go"
            await asyncio.sleep(self._vram_poll_s)

    def _schedule_idle_unload(self, api_url: str) -> None:
        self._cancel_idle_task()
        if self._shutting_down:
            return
        delay = get_comfyui_idle_unload_s()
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
            try:
                client = self._client_getter()
                resp = await client.get(f"{api_url}/queue", timeout=3.0)
                if resp.status_code == 200:
                    qdata = resp.json()
                    if isinstance(qdata, dict) and (
                        (qdata.get("queue_running") or []) or (qdata.get("queue_pending") or [])
                    ):
                        return
            except (httpx.ConnectError, httpx.ConnectTimeout):
                pass
            except Exception as exc:
                logger.debug("ComfyUI /queue check failed during idle unload: %s", exc)
                return
            if (
                epoch != self._idle_epoch
                or self._shutting_down
                or self._active_job is not None
                or self._pending
                or not self.card_lease.granted
            ):
                return
            outcome = await self._post_free_and_wait_vram(api_url, while_stopping=False)
            if outcome in ("let_go", "nothing_to_give"):
                self.card_lease.release_when_empty("idle_unload")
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
            if self._last_api_url and self._active_job is None:
                try:
                    await self._post_free_and_wait_vram(self._last_api_url, while_stopping=True)
                except Exception as exc:
                    logger.debug("ComfyUI POST /free during shutdown failed: %s", exc)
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
