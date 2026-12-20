"""A voice call audio.cpp's Whisper cannot hear is heard by the transformers Whisper, and the person is told why (Mike's call,
team chat 975, 2026-12-20; the reviewers proposed the conditions).

- a key audio.cpp's Whisper lacks keeps the call on the transformers Whisper with the WARNING, as before, and the voice
  settings carry the reason for that alias (`audiocpp_fallbacks`), read from the setting, so it goes when the setting does;
- audio.cpp failing at the call (the server did not start, answered an error or "busy", timed out, answered something
  malformed) stops the failed server first, so that the transformers Whisper does not load on top of it, then the call is
  heard there, with one WARNING; the same note says so until audio.cpp hears a call again;
- no fallback for a cancel, the card's line refusing the call (`LeaseRefusal`, `card_busy`) or the backend stopping, nor for
  the explained refusal of `language=auto`: those stay what they are, and the transformers Whisper is never asked;
- where the transformers Whisper cannot run (the voice-memory extra missing, its model not downloaded) the person gets
  audio.cpp's own error and that fact, not the transformers' error; any other error of the transformers path is its own.

The server is `_fake_audiocpp_server.py`, a real child process; the transformers side, torch and the card are fakes.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from dpc_client_core.managers.card_lease import LeaseWaitedTooLong
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.voice_service import VoiceService
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs, until,
)
from tests.test_a_voice_message_is_heard_by_whisper_on_audio_cpp_when_it_is_here_and_by_transformers_otherwise import (
    audiocpp_here, ffmpeg, provider, stop_all,   # noqa: F401  (the autouse fixture)
)


@pytest.fixture(autouse=True)
def no_notes(monkeypatch):
    """The notes are module state; each test starts with none."""
    monkeypatch.setattr(wp, "_AUDIOCPP_FALLBACKS", {})


def watch_loads(monkeypatch, p, seen):
    """What the transformers model finds when it loads: is the audio.cpp server of this alias still up?"""
    real = p._load_model

    def load():
        seen.append(any(k[0] == p.alias and slot.engine.alive() for k, slot in wp._AUDIOCPP_SLOTS.items()))
        real()

    monkeypatch.setattr(p, "_load_model", load)


def failing(monkeypatch, p, error):
    """This alias's engine, its `transcribe` replaced by one that raises `error`."""
    engine = p._audiocpp_slot().engine

    async def transcribe(*a, **kw):
        raise error

    monkeypatch.setattr(engine, "transcribe", transcribe)
    return engine


