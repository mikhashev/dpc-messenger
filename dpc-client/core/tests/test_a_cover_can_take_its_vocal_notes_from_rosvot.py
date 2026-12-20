"""A YuE2 cover on audio.cpp can take its vocal line from ROSVOT instead of SheetSage2 (the owner compares the two,
2026-12-19). SheetSage2 still makes the score; the job param `vocal_notes` (`js.VOCAL_NOTES_PARAM`, `rosvot`; the default
`sheetsage2` is today's path) has the separated vocal read by ROSVOT, in chunks under its 160 s limit, and its notes
written as the score's Vocal voice (`music/rosvot_score.py`) on the score's own grid. One rule refuses it when a package
is missing (`MusicCapabilities._cover_problem`). Nothing here touches a GPU or a real model: the server is the fake one.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import cover_score as cs
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import region_edit as re_
from dpc_client_core.music import rosvot_score as rs
from dpc_client_core.music import similar
from dpc_client_core.music.runner import yue2_on_audiocpp
from tests._fake_audiocpp_server import ROSVOT_NOTES, SHEETSAGE2_ABC
from tests.test_a_yue2_cover_runs_on_audio_cpp_when_sheetsage2_and_the_backbone_package_are_here import (
    STOCK, _caps_with, _cover_params, _cover_run, _engine_at,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    pin_stand_in, starts,
)
from tests.test_the_speech_recognition_and_voice_activity_packages_download_through_consent_and_register_on_audio_cpp import (
    _engine, _put, _row,
)

VOCAL_NOTES = js.VOCAL_NOTES_PARAM
ROSVOT = js.VOCAL_NOTES_ROSVOT


# -- the notes written into the score ---------------------------------------------------------------------------


def _lines(abc):
    return abc.split("\n")


def _vocal_lines(abc):
    """The music lines of the Vocal voice, in order."""
    out, voice = [], None
    for line in _lines(abc)[[i for i, x in enumerate(_lines(abc)) if x.startswith("K:")][0] + 1:]:
        switch, named = cs._voice_switch(line.strip())
        if switch:
            voice = named
        elif voice == "Vocal" and cs._is_music_line(line.strip()):
            out.append(line)
    return out


def _bar_lengths(line):
    """The slots each bar of a written Vocal line adds up to (every note and rest token carries its length)."""
    bars = line.rstrip("|]").split("|")
    return [sum(int(m.group(1) or 1) for m in re.finditer(r"[\^_=]?[A-Ga-gz][,']*(\d*)", re.sub(r'"[^"]*"', "", bar)))
            for bar in bars]


NOTES = [(p, s, e) for p, s, e in ((n["pitch"], n["start"], n["end"]) for n in ROSVOT_NOTES)]


def test_the_notes_replace_the_vocal_voice_on_the_scores_own_grid_and_a_note_across_a_barline_is_tied():
    score, report = rs.replace_vocal(SHEETSAGE2_ABC, NOTES)
    # M:4/4 L:1/16 Q:1/4=120: a slot is 0.125 s and a bar 16 slots. The rest (pitch 0) is a rest, the last note
    # (3.0-4.5 s) runs 8 slots into the first verse bar and 4 into the next, tied.
    assert _vocal_lines(score) == ["z16|", '"C"C4z4E8-|"G"E4z12|', '"F"z16|"C"z16|']
    assert report == {"unit": "1/16", "slot_s": 0.125, "bars": 5, "notes_heard": 2, "notes_written": 2}   # the rest is not a note heard


def test_the_header_the_ins_voice_and_the_section_lines_stay_and_the_sections_keep_their_seconds():
    score, _ = rs.replace_vocal(SHEETSAGE2_ABC, NOTES)
    old, new = _lines(SHEETSAGE2_ABC), _lines(score)
    assert len(old) == len(new) and old[:old.index("K:C") + 1] == new[:old.index("K:C") + 1]
    for i, line in enumerate(old):
        if line.startswith("%") or line.startswith("V:") or line in ("c4d4e4f4|", "Z2|", "e4d4c4B4|Z|"):
            assert new[i] == line
    before, after = cs.score_parts(SHEETSAGE2_ABC), cs.score_parts(score)
    keep = lambda parts: [(p["name"], p["start_s"], p["end_s"]) for p in parts["parts"]]  # noqa: E731
    assert keep(before) == keep(after) and before["bpm"] == after["bpm"]
    assert cs.bar_seconds(score) == cs.bar_seconds(SHEETSAGE2_ABC) == 2.0
    # only `sung` can change: the chorus bars hold no ROSVOT note
    assert [p["sung"] for p in after["parts"]] == [False, True, False]


def _score(meter, unit, bpm, key="C", bars=2):
    lines = ["X:1", "T:", f"M:{meter}", *([f"L:{unit}"] if unit else []), f"Q:1/4={bpm}", "V: Vocal", "V: Ins", f"K:{key}",
             "V: Vocal", "|".join(["C"] * bars) + "|", "V: Ins", "|".join(["Z"] * bars) + "|", ""]
    return "\n".join(lines)


@pytest.mark.parametrize("meter,unit,bpm,bar_slots,slot_s", [
    ("4/4", "1/16", 120, 16, 0.125),
    ("3/4", "1/8", 90, 6, 1.0 / 3.0),            # a neighbour: another meter and unit length
    ("6/8", "1/16", 100, 12, 0.15),
    ("4/4", "1/8", 100, 8, 0.3),
    ("2/4", None, 120, 8, 0.125),                 # no L: a bar under 3/4 defaults to 1/16
])
def test_a_note_across_a_barline_is_split_by_the_scores_meter_and_unit_whatever_they_are(
        meter, unit, bpm, bar_slots, slot_s):
    score = _score(meter, unit, bpm)
    note = (62, 0.5 * bar_slots * slot_s, 1.5 * bar_slots * slot_s)      # from the middle of bar 1 to the middle of bar 2
    out, report = rs.replace_vocal(score, [note])
    [line] = _vocal_lines(out)
    half = bar_slots // 2
    assert line == f"z{half}D{half}-|D{half}z{half}|"
    assert _bar_lengths(line) == [bar_slots, bar_slots] and report["slot_s"] == pytest.approx(slot_s, abs=1e-4)
    assert cs.score_parts(out)["parts"] == cs.score_parts(score)["parts"]


def test_a_rest_between_notes_and_a_note_that_starts_before_the_last_one_ended_are_written_without_overlap():
    score = _score("4/4", "1/16", 120)
    out, _ = rs.replace_vocal(score, [(60, 0.0, 0.5), (0, 0.5, 1.0), (62, 0.375, 1.5), (64, 1.5, 1.52)])
    [line] = _vocal_lines(out)
    # 0.5 s is 4 slots; the second note starts at 0.375 s (3) but the first ends at 4: it moves to 4; the last note is
    # under half a slot long and is dropped
    assert line == "C4D8z4|z16|" and _bar_lengths(line) == [16, 16]


@pytest.mark.parametrize("key,pitch,written", [
    ("C", 61, "^C"), ("C", 72, "c"), ("C", 84, "c'"), ("C", 48, "C,"), ("C", 36, "C,,"),
    ("G", 66, "F"), ("G", 65, "=F"),                         # F# is in G major: plain F is the sharp, F natural is explicit
    ("F", 70, "B"), ("F", 71, "=B"), ("F", 61, "_D"),        # Bb is in F major; a black key in a flat key is a flat
    ("Am", 60, "C"), ("Dm", 70, "B"), ("D dorian", 72, "c"),
])
def test_a_pitch_is_spelled_against_the_key_signature(key, pitch, written):
    out, _ = rs.replace_vocal(_score("4/4", "1/16", 120, key=key), [(pitch, 0.0, 0.5)])
    assert _vocal_lines(out)[0].startswith(written + "4z") or _vocal_lines(out)[0].startswith(written + "4|")


def test_an_accidental_holds_for_its_letter_in_the_bar_so_the_next_natural_is_written_out():
    out, _ = rs.replace_vocal(_score("4/4", "1/16", 120), [(61, 0.0, 0.25), (60, 0.25, 0.5)])
    assert _vocal_lines(out)[0].startswith("^C2=C2z12|")


@pytest.mark.parametrize("abc,words", [
    (_score("5/4", "1/8", 120).replace("5/4", "7/16"), "whole number"),                    # 3.5 units a bar
    (_score("4/4", "1/16", 120).replace("V: Vocal\nC|", "V: Vocal\nL:1/8\nC|"), "unit length"),
    ("X:1\nM:4/4\nK:C\nCDEF|\n", "tempo"),
    (_score("4/4", "1/16", 120).replace("V: Vocal", "V: Voice"), "no Vocal voice"),
], ids=["a bar that is not whole units", "L: inside the Vocal voice", "no tempo", "no Vocal voice"])
def test_a_score_this_cannot_be_written_into_is_refused_with_the_reason(abc, words):
    with pytest.raises(rs.RosvotScoreError) as err:
        rs.replace_vocal(abc, [(60, 0.0, 0.5)])
    assert words in str(err.value)


def test_notes_outside_the_vocal_bars_or_without_a_pitch_leave_nothing_to_write():
    score = _score("4/4", "1/16", 120)
    for notes in ([], [(0, 0.0, 1.0)], [(60, 40.0, 41.0)], [(200, 0.0, 1.0)]):
        with pytest.raises(rs.RosvotScoreError):
            rs.replace_vocal(score, notes)


def test_the_same_notes_give_the_same_score():
    assert rs.replace_vocal(SHEETSAGE2_ABC, NOTES) == rs.replace_vocal(SHEETSAGE2_ABC, list(reversed(NOTES)))


# -- the server's answer ------------------------------------------------------------------------------------------


def _b64(doc):
    import base64
    return base64.b64encode(json.dumps(doc).encode()).decode()


@pytest.mark.parametrize("answer", [
    {"custom_schema_output": {"schema": "rosvot-notes-v1", "data": {"notes": ROSVOT_NOTES}}},
    {"artifacts": [{"id": "result", "payload": _b64({"notes": ROSVOT_NOTES})}]},
    {"text": json.dumps({"notes": ROSVOT_NOTES})},
    {"text": "not json", "artifacts": [{"id": "other", "payload": "x"},
                                      {"id": "result", "payload": _b64({"notes": ROSVOT_NOTES})}]},
], ids=["custom_schema_output", "result artifact", "text", "artifact after a text that is not JSON"])
def test_the_notes_are_read_from_whichever_of_the_three_places_has_them(answer):
    assert rs.notes_of(answer) == [(60, 2.0, 2.5), (0, 2.5, 3.0), (64, 3.0, 4.5)]


def test_a_note_without_numbers_or_ending_before_it_starts_is_skipped_and_no_list_is_an_error():
    answer = {"text": json.dumps({"notes": [{"pitch": 60, "start": 1, "end": 2}, {"pitch": "x", "start": 1, "end": 2},
                                            {"pitch": 61, "start": 3, "end": 2}, {"pitch": 62, "start": True, "end": 5},
                                            "junk", {"pitch": 63.0, "start": 0.0, "end": 0.5}]})}
    assert rs.notes_of(answer) == [(60, 1.0, 2.0), (63, 0.0, 0.5)]
    for bad in ({}, {"text": "[]"}, {"custom_schema_output": {"data": {"notes": "x"}}}):
        with pytest.raises(rs.RosvotScoreError):
            rs.notes_of(bad)


# -- the chunks ---------------------------------------------------------------------------------------------------

HOP = 0.05


def _quiet(total_s, *runs):
    flags = [False] * int(round(total_s / HOP))
    for a, b in runs:
        for i in range(int(round(a / HOP)), int(round(b / HOP))):
            flags[i] = True
    return flags


def test_a_stem_of_at_most_the_budget_is_one_request():
    for total in (3.0, 149.9, 150.0):
        assert rs.plan_chunks(_quiet(total), HOP, total) == [(0.0, total)]


def test_a_longer_stem_is_cut_in_the_longest_silence_of_the_last_half_of_the_budget():
    # a 1 s gap at 140, a 3 s gap at 146-149 (the longest under 150), and one at 60 s that is before the window
    total = 320.0
    chunks = rs.plan_chunks(_quiet(total, (60.0, 70.0), (140.0, 141.0), (146.0, 149.0)), HOP, total)
    assert chunks[0] == (0.0, 147.5)
    assert all(b - a <= 150.0 for a, b in chunks) and chunks[0][1] == chunks[1][0] and chunks[-1][1] == total
    assert len(chunks) == 3


def test_a_tie_cuts_at_the_later_silence_and_a_stem_without_silence_is_cut_at_the_budget():
    assert rs.plan_chunks(_quiet(200.0, (100.0, 101.0), (120.0, 121.0)), HOP, 200.0)[0] == (0.0, 120.5)
    assert rs.plan_chunks(_quiet(200.0), HOP, 200.0)[0] == (0.0, 150.0)
    # a neighbour: a silence only before the window is not a place to cut
    assert rs.plan_chunks(_quiet(200.0, (10.0, 20.0)), HOP, 200.0)[0] == (0.0, 150.0)


def test_silent_frames_are_the_frames_under_the_threshold():
    rate = 1000
    mono = np.concatenate([np.full(rate, 0.5), np.zeros(rate), np.full(rate // 2, 0.0001), np.full(rate // 2, 0.2)])
    flags = rs.silent_frames(mono, rate, hop_s=0.5)
    assert flags == [False, False, True, True, True, False]      # 0.0001 is -80 dBFS, under the -45 dBFS threshold
    assert rs.silent_frames(np.zeros(0), rate) == []


def test_the_notes_of_a_chunk_are_put_back_at_its_place():
    assert rs.shift([(60, 1.0, 2.0)], 143.0) == [(60, 144.0, 145.0)]


class _FakeRunner:
    engine_job_timeout_s = 600.0

    def __init__(self, stem, total_s):
        self.stem, self.total_s, self.stored = stem, total_s, None

    async def _check(self, job_id):
        return None

    async def _engine_call(self, job_id, engine, call):
        return await call

    async def _separate_on_audiocpp(self, job_id, engine, source, work_dir, precision=None):
        self.separated_at = precision
        return self.stem, work_dir / "instrumental.wav", {"models": {"separator": {"name": "Mel", "sha256": "ab"}}}


class _FakeEngine:
    def __init__(self, tmp_path):
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.calls = []

    def work_dir(self):
        return self.work

    def release_work_dir(self, path):
        self.released = path

    def rosvot_registration(self):
        return SimpleNamespace(path=self.work / "rosvot.gguf")

    def identity(self, *, model_sha256=True, packages=None):
        return {"models": {role: {"sha256": "sha256:" + "cd" * 32, "bytes": 7} for role in packages}}

    async def run_task(self, model_id, request, *, source=None, rate=None, channels=1, timeout_s=None):
        pcm = re_.read_pcm(Path(source))
        self.calls.append({"model": model_id, "request": request, "source": Path(source), "frames": pcm.frames,
                           "rate": pcm.rate, "to_rate": rate, "channels": channels})
        return {"text": json.dumps({"notes": [{"pitch": 60, "start": 1.0, "end": 2.0, "word_index": 1}]})}


def _stem(path, total_s, quiet=(), rate=2000):
    data = np.full(int(total_s * rate), 0.3, dtype=np.float32)
    for a, b in quiet:
        data[int(a * rate):int(b * rate)] = 0.0
    re_.write_wav_s24(path, [data[:, None]], rate=rate, channels=1)
    return path


@pytest.mark.asyncio
async def test_a_long_stem_goes_in_chunks_cut_in_silence_and_the_notes_come_back_offset(tmp_path):
    stem = _stem(tmp_path / "vocals.wav", 330.0, quiet=[(140.0, 146.0), (300.0, 301.0)])
    runner, engine = _FakeRunner(stem, 330.0), _FakeEngine(tmp_path)
    raw = await similar._rosvot_on_audiocpp(runner, "job_1", engine, tmp_path / "source.wav", 330.0)
    doc = json.loads(raw)
    # the first cut is the middle of the 6 s silence in 75-150 s; the second window (218-293 s) holds none: 293 s
    assert [(c["start_s"], c["end_s"]) for c in doc["chunks"]] == [(0.0, 143.0), (143.0, 293.0), (293.0, 330.0)]
    assert [c["frames"] / c["rate"] for c in engine.calls] == [143.0, 150.0, 37.0]
    assert all(c["model"] == ac.ROSVOT_MODEL_ID and c["request"] == {"options": {"output_format": "json"}}
               and c["to_rate"] == 24000 and c["channels"] == 1 for c in engine.calls)
    assert doc["notes"] == [[60, 1.0, 2.0], [60, 144.0, 145.0], [60, 294.0, 295.0]] and doc["stem_s"] == 330.0
    assert doc["engine"] == "audio.cpp" and engine.released == engine.work


@pytest.mark.asyncio
async def test_a_stem_under_the_budget_is_one_request_on_the_stem_itself(tmp_path):
    stem = _stem(tmp_path / "vocals.wav", 100.0)
    runner, engine = _FakeRunner(stem, 100.0), _FakeEngine(tmp_path)
    doc = json.loads(await similar._rosvot_on_audiocpp(runner, "job_1", engine, tmp_path / "source.wav", 100.0))
    [call] = engine.calls
    assert call["source"] == stem and doc["notes"] == [[60, 1.0, 2.0]] and len(doc["chunks"]) == 1


@pytest.mark.asyncio
async def test_an_answer_with_no_notes_list_fails_the_job_naming_rosvot(tmp_path):
    from dpc_client_core.music.runner import _JobFailure
    stem = _stem(tmp_path / "vocals.wav", 10.0)
    engine = _FakeEngine(tmp_path)

    async def answers_nothing(*_a, **_k):
        return {"text": "no"}
    engine.run_task = answers_nothing
    with pytest.raises(_JobFailure) as err:
        await similar._rosvot_on_audiocpp(_FakeRunner(stem, 10.0), "job_1", engine, tmp_path / "s.wav", 10.0)
    assert "ROSVOT" in str(err.value)


# -- the param and the one rule -----------------------------------------------------------------------------------


def test_the_param_is_validated_with_sheetsage2_as_the_default_and_only_on_a_yue2_cover():
    assert js.normalize_params_song(js.COVER, _cover_params(), track_id="t")[VOCAL_NOTES] == js.VOCAL_NOTES_SHEETSAGE2
    assert js.normalize_params_song(js.COVER, _cover_params(**{VOCAL_NOTES: ROSVOT}), track_id="t")[VOCAL_NOTES] == ROSVOT
    for bad in ("ROSVOT", "", "both", None, 1):
        with pytest.raises(js.ParamsError) as err:
            js.normalize_params_song(js.COVER, _cover_params(**{VOCAL_NOTES: bad}), track_id="t")
        assert err.value.field == VOCAL_NOTES
    on_acestep = {**_cover_params(**{VOCAL_NOTES: ROSVOT}), "engine": "acestep"}
    with pytest.raises(js.ParamsError) as err:
        js.normalize_params_song(js.COVER, on_acestep, track_id="t")
    assert err.value.field == VOCAL_NOTES


def _with_packages(tmp_path, monkeypatch, separator=True, rosvot=True):
    home, engine = _engine_at(tmp_path, monkeypatch)
    models_dir = ac.default_models_dir(home)
    for wanted, precision, family in ((separator, engine.mel_band_roformer_precision(), ac.MEL_BAND_ROFORMER_FAMILY),
                                      (rosvot, ac.ROSVOT_PRECISIONS[ac.ROSVOT_PRECISION], ac.ROSVOT_FAMILY)):
        if wanted:
            path = models_dir / precision.package
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"GGUF " + family.encode())
            pin_stand_in(monkeypatch, path, family, precision.precision)
    return home, engine


ROSVOT_COVER = {"engine": "yue2", "backbone": STOCK, VOCAL_NOTES: ROSVOT}


@pytest.mark.parametrize("separator,rosvot,words", [
    (True, False, ["ROSVOT", "no ROSVOT package"]),
    (False, True, ["Mel-Band RoFormer", "separating the vocal"]),
    (False, False, ["Mel-Band RoFormer"]),
], ids=["no ROSVOT package", "no separator package", "neither"])
def test_without_a_package_the_cover_is_refused_naming_it_and_yue2_cpp_does_not_stand_in(
        tmp_path, monkeypatch, separator, rosvot, words):
    _home, engine = _with_packages(tmp_path, monkeypatch, separator, rosvot)
    caps = _caps_with(engine, "with transcriber")          # yue2.cpp could sing the default cover
    assert caps.unsupported_reason(js.COVER, {"engine": "yue2", "backbone": STOCK}) is None
    reason = caps.unsupported_reason(js.COVER, ROSVOT_COVER)
    assert reason and all(w in reason for w in words), reason
    assert "C:\\" not in reason and tmp_path.name not in reason
    with pytest.raises(js.ParamsError) as err:
        caps.check_params(js.COVER, ROSVOT_COVER)
    # the backbone alone could sing it, so the refusal names ROSVOT's side (Anti, team chat 919)
    assert err.value.field == VOCAL_NOTES and all(w in err.value.message for w in words)
    assert yue2_on_audiocpp(js.COVER, ROSVOT_COVER, engine) is True      # audio.cpp refuses it; yue2.cpp never sings it
    # the default word is the cover it was before
    assert yue2_on_audiocpp(js.COVER, {"engine": "yue2", "backbone": STOCK, VOCAL_NOTES: "sheetsage2"}, engine) is True


def test_with_both_packages_the_door_check_params_and_the_runner_agree_it_runs_on_audio_cpp(tmp_path, monkeypatch):
    _home, engine = _with_packages(tmp_path, monkeypatch)
    for cpp in ("absent", "with transcriber"):
        caps = _caps_with(engine, cpp)
        assert caps.unsupported_reason(js.COVER, ROSVOT_COVER) is None
        caps.check_params(js.COVER, ROSVOT_COVER)
    assert yue2_on_audiocpp(js.COVER, ROSVOT_COVER, engine) is True


def test_the_lease_names_a_size_only_when_every_model_of_the_cover_is_measured():
    assert similar.cover_lease_vram(4852, 4306) == 4852                                  # today's two, unchanged
    assert similar.cover_lease_vram(4852, 4306, 1792, 900) == 4852
    assert similar.cover_lease_vram(4852, 4306, 1792, None) is None                      # ROSVOT unmeasured
    assert similar.cover_lease_vram(4852, 4306, None, 900) is None
    assert ac.ROSVOT_PRECISIONS[ac.ROSVOT_PRECISION].vram_mib is None


# -- the run on the fake server -------------------------------------------------------------------------------------


async def _run(tmp_path, monkeypatch, _before_run=None, _state=None, **params):
    """`_cover_run` of the SheetSage2 cover test, with the params this file asks for (and ROSVOT's packages here)."""
    from tests.test_a_yue2_cover_runs_on_audio_cpp_when_sheetsage2_and_the_backbone_package_are_here import (
        LINES, VERSION, _flac_stubs, _caps, _runner, fake_decoder, fake_env, mp_prov, without_tools, write_base,
        MusicJobStore, Service, _recorded, sidecar_of, SOURCE_S,
    )
    from dpc_client_core.music.identity import MediaTools
    from dpc_client_core.music.library import MusicLibrary
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2,sheetsage2,separation")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home, engine = _with_packages(tmp_path, monkeypatch)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
    await library.open()
    runner = _runner(store, engine, svc, home)
    runner._decode_control = fake_decoder

    async def the_library():
        return library
    runner._library = the_library
    try:
        entry = await library.register_generated(str(write_base(home / "music" / "Night Drive.wav", SOURCE_S)),
                                                 job_id="job_" + "1" * 16, lineage={"variant": 1})
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": SOURCE_S, "title": "Night Drive"}
        body = {"caption": "russian rock, male vocal", "engine": "yue2", "lyrics": LINES, "cot": "melody",
                "variants": 1, "seed": 5, **params}
        job = store.create_job(js.COVER, body, track_id=entry["id"], base_version_id=VERSION, source=source)
        assert job["state"] == js.QUEUED, job.get("state_reason")
        if _before_run:
            _before_run(home, engine)       # e.g. a package taken away between the proposal and the run
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == (_state or js.REVIEW), done.get("state_reason")
        if _state:
            return SimpleNamespace(rec=rec, job=done, runs=_recorded(rec, "tasks-run"))
        take = store.list_takes(job["id"])[0]
        return SimpleNamespace(rec=rec, store=store, job=done, runs=_recorded(rec, "tasks-run"), side=sidecar_of(take),
                               job_id=job["id"])
    finally:
        await engine.shutdown()
        await library.stop()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_with_rosvot_the_vocal_is_separated_read_in_json_and_the_score_sent_to_yue2_carries_its_notes(
        tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch, **{VOCAL_NOTES: ROSVOT})
    [start] = starts(got.rec)
    assert {ac.SHEETSAGE2_MODEL_ID, ac.MEL_BAND_ROFORMER_MODEL_ID, ac.ROSVOT_MODEL_ID, "yue2-stock"} <= {
        m["id"] for m in start["config"]["models"]}
    assert [r["model"] for r in got.runs] == [ac.SHEETSAGE2_MODEL_ID, ac.MEL_BAND_ROFORMER_MODEL_ID, ac.ROSVOT_MODEL_ID,
                                              "yue2-stock"]
    sheet, _separation, notes, song = got.runs
    assert sheet["_input_wav"] == {"rate": 48000, "channels": 1}
    assert notes["request"]["options"] == {"output_format": "json"} and notes["_input_wav"] == {"rate": 24000, "channels": 1}
    sent = song["request"]["options"]["abc"]
    assert '"C"C4z4E8-|"G"E4z12|' in sent and "% chorus" in sent and "c4d4e4f4|" in sent     # notes, sections, Ins voice
    names = [p["name"] for p in got.job["payloads"]]
    assert "transcribe.result.json" in names and "rosvot.notes.json" in names
    stored = json.loads(got.store.read_payload(got.job_id, "transcribe.result.json"))["abc"]
    assert stored == SHEETSAGE2_ABC                          # SheetSage2's own score is kept as it came
    record = got.side["song"]
    assert record[VOCAL_NOTES] == ROSVOT and record["vocal_notes_from"]["model"] == "ROSVOT"
    assert record["vocal_notes_from"]["notes_written"] == 2 and record["vocal_notes_from"]["unit"] == "1/16"
    assert record["score_sent_sha256"] != record["score_abc_sha256"]
    assert "rosvot.notes.json" in got.side["payloads"]


@pytest.mark.asyncio
async def test_the_default_word_sends_the_same_requests_as_before_and_runs_no_separation_or_rosvot(tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch)                      # `vocal_notes` left out: today's path
    assert [r["model"] for r in got.runs] == [ac.SHEETSAGE2_MODEL_ID, "yue2-stock"]
    sheet, song = got.runs
    assert sheet["request"].get("options") is None and sheet["_input_wav"] == {"rate": 48000, "channels": 1}
    options = song["request"]["options"]
    assert options["abc"] == SHEETSAGE2_ABC and (options["semantic_min_tokens"], options["semantic_max_tokens"]) == (150, 175)
    assert got.side["song"][VOCAL_NOTES] == js.VOCAL_NOTES_SHEETSAGE2 and "vocal_notes_from" not in got.side["song"]
    assert "rosvot.notes.json" not in [p["name"] for p in got.job["payloads"]]


@pytest.mark.asyncio
async def test_the_word_sheetsage2_written_out_is_the_default_path_too(tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch, **{VOCAL_NOTES: js.VOCAL_NOTES_SHEETSAGE2})
    assert [r["model"] for r in got.runs] == [ac.SHEETSAGE2_MODEL_ID, "yue2-stock"]


# -- the package ----------------------------------------------------------------------------------------------------


class TestThePackage:
    FILE = "ROSVOT-GGUF/rosvot-f32.gguf"
    SIZE = 456486848
    KEY = "audiocpp-rosvot-models"

    def test_it_is_pinned_at_the_commit_the_hugging_face_api_gave(self):
        [(precision, f)] = mmf.AUDIOCPP_ROSVOT_MODELS.PRECISIONS.items()
        assert precision == "f32" and f.role == "f32"
        assert f.repo == "audio-cpp/SoulX-Singer-GGUF" and f.revision == "ded36295f789661e590e4bf6ad49a25470cf830d"
        assert f.name == f.target == self.FILE == ac.ROSVOT_PACKAGE.as_posix() and f.size == self.SIZE
        assert f.sha256 == "2b034b15126b21bd3f8ba7008f35aca51500f0443e5c36bdc85eba957c02ee38"
        assert mmf.for_package("rosvot") is mmf.AUDIOCPP_ROSVOT_MODELS is mds._OTHER_DOWNLOADS[self.KEY]
        assert mmf.SETS["rosvot"] is mmf.AUDIOCPP_ROSVOT_MODELS
        assert ac.package_licence("rosvot") == "apache-2.0+mit" == mmf.AUDIOCPP_ROSVOT_MODELS.LICENCE["key"]

    def test_it_has_one_precision_and_so_no_setting(self):
        assert not hasattr(ac.AudioCppConfig, "rosvot_precision")
        assert mmf.AUDIOCPP_ROSVOT_MODELS.display_name_of() == "ROSVOT for audio.cpp"
        assert mmf.AUDIOCPP_ROSVOT_MODELS.display_name_of({"precision": "q8_0"}) == "ROSVOT for audio.cpp"
        settings = SimpleNamespace(get=lambda s, k, f=None: "q8_0" if k.endswith("_precision") else f, dpc_home_dir="x")
        assert mmf.AUDIOCPP_ROSVOT_MODELS.download_config(settings)["precision"] == "f32"

    def test_the_row_registration_and_problem(self, tmp_path):
        home, engine = _engine(tmp_path)
        row = _row(engine, "rosvot")
        assert row["name"] == "ROSVOT" and row["setting"] is None and row["precision"] == "f32"
        assert row["download_name"] == self.KEY and row["present"] is False
        reg = engine.rosvot_registration()
        assert (reg.id, reg.family, reg.task) == ("rosvot", "rosvot", "midi")
        assert reg.path == ac.default_models_dir(home) / self.FILE
        assert "no ROSVOT package (F32)" in engine.rosvot_problem()
        assert "rosvot" not in {m.id for m in engine._models_for_start()}
        _put(home, self.FILE, self.SIZE)
        assert engine.rosvot_problem() is None and _row(engine, "rosvot")["present"] is True
        assert "rosvot" in {m.id for m in engine._models_for_start()}
        _put(home, self.FILE, self.SIZE - 1)          # a neighbouring size is not complete
        assert _row(engine, "rosvot")["present"] is False


# -- review fixes (2026-12-20) -----------------------------------------------------------------------------------


def _stored(**extra):
    """The params of a stored YuE2 cover, as the store keeps them (the normalized record)."""
    return js.normalize_params_song(js.COVER, _cover_params(**extra), track_id="t")


def test_a_cover_stored_before_the_param_still_loads_and_the_two_words_written_out_do_too():
    # (the neighbours: the word written out, either one, is a normalized record as it stands)
    old = {k: v for k, v in _stored().items() if k != VOCAL_NOTES}
    assert js.check_params_song(js.COVER, old) is None
    for word in (js.VOCAL_NOTES_SHEETSAGE2, ROSVOT):
        assert js.check_params_song(js.COVER, _stored(**{VOCAL_NOTES: word})) is None
    # a stored record with a bad word is still refused, and a record without it that differs elsewhere too
    assert js.check_params_song(js.COVER, {**old, VOCAL_NOTES: "both"})
    assert js.check_params_song(js.COVER, {k: v for k, v in old.items() if k != "cot"})


@pytest.mark.parametrize("separator,rosvot", [(True, True), (True, False), (False, True), (False, False)])
def test_a_stock_cover_with_rosvot_always_routes_to_audio_cpp_so_a_missing_package_is_refused_not_sung_without_it(
        tmp_path, monkeypatch, separator, rosvot):
    _home, engine = _with_packages(tmp_path, monkeypatch, separator, rosvot)
    assert yue2_on_audiocpp(js.COVER, ROSVOT_COVER, engine) is True
    # the neighbour: the default word is routed by SheetSage2 and the YuE2 package alone, as before
    assert yue2_on_audiocpp(js.COVER, {"engine": "yue2", "backbone": STOCK, VOCAL_NOTES: "sheetsage2"}, engine) is True


def test_an_audio_cpp_backbone_with_rosvot_routes_to_audio_cpp_whatever_the_packages(tmp_path, monkeypatch):
    for separator, rosvot in ((True, True), (True, False), (False, True), (False, False)):
        _home, engine = _with_packages(tmp_path / f"{int(separator)}{int(rosvot)}", monkeypatch, separator, rosvot)
        for backbone in sorted(js.YUE2_AUDIOCPP_BACKBONES):
            assert yue2_on_audiocpp(js.COVER, {"engine": "yue2", "backbone": backbone, VOCAL_NOTES: ROSVOT}, engine) is True


@pytest.mark.asyncio
async def test_a_stock_cover_whose_rosvot_package_went_missing_is_refused_naming_it_and_yue2_cpp_never_sings_it(
        tmp_path, monkeypatch):
    def lose_rosvot(home, _engine):
        (ac.default_models_dir(home) / ac.ROSVOT_PACKAGE).unlink()
    got = await _run(tmp_path, monkeypatch, _before_run=lose_rosvot, _state=js.UNSUPPORTED, **{VOCAL_NOTES: ROSVOT})
    assert "ROSVOT" in got.job["state_reason"] and got.runs == []


@pytest.mark.parametrize("total,tail_glued", [
    (150.005, True), (150.45, True), (150.5, False), (150.55, False), (300.002, True), (300.5, False)])
def test_a_tail_under_the_minimum_is_glued_to_the_chunk_before_it_so_no_request_is_one_the_server_refuses(
        total, tail_glued):
    chunks = rs.plan_chunks(_quiet(total), HOP, total)        # no pause anywhere: every cut is at the budget
    assert chunks[-1][1] == total and all(a < b for a, b in chunks)
    assert all(chunks[i][1] == chunks[i + 1][0] for i in range(len(chunks) - 1))
    # audio.cpp (src/models/rosvot/runtime.cpp) refuses 192 samples or fewer at 24 kHz, and over 160 s
    assert all(b - a > 192 / 24000 for a, b in chunks) and all(b - a <= 160.0 for a, b in chunks)
    assert min(b - a for a, b in chunks) >= rs.MIN_CHUNK_S
    assert len(chunks) == (total // 150 if tail_glued else total // 150 + 1)


@pytest.mark.asyncio
async def test_the_notes_payload_records_rosvots_own_sha256_beside_the_separators(tmp_path):
    stem = _stem(tmp_path / "vocals.wav", 100.0)
    runner, engine = _FakeRunner(stem, 100.0), _FakeEngine(tmp_path)
    doc = json.loads(await similar._rosvot_on_audiocpp(runner, "job_1", engine, tmp_path / "source.wav", 100.0))
    assert doc["separator"] == {"name": "Mel", "sha256": "ab"}
    assert doc["rosvot"] == {"name": "ROSVOT", "sha256": "sha256:" + "cd" * 32}
    # the record the take keeps carries both
    _score, record = similar._score_with_rosvot(SHEETSAGE2_ABC, json.dumps(doc).encode())
    assert record["rosvot"]["sha256"] == doc["rosvot"]["sha256"] and record["separator"]["sha256"] == "ab"
    # a payload stored before this field was written still reads, with no ROSVOT hash
    old = {k: v for k, v in doc.items() if k != "rosvot"}
    assert similar._score_with_rosvot(SHEETSAGE2_ABC, json.dumps(old).encode())[1]["rosvot"] is None


@pytest.mark.asyncio
async def test_the_separation_runs_at_the_precision_pinned_at_registration(tmp_path):
    stem = _stem(tmp_path / "vocals.wav", 100.0)
    runner, engine = _FakeRunner(stem, 100.0), _FakeEngine(tmp_path)
    await similar._rosvot_on_audiocpp(runner, "job_1", engine, tmp_path / "source.wav", 100.0, "the pinned one")
    assert runner.separated_at == "the pinned one"
    await similar._rosvot_on_audiocpp(runner, "job_1", engine, tmp_path / "source.wav", 100.0)     # none: read now
    assert runner.separated_at is None


# -- keys, chords and fields inside the Vocal voice -------------------------------------------------------------------


def _vocal(body, key="C", extra=()):
    """A one-voice-pair score whose Vocal voice is `body` (a list of lines), 4/4, 1/16, 120 BPM: a bar is 2 s."""
    return "\n".join(["X:1", "T:", "M:4/4", "L:1/16", "Q:1/4=120", "V: Vocal", "V: Ins", f"K:{key}", "V: Vocal",
                      *body, "V: Ins", "Z|", *extra, ""])


def test_a_key_line_inside_the_vocal_voice_changes_how_the_notes_after_it_are_spelled():
    score = _vocal(["C16|", "K:G", "C16|"])
    out, _ = rs.replace_vocal(score, [(66, 0.0, 1.0), (66, 2.0, 3.0)])
    assert _lines(out)[_lines(out).index("K:G") - 1] == "^F8z8|"          # F sharp in C, a black key
    assert _vocal_lines(out) == ["^F8z8|", "F8z8|"]                         # and in G, plain F is the sharp
    assert "K:G" in _lines(out)
    # the neighbour: no key line, and the second bar is spelled like the first
    plain, _ = rs.replace_vocal(_vocal(["C16|", "C16|"]), [(66, 0.0, 1.0), (66, 2.0, 3.0)])
    assert _vocal_lines(plain) == ["^F8z8|", "^F8z8|"]


def test_an_inline_key_field_is_kept_where_it_stands_and_changes_the_spelling_from_there():
    score = _vocal(["C16|[K:G]C16|"])
    out, _ = rs.replace_vocal(score, [(66, 0.0, 1.0), (66, 2.0, 3.0)])
    assert _vocal_lines(out) == ["^F8z8|[K:G]F8z8|"]
    mid = _vocal(["C8[K:G]C8|"])
    out, _ = rs.replace_vocal(mid, [(66, 0.0, 2.0)])
    assert _vocal_lines(out) == ["^F8-[K:G]^F8|"]       # cut at the field, the note tied; the bar's earlier sharp still holds
    assert cs._bars_in(_vocal_lines(out)[0]) == 1


def test_a_key_field_between_the_last_bar_of_a_line_and_the_next_line_applies_to_the_next_line():
    out, _ = rs.replace_vocal(_vocal(["C16|[K:G]|", "C16|"]), [(66, 2.0, 3.0)])
    assert _vocal_lines(out) == ["z16|[K:G]|", "F8z8|"]
    # the same field on a line of its own, and a neighbour without one
    alone, _ = rs.replace_vocal(_vocal(["C16|", "[K:G]", "C16|"]), [(66, 2.0, 3.0)])
    assert _vocal_lines(alone)[-1] == "F8z8|" and "[K:G]" in _lines(alone)
    plain, _ = rs.replace_vocal(_vocal(["C16|", "C16|"]), [(66, 2.0, 3.0)])
    assert _vocal_lines(plain)[-1] == "^F8z8|"


def test_every_chord_of_a_bar_is_kept_at_its_beat_and_a_note_across_a_chord_change_is_tied():
    out, _ = rs.replace_vocal(_vocal(['"C"C8"G"C8|"F"C4"G"C4"Am"C8|']), [(60, 2.0, 4.0)])
    assert _vocal_lines(out) == ['"C"z8"G"z8|"F"C4-"G"C4-"Am"C8|']
    out, _ = rs.replace_vocal(_vocal(['"C"C8"G"C8|']), [(60, 0.0, 2.0)])
    assert _vocal_lines(out) == ['"C"C8-"G"C8|']
    # the neighbour: one chord a bar is as before
    out, _ = rs.replace_vocal(_vocal(['"C"C16|"G"C16|']), [(60, 0.0, 1.0)])
    assert _vocal_lines(out) == ['"C"C8z8|"G"z16|']


def test_a_chord_after_a_note_with_a_length_is_placed_by_the_notes_lengths():
    out, _ = rs.replace_vocal(_vocal(['"C"C2D/2E/2F4"G"G8|']), [(60, 0.0, 2.0)])      # 2 + 0.5 + 0.5 + 4 = 7 slots: G at 7
    assert _vocal_lines(out) == ['"C"C7-"G"C9|']
    # a bar this cannot measure (a tuplet) still keeps both chords, spread over the bar
    out, _ = rs.replace_vocal(_vocal(['"C"(3CDE F4"G"G8|']), [(60, 0.0, 2.0)])
    [line] = _vocal_lines(out)
    assert line.count('"') == 4 and cs._bars_in(line) == 1


def test_the_signature_reads_a_mode_word_and_a_bare_m_but_not_a_word_that_starts_with_m():
    assert rs._signature("Cm") == -3 and rs._signature("A min") == 0 and rs._signature("G mixolydian") == 0
    assert rs._signature("C middle=d") == 0 and rs._signature("D major middle=d") == 2
    assert rs._signature("Am") == 0 and rs._signature("F# m") == 3


def test_the_first_result_artifact_is_the_one_read_and_a_rest_is_not_a_note_heard():
    first = {"id": "result", "payload": _b64({"notes": [{"pitch": 60, "start": 0.0, "end": 1.0}]})}
    second = {"id": "result", "payload": _b64({"notes": [{"pitch": 72, "start": 0.0, "end": 1.0}]})}
    assert rs.notes_of({"artifacts": [first, second]}) == [(60, 0.0, 1.0)]
    assert rs.notes_of({"artifacts": [second, first]}) == [(72, 0.0, 1.0)]
    _out, report = rs.replace_vocal(_score("4/4", "1/16", 120), [(60, 0.0, 0.5), (0, 0.5, 1.0), (62, 1.0, 1.5)])
    assert report["notes_heard"] == 2 and report["notes_written"] == 2


def test_a_rosvot_cover_on_a_backbone_nothing_here_sings_is_refused_on_the_backbone(tmp_path, monkeypatch):
    # the neighbour of the field above: the backbone itself is what is missing, so the field stays "backbone"
    _home, engine = _with_packages(tmp_path, monkeypatch, False, False)
    caps = _caps_with(engine, "with transcriber")
    cover = {"engine": "yue2", "backbone": "rs-ftw-4.6b-v2", VOCAL_NOTES: ROSVOT}
    assert caps.unsupported_reason(js.COVER, {"engine": "yue2", "backbone": "rs-ftw-4.6b-v2"})
    with pytest.raises(js.ParamsError) as err:
        caps.check_params(js.COVER, cover)
    assert err.value.field == "backbone"


class _FakeEngineWithRests(_FakeEngine):
    async def run_task(self, model_id, request, *, source=None, rate=None, channels=1, timeout_s=None):
        await super().run_task(model_id, request, source=source, rate=rate, channels=channels, timeout_s=timeout_s)
        return {"text": json.dumps({"notes": [{"pitch": 60, "start": 1.0, "end": 2.0, "word_index": 1},
                                              {"pitch": 0, "start": 2.0, "end": 3.0, "word_index": 0},
                                              {"pitch": 62, "start": 3.0, "end": 4.0, "word_index": 2}]})}


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_class,counted", [(_FakeEngineWithRests, 2), (_FakeEngine, 1)],
                         ids=["a rest in the answer", "no rest"])
async def test_a_chunks_note_count_leaves_out_the_rests_as_notes_heard_does(tmp_path, engine_class, counted):
    # Anti, team chat 919: the chunk counted pitch-0 rests, the report's notes_heard did not
    stem = _stem(tmp_path / "vocals.wav", 100.0)
    runner, engine = _FakeRunner(stem, 100.0), engine_class(tmp_path)
    doc = json.loads(await similar._rosvot_on_audiocpp(runner, "job_1", engine, tmp_path / "source.wav", 100.0))
    assert [c["notes"] for c in doc["chunks"]] == [counted]
