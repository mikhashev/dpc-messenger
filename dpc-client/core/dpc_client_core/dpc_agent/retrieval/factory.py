"""Retrieval backend factory (ADR-024 Phase 1.6b.2 + 1.6d wiring).

Config-driven builder. Picks one VectorIndex, one TextIndex, and one
HybridFuser implementation based on three config flags, then bundles them
into a RetrievalBackend composite.

Config schema (all optional, default native):
    retrieval_vector: "native" | "grafeo"   # vector channel backend
    retrieval_text:   "native" | "grafeo"   # text channel backend
    retrieval_fusion: "custom" | "grafeo"   # fuser

Grafeo channels share a dedicated DB under `<index_dir>/grafeo/` so the
graph backend (SQLite / Grafeo via ADR-024 Phase 1.5) and the retrieval
backend can be picked independently. Unknown config values raise
ValueError — silent fallback to native ended with 1.6a.

Two entry points:
- `build_retrieval_backend(index_dir, config, ...)` — caller supplies
  index_dir and the config dict explicitly. Used by tests and any caller
  with its own config source.
- `make_backend_for_agent(agent_root, ...)` — reads `<agent_root>/config.json`,
  extracts `retrieval_*` keys, derives `index_dir = agent_root/state/memory_index`,
  delegates to `build_retrieval_backend`. The path production code uses
  (1.6d wiring) so config flags in agent's config.json actually take
  effect.
"""

from __future__ import annotations

import json
import logging
import pathlib
from typing import Optional

from .base import HybridFuser, RetrievalBackend, TextIndex, VectorIndex
from .grafeo import GrafeoHybridFuser, GrafeoTextIndex, GrafeoVectorIndex
from .native import NativeHybridFuser, NativeTextIndex, NativeVectorIndex

log = logging.getLogger(__name__)


def build_retrieval_backend(
    index_dir: pathlib.Path,
    config: Optional[dict] = None,
    model_name: str = "",
    dimensions: int = 384,
) -> RetrievalBackend:
    """Compose a RetrievalBackend from an explicit config dict. See module docstring."""
    cfg = config or {}
    vector_kind = cfg.get("retrieval_vector", "native")
    text_kind = cfg.get("retrieval_text", "native")
    vector = _build_vector(vector_kind, index_dir, model_name, dimensions)
    text = _build_text(text_kind, index_dir)
    fuser = _build_fuser(cfg.get("retrieval_fusion", "custom"))
    return RetrievalBackend(
        vector=vector, text=text, fuser=fuser,
        backend_id=backend_id_from_config(cfg),
    )


def backend_id_from_config(cfg: dict) -> str:
    """The pair of channel implementations, as one comparable string.

    The fuser is deliberately not part of it: it does not write anything, so
    changing it cannot make a stored index answer wrongly.
    """
    return "%s+%s" % (cfg.get("retrieval_vector", "native"), cfg.get("retrieval_text", "native"))


def _read_agent_config(agent_root: pathlib.Path) -> dict:
    config_path = agent_root / "config.json"
    if not config_path.exists():
        return {}
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.debug("Could not read %s, using empty config: %s", config_path, e)
        return {}
    return cfg if isinstance(cfg, dict) else {}


def resolve_backend_id(agent_root: pathlib.Path) -> str:
    """What `make_backend_for_agent` would build for this agent, named.

    Exists so a caller that needs the answer *before* the backend is built — the
    rebuild decision runs first — reads it from the same place the factory does,
    rather than growing a second opinion about what the config means.
    """
    return backend_id_from_config(_read_agent_config(agent_root))


