"""GLiNER in a model child (ADR-055 S3): the backend side.

With `[background_models] model_child = true` the entity model no longer loads into the backend.
It runs in a child process that holds one GLiNER model and exits after `[background_models]
gliner_idle_s` seconds without calls, so the memory a load leaves behind goes back to the system
(ADR-055, Context: unloading in-process returned nothing).

GLiNER keeps both ways it works today (D5):

- **Small work runs in the steady child.** On a lease-gated node (`cuda`, or auto with a card) that
  is a CPU child started with `CUDA_VISIBLE_DEVICES=-1`, so it never sees the card; with `cpu` it is
  the same CPU child. One text, or a batch the card would not repay, runs there.
- **A stint starts a card child.** A large pass asks GLiNER's card lease (`ner:gliner`, the holder
  name of the in-process path) through `BackgroundModelLease`. Its `to_gpu` starts the card child
  and loads the model on the card; its `to_cpu` stops that child and waits for its exit, which is the
  proof the card is free. So the card child exits when the stint ends or when an owner's request
  waits for the card. The lease's worth rule counts the card child's start (`CARD_CHILD_START_S`).

The card lease, the device choice, the cache check and the download consent stay here. A dead child
is logged at WARNING (the supervisor adds the tail of its log) and started again on the next call;
GLiNER's per-text errors stay at DEBUG as before. Off (`model_child = false`), nothing here runs.
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import os
import shutil
import sys
import threading
import time
import weakref
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import cpu_work as _cpu_work
from ..model_child.errors import (
    ChildCircuitOpenError,
    ChildDiedError,
    ChildError,
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
    ChildTimeoutError,
)

log = logging.getLogger(__name__)

#: The handler the child imports (tests point it at a fake one).
HANDLER = "dpc_client_core.model_child.gliner_handler:handle"
#: ADR-055 D2 and owner decision 4: a model child exits after 30 s without calls.
DEFAULT_GLINER_CHILD_IDLE_S = 30.0
#: A first call loads the model inside the child: Anti measured 7.9-9.5 s warm; a cold disk is slower.
LOAD_TIMEOUT_S = 300.0
PREDICT_TIMEOUT_S = 120.0
#: The card child loads inside a granted card use, under the lease's device lock: an owner who asks
#: for the card waits for the load. Bounded apart from LOAD_TIMEOUT_S so that wait stays short; a
#: load past it ends the stint and the pass goes on on the CPU (Zcode #154, option A).
CARD_LOAD_TIMEOUT_S = 90.0
#: What reaching the card costs once per stint: the card child's start to its first answer
#: (ADR-055 Consequences, Anti: 8.4-9.5 s, the upper figure). Counted by the lease's worth rule.
CARD_CHILD_START_S = 9.5
#: Leaving the card is the card child's exit, not a move of weights.
CARD_CHILD_EXIT_S = 1.0

STEADY_PREFIX = "gliner"
CARD_CHILD_NAME = "gliner:cuda"

_model_child_source: Optional[Callable[[], bool]] = None
_child_idle_source: Optional[Callable[[], float]] = None
_circuit_open_listener: Optional[Callable[[str, int, float, str], None]] = None
#: Extra `ChildConfig` fields (log_dir, stop_grace_s, clock, death_window_s, ...), for tests.
_child_overrides: Dict[str, Any] = {}

_LOCK = threading.RLock()
_STEADY: Any = None
_STEADY_DEVICE: Optional[str] = None
_CARD_CHILD: Any = None
_CARD: Any = None
_ACTIVE = 0
_STOP_WHEN_IDLE: Optional[str] = None
_SHUTTING_DOWN = False
_CARD_SEEN: Optional[bool] = None
#: A card child found no card in torch: the rest of this process stays on the CPU.
_NO_CARD = False
#: The child process generation that has answered at least once, per supervisor.
_ANSWERED: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()


def set_model_child_source(source: Optional[Callable[[], bool]]) -> None:
    """Where GLiNER reads `[background_models] model_child` (ADR-055)."""
    global _model_child_source
    _model_child_source = source


def set_child_idle_source(source: Optional[Callable[[], float]]) -> None:
    """Where GLiNER reads `[background_models] gliner_idle_s` (seconds, 0 = never)."""
    global _child_idle_source
    _child_idle_source = source


def set_circuit_open_listener(listener: Optional[Callable[[str, int, float, str], None]]) -> None:
    """Who is told when a GLiNER child died three times in ten minutes and is paused (ADR-055 D4)."""
    global _circuit_open_listener
    _circuit_open_listener = listener


def use_model_child() -> bool:
    """Whether GLiNER runs in a model child; False without service wiring or on an unreadable value."""
    source = _model_child_source
    if source is None:
        return False
    try:
        return bool(source())
    except Exception:
        log.warning("GLiNER: [background_models] model_child is unreadable; the in-process path is used",
                    exc_info=True)
        return False


def _idle_s() -> float:
    source = _child_idle_source
    if source is None:
        return DEFAULT_GLINER_CHILD_IDLE_S
    try:
        raw = float(source())
        if not (raw == raw and abs(raw) != float("inf")):
            raise ValueError(raw)
    except Exception:
        log.warning("GLiNER: [background_models] gliner_idle_s is unreadable; using %g s",
                    DEFAULT_GLINER_CHILD_IDLE_S)
        return DEFAULT_GLINER_CHILD_IDLE_S
    return raw if raw > 0 else 0.0


def _card_seen() -> bool:
    """Whether "auto" means the card, without importing torch into the backend for it.

    A torch the backend already imported answers; otherwise an `nvidia-smi` on the PATH does. The
    card child checks again in torch and refuses to load without a card (`_NO_CARD` then holds), so
    a wrong guess costs one child start, never a model on the wrong device. A probe child that asks
    torch once is ADR-055 D7 point 2, step S5."""
    global _CARD_SEEN
    if _CARD_SEEN is not None:
        return _CARD_SEEN
    if os.environ.get("CUDA_VISIBLE_DEVICES", None) in ("-1", ""):
        seen = False
    else:
        torch = sys.modules.get("torch")
        if torch is not None:
            try:
                seen = bool(torch.cuda.is_available())
            except Exception:
                seen = False
        else:
            seen = shutil.which("nvidia-smi") is not None
    _CARD_SEEN = seen
    log.info("GLiNER: auto device %s (%s)", "may use the card" if seen else "stays on the CPU",
             "CUDA_VISIBLE_DEVICES hides the card" if os.environ.get("CUDA_VISIBLE_DEVICES", None) in ("-1", "")
             else "torch in the backend" if sys.modules.get("torch") is not None
             else "nvidia-smi on the PATH" if seen else "no nvidia-smi on the PATH")
    return seen


def _route(device: Optional[str]) -> Tuple[str, bool]:
    """`(steady_device, gated)` for an agent's resolved `gliner_device`, as `_get_gliner_model` decides
    in-process: `cuda` (or auto with a card) is lease-gated with the steady child on the CPU."""
    if device in (None, "auto"):
        gated = _card_seen()
        steady = "cpu"
    else:
        gated = device == "cuda"
        steady = "cpu" if gated else device
    if _NO_CARD:
        gated = False
    return steady, gated


def _gliner_installed() -> bool:
    return importlib.util.find_spec("gliner") is not None


def _model_is_cached() -> bool:
    from ..providers.model_sizes import is_model_cached
    from .knowledge_graph import GLINER_MODEL_NAME
    return is_model_cached(GLINER_MODEL_NAME)


def _not_cached_error() -> Exception:
    from ..providers.base import ModelNotCachedError
    from ..providers.model_sizes import hf_cache_path
    from .knowledge_graph import GLINER_MODEL_NAME
    return ModelNotCachedError(model_name=GLINER_MODEL_NAME, cache_path=hf_cache_path())


def _on_circuit_open(model_name: str, death_count: int, cooldown_s: float, log_tail: str) -> None:
    listener = _circuit_open_listener
    if listener is None:
        return
    try:
        listener(model_name, death_count, cooldown_s, log_tail)
    except Exception:
        log.warning("GLiNER circuit_open listener failed", exc_info=True)


def _make_child(name: str, *, cpu_only: bool, idle_s: float) -> Any:
    from ..model_child.supervisor import ChildConfig, ModelChild

    kwargs: Dict[str, Any] = {
        "model_name": name,
        "handler": HANDLER,
        "idle_timeout_s": idle_s,
        "default_timeout_s": PREDICT_TIMEOUT_S,
        "cpu_only": cpu_only,
        "on_circuit_open": _on_circuit_open,
    }
    kwargs.update(_child_overrides)
    return ModelChild(ChildConfig(**kwargs))


def _steady_child_for(device: str) -> Tuple[Any, str]:
    """The steady child and the device it holds; a live one keeps its device for later callers, as
    the in-process singleton keeps the first caller's (`_warn_if_device_differs`)."""
    global _STEADY, _STEADY_DEVICE
    idle = _idle_s()
    with _LOCK:
        if _STEADY is not None and _STEADY_DEVICE != device:
            if _STEADY.is_running:
                log.warning(
                    "GLiNER already runs on %s in its model child; request for %s ignored "
                    "(one model per process, first caller decides)", _STEADY_DEVICE, device,
                )
                _STEADY.config.idle_timeout_s = idle
                return _STEADY, _STEADY_DEVICE
            breaker = _STEADY.breaker_state()
            _STEADY = _make_child(f"{STEADY_PREFIX}:{device}", cpu_only=device == "cpu", idle_s=idle)
            _STEADY.restore_breaker_state(*breaker)
            _STEADY_DEVICE = device
        elif _STEADY is None:
            _STEADY = _make_child(f"{STEADY_PREFIX}:{device}", cpu_only=device == "cpu", idle_s=idle)
            _STEADY_DEVICE = device
        else:
            # A changed `gliner_idle_s` holds from the next idle wait on.
            _STEADY.config.idle_timeout_s = idle
        return _STEADY, _STEADY_DEVICE


