"""
Strata Supervisor — one DPC-owned Strata launcher per alias (ADR-044).

DPC's child is Strata's Python launcher, `serve/server.py --engine strata`,
not its engine: the launcher spawns `strata.exe --serve` and
`strata-vision.exe` over pipes and puts them in a kill-on-close job object, so
one `_proc` per alias is the whole tree. Everything the base supervisor does
about the process itself is kept — CREATE_NEW_PROCESS_GROUP, CTRL_BREAK_EVENT
and never `terminate()`, the log capture, drain, the predecessor wait, the
registry the provider keeps.

What differs, by ADR-044 point:

- 6. DPC owns the start config. A Strata run config (`strata_base_config`) is
  the template; the typed fields override its flags and the result is written
  under `~/.dpc/strata/`, never into the Strata install. There is no default
  for `conversation_cache_mib`: the working value is a dated measurement.
- 1. `build_command` emits the venv's python and `serve/server.py` with
  `--engine strata` and `--port` always explicit — the launcher defaults to
  the mock engine and to a port of its own. An alias with no
  `strata_install_dir` runs DPC's own install of the pin instead (B2 step 2):
  Control's python and launcher, offered for download through the consent
  flow (or, with no consent service bound, fetched once this start holds the
  card, since a fetch may replace the install a launcher runs from), with the
  base config's checkout paths moved by `_base_config_for_the_pin`.
- 3. An engine death is fail-closed. The launcher restarts a dead engine on
  the next request, so a watcher reads `/metrics` while the launcher runs; a
  `live.state` of `unloaded` that no idle unload explains, a 503 naming the
  engine's exit code, or a launcher that exited on its own stops the
  launcher and records why. `ensure_running` then refuses until
  `reset_failure()` is called by a person.
- 5. After `/health` the engine's version is read from `/metrics`
  `engine.version` (fallback `/props` `build_info`) and compared with the
  pinned engine version (`strata_fetcher.STRATA_ENGINE_VERSION`): a mismatch
  warns on the owner's checkout and is refused on DPC's own install; an absent
  version is an ERROR, because the mock engine reports none and would pass every
  other check.
  Then, once per start, the smoke: `/health`, `/props` and two forced tool
  calls, thinking off and then on at the alias's effort. An HTTP error or no
  tool call at all fails closed like the missing version; a call that timed
  out or came back with other arguments only warns, and so does a thinking
  call with no tool call whose finish_reason is `length` (the window spent).
- 2. `stop` waits for the card's free VRAM to come back to what it was before
  the start; if it does not, an engine outlived the launcher (`contain()` can
  fail harmlessly) and the card is not claimed free.
- 9. A peer's call is marked (`serving_a_peer`) so the supervisor and the
  provider can tell it from the owner's: a peer's call never starts the
  launcher itself and is never retried. It goes out with checkpointing off
  (`strata_provider.PEER_CHECKPOINT_OFF`), so it parks no conversation of its
  own (Mike's call, 2026-10-20), unless the conversation cache has room for its
  snapshot and one slot more (`guest_checkpoint`, the alias field
  `guest_conversation_cache`; amendment of 2026-11-13). The peer policy in
  `strata_provider.peer_refusal` may begin a start in the background instead
  (`start_for_peer`), one at a time, and answers the peer "loading" meanwhile.
"""

import asyncio
import concurrent.futures
import contextvars
import json
import logging
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from ..resource_snapshot import async_log_operation_resources
from . import kv_snapshots as _kv
from . import llama_server_supervisor as _base
from .commit_memory import describe_free_commit, read_free_commit, read_free_commit_or_physical
from .llama_server_supervisor import LlamaServerError, LlamaServerSupervisor, _free_port
from . import strata_fetcher
from .strata_fetcher import STRATA_ENGINE_VERSION, STRATA_RELEASE_TAG, strata_pin

logger = logging.getLogger(__name__)

# ADR-044 point 9: the peer mark lives beside the llama-server supervisor, which
# reads it too; re-exported here for the imports that name this module.
_PEER_CALL = _base._PEER_CALL
serving_a_peer = _base.serving_a_peer
peer_being_served = _base.peer_being_served

# Set inside a start `start_for_peer` began for a peer's request, holding its node id.
# That start runs unmarked, as the owner's would, but a missing pin is still never
# asked for or fetched on a peer's behalf.
_STARTED_FOR_PEER: contextvars.ContextVar = contextvars.ContextVar("dpc_strata_started_for_peer", default=None)


class PeerCallRefused(LlamaServerError):
    """A peer's call refused by the Strata supervisor itself (ADR-044 point 9):
    the host answers it `provider_unavailable`, and this node never retries it.
    The guest does not either: this refusal is not coded `provider_loading`,
    which is the only code a guest agent waits on (DPTP v1.9)."""


class PeerStartRefused(PeerCallRefused):
    """A peer's call met a launcher that is not up; the call does not start it
    (ADR-044 point 9 — only the peer policy may, in the background)."""