# -- a failure of audio.cpp is heard by the transformers Whisper ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("modes,words", [
    ("exit_at_start", "did not start"),       # the server did not start (`TranscriberDidNotStart`)
    ("fail_run", "invalid_request_error"),    # the server answered an error
    ("busy_run", "server_busy"),              # the server answered "busy"
])
async def test_a_server_that_did_not_start_or_answered_an_error_is_stopped_and_the_transformers_whisper_hears_the_call(
        tmp_path, monkeypatch, caplog, modes, words):
    audiocpp_here(tmp_path, monkeypatch, modes=modes)
    p = provider(monkeypatch)
    up_at_load: list = []
    watch_loads(monkeypatch, p, up_at_load)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            answer = await p.transcribe(str(a_voice(tmp_path)), purpose="voice")
        assert answer["provider"] == "local_whisper" and len(p.ran) == 1 and p.loads == 1
        assert up_at_load == [False]                                    # the failed server was stopped first
        engine = wp._AUDIOCPP_SLOTS[("turbo", False)].engine
        assert not engine.alive() and not engine.busy
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
                    and "audio.cpp failed" in r.getMessage()]
        assert len(warnings) == 1 and words in warnings[0] and "transformers Whisper" in warnings[0]
        # the voice settings say so, for this alias and with the reason
        [note] = wp.audiocpp_fallbacks({"turbo": p})
        assert note["alias"] == "turbo" and note["engine"] == "transformers" and words in note["why"]
        assert note["why"].startswith("audio.cpp failed on the last call: ")
        assert "transformers" not in note["why"]                        # the settings line already says the engine
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_on_the_cpu_no_card_lease_stops_the_failed_server_so_the_call_itself_must_stop_it_first(
        tmp_path, monkeypatch):
    """On a GPU alias the transformers lease would ask an idle audio.cpp lease to let go; a CPU server has no lease
    (`NoCard`), and the transformers model would load into RAM beside a server that hears nothing."""
    audiocpp_here(tmp_path, monkeypatch, modes="fail_run")
    p = provider(monkeypatch, device="cpu")
    up_at_load: list = []
    watch_loads(monkeypatch, p, up_at_load)
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["provider"] == "local_whisper" and len(p.ran) == 1
        assert up_at_load == [False] and not wp._AUDIOCPP_SLOTS[("turbo", True)].engine.alive()
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    MusicEngineError("engine_unreachable", "audio.cpp Whisper (turbo) did not answer POST /v1/tasks/run: timed out"),
    MusicEngineError("engine_refused", "audio.cpp answered a transcription with no `text` string (its fields: words)"),
    MusicEngineError("insufficient_resources", "POST /v1/tasks/run answered 507 (insufficient_memory): no room"),
    ac.TranscriberDidNotStart("port_taken", "audio.cpp Whisper (turbo) cannot start: the port is taken"),
])
async def test_a_timeout_a_malformed_answer_and_a_start_that_failed_are_heard_by_the_transformers_whisper_too(
        tmp_path, monkeypatch, error):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    failing(monkeypatch, p, error)
    try:
        answer = await p.transcribe(str(a_voice(tmp_path)), language="ru")
        assert answer["provider"] == "local_whisper" and len(p.ran) == 1
        assert p.ran[0][1]["language"] == "ru"                          # the language the caller gave goes on
        [note] = wp.audiocpp_fallbacks({"turbo": p})
        assert error.message in note["why"]
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,kept", [
    (MusicEngineError("decode_failed", "ffmpeg could not convert voice.ogg to WAV at 16000 Hz (rc 1): bad data"), True),
    (MusicEngineError("engine_refused", "POST /v1/tasks/run answered 400: bad request"), False),   # the neighbour
])
async def test_a_file_ffmpeg_cannot_convert_leaves_the_warm_server_and_no_note_and_is_heard_by_transformers(
        tmp_path, monkeypatch, error, kept):
    """The file's fault, not the server's (Zcode, team chat 983): the warm server stays and nothing blames audio.cpp. On
    the CPU, where no card lease asks the server to yield to the transformers model, so only the call could stop it."""
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, device="cpu")
    try:
        await p.transcribe(str(a_voice(tmp_path)))                       # warms the server
        engine = wp._AUDIOCPP_SLOTS[("turbo", True)].engine
        assert engine.alive()
        failing(monkeypatch, p, error)
        answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["provider"] == "local_whisper" and len(p.ran) == 1
        assert engine.alive() is kept
        assert (wp.audiocpp_fallbacks({"turbo": p}) == []) is kept
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_note_stays_until_audio_cpp_hears_a_call_again_and_goes_when_the_alias_no_longer_routes_there(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    engine = failing(monkeypatch, p, MusicEngineError("engine_unreachable", "timed out"))
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        assert [n["alias"] for n in wp.audiocpp_fallbacks({"turbo": p})] == ["turbo"]
        await p.transcribe(str(a_voice(tmp_path)))                      # failed again: still one note, not two
        assert len(wp.audiocpp_fallbacks({"turbo": p})) == 1
        assert p.model_loaded                                           # the fallback left the transformers model up
        monkeypatch.delattr(engine, "transcribe")                       # audio.cpp is well again
        # the call waits in the card's line for that model, which lets go: an audio.cpp call is not a use of it
        answer = await asyncio.wait_for(p.transcribe(str(a_voice(tmp_path))), 20)
        assert answer["provider"] == "local_whisper_audiocpp" and not p.model_loaded
        assert wp.audiocpp_fallbacks({"turbo": p}) == []
        # the neighbour: a note of an alias a reload no longer routes to audio.cpp is dropped with it
        wp._AUDIOCPP_FALLBACKS["turbo"] = "audio.cpp failed on the last call (x)"
        wp.retire_audiocpp_slots([])
        assert wp._AUDIOCPP_FALLBACKS == {}
    finally:
        await stop_all()


# -- what stays what it is -------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cancel_is_a_cancel_and_the_transformers_whisper_is_never_asked(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    p = provider(monkeypatch)
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the request at the server")
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert (p.loads, p.ran) == (0, []) and wp.audiocpp_fallbacks({"turbo": p}) == []
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,kind", [
    (LeaseWaitedTooLong("the card is busy with a song"), LeaseWaitedTooLong),          # the card's line refused it
    (ac.TranscriberDidNotStart("card_busy", "audio.cpp Whisper (turbo) cannot start now: busy"), RuntimeError),
    (ac.TranscriberDidNotStart("backend_stopping", "the backend is stopping"), RuntimeError),
])
async def test_a_refusal_of_the_cards_line_or_a_stopping_backend_is_not_a_failure_of_audio_cpp(
        tmp_path, monkeypatch, error, kind):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    failing(monkeypatch, p, error)
    try:
        with pytest.raises(kind) as err:
            await p.transcribe(str(a_voice(tmp_path)))
        assert type(err.value) is kind or isinstance(err.value, kind)
        assert (p.loads, p.ran) == (0, []) and wp.audiocpp_fallbacks({"turbo": p}) == []
        if kind is RuntimeError:
            assert "Local Whisper transcription failed" in str(err.value) and error.message in str(err.value)
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_the_explained_refusal_of_language_auto_is_never_heard_by_the_transformers_whisper(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="whisper_upstream")
    p = provider(monkeypatch)
    try:
        with pytest.raises(RuntimeError, match="language=auto"):
            await p.transcribe(str(a_voice(tmp_path)))
        assert (p.loads, p.ran) == (0, []) and wp.audiocpp_fallbacks({"turbo": p}) == []
        # the same, by the code the engine gives it
        failing(monkeypatch, p, MusicEngineError(ac.AUTO_UNSUPPORTED_CODE, ac.AUTO_UNSUPPORTED))
        with pytest.raises(RuntimeError, match="language=auto"):
            await p.transcribe(str(a_voice(tmp_path)))
        assert (p.loads, p.ran) == (0, [])
        # the neighbour: the same binary hears a call that names the language, so there is nothing to fall back from
        monkeypatch.delattr(p._audiocpp_slot().engine, "transcribe")
        assert (await p.transcribe(str(a_voice(tmp_path)), language="ru"))["provider"] == "local_whisper_audiocpp"
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_cpu_twin_whose_server_did_not_start_still_sends_the_call_to_the_cards_line(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="exit_at_start")
    twin = provider(monkeypatch)._the_cpu_twin()
    try:
        with pytest.raises(wp.TwinDidNotLoad):
            await twin.transcribe(str(a_voice(tmp_path)))
        assert wp.audiocpp_fallbacks({"turbo": twin}) == []
    finally:
        await stop_all()


