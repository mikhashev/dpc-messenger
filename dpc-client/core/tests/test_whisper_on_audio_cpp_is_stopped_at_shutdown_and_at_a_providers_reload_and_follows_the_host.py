"""Whisper on audio.cpp keeps a server of its own per alias (`_AUDIOCPP_SLOTS`), and the provider objects that route to it come
and go: a providers reload replaces them, the backend's shutdown retires them. The server is a child process, so neither
may leave it behind: the shutdown stops it even while it hears a call, and a reload stops the one whose alias is gone or
whose provider no longer sends its calls there (another model, another device word), and keeps the one that is still
wanted. A warm server counts as a loaded model (`is_model_loaded`, the estimates, L12's cold twin), `device: auto` is
resolved from the host (the server's own default backend, cuda, does not start on a Mac or a host with no card), and the
slot is filled before the server object is built.

The server is `_fake_audiocpp_server.py`, a real child process; the transformers side, torch and the card are fakes.
"""

import asyncio
import json
import sys
import weakref

import pytest

from dpc_client_core.llm_manager import LLMManager
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import engine_base
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import audiocpp_unsupported_key
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    FakeTranscriber, a_voice, runs, until,
)
from tests.test_a_voice_message_is_heard_by_whisper_on_audio_cpp_when_it_is_here_and_by_transformers_otherwise import (
    TURBO, audiocpp_here, provider, stop_all,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    RecordedFfmpeg, starts,
)


@pytest.fixture(autouse=True)
def world(monkeypatch):
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg())))
    monkeypatch.setattr(wp, "_LIVE_PROVIDERS", weakref.WeakSet())
    monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
    monkeypatch.setattr(wp, "_audiocpp_source", None)
    monkeypatch.setattr(wp, "_audiocpp_home", None)
    monkeypatch.setattr(wp, "_idle_unload_source", None)
    monkeypatch.setattr(ac, "AudioCppTranscriber", FakeTranscriber)
    monkeypatch.setattr(engine_base, "STOP_GRACE_S", 1.0)   # the fake finishes a slow run before it stops: the kill ends it


def entries(aliases, config):
    """`other` runs on the CPU: two GPU aliases take the card from each other (never two Whispers beside), and this test
    wants both servers up."""
    return [{"alias": a, "type": "local_whisper", "model": TURBO, "device": "cpu" if a == "other" else "cuda",
             "idle_unload_s": 0, **config} for a in aliases]


def manager(tmp_path, *aliases, **config):
    path = tmp_path / "providers.json"
    body = {"providers": entries(aliases, config), "voice_provider": aliases[0]}
    path.write_text(json.dumps(body), encoding="utf-8")
    llm = LLMManager(path)
    llm.test_body = body
    return llm


def save(llm, *aliases, **config):
    body = dict(llm.test_body)
    body["providers"] = entries(aliases, config)
    body["voice_provider"] = aliases[0]
    llm.save_config(body)


# -- the shutdown --------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_shutdown_stops_a_server_that_hears_a_call_and_an_unload_leaves_it_to_its_idle_stop(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    p = provider(monkeypatch)
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        engine = None
        await until(lambda: wp._AUDIOCPP_SLOTS and next(iter(wp._AUDIOCPP_SLOTS.values())).engine.busy, "the run")
        engine = p._audiocpp_slot().engine
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the request at the server")
        # the neighbour: an unload asked for by a person does not pull a server from under a call
        await p.unload_model_async("requested")
        assert engine.alive() and engine.busy
        # the shutdown does: the process is ending, and a child left running outlives it
        await p.shutdown_unload(timeout=2.0)
        assert not engine.alive()
        with pytest.raises(Exception):
            await asyncio.wait_for(call, 20)          # the call fails as it does when its server exits
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await stop_all()


