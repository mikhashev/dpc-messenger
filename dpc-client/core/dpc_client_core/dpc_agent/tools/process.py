"""Supervision every process this service starts is entitled to.

Until 2026-08-26 the memory ceiling, the tree kill and the bounded drain lived
inside `shell.py`, which meant they protected exactly one call path. On that day
a tree of two python processes reached 50 753 MB and ran for fourteen minutes on
this machine without any of them firing, because it never went through
`run_shell` - and nothing in the logs could even name what started it. A
guardrail that describes itself as protecting the machine has to be reachable
from every place the machine can be loaded from, so it lives here now and
`shell.py` imports it.

What this module does NOT claim: it can only supervise processes *we* spawn. A
tree started from a terminal, a scheduler or another application is invisible to
it, and no amount of logging inside this repository would name that one.
"""

from __future__ import annotations

import configparser
import locale
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union

from dpc_client_core import config_file

log = logging.getLogger(__name__)

# A command may run for its timeout; nothing said how much memory it may take
# while doing so. On 2026-08-25 an agent wrote `step1.py`, ran it twice, and the
# two copies took 84.4 and 80.9 GB of committed memory — the machine reached 0.0
# GB free and a 118.6 GB page file. Every gate we had looked at the *verb*, and
# the verb was `python step1.py`: ordinary, correctly ungated, and ruinous.
#
# The ceiling is deliberately generous. A guardrail that stops a real build is
# switched off within a week, and the failure it exists for is two orders of
# magnitude above ordinary work, not two times.
_DEFAULT_MEMORY_CEILING_MB = 8192
_CEILING_ENV = "DPC_SHELL_MEMORY_LIMIT_MB"
# The generic name every config.ini key accepts (`Settings.get`); the older
# name above wins over it, because it is the one already set on machines.
_CEILING_ENV_GENERIC = "DPC_SYSTEM_SHELL_MEMORY_LIMIT_MB"
_CEILING_SECTION, _CEILING_KEY = "system", "shell_memory_limit_mb"

# What a refusal tells the agent, kept in one place for every caller. The quoted
# label is the screen's; the limit is on the sum, as settings.py words it.
CEILING_HINT = (
    f"Raise {_CEILING_KEY} in [{_CEILING_SECTION}] of config.ini, the limit on an "
    f"agent command and everything it started, summed (the next "
    f"command reads it, no restart; the Agent map's \"RAM limit per command\" "
    f"field sets it too; {_CEILING_ENV} in the environment overrides it)"
)

# Where the limit in force comes from, as `list_processes` and the UI name it.
LIMIT_SOURCE_ENV, LIMIT_SOURCE_CONFIG, LIMIT_SOURCE_DEFAULT = "env", "config", "default"

# (path, mtime_ns, size) -> the raw value, so a command costs one stat().
_config_cache: tuple = (None, None)
_bad_ceilings_announced: set = set()


def _config_ceiling_raw() -> Optional[str]:
    """The key's raw value from config.ini, re-read only when the file changed.

    Not `Settings(home)`: its constructor rewrites a file it cannot parse with
    the defaults, and a read that lands inside `Settings.set()`'s truncate-and-
    write would hand it exactly that file. This reads with the same parser and
    never writes; an unreadable file keeps the last value it read.
    """
    global _config_cache
    from dpc_protocol.paths import dpc_home
    path = dpc_home() / "config.ini"
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (str(path), st.st_mtime_ns, st.st_size)
    cached_stamp, cached_raw = _config_cache
    if stamp == cached_stamp:
        return cached_raw
    if cached_stamp is None or cached_stamp[0] != stamp[0]:
        cached_raw = None  # another file's value is not this one's last
    parser = config_file.new_parser()
    try:
        parser.read_string(config_file.read_text(path))
        if not parser.sections():  # Settings' own test for an invalid file
            raise configparser.Error("no sections")
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        log.warning("%s could not be read for the memory ceiling (%s); "
                    "keeping the last value read", path, exc)
        _config_cache = (stamp, cached_raw)
        return cached_raw
    raw = parser.get(_CEILING_SECTION, _CEILING_KEY, fallback=None)
    _config_cache = (stamp, raw)
    return raw


def forget_config_cache() -> None:
    """Drop the remembered config.ini value, so the next read opens the file.

    The stamp (mtime_ns, size) is what makes a read cost one stat(); two writes
    of the same length within one clock tick share it. A writer that knows it
    has just written (`set_shell_memory_limit`) calls this rather than hope.
    """
    global _config_cache
    _config_cache = (None, None)


def memory_limit_env_name() -> Optional[str]:
    """The environment variable that decides the limit, or None when none is set.

    Set means present, even empty or not a number: such a value still shadows
    config.ini (the reader falls back to the default, not to the file).
    """
    for name in (_CEILING_ENV, _CEILING_ENV_GENERIC):
        if os.environ.get(name) is not None:
            return name
    return None


def read_memory_limit() -> tuple[int, str]:
    """The limit for the next command and where it comes from: (MB, source).

    Source is `env` (either variable), `config` (the key in config.ini) or
    `default` (the key is absent, or its value is not a number). 0 means no
    limit. A non-numeric environment value reports `env` with the default
    number: the variable is still the thing in force, and editing config.ini
    would change nothing while it is set. A non-numeric config value reports
    `default`, because that is what runs and a new value in the file fixes it.
    Read at every command, so a change to config.ini applies at once. It never
    raises: a bad value used to raise at module scope, which takes the whole
    tools package — every agent tool — down for a misconfigured limit.
    """
    env_name = memory_limit_env_name()
    if env_name is not None:
        raw, label, good = os.environ.get(env_name), env_name, LIMIT_SOURCE_ENV
    else:
        raw = _config_ceiling_raw()
        if raw is None:
            return _DEFAULT_MEMORY_CEILING_MB, LIMIT_SOURCE_DEFAULT
        label, good = f"[{_CEILING_SECTION}] {_CEILING_KEY}", LIMIT_SOURCE_CONFIG
    try:
        return int(raw), good
    except (TypeError, ValueError):
        # Once per value: this runs at every command.
        if (label, raw) not in _bad_ceilings_announced:
            _bad_ceilings_announced.add((label, raw))
            log.warning(
                "%s is %r, which is not a number — using the default %s MB",
                label, raw, _DEFAULT_MEMORY_CEILING_MB,
            )
        source = LIMIT_SOURCE_ENV if env_name is not None else LIMIT_SOURCE_DEFAULT
        return _DEFAULT_MEMORY_CEILING_MB, source


