"""A call audio.cpp's Whisper fails on is that call's error: there is no other Whisper to hear it, and the cascade goes on to
the provider the person configured next (ADR-058, the retirement amendment of 2026-12-24).

- the server did not start, answered an error or "busy", timed out or answered something malformed: the error says so and
  the server is stopped, so that the next call starts a fresh one;
- the language it cannot detect and a file ffmpeg cannot convert are no fault of the server's: it stays warm;
- a cancel, the card's line refusing the call and a stopping backend are what they are;
- the voice settings' answer carries `local_whisper_notes`.

The server is `_fake_audiocpp_server.py`, a real child process; ffmpeg and the card are fakes.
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
from tests._audiocpp_whisper_helpers import (  # noqa: F401  (`ffmpeg` is the autouse fixture)
    audiocpp_here, ffmpeg, provider, stop_all,
)
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs, until, voice_env,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import starts


def failing(monkeypatch, p, error):
    """This alias's engine, its `transcribe` replaced by one that raises `error`."""
    engine = p._audiocpp_slot().engine

    async def transcribe(*a, **kw):
        raise error

    monkeypatch.setattr(engine, "transcribe", transcribe)
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize("device", ["cuda", "cpu"])                        # a CPU server has no lease to ask it to let go
@pytest.mark.parametrize("modes,words", [
    ("exit_at_start", "did not start"),
    ("fail_run", "invalid_request_error"),
    ("busy_run", "server_busy"),
    ("whisper_no_text", "text"),
])
async def test_a_server_that_failed_is_stopped_the_error_says_why_and_the_next_call_starts_a_fresh_one(
        tmp_path, monkeypatch, caplog, device, modes, words):
    audiocpp_here(tmp_path, monkeypatch, modes=modes)
    p = provider(monkeypatch, device=device)
    try:
        with caplog.at_level(logging.WARNING, logger=wp.logger.name):
            with pytest.raises(RuntimeError, match="Local Whisper transcription failed") as err:
                await p.transcribe(str(a_voice(tmp_path)), purpose="voice")
        assert words in str(err.value) and not isinstance(err.value, ModelNotCachedError)
        slot = wp._AUDIOCPP_SLOTS[("turbo", device == "cpu")]
        assert not slot.engine.alive() and not slot.engine.busy and slot.pending == 0
        failed = [r for r in caplog.records if "audio.cpp failed at a call" in r.getMessage()]
        assert len(failed) == (0 if modes == "exit_at_start" else 1)      # a failed start is said by the engine
        voice_env(monkeypatch, tmp_path / "well")
        assert (await p.transcribe(str(a_voice(tmp_path))))["provider"] == "local_whisper_audiocpp"
        assert len(starts(tmp_path / "well")) == 1
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,kept", [
    (MusicEngineError("engine_unreachable", "audio.cpp Whisper (turbo) did not answer POST /v1/tasks/run: timed out"), False),
    (MusicEngineError("insufficient_resources", "POST /v1/tasks/run answered 507 (insufficient_memory): no room"), False),
    (MusicEngineError("decode_failed", "ffmpeg could not convert voice.ogg to WAV at 16000 Hz (rc 1): bad data"), True),
    (MusicEngineError(ac.AUTO_UNSUPPORTED_CODE, ac.AUTO_UNSUPPORTED), True),
])
async def test_only_a_failure_of_the_servers_own_stops_a_warm_server(tmp_path, monkeypatch, error, kept):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    try:
        await p.transcribe(str(a_voice(tmp_path)))
        engine = failing(monkeypatch, p, error)
        with pytest.raises(RuntimeError) as err:
            await p.transcribe(str(a_voice(tmp_path)))
        assert error.message in str(err.value) and engine.alive() is kept
    finally:
        await stop_all()


@pytest.mark.asyncio
async def test_a_cancel_is_a_cancel(tmp_path, monkeypatch):
    audiocpp_here(tmp_path, monkeypatch, modes="slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    p = provider(monkeypatch)
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await until(lambda: len(runs(tmp_path / "record")) == 1, "the request at the server")
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert p._active_transcriptions == 0 and p._audiocpp_slot().pending == 0
    finally:
        await stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,kind", [
    (LeaseWaitedTooLong("the card is busy with a song"), LeaseWaitedTooLong),          # the card's line refused it
    (ac.TranscriberDidNotStart("card_busy", "audio.cpp Whisper (turbo) cannot start now: busy"), RuntimeError),
    (ac.TranscriberDidNotStart("backend_stopping", "the backend is stopping"), RuntimeError),
])
async def test_a_refusal_of_the_cards_line_keeps_its_type_and_a_refused_start_its_words(
        tmp_path, monkeypatch, error, kind):
    audiocpp_here(tmp_path, monkeypatch)
    p = provider(monkeypatch)
    failing(monkeypatch, p, error)
    with pytest.raises(kind) as err:
        await p.transcribe(str(a_voice(tmp_path)))
    assert (err.value is error) if kind is LeaseWaitedTooLong else (error.message in str(err.value))
    assert not isinstance(err.value, wp.TwinDidNotLoad)


@pytest.mark.asyncio
async def test_the_voice_transcription_get_carries_the_notes_and_survives_providers_it_cannot_read(
        tmp_path, monkeypatch):
    from dpc_client_core.settings import Settings
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    p = provider(monkeypatch, alias="small", model="openai/whisper-small")
    voice = VoiceService(llm_manager=SimpleNamespace(providers={"small": p, "plain": provider(monkeypatch, alias="plain")}),
                         settings=Settings(tmp_path), local_api=SimpleNamespace())
    config = await voice.get_voice_transcription_config()
    assert config["status"] == "success" and [n["alias"] for n in config["local_whisper_notes"]] == ["small"]
    assert "enabled" in config and "provider_priority" in config
    # the setting goes and the note with it, with no call between
    p.model_name = "openai/whisper-large-v3-turbo"
    assert (await voice.get_voice_transcription_config())["local_whisper_notes"] == []
    for manager in (SimpleNamespace(providers={}), SimpleNamespace()):
        voice.llm_manager = manager
        config = await voice.get_voice_transcription_config()
        assert config["status"] == "success" and config["local_whisper_notes"] == []
