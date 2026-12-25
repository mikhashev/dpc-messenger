"""A subtitle credit Whisper appends to sung words is cut off; the sung words stay.

The HF pipeline gives only top-level `words`; the segments are rebuilt from them. A credit
at the end of a segment that also holds sung words used to take the whole segment with it
(backlog card TRANSCRIBED-LYRICS-CARRY-WHISPER-HALLUCINATIONS-AND-MERGE-LONG-SEGMENTS-INTO-ONE-LINE).
Pure functions, no model, no I/O.
"""

from __future__ import annotations

from dpc_client_core.music import lyrics, lyrics_filter, schemas, similar

SUNG = ("мы шли по тёмной улице домой и ветер пел нам песню "
        "о дальних берегах и тихой воде где ждёт рассвет").split()
CREDIT = ["Редактор", "субтитров", "А", ".Семкин", "Корректор", "А", ".Егорова"]


def _timed(words, start, step=0.5):
    out, t = [], start
    for w in words:
        out.append({"word": w, "start": round(t, 3), "end": round(t + step * 0.9, 3)})
        t += step
    return out


def _result(*groups):
    """`groups`: lists of word dicts, a pause of 2 s between them (a new segment)."""
    words = []
    for g in groups:
        words.extend(g)
    return {"text": " ".join(w["word"] for w in words), "words": words, "language": "ru"}


def _texts(cleaned):
    return [s["text"] for s in cleaned["segments"]]


# -- the real shapes -----------------------------------------------------------------------

def test_sung_words_before_an_appended_credit_stay_and_the_credit_goes():
    sung = _timed(SUNG[:12], 95.16)
    credit = _timed(CREDIT, sung[-1]["end"] + 0.1)
    cleaned, report = lyrics_filter.clean_transcript(_result(sung + credit))
    assert " ".join(_texts(cleaned)).split() == SUNG[:12]
    assert "субтитров" not in cleaned["text"] and "Семкин" not in cleaned["text"]
    assert report["dropped"] == 0 and report["dropped_reasons"] == {}
    assert report["trimmed"] == 1
    assert report["trimmed_lines"][0]["reason"] == "phrase"
    assert report["trimmed_lines"][0]["text"] == " ".join(CREDIT)
    assert report["trimmed_lines"][0]["start"] == 95.16
    assert report["version"] == lyrics_filter.FILTER_VERSION == 3
    # the kept piece ends where the last sung word ends, not where the credit ends
    assert cleaned["segments"][-1]["end"] <= sung[-1]["end"] + 1e-6


def test_a_credit_only_segment_is_still_dropped_whole():
    sung = _timed(SUNG[:6], 10.0)
    credit_only = _timed(CREDIT, 147.6)
    cleaned, report = lyrics_filter.clean_transcript(_result(sung, credit_only))
    assert _texts(cleaned) == [" ".join(SUNG[:6])]
    assert report["dropped"] == 1 and report["dropped_reasons"] == {"phrase": 1}
    assert report["trimmed"] == 0 and report["trimmed_lines"] == []


def test_a_short_credit_only_segment_is_dropped_whole():
    cleaned, report = lyrics_filter.clean_transcript(
        _result(_timed(SUNG[:6], 10.0), _timed(["Субтитры", "создавал", "DimaTorzok"], 160.0)))
    assert _texts(cleaned) == [" ".join(SUNG[:6])]
    assert report["dropped"] == 1 and report["trimmed"] == 0


def test_two_trimmed_segments_and_a_credit_only_one_in_one_run():
    a = _timed(SUNG[:10], 95.16) + _timed(CREDIT, 100.5)
    b = _timed(CREDIT, 147.6)
    c = _timed(SUNG[10:20], 195.16) + _timed(CREDIT, 200.5)
    cleaned, report = lyrics_filter.clean_transcript(_result(a, b, c))
    assert " ".join(_texts(cleaned)).split() == SUNG[:10] + SUNG[10:20]
    assert report["trimmed"] == 2 and report["dropped"] == 1


# -- neighbouring variants -------------------------------------------------------------------

def test_a_glued_credit_name_and_other_spacing_are_cut_the_same():
    sung = _timed(SUNG[:8], 5.0)
    credit = _timed(["Редактор", "субтитров", "А.Семкин", "Корректор", "А.Егорова"], 9.2)
    cleaned, report = lyrics_filter.clean_transcript(_result(sung + credit))
    assert " ".join(_texts(cleaned)).split() == SUNG[:8]
    assert report["trimmed"] == 1
    # with no word times, a run of spaces between the chunks
    seg = {"start": 5.0, "end": 15.0, "text": " ".join(SUNG[:8]) + "   Редактор   субтитров  А .Семкин"}
    cut = lyrics_filter.trim_credit(seg)
    assert cut["text"] == " ".join(SUNG[:8])


def test_a_credit_in_the_other_words_is_cut_after_sung_words():
    sung = _timed(SUNG[:8], 5.0)
    credit = _timed(["Субтитры", "создавал", "DimaTorzok"], 9.2)
    cleaned, report = lyrics_filter.clean_transcript(_result(sung + credit))
    assert " ".join(_texts(cleaned)).split() == SUNG[:8]
    assert report["trimmed"] == 1 and report["dropped"] == 0


