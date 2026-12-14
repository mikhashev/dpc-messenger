"""ADR-049 Decision 7: memory/system_prompt.shared.md, optional, replaces
memory/system_prompt.md on a turn with L5 closed; absent, the default prompt. The owner's
turns read system_prompt.md as before; the two files are alternatives, never joined.
"""
from __future__ import annotations

import json

import pytest

from dpc_client_core.dpc_agent import context as context_mod
from dpc_client_core.dpc_agent.memory import Memory
from tests.test_a_turn_that_is_not_the_owners_opens_no_private_file import world  # noqa: F401

OWN = "OWN-PROMPT-MARK"
SHARED = "SHARED-PROMPT-MARK"


def _system(world, open_layers, own=True, shared=True):
    memory_dir = world.root / "memory"
    if own:
        (memory_dir / "system_prompt.md").write_text(OWN, encoding="utf-8")
    if shared:
        (memory_dir / context_mod.SHARED_SYSTEM_PROMPT_FILE).write_text(SHARED, encoding="utf-8")
    messages, _ = context_mod.build_llm_messages(
        agent_root=world.root, memory=Memory(world.root),
        task={"id": "c", "type": "chat", "text": "hi"},
        open_layers=open_layers, active_recall_enabled=False)
    return json.dumps(messages[0], ensure_ascii=False)


@pytest.mark.parametrize("layers", [frozenset(), frozenset({"L6"}), frozenset({"L6", "EXT"})])
def test_a_closed_turn_reads_the_shared_prompt_and_not_the_owners(world, layers):
    text = _system(world, layers)
    assert SHARED in text and OWN not in text


@pytest.mark.parametrize("layers", [None, frozenset({"L5", "L6", "EXT"}), frozenset({"L5"})])
def test_a_turn_with_l5_open_reads_the_owners_prompt_and_not_the_shared_one(world, layers):
    text = _system(world, layers)
    assert OWN in text and SHARED not in text


def test_without_a_shared_prompt_a_closed_turn_takes_the_default(world):
    text = _system(world, frozenset(), shared=False)
    assert OWN not in text and SHARED not in text
    assert context_mod._default_system_prompt()[:40] in text


def test_an_empty_shared_prompt_is_the_default_too(world):
    (world.root / "memory" / context_mod.SHARED_SYSTEM_PROMPT_FILE).write_text("  \n", encoding="utf-8")
    text = _system(world, frozenset(), shared=False)
    assert OWN not in text
    assert context_mod._default_system_prompt()[:40] in text
