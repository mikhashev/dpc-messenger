"""A section opens on the line nearest where its voice first sings, not where its score section starts; the first
section keeps its first line; two sections never open at one moment; Match sections leaves a user's own tags
alone (a [Chorus] opening just before the boundary, an [Outro 2]); a repeated opening is compared without accents."""

from dpc_client_core.music import cover_score as cs

HEAD = ["X:1", "T:", "M:4/4", "L:1/16", "Q:1/4=120",
        'V: Vocal clef=treble name="Vocal Melody" snm="Vocal"', "K:C"]


def _score(*sections):
    """A bar is 2 s. Each section is (marker, bar lines): a bar line is 'C16|' (sung) or 'z16|' (rest)."""
    body = []
    for marker, bars in sections:
        body += [marker, "V: Vocal", *bars]
    return "\n".join(HEAD + body + [""])


S, R = "C16|", "z16|"
# verse 0-16 s, interlude 16-32 s (four bars of rest, then the backing voice from 24 s), verse 32-48 s
INTERLUDE = _score(("% verse", [S] * 8), ("% interlude", [R] * 4 + [S] * 4), ("% verse", [S] * 8))
# verse 0-16 s, chorus 16-32 s sung from its first bar
CHORUS = _score(("% verse", [S] * 8), ("% chorus", [S] * 8))
# verse 0-16, chorus 16-32 whose first two bars are an instrumental lead-in
LEAD_IN = _score(("% verse", [S] * 8), ("% chorus", [R, R] + [S] * 6))


def test_a_line_before_an_interlude_whose_voice_enters_later_stays_in_the_verse():
    lines = ["line one", "line two", "line three", "line four", "hey yeah", "line six"]
    times = [1.0, 5.0, 9.0, 13.0, 25.0, 33.0]
    tagged = cs.pre_tag(lines, times, INTERLUDE)
    assert tagged == ["[Verse]", "line one", "line two", "line three", "line four", "", "[Interlude]", "hey yeah", "",
                      "[Verse]", "line six"]


def test_a_chorus_with_an_instrumental_lead_in_does_not_take_the_line_before_it_and_the_mirror_still_holds():
    lines = ["line one", "line two", "line three", "line four", "line five"]
    lead = cs.pre_tag(lines, [1.0, 5.0, 9.0, 13.0, 21.0], LEAD_IN)       # the chorus sings from 20 s
    assert lead == ["[Verse]", "line one", "line two", "line three", "line four", "", "[Chorus]", "line five"]
    # sung from its first bar: the line 3.5 s (1.75 bars) before the boundary opens it
    mirror = cs.pre_tag(lines[:4], [1.0, 5.0, 9.0, 12.5], CHORUS)
    assert mirror == ["[Verse]", "line one", "line two", "line three", "", "[Chorus]", "line four"]


def test_a_section_with_no_notes_opens_at_its_boundary_and_a_sung_one_still_gets_its_pickup():
    # chorus 16-32 s, then an instrumental 32-40 s: the chorus's last line at 31.5 s is the chorus's, not the
    # instrumental's (no pickup is taken from the end of a sung part into an unsung one)
    abc = _score(("% verse", [S] * 8), ("% chorus", [S] * 8), ("% instrumental", [R] * 4))
    tagged = cs.pre_tag(["line one", "line two", "line three"], [1.0, 17.0, 31.5], abc)
    assert tagged == ["[Verse]", "line one", "", "[Chorus]", "line two", "line three"]
    # a sung chorus after a verse keeps half a bar of pickup: a line 0.9 s early (inside it) is the chorus's
    assert cs.pre_tag(["line one", "line two"], [1.0, 15.1], CHORUS) == ["[Verse]", "line one", "", "[Chorus]",
                                                                         "line two"]


def test_two_parts_never_open_at_one_moment_so_a_short_chorus_is_not_swallowed_by_the_outro():
    # the chorus's snapped opening (41 s) is later than the outro's boundary less pickup would be
    abc = _score(("% verse", [S] * 20), ("% chorus", [S] * 1), ("% silence", [R] * 3))
    # verse 0-40, chorus 40-42, silence 42-48 (an Outro)
    tagged = cs.pre_tag(["line one", "line two", "line three", "la la"], [1.0, 41.5, 41.9, 44.0], abc)
    assert tagged.count("[Chorus]") == 1 and tagged.count("[Outro]") == 1
    assert tagged.index("line two") < tagged.index("[Outro]") < tagged.index("la la")
    opens = cs._opening_starts(cs._parts_with_voice(abc)["parts"], [(1, 41.5)], 2.0, 1.0)
    assert opens == sorted(set(opens))


