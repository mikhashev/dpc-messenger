"""
Llama Server Supervisor — one DPC-owned `llama-server` child per alias.

Route (b2) of ADR-040: DPC starts the server with per-alias flags, watches
`/health`, captures `/props` as the capability record, and stops it on drain
or shutdown. One process, keyed by alias — no queue, no priorities, no model
rotation; those are D4-β and land only after gates G3–G5.

Two standing constraints from the 2026-08-19 window are encoded here rather
than remembered:

- `terminate()` is never called on the child. On Windows it kills the process
  with its stdio buffers unflushed, which is why a week of server logs came
  out empty. The child is spawned with CREATE_NEW_PROCESS_GROUP and asked to
  stop with CTRL_BREAK_EVENT (SIGINT elsewhere), which flushes.
- `GGML_BACKEND_PATH` is set whenever a CUDA backend ships beside the binary,
  because without it the server silently runs on the CPU.
"""

import asyncio
import contextlib
import contextvars
import functools
import hashlib
import itertools
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import weakref
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, NoReturn, Optional, Tuple

from .. import process_registry as _procreg
from ..resource_snapshot import async_log_operation_resources
from . import engine_prestart
from . import kv_snapshots as _kv
from . import llama_server_fetcher as _fetcher
from .llama_server_fetcher import (
    DPC_HOME,
    LLAMA_CPP_TAG,
    find_cuda_backend,
    install_pin,
    pins_dir,
    resolve_binary,
    server_binary_name,
)
from .local_engine_pin_fetcher import (
    _is_pin,
    _same_path,
    _start_passed_at,
    installed_pins,
    note_start_passed,
    prune_pins,
    read_marker,
    refusal_text,
    retained_pin,
)

logger = logging.getLogger(__name__)

# The child needs its own process group for CTRL_BREAK_EVENT to reach it —
# and only that group, so the signal does not take the backend down with it.
_CREATION_NEW_PROCESS_GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0

DEFAULTS: Dict[str, Any] = {
    "n_ctx": 262144,
    # None means AUTO: the ladder in _launch_auto_kv steps q8_0 -> q4_0 (f16
    # is not a rung, see KV_LADDER), admitting each by the card's VRAM
    # arithmetic and then reading the child's own out-of-memory verdict from
    # its log tail. An alias that names a type gets exactly that type, one
    # attempt.
    "cache_type_k": None,
    "cache_type_v": None,
    # Measured 2026-08-19 on b10472 at 139 490 tokens: without an explicit
    # -ngl the server left one context at 0/66 layers on the GPU-less side of
    # the split and the draft contexts at 57-59/66, disabling fused Gated
    # Delta Net there; every context fully on the GPU was worth +11.3 %
    # (704.5 -> 784.4 tok/s) and the layer-0 warnings went 5 -> 0. An alias
    # can still override this for a card that cannot hold all layers.
    "n_gpu_layers": 999,
    # None, not False: the binary's own default is `auto`, and False is what the
    # form writes when its owner picks "off". Holding False here made those two
    # the same value, so "off" could not be expressed at all.
    "flash_attn": None,
    "mmproj": None,
    "spec_type": "draft-mtp",
    # 3 came from one synthetic prompt on 2026-08-19 comparing acceptance
    # RATES (0.686 against 4's 0.578) — the wrong quantity: what a turn gets is
    # acceptance x n, and 7 547 production tasks give 0.592 at n=3 against
    # 0.589 at n=4, i.e. 2.78 tokens per target pass against 3.35. The value
    # stays until its owner picks; the aliases already override it with 4.
    "spec_draft_n_max": 3,
    # None = the server's own choice (4 unified slots on b10472; unmeasured on
    # b11146, where the fleet sets 2 and the child logs n_slots = 2). An explicit
    # value is ALWAYS sent, so -np 1 is expressible — the old guard ate it and
    # the config said 1 while the server ran 4.
    "n_parallel": None,
    # Micro-batch. None = the build's own 512. Measured 2026-08-20 on this pin
    # and card (llama-bench, logs in ~/.dpc/logs/bench-2026-08-20-prefill): at a
    # 60 000-token prefill 1024 is worth +5.6 % over 512 and 2048 a further
    # +2.8 %, while at 512-8192 tokens the same flag moves nothing (-0.6 % …
    # +0.5 %). The effect needs depth, which is where this fleet lives, and it
    # costs VRAM: 512 -> 1024 measured +683 MiB on the production child. n_batch
    # is exposed beside it because the two are read together; the build's
    # default is 2048 and micro-batches are cut from it.
    "n_batch": None,
    "n_ubatch": None,
    # How many context checkpoints the child keeps per slot, and how far apart.
    # None = the build's own 32 / 8192, which is what every install had. The
    # reason to name them is size, not availability: a checkpoint is a snapshot
    # of the recurrent state and grows with depth (~150 MiB near the start to
    # ~920 MiB at ~196K tokens, qwen3.8-27B on b11146, 2026-09-24..28), so at
    # the build's 32 a parked deep conversation is mostly checkpoints, not
    # attention KV. With the host cache holding whole conversations, the
    # checkpoint count decides how many of them fit.
    # The trade is where the engine can resume from after a prefix divergence;
    # with the stable-prefix layout the divergence sits in the turn tail, which
    # is exactly what the surviving checkpoints cover.
    "ctx_checkpoints": None,
    "checkpoint_min_step": None,
    "kv_unified": True,
    # The minimum chunk the child will try to reuse from a cached prefix by
    # shifting KV instead of re-reading it. None = the build's own 0, which is
    # off: today any divergence inside the prefix throws away everything behind
    # it. Ours sit early — the knowledge index and the scratchpad are rebuilt
    # ahead of the whole history — which is what this flag would survive, but the
    # child disables it whenever --mmproj is passed (the 27B today; backlog
    # CACHE-REUSE-HAS-NEVER-BEEN-ACTIVE-…), so there it does nothing.
    # 0 is expressible and means off, which is why the guard tests None.
    "cache_reuse": None,
    "cache_ram_mib": None,
    # The most tokens one image may take in the vision encoder; None = the flag
    # is not sent and the child reads the limit from the model file. On b11146
    # with the Qwen3.8 projector that default is 4082 tokens, one token being a
    # 32x32 px cell (patch 16 x merge 2), so anything above ~4.2 MP reaches the
    # model downsized (measured 2026-09-30, board card
    # AN-IMAGE-REACHES-THE-VISION-MODEL-THROUGH-FOUR-DOORS). Named after the
    # flag, `--image-max-tokens`. The floor, `--image-min-tokens`, is not a key
    # here: it has its own card and nothing measured it yet.
    "image_max_tokens": None,
    # What a loaded context costs beyond weights and attention-KV, in MiB. None
    # uses the figure below, which was measured on one model: every term in it
    # is model-shaped, so an alias serving a different model owns its own.
    "vram_overhead_mib": None,
    "slot_save_path": None,
    "jinja": True,
    "start_timeout_s": 300.0,
    "extra_args": [],
}


# A supervisor's child, watcher, start lock and shielded stops are loop-bound, and
# agent tools run on a per-call loop that closes when the call returns
# (`ToolRegistry.execute`). The service binds its own loop here at start; a call
# arriving on another running loop is run there instead, as
# `LocalApiServer._send_on_owner_loop` reroutes a send. Unbound or not running:
# the caller's loop, as before.
_OWNER_LOOP: Optional[asyncio.AbstractEventLoop] = None


def bind_owner_loop(loop: Optional[asyncio.AbstractEventLoop]) -> None:
    """Make `loop` the one every supervisor runs its lifecycle on; None unbinds."""
    global _OWNER_LOOP
    _OWNER_LOOP = loop


# The consent service a missing pin is asked for through (`ModelDownloadService`).
# Unbound (tests, scripts): the owner's start installs the pin itself, in a thread.
_MODEL_DOWNLOAD_SERVICE: Optional[Any] = None


def bind_model_download_service(service: Optional[Any]) -> None:
    """Make `service` the one a missing pin is offered through; None unbinds."""
    global _MODEL_DOWNLOAD_SERVICE
    _MODEL_DOWNLOAD_SERVICE = service


# The settings the idle swap reads (`[local_engines] swap_when_idle`, read at each look, and
# `swap_wait_s`, read once at a request's acceptance). Unbound (tests, scripts that run no
# service): no swap, today's refusal. Bound by the service at start, as the consent service is.
_LOCAL_ENGINE_SETTINGS: Optional[Any] = None


def bind_local_engine_settings(settings: Optional[Any]) -> None:
    """Make `settings` the one the idle swap is read from; None unbinds."""
    global _LOCAL_ENGINE_SETTINGS
    _LOCAL_ENGINE_SETTINGS = settings
    engine_prestart.bind_settings(settings)


def swap_policy() -> Tuple[bool, int]:
    """(swap_when_idle, swap_wait_s) as the settings hold them now; (False, 0) unbound
    or unreadable. A change needs no restart: it reaches the next request."""
    settings = _LOCAL_ENGINE_SETTINGS
    if settings is None:
        return False, 0
    try:
        return bool(settings.get_swap_when_idle()), int(settings.get_swap_wait_s())
    except Exception:
        logger.warning("the idle-swap settings are unreadable; no swap", exc_info=True)
        return False, 0


def _caller_idle_s() -> int:
    """`caller_idle_s` as the settings hold it now; 0, no window, unbound or unreadable.
    Read at each use, so a change needs no restart."""
    settings = _LOCAL_ENGINE_SETTINGS
    if settings is None:
        return 0
    try:
        return int(settings.get_caller_idle_s())
    except Exception:
        logger.warning("the caller window setting is unreadable; no window", exc_info=True)
        return 0


# ADR-044 point 9: set while a call is served to a peer, holding its node id.
# A ContextVar because the mark has to reach `ensure_running` and `call_slot`
# through LLMManager and the provider without a parameter on every signature;
# it follows the awaits of the task that set it and nothing else. Read by both
# local engines; `strata_supervisor` re-exports it.
_PEER_CALL: contextvars.ContextVar = contextvars.ContextVar("dpc_strata_peer_call", default=None)


@contextlib.contextmanager
def serving_a_peer(peer_id: str):
    """Mark the calls made inside as served to `peer_id`."""
    token = _PEER_CALL.set(peer_id or "peer")
    try:
        yield
    finally:
        _PEER_CALL.reset(token)


def peer_being_served() -> Optional[str]:
    """The peer the current call is served to, or None for the owner's own call."""
    return _PEER_CALL.get()


# ADR-044, the card queue, rule 10: set while a background call is made, holding its name. A
# ContextVar for the reason `_PEER_CALL` is one. It is asked at `ensure_running`, and only while
# `swap_when_idle` is on: such a call neither swaps nor queues, it runs on a child already on the
# card, and otherwise it is skipped and `last_background_skip` says so. Nothing tries a skip again:
# each name carries what follows it instead.
_BACKGROUND_CALLS = {
    "self_reflection_confirmation": "The extraction goes on and treats this conversation as general.",
    "skill_reflection": "This reflection ends, and the next long task that uses a skill reflects.",
    "snapshot_summarize": "The browser snapshot falls back to Phase 1 truncation with clickable refs preserved.",
}
_BACKGROUND_CALL: contextvars.ContextVar = contextvars.ContextVar("dpc_background_call", default=None)


@contextlib.contextmanager
def a_background_call(what: str):
    """Mark the calls made inside as the background call `what`. A skip raises
    `BackgroundCallSkipped` out of the body, which the caller handles as any failed call."""
    if what not in _BACKGROUND_CALLS:
        raise ValueError(f"unknown background call: {what!r}")
    token = _BACKGROUND_CALL.set(what)
    try:
        yield
    finally:
        _BACKGROUND_CALL.reset(token)


# A request somebody is waiting on with less patience for the card than the setting gives:
# (seconds, why). A ContextVar for the reason `_PEER_CALL` is one. Read only where a request gets
# its deadline, `_QueuedRequest`, so it bounds waiting and no work, and with the swap off, where no
# request stands in line, it does nothing.
_CARD_WAIT_LIMIT: contextvars.ContextVar = contextvars.ContextVar("dpc_card_wait_limit", default=None)


@contextlib.contextmanager
def waiting_for_the_card_at_most(wait_s: float, why: str):
    """A call made inside waits in the card queue at most `wait_s`, or `swap_wait_s` where that
    is less. `why` is what its refusal names in place of the setting."""
    token = _CARD_WAIT_LIMIT.set((wait_s, why))
    try:
        yield
    finally:
        _CARD_WAIT_LIMIT.reset(token)


# ADR-044, the card queue, rule 9, second sentence: set while a request's description is asked for.
# A ContextVar for the reason `_PEER_CALL` is one. Without it a request asking for another excluding
# alias meets the refusal, whatever the call is.
_CARD_BORROW: contextvars.ContextVar = contextvars.ContextVar("dpc_card_borrow", default=False)
# Hard per-turn cap on mid-turn card borrows (settled at 2 by ADR-044 amendment, 2026-12-08).
# Multiple calls in the same round reuse the active borrow and count as 1 borrow.
MAX_CARD_BORROWS_PER_TURN = 2


@contextlib.contextmanager
def a_card_borrow():
    """A call made inside is a request's description: it may give up the request's own alias
    (`_why_no_card_borrow` says when not), which nothing else inside the request may."""
    token = _CARD_BORROW.set(True)
    try:
        yield
    finally:
        _CARD_BORROW.reset(token)


def in_card_borrow() -> bool:
    """True when the current call runs inside `a_card_borrow()` under a live turn hold (`_CARD_HOLD`)."""
    hold = _CARD_HOLD.get()
    return bool(_CARD_BORROW.get() and hold is not None and hold.live)


def _foreign_owner_loop() -> Optional[asyncio.AbstractEventLoop]:
    """The owner loop when the caller runs on another one and the owner is alive."""
    owner = _OWNER_LOOP
    if owner is None or owner.is_closed() or not owner.is_running():
        return None
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return None if here is owner else owner


def on_the_owner_loop(fn):
    """Run the coroutine function `fn` on the owner loop when called from another.

    The caller awaits the result there. Cancelling the caller cancels the
    owner-side task (`wrap_future` cancels the concurrent future, which cancels
    the task through `call_soon_threadsafe`), and that task runs its own cleanup
    on a loop that lives; the caller does not wait for it. Contextvars travel:
    `run_coroutine_threadsafe` schedules from the caller's context, so a peer
    mark (`serving_a_peer`) reaches the owner-side call."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        owner = _foreign_owner_loop()
        if owner is None:
            return await fn(*args, **kwargs)
        future = asyncio.run_coroutine_threadsafe(fn(*args, **kwargs), owner)
        return await asyncio.wrap_future(future)

    wrapper.runs_on_the_owner_loop = True
    return wrapper


class LlamaServerError(RuntimeError):
    """A supervisor failure, carrying the child's last log lines when it has any."""

    def __init__(self, message: str, log_lines: Optional[List[str]] = None):
        tail = "".join(f"\n  | {line}" for line in (log_lines or [])[-12:])
        super().__init__(f"{message}{tail}")
        self.log_lines = log_lines or []


class CardHeldError(LlamaServerError):
    """Another local engine holds the card (ADR-044 point 4); never retried."""

    def __init__(self, message: str, holder_alias: str, holder_engine: str):
        super().__init__(message)
        self.holder_alias = holder_alias
        self.holder_engine = holder_engine


class CardQueueRefusal(CardHeldError):
    """The card queue let this request go without the card (ADR-044, amendment 2026-11-02, the
    card queue, rules 5, 7 and 12): its deadline passed, a peer met a waiting place, or its place
    was taken away. `provider_unavailable` at both doors; never retried and never tried again by
    another path, which would only stand in the same line."""


class TakenOutOfTheCardQueue(CardQueueRefusal):
    """A person's Stop or owner queue removal took this request out of the line (rule 12):
    a stopped turn, not a failed one."""

    def __init__(
        self,
        message: str,
        holder_alias: str = "",
        holder_engine: str = "",
        *,
        by_owner_in_map: bool = False,
    ):
        super().__init__(message, holder_alias, holder_engine)
        self.by_owner_in_map = bool(by_owner_in_map)


class TakenOutOfTheSlotQueue(TakenOutOfTheCardQueue):
    """A person's Stop took this turn out of the slot queue (ADR-044, the slot queue, point 4):
    it waited for another conversation's slot, not for the card; `holder_alias` is the alias."""


class BackgroundCallSkipped(CardQueueRefusal):
    """A background call found its alias not on the card, or a place waiting (rule 10). Nothing
    was started, marked or queued, and it is in `last_background_skip`. A `CardQueueRefusal` for
    its "never retried": it never stood in the queue, and nothing tries it again."""


class SlotQueueRefusal(CardQueueRefusal):
    """The slot queue let this call go without the slot (ADR-044, amendment 2026-11-17, the slot queue,
    point 9): a gateway call's card deadline passed while it waited for the slot. `provider_unavailable`
    at the door, as the card queue's refusal is; never retried."""


class EngineDrainingError(LlamaServerError):
    """A new call or start met a supervisor that is draining. Its own class so that the peer door
    reads it as `provider_unavailable` (rule 15) and not as a failure mid-call."""


class InsufficientHostResourcesError(LlamaServerError):
    """Host RAM, Windows free commit, or free CPU cores fell below the pre-start threshold."""


class PinNotInstalledError(LlamaServerError):
    """The engine's pin is not on disk and this start did not fetch it: the owner
    is asked through the model-download consent flow, a peer is not. Never retried."""

    def __init__(self, message: str, download_name: str):
        super().__init__(message)
        self.download_name = download_name


# --- the retained pin (B2 step 3) --------------------------------------------
# `pin` is the constant a build names (LLAMA_CPP_TAG, STRATA_RELEASE_TAG); the
# running pin is the folder a child was actually started from (`_pin_root`), which
# is the retained pin while the new one is not downloaded, or after it failed its
# first start. The rollback is DPC's own rule, not Strata's `--rollback-engine`.


def _build_fault(error: BaseException) -> BaseException:
    """Mark `error` as the build's own failure at start (the child died or never
    answered /health or /props, the version check refused, the smoke failed): only
    such a failure of a new pin's first start rolls back to the retained pin."""
    error._build_fault = True
    return error


# The pin a first start rolled back from -> {"engine", "from", "to", "reason", "at",
# "to_root"}, keyed by `_same_path` of the failed root. In memory: later starts run
# `to_root` until a backend restart, or Strata's Reset (`reset_failure`).
_ROLLBACKS: Dict[str, Dict[str, Any]] = {}
# Roots whose passed start this process has already recorded (and pruned after).
_PASSES_NOTED: set = set()
# Every supervisor made, for the roots that must survive a prune.
_SUPERVISORS: "weakref.WeakSet[LlamaServerSupervisor]" = weakref.WeakSet()


def _roots_in_use() -> List[Path]:
    """Pin roots a live child runs from, and the folder of every configured binary."""
    roots: List[Path] = []
    for sup in list(_SUPERVISORS):
        proc = sup._proc
        if sup._pin_root is not None and proc is not None and proc.returncode is None:
            roots.append(sup._pin_root)
        configured = sup.config.get("binary_path")
        if configured:
            roots.append(Path(str(configured)).parent)
    return roots


async def _toast(title: str, message: str, event: str = "error_toast") -> None:
    """A toast event (`error_toast`, which the UI shows as a blocking alert, unless `event`
    says `notice_toast`), through the local API the consent service holds (bound by the
    service); nothing when none is bound."""
    api = getattr(_MODEL_DOWNLOAD_SERVICE, "local_api", None)
    if api is None:
        return
    try:
        await api.broadcast_event(event, {"title": title, "message": message, "duration": 10000})
    except Exception:
        logger.debug("broadcast_event(%s) failed", event, exc_info=True)


def _pins_of(fetcher: Any, tag: str, engine: str) -> Dict[str, Any]:
    """One engine's block of `local_engine_status` `pins`. Reads the pin markers: run it in a thread.
    `rolled_back_to` is the latest rollback on this engine and `running_pin` one live
    child's folder, whichever alias: with two aliases on one engine they name one of them."""
    folder = fetcher.pins_dir()
    retained = retained_pin(folder, tag)
    running = next((
        sup._pin_root.parent.name for sup in list(_SUPERVISORS)
        if sup.ENGINE == engine and sup._pin_root is not None
        and sup._proc is not None and sup._proc.returncode is None
    ), None)
    rolled = [r for r in _ROLLBACKS.values() if r["engine"] == engine]
    last = max(rolled, key=lambda r: r["at"]) if rolled else None
    installed = []
    for p in installed_pins(folder):
        when = _start_passed_at(p["marker"])
        installed.append({
            "tag": p["tag"], "platform": p["platform"],
            "start_passed_at": when.isoformat() if when else None,
        })
    return {
        "pin": tag,
        "retained_pin": retained["tag"] if retained else None,
        "running_pin": running,
        "rolled_back_to": {k: last[k] for k in ("from", "to", "reason", "at")} if last else None,
        "installed_pins": installed,
    }


def _pins_status() -> Dict[str, Any]:
    """`local_engine_status` `pins`: per engine, its installed pins and which runs."""
    from . import strata_fetcher

    return {
        _fetcher.DOWNLOAD_NAME: _pins_of(_fetcher, LLAMA_CPP_TAG, "llama-server"),
        strata_fetcher.DOWNLOAD_NAME: _pins_of(strata_fetcher, strata_fetcher.STRATA_RELEASE_TAG, "strata"),
    }


# The idle swap (ADR-044, amendment 2026-11-02). The last one this process made, in
# `local_engine_status` as `last_swap`: {"from", "to", "from_engine", "to_engine",
# "at", "parked_dropped", "live_saved"}. `live_saved` (amendment 2026-11-13, KV snapshots,
# point 10) is null when the engine held no live conversation or its KV snapshots folder is
# off, else {"outcome", "bytes", "ms", "reason"}. In memory, as `_ROLLBACKS` is.
_LAST_SWAP: Optional[Dict[str, Any]] = None
# How often a swap looks at a busy holder's in-flight count, and how many holders one
# start swaps out before it gives up and takes the refusal (a holder that comes back
# each time the card is let go is a ping-pong, not a swap).
_SWAP_POLL_S = 0.1

# Whether a supervisor is still the one its alias is configured with: a settings save
# can retire it while a stop drains, and a retired supervisor must not be reopened,
# or a late provider could start a child nobody tracks. The provider module, which
# owns the registry, sets this when it loads; without it (tests that build bare
# supervisors) every supervisor counts as configured.
_still_configured: Callable[["LlamaServerSupervisor"], bool] = lambda _supervisor: True
_MAX_SWAP_ROUNDS = 4
# How soon a start asks a card lease again after it answered `refused` or `could_not_let_go`
# (ADR-052 L6); at most `_MAX_SWAP_ROUNDS` asks per lease and start, then the lease is waited for
# like a busy holder until the start's deadline. The lease line reads this same constant.
_LEASE_ASK_AGAIN_S = 1.0
# How long a person's Stop engine on a card lease waits for it to let go when no timeout is given
# (`stop_local_engine`): an unload takes about a second and an engine's stop seconds.
LEASE_STOP_BY_HAND_S = 120.0
_swap_clock = time.monotonic
# The toasts of swaps, held until sent: a task nobody references can be collected.
_SWAP_TOASTS: "set[asyncio.Future]" = set()


def last_swap() -> Optional[Dict[str, Any]]:
    """The last idle swap this process made, or None."""
    return dict(_LAST_SWAP) if _LAST_SWAP else None


# The outcome of a KV snapshot save that was not tried (a skip, with its reason); the tried
# ones are `kv_snapshots`' outcome kinds.
_KV_SKIPPED = getattr(_kv, "SKIPPED", "skipped")


def _kv_outcome(outcome: str, reason: Optional[str], nbytes: Optional[int] = None,
                ms: Optional[int] = None) -> Dict[str, Any]:
    """`live_saved`'s shape, also what `kv_snapshots.note_save` keeps."""
    return {"outcome": outcome, "bytes": nbytes, "ms": ms, "reason": reason}


# The words of the switch a KV snapshot save runs at ("at a switch from … to …"), for its log
# lines; None at a stop. A ContextVar, so a drain's skip beside a switch save is never worded so.
_KV_AT_A_SWITCH: contextvars.ContextVar = contextvars.ContextVar("dpc_kv_at_a_switch", default=None)
# The deletion reason of a prefix that moved, the provider's word for the same deletion.
_KV_PREFIX_MISMATCH = "prefix_mismatch"
# What slot 0 holds after a switch restore tried since the last sent call: never that call.
_KV_SLOT_RESTORED = "slot 0 was restored at a switch after the last sent call, so it no longer holds that call"
_KV_SLOT_WIPED = "a restore at a switch after the last sent call failed and wiped slot 0"
_KV_SLOT_UNKNOWN = ("a restore at a switch after the last sent call did not finish, so what slot 0 holds "
                    "is unknown")
# Kept free of a switch's save and restore before the incoming request's deadline: the call itself
# still has to go out.
_KV_SWITCH_DEADLINE_MARGIN_S = 2.0


def _kv_key_words(agent_id: Optional[str], conversation_id: Optional[str]) -> str:
    return f"agent {agent_id or '-'} conversation {conversation_id or '-'}"


def _kv_switch_words(record: Optional[Dict[str, Any]], caller_kind: Optional[str],
                     agent_id: Optional[str], conversation_id: Optional[str], peer_id: Optional[str]) -> str:
    """"at a switch from <the record's key> to <the incoming call>"."""
    if caller_kind == "peer":
        incoming = f"a peer's call (node {peer_id})"
    elif caller_kind == "gateway":
        incoming = "a gateway client's call"
    elif caller_kind is None:
        incoming = "a background call"
    else:
        who = "an agent" if caller_kind == "agent" else "the owner's chat"
        incoming = f"{who} call ({_kv_key_words(agent_id, conversation_id)})"
    outgoing = (_kv_key_words(record.get("agent_id"), record.get("conversation_id"))
                if record else "no recorded call")
    return f"at a switch from {outgoing} to {incoming}"


# The incoming restore's estimate at a switch ({"words", "said"}), for the one decision line: the
# save's line names it and marks it said; a switch that only restores says it from the restore.
_KV_SWITCH_INCOMING: contextvars.ContextVar = contextvars.ContextVar("dpc_kv_switch_incoming", default=None)


def _kv_incoming_words() -> str:
    """"; incoming restore …" inside a switch that restores, marked said; "" otherwise."""
    held = _KV_SWITCH_INCOMING.get()
    if not held or not held.get("words"):
        return ""
    held["said"] = True
    return f"; {held['words']}"


def _kv_at_words() -> str:
    """" at a switch from …" inside a switch save, "" at a stop."""
    words = _KV_AT_A_SWITCH.get()
    return f" {words}" if words else ""


def _kv_read_rate_words(rates: Optional[Dict[str, Any]]) -> str:
    """The read rate the threshold used, and whether the cap of `capped_read_rate` cut it."""
    used = _kv.capped_read_rate(rates)
    if used is None:
        return "read rate unknown"
    recorded = (rates or {}).get("read_bytes_per_s")
    capped = isinstance(recorded, (int, float)) and recorded > used
    cap = f" (capped at {_kv.READ_RATE_CAP_OF_WRITE:g} x the write rate)" if capped else ""
    return f"read rate {used / 1e6:.0f} MB/s{cap}"


def _kv_restore_read_rate(rates: Optional[Dict[str, Any]]) -> Optional[float]:
    """The read rate a restore estimate uses: `capped_read_rate`, else the write rate; None while unmeasured."""
    write = (rates or {}).get("write_bytes_per_s")
    return _kv.capped_read_rate(rates) or (write if isinstance(write, (int, float)) and write > 0 else None)


def _size_words(nbytes: Any) -> str:
    n = float(nbytes or 0)
    return f"{n / 1e9:.1f} GB" if n >= 1e8 else f"{n / 1e6:.0f} MB"


def _live_saved_words(alias: str, live_saved: Optional[Dict[str, Any]]) -> str:
    """The notice's live-conversation part, led by "; ", or "" when nothing is said."""
    if not live_saved:
        return ""
    record = _kv.engine_call_of(alias) or {}
    who = (f"the live conversation of agent '{record['agent_id']}'"
           if record.get("caller_kind") == "agent" and record.get("agent_id") else "the live conversation")
    if live_saved.get("outcome") == _kv.SAVED:
        secs = (live_saved.get("ms") or 0) / 1000.0
        return f"; {who} saved ({_size_words(live_saved.get('bytes'))}, {secs:.1f} s)"
    return (f"; {who}: history kept; its KV cache was not saved, so the next turn re-reads it: "
            f"{live_saved.get('reason') or live_saved.get('outcome')}")


# The last skip of each background call (ADR-044, the card queue, rule 10), in
# `local_engine_status` as `last_background_skip`: name, then {"alias", "reason", "what_follows",
# "at"}. One row per name, so one that skips often does not hide another. In memory, as
# `_LAST_SWAP` is.
_LAST_BACKGROUND_SKIP: Dict[str, Dict[str, Any]] = {}


def last_background_skip() -> Dict[str, Dict[str, Any]]:
    """The last skip of each background call this process made; empty before one."""
    return {what: dict(row) for what, row in _LAST_BACKGROUND_SKIP.items()}


# The stops of holders being swapped out, held until done. Each runs as its own task so that a
# request's deadline or cancel leaves it running to its end (ADR-044, the card queue, decisions
# 2 and 3); a task nobody references can be collected.
_SWAP_STOPS: "set[asyncio.Future]" = set()
# How long a request with no time left waits for what stands between it and the claim once
# nothing is busy: `_stop_child` asks a child for 20 s and then kills it. A request that came with
# no time left is one of `swap_wait_s` 0, or an old one that lost its alias between two rounds.
_STOP_WITH_NO_WAIT_LEFT_S = 60.0
# How long `_stop_child` asks a child to go before it kills it; also the stop a KV snapshot
# save leaves room for before one is measured (amendment 2026-11-13, point 4).
_STOP_CHILD_GRACE_S = 20.0
# The waiting request's stop bound (`_swap_clock`), set by `_stop_for_the_swap` for the stop it
# makes, so `drain` can bound the save without a new parameter on `stop_by_hand`'s callers.
_SAVE_BY: contextvars.ContextVar = contextvars.ContextVar("dpc_kv_save_by", default=None)


# Supervisors holding the card, from the decision to start a child until its stop
# has finished: "claimed" or "stopping". Keyed by supervisor, not alias, because a
# retired child still draining has left `_ACTIVE_SUPERVISORS` and holds the card.
# One card: no local child here is given a GPU index, so every child on a GPU is
# on it; one started with `--device none` is not. Check and claim run with no
# await between them, so two concurrent starts cannot both pass.
_CARD_CLAIMS: Dict["LlamaServerSupervisor", str] = {}


ENGINE_STATES = ("running", "starting", "stopped", "draining", "failed")


def engine_state(sup: Any) -> str:
    """One word of ENGINE_STATES for a supervised engine. Also the word a peer is told
    (`engine_state`, DPTP §3.5). Only a Strata supervisor keeps a failure."""
    proc = sup._proc
    if getattr(sup, "failure", None) is not None:
        return "failed"
    if proc is not None and proc.returncode is None:
        if sup._draining:
            return "draining"
        return "running" if sup.props else "starting"
    return "stopped"


def _live_claims() -> List[Tuple["LlamaServerSupervisor", str]]:
    """(supervisor, state) for each claim; a child that exited on its own holds
    nothing any more and is dropped here."""
    out: List[Tuple["LlamaServerSupervisor", str]] = []
    for sup, mark in list(_CARD_CLAIMS.items()):
        proc = sup._proc
        if proc is not None and proc.returncode is not None:
            sup._release_card_claim("exited")
            continue
        if mark == "stopping":
            state = "stopping"
        elif sup._draining:
            state = "draining"
        elif proc is not None and sup.props:
            state = "running"
        else:
            state = "starting"
        out.append((sup, state))
    return out


# The card lease (ADR-052): every other GPU client holds the card through `card_lease`, which
# installs these when it is imported; this module never imports it, so neither imports the other in
# a cycle. Until it is, no lease exists and every reader below sees the supervisors alone.
# `_LEASE_HOLDERS`: (lease, state) of each granted lease. `_LEASE_WAITERS`: (arrival, lease,
# for_a_peer) of each lease waiter in line order, on `_CARD_ARRIVAL`'s clock (L5a). `_LEASE_QUEUE_ROWS`: the waiters as
# `card_queue` rows. `_LEASE_CHAT_LEAVES`: a person's Stop takes a chat's lease waiters out, and
# answers how many. `_live_claims` and every `_CARD_CLAIMS` access stay supervisor-only.
_LEASE_HOLDERS: Callable[[], List[Tuple[Any, str]]] = lambda: []
_LEASE_WAITERS: Callable[[], List[Tuple[int, Any, bool]]] = lambda: []
_LEASE_QUEUE_ROWS: Callable[[], List[Dict[str, Any]]] = lambda: []
_LEASE_CHAT_LEAVES: Callable[[str], int] = lambda _conversation_id: 0
_LEASE_ENGINE_EVENT: Callable[..., None] = lambda *a, **kw: None
_LEASE_NOTE_CHANGED: Callable[[], None] = lambda: None


def _live_holders() -> List[Tuple[Any, str]]:
    """(holder, state) of everything on the card: the supervisors first, then the granted leases.
    With no lease granted it is `_live_claims()`."""
    return _live_claims() + list(_LEASE_HOLDERS())


def _a_lease(holder: Any) -> bool:
    """Whether a holder is a card lease (ADR-052) and not a supervisor. Read by attribute, so this
    module never imports the lease module."""
    return bool(getattr(holder, "IS_CARD_LEASE", False))


def _lease_holding(alias: str) -> Optional[Any]:
    """The granted lease whose holder name is `alias`, or None (always None with no lease)."""
    for holder, _state in _LEASE_HOLDERS():
        if holder.alias == alias:
            return holder
    return None


def _owner_lease_waiting() -> bool:
    """Whether an owner's request waits in the lease line: a peer goes ahead of none (ADR-044 point
    3, rule 7; ADR-052 L5a and L13). Always False with no lease."""
    return any(not for_a_peer for _arrival, _lease, for_a_peer in _LEASE_WAITERS())


