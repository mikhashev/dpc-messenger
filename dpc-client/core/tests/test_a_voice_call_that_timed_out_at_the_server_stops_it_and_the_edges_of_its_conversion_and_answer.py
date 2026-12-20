"""Review of 1b7f473a (Zcode, Anti), `AudioCppTranscriber`:

- **A request that timed out at the server stops it**, as a cancel does: the server goes on with the abandoned run and
  the next call would find it busy. A timeout before the request went out (the conversion), and an answer that refuses,
  leave the server alone.
- **The retry without `return_timestamps` decides for itself** whether a request is at the server.
- **A failed conversion's message carries no path** (the ffmpeg error quotes the files it was given), and a boolean is
  no length of audio.

Server: `_fake_audiocpp_server.py`; ffmpeg is a stand-in.
"""

import asyncio
import subprocess
from pathlib import Path

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.identity import MediaTools
from tests.test_a_whisper_call_on_audio_cpp_is_serialized_cancelled_honestly_answers_strictly_and_declares_its_peak import (  # noqa: F401
    ffmpeg, here, runner_raising,
)
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, runs,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import starts

HOME = "C:/Users/<user>"


def _short_timeout(engine, monkeypatch, seconds=0.5):
    """Every request is given `seconds` to be answered (no extra for loading the package)."""
    monkeypatch.setattr(engine, "_run_timeout_s", lambda audio_s: seconds)
    monkeypatch.setattr(engine, "_load_timeout_s", lambda model_id: 0.0)


# -- a timeout ---------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_that_timed_out_at_the_server_stops_it_and_the_next_call_starts_a_fresh_one(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    _short_timeout(engine, monkeypatch)
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.transcribe(a_voice(tmp_path))
        assert err.value.code == "engine_unreachable" and len(runs(record)) == 1
        assert not engine.alive() and not engine.card_lease.granted, "the abandoned run is not left on the card"
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_call_after_a_timeout_is_heard_on_a_server_started_again(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    with monkeypatch.context() as m:
        _short_timeout(engine, m)
        try:
            with pytest.raises(MusicEngineError):
                await engine.transcribe(a_voice(tmp_path))
            _short_timeout(engine, m, 30.0)      # the second call is not the one under test for a timeout
            monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "0")
            assert (await engine.transcribe(a_voice(tmp_path)))["text"]
            assert len(starts(record)) == 2 and engine.alive()
        finally:
            await engine.shutdown()


@pytest.mark.asyncio
async def test_a_conversion_that_timed_out_before_the_request_leaves_a_warm_server_alone(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch)
    try:
        await engine.transcribe(a_voice(tmp_path))                                   # warm
        monkeypatch.setattr(MediaTools, "discover", classmethod(lambda cls, runner=None: MediaTools(
            ffmpeg="ffmpeg", ffprobe=None, runner=runner_raising(subprocess.TimeoutExpired(["ffmpeg", "x"], 600)))))
        with pytest.raises(MusicEngineError) as err:
            await engine.transcribe(a_voice(tmp_path))
        assert err.value.code == "decode_failed"
        assert engine.alive() and len(starts(record)) == 1 and len(runs(record)) == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_an_answer_that_refuses_leaves_the_server_alone(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "whisper_no_text")
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.transcribe(a_voice(tmp_path))
        assert err.value.code == "engine_refused" and engine.alive() and len(runs(record)) == 1
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("code, cause, timed_out", [
    ("engine_unreachable", "timeout", True),
    ("engine_unreachable", "connect", False),     # a server that is gone: nothing to stop
    ("decode_failed", "timeout", False),          # the conversion's own timeout is no request's
    ("engine_refused", "timeout", False),
])
def test_only_a_request_that_gave_up_waiting_is_a_timeout(code, cause, timed_out):
    import httpx
    exc = MusicEngineError(code, "x")
    exc.__cause__ = httpx.ReadTimeout("t") if cause == "timeout" else httpx.ConnectError("c")
    assert ac._timed_out(exc) is timed_out
    assert ac._timed_out(MusicEngineError("engine_unreachable", "no cause")) is False


