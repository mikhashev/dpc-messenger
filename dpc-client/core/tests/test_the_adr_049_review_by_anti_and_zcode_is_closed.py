"""What Anti (#127) and Zcode (#128) found in ADR-049's review-fix, skills and header commits.

- browse_page(keep_open=True) on a site with a saved jar logged in as the owner in a mixed room.
- The approval cards (click, fill, select, list_auth_domains) ran before the room's refusal.
- A late result of an earlier turn was told in a mixed room; browser_close named the site.
- list_my_skills / list_agent_skills / list_local_agents / import_skill_from_agent ignored the
  turn's skill visibility, and execute_skill's "not found" listed every skill.
- run_shell reached the owner's settings through a quoted powershell, a glued redirect, a glob
  and a cd into a chat folder; a hard link wrote the rules through a chat folder.
- An allow under nodes.<id> for an agent entry passed the check.
- create_group_chat returned no kind; the kind answer gains node_groups and own_nodes.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.agent import OWNER_TURN
from dpc_client_core.dpc_agent.tools import browser, web_auth_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.firewall import ContextFirewall
from tests.test_a_foreign_turn_leaves_no_owner_window_and_cards_and_lines_say_what_they_are_about import (  # noqa: F401
    FRIEND as FRIEND_ASKER, MIKE, _Session, sessions,
)

ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32
GID = "group-0a52389f2bb6"


def _room(tmp_path, members, asker=MIKE):
    root = tmp_path / "agent_ark"
    root.mkdir(exist_ok=True)
    group = SimpleNamespace(group_id=GID, members=list(members), is_discord_bridge=False)
    service = SimpleNamespace(group_manager=SimpleNamespace(node_id=ME, get_group=lambda gid: group))
    return ToolContext(agent_root=root, message_source="group", turn_class=OWNER_TURN,
                       open_layers=frozenset({"L5", "L6", "EXT"}), asker=asker,
                       conversation_id=GID, dpc_service=service)


# -- browser -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_keep_open_on_a_site_is_a_login_and_follows_the_room(tmp_path, sessions):
    answer = await browser.browse_page(_room(tmp_path, [ME, FRIEND]), "https://example.com/inbox",
                                       keep_open=True)
    assert answer.startswith("⚠️") and "another person's node" in answer


def test_the_card_is_not_raised_before_the_rooms_refusal(tmp_path, sessions):
    from dpc_client_core.dpc_agent.owner_approval import Refuse
    session = _Session()
    session._bound_on_owner_turn = True
    browser._active_browser_sessions["agent_ark"] = session
    checks = {e.name: e.approval_check for e in browser.get_tools()}
    ctx = _room(tmp_path, [ME, FRIEND], asker=FRIEND_ASKER)
    for name in ("browser_click", "browser_fill", "browser_select", "browser_navigate"):
        assert isinstance(checks[name](ctx, {"ref_or_selector": "@e1", "text": "x"}), Refuse), name
    assert isinstance(checks["browse_page"](ctx, {"url": "https://example.com", "keep_open": True}), Refuse)
    assert not isinstance(checks["browse_page"](ctx, {"url": "https://example.com"}), Refuse)
    auth = {e.name: e.approval_check for e in web_auth_tools.get_tools()}
    assert isinstance(auth["list_auth_domains"](ctx, {}), Refuse)


def test_in_a_personal_group_the_card_check_is_the_old_one(tmp_path, sessions):
    from dpc_client_core.dpc_agent.owner_approval import Refuse
    browser._active_browser_sessions["agent_ark"] = _Session()
    checks = {e.name: e.approval_check for e in browser.get_tools()}
    ctx = _room(tmp_path, [ME], asker=FRIEND_ASKER)
    assert not isinstance(checks["browser_navigate"](ctx, {"url": "https://example.com"}), Refuse)


@pytest.mark.asyncio
async def test_a_late_result_waits_in_a_mixed_room_and_is_told_in_a_personal_one(tmp_path, sessions):
    session = _Session()
    session._bound_on_owner_turn = True
    session._late = "LATE-MARK from the owner's earlier turn"
    session._take_late_notice = lambda: getattr(session, "_late", "")
    browser._active_browser_sessions["agent_ark"] = session
    mixed = await browser.browser_scroll(_room(tmp_path, [ME, FRIEND]))
    assert "LATE-MARK" not in mixed
    session._etld1s = set()  # an anonymous window: nothing of the owner's
    anonymous = await browser.browser_scroll(_room(tmp_path, [ME, FRIEND]))
    assert "LATE-MARK" in anonymous


def test_a_download_into_the_dpc_home_or_a_chat_folder_is_refused(tmp_path, monkeypatch):
    from dpc_client_core.dpc_agent.tools import core as core_mod
    home = tmp_path / "home"
    (home / "conversations" / "group-x").mkdir(parents=True)
    monkeypatch.setattr(core_mod, "_dpc_home", lambda: home)
    monkeypatch.setattr(core_mod, "_resolve_file_path", lambda ctx, d, require_write=False: __import__("pathlib").Path(d))
    for folder in (home, home / "conversations" / "group-x"):
        with pytest.raises(PermissionError):
            browser._resolve_download_dir(SimpleNamespace(), str(folder))
    ok = browser._resolve_download_dir(SimpleNamespace(), str(tmp_path / "downloads"))
    assert ok.is_dir()


# -- skills ------------------------------------------------------------------------------------

class _Store:
    def list_skills(self):
        return [{"name": "code-review", "description": "review code"},
                {"name": "bank-report", "description": "BANK-MARK the owner's bank report"}]

    def list_shareable_skills(self):
        return [{"name": "code-review"}]

    def list_skill_names(self):
        return ["code-review", "bank-report"]

    def load_skill_body(self, name):
        return None


def _skills_ctx(tmp_path, visibility):
    return SimpleNamespace(skill_store=_Store(), skill_visibility=visibility,
                           agent_root=tmp_path / "agent_ark", firewall=None)


@pytest.mark.parametrize("visibility,shown,hidden", [
    ("all", {"code-review", "bank-report"}, set()),
    ("shareable", {"code-review"}, {"bank-report"}),
    ("none", set(), {"code-review", "bank-report"}),
])
def test_list_my_skills_and_not_found_follow_the_turns_visibility(tmp_path, visibility, shown, hidden):
    from dpc_client_core.dpc_agent.tools.skills import _execute_skill, _list_my_skills
    listed = _list_my_skills(_skills_ctx(tmp_path, visibility))
    missing = _execute_skill(_skills_ctx(tmp_path, visibility), "no-such-skill")
    for name in shown:
        assert name in listed
    for name in hidden:
        assert name not in listed and name not in missing


@pytest.mark.parametrize("visibility", ["shareable", "none"])
def test_other_agents_and_imports_are_closed_to_a_turn_that_does_not_see_every_skill(tmp_path, visibility):
    from dpc_client_core.dpc_agent.tools.skills import (
        _import_skill_from_agent, _list_agent_skills, _list_local_agents,
    )
    ctx = _skills_ctx(tmp_path, visibility)
    assert _list_local_agents(ctx).startswith("⚠️ Not listed")
    assert _list_agent_skills(ctx, "agent_warren").startswith("⚠️ Not listed")
    assert _import_skill_from_agent(ctx, "agent_warren", "x").startswith("⚠️ Not imported")


# -- run_shell and the two files ---------------------------------------------------------------

@pytest.fixture
def owner_ctx(tmp_path, monkeypatch):
    from dpc_client_core.dpc_agent.tools import core as core_mod
    home = tmp_path / "home"
    chat = home / "conversations" / "group-0a52389f2bb6-friends"
    chat.mkdir(parents=True)
    monkeypatch.setattr(core_mod, "_dpc_home", lambda: home)
    root = tmp_path / "agent_ark"
    root.mkdir()
    ctx = ToolContext(agent_root=root, message_source="ui", turn_class=OWNER_TURN,
                      open_layers=frozenset({"L5", "L6", "EXT"}), asker=MIKE)
    return SimpleNamespace(ctx=ctx, home=home, chat=chat)


@pytest.mark.parametrize("command", [
    'powershell -c "set-content {home}\\privacy_rules.json x"',
    'cmd /c "type {home}\\privacy_rules.json"',
    "dir {home}\\privacy_rules.jso*",
    "echo x>{chat}\\settings.json",
    "cd {chat} && echo x > settings.json",
    "copy x.json {home}\\.dpc\\conversations\\g\\settings.json",
])
def test_run_shell_refuses_every_spelling_that_reaches_the_owners_settings(owner_ctx, command):
    from dpc_client_core.dpc_agent.tools.shell import _closed_shell_path
    cmd = command.format(home=owner_ctx.home, chat=owner_ctx.chat)
    assert _closed_shell_path(owner_ctx.ctx, cmd), cmd


def test_a_command_in_a_chat_folder_or_the_dpc_home_is_refused(owner_ctx):
    from dpc_client_core.dpc_agent.tools.shell import _closed_shell_path
    assert _closed_shell_path(owner_ctx.ctx, "dir", str(owner_ctx.chat))
    assert _closed_shell_path(owner_ctx.ctx, "dir", str(owner_ctx.home))


def test_an_editors_settings_json_elsewhere_is_not_refused(owner_ctx, tmp_path):
    from dpc_client_core.dpc_agent.tools.shell import _closed_shell_path
    project = tmp_path / "project"
    (project / ".vscode").mkdir(parents=True)
    assert _closed_shell_path(owner_ctx.ctx, "type .vscode\\settings.json", str(project)) == ""


def test_a_hard_link_is_not_written_through(owner_ctx, tmp_path):
    from dpc_client_core.dpc_agent.tools.core import gate_path
    rules = owner_ctx.home / "privacy_rules.json"
    rules.write_text("{}", encoding="utf-8")
    link = owner_ctx.ctx.agent_root / "rules"
    try:
        os.link(rules, link)
    except (OSError, NotImplementedError):
        pytest.skip("this file system has no hard links")
    with pytest.raises(PermissionError, match="hard link"):
        gate_path(owner_ctx.ctx, link, "wrote")
    lonely = owner_ctx.ctx.agent_root / "lonely.txt"
    lonely.write_text("x", encoding="utf-8")
    assert gate_path(owner_ctx.ctx, lonely, "wrote") == lonely


@pytest.mark.parametrize("subfolders", [0, 2])
def test_a_folder_is_never_taken_for_a_hard_link(owner_ctx, monkeypatch, subfolders):
    # Linux and macOS count a folder's `.` and each subfolder's `..` as names (st_nlink 2 + n);
    # Windows says 1, so the count is put in by hand to hold on every OS (CI, 2026-12-11).
    import stat as stat_mod
    from dpc_client_core.dpc_agent.tools import core
    from dpc_client_core.dpc_agent.tools.core import gate_path
    folder = owner_ctx.ctx.agent_root / "downloads"
    for i in range(subfolders):
        (folder / f"sub{i}").mkdir(parents=True)
    folder.mkdir(exist_ok=True)
    real = folder.stat()
    as_posix = os.stat_result((stat_mod.S_IFDIR | 0o755, real.st_ino, real.st_dev, 2 + subfolders,
                               0, 0, 0, 0, 0, 0))
    monkeypatch.setattr(type(folder), "stat", lambda self, **kw: as_posix if self == folder else os.stat(self))
    assert core._second_name_reason(folder) is None
    assert gate_path(owner_ctx.ctx, folder, "wrote") == folder
    as_file = os.stat_result((stat_mod.S_IFREG | 0o644, real.st_ino, real.st_dev, 2, 0, 0, 0, 0, 0, 0))
    monkeypatch.setattr(type(folder), "stat", lambda self, **kw: as_file if self == folder else os.stat(self))
    assert "hard link" in core._second_name_reason(folder)       # a file with two names still is


def test_an_allow_under_a_node_for_an_agent_entry_is_refused():
    ok, errors = ContextFirewall.validate_config(
        {"nodes": {FRIEND: {"memory_layers:L6": "allow"}}})
    assert not ok and any("only be 'deny'" in e for e in errors)
    ok, errors = ContextFirewall.validate_config(
        {"nodes": {FRIEND: {"memory_layers:L6": "deny", "personal.json:profile.name": "allow"}}})
    assert ok, errors


# -- the kind answer ---------------------------------------------------------------------------

def _service(group, profiles, node_groups):
    from dpc_client_core.service import CoreService
    service = CoreService.__new__(CoreService)
    service.group_manager = SimpleNamespace(node_id=ME, get_group=lambda gid: group)
    service.p2p_manager = SimpleNamespace(node_id=ME)
    service.firewall = SimpleNamespace(rules={"agent_profiles": profiles}, node_groups=node_groups)
    return service


def test_the_kind_answer_names_the_other_nodes_node_groups_and_the_shared_own_nodes(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    laptop = "dpc-node-" + "b" * 32
    group = SimpleNamespace(group_id=GID, members=[ME, laptop, FRIEND], is_discord_bridge=False,
                            agents={ME: ["agent_ark", "agent_warren"]})
    profiles = {"agent_ark": {"memory": {"own_node_group": "mine"}},
                "agent_warren": {"memory": {"own_node_group": "mine"}}}
    node_groups = {"mine": [laptop], "colleagues": [FRIEND], "_comment": "x"}
    answer = _service(group, profiles, node_groups)._group_chat_kind(GID)
    assert answer["node_groups"] == ["colleagues"] and answer["own_nodes"] == [laptop]
    profiles["agent_warren"] = {}
    answer = _service(group, profiles, node_groups)._group_chat_kind(GID)
    assert answer["own_nodes"] == [] and answer["node_groups"] == ["colleagues", "mine"]
