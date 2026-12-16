# dpc_client_core/providers/llamacpp_server_provider.py
"""
LlamaServerProvider — the thirteenth provider type: local inference through a
DPC-owned `llama-server` child (ADR-040, route b2).

The class inherits DeepSeekProvider for what is genuinely shared — the
Anthropic→OpenAI message/tool conversion, the retry-with-backoff scaffold, the
usage record — and overrides every part of that provider's *thinking dialect*,
because the two could not disagree more about who owns the effort vocabulary:

- DeepSeek speaks a seven-word wire with `thinking: {type: …}` blocks and a
  vendor that aliases efforts itself.
- llama-server with `--jinja` speaks **the model's own chat template**, and the
  template is the authority: it hard-raises on words it does not know
  (`high`/`max` → HTTP 500 from a jinja `raise_exception`, measured 2026-08-19
  on pin b10472) and defaults to `xhigh` byte-identically when nothing is sent.

So this provider never runs the shared `normalize_reasoning_effort`, which
folds `xhigh` into `high` — that fold is right for DeepSeek and Ollama and
would delete the top of this model's ladder before the template ever saw the
word. The translation table here is local, loud (one log line per alias), and
measured against the template, per Mike's 2026-08-19 direction that the
dictionary comes from the model's jinja file.

An alias with an `mmproj` and no `mmproj_kind` is read as `vision` on purpose:
aliases written before audio feed images, and audio is never offered on a guess.
A live child's `/props` `modalities` decide once it answers; an exited child's do not.
"""

import asyncio
import contextvars
import functools
import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import httpx
from openai import AsyncOpenAI

from .base import (AIProvider, EngineCountError, REASONING_OFF, declared_reasoning_words, image_base64,
                   image_blocks_in_turns, positive_ceiling, tool_use_of, with_tool_call_blocks)
from .deepseek_provider import DeepSeekProvider
from .loop_clients import LoopClients

from ..managers import kv_snapshots
from ..managers import llama_server_supervisor as _llama_server_supervisor_module
from ..managers.llama_server_supervisor import DEFAULTS as SUPERVISOR_DEFAULTS
from ..managers.llama_server_supervisor import (
    CardHeldError, InsufficientHostResourcesError, LlamaServerSupervisor, PinNotInstalledError, card_holders,
)
from ..managers.llama_server_supervisor import current_card_hold, peer_being_served
from ..managers.llama_server_supervisor import gguf_effort_dictionary, gguf_integer_keys
from ..managers.llama_server_supervisor import on_the_owner_loop, stop_by_hand, take_card_queue_place

logger = logging.getLogger(__name__)

# The wire messages of the call being made, set by `_ensure_for` around `_ensure()`:
# a test double that replaces `_ensure` takes no argument, so they ride beside it.
_WIRE_MESSAGES: contextvars.ContextVar = contextvars.ContextVar("dpc_llama_wire_messages", default=None)
# (id of the provider, sequence number) of the call `_ensure` noted in this task (ADR-044,
# KV snapshots, point 2): `_mark_sent` makes it the record inside the call slot, and
# `_record_usage` hands it the token counts. Per task, so two calls side by side never cross.
_ENGINE_CALL_SEQ: contextvars.ContextVar = contextvars.ContextVar("dpc_llama_engine_call_seq", default=None)
# Reason words of a restore's deletions that `kv_snapshots` has no constant for.
_PREFIX_MISMATCH = "prefix_mismatch"
_NO_ROOM_IN_AN_EMPTY_ENGINE = "no_room_in_an_empty_engine"
# How often a call that got the slot while its child went asks for the child again (the slot queue).
_SLOT_ASKS_AT_MOST = 5


def _in_one_slot_call(method):
    """An entry point is one call for the slot queue (ADR-044, amendment 2026-11-17, point 4): its
    one-call grant is minted before the first await and given back however the call ends."""

    @functools.wraps(method)
    async def entry_point(self, *args, **kwargs):
        with _llama_server_supervisor_module._one_slot_call():
            return await method(self, *args, **kwargs)

    return entry_point

# The template's own dictionary, measured 2026-08-19 on pin b10472 + qwen3.8:
# thinking scales 6 492 / 14 989 / 33 966 chars across these three words (5.2×),
# and the template default is `xhigh` — byte-identical to asking for it.
TEMPLATE_EFFORTS = ("low", "medium", "xhigh")

# The fleet's header words that the template refuses, mapped onto the nearest
# rung it has. `high` and `max` both land on `xhigh` because the model's ladder
# has no second-from-top to preserve — the cardinality fact from the 2026-08-19
# review: three levels on the model, five in our header.
FLEET_TO_TEMPLATE = {"high": "xhigh", "max": "xhigh"}

# What the server writes into the thinking just before it forces the
# end-of-thinking tag when `reasoning_budget_tokens` runs out. The server's own
# default is empty (`--reasoning-budget-message`, "default: none"), so a cut
# reads to the model as thought stopping mid-sentence; this line makes the cut
# read as its own decision to answer. It does not fix the reasoning-loss loop —
# the next round still starts without the notes that chose the tool
# (THE-MODEL-STARTS-EVERY-ROUND-WITHOUT-THE-REASONING-THAT-CHOSE-THE-TOOL).
# Per alias: `reasoning_budget_message` overrides it; an empty string sends none.
REASONING_BUDGET_MESSAGE = (
    "\n\nI have thought about this long enough; time to answer with what I have."
)

# One live child per alias across provider reloads. `save_config` drops old
# provider objects without closing them, and a dropped provider holding a
# 30 GB model would otherwise leak the child until process exit.
_ACTIVE_SUPERVISORS: Dict[str, LlamaServerSupervisor] = {}

# The supervisor keys that change what the child process would be started with.
_FLAG_KEYS = (
    "gguf_path", "binary_path", "n_ctx", "cache_type_k", "cache_type_v",
    "n_gpu_layers", "flash_attn", "mmproj", "spec_type", "spec_draft_n_max",
    "n_batch", "n_ubatch", "ctx_checkpoints", "checkpoint_min_step",
    "n_parallel", "kv_unified", "cache_reuse", "cache_ram_mib", "image_max_tokens",
    "slot_save_path", "jinja",
    "extra_args",
)


# What the alias's projector feeds, before a child's /props can say (`mmproj_kind`): an
# image projector (the default, every alias written before audio), an audio projector
# (Music Flamingo's `musicflamingo` mmproj), or one that does both (an omni model).
MMPROJ_VISION, MMPROJ_AUDIO, MMPROJ_BOTH = "vision", "audio", "vision+audio"
MMPROJ_KINDS = (MMPROJ_VISION, MMPROJ_AUDIO, MMPROJ_BOTH)

# The audio containers the pinned server decodes (b12110 tools/mtmd/mtmd-helper.cpp
# `audio_helpers::is_audio_file`: RIFF/WAVE, ID3 or an MPEG sync word, fLaC; miniaudio decodes
# them), read from the bytes' own header, never from a filename.
AUDIO_FORMATS = ("wav", "mp3", "flac")
# cpp-httplib's default request cap in the pinned build is 100 MiB (CPPHTTPLIB_PAYLOAD_MAX_LENGTH;
# tools/server does not raise it), and base64 makes the bytes 4/3 larger: 64 MiB of audio is a
# ~85 MiB body, under the cap with room for the prompt.
MAX_AUDIO_BYTES = 64 * 1024 * 1024


_NO_PROC_ATTR = object()


def mmproj_kind_of(alias: str, config: Dict[str, Any]) -> Optional[str]:
    """The alias's `mmproj_kind`, None when it names no projector. Absent means `vision`
    (aliases written before audio); a value outside `MMPROJ_KINDS` is refused, since a wrong
    word would offer images to a model that hears or the other way round."""
    raw = config.get("mmproj_kind")
    if raw is not None and raw not in MMPROJ_KINDS:
        raise ValueError(
            f"llamacpp_server provider '{alias}': mmproj_kind must be one of {list(MMPROJ_KINDS)}, "
            f"not {raw!r}")
    if not config.get("mmproj"):
        return None
    return raw or MMPROJ_VISION


def audio_format_of(data: bytes) -> Optional[str]:
    """`wav`, `mp3` or `flac` from the header bytes, the same checks the pinned server makes
    before it decodes; None for anything else."""
    head = bytes(data[:12])
    if len(head) < 12:
        return None
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    return None


def audio_part(audio: Union[bytes, bytearray, memoryview, str, Path], alias: str) -> Tuple[Dict[str, Any], int]:
    """`(the input_audio content part, the byte count)` for raw bytes or a local file path.

    The part is the OpenAI-compatible shape the pinned llama-server reads (b12110
    tools/server/server-common.cpp `oaicompat_content_load_media`, type `input_audio`):
    `{"type": "input_audio", "input_audio": {"data": <raw base64>, "format": <wav|mp3|flac>}}`.
    The server takes `data` (or `url`) as raw base64 or a data URI and decodes the container
    from its header; `format` is ignored there ("redundant") and sent for OpenAI-shaped
    readers. Refused here, before any call: a path that is not a file, an empty or oversized
    body, a container the server cannot decode. Each intermediate copy (a path's raw bytes,
    the base64 bytes) is dropped as soon as the next one exists, and a bytearray is read
    through a view rather than copied."""
    import base64

    if isinstance(audio, (str, Path)):
        path = Path(audio)
        if not path.is_file():
            raise ValueError(f"Provider '{alias}' was given an audio path that is not a file")
        size = path.stat().st_size
        if size > MAX_AUDIO_BYTES:
            raise ValueError(
                f"Provider '{alias}': the audio is {size / (1024 * 1024):.0f} MiB, above the "
                f"{MAX_AUDIO_BYTES // (1024 * 1024)} MiB a request to llama-server can carry")
        data = path.read_bytes()
    elif isinstance(audio, bytes):
        data = audio
    elif isinstance(audio, (bytearray, memoryview)):
        data = memoryview(audio).cast("B")
    else:
        raise ValueError(f"Provider '{alias}' was given audio that is neither bytes nor a file path")
    if not data:
        raise ValueError(f"Provider '{alias}' was given empty audio")
    if len(data) > MAX_AUDIO_BYTES:
        raise ValueError(
            f"Provider '{alias}': the audio is {len(data) / (1024 * 1024):.0f} MiB, above the "
            f"{MAX_AUDIO_BYTES // (1024 * 1024)} MiB a request to llama-server can carry")
    fmt = audio_format_of(data)
    if fmt is None:
        raise ValueError(
            f"Provider '{alias}' was given audio that is not WAV, MP3 or FLAC (the containers "
            "llama-server decodes); convert it first")
    size = len(data)
    encoded = base64.b64encode(data)
    del data
    text = encoded.decode("ascii")
    del encoded
    part = {"type": "input_audio", "input_audio": {"data": text, "format": fmt}}
    return part, size


def audio_record_part(part: Dict[str, Any], size: int) -> Dict[str, Any]:
    """The stand-in of an `input_audio` part for the call record and the KV prefix digests
    (`_ensure_for`): a hash and the size instead of the base64, so an attempt does not
    serialise the whole clip again to fingerprint it. The wire carries the part itself."""
    import hashlib
    data = part["input_audio"]["data"]
    return {"type": "input_audio", "input_audio": {
        "sha256_of_base64": hashlib.sha256(data.encode("ascii")).hexdigest(), "bytes": size,
        "format": part["input_audio"]["format"]}}


def _flags_of(config: Dict[str, Any]) -> tuple:
    """The flag-bearing keys, as the supervisor would merge them.

    The supervisor fills its DEFAULTS over the config it is handed, so an
    absent key and an explicitly-defaulted key must compare equal here —
    otherwise a reload of an unchanged alias would read as a flag change."""
    merged = {**SUPERVISOR_DEFAULTS, **{k: v for k, v in config.items() if v is not None}}
    return tuple(merged.get(k) for k in _FLAG_KEYS)


