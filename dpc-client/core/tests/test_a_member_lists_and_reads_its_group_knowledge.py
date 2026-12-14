"""ADR-056 Decision 9: the local API lists a group's approved commits and reads one,
for a group this node holds, a member or not (the owner, on their own disk).
Both commands are reads: in READ_ONLY_COMMANDS, so they write no action row.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.local_api import ALLOWED_COMMANDS, READ_ONLY_COMMANDS, is_recorded_command
from dpc_client_core.managers.group_manager import GroupManager
from dpc_client_core.service import CoreService

from tests.test_leaving_or_deleting_a_group_retires_its_knowledge import (
    CREATOR, GA, GB, OTHER, THIS, hold, write_commit,
)

COMMANDS = ("list_group_knowledge", "get_group_knowledge_commit")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "dpc_home"
    home.mkdir()
    monkeypatch.setenv("DPC_HOME", str(home))
    return home


@pytest.fixture
def manager(home):
    return GroupManager(home, node_id=THIS)


def _service(manager):
    svc = CoreService.__new__(CoreService)
    svc.group_manager = manager
    svc.p2p_manager = SimpleNamespace(node_id=THIS)
    return svc


def test_both_commands_are_allowed_and_read_only():
    for command in COMMANDS:
        assert command in ALLOWED_COMMANDS
        assert command in READ_ONLY_COMMANDS and not is_recorded_command(command)


@pytest.mark.asyncio
async def test_the_list_is_newest_first_with_author_and_who_approved(manager):
    store = hold(manager, GA)
    old = write_commit(store, GA, "commit-1111", topic="harbour",
                       timestamp="2026-12-07T09:00:00+00:00", author=CREATOR,
                       approved_by=(CREATOR, THIS))
    new = write_commit(store, GA, "commit-2222", topic="dock",
                       timestamp="2026-12-08T09:00:00+00:00", author=THIS,
                       approved_by=(THIS, OTHER, CREATOR))
    # A re-rendered file holds a space instead of the T; the order must not care.
    mid = write_commit(store, GA, "commit-3333", topic="pier",
                       timestamp="2026-12-07 21:00:00+00:00")
    (store / "knowledge" / "notes.txt").write_text("not a commit", encoding="utf-8")

    result = await _service(manager).list_group_knowledge(GA)

    assert result["status"] == "success"
    assert [c["commit_id"] for c in result["commits"]] == ["commit-2222", "commit-3333", "commit-1111"]
    first = result["commits"][0]
    assert first == {"commit_id": "commit-2222", "topic": "dock",
                     "timestamp": "2026-12-08T09:00:00+00:00", "author": THIS,
                     "approved_by": [THIS, OTHER, CREATOR], "file_name": new.name,
                     "path": str(new)}
    assert result["commits"][2]["approved_by"] == [CREATOR, THIS]
    assert Path(result["commits"][1]["path"]) == mid
    assert Path(result["commits"][2]["path"]) == old


@pytest.mark.asyncio
async def test_a_group_with_no_knowledge_lists_nothing(manager):
    hold(manager, GA)
    result = await _service(manager).list_group_knowledge(GA)
    assert result["status"] == "success" and result["commits"] == []


@pytest.mark.asyncio
async def test_one_commit_is_read_without_its_frontmatter(manager):
    store = hold(manager, GA)
    path = write_commit(store, GA, "commit-1111", body="The harbour opens at six.")
    result = await _service(manager).get_group_knowledge_commit(GA, "commit-1111")
    assert result["status"] == "success"
    assert result["path"] == str(path) and result["file_name"] == path.name
    assert result["content"].startswith("# Harbour")
    assert "The harbour opens at six." in result["content"]
    assert "commit_id:" not in result["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_id", ["commit-9999", "", "commit-1111/../x", "1111", None])
async def test_a_commit_not_in_the_folder_is_not_read(manager, commit_id):
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    result = await _service(manager).get_group_knowledge_commit(GA, commit_id)
    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_another_groups_commit_is_not_read_through_this_group(manager):
    hold(manager, GA)
    store_b = hold(manager, GB, name="beta")
    write_commit(store_b, GB, "commit-2222")
    svc = _service(manager)
    assert (await svc.get_group_knowledge_commit(GA, "commit-2222"))["status"] == "error"
    assert (await svc.get_group_knowledge_commit(GB, "commit-2222"))["status"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", COMMANDS)
async def test_a_group_that_removed_this_node_is_still_listed(manager, command):
    # A creator's removal keeps the group and its knowledge here, and the owner's agents
    # still read it (Decision 4): the owner's own list does not refuse it (Anti's review).
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    manager.get_group(GA).members.remove(THIS)
    svc = _service(manager)
    args = (GA,) if command == "list_group_knowledge" else (GA, "commit-1111")
    result = await getattr(svc, command)(*args)
    assert result["status"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", COMMANDS)
async def test_a_group_this_node_does_not_hold_is_refused(manager, command):
    svc = _service(manager)
    args = (GA,) if command == "list_group_knowledge" else (GA, "commit-1111")
    assert (await getattr(svc, command)(*args))["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("group_id", ["../group-aaaaaaaaaaaa", "group-AAAAAAAAAAAA",
                                      "dpc-node-" + "d" * 32, "group-aaaaaaaaaaaa\n", "", None])
async def test_an_unsafe_group_id_is_refused(manager, command, group_id):
    hold(manager, GA)
    svc = _service(manager)
    args = (group_id,) if command == "list_group_knowledge" else (group_id, "commit-1111")
    result = await getattr(svc, command)(*args)
    assert result["status"] == "error" and "Not a group id" in result["message"]