# -- where the transformers Whisper cannot take over ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cannot", [
    ImportError("local Whisper transcription needs the voice-memory extra (not installed)"),
    ModelNotCachedError("openai/whisper-large-v3-turbo", "C:/Users/<user>/.cache/huggingface"),
])
async def test_when_the_transformers_whisper_cannot_run_the_person_gets_audio_cpps_error_and_that_fact(
        tmp_path, monkeypatch, cannot):
    audiocpp_here(tmp_path, monkeypatch, modes="fail_run")
    p = provider(monkeypatch)

    def load():
        raise cannot

    monkeypatch.setattr(p, "_load_model", load)
    try:
        with pytest.raises(RuntimeError) as err:
            await p.transcribe(str(a_voice(tmp_path)))
        message = str(err.value)
        assert message.startswith("Local Whisper transcription failed: ")
        assert "invalid_request_error" in message and "transformers Whisper could not take over" in message
        assert err.value.__cause__ is cannot
        assert not wp._AUDIOCPP_SLOTS[("turbo", False)].engine.alive()  # and the failed server is stopped all the same
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_any_other_error_of_the_transformers_path_is_its_own(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="fail_run")
    p = provider(monkeypatch)

    def load():
        raise RuntimeError("CUDA out of memory during Whisper load")

    monkeypatch.setattr(p, "_load_model", load)
    try:
        with pytest.raises(RuntimeError) as err:
            await p.transcribe(str(a_voice(tmp_path)))
        assert "CUDA out of memory" in str(err.value) and "could not take over" not in str(err.value)
    finally:
        await stop_all()