@pytest.mark.asyncio
async def test_the_managers_shutdown_stops_every_server_even_one_no_provider_holds_any_more(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo")
    p = llm.providers["turbo"]
    await p.transcribe(str(a_voice(tmp_path)))
    engine = p._audiocpp_slot().engine
    assert engine.alive()
    # a reload dropped the provider but left its slot (as a reload did before): the sweep is the slots'
    llm.providers.clear()
    await llm.shutdown()
    assert not engine.alive() and wp.audiocpp_transcribers() == []


@pytest.mark.asyncio
async def test_a_warm_server_is_a_loaded_model_and_the_estimates_and_the_cold_twin_read_it(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, device="auto")
    monkeypatch.setattr("platform.system", lambda: "Linux")      # `auto` on a Mac is Metal, whatever the host says of a card
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    monkeypatch.setattr(wp.shutil, "which", lambda name: "nvidia-smi" if name == "nvidia-smi" else None)
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    try:
        assert not p.is_model_loaded() and not p._is_warm()
        cold = p.expected_seconds(10.0, device="cuda")
        await p.transcribe(str(a_voice(tmp_path)))
        assert p.model_loaded is False and p.is_model_loaded() and p._is_warm()
        warm = p.expected_seconds(10.0, device="cuda")
        assert warm is not None and cold is not None and warm < cold    # no model load ahead of a warm server's call
        # the CPU twin: cold until its own server is up, though no transformers model ever loads there
        twin = p._the_cpu_twin()
        assert not twin._is_warm()
        await twin.transcribe(str(a_voice(tmp_path)))
        assert twin.model_loaded is False and twin._is_warm() and twin.is_model_loaded()
        # the neighbour: stopped, it is not loaded; and a provider that sends its calls elsewhere does not read the slot
        await p.unload_model_async("requested")
        assert not p.is_model_loaded()
        await p.transcribe(str(a_voice(tmp_path)))
        assert p.is_model_loaded()
        p.model_name = "openai/whisper-small"
        assert not p.is_model_loaded()
    finally:
        await stop_all()


# -- the providers reload ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reload_stops_the_server_of_a_provider_removed_and_keeps_the_one_still_wanted(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo", "other")
    try:
        for alias in ("turbo", "other"):
            await llm.providers[alias].transcribe(str(a_voice(tmp_path)))
        turbo, other = wp._AUDIOCPP_SLOTS[("turbo", False)].engine, wp._AUDIOCPP_SLOTS[("other", True)].engine
        assert turbo.alive() and other.alive()
        save(llm, "other")                                 # `turbo` is gone from providers.json
        await until(lambda: not turbo.alive() and ("turbo", False) not in wp._AUDIOCPP_SLOTS,
                    "the removed alias's server to stop and leave the slots")
        assert other.alive() and wp._AUDIOCPP_SLOTS[("other", True)].engine is other
        # the neighbour: a reload that changes only the idle seconds keeps the server and its slot
        save(llm, "other", idle_unload_s=120)
        await asyncio.sleep(0.3)
        assert other.alive() and wp._AUDIOCPP_SLOTS[("other", True)].engine is other
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"model": "openai/whisper-small"}, {"device": "cpu"}, {"device": "mlx"}])
async def test_a_reload_that_sends_the_calls_elsewhere_stops_the_server_it_leaves(tmp_path, monkeypatch, change):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo")
    try:
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        engine = wp._AUDIOCPP_SLOTS[("turbo", False)].engine
        assert engine.alive()
        body = dict(llm.test_body)
        body["providers"] = [{**body["providers"][0], **change}]
        llm.save_config(body)
        await until(lambda: not engine.alive() and ("turbo", False) not in wp._AUDIOCPP_SLOTS,
                    "the server the alias left to stop and leave the slots")
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_reload_does_not_carry_a_warm_audio_cpp_server_as_a_transformers_pipeline(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    llm = manager(tmp_path, "turbo")
    try:
        await llm.providers["turbo"].transcribe(str(a_voice(tmp_path)))
        save(llm, "turbo", idle_unload_s=60)
        new = llm.providers["turbo"]
        assert new.model_loaded is False and new.pipeline is None      # nothing of the server is a pipeline
        assert new.is_model_loaded()                                   # and the server is still the model it finds
    finally:
        await stop_all()


# -- the host ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("device,seen,cpu,backend", [
    ("cuda", False, False, None),         # the person said cuda: the server's own default, whatever the host looks like
    ("cpu", True, True, "cpu"),
    ("mps", True, False, "metal"),
    ("auto", True, False, None),          # a card may be here
    ("auto", False, True, "cpu"),         # none: the server's default, cuda, would not start
])
def test_the_device_word_is_the_servers_backend_and_auto_is_read_from_the_host(monkeypatch, device, seen, cpu, backend):
    audiocpp_here_source(monkeypatch)
    monkeypatch.setattr(wp, "_card_seen", lambda: seen)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    assert provider(monkeypatch, device=device)._audiocpp_target() == (cpu, backend)


def audiocpp_here_source(monkeypatch):
    monkeypatch.setattr(wp, "_audiocpp_home", "home")
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: None)


def test_auto_on_a_mac_is_metal_and_on_apple_silicon_with_mlx_it_is_mlx_whispers(monkeypatch):
    audiocpp_here_source(monkeypatch)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    p = provider(monkeypatch, device="auto")
    assert p._audiocpp_target() == (False, "metal") and p._audiocpp_declines(None, False) is None
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    monkeypatch.setattr("importlib.util.find_spec", lambda name, *a: object() if name == "mlx" else None)
    assert "mlx-whisper" in p._audiocpp_declines(None, False)[0]
    # the neighbour: Apple Silicon with no mlx installed runs the model on Metal
    monkeypatch.setattr("importlib.util.find_spec", lambda name, *a: None)
    assert p._audiocpp_declines(None, False) is None and p._audiocpp_target() == (False, "metal")


