"""Same style on yue2.cpp sings the job's lyrics (Mike's call, DPC Project team chat 410, 2026-12-17; backlog
A-YUE2-SAME-STYLE-TAKE-SINGS-ITS-RUSSIAN-LYRICS-IN-NO-RECOGNISABLE-LANGUAGE): every request carries `cfg_scale` 2.0;
with `section_words_first` (on by default) Whisper's words of the section go first in the lyrics sent; each take is
heard after its section and cut where the lyrics' first line begins, else at the section's length; the share of the
lyrics' words heard is the take's QC `lyrics_heard` and the job's takes are ranked by it (`music/similar.py`,
`music/qc.py`). Whisper and the engine are fakes: `_fake_yue2_server.py` renders the section then 1.5 s of new music.
"""

import json
from pathlib import Path

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import qc as qc_
from dpc_client_core.music import similar
from dpc_client_core.music.runner import variant_seed

from tests.test_same_style_runs_on_yue2_by_default_opening_on_a_section_of_the_source_and_cutting_it_off import (
    DONE, LONG, TRACK, _propose, _rig, _sidecar, _write_source, norm)

LYRICS = ["[verse]", "Белый снег ложится тихо", "на ладони и на крыши", "", "[chorus]", "Ёлки спят до самой весны"]
SECTION = {"start_s": 2, "end_s": 12}                       # 10 s: one Whisper window


def _words(*pairs, end_pad=0.15):
    return [{"word": w, "start": t, "end": t + end_pad} for w, t in pairs]


# -- the door --------------------------------------------------------------------------------------


def test_the_switch_is_on_by_default_takes_true_or_false_as_a_value_or_a_word_and_is_a_yue2_param():
    p = norm({"caption": "x", "lyrics_mode": "new", "lyrics": LYRICS})
    assert p["section_words_first"] is True
    assert js.check_params_song("generate_similar", p) is None
    for given, want in ((False, False), ("false", False), (" FALSE ", False), ("true", True), (True, True)):
        q = norm({"caption": "x", "section_words_first": given})
        assert q["section_words_first"] is want, given
        assert js.check_params_song("generate_similar", q) is None
    for bad in ("no", 0, 1, [], "yes please"):
        with pytest.raises(js.ParamsError) as err:
            norm({"caption": "x", "section_words_first": bad})
        assert err.value.field == "section_words_first"
    with pytest.raises(js.ParamsError) as err:
        norm({"caption": "x", "engine": "acestep", "section_words_first": True})
    assert err.value.field == "section_words_first"
    assert "section_words_first" not in norm({"caption": "x", "engine": "acestep"})


def test_a_record_written_before_the_switch_still_reads_and_runs_with_it_off():
    p = norm({"caption": "x"})
    old = {k: v for k, v in p.items() if k != "section_words_first"}
    assert js.check_params_song("generate_similar", old) is None
    assert similar.section_words_first_of(old) is False
    assert similar.section_words_first_of(p) is True
    assert js.check_params_song("generate_similar", dict(p, section_words_first="false")) is not None  # not normalized


# -- the request -----------------------------------------------------------------------------------


def test_the_same_style_request_carries_guidance_two_and_the_lyrics_it_is_given():
    from dpc_client_core.music.runner import build_yue2_audiocpp_body
    p = norm({"caption": "dombra", "lyrics_mode": "new", "lyrics": LYRICS, "source_section": SECTION})
    body = json.loads(build_yue2_audiocpp_body(
        {**p, "style": "dombra", "lyrics": "\n".join(LYRICS), "backbone": js.YUE2_STOCK}, 7,
        prefix=[1, 2, 3], guidance_scale=2.0))
    assert body["request"]["guidance_scale"] == 2.0 and body["request"]["options"]["cot"] == "off"
    assert body["request"]["lyrics"] == "\n".join(LYRICS)
    first = similar.words_first_lyrics(["Я помню старый мост"], "\n".join(LYRICS))
    body = json.loads(build_yue2_audiocpp_body(
        {**p, "style": "dombra", "lyrics": first, "backbone": js.YUE2_STOCK}, 7,
        prefix=[1, 2, 3], guidance_scale=2.0))
    assert body["request"]["lyrics"].startswith("[verse]\nЯ помню старый мост\n\n[verse]\nБелый снег")
    lyr = js.normalize_params_song("generate_from_lyrics", {"caption": "x", "lyrics_mode": "reuse", "lyrics": LYRICS,
                                                            "engine": "yue2"}, track_id=TRACK, source=LONG)
    assert "guidance_scale" not in json.loads(build_yue2_audiocpp_body(
        {**lyr, "style": "x", "lyrics": "\n".join(LYRICS), "backbone": js.YUE2_STOCK}, 7))["request"]


