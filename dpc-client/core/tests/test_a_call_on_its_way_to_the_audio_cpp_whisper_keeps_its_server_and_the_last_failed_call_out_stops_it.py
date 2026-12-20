"""Review of 3c3439ca (the voice fallback from audio.cpp to the transformers Whisper): what a second call, a reload and a
failed fallback do to each other. What is asserted:

- a call that is on its way to the server (checking the package, measuring the file, queued for the card lease) keeps its
  slot through a providers reload: the server it starts is the slot's, retired when the call ends, never an orphan; and a
  reload that keeps the alias leaves the server up;
- a call that fails on a server another call is on does not stop it from under that call (`_stop_a_failed_server`); the
  last call out does, and the transformers Whisper waits behind the card lease until the server has let go;
- the transformers call's end releases its model and arms the idle timer while an audio.cpp call is in flight on the
  alias, and keeps both while another transformers call is in flight;
- a reload that comes twice (cuda, mps, cuda) leaves the cuda server and its settings to the cuda provider;
- the notes for the voice settings: a CPU twin's note goes when its alias goes to the CPU, one note per alias, a note
  is written once the transformers Whisper has heard the call (not when it failed, not when a later call was heard by
  audio.cpp), the fallback gets what is left of the call's bound and never a second look at L12, the shutdown clears them.

The server is `_fake_audiocpp_server.py`, a real child process; the transformers side, torch and the card are fakes.
"""

import asyncio
import threading
import time

import pytest