@pytest.mark.parametrize("hidden,torch_says,which,seen", [
    ("-1", None, "nvidia-smi", False),    # CUDA_VISIBLE_DEVICES hides the cards: no card, nvidia-smi or not
    ("", None, "nvidia-smi", False),
    ("0", None, "nvidia-smi", True),      # nvidia-smi on the PATH
    ("0", None, None, False),
    (None, None, "nvidia-smi", True),
    (None, None, None, False),
    # torch is never asked, imported or not: a CPU-only torch on a host with a card must not flip the answer
    (None, False, "nvidia-smi", True),
    (None, True, None, False),
    ("0", False, "nvidia-smi", True),
])
def test_a_card_is_seen_from_the_environment_and_nvidia_smi_never_from_torch(
        monkeypatch, hidden, torch_says, which, seen):
    import types
    if hidden is None:
        monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    else:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", hidden)
    if torch_says is None:
        monkeypatch.delitem(sys.modules, "torch", raising=False)
    else:
        def refuses():
            raise AssertionError("torch was asked")
        monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(
            cuda=types.SimpleNamespace(is_available=lambda: refuses())))
    monkeypatch.setattr(wp.shutil, "which", lambda name: which)
    assert wp._card_seen() is seen


def test_importing_torch_mid_session_does_not_flip_a_cuda_slot_to_the_cpu(monkeypatch):
    """The slot a warm CUDA server holds is `(alias, False)`: an alias that read torch for the card would have turned to
    `(alias, True)` the moment a CPU-only torch was imported, and orphaned it."""
    import types
    audiocpp_here_source(monkeypatch)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(wp.shutil, "which", lambda name: "nvidia-smi")
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    p = provider(monkeypatch, device="auto")
    before = p._audiocpp_target()
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(
        cuda=types.SimpleNamespace(is_available=lambda: False)))
    assert before == (False, None) and p._audiocpp_target() == before


@pytest.mark.asyncio
async def test_an_auto_alias_on_a_host_with_no_card_runs_the_server_backend_cpu_with_no_lease(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    monkeypatch.setattr("platform.system", lambda: "Linux")      # `auto` on a Mac is Metal, whatever the host says of a card
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    p = provider(monkeypatch, device="auto")
    try:
        assert (await p.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper_audiocpp"
        [start] = starts(tmp_path / "record")
        assert start["argv"][start["argv"].index("--backend") + 1] == "cpu"
        assert (p.alias, True) in wp._AUDIOCPP_SLOTS and (p.alias, False) not in wp._AUDIOCPP_SLOTS
        assert isinstance(p._audiocpp_slot().engine.card_lease, ac.NoCard)
        # the neighbour: with a card, the same alias starts the server with no `--backend` (cuda) and holds a lease
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
        monkeypatch.setattr(wp.shutil, "which", lambda name: "nvidia-smi")
        monkeypatch.delitem(sys.modules, "torch", raising=False)
        await p.transcribe(str(a_voice(tmp_path)))
        assert "--backend" not in starts(tmp_path / "record")[1]["argv"]
        assert wp._AUDIOCPP_SLOTS[(p.alias, False)].engine.card_lease.holder == "whisper:turbo:audio.cpp"
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_slot_is_filled_before_the_server_object_is_built(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    for config, idle, backend in (({"device": "cpu", "idle_unload_s": 7}, 7.0, "cpu"),
                                  ({"device": "mps", "idle_unload_s": 0}, wp._NEVER_IDLE_S, "metal"),
                                  ({"device": "cuda", "idle_unload_s": 3}, 3.0, None)):
        monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
        engine = provider(monkeypatch, alias=f"d{config['device']}", **config)._audiocpp_slot().engine
        assert (engine.config.idle_stop_s, engine.config.backend) == (idle, backend)   # at construction, before any start


# -- a temperature the person did not set -------------------------------------------------------------------------------


@pytest.mark.parametrize("temperature,key", [
    (None, None),            # a null in providers.json is "not set", as the base class's 0.7 is
    (0.7, None),
    (0, None),
    ("0", None),
    (0.4, "temperature"),
    ("0.4", "temperature"),
    (1.0, "temperature"),
])
def test_a_null_temperature_is_not_one_the_person_set(monkeypatch, temperature, key):
    audiocpp_here_source(monkeypatch)
    p = provider(monkeypatch)
    p.temperature = temperature
    assert audiocpp_unsupported_key(p, None) == key
