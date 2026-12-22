"""A providers reload retires the audio.cpp Whisper server of an alias it drops, but the server may still hear a call, and the
alias may come back before it has stopped. What is asserted (review of 1b7f473a, Anti, items 1-4 and 6):

- a retiring server stays in the slots until it has stopped, so it is listed as a loaded model, the shutdown stops it
  even while it hears a call (the task that waits for the call is cut short, and a task already stopping is waited for),
  and nothing keeps it only through an unreferenced task;
- a key that comes back while its old server still runs gets that server back (the call it hears is not disturbed, no
  second server starts, no second lease of the same name is built, no second start rewrites its config or sweeps its
  input), on a GPU alias and on a CPU one; a key that comes back wanting another backend waits for the old server to stop;
- a reload that changes only the idle seconds reaches the server already running, and so does the next call; a backend
  that changes between two non-CPU values retires the server;
- a retired provider object is not warm; a Metal server is `unified` memory; the route L12 records for an audio.cpp call
  carries the peak the lease declares.

The server is `_fake_audiocpp_server.py`, a real child process; the transformers side, torch and the card are fakes.
"""

import asyncio

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.providers import whisper_provider as wp
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs, until,
)
from tests.test_a_voice_message_is_heard_by_whisper_on_audio_cpp_when_it_is_here_and_by_transformers_otherwise import (
    audiocpp_here, provider, stop_all,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import starts
from tests.test_whisper_on_audio_cpp_is_stopped_at_shutdown_and_at_a_providers_reload_and_follows_the_host import (  # noqa: F401
    entries, manager, save, world,
)


async def hearing(llm, tmp_path, monkeypatch, *, alias="turbo", seconds="30"):
    """A call on `alias` that the fake server answers after `seconds`; returns the call and the engine that hears it."""
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", seconds)
    call = asyncio.ensure_future(llm.providers[alias].transcribe(str(a_voice(tmp_path))))
    await until(lambda: len(runs(tmp_path / "record")) >= 1, "the request at the server")
    key = next(k for k in wp._AUDIOCPP_SLOTS if k[0] == alias)
    return call, wp._AUDIOCPP_SLOTS[key].engine


# -- item 1: a retiring server is still a server -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_server_a_reload_is_retiring_stays_listed_and_the_shutdown_stops_it_though_it_hears_a_call(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    llm = manager(tmp_path, "turbo", "other")
    call = None
    try:
        call, engine = await hearing(llm, tmp_path, monkeypatch)
        save(llm, "other")                                          # `turbo` is gone while its call runs
        slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
        assert slot.retiring is not None and not slot.retiring.done() and engine.alive() and engine.busy
        # honest about it: the process is a loaded model, and the slots still name the server
        assert [m["name"] for m in wp.loaded_whisper_models()] == ["turbo"]
        assert engine in wp.audiocpp_transcribers()
        await wp.shutdown_audiocpp_transcribers()
        assert not engine.alive() and wp._AUDIOCPP_SLOTS == {} and slot.retiring is None
        with pytest.raises(Exception):
            await asyncio.wait_for(call, 20)                        # the call fails as it does when its server exits
        assert wp.loaded_whisper_models() == []
    finally:
        if call is not None:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_a_retiring_server_that_is_already_stopping_is_waited_for_by_the_shutdown_and_an_idle_one_leaves_the_slots(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo", "other")
    try:
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
        engine = slot.engine
        seen = []
        real_stop = wp._stop_for_good

        async def slow_stop(e):
            seen.append(slot.stopping)
            await asyncio.sleep(0.3)
            await real_stop(e)

        monkeypatch.setattr(wp, "_stop_for_good", slow_stop)
        save(llm, "other")
        await until(lambda: slot.stopping, "the retiring task to begin the stop")
        await wp.shutdown_audiocpp_transcribers()                   # not cut short mid-stop: it is awaited, then stopped
        assert seen[0] is True and not engine.alive() and wp._AUDIOCPP_SLOTS == {}
        # the neighbour: an idle server needs no wait and leaves the slots at once the stop is done (the other test of
        # the reload file pins that); a slot whose server is not running is dropped without a task at all
        dead = wp._AudioCppSlot()
        wp._AUDIOCPP_SLOTS[("gone", False)] = dead
        wp.retire_audiocpp_slots([])
        assert ("gone", False) not in wp._AUDIOCPP_SLOTS and dead.retiring is None
    finally:
        await stop_all()


# -- item 2: the alias comes back before the old server has stopped ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("device,cpu", [("cuda", False), ("cpu", True)])
async def test_an_alias_that_comes_back_while_its_old_server_hears_a_call_gets_that_server_not_a_second_one(
        tmp_path, monkeypatch, device, cpu):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    llm = manager(tmp_path, "turbo", "other", device=device)
    first = None
    try:
        first, engine = await hearing(llm, tmp_path, monkeypatch, seconds="1")
        slot = wp._AUDIOCPP_SLOTS[("turbo", cpu)]
        save(llm, "other", device=device)                           # reload 1: `turbo` is gone, its call runs on
        assert slot.retiring is not None
        save(llm, "turbo", "other", device=device)                  # reload 2: it is back
        assert slot.retiring is None and wp._AUDIOCPP_SLOTS[("turbo", cpu)] is slot
        # a call arrives: it takes that server, builds no second engine (a GPU alias would raise on the lease's name; a
        # CPU one would rewrite the config and sweep the input the first call is reading)
        second = await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        assert (await first)["provider"] == "local_whisper_audiocpp" and second["provider"] == "local_whisper_audiocpp"
        assert wp._AUDIOCPP_SLOTS[("turbo", cpu)].engine is engine and engine.alive()
        assert len(starts(tmp_path / "record")) == 1                  # one server started, never a second
        assert len(runs(tmp_path / "record")) == 2
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_reload_that_brings_the_alias_back_takes_the_server_back_before_any_call(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    llm = manager(tmp_path, "turbo", "other")
    call = None
    try:
        call, engine = await hearing(llm, tmp_path, monkeypatch, seconds="1")
        slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
        save(llm, "other")
        task = slot.retiring
        save(llm, "turbo", "other")
        assert slot.retiring is None and task is not None
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()
        assert (await call)["provider"] == "local_whisper_audiocpp" and engine.alive()
        assert wp._AUDIOCPP_SLOTS[("turbo", False)] is slot
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_an_alias_back_on_another_backend_waits_for_the_old_server_to_stop_and_then_starts_its_own(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    llm = manager(tmp_path, "turbo", "other")
    first = None
    try:
        first, engine = await hearing(llm, tmp_path, monkeypatch, seconds="1")
        save(llm, "other")
        save(llm, "turbo", "other", device="mps")                   # back, but on Metal: the old server runs on cuda
        slot = wp._AUDIOCPP_SLOTS[("turbo", False)]
        assert slot.retiring is not None                            # not taken back
        second = await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        assert (await first)["provider"] == "local_whisper_audiocpp"   # the old call finished undisturbed
        assert second["provider"] == "local_whisper_audiocpp"
        assert not engine.alive()
        new = wp._AUDIOCPP_SLOTS[("turbo", False)]
        assert new is not slot and new.engine is not engine and new.engine.alive()
        argv = [s["argv"] for s in starts(tmp_path / "record")]
        assert "--backend" not in argv[0] and argv[-1][argv[-1].index("--backend") + 1] == "metal"
    finally:
        await stop_all()


# -- item 4: what a reload changes on a running server -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reload_that_changes_only_the_idle_seconds_reaches_the_running_server_and_so_does_the_next_call(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo")
    try:
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        engine = wp._AUDIOCPP_SLOTS[("turbo", False)].engine
        assert engine.config.idle_stop_s == wp._NEVER_IDLE_S
        save(llm, "turbo", idle_unload_s=30)
        assert engine.alive() and wp._AUDIOCPP_SLOTS[("turbo", False)].engine is engine
        assert engine.config.idle_stop_s == 30.0
        # the neighbour: back to never, and the provider's own call (no reload between) applies it as well
        save(llm, "turbo", idle_unload_s=0)
        assert engine.config.idle_stop_s == wp._NEVER_IDLE_S
        llm.providers["turbo"].config["idle_unload_s"] = 45
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        assert engine.config.idle_stop_s == 45.0
        assert len(starts(tmp_path / "record")) == 1                 # one server throughout
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_backend_that_changes_between_two_non_cpu_values_retires_the_warm_server(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo")
    try:
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        engine = wp._AUDIOCPP_SLOTS[("turbo", False)].engine
        save(llm, "turbo", device="mps")
        await until(lambda: not engine.alive() and ("turbo", False) not in wp._AUDIOCPP_SLOTS, "the cuda server to stop")
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        argv = [s["argv"] for s in starts(tmp_path / "record")]
        assert len(argv) == 2 and argv[1][argv[1].index("--backend") + 1] == "metal"
        # the neighbour: the same device word keeps the server
        engine = wp._AUDIOCPP_SLOTS[("turbo", False)].engine
        save(llm, "turbo", device="mps", idle_unload_s=20)
        await asyncio.sleep(0.3)
        assert engine.alive() and wp._AUDIOCPP_SLOTS[("turbo", False)].engine is engine
    finally:
        await stop_all()


# -- item 6 ---------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_retired_provider_object_is_not_warm_and_a_server_being_retired_is_not_either(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        assert p._audiocpp_warm() and p.is_model_loaded()
        wp.retire_audiocpp_slots([])                                  # nobody wants the key now
        assert not p._audiocpp_warm()                                 # retiring: it is about to stop
        await until(lambda: not wp._AUDIOCPP_SLOTS, "the retiring server to leave the slots")
        await p.transcribe(str(a_voice(tmp_path)))
        assert p._audiocpp_warm()
        p.retire()
        assert not p._audiocpp_warm() and not p.is_model_loaded()     # the neighbour: a replaced object reads nothing
        assert provider(monkeypatch)._audiocpp_warm()                 # a live object of the same alias still does
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("config,card_backend,location,device", [
    ({"device": "cuda"}, None, "vram", "cuda"),
    ({"device": "cuda"}, "vulkan", "vram", "vulkan"),                       # DPC's Linux build has no CUDA backend
    ({"device": "mps"}, None, "unified", "metal"),                          # Metal memory is the machine's, as the transformers path says
    ({"device": "cpu"}, None, "ram", "cpu"),
])
async def test_the_loaded_models_list_labels_a_servers_memory_by_the_backend_it_runs_on(
        tmp_path, monkeypatch, config, card_backend, location, device):
    audiocpp_here(tmp_path, monkeypatch, card_backend=card_backend)
    p = provider(monkeypatch, **config)
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        [model] = wp.loaded_whisper_models()
        assert (model["location"], model["device"], model["in_process"]) == (location, device, False)
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_route_recorded_for_an_audio_cpp_call_carries_the_peak_the_lease_declares_and_the_cpu_has_none(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    gpu, cpu = provider(monkeypatch), provider(monkeypatch, alias="slow", device="cpu")
    try:
        await gpu.transcribe(str(a_voice(tmp_path)))
        assert gpu.last_route["vram_mib"] == ac.WHISPER_VRAM_MIB
        await cpu.transcribe(str(a_voice(tmp_path)))
        assert cpu.last_route is None                                 # no card, so L12 is never asked
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_server_a_call_is_starting_is_retired_too_not_dropped_unseen_and_one_with_no_call_is_dropped(
        tmp_path, monkeypatch):
    """A call holds the engine (`busy`) before its server is up: a reload at that moment must not drop the slot, or the
    server the call is about to start would run with no slot, and nothing would ever stop it."""
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        slot = p._audiocpp_slot()
        engine = slot.engine
        engine._busy = 1                                             # the call's use of the engine, before the start
        wp.retire_audiocpp_slots([])
        assert wp._AUDIOCPP_SLOTS[("turbo", False)] is slot and slot.retiring is not None
        engine._busy = 0
        await until(lambda: not wp._AUDIOCPP_SLOTS, "the slot to leave once the call has ended", seconds=5)
        # the neighbour: an engine that is neither up nor wanted by a call is dropped at once, with no task
        other = provider(monkeypatch, alias="idle")._audiocpp_slot()
        wp.retire_audiocpp_slots([])
        assert ("idle", False) not in wp._AUDIOCPP_SLOTS and other.retiring is None
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_call_that_finds_its_key_retiring_takes_the_server_back_with_no_reload_between(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1")
    p = provider(monkeypatch)
    first = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(lambda: len(runs(tmp_path / "record")) >= 1, "the request at the server")
        engine = wp._AUDIOCPP_SLOTS[("turbo", False)].engine
        wp.retire_audiocpp_slots([])                                  # a reload that dropped the alias
        assert wp._AUDIOCPP_SLOTS[("turbo", False)].retiring is not None
        second = await p.transcribe(str(a_voice(tmp_path)))           # the alias is called again: the old server is its own
        assert second["provider"] == "local_whisper_audiocpp" and (await first)["provider"] == "local_whisper_audiocpp"
        assert wp._AUDIOCPP_SLOTS[("turbo", False)].engine is engine and engine.alive()
        assert len(starts(tmp_path / "record")) == 1
    finally:
        await stop_all()
