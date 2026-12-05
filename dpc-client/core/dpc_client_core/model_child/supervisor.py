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
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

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
    handler: str = "fake"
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
    reader_thread: Optional[threading.Thread] = None
    stopping: bool = False
    stop_reason: str = "stopped"
    stop_kind: Optional[str] = "idle_unload"
    announced: bool = False
    ended: bool = False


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


def _kill_process_tree(proc: subprocess.Popen, job: Any = None) -> None:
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
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return

    # POSIX: gather descendants first in case intermediate parents die before killpg.
    descendants = []
    try:
        import psutil
        descendants = psutil.Process(pid).children(recursive=True)
    except Exception:
        descendants = []
    try:
        pgid = os.getpgid(pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    for child in reversed(descendants):
        try:
            child.kill()
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


class ModelChild:
    """Supervises one idle-exiting background model child process over framed pipes."""

    def __init__(self, config: ChildConfig) -> None:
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
                and self._state.proc.poll() is None
            )

    @property
    def pid(self) -> Optional[int]:
        with self._lock:
            return self._state.pid if self._state and self._state.proc.poll() is None else None

    @property
    def log_path(self) -> Path:
        safe = _SAFE_NAME_RE.sub("_", self.config.model_name).strip("_") or "model"
        base = self.config.log_dir if self.config.log_dir is not None else (dpc_home() / "logs")
        return Path(base) / f"model_child_{safe}.log"

    @property
    def circuit_open(self) -> bool:
        with self._lock:
            return self._circuit_open_until is not None and self._clock() < self._circuit_open_until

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
        req, eff_timeout = await asyncio.to_thread(
            self._enqueue_request, op, params or {}, payload, priority, timeout
        )
        afut = asyncio.wrap_future(req.future)
        try:
            return await asyncio.wait_for(asyncio.shield(afut), timeout=eff_timeout)
        except asyncio.TimeoutError as exc:
            await asyncio.to_thread(self._handle_timeout, req, eff_timeout)
            raise ChildTimeoutError(
                f"model_child {self.config.model_name} timed out after {eff_timeout:.2f}s on op {op!r}",
                timeout_s=eff_timeout,
            ) from exc

    def yield_if_idle(self) -> bool:
        """Exit immediately with `swap` when idle and the card is requested; False if busy."""
        with self._lock:
            if self._state is None or self._state.ended:
                return False
            if self._active is not None or self._queue:
                return False
        self.stop(stop_kind="swap")
        return True

    def check_idle(self) -> bool:
        """Stop with `idle_unload` when idle timeout has elapsed (supports manual clocks)."""
        with self._lock:
            if self.config.idle_timeout_s <= 0:
                return False
            if self._state is None or self._state.ended:
                return False
            if self._active is not None or self._queue:
                return False
            if self._clock() - self._last_active_at < self.config.idle_timeout_s:
                return False
        self.stop(stop_kind="idle_unload")
        return True

    def cancel(self) -> None:
        """Cancel running/queued calls immediately by killing the child tree (ADR-055 D2/D6)."""
        self.stop(stop_kind="cancelled", force=True)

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
        with self._lock:
            self._cancel_idle_timer_locked()
            state = self._state
            if state is None:
                return
            state.stopping = True
            state.stop_reason = "backend_stop" if backend_stop else "stopped"
            state.stop_kind = None if backend_stop else stop_kind
            self._announce_stop_locked(state, state.stop_reason, state.stop_kind)

            err: ChildError = (
                ChildCancelledError(f"model_child {self.config.model_name} cancelled")
                if stop_kind == "cancelled"
                else ChildDiedError(f"model_child {self.config.model_name} stopped ({state.stop_kind or state.stop_reason})")
            )
            self._fail_pending_locked(err)

            if not force and state.proc.poll() is None and state.proc.stdin is not None:
                try:
                    write_frame(
                        state.proc.stdin,
                        {"id": f"shutdown-{uuid.uuid4().hex[:8]}", "op": "shutdown", "params": {}},
                        max_json_bytes=self.config.max_json_bytes,
                        max_payload_bytes=self.config.max_payload_bytes,
                    )
                except OSError:
                    pass
                try:
                    state.proc.stdin.close()
                except OSError:
                    pass

        if not force and state.proc.poll() is None:
            try:
                state.proc.wait(timeout=self.config.stop_grace_s)
            except subprocess.TimeoutExpired:
                pass

        if state.proc.poll() is None or force:
            _kill_process_tree(state.proc, state.job)
            try:
                state.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        elif state.job is not None:
            try:
                state.job.close()
            except Exception:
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

    def _enqueue_request(
        self,
        op: str,
        params: Dict[str, Any],
        payload: bytes,
        priority: int,
        timeout: Optional[float],
    ) -> Tuple[_PendingRequest, float]:
        eff_timeout = self.config.default_timeout_s if timeout is None else float(timeout)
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

            if self._state is None or self._state.ended or self._state.proc.poll() is not None:
                self._start_locked()

            self._seq += 1
            fut: concurrent.futures.Future = concurrent.futures.Future()
            req = _PendingRequest(
                req_id=f"req-{self._seq}-{uuid.uuid4().hex[:6]}",
                op=op,
                params=params,
                payload=payload,
                priority=priority,
                seq=self._seq,
                future=fut,
            )
            if self._active is None:
                self._active = req
                self._send_request_locked(self._state, req)
            else:
                heapq.heappush(self._queue, req)
            return req, eff_timeout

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

        try:
            _procreg.get_registry().register(
                proc.pid,
                launcher="model_child",
                launcher_kind="subsystem",
                command=f"model_child:{self.config.model_name}",
                log_paths=(log_path,),
            )
        except Exception:
            logger.debug("registry registration failed for model_child pid %s", proc.pid, exc_info=True)

        state = _ChildProcess(generation=gen, proc=proc, pid=proc.pid, job=job, log_path=log_path)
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

    def _send_request_locked(self, state: Optional[_ChildProcess], req: _PendingRequest) -> None:
        if state is None or state.proc.stdin is None:
            req.future.set_exception(ChildDiedError("model_child pipe is not open"))
            return
        try:
            write_frame(
                state.proc.stdin,
                {"id": req.req_id, "op": req.op, "params": req.params},
                req.payload,
                max_json_bytes=self.config.max_json_bytes,
                max_payload_bytes=self.config.max_payload_bytes,
            )
        except OSError as exc:
            self._active = None
            req.future.set_exception(ChildDiedError(f"failed writing request to model_child: {exc}"))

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
                if active is not None and msg.get("id") == active.req_id:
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
            self._active = nxt
            self._send_request_locked(state, nxt)
            return
        self._last_active_at = self._clock()
        self._arm_idle_timer_locked()

    def _on_pipe_closed(self, state: _ChildProcess, cause: Optional[Exception]) -> None:
        try:
            state.proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        if state.job is not None:
            try:
                state.job.close()
            except Exception:
                pass
        self._close_streams(state.proc)

        died_cb = None
        circuit_cb = None
        death_args: Optional[Tuple[str, Optional[int], str]] = None
        circuit_args: Optional[Tuple[str, int, float, str]] = None

        with self._lock:
            self._cancel_idle_timer_locked()
            self._finish_registry_locked(state)
            if self._state is state:
                self._state = None

            if state.stopping:
                err: ChildError = (
                    ChildCancelledError(f"model_child {self.config.model_name} cancelled")
                    if state.stop_kind == "cancelled"
                    else ChildDiedError(f"model_child {self.config.model_name} stopped")
                )
                self._fail_pending_locked(err)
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
                circuit_cb = self.config.on_circuit_open
                circuit_args = (self.config.model_name, len(self._deaths), self.config.circuit_cooldown_s, tail)
            died_cb = self.config.on_child_died
            death_args = (self.config.model_name, rc, tail)

            self._fail_pending_locked(
                ChildDiedError(
                    f"model_child {self.config.model_name} died (exit={rc}){detail}",
                    exit_code=rc,
                    log_tail=tail,
                )
            )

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
                return
            state = self._state
            if state is not None and not state.ended:
                state.stopping = True
                state.stop_reason = "timeout"
                state.stop_kind = None
                self._announce_stop_locked(state, "timeout", None)
                state_to_kill = state
            self._fail_pending_locked(
                ChildTimeoutError(
                    f"model_child {self.config.model_name} timed out after {eff_timeout:.2f}s",
                    timeout_s=eff_timeout,
                )
            )
        if state_to_kill is not None:
            _kill_process_tree(state_to_kill.proc, state_to_kill.job)
            try:
                state_to_kill.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            reader = state_to_kill.reader_thread
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=2.0)
            if reader is None or not reader.is_alive():
                self._close_streams(state_to_kill.proc)
            with self._lock:
                self._finish_registry_locked(state_to_kill)
                if self._state is state_to_kill:
                    self._state = None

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

    def _fail_pending_locked(self, exc: ChildError) -> None:
        if self._active is not None:
            if not self._active.future.done():
                self._active.future.set_exception(exc)
            self._active = None
        while self._queue:
            queued = heapq.heappop(self._queue)
            if not queued.future.done():
                queued.future.set_exception(exc)

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self.config.idle_timeout_s <= 0 or self._state is None or self._state.ended:
            return
        timer = threading.Timer(self.config.idle_timeout_s, self._on_idle_timer)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _on_idle_timer(self) -> None:
        self.check_idle()

    @staticmethod
    def _close_streams(proc: subprocess.Popen) -> None:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
