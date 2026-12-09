"""ADR-056 slice B, the read side: a group's approved knowledge is read by that group's
turns and by the owner's turns for the agents the group lists, and by nobody else.

Rows are keyed `group/<group_id>/<file>` and labelled `group`; every row filter asks one
predicate (active_recall.may_see_row), and a turn's open groups come from Decision 4
(group_knowledge.readable_groups), computed once per turn by DpcAgent.open_groups.
"""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import agent as agent_mod
from dpc_client_core.dpc_agent import context as context_mod
from dpc_client_core.dpc_agent import retrieval as retrieval_mod
from dpc_client_core.dpc_agent.agent import (ALL_MEMORY_LAYERS, OTHER_NODE_TURN, OWNER_TURN,
                                             STRANGER_TURN, DpcAgent)
from dpc_client_core.dpc_agent.context import strip_closed_layers
from dpc_client_core.dpc_agent.index_keys import GROUP_LAYER, group_key
from dpc_client_core.dpc_agent.indexing_pipeline import document_meta
from dpc_client_core.dpc_agent.memory import Memory
from dpc_client_core.dpc_agent.retrieval.base import TextAddItem
from dpc_client_core.dpc_agent.tools.core import memory_search, read_file, write_file
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.firewall import ContextFirewall

PROFILE = "agent_x"
THIS = "dpc-node-" + "a" * 32
OTHER = "dpc-node-" + "c" * 32
THIRD = "dpc-node-" + "d" * 32
QUERY = "harbour inventory ledger"
MIXED_MARK = "MIXED-GROUP-MARK-4e1"
OTHER_MARK = "OTHER-GROUP-MARK-9b2"
SOLO_MARK = "SOLO-GROUP-MARK-7c3"
SHARED_MARK = "SHARED-L6-MARK-2d8"

MIXED, SECOND, SOLO, BRIDGE = "group-mixed", "group-second", "group-solo", "group-bridge"


class _Groups:
    """The group manager the turn class is read from (members, Discord flag)."""

    def __init__(self, metas):
        self.node_id = THIS
        self._g = {m["group_id"]: SimpleNamespace(
            group_id=m["group_id"], name=m["group_id"], members=list(m["members"]),
            is_discord_bridge=bool(m.get("is_discord_bridge"))) for m in metas}

    def get_group(self, gid):
        return self._g.get(gid)

    def get_all_groups(self):
        return list(self._g.values())


def _write_group(home, gid, members, agents, mark, discord=False, topic="harbour"):
    store = home / "conversations" / gid
    (store / "knowledge").mkdir(parents=True)
    meta = {"group_id": gid, "members": list(members), "agents": agents,
            "is_discord_bridge": discord, "version": 1}
    (store / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    path = None
    if mark:
        path = store / "knowledge" / f"{topic}_commit-{gid[-4:]}.md"
        path.write_text(f"---\ntopic: {topic}\nconversation_id: {gid}\n---\n"
                        f"# Harbour decisions\n{QUERY} {mark}\n", encoding="utf-8")
    return meta, path


def _rules(tmp_path, memory=None, profile_extra=None):
    rules = tmp_path / "privacy_rules.json"
    rules.write_text(json.dumps({
        "dpc_agent": {"enabled": True},
        "agent_profiles": {PROFILE: {
            "human_knowledge_access": True,
            "memory": {"enabled": True, "active_recall": True, **(memory or {})},
            **(profile_extra or {}),
        }},
    }), encoding="utf-8")
    return ContextFirewall(rules)


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home" / ".dpc"
    home.mkdir(parents=True)
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home.parent))
    monkeypatch.setenv("DPC_HOME", str(home))
    root = home / "agents" / PROFILE
    (root / "knowledge").mkdir(parents=True)
    Memory(root).ensure_files()
    listed = {THIS: [PROFILE]}
    metas, files = [], {}
    for gid, members, mark, discord in ((MIXED, [THIS, OTHER], MIXED_MARK, False),
                                        (SECOND, [THIS, THIRD], OTHER_MARK, False),
                                        (SOLO, [THIS], SOLO_MARK, False),
                                        (BRIDGE, [THIS, OTHER], None, True)):
        meta, path = _write_group(home, gid, members, listed, mark, discord)
        metas.append(meta)
        files[gid] = path
    shared = home / "knowledge" / "shared-note.md"
    shared.parent.mkdir(parents=True)
    shared.write_text(f"# Shared Note\n{QUERY} {SHARED_MARK}", encoding="utf-8")
    return SimpleNamespace(root=root, home=home, tmp=tmp_path, metas=metas, files=files,
                           shared=shared)