def _read_memory_ceiling() -> int:
    """The ceiling for the next command: environment, config.ini, then 8192."""
    return read_memory_limit()[0]


# A pin for tests; None in service, where the ceiling is read at each command.
_MEMORY_CEILING_MB: Optional[int] = None
_MEMORY_POLL_SECONDS = 2.0
_PSUTIL_MISSING_ANNOUNCED = False


def _process_memory_mb(proc) -> float:
    """One process's footprint, by the larger of the two things that can hurt.

    RSS and commit are different quantities and neither dominates: RSS counts
    shared pages the process never committed, commit counts pages it reserved
    and never touched. On Windows `private` is the commit charge; POSIX has no
    cheap equivalent (`vms` counts every reservation, so a ceiling on it would
    fire on ordinary work) and RSS stands alone there.
    """
    info = proc.memory_info()
    used = info.rss
    committed = getattr(info, "private", 0)  # Windows only
    return max(used, committed) / (1024 * 1024)


def _tree_memory_mb(process: "subprocess.Popen") -> float:
    """Memory held by the command and everything it started, in MB.

    The whole tree, because the runaway was a grandchild: a parent that reads
    only its own usage watches an innocent shell while the machine fills up. The
    walk, and on Windows the members of the command's job, each counted once.
    """
    try:
        import psutil
    except ImportError:
        # A guard that is silently absent is worse than no guard: the operator
        # believes there is a ceiling. Say it once, then behave as if switched off.
        global _PSUTIL_MISSING_ANNOUNCED
        if not _PSUTIL_MISSING_ANNOUNCED:
            _PSUTIL_MISSING_ANNOUNCED = True
            log.warning(
                "psutil is not installed, so run_shell has NO memory ceiling; "
                "only the timeout limits a command"
            )
        return 0.0
    procs: dict = {}
    try:
        root = psutil.Process(process.pid)
        procs = {proc.pid: proc for proc in [root] + root.children(recursive=True)}
    except Exception:
        pass
    job = _job_of(process)
    for pid in (job.members() or ()) if job is not None else ():
        if pid not in procs:
            try:
                procs[pid] = psutil.Process(pid)
            except Exception:
                continue  # it exited between listing and reading; not an error
    total = 0.0
    for proc in procs.values():
        try:
            total += _process_memory_mb(proc)
        except Exception:
            continue  # it exited between listing and reading; not an error
    return total


def _watch_memory(
    process: "subprocess.Popen",
    ceiling_mb: int,
    verdict: dict,
    stop: Optional[threading.Event] = None,
    note_stop: Optional[Callable[[], None]] = None,
) -> None:
    """Kill the tree if it grows past the ceiling. Runs on a daemon thread.

    The quantity is the sum over the command's processes, polled, the same code
    and the same number on all three platforms. An OS limit counts something else:
    a Job Object limits commit per process or per job, RLIMIT_AS an address space.
    The cost of a poll is granularity, and against a process that spent nine and a
    half hours above the line, two seconds is not the weak part.

    On Windows a `CommandJob` serves it in two other ways while the command's root
    lives: it names the members when a parent link broke, and it kills them all. The
    poll ends with the root on every platform, so what the command left running is
    not watched: an accepted cost, ADR-046's amendment of 2026-11-04.

    `stop` wakes the sleep the moment the caller has its answer. Without it the
    caller's `join` waited out the rest of a poll interval after every process
    that ended sooner - measured 2026-09-29: 2.02 s added to each djvutxt and
    djvused call of `read_document`, about 4 s per DjVu page.
    """
    while process.poll() is None:
        used = _tree_memory_mb(process)
        if ceiling_mb and used > ceiling_mb:
            verdict["exceeded_mb"] = round(used)
            log.warning(
                "the command tree of pid %s reached %d MB, over the %d MB ceiling — killing it",
                process.pid, round(used), ceiling_mb,
            )
            if note_stop is not None:
                note_stop()  # before the kill: the registry must not read it as a crash
            # The real verdict: a partial kill must not be reported as a full one.
            verdict["killed"] = _kill_process_tree(process)
            return
        if stop is not None:
            if stop.wait(_MEMORY_POLL_SECONDS):
                return
        else:
            time.sleep(_MEMORY_POLL_SECONDS)


def _parent_map_from_proc() -> dict:
    """child pids by parent pid, read from /proc. Empty where there is none."""
    proc = os.path.join(os.sep, "proc")
    if not os.path.isdir(proc):
        return {}
    children: dict = {}
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, "status"), encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("PPid:"):
                        children.setdefault(int(line.split()[1]), []).append(int(name))
                        break
        except (OSError, ValueError):
            continue  # the process ended while we were reading it
    return children


def _parent_map_from_ps(pid: int) -> dict:
    try:
        out = subprocess.run(
            ["ps", "-Ao", "pid=,ppid="],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        log.warning("could not list processes to find the children of %s: %s", pid, exc)
        return {}
    children: dict = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    return children


def _children_from_proc(pid: int) -> list:
    """The children of one process, as each of its threads lists them; [] once it is gone.

    `os.open` and not `open`: a text file costs twice the system calls, and each gives the
    GIL away (`_descendants_from_proc`)."""
    found = []
    tasks = f"/proc/{pid}/task"
    try:
        threads = os.listdir(tasks)
    except OSError:
        return found
    for tid in threads:
        try:
            fd = os.open(f"{tasks}/{tid}/children", os.O_RDONLY)
            try:
                listed = b""
                while part := os.read(fd, 65536):
                    listed += part
            finally:
                os.close(fd)
            found.extend(int(child) for child in listed.split())
        except (OSError, ValueError):
            continue  # the thread ended while we were reading it
    return found


def _descendants_from_proc(pid: int) -> Optional[list]:
    """`_descendants` read from the command's own processes only; None where the kernel
    keeps no `children` file (built without it, or no `/proc`).

    Every open and read gives the GIL away, and beside a busy thread it comes back
    milliseconds later. Reading all of `/proc` (181 processes) took 8 s beside two busy
    threads and 21 s beside four (Linux container, 2026-12-27), before each kill.

    Walked twice, and the two answers joined: the kernel may leave a child out of the
    list when a sibling exits while it is being read (proc(5))."""
    me = os.getpid()
    if not os.path.exists(f"/proc/{me}/task/{me}/children"):
        return None
    found: list = []
    for _ in range(2):
        seen, stack = {pid}, [pid]
        while stack:
            for child in _children_from_proc(stack.pop()):
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
                    if child not in found:
                        found.append(child)
    return found


def _descendants(pid: int) -> list:
    """Every descendant of `pid`, by parent link, collected before any kill.

    `setsid` changes a process's session and group and leaves its parent link
    alone, so this walk finds exactly what `killpg` cannot reach. It has to run
    **first**: once the parent dies the survivors are reparented to init and
    there is nothing left to walk from.

    `/proc` before `ps`, and the order is not a preference. A slim container is
    where an agent's work actually runs and `python:3.12-slim` carries no `ps`
    at all — measured 2026-08-27, where the first version of this walk degraded
    to a warning and the escaped grandchild lived. `/proc` is part of Linux;
    `ps` is the fallback for macOS, which has no `/proc` and always has `ps`.
    """
    own = _descendants_from_proc(pid)
    if own is not None:
        return own
    children = _parent_map_from_proc() or _parent_map_from_ps(pid)
    if not children:
        return []
    found, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), ()):
            found.append(child)
            stack.append(child)
    return found


