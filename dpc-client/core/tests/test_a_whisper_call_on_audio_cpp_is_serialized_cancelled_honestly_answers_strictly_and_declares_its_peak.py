"""One call of the voice provider's own audio.cpp server (`AudioCppTranscriber.transcribe`), the edges of it:

- **One call on the server at a time.** The lease's use is re-entrant and audio.cpp queues a second request for up to its
  busy timeout, so the calls are serialized here.
- **A cancel stops the server only when this call's own request reached it**, and the stop is finished when the
  cancellation reaches the caller. A call cancelled while it waits, converts its input or starts the server leaves a
  server alone that may be hearing another call, and the next call never starts on a server that is still dying.
- **A conversion that times out or cannot run is the module's error** with no path in it.
- **A malformed answer is an error**, "no speech" (`text: ""`) is an empty success; the language is the project's word.
- **The peak is declared** (measured 1364 MiB, declared 1400), so L11 can place a voice call beside a busy music lease
  when the arithmetic fits, and does not when it does not.

The server is `_fake_audiocpp_server.py` (default answer as the real C++ ASR's: no `audio_duration_ms`); ffmpeg is a
stand-in.
"""

import asyncio
import logging
import subprocess
import time
from pathlib import Path

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.managers.card_lease import LeaseWaitedTooLong
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import engine_base
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.yue2 import Yue2Server
from tests._card_lease_helpers import BOUND, fast, hold_open, music, nothing_left, until as lease_until  # noqa: F401
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, make_transcriber, runs, until, voice_env, whisper_package,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    RecordedFfmpeg, install_binary, starts,
)


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch):
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg())))
    monkeypatch.setattr(engine_base, "STOP_GRACE_S", 1.0)   # the fake finishes a slow run before it stops: the kill ends it


def here(tmp_path, monkeypatch, modes="", **kw):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, modes)
    return home, record, make_transcriber(home, **kw)


# -- serialized, and a cancel that is honest ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_calls_at_once_go_to_the_server_one_after_the_other(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "1")
    try:
        first = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        second = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await until(lambda: len(runs(record)) == 1, "the first request")
        await asyncio.sleep(0.5)
        assert len(runs(record)) == 1                        # the second waits at the gate, not at the server's queue
        answers = await asyncio.wait_for(asyncio.gather(first, second), 30)
        assert [a["text"] for a in answers] == ["heard in ru. second part"] * 2
        assert len(runs(record)) == 2 and len(starts(record)) == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_cancel_of_the_call_whose_request_is_at_the_server_has_stopped_it_when_the_cancel_arrives(
        tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    try:
        call = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await until(lambda: engine.busy and len(runs(record)) == 1, "the run to reach the server")
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert not engine.alive() and not engine.card_lease.granted     # no waiting for it: the stop was awaited
        # the neighbour: the next call starts a server again and is heard
        monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "0")
        assert (await engine.transcribe(a_voice(tmp_path)))["text"] and len(starts(record)) == 2
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_cancelled_call_that_waits_behind_another_leaves_the_server_to_the_one_that_hears(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "2")
    try:
        first = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await until(lambda: engine.busy and len(runs(record)) == 1, "the first run")
        second = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await asyncio.sleep(0.5)                                         # it holds a use of the lease and waits at the gate
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert engine.alive() and engine.busy                            # still hearing the first
        assert (await asyncio.wait_for(first, 30))["text"] == "heard in ru. second part"
        assert len(starts(record)) == 1 and len(runs(record)) == 1 and engine.alive()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_call_cancelled_while_it_converts_its_input_stops_nothing(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch)
    converting = []

    class Slow(RecordedFfmpeg):
        def __call__(self, cmd, *, timeout):
            converting.append(cmd)
            time.sleep(1.0)
            return super().__call__(cmd, timeout=timeout)

    try:
        await engine.transcribe(a_voice(tmp_path))                       # the server is up and warm
        monkeypatch.setattr(MediaTools, "discover", classmethod(
            lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=Slow())))
        call = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await until(lambda: converting, "the conversion")
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.sleep(1.2)                                         # the conversion thread ends
        assert engine.alive() and len(runs(record)) == 1                 # no request was sent, nothing to stop
        assert len(starts(record)) == 1
    finally:
        await engine.shutdown()


# -- the conversion ---------------------------------------------------------------------------------------------------------------


def runner_raising(exc):
    def run(cmd, *, timeout):
        raise exc
    return run


