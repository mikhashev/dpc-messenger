"""Slice 4: `compaction_provider` (`dpc_agent/context.py` + `loop.py`) borrows from Strata
via a single `a_card_borrow()` for all old large tool results in a compaction batch, shares
`MAX_CARD_BORROWS_PER_TURN`, falls back cleanly to ADR-033 deterministic truncation on budget
exhaustion/swap-off/error, and stops cleanly without reloading Strata on user Stop.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import context as ctx_mod
from dpc_client_core.dpc_agent import loop as loop_mod
from dpc_client_core.dpc_agent.context import (
    CompactionState,
    _KEEP_ASIS_CHARS,
    apply_compaction,
)
from dpc_client_core.dpc_agent.retrieval import factory as retrieval_factory
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import (
    LlamaServerSupervisor,
    card_held_for,
    current_card_hold,
    leave_card_queue,
)
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from dpc_client_core.settings import Settings

from tests.test_a_request_holds_the_card_from_its_first_round_to_its_last import (
    _agent,
    _alive,
    _Engine,
    _in_line,
    _QueryingManager,
    _tool,
    _until,
    _untouched,
)
from tests.test_one_local_engine_holds_the_card import _llama, _strata, card  # noqa: F401

A, B = "strata compaction agent", "compaction summarizer alias"


@pytest.fixture
def settings(tmp_path):
    return Settings(tmp_path / "dpc-home-settings")


@pytest.fixture(autouse=True)
def swap_on(settings, tmp_path, monkeypatch):
    settings.set_local_engine_swap(True, 60, 0)
    base_mod.bind_local_engine_settings(settings)
    monkeypatch.setattr(base_mod, "_LAST_SWAP", None)
    monkeypatch.setattr(base_mod, "_SWAP_POLL_S", 0.005)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(retrieval_factory, "_derive_embedding_metadata", lambda cfg: ("BAAI/bge-m3", 1024))
    yield
    base_mod.bind_local_engine_settings(None)
    base_mod.bind_owner_loop(None)
    assert base_mod._CARD_QUEUE == [], "a place outlived what it was taken for"
    assert base_mod._CARD_HOLDS == {}, "a hold outlived what it was taken for"


@pytest.fixture(autouse=True)
def no_full_collection_after_a_tool_call(monkeypatch):
    """The loop runs `gc.collect()` on the event loop after each tool call. Late in a full run of
    the suite one takes seconds, and nine rounds of it use up a test's whole budget."""
    monkeypatch.setattr(loop_mod, "gc", SimpleNamespace(collect=lambda: 0))


@pytest.fixture
def swaps(monkeypatch):
    said = []
    real = LlamaServerSupervisor._note_swap

    def noting(self, holder, *args, **kwargs):
        said.append((holder.alias, self.alias))
        real(self, holder, *args, **kwargs)

    monkeypatch.setattr(LlamaServerSupervisor, "_note_swap", noting)
    return said


class _TurnEngine(_Engine):
    def __init__(self, supervisor, *, rounds=10, tool="big_tool", high_from=9, high_tokens=72000):
        super().__init__(supervisor, rounds=rounds, tool=tool)
        self.high_from = high_from
        self.high_tokens = high_tokens
        self.hold_borrows_per_round = []

    async def generate_with_tools(self, messages, tools, system=None, on_chunk=None,
                                  conversation_id=None, **_):
        out = await super().generate_with_tools(
            messages, tools, system=system, on_chunk=on_chunk, conversation_id=conversation_id,
        )
        hold = current_card_hold()
        self.hold_borrows_per_round.append(hold.borrows_used if hold is not None else None)
        if self.round >= self.high_from:
            out["usage"] = {"prompt_tokens": self.high_tokens, "completion_tokens": 1, "total_tokens": self.high_tokens + 1}
        return out


