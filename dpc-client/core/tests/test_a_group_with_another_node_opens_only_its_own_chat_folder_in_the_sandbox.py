"""ADR-049 Decision 4: on a turn of a group with another node the agent's sandbox opens one
folder besides the turn's tool results, `chats/<conversation_id>/`, for reading and writing;
another chat's folder, the `chats/` folder itself and the rest of the sandbox stay closed. A
stranger's turn opens none of it; the owner's turn opens all of it.
"""
from __future__ import annotations

import pytest

from dpc_client_core.dpc_agent.tools.core import chat_folder, list_dir, read_file, write_file
from dpc_client_core.dpc_agent.tools.shell import _closed_shell_path
from tests.test_a_turn_that_is_not_the_owners_opens_no_private_file import (  # noqa: F401
    _refused, mixed, owner, stranger, world,
)

CHAT = "group-0a52389f2bb6"
OTHER = "group-1b63490a3cc7"


def _mixed(world, chat=CHAT):
    return mixed(world, conversation_id=chat)


def test_the_chat_folder_is_named_by_the_conversation_id(world):
    assert chat_folder(_mixed(world)) == world.root / "chats" / CHAT
    assert chat_folder(_mixed(world, chat="../escape")) is None


def test_a_mixed_group_writes_and_reads_its_own_chat_folder(world):
    ctx = _mixed(world)
    assert not write_file(ctx, f"chats/{CHAT}/report.md", "REPORT-MARK").startswith("⚠️")
    assert "REPORT-MARK" in read_file(ctx, f"chats/{CHAT}/report.md")
    assert "report.md" in list_dir(ctx, f"chats/{CHAT}")


def test_another_spelling_of_the_folder_is_its_own_only_where_case_is_ignored(world, monkeypatch):
    import ntpath
    import posixpath
    from dpc_client_core.dpc_agent.tools import core as core_mod
    ctx = _mixed(world)
    parts = ("CHATS", CHAT.upper(), "a.md")
    # Take both functions before patching: os.path IS posixpath on Linux, so the first
    # patch would otherwise replace the function the second one restores.
    case_ignored, case_kept = ntpath.normcase, posixpath.normcase
    monkeypatch.setattr("os.path.normcase", case_ignored)
    assert core_mod._in_own_chat_folder(ctx, parts) is True
    monkeypatch.setattr("os.path.normcase", case_kept)
    assert core_mod._in_own_chat_folder(ctx, parts) is False
    assert core_mod._in_own_chat_folder(ctx, ("chats", CHAT, "a.md")) is True


def test_another_chats_folder_and_the_chats_folder_itself_stay_closed(world):
    owner_ctx = owner(world, conversation_id=OTHER)
    write_file(owner_ctx, f"chats/{OTHER}/theirs.md", "THEIRS-MARK")
    ctx = _mixed(world)
    _refused(read_file(ctx, f"chats/{OTHER}/theirs.md"), "THEIRS-MARK")
    _refused(list_dir(ctx, "chats"))
    _refused(write_file(ctx, f"chats/{OTHER}/mine.md", "x"))


def test_the_refusal_names_the_chats_own_folder(world):
    answer = read_file(_mixed(world), "work/notes.txt")
    assert answer.startswith("⚠️") and f"chats/{CHAT}/" in answer


def test_a_stranger_opens_no_chat_folder(world):
    ctx = stranger(world, conversation_id=CHAT)
    _refused(write_file(ctx, f"chats/{CHAT}/x.md", "x"))
    assert not (world.root / "chats" / CHAT / "x.md").exists()


def test_the_owner_opens_every_chat_folder(world):
    ctx = owner(world, conversation_id=OTHER)
    write_file(owner(world, conversation_id=CHAT), f"chats/{CHAT}/r.md", "R-MARK")
    assert "R-MARK" in read_file(ctx, f"chats/{CHAT}/r.md")


@pytest.mark.parametrize("cwd_part,closed", [(f"chats/{CHAT}", False), (f"chats/{OTHER}", True), ("work", True)])
def test_run_shell_may_run_in_the_chat_folder_and_nowhere_else_in_the_sandbox(world, cwd_part, closed):
    cwd = world.root / cwd_part
    cwd.mkdir(parents=True, exist_ok=True)
    reason = _closed_shell_path(_mixed(world), "dir", str(cwd))
    assert bool(reason) is closed, reason
