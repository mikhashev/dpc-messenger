"""The voice provider `local_whisper` keeps its type, its settings and its serving of peers; underneath it hears with
Whisper large-v3-turbo Q8_0 on audio.cpp when audio.cpp's binary and the package are here (Mike's call, DPC Project team
chat 936-942, 2026-12-20). The file goes whole (no voice-activity detection), the language is `auto` unless the caller
sets one, and no transformers model is loaded. Without audio.cpp, or for a call it cannot hear honestly, it is today's
transformers Whisper, untouched: the project is international, and nobody without this build loses a voice message.

What audio.cpp's Whisper family has no key for (`task: translate`, the anti-hallucination knobs) is not silently ignored:
the call is declined naming the key and the transformers Whisper hears it. A binary that cannot detect the language is
explained to the person and never asked again without a language.

The server is `_fake_audiocpp_server.py`, a real child process; the transformers model, torch and the card are fakes.
"""

import asyncio
import logging
import time
import weakref

import pytest

from dpc_client_core.managers import audiocpp_fetcher, card_lease as cl
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import (
    LocalWhisperProvider, RoutedToCpu, TwinDidNotLoad, audiocpp_unsupported_key, transcribe_with_route,
)
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    FakeTranscriber, a_voice, runs, until, voice_env, whisper_package,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    RecordedFfmpeg, install_binary, starts,
)

TURBO = "openai/whisper-large-v3-turbo"


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch):
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg())))
    monkeypatch.setattr(wp, "_LIVE_PROVIDERS", weakref.WeakSet())   # the providers built here are not other tests' to list
    monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
    monkeypatch.setattr(wp, "_audiocpp_source", None)
    monkeypatch.setattr(wp, "_audiocpp_home", None)
    monkeypatch.setattr(wp, "_idle_unload_source", None)
    monkeypatch.setattr(ac, "AudioCppTranscriber", FakeTranscriber)


def audiocpp_here(tmp_path, monkeypatch, *, binary=True, package=True, modes="", card_backend=None):
    """audio.cpp installed in a home of the test's own. `card_backend` is the `--backend` DPC's pinned build is given where a
    card is seen: None (cuda, the Windows build) on every host the suite runs on; `vulkan` is the Linux build."""
    home = tmp_path / "dpc"
    monkeypatch.setattr(audiocpp_fetcher, "server_backend", lambda card: card_backend if card else "cpu")
    if binary:
        install_binary(home)
    if package:
        whisper_package(home, monkeypatch)
    voice_env(monkeypatch, tmp_path / "record", modes)
    monkeypatch.setattr(wp, "_audiocpp_home", home)
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: ac.read_config(lambda s, k, f=None: f, home))
    return home


def provider(monkeypatch, alias="turbo", **config) -> LocalWhisperProvider:
    """A real provider whose transformers side is a fake: `loads` counts its model loads, `ran` its transcriptions."""
    config = {"type": "local_whisper", "device": "cuda", "idle_unload_s": 0, "model": TURBO, **config}
    p = LocalWhisperProvider(alias, config)
    p.loads, p.ran = 0, []

    def load():
        p.loads += 1
        p.pipeline = object()
        p.model_loaded = True
        p._note_load(p.device if p.device != "auto" else "cuda", 0.1)

    def unload():
        p.pipeline = None
        p.model_loaded = False
        return True

    async def run(path, **kw):
        p.ran.append((path, kw))
        return {"text": "from transformers", "language": "en", "duration": 1.0, "provider": "local_whisper",
                "segments": []}

    monkeypatch.setattr(p, "_load_model", load)
    monkeypatch.setattr(p, "_unload_model", unload)
    monkeypatch.setattr(p, "_transcribe_loaded", run)
    return p


async def stop_all():
    for engine in wp.audiocpp_transcribers():
        await engine.shutdown()


def sent_languages(tmp_path):
    return [r["request"]["language"] for r in runs(tmp_path / "record")]