class _CompactorEngine(_Engine):
    def __init__(self, supervisor, reply="Compact summary note."):
        super().__init__(supervisor)
        self.calls = 0
        self.completed = 0
        self.reply = reply
        self.fail_with = None
        self.during = None

    async def generate_response(self, prompt, **_):
        self.calls += 1
        idx = self.calls
        await self.supervisor.ensure_running()
        async with self.supervisor.call_slot():
            if self.in_the_call is not None:
                await self.in_the_call()
            if self.during is not None:
                await self.during(idx)
            if self.fail_with is not None:
                raise self.fail_with
            self.completed += 1
            return self.reply


def _compaction_pair(tmp_path, rounds=10, tool="big_tool"):
    a = _strata(tmp_path / "a", A)
    b = _llama(B)
    b.EXCLUSIVE_ON_THE_CARD = True
    _ACTIVE_SUPERVISORS[A], _ACTIVE_SUPERVISORS[B] = a, b
    turn_engine = _TurnEngine(a, rounds=rounds, tool=tool)
    compactor = _CompactorEngine(b)
    manager = _QueryingManager({A: turn_engine, B: compactor})
    return a, b, turn_engine, compactor, manager


def _big_messages(n_rounds=9, chars=8000):
    msgs = []
    for r in range(n_rounds):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"t{r}"}]})
        msgs.append({"role": "tool", "tool_call_id": f"t{r}", "content": "X" * chars})
    return msgs


def _cfg(provider=B):
    return {
        "compaction_enabled": True,
        "compaction_provider": provider,
        "compaction_threshold": 0.70,
        "context_window": 100000,
    }


@pytest.mark.asyncio
async def test_midturn_compaction_borrows_once_for_entire_batch_and_returns_strata(tmp_path, monkeypatch, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=10, tool="big_tool")
    await a.ensure_running()
    monkeypatch.setattr(loop_mod, "load_agent_config", lambda _name: _cfg(B))

    agent = _agent(tmp_path, manager, provider_alias=A)
    _tool(agent, "big_tool", lambda ctx, n=0: f"result-{n}: " + ("Z" * 8000))

    answer = await asyncio.wait_for(agent.process("work", "chat", message_source="ui"), 30)

    assert answer == "the answer"
    assert compactor.calls == 3 and compactor.completed == 3
    assert swaps == [(A, B), (B, A)], "all 3 old large tool results must share one single card borrow"
    assert turn_engine.hold_borrows_per_round[-1] == 1
    assert _alive(a) and not _alive(b)


@pytest.mark.asyncio
async def test_compaction_shares_borrow_budget_and_falls_back_cleanly(tmp_path, swaps):
    a, b, _turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=1)
    await a.ensure_running()

    notes = []
    st_below = CompactionState({"compaction_enabled": True, "compaction_provider": B, "context_window": 1000})
    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        hold.borrows_used = base_mod.MAX_CARD_BORROWS_PER_TURN
        out_below = await apply_compaction(
            _big_messages(20, chars=_KEEP_ASIS_CHARS + 500),
            state=st_below,
            last_prompt_tokens=820,
            llm_manager=manager,
            notify=notes.append,
            round_idx=2,
        )

    assert swaps == []
    _untouched(a)
    assert not _alive(b)
    assert compactor.completed == 0
    assert st_below.fail_streak == 1
    assert len(notes) == 1 and "CardHeldError" in notes[0]
    kept_below = [m for m in out_below if m.get("role") == "tool" and not m.get("_compacted")]
    assert len(kept_below) == 12

    st_pressure = CompactionState({"compaction_enabled": True, "compaction_provider": B, "context_window": 1000})
    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        hold.borrows_used = base_mod.MAX_CARD_BORROWS_PER_TURN
        out_pressure = await apply_compaction(
            _big_messages(20, chars=_KEEP_ASIS_CHARS + 500),
            state=st_pressure,
            last_prompt_tokens=960,
            llm_manager=manager,
            notify=notes.append,
            round_idx=3,
        )

    assert swaps == []
    _untouched(a)
    assert st_pressure.fail_streak == 1
    kept_pressure = [m for m in out_pressure if m.get("role") == "tool" and not m.get("_compacted")]
    assert len(kept_pressure) == 4


