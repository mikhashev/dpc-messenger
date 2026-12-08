"""Slice 2: pre-answer image inspection (`_pre_analyze_image_for_agent`) borrows cleanly
from a Strata holder (ADR-044 amendment, 2026-12-08).

Covers:
1. Multi-round Strata turn with a pasted image borrows once (`Strata -> Vision -> Strata`),
   reuses the turn cache across subsequent rounds, and leaves Strata running cleanly.
2. Multi-image user message triggers a single borrow covering all images with the ordered
   multi-image prompt.
3. Pre-analysis and tool calls (`describe_image`) in the same turn share `_CardHold.borrows_used`
   against `MAX_CARD_BORROWS_PER_TURN = 2`, leaving Strata alive on the 3rd borrow attempt.
4. User Stop during wait (`eyes.looks == 0`) or mid-vision skips reloading Strata and exits cleanly.
5. Pre-existing `hold.taken_out` aborts `_pre_analyze_image_for_agent` before borrowing or querying.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.llm_adapter import DpcLlmAdapter
from dpc_client_core.dpc_agent.retrieval import factory as retrieval_factory
from dpc_client_core.dpc_agent.tools.vision import describe_image
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import (
    LlamaServerSupervisor,
    TakenOutOfTheCardQueue,
    card_held_for,
    leave_card_queue,
)
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from dpc_client_core.settings import Settings

from tests.test_a_request_holds_the_card_from_its_first_round_to_its_last import (
    PIXEL,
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
from tests.test_requests_wanting_the_card_wait_in_one_line_and_nothing_is_forced import _in_line, _until

A, B = "strata agent alias", "vision alias"
DESCRIPTION = "a terminal displaying unit test results"
FAILED = "The visual analysis failed ("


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


class _Looking(_Eye):
    asked = 0
    during = None

    def __init__(self, supervisor):
        super().__init__(supervisor)
        self.seen = []

    async def generate_with_vision(self, prompt, images, **_):
        self.asked += 1
        self.seen.append((prompt, list(images)))
        await self.supervisor.ensure_running()
        async with self.supervisor.call_slot():
            self.looks += 1
            if self.during is not None:
                await self.during()
            return DESCRIPTION


def _engine_reports_parked(sup, parked):
    async def get(path):
        if path == "/metrics":
            return {"engine": {"version": "0.1.46"}, "live": {"state": "loaded"},
                    "conversation_cache": {"enabled": True, "parked": parked}}
        return {"total_slots": 1}

    sup._get = get


def _strata_pair(tmp_path, rounds=1, tool="probe"):
    a = _strata(tmp_path / "a", A)
    b = _llama(B)
    b.EXCLUSIVE_ON_THE_CARD = True
    _ACTIVE_SUPERVISORS[A], _ACTIVE_SUPERVISORS[B] = a, b
    blind, eyes = _Engine(a, rounds=rounds, tool=tool), _Looking(b)
    manager = _QueryingManager({A: blind, B: eyes})
    manager.vision_provider = B
    return a, b, blind, eyes, manager


@pytest.mark.asyncio
async def test_multi_round_strata_turn_pre_analyzes_once_and_reuses_cache(tmp_path, swaps):
    a, b, blind, eyes, manager = _strata_pair(tmp_path, rounds=3)
    _engine_reports_parked(a, 2)
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    _tool(agent, "probe", lambda _ctx, n=0: f"ok-{n}")

    answer = await asyncio.wait_for(
        agent.process("what is shown here?", "chat", image_base64=PIXEL, image_mime="image/png"),
        20,
    )

    assert answer == "the answer"
    assert agent._last_trace.get("turn_end") is None
    assert eyes.asked == 1 and eyes.looks == 1
    assert len(blind.saw) == 3
    assert all(DESCRIPTION in s and FAILED not in s for s in blind.saw)
    assert swaps == [(A, B), (B, A)]
    assert _alive(a) and not _alive(b)
    await _finish()


@pytest.mark.asyncio
async def test_multi_image_user_message_on_strata_runs_in_single_borrow(tmp_path, swaps):
    a, b, _blind, eyes, manager = _strata_pair(tmp_path, rounds=1)
    await a.ensure_running()
    adapter = DpcLlmAdapter(manager, provider_alias=A)
    pixel_2 = base64.b64encode(b"\x89PNG\r\n\x1a\nsecond-image").decode("ascii")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "compare these two screenshots"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PIXEL}"}},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pixel_2}"}},
            ],
        }
    ]

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        msg, _usage = await asyncio.wait_for(adapter.chat(messages, conversation_id="chat"), 20)
        assert msg["content"] == "described"
        assert hold.borrows_used == 1

    assert eyes.looks == 1
    seen_prompt, seen_images = eyes.seen[0]
    assert len(seen_images) == 2
    assert "Analyze these 2 images in detail" in seen_prompt
    assert swaps == [(A, B), (B, A)]
    assert _alive(a) and not _alive(b)


@pytest.mark.asyncio
async def test_pre_analysis_plus_describe_image_shares_turn_borrow_budget_on_strata(tmp_path, swaps):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    a, b, blind, eyes, manager = _strata_pair(tmp_path, rounds=3, tool="look")
    await a.ensure_running()

    agent = _agent(tmp_path, manager, provider_alias=A)
    agent.agent_root.mkdir(parents=True, exist_ok=True)
    (agent.agent_root / "img1.png").write_bytes(b"\x89PNG\r\n\x1a\nfirst-tool-image")
    (agent.agent_root / "img2.png").write_bytes(b"\x89PNG\r\n\x1a\nsecond-tool-image")
    tool_outputs = []

    async def look(ctx, n=0):
        ctx.dpc_service = SimpleNamespace(llm_manager=manager)
        path = "img1.png" if n == 1 else "img2.png"
        out = await describe_image(ctx, path)
        tool_outputs.append(out)
        return out

    _tool(agent, "look", look)
    answer = await asyncio.wait_for(
        agent.process("check pasted image and two renders", "chat",
                      message_source="ui", image_base64=PIXEL, image_mime="image/png"),
        30,
    )

    assert answer == "the answer"
    assert eyes.looks == 2  # Borrow #1: pre-analysis; Borrow #2: img1.png
    assert json.loads(tool_outputs[0])["description"] == DESCRIPTION
    assert tool_outputs[1].startswith("⚠️ Vision query failed:")
    assert f"limit of {base_mod.MAX_CARD_BORROWS_PER_TURN} card borrow(s)" in tool_outputs[1]
    assert swaps == [(A, B), (B, A), (A, B), (B, A)]
    assert _alive(a) and not _alive(b)
    await _finish()


@pytest.mark.asyncio
async def test_stop_during_pre_analysis_wait_ends_stopped_with_zero_swaps(tmp_path, swaps):
    a, _b, blind, eyes, manager = _strata_pair(tmp_path, rounds=1)
    await a.ensure_running()
    slot = a.call_slot()
    await slot.__aenter__()
    stop = asyncio.Event()
    agent = _agent(tmp_path, manager, provider_alias=A)

    turn = asyncio.ensure_future(
        asyncio.wait_for(
            agent.process("look", "chat", message_source="ui", image_base64=PIXEL, image_mime="image/png",
                          stop_event=stop),
            20,
        )
    )
    await _until(lambda: _in_line() == [B])
    stop.set()
    leave_card_queue("chat")
    answer = await turn

    assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
    assert blind.round == 0 and eyes.looks == 0 and swaps == []
    await slot.__aexit__(None, None, None)
    _untouched(a)
    await a.stop()


@pytest.mark.asyncio
async def test_stop_mid_pre_analysis_after_swap_skips_strata_reload(tmp_path, swaps):
    a, b, blind, eyes, manager = _strata_pair(tmp_path, rounds=1)
    await a.ensure_running()
    stop = asyncio.Event()
    agent = _agent(tmp_path, manager, provider_alias=A)

    async def press_stop_during_vision():
        stop.set()
        leave_card_queue("chat-b")

    eyes.during = press_stop_during_vision
    answer = await asyncio.wait_for(
        agent.process("look", "chat-b", message_source="ui", image_base64=PIXEL, image_mime="image/png",
                      stop_event=stop),
        20,
    )

    assert agent._last_trace.get("turn_end") == "stopped" and "Stopped by user" in answer
    assert eyes.looks == 1
    assert swaps == [(A, B)] and _alive(b) and not _alive(a)
    await b.stop()
    await _finish()


@pytest.mark.asyncio
async def test_pre_existing_taken_out_guard_aborts_before_borrow_or_query(tmp_path, swaps):
    a, _b, _blind, eyes, manager = _strata_pair(tmp_path, rounds=1)
    await a.ensure_running()
    adapter = DpcLlmAdapter(manager, provider_alias=A)

    async with card_held_for(A, "accepted_request", agent_id="agent_1", conversation_id="chat") as hold:
        hold.taken_out = True
        with pytest.raises(TakenOutOfTheCardQueue):
            await adapter._pre_analyze_image_for_agent(
                [{"base64": PIXEL, "mime_type": "image/png"}],
                "what is this?",
            )

    assert eyes.asked == 0 and swaps == []
    _untouched(a)
