"""The answer of a model in an AI chat comes to the UI in parts, and Stop ends it.

Only an agent's turn did: `execute_ai_query` sent one answer at its end, and `interrupt_agent`
answered `no_active_loop` in a chat without an agent.
"""

import asyncio
from types import SimpleNamespace

import pytest

from dpc_client_core.ai_chat_turn import AiChatTurns
from dpc_client_core.inference_orchestrator import InferenceOrchestrator
from dpc_client_core.llm_manager import LLMManager
from dpc_client_core.service import CoreService
from tests.test_an_ai_chat_prompt_carries_the_current_message_once import (  # noqa: F401
    _with_a_real_monitor, service,
)

pytestmark = pytest.mark.asyncio

CHAT = "local_ai"


class _Told(list):
    """What the UI was told, in order."""

    async def broadcast_event(self, event, payload):
        self.append((event, payload))

    async def send_response_to_all(self, command_id, command, status, payload):
        self.append(("answer", {"status": status, **payload}))

    def named(self, event):
        return [payload for name, payload in self if name == event]

    @property
    def parts(self):
        return [p["chunk"] for p in self.named("agent_text_chunk")]


def _asked(service, *parts, reasoning=(), ends=False):  # noqa: F811
    """The harness of the application with a model that says `parts` and then works on, unless it `ends`."""
    monitor = _with_a_real_monitor(service, CHAT, [])
    service.local_api = _Told()
    service.said = asyncio.Event()

    async def send_ai_query(prompt, on_chunk=None, on_reasoning=None, **kwargs):
        for text in reasoning:
            await on_reasoning(text, None)
        for text in parts:
            await on_chunk(text, None)
        service.said.set()
        if not ends:
            await asyncio.Event().wait()
        return {"response": "".join(parts), "model": "echo", "provider": "echo", "compute_host": "local"}

    service.send_ai_query = send_ai_query
    for name in ("interrupt_agent", "_own_name"):
        setattr(service, name, getattr(CoreService, name).__get__(service))
    return monitor


def _ask(service, chat=CHAT):  # noqa: F811
    return asyncio.ensure_future(service.execute_ai_query(
        command_id="c", prompt="tell me", include_context=False, conversation_id=chat))


async def test_the_parts_come_before_the_answer_and_the_end_after_it(service):  # noqa: F811
    monitor = _asked(service, "one ", "two", ends=True)
    await _ask(service)
    told = service.local_api
    assert told.parts == ["one ", "two"]
    assert [name for name, _ in told if name != "agent_text_chunk"] == ["agent_progress", "answer", "agent_progress_clear"]
    assert {payload["conversation_id"] for _, payload in told} == {CHAT}
    answer = monitor.message_history[-1]
    assert (answer["content"], answer.get("turn_end"), answer.get("stop_notes")) == ("one two", None, None)


async def test_what_was_written_before_a_stop_is_the_answer(service):  # noqa: F811
    monitor = _asked(service, "half an ", "ans", reasoning=["hm"])
    asking = _ask(service)
    await service.said.wait()
    assert (await service.interrupt_agent(conversation_id=CHAT))["status"] == "stopped"
    await asking
    [answer] = service.local_api.named("answer")
    kept = monitor.message_history[-1]
    assert answer["status"] == "OK" and answer["message_id"] == kept["id"]
    for record in (answer, kept):
        assert (record["content"], record["turn_end"], record["thinking"]) == ("half an ans", "stopped", "hm")
        assert [(n["kind"], n["text"]) for n in record["stop_notes"]] == [("pressed", "Stopped by Alice")]
    assert service.local_api[-1][0] == "agent_progress_clear"


async def test_a_stop_before_the_first_word_leaves_a_record_that_says_so(service):  # noqa: F811
    monitor = _asked(service)
    asking = _ask(service)
    await service.said.wait()
    await service.interrupt_agent(conversation_id=CHAT, force=True)
    await asking
    assert [m["role"] for m in monitor.message_history] == ["user", "assistant"]
    assert "Stopped by user" in monitor.message_history[-1]["content"]


