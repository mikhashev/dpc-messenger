"""A YuE2 take that stops at its `duration_s` cap is told so, and the lines it never sang are named.

The stage-1 length gate used to say "within the cap (the engine ends the song itself)" for a take
of exactly the cap. Now a take within `LENGTH_CAP_REACHED_S` of the cap passes with an advisory
(`cap_reached`), never a failure; `qa_summary` carries it in words and, with the take's timed
lyrics, names the first line the alignment squeezed into the last second (`lyrics_align.trailing_unsung_lines`).
"""

from __future__ import annotations

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import qa
from dpc_client_core.music.lyrics_align import trailing_unsung_lines


def _line(t, text):
    return {"t_start": t, "text": text}


def _song(squeezed_from=None, tag_in_tail=True):
    """A synced song: lines 8 s apart, and from `squeezed_from` on the rest 0.1 s apart at the very end."""
    lines = [_line(0.0, "[intro]"), _line(5.0, "first line"), _line(13.0, "second line"),
             _line(21.0, "[chorus]"), _line(21.0, "third line"), _line(29.0, "fourth line")]
    if squeezed_from is not None:
        lines = lines[:squeezed_from]
        t = 179.5
        for text in ("fifth line", "[bridge]" if tag_in_tail else "sixth line", "sixth line", "seventh line"):
            lines.append(_line(round(t, 2), text))
            t += 0.1
    return lines


# -- the length gate ----------------------------------------------------------------------------


@pytest.mark.parametrize("received,reached", [(180.0, True), (179.2, True), (180.9, True),
                                              (178.9, False), (170.0, False), (60.0, False)])
def test_a_take_within_a_second_of_its_cap_passes_with_the_cap_reached_advisory(received, reached):
    gate = qa.length_gate(180.0, received, qa.LENGTH_CAP)
    assert gate["status"] == js.GATE_PASS
    assert gate.get("cap_reached", False) is reached
    if reached:
        assert "reached the 180 s cap" in gate["detail"] and "may not be sung" in gate["detail"], gate
    else:
        assert gate["detail"].endswith("(the engine ends the song itself)"), gate


def test_a_take_of_the_length_asked_for_is_never_a_cap_reached():
    gate = qa.length_gate(180.0, 180.0, qa.LENGTH_EXACT)
    assert gate["status"] == js.GATE_PASS and "cap_reached" not in gate


def test_the_threshold_is_echoed_in_the_reports_thresholds():
    assert qa.THRESHOLDS["length_cap_reached_s"] == qa.LENGTH_CAP_REACHED_S


# -- the one function ----------------------------------------------------------------------------


def test_the_lines_squeezed_into_the_last_second_are_found_from_the_first_that_was_cut():
    lines = _song(squeezed_from=6)
    tail = trailing_unsung_lines(lines, 180.0)
    assert [lines[i]["text"] for i in tail] == ["fifth line", "[bridge]", "sixth line", "seventh line"]


def test_without_the_take_length_the_last_line_goes_with_the_ones_before_it():
    lines = _song(squeezed_from=6)
    assert trailing_unsung_lines(lines) == trailing_unsung_lines(lines, 180.0)


def test_a_song_sung_to_its_end_has_no_squeezed_lines():
    lines = _song()
    assert trailing_unsung_lines(lines, 36.0) == []
    assert trailing_unsung_lines(lines) == []


def test_the_last_line_alone_started_in_the_takes_last_half_second_is_cut():
    lines = _song()
    assert [lines[i]["text"] for i in trailing_unsung_lines(lines, 29.3)] == ["fourth line"]
    assert trailing_unsung_lines(lines, 29.6) == []   # half a second or more is a line begun


def test_a_tag_before_the_first_squeezed_line_is_not_one_of_them_and_a_tag_after_it_is():
    lines = _song(squeezed_from=5)   # the squeezed run starts at "fifth line"; "[chorus]" stays out
    texts = [lines[i]["text"] for i in trailing_unsung_lines(lines, 180.0)]
    assert texts[0] == "fifth line" and "[chorus]" not in texts and "[bridge]" in texts


def test_lines_that_are_not_timed_say_nothing_about_where_anything_was_sung():
    assert trailing_unsung_lines([{"t_start": None, "text": "a"}, {"t_start": None, "text": "b"}], 100.0) == []
    mixed = _song(squeezed_from=6) + [{"t_start": None, "text": "untimed"}]
    assert trailing_unsung_lines(mixed, 180.0) == []
    assert trailing_unsung_lines([], 10.0) == [] and trailing_unsung_lines([_line(1.0, "[verse]")], 10.0) == []


# -- the summary the agent reads -----------------------------------------------------------------


def _take(received=180.0, cap=180.0, mode=qa.LENGTH_CAP, duration=180.0):
    gate = qa.length_gate(cap, received, mode)
    ok = {"status": js.GATE_PASS, "detail": "fine"}
    return {"file": {"duration_s": duration},
            "qa_report": {"verdict": js.QA_PASSED, "gates": {"length": gate, "clipping": ok, "true_peak": ok,
                                                             "silence": ok}}}


def test_a_take_that_is_not_capped_keeps_its_plain_summary():
    summary = qa.qa_summary(_take(received=150.0, duration=150.0))
    assert summary["text"] == "QA passed" and "cap_reached" not in summary and summary["verdict"] == js.QA_PASSED


def test_a_capped_take_stays_passed_and_says_the_lyrics_may_be_cut():
    summary = qa.qa_summary(_take())
    assert summary["verdict"] == js.QA_PASSED and summary["failed"] == [] and summary["cap_reached"] is True
    assert summary["text"].startswith("QA passed; advisory: the take reached the 180 s cap"), summary
    assert "no timed lyrics are stored" in summary["text"], summary


def test_with_the_timed_lyrics_the_summary_names_the_first_line_not_sung():
    lyrics = {"synced": True, "lines": _song(squeezed_from=6)}
    text = qa.qa_summary(_take(), lyrics)["text"]
    assert 'the first line not sung is "fifth line" at 2:59' in text, text
    assert "3 line(s) from there on" in text, text   # fifth, sixth, seventh: the tag is not counted


def test_a_capped_take_whose_lyrics_look_sung_to_the_end_says_so():
    text = qa.qa_summary(_take(), {"synced": True, "lines": _song()})["text"]
    assert "no line squeezed into its end" in text, text


def test_unsynced_stored_lyrics_are_no_alignment():
    lines = [{"t_start": None, "text": "a"}, {"t_start": None, "text": "b"}]
    assert "no timed lyrics are stored" in qa.qa_summary(_take(), {"synced": False, "lines": lines})["text"]
    assert "no timed lyrics are stored" in qa.qa_summary(_take(), {"lines": lines})["text"]
