"""The voice provider `local_whisper` keeps its type, its settings and its serving of peers; every call is heard by Whisper
large-v3-turbo Q8_0 on audio.cpp (Mike's calls, DPC Project team chat 936-942 and 1190, 2026-12-20 and 2026-12-23). The
file goes whole (no voice-activity detection) and the language is `auto` unless the caller sets one.

There is no other Whisper to go to, so what is missing is said: the audio.cpp server or its package as a download the app
offers (`WhisperNotDownloaded`), anything a download does not cure as a plain error. A binary that cannot detect the
language is explained and never asked again without a language. An alias that names another model is heard all the same,
with one warning; a translation is refused; the retired transformers settings are ignored.

The server is `_fake_audiocpp_server.py`, a real child process; ffmpeg and the card are fakes.
"""

import asyncio
import logging

import pytest

from dpc_client_core.managers import audiocpp_fetcher, card_lease as cl
from dpc_client_core.managers.music_model_fetcher import AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS as PACKAGE
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.providers.whisper_provider import (
    RoutedToCpu, TwinDidNotLoad, WhisperNotDownloaded, local_whisper_notes, transcribe_with_route,
)
from tests._audiocpp_whisper_helpers import (  # noqa: F401  (`ffmpeg` is the autouse fixture)
    TURBO, audiocpp_here, ffmpeg, provider, sent_languages, stop_all,
)
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs, until, voice_env,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    RecordedFfmpeg, starts,
)


def no_server_ran(tmp_path):
    return not (tmp_path / "record" / "starts.jsonl").exists() and not any(e.alive() for e in wp.audiocpp_transcribers())


# -- a call ------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_voice_message_is_heard_on_audio_cpp_with_language_auto_under_the_servers_own_lease(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["text"] == "heard in ru. second part" and answer["language"] == "ru"
        assert answer["provider"] == "local_whisper_audiocpp"
        assert sent_languages(tmp_path) == ["auto"]
        assert answer["model"] == TURBO and p.is_model_loaded()
        assert cl.lease_named("whisper:turbo") is None                   # the retired holder's name is nobody's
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
async def test_a_binary_that_cannot_detect_the_language_is_explained_to_the_person_and_not_retried(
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
        assert p.is_model_loaded()                                       # the server did nothing wrong: it stays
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
    # and the server idles out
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
async def test_a_call_that_wants_the_time_of_each_word_is_heard_on_audio_cpp_too(tmp_path, monkeypatch):
    """The music player's call: `with_detail` asks the engine for a song, and a voice call does not."""
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    asked = []

    async def transcribe(source, **kw):
        asked.append((kw["song"], kw["language"]))
        return {"text": "la", "words": [{"word": "la", "start": 0.0, "end": 0.5}], "language": "ru"}

    monkeypatch.setattr(p._audiocpp_slot().engine, "transcribe", transcribe)
    answer = await p.transcribe(str(a_voice(tmp_path)), with_detail=True, language="ru")
    assert answer["words"] and answer["model"] == TURBO
    await p.transcribe(str(a_voice(tmp_path)))
    assert asked == [(True, "ru"), (False, None)]


# -- what is missing is said ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("missing,name,said", [
    ("server", audiocpp_fetcher.DOWNLOAD_NAME, "Local Whisper needs"),
    ("package", PACKAGE.DOWNLOAD_NAME, "is not downloaded yet"),
    ("both", audiocpp_fetcher.DOWNLOAD_NAME, "Local Whisper needs"),     # the server first
])
async def test_a_missing_server_or_package_refuses_the_call_as_the_download_the_app_offers(
        tmp_path, monkeypatch, missing, name, said):
    home = audiocpp_here(tmp_path, monkeypatch, binary=missing == "package", package=missing == "server")
    p = provider(monkeypatch)
    for ask in (p.transcribe(str(a_voice(tmp_path))), p.ensure_model_loaded(),
                p._the_cpu_twin().transcribe(str(a_voice(tmp_path)))):
        with pytest.raises(ModelNotCachedError) as err:
            await ask
        assert type(err.value) is WhisperNotDownloaded and err.value.model_name == name
        assert err.value.display_name and said in str(err.value) and err.value.display_name in str(err.value)
        assert str(home) not in str(err.value)                            # the words may reach a peer: no path
    assert no_server_ran(tmp_path) and p._audiocpp_slot().pending == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("what,said", [
    ("no ffmpeg", "ffmpeg is not on PATH"),
    ("no source", "audio.cpp is not configured here"),
    ("own binary missing", "Local Whisper cannot run"),
    ("no build", "audiocpp_binary"),
    ("a package that is not the pin", "Local Whisper cannot run"),
])
async def test_what_a_download_does_not_cure_is_a_readable_error_and_opens_no_download(tmp_path, monkeypatch, what, said):
    own = tmp_path / "mine" / "audiocpp_server" if what == "own binary missing" else None
    home = audiocpp_here(tmp_path, monkeypatch, binary=what not in ("no build", "own binary missing"), own_binary=own)
    if what == "no ffmpeg":
        monkeypatch.setattr(MediaTools, "discover", classmethod(lambda cls, runner=None: MediaTools()))
    if what == "no source":
        monkeypatch.setattr(wp, "_audiocpp_source", None)
    if what == "no build":
        monkeypatch.setattr(audiocpp_fetcher, "platform_problem", lambda: "DPC has no build of it for Windows on ARM")
    if what == "a package that is not the pin":
        (ac.default_models_dir(home) / ac.WHISPER_PACKAGE).write_bytes(b"GGUF another file")
    p = provider(monkeypatch)
    with pytest.raises(RuntimeError) as err:
        await p.transcribe(str(a_voice(tmp_path)), language="ru")
    assert not isinstance(err.value, ModelNotCachedError) and said in str(err.value)
    if what == "no build":
        assert "Windows on ARM" in str(err.value) and "Build audio.cpp yourself" in str(err.value)
    assert no_server_ran(tmp_path)


