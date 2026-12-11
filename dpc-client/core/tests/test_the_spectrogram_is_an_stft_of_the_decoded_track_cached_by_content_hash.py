"""The player's Spectrogram (S) view (`music/spectrogram.py`, `get_music_track_spectrogram`):
ffmpeg decodes at 44.1 kHz, numpy's FFT makes the grid, a sine lands in its frequency row,
silence is the floor, clipping is counted, and the grid is cached by content hash."""

import asyncio
import base64
import shutil
import subprocess

import numpy as np
import pytest

from dpc_client_core import local_api
from dpc_client_core.music import commands, spectrogram as sp
from dpc_client_core.music.commands import MUSIC_COMMANDS, MusicCommandsMixin
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.peaks import PeaksError

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
SR = sp.SAMPLE_RATE
ROW_HZ = SR / 2 / sp.ROWS


def _sine(freq, seconds, amp=0.5):
    t = np.arange(int(seconds * SR)) / SR
    return np.clip(np.rint(amp * 32767 * np.sin(2 * np.pi * freq * t)), -32768, 32767).astype(np.int16)


def _db(byte):
    return byte * -sp.DB_FLOOR / 255 + sp.DB_FLOOR


def _fake_tools(samples, calls=None):
    pcm = np.asarray(samples, dtype="<i2").tobytes()

    def runner(cmd, *, timeout):
        if calls is not None:
            calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, pcm, b"")

    return MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=runner)


@pytest.fixture(autouse=True)
def _forget_kept_grids():
    sp._kept.clear()
    yield
    sp._kept.clear()


