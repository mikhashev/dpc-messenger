"""`[music] lyrics_transcriber` (Mike's call, team chat 850-858, 2026-12-19): the music player's lyrics
Transcribe recognises the words with `whisper` (the voice provider, the default, today's path), `qwen3_asr`
or `gigaam_asr`. With the last two the track's vocals are separated first (Mel-Band RoFormer on audio.cpp, a
44.1 kHz stereo WAV in) and the vocal stem goes to the model as a 16 kHz mono WAV; the lines take their times
from the model's segments, `start_sample / 16000` seconds. A server or package that is missing is a refusal
that names it and says where to download it or that Whisper can be chosen; Whisper never starts behind the
person's back. The server is `_fake_audiocpp_server.py`, a real child process; ffmpeg is a recorded stand-in.
"""

import json
import subprocess
from pathlib import Path

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.engines import MusicEngines
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.lyrics import phrases_from_vad, segments_from_audiocpp
from dpc_client_core.settings import Settings
from tests._fake_audiocpp_server import wav16, wav_frames
from tests._music_job_commands_helpers import library_tracks, without_tools
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    a_package, fake_env, install_binary, make_engine, pin_stand_in,
)
from tests.test_vocal_separation_runs_on_audio_cpp_and_falls_back_to_the_python_venv_without_it import HeaderFfmpeg

SEP = (ac.MEL_BAND_ROFORMER_PACKAGE, "mel_band_roformer", ac.MEL_BAND_ROFORMER_DEFAULT_PRECISION)
QWEN = (ac.QWEN3_ASR_PRECISIONS[ac.QWEN3_ASR_DEFAULT_PRECISION].package, "qwen3_asr", ac.QWEN3_ASR_DEFAULT_PRECISION)
VAD = (ac.GIGAAM_VAD_PACKAGE, "gigaam_vad", ac.GIGAAM_VAD_PRECISION)
GIGAAM = (ac.GIGAAM_ASR_PRECISIONS[ac.GIGAAM_ASR_DEFAULT_PRECISION].package, "gigaam_asr", ac.GIGAAM_ASR_DEFAULT_PRECISION)


class _Settings:
    def __init__(self, home, values):
        self.dpc_home_dir = home
        self.values = values

    def get(self, section, key, fallback=None):
        if section != "music":
            return fallback
        return "0.05" if key == "poll_interval_s" else self.values.get(key, fallback)


class _Service(MusicCommandsMixin):
    """The mixin with a Whisper stand-in that only records that it was reached."""

    def __init__(self, home, values):
        self.settings = _Settings(home, values)
        self.whisper_calls = []

    def _music_pick_transcriber(self):
        return object(), None

    async def _music_transcribe_with_whisper(self, provider, path):
        self.whisper_calls.append(path)
        return {"text": "from whisper", "language": "en", "duration": 1.0, "provider": "local_whisper",
                "model": "w", "segments": [{"start": 0.5, "end": 1.0, "text": "from whisper"}]}


class StemFfmpeg:
    """ffmpeg's stand-in for the phrase flow: a WAV at the `-ar` and `-ac` it was given; the track and the vocal stem
    come out 10 s long, and the 16 kHz stem and each phrase cut from it keep their own length, so the server can
    tell the phrases apart by it."""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, *, timeout):
        self.calls.append(list(cmd))
        source, dest = Path(cmd[cmd.index("-i") + 1]), Path(cmd[-1])
        rate, channels = int(cmd[cmd.index("-ar") + 1]), int(cmd[cmd.index("-ac") + 1])
        frames = None
        if source.name == "vocals-16k.wav" or source.name.startswith("phrase-"):
            frames = wav_frames(source)
        dest.write_bytes(wav16(n=rate * 10 if frames is None else frames, rate=rate, channels=channels, sample=7))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