def _index(w):
    """Text rows as the writers make them: the group key and label, and one L6 row."""
    backend = retrieval_mod.make_backend_for_agent(w.root, dimensions=8)
    items = []
    for gid, path in w.files.items():
        if path is None:
            continue
        doc_text, meta = document_meta(group_key(gid, path.name), path,
                                       path.read_text(encoding="utf-8"), GROUP_LAYER)
        items.append(TextAddItem(text=doc_text, meta=meta))
    doc_text, meta = document_meta("L6/shared-note.md", w.shared,
                                   w.shared.read_text(encoding="utf-8"), "L6")
    items.append(TextAddItem(text=doc_text, meta=meta))
    backend.text.add(items)
    backend.text.save()


def _agent(w, firewall):
    agent = DpcAgent.__new__(DpcAgent)
    agent.agent_root = w.root
    agent.memory = Memory(w.root)
    agent.skill_store = agent._embedding_provider = None
    agent._firewall = firewall
    agent._firewall_profile = PROFILE
    agent._service = SimpleNamespace(group_manager=_Groups(w.metas))
    agent._get_allowed_tools = lambda **kw: set()
    agent._runtime_billing_model = lambda: None
    agent._provider_facts = lambda: {}
    return agent


class _PromptBuilt(Exception):
    pass


async def _tail(w, monkeypatch, agent, source, conversation_id):
    real_build = context_mod.build_llm_messages
    real_backend = retrieval_mod.make_backend_for_agent
    seen = {}

    def _build(**kwargs):
        _messages, cap = real_build(**kwargs)
        seen["tail"] = cap.get("turn_context") or ""
        raise _PromptBuilt

    monkeypatch.setattr(agent_mod, "build_llm_messages", _build)
    monkeypatch.setattr(retrieval_mod, "make_backend_for_agent",
                        lambda root, **kw: real_backend(root, dimensions=8))
    monkeypatch.setattr(context_mod, "_get_knowledge_graph", lambda root: None)
    with pytest.raises(_PromptBuilt):
        await agent.process(QUERY, conversation_id, message_source=source)
    return seen["tail"]


def _search(w, monkeypatch, fw, source, conversation_id):
    real_backend = retrieval_mod.make_backend_for_agent
    monkeypatch.setattr(retrieval_mod, "make_backend_for_agent",
                        lambda root, **kw: real_backend(root, dimensions=8))
    agent = _agent(w, fw)
    cls, layers = agent.turn_audience(source, conversation_id)
    ctx = ToolContext(agent_root=w.root, firewall=fw, message_source=source, turn_class=cls,
                      open_layers=layers,
                      open_groups=agent.open_groups(source, conversation_id))
    ctx._agent = agent
    return memory_search(ctx, QUERY)


# -- a mixed group finds its own knowledge with ADR-048's defaults -------------


@pytest.mark.asyncio
async def test_a_mixed_group_with_human_knowledge_access_off_finds_its_row_by_recall_and_search(
        world, monkeypatch, tmp_path):
    # L6 marked shared, so a layer is open; the shared-knowledge gate is shut. The group
    # row is labelled `group`, not L6, so that gate does not take it; the L6 row goes.
    _index(world)
    fw = _rules(tmp_path, memory={"layer_audience": {"L6": "shared"}},
                profile_extra={"human_knowledge_access": False})
    tail = await _tail(world, monkeypatch, _agent(world, fw), "group", MIXED)
    assert MIXED_MARK in tail and f"[group] group/{MIXED}/" in tail, tail
    assert SHARED_MARK not in tail
    found = _search(world, monkeypatch, fw, "group", MIXED)
    assert f"group/{MIXED}/" in found and "L6/shared-note.md" not in found, found
    assert str(world.files[MIXED]) in found  # its address is the file itself


