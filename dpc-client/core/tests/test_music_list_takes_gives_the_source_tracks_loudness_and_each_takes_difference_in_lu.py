"""`music_list_takes` and the job's source track (Mike, DPC Project #59, 2026-12-11): the A/B review
level-matches the takes with the job's source track ("Source", 262592de), so an agent listing the takes
also gets the source track's integrated loudness and true peak (`measure_music_track_loudness`, measured
or cached by content hash) and each take's difference from it in LU. The source is the job's
`track_id`, else `params.source_track_id` (the UI's `jobSourceTrackId`); a song from text has none.
A loudness that cannot be had is said, and no take is compared with it.
"""

from __future__ import annotations

import pytest

from dpc_client_core.dpc_agent.agent import ASKER_HUMAN, Asker
from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.music import job_schemas as js

AGENT = "agent-a"
CHAT = "chat-1"
GROUP = "group-friends"
JOB = "job_" + "1" * 16
SOURCE = "trk_source"


def _take(tid, lufs, variant=1):
    return {"take_id": tid, "variant": variant, "duration_s": 120.0, "state": "pending", "file_exists": False,
            "loudness": {"lufs_i": lufs, "true_peak_dbtp": -1.0} if lufs is not None else None,
            "qa_summary": {"text": "QA passed"}}


TAKES = {"tak_a": _take("tak_a", -9.0, 1), "tak_b": _take("tak_b", -14.5, 2)}


def _job(job_type, *, track_id=None, params=None, conversation=CHAT):
    return {"id": JOB, "type": job_type, "state": js.REVIEW, "track_id": track_id, "params": params or {},
            "take_ids": list(TAKES),
            "requested_by": {"kind": js.REQUESTER_AGENT, "agent_id": AGENT, "conversation_id": conversation}}


def _ctx(tmp_path, *, conversation=CHAT, asker=None):
    root = tmp_path / AGENT
    if asker is None:
        return ToolContext(agent_root=root, turn_class="owner", message_source="ui", conversation_id=conversation)
    return ToolContext(agent_root=root, turn_class="other_node", message_source="group", asker=asker,
                       open_layers=frozenset(), conversation_id=conversation)


def _service(monkeypatch, job, source_answer, *, library=()):
    calls = []

    def call(ctx, method, *, timeout=music_tools.SERVICE_CALL_TIMEOUT_S, **kw):
        calls.append((method, kw, timeout))
        if method == "get_music_job":
            return {"status": "ok", "job": job if kw["job_id"] == JOB else {"id": kw["job_id"]}}
        if method == "list_music_takes":
            return {"status": "ok", "takes": [{"id": t} for t in TAKES]}
        if method == "get_music_take":
            return {"status": "ok", "take": TAKES[kw["take_id"]]}
        if method == "measure_music_track_loudness":
            if isinstance(source_answer, BaseException):
                raise source_answer
            return source_answer
        if method == "list_music_library":
            return {"status": "ok", "entries": list(library)}
        raise AssertionError(method)

    monkeypatch.setattr(music_tools, "_service_call", call)
    return calls


MEASURED = {"status": "ok", "track_id": SOURCE, "measured": False,
            "loudness": {"lufs_i": -11.4, "lra": 5.2, "true_peak_dbtp": -0.4}}


def test_a_song_from_text_lists_its_takes_as_before_and_measures_no_source(tmp_path, monkeypatch):
    calls = _service(monkeypatch, _job(js.GENERATE_FROM_TEXT), MEASURED)
    out = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB)
    assert out.splitlines()[0].startswith("take tak_a, variant 1") and "source" not in out
    assert "measure_music_track_loudness" not in [c[0] for c in calls]


@pytest.mark.parametrize("job_type", ["edit", js.COVER, js.GENERATE_SIMILAR, js.GENERATE_FROM_LYRICS])
def test_a_job_made_from_a_track_gives_the_sources_loudness_and_each_takes_difference(tmp_path, monkeypatch, job_type):
    calls = _service(monkeypatch, _job(job_type, track_id=SOURCE), MEASURED)
    lines = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB).splitlines()
    assert lines[0].startswith(f"source track {SOURCE}: -11.4 LUFS integrated, true peak -0.4 dBTP (cached)")
    assert "+ is louder" in lines[0]
    assert "-9.0 LUFS, +2.4 LU vs the source" in lines[1]
    assert "-14.5 LUFS, -3.1 LU vs the source" in lines[2]
    [measure] = [c for c in calls if c[0] == "measure_music_track_loudness"]
    assert measure[1] == {"track_id": SOURCE} and measure[2] == music_tools.SOURCE_LOUDNESS_CALL_TIMEOUT_S