async def _setup(tmp_path, monkeypatch, *, transcriber, packages=(SEP, QWEN, GIGAAM), modes="separation",
                 binary=True, pin=True, ffmpeg=None):
    """`(service, track_id, record folder, engine)` with the chosen setting and the packages that are here."""
    home = tmp_path / "dpc"
    record = tmp_path / "record"
    fake_env(monkeypatch, record, modes)
    monkeypatch.setattr(ac.MediaTools, "discover",
                        staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=ffmpeg or HeaderFfmpeg())))
    without_tools(monkeypatch)
    if binary:
        install_binary(home)
    for package, family, precision in packages:
        path = a_package(home, package, data=f"stand-in {family}".encode())
        if pin:
            pin_stand_in(monkeypatch, path, family, precision)
    engine = make_engine(home)
    values = {} if transcriber is None else {"lyrics_transcriber": transcriber}
    svc = _Service(home, values)
    svc._music_engines_instance = MusicEngines({ac.KEY: engine}, default=ac.KEY)
    tracks = await library_tracks(svc, tmp_path / "lib", names=("song.mp3",))
    return svc, tracks["song.mp3"], record, engine


def _runs(record: Path):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(record.glob("[0-9][0-9][0-9]-tasks-run.json"))]


def _leftovers(home: Path):
    """The run's scratch folder is gone: it lives under `temp/audio-cpp/` (a crash leaves it to the server's sweep),
    never in the music folder."""
    return list((home / "music").glob("transcribe-*")) + list((home / "temp" / "audio-cpp").glob(ac.WORK_PREFIX + "*"))


# -- gigaam_asr: the vocals, then the model, times from the samples ---------------------------------

@pytest.mark.asyncio
async def test_gigaam_asr_hears_the_separated_vocals_and_the_lines_take_the_segments_times(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr")
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok" and answer["applied"] is True
        sep, asr = _runs(record)
        # The separation takes the track as 44.1 kHz stereo and names no option, as `separate_vocals` runs it.
        assert sep["model"] == "mel_band_roformer" and sep["_input_wav"] == {"rate": 44100, "channels": 2}
        assert sep["request"].keys() == {"audio"}
        # The model takes the vocal stem as 16 kHz mono, no language (v4 is Russian and English) and no options.
        assert asr["model"] == "gigaam_asr" and asr["_input_wav"] == {"rate": 16000, "channels": 1}
        assert asr["request"].keys() == {"audio"}
        assert Path(asr["request"]["audio"]) != Path(sep["request"]["audio"])
        lyrics = answer["lyrics"]
        assert lyrics["source"] == "transcribe" and lyrics.get("synced", True) is True
        assert [(l["t_start"], l["t_end"], l["text"]) for l in lyrics["lines"]] == [
            (0.0, 24.8, "first line"), (24.8, 30.0, "second line")]
        assert answer["transcription"]["provider"] == "audio.cpp"
        assert answer["transcription"]["model"] == "GigaAM v4" and answer["transcription"]["synced"] is True
        assert svc.whisper_calls == []
        assert _leftovers(tmp_path / "dpc") == []
    finally:
        await engine.shutdown()


# -- qwen3_asr: with and without segments ------------------------------------------------------------

@pytest.mark.asyncio
async def test_qwen3_asr_without_segments_gives_unsynced_lines_and_asks_for_timestamps(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="qwen3_asr")
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        sep, asr = _runs(record)
        assert sep["model"] == "mel_band_roformer"
        assert asr["model"] == "qwen3_asr" and asr["_input_wav"] == {"rate": 16000, "channels": 1}
        assert asr["request"]["return_timestamps"] is True and "language" not in asr["request"]
        lyrics = answer["lyrics"]
        assert lyrics.get("synced", True) is False and [l["text"] for l in lyrics["lines"]] == ["alpha beta"]
        assert lyrics["language"] == "ru" and answer["transcription"]["model"] == "Qwen3-ASR 1.7B"
        assert svc.whisper_calls == [] and _leftovers(tmp_path / "dpc") == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_qwen3_asr_with_segments_gives_timed_lines(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="qwen3_asr",
                                            modes="separation,qwen_segments")
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        lyrics = answer["lyrics"]
        assert lyrics.get("synced", True) is True
        assert [(l["t_start"], l["t_end"], l["text"]) for l in lyrics["lines"]] == [
            (1.0, 2.0, "alpha"), (3.0, 4.0, "beta")]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_server_that_refuses_qwen3_timestamps_is_asked_again_for_the_text_alone(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="qwen3_asr",
                                            modes="separation,qwen_refuses_timestamps")
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok" and answer["lyrics"].get("synced", True) is False
        runs = _runs(record)
        assert [r["model"] for r in runs] == ["mel_band_roformer", "qwen3_asr", "qwen3_asr"]
        assert runs[1]["request"]["return_timestamps"] is True and "return_timestamps" not in runs[2]["request"]
        assert svc.whisper_calls == []
    finally:
        await engine.shutdown()


# -- one line per sung phrase: GigaAM VAD on the vocal stem, each span recognised on its own ------------------

PHRASES = ("separation,asr_by_length")
# The fake VAD's spans (samples at 16 kHz): 2 s, 0.5 s, 0.125 s then 2.5 s (the short one joins the next, 3.125 s from
# 5.0 s), and 1 s, which the fake recognises as punctuation only.
EXPECTED_LINES = [(1.0, 3.0, "phrase 2000"), (4.0, 4.5, "phrase 500"), (5.0, 8.125, "phrase 3125")]


def _phrase_runs(record):
    runs = _runs(record)
    return runs[0], runs[1], runs[2:]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["gigaam_asr", "qwen3_asr"])
