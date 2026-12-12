"""ADR-057 D1, slice S1: DPC starts this node's ComfyUI itself and stops it when idle.

- `[comfyui] install_dir`, `python` and `extra_args` are seeded empty, read, saved from the form and
  refused when wrong (`extra_args` never carries `--listen` or `--port`, which DPC passes itself).
- With both empty, or a non-loopback `api_url`, the supervisor does nothing.
- The first ComfyUI call starts it without waiting; a second call does not start a second one; the
  child is the registry subsystem `comfyui_server` and runs `<python> <install_dir>/main.py
  --listen 127.0.0.1 --port <port of api_url> <extra_args>`.
- Idle stops it: after `idle_unload_s` with no job of DPC's left and ComfyUI's `/queue` empty; the
  next call starts it again. A job left or a queue not empty keeps it.
- An adopted ComfyUI (answering, not DPC's, not an agent command's) is used and never stopped; one
  an agent command runs is stopped through the registry (`stopped`/`swap`) and replaced.
- The card coordinator holds a job "ComfyUI is starting" outside the card until it answers, and
  fails it with the reason when the start fails; its idle unload stops DPC's own ComfyUI instead
  of `POST /free`.
- The tools answer "ComfyUI is starting" where they said "cannot connect" before.
- The Agent map's Kill goes through the supervisor; the orphan sweep of the next start kills a
  `comfyui_server` an earlier run left.

The ComfyUI here is `_fake_comfyui_main.py` copied in as `main.py`: a real child process with no
GPU and no model. Waits are bounded by `until`/`wait_for`, and every "stays running" check keeps
at least 0.5 s over the 0.4 s idle it is set against (CLAUDE.md test rules).
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import psutil
import pytest

from dpc_client_core import process_registry
from dpc_client_core.dpc_agent.loop import is_a_refusal_result
from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.managers import comfyui_card as comfyui_card_mod
from dpc_client_core.managers import comfyui_server_supervisor as sup_mod
from dpc_client_core.managers.comfyui_card import new_comfyui_job, set_comfyui_api_url_source, set_comfyui_idle_unload_source
from dpc_client_core.managers.comfyui_server_supervisor import (
    STARTING_REASON,
    ComfyUIServerSupervisor,
    ServerReadiness,
    build_command,
    find_agent_comfyui,
    read_server_config,
    reset_comfyui_server_supervisor_for_tests,
    runs_main_py,
    set_comfyui_server_source,
)
from dpc_client_core.music.engine_base import free_port
from dpc_client_core.settings import Settings, _SEEDED_KEYS, split_comfyui_extra_args
from tests._card_lease_helpers import until
from tests.test_a_live_process_on_the_agent_map_is_killed_through_its_owner import (
    _ended_by_an_owner,
    _kill,
    _register,
    _Service,
)
from tests.test_comfyui_card_queue_and_swap import (  # noqa: F401  (autouse fixture)
    SIMPLE_WORKFLOW,
    FakeComfyServer,
    _install_coordinator,
    _isolated_card_env,
    _make_ctx,
    _mark_done_on_prompt,
)

FAKE_MAIN = Path(__file__).with_name("_fake_comfyui_main.py")
SLEEP = "import time; time.sleep(60)"


@pytest.fixture(autouse=True)
def _fresh():
    process_registry.reset_registry()
    reset_comfyui_server_supervisor_for_tests(None)
    set_comfyui_server_source(None)
    set_comfyui_api_url_source(None)
    yield
    reset_comfyui_server_supervisor_for_tests(None)
    set_comfyui_server_source(None)
    set_comfyui_api_url_source(None)
    process_registry.reset_registry()


@pytest.fixture
def sleepers():
    """Dummy processes this test spawns; each tree is killed at the end whatever happened."""
    made: List[subprocess.Popen] = []

    def make(*args: str) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-c", *args], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        made.append(proc)
        return proc

    yield make
    for proc in made:
        try:
            for child in psutil.Process(proc.pid).children(recursive=True):
                child.kill()
            psutil.Process(proc.pid).kill()
        except psutil.Error:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


def _install(tmp_path: Path, name: str = "ComfyUI") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    shutil.copy(FAKE_MAIN, folder / "main.py")
    return folder


def _values(folder: Path, port: int, **over: Any) -> Dict[str, Any]:
    values = {"install_dir": str(folder), "python": sys.executable, "extra_args": "--preview-method auto",
              "api_url": f"http://127.0.0.1:{port}", "idle_unload_s": 300.0, "queue_poll_s": 5.0}
    values.update(over)
    return values


def _entries(launcher: str = "comfyui_server") -> list:
    return [e for e in process_registry.get_registry().entries() if e.launcher == launcher]


# -- the settings -------------------------------------------------------------------------------


def test_the_three_keys_are_seeded_empty_saved_and_a_wrong_one_writes_nothing(tmp_path, monkeypatch):
    for key in ("INSTALL_DIR", "PYTHON", "EXTRA_ARGS"):
        monkeypatch.delenv(f"DPC_COMFYUI_{key}", raising=False)
    assert [_SEEDED_KEYS[("comfyui", k)][0] for k in ("install_dir", "python", "extra_args")] == ["", "", ""]
    home = tmp_path / "home"
    s = Settings(home)
    got = s.get_comfyui_settings()
    assert (got["install_dir"], got["python"], got["extra_args"]) == ("", "", "")
    text = (home / "config.ini").read_text(encoding="utf-8")
    assert "install_dir =" in text and "python =" in text and "extra_args =" in text

    folder = _install(tmp_path)
    s.set_comfyui_settings(install_dir=str(folder), python=sys.executable, extra_args="--lowvram")
    again = Settings(home).get_comfyui_settings()
    assert (again["install_dir"], again["python"], again["extra_args"]) == (str(folder), sys.executable, "--lowvram")

    # Each wrong value is refused and the good one beside it is not written either.
    empty = tmp_path / "empty"
    empty.mkdir()
    for bad in ({"install_dir": str(empty)}, {"python": str(empty / "python.exe")},
                {"extra_args": "--port 9000"}, {"extra_args": "--listen=0.0.0.0"}, {"extra_args": "--po 9"},
                {"extra_args": "--front-end-root \"open"}):
        with pytest.raises(ValueError):
            s.set_comfyui_settings(queue_poll_s=9, **bad)
    kept = Settings(home).get_comfyui_settings()
    assert kept["queue_poll_s"] == 5.0 and kept["extra_args"] == "--lowvram"
    # Neighbours: empty clears a key, and the environment wins while set.
    s.set_comfyui_settings(extra_args="")
    assert Settings(home).get_comfyui_extra_args() == ""
    monkeypatch.setenv("DPC_COMFYUI_INSTALL_DIR", str(empty))
    assert Settings(home).get_comfyui_install_dir() == str(empty)


def test_extra_args_split_like_a_command_line_and_refuse_what_dpc_passes():
    assert split_comfyui_extra_args("") == []
    assert split_comfyui_extra_args('--output-directory "D:\\My Out" --lowvram') == [
        "--output-directory", "D:\\My Out", "--lowvram"]
    assert split_comfyui_extra_args("--preview-size 512 --portable") == ["--preview-size", "512", "--portable"]
    for bad in ("--port 8188", "--port=8188", "--listen", "--listen=127.0.0.1", "--lis 0.0.0.0", "--po 1"):
        with pytest.raises(ValueError, match="DPC passes"):
            split_comfyui_extra_args(bad)


@pytest.mark.asyncio
async def test_the_config_commands_carry_the_three_keys(tmp_path, monkeypatch):
    from dpc_client_core.feature_settings_service import FeatureSettingsService
    from dpc_client_core.service import CoreService

    for key in ("INSTALL_DIR", "PYTHON", "EXTRA_ARGS", "API_URL"):
        monkeypatch.delenv(f"DPC_COMFYUI_{key}", raising=False)
    events: List[Any] = []

    class _Api:
        async def broadcast_event(self, name: str, payload: Dict[str, Any]) -> None:
            events.append((name, payload))

    host = SimpleNamespace(feature_settings_service=FeatureSettingsService(Settings(tmp_path / "home"), _Api()))
    folder = _install(tmp_path)
    out = await CoreService.save_comfyui_config(
        host, config={"install_dir": str(folder), "python": sys.executable, "extra_args": "--cpu"})
    assert out["status"] == "success", out
    assert (out["install_dir"], out["python"], out["extra_args"]) == (str(folder), sys.executable, "--cpu")
    assert events[-1][1]["install_dir"] == str(folder)
    refused = await CoreService.save_comfyui_config(host, config={"extra_args": "--port 1"})
    assert refused["status"] == "error" and "--port" in refused["message"]
    assert (await CoreService.get_comfyui_config(host))["extra_args"] == "--cpu"


def test_what_is_supervised_and_the_command(tmp_path):
    folder = _install(tmp_path)
    assert read_server_config({"api_url": "http://127.0.0.1:8188"}) == (None, None)
    for url in ("http://192.0.2.7:8188", "https://127.0.0.1:8188", "http://203.0.113.5:8188"):
        assert read_server_config(_values(folder, 8188, api_url=url)) == (None, None), url
    config, problem = read_server_config(_values(folder, 8190, api_url="http://localhost:8190/"))
    assert problem is None and config.port == 8190
    assert build_command(config) == [sys.executable, str(folder / "main.py"), "--listen", "127.0.0.1",
                                     "--port", "8190", "--preview-method", "auto"]
    for over, said in (({"python": ""}, "python is empty"), ({"install_dir": ""}, "install_dir is empty"),
                       ({"install_dir": str(tmp_path)}, "holds no main.py"),
                       ({"extra_args": "--port 1"}, "--port")):
        config, problem = read_server_config(_values(folder, 8188, **over))
        assert config is None and said in problem, (over, problem)


# -- a real child: start on demand, one child, idle stop, restart ----------------------------------


@pytest.mark.asyncio
async def test_a_tool_call_starts_dpcs_comfyui_once_and_the_backends_stop_ends_it(tmp_path, monkeypatch):
    folder, port = _install(tmp_path), free_port()
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_COMFYUI_ARGV", str(argv_file))
    monkeypatch.setenv("FAKE_COMFYUI_BOOT_DELAY_S", str(sup_mod.TOOL_LOOK_S + 3))
    url = f"http://127.0.0.1:{port}"
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port), dpc_home=tmp_path / "home")
    try:
        began = time.monotonic()
        assert (await sup.ensure(url)).state == "starting", "a tool does not wait for the start"
        assert time.monotonic() - began < sup_mod.TOOL_LOOK_S + 1.0
        assert (await sup.ensure(url)).state == "starting", "a second call joins the start"
        ready = await asyncio.wait_for(sup.ensure(url, wait=True), 60)
        assert ready.state == "running", ready
        assert sup.runs_at(url) and sup.runs_at(url + "/")
        live = [e for e in _entries() if e.is_open]
        assert len(live) == 1 and live[0].launcher_kind == "subsystem" and live[0].pid == sup.pid
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        assert argv[argv.index("--listen") + 1] == "127.0.0.1" and argv[argv.index("--port") + 1] == str(port)
        assert argv[-2:] == ["--preview-method", "auto"]
        assert (await sup.ensure(url, wait=True)).state == "running"
        assert len([e for e in _entries() if e.is_open]) == 1, "never a second child"
        # Another address is not the one DPC supervises: nothing is started for it.
        assert (await sup.ensure(f"http://127.0.0.1:{port + 1}")).state == "not_supervised"
        assert (sup.log_path.parent.name, sup.log_path.name) == ("logs", "comfyui-server.log")
    finally:
        await sup.shutdown()
    last = _entries()[-1]
    assert not last.is_open and (last.exit_reason, last.stop_kind) == ("stopped", "ui_stop")
    assert not sup.alive()


@pytest.mark.asyncio
async def test_idle_stops_it_only_with_no_job_left_and_an_empty_queue_and_the_next_call_starts_it(
    tmp_path, monkeypatch
):
    folder, port = _install(tmp_path), free_port()
    queue_file = tmp_path / "queue.json"
    monkeypatch.setenv("FAKE_COMFYUI_QUEUE", str(queue_file))
    # Each child keeps answering 1 s after it is told to stop, as a real ComfyUI winding down does.
    monkeypatch.setenv("FAKE_COMFYUI_STOP_DELAY_S", "1.0")
    url = f"http://127.0.0.1:{port}"
    jobs_left = [True]
    told: List[tuple] = []
    monkeypatch.setattr(comfyui_card_mod, "_coordinator", SimpleNamespace(
        has_jobs_left=lambda: jobs_left[0], server_stopped=lambda url, why: told.append((url, why))))
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port, idle_unload_s=0.4),
                                  dpc_home=tmp_path / "home")
    try:
        assert (await asyncio.wait_for(sup.ensure(url, wait=True), 60)).state == "running"
        first_pid = sup.pid
        await asyncio.sleep(1.0)
        assert sup._running_ours(), "a job of DPC's is left (a batch's next item): not stopped, not stopping"

        jobs_left[0] = False
        queue_file.write_text(json.dumps({"queue_running": [[0, "outside", {}, {}, []]], "queue_pending": []}),
                              encoding="utf-8")
        await asyncio.sleep(1.0)
        assert sup._running_ours(), "ComfyUI's own /queue is not empty: not stopped, not stopping"

        queue_file.write_text(json.dumps({"queue_running": [], "queue_pending": []}), encoding="utf-8")
        await until(lambda: told, 15)
        assert told == [(url, "idle_unload")], "the coordinator is told why, so it lets external:comfyui-local go"
        stopped = [e for e in _entries() if e.pid == first_pid][-1]
        assert not sup.alive() and (stopped.exit_reason, stopped.stop_kind) == ("stopped", "idle_unload")

        assert (await sup.ensure(url)).state in ("starting", "running"), "the next call starts it again"
        assert (await asyncio.wait_for(sup.ensure(url, wait=True), 60)).state == "running"
        second_pid = sup.pid
        assert second_pid != first_pid

        # A job that arrives while a stop is under way waits for the exit, then starts a new one:
        # never two children racing for the port.
        stopping = asyncio.ensure_future(sup.stop("idle_unload"))
        await until(lambda: sup._stopping, 5)
        ready = await asyncio.wait_for(sup.ensure(url, wait=True), 60)
        await stopping
        assert ready.state == "running" and sup.pid is not None and sup.pid not in (first_pid, second_pid)
        second = [e for e in _entries() if e.pid == second_pid][-1]
        third = [e for e in _entries() if e.pid == sup.pid][-1]
        assert not second.is_open and second.ended_at <= third.started_at
        assert len([e for e in _entries() if e.is_open]) == 1
    finally:
        await sup.shutdown()
        monkeypatch.setattr(comfyui_card_mod, "_coordinator", None)


@pytest.mark.asyncio
async def test_a_start_that_fails_is_reported_with_its_log_and_a_broken_install_spawns_nothing(
    tmp_path, monkeypatch
):
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("FAKE_COMFYUI_MODE", "exit_at_start")
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port), dpc_home=tmp_path / "home")
    ready = await asyncio.wait_for(sup.ensure(url, wait=True), 60)
    assert ready.state == "failed" and "exited with 3" in ready.message, ready
    assert not sup.alive() and all(not e.is_open for e in _entries()) and _entries()

    broken = ComfyUIServerSupervisor(settings_source=lambda: _values(tmp_path, port), dpc_home=tmp_path / "home")
    before = len(_entries())
    ready = await broken.ensure(url)
    assert ready.state == "failed" and "holds no main.py" in ready.message
    assert len(_entries()) == before, "nothing was spawned"


# -- adopt, and an agent command's ComfyUI -----------------------------------------------------------


def _answering_client(state: Dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        state["probes"] = state.get("probes", 0) + 1
        if not state["answers"]:
            raise httpx.ConnectError("refused", request=request)
        if request.url.path.endswith("/queue") and "queue" in state:
            queue = state["queue"]
            return httpx.Response(500, text="no") if queue is None else httpx.Response(200, json=queue)
        return httpx.Response(200, json={"system": {}, "queue_running": [], "queue_pending": []})

    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


@pytest.mark.asyncio
async def test_a_comfyui_dpc_did_not_start_is_adopted_and_never_stopped(tmp_path):
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    started: List[Any] = []
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port, idle_unload_s=0.05),
                                  client_factory=_answering_client({"answers": True}),
                                  find_agent_comfyui_fn=lambda config, **_: [])

    async def no_start(config):
        started.append(config)
        return ServerReadiness("running")

    sup._start_child = no_start
    assert (await sup.ensure(url)).state == "adopted", "a tool's look sees it adopted"
    assert (await sup.ensure(url, wait=True)).state == "adopted"
    assert started == [] and not sup.runs_at(url), "its idle stays POST /free"
    assert await sup.stop("ui_stop") is False and await sup.stop_when_idle() is False


@pytest.mark.asyncio
async def test_an_adopted_comfyui_that_answers_slowly_is_not_failed_and_not_walked_again(tmp_path):
    # Finding 7: once adopted, a port still bound is that ComfyUI busy rendering; no process walk.
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    state: Dict[str, Any] = {"answers": True}
    walks: List[int] = []
    started: List[int] = []

    def find(config, **_):
        walks.append(1)
        return []

    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port),
                                  client_factory=_answering_client(state), find_agent_comfyui_fn=find)

    async def start(config):
        started.append(config.port)
        return ServerReadiness("running")

    sup._start_child = start
    import socket

    holder = socket.socket()
    holder.bind(("127.0.0.1", port))
    holder.listen()
    try:
        assert (await sup.ensure(url, wait=True)).state == "adopted" and walks == [1]
        state["answers"] = False  # busy: its HTTP does not answer in time, its port stays bound
        for _ in range(3):
            assert (await sup.ensure(url, wait=True)).state == "adopted"
        assert walks == [1] and started == []
    finally:
        holder.close()
    # Neighbour: the port is free and nothing answers: that ComfyUI is gone, DPC starts its own.
    assert (await sup.ensure(url, wait=True)).state == "running"
    assert walks == [1, 1] and started == [port]


@pytest.mark.asyncio
async def test_a_half_written_install_starts_nothing_and_uses_what_answers(tmp_path):
    # Finding 2: install_dir set and python empty (or gone) is not a reason to fail every job.
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    state: Dict[str, Any] = {"answers": True}
    for half in ({"python": ""}, {"python": str(tmp_path / "gone" / "python.exe")}):
        sup = ComfyUIServerSupervisor(settings_source=lambda half=half: _values(folder, port, **half),
                                      client_factory=_answering_client(state))
        state["answers"] = True
        ready = await sup.ensure(url, wait=True)
        assert ready.state == "adopted" and "python" in ready.message, ready
        assert not _entries(), "nothing was started"
        state["answers"] = False
        ready = await sup.ensure(url)
        assert ready.state == "failed" and "DPC cannot start ComfyUI" in ready.message


def test_the_folder_and_its_python_are_saved_together_or_not_at_all(tmp_path, monkeypatch):
    for key in ("INSTALL_DIR", "PYTHON"):
        monkeypatch.delenv(f"DPC_COMFYUI_{key}", raising=False)
    s = Settings(tmp_path / "home")
    folder = _install(tmp_path)
    for half in ({"install_dir": str(folder)}, {"python": sys.executable},
                 {"install_dir": str(folder), "python": "  "}):
        with pytest.raises(ValueError, match="go together"):
            s.set_comfyui_settings(**half)
    assert (s.get_comfyui_install_dir(), s.get_comfyui_python()) == ("", "")
    s.set_comfyui_settings(install_dir=str(folder), python=sys.executable)
    with pytest.raises(ValueError, match="go together"):
        s.set_comfyui_settings(python="")  # emptying one of a pair
    s.set_comfyui_settings(install_dir="", python="")  # neighbour: both emptied together
    assert (s.get_comfyui_install_dir(), s.get_comfyui_python()) == ("", "")


@pytest.mark.asyncio
async def test_a_comfyui_an_agent_command_runs_is_stopped_through_the_registry_and_replaced(tmp_path):
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    state: Dict[str, Any] = {"answers": True}
    agents = [SimpleNamespace(pid=4242, start_time=1.0,
                              entry=SimpleNamespace(pid=4241, agent_id="forge", command="start /b python main.py"))]
    swapped: List[Any] = []
    started: List[Any] = []

    def swap_out(found):
        swapped.append(found)
        state["answers"] = False
        return True, "pid 4242 and its 0 descendant(s) were killed"

    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port),
                                  client_factory=_answering_client(state),
                                  find_agent_comfyui_fn=lambda config, **_: agents, swap_out_fn=swap_out)

    async def start(config):
        started.append(config.port)
        return ServerReadiness("running")

    sup._start_child = start
    assert (await sup.ensure(url, wait=True)).state == "running"
    assert swapped == agents and started == [port]

    # Neighbour: one that cannot be stopped leaves the job a reason, and DPC starts nothing.
    started.clear()
    state["answers"] = True
    sup._swap_out = lambda found: (False, "access denied")
    ready = await sup.ensure(url, wait=True)
    assert ready.state == "failed" and "access denied" in ready.message and started == []


def _found_within(config, want: int, bound_s: float = 20.0) -> list:
    deadline = time.monotonic() + bound_s
    found: list = []
    while time.monotonic() < deadline:
        found = find_agent_comfyui(config)
        if len(found) >= want:
            return found
        time.sleep(0.1)
    return found


def test_an_agent_commands_comfyui_is_found_by_its_main_py_its_port_and_its_command(tmp_path, sleepers):
    folder, other = _install(tmp_path), _install(tmp_path, "Other")
    port = free_port()
    config, _ = read_server_config(_values(folder, port))
    assert runs_main_py(["python", str(folder / "main.py")], None, config.main_py)
    assert runs_main_py(["python", "main.py", "--cpu"], str(folder), config.main_py)
    assert not runs_main_py(["python", str(other / "main.py")], None, config.main_py)
    assert not runs_main_py(["python", "main.py"], str(other), config.main_py)
    assert sup_mod.port_of_argv(["python", "main.py", "--port", "9001"]) == 9001
    assert sup_mod.port_of_argv(["python", "main.py", "--port=9002"]) == 9002
    assert sup_mod.port_of_argv(["python", "main.py"]) == sup_mod.COMFYUI_DEFAULT_PORT

    main = str(folder / "main.py")
    direct = sleepers(SLEEP, main, "--port", str(port))
    spawner = sleepers(
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {SLEEP!r}, {main!r}, '--port', {str(port)!r}]); time.sleep(60)")
    other_port = sleepers(SLEEP, main, "--port", str(port + 1))
    elsewhere = sleepers(SLEEP, str(other / "main.py"), "--port", str(port))
    ours = sleepers(SLEEP, main, "--port", str(port))
    e_direct = _register(direct, "run_shell", "tool", agent_id="forge", turn_id="t1")
    e_spawner = _register(spawner, "run_shell", "tool", agent_id="forge", turn_id="t2")
    _register(other_port, "run_shell", "tool", agent_id="forge", turn_id="t3")
    _register(elsewhere, "run_shell", "tool", agent_id="forge", turn_id="t4")
    _register(ours, "comfyui_server")
    found = _found_within(config, 2)
    assert {f.entry.pid for f in found} == {e_direct.pid, e_spawner.pid}, \
        "the grandchild's command too; not another port, another folder, or DPC's own"
    assert all(f.start_time is not None for f in found)


@pytest.mark.asyncio
async def test_what_holds_the_port_decides_and_a_persons_comfyui_there_is_adopted(tmp_path, sleepers):
    # Finding 5: an agent's ComfyUI of this install is replaced only when it is the one on the port.
    folder, port = _install(tmp_path), free_port()
    config, _ = read_server_config(_values(folder, port))
    main = str(folder / "main.py")
    agent = sleepers(SLEEP, main, "--port", str(port))  # an agent's, which never got the port
    _register(agent, "run_shell", "tool", agent_id="forge", turn_id="t1")
    person = subprocess.Popen([sys.executable, main, "--listen", "127.0.0.1", "--port", str(port)],
                              cwd=str(folder), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        await until(lambda: sup_mod.listener_pid(port) is not None, 30)
        if sup_mod.listener_pid(port) is None:
            pytest.skip("this OS does not name the listener of a port")
        assert find_agent_comfyui(config) == [], "the person's ComfyUI holds the port: nothing to replace"
        # Neighbour: the same listener, started by an agent's command, is the one replaced.
        entry = _register(person, "run_shell", "tool", agent_id="forge", turn_id="t2")
        found = find_agent_comfyui(config)
        assert [f.entry.pid for f in found] == [entry.pid] and found[0].pid == person.pid
    finally:
        person.kill()
        person.wait(timeout=10)
        for child in psutil.Process().children(recursive=True):
            if child.pid != agent.pid:
                try:
                    if any("main.py" in str(a) for a in child.cmdline()) and str(port) in child.cmdline():
                        child.kill()
                except psutil.Error:
                    pass


def test_the_registry_kills_only_the_comfyui_of_a_command_and_never_a_subsystem(tmp_path, sleepers):
    # Finding 6: `start /b python main.py && python train.py` keeps train.py.
    main = str(tmp_path / "ComfyUI" / "main.py")
    root = sleepers(
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {SLEEP!r}, {main!r}]); "
        f"subprocess.Popen([sys.executable, '-c', {SLEEP!r}, 'train.py']); time.sleep(60)")
    entry = _register(root, "run_shell", "tool", agent_id="forge", turn_id="t1")
    registry = process_registry.get_registry()

    def kids():
        out = {}
        for child in psutil.Process(root.pid).children(recursive=True):
            try:
                argv = child.cmdline()
            except psutil.Error:
                continue
            for word in (main, "train.py"):
                if word in argv[1:] and word not in out:
                    out[word] = child  # the topmost of each (a venv launcher above its interpreter)
        return out

    deadline = time.monotonic() + 20
    while len(kids()) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    comfy, train = kids()[main], kids()["train.py"]

    after, reason, _ = registry.swap_out_command(entry.pid, entry.started_at, target_pid=comfy.pid,
                                                 target_start_time=comfy.create_time() + 30)
    assert after is None and reason == "other_process" and comfy.is_running(), "a pid seen as another is left"

    after, verdict, _ = registry.swap_out_command(entry.pid, entry.started_at, target_pid=comfy.pid,
                                                  target_start_time=comfy.create_time())
    assert after is not None and after.is_open, "the command goes on"
    assert not comfy.is_running() or comfy.status() == psutil.STATUS_ZOMBIE
    assert train.is_running() and root.poll() is None, "train.py and the command are left alone"

    # Neighbour: the command's root is the ComfyUI: the entry ends stopped/swap.
    lone = sleepers(SLEEP, main)
    lone_entry = _register(lone, "run_shell", "tool", agent_id="forge", turn_id="t2")
    after, _, _ = registry.swap_out_command(lone_entry.pid, lone_entry.started_at, target_pid=lone.pid,
                                            target_start_time=psutil.Process(lone.pid).create_time())
    assert lone.wait(timeout=10) is not None
    assert after is not None and not after.is_open and (after.exit_reason, after.stop_kind) == ("stopped", "swap")

    engine = sleepers(SLEEP)
    sub = _register(engine, "comfyui_server")
    after, reason, _ = registry.swap_out_command(sub.pid, sub.started_at, target_pid=engine.pid,
                                                 target_start_time=psutil.Process(engine.pid).create_time())
    assert after is None and reason == "not_a_command" and engine.poll() is None


# -- one start, one stop -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_start_task_whoever_asks_and_the_backends_stop_cancels_it(tmp_path):
    # Finding 3: a tool and the coordinator asking at once join one start; shutdown ends it.
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port))
    starts: List[int] = []
    release = asyncio.Event()

    async def slow_start():
        starts.append(1)
        await release.wait()
        return ServerReadiness("failed", "test")

    sup._start = slow_start
    waiting = asyncio.ensure_future(sup.ensure(url, wait=True))
    assert (await sup.ensure(url)).state == "starting"
    assert (await sup.ensure(url)).state == "starting"
    assert starts == [1], "one start task"
    release.set()
    assert (await waiting).state == "failed"
    # Neighbour: after that start ended, the next call begins a new one.
    release.clear()
    assert (await sup.ensure(url)).state == "starting" and starts == [1, 1]
    began = time.monotonic()
    await asyncio.wait_for(sup.shutdown(), 5)
    assert time.monotonic() - began < 2.0 and sup._start_task.done(), "the start in flight was cancelled"


@pytest.mark.asyncio
async def test_a_stop_during_a_boot_ends_the_booting_child_at_once(tmp_path, monkeypatch):
    # Finding 4: Kill, Stop and the backend's stop do not wait for the readiness wait.
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("FAKE_COMFYUI_BOOT_DELAY_S", "30")
    told: List[tuple] = []
    monkeypatch.setattr(comfyui_card_mod, "_coordinator", SimpleNamespace(
        has_jobs_left=lambda: False, server_stopped=lambda url, why: told.append((url, why))))
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port), dpc_home=tmp_path / "home")
    try:
        waiting = asyncio.ensure_future(sup.ensure(url, wait=True))
        await until(lambda: sup.alive(), 30)
        booting = sup.pid
        assert sup.owns_pid(booting), "the Agent map's Kill finds the booting child"
        began = time.monotonic()
        assert await sup.stop("ui_stop") is True
        assert time.monotonic() - began < 10.0, "not the 30 s boot"
        ready = await asyncio.wait_for(waiting, 5)
        assert ready.state == "failed" and "stopped before it answered" in ready.message
        entry = [e for e in _entries() if e.pid == booting][-1]
        assert not entry.is_open and (entry.exit_reason, entry.stop_kind) == ("stopped", "ui_stop")
        assert sup.state == "stopped" and not sup.alive() and told == [(url, "ui_stop")]
    finally:
        await sup.shutdown()
        monkeypatch.setattr(comfyui_card_mod, "_coordinator", None)


@pytest.mark.asyncio
async def test_a_stop_whose_caller_is_cancelled_still_ends_cleanly(tmp_path, monkeypatch):
    # Finding 1: the coordinator's idle task cancelled by a new job, or shutdown cancelling the idle
    # watch, must not leave the state "running", the registry entry open or the card held.
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("FAKE_COMFYUI_STOP_DELAY_S", "1.0")
    told: List[tuple] = []
    monkeypatch.setattr(comfyui_card_mod, "_coordinator", SimpleNamespace(
        has_jobs_left=lambda: False, server_stopped=lambda url, why: told.append((url, why))))
    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port, idle_unload_s=300.0),
                                  dpc_home=tmp_path / "home")
    try:
        assert (await asyncio.wait_for(sup.ensure(url, wait=True), 60)).state == "running"
        first = sup.pid
        sup._last_used -= 1000  # idle long enough, without waiting for it
        caller = asyncio.ensure_future(sup.stop_when_idle())
        await until(lambda: sup._stopping, 10)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert sup._stopping, "the stop goes on without its caller"
        # A job arriving now waits for the exit, then gets a new child.
        ready = await asyncio.wait_for(sup.ensure(url, wait=True), 60)
        assert ready.state == "running" and sup.pid not in (None, first)
        entry = [e for e in _entries() if e.pid == first][-1]
        assert not entry.is_open and (entry.exit_reason, entry.stop_kind) == ("stopped", "idle_unload")
        assert told == [(url, "idle_unload")], "the card was let go"

        # Neighbour: the backend's stop cancelling the idle watch in the middle of an idle stop.
        second = sup.pid
        sup._last_used -= 1000
        idle_stop = asyncio.ensure_future(sup.stop_when_idle())
        await until(lambda: sup._stopping, 10)
        sup._idle_task, parked = idle_stop, sup._idle_task
        await sup.shutdown()
        if parked is not None:
            parked.cancel()
        entry = [e for e in _entries() if e.pid == second][-1]
        assert not entry.is_open and (entry.exit_reason, entry.stop_kind) == ("stopped", "idle_unload")
        assert sup.state == "stopped" and not sup.alive() and told == [(url, "idle_unload")] * 2
    finally:
        await sup.shutdown()
        monkeypatch.setattr(comfyui_card_mod, "_coordinator", None)


def test_the_orphan_sweep_kills_a_comfyui_server_an_earlier_run_left(tmp_path, sleepers):
    proc = sleepers(SLEEP)
    path = tmp_path / "process_registry.json"
    earlier = process_registry.ProcessRegistry(path)
    earlier.register(proc.pid, launcher="comfyui_server", launcher_kind="subsystem", command="python main.py")
    now = process_registry.ProcessRegistry(path)
    now.load()
    outcome = now.sweep_orphans()
    assert [e.pid for e in outcome.killed] == [proc.pid]
    assert proc.wait(timeout=10) is not None
    swept = [e for e in now.entries() if e.pid == proc.pid][-1]
    assert swept.exit_reason == "orphan_swept"


@pytest.mark.asyncio
@pytest.mark.parametrize("queue, said", [
    ({"queue_running": [[0, "a", {}, {}, []]], "queue_pending": [[1, "b", {}, {}, []], [2, "c", {}, {}, []]]},
     "its queue had 1 running and 2 pending"),
    ({"queue_running": [], "queue_pending": []}, "its queue was empty"),
    (None, "its queue could not be read"),
])
async def test_the_swap_is_logged_with_what_comfyui_had_queued_and_goes_ahead(tmp_path, caplog, queue, said):
    # Review item 6: the cut is said, even mid-render; waiting for an empty queue is a later card.
    folder, port = _install(tmp_path), free_port()
    url = f"http://127.0.0.1:{port}"
    state: Dict[str, Any] = {"answers": True, "queue": queue}
    agents = [SimpleNamespace(pid=4242, start_time=1.0,
                              entry=SimpleNamespace(pid=4241, agent_id="forge", command="start /b python main.py"))]
    swapped: List[Any] = []

    def swap_out(found):
        swapped.append(found)
        state["answers"] = False
        return True, "killed"

    sup = ComfyUIServerSupervisor(settings_source=lambda: _values(folder, port),
                                  client_factory=_answering_client(state),
                                  find_agent_comfyui_fn=lambda config, **_: agents, swap_out_fn=swap_out)

    async def start(config):
        return ServerReadiness("running")

    sup._start_child = start
    with caplog.at_level("WARNING", logger=sup_mod.logger.name):
        assert (await sup.ensure(url, wait=True)).state == "running"
    line = next(r.getMessage() for r in caplog.records if "as an agent's command" in r.getMessage())
    assert said in line and "pid 4242" in line and "forge" in line and "start /b python main.py" in line
    assert swapped == agents


@pytest.mark.parametrize("platform_windows, identity, session, matched", [
    (False, "gone", 1000, True),    # the root shell exited (`nohup ... &`); its session lives on
    (False, "same", 1000, True),
    (False, "gone", 2000, False),   # another session
    (False, "other", 1000, False),  # the entry's pid now belongs to a later process
    (True, "gone", 1000, False),    # Windows has no session to read; its command job is the way
])
def test_a_leftover_comfyui_is_its_commands_by_the_session_on_posix(monkeypatch, platform_windows, identity,
                                                                   session, matched):
    # Review item 2: reachable on any host by injecting the platform, the session and the identity.
    far = 2 ** 31 - 5  # no such process: psutil finds no parents of it
    monkeypatch.setattr(sup_mod, "_on_windows", lambda: platform_windows)
    monkeypatch.setattr(sup_mod, "_session_of", lambda pid: session)
    monkeypatch.setattr(process_registry, "probe_identity", lambda pid, start_time: identity)
    entry = SimpleNamespace(pid=1000, start_time=1.0)
    registry = SimpleNamespace(handle_of=lambda pid: None)
    assert sup_mod._is_its_command(far, entry, registry) is matched


def test_the_registry_never_swaps_out_the_backend_or_an_ancestor(sleepers, monkeypatch):
    # Review item 3. The kill is a recorder here, so a defect in the guard cannot end this test run.
    killed: List[int] = []
    monkeypatch.setattr(process_registry, "_kill_subtree", lambda pid, wait_s: killed.append(pid) or "killed")
    root = sleepers(SLEEP)
    entry = _register(root, "run_shell", "tool", agent_id="forge", turn_id="t1")
    registry = process_registry.get_registry()
    me = psutil.Process()
    for target in (me, me.parent()):
        if target is None:
            continue
        after, reason, _ = registry.swap_out_command(entry.pid, entry.started_at, target_pid=target.pid,
                                                     target_start_time=target.create_time())
        assert after is None and reason == "own_process", target.pid
    assert root.poll() is None and killed == [], "nothing was killed"
    # Neighbour: the command's own process is not refused by this guard.
    after, _, _ = registry.swap_out_command(entry.pid, entry.started_at, target_pid=root.pid,
                                            target_start_time=psutil.Process(root.pid).create_time())
    assert killed == [root.pid]


@pytest.mark.parametrize("why", ["ui_stop", "comfyui_exited"])
def test_the_card_is_let_go_under_the_stops_own_reason(monkeypatch, why):
    # Review item 4.
    coord = comfyui_card_mod.ComfyUICardCoordinator()
    released: List[str] = []
    monkeypatch.setattr(coord.card_lease, "release_when_empty", lambda reason, holds=None: released.append(reason))
    monkeypatch.setattr(coord.card_lease, "_granted", True)
    coord.server_stopped(cf.DEFAULT_API_URL, why)
    assert released == [why]


def test_a_change_of_what_comfyui_is_started_with_needs_a_new_start_and_idle_does_not(tmp_path):
    folder = _install(tmp_path)
    base, _ = read_server_config(_values(folder, 8188))
    same, _ = read_server_config(_values(folder, 8188, idle_unload_s=5.0, api_url="http://127.0.0.1:8188/"))
    assert sup_mod.start_key(same) == sup_mod.start_key(base), "idle_unload_s and a trailing slash"
    other = _install(tmp_path, "Other")
    python_copy = tmp_path / ("py.exe" if sys.platform == "win32" else "py")
    shutil.copy(sys.executable, python_copy)
    for over in ({"api_url": "http://127.0.0.1:8189"}, {"install_dir": str(other)},
                 {"python": str(python_copy)}, {"extra_args": "--lowvram"}):
        changed, problem = read_server_config(_values(folder, 8188, **over))
        assert problem is None and sup_mod.start_key(changed) != sup_mod.start_key(base), over


@pytest.mark.asyncio
async def test_a_settings_change_while_it_runs_stops_it_and_starts_it_from_the_new_settings(tmp_path, monkeypatch):
    # Review item 1: the port, then the folder.
    folder, other = _install(tmp_path), _install(tmp_path, "Other")
    port, new_port = free_port(), free_port()
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_COMFYUI_ARGV", str(argv_file))
    values = _values(folder, port)
    told: List[tuple] = []
    monkeypatch.setattr(comfyui_card_mod, "_coordinator", SimpleNamespace(
        has_jobs_left=lambda: False, server_stopped=lambda url, why: told.append((url, why))))
    sup = ComfyUIServerSupervisor(settings_source=lambda: dict(values), dpc_home=tmp_path / "home")
    url, new_url = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{new_port}"
    try:
        assert (await asyncio.wait_for(sup.ensure(url, wait=True), 60)).state == "running"
        first = sup.pid
        # Neighbour: the same settings, and a change of idle_unload_s only, keep the child.
        assert (await sup.ensure(url, wait=True)).state == "running" and sup.pid == first
        values["idle_unload_s"] = 600.0
        assert (await sup.ensure(url, wait=True)).state == "running" and sup.pid == first and told == []

        values["api_url"] = new_url
        assert (await asyncio.wait_for(sup.ensure(new_url, wait=True), 60)).state == "running"
        second = sup.pid
        assert second != first and sup.runs_at(new_url) and not sup.runs_at(url)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        assert argv[argv.index("--port") + 1] == str(new_port)
        old = [e for e in _entries() if e.pid == first][-1]
        assert not old.is_open and (old.exit_reason, old.stop_kind) == ("stopped", "ui_stop")
        assert told == [(url, "comfyui_settings_changed")], "the old address's card is let go"
        assert port_is_free(port)

        values["install_dir"] = str(other)
        assert (await asyncio.wait_for(sup.ensure(new_url, wait=True), 60)).state == "running"
        assert sup.pid not in (first, second)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        assert Path(argv[0]).resolve() == (other / "main.py").resolve()
        assert len([e for e in _entries() if e.is_open]) == 1
    finally:
        await sup.shutdown()
        monkeypatch.setattr(comfyui_card_mod, "_coordinator", None)


def port_is_free(port: int) -> bool:
    return sup_mod.port_free(port)


# -- the card coordinator --------------------------------------------------------------------------


class _StubServer:
    """A supervisor whose start is let go by the test."""

    def __init__(self, result: ServerReadiness = ServerReadiness("running"), *, ours: bool = False):
        self.release = asyncio.Event()
        self.result = result
        self.calls: List[tuple] = []
        self.ours = ours
        self.idle_stops = 0

    async def ensure(self, api_url, *, wait=False, check=None, on_starting=None):
        self.calls.append((api_url, wait))
        if not wait:
            return ServerReadiness("starting", STARTING_REASON)
        if on_starting is not None:
            on_starting()
        while not self.release.is_set():
            if check is not None and check():
                return ServerReadiness("cancelled")
            await asyncio.sleep(0.01)
        return self.result

    def runs_at(self, api_url):
        return self.ours

    async def stop_when_idle(self):
        self.idle_stops += 1
        self.ours = False
        coordinator = comfyui_card_mod._coordinator
        coordinator.server_stopped(cf.DEFAULT_API_URL, "idle_unload")
        return True


@pytest.mark.asyncio
async def test_a_job_waits_outside_the_card_while_comfyui_starts_and_then_runs(monkeypatch):
    server = FakeComfyServer()
    server.on_prompt = _mark_done_on_prompt()
    coord, client = _install_coordinator(monkeypatch, server)
    stub = _StubServer()
    reset_comfyui_server_supervisor_for_tests(stub)
    try:
        job = new_comfyui_job(cf.DEFAULT_API_URL, SIMPLE_WORKFLOW)
        await coord.enqueue(job)
        await until(lambda: job.state_reason == STARTING_REASON)
        await asyncio.sleep(0.1)
        assert job.state == "queued" and server.prompt_requests == []
        assert not coord.card_lease.granted, "a ComfyUI booting holds no card"
        assert coord.has_jobs_left()
        stub.release.set()
        await until(lambda: job.state == "done")
        assert len(server.prompt_requests) == 1 and job.state_reason is None
        assert stub.calls == [(cf.DEFAULT_API_URL, True)]
        assert not coord.has_jobs_left()
    finally:
        await coord.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_a_failed_start_fails_the_job_with_its_reason(monkeypatch):
    server = FakeComfyServer()
    failed: List[Any] = []
    coord, client = _install_coordinator(monkeypatch, server, on_job_failed=failed.append)
    stub = _StubServer(ServerReadiness("failed", "ComfyUI did not start: exited with 1"))
    stub.release.set()
    reset_comfyui_server_supervisor_for_tests(stub)
    try:
        job = new_comfyui_job(cf.DEFAULT_API_URL, SIMPLE_WORKFLOW)
        await coord.enqueue(job)
        await until(lambda: job.state == "failed")
        assert job.error == "ComfyUI did not start: exited with 1" and failed == [job]
        assert server.prompt_requests == [] and not coord.card_lease.granted
    finally:
        await coord.shutdown()
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ours", [True, False])
async def test_idle_stops_dpcs_own_comfyui_instead_of_free_and_frees_any_other(monkeypatch, ours):
    server = FakeComfyServer()
    server.on_prompt = _mark_done_on_prompt()
    readings = iter([30000, 5000, 29500])
    coord, client = _install_coordinator(
        monkeypatch, server, vram_free_fn=lambda while_stopping=False: next(readings, 29500))
    stub = _StubServer(ours=ours)
    stub.release.set()
    reset_comfyui_server_supervisor_for_tests(stub)
    set_comfyui_idle_unload_source(lambda: 0.05)
    try:
        job = new_comfyui_job(cf.DEFAULT_API_URL, SIMPLE_WORKFLOW)
        await coord.enqueue(job)
        await until(lambda: job.state == "done")
        await until(lambda: not coord.card_lease.granted)
        if ours:
            assert stub.idle_stops == 1 and server.free_requests == [], "stopped, not freed"
        else:
            assert stub.idle_stops == 0 and len(server.free_requests) == 1
    finally:
        await coord.shutdown()
        await client.aclose()


# -- the tools ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, starting", [
    (ServerReadiness("starting", STARTING_REASON), True),
    (ServerReadiness("failed", "DPC cannot start ComfyUI: [comfyui] python is empty"), False),
    (ServerReadiness("not_supervised"), False),
])
async def test_a_tool_that_finds_nothing_answering_says_comfyui_is_starting(tmp_path, monkeypatch, answer, starting):
    loop = asyncio.get_running_loop()

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse), trust_env=False)
    monkeypatch.setattr(cf, "_get_client", lambda: client)

    class _Answer:
        async def ensure(self, api_url, *, wait=False, **_):
            return answer

    reset_comfyui_server_supervisor_for_tests(_Answer())
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_queue_status, ctx)
        if starting:
            assert out.startswith("ComfyUI was not running at http://127.0.0.1:8188") and "DPC is starting it" in out
            assert not is_a_refusal_result("comfyui_queue_status", out)
        else:
            assert out.startswith("⚠️ Error: cannot connect to ComfyUI"), out
            assert is_a_refusal_result("comfyui_queue_status", out)
            if answer.message:
                assert answer.message in out
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["starting", "answering"])
async def test_a_submit_on_a_cold_comfyui_returns_at_once_and_the_job_waits_in_dpcs_queue(
    tmp_path, monkeypatch, state
):
    loop = asyncio.get_running_loop()
    server = FakeComfyServer()
    server.on_prompt = _mark_done_on_prompt()
    coord, client = _install_coordinator(monkeypatch, server)
    stub = _StubServer()
    if state == "answering":
        stub.release.set()

        async def answering(api_url, *, wait=False, check=None, on_starting=None):
            return ServerReadiness("answering") if not wait else ServerReadiness("running")

        stub.ensure = answering
    reset_comfyui_server_supervisor_for_tests(stub)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        began = time.monotonic()
        out = await asyncio.to_thread(cf.comfyui_submit, ctx, workflow_json=SIMPLE_WORKFLOW)
        took = time.monotonic() - began
        if state == "starting":
            assert out.startswith("Queued for GPU card (job_id=comfy_") and STARTING_REASON in out, out
            assert took < cf._SUBMIT_READY_WAIT_S, "the 25 s ready wait is not spent on a cold start"
            job = coord.get_job(re.search(r"job_id=(comfy_[0-9a-f]{12})", out).group(1))
            assert job.state == "queued" and job.state_reason == STARTING_REASON and server.prompt_requests == []
            stub.release.set()
            await until(lambda: job.state == "done")
        else:
            assert out.startswith("Queued. prompt_id=pid-1"), out
    finally:
        await coord.shutdown()
        await client.aclose()


# -- the Agent map's Kill ----------------------------------------------------------------------------


def test_the_kill_of_dpcs_comfyui_goes_through_its_supervisor(sleepers):
    proc = sleepers(SLEEP)
    entry = _register(proc, "comfyui_server")
    stopped: List[str] = []

    class _Owner:
        def owns_pid(self, pid):
            return pid == proc.pid

        async def stop(self, why="ui_stop"):
            stopped.append(why)
            _ended_by_an_owner(proc)
            return True

    reset_comfyui_server_supervisor_for_tests(_Owner())
    answer = _kill(_Service(), entry)
    assert (answer["status"], answer["through"]) == ("success", "comfyui_server"), answer
    assert stopped == ["ui_stop"] and answer["process"]["stop_kind"] == "ui_stop"

    # Neighbour: a comfyui_server pid the supervisor does not hold goes to the registry's kill.
    other = sleepers(SLEEP)
    entry = _register(other, "comfyui_server")
    answer = _kill(_Service(), entry)
    assert (answer["status"], answer["through"]) == ("success", "process_registry")


@pytest.mark.parametrize("timeout", [sup_mod.PROBE_TIMEOUT_S, 10.0], ids=["probe", "adopted-probe"])
def test_a_probe_client_loads_no_certificates(monkeypatch, timeout):
    """Loading certifi's bundle for each loopback probe stalled the event loop ~130 ms (S1 re-review)."""
    made: List[Dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: made.append(kw) or SimpleNamespace())
    ComfyUIServerSupervisor()._client(timeout)
    assert made == [{"timeout": timeout, "trust_env": False, "verify": False}]
