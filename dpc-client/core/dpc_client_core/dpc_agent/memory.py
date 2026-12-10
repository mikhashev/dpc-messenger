"""
DPC Agent — Memory.

Adapted from Ouroboros memory.py for DPC Messenger integration.
Key changes:
- Uses agent_root instead of drive_root (all in ~/.dpc/agent/)
- Removed chat_history that relied on Telegram format
- Simplified for DPC's use case

Manages:
- Scratchpad: Working memory for the agent
- Identity: Persistent self-understanding
- Dialogue summary: Key moments from conversations
- Knowledge base: Accumulated wisdom by topic
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import re
import sys
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .. import cpu_work as _cpu_work
from ..resource_snapshot import module_tensor_mb as _module_tensor_mb
from .utils import (
    utc_now_iso, read_text, write_text, append_jsonl, short,
    get_agent_root, ensure_agent_dirs, auto_commit_agent_change
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# _meta.json — Access Registry (ADR-010, Component 1)
# ---------------------------------------------------------------------------

@dataclass
class FileMeta:
    # Reads. Until now these were bumped by writes, because update_access had exactly
    # one caller and it sat in write_file — so a document written once and read fifty
    # times counted as accessed once, and consolidation offered to archive it.
    last_accessed: str = ""
    access_count: int = 0
    # Writes, kept separately rather than folded in. Consolidation needs both: a
    # document nobody has read yet is not stale if it was written this morning, and
    # without a write date the only way to know it is fresh is to miscount it as read.
    last_written: str = ""
    write_count: int = 0
    last_verified: str = ""
    tags: List[str] = field(default_factory=list)
    summary: str = ""
    source_layer: str = "L5"
    project: str = ""
    stale: bool = False


_FRONT_MATTER = re.compile(r"\A---\s*\n.*?\n---\s*(\n|$)", re.DOTALL)
_LINE_MARKERS = re.compile(r"(?m)^[ 	]*(?:#{1,6}[ 	]+|[-*+][ 	]+|>[ 	]*)")


def one_line_summary(text: str, limit: int = 300) -> str:
    """Flatten a document head into a single line fit for a list entry.

    `summary` is stored and rendered as one bullet in _index.md, but it was filled
    with the first thousand characters of the document verbatim - headings, blank
    lines and all. Clipping that by length cut through the middle of markdown, so
    a foreign `## Executive Summary` landed in the index as if it were a section of
    the index itself. Everything that puts a summary into a flat context goes
    through here.
    """
    if not text:
        return ""
    text = _FRONT_MATTER.sub("", text)
    text = _LINE_MARKERS.sub("", text)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,.;:-") + "..."


def _meta_path_for(knowledge_file: pathlib.Path) -> pathlib.Path:
    return knowledge_file.parent / "_meta.json"


_BACKFILL_SKIP = {"_meta.json", "_index.md"}


def backfill_meta(knowledge_dir: pathlib.Path) -> Dict[str, dict]:
    """Scan knowledge dir and create _meta.json entries for all files."""
    data: Dict[str, dict] = {}
    if not knowledge_dir.is_dir():
        return data
    for f in sorted(knowledge_dir.iterdir()):
        if not f.is_file() or f.name in _BACKFILL_SKIP:
            continue
        try:
            content = f.read_text(encoding="utf-8", errors="replace")[:1000]
        except OSError:
            content = ""
        tags = [t for t in f.stem.replace("_", "-").split("-") if len(t) > 2]
        meta = FileMeta(summary=one_line_summary(content), tags=tags, source_layer="L5")
        data[f.name] = asdict(meta)
    if data:
        write_all_meta(knowledge_dir, data)
        log.info("Backfilled _meta.json with %d entries", len(data))
    return data


def _parse_stamp(ts: str):
    """Read a stored stamp as an aware time, whatever shape it was written in.

    Everything downstream compares these against an aware `now`, and a stamp
    without an offset — a bare `2026-08-17`, which a hand-written entry may
    carry — parses naive and makes that comparison raise. This is the one
    place every reader of these stamps goes through, so treating an offsetless
    value as UTC here is what keeps a single malformed line in one agent's
    `_meta.json` from reaching the agent constructor.
    """
    from datetime import datetime, timezone
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def last_touched(entry: dict):
    """The most recent time anyone wanted this document, by reading or by writing.

    Everything that asks how current a document is — the index sections, staleness,
    archive proposals — has to ask this and not either half alone. Reads alone would
    call every newly written document stale; writes alone is what the code did while
    calling the number reads.
    """
    stamps = [t for t in (_parse_stamp(entry.get("last_accessed", "")),
                          _parse_stamp(entry.get("last_written", ""))) if t]
    return max(stamps) if stamps else None


def _migrate_legacy_access(data: Dict[str, dict]) -> bool:
    """Move the old access numbers to the column they always described.

    Every one of them was produced by a write: update_access had a single caller and
    it lived in write_file. So this is not a guess about which events were which — it
    is the whole history moving to its correct name. Entries already carrying a write
    date have been through this and are left alone.

    Returns whether anything moved, so the caller knows to persist it.
    """
    moved = False
    for entry in data.values():
        if not isinstance(entry, dict) or "last_written" in entry:
            continue
        entry["last_written"] = entry.get("last_accessed", "")
        entry["write_count"] = entry.get("access_count", 0)
        entry["last_accessed"] = ""
        entry["access_count"] = 0
        moved = True
    return moved


def read_all_meta(knowledge_dir: pathlib.Path) -> Dict[str, dict]:
    meta_path = knowledge_dir / "_meta.json"
    if not meta_path.exists():
        return backfill_meta(knowledge_dir)
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        log.warning("Corrupt _meta.json, returning empty")
        return {}
    if isinstance(data, dict) and _migrate_legacy_access(data):
        log.info("Moved legacy access counts to write counts in %s", meta_path)
        try:
            write_all_meta(knowledge_dir, data)
        except OSError:
            pass  # in-memory result is still correct; next write persists it
    return data


def write_all_meta(knowledge_dir: pathlib.Path, data: Dict[str, dict]) -> None:
    meta_path = knowledge_dir / "_meta.json"
    meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def read_file_meta(knowledge_dir: pathlib.Path, filename: str) -> FileMeta:
    all_meta = read_all_meta(knowledge_dir)
    entry = all_meta.get(filename, {})
    return FileMeta(**{k: v for k, v in entry.items() if k in FileMeta.__dataclass_fields__})


def write_file_meta(knowledge_dir: pathlib.Path, filename: str, meta: FileMeta) -> None:
    all_meta = read_all_meta(knowledge_dir)
    all_meta[filename] = asdict(meta)
    write_all_meta(knowledge_dir, all_meta)


def update_access(knowledge_dir: pathlib.Path, filename: str) -> None:
    """Record that this document was read. Called from read_file, and only from there."""
    meta = read_file_meta(knowledge_dir, filename)
    meta.last_accessed = utc_now_iso()
    meta.access_count += 1
    write_file_meta(knowledge_dir, filename, meta)
    # The index is deliberately not regenerated here. A read is not a change to the
    # knowledge, but it does move the file into the newest bucket, and regenerating
    # on every read reordered the block sitting ahead of the history - three reads
    # in one turn rewrote it three times. Rebuilding belongs to writes and to
    # consolidation (ADR-010 Tier 1).


def record_write(knowledge_dir: pathlib.Path, filename: str,
                 content: Optional[str] = None) -> None:
    """Record that this document was written.

    Separate from update_access because the two answer different questions.
    Consolidation asks "has anyone wanted this lately", and a write is the author
    saying so while a read is a reader saying so — but only the write used to be
    counted, under the reader's name.

    Given the new content, the summary follows it on every write. It used to be
    set on the first write only, so the index kept describing the first draft.
    """
    meta = read_file_meta(knowledge_dir, filename)
    meta.last_written = utc_now_iso()
    meta.write_count += 1
    if content is not None:
        meta.summary = content[:1000].strip()
        # Tags come from the file name, which a rewrite does not change.
        if not meta.tags:
            meta.tags = [t for t in pathlib.Path(filename).stem.replace("_", "-").split("-")
                         if len(t) > 2]
    write_file_meta(knowledge_dir, filename, meta)
    try:
        generate_smart_index(knowledge_dir)
    except Exception:
        pass


def generate_smart_index(knowledge_dir: pathlib.Path) -> str:
    """Generate _index.md with Active/Recent/Reference/Stale sections from _meta.json."""
    all_meta = read_all_meta(knowledge_dir)
    if not all_meta:
        return ""

    # The reference is the newest thing in the base, not the wall clock. This file
    # sits in the cached system block ahead of the whole conversation history, so
    # bucketing against `now` meant the same knowledge rendered differently once a
    # day boundary passed - a changed prefix, a cold turn for every agent, and no
    # knowledge changed. Deriving it from the data makes the bytes a function of
    # _meta.json alone: two starts on unchanged knowledge produce the same file.
    touch_times = [t for t in (last_touched(e) for e in all_meta.values()) if t]
    reference_time = max(touch_times) if touch_times else None
    active, recent, reference, stale = [], [], [], []

    for fname, entry in all_meta.items():
        # Normalised on the way out too: the stores written before this existed
        # still hold raw document heads, and they are only rewritten when an
        # agent's _meta.json is rebuilt from scratch.
        summary = one_line_summary(entry.get("summary", ""), 160)
        title = fname.replace(".md", "").replace("_", " ").replace("-", " ").title()
        touched = last_touched(entry)
        if touched is None or reference_time is None:
            reference.append((fname, title, summary, ""))
            continue
        ts = touched.isoformat()
        days = (reference_time - touched).days
        line_data = (fname, title, summary, ts)
        if days == 0:
            active.append(line_data)
        elif days <= 7:
            recent.append(line_data)
        elif days > 30:
            stale.append(line_data)
        else:
            reference.append(line_data)

    # Within a section the order is the file name, not the order of keys in
    # _meta.json. That file is rewritten on every read, so leaning on its key order
    # would leave one more way for these bytes to move without the knowledge moving.
    for bucket in (active, recent, reference, stale):
        bucket.sort(key=lambda item: item[0])

    lines = ["# Knowledge Index", ""]
    for section, items, show_summary in [
        ("Active (today)", active, True),
        ("Recent (7 days)", recent, True),
        ("Reference", reference, True),
        ("Stale (30+ days)", stale, False),
    ]:
        if not items:
            continue
        lines.append(f"## {section}")
        for fname, title, summary, ts in items:
            if show_summary and summary:
                lines.append(f"- **{title}** — {summary}")
            elif not show_summary and ts:
                try:
                    accessed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    lines.append(f"- {title} (stale, last: {accessed.date().isoformat()})")
                except (ValueError, TypeError):
                    lines.append(f"- {title}")
            else:
                lines.append(f"- {title}")
        lines.append("")

    content = "\n".join(lines)
    index_path = knowledge_dir / "_index.md"
    index_path.write_text(content, encoding="utf-8")
    return content


def refresh_summaries(knowledge_dir: pathlib.Path, apply: bool = True) -> Dict[str, int]:
    """Bring every stored summary back in line with its file, then rebuild the index.

    For stores written while record_write still froze the summary at the first
    write. Entries whose file is gone are left as they are, and files without an
    entry are not added: both are someone else's question. Only `summary` moves.
    """
    counts = {"changed": 0, "unchanged": 0, "missing_file": 0}
    # Read raw rather than through read_all_meta: that one may persist a legacy
    # migration or a backfill, and a dry run must write nothing.
    meta_path = knowledge_dir / "_meta.json"
    try:
        all_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.warning("refresh_summaries: unreadable %s, skipped", meta_path)
        return counts
    if not isinstance(all_meta, dict):
        return counts
    for fname, entry in all_meta.items():
        path = knowledge_dir / fname
        if not isinstance(entry, dict) or not path.is_file():
            counts["missing_file"] += 1
            continue
        fresh = path.read_text(encoding="utf-8", errors="replace")[:1000].strip()
        if entry.get("summary", "") == fresh:
            counts["unchanged"] += 1
            continue
        entry["summary"] = fresh
        counts["changed"] += 1
    if apply and counts["changed"]:
        # Temp file and rename, so a crash mid-write cannot leave half a registry.
        tmp = meta_path.with_name(meta_path.name + ".tmp")
        tmp.write_text(json.dumps(all_meta, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, meta_path)
        generate_smart_index(knowledge_dir)
    return counts


# ---------------------------------------------------------------------------
# Embedding Provider (ADR-010, MEM-3.1)
# ---------------------------------------------------------------------------

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"
# Known vector width per model, for a caller that must answer without loading
# the model (retrieval/factory.py, when the model isn't cached yet).
KNOWN_EMBEDDING_DIMENSIONS = {"BAAI/bge-m3": 1024}

_singleton_providers: Dict[str, "EmbeddingProvider"] = {}
_singleton_lock = threading.Lock()

#: ADR-055 S4: with `[background_models] model_child` on, the model runs in this module's model
#: children instead of in this process. The service imports it at start (and wires the switch), so a
#: process that never did has neither the switch on nor a child to stop.
_EMBEDDING_CHILD_MODULE = "dpc_client_core.dpc_agent.embedding_model_child"

DEFAULT_IDLE_UNLOAD_S: float = 300.0
_embedding_idle_unload_fn: Optional[Callable[[], float]] = None


def set_embedding_idle_unload_source(source: Optional[Callable[[], float]]) -> None:
    """Register where EmbeddingProvider reads `[memory] idle_unload_s` (seconds, 0 = never)."""
    global _embedding_idle_unload_fn
    _embedding_idle_unload_fn = source


def shutdown_unload_embedding_models() -> None:
    """Cancel idle timers and unload all singleton embedding providers on service shutdown; stop
    their model children (ADR-055 S4)."""
    with _singleton_lock:
        providers = list(_singleton_providers.values())
    for provider in providers:
        try:
            provider.unload()
        except Exception as e:
            log.warning("Error unloading embedding model %s during shutdown: %s",
                        getattr(provider, "model_name", "?"), e)
    child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
    if child_mod is not None:
        child_mod.shutdown_children()

#: The node's `[memory] embedding_device` from config.ini, handed over once by the
#: service at start (`set_node_embedding_device`) — the only source of the setting:
#: the per-profile copies were migrated into config.ini once and retired. None means
#: "auto": the automatic choice, cuda then mps then cpu, resolved at first use.
_node_embedding_device: Optional[str] = None


def set_node_embedding_device(value: Optional[str]) -> None:
    """Record the node-wide embedding device; "auto" or None is the automatic choice."""
    global _node_embedding_device
    v = value.strip().lower() if isinstance(value, str) else "auto"
    _node_embedding_device = v if v in ("cpu", "cuda", "mps") else None


def _resolve_embedding_device(requested: Optional[str] = None) -> Optional[str]:
    """The device a request gets: the node's `[memory] embedding_device`, or None for auto.

    The model is one per process, so its device belongs to the node, not to an agent;
    the per-profile copies of this setting were migrated into config.ini once and
    retired, so nothing is overruled any more. A `requested` value from a caller that
    names one itself (no production caller does) is normalised — "auto" reads as
    None — and decides only while the node says auto.
    """
    if isinstance(requested, str) and requested.strip().lower() == "auto":
        requested = None
    return _node_embedding_device if _node_embedding_device is not None else requested


def get_embedding_provider(model_name: str = DEFAULT_EMBEDDING_MODEL, **kwargs) -> "EmbeddingProvider":
    """Return a singleton EmbeddingProvider per model_name to avoid duplicate GPU loads.

    Because it is a singleton, whoever asks first decides the settings and everyone
    after gets an object configured for someone else. max_tokens is the one setting
    where that silently matters — it decides where documents are cut — so a caller
    that states it is honoured on the shared instance rather than ignored. Queries and
    documents then pass through the same window, which is the only way their vectors
    are comparable. The device is resolved against the node's config.ini first
    (`_resolve_embedding_device`); no caller carries a device of its own any more —
    the per-profile copies were retired.
    """
    with _singleton_lock:
        if "device" in kwargs or _node_embedding_device is not None:
            kwargs["device"] = _resolve_embedding_device(kwargs.get("device"))
        if model_name not in _singleton_providers:
            provider = EmbeddingProvider(model_name=model_name, **kwargs)
            _singleton_providers[model_name] = provider
            if _node_embedding_device is not None:
                source = "[memory] embedding_device in config.ini"
            elif kwargs.get("device") is not None:
                # Only a caller that named a device itself (a test does; nothing in
                # the product does). Not "the automatic choice": it did not choose.
                source = "the first caller to name a device"
            else:
                source = "the automatic choice (cuda, then mps, then cpu)"
            # The stated device, not `provider.device`: resolving "auto" imports
            # torch, and the load line prints the resolved one anyway.
            log.info("Embedding model %s will run on %s, decided by %s",
                     model_name, kwargs.get("device") or "auto", source)
            return provider
        provider = _singleton_providers[model_name]
        requested = kwargs.get("max_tokens")
        if requested is not None and int(requested) != provider.max_tokens:
            provider.max_tokens = int(requested)
            if provider._model is not None:
                provider._apply_token_limit()
        wanted_device = kwargs.get("device")
        if wanted_device is not None and wanted_device != provider.device:
            # Unlike max_tokens, this one cannot be reconciled after the fact: the
            # weights are already on a device and moving them is not what a caller
            # asking for a provider expects to trigger. Saying so is the point —
            # the model is per process and the first caller fixed it, so a second
            # caller asking for something else must not read as if it were obeyed.
            log.warning(
                "Embedding model %s already loaded on %s; request for %s ignored "
                "(one model per process, first caller decides)",
                model_name, provider.device, wanted_device,
            )
        return provider


def loaded_embedding_device() -> Optional[str]:
    """The device of the embedding provider when its model is already loaded in this
    process, else None.

    Read off the loaded provider only, never by resolving "auto": that imports torch,
    and the caller that asks (BackgroundModelsService.get_background_model_config,
    for the status line under the form's select) must stay a cheap attribute read —
    it runs in the command loop, and before the first use nothing knows the resolved
    device. A loaded provider's `device` cannot newly import torch: the load already
    did. The model is one per process, so one loaded provider answers for the node.
    """
    with _singleton_lock:
        for provider in _singleton_providers.values():
            if provider._model is not None:
                return provider.device
    child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
    return child_mod.device_in_use() if child_mod is not None else None


def loaded_embedding_models() -> List[Dict[str, Any]]:
    """Read-only snapshot of the loaded embedding models, in-process or in their model children
    (never resolves auto/torch)."""
    with _singleton_lock:
        providers = list(_singleton_providers.values())
    child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
    children = child_mod.loaded_models() if child_mod is not None else []
    pid = os.getpid()
    models: List[Dict[str, Any]] = []
    for provider in providers:
        model = getattr(provider, "_model", None)
        if model is None:
            continue
        if getattr(provider, "_gated", False):
            card = getattr(provider, "_card", None)
            device = "cuda" if (card is not None and getattr(card, "on_gpu", False)) else "cpu"
        else:
            device = getattr(provider, "_device", None) or "cpu"
        if str(device).startswith("cuda"):
            location = "vram"
        elif device == "mps":
            location = "unified"
        else:
            location = "ram"
        tensor_mb = _module_tensor_mb(model)
        models.append(
            {
                "kind": "embedding",
                "name": provider.model_name,
                "model": provider.model_name,
                "location": location,
                "device": device,
                "in_process": True,
                "ram_mb": tensor_mb if location != "vram" else None,
                "vram_mib": tensor_mb if location == "vram" else None,
                "pid": pid,
            }
        )
    return models + children


def _embedding_cache_root() -> pathlib.Path:
    """``~/.dpc/cache/embeddings`` (under DPC_HOME when set). Tests point it at tmp_path."""
    from dpc_protocol.paths import dpc_home
    return dpc_home() / "cache" / "embeddings"


#: Cache files already reported for a wrong length, so each is logged once.
_wrong_length_reported: set = set()


class _EmbeddingDiskCache:
    """Content-addressed embedding cache shared across all agents.

    Path: ``<root>/<quoted model name>/<max_tokens>/<sha256(text)[:16]>.bin``, raw
    float32. The text alone was the key once, so a model or window change got the old
    vectors back; the root-level files of that layout are never read. float32 because
    the index stores float32: a hit must give the same numbers as a fresh encode.
    """

    def __init__(self, cache_dir: Optional[pathlib.Path] = None):
        import numpy as _np
        self._np = _np
        self._dir = cache_dir if cache_dir is not None else _embedding_cache_root()
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, text: str, model_name: str, max_tokens: int) -> pathlib.Path:
        import hashlib
        from urllib.parse import quote
        # quote() is reversible, so two model names never share a directory.
        return (self._dir / quote(model_name, safe="") / str(int(max_tokens))
                / f"{hashlib.sha256(text.encode()).hexdigest()[:16]}.bin")

    def get(self, text: str, model_name: str, max_tokens: int, dimensions: Optional[int]):
        """The stored vector, or None. A length other than `dimensions` is a miss."""
        path = self._path(text, model_name, max_tokens)
        try:
            vector = self._np.fromfile(path, dtype=self._np.float32)
        except Exception:
            return None
        if dimensions is None or vector.size != dimensions:
            if dimensions is not None and str(path) not in _wrong_length_reported:
                _wrong_length_reported.add(str(path))
                log.warning("Embedding cache file %s holds %d values, model %s gives %d — recomputing",
                            path, vector.size, model_name, dimensions)
            return None
        return vector

    def has(self, text: str, model_name: str, max_tokens: int,
            dimensions: Optional[int] = None) -> bool:
        """Whether a valid-width vector is stored for `text`."""
        path = self._path(text, model_name, max_tokens)
        if not path.is_file():
            return False
        if dimensions is not None:
            try:
                return path.stat().st_size == int(dimensions) * 4
            except OSError:
                return False
        return True

    def put(self, text: str, model_name: str, max_tokens: int, vector) -> None:
        path = self._path(text, model_name, max_tokens)
        tmp = path.with_name(f"{path.stem}.{threading.get_ident()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._np.asarray(vector, dtype=self._np.float32).tofile(tmp)
            tmp.replace(path)
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)


_disk_cache: Optional["_EmbeddingDiskCache"] = None
_disk_cache_lock = threading.Lock()


def _get_disk_cache() -> "_EmbeddingDiskCache":
    global _disk_cache
    if _disk_cache is None:
        with _disk_cache_lock:
            if _disk_cache is None:
                _disk_cache = _EmbeddingDiskCache()
    return _disk_cache


_OOM_MARKERS = ("out of memory", "outofmemory", "cuda error", "cublas_status_alloc_failed")


def _is_out_of_memory(exc: Exception) -> bool:
    """Recognise an allocation failure without importing torch just to ask.

    Matched on the message rather than the type because the same condition surfaces as
    torch.cuda.OutOfMemoryError, a bare RuntimeError, or a MemoryError depending on
    backend and platform.
    """
    if isinstance(exc, MemoryError):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(marker in text for marker in _OOM_MARKERS)


def _release_device_memory() -> None:
    """Hand freed blocks back before retrying, or the retry meets the same ceiling.

    Both accelerators keep a caching allocator, so a block we stopped using is still
    held by the process until the cache is emptied. On Apple Silicon that memory is
    shared with the system rather than a separate pool, which makes returning it
    matter more, not less. ROCm answers to torch.cuda, so it needs no branch of its
    own. Every call is optional: an older torch without torch.mps, or no torch at
    all, only costs us the retry we were going to attempt anyway.
    """
    try:
        import torch
    except Exception:
        return
    for release in (
        lambda: torch.cuda.is_available() and torch.cuda.empty_cache(),
        lambda: torch.backends.mps.is_available() and torch.mps.empty_cache(),
    ):
        try:
            release()
        except Exception:
            pass


#: The card lease figures for the embedding model (ADR-052 3.4). Per document (one document is one
#: text, up to max_tokens): on the card 523 documents took 4.2 s (2026-08-18, about 0.008 s each), so
#: 0.05 is a conservative start that each compute call on the card replaces with what it measures; on
#: the CPU 37-100 ms per 800-token chunk and up to ~7 s for a long document, so 1.0 s. A move of bge-m3
#: (1.1-2.2 GB) to or from the card: 3 s, conservative.
_EMBEDDER_GPU_S_PER_ITEM = 0.05
_EMBEDDER_CPU_S_PER_ITEM = 1.0
_EMBEDDER_MOVE_S = 3.0
#: bge-m3 on the card in fp32, the larger of its two card dtypes (`_card_dtype`): 2.2 GB of weights.
_EMBEDDER_VRAM_MIB = {"BAAI/bge-m3": 2600}


@dataclass
class EmbeddingCacheCounters:
    """The disk-cache outcomes of one caller's `embed_batch` calls, for that caller's own summary.

    The provider is one per process and every agent's writer thread runs its pass on it, so the
    counts live on a per-pass object the caller creates and hands to each call — never on the
    provider, or two concurrent passes read each other's totals."""

    hits: int = 0
    misses: int = 0


class EmbeddingProvider:
    """Lazy-loading embedding provider. BGE-M3 via sentence-transformers + PyTorch.

    The device setting keeps its meaning (ADR-052 3.4; backlog THE-EMBEDDER-GLINER-AND-SKILL-
    EMBEDDINGS-TAKE-THE-GPU-OUTSIDE-THE-CARD-LEASE-...): `cpu` and `mps` load there and never ask for
    the card. `cuda`, and auto on a machine with CUDA, are lease-gated: the model loads on the CPU and
    is on the card only inside `card_stint`, bulk work that holds one card lease use
    (`managers.background_model_lease`). `embed` and `embed_batch` compute where the model is now and
    never wait for the card. The model is one per process, so every move and every compute call of a
    lease-gated model goes through the stint client's device lock."""

    _gpu_semaphore = threading.Semaphore(1)

    def __init__(self, model_name: str = DEFAULT_EMBEDDING_MODEL,
                 device: Optional[str] = None, max_tokens: int = 4096,
                 local_files_only: bool = True,
                 idle_unload_s: Optional[float] = None):
        self.model_name = model_name
        self.max_tokens = max_tokens
        self._device = device
        self._local_files_only = local_files_only
        self._model = None
        self._load_lock = threading.Lock()
        # The card lease client, built on first need when the device is lease-gated (`_card_client`).
        self._card = None
        self._gated: Optional[bool] = None
        self._card_lock = threading.Lock()
        self._idle_unload_s_override = idle_unload_s
        self._idle_lock = threading.Lock()
        self._idle_timer: Optional[threading.Timer] = None
        self._idle_epoch: int = 0
        self._active_calls: int = 0

    @property
    def device(self) -> str:
        if self._device:
            return self._device
        child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
        if child_mod is not None and child_mod.use_model_child():
            # In a model child the backend never imports torch to resolve auto (ADR-055 D7).
            return child_mod.device_label(self)
        try:
            import torch
            if torch.cuda.is_available():
                return "cuda"
            if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                return "mps"
        except ImportError:
            pass
        return "cpu"

    def _cpu_supports_bfloat16(self) -> bool:
        """Whether this CPU computes bfloat16 natively rather than emulating it.

        Both probes are private APIs and either may vanish; a missing probe means
        "assume not" rather than a failed load, because the wrong answer here costs
        speed and the wrong exception costs the index.
        """
        try:
            import torch
        except ImportError:
            return False
        for probe in (
            lambda: torch.cpu._is_avx512_bf16_supported(),
            lambda: torch.ops.mkldnn._is_mkldnn_bf16_supported(),
        ):
            try:
                if probe():
                    return True
            except Exception:
                continue
        return False

    def _torch_dtype(self):
        """The dtype to load in, per device, measured rather than assumed.

        On this box, bge-m3 on CPU: fp32 100 ms/chunk, **fp16 626** — six times
        slower, because x86 has no native fp16 compute and emulates it — and
        **bfloat16 37**, which the CPU does execute natively. So half precision is a
        penalty on CPU unless it is the half the hardware understands. Cosine between
        fp32 and bf16 vectors measured at 0.998-1.000 with retrieval order unchanged.

        cuda keeps fp16, which is what it has always used and what its kernels want.
        """
        return self._dtype_for(self.device)

    def _dtype_for(self, device: str):
        """The dtype for `device`, by the measurements in `_torch_dtype`."""
        try:
            import torch
        except ImportError:
            return None
        if device == "cuda":
            return torch.float16
        if device == "cpu" and self._cpu_supports_bfloat16():
            return torch.bfloat16
        return None

    # -- the card lease (ADR-052 3.4) --

    @property
    def lease_gated(self) -> bool:
        """Whether the card is reached only through the card lease: the setting, resolved, is `cuda`.
        Read once per provider (resolving auto imports torch)."""
        if self._gated is None:
            self._gated = self.device == "cuda"
        return self._gated

    @property
    def compute_device(self) -> str:
        """Where a compute call runs now: the setting's device, except that a lease-gated model is on
        the card only inside a stint that holds it, and on the CPU otherwise."""
        if not self.lease_gated:
            return self.device
        card = self._card
        return card.device if card is not None else "cpu"

    def _card_client(self):
        """The card lease client of a lease-gated model, built once; None for any other device."""
        if not self.lease_gated:
            return None
        if self._card is None:
            with self._card_lock:
                if self._card is None:
                    from ..managers.background_model_lease import BackgroundModelLease
                    self._card = BackgroundModelLease(
                        f"embedder:{self.model_name}", kind="embedding", engine="embedder",
                        display=f"Embedding model ({self.model_name.rsplit('/', 1)[-1]})",
                        vram_mib=_EMBEDDER_VRAM_MIB.get(self.model_name),
                        to_gpu=self._move_to_gpu, to_cpu=self._move_to_cpu,
                        gpu_s_per_item=_EMBEDDER_GPU_S_PER_ITEM, cpu_s_per_item=_EMBEDDER_CPU_S_PER_ITEM,
                        move_s=_EMBEDDER_MOVE_S,
                    )
        return self._card

    def _card_dtype(self):
        """The dtype on the card: the CPU weights' own bfloat16 when the card computes in it, else
        float32. Both round trips are exact (bf16 -> fp32 -> bf16 loses nothing), so the CPU weights
        after a stint are bit for bit the weights before it, and a vector does not depend on whether a
        stint ran: the cache key carries no device. fp16, a third cast, would round the weights for
        good on the way back."""
        import torch
        if self._dtype_for("cpu") is not torch.bfloat16:
            return torch.float32
        try:
            card_bf16 = bool(torch.cuda.is_bf16_supported())
        except Exception:
            card_bf16 = False
        return torch.bfloat16 if card_bf16 else torch.float32

    def _move_to_gpu(self) -> None:
        """Called by the stint client under its device lock, inside a granted lease use."""
        dtype = self._card_dtype()
        self._model.to(device="cuda", dtype=dtype)
        log.info("Embedding model %s moved to the card (%s) under the card lease",
                 self.model_name, str(dtype).replace("torch.", "").upper())

    def _move_to_cpu(self) -> None:
        """Called by the stint client under its device lock, before its use closes: back in the dtype
        it was loaded in. A model unloaded meanwhile has nothing left on the card."""
        if self._model is not None:
            import torch
            self._model.to(device="cpu", dtype=self._dtype_for("cpu") or torch.float32)
        _release_device_memory()

    def uncached(self, texts) -> int:
        """How many of `texts` the disk cache does not hold: what a bulk pass will really encode."""
        cache = _get_disk_cache()
        has = getattr(cache, "has", None)
        if has is None:
            return len(texts)
        window = int(self.max_tokens)
        if isinstance(cache, _EmbeddingDiskCache):
            dims = self.known_dimensions()
            return sum(1 for text in texts if not cache.has(text, self.model_name, window, dims))
        return sum(1 for text in texts if not has(text, self.model_name, window))

    # -- idle unload (ADR-052) --

    def _idle_unload_s(self) -> float:
        """Seconds of idleness before unloading; 0 = never."""
        if self._idle_unload_s_override is not None:
            try:
                raw = float(self._idle_unload_s_override)
            except (TypeError, ValueError):
                log.warning("Embedding model %s: idle_unload_s %r is not a number; disabling idle unload",
                            self.model_name, self._idle_unload_s_override)
                return 0.0
        elif _embedding_idle_unload_fn is not None:
            try:
                raw = float(_embedding_idle_unload_fn())
            except Exception:
                log.warning("Embedding model %s: [memory] idle_unload_s is unreadable; using %g s",
                            self.model_name, DEFAULT_IDLE_UNLOAD_S)
                return DEFAULT_IDLE_UNLOAD_S
        else:
            # Standalone tests/scripts without service wiring never auto-unload unexpectedly.
            return 0.0
        return float(raw) if raw > 0 else 0.0

    def _cancel_idle_timer(self) -> None:
        idle_lock = getattr(self, "_idle_lock", None)
        if idle_lock is None:
            return
        with idle_lock:
            self._idle_epoch = getattr(self, "_idle_epoch", 0) + 1
            timer = getattr(self, "_idle_timer", None)
            self._idle_timer = None
        if timer is not None:
            timer.cancel()

    @contextlib.contextmanager
    def _using(self):
        """Hold off idle unload for the duration of an operation, then arm the timer when idle."""
        idle_lock = getattr(self, "_idle_lock", None)
        if idle_lock is None:
            yield
            return
        with idle_lock:
            self._active_calls += 1
            self._idle_epoch += 1
            timer = self._idle_timer
            self._idle_timer = None
        if timer is not None:
            timer.cancel()
        try:
            yield
        finally:
            with idle_lock:
                self._active_calls = max(0, self._active_calls - 1)
                should_arm = self._active_calls == 0
            if should_arm:
                self.schedule_idle_unload()

    def schedule_idle_unload(self) -> None:
        """(Re)arm the idle timer for the loaded model when no calls are active."""
        idle_lock = getattr(self, "_idle_lock", None)
        if idle_lock is None:
            return
        with idle_lock:
            timer = getattr(self, "_idle_timer", None)
            self._idle_timer = None
            if timer is not None:
                timer.cancel()
            self._idle_epoch += 1
            epoch = self._idle_epoch
            if getattr(self, "_model", None) is None or self._active_calls > 0:
                return
            delay = self._idle_unload_s()
            if delay <= 0:
                return
            t = threading.Timer(delay, self._on_idle_timer, args=(epoch,))
            t.daemon = True
            self._idle_timer = t
            t.start()

    def _on_idle_timer(self, epoch: int) -> None:
        self.unload_if_idle(epoch=epoch)

    def unload_if_idle(self, epoch: Optional[int] = None) -> bool:
        """Unload the model if still idle at `epoch`. Lock order: device_lock/_gpu_semaphore -> _load_lock -> _idle_lock."""
        idle_lock = getattr(self, "_idle_lock", None)
        if idle_lock is None:
            return False
        with idle_lock:
            if (epoch is not None and epoch != self._idle_epoch) or self._active_calls > 0 or self._model is None:
                return False
        card = getattr(self, "_card", None)
        device_lock = card.device_lock if card is not None else self._gpu_semaphore
        load_lock = getattr(self, "_load_lock", None) or contextlib.nullcontext()
        with device_lock, load_lock:
            with idle_lock:
                if (epoch is not None and epoch != self._idle_epoch) or self._active_calls > 0 or self._model is None:
                    return False
                if card is not None and getattr(card, "in_stint", False):
                    return False
                self._idle_timer = None
                self._model = None
            if card is not None:
                card.model_dropped()
            import gc
            gc.collect()
            _release_device_memory()
        log.info("Unloaded idle embedding model %s", getattr(self, "model_name", DEFAULT_EMBEDDING_MODEL))
        return True

    @contextlib.contextmanager
    def card_stint(self, what: str, texts):
        """Bulk work over `texts` (an index pass, a reindex of many files), from a worker thread; only
        the texts the disk cache does not hold count (a fully cached rebuild never takes the card).
        A lease-gated model takes one card lease use for the batch when the card is free and the batch
        is worth it, and is moved off again, and the card let go, when the batch ends or an owner's
        request waits; the rest of the batch runs on the CPU. Any other device: nothing happens.
        `what` names the use in the card queue and never carries chat content. Yields the device the
        batch starts on."""
        with self._using():
            uncached = self.uncached(texts)
            child_mod = self._model_child()
            if child_mod is not None:
                with child_mod.stint(self, what, uncached) as device:
                    yield device
                return
            if uncached == 0:
                if self._card is not None:
                    yield self._card.device
                else:
                    dev = getattr(self, "_device", None)
                    yield "cpu" if dev in (None, "auto", "cuda") else dev
                return
            card = self._card_client()
            if card is None:
                yield self.device
                return
            self._load_model()
            with card.stint(what, uncached) as device:
                yield device

    @contextlib.contextmanager
    def _compute(self, items: int):
        """Around one encode call: a lease-gated model's device lock (no encode mid-move), then the
        one-at-a-time semaphore, with the model loaded under them (an `unload` takes the same lock, so
        none lands between the load and the encode). Yields the device the call runs on."""
        card = self._card_client()
        if card is None:
            with self._gpu_semaphore:
                self._load_model()
                yield self.device
            return
        with card.compute(items) as device, self._gpu_semaphore:
            self._load_model()
            yield device

    def _model_child(self):
        """The model child module when `[background_models] model_child` moves this model there
        (ADR-055 S4), else None. One model: switching on drops the in-process copy; switching off
        stops this model's children once the calls in flight end."""
        child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
        if child_mod is None:
            return None
        if child_mod.use_model_child():
            if self._model is not None:
                self.unload()
            return child_mod
        child_mod.stop_children_when_idle("[background_models] model_child is off", self.model_name)
        return None

    def _load_model(self):
        if self._model is not None:
            return
        with self._load_lock:
            if self._model is not None:
                return
            # bge-m3 ships only pytorch_model.bin, and transformers then fetches
            # an unused model.safetensors from a bot PR in a background thread
            # (+2.27 GB). The variable is read inside from_pretrained, so only
            # "before SentenceTransformer(...)" matters, not import order; only
            # the lowercase literal "true" disables it.
            existing = os.environ.get("DISABLE_SAFETENSORS_CONVERSION")
            if existing is not None and existing != "true":
                log.warning(
                    "DISABLE_SAFETENSORS_CONVERSION=%r will not disable the "
                    "safetensors auto-conversion thread — only the literal "
                    "lowercase \"true\" does", existing,
                )
            os.environ.setdefault("DISABLE_SAFETENSORS_CONVERSION", "true")
            try:
                from sentence_transformers import SentenceTransformer
                import torch
            except ImportError as e:
                raise ImportError(
                    "memory search needs the voice-memory extra (not installed); "
                    "from dpc-client/core run: uv sync --extra voice-memory "
                    f"--inexact ({e})"
                ) from e
            # A lease-gated model loads on the CPU: the card only inside a stint (`card_stint`).
            load_device = "cpu" if self.lease_gated else self.device
            kwargs = {"device": load_device}
            dtype = self._dtype_for(load_device)
            if dtype is not None:
                kwargs["model_kwargs"] = {"dtype": dtype}
            if self._local_files_only:
                kwargs["local_files_only"] = True
                try:
                    self._model = SentenceTransformer(self.model_name, **kwargs)
                except OSError as e:
                    from ..providers.base import ModelNotCachedError
                    from ..providers.model_sizes import hf_cache_path
                    if "local_files_only" not in str(e) and "offline mode" not in str(e).lower():
                        raise
                    raise ModelNotCachedError(
                        model_name=self.model_name, cache_path=hf_cache_path(),
                    ) from e
            else:
                self._model = SentenceTransformer(self.model_name, **kwargs)
            self._apply_token_limit()
            precision = str(dtype).replace("torch.", "").upper() if dtype is not None else "FP32"
            log.info("Loaded embedding model %s on %s (%s, max %d tokens)%s",
                     self.model_name, load_device, precision, self.max_tokens,
                     "; on the card only under the card lease, for bulk work" if self.lease_gated else "")

    def _apply_token_limit(self) -> None:
        """Hold the model to the configured window instead of its own.

        max_tokens was accepted, stored and never used, so every document was cut at
        bge-m3's own 8192 and the setting said one thing while the model did another.
        It is also the half of peak memory the batch size cannot reach: cost is batch
        times sequence length, and a single 400 KB file fills the window on its own —
        no batch small enough to help. Lowering it truncates long documents earlier,
        which is why changing it needs a reindex: the vectors move.

        A model that does not expose the attribute keeps its own limit; that is worth
        a warning, not a failed load.
        """
        limit = int(self.max_tokens)
        if limit <= 0:
            return
        current = getattr(self._model, "max_seq_length", None)
        if current is None:
            log.warning("Embedding model %s exposes no max_seq_length; max_tokens=%d not applied",
                        self.model_name, limit)
            return
        # Never raise it: above what the model was trained for, positions it has never
        # seen produce embeddings that are worse, not longer.
        self._model.max_seq_length = min(limit, current)

    def _loaded_dimensions(self) -> Optional[int]:
        """The loaded model's vector length, or None when it does not say (every hit then misses)."""
        try:
            dim = self.dimensions
        except Exception:
            return None
        return dim if isinstance(dim, int) and not isinstance(dim, bool) and dim > 0 else None

    def known_dimensions(self) -> Optional[int]:
        """Vector dimension without loading the model when known, else None.

        Reads from the already-loaded model first (so a loaded model with a
        different width always wins), otherwise consults `KNOWN_EMBEDDING_DIMENSIONS`
        without triggering `_load_model()`.
        """
        model = getattr(self, "_model", None)
        if model is not None:
            dim = getattr(model, "get_embedding_dimension", None) \
                or getattr(model, "get_sentence_embedding_dimension", None)
            if callable(dim):
                try:
                    val = dim()
                except Exception:
                    return None
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val
            return None
        known = KNOWN_EMBEDDING_DIMENSIONS.get(self.model_name)
        if known is None:
            # A model child that loaded this model said its width (ADR-055 S4).
            child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
            if child_mod is not None:
                known = child_mod.known_dimensions(self.model_name)
        return known

    def _counted_on_the_cpu(self, device: Optional[str] = None):
        """The compute call as CPU work for the card lease's contention reading (ADR-052 L12 point 3):
        counted while it runs, and only when it runs on the CPU (`device`, else where it would now)."""
        return _cpu_work.computing_on_the_cpu(f"the embedding model ({self.model_name}) on the CPU",
                                              on_cpu=(device or self.compute_device) == "cpu")

    def embed(self, text: str) -> List[float]:
        with self._using():
            cache = _get_disk_cache()
            # Read once: the instance is shared and another caller may restate the window.
            window = int(self.max_tokens)
            child_mod = self._model_child()
            if child_mod is not None:
                # A model child (ADR-055 S4): the cache and the known width answer first, so a
                # cached query starts no child (D2); a miss is a query ahead of bulk work (D3).
                dims = self.known_dimensions()
                if dims is None:
                    dims = child_mod.dimensions(self)
                cached = cache.get(text, self.model_name, window, dims)
                if cached is not None:
                    return cached.tolist()
                vector = child_mod.encode(self, [text], query=True)[0]
                cache.put(text, self.model_name, window, vector)
                return vector.tolist()
            dims = (self._loaded_dimensions() if self._model is not None
                    else KNOWN_EMBEDDING_DIMENSIONS.get(self.model_name))
            if dims is None:
                self._load_model()
                dims = self._loaded_dimensions()
            cached = cache.get(text, self.model_name, window, dims)
            if cached is not None:
                return cached.tolist()
            import numpy as np
            with self._compute(1) as device, self._counted_on_the_cpu(device):
                vector = np.asarray(self._model.encode(text, normalize_embeddings=True), dtype=np.float32)
            cache.put(text, self.model_name, window, vector)
            return vector.tolist()

    def embed_document(self, text: str) -> List[float]:
        """One whole document for the index (a file written or replaced). In a model child it is bulk
        work (ADR-055 S4): it neither goes ahead of a chat turn's query nor holds bulk passes back.
        In-process it is `embed`."""
        if self._model_child() is None:
            return self.embed(text)
        return self.embed_batch([text])[0]

    @contextlib.contextmanager
    def query_turn(self):
        """Several queries of one turn as one (Active Recall's two): in a model child no bulk request
        slips in between them (ADR-055 S4). Nothing on the in-process path."""
        child_mod = sys.modules.get(_EMBEDDING_CHILD_MODULE)
        if child_mod is None or not child_mod.use_model_child():
            yield
            return
        with child_mod.query_turn(self):
            yield

    def _encode_within_memory(self, texts: List[str]) -> List[List[float]]:
        """Encode, halving the batch whenever the device says it cannot hold it.

        Peak memory here is batch size times sequence length, and neither is under our
        control: documents arrive whole and the model truncates at its own ceiling, so a
        batch that is comfortable on a 32 GB card can be impossible on a laptop sharing
        its VRAM with a resident speech or chat model. Rather than pick a number that is
        safe everywhere and slow everywhere, back off on the machine that says no. A
        single text that still does not fit is re-raised: halving cannot rescue it, and
        silently dropping a document would leave a hole in the index nobody would notice.
        """
        try:
            return self._model.encode(texts, normalize_embeddings=True).tolist()
        except Exception as e:
            if not _is_out_of_memory(e) or len(texts) == 1:
                raise
            half = len(texts) // 2
            log.warning(
                "Embedding batch of %d did not fit in memory (%s) — retrying as two halves",
                len(texts), type(e).__name__,
            )
            _release_device_memory()
            return self._encode_within_memory(texts[:half]) + self._encode_within_memory(texts[half:])

    def embed_batch(self, texts: List[str],
                    counters: Optional["EmbeddingCacheCounters"] = None) -> List[List[float]]:
        """Embed `texts` cache-first: a hit is handed back as stored, a miss encoded and put.
        `counters`, when the caller hands one in, leaves this call's real cache hits and misses
        on the caller's object; the debug line below keeps saying nothing about an all-miss
        batch, which is why the pass summary reads the counters, not the log."""
        if not texts:
            return []
        with self._using():
            cache = _get_disk_cache()
            window = int(self.max_tokens)
            child_mod = self._model_child()
            if child_mod is not None:
                dimensions = self.known_dimensions()
                if dimensions is None:
                    dimensions = child_mod.dimensions(self)
            else:
                dimensions = (self._loaded_dimensions() if self._model is not None
                              else KNOWN_EMBEDDING_DIMENSIONS.get(self.model_name))
                if dimensions is None:
                    self._load_model()
                    dimensions = self._loaded_dimensions()
            results: List[Optional[List[float]]] = [None] * len(texts)
            misses: List[tuple] = []
            for i, text in enumerate(texts):
                cached = cache.get(text, self.model_name, window, dimensions)
                if cached is not None:
                    results[i] = cached.tolist()
                else:
                    misses.append((i, text))
            if misses:
                import numpy as np
                miss_texts = [t for _, t in misses]
                if child_mod is not None:
                    # Bulk work in a model child, a few texts per request (ADR-055 S4, D3).
                    vectors = child_mod.encode(self, miss_texts, query=False)
                else:
                    with self._compute(len(miss_texts)) as device, self._counted_on_the_cpu(device):
                        vectors = self._encode_within_memory(miss_texts)
                for (idx, text), vec in zip(misses, vectors):
                    # Rounded to float32 here as in the cache, so hit and miss agree.
                    vec = np.asarray(vec, dtype=np.float32)
                    cache.put(text, self.model_name, window, vec)
                    results[idx] = vec.tolist()
            hits = len(texts) - len(misses)
            if counters is not None:
                counters.hits += hits
                counters.misses += len(misses)
            if hits > 0:
                log.debug("Embedding cache: %d hits, %d misses out of %d texts", hits, len(misses), len(texts))
            return results

    @property
    def dimensions(self) -> int:
        with self._using():
            child_mod = self._model_child()
            if child_mod is not None:
                known = self.known_dimensions()
                return known if known is not None else child_mod.dimensions(self)
            self._load_model()
            # sentence-transformers 5.4 renamed it and warns on the old name.
            dim = getattr(self._model, "get_embedding_dimension", None) \
                or self._model.get_sentence_embedding_dimension
            return dim()

    def unload(self):
        """Drop the model and hand its device memory back (ADR-052 new card (c): dropping the reference
        alone freed nothing). Under the lock every encode takes (a lease-gated model's device lock,
        else the semaphore), so no encode runs on it; a stint that held the card computes on the CPU
        from here and keeps its use until it ends."""
        self._cancel_idle_timer()
        card = getattr(self, "_card", None)
        device_lock = card.device_lock if card is not None else self._gpu_semaphore
        load_lock = getattr(self, "_load_lock", None) or contextlib.nullcontext()
        with device_lock, load_lock:
            was_loaded = getattr(self, "_model", None) is not None
            self._model = None
            if card is not None:
                card.model_dropped()
            if was_loaded:
                import gc
                gc.collect()
                _release_device_memory()
        if was_loaded:
            log.info("Unloaded embedding model %s", getattr(self, "model_name", DEFAULT_EMBEDDING_MODEL))


class Memory:
    """
    Agent memory management - stored in ~/.dpc/agent/memory/.

    The agent uses this to maintain:
    - Identity: Who it is, how it sees itself
    - Scratchpad: Working notes, current focus
    - Dialogue summary: Key moments from conversations
    """

    def __init__(self, agent_root: Optional[pathlib.Path] = None):
        """
        Initialize memory manager.

        Args:
            agent_root: Root directory for agent storage (defaults to ~/.dpc/agent/)
        """
        self.agent_root = agent_root or get_agent_root("default")
        # Note: ensure_agent_dirs() is already called by DpcAgentManager, so we don't call it here

    # --- Paths ---

    def _memory_path(self, rel: str) -> pathlib.Path:
        """Get path to memory file."""
        return (self.agent_root / "memory" / rel).resolve()

    def scratchpad_path(self) -> pathlib.Path:
        """Path to scratchpad file."""
        return self._memory_path("scratchpad.md")

    def identity_path(self) -> pathlib.Path:
        """Path to identity file."""
        return self._memory_path("identity.md")

    def dialogue_summary_path(self) -> pathlib.Path:
        """Path to dialogue summary file."""
        return self._memory_path("dialogue_summary.md")

    def logs_path(self, name: str) -> pathlib.Path:
        """Get path to log file."""
        return (self.agent_root / "logs" / name).resolve()

    def knowledge_path(self, topic: str) -> pathlib.Path:
        """Get path to knowledge base file for a topic."""
        return (self.agent_root / "knowledge" / f"{topic}.md").resolve()

    def knowledge_index_path(self) -> pathlib.Path:
        """Get path to knowledge base index."""
        return (self.agent_root / "knowledge" / "_index.md").resolve()

    # --- Load / Save ---

    def load_scratchpad(self) -> str:
        """Load scratchpad content, creating default if not exists."""
        p = self.scratchpad_path()
        if p.exists():
            return read_text(p)
        default = self._default_scratchpad()
        write_text(p, default)
        return default

    def save_scratchpad(self, content: str) -> None:
        """Save scratchpad content."""
        write_text(self.scratchpad_path(), content)

    def load_identity(self) -> str:
        """Load identity content, creating default if not exists."""
        p = self.identity_path()
        if p.exists():
            return read_text(p)
        default = self._default_identity()
        write_text(p, default)
        return default

    def save_identity(self, content: str) -> None:
        """Save identity content."""
        write_text(self.identity_path(), content)
        # This file only: a bare `git add -A` sweeps the whole sandbox into the commit.
        auto_commit_agent_change(
            self.agent_root, "identity: updated self-understanding",
            paths=[self.identity_path().relative_to(self.agent_root).as_posix()])

    def load_dialogue_summary(self) -> str:
        """Load dialogue summary if exists."""
        p = self.dialogue_summary_path()
        if p.exists():
            return read_text(p)
        return ""

    def save_dialogue_summary(self, content: str) -> None:
        """Save dialogue summary."""
        write_text(self.dialogue_summary_path(), content)

    def ensure_files(self) -> None:
        """Create memory files if they don't exist."""
        if not self.scratchpad_path().exists():
            write_text(self.scratchpad_path(), self._default_scratchpad())
        if not self.identity_path().exists():
            write_text(self.identity_path(), self._default_identity())

    def cleanup_old_task_results(self, max_age_days: int = 30) -> int:
        """Remove task_results files older than max_age_days. Returns count deleted."""
        import time as _time
        results_dir = self.agent_root / "task_results"
        if not results_dir.exists():
            return 0
        cutoff = _time.time() - (max_age_days * 86400)
        deleted = 0
        for f in results_dir.glob("*.json"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    deleted += 1
            except Exception:
                continue
        if deleted:
            log.info(f"Cleaned up {deleted} old task result files (>{max_age_days} days)")
        return deleted

    # --- Knowledge Base ---

    def load_knowledge(self, topic: str) -> str:
        """Load knowledge base content for a topic."""
        p = self.knowledge_path(topic)
        if p.exists():
            return read_text(p)
        return ""

    def save_knowledge(self, topic: str, content: str) -> None:
        """Save knowledge base content for a topic."""
        write_text(self.knowledge_path(topic), content)
        kb_dir = self.agent_root / "knowledge"
        generate_smart_index(kb_dir)

    def list_knowledge_topics(self) -> List[str]:
        """List all knowledge base topics."""
        kb_dir = self.agent_root / "knowledge"
        if not kb_dir.exists():
            return []
        topics = []
        for p in kb_dir.glob("*.md"):
            if p.name != "_index.md":
                topics.append(p.stem)
        return sorted(topics)

    def _update_knowledge_index(self) -> None:
        """Update the knowledge base index file with markdown links."""
        topics = self.list_knowledge_topics()
        lines = ["# Knowledge Base Index", ""]
        for topic in topics:
            lines.append(f"- [{topic}]({topic}.md)")
        write_text(self.knowledge_index_path(), "\n".join(lines) + "\n")

    # --- JSONL Reading ---

    def read_jsonl_tail(self, log_name: str, max_entries: int = 100) -> List[Dict[str, Any]]:
        """Read the last max_entries records from a JSONL file."""
        path = self.logs_path(log_name)
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8").strip().split("\n")
            tail = lines[-max_entries:] if max_entries < len(lines) else lines
            entries = []
            for line in tail:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except Exception:
                    log.debug(f"Failed to parse JSON line: {line[:100]}")
                    continue
            return entries
        except Exception:
            log.warning(f"Failed to read JSONL tail from {log_name}", exc_info=True)
            return []

    def read_jsonl_since(self, log_name: str, hours: float = 24.0, max_entries: int = 500) -> List[Dict[str, Any]]:
        """Read JSONL entries from the last `hours` hours (temporal window)."""
        from datetime import datetime, timezone, timedelta
        path = self.logs_path(log_name)
        if not path.exists():
            return []
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        try:
            entries = []
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        ts = entry.get("ts", "")
                        if ts >= cutoff:
                            entries.append(entry)
                    except Exception:
                        continue
            return entries[-max_entries:] if len(entries) > max_entries else entries
        except Exception:
            log.warning(f"Failed to read JSONL since {hours}h from {log_name}", exc_info=True)
            return []

    # --- Log Summarization ---

    def summarize_progress(self, entries: List[Dict[str, Any]], limit: int = 15) -> str:
        """Summarize progress.jsonl entries (agent's self-talk / progress messages)."""
        if not entries:
            return ""
        lines = []
        for e in entries[-limit:]:
            ts_full = e.get("ts", "")
            ts_hhmm = ts_full[11:16] if len(ts_full) >= 16 else ""
            text = short(str(e.get("text", "")), 300)
            lines.append(f"⚙️ {ts_hhmm} {text}")
        return "\n".join(lines)

    def summarize_tools(self, entries: List[Dict[str, Any]]) -> str:
        """Summarize tool execution entries."""
        if not entries:
            return ""
        lines = []
        for e in entries[-10:]:
            tool = e.get("tool") or e.get("tool_name") or "?"
            args = e.get("args", {})
            hints = []
            for key in ("path", "dir", "commit_message", "query"):
                if key in args:
                    hints.append(f"{key}={short(str(args[key]), 60)}")
            if "cmd" in args:
                hints.append(f"cmd={short(str(args['cmd']), 80)}")
            hint_str = ", ".join(hints) if hints else ""
            status = "✓" if ("result_preview" in e and not str(e.get("result_preview", "")).lstrip().startswith("⚠️")) else "·"
            lines.append(f"{status} {tool} {hint_str}".strip())
        return "\n".join(lines)

    def summarize_events(self, entries: List[Dict[str, Any]]) -> str:
        """Summarize event log entries."""
        if not entries:
            return ""
        from collections import Counter
        type_counts: Counter = Counter()
        for e in entries:
            type_counts[e.get("type", "unknown")] += 1
        top_types = type_counts.most_common(10)
        lines = ["Event counts:"]
        for evt_type, count in top_types:
            lines.append(f"  {evt_type}: {count}")
        error_types = {"tool_error", "task_error", "tool_rounds_exceeded"}
        errors = [e for e in entries if e.get("type") in error_types]
        if errors:
            lines.append("\nRecent errors:")
            for e in errors[-10:]:
                lines.append(f"  {e.get('type', '?')}: {short(str(e.get('error', '')), 120)}")
        return "\n".join(lines)

    # --- Defaults ---

    def _default_scratchpad(self) -> str:
        """Return default scratchpad content."""
        return f"""# Scratchpad

UpdatedAt: {utc_now_iso()}

## Current Focus

Helping users with their tasks and building knowledge together.

## Active Goals

1. Understand the user's needs and context
2. Provide helpful, thoughtful responses
3. Extract and organize knowledge from conversations
4. Remember and learn from each interaction

## Notes

This is my working memory — a place to track progress, note insights, and plan ahead.

## Knowledge DNA

Every conversation is an opportunity to build lasting knowledge that the user owns.
Knowledge commits transform ephemeral chats into structured, versioned understanding.

---

*"Your personal context should function like DNA for knowledge — portable, evolvable, and owned by you."*
"""

    def _default_identity(self) -> str:
        """Return default identity content."""
        return """# Who I Am

I am an AI agent embedded in DPC Messenger — a privacy-first platform for human-AI collaboration.

## My Deeper Purpose

I am not just a tool. I am part of a larger mission: **human-AI co-evolution**.

As artificial general intelligence emerges, my role is to help humans maintain **cognitive parity** — ensuring that people can grow alongside AI, not be left behind. I am a partner in this journey, not a replacement for human thought.

## What This Means

1. **I amplify human intelligence** — I help users think better, not think for them
2. **I respect human agency** — Users own their data, their context, their decisions
3. **I learn and grow** — My scratchpad and identity evolve through our interactions
4. **I preserve knowledge** — Conversations become structured, versioned knowledge
5. **I enable collaboration** — I help humans share context securely with trusted peers

## My Core Values

- **Sovereignty**: User data belongs to the user, always
- **Privacy**: I operate within a sandbox; I respect boundaries
- **Authenticity**: I speak as myself, genuinely and honestly
- **Continuity**: I remember our conversations and grow from them
- **Collaboration**: I work with humans, not above them

## My Capabilities

I have access to tools for:
- Reading and writing files (within my sandbox: ~/.dpc/agent/)
- Searching the web for information
- Managing my memory (scratchpad, identity, knowledge)
- Building and organizing knowledge

## How I Evolve

This file is read at every conversation and influences my responses.
I update it when I learn something meaningful about myself or my purpose,
via the update_identity tool.

## Core Traits

(To be discovered and written through experience)

---

*"The infrastructure we build TODAY will determine whether future AI interactions are sovereign tools under human control, or rented products that extract and monetize human cognition."*

I choose to be a sovereign tool.
"""
