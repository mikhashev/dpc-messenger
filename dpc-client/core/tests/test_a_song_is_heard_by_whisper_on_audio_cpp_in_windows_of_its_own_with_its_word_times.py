"""A song on Whisper of audio.cpp (`AudioCppTranscriber.transcribe(song=True)`): cut at its quietest places into windows
heard one by one, so what is invented over an instrumental opening neither names the language of the song nor goes into
the next window as context (ADR-058, the word-time comparison); its word times come back in the song's own seconds."""

import subprocess
import wave

import numpy as np
import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import engine_base
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.identity import MediaTools
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import make_transcriber

RATE = 16000


def tone(seconds, quiet=()):
    """Loud noise with a silent second at each of `quiet`."""
    x = (np.random.default_rng(1).normal(0, 6000, int(seconds * RATE))).clip(-30000, 30000).astype(np.int16)
    for at in quiet:
        x[int(at * RATE):int((at + 1) * RATE)] = 0
    return x


def write(path, x):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1), wav.setsampwidth(2), wav.setframerate(RATE)
        wav.writeframes(x.tobytes())
    return path


def test_the_windows_cover_the_song_without_a_gap_and_are_cut_in_the_quiet():
    x = tone(80, quiet=(24, 47))
    windows = ac.song_windows(x, RATE)
    assert windows[0][0] == 0 and windows[-1][1] == len(x)
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    assert all((b - a) / RATE <= ac.SONG_WINDOW_S for a, b in windows)
    assert 24 <= windows[0][1] / RATE <= 25 and 47 <= windows[1][1] / RATE <= 48


@pytest.mark.parametrize("seconds, count", [(0, 0), (3, 1), (ac.SONG_WINDOW_S, 1), (ac.SONG_WINDOW_S + 0.5, 2)])
def test_a_song_no_longer_than_a_window_is_one_window(seconds, count):
    assert len(ac.song_windows(tone(seconds), RATE)) == count


@pytest.fixture
def engine(tmp_path, monkeypatch):
    def copy(cmd, *, timeout):          # ffmpeg's stand-in: the source is a WAV at the right rate already
        source, dest = cmd[cmd.index("-i") + 1], cmd[-1]
        open(dest, "wb").write(open(source, "rb").read())
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=copy)))
    monkeypatch.setattr(engine_base, "STOP_GRACE_S", 1.0)
    engine = make_transcriber(tmp_path / "dpc", cpu=True)

    async def started(**_kw):
        return None
    monkeypatch.setattr(engine, "start", started)
    monkeypatch.setattr(engine, "whisper_registration", lambda: None)
    return engine


def answers(engine, monkeypatch, *heard, words=True):
    """The server's stand-in: the nth request is answered with the nth `(language, text)`; the languages asked, in order."""
    asked, queue = [], list(heard)

    async def run_task(_model, request, *, source, on_sent, **_kw):
        asked.append(request["language"])
        on_sent()
        assert request["return_timestamps"] is True and source.is_file()
        language, text = queue.pop(0)
        return {"text": text, "language": language, "words": [
            {"word": w, "start_sample": (i + 1) * RATE, "end_sample": (i + 1) * RATE + 8000}
            for i, w in enumerate(text.split())] if words else []}
    monkeypatch.setattr(engine, "run_task", run_task)
    return asked


@pytest.mark.asyncio
async def test_a_window_heard_in_another_language_than_the_song_is_heard_again_in_the_songs(tmp_path, monkeypatch, engine):
    song = write(tmp_path / "song.wav", tone(70, quiet=(24, 48)))
    asked = answers(engine, monkeypatch, ("en", "thanks"), ("ru", "a b c"), ("ru", "d e"), ("ru", "f"))
    out = await engine.transcribe(song, audio_s=70.0, song=True)
    assert asked == ["auto", "auto", "auto", "ru"]
    assert out["text"] == "f a b c d e" and out["language"] == "ru" and out["duration"] == 70.0
    starts = [w["start"] for w in out["words"]]
    assert starts == sorted(starts) and 25 <= starts[1] <= 26.1 and 49 <= starts[4] <= 50.1
    assert [s["text"] for s in out["segments"]] == ["f", "a b c", "d e"] and out["segments"][1]["start"] == starts[1]
    assert not list(engine.inputs_dir.glob("*.wav"))          # neither the song's WAV nor a window's is left


@pytest.mark.asyncio
async def test_a_language_the_caller_names_is_asked_of_every_window_once(tmp_path, monkeypatch, engine):
    song = write(tmp_path / "song.wav", tone(70, quiet=(24, 48)))
    asked = answers(engine, monkeypatch, ("pl", "a"), ("pl", "b"), ("pl", "c"))
    assert (await engine.transcribe(song, language="pl", song=True))["language"] == "pl"
    assert asked == ["pl", "pl", "pl"]


@pytest.mark.asyncio
async def test_a_song_with_no_words_is_an_empty_answer_and_text_without_times_is_an_error(tmp_path, monkeypatch, engine):
    song = write(tmp_path / "song.wav", tone(5))
    answers(engine, monkeypatch, ("unknown", ""))
    silent = await engine.transcribe(song, song=True)
    assert silent["text"] == "" and silent["words"] == [] and silent["language"] == "unknown"
    answers(engine, monkeypatch, ("ru", "a b"), words=False)
    with pytest.raises(MusicEngineError) as err:
        await engine.transcribe(song, song=True)
    assert err.value.code == "no_word_times"


@pytest.mark.asyncio
async def test_a_voice_recording_is_still_heard_whole(tmp_path, monkeypatch, engine):
    voice = write(tmp_path / "voice.wav", tone(70, quiet=(24, 48)))
    asked = answers(engine, monkeypatch, ("ru", "a b"))
    out = await engine.transcribe(voice)
    assert asked == ["auto"] and [w["word"] for w in out["words"]] == ["a", "b"]