def _card_child_up() -> None:
    """The card lease client's `to_gpu`, under its device lock inside a granted use: start the card
    child and load the model on the card. Raises when it cannot; the lease then lets go."""
    global _CARD_CHILD, _NO_CARD
    from .knowledge_graph import GLINER_MODEL_NAME

    with _LOCK:
        if _CARD_CHILD is None:
            _CARD_CHILD = _make_child(CARD_CHILD_NAME, cpu_only=False, idle_s=0.0)
        child = _CARD_CHILD
    started = time.monotonic()
    try:
        reply, _ = child.call("load", {"model_name": GLINER_MODEL_NAME, "device": "cuda"},
                              timeout=CARD_LOAD_TIMEOUT_S)
    except ChildError as exc:
        child.stop(stop_kind="swap")
        if isinstance(exc, ChildTimeoutError):
            log.warning("GLiNER: the card child did not load within %.0f s; the stint ends and the "
                        "pass goes on on the CPU", CARD_LOAD_TIMEOUT_S)
        if isinstance(exc, ChildLoadError) and exc.details.get("no_cuda"):
            _NO_CARD = True
            log.warning("GLiNER: the card child found no card in torch; GLiNER stays on the CPU "
                        "for the rest of this backend run")
        raise RuntimeError(f"the GLiNER card child did not load ({exc.code}): {exc.message}") from exc
    if str(reply.get("device") or "") != "cuda":
        child.stop(stop_kind="swap")
        raise RuntimeError(f"the GLiNER card child loaded on {reply.get('device')!r}, not the card")
    answered = child.generation
    if answered is not None:
        _ANSWERED[child] = answered
    log.info("GLiNER model child pid %s holds the model on the card under the card lease "
             "(start and load %.1f s; the worth rule counts %.1f s)",
             child.pid, time.monotonic() - started, CARD_CHILD_START_S)


