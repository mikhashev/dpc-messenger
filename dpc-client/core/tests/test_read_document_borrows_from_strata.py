"""Slice 2b: `read_document` borrows once from Strata for all vision pages of a call
and checks Stop between pages (ADR-044 amendment, 2026-12-08).

Covers:
1. Multi-page PDF (`mode="vision"`) on a Strata turn borrows once (`Strata -> Vision -> Strata`)
   for all 3 pages, emits `(1/3)..(3/3)` progress, and leaves Strata running at turn end.
2. User Stop during Page 1 skips Pages 2–3 (`reason="stopped_by_user"`), emits Stop warning,
   and ends the turn `stopped` without reloading Strata.
3. Shared per-turn borrow budget (`MAX_CARD_BORROWS_PER_TURN`): exhausted budget fails vision
   cleanly with the limit message and leaves Strata untouched.
4. Cached pages hit disk cache inside `a_card_borrow()` with zero GPU swaps and zero borrows spent.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.retrieval import factory as retrieval_factory
from dpc_client_core.dpc_agent.tools import document as doc_mod
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import (
    LlamaServerSupervisor,
    card_held_for,
    leave_card_queue,
)
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from dpc_client_core.settings import Settings

from tests.test_a_request_holds_the_card_from_its_first_round_to_its_last import (
    _agent,
    _alive,
    _Engine,
    _Eye,
    _finish,
    _QueryingManager,
    _tool,
    _untouched,
)
from tests.test_one_local_engine_holds_the_card import _llama, _strata, card  # noqa: F401

A, B = "strata doc agent", "doc vision alias"

THREE_PAGE_SCAN_PDF = b"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R 4 0 R 5 0 R] /Count 3 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj
4 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj
5 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj
trailer << /Root 1 0 R /Size 6 >>
%%EOF"""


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


class _DocVision(_Eye):
    during = None

    async def generate_with_vision(self, prompt, images, **_):
        self.looks += 1
        n = self.looks
        await self.supervisor.ensure_running()
        async with self.supervisor.call_slot():
            if self.during is not None:
                await self.during(n)
            return f"Transcription of scanned page #{n}"


def _doc_pair(tmp_path, rounds=2, tool="read_doc"):
    a = _strata(tmp_path / "a", A)
    b = _llama(B)
    b.EXCLUSIVE_ON_THE_CARD = True
    _ACTIVE_SUPERVISORS[A], _ACTIVE_SUPERVISORS[B] = a, b
    blind, eyes = _Engine(a, rounds=rounds, tool=tool), _DocVision(b)
    manager = _QueryingManager({A: blind, B: eyes})
    manager.vision_provider = B
    return a, b, blind, eyes, manager


