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
from dpc_client_core.music.lyrics import segments_from_audiocpp
from dpc_client_core.settings import Settings
from tests._fake_audiocpp_server import wav16, wav_frames
from tests._music_job_commands_helpers import library_tracks, without_tools
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    a_package, fake_env, install_binary, make_engine, pin_stand_in,
)
from tests.test_vocal_separation_runs_on_audio_cpp_and_is_refused_without_it import HeaderFfmpeg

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
        # The model takes the vocal stem as 16 kHz mono, no language (v4 is Russian and English), and is asked for
        # its words' times, which the lines are cut from.
        assert asr["model"] == "gigaam_asr" and asr["_input_wav"] == {"rate": 16000, "channels": 1}
        assert asr["request"].keys() == {"audio", "return_timestamps"} and asr["request"]["return_timestamps"] is True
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


# -- lines from the words' times, no VAD (Mike, team chat 890 and 896) ------------------------------------

PHRASES = ("separation,asr_by_length")


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["gigaam_asr", "qwen3_asr"])
async def test_a_vad_package_that_is_here_is_neither_registered_nor_run_for_lyrics(tmp_path, monkeypatch, which):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber=which, packages=(SEP, QWEN, GIGAAM, VAD),
                                            modes=PHRASES, ffmpeg=StemFfmpeg())
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        # registered as every package present is, but never run: the lines come from the model's own answer
        assert [r["model"] for r in _runs(record)] == ["mel_band_roformer", which]
        assert _leftovers(tmp_path / "dpc") == []
    finally:
        await engine.shutdown()


def _word(text, a, b, rate=16000):
    return {"word": text, "start_sample": int(a * rate), "end_sample": int(b * rate), "confidence": 0}


def test_lines_are_cut_from_the_words_at_pauses_and_punctuation():
    result = {"words": [
        _word("I", 1.0, 1.2), _word("want", 2.2, 2.5), _word("it.", 2.6, 3.0),      # a lone first word stays on
        _word("You", 3.2, 3.4), _word("see", 3.5, 3.8),                             # . then 0.2 s: a new line
        _word("this,", 4.0, 4.3), _word("and", 4.5, 4.7), _word("that", 4.8, 5.0),  # , then 0.2 s: not enough
        _word("again", 6.0, 6.4), _word("now", 6.5, 6.8)]}                          # 1.0 s pause: a new line
    lines = segments_from_audiocpp(result, 16000)
    assert [(l["start"], l["end"], l["text"]) for l in lines] == [
        (1.0, 3.0, "I want it."), (3.2, 5.0, "You see this, and that"), (6.0, 6.8, "again now")]


def test_a_line_longer_than_seven_seconds_is_cut_at_its_widest_pause():
    # no pause reaches the line rule, so one long line forms; it is cut where the gap (plus a comma's weight) is widest
    words = [_word(f"w{i}", 0.5 * i, 0.5 * i + 0.4) for i in range(10)]           # 0-4.9 s, gaps of 0.1 s
    words[4]["word"] = "w4,"
    words += [_word(f"v{i}", 5.0 + 0.5 * i, 5.0 + 0.5 * i + 0.4) for i in range(6)]  # to 7.9 s
    lines = segments_from_audiocpp({"words": words}, 16000)
    assert [l["text"].split()[0] for l in lines] == ["w0", "w5"]
    assert all(l["end"] - l["start"] <= 7.0 for l in lines)


def test_without_words_the_segments_are_read_as_before_and_junk_words_are_skipped():
    seg = {"start_sample": 16000, "end_sample": 48000, "text": "first line"}
    assert segments_from_audiocpp({"segments": [seg]}, 16000) == [{"start": 1.0, "end": 3.0, "text": "first line"}]
    junk = {"words": ["x", {"word": "", "start_sample": 1}, {"word": "a", "start_sample": None}], "segments": [seg]}
    assert segments_from_audiocpp(junk, 16000) == [{"start": 1.0, "end": 3.0, "text": "first line"}]
    for none in (None, "x", {}, {"words": []}):
        assert segments_from_audiocpp(none, 16000) == []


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
@pytest.mark.parametrize("asr_mib, expected", [(None, None), (3000, 3000), (1000, 1792)],
                         ids=["the model unmeasured: unknown", "all measured: the model the largest",
                              "all measured: the separation the largest"])
async def test_the_transcribe_lease_names_a_size_only_when_every_model_is_measured(tmp_path, monkeypatch, asr_mib,
                                                                                  expected):
    import dataclasses
    precisions = dict(ac.GIGAAM_ASR_PRECISIONS)
    chosen = precisions[ac.GIGAAM_ASR_DEFAULT_PRECISION]
    precisions[ac.GIGAAM_ASR_DEFAULT_PRECISION] = dataclasses.replace(chosen, vram_mib=asr_mib)
    monkeypatch.setattr(ac, "GIGAAM_ASR_PRECISIONS", precisions)
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                            packages=(SEP, GIGAAM, VAD), modes=PHRASES,   # a VAD here adds nothing
                                            ffmpeg=StemFfmpeg())
    lease = _Lease(engine)
    monkeypatch.setattr(engine, "in_use", lease)
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        assert lease.sizes == [expected]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_on_cpu_backend_transcribe_separation_uses_duration_based_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(ac.audiocpp_fetcher, "card_seen", lambda: False)
    monkeypatch.setattr(ac.audiocpp_fetcher, "server_backend", lambda card: None if card else "cpu")
    svc, tid, _record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                             packages=(SEP, GIGAAM, VAD), modes=PHRASES,
                                             ffmpeg=StemFfmpeg())
    sep_timeouts = []
    real_post = engine._post_json

    async def spy_post(path, body, timeout):
        if path == "/v1/tasks/run" and (body or {}).get("model") == ac.MEL_BAND_ROFORMER_MODEL_ID:
            sep_timeouts.append(timeout)
        return await real_post(path, body, timeout)

    monkeypatch.setattr(engine, "_post_json", spy_post)
    try:
        answer = await svc.transcribe_music_lyrics(track_id=tid)
        assert answer["status"] == "ok"
        assert len(sep_timeouts) == 1
        assert sep_timeouts[0] >= 300.0 + 20.0 * 10.0
    finally:
        await engine.shutdown()
