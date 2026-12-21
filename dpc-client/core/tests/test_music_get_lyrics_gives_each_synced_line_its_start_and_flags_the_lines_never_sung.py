"""`music_get_lyrics` gives each synced line its `[mm:ss]` start and flags the lines never sung.

A take that stopped at its cap leaves its last lines with no voice; the alignment spreads them
over the last second. The tool flags those lines with `<- not sung` by the same function the QC
line uses (`lyrics_align.trailing_unsung_lines`), so both name the same first line.
"""

from __future__ import annotations

from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.music import qa
from tests.test_a_take_that_reached_its_cap_is_told_so_and_the_lines_it_never_sang_are_named import _song, _take


# -- music_get_lyrics ----------------------------------------------------------------------------


def _get_lyrics(monkeypatch, lines):
    monkeypatch.setattr(music_tools, "_chat_scoped_music", lambda ctx: False)
    monkeypatch.setattr(music_tools, "_service_call", lambda ctx, name, **kw: {
        "status": "ok", "lyrics": {"source": "aligned", "language": "ru", "lines": lines}})
    return music_tools.music_get_lyrics.__wrapped__(object(), "trk_1")


def test_each_synced_line_comes_with_its_start_and_the_cut_ones_are_flagged(monkeypatch):
    out = _get_lyrics(monkeypatch, _song(squeezed_from=6))
    assert "lyrics of trk_1 (source aligned, language ru):" in out
    assert "[00:05] first line\n" in out and "[00:21] [chorus]\n" in out
    assert "[02:59] fifth line  <- not sung" in out and "[02:59] seventh line  <- not sung" in out, out
    assert "[00:29] fourth line\n" in out    # a sung line is not flagged
    assert '3 line(s) from "fifth line" on start within the last second' in out, out


def test_a_song_sung_to_its_end_and_plain_lyrics_have_no_flag(monkeypatch):
    out = _get_lyrics(monkeypatch, _song())
    assert "not sung" not in out and "[00:29] fourth line" in out
    plain = _get_lyrics(monkeypatch, [{"t_start": None, "text": "just words"}, {"t_start": None, "text": "more"}])
    assert plain.endswith("just words\nmore") and "[" not in plain.split("\n", 1)[1]


def test_the_tool_and_the_qc_line_name_the_same_first_line_not_sung(monkeypatch):
    lines = _song(squeezed_from=6)
    out = _get_lyrics(monkeypatch, lines)
    summary = qa.qa_summary(_take(), {"synced": True, "lines": lines})["text"]
    assert "[02:59] fifth line  <- not sung" in out
    assert 'the first line not sung is "fifth line"' in summary