@pytest.mark.parametrize("freq", [1000.0, 15000.0, 200.0])
def test_a_sine_peaks_in_the_row_of_its_frequency_at_its_level(freq):
    grid, clip = sp.compute(_sine(freq, 1.0, amp=0.5))
    assert grid.shape == (sp.COL_RATE, sp.ROWS) and clip.sum() == 0
    col = grid[sp.COL_RATE // 2]
    assert int(np.argmax(col)) == int(freq // ROW_HZ)
    assert abs(_db(int(col.max())) - 20 * np.log10(0.5)) < 1.5  # -6 dBFS
    far = [r for r in range(sp.ROWS) if abs(r - freq // ROW_HZ) > 3]
    assert _db(int(col[far].max())) < -60


def test_silence_is_the_floor_and_has_no_clipping():
    grid, clip = sp.compute(np.zeros(SR, np.int16))
    assert grid.max() == 0 and clip.max() == 0


def test_no_samples_is_an_empty_grid():
    grid, clip = sp.compute(np.zeros(0, np.int16))
    assert grid.shape == (0, sp.ROWS) and clip.shape == (0,)


def test_a_clipped_sine_is_counted_and_spreads_into_odd_harmonics():
    clean_grid, clean_clip = sp.compute(_sine(1000, 1.0, amp=0.9))
    hard_grid, hard_clip = sp.compute(_sine(1000, 1.0, amp=2.0))  # clipped at int16 full scale
    assert clean_clip.sum() == 0 and hard_clip.min() > 0
    third = int(3000 // ROW_HZ)
    mid = sp.COL_RATE // 2
    assert _db(int(clean_grid[mid, third - 1:third + 2].max())) < -70
    assert _db(int(hard_grid[mid, third - 1:third + 2].max())) > -20


def test_clipped_means_abs_at_or_over_0_999_on_both_sides_as_the_qa_gate():
    x = np.zeros(sp.HOP * 4, np.int16)
    x[sp.HOP + 5] = -32768
    x[2 * sp.HOP + 1] = 32735   # 0.999 of full scale
    x[3 * sp.HOP + 1] = 32734   # just under
    x[3 * sp.HOP + 2] = -32734
    _, clip = sp.compute(x)
    assert clip.tolist() == [0, 1, 1, 0]


def test_columns_are_centred_on_their_time_so_the_view_lines_up_with_the_waveform():
    x = np.concatenate([np.zeros(SR, np.int16), _sine(3000, 1.0)])  # the tone starts at 1.000 s
    grid, _ = sp.compute(x)
    row = int(3000 // ROW_HZ)
    loud = [k for k in range(grid.shape[0]) if _db(int(grid[k, row])) > -30]
    assert abs(loud[0] - sp.COL_RATE) <= 1  # column 50 is 1.00..1.02 s


def test_pooling_keeps_the_loudest_column_of_each_group():
    grid = np.zeros((10, sp.ROWS), np.uint8)
    grid[7, 3] = 200
    clip = np.zeros(10, np.uint8)
    clip[2] = 9
    g, c = sp.pool_columns(grid, clip, 0, 10, 5)
    assert g.shape == (5, sp.ROWS) and g[3, 3] == 200 and c.tolist() == [0, 9, 0, 0, 0]
    same, _ = sp.pool_columns(grid, clip, 2, 6, 50)
    assert same.shape == (4, sp.ROWS)


def test_the_command_line_decodes_mono_at_44_1_khz_with_a_length_cap(tmp_path):
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    doc = sp.get_spectrogram(audio, None, tmp_path / "home", None, None, 100, _fake_tools(_sine(440, 2.0), calls))
    cmd = calls[0]
    assert cmd[cmd.index("-ac") + 1] == "1" and cmd[cmd.index("-ar") + 1] == "44100"
    assert float(cmd[cmd.index("-t") + 1]) == sp.MAX_ANALYSED_S and cmd[-3:] == ["-f", "s16le", "-"]
    assert doc["cols"] == 100 and len(doc["grid"]) == 100 * sp.ROWS and len(doc["clip"]) == 100
    assert doc["duration_s"] == 2.0 and doc["max_hz"] == SR / 2 and doc["truncated"] is False
    assert not (tmp_path / "home").exists()


def test_a_window_is_served_in_its_own_column_bounds(tmp_path):
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    tools = _fake_tools(_sine(440, 4.0))
    win = sp.get_spectrogram(audio, "sha256:s1", tmp_path / "home", 1.005, 1.5, 1000, tools)
    assert win["start_s"] == 1.0 and win["end_s"] == 1.5 and win["cols"] == 25
    whole = sp.get_spectrogram(audio, "sha256:s1", tmp_path / "home", None, None, 50, tools)
    assert whole["start_s"] == 0.0 and whole["end_s"] == 4.0 and whole["cols"] == 50
    past = sp.get_spectrogram(audio, "sha256:s1", tmp_path / "home", 3.0, 99.0, 1000, tools)
    assert past["end_s"] == 4.0 and past["cols"] == 50


def test_the_grid_is_cached_by_hash_kept_in_memory_and_read_back_from_the_file(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    tools = _fake_tools(_sine(2000, 3.0, amp=2.0), calls)
    first = sp.get_spectrogram(audio, "sha256:s2", home, None, None, 100, tools)
    cache = sp.cache_path(home, "sha256:s2")
    assert cache == home / "music" / "spectrogram" / "sha256-s2.bin" and cache.is_file()
    assert first["cached"] is False and first["clipped_samples"] > 0
    kept = sp.get_spectrogram(None, "sha256:s2", home, None, None, 100, tools)
    sp._kept.clear()
    from_file = sp.get_spectrogram(None, "sha256:s2", home, None, None, 100, tools)
    assert kept["cached"] and from_file["cached"] and len(calls) == 1
    assert kept["grid"] == first["grid"] == from_file["grid"] and from_file["clip"] == first["clip"]
    assert from_file["clipped_samples"] == first["clipped_samples"]


def test_a_broken_or_old_cache_is_made_again(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    tools = _fake_tools(_sine(500, 1.0), calls)
    sp.get_spectrogram(audio, "sha256:s3", home, None, None, 100, tools)
    cache = sp.cache_path(home, "sha256:s3")
    raw = cache.read_bytes()
    for broken in (raw[:-10], b"no header", raw.replace(b'"version":1', b'"version":0', 1)):
        sp._kept.clear()
        cache.write_bytes(broken)
        assert sp.get_spectrogram(audio, "sha256:s3", home, None, None, 100, tools)["cached"] is False
    assert len(calls) == 4


def test_an_unsafe_hash_is_never_a_path(tmp_path):
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    doc = sp.get_spectrogram(audio, "../../evil", tmp_path / "home", None, None, 100, _fake_tools(_sine(500, 1.0)))
    assert doc["cached"] is False and not (tmp_path / "home").exists()


@pytest.mark.parametrize("kw", [dict(start_s=-1), dict(start_s=2, end_s=1), dict(start_s=1, end_s=1),
                                dict(end_s="3"), dict(start_s=True), dict(end_s=float("nan")),
                                dict(cols="10"), dict(cols=2.5)])
def test_bad_parameters_are_refused_before_any_decode(tmp_path, kw):
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    with pytest.raises(PeaksError) as e:
        sp.get_spectrogram(audio, None, tmp_path, tools=_fake_tools(_sine(500, 1.0), calls), **kw)
    assert e.value.code == "invalid_params" and calls == []


def test_the_column_count_is_clamped():
    assert sp.clamp_cols(None) == sp.DEFAULT_COLS
    assert sp.clamp_cols(1) == sp.MIN_COLS and sp.clamp_cols(10**9) == sp.MAX_COLS


def test_the_errors_are_clear(tmp_path):
    with pytest.raises(PeaksError) as e:
        sp.get_spectrogram(tmp_path / "gone.flac", None, tmp_path, tools=_fake_tools(_sine(1, 0.1)))
    assert e.value.code == "no_file"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    with pytest.raises(PeaksError) as e:
        sp.get_spectrogram(audio, None, tmp_path, tools=MediaTools(ffmpeg=None, ffprobe=None))
    assert e.value.code == "no_ffmpeg"
    with pytest.raises(PeaksError) as e:
        sp.get_spectrogram(audio, None, tmp_path, tools=_fake_tools(np.zeros(0, np.int16)))
    assert e.value.code == "decode_failed"


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")
def test_a_real_ffmpeg_run_on_a_generated_tone(tmp_path):
    tone = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=5000:duration=2:sample_rate=44100", str(tone)], check=True)
    doc = sp.get_spectrogram(tone, "tone-hash", tmp_path / "home", None, None, 100)
    assert doc["cached"] is False and abs(doc["duration_s"] - 2.0) < 0.05
    grid = np.frombuffer(doc["grid"], np.uint8).reshape(doc["cols"], doc["rows"])
    assert int(np.argmax(grid[doc["cols"] // 2])) == int(5000 // ROW_HZ)


class _Settings:
    def __init__(self, home):
        self.dpc_home_dir = home

    def get(self, section, key, fallback=None):
        return "0.05" if (section, key) == ("music", "poll_interval_s") else fallback


class _Service(MusicCommandsMixin):
    def __init__(self, home):
        self.settings = _Settings(home)


def test_the_command_is_registered_allowed_read_only_and_slow():
    name = "get_music_track_spectrogram"
    assert name in MUSIC_COMMANDS and name in local_api.ALLOWED_COMMANDS and name in local_api.READ_ONLY_COMMANDS
    fn = MusicCommandsMixin.get_music_track_spectrogram
    assert asyncio.iscoroutinefunction(fn) and fn.dpc_slow is True


@pytest.mark.asyncio
async def test_the_command_answers_base64_bytes_for_a_library_track(tmp_path, monkeypatch):
    original = commands.MusicLibrary.__init__
    tools = _fake_tools(_sine(1000, 3.0))

    def init(self, home, **kw):
        kw.setdefault("tools", tools)
        kw.setdefault("save_delay_s", 0.01)
        original(self, home, **kw)

    monkeypatch.setattr(commands.MusicLibrary, "__init__", init)
    music = tmp_path / "Music"
    music.mkdir()
    (music / "a.mp3").write_bytes(b"audio-a")
    service = _Service(tmp_path / "dpc")
    try:
        await service.add_music_folder(path=str(music))
        await service.rescan_music_folder()
        await service._music_library_instance.wait_hashed()
        [entry] = (await service.list_music_library())["entries"]
        got = await service.get_music_track_spectrogram(track_id=entry["id"], cols=60)
        assert got["status"] == "ok" and got["cols"] == 60 and got["rows"] == sp.ROWS
        assert len(base64.b64decode(got["grid"])) == 60 * sp.ROWS and len(base64.b64decode(got["clip"])) == 60
        win = await service.get_music_track_spectrogram(track_id=entry["id"], start_s=1, end_s=2, cols=1000)
        assert win["cached"] is True and (win["start_s"], win["end_s"], win["cols"]) == (1.0, 2.0, 50)
        assert (await service.get_music_track_spectrogram(track_id="nope"))["code"] == "unknown_track"
        assert (await service.get_music_track_spectrogram())["code"] == "invalid_params"
        assert (await service.get_music_track_spectrogram(track_id=entry["id"], cols="x"))["code"] == "invalid_params"
    finally:
        await service.stop_music_library()
