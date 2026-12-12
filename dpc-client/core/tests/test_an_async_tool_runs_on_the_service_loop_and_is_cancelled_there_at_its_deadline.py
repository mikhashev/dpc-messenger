"""An async tool runs on the service loop, and giving up on the call cancels it there.

ASYNC-TOOL-HANDLERS-RUN-ON-A-THROWAWAY-EVENT-LOOP-SO-ANY-CLIENT-THEY-TOUCH-IS-BOUND-TO-A-DEAD-ONE,
option (a), Mike's call 2026-12-12 on Zcode's conditions: `ToolRegistry` ran every coroutine handler
on a fresh loop it closed after the call, so whatever the handler left on its loop died with it: the
Whisper CPU twin's idle unload (its model child lived for hours), a peer's answer to a tool's
inference request (a future set from the service loop woke the tool only at its timeout), a
Telegram listener task. Now a handler runs on the context's live `agent_event_loop` with the call's
deadline, and is cancelled there when the agent loop gives up (a timeout or a Kill). The throwaway
loop stays as the fallback (no live loop) and behind the temporary switch
DPC_AGENT_TOOLS_THROWAWAY_LOOP=1.

The "service loop" here is a loop running in a thread of its own, as run_service.py's is; the
registry is called from the test thread, as from a pool worker. Every wait is bounded.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import threading
import time

import pytest

from dpc_client_core.dpc_agent.tools.registry import ToolContext, ToolEntry, ToolRegistry

SWITCH = "DPC_AGENT_TOOLS_THROWAWAY_LOOP"
BOUND = 5.0
_MARK: contextvars.ContextVar = contextvars.ContextVar("test_tool_call_mark", default=None)


@pytest.fixture
def service_loop():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, name="test_service_loop", daemon=True)
    t.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    t.join(BOUND)
    loop.close()


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    return ToolRegistry(agent_root=tmp_path_factory.mktemp("agent"))


@pytest.fixture(autouse=True)
def _no_switch(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)


@pytest.fixture
def closes(monkeypatch):
    """Which loops `close_this_loop` ran on (the throwaway path's cleanup)."""
    from dpc_client_core.providers import loop_clients
    seen = []

    async def recorder():
        seen.append(asyncio.get_running_loop())

    monkeypatch.setattr(loop_clients, "close_this_loop", recorder)
    return seen


def _register(registry, name, handler, timeout_sec=120):
    registry.register(ToolEntry(
        name=name,
        schema={"name": name, "description": "", "parameters": {"type": "object", "properties": {}}},
        handler=handler,
        timeout_sec=timeout_sec,
    ))


def _ctx(tmp_path, loop):
    ctx = ToolContext(agent_root=tmp_path)
    ctx.agent_event_loop = loop
    return ctx


def _where(registry, tmp_path, loop, name="where"):
    """Register a tool answering the loop it ran on; return what it saw."""
    seen = {}

    async def handler(ctx, **_kw):
        seen["loop"] = asyncio.get_running_loop()
        seen["mark"] = _MARK.get()
        return "here"

    _register(registry, name, handler)
    return seen


def _in_a_thread(fn):
    """Run `fn` in a thread (as a pool worker would); return a getter for its answer."""
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:  # the test reads what the call ended with
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()

    def answer(limit=BOUND):
        t.join(limit)
        assert not t.is_alive(), "the tool call did not return"
        assert "error" not in out, out
        return out["value"]

    return answer


# --- G1: on the service loop --------------------------------------------------------------------

def test_an_async_tool_runs_on_the_live_service_loop_and_no_client_close_follows(
        registry, tmp_path, service_loop, closes):
    seen = _where(registry, tmp_path, service_loop)
    assert registry.execute("where", {}, ctx=_ctx(tmp_path, service_loop)) == "here"
    assert seen["loop"] is service_loop
    # The service's own provider clients are not closed after a tool (close_this_loop).
    assert closes == []


def test_two_calls_in_a_row_both_run_there_and_the_callers_context_travels(
        registry, tmp_path, service_loop, closes):
    # The neighbour: a second call, and a contextvar set by the caller (the loop sets the call's
    # deadline, origin and card hold this way) is what the handler reads on the service loop.
    seen = _where(registry, tmp_path, service_loop)
    ctx = _ctx(tmp_path, service_loop)
    assert registry.execute("where", {}, ctx=ctx) == "here"
    first = seen["loop"]
    token = _MARK.set("call-2")
    try:
        assert registry.execute("where", {}, ctx=ctx) == "here"
    finally:
        _MARK.reset(token)
    assert first is service_loop and seen["loop"] is service_loop
    assert seen["mark"] == "call-2"
    assert closes == []


# --- G2: the fallback ---------------------------------------------------------------------------

def test_without_a_service_loop_the_tool_runs_on_a_throwaway_loop_and_its_clients_are_closed(
        registry, tmp_path, closes):
    seen = _where(registry, tmp_path, None)
    assert registry.execute("where", {}, ctx=_ctx(tmp_path, None)) == "here"
    assert seen["loop"].is_closed()
    assert closes == [seen["loop"]]


@pytest.mark.parametrize("state", ["closed", "not_running"])
def test_a_closed_or_stopped_loop_falls_back_to_the_throwaway_loop(registry, tmp_path, closes, state):
    dead = asyncio.new_event_loop()
    if state == "closed":
        dead.close()
    try:
        seen = _where(registry, tmp_path, dead)
        assert registry.execute("where", {}, ctx=_ctx(tmp_path, dead)) == "here"
        assert seen["loop"] is not dead and seen["loop"].is_closed()
        assert closes == [seen["loop"]]
    finally:
        if not dead.is_closed():
            dead.close()


# --- the temporary switch -----------------------------------------------------------------------

def test_the_switch_sends_the_tool_back_to_a_throwaway_loop_per_call(
        registry, tmp_path, service_loop, closes, monkeypatch):
    seen = _where(registry, tmp_path, service_loop)
    ctx = _ctx(tmp_path, service_loop)
    monkeypatch.setenv(SWITCH, "1")
    assert registry.execute("where", {}, ctx=ctx) == "here"
    assert seen["loop"] is not service_loop and seen["loop"].is_closed()
    assert closes == [seen["loop"]]
    # Read per call: off again, the next call is on the service loop, no restart.
    monkeypatch.setenv(SWITCH, "0")
    assert registry.execute("where", {}, ctx=ctx) == "here"
    assert seen["loop"] is service_loop
    assert len(closes) == 1


# --- the deadline -------------------------------------------------------------------------------

def _sleeper(registry, name, timeout_sec):
    """A tool that sleeps past any deadline; records where and whether it was cancelled."""
    state = {"started": threading.Event(), "cancelled": threading.Event(), "loop": None}

    async def handler(ctx, **_kw):
        state["loop"] = asyncio.get_running_loop()
        state["started"].set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancel_loop"] = asyncio.get_running_loop()
            state["cancelled"].set()
            raise
        return "slept"

    _register(registry, name, handler, timeout_sec=timeout_sec)
    return state


def test_a_tool_past_its_timeout_is_cancelled_on_the_service_loop_and_the_call_says_timeout(
        registry, tmp_path, service_loop):
    state = _sleeper(registry, "sleeper", timeout_sec=1)
    t0 = time.monotonic()
    result = registry.execute("sleeper", {}, ctx=_ctx(tmp_path, service_loop))
    elapsed = time.monotonic() - t0
    assert result.startswith("⚠️ TOOL_TIMEOUT (sleeper): exceeded 1s limit."), result
    assert state["cancelled"].wait(BOUND), "the handler was never cancelled"
    assert state["cancel_loop"] is service_loop
    assert 0.9 <= elapsed < 1.0 + 2.0, elapsed


def test_the_agent_loops_timeout_cancels_it_there_before_the_registrys_backstop(
        registry, tmp_path, service_loop, monkeypatch):
    # The neighbour: through the agent loop, which owns the deadline. Its wait_for gives up at
    # 1 s and cancels through the call's handle; the registry's own wait would end 2 s later.
    from dpc_client_core.dpc_agent.loop import _execute_with_timeout
    from dpc_client_core.dpc_agent.tools import registry as registry_mod
    # The backstop far away (1 s + 10 s), so the bound below tells the two apart under a loaded
    # full suite too (2.36 s was measured there against a 2 s bound).
    monkeypatch.setattr(registry_mod, "LOOP_GIVES_UP_FIRST_S", 10.0)
    state = _sleeper(registry, "sleeper_in_loop", timeout_sec=1)
    ctx = _ctx(tmp_path, service_loop)
    tc = {"id": "c1", "function": {"name": "sleeper_in_loop", "arguments": "{}"}}
    logs = tmp_path / "logs"
    logs.mkdir()
    t0 = time.monotonic()
    future = asyncio.run_coroutine_threadsafe(
        _execute_with_timeout(registry, tc, logs, 1, ctx=ctx), service_loop)
    out = future.result(BOUND)
    assert out.get("timed_out") is True and "TOOL_TIMEOUT" in out["result"], out
    assert state["cancelled"].wait(1.0), "not cancelled when the loop gave up"
    assert state["cancel_loop"] is service_loop
    assert time.monotonic() - t0 < 1.0 + 5.0  # well before the backstop (1 s + 10 s)


def test_a_kill_of_the_waiting_turn_cancels_the_tool_on_the_service_loop_at_once(
        registry, tmp_path, service_loop):
    from dpc_client_core.dpc_agent.loop import _execute_with_timeout
    state = _sleeper(registry, "sleeper_killed", timeout_sec=60)
    ctx = _ctx(tmp_path, service_loop)
    tc = {"id": "c1", "function": {"name": "sleeper_killed", "arguments": "{}"}}
    logs = tmp_path / "logs"
    logs.mkdir()
    future = asyncio.run_coroutine_threadsafe(
        _execute_with_timeout(registry, tc, logs, 60, ctx=ctx), service_loop)
    assert state["started"].wait(BOUND)
    future.cancel()  # what _chat_unless_killed does to the await on a Kill
    assert state["cancelled"].wait(1.0), "the tool ran on after the Kill"
    assert state["cancel_loop"] is service_loop


def test_a_timeout_error_raised_by_the_handler_itself_is_a_tool_error_not_the_calls_timeout(
        registry, tmp_path, service_loop):
    # asyncio's TimeoutError is the builtin one, as is the wait's: the handler's own is reported
    # as before (TOOL_ERROR), not as the call running out of time.
    async def handler(ctx, **_kw):
        await asyncio.wait_for(asyncio.sleep(10), 0.05)

    _register(registry, "own_timeout", handler)
    result = registry.execute("own_timeout", {}, ctx=_ctx(tmp_path, service_loop))
    assert result.startswith("⚠️ TOOL_ERROR (own_timeout): TimeoutError"), result


# --- Whisper twice from a tool (the 2026-12-12 defect) ------------------------------------------

def _whisper(monkeypatch, idle_s):
    from dpc_client_core.providers.whisper_provider import LocalWhisperProvider
    p = LocalWhisperProvider("w", {"type": "local_whisper", "device": "cpu", "idle_unload_s": idle_s})
    p.unloads = 0

    def load():
        p.pipeline = object()
        p.model_loaded = True

    def unload():
        p.unloads += 1
        p.pipeline = None
        p.model_loaded = False

    async def run(path, **_kw):
        return {"text": path}

    monkeypatch.setattr(p, "_load_model", load)
    monkeypatch.setattr(p, "_unload_model", unload)
    monkeypatch.setattr(p, "_transcribe_loaded", run)
    return p


def _whisper_tool(registry, p):
    async def handler(ctx, path: str = ""):
        return json.dumps(await p.transcribe(path))

    registry.register(ToolEntry(
        name="transcribe_like",
        schema={"name": "transcribe_like", "description": "",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
        handler=handler,
    ))


def _eventually(predicate, limit):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_whisper_twice_from_a_tool_both_answer_and_the_idle_model_unloads_on_the_service_loop(
        registry, tmp_path, service_loop, monkeypatch):
    from dpc_client_core.managers import llama_server_supervisor as sup
    monkeypatch.setattr(sup, "_OWNER_LOOP", None)  # the registry alone puts it on the service loop
    p = _whisper(monkeypatch, idle_s=0.1)
    _whisper_tool(registry, p)
    ctx = _ctx(tmp_path, service_loop)
    assert json.loads(registry.execute("transcribe_like", {"path": "one"}, ctx=ctx)) == {"text": "one"}
    assert json.loads(registry.execute("transcribe_like", {"path": "two"}, ctx=ctx)) == {"text": "two"}
    assert p._active_transcriptions == 0
    assert _eventually(lambda: p.unloads == 1 and not p.model_loaded, BOUND)


def test_on_the_old_path_the_same_two_calls_leave_a_model_that_never_unloads(
        registry, tmp_path, service_loop, monkeypatch):
    # The neighbour, through the switch: the idle timer dies with each throwaway loop.
    from dpc_client_core.managers import llama_server_supervisor as sup
    monkeypatch.setattr(sup, "_OWNER_LOOP", None)
    monkeypatch.setenv(SWITCH, "1")
    p = _whisper(monkeypatch, idle_s=0.1)
    _whisper_tool(registry, p)
    ctx = _ctx(tmp_path, service_loop)
    assert json.loads(registry.execute("transcribe_like", {"path": "one"}, ctx=ctx)) == {"text": "one"}
    assert json.loads(registry.execute("transcribe_like", {"path": "two"}, ctx=ctx)) == {"text": "two"}
    time.sleep(0.5)  # five idle periods
    assert p.unloads == 0 and p.model_loaded


# --- a peer's answer, set from the service loop -------------------------------------------------

PEER_WAIT_S = 2.0


def _awaits_a_peer(registry):
    """A tool that makes a future and waits for it, as request_inference_from_peer does
    (p2p_coordinator.py); the answer is set on the service loop, as inference_handler.py does."""
    box = {"ready": threading.Event()}

    async def handler(ctx, **_kw):
        box["future"] = asyncio.Future()
        box["ready"].set()
        t0 = time.monotonic()
        try:
            answer = await asyncio.wait_for(box["future"], timeout=PEER_WAIT_S)
        except TimeoutError:
            answer = "timeout"
        return json.dumps({"answer": answer, "after": time.monotonic() - t0})

    _register(registry, "asks_a_peer", handler)
    return box


def _peer_answers(registry, tmp_path, service_loop):
    box = _awaits_a_peer(registry)
    answer = _in_a_thread(lambda: registry.execute("asks_a_peer", {}, ctx=_ctx(tmp_path, service_loop)))
    assert box["ready"].wait(BOUND)
    time.sleep(0.1)  # the peer takes a moment

    def settle():
        if not box["future"].done():
            box["future"].set_result("from the peer")

    service_loop.call_soon_threadsafe(settle)
    return json.loads(answer(PEER_WAIT_S + BOUND))


def test_a_peers_answer_set_on_the_service_loop_wakes_the_tool_at_once(registry, tmp_path, service_loop):
    out = _peer_answers(registry, tmp_path, service_loop)
    assert out["answer"] == "from the peer"
    assert out["after"] < PEER_WAIT_S / 2, out


def test_on_the_old_path_the_same_answer_wakes_the_tool_only_at_its_timeout(
        registry, tmp_path, service_loop, monkeypatch):
    # The neighbour, through the switch: the future belongs to the throwaway loop, the service
    # loop's set_result does not wake it, and the tool sleeps out its whole wait.
    monkeypatch.setenv(SWITCH, "1")
    out = _peer_answers(registry, tmp_path, service_loop)
    assert out["after"] >= PEER_WAIT_S - 0.1, out
