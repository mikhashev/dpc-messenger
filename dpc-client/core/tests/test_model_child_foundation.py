"""ADR-055 S1 readiness tests for `dpc_client_core.model_child` and process_registry hooks.

Covers every readiness criterion on Windows / Linux / macOS:
- Lazy start, sync threads + asyncio concurrent callers, raw bytes round-trip, frame limits
- Zero `providers` / `dpc_agent` / `torch` imports in child + inherited env / cpu_only flag
- Stdout / stderr noise (Python print + raw OS FD 1/2) redirected cleanly into log
- Flooded log + bounded tail read on crash, and unwritable log fallback to devnull
- Process tree kill (`stop` / `cancel` kills grandchild too) + external crash -> ChildDiedError
- Hang timeout -> kills hung child + raises ChildTimeoutError + restarts cleanly on next call
- Closed pipe exit -> child exits cleanly on EOF without `PR_SET_PDEATHSIG`
- Idle exit (`idle_unload` + frozen clock) & immediate `yield_if_idle` (`swap`)
- Closed error classes + 3-deaths-in-10-min circuit breaker + cooldown reset
- Priority ordering (interactive query ahead of queued bulk batches)
- ProcessRegistry + ResourceSampler `model_child` VRAM sampling & `cancelled` stop kind
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from dpc_client_core import process_registry as procreg
from dpc_client_core.model_child import (
    ChildCancelledError,
    ChildCircuitOpenError,
    ChildConfig,
    ChildDiedError,
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
    ChildTimeoutError,
    ModelChild,
    ProtocolError,
    read_frame,
    write_frame,
)
from dpc_client_core.process_registry import (
    ENGINES,
    STOP_VALUES,
    SUBSYSTEMS,
    ProcessRegistry,
    ProcessSample,
    ResourceSampler,
    TreeSample,
)


@pytest.fixture(autouse=True)
def _fresh_registry():
    prev = procreg.set_registry(ProcessRegistry())
    try:
        yield procreg.get_registry()
    finally:
        procreg.set_registry(prev)


def _child(tmp_path: Path, name: str = "fake_model", **overrides) -> ModelChild:
    kwargs = {"model_name": name, "handler": "fake", "log_dir": tmp_path / "logs", "idle_timeout_s": 0.0}
    kwargs.update(overrides)
    return ModelChild(ChildConfig(**kwargs))


def _wait_until(predicate, timeout: float = 5.0, step: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(step)
    raise AssertionError("condition not met before timeout")


def test_lazy_start_raw_bytes_and_concurrent_thread_plus_asyncio(tmp_path):
    child = _child(tmp_path)
    try:
        assert not child.is_running
        res1, p1 = child.call("ping")
        assert res1["pong"] is True
        first_worker_pid = res1["pid"]
        first_root_pid = child.pid
        assert child.is_running and first_root_pid is not None
        if first_worker_pid != first_root_pid:
            # Windows `.venv\Scripts\python.exe` launches the real interpreter as its child shim.
            tree_pids = {p.pid for p in psutil.Process(first_root_pid).children(recursive=True)}
            assert first_worker_pid in tree_pids
        assert p1 == b""

        vec_bytes = bytes(range(256)) * 16  # 4 KiB binary payload
        res2, p2 = child.call("echo", {"kind": "sync"}, vec_bytes)
        assert res2["payload_len"] == len(vec_bytes)
        assert p2 == vec_bytes
        assert child.pid == first_root_pid

        async def _run_concurrent():
            thread_res = []
            t = threading.Thread(
                target=lambda: thread_res.append(child.call("sleep_and_echo", {"seconds": 0.08, "tag": "t"}, b"abc"))
            )
            t.start()
            ares, apay = await child.acall("echo", {"kind": "async"}, vec_bytes)
            t.join(timeout=5.0)
            return thread_res[0], (ares, apay)

        (t_res, t_pay), (a_res, a_pay) = asyncio.run(_run_concurrent())
        assert t_res["tag"] == "t" and t_pay == b"abc"
        assert a_res["echo"] == {"kind": "async"} and a_pay == vec_bytes
    finally:
        child.shutdown()


def test_protocol_frame_upper_bounds_refused_without_corrupting_stream():
    buf = io.BytesIO()
    with pytest.raises(ProtocolError):
        write_frame(buf, {"a": "x" * 200}, max_json_bytes=64)
    with pytest.raises(ProtocolError):
        write_frame(buf, {"a": 1}, b"x" * 200, max_payload_bytes=64)

    bad_hdr = io.BytesIO(b"\x00\x00\x00\x00\x00\x00\x00\x00")
    with pytest.raises(ProtocolError):
        read_frame(bad_hdr)

    huge_hdr = io.BytesIO(b"\x10\x00\x00\x00\x00\x00\x00\x00")
    with pytest.raises(ProtocolError):
        read_frame(huge_hdr, max_json_bytes=1024)


def test_child_never_imports_providers_agent_or_torch_and_inherits_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_CHILD_ENV_CANARY", "canary-42")
    child = _child(tmp_path, cpu_only=True, extra_env={"DPC_EXTRA_TEST": "extra-99"})
    try:
        imp_res, _ = child.call("check_imports")
        assert imp_res["forbidden"] == []

        env_res, _ = child.call("check_env", {"key": "DPC_CHILD_ENV_CANARY"})
        assert env_res["value"] == "canary-42"

        cuda_res, _ = child.call("check_env", {"key": "CUDA_VISIBLE_DEVICES"})
        assert cuda_res["value"] == "-1"

        extra_res, _ = child.call("check_env", {"key": "DPC_EXTRA_TEST"})
        assert extra_res["value"] == "extra-99"
    finally:
        child.shutdown()


def test_stdout_and_stderr_noise_goes_to_log_without_breaking_protocol(tmp_path):
    child = _child(tmp_path)
    try:
        payload = b"\x00\x01\x02hello-bytes\xff"
        res, got = child.call("noisy", payload=payload)
        assert res == {"clean": True}
        assert got == payload
        child.call("ping")  # subsequent frame after noise is still intact
    finally:
        child.shutdown()

    log_text = child.log_path.read_text(encoding="utf-8", errors="replace")
    for marker in ("STDOUT-PRINT-NOISE", "STDERR-PRINT-NOISE", "RAW-FD1-NOISE", "RAW-FD2-NOISE"):
        assert marker in log_text


def test_flooded_log_tail_and_unwritable_log_fallback(tmp_path, caplog):
    # 1. Flooded log (>1 MB) + crash: tail is bounded and captures the final lines in WARNING log
    flood_child = _child(tmp_path, name="flood_model", log_tail_lines=5, log_tail_max_bytes=2048)
    try:
        res, _ = flood_child.call("flood_log", {"lines": 6000, "marker": "FINAL_FLOOD_LINE"})
        assert res["flooded"] is True
        with caplog.at_level(logging.WARNING):
            with pytest.raises(ChildDiedError) as exc_info:
                flood_child.call("crash", {"code": 9, "marker": "DEAD_AFTER_FLOOD"})
        assert "DEAD_AFTER_FLOOD" in exc_info.value.log_tail
        assert len(exc_info.value.log_tail) <= 2500
        assert any("died unexpectedly" in r.message and "DEAD_AFTER_FLOOD" in r.message
                   for r in caplog.records if r.levelno == logging.WARNING)
    finally:
        flood_child.shutdown()

    # 2. Unwritable log path (log_dir/model_child_unwritable.log is a directory): falls back to devnull
    unwritable_dir = tmp_path / "unwritable_logs"
    (unwritable_dir / "model_child_unwritable.log").mkdir(parents=True)
    fallback_child = ModelChild(
        ChildConfig(model_name="unwritable", handler="fake", log_dir=unwritable_dir, idle_timeout_s=0.0)
    )
    try:
        res, got = fallback_child.call("noisy", payload=b"still-ok")
        assert res == {"clean": True} and got == b"still-ok"
    finally:
        fallback_child.shutdown()


def test_kill_and_cancel_terminate_entire_process_tree_and_record_registry(tmp_path, _fresh_registry):
    child = _child(tmp_path, name="tree_model")
    try:
        spawned, _ = child.call("spawn_grandchild", {"seconds": 60.0})
        reg_pid = child.pid
        worker_pid = spawned["pid"]
        grand_pid = spawned["grandchild_pid"]
        assert psutil.pid_exists(worker_pid) and psutil.pid_exists(grand_pid)

        child.stop(stop_kind="ui_stop", force=True)
        _wait_until(
            lambda: (
                not psutil.pid_exists(reg_pid)
                and not psutil.pid_exists(worker_pid)
                and not psutil.pid_exists(grand_pid)
            ),
            timeout=5.0,
        )
        assert not child.is_running

        finished = [e for e in _fresh_registry.entries() if e.pid == reg_pid]
        assert len(finished) == 1
        assert finished[0].launcher == "model_child"
        assert finished[0].launcher_kind == "subsystem"
        assert finished[0].exit_reason == "stopped"
        assert finished[0].stop_kind == "ui_stop"

        # Cancel while running a long hang: wakes waiter with ChildCancelledError & records stop_kind='cancelled'
        child.call("ping")
        cancel_pid = child.pid
        errs = []

        def _blocked_hang():
            try:
                child.call("hang", {"seconds": 60.0}, timeout=30.0)
            except BaseException as exc:
                errs.append(exc)

        t = threading.Thread(target=_blocked_hang)
        t.start()
        _wait_until(lambda: child._active is not None)
        child.cancel()
        t.join(timeout=5.0)
        assert len(errs) == 1 and isinstance(errs[0], ChildCancelledError)
        cancel_rec = [e for e in _fresh_registry.entries() if e.pid == cancel_pid]
        assert cancel_rec and cancel_rec[-1].stop_kind == "cancelled"
    finally:
        child.shutdown()


def test_hang_times_out_kills_child_and_restarts_cleanly(tmp_path, _fresh_registry):
    child = _child(tmp_path, name="hang_model")
    try:
        worker_pid1 = child.call("ping")[0]["pid"]
        reg_pid1 = child.pid
        with pytest.raises(ChildTimeoutError):
            child.call("hang", {"seconds": 30.0}, timeout=0.15)
        _wait_until(lambda: not psutil.pid_exists(reg_pid1) and not psutil.pid_exists(worker_pid1), timeout=5.0)
        assert not child.is_running

        rec = [e for e in _fresh_registry.entries() if e.pid == reg_pid1]
        assert rec and rec[0].exit_reason == "timeout"

        pid2 = child.call("ping")[0]["pid"]
        assert pid2 != worker_pid1
    finally:
        child.shutdown()


def test_closed_pipe_exits_child_process_and_wakes_waiters(tmp_path):
    # 1. Direct child process exits cleanly (exit code 0) when stdin pipe is closed
    proc = subprocess.Popen(
        [sys.executable, "-m", "dpc_client_core.model_child.worker",
         "--handler", "fake", "--log-file", str(tmp_path / "eof.log")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        write_frame(proc.stdin, {"id": "1", "op": "ping", "params": {}})
        msg, _ = read_frame(proc.stdout)
        assert msg["ok"] and msg["result"]["pong"] is True
        proc.stdin.close()
        assert proc.wait(timeout=5.0) == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    # 2. Supervisor wakes waiting callers immediately on external process kill / closed stdout
    child = _child(tmp_path, name="eof_wake")
    try:
        errs = []

        def _waiter():
            try:
                child.call("hang", {"seconds": 30.0}, timeout=20.0)
            except BaseException as exc:
                errs.append(exc)

        t = threading.Thread(target=_waiter)
        t.start()
        _wait_until(lambda: child.is_running and child._active is not None)
        raw_proc = child._state.proc
        raw_proc.kill()
        t.join(timeout=5.0)
        assert len(errs) == 1 and isinstance(errs[0], ChildDiedError)
        # Subsequent call recovers with a new PID
        assert child.call("ping")[0]["pid"] != raw_proc.pid
    finally:
        child.shutdown()


def test_idle_exit_timer_and_immediate_card_yield(tmp_path, _fresh_registry):
    # 1. Manual/frozen clock controls check_idle accurately without timing sensitivity
    now = [100.0]
    child = _child(tmp_path, name="idle_clock", idle_timeout_s=30.0, clock=lambda: now[0])
    try:
        child.call("ping")
        pid1 = child.pid
        now[0] = 129.0
        assert child.check_idle() is False and child.is_running
        now[0] = 131.0
        assert child.check_idle() is True and not child.is_running
        rec1 = [e for e in _fresh_registry.entries() if e.pid == pid1]
        assert rec1 and rec1[0].stop_kind == "idle_unload"

        # 2. yield_if_idle exits immediately when idle (`swap`) and refuses when busy
        worker_pid1 = child.call("ping")[0]["pid"]
        pid2 = child.pid
        assert child.yield_if_idle() is True and not child.is_running
        rec2 = [e for e in _fresh_registry.entries() if e.pid == pid2]
        assert rec2 and rec2[-1].stop_kind == "swap"

        worker_pid2 = child.call("ping")[0]["pid"]
        assert worker_pid2 != worker_pid1

        busy_done = []
        t = threading.Thread(target=lambda: busy_done.append(child.call("sleep_and_echo", {"seconds": 0.25, "tag": "b"})))
        t.start()
        _wait_until(lambda: child._active is not None)
        assert child.yield_if_idle() is False
        t.join(timeout=5.0)
        assert busy_done[0][0]["tag"] == "b"
    finally:
        child.shutdown()


def test_real_idle_timer_stops_child_after_pause(tmp_path):
    child = _child(tmp_path, name="idle_real", idle_timeout_s=0.15, stop_grace_s=1.0)
    try:
        pid1 = child.call("ping")[0]["pid"]
        assert child.is_running
        _wait_until(lambda: not child.is_running, timeout=8.0)

        # Neighbor: a call arriving after the idle timer stopped the child spawns a fresh worker
        pid2 = child.call("ping")[0]["pid"]
        assert child.is_running and pid2 != pid1
    finally:
        child.shutdown()


def test_early_idle_timer_wakeup_rearms_and_stops_child(tmp_path):
    now = [100.0]
    child = _child(tmp_path, name="idle_rearm", idle_timeout_s=0.15, stop_grace_s=1.0, clock=lambda: now[0])
    try:
        pid1 = child.call("ping")[0]["pid"]
        assert child.is_running
        first_timer = child._idle_timer
        assert first_timer is not None

        # Stale timer callback must be ignored without stopping or replacing the current timer
        stale = threading.Timer(10.0, lambda: None)
        child._on_idle_timer(stale)
        assert child.is_running and child._idle_timer is first_timer

        # Simulated early OS timer wakeup (10 ms before idle_timeout_s) must re-arm
        now[0] = 100.14
        child._on_idle_timer(first_timer)
        assert child.is_running
        second_timer = child._idle_timer
        assert second_timer is not None and second_timer is not first_timer

        # Advancing past timeout triggers stop on next callback
        now[0] = 100.16
        child._on_idle_timer(second_timer)
        assert not child.is_running

        # Neighbor: subsequent call after idle unload starts a new worker
        pid2 = child.call("ping")[0]["pid"]
        assert child.is_running and pid2 != pid1
    finally:
        child.shutdown()


@pytest.mark.parametrize(
    "code,exc_cls",
    [
        ("model_not_cached", ChildNotCachedError),
        ("out_of_memory", ChildOomError),
        ("load_failed", ChildLoadError),
        ("missing_extra", ChildMissingExtraError),
        ("cancelled", ChildCancelledError),
        ("invalid_request", ChildInvalidRequestError),
    ],
)
def test_closed_error_classes_propagate_and_keep_worker_alive(tmp_path, code, exc_cls):
    child = _child(tmp_path, name=f"err_{code}")
    try:
        pid1 = child.call("ping")[0]["pid"]
        with pytest.raises(exc_cls) as exc_info:
            child.call("error", {"code": code, "message": f"boom:{code}"})
        assert exc_info.value.code == code
        assert child.call("ping")[0]["pid"] == pid1
    finally:
        child.shutdown()


def test_circuit_breaker_opens_on_three_deaths_in_ten_minutes_and_resets_after_cooldown(tmp_path, caplog):
    now = [1000.0]
    circuit_events = []
    child = _child(
        tmp_path,
        name="flaky_model",
        death_window_s=600.0,
        max_deaths=3,
        circuit_cooldown_s=600.0,
        clock=lambda: now[0],
        on_circuit_open=lambda *a: circuit_events.append(a),
    )
    try:
        # 1st and 2nd crash allow subsequent restart
        for idx in range(2):
            now[0] += 10.0
            with pytest.raises(ChildDiedError):
                child.call("crash", {"code": 2, "marker": f"CRASH_{idx}"})
            assert not child.circuit_open

        # 3rd crash within 10 minutes trips circuit breaker
        now[0] += 10.0
        with caplog.at_level(logging.WARNING):
            with pytest.raises(ChildDiedError):
                child.call("crash", {"code": 2, "marker": "CRASH_2"})
        assert child.circuit_open
        assert len(circuit_events) == 1
        assert circuit_events[0][0] == "flaky_model" and circuit_events[0][1] == 3
        assert any(
            "paused 600s after 3 deaths" in r.message
            for r in caplog.records
            if r.levelno == logging.WARNING
        )

        # Adjacent: calls during cooldown fail fast without spawning any process
        with pytest.raises(ChildCircuitOpenError) as exc_info:
            child.call("ping")
        assert exc_info.value.death_count == 3 and exc_info.value.retry_after_s > 0
        assert not child.is_running

        # Advancing frozen clock past 10-minute cooldown clears the breaker
        now[0] += 601.0
        assert not child.circuit_open
        assert child.call("ping")[0]["pong"] is True
    finally:
        child.shutdown()


def test_interactive_query_jumps_ahead_of_queued_bulk_work(tmp_path):
    child = _child(tmp_path, name="prio_model")
    try:
        child.call("ping")
        order = []
        done = []

        t_hold = threading.Thread(
            target=lambda: (
                child.call("sleep_and_echo", {"seconds": 0.25, "tag": "hold"}),
                done.append("hold"),
            )
        )
        t_hold.start()
        _wait_until(lambda: child._active is not None)

        def _run_tag(tag: str, prio: int):
            res, _ = child.call("sleep_and_echo", {"seconds": 0.02, "tag": tag}, priority=prio)
            order.append(res["tag"])

        t_bulk = threading.Thread(target=_run_tag, args=("bulk", 10))
        t_bulk.start()
        _wait_until(lambda: len(child._queue) == 1)

        t_query = threading.Thread(target=_run_tag, args=("query", 0))
        t_query.start()
        _wait_until(lambda: len(child._queue) == 2)

        for t in (t_hold, t_bulk, t_query):
            t.join(timeout=5.0)

        assert order == ["query", "bulk"]
    finally:
        child.shutdown()


def test_process_registry_records_and_samples_vram_for_model_child():
    assert "model_child" in SUBSYSTEMS
    assert "cancelled" in STOP_VALUES
    assert "model_child" not in ENGINES

    registry = ProcessRegistry(create_time=lambda _pid: 1000.0)
    registry.register(
        7_900_001,
        launcher="model_child",
        launcher_kind="subsystem",
        command="model_child:whisper",
    )
    sampler = ResourceSampler(
        registry,
        probe=lambda _pid, _start: "same",
        read_vram=lambda: {7_900_001: 512.0, 7_900_002: 256.0},
        read_tree=lambda _pid: TreeSample(
            1000.0,
            [
                ProcessSample(7_900_001, 1000.0, 64 * 1024 * 1024, None, 0.1, 0, 0),
                ProcessSample(7_900_002, 1000.0, 32 * 1024 * 1024, None, 0.1, 0, 0),
            ],
            None,
            None,
        ),
    )
    sampler.tick()
    [entry] = registry.open_entries()
    assert entry.peak_vram_mib == 768.0
    registry.end(7_900_001, 0)


def test_send_serialization_or_limit_failure_does_not_jam_child_or_reader(tmp_path):
    now = [100.0]
    child = _child(
        tmp_path,
        name="bad_send",
        idle_timeout_s=30.0,
        max_payload_bytes=64,
        clock=lambda: now[0],
    )
    try:
        pid1 = child.call("ping")[0]["pid"]

        # Unserializable params raise ProtocolError without occupying _active or killing child
        with pytest.raises(ProtocolError):
            child.call("echo", {"x": object()})
        assert child._active is None
        assert child.call("ping")[0]["pid"] == pid1

        # Adjacent: oversized payload raises ProtocolError without breaking subsequent requests
        with pytest.raises(ProtocolError):
            child.call("echo", {"ok": True}, payload=b"x" * 200)
        assert child._active is None
        assert child.call("ping")[0]["pid"] == pid1

        # Queued bad request dispatched by reader thread must not kill reader or next queued valid op
        hold_done = []
        bad_err = []
        after_done = []

        t_hold = threading.Thread(
            target=lambda: hold_done.append(child.call("sleep_and_echo", {"seconds": 0.2, "tag": "hold"}))
        )
        t_hold.start()
        _wait_until(lambda: child._active is not None)

        def _bad_queued():
            try:
                child.call("echo", {"bad": object()}, priority=5)
            except BaseException as exc:
                bad_err.append(exc)

        t_bad = threading.Thread(target=_bad_queued)
        t_bad.start()
        _wait_until(lambda: len(child._queue) == 1)

        t_ok = threading.Thread(
            target=lambda: after_done.append(child.call("echo", {"ok": True}, priority=10))
        )
        t_ok.start()

        for t in (t_hold, t_bad, t_ok):
            t.join(timeout=5.0)
        assert hold_done[0][0]["tag"] == "hold"
        assert len(bad_err) == 1 and isinstance(bad_err[0], ProtocolError)
        assert after_done[0][0]["echo"] == {"ok": True}
        assert child.call("ping")[0]["pid"] == pid1

        # Idle exit still fires after send errors
        now[0] += 31.0
        assert child.check_idle() is True and not child.is_running
    finally:
        child.shutdown()


def test_stop_if_idle_rechecks_under_lock_and_enqueue_during_stop_raises_closed_error(tmp_path):
    child = _child(tmp_path, name="stop_races")
    try:
        child.call("ping")
        errs = []
        t_hang = threading.Thread(
            target=lambda: errs.append(
                _capture_exc(lambda: child.call("hang", {"seconds": 2.0}, timeout=10.0))
            )
        )
        t_hang.start()
        _wait_until(lambda: child._active is not None)

        # Atomic idle recheck under lock refuses while active work exists
        assert child._stop_impl(stop_kind="idle_unload", only_if_idle=True) is False
        assert child._stop_impl(stop_kind="swap", only_if_idle=True) is False

        t_stop = threading.Thread(target=lambda: child.stop(stop_kind=None, backend_stop=True))
        t_stop.start()
        _wait_until(
            lambda: (
                child._state is not None
                and child._state.stopping
                and child._state.proc.stdin is not None
                and child._state.proc.stdin.closed
                and child._state.proc.poll() is None
            ),
            timeout=5.0,
        )
        # Enqueue during the stopping window must raise closed ChildDiedError, never ValueError
        with pytest.raises(ChildDiedError):
            child.call("ping", timeout=3.0)

        t_stop.join(timeout=10.0)
        t_hang.join(timeout=5.0)
        assert len(errs) == 1 and isinstance(errs[0], ChildDiedError)
    finally:
        child.shutdown()


def _capture_exc(fn):
    try:
        fn()
        return None
    except BaseException as exc:
        return exc


def test_old_generation_death_does_not_fail_replacement_request(tmp_path, monkeypatch):
    from dpc_client_core.model_child import supervisor as sup

    entered = threading.Event()
    orig_close = ModelChild._close_streams
    orig_tail = sup._read_log_tail

    def _slow_close(proc):
        entered.set()
        time.sleep(0.4)
        orig_close(proc)

    def _slow_tail(*args, **kwargs):
        time.sleep(0.25)
        return orig_tail(*args, **kwargs)

    monkeypatch.setattr(ModelChild, "_close_streams", staticmethod(_slow_close))
    monkeypatch.setattr(sup, "_read_log_tail", _slow_tail)

    child = _child(tmp_path, name="gen_race")
    try:
        assert child.call("ping")[0]["pong"] is True
        st1 = child._state
        st1.proc.kill()
        st1.proc.wait()
        assert entered.wait(2.0)

        res, _ = child.call("sleep_and_echo", {"seconds": 0.6, "tag": "raced"}, timeout=8.0)
        assert res["tag"] == "raced"
    finally:
        monkeypatch.setattr(ModelChild, "_close_streams", staticmethod(orig_close))
        monkeypatch.setattr(sup, "_read_log_tail", orig_tail)
        child.shutdown()


def test_registry_check_open_before_popen_and_kill_on_refusal(tmp_path, monkeypatch, _fresh_registry):
    # 1. Closed registry before spawn refuses without invoking Popen
    _fresh_registry.begin_shutdown()
    popen_calls = []
    orig_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append(a))
    refused_child = _child(tmp_path, name="refused_pre_spawn")
    with pytest.raises(ChildDiedError):
        refused_child.call("ping")
    assert popen_calls == []
    monkeypatch.setattr(subprocess, "Popen", orig_popen)

    # 2. If register() raises ProcessRegistryClosed after Popen, spawned child is killed cleanly
    reg2 = ProcessRegistry()
    procreg.set_registry(reg2)
    spawned_pids = []
    monkeypatch.setattr(reg2, "check_open", lambda *a, **kw: None)

    def _reject_register(pid, **kwargs):
        spawned_pids.append(pid)
        raise procreg.ProcessRegistryClosed("closing now")

    monkeypatch.setattr(reg2, "register", _reject_register)
    raced_child = _child(tmp_path, name="refused_post_spawn")
    with pytest.raises(ChildDiedError):
        raced_child.call("ping")
    assert len(spawned_pids) == 1
    _wait_until(lambda: not psutil.pid_exists(spawned_pids[0]), timeout=5.0)
    assert reg2.open_entries() == []

    # 3. Normal start stores Popen handle in registry._live
    reg3 = ProcessRegistry()
    procreg.set_registry(reg3)
    normal_child = _child(tmp_path, name="registered_handle")
    try:
        normal_child.call("ping")
        reg_pid = normal_child.pid
        assert reg_pid is not None
        assert reg3._live[reg_pid].handle is normal_child._state.proc
    finally:
        normal_child.shutdown()


def test_queued_timeout_cancels_request_before_dispatch(tmp_path):
    child = _child(tmp_path, name="queued_timeout")
    try:
        worker_pid = child.call("ping")[0]["pid"]
        hold_done = []
        t_hold = threading.Thread(
            target=lambda: hold_done.append(child.call("sleep_and_echo", {"seconds": 0.35, "tag": "ok"}))
        )
        t_hold.start()
        _wait_until(lambda: child._active is not None)

        with pytest.raises(ChildTimeoutError):
            child.call("crash", {"code": 9}, timeout=0.05)

        t_hold.join(timeout=5.0)
        assert hold_done[0][0]["tag"] == "ok"
        assert child.call("ping")[0]["pid"] == worker_pid
    finally:
        child.shutdown()


def test_corrupt_reply_kills_hung_child_process(tmp_path, monkeypatch):
    from dpc_client_core.model_child import supervisor as sup

    orig_read_frame = sup.read_frame
    orig_write_frame = sup.write_frame
    hang_sent = threading.Event()
    read_calls = 0

    def _wrapped_write(stream, msg, *args, **kwargs):
        res = orig_write_frame(stream, msg, *args, **kwargs)
        if msg.get("op") == "hang":
            hang_sent.set()
        return res

    def _wrapped_read(stream, *args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            return orig_read_frame(stream, *args, **kwargs)
        hang_sent.wait(5.0)
        raise ProtocolError("corrupt wire frame")

    monkeypatch.setattr(sup, "write_frame", _wrapped_write)
    monkeypatch.setattr(sup, "read_frame", _wrapped_read)

    child = _child(tmp_path, name="corrupt_reply")
    try:
        worker_pid1 = child.call("ping")[0]["pid"]
        with pytest.raises(ChildDiedError):
            child.call("hang", {"seconds": 60.0}, timeout=10.0)
        _wait_until(lambda: not psutil.pid_exists(worker_pid1), timeout=5.0)
        assert not child.is_running
    finally:
        monkeypatch.setattr(sup, "write_frame", orig_write_frame)
        monkeypatch.setattr(sup, "read_frame", orig_read_frame)
    try:
        worker_pid2 = child.call("ping")[0]["pid"]
        assert worker_pid2 != worker_pid1
    finally:
        child.shutdown()


def test_graceful_stop_kills_descendants_cross_platform(tmp_path):
    child = _child(tmp_path, name="graceful_tree")
    try:
        spawned, _ = child.call("spawn_grandchild", {"seconds": 60.0})
        reg_pid = child.pid
        worker_pid = spawned["pid"]
        grand_pid = spawned["grandchild_pid"]
        assert psutil.pid_exists(worker_pid) and psutil.pid_exists(grand_pid)

        child.stop(stop_kind="ui_stop", force=False)
        _wait_until(
            lambda: (
                not psutil.pid_exists(reg_pid)
                and not psutil.pid_exists(worker_pid)
                and not psutil.pid_exists(grand_pid)
            ),
            timeout=5.0,
        )
    finally:
        child.shutdown()


def test_kill_process_tree_platform_branches(monkeypatch):
    from dpc_client_core.model_child import supervisor as sup

    # 1. Windows branch with job present + fallback when job is None
    monkeypatch.setattr(sys, "platform", "win32")
    events = []

    class _FakeJob:
        def kill(self):
            events.append("job_kill")

        def close(self):
            events.append("job_close")

    exited_proc = SimpleNamespace(pid=4321, poll=lambda: 0, kill=lambda: events.append("proc_kill"))
    sup._kill_process_tree(exited_proc, _FakeJob())
    assert events == ["job_kill", "job_close"]

    events.clear()
    taskkill_cmds = []
    monkeypatch.setattr(
        sup.subprocess,
        "run",
        lambda cmd, **kw: taskkill_cmds.append(cmd),
    )
    live_proc = SimpleNamespace(pid=5432, poll=lambda: None, kill=lambda: events.append("proc_kill"))
    desc = SimpleNamespace(pid=5433, kill=lambda: events.append("desc_kill"))
    sup._kill_process_tree(live_proc, None, descendants=[desc])
    assert taskkill_cmds == [["taskkill", "/PID", "5432", "/T", "/F"]]
    assert "proc_kill" in events

    events.clear()
    sup._kill_process_tree(exited_proc, None, descendants=[desc])
    assert events == ["desc_kill"]

    # 2. POSIX branch calls os.killpg even after leader exited cleanly (unless pgid == own pgrp)
    monkeypatch.setattr(sys, "platform", "linux")
    killpg_calls = []
    posix_events = []
    monkeypatch.setattr(os, "getpgrp", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getpgid", lambda pid: 7777, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)), raising=False)
    sup._kill_process_tree(
        SimpleNamespace(pid=7777, poll=lambda: 0, kill=lambda: posix_events.append("proc_kill")),
        None,
        pgid=7777,
        descendants=[SimpleNamespace(pid=7778, kill=lambda: posix_events.append("desc_kill"))],
    )
    assert len(killpg_calls) == 1 and killpg_calls[0][0] == 7777
    assert posix_events == ["desc_kill"]

    killpg_calls.clear()
    sup._kill_process_tree(
        SimpleNamespace(pid=1000, poll=lambda: 0, kill=lambda: None),
        None,
        pgid=1000,
    )
    assert killpg_calls == []


def test_bad_cli_args_logged_before_pipe_clean(tmp_path):
    err_log = tmp_path / "argparse_err.log"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "dpc_client_core.model_child.worker",
            "--log-file",
            str(err_log),
            "--max-json-bytes",
            "notanint",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == b""
    assert err_log.is_file()
    assert "invalid int" in err_log.read_text(encoding="utf-8", errors="replace").lower()


def test_call_during_idle_stop_waits_and_restarts_child(tmp_path, monkeypatch):
    from dpc_client_core.model_child import supervisor as sup

    child = _child(tmp_path, name="n1_restart")
    orig_snap = sup._snapshot_descendants
    stop_paused = threading.Event()
    release_stop = threading.Event()
    gate_armed = [False]

    def _gated_snap(pid):
        if gate_armed[0]:
            stop_paused.set()
            assert release_stop.wait(5.0)
        return orig_snap(pid)

    monkeypatch.setattr(sup, "_snapshot_descendants", _gated_snap)
    try:
        pid1 = child.call("ping")[0]["pid"]
        state1 = child._state
        waiting_on_done = threading.Event()
        orig_wait = state1.done_event.wait

        def _spied_wait(timeout=None):
            waiting_on_done.set()
            return orig_wait(timeout=timeout)

        state1.done_event.wait = _spied_wait
        gate_armed[0] = True
        t_stop = threading.Thread(target=lambda: child.stop(stop_kind="idle_unload", force=False))
        t_stop.start()
        assert stop_paused.wait(5.0)

        call_out = []
        t_call = threading.Thread(
            target=lambda: call_out.append(child.call("ping", timeout=5.0))
        )
        t_call.start()
        assert waiting_on_done.wait(5.0)
        release_stop.set()

        t_stop.join(timeout=5.0)
        t_call.join(timeout=5.0)
        assert len(call_out) == 1
        assert call_out[0][0]["pong"] is True
        assert call_out[0][0]["pid"] != pid1
    finally:
        release_stop.set()
        monkeypatch.setattr(sup, "_snapshot_descendants", orig_snap)
        child.shutdown()


def test_stop_snapshots_descendants_outside_lock(tmp_path, monkeypatch):
    from dpc_client_core.model_child import supervisor as sup

    child = _child(tmp_path, name="n2_unlock")
    orig_snap = sup._snapshot_descendants
    lock_free_observed = []

    def _checking_snap(pid):
        res = []
        def _probe_lock():
            got = child._lock.acquire(timeout=1.0)
            res.append(got)
            if got:
                child._lock.release()
        t = threading.Thread(target=_probe_lock)
        t.start()
        t.join(timeout=2.0)
        lock_free_observed.append(res == [True])
        return orig_snap(pid)

    monkeypatch.setattr(sup, "_snapshot_descendants", _checking_snap)
    try:
        child.call("ping")
        child.stop(stop_kind="ui_stop", force=False)
        assert lock_free_observed == [True]
    finally:
        monkeypatch.setattr(sup, "_snapshot_descendants", orig_snap)
        child.shutdown()


def test_active_timeout_preserves_and_dispatches_queued_request_to_new_child(tmp_path):
    child = _child(tmp_path, name="n3_queue_preserve")
    try:
        pid1 = child.call("ping")[0]["pid"]
        hang_err = []
        queued_res = []

        t_hang = threading.Thread(
            target=lambda: hang_err.append(
                _capture_exc(lambda: child.call("hang", {"seconds": 60.0}, timeout=0.15))
            )
        )
        t_hang.start()
        _wait_until(lambda: child._active is not None)

        t_queued = threading.Thread(
            target=lambda: queued_res.append(
                child.call("echo", {"kept": True}, timeout=5.0)
            )
        )
        t_queued.start()
        _wait_until(lambda: len(child._queue) == 1)

        t_hang.join(timeout=5.0)
        t_queued.join(timeout=6.0)
        assert len(hang_err) == 1 and isinstance(hang_err[0], ChildTimeoutError)
        assert len(queued_res) == 1 and queued_res[0][0]["echo"] == {"kept": True}
        assert child.call("ping")[0]["pid"] != pid1
    finally:
        child.shutdown()


def test_child_config_requires_explicit_handler():
    with pytest.raises(TypeError):
        ChildConfig(model_name="missing_handler")  # type: ignore[call-arg]


def test_active_timeout_with_gap_call_rebinds_and_serves_queued_request(tmp_path, monkeypatch):
    timeout_in_gap = threading.Event()
    release_timeout = threading.Event()
    orig_close = ModelChild._close_streams
    child = _child(tmp_path, name="n3_gap")

    def _gated_close(proc):
        orig_close(proc)
        # Reader closes streams before clearing _state; timeout thread calls _close_streams after _state is None
        if child._state is None and not timeout_in_gap.is_set():
            timeout_in_gap.set()
            assert release_timeout.wait(5.0)

    monkeypatch.setattr(ModelChild, "_close_streams", staticmethod(_gated_close))
    try:
        pid1 = child.call("ping")[0]["pid"]
        hang_err = []
        queued_res = []

        t_hang = threading.Thread(
            target=lambda: hang_err.append(
                _capture_exc(lambda: child.call("hang", {"seconds": 60.0}, timeout=0.15))
            )
        )
        t_hang.start()
        _wait_until(lambda: child._active is not None)

        t_queued = threading.Thread(
            target=lambda: queued_res.append(
                child.call("echo", {"kept": "across_gap"}, timeout=5.0)
            )
        )
        t_queued.start()
        _wait_until(lambda: len(child._queue) == 1)

        assert timeout_in_gap.wait(5.0)
        gap_res = child.call("ping", timeout=5.0)
        assert gap_res[0]["pong"] is True and gap_res[0]["pid"] != pid1
        release_timeout.set()

        t_hang.join(timeout=5.0)
        t_queued.join(timeout=6.0)
        assert len(hang_err) == 1 and isinstance(hang_err[0], ChildTimeoutError)
        assert len(queued_res) == 1 and queued_res[0][0]["echo"] == {"kept": "across_gap"}
    finally:
        release_timeout.set()
        monkeypatch.setattr(ModelChild, "_close_streams", staticmethod(orig_close))
        child.shutdown()


def test_active_timeout_restart_oserror_fails_queue_with_closed_error(tmp_path, monkeypatch):
    child = _child(tmp_path, name="n3_restart_err")
    try:
        child.call("ping")
        hang_err = []
        queued_err = []

        t_hang = threading.Thread(
            target=lambda: hang_err.append(
                _capture_exc(lambda: child.call("hang", {"seconds": 60.0}, timeout=0.15))
            )
        )
        t_hang.start()
        _wait_until(lambda: child._active is not None)

        t_queued = threading.Thread(
            target=lambda: queued_err.append(
                _capture_exc(lambda: child.call("echo", {"x": 1}, timeout=5.0))
            )
        )
        t_queued.start()
        _wait_until(lambda: len(child._queue) == 1)

        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("spawn failed")),
        )
        t_hang.join(timeout=5.0)
        t_queued.join(timeout=2.0)
        assert len(hang_err) == 1 and isinstance(hang_err[0], ChildTimeoutError)
        assert len(queued_err) == 1 and isinstance(queued_err[0], ChildDiedError)
        assert "spawn failed" in str(queued_err[0])
    finally:
        child.shutdown()


def test_acall_per_request_cancel_leaves_siblings_intact_and_kills_sole_active(tmp_path, _fresh_registry):
    async def _run():
        child = _child(tmp_path, name="acall_cancel", stop_grace_s=0.5)
        try:
            pid1 = (await child.acall("ping"))[0]["pid"]

            # 1. Cancel a queued call while active call runs -> active completes on same child
            active_task = asyncio.create_task(
                child.acall("sleep_and_echo", {"seconds": 0.4, "tag": "active"}, timeout=5.0)
            )
            await asyncio.to_thread(_wait_until, lambda: child._active is not None)
            queued_task = asyncio.create_task(
                child.acall("echo", {"tag": "queued"}, timeout=5.0)
            )
            await asyncio.to_thread(_wait_until, lambda: len(child._queue) == 1)

            queued_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued_task
            res_active, _ = await active_task
            assert res_active["tag"] == "active"
            assert child.is_running
            assert (await child.acall("ping"))[0]["pid"] == pid1

            # 2. Cancel the active call while a sibling is queued -> sibling still completes
            active2 = asyncio.create_task(
                child.acall("sleep_and_echo", {"seconds": 0.4, "tag": "active2"}, timeout=5.0)
            )
            await asyncio.to_thread(_wait_until, lambda: child._active is not None)
            queued2 = asyncio.create_task(
                child.acall("echo", {"tag": "sibling"}, timeout=5.0)
            )
            await asyncio.to_thread(_wait_until, lambda: len(child._queue) == 1)

            active2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active2
            res_sibling, _ = await queued2
            assert res_sibling["echo"] == {"tag": "sibling"}
            assert (await child.acall("ping"))[0]["pid"] == pid1

            # 3. Cancel sole active call with empty queue -> child tree killed with stop_kind='cancelled'
            sup_pid = child.pid
            sole = asyncio.create_task(child.acall("hang", {"seconds": 30.0}, timeout=10.0))
            await asyncio.to_thread(_wait_until, lambda: child._active is not None)
            sole.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sole
            assert not child.is_running
            rec = [e for e in _fresh_registry.entries() if e.pid == sup_pid]
            assert rec and rec[-1].stop_kind == "cancelled"
        finally:
            await asyncio.to_thread(child.shutdown)

    asyncio.run(_run())