@pytest.mark.parametrize("exc,words", [
    (subprocess.TimeoutExpired(["ffmpeg", "-i", "C:/Users/<user>/private/voice.ogg", "C:/tmp/out.wav"], 600), "longer than"),
    (PermissionError(13, "denied", "C:/Users/<user>/private/ffmpeg.exe"), "could not be run"),
    (FileNotFoundError(2, "no such file", "C:/Users/<user>/private/ffmpeg.exe"), "could not be run"),
])
def test_a_conversion_that_times_out_or_cannot_run_is_the_modules_error_with_no_path(tmp_path, exc, words):
    tools = MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=runner_raising(exc))
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(tmp_path / "voice.ogg", tmp_path / "out" / "in.wav", rate=16000, channels=1, tools=tools)
    assert err.value.code == "decode_failed" and words in err.value.message and "voice.ogg" in err.value.message
    assert "private" not in err.value.message and "out.wav" not in err.value.message and str(tmp_path) not in err.value.message


def test_a_conversion_that_fails_keeps_its_own_error(tmp_path):
    class Failing:
        returncode, stderr = 1, b"no audio stream"
    tools = MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=lambda cmd, *, timeout: Failing())
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(tmp_path / "voice.ogg", tmp_path / "in.wav", rate=16000, channels=1, tools=tools)
    assert err.value.code == "decode_failed" and "no audio stream" in err.value.message


@pytest.mark.asyncio
async def test_a_call_whose_conversion_times_out_ends_in_that_error_and_leaves_the_server_usable(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch)
    monkeypatch.setattr(MediaTools, "discover", classmethod(lambda cls, runner=None: MediaTools(
        ffmpeg="ffmpeg", ffprobe=None, runner=runner_raising(subprocess.TimeoutExpired(["ffmpeg", str(tmp_path)], 600)))))
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.transcribe(a_voice(tmp_path))
        assert err.value.code == "decode_failed" and str(tmp_path) not in err.value.message
        monkeypatch.setattr(MediaTools, "discover", classmethod(
            lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg())))
        assert (await engine.transcribe(a_voice(tmp_path)))["text"]
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("cpu,audio_s,wanted", [
    (False, 60, 240.0), (False, 4.5, 129.0), (True, 60, 660.0), (True, 4.5, 327.0),
    (False, None, None), (True, 0, None), (False, -3, None), (True, True, None),
])
def test_the_run_timeout_is_from_the_audios_length_and_wider_on_the_cpu(tmp_path, cpu, audio_s, wanted):
    engine = make_transcriber(tmp_path / "dpc", "turbo@cpu" if cpu else "turbo", cpu=cpu)
    assert engine._run_timeout_s(audio_s) == wanted


# -- the answer ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("result", [
    {}, {"language": "ru", "words": []}, {"text": None}, {"text": 7}, {"text": ["a"]},
    {"words": [{"word": "a", "start_sample": 0, "end_sample": 1}]},
])
def test_an_answer_with_no_text_string_is_an_error_not_an_empty_success(result):
    with pytest.raises(MusicEngineError) as err:
        ac.AudioCppTranscriber._answer(result, "auto", 3.0)
    assert err.value.code == "engine_refused" and "`text`" in err.value.message


def test_no_speech_is_an_empty_success_and_text_is_stripped():
    answer = ac.AudioCppTranscriber._answer({"text": "", "language": "ru", "words": [], "timing": {"wall_ms": 1.0}}, "auto", 3.0)
    assert answer["text"] == "" and answer["segments"] == [] and answer["duration"] == 3.0
    assert ac.AudioCppTranscriber._answer({"text": "  hi  "}, "de", None)["text"] == "hi"
    # a `words` that is no list is no words, not a crash
    assert ac.AudioCppTranscriber._answer({"text": "hi", "words": 5}, "de", None)["segments"] == []


@pytest.mark.parametrize("reported,asked,wanted", [
    ("ru", "auto", "ru"), ("Russian", "auto", "ru"), ("RU", "auto", "ru"),
    (None, "auto", "unknown"), ("", "auto", "unknown"), ("auto", "auto", "unknown"),   # nothing named: the project's word
    (None, "de", "de"), ("", "de", "de"), ("fr", "de", "fr"),                          # what the server says wins
])
def test_the_language_is_the_projects_word_for_it(reported, asked, wanted):
    result = {"text": "x"} if reported is None else {"text": "x", "language": reported}
    assert ac.AudioCppTranscriber._answer(result, asked, None)["language"] == wanted


