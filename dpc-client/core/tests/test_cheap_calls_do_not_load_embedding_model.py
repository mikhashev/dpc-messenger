"""ADR-055 S0.1: cheap calls must not load the embedding model (`bge-m3`).

A cached query (`embed`, `embed_batch`, `memory_search`, Active Recall), a
backend open (`make_backend_for_agent`), and a `forget` (`forget_in_index`)
answer without calling `_load_model()` or importing `torch`. Adjacent cases
verify that partial cache hits load only to encode misses, wrong-dimension
cache entries fall back to recomputing, and `card_stint` with zero uncached
texts skips loading and card acquisition.
"""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import json
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from dpc_client_core.dpc_agent import context as context_mod
from dpc_client_core.dpc_agent import memory as memory_mod
from dpc_client_core.dpc_agent.index_meta import read_meta, write_meta
from dpc_client_core.dpc_agent.indexing_pipeline import forget_in_index
from dpc_client_core.dpc_agent.memory import (
    DEFAULT_EMBEDDING_MODEL,
    EmbeddingCacheCounters,
    EmbeddingProvider,
    _EmbeddingDiskCache,
)
from dpc_client_core.dpc_agent.retrieval import VectorAddItem, make_backend_for_agent
from dpc_client_core.dpc_agent.retrieval.base import TextAddItem
from dpc_client_core.dpc_agent.tools.core import memory_search
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.providers import model_sizes
from tests._card_lease_helpers import BOUND, fast, holding, nothing_left  # noqa: F401