@pytest.mark.asyncio
async def test_a_mixed_group_with_no_layer_open_finds_its_row_by_recall_and_search(
        world, monkeypatch, tmp_path):
    # Default marks: no memory layer is open to a group with another node. Recall used to
    # be switched off and memory_search to refuse before any index opened.
    _index(world)
    fw = _rules(tmp_path)
    tail = await _tail(world, monkeypatch, _agent(world, fw), "group", MIXED)
    assert MIXED_MARK in tail, tail
    assert SHARED_MARK not in tail and OTHER_MARK not in tail and SOLO_MARK not in tail
    found = _search(world, monkeypatch, fw, "group", MIXED)
    assert not found.startswith("memory_search answers only the owner"), found
    assert f"group/{MIXED}/" in found and "L6/shared-note.md" not in found, found
    assert "group 1" in found  # the header counts this group's rows only


@pytest.mark.asyncio
async def test_a_one_node_group_classed_owner_sees_only_its_own_group_s_row(
        world, monkeypatch, tmp_path):
    _index(world)
    agent = _agent(world, _rules(tmp_path))
    assert agent.turn_audience("group", SOLO)[0] == OWNER_TURN
    tail = await _tail(world, monkeypatch, agent, "group", SOLO)
    assert SOLO_MARK in tail, tail
    assert MIXED_MARK not in tail and OTHER_MARK not in tail


@pytest.mark.asyncio
@pytest.mark.parametrize("source, conversation_id", [
    ("group", SECOND),          # a second mixed group
    ("group", BRIDGE),          # a Discord bridge, though this node is a member
    ("telegram", "telegram-5"),  # a stranger
    ("discord", "discord-1"),
])
async def test_another_group_a_discord_bridge_and_a_stranger_do_not_see_the_row(
        source, conversation_id, world, monkeypatch, tmp_path):
    _index(world)
    fw = _rules(tmp_path)
    tail = await _tail(world, monkeypatch, _agent(world, fw), source, conversation_id)
    assert MIXED_MARK not in tail and f"group/{MIXED}/" not in tail, tail
    assert MIXED not in _agent(world, fw).open_groups(source, conversation_id)


@pytest.mark.asyncio
async def test_the_owner_s_one_to_one_sees_it_and_not_with_include_group_knowledge_false(
        world, monkeypatch, tmp_path):
    _index(world)
    tail = await _tail(world, monkeypatch, _agent(world, _rules(tmp_path)), "ui", PROFILE)
    assert MIXED_MARK in tail, tail
    off = _rules(tmp_path, memory={"include_group_knowledge": False})
    tail_off = await _tail(world, monkeypatch, _agent(world, off), "ui", PROFILE)
    assert MIXED_MARK not in tail_off and f"[group]" not in tail_off, tail_off
    assert SHARED_MARK in tail_off  # the owner's layers are untouched by the flag
    assert _search(world, monkeypatch, off, "ui", PROFILE).count("group/") == 0


def test_the_owner_s_doors_see_only_groups_that_list_the_agent_under_this_node(world, tmp_path):
    _write_group(world.home, "group-unlisted", [THIS, OTHER], {THIS: ["agent_other"]}, "X")
    _write_group(world.home, "group-elsewhere", [THIS, OTHER], {OTHER: [PROFILE]}, "Y")
    groups = _agent(world, _rules(tmp_path)).open_groups("telegram_owner", None)
    assert groups == frozenset({MIXED, SECOND, SOLO, BRIDGE})


def test_a_group_turn_needs_this_node_among_the_members(world, tmp_path):
    # The owner's doors do not ask for members (a copy left by a group he left); a group
    # turn does.
    _write_group(world.home, "group-left", [OTHER, THIRD], {THIS: [PROFILE]}, "Z")
    agent = _agent(world, _rules(tmp_path))
    assert agent.open_groups("group", "group-left") == frozenset()
    assert "group-left" in agent.open_groups("ui", PROFILE)


@pytest.mark.asyncio
async def test_the_same_topic_in_two_groups_is_found_each_in_its_own_group(
        world, monkeypatch, tmp_path):
    _index(world)
    fw = _rules(tmp_path)
    assert world.files[MIXED].name.split("_")[0] == world.files[SECOND].name.split("_")[0]
    in_mixed = await _tail(world, monkeypatch, _agent(world, fw), "group", MIXED)
    in_second = await _tail(world, monkeypatch, _agent(world, fw), "group", SECOND)
    assert MIXED_MARK in in_mixed and OTHER_MARK not in in_mixed
    assert OTHER_MARK in in_second and MIXED_MARK not in in_second


# -- files ---------------------------------------------------------------------


