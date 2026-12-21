"""Pre-start checks of host physical RAM, Windows free commit, and primed CPU cores."""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core import gateway, p2p_coordinator, resource_snapshot
from dpc_client_core.managers import engine_prestart
from dpc_client_core.managers.llama_server_supervisor import (
    InsufficientHostResourcesError,
    LlamaServerSupervisor,
    bind_local_engine_settings,
)
from dpc_client_core.managers.strata_supervisor import StrataSupervisor
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import yue2
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.settings import Settings
from tests._acestep_helpers import free_env, install_fake_engine, make_engine
from tests._yue2_helpers import install_fake_yue2, make_yue2, yue2_env


def _win_mem(ram_free=8192, ram_total=32768, commit_free=16384, commit_total=65536):
    return {
        "avail_phys_mib": ram_free,
        "total_phys_mib": ram_total,
        "avail_page_file_mib": commit_free,
        "total_page_file_mib": commit_total,
        "source": "GlobalMemoryStatusEx",
    }


def _posix_mem(ram_free=8192, ram_total=32768):
    return {
        "avail_phys_mib": ram_free,
        "total_phys_mib": ram_total,
        "avail_page_file_mib": None,
        "total_page_file_mib": None,
        "source": "psutil",
    }


def _cpu_ok(free=4, busy=4, total=8, pct=35.0, win=0.2):
    return {
        "ok": True,
        "cores_free": free,
        "cores_busy": busy,
        "cores_total": total,
        "cpu_percent": pct,
        "window_s": win,
    }


