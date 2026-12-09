"""ADR-049 Decision 9: in a group where a node that is not one of the owner's is present, a
browser window logged in as the owner is neither read nor driven, browse_page does not log
in, and list_auth_domains does not answer, whoever asked and whatever the chat's audience mark
says (Zcode #120: before this only music followed the room).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.agent import OWNER_TURN
from dpc_client_core.dpc_agent.tools import browser
from dpc_client_core.dpc_agent.tools import web_auth_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from tests.test_a_foreign_turn_leaves_no_owner_window_and_cards_and_lines_say_what_they_are_about import (  # noqa: F401
    MIKE, _Session, sessions,
)

ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32
GID = "group-0a52389f2bb6"


def _room_ctx(tmp_path, members):
    root = tmp_path / "agent_ark"
    root.mkdir(exist_ok=True)
    group = SimpleNamespace(group_id=GID, members=list(members), is_discord_bridge=False)
    service = SimpleNamespace(group_manager=SimpleNamespace(node_id=ME, get_group=lambda gid: group))
    # turn_class OWNER_TURN: a mixed group marked `private`, the owner asking.
    return ToolContext(agent_root=root, message_source="group", turn_class=OWNER_TURN,
                       open_layers=frozenset({"L5", "L6", "EXT"}), asker=MIKE,
                       conversation_id=GID, dpc_service=service)


def _logged_in():
    session = _Session()
    session._bound_on_owner_turn = True
    browser._active_browser_sessions["agent_ark"] = session
    return session


READS = {"browser_snapshot": {}, "browser_extract": {}, "browser_screenshot": {},
         "browser_collect": {"container": "main", "item_selector": "li"},
         "browser_switch_tab": {"index": 1}}
ACTIONS = {"browser_navigate": {"url": "https://example.com/other"},
           "browser_click": {"ref_or_selector": "@e1"},
           "browser_fill": {"ref_or_selector": "@e1", "text": "x"},
           "browser_select": {"ref_or_selector": "@e1", "value": "x"},
           "browser_scroll": {}, "browser_wait_for": {"ref_or_selector": "@e1"},
           "browser_download": {"ref_or_selector": "@e1"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted({**READS, **ACTIONS}))
async def test_the_owners_own_request_in_a_mixed_room_touches_no_logged_in_page(tmp_path, sessions, tool):
    _logged_in()
    args = {**READS, **ACTIONS}[tool]
    result = await getattr(browser, tool)(_room_ctx(tmp_path, [ME, FRIEND]), **args)
    assert result.startswith("⚠️") and "another person's node" in result, result
    assert not {"a11y_snapshot", "extract", "screenshot", "collect", "switch_tab", "navigate",
                "click", "fill", "select", "scroll", "wait_for", "download"} & set(sessions)


@pytest.mark.asyncio
async def test_a_personal_group_and_an_anonymous_window_are_not_refused(tmp_path, sessions):
    _logged_in()
    personal = await browser.browser_snapshot(_room_ctx(tmp_path, [ME]))
    assert "another person's node" not in personal
    browser._active_browser_sessions["agent_ark"] = _Session(etld1s=())
    anonymous = await browser.browser_extract(_room_ctx(tmp_path, [ME, FRIEND]))
    assert "another person's node" not in anonymous


@pytest.mark.asyncio
async def test_browse_page_does_not_log_in_in_a_mixed_room(tmp_path):
    result = await browser.browse_page(_room_ctx(tmp_path, [ME, FRIEND]), "https://example.com/inbox",
                                       use_auth="example.com")
    assert result.startswith("⚠️") and "another person's node" in result


@pytest.mark.asyncio
async def test_list_auth_domains_does_not_answer_in_a_mixed_room(tmp_path):
    result = await web_auth_tools.list_auth_domains(_room_ctx(tmp_path, [ME, FRIEND]))
    assert result.startswith("⚠️") and "another person's node" in result


@pytest.mark.asyncio
async def test_list_auth_domains_answers_in_a_personal_group(tmp_path, monkeypatch):
    from dpc_client_core import web_auth
    monkeypatch.setattr(web_auth, "list_domains", lambda agent_id: [])
    result = await web_auth_tools.list_auth_domains(_room_ctx(tmp_path, [ME]))
    assert "another person's node" not in result
