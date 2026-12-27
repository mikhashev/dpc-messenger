"""`killpg` cannot reach a descendant that gave itself a new session.

Measured 2026-08-27 in a Linux container against the real `run_supervised`: a
grandchild started with `start_new_session=True` outlived the group kill, held
the inherited pipes, and made the call take 10 s against a 5 s timeout — our own
log naming it, «pipes still open 5s after killing pid 11 — a descendant escaped
the kill». With the parent-link walk it dies with everything else and the call
takes 5 s.

The same probe on Windows found no gap: `taskkill /T` walks parent links, which
`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP` does not break. The entry that
prompted this named `CREATE_BREAKAWAY_FROM_JOB`, which concerns Job objects and
defeats neither.
"""
import os
import platform
import subprocess
import sys
import time
import types

import pytest

from dpc_client_core.dpc_agent.tools import process as proc

IS_WINDOWS = platform.system() == "Windows"


# --- the walk of the whole process table, on any platform ---


@pytest.fixture
def no_children_file(monkeypatch):
    """A kernel built without `/proc/<pid>/task/<tid>/children`, or no `/proc` at all."""
    monkeypatch.setattr(proc, "_descendants_from_proc", lambda pid: None)


def test_the_walk_finds_a_grandchild_and_not_only_a_child(monkeypatch, no_children_file):
    """A child that called setsid keeps its parent link — that is the whole point."""
    monkeypatch.setattr(proc, "_parent_map_from_proc",
                        lambda: {10: [11, 12], 11: [13], 13: [14], 99: [100]})
    assert sorted(proc._descendants(10)) == [11, 12, 13, 14]


def test_a_process_with_no_children_walks_to_nothing(monkeypatch, no_children_file):
    monkeypatch.setattr(proc, "_parent_map_from_proc", lambda: {10: [11]})
    assert proc._descendants(11) == []


def test_the_walk_falls_back_to_ps_where_there_is_no_proc(monkeypatch, no_children_file):
    """macOS has no /proc and always has ps; a slim container is the reverse."""
    monkeypatch.setattr(proc, "_parent_map_from_proc", lambda: {})
    monkeypatch.setattr(proc, "_parent_map_from_ps", lambda pid: {7: [8]})
    assert proc._descendants(7) == [8]


def test_neither_source_is_an_empty_answer_rather_than_a_crash(monkeypatch, no_children_file):
    monkeypatch.setattr(proc, "_parent_map_from_proc", lambda: {})
    monkeypatch.setattr(proc, "_parent_map_from_ps", lambda pid: {})
    assert proc._descendants(7) == []


def test_ps_missing_is_survivable(monkeypatch):
    """`python:3.12-slim` carries no ps at all — measured, not assumed."""
    def _no_ps(*a, **k):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(subprocess, "run", _no_ps)
    assert proc._parent_map_from_ps(1) == {}


def test_a_torn_proc_entry_does_not_lose_the_rest(monkeypatch, tmp_path):
    """A process can end between listing /proc and reading its status."""
    (tmp_path / "10").mkdir()
    (tmp_path / "10" / "status").write_text("Name:\tsh\nPPid:\t1\n", encoding="utf-8")
    (tmp_path / "11").mkdir()  # no status file: it ended while we looked
    (tmp_path / "self").mkdir()

    import os as _os
    monkeypatch.setattr(_os.path, "isdir", lambda p: True)
    monkeypatch.setattr(_os, "listdir", lambda p: ["10", "11", "self"])
    real_open = open

    def _open(path, *a, **k):
        return real_open(str(path).replace("/proc", str(tmp_path)).replace("\\proc", str(tmp_path)), *a, **k)

    monkeypatch.setattr("builtins.open", _open)
    assert proc._parent_map_from_proc() == {1: [10]}


# --- the walk of the command's own tree ---


def _a_kernel_with_children_files(monkeypatch, lists):
    """`lists`: pid -> what its children read as, one answer per walk; the last one repeats."""
    monkeypatch.setattr(proc.os.path, "exists", lambda p: True)
    answers = {pid: list(reads) for pid, reads in lists.items()}

    def children(pid):
        left = answers.get(pid, [[]])
        return left.pop(0) if len(left) > 1 else left[0]

    monkeypatch.setattr(proc, "_children_from_proc", children)


