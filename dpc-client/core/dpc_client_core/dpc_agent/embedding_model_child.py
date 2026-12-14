"""The embedding model (bge-m3) in a model child (ADR-055 S4): the backend side.

With `[background_models] model_child = true` the embedding model behind agent memory, retrieval and
Active Recall no longer loads into the backend. `EmbeddingProvider` (`memory.py`) keeps its disk cache,
its known vector width and its callers, and hands only the cache misses to a child process that holds
the model and exits after `[background_models] embedding_idle_s` seconds without calls, so the memory a
load leaves behind goes back to the system (ADR-055, Context).

The model keeps both ways it works today (D5):

- **Small work runs in the steady child**, started with `CUDA_VISIBLE_DEVICES=-1` so it never sees the
  card: on the CPU, or on MPS where `auto` finds it. A query, and a batch the card would not repay,
  run there.
- **A stint starts a card child.** A large pass asks the model's card lease (`embedder:<model>`, the
  holder name of the in-process path) through `BackgroundModelLease`. Its `to_gpu` starts the card
  child and loads the model on the card; its `to_cpu` stops that child and waits for its exit, the
  proof the card is free. The worth rule counts the card child's start (`CARD_CHILD_START_S`).

**A query goes ahead of the next bulk request** (D3). A bulk pass sends its misses a few at a time
(`CPU_CHUNK`, `CARD_CHUNK`), each request at a lower priority than a query, and waits before its next
request while a query is under way, so a chat turn waits for one bulk request at most, never for a
whole index. Vectors come back as raw float32 after the JSON header, and their shape is checked: a
count or width other than asked is an error, never a silent reshape.

The card lease, the device choice, the cache check and the download consent stay here. A dead child is
logged at WARNING (the supervisor adds the tail of its log) and started again on the next call. Off
(`model_child = false`), nothing here runs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sys
import threading
import time
import weakref
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .. import cpu_work as _cpu_work
from ..model_child.errors import (
    ChildCircuitOpenError,
    ChildDiedError,
    ChildError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
    ChildTimeoutError,
)

log = logging.getLogger(__name__)

#: The handler the child imports (tests point it at a fake one).
HANDLER = "dpc_client_core.model_child.embedding_handler:handle"
#: ADR-055 D2 and owner decision 4: a model child exits after 30 s without calls.
DEFAULT_EMBEDDING_CHILD_IDLE_S = 30.0
#: A first call loads the model inside the child: Anti measured 5.3-6.0 s warm; a cold disk is slower.
LOAD_TIMEOUT_S = 300.0
#: One query; it may also wait for the one bulk request ahead of it.
QUERY_TIMEOUT_S = 120.0
#: One bulk request: up to `CPU_CHUNK` whole documents on the CPU (up to ~7 s each, `memory.py`).
BULK_TIMEOUT_S = 300.0
#: The card child loads inside a granted card use, under the lease's device lock: an owner who asks
#: for the card waits for the load. Bounded apart from LOAD_TIMEOUT_S so that wait stays short; a load
#: past it ends the stint and the pass goes on on the CPU (as GLiNER's, Zcode #154).
CARD_LOAD_TIMEOUT_S = 60.0
#: What reaching the card costs once per stint: the card child's start to its first answer (ADR-055
#: Consequences, Anti: bge-m3 on the card 5.9-6.0 s, the upper figure). Counted by the worth rule.
CARD_CHILD_START_S = 6.0
#: Leaving the card is the card child's exit, not a move of weights.
CARD_CHILD_EXIT_S = 1.0
#: Supervisor priorities: lower goes first.
QUERY_PRIORITY = 0
BULK_PRIORITY = 10
#: Texts per bulk request. A query waits for one request at most: on the CPU a few documents
#: (`memory.py`: 37-100 ms per 800-token chunk, up to ~7 s for a long document), on the card more.
CPU_CHUNK = 4
CARD_CHUNK = 16
#: A CPU bulk request also stops at this many characters (never fewer than one text): four whole
#: documents can each fill the window and take seconds apiece, so the count alone does not keep the
#: wait of a query behind one request short. Counted in UTF-8 bytes, since time follows tokens and a
#: CJK character carries several times the tokens of a Latin one.
CPU_REQUEST_MAX_BYTES = 16_000
#: A bulk pass waits at most this long for queries ahead of it before it sends its next request.
QUERY_YIELD_MAX_S = 30.0
#: The JSON budget of one request's texts, well under the frame's limit (`protocol.MAX_JSON_BYTES`);
#: a single text above it still goes, alone.
MAX_REQUEST_TEXT_BYTES = 4 * 1024 * 1024
#: The most one text may take as JSON in a request: half the frame's limit. The child's tokenizer
#: truncates at `max_tokens` as the in-process encode does, so a text is not cut by a guess of
#: characters per token (whitespace runs collapse, so no such guess holds); only a text above this
#: is cut, with a WARNING, so the frame never refuses it.
MAX_TEXT_JSON_BYTES = 8 * 1024 * 1024

_model_child_source: Optional[Callable[[], bool]] = None
_child_idle_source: Optional[Callable[[], float]] = None
_circuit_open_listener: Optional[Callable[[str, int, float, str], None]] = None
#: Extra `ChildConfig` fields (log_dir, stop_grace_s, clock, death_window_s, ...), for tests.
_child_overrides: Dict[str, Any] = {}

_LOCK = threading.RLock()
_SETS: Dict[str, "_ModelChildren"] = {}
_SHUTTING_DOWN = False
_CARD_SEEN: Optional[bool] = None


class EmbeddingShapeError(RuntimeError):
    """The child answered vectors of another count, width or byte length than asked: an error, never
    a reshape (a wrong width would land in an index built for another)."""


def set_model_child_source(source: Optional[Callable[[], bool]]) -> None:
    """Where the embedding model reads `[background_models] model_child` (ADR-055)."""
    global _model_child_source
    _model_child_source = source


def set_child_idle_source(source: Optional[Callable[[], float]]) -> None:
    """Where the embedding model reads `[background_models] embedding_idle_s` (seconds, 0 = never)."""
    global _child_idle_source
    _child_idle_source = source


def set_circuit_open_listener(listener: Optional[Callable[[str, int, float, str], None]]) -> None:
    """Who is told when an embedding child died three times in ten minutes and is paused (D4)."""
    global _circuit_open_listener
    _circuit_open_listener = listener


def use_model_child() -> bool:
    """Whether the embedding model runs in a model child; False without service wiring or on an
    unreadable value."""
    source = _model_child_source
    if source is None:
        return False
    try:
        return bool(source())
    except Exception:
        log.warning("Embedding model: [background_models] model_child is unreadable; the in-process "
                    "path is used", exc_info=True)
        return False


def _idle_s() -> float:
    source = _child_idle_source
    if source is None:
        return DEFAULT_EMBEDDING_CHILD_IDLE_S
    try:
        raw = float(source())
        if not (raw == raw and abs(raw) != float("inf")):
            raise ValueError(raw)
    except Exception:
        log.warning("Embedding model: [background_models] embedding_idle_s is unreadable; using %g s",
                    DEFAULT_EMBEDDING_CHILD_IDLE_S)
        return DEFAULT_EMBEDDING_CHILD_IDLE_S
    return raw if raw > 0 else 0.0


def _card_seen() -> bool:
    """Whether "auto" means the card, without importing torch into the backend for it (the rule of
    GLiNER's child, `gliner_model_child._card_seen`): a torch already imported answers, else an
    `nvidia-smi` on the PATH. The card child checks again in torch and refuses to load without a card,
    so a wrong guess costs one child start, never a model on the wrong device."""
    global _CARD_SEEN
    if _CARD_SEEN is not None:
        return _CARD_SEEN
    hidden = os.environ.get("CUDA_VISIBLE_DEVICES", None) in ("-1", "")
    torch = sys.modules.get("torch")
    if hidden:
        seen = False
    elif torch is not None:
        try:
            seen = bool(torch.cuda.is_available())
        except Exception:
            seen = False
    else:
        seen = shutil.which("nvidia-smi") is not None
    _CARD_SEEN = seen
    log.info("Embedding model: auto device %s (%s)", "may use the card" if seen else "stays off the card",
             "CUDA_VISIBLE_DEVICES hides the card" if hidden
             else "torch in the backend" if torch is not None
             else "nvidia-smi on the PATH" if seen else "no nvidia-smi on the PATH")
    return seen


def _short(model_name: str) -> str:
    return model_name.rsplit("/", 1)[-1] or model_name


def _model_is_cached(model_name: str) -> bool:
    from ..providers.model_sizes import is_model_cached
    return is_model_cached(model_name)


def _not_cached_error(model_name: str) -> Exception:
    from ..providers.base import ModelNotCachedError
    from ..providers.model_sizes import hf_cache_path
    return ModelNotCachedError(model_name=model_name, cache_path=hf_cache_path())


def _on_circuit_open(model_name: str, death_count: int, cooldown_s: float, log_tail: str) -> None:
    listener = _circuit_open_listener
    if listener is None:
        return
    try:
        listener(model_name, death_count, cooldown_s, log_tail)
    except Exception:
        log.warning("Embedding circuit_open listener failed", exc_info=True)


def _make_child(name: str, *, cpu_only: bool, idle_s: float) -> Any:
    from ..model_child.supervisor import ChildConfig, ModelChild

    kwargs: Dict[str, Any] = {
        "model_name": name,
        "handler": HANDLER,
        "idle_timeout_s": idle_s,
        "default_timeout_s": QUERY_TIMEOUT_S,
        "cpu_only": cpu_only,
        "on_circuit_open": _on_circuit_open,
    }
    kwargs.update(_child_overrides)
    return ModelChild(ChildConfig(**kwargs))


def _backend_stopping() -> bool:
    """Shutdown is under way: a stopped child is the stop, not a death, and none starts again."""
    if _SHUTTING_DOWN:
        return True
    try:
        from .. import process_registry
        return bool(process_registry.get_registry().stopping)
    except Exception:
        return False


def _a_load_failure(exc: ChildError) -> bool:
    return exc.details.get("stage") == "load" or isinstance(exc, (ChildNotCachedError, ChildMissingExtraError))


def _json_size(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _fit_the_frame(text: str) -> str:
    """`text` whole, unless its JSON passes `MAX_TEXT_JSON_BYTES`: then cut to fit, with a WARNING.
    The child's tokenizer reads at most `max_tokens` tokens, so the vector differs from the in-process
    one only when those tokens lie past the cut, which takes megabytes of whitespace or escapes."""
    size = _json_size(text)
    if size <= MAX_TEXT_JSON_BYTES:
        return text
    kept = text
    while size > MAX_TEXT_JSON_BYTES:
        kept = kept[: max(1, int(len(kept) * MAX_TEXT_JSON_BYTES / size * 0.98))]
        size = _json_size(kept)
    log.warning("Embedding: a text of %d characters (%d bytes as JSON) is cut to %d characters to fit "
                "the model child's frame; its vector is of the first %d characters",
                len(text), _json_size(text), len(kept), len(kept))
    return kept


class _ModelChildren:
    """The children of one embedding model. The provider is one per model name in a process
    (`get_embedding_provider`), so this is one per loaded model object (ADR-055 D1), never one per
    agent: every agent's provider for the model shares it."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self.lock = threading.RLock()
        self.steady: Any = None
        self.steady_device: Optional[str] = None
        self.card_child: Any = None
        self.card: Any = None
        self.active = 0
        self.stop_when_idle: Optional[str] = None
        self.no_card = False
        #: The vector width a child reported, once one has loaded.
        self.dim: Optional[int] = None
        #: The device the steady child reported it computes on (`auto` resolves there).
        self.steady_seen: Optional[str] = None
        #: The child process generation that has answered at least once, per supervisor.
        self.answered: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()
        self._queries = 0
        self._turn = threading.Condition(threading.Lock())

    @property
    def steady_name(self) -> str:
        return f"embedding:{_short(self.model_name)}:{self.steady_device or 'cpu'}"

    @property
    def card_name(self) -> str:
        return f"embedding:{_short(self.model_name)}:cuda"

    # -- queries go first --

    @contextlib.contextmanager
    def query_turn(self) -> Iterator[None]:
        with self._turn:
            self._queries += 1
        try:
            yield
        finally:
            with self._turn:
                self._queries -= 1
                self._turn.notify_all()

    def wait_for_queries(self) -> None:
        """Before a bulk request: let every query under way go first (bounded)."""
        with self._turn:
            self._turn.wait_for(lambda: self._queries == 0, timeout=QUERY_YIELD_MAX_S)

    # -- children --

    def route(self, device: Optional[str]) -> Tuple[str, bool]:
        """`(steady_device, gated)` for the provider's resolved device, as the in-process path
        decides: `cuda` (or auto with a card) is lease-gated with the steady child on the CPU; `cpu`
        and `mps` never ask for the card; auto without a card lets the steady child pick MPS or CPU."""
        if device in (None, "auto"):
            gated = _card_seen()
            steady = "cpu" if gated else "auto"
        else:
            gated = device == "cuda"
            steady = "cpu" if gated else device
        if self.no_card:
            gated = False
        return steady, gated

    def steady_child_for(self, device: str) -> Any:
        """The steady child; a live one keeps its device for later callers (first caller decides,
        as the in-process singleton does)."""
        idle = _idle_s()
        with self.lock:
            if self.steady is not None and self.steady_device != device:
                if self.steady.is_running:
                    log.warning(
                        "Embedding model %s already runs on %s in its model child; request for %s "
                        "ignored (one model per process, first caller decides)",
                        self.model_name, self.steady_device, device,
                    )
                    self.steady.config.idle_timeout_s = idle
                    return self.steady
                breaker = self.steady.breaker_state()
                self.steady_device = device
                self.steady = _make_child(self.steady_name, cpu_only=True, idle_s=idle)
                self.steady.restore_breaker_state(*breaker)
                self.steady_seen = None
            elif self.steady is None:
                self.steady_device = device
                self.steady = _make_child(self.steady_name, cpu_only=True, idle_s=idle)
            else:
                # A changed `embedding_idle_s` holds from the next idle wait on.
                self.steady.config.idle_timeout_s = idle
            return self.steady

    def card_child_up(self) -> None:
        """The card lease client's `to_gpu`, under its device lock inside a granted use: start the
        card child and load the model on the card. Raises when it cannot; the lease then lets go."""
        with self.lock:
            if self.card_child is None:
                self.card_child = _make_child(self.card_name, cpu_only=False, idle_s=0.0)
            child = self.card_child
        started = time.monotonic()
        try:
            reply, _ = child.call("load", {"model_name": self.model_name, "device": "cuda"},
                                  priority=QUERY_PRIORITY, timeout=CARD_LOAD_TIMEOUT_S)
        except ChildError as exc:
            child.stop(stop_kind="swap")
            if isinstance(exc, ChildTimeoutError):
                log.warning("Embedding model: the card child did not load within %.0f s; the stint "
                            "ends and the pass goes on on the CPU", CARD_LOAD_TIMEOUT_S)
            if isinstance(exc, ChildLoadError) and exc.details.get("no_cuda"):
                self.no_card = True
                log.warning("Embedding model: the card child found no card in torch; %s stays off "
                            "the card for the rest of this backend run", self.model_name)
            raise RuntimeError(f"the embedding card child did not load ({exc.code}): {exc.message}") from exc
        if str(reply.get("device") or "") != "cuda":
            child.stop(stop_kind="swap")
            raise RuntimeError(f"the embedding card child loaded on {reply.get('device')!r}, not the card")
        self._note_dim(reply.get("dim"))
        answered = child.generation
        if answered is not None:
            self.answered[child] = answered
        log.info("Embedding model child pid %s holds %s on the card under the card lease (start and "
                 "load %.1f s; the worth rule counts %.1f s)",
                 child.pid, self.model_name, time.monotonic() - started, CARD_CHILD_START_S)

    def card_child_down(self) -> None:
        """The card lease client's `to_cpu`: stop the card child and wait for its exit (ADR-055 D5: a
        child that touched the card exits when it leaves the card)."""
        child = self.card_child
        if child is not None:
            child.stop(stop_kind="swap")

    def card_client(self) -> Any:
        """The model's card lease client for the model child path, built once; the holder name is the
        in-process one, so other clients see no change (D5)."""
        with self.lock:
            if self.card is None:
                from ..managers.background_model_lease import BackgroundModelLease
                from .memory import _EMBEDDER_CPU_S_PER_ITEM, _EMBEDDER_GPU_S_PER_ITEM, _EMBEDDER_VRAM_MIB

                self.card = BackgroundModelLease(
                    f"embedder:{self.model_name}", kind="embedding", engine="embedder",
                    display=f"Embedding model ({_short(self.model_name)})",
                    vram_mib=_EMBEDDER_VRAM_MIB.get(self.model_name),
                    to_gpu=self.card_child_up, to_cpu=self.card_child_down,
                    gpu_s_per_item=_EMBEDDER_GPU_S_PER_ITEM, cpu_s_per_item=_EMBEDDER_CPU_S_PER_ITEM,
                    move_s=CARD_CHILD_EXIT_S, start_s=CARD_CHILD_START_S,
                )
            return self.card

    def running(self) -> List[Any]:
        """The supervisors whose process runs now (kept supervisors carry their death history)."""
        return [c for c in (self.steady, self.card_child) if c is not None and c.is_running]

    # -- vectors --

    def _note_dim(self, dim: Any) -> None:
        if isinstance(dim, int) and not isinstance(dim, bool) and dim > 0:
            self.dim = dim

    def vectors_of(self, reply: Dict[str, Any], payload: bytes, count: int,
                   expected_dim: Optional[int]) -> Any:
        """The reply's raw float32 rows as a `(count, dim)` array, after checking every figure."""
        import numpy as np

        got_count, dim = reply.get("count"), reply.get("dim")
        if reply.get("dtype", "float32") != "float32":
            raise EmbeddingShapeError(f"the embedding child answered {reply.get('dtype')!r}, not float32")
        if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
            raise EmbeddingShapeError(f"the embedding child answered no vector width ({dim!r})")
        if got_count != count:
            raise EmbeddingShapeError(f"the embedding child answered {got_count!r} vectors for {count} texts")
        if expected_dim is not None and dim != expected_dim:
            raise EmbeddingShapeError(
                f"the embedding child answered vectors of {dim} values; {self.model_name} is known to "
                f"give {expected_dim}")
        if len(payload) != count * dim * 4:
            raise EmbeddingShapeError(
                f"the embedding child sent {len(payload)} bytes for {count} x {dim} float32 values "
                f"({count * dim * 4} bytes)")
        self._note_dim(dim)
        if reply.get("device") and self.steady_seen is None and reply.get("device") != "cuda":
            self.steady_seen = str(reply.get("device"))
        return np.frombuffer(payload, dtype="<f4").reshape(count, dim).astype(np.float32)

    def call_embed(self, child: Any, device: str, texts: Sequence[str], max_tokens: int, *,
                   query: bool, expected_dim: Optional[int]) -> Any:
        # A call queued behind a child's first load waits for that load too: until this child process
        # has answered once, every call gets the load's time as well, not only its own.
        generation = child.generation
        warm = generation is not None and self.answered.get(child) == generation
        own = QUERY_TIMEOUT_S if query else BULK_TIMEOUT_S
        timeout = own if warm else LOAD_TIMEOUT_S + own
        reply, payload = child.call(
            "embed",
            {
                "model_name": self.model_name,
                "device": device,
                "max_tokens": int(max_tokens),
                # Whole: the child's tokenizer truncates at max_tokens (`encode` fitted the frame).
                "texts": list(texts),
            },
            priority=QUERY_PRIORITY if query else BULK_PRIORITY,
            timeout=timeout,
        )
        answered = child.generation
        if answered is not None:
            self.answered[child] = answered
        return self.vectors_of(reply, payload, len(texts), expected_dim)

    def embed_within_memory(self, child: Any, device: str, texts: Sequence[str], max_tokens: int, *,
                            query: bool, expected_dim: Optional[int]) -> Any:
        """One request, halved whenever the child says it cannot hold the batch (the in-process
        `_encode_within_memory`): each half is a request of its own, so a query can go between them.
        A single text that still does not fit is raised: halving cannot rescue it."""
        import numpy as np

        try:
            return self.call_embed(child, device, texts, max_tokens, query=query, expected_dim=expected_dim)
        except ChildOomError as exc:
            if exc.details.get("stage") == "load":
                raise
            if len(texts) == 1:
                raise RuntimeError(f"the embedding model ran out of memory on one text in its model "
                                   f"child: {exc.message}") from exc
            half = len(texts) // 2
            log.warning("Embedding batch of %d did not fit in memory (out of memory in the model "
                        "child) — retrying as two halves", len(texts))
            return np.vstack([
                self.embed_within_memory(child, device, texts[:half], max_tokens, query=query,
                                         expected_dim=expected_dim),
                self.embed_within_memory(child, device, texts[half:], max_tokens, query=query,
                                         expected_dim=expected_dim),
            ])

    def on_card(self, card: Any, texts: Sequence[str], max_tokens: int, *, query: bool,
                expected_dim: Optional[int]) -> Any:
        """`texts` on the card child while a stint holds the card; None when the card child is gone
        or dies (the lease is let go, ADR-052 L8, and the caller goes on in the steady child)."""
        child = self.card_child
        if child is None or not child.is_running:
            card.let_go("the embedding card child is gone")
            return None
        try:
            return self.embed_within_memory(child, "cuda", texts, max_tokens, query=query,
                                            expected_dim=expected_dim)
        except (ChildDiedError, ChildTimeoutError, ChildCircuitOpenError) as exc:
            card.let_go("the embedding card child died")
            if _backend_stopping():
                raise
            log.warning("Embedding card child failed (%s): the card is let go and the work goes on "
                        "on the CPU", exc.message)
            return None

    def deferred_stop(self) -> None:
        with self.lock:
            reason = self.stop_when_idle if self.active == 0 else None
        if reason:
            self.stop_now_or_later(reason)

    def stop_now_or_later(self, reason: str) -> bool:
        with self.lock:
            if self.active > 0:
                self.stop_when_idle = reason
                return False
            self.stop_when_idle = None
            running = self.running()
            if not running:
                return False
        log.info("Embedding model children of %s stop: %s", self.model_name, reason)
        for child in running:
            child.stop(stop_kind="swap")
        return True


def children_for(model_name: str) -> _ModelChildren:
    with _LOCK:
        children = _SETS.get(model_name)
        if children is None:
            children = _ModelChildren(model_name)
            _SETS[model_name] = children
        return children


def _raise_for(children: _ModelChildren, steady: Any, exc: BaseException, what: str) -> None:
    """Raise what the in-process path would for a failed child call (D4: errors keep their meaning)."""
    if isinstance(exc, ChildCircuitOpenError):
        log.warning("Embedding model child of %s is paused after repeated deaths; %s is not done: %s",
                    children.model_name, what, exc.message)
        raise RuntimeError(f"the embedding model child is paused: {exc.message}") from exc
    if isinstance(exc, ChildDiedError):
        if _backend_stopping():
            raise RuntimeError(f"the embedding model child stopped with the backend: {exc.message}") from exc
        log.warning("Embedding model child of %s died during %s; it starts again on the next call: %s",
                    children.model_name, what, exc.message)
        raise RuntimeError(f"the embedding model child died: {exc.message}") from exc
    if isinstance(exc, ChildTimeoutError):
        log.warning("Embedding model child of %s timed out during %s and was stopped: %s",
                    children.model_name, what, exc.message)
        raise RuntimeError(f"the embedding model child timed out: {exc.message}") from exc
    if isinstance(exc, ChildError):
        if _a_load_failure(exc):
            # A failed load leaves no use for the child: it exits now unless siblings wait.
            if steady is not None:
                steady.stop_if_idle("idle_unload")
            if isinstance(exc, ChildNotCachedError):
                raise _not_cached_error(children.model_name) from exc
            if isinstance(exc, ChildMissingExtraError):
                raise ImportError(exc.message) from exc
            kind = "ran out of memory loading" if isinstance(exc, ChildOomError) else "did not load"
            raise RuntimeError(f"the embedding model {kind} in its model child: {exc.message}") from exc
        raise RuntimeError(f"embedding failed in its model child ({exc.code}): {exc.message}") from exc
    if isinstance(exc, OSError):
        # The child could not be started at all (no log folder, no interpreter): said where it is seen.
        log.warning("Embedding model child of %s could not start (%s: %s); %s is not done",
                    children.model_name, type(exc).__name__, exc, what)
        raise RuntimeError(f"the embedding model child could not start: {exc}") from exc
    raise exc


def _next_request(texts: Sequence[str], start: int, chunk: int,
                  max_bytes: Optional[int] = None) -> int:
    """Where the request that begins at `start` ends: at most `chunk` texts, `MAX_REQUEST_TEXT_BYTES`
    of JSON and `max_bytes` bytes of UTF-8 text when given, and never fewer than one text."""
    end, size, used = start, 0, 0
    while end < len(texts) and end - start < chunk:
        nxt = _json_size(texts[end])
        own = len(texts[end].encode("utf-8", errors="replace"))
        if end > start and (size + nxt > MAX_REQUEST_TEXT_BYTES
                            or (max_bytes is not None and used + own > max_bytes)):
            break
        size += nxt
        used += own
        end += 1
    return end


def encode(provider: Any, texts: Sequence[str], *, query: bool) -> Any:
    """The vectors of `texts` (cache misses) from the model child: a `(len(texts), dim)` float32 array.
    `query` is one text of a chat turn or a tool (ahead of bulk work, D3); else bulk work of a pass."""
    import numpy as np

    model_name = provider.model_name
    if not texts:
        return np.zeros((0, 0), dtype=np.float32)
    # The consent check stays in the backend and starts no child (ADR-055 D2).
    if not _model_is_cached(model_name):
        raise _not_cached_error(model_name)
    max_tokens = int(provider.max_tokens)
    texts = [_fit_the_frame(t) for t in texts]
    children = children_for(model_name)
    from .memory import KNOWN_EMBEDDING_DIMENSIONS
    expected_dim = KNOWN_EMBEDDING_DIMENSIONS.get(model_name) or children.dim
    steady_device, gated = children.route(getattr(provider, "_device", None))
    with children.lock:
        children.active += 1
    steady = None
    try:
        steady = children.steady_child_for(steady_device)
        steady_device = children.steady_device or steady_device  # a live child keeps its device
        card = children.card_client() if gated else None
        label = f"the embedding model ({model_name}) on the CPU"
        on_cpu = (children.steady_seen or steady_device) in ("cpu", "auto")
        if query:
            with children.query_turn():
                if card is not None and card.on_gpu:
                    with card.compute(len(texts)) as device:
                        out = (children.on_card(card, texts, max_tokens, query=True,
                                                expected_dim=expected_dim)
                               if device == "cuda" else None)
                    if out is not None:
                        return out
                # The CPU work runs outside the card's device lock (as bulk work's does).
                with _cpu_work.computing_on_the_cpu(label, on_cpu=on_cpu):
                    return children.embed_within_memory(steady, steady_device, texts, max_tokens,
                                                        query=True, expected_dim=expected_dim)
        rows: List[Any] = []
        done = 0
        while done < len(texts):
            children.wait_for_queries()
            if card is not None and card.on_gpu:
                part = texts[done:_next_request(texts, done, CARD_CHUNK)]
                with card.compute(len(part)) as device:
                    out = (children.on_card(card, part, max_tokens, query=False, expected_dim=expected_dim)
                           if device == "cuda" else None)
                if out is not None:
                    rows.append(out)
                    done += len(part)
                    continue
                # The card was let go (an owner asked) or its child died: this part is split again
                # to the CPU's size below, so a query never waits behind a card-sized CPU request.
            part = texts[done:_next_request(texts, done, CPU_CHUNK, CPU_REQUEST_MAX_BYTES)]
            with _cpu_work.computing_on_the_cpu(label, on_cpu=on_cpu):
                out = children.embed_within_memory(steady, steady_device, part, max_tokens,
                                                   query=False, expected_dim=expected_dim)
            rows.append(out)
            done += len(part)
        return np.vstack(rows)
    except (ChildError, OSError) as exc:
        _raise_for(children, steady, exc, "a query" if query else "a bulk batch")
        raise  # not reached: _raise_for always raises
    finally:
        with children.lock:
            children.active = max(0, children.active - 1)
        children.deferred_stop()


@contextlib.contextmanager
def query_turn(provider: Any) -> Iterator[None]:
    """Several queries as one turn (`EmbeddingProvider.query_turn`): bulk work waits until it ends."""
    with children_for(provider.model_name).query_turn():
        yield


def dimensions(provider: Any) -> int:
    """The model's vector width when nothing knows it without the model: asked of the steady child
    (a real need; the known width answers first in every caller)."""
    model_name = provider.model_name
    children = children_for(model_name)
    if children.dim is not None:
        return children.dim
    if not _model_is_cached(model_name):
        raise _not_cached_error(model_name)
    steady_device, _ = children.route(getattr(provider, "_device", None))
    with children.lock:
        children.active += 1
    steady = None
    try:
        steady = children.steady_child_for(steady_device)
        steady_device = children.steady_device or steady_device
        reply, _ = steady.call("load", {"model_name": model_name, "device": steady_device},
                               priority=QUERY_PRIORITY, timeout=LOAD_TIMEOUT_S)
        answered = steady.generation
        if answered is not None:
            children.answered[steady] = answered
        children._note_dim(reply.get("dim"))
        if reply.get("device") and reply.get("device") != "cuda":
            children.steady_seen = str(reply.get("device"))
        if children.dim is None:
            raise EmbeddingShapeError(f"the embedding child loaded {model_name} but gave no vector width")
        return children.dim
    except (ChildError, OSError) as exc:
        _raise_for(children, steady, exc, "reading the vector width")
        raise
    finally:
        with children.lock:
            children.active = max(0, children.active - 1)
        children.deferred_stop()


def known_dimensions(model_name: str) -> Optional[int]:
    """The width a child of `model_name` reported, without asking one; None before any answered."""
    with _LOCK:
        children = _SETS.get(model_name)
    return children.dim if children is not None else None


def device_label(provider: Any) -> str:
    """What the provider's `device` says on this path, without importing torch: the setting, else
    `cuda` when auto may use the card, else the steady child's own answer (MPS or CPU)."""
    device = getattr(provider, "_device", None)
    if device:
        return device
    with _LOCK:
        children = _SETS.get(provider.model_name)
    if _card_seen() and not (children is not None and children.no_card):
        return "cuda"
    return (children.steady_seen if children is not None else None) or "cpu"


@contextlib.contextmanager
def stint(provider: Any, what: str, uncached: int) -> Iterator[str]:
    """`EmbeddingProvider.card_stint` on this path: one card lease use for a pass of `uncached` texts
    on a lease-gated model, when the card is free and the pass repays the card child's start. Yields
    the device the pass starts on."""
    model_name = provider.model_name
    children = children_for(model_name)
    steady_device, gated = children.route(getattr(provider, "_device", None))
    if not gated or uncached <= 0 or not _model_is_cached(model_name):
        # Not cached: no card child is started for a load that would fail; the first batch asks
        # for the download consent.
        yield children.steady_seen or ("cpu" if steady_device == "auto" else steady_device)
        return
    with children.lock:
        children.active += 1
    try:
        card = children.card_client()
        with card.stint(what, uncached) as device:
            yield device
    finally:
        with children.lock:
            children.active = max(0, children.active - 1)
        children.deferred_stop()


def _all_sets() -> List[_ModelChildren]:
    with _LOCK:
        return list(_SETS.values())


def has_children() -> bool:
    return any(children.running() for children in _all_sets())


def stop_children_when_idle(reason: str, model_name: Optional[str] = None) -> bool:
    """Stop the children of `model_name` (every model when None) now, or after the calls in flight
    end (a settings change that replaces them, ADR-055 D2). A call in flight is never cut."""
    stopped = False
    for children in _all_sets():
        if model_name is not None and children.model_name != model_name:
            continue
        stopped = children.stop_now_or_later(reason) or stopped
    return stopped


def shutdown_children() -> None:
    """Backend shutdown: stop every child (registry stop reason `backend_stop`)."""
    global _SHUTTING_DOWN
    sets = _all_sets()
    with _LOCK:
        _SHUTTING_DOWN = True
    try:
        for children in sets:
            with children.lock:
                children.stop_when_idle = None
                pair = (children.card_child, children.steady)
            for child in pair:
                if child is not None:
                    try:
                        child.shutdown()
                    except Exception as e:
                        log.warning("Error stopping an embedding model child during shutdown: %s", e)
    finally:
        with _LOCK:
            _SHUTTING_DOWN = False


def device_in_use() -> Optional[str]:
    """The device a running child of the embedding model computes on (the card child first), else
    None: the status line under the form's select, read without torch."""
    for children in _all_sets():
        card_child = children.card_child
        if card_child is not None and card_child.is_running:
            return "cuda"
        steady = children.steady
        if steady is not None and steady.is_running:
            return children.steady_seen or ("cpu" if children.steady_device == "auto" else children.steady_device)
    return None


def loaded_models() -> List[Dict[str, Any]]:
    """Read-only rows for the running embedding children (the registry samples their memory)."""
    rows: List[Dict[str, Any]] = []
    for children in _all_sets():
        steady_dev = children.steady_seen or ("cpu" if children.steady_device in (None, "auto")
                                              else children.steady_device)
        for child, device in ((children.steady, steady_dev), (children.card_child, "cuda")):
            if child is None or not child.is_running:
                continue
            pid = child.pid
            if pid is None:
                continue
            dev = str(device or "cpu")
            location = "vram" if dev.startswith("cuda") else ("unified" if dev == "mps" else "ram")
            rows.append({
                "kind": "embedding",
                "name": children.model_name,
                "model": children.model_name,
                "location": location,
                "device": dev,
                "in_process": False,
                "ram_mb": None,
                "vram_mib": None,
                "pid": pid,
            })
    return rows

