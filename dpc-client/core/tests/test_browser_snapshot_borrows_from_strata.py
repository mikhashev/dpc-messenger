"""Slice 3 (option b): `snapshot_summarize_provider` in `dpc_agent/tools/browser.py`
never swaps the GPU card out from under a running turn (`a_background_call("snapshot_summarize")`).
When the summarizer model is already on the card (same model or already warm) it summarizes as
usual; otherwise it skips immediately and returns Phase 1 line truncation with an explicit
reason notice for the agent and all clickable `[@eN]` refs preserved.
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
)
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from dpc_client_core.settings import Settings

from tests.test_a_request_holds_the_card_from_its_first_round_to_its_last import (
    _agent,
    _alive,
    _Engine,
    _finish,
    _QueryingManager,
    _tool,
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
    base_mod._LAST_BACKGROUND_SKIP.clear()
    settings.set_local_engine_swap(True, 60, 0)
    base_mod.bind_local_engine_settings(settings)
    monkeypatch.setattr(base_mod, "_LAST_SWAP", None)
    monkeypatch.setattr(base_mod, "_SWAP_POLL_S", 0.005)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(retrieval_factory, "_derive_embedding_metadata", lambda cfg: ("BAAI/bge-m3", 1024))
    yield
    base_mod._LAST_BACKGROUND_SKIP.clear()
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
async def test_unloaded_summarizer_on_strata_skips_borrow_and_explains_truncation(
    tmp_path, monkeypatch, swaps,
):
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
    assert summarizer.completed == 0
    assert borrows_during_tool == [0]
    assert swaps == []
    assert _alive(a) and not _alive(b)
    out = outputs[0]
    assert "summarised by" not in out
    assert "Page snapshot truncated to" in out
    assert "not loaded on the GPU" in out
    assert "~35 s" in out
    assert "All clickable refs are kept" in out
    assert "scroll" in out
    assert "[@e1]" in out and "[@e2]" in out
    await _finish()


@pytest.mark.asyncio
async def test_same_alias_summarizer_on_strata_summarizes_as_before(tmp_path, monkeypatch, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a = _strata(tmp_path / "a", A)
    _ACTIVE_SUPERVISORS[A] = a

    class _TurnAndSameSummarizer(_Engine):
        reply = "Summary by Strata itself."

        async def generate_response(self, prompt, **_):
            await self.supervisor.ensure_running()
            async with self.supervisor.call_slot():
                return self.reply

    same_engine = _TurnAndSameSummarizer(a, rounds=2, tool="snap")
    manager = _QueryingManager({A: same_engine})
    await a.ensure_running()
    monkeypatch.setattr(browser_mod, "_load_agent_summarize_config", lambda _id: (A, 200, None))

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
    assert swaps == []
    assert borrows_during_tool == [0]
    assert _alive(a)
    assert outputs[0].startswith(f"[snapshot summarised by {A}:")
    assert "Summary by Strata itself." in outputs[0]
    assert "[@e1]" in outputs[0] and "[@e2]" in outputs[0]
    await _finish()


@pytest.mark.asyncio
async def test_already_loaded_local_summarizer_runs_without_swap(tmp_path, swaps):
    b = _llama(B)
    b.EXCLUSIVE_ON_THE_CARD = True
    _ACTIVE_SUPERVISORS[B] = b
    summarizer = _SummarizerEngine(b, reply="Warm summarizer output.")
    manager = _QueryingManager({B: summarizer})
    await b.ensure_running()

    out = await browser_mod._llm_summarize_snapshot(
        OVERSIZED_SNAPSHOT, None, manager, provider_alias=B, max_chars=200,
    )

    assert summarizer.completed == 1
    assert swaps == []
    _untouched(b)
    assert out.startswith(f"[snapshot summarised by {B}:")
    assert "Warm summarizer output." in out
    assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_swap_off_with_strata_on_card_falls_back_with_notice_and_refs(tmp_path, settings, swaps):
    settings.set_local_engine_swap(False, 60, 0)
    a, b, _turn_engine, summarizer, manager = _snapshot_pair(tmp_path, rounds=1)
    await a.ensure_running()

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        out = await browser_mod._llm_summarize_snapshot(
            OVERSIZED_SNAPSHOT, None, manager, provider_alias=B, max_chars=200,
        )
        assert hold.borrows_used == 0

    assert summarizer.completed == 0
    assert swaps == []
    _untouched(a)
    assert not _alive(b)
    assert "Page snapshot truncated to" in out
    assert "not loaded on the GPU" in out
    assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_stopped_turn_skips_summarizer_with_stop_reason_and_preserves_refs(tmp_path, swaps):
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
        assert "stopped by user" in out
        assert "[@e1]" in out and "[@e2]" in out


@pytest.mark.asyncio
async def test_timeout_empty_and_generic_error_state_real_reason_and_preserve_refs(monkeypatch):
    monkeypatch.setattr(browser_mod, "SNAPSHOT_SUMMARIZE_TIMEOUT_SEC", 0.05)

    class _SlowLLM:
        async def query(self, prompt, provider_alias=None):
            await asyncio.sleep(5)

    class _EmptyLLM:
        async def query(self, prompt, provider_alias=None):
            return "   "

    class _FailingLLM:
        async def query(self, prompt, provider_alias=None):
            raise RuntimeError("boom")

    out_timeout = await browser_mod._llm_summarize_snapshot(
        OVERSIZED_SNAPSHOT, None, _SlowLLM(), provider_alias="aux", max_chars=200,
    )
    out_empty = await browser_mod._llm_summarize_snapshot(
        OVERSIZED_SNAPSHOT, None, _EmptyLLM(), provider_alias="aux", max_chars=200,
    )
    out_error = await browser_mod._llm_summarize_snapshot(
        OVERSIZED_SNAPSHOT, None, _FailingLLM(), provider_alias="aux", max_chars=200,
    )

    assert "timed out" in out_timeout
    assert "empty response" in out_empty
    assert "RuntimeError" in out_error
    for out in (out_timeout, out_empty, out_error):
        assert "summarised by" not in out
        assert "Page snapshot truncated to" in out
        assert "[@e1]" in out and "[@e2]" in out