def test_a_child_the_kernel_left_out_of_one_read_is_found_by_the_other(monkeypatch):
    _a_kernel_with_children_files(monkeypatch, {10: [[11], [11, 12]], 12: [[13]]})
    assert sorted(proc._descendants(10)) == [11, 12, 13]


def test_a_child_gone_by_the_second_read_is_still_named(monkeypatch):
    """Its own children are reparented by then, so the first answer is the only one with them."""
    _a_kernel_with_children_files(monkeypatch, {10: [[11], []], 11: [[12]]})
    assert sorted(proc._descendants(10)) == [11, 12]


def test_a_command_with_no_children_does_not_send_the_walk_over_the_whole_table(monkeypatch):
    """An empty answer is an answer; only None asks the other sources."""
    _a_kernel_with_children_files(monkeypatch, {})
    monkeypatch.setattr(proc, "_parent_map_from_proc", lambda: pytest.fail("the whole table was read"))
    monkeypatch.setattr(proc, "_parent_map_from_ps", lambda pid: pytest.fail("ps was asked"))
    assert proc._descendants(10) == []


HAS_CHILDREN_FILE = os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children")


@pytest.mark.skipif(not HAS_CHILDREN_FILE, reason="this kernel keeps no `children` file")
def test_the_walk_reads_only_the_commands_own_processes(monkeypatch):
    """Beside busy threads a kill waits for the GIL once per file it opens, so what bounds the
    kill is the number of files. The grandchild is started by a thread that is not the main one:
    the kernel lists it under that thread."""
    code = ("import subprocess, sys, threading, time\n"
            "def child():\n"
            "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
            " start_new_session=True)\n"
            "    print(p.pid, flush=True)\n"
            "    time.sleep(60)\n"
            "threading.Thread(target=child).start()\n"
            "time.sleep(60)\n")
    strangers = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) for _ in range(5)]
    command = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    grandchild = int(command.stdout.readline())
    opened = []
    real_open, real_os_open = open, os.open

    def counted(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    def os_counted(path, *args, **kwargs):
        opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counted)
    monkeypatch.setattr(proc.os, "open", os_counted)
    try:
        found = proc._descendants(command.pid)
    finally:
        monkeypatch.undo()
        for one in (command, *strangers):
            one.kill()
            one.wait()
        try:
            os.kill(grandchild, 9)
        except ProcessLookupError:
            pass
    assert found == [grandchild]
    of = {int(path.split("/")[2]) for path in opened if path.startswith("/proc/")}
    assert of == {command.pid, grandchild}


# --- and the thing itself, where the platform allows it ---


@pytest.mark.skipif(IS_WINDOWS, reason="killpg and setsid are POSIX; Windows has no gap here")
def test_a_setsid_grandchild_is_killed_with_the_command(tmp_path):
    marker = "SETSID_GRANDCHILD_PROBE"
    spawner = tmp_path / "spawner.py"
    spawner.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c',\n"
        f"                  'import time; time.sleep(30)  # {marker}'],\n"
        "                 start_new_session=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    def alive():
        out = subprocess.run(["ps", "-Ao", "pid=,args="], capture_output=True, text=True)
        return [l for l in out.stdout.splitlines() if marker in l and "ps -Ao" not in l]

    assert alive() == [], "control: nothing carrying the marker before the run"
    started = time.monotonic()
    run = proc.run_supervised(f"{sys.executable} {spawner}",
                              launcher="test", timeout=5, shell=True)
    elapsed = time.monotonic() - started
    time.sleep(1)

    assert alive() == [], "a descendant in its own session outlived the kill"
    assert elapsed < 8, f"the drain waited on an escaped descendant ({elapsed:.1f}s)"
    assert "killed" in (run.killed or "")


@pytest.mark.skipif(not IS_WINDOWS, reason="the /proc reader is a POSIX path")
def test_there_is_no_proc_on_windows_and_that_is_not_an_error():
    assert proc._parent_map_from_proc() == {}