class KilledNothing(str):
    """A kill's verdict when nothing was killed. The registry reads the mark, so an
    entry says a stop only when one reached something (`_kill_command`)."""

    killed_nothing = True


_ENDED_NOT_KILLED = "the command had already ended; what it left running was not killed"


def _root_has_exited(process: Any) -> bool:
    """False too for a target with no `poll`: a pid, which the registry has identified."""
    poll = getattr(process, "poll", None)
    return poll is not None and poll() is not None


def _kill_process_tree(process: "subprocess.Popen") -> str:
    """Kill the command and everything it started. Returns what happened, for the agent.

    Killing the direct child is not enough and never was: the child is a shell,
    and what the agent actually launched is the shell's child. A command's
    `CommandJob` is killed and read back empty, and only while its root lives: what
    a command that has ended left running stays, here, for everything automatic;
    a person's Kill is `kill_what_it_left`. With no job, `taskkill /T` walks the
    Windows tree, which stops at a process that has exited; on POSIX the process
    got its own session at spawn, so one `killpg` reaches every descendant that
    did not deliberately break away.
    """
    import signal

    pid = process.pid
    if platform.system() == "Windows":
        if _root_has_exited(process):
            return KilledNothing(_ENDED_NOT_KILLED)
        job = _job_of(process)
        left = job.kill() if job is not None else None
        if job is not None and left is not None:
            if not left:
                return "the command and its descendants were killed"
            log.warning("the job of pid %s still holds %s after the kill", pid, left)
            return (
                f"the kill did not reach the whole tree ({len(left)} of its "
                "processes still running); a descendant may survive"
            )
        try:
            done = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                # A console of its own: with this process's console host gone, an
                # inheriting child dies at start (0xC0000142) and nothing is killed.
                creationflags=CREATE_NO_WINDOW,
            )
            # Read the exit code before claiming the tree died: taskkill is
            # denied access to some children, and the sentence was asserted
            # anyway — false in exactly the partial-kill case the bounded
            # drain exists for.
            if done.returncode == 0:
                return (
                    "the command and the descendants its parent links reach were "
                    "killed; one whose parent had already exited may survive"
                )
            log.warning(
                "taskkill on pid %s exited %s: %s", pid, done.returncode,
                (done.stderr or b"").decode("utf-8", "replace").strip()[:200],
            )
            return (
                "the kill did not reach the whole tree "
                f"(taskkill exited {done.returncode}); a descendant may survive"
            )
        except Exception as exc:
            log.warning("taskkill on pid %s failed: %s", pid, exc)
    else:
        # Measured 2026-08-27 against this very function in a Linux container:
        # a grandchild started with `start_new_session=True` outlived the killpg
        # and held the pipes for the whole bounded drain, which is why the list
        # is taken before anything dies rather than after.
        strays = _descendants(pid)
        killed_group = False
        try:
            group = os.getpgid(pid)
            if group == os.getpgrp():
                # A child that never got a group of its own (a caller's own
                # popen_kwargs, an engine started without a session) shares the
                # backend's: killpg would end the backend and the launcher
                # above it. Only the child and what can be walked from it.
                os.kill(pid, signal.SIGKILL)
            else:
                os.killpg(group, signal.SIGKILL)
            killed_group = True
        except Exception as exc:
            log.warning("killpg on pid %s failed: %s", pid, exc)
        signalled = []
        for stray in strays:
            try:
                os.kill(stray, signal.SIGKILL)
                signalled.append(stray)
            except ProcessLookupError:
                pass  # the group kill already reached it
            except Exception as exc:
                log.warning("could not kill descendant %s of %s: %s", stray, pid, exc)
        if killed_group:
            if signalled:
                # Counted, not characterised. A signal reaches a process the
                # group kill has already killed but not yet reaped, so «this one
                # had left the group» is not establishable from here and the
                # sentence the agent reads must not claim it.
                log.info(
                    "signalled %d descendant(s) of %s directly after the group kill: %s",
                    len(signalled), pid, signalled,
                )
            return "the command and its process group were killed"

    # A root already reaped: `Popen.kill` would do nothing, silently.
    if _root_has_exited(process):
        return KilledNothing(_ENDED_NOT_KILLED)
    # Last resort: at least the direct child, so we do not leave it running
    # while telling the agent we cleaned up.
    try:
        process.kill()
        return "only the command itself could be killed; a descendant may survive"
    except Exception:
        return KilledNothing("the command could not be killed")


@dataclass
class _KillOfWhatItLeft:
    """On a `Popen` from the moment a person's Kill begins; `answered` wakes the call."""

    said: str = ""
    answered: threading.Event = field(default_factory=threading.Event)


_KILL_OF_WHAT_IT_LEFT_ATTR = "dpc_kill_of_what_it_left"


def kill_what_it_left(process: Any) -> Optional[str]:
    """A person's Kill once the command's root has exited, while its call still waits on
    what the root left: the job is open in that window and is killed and read back. The
    verdict, or None where this is not the case: a root that lives, or off Windows, which
    has no job and takes `_kill_process_tree`'s road. Everything automatic stays there.
    The call goes on waiting until `answer_the_waiting_call`."""
    if platform.system() != "Windows" or not _root_has_exited(process):
        return None
    setattr(process, _KILL_OF_WHAT_IT_LEFT_ATTR, _KillOfWhatItLeft())
    job = _job_of(process)
    if job is None:
        return KilledNothing("the command had already ended and has no job, "
                             "so what it left running could not be reached")
    before = job.members()
    if before is not None and not before:
        return KilledNothing("the command had already ended and left nothing running")
    left = job.kill() if before else None
    if left is None or set(left) >= set(before):
        log.warning("the kill did not reach what pid %s left: %s of %s still there", process.pid, left, before)
        return KilledNothing("the command had already ended; the kill did not reach what it left running")
    if not left:
        return "the command had already ended; what it left running was killed"
    log.warning("the job of pid %s still holds %s after the kill", process.pid, left)
    return (f"the command had already ended; the kill did not reach all it left running "
            f"({len(left)} of its processes still running)")


