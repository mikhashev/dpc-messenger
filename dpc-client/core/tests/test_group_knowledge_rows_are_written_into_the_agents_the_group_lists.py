"""ADR-056 slice B, the write side: a group's approved commits become index rows of the
agents the group lists under this node (key `group/<group_id>/<file>`, label `group`),
on approval, on a peer's apply and at every start; the key format does not move; the
owner's switch is a bool with the archive switch's fallback.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import index_keys
from dpc_client_core.dpc_agent.corpus_stats import corpus_of
from dpc_client_core.dpc_agent.hybrid_search import LAYER_WEIGHTS
from dpc_client_core.dpc_agent.index_keys import GROUP_LAYER, group_key
from dpc_client_core.dpc_agent.index_meta import read_meta
from dpc_client_core.dpc_agent.index_writer import writer_for
from dpc_client_core.dpc_agent.memory_config import MemoryConfig
from dpc_client_core.dpc_agent.retrieval import make_backend_for_agent
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.knowledge_service import KnowledgeService

from tests.test_sync_index_defers_embedding_model_load_until_files_change import (
    SpyEmbeddingProvider,
)

THIS = "dpc-node-" + "a" * 32
OTHER = "dpc-node-" + "c" * 32
AGENT = "agent_g"
GROUP = "group-mixed"
GROUP_MARK = "GROUP-ROW-MARK-5f0"
SHARED_MARK = "SHARED-ROW-MARK-1a7"


def _metadata(home, gid, agents, members=(THIS, OTHER)):
    store = home / "conversations" / gid
    (store / "knowledge").mkdir(parents=True, exist_ok=True)
    (store / "metadata.json").write_text(json.dumps(
        {"group_id": gid, "members": list(members), "agents": agents}), encoding="utf-8")
    return store


def _commit_file(home, gid, name="harbour_commit-1.md", mark=GROUP_MARK):
    path = home / "conversations" / gid / "knowledge" / name
    path.write_text(f"---\ntopic: harbour\nconversation_id: {gid}\n---\n# Harbour\nbody {mark}\n",
                    encoding="utf-8")
    return path


# -- key, label, marker ---------------------------------------------------------


def test_the_key_format_marker_does_not_move():
    assert index_keys.KEY_FORMAT == "layer_addressed_v6"


@pytest.mark.parametrize("name", ["harbour_commit-1.md", "sub/harbour_commit-1.md"])
def test_the_group_key_names_the_group_and_the_file_only(name):
    assert group_key(GROUP, name) == f"group/{GROUP}/harbour_commit-1.md"
    assert group_key("group-b", name) != group_key(GROUP, name)
    assert index_keys.group_of_key(group_key(GROUP, name)) == GROUP
    assert index_keys.group_of_key("L6/harbour_commit-1.md") is None


def test_group_is_not_a_memory_layer():
    from dpc_client_core.dpc_agent.agent import MEMORY_LAYERS
    assert GROUP_LAYER not in MEMORY_LAYERS


def test_a_group_row_weighs_as_l6_and_each_group_is_its_own_corpus():
    assert LAYER_WEIGHTS[GROUP_LAYER] == LAYER_WEIGHTS["L6"]
    assert corpus_of(group_key(GROUP, "a.md")) == f"group/{GROUP}"
    assert corpus_of(group_key("group-b", "a.md")) == "group/group-b"
    assert corpus_of("L6/a.md") == "L6" and corpus_of("EXT/proj/a.md") == "EXT/proj"


def test_the_graph_imports_a_group_folder_under_the_group_key(tmp_path):
    from dpc_client_core.dpc_agent.knowledge_graph import KnowledgeGraph, node_id_for
    folder = tmp_path / "conversations" / GROUP / "knowledge"
    folder.mkdir(parents=True)
    (folder / "harbour_commit-1.md").write_text("# Harbour\nbody", encoding="utf-8")
    kg = KnowledgeGraph(tmp_path / "agent")
    try:
        assert kg.bulk_import_knowledge_files(folder, source_layer=GROUP_LAYER, group_id=GROUP) == 1
        node = kg.backend.get_node(node_id_for(group_key(GROUP, "harbour_commit-1.md")))
        assert node is not None and node.properties["path"] == group_key(GROUP, "harbour_commit-1.md")
        with pytest.raises(ValueError):
            kg.bulk_import_knowledge_files(folder, source_layer=GROUP_LAYER)
    finally:
        kg.close()


# -- the flag -------------------------------------------------------------------


def test_the_memory_config_carries_the_flag_true_by_default():
    assert MemoryConfig().include_group_knowledge is True
    assert MemoryConfig.from_dict({"include_group_knowledge": False}).include_group_knowledge is False


@pytest.mark.parametrize("where", ["profile", "global"])
def test_validate_config_accepts_a_bool_only(where):
    def config(value):
        memory = {"include_group_knowledge": value}
        if where == "profile":
            return {"agent_profiles": {AGENT: {"memory": memory}}}
        return {"dpc_agent": {"memory": memory}}
    for ok in (True, False):
        valid, errors = ContextFirewall.validate_config(config(ok))
        assert valid, errors
    for bad in ("false", 0, None, []):
        valid, errors = ContextFirewall.validate_config(config(bad))
        assert not valid and any("include_group_knowledge" in e for e in errors), bad


@pytest.mark.parametrize("profile_mem, global_mem, expected", [
    ({}, {}, True),                                   # default true (Mike #32)
    ({"include_group_knowledge": False}, {}, False),
    ({}, {"include_group_knowledge": False}, False),  # the global fallback
    ({"include_group_knowledge": True}, {"include_group_knowledge": False}, True),
])
def test_the_flag_is_read_from_the_profile_then_the_global_block(tmp_path, profile_mem,
                                                                  global_mem, expected):
    rules = tmp_path / "privacy_rules.json"
    rules.write_text(json.dumps({
        "dpc_agent": {"enabled": True, "memory": global_mem},
        "agent_profiles": {AGENT: {"memory": profile_mem}},
    }), encoding="utf-8")
    assert ContextFirewall(rules).get_include_group_knowledge(AGENT) is expected


# -- the live writer ------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "dpc_home"
    home.mkdir()
    monkeypatch.setenv("DPC_HOME", str(home))
    return home


def _service_with_agents(home, agent_ids):
    managers = {}
    for aid in agent_ids:
        root = home / "agents" / aid
        (root / "state" / "memory_index").mkdir(parents=True)
        managers[aid] = SimpleNamespace(agent_id=aid, agent_root=root,
                                        _agent=SimpleNamespace(_embedding_provider=object()))
    svc = KnowledgeService.__new__(KnowledgeService)
    svc.llm_manager = SimpleNamespace(providers={"dpc_agent": SimpleNamespace(_managers=managers)})
    svc.p2p_manager = SimpleNamespace(node_id=THIS)
    svc.firewall = None  # never asked: human_knowledge_access does not decide a group row
    svc._reindex_tasks = set()
    return svc


@pytest.mark.asyncio
async def test_the_writer_indexes_only_the_agents_the_group_lists_under_this_node(home, monkeypatch):
    _metadata(home, GROUP, {THIS: [AGENT, "agent_two"], OTHER: ["agent_three"]})
    path = _commit_file(home, GROUP)
    svc = _service_with_agents(home, [AGENT, "agent_two", "agent_three", "agent_outside"])
    written = []

    def _replace(agent_root, commit_path, provider, layer, key):
        written.append((agent_root.name, layer, key))
        return True

    async def _write(index_dir, fn):
        return fn()

    monkeypatch.setattr("dpc_client_core.dpc_agent.indexing_pipeline.replace_file_in_index", _replace)
    monkeypatch.setattr("dpc_client_core.dpc_agent.index_writer.write_index_async", _write)

    await svc._reindex_group_commit_into_agents(GROUP, path)

    key = group_key(GROUP, path.name)
    assert sorted(written) == [(AGENT, GROUP_LAYER, key), ("agent_two", GROUP_LAYER, key)]


@pytest.mark.asyncio
async def test_a_group_commit_applied_from_a_peer_reaches_the_indexes(home, monkeypatch):
    from dpc_client_core.message_handlers.knowledge_handler import ApplyKnowledgeCommitHandler
    from dpc_protocol.knowledge_commit import CommitProvenance, KnowledgeCommit
    from dpc_protocol.pcm_core import KnowledgeEntry, KnowledgeSource
    monkeypatch.setattr(KnowledgeCommit, "verify_provenance",
                        lambda self, peers_dir=None: CommitProvenance("verified", "test"))
    reindexed = []

    async def _apply(commit, origin="local", judged_here=True):
        return True

    for chat, expect in ((GROUP, True), (OTHER, False)):
        reindexed.clear()
        commit = KnowledgeCommit(
            topic="harbour", summary="s", conversation_id=chat,
            entries=[KnowledgeEntry(content="c", tags=[], source=KnowledgeSource(type="ai_summary"))],
            participants=[THIS, OTHER], approved_by=[THIS, OTHER], proposed_by=OTHER,
            timestamp="2026-12-08T10:00:00+00:00")
        commit.compute_hash()
        service = SimpleNamespace(
            consensus_manager=SimpleNamespace(
                _apply_commit=_apply, on_commit_ack=None,
                peer_proposal_roster=lambda cid, sender: [THIS, OTHER]),
            knowledge_service=SimpleNamespace(judged_proposal=lambda pid, conversation_id=None: True,
                                              start_group_reindex=lambda c: reindexed.append(c.commit_id)),
            pcm_core=SimpleNamespace(load_context=lambda: SimpleNamespace(commit_history=[])),
            pending_certificate_requests=set(),
            p2p_manager=SimpleNamespace(node_id=THIS, peers={}),
        )
        await ApplyKnowledgeCommitHandler(service).handle(OTHER, commit.to_dict())
        assert (reindexed == [commit.commit_id]) is expect, chat


# -- the startup sync -----------------------------------------------------------


class _Firewall:
    """What _init_memory_indexes asks: the shared layer is open, nothing else is set."""

    def get_agent_profile_settings(self, _profile):
        return None

    def can_agent_access_context(self, what, profile_name=None):
        return what == "knowledge"

    def get_extended_paths(self, profile_name=None):
        return {}

    def _get_profile_or_global(self, *keys, default=None):
        return default


def _run_sync(root, provider, monkeypatch):
    from dpc_client_core.managers.agent_manager import DpcAgentManager
    monkeypatch.setattr("dpc_client_core.dpc_agent.model_download.is_model_downloaded",
                        lambda _m: True)
    monkeypatch.setattr("dpc_client_core.dpc_agent.knowledge_graph.KnowledgeGraph",
                        lambda root: (_ for _ in ()).throw(RuntimeError("graph not under test")))
    mgr = DpcAgentManager.__new__(DpcAgentManager)
    mgr.agent_id = root.name
    mgr.firewall = _Firewall()
    mgr.service = SimpleNamespace(p2p_manager=SimpleNamespace(node_id=THIS))
    mgr.config = {"memory": {"enabled": True, "embedding_model": provider.model_name,
                             "max_tokens": provider.max_tokens, "batch_size": 4}}
    mgr._agent = SimpleNamespace(agent_root=root, _embedding_provider=provider)
    mgr._stop_event = threading.Event()
    mgr._memory_indexes_initialized = False
    asyncio.run(mgr._init_memory_indexes())
    writer_for(root / "state" / "memory_index").submit(lambda: None).result(timeout=120)


def _embedded_texts(provider):
    model = provider._model
    return [t for batch in (model.calls if model is not None else []) for t in batch]


def _keys(root):
    return set(read_meta(root / "state" / "memory_index" / "index_meta.json")["file_hashes"])


def _text_row_keys(root):
    backend = make_backend_for_agent(root, model_name="custom/unknown-16", dimensions=16)
    assert backend.load()
    return set(backend.text.source_rows() or {})


def test_group_rows_survive_a_restart_and_the_first_sync_re_embeds_no_l6_doc(home, monkeypatch):
    root = home / "agents" / AGENT
    (root / "knowledge").mkdir(parents=True)
    (root / "state" / "memory_index").mkdir(parents=True)
    (home / "knowledge").mkdir()
    (home / "knowledge" / "shared_commit-0.md").write_text(f"# Shared\n{SHARED_MARK}\n",
                                                            encoding="utf-8")
    store = _metadata(home, GROUP, {THIS: ["agent_other"]})
    path = _commit_file(home, GROUP)
    key = group_key(GROUP, path.name)

    # Before: the agent is in no group's agents map; the L6 commit is indexed.
    first = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")
    _run_sync(root, first, monkeypatch)
    assert _keys(root) == {"L6/shared_commit-0.md"}

    # The group lists the agent: the next start embeds the group file and nothing else.
    _metadata(home, GROUP, {THIS: [AGENT]})
    second = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")
    _run_sync(root, second, monkeypatch)
    texts = _embedded_texts(second)
    assert texts and all(GROUP_MARK in t for t in texts), texts
    assert not any(SHARED_MARK in t for t in texts)
    assert _keys(root) == {"L6/shared_commit-0.md", key}
    assert key in _text_row_keys(root)

    # A plain restart: the group row is still there and nothing is re-embedded.
    third = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")
    _run_sync(root, third, monkeypatch)
    assert _embedded_texts(third) == [] and third.load_calls == 0
    assert key in _keys(root) and key in _text_row_keys(root)

    # Taken out of the group's agents map: the next start removes its rows.
    (store / "metadata.json").write_text(json.dumps(
        {"group_id": GROUP, "members": [THIS, OTHER], "agents": {THIS: ["agent_other"]}}),
        encoding="utf-8")
    fourth = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")
    _run_sync(root, fourth, monkeypatch)
    assert _keys(root) == {"L6/shared_commit-0.md"}
    assert key not in _text_row_keys(root)


def test_the_startup_sync_collects_a_group_with_human_knowledge_access_off(home, monkeypatch):
    root = home / "agents" / AGENT
    (root / "knowledge").mkdir(parents=True)
    (root / "state" / "memory_index").mkdir(parents=True)
    (home / "knowledge").mkdir()
    (home / "knowledge" / "shared_commit-0.md").write_text("# Shared\nx\n", encoding="utf-8")
    _metadata(home, GROUP, {THIS: [AGENT]})
    path = _commit_file(home, GROUP)
    monkeypatch.setattr(_Firewall, "can_agent_access_context", lambda self, what, profile_name=None: False)
    _run_sync(root, SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu"),
              monkeypatch)
    assert _keys(root) == {group_key(GROUP, path.name)}
