"""Lines cut from GigaAM word times (`lyrics.lines_from_words`): on words that touch (legato, or times on a
40 ms frame grid) a long line is cut near its middle and never leaves a one-word piece; thousands of words in
a row cannot exhaust the stack; a line is held to `lyrics_filter.MAX_LINE_CHARS` as well as `MAX_LINE_S`;
unsorted words are put in order; a closing quote or bracket does not hide the punctuation before it; a
sample rate of NaN or infinity is not used."""

import pytest

from dpc_client_core.music import lyrics_filter
from dpc_client_core.music.lyrics import LINE_MIN_WORDS, lines_from_words, segments_from_audiocpp


def touching(n, step=1.0, gap=0.0):
    """n words w0 w1 ... one `step` long, `gap` apart."""
    return [(f"w{i}", i * (step + gap), i * (step + gap) + step) for i in range(n)]


@pytest.mark.parametrize("n", [20, 21, 22, 23])
@pytest.mark.parametrize("gap", [0.0, 0.1])
def test_flat_gaps_cut_near_the_middle_and_never_leave_one_word(n, gap):
    lines = lines_from_words(touching(n, gap=gap))
    sizes = [len(x["text"].split()) for x in lines]
    assert sum(sizes) == n
    assert min(sizes) >= LINE_MIN_WORDS
    assert all(x["end"] - x["start"] <= lyrics_filter.MAX_LINE_S for x in lines)
    assert max(sizes) - min(sizes) <= 2  # halves, not a one-word sliver


def test_a_long_run_of_back_to_back_words_does_not_hit_the_recursion_limit():
    lines = lines_from_words(touching(5000))
    assert sum(len(x["text"].split()) for x in lines) == 5000
    assert all(x["end"] - x["start"] <= lyrics_filter.MAX_LINE_S for x in lines)
    assert min(len(x["text"].split()) for x in lines) >= LINE_MIN_WORDS


def test_a_widest_pause_still_wins_over_the_middle():
    words = touching(12, step=0.6)
    words = words[:3] + [(w, s + 0.7, e + 0.7) for w, s, e in words[3:]]  # a 0.7 s pause after w2, under LINE_GAP
    lines = lines_from_words(words)
    assert lines[0]["text"] == "w0 w1 w2"


def _chars(line):
    return len(line["text"])


@pytest.mark.parametrize("size,over", [(7, False), (8, True)])
def test_a_line_over_the_char_limit_is_cut_by_word_times(size, over):
    # 10 words of 7 chars + 9 spaces = 79; of 8 chars, 89
    n = 10
    words = [("x" * size, i * 0.3, i * 0.3 + 0.25) for i in range(n)]
    lines = lines_from_words(words)
    assert all(_chars(x) <= lyrics_filter.MAX_LINE_CHARS for x in lines)
    assert (len(lines) > 1) == over
    assert " ".join(x["text"] for x in lines) == " ".join(w[0] for w in words)


def test_the_char_limit_edge_is_exactly_eighty():
    ok = [("a" * 8, i * 0.3, i * 0.3 + 0.25) for i in range(8)] + [("b" * 8, 2.4, 2.65)]  # 9*8+8 = 80
    assert _chars(lines_from_words(ok)[0]) == 80 and len(lines_from_words(ok)) == 1
    over = ok[:-1] + [("b" * 9, 2.4, 2.65)]  # 81
    got = lines_from_words(over)
    assert len(got) > 1 and all(_chars(x) <= 80 for x in got)


def test_unsorted_words_are_put_in_order_and_no_line_ends_before_it_starts():
    words = [("w2", 2.0, 2.4), ("w0", 0.0, 0.4), ("w1", 1.0, 1.4), ("w3", 3.0, 3.4)]
    lines = lines_from_words(words)
    assert lines == [{"start": 0.0, "end": 3.4, "text": "w0 w1 w2 w3"}]
    flipped = lines_from_words([("w0", 1.0, 0.5), ("w1", 1.2, 1.6)])
    assert all(x["end"] >= x["start"] for x in flipped)


@pytest.mark.parametrize("closer", ['"', ")", "]", "»", "”", "'"])
def test_a_closing_quote_or_bracket_keeps_the_sentence_end_before_it(closer):
    pause = 0.3  # over SENTENCE_GAP_S, under LINE_GAP_S
    words = [("w0", 0.0, 0.4), ("w1.", 0.5, 0.9), ("w2", 0.9 + pause, 1.5), ("w3", 1.6, 2.0)]
    plain = lines_from_words(words)
    wrapped = lines_from_words([words[0], ("w1." + closer, 0.5, 0.9)] + words[2:])
    assert [x["text"].split()[0] for x in plain] == ["w0", "w2"]
    assert [x["text"].split()[0] for x in wrapped] == ["w0", "w2"]


def test_a_pause_without_punctuation_under_the_line_gap_does_not_cut():
    words = [("w0", 0.0, 0.4), ("w1", 0.5, 0.9), ("w2", 1.2, 1.5), ("w3", 1.6, 2.0)]
    assert len(lines_from_words(words)) == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 0, -8000, True])
def test_a_sample_rate_that_is_not_a_finite_positive_number_falls_back_to_the_sent_rate(bad):
    result = {"sample_rate": bad, "words": [{"word": "w0", "start_sample": 16000, "end_sample": 32000}]}
    assert segments_from_audiocpp(result, 16000)[0]["start"] == 1.0


def test_a_finite_sample_rate_is_still_used():
    result = {"sample_rate": 8000, "words": [{"word": "w0", "start_sample": 16000, "end_sample": 32000}]}
    assert segments_from_audiocpp(result, 16000)[0]["start"] == 2.0