@pytest.mark.asyncio
async def test_a_file_ffmpeg_cannot_read_is_said_and_the_warm_server_stays(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        monkeypatch.setattr(MediaTools, "discover", classmethod(
            lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg(rc=1))))
        with pytest.raises(RuntimeError, match="ffmpeg could not convert") as err:
            await p.transcribe(str(a_voice(tmp_path)))
        assert not isinstance(err.value, ModelNotCachedError)
        assert p.is_model_loaded() and len(starts(tmp_path / "record")) == 1
    finally:
        await stop_all()


def test_whether_audio_cpps_whisper_is_here_is_the_server_and_the_package(tmp_path, monkeypatch):
    assert wp.audiocpp_whisper_is_here() is False                         # not configured
    for n, (binary, package) in enumerate(((True, True), (False, True), (True, False))):
        audiocpp_here(tmp_path / str(n), monkeypatch, binary=binary, package=package)
        assert wp.audiocpp_whisper_is_here() is (binary and package)


@pytest.mark.asyncio
async def test_the_preload_checks_and_starts_nothing(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    await p.ensure_model_loaded()
    assert no_server_ran(tmp_path) and not p.is_model_loaded() and p._audiocpp_slot().pending == 0


# -- what an alias of the transformers days still says ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model,another", [
    ("openai/whisper-large-v3", True),
    ("openai/whisper-small", True),
    ("mlx-community/whisper-large-v3-mlx", True),
    ("distil-whisper/distil-large-v3", True),
    ("mlx-community/whisper-large-v3-turbo", False),                      # the same weights, another owner
    ("OpenAI/Whisper-Large-v3-Turbo", False),
    ("large-v3-turbo", False),
    ("", False),
    (None, False),
])
async def test_another_model_is_heard_by_large_v3_turbo_with_one_warning_and_a_note(
        tmp_path, monkeypatch, caplog, model, another):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, model=model)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            for _ in range(2):
                answer = await p.transcribe(str(a_voice(tmp_path)))
                assert answer["provider"] == "local_whisper_audiocpp" and answer["model"] == TURBO
            # a reload builds a new object of the same alias and model: not said again
            await provider(monkeypatch, model=model).transcribe(str(a_voice(tmp_path)))
        said = [r.getMessage() for r in caplog.records if "is heard by Whisper large-v3-turbo" in r.getMessage()]
        assert len(said) == (1 if another else 0)
        notes = local_whisper_notes({"turbo": p})
        assert [n["alias"] for n in notes] == (["turbo"] if another else [])
        assert not another or (model in said[0] and model in notes[0]["why"] and set(notes[0]) == {"alias", "why"})
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,call,refused", [
    ("transcribe", None, False),
    ("translate", None, True),
    (" Translate ", None, True),
    ("transcribe", "translate", True),
    ("translate", "transcribe", False),                                   # the call's own word wins
    (None, None, False),
])
async def test_a_translation_is_refused_with_its_reason_and_starts_nothing(
        tmp_path, monkeypatch, configured, call, refused):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, task=configured)
    try:
        if not refused:
            assert (await p.transcribe(str(a_voice(tmp_path)), task=call))["text"]
            return
        with pytest.raises(RuntimeError, match="does not translate") as err:
            await p.transcribe(str(a_voice(tmp_path)), task=call)
        assert ("'turbo'" in str(err.value)) is (call is None)            # the alias is named when it is the one asking
        assert no_server_ran(tmp_path)
    finally:
        await stop_all()


