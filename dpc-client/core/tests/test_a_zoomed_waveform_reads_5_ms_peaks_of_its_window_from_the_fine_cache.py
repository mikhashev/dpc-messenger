"""A zoomed waveform (`peaks.get_peak_window`, `get_music_track_peaks` with `start_s`/`end_s`):
the decode that makes the canonical peaks also writes a 5 ms fine level, and a window is served
from it without a second ffmpeg run."""

import asyncio
import subprocess
import sys
from array import array

import pytest

from dpc_client_core.music import commands, peaks
from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.identity import MediaTools


def _pcm(values):
    a = array("h", values)
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def _fake_tools(pcm=b"", calls=None):
    def runner(cmd, *, timeout):
        if calls is not None:
            calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, pcm, b"")

    return MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=runner)


def _ramp_seconds(seconds):
    """A sample value that encodes its own 5 ms bucket, so a served bucket says where it came from."""
    step = peaks.SAMPLE_RATE // peaks.FINE_RATE
    out = []
    for i in range(seconds * peaks.FINE_RATE):
        v = (i % 254) - 127  # -127..126, repeating
        out.extend([v * 256] * step)
    return out


def test_the_fine_level_is_one_min_max_pair_per_5_ms():
    step = peaks.SAMPLE_RATE // peaks.FINE_RATE
    assert step == 40 and peaks.FINE_RATE == 200
    samples = array("h", [0] * step + [32767, -32768] + [0] * (step - 2) + [100] * 7)
    data = array("b")
    data.frombytes(peaks.reduce_fine(samples))
    assert list(data) == [0, 0, -127, 127, 0, 0]  # the short tail is its own bucket


