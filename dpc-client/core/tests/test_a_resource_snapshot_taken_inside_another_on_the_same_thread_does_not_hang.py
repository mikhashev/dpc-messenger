"""A resource snapshot taken while another is being read on the same thread returns instead of
hanging. A coroutine dropped mid-way is closed by the garbage collector on whatever runs at that
moment; its `async_log_operation_resources` exit then takes a snapshot from inside the CPU read
(seen 2026-12-12 in a full suite: a supervisor's stop finalised inside psutil.cpu_percent, under
a plain Lock, and the test hung for 15 minutes).
"""

import threading

import pytest

from dpc_client_core import resource_snapshot as rs

BOUND = 10.0


def _in_a_thread(fn):
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:  # the test reads what happened
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(BOUND)
    assert not t.is_alive(), "the read hung on its own lock"
    return out


def test_a_cpu_read_from_inside_a_cpu_read_returns(monkeypatch):
    psutil = pytest.importorskip("psutil")
    real = psutil.cpu_percent
    nested, entered = [], []

    def cpu_percent(*args, **kwargs):
        if not entered:
            entered.append(True)
            nested.append(rs._read_cpu_cores())   # what a finaliser running here would do
        return real(*args, **kwargs)

    monkeypatch.setattr(psutil, "cpu_percent", cpu_percent)
    out = _in_a_thread(rs._read_cpu_cores)
    assert "error" not in out and len(nested) == 1


def test_a_plain_cpu_read_still_returns_its_four_values():
    out = _in_a_thread(rs._read_cpu_cores)
    assert "error" not in out and len(out["value"]) == 4


def test_the_process_cpu_lock_is_reentrant_too():
    def twice():
        with rs._PROC_CPU_LOCK:
            took = rs._PROC_CPU_LOCK.acquire(timeout=1)
            if took:
                rs._PROC_CPU_LOCK.release()
            return took

    assert _in_a_thread(twice).get("value") is True