# -- the retry without return_timestamps -----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_sent, stopped", [(False, False), (True, True)])
async def test_a_cancel_in_the_retry_stops_the_server_only_when_the_retry_was_sent(tmp_path, monkeypatch, retry_sent, stopped):
    home, record, engine = here(tmp_path, monkeypatch)
    seen, calls = [], []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        seen.append(reason)
        return await real(reason, **kw)

    async def run_task(model_id, request, **kw):
        calls.append(dict(request))
        if len(calls) == 1:
            kw["on_sent"]()        # answered: the server refuses the option and runs nothing
            raise MusicEngineError("engine_refused", "POST /v1/tasks/run answered 400: return_timestamps is refused")
        if retry_sent:
            kw["on_sent"]()
        raise asyncio.CancelledError()
    try:
        await engine.transcribe(a_voice(tmp_path))                               # the server is warm
        monkeypatch.setattr(engine, "stop", stop)
        monkeypatch.setattr(engine, "run_task", run_task)
        with pytest.raises(asyncio.CancelledError):
            await engine.transcribe(a_voice(tmp_path))
        assert [("return_timestamps" in c) for c in calls] == [True, False]
        assert seen == ([ac.CANCEL_STOP] if stopped else []) and engine.alive() is not stopped
    finally:
        await engine.shutdown()


# -- the conversion's message ----------------------------------------------------------------------------------------------


def _failing(stderr: bytes):
    class Failing:
        returncode = 1

    Failing.stderr = stderr
    return MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=lambda cmd, *, timeout: Failing())


@pytest.mark.parametrize("stderr", [
    f"Error opening input file {HOME}/private dir/voice.ogg.\nError opening input files: Invalid data".encode(),
    f"{HOME}/private dir/voice.ogg: Invalid data found when processing input".replace("/", "\\").encode(),   # Windows
    f"[in#0] Error opening input: No such file or directory\n{HOME}/other/place/in.wav: Permission denied".encode(),
])
def test_a_conversion_that_fails_keeps_ffmpegs_words_and_loses_every_path(tmp_path, stderr):
    source = Path(HOME) / "private dir" / "voice.ogg"     # never touched on disk: the runner is a stand-in
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(source, tmp_path / "temp" / "in.wav", rate=16000, channels=1, tools=_failing(stderr))
    message = err.value.message
    assert err.value.code == "decode_failed" and "voice.ogg" in message and "(rc 1)" in message
    assert "private" not in message and "other" not in message and "Users" not in message and HOME not in message
    assert any(word in message for word in ("Invalid data", "Permission denied", "No such file")), "ffmpeg's words stay"


def test_the_destination_the_runner_quotes_loses_its_folder_too(tmp_path):
    dest = tmp_path / "temp" / "in.wav"
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(Path(HOME) / "voice.ogg", dest, rate=16000, channels=1,
                         tools=_failing(f"Could not write header for output file {dest}".encode()))
    assert str(tmp_path) not in err.value.message and "in.wav" in err.value.message


def test_a_conversion_error_with_no_path_in_it_is_unchanged(tmp_path):
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(tmp_path / "voice.ogg", tmp_path / "in.wav", rate=16000, channels=1,
                         tools=_failing(b"Stream map '0:a:0' matches no streams. and/or a/b/c"))
    assert "Stream map '0:a:0' matches no streams. and/or a/b/c" in err.value.message


def test_the_path_is_cut_before_the_message_is_shortened_to_its_tail(tmp_path):
    # a long error whose path would be cut in two by the 400-character tail if it were cut first
    stderr = (b"x" * 380 + f" {HOME}/private/voice.ogg: bad".encode())
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(Path(HOME) / "private" / "voice.ogg", tmp_path / "in.wav", rate=16000, channels=1,
                         tools=_failing(stderr))
    assert "private" not in err.value.message and "Users" not in err.value.message


# -- a boolean is no length ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("audio_s, duration", [
    (True, 4.0), (False, 4.0),            # the last word's end, as when no length is known
    (None, 4.0), (0, 4.0), (-3, 4.0),
    (9.0, 9.0), (9, 9.0),                 # a real length is believed
])
def test_a_boolean_audio_length_is_not_used_as_the_duration(audio_s, duration):
    result = {"text": "hi", "words": [{"word": "a", "start_sample": 0, "end_sample": 64000}]}
    assert ac.AudioCppTranscriber._answer(result, "auto", audio_s)["duration"] == duration
