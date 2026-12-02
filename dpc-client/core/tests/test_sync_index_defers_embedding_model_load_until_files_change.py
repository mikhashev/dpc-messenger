"""_sync_index defers embedding model loads and torch imports until files actually change."""

import asyncio
import builtins
import hashlib
import json
import sys
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from dpc_client_core.dpc_agent import memory
from dpc_client_core.dpc_agent.index_meta import read_meta
from dpc_client_core.dpc_agent.index_writer import writer_for
from dpc_client_core.dpc_agent.memory import EmbeddingProvider
from dpc_client_core.dpc_agent.retrieval import VectorAddItem, make_backend_for_agent


class _FakeSentenceModel:
    max_seq_length = 8192

    def __init__(self, dim: int = 16):
        self._dim = dim
        self.calls: list = []

    def get_embedding_dimension(self) -> int:
        return self._dim

    def encode(self, texts, normalize_embeddings: bool = True):
        single = isinstance(texts, str)
        batch = [texts] if single else list(texts)
        self.calls.append(batch)
        rows = [
            [b / 255.0 + 0.01 for b in hashlib.sha256(t.encode()).digest()[: self._dim]]
            for t in batch
        ]
        arr = np.asarray(rows, dtype=np.float32)
        arr /= np.linalg.norm(arr, axis=1, keepdims=True)
        return arr[0] if single else arr


class SpyEmbeddingProvider(EmbeddingProvider):
    """Real EmbeddingProvider subclass that counts _load_model, dimensions, and device reads."""

    def __init__(self, model_name: str = "custom/unknown-embed-16", dim: int = 16,
                 device=None, max_tokens: int = 4096):
        super().__init__(model_name=model_name, device=device, max_tokens=max_tokens,
                         local_files_only=True)
        self._fake_dim = dim
        self.load_calls = 0
        self.dimensions_reads = 0
        self.device_reads = 0

    def _load_model(self):
        if self._model is not None:
            return
        self.load_calls += 1
        self._model = _FakeSentenceModel(dim=self._fake_dim)

    @property
    def dimensions(self) -> int:
        self.dimensions_reads += 1
        return super().dimensions

    @property
    def device(self) -> str:
        self.device_reads += 1
        return super().device


@pytest.fixture
def agent_root(tmp_path, monkeypatch):
    home = tmp_path / "dpc_home"
    root = home / "agents" / "agent_deferred"
    (root / "knowledge").mkdir(parents=True)
    (root / "state" / "memory_index").mkdir(parents=True)
    monkeypatch.setenv("DPC_HOME", str(home))
    return root


def _index_dir(root):
    return root / "state" / "memory_index"


def _write_doc(root, name: str, body: str) -> None:
    (root / "knowledge" / name).write_text(body, encoding="utf-8")


def _run_sync(root, provider, monkeypatch) -> None:
    from dpc_client_core.managers.agent_manager import DpcAgentManager

    monkeypatch.setattr("dpc_client_core.dpc_agent.model_download.is_model_downloaded",
                        lambda _m: True)
    mgr = DpcAgentManager.__new__(DpcAgentManager)
    mgr.agent_id = root.name
    mgr.firewall = None
    mgr.service = None
    mgr.config = {
        "memory": {
            "enabled": True,
            "embedding_model": provider.model_name,
            "max_tokens": provider.max_tokens,
            "batch_size": 4,
        }
    }
    mgr._agent = SimpleNamespace(agent_root=root, _embedding_provider=provider)
    mgr._stop_event = threading.Event()
    mgr._memory_indexes_initialized = False
    asyncio.run(mgr._init_memory_indexes())
    writer_for(_index_dir(root)).submit(lambda: None).result(timeout=120)


def _forbid_torch_import(monkeypatch):
    """Ensure `torch` is absent from sys.modules and fail if anything tries to import it."""
    for mod in list(sys.modules):
        if mod == "torch" or mod.startswith("torch."):
            monkeypatch.delitem(sys.modules, mod, raising=False)

    real_import = builtins.__import__
    attempts: list = []

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "torch" or name.startswith("torch."):
            attempts.append(name)
            raise AssertionError(f"Unexpected torch import during no-op _sync_index: {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    return attempts


def test_unchanged_existing_index_skips_model_load_and_torch(agent_root, monkeypatch):
    """Warm index with unchanged files must not load the embedding model or import torch."""
    for i in range(2):
        _write_doc(agent_root, f"doc_{i}.md", f"# Doc {i}\nunchanged body {i}\n")

    initial_provider = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")
    _run_sync(agent_root, initial_provider, monkeypatch)
    assert initial_provider.load_calls == 1
    meta = read_meta(_index_dir(agent_root) / "index_meta.json")
    assert meta["header"]["dimensions"] == 16

    # Second startup with a fresh unloaded provider (device=None -> auto): must stay unloaded.
    torch_attempts = _forbid_torch_import(monkeypatch)
    cold_provider = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device=None)
    _run_sync(agent_root, cold_provider, monkeypatch)

    assert cold_provider.load_calls == 0
    assert cold_provider.dimensions_reads == 0
    assert cold_provider.device_reads == 0
    assert cold_provider._model is None
    assert torch_attempts == []
    assert "torch" not in sys.modules


