"""Child-side embedding model handler for ADR-055 S4 (bge-m3).

Strict ADR-055 D1 import isolation: this module imports ONLY Python stdlib and
`.errors` at import time. `sentence_transformers`, `torch` and `numpy` are imported
lazily inside the handlers, and `dpc_client_core.providers` / `dpc_client_core.dpc_agent`
/ `settings` are never imported here.

One child holds one embedding model on one device. The backend runs two of them per
model at most: a steady child started with the card hidden (CPU, or MPS on a Mac), and a
card child that lives only for a stint of the model's card lease. The dtype rules are
the in-process ones (`dpc_agent/memory.py`, `_dtype_for` and `_card_dtype`), so a vector
does not depend on which child computed it.

`embed` answers with the vectors as raw little-endian float32 after the JSON header
(ADR-055 D3): `count` rows of `dim` values, row-major. An allocation failure is answered
as `out_of_memory` with `stage: "encode"`; the backend halves the batch and asks again,
so a query can go ahead between the halves.
"""

from __future__ import annotations

import importlib
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from .errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)

VOICE_MEMORY_HINT = (
    "memory search needs the voice-memory extra (not installed); "
    "from dpc-client/core run: uv sync --extra voice-memory --inexact"
)

_CACHE_MISS_MARKERS = (
    "local_files_only",
    "offline mode",
    "cannot find an appropriate cached snapshot",
    "cannot find the requested files",
)

_OOM_MARKERS = ("out of memory", "outofmemory", "cuda error", "cublas_status_alloc_failed")


class _EmbeddingState:
    def __init__(self) -> None:
        self.model: Any = None
        self.model_name: str = ""
        self.device: Optional[str] = None
        self.requested: Optional[str] = None
        self.native_max_seq: Optional[int] = None
        self.dim: Optional[int] = None


_STATE = _EmbeddingState()


def _log_child(message: str) -> None:
    sys.stderr.write(f"[embedding_child] {message}\n")
    sys.stderr.flush()


def _is_oom_error(exc: BaseException) -> bool:
    if isinstance(exc, MemoryError):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(marker in text for marker in _OOM_MARKERS)


def _is_cache_miss(exc: BaseException) -> bool:
    if type(exc).__name__ == "LocalEntryNotFoundError":
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _CACHE_MISS_MARKERS)


def _release_device_memory(torch: Any) -> None:
    for release in (
        lambda: torch.cuda.is_available() and torch.cuda.empty_cache(),
        lambda: torch.backends.mps.is_available() and torch.mps.empty_cache(),
    ):
        try:
            release()
        except Exception:
            pass


def _cpu_supports_bfloat16(torch: Any) -> bool:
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


def _dtype_for(torch: Any, device: str) -> Any:
    """The in-process rule (`EmbeddingProvider._dtype_for`): bf16 on a CPU that computes it, fp16 on
    a card loaded directly there (not used: the card child moves CPU weights), else the default."""
    if device == "cuda":
        return torch.float16
    if device == "cpu" and _cpu_supports_bfloat16(torch):
        return torch.bfloat16
    return None


def _card_dtype(torch: Any) -> Any:
    """The in-process rule (`EmbeddingProvider._card_dtype`): the CPU weights' own bf16 when the card
    computes in it, else fp32, so a vector does not depend on whether a stint ran."""
    if _dtype_for(torch, "cpu") is not torch.bfloat16:
        return torch.float32
    try:
        card_bf16 = bool(torch.cuda.is_bf16_supported())
    except Exception:
        card_bf16 = False
    return torch.bfloat16 if card_bf16 else torch.float32


def _resolve_device(torch: Any, requested: str) -> str:
    """`auto` in a steady child, which never sees the card: MPS where there is one, else the CPU."""
    if requested != "auto":
        return requested
    try:
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return "cpu"


def _load_details(**extra: Any) -> Dict[str, Any]:
    details: Dict[str, Any] = {"stage": "load"}
    details.update(extra)
    return details


