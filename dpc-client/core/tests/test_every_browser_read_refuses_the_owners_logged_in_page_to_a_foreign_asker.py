"""Every browser tool that reads the page refuses a page logged in as the owner to a foreign asker.

browser_snapshot, browser_extract and browser_screenshot refused it (Zcode #154), but
browser_collect read the same page without a card, and browser_switch_tab moved to another tab
of the owner's window and returned its address (Zcode #71, Anti #69, 2026-12-09): the refusal
was found only where someone looked. This table names every no-card browser tool: a page read
must refuse before it touches the page, and a tool that reads nothing is named with its reason.
A new no-card browser tool fails here until someone decides which column it belongs to.
"""
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.tools import browser
from tests.test_a_foreign_turn_leaves_no_owner_window_and_cards_and_lines_say_what_they_are_about import (  # noqa: F401
    FRIEND, MIKE, _Session, _ctx, sessions,
)
from tests.test_every_registered_tool_is_flagged_or_named_in_the_no_card_table import NO_CARD

# Reads of the page: each is called with the arguments below and must refuse.
PAGE_READS = {
    "browser_snapshot": {},
    "browser_extract": {},
    "browser_screenshot": {},
    "browser_collect": {"container": "main", "item_selector": "li"},
    "browser_switch_tab": {"index": 1},
}

# No page content in the answer.
NOT_A_PAGE_READ = {
    "browser_scroll": "answers the scroll position only",
    "browser_wait_for": "answers whether a selector became visible, nothing of the page's text",
    "browser_close": "closes the window",
}

@pytest.fixture
def page_answers(sessions, monkeypatch):
    """The two new reads get a page to read when they are let through."""
    inner = browser._run_in_session

    async def _run(session, method, *args, **kwargs):
        if method == "collect":
            sessions.append(method)
            return {"items": [{"text": "a row of the page"}], "total": 1, "scrolls_done": 0,
                    "stop_reason": "list_exhausted"}
        if method == "switch_tab":
            sessions.append(method)
            return SimpleNamespace(url="https://example.com/other-tab")
        return await inner(session, method, *args, **kwargs)

    monkeypatch.setattr(browser, "_run_in_session", _run)
    return sessions


# The calls a refused read must never reach.
PAGE_METHODS = {"a11y_snapshot", "extract", "screenshot", "collect", "switch_tab",
                "detect_scrollable_containers"}


def test_every_no_card_browser_tool_is_in_exactly_one_column():
    no_card_browser = {name for name in NO_CARD if name.startswith("browser_")}
    assert no_card_browser == set(PAGE_READS) | set(NOT_A_PAGE_READ)
    assert not set(PAGE_READS) & set(NOT_A_PAGE_READ)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(PAGE_READS))
async def test_a_page_read_refuses_the_owners_logged_in_page_to_a_foreign_asker(
        tmp_path, sessions, tool):
    session = _Session()
    session._bound_on_owner_turn = True
    browser._active_browser_sessions["agent_ark"] = session
    result = await getattr(browser, tool)(_ctx(tmp_path, FRIEND), **PAGE_READS[tool])
    assert result.startswith("⚠️") and "logged in as the owner" in result, result
    assert not PAGE_METHODS & set(sessions), sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["browser_collect", "browser_switch_tab"])
async def test_the_owner_still_reads_his_own_page_with_the_new_two(tmp_path, page_answers, tool):
    session = _Session()
    session._bound_on_owner_turn = True
    browser._active_browser_sessions["agent_ark"] = session
    result = await getattr(browser, tool)(_ctx(tmp_path, MIKE), **PAGE_READS[tool])
    assert "a row of the page" in result or "other-tab" in result, result


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["browser_collect", "browser_switch_tab"])
async def test_a_page_without_the_owners_login_is_read_by_a_foreign_asker(
        tmp_path, page_answers, tool):
    browser._active_browser_sessions["agent_ark"] = _Session(etld1s=())
    result = await getattr(browser, tool)(_ctx(tmp_path, FRIEND), **PAGE_READS[tool])
    assert "a row of the page" in result or "other-tab" in result, result
