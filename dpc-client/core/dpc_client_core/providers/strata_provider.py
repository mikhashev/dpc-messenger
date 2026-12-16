# dpc_client_core/providers/strata_provider.py
"""
StrataProvider — provider type `strata` (ADR-044): a DPC-owned Strata launcher.

Strata accepts the dialect `LlamaServerProvider` already sends, so this class
changes only what is Strata's own: the child, the keys that decide a restart,
where the effort words come from, and vision, answered from the live launcher
or, while none runs, from the start it would make.
"""

import asyncio
import contextvars
import json
import logging
from typing import Any, Dict, Optional

from dpc_protocol.protocol import REFUSAL_PROVIDER_LOADING

from ..managers import kv_snapshots
from ..managers import llama_server_supervisor as _base
from ..managers.commit_memory import read_free_commit_or_physical
from ..managers.llama_server_supervisor import effort_dictionary_of
from ..managers import strata_fetcher as _strata_fetcher
from ..managers.strata_fetcher import STRATA_ENGINE_VERSION, STRATA_RELEASE_TAG, strata_pin
from ..managers.strata_supervisor import (
    StrataSupervisor, _flag_value, peer_being_served, reasoning_effort_error, strata_chat_template,
    strata_config_errors,
)
from .base import EngineCountError
from .llamacpp_server_provider import _ACTIVE_SUPERVISORS, LlamaServerProvider, card_holder

logger = logging.getLogger(__name__)

# ADR-044 point 9 (Mike's call, 2026-10-20) as amended 2026-11-13: a call served
# to a peer goes out with Strata's per-request checkpoint switch off unless the
# supervisor finds room for its snapshot (`StrataSupervisor.guest_checkpoint`,
# alias field `guest_conversation_cache`). The launcher reads the request body as
# its sampling dict and turns this key into the engine's `ckpt=0`
# (serve/server.py:1703-1706, Strata v0.2.11); the engine then takes no
# checkpoint for the request and neither continues nor parks its session
# afterwards (src/program/generate.cpp:15495-15498, :19120), so such a call
# leaves no snapshot in the conversation cache to compete with ours.
PEER_CHECKPOINT_OFF = {"strata_checkpoint": False}

# (id of the provider, peer node id, on) of the decision `_ensure` took for the
# call in this task; `_sampling_on_the_wire` and `_record_usage` read it. A
# ContextVar for the reason the peer mark is one: the five request paths each
# run `_ensure`, the wire body and the usage in one task.
_GUEST_CHECKPOINT: contextvars.ContextVar = contextvars.ContextVar(
    "dpc_strata_guest_checkpoint", default=None)

# The keys that change what the launcher would be started with; a reload that
# leaves them equal adopts the running launcher. An edit inside the base
# config file itself is not seen here and takes a restart by hand.
_STRATA_FLAG_KEYS = (
    "strata_install_dir", "strata_base_config", "conversation_cache_mib",
    "conversation_cache_slots", "conversation_cache_min_free_mib", "conversation_cache_min_tokens",
    "conversation_cache_park_gain", "max_context", "resident_budget_gib", "vram_reserve_mib",
    "slot_save_path",
    # The conversation cache's SSD tier: an engine flag pair, so an edit takes a restart.
    "conversation_spill_mib",
    "vision", "control_vector",
    # The drafter and when the picture reader starts (Strata's `drafting` and the vision block's `elastic`).
    "drafting", "vision_elastic",
    "model_params", "extra_args",
    # Model-file overrides (ADR-044 point 7): each replaces a base config value.
    "native_gguf", "ple_gguf", "pack_dir", "mtp_dir", "expert_profile", "mmproj",
    "control_vector_file",
    # The engine DPC's own install runs (`strata_fetcher.resolve_engine_backend`).
    "strata_engine_backend",
    # Changing either changes the engine argv, so a reload must restart rather than
    # adopt the running launcher.
    "strata_loop_adapter", "strata_loop_passes",
    # Changing `model` changes `cfg["model_name"]` served by Strata's launcher, so
    # a reload must restart rather than adopt the old launcher (which would 404
    # on the new model name).
    "model",
)