def answer_the_waiting_call(process: Any, said: str) -> None:
    """The kill and its record are done: the call waiting on `process` may return, with
    `said`. After the record, so that its own `end` cannot read a stop taken back."""
    kill = getattr(process, _KILL_OF_WHAT_IT_LEFT_ATTR, None)
    if kill is not None:
        kill.said = said
        kill.answered.set()


class _PidHandle:
    """Just enough of a `Popen` for `_kill_process_tree`, for a process this
    interpreter holds no `Popen` of: a pid read from the process registry."""

    def __init__(self, pid: int):
        self.pid = pid

    def kill(self) -> None:
        try:
            import psutil

            psutil.Process(self.pid).kill()
        except ImportError:
            import signal

            os.kill(self.pid, getattr(signal, "SIGKILL", signal.SIGTERM))


def kill_pid_tree(pid: int) -> str:
    """Kill `pid` and everything it started, by pid alone (ADR-046 point 6).

    The caller has already established that `pid` is the process it means (the
    registry compares creation times) and that it is neither the backend nor an
    ancestor of it. Returns `_kill_process_tree`'s sentence."""
    return _kill_process_tree(_PidHandle(pid))


def _started_then_killed(error: BaseException) -> Optional[BaseException]:
    """The exception to raise when `error` is the registry refusing, at `register`, a
    child that already exists because its turn was killed; None for any other error.

    Imported here for the reason `_registry` is."""
    try:
        from dpc_client_core.process_registry import (
            TURN_KILLED_NOT_STARTED,
            TURN_KILLED_STARTED_AND_STOPPED,
            ProcessRegistryClosed,
        )
    except ImportError:
        return None
    if isinstance(error, ProcessRegistryClosed) and str(error) == TURN_KILLED_NOT_STARTED:
        return ProcessRegistryClosed(TURN_KILLED_STARTED_AND_STOPPED)
    return None


def _registry():
    """The process registry, or None where the module is loaded on its own.

    Imported here, not at the top, because some harnesses load this file by path
    as a stand-alone module (the job test does), where a relative import fails;
    they have the package on `sys.path`, so the absolute import works."""
    try:
        from dpc_client_core import process_registry
    except ImportError:
        return None
    return process_registry.get_registry()


def _job_module():
    """`job_object`, or None where this file is loaded on its own (see `_registry`)."""
    try:
        from dpc_client_core import job_object
    except ImportError:
        return None
    return job_object


_COMMAND_JOB_ATTR = "dpc_command_job"
_job_failures_announced: set = set()


def _announce_job_failure(exc: Exception) -> None:
    """A WARNING per kind of failure: this could run at every command."""
    text = str(exc) or type(exc).__name__
    if text not in _job_failures_announced:
        _job_failures_announced.add(text)
        log.warning(
            "A command runs without a Job Object (%s): its processes are found by "
            "parent link alone, so the ceiling and the kill do not reach one whose "
            "parent has exited", text,
        )


def _new_command_job() -> Any:
    """The job for the next command, or None: off Windows, or when it cannot be made."""
    if sys.platform != "win32":
        return None
    jobs = _job_module()
    if jobs is None:
        return None
    try:
        import psutil  # noqa: F401  # `_wake` needs it; without it no child is left suspended

        return jobs.create_command_job()
    except Exception as exc:
        _announce_job_failure(exc)
        return None


def _job_of(process: Any) -> Any:
    """The `CommandJob` a child entered, or None."""
    job = getattr(process, _COMMAND_JOB_ATTR, None)
    jobs = _job_module() if job is not None else None
    return job if jobs is not None and isinstance(job, jobs.CommandJob) else None


def _wake(process: "subprocess.Popen") -> None:
    """Start a child created suspended, or raise: `psutil.Process.resume`, NtResumeProcess
    on Windows. `Popen` keeps no thread handle to give `ResumeThread` (ADR-046, 2026-11-04)."""
    import psutil

    psutil.Process(process.pid).resume()


def _enter_job_and_start(process: "subprocess.Popen", job: Any) -> bool:
    """Put a suspended child in `job` and wake it. A job that refuses it is let go and
    the child runs without one. False: it could not be woken, having run nothing, and
    the caller starts it again without a job."""
    try:
        job.enter(process)
        setattr(process, _COMMAND_JOB_ATTR, job)
    except Exception as exc:
        _announce_job_failure(exc)
        job.close()
    try:
        _wake(process)
        return True
    except Exception as exc:
        reason = f"could not be woken: {type(exc).__name__}"
        if reason not in _job_failures_announced:
            _job_failures_announced.add(reason)
            log.warning("pid %s %s (%s); starting it again without a job", process.pid, reason, exc)
    job.close()
    try:
        process.kill()
        process.wait(5)
    except Exception as exc:
        log.warning("the suspended pid %s could not be killed either (%s: %s); it stays, frozen",
                    process.pid, type(exc).__name__, exc)
    for stream in (process.stdout, process.stderr):
        try:
            stream.close()
        except Exception:
            pass
    return False


_DRAIN_AFTER_KILL_SECONDS = 5
_WOKEN_ASKED_EVERY_S = 0.1
# After a person's Kill: for what the pipes already hold, then what holds them is left.
_READ_AFTER_A_KILL_S = 0.5
# Above the job's verify (5 s) and the registry's wait for the code (2 s): the answer comes.
_KILL_ANSWER_WAIT_S = 10.0
_READ_CHUNK_BYTES = 65536
# The registry hears of output at most this often: a chatty command reads a
# 64 KiB chunk far more often than anyone needs `last_output_at` to move, and
# each note takes the registry lock. The exact time of the last chunk is kept
# by the reader and given to the registry once more before the end.
_OUTPUT_NOTE_MIN_INTERVAL_S = 0.1


