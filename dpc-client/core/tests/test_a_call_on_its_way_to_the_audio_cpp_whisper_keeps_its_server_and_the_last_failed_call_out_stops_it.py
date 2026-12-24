"""What a second call, a reload and a failed call do to each other on one alias's audio.cpp server. What is asserted:

- a call that is on its way to the server (checking the package, measuring the file, queued for the card lease) keeps its
  slot through a providers reload: the server it starts is the slot's, retired when the call ends, never an orphan; and a
  reload that keeps the alias leaves the server up;
- a call that fails on a server another call is on does not stop it from under that call (`_stop_a_failed_server`); the
  last call out does;
- a reload that comes twice (cuda, mps, cuda) leaves the cuda server and its settings to the cuda provider;
- a provider shut down while its call waits for a retiring server refuses the call.

The server is `_fake_audiocpp_server.py`, a real child process; ffmpeg and the card are fakes.
"""

import asyncio
import threading

import pytest

from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.base import ModelNotCachedError
from tests._audiocpp_whisper_helpers import (  # noqa: F401  (`ffmpeg` is the autouse fixture)
    audiocpp_here, ffmpeg, provider, stop_all,
)
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs, until,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import starts
from tests.test_whisper_on_audio_cpp_is_stopped_at_shutdown_and_at_a_providers_reload_and_follows_the_host import (
    manager, save,
)


# -- a call on its way keeps its slot ------------------------------------------------------------------------------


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
        # the neighbour: a package check that says no refuses the call, count down as well
        monkeypatch.setattr(slot.engine, "problem", lambda: "the package is not the pinned one")
        with pytest.raises(RuntimeError, match="not the pinned one") as err:
            await p.transcribe(str(a_voice(tmp_path)))
        assert not isinstance(err.value, ModelNotCachedError) and slot.pending == 0
    finally:
        go.set()
        await stop_all()


# -- the last call out stops a failed server ----------------------------------------------------------------------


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
async def test_a_call_that_fails_on_a_server_another_call_is_hearing_does_not_stop_it(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1.5")
    p = provider(monkeypatch)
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
        with pytest.raises(RuntimeError, match="call 0 timed out"):
            await asyncio.wait_for(one, 30)
        assert len(starts(tmp_path / "record")) == 1
        assert wp._AUDIOCPP_SLOTS[("turbo", False)].pending == 0
    finally:
        for event in release:
            event.set()
        await asyncio.gather(*(c for c in (one, two) if c is not None), return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_when_both_calls_fail_the_last_one_out_stops_the_server(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    await p.transcribe(str(a_voice(tmp_path)))                                 # warm: the server is up
    slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
    engine = slot.engine
    assert engine.alive()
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
        errors = await asyncio.wait_for(asyncio.gather(one, two, return_exceptions=True), 30)
        assert ["call 0 timed out" in str(errors[0]), "call 1 timed out" in str(errors[1])] == [True, True]
        assert not engine.alive() and slot.pending == 0                        # stopped by the last out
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


# -- a second reload while a call waits for a retiring server ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_of_an_object_replaced_while_it_waited_for_the_old_server_goes_to_the_replacement_and_leaves_the_slot_alone(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, own_binary=True, modes="slow_run")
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
    audiocpp_here(tmp_path, monkeypatch, own_binary=True, modes="slow_run")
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