def _card_child_down() -> None:
    """The card lease client's `to_cpu`: stop the card child and wait for its exit (ADR-055 D5:
    a child that touched the card exits when it leaves the card)."""
    child = _CARD_CHILD
    if child is not None:
        child.stop(stop_kind="swap")


def _card_client() -> Any:
    """GLiNER's card lease client for the model child path, built once; the holder name is the
    in-process one, so other clients see no change (D5)."""
    global _CARD
    with _LOCK:
        if _CARD is None:
            from ..managers.background_model_lease import BackgroundModelLease
            from .knowledge_graph import (
                GLINER_MODEL_NAME,
                _GLINER_CPU_S_PER_TEXT,
                _GLINER_GPU_S_PER_TEXT,
            )

            _CARD = BackgroundModelLease(
                "ner:gliner", kind="ner", engine="gliner",
                display=f"GLiNER ({GLINER_MODEL_NAME.rsplit('/', 1)[-1]})", vram_mib=None,
                to_gpu=_card_child_up, to_cpu=_card_child_down,
                gpu_s_per_item=_GLINER_GPU_S_PER_TEXT, cpu_s_per_item=_GLINER_CPU_S_PER_TEXT,
                move_s=CARD_CHILD_EXIT_S, start_s=CARD_CHILD_START_S,
            )
        return _CARD