async def test_a_stop_in_a_chat_where_nothing_is_written_touches_no_other(service):  # noqa: F811
    _asked(service, "a")
    service.llm_manager.providers = {}
    asking = _ask(service)
    await service.said.wait()
    assert (await service.interrupt_agent(conversation_id="ai_chat_other"))["status"] != "stopped"
    assert not asking.done() and service.ai_chat_turns.conversations() == [CHAT]
    await service.interrupt_agent(conversation_id=CHAT)
    await asking
    assert service.ai_chat_turns.conversations() == []


def _turns():
    told = _Told()
    return AiChatTurns(told.broadcast_event), told


async def test_a_failure_nobody_asked_for_is_a_failure():
    turns, _ = _turns()

    async def fails(turn):
        await turn.on_chunk("a")
        raise RuntimeError("no model")

    with pytest.raises(RuntimeError, match="no model"):
        await turns.run(CHAT, fails)
    assert turns.conversations() == []


async def test_a_command_cancelled_by_the_node_is_no_stop():
    turns, _ = _turns()
    ended = []

    async def waits(turn):
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    running = asyncio.ensure_future(turns.run(CHAT, waits))
    while not turns.conversations():
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert turns.conversations() == []


async def test_a_part_that_comes_after_the_stop_opens_no_bubble():
    """A peer's parts come by its messages, not by the call that was cancelled."""
    turns, told = _turns()
    kept = []

    async def says(turn):
        kept.append(turn)
        await turn.on_chunk("a")
        turns.stop(CHAT)
        await turn.on_chunk("b")
        await asyncio.Event().wait()

    assert (await turns.run(CHAT, says))["response"] == "a"
    await turns.is_over(CHAT)
    await kept[0].on_chunk("c")
    assert told.parts == ["a"] and told[-1][0] == "agent_progress_clear"


async def test_a_part_that_comes_after_a_whole_answer_opens_no_bubble():
    turns, told = _turns()
    kept = []

    async def says(turn):
        kept.append(turn)
        return {"response": "a"}

    await turns.run(CHAT, says)
    await kept[0].on_chunk("late")
    assert told.parts == []


@pytest.mark.parametrize("stops", [False, True])
async def test_the_beginning_is_told_before_the_model_is_asked(stops):
    order = []

    async def slow(event, payload):
        await asyncio.sleep(0)
        if stops and event == "agent_progress":
            turns.stop(CHAT)
        await asyncio.sleep(0)
        order.append(event)

    async def says(turn):
        await turn.on_chunk("a")
        return {"response": "a"}

    turns = AiChatTurns(slow)
    left = await turns.run(CHAT, says)
    assert order == (["agent_progress"] if stops else ["agent_progress", "agent_text_chunk"])
    assert left.get("turn_end") == ("stopped" if stops else None)
    assert turns.conversations() == []


async def test_a_node_going_down_is_not_taken_for_the_stop_pressed_before_it():
    turns, _ = _turns()
    asked = asyncio.Event()

    async def waits(turn):
        asked.set()
        await asyncio.Event().wait()

    running = asyncio.ensure_future(turns.run(CHAT, waits))
    await asked.wait()
    turns.stop(CHAT)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert turns.conversations() == []


async def test_two_questions_at_once_do_not_mix_in_one_bubble():
    turns, told = _turns()
    both = asyncio.Barrier(2)

    def says(word):
        async def call(turn):
            await both.wait()
            await turn.on_chunk(word)
            await both.wait()
            await turn.on_chunk(word)
            return {"response": word * 2}
        return call

    answers = await asyncio.gather(turns.run(CHAT, says("a")), turns.run(CHAT, says("b")))
    assert [a["response"] for a in answers] == ["aa", "bb"]
    assert told.parts == ["a", "a"]
    await turns.run("ai_chat_other", says_once("c"))
    assert told.parts == ["a", "a", "c"]


def says_once(word):
    async def call(turn):
        await turn.on_chunk(word)
        return {"response": word}
    return call