def test_the_section_is_heard_in_windows_of_at_most_twelve_seconds():
    assert similar.section_windows(30.0) == [(0.0, 10.0), (10.0, 20.0), (20.0, 30.0)]
    assert similar.section_windows(10.0) == [(0.0, 10.0)]
    assert similar.section_windows(24.0) == [(0.0, 12.0), (12.0, 24.0)]
    assert similar.section_windows(60.0)[-1] == (48.0, 60.0) and len(similar.section_windows(60.0)) == 5


def test_the_section_lines_drop_subtitle_credits_and_brackets_and_a_window_of_credits_gives_none():
    heard = [
        {"text": "Я помню старый мост", "segments": [{"start": 0.0, "end": 4.0, "text": "Я помню старый мост"},
                                                      {"start": 5.0, "end": 9.0,
                                                       "text": "Редактор субтитров А.Петрова"}]},
        {"text": "[Музыка] и реку подо льдом", "segments": [{"start": 0.5, "end": 3.0,
                                                             "text": "[и реку] подо льдом"}]},
        {"text": "Субтитры создавал DimaTorzok", "segments": [{"start": 0.0, "end": 2.0,
                                                               "text": "Субтитры создавал DimaTorzok"}]},
        RuntimeError("the window failed"),
    ]
    lines, dropped = similar.section_lines(heard)
    assert lines == ["Я помню старый мост", "и реку подо льдом"]
    assert dropped == 2
    assert similar.section_lines([{"text": "", "segments": []}]) == ([], 0)


# -- the cut at our first line ---------------------------------------------------------------------


def _heard(*pairs):
    words, _dropped = similar.heard_words({"words": _words(*pairs)})
    return words


def test_the_cut_lands_just_before_our_first_line_and_falls_back_to_the_section_when_it_is_not_heard():
    opening = similar.opening_words(LYRICS)
    assert opening == ["белый", "снег", "ложится", "тихо"]
    words = _heard(("Мост", 0.2), ("над", 0.6), ("рекой", 1.0), ("Белый", 6.0), ("снег,", 6.4), ("ложится", 6.8))
    cut = similar.measured_cut(30.0, 200.0, words, opening)
    assert cut["fell_back"] is False and cut["cut_s"] == 35.7 and cut["first_line_at_s"] == 36.0
    assert cut["from_s"] == 5.7 and cut["cut"] is True and cut["fade_in_ms"] == similar.PROMPT_CUT_FADE_MS
    none = similar.measured_cut(30.0, 200.0, _heard(("снег", 3.0), ("белый", 3.4)), opening)   # the pair reversed
    assert none["fell_back"] is True and none["cut_s"] == 30.0 and none["from_s"] == 0.0
    assert "not heard" in none["at"]
    empty = similar.measured_cut(30.0, 200.0, [], opening)
    assert empty["fell_back"] is True and empty["cut_s"] == 30.0


def test_a_misheard_first_word_is_stepped_back_to_and_a_first_word_far_before_the_next_is_held_to_two_seconds():
    opening = similar.opening_words(LYRICS)
    # "белый" misheard as "белой": the pair found is "снег ложится", one word into the line
    words = _heard(("белой", 4.0), ("снег", 4.4), ("ложится", 4.9))
    cut = similar.measured_cut(10.0, 100.0, words, opening)
    assert cut["cut_s"] == 13.7 and cut["heard"]["stepped_back_words"] == 1
    # Whisper put the first word at its chunk's start, 9 s before the next one: placed 2 s before that word
    far = _heard(("Белый", 0.0), ("снег", 9.0), ("ложится", 9.4))
    cut = similar.measured_cut(10.0, 100.0, far, opening)
    assert cut["cut_s"] == round(10.0 + 7.0 - 0.3, 3) and cut["heard"]["first_word_heard_at_s"] == 0.0
    # exactly 2 s apart is not moved
    near = _heard(("Белый", 1.0), ("снег", 3.0))
    assert similar.measured_cut(10.0, 100.0, near, opening)["cut_s"] == 10.7


