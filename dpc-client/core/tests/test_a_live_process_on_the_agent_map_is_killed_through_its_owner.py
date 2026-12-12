"""A-LIVE-PROCESS-ON-THE-AGENT-MAP-HAS-NO-KILL-BUTTON (Mike, 2026-12-12: "add a kill button there").

`kill_process` ends one live row of the Agent map through whoever owns it, and the entry ends
`stopped` with `ui_stop`:

- a `model_child` through its `ModelChild` supervisor, and the Whisper provider that holds it marks
  its model unloaded, lets its card lease go and tells the UI with reason `ui_stop`;
- a local engine through `stop_local_engine`, a music engine through `stop_music_engine` (force);
- an agent's command, a subsystem with no owner to ask, and a process its owner no longer holds,
  through the registry's own kill (`kill_by_hand`).

It refuses the backend's own pid and its ancestors, a pid the registry does not hold, a wrong start
time, an ended entry and a pid that now belongs to another process; an owner's refusal stays one.
Every child here is a dummy this test spawns; no real process is touched.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import psutil
import pytest

from dpc_client_core import local_api, process_registry
from dpc_client_core.model_child import ChildConfig, ModelChild
from dpc_client_core.model_child.supervisor import supervisor_holding
from dpc_client_core.process_commands import ProcessCommandsMixin
from dpc_client_core.process_registry import SpawnOrigin
from dpc_client_core.providers import llamacpp_server_provider as llp
from dpc_client_core.providers import whisper_provider
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider, loaded_whisper_models

SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]


def _alive(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


@pytest.fixture
def spawn():
    """Spawn dummy sleepers; every one is killed at the end whatever the test did."""
    spawned: List[subprocess.Popen] = []

    def make() -> subprocess.Popen:
        proc = subprocess.Popen(SLEEPER, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spawned.append(proc)
        return proc

    yield make
    for proc in spawned:
        try:
            psutil.Process(proc.pid).kill()
        except psutil.Error:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


def _register(proc: subprocess.Popen, launcher: str, kind: str = "subsystem", **origin: Any):
    return process_registry.get_registry().register(
        proc.pid, launcher=launcher, launcher_kind=kind, command=f"{launcher} dummy", handle=proc,
        origin=SpawnOrigin(**origin) if origin else None)


def _ended_by_an_owner(proc: subprocess.Popen) -> None:
    """What an owner's own stop does: announce `ui_stop`, kill, record the end."""
    registry = process_registry.get_registry()
    registry.note_stop_sent(proc.pid, "stopped", "ui_stop")
    proc.kill()
    registry.end(proc.pid, proc.wait(timeout=10))


class _Service(ProcessCommandsMixin):
    """The mixin with the two stop commands it routes to, recorded."""

    def __init__(self) -> None:
        self.calls: List[tuple] = []
        self._music_engines_instance = None
        self.local_answer: Dict[str, Any] = {"status": "success"}
        self.owned: Dict[str, subprocess.Popen] = {}

    async def stop_local_engine(self, alias: str = "", timeout=None) -> Dict[str, Any]:
        self.calls.append(("stop_local_engine", alias, timeout))
        if self.local_answer.get("status") == "success":
            _ended_by_an_owner(self.owned[alias])
        return self.local_answer

    async def stop_music_engine(self, engine: Any = None, force: Any = False) -> Dict[str, Any]:
        self.calls.append(("stop_music_engine", engine, force))
        _ended_by_an_owner(self.owned[engine])
        return {"status": "ok", "stopped": True}


def _kill(service: _Service, entry) -> Dict[str, Any]:
    return asyncio.run(service.kill_process(pid=entry.pid, started_at=entry.started_at))


# --- the registry's own kill --------------------------------------------------------------