# -- a key audio.cpp lacks, and the voice settings' answer -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_key_audio_cpp_lacks_keeps_the_call_on_transformers_with_the_warning_and_the_note_goes_with_the_key(
        tmp_path, monkeypatch, caplog):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, alias="tuned", no_speech_threshold=0.3)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            answer = await p.transcribe(str(a_voice(tmp_path)))
        assert answer["provider"] == "local_whisper" and len(p.ran) == 1
        assert any("`no_speech_threshold`" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
        [note] = wp.audiocpp_fallbacks({"tuned": p})
        assert note == {"alias": "tuned", "engine": "transformers", "why": note["why"]}
        assert note["why"] == "audio.cpp's Whisper has no `no_speech_threshold`, which this alias sets"
        # the setting goes: the note goes with it, with no call between
        p.no_speech_threshold = 0.6
        assert wp.audiocpp_fallbacks({"tuned": p}) == []
        # the neighbour: another key, and an alias that sets none
        p.task = "translate"
        assert "task=translate" in wp.audiocpp_fallbacks({"tuned": p})[0]["why"]
        p.task = "transcribe"
        assert wp.audiocpp_fallbacks({"plain": provider(monkeypatch, alias="plain")}) == []
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_no_note_where_audio_cpp_is_not_here_even_for_a_key_it_lacks(tmp_path, monkeypatch):
    audiocpp_here(tmp_path / "no-binary", monkeypatch, binary=False)
    p = provider(monkeypatch, alias="tuned", no_speech_threshold=0.3)
    assert wp.audiocpp_fallbacks({"tuned": p}) == []                    # nobody without this build is told of it
    audiocpp_here(tmp_path / "no-package", monkeypatch, package=False)
    assert wp.audiocpp_fallbacks({"tuned": p}) == []
    audiocpp_here(tmp_path / "both", monkeypatch)
    assert len(wp.audiocpp_fallbacks({"tuned": p})) == 1                # with the binary and the package it is
    monkeypatch.setattr(wp, "_audiocpp_source", None)
    assert wp.audiocpp_fallbacks({"tuned": p}) == []


@pytest.mark.asyncio
async def test_a_cpu_twins_note_is_listed_under_its_own_alias_and_a_provider_that_is_not_local_whisper_is_skipped(
        tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    wp._AUDIOCPP_FALLBACKS["turbo@cpu"] = "audio.cpp failed on the last call (x): it was heard by the transformers Whisper"
    wp._AUDIOCPP_FALLBACKS["gone@cpu"] = "audio.cpp failed on the last call (y): it was heard by the transformers Whisper"
    notes = wp.audiocpp_fallbacks({"turbo": p, "openai": SimpleNamespace(config={"type": "openai_compatible"})})
    assert [n["alias"] for n in notes] == ["turbo@cpu"]                  # `gone` is not a provider here


@pytest.mark.asyncio
async def test_the_voice_transcription_get_carries_the_notes_and_survives_a_provider_it_cannot_read(
        tmp_path, monkeypatch):
    from dpc_client_core.settings import Settings
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch, alias="tuned", no_speech_threshold=0.3)
    voice = VoiceService(llm_manager=SimpleNamespace(providers={"tuned": p}), settings=Settings(tmp_path),
                         local_api=SimpleNamespace())
    config = await voice.get_voice_transcription_config()
    assert config["status"] == "success" and [n["alias"] for n in config["audiocpp_fallbacks"]] == ["tuned"]
    assert "enabled" in config and "provider_priority" in config      # the rest of the answer is as it was
    # the neighbour: no providers, and a manager with none to read, answer an empty list and the same settings
    voice.llm_manager = SimpleNamespace(providers={})
    assert (await voice.get_voice_transcription_config())["audiocpp_fallbacks"] == []
    voice.llm_manager = SimpleNamespace()
    config = await voice.get_voice_transcription_config()
    assert config["status"] == "success" and config["audiocpp_fallbacks"] == []