def _call_predict(child: Any, device: str, text: str, entity_types: List[str]) -> List[dict]:
    from .knowledge_graph import GLINER_MAX_TEXT_LEN, GLINER_MODEL_NAME, GLINER_THRESHOLD

    # A call queued behind a child's first load waits for that load too: until this child process
    # has answered once, every call gets the load's time as well, not only its own.
    generation = child.generation
    warm = generation is not None and _ANSWERED.get(child) == generation
    timeout = PREDICT_TIMEOUT_S if warm else LOAD_TIMEOUT_S + PREDICT_TIMEOUT_S
    reply, _ = child.call(
        "predict",
        {
            "model_name": GLINER_MODEL_NAME,
            "device": device,
            # Cut here as the in-process path cuts: an over-long text never reaches the pipe.
            "text": text[:GLINER_MAX_TEXT_LEN],
            "labels": list(entity_types),
            "threshold": GLINER_THRESHOLD,
            "max_len": GLINER_MAX_TEXT_LEN,
        },
        timeout=timeout,
    )
    answered = child.generation
    if answered is not None:
        _ANSWERED[child] = answered
    entities = reply.get("entities")
    return entities if isinstance(entities, list) else []


def _predict_one(card: Any, steady: Any, steady_device: str, text: str,
                 entity_types: List[str]) -> List[dict]:
    """One text: on the card child while a stint of `card` holds the card, else in the steady child."""
    where = card.compute(1) if card is not None else contextlib.nullcontext(steady_device)
    with where as device:
        if device == "cuda":
            child = _CARD_CHILD
            if child is None or not child.is_running:
                card.let_go("the GLiNER card child is gone")
            else:
                try:
                    return _call_predict(child, "cuda", text, entity_types)
                except (ChildDiedError, ChildTimeoutError, ChildCircuitOpenError) as exc:
                    # ADR-052 L8: a child that dies on the card releases the lease; the text goes
                    # to the CPU, and so does the rest of the batch.
                    card.let_go("the GLiNER card child died")
                    if _backend_stopping():
                        raise
                    log.warning("GLiNER card child failed (%s): the card is let go and the pass "
                                "continues on the CPU", exc.message)
        with _cpu_work.computing_on_the_cpu("GLiNER on the CPU", on_cpu=steady_device == "cpu"):
            return _call_predict(steady, steady_device, text, entity_types)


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


def extract_entities(texts: List[dict], entity_types: List[str], device: Optional[str]) -> List[dict]:
    """`KnowledgeGraph.extract_entities_gliner` with the model in a model child (ADR-055 S3)."""
    global _ACTIVE
    if not _gliner_installed():
        log.debug("GLiNER not installed — skip entity extraction (install with: uv sync --extra graph-ner --inexact)")
        return []
    # The consent check stays in the backend and starts no child (ADR-055 D2, owner decision 2).
    if not _model_is_cached():
        raise _not_cached_error()

    usable = [item for item in texts if len(item.get("text", "") or "") >= 20]
    all_entities: List[dict] = []
    if not usable:
        log.info("GLiNER extracted %d entities from %d texts", 0, len(texts))
        return all_entities

    steady_device, gated = _route(device)
    with _LOCK:
        _ACTIVE += 1
    try:
        steady, steady_device = _steady_child_for(steady_device)
        if steady_device != "cpu":
            gated = False
        card = _card_client() if gated else None
        # More than one text is bulk work: one card lease use for it, when worth the card child's start.
        stint = (card.stint("entity extraction", len(usable)) if card is not None and len(usable) > 1
                 else contextlib.nullcontext())
        with stint:
            for done, item in enumerate(usable):
                source_id = item.get("source_id", "")
                text = item.get("text", "")
                try:
                    entities = _predict_one(card, steady, steady_device, text, entity_types)
                except ChildCircuitOpenError as exc:
                    log.warning("GLiNER model child is paused after repeated deaths; the rest of this "
                                "pass (%d of %d texts) is skipped: %s", len(usable) - done, len(usable),
                                exc.message)
                    break
                except ChildDiedError as exc:
                    if _backend_stopping():
                        log.info("GLiNER pass stopped with the backend: %s", exc.message)
                        break
                    log.warning("GLiNER model child died on %s; it starts again for the next text: %s",
                                source_id, exc.message)
                    continue
                except ChildTimeoutError as exc:
                    log.warning("GLiNER model child timed out on %s and was stopped: %s", source_id, exc.message)
                    continue
                except ChildError as exc:
                    if not _a_load_failure(exc):
                        if isinstance(exc, ChildInvalidRequestError):
                            log.warning("GLiNER model child refused %s: %s", source_id, exc.message)
                        else:
                            log.debug("GLiNER extraction failed for %s: %s", source_id, exc.message)
                        continue
                    # A failed load leaves no use for the child: it exits now unless siblings wait.
                    steady.stop_if_idle("idle_unload")
                    if isinstance(exc, ChildNotCachedError):
                        raise _not_cached_error() from exc
                    if isinstance(exc, ChildMissingExtraError):
                        log.debug("GLiNER not installed in the model child — skip entity extraction: %s",
                                  exc.message)
                        return []
                    kind = "out of memory" if isinstance(exc, ChildOomError) else "did not load"
                    raise RuntimeError(f"GLiNER {kind} in its model child: {exc.message}") from exc
                except OSError as e:
                    # The child could not be started at all (no log folder, no interpreter): every
                    # text would fail the same way, so say it once, where it is seen, and stop.
                    log.warning("GLiNER model child could not start (%s: %s); the rest of this pass "
                                "(%d of %d texts) is skipped", type(e).__name__, e,
                                len(usable) - done, len(usable))
                    break
                except Exception as e:
                    log.debug("GLiNER extraction failed for %s: %s", source_id, e)
                    continue
                for ent in entities:
                    if not isinstance(ent, dict):
                        continue
                    label = str(ent.get("text", "")).strip()
                    ent_type = ent.get("label", "concept")
                    if not label or len(label) < 2:
                        continue
                    all_entities.append({
                        "entity": label,
                        "type": ent_type,
                        "source_id": source_id,
                        "score": float(ent.get("score", 0.0)),
                    })
    finally:
        with _LOCK:
            _ACTIVE = max(0, _ACTIVE - 1)
            deferred = _STOP_WHEN_IDLE if _ACTIVE == 0 else None
        if deferred:
            stop_children_when_idle(deferred)

    log.info("GLiNER extracted %d entities from %d texts", len(all_entities), len(texts))
    return all_entities


