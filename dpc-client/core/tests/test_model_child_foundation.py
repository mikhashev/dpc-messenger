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
    kwargs = {"model_name": name, "log_dir": tmp_path / "logs", "idle_timeout_s": 0.0}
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
    fallback_child = ModelChild(ChildConfig(model_name="unwritable", log_dir=unwritable_dir, idle_timeout_s=0.0))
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
        time.sleep(0.1)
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
        _wait_until(lambda: child.is_running)
        time.sleep(0.08)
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
    child = _child(tmp_path, name="idle_real", idle_timeout_s=0.15)
    try:
        child.call("ping")
        assert child.is_running
        _wait_until(lambda: not child.is_running, timeout=3.0)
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


def test_circuit_breaker_opens_on_three_deaths_in_ten_minutes_and_resets_after_cooldown(tmp_path):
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
        with pytest.raises(ChildDiedError):
            child.call("crash", {"code": 2, "marker": "CRASH_2"})
        assert child.circuit_open
        assert len(circuit_events) == 1
        assert circuit_events[0][0] == "flaky_model" and circuit_events[0][1] == 3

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