def test_an_english_credit_appended_to_sung_words_is_cut():
    words = "we walked the empty road tonight".split()
    sung = _timed(words, 3.0)
    credit = _timed("Subtitles by the Amara.org community".split(), 6.2)
    cleaned, report = lyrics_filter.clean_transcript(_result(sung + credit))
    assert " ".join(_texts(cleaned)).split() == words
    assert report["trimmed"] == 1


def test_a_credit_in_the_middle_takes_the_words_after_it_too():
    """Everything from the credit on goes, also sung-looking words after it."""
    words = _timed(SUNG[:5], 1.0) + _timed(["Subtitles", "by", "Bob"], 3.6) + _timed(SUNG[5:9], 5.2)
    seg = {"start": 1.0, "end": 7.2, "text": " ".join(w["word"] for w in words), "words": words}
    cut = lyrics_filter.trim_credit(seg)
    assert cut["text"] == " ".join(SUNG[:5])
    assert [w["word"] for w in cut["words"]] == SUNG[:5]
    assert cut["end"] == words[4]["end"]
    cleaned, report = lyrics_filter.clean_transcript({"segments": [seg]})
    assert _texts(cleaned) == [" ".join(SUNG[:5])] and report["trimmed"] == 1


def test_only_punctuation_before_the_credit_means_the_whole_segment_goes():
    seg = {"start": 0.0, "end": 4.0, "text": "♪ ... Subtitles by Bob"}
    assert lyrics_filter.trim_credit(seg) is None
    cleaned, report = lyrics_filter.clean_transcript(
        {"segments": [seg, {"start": 10.0, "end": 12.0, "text": "real words here"}]})
    assert _texts(cleaned) == ["real words here"]
    assert report["dropped"] == 1 and report["trimmed"] == 0


def test_a_segment_with_no_credit_is_not_trimmed():
    assert lyrics_filter.trim_credit({"start": 0, "end": 2, "text": "just sung words"}) is None
    assert lyrics_filter.trim_credit_text("just sung words") is None


def test_the_stock_rule_is_unchanged_and_never_trimmed():
    stock_after_words = {"start": 0.0, "end": 4.0, "text": "my love until we meet again thanks for watching"}
    assert lyrics_filter.drop_reason(stock_after_words) is None  # kept whole, as before
    assert lyrics_filter.trim_credit(stock_after_words) is None
    only_stock = {"start": 0.0, "end": 2.0, "text": "Thanks for watching!"}
    assert lyrics_filter.drop_reason(only_stock) == "phrase"
    assert lyrics_filter.trim_credit(only_stock) is None
    cleaned, report = lyrics_filter.clean_transcript(
        {"segments": [only_stock, {"start": 5.0, "end": 7.0, "text": "sung line"}]})
    assert report["dropped"] == 1 and report["trimmed"] == 0


# -- no word times: the text path ----------------------------------------------------------

def test_without_word_times_the_text_is_cut_and_the_end_is_proportional():
    kept = "we walked the empty road"
    seg = {"start": 10.0, "end": 20.0, "text": kept + " Subtitles by Bob"}
    cut = lyrics_filter.trim_credit(seg)
    assert cut["text"] == kept
    assert cut["start"] == 10.0
    assert abs(cut["end"] - (10.0 + 10.0 * len(kept) / len(seg["text"]))) < 1e-9
    assert "words" not in cut
    assert lyrics_filter.drop_reason(cut) is None


def test_without_finite_times_the_times_are_left_alone():
    seg = {"start": None, "end": None, "text": "we walked the road Subtitles by Bob"}
    cut = lyrics_filter.trim_credit(seg)
    assert cut["text"] == "we walked the road" and cut["start"] is None and cut["end"] is None


def test_clean_transcript_on_segments_without_words_keeps_the_sung_part():
    cleaned, report = lyrics_filter.clean_transcript(
        {"segments": [{"start": 0.0, "end": 8.0, "text": "we walked the road Subtitles by Bob"}]})
    assert _texts(cleaned) == ["we walked the road"]
    assert report["trimmed"] == 1 and report["dropped"] == 0
    assert 0.0 < cleaned["segments"][0]["end"] < 8.0


def test_when_everything_is_credit_the_raw_segments_stay_and_nothing_is_counted():
    segs = [{"start": 0.0, "end": 3.0, "text": "Subtitles by Bob"},
            {"start": 5.0, "end": 8.0, "text": "Редактор субтитров А .Семкин"}]
    cleaned, report = lyrics_filter.clean_transcript({"segments": segs})
    assert report["kept_raw"] is True
    assert report["dropped"] == 0 and report["trimmed"] == 0 and report["trimmed_lines"] == []
    assert len(cleaned["segments"]) == 2


def test_the_report_always_carries_trimmed():
    _, report = lyrics_filter.clean_transcript({"segments": [{"start": 0.0, "end": 2.0, "text": "plain line"}]})
    assert report["trimmed"] == 0 and report["trimmed_lines"] == []
    _, empty = lyrics_filter.clean_transcript({"segments": []})
    assert empty["trimmed"] == 0


