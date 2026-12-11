"""A cut that names no continuation is a dead end.

`browse_page` was the one content tool with nothing to continue to: the loop
caps every tool result at `TOOL_RESULT_CHAR_CAP` and its marker tells the agent
to follow the continuation the tool named — and this tool named none. The
header's own advice was worse than silence, because it offered a bigger preset,
which the same cap takes away again, and it offered 'l' to a caller who had
just passed 'l'.

The observed cost, 2026-09-08 (agent_001, article of 35 618 chars): the page
was fetched whole, the model saw 15 000 of it, and the third part of the
article was written from a Russian retelling on another site.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.loop import TOOL_RESULT_CHAR_CAP
from dpc_client_core.dpc_agent.tools import browser


def _ctx(tmp_path):
    # agent_root is a real path: read_file reaches past `.name` into it, and a
    # stand-in that only carries a name passes the tools that read the name and
    # fails the one this file exists to check against.
    # read_file resolves a relative read through sandbox_or_chat_file since 1928ba45; for a
    # sandbox path it is repo_path, which this stand-in mirrors.
    return SimpleNamespace(
        agent_root=tmp_path / "agent_test",
        repo_path=lambda rel: tmp_path / rel,
        sandbox_or_chat_file=lambda rel: tmp_path / rel,
        firewall=None,
    )


def _sig(html_chars=1000):
    return {"html_chars": html_chars, "document_closed": True, "js_capable": False}


# --- the file ---------------------------------------------------------------


def test_the_file_holds_the_page_and_not_the_window(tmp_path):
    """Saving after the preset cut would write the answer back to disk."""
    ctx = _ctx(tmp_path)
    text = "x" * 40000

    saved, warning = browser._save_page_markdown(ctx, "page.md", text)

    assert warning is None
    assert (tmp_path / "page.md").read_text(encoding="utf-8") == text
    assert saved.endswith("page.md")


def test_no_save_to_writes_nothing(tmp_path):
    ctx = _ctx(tmp_path)

    assert browser._save_page_markdown(ctx, None, "body") == (None, None)
    assert list(tmp_path.iterdir()) == []


def test_a_failed_write_is_reported_and_does_not_lose_the_page(tmp_path):
    """The fetch succeeded; a bad path must not turn that into an error."""
    def _boom(rel):
        raise PermissionError("read-only")

    ctx = SimpleNamespace(
        agent_root=SimpleNamespace(name="agent_test"), repo_path=_boom, firewall=None,
    )

    saved, warning = browser._save_page_markdown(ctx, "nope.md", "body")

    assert saved is None
    assert "save_to 'nope.md' failed" in warning
    assert "PermissionError" in warning


# --- what the header offers next --------------------------------------------


def test_the_header_names_the_file_when_there_is_one():
    header = browser._completeness_header(
        "http://x", _sig(), "static", None, 10000, 40000, "m",
        saved_to="/agents/a/page.md",
    )

    assert "saved: all 40000 chars written to /agents/a/page.md" in header
    assert "read_file(path, offset=, limit=)" in header
    assert "use size=" not in header


def test_it_does_not_offer_the_preset_the_caller_already_passed():
    """«use size='l' or 'f'» answered 'l' with 'l'."""
    header = browser._completeness_header(
        "http://x", _sig(), "static", None, 25000, 40000, "l",
    )

    assert "use size='f'" in header
    assert "'l' or 'f'" not in header
    assert "save_to='page.md'" in header


def test_the_largest_preset_is_offered_no_bigger_one():
    header = browser._completeness_header(
        "http://x", _sig(), "static", None, 40000, 90000, "f",
    )

    assert "use size=" not in header
    assert "save_to='page.md'" in header


def test_a_full_preset_still_warns_about_the_cap_below_it():
    """This is the case that produced the incident: nothing was cut here."""
    total = TOOL_RESULT_CHAR_CAP + 1
    header = browser._completeness_header(
        "http://x", _sig(), "static", None, total, total, "f",
    )

    assert f"preset f did not cut this: all {total} chars are here" in header
    assert f"cut again at {TOOL_RESULT_CHAR_CAP} chars" in header
    assert "save_to='page.md'" in header


def test_a_short_page_is_not_given_a_warning_it_does_not_need():
    header = browser._completeness_header(
        "http://x", _sig(), "static", None, 500, 500, "m",
    )

    assert "preset m did not cut this: all 500 chars are here" in header
    assert "save_to" not in header
    assert "cut again" not in header


# --- the rendered paths carry it too ----------------------------------------


def test_the_browser_path_answer_names_the_file():
    answer = browser._rendered_page_answer(
        "http://x", "<html></html>", "y" * 30000, "m",
        session="headed browser, no auth domain named",
        saved_to="/agents/a/page.md",
    )

    assert answer.startswith("[browse_page http://x")
    assert "saved: all 30000 chars written to /agents/a/page.md" in answer


@pytest.mark.parametrize("preset,expected_body", [("m", 10000), ("f", 30000)])
def test_saving_does_not_change_the_body_that_is_returned(preset, expected_body):
    """save_to is additive: the answer is what it always was, plus a header."""
    answer = browser._rendered_page_answer(
        "http://x", "<html></html>", "y" * 30000, preset,
        session="headed browser, no auth domain named",
        saved_to="/agents/a/page.md",
    )
    body = answer.split("]\n\n", 1)[1]

    assert len(body) == expected_body


# --- the wiring, where the ordering bug would live --------------------------


@pytest.mark.asyncio
async def test_the_anonymous_path_saves_the_page_not_the_preset_window(tmp_path, monkeypatch):
    """The save has to happen before the preset cut, and the test drives the
    real tool rather than the helper, because that ordering is the whole bug."""
    page = "z" * 40000
    monkeypatch.setattr(
        browser, "_browse_sync",
        lambda url: {
            "success": True, "text": page, "html": "<html></html>",
            "signals": _sig(), "needs_js": False,
        },
    )

    answer = await browser.browse_page(
        _ctx(tmp_path), "http://x", size="m", save_to="page.md",
    )

    assert (tmp_path / "page.md").read_text(encoding="utf-8") == page
    assert "saved: all 40000 chars written to" in answer
    assert len(answer.split("]\n\n", 1)[1]) == 10000


# --- the map of the saved file ----------------------------------------------


PAGE = (
    "# Anatomy\n\nintro text\n\n"
    "## Part 1\n\nbody one\n\n"
    "### Deeper\n\nbody two\n\n"
    "#not a heading\n\n"
    "## Part 3\n\nbody three\n"
)


def _toc_offset(toc: str, title: str) -> int:
    line = next(l for l in toc.split("\n") if l.strip().startswith(title))
    return int(line.rsplit("@", 1)[1])


def test_the_toc_offset_is_what_read_file_takes(tmp_path):
    """Checked through the tool the header names, not against the string.

    Against the string the offsets looked right while being character offsets
    handed to a reader that counts lines — found by @Zcode, 2026-09-08,
    reviewing the first version of this.
    """
    from dpc_client_core.dpc_agent.tools.core import read_file

    (tmp_path / "page.md").write_text(PAGE, encoding="utf-8")
    ctx = _ctx(tmp_path)
    toc = browser._markdown_toc(PAGE)

    for title in ("Anatomy", "Part 1", "Deeper", "Part 3"):
        got = read_file(ctx, "page.md", offset=_toc_offset(toc, title), limit=1)
        assert title in got, (title, got)
        assert got.rstrip().endswith(title), (title, got)


def test_a_hash_with_no_space_is_not_a_heading():
    assert "not a heading" not in browser._markdown_toc(PAGE)


def test_depth_is_shown_by_indent():
    lines = browser._markdown_toc(PAGE).split("\n")
    assert any(l.startswith("Anatomy") for l in lines)
    assert any(l.startswith("  Part 1") for l in lines)
    assert any(l.startswith("    Deeper") for l in lines)


def test_a_page_with_no_headings_gets_no_toc():
    assert browser._markdown_toc("just prose\n\nmore prose") == ""


def test_a_long_toc_says_how_many_it_left_out():
    text = "".join(f"# H{i}\n\ntext\n\n" for i in range(50))

    toc = browser._markdown_toc(text)

    assert toc.count("@") == browser._TOC_MAX_ENTRIES
    assert "and 10 more headings" in toc


def test_the_toc_rides_only_on_a_saved_page():
    """Offsets into a file nobody wrote would point at nothing."""
    with_file = browser._page_answer("[h]", PAGE, PAGE, "/a/page.md")
    without = browser._page_answer("[h]", PAGE, PAGE, None)

    assert "[toc — line offsets into the saved file" in with_file
    assert "toc" not in without
    assert without == f"[h]\n\n{PAGE}"


def test_the_toc_maps_the_file_and_not_the_body_that_was_cut():
    answer = browser._page_answer("[h]", PAGE, PAGE[:20], "/a/page.md")

    assert "Part 3 @" in answer
    assert answer.endswith(PAGE[:20])


# --- a failed save is not reported as a path --------------------------------


def test_a_save_failure_is_named_as_a_failure():
    header = browser._completeness_header(
        "http://x", _sig(), "static", None, 500, 500, "m",
        save_warning="save_to 'x.md' failed: PermissionError: nope",
    )

    assert "save_to 'x.md' failed" in header
    assert "saved: all" not in header


# --- browser_extract had no parameters at all -------------------------------


def test_extract_says_how_much_html_it_is_and_where_the_rest_is():
    header = browser._extract_header(500000, "/a/page.html", None)

    assert "500000 chars of HTML" in header
    assert "saved: all 500000 chars written to /a/page.html" in header


def test_extract_warns_when_the_cap_will_take_the_rest():
    header = browser._extract_header(TOOL_RESULT_CHAR_CAP + 1, None, None)

    assert f"cut at {TOOL_RESULT_CHAR_CAP} chars" in header
    assert "save_to='page.html'" in header


def test_extract_says_nothing_extra_about_a_small_page():
    header = browser._extract_header(120, None, None)

    assert header == "[browser_extract | 120 chars of HTML]"


@pytest.mark.asyncio
async def test_extract_saves_the_html_and_names_the_file(tmp_path, monkeypatch):
    """Drives the tool, not the header: a save nobody is told about is no use."""
    import asyncio

    html = "<html>" + ("h" * 40000) + "</html>"
    monkeypatch.setattr(browser, "_get_session_or_error", lambda agent_id: object())
    monkeypatch.setattr(browser, "_get_session_lock", lambda agent_id: asyncio.Lock())

    async def _run(session, action, *args):
        assert action == "extract"
        return html

    monkeypatch.setattr(browser, "_run_in_session", _run)

    answer = await browser.browser_extract(_ctx(tmp_path), save_to="page.html")

    assert (tmp_path / "page.html").read_text(encoding="utf-8") == html
    assert f"saved: all {len(html)} chars written to" in answer
    assert answer.endswith(html)


# --- the cap that fired before the operation could ---------------------------


def test_a_scroll_is_not_given_up_on_sooner_than_a_navigation():
    """15s was below Playwright's own defaults, so the harness always won the
    race and the agent read TOOL_TIMEOUT instead of the reason."""
    caps = {t.name: t.timeout_sec for t in browser.get_tools()}

    assert caps["browser_scroll"] >= caps["browser_navigate"], caps


def test_the_tool_descriptions_follow_the_cap_instead_of_quoting_it(monkeypatch):
    """A description is what the model plans against, so a stale number in it
    misleads exactly the reader it is written for — @Zcode, 2026-09-08."""
    import dpc_client_core.dpc_agent.loop as loop

    monkeypatch.setattr(loop, "TOOL_RESULT_CHAR_CAP", 4242)
    tools = {t.name: t for t in browser.get_tools()}

    assert "4242" in tools["browse_page"].schema["description"]
    extract = tools["browser_extract"].schema["parameters"]["properties"]["save_to"]
    assert "4242" in extract["description"]


# --- line endings this page did not choose ----------------------------------


CR_PAGE = "# A\rmid\n## Part B\ntail\n"
CRLF_PAGE = "# A\r\nintro\r\n## Part B\r\nbody\r\n"


@pytest.mark.parametrize("page", [CR_PAGE, CRLF_PAGE], ids=["lone-cr", "crlf"])
def test_the_toc_counts_lines_the_way_read_file_counts_them(tmp_path, page):
    """A web page brings whatever endings it likes, and a file written on one
    platform is read on another. `split("\n")` and `splitlines` disagree on a
    lone CR, which shifted every offset below it."""
    from dpc_client_core.dpc_agent.tools.core import read_file

    ctx = _ctx(tmp_path)
    # Written by the tool itself: write_text translates newlines on Windows and
    # read_text translates them back, so a test that writes the bytes by hand
    # measures a round trip production never performs.
    browser._save_page_markdown(ctx, "page.md", page)

    offset = _toc_offset(browser._markdown_toc(page), "Part B")
    got = read_file(ctx, "page.md", offset=offset, limit=1)

    assert "Part B" in got, (offset, got)


def test_a_heading_is_not_glued_to_the_next_line_by_a_cr():
    toc = browser._markdown_toc(CR_PAGE)

    assert "A @0" in toc
    assert "Amid" not in toc