def test_pure_deletion_updates_index_without_loading_model(agent_root, monkeypatch):
    """Removing a knowledge file drops it from the index without loading the embedder or torch."""
    _write_doc(agent_root, "keep.md", "# Keep\nstays in index\n")
    _write_doc(agent_root, "drop.md", "# Drop\nwill be removed\n")

    warm = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")
    _run_sync(agent_root, warm, monkeypatch)
    assert warm.load_calls == 1

    (agent_root / "knowledge" / "drop.md").unlink()
    torch_attempts = _forbid_torch_import(monkeypatch)
    cold = SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device=None)
    _run_sync(agent_root, cold, monkeypatch)

    assert cold.load_calls == 0
    assert cold.dimensions_reads == 0
    assert cold.device_reads == 0
    assert torch_attempts == []
    assert "torch" not in sys.modules

    backend = make_backend_for_agent(agent_root, model_name="custom/unknown-16", dimensions=16)
    assert backend.load() is True
    assert backend.vector.total_items == 1
    assert backend.text.total_items == 1
    meta = read_meta(_index_dir(agent_root) / "index_meta.json")
    assert list(meta["file_hashes"]) == ["knowledge/keep.md"]


def test_brand_new_agent_with_zero_docs_skips_model_load(agent_root, monkeypatch):
    """Empty knowledge directory on a brand-new agent must not load the model or import torch."""
    torch_attempts = _forbid_torch_import(monkeypatch)
    cold = SpyEmbeddingProvider(model_name="custom/brand-new-unknown", dim=16, device=None)
    _run_sync(agent_root, cold, monkeypatch)

    assert cold.load_calls == 0
    assert cold.dimensions_reads == 0
    assert cold.device_reads == 0
    assert cold._model is None
    assert torch_attempts == []
    assert "torch" not in sys.modules


def test_changed_file_loads_unknown_model_once_and_persists_dimensions(agent_root, monkeypatch):
    """When a file needs embedding for a model outside KNOWN_EMBEDDING_DIMENSIONS, load once and record dims."""
    _write_doc(agent_root, "first.md", "# First\ninitial content\n")
    provider = SpyEmbeddingProvider(model_name="custom/unlisted-16", dim=16, device="cpu")
    _run_sync(agent_root, provider, monkeypatch)

    assert provider.load_calls == 1
    assert provider.dimensions_reads >= 1
    meta = read_meta(_index_dir(agent_root) / "index_meta.json")
    assert meta["header"]["dimensions"] == 16

    backend = make_backend_for_agent(agent_root, model_name="custom/unlisted-16", dimensions=16)
    assert backend.load() is True
    assert backend.vector.total_items == 1


def test_dimension_mismatch_on_changed_file_triggers_full_rebuild(agent_root, monkeypatch):
    """An existing 8-dim index seeing a changed file from a 16-dim provider rebuilds cleanly."""
    _write_doc(agent_root, "a.md", "# A\nalpha document\n")
    _write_doc(agent_root, "b.md", "# B\nbeta document\n")

    provider_8 = SpyEmbeddingProvider(model_name="custom/evolving-model", dim=8, device="cpu")
    _run_sync(agent_root, provider_8, monkeypatch)
    assert read_meta(_index_dir(agent_root) / "index_meta.json")["header"]["dimensions"] == 8

    # Now modify one file while the model returns 16-dim vectors under the same model name.
    _write_doc(agent_root, "b.md", "# B\nbeta document updated\n")
    provider_16 = SpyEmbeddingProvider(model_name="custom/evolving-model", dim=16, device="cpu")
    _run_sync(agent_root, provider_16, monkeypatch)

    assert provider_16.load_calls == 1
    meta = read_meta(_index_dir(agent_root) / "index_meta.json")
    assert meta["header"]["dimensions"] == 16
    assert set(meta["file_hashes"]) == {"knowledge/a.md", "knowledge/b.md"}

    backend = make_backend_for_agent(agent_root, model_name="custom/evolving-model", dimensions=16)
    assert backend.load() is True
    assert backend.vector.total_items == 2
    assert len(backend.vector.search(np.ones(16, dtype=np.float32), top_k=2)) == 2


def test_grafeo_load_probes_stored_dimension_with_placeholder_init(tmp_path):
    """Opening an existing Grafeo index with placeholder dimensions (0 or 1024) avoids dimension mismatch."""
    pytest.importorskip("grafeo")
    from dpc_client_core.dpc_agent.retrieval.grafeo import GrafeoVectorIndex

    db_dir = tmp_path / "grafeo_vec"
    idx = GrafeoVectorIndex(db_dir, dimensions=0, model_name="custom/unlisted-16")
    # Load on empty DB with dimensions=0 must not initialize a 0-dim index.
    assert idx.load() is False
    idx.set_dimensions(16)
    idx.add([
        VectorAddItem(
            vector=np.ones(16, dtype=np.float32),
            meta={"source_file": "knowledge/a.md", "source_path": str(tmp_path / "a.md")},
        )
    ])

    for placeholder in (0, 1024):
        reopened = GrafeoVectorIndex(db_dir, dimensions=placeholder, model_name="custom/unlisted-16")
        assert reopened.load() is True
        assert reopened.total_items == 1
        assert len(reopened.search(np.ones(16, dtype=np.float32), top_k=1)) == 1
