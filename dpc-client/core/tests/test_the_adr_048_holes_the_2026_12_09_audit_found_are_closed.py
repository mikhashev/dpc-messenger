"""The channels Anti (#69, code) and Zcode (#71, executed) found past the ADR-048 boundary.

- git_log / git_diff put `path` on the command line without `--`, so `path="--all"` or a
  revision range passed the closed-layer check, which judged it as a file name; a ref, a
  remote or a file starting with `-` is an option to git too (`--output=` writes a file).
- chat_history handed the thinking and tool calls of earlier turns, which stay on the owner's
  node, to a turn another node asked for.
- The deferred tasks of every chat went into the Runtime context of a group turn.
- memory/system_prompt.md, L5 by ADR-048 Decision 1, was loaded before the L5 check.
- skills/ was open to read_file while execute_skill asked the owner (closed since
  ADR-048 Amendment 1; pinned here).
"""
from __future__ import annotations

import json
import types

import pytest

from dpc_client_core.dpc_agent import context as context_mod
from dpc_client_core.dpc_agent.tools import git as git_mod
from dpc_client_core.dpc_agent.tools.core import chat_history, read_file
from tests.test_a_turn_that_is_not_the_owners_opens_no_private_file import (  # noqa: F401
    _refused, mixed, owner, stranger, world,
)


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def _git(*a, **kw):
        calls.append(a)
        return {"success": True, "output": "ok"}

    monkeypatch.setattr(git_mod, "_run_git", _git)
    monkeypatch.setattr(git_mod, "_run_git_external", _git)
    return calls


# -- git: an option is not a name ---------------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda c: git_mod.git_log(c, "--all"),
    lambda c: git_mod.git_log(c, ".", branch="--output=x.txt"),
    lambda c: git_mod.git_diff(c, "--output=x.txt"),
    lambda c: git_mod.git_add(c, ["-A"]),
    lambda c: git_mod.git_checkout(c, "--orphan"),
    lambda c: git_mod.git_merge(c, "--abort"),
    lambda c: git_mod.git_tag(c, "-d"),
    lambda c: git_mod.git_reset(c, ref="--hard"),
    lambda c: git_mod.git_push(c, "C:/repo", remote="--upload-pack=x"),
])
def test_a_word_starting_with_a_dash_is_refused_before_git_runs_even_for_the_owner(world, ran, call):
    answer = call(owner(world))
    assert answer.startswith("⚠️ Not run:") and "option" in answer, answer
    assert ran == []


def test_a_path_goes_after_a_double_dash_so_a_revision_range_is_a_file_name(world, ran):
    git_mod.git_log(owner(world), "@~5..@")
    git_mod.git_diff(owner(world), "@~5..@")
    git_mod.git_add(owner(world), ["my-notes.txt"])
    for args in (call[1] for call in ran):
        assert "--" in args, args
    assert ran[0][1][-2:] == ["--", "@~5..@"]
    assert ran[2][1] == ["add", "--", "my-notes.txt"]  # a dash inside a name is a name


# -- chat_history: the internals stay on the owner's node ---------------------------------------

def _with_history(ctx):
    ctx.conversation_monitor = types.SimpleNamespace(message_history=[
        {"role": "user", "content": "hi", "sender_name": "Mike"},
        {"role": "assistant", "content": "hello", "sender_name": "Warren",
         "thinking": "THINKING-MARK", "streaming_raw": "RAW-MARK"},
    ])
    return ctx


@pytest.mark.parametrize("flags", [{"include_internals": True}, {"include_tool_calls": True}])
def test_chat_history_refuses_the_internals_to_a_turn_that_is_not_the_owners(world, flags):
    for ctx in (mixed(world), stranger(world)):
        answer = chat_history(_with_history(ctx), **flags)
        assert answer.startswith("⚠️ Not read:") and "THINKING-MARK" not in answer


def test_chat_history_still_reads_the_text_to_such_a_turn_and_everything_to_the_owner(world):
    plain = chat_history(_with_history(mixed(world)))
    assert "hello" in plain and "THINKING-MARK" not in plain
    assert "THINKING-MARK" in chat_history(_with_history(owner(world)), include_internals=True)


# -- the deferred tasks of other chats ----------------------------------------------------------

def _queue(root, *tasks):
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "task_queue.json").write_text(json.dumps({"tasks": [
        {"id": tid, "status": "pending", "task_type": "reminder", "scheduled_at": "2026-12-10",
         "data": {"text": text, **({"_reply_conversation_id": conv} if conv else {})}}
        for tid, conv, text in tasks]}), encoding="utf-8")


def test_a_group_turn_sees_only_the_wake_ups_of_its_own_chat(tmp_path):
    _queue(tmp_path, ("t1", "agent_x", "PRIVATE-REMINDER"), ("t2", "group-a", "GROUP-A-TASK"),
           ("t3", None, "NO-CHAT-TASK"), ("t4", "group-b", "GROUP-B-TASK"))
    group_turn = context_mod._build_runtime_section(tmp_path, {"id": "group-a"}, owner_turn=False)
    assert "GROUP-A-TASK" in group_turn
    for other in ("PRIVATE-REMINDER", "NO-CHAT-TASK", "GROUP-B-TASK"):
        assert other not in group_turn
    owner_turn = context_mod._build_runtime_section(tmp_path, {"id": "agent_x"})
    for every in ("PRIVATE-REMINDER", "GROUP-A-TASK", "NO-CHAT-TASK", "GROUP-B-TASK"):
        assert every in owner_turn


def test_a_group_turn_with_no_wake_up_of_its_own_gets_no_deferred_block(tmp_path):
    _queue(tmp_path, ("t1", "agent_x", "PRIVATE-REMINDER"))
    text = context_mod._build_runtime_section(tmp_path, {"id": "group-a"}, owner_turn=False)
    assert "deferred_tasks" not in text and "PRIVATE-REMINDER" not in text


# -- memory/system_prompt.md is L5 --------------------------------------------------------------

def _system_text(world, open_layers):
    from dpc_client_core.dpc_agent.memory import Memory
    (world.root / "memory" / "system_prompt.md").write_text("OWN-PROMPT-MARK", encoding="utf-8")
    messages, _ = context_mod.build_llm_messages(
        agent_root=world.root, memory=Memory(world.root), task={"id": "c", "type": "chat",
                                                                "text": "hi"},
        open_layers=open_layers, active_recall_enabled=False)
    return json.dumps(messages[0], ensure_ascii=False)


@pytest.mark.parametrize("layers", [frozenset(), frozenset({"L6"}), frozenset({"L6", "EXT"})])
def test_a_turn_with_l5_closed_takes_the_default_prompt(world, layers):
    assert "OWN-PROMPT-MARK" not in _system_text(world, layers)


@pytest.mark.parametrize("layers", [None, frozenset({"L5", "L6", "EXT"}), frozenset({"L5"})])
def test_a_turn_with_l5_open_takes_the_agents_own_prompt(world, layers):
    assert "OWN-PROMPT-MARK" in _system_text(world, layers)


# -- skills/ ------------------------------------------------------------------------------------

def test_a_skill_file_is_closed_to_a_mixed_group_and_open_to_the_owner(world):
    skill = world.root / "skills" / "bank-report" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("SKILL-MARK", encoding="utf-8")
    _refused(read_file(mixed(world), "skills/bank-report/SKILL.md"), "SKILL-MARK")
    assert "SKILL-MARK" in read_file(owner(world), "skills/bank-report/SKILL.md")