# -- audio.cpp is here ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_with_audio_cpp_here_a_voice_message_is_heard_on_it_with_language_auto_and_no_transformers_model(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["text"] == "heard in ru. second part" and answer["language"] == "ru"
        assert answer["provider"] == "local_whisper_audiocpp"
        assert sent_languages(tmp_path) == ["auto"]
        assert (p.loads, p.ran, p.model_loaded, p.pipeline) == (0, [], False, None)
        # its lease is the audio.cpp server's own; the transformers Whisper's holder was never built
        assert cl.lease_named("whisper:turbo") is None and p._card_lease is None
        assert cl.lease_named("whisper:turbo:audio.cpp").granted
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("call,config,sent", [
    ("ru", {}, "ru"),                       # the caller's language is passed on
    ("russian", {}, "ru"),                  # Whisper's own name for it becomes the code audio.cpp takes
    (None, {"language": "de"}, "de"),       # the alias's language when the caller says none
    ("auto", {"language": "de"}, "auto"),   # the caller's `auto` is detection, whatever the alias has
    (None, {}, "auto"),                     # nobody says: auto, never English
    ("", {}, "auto"),
])
async def test_a_language_set_by_the_caller_or_the_alias_is_passed_and_otherwise_it_is_auto(
        tmp_path, monkeypatch, call, config, sent):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, **config)
    try:
        await p.transcribe(str(a_voice(tmp_path)), language=call)
        assert sent_languages(tmp_path) == [sent]
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_binary_that_cannot_detect_the_language_is_explained_to_the_person_and_not_retried_or_sent_to_transformers(
        tmp_path, monkeypatch, caplog):
    audiocpp_here(tmp_path, monkeypatch, modes="whisper_upstream")
    p = provider(monkeypatch)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            with pytest.raises(RuntimeError) as err:
                await p.transcribe(str(a_voice(tmp_path)))
        message = str(err.value)
        assert "language=auto" in message and "English translation" in message and "language" in message
        assert "DPC's own audio.cpp build" in message
        assert sent_languages(tmp_path) == ["auto"]                      # no second request, with `en` or none
        assert (p.loads, p.ran) == (0, [])                               # and the transformers Whisper is not asked
        # the neighbour: the same binary hears a call that names the language
        assert (await p.transcribe(str(a_voice(tmp_path)), language="ru"))["language"] == "ru"
        assert sent_languages(tmp_path) == ["auto", "ru"]
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_provider_idle_seconds_are_the_servers_and_zero_is_never(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    for idle, wanted in ((2.0, 2.0), (0, wp._NEVER_IDLE_S)):
        monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
        p = provider(monkeypatch, alias=f"idle{idle}", idle_unload_s=idle)
        try:
            await p.transcribe(str(a_voice(tmp_path)))
            assert p._audiocpp_slot().engine.config.idle_stop_s == wanted
        finally:
            await stop_all()
    # and the server idles out as the transformers model does
    monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
    p = provider(monkeypatch, alias="short", idle_unload_s=1.0)
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        engine = p._audiocpp_slot().engine
        assert engine.alive()
        await until(lambda: engine.state == "stopped", "the idle stop")
        assert not engine.card_lease.granted
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_release_after_the_run_stops_a_server_this_call_started_and_not_one_that_was_warm(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        await p.transcribe(str(a_voice(tmp_path)), release_if_loaded_here=True)
        engine = p._audiocpp_slot().engine
        assert not engine.alive()                                          # started here, released here
        await p.transcribe(str(a_voice(tmp_path)))                         # now it is warm
        await p.transcribe(str(a_voice(tmp_path)), release_if_loaded_here=True)
        assert engine.alive()                                              # not this call's to release
        await p.unload_model_async("requested")                            # a person's unload stops it
        assert not engine.alive()
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_shutdown_stops_the_server_and_the_loaded_list_names_it_while_it_runs(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    await p.transcribe(str(a_voice(tmp_path)))
    engine = p._audiocpp_slot().engine
    [row] = [m for m in wp.loaded_whisper_models() if m["name"] == "turbo"]
    assert row["kind"] == "whisper" and row["in_process"] is False and row["pid"] == engine._proc.pid
    assert row["location"] == "vram" and row["model"] == TURBO
    await p.shutdown_unload(timeout=5.0)
    assert not engine.alive() and not [m for m in wp.loaded_whisper_models() if m["name"] == "turbo"]


@pytest.mark.asyncio
async def test_the_preload_starts_nothing_when_audio_cpp_hears_it(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    await p.ensure_model_loaded()
    assert p.loads == 0 and not p._audiocpp_slot().engine.alive()
    # the neighbour: with no audio.cpp the preload is today's
    q = provider(monkeypatch, alias="plain")
    monkeypatch.setattr(wp, "_audiocpp_source", None)
    await q.ensure_model_loaded()
    assert q.loads == 1
    await q.unload_model_async("test")


# -- audio.cpp is not here, or is not for this call ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["no binary", "no package", "no ffmpeg", "no source", "a package that is not the pin"])
async def test_without_audio_cpp_the_call_is_the_transformers_whisper_as_it_always_was(tmp_path, monkeypatch, what):
    home = audiocpp_here(tmp_path, monkeypatch, binary=what != "no binary", package=what != "no package")
    if what == "no ffmpeg":
        monkeypatch.setattr(MediaTools, "discover", classmethod(lambda cls, runner=None: MediaTools()))
    if what == "no source":
        monkeypatch.setattr(wp, "_audiocpp_source", None)
    if what == "a package that is not the pin":
        (ac.default_models_dir(home) / ac.WHISPER_PACKAGE).write_bytes(b"GGUF another file")
    p = provider(monkeypatch)
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)), language="ru")
        assert answer["text"] == "from transformers" and p.loads == 1
        assert p.ran == [(str(a_voice(tmp_path)), {"language": "ru"})]
        assert not (tmp_path / "record").exists() or runs(tmp_path / "record") == []   # no server was started
        assert wp.audiocpp_transcribers() == [] or not wp.audiocpp_transcribers()[0].alive()
        assert cl.lease_named("whisper:turbo") is not None                 # the transformers lease, as before
    finally:
        await stop_all()
        await p.unload_model_async("test")


@pytest.mark.asyncio
@pytest.mark.parametrize("config,kw,why", [
    ({"model": "openai/whisper-large-v3"}, {}, "another model than the package's"),
    ({"model": "openai/whisper-small"}, {}, "another model than the package's"),
    ({}, {"with_detail": True}, "the music player's word timestamps"),
])
async def test_a_call_audio_cpp_does_not_hear_goes_on_the_transformers_path(tmp_path, monkeypatch, config, kw, why):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, **config)
    try:
        assert (await p.transcribe(str(a_voice(tmp_path)), **kw))["text"] == "from transformers", why
        assert p.loads == 1 and not (tmp_path / "record" / "starts.jsonl").exists()
    finally:
        await stop_all()
        await p.unload_model_async("test")