def test_the_canonical_decode_also_writes_the_fine_file_and_a_window_needs_no_second_decode(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    tools = _fake_tools(_pcm(_ramp_seconds(10)), calls=calls)
    peaks.get_peaks(audio, "sha256:z1", home, 100, tools)
    fine = peaks.fine_cache_path(home, "sha256:z1")
    assert fine == home / "music" / "peaks" / "sha256-z1.fine.bin" and fine.is_file()
    assert not list(fine.parent.glob("*.tmp"))

    win = peaks.get_peak_window(None, "sha256:z1", home, 2.0, 2.5, 1000, tools)
    assert len(calls) == 1 and win["cached"] is True
    assert win["start_s"] == 2.0 and win["end_s"] == 2.5 and win["n"] == 100  # 0.5 s of 5 ms buckets
    assert win["duration_s"] == 10.0 and win["rate"] == peaks.FINE_RATE
    # bucket 400 is the first of 2.0 s; its value encodes 400 % 254 - 127
    assert win["peaks"][0] == [round((400 % 254 - 127) / 127, 3)] * 2


def test_a_window_is_widened_to_whole_buckets_and_cut_at_the_end_of_the_track(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    tools = _fake_tools(_pcm(_ramp_seconds(4)))
    peaks.get_peaks(audio, "sha256:z2", home, 100, tools)
    inside = peaks.get_peak_window(None, "sha256:z2", home, 1.0021, 1.0119, 1000, tools)
    assert inside["start_s"] == 1.0 and inside["end_s"] == 1.015 and inside["n"] == 3
    past = peaks.get_peak_window(None, "sha256:z2", home, 3.5, 99.0, 1000, tools)
    assert past["end_s"] == 4.0 and past["n"] == 100
    beyond = peaks.get_peak_window(None, "sha256:z2", home, 50.0, 60.0, 1000, tools)
    assert beyond["peaks"] == [] and beyond["start_s"] == beyond["end_s"] == 4.0


def test_a_wide_window_is_max_pooled_down_to_n(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    tools = _fake_tools(_pcm(_ramp_seconds(4)))
    peaks.get_peaks(audio, "sha256:z3", home, 100, tools)
    full = peaks.get_peak_window(None, "sha256:z3", home, 0.0, 4.0, peaks.MAX_BUCKETS, tools)
    pooled = peaks.get_peak_window(None, "sha256:z3", home, 0.0, 4.0, 100, tools)
    assert full["n"] == 800 and pooled["n"] == 100
    for i, (lo, hi) in enumerate(pooled["peaks"]):
        group = full["peaks"][i * 8:(i + 1) * 8]
        assert lo == min(g[0] for g in group) and hi == max(g[1] for g in group)


def test_a_comment_point_can_be_placed_within_5_ms(tmp_path):
    # the card's check: a point at 1:54.30 must land within 50 ms; a fine bucket is 5 ms
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    step = peaks.SAMPLE_RATE // peaks.FINE_RATE
    samples = [0] * (120 * peaks.SAMPLE_RATE)
    click = int(114.30 * peaks.SAMPLE_RATE)
    samples[click] = 30000
    tools = _fake_tools(_pcm(samples))
    peaks.get_peaks(audio, "sha256:z4", home, 100, tools)
    win = peaks.get_peak_window(None, "sha256:z4", home, 114.0, 114.6, 1000, tools)
    loud = [i for i, (_, hi) in enumerate(win["peaks"]) if hi > 0.5]
    assert len(loud) == 1
    at = win["start_s"] + loud[0] / peaks.FINE_RATE
    assert abs(at - 114.30) <= step / peaks.SAMPLE_RATE


def test_an_old_cache_without_the_fine_file_decodes_once_then_serves_from_it(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    tools = _fake_tools(_pcm(_ramp_seconds(3)), calls=calls)
    peaks.get_peaks(audio, "sha256:z5", home, 100, tools)
    peaks.fine_cache_path(home, "sha256:z5").unlink()
    first = peaks.get_peak_window(audio, "sha256:z5", home, 0.0, 1.0, 1000, tools)
    again = peaks.get_peak_window(audio, "sha256:z5", home, 0.0, 1.0, 1000, tools)
    assert first["cached"] is False and again["cached"] is True and again["peaks"] == first["peaks"]
    assert len(calls) == 2


def test_a_broken_fine_file_is_made_again(tmp_path):
    home = tmp_path / "home"
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    tools = _fake_tools(_pcm(_ramp_seconds(2)), calls=calls)
    peaks.get_peaks(audio, "sha256:z6", home, 100, tools)
    fine = peaks.fine_cache_path(home, "sha256:z6")
    fine.write_bytes(fine.read_bytes()[:-3])  # an odd, short body
    assert peaks.get_peak_window(audio, "sha256:z6", home, 0.0, 1.0, 100, tools)["cached"] is False
    fine.write_bytes(b"no header line")
    assert peaks.get_peak_window(audio, "sha256:z6", home, 0.0, 1.0, 100, tools)["cached"] is False
    assert len(calls) == 3


def test_without_a_hash_the_window_is_computed_and_nothing_is_written(tmp_path):
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    win = peaks.get_peak_window(audio, None, tmp_path / "home", 0.0, 1.0, 100, _fake_tools(_pcm(_ramp_seconds(2))))
    assert win["cached"] is False and win["n"] == 100 and not (tmp_path / "home").exists()
    unsafe = peaks.get_peak_window(audio, "../x", tmp_path / "home", 0.0, 1.0, 100, _fake_tools(_pcm(_ramp_seconds(2))))
    assert unsafe["cached"] is False and not (tmp_path / "home").exists()


@pytest.mark.parametrize("start,end", [(-1, 2), (3, 3), (4, 2), ("1", 2), (True, 2), (0, float("nan")),
                                       (0, float("inf")), (None, 2)])
def test_a_bad_window_is_refused_before_any_decode(tmp_path, start, end):
    audio = tmp_path / "a.flac"
    audio.write_bytes(b"x")
    calls = []
    with pytest.raises(peaks.PeaksError) as e:
        peaks.get_peak_window(audio, None, tmp_path, start, end, 100, _fake_tools(_pcm([1] * 100), calls=calls))
    assert e.value.code == "invalid_params" and calls == []


class _Settings:
    def __init__(self, home):
        self.dpc_home_dir = home

    def get(self, section, key, fallback=None):
        return "0.05" if (section, key) == ("music", "poll_interval_s") else fallback


class _Service(MusicCommandsMixin):
    def __init__(self, home):
        self.settings = _Settings(home)


@pytest.mark.asyncio
async def test_the_command_serves_a_window_and_keeps_the_whole_track_answer_as_it_was(tmp_path, monkeypatch):
    original = commands.MusicLibrary.__init__
    tools = _fake_tools(_pcm(_ramp_seconds(3)))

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
        whole = await service.get_music_track_peaks(track_id=entry["id"], n=100)
        assert whole["status"] == "ok" and "start_s" not in whole and "end_s" not in whole
        win = await service.get_music_track_peaks(track_id=entry["id"], n=1000, start_s=1, end_s=1.5)
        assert win["status"] == "ok" and win["cached"] is True
        assert (win["start_s"], win["end_s"], win["n"]) == (1.0, 1.5, 100)
        bad = await service.get_music_track_peaks(track_id=entry["id"], start_s=2, end_s=1)
        assert bad["status"] == "error" and bad["code"] == "invalid_params"
    finally:
        await service.stop_music_library()


def test_the_window_parameters_are_optional_on_the_command():
    import inspect

    params = inspect.signature(MusicCommandsMixin.get_music_track_peaks).parameters
    assert params["start_s"].default is None and params["end_s"].default is None
    assert asyncio.iscoroutinefunction(MusicCommandsMixin.get_music_track_peaks)