class _SeqPsutil:
    """Fake psutil returning queued percpu readings across prime and measure calls."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def cpu_percent(self, interval=None, percpu=False):
        self.calls.append((interval, percpu))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.mark.asyncio
async def test_primed_cpu_window_discards_stale_prestart_spike(monkeypatch):
    monkeypatch.setattr(resource_snapshot, "_cpu_primed", False)
    monkeypatch.setattr(resource_snapshot, "_last_cpu_sample_at", None)
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    # First call primes away an earlier 99% spike; only the post-window reading counts.
    ps = _SeqPsutil([
        [99.0] * 8,
        [10.0, 10.0, 75.0, 5.0, 20.0, 15.0, 10.0, 0.0],
    ])
    cpu = await engine_prestart.sample_primed_cpu_cores(
        window_s=0.25, sleep=fake_sleep, psutil_module=ps
    )
    assert sleep_calls == [0.25]
    assert ps.calls == [(None, True), (None, True)]
    assert cpu["ok"] is True
    assert cpu["cores_total"] == 8
    assert cpu["cores_busy"] == 1
    assert cpu["cores_free"] == 7
    assert cpu["cpu_percent"] == 18.1
    assert resource_snapshot._cpu_primed is True
    assert resource_snapshot._last_cpu_sample_at is not None

    thresholds = engine_prestart.PrestartThresholds(2048, 4096, 1)
    res = engine_prestart.evaluate_prestart_resources(
        "strata[test]", _win_mem(), cpu, thresholds
    )
    assert res.allowed is True
    assert "cores=7/8_free(busy=1,cpu=18.1%,window=primed(" in res.log_line


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_readings",
    [
        [RuntimeError("psutil broken")],
        [[]],
        [[10.0, 20.0], RuntimeError("second read failed")],
        [[10.0, 20.0], [float("nan"), 10.0]],
        [[10.0, 20.0], []],
    ],
)
async def test_failed_per_core_read_logs_cores_question_and_allows_when_memory_passes(
    monkeypatch, caplog, bad_readings
):
    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    ps = _SeqPsutil(bad_readings)
    sleep = AsyncMock()
    cpu = await engine_prestart.sample_primed_cpu_cores(
        window_s=0.1, sleep=sleep, psutil_module=ps
    )
    assert cpu["ok"] is False
    assert cpu["cores_free"] is None

    async def fake_sampler():
        return cpu

    with caplog.at_level(logging.INFO, logger=engine_prestart.logger.name):
        res = await engine_prestart.check_engine_prestart_resources(
            "llama-server[test]",
            thresholds=engine_prestart.PrestartThresholds(2048, 4096, 2),
            mem_reader=lambda: _win_mem(ram_free=4096, commit_free=8192),
            cpu_sampler=fake_sampler,
        )
    assert res is not None
    assert res.allowed is True
    assert " cores=? " in f" {res.log_line} "
    assert any(" cores=? " in f" {rec.getMessage()} " for rec in caplog.records)


def test_ram_and_commit_and_cpu_thresholds_and_neighbors():
    t = engine_prestart.PrestartThresholds(2048, 4096, 2)

    # Just below vs equal for physical RAM
    low_ram = engine_prestart.evaluate_prestart_resources(
        "strata[a]", _win_mem(ram_free=2047, commit_free=8192), _cpu_ok(free=4), t
    )
    assert not low_ram.allowed
    assert "free physical RAM 2047 of 32768 MiB < minimum 2048 MiB" in low_ram.reasons
    assert (
        engine_prestart.evaluate_prestart_resources(
            "strata[a]", _win_mem(ram_free=2048, commit_free=8192), _cpu_ok(free=4), t
        ).allowed
        is True
    )

    # Linux/macOS (commit=None) passes when RAM & CPU pass
    assert (
        engine_prestart.evaluate_prestart_resources(
            "strata[a]", _posix_mem(ram_free=2048), _cpu_ok(free=2), t
        ).allowed
        is True
    )

    # Windows free commit: just below vs equal
    low_commit = engine_prestart.evaluate_prestart_resources(
        "strata[a]", _win_mem(ram_free=8192, commit_free=4095), _cpu_ok(free=4), t
    )
    assert not low_commit.allowed
    assert (
        "Windows free commit 4095 of 65536 MiB < minimum 4096 MiB"
        in low_commit.reasons
    )
    assert (
        engine_prestart.evaluate_prestart_resources(
            "strata[a]", _win_mem(ram_free=8192, commit_free=4096), _cpu_ok(free=4), t
        ).allowed
        is True
    )

    # Free CPU cores: just below vs equal
    low_cpu = engine_prestart.evaluate_prestart_resources(
        "strata[a]", _win_mem(), _cpu_ok(free=1, busy=7, total=8, pct=88.0), t
    )
    assert not low_cpu.allowed
    assert any("free CPU cores 1/8" in r and "< minimum 2" in r for r in low_cpu.reasons)
    assert (
        engine_prestart.evaluate_prestart_resources(
            "strata[a]", _win_mem(), _cpu_ok(free=2, busy=6, total=8, pct=75.0), t
        ).allowed
        is True
    )

    # Multiple failures at once are all reported; 0 disables all three gates
    multi = engine_prestart.evaluate_prestart_resources(
        "strata[a]",
        _win_mem(ram_free=512, commit_free=1024),
        _cpu_ok(free=0, busy=8, total=8, pct=99.0),
        t,
    )
    assert len(multi.reasons) == 3
    disabled = engine_prestart.PrestartThresholds(0, 0, 0)
    assert (
        engine_prestart.evaluate_prestart_resources(
            "strata[a]",
            _win_mem(ram_free=512, commit_free=1024),
            _cpu_ok(free=0, busy=8, total=8, pct=99.0),
            disabled,
        ).allowed
        is True
    )


def test_settings_defaults_custom_zero_and_invalid_values(tmp_path):
    cfg = tmp_path / "config.ini"
    s = Settings(tmp_path)
    assert s.get_local_engine_min_free_ram_mib() == 2048
    assert s.get_local_engine_min_free_commit_mib() == 4096
    assert s.get_local_engine_min_free_cpu_cores() == 1

    bind_local_engine_settings(s)
    th = engine_prestart.current_thresholds()
    assert th == engine_prestart.PrestartThresholds(2048, 4096, 1)

    text = cfg.read_text(encoding="utf-8")
    text = text.replace("min_free_ram_mib = 2048", "min_free_ram_mib = 0")
    text = text.replace("min_free_commit_mib = 4096", "min_free_commit_mib = 8192")
    text = text.replace("min_free_cpu_cores = 1", "min_free_cpu_cores = -3")
    cfg.write_text(text, encoding="utf-8")
    s.reload()
    th2 = engine_prestart.current_thresholds()
    assert th2.min_free_ram_mib == 0
    assert th2.min_free_commit_mib == 8192
    assert th2.min_free_cpu_cores == 1  # negative falls back to default


def test_llama_server_start_refuses_after_free_card_before_spawn_without_rollback(
    monkeypatch, caplog
):
    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)

    sup = LlamaServerSupervisor("test-llama", {"model": "m", "gguf_path": "m.gguf"})
    call_order = []

    monkeypatch.setattr(
        "dpc_client_core.managers.llama_server_supervisor.resolve_binary",
        lambda cfg: Path("llama-server"),
    )
    monkeypatch.setattr(sup, "_clear_unfinished_start", AsyncMock())
    monkeypatch.setattr(sup, "_await_predecessor", AsyncMock())

    async def fake_free(req):
        call_order.append("free_the_card")

    def fake_claim():
        call_order.append("claim_card")

    launch_mock = AsyncMock(return_value={"started": True})
    monkeypatch.setattr(sup, "_free_the_card", fake_free)
    monkeypatch.setattr(sup, "_claim_card", fake_claim)
    monkeypatch.setattr(sup, "_launch_auto_kv", launch_mock)
    monkeypatch.setattr(sup, "_launch_pin", lambda launch, fb: launch())
    monkeypatch.setattr(sup, "_launch_unless_left_alone", lambda coro: coro)
    monkeypatch.setattr(
        "dpc_client_core.managers.llama_server_supervisor._free_port", lambda: 18080
    )

    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=500, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=4)),
    )

    with pytest.raises(InsufficientHostResourcesError) as exc_info:
        asyncio.run(sup._start_if_needed(None))

    assert call_order == ["free_the_card"]
    assert launch_mock.await_count == 0
    assert sup._rollback_due(exc_info.value) is False
    assert "previously loaded engine was already unloaded" not in str(exc_info.value)

    # Neighbor: failed CPU core reading logs cores=? and proceeds when RAM/commit pass.
    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=8000, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=engine_prestart._cpu_read_failed()),
    )
    with caplog.at_level(logging.INFO, logger=engine_prestart.logger.name):
        res = asyncio.run(sup._start_if_needed(None))
    assert res == {"started": True}
    assert call_order == ["free_the_card", "free_the_card", "claim_card"]
    assert any(" cores=? " in f" {rec.getMessage()} " for rec in caplog.records)


def test_strata_start_refuses_without_latching_failure_and_recovers(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    sup = StrataSupervisor(
        "test-strata", {"model": "strata", "strata_install_dir": str(tmp_path)}
    )
    order = []
    monkeypatch.setattr(sup, "install_is_the_pin", lambda: False)
    monkeypatch.setattr(sup, "_clear_unfinished_start", AsyncMock())
    monkeypatch.setattr(sup, "_await_predecessor", AsyncMock())
    monkeypatch.setattr(
        sup, "_free_the_card", AsyncMock(side_effect=lambda *_: order.append("free"))
    )
    monkeypatch.setattr(sup, "_claim_card", lambda: order.append("claim"))
    monkeypatch.setattr(sup, "python_path", lambda: tmp_path / "python.exe")
    monkeypatch.setattr(sup, "server_script", lambda: tmp_path / "server.py")
    (tmp_path / "python.exe").write_text("", encoding="utf-8")
    (tmp_path / "server.py").write_text("", encoding="utf-8")
    launch_mock = AsyncMock(return_value={"strata": True})
    monkeypatch.setattr(sup, "_launch", launch_mock)
    monkeypatch.setattr(sup, "_launch_pin", lambda launch, fb: launch())
    monkeypatch.setattr(sup, "_launch_unless_left_alone", lambda coro: coro)
    monkeypatch.setattr(
        "dpc_client_core.managers.strata_supervisor._free_port", lambda: 18081
    )

    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=8000, commit_free=2000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=4)),
    )

    with pytest.raises(InsufficientHostResourcesError, match="Windows free commit") as strata_exc:
        asyncio.run(sup._start_if_needed(None))

    assert "previously loaded engine was already unloaded" not in str(strata_exc.value)
    assert order == ["free"]
    assert launch_mock.await_count == 0
    assert sup.failure is None

    # Recover memory -> next start succeeds cleanly.
    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=8000, commit_free=10000),
    )
    res = asyncio.run(sup._start_if_needed(None))
    assert res == {"strata": True}
    assert order == ["free", "free", "claim"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["acestep", "yue2"])
async def test_music_engines_refuse_low_resources_without_spawn_and_release_card(
    monkeypatch, tmp_path, kind
):
    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    home = tmp_path / "dpc"
    if kind == "acestep":
        free_env(monkeypatch)
        install_fake_engine(home)
        eng = make_engine(home)
    else:
        yue2_env(monkeypatch)
        install_fake_yue2(home)
        eng = make_yue2(home)

    spawn_mock = AsyncMock()
    monkeypatch.setattr(eng, "_spawn", spawn_mock)
    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=8000, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=0, busy=8, total=8, pct=95.0)),
    )

    with pytest.raises(MusicEngineError) as exc_info:
        await eng.start()

    assert exc_info.value.code == "insufficient_resources"
    assert "free CPU cores 0/8" in exc_info.value.message
    assert "previously loaded engine was already unloaded" not in exc_info.value.message
    assert spawn_mock.await_count == 0
    assert eng.card_lease.granted is False
    assert eng.status().state == "stopped"


def test_doors_map_insufficient_host_resources_to_dedicated_code(caplog):
    err = InsufficientHostResourcesError(
        "Cannot start strata[strata-local]: Windows free commit 1234 of 65536 MiB < minimum 4096 MiB. "
        "Lower `[local_engines]` min_free_commit_mib."
    )
    assert p2p_coordinator._insufficient_host_resources_cause(err) is err
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = err
    assert p2p_coordinator._insufficient_host_resources_cause(wrapped) is err

    gw = object.__new__(gateway.Gateway)
    sup = SimpleNamespace(ensure_running=AsyncMock(side_effect=err))
    prov = SimpleNamespace(supervisor=sup)
    with caplog.at_level(logging.WARNING, logger=gateway.logger.name):
        with pytest.raises(gateway.GatewayError) as exc_info:
            asyncio.run(gw._wait_for_the_card("strata-local", prov))
    assert exc_info.value.status == 503
    assert exc_info.value.code == "insufficient_host_resources"
    for secret in ("1234", "65536", "4096", "[local_engines]", "min_free_commit_mib"):
        assert secret not in str(exc_info.value)
    assert "enough free resources" in str(exc_info.value)
    assert any("1234" in rec.getMessage() for rec in caplog.records)

    # `_call` unwraps `InsufficientHostResourcesError` from provider wrappers too.
    gw._core = SimpleNamespace(
        llm_manager=SimpleNamespace(query=AsyncMock(side_effect=wrapped)),
    )
    with pytest.raises(gateway.GatewayError) as call_exc:
        asyncio.run(
            gw._call(
                "strata-local",
                "owner",
                SimpleNamespace(),
                "hi",
                "caller",
                None,
            )
        )
    assert call_exc.value.status == 503
    assert call_exc.value.code == "insufficient_host_resources"
    for secret in ("1234", "65536", "4096", "[local_engines]", "min_free_commit_mib"):
        assert secret not in str(call_exc.value)


@pytest.mark.asyncio
async def test_concurrent_primed_cpu_windows_are_serialized_and_public_api_used():
    import inspect
    from dpc_client_core.providers.llamacpp_server_provider import LlamaServerProvider

    src = inspect.getsource(engine_prestart)
    for priv in ("_CPU_LOCK", "_cpu_primed", "_last_cpu_sample_at"):
        assert priv not in src

    err = InsufficientHostResourcesError("low host commit")
    assert LlamaServerProvider._is_retryable(err) is False

    timeline = []
    ps = _SeqPsutil([[10.0, 10.0], [20.0, 60.0], [10.0, 10.0], [15.0, 25.0]])

    async def tracked_sleep(sec):
        timeline.append(("sleep_start", sec))
        await asyncio.sleep(0)
        timeline.append(("sleep_end", sec))

    r1, r2 = await asyncio.gather(
        resource_snapshot.sample_primed_cpu_cores(window_s=0.2, sleep=tracked_sleep, psutil_module=ps),
        resource_snapshot.sample_primed_cpu_cores(window_s=0.2, sleep=tracked_sleep, psutil_module=ps),
    )
    assert timeline == [
        ("sleep_start", 0.2),
        ("sleep_end", 0.2),
        ("sleep_start", 0.2),
        ("sleep_end", 0.2),
    ]
    assert r1["cores_free"] == 1 and r2["cores_free"] == 2


def test_post_eviction_order_and_machine_threshold_message(monkeypatch):
    from dpc_client_core.managers import llama_server_supervisor as lss

    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    sup = LlamaServerSupervisor("test-llama", {"model": "m", "gguf_path": "m.gguf"})
    monkeypatch.setattr(
        "dpc_client_core.managers.llama_server_supervisor.resolve_binary",
        lambda cfg: Path("llama-server"),
    )
    monkeypatch.setattr(sup, "_clear_unfinished_start", AsyncMock())
    monkeypatch.setattr(sup, "_await_predecessor", AsyncMock())
    monkeypatch.setattr(sup, "_claim_card", lambda: None)
    monkeypatch.setattr(sup, "_launch_auto_kv", AsyncMock(return_value={"started": True}))
    monkeypatch.setattr(sup, "_launch_pin", lambda launch, fb: launch())
    monkeypatch.setattr(sup, "_launch_unless_left_alone", lambda coro: coro)
    monkeypatch.setattr(
        "dpc_client_core.managers.llama_server_supervisor._free_port", lambda: 18080
    )

    lss._CARD_CLAIMS["other-alias"] = "llama-server"

    async def fake_free_evicting(req):
        lss._CARD_CLAIMS.pop("other-alias", None)
        return True

    monkeypatch.setattr(sup, "_free_the_card", fake_free_evicting)
    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=512, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=4)),
    )

    with pytest.raises(InsufficientHostResourcesError) as exc_info:
        asyncio.run(sup._start_if_needed(None))
    msg = str(exc_info.value)
    assert "host-machine threshold setting" in msg
    assert "previously loaded engine was already unloaded" in msg
    assert "other-alias" not in lss._CARD_CLAIMS


@pytest.mark.asyncio
async def test_yue2_swap_notes_previous_unloaded_on_prestart_refusal(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    monkeypatch.setitem(yue2.BACKBONE_FILES, "alt", ("alt.gguf",))
    monkeypatch.setattr(js, "YUE2_CPP_BACKBONES", ("stock", "alt"))
    home = tmp_path / "dpc"
    yue2_env(monkeypatch)
    install_fake_yue2(home, backbones=("stock", "alt"))
    eng = make_yue2(home)
    eng.card_lease._granted = True
    eng._proc = SimpleNamespace(pid=4321, returncode=None)
    eng._state = "running"
    eng._backbone = "stock"

    stop_calls = []

    async def fake_stop(why="stop", *, keep_the_card=False):
        stop_calls.append((why, keep_the_card))
        eng._proc = None
        eng._state = "stopped"
        return True

    monkeypatch.setattr(eng, "stop", fake_stop)
    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=512, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=4)),
    )

    with pytest.raises(MusicEngineError) as exc_info:
        await eng.start(backbone="alt")
    assert stop_calls == [("swap", True)]
    assert exc_info.value.code == "insufficient_resources"
    assert "previously loaded engine was already unloaded" in exc_info.value.message


@pytest.mark.asyncio
async def test_p2p_coordinator_sanitizes_host_resource_refusal_and_logs_details(caplog):
    from tests.test_p2p_coordinator import make_coordinator

    coord, svc = make_coordinator()
    svc.firewall.can_request_inference.return_value = True
    svc.llm_manager.providers = {"local_qwen": SimpleNamespace(config={"type": "llamacpp_server"})}
    detailed = InsufficientHostResourcesError(
        "Cannot start llama-server[local_qwen]: Windows free commit 1234 of 65536 MiB < minimum 4096 MiB. "
        "Lower `[local_engines]` min_free_commit_mib (host-machine threshold setting)."
    )
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = detailed
    svc.llm_manager.query = AsyncMock(side_effect=wrapped)

    with caplog.at_level(logging.WARNING, logger=p2p_coordinator.logger.name):
        await coord.handle_inference_request("peer-1", "req-host-1", "ping")

    payload = svc.p2p_manager.send_message_to_peer.call_args[0][1]["payload"]
    assert payload["status"] == "error"
    assert payload["code"] == "insufficient_host_resources"
    peer_text = payload["error"]
    assert "enough free host resources" in peer_text
    assert "retrying will not resolve it" in peer_text
    for secret in ("1234", "65536", "4096", "[local_engines]", "min_free_commit_mib"):
        assert secret not in peer_text
    assert any("1234" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_primed_cpu_window_handles_intervening_resource_snapshot(monkeypatch):
    # First interruption mid-sleep triggers one clean retry so the second window is uncorrupted.
    ps_calls = []

    class _FakePsutil:
        def cpu_percent(self, interval=None, percpu=True):
            ps_calls.append(len(ps_calls))
            return [20.0, 80.0]

    clock = {"now": 100.0}
    monkeypatch.setattr(resource_snapshot.time, "monotonic", lambda: clock["now"])

    sleeps = {"count": 0}

    async def sleep_interrupted_once(sec):
        sleeps["count"] += 1
        clock["now"] += sec * 0.5
        if sleeps["count"] == 1:
            # Simulates a background [RESOURCE] snapshot resetting psutil's baseline mid-sleep.
            import sys
            monkeypatch.setitem(sys.modules, "psutil", _FakePsutil())
            resource_snapshot._read_cpu_cores()
        clock["now"] += sec * 0.5

    res_retry = await resource_snapshot.sample_primed_cpu_cores(
        window_s=0.2, sleep=sleep_interrupted_once, psutil_module=_FakePsutil()
    )
    assert res_retry["ok"] is True
    assert sleeps["count"] == 2
    assert res_retry["window_s"] == 0.2

    # Repeated interruption in both sleeps reports the actual shortened span since the [RESOURCE] read.
    sleeps2 = {"count": 0}

    async def sleep_always_interrupted(sec):
        sleeps2["count"] += 1
        clock["now"] += 0.17
        import sys
        monkeypatch.setitem(sys.modules, "psutil", _FakePsutil())
        resource_snapshot._read_cpu_cores()
        clock["now"] += 0.03

    res_short = await resource_snapshot.sample_primed_cpu_cores(
        window_s=0.2, sleep=sleep_always_interrupted, psutil_module=_FakePsutil()
    )
    assert res_short["ok"] is True
    assert sleeps2["count"] == 2
    assert res_short["window_s"] == 0.03


@pytest.mark.asyncio
async def test_free_the_card_ignores_foreign_swap_or_claim_drop(monkeypatch):
    from dpc_client_core.managers import llama_server_supervisor as lss

    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    sup = LlamaServerSupervisor("test-llama", {"model": "m", "gguf_path": "m.gguf"})
    monkeypatch.setattr(
        "dpc_client_core.managers.llama_server_supervisor.resolve_binary",
        lambda cfg: Path("llama-server"),
    )
    monkeypatch.setattr(sup, "_clear_unfinished_start", AsyncMock())
    monkeypatch.setattr(sup, "_await_predecessor", AsyncMock())
    monkeypatch.setattr(sup, "_claim_card", lambda: None)
    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=512, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=4)),
    )

    # Foreign swap mutates global _LAST_SWAP & _CARD_CLAIMS without this start's _free_the_card unloading anything.
    saved_claims = dict(lss._CARD_CLAIMS)
    saved_swap = lss._LAST_SWAP
    try:
        lss._CARD_CLAIMS.clear()
        foreign = LlamaServerSupervisor("foreign", {"model": "f", "gguf_path": "f.gguf"})
        lss._CARD_CLAIMS[foreign] = "running"

        async def foreign_free(req):
            lss._CARD_CLAIMS.pop(foreign, None)
            lss._LAST_SWAP = {"from": "foreign", "to": "other"}
            return False

        monkeypatch.setattr(sup, "_free_the_card", foreign_free)
        with pytest.raises(InsufficientHostResourcesError) as exc_info:
            await sup._start_if_needed(None)
        assert "previously loaded engine was already unloaded" not in str(exc_info.value)

        # Now verify real `_free_the_card`: stops a blocking holder -> returns True; no holder -> False.
        blocker = LlamaServerSupervisor("other", {"model": "o", "gguf_path": "o.gguf"})
        monkeypatch.setattr(blocker, "_busy_for_the_card", lambda *a, **kw: False)
        monkeypatch.setattr(blocker, "_begin_swap_drain", lambda _new: None)
        req = SimpleNamespace(
            check_still_in_line=lambda: None,
            way_back=False,
            for_leases=False,
            borrows_from=None,
            for_a_peer=False,
            may_stop_its_own_stand_on=lambda _a: False,
            gives_up_its_stand=lambda: None,
            says_it_waits=lambda: None,
            give_up_at=float("inf"),
            came_late=False,
            place=SimpleNamespace(arrival=1),
            hold=SimpleNamespace(live=True),
        )
        monkeypatch.setattr(lss, "swap_policy", lambda: (True, 10.0))
        monkeypatch.setattr(sup, "_earlier_lease_waiter", lambda _r: None)

        # Case A: no holder on card -> False.
        monkeypatch.setattr(sup, "_blocking_holder", lambda: None)
        assert await LlamaServerSupervisor._free_the_card(sup, req) is False

        # Case B: stops an idle supervisor holder -> True.
        holders = [(blocker, "running"), None]
        monkeypatch.setattr(sup, "_blocking_holder", lambda: holders.pop(0) if holders else None)
        monkeypatch.setattr(sup, "_wait_for_the_stop", AsyncMock(return_value=None))
        assert await LlamaServerSupervisor._free_the_card(sup, req) is True
    finally:
        lss._CARD_CLAIMS.clear()
        lss._CARD_CLAIMS.update(saved_claims)
        lss._LAST_SWAP = saved_swap


@pytest.mark.asyncio
async def test_music_card_lease_yield_and_exclusive_note_previous_unloaded(monkeypatch, tmp_path):
    from dpc_client_core.managers.card_lease import CardLease, _CARD_LEASES
    from dpc_client_core.music.engines import MusicEngines

    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    home = tmp_path / "dpc"
    free_env(monkeypatch)
    install_fake_engine(home)
    eng = make_engine(home)

    monkeypatch.setattr(
        engine_prestart,
        "read_free_commit_or_physical",
        lambda: _win_mem(ram_free=512, commit_free=10000),
    )
    monkeypatch.setattr(
        engine_prestart,
        "sample_primed_cpu_cores",
        AsyncMock(return_value=_cpu_ok(free=4)),
    )

    # 1. Idle lease holder yields ("let_go") during `_card_for_a_start(yields_idle=True)`.
    async def yield_ok(_why):
        return "let_go"

    idle_lease = CardLease(
        "whisper:test-idle", kind="whisper", engine="whisper", display="Whisper test",
        vram_mib=1024, yield_cost="cheap", on_yield=yield_ok,
    )
    idle_lease._grant("warm")
    try:
        unloaded = await eng._card_for_a_start("start by hand", yields_idle=True)
        assert unloaded is True
        with pytest.raises(MusicEngineError) as exc_info:
            await eng.start()
        assert exc_info.value.code == "insufficient_resources"
        assert "previously loaded engine was already unloaded" in exc_info.value.message
    finally:
        eng._let_go_of_the_card("test cleanup")
        idle_lease.release("test cleanup")
        _CARD_LEASES.pop("whisper:test-idle", None)

    # 2. Free card -> start() refusal does NOT say an engine was unloaded.
    unloaded_free = await eng._card_for_a_start("start by hand", yields_idle=True)
    assert unloaded_free is False
    try:
        with pytest.raises(MusicEngineError) as exc_info2:
            await eng.start()
        assert exc_info2.value.code == "insufficient_resources"
        assert "previously loaded engine was already unloaded" not in exc_info2.value.message
    finally:
        eng._let_go_of_the_card("test cleanup")

    # 3. `engines.exclusive()` stops an idle sibling music engine -> start() notes unloaded.
    yue2_env(monkeypatch)
    install_fake_yue2(home, backbones=("stock",))
    sibling = make_yue2(home)
    sibling._proc = SimpleNamespace(pid=999, returncode=None)
    sibling._state = "running"

    async def sibling_stop(why="swap", **_kw):
        sibling._proc = None
        sibling._state = "stopped"
        return True

    monkeypatch.setattr(sibling, "stop", sibling_stop)
    pool = MusicEngines({"acestep": eng, "yue2": sibling})
    await eng._card_for_a_start()
    try:
        async with pool.exclusive("acestep", wait=False):
            with pytest.raises(MusicEngineError) as exc_info3:
                await eng.start()
            assert exc_info3.value.code == "insufficient_resources"
            assert "previously loaded engine was already unloaded" in exc_info3.value.message
    finally:
        eng._let_go_of_the_card("test cleanup")


@pytest.mark.asyncio
async def test_card_lease_release_immediately_grants_waiting_contender(monkeypatch):
    from dpc_client_core.managers import card_lease as cl

    monkeypatch.setattr(cl, "_LEASE_POLL_S", 10.0)
    monkeypatch.setattr(cl._sup, "_OWNER_LOOP", asyncio.get_running_loop())

    async def refuse_yield(_why):
        return "refused"

    lease_a = cl.CardLease(
        "whisper:holder-a", kind="whisper", engine="whisper", display="Holder A",
        vram_mib=1024, yield_cost="cheap", on_yield=refuse_yield,
    )
    lease_b = cl.CardLease(
        "music:contender-b", kind="music", engine="acestep.cpp", display="Contender B",
        vram_mib=1024, yield_cost="engine", on_yield=refuse_yield,
    )
    lease_a._grant("busy")
    lease_a.mark_starting()
    try:
        acquire_task = asyncio.create_task(lease_b.acquire("contend", wait_s=3.0))
        # Let contender enter `_LEASE_LINE` and block on its event (10s poll).
        for _ in range(20):
            if lease_b._waiters():
                break
            await asyncio.sleep(0)
        assert lease_b._waiters()

        lease_a.release("holder done")
        # Must settle and wake immediately instead of waiting for `_LEASE_POLL_S` (10s).
        await asyncio.wait_for(acquire_task, timeout=0.5)
        assert lease_b.granted is True
    finally:
        lease_b.release("test cleanup")
        lease_a.release("test cleanup")
        cl._CARD_LEASES.pop("whisper:holder-a", None)
        cl._CARD_LEASES.pop("music:contender-b", None)


@pytest.mark.asyncio
async def test_music_early_return_clears_previous_unloaded_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_prestart, "_BYPASS_FOR_TESTS", False)
    home = tmp_path / "dpc"
    free_env(monkeypatch)
    install_fake_engine(home)
    eng = make_engine(home)

    eng.card_lease._granted = True
    eng.card_lease._grant_unloaded_holder = True
    eng._note_previous_unloaded()
    monkeypatch.setattr(eng, "_running_as_wanted", lambda: True)
    try:
        await eng._start_child()
        assert eng._previous_unloaded_for_start is False
        assert eng.card_lease._grant_unloaded_holder is False

        monkeypatch.setattr(eng, "_running_as_wanted", lambda: False)
        monkeypatch.setattr(
            engine_prestart,
            "read_free_commit_or_physical",
            lambda: _win_mem(ram_free=512, commit_free=10000),
        )
        monkeypatch.setattr(
            engine_prestart,
            "sample_primed_cpu_cores",
            AsyncMock(return_value=_cpu_ok(free=4)),
        )
        with pytest.raises(MusicEngineError) as exc_info:
            await eng._start_child()
        assert "previously loaded engine was already unloaded" not in exc_info.value.message
    finally:
        eng._let_go_of_the_card("test cleanup")
