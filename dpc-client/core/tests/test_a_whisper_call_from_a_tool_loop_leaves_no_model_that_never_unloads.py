"""A Whisper call made on an agent tool's throwaway loop (`ToolRegistry` runs every async handler on
a fresh loop and closes it) leaves no model that never unloads, and the next call works.

2026-12-12: Forge's `transcribe_audio_file` loaded the CPU twin in a model child; the idle unload
was a task on the tool's loop, which closed with the call, so the child lived on for hours, and the
next call failed "Event loop is closed" in `_cancel_idle_task` after counting itself, so the use
counter stayed at 1 and nothing could unload the model any more. `transcribe` now runs on the
service loop (`on_the_owner_loop`); without one, the timer of a closed loop is dropped and the
count is taken only after it, so it is always given back.
"""

import asyncio
import threading

import pytest

from dpc_client_core.managers import llama_server_supervisor as sup
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider

BOUND = 5.0


def _provider(monkeypatch, idle_s):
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


def _on_a_tool_loop(coro_fn):
    """What the registry does for an async handler: a fresh loop in a worker thread, closed after."""
    out = {}

    def work():
        loop = asyncio.new_event_loop()
        try:
            out["value"] = loop.run_until_complete(coro_fn())
        except BaseException as exc:  # the test reads what the call ended with
            out["error"] = exc
        finally:
            loop.close()

    t = threading.Thread(target=work)
    t.start()
    t.join(BOUND)
    assert not t.is_alive(), "the tool call did not return"
    return out


def _wait_for(predicate, limit=BOUND):
    done = threading.Event()

    def poll():
        import time
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if predicate():
                done.set()
                return
            time.sleep(0.01)

    poll()
    return done.is_set()


@pytest.fixture
def service_loop():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    sup.bind_owner_loop(loop)
    yield loop
    sup.bind_owner_loop(None)
    loop.call_soon_threadsafe(loop.stop)
    t.join(BOUND)
    loop.close()


def test_two_tool_calls_both_answer_and_the_idle_model_unloads_on_the_service_loop(monkeypatch, service_loop):
    p = _provider(monkeypatch, idle_s=0.1)
    first = _on_a_tool_loop(lambda: p.transcribe("one"))
    assert first.get("value") == {"text": "one"}, first
    second = _on_a_tool_loop(lambda: p.transcribe("two"))
    assert second.get("value") == {"text": "two"}, second
    assert p._active_transcriptions == 0
    # The idle timer lives on the service loop, which keeps running: the model goes.
    assert _wait_for(lambda: p.unloads == 1 and not p.model_loaded)


def test_without_a_service_loop_the_second_call_answers_and_the_count_returns_to_zero(monkeypatch):
    # The neighbour: nothing bound (tests, scripts). The first call's timer dies with its loop; the
    # second call drops it instead of raising, and its use is given back.
    sup.bind_owner_loop(None)
    p = _provider(monkeypatch, idle_s=30.0)
    first = _on_a_tool_loop(lambda: p.transcribe("one"))
    assert first.get("value") == {"text": "one"}, first
    second = _on_a_tool_loop(lambda: p.transcribe("two"))
    assert second.get("value") == {"text": "two"}, second
    assert p._active_transcriptions == 0


def test_cancelling_a_timer_whose_loop_has_closed_does_not_raise():
    p = LocalWhisperProvider("w", {"type": "local_whisper", "device": "cpu", "idle_unload_s": 30.0})
    loop = asyncio.new_event_loop()
    task = loop.create_task(asyncio.sleep(10))
    loop.run_until_complete(asyncio.sleep(0))   # the task now waits, as an idle timer does
    loop.close()
    p._idle_task = task
    p._cancel_idle_task()          # used to raise RuntimeError('Event loop is closed')
    assert p._idle_task is None