def test_a_first_line_of_one_word_is_found_with_the_next_lines_words():
    lyrics = ["[verse]", "Тишина.", "Белый снег ложится тихо"]
    opening = similar.opening_words(lyrics)
    assert opening == ["тишина", "белый", "снег", "ложится", "тихо"]     # the whole next line joins it
    cut = similar.measured_cut(30.0, 120.0, _heard(("тишина", 2.0), ("белый", 2.5)), opening)
    assert cut["fell_back"] is False and cut["cut_s"] == 31.7
    alone = similar.opening_words(["Тишина"])
    assert alone == ["тишина"]
    assert similar.measured_cut(30.0, 120.0, _heard(("тишина", 2.0)), alone)["fell_back"] is True


def test_a_cut_that_would_leave_less_than_a_second_falls_back():
    opening = similar.opening_words(LYRICS)
    cut = similar.measured_cut(10.0, 1.5, _heard(("белый", 0.9), ("снег", 1.1)), opening)
    assert cut["fell_back"] is True and cut["cut_s"] == 10.0 and "less than a second" in cut["at"]
    ok = similar.measured_cut(10.0, 1.5, _heard(("белый", 0.5), ("снег", 0.7)), opening)
    assert ok["fell_back"] is False and ok["cut_s"] == 10.2


def test_words_inside_a_dropped_subtitle_credit_are_not_heard():
    result = {"words": _words(("Белый", 0.5), ("снег", 0.9), ("Субтитры", 5.0), ("создавал", 5.4),
                              ("DimaTorzok", 5.8)),
              "segments": [{"start": 0.5, "end": 1.2, "text": "Белый снег"},
                           {"start": 5.0, "end": 6.0, "text": "Субтитры создавал DimaTorzok"}]}
    words, dropped = similar.heard_words(result)
    assert [w["word"] for w in words] == ["белый", "снег"] and dropped == 1
    # no segments: the words make their own, and a credit among them is still dropped
    words, dropped = similar.heard_words({"words": result["words"]})
    assert [w["word"] for w in words] == ["белый", "снег"] and dropped == 1


# -- the words heard and the ranking ---------------------------------------------------------------


def test_the_share_counts_the_lyrics_distinct_words_heard_after_the_cut_whatever_their_case_or_yo():
    lyric = similar.lyric_words(LYRICS)
    assert len(lyric) == 13 and "елки" in lyric and "на" in lyric       # "на" twice, counted once
    words = _heard(("Снег", 0.1), ("белый", 2.0), ("снег", 2.3), ("ЕЛКИ", 3.0), ("спят", 3.2), ("мост", 4.0))
    entry = similar.lyrics_heard_entry(words, lyric, from_s=1.7, transcription={"provider": "local_whisper"})
    assert entry["status"] == "measured" and (entry["heard"], entry["total"]) == (4, 13)
    assert entry["value"] == round(4 / 13, 4) and entry["advisory"] is True
    before = similar.lyrics_heard_entry(words, lyric, from_s=0.0)
    assert before["heard"] == 4                                          # "снег" before the cut was heard after too
    only_before = similar.lyrics_heard_entry(_heard(("белый", 0.5)), lyric, from_s=1.0)
    assert only_before["heard"] == 0 and only_before["value"] == 0.0


def _take(tid, variant, heard=None, overall=None):
    qc = {"judge": {"status": js.JUDGE_DONE if overall is not None else js.JUDGE_ABSENT},
          "scores": {"overall": overall} if overall is not None else None}
    if heard is not None:
        qc["lyrics_heard"] = heard
    return {"id": tid, "variant": variant, "qc": qc}