def _timings_from_response(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The child's own per-request timings, in this file's vocabulary.

    llama-server puts them in the response body, so they belong to the call
    that asked — the shared log cannot say that about anything.

    A rate the engine left null does not void the counters beside it: Strata
    sends `prompt_per_second: null` when `prompt_n` is 0, which is the fully
    cached request, and `cache_n` is the one number that says so.
    """
    if not raw:
        return None
    out: Dict[str, Any] = {}
    if raw.get("prompt_per_second") is not None:
        out["prefill_tok_s"] = int(raw["prompt_per_second"])
    if raw.get("predicted_per_second") is not None:
        out["decode_tok_s"] = int(raw["predicted_per_second"])
    if raw.get("prompt_n") is not None:
        out["engine_prompt_tokens"] = int(raw["prompt_n"])
    if raw.get("predicted_n") is not None:
        out["engine_gen_tokens"] = int(raw["predicted_n"])
    if raw.get("cache_n") is not None:
        out["engine_cached_tokens"] = int(raw["cache_n"])
    for key in ("prompt_ms", "predicted_ms"):
        if raw.get(key) is not None:
            out[key] = float(raw[key])
    drafted = raw.get("draft_n")
    if drafted:
        out["draft_acceptance"] = round(raw.get("draft_n_accepted", 0) / drafted, 3)
    return out or None


class LlamaServerProvider(DeepSeekProvider):
    """Local `llama-server` behind the OpenAI-compatible face.

    Lifecycle: the first call starts the child through `LlamaServerSupervisor`
    (fetch-verify the pin, spawn, /health, /props) and points an AsyncOpenAI
    client at `http://127.0.0.1:<port>/v1`; `close()` drains and stops the
    child. Nothing is listening until the first call, so loading this provider
    costs nothing on a box that never routes to it.
    """

    RETRY_LABEL = "llama-server"

    # The child this provider owns. ADR-044's Strata type names its own
    # supervisor, flag set and config check through these four hooks and keeps
    # everything else here: adoption, retirement, the registry, the dialect.
    SUPERVISOR_CLASS = LlamaServerSupervisor
    DEFAULT_REASONING_BUDGET_MESSAGE = REASONING_BUDGET_MESSAGE

    @classmethod
    def _check_config(cls, alias: str, config: Dict[str, Any]) -> None:
        if not config.get("gguf_path"):
            raise ValueError(
                f"llamacpp_server provider '{alias}' needs a gguf_path pointing "
                "at the model file to serve"
            )
        # The KV snapshots alias fields (ADR-044, KV snapshots, point 6): new, so a bad value
        # refuses. The folder is `_supervisor_config`'s: an alias saved before it was checked loads.
        errors = kv_snapshots.alias_field_errors(config)
        if errors:
            raise ValueError(f"llamacpp_server provider '{alias}' " + "; ".join(errors))

    @classmethod
    def _supervisor_config(cls, alias: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """The config the supervisor gets. A `slot_save_path` that is no KV snapshots folder
        (relative, a root, a system folder) passed before the check existed: such an alias
        still loads, with the folder left out, so saving is off and the child starts without
        `--slot-save-path`. The providers save refuses the value (`provider_list_errors`)."""
        problem = kv_snapshots.folder_error(config.get("slot_save_path"))
        if not problem:
            return config
        logger.warning("llamacpp_server '%s': %s; KV snapshots are off for this alias until it is fixed",
                       alias, problem)
        return {**config, "slot_save_path": None}

    @classmethod
    def _flag_signature(cls, config: Dict[str, Any]) -> tuple:
        return _flags_of(config)

    def _read_effort_dictionary(self, config: Dict[str, Any]):
        return gguf_effort_dictionary(config.get("gguf_path") or "")

    def __init__(self, alias: str, config: Dict[str, Any]):
        # AIProvider directly, not DeepSeekProvider.__init__: there is no API
        # key to require, and DeepSeek's effort normalisation must not run on
        # the configured word (see the module docstring for the xhigh fold).
        AIProvider.__init__(self, alias, config)

        self._check_config(alias, config)
        config = self._supervisor_config(alias, config)

        # Adopt a live child left by a previous load of the same alias when its
        # flags are unchanged (a reload must not re-load a 30 GB model), and
        # retire it loudly when they are not. A child of another class is never
        # adopted: an alias whose type changed keeps its name and nothing else.
        #
        # A supervisor with no child yet is adopted on the same terms: a call may be
        # waiting for the card in the line of ADR-044 (rule 14), and replacing it would
        # drain the supervisor that call asked and refuse it (2026-11-10). The one with no
        # child that is not adopted is a Strata launcher that stopped after an engine
        # death: its latched failure stays the owner's to reset (point 3), and a save has
        # always built a fresh supervisor for it, with nothing waiting on it (a latched
        # failure is refused at once).
        previous = _ACTIVE_SUPERVISORS.get(alias)
        if (
            previous is not None
            and getattr(previous, "failure", None) is None
            and type(previous) is self.SUPERVISOR_CLASS
            and self._flag_signature(previous.config) == self._flag_signature(config)
        ):
            self.supervisor = previous
            # Adoption keeps the running child, and used to keep the whole old
            # config with it — so a key that never reaches the command line was
            # typed, saved, and silently discarded. `start_timeout_s` and
            # `vram_overhead_mib` are such keys (neither is in _FLAG_KEYS), and the
            # provider form offers a control for each, which is what made the drop
            # visible. The flag-bearing subset is
            # equal by the branch condition above, so re-merging here cannot
            # change what the live child was started with; it only lets the
            # non-flag values move without paying for a model re-load.
            previous.config = previous.merge_config(config)
            if previous.props is not None:
                logger.info(
                    "llamacpp_server '%s': adopting the already-running llama-server "
                    "(flags unchanged by the config reload)",
                    alias,
                )
            else:
                logger.info(
                    "llamacpp_server '%s': adopting the supervisor that has no child yet "
                    "(flags unchanged by the config reload); %d request(s) waiting for the "
                    "card stay in line",
                    alias, previous.waiting_in_the_card_queue(),
                )
        else:
            if previous is not None and previous.props is not None:
                logger.warning(
                    "llamacpp_server '%s': flags changed by a config reload; the "
                    "old child will be stopped and the model re-loaded",
                    alias,
                )
            self.supervisor = self.SUPERVISOR_CLASS(alias, config)
            if previous is not None:
                # The successor must not spend VRAM until the predecessor has
                # finished its in-flight work and released the card — this card
                # cannot hold two copies of the model.
                self.supervisor.supersedes(self._retire(previous))
                # A request that has not started on the predecessor goes on under
                # the successor. Only for the same engine: a provider of another
                # class would be pointed at a launcher whose dialect it does not speak.
                if type(previous) is type(self.supervisor):
                    previous.superseded_by(self.supervisor)
                elif previous.waiting_in_the_card_queue():
                    logger.warning(
                        "llamacpp_server '%s': the alias changed engine (%s -> %s); the %d "
                        "request(s) waiting for the card on the old one are refused",
                        alias, previous.ENGINE, self.supervisor.ENGINE,
                        previous.waiting_in_the_card_queue(),
                    )
            elif _RETIRING:
                # A rename crosses the key. The old alias is gone from the
                # registry and the new one has never been in it, so the lookup
                # above misses and the successor used to start at once — beside
                # a predecessor that is still draining a generation and still
                # holding the card. The wait belongs to the card, not to the
                # name: whatever is retiring is what has to let go first.
                pending = [task for _s, task in _RETIRING.values() if not task.done()]
                if pending:
                    logger.info(
                        "llamacpp_server '%s': %d retired child(ren) still draining; "
                        "waiting for the card before starting",
                        alias, len(pending),
                    )
                    self.supervisor.supersedes(
                        asyncio.ensure_future(_watch_without_owning(pending))
                    )
        _ACTIVE_SUPERVISORS[alias] = self.supervisor

        self._port: Optional[int] = None
        self._loop_clients()

        self.max_tokens = config.get("max_tokens", 8192)
        self.thinking_enabled = bool(config.get("thinking", {}).get("enabled", True))
        # The configured effort stays raw: `xhigh` is legal here and must not
        # be folded to `high` on its way in.
        self._reasoning_effort_raw = config.get("reasoning_effort")
        # The words this model's own chat template accepts, read from the file
        # rather than from a table measured against one pin. The constants stay
        # as the fallback for a GGUF whose template does not guard the value.
        self._template_efforts = TEMPLATE_EFFORTS
        self._template_default: Optional[str] = None
        # Whether the words above came from this model or from the table. The UI
        # may only quote them as the model's when they were read from it.
        self._template_efforts_source = "fallback"
        dictionary = self._read_effort_dictionary(config)
        if dictionary:
            self._template_efforts, template_default = dictionary
            self._template_default = template_default
            self._template_efforts_source = "model"
            logger.info(
                "llamacpp_server '%s': the model's template accepts %s (default %s)",
                alias, "/".join(self._template_efforts), template_default or "unset",
            )
        self._reasoning_budget = config.get("reasoning_budget_tokens")
        # Absent means the module default; an empty string means no message.
        self._reasoning_budget_message = config.get(
            "reasoning_budget_message", self.DEFAULT_REASONING_BUDGET_MESSAGE
        )
        # Whether a replayed tool-call turn carries the notes that chose it
        # (`reasoning_content`, which this model's template renders as a prior-turn
        # `<think>` block). Off by default: it is a per-alias answer to an open
        # question — the model may hold the thread better, or anchor on its own
        # early reasoning and stop revising when a tool result contradicts it.
        self.preserve_reasoning = bool(config.get("preserve_reasoning", False))
        self._mmproj = config.get("mmproj")
        # What the projector feeds (images, audio or both) until a live child's /props says.
        self._mmproj_kind = mmproj_kind_of(alias, config)
        # What the alias asked the child to cap one image at, or None when the
        # flag is not sent. It is the configured value, not a read-back of what
        # the child kept; the pixel limit that follows from it is not computed
        # here.
        self.image_max_tokens = config.get("image_max_tokens")
        self.top_p = config.get("top_p")
        self.top_k = config.get("top_k")
        self._temperature_explicit = config.get("temperature")
        self.max_retry_seconds = config.get("max_retry_seconds", 600)

        # Present for the inherited DeepSeek scaffolding this class keeps;
        # every entry point that would use `client` is overridden below.
        self._last_thinking: Optional[str] = None
        self._last_usage: Optional[Dict[str, Any]] = None
        self._sampling_inert_logged = False
        self._cot_cache: Dict[str, str] = {}

        self._effort_translation_logged = False
        # Per-call words the template refused, each reported once.
        self._unaccepted_effort_warned: set = set()
        self._sampling_default_logged = False

    @staticmethod
    def _retire(supervisor: LlamaServerSupervisor) -> Optional["asyncio.Task"]:
        """Drain a superseded child without blocking construction.

        Drain rather than stop, on Mike's rule of 2026-08-22: a settings save
        is applied immediately, but the running child is only replaced once the
        answer it is generating has finished. `stop()` here used to send the
        signal at once, which killed an agent mid-generation — while `close()`
        twenty lines below already drained, so the right behaviour was in the
        file and simply not on this path.

        No deadline: the wait is exactly as long as the work. Returned so the
        successor can wait for the card to be free before it starts; process
        shutdown does not come through here, so this cannot hang the exit.

        When no loop is running (manager built outside an async context) there
        is nothing to schedule on, so the warning is the honest output and the
        OS reaps the child at process exit.
        """
        try:
            return asyncio.get_running_loop().create_task(supervisor.drain(timeout=None))
        except RuntimeError:
            logger.warning(
                "llamacpp_server '%s': no running loop to drain the superseded "
                "child; nothing here signals it and the OS reaps it at process "
                "exit",
                supervisor.alias,
            )
            return None

    # --- lifecycle -----------------------------------------------------------

    def _new_client(self) -> AsyncOpenAI:
        # The server ignores the key but the SDK insists on one.
        return AsyncOpenAI(api_key="local", base_url=f"http://127.0.0.1:{self._port}/v1")

    def _loop_clients(self) -> LoopClients:
        """The clients aimed at this child's port, one per event loop: an agent tool
        (describe_image) runs on a loop of its own, and a pooled connection belongs to
        the loop that opened it. Made on first touch so a test double built without
        `__init__` still works."""
        holder = self.__dict__.get("_clients")
        if holder is None:
            holder = self.__dict__["_clients"] = LoopClients(self._new_client)
        return holder

    @property
    def _openai(self) -> Optional[AsyncOpenAI]:
        """The running loop's client, None while there is none (not built yet, or reset)."""
        return self._loop_clients().peek()

    @_openai.setter
    def _openai(self, client: Optional[AsyncOpenAI]) -> None:
        # None forgets every loop's client; anything else is one pinned for all loops.
        if client is None:
            self._loop_clients().reset()
        else:
            self._loop_clients().pin(client)

    async def _ensure_running(self) -> Dict[str, Any]:
        """`ensure_running` of this provider's supervisor, and this provider follows the call if
        a settings save passed it on: a request that had not started on the supervisor that was
        replaced runs under the successor, so its port, its slot and its props are the
        successor's from here (`where_calls_go`)."""
        supervisor = self.supervisor
        props = await supervisor.ensure_running()
        # A test double standing in for a supervisor has no hand-over to follow.
        follow = getattr(supervisor, "where_calls_go", None)
        moved = follow() if follow is not None else supervisor
        if moved is not supervisor:
            self.supervisor = moved
            self._openai = None
        return props

    async def _ensure_for(self, messages: Optional[List[Any]]) -> AsyncOpenAI:
        """`_ensure` for a call that sends `messages`, its wire messages. They reach
        `_ensure` through `_WIRE_MESSAGES`, so a test double of `_ensure` with no
        argument keeps working; the call's record mark starts empty."""
        _ENGINE_CALL_SEQ.set(None)
        token = _WIRE_MESSAGES.set(messages)
        try:
            return await self._ensure()
        finally:
            _WIRE_MESSAGES.reset(token)

    async def _ensure(self, messages: Optional[List[Any]] = None) -> AsyncOpenAI:
        """The server is up (started if this is the first call) and the client
        aimed at it. Each retry re-runs this, so a child that died mid-call is
        restarted by the attempt that follows its connection error.

        Also the one place the last engine call is recorded, for every call, and
        where a KV snapshot is restored into an empty engine (ADR-044, KV
        snapshots, points 2 and 5). `messages` are the call's wire messages;
        None reads the ones `_ensure_for` set."""
        props = await self._ensure_running()
        await self._wait_for_the_slot()
        if self._port != self.supervisor.port:
            # A new port replaces the clients of every loop, not only this one's.
            self._port = self.supervisor.port
            self._openai = None
        client = self._loop_clients().get()
        if messages is None:
            messages = _WIRE_MESSAGES.get()
        await self._note_engine_call(messages)
        return client

    async def _wait_for_the_slot(self) -> None:
        """The slot queue (ADR-044, amendment 2026-11-17, point 5): the card first, the slot second,
        then the record and the switch. A call that got the slot while its child went asks
        `ensure_running` again and keeps the slot (point 4), a few times at most."""
        for _ in range(_SLOT_ASKS_AT_MOST):
            sup = self.supervisor
            if not isinstance(sup, LlamaServerSupervisor) or await sup._take_the_slot():
                return
            await self._ensure_running()

    # --- KV snapshots: the last-call record and the restore ----------------------

    def _caller_of_this_call(self) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        """(caller kind, agent id, conversation id, peer id) of the call being made, read
        from its own context. A peer's call holds no card; a gateway client's hold carries
        its `caller`; an owner's hold on this alias is an agent's turn or the owner's chat.
        No hold (a background call), a hold on another alias, a description's borrow or a
        marked background call names no conversation."""
        peer = peer_being_served()
        if peer is not None:
            return "peer", None, None, peer
        hold = current_card_hold()
        if hold is None:
            return None, None, None, None
        # A gateway hold sets `caller`, even an empty name: never an owner's chat. The caller's
        # id is kept in `peer_id`, so a later rule can tell gateway clients apart.
        caller = getattr(hold, "caller", None)
        if caller is not None:
            return "gateway", None, None, caller or None
        base = _llama_server_supervisor_module
        borrow = getattr(hold, "borrow", None)
        if (
            not getattr(hold, "live", False)
            or getattr(hold, "alias", None) != self.alias
            or (borrow is not None and getattr(borrow, "alias", None) == self.alias)
            or base._CARD_BORROW.get()
            or base._BACKGROUND_CALL.get() is not None
        ):
            return None, None, None, None
        agent_id = getattr(hold, "agent_id", None)
        conversation_id = getattr(hold, "conversation_id", None)
        if agent_id:
            return "agent", agent_id, conversation_id, None
        return kv_snapshots.OWNER_CHAT_KIND, None, conversation_id, None

    def _mark_sent(self) -> None:
        """The call `_ensure` noted reaches the engine now: it becomes the alias's record.
        Called inside the call slot, before the request goes out; a call refused or
        cancelled before its slot never becomes the record."""
        mark = _ENGINE_CALL_SEQ.get()
        sent = getattr(kv_snapshots, "mark_sent", None)
        if mark is None or mark[0] != id(self) or sent is None:
            return
        try:
            sent(self.alias, mark[1])
        except Exception:
            logger.debug("'%s': the call could not be marked sent", self.alias, exc_info=True)

    @staticmethod
    def _fingerprint_of(messages: Optional[List[Any]]) -> Optional[Dict[str, Any]]:
        """The measurement-only fingerprint of a call's messages; None when it cannot be made."""
        if messages is None:
            return None
        try:
            return kv_snapshots.message_fingerprints(messages)
        except Exception:
            logger.debug("KV snapshot fingerprint not computed", exc_info=True)
            return None

    async def _note_engine_call(self, messages: Optional[List[Any]]) -> None:
        """Record this call as the alias's last, then restore its conversation's KV
        snapshot when the engine is empty and the call is the owner's; otherwise hand a
        switch to the supervisor (`_kv_at_a_switch`). Neither runs while
        the supervisor drains. A failed restore never fails the call (the call runs cold);
        a cancellation is the exception: it is logged and re-raised, so the call is
        cancelled with the restore it was awaiting. Every end of a restore that was
        possible says so in one INFO line."""
        sup = self.supervisor
        if getattr(sup, "_draining", False) is True:
            self._say_drain_skips_the_restore(sup, messages)
            return
        kind, agent_id, conversation_id, peer = self._caller_of_this_call()
        try:
            # What the slot holds now: the last call marked sent, read before this one is noted.
            outgoing = kv_snapshots.engine_call_of(self.alias)
        except Exception:
            outgoing = None
        try:
            # The turn base, not the whole list: the next turn never replays this one's tool
            # rounds (ADR-044, amendment of 2026-11-16). No user message: the whole list.
            prefix = (kv_snapshots.prefix_digest(messages, kv_snapshots.base_end(messages) or None)
                      if messages is not None else None)
            seq = kv_snapshots.note_engine_call(
                self.alias, caller_kind=kind, agent_id=agent_id, conversation_id=conversation_id,
                peer_id=peer, prefix=prefix,
                fingerprint=self._fingerprint_of(messages), at=time.time(),
            )
        except Exception:
            logger.warning("'%s': the last engine call could not be recorded", self.alias, exc_info=True)
            seq = None
        if isinstance(seq, int) and not isinstance(seq, bool):
            _ENGINE_CALL_SEQ.set((id(self), seq))
        if getattr(sup, "_kv_engine_fresh", False) is not True:
            await self._kv_at_a_switch(sup, outgoing, kind, agent_id, conversation_id, peer, messages)
            return
        # Any call fills the empty engine; cleared before the await, so one call restores.
        sup._kv_engine_fresh = False
        if not (kv_snapshots.is_owner_kind(kind) and conversation_id and messages is not None):
            # Said once, so the policy is not read as a failed restore.
            what = (f"{kind} call" if kind and not kv_snapshots.is_owner_kind(kind)
                    else f"{kind or 'background'} call with no conversation")
            article = "an" if what[0] in "aeiou" else "a"
            logger.info("%s: the empty engine was filled by %s %s; no restore until the engine is empty again",
                        self.alias, article, what)
            return
        if getattr(sup, "_in_flight", None) != 0:
            self._say_not_restored(agent_id, conversation_id, "another call is already in the engine")
            return
        try:
            await self._restore_into_an_empty_engine(sup, agent_id, conversation_id, messages)
        except asyncio.CancelledError as exc:
            # A BaseException: `except Exception` below never sees it. The supervisor names the
            # cancel it caught inside the engine request; this line covers the rest.
            if not getattr(exc, "kv_restore_logged", False):
                logger.info("%s: KV snapshot restore cancelled (agent %s conversation %s); "
                            "the call is cancelled with it", self.alias, agent_id or "-", conversation_id)
            raise
        except Exception:
            logger.warning("'%s': the KV snapshot restore failed; the call runs cold", self.alias, exc_info=True)

    async def _kv_at_a_switch(self, sup: Any, outgoing: Optional[Dict[str, Any]], kind: Optional[str],
                              agent_id: Optional[str], conversation_id: Optional[str], peer: Optional[str],
                              messages: Optional[List[Any]]) -> None:
        """A switch on llama-server (plan 2026-11-17, slice 1): the supervisor saves the outgoing
        slot and restores the incoming conversation before this call goes out. A call that is no
        switch passes only while a switch holds the alias, and a peer's or gateway client's never
        waits. Strata is a later slice. A failure never fails the call; a cancellation does."""
        at_a_switch = getattr(sup, "kv_at_a_switch", None)
        if at_a_switch is None or getattr(sup, "ENGINE", None) != LlamaServerSupervisor.ENGINE:
            return
        if kv_snapshots.folder_of(self.alias) is None:
            return
        lock = getattr(sup, "_kv_switch_lock", None)
        waits = kind not in ("peer", "gateway") and isinstance(lock, asyncio.Lock) and lock.locked()
        # A switch restore since the record's call: slot 0 no longer holds it, so even that
        # conversation's own next call is a restore candidate.
        restore_since = getattr(sup, "_kv_restore_since", None)
        lost = callable(restore_since) and restore_since(outgoing) is not None
        if not (waits or LlamaServerSupervisor._kv_saves_at_a_switch(outgoing, agent_id, conversation_id)
                or LlamaServerSupervisor._kv_restores_at_a_switch(None if lost else outgoing, kind, agent_id,
                                                                  conversation_id, messages)):
            return
        try:
            await at_a_switch(caller_kind=kind, agent_id=agent_id, conversation_id=conversation_id,
                              peer_id=peer, messages=messages)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("'%s': the KV snapshot step at a switch failed; the call goes on", self.alias,
                           exc_info=True)

    def _say_not_restored(self, agent_id: Optional[str], conversation_id: Optional[str], reason: str) -> None:
        """The one INFO line of a restore that did not run, so the log never ends silent."""
        logger.info("%s: KV snapshot not restored: %s (agent %s conversation %s)",
                    self.alias, reason, agent_id or "-", conversation_id or "-")

    def _say_drain_skips_the_restore(self, sup: Any, messages: Optional[List[Any]]) -> None:
        """A drain refuses every call's record and restore, and a drain lasts many calls: say it
        once per launch, and only when a restore was possible (a fresh engine, an owner call of a
        conversation), so a peer or a background call during a drain adds nothing."""
        if getattr(sup, "_kv_engine_fresh", False) is not True or messages is None:
            return
        kind, agent_id, conversation_id, _ = self._caller_of_this_call()
        if not (kv_snapshots.is_owner_kind(kind) and conversation_id):
            return
        if kv_snapshots.first_this_launch(self.alias, "restore skipped: draining"):
            self._say_not_restored(agent_id, conversation_id, "the engine is draining")

    async def _restore_into_an_empty_engine(
        self, sup: Any, agent_id: Optional[str], conversation_id: str, messages: List[Any],
    ) -> None:
        """Look the conversation up in the alias's folder, check its prefix, and restore it
        through `sup._restore_kv_snapshot` inside a call slot, so a drain that begins waits
        for it and one already begun refuses it. The supervisor classifies the answer, logs
        it and drops a refused or missing file; a prefix mismatch, and llama-server's "no
        room" in an empty engine, are deleted here."""
        alias = self.alias
        folder = kv_snapshots.folder_of(alias)
        restore = getattr(sup, "_restore_kv_snapshot", None)
        folder_off = getattr(sup, "_kv_folder_off_this_launch", None)
        if folder is None or restore is None:
            self._say_not_restored(agent_id, conversation_id, "this alias has no KV snapshots folder to restore from")
            return
        if kv_snapshots.off_reason(alias) == kv_snapshots.FOLDER_MISSING or (folder_off is not None and folder_off() is True):
            self._say_not_restored(agent_id, conversation_id, "the KV snapshots folder is off this launch")
            return
        key = f"agent={agent_id or '-'} conv={conversation_id}"
        entry = await asyncio.to_thread(
            kv_snapshots.lookup, folder, alias=alias, agent_id=agent_id,
            conversation_id=conversation_id, now=time.time(),
        )
        if entry is None:
            # Only an owner call of a conversation reaches here, so a miss is that conversation
            # having no snapshot (never saved, expired or deleted), not a peer's or a background call.
            self._say_not_restored(agent_id, conversation_id, "no snapshot of this conversation in the index")
            return
        name = entry.get("file")
        # Measurement only: set beside the `at save` line to see which indices moved.
        fingerprint = self._fingerprint_of(messages)
        if fingerprint is not None:
            try:
                logger.info("%s: KV snapshot prefix at restore: agent %s conversation %s file %s saved_k %s %s",
                            alias, agent_id or "-", conversation_id, name, entry.get("prefix_messages"),
                            kv_snapshots.fingerprint_words(fingerprint))
            except Exception:
                logger.debug("KV snapshot prefix line not written", exc_info=True)
        if not kv_snapshots.matches(entry, messages):
            # llama-server only: a turn base that differs is restored when its common messages pay
            # (ADR-044, amendment of 2026-11-17); Strata keeps the exact match.
            common_part = getattr(sup, "_kv_common_part", None)
            part = (await common_part(folder, entry, messages)
                    if common_part is not None and getattr(sup, "ENGINE", None) == LlamaServerSupervisor.ENGINE
                    else None)
            if part is not None:
                logger.info("%s: KV snapshot %s (%s) partly matches: %s: %s", alias, name, key, part[1],
                            "restoring" if part[0] else "deleted, the call runs cold")
            if part is None or not part[0]:
                await asyncio.to_thread(kv_snapshots.remove_entry, folder, name, reason=_PREFIX_MISMATCH)
                if part is None:
                    logger.info("%s: KV snapshot %s (%s) not restored: the prefix moved since the save; "
                                "deleted, the call runs cold", alias, name, key)
                kv_snapshots.note_restore(alias, {"outcome": _PREFIX_MISMATCH, "bytes": entry.get("bytes"),
                                                  "ms": None, "reason": "prefix mismatch, deleted"})
                return
        # Asked again after the awaited lookup, with no await before the slot: a call that
        # entered meanwhile has filled the engine, and a drain refuses the restore.
        if getattr(sup, "_in_flight", None) != 0 or getattr(sup, "_draining", False) is True:
            logger.info("%s: KV snapshot %s (%s) not restored: %s; kept", alias, name, key,
                        "the engine began to stop" if getattr(sup, "_draining", False) is True
                        else "another call reached the engine first")
            return
        try:
            slot = sup.call_slot()
        except Exception as e:  # draining: the refusal says so
            logger.info("%s: KV snapshot %s (%s) not restored: %s", alias, name, key, e)
            return
        async with slot:
            answer = await restore(entry)
        outcome = answer.get("outcome") if isinstance(answer, dict) else None
        if outcome == kv_snapshots.NO_ROOM and getattr(sup, "ENGINE", None) == LlamaServerSupervisor.ENGINE:
            # llama-server answers "No available space in KV cache or invalid slot save file" for
            # both; in an empty engine it is the file, and keeping it would fail every start.
            await asyncio.to_thread(kv_snapshots.remove_entry, folder, name, reason=_NO_ROOM_IN_AN_EMPTY_ENGINE)
            logger.info("%s: KV snapshot %s (%s) deleted: no room in an empty engine, read as a bad file",
                        alias, name, key)

    async def close(self) -> None:
        """Stop the child, then hand the registry back.

        The order is the whole point. This used to pop the supervisor out of
        `_ACTIVE_SUPERVISORS` on the first line and only then close the HTTP
        client — so when the client raised, the drain two lines below never
        ran and `stop_all_supervisors`, the sweep that exists precisely to
        catch a child nobody holds any more, found an empty registry and
        stopped nothing.

        Measured 2026-08-23, 16:13:59: `Error closing provider 'qwen3.8 27b
        Mythos': Event loop is closed`, then `LLMManager shutdown complete`
        with no `llama-server ... stopped` line at all. The child from 15:43
        on port 59649 outlived the service, the next start put a second
        27B server on the same card, and the card looked like it was never
        releasing anything. The safety net was removed by the same call that
        then fell.

        So: the client close can fail as loudly as it likes, the drain runs in
        `finally`, and the registry entry is surrendered last — a child that
        is still running stays reachable from the sweep until it is not.
        """
        try:
            if self._openai is not None and hasattr(self._openai, "close"):
                await self._openai.close()
        except Exception as exc:
            # A dead event loop is the known case (an async tool runs its
            # handler on a throwaway loop, and the client cached here was
            # built on it) but any failure here is survivable — the child is
            # what matters, and it is stopped below either way.
            logger.warning(
                "llamacpp_server '%s': closing the HTTP client failed (%s); "
                "stopping the child anyway",
                self.alias, exc,
            )
        finally:
            self._openai = None
            # drain, not bare stop: in-flight calls get to finish before the
            # child is asked to flush and exit.
            await self.supervisor.drain(timeout=120.0)
            # Only now, with the child actually stopped, is the registry entry
            # surrendered. If the drain above raised, this line is skipped on
            # purpose: the entry stays, `stop_all_supervisors` gets its turn,
            # and a child that cannot be stopped is at least logged as one
            # rather than leaving the process silently.
            if _ACTIVE_SUPERVISORS.get(self.alias) is self.supervisor:
                _ACTIVE_SUPERVISORS.pop(self.alias, None)

    # --- the thinking dialect -------------------------------------------------

    def _template_effort(self, requested: Optional[str]) -> Optional[str]:
        """One header word → one word the template accepts (or `off`, or None).

        A per-call word beats the alias config; a per-call word the template
        cannot take falls back to the alias's word from AI Providers, and None
        everywhere means nothing is sent — which the template answers with its
        own default. Mike's call, team chat 308, 2026-12-16."""
        if requested is None:
            return self._accepted_effort(self._reasoning_effort_raw)
        word = self._accepted_effort(requested)
        if word is not None or not str(requested).strip():
            return word
        fallback = self._accepted_effort(self._reasoning_effort_raw)
        said = str(requested).strip().lower()
        # With no alias word the old path stands: Strata names its default itself.
        if fallback is None or said in self._unaccepted_effort_warned:
            return fallback
        self._unaccepted_effort_warned.add(said)
        logger.warning(
            "%s '%s': effort '%s' is not a word this model's template accepts (%s) — "
            "sending %s, the alias's own setting in AI Providers",
            type(self).__name__, self.alias, said,
            "/".join(self._template_efforts), fallback,
        )
        return fallback

    def _accepted_effort(self, raw: Optional[str]) -> Optional[str]:
        """`raw` as a word the template accepts, `off`, or None."""
        word = (raw or "").strip().lower()
        if word == REASONING_OFF:
            return REASONING_OFF
        if word in self._template_efforts:
            return word
        if word in FLEET_TO_TEMPLATE:
            mapped = FLEET_TO_TEMPLATE[word]
            # A fold onto a rung this model does not have would be the one thing
            # the template refuses outright, so it is dropped instead.
            if mapped not in self._template_efforts:
                logger.warning(
                    "llamacpp_server '%s': effort '%s' folds to '%s', which this "
                    "model's template does not accept (%s) — sending nothing",
                    self.alias, word, mapped, "/".join(self._template_efforts),
                )
                return None
            if not self._effort_translation_logged:
                self._effort_translation_logged = True
                logger.info(
                    "llamacpp_server '%s': effort '%s' -> '%s' — the template's "
                    "dictionary is %s and refuses other words with HTTP 500 "
                    "(measured 2026-08-19)",
                    self.alias, word, mapped, "/".join(self._template_efforts),
                )
            return mapped
        return None

    # The answer reserve of the budget clamp: a budget that leaves no room
    # for content turns "empty answer by truncation" into "clipped answer" —
    # strictly better, and the heavy-turn cure is max_tokens, not a smaller
    # budget (review, 2026-08-20).
    BUDGET_ANSWER_RESERVE = 2048

    def _build_extra_body(
        self,
        reasoning_effort: Optional[str] = None,
        reasoning_budget_tokens: Optional[int] = None,
        effective_max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """The llama-server request-body dialect.

        `chat_template_kwargs.reasoning_effort` is how `--jinja` servers take
        the effort; `enable_thinking` is the off switch (verification of the
        off path is the cheap probe left open in ADR-040 step 3 — until it
        runs, this line is design pinned by tests, not by a measurement).
        `reasoning_budget_tokens` rides top-level, per-request: a per-call
        value beats the alias config, and neither is sent when thinking is
        off. The budget is what keeps the template default (`xhigh`) from
        spending a whole output window thinking and answering nothing — the
        233K Probe D failure mode."""
        word = self._template_effort(reasoning_effort)
        body: Dict[str, Any] = {}
        if word == REASONING_OFF:
            body["chat_template_kwargs"] = {"enable_thinking": False}
            return body
        if word:
            body["chat_template_kwargs"] = {"reasoning_effort": word}
        budget = (
            reasoning_budget_tokens
            if reasoning_budget_tokens is not None
            else self._reasoning_budget
        )
        # The budget is sent even when no effort word was: the template's own
        # default is `xhigh`, and capping only named efforts would leave the
        # strongest thinking as the one unbounded path — exactly backwards.
        if word != REASONING_OFF and budget:
            # The clamp: thinking must leave room for the answer inside the
            # output window it shares. A budget above the window never binds
            # (the window ends first) — measured live: budget 10000 at
            # max_tokens 8192 thought 19 019 chars and answered nothing.
            # effective_max_tokens is the SAME number the request carries
            # (per-call in plain/vision, the alias field in tools/stream) —
            # a clamp reading a different window than the wire diverges from
            # the request it guards.
            if effective_max_tokens is not None:
                budget = min(int(budget), effective_max_tokens - self.BUDGET_ANSWER_RESERVE)
                if budget <= 0:
                    budget = 1
            body["reasoning_budget_tokens"] = int(budget)
            # Only beside a budget: with no cut there is nothing to announce.
            if self._reasoning_budget_message:
                body["reasoning_budget_message"] = self._reasoning_budget_message
        return body

    def _effort_label(self, requested: Optional[str], extra_body: Dict[str, Any]) -> str:
        """What the usage line says this call asked for — read out of the body
        that was actually built, for the same reason as DeepSeek's: the two
        silences (`off` sent something; nobody sent anything) must not read
        the same."""
        kwargs = extra_body.get("chat_template_kwargs", {})
        if kwargs.get("enable_thinking") is False:
            return REASONING_OFF
        return kwargs.get("reasoning_effort", "server-default")

    def _served_effort(self, extra_body: Dict[str, Any]) -> Optional[str]:
        """The rung this call ran on, read out of the body that was sent.

        Not `_effort_label` beside it, which is written for a person reading the
        burn history and says `server-default` where nobody asked — a word of no
        ladder. This one is written for the usage row: a word this model's
        template accepts, `off`, or None where no word describes the call.

        The body and the request differ, which is why this reads the body: a
        door deriving the word from the alias's configuration names a rung the
        entry point did not run.
        """
        kwargs = extra_body.get("chat_template_kwargs", {})
        if kwargs.get("enable_thinking") is False:
            return REASONING_OFF
        word = kwargs.get("reasoning_effort")
        if word:
            return word
        # The template's own default ran. Named only where it was read from the
        # model: a fallback table must not reach a row wearing the model's name.
        return declared_reasoning_words(self)[1]

    def _sampling_params(
        self,
        temperature_override: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sampling is always sent: unlike DeepSeek's inert-while-thinking
        dial, this server honours it. `top_k` rides along because the model
        card puts it in its prescription (thinking mode: temperature 1.0,
        top_p 0.95, top_k 20, min_p 0) and a sampling half-configured is how
        a probe ends up greedy without anyone saying so."""
        params: Dict[str, Any] = {"temperature": self._effective_temperature(temperature_override)}
        if self.top_p is not None:
            params["top_p"] = self.top_p
        if self.top_k is not None:
            params["top_k"] = self.top_k
        if (
            not self._sampling_default_logged
            and temperature_override is None
            and self._temperature_explicit is None
            and self.top_p is None
            and self.top_k is None
            and self._template_effort(reasoning_effort) != REASONING_OFF
        ):
            self._sampling_default_logged = True
            logger.info(
                "llamacpp_server '%s': no sampling configured on the alias; using "
                "temperature %s with vendor defaults. The Qwen3.8 card prescribes "
                "temperature 1.0, top_p 0.95, top_k 20, min_p 0 for thinking mode — "
                "set them on the alias unless this model's card says otherwise.",
                self.alias, params["temperature"],
            )
        return params

    def _sampling_on_the_wire(
        self,
        extra_body: Dict[str, Any],
        sampling: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Sampling params the OpenAI SDK can type, plus the ones it cannot.

        `top_k` is not an SDK kwarg — sent top-level it is the 18:43 TypeError
        — but the server reads it fine from the JSON body, so it rides in
        extra_body beside the thinking dialect."""
        if "top_k" in sampling:
            extra_body["top_k"] = sampling.pop("top_k")
        return sampling

    def _effective_temperature(self, override: Optional[float] = None) -> float:
        if override is not None:
            return override
        if self._temperature_explicit is not None:
            return self._temperature_explicit
        return 1.0

    def effective_settings(self) -> Dict[str, Any]:
        """Every dial this server is actually sent, and the file behind the name.

        A temperature always: `_sampling_params` sends one on every call, the
        1.0 nobody configured included. `variant` is the GGUF's file name — the
        quantisation a guest is choosing between lives in it, and the directory
        it sits in is this machine's business and stays off the row.
        """
        settings: Dict[str, Any] = {"temperature": self._effective_temperature()}
        if self.top_p is not None:
            settings["top_p"] = self.top_p
        if self.top_k is not None:
            settings["top_k"] = self.top_k
        ceiling = positive_ceiling(self.max_tokens)
        if ceiling is not None:
            settings["max_output_tokens"] = ceiling
        variant = Path(self.config.get("gguf_path") or "").name
        if variant:
            settings["variant"] = variant
        return settings

    @classmethod
    def _is_retryable(cls, error: Exception) -> bool:
        """500 stays out of the retryable set: the template's refusal of an
        unknown effort word arrives as HTTP 500 with a deterministic jinja
        exception, and retrying it just burns the backoff budget to hear the
        same refusal again. A card held by the other engine is the same: it
        stays held until a person acts (ADR-044 point 4), and so is a pin that
        is not installed: only the owner's download brings it. A second generation
        after a stream broke would write its text behind the first's."""
        if isinstance(
            error,
            (CardHeldError, InsufficientHostResourcesError, PinNotInstalledError, _StreamBrokenAfterADelta),
        ):
            return False
        if isinstance(error, _StreamBrokenBeforeADelta):
            return True
        code = cls._error_status_code(error)
        if code == 500:
            return False
        if code is not None:
            return code in {429, 502, 503, 504}
        if isinstance(error, (ConnectionError, OSError)) or type(error).__name__ in (
            "APIConnectionError", "APITimeoutError",
        ):
            return True
        err_str = str(error).lower()
        if "internal server error" in err_str:
            return False
        if any(p in err_str for p in (
            "bad gateway", "service unavailable",
            "timed out", "timeout", "connection reset", "connection error",
            "overloaded", "rate limit",
        )):
            return True
        return bool(re.search(r'\b(429|502|503|504)\b', err_str) and
                    any(w in err_str for w in ("status", "error code", "http")))

    @staticmethod
    def _speed_payload(
        prompt_tokens: int,
        completion_tokens: int,
        elapsed_s: Optional[float],
        t_first_chunk_s: Optional[float],
        alias: str,
        model: str,
    ) -> Dict[str, Any]:
        """Per-call speed for the live counter (llama.cpp only; Ollama is out
        of scope by decision). Wall-clock, advisory, not exact: it includes
        RTT to the local server and interpreter pauses; the t0 is taken AFTER
        the server is ensured and the slot entered, so cold start and slot
        queue stay OUT of the number (a cold first call would otherwise read
        as a slow model). The streaming path gets the prefill/decode split
        from the first chunk's arrival (everything before it is prefill);
        non-streaming calls carry total throughput only — a fabricated split
        would be an instrument that looks precise and is not.

        The pinned server exposes no timing surfaces (/slots carries token
        counts only, /metrics is 501 on this pin), so wall-clock boundaries are
        the honest source."""
        if not elapsed_s or elapsed_s <= 0:
            return {}
        out: Dict[str, Any] = {
            "alias": alias,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "elapsed_s": round(elapsed_s, 1),
            "total_tok_s": int((prompt_tokens + completion_tokens) / elapsed_s),
        }
        if t_first_chunk_s and t_first_chunk_s > 0 and (elapsed_s - t_first_chunk_s) > 0:
            out["prefill_tok_s"] = int(prompt_tokens / t_first_chunk_s)
            out["decode_tok_s"] = int(completion_tokens / (elapsed_s - t_first_chunk_s))
        return out

    def _record_usage(
        self,
        raw_usage: Any,
        *,
        path: str,
        conversation_id: Optional[str] = None,
        tool_calls: int = 0,
        images: int = 0,
        tools: int = 0,
        effort: Any = "server-default",
        served_effort: Optional[str] = None,
        reasoning_text: Optional[str] = None,
        elapsed_s: Optional[float] = None,
        t_first_chunk_s: Optional[float] = None,
        finish_reason: Optional[str] = None,
        max_tokens: Optional[int] = None,
        engine_timings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Same accounting as the parent, under this provider's own name — the
        burn history is grepped by that prefix, and a local box joining the
        `DeepSeek usage:` series would mislabel every line it wrote.

        The pinned server never fills `completion_tokens_details` (measured
        live, 2026-08-20 local wall clock — the A/B ran at 01:36, the vision
        probe of the previous evening at 23:38 was 08-19: different events
        across local midnight, not a drift; 11.8K chars of thinking,
        `reasoning=0` in usage), so when the split is absent and the message
        carried a reasoning block, the reasoning tokens are estimated from
        the text — chars/4, marked `split=estimated` — rather than letting
        the burn history stay blind to the one lever it pays for. The
        estimate is script-blind by design (Cyrillic undercounts ~3-4x,
        TOKEN-ESTIMATE-IS-BLIND-TO-SCRIPT): the total `completion_tokens`
        stays exact so burn cost is never distorted, and the marker says
        what is estimated.

        The estimate is bounded by that exact total, because the convention
        here is `includes` and a part cannot exceed the whole it is inside —
        unbounded, chars/4 read 24 tokens of thinking inside a 22-token
        completion on both nodes on 2026-09-14. `thinking_source` carries which
        of the two made the number, so a reader is not left inferring it from a
        log marker.

        `images` and `tools` are what the call carried — pictures sent, tools
        offered — beside the `tool_calls` the model made: a screenshot beside
        the tools and a text-only call cost differently, and the line is where
        the burn history tells them apart. Counted, never quoted."""
        usage = self._usage_from_response(raw_usage) if raw_usage is not None else None
        if usage is None:
            return {}
        estimated = clamped = False
        if not usage.get("reasoning_tokens") and reasoning_text:
            exact = usage["completion_tokens"]
            guess = max(1, len(reasoning_text) // 4)
            clamped = guess > exact
            usage["reasoning_tokens"] = min(guess, exact)
            usage["content_tokens"] = exact - usage["reasoning_tokens"]
            if usage["reasoning_tokens"]:
                usage["thinking_source"] = "estimated"
            estimated = True
        # The server's `completion_tokens` counts every decoded token and the
        # reasoning block is parsed out of that same text (the subtraction
        # above depends on it): a missing split is not a missing convention.
        if usage.get("output_includes_thinking") == "unknown":
            usage["output_includes_thinking"] = "includes"
        # The rung, for whoever writes the row: the label below is prose.
        usage["served_effort"] = served_effort
        # Why the caller gets to see it: `length` is the only signal that
        # separates "the model was cut at the ceiling" from "the model
        # finished on its own", and the two need opposite repairs. It sits on
        # resp.choices[0] on every path and was read by nobody, so a sleep
        # synthesis that died at the cap could not say so — three readers
        # argued for a day over which of the two had happened.
        if finish_reason is not None:
            usage["finish_reason"] = finish_reason
        # The ceiling belongs beside the count it bounds: completion == cap is
        # the fallback truncation signal for the day finish_reason comes back
        # empty, and a count without its window is a number the reader has to
        # already know the answer to. Each call site passes the same
        # expression its request carries as max_tokens.
        if max_tokens is not None:
            usage["max_tokens"] = max_tokens
        self._last_usage = usage
        # The live conversation's size for a save at the next stop (ADR-044, KV snapshots,
        # point 4), handed to the record this call's `_ensure` wrote.
        mark = _ENGINE_CALL_SEQ.get()
        if mark is not None and mark[0] == id(self):
            try:
                kv_snapshots.note_engine_tokens(
                    self.alias, mark[1], usage["prompt_tokens"], usage["completion_tokens"])
            except Exception:
                logger.debug("'%s': the call's tokens could not be recorded", self.alias, exc_info=True)
        # The engine's own per-task timings give every path the phase
        # split, not just the streaming one: the agents' tools path has no
        # first-chunk boundary. The response carries them for the call that
        # asked, so there is nothing to attribute; the log scrape stays as a
        # fallback for a build that does not send them, and it is the one
        # that cannot tell two concurrent tasks apart.
        #
        # Read outside the client-clock guard below: the counters and the raw
        # milliseconds are the engine's word and depend on no clock of ours, so
        # a call whose wall-clock reads zero or was never taken (a stub, a
        # coarse timer) must not erase them from the row.
        timings = _timings_from_response(engine_timings)
        if timings is None and hasattr(self.supervisor, "last_task_timings"):
            try:
                timings = self.supervisor.last_task_timings()
            except Exception:
                timings = None
        if timings:
            for key in ("prompt_ms", "predicted_ms"):
                if key in timings:
                    usage[key] = timings[key]
            # What the engine re-evaluated against what we sent. The
            # response states the reused count outright; from the log it can
            # only be derived, because the child logs a prompt-cache load
            # solely when it FAILS (server-context.cpp:328, b10809).
            prefilled = timings.get("engine_prompt_tokens")
            if prefilled is not None and usage["prompt_tokens"] > 0:
                usage["prefilled_tokens"] = prefilled
                reused = timings.get("engine_cached_tokens")
                usage["cached_tokens"] = (
                    reused if reused is not None
                    else max(0, usage["prompt_tokens"] - prefilled)
                )
        # The speed payload is derived from OUR clock, so it alone waits for it.
        if elapsed_s is not None and elapsed_s > 0:
            speed = self._speed_payload(
                usage["prompt_tokens"], usage["completion_tokens"],
                elapsed_s, t_first_chunk_s, self.alias, self.model or "",
            )
            if timings:
                if "prefill_tok_s" in timings and "decode_tok_s" in timings:
                    speed.update({
                        "prefill_tok_s": timings["prefill_tok_s"],
                        "decode_tok_s": timings["decode_tok_s"],
                        "speed_source": "engine",
                    })
                # Speculation was measured once, on one synthetic prompt, and the
                # figure decided a default. The child has been printing its own
                # counters per task all along; carrying them here makes the knob
                # answerable from production instead of from a probe.
                for key in ("draft_acceptance", "draft_tokens_per_pass", "draft_n_max"):
                    if key in timings:
                        speed[key] = timings[key]
            usage["speed"] = speed
        # A refused restore is not ours to prevent — nothing in this package
        # asks for one; the engine tries it on its own prompt-cache lookup and
        # only logs the failure, into a file nobody reads. Saying it here is
        # what turns a silent re-prefill into a named event.
        if hasattr(self.supervisor, "log_restore_refusals"):
            try:
                self.supervisor.log_restore_refusals()
            except Exception:
                logger.debug("restore-refusal scan failed", exc_info=True)
        cached = usage.get("cached_tokens")
        spd = usage.get("speed") or {}
        logger.info(
            "llamacpp usage: alias=%s conv=%s prompt=%d, completion=%d "
            "(reasoning=%d/content=%d%s), images=%d tools=%d, tool_calls=%d, effort=%s, path=%s"
            "%s%s%s",
            self.alias, conversation_id or "-", usage["prompt_tokens"],
            usage["completion_tokens"], usage["reasoning_tokens"],
            usage["content_tokens"],
            ", split=estimated (clamped to completion)" if clamped
            else ", split=estimated" if estimated else "",
            images, tools, tool_calls, effort, path,
            f", finish={finish_reason}" if finish_reason else "",
            "" if cached is None else
            f", prefilled={usage['prefilled_tokens']} of {usage['prompt_tokens']}"
            f" (reuse={100 * cached / usage['prompt_tokens']:.1f}%)",
            "" if "draft_acceptance" not in spd else
            f", draft={100 * spd['draft_acceptance']:.1f}% at n={spd.get('draft_n_max', '?')}"
            + ("" if "draft_tokens_per_pass" not in spd
               else f" ({spd['draft_tokens_per_pass']:.2f} tok/pass)"),
        )
        return usage

    # --- capability surface ----------------------------------------------------

    def _live_modality(self, name: str) -> Optional[bool]:
        """`/props` `modalities.<name>` of a live child (`vision`, `audio`, `video`; b12110
        server-context.cpp writes all three from the loaded projector), None while no child
        has answered or the key is absent. An exited or stopped child is no child, as in
        `_reported_window`. A supervisor double with no `_proc` attribute is read by its props."""
        sup = self.supervisor
        if sup is None:
            return None
        proc = getattr(sup, "_proc", _NO_PROC_ATTR)
        if proc is None or (proc is not _NO_PROC_ATTR and getattr(proc, "returncode", None) is not None):
            return None
        props = getattr(sup, "props", None)
        if not props:
            return None
        modal = props.get("modalities")
        if not isinstance(modal, dict) or name not in modal:
            return None
        return bool(modal.get(name))

    def _configured_kind(self) -> Optional[str]:
        kind = self.__dict__.get("_mmproj_kind")
        if kind is None and self.__dict__.get("_mmproj"):
            return MMPROJ_VISION  # a test double built without `__init__`
        return kind

    def supports_vision(self) -> bool:
        """Whether this alias takes images.

        /props is the authority once the server is up (probed 2026-08-19:
        `modalities: {vision: true, video: true}` with the projector blob), a
        yes and a no alike: the projector that loaded is what the child serves.
        Before that, the alias's projector and its `mmproj_kind`: an mmproj
        that feeds images (`vision`, the default, or `vision+audio`) is the
        honest yes; an audio projector (`mmproj_kind: audio`, Music Flamingo)
        is not, and neither is a child started without --mmproj."""
        live = self._live_modality("vision")
        if live is not None:
            return live
        return self._configured_kind() in (MMPROJ_VISION, MMPROJ_BOTH)

    def supports_audio(self) -> bool:
        """Whether this alias takes audio (`input_audio` parts): /props
        `modalities.audio` of a live child, else an alias whose projector is
        declared `mmproj_kind: audio` or `vision+audio`. An undeclared projector
        is read as an image one, so audio is never offered on a guess."""
        live = self._live_modality("audio")
        if live is not None:
            return live
        return self._configured_kind() in (MMPROJ_AUDIO, MMPROJ_BOTH)

    def supports_json_schema(self) -> bool:
        """Whether a call here can be held to a JSON schema: yes for every alias, since the pinned server
        turns `response_format: {type: json_schema, json_schema: {schema}}` into a sampling grammar whatever
        the model (b12110 tools/server/server-common.cpp:1384-1396, common/chat.cpp:1541 and :1670).
        `generate_with_audio` passes `response_format` through (the QC judge, music/qc.py)."""
        return True

    def server_window(self) -> Optional[int]:
        """`/props` `default_generation_settings.n_ctx` of a running child; otherwise
        what the start it would make holds. None when neither says."""
        return self._reported_window() or self._start_window()

    def _reported_window(self) -> Optional[int]:
        """The live child's own `n_ctx`, or None: no child, no /props yet, or no such key."""
        sup = self.supervisor
        proc = getattr(sup, "_proc", None)
        if sup is None or proc is None or proc.returncode is not None or not sup.props:
            return None
        settings = sup.props.get("default_generation_settings")
        n_ctx = settings.get("n_ctx") if isinstance(settings, dict) else None
        return n_ctx if isinstance(n_ctx, int) and n_ctx > 0 else None

    # --- exact counts from the engine (Mike's call, 2026-11-09) ----------------------
    # A local engine is asked, never estimated: the chars/4 fallback was 33% short on
    # Cyrillic JSON and sent a 262 410-token prompt into a 261 120 window.

    # Not `runs_on_a_local_engine` (llama_server_supervisor): that asks whether a
    # supervisor stands behind the alias, so that a card hold means something. This
    # asks whether the provider can answer a count, which a duck-typed alias in a
    # caller (sleep) reads without importing the supervisor module.
    def counts_on_its_engine(self) -> bool:
        return True

    async def _engine_post(self, path: str, body: Dict[str, Any], timeout: float = 60.0) -> Any:
        """POST to the running child (started first if need be); any failure is an
        `EngineCountError` that says what was asked. 60 s: a count is a tokenizer
        pass, not a generation."""
        try:
            await self._ensure_running()
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(
                    f"http://127.0.0.1:{self.supervisor.port}{path}", json=body)
                resp.raise_for_status()
                return resp.json()
        except Exception as e:
            raise EngineCountError(
                f"'{self.alias}': the engine could not be asked {path} for an exact "
                f"token count ({type(e).__name__}: {e}); not guessing"
            ) from e

    async def engine_token_count(self, text: str, *, as_prompt: bool = False) -> int:
        """llama-server `POST /tokenize` of `text`. With `as_prompt`, of the request
        carrying `text` as one user turn: `POST /apply-template` renders the model's
        own chat template (generation prompt included) and that string is tokenized."""
        if as_prompt:
            rendered = await self._engine_post(
                "/apply-template", {"messages": [{"role": "user", "content": text}]})
            text = rendered.get("prompt") if isinstance(rendered, dict) else None
            if not isinstance(text, str):
                raise EngineCountError(
                    f"'{self.alias}': /apply-template answered without a prompt; not guessing")
        data = await self._engine_post("/tokenize", {"content": text})
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(tokens, list):
            raise EngineCountError(
                f"'{self.alias}': /tokenize answered without a token list; not guessing")
        return len(tokens)

    async def engine_context_window(self) -> int:
        """The live child's own `n_ctx` (`_reported_window`), once it is up."""
        try:
            await self._ensure_running()
        except Exception as e:
            raise EngineCountError(
                f"'{self.alias}': the engine could not be started to read its window "
                f"({type(e).__name__}: {e}); not guessing", kind="window",
            ) from e
        window = self._reported_window()
        if window is None:
            raise EngineCountError(
                f"'{self.alias}': /props names no n_ctx; not guessing a window", kind="window")
        return window

    def _start_window(self) -> Optional[int]:
        """`n_ctx` the start config would pass; split among the slots unless the pool is
        unified, which is what the child reports per slot (`window_outgrows_pool`)."""
        config = self.supervisor.config if self.supervisor is not None else {}
        try:
            n_ctx = int(config["n_ctx"])
            slots = 1 if config.get("kv_unified") else max(1, int(config.get("n_parallel") or 1))
        except (KeyError, TypeError, ValueError):
            return None
        return n_ctx // slots if n_ctx > 0 else None

    def image_pixel_limit(self) -> Optional[int]:
        """image_max_tokens x (patch_size x spatial_merge_size)^2, or None.

        Both factors are read from the mmproj header. With no `image_max_tokens`
        the child picks its own cap from the model, which is a default nobody
        configured and not a number this alias can state, so the answer is None
        and nothing is downscaled. A projector that names no merge size does
        not merge patches, and counts 1."""
        try:
            tokens = int(self.image_max_tokens) if self.image_max_tokens is not None else 0
        except (TypeError, ValueError):
            return None
        if tokens <= 0 or not self._mmproj:
            return None
        geometry = gguf_integer_keys(
            str(self._mmproj), ("clip.vision.patch_size", "clip.vision.spatial_merge_size"))
        patch = geometry.get("clip.vision.patch_size")
        if not patch or patch <= 0:
            return None
        merge = geometry.get("clip.vision.spatial_merge_size") or 1
        return tokens * (patch * merge) ** 2

    def supports_thinking(self) -> bool:
        return True

    def get_thinking_params(self) -> Dict[str, Any]:
        return {}

    def supports_balance(self) -> bool:
        return False

    # --- entry points ------------------------------------------------------------

    @_in_one_slot_call
    async def generate_response(self, prompt: str, **kwargs) -> str:
        """Non-streaming text generation; the accounting lands on
        `get_last_usage()` like every other provider."""
        self._last_thinking = None
        self._last_usage = None
        messages = [{"role": "user", "content": prompt}]

        async def _call():
            client = await self._ensure_for(messages)
            # Speed clock starts AFTER the server is ensured: a cold start
            # (~a minute) inside elapsed would read as a slow model.
            import time as _time
            _t0 = _time.perf_counter()
            # The same expression the request below carries as max_tokens —
            # per-call here, the alias field in tools/stream.
            _eff_max = kwargs.get("max_tokens", self.max_tokens)
            extra_body = self._build_extra_body(
                kwargs.get("reasoning_effort"),
                kwargs.get("reasoning_budget_tokens"),
                effective_max_tokens=_eff_max,
            )
            params: Dict[str, Any] = {
                "model": self._model_name(),
                "max_tokens": kwargs.get("max_tokens", self.max_tokens),
                "messages": messages,
                "extra_body": extra_body,
                **self._sampling_on_the_wire(extra_body, self._sampling_params(kwargs.get("temperature"))),
            }
            async with self.supervisor.call_slot():
                self._mark_sent()  # synchronous: nothing between the slot and the send
                resp = await client.chat.completions.create(**params)
            _choice = resp.choices[0]
            msg = _choice.message
            self._last_thinking = getattr(msg, "reasoning_content", None)
            # The template parses a call even when no tools were sent.
            calls = getattr(msg, "tool_calls", None) or []
            self._record_usage(
                getattr(resp, "usage", None),
                path="plain",
                conversation_id=kwargs.get("conversation_id"),
                tool_calls=len(calls),
                effort=self._effort_label(kwargs.get("reasoning_effort"), extra_body),
                served_effort=self._served_effort(extra_body),
                reasoning_text=self._last_thinking,
                elapsed_s=_time.perf_counter() - _t0,
                finish_reason=getattr(_choice, "finish_reason", None),
                max_tokens=_eff_max,
                engine_timings=(getattr(resp, "model_extra", None) or {}).get("timings"),
            )
            return with_tool_call_blocks(msg.content or "", calls)

        try:
            return await _call()
        except Exception as e:
            if self._is_retryable(e):
                return await self._retry_with_backoff(_call, e)
            raise RuntimeError(
                f"llamacpp_server provider '{self.alias}' failed: {type(e).__name__}: {e}"
            ) from e

    @_in_one_slot_call
    async def generate_response_stream(
        self,
        prompt: str,
        on_chunk: Optional[callable] = None,
        conversation_id: Optional[str] = None,
        reasoning_budget_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        *,
        on_reasoning: Optional[callable] = None,
    ) -> str:
        """Streaming text generation; on_chunk(text, conversation_id) per piece.

        The effort used to be a literal `None` in the body below while the plain
        path two methods up already read the caller's — the same gap DeepSeek had,
        inherited along with the shape."""
        self._last_thinking = None
        self._last_usage = None
        messages = [{"role": "user", "content": prompt}]

        async def _call():
            client = await self._ensure_for(messages)
            extra_body = self._build_extra_body(
                reasoning_effort, reasoning_budget_tokens,
                effective_max_tokens=self.max_tokens,
            )
            params: Dict[str, Any] = {
                "model": self._model_name(),
                "max_tokens": self.max_tokens,
                "messages": messages,
                "extra_body": extra_body,
                "stream": True,
                "stream_options": {"include_usage": True},
                **self._sampling_on_the_wire(
                    extra_body, self._sampling_params(reasoning_effort=reasoning_effort)
                ),
            }
            import time as _time
            _t0: Optional[float] = None
            _t_first: Optional[float] = None
            full_text = ""
            thinking_text = ""
            # Tool-call deltas by index, which a template parses here as on
            # the plain path; put back into the text after the stream.
            calls: Dict[int, Dict[str, Any]] = {}
            # Carried across chunks: the terminal usage chunk has no choices,
            # so the reason arrives one chunk earlier than the accounting.
            finish_reason = None
            async with self.supervisor.call_slot():
                self._mark_sent()  # synchronous: nothing between the slot and the send
                # Speed clock starts inside the slot: the queue wait before it
                # is contention, not model speed.
                _t0 = _time.perf_counter()
                stream = await client.chat.completions.create(**params)
                async for chunk in stream:
                    if _t_first is None:
                        _t_first = _time.perf_counter() - _t0
                    # Before the usage: Strata sends both on its last chunk, llama-server apart.
                    _fr = getattr(chunk.choices[0], "finish_reason", None) if chunk.choices else None
                    if _fr:
                        finish_reason = _fr
                    chunk_usage = getattr(chunk, "usage", None)
                    if chunk_usage is not None:
                        self._record_usage(
                            chunk_usage,
                            path="plain-stream",
                            conversation_id=conversation_id,
                            effort=self._effort_label(None, extra_body),
                            served_effort=self._served_effort(extra_body),
                            # The local accumulator, not self._last_thinking:
                            # usage arrives on the terminal chunk, before the
                            # post-loop assignment — the field is still None
                            # here, and the estimate would silently read 0.
                            reasoning_text=thinking_text or None,
                            engine_timings=(
                                getattr(chunk, "model_extra", None) or {}
                            ).get("timings"),
                            elapsed_s=_time.perf_counter() - _t0,
                            t_first_chunk_s=_t_first,
                            finish_reason=finish_reason,
                            max_tokens=self.max_tokens,
                            tool_calls=len(calls),
                        )
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    reasoning = getattr(delta, "reasoning_content", None)
                    if reasoning:
                        thinking_text += reasoning
                        if on_reasoning:
                            await on_reasoning(reasoning, conversation_id)
                    text = getattr(delta, "content", None)
                    if text:
                        full_text += text
                        if on_chunk:
                            await on_chunk(text, conversation_id)
                    for part in getattr(delta, "tool_calls", None) or []:
                        call = calls.setdefault(
                            getattr(part, "index", None) or 0, {"name": "", "arguments": ""})
                        fn = getattr(part, "function", None)
                        call["name"] = call["name"] or (getattr(fn, "name", None) or "")
                        call["arguments"] += getattr(fn, "arguments", None) or ""
            if calls:
                # Streamed too, so the chunks still add up to the answer.
                text = with_tool_call_blocks(full_text, [
                    {"function": calls[i]} for i in sorted(calls)])
                tail = text[len(full_text):]
                full_text = text
                if on_chunk and tail:
                    await on_chunk(tail, conversation_id)
            if thinking_text:
                self._last_thinking = thinking_text
                logger.info("llamacpp streaming thinking: %d chars", len(thinking_text))
            return full_text

        try:
            return await _call()
        except Exception as e:
            if self._is_retryable(e):
                # `_call` is the whole stream: the retry re-runs it, and it delivers
                # every token through `on_chunk` on its way to returning `full_text`.
                # Sending that return value to `on_chunk` as well put the answer on the
                # wire a second time, after the reader already had it token by token.
                #
                # It does not double the bill — `on_chunk` reaches
                # `agent_manager.emit_stream_chunk`, which only appends and broadcasts.
                # It does something that lasts longer: `_raw` becomes the answer twice,
                # so `_streaming_raw` stops matching `response` (`agent_manager.py:1168`)
                # where it is normally None, and the doubled text is written to
                # conversation history and read back as context by every later turn.
                # (Found by Ark in `zai_provider.py`, 2026-08-23; these two were the
                # rest of the class.)
                return await self._retry_with_backoff(_call, e)
            logger.error("llamacpp streaming failed: %s", e, exc_info=True)
            raise RuntimeError(
                f"llamacpp_server streaming provider '{self.alias}' failed: "
                f"{type(e).__name__}: {e}"
            ) from e

    @_in_one_slot_call
    async def generate_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        system: Union[str, List[Dict[str, Any]]] = "",
        on_chunk: Optional[callable] = None,
        conversation_id: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        reasoning_budget_tokens: Optional[int] = None,
        tool_choice: str = "auto",
        *,
        on_reasoning: Optional[callable] = None,
    ) -> Dict[str, Any]:
        """Native tool calling, Anthropic-shape in and out, on the local server.

        `tool_choice="none"` asks for an answer and no tool call while the
        request still carries the tools: the chat template renders them into
        the system head, so dropping them would move the prefix the server has
        cached. The agent loop's post-guard retry is the caller that sends it.

        `on_reasoning` is a door asking for the stream: reasoning and text go out
        as the engine makes them and the calls come back whole in the same result.
        Without it the call is not a stream (ADR-041 D4, amendment 2026-11-05).
        """
        self._last_thinking = None
        self._last_usage = None
        openai_messages = self._anthropic_to_openai_messages(
            system, messages, provider=self,
            preserve_reasoning=self.preserve_reasoning,
        )
        openai_tools = self._anthropic_to_openai_tools(tools)
        # No reasoning_content padding on replay: the HTTP-400-if-absent rule is
        # DeepSeek's, not the template's — qwen3.8's template accepts an
        # assistant tool-call message with no reasoning attached. What does go out,
        # when the alias asks for it, is the round's real notes.

        async def _call():
            client = await self._ensure_for(openai_messages)
            import time as _time
            _t0 = _time.perf_counter()  # after ensure: cold start stays out of the number
            extra_body = self._build_extra_body(
                reasoning_effort, reasoning_budget_tokens,
                effective_max_tokens=self.max_tokens,
            )
            params: Dict[str, Any] = {
                "model": self._model_name(),
                "max_tokens": self.max_tokens,
                "messages": openai_messages,
                "tools": openai_tools,
                "tool_choice": tool_choice,
                "extra_body": extra_body,
                **self._sampling_on_the_wire(extra_body, self._sampling_params(reasoning_effort=reasoning_effort)),
            }
            async with self.supervisor.call_slot():
                self._mark_sent()  # synchronous: nothing between the slot and the send
                resp = await client.chat.completions.create(**params)
            _choice = resp.choices[0]
            msg = _choice.message

            content = msg.content or ""
            thinking = getattr(msg, "reasoning_content", None)
            self._last_thinking = thinking

            tool_calls_raw = []
            for tc in (msg.tool_calls or []):
                tool_calls_raw.append(tool_use_of(tc))

            if on_chunk and content:
                await on_chunk(content, conversation_id)

            usage = self._record_usage(
                resp.usage,
                path="tools",
                conversation_id=conversation_id,
                tool_calls=len(tool_calls_raw),
                images=image_blocks_in_turns(messages),
                tools=len(tools or []),
                effort=self._effort_label(reasoning_effort, extra_body),
                served_effort=self._served_effort(extra_body),
                reasoning_text=self._last_thinking,
                elapsed_s=_time.perf_counter() - _t0,
                finish_reason=getattr(_choice, "finish_reason", None),
                max_tokens=self.max_tokens,
                engine_timings=(getattr(resp, "model_extra", None) or {}).get("timings"),
            )
            result = {
                "content": content,
                "tool_calls_raw": tool_calls_raw,
                "thinking": thinking,
                "usage": usage,
            }
            rejected = rejected_tool_call_names(resp)
            if rejected:
                # The launcher's own line stays in its log; nothing here said so before.
                logger.warning(
                    "'%s': the launcher returned %d call(s) as text, not a call of a declared tool: %s",
                    self.alias, len(rejected), ", ".join(rejected),
                )
                result["rejected_tool_calls"] = rejected
            return result

        async def _call_on_a_stream():
            client = await self._ensure_for(openai_messages)
            import time as _time
            extra_body = self._build_extra_body(
                reasoning_effort, reasoning_budget_tokens,
                effective_max_tokens=self.max_tokens,
            )
            params: Dict[str, Any] = {
                "model": self._model_name(),
                "max_tokens": self.max_tokens,
                "messages": openai_messages,
                "tools": openai_tools,
                "tool_choice": tool_choice,
                "extra_body": extra_body,
                "stream": True,
                "stream_options": {"include_usage": True},
                **self._sampling_on_the_wire(extra_body, self._sampling_params(reasoning_effort=reasoning_effort)),
            }
            _t_first: Optional[float] = None
            content = ""
            reasoning_text = ""
            calls: Dict[int, Dict[str, Any]] = {}
            finish_reason = None
            raw_usage = None
            timings = None
            rejected: List[str] = []
            handed_over = False
            try:
                async with self.supervisor.call_slot():
                    self._mark_sent()  # synchronous: nothing between the slot and the send
                    _t0 = _time.perf_counter()  # inside the slot, as on plain-stream
                    # Closed on every exit, a failed callback's too: nobody reads what the engine goes on making.
                    async with await client.chat.completions.create(**params) as stream:
                        async for chunk in stream:
                            if _t_first is None:
                                _t_first = _time.perf_counter() - _t0
                            # Each read off any chunk: the launcher puts all of it on its last,
                            # llama-server the reason one chunk before a usage with no choices.
                            if chunk.usage is not None:
                                raw_usage = chunk.usage
                            timings = (chunk.model_extra or {}).get("timings") or timings
                            rejected = rejected_tool_call_names(chunk) or rejected
                            if not chunk.choices:
                                continue
                            finish_reason = getattr(chunk.choices[0], "finish_reason", None) or finish_reason
                            delta = chunk.choices[0].delta
                            reasoning = getattr(delta, "reasoning_content", None)
                            if reasoning:
                                reasoning_text += reasoning
                                handed_over = True
                                await on_reasoning(reasoning, conversation_id)
                            text = getattr(delta, "content", None)
                            if text:
                                content += text
                                if on_chunk:
                                    handed_over = True
                                    await on_chunk(text, conversation_id)
                            for part in getattr(delta, "tool_calls", None) or []:
                                call = calls.setdefault(
                                    getattr(part, "index", None) or 0, {"id": None, "name": "", "arguments": ""})
                                fn = getattr(part, "function", None)
                                call["id"] = call["id"] or getattr(part, "id", None)
                                call["name"] = call["name"] or (getattr(fn, "name", None) or "")
                                call["arguments"] += getattr(fn, "arguments", None) or ""
                # Every ending of the launcher's stream names one (`openai_chunks`, v0.2.11).
                if finish_reason is None:
                    raise httpx.RemoteProtocolError("the stream ended with no finish word")
            except Exception as e:
                if handed_over:
                    raise _StreamBrokenAfterADelta(f"{type(e).__name__}: {e}") from e
                # The SDK wraps a transport error on the whole path, and not while a stream is read.
                if isinstance(e, httpx.TransportError):
                    raise _StreamBrokenBeforeADelta(f"{type(e).__name__}: {e}") from e
                raise
            # A call the output ended inside stays, marked by `tool_use_of`: the launcher's whole
            # reply leaves it out, but its stream has sent the pieces, and the door tells the
            # client what was cut instead of ending the turn with nothing (ADR-041, 2026-11-05).
            tool_calls_raw = [
                tool_use_of(SimpleNamespace(id=calls[i]["id"], function=SimpleNamespace(
                    name=calls[i]["name"], arguments=calls[i]["arguments"])))
                for i in sorted(calls)
            ]
            # The launcher's whole reply says this text once, as the answer (`openai_collect`).
            same_text = reasoning_text.strip() and reasoning_text.strip() == content.strip()
            thinking = None if same_text else reasoning_text or None
            self._last_thinking = thinking
            usage = self._record_usage(
                raw_usage,
                path="tools-stream",
                conversation_id=conversation_id,
                tool_calls=len(tool_calls_raw),
                images=image_blocks_in_turns(messages),
                tools=len(tools or []),
                effort=self._effort_label(reasoning_effort, extra_body),
                served_effort=self._served_effort(extra_body),
                reasoning_text=thinking,
                elapsed_s=_time.perf_counter() - _t0,
                t_first_chunk_s=_t_first,
                finish_reason=finish_reason,
                max_tokens=self.max_tokens,
                engine_timings=timings,
            )
            result = {
                "content": content,
                "tool_calls_raw": tool_calls_raw,
                "thinking": thinking,
                "usage": usage,
            }
            if rejected:
                logger.warning(
                    "'%s': the launcher returned %d call(s) as text, not a call of a declared tool: %s",
                    self.alias, len(rejected), ", ".join(rejected),
                )
                result["rejected_tool_calls"] = rejected
            return result

        call_engine = _call if on_reasoning is None else _call_on_a_stream
        try:
            return await call_engine()
        except Exception as e:
            if self._is_retryable(e):
                return await self._retry_with_backoff(call_engine, e)
            raise RuntimeError(
                f"llamacpp_server native tool calling failed for '{self.alias}': "
                f"{type(e).__name__}: {e}"
            ) from e

    @_in_one_slot_call
    async def generate_with_vision(self, prompt: str, images: List[Dict[str, Any]], **kwargs) -> str:
        """Vision on the DPC-owned child: images ride as `image_url` content
        blocks on the same OpenAI-compatible call, the projector comes from
        the alias's mmproj (--mmproj on the child). Probed 2026-08-19: a
        screenshot read accurately at full 262 144 with q4_0 KV; the first
        probe run also showed why the template's own default (xhigh) is not
        let onto this path — it spent a whole 300-token window thinking and
        answered nothing. A rung the caller or the alias names is served, and
        `get_last_usage()['served_effort']` is the one that ran."""
        self._last_thinking = None
        self._last_usage = None

        # Built before `_call`, so a refusal is about the request and is not
        # reported as the server having failed. An image with no base64 stops
        # the whole call: the alternative this replaced dropped it and answered
        # text-only, which answers a question about a picture as though none had
        # been asked about, and reached for `path` — the sender's filename, which
        # DPTP §3.4 promises the receiver nothing about — to avoid doing so.
        content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
        for img in images:
            mime = img.get("mime_type") or "image/png"
            content.append({
                "type": "image_url",
                "image_url": {
                    "url": f"data:{mime};base64,{image_base64(img, self.alias)}"
                },
            })
        messages = [{"role": "user", "content": content}]

        async def _call():
            client = await self._ensure_for(messages)
            import time as _time
            _t0 = _time.perf_counter()  # after ensure: cold start stays out of the number
            effort = kwargs.get("reasoning_effort")
            per_call_budget = kwargs.get("reasoning_budget_tokens")
            if effort is None and per_call_budget is None and not self._reasoning_effort_raw:
                # A background read, not a reasoning task: thinking off when
                # neither the caller nor the alias asked for a rung. What stays
                # out is the TEMPLATE's default (`xhigh` here) and the alias
                # budget that would carry it — thinking a whole 8192 window away
                # on every image. A word the alias names is the owner's own
                # choice and is served, on this path as on the others.
                extra_body = {"chat_template_kwargs": {"enable_thinking": False}}
            else:
                extra_body = self._build_extra_body(
                    effort, per_call_budget,
                    effective_max_tokens=kwargs.get("max_tokens", self.max_tokens),
                )
            params: Dict[str, Any] = {
                "model": self._model_name(),
                "max_tokens": kwargs.get("max_tokens", self.max_tokens),
                "messages": messages,
                "extra_body": extra_body,
                **self._sampling_on_the_wire(extra_body, self._sampling_params(kwargs.get("temperature"))),
            }
            async with self.supervisor.call_slot():
                self._mark_sent()  # synchronous: nothing between the slot and the send
                resp = await client.chat.completions.create(**params)
            _choice = resp.choices[0]
            msg = _choice.message
            self._last_thinking = getattr(msg, "reasoning_content", None)
            self._record_usage(
                getattr(resp, "usage", None),
                path="vision",
                conversation_id=kwargs.get("conversation_id"),
                images=len(images),
                effort=self._effort_label(effort, extra_body),
                served_effort=self._served_effort(extra_body),
                reasoning_text=self._last_thinking,
                elapsed_s=_time.perf_counter() - _t0,
                finish_reason=getattr(_choice, "finish_reason", None),
                max_tokens=kwargs.get("max_tokens", self.max_tokens),
                engine_timings=(getattr(resp, "model_extra", None) or {}).get("timings"),
            )
            return msg.content or ""

        try:
            return await _call()
        except Exception as e:
            if self._is_retryable(e):
                return await self._retry_with_backoff(_call, e)
            raise RuntimeError(
                f"llamacpp_server vision failed for '{self.alias}': "
                f"{type(e).__name__}: {e}"
            ) from e

    @_in_one_slot_call
    async def generate_with_audio(self, prompt: str, audio: Union[bytes, bytearray, str, Path],
                                  *, earlier_turn: Optional[Mapping[str, str]] = None,
                                  **kwargs) -> str:
        """Audio on the DPC-owned child, the twin of `generate_with_vision`: one
        user message, the clip as an `input_audio` part (`audio_part`) and then
        the prompt. With `earlier_turn` (a mapping of `prompt` and `answer`,
        both text) the audio still rides the first user message, now with that
        prompt, the model's answer follows as an assistant message, and `prompt`
        is the last user message — the describer asks twice, so its first
        answer is the conversation's earlier turn (music/describe.py); the clip
        is sent once either way. It starts the child through the same
        `_ensure_for` as every call here (card lease, slot queue, supervisor
        start).

        `audio` is the file's bytes or a local path (WAV, MP3 or FLAC). Refused
        before the call: an alias that takes no audio, audio the server could
        not decode, an `earlier_turn` that is not a mapping of `prompt` and
        `answer` both non-empty text. Thinking is off unless the caller or the
        alias names a rung, as on the vision path.

        `response_format` (optional, the OpenAI shape) goes into the request as
        it is, so the server holds the answer to its JSON schema
        (`supports_json_schema`; the QC judge, music/qc.py)."""
        if not self.supports_audio():
            raise ValueError(
                f"llamacpp_server provider '{self.alias}' takes no audio: its projector is not "
                "declared an audio one (mmproj_kind audio or vision+audio) and no live child says "
                "modalities.audio")
        if earlier_turn is not None and not (
                isinstance(earlier_turn, Mapping)
                and isinstance(earlier_turn.get("prompt"), str) and earlier_turn.get("prompt")
                and isinstance(earlier_turn.get("answer"), str) and earlier_turn.get("answer")):
            raise ValueError(
                f"llamacpp_server provider '{self.alias}' was given an earlier turn that is not a "
                "mapping of 'prompt' and 'answer', both non-empty text")
        self._last_thinking = None
        self._last_usage = None
        # Built once and sent by every retry; each attempt's record sees only its hash.
        part, size = audio_part(audio, self.alias)
        fmt = part["input_audio"]["format"]
        if earlier_turn is None:
            messages = [{"role": "user", "content": [part, {"type": "text", "text": prompt}]}]
            record_messages = [{"role": "user", "content": [audio_record_part(part, size),
                                                            {"type": "text", "text": prompt}]}]
        else:
            messages = [{"role": "user", "content": [part, {"type": "text", "text": earlier_turn["prompt"]}]},
                        {"role": "assistant", "content": earlier_turn["answer"]},
                        {"role": "user", "content": [{"type": "text", "text": prompt}]}]
            record_messages = [{"role": "user",
                                "content": [audio_record_part(part, size),
                                            {"type": "text", "text": earlier_turn["prompt"]}]},
                               {"role": "assistant", "content": earlier_turn["answer"]},
                               {"role": "user", "content": [{"type": "text", "text": prompt}]}]
        del part

        async def _call():
            client = await self._ensure_for(record_messages)
            import time as _time
            _t0 = _time.perf_counter()  # after ensure: cold start stays out of the number
            effort = kwargs.get("reasoning_effort")
            per_call_budget = kwargs.get("reasoning_budget_tokens")
            if effort is None and per_call_budget is None and not self._reasoning_effort_raw:
                extra_body = {"chat_template_kwargs": {"enable_thinking": False}}
            else:
                extra_body = self._build_extra_body(
                    effort, per_call_budget,
                    effective_max_tokens=kwargs.get("max_tokens", self.max_tokens),
                )
            params: Dict[str, Any] = {
                "model": self._model_name(),
                "max_tokens": kwargs.get("max_tokens", self.max_tokens),
                "messages": messages,
                "extra_body": extra_body,
                **self._sampling_on_the_wire(extra_body, self._sampling_params(kwargs.get("temperature"))),
            }
            if kwargs.get("response_format") is not None:
                params["response_format"] = kwargs["response_format"]
            async with self.supervisor.call_slot():
                self._mark_sent()  # synchronous: nothing between the slot and the send
                resp = await client.chat.completions.create(**params)
            _choice = resp.choices[0]
            msg = _choice.message
            self._last_thinking = getattr(msg, "reasoning_content", None)
            self._record_usage(
                getattr(resp, "usage", None),
                path="audio",
                conversation_id=kwargs.get("conversation_id"),
                effort=self._effort_label(effort, extra_body),
                served_effort=self._served_effort(extra_body),
                reasoning_text=self._last_thinking,
                elapsed_s=_time.perf_counter() - _t0,
                finish_reason=getattr(_choice, "finish_reason", None),
                max_tokens=kwargs.get("max_tokens", self.max_tokens),
                engine_timings=(getattr(resp, "model_extra", None) or {}).get("timings"),
            )
            logger.info("llamacpp audio: alias=%s sent %d bytes (%s)", self.alias, size, fmt)
            return msg.content or ""

        try:
            return await _call()
        except Exception as e:
            if self._is_retryable(e):
                return await self._retry_with_backoff(_call, e)
            raise RuntimeError(
                f"llamacpp_server audio failed for '{self.alias}': "
                f"{type(e).__name__}: {e}"
            ) from e

    def _model_name(self) -> str:
        """The server serves exactly one -m model and ignores this field, but
        the SDK requires a string; the GGUF's stem says more than an alias."""
        return self.model or Path(self.config["gguf_path"]).stem


class _StreamBrokenAfterADelta(Exception):
    """A stream that failed after a delta had reached the door. Not retried."""


class _StreamBrokenBeforeADelta(Exception):
    """A stream the engine dropped or left unfinished with nothing written yet. Retried."""


def rejected_tool_call_names(resp: Any) -> List[str]:
    """The names in `strata_rejected_tool_calls`: `[{"name", "reason"}]` at the top of a
    Strata launcher's reply when a `<tool_call>` block did not read as a call of a declared
    tool and went back as text (serve/server.py, v0.2.11). No field on plain llama-server."""
    field = (getattr(resp, "model_extra", None) or {}).get("strata_rejected_tool_calls")
    if not isinstance(field, list):
        return []
    return [e["name"] for e in field if isinstance(e, dict) and isinstance(e.get("name"), str) and e["name"]]


# A child that is draining is in neither list the shutdown used to walk. It leaves
# `_ACTIVE_SUPERVISORS` the moment its alias goes, and the only handle left on it is
# the task `_retire` returns — which `retire_absent` discarded. Between the save that
# retired it and the end of its drain it belonged to nobody, and a shutdown inside
# that window walked past a live twenty-seven-gigabyte process and reported nothing.
# Executed 2026-08-23 against a real child: the process survived the sweep.
#
# Keyed by alias like the main registry, but a second dict rather than a flag on the
# first: an alias can be retired and immediately re-registered by the save that
# renamed it, and the retiring child must not be reachable under the name its
# successor now owns.
_RETIRING: Dict[str, Tuple[LlamaServerSupervisor, "asyncio.Task"]] = {}


def _is_configured(supervisor: LlamaServerSupervisor) -> bool:
    """The supervisor is the one its alias runs now: neither replaced nor retired."""
    retiring = (_RETIRING.get(supervisor.alias) or (None, None))[0]
    return retiring is not supervisor and _ACTIVE_SUPERVISORS.get(supervisor.alias, supervisor) is supervisor


_llama_server_supervisor_module._still_configured = _is_configured


async def _watch_without_owning(tasks: List["asyncio.Task"]) -> None:
    """Wait for drains that belong to somebody else, and never cancel them.

    `asyncio.gather` looks like the obvious way to wait for several and is the
    wrong one here: «if the outer Future is cancelled, all children that have
    not completed yet are also cancelled». The successor's wait is exactly the
    thing that gets cancelled — a request times out, a task is torn down — and
    with gather that cancellation travelled down into the predecessor's drain,
    which then never reached `stop()`. Its `_RETIRING` entry was removed by the
    done-callback all the same, so the shutdown sweep could not see it either.

    That is this entry's own defect one layer up, introduced by its fix and
    caught by the live probe on 2026-08-23: the retired child survived the
    shutdown while the sweep reported only the successor. `asyncio.wait` waits
    without owning — cancelling the waiter leaves the tasks alone.
    """
    if tasks:
        await asyncio.wait(tasks)


def retire_absent(known_aliases: Iterable[str]) -> List[str]:
    """Stop children whose alias is gone from the configuration — a rename or a delete.

    The registry is keyed by alias, so a reload that keeps the alias re-registers over
    the same key and a reload that drops it leaves the child reachable from nowhere.
    """
    known = set(known_aliases or ())
    retired = []
    for alias in list(_ACTIVE_SUPERVISORS):
        if alias in known:
            continue
        supervisor = _ACTIVE_SUPERVISORS[alias]
        # `_proc`, not `props`: `props` is the health payload, filled only once the
        # child answers /props, so a child still loading its model reads as one that
        # never started — and the old order popped it out of the registry before
        # deciding, which left exactly that child unreachable by anything.
        if supervisor._proc is None or supervisor._proc.returncode is not None:
            _ACTIVE_SUPERVISORS.pop(alias, None)
            continue
        _ACTIVE_SUPERVISORS.pop(alias, None)
        logger.info(
            "llamacpp_server: alias '%s' is no longer configured; draining its child",
            alias,
        )
        task = LlamaServerProvider._retire(supervisor)
        if task is not None:
            _RETIRING[alias] = (supervisor, task)
            task.add_done_callback(
                lambda _t, _a=alias: _RETIRING.pop(_a, None)
            )
        retired.append(alias)
    return retired


@on_the_owner_loop
async def stop_all_supervisors() -> List[str]:
    """Stop every live child, whatever provider object happens to hold it.

    Shutdown walks `llm_manager.providers`, and a child can outlive the provider that
    started it, so the registry is the only place that still knows it is running —
    with one exception this function used to walk past: a child whose alias has been
    retired is held only by its drain task, and that task waits as long as the work
    takes. Shutdown is not the moment to wait for it: the drain is cancelled and the
    child stopped, which is the same choice `_retire` records for process exit.
    """
    stopped = []
    for alias in list(_ACTIVE_SUPERVISORS):
        supervisor = _ACTIVE_SUPERVISORS.pop(alias)
        try:
            await supervisor.stop()
            stopped.append(alias)
        except Exception as exc:
            logger.warning(
                "llamacpp_server: could not stop the child of '%s' at shutdown: %s",
                alias, exc,
            )
    for alias in list(_RETIRING):
        supervisor, task = _RETIRING.pop(alias, (None, None))
        if supervisor is None:
            continue
        task.cancel()
        try:
            await supervisor.stop()
            stopped.append(alias)
            logger.warning(
                "llamacpp_server: stopped the still-draining child of retired alias "
                "'%s' — shutdown does not wait for a generation to finish",
                alias,
            )
        except Exception as exc:
            logger.warning(
                "llamacpp_server: could not stop the draining child of '%s': %s",
                alias, exc,
            )
    return stopped


def card_holder() -> Optional[Dict[str, Any]]:
    """The local engine holding the card — alias, engine, state, port — or None.

    Read-only, for the providers UI. Several are listed by `card_holders` only
    when llama-server aliases share the card; across engines there is one.
    Supervisor rows only (ADR-052 L7), on purpose after S2 too: `stop_local_engine`
    lets a card lease go since S2 item 8, but the panel names a lease in its "Also on
    the card" lines (`cardQueue.ts`), which carry no Stop button, and its Card holder
    line, the one with Stop engine, stays the supervisor's until S5 shows lease rows."""
    holders = [row for row in card_holders() if row.get("kind") == "inference"]
    return holders[0] if holders else None


@on_the_owner_loop
async def stop_local_engine(alias: str, timeout: Optional[float] = None, *, force: bool = False) -> bool:
    """Stop an alias's child by hand to free the card for the other engine.

    The existing drain-then-stop path, behind the alias's start lock so a start
    in progress finishes first rather than spawning after the stop. `timeout=None`
    lets a running generation finish, as a settings save does. The alias stays
    configured: its next call starts the child again, so a switch reassigns the
    agent before stopping. A place the alias has in the queue for the card goes first
    (ADR-044, the card queue, rule 12): a first place holds the start lock while it
    waits for the holder. False when the alias has no supervisor.

    `alias` may also be a card lease's holder name, "whisper:turbo" or "music:yue2" (ADR-052
    section 2.2 item 8): an idle lease lets go now (True); a busy one raises `LeaseBusy`, naming
    what it is busy with (unless `force=True` and the lease holder supports forced stop); one
    that refuses, cannot let go, or has not let go within `timeout` (or `LEASE_STOP_BY_HAND_S`
    when None) raises `CardHeldError` naming it. The music card's "Stop X" reaches a lease this
    way."""
    stopped, _live_saved = await _stop_local_engine(alias, timeout, force=force)
    return stopped


def local_engine_alias_of(pid: int) -> Optional[str]:
    """The alias whose local engine child (configured or still draining) is `pid`, or None:
    what a person's Kill of a `strata` or `llamacpp_server` row of the Agent map hands to
    `stop_local_engine`. A draining child whose alias a new one took again is not named:
    `stop_local_engine` would stop the new one."""
    active = dict(_ACTIVE_SUPERVISORS)
    supervisors = list(active.items())
    supervisors += [(alias, pair[0]) for alias, pair in list(_RETIRING.items()) if alias not in active]
    for alias, supervisor in supervisors:
        proc = getattr(supervisor, "_proc", None)
        if proc is not None and getattr(proc, "pid", None) == pid and proc.returncode is None:
            return alias
    return None


@on_the_owner_loop
async def stop_local_engine_with_live_saved(
    alias: str, timeout: Optional[float] = None, *, force: bool = False,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """`stop_local_engine`, and what the stop's KV snapshot save did: (stopped, live_saved).
    `live_saved` is `stop_by_hand`'s outcome (`drain`'s save step: outcome, bytes, ms,
    reason), None when nothing live was saved or saving is off (ADR-044, KV snapshots, point 10)."""
    return await _stop_local_engine(alias, timeout, force=force)


async def _stop_local_engine(
    alias: str, timeout: Optional[float], *, force: bool = False,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    lease = None if alias in _ACTIVE_SUPERVISORS or alias in _RETIRING else (
        _llama_server_supervisor_module._lease_holding(alias))
    if lease is not None:
        return await _let_a_lease_go_by_hand(lease, timeout, force=force), None
    take_card_queue_place(alias)
    supervisor = _ACTIVE_SUPERVISORS.get(alias)
    retired = supervisor is None
    if retired:
        supervisor = (_RETIRING.get(alias) or (None, None))[0]
    if supervisor is None:
        return False, None
    # Whether it is still the configured one is asked after the drain (`_still_configured`).
    live_saved = await stop_by_hand(supervisor, timeout=timeout, reopen=not retired)
    logger.info("local engine '%s' (%s) stopped by hand", alias, supervisor.ENGINE)
    return True, live_saved if isinstance(live_saved, dict) else None


async def _let_a_lease_go_by_hand(lease: Any, timeout: Optional[float], *, force: bool = False) -> bool:
    """A person's Stop on a card lease (ADR-052 section 2.2 item 8): `let_go_by_hand`. A busy lease
    raises `LeaseBusy` from there unless `force=True` and the holder supports forced stop; a lease
    that did not let go raises here, so the command answers why instead of "no local engine child"."""
    bound = timeout if timeout is not None else _llama_server_supervisor_module.LEASE_STOP_BY_HAND_S
    if await lease.let_go_by_hand("Stop by hand", bound, force=force) or not lease.granted:
        # Not granted any more is what the person asked for too (it let go on its own meanwhile).
        logger.info("card lease '%s' (%s) let go by hand", lease.alias, lease.ENGINE)
        return True
    if lease.state == "draining":
        why = f"it is still letting go after {bound:g} s; the card goes to the next in line when it has"
    else:
        why = "it answered that it could not let go now (in use, or its memory is still held); try again"
    raise CardHeldError(f"{lease.display} ('{lease.alias}') did not let go of the card: {why}",
                        lease.alias, lease.ENGINE)