def _dimension_of(model: Any) -> Optional[int]:
    getter = getattr(model, "get_embedding_dimension", None) or getattr(
        model, "get_sentence_embedding_dimension", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception:
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _ensure_loaded(params: Dict[str, Any]) -> Tuple[bool, float]:
    """Load the model named in `params` on its device unless this child already holds it.

    Returns `(already_loaded, load_s)`. Raises the closed error classes (ADR-055 D4)."""
    model_name = params.get("model_name")
    if not isinstance(model_name, str) or not model_name.strip():
        raise ChildInvalidRequestError("embedding load requires a non-empty 'model_name'")
    model_name = model_name.strip()
    requested = str(params.get("device") or "cpu").strip().lower() or "cpu"

    if _STATE.model is not None:
        if _STATE.model_name == model_name and _STATE.requested == requested:
            return True, 0.0
        raise ChildInvalidRequestError(
            f"this child already holds {_STATE.model_name} on {_STATE.device}; "
            f"{model_name} on {requested} needs a child of its own"
        )

    started = time.monotonic()
    # bge-m3 ships only pytorch_model.bin, and transformers then fetches an unused
    # model.safetensors in a background thread; only the literal "true" disables it.
    os.environ.setdefault("DISABLE_SAFETENSORS_CONVERSION", "true")
    try:
        st_mod = importlib.import_module("sentence_transformers")
        torch = importlib.import_module("torch")
    except ImportError as exc:
        raise ChildMissingExtraError(f"{VOICE_MEMORY_HINT} ({exc})", details=_load_details()) from exc

    on_card = requested.startswith("cuda")
    if on_card and not torch.cuda.is_available():
        raise ChildLoadError(
            f"the embedding model was asked to load on {requested}, but torch in this child sees no "
            f"card (CUDA_VISIBLE_DEVICES={os.environ.get('CUDA_VISIBLE_DEVICES', '')!r})",
            details=_load_details(no_cuda=True),
        )
    # The card child loads on the CPU as the in-process path does, then moves in the card dtype.
    load_device = "cpu" if on_card else _resolve_device(torch, requested)
    kwargs: Dict[str, Any] = {"device": load_device, "local_files_only": True}
    dtype = _dtype_for(torch, load_device)
    if dtype is not None:
        kwargs["model_kwargs"] = {"dtype": dtype}
    try:
        model = st_mod.SentenceTransformer(model_name, **kwargs)
    except Exception as exc:
        if _is_cache_miss(exc):
            raise ChildNotCachedError(
                f"embedding model '{model_name}' not found in cache",
                model_name=model_name, details=_load_details(),
            ) from exc
        if _is_oom_error(exc):
            raise ChildOomError(str(exc), details=_load_details()) from exc
        raise ChildLoadError(f"Failed to load embedding model '{model_name}': {exc}",
                             details=_load_details()) from exc

    device = load_device
    if on_card:
        try:
            model.to(device="cuda", dtype=_card_dtype(torch))
        except Exception as exc:
            if _is_oom_error(exc):
                raise ChildOomError(str(exc), details=_load_details()) from exc
            raise ChildLoadError(f"Failed to move the embedding model to the card: {exc}",
                                 details=_load_details()) from exc
        device = "cuda"

    _STATE.model = model
    _STATE.model_name = model_name
    _STATE.requested = requested
    _STATE.device = device
    native = getattr(model, "max_seq_length", None)
    _STATE.native_max_seq = native if isinstance(native, int) and native > 0 else None
    _STATE.dim = _dimension_of(model)
    load_s = max(0.0, time.monotonic() - started)
    _log_child(f"loaded {model_name} on {device} in {load_s:.1f} s (pid {os.getpid()})")
    return False, load_s


def _apply_token_limit(max_tokens: Any) -> None:
    """The in-process `_apply_token_limit`, per request: never above the model's own window."""
    try:
        limit = int(max_tokens)
    except (TypeError, ValueError):
        return
    native = _STATE.native_max_seq
    if limit <= 0 or native is None:
        return
    _STATE.model.max_seq_length = min(limit, native)


def _handle_load(params: Dict[str, Any]) -> Dict[str, Any]:
    already, load_s = _ensure_loaded(params)
    return {"loaded": True, "device": _STATE.device, "dim": _STATE.dim, "load_s": load_s,
            "already_loaded": already}


def _handle_embed(params: Dict[str, Any]) -> Tuple[Dict[str, Any], bytes]:
    already, load_s = _ensure_loaded(params)
    texts = params.get("texts")
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        raise ChildInvalidRequestError("embed requires 'texts' as a non-empty list of strings")
    _apply_token_limit(params.get("max_tokens"))
    np = importlib.import_module("numpy")
    try:
        vectors = _STATE.model.encode(texts, normalize_embeddings=True)
    except Exception as exc:
        if _is_oom_error(exc):
            try:
                _release_device_memory(importlib.import_module("torch"))
            except Exception:
                pass
            raise ChildOomError(str(exc), details={"stage": "encode", "count": len(texts)}) from exc
        raise ChildLoadError(f"embedding failed: {exc}", details={"stage": "encode"}) from exc
    rows = np.asarray(vectors, dtype="<f4")
    if rows.ndim == 1:
        rows = rows.reshape(1, -1)
    if rows.ndim != 2 or rows.shape[0] != len(texts):
        raise ChildLoadError(f"the model answered shape {tuple(rows.shape)} for {len(texts)} texts",
                             details={"stage": "encode"})
    reply: Dict[str, Any] = {
        "count": int(rows.shape[0]),
        "dim": int(rows.shape[1]),
        "dtype": "float32",
        "device": _STATE.device,
    }
    if not already:
        reply["load_s"] = load_s
    return reply, np.ascontiguousarray(rows).tobytes()


def handle(op: str, params: Dict[str, Any], payload: bytes) -> Tuple[Dict[str, Any], bytes]:
    """Dispatch one framed request inside the embedding model_child worker."""
    del payload
    if op == "ping":
        return ({"pong": True, "loaded": _STATE.model is not None, "device": _STATE.device,
                 "model": _STATE.model_name, "dim": _STATE.dim}, b"")
    if op == "load":
        return (_handle_load(params), b"")
    if op == "embed":
        return _handle_embed(params)
    raise ChildInvalidRequestError(f"unknown op: {op!r}")


__all__: List[str] = ["handle"]