def _decode_output(chunks: Sequence[bytes]) -> str:
    """The text `Popen(text=True, encoding="utf-8", errors="replace")` gave: one
    decode of all the bytes (a character split across two reads stays whole),
    then universal newlines, as `subprocess` translates them."""
    text = b"".join(chunks).decode("utf-8", "replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _join_bytes(chunks: Sequence[bytes]) -> bytes:
    return b"".join(chunks)


class _OutputReader:
    """Both pipes of a child, read as the bytes arrive, so the time of the last
    output is known (ADR-046 point 3, `last_output_at`). One daemon thread per
    pipe. `decode` makes `text()`: UTF-8 text, or the bytes for `run_probe`.

    After `abandon` a reader keeps nothing it reads, leaves at the next chunk and
    closes its own end of the pipe, so a descendant that escaped the kill and keeps
    writing does not grow the backend. One blocked on a silent pipe stays blocked,
    holding what it had. Only the reading thread closes its stream: closing a
    buffered reader another thread is blocked in can wait on that reader's lock.

    `on_stdout`, when given, gets each complete stdout line as it arrives (UTF-8,
    `errors="replace"`, line ending stripped), from the stdout reader's thread;
    a last line with no newline is given at the pipe's end. What it raises is
    ignored, as `on_output`'s is. `on_stderr` is the same for stderr; with
    `cr_ends_line` a bare carriage return ends a line too and empty lines are not given.
    """

    def __init__(
        self,
        process: "subprocess.Popen",
        on_output: Callable[[float], None],
        decode: Callable[[Sequence[bytes]], Any] = _decode_output,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        cr_ends_line: bool = False,
    ):
        self._decode = decode
        self._on_line = {"stdout": on_stdout, "stderr": on_stderr}
        self._cr_ends_line = cr_ends_line
        self._partial_line = {"stdout": b"", "stderr": b""}
        self._chunks: dict = {"stdout": [], "stderr": []}
        # Each pipe's last chunk, wall clock, written only by its own reader.
        self._last_chunk_at: dict = {"stdout": None, "stderr": None}
        self._noted_at = float("-inf")  # monotonic; shared, a race costs one extra note
        self._abandoned = False
        self._on_output = on_output
        self._threads = [
            threading.Thread(
                target=self._collect, args=(getattr(process, name), name),
                name=f"dpc-output-{process.pid}-{name}", daemon=True,
            )
            for name in ("stdout", "stderr")
        ]
        for thread in self._threads:
            thread.start()

    def _collect(self, stream: Any, name: str) -> None:
        if stream is None:
            return
        sink = self._chunks[name]
        read = getattr(stream, "read1", None) or stream.read
        try:
            while not self._abandoned:
                chunk = read(_READ_CHUNK_BYTES)
                if not chunk or self._abandoned:
                    break
                sink.append(chunk)
                if self._on_line[name] is not None:
                    self._give_lines(name, chunk)
                self._last_chunk_at[name] = at = time.time()
                now = time.monotonic()
                if now - self._noted_at >= _OUTPUT_NOTE_MIN_INTERVAL_S:
                    self._noted_at = now
                    try:
                        self._on_output(at)
                    except Exception:
                        pass  # the registry must never cost the output
        except (OSError, ValueError):
            pass  # the pipe was closed under the read
        finally:
            if self._on_line[name] is not None and self._partial_line[name] and not self._abandoned:
                self._give_line(name, self._partial_line[name])
            try:
                stream.close()
            except Exception:
                pass

    def _give_lines(self, name: str, chunk: bytes) -> None:
        data = self._partial_line[name] + chunk
        if self._cr_ends_line:
            *lines, self._partial_line[name] = re.split(rb"[\r\n]", data)
            lines = [line for line in lines if line]
        else:
            *lines, self._partial_line[name] = data.split(b"\n")
        for line in lines:
            self._give_line(name, line)

    def _give_line(self, name: str, line: bytes) -> None:
        try:
            self._on_line[name](line.decode("utf-8", errors="replace").rstrip("\r"))
        except Exception:
            pass  # a caller's parser must never cost the output

    @property
    def last_output_at(self) -> Optional[float]:
        """When either pipe last gave bytes (epoch seconds), or None."""
        times = [t for t in self._last_chunk_at.values() if t is not None]
        return max(times) if times else None

    def abandon(self) -> None:
        """The call is over: keep nothing more, and leave at the next chunk."""
        self._abandoned = True

    def wait(self, deadline: float, woken: Optional[Callable[[], bool]] = None) -> bool:
        """Both pipes at their end before `deadline` (monotonic). `woken`, asked every
        `_WOKEN_ASKED_EVERY_S`, gives up the wait early; a pipe's end still returns at once."""
        for thread in self._threads:
            while thread.is_alive():
                left = deadline - time.monotonic()
                if left <= 0 or (woken is not None and woken()):
                    break
                thread.join(left if woken is None else min(left, _WOKEN_ASKED_EVERY_S))
        return not any(thread.is_alive() for thread in self._threads)

    def text(self) -> tuple:
        # Copies: after `abandon` a reader may still be between its check and its append.
        return (self._decode(list(self._chunks["stdout"])),
                self._decode(list(self._chunks["stderr"])))


def _wait_for_output(
    process: "subprocess.Popen", output: _OutputReader, timeout: float,
    woken: Optional[Callable[[], bool]] = None,
) -> None:
    """What `communicate(timeout=…)` waited for: both pipes at their end and the
    process gone, inside one bound. Raises `subprocess.TimeoutExpired` past it, or
    when `woken` gave up the wait."""
    deadline = time.monotonic() + timeout
    if not output.wait(deadline, woken):
        raise subprocess.TimeoutExpired(getattr(process, "args", None), timeout)
    process.wait(timeout=max(0.0, deadline - time.monotonic()))


def _drain_after_kill(process: "subprocess.Popen", output: Optional[_OutputReader] = None) -> tuple:
    """Collect whatever output exists, and never wait on it for ever.

    After a successful tree kill every handle-holder is gone and EOF arrives at
    once. After a partial one it does not, and this is the exact place the old
    code waited for it with no bound. A few seconds is enough to pick up what a
    dead process already wrote; past that the output is not worth a hung agent.
    With `output` (the readers `run_supervised` started) the same bound holds over
    them, and a drain that gives up returns what they had read and stops them;
    without it, over `communicate()`, and a drain that gives up returns nothing.
    """
    try:
        if output is None:
            return process.communicate(timeout=_DRAIN_AFTER_KILL_SECONDS)
        _wait_for_output(process, output, _DRAIN_AFTER_KILL_SECONDS)
        return output.text()
    except subprocess.TimeoutExpired:
        if output is None:
            log.warning(
                "pipes still open %ss after killing pid %s — a descendant escaped the kill; "
                "abandoning the output rather than waiting",
                _DRAIN_AFTER_KILL_SECONDS, process.pid,
            )
            return ("", "")
        output.abandon()
        stdout, stderr = output.text()
        log.warning(
            "pipes still open %ss after killing pid %s — a descendant escaped the kill; "
            "returning the %d chars of stdout and %d of stderr read so far and "
            "stopping the readers rather than waiting",
            _DRAIN_AFTER_KILL_SECONDS, process.pid, len(stdout), len(stderr),
        )
        return stdout, stderr
    except Exception as exc:
        log.warning("draining pid %s after kill failed: %s", process.pid, exc)
        if output is None:
            return ("", "")
        output.abandon()
        return output.text()


# `subprocess.CREATE_NO_WINDOW` exists only on Windows; the value is spelled
# here so the Windows branch can be tested by injection on any platform.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_SUSPENDED = 0x00000004


def _command_text(cmd) -> str:
    return cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)


