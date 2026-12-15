"""Measuring work through run_shell is progress, and each agent has its own limit.

On 2026-12-15 ResearchLimitGuard stopped Forge nine times in one afternoon, every
time in the middle of measuring work: one new ffprobe, frame-extraction or
landmark command after another, each with a new answer. run_shell was outside
the guard's progress rule, so those rounds counted as a spiral. Mike's call the
same day (AI Studio): (a) run_shell is progress when the command is new to the
task AND its output is new AND not an error; (b) the limit itself is a setting
of the agent, in its configuration dialog.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from dpc_client_core.dpc_agent.guards import ResearchLimitGuard
from dpc_client_core.dpc_agent.hooks import HookAction
from dpc_client_core.dpc_agent.loop import (
    DEFAULT_RESEARCH_LIMIT_ROUNDS,
    research_limit_rounds,
    run_llm_loop,
)
from tests.test_hooks_guards import _Rounds


def _shell(command, cwd="", timeout=120):
    return {"command": command, "cwd": cwd, "timeout": timeout}


# -- (a) the progress rule for run_shell ---------------------------------------

@pytest.mark.asyncio
async def test_new_commands_with_new_answers_do_not_trip():
    r = _Rounds(ResearchLimitGuard())
    for frame in range(1, 41):
        verdict = await r.silent(
            "run_shell", _shell(f"python measure_face.py --frame {frame}"),
            f"frame {frame}: similarity 0.{frame:02d}")
        assert verdict is None, f"stopped at frame {frame}"


@pytest.mark.asyncio
async def test_new_commands_that_get_the_same_answer_trip():
    r = _Rounds(ResearchLimitGuard())
    verdicts = [
        await r.silent("run_shell", _shell(f"python probe.py --try {i}"), "no face found")
        for i in range(16)
    ]
    # The first answer was new ground; fifteen same answers after it stop the agent.
    assert verdicts[-1] == HookAction.STOP_LOOP
    assert all(v is None for v in verdicts[:-1])


@pytest.mark.asyncio
async def test_the_same_command_with_a_new_answer_is_not_progress():
    # A script rewritten and run again under the same command: Mike's rule needs
    # both halves new, so this is a named narrowing, not progress.
    r = _Rounds(ResearchLimitGuard())
    verdicts = [
        await r.silent("run_shell", _shell("python measure.py"), f"result {i}")
        for i in range(16)
    ]
    assert verdicts[-1] == HookAction.STOP_LOOP


@pytest.mark.asyncio
async def test_the_same_command_spelled_with_other_spaces_or_timeout_is_not_new():
    r = _Rounds(ResearchLimitGuard(max_consecutive=3))
    spellings = [
        _shell("ffprobe  -v error clip.mp4", timeout=60),
        _shell("ffprobe -v error  clip.mp4", timeout=300),
        _shell(" ffprobe -v error clip.mp4 ", timeout=30),
        _shell("ffprobe\t-v error clip.mp4"),
        _shell("ffprobe -v error clip.mp4"),
    ]
    verdicts = [await r.silent("run_shell", args, f"duration {i}")
                for i, args in enumerate(spellings)]
    assert HookAction.STOP_LOOP in verdicts


@pytest.mark.asyncio
async def test_the_same_command_in_another_directory_is_new():
    r = _Rounds(ResearchLimitGuard(max_consecutive=3))
    for i in range(10):
        assert await r.silent(
            "run_shell", _shell("ffprobe clip.mp4", cwd=f"C:/shots/{i}"),
            f"duration {i}.0 s") is None


@pytest.mark.parametrize("failure", [
    "Traceback (most recent call last):\n  ...\nValueError: x\n[exit code: 1]",
    "[stderr]\nnot found\n[exit code: 127]",
    "⚠️ Not run: a path closed to this turn. `python x.py`",
    "⛔ Command blocked by safety guardrails: rm. Not run: `rm -rf x`",
    "Error: command timed out after 300s - killed.",
    "Error: the command and everything it started reached 9000 MB, over the 8000 MB ceiling.",
    "[A Kill ended this call after the command ended (exit code 0): owner. Below is what had arrived by then.]",
])
@pytest.mark.asyncio
async def test_a_failed_command_is_not_progress(failure):
    r = _Rounds(ResearchLimitGuard())
    verdicts = [
        await r.silent("run_shell", _shell(f"python step_{i}.py"), f"{failure}\n#{i}"
                       if "[exit code:" not in failure else f"#{i}\n{failure}")
        for i in range(15)
    ]
    assert verdicts[-1] == HookAction.STOP_LOOP


@pytest.mark.asyncio
async def test_a_failed_command_that_works_on_the_retry_is_new_ground():
    # A failed run is not remembered, so the same command working later is new.
    # Each round's verdict judges the previous round's result.
    r = _Rounds(ResearchLimitGuard(max_consecutive=4))
    outputs = ["boom\n[exit code: 1]", "boom\n[exit code: 1]", "42 faces",
               "42 faces", "42 faces", "42 faces", "42 faces"]
    verdicts = [await r.silent("run_shell", _shell("python a.py"), out) for out in outputs]
    # Round 4 sees the working retry and starts the count over; without that it
    # would stop there. Four rounds without anything new stop it at round 7.
    assert verdicts[:6] == [None] * 6
    assert verdicts[6] == HookAction.STOP_LOOP


@pytest.mark.asyncio
async def test_an_exit_code_in_the_middle_of_the_output_is_not_a_failure():
    # Only run_shell's own last line marks a non-zero exit; a log that quotes
    # one further up is an answer like any other.
    r = _Rounds(ResearchLimitGuard(max_consecutive=3))
    for i in range(10):
        assert await r.silent(
            "run_shell", _shell(f"type log_{i}.txt"),
            f"line [exit code: 2] quoted\nfinished {i}") is None


@pytest.mark.asyncio
async def test_the_ceiling_still_stops_shell_work_at_sixty():
    r = _Rounds(ResearchLimitGuard(max_consecutive=40))
    verdict, frame = None, 0
    for frame in range(1, 100):
        verdict = await r.silent("run_shell", _shell(f"python m.py --frame {frame}"),
                                 f"frame {frame}")
        if verdict is not None:
            break
    assert verdict == HookAction.STOP_LOOP
    assert frame == 60


# -- (b) the agent's own limit -------------------------------------------------

@pytest.mark.parametrize("config, expected", [
    ({"research_limit_rounds": 40}, 40),
    ({"research_limit_rounds": 5}, 5),
    ({"research_limit_rounds": 60}, 60),
    ({}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    (None, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    ({"research_limit_rounds": 4}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    ({"research_limit_rounds": 61}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    ({"research_limit_rounds": 0}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    ({"research_limit_rounds": "40"}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    ({"research_limit_rounds": 40.0}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
    ({"research_limit_rounds": True}, DEFAULT_RESEARCH_LIMIT_ROUNDS),
])
def test_a_hand_edited_or_missing_value_never_turns_the_guard_off(config, expected):
    assert research_limit_rounds(config) == expected


class _SilentLlm:
    """Calls a tool that is never progress until the guard stops the loop."""

    def __init__(self):
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        if messages and str(messages[-1].get("content", "")).startswith("[RESEARCH_LIMIT]"):
            return {"content": "stopped", "tool_calls": []}, {}
        # New arguments every round, so LoopGuard's repeat check stays out of it.
        return {"content": "", "tool_calls": [{
            "id": f"c{self.calls}",
            "function": {"name": "noop", "arguments": json.dumps({"n": self.calls})}}]}, {}


class _Tools:
    _ctx = None

    def schemas(self, core_only=False, include_restricted=False):
        return [{"name": "noop"}]

    def get_timeout(self, name):
        return 5

    def execute(self, name, args, ctx=None):
        return "ok"


def _rounds_until_the_research_guard_stops(tmp_path, monkeypatch, **kwargs):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _name: {})
    llm = _SilentLlm()
    answer, _usage, _trace = asyncio.run(run_llm_loop(
        messages=[{"role": "user", "content": "measure"}],
        tools=_Tools(), llm=llm, agent_root=tmp_path,
        emit_progress=lambda *a, **k: None, task_id="t", max_rounds=200, **kwargs))
    assert answer == "stopped"
    return llm.calls - 1  # the finalising call is not a round


@pytest.mark.parametrize("limit", [5, 40])
def test_the_loop_stops_at_the_agents_own_limit(tmp_path, monkeypatch, limit):
    assert _rounds_until_the_research_guard_stops(
        tmp_path, monkeypatch, research_limit_rounds=limit) == limit


def test_the_loop_without_a_limit_keeps_fifteen(tmp_path, monkeypatch):
    assert _rounds_until_the_research_guard_stops(tmp_path, monkeypatch) == 15


def test_a_saved_limit_reaches_the_running_agent(monkeypatch):
    from types import SimpleNamespace

    from dpc_client_core.managers.agent_manager import DpcAgentManager

    class _Agent:
        def __init__(self):
            self.config = SimpleNamespace(research_limit_rounds=15)

        def set_provider_alias(self, alias):
            pass

        def set_compute_host(self, host):
            pass

    manager = DpcAgentManager.__new__(DpcAgentManager)
    manager.config = {"provider_alias": "a"}
    manager.service = None
    manager.agent_id = "agent_test"
    manager._agent_monitors = {}
    manager._agent = _Agent()
    manager._agents = {"b": _Agent()}
    monkeypatch.setattr(manager, "_host_of_alias", lambda alias: "", raising=False)
    monkeypatch.setattr(manager, "_resolve_context_window", lambda: None, raising=False)

    DpcAgentManager.apply_model_config(manager, {"provider_alias": "a", "research_limit_rounds": 40})
    assert manager._agent.config.research_limit_rounds == 40
    assert manager._agents["b"].config.research_limit_rounds == 40

    # Taken out of the config by hand: back to the default, not left at 40.
    DpcAgentManager.apply_model_config(manager, {"provider_alias": "a"})
    assert manager._agent.config.research_limit_rounds == DEFAULT_RESEARCH_LIMIT_ROUNDS


# -- (b) saving it from the dialog ---------------------------------------------

@pytest.fixture
def saver(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dpc_client_core import agent_service as svc_mod  # noqa: F401
    from dpc_client_core.agent_service import AgentService
    from dpc_client_core.dpc_agent import utils as agent_utils
    from tests.test_agent_model_config_clearing import _Registry

    agent_id = "agent_test"
    cfg_path = tmp_path / agent_id / "config.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"provider_alias": "local"}), encoding="utf-8")
    monkeypatch.setattr(agent_utils, "get_agent_config_path", lambda aid: tmp_path / aid / "config.json")
    monkeypatch.setattr(agent_utils, "AgentRegistry", lambda *a, **k: _Registry(agent_id))

    service = AgentService.__new__(AgentService)
    service.peer_metadata = {}
    service.llm_manager = SimpleNamespace(providers={"local": object()})

    async def _no_refresh(_aid, _config):
        return None

    monkeypatch.setattr(service, "_refresh_live_agent_manager", _no_refresh, raising=False)
    monkeypatch.setattr(service, "_resolve_agent_token_limit", lambda _aid: None, raising=False)

    async def _save(**kwargs):
        return await AgentService.save_agent_model_config(service, agent_id, **kwargs)

    def _read():
        return json.loads(cfg_path.read_text(encoding="utf-8"))

    return _save, _read


@pytest.mark.asyncio
async def test_the_dialog_saves_the_limit_and_reports_it_back(saver):
    save, read = saver
    result = await save(research_limit_rounds=40)
    assert result["status"] == "ok", result
    assert result["research_limit_rounds"] == 40
    assert read()["research_limit_rounds"] == 40


@pytest.mark.parametrize("bad", [4, 61, 0, -1, 12.5, True])
@pytest.mark.asyncio
async def test_a_limit_out_of_range_is_refused_and_nothing_is_saved(saver, bad):
    save, read = saver
    result = await save(research_limit_rounds=bad, sleep_provider_alias="other")
    assert result["status"] == "error"
    assert "from 5 to 60" in result["message"]
    assert read() == {"provider_alias": "local"}


@pytest.mark.asyncio
async def test_a_save_that_does_not_mention_the_limit_leaves_it(saver):
    save, read = saver
    await save(research_limit_rounds=30)
    result = await save(sleep_provider_alias="other")
    assert result["research_limit_rounds"] == 30
    assert read()["research_limit_rounds"] == 30