def test_a_short_first_verse_keeps_its_first_line_and_a_line_alone_before_a_long_one_does_not():
    abc = _score(("% verse", [S] * 2), ("% chorus", [S] * 6))            # verse 0-4 s, chorus 4-16 s
    assert cs.pre_tag(["line one", "line two"], [1.0, 5.0], abc) == ["[Verse]", "line one", "", "[Chorus]", "line two"]
    # the neighbour: the verse sings from 0 s but its only line is 14 s in, far past it: that line opens the chorus
    assert cs.pre_tag(["line one", "line two"], [3.5, 5.0], abc) == ["[Verse]", "line one", "", "[Chorus]", "line two"]


def test_a_leading_silence_with_a_pickup_note_gives_the_first_line_to_the_verse():
    # SheetSage2 marks the opening "silence" and puts the singer's pickup note in its last bar
    lines, times = ["line one", "line two", "line three"], [4.2, 12.0, 22.5]
    for lead in ("% silence", "% intro"):
        abc = _score((lead, [R, R, S]), ("% verse", [S] * 8), ("% chorus", [S] * 6))   # verse 6-22 s
        assert cs.pre_tag(lines, times, abc) == ["[Verse]", "line one", "line two", "", "[Chorus]", "line three"]
    # the neighbour: a leading sung section with the same opening keeps its own first line
    abc = _score(("% chorus", [R, R, S]), ("% verse", [S] * 8), ("% chorus", [S] * 6))
    assert cs.pre_tag(lines, times, abc) == ["[Chorus]", "line one", "", "[Verse]", "line two", "", "[Chorus]",
                                             "line three"]


def test_a_silence_with_notes_written_in_it_is_named_by_its_place_not_called_an_intro():
    # ROSVOT writes notes for the speech over a song's last "silence": that part is still the Outro
    lines, times = ["line one", "line two", "line three", "line four"], [1.0, 9.0, 17.0, 20.0]
    abc = _score(("% verse", [S] * 4), ("% chorus", [S] * 4), ("% silence", [S] * 4))
    assert cs.pre_tag(lines, times, abc) == ["[Verse]", "line one", "", "[Chorus]", "line two", "", "[Outro]",
                                             "line three", "line four"]
    # the neighbours: between two sections it is the Interlude, before the first one the Intro
    abc = _score(("% verse", [S] * 4), ("% silence", [S] * 4), ("% chorus", [S] * 4))
    assert cs.pre_tag(lines, times, abc) == ["[Verse]", "line one", "", "[Interlude]", "line two", "", "[Chorus]",
                                             "line three", "line four"]
    abc = _score(("% silence", [S] * 4), ("% verse", [S] * 4), ("% chorus", [S] * 4))
    assert cs.pre_tag(lines, times, abc)[:2] == ["[Intro]", "line one"]


def test_a_sung_intro_is_not_copied_into_a_late_silence_that_has_notes_in_it():
    # Anti, team chat 919: a late "silence" with notes was filed under the kind "intro" and got the Intro's words
    rows = [{"text": "la la", "start": 1.0}, {"text": "line one", "start": 5.0}]
    lyrics = ["[Intro]", "la la", "", "[Verse]", "line one"]
    abc = _score(("% silence", [S] * 2), ("% verse", [S] * 4), ("% silence", [S] * 2))
    assert cs.match_sections(abc, lyrics, rows)["lyrics"] == "[Intro]\nla la\n\n[Verse]\nline one"
    # the neighbour: a sung verse the lyrics skip still gets the last verse's words again
    abc = _score(("% silence", [S] * 2), ("% verse", [S] * 4), ("% verse", [S] * 2))
    assert cs.match_sections(abc, lyrics, rows)["lyrics"] == "[Intro]\nla la\n\n[Verse]\nline one\n\n[Verse]\nline one"


