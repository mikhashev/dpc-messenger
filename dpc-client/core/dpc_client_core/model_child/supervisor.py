"""Backend supervisor for ADR-055 S1 background model child processes."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import heapq
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from dpc_protocol.paths import dpc_home

from .. import job_object as _job_obj
from .. import process_registry as _procreg
from .errors import (
    ChildCancelledError,
    ChildCircuitOpenError,
    ChildDiedError,
    ChildError,
    ChildTimeoutError,
    ProtocolError,
    error_for_code,
)
from .protocol import MAX_JSON_BYTES, MAX_PAYLOAD_BYTES, read_frame, write_frame

logger = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


@dataclasses.dataclass
class ChildConfig:
    """Configuration for one supervised background model child (ADR-055 D1–D6)."""

    model_name: str
    handler: str
    idle_timeout_s: float = 30.0
    default_timeout_s: float = 60.0
    stop_grace_s: float = 5.0
    death_window_s: float = 600.0
    max_deaths: int = 3
    circuit_cooldown_s: float = 600.0
    log_dir: Optional[Path] = None
    max_log_bytes: int = 10 * 1024 * 1024
    log_tail_lines: int = 20
    log_tail_max_bytes: int = 8192
    max_json_bytes: int = MAX_JSON_BYTES
    max_payload_bytes: int = MAX_PAYLOAD_BYTES
    cpu_only: bool = False
    extra_env: Optional[Dict[str, str]] = None
    python_executable: Optional[str] = None
    on_circuit_open: Optional[Callable[[str, int, float, str], None]] = None
    on_child_died: Optional[Callable[[str, Optional[int], str], None]] = None
    clock: Callable[[], float] = time.monotonic


@dataclasses.dataclass
class _PendingRequest:
    req_id: str
    op: str
    params: Dict[str, Any]
    payload: bytes
    priority: int
    seq: int
    generation: int
    future: concurrent.futures.Future

    def __lt__(self, other: "_PendingRequest") -> bool:
        return (self.priority, self.seq) < (other.priority, other.seq)


@dataclasses.dataclass
class _ChildProcess:
    generation: int
    proc: subprocess.Popen
    pid: int
    job: Any
    log_path: Path
    pgid: Optional[int] = None
    reader_thread: Optional[threading.Thread] = None
    stopping: bool = False
    stop_reason: str = "stopped"
    stop_kind: Optional[str] = "idle_unload"
    announced: bool = False
    ended: bool = False
    shutdown_sent: bool = False
    done_event: threading.Event = dataclasses.field(default_factory=threading.Event)


def _read_log_tail(log_path: Path, max_lines: int, max_bytes: int) -> str:
    """Read only the bounded tail of `log_path`, safe even when logs are huge."""
    try:
        if not log_path.is_file():
            return ""
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max(1, max_bytes))
            fh.seek(start)
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if start > 0 and len(lines) > 1:
            lines = lines[1:]  # drop partial first line from mid-line seek
        return "\n".join(lines[-max(1, max_lines):])
    except OSError:
        return ""


def _snapshot_descendants(pid: int) -> List[Any]:
    """Capture live descendant process handles before a graceful stop exits the root."""
    try:
        import psutil
        return psutil.Process(pid).children(recursive=True)
    except Exception:
        return []


def _kill_process_tree(
    proc: subprocess.Popen,
    job: Any = None,
    *,
    pgid: Optional[int] = None,
    descendants: Sequence[Any] = (),
) -> None:
    """Terminate the child and every descendant across Windows, Linux, and macOS."""
    pid = proc.pid
    if sys.platform == "win32":
        if job is not None:
            try:
                job.kill()
            except Exception:
                logger.debug("job kill failed for model_child pid %s", pid, exc_info=True)
            finally:
                try:
                    job.close()
                except Exception:
                    pass
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        elif job is None:
            for child in reversed(list(descendants)):
                try:
                    child.kill()
                except Exception:
                    pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return

    # POSIX: merge pre-snapshotted and live descendants in case root already exited.
    live_descendants: List[Any] = []
    if proc.poll() is None:
        live_descendants = _snapshot_descendants(pid)
    all_descendants: List[Any] = []
    seen_pids = set()
    for item in (*descendants, *live_descendants):
        item_pid = getattr(item, "pid", None)
        key = item_pid if item_pid is not None else id(item)
        if key in seen_pids:
            continue
        seen_pids.add(key)
        all_descendants.append(item)

    target_pgid = pgid
    if target_pgid is None:
        try:
            target_pgid = os.getpgid(pid)
        except OSError:
            target_pgid = None
    if target_pgid is not None:
        try:
            if target_pgid != os.getpgrp():
                os.killpg(target_pgid, getattr(signal, "SIGKILL", 9))
        except OSError:
            pass
    for child in reversed(all_descendants):
        try:
            child.kill()
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


# Every supervisor built in this process, so a person's Kill of a `model_child` row of the Agent
# map finds the one that holds the pid (`supervisor_holding`). Weak: a supervisor its owner dropped
# is not kept alive by this list.
_SUPERVISORS: "weakref.WeakSet[ModelChild]" = weakref.WeakSet()
_SUPERVISORS_LOCK = threading.Lock()


def supervisor_holding(pid: int) -> Optional["ModelChild"]:
    """The supervisor whose live child process is `pid`, or None."""
    with _SUPERVISORS_LOCK:
        supervisors = list(_SUPERVISORS)
    for child in supervisors:
        if child.holds_pid(pid):
            return child
    return None


class ModelChild:
    """Supervises one idle-exiting background model child process over framed pipes."""

    def __init__(self, config: ChildConfig) -> None:
        with _SUPERVISORS_LOCK:
            _SUPERVISORS.add(self)
        self.config = config
        self._clock = config.clock
        self._lock = threading.RLock()
        self._state: Optional[_ChildProcess] = None
        self._generation = 0
        self._seq = 0
        self._active: Optional[_PendingRequest] = None
        self._queue: List[_PendingRequest] = []
        self._last_active_at: float = self._clock()
        self._idle_timer: Optional[threading.Timer] = None
        self._deaths: List[float] = []
        self._circuit_open_until: Optional[float] = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return (
                self._state is not None
                and not self._state.ended
                and not self._state.stopping
                and self._state.proc.poll() is None
            )

    @property
    def pid(self) -> Optional[int]:
        with self._lock:
            return self._state.pid if self._state and self._state.proc.poll() is None else None

    @property
    def generation(self) -> Optional[int]:
        """The number of the live child process (one more per start), or None when none runs."""
        with self._lock:
            state = self._state
            if state is None or state.ended or state.stopping or state.proc.poll() is not None:
                return None
            return state.generation

    @property
    def log_path(self) -> Path:
        safe = _SAFE_NAME_RE.sub("_", self.config.model_name).strip("_") or "model"
        base = self.config.log_dir if self.config.log_dir is not None else (dpc_home() / "logs")
        return Path(base) / f"model_child_{safe}.log"

    @property
    def circuit_open(self) -> bool:
        with self._lock:
            return self._circuit_open_until is not None and self._clock() < self._circuit_open_until

    def breaker_state(self) -> Tuple[List[float], Optional[float]]:
        """Return a snapshot of recent death timestamps and cooldown deadline under the lock."""
        with self._lock:
            return (list(self._deaths), self._circuit_open_until)

    def restore_breaker_state(
        self, deaths: Sequence[float], circuit_open_until: Optional[float]
    ) -> None:
        """Restore circuit-breaker history onto a replacement supervisor (caller holds policy)."""
        with self._lock:
            self._deaths = list(deaths)
            self._circuit_open_until = circuit_open_until

    def call(
        self,
        op: str,
        params: Optional[Dict[str, Any]] = None,
        payload: bytes = b"",
        *,
        priority: int = 10,
        timeout: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], bytes]:
        """Blocking RPC from plain worker threads; safe to share concurrently with asyncio."""
        req, eff_timeout = self._enqueue_request(op, params or {}, payload, priority, timeout)
        try:
            return req.future.result(timeout=eff_timeout)
        except concurrent.futures.TimeoutError as exc:
            self._handle_timeout(req, eff_timeout)
            raise ChildTimeoutError(
                f"model_child {self.config.model_name} timed out after {eff_timeout:.2f}s on op {op!r}",
                timeout_s=eff_timeout,
            ) from exc

    async def acall(
        self,
        op: str,
        params: Optional[Dict[str, Any]] = None,
        payload: bytes = b"",
        *,
        priority: int = 10,
        timeout: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], bytes]:
        """Non-blocking RPC from asyncio coroutines using the same shared reader thread."""
        enq_task = asyncio.ensure_future(
            asyncio.to_thread(self._enqueue_request, op, params or {}, payload, priority, timeout)
        )
        cancelled_during_enqueue = False
        while not enq_task.done():
            try:
                await asyncio.shield(enq_task)
            except asyncio.CancelledError:
                cancelled_during_enqueue = True
        if cancelled_during_enqueue:
            if not enq_task.cancelled() and enq_task.exception() is None:
                req, _ = enq_task.result()
                await self._acancel_request(req)
            raise asyncio.CancelledError
        req, eff_timeout = enq_task.result()
        afut = asyncio.wrap_future(req.future)
        try:
            return await asyncio.wait_for(asyncio.shield(afut), timeout=eff_timeout)
        except asyncio.TimeoutError as exc:
            afut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            await asyncio.to_thread(self._handle_timeout, req, eff_timeout)
            raise ChildTimeoutError(
                f"model_child {self.config.model_name} timed out after {eff_timeout:.2f}s on op {op!r}",
                timeout_s=eff_timeout,
            ) from exc
        except asyncio.CancelledError:
            afut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            await self._acancel_request(req)
            raise
        except BaseException:
            # Consume late ChildCancelledError / ChildDiedError if cancelled externally.
            afut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            raise

    async def _acancel_request(self, req: _PendingRequest) -> bool:
        """Run `_handle_cancel` without letting repeated coroutine cancels orphan it."""
        task = asyncio.ensure_future(asyncio.to_thread(self._handle_cancel, req))
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                pass
        return bool(task.result())

    def _handle_cancel(self, req: _PendingRequest) -> bool:
        """Cancel only `req`; kill the child only when active is orphaned and no queue remains."""
        state_to_kill: Optional[_ChildProcess] = None
        with self._lock:
            req.future.cancel()
            self._queue = [
                item for item in self._queue if item is not req and not item.future.done()
            ]
            heapq.heapify(self._queue)
            active_orphaned = self._active is not None and (
                self._active is req or self._active.future.cancelled()
            )
            if not active_orphaned or self._queue:
                return False
            active_req = self._active
            self._active = None
            state = self._state
            if (
                state is not None
                and active_req is not None
                and state.generation == active_req.generation
                and not state.ended
                and not state.stopping
            ):
                self._cancel_idle_timer_locked()
                state.stopping = True
                state.stop_reason = "stopped"
                state.stop_kind = "cancelled"
                self._announce_stop_locked(state, "stopped", "cancelled")
                state_to_kill = state
        if state_to_kill is None:
            return False
        try:
            self._terminate_killed_state(state_to_kill)
            with self._lock:
                self._finish_registry_locked(state_to_kill)
                if self._state is state_to_kill:
                    self._state = None
                self._last_active_at = self._clock()
        finally:
            state_to_kill.done_event.set()
        return True

    def yield_if_idle(self) -> bool:
        """Exit immediately with `swap` when idle and the card is requested; False if busy."""
        return self._stop_impl(stop_kind="swap", only_if_idle=True)

    def stop_if_idle(self, stop_kind: Optional[str] = "idle_unload") -> bool:
        """Stop now when no call is running or queued (a failed load); False when siblings wait."""
        return self._stop_impl(stop_kind=stop_kind, only_if_idle=True)

    def check_idle(self) -> bool:
        """Stop with `idle_unload` when idle timeout has elapsed (supports manual clocks)."""
        return self._stop_impl(
            stop_kind="idle_unload",
            only_if_idle=True,
            require_idle_timeout=True,
        )

    def cancel(self) -> None:
        """Cancel running/queued calls immediately by killing the child tree (ADR-055 D2/D6)."""
        self.stop(stop_kind="cancelled", force=True)

    def holds_pid(self, pid: int) -> bool:
        """Whether `pid` is this supervisor's child process and it has not ended."""
        with self._lock:
            state = self._state
            return state is not None and state.pid == pid and not state.ended

    def stop_by_hand(self) -> bool:
        """A person's Kill from the Agent map: kill the child tree now, with no shutdown frame
        and no grace, the registry entry ending `stopped` with `ui_stop`; a call running or
        queued fails with `ChildDiedError` (its owner's path for a stopped child). The next call
        starts a new child. False when no child runs."""
        return self._stop_impl(stop_kind="ui_stop", force=True)

    def shutdown(self) -> None:
        """Orderly backend shutdown stop."""
        self.stop(stop_kind=None, backend_stop=True)

    def stop(
        self,
        stop_kind: Optional[str] = "idle_unload",
        *,
        force: bool = False,
        backend_stop: bool = False,
    ) -> None:
        """Ask the child to exit cleanly, wait up to `stop_grace_s`, then kill the tree."""
        self._stop_impl(stop_kind, force=force, backend_stop=backend_stop)

    def _stop_impl(
        self,
        stop_kind: Optional[str],
        *,
        force: bool = False,
        backend_stop: bool = False,
        only_if_idle: bool = False,
        require_idle_timeout: bool = False,
    ) -> bool:
        with self._lock:
            state = self._state
            if state is None or state.ended:
                return False
            if only_if_idle and (state.stopping or self._active is not None or self._queue):
                return False
            if require_idle_timeout and (
                self.config.idle_timeout_s <= 0
                or self._clock() - self._last_active_at < self.config.idle_timeout_s
            ):
                return False

            self._cancel_idle_timer_locked()
            state.stopping = True
            state.stop_reason = "backend_stop" if backend_stop else "stopped"
            state.stop_kind = None if backend_stop else stop_kind
            self._announce_stop_locked(state, state.stop_reason, state.stop_kind)

            err: ChildError = (
                ChildCancelledError(f"model_child {self.config.model_name} cancelled")
                if stop_kind == "cancelled"
                else ChildDiedError(
                    f"model_child {self.config.model_name} stopped ({state.stop_kind or state.stop_reason})"
                )
            )
            self._fail_pending_locked(err, generation=state.generation)
            send_graceful = not force and not state.shutdown_sent
            if send_graceful:
                state.shutdown_sent = True

        try:
            pre_descendants = _snapshot_descendants(state.pid)
            if send_graceful and state.proc.poll() is None and state.proc.stdin is not None:
                try:
                    write_frame(
                        state.proc.stdin,
                        {"id": f"shutdown-{uuid.uuid4().hex[:8]}", "op": "shutdown", "params": {}},
                        max_json_bytes=self.config.max_json_bytes,
                        max_payload_bytes=self.config.max_payload_bytes,
                    )
                except (OSError, ValueError, ProtocolError):
                    pass
                try:
                    state.proc.stdin.close()
                except (OSError, ValueError):
                    pass

            if not force and state.proc.poll() is None:
                try:
                    state.proc.wait(timeout=self.config.stop_grace_s)
                except subprocess.TimeoutExpired:
                    pass

            # Reap any lingering descendants even when the worker itself exited cleanly.
            _kill_process_tree(
                state.proc,
                state.job,
                pgid=state.pgid,
                descendants=pre_descendants,
            )
            state.job = None
            if state.proc.poll() is None:
                try:
                    state.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

            reader = state.reader_thread
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=2.0)
            if reader is None or not reader.is_alive():
                self._close_streams(state.proc)

            with self._lock:
                self._finish_registry_locked(state)
                if self._state is state:
                    self._state = None
                self._last_active_at = self._clock()
        finally:
            state.done_event.set()
        return True

    def _enqueue_request(
        self,
        op: str,
        params: Dict[str, Any],
        payload: bytes,
        priority: int,
        timeout: Optional[float],
    ) -> Tuple[_PendingRequest, float]:
        eff_timeout = self.config.default_timeout_s if timeout is None else float(timeout)
        real_deadline = time.monotonic() + eff_timeout
        while True:
            wait_state: Optional[_ChildProcess] = None
            with self._lock:
                self._cancel_idle_timer_locked()
                now = self._clock()
                if self._circuit_open_until is not None:
                    if now < self._circuit_open_until:
                        remaining = self._circuit_open_until - now
                        raise ChildCircuitOpenError(
                            f"model_child {self.config.model_name} paused for {int(round(remaining))}s "
                            f"after {len(self._deaths)} crashes",
                            retry_after_s=remaining,
                            death_count=len(self._deaths),
                        )
                    self._circuit_open_until = None
                    self._deaths.clear()

                if self._state is not None and self._state.stopping:
                    if self._state.stop_reason == "backend_stop":
                        raise ChildDiedError(
                            f"model_child {self.config.model_name} is stopping (backend_stop)"
                        )
                    wait_state = self._state
                else:
                    if (
                        self._state is None
                        or self._state.ended
                        or self._state.proc.poll() is not None
                    ):
                        if self._state is not None:
                            stale = self._state
                            self._fail_pending_locked(
                                ChildDiedError(
                                    f"model_child {self.config.model_name} died before dispatch"
                                ),
                                generation=stale.generation,
                            )
                            self._finish_registry_locked(stale)
                            self._state = None
                            stale.done_event.set()
                        self._start_locked()
                        assert self._state is not None
                        if self._queue:
                            self._rebind_queue_locked(self._state)

                    assert self._state is not None
                    self._seq += 1
                    fut: concurrent.futures.Future = concurrent.futures.Future()
                    req = _PendingRequest(
                        req_id=f"req-{self._seq}-{uuid.uuid4().hex[:6]}",
                        op=op,
                        params=params,
                        payload=payload,
                        priority=priority,
                        seq=self._seq,
                        generation=self._state.generation,
                        future=fut,
                    )
                    if self._active is None:
                        self._active = req
                        if not self._send_request_locked(self._state, req):
                            if (
                                self._active is None
                                and not self._queue
                                and self._state is not None
                                and not self._state.stopping
                                and not self._state.ended
                            ):
                                self._last_active_at = self._clock()
                                self._arm_idle_timer_locked()
                    else:
                        heapq.heappush(self._queue, req)
                    remaining_timeout = max(0.01, real_deadline - time.monotonic())
                    return req, remaining_timeout

            remaining = real_deadline - time.monotonic()
            if remaining <= 0 or not wait_state.done_event.wait(timeout=remaining):
                raise ChildTimeoutError(
                    f"model_child {self.config.model_name} timed out after {eff_timeout:.2f}s waiting for stopping child",
                    timeout_s=eff_timeout,
                )

    def _build_command(self, log_path: Path) -> List[str]:
        exe = self.config.python_executable or sys.executable
        child_args = [
            "--handler", self.config.handler,
            "--log-file", str(log_path),
            "--max-log-bytes", str(self.config.max_log_bytes),
            "--max-json-bytes", str(self.config.max_json_bytes),
            "--max-payload-bytes", str(self.config.max_payload_bytes),
        ]
        if getattr(sys, "frozen", False) and self.config.python_executable is None:
            return [exe, "--dpc-model-child", *child_args]
        return [exe, "-m", "dpc_client_core.model_child.worker", *child_args]

    def _build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        if self.config.cpu_only:
            env["CUDA_VISIBLE_DEVICES"] = "-1"
        if self.config.extra_env:
            env.update(self.config.extra_env)
        return env

    def _start_locked(self) -> None:
        registry = _procreg.get_registry()
        try:
            registry.check_open("model_child", "subsystem")
        except _procreg.ProcessRegistryClosed as exc:
            raise ChildDiedError(
                f"model_child {self.config.model_name} cannot start: {exc}"
            ) from None

        self._generation += 1
        gen = self._generation
        log_path = self.log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = self._build_command(log_path)
        env = self._build_env()

        popen_kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "env": env,
            "bufsize": 0,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = _CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        job = None
        pgid: Optional[int] = None
        try:
            if sys.platform == "win32":
                try:
                    job = _job_obj.create_command_job()
                    if job is not None:
                        job.enter(proc)
                except Exception:
                    logger.debug("could not assign model_child pid %s to CommandJob", proc.pid, exc_info=True)
                    if job is not None:
                        job.close()
                        job = None
            else:
                try:
                    pgid = os.getpgid(proc.pid)
                except OSError:
                    pgid = proc.pid

            registry.register(
                proc.pid,
                launcher="model_child",
                launcher_kind="subsystem",
                command=f"model_child:{self.config.model_name}",
                handle=proc,
                log=logger,
                log_paths=(log_path,),
            )

            state = _ChildProcess(
                generation=gen,
                proc=proc,
                pid=proc.pid,
                job=job,
                log_path=log_path,
                pgid=pgid,
            )
            reader = threading.Thread(
                target=self._reader_loop,
                args=(state,),
                name=f"model-child-reader-{self.config.model_name}-{gen}",
                daemon=True,
            )
            state.reader_thread = reader
            self._state = state
            self._last_active_at = self._clock()
            reader.start()
        except _procreg.ProcessRegistryClosed as exc:
            _kill_process_tree(proc, job, pgid=pgid)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            self._close_streams(proc)
            raise ChildDiedError(
                f"model_child {self.config.model_name} refused by process registry: {exc}"
            ) from None
        except BaseException:
            _kill_process_tree(proc, job, pgid=pgid)
            self._close_streams(proc)
            raise

    def _send_request_locked(self, state: Optional[_ChildProcess], req: _PendingRequest) -> bool:
        if state is None or state.proc.stdin is None or state.proc.stdin.closed:
            if self._active is req:
                self._active = None
            if not req.future.done():
                req.future.set_exception(ChildDiedError("model_child pipe is not open"))
            return False
        try:
            write_frame(
                state.proc.stdin,
                {"id": req.req_id, "op": req.op, "params": req.params},
                req.payload,
                max_json_bytes=self.config.max_json_bytes,
                max_payload_bytes=self.config.max_payload_bytes,
            )
            return True
        except ProtocolError as exc:
            if self._active is req:
                self._active = None
            if not req.future.done():
                req.future.set_exception(exc)
            return False
        except (OSError, ValueError) as exc:
            if self._active is req:
                self._active = None
            if not req.future.done():
                req.future.set_exception(ChildDiedError(f"failed writing request to model_child: {exc}"))
            return False

    def _reader_loop(self, state: _ChildProcess) -> None:
        stdout = state.proc.stdout
        cause: Optional[Exception] = None
        while True:
            if stdout is None:
                break
            try:
                msg, reply_payload = read_frame(
                    stdout,
                    max_json_bytes=self.config.max_json_bytes,
                    max_payload_bytes=self.config.max_payload_bytes,
                )
            except EOFError:
                break
            except (ProtocolError, OSError, ValueError) as exc:
                cause = exc
                break

            with self._lock:
                active = self._active
                if (
                    active is not None
                    and active.generation == state.generation
                    and msg.get("id") == active.req_id
                ):
                    self._active = None
                    if msg.get("ok"):
                        if not active.future.done():
                            active.future.set_result((msg.get("result") or {}, reply_payload))
                    else:
                        err_info = msg.get("error") if isinstance(msg.get("error"), dict) else {}
                        err_obj = error_for_code(
                            str(err_info.get("code", "internal_error")),
                            str(err_info.get("message", "worker error")),
                            err_info.get("details") if isinstance(err_info.get("details"), dict) else None,
                        )
                        if not active.future.done():
                            active.future.set_exception(err_obj)
                    self._dispatch_next_locked(state)

        self._on_pipe_closed(state, cause)

    def _dispatch_next_locked(self, state: _ChildProcess) -> None:
        if state.stopping or self._state is not state:
            return
        while self._queue:
            nxt = heapq.heappop(self._queue)
            if nxt.future.done():
                continue
            if nxt.generation > state.generation:
                heapq.heappush(self._queue, nxt)
                return
            if nxt.generation < state.generation:
                nxt.generation = state.generation
            self._active = nxt
            if self._send_request_locked(state, nxt):
                return
            if state.proc.stdin is None or state.proc.stdin.closed or state.proc.poll() is not None:
                return
        self._last_active_at = self._clock()
        self._arm_idle_timer_locked()

    def _on_pipe_closed(self, state: _ChildProcess, cause: Optional[Exception]) -> None:
        if not state.stopping:
            if isinstance(cause, ProtocolError):
                _kill_process_tree(state.proc, state.job, pgid=state.pgid)
                state.job = None
                try:
                    state.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            else:
                try:
                    state.proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                if state.proc.poll() is None:
                    _kill_process_tree(state.proc, state.job, pgid=state.pgid)
                    state.job = None
                    try:
                        state.proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                elif state.job is not None:
                    try:
                        state.job.close()
                    except Exception:
                        pass
                    state.job = None
        self._close_streams(state.proc)

        died_cb = None
        circuit_cb = None
        death_args: Optional[Tuple[str, Optional[int], str]] = None
        circuit_args: Optional[Tuple[str, int, float, str]] = None

        with self._lock:
            self._finish_registry_locked(state)
            is_current = self._state is state
            if is_current:
                self._cancel_idle_timer_locked()
                self._state = None

            if state.stopping:
                err: ChildError = (
                    ChildCancelledError(f"model_child {self.config.model_name} cancelled")
                    if state.stop_kind == "cancelled"
                    else ChildDiedError(f"model_child {self.config.model_name} stopped")
                )
                self._fail_pending_locked(
                    err,
                    generation=state.generation,
                    include_queue=(state.stop_reason != "timeout"),
                )
                if (
                    not is_current
                    and self._state is not None
                    and not self._state.stopping
                    and not self._state.ended
                ):
                    if state.stop_reason == "timeout" and self._queue:
                        self._rebind_queue_locked(self._state)
                    if self._active is None and self._queue:
                        self._dispatch_next_locked(self._state)
                # Orderly, timeout, and cancelled stops intentionally skip on_child_died /
                # on_circuit_open: the caller's unload/cancel path owns the single UI notification.
                return

            rc = _procreg.exit_code_of(state.proc.poll())
            tail = _read_log_tail(
                state.log_path, self.config.log_tail_lines, self.config.log_tail_max_bytes
            )
            detail = f": {cause}" if cause else ""
            logger.warning(
                "model_child %s died unexpectedly (exit=%s)%s%s",
                self.config.model_name,
                rc,
                detail,
                f"\n--- child log tail ---\n{tail}" if tail else "",
            )

            now = self._clock()
            cutoff = now - self.config.death_window_s
            self._deaths = [t for t in self._deaths if t >= cutoff]
            self._deaths.append(now)
            if len(self._deaths) >= self.config.max_deaths:
                self._circuit_open_until = now + self.config.circuit_cooldown_s
                logger.warning(
                    "model_child %s paused %ds after %d deaths in %ds",
                    self.config.model_name,
                    int(round(self.config.circuit_cooldown_s)),
                    len(self._deaths),
                    int(round(self.config.death_window_s)),
                )
                circuit_cb = self.config.on_circuit_open
                circuit_args = (self.config.model_name, len(self._deaths), self.config.circuit_cooldown_s, tail)
            died_cb = self.config.on_child_died
            death_args = (self.config.model_name, rc, tail)

            self._fail_pending_locked(
                ChildDiedError(
                    f"model_child {self.config.model_name} died (exit={rc}){detail}",
                    exit_code=rc,
                    log_tail=tail,
                ),
                generation=state.generation,
            )
            if not is_current and self._state is not None and self._active is None and self._queue:
                self._dispatch_next_locked(self._state)
            state.done_event.set()

        if died_cb is not None and death_args is not None:
            try:
                died_cb(*death_args)
            except Exception:
                logger.warning("on_child_died callback failed", exc_info=True)
        if circuit_cb is not None and circuit_args is not None:
            try:
                circuit_cb(*circuit_args)
            except Exception:
                logger.warning("on_circuit_open callback failed", exc_info=True)

    def _handle_timeout(self, req: _PendingRequest, eff_timeout: float) -> None:
        state_to_kill: Optional[_ChildProcess] = None
        with self._lock:
            if self._active is not req:
                req.future.cancel()
                self._queue = [item for item in self._queue if item is not req]
                heapq.heapify(self._queue)
                return
            self._active = None
            if not req.future.done():
                req.future.set_exception(
                    ChildTimeoutError(
                        f"model_child {self.config.model_name} timed out after {eff_timeout:.2f}s",
                        timeout_s=eff_timeout,
                    )
                )
            state = self._state
            if state is not None and state.generation == req.generation and not state.ended:
                state.stopping = True
                state.stop_reason = "timeout"
                state.stop_kind = None
                self._announce_stop_locked(state, "timeout", None)
                state_to_kill = state
        if state_to_kill is not None:
            try:
                self._terminate_killed_state(state_to_kill)
                with self._lock:
                    self._finish_registry_locked(state_to_kill)
                    if self._state is state_to_kill:
                        self._state = None
                    self._queue = [item for item in self._queue if not item.future.done()]
                    heapq.heapify(self._queue)
                    if self._queue:
                        if self._state is None:
                            try:
                                self._start_locked()
                            except Exception as exc:
                                err: ChildError = (
                                    exc
                                    if isinstance(exc, ChildError)
                                    else ChildDiedError(
                                        f"model_child {self.config.model_name} failed to restart: {exc}"
                                    )
                                )
                                self._fail_pending_locked(err, generation=state_to_kill.generation)
                        if (
                            self._state is not None
                            and not self._state.stopping
                            and not self._state.ended
                        ):
                            self._rebind_queue_locked(self._state)
                            if self._active is None and self._queue:
                                self._dispatch_next_locked(self._state)
            finally:
                state_to_kill.done_event.set()

    def _terminate_killed_state(self, state: _ChildProcess) -> None:
        """Kill a stopping child tree, wait briefly, and join/close reader streams."""
        pre_descendants = _snapshot_descendants(state.pid)
        _kill_process_tree(
            state.proc,
            state.job,
            pgid=state.pgid,
            descendants=pre_descendants,
        )
        state.job = None
        if state.proc.poll() is None:
            try:
                state.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        reader = state.reader_thread
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2.0)
        if reader is None or not reader.is_alive():
            self._close_streams(state.proc)

    def _rebind_queue_locked(self, target_state: _ChildProcess) -> None:
        """Bind any surviving queued requests from older generations to `target_state`."""
        kept: List[_PendingRequest] = []
        for item in self._queue:
            if item.future.done():
                continue
            if item.generation < target_state.generation:
                item.generation = target_state.generation
            kept.append(item)
        self._queue = kept
        heapq.heapify(self._queue)

    def _announce_stop_locked(self, state: _ChildProcess, reason: str, stop_kind: Optional[str]) -> None:
        if state.announced:
            return
        state.announced = True
        try:
            _procreg.get_registry().note_stop_sent(state.pid, reason, stop_kind)
        except Exception:
            pass

    def _finish_registry_locked(self, state: _ChildProcess) -> None:
        if state.ended:
            return
        state.ended = True
        rc = state.proc.poll()
        try:
            _procreg.get_registry().end(state.pid, rc)
        except Exception:
            pass

    def _fail_pending_locked(
        self,
        exc: ChildError,
        *,
        generation: Optional[int] = None,
        include_queue: bool = True,
    ) -> None:
        if self._active is not None and (generation is None or self._active.generation == generation):
            if not self._active.future.done():
                self._active.future.set_exception(exc)
            self._active = None
        if not include_queue:
            return
        kept: List[_PendingRequest] = []
        while self._queue:
            queued = heapq.heappop(self._queue)
            if generation is None or queued.generation == generation:
                if not queued.future.done():
                    queued.future.set_exception(exc)
            else:
                kept.append(queued)
        if kept:
            self._queue = kept
            heapq.heapify(self._queue)

    def _arm_idle_timer_locked(self, delay_s: Optional[float] = None) -> None:
        self._cancel_idle_timer_locked()
        if self.config.idle_timeout_s <= 0 or self._state is None or self._state.ended:
            return
        wait_s = self.config.idle_timeout_s if delay_s is None else max(0.02, float(delay_s))
        timer: Optional[threading.Timer] = None

        def _fire() -> None:
            self._on_idle_timer(timer)

        timer = threading.Timer(wait_s, _fire)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _on_idle_timer(self, fired_timer: Optional[threading.Timer] = None) -> None:
        with self._lock:
            if fired_timer is not None and self._idle_timer is not fired_timer:
                return
            self._idle_timer = None
            state = self._state
            if (
                state is None
                or state.ended
                or state.stopping
                or self._active is not None
                or self._queue
                or self.config.idle_timeout_s <= 0
            ):
                return
            remaining = self.config.idle_timeout_s - (self._clock() - self._last_active_at)
            if remaining > 0:
                logger.debug(
                    "model_child %s idle timer woke %.4fs early; re-arming",
                    self.config.model_name,
                    remaining,
                )
                self._arm_idle_timer_locked(delay_s=remaining)
                return
        self.check_idle()

    @staticmethod
    def _close_streams(proc: subprocess.Popen) -> None:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