def test_takes_are_ranked_by_the_words_heard_best_first_ties_in_variant_order_and_unheard_ones_last():
    m = lambda v: {"status": "measured", "value": v, "heard": 1, "total": 2}          # noqa: E731
    takes = [_take("t1", 1, m(0.5)), _take("t2", 2, m(0.98)), _take("t3", 3, similar.lyrics_heard_not_measured("x")),
             _take("t4", 4, m(0.5)), _take("t5", 5)]
    state = qc_.ranking_state_for(takes, None, False)
    assert state["status"] == "on" and state["by"] == "lyrics_heard"
    assert qc_.rank_takes(takes, state) == ["t2", "t1", "t4", "t3", "t5"]
    # whatever the judge says
    judged = [_take("a", 1, m(0.2), overall=9), _take("b", 2, m(0.9), overall=3)]
    assert qc_.rank_takes(judged, qc_.ranking_state_for(judged, "music_flamingo", True)) == ["b", "a"]
    # no take heard: the judge's ranking state as before
    plain = [_take("a", 1), _take("b", 2)]
    assert qc_.ranking_state_for(plain, None, False)["status"] == "off"
    assert qc_.ranking_state_for(plain, "music_flamingo", True)["status"] == "on"


def test_the_qc_record_keeps_the_words_heard_when_it_is_assembled_again_and_refuses_a_share_past_one():
    job = {"id": "job_x", "type": "generate_similar", "params": {"lyrics": LYRICS}}
    take = {"id": "tak_0123456789abcdef", "variant": 1, "qa": None, "qa_report": None}
    entry = {"status": "measured", "value": 0.75, "heard": 9, "total": 12, "advisory": True, "reason": "r"}
    rec = qc_.assemble(take, job, lyrics_heard=entry)
    assert rec["lyrics_heard"] == entry
    again = qc_.assemble({**take, "qc": rec}, job)
    assert again["lyrics_heard"] == entry
    assert "lyrics_heard" not in qc_.assemble(take, job)
    with pytest.raises(Exception):
        js.check_qc(dict(rec, lyrics_heard=dict(entry, value=1.2)))
    with pytest.raises(Exception):
        js.check_qc(dict(rec, lyrics_heard=dict(entry, extra=1)))


# -- the runs --------------------------------------------------------------------------------------------


class _Whisper:
    """The runner's Whisper hook: scripted answers by file name (`section.w<n>`, `take.v<n>`), and what it was
    asked."""

    def __init__(self, section=None, takes=None):
        self.section = section if section is not None else {}
        self.takes = takes if takes is not None else {}
        self.calls = []

    async def __call__(self, path, language=None):
        name = Path(path).name
        assert Path(path).is_file() and Path(path).stat().st_size > 44
        self.calls.append((name, language))
        if name.startswith("section.w"):
            text = self.section.get(int(name.split(".")[1][1:]), "")
            return {"text": text, "segments": [{"start": 0.5, "end": 4.0, "text": text}] if text else [],
                    "provider": "local_whisper", "model": "whisper-fake"}
        words = self.takes.get(int(name.split(".")[1][1:]), [])
        return {"text": " ".join(w["word"] for w in words), "words": words, "provider": "local_whisper",
                "model": "whisper-fake"}


async def _run(tmp_path, monkeypatch, params, whisper, needs_card=False):
    rig, record = await _rig(tmp_path, monkeypatch)
    rig.runner._transcribe = whisper
    rig.runner._transcribe_needs_card = (lambda: needs_card)
    async with rig:
        path = _write_source(tmp_path / "music" / "Two Strings.wav")
        entry = await rig.library.register_generated(str(path), job_id="job_" + "1" * 16, lineage={"variant": 1})
        job = _propose(rig, entry, params)
        done = await rig.wait_for(job["id"], DONE)
        takes = sorted(rig.store.list_takes(job["id"]), key=lambda t: t["variant"])
        bodies = [json.loads(rig.store.read_payload(job["id"], f"run.v{i + 1}.request.json"))
                  for i in range(params["variants"])]
        names = [p["name"] for p in done["payloads"]]
        words = (json.loads(rig.store.read_payload(job["id"], similar.SECTION_WORDS_PAYLOAD))
                 if similar.SECTION_WORDS_PAYLOAD in names else None)
        gone = list((rig.runner.generated_root / job["id"]).glob("*.heard.wav.part"))
        return done, takes, bodies, words, gone, rig


BASE = {"caption": "dombra ballad", "lyrics_mode": "new", "lyrics": LYRICS, "variants": 2, "seed": 5,
        "duration_s": 30, "source_section": SECTION}