def test_match_sections_keeps_a_users_chorus_that_opens_just_before_the_boundary():
    rows = [{"text": "line one", "start": 2.0}, {"text": "line two", "start": 15.5}, {"text": "line three", "start": 16.2}]
    lyrics = ["[Verse]", "line one", "", "[Chorus]", "line two", "line three"]
    match = cs.match_sections(CHORUS, lyrics, rows)
    assert match["lyrics"] == "[Verse]\nline one\n\n[Chorus]\nline two\nline three"
    assert [b["status"] for b in match["blocks"]] == ["kept", "kept"]
    assert match["unchanged"] is True


def test_match_sections_keeps_a_users_chorus_whose_first_line_is_just_after_the_boundary_too():
    rows = [{"text": "line one", "start": 2.0}, {"text": "line two", "start": 16.2}, {"text": "line three", "start": 20.0}]
    lyrics = ["[Verse]", "line one", "", "[Chorus]", "line two", "line three"]
    match = cs.match_sections(CHORUS, lyrics, rows)
    assert match["lyrics"] == "[Verse]\nline one\n\n[Chorus]\nline two\nline three"
    assert "merged" not in [b["status"] for b in match["blocks"]]


def test_match_sections_keeps_a_users_own_outro_tag_and_a_numbered_one():
    abc = _score(("% verse", [S] * 8), ("% silence", [R] * 4))           # verse 0-16 s, silence 16-24 s
    for tag in ("[Outro]", "[Outro 2]"):
        rows = [{"text": "line one", "start": 2.0}, {"text": "la la", "start": 18.0}]
        match = cs.match_sections(abc, ["[Verse]", "line one", "", tag, "la la"], rows)
        assert match["lyrics"] == f"[Verse]\nline one\n\n{tag}\nla la"
        assert [b["status"] for b in match["blocks"]] == ["kept", "kept"]


def test_a_block_that_opens_a_section_late_is_not_dropped_as_late():
    # interlude 16-26 s whose voice enters at 22 s: a block heard at 25 s is 0.9 of the section but opens it, so it is
    # placed, not left unsure; the neighbour, a block heard there that does not open it, is still late
    abc = _score(("% verse", [S] * 8), ("% interlude", [R] * 3 + [S] * 2), ("% chorus", [S] * 8))
    rows = [{"text": "line one", "start": 2.0}, {"text": "hey yeah", "start": 25.0}, {"text": "line three", "start": 27.0}]
    lyrics = ["[Verse]", "line one", "", "[Interlude]", "hey yeah", "", "[Chorus]", "line three"]
    assert [b["status"] for b in cs.match_sections(abc, lyrics, rows)["blocks"]] == ["kept", "kept", "kept"]


def test_a_repeated_chorus_opening_is_compared_without_accents_and_a_hyphen_is_a_space():
    assert cs._opening_key("\u0415\u0449\u0451 \u0440\u0430\u0437, \u0435\u0449\u0451") == cs._opening_key(
        "\u0415\u0449\u0435 \u0440\u0430\u0437 \u0435\u0449\u0435")
    assert cs._opening_key("Hey-ho let's go") == cs._opening_key("hey ho let's")
    assert cs._opening_key("Hey-ho") != cs._opening_key("Heyho")


def test_a_users_intro_landing_in_a_late_silence_is_renamed_to_the_outro_and_a_real_outro_is_kept():
    # a late "silence" with notes is the Outro by its place, so a user's [Intro] block that lands there is not kept
    rows = [{"text": "line one", "start": 1.0}, {"text": "la la", "start": 9.0}]
    abc = _score(("% verse", [S] * 4), ("% silence", [S] * 4))
    for tag, new_tag, status in (("Intro", "Outro", "renamed"), ("Outro", "Outro", "kept")):
        out = cs.match_sections(abc, ["[Verse]", "line one", "", f"[{tag}]", "la la"], rows)
        assert out["lyrics"] == f"[Verse]\nline one\n\n[{new_tag}]\nla la"
        assert (out["blocks"][1]["new_tag"], out["blocks"][1]["status"]) == (new_tag, status)
    # the neighbour: a leading silence is the Intro, and a user's [Intro] in it is kept
    abc = _score(("% silence", [S] * 4), ("% verse", [S] * 4))
    out = cs.match_sections(abc, ["[Intro]", "la la", "", "[Verse]", "line one"],
                            [{"text": "la la", "start": 1.0}, {"text": "line one", "start": 9.0}])
    assert out["blocks"][0]["status"] == "kept" and out["blocks"][0]["new_tag"] == "Intro"