def test_the_notes_say_one_thing_of_each_local_alias_the_refusal_first(monkeypatch):
    from types import SimpleNamespace
    notes = local_whisper_notes({
        "plain": provider(monkeypatch, alias="plain"),
        "both": provider(monkeypatch, alias="both", task="translate", model="openai/whisper-small"),
        "small": provider(monkeypatch, alias="small", model="openai/whisper-small"),
        "cloud": SimpleNamespace(config={"type": "openai_compatible"}, model_name="whisper-1", task="translate"),
        "bare": object(),
    })
    assert [n["alias"] for n in notes] == ["both", "small"]
    assert "translate" in notes[0]["why"] and "openai/whisper-small" in notes[1]["why"]


@pytest.mark.asyncio
async def test_the_retired_settings_are_ignored_and_never_refused(tmp_path, monkeypatch, caplog):
    audiocpp_here(tmp_path, monkeypatch)
    old = dict(temperature=0.4, temperature_fallback=[0.0, 0.5], compression_ratio_threshold=2.4, logprob_threshold=-2.0,
               no_speech_threshold=0.3, condition_on_prev_tokens=True, compile_model=True, use_flash_attention=True,
               batch_size=2, chunk_length_s=10, lazy_loading=False, model_child=True)
    assert set(old) == set(wp.RETIRED_KEYS)
    with caplog.at_level(logging.DEBUG, logger=wp.logger.name):
        p = provider(monkeypatch, alias="tuned", **old)
    try:
        assert (await p.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper_audiocpp"
        [request] = [r["request"] for r in runs(tmp_path / "record")]
        assert not set(old) & set(request)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == wp.logger.name]
        assert local_whisper_notes({"tuned": p}) == []
    finally:
        await stop_all()


# -- the CPU twin ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cpu_alias_hears_on_audio_cpp_with_backend_cpu_and_holds_no_card(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, device="cpu")
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["provider"] == "local_whisper_audiocpp"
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

    async def choose(lease, what, expected_s, audio_s, vram_mib=None, song=False):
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
        # the neighbour: a GPU alias whose server does not start is the call's own error
        with pytest.raises(RuntimeError, match="did not start") as err:
            await p2.transcribe(str(a_voice(tmp_path)))
        assert not isinstance(err.value, (TwinDidNotLoad, ModelNotCachedError))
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