class TestTheRegistryKillsWhatNoOwnerHolds:
    def test_an_agents_command_is_killed_and_ends_stopped_by_ui_stop(self, spawn):
        proc = spawn()
        entry = _register(proc, "run_shell", "tool", agent_id="agent_ark", conversation_id="group-a",
                          tool="run_shell", round=3, turn_id="t-1")
        answer = _kill(_Service(), entry)
        assert answer["status"] == "success", answer
        assert answer["through"] == "process_registry"
        assert (answer["process"]["exit_reason"], answer["process"]["stop_kind"]) == ("stopped", "ui_stop")
        assert proc.wait(timeout=10) is not None
        assert process_registry.get_registry().turn_was_killed("t-1") is False, "one row's Kill is not the turn's"

    def test_a_subsystem_with_no_owner_to_ask_is_killed_the_same_way(self, spawn):
        proc = spawn()
        entry = _register(proc, "browser")
        answer = _kill(_Service(), entry)
        assert (answer["status"], answer["through"]) == ("success", "process_registry")
        assert answer["process"]["stop_kind"] == "ui_stop"
        assert proc.wait(timeout=10) is not None


class TestWhatIsRefused:
    def test_the_backends_own_pid_and_its_parent_are_refused(self):
        registry = process_registry.get_registry()
        for pid in (os.getpid(), os.getppid()):
            entry, reason, message = registry.open_entry_of(pid, "2026-12-12T00:00:00.000+00:00")
            assert entry is None and reason == "own_process", (pid, message)
        answer = asyncio.run(_Service().kill_process(pid=os.getpid(), started_at="x"))
        assert answer["status"] == "error" and answer["reason"] == "own_process"

    def test_a_pid_the_registry_does_not_hold_and_a_wrong_start_time_find_no_entry(self, spawn):
        proc = spawn()
        entry = _register(proc, "run_shell", "tool", agent_id="agent_ark", turn_id="t-2")
        registry = process_registry.get_registry()
        stranger = spawn()
        for pid, started_at in ((stranger.pid, entry.started_at), (proc.pid, "2001-01-01T00:00:00.000+00:00"),
                                (proc.pid, ""), (proc.pid, None), (True, entry.started_at), ("12", entry.started_at)):
            assert registry.open_entry_of(pid, started_at)[1] == "no_entry", (pid, started_at)
        assert stranger.poll() is None and proc.poll() is None, "nothing was signalled"

    def test_an_ended_entry_is_refused_with_how_it_ended(self, spawn):
        proc = spawn()
        entry = _register(proc, "browser")
        proc.kill()
        process_registry.get_registry().end(proc.pid, proc.wait(timeout=10))
        answer = _kill(_Service(), entry)
        assert answer["reason"] == "ended"
        assert "exited" in answer["message"] or "crashed" in answer["message"]

    def test_a_pid_that_now_belongs_to_another_process_is_refused(self, spawn):
        proc = spawn()
        entry = _register(proc, "browser")
        registry = process_registry.get_registry()
        assert registry.open_entry_of(proc.pid, entry.started_at, probe=lambda pid, st: "other")[1] == "other_process"
        found, reason, _ = registry.open_entry_of(proc.pid, entry.started_at, probe=lambda pid, st: "same")
        assert found is not None and reason == "", "the same process is given"
        assert proc.poll() is None

    def test_a_gone_subsystem_is_refused_and_a_gone_command_with_a_handle_is_not(self, spawn):
        sub = spawn()
        sub_entry = _register(sub, "browser")
        cmd = spawn()
        cmd_entry = _register(cmd, "run_shell", "tool", agent_id="agent_ark", turn_id="t-3")
        registry = process_registry.get_registry()
        gone = lambda pid, st: "gone"  # noqa: E731
        assert registry.open_entry_of(sub.pid, sub_entry.started_at, probe=gone)[1] == "not_running"
        assert registry.open_entry_of(cmd.pid, cmd_entry.started_at, probe=gone)[0] is not None, (
            "a command whose root exited may have left something its handle still reaches")


# --- a model child ------------------------------------------------------------------------


