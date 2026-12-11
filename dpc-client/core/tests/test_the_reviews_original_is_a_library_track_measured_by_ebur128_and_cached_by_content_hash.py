"""The A/B review's Original (Mike, DPC Project #48, 2026-12-11): the source track of a job is
level-matched with the takes, so its integrated loudness is measured with the same ffmpeg
ebur128 as a take's (`loudness.py`) by `measure_music_track_loudness`, and cached by content
hash under `music/loudness/` (a library track has no take record to hold it)."""

import asyncio
import subprocess

import numpy as np
import pytest

from dpc_client_core import local_api
from dpc_client_core.music import commands
from dpc_client_core.music import loudness as ld
from dpc_client_core.music.commands import MUSIC_COMMANDS, MusicCommandsMixin
from dpc_client_core.music.identity import MediaTools

SUMMARY = """[Parsed_ebur128_0 @ 0000021f] Summary:

  Integrated loudness:
    I:         -11.4 LUFS
    Threshold: -21.4 LUFS

  Loudness range:
    LRA:         5.2 LU

  True peak:
    Peak:       -0.4 dBFS
"""


def _tools(calls):
    """ffmpeg that prints the ebur128 summary when asked to measure, and PCM for anything else
    (the library's hashing)."""
    pcm = (np.sin(np.arange(8000 * 2) / 8.0) * 8000).astype("<i2").tobytes()

    def runner(cmd, *, timeout):
        if any("ebur128" in str(c) for c in cmd):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", SUMMARY.encode("utf-8"))
        return subprocess.CompletedProcess(cmd, 0, pcm, b"")

    return MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=runner)


class _Settings:
    def __init__(self, home):
        self.dpc_home_dir = home

    def get(self, section, key, fallback=None):
        return "0.05" if (section, key) == ("music", "poll_interval_s") else fallback


class _Service(MusicCommandsMixin):
    def __init__(self, home):
        self.settings = _Settings(home)


def test_the_command_is_registered_allowed_recorded_and_slow():
    name = "measure_music_track_loudness"
    assert name in MUSIC_COMMANDS and name in local_api.ALLOWED_COMMANDS
    # A measure_ command runs ffmpeg and writes its cache: the ledger records it, as it does
    # measure_music_take_loudness (test_local_api_action_ledger's mutating prefixes).
    assert name not in local_api.READ_ONLY_COMMANDS and local_api.is_recorded_command(name)
    fn = MusicCommandsMixin.measure_music_track_loudness
    assert asyncio.iscoroutinefunction(fn) and fn.dpc_slow is True


def test_a_track_is_measured_once_and_then_answered_from_the_cache(tmp_path):
    f = tmp_path / "a.flac"
    f.write_bytes(b"audio")
    calls = []
    home = tmp_path / "dpc"
    rec, cached = ld.track_loudness(f, "audio:abc123", home, _tools(calls))
    assert (rec["lufs_i"], rec["lra"], rec["true_peak_dbtp"], cached) == (-11.4, 5.2, -0.4, False)
    assert set(rec) == set(ld.LOUDNESS_KEYS) and rec["measured_by"] == ld.MEASURED_BY
    assert ld.track_cache_path(home, "audio:abc123").is_file()
    again, cached = ld.track_loudness(f, "audio:abc123", home, _tools(calls))
    assert cached is True and again == rec and len(calls) == 1
    # The cache answers even when the file is gone (it is keyed by the content, not the path).
    f.unlink()
    assert ld.track_loudness(None, "audio:abc123", home, _tools(calls))[1] is True


def test_force_measures_again_and_a_track_without_a_hash_is_measured_but_not_cached(tmp_path):
    f = tmp_path / "a.flac"
    f.write_bytes(b"audio")
    calls = []
    home = tmp_path / "dpc"
    ld.track_loudness(f, "audio:abc", home, _tools(calls))
    _, cached = ld.track_loudness(f, "audio:abc", home, _tools(calls), force=True)
    assert cached is False and len(calls) == 2
    for no_hash in (None, ""):
        _, cached = ld.track_loudness(f, no_hash, home, _tools(calls))
        assert cached is False
    assert len(calls) == 4
    assert not (home / "music" / "loudness" / ".json").exists()


@pytest.mark.parametrize("bad", ["../../etc", "a/b", "x" * 200])
def test_a_hash_that_is_not_a_safe_file_name_is_not_cached(tmp_path, bad):
    assert ld.track_cache_path(tmp_path, bad) is None
    f = tmp_path / "a.flac"
    f.write_bytes(b"audio")
    calls = []
    assert ld.track_loudness(f, bad, tmp_path, _tools(calls))[1] is False
    assert ld.track_loudness(f, bad, tmp_path, _tools(calls))[1] is False and len(calls) == 2


def test_a_damaged_or_older_cache_is_measured_again(tmp_path):
    f = tmp_path / "a.flac"
    f.write_bytes(b"audio")
    path = ld.track_cache_path(tmp_path, "audio:abc")
    path.parent.mkdir(parents=True)
    calls = []
    for text in ("not json", '{"version": 0, "loudness": {"lufs_i": -9}}', '{"version": 1, "loudness": {}}'):
        path.write_text(text, encoding="utf-8")
        rec, cached = ld.track_loudness(f, "audio:abc", tmp_path, _tools(calls))
        assert cached is False and rec["lufs_i"] == -11.4
    assert len(calls) == 3


def test_no_file_and_no_ffmpeg_are_loudness_errors(tmp_path):
    with pytest.raises(ld.LoudnessError):
        ld.track_loudness(None, "audio:none", tmp_path, _tools([]))
    f = tmp_path / "a.flac"
    f.write_bytes(b"audio")
    with pytest.raises(ld.LoudnessError):
        ld.track_loudness(f, "audio:none", tmp_path, MediaTools(ffmpeg=None))


@pytest.mark.asyncio
async def test_the_command_measures_a_library_track_and_maps_its_errors(tmp_path, monkeypatch):
    calls = []
    tools = _tools(calls)
    original = commands.MusicLibrary.__init__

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
        got = await service.measure_music_track_loudness(track_id=entry["id"])
        assert got["status"] == "ok" and got["track_id"] == entry["id"] and got["measured"] is True
        assert got["loudness"]["lufs_i"] == -11.4
        again = await service.measure_music_track_loudness(track_id=entry["id"])
        assert again["measured"] is False and again["loudness"] == got["loudness"] and len(calls) == 1
        forced = await service.measure_music_track_loudness(track_id=entry["id"], force=True)
        assert forced["measured"] is True and len(calls) == 2
        # The library entry is not changed by a measurement.
        [after] = (await service.list_music_library())["entries"]
        assert after == entry
        assert (await service.measure_music_track_loudness(track_id="nope"))["code"] == "unknown_track"
        assert (await service.measure_music_track_loudness())["code"] == "invalid_params"
        assert (await service.measure_music_track_loudness(track_id="  "))["code"] == "invalid_params"
        (music / "a.mp3").unlink()
        tools_without = MediaTools(ffmpeg=None)
        service._music_library_instance._tools = tools_without
        gone = await service.measure_music_track_loudness(track_id=entry["id"], force=True)
        assert gone["status"] == "error" and gone["code"] == "measure_failed"
    finally:
        await service.stop_music_library()