async def test_the_lines_follow_the_vad_phrases_not_the_models_chunks(tmp_path, monkeypatch, which):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber=which, packages=(SEP, QWEN, GIGAAM, VAD),
                                            modes=PHRASES, ffmpeg=StemFfmpeg())
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        sep, vad, asr = _phrase_runs(record)
        assert vad["model"] == "gigaam_vad" and vad["_input_wav"] == {"rate": 16000, "channels": 1}
        assert vad["_input_frames"] == 160000
        # The VAD cuts at pauses and caps a phrase at the lines' limit (7 s): the other options keep their defaults.
        assert vad["request"]["options"] == {"segmentation": "longform", "max_segment_duration_sec": 7.0}
        # One recognition per phrase, each on its own cut at 16 kHz mono: 2 s, 0.5 s, 3.125 s (the short span joined), 1 s.
        assert [r["model"] for r in asr] == [which] * 4
        assert [r["_input_frames"] for r in asr] == [32000, 8000, 50000, 16000]
        assert all(r["_input_wav"] == {"rate": 16000, "channels": 1} and r["request"].keys() == {"audio"} for r in asr)
        lyrics = answer["lyrics"]
        assert lyrics.get("synced", True) is True
        assert [(l["t_start"], l["t_end"], l["text"]) for l in lyrics["lines"]] == EXPECTED_LINES
        assert lyrics["language"] == "ru" and svc.whisper_calls == []
        assert _leftovers(tmp_path / "dpc") == []
        # Both models are registered by the one start, under the one lease.
        start = json.loads((record / "starts.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert {m["id"] for m in start["config"]["models"]} >= {"mel_band_roformer", which, "gigaam_vad"}
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_missing_vad_package_keeps_the_whole_stem_recognition_and_refuses_nothing(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=PHRASES,
                                            ffmpeg=StemFfmpeg())
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        assert [r["model"] for r in _runs(record)] == ["mel_band_roformer", "gigaam_asr"]
        assert [l["text"] for l in answer["lyrics"]["lines"]] == ["phrase 10000"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_vad_package_that_is_not_the_pinned_file_is_left_out_not_refused(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="qwen3_asr",
                                            packages=(SEP, QWEN, GIGAAM), modes=PHRASES, ffmpeg=StemFfmpeg())
    a_package(tmp_path / "dpc", VAD[0], data=b"not the pinned file")   # present, never pinned
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        assert [r["model"] for r in _runs(record)] == ["mel_band_roformer", "qwen3_asr"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_stem_the_vad_finds_no_speech_in_is_recognised_whole(tmp_path, monkeypatch):
    # No speech found: the VAD fake always answers spans, so a stem with no frames to cut gives none (all clamped away).
    class Short(StemFfmpeg):
        def __call__(self, cmd, *, timeout):
            out = super().__call__(cmd, timeout=timeout)
            dest = Path(cmd[-1])
            if dest.name == "vocals-16k.wav":
                dest.write_bytes(wav16(n=100, rate=16000, channels=1))
            return out

    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                            packages=(SEP, QWEN, GIGAAM, VAD), modes=PHRASES, ffmpeg=Short())
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        assert [r["model"] for r in _runs(record)] == ["mel_band_roformer", "gigaam_vad", "gigaam_asr"]
        assert [l["text"] for l in answer["lyrics"]["lines"]] == ["phrase 10000"]
    finally:
        await engine.shutdown()


def test_vad_spans_become_phrases_short_ones_joined_to_a_neighbour():
    def seg(a, b):
        return {"start_sample": a, "end_sample": b, "confidence": 0.9}
    # The spec's own example and its neighbours: short in the middle, short first, two shorts in a row, short last.
    result = {"segments": [seg(16000, 48000), seg(80000, 82000), seg(90000, 130000)]}
    assert phrases_from_vad(result, 16000, 160000) == [(16000, 48000), (80000, 130000)]
    result = {"segments": [seg(0, 1600), seg(4000, 40000)]}
    assert phrases_from_vad(result, 16000, 160000) == [(0, 40000)]
    result = {"segments": [seg(0, 1600), seg(3200, 4800), seg(8000, 32000)]}
    assert phrases_from_vad(result, 16000, 160000) == [(0, 32000)]
    result = {"segments": [seg(0, 32000), seg(40000, 41600)]}
    assert phrases_from_vad(result, 16000, 160000) == [(0, 41600)]
    # One short span alone stays; an unsorted answer is sorted; an end past the audio is clamped; junk is skipped.
    assert phrases_from_vad({"segments": [seg(0, 800)]}, 16000, 160000) == [(0, 800)]
    assert phrases_from_vad({"segments": [seg(64000, 96000), seg(0, 32000)]}, 16000, 160000) == [
        (0, 32000), (64000, 96000)]
    assert phrases_from_vad({"segments": [seg(128000, 200000)]}, 16000, 160000) == [(128000, 160000)]
    junk = {"segments": ["x", {"start_sample": None, "end_sample": 5}, seg(500, 500), seg(900, 100), seg(-5, 20000)]}
    assert phrases_from_vad(junk, 16000, 160000) == []
    # The result's own rate is honoured (8 kHz samples at 16 kHz), a missing or empty answer gives nothing.
    assert phrases_from_vad({"segments": [seg(8000, 24000)], "sample_rate": 8000}, 16000, 160000) == [(16000, 48000)]
    for none in (None, "x", {}, {"segments": None}, {"segments": []}):
        assert phrases_from_vad(none, 16000, 160000) == []


# -- whisper: the old path, untouched; the setting's reading ---------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, "whisper", "WHISPER", "  Whisper ", "bogus", ""])
async def test_whisper_and_an_unknown_or_empty_value_keep_the_old_path_and_start_no_engine(tmp_path, monkeypatch,
                                                                                         setting):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber=setting)
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok" and answer["lyrics"]["lines"][0]["text"] == "from whisper"
        assert len(svc.whisper_calls) == 1
        assert not engine.alive() and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("raw, expected", [
    (None, "whisper"), ("", "whisper"), ("whisper", "whisper"), ("bogus", "whisper"), ("qwen3", "whisper"),
    ("qwen3_asr", "qwen3_asr"), ("Qwen3_ASR", "qwen3_asr"), ("  gigaam_asr\n", "gigaam_asr"),
])
def test_the_setting_is_read_as_one_of_the_three_words_else_whisper(tmp_path, raw, expected):
    values = {} if raw is None else {"lyrics_transcriber": raw}
    assert _Service(tmp_path, values)._music_lyrics_transcriber() == expected


def test_the_settings_form_defaults_to_whisper_saves_and_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    settings = Settings(tmp_path)
    assert settings.get_music_settings()["lyrics_transcriber"] == "whisper"
    settings.set_music_settings(lyrics_transcriber=" Qwen3_ASR ")
    assert settings.get('music', 'lyrics_transcriber') == "qwen3_asr"
    assert settings.get_music_settings()["lyrics_transcriber"] == "qwen3_asr"
    settings.set_music_settings(auto_align_lyrics=False)          # a neighbouring key leaves it alone
    assert settings.get_music_settings()["lyrics_transcriber"] == "qwen3_asr"
    for bad in ("voxtral", "", 3, True):
        with pytest.raises(ValueError, match="music.lyrics_transcriber"):
            settings.set_music_settings(lyrics_transcriber=bad)
    assert settings.get('music', 'lyrics_transcriber') == "qwen3_asr"
    settings.set('music', 'lyrics_transcriber', "typo")           # a hand-written bad value reads as whisper
    assert settings.get_music_settings()["lyrics_transcriber"] == "whisper"
    settings.set_music_settings(lyrics_transcriber="gigaam_asr")
    assert settings.get_music_settings()["lyrics_transcriber"] == "gigaam_asr"


# -- the refusals: what is missing is named, Whisper never starts ------------------------------------

async def _refusal(tmp_path, monkeypatch, transcriber, **kw):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber=transcriber, **kw)
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "error" and answer["code"] == "transcription_unavailable"
        assert svc.whisper_calls == [] and not engine.alive() and not (record / "starts.jsonl").exists()
        assert _leftovers(tmp_path / "dpc") == []
        return answer["message"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("which, name", [("qwen3_asr", "Qwen3-ASR 1.7B"), ("gigaam_asr", "GigaAM v4")])
async def test_no_audio_cpp_server_is_a_refusal_naming_it(tmp_path, monkeypatch, which, name):
    message = await _refusal(tmp_path, monkeypatch, which, binary=False)
    assert name in message and "audio.cpp is not installed" in message
    assert "engine settings" in message and "Whisper" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("which, package, name", [
    ("qwen3_asr", QWEN, "Qwen3-ASR 1.7B"), ("gigaam_asr", GIGAAM, "GigaAM v4")])
async def test_a_missing_recognition_package_is_named_and_the_separator_is_not(tmp_path, monkeypatch, which, package,
                                                                              name):
    here = tuple(p for p in (SEP, QWEN, GIGAAM) if p is not package)
    message = await _refusal(tmp_path, monkeypatch, which, packages=here)
    assert f"no {name} package" in message and "Mel-Band" not in message
    assert "Download button" in message and "switch Lyrics transcription to Whisper" in message


@pytest.mark.asyncio
async def test_a_missing_separator_package_is_named_and_the_recognition_package_is_not(tmp_path, monkeypatch):
    message = await _refusal(tmp_path, monkeypatch, "gigaam_asr", packages=(GIGAAM, QWEN))
    assert "no Mel-Band RoFormer package" in message and "GigaAM v4 package" not in message


@pytest.mark.asyncio
async def test_both_packages_missing_are_both_named(tmp_path, monkeypatch):
    message = await _refusal(tmp_path, monkeypatch, "qwen3_asr", packages=())
    assert "Mel-Band RoFormer" in message and "Qwen3-ASR 1.7B" in message


@pytest.mark.asyncio
async def test_a_package_that_is_not_the_pinned_file_is_a_refusal(tmp_path, monkeypatch):
    message = await _refusal(tmp_path, monkeypatch, "gigaam_asr", pin=False)
    assert "differs from the one DPC pins" in message


@pytest.mark.asyncio
async def test_a_build_without_audio_cpp_is_a_refusal_too(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="qwen3_asr")
    try:
        svc._music_engines_instance = MusicEngines({"yue2": engine}, default="yue2")
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "error" and answer["code"] == "transcription_unavailable"
        assert svc.whisper_calls == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_failed_run_is_reported_and_leaves_no_stems_behind(tmp_path, monkeypatch):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                            modes="separation,fail_run")
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "error" and answer["code"] == "transcription_failed"
        assert "GigaAM v4 (audio.cpp)" in answer["message"] and svc.whisper_calls == []
        assert _leftovers(tmp_path / "dpc") == []
    finally:
        await engine.shutdown()


# -- the segments' reading ---------------------------------------------------------------------------

def test_segments_in_samples_become_seconds_at_the_results_rate_else_the_sent_rate():
    seg = [{"start_sample": 16000, "end_sample": 48000, "text": " a b "}, {"start_sample": 0, "text": "c"},
           {"start_sample": 5, "text": ""}, {"end_sample": 5, "text": "no start"}, "junk"]
    assert segments_from_audiocpp({"segments": seg}, 16000) == [
        {"start": 1.0, "end": 3.0, "text": "a b"}, {"start": 0.0, "end": None, "text": "c"}]
    assert segments_from_audiocpp({"segments": seg[:1], "sample_rate": 8000}, 16000) == [
        {"start": 2.0, "end": 6.0, "text": "a b"}]
    for bad in ({"segments": seg[:1], "sample_rate": 0}, {"segments": seg[:1], "sample_rate": True}):
        assert segments_from_audiocpp(bad, 16000)[0]["start"] == 1.0
    for none in ({"text": "x"}, {"segments": None}, {"segments": []}, None, "x"):
        assert segments_from_audiocpp(none, 16000) == []


# -- the lease's size: named only when every model of the run is measured (ADR-052 L11; Anti, team chat 887) --

class _Lease:
    def __init__(self, engine):
        self.sizes = []
        self.inner = engine.in_use

    def __call__(self, *args, **kwargs):
        self.sizes.append(kwargs.get("vram_mib"))
        return self.inner(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("asr_mib, expected", [(None, None), (3000, 3000), (1000, None)],
                         ids=["the model unmeasured: unknown", "all measured: the largest",
                              "the VAD unmeasured: unknown"])
async def test_the_transcribe_lease_names_a_size_only_when_every_model_is_measured(tmp_path, monkeypatch, asr_mib,
                                                                                  expected):
    import dataclasses
    precisions = dict(ac.GIGAAM_ASR_PRECISIONS)
    chosen = precisions[ac.GIGAAM_ASR_DEFAULT_PRECISION]
    precisions[ac.GIGAAM_ASR_DEFAULT_PRECISION] = dataclasses.replace(chosen, vram_mib=asr_mib)
    monkeypatch.setattr(ac, "GIGAAM_ASR_PRECISIONS", precisions)
    if asr_mib == 3000:   # the all-measured case gives the VAD a size too
        vad = dict(ac.GIGAAM_VAD_PRECISIONS)
        vad[ac.GIGAAM_VAD_PRECISION] = dataclasses.replace(vad[ac.GIGAAM_VAD_PRECISION], vram_mib=200)
        monkeypatch.setattr(ac, "GIGAAM_VAD_PRECISIONS", vad)
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                            packages=(SEP, GIGAAM, VAD), modes=PHRASES,
                                            ffmpeg=StemFfmpeg())
    lease = _Lease(engine)
    monkeypatch.setattr(engine, "in_use", lease)
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        assert lease.sizes == [expected]
    finally:
        await engine.shutdown()