@pytest.mark.asyncio
async def test_swap_off_falls_back_to_deterministic_truncation_leaving_strata_untouched(tmp_path, settings, swaps):
    settings.set_local_engine_swap(False, 60, 0)
    a, b, _turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=1)
    await a.ensure_running()

    st = CompactionState({"compaction_enabled": True, "compaction_provider": B, "context_window": 1000})
    notes = []
    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat"):
        out = await apply_compaction(
            _big_messages(20, chars=_KEEP_ASIS_CHARS + 500),
            state=st,
            last_prompt_tokens=820,
            llm_manager=manager,
            notify=notes.append,
            round_idx=2,
        )

    assert swaps == []
    _untouched(a)
    assert not _alive(b)
    assert compactor.completed == 0
    assert st.fail_streak == 1 and len(notes) == 1
    assert any(m.get("_compacted") for m in out)


@pytest.mark.asyncio
async def test_same_alias_compactor_reuses_strata_without_borrowing(tmp_path, swaps):
    a = _strata(tmp_path / "a", A)
    _ACTIVE_SUPERVISORS[A] = a
    same_engine = _CompactorEngine(a, reply="Summary on Strata itself.")
    manager = _QueryingManager({A: same_engine})
    await a.ensure_running()

    st = CompactionState(_cfg(A))
    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        out = await apply_compaction(
            _big_messages(9, chars=8000),
            state=st,
            last_prompt_tokens=72000,
            llm_manager=manager,
            round_idx=10,
        )
        assert hold.borrows_used == 0

    assert same_engine.calls == 3 and same_engine.completed == 3
    assert swaps == []
    _untouched(a)
    compacted_tools = [m for m in out if m.get("role") == "tool" and m.get("_compacted")]
    assert len(compacted_tools) == 3
    assert all(m["content"] == "Summary on Strata itself." for m in compacted_tools)


@pytest.mark.asyncio
async def test_timeout_after_strata_unload_restores_strata_and_counts_borrow(tmp_path, monkeypatch, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=10, tool="big_tool")
    compactor.fail_with = asyncio.TimeoutError("compactor timed out")
    await a.ensure_running()
    monkeypatch.setattr(loop_mod, "load_agent_config", lambda _name: _cfg(B))

    agent = _agent(tmp_path, manager, provider_alias=A)
    _tool(agent, "big_tool", lambda ctx, n=0: f"result-{n}: " + ("Z" * 8000))
    progress = []

    answer = await asyncio.wait_for(
        agent.process("work", "chat", message_source="ui",
                      emit_progress=lambda msg, *a_, **kw: progress.append(str(msg))),
        30,
    )

    assert answer == "the answer"
    assert compactor.calls == 1 and compactor.completed == 0
    assert swaps == [(A, B), (B, A)]
    assert turn_engine.hold_borrows_per_round[-1] == 1
    assert _alive(a) and not _alive(b)
    assert any("Compaction failed" in m for m in progress)