@pytest.mark.asyncio
async def test_a_server_that_answers_no_text_is_an_error_and_one_that_hears_no_speech_is_an_empty_success(
        tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch, "whisper_no_text")
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.transcribe(a_voice(tmp_path))
        assert err.value.code == "engine_refused"
        await engine.stop("swap")                                         # a server's mode is the one it started with
        voice_env(monkeypatch, record, "whisper_no_speech")
        answer = await engine.transcribe(a_voice(tmp_path))
        assert answer["text"] == "" and answer["segments"] == [] and answer["provider"] == "local_whisper_audiocpp"
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("modes,audio_s,duration", [
    ("", 9.0, 9.0),                              # the real answer has no `audio_duration_ms`: the caller's length
    ("", None, 4.0),                             # nor does the caller know it: the last word's end
    ("whisper_audio_duration", 9.0, 4.0),        # a server that does say it is believed
    ("whisper_audio_duration", None, 4.0),
])
async def test_the_duration_is_the_servers_when_it_says_one_else_the_callers_else_the_last_words(
        tmp_path, monkeypatch, modes, audio_s, duration):
    home, record, engine = here(tmp_path, monkeypatch, modes)
    try:
        answer = await engine.transcribe(a_voice(tmp_path), audio_s=audio_s)
        assert answer["duration"] == duration
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_fake_answers_as_the_real_asr_does_by_default(tmp_path, monkeypatch):
    home, record, engine = here(tmp_path, monkeypatch)
    try:
        await engine.transcribe(a_voice(tmp_path))
        result = await engine.run_task(ac.WHISPER_MODEL_ID, {"language": "auto", "return_timestamps": True},
                                       source=a_voice(tmp_path), rate=16000)
        assert set(result) == {"text", "language", "words", "timing"} and result["timing"] == {"wall_ms": 1.0}
    finally:
        await engine.shutdown()


# -- the peak -----------------------------------------------------------------------------------------------------------------------

TOTAL = 32623


def card(monkeypatch, free, total=TOTAL):
    monkeypatch.setattr(card_lease, "_READ_THE_CARD", lambda: (free, total))


def test_the_peak_is_declared_on_the_package_the_lease_and_nothing_else_declares_one_for_the_cpu(tmp_path):
    package = ac.WHISPER_PRECISIONS[ac.WHISPER_PRECISION]
    assert ac.WHISPER_VRAM_MIB == package.vram_mib == 1400 and "1364" in package.vram_note
    assert make_transcriber(tmp_path / "dpc").card_lease.vram_mib == 1400
    assert isinstance(make_transcriber(tmp_path / "dpc", "t@cpu", cpu=True).card_lease, ac.NoCard)   # holds no card


async def busy_music():
    m = music()
    over = asyncio.Event()
    task = asyncio.create_task(hold_open(m.lease, "music job J", over))
    await lease_until(lambda: m.lease.granted)
    return m, over, task


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_voice_call_is_granted_beside_a_busy_music_job_when_the_declared_peaks_fit(tmp_path, monkeypatch, caplog):
    home, record, engine = here(tmp_path, monkeypatch)
    need = Yue2Server.VRAM_ESTIMATE_MIB + ac.WHISPER_VRAM_MIB + 2048      # the music peak, ours, the desktop reserve
    m, over, task = await busy_music()
    try:
        for total in (need, TOTAL):                                       # exactly enough, and plenty
            card(monkeypatch, free=30000, total=total)
            with caplog.at_level(logging.INFO, logger=card_lease.__name__):
                answer = await asyncio.wait_for(engine.transcribe(a_voice(tmp_path), wait_s=BOUND), 30)
            assert answer["text"] and m.yields == []                      # the music job was never asked to give way
            assert any("loaded beside" in r.getMessage() and f"fits: {need} of {total} MiB declared" in r.getMessage()
                       for r in caplog.records), total
            await engine.stop("swap")
    finally:
        over.set()
        await asyncio.wait_for(task, BOUND)
        await engine.shutdown()
        m.lease.release("test")


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_voice_call_that_does_not_fit_beside_a_busy_music_job_waits_and_is_not_granted(tmp_path, monkeypatch, caplog):
    home, record, engine = here(tmp_path, monkeypatch)
    need = Yue2Server.VRAM_ESTIMATE_MIB + ac.WHISPER_VRAM_MIB + 2048
    m, over, task = await busy_music()
    try:
        card(monkeypatch, free=30000, total=need - 1)                     # one MiB short
        with caplog.at_level(logging.INFO, logger=card_lease.__name__):
            with pytest.raises(LeaseWaitedTooLong):
                await asyncio.wait_for(engine.transcribe(a_voice(tmp_path), wait_s=0.2), 30)
        assert any("L11 says does_not_fit" in r.getMessage() for r in caplog.records)
        assert not engine.card_lease.granted and not engine.alive() and runs(record) == []
        # the neighbour: the card's live free memory vetoes it too, whatever the declared sum says
        card(monkeypatch, free=ac.WHISPER_VRAM_MIB + Yue2Server.VRAM_ESTIMATE_MIB - 1)
        with pytest.raises(LeaseWaitedTooLong):
            await asyncio.wait_for(engine.transcribe(a_voice(tmp_path), wait_s=0.2), 30)
        assert not engine.alive()
    finally:
        over.set()
        await asyncio.wait_for(task, BOUND)
        await engine.shutdown()
        m.lease.release("test")
        await nothing_left()