from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.base import ModelNotCachedError
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs, until,
)
from tests.test_a_voice_message_is_heard_by_whisper_on_audio_cpp_when_it_is_here_and_by_transformers_otherwise import (
    audiocpp_here, ffmpeg, provider, stop_all,   # noqa: F401  (the autouse fixture)
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import starts
from tests.test_whisper_on_audio_cpp_is_stopped_at_shutdown_and_at_a_providers_reload_and_follows_the_host import (  # noqa: F401
    manager, save, world,
)


@pytest.fixture(autouse=True)
def no_notes(monkeypatch):
    monkeypatch.setattr(wp, "_AUDIOCPP_FALLBACKS", {})


def watch_loads(monkeypatch, p, seen):
    """What the transformers model finds when it loads: is the audio.cpp server of this alias still up?"""
    real = p._load_model

    def load():
        seen.append(any(k[0] == p.alias and slot.engine.alive() for k, slot in wp._AUDIOCPP_SLOTS.items()))
        real()

    monkeypatch.setattr(p, "_load_model", load)


# -- item 1: a call on its way keeps its slot ------------------------------------------------------------------------------


def hold_the_call(monkeypatch, p, where):
    """Hold the first call of `p` at `where` until `go` is set; `reached` says it is there. Returns `(reached, go)`."""
    reached, go = threading.Event(), threading.Event()
    engine = p._audiocpp_slot().engine
    if where == "problem":
        real = engine.problem

        def problem():
            reached.set()
            go.wait(20)
            return real()

        monkeypatch.setattr(engine, "problem", problem)
    elif where == "audio_seconds":
        def seconds(path):
            reached.set()
            go.wait(20)
            return 1.0

        monkeypatch.setattr(wp, "audio_seconds", seconds)
    else:   # queued for the card lease: the engine's `in_use` is entered when the line lets it
        real_use = engine.in_use

        class Queued:
            def __init__(self, *a, **kw):
                self.inner = real_use(*a, **kw)

            async def __aenter__(self):
                reached.set()
                while not go.is_set():
                    await asyncio.sleep(0.02)
                return await self.inner.__aenter__()

            async def __aexit__(self, *exc):
                return await self.inner.__aexit__(*exc)

        monkeypatch.setattr(engine, "in_use", Queued)
    return reached, go


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["problem", "audio_seconds", "lease_queue"])
async def test_a_reload_that_drops_the_alias_while_a_call_is_on_its_way_keeps_the_slot_until_the_call_has_ended(
        tmp_path, monkeypatch, where):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    reached, go = hold_the_call(monkeypatch, p, where)
    slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
    engine = slot.engine
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(reached.is_set, f"the call to reach {where}")
        assert slot.pending == 1 and not engine.alive() and not engine.busy      # nothing the engine itself counts
        wp.retire_audiocpp_slots([])                                           # a reload that drops the alias
        assert wp._AUDIOCPP_SLOTS.get(("turbo", False)) is slot and slot.retiring is not None
        go.set()
        answer = await asyncio.wait_for(call, 30)
        assert answer["provider"] == "local_whisper_audiocpp"                  # the call went on to its server
        assert len(starts(tmp_path / "record")) == 1
        # the server it started was the slot's: stopped with the slot's retirement, nothing left running unseen
        await until(lambda: not wp._AUDIOCPP_SLOTS and not engine.alive(), "the retired server to stop", seconds=20)
        assert slot.pending == 0
    finally:
        go.set()
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_a_reload_that_keeps_the_alias_while_a_call_is_on_its_way_leaves_the_server_up_and_the_idle_one_is_dropped(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    reached, go = hold_the_call(monkeypatch, p, "problem")
    slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(reached.is_set, "the call to reach the package check")
        wp.retire_audiocpp_slots([p])                                          # the alias is still wanted
        assert slot.retiring is None and wp._AUDIOCPP_SLOTS[("turbo", False)] is slot
        go.set()
        assert (await asyncio.wait_for(call, 30))["provider"] == "local_whisper_audiocpp"
        assert slot.engine.alive() and slot.pending == 0
        # the neighbour: with nothing on its way and nothing running the slot is dropped at once, as before
        wp.retire_audiocpp_slots([])
        await asyncio.sleep(0)
        assert slot.retiring is not None                                       # alive: retired by a task
        await until(lambda: not wp._AUDIOCPP_SLOTS, "the server to stop", seconds=20)
        other = provider(monkeypatch, alias="idle")._audiocpp_slot()
        wp.retire_audiocpp_slots([])
        assert ("idle", False) not in wp._AUDIOCPP_SLOTS and other.retiring is None
    finally:
        go.set()
        await asyncio.gather(call, return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_a_call_cancelled_on_its_way_or_refused_by_the_package_check_lowers_the_count(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    reached, go = hold_the_call(monkeypatch, p, "problem")
    slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(reached.is_set, "the call to reach the package check")
        assert slot.pending == 1
        call.cancel()
        go.set()
        await asyncio.gather(call, return_exceptions=True)
        await until(lambda: slot.pending == 0, "the count to come down")
        # the neighbour: a package check that says no sends the call to the transformers Whisper, count down as well
        monkeypatch.setattr(slot.engine, "problem", lambda: "the package is not the pinned one")
        assert (await p.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper" and slot.pending == 0
    finally:
        go.set()
        await stop_all()


# -- item 2: the last call out stops a failed server ----------------------------------------------------------------------


def two_calls_on_one_engine(monkeypatch, p, engine, failing):
    """`engine.transcribe`, so that each call in `failing` (numbered from 0) holds a use of the engine until its event is
    set and then fails; any other call is the engine's own. Returns the events `(entered, release)` by call number."""
    real = engine.transcribe
    entered = [asyncio.Event() for _ in range(2)]
    release = [asyncio.Event() for _ in range(2)]
    count = []

    async def transcribe(*a, **kw):
        n = len(count)
        count.append(n)
        if n not in failing:
            return await real(*a, **kw)
        async with engine.in_use("a voice call"):
            entered[n].set()
            await release[n].wait()
            raise MusicEngineError("engine_unreachable", f"call {n} timed out")

    monkeypatch.setattr(engine, "transcribe", transcribe)
    return entered, release


@pytest.mark.asyncio
async def test_a_call_that_fails_on_a_server_another_call_is_hearing_does_not_stop_it_and_the_transformers_whisper_waits(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1.5")
    p = provider(monkeypatch)
    up_at_load: list = []
    watch_loads(monkeypatch, p, up_at_load)
    engine = p._audiocpp_slot().engine
    entered, release = two_calls_on_one_engine(monkeypatch, p, engine, failing={0})
    one = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path)), purpose="voice"))
    two = None
    try:
        await asyncio.wait_for(entered[0].wait(), 10)
        two = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path)), purpose="voice"))
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the second call's request at the server")
        release[0].set()                                                       # the first call fails mid-run of the second
        heard_two = await asyncio.wait_for(two, 30)
        assert heard_two["provider"] == "local_whisper_audiocpp"               # not killed under its run
        heard_one = await asyncio.wait_for(one, 30)
        assert heard_one["provider"] == "local_whisper" and len(p.ran) == 1    # the fallback heard the first
        assert up_at_load == [False]                                           # and loaded after the server let go
        assert not engine.alive()
        assert len(starts(tmp_path / "record")) == 1
        # audio.cpp heard a later call than the failed one: the settings keep no note of the failure
        assert wp.audiocpp_fallbacks({"turbo": p}) == []
    finally:
        for event in release:
            event.set()
        await asyncio.gather(*(c for c in (one, two) if c is not None), return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_when_both_calls_fail_the_last_one_out_stops_the_server_and_both_are_heard_by_transformers(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    await p.transcribe(str(a_voice(tmp_path)))                                 # warm: the server is up
    slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
    engine = slot.engine
    assert engine.alive()
    up_at_load: list = []
    watch_loads(monkeypatch, p, up_at_load)
    entered, release = two_calls_on_one_engine(monkeypatch, p, engine, failing={0, 1})
    one = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    two = None
    try:
        await asyncio.wait_for(entered[0].wait(), 10)
        two = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
        await asyncio.wait_for(entered[1].wait(), 10)
        assert slot.pending == 2
        release[0].set()
        await until(lambda: slot.pending == 1, "the first call to leave the server")
        assert engine.alive()                                                  # the second is still on it
        release[1].set()
        answers = await asyncio.wait_for(asyncio.gather(one, two), 30)
        assert [a["provider"] for a in answers] == ["local_whisper", "local_whisper"] and len(p.ran) == 2
        assert not engine.alive() and up_at_load == [False]                    # stopped by the last out, before the load
        [note] = wp.audiocpp_fallbacks({"turbo": p})
        assert "call " in note["why"] and "timed out" in note["why"]
    finally:
        for event in release:
            event.set()
        await asyncio.gather(*(c for c in (one, two) if c is not None), return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_a_release_after_the_run_leaves_a_server_another_call_is_on(tmp_path, monkeypatch):
    """`release_if_loaded_here` stops a server this call started, but not under a second call at the gate."""
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1.5")
    p = provider(monkeypatch)
    first = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path)), release_if_loaded_here=True))
    second = None
    try:
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the first request at the server")
        slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
        second = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
        await until(lambda: slot.pending == 2, "the second call on its way")
        answers = await asyncio.wait_for(asyncio.gather(first, second), 30)
        assert [a["provider"] for a in answers] == ["local_whisper_audiocpp"] * 2
        assert len(runs(tmp_path / "record")) == 2 and len(starts(tmp_path / "record")) == 1
        assert slot.engine.alive()                                             # the second call's, not the first's to stop
    finally:
        await asyncio.gather(*(c for c in (first, second) if c is not None), return_exceptions=True)
        await stop_all()