def _model_child(tmp_path: Path) -> ModelChild:
    return ModelChild(ChildConfig(model_name="fake_model", handler="fake", log_dir=tmp_path / "logs",
                                  idle_timeout_s=0.0))


def _entry_of(pid: int):
    return [e for e in process_registry.get_registry().entries() if e.pid == pid][-1]


class TestAModelChildIsKilledThroughItsSupervisor:
    def test_the_supervisor_kills_it_and_the_next_call_starts_a_new_one(self, tmp_path):
        child = _model_child(tmp_path)
        try:
            child.call("ping")
            pid = child.pid
            assert supervisor_holding(pid) is child
            answer = _kill(_Service(), _entry_of(pid))
            assert answer["status"] == "success", answer
            assert answer["through"] == "model_child"
            assert (answer["process"]["exit_reason"], answer["process"]["stop_kind"]) == ("stopped", "ui_stop")
            assert not child.is_running and supervisor_holding(pid) is None
            child.call("ping")
            assert child.pid not in (None, pid)
        finally:
            child.shutdown()

    def test_a_model_child_no_supervisor_holds_is_killed_by_the_registry(self, spawn):
        proc = spawn()
        entry = _register(proc, "model_child")
        assert supervisor_holding(proc.pid) is None
        answer = _kill(_Service(), entry)
        assert (answer["status"], answer["through"]) == ("success", "process_registry")
        assert answer["process"]["stop_kind"] == "ui_stop"


def _whisper(tmp_path: Path, device: str) -> LocalWhisperProvider:
    return LocalWhisperProvider("turbo", {
        "type": "local_whisper", "device": device, "model": "openai/whisper-large-v3-turbo",
        "idle_unload_s": 60.0, "model_child": True,
        "_child_handler": "tests._fake_whisper_child_handler:handle",
        "_child_log_dir": tmp_path / "logs", "_child_stop_grace_s": 0.5,
    })


class TestWhisperMarksItsModelUnloaded:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("device", ["cuda", "cpu"])
    async def test_a_killed_whisper_child_leaves_the_provider_unloaded_and_says_ui_stop(self, tmp_path, monkeypatch,
                                                                                        device):
        events: List[tuple] = []
        monkeypatch.setattr(whisper_provider, "_unloaded_listener", lambda *args: events.append(args))
        provider = _whisper(tmp_path, device)
        try:
            await provider.transcribe(str(tmp_path / "one.wav"), audio_s=3.0)
            pid = provider._child.pid
            assert pid is not None and provider.is_model_loaded()
            lease = provider._card_lease
            if device == "cuda":
                assert lease is not None and lease.granted
            answer = await _Service().kill_process(pid=pid, started_at=_entry_of(pid).started_at)
            assert answer["status"] == "success" and answer["through"] == "model_child", answer
            assert answer["process"]["stop_kind"] == "ui_stop"
            assert not _alive(pid)
            assert provider.model_loaded is False and provider._child is None
            assert not any(m.get("name") == "turbo" for m in loaded_whisper_models())
            assert lease is None or not lease.granted
            assert ("turbo", "openai/whisper-large-v3-turbo", "ui_stop") in events
            # The next transcription loads it again in a new child.
            await provider.transcribe(str(tmp_path / "two.wav"), audio_s=3.0)
            assert provider._child.pid not in (None, pid)
        finally:
            await provider.shutdown_unload()


# --- the local and music engines ----------------------------------------------------------