def test_a_song_job_without_track_id_reads_params_source_track_id_and_a_fresh_measure_says_so(tmp_path, monkeypatch):
    calls = _service(monkeypatch, _job(js.COVER, params={"source_track_id": SOURCE}), dict(MEASURED, measured=True))
    out = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB)
    assert out.splitlines()[0].startswith(f"source track {SOURCE}: -11.4 LUFS integrated") and "(measured now)" in out
    assert [c[1] for c in calls if c[0] == "measure_music_track_loudness"] == [{"track_id": SOURCE}]


def test_an_unmeasurable_source_is_said_and_no_take_is_compared(tmp_path, monkeypatch):
    failed = {"status": "error", "code": "measure_failed",
              "message": "ffmpeg is not on PATH; the loudness is measured with ffmpeg ebur128"}
    _service(monkeypatch, _job("edit", track_id=SOURCE), failed)
    out = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB)
    assert out.splitlines()[0] == (f"source track {SOURCE}: loudness not measured: measure_failed: ffmpeg is not "
                                   "on PATH; the loudness is measured with ffmpeg ebur128")
    assert "vs the source" not in out and "-9.0 LUFS" in out


def test_a_slow_first_measurement_is_said_and_the_takes_still_listed(tmp_path, monkeypatch):
    _service(monkeypatch, _job("edit", track_id=SOURCE), TimeoutError())
    out = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB)
    assert out.splitlines()[0].startswith(f"source track {SOURCE}: loudness not measured within 15 s")
    assert "take tak_a" in out and "take tak_b" in out and "vs the source" not in out


def test_a_source_at_the_floor_and_a_take_without_loudness_are_not_compared(tmp_path, monkeypatch):
    floor = dict(MEASURED, loudness={"lufs_i": -70.0, "true_peak_dbtp": None})
    _service(monkeypatch, _job("edit", track_id=SOURCE), floor)
    out = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB)
    assert "true peak not measured" in out and "-70 LUFS floor" in out and "vs the source" not in out

    TAKES["tak_b"] = _take("tak_b", None, 2)
    try:
        _service(monkeypatch, _job("edit", track_id=SOURCE), MEASURED)
        lines = music_tools.music_list_takes(_ctx(tmp_path), job_id=JOB).splitlines()
        assert "+2.4 LU vs the source" in lines[1] and "LU vs the source" not in lines[2]
    finally:
        TAKES["tak_b"] = _take("tak_b", -14.5, 2)


def test_in_a_chat_scoped_turn_a_source_track_of_no_job_here_shows_no_loudness(tmp_path, monkeypatch):
    friend = Asker(ASKER_HUMAN, "Miron", "dpc-node-friend", is_owner=False, verified=True)
    job = _job("edit", track_id=SOURCE, conversation=GROUP)
    personal = {"id": SOURCE, "origin": "folder", "source": {"kind": "folder"}}
    calls = _service(monkeypatch, job, MEASURED, library=[personal])
    out = music_tools.music_list_takes.__wrapped__(_ctx(tmp_path, conversation=GROUP, asker=friend), job_id=JOB)
    assert out.splitlines()[0] == f"source track {SOURCE}: its loudness is not shown in this chat."
    assert "measure_music_track_loudness" not in [c[0] for c in calls] and "vs the source" not in out

    # A source the agent generated in this very chat is measured as usual.
    ours = {"id": SOURCE, "origin": "generated", "source": {"lineage": {"job_id": JOB}}}
    _service(monkeypatch, job, MEASURED, library=[ours])
    out = music_tools.music_list_takes.__wrapped__(_ctx(tmp_path, conversation=GROUP, asker=friend), job_id=JOB)
    assert out.splitlines()[0].startswith(f"source track {SOURCE}: -11.4 LUFS integrated") and "+2.4 LU" in out


def test_a_job_of_another_chat_is_still_refused_before_any_source_is_read(tmp_path, monkeypatch):
    friend = Asker(ASKER_HUMAN, "Miron", "dpc-node-friend", is_owner=False, verified=True)
    calls = _service(monkeypatch, _job("edit", track_id=SOURCE, conversation=CHAT), MEASURED)
    out = music_tools.music_list_takes.__wrapped__(_ctx(tmp_path, conversation=GROUP, asker=friend), job_id=JOB)
    assert "not_your_job" in out and SOURCE not in out
    assert [c[0] for c in calls] == ["get_music_job"]