def why_a_peer_may_not_swap(holders: List[Tuple[Any, str]]) -> Optional[str]:
    """Why a peer's request may not stop the idle `holders` (holder, state) in its way, or None when
    it may (ADR-044, amendment 2026-11-06, Mike's call). The owner's conditions for a swap and no
    wait: the switch is on, nothing is in the card queue and no owner's request waits in the lease
    line, and no holder is busy by rule 1 (starting, a call in flight, an `accepted_request`, a caller
    in its window) or already stopping, and none served the owner's own request within the last
    `PEER_SWAP_IDLE_S` seconds (`_owner_request_ended_at`; a holder that never served one is idle). One rule for both lines: a peer's supervisor start
    (`_why_a_peer_may_not_swap`) and a peer's lease in the lease line (ADR-052 L13, Mike
    2026-11-24: a peer may have an idle engine swapped out). Claims and awaits nothing, so it is
    asked in the stretch of the mark. Said in a peer's words, to a peer: no agent, chat or caller is
    named."""
    if holders and not swap_policy()[0]:
        return "this node's owner has not turned on swapping local models for an idle holder"
    if _CARD_QUEUE or _owner_lease_waiting():
        return "a request on this node is waiting for the card, and a peer's request does not go ahead of it"
    now = _swap_clock()
    for holder, state in holders:
        if state in ("stopping", "draining") or holder._draining:
            return "it is already stopping"
        if holder._busy_for_the_card(state):
            return "it is busy, and a peer's request does not wait for a busy holder"
        ended = _owner_request_ended_at.get(holder.alias)
        if ended is not None and now - ended < PEER_SWAP_IDLE_S:
            return ("it served this node's owner a moment ago, and a peer's request does not take it away "
                    "so soon")
    return None


def card_holders() -> List[Dict[str, Any]]:
    """Each holder of the card, the supervisors first: alias, engine, state, port and `kind`
    ("inference" for a supervisor); a lease's row adds what ADR-052 L7 names."""
    rows: List[Dict[str, Any]] = []
    for holder, state in _live_holders():
        if getattr(holder, "IS_CARD_LEASE", False):
            rows.append(holder.card_holder_row(state))
        else:
            rows.append({"alias": holder.alias, "engine": holder.ENGINE, "state": state, "port": holder.port,
                         "kind": "inference"})
    return rows


# What stands on an alias, so that its holder is busy between its calls too (ADR-044,
# amendment 2026-11-02, the card queue, rules 1 and 14). Keyed by alias, not supervisor as
# `_CARD_CLAIMS` is: that one records which child is on the card, this one who still needs
# the alias, and a settings save replacing the supervisor changes the first and not the
# second. A hold makes a claim busy; it creates no claim, and a dead child holds nothing.
# Written only on the owner loop (`_now_on_the_owner_loop`).
# `comfyui_job` stands on no alias: it only names a ComfyUI job's lease use (agent, chat) for the card queue.
_CARD_HOLD_KINDS = ("accepted_request", "comfyui_job")
_CARD_HOLDS: Dict[str, List["_CardHold"]] = {}
# Which came first, a request or a place (rule 4); across aliases, so one counter.
_CARD_ARRIVAL = itertools.count(1)


class _CardHold:
    """One stand on one alias at a time: an `accepted_request` (a `comfyui_job` hold stands on no alias:
    it only names a ComfyUI job's lease use for the card queue). `alias` None stands on
    nothing (a peer route or a vendor alias, for now). `live` goes false when the hold ends,
    so a tool thread or a task that outlives it cannot put this hold back on an alias.

    Acceptance fixes the request's one deadline: `swap_wait_s` is read here, once (rule 5).
    `admitted` says it is not new to any place: it has been through the line, or it is a call
    of a caller's open window. `borrow` is a card-borrow under way (rule 9); `descriptions` is what
    this request has had described, and goes with the hold. `taken_out`: a person's Stop took it out
    of the line (rule 12), which a tool's thread cannot raise past the tool's own catch.
    `caller` is a gateway client's name, kept so the last-call record of KV snapshots can say
    the call was a gateway's (amendment 2026-11-13, point 2)."""

    __slots__ = ("kind", "agent_id", "conversation_id", "caller", "alias", "live", "arrival", "accepted_at",
                 "wait_s", "admitted", "borrow", "borrows_used", "descriptions", "taken_out")

    def __init__(self, kind: str, agent_id: Optional[str], conversation_id: Optional[str],
                 caller: Optional[str] = None):
        self.kind = kind
        self.agent_id = agent_id
        self.conversation_id = conversation_id
        self.caller = caller
        self.alias: Optional[str] = None
        self.live = True
        self.arrival = next(_CARD_ARRIVAL)
        self.accepted_at = _swap_clock()
        self.wait_s = swap_policy()[1]
        self.admitted = False
        self.borrow: Optional["_CardBorrow"] = None
        self.borrows_used: int = 0
        self.descriptions: Dict[str, Any] = {}
        self.taken_out = False


class _CardBorrow:
    """A request's description gave up the request's own alias for `alias` (rule 9). The request
    stands on `alias` from the stop of its own until the stop of `alias`, so nobody takes the card
    between the description and the next round; `alias` is None from that second stop on.
    `way_back` is its own place in line for its own alias, taken at the first stop right behind
    the place that acts: what came after the request stands behind it, as rule 4 says of a later
    round. Its clock starts when the next round asks for the alias, a fresh `swap_wait_s` and not
    what is left since acceptance (Mike's call, 2026-11-04): the refusal at its end is the one way
    a borrow can cost a turn. A person's Stop ends it at once."""

    __slots__ = ("alias", "way_back")

    def __init__(self, alias: str, way_back: "_QueuedRequest"):
        self.alias: Optional[str] = alias
        self.way_back = way_back


# The hold of the request this code runs for. It follows the awaits of the task that set
# it, and a mark from a tool thread reaches `ensure_running` the way the peer mark does.
# A `_DaemonToolPool` thread inherits nothing, so it is carried there (`carrying_card_hold`).
_CARD_HOLD: contextvars.ContextVar = contextvars.ContextVar("dpc_card_hold", default=None)
# True inside a load's own task and what it starts: a failed rung's stop of its own child runs
# in a task of its own, and it is not somebody stopping the load.
_IN_ITS_OWN_LOAD: contextvars.ContextVar = contextvars.ContextVar("dpc_in_its_own_load", default=False)


def _now_on_the_owner_loop(fn: Callable[..., None], *args: Any) -> None:
    """Run the synchronous `fn` on the owner loop: here when this is that loop or none is
    bound, else handed over in call order, ahead of whatever this caller sends there next.
    It awaits nothing, so a Kill or a cancel cannot stop a request from letting go."""
    owner = _foreign_owner_loop()
    if owner is None:
        fn(*args)
        return
    try:
        owner.call_soon_threadsafe(fn, *args)
    except RuntimeError:  # the loop closed between the check and the call
        fn(*args)


# How long an engine must have been idle since the owner's last request before a peer's request may
# stop it for the card (Mike's call, 2026-11-24, ADR-052 L13): the owner's next message should not meet a
# cold start because a guest asked 2 s after the owner's turn ended. Said once, read where
# `why_a_peer_may_not_swap` tests it; the gateway's and a peer's own windows (`caller_idle_s`) are other
# rules and do not cover the owner.
PEER_SWAP_IDLE_S = 60.0
# When the owner's last request on an alias ended (`_swap_clock`): a chat turn, an agent turn or a gateway
# call, success or failure. By alias, as `_CARD_HOLDS` is; an alias that never served the owner has no entry
# and counts as idle. Written only on the owner loop, by `_off_the_alias`.
_owner_request_ended_at: Dict[str, float] = {}


def _off_the_alias(hold: _CardHold, alias: Optional[str], why: Optional[str] = None) -> None:
    holds = _CARD_HOLDS.get(alias, [])
    if hold in holds:
        holds.remove(hold)
        if not holds:
            del _CARD_HOLDS[alias]
        # Every hold is an owner's request (a peer's call holds no card: `card_held_for` is the chat,
        # the agent and the gateway only), so its leaving is the end of an owner's request there.
        _owner_request_ended_at[alias] = _swap_clock()
    # The slot queue's hold leaves with it (ADR-044, amendment 2026-11-17, the slot queue, point 4).
    _slot_hold_left(hold, alias, why)


def _hold_stands_down_from_the_borrow(hold: _CardHold) -> None:
    """The stop of the borrowed alias is marked: the request no longer stands there."""
    borrow = hold.borrow
    if borrow is not None and borrow.alias is not None:
        _off_the_alias(hold, borrow.alias)
        borrow.alias = None


def _hold_borrow_ends(hold: _CardHold) -> None:
    """Off the borrowed alias and out of the line, in one synchronous stretch: the request has its
    alias back, moved to another, or ended. A way back nobody takes must not hold up the line."""
    borrow = hold.borrow
    if borrow is None:
        return
    _hold_stands_down_from_the_borrow(hold)
    hold.borrow = None
    borrow.way_back.leaves()


def _hold_takes_the_borrow(hold: _CardHold, alias: str, behind: Optional["_CardPlace"],
                           arrival: Optional[int] = None) -> None:
    """The request stands on `alias`, and its way back right behind the place that acts. That place
    stays first, so `_free_the_card`'s "nothing comes ahead of it" stays true. A card lease has no
    place (`behind` None): the way back takes the lease waiter's `arrival`, in arrival order."""
    place = _CardPlace(hold.alias)
    if behind is not None:
        place.arrival = behind.arrival
        _CARD_QUEUE.insert(_CARD_QUEUE.index(behind) + 1, place)
    else:
        place.arrival = arrival
        _CARD_QUEUE.insert(next((at for at, other in enumerate(_CARD_QUEUE) if other.arrival > arrival),
                                len(_CARD_QUEUE)), place)
    way_back = _QueuedRequest(place, way_back=True)
    way_back.hold = hold
    place.requests.append(way_back)
    hold.borrow = _CardBorrow(alias, way_back)
    hold.borrows_used += 1
    _CARD_HOLDS.setdefault(alias, []).append(hold)


def _hold_moves_to(hold: _CardHold, alias: Optional[str]) -> None:
    """Let go of the old alias and take the new one, in one synchronous stretch."""
    if not hold.live or hold.alias == alias:
        return
    _hold_borrow_ends(hold)
    _off_the_alias(hold, hold.alias, f"moved to {alias or 'no local alias'}")
    hold.alias = alias
    if alias is not None:
        _CARD_HOLDS.setdefault(alias, []).append(hold)


def _hold_ends(hold: _CardHold, how: str = "ended") -> None:
    """`how`: "ended", "failed" or "was stopped", what the slot queue's line says when the slot goes back."""
    if hold.live:
        _slot_hold_left(hold, hold.alias, how)
        if hold.borrow is not None:
            _slot_hold_left(hold, hold.borrow.alias, how)
    _hold_moves_to(hold, None)
    hold.live = False


def _hold_enters(hold: _CardHold, alias: Optional[str], caller: Optional[str]) -> None:
    """The request stands on `alias`. A call of `caller`'s open window there is not new."""
    _hold_moves_to(hold, alias)
    if alias is not None and caller is not None and caller in _callers_in_their_window(alias):
        hold.admitted = True


@contextlib.asynccontextmanager
async def card_held_for(alias: Optional[str], kind: str, *, agent_id: Optional[str] = None,
                        conversation_id: Optional[str] = None, caller: Optional[str] = None):
    """Stand on `alias` for the body: its holder is busy until the body ends, however it
    ends. `agent_id` and `conversation_id`, where there are any, are what the busy refusal
    names. `caller` is a gateway client's name, whose open window makes this call not new."""
    if kind not in _CARD_HOLD_KINDS:
        raise ValueError(f"unknown kind of card hold: {kind!r}")
    hold = _CardHold(kind, agent_id, conversation_id, caller)
    _now_on_the_owner_loop(_hold_enters, hold, alias, caller)
    token = _CARD_HOLD.set(hold)
    how = "ended"
    try:
        yield hold
    except asyncio.CancelledError:
        how = "was stopped"
        raise
    except BaseException:
        how = "failed"
        raise
    finally:
        # Letting go first: `reset` raises when a dying task is closed from another context.
        _now_on_the_owner_loop(_hold_ends, hold, how)
        _CARD_HOLD.reset(token)


def card_hold_follows(alias: Optional[str]) -> None:
    """The request this code runs for now runs on `alias`, or on no local alias: a switch
    between rounds moves its hold. Nothing without a hold."""
    hold = _CARD_HOLD.get()
    if hold is not None:
        _now_on_the_owner_loop(_hold_moves_to, hold, alias)


def current_card_hold() -> Optional[_CardHold]:
    """The hold to hand to a thread that does not inherit this context."""
    return _CARD_HOLD.get()


@contextlib.contextmanager
def carrying_card_hold(hold: Optional[_CardHold]):
    """Make `hold` this thread's for the body; the previous value comes back, so a pool
    worker carries nothing from one call to the next."""
    token = _CARD_HOLD.set(hold)
    try:
        yield
    finally:
        _CARD_HOLD.reset(token)


def _this_request_holds(alias: str) -> bool:
    """Whether the request this code runs for stands on `alias`, its own or the one it borrowed:
    it would wait on itself. A hold that has ended stands on nothing."""
    hold = _CARD_HOLD.get()
    if hold is None:
        return False
    return hold.alias == alias or (hold.borrow is not None and hold.borrow.alias == alias)


def description_key(images: List[Dict[str, Any]], *about: Any) -> str:
    """What one description is the description of: the images' bytes and `about`, its asker and
    what it asked. By content, not by path: an agent re-rendering a file asks about a new picture."""
    digest = hashlib.sha256(repr(about).encode("utf-8"))
    for image in images:
        digest.update(str(image.get("mime_type")).encode("utf-8"))
        digest.update(str(image.get("base64") or image.get("path")).encode("utf-8"))
    return digest.hexdigest()


def turn_description(key: str) -> Any:
    """What this turn already has for `key`, or None. The turn's end drops it with the hold."""
    hold = _CARD_HOLD.get()
    return hold.descriptions.get(key) if hold is not None else None


def keep_turn_description(key: str, outcome: Any, failure: Optional[BaseException] = None) -> None:
    """Keep `outcome` for the rest of this turn, so that it is asked once (rule 9): each ask after
    a card-borrow would be two more swaps. A failure is kept when asking again would only meet the
    card again: a local engine's refusal, or anything that came while a borrow stood, a vendor's
    error too, because by then a retry may be two more swaps. A vendor's passing error with no borrow
    standing is asked again next round, as it always was. With the swap off, or with no hold,
    nothing is kept and every round asks as it always did."""
    hold = _CARD_HOLD.get()
    if hold is None or not swap_policy()[0]:
        return
    if failure is not None and engine_refusal_in(failure) is None and hold.borrow is None:
        return
    if isinstance(engine_refusal_in(failure), TakenOutOfTheCardQueue):
        return  # a person's Stop says nothing about the picture
    hold.descriptions[key] = outcome


# When each caller last had a call served on an alias: alias, then caller, then `_swap_clock`
# time (ADR-044, amendment 2026-11-02, the card queue, rule 6). A peer's and a gateway client's
# run of calls has no end DPC can see, so its `caller_window` is a test of this clock and not a
# `_CardHold`: a hold is entered and left around a body, a window has no body to leave, and a
# timer to end one could only outlive what it stood for. By alias, as `_CARD_HOLDS` is, and on
# the same footing: it makes a claim busy, creates none, and a dead child holds nothing, because
# only a live claim is asked. Written only on the owner loop. Each note and each look drop every
# ended window, so it holds one entry per caller with a call inside the window, never more.
_last_caller_call_at: Dict[str, Dict[str, float]] = {}


def _drop_ended_windows() -> None:
    window, now = _caller_idle_s(), _swap_clock()
    for alias, callers in list(_last_caller_call_at.items()):
        for caller, at in list(callers.items()):
            if now - at >= window:
                del callers[caller]
        if not callers:
            del _last_caller_call_at[alias]


def _caller_call_noted(alias: str, caller: str, at: float) -> None:
    _last_caller_call_at.setdefault(alias, {})[caller] = at
    _drop_ended_windows()


def note_caller_call(alias: str, caller: str) -> None:
    """`caller` has just had a call served on the local alias `alias`: it counts as busy there
    for `caller_idle_s` seconds after this, and a later call inside them renews it."""
    _now_on_the_owner_loop(_caller_call_noted, alias, caller, _swap_clock())


def _callers_in_their_window(alias: str) -> List[str]:
    """Who counts as busy on `alias` for its last call. Asked on the owner loop."""
    _drop_ended_windows()
    return list(_last_caller_call_at.get(alias, ()))


def _wait_reason_of(hold: _CardHold) -> Optional[str]:
    """The `wait_reason` of the turn this hold lies inside, or None (rule 1). A hold of an owner's
    chat or of a gateway client has no agent, and so no turn to ask."""
    if not hold.agent_id:
        return None
    from ..dpc_agent.run_gate import agent_turn_snapshot

    turn = agent_turn_snapshot(hold.agent_id)["turn"]
    if turn is None or turn.get("conversation_id") != hold.conversation_id:
        return None
    return turn.get("wait_reason")


def _who_stands_on(alias: str, but_for: Optional["_CardHold"] = None) -> str:
    """Who holds `alias`, for a refusal to the owner's own request: agent and conversation, where
    set, what that agent's turn is waiting for, and the callers in their window; "" for no one
    named. Never for a peer: these are ids of the owner's agents and chats. No refusal a peer
    meets calls this, because a peer never waits in the card queue (rule 7). `but_for` is the
    card-borrow's request itself."""
    lease = _lease_holding(alias)
    if lease is not None:
        # A card lease (ADR-052 section 2.2 item 6): what its open uses are for, in its own words.
        uses = lease.who_uses()
        if uses == "nothing":
            return ""
        return " It is loading." if uses == "loading" else f" In use by {uses}."
    names = []
    for hold in _CARD_HOLDS.get(alias, []):
        if hold is but_for or not _stands_before_the_line(hold):
            continue
        parts = [f"agent '{hold.agent_id}'"] if hold.agent_id else []
        if hold.conversation_id:
            parts.append(f"conversation '{hold.conversation_id}'")
        reason = _wait_reason_of(hold)
        if reason:
            parts.append(f"wait_reason '{reason}'")
        if parts:
            names.append(", ".join(parts))
    names.extend(f"caller '{caller}'" for caller in _callers_in_their_window(alias))
    return f" In use by {'; '.join(names)}." if names else ""


def runs_on_a_local_engine(provider: Any) -> bool:
    """Whether this provider's alias is a local engine's, so that a hold on it means
    something: a peer route or a vendor has no supervisor and no card to hold."""
    return isinstance(getattr(provider, "supervisor", None), LlamaServerSupervisor)


# --- the card queue (ADR-044, amendment 2026-11-02, rules 3, 4, 5, 7, 12 and 13) -----------------
#
# The line of requests waiting for the card, nothing being forced. One place per alias, oldest
# first; by alias and not by supervisor, so that a settings save replacing one leaves the line as
# it stood (rule 14). A place is taken before the alias's `_start_lock`, because a later request
# on the holder's own alias holding that lock would keep the first place's stop of it waiting.
# Only the first place acts, through its oldest request; the place passes to the next oldest when
# that one leaves, and is gone only when empty. Lives only while `swap_when_idle` is true. Written
# only on the owner loop, where `ensure_running` runs.


class _CardPlace:
    """One alias's place in the line. `arrival` says what came before it, and does not change
    when the request it was taken for leaves."""

    __slots__ = ("alias", "arrival", "requests")

    def __init__(self, alias: str):
        self.alias = alias
        self.arrival = next(_CARD_ARRIVAL)
        self.requests: List["_QueuedRequest"] = []


_CARD_QUEUE: List[_CardPlace] = []


def card_queue() -> List[Dict[str, Any]]:
    """The line for `local_engine_status`, each request in position order (the position is the
    order; there is no position field): its alias, who it runs for where set, `queued_at` and
    `give_up_at`, both wall-clock seconds as `last_swap`'s `at` is. For the owner only: these are
    ids of the owner's agents and chats, as in `_who_stands_on`. The card lease's waiters follow,
    in their own line's order, with their own keys (ADR-052 L7)."""
    now, clock = time.time(), _swap_clock()
    return [
        {
            "alias": place.alias,
            "agent_id": request.hold.agent_id if request.hold is not None else None,
            "conversation_id": request.hold.conversation_id if request.hold is not None else None,
            "queued_at": request.queued_at,
            "give_up_at": None if math.isinf(request.give_up_at) else now + request.give_up_at - clock,
        }
        for place in _CARD_QUEUE
        for request in place.requests
    ] + list(_LEASE_QUEUE_ROWS())


class _QueuedRequest:
    """A request in a place: its one deadline (rule 5), and `out`, the refusal it meets when it
    is taken out of the line (rule 12). A request with a hold on this alias has the deadline it
    was accepted with; any other (a call with no hold, a cloud agent's call on a local alias) is
    accepted here. `came_late` is a request that had no time left when it came: it refuses a busy
    holder at once, and a holder that is not busy asks it for no wait. `queued_at` is the time it
    took its place, read only by `card_queue`; the clock of the wait is `accepted_at`.

    `borrows_from` is this request's own alias, which it may stop: a card-borrow's first swap, on
    the deadline of the hold. `way_back` is the same request's place for its own alias again: no
    deadline until it starts (`starts_the_way_back`), and `card_queue` reports no time till then."""

    __slots__ = ("place", "hold", "accepted_at", "queued_at", "wait_s", "wait_why", "give_up_at", "came_late",
                 "stop_bound", "out", "_turn_mark", "borrows_from", "way_back", "for_a_peer", "for_leases")

    def __init__(self, place: _CardPlace, borrows_from: Optional[str] = None, way_back: bool = False):
        self.place = place
        self.for_a_peer = False
        # Taken with the swap off because only card leases stood in its way (ADR-052 section 2.2
        # item 3): it waits for them and asks an idle one to let go, and stops no supervisor.
        self.for_leases = False
        self.hold: Optional[_CardHold] = _CARD_HOLD.get()
        self.borrows_from = borrows_from
        self.way_back = way_back
        self.queued_at = time.time()
        now = _swap_clock()
        if self.hold is not None and (self.hold.alias == place.alias or borrows_from is not None):
            self.accepted_at, self.wait_s = self.hold.accepted_at, self.hold.wait_s
        else:
            self.accepted_at, self.wait_s = now, swap_policy()[1]
        self.wait_why = "Settings: Wait for a busy holder"
        limit = _CARD_WAIT_LIMIT.get()
        if limit is not None and limit[0] < self.wait_s:
            self.wait_s, self.wait_why = limit
        self.give_up_at = math.inf if way_back else self.accepted_at + self.wait_s
        self.came_late = self.give_up_at <= now
        self.stop_bound = now + _STOP_WITH_NO_WAIT_LEFT_S if self.came_late else self.give_up_at
        self.out: Optional[CardQueueRefusal] = None
        self._turn_mark: Any = None

    def starts_the_way_back(self) -> None:
        """The next round asks for the alias: from here on the way back waits as any request does,
        with `swap_wait_s` as it stands now. 0 is a request with no time left: a busy child refuses
        it at once, and an idle one is swapped out."""
        now = _swap_clock()
        self.accepted_at, self.wait_s = now, swap_policy()[1]
        self.give_up_at = now + self.wait_s
        self.came_late = self.wait_s <= 0
        self.stop_bound = now + _STOP_WITH_NO_WAIT_LEFT_S if self.came_late else self.give_up_at

    def may_stop_its_own_stand_on(self, alias: str) -> bool:
        """Whether this request's own stand on `alias` is no reason to leave `alias` alone: it is
        giving up its alias for a description, or the borrowed one for the alias it gave up."""
        if self.way_back:
            return self.hold is not None and self.hold.borrow is not None and self.hold.borrow.alias == alias
        return self.borrows_from == alias

    def gives_up_its_stand(self) -> None:
        """In the stretch of the mark on the alias this request stands on, which is now let go."""
        if self.way_back:
            _hold_stands_down_from_the_borrow(self.hold)
            # Its own stop has the limit on a stop, whatever is left of its wait: a launcher takes
            # longer to go than a short `swap_wait_s`, and a refusal here would end the turn.
            self.stop_bound = _swap_clock() + _STOP_WITH_NO_WAIT_LEFT_S
            self.came_late = True
        else:
            _hold_takes_the_borrow(self.hold, self.place.alias, self.place)

    def is_first(self) -> bool:
        return bool(_CARD_QUEUE) and _CARD_QUEUE[0] is self.place and self.place.requests[0] is self

    def in_line(self) -> bool:
        return self in self.place.requests

    def check_still_in_line(self) -> None:
        if self.out is not None:
            raise self.out

    def waited(self) -> int:
        return int(round(_swap_clock() - self.accepted_at))

    def how_long_it_waits(self) -> str:
        return f"up to {self.wait_s} s from {'the start of its way back' if self.way_back else 'acceptance'}"

    def wait_limit(self) -> str:
        """What a refusal names as this request's bound: the setting, or what took its place."""
        return f"{self.wait_s:g} s ({self.wait_why})"

    def stop_limit(self) -> str:
        """What a refusal names when `stop_bound` of a `came_late` request ran out: it is not the
        setting, which that request had already used up."""
        return (f"the limit of {_STOP_WITH_NO_WAIT_LEFT_S:.0f} s on waiting for a stop (a request with no time "
                f"left, or on its way back, has it in place of the Wait for a busy holder setting, {self.wait_s} s)")

    def says_it_waits(self) -> None:
        """The turn this request runs in reads `card_queue`, from the first real wait on: a
        start that passes straight through never shows it."""
        if self._turn_mark is None:
            from ..dpc_agent.run_gate import turn_waits_for

            self._turn_mark = turn_waits_for("card_queue")
            self._turn_mark.__enter__()

    def leaves(self) -> None:
        """Out of the line, however it ended, in one synchronous stretch."""
        if self.in_line():
            self.place.requests.remove(self)
            if not self.place.requests and self.place in _CARD_QUEUE:
                _CARD_QUEUE.remove(self.place)
            elif (self.borrows_from is not None and self.hold.borrow is not None
                  and self.hold.borrow.way_back.in_line()):
                # Who joined the description's place came after the request: behind its way back.
                _CARD_QUEUE.remove(self.place)
                _CARD_QUEUE.insert(_CARD_QUEUE.index(self.hold.borrow.way_back.place) + 1, self.place)
        mark, self._turn_mark = self._turn_mark, None
        if mark is not None:
            mark.__exit__(None, None, None)

    def passes(self) -> None:
        """Through the line: from here on it stands on its alias for every place behind."""
        if self.hold is not None and self.hold.alias == self.place.alias:
            self.hold.admitted = True
        if self.hold is not None and self.hold.borrow is not None and self.hold.borrow.way_back is self:
            _hold_borrow_ends(self.hold)
        self.leaves()


def _a_peers_request(alias: str) -> _QueuedRequest:
    """The request a start for a peer swaps with (ADR-044, amendment 2026-11-06): it has a
    `_CardPlace` and is in it, but the place is never put in `_CARD_QUEUE`, so a peer takes no
    place and waits in no line (rule 7). It has no time to wait: it is `came_late` from the
    start, so `_free_the_card` stops a holder that is not busy and refuses one that is. Nothing
    of an owner's hold or deadline is its own."""
    place = _CardPlace(alias)
    request = _QueuedRequest(place)
    request.hold = None
    request.for_a_peer = True
    now = _swap_clock()
    request.accepted_at, request.wait_s = now, 0
    request.give_up_at = now
    request.came_late = True
    request.stop_bound = now + _STOP_WITH_NO_WAIT_LEFT_S
    place.requests.append(request)
    return request


def _stands_before_the_line(hold: _CardHold) -> bool:
    """Whether a hold counts for the place that acts: it was there first, or it has been let
    through. A waiting start waits for what stood there when it queued, no more (rule 4). The line
    is both lines (ADR-052 L5a point 5): the first place and every owner's lease waiter, so a stream
    of turns accepted after a waiting dictation or music job does not keep the holder busy for it. A
    peer's lease waiter makes no holder busy (ADR-044 point 3) and is not counted."""
    if hold.admitted:
        return True
    first = _CARD_QUEUE[0].arrival if _CARD_QUEUE else None
    for arrival, _lease, for_a_peer in _LEASE_WAITERS():
        if not for_a_peer and (first is None or arrival < first):
            first = arrival
    return first is None or hold.arrival < first


def _chat_leaves_the_line(conversation_id: str) -> None:
    taken = 0
    for place in list(_CARD_QUEUE):
        for request in list(place.requests):
            hold = request.hold
            if hold is None or not conversation_id or hold.conversation_id != conversation_id:
                continue
            hold.taken_out = True
            request.out = TakenOutOfTheCardQueue(
                f"'{place.alias}': a person's Stop took this request out of the queue for the card",
                place.alias, "",
            )
            request.leaves()
            taken += 1
    taken += _LEASE_CHAT_LEAVES(conversation_id) if conversation_id else 0
    if taken:
        logger.info("Stop took %d request(s) out of the queue for the card in %s", taken, conversation_id)


def leave_card_queue(conversation_id: str) -> None:
    """A person's Stop in this chat: its requests leave the line, its lease waiters the lease line,
    and each meets `TakenOutOfTheCardQueue`. Beside `_CARD_QUEUE` and not in
    `run_gate.stop_waiting`, which only takes a chat out of the agent's own line (rule 12). `_interrupt_loop` is synchronous, and the
    Telegram `/stop` that reaches it runs on the loop its bridge was started on, so the line is
    changed on the owner loop, which is also why this answers nothing."""
    _now_on_the_owner_loop(_chat_leaves_the_line, conversation_id)
    _now_on_the_owner_loop(_chat_leaves_the_slot_queue, conversation_id)


def take_card_queue_place(alias: str) -> None:
    """Stop engine on `alias`: a person has said it should not run, so its place goes, and its
    requests are refused (rule 12). Only the command does this. A swap stopping a holder that has
    a place of its own, further back in the line, leaves that place where it is."""
    for place in list(_CARD_QUEUE):
        if place.alias != alias:
            continue
        for request in list(place.requests):
            request.out = CardQueueRefusal(
                f"'{alias}' was stopped by hand (Stop engine), and that took its place in the "
                "queue for the card",
                alias, "",
            )
            request.leaves()


@on_the_owner_loop
async def take_request_out_of_card_queue(alias: str, arrival: int) -> Optional[Dict[str, Any]]:
    """Take one waiting `_QueuedRequest` out of `_CARD_QUEUE` by `(alias, hold.arrival)`."""
    for place in list(_CARD_QUEUE):
        if place.alias != alias:
            continue
        for request in list(place.requests):
            hold = request.hold
            if hold is None or hold.arrival != arrival:
                continue
            hold.taken_out = True
            request.out = TakenOutOfTheCardQueue(
                f"'{alias}': the owner took this request out of the queue for the card",
                alias, "", by_owner_in_map=True,
            )
            request.leaves()
            agent_id = getattr(hold, "agent_id", None) or None
            conversation_id = getattr(hold, "conversation_id", None) or None
            who = [f"agent {agent_id}"] if agent_id else []
            if conversation_id:
                who.append(f"chat {conversation_id}")
            _LEASE_ENGINE_EVENT(
                "left_the_line",
                alias,
                display=alias,
                purpose=" in ".join(who) or "a model call",
                why="taken out by owner",
                waited_s=max(0.0, time.time() - request.queued_at),
                agent_id=agent_id,
                conversation_id=conversation_id,
                peer_id=None,
            )
            _LEASE_NOTE_CHANGED()
            return {
                "where": "card_queue",
                "client": alias,
                "arrival": arrival,
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "peer_id": None,
                "for_a_peer": False,
            }
    return None


# --- the slot queue (ADR-044, amendment 2026-11-17) ----------------------------------------------
#
# DPC's wait in front of one local alias's slot: who sends calls into the engine next (point 1). Not
# the card queue, which decides which alias holds the card, and not the run gate. A call first waits
# for its model to be on the card, then for the slot (point 5); the same on llama-server and Strata
# aliases, though only llama-server saves at a switch. Keyed by alias as `_CARD_QUEUE` is, so a
# settings save that replaces a supervisor keeps it; in memory, written only on the owner loop. A
# waiter takes the slot itself when it asks at the card queue's rate, so a grant never lands on a
# waiter that has gone.

# A peer goes in between two calls of a turn at its deadline less this (point 8): the write ceiling
# plus the switch margin, so the save before its call has room.
_PEER_SAVE_ALLOWANCE_S = _kv.KV_SNAPSHOT_WRITE_CEILING_S + _KV_SWITCH_DEADLINE_MARGIN_S
_SLOT_ARRIVAL = itertools.count(1)


class _SlotPlace:
    """One holder or waiter of an alias's slot. `hold` is the live hold it stands for (an agent's
    turn, the owner's chat, a gateway call), given back when the hold leaves the alias; None is a
    one-call grant (a peer's call, a call with no hold), given back when its call ends (point 4).
    `kind` is the last-call record's caller kind: "agent", "owner", "gateway", "peer", or None for a
    call with no hold. `deadline` is a peer's, on `_swap_clock` (point 8)."""

    __slots__ = ("kind", "hold", "peer_id", "alias", "arrival", "joined", "joined_at", "since", "since_at",
                 "calls", "deadline", "out", "ended", "_turn_mark")

    def __init__(self, kind: Optional[str], hold: Optional[_CardHold] = None, peer_id: Optional[str] = None,
                 deadline: Optional[float] = None):
        self.kind = kind
        self.hold = hold
        self.peer_id = peer_id
        self.alias: Optional[str] = None
        self.arrival = 0
        self.joined: Optional[float] = None
        self.joined_at: Optional[float] = None
        self.since: Optional[float] = None
        self.since_at: Optional[float] = None
        self.calls = 0
        self.deadline = deadline
        self.out: Optional[BaseException] = None
        self.ended = False
        self._turn_mark: Any = None


class _SlotLine:
    """One alias's slot: its holder, the one call going in between two of a turn's calls (the
    owner's chat or a due peer, point 6), who waits, and the calls that passed and have not ended."""

    __slots__ = ("holder", "between", "waiting", "unended", "passing_from")

    def __init__(self):
        self.holder: Optional[_SlotPlace] = None
        self.between: Optional[_SlotPlace] = None
        self.waiting: List[_SlotPlace] = []
        self.unended = 0
        self.passing_from: Optional[Tuple[str, float, int]] = None


_SLOT_QUEUE: Dict[str, _SlotLine] = {}


class _SlotCall:
    """One entry point's call: the line it passed into, as which place, when it passed, and whether it
    waited there (behind another conversation, or for a call going in between)."""

    __slots__ = ("line", "alias", "place", "passed_at", "waited")

    def __init__(self):
        self.line: Optional[_SlotLine] = None
        self.alias: Optional[str] = None
        self.place: Optional[_SlotPlace] = None
        self.passed_at: Optional[float] = None
        self.waited = False