@pytest.mark.asyncio
async def test_with_the_switch_on_the_lyrics_start_with_the_sections_words_and_each_take_is_cut_at_our_first_line(
        tmp_path, monkeypatch):
    whisper = _Whisper(section={1: "Я помню старый мост"},
                       takes={1: _words(("белый", 0.5), ("снег", 0.7), ("ложится", 0.9), ("тихо", 1.1)),
                              2: _words(("мост", 0.2), ("над", 0.5))})
    done, takes, bodies, words, gone, _rig_ = await _run(tmp_path, monkeypatch, dict(BASE), whisper)
    assert done["state"] == js.REVIEW, done.get("state_reason")
    assert [c[0] for c in whisper.calls] == ["section.w1.heard.wav.part", "take.v1.heard.wav.part",
                                             "take.v2.heard.wav.part"]
    assert whisper.calls[0][1] is None and whisper.calls[1][1] == "ru"    # the takes are heard in the lyrics' language
    assert words["status"] == "done" and words["lines"] == ["Я помню старый мост"] and words["windows_s"] == [[2.0, 12.0]]
    for i, body in enumerate(bodies):
        req = body["request"]
        assert req["guidance_scale"] == 2.0 and req["seed"] == variant_seed(5, i)
        assert req["lyrics"] == "[verse]\nЯ помню старый мост\n\n" + "\n".join(LYRICS)
    assert not gone                                                         # what Whisper heard is removed
    v1, v2 = takes
    assert v1["file"]["duration_s"] == pytest.approx(29.8, abs=0.05)
    assert v2["file"]["duration_s"] == pytest.approx(30.0, abs=0.05)
    cut1, cut2 = _sidecar(v1)["song"]["prompt_cut"], _sidecar(v2)["song"]["prompt_cut"]
    assert cut1["fell_back"] is False and cut1["cut_s"] == 10.2 and cut1["first_line_at_s"] == 10.5
    assert cut2["fell_back"] is True and cut2["cut_s"] == 10.0
    song = _sidecar(v1)["song"]
    assert song["section_words"]["status"] == "done" and song["section_words"]["lines"] == 1
    assert song["cfg_scale"] == 2.0 and similar.SECTION_WORDS_PAYLOAD in _sidecar(v1)["payloads"]
    assert _sidecar(v1)["lyrics"] == bodies[0]["request"]["lyrics"]
    assert any("first 10.2 s" in n for n in _sidecar(v1)["record_notes"])
    h1, h2 = v1["qc"]["lyrics_heard"], v2["qc"]["lyrics_heard"]
    assert (h1["heard"], h1["total"]) == (4, 13) and (h2["heard"], h2["total"]) == (0, 13)
    assert qc_.rank_takes(takes, qc_.ranking_state_for(takes, None, False)) == [v1["id"], v2["id"]]


@pytest.mark.asyncio
async def test_with_the_switch_off_the_lyrics_go_as_they_are_and_the_takes_are_still_cut_and_ranked(
        tmp_path, monkeypatch):
    whisper = _Whisper(takes={1: _words(("мост", 0.2)),
                              2: _words(("белый", 0.4), ("снег", 0.6), ("ёлки", 1.0), ("спят", 1.2))})
    params = dict(BASE, section_words_first="false")
    done, takes, bodies, words, _gone, _r = await _run(tmp_path, monkeypatch, params, whisper)
    assert done["state"] == js.REVIEW, done.get("state_reason")
    assert done["params"]["section_words_first"] is False
    assert all(b["request"]["lyrics"] == "\n".join(LYRICS) and b["request"]["guidance_scale"] == 2.0 for b in bodies)
    assert words is None and [c[0] for c in whisper.calls] == ["take.v1.heard.wav.part", "take.v2.heard.wav.part"]
    assert _sidecar(takes[0])["song"]["section_words"]["status"] == "off"
    v1, v2 = takes
    assert v2["qc"]["lyrics_heard"]["heard"] == 4
    assert qc_.rank_takes(takes, qc_.ranking_state_for(takes, None, False)) == [v2["id"], v1["id"]]