# -- item 3: an audio.cpp call in flight does not keep the transformers model loaded --------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("idle,release", [(0, True), (30, False)])
async def test_a_transformers_call_that_ends_beside_an_audio_cpp_call_releases_its_model_and_arms_the_idle_timer(
        tmp_path, monkeypatch, idle, release):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1.5")
    p = provider(monkeypatch, device="cpu", idle_unload_s=idle)                # the CPU: no lease keeps the two apart
    heard = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the audio.cpp request")
        assert p._audiocpp_in_flight == 1
        # the music player's word-timestamp call stays on the transformers Whisper
        await p.transcribe(str(a_voice(tmp_path)), with_detail=True, release_if_loaded_here=release)
        assert not heard.done()
        if release:
            assert not p.model_loaded                                          # released at the call's end
        else:
            assert p.model_loaded and p._idle_task is not None                 # the idle timer is armed
        assert (await heard)["provider"] == "local_whisper_audiocpp"
    finally:
        p._cancel_idle_task()
        await stop_all()


@pytest.mark.asyncio
async def test_with_another_transformers_call_still_running_the_model_is_neither_released_nor_given_an_idle_timer(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1.5")
    p = provider(monkeypatch, device="cpu", idle_unload_s=30)
    hold = asyncio.Event()
    started = []
    real = p._transcribe_loaded

    async def run(path, **kw):
        started.append(path)
        if len(started) == 1:
            await hold.wait()
        return await real(path, **kw)

    monkeypatch.setattr(p, "_transcribe_loaded", run)
    heard = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    slow = None
    try:
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the audio.cpp request")
        slow = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path)), with_detail=True))
        await until(lambda: len(started) == 1, "the first transformers call to run")
        await p.transcribe(str(a_voice(tmp_path)), with_detail=True, release_if_loaded_here=True)   # a second one ends
        assert p.model_loaded and p._idle_task is None and not slow.done()
        hold.set()
        await slow
        assert p._idle_task is not None                                        # the last transformers call arms it
        await heard
    finally:
        hold.set()
        p._cancel_idle_task()
        await asyncio.gather(*(c for c in (heard, slow) if c is not None), return_exceptions=True)
        await stop_all()