# The one-call grant of the call being made, minted by the provider's entry point or at the door for
# a peer, and the entry point's call (point 4). ContextVars for the reason `_PEER_CALL` is one: every
# attempt of the call re-runs `_ensure` and finds its own grant, so a retry never queues behind it.
_SLOT_GRANT: contextvars.ContextVar = contextvars.ContextVar("dpc_slot_grant", default=None)
_SLOT_CALL: contextvars.ContextVar = contextvars.ContextVar("dpc_slot_call", default=None)


def _slot_kind_of(hold: Any) -> str:
    if getattr(hold, "caller", None) is not None:
        return "gateway"
    return "agent" if getattr(hold, "agent_id", None) else _kv.OWNER_CHAT_KIND


def _slot_who(place: Optional[_SlotPlace]) -> str:
    """Who, in the slot queue's lines (point 11)."""
    if place is None:
        return "nobody"
    hold = place.hold
    if place.kind == "agent":
        return _kv_key_words(hold.agent_id, hold.conversation_id)
    if place.kind == _kv.OWNER_CHAT_KIND:
        return f"the owner's chat {getattr(hold, 'conversation_id', None) or '-'}"
    if place.kind == "gateway":
        return f"gateway client {getattr(hold, 'caller', None) or '-'}"
    if place.kind == "peer":
        return f"peer {place.peer_id}"
    return "a call with no hold"


def _hold_stands_for_the_slot(hold: Any, alias: str) -> bool:
    """A live hold standing on `alias`, its own or borrowed, as `_CARD_HOLDS` has it. A stand-in
    that never entered stands on nothing, and its calls are calls with no hold."""
    if hold is None or getattr(hold, "live", False) is not True:
        return False
    borrow = getattr(hold, "borrow", None)
    on = getattr(hold, "alias", None) == alias or (borrow is not None and borrow.alias == alias)
    return on and any(stand is hold for stand in _CARD_HOLDS.get(alias, ()))


def _slot_line(alias: str) -> _SlotLine:
    return _SLOT_QUEUE.setdefault(alias, _SlotLine())


def _slot_is_free(line: _SlotLine) -> bool:
    return line.holder is None and line.between is None and not line.waiting


def _slot_line_drop_if_idle(alias: Optional[str]) -> None:
    line = _SLOT_QUEUE.get(alias) if alias is not None else None
    if line is not None and _slot_is_free(line) and line.unended <= 0:
        del _SLOT_QUEUE[alias]


def _slot_order(line: _SlotLine) -> List[_SlotPlace]:
    """Who goes next, in order (point 6): the owner's own work by arrival, then peers by arrival."""
    return ([place for place in line.waiting if place.kind != "peer"]
            + [place for place in line.waiting if place.kind == "peer"])


def _slot_goes_between(line: _SlotLine, place: _SlotPlace) -> bool:
    """While a turn holds the slot, the owner's chat (in arrival order, point 6), and then a peer at
    its deadline less the save's allowance (point 8), goes in between two of its calls."""
    held = line.holder
    if held is None or held.kind != "agent" or line.between is not None:
        return False
    chats = [waiter for waiter in line.waiting if waiter.kind == _kv.OWNER_CHAT_KIND]
    if chats:
        return chats[0] is place
    now = _swap_clock()
    due = [waiter for waiter in line.waiting if waiter.kind == "peer" and waiter.deadline is not None
           and now >= waiter.deadline - _PEER_SAVE_ALLOWANCE_S]
    return bool(due) and due[0] is place


def _waits_for_the_slot_of(hold: Any, alias: str, holder_hold: Any) -> bool:
    """Point 5: `hold` waits in `alias`'s slot queue behind the turn of `holder_hold`, which holds that
    slot. It does not count against that turn's card-borrow: each would wait for the other."""
    if holder_hold is None:
        return False
    line = _SLOT_QUEUE.get(alias)
    return (line is not None and line.holder is not None and line.holder.hold is holder_hold
            and any(waiter.hold is hold for waiter in line.waiting))


def _slot_takes(line: _SlotLine, place: _SlotPlace, between: bool = False) -> None:
    place.since, place.since_at = _swap_clock(), time.time()
    if between:
        line.between = place
    else:
        place.calls = 0
        line.holder = place


def _slot_stops_marking(place: _SlotPlace) -> None:
    mark, place._turn_mark = place._turn_mark, None
    if mark is not None:
        mark.__exit__(None, None, None)


def _slot_given_back(alias: str, line: _SlotLine, place: _SlotPlace, why: str) -> None:
    if line.holder is not place:
        return
    line.holder = None
    held = _swap_clock() - (place.since if place.since is not None else _swap_clock())
    if line.waiting:
        line.passing_from = (_slot_who(place), held, place.calls)  # said by the hand-over's line
    else:
        line.passing_from = None
        logger.info("slot queue[%s]: the slot is given back by %s (held %.0f s, %d calls): %s",
                    alias, _slot_who(place), held, place.calls, why)


def _slot_hold_left(hold: Any, alias: Optional[str], why: Optional[str]) -> None:
    """`hold` left `alias` (point 4): the slot it held goes back, and its turn in between ends."""
    line = _SLOT_QUEUE.get(alias) if alias is not None else None
    if line is None:
        return
    if line.between is not None and line.between.hold is hold:
        line.between = None
    held = line.holder
    if held is not None and held.hold is hold:
        why = why or f"moved to {getattr(hold, 'alias', None) or 'no local alias'}"
        if held.kind != "agent":
            words = "the call ended"
        elif why.startswith("moved to"):
            words = why
        else:
            words = f"the turn {why}"
        _slot_given_back(alias, line, held, words)
    _slot_line_drop_if_idle(alias)


def _slot_grant_ends(place: _SlotPlace) -> None:
    """A one-call grant goes back, however its call ended (point 4)."""
    place.ended = True
    alias = place.alias
    line = _SLOT_QUEUE.get(alias) if alias is not None else None
    if line is None:
        return
    if any(waiter is place for waiter in line.waiting):
        line.waiting.remove(place)
    if line.between is place:
        line.between = None
    _slot_given_back(alias, line, place, "the call ended")
    _slot_line_drop_if_idle(alias)


def _slot_call_ends(call: _SlotCall, minted: Optional[_SlotPlace]) -> None:
    if call.line is not None:
        call.line.unended = max(0, call.line.unended - 1)
        if _SLOT_QUEUE.get(call.alias) is call.line:
            _slot_line_drop_if_idle(call.alias)
    if minted is not None:
        _slot_grant_ends(minted)


@contextlib.contextmanager
def _one_slot_call():
    """Around a provider's entry point: this call's grant, minted before its first await unless a door
    minted one, given back on the owner loop however the call ends: an answer, an error, a
    cancellation, the retries spent (point 4). The slot stays held through the backoff sleeps."""
    minted = grant_token = None
    if _SLOT_GRANT.get() is None:
        minted = _SlotPlace(None)  # its kind and alias are read at the slot (`_take_the_slot`)
        grant_token = _SLOT_GRANT.set(minted)
    call = _SlotCall()
    call_token = _SLOT_CALL.set(call)
    try:
        yield
    finally:
        _now_on_the_owner_loop(_slot_call_ends, call, minted)
        with contextlib.suppress(ValueError):  # a dying task closed from another context
            _SLOT_CALL.reset(call_token)
        if grant_token is not None:
            with contextlib.suppress(ValueError):
                _SLOT_GRANT.reset(grant_token)


def _a_peers_slot_wait_s() -> float:
    """The smaller of `swap_wait_s` and `[connection] remote_inference_timeout` (point 8): DPTP carries
    no deadline, and the guest gives up at its own timeout, which the host cannot read."""
    wait = float(swap_policy()[1])
    settings = _LOCAL_ENGINE_SETTINGS
    try:
        timeout = float(settings.get_remote_inference_timeout()) if settings is not None else None
    except Exception:
        timeout = None
    return wait if timeout is None else min(wait, timeout)


def _a_gateway_calls_slot_wait(hold: Any) -> Tuple[Optional[float], str]:
    """(seconds from acceptance, what bounds it) of a gateway call's wait for the slot: its card
    deadline (point 9). With the idle swap off there is no card queue and so no card deadline, and
    the bound is the one the call already had at the semaphore, `remote_inference_timeout`; none
    when no settings are bound."""
    if swap_policy()[0]:
        return float(hold.wait_s), "Settings: Wait for a busy holder"
    settings = _LOCAL_ENGINE_SETTINGS
    try:
        timeout = float(settings.get_remote_inference_timeout()) if settings is not None else None
    except Exception:
        timeout = None
    return timeout, "[connection] remote_inference_timeout"


@contextlib.asynccontextmanager
async def in_the_slot_queue(provider: Any, peer_id: Optional[str] = None):
    """A peer's or a gateway call's place in the slot queue, taken at its door before the peer door's
    semaphore (point 8): whoever sits on the semaphore then holds its slot and waits for nothing
    behind it. A peer's place is a one-call grant whose deadline counts from here; a gateway call
    stands by its hold. Nothing for an alias whose supervisor is not a local engine's."""
    sup = getattr(provider, "supervisor", None)
    if not isinstance(sup, LlamaServerSupervisor):
        yield
        return
    place = token = None
    if peer_id is not None:
        place = _SlotPlace("peer", peer_id=peer_id, deadline=_swap_clock() + _a_peers_slot_wait_s())
        token = _SLOT_GRANT.set(place)
    try:
        await sup._take_the_slot()
        yield
    finally:
        if place is not None:
            _now_on_the_owner_loop(_slot_grant_ends, place)
            with contextlib.suppress(ValueError):
                _SLOT_GRANT.reset(token)


def slot_queue() -> Dict[str, Dict[str, Any]]:
    """Each alias's slot for `local_engine_status` (point 9): who holds it and who waits, in order
    (the position is the order; there is no position field), each with its kind and `since`,
    wall-clock seconds as `card_queue`'s `queued_at`. For the owner only, as `card_queue` is."""
    out: Dict[str, Dict[str, Any]] = {}
    for alias, line in _SLOT_QUEUE.items():
        if line.holder is None and not line.waiting:
            continue
        out[alias] = {
            "holder": {"kind": line.holder.kind, "since": line.holder.since_at} if line.holder else None,
            "waiting": [{"kind": place.kind, "since": place.joined_at} for place in _slot_order(line)],
        }
    return out


def _chat_leaves_the_slot_queue(conversation_id: str) -> None:
    """A person's Stop takes this chat's waiting turn out of the slot queue too (point 4)."""
    taken = 0
    for alias, line in list(_SLOT_QUEUE.items()):
        for place in list(line.waiting):
            hold = place.hold
            if hold is None or not conversation_id or getattr(hold, "conversation_id", None) != conversation_id:
                continue
            hold.taken_out = True
            place.out = TakenOutOfTheSlotQueue(
                f"'{alias}': a person's Stop took this request out of the slot queue", alias, "")
            line.waiting.remove(place)
            taken += 1
    if taken:
        logger.info("Stop took %d request(s) out of the slot queue in %s", taken, conversation_id)


def _first_cause_of(error: Optional[BaseException], kinds: Any) -> Optional[Any]:
    """The first of `kinds` behind `error`, or None: read through the provider's
    `RuntimeError(...) from e` wrap and the router's above it, as the peer door reads."""
    seen: set = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, kinds):
            return error
        error = error.__cause__
    return None


def card_queue_refusal_in(error: Optional[BaseException]) -> Optional[CardQueueRefusal]:
    """The queue's refusal behind `error`, or None. Narrower than `engine_refusal_in`: a door that
    answers the line's "never retried" asks here, and the swap off's `CardHeldError` and
    `EngineDrainingError` are not it."""
    return _first_cause_of(error, CardQueueRefusal)


def insufficient_host_resources_in(error: Optional[BaseException]) -> Optional[InsufficientHostResourcesError]:
    """The host pre-start resource threshold refusal behind `error`, or None."""
    return _first_cause_of(error, InsufficientHostResourcesError)


def engine_refusal_in(error: Optional[BaseException]) -> Optional[LlamaServerError]:
    """A local engine's refusal behind `error`, or None: the queue's, the `CardHeldError` of the
    swap off, or `EngineDrainingError`. No model was asked, so its own text says what happened,
    and the wrap's words about a provider that failed are not true of it. Wider than
    `card_queue_refusal_in`, for a reader that only wants those words and not the line's rules."""
    return _first_cause_of(error, (CardHeldError, EngineDrainingError))