@pytest.mark.asyncio
async def test_a_translation_asked_for_is_declined_naming_the_key_and_the_transformers_whisper_hears_it(
        tmp_path, monkeypatch, caplog):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            answer = await p.transcribe(str(a_voice(tmp_path)), task="translate")
        assert answer["text"] == "from transformers" and p.ran[0][1] == {"task": "translate"}
        assert any("task=translate" in r.getMessage() and "no `" in r.getMessage() for r in caplog.records)
        assert not (tmp_path / "record" / "starts.jsonl").exists()
        # the neighbour: the same call asking `transcribe` goes to audio.cpp (once the transformers model let go)
        await p.unload_model_async("test")
        assert not cl.lease_named("whisper:turbo").granted
        assert (await p.transcribe(str(a_voice(tmp_path)), task="transcribe"))["provider"] == "local_whisper_audiocpp"
    finally:
        await stop_all()
        await p.unload_model_async("test")


@pytest.mark.asyncio
async def test_a_setting_audio_cpp_has_no_key_for_is_named_and_a_default_written_out_is_not_one(
        tmp_path, monkeypatch, caplog):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, alias="tuned", no_speech_threshold=0.3)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            assert (await p.transcribe(str(a_voice(tmp_path))))["text"] == "from transformers"
        assert any("`no_speech_threshold`" in r.getMessage() and "'tuned'" in r.getMessage() for r in caplog.records)
    finally:
        await stop_all()
        await p.unload_model_async("test")
    q = provider(monkeypatch, alias="plain", no_speech_threshold=0.6, logprob_threshold=-1.0,
                 compression_ratio_threshold=1.35, condition_on_prev_tokens=False,
                 temperature_fallback=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0], temperature=0, batch_size=4, chunk_length_s=20)
    try:
        assert (await q.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper_audiocpp"
    finally:
        await stop_all()


@pytest.mark.parametrize("config,task,key", [
    ({}, None, None),
    ({}, "transcribe", None),
    ({}, "translate", "task=translate"),
    ({"task": "translate"}, None, "task=translate"),
    ({"task": "translate"}, "transcribe", None),               # the call's own word wins over the alias's
    ({"task": "Translate "}, None, "task=translate"),
    ({"temperature": 0}, None, None),                          # greedy: what audio.cpp does
    ({"temperature": 0.0}, None, None),
    ({"temperature": 0.4}, None, "temperature"),
    ({"temperature_fallback": [0.0, 0.5]}, None, "temperature_fallback"),
    ({"temperature_fallback": []}, None, "temperature_fallback"),
    ({"compression_ratio_threshold": 2.4}, None, "compression_ratio_threshold"),
    ({"logprob_threshold": -2.0}, None, "logprob_threshold"),
    ({"no_speech_threshold": 0.0}, None, "no_speech_threshold"),
    ({"condition_on_prev_tokens": True}, None, "condition_on_prev_tokens"),
    ({"compile_model": False, "use_flash_attention": True, "batch_size": 2, "chunk_length_s": 10}, None, None),
])
def test_which_setting_audio_cpp_has_no_key_for(monkeypatch, config, task, key):
    assert audiocpp_unsupported_key(provider(monkeypatch, **config), task) == key


# -- the CPU twin ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cpu_alias_hears_on_audio_cpp_with_backend_cpu_and_holds_no_card(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, device="cpu")
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["provider"] == "local_whisper_audiocpp" and (p.loads, p.ran) == (0, [])
        [start] = starts(tmp_path / "record")
        assert start["argv"][start["argv"].index("--backend") + 1] == "cpu"
        assert cl.queue_snapshot().get("holders") in (None, []) and cl.lease_named("whisper:turbo") is None
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_cpu_twin_of_a_gpu_alias_is_a_server_of_its_own_on_the_cpu_beside_the_gpu_one(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        twin = p._the_cpu_twin()
        answer = await twin.transcribe(str(a_voice(tmp_path)), language="ru")
        assert answer["provider"] == "local_whisper_audiocpp" and answer["language"] == "ru"
        gpu, cpu = starts(tmp_path / "record")
        assert "--backend" not in gpu["argv"] and cpu["argv"][cpu["argv"].index("--backend") + 1] == "cpu"
        assert len(wp.audiocpp_transcribers()) == 2
        assert len({e.server_config_path for e in wp.audiocpp_transcribers()}) == 2
        assert len({e.inputs_dir for e in wp.audiocpp_transcribers()}) == 2
        # only the GPU server stands in the card queue
        assert [h["client"] for h in cl.queue_snapshot()["holders"]] == ["whisper:turbo:audio.cpp"]
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_l12_still_chooses_before_the_card_and_a_cpu_twin_that_does_not_start_sends_the_call_to_the_line(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    twin = p._the_cpu_twin()
    chosen = []

    async def choose(lease, what, expected_s, audio_s, vram_mib=None):
        chosen.append((lease.holder, what))
        return RoutedToCpu(twin, {"route": "cpu"})

    monkeypatch.setattr(p, "_choose_route", choose)
    try:
        # L12 asked about the audio.cpp server's lease, and its answer (the CPU twin) is the caller's to follow
        with pytest.raises(RoutedToCpu):
            await p.transcribe(str(a_voice(tmp_path)), purpose="voice")
        assert chosen == [("whisper:turbo:audio.cpp", "voice")] and not (tmp_path / "record" / "starts.jsonl").exists()
        answer = await transcribe_with_route(p, str(a_voice(tmp_path)), purpose="voice")
        assert answer["device"] == "cpu" and answer["provider"] == "local_whisper_audiocpp"
        # `cpu_route=False` (the twin did not load): L12 is not asked again
        chosen.clear()
        assert (await p.transcribe(str(a_voice(tmp_path)), cpu_route=False))["text"]
        assert chosen == []
    finally:
        await stop_all()

    # a twin that cannot start has not flown: TwinDidNotLoad, so the caller goes to the card's line
    voice_env(monkeypatch, tmp_path / "record2", "exit_at_start")
    monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
    p2 = provider(monkeypatch, alias="broken")
    try:
        with pytest.raises(TwinDidNotLoad):
            await p2._the_cpu_twin().transcribe(str(a_voice(tmp_path)))
        # the neighbour: a GPU alias whose server does not start is heard by the transformers Whisper (Mike's call, team
        # chat 975, 2026-12-20); the failure of the twin's start is the one that goes to the card's line
        answer = await p2.transcribe(str(a_voice(tmp_path)))
        assert answer["provider"] == "local_whisper" and len(p2.ran) == 1
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_running_cpu_server_counts_as_cpu_contention_and_a_gpu_one_does_not(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "2")
    p = provider(monkeypatch, device="cpu")
    g = provider(monkeypatch, alias="gpu")
    try:
        call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
        await until(lambda: wp.cpu_transcriptions_running() == ["turbo"], "the CPU run to count")
        await call
        assert wp.cpu_transcriptions_running() == []
        call = asyncio.ensure_future(g.transcribe(str(a_voice(tmp_path))))
        await until(lambda: wp.audiocpp_transcribers() and any(e.busy for e in wp.audiocpp_transcribers()), "a run")
        assert wp.cpu_transcriptions_running() == []
        await call
    finally:
        await stop_all()