class TestAnEngineIsStoppedByItsOwnStopCommand:
    def test_a_local_engine_goes_through_stop_local_engine_with_its_alias(self, spawn, monkeypatch):
        proc = spawn()
        entry = _register(proc, "strata")
        monkeypatch.setattr(llp, "local_engine_alias_of", lambda pid: "flash" if pid == proc.pid else None)
        service = _Service()
        service.owned["flash"] = proc
        answer = _kill(service, entry)
        assert service.calls == [("stop_local_engine", "flash", 0.0)]   # no wait for a generation
        assert (answer["status"], answer["through"]) == ("success", "stop_local_engine")
        assert answer["process"]["stop_kind"] == "ui_stop"

    def test_a_refusal_of_stop_local_engine_stays_a_refusal_and_kills_nothing(self, spawn, monkeypatch):
        proc = spawn()
        entry = _register(proc, "llamacpp_server")
        monkeypatch.setattr(llp, "local_engine_alias_of", lambda pid: "qwen")
        service = _Service()
        service.local_answer = {"status": "error", "message": "'qwen' did not let go of the card"}
        answer = _kill(service, entry)
        assert (answer["status"], answer["reason"]) == ("error", "refused")
        assert "did not let go" in answer["message"]
        assert proc.poll() is None and _entry_of(proc.pid).is_open

    def test_an_engine_process_no_alias_holds_is_killed_by_the_registry(self, spawn, monkeypatch):
        proc = spawn()
        entry = _register(proc, "strata")
        monkeypatch.setattr(llp, "local_engine_alias_of", lambda pid: None)
        service = _Service()
        answer = _kill(service, entry)
        assert service.calls == []
        assert (answer["status"], answer["through"]) == ("success", "process_registry")

    def test_a_music_engine_goes_through_stop_music_engine_with_force(self, spawn):
        proc = spawn()
        entry = _register(proc, "yue2_server")
        service = _Service()
        engine = SimpleNamespace(PROCESS_LAUNCHER="yue2_server", _proc=SimpleNamespace(pid=proc.pid, returncode=None))
        other = SimpleNamespace(PROCESS_LAUNCHER="acestep_server", _proc=None)
        service._music_engines_instance = {"acestep": other, "yue2": engine}
        service.owned["yue2"] = proc
        answer = _kill(service, entry)
        assert service.calls == [("stop_music_engine", "yue2", True)]
        assert (answer["status"], answer["through"]) == ("success", "stop_music_engine")

    def test_a_music_engine_process_its_engine_no_longer_runs_is_killed_by_the_registry(self, spawn):
        proc = spawn()
        entry = _register(proc, "acestep_server")
        service = _Service()
        engine = SimpleNamespace(PROCESS_LAUNCHER="acestep_server",
                                 _proc=SimpleNamespace(pid=proc.pid + 1, returncode=None))
        service._music_engines_instance = {"acestep": engine}
        answer = _kill(service, entry)
        assert service.calls == []
        assert answer["through"] == "process_registry" and answer["process"]["stop_kind"] == "ui_stop"


class TestTheAliasOfAnEnginePid:
    def test_active_and_draining_children_are_found_and_a_taken_alias_is_not(self, monkeypatch):
        live = lambda pid: SimpleNamespace(_proc=SimpleNamespace(pid=pid, returncode=None))  # noqa: E731
        exited = SimpleNamespace(_proc=SimpleNamespace(pid=30, returncode=0))
        monkeypatch.setattr(llp, "_ACTIVE_SUPERVISORS", {"flash": live(10), "gone": exited, "renamed": live(40)})
        monkeypatch.setattr(llp, "_RETIRING", {"old": (live(20), None), "renamed": (live(50), None)})
        assert llp.local_engine_alias_of(10) == "flash"
        assert llp.local_engine_alias_of(20) == "old"
        assert llp.local_engine_alias_of(30) is None, "an exited child is not running"
        assert llp.local_engine_alias_of(40) == "renamed"
        assert llp.local_engine_alias_of(50) is None, "stop_local_engine('renamed') would stop the new one"
        assert llp.local_engine_alias_of(99) is None


def test_the_ui_may_send_kill_process_and_it_is_dispatched_off_the_read_loop():
    from dpc_client_core.service import CoreService

    assert "kill_process" in local_api.ALLOWED_COMMANDS
    assert "kill_process" not in local_api.READ_ONLY_COMMANDS, "a kill leaves a ledger record"
    assert getattr(CoreService.kill_process, "dpc_slow", False) is True