@pytest.mark.parametrize("chat", [CHAT, "agent_gone_1"])
async def test_a_stop_after_the_answer_finds_nothing_on_a_node_without_agents(service, chat):  # noqa: F811
    _asked(service, "a", ends=True)
    service.llm_manager.providers = {}
    await _ask(service)
    assert await service.interrupt_agent(conversation_id=chat) == {"status": "no_active_loop"}


async def test_a_window_that_cannot_be_told_does_not_end_the_answer():
    async def broken(event, payload):
        raise ConnectionError("gone")

    async def says(turn):
        await turn.on_chunk("a")
        return {"response": "a"}

    assert await AiChatTurns(broken).run(CHAT, says) == {"response": "a"}


@pytest.mark.parametrize("written, text, thinking", [
    ("<think>why</think>because", "because", "why"),
    ("<think>why not", None, "why not"),
    ("<think>why</think>because<think>or", "because", "why\nor"),
    ("plain < text", "plain < text", None),
])
async def test_reasoning_written_in_tags_is_not_the_answer(written, text, thinking):
    turns, _ = _turns()

    async def says(turn):
        await turn.on_chunk(written)
        turns.stop(CHAT)
        await asyncio.Event().wait()

    left = await turns.run(CHAT, says, model="m")
    assert left["thinking"] == thinking and left["model"] == "m"
    assert left["response"] == text if text else "Stopped" in left["response"]


class _Provider:
    model = "m"

    def __init__(self):
        self.asked = []

    def supports_vision(self):
        return True

    def supports_thinking(self):
        return False

    def get_last_usage(self):
        return None

    async def generate_response(self, prompt, **kwargs):
        self.asked.append(("whole", prompt, kwargs))
        return "ab"

    async def generate_with_vision(self, prompt, images, **kwargs):
        self.asked.append(("picture", prompt, kwargs))
        return "ab"


class _Streaming(_Provider):
    async def generate_response_stream(self, prompt, on_chunk, conversation_id=None, reasoning_effort=None):
        self.asked.append(("parts", prompt, {"conversation_id": conversation_id, "reasoning_effort": reasoning_effort}))
        for text in "ab":
            await on_chunk(text, conversation_id)
        return "ab"


def _manager(provider):
    manager = LLMManager.__new__(LLMManager)
    manager.providers = {"x": provider}
    manager._alias_for_query = lambda alias, has_images: "x"
    return manager


@pytest.mark.parametrize("provider, road, parts", [(_Streaming, "parts", ["a", "b"]), (_Provider, "whole", [])])
async def test_the_prompt_goes_as_it_is_and_only_a_provider_that_streams_gives_parts(provider, road, parts):
    x, heard = provider(), []

    async def on_chunk(text, _conversation_id):
        heard.append(text)

    assert await _manager(x).query("P", on_chunk=on_chunk, conversation_id=CHAT, reasoning_effort="low") == "ab"
    [(how, prompt, kwargs)] = x.asked
    assert (how, prompt, heard) == (road, "P", parts)
    assert (kwargs["conversation_id"], kwargs["reasoning_effort"]) == (CHAT, "low")


async def test_a_query_that_asks_for_no_parts_goes_the_way_it_went():
    x = _Streaming()
    await _manager(x).query("P")
    assert x.asked == [("whole", "P", {})]


@pytest.mark.parametrize("asks", [True, False])
async def test_a_peer_is_asked_for_parts_only_when_they_are_wanted(asks):
    sent = {}

    async def request(**kwargs):
        sent.update(kwargs)
        return {"response": "ok"}

    orchestrator = InferenceOrchestrator(SimpleNamespace(
        llm_manager=None, p2p_manager=None, _request_inference_from_peer=request))
    on_chunk = (lambda text: None) if asks else None
    await orchestrator.execute_inference(prompt="P", compute_host="peer", on_chunk=on_chunk)
    assert sent["prompt"] == "P"
    assert sent.get("on_chunk") is on_chunk
    assert sent.get("messages") == ([{"role": "user", "content": "P"}] if asks else None)
