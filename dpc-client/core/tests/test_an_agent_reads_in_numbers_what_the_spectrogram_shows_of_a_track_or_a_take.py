"""`music_inspect_track` (Mike, DPC Project #58, 2026-12-11: numbers, not a picture): what the player's
spectrogram shows of a library track or a take, or of a range of it, read from the same cached grid
(`music/spectrogram.py`, `grid_report`), with the ebur128 loudness of the whole file (`loudness.py`)
and a take's stage-1 QA summary. No GPU.

The grid rules are tested on synthetic grids (each on its input and a neighbouring one: a clean
column between two clipped ones, content above the cut in 5 % and 15 % of the columns, a 40 ms and a
60 ms gap); the core commands with a fake ffmpeg (the spectrogram test's); the tool with a fake
service; the chat scoping on the music tools' real rig.
"""

from __future__ import annotations

import asyncio
import subprocess

import numpy as np
import pytest

from dpc_client_core import local_api
from dpc_client_core.dpc_agent.agent import OTHER_NODE_TURN, OWNER_TURN
from dpc_client_core.dpc_agent.owner_approval import Ask, Refuse
from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.music import commands, spectrogram as sp
from dpc_client_core.music.commands import MUSIC_COMMANDS, MusicCommandsMixin
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobError
from dpc_client_core.music.peaks import PeaksError
from tests._acestep_helpers import Rig
from tests.test_music_cross_chat_gates import (
    FRIEND, FRIENDS_GROUP, OWNER_ASKER, _exec, _multi_ctx, _MultiChatService, _populate_world, _seed_world,
)
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    Person, _clean, registry_for,
)

__all__ = ["_clean"]

SR = sp.SAMPLE_RATE


def _byte(db):
    return int(round((db - sp.DB_FLOOR) * 255 / -sp.DB_FLOOR))


def _doc(grid, clip=None, clipped_samples=None):
    grid = np.asarray(grid, np.uint8)
    cols = grid.shape[0]
    clip = np.zeros(cols, np.uint8) if clip is None else np.asarray(clip, np.uint8)
    return {"cols": cols, "grid": grid, "clip": clip, "duration_s": cols / sp.COL_RATE, "truncated": False,
            "clipped_samples": int(clip.astype(np.int64).sum()) if clipped_samples is None else clipped_samples}