def test_a_long_trimmed_segment_is_still_split_like_any_kept_one():
    sung = _timed(SUNG, 0.0, step=0.5)  # 22 words, 11 s
    credit = _timed(CREDIT, 11.2)
    cleaned, report = lyrics_filter.clean_transcript(_result(sung + credit))
    assert len(cleaned["segments"]) > 1 and report["split_by_words"] == 1
    assert " ".join(_texts(cleaned)).split() == SUNG


# -- heard_words -------------------------------------------------------------------------------

def test_heard_words_keep_the_sung_words_of_a_trimmed_segment_and_drop_the_credit():
    sung = _timed(SUNG[:6], 1.0)
    credit = _timed(["Subtitles", "by", "Bob"], sung[-1]["end"] + 0.1)
    words, dropped = similar.heard_words({"words": sung + credit})
    heard = [w["word"] for w in words]
    assert heard == similar.words_of(" ".join(SUNG[:6]))
    assert dropped == 0


def test_heard_words_a_credit_only_segment_still_counts_as_dropped():
    sung = _timed(SUNG[:4], 1.0)
    credit = _timed(["Subtitles", "by", "Bob"], 10.0)
    words, dropped = similar.heard_words({"words": sung + credit})
    assert [w["word"] for w in words] == similar.words_of(" ".join(SUNG[:4]))
    assert dropped == 1


def test_heard_words_with_segments_given_trims_at_the_segment_end_of_the_sung_part():
    sung = _timed(SUNG[:5], 2.0)
    credit = _timed(["Subtitles", "by", "Bob"], 5.0)
    allw = sung + credit
    seg = {"start": 2.0, "end": credit[-1]["end"], "text": " ".join(w["word"] for w in allw), "words": allw}
    words, dropped = similar.heard_words({"words": allw, "segments": [seg]})
    assert [w["word"] for w in words] == similar.words_of(" ".join(SUNG[:5]))
    assert dropped == 0


# -- text-only lines and the stored record ---------------------------------------------------

def test_plain_lines_keep_the_text_before_a_credit_and_count_it():
    lines = [{"text": "we walked the empty road"},
             {"text": "we sing it all again Subtitles by Bob"},
             {"text": "Subtitles by Bob"}]
    report = {"version": 3, "dropped": 0, "trimmed": 0, "kept_raw": False}
    out = lyrics._filter_plain_lines(lines, report)
    assert [line["text"] for line in lines] == ["we walked the empty road", "we sing it all again"]
    assert out["dropped"] == 1 and out["trimmed"] == 1


def test_plain_lines_all_credit_keep_everything_as_before():
    lines = [{"text": "Subtitles by Bob"}]
    out = lyrics._filter_plain_lines(lines, {"version": 3, "dropped": 0, "trimmed": 0, "kept_raw": False})
    assert out["kept_raw"] is True and len(lines) == 1


def test_transcript_lyrics_stores_the_trimmed_count_and_the_record_validates():
    sung = _timed(SUNG[:8], 5.0)
    credit = _timed(["Subtitles", "by", "Bob"], 9.2)
    record, info = lyrics.transcript_lyrics("h" * 8, _result(sung + credit))
    assert record["transcription"]["filter"]["trimmed"] == 1
    assert info["filter"]["trimmed"] == 1
    assert [line["text"] for line in record["lines"]] == [" ".join(SUNG[:8])]
    schemas.validate_lyrics(record)


def test_transcript_lyrics_text_only_counts_the_trimmed_line():
    record, info = lyrics.transcript_lyrics("h" * 8, {"text": "we walked the road\nwe sing it all again Subtitles by Bob"})
    assert info["filter"]["trimmed"] == 1
    assert [line["text"] for line in record["lines"]] == ["we walked the road", "we sing it all again"]
    schemas.validate_lyrics(record)


def test_an_older_record_without_trimmed_still_validates():
    record, _ = lyrics.transcript_lyrics("h" * 8, {"text": "we walked the road"})
    del record["transcription"]["filter"]["trimmed"]
    schemas.validate_lyrics(record)


# -- the word floor before a cut credit (MIN_WORDS_BEFORE_CREDIT) ------------------------------------

def test_three_words_before_a_credit_go_with_it_as_a_credit_with_its_names_first():
    assert lyrics_filter.trim_credit_text("Editor Ivan Petrov, subtitles by Anna") is None
    assert lyrics_filter.trim_credit({"start": 0.0, "end": 6.0, "text": "Editor Ivan Petrov, subtitles by Anna"}) is None


def test_four_words_before_a_credit_stay_and_the_credit_is_cut():
    assert lyrics_filter.MIN_WORDS_BEFORE_CREDIT == 4
    assert lyrics_filter.trim_credit_text("we walk the road Subtitles by Anna") == "we walk the road"
    cut = lyrics_filter.trim_credit({"start": 0.0, "end": 8.0, "text": "we walk the road Subtitles by Anna"})
    assert cut is not None and cut["text"] == "we walk the road"