@pytest.mark.asyncio
async def test_multi_page_pdf_vision_on_strata_uses_one_borrow_and_returns(tmp_path, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, _blind, eyes, manager = _doc_pair(tmp_path, rounds=2)
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    agent.agent_root.mkdir(parents=True, exist_ok=True)
    (agent.agent_root / "scan.pdf").write_bytes(THREE_PAGE_SCAN_PDF)
    outputs = []
    progress = []

    async def read_doc(ctx, n=0):
        ctx.dpc_service = SimpleNamespace(llm_manager=manager)
        out = await doc_mod.read_document(ctx, "scan.pdf", pages="1-3", mode="vision", max_vision_pages=3)
        outputs.append(json.loads(out))
        return out

    _tool(agent, "read_doc", read_doc)
    answer = await asyncio.wait_for(
        agent.process("read scan.pdf", "chat", message_source="ui",
                      emit_progress=lambda msg, *a_, **kw: progress.append(str(msg))),
        30,
    )

    assert answer == "the answer"
    assert eyes.looks == 3
    assert swaps == [(A, B), (B, A)], "all 3 vision pages must share one single card borrow"
    assert _alive(a) and not _alive(b)
    doc_out = outputs[0]
    assert [p["route"] for p in doc_out["per_page"]] == ["vision", "vision", "vision"]
    assert all(f"({i}/3)" in "\n".join(progress) for i in (1, 2, 3))
    await _finish()


@pytest.mark.asyncio
async def test_stop_mid_document_skips_remaining_pages_and_skips_strata_reload(tmp_path, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, _blind, eyes, manager = _doc_pair(tmp_path, rounds=2)
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    agent.agent_root.mkdir(parents=True, exist_ok=True)
    (agent.agent_root / "scan.pdf").write_bytes(THREE_PAGE_SCAN_PDF)
    stop = asyncio.Event()
    outputs = []

    async def press_stop_on_page_1(page_idx):
        if page_idx == 1:
            stop.set()
            leave_card_queue("chat")

    eyes.during = press_stop_on_page_1

    async def read_doc(ctx, n=0):
        ctx.dpc_service = SimpleNamespace(llm_manager=manager)
        out = await doc_mod.read_document(ctx, "scan.pdf", pages="1-3", mode="vision", max_vision_pages=3)
        outputs.append(json.loads(out))
        return out

    _tool(agent, "read_doc", read_doc)
    answer = await asyncio.wait_for(
        agent.process("read scan.pdf", "chat", message_source="ui", stop_event=stop),
        30,
    )

    assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
    assert eyes.looks == 1, "remaining pages must not run after Stop"
    assert swaps == [(A, B)] and _alive(b) and not _alive(a)
    pages = outputs[0]["per_page"]
    assert pages[0]["route"] == "vision"
    assert pages[1]["reason"] == "stopped_by_user" and pages[2]["reason"] == "stopped_by_user"
    assert any("Stopped by user" in w for w in outputs[0]["warnings"])
    await b.stop()
    await _finish()


@pytest.mark.asyncio
async def test_read_document_shares_borrow_budget_with_other_borrows(tmp_path, swaps):
    a, _b, _blind, eyes, manager = _doc_pair(tmp_path, rounds=1)
    await a.ensure_running()
    root = tmp_path / "agent_root"
    root.mkdir(parents=True, exist_ok=True)
    (root / "scan.pdf").write_bytes(THREE_PAGE_SCAN_PDF)
    ctx = ToolContext(agent_root=root, dpc_service=SimpleNamespace(llm_manager=manager))

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        hold.borrows_used = base_mod.MAX_CARD_BORROWS_PER_TURN
        out = json.loads(await doc_mod.read_document(ctx, "scan.pdf", pages="1", mode="vision", max_vision_pages=1))

    assert eyes.looks == 1
    assert swaps == []
    _untouched(a)
    assert out["per_page"][0]["route"] == "vision_failed"
    assert f"limit of {base_mod.MAX_CARD_BORROWS_PER_TURN} card borrow(s)" in out["per_page"][0]["error"]


@pytest.mark.asyncio
async def test_cached_document_pages_never_borrow_gpu(tmp_path, swaps):
    a, b, _blind, eyes, manager = _doc_pair(tmp_path, rounds=1)
    root = tmp_path / "agent_root"
    root.mkdir(parents=True, exist_ok=True)
    (root / "scan.pdf").write_bytes(THREE_PAGE_SCAN_PDF)
    ctx = ToolContext(agent_root=root, dpc_service=SimpleNamespace(llm_manager=manager))

    # Populate disk cache without Strata on the card first.
    first = json.loads(await doc_mod.read_document(ctx, "scan.pdf", pages="1-3", mode="vision", max_vision_pages=3))
    assert [p["route"] for p in first["per_page"]] == ["vision", "vision", "vision"]
    assert eyes.looks == 3
    await b.stop()
    swaps.clear()

    # Now Strata holds the card in a fresh turn: cached pages must not trigger any GPU swap or borrow.
    await a.ensure_running()
    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        second = json.loads(await doc_mod.read_document(ctx, "scan.pdf", pages="1-3", mode="vision", max_vision_pages=3))
        assert hold.borrows_used == 0

    assert all(p.get("cached") is True for p in second["per_page"])
    assert eyes.looks == 3 and swaps == []
    _untouched(a)