# ------------------------------------------- what a timeout leaves behind
#
# A command killed at its timeout is the one whose output the agent most needs
# to see the end of: that is where it stopped. Measured 2026-10-24: Ark's
# `llama-tokenize … | findstr … | more +0` captured 1 151 755 chars of stdout
# and the agent was shown the first 50 000 — nothing that said `more` was
# sitting at its prompt waiting for a key.

TAIL_LINES = 20
TAIL_CHARS = 2000

_ANSI_CSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PAGER_PROMPTS = (
    re.compile(r"^--\s*More\b.*--\s*$"),           # Windows more: `-- More  --`, `-- More (12%) --`
    re.compile(r"^--More--(\(\d+%\))?\s*$"),       # util-linux more
    re.compile(r"^(:|\(END\))\s*$"),               # less
)

PAGER_HINT = (
    "The output ends at a pager prompt ({prompt!r}): the command was waiting "
    "for a key, and {tool} has no keyboard - drop the `| more` (or other "
    "pager) and {then}."
)


def pager_prompt_at_end(text: Optional[str]) -> Optional[str]:
    """The pager prompt the text ends at, or None.

    Windows `more` writes its prompt to stdout even when stdout is a pipe,
    and then waits for a key on the console. A POSIX pager with a pipe for
    stdout copies instead of paging, so the other two patterns are a belt.
    """
    if not text:
        return None
    last = _ANSI_CSI.sub("", text.rstrip("\r\n").rsplit("\n", 1)[-1]).strip()
    if last and any(p.match(last) for p in _PAGER_PROMPTS):
        return last
    return None


def output_tail(text: str, lines: int = TAIL_LINES, max_chars: int = TAIL_CHARS) -> str:
    """The last `lines` lines of `text`, never longer than `max_chars`."""
    tail = "\n".join(text.rstrip("\r\n").split("\n")[-lines:])
    return tail[-max_chars:]


def _lines(text: str) -> int:
    return text.count("\n") + (0 if text.endswith("\n") else 1) if text else 0


def captured_sizes(run: "SupervisedRun") -> str:
    """One sentence: how much of each stream was captured before the kill."""
    def one(name: str, text: str) -> str:
        if not text:
            return f"{name} empty"
        return f"{name} {len(text):,} chars in {_lines(text):,} lines"
    return f"Captured before the kill: {one('stdout', run.stdout or '')}, {one('stderr', run.stderr or '')}."


def timeout_details(
    run: "SupervisedRun", *, tool: str, stored: Optional[dict] = None,
) -> list:
    """What a timed-out run tells the agent after its first sentence.

    The sizes; the pager sentence when the output ends at a pager prompt;
    where the full captured streams are kept, when the caller stored them
    (`stored` maps "stdout"/"stderr" to an address read_file resolves); and
    the last lines of each stream that is longer than its tail.
    """
    out = [captured_sizes(run)]
    prompt = pager_prompt_at_end(run.stdout) or pager_prompt_at_end(run.stderr)
    if prompt:
        out.append(PAGER_HINT.format(
            prompt=prompt, tool=tool,
            then="read the stored output instead" if stored else "run it again without it",
        ))
    if stored:
        where = ", ".join(f"{name} at {addr}" for name, addr in stored.items())
        out.append(f"Full captured output: {where} (read_file reads it).")
    for name in ("stdout", "stderr"):
        text = getattr(run, name) or ""
        tail = output_tail(text)
        if text and len(tail) < len(text.rstrip("\r\n")):
            out.append(f"[last {tail.count(chr(10)) + 1} lines of {name}]\n{tail}")
    return out


@dataclass
class SupervisedRun:
    """What happened, in the terms a caller has to report to an agent.

    `stdout` and `stderr` are text (UTF-8, `errors="replace"`, newlines
    translated) for every run, except one started with `output_bytes`, which
    `run_probe` does: there they are the bytes as the child wrote them, and
    `run_probe` decodes them itself. Built outside `run_supervised`, both are ""."""

    returncode: Optional[int] = None
    stdout: Union[str, bytes] = ""
    stderr: Union[str, bytes] = ""
    timed_out: bool = False
    exceeded_mb: Optional[int] = None
    # The ceiling this run was held to, so a report names the one applied.
    # 0 = the ceiling was off; None = not set (built outside run_supervised).
    ceiling_mb: Optional[int] = None
    killed: str = ""
    # How the process registry recorded the end (ADR-046 point 4); empty when
    # the run was not registered.
    exit_reason: str = ""
    # Windows: the root exited and something it left still held the pipes at the
    # timeout. Nothing was killed and `returncode` is the root's. A person's Kill
    # before that says what it did in `killed`, and this stays False.
    left_running: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and self.exceeded_mb is None


