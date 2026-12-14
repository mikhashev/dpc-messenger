"""Retrieval backend abstractions (ADR-024 Phase 1.6a).

Three independent ABCs (VectorIndex, TextIndex, HybridFuser) composed into a
single RetrievalBackend dataclass. Split (instead of one monolithic
RetrievalBackend ABC) enables mix-and-match: any Vector + any Text + any
Fuser implementation. Useful as an escape hatch — e.g., Grafeo vector +
native BM25 + custom RRF while Phase B human grading runs on text channel.

Contract invariants common to VectorIndex and TextIndex:

- Lifecycle: __init__ -> load() -> (add | search | remove)* -> save()
- Empty index: load() returns False when nothing on disk; search() returns []
  (never raises) when the index is empty.
- Thread-safety: implementations are NOT required to be thread-safe, and that has
  not changed. What changed on 2026-08-12 is who owns the coordination: every
  production mutation now runs on one serial writer per index directory
  (`dpc_agent/index_writer.py`), so callers no longer serialise themselves and
  "last writer wins" no longer describes this system. Readers are deliberately
  outside that queue and rely on saves being atomic instead.
- Concurrent writers: one per directory per process, by construction. Across
  processes nothing coordinates — see `index_writer`'s docstring.
- save() semantics: file-based backends persist to disk; self-persistent
  backends (Grafeo) may make this a no-op since state is already durable.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

import numpy as np


@dataclass
class VectorAddItem:
    """One item to add to a vector index."""
    vector: np.ndarray  # shape (D,) or (1, D)
    meta: dict


@dataclass
class TextAddItem:
    """One item to add to a text index."""
    text: str
    meta: dict


@dataclass
class FusionResult:
    """Result of HybridFuser.fuse() — chunk meta + fused score + source channel."""
    chunk_meta: dict
    score: float
    source: str


class VectorIndex(ABC):
    """Vector index backend (FAISS HNSW / Grafeo HNSW / etc).

    See module docstring for lifecycle, empty, and thread-safety contracts.
    """

    @abstractmethod
    def add(self, items: List[VectorAddItem]) -> None:
        """Add one or many vectors. Empty input is a no-op."""

    @abstractmethod
    def search(self, query_vector: np.ndarray, top_k: int) -> List[Tuple[dict, float]]:
        """Search by vector. Empty index returns []. Output: (meta, score) tuples."""

    @abstractmethod
    def remove_by_source(self, source_file: str) -> int:
        """Remove items where meta['source_file'] == source_file. Returns removed count."""

    def remove_by_sources(self, source_files: Iterable[str]) -> int:
        """Remove several sources, rebuilding whatever needs rebuilding once.

        Removal is the expensive half of an incremental pass, and it is expensive per
        call rather than per item: every backend here has to put its structure back
        together afterwards. Measured on a live pass, one agent removed 298 sources in
        505.9 s while another embedded twice as many documents in 4.0 s and removed
        none. So the count that matters is rebuilds, and there should be one.

        This default is correct and is not the point — it rebuilds N times. Backends
        override it.
        """
        return sum(self.remove_by_source(s) for s in dict.fromkeys(source_files))

    def source_rows(self) -> "Optional[Dict[str, List[dict]]]":
        """The stored metas grouped by meta['source_file'], or None if unlistable.

        The startup sync reads it to find keys held twice and keys whose file is gone;
        None makes it skip that check rather than guess.
        """
        return None

    def keep_one_row_per_source(self, source_files: Iterable[str], is_current) -> Set[str]:
        """For each key keep its last row whose meta `is_current` accepts, drop the rest.

        Returns the keys for which no row was accepted; all their rows are gone and the
        caller re-embeds them. This default keeps nothing — always correct, never cheap —
        and backends that can drop a single row override it.
        """
        keys = set(source_files)
        self.remove_by_sources(keys)
        return keys

    @abstractmethod
    def save(self) -> None:
        """Persist to disk. No-op for self-persistent backends."""

    @abstractmethod
    def load(self) -> bool:
        """Load from disk. False if empty/missing."""

    @abstractmethod
    def clear(self) -> None:
        """Drop all in-memory data."""

    @property
    @abstractmethod
    def total_items(self) -> int:
        """Item count."""

    def needs_rebuild(self, model_name: str, max_tokens: Optional[int] = None,
                      dimensions: Optional[int] = None) -> bool:
        """Embedding-model-change detector. Default: no detection (always False).

        Vector backends MAY override to compare stored model identifier,
        window (`max_tokens`) and vector width against these arguments and
        return True when a stored value differs. Used by
        model_swap.py for the prompt-on-model-change UX.
        """
        return False

    def set_dimensions(self, dimensions: int) -> None:
        """Set vector width before first write when it was deferred at init."""
        pass


class TextIndex(ABC):
    """Text/BM25 index backend (bm25s / Grafeo native BM25 / etc).

    Same lifecycle / empty / thread-safety semantics as VectorIndex.
    """

    @abstractmethod
    def add(self, items: List[TextAddItem]) -> None:
        """Add documents. Implementations may rebuild the underlying index."""

    @abstractmethod
    def search(self, query: str, top_k: int) -> List[Tuple[dict, float]]:
        """Search by text query. Empty index returns []. Output: (meta, score) tuples."""

    @abstractmethod
    def remove_by_source(self, source_file: str) -> int:
        """Remove docs where meta['source_file'] == source_file. Returns removed count."""

    def remove_by_sources(self, source_files: Iterable[str]) -> int:
        """Remove several sources with one corpus rebuild. See VectorIndex."""
        return sum(self.remove_by_source(s) for s in dict.fromkeys(source_files))

    def source_rows(self) -> "Optional[Dict[str, List[dict]]]":
        """Stored metas by key, or None. See VectorIndex.source_rows."""
        return None

    def sources_missing_full_text(self) -> Set[str]:
        """Keys whose row is indexed on less than the document. Empty by default.

        Native BM25 indexes written before it kept its own full texts answer with
        every key; the startup sync re-adds those rows' text, without re-embedding.
        """
        return set()

    @abstractmethod
    def save(self) -> None:
        """Persist to disk. No-op for self-persistent backends."""

    @abstractmethod
    def load(self) -> bool:
        """Load from disk. False if empty/missing."""

    @abstractmethod
    def clear(self) -> None:
        """Drop all in-memory data."""

    @property
    @abstractmethod
    def total_items(self) -> int:
        """Document count."""


class HybridFuser(ABC):
    """Fuses results from vector + text + graph channels into one ranked list.

    Native impl: Reciprocal Rank Fusion with layer-priority weights.
    Grafeo impl (Phase 1.6b): Grafeo's native hybrid_search.

    Dedup policy (by source_file) and layer weighting live inside the fuser,
    not in the backends — fusers may legitimately apply different policies.
    """

    @abstractmethod
    def fuse(
        self,
        vector_results: List[Tuple[dict, float]],
        text_results: List[Tuple[dict, float]],
        graph_results: Optional[List[Tuple[dict, float]]] = None,
    ) -> List[FusionResult]:
        """Merge channels into a single deduplicated ranked list."""


@dataclass
class RetrievalBackend:
    """Composite: bundles one VectorIndex + one TextIndex + one HybridFuser.

    Independent components — callers can build heterogeneous combinations
    (e.g., Grafeo vector + native text + custom fuser) via the factory.
    """
    vector: VectorIndex
    text: TextIndex
    fuser: HybridFuser
    # Which implementations these are, as one string. Stored in the index meta so a
    # later run can tell that the index it found was built by a different backend —
    # the hashes alone cannot, they describe the corpus and not who indexed it.
    backend_id: str = ""

    def load(self) -> bool:
        """Load both indexes. True only if BOTH loaded successfully."""
        v_loaded = self.vector.load()
        t_loaded = self.text.load()
        return v_loaded and t_loaded

    def save(self) -> None:
        """Persist both indexes."""
        self.vector.save()
        self.text.save()