# Typed alias key -> (engine flag, Strata's own default, highest value Strata
# takes). The rules that decide what the conversation cache admits, from the
# engine's flag parser and help (src/program/generate.cpp, read at Strata 0.1.45,
# 477ac13c, 2026-10-19; the three defaults below re-checked in the `--help` of
# engine 0.1.57, Strata v0.2.11, 2026-11-06). Each is written into every start config, the
# default too, so the value the engine parks by is ours and named even when the
# alias sets none (Mike's call, 2026-10-19). The RAM floor is physical RAM —
# MemAvailable, GlobalMemoryStatusEx ullAvailPhys on Windows, under the cgroup
# limits and --memory-limit-mib — not free commit.
CACHE_ADMISSION_FLAGS: Dict[str, tuple] = {
    "conversation_cache_min_free_mib": ("--conversation-cache-min-free-mib", 2560, (2**63 - 1) // (1024 * 1024)),
    "conversation_cache_min_tokens": ("--conversation-cache-min-tokens", 0, 2**31 - 1),
    "conversation_cache_park_gain": ("--conversation-cache-park-gain", 0, 2**31 - 1),
}


def admission_error(key: str, value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `key` in CACHE_ADMISSION_FLAGS, or None
    (None is an absence: the Strata default is written)."""
    if value is None:
        return None
    _flag, _default, hi = CACHE_ADMISSION_FLAGS[key]
    if (not isinstance(value, bool) and isinstance(value, (int, float))
            and value == int(value) and 0 <= value <= hi):
        return None
    return f"{key}: expected a whole number from 0 to {hi}, not {value!r}"


def cache_admission(config: Dict[str, Any]) -> Dict[str, int]:
    """The admission values a start of `config` writes: the alias's, else Strata's default."""
    return {
        key: int(config[key]) if config.get(key) is not None else default
        for key, (_flag, default, _hi) in CACHE_ADMISSION_FLAGS.items()
    }


# ADR-044, amendment 2026-11-13 (variant C2): a call served to a peer goes out
# with checkpointing on only when the conversation cache has room for its
# snapshot and one slot stays free for our next new conversation.
#
# The snapshot size the room is checked for, fitted over 2303 `parked ...
# snapshot_bytes=...` lines of the engine log of the alias that serves peers
# (ideas/peer-cache-variant-c-2026-11-12.md, question 1): an upper envelope,
# 750 MiB plus 13.8 MiB per 1000 tokens.
GUEST_SNAPSHOT_BASE_MIB = 750.0
GUEST_SNAPSHOT_MIB_PER_1K_TOKENS = 13.8
# The growth a peer's next call is given over its last one when only one call
# is known; with two, the difference between them (growth was additive).
GUEST_GROWTH_FACTOR_ONE_CALL = 1.15
# Slots left empty after our live conversation and the peer's snapshot (C2).
GUEST_SLOTS_KEPT_FREE = 1
# A `/metrics` read slower than this is a read that did not answer: off.
GUEST_METRICS_TIMEOUT_S = 3.0
# A guest entry its holder has not renewed for this long is free: the engine has no
# time limit on a parked conversation, so without one a peer that went silent keeps
# every other peer off until an eviction. 15 minutes is a pause longer than a
# conversation's turn gap (the idle window of a caller is 2 minutes), after which the
# snapshot's saved prefill is unlikely to be asked for again.
GUEST_ENTRY_IDLE_S = 900.0
# Peers whose last two call sizes are kept for the estimate; the oldest goes first.
_GUEST_SIZES_KEPT = 32


def guest_snapshot_estimate(sizes: List[int]) -> Optional[Dict[str, Any]]:
    """The peer's next snapshot from the sizes (prompt plus reply tokens) of its
    last calls, oldest first: `tokens`, `mib` and `basis` in words; None with no call.

    Two calls: the last plus the growth between them (none when it shrank). One
    call: the last times GUEST_GROWTH_FACTOR_ONE_CALL."""
    if not sizes:
        return None
    last = sizes[-1]
    if len(sizes) >= 2:
        growth = max(0, last - sizes[-2])
        tokens = last + growth
        basis = f"last call {last} tokens + {growth} grown since the call before"
    else:
        tokens = math.ceil(last * GUEST_GROWTH_FACTOR_ONE_CALL)
        basis = f"last call {last} tokens x{GUEST_GROWTH_FACTOR_ONE_CALL}, one call known"
    # Rounded before the ceiling: 13.8 * 115 is 1587.0000000000002 in floats.
    mib = math.ceil(round(GUEST_SNAPSHOT_BASE_MIB + GUEST_SNAPSHOT_MIB_PER_1K_TOKENS * tokens / 1000, 6))
    return {"tokens": tokens, "mib": mib, "basis": basis}


def guest_cache_room(
    cache: Any,
    *,
    estimate_mib: Optional[int],
    free_physical_mib: Optional[int],
    floor_mib: int,
    own_entry: bool,
) -> tuple:
    """Whether the conversation cache has room for a peer's snapshot (C2):
    `(reasons, inputs)`, room when `reasons` is empty.

    - slots: the parked count, less this peer's own entry, plus two (our live
      conversation and the peer's snapshot), plus GUEST_SLOTS_KEPT_FREE, within `slots`;
    - MiB: `bytes` plus the estimate within `budget_mib`;
    - physical RAM: free less the estimate at least the engine's floor.
    A value the launcher does not give is a reason, never a guess; with no
    estimate the MiB and RAM checks are not made (the caller names why)."""
    cache = cache if isinstance(cache, dict) else {}
    parked, slots = _whole_number(cache.get("parked")), _whole_number(cache.get("slots"))
    held, budget = _whole_number(cache.get("bytes")), _whole_number(cache.get("budget_mib"))
    reasons: List[str] = []
    if cache.get("enabled") is False:
        reasons.append("the conversation cache is off on the engine")
    own = 1 if own_entry else 0
    inputs: Dict[str, Any] = {
        "parked": parked, "slots": slots, "own": own, "kept_free": GUEST_SLOTS_KEPT_FREE,
        "held_mib": None if held is None else held >> 20, "budget_mib": budget,
        "free_physical_mib": free_physical_mib, "floor_mib": floor_mib, "estimate_mib": estimate_mib,
    }
    if parked is None or slots is None:
        reasons.append("the launcher's /metrics gives no parked count or no slots")
    else:
        needed = max(parked - own, 0) + 2 + GUEST_SLOTS_KEPT_FREE
        inputs["slots_needed"] = needed
        if needed > slots:
            reasons.append(f"slots: {needed} needed of {slots}")
    if estimate_mib is not None:
        if held is None or budget is None:
            reasons.append("the launcher's /metrics gives no bytes or no budget_mib")
        elif (held >> 20) + estimate_mib > budget:
            reasons.append(f"MiB: {(held >> 20) + estimate_mib} needed of budget {budget}")
        if free_physical_mib is None:
            reasons.append("free physical RAM is unreadable")
        elif free_physical_mib - estimate_mib < floor_mib:
            reasons.append(
                f"physical RAM: {free_physical_mib - estimate_mib} MiB left, under the floor {floor_mib}")
    return reasons, inputs


def guest_conversation_cache_error(value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `guest_conversation_cache`, or None (absent is on)."""
    if value is None or isinstance(value, bool):
        return None
    return f"guest_conversation_cache: expected true or false, not {value!r}"


STRATA_DEFAULTS: Dict[str, Any] = {
    "strata_install_dir": None,
    "strata_base_config": None,
    # MiB of host RAM the launcher parks conversations in. Deliberately no
    # value here: the budget is bounded by the Windows commit limit (RAM plus
    # page file), the working pair is a dated measurement stored with the
    # alias, and a start without one is refused (ADR-044 point 7).
    "conversation_cache_mib": None,
    "conversation_cache_slots": None,
    # The admission rules: Strata's own defaults, held here so that they are
    # written explicitly (CACHE_ADMISSION_FLAGS).
    **{key: default for key, (_flag, default, _hi) in CACHE_ADMISSION_FLAGS.items()},
    # Whether a call served to a peer may go out with checkpointing on when the
    # conversation cache has room for it (`guest_checkpoint`); False sends every
    # such call with checkpointing off, as before the amendment of 2026-11-13.
    "guest_conversation_cache": True,
    # The server's window (`--max-context`), not the agent's: that one is
    # `context_window`, a config field nothing derives; unset, the engine answers.
    "max_context": None,
    # `--resident-budget-gib` (GiB of host RAM the engine may pin for the experts
    # the GPU cache does not hold) and `--vram-reserve-mib` (VRAM left free for
    # the desktop and other programs). None keeps the base config's value.
    "resident_budget_gib": None,
    "vram_reserve_mib": None,
    # Strata's own top-level config key `slot_save_path`: the KV snapshots folder its
    # `/slots/0` save and restore write in. A key of the start
    # config, not an engine flag - the engine rejects `--slot-save-path`
    # (unknown argument, seen 2026-10-23) - so it never goes through `args`.
    # None / empty = off: no key is written and the base config's is kept.
    # A folder whose parent is missing is written empty for that launch (off).
    "slot_save_path": None,
    # None keeps whatever the base config says; True / False decide.
    "vision": None,
    "control_vector": None,
    # Which drafter guesses ahead (`mtp` / `dflash2`), written at the root of the start
    # config as Strata's own `drafting` key; None or "auto" writes nothing and Strata decides.
    "drafting": None,
    # When the picture reader starts (True: with the first picture, False: with the
    # engine), written as `elastic` inside the start config's "vision" block; None or
    # "auto" writes nothing and Strata decides.
    "vision_elastic": None,
    # The conversation cache's SSD tier (Strata v0.2.16+): MiB it may take inside the KV
    # snapshots folder; 0 = off. Opt-in (Mike's call, 2026-11-23); needs `slot_save_path`.
    "conversation_spill_mib": 0,
    # Strata `/config` keys written into the start config the way Strata's own
    # serve/runconfig.py stores them: `sampling.<k>` in the "sampling" block,
    # `vram_reserve_mib` as its engine flag, everything else top level.
    "model_params": {},
    # Model files, each overriding what the base config names; None keeps the
    # base config's value. See MODEL_FILE_FLAGS for the engine flag of each.
    "native_gguf": None,
    "ple_gguf": None,
    "pack_dir": None,
    "mtp_dir": None,
    "expert_profile": None,
    # The vision block's projector, and the file part of
    # `--control-vector-scaled <file>:<scale>` (the scale stays the base's).
    "mmproj": None,
    "control_vector_file": None,
    # Engine flags, appended to the start config's "args" last.
    "extra_args": [],
    # The launcher loads a 20+ GB model before it listens; "a minute or two"
    # by its own words, longer on a cold disk.
    "start_timeout_s": 600.0,
    "engine_watch_interval_s": 5.0,
    # Each start-smoke tool call (ADR-044 point 5). /health answers before
    # the model is loaded, so the first call is the one that pulls the shards
    # in; running past this only warns.
    "smoke_timeout_s": 120.0,
    "vram_release_timeout_s": 30.0,
    # How far below its pre-start level free VRAM may sit after a stop and
    # still count as released: the desktop moves meanwhile.
    "vram_release_tolerance_mib": 1024,
}

# The keys a start config takes from the base config and from DPC, never from
# `model_params`: the program, its flags, where it runs and logs, and where it
# listens. `vision` has its own typed field.
_STRUCTURAL_KEYS = frozenset({
    "exe", "args", "cwd", "log", "port", "host", "tokenizer", "lib_dirs", "vision",
})

# Strata `/config` keys that live in "args" as an engine flag
# (serve/runconfig.py EDITABLE, kind ("arg", flag)).
_ARG_PARAMS = {"vram_reserve_mib": "--vram-reserve-mib"}

# The keys Strata's own page edits, with their kinds — serve/runconfig.py
# EDITABLE as of Strata v0.2.11 (the file unchanged since v0.2.9, compared 2026-11-06). `open_browser` is left out:
# DPC's start config always writes it false. Mirrored for the UI in
# dpc-client/ui/src/lib/utils/strataFields.ts (a test keeps the two equal).
STRATA_MODEL_PARAMS: Dict[str, Any] = {
    "sampling.temperature": ("sampling", "num>=0"),
    "sampling.top_p": ("sampling", "0<x<=1"),
    "sampling.top_k": ("sampling", "1..64"),
    "sampling.min_p": ("sampling", "0<=x<=1"),
    "reasoning_budget_tokens": "int>=0",
    "fit_max_tokens": "bool",
    "anthropic_thinking": ("enum", ("model", "on_request")),
    "effort_position": ("enum", ("start", "end")),
    "aliases": "names",
    "idle_unload_s": "num>=0",
    "mtp": "bool",
    "lazy_load": "bool",
    "engine_silence_s": "num>=0",
    "api_monitor": "bool",
    "vram_reserve_mib": ("arg", "--vram-reserve-mib"),
}

# Typed alias key -> (engine flag, whole number, lowest value). Strata reads the
# budget as a float and clamps it to the commit capacity itself, so no upper
# bound here; a reserve of 0 is Strata's own "leave nothing", as model_params allows.
BUDGET_FLAGS: Dict[str, tuple] = {
    "resident_budget_gib": ("--resident-budget-gib", False, 0.0),
    "vram_reserve_mib": ("--vram-reserve-mib", True, 0),
}


def budget_error(key: str, value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `key` in BUDGET_FLAGS, or None (None is an absence)."""
    if value is None:
        return None
    _flag, whole, lo = BUDGET_FLAGS[key]
    ok = (not isinstance(value, bool) and isinstance(value, (int, float))
          and not (whole and value != int(value))
          and (value > lo if not whole else value >= lo))
    if ok:
        return None
    rule = "a whole number, at least 0" if whole else "a number more than 0"
    return f"{key}: expected {rule}, not {value!r}"


def vram_reserve_of(config: Dict[str, Any], base_args: Optional[List[Any]]) -> Tuple[int, str]:
    """(MiB, source) of the VRAM a Strata alias leaves free for the desktop and other programs: the
    value the engine itself honours as `--vram-reserve-mib` (ADR-052 L11, "One reserve per engine";
    Mike's decision of 2026-11-23, "one source of truth, the value that is configured").

    The layers, in the order `build_start_config` applies them: the alias's typed
    `vram_reserve_mib` (0 is a value: Strata's own "leave nothing"), then the alias's older
    `model_params.vram_reserve_mib` (a None there drops the flag, so the engine's own default
    applies), then the base config's `--vram-reserve-mib` (`base_args`, None when the base cannot be
    read). Only when none of them gives a number does `_DESKTOP_RESERVE_MIB` (2048) stand in, and
    the source says so. Never summed with that constant."""
    fallback = _base._DESKTOP_RESERVE_MIB
    typed = config.get("vram_reserve_mib")
    if typed is not None and budget_error("vram_reserve_mib", typed) is None:
        return int(typed), "the alias's vram_reserve_mib"
    params = config.get("model_params")
    if isinstance(params, dict) and "vram_reserve_mib" in params:
        value = params["vram_reserve_mib"]
        if value is not None and budget_error("vram_reserve_mib", value) is None:
            return int(value), "the alias's model_params.vram_reserve_mib"
        return fallback, (f"the {fallback} MiB fallback: the alias's model_params.vram_reserve_mib "
                          "drops the base config's flag and the engine's own default is not known")
    if base_args is not None:
        raw = _number_or_raw(_flag_value([str(a) for a in base_args], "--vram-reserve-mib"))
        if raw is not None and budget_error("vram_reserve_mib", raw) is None:
            return int(raw), "the base config's --vram-reserve-mib"
        return fallback, (f"the {fallback} MiB fallback: no vram_reserve_mib on the alias or in the "
                          "base config")
    return fallback, (f"the {fallback} MiB fallback: no vram_reserve_mib on the alias, and the base "
                      "config could not be read")


def declared_peak_of(total_mib: Optional[int], start_args: Optional[List[Any]]) -> Tuple[Optional[int], str]:
    """(MiB or None, why): a Strata child's declared VRAM peak for ADR-052 L11, the card's total less
    the `--vram-reserve-mib` its start args give the engine. The engine grows its expert cache until
    only that reserve is free, so `total - reserve` bounds its use from above (it may over-state, never
    under-state); the model files and the conversation cache (host RAM) do not size the card.

    None when the total is unknown, or the start args carry no valid reserve (the launcher's or the
    engine's own default then applies, which DPC does not know). A flag given twice takes the smallest
    value: the larger peak, whichever one the engine keeps."""
    if not isinstance(total_mib, int) or isinstance(total_mib, bool) or total_mib <= 0:
        return None, "the card's total VRAM could not be read at the start"
    tokens = [str(a) for a in (start_args or [])]
    values: List[int] = []
    for i, token in enumerate(tokens):
        if token != "--vram-reserve-mib":
            continue
        raw = _number_or_raw(tokens[i + 1]) if i + 1 < len(tokens) else None
        try:
            bad = raw is None or budget_error("vram_reserve_mib", raw) is not None
        except (ValueError, OverflowError):  # "nan", "inf"
            bad = True
        if bad:
            return None, f"the start's --vram-reserve-mib is not a whole number from 0 ({raw!r})"
        values.append(int(raw))
    if not values:
        return None, ("the start args give the engine no --vram-reserve-mib, so its reserve is the "
                      "launcher's or the engine's own, which DPC does not know")
    reserve = min(values)
    peak = total_mib - reserve
    if peak <= 0:
        return None, f"the reserve {reserve} MiB is not below the card's {total_mib} MiB"
    return peak, f"the card's {total_mib} MiB less --vram-reserve-mib {reserve}"


def slot_save_path_error(value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `slot_save_path`, or None (None / "" is off).

    Strata takes a string with no control characters naming a directory
    (serve/server.py `slot_save_dir`); DPC also wants it absolute on this OS,
    so the folder is the same whatever directory the launcher runs in. `~` and
    environment variables are not expanded."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return f"slot_save_path: expected a folder path, not {value!r}"
    if not value.strip():
        return "slot_save_path: expected a folder path, not blank text"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "slot_save_path: the path has a control character"
    if not os.path.isabs(value):
        return f"slot_save_path: expected an absolute path, not {value!r}"
    return None


# The drafter an alias may name: Strata's own run-config key `drafting`, read at the
# root of the config (serve/server.py `engine_args`, strata_control/drafting.py;
# Strata v0.2.11). `off` is not offered: it is the same as `model_params.mtp = false`,
# and one thing gets one key. "auto" is the dropdown's word for "Strata decides",
# which is the key's absence (a literal "auto" in the start config adds nothing),
# so it is never written (Mike's call, 2026-11-06).
DRAFTING_CHOICES = ("mtp", "dflash2")
AUTO = "auto"


def drafting_choice(value: Any) -> Optional[str]:
    """The `drafting` value a start writes: "mtp" or "dflash2", or None for auto (not written).
    Call only on a value `drafting_error` accepted."""
    return value if value in DRAFTING_CHOICES else None


def drafting_error(value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `drafting`, or None (None, "" and "auto" are auto)."""
    if value is None or value == "" or value == AUTO:
        return None
    if isinstance(value, str) and value in DRAFTING_CHOICES:
        return None
    if value == "off":
        return ("drafting: \"off\" is not a choice here; turn the draft layer off with "
                "model_params mtp = false, which is the same thing")
    return f"drafting: expected auto, {' or '.join(DRAFTING_CHOICES)}, not {value!r}"


def vision_elastic_choice(value: Any) -> Optional[bool]:
    """The `elastic` value a start writes into the "vision" block: True, False, or None for auto
    (not written). Call only on a value `vision_elastic_error` accepted."""
    return value if isinstance(value, bool) else None


def vision_elastic_error(value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `vision_elastic`, or None (None, "" and "auto" are auto)."""
    if value is None or value == "" or value == AUTO or isinstance(value, bool):
        return None
    return f"vision_elastic: expected auto, true or false, not {value!r}"


def conversation_spill_mib_error(value: Any) -> Optional[str]:
    """Why `value` cannot be the alias's `conversation_spill_mib`, or None (None is 0, off)."""
    if value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
        return None
    return f"conversation_spill_mib: expected a whole number, at least 0 (0 is off), not {value!r}"


def conversation_spill_mib_of(config: Dict[str, Any]) -> int:
    """The SSD tier's cap the alias asks for, MiB; 0 = off. Call only on a value
    `conversation_spill_mib_error` accepted."""
    return int(config.get("conversation_spill_mib") or 0)


def _base_config_path_of(config: Dict[str, Any]) -> Path:
    """The alias's base config as the supervisor reads it: relative against the install dir
    (else DPC's own install of the pin)."""
    configured = config.get("strata_install_dir")
    install = Path(str(configured)) if configured else strata_fetcher.install_root()
    base = Path(str(config.get("strata_base_config") or ""))
    return base if base.is_absolute() else install / base


def vision_elastic_needs_a_block(config: Dict[str, Any]) -> Optional[str]:
    """Why the alias's `vision_elastic` has no "vision" block to go into, or None.

    Only a set value (true / false) needs one. Reads the base config; a base that cannot be
    read answers None, the save's other checks name it."""
    if vision_elastic_choice(config.get("vision_elastic")) is None:
        return None
    if config.get("vision") is False:
        return ("vision_elastic: the start has no \"vision\" block to put it in, because the "
                "alias turns vision off; leave it at auto or turn vision on")
    try:
        cfg = read_base_config(_base_config_path_of(config))
    except (ValueError, OSError):
        return None
    if isinstance(cfg.get("vision"), dict):
        return None
    return ("vision_elastic: the start has no \"vision\" block (encoder exe) to put it in; the "
            "base config has none, so leave it at auto")


# Alias key -> the engine flag whose value it replaces (ADR-044 point 7).
MODEL_FILE_FLAGS: Dict[str, str] = {
    "native_gguf": "--native",
    "ple_gguf": "--ple-gguf",
    "pack_dir": "--pack",
    "mtp_dir": "--mtp",
    "expert_profile": "--expert-profile",
}

# Every alias key that names a file or folder, for the existence check on save.
STRATA_PATH_KEYS = (
    "strata_install_dir", "strata_base_config", *MODEL_FILE_FLAGS, "mmproj", "control_vector_file",
    "strata_loop_adapter",
)

_SHARD_RE = re.compile(r"^(?P<stem>.*)-(?P<i>\d{5})-of-(?P<n>\d{5})(?P<ext>\.gguf)$", re.IGNORECASE)


def _is_sibling_shard(a: Any, b: Any) -> bool:
    """Both name shards of one set: the same stem and the same `-of-N`."""
    ma = _SHARD_RE.match(str(a or "").strip())
    mb = _SHARD_RE.match(str(b or "").strip())
    return bool(ma and mb and ma["stem"] == mb["stem"] and ma["n"] == mb["n"])


def suggest_ple_gguf(native_gguf: Any) -> Optional[str]:
    """The second shard beside the first shard of a TWO-shard set, or None.

    Strata's own setup passes `--ple-gguf` only for a set of at most two shards
    (setup.py: `len(shards) <= 2`); for more it passes `--native <shard 1>` alone and
    the engine finds the shard holding `per_layer_token_embd.weight` itself. In a
    3-shard Unsloth set shard 2 holds the weights, so naming it would be wrong.

    A suggestion only: the UI pre-fills it when the first shard is picked, and
    nothing applies it to an alias that leaves `ple_gguf` unset."""
    m = _SHARD_RE.match(str(native_gguf or "").strip())
    if not m or int(m["i"]) != 1 or int(m["n"]) != 2:
        return None
    return f"{m['stem']}-00002-of-{m['n']}{m['ext']}"


def model_param_error(key: str, value: Any) -> Optional[str]:
    """Why `value` cannot be stored for Strata `/config` key `key`, or None.

    Strata's own rules (serve/runconfig.py `check`); None removes the key."""
    if key not in STRATA_MODEL_PARAMS:
        if key == "open_browser":
            return "open_browser is always false in DPC's start config"
        return f"{key!r} is not a key Strata's page edits ({', '.join(STRATA_MODEL_PARAMS)})"
    if value is None:
        return None
    kind = STRATA_MODEL_PARAMS[key]
    k = kind[0] if isinstance(kind, tuple) else kind

    def number(whole=False, lo=0.0, hi=None, lo_open=False) -> Optional[str]:
        ok = (not isinstance(value, bool) and isinstance(value, (int, float))
              and not (whole and value != int(value))
              and not (value <= lo if lo_open else value < lo)
              and not (hi is not None and value > hi))
        if ok:
            return None
        rng = f"{'more than' if lo_open else 'at least'} {lo:g}" + (f" and at most {hi:g}" if hi is not None else "")
        return f"{key}: expected a {'whole ' if whole else ''}number, {rng}, not {value!r}"

    if k == "bool":
        return None if isinstance(value, bool) else f"{key}: expected true or false, not {value!r}"
    if k == "enum":
        return None if value in kind[1] else f"{key}: expected one of {', '.join(kind[1])}, not {value!r}"
    if k == "names":
        names = [x.strip() for x in value.split(",")] if isinstance(value, str) else value
        if isinstance(names, list) and all(isinstance(x, str) and x.strip() and len(x) <= 128 for x in names):
            return None
        return f"{key}: expected a list of model names, not {value!r}"
    if k == "int>=0" or k == "arg":
        return number(whole=True)
    if k == "num>=0":
        return number()
    rule = kind[1]
    if rule == "num>=0":
        return number()
    if rule == "0<x<=1":
        return number(hi=1, lo_open=True)
    if rule == "0<=x<=1":
        return number(hi=1)
    return number(whole=True, lo=1, hi=64)


def strata_config_errors(config: Dict[str, Any], check_paths: bool = False) -> List[str]:
    """What keeps a `strata` alias from being saved; empty when nothing does.

    The required keys, the cache budget's type and the model parameters always;
    with `check_paths`, also that every path the alias sets exists (a relative
    base config is read against the install dir, as the supervisor reads it),
    that `reasoning_effort` is a word the chat template accepts, and that
    `strata_engine_backend` is one this machine's platform can take. The first two
    read the disk and the third this machine, so all are the save's checks only
    (an alias carried to another machine loads, and its start refuses): the load
    calls this without `check_paths`, and an alias saved before the word check is not dropped
    from the loaded set — its provider warns instead (`StrataProvider`)."""
    errors: List[str] = []
    if not config.get("strata_base_config"):
        errors.append(
            "needs strata_base_config: an existing Strata run config to start from "
            "(strata_install_dir may stay empty: empty means DPC's own install of Strata "
            f"{STRATA_RELEASE_TAG} (engine {STRATA_ENGINE_VERSION}))"
        )
    elif not config.get("strata_install_dir") and not os.path.isabs(str(config["strata_base_config"])):
        errors.append(
            f"strata_base_config: {config['strata_base_config']} must be an absolute path when "
            f"strata_install_dir is empty — DPC's own install of Strata {STRATA_RELEASE_TAG} "
            "holds no run config of yours to read it against"
        )
    if config.get("conversation_cache_mib") is None:
        errors.append(
            "needs conversation_cache_mib: there is no default — the parking budget is "
            "bounded by the Windows commit limit (RAM + page file) and is a value measured "
            "on this machine"
        )
    for key in ("conversation_cache_mib", "conversation_cache_slots", "max_context"):
        if config.get(key) is not None:
            try:
                _base._positive_int(key, config[key])
            except LlamaServerError as e:
                errors.append(str(e))
    errors.extend(e for e in (budget_error(k, config.get(k)) for k in BUDGET_FLAGS) if e)
    errors.extend(e for e in (admission_error(k, config.get(k)) for k in CACHE_ADMISSION_FLAGS) if e)
    slot_error = slot_save_path_error(config.get("slot_save_path"))
    if slot_error:
        errors.append(slot_error)
    guest_error = guest_conversation_cache_error(config.get("guest_conversation_cache"))
    if guest_error:
        errors.append(guest_error)
    for error in (drafting_error(config.get("drafting")), vision_elastic_error(config.get("vision_elastic")),
                  conversation_spill_mib_error(config.get("conversation_spill_mib"))):
        if error:
            errors.append(error)
    # The looped adapter's passes: an engine range, checked whole (no 2.5 passes).
    passes = config.get("strata_loop_passes")
    if passes is not None and (isinstance(passes, bool) or not isinstance(passes, int)
                               or not 2 <= passes <= 8):
        errors.append(f"strata_loop_passes: expected an integer 2..8, got {passes!r}")
    has_loop_adapter = bool(str(config.get("strata_loop_adapter") or "").strip())
    if passes is not None and not has_loop_adapter:
        errors.append(
            "strata_loop_passes needs strata_loop_adapter: --loop-passes applies only when a looped adapter is set"
        )
    # Without an install dir the pin's engine runs, and the pin (Strata v0.2.20,
    # engine 0.1.66) does not know --loop-adapter: the flag needs an engine build of
    # your own, which only a Strata folder (strata_install_dir) runs.
    if has_loop_adapter and not config.get("strata_install_dir"):
        errors.append(
            "strata_loop_adapter needs strata_install_dir: the pinned engine "
            f"{STRATA_ENGINE_VERSION} of Strata {STRATA_RELEASE_TAG} does not know "
            "--loop-adapter; an own engine build (a Strata folder) is required"
        )
    params = config.get("model_params")
    if params is not None and not isinstance(params, dict):
        errors.append(f"model_params must be an object, got {params!r}")
    elif params:
        errors.extend(e for e in (model_param_error(k, v) for k, v in params.items()) if e)
    extra = config.get("extra_args")
    if extra is not None and not isinstance(extra, list):
        errors.append(f"extra_args must be a list of tokens, got {extra!r}")
    if check_paths:
        install = Path(str(config["strata_install_dir"])) if config.get("strata_install_dir") else None
        for key in STRATA_PATH_KEYS:
            value = config.get(key)
            if not value:
                continue
            path = Path(str(value))
            if key == "strata_base_config" and not path.is_absolute():
                if install is None:
                    continue  # refused above
                path = install / path
            if not path.exists():
                errors.append(f"{key}: {path} does not exist")
        slot = config.get("slot_save_path")
        if slot and slot_save_path_error(slot) is None and Path(slot).exists() and not Path(slot).is_dir():
            errors.append(f"slot_save_path: {slot} exists and is not a folder")
        adapter = config.get("strata_loop_adapter")
        if adapter and str(adapter).strip() and Path(str(adapter)).exists() and not Path(str(adapter)).is_file():
            errors.append(f"strata_loop_adapter: {adapter} exists and is not a file")
        block_error = vision_elastic_needs_a_block(config)
        if block_error:
            errors.append(block_error)
        word_error = reasoning_effort_error(config)
        if word_error:
            errors.append(word_error)
        try:
            strata_fetcher.resolve_engine_backend(config)
        except ValueError as e:
            errors.append(str(e))
    return errors


def strata_chat_template(config: Dict[str, Any]) -> str:
    """The text of `<tokenizer>/chat_template.jinja` the alias's base config names.

    A relative base config is read against the install dir (`strata_install_dir`,
    else DPC's own install of the pin), a relative tokenizer against the base
    config's `cwd` (else the install dir), as Strata reads them. Raises OSError,
    ValueError, TypeError or AttributeError."""
    configured = config.get("strata_install_dir")
    install = Path(str(configured)) if configured else strata_fetcher.install_root()
    base = Path(str(config.get("strata_base_config") or ""))
    if not base.is_absolute():
        base = install / base
    cfg = json.loads(base.read_text(encoding="utf-8-sig"))
    tokenizer = Path(str(cfg.get("tokenizer") or ""))
    if not tokenizer.is_absolute():
        tokenizer = Path(str(cfg.get("cwd") or install)) / tokenizer
    return (tokenizer / "chat_template.jinja").read_text(encoding="utf-8")


def reasoning_effort_error(config: Dict[str, Any]) -> Optional[str]:
    """Why the alias's `reasoning_effort` is a word its chat template refuses, or None.

    The provider's own rule (`_template_effort`): `off`, a template word, or a
    fleet word folding onto one passes. Anything else the provider drops and
    sends the template's default in its place (`StrataProvider._build_extra_body`),
    so the owner's word never reaches the engine. None too when the template is
    unreadable or unguarded: there is nothing to check the word against, and
    the provider falls back to its table."""
    from ..providers.base import REASONING_OFF
    from ..providers.llamacpp_server_provider import FLEET_TO_TEMPLATE

    word = str(config.get("reasoning_effort") or "").strip().lower()
    if not word or word == REASONING_OFF:
        return None
    try:
        found = _base.effort_dictionary_of(strata_chat_template(config))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not found:
        return None
    words, default = found
    if word in words or FLEET_TO_TEMPLATE.get(word) in words:
        return None
    sent = default if default in words else ("xhigh" if "xhigh" in words else None)
    return (
        f"reasoning_effort: {word!r} is not a word the model's chat template accepts "
        f"({'/'.join(words)}); the provider would drop it and send "
        f"{sent or 'no word'} instead"
    )


def read_base_config(path: Path) -> Dict[str, Any]:
    """A Strata run config as a dict; ValueError naming what is wrong with it."""
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except OSError as e:
        raise ValueError(f"cannot read the base config {path}: {e}") from None
    except ValueError as e:
        raise ValueError(f"the base config {path} is not JSON: {e}") from None
    if not isinstance(cfg, dict) or not isinstance(cfg.get("args"), list) or not cfg.get("exe"):
        raise ValueError(
            f"the base config {path} has no \"exe\" and \"args\" — is it a Strata run config?"
        )
    return cfg


def reads_images(cfg: Dict[str, Any]) -> bool:
    """Whether a Strata run or start config starts the vision encoder: `--vision`
    among its args and a "vision" block to start it with."""
    args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
    return "--vision" in [str(a) for a in args] and isinstance(cfg.get("vision"), dict)


def _number_or_raw(raw: Optional[str]) -> Any:
    """A flag value as a number when it is one (24, 24.5), else as written."""
    if raw is None:
        return None
    try:
        n = float(raw)
    except ValueError:
        return raw
    return int(n) if n.is_integer() else n


def _flag_value(args: List[str], flag: str) -> Optional[str]:
    """The value after `flag` in `args`, or None when the flag is absent or bare."""
    args = [str(a) for a in args]
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args) and not args[i + 1].startswith("--"):
            return args[i + 1]
    return None


def split_control_vector(value: str) -> tuple:
    """(file, scale) of a `--control-vector-scaled` value; the scale is None when absent.

    Split at the last colon only when what follows is a number, so `C:\\x.gguf`
    keeps its drive letter."""
    head, sep, tail = str(value).rpartition(":")
    if sep:
        try:
            float(tail)
            return head, tail
        except ValueError:
            pass
    return str(value), None


def inspect_base_config(path: Any, install_dir: Any = None) -> Dict[str, Any]:
    """What a base config would start with, keyed like the alias fields, for the UI's placeholders.

    ValueError when the file is not a readable Strata run config."""
    p = Path(str(path or ""))
    if not str(path or "").strip():
        raise ValueError("no base config path given")
    if not p.is_absolute() and install_dir:
        p = Path(str(install_dir)) / p
    cfg = read_base_config(p)
    args = [str(a) for a in cfg["args"]]
    values: Dict[str, Any] = {key: _flag_value(args, flag) for key, flag in MODEL_FILE_FLAGS.items()}
    for key, flag in (("max_context", "--max-context"),
                      ("conversation_cache_mib", "--conversation-cache-mib"),
                      ("conversation_cache_slots", "--conversation-cache-slots")):
        raw = _flag_value(args, flag)
        values[key] = int(raw) if raw is not None and raw.isdigit() else raw
    # Shown as "the base config's N is not used": the start writes the alias's
    # value or Strata's default over it.
    for key, (flag, _default, _hi) in CACHE_ADMISSION_FLAGS.items():
        raw = _flag_value(args, flag)
        values[key] = int(raw) if raw is not None and raw.isdigit() else raw
    for key, (flag, _whole, _lo) in BUDGET_FLAGS.items():
        values[key] = _number_or_raw(_flag_value(args, flag))
    block = cfg.get("vision") if isinstance(cfg.get("vision"), dict) else None
    values["slot_save_path"] = cfg.get("slot_save_path") if isinstance(cfg.get("slot_save_path"), str) else None
    values["vision"] = reads_images(cfg)
    values["mmproj"] = (block or {}).get("mmproj")
    # What the base config itself says, for the "auto" options' help: Strata's own keys.
    values["drafting"] = cfg.get("drafting") if isinstance(cfg.get("drafting"), str) else None
    values["vision_elastic"] = (block or {}).get("elastic") if isinstance((block or {}).get("elastic"), bool) else None
    values["vision_block"] = block is not None
    cvec = _flag_value(args, "--control-vector-scaled")
    cv_file, cv_scale = split_control_vector(cvec) if cvec else (None, None)
    values["control_vector"] = any(_is_control_vector_flag(a) for a in args)
    values["control_vector_file"] = cv_file
    params: Dict[str, Any] = {}
    for key, kind in STRATA_MODEL_PARAMS.items():
        if isinstance(kind, tuple) and kind[0] == "sampling":
            s = cfg.get("sampling")
            v = s.get(key.split(".", 1)[1]) if isinstance(s, dict) else None
        elif isinstance(kind, tuple) and kind[0] == "arg":
            raw = _flag_value(args, kind[1])
            v = int(raw) if raw is not None and raw.isdigit() else raw
        else:
            v = cfg.get(key)
        if v is not None:
            params[key] = v
    named = [v for k, v in values.items() if k in MODEL_FILE_FLAGS or k in ("mmproj", "control_vector_file")]
    return {
        "path": str(p),
        "model_name": cfg.get("model_name"),
        "values": values,
        "control_vector_scale": cv_scale,
        "vision_model": (block or {}).get("model"),
        "model_params": params,
        "suggested_ple_gguf": suggest_ple_gguf(values.get("native_gguf")),
        "missing_files": [v for v in named if v and not Path(str(v)).exists()],
    }

# ADR-044 point 5: a start whose launcher names no engine version is refused.
NO_ENGINE_VERSION = "no engine version reported — mock engine or wrong --engine"
_NO_VERSION_NOTE = (
    "/metrics engine.version and /props build_info are both absent after /health, "
    "which is what Strata's mock engine looks like; check that the launcher got "
    "--engine strata and that the engine is a real build"
)

# ADR-044 point 5: the start smoke after the version check. One trivial tool,
# forced by name, called twice: thinking off, then thinking on at the alias's
# own effort, the path every agent round takes. `strata_checkpoint: false` is
# Strata's own key for a one-shot call (serve/server.py, #830), so the probe
# takes no conversation checkpoint and parks nothing.
SMOKE_FAILED = "the start smoke failed"
SMOKE_TOOL = "report_ready"
SMOKE_MAX_TOKENS = 64
# The thinking call: Strata closes the thinking at the budget with its wrap-up
# and writes the forced call's opening itself, so the call needs only the room
# left after it. 512 of 1024 leaves 512 for a call of about twenty tokens; with
# max_tokens 512 and no budget, an xhigh thinking phase could spend the whole
# window and come back with no call — a false fail-closed. (Strata's own
# answer_room starts only at max_tokens 1024 and a config can turn it off.)
SMOKE_THINKING_MAX_TOKENS = 1024
SMOKE_THINKING_BUDGET = 512
_SMOKE_NOTE = (
    "the launcher answered /health and named an engine version; read the launcher "
    "and engine logs"
)


def smoke_request(
    model: str, thinking: bool = False, template_kwargs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One OpenAI-shape tool-call request of the smoke.

    Thinking off by default; with `thinking`, `template_kwargs` is what the
    provider would send on a tools call of this alias (None: no word, the
    template's default runs), beside the smoke's own window and budget."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": f'Call {SMOKE_TOOL} with status "ok".'}],
        "tools": [{
            "type": "function",
            "function": {
                "name": SMOKE_TOOL,
                "description": "Report that the engine is ready.",
                "parameters": {
                    "type": "object",
                    "properties": {"status": {"type": "string", "enum": ["ok"]}},
                    "required": ["status"],
                },
            },
        }],
        "tool_choice": {"type": "function", "function": {"name": SMOKE_TOOL}},
        "max_tokens": SMOKE_MAX_TOKENS,
        "temperature": 0,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "strata_checkpoint": False,
    }
    if thinking:
        body.pop("chat_template_kwargs")
        if template_kwargs:
            body["chat_template_kwargs"] = dict(template_kwargs)
        body["max_tokens"] = SMOKE_THINKING_MAX_TOKENS
        body["reasoning_budget_tokens"] = SMOKE_THINKING_BUDGET
    return body


_COMMIT_LIMIT_NOTE = (
    "possibly the Windows commit limit (RAM + page file): Strata can exit there "
    "with an NTSTATUS code and no message"
)


def _commit_note(before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]) -> str:
    """The commit-limit explanation of a death, with what GlobalMemoryStatusEx read.

    `before` is the last reading the supervisor took (its `at` is monotonic),
    `after` one taken now. Without either it is `_COMMIT_LIMIT_NOTE` and the
    words that nothing was measured; the numbers are stated, never judged."""
    if before is None and after is None:
        return f"{_COMMIT_LIMIT_NOTE}; {describe_free_commit(None)}"
    parts = []
    if before is not None:
        ago = max(0.0, time.monotonic() - float(before.get("at") or time.monotonic()))
        parts.append(f"{describe_free_commit(before)} {ago:.0f} s before the death")
    if after is not None:
        parts.append(f"{describe_free_commit(after)} after it")
    return (
        "the Windows commit limit (RAM + page file) is where Strata can exit with an "
        "NTSTATUS code and no message: " + "; ".join(parts)
    )


# The engine's warning that the expert arena does not fit (src/core/expert_source.cpp,
# its text found in engine 0.1.57), and only that: its "waiting up to 20 s" lines say "and", not "but",
# and a start can recover from those. Its words and not its numbers, so that an engine
# update has fewer ways to turn the note off in silence.
_ARENA_SHORT_RE = re.compile(r"the expert arena needs .+ but .+ short")

# Strata's own words for an engine that died (serve/server.py: EngineDied,
# engine_exit_words, and the restart line).
_EXIT_CODE_RE = re.compile(r"exit code\s+(-?0x[0-9A-Fa-f]+|-?\d+|None)(?::\s*([^)\n;]+))?")


def _drop_flag(args: List[str], is_target) -> List[str]:
    """`args` without each flag `is_target` accepts, and the values that follow it.

    A value is every token up to the next `--` flag: `--control-vector-layer-range
    4 44` takes two, the others one."""
    out: List[str] = []
    i = 0
    while i < len(args):
        a = str(args[i])
        if a.startswith("--") and is_target(a):
            i += 1
            while i < len(args) and not str(args[i]).startswith("--"):
                i += 1
            continue
        out.append(a)
        i += 1
    return out


def _set_flag(args: List[str], flag: str, value: Any) -> List[str]:
    """`flag value` in `args`: the existing value replaced, or the pair appended."""
    out = [str(a) for a in args]
    if flag in out:
        i = out.index(flag)
        if i + 1 < len(out) and not out[i + 1].startswith("--"):
            out[i + 1] = str(value)
        else:
            out.insert(i + 1, str(value))
        return out
    return out + [flag, str(value)]


def _is_control_vector_flag(flag: str) -> bool:
    return flag.startswith("--control-vector") or flag.startswith("--cvec-")


def _smoke_error(step: str, elapsed: float, e: BaseException) -> str:
    """A smoke step's exception as the failure names it, the launcher's body included."""
    detail = getattr(getattr(e, "response", None), "text", None)
    return (f"{step + ' ' if step else ''}after {elapsed:.1f}s: {type(e).__name__}: {e}"
            + (f" — {detail[:300]}" if detail else ""))


def _smoke_tokens(reply: Any) -> str:
    """What a smoke reply spent, from its `usage`: completion tokens, and the
    reasoning tokens when the reply carries the split."""
    usage = (reply or {}).get("usage") if isinstance(reply, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    words = f"{usage.get('completion_tokens', 'unreported')} completion tokens"
    details = usage.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if reasoning is None:
        reasoning = usage.get("reasoning_tokens")
    return words + (f" ({reasoning} reasoning)" if reasoning is not None else "")


def exit_code_words(text: str) -> Optional[str]:
    """`exit code ...` as Strata wrote it in a 503 body or a log line, or None."""
    found = _EXIT_CODE_RE.findall(text or "")
    if not found:
        return None
    code, words = found[-1]
    out = f"exit code {code}"
    # The mid-request 503 carries the raw status (3221226505), the launcher's
    # own words the NTSTATUS form (0xC0000409); a reader looks the latter up.
    if code.lstrip("-").isdigit():
        status = int(code) & 0xFFFFFFFF
        if status >= 0xC0000000:
            out += f" (0x{status:08X})"
    return out + (f": {words.strip()}" if words.strip() else "")


# Every line the engine writes when its conversation cache gave a conversation up or
# could not use one (src/program/generate.cpp, the park and restore paths of --serve;
# the formats are copied below). First match wins,
# so the specific "skip parking" reasons stand before the generic one. A line is not a
# loss when it says parked / restored / borrowed / dropped N superseded copies.
#   skip parking (%zu tokens, below the %lld minimum; parked=%zu)
#   skip parking (stage CUDA%d: %s)                               one stage failed on the device
#   skip parking (%s)                                             the size of the snapshot
#   skip parking (snapshot %zu MiB exceeds available budget)
#   skip parking (physical RAM admission; need %zu MiB plus %lld MiB floor, %s; evicted %zu, %zu still parked)
#   skip parking (RAM floor after capture: %lld MiB needed, %s)
#   allocation failed; skip parking
#   evicted %zu parked conversation%s to admit this snapshot (%zu MiB plus %lld MiB floor)
#   %s %zu tokens in %.1f ms; parked=... with %s = "skipped" (the cache refused the stored image)
#   discard snapshot (stage count)  /  discard invalid [stage ]snapshot (%s)     at restore
#   cannot borrow from a parked conversation (%s)  /  no room beside the parked conversation ...
#   the state at %lld tokens has this prompt's tokens but picture %zu ... cannot be reused
_CACHE_LOSS_KINDS = (
    ("below min tokens", re.compile(r"skip parking \(\d+ tokens, below the")),
    ("over budget", re.compile(r"skip parking \(snapshot \d+ MiB exceeds available budget")),
    ("RAM admission", re.compile(r"skip parking \(physical RAM admission")),
    ("RAM floor", re.compile(r"skip parking \(RAM floor after capture")),
    ("allocation failed", re.compile(r"allocation failed; skip parking")),
    ("evicted", re.compile(r"evicted \d+ parked conversations? to admit this snapshot")),
    ("not stored", re.compile(r"conversation cache: skipped \d+ tokens")),
    ("discarded at restore", re.compile(r"conversation cache: discard (?:invalid )?(?:stage )?snapshot")),
    ("borrow refused", re.compile(r"cannot borrow from a parked conversation|no room beside the parked conversation")),
    ("picture changed", re.compile(r"has this prompt's tokens but picture \d+ .*cannot be reused")),
    ("stage CUDA failed", re.compile(r"skip parking \(stage CUDA\d+:")),
    # The SSD tier (Strata v0.2.16, generate.cpp spill_ready / spill_write). Only the
    # "evicted from RAM" ones: the same lines with "the RAM floor after the capture" are
    # followed by a `skip parking (RAM floor ...)` line, which counts that loss.
    ("not spilling", re.compile(r"conversation cache: not spilling \d+ tokens \(evicted from RAM\)")),
    ("could not spill", re.compile(
        r"conversation cache: could not spill (?:\d+ tokens )?to the SSD tier \(evicted from RAM")),
    ("could not read back", re.compile(r"conversation cache: could not read \d+ tokens back from the SSD tier")),
    ("snapshot size failed", re.compile(r"skip parking \(")),
)
_CACHE_LOSS_SHOWN = 3
# An eviction that went to the SSD tier is not a loss; the line is the only sign of it
# (the launcher's /metrics has no spill field at v0.2.20). The RAM-floor spill is no eviction.
_SSD_SPILLED_RE = re.compile(r"conversation cache: spilled \d+ tokens to the SSD tier \(evicted from RAM")
_SSD_READ_BACK_RE = re.compile(r"conversation cache: read \d+ tokens back from the SSD tier")
# The engine's own start line for the tier (generate.cpp, v0.2.20). Printed only when the
# `--conversation-spill-mib` it was given is not 0, so with the field at 0 it is silent.
_SSD_TIER_ON_RE = re.compile(r"conversation cache: SSD tier in (?P<dir>.+), up to (?P<mib>\d+) MiB")
_SSD_TIER_OFF_RE = re.compile(r"conversation cache: no SSD tier: (?P<why>.+)")
# Flags the alias field `conversation_spill_mib` owns; the same flag in `extra_args` wins.
_SPILL_FLAGS = ("--conversation-spill-mib", "--conversation-spill-dir")
# Flags the alias fields `strata_loop_adapter` / `strata_loop_passes` own; the same
# flag in `extra_args` wins.
_LOOP_FLAGS = ("--loop-adapter", "--loop-passes")
# The SSD tier's folder inside the alias's `slot_save_path` (Strata's own name for it).
SSD_TIER_FOLDER = "conversation-spill"


def cache_loss_kind(line: str) -> Optional[str]:
    """The reason class of an engine-log line where the cache lost a conversation, or None."""
    for kind, pattern in _CACHE_LOSS_KINDS:
        if pattern.search(line):
            return kind
    return None


def _whole_number(value: Any) -> Optional[int]:
    """`value` when it is an int and not a bool; None otherwise."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _fmt(value: Any) -> str:
    return "unknown" if value is None else str(value)


def _positive(name: str, value: Any) -> int:
    try:
        return _base._positive_int(name, value)
    except LlamaServerError as e:
        raise LlamaServerError(f"strata: {e}") from None


class StrataSupervisor(LlamaServerSupervisor):
    """Owns the Strata launcher process for one alias."""

    DEFAULTS = STRATA_DEFAULTS
    ENGINE = "strata"
    # Strata takes most of the card, so no other alias shares it (ADR-044 point 4).
    EXCLUSIVE_ON_THE_CARD = True
    PROCESS_LAUNCHER = "strata"
    # A stop drops every conversation the launcher parked in host RAM.
    DROPS_PARKED_ON_STOP = True

    async def _parked_conversations(self) -> Optional[int]:
        """The launcher's own count (`/metrics`, as `strata_status` reads it); None when it does
        not answer within what a status read allows, which the swap's notice reads as "some"."""
        try:
            metrics = await asyncio.wait_for(self._get("/metrics"), 3.0)
            parked = metrics["conversation_cache"]["parked"]
        except Exception:
            logger.debug("strata[%s]: the parked count could not be read", self.alias, exc_info=True)
            return None
        return parked if isinstance(parked, int) else None

    def _start_is_for_a_peer(self) -> bool:
        """A peer's call, or the owner's own start begun for a peer's request
        (`start_for_peer`, which runs unmarked): neither takes a place in the card queue, and
        either swaps another engine out only on the owner's terms (ADR-044, amendment of
        2026-11-06; `_why_a_peer_may_not_swap`)."""
        return super()._start_is_for_a_peer() or _STARTED_FOR_PEER.get() is not None

    def on_the_card(self) -> bool:
        return True

    def __init__(self, alias: str, config: Dict[str, Any]):
        super().__init__(alias, config)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", alias).strip("._") or "alias"
        self._safe_alias = safe
        from dpc_protocol.paths import resolve_module_home
        from . import local_engine_pin_fetcher as _pin_base
        _home = resolve_module_home(_base.DPC_HOME, _pin_base._INITIAL_DPC_HOME)
        self._log_path = _home / "logs" / f"strata-{safe}.log"
        # The engine's own log (the start config's "log"): the launcher opens
        # it itself, so it cannot share the file this process captures.
        self._engine_log_path = _home / "logs" / f"strata-{safe}-engine.log"
        # Where the cache-loss scan stopped in that file; None until primed.
        self._engine_scan_offset: Optional[int] = None
        # Where this launch began in that file: the failed start's text is read from here.
        self._engine_start_offset: int = 0
        # The launcher's cumulative conversation_cache.evictions as the watcher
        # last read it, and as the last INFO record had it. The engine counts
        # every eviction, the budget and slot ones too, which have no log line.
        self._cache_evictions_polled: Optional[int] = None
        self._cache_evictions_logged = 0
        # The engine-log lines of the SSD tier since this launch: evictions the log shows
        # as spilled (all seen; already set against the counter; already said), the loss
        # lines and read-backs the scan found and `log_restore_refusals` has not said yet.
        self._ssd_spills_seen = 0
        self._ssd_spills_netted = 0
        self._ssd_spills_said = 0
        # (evictions counted, of them spilled) at the last `_new_cache_evictions`, for the log line.
        self._eviction_netting = (0, 0)
        # The engine's own start line for the tier of this launch, said once by `log_ssd_tier`:
        # (on, "<dir>, up to <N> MiB" or the engine's reason).
        self._ssd_tier_unsaid: Optional[tuple] = None
        self._cache_losses_unsaid: List[str] = []
        self._ssd_read_backs_unsaid: List[str] = []
        # The launcher's whole `/metrics` conversation_cache as last read, with `at`
        # (monotonic), and the (parked, slots, bytes, budget_mib) the last INFO line
        # printed: the occupancy is logged when it changes, not on every poll.
        self.cache_view: Optional[Dict[str, Any]] = None
        self._cache_view_logged: Optional[tuple] = None
        # The one entry a peer may hold in the conversation cache (C2): the peer's
        # node id and the eviction count when its call went out with checkpointing
        # on; None when no peer holds one. Any later eviction may have taken it,
        # so a count that rose by more than the SSD-tier spills since drops it
        # from here (`_guest_entry_holder`).
        self._guest_entry: Optional[Dict[str, Any]] = None
        # Per peer, the sizes (prompt plus reply tokens) of its last two calls.
        self._guest_sizes: Dict[str, List[int]] = {}
        # A recorded engine death. While set, ensure_running refuses: DPC
        # never relaunches after it stopped the launcher on a death.
        self.failure: Optional[Dict[str, Any]] = None
        # What the running engine says it is, read after /health.
        self.engine_version: Optional[str] = None
        # The last stop's VRAM verdict: True released, False not, None unknown.
        self.vram_released: Optional[bool] = None
        self.last_stop_vram: Dict[str, Any] = {}
        self._vram_free_before: Optional[int] = None
        # The engine flags of the last start config written, and the child's declared VRAM peak
        # (`declared_peak_of`) the base's `_launch` records as `predicted_vram_mib`.
        self._start_args: List[str] = []
        self._declared_peak_at_launch: Optional[int] = None
        # The last GlobalMemoryStatusEx reading (commit_memory) with `at`
        # (monotonic): taken at the start and on every engine-watch poll, so a
        # death is explained with what was free just before it.
        self.last_free_commit: Optional[Dict[str, Any]] = None
        self._watch_task: Optional[asyncio.Task] = None
        # The start config the last launch used; the UI shows it (point 6).
        self.start_config_used: Optional[Path] = None
        # The background start a peer's request began (`start_for_peer`); while
        # it runs, no second one begins. A concurrent future when begun from a
        # foreign loop: readers use only `done()` and `is not None`.
        self.peer_start_task: Optional[Union[asyncio.Task, concurrent.futures.Future]] = None
        # (key, answer) of the last `start_reads_images`; the key holds the
        # base config's mtime and size, so an edit there is seen.
        self._start_vision_cache: Optional[tuple] = None
        # The `chat_template_kwargs` the provider sends on a tools call of
        # this alias, or None: set by StrataProvider, so the smoke's thinking
        # call runs the agents' effort without a second copy of its logic.
        self.smoke_effort: Optional[Callable[[], Optional[Dict[str, Any]]]] = None
        # The drafter the running engine reports (/metrics engine.drafting), read after /health.
        self._engine_drafting: Optional[str] = None
        # A KV snapshot save was sent and the drain's stop has not run yet: an engine
        # the save ended is that stop's, not a death to latch (`_watch_engine`).
        self._kv_save_in_flight = False
        # Whether the engine holds the model as last seen (start, /metrics, DPC's own /load),
        # when DPC last saw it loaded with no call of its own behind the load (monotonic; a
        # start counts, its smoke fills slot 0 unrecorded), and the last stop measured while
        # the model was loaded.
        self._kv_engine_loaded = False
        self._kv_loaded_mono: Optional[float] = None
        self._kv_loaded_stop_s: Optional[float] = None

    # --- paths ----------------------------------------------------------------

    def install_is_the_pin(self) -> bool:
        """Whether this alias runs DPC's own install of the pin: `strata_install_dir` empty."""
        return not self.config.get("strata_install_dir")

    def install_dir(self) -> Path:
        """The owner's checkout when `strata_install_dir` is set, else the pin folder the
        last start chose (`_pin_root`), else where the pin lives
        (`strata_fetcher.install_root`, no network)."""
        value = self.config.get("strata_install_dir")
        if value:
            return Path(str(value))
        if self._pin_root is not None:
            return self._pin_root  # the running pin: the retained one, or the current
        try:
            return strata_fetcher.install_root()
        except ValueError as e:
            raise LlamaServerError(f"strata[{self.alias}]: {e}") from None

    def python_path(self) -> Path:
        if self.install_is_the_pin():
            return strata_fetcher.control_python_path(self.install_dir())
        venv = self.install_dir() / ".venv"
        if sys.platform == "win32":
            return venv / "Scripts" / "python.exe"
        return venv / "bin" / "python"

    def server_script(self) -> Path:
        return self.install_dir() / "serve" / "server.py"

    def base_config_path(self) -> Path:
        value = self.config.get("strata_base_config")
        if not value:
            raise LlamaServerError(
                f"strata[{self.alias}] needs strata_base_config: an existing Strata "
                "run config (e.g. strata-<model>.json) to take the engine, the "
                "tokenizer and the flags from"
            )
        path = Path(str(value))
        if path.is_absolute():
            return path
        if self.install_is_the_pin():
            raise LlamaServerError(
                f"strata[{self.alias}] needs an absolute strata_base_config when "
                f"strata_install_dir is empty, not {value}: DPC's own install of Strata "
                f"{STRATA_RELEASE_TAG} holds no run config of yours"
            )
        return self.install_dir() / path

    def start_config_path(self) -> Path:
        """DPC's own start config for this alias, under ~/.dpc, never in the install."""
        from dpc_protocol.paths import resolve_module_home
        from . import local_engine_pin_fetcher as _pin_base
        return resolve_module_home(_base.DPC_HOME, _pin_base._INITIAL_DPC_HOME) / "strata" / f"{self._safe_alias}.json"

    # --- the start config (ADR-044 point 6) -------------------------------------

    def build_start_config(self, port: int) -> Dict[str, Any]:
        """The base config with the typed fields applied. Pure apart from reading the base."""
        c = self.config
        if c.get("conversation_cache_mib") is None:
            raise LlamaServerError(
                f"strata[{self.alias}]: conversation_cache_mib is not set. There is no "
                "default — the parking budget is bounded by the Windows commit limit "
                "(RAM + page file) and must be a value measured on this machine; set "
                "it on the alias before starting"
            )
        base_path = self.base_config_path()
        try:
            cfg = read_base_config(base_path)
        except ValueError as e:
            raise LlamaServerError(f"strata[{self.alias}]: {e}") from None
        if self.install_is_the_pin():
            cfg = self._base_config_for_the_pin(cfg)
        args = [str(a) for a in cfg["args"]]

        # Model files: each set key replaces the base's flag value; unset keeps it.
        base_native = _flag_value(args, "--native")
        # A new first shard without its own ple_gguf must not inherit the base model's
        # PLE shard: the engine finds the table in the new model itself. Only a base
        # --ple-gguf that is a sibling shard of the base --native goes; anything else
        # (a separate table file) stays, as the vision block's model does below.
        if c.get("native_gguf") and not c.get("ple_gguf") and _is_sibling_shard(
                base_native, _flag_value(args, "--ple-gguf")):
            args = _drop_flag(args, lambda f: f == "--ple-gguf")
        for key, flag in MODEL_FILE_FLAGS.items():
            if c.get(key):
                args = _set_flag(args, flag, c[key])
        block = cfg.get("vision") if isinstance(cfg.get("vision"), dict) else None
        if block is not None and (c.get("native_gguf") or c.get("mmproj")):
            block = dict(block)
            # The encoder reads the same weights the engine does; it follows
            # the first shard only where the base had it naming that shard.
            if c.get("native_gguf") and base_native and block.get("model") == base_native:
                block["model"] = str(c["native_gguf"])
            if c.get("mmproj"):
                block["mmproj"] = str(c["mmproj"])
            cfg["vision"] = block
        elif c.get("mmproj") and c.get("vision") is not False:
            raise LlamaServerError(
                f"strata[{self.alias}]: mmproj is set but the base config {base_path} has "
                "no \"vision\" block (encoder exe) to put it in"
            )

        args = _set_flag(args, "--conversation-cache-mib",
                         _positive("conversation_cache_mib", c["conversation_cache_mib"]))
        if c.get("conversation_cache_slots") is not None:
            args = _set_flag(args, "--conversation-cache-slots",
                             _positive("conversation_cache_slots", c["conversation_cache_slots"]))
        # Always written, the Strata default included, over whatever the base says.
        for key, (flag, _default, _hi) in CACHE_ADMISSION_FLAGS.items():
            refusal = admission_error(key, c.get(key))
            if refusal:
                raise LlamaServerError(f"strata[{self.alias}]: {refusal}")
        for key, value in cache_admission(c).items():
            args = _set_flag(args, CACHE_ADMISSION_FLAGS[key][0], value)
        if c.get("max_context") is not None:
            args = _set_flag(args, "--max-context", _positive("max_context", c["max_context"]))

        vision = c.get("vision")
        if vision is False:
            args = _drop_flag(args, lambda f: f == "--vision")
            cfg.pop("vision", None)
        elif vision is True:
            if not isinstance(cfg.get("vision"), dict):
                raise LlamaServerError(
                    f"strata[{self.alias}]: vision is on but the base config {base_path} "
                    "has no \"vision\" block (encoder exe and mmproj) to start it with"
                )
            if "--vision" not in args:
                args.append("--vision")

        control_vector = c.get("control_vector")
        if control_vector is False:
            args = _drop_flag(args, _is_control_vector_flag)
        elif c.get("control_vector_file"):
            current = _flag_value(args, "--control-vector-scaled")
            if current is None:
                raise LlamaServerError(
                    f"strata[{self.alias}]: control_vector_file is set but the base config "
                    f"{base_path} has no --control-vector-scaled to take the scale, layer "
                    "range and mode from; add the flags through extra_args instead"
                )
            _file, scale = split_control_vector(current)
            new = str(c["control_vector_file"])
            args = _set_flag(args, "--control-vector-scaled", f"{new}:{scale}" if scale else new)
        elif control_vector is True and not any(_is_control_vector_flag(a) for a in args):
            logger.warning(
                "strata[%s]: control_vector is on but the base config %s carries no "
                "--control-vector flag; the engine starts without one",
                self.alias, base_path,
            )

        params = c.get("model_params") or {}
        if not isinstance(params, dict):
            raise LlamaServerError(f"strata[{self.alias}]: model_params must be an object, got {params!r}")
        for key, value in params.items():
            if key in _STRUCTURAL_KEYS:
                raise LlamaServerError(
                    f"strata[{self.alias}]: model_params may not set {key!r} — the start "
                    "config takes it from the base config and the alias's typed fields"
                )
            refusal = model_param_error(key, value)
            if refusal:
                raise LlamaServerError(f"strata[{self.alias}]: model_params: {refusal}")
            if key == "aliases" and isinstance(value, str):
                value = [x.strip() for x in value.split(",") if x.strip()] or None
            if key.startswith("sampling."):
                sampling = dict(cfg.get("sampling") or {}) if isinstance(cfg.get("sampling"), dict) else {}
                sub = key.split(".", 1)[1]
                if value is None:
                    sampling.pop(sub, None)
                else:
                    sampling[sub] = value
                if sampling:
                    cfg["sampling"] = sampling
                else:
                    cfg.pop("sampling", None)
            elif key in _ARG_PARAMS:
                flag = _ARG_PARAMS[key]
                args = _drop_flag(args, lambda f, _f=flag: f == _f) if value is None else _set_flag(args, flag, value)
            elif value is None:
                cfg.pop(key, None)
            else:
                cfg[key] = value
        # The typed fields win over model_params.vram_reserve_mib, which older
        # aliases may carry: set, they replace the base's value; unset, the
        # base's (or model_params') value stays.
        for key, (flag, _whole, _lo) in BUDGET_FLAGS.items():
            value = c.get(key)
            if value is None:
                continue
            refusal = budget_error(key, value)
            if refusal:
                raise LlamaServerError(f"strata[{self.alias}]: {refusal}")
            args = _set_flag(args, flag, value)
        # The KV snapshots folder: a top-level key, never an engine flag. Set, it
        # replaces the base config's value; unset (or empty), the base's stays. The
        # folder is created by `write_start_config`, not here: this method is
        # pure and `start_reads_images` calls it without starting anything.
        slot_value = c.get("slot_save_path")
        refusal = slot_save_path_error(slot_value)
        if refusal:
            raise LlamaServerError(f"strata[{self.alias}]: {refusal}")
        spill_folder = None
        if slot_value:
            # Off this launch (a missing parent): written empty, which the pin reads as off
            # (serve/server.py: `if a.slot_save_path or cfg.get("slot_save_path")`).
            off = self._kv_prepared and self._kv_folder_off_this_launch()
            cfg["slot_save_path"] = "" if off else str(slot_value)
            if not off:
                spill_folder = Path(str(slot_value)) / SSD_TIER_FOLDER
        # The conversation cache's SSD tier is opt-in (`conversation_spill_mib`, 0 = off) and
        # lives inside the KV snapshots folder, never in the engine's own default folder beside
        # the packs, on a disk the user did not choose. No folder, or its disk missing this
        # launch: off.
        refusal = conversation_spill_mib_error(c.get("conversation_spill_mib"))
        if refusal:
            raise LlamaServerError(f"strata[{self.alias}]: {refusal}")
        spill_mib = conversation_spill_mib_of(c)
        if spill_mib > 0 and spill_folder is not None:
            args = _set_flag(args, "--conversation-spill-dir", spill_folder)
            args = _set_flag(args, "--conversation-spill-mib", spill_mib)
        else:
            args = _drop_flag(args, lambda f: f == "--conversation-spill-dir")
            args = _set_flag(args, "--conversation-spill-mib", 0)
        # The drafter and the picture reader: written only when the alias chooses; "auto"
        # (absent) leaves Strata's own pick, and a base config's own key stays as it is.
        for refusal in (drafting_error(c.get("drafting")), vision_elastic_error(c.get("vision_elastic"))):
            if refusal:
                raise LlamaServerError(f"strata[{self.alias}]: {refusal}")
        drafting = drafting_choice(c.get("drafting"))
        if drafting is not None:
            cfg["drafting"] = drafting
        elastic = vision_elastic_choice(c.get("vision_elastic"))
        if elastic is not None:
            if not isinstance(cfg.get("vision"), dict):
                raise LlamaServerError(
                    f"strata[{self.alias}]: vision_elastic is set but the start has no \"vision\" "
                    f"block (encoder exe) to put it in: the base config {base_path} has none, or "
                    "vision is off; set vision_elastic to auto"
                )
            cfg["vision"] = {**cfg["vision"], "elastic": elastic}
        if cfg.get("lazy_load") is True and cfg.get("vision"):
            raise LlamaServerError(
                f"strata[{self.alias}]: lazy_load is text-only and this start reads images "
                "(\"vision\"); turn one of them off"
            )

        # The looped adapter: a checkpoint the engine re-reads per pass. Only an own
        # engine build knows the flag (the save refuses the pin without an install
        # dir); the base config never carries it, so _set_flag is an append here too.
        # Passes stay unwritten when unset: the engine's own default (2) applies.
        if str(c.get("strata_loop_adapter") or "").strip():
            args = _set_flag(args, "--loop-adapter", c["strata_loop_adapter"])
            if c.get("strata_loop_passes") is not None:
                args = _set_flag(args, "--loop-passes", c["strata_loop_passes"])

        args += [str(a) for a in (c.get("extra_args") or [])]
        cfg["args"] = args
        # The alias's `model` is what DPC sends in /v1/chat/completions,
        # /v1/messages/count_tokens, and the start smoke. Strata's launcher only
        # serves `model_name` (and `aliases`) from the start config and 404s on
        # anything else, so renaming `model` in the UI must carry into the start
        # config rather than leaving the base config's old `model_name`.
        alias_model = str(c.get("model") or "").strip()
        if alias_model:
            cfg["model_name"] = alias_model
        cfg.setdefault("cwd", str(self.install_dir()))  # the pin's is set above
        # The base config's log sits in the install; DPC's start writes its own.
        cfg["log"] = str(self._engine_log_path)
        cfg["port"] = int(port)
        cfg["host"] = "127.0.0.1"
        cfg["open_browser"] = False
        cfg["_dpc"] = {
            "written_by": "DPC Messenger (ADR-044)",
            "alias": self.alias,
            "base_config": str(base_path),
            "pin": strata_pin(),
        }
        return cfg

    def _base_config_for_the_pin(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """The base config as DPC's own install runs it (B2 step 2), before any typed field.

        The engine is Strata's component reference and the vision exe the pinned
        engine folder's; `cwd` is the Control root and `lib_dirs` goes (the
        checkout's venv). Every absolute path inside the base's own `cwd` (the
        checkout) moves to the same place under the Control root, and a file not
        there is refused; Strata-data and other paths outside are untouched, and
        a path an alias field replaces right after is left for it."""
        c = self.config
        root = self.install_dir()
        out = dict(cfg)
        out["exe"] = "component:strata-engine"
        # Strata resolves that reference with the config's `backend`, a family, else by
        # the card (engine_component.expand): the alias's family, or none for Strata's pick.
        try:
            choice = strata_fetcher.resolve_engine_backend(c)
        except ValueError as e:
            raise LlamaServerError(f"strata[{self.alias}]: {e}") from None
        if choice:
            out["backend"] = choice.split("-", 1)[0]
        else:
            out.pop("backend", None)
        block = dict(cfg["vision"]) if isinstance(cfg.get("vision"), dict) else None
        if block is not None:
            folder = strata_fetcher.engine_folder(root)
            if folder is not None:
                # The base's own reader name (strata-vision, .exe on Windows, -hip on AMD),
                # in the pinned engine folder.
                default = "strata-vision.exe" if sys.platform == "win32" else "strata-vision"
                name = Path(str(block.get("exe") or default)).name or default
                block["exe"] = str(folder / name)
            out["vision"] = block
        out["cwd"] = str(root)
        out.pop("lib_dirs", None)
        checkout = cfg.get("cwd")
        if not isinstance(checkout, str) or not Path(checkout).is_absolute():
            return out
        # Normalised and case-folded on Windows; a string prefix would take
        # `...\Strata-data` for a path inside `...\Strata`.
        inside = Path(os.path.normcase(os.path.normpath(checkout)))
        depth = len(Path(os.path.normpath(checkout)).parts)

        def moved(where: str, value: str, alias_key: Optional[str]) -> str:
            if not Path(value).is_absolute():
                return value
            if not Path(os.path.normcase(os.path.normpath(value))).is_relative_to(inside):
                return value
            new = root.joinpath(*Path(os.path.normpath(value)).parts[depth:])
            if not new.exists():
                fix = (f"set the alias's {alias_key} to a file outside the checkout" if alias_key
                       else "point the base config at a file outside the checkout")
                raise LlamaServerError(
                    f"strata[{self.alias}]: the base config's {where} names {value}, inside "
                    f"the Strata checkout {checkout}; DPC's own install has no {new}; {fix}"
                )
            return str(new)

        flag_keys = {flag: key for key, flag in MODEL_FILE_FLAGS.items()}
        flag_keys["--control-vector-scaled"] = "control_vector_file"
        args = [str(a) for a in cfg["args"]]
        base_native = _flag_value(args, "--native")
        new_args: List[str] = []
        flag: Optional[str] = None
        for token in args:
            if token.startswith("--"):
                flag = token
                new_args.append(token)
                continue
            key = flag_keys.get(flag or "")
            dropped = flag is not None and _is_control_vector_flag(flag) and c.get("control_vector") is False
            if (key and c.get(key)) or dropped:
                new_args.append(token)  # the alias's own value replaces it after this
            elif flag == "--control-vector-scaled":
                file, scale = split_control_vector(token)
                file = moved(f"args {flag}", file, key)
                new_args.append(f"{file}:{scale}" if scale else file)
            else:
                new_args.append(moved(f"args {flag or token}", token, key))
        out["args"] = new_args
        if isinstance(cfg.get("tokenizer"), str):
            out["tokenizer"] = moved("tokenizer", cfg["tokenizer"], None)
        if block is not None and c.get("vision") is not False:
            if isinstance(block.get("mmproj"), str) and not c.get("mmproj"):
                block["mmproj"] = moved("vision.mmproj", block["mmproj"], "mmproj")
            follows = c.get("native_gguf") and base_native and block.get("model") == base_native
            if isinstance(block.get("model"), str) and not follows:
                block["model"] = moved("vision.model", block["model"], None)
        return out

    def start_reads_images(self) -> bool:
        """Whether a start now would read images — `build_start_config`'s own
        result, so this answer and the next start cannot disagree.

        False when no start config can be built (the start would fail too).
        Cached on the base config file's mtime and size and the alias config."""
        try:
            base = self.base_config_path()
            st = base.stat()
        except (LlamaServerError, OSError):
            return False
        key = (str(base), st.st_mtime_ns, st.st_size,
               json.dumps(self.config, sort_keys=True, default=str))
        cached = self._start_vision_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            answer = reads_images(self.build_start_config(0))
        except LlamaServerError as e:
            logger.info("strata[%s]: no start config to read vision from: %s", self.alias, e)
            answer = False
        self._start_vision_cache = (key, answer)
        return answer

    def write_start_config(self, port: int) -> Path:
        """Write DPC's start config whole (temp file, then replace) and return its path."""
        cfg = self.build_start_config(port)
        slot_dir = cfg.get("slot_save_path") if self.config.get("slot_save_path") else None
        if slot_dir and not self._kv_prepared:
            # Outside a launch, which prepares the folder itself (`_prepare_kv_snapshots`).
            # The launcher makes a missing folder, parents included (serve/server.py
            # `slot_save_dir`), so a missing parent goes to it empty, or the folder would
            # land on the system disk; a parent that refuses the folder is refused in words.
            self._refuse_a_file_in_the_way(Path(slot_dir))
            try:
                missing = _kv.prepare_folder(slot_dir)
            except OSError as e:
                raise LlamaServerError(
                    f"strata[{self.alias}]: cannot create the KV snapshots folder "
                    f"slot_save_path {slot_dir}: {e}"
                ) from None
            if missing:
                cfg["slot_save_path"] = ""
                cfg["args"] = _set_flag(cfg["args"], "--conversation-spill-mib", 0)  # the tier is off with the layer
        self._say_the_spill_inputs(cfg)
        self._say_the_loop_overrides()
        if self.install_is_the_pin() and strata_fetcher.engine_folder(self.install_dir()) is None:
            raise LlamaServerError(
                f"strata[{self.alias}]: DPC's own install of Strata {STRATA_RELEASE_TAG} at "
                f"{self.install_dir()} names no engine folder; it is not installed"
            )
        path = self.start_config_path()
        install = self.install_dir().resolve()
        target = path.resolve()
        if target == install or install in target.parents:
            raise LlamaServerError(
                f"strata[{self.alias}]: refusing to write the start config inside the "
                f"Strata install ({install})"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        self.start_config_used = path
        self._start_args = [str(a) for a in cfg.get("args") or []]
        return path

    def _say_the_spill_inputs(self, cfg: Dict[str, Any]) -> None:
        """Once per start: why the tier is off though the alias asks for it, and an `extra_args`
        flag that overrides the field."""
        asked = conversation_spill_mib_of(self.config)
        alias_slot = self.config.get("slot_save_path")
        if asked > 0 and not (alias_slot and cfg.get("slot_save_path")):
            why = ("slot_save_path is empty and the SSD tier lives inside that folder" if not alias_slot
                   else f"the disk of slot_save_path {alias_slot} is missing at this start, so the "
                        "KV snapshots layer is off")
            logger.info("strata[%s]: conversation_spill_mib is %d MiB but the SSD tier is off: %s",
                        self.alias, asked, why)
        tokens = [str(a) for a in (self.config.get("extra_args") or [])]
        for flag in _SPILL_FLAGS:
            if flag in tokens:
                logger.warning(
                    "strata[%s]: extra_args carries %s, which overrides the alias field "
                    "conversation_spill_mib; that field is the place for it", self.alias, flag)

    def _say_the_loop_overrides(self) -> None:
        """Once per start: an `extra_args` flag that overrides the Loop fields."""
        tokens = [str(a) for a in (self.config.get("extra_args") or [])]
        flags = [f for f in _LOOP_FLAGS if any(t == f or t.startswith(f + "=") for t in tokens)]
        if flags:
            logger.warning(
                "strata[%s]: extra_args carries %s, which overrides the alias fields "
                "strata_loop_adapter / strata_loop_passes; those fields are the place for them",
                self.alias, " and ".join(flags))

    def _unload_expected(self) -> bool:
        """Whether an `unloaded` engine is a configured state rather than a death.

        Read off the start config as written: the launcher's idle unload and
        lazy load are config keys (`idle_unload_s`, `lazy_load`)."""
        path = self.start_config_used
        cfg: Dict[str, Any] = {}
        if path is not None:
            try:
                cfg = json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cfg = {}
        params = self.config.get("model_params") or {}
        idle = cfg.get("idle_unload_s", params.get("idle_unload_s"))
        lazy = cfg.get("lazy_load", params.get("lazy_load"))
        try:
            idle_on = bool(idle) and float(idle) > 0
        except (TypeError, ValueError):
            idle_on = False
        return idle_on or lazy is True

    # --- command assembly (ADR-044 point 1) -------------------------------------

    def build_command(self, binary: Path, port: int, cache_type: Optional[str] = None) -> List[str]:
        """The venv's python, the launcher script, the engine, DPC's config, the port.

        `binary` is the python to run; `cache_type` belongs to llama-server's
        KV ladder and means nothing here."""
        return [
            str(binary), str(self.server_script()),
            "--engine", "strata",
            "--config", str(self.start_config_path()),
            "--port", str(port),
            "--host", "127.0.0.1",
        ]

    def build_env(self, binary: Path) -> Dict[str, str]:
        env = dict(os.environ)
        # The launcher's stdout is a file here, not a console: unbuffered so a
        # death is in the log when it is read, UTF-8 so a non-ASCII line does
        # not end the launcher on a cp1252 encode error.
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if self.install_is_the_pin():
            # Where `component:strata-engine` is looked up. LOCALAPPDATA is not
            # redirected: the launcher's leftover cleanup stays shared.
            env["STRATA_COMPONENTS_DIR"] = str(strata_fetcher.components_dir(self.install_dir()))
        return env

    async def _spawn(self, cmd: List[str], env: Dict[str, str]) -> asyncio.subprocess.Process:
        self._refuse_while_the_backend_stops()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            cwd=str(self.install_dir()),
            stdout=self._log_fh,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=_base._CREATION_NEW_PROCESS_GROUP,
        )
        self._register_child(proc, cmd)
        return proc

    def _output_log_paths(self) -> List[Path]:
        """The launcher's stdout and the engine's own log: the newer of the two is
        when the Strata tree last wrote."""
        return super()._output_log_paths() + [
            p for p in (getattr(self, "_engine_log_path", None),) if p is not None
        ]

    def _sample_free_commit(self) -> Optional[Dict[str, Any]]:
        reading = read_free_commit()
        if reading is not None:
            self.last_free_commit = {**reading, "at": time.monotonic()}
        return reading

    def start_cache_flags(self) -> Optional[Dict[str, Any]]:
        """The conversation cache flags in the start config the last launch used,
        keyed like the alias fields; None before a launch or when the file is unreadable.

        The slots stay None when neither the alias nor the base set them: the
        engine's own default (4) applies and the file names none."""
        path = self.start_config_used
        if path is None:
            return None
        try:
            args = json.loads(Path(path).read_text(encoding="utf-8")).get("args")
        except (OSError, ValueError, AttributeError):
            return None
        if not isinstance(args, list):
            return None
        flags = {"conversation_cache_mib": "--conversation-cache-mib",
                 "conversation_cache_slots": "--conversation-cache-slots",
                 **{k: v[0] for k, v in CACHE_ADMISSION_FLAGS.items()}}
        return {key: _number_or_raw(_flag_value(args, flag)) for key, flag in flags.items()}

    def log_start(self, cache_type, env, binary=None) -> None:
        c = self.config
        admission = cache_admission(c)
        logger.info(
            "strata[%s] starting on :%s (python=%s, config=%s, base=%s, "
            "conversation_cache_mib=%s beside %s, conversation_cache_slots=%s, "
            "conversation_cache_min_free_mib=%s (physical RAM floor), conversation_cache_min_tokens=%s, "
            "conversation_cache_park_gain=%s, max_context=%s, "
            "context_window=%s, vision=%s, control_vector=%s, pin=Strata %s (engine %s))",
            self.alias, self.port, binary, self.start_config_used,
            c.get("strata_base_config"), c.get("conversation_cache_mib"),
            describe_free_commit(self._sample_free_commit()),
            _base._fmt_knob(c.get("conversation_cache_slots")),
            admission["conversation_cache_min_free_mib"], admission["conversation_cache_min_tokens"],
            admission["conversation_cache_park_gain"],
            _base._fmt_knob(c.get("max_context")), _base._fmt_knob(c.get("context_window")),
            "base config" if c.get("vision") is None else c.get("vision"),
            "base config" if c.get("control_vector") is None else c.get("control_vector"),
            STRATA_RELEASE_TAG, STRATA_ENGINE_VERSION,
        )

    # --- lifecycle ----------------------------------------------------------------

    def _refusal(self) -> LlamaServerError:
        f = self.failure or {}
        return LlamaServerError(
            f"strata[{self.alias}] was stopped and DPC will not start it again: "
            f"{f.get('reason', 'reason not recorded')}. Check the machine and the install, "
            "then reset it explicitly",
            f.get("log_tail"),
        )

    async def _wait_in_the_card_queue(self):
        """A latched engine failure is refused at once: no wait in line ends it (ADR-044 point 3)."""
        if self.failure is not None:
            raise self._refusal()
        return await super()._wait_in_the_card_queue()

    async def _start_if_needed(self, request) -> Dict[str, Any]:
        """The launcher is up and its /props are returned; started if needed.

        Overrides the inherited one, which relaunches whenever the child's
        returncode is set: after an engine death DPC stops the launcher and a
        person, not this method, decides when it runs again (ADR-044 point 3).
        A launcher that exited on its own is recorded as such a death too —
        DPC's own stops clear `_proc`, so a dead `_proc` here was not asked to go.
        Only a launcher that had answered /props is a started engine: one that
        died inside its own start is that start's failure, not a death of the
        engine the next caller asks for (2026-10-22: a stale exit from 09:16 was
        charged to a peer's start at 10:16)."""
        async with self._start_lock_for(request):
            if self.failure is not None:
                raise self._refusal()
            if self._draining:
                raise self._draining_error()
            proc = self._proc
            if proc is not None and proc.returncode is None and self.props:
                return self.props
            if proc is not None and proc.returncode is not None:
                self._end_child(proc)
                if self.props:
                    await self._fail_closed(
                        f"the launcher exited on its own with {proc.returncode}", body=None, stop=True,
                    )
                    raise self._refusal()
                logger.warning(
                    "strata[%s]: the launcher of an unfinished start (pid %s) exited with %s "
                    "before it answered /props — that start's failure, not an engine death; "
                    "clearing it",
                    self.alias, getattr(proc, "pid", None), proc.returncode,
                )
                await self.stop()
            # A peer's call never starts the owner's engine (ADR-044 point 9):
            # this is the one place a start begins, so the rule holds whichever
            # door or retry the call came through. The peer policy's own start
            # (`start_for_peer`) runs unmarked, as the owner's call would.
            peer = peer_being_served()
            if peer is not None:
                raise PeerStartRefused(
                    f"strata[{self.alias}] is not running, and a call served to peer "
                    f"{peer} does not start it"
                )
            async with async_log_operation_resources(
                "engine_start",
                f"{getattr(self, 'ENGINE', 'strata')}[{getattr(self, 'alias', '?')}]",
            ):
                install_here = False
                fallback: Optional[Path] = None
                self._pin_root = None
                if self.install_is_the_pin():
                    # Before the card is claimed, and never a fetch on this loop: a missing
                    # pin is offered to the owner and refused, and neither asked for nor
                    # fetched for a peer. An installed engine of another backend than
                    # `strata_engine_backend` is missing. A retained pin that passed a
                    # start runs meanwhile; only the owner is asked, with "degrade".
                    try:
                        installed = await asyncio.to_thread(strata_fetcher.resolve_install, self.config)
                    except (ValueError, OSError) as e:
                        raise self._install_not_ready(e) from None
                    plan = await asyncio.to_thread(self._plan_pin_start, installed)
                    fallback = plan["fallback"]
                    if installed is None:
                        for_peer = _STARTED_FOR_PEER.get()
                        asks = for_peer is not None or _base._MODEL_DOWNLOAD_SERVICE is not None
                        if asks and plan["start"] is not None:
                            if for_peer is None:
                                await self._offer_new_pin(strata_fetcher, plan["start"])
                        elif asks:
                            await self._refuse_missing_pin(
                                strata_fetcher, STRATA_RELEASE_TAG, for_peer, sized_by_alias=True,
                            )
                        else:
                            install_here = True
                            fallback = plan["retained"]
                    if not install_here and plan["start"] is not None and _base._is_pin(plan["start"]):
                        self._pin_root = plan["start"]
                    if self._draining:
                        raise self._draining_error()
                await self._within(request, self._clear_unfinished_start())
                await self._within(request, self._await_predecessor())
                # Run after `_free_the_card`: unloading an idle holder frees host RAM/commit/CPU first;
                # if the threshold still refuses, neither engine remains loaded.
                prev_claims = set(_base._CARD_CLAIMS.keys())
                prev_swap = _base._LAST_SWAP
                await self._free_the_card(request)
                previous_unloaded = (_base._LAST_SWAP is not prev_swap) or bool(
                    prev_claims - set(_base._CARD_CLAIMS.keys())
                )
                await self._check_host_resources_before_start(previous_unloaded=previous_unloaded)
                self._claim_card()
                if request is not None:
                    request.passes()  # in the stretch of the claim: the next place reads it as busy
                try:
                    if install_here:
                        # No consent service bound: installed in a thread, and only now. The
                        # install holds one engine (Strata's updater keeps only the new and the
                        # previous one, and a start cannot be told a build), so a different
                        # backend replaces the whole install; with the card held and the
                        # superseded launcher gone, no launcher runs from what it replaces.
                        try:
                            root = await asyncio.to_thread(strata_fetcher.ensure_install, self.config)
                        except (ValueError, OSError, RuntimeError) as e:
                            raise self._install_not_ready(e) from None
                        if isinstance(root, Path) and _base._is_pin(root):
                            self._pin_root = root
                        if self._draining:
                            raise self._draining_error()
                    self.port = self.port or _free_port()

                    async def launch() -> Dict[str, Any]:
                        python = self.python_path()
                        script = self.server_script()
                        for needed in (python, script):
                            if not needed.exists():
                                raise LlamaServerError(
                                    f"strata[{self.alias}]: {needed} does not exist — is "
                                    f"{self.install_dir()} a Strata install with its venv set up?"
                                )
                        return await self._launch(python)

                    return await self._launch_unless_left_alone(self._launch_pin(launch, fallback))
                except BaseException:
                    self._release_card_unless_live()
                    raise

    # --- the running pin (B2 step 3) -------------------------------------------------

    def _pin_fetcher(self) -> Any:
        return strata_fetcher

    def _pin_tag(self) -> str:
        return STRATA_RELEASE_TAG

    def _pin_usable(self, root: Path) -> bool:
        """A retained Strata pin runs on its marker's word, not re-signed (the key may
        move with a bump): `strata_fetcher._retained_install_ok`."""
        return strata_fetcher._retained_install_ok(root, self.config)

    def _fault_is_oom(self, error: BaseException) -> bool:
        return False  # the OOM reading of a log tail is llama-server's

    def _rollback_lasts(self) -> str:
        return "until the alias is Reset or the backend restarts"

    async def _roll_back(self, error: BaseException, to_root: Path) -> None:
        # The refusal latched `failure`; the retained pin is tried once, and latches it
        # again as today if it fails too.
        self.failure = None
        await super()._roll_back(error, to_root)

    def _check_build_info(self, props: Any) -> None:
        """Strata's version check is `_check_version`, from /metrics."""

    def _expected_engine_version(self) -> Optional[str]:
        """Expected engine version: pin marker (else constant) in pin mode; live engine in checkout mode."""
        if not self.install_is_the_pin():
            return self.engine_version
        if self._pin_root is None:
            return STRATA_ENGINE_VERSION
        engine = (strata_fetcher.read_marker(self._pin_root) or {}).get("engine")
        version = engine.get("version") if isinstance(engine, dict) else None
        return str(version) if version else STRATA_ENGINE_VERSION

    def _install_not_ready(self, error: BaseException) -> LlamaServerError:
        return LlamaServerError(
            f"strata[{self.alias}]: DPC's own install of Strata {STRATA_RELEASE_TAG} "
            f"(engine {STRATA_ENGINE_VERSION}) is not ready: {error}"
        )

    def start_for_peer(self, peer_id: Optional[str]) -> bool:
        """Begin the owner's own start (`ensure_running`) in the background for a
        peer's request, without the peer mark; False when one is already under
        way (ADR-044 point 9, Mike's call 2026-10-20).

        The check and the task are made with no await between them, so
        concurrent peer requests begin one start. The peer is not made to wait:
        the policy answers it "loading", and the parking rule applies once the
        launcher is up."""
        task = self.peer_start_task
        if task is not None and not task.done():
            return False
        ctx = contextvars.copy_context()
        ctx.run(_PEER_CALL.set, None)
        ctx.run(_STARTED_FOR_PEER.set, peer_id or "peer")
        owner = _base._foreign_owner_loop()
        if owner is not None:
            # Called from a foreign loop: the start is begun on the owner loop,
            # held by the concurrent future, whose `done()` the check above reads.
            self.peer_start_task = ctx.run(
                asyncio.run_coroutine_threadsafe, self._start_for_peer(peer_id), owner,
            )
            return True
        self.peer_start_task = asyncio.get_running_loop().create_task(
            self._start_for_peer(peer_id), context=ctx,
        )
        return True

    async def _start_for_peer(self, peer_id: Optional[str]) -> None:
        try:
            await self.ensure_running()
        except Exception as e:
            # Nobody awaits this task: the failure is recorded here, and the
            # next peer request meets the state it left (failed, or stopped).
            logger.warning(
                "strata[%s]: the start begun for peer %s failed: %s",
                self.alias, peer_id or "unknown", e,
            )

    async def _launch(self, binary: Path, cache_type: Optional[str] = None) -> Dict[str, Any]:
        live = self._proc
        if live is not None and live.returncode is None:
            # The base's refusal, before the KV preparation resets the running launch's state.
            raise LlamaServerError(
                f"{self.ENGINE}[{self.alias}]: a child (pid {getattr(live, 'pid', None)}) "
                f"is still running on :{self.port}; refusing to start a second over it"
            )
        self._claim_card()
        self._kv_engine_loaded = False
        # The record outlives the process: no call sent before this launch is in the new engine.
        self._kv_loaded_mono = time.monotonic()
        try:
            # Clear the previous launch's engine metadata before pre-launch KV sweep so a
            # checkout restart after a rebuild never sweeps against a stale version.
            self.engine_version = None
            self._engine_drafting = None
            # Before the start config, which reads the outcome; the base's own call is skipped.
            await asyncio.to_thread(self._prepare_kv_snapshots)
            self.write_start_config(self.port)
            self.vram_released = None
            try:
                self._vram_free_before = await asyncio.to_thread(_base._free_vram_mib)
            except Exception:
                self._vram_free_before = None
            await self._declare_the_peak()
            try:
                props = await super()._launch(binary)
            except LlamaServerError as e:
                if getattr(e, "_build_fault", False):
                    raise self._with_arena_short_note(e) from e
                raise
        finally:
            self._kv_prepared = False  # the next launch prepares afresh
        proc = self._proc
        try:
            if await self._check_version() is None:
                # ADR-044 point 5: the smoke counts only after the version check,
                # because the mock engine answers /health and /props like a real
                # one. No version is refused like an engine death: stopped, and
                # not started again until a person resets it.
                await self._fail_closed(NO_ENGINE_VERSION, note=_NO_VERSION_NOTE, refused_start=True)
                raise _base._build_fault(self._refusal())
            await asyncio.to_thread(self._sweep_kv_for_live_version)
            failed = await self._smoke()
            if failed is not None:
                body = failed if exit_code_words(failed) else None
                await self._fail_closed(
                    f"{SMOKE_FAILED}: {failed}", body=body, note=None if body else _SMOKE_NOTE,
                    refused_start=True,
                )
                raise _base._build_fault(self._refusal())
        except BaseException:
            # Interrupted after /props (a cancelled caller during the version
            # check or the smoke): the launcher answers /props but was neither
            # smoked nor watched, and the next call would take it as running.
            # A no-op after `_fail_closed`, whose stop already cleared `_proc`.
            await self._stop_the_spawned(proc)
            raise
        self._kv_engine_loaded = True  # the smoke's call loaded the model, lazy_load or not
        self._kv_loaded_mono = time.monotonic()  # slot 0 holds the smoke's prompt, no call's
        self.log_ssd_tier()
        self._start_watch()
        return self.props or props

    async def _check_version(self) -> Optional[str]:
        """The real engine's version against the pinned one (ADR-044 point 5).

        Returns the version, or None when the launcher reports none — the
        caller fails closed on that. A mismatch with the pin warns on the
        owner's checkout and is refused on DPC's own install, whose engine is
        the pin by construction (fail-closed, both fingerprints named)."""
        version: Optional[str] = None
        try:
            metrics = await self._get("/metrics")
            engine = (metrics or {}).get("engine") or {}
            if isinstance(engine, dict) and engine.get("version"):
                version = str(engine["version"])
            self._note_engine_drafting(metrics)
        except Exception as e:
            logger.debug("strata[%s]: /metrics unreadable for the version: %s", self.alias, e)
        if version is None:
            build = (self.props or {}).get("build_info")
            if isinstance(build, str) and build.strip():
                version = build.strip()
                if version.lower().startswith("strata "):
                    version = version[len("strata "):].strip()
        self.engine_version = version
        expected = self._expected_engine_version()
        if version is None:
            logger.error(
                "strata[%s]: the launcher reports no engine version (/metrics engine.version "
                "and /props build_info are both absent) — this is what the mock engine "
                "looks like, and everything else it answers would pass; check that "
                "--engine strata reached it and that the engine is a real build",
                self.alias,
            )
            return None
        if version != expected and self.install_is_the_pin():
            await self._fail_closed(
                f"the engine reports version {version}, and DPC's own install runs only the pin",
                note=self._pin_fingerprints(version), refused_start=True,
            )
            raise _base._build_fault(self._refusal())
        if version != STRATA_ENGINE_VERSION:
            logger.warning(
                "strata[%s]: engine version %s is not the pinned engine %s (Strata %s) — "
                "starting anyway; this install is not the one DPC was tested against",
                self.alias, version, STRATA_ENGINE_VERSION, STRATA_RELEASE_TAG,
            )
        else:
            logger.info("strata[%s]: engine version %s (the pin, Strata %s)",
                        self.alias, version, STRATA_RELEASE_TAG)
        return version

    def _pin_fingerprints(self, version: str) -> str:
        """What a pin-mode start found against what the pin says."""
        found = f"found: engine {version}"
        root: Optional[Path] = None
        commit = "unknown"
        try:
            root = self.install_dir()
            engine = (strata_fetcher.read_marker(root) or {}).get("engine") or {}
            found += (f" (DPC's install marker: version {engine.get('version')}, build_id "
                      f"{engine.get('build_id')}, variant {engine.get('variant')}, folder {engine.get('folder')})")
            plat = strata_fetcher.platform_tag()
            # The package's own commit; a marker that names none lists the platform's.
            commit = (strata_fetcher.pinned_commit(plat, engine.get("backend"), engine.get("variant"))
                      or " or ".join(strata_fetcher.pinned_commits(plat)) or "unknown")
        except (LlamaServerError, ValueError, KeyError, AttributeError):
            pass
        pinned = f"pinned: Strata {STRATA_RELEASE_TAG}, engine {STRATA_ENGINE_VERSION}, build commit {commit}"
        return f"{found}; {pinned}" + (f"; delete {root} to fetch the pin again" if root else "")

    async def _smoke(self) -> Optional[str]:
        """The start smoke of ADR-044 point 5, run by `_launch` once per start
        and only after the version check.

        `/health`, `/props`, then two tool calls forced by name with no
        conversation checkpoint: thinking off, then thinking on at the effort
        the provider sends on a tools call of this alias (skipped when that
        effort is off, or no provider has wired it). Returns why it failed —
        /health not 200, /props not an object, an HTTP error, a malformed
        reply or no tool call at all — or None.

        Only warns, and serves: a call that ran past `smoke_timeout_s` (/health
        answers before the model is loaded, so the first call is the request
        that loads it, and a slow disk is not a broken engine), and a call
        that came back with another name or other arguments (the engine
        answered with a call, which is what the smoke asks of it), and a
        thinking call with no tool call and finish_reason `length` (the
        thinking spent the window; Ark's and Zcode's review). Every verdict on
        a missing call names the finish_reason and the tokens spent, every
        verdict names its call (thinking off, thinking on and its effort), and
        every call that ran carries its seconds: the thinking call is the only
        thinking-on call DPC makes to Strata, so its time is the price of
        thinking (Ark)."""
        t0 = time.monotonic()
        step = "/health"
        try:
            if not await self._health_ok():
                return "/health did not answer 200"
            step = "/props"
            props = await self._get("/props")
            if not isinstance(props, dict):
                return f"/props answered {type(props).__name__}, not an object"
            self.props = props
        except Exception as e:
            return _smoke_error(step, time.monotonic() - t0, e)
        model = str(self.config.get("model") or "strata")
        results = [("thinking off", await self._smoke_call(smoke_request(model)))]
        if results[0][1][0] == "failed":
            return f"the thinking-off call {results[0][1][1]}"
        effort = self._smoke_effort_kwargs()
        if isinstance(effort, str):
            results.append((f"thinking on: {effort}", None))
        else:
            label = f"thinking on ({(effort or {}).get('reasoning_effort') or 'template default'})"
            results.append((label, await self._smoke_call(smoke_request(model, True, effort), thinking=True)))
            if results[1][1][0] == "failed":
                return f"the {label} call {results[1][1][1]}"
        warn = any(r is not None and r[0] != "ok" for _label, r in results)
        (logger.warning if warn else logger.info)(
            "strata[%s]: start smoke passed in %.1fs (/health, /props); %s%s",
            self.alias, time.monotonic() - t0,
            "; ".join(f"{label}: {r[1] if r else 'not run'}" for label, r in results),
            " — serving anyway" if warn else "",
        )
        return None

    def _smoke_effort_kwargs(self) -> Any:
        """The thinking call's `chat_template_kwargs` (None: the template's
        default), or a str saying why that call is not run."""
        if self.smoke_effort is None:
            return "no provider wired its effort"
        try:
            kwargs = self.smoke_effort()
        except Exception as e:
            logger.warning("strata[%s]: the smoke could not read the alias's effort: %s", self.alias, e)
            return f"the alias's effort unreadable ({type(e).__name__})"
        if (kwargs or {}).get("enable_thinking") is False:
            return "the alias's effort is off"
        return kwargs

    async def _smoke_call(self, body: Dict[str, Any], thinking: bool = False) -> tuple:
        """One forced tool call of the smoke -> (verdict, words).

        `ok`, `surprise` (another name or other arguments), `timeout` and
        `window` serve; `failed` (an HTTP error, any other exception, no tool
        call) does not. `window` is the thinking call's only: no tool call
        with finish_reason `length`, the thinking having spent the window
        before the call's opening was written — a budget question, not an
        engine that cannot call. With any other finish_reason, or on the
        thinking-off call (64 tokens and nothing to think), no call fails."""
        import httpx

        t0 = time.monotonic()
        timeout = float(self.config.get("smoke_timeout_s") or 120.0)
        try:
            reply = await self._post("/v1/chat/completions", body, timeout)
            choice = ((reply or {}).get("choices") or [{}])[0] or {}
            calls = (choice.get("message") or {}).get("tool_calls")
        except httpx.TimeoutException as e:
            # The time it took, not only the limit: a connect timeout comes
            # back long before the limit, and the passed line carries each
            # call's latency (Ark: the thinking call's is the price of thinking).
            return "timeout", (
                f"no answer within {timeout:.0f}s ({type(e).__name__} after "
                f"{time.monotonic() - t0:.1f}s) — the first request after "
                "/health loads the model, so this may be a slow load, not a broken engine"
            )
        except Exception as e:
            return "failed", _smoke_error("", time.monotonic() - t0, e)
        elapsed = time.monotonic() - t0
        if not calls:
            finish = choice.get("finish_reason")
            spent = f"finish_reason {finish or 'absent'}, {_smoke_tokens(reply)}, {elapsed:.1f}s"
            if thinking and finish == "length":
                return "window", (
                    f"no tool call ({spent}) — the window ran out while thinking, before the "
                    "call was written; the budget or max_tokens is short, not the engine"
                )
            return "failed", f"came back with no tool call ({spent})"
        fn = (calls[0] or {}).get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (TypeError, ValueError):
            args = fn.get("arguments")
        if fn.get("name") != SMOKE_TOOL or args != {"status": "ok"}:
            return "surprise", (
                f"a surprise in {elapsed:.1f}s, the call came back as {fn.get('name')}"
                f"({json.dumps(args, default=str)[:200]}), not {SMOKE_TOOL}(status=\"ok\")"
            )
        return "ok", f"{SMOKE_TOOL} in {elapsed:.1f}s"

    async def _post(self, path: str, body: Dict[str, Any], timeout: float) -> Any:
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"http://127.0.0.1:{self.port}{path}", json=body)
            resp.raise_for_status()
            return resp.json()

    def _start_watch(self) -> None:
        if self._watch_task is not None and not self._watch_task.done():
            return
        self._watch_task = asyncio.get_running_loop().create_task(self._watch_engine())

    async def _watch_engine(self) -> None:
        """Poll the launcher's /metrics while it runs; fail closed on an engine death."""
        interval = float(self.config.get("engine_watch_interval_s") or 5.0)
        last_state: Optional[str] = None
        sent_seen = self._kv_last_sent()
        while True:
            await asyncio.sleep(interval)
            proc = self._proc
            if proc is None:
                return
            if proc.returncode is not None:
                self._end_child(proc)
                await self._fail_closed(f"the launcher exited on its own with {proc.returncode}")
                return
            self._sample_free_commit()
            try:
                metrics = await self._get("/metrics")
            except Exception as e:
                logger.debug("strata[%s]: /metrics read failed: %s", self.alias, e)
                continue
            self._note_cache_evictions(metrics)
            self._note_cache_view(metrics)
            state = ((metrics or {}).get("live") or {}).get("state")
            previous, last_state = last_state, state
            sent, last_sent = self._kv_last_sent(), sent_seen
            sent_seen = sent
            # A call of DPC's own between two polls, or one in flight, may be what loads it.
            quiet = self._in_flight == 0 and sent == last_sent
            if state is not None and state != "unloaded":
                self._note_engine_drafting(metrics)
                if previous == "unloaded" and quiet:
                    self._kv_loaded_mono = time.monotonic()  # loaded by nobody DPC served
                self._kv_engine_loaded = True
            if state == "unloaded" and self._kv_save_in_flight:
                # A save the engine ended in (a 500 naming its restart): the drain stops it next.
                logger.info("strata[%s]: the engine unloaded during a KV snapshot save; the stop "
                            "follows", self.alias)
                continue
            if state == "unloaded" and self._unload_expected():
                # Loaded before, unloaded now: the next owner call may restore into it. Only on
                # the change, and only with no call in flight or sent since the last poll: the
                # pin reports "unloaded" while a call's own load runs.
                if previous not in (None, "unloaded") and quiet and not self._draining:
                    self._kv_engine_fresh = True
                self._kv_engine_loaded = False
                continue
            if state == "unloaded":
                await self._fail_closed(
                    "the launcher reports the engine unloaded (/metrics live.state) and "
                    "no idle unload or lazy load is configured"
                )
                return

    def note_request_error(self, error: BaseException) -> Optional[str]:
        """The engine death a request's error names, or None.

        A 503 whose body names the engine's exit code is the launcher saying
        the engine died under that request (`EngineDied`); the next request
        would restart it."""
        code = _base_status_code(error)
        text = str(error)
        body = getattr(error, "body", None)
        if body is not None:
            text = f"{text} {body}"
        if code != 503:
            return None
        if "exit code" not in text and "stopped unexpectedly" not in text:
            return None
        return text

    @_base.on_the_owner_loop
    async def _fail_closed(
        self, observed: str, body: Optional[str] = None, stop: bool = True,
        note: Optional[str] = None, refused_start: bool = False,
    ) -> None:
        """Record an engine death with its reason and stop the launcher.

        `note` replaces the exit-code words and the commit-limit explanation,
        for a refusal that is not a death (no engine version reported).
        `refused_start` is a start the launcher did not pass (the version check,
        the smoke): the process registry records its stop `failed_start`. Any
        other caller reports an engine that was up and died: `engine_died`."""
        if self.failure is not None:
            return
        tail = self.tail_log(20) + self._tail_engine_log(20)
        if note is not None:
            words = None
            reason = f"{observed}; {note}"
        else:
            words = exit_code_words(body or "") or next(
                (w for w in (exit_code_words(line) for line in reversed(tail)) if w), None
            )
            before, after = self.last_free_commit, read_free_commit()
            reason = f"{observed}; {words or 'no exit code reported'}; {_commit_note(before, after)}"
        arena_note = self._arena_short_note() if refused_start else None
        if arena_note is not None:
            reason = f"{reason}. {arena_note}"
        self.failure = {
            "reason": reason,
            "exit_code": words,
            "free_commit": None if note is not None else {"before": before, "after": after},
            "observed": observed,
            "at": time.time(),
            "log_tail": tail[-12:],
        }
        logger.error(
            "strata[%s]: %s — %s. Stopping the launcher; DPC will not restart "
            "it until the failure is reset",
            self.alias, "engine death" if note is None else "start refused", reason,
        )
        if stop:
            if self._watch_task is asyncio.current_task():
                # The watcher failing closed itself: the stop's own task must not cancel it.
                self._watch_task = None
            # Shielded, as an interrupted start's stop is: a caller cancelled here
            # (an agent killed mid-call) must not leave the launcher running.
            await self._stop_shielded("failed_start" if refused_start else "engine_died")

    def reset_failure(self) -> Optional[Dict[str, Any]]:
        """Clear a recorded engine death so the next call may start the launcher.

        The only way out of the failed state; a person calls it."""
        previous, self.failure = self.failure, None
        if previous is not None:
            logger.warning("strata[%s]: engine-death failure reset by hand (was: %s)",
                           self.alias, previous.get("reason"))
        # A rollback to the retained pin ends here too: the next start tries the new pin.
        try:
            rolled = _base._ROLLBACKS.pop(_base._same_path(strata_fetcher.install_root()), None)
        except ValueError:
            rolled = None
        if rolled is not None:
            logger.warning("strata[%s]: the rollback from %s to %s reset by hand; the next start "
                           "tries %s again", self.alias, rolled["from"], rolled["to"], rolled["from"])
        return previous

    def _note_cache_evictions(self, metrics: Any) -> None:
        """Keep the cache's cumulative eviction count from a /metrics body."""
        cache = metrics.get("conversation_cache") if isinstance(metrics, dict) else None
        value = cache.get("evictions") if isinstance(cache, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            self._cache_evictions_polled = value

    def _note_cache_view(self, metrics: Any) -> None:
        """Keep the cache's occupancy from a /metrics body, and say it at INFO when
        `parked`, `slots`, `bytes` or `budget_mib` differ from the last line said.

        The launcher's numbers are its parse of the engine's own log lines
        (serve/server.py `ConvCacheLog` and `conversation_cache_view`, Strata v0.2.11),
        fresh as of the last cache event. One line per change, so a day's occupancy
        can be read from the log without one line per poll."""
        cache = metrics.get("conversation_cache") if isinstance(metrics, dict) else None
        if not isinstance(cache, dict):
            return
        self.cache_view = {
            **{k: cache.get(k) for k in (
                "enabled", "parked", "slots", "bytes", "budget_mib",
                "evictions", "parks", "restores", "last_event", "last_tokens",
            )},
            "at": time.monotonic(),
        }
        key = tuple(_whole_number(cache.get(k)) for k in ("parked", "slots", "bytes", "budget_mib"))
        if key == self._cache_view_logged:
            return
        self._cache_view_logged = key
        parked, slots, held, budget = key
        reading = read_free_commit_or_physical()
        logger.info(
            "strata[%s]: conversation cache parked=%s of slots=%s, %s of budget_mib=%s "
            "(evictions=%s, parks=%s, restores=%s, last %s %s tokens; free physical RAM %s)",
            self.alias, _fmt(parked), _fmt(slots),
            "unknown MiB" if held is None else f"{held >> 20} MiB", _fmt(budget),
            _fmt(cache.get("evictions")), _fmt(cache.get("parks")), _fmt(cache.get("restores")),
            cache.get("last_event") or "event", _fmt(cache.get("last_tokens")),
            "unread" if not reading else f"{reading['avail_phys_mib']} MiB",
        )

    # --- a call served to a peer, and the room it may park in (C2) --------------

    def _guest_entry_holder(self) -> Optional[str]:
        """The peer that holds the one guest entry, or None; an eviction since, or
        GUEST_ENTRY_IDLE_S without a call by the holder, dropped it.

        An eviction the engine log shows as spilled to the SSD tier took nothing: the entry
        can be read back. A spill is seen only as a line, and the SSD tier drops its oldest
        entries without one when its budget needs room, so GUEST_ENTRY_IDLE_S is what
        covers that."""
        entry = self._guest_entry
        if entry is None:
            return None
        self._scan_engine_log()
        then, now = entry.get("evictions"), self._cache_evictions_polled
        if then is not None and now is not None:
            spilled = self._ssd_spills_seen - entry.get("spills", 0)
            if now < then or now - then > spilled:
                self._guest_entry = None
                return None
        idle = time.monotonic() - entry["at"]
        if idle > GUEST_ENTRY_IDLE_S:
            self._guest_entry = None
            logger.info(
                "strata[%s]: the guest entry of peer %s is dropped: no call of its own for "
                "%d s (limit GUEST_ENTRY_IDLE_S %d s)",
                self.alias, entry["peer"], round(idle), round(GUEST_ENTRY_IDLE_S),
            )
            return None
        return entry["peer"]

    def _reserve_guest_entry(self, peer_id: str) -> None:
        """Make `peer_id` the holder of the one guest entry, as of now."""
        self._scan_engine_log()  # the spills before now are not "since the entry"
        self._guest_entry = {"peer": peer_id, "evictions": self._cache_evictions_polled,
                             "spills": self._ssd_spills_seen, "at": time.monotonic()}

    def note_guest_call(self, peer_id: str, size: Optional[int], checkpoint_on: bool) -> None:
        """Record a finished call served to `peer_id`: its size (prompt plus reply
        tokens; None when the call reported none) for the next estimate, and the
        guest entry. The entry is first reserved by `guest_checkpoint` when it
        decides on; a call with checkpointing on that finishes renews it (its
        park comes at the end of the call, after any eviction counted meanwhile);
        one with it off took back the peer's entry if it matched and parked
        nothing after it, so the peer holds none."""
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            sizes = (self._guest_sizes.pop(peer_id, []) + [size])[-2:]
            self._guest_sizes[peer_id] = sizes
            while len(self._guest_sizes) > _GUEST_SIZES_KEPT:
                self._guest_sizes.pop(next(iter(self._guest_sizes)))
        if checkpoint_on:
            self._reserve_guest_entry(peer_id)
        elif self._guest_entry is not None and self._guest_entry["peer"] == peer_id:
            self._guest_entry = None

    @_base.on_the_owner_loop
    async def guest_checkpoint(self, peer_id: str) -> bool:
        """Whether the call about to be served to `peer_id` goes out with
        checkpointing on (ADR-044, amendment 2026-11-13). One INFO line says the
        inputs and the answer; it names no agent or conversation, and no node
        but this peer.

        On only when the alias's `guest_conversation_cache` is on, the launcher's
        `/metrics` answers within GUEST_METRICS_TIMEOUT_S, no other peer holds the
        guest entry, an earlier call of this peer gives an estimate, and
        `guest_cache_room` finds room. Anything else is off."""
        read_ms: List[int] = []

        def say(on: bool, why: List[str], inputs: Optional[Dict[str, Any]] = None,
                estimate: Optional[Dict[str, Any]] = None) -> bool:
            i = inputs or {}
            est = estimate["mib"] if estimate else None
            parts = []
            if read_ms:
                # The read sits before every peer call on an engine that serves one
                # request at a time, so what it cost is part of the decision's record.
                parts.append(f"/metrics read took {read_ms[0]} ms")
            if i:
                parts.append(
                    f"slots: parked {_fmt(i.get('parked'))} - {i.get('own')} own + 2 (our live "
                    f"conversation, this snapshot) + {i.get('kept_free')} kept free = "
                    f"{_fmt(i.get('slots_needed'))} of {_fmt(i.get('slots'))}"
                )
                parts.append(
                    f"MiB: {_fmt(i.get('held_mib'))} held + {_fmt(est)} estimate of budget "
                    f"{_fmt(i.get('budget_mib'))}"
                )
                parts.append(
                    f"physical RAM: {_fmt(i.get('free_physical_mib'))} MiB free - {_fmt(est)} estimate "
                    f"against the floor {_fmt(i.get('floor_mib'))}"
                )
                parts.append(
                    "snapshot estimate: "
                    + (f"{estimate['mib']} MiB for {estimate['tokens']} tokens ({estimate['basis']})"
                       if estimate else "none")
                )
            logger.info(
                "strata[%s]: a call served to peer %s goes out with checkpointing %s "
                "(guest_conversation_cache)%s%s",
                self.alias, peer_id, "on" if on else "off",
                "".join(f"; {p}" for p in parts),
                "" if on else "; off because " + "; ".join(why),
            )
            return on

        if not self.config.get("guest_conversation_cache", True):
            return say(False, ["guest_conversation_cache is off on this alias"])
        started = time.monotonic()
        try:
            metrics = await asyncio.wait_for(self._get("/metrics"), GUEST_METRICS_TIMEOUT_S)
        except Exception as e:
            read_ms.append(round((time.monotonic() - started) * 1000))
            return say(False, [f"the launcher's /metrics did not answer ({type(e).__name__})"])
        read_ms.append(round((time.monotonic() - started) * 1000))
        if not isinstance(metrics, dict) or not isinstance(metrics.get("conversation_cache"), dict):
            return say(False, ["the launcher's /metrics has no conversation_cache"])
        self._note_cache_evictions(metrics)
        self._note_cache_view(metrics)
        engine = metrics.get("engine") if isinstance(metrics.get("engine"), dict) else {}
        floor = _whole_number(engine.get("conversation_cache_min_free_mib"))
        if floor is None:
            floor = cache_admission(self.config)["conversation_cache_min_free_mib"]
        holder = self._guest_entry_holder()
        estimate = guest_snapshot_estimate(self._guest_sizes.get(peer_id, []))
        reading = read_free_commit_or_physical()
        reasons, inputs = guest_cache_room(
            metrics["conversation_cache"],
            estimate_mib=estimate["mib"] if estimate else None,
            free_physical_mib=reading.get("avail_phys_mib") if reading else None,
            floor_mib=floor,
            own_entry=holder == peer_id,
        )
        if holder is not None and holder != peer_id:
            reasons.insert(0, "another peer holds the one guest entry")
        if estimate is None:
            reasons.insert(0, "no earlier call of this peer to estimate its snapshot from")
        if not reasons:
            # Reserved now, not when the call finishes: a call cancelled before its
            # usage chunk reaches no `note_guest_call`, and the engine may hold the
            # peer's session all the same. A reservation the call never uses goes
            # with the other release rules (this peer's next call out with
            # checkpointing off, an eviction since, GUEST_ENTRY_IDLE_S without a call
            # of its own, a new launch). Nothing awaits between the holder check above
            # and this line.
            self._reserve_guest_entry(peer_id)
        return say(not reasons, reasons, inputs, estimate)

    def _new_cache_evictions(self) -> int:
        """Evictions the engine counted since the last INFO record, as of the last poll.

        The poll runs every `engine_watch_interval_s`, so an eviction can be
        reported one call late. A smaller count than the one logged means the
        engine started over with an empty cache; that is said once, not rebased silently.

        This counter is the authoritative count: Strata's `evict_oldest()`, which
        `make_room()` calls (include/strata/core/conversation_cache.hpp), increments
        `evictions_` and prints nothing, so the text lines of `_CACHE_LOSS_KINDS`
        only name a reason for some of the evictions.

        The counter also counts an eviction that went to the SSD tier, nothing lost: those
        are taken off, as many as the engine log showed spilled and not set against an
        earlier count. A spill line written after the poll that counted its eviction is
        set against the next count instead.
        """
        self._scan_engine_log()
        polled = self._cache_evictions_polled
        self._eviction_netting = (0, 0)
        if polled is None:
            return 0
        if polled < self._cache_evictions_logged:
            logger.info("strata[%s]: engine eviction counter went from %d to %d; "
                        "the engine's counter started over",
                        self.alias, self._cache_evictions_logged, polled)
            self._cache_evictions_logged = 0
        delta = polled - self._cache_evictions_logged
        self._cache_evictions_logged = polled
        spilled = max(0, min(delta, self._ssd_spills_seen - self._ssd_spills_netted))
        self._ssd_spills_netted += spilled
        self._eviction_netting = (delta, spilled)
        return delta - spilled

    def _tail_engine_log(self, n: int = 12) -> List[str]:
        try:
            with open(self._engine_log_path, "rb") as f:
                lines = f.read().decode("utf-8", errors="replace").splitlines()
            return lines[-n:]
        except OSError:
            return []

    def _arena_short_note(self) -> Optional[str]:
        """The engine's arena warning of this launch and the field that answers it, or None.

        It is a warning, the load goes on and may die later of something else: the note
        quotes it and does not call it the cause. A launcher's last 12 lines usually miss
        it, which is why it is read here. Not an earlier start's line: from this launch on.
        One `_SCAN_CHUNK` (8 MiB) of it and no more: a warning past that is not seen, and no
        note is the worst of it."""
        try:
            with open(self._engine_log_path, "rb") as f:
                f.seek(0, 2)
                start = 0 if self._engine_start_offset > f.tell() else self._engine_start_offset
                f.seek(start)
                text = f.read(self._SCAN_CHUNK).decode("utf-8", errors="replace")
        except OSError:
            return None
        line = next((ln.strip() for ln in text.splitlines() if _ARENA_SHORT_RE.search(ln)), None)
        if line is None:
            return None
        return (
            f"At this start the engine wrote: \"{line}\". Those are the engine's numbers at that "
            "moment, not the Add Provider form's reading. The field to change: Resident budget, GiB "
            f"(resident_budget_gib, --resident-budget-gib) of alias '{self.alias}' in Providers"
        )

    def _with_arena_short_note(self, error: LlamaServerError) -> LlamaServerError:
        """`error`, a failed start, with `_arena_short_note` ahead of its log lines when there is one."""
        note = self._arena_short_note()
        if note is None:
            return error
        head = str(error).split("\n", 1)[0]
        return _base._build_fault(LlamaServerError(f"{head}. {note}", error.log_lines))

    # --- the conversation cache, read where Strata says it ----------------------

    def prime_restore_scan(self) -> None:
        """Watch the engine log from here on; the launcher log is primed beside it.

        The base primes `_log_path`, which for Strata is the launcher's stdout
        and never carries a cache event. Called at launch by the base `_launch`.
        """
        super().prime_restore_scan()
        self._cache_evictions_polled = None
        self._cache_evictions_logged = 0
        self._ssd_spills_seen = self._ssd_spills_netted = self._ssd_spills_said = 0
        self._eviction_netting = (0, 0)
        self._ssd_tier_unsaid = None
        self._cache_losses_unsaid = []
        self._ssd_read_backs_unsaid = []
        # A new launch starts with an empty cache: its first reading is said whatever it is.
        self.cache_view = None
        self._cache_view_logged = None
        self._guest_entry = None
        try:
            self._engine_scan_offset = self._engine_log_path.stat().st_size
        except OSError:
            self._engine_scan_offset = 0
        self._engine_start_offset = self._engine_scan_offset

    def _scan_engine_log(self) -> None:
        """Read the engine-log lines written since the last scan and sort them: a loss line
        (`_CACHE_LOSS_KINDS`) waits in `_cache_losses_unsaid`, an eviction spilled to the SSD
        tier is counted, a read-back from it waits in `_ssd_read_backs_unsaid`. Only whole
        lines are taken: the cursor stops after the last newline, so a line the engine is
        still writing is read next time, complete. Before the first launch, nothing."""
        offset = self._engine_scan_offset
        if offset is None:
            return
        try:
            with open(self._engine_log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                # The file shrank — rotated or truncated under us: watch what is
                # there now, including its first byte.
                start = 0 if offset > size else offset
                f.seek(start)
                data = f.read(self._SCAN_CHUNK)
        except OSError:
            return
        whole = data.rfind(b"\n") + 1
        if whole == 0 and len(data) == self._SCAN_CHUNK:
            whole = len(data)  # one line longer than the cap must not stall the cursor
        self._engine_scan_offset = start + whole
        for raw in data[:whole].decode("utf-8", errors="replace").splitlines():
            line = raw.strip()
            if cache_loss_kind(line) is not None:
                self._cache_losses_unsaid.append(line)
            elif _SSD_SPILLED_RE.search(line):
                self._ssd_spills_seen += 1
            elif _SSD_READ_BACK_RE.search(line):
                self._ssd_read_backs_unsaid.append(line)
            elif (m := _SSD_TIER_ON_RE.search(line)):
                self._ssd_tier_unsaid = (True, f"{m.group('dir')}, up to {m.group('mib')} MiB")
            elif (m := _SSD_TIER_OFF_RE.search(line)):
                self._ssd_tier_unsaid = (False, m.group("why").strip())

    def new_cache_losses(self) -> List[str]:
        """Engine-log lines since the last call where the cache gave a conversation up.

        Each line is one of the engine's own reasons (`_CACHE_LOSS_KINDS`): a
        parked conversation evicted, a snapshot not parked, a parked image
        discarded or not borrowable at restore, a conversation the SSD tier could not
        take or give back. Each ends in a re-prefill on a later call. `borrowed`,
        `parked`, `restored`, `spilled`, `read back` and `dropped ... superseded copy`
        lines are the cache working, not losing, and are left out.
        """
        if self._engine_scan_offset is None:
            self.prime_restore_scan()
            return []
        self._scan_engine_log()
        lost, self._cache_losses_unsaid = self._cache_losses_unsaid, []
        return lost

    def log_ssd_tier(self) -> None:
        """Say the tier as the engine's own start line has it, once per launch: INFO with its
        folder and cap; a no-tier line is INFO when the alias field is 0 and WARNING when the
        field asks for it (the field says on, the engine says off). Silent while the engine
        has printed neither line (the field at 0 makes it print none)."""
        self._scan_engine_log()
        seen, self._ssd_tier_unsaid = self._ssd_tier_unsaid, None
        if seen is None:
            return
        on, text = seen
        asked = conversation_spill_mib_of(self.config)
        if on:
            logger.info("strata[%s]: conversation cache: SSD tier in %s", self.alias, text)
        elif asked > 0:
            logger.warning("strata[%s]: conversation_spill_mib is %d MiB but the engine started with no "
                           "SSD tier: %s", self.alias, asked, text)
        else:
            logger.info("strata[%s]: conversation cache: no SSD tier: %s", self.alias, text)

    def log_restore_refusals(self) -> int:
        """Say what the conversation cache gave up since the last call; INFO.

        Keeps the base name because the provider asks for it by that name after
        every call; the count is the number of events, not of calls.
        """
        self.log_ssd_tier()
        lost = self.new_cache_losses()
        evictions = self._new_cache_evictions()
        # Matched by count and order, not by conversation: the engine names none at an eviction.
        counted, netted = self._eviction_netting
        netting = f" (evictions=+{counted} spilled=+{netted} lost=+{evictions})" if counted else ""
        spilled = self._ssd_spills_seen - self._ssd_spills_said
        self._ssd_spills_said = self._ssd_spills_seen
        read_back, self._ssd_read_backs_unsaid = self._ssd_read_backs_unsaid, []
        if spilled:
            logger.info(
                "strata[%s]: %d evicted conversation(s) spilled to the SSD tier since the last call "
                "(not lost)%s", self.alias, spilled, netting,
            )
        if read_back:
            logger.info(
                "strata[%s]: %d conversation(s) read back from the SSD tier since the last call: %s%s",
                self.alias, len(read_back), " | ".join(line[:300] for line in read_back[:_CACHE_LOSS_SHOWN]),
                f" (+{len(read_back) - _CACHE_LOSS_SHOWN} more in the engine log)"
                if len(read_back) > _CACHE_LOSS_SHOWN else "",
            )
        if lost:
            shown = [line[:300] for line in lost[:_CACHE_LOSS_SHOWN]]
            more = len(lost) - len(shown)
            kinds = Counter(cache_loss_kind(line) for line in lost)
            classes = ", ".join(f"{n} {kind}" for kind, n in kinds.most_common())
            logger.info(
                "strata[%s]: %d conversation-cache loss(es) since the last call (%s): %s%s%s",
                self.alias, len(lost), classes, " | ".join(shown),
                f" (+{more} more in the engine log)" if more > 0 else "",
                f"; engine eviction counter +{evictions}{netting}" if evictions else "",
            )
        elif evictions:
            # Slot and budget evictions leave no log line; only the counter has them.
            logger.info(
                "strata[%s]: engine eviction counter +%d since the last call, no loss line in the engine log%s",
                self.alias, evictions, netting,
            )
        return len(lost)

    # --- KV snapshots (ADR-044, amendment 2026-11-13) ---------------------------

    def _refuse_a_file_in_the_way(self, folder: Path) -> None:
        """A parent that exists as a file is a folder that cannot be made, refused with the
        OS error; `prepare_folder` alone would read it as a missing disk (off)."""
        parent = folder.parent
        if not parent.exists() or parent.is_dir():
            return
        try:
            folder.mkdir()
        except OSError as e:
            raise LlamaServerError(
                f"strata[{self.alias}]: cannot create the KV snapshots folder "
                f"slot_save_path {folder}: {e}"
            ) from None

    def _prepare_kv_snapshots(self) -> None:
        folder = self._kv_folder()
        if folder is not None and not self._kv_prepared:
            self._refuse_a_file_in_the_way(folder)
        super()._prepare_kv_snapshots()

    def _sweep_kv_for_live_version(self) -> None:
        """In checkout mode, sweep stale-version snapshots once `/metrics` names the live engine."""
        if self.install_is_the_pin() or not self.engine_version or self._kv_folder_off:
            return
        folder = self._kv_folder()
        if folder is None:
            return
        cap = _kv.cap_bytes_of(self.config)
        _kv.sweep(folder, alias=self.alias, now=time.time(),
                  expected=self._kv_expected_identity(), cap_bytes=cap)

    def _kv_expected_identity(self) -> Dict[str, Any]:
        """Engine version, model and the configured drafter; a key left out is not compared.
        Drafting auto has no drafter key: the engine's refusal at the restore deletes such a file."""
        identity: Dict[str, Any] = {}
        version = self._expected_engine_version()
        if version:
            identity["engine_version"] = version
        model = self._kv_model()
        if model:
            identity["model"] = model
        if drafting_error(self.config.get("drafting")) is None:
            drafter = drafting_choice(self.config.get("drafting"))
            if drafter:
                identity["drafter"] = drafter
        return identity

    def _kv_entry_identity(self) -> Dict[str, Any]:
        """What a snapshot is saved with: with drafting auto, the drafter the engine reported, so
        a later explicit choice of the same drafter keeps the file."""
        identity = super()._kv_entry_identity()
        if "drafter" not in identity and self._engine_drafting:
            identity["drafter"] = self._engine_drafting
        return identity

    def _kv_model(self) -> Optional[str]:
        """The model's first shard: the alias's `native_gguf`, else the base config's `--native`."""
        if self.config.get("native_gguf"):
            return str(self.config["native_gguf"])
        try:
            args = read_base_config(self.base_config_path())["args"]
        except (LlamaServerError, ValueError, KeyError, TypeError):
            return None
        return _flag_value([str(a) for a in args], "--native")

    def vram_reserve(self) -> Tuple[int, str]:
        """(MiB, source) of this alias's own reserve (`vram_reserve_of`): what the peer start gate
        subtracts from the card's total and what L11's fit counts for a Strata child (ADR-052 L11,
        "One reserve per engine"). Reads the base config only when the alias sets no value of its
        own: blocking, so an async caller runs it in a thread."""
        typed = self.config.get("vram_reserve_mib")
        if typed is not None and budget_error("vram_reserve_mib", typed) is None:
            return vram_reserve_of(self.config, None)
        try:
            args: Optional[List[Any]] = read_base_config(self.base_config_path())["args"]
        except (LlamaServerError, ValueError, KeyError, TypeError):
            args = None
        return vram_reserve_of(self.config, args)

    async def _declare_the_peak(self) -> None:
        """Size this start for ADR-052 L11 from the start config just written (`declared_peak_of`)."""
        try:
            total = await asyncio.to_thread(_base._total_vram_mib)
        except Exception:
            total = None
        self._declared_peak_at_launch, why = declared_peak_of(total, self._start_args)
        if self._declared_peak_at_launch is None:
            logger.info("strata[%s]: no declared VRAM peak for this start: %s", self.alias, why)
        else:
            logger.info("strata[%s]: declared VRAM peak %d MiB (%s)", self.alias,
                        self._declared_peak_at_launch, why)

    def _predicted_vram_at_launch(self, cache_type: Optional[str]) -> Optional[int]:
        """The base records this as `predicted_vram_mib` once the child answers `/props`; Strata has no
        KV ladder, so `cache_type` plays no part."""
        return self._declared_peak_at_launch

    def _expected_stop_s(self) -> float:
        """The last stop of a loaded engine, which holds the VRAM release wait (inside
        `_stop_child`); before one, the process's own 20 s plus that wait's bound. A stop of an
        idle-unloaded engine is never the measure."""
        if self._kv_loaded_stop_s is not None:
            return self._kv_loaded_stop_s
        return _base._STOP_CHILD_GRACE_S + float(self.config.get("vram_release_timeout_s") or 0)

    async def _kv_slot_to_save(self) -> tuple:
        """Slot 0, the only one Strata's session API saves, sized by the last call's prompt
        plus reply (None: size unknown). Nothing is live when the pin's `GET /slots` answers
        `[]` (the model unloaded) or slot 0's `n_prompt_tokens` is 0: serve/server.py v0.2.11,
        the `/slots` handler, "the running request's prompt size, kept after it ends"."""
        try:
            slots = await self.slots()
        except Exception as exc:
            return None, None, f"the slots could not be read ({exc})"
        if isinstance(slots, dict):
            slots = slots.get("slots") or []
        first = slots[0] if isinstance(slots, list) and slots else None
        try:
            held = int(first.get("n_prompt_tokens") or 0) if isinstance(first, dict) else 0
        except (TypeError, ValueError):
            held = 0
        if held <= 0:
            return None, None, None

        def count(value: Any) -> Optional[int]:
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

        record = _kv.engine_call_of(self.alias) or {}
        loaded_at, sent_at = self._kv_loaded_mono, record.get("sent_mono")
        if loaded_at is not None and not (isinstance(sent_at, (int, float)) and sent_at >= loaded_at):
            # The pin keeps `n_prompt_tokens` across an unload and a load: the slot is empty.
            # After a (re)start it holds the smoke's prompt: not the recorded call's either.
            # One clock tick counts as after (Windows' monotonic clock ticks every ~16 ms).
            return None, None, "the engine was reloaded after the last call"
        prompt, reply = count(record.get("prompt_tokens")), count(record.get("reply_tokens"))
        return 0, (prompt + (reply or 0) if prompt else None), None

    async def _slot_action(self, slot: int, action: str, filename: str,
                           timeout: float) -> tuple:
        """`POST /slots/0?action=…` as the base sends it: JSON and no Origin, which the pin's
        `_own_page` demands (415 / 403 otherwise). Strata has one slot."""
        if action == "save":
            self._kv_save_in_flight = True
        return await super()._slot_action(0, action, filename, timeout)

    async def _restore_kv_snapshot(self, entry: Dict[str, Any], *,
                                   timeout: Optional[float] = None) -> Dict[str, Any]:
        """After an idle unload the model is loaded first (`POST /load`): the pin's
        `slot_action` answers 503 "the model is not loaded" and loads nothing itself."""
        loaded = False
        if not self._draining and await self._engine_unloaded():
            loaded = await self._load_for_restore()
        # Synchronous from here to the restore's request: a call that took a slot meanwhile
        # (the restorer's own slot counts one) would be dropped by a restore beside it.
        if self._in_flight > 1 and not self._draining:
            reason = ("another call reached the engine during the load" if loaded
                      else "another call reached the engine before the restore")
            logger.info("%s[%s]: KV snapshot of conversation %s not restored: %s; kept",
                        self.ENGINE, self.alias, entry.get("conversation_id"), reason)
            return _base._kv_outcome(_base._KV_SKIPPED, reason)
        return await super()._restore_kv_snapshot(entry, timeout=timeout)

    async def _engine_unloaded(self) -> bool:
        """`/metrics` `live.state` is "unloaded" (as `_watch_engine` reads it)."""
        try:
            metrics = await self._get("/metrics")
            return metrics["live"]["state"] == "unloaded"
        except Exception:
            return False

    async def _load_for_restore(self) -> bool:
        """`POST /load`, bounded like a start; True when it loaded. A failure is logged and
        the restore then answers 503, which keeps the file."""
        wait = float(self.config.get("start_timeout_s") or STRATA_DEFAULTS["start_timeout_s"])
        logger.info("strata[%s]: loading the model before restoring a KV snapshot (it was unloaded)",
                    self.alias)
        try:
            await self._post("/load", {}, wait)
        except Exception as exc:
            logger.info("strata[%s]: POST /load failed (%s); the restore is tried as is", self.alias, exc)
            return False
        self._kv_engine_loaded = True
        self._kv_loaded_mono = time.monotonic()
        return True

    def _kv_last_sent(self) -> Optional[int]:
        """The ordering counter of the last call sent on this alias, or None."""
        return (_kv.engine_call_of(self.alias) or {}).get("sent")

    def _note_engine_drafting(self, metrics: Any) -> None:
        """The drafter the engine reports (`/metrics` engine.drafting); it can change at a restart."""
        engine = metrics.get("engine") if isinstance(metrics, dict) else None
        if isinstance(engine, dict) and isinstance(engine.get("drafting"), str):
            self._engine_drafting = engine["drafting"] or None

    def call_slot(self):
        if self._draining:
            raise self._draining_error()
        self._in_flight += 1
        self._peak_in_flight = max(self._peak_in_flight, self._in_flight)
        return self._StrataSlot(self)

    class _StrataSlot:
        """The base slot, and the one place every request's error passes through."""

        def __init__(self, supervisor: "StrataSupervisor"):
            self._supervisor = supervisor

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self._supervisor._in_flight -= 1
            if exc is not None:
                body = self._supervisor.note_request_error(exc)
                if body is not None:
                    await self._supervisor._fail_closed(
                        "a request got a 503 naming the engine's exit code", body=body,
                    )
            return False

    async def _stop_child(self) -> None:
        """Stop the launcher as the base does, then check that the card let go.

        Inside the base `stop`, so the card stays claimed until the check ends."""
        task, self._watch_task = self._watch_task, None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        self._kv_save_in_flight = False  # the watcher is gone: the save's stop is this one
        had_child = self._proc is not None and self._proc.returncode is None
        loaded, self._kv_engine_loaded = self._kv_engine_loaded, False
        began = time.monotonic()
        await super()._stop_child()
        if had_child or self._vram_free_before is not None:
            await self._verify_vram_released()
        if had_child and loaded and self._proc is None:
            # An unloaded engine stops in a second with the card already free: never the measure.
            self._kv_loaded_stop_s = time.monotonic() - began

    async def _verify_vram_released(self) -> Optional[bool]:
        """Wait, bounded, for free VRAM to return to its pre-start level (ADR-044 point 2)."""
        before = self._vram_free_before
        self._vram_free_before = None
        if before is None:
            self.vram_released = None
            self.last_stop_vram = {"before_mib": None, "after_mib": None, "released": None}
            logger.warning(
                "strata[%s]: no pre-start VRAM reading, so whether the card was released "
                "after the stop is unknown", self.alias,
            )
            return None
        tolerance = int(self.config.get("vram_release_tolerance_mib") or 0)
        deadline = time.monotonic() + float(self.config.get("vram_release_timeout_s") or 0)
        after: Optional[int] = None
        while True:
            try:
                # The stop's own reading of the card: let through the backend's stop.
                after = await asyncio.to_thread(_base._free_vram_mib, while_stopping=True)
            except Exception:
                after = None
            if after is not None and after >= before - tolerance:
                self.vram_released = True
                break
            if time.monotonic() >= deadline:
                self.vram_released = False if after is not None else None
                break
            await asyncio.sleep(1.0)
        self.last_stop_vram = {"before_mib": before, "after_mib": after, "released": self.vram_released}
        if self.vram_released is False:
            logger.error(
                "strata[%s]: the launcher exited but the card's free VRAM is %s MiB against "
                "%s MiB before the start — a strata.exe likely outlived it (the job object "
                "may not have applied); the card is NOT free until that process is gone",
                self.alias, after, before,
            )
        elif self.vram_released is None:
            logger.warning("strata[%s]: VRAM unreadable after the stop; release unknown", self.alias)
        return self.vram_released


def _pin_launcher_running() -> Optional[str]:
    """The alias of a live Strata launcher that runs DPC's own install, or None."""
    for sup, _state in _base._live_claims():
        proc = sup._proc
        if isinstance(sup, StrataSupervisor) and sup.install_is_the_pin() and proc is not None and proc.returncode is None:
            return sup.alias
    return None


# The install refuses to replace itself under a running launcher, whoever asks for it.
strata_fetcher._launcher_running = _pin_launcher_running


def _base_status_code(error: BaseException) -> Optional[int]:
    code = getattr(error, "status_code", None)
    if isinstance(code, int):
        return code
    response = getattr(error, "response", None)
    code = getattr(response, "status_code", None) if response is not None else None
    return code if isinstance(code, int) else None