@pytest.mark.asyncio
async def test_stop_while_waiting_in_card_queue_for_compaction_ends_stopped_without_reload(
    tmp_path, monkeypatch, swaps,
):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=11, tool="big_tool")
    monkeypatch.setattr(loop_mod, "load_agent_config", lambda _name: _cfg(B))
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    _tool(agent, "big_tool", lambda ctx, n=0: f"result-{n}: " + ("Z" * 8000))
    stop = asyncio.Event()
    progress = []
    held_slot = None

    async def hold_card_after_round_9():
        nonlocal held_slot
        # Round 9 is the last round before compaction runs in round 10. Enter an extra
        # slot on `a` so compaction's swap must wait in `_CARD_QUEUE` (`_in_line() == [B]`).
        slot = a.call_slot()
        await slot.__aenter__()
        held_slot = slot

    turn_engine.before_round[9] = hold_card_after_round_9
    started = time.monotonic()
    turn = asyncio.ensure_future(
        asyncio.wait_for(
            agent.process("work", "chat", message_source="ui", stop_event=stop,
                          emit_progress=lambda msg, *a_, **kw: progress.append(str(msg))),
            30,
        )
    )
    try:
        try:
            # 9 tool rounds precede compaction in round 10: the 30 s budget of `turn` and
            # the other multi-round tests in this file, not `_until`'s 10 s default.
            await _until(lambda: _in_line() == [B], timeout=30.0)
        except TimeoutError:
            # Elapsed time, not the pool queue: a queued call at the moment of the timeout
            # read as a starved pool once, while the turn was only slow.
            raise AssertionError(
                f"compaction's swap never queued: turn round={turn_engine.round}, "
                f"in line={_in_line()}, holds={ {k: len(v) for k, v in base_mod._CARD_HOLDS.items()} }, "
                f"elapsed={time.monotonic() - started:.1f}s, "
                f"turn done={turn.done()}"
            ) from None

        stop.set()
        leave_card_queue("chat")
        answer = await turn

        assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
        assert swaps == []
        assert compactor.completed == 0
        assert not any("Compaction failed" in m for m in progress)
        if held_slot is not None:
            slot, held_slot = held_slot, None
            await slot.__aexit__(None, None, None)
        _untouched(a)
    finally:
        if not turn.done():
            stop.set()
            leave_card_queue("chat")
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        if held_slot is not None:
            slot, held_slot = held_slot, None
            await slot.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_stop_mid_compaction_batch_skips_remaining_results_and_skips_strata_reload(
    tmp_path, monkeypatch, swaps,
):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=11, tool="big_tool")
    monkeypatch.setattr(loop_mod, "load_agent_config", lambda _name: _cfg(B))
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    _tool(agent, "big_tool", lambda ctx, n=0: f"result-{n}: " + ("Z" * 8000))
    stop = asyncio.Event()
    progress = []

    async def stop_during_first_summary(call_idx):
        if call_idx == 1:
            stop.set()
            leave_card_queue("chat")

    compactor.during = stop_during_first_summary

    answer = await asyncio.wait_for(
        agent.process("work", "chat", message_source="ui", stop_event=stop,
                      emit_progress=lambda msg, *a_, **kw: progress.append(str(msg))),
        30,
    )

    assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
    assert compactor.completed == 1, "remaining 2 large results must not run after Stop"
    assert swaps == [(A, B)] and _alive(b) and not _alive(a), "Strata must not reload after Stop"
    assert not any("Compaction failed" in m for m in progress)
    await b.stop()


@pytest.mark.asyncio
async def test_stop_event_only_mid_compaction_borrow_skips_strata_reload(
    tmp_path, monkeypatch, swaps,
):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, turn_engine, compactor, manager = _compaction_pair(tmp_path, rounds=11, tool="big_tool")
    monkeypatch.setattr(loop_mod, "load_agent_config", lambda _name: _cfg(B))
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    _tool(agent, "big_tool", lambda ctx, n=0: f"result-{n}: " + ("Z" * 8000))
    stop = asyncio.Event()
    progress = []

    async def stop_event_during_first_summary(call_idx):
        if call_idx == 1:
            stop.set()  # no leave_card_queue(): simulates Stop via stop_event alone

    compactor.during = stop_event_during_first_summary

    answer = await asyncio.wait_for(
        agent.process("work", "chat", message_source="ui", stop_event=stop,
                      emit_progress=lambda msg, *a_, **kw: progress.append(str(msg))),
        30,
    )

    assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
    assert compactor.completed == 1, "remaining 2 large results must not run after stop_event"
    assert swaps == [(A, B)] and _alive(b) and not _alive(a), "Strata must not reload for closing call"
    assert not any("Compaction failed" in m for m in progress)
    await b.stop()