def _band(cols, top_hz, db=-40.0):
    """A grid with content in every row below `top_hz` and the floor above it."""
    g = np.zeros((cols, sp.ROWS), np.uint8)
    g[:, :int(top_hz // sp.ROW_HZ)] = _byte(db)
    return g


@pytest.fixture(autouse=True)
def _forget_kept_grids():
    sp._kept.clear()
    yield
    sp._kept.clear()


# -- the grid rules ------------------------------------------------------------------------------


def test_a_cut_at_16_khz_is_found_and_a_full_band_grid_has_no_cut():
    cut = sp.grid_report(_doc(_band(200, 16000)))["top_end"]
    assert cut["no_cut"] is False and abs(cut["hz"] - 16000) <= sp.ROW_HZ
    full = sp.grid_report(_doc(_band(200, sp.SAMPLE_RATE / 2 + 1)))["top_end"]
    assert full["no_cut"] is True and full["hz"] == sp.SAMPLE_RATE / 2
    assert "10%" in cut["rule"] and "-90 dBFS" in cut["rule"]


def test_content_above_the_cut_counts_only_in_its_share_of_columns_and_only_above_the_floor():
    g = _band(200, 16000)
    g[:10, 200:220] = _byte(-40)                     # 5 % of the columns reach 17-19 kHz
    assert abs(sp.grid_report(_doc(g))["top_end"]["hz"] - 16000) <= sp.ROW_HZ
    g[:30, 200:220] = _byte(-40)                     # 15 %: now it counts
    assert sp.grid_report(_doc(g))["top_end"]["hz"] == pytest.approx(220 * sp.ROW_HZ, abs=0.1)
    quiet = _band(200, 16000)
    quiet[:, 200:220] = _byte(-100)                  # everywhere, but under the -90 dBFS floor
    assert abs(sp.grid_report(_doc(quiet))["top_end"]["hz"] - 16000) <= sp.ROW_HZ


def test_silent_columns_do_not_lower_the_top_end_and_an_all_silent_range_has_none():
    g = _band(200, 16000)
    g[:30, 190:] = _byte(-40)                         # 15 % of all columns reach the top...
    g[100:] = 0                                       # ... and half the track is silent
    assert sp.grid_report(_doc(g))["top_end"]["no_cut"] is True   # 30 of 100 sounding columns
    silent = sp.grid_report(_doc(np.zeros((100, sp.ROWS), np.uint8)))
    assert silent["top_end"]["hz"] is None and silent["silences"]["runs"] == [[0.0, 2.0, "whole"]]


def test_adjacent_clipped_columns_are_one_place_and_a_clean_column_between_makes_two():
    clip = np.zeros(200, np.uint8)
    clip[10:13] = [3, 255, 4]
    clip[20] = clip[22] = 1
    report = sp.grid_report(_doc(_band(200, 16000), clip))["clipped"]
    assert report["places"] == [[0.2, 0.26, 262], [0.4, 0.42, 1], [0.44, 0.46, 1]]
    assert report["places_total"] == 3 and report["samples"] == 264 and report["lower_bound"] is False
    assert report["capped"] is True                   # the 255 column: its place's count is a lower bound
    clip[11] = 200
    assert sp.grid_report(_doc(_band(200, 16000), clip))["clipped"]["capped"] is False


def test_the_places_are_capped_and_the_rest_counted_and_the_whole_track_keeps_its_exact_count():
    clip = np.zeros(400, np.uint8)
    clip[10:200:10] = 2                               # 19 separate places
    report = sp.grid_report(_doc(_band(400, 16000), clip, clipped_samples=9999))["clipped"]
    assert len(report["places"]) == sp.REPORT_LIST_MAX == 10 and report["places_total"] == 19
    assert report["samples"] == 9999                  # the decode's exact count, not the capped columns
    clip[50] = 255
    ranged = sp.grid_report(_doc(_band(400, 16000), clip, clipped_samples=9999), 0.9, 1.5)["clipped"]
    assert ranged["places_total"] == 3 and ranged["samples"] == 2 + 255 + 2 and ranged["lower_bound"] is True


def test_silences_dropouts_and_their_place_in_the_track():
    g = _band(500, 16000)
    g[0:30] = 0          # 0.6 s at the start: a silence
    g[200:260] = 0       # 1.2 s inside: a silence
    g[300:305] = 0       # 0.1 s inside: a dropout
    g[350:352] = 0       # 40 ms: neither
    g[400:403] = 0       # 60 ms: a dropout, the shortest
    g[480:500] = 0       # 0.4 s at the end: too short for a silence, not inside the sound
    g[100:110] = _byte(-65)   # quiet but above -70 dBFS: sound
    report = sp.grid_report(_doc(g))
    assert report["silences"]["runs"] == [[0.0, 0.6, "start"], [4.0, 5.2, "inside"]]
    assert report["dropouts"]["runs"] == [[6.0, 6.1], [8.0, 8.06]]
    tail = _band(500, 16000)
    tail[460:] = 0
    assert sp.grid_report(_doc(tail))["silences"]["runs"] == [[9.2, 10.0, "end"]]


def test_a_range_reads_its_own_columns_and_a_range_past_the_end_is_empty():
    doc = _doc(_band(500, 16000))
    ranged = sp.grid_report(doc, 2, 4)
    assert (ranged["start_s"], ranged["end_s"], ranged["whole"], ranged["empty"]) == (2.0, 4.0, False, False)
    assert sp.grid_report(doc, 0, 99)["whole"] is True
    assert sp.grid_report(doc, 20, 30)["empty"] is True
    with pytest.raises(PeaksError):
        sp.grid_report(doc, 4, 2)


def test_a_computed_grid_of_tones_finds_its_top_end_its_clip_and_its_tail():
    t = np.arange(4 * SR) / SR
    x = sum(0.2 * np.sin(2 * np.pi * f * t) for f in (1000.0, 5000.0, 14900.0))
    x[SR:SR + SR // 10] = 2.0 * np.sin(2 * np.pi * 1000 * t[SR:SR + SR // 10])   # 0.1 s clipped
    x[3 * SR:] = 0.0                                                                # 1 s of silence at the end
    samples = np.clip(np.rint(x * 32767), -32768, 32767).astype(np.int16)
    grid, clip = sp.compute(samples)
    doc = _doc(grid, clip, clipped_samples=sp._clipped_total(samples.tobytes()))
    report = sp.grid_report(doc)
    assert 14900 <= report["top_end"]["hz"] <= 15300                   # the clip's harmonics are under 10 %
    [place] = report["clipped"]["places"]
    assert place[0] == pytest.approx(1.0, abs=0.03) and place[1] == pytest.approx(1.1, abs=0.03)
    assert report["clipped"]["samples"] > 1000
    assert report["silences"]["runs"][-1][2] == "end" and report["silences"]["runs"][-1][1] == 4.0


# -- the core commands -----------------------------------------------------------------------------

SUMMARY = """[Parsed_ebur128_0 @ 0000021f] Summary:

  Integrated loudness:
    I:         -11.4 LUFS
    Threshold: -21.4 LUFS

  Loudness range:
    LRA:         5.2 LU

  True peak:
    Peak:       -0.4 dBFS
"""


def _sine(freq, seconds, amp=0.5):
    t = np.arange(int(seconds * SR)) / SR
    return np.clip(np.rint(amp * 32767 * np.sin(2 * np.pi * freq * t)), -32768, 32767).astype(np.int16)


def _tools(calls, *, measure_rc=0):
    pcm = _sine(1000, 3.0).astype("<i2").tobytes()

    def runner(cmd, *, timeout):
        calls.append(list(cmd))
        if any("ebur128" in str(c) for c in cmd):
            return subprocess.CompletedProcess(cmd, measure_rc, b"", SUMMARY.encode() if not measure_rc else b"boom")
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


async def _library_service(tmp_path, monkeypatch, tools, names=("a.mp3",)):
    original = commands.MusicLibrary.__init__

    def init(self, home, **kw):
        kw.setdefault("tools", tools)
        kw.setdefault("save_delay_s", 0.01)
        original(self, home, **kw)

    monkeypatch.setattr(commands.MusicLibrary, "__init__", init)
    music = tmp_path / "Music"
    music.mkdir()
    for name in names:
        (music / name).write_bytes(b"audio-" + name.encode())
    service = _Service(tmp_path / "dpc")
    await service.add_music_folder(path=str(music))
    await service.rescan_music_folder()
    await service._music_library_instance.wait_hashed()
    return service


def test_the_inspect_commands_are_for_the_agent_tools_only_and_slow():
    for name in ("inspect_music_track", "inspect_music_take"):
        assert name not in MUSIC_COMMANDS and name not in local_api.ALLOWED_COMMANDS
        assert getattr(MusicCommandsMixin, name).dpc_slow is True


@pytest.mark.asyncio
async def test_a_track_is_inspected_whole_and_in_a_range_and_its_loudness_is_of_the_whole_track(tmp_path, monkeypatch):
    calls = []
    service = await _library_service(tmp_path, monkeypatch, _tools(calls))
    try:
        [entry] = (await service.list_music_library())["entries"]
        whole = await service.inspect_music_track(track_id=entry["id"])
        assert whole["status"] == "ok" and whole["grid"]["whole"] is True and whole["grid_cached"] is False
        assert whole["loudness"]["lufs_i"] == -11.4 and whole["loudness_source"] == "measured"
        assert whole["loudness_scope"] == "whole" and whole["grid"]["top_end"]["hz"] < 2000   # a 1 kHz sine
        ranged = await service.inspect_music_track(track_id=entry["id"], start_s=1, end_s=2)
        assert ranged["grid"]["whole"] is False and (ranged["grid"]["start_s"], ranged["grid"]["end_s"]) == (1.0, 2.0)
        assert ranged["grid_cached"] is True and ranged["loudness_source"] == "cached"
        assert ranged["loudness_scope"] == "whole"
        assert sum(1 for c in calls if any("ebur128" in str(x) for x in c)) == 1
        assert (await service.inspect_music_track(track_id="trk_nope"))["code"] == "unknown_track"
        before = len(calls)
        bad = await service.inspect_music_track(track_id=entry["id"], start_s=5, end_s=2)
        assert bad["code"] == "invalid_params" and len(calls) == before
        assert (await service.inspect_music_track())["code"] == "invalid_params"
    finally:
        await service.stop_music_library()


@pytest.mark.asyncio
async def test_no_ffmpeg_or_a_failed_measurement_is_said_and_nothing_is_filled_in(tmp_path, monkeypatch):
    calls = []
    service = await _library_service(tmp_path, monkeypatch, _tools(calls, measure_rc=1))
    try:
        [entry] = (await service.list_music_library())["entries"]
        failed = await service.inspect_music_track(track_id=entry["id"])
        assert failed["status"] == "ok" and "grid" in failed
        assert "loudness" not in failed and "ffmpeg could not measure" in failed["loudness_error"]
        sp._kept.clear()
        for f in (tmp_path / "dpc").rglob("*.bin"):
            f.unlink()                                   # the grid is not cached any more either
        service._music_library_instance._tools = MediaTools(ffmpeg=None, ffprobe=None)
        bare = await service.inspect_music_track(track_id=entry["id"])
        assert bare["status"] == "ok" and "grid" not in bare and bare["grid_error"]["code"] == "no_ffmpeg"
        assert "loudness" not in bare and "ffmpeg is not on PATH" in bare["loudness_error"]
    finally:
        await service.stop_music_library()


class _TakeStore:
    def __init__(self, takes):
        self.takes = takes
        self.recorded = []

    def get_take(self, tid):
        if tid not in self.takes:
            raise MusicJobError("not_found", f"no take {tid!r}")
        return self.takes[tid]

    def set_take_loudness(self, tid, record):
        self.recorded.append((tid, record))
        self.takes[tid] = {**self.takes[tid], "loudness": record}
        return self.takes[tid]


@pytest.mark.asyncio
async def test_a_take_is_inspected_from_its_own_file_with_its_loudness_record_and_qa(tmp_path, monkeypatch):
    calls = []
    service = await _library_service(tmp_path, monkeypatch, _tools(calls))
    flac = tmp_path / "take.flac"
    flac.write_bytes(b"take audio")
    file = {"uri": flac.as_uri(), "content_hash": "audio:take1", "duration_s": 3.0}
    gates = {g: {"status": "pass"} for g in ("length", "clipping", "true_peak", "silence")}
    store = _TakeStore({
        "tak_new": {"id": "tak_new", "job_id": "job_1", "file": file, "loudness": None,
                    "qa_report": {"verdict": "passed", "gates": gates}},
        "tak_old": {"id": "tak_old", "job_id": "job_1", "file": dict(file, content_hash="audio:take2"),
                    "loudness": {"lufs_i": -9.0, "lra": 3.0, "true_peak_dbtp": -0.2}},
    })

    async def jobs():
        return store

    monkeypatch.setattr(service, "_music_jobs", jobs)
    try:
        fresh = await service.inspect_music_take(take_id="tak_new", start_s=0.5)
        assert fresh["status"] == "ok" and fresh["grid"]["whole"] is False and fresh["grid"]["start_s"] == 0.5
        assert fresh["loudness"]["lufs_i"] == -11.4 and fresh["loudness_source"] == "measured"
        assert store.recorded and store.recorded[0][0] == "tak_new"        # recorded, as the A/B does
        assert fresh["qa_summary"]["text"] == "QA passed"
        before = sum(1 for c in calls if any("ebur128" in str(x) for x in c))
        kept = await service.inspect_music_take(take_id="tak_old")
        assert kept["loudness"]["lufs_i"] == -9.0 and kept["loudness_source"] == "take record"
        assert kept["qa_summary"]["verdict"] == "not_measured"
        assert sum(1 for c in calls if any("ebur128" in str(x) for x in c)) == before
        assert (await service.inspect_music_take(take_id="tak_none"))["code"] == "not_found"
    finally:
        await service.stop_music_library()


# -- the tool ----------------------------------------------------------------------------------------

GRID = {"start_s": 0.0, "end_s": 184.32, "whole": True, "empty": False, "duration_s": 184.32, "truncated": False,
        "clipped": {"samples": 1234, "lower_bound": False, "places_total": 12,
                    "places": [[12.0 + i, 12.06 + i, 100] for i in range(10)]},
        "top_end": {"hz": 16020.1, "no_cut": False, "max_hz": 22050.0, "rule": sp.TOP_END_RULE},
        "silences": {"runs": [[0.0, 0.62, "start"]], "total": 1, "rule": "every 86 Hz band below -70 dBFS"},
        "dropouts": {"runs": [], "total": 0, "rule": "60 ms to 0.5 s"}}
LOUD = {"lufs_i": -9.8, "lra": 4.1, "true_peak_dbtp": -0.9}


def _owner_ctx(tmp_path):
    return ToolContext(agent_root=tmp_path, turn_class="owner", message_source="ui", conversation_id="chat-1")


def _fake(monkeypatch, answers):
    calls = []

    def call(ctx, method, *, timeout=music_tools.SERVICE_CALL_TIMEOUT_S, **kwargs):
        calls.append((method, kwargs, timeout))
        answer = answers[method]
        return answer(**kwargs) if callable(answer) else answer

    monkeypatch.setattr(music_tools, "_service_call", call)
    return calls


def test_the_tool_says_the_numbers_their_rules_and_what_the_loudness_is_of(tmp_path, monkeypatch):
    calls = _fake(monkeypatch, {"inspect_music_take": {
        "status": "ok", "take_id": "tak_1", "grid": GRID, "grid_cached": True, "loudness": LOUD,
        "loudness_source": "take record", "loudness_scope": "whole",
        "qa_summary": {"verdict": "failed", "text": "QA failed: clipping"}}})
    out = music_tools.music_inspect_track(_owner_ctx(tmp_path), take_id="tak_1")
    assert out.splitlines()[0] == "take tak_1, whole file (0.00–184.32 s; spectrogram cached: yes)"
    assert "loudness (ebur128, of the whole take): -9.8 LUFS integrated, true peak -0.9 dBTP, LRA 4.1 LU" in out
    assert "stage-1 QA (whole take): QA failed: clipping" in out
    assert "clipped: 1234 samples" in out and "in 12 place(s)" in out and "12.00–12.06 s (100)" in out
    assert out.count("(100)") == 10 and "and 2 more" in out and "lower bound" not in out
    assert "effectively empty above 16.0 kHz (rule: the top edge of the highest" in out
    assert "silences (every 86 Hz band below -70 dBFS): 0.00–0.62 s (start)" in out and "dropouts (60 ms to 0.5 s): none" in out
    assert calls[0][0] == "inspect_music_take" and calls[0][1] == {"take_id": "tak_1", "start_s": None, "end_s": None}
    assert calls[0][2] == music_tools.INSPECT_SERVICE_CALL_TIMEOUT_S
    capped = dict(GRID, clipped=dict(GRID["clipped"], capped=True))
    _fake(monkeypatch, {"inspect_music_take": {"status": "ok", "grid": capped, "loudness": LOUD}})
    assert "so a place's count is a lower bound" in music_tools.music_inspect_track(_owner_ctx(tmp_path), take_id="t")


def test_a_range_says_the_loudness_is_not_of_the_range_and_a_track_uses_the_track_command(tmp_path, monkeypatch):
    ranged = dict(GRID, whole=False, start_s=30.0, end_s=60.0, clipped={"samples": 0, "lower_bound": False,
                                                                         "places": [], "places_total": 0},
                  top_end=dict(GRID["top_end"], hz=22050.0, no_cut=True))
    calls = _fake(monkeypatch, {"inspect_music_track": {
        "status": "ok", "track_id": "trk_1", "grid": ranged, "grid_cached": False, "loudness": LOUD,
        "loudness_source": "cached", "loudness_scope": "whole"}})
    out = music_tools.music_inspect_track(_owner_ctx(tmp_path), track_id="trk_1", start_s="30", end_s=60)
    assert out.splitlines()[0] == "library track trk_1, range 30.00–60.00 s of 184.32 s (spectrogram cached: no)"
    assert "loudness (ebur128, of the whole track, not of the range)" in out
    assert "clipped: none" in out and "content reaches 22.05 kHz, the top of the analysed band: no cut" in out
    assert "stage-1 QA" not in out
    assert calls[0][1] == {"track_id": "trk_1", "start_s": 30.0, "end_s": 60.0}


def test_a_missing_grid_and_loudness_are_said_not_invented(tmp_path, monkeypatch):
    _fake(monkeypatch, {"inspect_music_take": {
        "status": "ok", "take_id": "tak_1", "grid_error": {"code": "no_ffmpeg", "message": "ffmpeg is not on PATH"},
        "loudness_error": "ffmpeg is not on PATH; the loudness is measured with ffmpeg ebur128",
        "loudness_scope": "whole", "qa_summary": {"text": "QA not measured: clipping"}}})
    out = music_tools.music_inspect_track(_owner_ctx(tmp_path), take_id="tak_1", start_s=1, end_s=2)
    assert "loudness: not measured: ffmpeg is not on PATH" in out
    assert "spectrogram not read: no_ffmpeg: ffmpeg is not on PATH" in out
    assert not any(line.startswith(("clipped:", "top end:", "silences", "dropouts")) for line in out.splitlines())
    assert "LUFS" not in out


def test_bad_arguments_and_an_unknown_id_are_refused_in_words(tmp_path, monkeypatch):
    calls = _fake(monkeypatch, {"inspect_music_track": {"status": "error", "code": "unknown_track",
                                                         "message": "no library track 'trk_x'"}})
    ctx = _owner_ctx(tmp_path)
    assert "give track_id or take_id" in music_tools.music_inspect_track(ctx)
    assert "not both" in music_tools.music_inspect_track(ctx, track_id="trk_1", take_id="tak_1")
    assert "start_s must be a number" in music_tools.music_inspect_track(ctx, track_id="trk_1", start_s="soon")
    assert "end_s must be a number" in music_tools.music_inspect_track(ctx, track_id="trk_1", end_s=True)
    assert calls == []
    out = music_tools.music_inspect_track(ctx, track_id="trk_x")
    assert out == "⚠️ inspecting track trk_x failed: unknown_track: no library track 'trk_x'"


def test_the_tool_is_off_by_default_asks_for_others_and_has_its_own_timeout():
    entry = {e.name: e for e in music_tools.get_tools()}["music_inspect_track"]
    assert entry.default_enabled is False and entry.owner_approval_for_others is True and not entry.owner_only
    assert entry.timeout_sec == music_tools.INSPECT_TOOL_TIMEOUT_S > music_tools.INSPECT_SERVICE_CALL_TIMEOUT_S
    assert set(entry.schema["parameters"]["properties"]) == {"track_id", "take_id", "start_s", "end_s"}


# -- the chat scoping, on the real rig ------------------------------------------------------------------


def _norm(text, *ids):
    for i in ids:
        text = text.replace(i, "<ID>")
    return text


@pytest.mark.asyncio
async def test_a_turn_that_may_not_see_the_take_is_refused_alike_for_another_chats_and_an_unknown_id(
        tmp_path, monkeypatch):
    _user_home, dpc_home = await _seed_world(tmp_path, monkeypatch)
    async with Rig(dpc_home) as rig:
        person = Person(True)
        service = _MultiChatService(dpc_home, rig, person)
        data = await _populate_world(rig, dpc_home, service)
        take_dm, trk_dm, trk_folder = data["take_dm"], data["trk_dm"], data["trk_folder"]
        take_group = data["take_group"]

        for asker, cls in ((OWNER_ASKER, OTHER_NODE_TURN), (FRIEND, OTHER_NODE_TURN)):
            ctx = _multi_ctx(dpc_home, service, FRIENDS_GROUP, asker=asker, turn_class=cls)
            reg = registry_for(ctx)
            other = await _exec(reg, ctx, "music_inspect_track", take_id=take_dm["id"])
            unknown = await _exec(reg, ctx, "music_inspect_track", take_id="tak_0000000000000000")
            assert "not_your_job" in other and _norm(other, take_dm["id"]) == _norm(unknown, "tak_0000000000000000")
            for track in (trk_dm, trk_folder):
                out = await _exec(reg, ctx, "music_inspect_track", track_id=track)
                assert "not_your_job" in out and "LUFS" not in out and "clipped" not in out
        assert person.asked == [], "a refused read raises no card"

        # The group's own take: the owner in the group reads it with no card; a friend's turn asks the owner.
        owner_ctx = _multi_ctx(dpc_home, service, FRIENDS_GROUP, asker=OWNER_ASKER, turn_class=OTHER_NODE_TURN)
        out = await _exec(registry_for(owner_ctx), owner_ctx, "music_inspect_track", take_id=take_group["id"])
        assert out.startswith(f"take {take_group['id']}") and "not_your_job" not in out, out
        assert person.asked == []
        friend_ctx = _multi_ctx(dpc_home, service, FRIENDS_GROUP, asker=FRIEND, turn_class=OTHER_NODE_TURN)
        out = await _exec(registry_for(friend_ctx), friend_ctx, "music_inspect_track", take_id=take_group["id"])
        assert out.startswith(f"take {take_group['id']}"), out
        assert len(person.asked) == 1 and FRIENDS_GROUP in person.asked[-1]["details"]
        assert take_group["id"] in person.asked[-1]["details"]

        # The approval check itself: neutral Refuse before any card, Ask naming the take and the chat.
        gate = {e.name: e for e in music_tools.get_tools()}["music_inspect_track"].approval_check
        refused = await asyncio.to_thread(gate, friend_ctx, {"take_id": take_dm["id"]})
        asked = await asyncio.to_thread(gate, friend_ctx, {"take_id": take_group["id"]})
        assert isinstance(refused, Refuse) and "not_your_job" in refused.text
        assert isinstance(asked, Ask) and take_group["id"] in asked.details

        # The owner's own 1:1 reads the 1:1 take.
        dm_ctx = _multi_ctx(dpc_home, service, data["job_dm"]["requested_by"]["conversation_id"],
                            asker=OWNER_ASKER, turn_class=OWNER_TURN)
        out = await _exec(registry_for(dm_ctx), dm_ctx, "music_inspect_track", take_id=take_dm["id"])
        assert out.startswith(f"take {take_dm['id']}") and "not_your_job" not in out, out