def _running_children() -> List[Any]:
    """The supervisors whose process runs now. The supervisors themselves are kept after a stop, for
    their death history (the pause after three deaths), so a reference alone says nothing."""
    return [child for child in (_STEADY, _CARD_CHILD) if child is not None and child.is_running]


def has_children() -> bool:
    with _LOCK:
        return bool(_running_children())


def stop_children_when_idle(reason: str) -> bool:
    """Stop both children now, or after the running passes end (a settings change that replaces
    them, ADR-055 D2). A pass in flight is never cut, so sibling calls are never failed by it."""
    global _STOP_WHEN_IDLE
    with _LOCK:
        if _ACTIVE > 0:
            _STOP_WHEN_IDLE = reason
            return False
        _STOP_WHEN_IDLE = None
        running = _running_children()
        if not running:
            return False
    log.info("GLiNER model children stop: %s", reason)
    for child in running:
        child.stop(stop_kind="swap")
    return True


def shutdown_children() -> None:
    """Backend shutdown: stop both children (registry stop reason `backend_stop`)."""
    global _SHUTTING_DOWN, _STOP_WHEN_IDLE
    with _LOCK:
        steady, card_child = _STEADY, _CARD_CHILD
        _STOP_WHEN_IDLE = None
        _SHUTTING_DOWN = True
    try:
        for child in (card_child, steady):
            if child is not None:
                try:
                    child.shutdown()
                except Exception as e:
                    log.warning("Error stopping a GLiNER model child during shutdown: %s", e)
    finally:
        with _LOCK:
            _SHUTTING_DOWN = False


def loaded_models() -> List[Dict[str, Any]]:
    """Read-only rows for the running GLiNER children (the registry samples their memory)."""
    from .knowledge_graph import GLINER_MODEL_NAME

    with _LOCK:
        pairs = ((_STEADY, _STEADY_DEVICE), (_CARD_CHILD, "cuda"))
    rows: List[Dict[str, Any]] = []
    for child, device in pairs:
        if child is None or not child.is_running:
            continue
        pid = child.pid
        if pid is None:
            continue
        dev = str(device or "cpu")
        location = "vram" if dev.startswith("cuda") else ("unified" if dev == "mps" else "ram")
        rows.append({
            "kind": "gliner",
            "name": GLINER_MODEL_NAME,
            "model": GLINER_MODEL_NAME,
            "location": location,
            "device": dev,
            "in_process": False,
            "ram_mb": None,
            "vram_mib": None,
            "pid": pid,
        })
    return rows