class _FakeModel:
    max_seq_length = 8192

    def __init__(self, dim: int = 1024):
        self._dim = dim
        self.where = "cpu"
        self.moves: list = []
        self.encoded: list = []
        self.encoded_on: list = []

    def to(self, device=None, dtype=None):
        self.where = device
        self.moves.append(device)
        return self

    def get_embedding_dimension(self) -> int:
        return self._dim

    def encode(self, texts, normalize_embeddings: bool = True):
        self.encoded_on.append(self.where)
        single = isinstance(texts, str)
        batch = [texts] if single else list(texts)
        self.encoded.append(batch)
        rows = []
        for t in batch:
            vec = np.zeros(self._dim, dtype=np.float32)
            digest = hashlib.sha256(t.encode()).digest()
            vec[:len(digest)] = np.asarray([b / 255.0 + 0.01 for b in digest], dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                vec /= norm
            rows.append(vec)
        arr = np.asarray(rows, dtype=np.float32)
        return arr[0] if single else arr


class _SpyProvider(EmbeddingProvider):
    def __init__(self, model_name: str = DEFAULT_EMBEDDING_MODEL, dim: int = 1024,
                 device=None, max_tokens: int = 4096):
        super().__init__(model_name=model_name, device=device, max_tokens=max_tokens,
                         local_files_only=True)
        self._fake_dim = dim
        self.load_calls = 0

    def _load_model(self):
        if self._model is not None:
            return
        self.load_calls += 1
        self._model = _FakeModel(dim=self._fake_dim)


def _forbid_torch_import(monkeypatch):
    for mod in list(sys.modules):
        if mod == "torch" or mod.startswith("torch."):
            monkeypatch.delitem(sys.modules, mod, raising=False)

    real_import = builtins.__import__
    attempts: list = []

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "torch" or name.startswith("torch."):
            attempts.append(name)
            raise AssertionError(f"Unexpected torch import on cheap path: {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    return attempts


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    home = tmp_path / "dpc_home"
    home.mkdir(parents=True)
    monkeypatch.setenv("DPC_HOME", str(home))
    cache = _EmbeddingDiskCache(home / "cache" / "embeddings")
    monkeypatch.setattr(memory_mod, "_disk_cache", cache)
    monkeypatch.setattr(memory_mod, "_get_disk_cache", lambda: cache)
    monkeypatch.setattr(memory_mod, "_node_embedding_device", None)
    with memory_mod._singleton_lock:
        prev = dict(memory_mod._singleton_providers)
        memory_mod._singleton_providers.clear()
    try:
        yield home, cache
    finally:
        with memory_mod._singleton_lock:
            memory_mod._singleton_providers.clear()
            memory_mod._singleton_providers.update(prev)


def _unit_vec(seed: float = 1.0, dim: int = 1024) -> np.ndarray:
    vec = np.zeros(dim, dtype=np.float32)
    vec[0] = seed
    vec[1] = 0.25
    vec /= np.linalg.norm(vec)
    return vec


def test_cached_embed_returns_stored_vector_without_loading_model_or_torch(isolated_cache, monkeypatch):
    _home, cache = isolated_cache
    expected = _unit_vec(1.0, 1024)
    cache.put("cached query", DEFAULT_EMBEDDING_MODEL, 4096, expected)

    torch_attempts = _forbid_torch_import(monkeypatch)
    provider = _SpyProvider()

    out = provider.embed("cached query")

    assert provider.load_calls == 0
    assert provider._model is None
    assert torch_attempts == []
    assert np.allclose(np.asarray(out, dtype=np.float32), expected)


def test_cached_embed_batch_hits_skip_model_load_and_empty_batch_is_noop(isolated_cache, monkeypatch):
    _home, cache = isolated_cache
    v1 = _unit_vec(1.0, 1024)
    v2 = _unit_vec(2.0, 1024)
    cache.put("alpha", DEFAULT_EMBEDDING_MODEL, 4096, v1)
    cache.put("beta", DEFAULT_EMBEDDING_MODEL, 4096, v2)

    torch_attempts = _forbid_torch_import(monkeypatch)
    provider = _SpyProvider()
    counters = EmbeddingCacheCounters()

    assert provider.embed_batch([], counters=counters) == []
    assert provider.load_calls == 0

    out = provider.embed_batch(["alpha", "beta"], counters=counters)
    assert provider.load_calls == 0
    assert provider._model is None
    assert torch_attempts == []
    assert counters.hits == 2 and counters.misses == 0
    assert np.allclose(np.asarray(out[0], dtype=np.float32), v1)
    assert np.allclose(np.asarray(out[1], dtype=np.float32), v2)


def test_partial_cache_hit_in_embed_batch_encodes_only_misses(isolated_cache):
    _home, cache = isolated_cache
    v1 = _unit_vec(1.0, 1024)
    cache.put("hit text", DEFAULT_EMBEDDING_MODEL, 4096, v1)

    provider = _SpyProvider(device="cpu")
    counters = EmbeddingCacheCounters()

    out = provider.embed_batch(["hit text", "miss text"], counters=counters)

    assert provider.load_calls == 1
    assert counters.hits == 1 and counters.misses == 1
    assert np.allclose(np.asarray(out[0], dtype=np.float32), v1)
    assert provider._model.encoded == [["miss text"]]


def test_wrong_dimension_cache_entry_is_rejected_and_recomputed(isolated_cache):
    _home, cache = isolated_cache
    cache.put("stale dims", DEFAULT_EMBEDDING_MODEL, 4096, np.ones(512, dtype=np.float32))

    provider = _SpyProvider(device="cpu")
    out = provider.embed("stale dims")

    assert provider.load_calls == 1
    assert len(out) == 1024


def test_card_stint_with_zero_uncached_texts_skips_model_load_and_torch(isolated_cache, monkeypatch):
    _home, cache = isolated_cache
    cache.put("doc-1", DEFAULT_EMBEDDING_MODEL, 4096, _unit_vec(1.0, 1024))

    torch_attempts = _forbid_torch_import(monkeypatch)
    provider = _SpyProvider(device=None)

    with provider.card_stint("index rebuild", ["doc-1"]) as dev:
        assert dev == "cpu"

    assert provider.load_calls == 0
    assert provider._model is None
    assert torch_attempts == []


def test_make_backend_for_agent_and_forget_in_index_never_load_bge_m3(isolated_cache, monkeypatch):
    home, _cache = isolated_cache
    agent_root = home / "agents" / "agent_forget"
    index_dir = agent_root / "state" / "memory_index"
    index_dir.mkdir(parents=True)

    # Populate an index using known bge-m3 width without touching a real model.
    backend = make_backend_for_agent(agent_root, model_name=DEFAULT_EMBEDDING_MODEL, dimensions=1024)
    vec = _unit_vec(1.0, 1024).reshape(1, -1)
    meta = {"source_file": "knowledge/note.md", "source_layer": "L5", "heading": "Note", "text": "hello"}
    backend.vector.add([VectorAddItem(vector=vec, meta=meta)])
    backend.text.add([TextAddItem(text="hello note", meta=meta)])
    backend.save()
    saved_meta = read_meta(index_dir / "index_meta.json")
    saved_meta["header"] = {"model_name": DEFAULT_EMBEDDING_MODEL, "dimensions": 1024}
    saved_meta["file_hashes"] = {"knowledge/note.md": "abc123"}
    write_meta(index_dir / "index_meta.json", saved_meta)

    spy = _SpyProvider(device=None)
    monkeypatch.setattr(memory_mod, "get_embedding_provider", lambda **_kw: spy)
    torch_attempts = _forbid_torch_import(monkeypatch)

    opened = make_backend_for_agent(agent_root)
    assert opened.vector.load() is True
    assert spy.load_calls == 0
    assert torch_attempts == []

    removed = forget_in_index(agent_root, ["knowledge/note.md"])
    assert removed == 1
    assert spy.load_calls == 0
    assert torch_attempts == []

    meta_after = read_meta(index_dir / "index_meta.json")
    assert "knowledge/note.md" not in meta_after.get("file_hashes", {})


def test_make_backend_for_agent_uses_stored_dimensions_for_unlisted_model(isolated_cache, monkeypatch):
    home, _cache = isolated_cache
    agent_root = home / "agents" / "agent_custom"
    index_dir = agent_root / "state" / "memory_index"
    index_dir.mkdir(parents=True)
    (agent_root / "config.json").write_text(
        json.dumps({"memory": {"embedding_model": "custom/unlisted-16"}}), encoding="utf-8"
    )
    write_meta(index_dir / "index_meta.json", {
        "header": {"model_name": "custom/unlisted-16", "dimensions": 16},
        "file_hashes": {},
    })

    spy = _SpyProvider(model_name="custom/unlisted-16", dim=16, device=None)
    monkeypatch.setattr(memory_mod, "get_embedding_provider", lambda **_kw: spy)
    torch_attempts = _forbid_torch_import(monkeypatch)

    make_backend_for_agent(agent_root)
    assert spy.load_calls == 0
    assert torch_attempts == []


def test_cached_memory_search_and_active_recall_do_not_load_model(isolated_cache, monkeypatch):
    home, cache = isolated_cache
    agent_root = home / "agents" / "agent_search"
    (agent_root / "knowledge").mkdir(parents=True)
    (agent_root / "knowledge" / "doc.md").write_text("# Doc\ncached harbor secret", encoding="utf-8")

    vec = _unit_vec(1.0, 1024)
    cache.put("harbor secret", DEFAULT_EMBEDDING_MODEL, 4096, vec)

    backend = make_backend_for_agent(agent_root, model_name=DEFAULT_EMBEDDING_MODEL, dimensions=1024)
    meta = {
        "source_file": "knowledge/doc.md",
        "source_path": str(agent_root / "knowledge" / "doc.md"),
        "source_layer": "L5",
        "heading": "Doc",
        "text": "cached harbor secret",
    }
    backend.vector.add([VectorAddItem(vector=vec.reshape(1, -1), meta=meta)])
    backend.text.add([TextAddItem(text="cached harbor secret", meta=meta)])
    backend.save()
    saved_meta = read_meta(agent_root / "state" / "memory_index" / "index_meta.json")
    saved_meta["header"] = {"model_name": DEFAULT_EMBEDDING_MODEL, "dimensions": 1024, "max_tokens": 4096}
    saved_meta["file_hashes"] = {"knowledge/doc.md": "abc"}
    write_meta(agent_root / "state" / "memory_index" / "index_meta.json", saved_meta)

    spy = _SpyProvider(device=None)
    monkeypatch.setattr(memory_mod, "get_embedding_provider", lambda **_kw: spy)
    monkeypatch.setattr(model_sizes, "is_model_cached", lambda _name: True)
    torch_attempts = _forbid_torch_import(monkeypatch)

    ctx = SimpleNamespace(agent_root=agent_root, message_source="ui", firewall=None, _agent=None)
    out = memory_search(ctx, "harbor secret")
    assert "knowledge/doc.md" in out or "doc.md" in out
    assert spy.load_calls == 0
    assert torch_attempts == []

    candidates = context_mod._recall_candidates(agent_root, "harbor secret", "", spy)
    assert len(candidates) >= 1
    assert spy.load_calls == 0
    assert torch_attempts == []


def test_known_embedding_dimensions_beats_legacy_index_meta_width(isolated_cache):
    home, _cache = isolated_cache
    agent_root = home / "agents" / "agent_legacy"
    index_dir = agent_root / "state" / "memory_index"
    index_dir.mkdir(parents=True)
    # Legacy header with empty model_name and another model's width must not override bge-m3's 1024.
    write_meta(index_dir / "index_meta.json", {
        "header": {"dimensions": 384},
        "file_hashes": {},
    })

    backend = make_backend_for_agent(agent_root)
    assert backend.vector._inner._header.dimensions == 1024


def test_uncached_treats_wrong_dimension_cache_file_as_uncached(isolated_cache):
    _home, cache = isolated_cache
    cache.put("wrong", DEFAULT_EMBEDDING_MODEL, 4096, np.ones(512, dtype=np.float32))
    cache.put("right", DEFAULT_EMBEDDING_MODEL, 4096, _unit_vec(1.0, 1024))

    provider = _SpyProvider(device="cpu")
    assert provider.uncached(["right"]) == 0
    assert provider.uncached(["wrong"]) == 1
    assert provider.uncached(["right", "wrong", "missing"]) == 2


@pytest.mark.asyncio
async def test_lease_gated_cached_stint_never_loads_or_takes_card(isolated_cache, fast):
    _home, cache = isolated_cache
    docs = [f"cached doc {i}" for i in range(40)]
    vec = _unit_vec(1.0, 1024)
    for d in docs:
        cache.put(d, DEFAULT_EMBEDDING_MODEL, 4096, vec)

    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = _SpyProvider(device="cuda")

    def bulk():
        with provider.card_stint("index rebuild", docs) as where:
            provider.embed_batch(docs[:8])
            return where

    where = await asyncio.wait_for(asyncio.to_thread(bulk), BOUND)
    assert where == "cpu"
    assert provider.load_calls == 0
    assert provider._model is None
    assert card_lease.lease_named(f"embedder:{DEFAULT_EMBEDDING_MODEL}") is None
    assert holding() == []
    await nothing_left()


@pytest.mark.asyncio
async def test_lease_gated_stint_with_wrong_width_cache_takes_card_and_recomputes(
    isolated_cache, fast, monkeypatch
):
    _home, cache = isolated_cache
    docs = [f"doc {i}" for i in range(40)]
    # Populate stale 512-dim vectors so uncached() must reject them instead of skipping the card.
    stale = np.ones(512, dtype=np.float32)
    for d in docs:
        cache.put(d, DEFAULT_EMBEDDING_MODEL, 4096, stale)

    import torch
    monkeypatch.setattr(torch.cuda, "is_bf16_supported", lambda *a, **kw: True)
    monkeypatch.setattr(memory_mod, "_release_device_memory", lambda: None)

    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = _SpyProvider(device="cuda")
    seen = {}

    def bulk():
        with provider.card_stint("index rebuild", docs) as where:
            seen["where"] = where
            seen["holding"] = holding()
            provider.embed_batch(docs[:4])

    await asyncio.wait_for(asyncio.to_thread(bulk), BOUND)
    lease = card_lease.lease_named(f"embedder:{DEFAULT_EMBEDDING_MODEL}")
    assert lease is not None
    assert seen["where"] == "cuda"
    assert seen["holding"] == [f"embedder:{DEFAULT_EMBEDDING_MODEL}"]
    assert provider.load_calls == 1
    assert provider._model.moves == ["cuda", "cpu"]
    assert provider._model.encoded_on == ["cuda"]
    await nothing_left()
