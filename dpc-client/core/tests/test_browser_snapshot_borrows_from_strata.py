"""Slice 3: `snapshot_summarize_provider` in `dpc_agent/tools/browser.py` borrows
from Strata via `a_card_borrow()` and falls back to Phase 1 line truncation
(preserving actionable `[@eN]` refs) when a borrow is refused, the turn's
borrow budget is spent, swap is off, or the turn is stopped.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.retrieval import factory as retrieval_factory
from dpc_client_core.dpc_agent.tools import browser as browser_mod
from dpc_client_core.dpc_agent.tools.registry import ToolContext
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
    _finish,
    _in_line,
    _QueryingManager,
    _tool,
    _until,
    _untouched,
)
from tests.test_one_local_engine_holds_the_card import _llama, _strata, card  # noqa: F401

A, B = "strata browser agent", "snapshot summarizer alias"

OVERSIZED_SNAPSHOT = (
    "heading 'Catalog'\n"
    + ("paragraph: product description filler line for summarization\n" * 60)
    + "button 'Buy now' [@e1]\n"
    + "link 'Next page' [@e2]\n"
)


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


@pytest.fixture
def swaps(monkeypatch):
    said = []
    real = LlamaServerSupervisor._note_swap

    def noting(self, holder, *args, **kwargs):
        said.append((holder.alias, self.alias))
        real(self, holder, *args, **kwargs)

    monkeypatch.setattr(LlamaServerSupervisor, "_note_swap", noting)
    return said


class _SummarizerEngine(_Engine):
    def __init__(self, supervisor, reply="Concise page summary."):
        super().__init__(supervisor)
        self.calls = 0
        self.completed = 0
        self.reply = reply

    async def generate_response(self, prompt, **_):
        self.calls += 1
        await self.supervisor.ensure_running()
        async with self.supervisor.call_slot():
            if self.in_the_call is not None:
                await self.in_the_call()
            self.completed += 1
            return self.reply


def _snapshot_pair(tmp_path, rounds=2, tool="snap"):
    a = _strata(tmp_path / "a", A)
    b = _llama(B)
    b.EXCLUSIVE_ON_THE_CARD = True
    _ACTIVE_SUPERVISORS[A], _ACTIVE_SUPERVISORS[B] = a, b
    turn_engine = _Engine(a, rounds=rounds, tool=tool)
    summarizer = _SummarizerEngine(b)
    manager = _QueryingManager({A: turn_engine, B: summarizer})
    return a, b, turn_engine, summarizer, manager


@pytest.mark.asyncio
async def test_oversized_snapshot_borrows_from_strata_and_returns_it(tmp_path, monkeypatch, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, _turn_engine, summarizer, manager = _snapshot_pair(tmp_path, rounds=2, tool="snap")
    await a.ensure_running()
    monkeypatch.setattr(browser_mod, "_load_agent_summarize_config", lambda _id: (B, 200, None))

    agent = _agent(tmp_path, manager, provider_alias=A)
    outputs = []
    borrows_during_tool = []

    async def snap(ctx, n=0):
        ctx.dpc_service = SimpleNamespace(llm_manager=manager)
        out = await browser_mod._maybe_summarize_snapshot(OVERSIZED_SNAPSHOT, ctx, agent.agent_root.name)
        outputs.append(out)
        hold = current_card_hold()
        borrows_during_tool.append(hold.borrows_used if hold is not None else None)
        return out

    _tool(agent, "snap", snap)
    answer = await asyncio.wait_for(agent.process("open page", "chat", message_source="ui"), 30)

    assert answer == "the answer"
    assert summarizer.calls == 1 and summarizer.completed == 1
    assert borrows_during_tool == [1]
    assert swaps == [(A, B), (B, A)]
    assert _alive(a) and not _alive(b)
    assert outputs[0].startswith(f"[snapshot summarised by {B}:")
    assert "Concise page summary." in outputs[0]
    assert "[@e1]" in outputs[0] and "[@e2]" in outputs[0]
    await _finish()


@pytest.mark.asyncio
async def test_spent_borrow_budget_falls_back_preserving_actionable_refs(tmp_path, swaps):
    a, b, _turn_engine, summarizer, manager = _snapshot_pair(tmp_path, rounds=1)
    await a.ensure_running()

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        hold.borrows_used = base_mod.MAX_CARD_BORROWS_PER_TURN
        out = await browser_mod._llm_summarize_snapshot(
            OVERSIZED_SNAPSHOT, None, manager, provider_alias=B, max_chars=200,
        )

    assert summarizer.calls == 1 and summarizer.completed == 0
    assert swaps == []
    _untouched(a)
    assert not _alive(b)
    assert "summarised by" not in out
    assert "browser_snapshot(raw=True)" in out
    assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_swap_off_falls_back_preserving_actionable_refs(tmp_path, settings, swaps):
    settings.set_local_engine_swap(False, 60, 0)
    a, b, _turn_engine, summarizer, manager = _snapshot_pair(tmp_path, rounds=1)
    await a.ensure_running()

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        out = await browser_mod._llm_summarize_snapshot(
            OVERSIZED_SNAPSHOT, None, manager, provider_alias=B, max_chars=200,
        )
        assert hold.borrows_used == 0

    assert summarizer.calls == 1 and summarizer.completed == 0
    assert swaps == []
    _untouched(a)
    assert not _alive(b)
    assert "summarised by" not in out
    assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_same_alias_summarizer_reuses_strata_without_borrowing(tmp_path, swaps):
    a = _strata(tmp_path / "a", A)
    _ACTIVE_SUPERVISORS[A] = a
    same_engine = _SummarizerEngine(a, reply="Summary by Strata itself.")
    manager = _QueryingManager({A: same_engine})
    await a.ensure_running()

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        out = await browser_mod._llm_summarize_snapshot(
            OVERSIZED_SNAPSHOT, None, manager, provider_alias=A, max_chars=200,
        )
        assert hold.borrows_used == 0

    assert same_engine.calls == 1
    assert swaps == []
    _untouched(a)
    assert out.startswith(f"[snapshot summarised by {A}:")
    assert "Summary by Strata itself." in out
    assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_stopped_turn_skips_summarizer_and_preserves_refs(tmp_path, swaps):
    a, b, _turn_engine, summarizer, manager = _snapshot_pair(tmp_path, rounds=1)
    await a.ensure_running()

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        hold.taken_out = True
        out_hold = await browser_mod._llm_summarize_snapshot(
            OVERSIZED_SNAPSHOT, None, manager, provider_alias=B, max_chars=200,
        )

    stop_event = asyncio.Event()
    stop_event.set()
    ctx = ToolContext(agent_root=tmp_path / "agent_root")
    ctx.turn_stop_event = stop_event
    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat"):
        out_event = await browser_mod._llm_summarize_snapshot(
            OVERSIZED_SNAPSHOT, None, manager, provider_alias=B, max_chars=200, ctx=ctx,
        )

    assert summarizer.calls == 0
    assert swaps == []
    _untouched(a)
    assert not _alive(b)
    for out in (out_hold, out_event):
        assert "summarised by" not in out
        assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_stop_while_waiting_for_summarizer_does_not_reload_strata(tmp_path, monkeypatch, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, turn_engine, summarizer, manager = _snapshot_pair(tmp_path, rounds=3, tool="snap")
    monkeypatch.setattr(browser_mod, "_load_agent_summarize_config", lambda _id: (B, 200, None))
    await a.ensure_running()
    slot = a.call_slot()
    await slot.__aenter__()

    agent = _agent(tmp_path, manager, provider_alias=A)
    stop = asyncio.Event()
    snap_outputs = []

    async def snap(ctx, n=0):
        ctx.dpc_service = SimpleNamespace(llm_manager=manager)
        out = await browser_mod._maybe_summarize_snapshot(OVERSIZED_SNAPSHOT, ctx, agent.agent_root.name)
        snap_outputs.append(out)
        return out

    _tool(agent, "snap", snap)
    closing_calls = []
    real_closing = turn_engine.generate_response

    async def counted(prompt, **kwargs):
        closing_calls.append(prompt)
        return await real_closing(prompt, **kwargs)

    turn_engine.generate_response = counted
    turn = asyncio.ensure_future(
        asyncio.wait_for(agent.process("open page", "chat", message_source="ui", stop_event=stop), 20)
    )
    await _until(lambda: _in_line() == [B])

    stop.set()
    leave_card_queue("chat")
    answer = await turn

    assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
    assert turn_engine.round == 1 and closing_calls == []
    assert summarizer.calls == 1 and summarizer.completed == 0  # entered query, queued on ensure_running(), stopped before call_slot
    assert swaps == []
    assert not _alive(b)
    assert len(snap_outputs) == 1
    assert "summarised by" not in snap_outputs[0]
    assert "[@e1]" in snap_outputs[0] and "[@e2]" in snap_outputs[0]
    await slot.__aexit__(None, None, None)
    _untouched(a)


@pytest.mark.asyncio
async def test_generic_summarizer_error_preserves_actionable_refs():
    class _FailingLLM:
        async def query(self, prompt, provider_alias=None):
            raise RuntimeError("boom")

    out = await browser_mod._llm_summarize_snapshot(
        OVERSIZED_SNAPSHOT, None, _FailingLLM(), provider_alias="aux", max_chars=200,
    )
    assert "summarised by" not in out
    assert "browser_snapshot(raw=True)" in out
    assert "[@e1]" in out and "[@e2]" in out
