"""pre_tag opens each section on the line that starts nearest the score's boundary (within two bars), splits a long
chorus where its first line comes back, and calls a silence after the last sung part an Outro (never an invented tag).
"""

from dpc_client_core.music import cover_score as cs

HEAD = ["X:1", "T:", "M:4/4", "L:1/16", "Q:1/4=120",
        'V: Vocal clef=treble name="Vocal Melody" snm="Vocal"', "K:C"]


def _score(*sections):
    """A bar is 2 s. Each section is (marker, number of bars, sung)."""
    body = []
    for marker, bars, sung in sections:
        body += [marker, "V: Vocal", ("C16|" if sung else "z16|") * bars]
    return "\n".join(HEAD + body + [""])


# verse 0-16 s, chorus 16-32 s
PLAIN = _score(("% verse", 8, True), ("% chorus", 8, True))
# silence 0-16 s, verse 16-32 s, chorus 32-48 s, silence 48-64 s
FRAMED = _score(("% silence", 8, False), ("% verse", 8, True), ("% chorus", 8, True), ("% silence", 8, False))


def test_a_line_just_before_the_boundary_opens_the_next_section_and_a_line_just_after_does_too():
    lines = ["line one", "line two", "line three", "line four"]
    before = cs.pre_tag(lines, [1.0, 8.0, 14.5, 20.0], PLAIN)       # 1.5 s before the boundary at 16 s
    assert before == ["[Verse]", "line one", "line two", "", "[Chorus]", "line three", "line four"]
    after = cs.pre_tag(lines, [1.0, 8.0, 17.5, 20.0], PLAIN)        # 1.5 s after it
    assert after == before


def test_a_line_farther_than_two_bars_keeps_the_old_rule_and_one_just_inside_snaps():
    lines = ["line one", "line two", "line three"]
    # 11.9 s is 4.1 s before the boundary (just over two bars): no snap, and the pickup of one second falls short
    assert cs.pre_tag(lines, [1.0, 11.9, 20.0], PLAIN) == ["[Verse]", "line one", "line two", "", "[Chorus]",
                                                           "line three"]
    # 12.5 s is 3.5 s before it: inside two bars, so it opens the chorus
    assert cs.pre_tag(lines, [1.0, 12.5, 20.0], PLAIN) == ["[Verse]", "line one", "", "[Chorus]", "line two",
                                                           "line three"]


def test_a_line_in_the_leading_silence_goes_to_the_first_sung_section_when_within_two_bars():
    lines = ["line one", "line two", "line three"]
    tagged = cs.pre_tag(lines, [13.0, 20.0, 34.0], FRAMED)           # 3 s before the verse at 16 s
    assert tagged == ["[Verse]", "line one", "line two", "", "[Chorus]", "line three"]
    assert "[Intro]" not in tagged


def test_a_line_more_than_two_bars_before_the_first_sung_section_is_an_intro():
    lines = ["line one", "line two"]
    assert cs.pre_tag(lines, [5.0, 20.0], FRAMED) == ["[Intro]", "line one", "", "[Verse]", "line two"]


def test_a_trailing_silence_with_lines_is_an_outro_and_a_score_without_silence_gets_neither_tag():
    lines = ["line one", "line two", "la la", "la la la"]
    tagged = cs.pre_tag(lines, [16.5, 33.0, 55.0, 58.0], FRAMED)     # speech 7 s past the chorus end at 48 s
    assert tagged == ["[Verse]", "line one", "", "[Chorus]", "line two", "", "[Outro]", "la la", "la la la"]
    plain = cs.pre_tag(["line one", "line two"], [1.0, 20.0], PLAIN)
    assert "[Intro]" not in plain and "[Outro]" not in plain


def test_a_chorus_whose_first_line_comes_back_is_split_there_and_a_verse_is_not():
    chorus = ["And I freeze.", "hold it", "la", "da", "And I freeze, pull it down", "hold it", "la", "da",
              "and i FREEZE again"]
    verse = ["one two three", "other", "one two three", "other", "one two three"]
    times = [1.0, 3.0, 5.0, 7.0, 9.0] + [16.5 + 0.8 * i for i in range(len(chorus))]
    tagged = cs.pre_tag(verse + chorus, times, PLAIN)
    assert tagged == (["[Verse]"] + verse + ["", "[Chorus]", "And I freeze.", "hold it", "la", "da", "",
                                              "[Chorus]", "And I freeze, pull it down", "hold it", "la", "da", "",
                                              "[Chorus]", "and i FREEZE again"])


def test_a_chorus_that_repeats_its_first_line_at_once_stays_one_chorus():
    # "hey, hey" sung twice in a row is one chorus, not two: a split needs CHORUS_MIN_LINES lines before it
    chorus = ["hey hey now", "hey hey now", "hold it", "hey hey now"]
    tagged = cs.pre_tag(["one two three"] + chorus, [1.0, 16.5, 17.5, 18.5, 19.5], PLAIN)
    assert tagged == ["[Verse]", "one two three", "", "[Chorus]"] + chorus


def test_one_line_opens_only_one_boundary():
    # sections of 2 s each: both boundaries (2 s and 4 s) are within two bars of the one line at 3 s
    short = _score(("% verse", 1, True), ("% chorus", 1, True), ("% bridge", 1, True))
    tagged = cs.pre_tag(["line one", "line two"], [3.0, 5.0], short)
    assert tagged.count("[Chorus]") + tagged.count("[Bridge]") + tagged.count("[Verse]") == len(
        [t for t in tagged if t.startswith("[")])
    assert tagged.index("line one") < tagged.index("line two")


def _sent(lines, times, abc):
    """The lyrics as the cover sends them: pre_tag, then Match sections (`similar._lyrics_against_score`)."""
    from dpc_client_core.music import similar
    text, _said = similar._lyrics_against_score({"lyrics": lines, "lyrics_times": times}, abc)
    return text


def test_match_sections_keeps_what_pre_tag_cut_the_snapped_opening_the_split_choruses_and_the_outro():
    # Match sections used to re-place each block with a bar of pickup, merge every block of one score section and
    # name a trailing silence Intro, undoing all three (the 2026-12-19 cover, team chat 885).
    chorus = ["And I freeze.", "hold it", "la", "da"]
    lines = ["line one", "line two"] + chorus + chorus + ["spoken words"]
    times = [14.5, 20.0, 31.0, 34.0, 36.0, 38.0, 40.0, 42.0, 44.0, 46.0, 55.0]
    sent = _sent(lines, times, FRAMED)
    # the leading unsung silence keeps its tag alone, as Match sections writes every unsung section it passes
    assert sent == ("[Intro]\n\n[Verse]\nline one\nline two\n\n[Chorus]\nAnd I freeze.\nhold it\nla\nda\n\n"
                    "[Chorus]\nAnd I freeze.\nhold it\nla\nda\n\n[Outro]\nspoken words")


def test_match_sections_still_merges_two_verse_blocks_sung_in_one_verse_section():
    # the neighbour: only choruses keep their split; a verse the lyrics wrote as two blocks is one section's words
    text = "[Verse]\nline one\n\n[Verse]\nline two"
    rows = [{"text": "line one", "start": 2.0}, {"text": "line two", "start": 8.0}]
    match = cs.match_sections(PLAIN, text.split("\n"), rows)
    assert match["lyrics"].startswith("[Verse]\nline one\n\nline two")