def run_supervised(
    cmd,
    *,
    launcher: str,
    timeout: int,
    cwd: Optional[str] = None,
    shell: bool = False,
    env: Optional[dict] = None,
    ceiling_mb: Optional[int] = None,
    popen_kwargs: Optional[dict] = None,
    log_as: Optional[str] = None,
    launcher_kind: str = "tool",
    output_bytes: bool = False,
    while_stopping: bool = False,
    on_stdout: Optional[Callable[[str], None]] = None,
    on_stderr: Optional[Callable[[str], None]] = None,
    cr_ends_line: bool = False,
) -> SupervisedRun:
    """Spawn, watch, and never wait unbounded on anything.

    `subprocess.run(timeout=…)` is what this replaces, and on Windows that call
    is the defect itself: on TimeoutExpired it kills the direct child only and
    then calls `communicate()` **again with no timeout**. A surviving grandchild
    holds the inherited pipe, EOF never arrives, and the caller waits for ever.

    `launcher` is not decoration. A spawn that no log names cannot be attributed
    once the process is gone, which is exactly the position this machine was in
    on 2026-08-26, so every process started here announces who asked for it.
    `log_as` is the command the log names when `cmd` is a wrapper around it.

    The pipes are read as the bytes arrive, not with one `communicate()`, so the
    registry learns when the child last wrote (`last_output_at`); the text is
    decoded once at the end, exactly as `text=True, encoding="utf-8",
    errors="replace"` gave it. The bound is the same: the pipes' end and the
    process's inside `timeout`, then the bounded drain after a kill; a drain
    that gives up returns what was read by then and stops the readers.

    `launcher_kind` is `tool` for an agent's tool and `subsystem` for a spawn no
    tool made (`run_probe`'s). With `output_bytes` the run's `stdout` and
    `stderr` are the bytes as written, for a caller that decodes them itself.
    `while_stopping` is the registry's `check_open` argument (`run_probe`'s).
    `on_stdout` gets each stdout line as it arrives (`_OutputReader`), for a
    caller that reads a child's progress live; `stdout` still holds all of it.
    `on_stderr` and `cr_ends_line` are `_OutputReader`'s.

    On Windows the child starts suspended and enters a `CommandJob` before its first
    instruction, so nothing it starts is born outside. The root decides: while it lives
    the job is summed, and killed at the ceiling or the timeout; once it has exited
    nothing automatic is killed here, however the pipes stand. Pipes still held at the
    timeout return what was read, with `left_running`; a person's Kill before that
    (`kill_what_it_left`) ends the wait at once, and `killed` says what it did.
    """
    ceiling = ceiling_mb if ceiling_mb is not None else _MEMORY_CEILING_MB
    if ceiling is None:
        ceiling = _read_memory_ceiling()
    kwargs = dict(popen_kwargs or {})
    if platform.system() == "Windows":
        # A hidden console of its own, not the service's. A closed stdin is not
        # enough: `more` at its `-- More --` prompt opens CONIN$ itself, turns
        # PROCESSED|LINE|ECHO off to read a key, and when the timeout tree-kills
        # it the console it shared stays raw — on 2026-10-22 and 2026-10-24 that
        # was the service's, and Ctrl+C stopped reaching the backend. A caller's
        # own creationflags are kept as given.
        kwargs.setdefault("creationflags", CREATE_NO_WINDOW)
    else:
        # A session of its own, so one killpg reaches the whole descendant set.
        # It is also why a pager cannot reach the operator's terminal here: a
        # new session has no controlling terminal, so opening /dev/tty fails
        # (ENXIO), and a pager whose stdout is a pipe pages nothing anyway.
        kwargs.setdefault("start_new_session", True)

    registry = _registry()
    if registry is not None:
        # Before the child exists: a spawn the backend's stop has refused must
        # not be born (ADR-046 point 7, step 1).
        registry.check_open(launcher, launcher_kind, while_stopping=while_stopping)
    job = _new_command_job()
    while True:
        started_as = dict(kwargs)
        if job is not None:
            started_as["creationflags"] = kwargs.get("creationflags", 0) | CREATE_SUSPENDED
        try:
            process = subprocess.Popen(
                cmd,
                shell=shell,
                # Bytes: `_OutputReader` decodes them once, as text mode would have.
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=env,
                # Nobody is sitting at this process; a prompt would be asked of the
                # operator's console and waited for until the timeout ran out.
                stdin=subprocess.DEVNULL,
                **started_as,
            )
        except BaseException:
            if job is not None:
                job.close()
            raise
        if job is None or _enter_job_and_start(process, job):
            break
        job = None
    try:
        detail = f"timeout {timeout}s, ceiling {ceiling or 'off'} MB"
        if registry is not None:
            try:
                registry.register(
                    process.pid,
                    launcher=launcher,
                    launcher_kind=launcher_kind,
                    command=log_as or _command_text(cmd),
                    handle=process,
                    log=log,
                    detail=detail,
                    cwd=cwd,
                    while_stopping=while_stopping,
                )
            except Exception as refusal:
                # Closed in the instant between the check and here, or a malformed
                # entry: either way the child exists and nobody would end it.
                _kill_process_tree(process)
                stopped_at_once = _started_then_killed(refusal)
                if stopped_at_once is not None:
                    # Not "was not started": the child lived for an instant and may
                    # have done something, which the model is told to check.
                    raise stopped_at_once from refusal
                raise
        else:
            log.info(
                "spawned pid %s for %s (%s): %.120s",
                process.pid, launcher, detail, log_as or _command_text(cmd),
            )

        def _note_stop(reason: str) -> Callable[[], None]:
            return lambda: registry.note_stop_sent(process.pid, reason) if registry is not None else None

        verdict: dict = {}
        watch_thread: Optional[threading.Thread] = None
        watch_stop = threading.Event()
        if ceiling and ceiling > 0:
            watch_thread = threading.Thread(
                target=_watch_memory,
                args=(process, ceiling, verdict, watch_stop, _note_stop("memory_ceiling")),
                name=f"dpc-memory-watch-{process.pid}",
                daemon=True,
            )
            watch_thread.start()

        def _noted(at: float) -> None:
            if registry is not None:
                registry.note_output(process.pid, at)

        output = _OutputReader(
            process, _noted, _join_bytes if output_bytes else _decode_output, on_stdout,
            on_stderr=on_stderr, cr_ends_line=cr_ends_line,
        )
        run = SupervisedRun(ceiling_mb=ceiling)

        def _kill_of_what_it_left() -> Optional[_KillOfWhatItLeft]:
            return getattr(process, _KILL_OF_WHAT_IT_LEFT_ATTR, None)

        def _kill_answered() -> bool:
            kill = _kill_of_what_it_left()
            return kill is not None and kill.answered.is_set()

        try:
            _wait_for_output(process, output, timeout, woken=_kill_answered)
            run.stdout, run.stderr = output.text()
            run.returncode = process.returncode
        except subprocess.TimeoutExpired:
            kill = _kill_of_what_it_left()
            if kill is not None:
                kill.answered.wait(_KILL_ANSWER_WAIT_S)
                output.wait(time.monotonic() + _READ_AFTER_A_KILL_S)
                output.abandon()
                run.stdout, run.stderr = output.text()
                run.returncode = process.poll()
            elif platform.system() == "Windows" and process.poll() is not None:
                # `start` from cmd hands its child the inheritable pipes, and cmd has no
                # way to give them up: this is a command that ended, not one that hung.
                output.abandon()
                run.stdout, run.stderr = output.text()
                run.returncode = process.returncode
                run.left_running = True
                log.info(
                    "pid %s for %s exited with %s and left a process holding its pipes; "
                    "stopped waiting at the %ss timeout, nothing was killed: %.200s",
                    process.pid, launcher, process.returncode, timeout,
                    (log_as or _command_text(cmd)).replace("\r", " ").replace("\n", " "),
                )
            else:
                run.timed_out = True
                _note_stop("timeout")()  # before the kill: a SIGKILL is not a crash
                run.killed = _kill_process_tree(process)
                run.stdout, run.stderr = _drain_after_kill(process, output)
                run.returncode = process.returncode
                # The ceiling kill always said so here; the timeout kill did not, and
                # three agent commands that left the console raw were visible only in
                # the agents' tools.jsonl.
                prompt = None if output_bytes else (
                    pager_prompt_at_end(run.stdout) or pager_prompt_at_end(run.stderr))
                log.warning(
                    "the command tree of pid %s for %s ran past its %ss timeout - %s; "
                    "%d chars of stdout and %d of stderr captured%s: %.200s",
                    process.pid, launcher, timeout, run.killed,
                    len(run.stdout or ""), len(run.stderr or ""),
                    f"; the output ends at a pager prompt {prompt!r}" if prompt else "",
                    (log_as or _command_text(cmd)).replace("\r", " ").replace("\n", " "),
                )
        kill = _kill_of_what_it_left()
        if kill is not None:
            kill.answered.wait(_KILL_ANSWER_WAIT_S)
            run.killed = kill.said or "the kill had not finished when the run ended; a process may survive"
            log.info("pid %s for %s had exited with %s and a Kill ended the wait: %s",
                     process.pid, launcher, run.returncode, run.killed)
        if watch_thread is not None:
            # communicate() can return before the watcher has written its verdict.
            # A watcher mid-kill finishes it (it is past its sleep); one asleep is
            # woken and leaves without a poll, so a short command costs no interval.
            watch_stop.set()
            watch_thread.join(timeout=15)
        if verdict.get("exceeded_mb"):
            run.exceeded_mb = verdict["exceeded_mb"]
            if not run.killed:
                run.killed = verdict.get("killed") or "the kill had not finished when the run ended; a descendant may survive"
        if registry is not None:
            # Last, with the stop (if any) already announced: the word comes from
            # what was sent, and a code nobody sent is read for a death. A kill
            # whose pipes never closed may leave the code unread; the stop that was
            # announced still names the end.
            code = process.returncode
            if code is None:
                try:
                    code = process.poll()
                except Exception:
                    code = None
            try:
                last = output.last_output_at
                if last is not None:
                    # The notes were throttled; the entry ends with the last bytes' time.
                    registry.note_output(process.pid, last)
                ended = registry.end(process.pid, code)
            except Exception as exc:  # the registry must never take a finished command down
                log.warning("process registry: could not record the end of pid %s: %s", process.pid, exc)
                ended = None
            if ended is not None:
                run.exit_reason = ended.exit_reason or ""
        return run
    finally:
        # On every path, and it ends nothing: what a command left stays.
        command_job = _job_of(process)
        if command_job is not None:
            command_job.close()