class StartingRefusal(str):
    """The peer policy's answer while the launcher is starting: the text, and
    the refusal code the P2P door sends it under, `provider_loading` (DPTP
    v1.9) - not `provider_unavailable`, which no wait of a guest's ends.

    A `str`, because `peer_refusal` has always answered a text and every reader
    of it compares or prints one; the door alone asks for `refusal_code`. The
    code rides on the answer rather than being read again at the door,
    because a start the policy has just begun is not yet visible as
    `starting` to a second look."""

    refusal_code = REFUSAL_PROVIDER_LOADING


class StrataProvider(LlamaServerProvider):
    """Local Strata behind the OpenAI-compatible face, its launcher DPC's child."""

    RETRY_LABEL = "strata"
    SUPERVISOR_CLASS = StrataSupervisor
    # Strata reads no `reasoning_budget_message`, so none is sent unless an alias asks.
    DEFAULT_REASONING_BUDGET_MESSAGE = ""

    def __init__(self, alias: str, config: Dict[str, Any]):
        # Whether the call that went out with no effort word has been reported.
        self._no_effort_word_warned = False
        # Whether an owner's word the template refuses has been reported.
        self._dropped_word_warned = False
        # (key, answer) of the last `_start_window`.
        self._start_window_cache: Optional[tuple] = None
        # (props, model, tokens) of an empty user turn: the chat template's own share
        # of a count. `props` is the child's /props dict, new on every (re)start.
        self._empty_turn_tokens: Optional[tuple] = None
        super().__init__(alias, config)
        # The save refuses such a word (`strata_config_errors`); an alias saved
        # before that check still loads, and says so here.
        word_error = reasoning_effort_error(config)
        if word_error:
            logger.warning("strata '%s': %s", alias, word_error)
        # The start smoke's thinking call runs what a tools call of this alias
        # sends (ADR-044 point 5). An adopted supervisor takes the newest alias's.
        self.supervisor.smoke_effort = self._tools_call_template_kwargs

    def _tools_call_template_kwargs(self) -> Optional[Dict[str, Any]]:
        """`chat_template_kwargs` of an agent-round tools call with no per-call word."""
        return self._build_extra_body(effective_max_tokens=self.max_tokens).get("chat_template_kwargs")

    @classmethod
    def _check_config(cls, alias: str, config: Dict[str, Any]) -> None:
        """The alias's own keys, without the disk: a path checked here would drop
        the alias from the loaded set whenever a drive is not mounted. The save
        checks the paths too (`strata_config_errors(check_paths=True)`)."""
        errors = strata_config_errors(config) + kv_snapshots.alias_field_errors(config)
        if errors:
            raise ValueError(f"strata provider '{alias}' " + "; ".join(errors))

    @classmethod
    def _supervisor_config(cls, alias: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Unchanged: Strata's folder is checked by `strata_config_errors` and its supervisor."""
        return config

    @classmethod
    def _flag_signature(cls, config: Dict[str, Any]) -> tuple:
        merged = StrataSupervisor.merge_config(config)
        return tuple(
            json.dumps(merged.get(k), sort_keys=True, default=str) for k in _STRATA_FLAG_KEYS
        )

    def _read_effort_dictionary(self, config: Dict[str, Any]):
        """The template's effort words, from `<tokenizer>/chat_template.jinja` of the base config.

        A failure leaves the fallback table, as for a GGUF without a template."""
        try:
            template = strata_chat_template(config)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            logger.info(
                "strata '%s': chat template unreadable from the base config (%s) — "
                "effort words fall back to the table", self.alias, e,
            )
            return None
        return effort_dictionary_of(template)

    def _build_extra_body(
        self,
        reasoning_effort: Optional[str] = None,
        reasoning_budget_tokens: Optional[int] = None,
        effective_max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """The base dialect with an effort word always on the wire.

        Strata fills an effort-less request from its own shared Chat settings
        or config (`Service.with_shared`), which DPC does not own; so a call
        that would send no word sends the template's default, the rung
        `_served_effort` records for it. A template whose default this node cannot
        read gets no word and a warning: a rung nobody chose (it was `xhigh`, a step
        above qwen4-35b's own `high`) is not sent in its place."""
        body = super()._build_extra_body(
            reasoning_effort, reasoning_budget_tokens, effective_max_tokens=effective_max_tokens,
        )
        if "chat_template_kwargs" not in body:
            word = self._template_default if self._template_default in self._template_efforts else None
            owner = self._reasoning_effort_raw if reasoning_effort is None else reasoning_effort
            owner = str(owner or "").strip().lower()
            if owner and not self._dropped_word_warned:
                # The owner named a word and the template refused it; what goes
                # out instead is a word nobody chose (Ark's and Zcode's review).
                self._dropped_word_warned = True
                logger.warning(
                    "strata '%s': effort '%s' is not a word the chat template accepts "
                    "(%s, from the %s) — sending %s in its place",
                    self.alias, owner, "/".join(self._template_efforts),
                    self._template_efforts_source, word or "no word",
                )
            if word:
                body["chat_template_kwargs"] = {"reasoning_effort": word}
            elif not self._no_effort_word_warned:
                # The hole this method closes stays open here: no template
                # default among the words, and no `xhigh` to fall back on.
                self._no_effort_word_warned = True
                logger.warning(
                    "strata '%s': no effort word to send — the template's default (%s) is not "
                    "among its words (%s, from the %s); Strata fills these calls from its own "
                    "shared settings, and the usage row cannot name the rung",
                    self.alias, self._template_default or "unset",
                    "/".join(self._template_efforts), self._template_efforts_source,
                )
        return body

    def _sampling_on_the_wire(
        self,
        extra_body: Dict[str, Any],
        sampling: Dict[str, Any],
    ) -> Dict[str, Any]:
        """The base's, and on a call served to a peer the checkpoint switch off
        (PEER_CHECKPOINT_OFF) unless `_ensure` found room for it. Here because
        every request path — plain, stream, tools, vision — passes its final
        `extra_body` through this method just before the call, the vision path's
        thinking-off body included, which `_build_extra_body` does not see. No
        decision is off. An owner's call is sent as before: its conversation is
        the one the cache is for."""
        sampling = super()._sampling_on_the_wire(extra_body, sampling)
        if peer_being_served() is not None and not self._guest_checkpoint_on():
            extra_body.update(PEER_CHECKPOINT_OFF)
        return sampling

    async def _ensure(self, messages=None):
        """The base's (the last-call record and the KV snapshot restore, for
        `messages`), and for a call served to a peer the supervisor's answer to
        whether it goes out with checkpointing on (`guest_checkpoint`), read
        here because this is the last await before the wire body is built. A
        supervisor that cannot answer, or fails to, means off."""
        client = await super()._ensure(messages)
        peer = peer_being_served()
        if peer is not None:
            on = False
            decide = getattr(self.supervisor, "guest_checkpoint", None)
            if decide is not None:
                try:
                    on = bool(await decide(peer))
                except Exception as e:
                    logger.warning(
                        "strata '%s': the guest checkpoint decision failed (%s: %s); "
                        "the call goes out with checkpointing off", self.alias, type(e).__name__, e,
                    )
            _GUEST_CHECKPOINT.set((id(self), peer, on))
        return client

    def _guest_checkpoint_on(self) -> bool:
        """Whether `_ensure` decided on for the call being served to this peer now."""
        peer = peer_being_served()
        decision = _GUEST_CHECKPOINT.get()
        return (peer is not None and decision is not None
                and decision[0] == id(self) and decision[1] == peer and decision[2])

    def _record_usage(self, raw_usage: Any, **kwargs) -> Dict[str, Any]:
        """The base's, and for a call served to a peer its size and how it went
        out, for the next decision (`StrataSupervisor.note_guest_call`)."""
        usage = super()._record_usage(raw_usage, **kwargs)
        peer = peer_being_served()
        note = getattr(self.supervisor, "note_guest_call", None) if peer is not None else None
        if note is not None:
            size = None
            if usage:
                size = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
            try:
                note(peer, size or None, self._guest_checkpoint_on())
            except Exception:
                logger.debug("strata '%s': the guest call could not be noted", self.alias, exc_info=True)
        return usage

    def supports_vision(self) -> bool:
        """`/props` `modalities.vision` of a running launcher; otherwise what the
        start config would say (ADR-044 point 8).

        A stopped launcher answers from the start it would make, so an image
        routed here starts it on demand, as the base's mmproj answer does; the
        decision is `build_start_config`'s own (`start_reads_images`)."""
        sup = self.supervisor
        if sup is None:
            return False
        proc = getattr(sup, "_proc", None)
        if proc is not None and proc.returncode is None and sup.props:
            modal = sup.props.get("modalities") or {}
            return bool(isinstance(modal, dict) and modal.get("vision"))
        return sup.start_reads_images()

    def _start_window(self) -> Optional[int]:
        """`--max-context` of the start this alias would make, `build_start_config`'s own
        result as vision's is. None when it names none (the engine's default is its own and
        is only known from the engine) or when no start config can be built.

        Cached on the base config file's mtime and size and the alias config: the
        window is read at every turn and every status."""
        sup = self.supervisor
        if sup is None:
            return None
        try:
            base = sup.base_config_path()
            st = base.stat()
        except (_base.LlamaServerError, OSError):
            return None
        key = (str(base), st.st_mtime_ns, st.st_size, json.dumps(sup.config, sort_keys=True, default=str))
        if self._start_window_cache is not None and self._start_window_cache[0] == key:
            return self._start_window_cache[1]
        try:
            raw = _flag_value(sup.build_start_config(0)["args"], "--max-context")
        except (_base.LlamaServerError, OSError, ValueError) as e:
            logger.info("strata[%s]: no start config to read the window from: %s", self.alias, e)
            raw = None
        answer = int(raw) if raw is not None and raw.isdigit() and int(raw) > 0 else None
        self._start_window_cache = (key, answer)
        return answer

    def _model_name(self) -> str:
        return self.model or "strata"

    async def _tokens_of_one_user_turn(self, text: str) -> int:
        """Strata `POST /v1/messages/count_tokens`: the prompt the engine would read for
        one user turn, chat template rendered and tokenized, the model not run. The
        launcher has no raw `/tokenize` (verified against Strata v0.2.11 serve/server.py
        and a live launcher: 404)."""
        data = await self._engine_post("/v1/messages/count_tokens", {
            "model": self._model_name(),
            "messages": [{"role": "user", "content": text}],
        })
        count = data.get("input_tokens") if isinstance(data, dict) else None
        if not isinstance(count, int) or count < 0:
            raise EngineCountError(
                f"'{self.alias}': count_tokens answered without input_tokens; not guessing")
        return count

    async def engine_token_count(self, text: str, *, as_prompt: bool = False) -> int:
        """The prompt count as the engine gives it; without `as_prompt`, the text
        alone: the template's own tokens (an empty turn, asked once per child start) are
        taken off, so that counts of pieces add up to the count of their sum."""
        whole = await self._tokens_of_one_user_turn(text)
        if as_prompt:
            return whole
        props, model = self.supervisor.props, self._model_name()
        cached = self._empty_turn_tokens
        if cached is not None and props is not None and cached[0] is props and cached[1] == model:
            empty = cached[2]
        else:
            empty = await self._tokens_of_one_user_turn("")
            # Taken again after the call: a restart in between must not be cached under the old child.
            props = self.supervisor.props
            self._empty_turn_tokens = (props, model, empty) if props is not None else None
        return max(0, whole - empty)

    @classmethod
    def _is_retryable(cls, error: Exception) -> bool:
        """A call served to a peer is never retried here: the engine is the
        owner's, and a peer told 503 comes back on its own (ADR-044 point 9)."""
        if peer_being_served() is not None:
            return False
        return super()._is_retryable(error)

    async def peer_refusal(self, peer_id: Optional[str] = None) -> Optional[str]:
        """Why a peer may not be served on this alias now, or None (ADR-044 point 9).

        Starting, failed or draining: refused; after an engine death a person
        resets the launcher (point 3), a peer does not. Stopped: the request
        may begin the start in the background and is answered loading, or is
        refused with the reason it may not (`_peer_start_refusal`). Running:
        served, whatever our own conversations hold in the conversation cache
        and whether or not an owner call is running (Mike's call, 2026-10-20).

        Served with checkpointing off (PEER_CHECKPOINT_OFF), a peer's call
        parks nothing, so it cannot evict a conversation of ours with a
        snapshot of its own. It goes out with checkpointing on only when the
        cache has room for that snapshot and one slot more (amendment of
        2026-11-13, `StrataSupervisor.guest_checkpoint`); if more new
        conversations of ours follow than that one slot, Strata's oldest-first
        eviction takes one of ours, not the peer's. What it can still do is the engine's ordinary
        switch: its arrival parks the conversation of ours that is live, as a
        switch between two of our own agents does, and with the cache full
        that park evicts the oldest entry. Strata serves one request at a time
        here (no `--batch` in the start config): a peer's call queues behind
        an owner call running, and the owner's next call queues behind it."""
        return await self._peer_refusal_now(peer_id)

    def _loading(self) -> str:
        return StartingRefusal(
            f"'{self.alias}' is loading (the Strata launcher is starting); try again shortly"
        )

    async def _peer_refusal_now(self, peer_id: Optional[str] = None) -> Optional[str]:
        sup = self.supervisor
        state = _strata_state(sup)
        if state == "starting":
            return self._loading()
        if state == "draining":
            return f"'{self.alias}' is stopping (the Strata launcher is draining)"
        if state == "failed":
            return (
                f"'{self.alias}' is not running: it was stopped after an engine failure, "
                "and this node's owner starts it again, a peer's request does not"
            )
        if state == "stopped":
            return await self._peer_start_refusal(peer_id) or self._loading()
        return None

    async def _peer_start_refusal(self, peer_id: Optional[str]) -> Optional[str]:
        """Why a peer's request may not begin a start of the stopped launcher, or
        None when it began one or one is under way (ADR-044 point 9).

        (0) DPC's own install: a peer's request never sets off its fetch (~700 MB).
        (a) The card: the refusal the owner's start would meet (`_card_held_error`), unless
            the owner allows a swap and the swap's own conditions hold now: the switch is on,
            nothing waits in the card queue and the holder is not busy
            (`_why_a_peer_may_not_swap`, ADR-044 amendment 2026-11-06). Then the start is
            begun and swaps the holder out itself, through the owner's path, which asks the
            same again before it marks anything; the card's free VRAM is not read, because the
            holder is what takes it, and the owner's own swap reads none either.
        (b) Free VRAM: Strata sizes its expert cache to what is free, so the
            config holds no per-model figure; the bar is physical VRAM less this
            alias's own reserve (`vram_reserve`: the alias's `vram_reserve_mib`,
            else the base config's `--vram-reserve-mib`, else the 2048 MiB
            fallback; ADR-052 L11, one reserve per engine), named in the refusal."""
        sup = self.supervisor
        pending = sup.peer_start_task
        if pending is not None and not pending.done():
            return None
        if sup.install_is_the_pin():
            try:
                installed = await asyncio.to_thread(_strata_fetcher.resolve_install, sup.config)
            except (ValueError, OSError) as e:
                return f"'{self.alias}' is not running: DPC's own install of Strata {STRATA_RELEASE_TAG} is unusable ({e})"
            retained = None
            if installed is None:
                retained = (await asyncio.to_thread(sup._plan_pin_start, None))["start"]
            if installed is None and retained is None:
                return (
                    f"'{self.alias}' is not running: Strata {STRATA_RELEASE_TAG} is not installed on "
                    "this node yet, and a peer's request does not fetch it"
                )
        not_started = f"'{self.alias}' is not running, and a peer's request does not start it now"
        swaps_the_holder = False

        def card_refusal() -> Optional[str]:
            nonlocal swaps_the_holder
            swaps_the_holder = False
            # Asked as the peer's: the P2P door calls this gate before it marks the call
            # (`_local_engine_refusal` runs outside `serving_a_peer`), and unmarked
            # `_card_held_error` names a card lease in the owner's words (ADR-052 L3, L13; S3e).
            with _base.serving_a_peer(peer_id or "peer"):
                held = sup._card_held_error()
                why = sup._why_a_peer_may_not_swap() if held is not None else None
            if held is None:
                return None
            if why is None and not isinstance(held, _base.CardQueueRefusal):
                swaps_the_holder = True
                return None
            if isinstance(held, _base.CardQueueRefusal):
                return f"{not_started}: {why or 'a request on this node is waiting for the card'}"
            if not held.holder_alias:
                # A card lease holds the card: a peer is told no holder name (ADR-052 L3, L13).
                return f"{not_started}: this node's GPU is busy with another job right now; {why}"
            return f"{not_started}: the card is held by {held.holder_engine} alias '{held.holder_alias}'; {why}"

        refusal = card_refusal()
        if refusal:
            return refusal
        if not swaps_the_holder:
            free, total, (reserve, source) = await asyncio.gather(
                asyncio.to_thread(_base._free_vram_mib), asyncio.to_thread(_base._total_vram_mib),
                asyncio.to_thread(sup.vram_reserve),
            )
            if free is None or total is None:
                return f"{not_started}: the card's free VRAM cannot be read"
            # One reserve per engine (ADR-052 L11; Mike's decision of 2026-11-23): what this alias
            # leaves free, the engine's own `--vram-reserve-mib`, and 2048 only when nothing is set.
            needed = total - reserve
            if free < needed:
                return (
                    f"{not_started}: {free} MiB of VRAM free, {needed} MiB needed: the card's "
                    f"{total} MiB less {reserve} MiB ({source})"
                )
            # Asked again: the reads above awaited, and an owner start may have claimed the card.
            refusal = card_refusal()
            if refusal:
                return refusal
        if sup.start_for_peer(peer_id):
            if swaps_the_holder:
                logger.info(
                    "strata '%s': peer %s started the launcher, and the start stops the holder of "
                    "the card first (swap_when_idle, no queue, the holder idle)",
                    self.alias, peer_id or "unknown",
                )
            else:
                logger.info(
                    "strata '%s': peer %s started the launcher (the card not held by the other "
                    "engine, %d MiB of VRAM free, %d MiB needed: %d MiB less %d MiB, %s)",
                    self.alias, peer_id or "unknown", free, needed, total, reserve, source,
                )
        return None

    def engine_failure(self) -> Optional[Dict[str, Any]]:
        return getattr(self.supervisor, "failure", None)

    def reset_engine_failure(self) -> Optional[Dict[str, Any]]:
        """Let the next call start the launcher again after an engine death."""
        return self.supervisor.reset_failure()

    def engine_status(self) -> Dict[str, Any]:
        sup = self.supervisor
        return {
            "engine_version": sup.engine_version,
            "pin": strata_pin(),
            "start_config": str(sup.start_config_used) if sup.start_config_used else None,
            "failure": sup.failure,
            "vram_released": sup.vram_released,
            "last_stop_vram": dict(sup.last_stop_vram),
        }


def _strata_state(sup: StrataSupervisor) -> str:
    proc = sup._proc
    if sup.failure is not None:
        return "failed"
    if proc is not None and proc.returncode is None:
        if sup._draining:
            return "draining"
        return "running" if sup.props else "starting"
    return "stopped"


def metrics_summary(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """The part of the launcher's `/metrics` the providers UI shows (ADR-044 point 7)."""
    engine = metrics.get("engine") if isinstance(metrics.get("engine"), dict) else {}
    cache = metrics.get("conversation_cache") if isinstance(metrics.get("conversation_cache"), dict) else {}
    hw = metrics.get("hardware") if isinstance(metrics.get("hardware"), dict) else {}
    live = metrics.get("live") if isinstance(metrics.get("live"), dict) else {}
    total, used = hw.get("gpu_mem_total"), hw.get("gpu_mem_used")
    free_mib = None
    if isinstance(total, (int, float)) and isinstance(used, (int, float)) and total >= used:
        free_mib = int(total - used) >> 20
    return {
        "live_state": live.get("state"),
        "max_context": engine.get("max_context"),
        "images": engine.get("images"),
        # Which drafter the engine started with (mtp | dflash2 | off) and, when it is not the
        # one asked for, why, in the launcher's words; both are keys of /metrics `engine`
        # (strata_control/drafting.py engine_info), "" or absent when the launcher says none.
        "drafter": engine.get("drafting"),
        "drafting_note": engine.get("drafting_note"),
        "vram_free_mib": free_mib,
        "conversation_cache": {
            k: cache.get(k) for k in (
                "enabled", "budget_mib", "slots", "parked", "bytes", "parks", "restores", "evictions",
            )
        },
        # The admission rules as the engine's INFO line reports them: it names the
        # RAM floor and the minimum length, not the park gain (None).
        "cache_admission": {
            "min_free_mib": engine.get("conversation_cache_min_free_mib"),
            "min_tokens": engine.get("conversation_cache_min_tokens"),
            "park_gain": engine.get("conversation_cache_park_gain"),
        },
    }


async def strata_status(sup: StrataSupervisor, metrics_timeout_s: float = 3.0) -> Dict[str, Any]:
    """One Strata alias as the UI shows it. Reads `/metrics` of a running
    launcher only; never starts one."""
    state = _strata_state(sup)
    version = sup.engine_version
    expected = sup._expected_engine_version()
    failure = dict(sup.failure) if sup.failure else None
    out: Dict[str, Any] = {
        "alias": sup.alias,
        "engine": sup.ENGINE,
        "state": state,
        "port": sup.port if state in ("running", "draining", "starting") else None,
        "engine_version": version,
        "pin": strata_pin(),
        # Against the running pin's own engine version, or a checkout's own live engine.
        "version_matches": None if (not version or not expected) else version == expected,
        "failure": failure,
        "vram_released": sup.vram_released,
        "last_stop_vram": dict(sup.last_stop_vram),
        "start_config": str(sup.start_config_used) if sup.start_config_used else None,
        # The pin folder the launcher runs from (the retained one after a rollback).
        "running_pin": (sup._pin_root.parent.name if sup._pin_root is not None
                        and state in ("running", "draining", "starting") else None),
        # The five cache flags as the start config that launch used writes them.
        "start_cache_flags": sup.start_cache_flags(),
        "metrics": None,
        "metrics_error": None,
    }
    if state in ("running", "draining"):
        try:
            metrics = await asyncio.wait_for(sup._get("/metrics"), metrics_timeout_s)
            out["metrics"] = metrics_summary(metrics if isinstance(metrics, dict) else {})
        except Exception as e:  # a status read must not fail the panel
            out["metrics_error"] = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    return out


async def local_engine_status(metrics_timeout_s: float = 3.0) -> Dict[str, Any]:
    """Who holds the card, and every Strata alias's supervisor state. Read-only.

    `free_commit` is the host's GlobalMemoryStatusEx reading (commit_memory): the
    conversation cache's hint names it (ADR-044). Off Windows it is physical memory
    by psutil with both commit fields None, which the resident budget's hint reads.
    `engine_backends` are the `strata_engine_backend` values this machine may
    take (the editor's choices), empty on a machine with no Strata Control.
    `pins` is per engine (`llama.cpp`, `strata`): the pin, the installed pins, the
    retained pin, the running pin, and `rolled_back_to` after a rollback. `last_swap` is
    the last idle swap of one engine for another this process made (ADR-044, amendment
    2026-11-02): from, to, their engines, `at`, and `parked_dropped`; None before one.
    `card_holders` is every holder, `card_queue` the line and `last_background_skip` each
    background call's last skip (the card queue, rule 10). These last two name the owner's
    agents and chats or aliases; this status goes to the owner's own UI and to no peer.
    `slot_queue` maps each alias with a held slot to who holds it and who waits, by kind and
    since (ADR-044, amendment 2026-11-17, the slot queue, point 9).
    `kv_snapshots` maps each active alias of either engine that has a KV snapshots folder
    (configured or registered at launch) to `kv_snapshots.status_of`: folder, files, bytes,
    cap_bytes, oldest_expiry, last_save, last_restore and off_reason (ADR-044, KV snapshots,
    point 10)."""
    strata = [
        await strata_status(sup, metrics_timeout_s)
        for sup in list(_ACTIVE_SUPERVISORS.values())
        if isinstance(sup, StrataSupervisor)
    ]
    try:
        backends = _strata_fetcher.engine_backends()
    except ValueError:
        backends = []
    try:
        pins = await asyncio.to_thread(_base._pins_status)
    except Exception as e:  # a status read must not fail the panel
        logger.warning("local engine pins unreadable: %s", e)
        pins = None
    snapshots = await asyncio.to_thread(_kv_snapshots_status, list(_ACTIVE_SUPERVISORS.items()))
    return {"card_holder": card_holder(), "strata": strata, "free_commit": read_free_commit_or_physical(),
            "engine_backends": backends, "pins": pins, "last_swap": _base.last_swap(),
            "card_holders": _base.card_holders(), "card_queue": _base.card_queue(),
            "slot_queue": _base.slot_queue(),
            "last_background_skip": _base.last_background_skip(), "kv_snapshots": snapshots}


def _kv_snapshots_status(supervisors) -> Dict[str, Any]:
    """alias -> `kv_snapshots.status_of` for each alias with a folder; reads each index once."""
    out: Dict[str, Any] = {}
    for alias, sup in supervisors:
        config = getattr(sup, "config", None)
        configured = isinstance(config, dict) and bool(config.get("slot_save_path"))
        if not configured and kv_snapshots.folder_of(alias) is None:
            continue
        try:
            out[alias] = kv_snapshots.status_of(alias)
        except Exception as e:  # a status read must not fail the panel
            logger.warning("KV snapshots status of '%s' unreadable: %s", alias, e)
    return out


def strata_supervisor_of(alias: str) -> Optional[StrataSupervisor]:
    sup = _ACTIVE_SUPERVISORS.get(alias)
    return sup if isinstance(sup, StrataSupervisor) else None
