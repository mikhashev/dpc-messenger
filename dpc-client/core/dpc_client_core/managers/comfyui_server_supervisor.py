"""DPC starts and stops this node's ComfyUI itself (ADR-057 D1, slice S1).

Until S1 nobody owned the ComfyUI process: an agent started it through `run_shell`, at the cost
of approvals, as a descendant of its command, so a backend restart killed it mid-render.
`ComfyUIServerSupervisor` makes it a subsystem of the process registry, `comfyui_server`
(ADR-046), as the music engines are (`music/engine_base.py`):

- **Configured, or nothing.** `[comfyui] install_dir` (the folder holding `main.py`) and
  `[comfyui] python` are settings mirrored in config.ini, empty by default (Mike #173: no path in
  code). With both empty, or with `[comfyui] api_url` not a loopback http address, the supervisor
  does nothing and the tools behave as before S1.
- **The command.** `<python> <install_dir>/main.py --listen 127.0.0.1 --port <port of api_url>
  <extra_args>`; `extra_args` may not carry `--listen` or `--port` (`settings.split_comfyui_extra_args`).
  The child gets a process group of its own (a session on POSIX), streams to
  `<DPC home>/logs/comfyui-server.log`, and is entered in the process registry at its birth, so the
  orphan sweep of the next start finds it by pid and start time after a crash on Linux and macOS;
  on Windows the backend's kill-on-close job ends it with the backend.
- **On demand.** `ensure` is called by the ComfyUI tools (`wait=False`: a start is begun and the
  call returns "starting" at once) and by the card coordinator before it hands a job to ComfyUI
  (`wait=True`: the job waits in DPC's queue, its reason "ComfyUI is starting", until ComfyUI
  answers or the start fails). No approval is asked (D1).
- **Adopt, never kill.** A ComfyUI already answering at the address that DPC did not start is
  used and never stopped; its idle stays the coordinator's `POST /free`. Once adopted, a port still
  bound counts as the same ComfyUI (a busy one may answer slowly), so a job is not failed on one
  slow probe. A half-written install (one key of two, a path gone) starts nothing and uses what
  answers. **Not adopted**: the install's ComfyUI that holds (or, by its `--port`, will hold) the
  configured port and that the process registry knows as an agent command's (its command is an
  ancestor, its Windows command job holds it, or on POSIX its session is the command's). That
  process and its own subtree are killed through the registry (`swap_out_command`) and DPC starts
  its own; the rest of the command is left alone.
- **One start, one stop.** At most one start task and one stop task exist. A start waits for a
  stop under way (a job arriving during a stop waits for the exit); a stop cancels a start under
  way and stops its child, so Stop, Kill and the backend's stop reach a booting ComfyUI at once.
  The stop runs as its own task that a caller's cancel does not cut: the state, the registry's
  end and the coordinator's release of `external:comfyui-local` always follow it.
- **Idle stops the process.** After `[comfyui] idle_unload_s` with no job of DPC's left (queued,
  running or a batch's next item) and ComfyUI's `/queue` empty, the process is stopped
  (`stopped`/`idle_unload`) and the coordinator lets `external:comfyui-local` go.
- **The stop** is the music engines': CTRL_BREAK on Windows, SIGTERM to the group on POSIX, a kill
  after `STOP_GRACE_S` (15 s), at idle, by hand (the Agent map) and at the backend's stop.

Every coroutine runs on the owner loop (`on_the_owner_loop`).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .. import process_registry as _procreg
from ..music.engine_base import CREATION_NEW_PROCESS_GROUP, STOP_GRACE_S, now_text, port_free, rotate_log
from ..settings import split_comfyui_extra_args
from . import llama_server_supervisor as _sup

logger = logging.getLogger(__name__)

PROCESS_LAUNCHER = "comfyui_server"
LOOPBACK = "127.0.0.1"
# Hosts of `[comfyui] api_url` DPC supervises: it passes `--listen 127.0.0.1`, so a ComfyUI it
# starts answers there and nowhere else.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
LOG_NAME = "comfyui-server.log"
# A start takes about a minute (Mike #235); custom nodes installing their requirements on a first
# start take longer, and a job waits for it in DPC's queue, not in a tool call.
READY_TIMEOUT_S = 300.0
READY_POLL_S = 0.5
PROBE_TIMEOUT_S = 2.0
# An adopted ComfyUI busy rendering may answer slowly; it is given this long before a job is
# failed on it.
ADOPTED_PROBE_TIMEOUT_S = 10.0
# How long a tool looks at a start before it answers "starting" (the probe and the process walk
# of an answering ComfyUI fit in it).
TOOL_LOOK_S = PROBE_TIMEOUT_S + 1.0
# ComfyUI's own default when a command line names no --port (its `comfy/cli_args.py`).
COMFYUI_DEFAULT_PORT = 8188
# How often the idle watch looks, at most; a short idle_unload_s is looked at four times over.
IDLE_POLL_MAX_S = 5.0

STARTING_REASON = "ComfyUI is starting"
# The registry's stop word when a change of [comfyui] stops the running child for a new start: a
# person's change in the Background Models window (or of config.ini) is what stops it.
SETTINGS_CHANGED_STOP = "ui_stop"


@dataclass(frozen=True)
class ComfyUIServerConfig:
    """What a start of DPC's ComfyUI needs, read from `[comfyui]` at the start."""

    install_dir: Path
    python: Path
    extra_args: Tuple[str, ...]
    api_url: str
    port: int
    idle_unload_s: float

    @property
    def main_py(self) -> Path:
        return self.install_dir / "main.py"