@pytest.mark.asyncio
async def test_a_section_with_no_words_heard_sends_todays_lyrics_and_says_so(tmp_path, monkeypatch):
    whisper = _Whisper(section={1: "Продолжение следует..."})
    done, takes, bodies, words, _gone, _r = await _run(tmp_path, monkeypatch, dict(BASE, variants=1), whisper)
    assert done["state"] == js.REVIEW, done.get("state_reason")
    assert words["status"] == "done" and words["lines"] == []
    assert bodies[0]["request"]["lyrics"] == "\n".join(LYRICS)
    said = _sidecar(takes[0])["song"]["section_words"]
    assert said["status"] == "none_heard" and "sent as they are" in said["reason"]
    assert takes[0]["qc"]["lyrics_heard"]["heard"] == 0


@pytest.mark.asyncio
async def test_without_whisper_the_job_runs_as_before_with_guidance_and_says_why_nothing_was_heard(
        tmp_path, monkeypatch):
    done, takes, bodies, words, _gone, _r = await _run(tmp_path, monkeypatch, dict(BASE, variants=1), None)
    assert done["state"] == js.REVIEW, done.get("state_reason")
    assert words["status"] == "skipped" and "no local Whisper" in words["reason"]
    assert bodies[0]["request"]["lyrics"] == "\n".join(LYRICS) and bodies[0]["request"]["guidance_scale"] == 2.0
    cut = _sidecar(takes[0])["song"]["prompt_cut"]
    assert cut["fell_back"] is True and cut["cut_s"] == 10.0 and "no local Whisper" in cut["at"]
    assert takes[0]["qc"]["lyrics_heard"]["status"] == "not_measured"


@pytest.mark.asyncio
async def test_whisper_on_the_card_stops_the_engine_with_the_grant_kept_and_the_engine_starts_again(
        tmp_path, monkeypatch):
    seen = []
    inner = _Whisper(section={1: "Я помню старый мост"}, takes={1: _words(("белый", 0.5), ("снег", 0.7))})

    async def whisper(path, language=None):
        from dpc_client_core.managers import card_lease
        seen.append((Path(path).name, rig_box[0].yue2.alive(), card_lease.asked_beside() is not None,
                     rig_box[0].runner.aligning_engine))
        return await inner(path, language)

    rig_box = []
    rig, _record = await _rig(tmp_path, monkeypatch)
    rig_box.append(rig)
    rig.runner._transcribe = whisper
    rig.runner._transcribe_needs_card = lambda: True
    async with rig:
        path = _write_source(tmp_path / "music" / "Two Strings.wav")
        entry = await rig.library.register_generated(str(path), job_id="job_" + "1" * 16, lineage={"variant": 1})
        job = _propose(rig, entry, dict(BASE, variants=1))
        done = await rig.wait_for(job["id"], DONE)
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert seen == [("section.w1.heard.wav.part", False, True, "audiocpp"),
                        ("take.v1.heard.wav.part", False, True, "audiocpp")]
        assert rig.runner.aligning_engine is None
        assert rig.store.list_takes(job["id"])[0]["file"]["duration_s"] == pytest.approx(29.8, abs=0.05)


@pytest.mark.asyncio
async def test_a_job_without_lyrics_hears_nothing_and_is_cut_at_the_section(tmp_path, monkeypatch):
    whisper = _Whisper()
    params = {"caption": "dombra ballad", "variants": 1, "duration_s": 30, "source_section": SECTION}
    done, takes, bodies, words, _gone, _r = await _run(tmp_path, monkeypatch, params, whisper)
    assert done["state"] == js.REVIEW, done.get("state_reason")
    assert whisper.calls == [] and words is None
    assert bodies[0]["request"]["guidance_scale"] == 2.0 and bodies[0]["request"]["lyrics"] == ""
    song = _sidecar(takes[0])["song"]
    assert song["section_words"]["status"] == "skipped" and "no lyrics" in song["prompt_cut"]["why_not_measured"]
    assert "lyrics_heard" not in (takes[0].get("qc") or {})


def test_the_sweep_takes_what_whisper_heard_after_a_crash(tmp_path):
    folder = tmp_path / "job_a"
    folder.mkdir()
    for n in ("section.w1.heard.wav.part", "take.v2.heard.wav.part", "take.vx.heard.wav.part", "notes.wav.part"):
        (folder / n).write_bytes(b"x")
    gone = similar.sweep_temp_parts(tmp_path)
    assert sorted(p.name for p in gone) == ["section.w1.heard.wav.part", "take.v2.heard.wav.part"]