def _ctx(w, fw, source, conversation_id):
    agent = _agent(w, fw)
    cls, layers = agent.turn_audience(source, conversation_id)
    ctx = ToolContext(agent_root=w.root, firewall=fw, message_source=source, turn_class=cls,
                      open_layers=layers, open_groups=agent.open_groups(source, conversation_id))
    ctx._agent = agent
    return ctx


def test_read_file_opens_the_group_file_in_its_group_and_refuses_it_from_another(world, tmp_path):
    fw = _rules(tmp_path)
    path = str(world.files[MIXED])
    assert MIXED_MARK in read_file(_ctx(world, fw, "group", MIXED), path)
    refused = read_file(_ctx(world, fw, "group", SECOND), path)
    assert refused.startswith("⚠️ Access denied") and MIXED_MARK not in refused, refused
    # A one-node group is the owner's class and still reads no other group's file.
    refused_solo = read_file(_ctx(world, fw, "group", SOLO), path)
    assert refused_solo.startswith("⚠️ Access denied"), refused_solo
    # Its own group's metadata.json is not knowledge and stays closed to the group turn.
    meta = read_file(_ctx(world, fw, "group", MIXED),
                     str(world.home / "conversations" / MIXED / "metadata.json"))
    assert meta.startswith("⚠️"), meta


def test_write_file_is_refused_in_a_group_knowledge_folder_even_with_a_write_grant(world, tmp_path):
    fw = _rules(tmp_path, profile_extra={"sandbox_extensions": {
        "read_write": [str(world.home)], "extended_write_enabled": True}})
    owner = _ctx(world, fw, "ui", PROFILE)
    target = world.home / "conversations" / MIXED / "knowledge" / "forged_commit-x.md"
    answer = write_file(owner, str(target), "forged")
    assert answer.startswith("⚠️") and "knowledge folder" in answer, answer
    assert not target.exists()
    # The neighbour: the same grant still writes elsewhere under the home.
    elsewhere = world.home / "notes" / "plain.md"
    assert not write_file(owner, str(elsewhere), "ok").startswith("⚠️")
    assert elsewhere.read_text(encoding="utf-8") == "ok"


def test_a_git_write_reaching_a_group_knowledge_folder_is_refused(world, tmp_path):
    from dpc_client_core.dpc_agent.tools.git import _closed_git_write
    owner = _ctx(world, _rules(tmp_path), "ui", PROFILE)
    knowledge = world.home / "conversations" / MIXED / "knowledge"
    for repo in (knowledge, knowledge.parent, world.home):
        assert "group's knowledge folder" in (_closed_git_write(owner, ".", str(repo)) or ""), repo
    assert _closed_git_write(owner, ".", str(world.tmp / "some-project")) is None


def test_run_shell_names_another_group_s_folder_as_closed(world, tmp_path, monkeypatch):
    from dpc_client_core.dpc_agent.tools import shell
    fw = _rules(tmp_path)
    own = world.files[MIXED]
    other = world.files[SECOND]
    in_mixed = _ctx(world, fw, "group", MIXED)
    # Outside the agent root: a mixed room opens nothing in it (ADR-048 Amendment 1).
    cwd = tmp_path / "cwd-outside"
    cwd.mkdir()
    assert "group knowledge" in shell._closed_shell_path(in_mixed, f'type "{other}"', str(cwd))
    # Its own group's folder too: a command cannot be told a read from a write, and
    # agents never write there (Decision 7); read_file reads it (Anti's review).
    assert "read_file" in shell._closed_shell_path(in_mixed, f'type "{own}"', str(cwd))
    # An owner-class one-node group turn is gated too.
    assert "group knowledge" in shell._closed_shell_path(_ctx(world, fw, "group", SOLO),
                                                         f'type "{own}"')


# -- replayed tails ------------------------------------------------------------


def _tail_with(tag, gid):
    return ("\n\n<turn_context>\nActive Recall\n--- ACTIVE RECALL ---\nIf a recalled file ...\n"
            f"[{tag}] group/{gid}/harbour_commit-1.md: Harbour — call read_file(\"/x\")\n"
            "    GROUP-TAIL-MARK\n--- END RECALL ---\n\n\n## Runtime context\n\n{}\n</turn_context>")