@dataclass(frozen=True)
class ServerReadiness:
    """What `ensure` found. `state`: `not_supervised` (no install configured, or not this node's
    loopback address: the tools behave as before S1), `running` (DPC's, answering), `adopted` (a
    ComfyUI DPC did not start, used and never stopped; `message` names a half-written install when
    that is why), `starting`, `failed` (with `message`), `cancelled` (the waiter's `check` said
    stop)."""

    state: str
    message: str = ""

    @property
    def usable(self) -> bool:
        return self.state in ("not_supervised", "running", "adopted")


NOT_SUPERVISED = ServerReadiness("not_supervised")


def _normal_url(url: Any) -> str:
    return str(url or "").strip().rstrip("/").lower()


def read_server_config(values: Dict[str, Any]) -> Tuple[Optional[ComfyUIServerConfig], Optional[str]]:
    """`(config, None)` when DPC can start ComfyUI; `(None, None)` when it is not to supervise
    one (no install configured, or `api_url` not a loopback http address); `(None, why)` when the
    install is configured and cannot be started as written."""
    install = str(values.get("install_dir") or "").strip()
    python = str(values.get("python") or "").strip()
    if not install and not python:
        return None, None
    api_url = str(values.get("api_url") or "").strip().rstrip("/")
    parts = urlsplit(api_url)
    if parts.scheme.lower() != "http" or (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        return None, None
    if not install:
        return None, "[comfyui] install_dir is empty; name ComfyUI's folder (the one holding main.py)"
    if not python:
        return None, "[comfyui] python is empty; name the interpreter that runs ComfyUI's main.py"
    try:
        port = parts.port or 80
    except ValueError:
        return None, f"[comfyui] api_url {api_url} has no readable port"
    folder = Path(os.path.expanduser(install))
    interpreter = Path(os.path.expanduser(python))
    if not (folder / "main.py").is_file():
        return None, f"[comfyui] install_dir {folder} holds no main.py"
    if not interpreter.is_file():
        return None, f"[comfyui] python {interpreter} is not a file"
    try:
        extra = tuple(split_comfyui_extra_args(values.get("extra_args")))
    except ValueError as e:
        return None, str(e)
    try:
        idle = max(0.0, float(values.get("idle_unload_s") or 0.0))
    except (TypeError, ValueError):
        idle = 0.0
    return ComfyUIServerConfig(install_dir=folder, python=interpreter, extra_args=extra, api_url=api_url,
                               port=port, idle_unload_s=idle), None


def start_key(config: Optional[ComfyUIServerConfig]) -> Optional[Tuple[Any, ...]]:
    """What a running child was started with and a change of which needs a new start: the
    address, the folder, the interpreter and the extra arguments (not `idle_unload_s`, which the
    idle watch reads at each look)."""
    if config is None:
        return None
    return (_normal_url(config.api_url), config.port, os.path.normcase(str(config.install_dir)),
            os.path.normcase(str(config.python)), tuple(config.extra_args))


def build_command(config: ComfyUIServerConfig) -> List[str]:
    """The one command DPC starts ComfyUI with (ADR-057 D1)."""
    return [str(config.python), str(config.main_py), "--listen", LOOPBACK, "--port", str(config.port),
            *config.extra_args]


# -- an agent command's ComfyUI (ADR-057 D1, "Not adopted") ----------------------------------


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def runs_main_py(argv: List[str], cwd: Optional[str], main_py: Path) -> bool:
    """Whether a command line runs this install's `main.py`: an argument naming it, absolute or
    relative to the process's folder."""
    for arg in list(argv or [])[1:]:
        if not str(arg).lower().endswith("main.py"):
            continue
        path = Path(arg)
        if not path.is_absolute():
            if not cwd:
                continue
            path = Path(cwd) / path
        if _same_path(path, main_py):
            return True
    return False


def port_of_argv(argv: List[str]) -> int:
    """The port a ComfyUI command line will listen on: its `--port N` or `--port=N`, else
    ComfyUI's default."""
    args = [str(a) for a in (argv or [])]
    for i, arg in enumerate(args):
        if arg == "--port" and i + 1 < len(args):
            try:
                return int(args[i + 1])
            except ValueError:
                return COMFYUI_DEFAULT_PORT
        if arg.startswith("--port="):
            try:
                return int(arg.split("=", 1)[1])
            except ValueError:
                return COMFYUI_DEFAULT_PORT
    return COMFYUI_DEFAULT_PORT


@dataclass(frozen=True)
class AgentComfyUI:
    """An agent command's ComfyUI: the command's registry entry, and the topmost process of the
    install's ComfyUI under it (a venv's `python.exe` launcher above the interpreter, else the
    interpreter) with its start time, the identity the kill checks."""

    entry: Any
    pid: int
    start_time: Optional[float]


def _comfyui_processes(main_py: Path) -> Dict[int, Tuple[int, Optional[float], int]]:
    """{pid: (port it listens or will listen on, start time, parent pid)} of the live processes
    running this install's `main.py`. Walks psutil: off the event loop."""
    import psutil

    found: Dict[int, Tuple[int, Optional[float], int]] = {}
    for proc in psutil.process_iter(["pid", "cmdline", "cwd", "create_time", "ppid"]):
        try:
            info = proc.info
            argv = info.get("cmdline") or []
            if runs_main_py(argv, info.get("cwd"), main_py):
                found[int(info["pid"])] = (port_of_argv(argv), info.get("create_time"), info.get("ppid") or 0)
        except Exception:
            continue
    return found


def listener_pid(port: int) -> Optional[int]:
    """The process listening on `port` of this machine, or None when none does or the OS does not
    say (macOS without root, another user's socket on Linux)."""
    import psutil

    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port and conn.pid:
                return int(conn.pid)
    except Exception:
        return None
    return None


def _on_windows() -> bool:
    return os.name == "nt"


def _session_of(pid: int) -> int:
    return os.getsid(pid)


def _is_its_command(pid: int, entry: Any, registry: Any) -> bool:
    """Whether `pid` belongs to the open agent command `entry`: the command itself or an ancestor
    (checked by start time), a member of its Windows command job (which holds what the command
    left after its root exited), or on POSIX a process of its session (`run_supervised` starts each
    command in a session of its own, and the session keeps the root's pid as its id after the root
    exited: `nohup python main.py &`)."""
    if entry.pid == pid:
        return True
    identity = _procreg.probe_identity(entry.pid, entry.start_time)
    same = identity == "same"
    if same:
        try:
            import psutil

            if entry.pid in {p.pid for p in psutil.Process(pid).parents()}:
                return True
        except Exception:
            pass
    handle = registry.handle_of(entry.pid)
    if handle is not None:
        from ..dpc_agent.tools import process as _process

        job = _process._job_of(handle)
        if job is not None:
            members = job.members() or []
            if pid in members:
                return True
    # "gone" too: the root shell of `nohup python main.py &` has exited, its session has not.
    if identity in ("same", "gone") and not _on_windows():
        try:
            return _session_of(pid) == entry.pid
        except Exception:
            return False
    return False


def find_agent_comfyui(config: ComfyUIServerConfig, *, own_pid: Optional[int] = None) -> List[AgentComfyUI]:
    """The agent commands' ComfyUIs to replace: this install's, holding the configured port (the
    listener, when the OS names it) or, when nothing names a listener, started with that port on
    its command line. A listener that is not an agent command's means what answers is adopted, and
    an agent's ComfyUI on another port is none of DPC's business. Walks psutil: off the event loop."""
    registry = _procreg.get_registry()
    commands = registry.open_entries("tool")
    if not commands:
        return []
    procs = _comfyui_processes(config.main_py)
    listener = listener_pid(config.port)
    if listener is not None:
        candidates = [listener] if listener in procs else []
    else:
        candidates = [pid for pid, (port, _t, _pp) in procs.items() if port == config.port]
    found: List[AgentComfyUI] = []
    for pid in candidates:
        top = pid
        while procs.get(top, (0, None, 0))[2] in procs:  # a launcher above the interpreter
            top = procs[top][2]
        if top == own_pid or any(f.pid == top for f in found):
            continue
        for entry in commands:
            if _is_its_command(top, entry, registry):
                found.append(AgentComfyUI(entry=entry, pid=top, start_time=procs[top][1]))
                break
    return found


def swap_out_agent_comfyui(found: AgentComfyUI) -> Tuple[bool, str]:
    """Kill an agent command's ComfyUI and its own subtree through the registry; the rest of the
    command runs on. Blocks."""
    after, verdict, message = _procreg.get_registry().swap_out_command(
        found.entry.pid, found.entry.started_at, target_pid=found.pid, target_start_time=found.start_time)
    if after is None:
        # Already gone is as good as stopped; whether the address is free is looked at after.
        return verdict == "ended", message or verdict
    return _procreg.probe_identity(found.pid, found.start_time) != "same", verdict


def _port_of_url(api_url: str) -> Optional[int]:
    try:
        parts = urlsplit(api_url)
        return parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return None


# -- the supervisor -----------------------------------------------------------------------------


class ComfyUIServerSupervisor:
    """The ComfyUI DPC starts itself; one per backend (`get_comfyui_server_supervisor`)."""

    def __init__(
        self,
        *,
        settings_source: Optional[Callable[[], Dict[str, Any]]] = None,
        dpc_home: Optional[Path] = None,
        client_factory: Optional[Callable[[], Any]] = None,
        find_agent_comfyui_fn: Optional[Callable[..., List[Any]]] = None,
        swap_out_fn: Optional[Callable[[Any], Tuple[bool, str]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings_source = settings_source
        self._dpc_home = Path(dpc_home) if dpc_home is not None else None
        self._client_factory = client_factory
        self._find_agent_comfyui = find_agent_comfyui_fn or find_agent_comfyui
        self._swap_out = swap_out_fn or swap_out_agent_comfyui
        self._clock = clock
        self._proc: Any = None
        self._config: Optional[ComfyUIServerConfig] = None
        self._state = "stopped"
        self._reason: Optional[str] = None
        self._adopted_url: Optional[str] = None
        self._half_install_said: Optional[str] = None
        self._log_fh: Any = None
        self._start_task: Optional[asyncio.Task] = None
        self._stop_task: Optional[asyncio.Task] = None
        # The stop word a stop gives a start it cancels (its child is stopped with it).
        self._start_cancel_why: Optional[str] = None
        self._watch_task: Optional[asyncio.Task] = None
        self._idle_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._last_used = clock()

    # -- configuration ------------------------------------------------------------------------

    def _values(self) -> Dict[str, Any]:
        if self._settings_source is None:
            return {}
        try:
            return dict(self._settings_source() or {})
        except Exception as exc:
            logger.warning("comfyui_server: the [comfyui] settings are unreadable: %s", exc)
            return {}

    def read_config(self) -> Tuple[Optional[ComfyUIServerConfig], Optional[str]]:
        values = self._values()
        return read_server_config(values) if values else (None, None)

    def _watches(self, api_url: str) -> Tuple[Optional[ComfyUIServerConfig], Optional[str], bool]:
        """(config, problem, whether `api_url` is the address DPC supervises)."""
        values = self._values()
        config, problem = read_server_config(values) if values else (None, None)
        if config is None and problem is None:
            return None, None, False
        return config, problem, _normal_url(api_url) == _normal_url(values.get("api_url"))

    @property
    def log_path(self) -> Path:
        home = self._dpc_home if self._dpc_home is not None else Path(_sup.DPC_HOME)
        return home / "logs" / LOG_NAME

    # -- state --------------------------------------------------------------------------------

    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def state(self) -> str:
        return self._state

    @property
    def pid(self) -> Optional[int]:
        return getattr(self._proc, "pid", None) if self.alive() else None

    def _running_ours(self) -> bool:
        """DPC's child answers and no stop of it is under way (a job must not be handed to a
        ComfyUI that is being stopped: it waits for the exit and the next start)."""
        return self.alive() and self._state == "running" and not self._stopping

    def _starting_now(self) -> bool:
        return self._start_task is not None and not self._start_task.done()

    def runs_at(self, api_url: str) -> bool:
        """Whether DPC's own ComfyUI runs at `api_url` now (so its idle is a stop, not `/free`)."""
        return (self._running_ours() and self._config is not None
                and _normal_url(api_url) == _normal_url(self._config.api_url))

    def status(self) -> Dict[str, Any]:
        return {"state": self._state, "reason": self._reason, "pid": self.pid,
                "api_url": self._config.api_url if self._config is not None else None,
                "adopted_url": self._adopted_url, "log_path": str(self.log_path)}

    def note_use(self) -> None:
        self._last_used = self._clock()

    def _set_state(self, state: str, reason: Optional[str] = None) -> None:
        self._state, self._reason = state, reason

    # -- the address ----------------------------------------------------------------------------

    def _client(self, timeout: float) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        import httpx

        # verify=False: the address is plain http on loopback (read_server_config), and loading the
        # certifi bundle for each probe blocked the event loop ~130 ms (S1 re-review).
        return httpx.AsyncClient(timeout=timeout, trust_env=False, verify=False)

    async def _get_json(self, url: str, timeout: float = PROBE_TIMEOUT_S) -> Optional[Any]:
        """The JSON a GET answers with status 200, else None (nothing answers, or not that)."""
        try:
            async with self._client(timeout) as client:
                resp = await client.get(url, timeout=timeout)
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            return None

    async def _answers(self, api_url: str, timeout: float = PROBE_TIMEOUT_S) -> bool:
        return isinstance(await self._get_json(f"{api_url}/system_stats", timeout), dict)

    async def _held_or_answers(self, api_url: str) -> bool:
        """A port still bound is taken as the ComfyUI seen there before (a busy one answers slowly);
        a free port gets one patient probe."""
        port = _port_of_url(api_url)
        if port is not None and not port_free(port):
            return True
        return await self._answers(api_url, ADOPTED_PROBE_TIMEOUT_S)

    async def _queue_empty(self, api_url: str) -> bool:
        """ComfyUI's `/queue` has nothing running and nothing pending. An unreadable answer is not
        empty: a stop is never made on a guess."""
        data = await self._get_json(f"{api_url}/queue")
        if not isinstance(data, dict):
            return False
        return not (data.get("queue_running") or []) and not (data.get("queue_pending") or [])

    # -- start on demand ------------------------------------------------------------------------

    @_sup.on_the_owner_loop
    async def ensure(
        self,
        api_url: str,
        *,
        wait: bool = False,
        check: Optional[Callable[[], bool]] = None,
        on_starting: Optional[Callable[[], None]] = None,
    ) -> ServerReadiness:
        """Make sure ComfyUI answers at `api_url` when DPC supervises that address (see the
        module's docstring). One start task at a time: every caller joins the one in flight.
        `wait=False` (a tool) looks at it for `TOOL_LOOK_S` and answers `starting` if it is not
        done by then. `wait=True` (the card coordinator, before it hands a job over) returns once
        ComfyUI answers, the start failed, or `check()` says stop (`cancelled`); `on_starting` is
        called once when the wait is for a start."""
        config, problem, watched = self._watches(api_url)
        if not watched:
            return NOT_SUPERVISED
        self.note_use()
        if problem is not None:
            return await self._use_what_answers(api_url, problem)
        if self._running_ours() and start_key(self._config) == start_key(config):
            return ServerReadiness("running")
        if (self._adopted_url == _normal_url(config.api_url) and not self._starting_now()
                and not self._stopping and not self.alive()):
            if await self._held_or_answers(config.api_url):
                return ServerReadiness("adopted")
            logger.info("comfyui_server: the adopted ComfyUI at %s is gone", config.api_url)
            self._adopted_url = None
        task = self._start_task
        if task is None or task.done():
            task = self._start_task = asyncio.get_running_loop().create_task(
                self._start(), context=contextvars.Context())
        deadline = None if wait else self._clock() + TOOL_LOOK_S
        told = False
        while not task.done():
            if check is not None and check():
                return ServerReadiness("cancelled")
            if deadline is not None and self._clock() >= deadline:
                return ServerReadiness("starting", STARTING_REASON)
            if not told and self._state == "starting" and on_starting is not None:
                told = True
                on_starting()
            await asyncio.wait({task}, timeout=0.1 if deadline is not None else 0.25)
        try:
            return task.result()
        except asyncio.CancelledError:
            return ServerReadiness("failed", "the start of ComfyUI was stopped before it answered")
        except Exception as exc:  # _start turns its failures into a readiness; this is a defect
            logger.error("comfyui_server: the start failed unexpectedly: %s", exc, exc_info=True)
            return ServerReadiness("failed", f"{type(exc).__name__}: {exc}")

    async def _use_what_answers(self, api_url: str, problem: str) -> ServerReadiness:
        """A half-written install starts nothing; a ComfyUI that answers is used as before S1."""
        if self._half_install_said != problem:
            self._half_install_said = problem
            logger.warning("comfyui_server: DPC cannot start ComfyUI (%s); it uses a ComfyUI that answers "
                           "at %s and starts none", problem, api_url)
        if await self._held_or_answers(api_url):
            return ServerReadiness("adopted", problem)
        return ServerReadiness("failed", f"DPC cannot start ComfyUI: {problem}")

    async def _start(self) -> ServerReadiness:
        """The start: after any stop under way (a job arriving during a stop waits for the exit),
        with the settings read now. A stop cancels it and stops its child."""
        while self._stop_task is not None and not self._stop_task.done():
            await asyncio.wait({self._stop_task})
        config, problem = self.read_config()
        if config is None:
            return ServerReadiness("failed", f"DPC cannot start ComfyUI: {problem or 'no install configured'}")
        if self._running_ours():
            if start_key(self._config) == start_key(config):
                return ServerReadiness("running")
            # The settings changed under a running child (the address, the folder, the
            # interpreter or the arguments): it is stopped and one is started from the new ones.
            logger.info("comfyui_server: [comfyui] changed while ComfyUI ran (pid %s on %s); stopping it "
                        "and starting it from the new settings", self.pid, self._config.api_url)
            await asyncio.shield(self._stop_task_for(SETTINGS_CHANGED_STOP, cancel_start=False,
                                                     release_why="comfyui_settings_changed"))
        try:
            _procreg.get_registry().check_open()
        except _procreg.ProcessRegistryClosed as exc:
            return ServerReadiness("failed", f"the backend is stopping: {exc}")
        answers = await self._answers(config.api_url)
        agents = await asyncio.to_thread(self._find_agent_comfyui, config)
        if agents:
            why = await self._replace_agent_comfyui(config, agents)
            if why is not None:
                self._set_state("error", why)
                return ServerReadiness("failed", why)
        elif answers or (not port_free(config.port)
                         and await self._answers(config.api_url, ADOPTED_PROBE_TIMEOUT_S)):
            if self._adopted_url != _normal_url(config.api_url):
                logger.info("comfyui_server: a ComfyUI DPC did not start answers at %s; it is used and "
                            "never stopped by DPC (its idle stays POST /free)", config.api_url)
            self._adopted_url = _normal_url(config.api_url)
            return ServerReadiness("adopted")
        self._adopted_url = None
        return await self._start_child(config)

    async def _replace_agent_comfyui(self, config: ComfyUIServerConfig, agents: List[Any]) -> Optional[str]:
        """Kill the agent commands' ComfyUIs that hold the configured port; None when the address
        is free after it, else why not."""
        for found in agents:
            # Cut even mid-render (the team's call, S1 review): the log says what was cut.
            queue = await self._get_json(f"{config.api_url}/queue")
            if isinstance(queue, dict):
                running = len(queue.get("queue_running") or [])
                pending = len(queue.get("queue_pending") or [])
                held = (f"its queue had {running} running and {pending} pending" if running or pending
                        else "its queue was empty")
            else:
                held = "its queue could not be read"
            logger.warning("comfyui_server: pid %s (command pid %s %r, agent %s) runs ComfyUI from %s on port "
                           "%s as an agent's command, which a backend restart would kill; DPC stops it and "
                           "starts its own; %s", found.pid, found.entry.pid,
                           getattr(found.entry, "command", ""), found.entry.agent_id, config.install_dir,
                           config.port, held)
            ok, said = await asyncio.to_thread(self._swap_out, found)
            if not ok:
                return f"an agent's ComfyUI (pid {found.pid}) could not be stopped: {said}"
        deadline = self._clock() + STOP_GRACE_S
        while self._clock() < deadline:
            if not await self._answers(config.api_url) and port_free(config.port):
                return None
            await asyncio.sleep(0.25)
        return (f"an agent's ComfyUI was stopped but {config.api_url} is still taken "
                f"{STOP_GRACE_S:g} s later")

    async def _start_child(self, config: ComfyUIServerConfig) -> ServerReadiness:
        if not port_free(config.port):
            why = (f"{LOOPBACK}:{config.port} is taken by a process that does not answer as ComfyUI; "
                   f"free it or set another port in [comfyui] api_url")
            self._set_state("error", why)
            return ServerReadiness("failed", why)
        cmd = build_command(config)
        self._config = config
        self._open_log(cmd)
        self._set_state("starting", STARTING_REASON)
        try:
            proc = await self._spawn(cmd, config)
        except Exception as exc:
            self._close_log()
            why = f"ComfyUI did not start: {exc}"
            self._set_state("error", why)
            return ServerReadiness("failed", why)
        except BaseException:
            self._close_log()
            self._set_state("stopped", "the start was stopped before ComfyUI came up")
            raise
        self._proc = proc
        try:
            why = await self._wait_ready(proc, config)
        except BaseException:
            # Stopped while it booted (Stop, Kill, the backend's stop): its child goes with it.
            await self._stop_proc(proc, self._start_cancel_why or "failed_start")
            self._set_state("stopped", "stopped while it started")
            raise
        if why is not None:
            await self._stop_proc(proc, "failed_start")
            why = self._with_log_tail(f"ComfyUI did not start: {why}")
            self._set_state("error", why)
            return ServerReadiness("failed", why)
        self.note_use()
        self._set_state("running")
        logger.info("comfyui_server: running on %s (pid %s), started by DPC", config.api_url, proc.pid)
        self._watch_task = asyncio.ensure_future(self._watch(proc))
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.get_running_loop().create_task(
                self._idle_loop(), context=contextvars.Context())
        return ServerReadiness("running")

    async def _spawn(self, cmd: List[str], config: ComfyUIServerConfig) -> Any:
        """The one spawn of ComfyUI (ADR-046's allow-list): only the configured interpreter and the
        install's own `main.py`."""
        if not (_same_path(Path(cmd[0]), config.python) and _same_path(Path(cmd[1]), config.main_py)):
            raise OSError(f"refused: {cmd[:2]} is not [comfyui] python and main.py under install_dir")
        kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = CREATION_NEW_PROCESS_GROUP
        else:
            # Its own session and group: one killpg reaches what it starts, and the orphan sweep
            # kills the group after a crash (ADR-046 point 6).
            kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=self._log_fh,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(config.install_dir),
            **kwargs,
        )
        try:
            _procreg.get_registry().register(
                proc.pid, launcher=PROCESS_LAUNCHER, launcher_kind="subsystem", command=cmd, log=logger,
                detail=f"port {config.port}", log_paths=[self.log_path])
        except _procreg.ProcessRegistryClosed as exc:
            self._kill(proc)
            raise OSError(f"the backend is stopping: {exc}") from None
        return proc

    async def _wait_ready(self, proc: Any, config: ComfyUIServerConfig) -> Optional[str]:
        deadline = self._clock() + READY_TIMEOUT_S
        while self._clock() < deadline:
            if proc.returncode is not None:
                return f"exited with {proc.returncode} before answering"
            if await self._answers(config.api_url):
                if proc.returncode is not None or self._proc is not proc:
                    return "its child exited, so another process answered at the address"
                return None
            await asyncio.sleep(READY_POLL_S)
        return f"no answer at {config.api_url}/system_stats within {READY_TIMEOUT_S:g} s"

    def _open_log(self, cmd: List[str]) -> None:
        path = self.log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate_log(path)
        self._log_fh = open(path, "ab")
        self._log_fh.write(f"\n--- {now_text()} DPC starts: {' '.join(cmd)}\n".encode("utf-8"))
        self._log_fh.flush()

    def _close_log(self) -> None:
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None

    def _with_log_tail(self, message: str) -> str:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 600))
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            return message
        last = [ln for ln in tail.splitlines() if ln.strip()][-3:]
        return f"{message}; log {self.log_path.name}: {' | '.join(last)}" if last else message

    async def _watch(self, proc: Any) -> None:
        """A child that exits on its own: an `error`, recorded, the card let go; nothing restarts
        it until the next job."""
        try:
            code = await proc.wait()
        except asyncio.CancelledError:
            return
        if self._proc is not proc or self._stopping:
            return
        self._proc = None
        _procreg.get_registry().end(proc.pid, code)
        self._close_log()
        why = self._with_log_tail(f"ComfyUI exited on its own with code {code}")
        logger.warning("comfyui_server: %s", why)
        self._set_state("error", why)
        self._after_stop("comfyui_exited")

    # -- stop -----------------------------------------------------------------------------------

    @_sup.on_the_owner_loop
    async def stop(self, why: str = "ui_stop") -> bool:
        """Stop DPC's ComfyUI, booting or running (`why`: the registry's stop word); True when a
        child of DPC's was stopped. An adopted ComfyUI is never stopped here: DPC holds no child of
        it. A cancel of the caller does not cut the stop: it finishes on its own task."""
        return await asyncio.shield(self._stop_task_for(why))

    def _stop_task_for(self, why: str, *, cancel_start: bool = True,
                       release_why: Optional[str] = None) -> "asyncio.Task[bool]":
        """The stop under way, or a new one. `_stopping` is set here, before any await, so from this
        instant nothing is handed to the child and a new start waits for the stop."""
        task = self._stop_task
        if task is None or task.done():
            self._stopping = True
            # The start to cancel is the one under way now; one begun after this waits for the stop.
            # (Not when the start itself stops its child for new settings: it goes on after.)
            start = self._start_task if cancel_start and self._starting_now() else None
            task = self._stop_task = asyncio.get_running_loop().create_task(
                self._stop_body(why, start, release_why or why), context=contextvars.Context())
        return task

    async def _stop_body(self, why: str, start: Optional[asyncio.Task], release_why: str) -> bool:
        had_child = self.alive()
        try:
            if start is not None and not start.done():
                # A booting child goes now, not after its readiness wait (Stop, Kill, the backend).
                had_child = had_child or self._proc is not None
                self._start_cancel_why = why
                start.cancel()
                await asyncio.gather(start, return_exceptions=True)
                self._start_cancel_why = None
            proc = self._proc
            if proc is not None:
                if proc.returncode is None:
                    await self._stop_proc(proc, why)
                else:
                    self._proc = None
                    _procreg.get_registry().end(proc.pid, proc.returncode)
                    self._close_log()
            return had_child
        finally:
            # However the stop ended, what it leaves is said: the state, and the card let go.
            self._stopping = False
            if had_child and not self.alive():
                self._set_state("stopped", f"stopped by DPC ({why}) at {now_text()}")
                logger.info("comfyui_server: stopped (%s)", why)
                self._after_stop(release_why)

    async def _stop_proc(self, proc: Any, why: str) -> None:
        """Signal the child's group, wait `STOP_GRACE_S`, then kill it and wait as long again; the
        registry is told the stop first, so the end reads `stopped`/`why` (or `backend_stop` once the
        backend's stop began). Its entry is ended however this ends."""
        pid = getattr(proc, "pid", None)
        try:
            if proc.returncode is None:
                if isinstance(pid, int):
                    _procreg.get_registry().note_stop_sent(pid, "stopped", why)
                try:
                    try:
                        self._signal(proc)
                    except ProcessLookupError:
                        raise
                    except OSError as exc:
                        logger.warning("comfyui_server: could not signal pid %s to stop (%s); killing it", pid, exc)
                        self._kill(proc)
                    await asyncio.wait_for(proc.wait(), timeout=STOP_GRACE_S)
                except (ProcessLookupError, asyncio.TimeoutError):
                    self._kill(proc)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=STOP_GRACE_S)
                    except asyncio.TimeoutError:
                        logger.error("comfyui_server: pid %s has not exited %.0f s after it was killed",
                                     pid, STOP_GRACE_S)
        except BaseException:
            if proc.returncode is None:
                self._kill(proc)
            raise
        finally:
            if self._proc is proc:
                self._proc = None
            if isinstance(pid, int):
                _procreg.get_registry().end(pid, proc.returncode)
            self._close_log()

    @staticmethod
    def _signal(proc: Any) -> None:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            proc.send_signal(signal.SIGTERM)

    @staticmethod
    def _kill(proc: Any) -> None:
        try:
            if sys.platform != "win32":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    return
                except (ProcessLookupError, PermissionError):
                    pass
            proc.kill()
        except ProcessLookupError:
            pass
        except OSError as exc:
            logger.warning("comfyui_server: could not kill pid %s (%s)", getattr(proc, "pid", None), exc)

    def owns_pid(self, pid: Any) -> bool:
        return self.alive() and getattr(self._proc, "pid", None) == pid

    # -- idle -----------------------------------------------------------------------------------

    def _jobs_left(self) -> bool:
        """Whether the card coordinator holds a job of DPC's not finished: queued, running, or a
        batch's next item (only an existing coordinator is asked; none means none)."""
        from . import comfyui_card

        coordinator = comfyui_card._coordinator
        return coordinator is not None and coordinator.has_jobs_left()

    def _after_stop(self, why: str) -> None:
        """The coordinator forgets the stopped server and lets `external:comfyui-local` go,
        saying why (the card's log and its history)."""
        from . import comfyui_card

        coordinator = comfyui_card._coordinator
        if coordinator is not None and self._config is not None:
            try:
                coordinator.server_stopped(self._config.api_url, why)
            except Exception:
                logger.warning("comfyui_server: the card coordinator did not take the stop", exc_info=True)

    def _may_stop_for_idle(self) -> bool:
        return self._running_ours() and not self._starting_now() and not self._jobs_left()

    @_sup.on_the_owner_loop
    async def stop_when_idle(self) -> bool:
        """The idle stop (ADR-057 D1): True when DPC's ComfyUI was running and is now stopped,
        because `idle_unload_s` passed since its last use with no job of DPC's left and ComfyUI's
        `/queue` empty. Work found on the way counts as a use. Once begun, the stop is not cut by a
        cancel of the caller (a job queued meanwhile waits for the exit)."""
        config = self._config
        if config is None or not self._running_ours():
            return False
        idle_s = self._idle_s(config)
        if idle_s <= 0.0:
            return False
        if not self._may_stop_for_idle():
            self.note_use()
            return False
        if self._clock() - self._last_used < idle_s:
            return False
        if not await self._queue_empty(config.api_url):
            self.note_use()
            return False
        # Again after the await, and with no await before the stop task exists.
        if not self._may_stop_for_idle() or self._clock() - self._last_used < idle_s:
            self.note_use()
            return False
        logger.info("comfyui_server: idle for %.0f s with nothing queued; stopping the ComfyUI DPC "
                    "started", idle_s)
        return await asyncio.shield(self._stop_task_for("idle_unload"))

    def _idle_s(self, config: ComfyUIServerConfig) -> float:
        fresh, _problem = self.read_config()
        return (fresh or config).idle_unload_s

    async def _idle_loop(self) -> None:
        while True:
            config = self._config
            idle_s = self._idle_s(config) if config is not None else 0.0
            await asyncio.sleep(max(0.05, min(IDLE_POLL_MAX_S, idle_s / 4 if idle_s else IDLE_POLL_MAX_S)))
            # Read again after the sleep: a change of idle_unload_s counts from this look on. The
            # address the queue is read at stays the running child's own (`self._config`).
            config = self._config
            idle_s = self._idle_s(config) if config is not None else 0.0
            if not self.alive() and self._state != "starting":
                return
            if self._state != "running" or idle_s <= 0.0:
                continue
            if self._jobs_left():
                self.note_use()
                continue
            if self._clock() - self._last_used < idle_s:
                continue
            try:
                if await self.stop_when_idle():
                    return
            except Exception:
                logger.warning("comfyui_server: the idle stop failed", exc_info=True)

    # -- the backend's stop -----------------------------------------------------------------------

    @_sup.on_the_owner_loop
    async def shutdown(self) -> None:
        """The backend's stop: the idle watch ends, a start under way is cancelled and its child
        stopped, DPC's ComfyUI is stopped with the music engines' grace; an adopted one is left as
        it is. A stop already under way (an idle stop) is finished, not cut. Never raises but a
        cancellation."""
        task, self._idle_task = self._idle_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            # A stop under way is waited for; then one more takes whatever a start left.
            await asyncio.shield(self._stop_task_for("ui_stop", release_why="backend_stop"))
            await asyncio.shield(self._stop_task_for("ui_stop", release_why="backend_stop"))
        except Exception:
            logger.exception("comfyui_server: ComfyUI did not stop cleanly")
        finally:
            watch, self._watch_task = self._watch_task, None
            if watch is not None and not watch.done():
                watch.cancel()
            proc = self._proc
            if proc is not None and proc.returncode is None:
                logger.warning("comfyui_server: the stop did not finish; killing pid %s", proc.pid)
                self._kill(proc)