# The subsystems a short probe runs as (ADR-046 point 3).
PROBE_LAUNCHERS = ("device_probe", "git_helper")


def _text_mode_encoding() -> str:
    """The encoding `Popen(text=True)` picks when given none: UTF-8 in UTF-8
    mode, else the locale's (a localized Windows tool's code page, not UTF-8)."""
    if sys.flags.utf8_mode:
        return "utf-8"
    getencoding = getattr(locale, "getencoding", None)  # 3.11+
    return getencoding() if getencoding is not None else locale.getpreferredencoding(False)


def _decode_as_text_mode(data: bytes, encoding: Optional[str], errors: Optional[str]) -> str:
    """What `subprocess.run(text=True, encoding=…, errors=…)` returned for these bytes."""
    text = data.decode(encoding or _text_mode_encoding(), errors or "strict")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def run_probe(
    cmd: Sequence[str],
    *,
    launcher: str,
    timeout: float,
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
    text: bool = False,
    encoding: Optional[str] = None,
    errors: Optional[str] = None,
    check: bool = False,
    while_stopping: bool = False,
) -> "subprocess.CompletedProcess":
    """`subprocess.run(cmd, capture_output=True, …)` for a short command, through
    `run_supervised` and so in the registry (ADR-046 point 5): the same return,
    the same exceptions, and the console, session, ceiling and bounded waits
    every child gets. `launcher` is `device_probe` or `git_helper`, entered as
    `launcher_kind: subsystem`; inside a tool call it keeps that call's origin.

    Output is bytes, or text when `text`, `encoding` or `errors` is given,
    decoded as text mode decodes (the locale's encoding when none is named,
    strict without `errors`) after the end is recorded. Raises `OSError` from
    the spawn (`FileNotFoundError` for a missing binary), `TimeoutExpired` once
    the timeout killed the tree (output decoded with `replace`, so the timeout
    is what the caller sees), `CalledProcessError` with `check`, and
    `ProcessRegistryClosed` once the backend's stop began, unless the caller
    passes `while_stopping` for a `device_probe`: only the stop's own VRAM
    release check does (point 7).
    """
    if launcher not in PROBE_LAUNCHERS:
        raise ValueError(f"{launcher!r} is not a probe launcher ({', '.join(PROBE_LAUNCHERS)})")
    run = run_supervised(
        list(cmd), launcher=launcher, launcher_kind="subsystem", timeout=timeout,
        cwd=cwd, env=env, output_bytes=True, while_stopping=while_stopping,
    )
    as_text = text or encoding is not None or errors is not None
    if run.timed_out:
        if as_text:
            out, err = (_decode_as_text_mode(b, encoding, "replace") for b in (run.stdout, run.stderr))
        else:
            out, err = run.stdout, run.stderr
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
    out, err = run.stdout, run.stderr
    if as_text:
        out, err = _decode_as_text_mode(out, encoding, errors), _decode_as_text_mode(err, encoding, errors)
    done = subprocess.CompletedProcess(cmd, run.returncode, out, err)
    if check:
        done.check_returncode()
    return done