# -- item 4: a second reload while a call waits for a retiring server ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_of_an_object_replaced_while_it_waited_for_the_old_server_goes_to_the_replacement_and_leaves_the_slot_alone(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    backends = []   # every backend word any object writes into a slot

    def read(self):
        return self.__dict__.get("_backend")

    def write(self, value):
        backends.append(value)
        self.__dict__["_backend"] = value

    monkeypatch.setattr(wp._AudioCppSlot, "backend", property(read, write), raising=False)
    llm = manager(tmp_path, "turbo", "other")
    first = second = None
    try:
        monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "2")
        first = asyncio.ensure_future(llm.providers["turbo"].transcribe(str(a_voice(tmp_path))))
        await until(lambda: len(runs(tmp_path / "record")) >= 1, "the request at the server")
        slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
        engine = slot.engine
        save(llm, "other")                                                     # reload 1: `turbo` is gone, the call runs on
        save(llm, "turbo", "other", device="mps")                              # reload 2: back on Metal
        metal = llm.providers["turbo"]
        second = asyncio.ensure_future(metal.transcribe(str(a_voice(tmp_path))))   # waits for the cuda server to stop
        await asyncio.sleep(0.2)
        assert not second.done() and slot.retiring is not None
        save(llm, "turbo", "other", device="cuda")                             # reload 3: back on cuda, the server is taken back
        assert slot.retiring is None
        cuda = llm.providers["turbo"]
        assert cuda is not metal
        assert (await asyncio.wait_for(second, 30))["provider"] == "local_whisper_audiocpp"
        assert (await asyncio.wait_for(first, 30))["provider"] == "local_whisper_audiocpp"
        # the old Metal object did not write its backend or idle seconds over the cuda server's
        assert wp._AUDIOCPP_SLOTS[("turbo", False)] is slot and slot.engine is engine and slot.backend is None
        assert "metal" not in backends                                         # not even for a moment
        assert slot.idle_fn.__self__ is cuda
        assert engine.alive() and len(starts(tmp_path / "record")) == 1
        assert len(runs(tmp_path / "record")) == 2
    finally:
        await asyncio.gather(*(c for c in (first, second) if c is not None), return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_a_provider_shut_down_while_its_call_waits_for_a_retiring_server_refuses_the_call(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    llm = manager(tmp_path, "turbo", "other")
    first = second = None
    try:
        monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "2")
        first = asyncio.ensure_future(llm.providers["turbo"].transcribe(str(a_voice(tmp_path))))
        await until(lambda: len(runs(tmp_path / "record")) >= 1, "the request at the server")
        save(llm, "other")
        save(llm, "turbo", "other", device="mps")
        metal = llm.providers["turbo"]
        second = asyncio.ensure_future(metal.transcribe(str(a_voice(tmp_path))))
        await asyncio.sleep(0.2)
        metal.retire()                                                         # no successor: the app is shutting down
        await wp.shutdown_audiocpp_transcribers()
        with pytest.raises(RuntimeError, match="removed or shut down"):
            await asyncio.wait_for(second, 30)
    finally:
        await asyncio.gather(*(c for c in (first, second) if c is not None), return_exceptions=True)
        await stop_all()


# -- item 5: the notes of the voice settings ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_gpu_alias_switched_to_the_cpu_loses_its_twins_note_and_keeps_its_own(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo", "other")
    wp._AUDIOCPP_FALLBACKS["turbo"] = "audio.cpp failed on the last call: a"
    wp._AUDIOCPP_FALLBACKS["turbo@cpu"] = "audio.cpp failed on the last call: b"
    save(llm, "turbo", "other")                                                # nothing changes: the twin is still wanted
    assert set(wp._AUDIOCPP_FALLBACKS) == {"turbo", "turbo@cpu"}
    save(llm, "turbo", "other", device="cpu")                                  # the alias is on the CPU: no twin
    assert set(wp._AUDIOCPP_FALLBACKS) == {"turbo"}
    save(llm, "other")                                                         # the alias is gone
    assert wp._AUDIOCPP_FALLBACKS == {}


@pytest.mark.asyncio
async def test_two_notes_of_one_alias_are_never_listed_and_a_twin_of_a_listed_alias_still_is(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    foo, twin = provider(monkeypatch, alias="foo"), provider(monkeypatch, alias="foo@cpu", device="cpu")
    wp._AUDIOCPP_FALLBACKS.update({"foo": "audio.cpp failed on the last call: a",
                                   "foo@cpu": "audio.cpp failed on the last call: b"})
    # a config that names the twin's alias itself: one note for it, not two
    notes = wp.audiocpp_fallbacks({"foo": foo, "foo@cpu": twin})
    assert sorted(n["alias"] for n in notes) == ["foo", "foo@cpu"]
    # the neighbour: only the GPU alias is configured, its twin's note is listed beside its own
    notes = wp.audiocpp_fallbacks({"foo": foo})
    assert sorted(n["alias"] for n in notes) == ["foo", "foo@cpu"]
    # and a twin whose GPU alias is not configured is not listed
    assert wp.audiocpp_fallbacks({"bar": provider(monkeypatch, alias="bar")}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cannot,text", [
    (RuntimeError("CUDA out of memory during Whisper load"), "CUDA out of memory"),
    (ImportError("local Whisper transcription needs the voice-memory extra (not installed)"), "could not take over"),
    (ModelNotCachedError("openai/whisper-large-v3-turbo", "C:/Users/<user>/.cache/huggingface"), "could not take over"),
])
async def test_a_fallback_that_failed_leaves_no_note_that_the_transformers_whisper_heard_it(
        tmp_path, monkeypatch, cannot, text):
    audiocpp_here(tmp_path, monkeypatch, modes="fail_run")
    p = provider(monkeypatch)
    wp._AUDIOCPP_FALLBACKS["turbo"] = "audio.cpp failed on the last call: an earlier one"

    broken = {"now": True}
    real_load = p._load_model

    def load():
        if broken["now"]:
            raise cannot
        real_load()

    monkeypatch.setattr(p, "_load_model", load)
    try:
        with pytest.raises(RuntimeError, match=text):
            await p.transcribe(str(a_voice(tmp_path)))
        assert wp.audiocpp_fallbacks({"turbo": p}) == []                       # heard by nobody: nothing to say it was
        # the neighbour: the load works again and the next failure is heard and noted
        broken["now"] = False
        assert (await p.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper"
        assert [n["alias"] for n in wp.audiocpp_fallbacks({"turbo": p})] == ["turbo"]
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("bound,low,high", [(10.0, 9.0, 9.8), (None, None, None), (0.1, 0.0, 0.0)])
async def test_the_fallback_gets_what_is_left_of_the_calls_bound_and_none_stays_none(
        tmp_path, monkeypatch, bound, low, high):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    engine = p._audiocpp_slot().engine
    seen = {}
    real = p._transcribe_on_transformers

    async def spy(*a, **kw):
        seen.update(kw)
        return await real(*a, **kw)

    async def fails(*a, **kw):
        await asyncio.sleep(0.3)
        raise MusicEngineError("engine_unreachable", "timed out")

    monkeypatch.setattr(p, "_transcribe_on_transformers", spy)
    monkeypatch.setattr(engine, "transcribe", fails)
    try:
        await p.transcribe(str(a_voice(tmp_path)), wait_s=bound)
        if bound is None:
            assert seen["wait_s"] is None
        else:
            assert low <= seen["wait_s"] <= high                               # the 0.3 s the failed attempt took is gone
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_fallback_does_not_ask_l12_again_and_a_plain_transformers_call_still_does(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="fail_run")
    p = provider(monkeypatch)
    asked = []

    async def choose(lease, what, expected_s, audio_s, peak):
        asked.append(lease)
        return None

    monkeypatch.setattr(p, "_choose_route", choose)
    try:
        assert (await p.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper"
        assert len(asked) == 1                                                 # audio.cpp's own ask; the fallback asked none
        # the neighbour: a call that never goes to audio.cpp asks once, on its own lease
        plain = provider(monkeypatch, alias="tuned", no_speech_threshold=0.3)
        asked.clear()
        monkeypatch.setattr(plain, "_choose_route", choose)
        await plain.transcribe(str(a_voice(tmp_path)))
        assert len(asked) == 1
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_shutdown_clears_the_notes(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    wp._AUDIOCPP_FALLBACKS.update({"turbo": "audio.cpp failed on the last call: a", "turbo@cpu": "b"})
    await wp.shutdown_audiocpp_transcribers()
    assert wp._AUDIOCPP_FALLBACKS == {}
    await wp.shutdown_audiocpp_transcribers()                                  # and a second shutdown is no harm
    assert wp._AUDIOCPP_FALLBACKS == {}