async def stop_by_hand(supervisor: "LlamaServerSupervisor", timeout: Optional[float] = None,
                       reopen: bool = True, why: Optional[str] = None, *,
                       save_by: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The Stop engine command's path (`stop_local_engine`) and the idle swap's.

    `why` is the registry's stop word where it is not a person's press (the swap passes `swap`);
    left out, the stop reads `ui_stop`. `save_by` is a `_swap_clock` deadline for the KV
    snapshot save in `drain`; returns `drain`'s save outcome (None: nothing live, or saving off).

    Behind the supervisor's start lock, so a start in progress finishes first rather
    than spawning after the stop; then the existing drain-then-stop. `timeout=None`
    lets a running generation finish. `reopen` makes the alias accept calls again:
    it stays configured, and its next call starts the child again. The registry is
    asked after the drain, not before it: a save that retired the supervisor while
    it drained leaves it closed."""
    extra: Dict[str, Any] = {"why": why} if why else {}
    if save_by is not None:
        extra["save_by"] = save_by
    async with supervisor._start_lock:
        try:
            outcome = await supervisor.drain(timeout=timeout, **extra)
        finally:  # a cancelled drain leaves no alias refusing calls for good
            if reopen and _still_configured(supervisor):
                supervisor.reopen()
    return outcome


async def _stop_holder_for_a_swap(holder: "LlamaServerSupervisor", stop_bound: Optional[float]
                                  ) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """The one stop a swap makes of a supervisor holder, whoever the contender is: another engine's
    start, or a card lease (ADR-052 section 2.2 item 12). The parked count is read before the stop
    (section 2.4), and the contender's stop bound reaches the KV snapshot save in `drain` through
    `_SAVE_BY` (None: the save's own ceiling). The mark goes however a failure ended it, and the
    holder serves again. Returns (parked, live_saved): `live_saved` is the save's outcome or None."""
    try:
        parked = await holder._parked_conversations()
        token = _SAVE_BY.set(stop_bound)
        try:
            live_saved = await stop_by_hand(holder, why="swap")
        finally:
            with contextlib.suppress(ValueError):  # a dying task closed from another context
                _SAVE_BY.reset(token)
    except BaseException:
        holder._end_swap_drain()
        raise
    holder._swap_for = None
    return parked, live_saved if isinstance(live_saved, dict) else None


def _say_swap(holder: Any, to_alias: str, to_engine: str, *, gave_up: bool = False,
              parked: Optional[int] = None, live_saved: Optional[Dict[str, Any]] = None) -> None:
    """Say a swap happened: the INFO line, `last_swap`, one toast. Nothing awaits here, so the card
    is claimed in the stretch that follows. `gave_up`: the request it was for left during the stop,
    which ran to its end, and a stopped Strata's parked conversations are gone all the same, so it
    is said in those words. `parked` is what the engine reported just before its stop: none means
    none went, and not knowing is said as if some did. `live_saved` is the KV snapshot save's
    outcome: None says nothing (nothing live, or saving off); otherwise the live conversation is said
    saved, or lost. A card lease that let go (ADR-052 section 2.2 item 5) parks nothing, and its
    toast says the card was handed over: no engine was stopped."""
    global _LAST_SWAP
    dropped = holder.DROPS_PARKED_ON_STOP and parked != 0
    tail = "; its parked conversations are dropped" if dropped else ""
    live = _live_saved_words(holder.alias, live_saved)
    message = (f"stopped '{holder.alias}' to free the card for '{to_alias}', which stopped waiting"
               f"{live}{tail}" if gave_up else f"swapped '{holder.alias}' out for '{to_alias}'{live}{tail}")
    logger.info("%s", message)
    _LAST_SWAP = {
        "from": holder.alias, "to": to_alias,
        "from_engine": holder.ENGINE, "to_engine": to_engine,
        "at": time.time(), "parked_dropped": dropped,
        "live_saved": dict(live_saved) if live_saved else None,
    }
    title = "Card handed over" if _a_lease(holder) else "Local engine swapped"
    try:
        task = asyncio.get_running_loop().create_task(_toast(title, message, event="notice_toast"))
    except RuntimeError:
        return
    _SWAP_TOASTS.add(task)
    task.add_done_callback(_SWAP_TOASTS.discard)


def swap_out_for_a_lease(holder: "LlamaServerSupervisor", lease: Any,
                         stop_bound: Optional[float],
                         on_unloaded: Optional[Callable[[], None]] = None,
                         but_for: Optional[_CardHold] = None) -> Optional[asyncio.Task]:
    """A card lease swaps an idle supervisor out by the owner-start rule (ADR-052 section 2.2 item
    12; Mike #70 for music: "if the queue is empty and the server just idles, unload it and take the
    card"). The conditions are `_free_the_card`'s: the swap on, the holder idle by rule 1 and not
    already stopping; the lease line has found the lease first in both lines (L5a) in the same
    stretch, before calling this. The busy test and the mark are one
    synchronous stretch. The stop runs as its own task, held in `_SWAP_STOPS`, so the lease's
    deadline or cancel never cuts it in half; the owner's live conversation is saved before it,
    Strata's parked count is read first and said (section 2.4). The lease is granted on its line's
    next round, when the claim is gone. Returns the stop's task, or None when nothing was marked.
    `but_for` is a card-borrow's own request (`lease_borrows_the_card`): its stand is no reason
    for busy, as in `_busy_for_the_card`."""
    if _a_lease(holder) or not swap_policy()[0]:
        return None
    state = next((found for sup, found in _live_claims() if sup is holder), None)
    if state != "running" or holder._draining:  # starting is busy by rule 1; stopping is waited for
        return None
    if holder._busy_for_the_card(state, but_for=but_for):
        return None
    holder._begin_swap_drain(lease)  # no await since the busy test above
    logger.info("%s[%s]: idle; stopping it to free the card for %s ('%s')",
                holder.ENGINE, holder.alias, getattr(lease, "display", lease.alias), lease.alias)
    # A fresh context: the stop is the holder's, not the request the lease waits for.
    task = asyncio.get_running_loop().create_task(
        _stop_for_a_lease(holder, lease, stop_bound, on_unloaded=on_unloaded),
        context=contextvars.Context(),
    )
    _SWAP_STOPS.add(task)
    task.add_done_callback(_SWAP_STOPS.discard)
    task.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
    return task


async def _stop_for_a_lease(holder: "LlamaServerSupervisor", lease: Any, stop_bound: Optional[float],
                            on_unloaded: Optional[Callable[[], None]] = None) -> None:
    parked, live_saved = await _stop_holder_for_a_swap(holder, stop_bound)
    if on_unloaded is not None:
        on_unloaded()
    _say_swap(holder, lease.alias, lease.ENGINE, gave_up=lease.state == "free", parked=parked,
              live_saved=live_saved)


def _why_no_card_borrow_of(holder: Any, others: Callable[[], List[str]]) -> Optional[str]:
    """`_why_no_card_borrow` for whoever would take the card from `holder`, a vision alias or
    a card lease: None when the request in `_CARD_HOLD` may give `holder`, its own alias, up for a
    description; else the end of the refusal's "why", empty for a call that was never a candidate.
    `others` names who else is on the card, asked only when it comes to that."""
    hold = _CARD_HOLD.get()
    if not _CARD_BORROW.get() or hold is None:
        return ""
    if hold.borrow is not None:
        return ", and it has already given up its own alias for a description"
    if hold.alias != holder.alias or holder._draining:
        return ""
    if hold.borrows_used >= MAX_CARD_BORROWS_PER_TURN:
        return (
            f", and this turn has reached the limit of {MAX_CARD_BORROWS_PER_TURN} card borrow(s) "
            "(batch multiple items in one call)"
        )
    on_the_card = others()
    if on_the_card:
        return f", and '{on_the_card[0]}' is on the card too"
    if _CARD_QUEUE:
        return ", and a request in the queue for the card is waiting for it"
    if hold.accepted_at + hold.wait_s <= _swap_clock():
        return f", and this request's time for the card has run out ({hold.wait_s} s from its acceptance)"
    return None


def why_a_lease_may_not_borrow(holder: Any, others: List[str], waiter_ahead: bool) -> Optional[str]:
    """Rule 9's second sentence for a card lease (ADR-052) asked inside `a_card_borrow()`: Music
    Flamingo's description on audio.cpp takes the card from the request's own alias under the same
    per-turn limit and deadline (`_why_no_card_borrow_of`). `others`: who
    else holds the card; `waiter_ahead`: an earlier waiter in the lease line, which waits for this
    very hold as a place in the card queue does. With the swap off no engine is stopped for a lease
    (section 2.2 item 12), and the refusal says so."""
    why = _why_no_card_borrow_of(holder, lambda: others)
    if why is None and waiter_ahead:
        why = ", and a request in the queue for the card is waiting for it"
    if why is None and not swap_policy()[0]:
        why = (", and swapping is off (tick 'Swap local models when the card holder is idle' in Providers > "
               "Local engines)")
    return why


def card_borrow_bound() -> float:
    """The `_swap_clock` time a card-borrow of the request in `_CARD_HOLD` waits until, as a
    describer's `_QueuedRequest(borrows_from=...)` has it: its one deadline, `swap_wait_s` from its
    acceptance, or less under `waiting_for_the_card_at_most`. A request with no time left has the
    limit on a stop from now (`_STOP_WITH_NO_WAIT_LEFT_S`), as a `came_late` request does."""
    hold = _CARD_HOLD.get()
    now = _swap_clock()
    if hold is None:
        return now
    wait_s = hold.wait_s
    limit = _CARD_WAIT_LIMIT.get()
    if limit is not None and limit[0] < wait_s:
        wait_s = limit[0]
    give_up_at = hold.accepted_at + wait_s
    return give_up_at if give_up_at > now else now + _STOP_WITH_NO_WAIT_LEFT_S


def lease_borrows_the_card(holder: "LlamaServerSupervisor", lease: Any, arrival: int, stop_bound: float,
                           on_unloaded: Optional[Callable[[], None]] = None) -> Optional[asyncio.Task]:
    """Rule 9's second sentence for a card lease (`why_a_lease_may_not_borrow` said it may): the
    request in `_CARD_HOLD` gives up its own alias `holder` for `lease`'s description. `holder` is
    marked and stopped as `swap_out_for_a_lease` stops an idle one, busy for nobody but this
    request, and in the same stretch the request takes the borrow (`_hold_takes_the_borrow`): it
    stands on `lease.alias`, counted against the turn's limit, and its way back is a place for its
    own alias at `arrival`, the lease waiter's, so whatever came after waits behind it. Its next
    round asks for its alias from that place and asks the lease to let go (`_take_the_way_back`).
    None when nothing was marked: the holder is starting, stopping or busy for someone else, and the
    waiter asks again on its next round."""
    hold = _CARD_HOLD.get()
    if hold is None or not hold.live:
        return None
    task = swap_out_for_a_lease(holder, lease, stop_bound, on_unloaded=on_unloaded, but_for=hold)
    if task is not None:
        _hold_takes_the_borrow(hold, lease.alias, None, arrival=arrival)
    return task


def _positive_int(name: str, value: Any) -> int:
    """A count the child would otherwise reject after a 30 GB load attempt.

    A bool is an int in Python and `str(True)` is not a number; a float or a
    string that is not a whole number would reach the binary as an argument
    error. Refuse them here, where the alias is named."""
    if isinstance(value, bool):
        raise LlamaServerError(f"{name} must be a positive whole number, got {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise LlamaServerError(f"{name} must be a positive whole number, got {value!r}") from None
    if n != value and str(n) != str(value).strip():
        raise LlamaServerError(f"{name} must be a positive whole number, got {value!r}")
    if n < 1:
        raise LlamaServerError(f"{name} must be a positive whole number, got {value!r}")
    return n


def _flash_attn_value(value: Any) -> Optional[str]:
    """`on`, `off`, or nothing at all, out of a field that used to be a bool.

    The binary takes `--flash-attn on|off|auto` and refuses it bare:

        error while handling argument "--flash-attn": unknown value ...

    `build_command` emitted it bare until 2026-08-22, so any alias that turned
    the switch on could not start — the child died on argv, before a backend
    was even loaded. Nothing short of handing the line to the binary shows it
    (Fable 5, 2026-08-22 unpushed-dev-batch review 1a).

    `False` means `off` and `None` means silence, which is why DEFAULTS holds
    None here rather than the False it held until 2026-08-22. With False as the
    default the two were indistinguishable: an alias nobody had touched and an
    alias whose owner had chosen "off" in the form arrived here as the same
    value, and mapping it either way was wrong for one of them. None is the
    absence, so False can now be the choice it was always displayed as.
    """
    if value is None:
        return None
    if value is True or value is False:
        return "on" if value else "off"
    text = str(value).strip().lower()
    if text in ("on", "off"):
        return text
    if text != "auto":
        logger.warning(
            "llama-server: flash_attn=%r is not on/off/auto; leaving the "
            "binary at its own default", value,
        )
    return None


_QUANTISED_KV_TYPES = frozenset({"q8_0", "q4_0", "q4_1", "iq4_nl", "q5_0", "q5_1"})


def _flash_attn_effective(value: Any, type_v: Any) -> str:
    """What the child will do, which silence here does not say.

    `auto` is the binary's default, and on a quantised V cache the pin
    resolves it to on and refuses to start when it is off
    (`src/llama-context.cpp:3698-3707`, b10809). So the one configuration
    production runs — no flag, `-ctv q4_0` — is the one a reader of the start
    line could not resolve without opening llama.cpp; the child's own log
    never names flash_attn at any verbosity.
    """
    explicit = _flash_attn_value(value)
    quantised_v = str(type_v or "").strip().lower() in _QUANTISED_KV_TYPES
    if explicit == "on":
        return "on"
    if explicit == "off":
        return "off (refused at start by the quantised V cache)" if quantised_v else "off"
    if quantised_v:
        return "on (auto, forced by the quantised V cache)"
    return "auto (build default)"


def _fmt_knob(value: Any) -> str:
    """How a knob reads in the start line: silence and an explicit 0 differ.

    `x or "build default"` prints "build default" for 0, and 0 is a choice for
    every knob here — no checkpoints, no cache reuse. Only None is silence.
    """
    return "build default" if value is None else str(value)


def window_outgrows_pool(window: Any, n_ctx: int) -> bool:
    """Whether one conversation is allowed to outgrow the pool every slot shares.

    `n_ctx` is one pool for all slots (the engine reports `kv_unified = true`);
    `context_window`, when an alias sets it, is what a single conversation may
    occupy. Nothing derives it from `n_ctx`, so they can disagree — and only this
    direction is silent, because the other merely wastes cells nobody fills.
    """
    return bool(window) and window > n_ctx


def _reraise_a_swallowed_cancel() -> None:
    """Raise the cancellation an awaited call returned through.

    httpcore runs each socket step under `anyio.fail_after`. A task.cancel()
    landing as that timeout fires is taken by anyio's `CancelScope.__exit__`
    for its own (`is_anyio_cancellation` reads the `__context__` chain) and
    swallowed; `uncancel()` drops only the scope's count. The request ends in
    ConnectTimeout and `cancelling()` stays above zero, so it is raised here."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# The KV-cache ladder for AUTO: the first rung that fits the card wins. f16 is
# deliberately NOT a rung — on 2026-08-19 an f16 load at 262 144 "succeeded"
# because WDDM does not refuse allocations, it spills them to shared memory:
# 5.2 GiB paged out, prefill collapsed from 784 to 47-51 tok/s, and the memo
# recorded the poisoned rung. f16 remains available as an explicit alias
# choice, where the supervisor warns from the arithmetic and loads anyway.
KV_LADDER = ("q8_0", "q4_0")

# Admission arithmetic, not the child's OOM verdict: bytes per KV element by
# cache type (q8_0 = 34/32 per block, q4_0 = 18/32, f16 = 2).
_KV_BYTES_PER_ELEM = {"f16": 2.0, "bf16": 2.0, "q8_0": 34 / 32, "q4_0": 18 / 32}

# Everything a loaded context costs beyond weights and attention-KV: compute
# buffers, MTP draft contexts, the hybrid blocks' recurrent state, CUDA
# context. Measured on qwen3.8-27B @ 262 144 on b10472 (ADR-040 table):
# 748 + 1360 + 1024 + 324 + 1136 = 4592, rounded up.
_DEFAULT_OVERHEAD_MIB = 4608

# The card is shared with the desktop; a load that consumes it all is the
# paging regime measured 2026-08-17 ("card busy computing nothing, window
# full"). The reserve keeps that from being re-created by arithmetic.
# One reserve per engine (ADR-052 L11; Mike's decision of 2026-11-23): llama-server, which has no
# engine reserve flag, uses this; Strata uses the alias's `vram_reserve_mib` (alias, then base
# config) and this only as the fallback (`vram_reserve`). The two are never summed.
_DESKTOP_RESERVE_MIB = 2048

_OOM_MARKERS = ("out of memory", "failed to allocate", "cuda error")


def _device_probe(cmd: List[str], **kwargs: Any) -> "subprocess.CompletedProcess":
    """`subprocess.run(cmd, capture_output=True, **kwargs)`, registered as a
    `device_probe` (ADR-046 point 5); refused during the backend's stop unless
    `while_stopping` is passed (point 7)."""
    from ..dpc_agent.tools.process import run_probe

    return run_probe(cmd, launcher="device_probe", **kwargs)


def _free_vram_mib(while_stopping: bool = False) -> Optional[int]:
    """Free VRAM of the first NVIDIA GPU in MiB, or None when there is no
    signal. The same nvidia-smi the device-context collector already uses.

    `while_stopping` lets the query run during the backend's stop; only
    Strata's VRAM release check passes it, the stop's own reading of the card
    (ADR-046 point 7). Any other caller is refused then (`ProcessRegistryClosed`)."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = _device_probe(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            text=True, timeout=10, while_stopping=while_stopping,
        )
        return int(out.stdout.strip().splitlines()[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _total_vram_mib() -> Optional[int]:
    """Physical VRAM of the first NVIDIA GPU in MiB, or None without a signal.

    Admission is budgeted against physical memory, not free memory: free
    moves with the desktop and says nothing about what a load will do to it,
    and the desktop's share is what the reserve constant is for."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = _device_probe(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=10,
        )
        return int(out.stdout.strip().splitlines()[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


_GGUF_VALUE_SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}


_GGUF_INT_FORMATS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 10: "<Q", 11: "<q"}
_gguf_int_cache: Dict[Tuple[str, int, int, Tuple[str, ...]], Dict[str, int]] = {}


def gguf_integer_keys(path: str, keys: Iterable[str]) -> Dict[str, int]:
    """The integer metadata `keys` a GGUF header holds, by key; a key it lacks is absent.

    Header only, no tensor is read. An unreadable file answers `{}`. Cached per
    path, mtime, size and key set, because a provider asks on every image."""
    wanted = tuple(sorted(set(keys)))
    try:
        info = os.stat(path)
    except OSError:
        return {}
    cache_key = (path, info.st_mtime_ns, info.st_size, wanted)
    if cache_key in _gguf_int_cache:
        return _gguf_int_cache[cache_key]
    found: Dict[str, int] = {}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF" or struct.unpack("<I", f.read(4))[0] < 2:
                return {}
            _, n_kv = struct.unpack("<QQ", f.read(16))

            def read_str():
                n = struct.unpack("<Q", f.read(8))[0]
                return f.read(n).decode("utf-8", errors="replace")

            for _ in range(n_kv):
                key = read_str()
                t = struct.unpack("<I", f.read(4))[0]
                if t in _GGUF_INT_FORMATS:
                    fmt = _GGUF_INT_FORMATS[t]
                    value = struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
                    if key in wanted:
                        found[key] = value
                elif t == 8:
                    read_str()
                elif t == 9:
                    et = struct.unpack("<I", f.read(4))[0]
                    cnt = struct.unpack("<Q", f.read(8))[0]
                    if et == 8:
                        for _ in range(cnt):
                            read_str()
                    elif et in _GGUF_VALUE_SIZES:
                        f.seek(_GGUF_VALUE_SIZES[et] * cnt, 1)
                    else:
                        break
                elif t in _GGUF_VALUE_SIZES:
                    f.seek(_GGUF_VALUE_SIZES[t], 1)
                else:
                    break
                if len(found) == len(wanted):
                    break
    except Exception as e:
        logger.warning("GGUF header unreadable in %s: %s", path, e)
        return {}
    _gguf_int_cache[cache_key] = found
    return found


_GGUF_KEYS_WALKED_AT_MOST = 4096
_GGUF_STRING_STEPS_AT_MOST = 200_000
_GGUF_STRING_BYTES_AT_MOST = 1 << 16


def gguf_string_key(path: str, key: str) -> Optional[str]:
    """The string metadata `key` a GGUF header holds, or None.

    Header only, with bounded reads: at most `_GGUF_KEYS_WALKED_AT_MOST` keys are
    walked, a string array is stepped over by length without being read (at most
    `_GGUF_STRING_STEPS_AT_MOST` strings in all), and the wanted value is read only
    up to `_GGUF_STRING_BYTES_AT_MOST` bytes. A file that is not GGUF, is older than
    version 2, is cut short, or lacks the key answers None; nothing is raised.
    """
    try:
        size = os.stat(path).st_size
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF" or struct.unpack("<I", f.read(4))[0] < 2:
                return None
            _, n_kv = struct.unpack("<QQ", f.read(16))
            steps = 0

            def read_len():
                return struct.unpack("<Q", f.read(8))[0]

            def skip(n):
                if n < 0 or f.tell() + n > size:
                    raise EOFError("a length runs past the end of the file")
                f.seek(n, 1)

            for _ in range(min(n_kv, _GGUF_KEYS_WALKED_AT_MOST)):
                n = read_len()
                if n > _GGUF_STRING_BYTES_AT_MOST:
                    return None
                found = f.read(n).decode("utf-8", errors="replace") == key
                t = struct.unpack("<I", f.read(4))[0]
                if t == 8:
                    n = read_len()
                    if found:
                        if n > _GGUF_STRING_BYTES_AT_MOST:
                            return None
                        data = f.read(n)
                        return data.decode("utf-8", errors="replace") if len(data) == n else None
                    skip(n)
                elif found:
                    return None  # the key is there but is not a string
                elif t == 9:
                    et = struct.unpack("<I", f.read(4))[0]
                    cnt = read_len()
                    if et == 8:
                        steps += cnt
                        if steps > _GGUF_STRING_STEPS_AT_MOST:
                            return None
                        for _ in range(cnt):
                            skip(read_len())
                    elif et in _GGUF_VALUE_SIZES:
                        skip(_GGUF_VALUE_SIZES[et] * cnt)
                    else:
                        return None
                elif t in _GGUF_VALUE_SIZES:
                    skip(_GGUF_VALUE_SIZES[t])
                else:
                    return None
    except Exception as e:
        logger.debug("GGUF string key %s unreadable in %s: %s", key, path, e)
    return None


_SHARD_NAME = re.compile(r"^(?P<stem>.+)-(?P<index>\d{5})-of-(?P<count>\d{5})\.gguf$", re.IGNORECASE)


def model_files_in(folder: Path) -> List[Dict[str, Any]]:
    """The GGUF files of a model files folder, as the `list_model_files` rows.

    Walks `.gguf` files directly in `folder` and in its subfolders, one level and
    no deeper, skipping the subfolder `strata`. A split model (`...-00001-of-0000N.gguf`)
    is one row for its first part, with the summed size of the parts found beside it
    and `shard_count` N; the other parts are not rows. `architecture` is the header's
    `general.architecture` (None when the header cannot be read) and `is_mmproj` is
    `architecture == "clip"`, never the file name. A folder that is missing or
    unreadable gives an empty list; nothing is created.
    """
    rows: List[Dict[str, Any]] = []

    def scan(directory: Path, label: str) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError as e:
            logger.warning("model files folder %s cannot be listed: %s", directory, e)
            return
        sizes: Dict[str, int] = {}
        for entry in entries:
            try:
                if entry.name.lower().endswith(".gguf") and entry.is_file():
                    sizes[entry.name] = entry.stat().st_size
            except OSError:
                continue
        for name, size in sizes.items():
            shard = _SHARD_NAME.match(name)
            count = 1
            if shard:
                count = int(shard.group("count"))
                if int(shard.group("index")) != 1:
                    continue  # a later part of a split model: counted in its first part
                size = 0
                for other, other_size in sizes.items():
                    m = _SHARD_NAME.match(other)
                    if m and m.group("stem") == shard.group("stem") and int(m.group("count")) == count:
                        size += other_size
            path = Path(os.path.abspath(Path(directory) / name))
            architecture = gguf_string_key(str(path), "general.architecture")
            rows.append({
                "path": str(path),
                "folder": label,
                "size_bytes": size,
                "architecture": architecture,
                "is_mmproj": architecture == "clip",
                "shard_count": count,
            })

    root = Path(folder)
    scan(root, "")
    try:
        subfolders = sorted(e.name for e in os.scandir(root) if e.name != "strata" and e.is_dir())
    except OSError:
        subfolders = []
    for name in subfolders:
        scan(root / name, name)
    rows.sort(key=lambda r: (r["folder"].casefold(), r["folder"], Path(r["path"]).name.casefold(), r["path"]))
    return rows


def run_configs_in(folder: Path) -> List[str]:
    """Absolute paths of `strata-*.json` in `<folder>/strata/run-configs/`; empty when it is absent."""
    directory = Path(folder) / "strata" / "run-configs"
    try:
        names = sorted(e.name for e in os.scandir(directory)
                       if e.name.startswith("strata-") and e.name.endswith(".json") and e.is_file())
    except OSError:
        return []
    return [str(Path(os.path.abspath(directory / n))) for n in names]


_MAX_GGUF_STR_BYTES = 16 * 1024 * 1024


def gguf_chat_template(path: str) -> Optional[str]:
    """Return `tokenizer.chat_template` from GGUF file `path`, or None if absent.

    Raises OSError when `path` cannot be opened/read and ValueError when `path` is not a
    supported GGUF >= 2 file or its header is truncated/malformed.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("empty GGUF path")

    with open(path, "rb") as f:
        def read_exact(n_bytes: int) -> bytes:
            data = f.read(n_bytes)
            if len(data) != n_bytes:
                raise ValueError("truncated GGUF header")
            return data

        def read_str() -> str:
            n = struct.unpack("<Q", read_exact(8))[0]
            if n > _MAX_GGUF_STR_BYTES:
                raise ValueError(f"GGUF string length {n} exceeds limit")
            return read_exact(n).decode("utf-8", errors="replace")

        if read_exact(4) != b"GGUF":
            raise ValueError("not a GGUF file (bad magic)")
        version = struct.unpack("<I", read_exact(4))[0]
        if version < 2:
            raise ValueError(f"unsupported GGUF version {version}")
        _, n_kv = struct.unpack("<QQ", read_exact(16))

        for _ in range(n_kv):
            key = read_str()
            t = struct.unpack("<I", read_exact(4))[0]
            if t == 8:
                value = read_str()
                if key == "tokenizer.chat_template":
                    return value or None
            elif t == 9:
                et = struct.unpack("<I", read_exact(4))[0]
                cnt = struct.unpack("<Q", read_exact(8))[0]
                if et == 8:
                    for _ in range(cnt):
                        read_str()
                elif et in _GGUF_VALUE_SIZES:
                    f.seek(_GGUF_VALUE_SIZES[et] * cnt, 1)
                else:
                    raise ValueError(f"unknown GGUF array element type {et}")
            elif t in _GGUF_VALUE_SIZES:
                f.seek(_GGUF_VALUE_SIZES[t], 1)
            else:
                raise ValueError(f"unknown GGUF value type {t}")
    return None


def gguf_effort_dictionary(path: str) -> Optional[Tuple[Tuple[str, ...], Optional[str]]]:
    """(words the chat template accepts, the word it defaults to), or None.

    The template is the authority on effort words and it ships inside the model:
    `tokenizer.chat_template` holds the same jinja the server reports at /props,
    so the dictionary can be read without starting a child. A template that
    guards the value names its own vocabulary in the guard.
    """
    try:
        template = gguf_chat_template(path)
    except Exception as e:
        logger.warning("effort dictionary unreadable in %s: %s", path, e)
        return None
    if not template:
        logger.warning("no chat template in %s — effort words fall back to the table", path)
        return None
    words = effort_dictionary_of(template)
    if words is None:
        logger.warning(
            "the chat template in %s does not guard reasoning_effort — "
            "effort words fall back to the table", path,
        )
    return words


_EFFORT_GUARD = re.compile(r"reasoning_effort\s+not\s+in\s*\(([^)]*)\)")
# The default a template applies to a call with no word, in either spelling a
# template uses: `reasoning_effort | default('xhigh')` (qwen3.8-flash-next) or
# `... reasoning_effort if reasoning_effort is not none else 'high'` (qwen4-35b).
_EFFORT_DEFAULT = re.compile(
    r"""reasoning_effort\s*\|\s*default\(\s*['"]([^'"]+)['"]"""
    r"""|reasoning_effort\s+if\s+reasoning_effort\s+is\s+not\s+none\s+else\s+['"]([^'"]+)['"]"""
)


def effort_dictionary_of(template: str) -> Optional[Tuple[Tuple[str, ...], Optional[str]]]:
    """The guard's own tuple and the default beside it, or None when unguarded."""
    guard = _EFFORT_GUARD.search(template)
    if not guard:
        return None
    words = tuple(w.strip().strip("'\"") for w in guard.group(1).split(",") if w.strip())
    if not words:
        return None
    default = _EFFORT_DEFAULT.search(template)
    return words, ((default.group(1) or default.group(2)) if default else None)


def _gguf_attention_kv_dims(path: str) -> Optional[Tuple[int, int]]:
    """(attention layer count, kv width per layer) from a GGUF's tensor directory.

    The attn_k weight of every attention block is 2-D (n_embd, n_kv_heads x
    head_dim); the second dim is what the KV cache stores per token per layer.
    Hybrid blocks (Gated DeltaNet here) carry no attn_k and contribute no
    attention KV — their state is fixed size and counted in the overhead
    constant. Returns None when the file cannot be read or has no attention.
    """
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return None
            version = struct.unpack("<I", f.read(4))[0]
            if version < 2:
                return None
            n_tensors, n_kv = struct.unpack("<QQ", f.read(16))

            def read_str():
                n = struct.unpack("<Q", f.read(8))[0]
                return f.read(n).decode("utf-8", errors="replace")

            def skip_value(t):
                if t == 8:
                    read_str()
                elif t == 9:
                    et = struct.unpack("<I", f.read(4))[0]
                    cnt = struct.unpack("<Q", f.read(8))[0]
                    if et == 8:
                        for _ in range(cnt):
                            read_str()
                    elif et in _GGUF_VALUE_SIZES:
                        f.seek(_GGUF_VALUE_SIZES[et] * cnt, 1)
                    else:
                        raise ValueError(f"unknown gguf array type {et}")
                elif t in _GGUF_VALUE_SIZES:
                    f.seek(_GGUF_VALUE_SIZES[t], 1)
                else:
                    raise ValueError(f"unknown gguf value type {t}")

            for _ in range(n_kv):
                read_str()
                skip_value(struct.unpack("<I", f.read(4))[0])

            pat = re.compile(r"^blk\.(\d+)\.attn_k\.weight$")
            nextn_pat = re.compile(r"^blk\.(\d+)\.nextn\.")
            layers = set()
            draft_layers = set()
            kv_width = 0
            for _ in range(n_tensors):
                name = read_str()
                n_dims = struct.unpack("<I", f.read(4))[0]
                dims = struct.unpack(f"<{n_dims}Q", f.read(8 * n_dims))
                f.read(4 + 8)  # type + offset
                m = pat.match(name)
                if m and n_dims == 2:
                    layers.add(int(m.group(1)))
                    kv_width = dims[1]
                nm = nextn_pat.match(name)
                if nm:
                    draft_layers.add(int(nm.group(1)))
            # A block carrying nextn tensors is the MTP draft layer: the loader
            # marks its attn_* unused (blk.64 on the production model) and
            # allocates no KV for it. Counting it was exactly the +6 % the
            # first formula run carried against the loader's own 8704 MiB.
            layers -= draft_layers
            if not layers:
                return None
            return len(layers), kv_width
    except (OSError, ValueError, struct.error):
        return None


def _kv_cache_mib(n_attn_layers: int, kv_width: int, n_ctx: int, cache_type: str) -> int:
    """Attention-KV bytes for one rung: 2 (K and V) x layers x width x ctx x
    bytes-per-element. Predicts exactly the loader's 8704 MiB for q8_0 @
    262 144 on the production model (16 attention layers — the MTP draft
    block is excluded; counting it was the first version's +6 % bias, in the
    safe direction but unexplained until the load log named blk.64 unused)."""
    per_elem = _KV_BYTES_PER_ELEM.get(cache_type)
    if not per_elem:
        return 0
    return int(2 * n_attn_layers * kv_width * per_elem * n_ctx / (1024 * 1024))


def _looks_like_oom(log_lines: List[str]) -> bool:
    joined = "\n".join(log_lines or []).lower()
    return any(marker in joined for marker in _OOM_MARKERS)


# The four lines the engine writes when a parked prefix cannot be laid back
# into the pool. Taken from this machine's own child logs rather than from a
# quote: 2 blocks in the current alias file, 6 in the pre-rename one.
# Matched on bytes, because the position they are remembered by is a byte
# offset into the log: decoding first would drift the two apart on any
# non-ASCII line the child ever writes.
_RESTORE_CELLS_RE = re.compile(rb"state_read_meta: failed to find (\d+) available cells in kv cache")
_RESTORE_SIZE_RE = re.compile(rb"load: failed to restore state with size (\d+)")
_RESTORE_SLOT_RE = re.compile(rb"prompt_load: id\s+(\d+) \| task \S+ \| failed to load prompt from cache")

# How far past the anchor line the companions are looked for. The four arrive
# within two milliseconds of each other; the window only has to survive another
# slot interleaving a line between them.
_RESTORE_BLOCK_BYTES = 4000


def format_restore_refusal(refusal: Dict[str, Any], n_ctx: int) -> str:
    """The sentence the engine does not write: the arithmetic behind a refusal.

    A restore that wanted W cells out of a P-cell pool failed because fewer
    than W were free, so at least P-W were held by other work. When W exceeds
    the pool the parked state could never have fitted it at all.
    """
    wanted = refusal["cells"]
    where = f"slot {refusal['slot']}" if refusal.get("slot") is not None else "an unnamed slot"
    size = f"{refusal['bytes'] / (1024 * 1024):.0f} MiB" if refusal.get("bytes") else "unknown size"
    if wanted >= n_ctx:
        arithmetic = (
            f"the parked state alone wants {wanted} of the {n_ctx}-cell pool, "
            "so it cannot fit whatever else is running"
        )
    else:
        arithmetic = (
            f"{wanted} cells wanted against a {n_ctx}-cell pool, so at least "
            f"{n_ctx - wanted} were held by other conversations"
        )
    return (
        f"host-cache restore refused on {where} ({size} parked): {arithmetic}. "
        "The turn re-reads that prefix from zero; the usage line's reuse% is what it cost."
    )


# `mean len` is tokens emitted per target forward pass, not draft length: it
# equals acceptance × n_max + 1, which reproduces every line in this box's log
# to two decimals. That identity is also the only place a finished child says
# which n_max it ran with — neither the command line nor the log records it.
_DRAFT_RE = re.compile(
    r"draft acceptance = ([\d.]+) \(\s*(\d+) accepted /\s*(\d+) generated\), "
    r"mean len =\s*([\d.]+)"
)


def _parse_draft(tail: str) -> Dict[str, Any]:
    """Speculation counters of the last finished task, or {} when there are none.

    Empty rather than zero: an alias with no `--spec-type` writes no such line,
    and a reader that cannot tell "not drafting" from "drafted nothing" is the
    defect this project already paid for once.
    """
    found = _DRAFT_RE.findall(tail)
    if not found:
        return {}
    rate, accepted, generated, mean_len = found[-1]
    rate, mean_len = float(rate), float(mean_len)
    out: Dict[str, Any] = {
        "draft_acceptance": rate,
        "draft_accepted": int(accepted),
        "draft_generated": int(generated),
        "draft_tokens_per_pass": mean_len,
    }
    if rate > 0:
        n_est = (mean_len - 1) / rate
        if abs(n_est - round(n_est)) <= 0.08 and 1 <= round(n_est) <= 16:
            out["draft_n_max"] = round(n_est)
    return out


def _gguf_mib(path: str) -> int:
    try:
        return os.path.getsize(path) // (1024 * 1024)
    except OSError:
        return 0


class LlamaServerSupervisor:
    """Owns the `llama-server` child process for one alias.

    Responsibilities and nothing else: spawn with flags, health-poll to a
    deadline, capture /props, read /slots through, drain, stop.
    """

    # The defaults this class fills under an alias's config. A subclass that
    # starts a different child (ADR-044's Strata launcher) names its own.
    DEFAULTS: Dict[str, Any] = DEFAULTS

    # The engine's name in what the card-holder check says (ADR-044 point 4).
    ENGINE = "llama-server"
    # Whether a child of this engine refuses the card to every other alias,
    # its own engine's included. Two llama-server aliases are left to the
    # admission arithmetic, as before the check existed.
    EXCLUSIVE_ON_THE_CARD = False
    # The declared peak of the running child in MiB, the figure its own start admitted it with
    # (`_predicted_total_mib` for the KV type it runs), set at launch and read by ADR-052 L11's fit as
    # a resident's peak; None before a start, for a child the admission could not size, and for Strata.
    predicted_vram_mib: Optional[int] = None
    # The last `_admission()` this supervisor computed, which the launch that follows records from.
    _last_admission: Optional[Tuple[int, int, int]] = None
    # The process registry's launcher word for this engine (ADR-046 point 3).
    PROCESS_LAUNCHER = "llamacpp_server"
    # A stop DPC asks for outside its own shutdown, outside a failed start and outside a
    # swap is a person's action in the UI (the stop button, a settings save that retires
    # the child). `idle_unload` has no path of its own in the code (no child is stopped
    # for being idle). The stop a swap makes says `swap`: `_stop_for_the_swap` passes it.
    DEFAULT_STOP = "ui_stop"

    @classmethod
    def merge_config(cls, config: Dict[str, Any]) -> Dict[str, Any]:
        """The alias config over this class's defaults; a None value is an absence."""
        return {**cls.DEFAULTS, **{k: v for k, v in config.items() if v is not None}}

    def __init__(self, alias: str, config: Dict[str, Any]):
        self.alias = alias
        self.config = self.merge_config(config)
        self.port: Optional[int] = None
        self.props: Optional[Dict[str, Any]] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        # Why the next stop is being asked for, set by the path that asks and
        # consumed by `_stop_child` (the process registry's stop word).
        self._stop_why: Optional[str] = None
        from dpc_protocol.paths import resolve_module_home
        from . import local_engine_pin_fetcher as _base
        self._log_path = resolve_module_home(DPC_HOME, _base._INITIAL_DPC_HOME) / "logs" / f"llama-server-{alias}.log"
        self._log_fh = None
        self._draining = False
        # Set with `_draining` while an owner's start of a rival alias is freeing the
        # card (the idle swap): the alias that start is for. New calls are then refused
        # with that reason, and the mark is cleared if the swap gives up.
        self._swap_for: Optional[str] = None
        # A superseded child holds the whole model until it has finished
        # draining, and this card cannot hold two. Set by the provider when this
        # supervisor replaces a live one; `ensure_running` waits on it before
        # spending VRAM, so draining the old child cannot turn into two children.
        self._predecessor: Optional["asyncio.Task"] = None
        # The other side of `_predecessor`: the supervisor a settings save put in this one's
        # place under the same alias (`superseded_by`). A request that has not started here
        # goes on there, in the place it holds in the card queue, instead of meeting the
        # drain's refusal. `_passed_on_to` is set when one has, so that the provider that
        # asked follows it (`where_calls_go`).
        self._successor: Optional["LlamaServerSupervisor"] = None
        self._passed_on_to: Optional["LlamaServerSupervisor"] = None
        self._in_flight = 0
        # The most slots held at once since the last telemetry read. Nothing
        # serialises traffic to the child, so this is what says whether the
        # last timing block in the shared log belongs to the caller asking.
        self._peak_in_flight = 0
        # Serialises starts only: `_proc` and `props` also change outside it, when
        # an abandoned stop (`_abandoned_stop`) finishes after its start has gone.
        self._start_lock = asyncio.Lock()
        # Requests waiting for that lock to start this alias; a stop's wait is not one.
        self._start_waiters = 0
        # A load that outlives the caller that began it, and holds the lock until it ends.
        self._detached_start: Optional[asyncio.Future] = None
        self._detached_watch: Optional[asyncio.Future] = None
        # The stop of a child whose start was interrupted, while it runs. It runs
        # as its own task so a second cancellation cannot leave it half done, and
        # the next start waits for it: the old child still holds the port.
        self._abandoned_stop: Optional["asyncio.Task"] = None
        # Where the restore-refusal scan has already looked. The log is opened
        # "ab" and outlives restarts, so None means "not primed yet": the first
        # scan starts at the end of the file rather than reporting a previous
        # child's refusal as this one's.
        self._restore_scan_offset: Optional[int] = None
        # Offsets already reported that the cursor deliberately sits behind, so
        # the rewind that lets a straddling anchor complete cannot also make a
        # whole one arrive twice.
        self._reported_refusals: set = set()
        # The pin folder the child runs from (its running pin), or None for a
        # configured binary or install; set by each start.
        self._pin_root: Optional[Path] = None
        # The prune after the current pin's first pass this process, while it runs.
        self._prune_task: Optional["asyncio.Future"] = None
        # KV snapshots (ADR-044, amendment 2026-11-13). `_kv_engine_fresh`: the child is up and
        # has served nothing yet, so a restore may go in (the provider reads and clears it).
        # `_kv_folder_off`: the folder's parent is missing this launch, saving is off.
        # `_kv_prepared`: the folder was prepared for the launch in progress.
        # `_last_stop_s`: how long the last stop of a live child took.
        self._kv_engine_fresh = False
        self._kv_folder_off = False
        self._kv_prepared = False
        self._last_stop_s: Optional[float] = None
        # KV snapshots at a switch (slice 1, llama-server). One switch save and restore at a
        # time on this alias, taken on the owner loop (`kv_at_a_switch`); when this launch's
        # child answered `/props` (`time.monotonic`); and (`sent` of the record, words) when a
        # switch restore was tried after that call (0: no record), so slot 0 no longer holds it.
        self._kv_switch_lock = asyncio.Lock()
        self._kv_launched_mono: Optional[float] = None
        self._kv_restored_after_sent: Optional[Tuple[int, str]] = None
        # The cache types the child was launched with (auto picks a rung per launch).
        self._kv_cache_types: Dict[str, str] = {}
        self._card_claimed_at: Optional[float] = None
        self._card_claimed_by: Tuple[Optional[str], Optional[str], Optional[str]] = (None, None, None)
        _SUPERVISORS.add(self)

    # --- command assembly, pure and table-testable -------------------------

    def build_command(self, binary: Path, port: int, cache_type: Optional[str] = None) -> List[str]:
        c = self.config
        cmd: List[str] = [str(binary)]
        cmd += ["-m", str(c["gguf_path"])]
        cmd += ["-c", str(c["n_ctx"])]
        ctk = cache_type or c["cache_type_k"]
        ctv = cache_type or c["cache_type_v"]
        if ctk:
            cmd += ["-ctk", str(ctk)]
        if ctv:
            cmd += ["-ctv", str(ctv)]
        # `is not None` and not truthiness, on all three of these: 0 is a
        # sentence in each — no layers on the card, no draft tokens, no host
        # cache — and the guard twenty lines below records this same class
        # being found and fixed for `-np` before it was repeated here.
        if c["n_gpu_layers"] is not None:
            cmd += ["-ngl", str(c["n_gpu_layers"])]
        flash_attn = _flash_attn_value(c["flash_attn"])
        if flash_attn is not None:
            cmd += ["--flash-attn", flash_attn]
        if c["mmproj"]:
            cmd += ["--mmproj", str(c["mmproj"])]
        if c["spec_type"] and c["spec_type"] != "none":
            cmd += ["--spec-type", str(c["spec_type"])]
            if c["spec_draft_n_max"] is not None:
                cmd += ["--spec-draft-n-max", str(c["spec_draft_n_max"])]
        # -np is sent whenever it is set, so an explicit 1 reaches the child —
        # the old `> 1` guard ate it and the server fell back to its own 4.
        # --kv-unified only means something above one slot; at one slot
        # unified and split are the same pool.
        if c["ctx_checkpoints"] is not None:
            cmd += ["--ctx-checkpoints", str(c["ctx_checkpoints"])]
        if c["checkpoint_min_step"] is not None:
            cmd += ["--checkpoint-min-step", str(c["checkpoint_min_step"])]
        if c["n_batch"]:
            cmd += ["-b", str(c["n_batch"])]
        if c["n_ubatch"]:
            cmd += ["-ub", str(c["n_ubatch"])]
        if c["n_parallel"]:
            cmd += ["-np", str(c["n_parallel"])]
        # Said out loud in both directions, because the binary's own default is
        # conditional — "enabled if number of slots is auto" — so silence means
        # one thing with `-np` set and the opposite without it. The old guard
        # emitted nothing below two slots, which left an alias that asked for a
        # unified pool alongside an explicit `-np` running a split one.
        if c["kv_unified"] is not None:
            cmd += ["--kv-unified" if c["kv_unified"] else "--no-kv-unified"]
        if c["cache_reuse"] is not None:
            cmd += ["--cache-reuse", str(c["cache_reuse"])]
        if c["cache_ram_mib"] is not None:
            cmd += ["--cache-ram", str(c["cache_ram_mib"])]
        if c["image_max_tokens"] is not None:
            cmd += ["--image-max-tokens", str(_positive_int("image_max_tokens", c["image_max_tokens"]))]
        if c["slot_save_path"] and not self._kv_folder_off_this_launch():
            cmd += ["--slot-save-path", str(c["slot_save_path"])]
        # `--jinja` is the binary's default, so emitting nothing for False left
        # the engine with jinja on and the control unable to express the only
        # thing it was added for. The negative form exists; use it.
        if c["jinja"] is not None:
            cmd += ["--jinja" if c["jinja"] else "--no-jinja"]
        cmd += ["--host", "127.0.0.1", "--port", str(port)]
        cmd += [str(a) for a in c["extra_args"]]
        return cmd

    def build_env(self, binary: Path) -> Dict[str, str]:
        env = dict(os.environ)
        backend = find_cuda_backend(binary.parent)
        if backend:
            env["GGML_BACKEND_PATH"] = str(backend)
        return env

    # --- the card (ADR-044 point 4) -------------------------------------------

    def on_the_card(self) -> bool:
        """False only when `extra_args` keep the child off the GPU (`--device none`)."""
        args = [str(a).strip().lower() for a in (self.config.get("extra_args") or [])]
        for i, a in enumerate(args):
            if a in ("--device=none", "-dev=none"):
                return False
            if a in ("--device", "-dev") and i + 1 < len(args) and args[i + 1] == "none":
                return False
        return True

    def _excludes(self, other: "LlamaServerSupervisor") -> bool:
        return (
            other.ENGINE != self.ENGINE
            or self.EXCLUSIVE_ON_THE_CARD
            or other.EXCLUSIVE_ON_THE_CARD
        )

    def _claim_card(self) -> None:
        """Refuse when another alias's child of an excluding engine holds the card;
        otherwise hold it. Synchronous on purpose: see `_CARD_CLAIMS`."""
        if not self.on_the_card():
            return
        what = _BACKGROUND_CALL.get()
        if what is not None and swap_policy()[0]:
            # Past the queue's door with a child up, which then went: it takes no card (rule 10).
            raise self._background_call_skipped(what)
        held = self._card_held_error()
        if held is not None:
            raise held
        was_claimed = self in _CARD_CLAIMS
        _CARD_CLAIMS[self] = "claimed"
        if not was_claimed:
            hold = _CARD_HOLD.get()
            peer = _PEER_CALL.get()
            agent_id = (getattr(hold, "agent_id", None) or None) if hold is not None else None
            conversation_id = (getattr(hold, "conversation_id", None) or None) if hold is not None else None
            caller = (getattr(hold, "caller", None) or None) if hold is not None else None
            self._card_claimed_at = time.time()
            self._card_claimed_by = (agent_id, conversation_id, peer)
            parts = [f"agent {agent_id}"] if agent_id else []
            if conversation_id:
                parts.append(f"chat {conversation_id}")
            elif caller:
                parts.append(f"caller {caller}")
            elif peer:
                parts.append(f"peer {peer}")
            _LEASE_ENGINE_EVENT(
                "granted",
                self.alias,
                display=f"{self.ENGINE} '{self.alias}'",
                purpose=" in ".join(parts) or None,
                agent_id=agent_id,
                conversation_id=conversation_id,
                peer_id=peer,
            )
            _LEASE_NOTE_CHANGED()

    def _release_card_claim(self, why: str = "stopped") -> None:
        """Drop this supervisor's card claim and record its release in card history."""
        had_claim = _CARD_CLAIMS.pop(self, None) is not None
        if not had_claim:
            return
        claimed_at = getattr(self, "_card_claimed_at", None)
        held_s = max(0.0, time.time() - claimed_at) if claimed_at is not None else None
        agent_id, conversation_id, peer_id = getattr(self, "_card_claimed_by", (None, None, None))
        self._card_claimed_at = None
        self._card_claimed_by = (None, None, None)
        parts = [f"agent {agent_id}"] if agent_id else []
        if conversation_id:
            parts.append(f"chat {conversation_id}")
        elif peer_id:
            parts.append(f"peer {peer_id}")
        _LEASE_ENGINE_EVENT(
            "released",
            self.alias,
            display=f"{self.ENGINE} '{self.alias}'",
            purpose=" in ".join(parts) or None,
            why=why,
            held_s=held_s,
            agent_id=agent_id,
            conversation_id=conversation_id,
            peer_id=peer_id,
        )
        _LEASE_NOTE_CHANGED()

    def _blocking_holders(self) -> List[Tuple[Any, str]]:
        """(holder, state) of everything on the card that excludes this one: the live claims and
        the granted card leases (ADR-052 section 2.2 item 1; every lease excludes every
        supervisor). Two llama-server children can hold the card together."""
        if not self.on_the_card():
            return []
        return [(other, state) for other, state in _live_holders()
                if other is not self and other.alias != self.alias and self._excludes(other)]

    def _blocking_holder(self) -> Optional[Tuple[Any, str]]:
        """(holder, state) of what excludes this one, or None: the one this very request stands on
        if there is one, else an idle cheap lease (it lets go in about a second, ADR-052 section
        2.2 item 11), else the first. Rule 9 is settled before any other holder is stopped for a
        request that would then be refused anyway."""
        holders = self._blocking_holders()
        own = [found for found in holders if _this_request_holds(found[0].alias)]
        cheap = [(holder, state) for holder, state in holders
                 if _a_lease(holder) and holder.yield_cost == "cheap" and not holder._draining
                 and not holder._busy_for_the_card(state)]
        return (own or cheap or holders or [None])[0]

    def _a_supervisor_blocks(self) -> bool:
        return any(not _a_lease(holder) for holder, _state in self._blocking_holders())

    def _only_leases_block(self) -> bool:
        """Something is in the way, and every one of them is a card lease."""
        holders = self._blocking_holders()
        return bool(holders) and all(_a_lease(holder) for holder, _state in holders)

    def _earlier_lease_waiter(self, request: _QueuedRequest) -> Optional[Any]:
        """The lease of a waiter in the lease line that this request does not overtake (ADR-052
        L5a point 2), or None: an owner's waiter that came before its place, and for a peer's
        request every owner's waiter. An owner's place never waits behind a peer's waiter (rule 7).
        Every lease excludes every supervisor, so each waiter found is in the way. None with no
        lease."""
        for arrival, lease, for_a_peer in _LEASE_WAITERS():
            if for_a_peer and not request.for_a_peer:
                continue
            if (request.for_a_peer and not for_a_peer) or arrival < request.place.arrival:
                return lease
        return None

    def _card_held_error(self) -> Optional[CardHeldError]:
        """The refusal `_claim_card` would raise now, or None. Claims nothing,
        so a policy can ask before it decides to start (ADR-044 point 9)."""
        found = self._blocking_holder()
        if found is not None:
            other, state = found
            # Said where it hurts (Mike, 2026-11-02): the switch that would have swapped.
            swap_on = swap_policy()[0]
            hint = ("" if swap_on else
                    " Or tick 'Swap local models when the card holder is idle' in Providers > "
                    "Local engines, and DPC stops an idle holder for you.")
            stands_there = swap_on and _this_request_holds(other.alias)
            if stands_there and state in ("draining", "stopping"):
                why = f"this request is running on '{other.alias}', which is already {state}"
            elif stands_there:
                why = (f"this request is running on '{other.alias}' and would wait on itself"
                       f"{self._why_no_card_borrow(other) or ''}")
            else:
                why = f"swapping is off, the start serves a peer, or '{other.alias}' is already stopping"
            if _a_lease(other) and self._start_is_for_a_peer():
                # A peer reads this: no holder name (ADR-052 L3, L13; ADR-044 point 7).
                return CardHeldError(
                    f"{self.ENGINE}[{self.alias}] cannot load for a peer: this node's GPU is busy with "
                    "another job right now",
                    "", "",
                )
            if _a_lease(other):
                # A card lease (ADR-052 section 2.2 item 7): its own words for how it lets go, and no
                # switch to tick, since yielding a lease is not gated by it.
                letting_go = other.stop_hint or "It lets go of the card when it is idle."
                return CardHeldError(
                    f"{self.ENGINE}[{self.alias}] cannot load: the card is held by {other.display} "
                    f"('{other.alias}', {state}), and DPC did not hand it over here ({why}). {letting_go}",
                    other.alias, other.ENGINE,
                )
            return CardHeldError(
                f"{self.ENGINE}[{self.alias}] cannot load: the card is held by "
                f"{other.ENGINE} alias '{other.alias}' ({state}). "
                f"{self.ENGINE} and {other.ENGINE} cannot hold the card together and "
                f"DPC did not swap them here ({why}). Stop '{other.alias}' from the providers "
                f"settings to free the card, or switch this agent to '{other.alias}'.{hint}",
                other.alias, other.ENGINE,
            )
        if self.on_the_card() and self not in _CARD_CLAIMS and swap_policy()[0]:
            # The rule 7 check of a start that has no place: the card may be empty mid-swap, and
            # a start begun for a peer must not take it. `_launch` claims again, so a supervisor
            # holding a claim is no stranger; nor is the first place's own alias, which is here
            # to claim.
            if _CARD_QUEUE and _CARD_QUEUE[0].alias != self.alias:
                return self._a_place_waits_refusal()
        if self.on_the_card() and self not in _CARD_CLAIMS and self._start_is_for_a_peer() and _owner_lease_waiting():
            # The same in the lease line (ADR-052 L5a, L13): a peer's start does not take a card an
            # owner's waiter is about to be granted.
            return self._a_place_waits_refusal()
        return None

    def _why_no_card_borrow(self, holder: "LlamaServerSupervisor") -> Optional[str]:
        """Rule 9's second sentence: a request's auxiliary call inside `a_card_borrow()` may give
        up the request's own alias, through the queue, within its one deadline and per-turn borrow
        budget. None when this call may; otherwise the end of the refusal's "why", which is empty
        for a call that was never a candidate. Another child on the card would be stopped too, or
        would refuse after this one went. A place already in line waits for this very hold, so a
        wait behind it is a wait on itself (`_this_request_stands_elsewhere_on_the_card`). Who else
        stands on the alias is not asked here: that is busy for someone else, and `_free_the_card`
        waits for it within the deadline, never forcing it."""
        return _why_no_card_borrow_of(
            holder, lambda: [other.alias for other, _state in self._blocking_holders() if other is not holder])

    def _ended_request_refusal(self) -> CardQueueRefusal:
        """A description's thread outlived its request (a Kill): nothing is stopped or loaded."""
        return CardQueueRefusal(
            f"{self.ENGINE}[{self.alias}]: the request this description was for has ended",
            self.alias, self.ENGINE,
        )

    def _a_place_waits_refusal(self) -> CardQueueRefusal:
        """What a start with no place meets while one waits, a peer's above all. It names no
        alias of the place and nobody who stands anywhere: a peer reads this."""
        return CardQueueRefusal(
            f"{self.ENGINE}[{self.alias}] cannot take this now: a request on this node is waiting "
            "for the card, and this does not go ahead of it",
            self.alias, self.ENGINE,
        )

    def _background_call_skipped(self, what: str, reason: Optional[str] = None) -> "BackgroundCallSkipped":
        """Rule 10's named skip: into the record with its reader and the log, and the refusal
        that ends the call. Nothing here starts, marks or queues. `reason`: the slot queue's."""
        if reason is None and _CARD_QUEUE:
            reason = f"a request is waiting in the queue for the card for '{_CARD_QUEUE[0].alias}'"
        elif reason is None and self._draining:
            reason = f"'{self.alias}' is stopping"
        elif reason is None:
            reason = f"'{self.alias}' is not on the card"
        what_follows = _BACKGROUND_CALLS[what]
        logger.info("%s[%s]: background call %s skipped: %s. %s",
                    self.ENGINE, self.alias, what, reason, what_follows)
        _LAST_BACKGROUND_SKIP[what] = {"alias": self.alias, "reason": reason, "what_follows": what_follows,
                                       "at": time.time()}
        return BackgroundCallSkipped(
            f"{self.ENGINE}[{self.alias}]: background call {what} skipped: {reason}",
            self.alias, self.ENGINE,
        )

    # --- the idle swap (ADR-044, amendment 2026-11-02) --------------------------

    # Whether stopping this engine drops what it parked for conversations.
    DROPS_PARKED_ON_STOP = False

    def _start_is_for_a_peer(self) -> bool:
        """A call served to a peer, or a start begun for one: it takes no place in the card
        queue (rule 7) and swaps only on the owner's own terms (`_why_a_peer_may_not_swap`)."""
        return peer_being_served() is not None

    def _why_a_peer_may_not_swap(self) -> Optional[str]:
        """Why a start for a peer may not stop what holds the card, or None when it may: the owner's
        terms (`why_a_peer_may_not_swap`) over the holders in this start's way."""
        return why_a_peer_may_not_swap(self._blocking_holders())

    def _a_peer_cannot_swap_refusal(self, holder: Any, why: str) -> CardQueueRefusal:
        if _a_lease(holder):
            # A peer reads this: a card lease is named by no holder name (ADR-052 L3, L13).
            return CardQueueRefusal(
                f"{self.ENGINE}[{self.alias}] cannot load for a peer: this node's GPU is busy with "
                f"another job right now; {why}",
                "", "",
            )
        return CardQueueRefusal(
            f"{self.ENGINE}[{self.alias}] cannot load for a peer: the card is held by "
            f"{holder.ENGINE} alias '{holder.alias}'; {why}",
            holder.alias, holder.ENGINE,
        )

    def _draining_error(self) -> LlamaServerError:
        """The refusal of a new call or start while this supervisor drains. A background call
        that passed the queue's door before the drain began meets its skip here (rule 10)."""
        what = _BACKGROUND_CALL.get()
        if what is not None and swap_policy()[0] and self.on_the_card():
            return self._background_call_skipped(what)
        if self._swap_for is not None:
            return EngineDrainingError(f"'{self.alias}' is stopping to free the card for '{self._swap_for}'")
        return EngineDrainingError(f"{self.ENGINE}[{self.alias}] is draining; new calls refused")

    def _busy_for_the_card(self, state: str, but_for: Optional[_CardHold] = None) -> bool:
        """The card queue's rule 1: a child is starting, a call is in flight, a request
        stands on this alias, or a caller is in its window there. A request that came after the
        acting place was taken does not count, by rule 4: it waits behind that place, and it
        must not keep the holder busy for it. `state` is this claim's in `_live_claims`.
        `but_for` is the card-borrow's own request, and only that one: a holder is not busy for
        the request giving it up, and any other stand on it still counts (rule 9)."""
        return (state == "starting" or self._in_flight > 0
                or any(hold is not but_for and _stands_before_the_line(hold)
                       and not _waits_for_the_slot_of(hold, self.alias, but_for)
                       for hold in _CARD_HOLDS.get(self.alias, ()))
                or bool(_callers_in_their_window(self.alias)))

    def _begin_swap_drain(self, new: "LlamaServerSupervisor") -> None:
        """Mark this holder as draining for `new`. Synchronous, and called in the same
        stretch as the last check that it is not busy: a call arriving after it is
        refused, not started under a stopping engine."""
        self._swap_for = new.alias
        self._draining = True

    def _end_swap_drain(self) -> None:
        """The swap gave up: the holder serves again."""
        self._swap_for = None
        self._draining = False

    def _swap_busy_refusal(self, holder: "LlamaServerSupervisor", state: str, stopping: bool,
                           request: _QueuedRequest) -> CardQueueRefusal:
        """Rule 5: the deadline passed before any mark. It names the holder, why it is busy and
        the setting; the holder is untouched. Decision 1's wait for a stop that never ended
        names the holder's state instead."""
        setting = f"at most {request.wait_limit()}"
        # A card-borrow's own stand is not who keeps it waiting, and the turn this ends is told why.
        own_stand = request.way_back or request.borrows_from is not None
        gave_up = (f" This request gave up '{self.alias}' for a description, and this is where it "
                   "could not get it back." if request.way_back else "")
        if stopping:
            return CardQueueRefusal(
                f"{self.ENGINE}[{self.alias}] cannot load: the card is held by {holder.ENGINE} alias "
                f"'{holder.alias}' ({state}), which has not let go after {request.waited()} s; a request "
                f"waits for the card {setting}.",
                holder.alias, holder.ENGINE,
            )
        return CardQueueRefusal(
            f"{self.ENGINE}[{self.alias}] cannot load: the card is held by {holder.ENGINE} alias "
            f"'{holder.alias}', busy for {request.waited()} s; a swap waits for a busy holder "
            f"{setting}. '{holder.alias}' serves as before."
            f"{_who_stands_on(holder.alias, but_for=request.hold if own_stand else None)}"
            f"{gave_up}",
            holder.alias, holder.ENGINE,
        )

    def _behind_a_place_refusal(self, request: _QueuedRequest, ahead_lease: Any = None) -> CardQueueRefusal:
        """The deadline passed before this request was first in line: behind the first place, or
        behind `ahead_lease`, a waiter in the lease line that came before it (ADR-052 L5a)."""
        if ahead_lease is not None:
            ahead = ahead_lease.alias
        else:
            ahead = _CARD_QUEUE[0].alias if _CARD_QUEUE else "nobody"
        found = self._blocking_holder()
        holder = (f" The card is held by {found[0].ENGINE} alias '{found[0].alias}'."
                  f"{_who_stands_on(found[0].alias)}" if found is not None else "")
        # A `came_late` request is refused here as it comes: it waited for nothing, and its age is
        # no wait. The bound here is the setting in both cases; `stop_bound` plays no part.
        waited = (f"it came {request.waited()} s after its acceptance, with no time left to wait for the card"
                  if request.came_late else f"it waited {request.waited()} s for the card")
        return CardQueueRefusal(
            f"{self.ENGINE}[{self.alias}] cannot load: {waited} behind "
            f"'{ahead}', and this request waits at most {request.wait_limit()}.{holder}",
            found[0].alias if found is not None else ahead,
            found[0].ENGINE if found is not None else self.ENGINE,
        )

    def _ran_out_refusal(self, request: _QueuedRequest) -> CardQueueRefusal:
        """The deadline passed with nothing busy in the way: this alias's own stop, or the
        child a settings save superseded, had not ended."""
        if request.came_late:
            return CardQueueRefusal(
                f"{self.ENGINE}[{self.alias}] cannot load: this alias's earlier child did not let go within "
                f"{request.stop_limit()}.",
                self.alias, self.ENGINE,
            )
        return CardQueueRefusal(
            f"{self.ENGINE}[{self.alias}] cannot load: it waited {request.waited()} s for this alias's "
            f"earlier child to let go, and this request waits at most {request.wait_limit()}.",
            self.alias, self.ENGINE,
        )

    def _child_is_up(self) -> bool:
        """The fast path of a start: a child that answers and is not being stopped."""
        return (self._proc is not None and self._proc.returncode is None and bool(self.props)
                and not self._draining)

    def _this_request_is_not_new(self) -> bool:
        """Rule 4: a later round of a running request, or one accepted before the place that now
        acts, on this alias with a child on the card, starting included: a request that waited
        behind a place would be waiting for its own hold. A call of an open window is `admitted`
        at acceptance at the gateway and asked by name at the peer door."""
        hold = _CARD_HOLD.get()
        return (hold is not None and hold.alias == self.alias and _stands_before_the_line(hold)
                and self in _CARD_CLAIMS and not self._draining)

    def _this_request_stands_elsewhere_on_the_card(self) -> bool:
        """Its hold is on another alias that has a child on the card. A place that acts may be
        waiting for exactly that hold, so a wait in line would be a wait on itself, rule 9's
        reasoning for an alias that does not exclude its own."""
        hold = _CARD_HOLD.get()
        return (hold is not None and hold.alias is not None and hold.alias != self.alias
                and any(sup.alias == hold.alias for sup in list(_CARD_CLAIMS)))

    def _will_not_reopen(self) -> bool:
        """Draining, with no stop on its way to `reopen`: retired by a settings save, or its
        provider closed. `stop_by_hand` holds the start lock through to its `reopen`, and a swap's
        mark says one is coming, and those are waited for (decision 1); this one no wait ends."""
        return self._draining and (not _still_configured(self)
                                   or (self._swap_for is None and not self._start_lock.locked()))

    def _check_a_wait_can_end(self, request: _QueuedRequest) -> None:
        request.check_still_in_line()
        # A supervisor a settings save replaced has a successor to hand its waiting request
        # to; the request keeps its place, and `ensure_running` moves it when it is first.
        if self._will_not_reopen() and self._successor is None:
            raise self._draining_error()

    async def _wait_in_the_card_queue(self) -> Optional[_QueuedRequest]:
        """Take a place and wait to be first in line (rules 3, 4, 5, 7 and 13), before anything
        of this alias is locked. None when this request goes on without one, and the start's own
        path then says the rest: the swap off (today's refusal), a child that takes no card, a
        peer's call on an open window, a start begun for a peer and rule 9, whose claims refuse,
        and what rule 4 says is not new. A background call never takes a place: it passes on a
        child already up with nobody waiting, and is skipped otherwise (rule 10). Rule 9's own
        exception, a description's card-borrow, takes a place here, and its way back is taken here,
        the switch or not: it finishes what the switch began, and without it the turn would end."""
        hold = _CARD_HOLD.get()
        if hold is not None and hold.borrow is not None and hold.alias == self.alias:
            way_back = hold.borrow.way_back
            if way_back.in_line():
                return await self._take_the_way_back(way_back)
            _hold_borrow_ends(hold)  # left by a person's word, or by an earlier try that failed
            way_back.check_still_in_line()
        if not self.on_the_card():
            return None
        for_leases = False
        if not swap_policy()[0]:
            # With the swap off a start still waits for a busy card lease and asks an idle one to
            # let go, since yielding a lease is not gated by the switch (ADR-052 section 2.2 item 3,
            # Mike #77 B): it takes a place when every holder in its way is a lease. Nothing in the
            # way, or a supervisor in it, or a peer's call: today's path (a peer keeps today's
            # refusal, L13).
            if not self._only_leases_block() or peer_being_served() is not None or self._start_is_for_a_peer():
                return None
            for_leases = True
        if _CARD_BORROW.get() and hold is not None and not hold.live:
            raise self._ended_request_refusal()
        what = _BACKGROUND_CALL.get()
        if what is not None and (_CARD_QUEUE or not self._child_is_up()):
            raise self._background_call_skipped(what)
        peer = peer_being_served()
        if peer is not None:
            # A peer never takes a place, and a new one does not go ahead of one, in either line
            # (rule 7; ADR-052 L5a).
            if ((_CARD_QUEUE or _owner_lease_waiting())
                    and not (self._child_is_up() and peer in _callers_in_their_window(self.alias))):
                raise self._a_place_waits_refusal()
            return self._a_peers_request_that_may_swap()
        if self._start_is_for_a_peer():
            return self._a_peers_request_that_may_swap()
        if hold is not None and hold.borrow is not None and hold.borrow.alias == self.alias:
            return None  # it stands here; a child gone meanwhile is refused at the claim
        found = self._blocking_holder()
        borrows_from = None
        if found is not None and _this_request_holds(found[0].alias):
            if self._why_no_card_borrow(found[0]) is not None:
                return None
            borrows_from = found[0].alias
        if _CARD_QUEUE:
            if self._this_request_is_not_new() or self._this_request_stands_elsewhere_on_the_card():
                return None
        elif self._child_is_up():
            return None
        if self._will_not_reopen():
            raise self._draining_error()
        # A way back is one request's own place: nobody joins it, or they would go ahead with it.
        place = next((p for p in _CARD_QUEUE if p.alias == self.alias and not p.requests[0].way_back), None)
        if place is None:
            place = _CardPlace(self.alias)
            _CARD_QUEUE.append(place)
        request = _QueuedRequest(place, borrows_from=borrows_from)
        request.for_leases = for_leases
        place.requests.append(request)
        try:
            await self._wait_to_be_first(request)
        except BaseException:
            request.leaves()
            raise
        return request if request.in_line() else None

    def _a_peers_request_that_may_swap(self) -> Optional[_QueuedRequest]:
        """A peer's start, with the swap on and a holder in its way: the request `_free_the_card`
        swaps with, which is in no line. A place that waits refuses it here, in a peer's words
        (rule 7: it does not go ahead). None when nothing is in the way or the child is already up,
        and the start's own path says the rest (the claim refuses a place that waits with no holder
        left). The holder is not decided on here: `_free_the_card` asks again later."""
        found = None if self._child_is_up() else self._blocking_holder()
        if found is None:
            return None
        if _CARD_QUEUE or _owner_lease_waiting():
            raise self._a_peer_cannot_swap_refusal(found[0], self._why_a_peer_may_not_swap())
        return _a_peers_request(self.alias)

    async def _take_the_way_back(self, request: _QueuedRequest) -> Optional[_QueuedRequest]:
        """A card-borrow's request asks for its own alias again, from the place it already has."""
        if math.isinf(request.give_up_at):
            request.starts_the_way_back()
        try:
            await self._wait_to_be_first(request)
        except BaseException:
            request.leaves()
            raise
        return request if request.in_line() else None

    async def _wait_to_be_first(self, request: _QueuedRequest) -> None:
        """Wait until this request is first in line, or leave. Only the first place acts. First
        means first in both lines: a waiter in the lease line that came before this place goes
        first (ADR-052 L5a point 2), and this one waits behind it as behind a place."""
        told = None
        while True:
            self._check_a_wait_can_end(request)
            if not swap_policy()[0] and not request.way_back and (not request.for_leases
                                                                  or self._a_supervisor_blocks()):
                # The switch was thrown during the wait, or a place taken for card leases alone
                # finds an engine in its way: the claim says today's refusal.
                request.leaves()
                return
            ahead_lease = None
            if request.is_first():
                ahead_lease = self._earlier_lease_waiter(request)
                if ahead_lease is None:
                    return
            now = _swap_clock()
            if now >= request.give_up_at:
                raise self._behind_a_place_refusal(request, ahead_lease)
            ahead = ahead_lease.alias if ahead_lease is not None else _CARD_QUEUE[0].alias
            if told != ahead:
                told = ahead
                logger.info(
                    "%s[%s]: waiting behind '%s' in the queue for the card, %s",
                    self.ENGINE, self.alias, ahead, request.how_long_it_waits(),
                )
                request.says_it_waits()
            await asyncio.sleep(min(_SWAP_POLL_S, request.give_up_at - now))

    async def _within(self, request: Optional[_QueuedRequest], what: Awaitable[Any]) -> Any:
        """`what`, which stands between a first place and its claim, bounded for the request:
        it leaves when taken out of the line or out of time, and `what` is cancelled. None is a
        start with no place, which waits as it always did."""
        if request is None:
            return await what
        task = asyncio.ensure_future(what)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=_SWAP_POLL_S)
                if done:
                    return task.result()
                self._check_a_wait_can_end(request)
                if _swap_clock() >= request.stop_bound:
                    raise self._ran_out_refusal(request)
        except BaseException:
            task.cancel()
            raise

    @contextlib.asynccontextmanager
    async def _start_lock_for(self, request: Optional[_QueuedRequest]):
        """`_start_lock` for a start, taken for a first place so that it can still leave. Only a
        stop on the other side of the lock counts against its deadline: a start of its own alias
        that holds the lock is bounded by `start_timeout_s`, and it is what this request wants."""
        lock = self._start_lock
        self._start_waiters += 1
        try:
            if request is None or not lock.locked():
                await lock.acquire()
            else:
                task = asyncio.ensure_future(lock.acquire())
                try:
                    while True:
                        done, _ = await asyncio.wait({task}, timeout=_SWAP_POLL_S)
                        if done:
                            task.result()
                            break
                        self._check_a_wait_can_end(request)
                        if self._draining and _swap_clock() >= request.stop_bound:
                            raise self._ran_out_refusal(request)
                except BaseException:
                    if task.done() and not task.cancelled() and task.exception() is None:
                        lock.release()
                    else:
                        task.cancel()
                    raise
        finally:
            self._start_waiters -= 1
        try:
            yield
        finally:
            if self._detached_start is None:
                lock.release()
            else:
                self._detached_start.add_done_callback(self._detached_start_ended)

    def _another_request_wants_this_alias(self) -> bool:
        """Besides the one this code runs for: one waiting to start it, one in line for it,
        or one standing on it that has not asked yet, as a turn between two rounds has not."""
        own = _CARD_HOLD.get()
        return (
            self._start_waiters > 0
            or any(place.alias == self.alias for place in _CARD_QUEUE)
            or any(hold is not own for hold in _CARD_HOLDS.get(self.alias, []))
        )

    async def _launch_unless_left_alone(self, launching: Awaitable[Dict[str, Any]]) -> Dict[str, Any]:
        """`launching` for the caller, whom a client closing its connection can cancel at any
        moment (ADR-041 D4, amendment 2026-11-04). A caller that leaves stops a load only it
        wants. One that another request wants goes on, the lock with it, and that request
        finds the child up; a load that fails hands it the lock to try for itself."""
        async def load() -> Dict[str, Any]:
            _IN_ITS_OWN_LOAD.set(True)
            return await launching

        task = asyncio.ensure_future(load())
        task.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                raise
            if self._another_request_wants_this_alias():
                logger.info(
                    "%s[%s]: the caller that began this start left, and another request wants the "
                    "alias: the load goes on", self.ENGINE, self.alias,
                )
                self._detached_start = task
                self._detached_watch = asyncio.ensure_future(self._stop_a_load_nobody_wants(task))
                raise
            task.cancel()
            await asyncio.wait({task})
            raise

    async def _stop_a_load_nobody_wants(self, task: asyncio.Future) -> None:
        """Those who wanted a kept load leave by many doors, in one tick with its caller too,
        so it is asked at the line's own poll rather than at each of them."""
        while not task.done():
            await asyncio.wait({task}, timeout=_SWAP_POLL_S)
            if not task.done() and not self._another_request_wants_this_alias():
                logger.info("%s[%s]: nobody wants this load any more: stopping it", self.ENGINE, self.alias)
                task.cancel()
                return

    def _detached_start_ended(self, task: asyncio.Future) -> None:
        self._detached_start = None
        self._start_lock.release()
        self._release_card_unless_live()
        if not task.cancelled() and task.exception() is not None:
            # Its caller left, so this line is the only place the reason reaches.
            logger.warning("%s[%s]: the load kept for another request failed: %s",
                           self.ENGINE, self.alias, task.exception())

    async def _free_the_card(self, request: Optional[_QueuedRequest]) -> bool:
        """This alias's start, first in line, with an excluding holder on the card: stop the
        holder once it is no longer busy, within the request's one deadline (ADR-044, amendments
        of 2026-11-02: the idle swap, and the card queue's rules 1, 2, 5, 9 and 13). A busy
        holder is not marked and not stopped: it serves what it has. Returns True if this
        call directly unloaded or swapped out an excluding holder; False otherwise."""
        if request is None:
            return False
        rounds = 0
        unloaded = False
        # A card lease asked to let go answers; one that refused or could not is asked again after
        # `_LEASE_ASK_AGAIN_S`, at most `_MAX_SWAP_ROUNDS` times, and is then waited for like a busy
        # holder (ADR-052 L6). Such an ask is not one of the rounds: nothing was swapped out.
        asks: Dict[Any, Tuple[int, float]] = {}
        while rounds < _MAX_SWAP_ROUNDS:
            told_about = None
            while True:
                request.check_still_in_line()
                if self._draining:
                    raise self._draining_error()  # retired while it waited: no child nobody holds
                if not swap_policy()[0] and not request.way_back and not request.for_leases:
                    return unloaded  # the switch was thrown during the wait: the claim says today's refusal
                if request.borrows_from is not None and not request.hold.live:
                    raise self._ended_request_refusal()
                ahead_lease = None if request.for_a_peer else self._earlier_lease_waiter(request)
                if ahead_lease is not None:
                    # An earlier waiter in the lease line goes first, and only the earliest waiter
                    # acts on a holder (ADR-052 L5a points 2 and 3): this waits behind it as behind
                    # a place, within its one deadline.
                    now = _swap_clock()
                    if now >= request.give_up_at:
                        raise self._behind_a_place_refusal(request, ahead_lease)
                    if ahead_lease is not told_about:
                        told_about = ahead_lease
                        logger.info("%s[%s]: waiting behind '%s' in the lease line for the card, %s",
                                    self.ENGINE, self.alias, ahead_lease.alias, request.how_long_it_waits())
                    request.says_it_waits()
                    await asyncio.sleep(min(_SWAP_POLL_S, request.give_up_at - now))
                    continue
                found = self._blocking_holder()
                if found is None:
                    return unloaded  # freed, by us or by someone else's stop: not this swap's doing
                holder, state = found
                lease = _a_lease(holder)
                if not swap_policy()[0] and not request.way_back and not lease:
                    return unloaded  # with the swap off no engine is stopped: the claim says today's refusal
                now = _swap_clock()
                ask_count, ask_again_at = asks.get(holder, (0, 0.0))
                askable = not lease or (ask_count < _MAX_SWAP_ROUNDS and now >= ask_again_at)
                if request.for_a_peer:
                    # A start for a peer (amendment 2026-11-06): the owner's own conditions, with
                    # no wait. Asked here, in the stretch of the mark below, so nothing that came
                    # into the line or onto the holder since the policy looked is passed over.
                    why = self._why_a_peer_may_not_swap()
                    if why is None and not askable:
                        why = "it did not let go when asked"
                    if why is not None:
                        raise self._a_peer_cannot_swap_refusal(holder, why)
                    stands_there = False
                    logger.info("%s[%s]: %s '%s' (%s) to free the card for a peer's start",
                                self.ENGINE, self.alias, "asking" if lease else "stopping",
                                holder.alias, holder.ENGINE)
                    break
                if lease:
                    # A card lease (ADR-052 section 2.2 item 4): this request standing on it through
                    # one of its open uses would wait on itself, refused at once; a use that came
                    # after this place waits behind it and keeps nothing busy (L5a point 4).
                    refusal = holder._would_wait_on_itself(request.hold, f"{self.ENGINE}[{self.alias}]")
                    if refusal is not None:
                        raise refusal
                    stands_there = False
                    busy = holder._busy_for_the_card(state, before=request.place.arrival) or not askable
                else:
                    stands_there = _this_request_holds(holder.alias)
                    if stands_there and not request.may_stop_its_own_stand_on(holder.alias):
                        return unloaded  # rule 9: it would wait on itself
                    busy = (holder._busy_for_the_card(state, but_for=request.hold) if stands_there
                            else holder._busy_for_the_card(state))
                # A holder stopping for another reason is waited for like a busy one (decision 1).
                stopping = state == "stopping" or holder._draining
                in_time = now < request.give_up_at or request.came_late
                if not stopping and in_time and not busy:
                    break
                if now >= request.give_up_at:
                    raise self._swap_busy_refusal(holder, state, stopping, request)
                if holder is not told_about:
                    told_about = holder
                    logger.info(
                        "%s[%s]: '%s' (%s) is %s; waiting %s before "
                        "%s to free the card", self.ENGINE, self.alias, holder.alias,
                        holder.ENGINE, state if stopping else "busy", request.how_long_it_waits(),
                        "asking it to let go" if lease else "stopping it",
                    )
                request.says_it_waits()
                await asyncio.sleep(min(_SWAP_POLL_S, request.give_up_at - now))
            holder._begin_swap_drain(self)  # no await since the last check above
            if lease:
                asks[holder] = (ask_count + 1, now + _LEASE_ASK_AGAIN_S)
                logger.info("%s[%s]: asked %s ('%s') to let go of the card", self.ENGINE, self.alias,
                            holder.display, holder.alias)
            if stands_there:
                request.gives_up_its_stand()
            if request.for_a_peer:
                # The stop's clock starts at the mark: a launcher takes longer to go than the
                # few instants since this request was made.
                request.stop_bound = _swap_clock() + _STOP_WITH_NO_WAIT_LEFT_S
            else:
                request.says_it_waits()
            outcome = await self._wait_for_the_stop(holder, request)
            if not lease or outcome in ("let_go", "nothing_to_give"):
                rounds += 1
            if not lease or outcome == "let_go":
                unloaded = True
        if self._blocking_holder() is not None:
            # Out of rounds: `_claim_card` names whoever holds the card now. FIFO is what closes
            # the ping-pong, so reaching this means a holder keeps coming back past the line.
            logger.warning(
                "%s[%s]: the safety net of %d holders swapped out for one start was reached; "
                "'%s' holds the card now", self.ENGINE, self.alias, _MAX_SWAP_ROUNDS,
                self._blocking_holder()[0].alias,
            )
        return unloaded

    async def _wait_for_the_stop(self, holder: Any, request: _QueuedRequest) -> Optional[str]:
        """The stop of a marked holder, as its own task, and this request's wait for it, bounded
        by what is left of its deadline (decisions 2 and 3). The remainder is not `drain`'s
        timeout, which reads a timeout as how long to wait before it stops the child anyway; by
        rule 2 nothing is in flight here, and a stop is never hurried. So a request that runs out
        of time, is cancelled or is taken out leaves the stop running to its end, and that stop
        clears the mark. Returns a card lease's yield outcome (None for a supervisor's stop)."""
        stop = asyncio.ensure_future(self._stop_for_the_swap(holder, request))
        _SWAP_STOPS.add(stop)
        stop.add_done_callback(_SWAP_STOPS.discard)
        # Retrieved here too, for the request that left before it ended.
        stop.add_done_callback(lambda task: task.cancelled() or task.exception())
        lease = _a_lease(holder)
        while not stop.done():
            request.check_still_in_line()
            if _swap_clock() >= request.stop_bound:
                ran_out = (request.stop_limit() if request.came_late
                           else f"the wait of {request.wait_limit()}")
                raise CardQueueRefusal(
                    f"{self.ENGINE}[{self.alias}] cannot load: '{holder.alias}' is already "
                    f"{'letting go' if lease else 'stopping'} to free the card for it, and {ran_out} "
                    f"ran out. The {'yield' if lease else 'stop'} goes on, and the card goes to the next "
                    "in line.",
                    holder.alias, holder.ENGINE,
                )
            await asyncio.wait({stop}, timeout=_SWAP_POLL_S)
        return stop.result()

    async def _stop_for_the_swap(self, holder: Any, request: _QueuedRequest) -> Optional[str]:
        """`stop_by_hand`, and the mark gone however it ended: a stop that failed leaves the holder
        serving, and a retired one closed but marked for nobody. The swap is said here, as it is
        done whoever is still waiting for it. The waiting request's stop bound reaches the KV
        snapshot save in `drain` through `_SAVE_BY`, and the save's outcome comes back here.

        A card lease is not stopped but asked (ADR-052 section 2.2 item 5): its `give_up_for` runs
        the client's yield, parks nothing, and is said only when it let go. Its yield is its own
        task and is not bounded here: `_wait_for_the_stop` bounds this request's wait, and the yield
        keeps its mark until it ends, as a supervisor's stop does. Returns the lease's outcome."""
        if _a_lease(holder):
            try:
                outcome = await holder.give_up_for(self.alias)
            except BaseException:
                if holder._yield_task is None:  # the yield never began: nothing else ends the mark
                    holder._end_swap_drain()
                raise
            if outcome == "let_go":
                self._note_swap(holder, gave_up=not request.in_line(), parked=0, live_saved=None)
            return outcome
        parked, live_saved = await _stop_holder_for_a_swap(holder, request.stop_bound)
        self._note_swap(holder, gave_up=not request.in_line(), parked=parked, live_saved=live_saved)
        return None

    async def _parked_conversations(self) -> Optional[int]:
        """How many conversations this engine has parked; None when it cannot be read."""
        return 0

    def _note_swap(self, holder: Any, gave_up: bool = False,
                   parked: Optional[int] = None, live_saved: Optional[Dict[str, Any]] = None) -> None:
        """Say a swap made for this start (`_say_swap`)."""
        _say_swap(holder, self.alias, self.ENGINE, gave_up=gave_up, parked=parked, live_saved=live_saved)

    def _release_card_unless_live(self) -> None:
        """A start that failed before leaving a live child holds nothing. A child
        still being stopped holds the card until its stop lets go of it, and a load that
        outlived its caller holds it until it ends."""
        if self._abandoned_stop is not None and not self._abandoned_stop.done():
            return
        if self._detached_start is not None:
            return
        if self._proc is None or self._proc.returncode is not None:
            self._release_card_claim("failed_start")

    def reopen(self) -> None:
        """Accept calls again after a manual stop: the alias is still configured,
        unlike a retired one, and its next call may start the child again."""
        self._draining = False
        self._swap_for = None

    # --- lifecycle -----------------------------------------------------------

    @on_the_owner_loop
    async def ensure_running(self) -> Dict[str, Any]:
        """The server is up and its /props are returned; starts it if needed, in its turn at
        the card (ADR-044, amendment 2026-11-02, the card queue, rule 3).

        A request that has not started when a settings save replaces this supervisor is not
        refused: it goes on under the successor of the same alias (ADR-044, amendment
        2026-11-11). Its place in the line is kept when it still holds one; one that had
        passed the line (its child was starting) asks the successor afresh. A call already in
        flight is not here: it holds a slot, and the drain waits for it."""
        here: LlamaServerSupervisor = self
        request: Optional[_QueuedRequest] = None
        queued = False
        while True:
            try:
                if not queued:
                    request = await here._wait_in_the_card_queue()
                    queued = True
                props = await here._start_if_needed(request)
            except EngineDrainingError:
                successor = here._successor_in_the_end()
                keeps_its_place = successor is not None and request is not None and request.in_line()
                if request is not None and not keeps_its_place:
                    request.leaves()
                if successor is None:
                    raise
                here._passes_its_calls_to(successor, keeps_its_place)
                here = successor
                if not keeps_its_place:
                    request, queued = None, False
                continue
            except BaseException:
                if request is not None:
                    request.leaves()
                raise
            if request is not None:
                request.passes()
            return props

    async def _start_if_needed(self, request: Optional[_QueuedRequest]) -> Dict[str, Any]:
        """What `ensure_running` does in its turn; each engine has its own (the Strata override).

        A cache type the alias set explicitly is started once, as configured.
        Without one, the KV ladder in `_launch_auto_kv` picks the rung that
        fits the free VRAM the card has right now."""
        async with self._start_lock_for(request):
            if self._draining:
                raise self._draining_error()
            if self._proc and self._proc.returncode is None and self.props:
                return self.props
            async with async_log_operation_resources(
                "engine_start",
                f"{getattr(self, 'ENGINE', 'llama-server')}[{getattr(self, 'alias', '?')}]",
            ):
                # Before the card is claimed, and never a fetch on this loop: a missing
                # pin is offered to the owner and refused, or installed in a thread when
                # no consent service is bound. A retained pin that passed a start runs
                # meanwhile (Mike's call, 2026-11-01): the owner is asked with "degrade".
                self._pin_root = None
                binary = await asyncio.to_thread(resolve_binary, self.config)
                fallback: Optional[Path] = None
                if not self.config.get("binary_path"):
                    plan = await asyncio.to_thread(
                        self._plan_pin_start, Path(binary).parent if binary is not None else None
                    )
                    if binary is None and plan["start"] is not None and not (
                        peer_being_served() is None and _MODEL_DOWNLOAD_SERVICE is None
                    ):
                        if peer_being_served() is None:
                            await self._offer_new_pin(_fetcher, plan["start"])
                    elif binary is None:
                        if peer_being_served() is None and _MODEL_DOWNLOAD_SERVICE is None:
                            binary = await asyncio.to_thread(install_pin)
                            plan = {"start": Path(binary).parent, "fallback": plan["retained"]}
                        else:
                            await self._refuse_missing_pin()
                    fallback = plan["fallback"]
                    if plan["start"] is not None and _is_pin(plan["start"]):
                        self._pin_root = plan["start"]
                        binary = plan["start"] / server_binary_name()
                if self._draining:
                    raise self._draining_error()
                await self._within(request, self._clear_unfinished_start())
                await self._within(request, self._await_predecessor())
                # Before the ladder: its free-VRAM refusal would otherwise name the
                # model's size instead of the engine that holds the card.
                # Run after `_free_the_card`: unloading an idle holder frees host RAM/commit/CPU first so
                # the threshold does not false-refuse; if it still fails, neither engine stays loaded.
                previous_unloaded = bool(await self._free_the_card(request))
                await self._check_host_resources_before_start(previous_unloaded=previous_unloaded)
                self._claim_card()
                if request is not None:
                    request.passes()  # in the stretch of the claim: the next place reads it as busy
                try:
                    self.port = self.port or _free_port()

                    async def launch() -> Dict[str, Any]:
                        child = self._pin_root / server_binary_name() if self._pin_root is not None else binary
                        if self.config.get("cache_type_k") is not None or self.config.get("cache_type_v") is not None:
                            self._warn_if_explicit_type_exceeds_budget()
                            return await self._launch(child)
                        return await self._launch_auto_kv(child)

                    return await self._launch_unless_left_alone(self._launch_pin(launch, fallback))
                except BaseException:
                    self._release_card_unless_live()
                    raise

    # --- the running pin: retained, rolled back to, passed (B2 step 3) ---------

    def _pin_fetcher(self) -> Any:
        return _fetcher

    def _pin_tag(self) -> str:
        return LLAMA_CPP_TAG

    def _pin_usable(self, root: Path) -> bool:
        """A pin other than the current one this start may run (no network)."""
        return _is_pin(root) and (root / server_binary_name()).is_file()

    def _plan_pin_start(self, current: Optional[Path]) -> Dict[str, Optional[Path]]:
        """What a pin-mode start runs. `current` is the current pin's root when it is
        installed. Returns {"start", "retained", "fallback"}: the root to start (the
        retained pin while the current is missing or after a rollback), the retained
        pin, and the root a failed first start rolls back to — only the retained pin,
        never an older one, and only for a pin that never passed a start. Blocking."""
        found = retained_pin(self._pin_fetcher().pins_dir(), self._pin_tag())
        retained = found["root"] if found and self._pin_usable(found["root"]) else None
        if current is None:
            return {"start": retained, "retained": retained, "fallback": None}
        record = _ROLLBACKS.get(_same_path(current))
        if record is not None and self._pin_usable(record["to_root"]):
            return {"start": record["to_root"], "retained": retained, "fallback": None}
        marker = read_marker(current) or {}
        first = _is_pin(current) and _start_passed_at(marker) is None
        return {"start": current, "retained": retained, "fallback": retained if first else None}

    async def _offer_new_pin(self, fetcher: Any, running: Path) -> None:
        """Ask the owner for the current pin while the retained one runs: never a
        refusal, so the dialog's decline only degrades (Mike's call, 2026-11-01)."""
        logger.info("%s[%s]: the pin %s is not installed; running the retained pin %s meanwhile",
                    self.ENGINE, self.alias, self._pin_tag(), running.parent.name)
        service = _MODEL_DOWNLOAD_SERVICE
        if service is None:
            return
        try:
            await service.maybe_emit_required(
                fetcher.DOWNLOAD_NAME,
                purpose=fetcher.PURPOSE,
                consequence_if_declined=(
                    f"{self.ENGINE} keeps running the retained pin {running.parent.name}, which "
                    f"passed a start on this node, instead of {self._pin_tag()}."
                ),
                on_decline="degrade",
                provider_alias=self.alias,
            )
        except Exception:
            logger.warning("could not offer the %s download", fetcher.DOWNLOAD_NAME, exc_info=True)

    async def _check_host_resources_before_start(self, *, previous_unloaded: bool = False) -> None:
        engine = f"{self.ENGINE}[{self.alias}]"
        result = await engine_prestart.check_engine_prestart_resources(engine)
        if result is not None and not result.allowed:
            raise InsufficientHostResourcesError(
                engine_prestart.format_refusal_message(
                    engine, result, previous_unloaded=previous_unloaded
                )
            )

    def _fault_is_oom(self, error: BaseException) -> bool:
        return _looks_like_oom(getattr(error, "log_lines", None) or [])

    def _rollback_due(self, error: BaseException) -> bool:
        """Whether `error` is the build's fault, and not one of the failures a
        retained pin would meet too: the card held, an admission refusal, a config
        error, out of memory, a cancellation (not an Exception) or a drain."""
        if not getattr(error, "_build_fault", False):
            return False
        if isinstance(error, (CardHeldError, PinNotInstalledError, InsufficientHostResourcesError)):
            return False
        return not self._fault_is_oom(error) and not self._draining

    def _rollback_lasts(self) -> str:
        return "until the backend restarts"

    async def _roll_back(self, error: BaseException, to_root: Path) -> None:
        """Record the rollback, say it once (ERROR log, `error_toast`), switch to `to_root`."""
        from_root = self._pin_root
        reason = (str(error).splitlines() or [type(error).__name__])[0][:300]
        record = {
            "engine": self.ENGINE, "from": from_root.parent.name, "to": to_root.parent.name,
            "reason": reason, "at": time.time(), "to_root": to_root,
        }
        _ROLLBACKS[_same_path(from_root)] = record
        lasts = self._rollback_lasts()
        logger.error(
            "%s[%s]: the new pin %s failed its first start (%s); starting the retained pin %s "
            "once instead, and later starts run it %s",
            self.ENGINE, self.alias, record["from"], reason, record["to"], lasts,
        )
        await _toast(
            "Local engine rolled back",
            f"{self.ENGINE} pin {record['from']} failed its first start for '{self.alias}': {reason}. "
            f"Running the retained pin {record['to']} instead, {lasts}.",
        )
        self._pin_root = to_root

    async def _launch_pin(
        self, launch: Callable[[], Awaitable[Dict[str, Any]]], fallback: Optional[Path]
    ) -> Dict[str, Any]:
        """`launch()`, and once more on `fallback` when a new pin's first start failed
        for the build's fault; then the pass is recorded. Under the start lock, with
        the card claimed."""
        try:
            props = await launch()
        except Exception as e:
            if fallback is None or self._pin_root is None or not self._rollback_due(e):
                raise
            await self._roll_back(e, fallback)
            self._release_card_unless_live()
            if self._draining:
                raise self._draining_error() from e
            self._claim_card()
            props = await launch()
        await self._note_pass()
        return props

    def _is_current_pin(self, root: Path) -> bool:
        try:
            return _same_path(root) == _same_path(self._pin_fetcher().install_root())
        except ValueError:
            return False

    async def _note_pass(self) -> None:
        """Mark the running pin's passed start, once per root per process, off the
        loop; after the current pin's, prune the others in a thread."""
        root = self._pin_root
        if root is None or _same_path(root) in _PASSES_NOTED:
            return
        _PASSES_NOTED.add(_same_path(root))
        try:
            await asyncio.to_thread(note_start_passed, root)
        except Exception as e:
            logger.warning("%s[%s]: could not record the passed start in %s: %s", self.ENGINE, self.alias, root, e)
            return
        if self._is_current_pin(root):
            self._prune_task = asyncio.ensure_future(asyncio.to_thread(self._prune_after_pass, root))

    def _prune_after_pass(self, current: Path) -> List[Dict[str, Any]]:
        """Keep the current pin and the retained one; remove the other pins. Nothing
        goes while no other pin has passed a start: the old pins wait for a retained
        one to exist (Mike's call, 2026-11-01). Blocking; never raises."""
        try:
            folder = self._pin_fetcher().pins_dir()
            retained = retained_pin(folder, self._pin_tag())
            if retained is None:
                logger.info("%s: no other pin has passed a start; every older pin is kept", self.ENGINE)
                return []
            return prune_pins(folder, keep=[current, retained["root"]], in_use=_roots_in_use())
        except Exception:
            logger.warning("%s: pruning the older pins failed", self.ENGINE, exc_info=True)
            return []

    async def _refuse_missing_pin(
        self, fetcher: Any = None, tag: str = LLAMA_CPP_TAG, for_peer: Optional[str] = None,
        sized_by_alias: bool = False,
    ) -> NoReturn:
        """Raise `PinNotInstalledError` for a start with no pin to run. A peer's call
        (or a start begun `for_peer`) neither asks nor fetches; the owner's asks once
        per session through the consent service and is worded by what that service
        now knows. `fetcher` is the engine's fetcher module, llama.cpp's by default;
        `sized_by_alias` when its sizes depend on this alias's config (Strata's engine)."""
        fetcher = fetcher or _fetcher
        name = fetcher.DOWNLOAD_NAME
        if sized_by_alias:
            size = fetcher.size_bytes(self.config)
            at_most = fetcher.size_source(self.config) != "package"
        else:
            size = fetcher.size_bytes()
            at_most = getattr(fetcher, "SIZE_SOURCE", None) is not None
        if for_peer is not None or peer_being_served() is not None:
            reason, percent, error = "peer", None, None
        else:
            service = _MODEL_DOWNLOAD_SERVICE
            try:
                await service.maybe_emit_required(
                    name,
                    purpose=fetcher.PURPOSE,
                    consequence_if_declined=fetcher.CONSEQUENCE_IF_DECLINED,
                    on_decline="block",
                    provider_alias=self.alias,
                )
            except Exception:
                logger.warning("could not offer the %s download", name, exc_info=True)
            status = service.get_status(name)
            state = status.get("state")
            reason = state if state in ("downloading", "declined", "failed") else "asked"
            percent = status.get("progress_percent")
            error = status.get("error")
        logger.info("%s[%s]: not started, the %s pin %s is not installed (%s)",
                    self.ENGINE, self.alias, name, tag, reason)
        raise PinNotInstalledError(
            refusal_text(name, self.alias, size, reason, percent=percent, at_most=at_most,
                         error=error if reason == "failed" else None), name
        )

    # --- the KV ladder --------------------------------------------------------

    def _fit_build(self) -> str:
        """Which build the memo entry is for: a rung that fit one build is no word
        about another. The pin is its tag; a configured binary is its resolved
        path with size and mtime, so a rebuild in place re-runs the ladder once."""
        configured = self.config.get("binary_path")
        if not configured:
            return self._pin_root.parent.name if self._pin_root is not None else LLAMA_CPP_TAG
        path = Path(configured).resolve()
        try:
            st = path.stat()
        except OSError:
            return str(path)
        return f"{path}@{st.st_size}@{st.st_mtime_ns}"

    def _fit_key(self) -> str:
        c = self.config
        return ":".join(str(x) for x in (
            self._fit_build(), _gguf_mib(c["gguf_path"]), c["n_ctx"], c["n_gpu_layers"],
            c["n_parallel"], c["spec_draft_n_max"],
        ))

    @staticmethod
    def _fit_memo_path() -> Path:
        # Beside the pins, not in one: a pin folder holds only its install and marker.
        # The old <pin>/.dpc-kv-fit.json is not read; its keys lack the build, so none would match.
        return pins_dir() / ".dpc-kv-fit.json"

    def _read_fit_memo(self) -> Dict[str, Any]:
        try:
            return json.loads(self._fit_memo_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write_fit_memo(self, key: str, cache_type: str, free_mib: Optional[int]) -> None:
        # Best-effort: a memo that cannot be written only costs the ladder a
        # re-run, never a start.
        try:
            memo = self._read_fit_memo()
            memo[key] = {"type": cache_type, "free_mib": free_mib or 0, "ts": int(time.time())}
            path = self._fit_memo_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(memo), encoding="utf-8")
        except (OSError, ValueError):
            logger.debug("llama-server[%s]: could not write the KV fit memo", self.alias, exc_info=True)

    def _overhead_mib(self) -> int:
        """The alias's own overhead when it names one, the measured default
        otherwise. Whichever it is, the arithmetic below prints it."""
        configured = self.config.get("vram_overhead_mib")
        try:
            return int(configured) if configured is not None else _DEFAULT_OVERHEAD_MIB
        except (TypeError, ValueError):
            logger.warning(
                "llama-server[%s]: vram_overhead_mib %r is not a number — using %d",
                self.alias, configured, _DEFAULT_OVERHEAD_MIB,
            )
            return _DEFAULT_OVERHEAD_MIB

    def vram_reserve(self) -> Tuple[int, str]:
        """(MiB, source) of the VRAM this engine leaves for the desktop (ADR-052 L11, "One reserve
        per engine"; Mike's decision of 2026-11-23): llama-server has no engine reserve flag, so it
        is `_DESKTOP_RESERVE_MIB`, the number its own admission subtracts. Strata overrides this
        with the alias's `vram_reserve_mib`."""
        return _DESKTOP_RESERVE_MIB, "llama-server has no engine reserve flag"

    def _admission(self) -> Optional[Tuple[int, int, int]]:
        """(budget_mib, weights_mib, kv_dims) for the arithmetic, or None when
        the card or the model cannot be sized and the ladder must fall back to
        listening for the child's own failures. Physical VRAM minus the desktop
        reserve is the budget: free memory moves with the desktop and predicts
        nothing about what the load will do to it."""
        self._last_admission = None
        total = _total_vram_mib()
        if total is None:
            return None
        dims = _gguf_attention_kv_dims(self.config["gguf_path"])
        weights = _gguf_mib(self.config["gguf_path"])
        if dims is None or not weights:
            return None
        self._last_admission = (total - _DESKTOP_RESERVE_MIB, weights, dims)
        return self._last_admission

    def _predicted_vram_at_launch(self, cache_type: Optional[str]) -> Optional[int]:
        """The child's declared peak (ADR-052 L11, S3e): what its start's admission predicted for the
        KV type it is given (`cache_type`, else the configured `cache_type_k`), None when the start
        could not size it. One figure, no measurement (per-process VRAM reads `[N/A]` under WDDM)."""
        admission = self._last_admission
        kind = cache_type or self.config.get("cache_type_k")
        if admission is None or not kind:
            return None
        try:
            return self._predicted_total_mib(admission, str(kind))
        except (KeyError, TypeError, ValueError):
            return None

    def _predicted_total_mib(self, admission: Tuple[int, int, int], cache_type: str) -> int:
        _, weights, (layers, width) = admission
        return weights + _kv_cache_mib(layers, width, self.config["n_ctx"], cache_type) + self._overhead_mib()

    def _warn_if_explicit_type_exceeds_budget(self) -> None:
        """An alias that names a KV type owns the consequence — the arithmetic
        warns, it does not refuse."""
        admission = self._admission()
        if admission is None:
            return
        budget, _, _ = admission
        cache_type = self.config.get("cache_type_k")
        predicted = self._predicted_total_mib(admission, cache_type)
        if predicted > budget:
            logger.warning(
                "llama-server[%s]: KV %s explicitly configured — arithmetic predicts "
                "%d MiB against a %d MiB budget; loading anyway (explicit choice "
                "overrides arithmetic)",
                self.alias, cache_type, predicted, budget,
            )

    async def _launch_auto_kv(self, binary: Path) -> Dict[str, Any]:
        """Start at the best rung the arithmetic and the card both clear.

        Two gates per rung, in order: admission arithmetic (weights + KV bytes
        for the rung + fixed overhead + desktop reserve <= physical VRAM) and,
        for what passes, the child's own out-of-memory verdict — which under
        WDDM is a late and unreliable signal, since Windows pages instead of
        refusing (2026-08-19: an f16 rung "fit" that way and prefill collapsed
        16x). A rung that fit is memoised with the free-VRAM level it fit at,
        and reused only while the card has at least that much free again — a
        busier card re-runs the ladder. A memoised rung the arithmetic now
        refuses falls through to the full ladder and is allowed to rewrite
        the memo."""
        key = self._fit_key()
        free = _free_vram_mib()
        memo = self._read_fit_memo().get(key)
        memo_hit = bool(memo and free is not None and free >= (memo.get("free_mib") or 0))
        admission = self._admission()
        if memo_hit:
            candidates = [memo["type"]]
        else:
            gguf_mib = _gguf_mib(self.config["gguf_path"])
            if free is not None and gguf_mib and free < gguf_mib + 4096:
                raise LlamaServerError(
                    f"llama-server[{self.alias}]: {free} MiB free on the GPU against a "
                    f"{gguf_mib} MiB model — no KV type will fit; free the card or point "
                    "the alias at a smaller model"
                )
            candidates = list(KV_LADDER)
        if admission is not None:
            budget, weights, _ = admission
            for rung in KV_LADDER:
                if rung not in candidates:
                    candidates.append(rung)
            for rung in list(candidates):
                predicted = self._predicted_total_mib(admission, rung)
                if predicted > budget:
                    logger.warning(
                        "llama-server[%s]: KV %s refused by arithmetic — predicted %d MiB "
                        "(weights %d + kv %d + overhead %d) against a %d MiB budget",
                        self.alias, rung, predicted, weights,
                        predicted - weights - self._overhead_mib(), self._overhead_mib(),
                        budget,
                    )
                    candidates.remove(rung)
                    memo_hit = memo_hit and rung != memo.get("type")
            if not candidates:
                raise LlamaServerError(
                    f"llama-server[{self.alias}]: no KV rung fits the arithmetic — "
                    "the model is too large for this card at n_ctx "
                    f"{self.config['n_ctx']}"
                )
        for cache_type in candidates:
            try:
                props = await self._launch(binary, cache_type=cache_type)
            except LlamaServerError as e:
                if not _looks_like_oom(e.log_lines) or cache_type == candidates[-1]:
                    raise
                logger.warning(
                    "llama-server[%s]: KV %s did not fit (out of memory); stepping down",
                    self.alias, cache_type,
                )
                continue
            if not memo_hit:
                self._write_fit_memo(key, cache_type, free)
            return props
        raise LlamaServerError(f"llama-server[{self.alias}] unreachable ladder state")

    def log_start(
        self,
        cache_type: Optional[str],
        env: Dict[str, str],
        binary: Optional[Path] = None,
    ) -> None:
        """What the child was actually given, in one line, plus the one
        disagreement between two of those numbers that fails silently.

        The prompt cache is why the line exists at all: its size can arrive as
        LLAMA_ARG_CACHE_RAM from the environment, where it is invisible in the
        command line, in the config and in the child's own captured log — three
        readers of that log reached three different answers about it in one
        afternoon (2026-08-20).

        The speculation pair is here for the third time the same thing happened.
        On 2026-08-23 the owner changed `spec_draft_n_max` from 4 to 3 to compare
        the acceptance the two produce — and neither this line nor the child's own
        log records which value a child ran with, so the comparison would have
        rested on someone remembering what the config said at the time. A knob
        worth changing is a knob worth reading back.

        `binary` is here for the same reason, one reader later. The child log is
        one file per alias and carries no line naming the executable that wrote
        it, so two builds' starts are indistinguishable in it — and on
        2026-08-22 a reviewer who did the right thing and read the whole file
        still drew the opposite conclusion from the right lines, because the
        failures were the pin and the successes a hand-built binary. Since
        `binary_path` reached the provider form, two builds side by side is an
        ordinary state rather than a laboratory one.
        """
        # A configured value, 0 included, is what `--cache-ram` carries (`build_command`).
        if (c_ram := self.config.get("cache_ram_mib")) is not None:
            _cache = "0 (off)" if c_ram == 0 else c_ram
        else:
            _cache = (f"{env.get('LLAMA_ARG_CACHE_RAM')} (from environment)"
                      if env.get("LLAMA_ARG_CACHE_RAM") else "build default")
        n_ctx = self.config["n_ctx"]
        window = self.config.get("context_window")
        logger.info(
            "llama-server[%s] starting on :%s (binary=%s, n_ctx=%s, context_window=%s, "
            "kv=%s, flash_attn=%s, cache_ram=%s, ctx_checkpoints=%s, checkpoint_min_step=%s, "
            "n_ubatch=%s, cache_reuse=%s, spec_type=%s, spec_draft_n_max=%s, "
            "image_max_tokens=%s, vram_overhead=%s)",
            self.alias, self.port, binary if binary is not None else "unknown",
            n_ctx, _fmt_knob(window),
            cache_type or "configured",
            _flash_attn_effective(
                self.config.get("flash_attn"),
                cache_type or self.config.get("cache_type_v"),
            ),
            _cache,
            _fmt_knob(self.config.get("ctx_checkpoints")),
            _fmt_knob(self.config.get("checkpoint_min_step")),
            _fmt_knob(self.config.get("n_ubatch")),
            _fmt_knob(self.config.get("cache_reuse")),
            _fmt_knob(self.config.get("spec_type")),
            _fmt_knob(self.config.get("spec_draft_n_max")),
            _fmt_knob(self.config.get("image_max_tokens")),
            f"{self._overhead_mib()} MiB"
            + ("" if self.config.get("vram_overhead_mib") else " (measured elsewhere)"),
        )
        if window_outgrows_pool(window, n_ctx):
            # The direction that fails without a word: the agent fills to a
            # limit the engine never allocated, and the guard meant to refuse
            # before the model dies is calibrated on the larger number.
            logger.warning(
                "llama-server[%s]: context_window %s is larger than the KV pool "
                "n_ctx %s — one conversation may grow past everything the child "
                "allocated for all of its slots together",
                self.alias, window, n_ctx,
            )

    async def _launch(self, binary: Path, cache_type: Optional[str] = None) -> Dict[str, Any]:
        # A second child on the same port dies at bind, and assigning it would
        # lose the only handle on the first (2026-10-22: the orphan on :64276).
        live = self._proc
        if live is not None and live.returncode is None:
            raise LlamaServerError(
                f"{self.ENGINE}[{self.alias}]: a child (pid {getattr(live, 'pid', None)}) "
                f"is still running on :{self.port}; refusing to start a second over it"
            )
        if live is not None:
            self._end_child(live)  # it died on its own and nobody looked until now
        # Again per rung: a failed rung's stop released the card, and another
        # engine may have taken it since.
        self._claim_card()
        self.predicted_vram_mib = None
        self._kv_engine_fresh = False
        self._kv_cache_types = {
            key: str(value) for key in ("cache_type_k", "cache_type_v")
            if (value := cache_type or self.config.get(key))
        }
        try:
            if not self._kv_prepared:
                await asyncio.to_thread(self._prepare_kv_snapshots)
            cmd = self.build_command(binary, self.port, cache_type=cache_type)
        finally:
            self._kv_prepared = False  # the next launch prepares afresh
        env = self.build_env(binary)
        # What the child was actually given, in one line. The prompt cache is the
        # reason this exists: its size can arrive as LLAMA_ARG_CACHE_RAM from the
        # environment, where it is invisible in the command line, in the config
        # and in the child's own captured log — three readers of that log reached
        # three different answers about it in one afternoon (2026-08-20).
        self.log_start(cache_type, env, binary)
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = open(self._log_path, "ab")
        self.prime_restore_scan()
        proc = self._proc = await self._spawn(cmd, env)
        try:
            await self._wait_healthy()
            self._answered_by(proc, "/health")
            try:
                props = await self._get("/props")
            except Exception as e:
                raise _build_fault(e)
            _reraise_a_swallowed_cancel()
            self._answered_by(proc, "/props")
            self._check_build_info(props)
            self.props = props
            self.predicted_vram_mib = self._predicted_vram_at_launch(cache_type)
            self._kv_engine_fresh = True  # served nothing yet: a restore may go in
            self._kv_launched_mono = time.monotonic()
            self._kv_restored_after_sent = None  # a new process holds nothing a restore left
            return self.props
        except BaseException:
            # BaseException, not Exception: a caller cancelled mid-start (an agent
            # killed mid-call) raises CancelledError, and that path used to leave
            # the child running with no props and nobody holding it.
            await self._stop_the_spawned(proc)
            raise

    def _check_build_info(self, props: Any) -> None:
        """llama.cpp's version check (Mike's call, 2026-11-01): the running pin's build
        number is a whole token of `/props` `build_info` (`b11669`, `build 11669`); a
        configured binary is never checked. The raw text is logged on every start."""
        build = props.get("build_info") if isinstance(props, dict) else None
        logger.info("%s[%s]: /props build_info %r", self.ENGINE, self.alias, build)
        root = self._pin_root
        if root is None:
            return
        tag = root.parent.name
        number = tag[1:] if tag[:1] == "b" and tag[1:].isdigit() else None
        if number is None:
            logger.warning("%s[%s]: pin tag %s carries no build number; build_info not checked",
                           self.ENGINE, self.alias, tag)
            return
        if isinstance(build, str) and re.search(rf"(?<![0-9A-Za-z])b?{number}(?![0-9A-Za-z])", build):
            return
        raise _build_fault(LlamaServerError(
            f"{self.ENGINE}[{self.alias}]: /props build_info {build!r} does not name build "
            f"{number}, the pin {tag} this child was started from",
            self.tail_log(),
        ))

    def _answered_by(self, proc: Any, path: str) -> None:
        """Refuse an answer `proc` cannot have given: /health and /props are read
        from the port, not from the process, and a child that is dead or no longer
        `_proc` did not answer them — whatever still holds the port did (an old
        launcher still exiting). Props taken from it would make this child's later
        death look like a started engine's (ADR-044 point 3). Catches a death the
        loop has already registered; one still in flight passes."""
        if self._proc is proc and proc.returncode is None:
            return
        self._end_child(proc)
        state = (
            f"exited with {proc.returncode}" if proc.returncode is not None
            else "is no longer this supervisor's child"
        )
        message = (
            f"{self.ENGINE}[{self.alias}]: the child (pid {getattr(proc, 'pid', None)}) "
            f"{state} by the time {path} answered on :{self.port}, so another process "
            f"answered it — that start's failure, not an engine death"
        )
        logger.warning("%s", message)
        raise LlamaServerError(message, self.tail_log())

    async def _stop_the_spawned(self, proc: Any) -> None:
        """Stop `proc`, the child an unfinished start spawned, and nothing else."""
        if proc is None or self._proc is not proc:
            return
        await self._stop_shielded("failed_start")

    @on_the_owner_loop
    async def _stop_shielded(self, why: Optional[str] = None) -> None:
        """`stop()` as its own task under a shield: a second cancellation that
        arrives while the child is asked to stop leaves the stop running, and the
        next start waits for it (`_await_abandoned_stop`). A stop already in
        flight is joined, not doubled: a second one would find `_proc` cleared,
        release the card and stand in for the first while that one still runs.
        Forwarded by itself: the task is made on the owner loop whoever calls."""
        task = self._abandoned_stop
        if task is None or task.done():
            task = self._abandoned_stop = asyncio.ensure_future(self._stop_logged(why))
        await asyncio.shield(task)

    async def _stop_logged(self, why: Optional[str] = None) -> None:
        # Never raises: an error here would replace the start's own exception,
        # a cancellation included, in the handler that called it.
        if why is not None:
            self._stop_why = why
        try:
            await self.stop()
        except Exception as exc:
            logger.warning(
                "%s[%s]: could not stop the child of an unfinished start: %s",
                self.ENGINE, self.alias, exc,
            )

    @on_the_owner_loop
    async def _await_abandoned_stop(self) -> None:
        """Wait for the abandoned stop, and forget it only once it has finished.
        A waiter cancelled mid-wait leaves it in place for the next start: it is
        the only handle on a child that may still hold the port."""
        while True:
            task = self._abandoned_stop
            if task is None:
                return
            if not task.done():
                # `wait`, not `await task`: a cancelled waiter leaves the stop running.
                await asyncio.wait({task})
            if self._abandoned_stop is task:
                self._abandoned_stop = None

    async def _clear_unfinished_start(self) -> None:
        """Under the start lock: a live child without /props belongs to a start
        nobody is running any more. Stop it before spawning another on its port."""
        await self._await_abandoned_stop()
        proc = self._proc
        if proc is not None and proc.returncode is None and not self.props:
            logger.warning(
                "%s[%s]: a child (pid %s) of an unfinished start is still running on "
                ":%s; stopping it before starting again",
                self.ENGINE, self.alias, getattr(proc, "pid", None), self.port,
            )
            await self._stop_the_spawned(proc)
            await self._await_abandoned_stop()

    async def _spawn(self, cmd: List[str], env: Dict[str, str]) -> asyncio.subprocess.Process:
        self._refuse_while_the_backend_stops()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            stdout=self._log_fh,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=_CREATION_NEW_PROCESS_GROUP,
        )
        self._register_child(proc, cmd)
        return proc

    # --- the process registry (ADR-046) ---------------------------------------

    def _refuse_while_the_backend_stops(self) -> None:
        """No child is born once the backend's stop has begun (point 7, step 1)."""
        try:
            _procreg.get_registry().check_open()
        except _procreg.ProcessRegistryClosed as e:
            raise LlamaServerError(f"{self.ENGINE}[{self.alias}]: {e}") from None

    def _register_child(self, proc: Any, cmd: List[str]) -> None:
        """Record the child as a subsystem process. A stand-in with no integer pid
        (a test's fake) has nothing to record."""
        pid = getattr(proc, "pid", None)
        if not isinstance(pid, int):
            return
        try:
            _procreg.get_registry().register(
                pid,
                launcher=self.PROCESS_LAUNCHER,
                launcher_kind="subsystem",
                command=cmd,
                log=logger,
                detail=f"alias {self.alias}, port {self.port}",
                log_paths=self._output_log_paths(),
            )
        except _procreg.ProcessRegistryClosed as e:
            # The stop began between the check and the spawn: the child exists and
            # nothing would end it.
            try:
                proc.kill()
            except Exception:
                pass
            raise LlamaServerError(f"{self.ENGINE}[{self.alias}]: {e}") from None

    def _output_log_paths(self) -> List[Path]:
        """The files the child writes its output to; their newest mtime is its
        `last_output_at` in the registry."""
        return [p for p in (getattr(self, "_log_path", None),) if p is not None]

    def _note_stop(self, proc: Any) -> None:
        """Announce to the registry the stop about to be sent to `proc`, with the
        word the path that asked gave (else `DEFAULT_STOP`)."""
        why, self._stop_why = self._stop_why or self.DEFAULT_STOP, None
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int):
            _procreg.get_registry().note_stop_sent(pid, "stopped", why)

    def _end_child(self, proc: Any) -> None:
        """Record that `proc` has ended, with the code the loop read. A child still
        running is not an end."""
        pid = getattr(proc, "pid", None)
        code = getattr(proc, "returncode", None)
        if isinstance(pid, int) and code is not None:
            _procreg.get_registry().end(pid, code)

    async def _wait_healthy(self) -> None:
        deadline = time.monotonic() + float(self.config["start_timeout_s"])
        while time.monotonic() < deadline:
            if self._proc and self._proc.returncode is not None:
                self._end_child(self._proc)
                raise _build_fault(LlamaServerError(
                    f"{self.ENGINE}[{self.alias}] exited with {self._proc.returncode} before "
                    f"becoming healthy",
                    self.tail_log(),
                ))
            healthy = await self._health_ok()
            _reraise_a_swallowed_cancel()
            if healthy:
                return
            await asyncio.sleep(0.5)
        raise _build_fault(LlamaServerError(
            f"{self.ENGINE}[{self.alias}] did not become healthy within "
            f"{self.config['start_timeout_s']}s",
            self.tail_log(),
        ))

    async def _health_ok(self) -> bool:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"http://127.0.0.1:{self.port}/health")
                return resp.status_code == 200
        except Exception:
            return False

    async def _get(self, path: str) -> Any:
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"http://127.0.0.1:{self.port}{path}")
            resp.raise_for_status()
            return resp.json()

    @on_the_owner_loop
    async def slots(self) -> Dict[str, Any]:
        """Live slot occupancy, read through without interpretation."""
        if not self.port:
            raise LlamaServerError(f"{self.ENGINE}[{self.alias}] is not running")
        return await self._get("/slots")

    def _read_tail(self, window: int = 65536, path: Optional[Path] = None) -> Optional[Tuple[bytes, int]]:
        """(the last `window` bytes, the absolute offset they start at) of `path`, else `_log_path`.

        Bytes rather than text: one of the two readers remembers where it
        stopped, and that position has to mean the same thing as the seek.
        """
        try:
            with open(path if path is not None else self._log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                start = max(0, size - window)
                f.seek(start)
                return f.read(), start
        except OSError:
            return None

    _SCAN_CHUNK = 8 * 1024 * 1024

    def _read_from(self, offset: int) -> Optional[Tuple[bytes, int]]:
        """(bytes from `offset` forward, the offset they start at).

        Forward from the cursor, not backward from EOF. A tail read loses every
        refusal a busy window has already pushed out of it — measured: a refusal
        with 70 KiB of log after it was reported as nothing, and stayed nothing,
        which is exactly the noisy start this mechanism exists for. A read is
        capped, and the cursor stops short of the cap so the next call picks up
        a match that straddled the boundary.
        """
        try:
            with open(self._log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                start = 0 if offset > size else max(0, offset)
                f.seek(start)
                return f.read(self._SCAN_CHUNK), start
        except OSError:
            return None

    def prime_restore_scan(self) -> None:
        """Watch from here on. Called at launch, so the previous child's lines
        in this append-only file are never reported as this one's."""
        try:
            self._restore_scan_offset = self._log_path.stat().st_size
        except OSError:
            self._restore_scan_offset = 0
        self._reported_refusals = set()

    def new_restore_refusals(self) -> List[Dict[str, Any]]:
        """Restore refusals appended since the last scan, oldest first.

        The engine logs a prompt-cache load only when it FAILS, so this is the
        one place the host cache is visible at all. Keyed by the anchor line's
        absolute offset: the window moves forward, the offset does not go back.
        """
        if self._restore_scan_offset is None:
            self.prime_restore_scan()
            return []
        already = self._reported_refusals
        read = self._read_from(self._restore_scan_offset)
        if read is None:
            return []
        data, start = read
        end = start + len(data)
        if start < self._restore_scan_offset:
            # The file shrank — rotated or truncated under us. What we counted
            # is gone; watch what is there now, including its first byte.
            self._restore_scan_offset = start
        out: List[Dict[str, Any]] = []
        for m in _RESTORE_CELLS_RE.finditer(data):
            offset = start + m.start()
            if offset < self._restore_scan_offset or offset in already:
                continue
            block = data[m.end():m.end() + _RESTORE_BLOCK_BYTES]
            size_m = _RESTORE_SIZE_RE.search(block)
            slot_m = _RESTORE_SLOT_RE.search(block)
            out.append({
                "cells": int(m.group(1)),
                "bytes": int(size_m.group(1)) if size_m else None,
                "slot": int(slot_m.group(1)) if slot_m else None,
                "offset": offset,
            })
        # To the end of what was read, never to the last hit: a cursor that stops
        # at the last refusal re-reads the same window for ever and loses the
        # event once the window has moved past it.
        capped = len(data) == self._SCAN_CHUNK
        self._restore_scan_offset = max(
            self._restore_scan_offset,
            end - _RESTORE_BLOCK_BYTES if capped else end,
        )
        cursor = self._restore_scan_offset
        self._reported_refusals = {
            r["offset"] for r in list(out) + [{"offset": o} for o in already]
            if r["offset"] >= cursor
        }
        return out

    def log_restore_refusals(self) -> int:
        """Say what the child said, with the arithmetic it does not carry."""
        refusals = self.new_restore_refusals()
        for refusal in refusals:
            logger.warning(
                "llama-server[%s]: %s",
                self.alias, format_restore_refusal(refusal, int(self.config["n_ctx"])),
            )
        return len(refusals)

    def tail_log(self, n: int = 12) -> List[str]:
        try:
            with open(self._log_path, "rb") as f:
                lines = f.read().decode("utf-8", errors="replace").splitlines()
            return lines[-n:]
        except OSError:
            return []

    def supersedes(self, drain_task: Optional["asyncio.Task"]) -> None:
        """Record the drain of the child this supervisor replaces."""
        self._predecessor = drain_task

    def waiting_in_the_card_queue(self) -> int:
        """How many requests stand in the card queue for this alias, whoever's supervisor they
        asked: the queue is keyed by alias (rule 14)."""
        return sum(len(place.requests) for place in _CARD_QUEUE if place.alias == self.alias)

    def superseded_by(self, successor: "LlamaServerSupervisor") -> None:
        """A settings save put `successor` in this supervisor's place under the same alias, and
        the provider that did it calls this in the same stretch as `supersedes`. From here a
        request that has not started on this supervisor goes on under the successor (see
        `ensure_running`); a call in flight finishes here, and the drain stops the child after.
        Said once, because without it a save that retires a supervisor with no child yet left
        no line at all (2026-11-10, a turn refused with 'is draining')."""
        self._successor = successor
        waiting = self.waiting_in_the_card_queue()
        logger.info(
            "%s[%s]: replaced by a settings save while %s; %d request(s) waiting for the card "
            "go on under the successor, in the place they hold",
            self.ENGINE, self.alias,
            "its child is up" if self.props is not None else "no child of it is up",
            waiting,
        )

    def _successor_in_the_end(self) -> Optional["LlamaServerSupervisor"]:
        """The last supervisor of the chain of settings saves, or None for one never replaced."""
        successor = self._successor
        while successor is not None and successor._successor is not None:
            successor = successor._successor
        return successor

    def _passes_its_calls_to(self, successor: "LlamaServerSupervisor", keeps_its_place: bool) -> None:
        self._passed_on_to = successor
        logger.info(
            "%s[%s]: a request that had not started here goes on under the supervisor that replaced "
            "this one (%s)", self.ENGINE, self.alias,
            "in its place in the card queue" if keeps_its_place else "asking afresh",
        )

    def where_calls_go(self) -> "LlamaServerSupervisor":
        """This supervisor, or the one a request of it was passed on to: what a provider holding
        this one points at after its `ensure_running` returned."""
        sup = self
        while sup._passed_on_to is not None:
            sup = sup._passed_on_to
        return sup

    async def _await_predecessor(self) -> None:
        """Do not start until the superseded child has actually let go.

        Without this, draining the old child only trades one failure for
        another: the old one keeps its ~25 GB while a call that arrives during
        the drain starts a second child on a card that cannot hold both.

        The wait re-checks itself, because the world moves while it waits. Two
        saves inside one turn make this supervisor a predecessor in its turn:
        it is retired and set draining while it is still queued behind the child
        it was replacing. Reading `_draining` once before the wait — which is
        what `ensure_running` does — cannot see that, and the supervisor would
        wake up and start a child nobody wants, on a card that by then holds
        another. A second predecessor arriving during the wait is the same
        story from the other side, and the loop covers both.

        `wait`, and the handle kept until the drain is done: a cancelled waiter
        must neither cancel the drain nor leave the next start nothing to wait on.
        """
        while True:
            task = self._predecessor
            if task is None or task.done():
                if self._predecessor is task:
                    self._predecessor = None
                break
            logger.info(
                "%s[%s]: waiting for the superseded child to finish its "
                "in-flight work and release the card before starting",
                self.ENGINE, self.alias,
            )
            await asyncio.wait({task})
            if self._predecessor is task:
                self._predecessor = None
            if task.cancelled():
                raise asyncio.CancelledError()
            exc = task.exception()
            if exc is not None:  # a failed drain must not block the successor
                logger.warning(
                    "%s[%s]: the superseded child's drain ended badly (%s); "
                    "starting anyway", self.ENGINE, self.alias, exc,
                )
            if self._draining:
                raise LlamaServerError(
                    f"{self.ENGINE}[{self.alias}] was itself superseded while waiting "
                    "for its predecessor; refusing to start a child nobody holds"
                )

    # --- KV snapshots (ADR-044, amendment 2026-11-13) -------------------------
    # The `_kv_*` hooks, `_slot_action` and `_expected_stop_s` are what a subclass overrides.
    # Index and folder I/O runs in a thread: a slow or unplugged disk must not hold the loop.

    def _kv_folder(self) -> Optional[Path]:
        value = self.config.get("slot_save_path")
        return Path(value) if isinstance(value, str) and value.strip() else None

    def _kv_folder_off_this_launch(self) -> bool:
        """Saving is off this launch: the folder's parent is missing (an unplugged disk)."""
        return bool(getattr(self, "_kv_folder_off", False))

    def _kv_ram_keeps_the_outgoing(self) -> bool:
        """The engine's RAM keeps the outgoing conversation at a switch, so a switch save spares
        nothing (ADR-044, amendments of 2026-11-18). llama-server: a host cache, on unless
        `cache_ram_mib` is 0 (unset is the engine's own default, on)."""
        return self.config.get("cache_ram_mib") != 0

    def _kv_expected_identity(self) -> Dict[str, Any]:
        """What a snapshot of this alias must match before the launch; a key left out is not
        compared. Cache types are known here only when configured: auto picks its rung at the
        launch, and the engine refuses a mismatch at the restore."""
        c = self.config
        identity: Dict[str, Any] = {
            "gguf_path": str(c.get("gguf_path")),
            "mmproj": str(c["mmproj"]) if c.get("mmproj") else None,
            "n_ctx": c.get("n_ctx"),
        }
        for key in ("cache_type_k", "cache_type_v"):
            if c.get(key):
                identity[key] = str(c[key])
        if self._pin_root is not None:
            identity["engine_version"] = self._pin_root.parent.name
        return identity

    def _kv_entry_identity(self) -> Dict[str, Any]:
        """What a snapshot is saved with: the expected identity and the cache types launched."""
        return {**self._kv_expected_identity(), **self._kv_cache_types}

    def _expected_stop_s(self) -> float:
        """The stop still to come after a save: the last measured, else the stop's own ask."""
        return self._last_stop_s if self._last_stop_s is not None else _STOP_CHILD_GRACE_S

    def _prepare_kv_snapshots(self) -> None:
        """Once per launch, before the command: the folder made, or off for a missing parent;
        the pre-launch sweep; the folder registered. Blocking disk work: `_launch` runs it in a
        thread. A subclass needing it earlier calls it first, and `_launch` skips it then."""
        if self._kv_prepared:
            return
        self._kv_prepared = True
        self._kv_folder_off = False
        _kv.launch_began(self.alias)
        folder = self._kv_folder()
        if folder is None:
            _kv.unregister_folder(self.alias)
            return
        try:
            missing = _kv.prepare_folder(folder)
        except OSError as exc:
            raise LlamaServerError(
                f"{self.ENGINE}[{self.alias}]: cannot create the KV snapshots folder "
                f"slot_save_path {folder}: {exc}"
            ) from exc
        cap = _kv.cap_bytes_of(self.config)
        _kv.register_folder(self.alias, folder, cap_bytes=cap)
        if missing:
            self._kv_folder_off = True
            _kv.suspend(self.alias, missing)
            logger.warning(
                "%s[%s]: KV snapshots off this launch: %s (%s has no parent folder); "
                "the engine starts without saving", self.ENGINE, self.alias, missing, folder,
            )
            return
        _kv.sweep(folder, alias=self.alias, now=time.time(),
                  expected=self._kv_expected_identity(), cap_bytes=cap)

    async def _kv_slot_to_save(self) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        """(slot, tokens, why not): the one slot holding tokens. (None, None, None) when none
        does; more than one cannot be told apart, so nothing is saved."""
        try:
            slots = await self.slots()
        except Exception as exc:
            return None, None, f"the slots could not be read ({exc})"
        if isinstance(slots, dict):
            slots = slots.get("slots") or []
        live = []
        for slot in slots or []:
            try:
                tokens = int(slot.get("n_prompt_tokens") or 0)
                slot_id = int(slot.get("id", 0))
            except (AttributeError, TypeError, ValueError):
                continue
            if tokens > 0:
                live.append((slot_id, tokens))
        if not live:
            return None, None, None
        if len(live) > 1:
            return None, None, f"{len(live)} slots are occupied, so which is whose cannot be told"
        return live[0][0], live[0][1], None

    async def _slot_action(self, slot: int, action: str, filename: str,
                           timeout: float) -> Tuple[Optional[int], Any]:
        """`POST /slots/{slot}?action=…` with a JSON body (Content-Type application/json, no
        Origin); (status, body). A transport error raises."""
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"http://127.0.0.1:{self.port}/slots/{slot}",
                                     params={"action": action}, json={"filename": filename})
        try:
            body = resp.json()
        except ValueError:
            body = resp.text
        return resp.status_code, body

    async def _kv_cold_rate(self, tokens: int) -> Tuple[Optional[float], Optional[int]]:
        """(rate, ledger rows it rests on): this alias's cold prefill rate at this length from
        the last 30 days of the usage ledger, read in a thread; (None, None) when unreadable.
        A bare rate from an override is accepted too, with its rows unknown."""
        from datetime import datetime, timedelta, timezone

        from .. import node_ledger

        def read() -> Tuple[Optional[float], Optional[int]]:
            rows = node_ledger.default_ledger().rows_since(datetime.now(timezone.utc) - timedelta(days=30))
            detail = getattr(_kv, "cold_rate_detail", None)
            if detail is not None:
                got = detail(rows, self.alias, tokens)
                if got["bucket"] is not None:
                    # Read by the decision line beside this call; unset when a stub stands in.
                    self._kv_cold_source = f"{got['bucket']}{' extrapolated' if got['extrapolated'] else ''}"
                return got["rate"], got["rows"]
            with_rows = getattr(_kv, "cold_rate_with_rows", None)
            if with_rows is not None:
                return with_rows(rows, self.alias, tokens)
            return _kv.cold_rate_at(rows, self.alias, tokens), None

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            logger.info("%s[%s]: cold prefill rate unreadable (%s)", self.ENGINE, self.alias, exc)
            return None, None

    def _kv_skip(self, reason: str, ms: Optional[int] = None) -> Dict[str, Any]:
        logger.info("%s[%s]: live conversation not saved%s: %s", self.ENGINE, self.alias,
                    _kv_at_words(), reason)
        outcome = _kv_outcome(_KV_SKIPPED, reason, None, ms)
        _kv.note_save(self.alias, outcome)
        return outcome

    def _why_not_this_record(self, record: Optional[Dict[str, Any]]) -> Optional[str]:
        """Why the last call's record does not let the live slot be saved; None when it does."""
        if record is None:
            return "no call is recorded on this alias"
        kind = record.get("caller_kind")
        if kind in ("peer", "gateway"):
            who = (f"a peer's (node {record.get('peer_id')})" if kind == "peer" else "a gateway client's")
            after = ("; the owner conversation live before it is not saved either"
                     if self.DROPS_PARKED_ON_STOP else "")
            return f"the last call was {who}{after}"
        if not _kv.is_owner_kind(kind) or not record.get("conversation_id"):
            return "the last call named no conversation"
        clearable = getattr(_kv, "is_clearable", None)
        if clearable is not None and not clearable(record["conversation_id"]):
            return "no conversation monitor can clear it (a task turn)"
        if not record.get("prefix_sha256"):
            return "no prefix recorded"
        if kind == _kv.OWNER_CHAT_KIND:
            # The owner's chat sends one rebuilt prompt, so its prefix never matches the next turn;
            # slice 1 saves agents' conversations, whose later turns extend the earlier messages.
            # The prefix is the turn base now, still 1 for that one message; agents never reach here.
            if record.get("prefix_messages") == 1:
                return "single-prompt call: no stable prefix"
            return "the owner's own chat is not saved in slice 1"
        return None

    async def _save_live_conversation(self, save_by: Optional[float], own_slots: int = 0,
                                      after_s: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """The live conversation to a KV snapshot, before the stop or at a switch. None when
        saving is off or nothing is live; else the outcome. The bound comes first, and
        everything after it, reads included, runs inside it. `own_slots`: call slots in
        flight that are the save's own (a switch save holds the hook's one). `after_s`: what
        must stay free before `save_by` after the save; left out, the stop still to come."""
        folder = self._kv_folder()
        if folder is None:
            return None
        alias = self.alias
        self._kv_save_tokens = self._kv_save_estimate_s = None  # read by `_kv_say_evicted_unsaved`
        if self._kv_folder_off_this_launch():
            logger.info("%s[%s]: live conversation not saved%s: off this launch: %s",
                        self.ENGINE, alias, _kv_at_words(), _kv.off_reason(alias) or _kv.FOLDER_MISSING)
            return None
        if _procreg.get_registry().stopping:
            return self._kv_skip("the backend is stopping")
        if self._in_flight > own_slots:
            return self._kv_skip(f"{self._in_flight - own_slots} call(s) still in flight{self._kv_in_the_engine()}")
        proc = self._proc
        if proc is None or proc.returncode is not None or not self.port:
            return None
        bound = _kv.save_bound(_swap_clock(), save_by, self._expected_stop_s() if after_s is None else after_s,
                               ceiling=_kv.KV_SNAPSHOT_WRITE_CEILING_S)
        if bound <= 0:
            return self._kv_skip("no time left before the incoming request's deadline" if after_s is not None
                                 else "no time left before the request's stop bound")
        began = time.monotonic()
        try:
            return await asyncio.wait_for(self._kv_save_within(folder, began + bound, own_slots),
                                          timeout=bound)
        except asyncio.TimeoutError:
            return self._kv_not_saved(_kv.FAILED, None, int((time.monotonic() - began) * 1000),
                                      f"the save ran past its bound of {bound:.1f} s")

    async def _kv_save_within(self, folder: Path, deadline: float,
                              own_slots: int = 0) -> Optional[Dict[str, Any]]:
        """The save step under the bound: `deadline` is on `time.monotonic`. Right before the save's
        request, with no await between, the slot is asked again: no other call in flight and the
        record unchanged, or the slot may hold another call's prompt."""
        alias = self.alias
        at_a_switch = _KV_AT_A_SWITCH.get() is not None
        slot, tokens, why_not = await self._kv_slot_to_save()
        self._kv_save_tokens = tokens
        if slot is None:
            if why_not is None and at_a_switch:
                why_not = "no slot holds tokens"  # one line per switch
            return None if why_not is None else self._kv_skip(why_not)
        record = _kv.engine_call_of(alias)
        reason = (self._kv_restore_since(record) or self._kv_sent_before_this_launch(record)
                  or self._why_not_this_record(record))
        if reason is not None:
            return self._kv_skip(reason)
        callers = _callers_in_their_window(alias)
        if callers:
            return self._kv_skip(f"caller(s) {', '.join(callers)} still inside their window")
        if _kv.is_cleared(record.get("conversation_id")):
            return self._kv_skip("the conversation was cleared since its last call")
        off = _kv.off_reason(alias)
        if off:
            return self._kv_skip(f"suspended for this launch: {off}")
        if not tokens:
            return self._kv_skip("size unknown")
        if at_a_switch:
            held = await asyncio.to_thread(
                _kv.lookup, folder, alias=alias, agent_id=record.get("agent_id"),
                conversation_id=record.get("conversation_id"), now=time.time())
            # The index already holds this slot: the engine's count at that save and the prefix.
            if (held is not None and held.get("n_saved") == tokens
                    and held.get("prefix_sha256") == record.get("prefix_sha256")):
                return self._kv_skip(f"already saved: the index holds this slot ({tokens} tokens, "
                                     f"file {held.get('file')})")
        sizes = await asyncio.to_thread(_kv.alias_sizes, folder, alias, self.PROCESS_LAUNCHER,
                                        agent_id=record.get("agent_id"),
                                        conversation_id=record.get("conversation_id"))
        rates = await asyncio.to_thread(_kv.folder_rates, folder)
        estimate = _kv.estimate_bytes(tokens, sizes["floor_bytes"], sizes["bytes_per_token"],
                                      sizes.get("checkpoint_bytes", 0.0))
        self._kv_cold_source = None
        got = await self._kv_cold_rate(tokens)
        cold, rows = got if isinstance(got, tuple) else (got, None)
        source = getattr(self, "_kv_cold_source", None)
        worth, words = _kv.worth_saving(tokens, rates, sizes, cold)
        skip = None if worth else words
        if skip is None and await asyncio.to_thread(_kv.disk_short, folder, estimate):
            skip = f"disk short: about {estimate} bytes needed"
        left = deadline - time.monotonic()
        est_s = _kv.estimate_save_s(estimate, rates)
        self._kv_save_estimate_s = est_s
        if skip is None and est_s is not None and est_s > left:
            skip = f"estimate over the bound: ~{est_s:.1f} s against {left:.1f} s left"
        # How thin the threshold is: deep conversations may rest on a row or two. At a switch the
        # line also names both keys and the read rate, since the incoming call waits for it.
        logger.info(
            "%s[%s]: KV snapshot decision%s: %d tokens, estimate %d bytes in %s s, cold rate %s tok/s "
            "on %s ledger rows%s%s, %.1f s of the bound left: %s%s", self.ENGINE, self.alias, _kv_at_words(),
            tokens, estimate,
            "unknown" if est_s is None else f"{est_s:.1f}", "unknown" if cold is None else f"{cold:.0f}",
            "unknown" if rows is None else rows, f" (bucket {source})" if source else "",
            f", {_kv_read_rate_words(rates)}" if at_a_switch else "",
            left, skip or f"saving ({words})", _kv_incoming_words() if at_a_switch else "",
        )
        if skip is not None:
            return self._kv_skip(skip)
        if self._in_flight > own_slots:
            return self._kv_skip(f"another call reached the engine during the save's checks{self._kv_in_the_engine()}")
        if (_kv.engine_call_of(alias) or {}).get("sent") != record.get("sent"):
            return self._kv_skip("another call was sent during the save's checks")
        return await self._kv_write(folder, slot, tokens, record, max(left, 0.001))

    @staticmethod
    def _kv_rename(folder: Path, staging: str, final: str) -> int:
        """Staging to final in the same folder, retried while Windows holds the file; its size."""
        for attempt in range(5):
            try:
                os.replace(folder / staging, folder / final)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
        return (folder / final).stat().st_size

    async def _kv_write(self, folder: Path, slot: int, tokens: int, record: Dict[str, Any],
                        left: float) -> Dict[str, Any]:
        """The save call under a staging name, renamed and indexed after a 200. A staging file
        is removed however the step ends, a cancellation by the bound included."""
        alias = self.alias
        conversation = record.get("conversation_id")
        staging, final = _kv.new_snapshot_names(folder)
        began = time.monotonic()
        renamed = False
        try:
            try:
                status, body = await self._slot_action(slot, "save", staging, left)
            except Exception as exc:
                status, body = None, f"{type(exc).__name__}: {exc}"
            ms = int((time.monotonic() - began) * 1000)
            kind = _kv.classify_save(status, body, engine=self.PROCESS_LAUNCHER)
            if kind != _kv.SAVED:
                return self._kv_not_saved(kind, status, ms, body=body)
            # A call let in while the request was on its way: the file may hold its prompt. Not
            # renamed, so the `finally` below deletes it. Strata's count is the record's, not the slot's.
            answered = body.get("n_saved") if isinstance(body, dict) else None
            if (_kv.engine_call_of(alias) or {}).get("sent") != record.get("sent"):
                return self._kv_skip("another call was sent during the save; the file is deleted", ms)
            if (self.ENGINE == LlamaServerSupervisor.ENGINE and isinstance(answered, int)
                    and not isinstance(answered, bool) and answered != tokens):
                return self._kv_skip(f"the engine saved {answered} tokens where the checks measured {tokens}; "
                                     "the file is deleted", ms)
            try:
                nbytes = await asyncio.to_thread(self._kv_rename, folder, staging, final)
            except OSError as exc:
                return self._kv_not_saved(_kv.FAILED, None, ms, f"the file could not be renamed ({exc})")
            renamed = True
        finally:
            if not renamed:
                try:
                    (folder / staging).unlink()
                except OSError:
                    pass  # absent, or still held by the engine: the sweep removes it
            _kv.release_staging(folder, staging)
        if _kv.is_cleared(conversation):
            return await self._kv_cleared_during_the_save(folder, final, ms, indexed=False)
        n_saved = body.get("n_saved") if isinstance(body, dict) else None
        entry = _kv.new_entry(
            file=final, alias=alias, engine=self.PROCESS_LAUNCHER,
            identity=self._kv_entry_identity(), record=record,
            n_saved=n_saved if isinstance(n_saved, int) and not isinstance(n_saved, bool) else tokens,
            nbytes=nbytes, save_ms=ms, now=time.time(), ttl_s=_kv.ttl_s_of(self.config),
        )
        cap = _kv.cap_bytes_of(self.config)
        count, ck_bytes = self._kv_engine_checkpoints(staging) or (None, None)
        if not await asyncio.to_thread(_kv.add_entry, folder, entry, cap_bytes=cap,
                                       checkpoint_count=count, checkpoint_bytes=ck_bytes):
            return self._kv_not_saved(_kv.FAILED, None, ms,
                                      f"the file ({nbytes} bytes) alone exceeds the cap of {cap} bytes")
        if _kv.is_cleared(conversation):  # cleared while the entry was being written
            return await self._kv_cleared_during_the_save(folder, final, ms, indexed=True)
        logger.info(
            "%s[%s]: live conversation (agent %s, conversation %s) in slot %s saved %d bytes in %d ms, "
            "%s tokens", self.ENGINE, alias, record.get("agent_id"), conversation,
            slot, nbytes, ms, entry["n_saved"],
        )
        fingerprint = record.get("fingerprint")
        if fingerprint:
            try:
                logger.info("%s[%s]: KV snapshot prefix at save: agent %s conversation %s %s "
                            "calls_in_turn %s %s",
                            self.ENGINE, alias, record.get("agent_id"), conversation,
                            _kv.fingerprint_words(fingerprint), record.get("calls_in_turn") or "unknown",
                            self._kv_engine_checkpoints_words(staging))
            except Exception:
                logger.debug("KV snapshot prefix line not written", exc_info=True)
        outcome = _kv_outcome(_kv.SAVED, _kv.describe_outcome(_kv.SAVED), nbytes, ms)
        _kv.reset_storage_streak(alias)
        _kv.note_save(alias, outcome)
        return outcome

    def _kv_engine_save_line(self, staging: str, read_line: Any) -> Any:
        """`read_line(log text, staging)` over the engine's own log tails; the first not None."""
        for path in self._output_log_paths():
            read = self._read_tail(path=path)
            if read is None:
                continue
            found = read_line(read[0].decode("utf-8", errors="replace"), staging)
            if found is not None:
                return found
        return None

    def _kv_engine_checkpoints_words(self, staging: str) -> str:
        """How many checkpoints the engine wrote into `staging`, from its own log tail; a
        measurement only. Read in place, no await: the entry is already indexed."""
        return self._kv_engine_save_line(staging, _kv.engine_checkpoints_words) or "engine_checkpoints unknown"

    def _kv_engine_checkpoints(self, staging: str) -> Optional[Tuple[int, Optional[int]]]:
        """(count, bytes) of the checkpoints in `staging` for the size refit; None when unread."""
        try:
            return self._kv_engine_save_line(staging, _kv.engine_checkpoints_of)
        except Exception:
            logger.debug("KV snapshot checkpoints not read", exc_info=True)
            return None

    async def _kv_cleared_during_the_save(self, folder: Path, final: str, ms: int,
                                          indexed: bool) -> Dict[str, Any]:
        """The history was cleared while the engine wrote: the new file goes, unindexed."""
        if indexed:
            await asyncio.to_thread(_kv.remove_entry, folder, final, reason=_kv.CLEARED)
        else:
            try:
                await asyncio.to_thread((folder / final).unlink)
            except OSError:
                pass
        return self._kv_skip("the conversation was cleared during the save; its file is deleted", ms)

    def _kv_not_saved(self, kind: str, status: Optional[int], ms: Optional[int],
                      reason: Optional[str] = None, body: Any = None) -> Dict[str, Any]:
        """A tried save that did not land: logged in its own words; a refusal suspends saving
        for the launch, a request fault warns once per launch, a death is never a refusal."""
        alias = self.alias
        reason = reason or _kv.describe_outcome(kind, status, body)
        warn = kind == _kv.ENGINE_DIED
        if kind == _kv.FAILED and status == 507:
            if _kv.note_storage_refusal(alias) >= _kv.STORAGE_REFUSALS_TO_SUSPEND:
                _kv.suspend(alias, _kv.STORAGE_REFUSED_SAVES)
                warn = _kv.first_this_launch(alias, _kv.STORAGE_REFUSED_SAVES)
                reason = f"{reason}; saving is off for this launch"
        else:
            _kv.reset_storage_streak(alias)
        if kind == _kv.ENGINE_REFUSES:
            _kv.suspend(alias, _kv.ENGINE_REFUSES_SAVES)
            warn = _kv.first_this_launch(alias, _kv.ENGINE_REFUSES)
            reason = f"{reason}; saving is off for this launch"
        elif kind == _kv.TRANSPORT:
            warn = _kv.first_this_launch(alias, f"{kind}:{status}")
        (logger.warning if warn else logger.info)(
            "%s[%s]: live conversation not saved: %s", self.ENGINE, alias, reason)
        outcome = _kv_outcome(kind, reason, None, ms)
        _kv.note_save(alias, outcome)
        return outcome

    async def _restore_kv_snapshot(self, entry: Dict[str, Any], *,
                                   timeout: Optional[float] = None) -> Dict[str, Any]:
        """Restore `entry` into slot 0 and settle its file by the status: refused or missing is
        dropped, anything else kept (no_room too: the provider decides). The caller gates (empty
        engine, the call's own conversation, prefix); a call slot it holds is no bar.
        Returns {"outcome", "bytes", "ms", "reason"} with `classify_restore`'s kinds."""
        folder, name = self._kv_folder(), entry.get("file")
        if folder is None or not name:
            logger.info("%s[%s]: KV snapshot of conversation %s (agent %s) not restored: no KV snapshots folder",
                        self.ENGINE, self.alias, entry.get("conversation_id"), entry.get("agent_id"))
            return _kv_outcome(_KV_SKIPPED, "no KV snapshots folder")
        if self._draining:
            logger.info("%s[%s]: KV snapshot not restored: the engine is draining", self.ENGINE, self.alias)
            return _kv_outcome(_KV_SKIPPED, "the engine is draining")
        nbytes = entry.get("bytes")
        began = time.monotonic()
        try:
            status, body = await self._slot_action(
                0, "restore", name, timeout if timeout is not None else 2 * _kv.KV_SNAPSHOT_WRITE_CEILING_S)
        except asyncio.CancelledError as exc:
            # A BaseException, so the clause below never sees it: say it, mark it so the
            # provider does not say it twice, and let it through.
            logger.info("%s[%s]: KV snapshot restore of conversation %s (agent %s) cancelled; the file is kept",
                        self.ENGINE, self.alias, entry.get("conversation_id"), entry.get("agent_id"))
            exc.kv_restore_logged = True
            raise
        except Exception as exc:
            status, body = None, f"{type(exc).__name__}: {exc}"
        ms = int((time.monotonic() - began) * 1000)
        kind = _kv.classify_restore(status, body)
        short = (await self._kv_read_short(folder, name, body)
                 if kind == _kv.RESTORED and self.ENGINE == LlamaServerSupervisor.ENGINE else None)
        if short is not None:
            kind = _kv.FAILED  # a damaged file: the next request recomputes the whole prompt
            await asyncio.to_thread(_kv.remove_entry, folder, name, reason=short)
        elif kind == _kv.RESTORED:
            await asyncio.to_thread(_kv.note_restore_rate, folder, int(nbytes or 0), ms)
        elif kind in (_kv.REFUSED, _kv.MISSING):
            await asyncio.to_thread(_kv.remove_entry, folder, name, reason=kind)
        reason = f"{short}; deleted" if short is not None else _kv.describe_outcome(kind, status, body)
        warn = kind == _kv.TRANSPORT and _kv.first_this_launch(self.alias, f"restore {kind}:{status}")
        (logger.warning if warn else logger.info)(
            "%s[%s]: KV snapshot of conversation %s (agent %s) %s in %d ms, %s bytes",
            self.ENGINE, self.alias, entry.get("conversation_id"), entry.get("agent_id"), reason, ms, nbytes,
        )
        outcome = _kv_outcome(kind, reason, nbytes, ms)
        _kv.note_restore(self.alias, outcome)
        return outcome

    @staticmethod
    async def _kv_read_short(folder: Path, name: str, body: Any) -> Optional[str]:
        """Why a 200 restore did not take the whole file: llama-server answers 200 with the full
        count for a file cut inside its checkpoint appendix, and only `n_read` tells, below the
        file's size on disk. None when the answer names no `n_read` or the file cannot be read."""
        n_read = body.get("n_read") if isinstance(body, dict) else None
        if not isinstance(n_read, int) or isinstance(n_read, bool):
            return None
        try:
            size = await asyncio.to_thread(os.path.getsize, folder / name)
        except OSError:
            return None
        return f"the engine read {n_read} of the file's {size} bytes, a damaged file" if n_read < size else None

    # --- KV snapshots at a switch (plan 2026-11-17, slice 1; llama-server only) -------------

    @staticmethod
    def _kv_saves_at_a_switch(record: Optional[Dict[str, Any]], agent_id: Optional[str],
                              conversation_id: Optional[str]) -> bool:
        """The last sent call was an owner's with a conversation, and the incoming key differs."""
        return bool(record and _kv.is_owner_kind(record.get("caller_kind")) and record.get("conversation_id")
                    and (record.get("agent_id"), record.get("conversation_id")) != (agent_id, conversation_id))

    @staticmethod
    def _kv_restores_at_a_switch(record: Optional[Dict[str, Any]], caller_kind: Optional[str],
                                 agent_id: Optional[str], conversation_id: Optional[str],
                                 messages: Optional[List[Any]]) -> bool:
        """An owner's call of a conversation whose key differs from the last sent call, of any kind."""
        if not (_kv.is_owner_kind(caller_kind) and conversation_id and messages is not None):
            return False
        return record is None or (record.get("agent_id"), record.get("conversation_id")) != (agent_id, conversation_id)

    def _kv_not_restored_at_a_switch(self, agent_id: Optional[str], conversation_id: Optional[str],
                                     reason: str) -> None:
        logger.info("%s[%s]: KV snapshot of %s not restored%s: %s", self.ENGINE, self.alias,
                    _kv_key_words(agent_id, conversation_id), _kv_at_words(), reason)

    @on_the_owner_loop
    async def kv_at_a_switch(self, *, caller_kind: Optional[str], agent_id: Optional[str],
                             conversation_id: Optional[str], peer_id: Optional[str],
                             messages: Optional[List[Any]]) -> None:
        """Before an incoming call goes out: save the outgoing conversation's slot when the last
        sent call was another owner key's, then restore the incoming owner conversation's
        snapshot into slot 0. One switch at a time per alias (the lock); the save holds the
        hook's call slot to its end, the caller's cancellation included, so a drain waits for it.
        A peer's or gateway client's call never waits: it is logged and goes on. Where the
        engine's RAM keeps the outgoing conversation (`_kv_ram_keeps_the_outgoing`) nothing is
        saved. Never raises but a cancellation."""
        if self.ENGINE != LlamaServerSupervisor.ENGINE or self._kv_folder() is None:
            return
        # A peer's or a gateway client's call saves the outgoing owner conversation as an owner's call
        # does (ADR-044, amendment 2026-11-17, the slot queue, point 8): the slot queue handed it over.
        lock = self._kv_switch_lock
        await lock.acquire()
        slot_taken = False
        hand_over = False  # True: the shielded save releases the lock and the slot at its end

        def release(task: Optional["asyncio.Future"] = None) -> None:
            if task is not None and not task.cancelled() and task.exception() is not None:
                logger.warning("%s[%s]: the KV snapshot save at a switch failed after its caller left: %s",
                               self.ENGINE, self.alias, task.exception())
            if slot_taken:
                self._in_flight -= 1  # the hook's call slot, as `_Slot.__aexit__` gives it back
            lock.release()

        token = incoming_token = None
        try:
            # Read after the lock: a switch handled while this call waited changed what holds.
            record = _kv.engine_call_of(self.alias)
            lost = self._kv_restore_since(record)
            saves = self._kv_saves_at_a_switch(record, agent_id, conversation_id)
            restores = self._kv_restores_at_a_switch(record, caller_kind, agent_id, conversation_id, messages)
            # The record's own conversation while slot 0 holds something else: back from its file.
            returning = (lost is not None and not restores
                         and self._kv_restores_at_a_switch(None, caller_kind, agent_id, conversation_id, messages))
            # RAM keeps the outgoing conversation: no save, so the incoming call waits for no write.
            in_ram = saves and self._kv_ram_keeps_the_outgoing()
            if in_ram:
                saves = False
            if not (saves or restores or returning or in_ram):
                return
            token = _KV_AT_A_SWITCH.set(_kv_switch_words(record, caller_kind, agent_id, conversation_id, peer_id))
            if lost is not None:
                if not returning:
                    logger.info("%s[%s]: KV snapshot not saved or restored%s: %s",
                                self.ENGINE, self.alias, _kv_at_words(), lost)
                    return
                saves, restores = False, True
            if self._draining:
                logger.info("%s[%s]: KV snapshot not saved or restored%s: the engine is draining",
                            self.ENGINE, self.alias, _kv_at_words())
                return
            ram_words = None
            if in_ram:
                cache_ram = self.config.get("cache_ram_mib")
                ram_words = (f"the engine keeps it in RAM (host cache, cache_ram "
                             f"{'default' if cache_ram is None else cache_ram}); a stop writes it")
                if not (restores or returning):
                    logger.info("%s[%s]: KV snapshot decision%s: not saved at the switch: %s",
                                self.ENGINE, self.alias, _kv_at_words(), ram_words)
                    return
            self.call_slot()
            slot_taken = True
            save_by = self._kv_switch_save_by()
            left_s = save_by - _swap_clock() - _KV_SWITCH_DEADLINE_MARGIN_S  # for the peer's eviction line
            incoming = None
            if restores:
                # Estimated before the save, so the switch's one decision line names both waits.
                incoming = await self._kv_incoming_restore(agent_id, conversation_id)
                incoming_token = _KV_SWITCH_INCOMING.set({"words": incoming[2], "said": False})
            saved = None
            if saves:
                # Its own task, shielded: a cancelled caller leaves it writing, and it keeps the
                # call slot and the lock until it ends (`release`), so no stop cuts the write.
                task = asyncio.ensure_future(self._save_live_conversation(
                    save_by, own_slots=1, after_s=_KV_SWITCH_DEADLINE_MARGIN_S))
                try:
                    saved = await asyncio.shield(task)
                except asyncio.CancelledError:
                    if not task.done():
                        hand_over = True
                        task.add_done_callback(release)
                        logger.info("%s[%s]: the call waiting for the KV snapshot save%s was cancelled; "
                                    "the save goes on and a drain waits for it", self.ENGINE, self.alias,
                                    _kv_at_words())
                    raise
                except Exception as exc:
                    logger.warning("%s[%s]: the KV snapshot save%s failed (%s); the call goes on",
                                   self.ENGINE, self.alias, _kv_at_words(), exc, exc_info=True)
                    saved = _kv_outcome(_kv.FAILED, f"the save step failed: {exc}")
                    with contextlib.suppress(Exception):
                        _kv.note_save(self.alias, saved)
                if caller_kind == "peer":
                    try:
                        await self._kv_say_evicted_unsaved(saved, peer_id, record, left_s)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.debug("the eviction line was not written", exc_info=True)
            if not restores:
                return
            if saved is not None and saved.get("outcome") not in (_kv.SAVED, _KV_SKIPPED):
                self._kv_not_restored_at_a_switch(
                    agent_id, conversation_id,
                    f"the save of the outgoing conversation did not land ({saved.get('reason')}); kept")
                return
            if lost is not None:
                no_save = lost
            elif ram_words is not None:
                no_save = ram_words
            elif not saves:
                no_save = "the last sent call was no other owner conversation's"
            else:
                no_save = (saved or {}).get("reason") or "nothing to save"
            await self._kv_restore_at_a_switch(record, agent_id, conversation_id, messages,
                                               slot_holds_the_record=lost is None, incoming=incoming,
                                               no_save=no_save, save_by=save_by)
        finally:
            if incoming_token is not None:
                _KV_SWITCH_INCOMING.reset(incoming_token)
            if token is not None:
                _KV_AT_A_SWITCH.reset(token)
            if not hand_over:
                release()

    def _kv_switch_save_by(self) -> float:
        """The incoming request's deadline on `_swap_clock`, as `_QueuedRequest` fixes it: its hold's
        acceptance plus `swap_wait_s` (or the shorter `waiting_for_the_card_at_most`); a call with no
        hold on this alias is accepted now. A request with no time left gets the limit on waiting
        for a stop, as a late request does there."""
        now = _swap_clock()
        call = _SLOT_CALL.get()
        place = getattr(call, "place", None)
        if place is not None and place.kind == "peer" and place.deadline is not None:
            # A peer's own deadline, passed to the switch explicitly (the slot queue, point 8):
            # `swap_wait_s` from the switch says nothing about the peer.
            return place.deadline
        hold = _CARD_HOLD.get()
        accepted, wait_s = getattr(hold, "accepted_at", None), getattr(hold, "wait_s", None)
        if (hold is None or not getattr(hold, "live", False) or getattr(hold, "alias", None) != self.alias
                or not isinstance(accepted, (int, float)) or not isinstance(wait_s, (int, float))):
            accepted, wait_s = now, swap_policy()[1]
        limit = _CARD_WAIT_LIMIT.get()
        if limit is not None and limit[0] < wait_s:
            wait_s = limit[0]
        give_up_at = accepted + wait_s
        save_by = now + _STOP_WITH_NO_WAIT_LEFT_S if give_up_at <= now else give_up_at
        passed = getattr(call, "passed_at", None)
        if getattr(call, "waited", False) is True and isinstance(passed, (int, float)):
            # The wait for the slot does not eat the save (the slot queue, point 7): a call that waited
            # gets, from its grant, at least what a late request gets. One that did not keeps its own.
            save_by = max(save_by, passed + _STOP_WITH_NO_WAIT_LEFT_S)
        return save_by

    def _kv_sent_before_this_launch(self, record: Optional[Dict[str, Any]]) -> Optional[str]:
        """The reason a record does not name what this launch's slot holds: its call went to an
        earlier launch. llama-server only; Strata reads its own reload (`_kv_slot_to_save`)."""
        launched = self._kv_launched_mono
        if record is None or launched is None or self.ENGINE != LlamaServerSupervisor.ENGINE:
            return None
        sent_at = record.get("sent_mono")
        # One clock tick counts as after (Windows' monotonic clock ticks every ~16 ms).
        if isinstance(sent_at, (int, float)) and sent_at >= launched:
            return None
        return "the last call was sent to an earlier launch of the engine"

    async def _kv_incoming_restore(
        self, agent_id: Optional[str], conversation_id: Optional[str],
    ) -> Tuple[Optional[str], bool, str, Optional[float]]:
        """(file, worth restoring, words, restore seconds) of the incoming conversation's snapshot:
        its restore against a cold read of what it brings back, the save's read rate and cold rate path."""
        folder = self._kv_folder()
        entry = None if folder is None else await asyncio.to_thread(
            _kv.lookup, folder, alias=self.alias, agent_id=agent_id, conversation_id=conversation_id,
            now=time.time())
        if entry is None:
            return None, False, "incoming: no snapshot of this conversation in the index", None
        worth, words, restore_s = await self._kv_restore_estimate(folder, entry)
        return entry.get("file"), worth, f"incoming {words}", restore_s

    async def _kv_restore_estimate(self, folder: Path,
                                   entry: Dict[str, Any]) -> Tuple[bool, str, Optional[float]]:
        """Whether restoring `entry` beats a cold read of its `n_saved` tokens (the restore only;
        a save no longer compares, amendment of 2026-11-17); unknown rates try it."""
        tokens, nbytes = entry.get("n_saved"), entry.get("bytes")
        rates = await asyncio.to_thread(_kv.folder_rates, folder)
        read = _kv_restore_read_rate(rates)
        if read is None or not nbytes:
            return True, f"restore of {nbytes} bytes: read rate unknown, tried", None
        restore_s = nbytes / read
        cold = None
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
            got = await self._kv_cold_rate(tokens)
            cold = got[0] if isinstance(got, tuple) else got
        words = f"restore ~{restore_s:.1f} s of {tokens} tokens ({_kv_read_rate_words(rates)})"
        if not cold or cold <= 0:
            return True, f"{words}, threshold unknown", restore_s
        cold_s = tokens / float(cold)
        words = f"{words} against a cold read ~{cold_s:.1f} s"
        if restore_s < cold_s:
            return True, words, restore_s
        return False, f"below the size threshold: {words}", restore_s

    async def _kv_common_part(self, folder: Path, entry: Dict[str, Any],
                              messages: List[Any]) -> Optional[Tuple[bool, str]]:
        """(restore, words) for a snapshot whose turn base differs from the request's (ADR-044,
        amendment of 2026-11-17): restored when the estimated cold read of the leading whole
        messages it shares with the request takes longer than the estimated restore of the file,
        at the rates `_kv_restore_estimate` reads; unknown rates try it, as there. None on Strata
        (its reuse of a partial match is unmeasured), for an entry written before the per-message
        hashes, and with no message in common: the prefix check deletes the file as before."""
        if self.ENGINE != LlamaServerSupervisor.ENGINE:
            return None
        part = _kv.common_part(entry, messages)
        if part is None or part["messages"] <= 0 or part["tokens"] <= 0:
            return None
        tokens, nbytes = part["tokens"], entry.get("bytes")
        # The engine resumes at its last checkpoint at or below the common part, and checkpoints at user
        # messages stand at least `checkpoint_min_step` apart (llama.cpp's default 8192): words, not modelled.
        step = self.config.get("checkpoint_min_step")
        step = step if isinstance(step, int) and not isinstance(step, bool) and step >= 0 else 8192
        words = (f"{part['messages']} of {part['of']} messages common "
                 f"(~{tokens} of {part['n_saved']} tokens, estimate; the engine rounds down to a checkpoint, "
                 f"up to ~{step} tokens lower)")
        rates = await asyncio.to_thread(_kv.folder_rates, folder)
        read = _kv_restore_read_rate(rates)
        if read is None or not nbytes:
            return True, f"{words}, restore of {nbytes} bytes: read rate unknown, tried"
        restore_s = nbytes / read
        got = await self._kv_cold_rate(tokens)
        cold = got[0] if isinstance(got, tuple) else got
        words = f"{words}, restore ~{restore_s:.1f} s ({_kv_read_rate_words(rates)})"
        if not cold or cold <= 0:
            return True, f"{words}, threshold unknown, tried"
        cold_s = tokens / float(cold)
        return cold_s > restore_s, f"{words} against a cold read of the common part ~{cold_s:.1f} s"

    def _kv_slot_guard_protects_nothing(self) -> bool:
        """The slot queue, point 7: behind the slot queue the outgoing call's turn has ended, and with
        one slot and no host cache the incoming call overwrites slot 0 whether a restore lands or fails,
        so `_kv_why_the_slot_is_held` would only stop a return from restoring. Any other alias keeps it."""
        call = _SLOT_CALL.get()
        return (self.config.get("n_parallel") == 1 and self.config.get("cache_ram_mib") == 0
                and call is not None and call.line is not None)

    def _kv_in_the_engine(self) -> str:
        """Which call an in-flight guard found in the engine, as the last call sent names it (the slot
        queue, point 7): behind the slot queue a known case, not a defect."""
        record = _kv.engine_call_of(self.alias)
        if not record:
            return ""
        kind = record.get("caller_kind")
        if kind == "peer":
            who = f"a peer's call (node {record.get('peer_id')})"
        elif kind == "gateway":
            who = "a gateway client's call"
        elif kind is None:
            who = "a call with no conversation"
        else:
            owner = "an agent" if kind == "agent" else "the owner's chat"
            who = f"{owner} call ({_kv_key_words(record.get('agent_id'), record.get('conversation_id'))})"
        return f" (the last call sent: {who})"

    async def _kv_say_evicted_unsaved(self, saved: Optional[Dict[str, Any]], peer_id: Optional[str],
                                      record: Optional[Dict[str, Any]], left_s: float) -> None:
        """The slot queue, point 8: the save of the owner's conversation did not fit the peer's deadline
        ("estimate over the bound", "no time left", or cut at its bound), the peer's call goes out, and
        the conversation's next turn re-reads it. Other skips are not evictions and keep their lines."""
        reason = (saved or {}).get("reason") or ""
        outcome = (saved or {}).get("outcome")
        if outcome == _KV_SKIPPED and reason.startswith("estimate over the bound"):
            est = getattr(self, "_kv_save_estimate_s", None)
            what = f"~{est:.1f} s estimated" if isinstance(est, (int, float)) else "estimated over its bound"
        elif outcome == _KV_SKIPPED and reason.startswith("no time left"):
            what = "no time left"
        elif outcome == _kv.FAILED and reason.startswith("the save ran past its bound"):
            what = f"cut at {((saved or {}).get('ms') or 0) / 1000.0:.1f} s"
        else:
            return
        tokens = getattr(self, "_kv_save_tokens", None)
        if not tokens:
            _slot, tokens, _why = await self._kv_slot_to_save()
        rate = rows = None
        if tokens:
            got = await self._kv_cold_rate(tokens)
            rate, rows = got if isinstance(got, tuple) else (got, None)
        cold = (f"~{tokens / rate:.1f} s cold at {rate:.0f} tok/s" if tokens and rate and rate > 0
                else "cold rate unknown")
        logger.info(
            "%s[%s]: KV snapshot of %s evicted unsaved by peer %s: the save (%s) does not fit the peer's "
            "deadline (%.1f s left); re-reading it costs %s tokens (%s on %s ledger rows)",
            self.ENGINE, self.alias, _kv_key_words((record or {}).get("agent_id"), (record or {}).get("conversation_id")),
            peer_id, what, max(left_s, 0.0), tokens or "unknown", cold, "unknown" if rows is None else rows,
        )

    def _kv_restore_since(self, record: Optional[Dict[str, Any]]) -> Optional[str]:
        """Why slot 0 no longer holds `record`'s call (a switch restore was tried after it), or None."""
        held = self._kv_restored_after_sent
        sent = record.get("sent") if record else 0
        return held[1] if held is not None and held[0] == sent else None

    async def _kv_why_the_slot_is_held(self, folder: Path, record: Optional[Dict[str, Any]],
                                       slot: int, tokens: Optional[int]) -> Optional[str]:
        """Why a restore into slot 0 may not go ahead while `slot` holds tokens: a conversation no
        snapshot holds, a peer's or gateway client's call, or tokens no call of this launch names.
        Asked for any slot: on b12110 a failed restore empties only its target slot under
        `--kv-unified` (measured 2026-11-17, P5), kept as a guard for other builds. None for a background call's prompt, which nothing
        resumes, and for a slot the index already holds (count and prefix)."""
        kind = record.get("caller_kind") if record else None
        if record is None or self._kv_sent_before_this_launch(record):
            return f"slot {slot} holds {tokens} tokens that no call of this launch names"
        if kind is None:
            return None
        if kind in ("peer", "gateway"):
            return (f"slot {slot} holds {'a peer' if kind == 'peer' else 'a gateway client'}'s call, "
                    "which a failed restore could wipe")
        if record.get("conversation_id"):
            held = await asyncio.to_thread(_kv.lookup, folder, alias=self.alias, agent_id=record.get("agent_id"),
                                           conversation_id=record.get("conversation_id"), now=time.time())
            if (held is not None and held.get("n_saved") == tokens
                    and held.get("prefix_sha256") == record.get("prefix_sha256")):
                return None
        return f"slot {slot} holds the outgoing call's {tokens} tokens, which no snapshot holds"

    async def _kv_restore_at_a_switch(self, record: Optional[Dict[str, Any]], agent_id: Optional[str],
                                      conversation_id: str, messages: List[Any], *,
                                      slot_holds_the_record: bool = True,
                                      incoming: Optional[Tuple[Optional[str], bool, str, Optional[float]]] = None,
                                      no_save: Optional[str] = None, save_by: Optional[float] = None) -> None:
        """The incoming owner conversation's snapshot into slot 0, inside the hook's call slot and
        after the outgoing save ended, and only when slot 0 is empty, another slot is the occupied
        one, or the index holds what slot 0 holds. Kept on any refusal: the engine's 400 cannot
        tell a bad file from no room, and a failed restore has wiped the slot anyway (raw-HTTP
        check, b12110, 2026-11-17). `slot_holds_the_record` False: an earlier switch restore left
        slot 0 holding a snapshot or nothing, both safe to replace. `save_by`: the incoming
        request's deadline (`_swap_clock`), which bounds the restore's wait."""
        alias, folder = self.alias, self._kv_folder()
        if folder is None or self._kv_folder_off_this_launch() or _kv.off_reason(alias) == _kv.FOLDER_MISSING:
            self._kv_not_restored_at_a_switch(agent_id, conversation_id, "the KV snapshots folder is off this launch")
            return
        entry = await asyncio.to_thread(_kv.lookup, folder, alias=alias, agent_id=agent_id,
                                        conversation_id=conversation_id, now=time.time())
        name = entry.get("file") if entry else None
        restore_s = None
        if entry is None:
            worth, words = False, "incoming: no snapshot of this conversation in the index"
        elif incoming is not None and incoming[0] == name:
            worth, words, restore_s = incoming[1], incoming[2], incoming[3]
        else:
            worth, words, restore_s = await self._kv_restore_estimate(folder, entry)
            words = f"incoming {words}"
        held = _KV_SWITCH_INCOMING.get()
        if not (held and held.get("said")):
            # The save said no decision line: this switch's one line, from here.
            logger.info("%s[%s]: KV snapshot decision%s: no save (%s); %s", self.ENGINE, alias,
                        _kv_at_words(), no_save or "nothing to save", words)
        if entry is None:
            self._kv_not_restored_at_a_switch(agent_id, conversation_id, "no snapshot of this conversation in the index")
            return
        if not worth:
            self._kv_not_restored_at_a_switch(agent_id, conversation_id, f"{words[len('incoming '):]}; {name} kept")
            return
        last = _kv.last_sent_of(alias, agent_id, conversation_id)
        # Saved from the key's last sent call: the same (sent, sent_mono), never the wall clock.
        from_the_last_call = last is not None and (entry.get("sent"), entry.get("sent_mono")) == tuple(last)
        if self.config.get("cache_ram_mib") != 0:
            # The host cache may hold a longer copy, and a restored slot that is a whole prefix of
            # the request is never compared with it (#28276). Safe when this launch never served the
            # key, or the snapshot was saved from its last sent call.
            launched = self._kv_launched_mono
            if last is not None and (launched is None or last[1] >= launched) and not from_the_last_call:
                why = ("after the call its snapshot was saved from" if entry.get("sent") is not None
                       else "and the snapshot does not name the call it was saved from")
                self._kv_not_restored_at_a_switch(
                    agent_id, conversation_id,
                    f"the host cache (cache_ram not 0) may hold a newer copy: this launch served the "
                    f"conversation {why}; {name} kept")
                return
        with contextlib.suppress(Exception):
            logger.info("%s[%s]: KV snapshot prefix at restore: agent %s conversation %s file %s saved_k %s %s",
                        self.ENGINE, alias, agent_id or "-", conversation_id, name, entry.get("prefix_messages"),
                        _kv.fingerprint_words(_kv.message_fingerprints(messages)))
        if not _kv.matches(entry, messages):
            part = await self._kv_common_part(folder, entry, messages)
            if part is not None:
                logger.info("%s[%s]: KV snapshot of %s partly matches%s: %s: %s", self.ENGINE, alias,
                            _kv_key_words(agent_id, conversation_id), _kv_at_words(), part[1],
                            "restoring" if part[0] else f"{name} deleted, the call runs cold")
            if part is None or not part[0]:
                await asyncio.to_thread(_kv.remove_entry, folder, name, reason=_KV_PREFIX_MISMATCH)
                if part is None:
                    self._kv_not_restored_at_a_switch(
                        agent_id, conversation_id,
                        f"the prefix moved since the save; {name} deleted, the call runs cold")
                _kv.note_restore(alias, _kv_outcome(_KV_PREFIX_MISMATCH, "prefix mismatch, deleted",
                                                    entry.get("bytes")))
                return
        slot, tokens, why_not = await self._kv_slot_to_save()
        if slot is None and why_not is not None:
            # Two occupied slots: slot 0 may hold a conversation nobody saved.
            self._kv_not_restored_at_a_switch(agent_id, conversation_id, f"{why_not}; {name} kept")
            return
        if slot is not None and slot_holds_the_record and not self._kv_slot_guard_protects_nothing():
            why = await self._kv_why_the_slot_is_held(folder, record, slot, tokens)
            if why is not None:
                self._kv_not_restored_at_a_switch(agent_id, conversation_id, f"{why}; {name} kept")
                return
        timeout = 2 * _kv.KV_SNAPSHOT_WRITE_CEILING_S
        if save_by is not None:
            left = save_by - _swap_clock() - _KV_SWITCH_DEADLINE_MARGIN_S
            if left <= 0 or (restore_s is not None and restore_s > left):
                self._kv_not_restored_at_a_switch(
                    agent_id, conversation_id,
                    f"restore ~{0.0 if restore_s is None else restore_s:.1f} s against {max(left, 0.0):.1f} s "
                    f"left before the incoming request's deadline; {name} kept")
                return
            timeout = min(timeout, left)
        # Synchronous from here to the restore's request.
        if self._draining or self._in_flight > 1 or (_kv.engine_call_of(alias) or {}).get("sent") != (record or {}).get("sent"):
            self._kv_not_restored_at_a_switch(
                agent_id, conversation_id,
                f"{'the engine began to stop' if self._draining else 'another call reached the engine first'}"
                f"{'' if self._draining else self._kv_in_the_engine()}; {name} kept")
            return
        before = self._kv_restored_after_sent
        sent = record.get("sent") if record else 0
        self._kv_restored_after_sent = (sent, _KV_SLOT_UNKNOWN)  # a cancel leaves it unknown
        answer = await self._restore_kv_snapshot(entry, timeout=timeout)
        outcome = answer.get("outcome") if isinstance(answer, dict) else None
        if outcome == _KV_SKIPPED:
            self._kv_restored_after_sent = before  # never sent: slot 0 is as it was
        elif outcome == _kv.RESTORED:
            # The record's own call, saved from it: slot 0 holds that call again.
            own = bool(record) and from_the_last_call and (record.get("sent"), record.get("sent_mono")) == tuple(last)
            self._kv_restored_after_sent = None if own else (sent, _KV_SLOT_RESTORED)
        elif outcome == _kv.NO_ROOM:
            self._kv_restored_after_sent = (sent, _KV_SLOT_WIPED)
        now = (_kv.engine_call_of(alias) or {}).get("sent")
        if now is not None and now != (record.get("sent") if record else None):
            # A call was sent while the restore was on its way: what its record's slot holds is unknown.
            self._kv_restored_after_sent = (now, _KV_SLOT_UNKNOWN)

    # --- the slot queue (ADR-044, amendment 2026-11-17) -------------------------------------------

    @on_the_owner_loop
    async def _take_the_slot(self) -> bool:
        """Wait in this alias's slot queue until this call may go into the engine (points 2 to 9), on
        the owner loop, after the card and before the last-call record and the switch (point 5). True
        when it may; False when it has the slot but the child went meanwhile: the caller asks
        `ensure_running` again and keeps the slot (point 4). The same on Strata, which saves nothing
        at the hand-over (`kv_at_a_switch` returns at once there)."""
        alias = self.alias
        line = _slot_line(alias)
        try:
            place = self._slot_place_of_this_call(line)
            if place is None:
                return True
            waited = False
            if place is line.holder:
                # The turn's next call waits for the one call going in between (points 6 and 8).
                while line.between is not None and line.between is not place and line.holder is place:
                    waited = True
                    await asyncio.sleep(_SWAP_POLL_S)
            elif place is line.between:
                pass
            elif not any(waiter is place for waiter in line.waiting) and _slot_is_free(line):
                _slot_takes(line, place)  # the slot is free and nobody waits: it passes at once
            else:
                waited = True
                await self._wait_in_the_slot_queue(line, place)
            call = _SLOT_CALL.get()
            if call is not None:
                call.waited = call.waited or waited
                if call.line is None:
                    call.line, call.alias = line, alias
                    line.unended += 1
                    if place is line.holder:
                        place.calls += 1
                call.place, call.passed_at = place, _swap_clock()
            return self._child_is_up()
        finally:
            _slot_line_drop_if_idle(alias)

    def _slot_place_of_this_call(self, line: _SlotLine) -> Optional[_SlotPlace]:
        """Which place this call goes as, read from the hold and not from the KV record's caller kind
        (point 3): the turn's own calls pass as its hold, a description, a pre-analysis and a tool
        thread carrying it included. Refuses a tool thread that outlived its turn and skips a named
        background call, each only while the slot is not free (points 2 and 3). None: a call that does
        not queue (made outside a provider's entry point, or with a grant for another alias)."""
        alias = self.alias
        hold = _CARD_HOLD.get()
        if _hold_stands_for_the_slot(hold, alias):
            for place in (line.holder, line.between, *line.waiting):
                if place is not None and place.hold is hold:
                    return place
            return _SlotPlace(_slot_kind_of(hold), hold=hold)
        place = _SLOT_GRANT.get()
        if place is None or place.ended:
            return None
        if place.alias is None:
            place.alias = alias
            peer = peer_being_served()
            if place.kind is None and peer is not None:
                place.kind, place.peer_id = "peer", peer
                place.deadline = _swap_clock() + _a_peers_slot_wait_s()
        elif place.alias != alias:
            return None
        if place is line.holder or place is line.between or any(waiter is place for waiter in line.waiting):
            return place
        if _slot_is_free(line):
            return place
        if hold is not None and getattr(hold, "live", True) is False:
            raise self._ended_request_refusal()  # it does not wait behind another conversation
        what = _BACKGROUND_CALL.get()
        if what is not None and place.kind is None:
            held_by = line.holder or line.between or _slot_order(line)[0]
            raise self._background_call_skipped(what, reason=f"the slot of '{alias}' is held by {_slot_who(held_by)}")
        return place

    async def _wait_in_the_slot_queue(self, line: _SlotLine, place: _SlotPlace) -> None:
        """Wait for the slot, or for a place in between two calls of the turn holding it (the owner's
        chat, a due peer), then for the calls already in the engine (point 7). Leaves on a person's
        Stop, on a drain for a peer, at a gateway call's card deadline, and when its hold has ended."""
        alias = self.alias
        if not any(waiter is place for waiter in line.waiting):
            place.arrival = next(_SLOT_ARRIVAL)
            place.joined, place.joined_at = _swap_clock(), time.time()
            line.waiting.append(place)
        told = between = False
        why = "its call was cancelled"
        try:
            while True:
                if place.out is not None:
                    why = "Stop"
                    raise place.out
                if place.hold is not None and not _hold_stands_for_the_slot(place.hold, alias):
                    why = "its turn has ended"
                    raise self._ended_request_refusal()
                if place.kind == "peer" and self._draining:
                    why = "the engine is draining"
                    raise self._draining_error()
                if place.kind == "gateway":
                    # A client on the other end of a socket times out on its own (point 9).
                    wait_s, bound = _a_gateway_calls_slot_wait(place.hold)
                    if wait_s is not None and _swap_clock() >= place.hold.accepted_at + wait_s:
                        why = "its card deadline passed"
                        raise SlotQueueRefusal(
                            f"{self.ENGINE}[{alias}] cannot serve this call now: it waited "
                            f"{_swap_clock() - place.joined:.0f} s for the slot, held by "
                            f"{_slot_who(line.holder or line.between)}, and this request waits at most "
                            f"{wait_s:g} s ({bound})",
                            alias, self.ENGINE,
                        )
                if line.holder is None and line.between is None and _slot_order(line)[0] is place:
                    break
                if _slot_goes_between(line, place):
                    between = True
                    break
                if not told:
                    told = True
                    order = _slot_order(line)
                    held = line.holder or line.between
                    logger.info("slot queue[%s]: %s waits, %d ahead; the slot is held by %s for %.0f s",
                                alias, _slot_who(place), order.index(place), _slot_who(held),
                                0.0 if held is None or held.since is None else _swap_clock() - held.since)
                    if place.kind == "agent" and place._turn_mark is None:
                        from ..dpc_agent.run_gate import turn_waits_for

                        place._turn_mark = turn_waits_for("slot_queue")
                        place._turn_mark.__enter__()
                await asyncio.sleep(_SWAP_POLL_S)
        except BaseException:
            if any(waiter is place for waiter in line.waiting):
                line.waiting.remove(place)
            _slot_stops_marking(place)
            if why == "its call was cancelled" and place.hold is not None and not _hold_stands_for_the_slot(
                    place.hold, alias):
                why = "its turn has ended"
            logger.info("slot queue[%s]: %s leaves the slot queue after %.0f s: %s",
                        alias, _slot_who(place), _swap_clock() - place.joined, why)
            raise
        line.waiting.remove(place)
        _slot_stops_marking(place)
        _slot_takes(line, place, between=between)
        # Point 7: the calls already in the engine end first; a call that arrives meanwhile queues.
        seen = 0
        while line.unended > 0 or self._in_flight > 0:
            seen = max(seen, line.unended, self._in_flight)
            await asyncio.sleep(_SWAP_POLL_S)
        waited = _swap_clock() - place.joined
        after = f"; it waited for {seen} call(s) in flight" if seen else ""
        if between:
            who = (f"peer {place.peer_id}, its deadline less the save's allowance reached,"
                   if place.kind == "peer" else _slot_who(place))
            logger.info("slot queue[%s]: %s goes in between two calls of %s after a wait of %.0f s%s",
                        alias, who, _slot_who(line.holder), waited, after)
        elif line.passing_from is not None:
            frm, held_s, calls = line.passing_from
            line.passing_from = None
            logger.info("slot queue[%s]: the slot passes from %s (held %.0f s, %d calls) to %s after a wait "
                        "of %.0f s%s", alias, frm, held_s, calls, _slot_who(place), waited, after)

    def call_slot(self):
        """Claim one in-flight call; refuses while draining, so drain can wait.

        Deliberately synchronous: callers use it as `async with call_slot():`
        and an `async def` here would hand them a coroutine instead of the
        slot — the exact TypeError Johnny hit live on 2026-08-19 21:26, which
        every test missed because the fakes had the right shape and the one
        real-supervisor test awaited the coroutine instead."""
        if self._draining:
            raise self._draining_error()
        self._in_flight += 1
        self._peak_in_flight = max(self._peak_in_flight, self._in_flight)
        return self._Slot(self)

    class _Slot:
        def __init__(self, supervisor: "LlamaServerSupervisor"):
            self._supervisor = supervisor

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            self._supervisor._in_flight -= 1
            return False

    @on_the_owner_loop
    async def drain(self, timeout: Optional[float] = 120.0, why: Optional[str] = None, *,
                    save_by: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Refuse new work, let in-flight calls finish, save the live conversation, then stop.

        `why` is the process registry's word for that stop, put down once the wait is over (a
        stop already announced by a death keeps its own); left out, `DEFAULT_STOP`.

        `timeout=None` waits as long as the work takes. That is Mike's rule for
        a configuration change, 2026-08-22: a save must never cut a generation
        that is already running, and an agent turn on 40-170K context can run
        for minutes. Shutdown reaches here only through `close()`, which bounds
        the wait, or calls `stop` directly.

        Returns the KV snapshot save's outcome: None when nothing was live or saving is off.
        `save_by` bounds the save (`_swap_clock`); left out, `_SAVE_BY` or the ceiling.
        """
        self._draining = True
        try:
            if timeout is None:
                await self._wait_idle()
            else:
                await asyncio.wait_for(self._wait_idle(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "%s[%s]: drain timed out with %d call(s) still in flight",
                self.ENGINE, self.alias,
                self._in_flight,
            )
        if save_by is None:
            save_by = _SAVE_BY.get()
        live_saved = None
        try:
            live_saved = await self._save_live_conversation(save_by)
        except Exception as exc:
            logger.warning("%s[%s]: the KV snapshot save failed (%s); the stop goes on",
                           self.ENGINE, self.alias, exc, exc_info=True)
            live_saved = _kv_outcome(_kv.FAILED, f"the save step failed: {exc}")
            with contextlib.suppress(Exception):
                _kv.note_save(self.alias, live_saved)
        finally:
            # A cancelled save still stops the child.
            if why and not self._stop_why:
                self._stop_why = why
            await self.stop()
        return live_saved

    async def _wait_idle(self) -> None:
        # A silent wait is the shape this project keeps rediscovering: the work
        # is happening, nothing says so, and the operator concludes it hung. One
        # line every 15 s costs nothing and answers "is it stuck or is it busy".
        waited = 0.0
        while self._in_flight > 0:
            await asyncio.sleep(0.2)
            waited += 0.2
            if waited % 15 < 0.2:
                logger.info(
                    "%s[%s]: draining, %d call(s) still in flight after %.0fs",
                    self.ENGINE, self.alias,
                    self._in_flight,
                    waited,
                )

    @on_the_owner_loop
    async def stop(self) -> None:
        """Stop the child, and only then let go of the card."""
        if self._detached_start is not None and not _IN_ITS_OWN_LOAD.get():
            self._detached_start.cancel()  # kept for a request, and this stop outranks it
        if self in _CARD_CLAIMS:
            _CARD_CLAIMS[self] = "stopping"
            _LEASE_NOTE_CHANGED()
        self._kv_engine_fresh = False
        self._kv_restored_after_sent = None
        proc = self._proc
        live = proc is not None and proc.returncode is None
        stop_why = self._stop_why or "stopped"
        began = time.monotonic()
        try:
            if live:
                async with async_log_operation_resources(
                    "engine_stop",
                    f"{getattr(self, 'ENGINE', 'llama-server')}[{getattr(self, 'alias', '?')}]",
                ):
                    await self._stop_child()
                    if self._proc is None:
                        self._last_stop_s = time.monotonic() - began  # what the next save leaves room for
            else:
                await self._stop_child()
        finally:
            if self._proc is not None and self._proc.returncode is None:
                _CARD_CLAIMS[self] = "claimed"  # `_kill_or_keep` could not stop it: it still holds the card
                _LEASE_NOTE_CHANGED()
            else:
                self._release_card_claim(stop_why)

    async def _stop_child(self) -> None:
        """Ask the child to stop with a signal that lets it flush, then wait.

        terminate() is banned in this file: on Windows it discards the
        child's stdio buffers, which is how a week of server logs were lost.
        """
        proc, self._proc = self._proc, None
        self.props = None
        if proc is None or proc.returncode is not None:
            self._stop_why = None
            if proc is not None:
                self._end_child(proc)  # it was already dead: an exit, not a stop
            self._close_log()
            return
        self._note_stop(proc)
        try:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT)
            except ProcessLookupError:
                raise
            except OSError as exc:
                # Not delivered (access denied, no console to share): kill now,
                # before any await, so a loop that closes here leaves no child.
                logger.warning(
                    "%s[%s]: could not signal the child (pid %s) to stop (%s); killing it",
                    self.ENGINE, self.alias, getattr(proc, "pid", None), exc,
                )
                self._kill_or_keep(proc)
            await asyncio.wait_for(proc.wait(), timeout=_STOP_CHILD_GRACE_S)
        except (ProcessLookupError, asyncio.TimeoutError):
            self._kill_or_keep(proc)
            await proc.wait()
        finally:
            self._close_log()
            self._end_child(proc)
            if self._proc is not proc:
                logger.info("%s[%s] stopped (rc=%s)", self.ENGINE, self.alias, proc.returncode)

    def _kill_or_keep(self, proc: Any) -> None:
        """`proc.kill()`; when even that fails, the child is put back in `_proc`
        so the next start sees it and refuses to spawn over it, and the stop
        raises instead of reporting a child it could not stop as gone."""
        try:
            proc.kill()
        except ProcessLookupError:
            return
        except OSError as exc:
            if proc.returncode is None and self._proc is None:
                self._proc = proc
            raise LlamaServerError(
                f"{self.ENGINE}[{self.alias}]: the child (pid {getattr(proc, 'pid', None)}) "
                f"could not be stopped ({exc}); it still holds :{self.port}"
            ) from exc

    def last_task_timings(self) -> Optional[Dict[str, Any]]:
        """Exact prefill/decode rates of the most recently finished task, read
        from the child's own print_timing lines - the engine's numbers, not an
        estimate. Gives the phase split to non-streaming callers (the agents'
        tools path has no first-chunk boundary to time it by itself).

        Not attributable under concurrency, and it says so rather than
        guessing. The caveat here used to rest on "the supervisor's serialized
        traffic", which the same file refutes: call_slot increments a counter
        and refuses only while draining - there is no semaphore, no queue and
        no cap. So when more than one slot has been held since the last read,
        the last block in the shared log belongs to whichever task finished
        last and this returns None instead of handing it to the caller."""
        import re
        peak, self._peak_in_flight = self._peak_in_flight, self._in_flight
        if peak > 1:
            logger.debug(
                "%s[%s]: %d slots in flight since the last read, so the "
                "engine's timing block is not this caller's", self.ENGINE, self.alias, peak,
            )
            return None
        read = self._read_tail()
        if read is None:
            return None
        tail = read[0].decode("utf-8", errors="replace")
        # [\d.]+ in the rate capture: the rate is fractional ("438.86 tokens
        # per second") and a \d+ capture eats only its tail ("86").
        pre = re.findall(
            r"prompt eval time =\s+[\d.]+ ms /\s+(\d+) tokens \(.*?([\d.]+) tokens per second\)",
            tail,
        )
        # (?<!prompt ) — "prompt eval time" lines contain "eval time" as a
        # substring; without the lookbehind the decode capture lands on the
        # true eval line only by line ORDER inside a block (review: works-by-
        # order is the class this codebase burns out). The negative lookbehind
        # identifies decode lines by the absence of the marker, not by position.
        dec = re.findall(
            r"(?<!prompt )eval time =\s+[\d.]+ ms /\s+(\d+) tokens \(.*?([\d.]+) tokens per second\)",
            tail,
        )
        if not pre or not dec:
            return None
        n_prompt, prefill_rate = pre[-1]
        n_gen, decode_rate = dec[-1]
        out = {
            "prefill_tok_s": int(float(prefill_rate)),
            "decode_tok_s": int(float(decode_rate)),
            "engine_prompt_tokens": int(n_prompt),
            "engine_gen_tokens": int(n_gen),
        }
        out.update(_parse_draft(tail))
        return out

    def _close_log(self) -> None:
        if self._log_fh:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None