# -- the one supervisor of this backend ---------------------------------------------------------

_settings_source: Optional[Callable[[], Dict[str, Any]]] = None
_dpc_home: Optional[Path] = None
_supervisor: Optional[ComfyUIServerSupervisor] = None


def set_comfyui_server_source(fn: Optional[Callable[[], Dict[str, Any]]], dpc_home: Optional[Path] = None) -> None:
    """Register where the supervisor reads `[comfyui]` (`Settings.get_comfyui_settings`) and the DPC
    home its log goes under. None (the default, and every test that does not set it) leaves it
    doing nothing."""
    global _settings_source, _dpc_home, _supervisor
    _settings_source = fn
    _dpc_home = Path(dpc_home) if dpc_home is not None else None
    if _supervisor is not None:
        _supervisor._settings_source = fn
        _supervisor._dpc_home = _dpc_home


def get_comfyui_server_supervisor() -> ComfyUIServerSupervisor:
    global _supervisor
    if _supervisor is None:
        _supervisor = ComfyUIServerSupervisor(settings_source=_settings_source, dpc_home=_dpc_home)
    return _supervisor


def reset_comfyui_server_supervisor_for_tests(supervisor: Optional[ComfyUIServerSupervisor] = None) -> None:
    global _supervisor
    _supervisor = supervisor


async def shutdown_comfyui_server() -> None:
    """The backend's stop of the ComfyUI DPC started, if it started one."""
    if _supervisor is not None:
        await _supervisor.shutdown()