@pytest.mark.parametrize("tag", ["group", "GROUP"])
@pytest.mark.parametrize("layers", [frozenset(), ALL_MEMORY_LAYERS])
def test_strip_closed_layers_keeps_a_group_block_in_its_group_and_strips_it_elsewhere(tag, layers):
    tail = _tail_with(tag, MIXED)
    assert strip_closed_layers(tail, layers, frozenset({MIXED})) == tail
    out = strip_closed_layers(tail, layers, frozenset({SECOND}))
    assert "GROUP-TAIL-MARK" not in out and "## Runtime context" in out
    assert "GROUP-TAIL-MARK" not in strip_closed_layers(tail, layers, None)


@pytest.mark.parametrize("key", ["L6/notes.md", "e:entity_with_no_layer_prefix", "old_style_key.md"])
def test_an_owner_s_tail_with_no_group_block_is_replayed_byte_for_byte(key):
    # Stripping now runs on the owner's turn too (a group may be closed there); a key
    # of any other shape must not be cut by it, or the owner's KV prefix goes cold.
    tail = ("\n\n<turn_context>\nActive Recall\n--- ACTIVE RECALL ---\nIf a recalled file ...\n"
            f"[L7] {key}: Note — call read_file(\"/x\")\n"
            "    OWNER-TAIL-MARK\n--- END RECALL ---\n\n\n## Runtime context\n\n{}\n</turn_context>")
    assert strip_closed_layers(tail, ALL_MEMORY_LAYERS, frozenset()) == tail
    assert strip_closed_layers(tail, ALL_MEMORY_LAYERS, None) == tail


def test_a_mixed_group_s_tail_still_loses_a_closed_layer_block():
    tail = ("\n\n<turn_context>\nActive Recall\n--- ACTIVE RECALL ---\nIf a recalled file ...\n"
            "[L6] L6/notes.md: Note — call read_file(\"/x\")\n"
            "    PRIVATE-TAIL-MARK\n--- END RECALL ---\n\n\n## Runtime context\n\n{}\n</turn_context>")
    out = strip_closed_layers(tail, frozenset(), frozenset({MIXED}))
    assert "PRIVATE-TAIL-MARK" not in out and "## Runtime context" in out


def test_the_builder_strips_a_group_tail_on_the_owner_s_turn_once_the_group_is_closed(world):
    history = [{"id": "m1", "role": "user", "content": "earlier", "msg_index": 1},
               {"id": "m2", "role": "assistant", "content": "answer", "msg_index": 2}]

    def _replayed(groups):
        messages, _ = context_mod.build_llm_messages(
            agent_root=world.root, memory=Memory(world.root), task={"id": PROFILE, "text": "q"},
            conversation_history=history, sent_annotations={"m1": _tail_with("group", MIXED)},
            recall_results=[], open_layers=ALL_MEMORY_LAYERS, open_groups=groups)
        return next(m["content"] for m in messages if m["role"] == "user" and "earlier" in m["content"])

    assert "GROUP-TAIL-MARK" in _replayed(frozenset({MIXED}))
    assert "GROUP-TAIL-MARK" not in _replayed(frozenset())


# -- the predicate itself ------------------------------------------------------


def test_the_predicate_asks_decision_4_for_a_group_row_and_the_layer_rule_otherwise():
    from dpc_client_core.dpc_agent.active_recall import (hint_address, in_open_layers,
                                                         is_shared_layer, may_see_row,
                                                         unreadable_action)
    row = {"source_file": group_key(MIXED, "a.md"), "source_layer": GROUP_LAYER,
           "source_path": "/g/a.md"}
    graph_hit = {"source_file": group_key(MIXED, "a.md"), "source_layer": "L7"}
    l6 = {"source_file": "L6/b.md", "source_layer": "L6", "source_path": "/k/b.md"}
    assert may_see_row(row, frozenset(), frozenset({MIXED}))
    assert may_see_row(graph_hit, frozenset(), frozenset({MIXED}))
    assert not may_see_row(row, ALL_MEMORY_LAYERS, frozenset({SECOND}))
    assert not may_see_row(row, ALL_MEMORY_LAYERS, None)
    assert not in_open_layers(row, ALL_MEMORY_LAYERS)  # no layer opens a group row
    assert may_see_row(l6, ALL_MEMORY_LAYERS, None) and not may_see_row(l6, frozenset(), None)
    assert not is_shared_layer(row)
    # Its address is its file, whatever the extended and shared-knowledge gates say.
    assert hint_address(row, extended_read_enabled=False, shared_knowledge_enabled=False) == "/g/a.md"
    assert "extended path" not in unreadable_action(row)
    assert "shared knowledge" not in unreadable_action(row)