def make_backend_for_agent(
    agent_root: pathlib.Path,
    model_name: str = "",
    dimensions: Optional[int] = None,
) -> RetrievalBackend:
    """Build a RetrievalBackend for an agent, reading `retrieval_*` flags from its config.json.

    This is the production entry point — every call-site that used to call
    `make_native_backend(index_dir)` directly should switch to this so that
    `retrieval_vector` / `retrieval_text` / `retrieval_fusion` keys in
    `<agent_root>/config.json` actually take effect.

    Missing config.json or unreadable file → empty config → native default.

    `dimensions` resolution:
    1. If passed explicitly, use that. Callers that already have an
       embedding provider in scope (agent_manager._sync_index,
       tools/core.memory_search) should pass `dimensions=provider.dimensions`
       directly — that's the cheapest and most correct path.
    2. If omitted, the helper derives `dimensions` from the agent's
       effective `MemoryConfig.embedding_model` via the embedding-provider
       singleton (no hardcoded constant). The singleton is loaded once at
       startup by agent_manager so this is an instant lookup, not a fresh
       model load.

    `model_name` (vector-channel embedding-model identifier, stored on
    GrafeoVectorIndex's _RetrievalSchema node) follows the same fallback:
    explicit arg first, then `MemoryConfig.embedding_model` from the agent's
    effective config.
    """
    cfg = _read_agent_config(agent_root)
    # Only pass through retrieval_* keys; everything else is unrelated.
    retrieval_cfg = {k: v for k, v in cfg.items() if k.startswith("retrieval_")}

    index_dir = agent_root / "state" / "memory_index"

    # Only derive when caller didn't supply dimensions — `model_name` is
    # an optional Schema-node identifier and stays "" when not given (matches
    # NativeVectorIndex semantics; GrafeoVectorIndex skips Schema write on
    # empty model_name). Deriving model_name unconditionally would force
    # an embedding-provider load in tests that pass dimensions explicitly.
    if dimensions is None:
        from ..index_meta import read_meta
        from ..memory import KNOWN_EMBEDDING_DIMENSIONS
        from ..memory_config import get_memory_config

        cfg_model = get_memory_config(cfg).embedding_model
        resolved = False
        if cfg_model not in KNOWN_EMBEDDING_DIMENSIONS:
            hdr = read_meta(index_dir / "index_meta.json").get("header") or {}
            stored_dim = int(hdr.get("dimensions") or 0)
            stored_model = hdr.get("model_name") or ""
            if stored_dim > 0 and (not stored_model or stored_model == cfg_model):
                derived_model, dimensions = cfg_model, stored_dim
                resolved = True
        if not resolved:
            derived_model, dimensions = _derive_embedding_metadata(cfg)
        if not model_name:
            model_name = derived_model

    return build_retrieval_backend(
        index_dir,
        config=retrieval_cfg,
        model_name=model_name,
        dimensions=dimensions,
    )


def _derive_embedding_metadata(agent_config: dict) -> tuple[str, int]:
    """Look up the agent's embedding model + its vector dimension without loading weights when known.

    Reads `MemoryConfig` from the agent's effective config (with global
    defaults). Consults `KNOWN_EMBEDDING_DIMENSIONS` before falling back to
    `provider.dimensions` so cheap calls (`forget`, cached queries) never load `bge-m3`.
    """
    from ..memory import KNOWN_EMBEDDING_DIMENSIONS, get_embedding_provider
    from ..memory_config import get_memory_config
    from ...providers.base import ModelNotCachedError

    mem_cfg = get_memory_config(agent_config)
    model_name = mem_cfg.embedding_model

    known_dim = KNOWN_EMBEDDING_DIMENSIONS.get(model_name)
    if known_dim is not None:
        return model_name, known_dim

    provider = get_embedding_provider(
        model_name=model_name,
        local_files_only=True,
    )
    try:
        return provider.model_name, provider.dimensions
    except ModelNotCachedError:
        # What the user sees: nothing — the backend builds with a placeholder
        # width; a real load (once the model is downloaded) rebuilds it.
        log.info(
            "Retrieval backend: embedding model %s not cached, using known width",
            model_name,
        )
        return model_name, KNOWN_EMBEDDING_DIMENSIONS.get(model_name, 384)


def _grafeo_path(index_dir: pathlib.Path) -> pathlib.Path:
    """Per-agent Grafeo retrieval DB lives next to the FAISS state dir.

    Co-locating under <index_dir>/grafeo/ keeps the rollback story simple
    (delete one directory) and parallels the SQLite/Grafeo split for the
    graph backend.
    """
    return index_dir / "grafeo"


def _build_vector(
    kind: str,
    index_dir: pathlib.Path,
    model_name: str,
    dimensions: int,
) -> VectorIndex:
    if kind == "native":
        return NativeVectorIndex(
            index_dir, model_name=model_name, dimensions=dimensions
        )
    if kind == "grafeo":
        return GrafeoVectorIndex(
            _grafeo_path(index_dir),
            dimensions=dimensions,
            model_name=model_name,
        )
    raise ValueError(
        f"Unknown retrieval_vector={kind!r}. Valid: 'native', 'grafeo'."
    )


def _build_text(kind: str, index_dir: pathlib.Path) -> TextIndex:
    if kind == "native":
        return NativeTextIndex(index_dir)
    if kind == "grafeo":
        return GrafeoTextIndex(_grafeo_path(index_dir))
    raise ValueError(
        f"Unknown retrieval_text={kind!r}. Valid: 'native', 'grafeo'."
    )


def _build_fuser(kind: str) -> HybridFuser:
    if kind == "custom":
        return NativeHybridFuser()
    if kind == "grafeo":
        return GrafeoHybridFuser()
    raise ValueError(
        f"Unknown retrieval_fusion={kind!r}. Valid: 'custom', 'grafeo'."
    )
