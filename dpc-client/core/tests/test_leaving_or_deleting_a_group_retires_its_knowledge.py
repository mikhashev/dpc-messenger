"""ADR-056 Decision 8, leaving or deletion: before group_manager removes a group's
folder (leave, delete, a creator's GROUP_DELETE), the folder's knowledge/ is moved to
a retired `<store>.retired-<date>` folder, which no agent reads, and the group's rows
leave the indexes of the agents the group lists under this node.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dpc_client_core import conversation_paths
from dpc_client_core.dpc_agent import group_knowledge
from dpc_client_core.dpc_agent.index_keys import group_key
from dpc_client_core.dpc_agent.index_writer import writer_for
from dpc_client_core.managers.group_manager import GroupManager, GroupMetadata

THIS = "dpc-node-" + "a" * 32
CREATOR = "dpc-node-" + "c" * 32
OTHER = "dpc-node-" + "d" * 32
AGENT = "agent_g"
GA = "group-aaaaaaaaaaaa"
GB = "group-bbbbbbbbbbbb"
MARK_A = "GROUP-A-ROW-MARK-91c"
MARK_B = "GROUP-B-ROW-MARK-3e4"


def commit_text(group_id, commit_id, topic="harbour", timestamp="2026-12-08T10:00:00+00:00",
                author=THIS, approved_by=(THIS,), body="body"):
    approved = "".join(f"  - {a}\n" for a in approved_by)
    return (
        "---\n# Commit Identification\n"
        f"topic: {topic}\ncommit_id: {commit_id}\n\n# Metadata\n"
        f"timestamp: {timestamp}\nversion: 1\nauthor: {author}\n"
        f"conversation_id: \"{group_id}\"\n\n# Consensus Tracking\n"
        f"participants:\n{approved}approved_by:\n{approved}rejected_by:\n  []\n"
        "consensus: unanimous\n---\n\n"
        f"# {topic.title()}\n\n{body}\n"
    )


def write_commit(store: Path, group_id, commit_id, **kw) -> Path:
    folder = store / "knowledge"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{kw.get('topic', 'harbour')}_{commit_id}.md"
    path.write_text(commit_text(group_id, commit_id, **kw), encoding="utf-8")
    return path


def hold(manager: GroupManager, group_id, name="work", created_by=CREATOR,
         agents=None) -> Path:
    """A group this node holds, saved to its folder with a history beside it."""
    manager._groups[group_id] = GroupMetadata(
        group_id=group_id, name=name, created_by=created_by,
        members=[created_by, THIS, OTHER] if created_by != THIS else [THIS, OTHER],
        agents=agents if agents is not None else {THIS: [AGENT], OTHER: ["agent_peer"]},
    )
    manager._save_group(group_id)
    store = manager._get_conversation_dir(group_id)
    (store / "history.json").write_text("[]", encoding="utf-8")
    (store / "files").mkdir(exist_ok=True)
    (store / "files" / "photo.png").write_bytes(b"x")
    return store


def remove(manager: GroupManager, how: str, group_id: str) -> None:
    if how == "leave":
        assert manager.leave_group(group_id) is True
    elif how == "delete":
        assert manager.delete_group(group_id, THIS) is True
    else:
        manager.handle_group_deleted(group_id, CREATOR)
    assert manager.get_group(group_id) is None


def retired(home: Path, group_id: str):
    return sorted(d for d in (home / "conversations").iterdir()
                  if d.name.startswith(group_id) and conversation_paths.RETIRED_MARKER in d.name)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "dpc_home"
    home.mkdir()
    monkeypatch.setenv("DPC_HOME", str(home))
    return home


@pytest.fixture
def manager(home):
    return GroupManager(home, node_id=THIS)


# -- the folder -----------------------------------------------------------------


@pytest.mark.parametrize("how", ["leave", "delete", "group_delete"])
def test_the_commits_are_kept_in_a_retired_folder_and_the_rest_of_the_group_is_gone(
        home, manager, how):
    store = hold(manager, GA, created_by=THIS if how == "delete" else CREATOR)
    first = write_commit(store, GA, "commit-1111")
    second = write_commit(store, GA, "commit-2222", topic="dock")
    texts = {p.name: p.read_text(encoding="utf-8") for p in (first, second)}

    remove(manager, how, GA)

    assert conversation_paths.existing_store_dirs(home / "conversations", GA) == []
    (folder,) = retired(home, GA)
    assert folder.name.startswith(store.name + conversation_paths.RETIRED_MARKER)
    assert [p.name for p in folder.iterdir()] == ["knowledge"]
    kept = {p.name: p.read_text(encoding="utf-8") for p in (folder / "knowledge").iterdir()}
    assert kept == texts


@pytest.mark.parametrize("how", ["leave", "delete", "group_delete"])
def test_a_group_with_no_knowledge_leaves_no_retired_folder(home, manager, how):
    hold(manager, GA, created_by=THIS if how == "delete" else CREATOR)
    remove(manager, how, GA)
    assert conversation_paths.existing_store_dirs(home / "conversations", GA) == []
    assert retired(home, GA) == []


def test_a_knowledge_folder_without_a_commit_leaves_no_retired_folder(home, manager):
    store = hold(manager, GA)
    (store / "knowledge").mkdir()
    (store / "knowledge" / "notes.txt").write_text("not a commit", encoding="utf-8")
    remove(manager, "leave", GA)
    assert retired(home, GA) == []
    assert conversation_paths.existing_store_dirs(home / "conversations", GA) == []


def test_a_second_leave_on_the_same_day_takes_the_next_free_name(home, manager):
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    remove(manager, "leave", GA)
    store = hold(manager, GA)  # re-added, approves again, leaves again
    write_commit(store, GA, "commit-2222")
    remove(manager, "leave", GA)

    first, second = retired(home, GA)
    assert second.name == first.name + "-1"
    assert [p.name for p in (first / "knowledge").iterdir()] == ["harbour_commit-1111.md"]
    assert [p.name for p in (second / "knowledge").iterdir()] == ["harbour_commit-2222.md"]


def test_commits_that_cannot_be_moved_out_are_retired_with_the_whole_folder(home, manager,
                                                                           monkeypatch):
    # Left under its live name the folder would stay the group's store, and a group
    # re-created with this id would chain onto its commits (Zcode's review).
    store = hold(manager, GA)
    body = write_commit(store, GA, "commit-1111").read_bytes()
    monkeypatch.setattr(conversation_paths, "retire_group_knowledge", lambda d, s: None)

    remove(manager, "leave", GA)

    assert not store.exists()
    (folder,) = retired(home, GA)
    assert [p.name for p in folder.iterdir()] == ["knowledge"]
    assert (folder / "knowledge" / "harbour_commit-1111.md").read_bytes() == body
    assert conversation_paths.existing_store_dirs(home / "conversations", GA) == []
    fresh = GroupManager(home, node_id=THIS)
    fresh.load_from_disk()
    assert fresh.get_group(GA) is None


def test_a_folder_that_cannot_be_retired_at_all_is_kept_whole(home, manager, monkeypatch):
    store = hold(manager, GA)
    path = write_commit(store, GA, "commit-1111")
    monkeypatch.setattr(conversation_paths, "retire_group_knowledge", lambda d, s: None)
    monkeypatch.setattr(conversation_paths, "retire_orphan", lambda d, s: None)

    remove(manager, "leave", GA)

    assert path.is_file()
    assert (store / "metadata.json").is_file()  # nothing deleted, not even the rest
    assert retired(home, GA) == []


def test_no_agent_reads_a_retired_folder(home, manager):
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    remove(manager, "leave", GA)
    (folder,) = retired(home, GA)
    base = home / "conversations"

    assert list(group_knowledge.iter_groups(base)) == []
    assert group_knowledge.groups_listing_agent(THIS, AGENT, base) == []
    kept = (folder / "knowledge" / "harbour_commit-1111.md").resolve()
    assert group_knowledge.readable_group_file(kept, frozenset({GA}), base) is False
    assert group_knowledge.readable_groups("ui", None, this_node_id=THIS, agent_id=AGENT,
                                           base=base) == frozenset()
    fresh = GroupManager(home, node_id=THIS)
    fresh.load_from_disk()
    assert fresh.get_all_groups() == []


# -- the index rows -------------------------------------------------------------


def _drain(home, agent_id):
    writer_for(home / "agents" / agent_id / "state" / "memory_index").submit(
        lambda: None).result(timeout=60)


def test_only_the_agents_listed_under_this_node_are_asked_to_forget(home, manager, monkeypatch):
    for aid in (AGENT, "agent_two", "agent_peer", "agent_outside"):
        index_dir = home / "agents" / aid / "state" / "memory_index"
        index_dir.mkdir(parents=True)
        (index_dir / "index_meta.json").write_text(json.dumps({"file_hashes": {
            group_key(GA, "old_commit-0000.md"): "h", group_key(GB, "x_commit-9.md"): "h",
            "L6/shared_commit-0.md": "h"}}), encoding="utf-8")
    store = hold(manager, GA, agents={THIS: [AGENT, "agent_two", "../escape"],
                                      OTHER: ["agent_peer"]})
    path = write_commit(store, GA, "commit-1111")
    calls = []
    monkeypatch.setattr("dpc_client_core.dpc_agent.indexing_pipeline.forget_in_index",
                        lambda root, keys: calls.append((root.name, sorted(keys))) or len(keys))

    remove(manager, "leave", GA)
    for aid in (AGENT, "agent_two", "agent_peer", "agent_outside"):
        _drain(home, aid)

    expected = sorted([group_key(GA, path.name), group_key(GA, "old_commit-0000.md")])
    assert sorted(calls) == [(AGENT, expected), ("agent_two", expected)]


def test_a_group_with_no_rows_loads_no_index(home, manager, monkeypatch):
    index_dir = home / "agents" / AGENT / "state" / "memory_index"
    index_dir.mkdir(parents=True)
    (index_dir / "index_meta.json").write_text(json.dumps({"file_hashes": {
        group_key(GB, "x_commit-9.md"): "h"}}), encoding="utf-8")
    hold(manager, GA)
    calls = []
    monkeypatch.setattr("dpc_client_core.dpc_agent.indexing_pipeline.forget_in_index",
                        lambda root, keys: calls.append(keys) or 0)
    remove(manager, "leave", GA)
    _drain(home, AGENT)
    assert calls == []


def test_the_left_groups_rows_are_gone_and_another_groups_rows_stay(home, manager, monkeypatch):
    from tests.test_group_knowledge_rows_are_written_into_the_agents_the_group_lists import (
        _keys, _run_sync, _text_row_keys,
    )
    from tests.test_sync_index_defers_embedding_model_load_until_files_change import (
        SpyEmbeddingProvider,
    )
    root = home / "agents" / AGENT
    (root / "knowledge").mkdir(parents=True)
    (root / "state" / "memory_index").mkdir(parents=True)
    # forget_in_index opens the backend from the agent's config, as in production.
    (root / "config.json").write_text(json.dumps(
        {"memory": {"embedding_model": "custom/unknown-16"}}), encoding="utf-8")
    store_a = hold(manager, GA, name="alpha")
    store_b = hold(manager, GB, name="beta")
    path_a = write_commit(store_a, GA, "commit-1111", body=MARK_A)
    path_b = write_commit(store_b, GB, "commit-2222", body=MARK_B)
    key_a, key_b = group_key(GA, path_a.name), group_key(GB, path_b.name)
    _run_sync(root, SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu"),
              monkeypatch)
    assert {key_a, key_b} <= _keys(root)
    assert {key_a, key_b} <= _text_row_keys(root)

    remove(manager, "leave", GA)
    _drain(home, AGENT)

    assert key_a not in _keys(root) and key_b in _keys(root)
    rows = _text_row_keys(root)
    assert key_a not in rows and key_b in rows


def test_a_retired_folder_is_named_retired_not_merged(home, manager):
    # Two words, two actions (Mike's call 2026-12-09): .retired- for a left group's
    # knowledge, .merged- for a folded-in store; every store lookup skips both.
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    remove(manager, "leave", GA)
    (folder,) = retired(home, GA)
    assert ".retired-" in folder.name and ".merged-" not in folder.name
    for name in (folder.name, folder.name.replace(".retired-", ".merged-")):
        assert conversation_paths.is_merged_or_retired(name)
        assert not conversation_paths.is_store_dir_name(name, GA)
    assert not conversation_paths.is_merged_or_retired(store.name)
