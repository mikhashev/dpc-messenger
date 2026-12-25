# dpc_client_core/providers/whisper_provider.py
"""The voice provider `local_whisper`: Whisper large-v3-turbo on audio.cpp, on every machine.

A call is heard by an `audiocpp_server` of the alias's own (`music/audiocpp.py` `AudioCppTranscriber`), under its own
card lease `whisper:<alias>:audio.cpp`; a GPU alias has a CPU twin (`<alias>@cpu`, ADR-052 L12) with a server of its
own and no lease. This module chooses where a call runs (L12), estimates how long it takes (L10), keeps the servers
across a providers reload and stops them at the shutdown. Nothing here imports torch. The transformers and mlx Whisper
that used to run in this process or in a model child were retired on 2026-12-24 (ADR-058, the retirement amendment;
Mike's call, team chat 1190); the type `local_whisper` and `providers.json` stay as they were."""

import asyncio
import dataclasses
import logging
import math
import os
import shutil
import time
from typing import Awaitable, Callable, Dict, Any, Mapping, Optional, List, Set, Tuple

from ..managers.llama_server_supervisor import on_the_owner_loop
from ..resource_snapshot import async_log_operation_resources
from .base import AIProvider, ModelNotCachedError

logger = logging.getLogger(__name__)

# What hears every alias, whatever its `model` says (`music/audiocpp.py` WHISPER_CHECKPOINT, repeated here so that a
# provider is built without importing the music package).
WHISPER_CHECKPOINT = "openai/whisper-large-v3-turbo"

DEFAULT_IDLE_UNLOAD_S = 300.0
# How long shutdown waits for running transcriptions before it stops their servers anyway.
SHUTDOWN_DRAIN_S = 10.0
# Share of `shutdown_unload`'s budget given to waiting for running transcriptions.
_SHUTDOWN_DRAIN_FRACTION = 0.8

# Start figures of audio.cpp's Whisper (large-v3-turbo Q8_0) by `--backend`, until this process measures its own
# (`_note_run`; ADR-052 L10, L12). `start_s`: the server's start and the model's load; `voice` and `song`: a fixed start
# and the audio seconds heard per second after it, for a recording heard whole and for a song heard in windows.
#   cuda, measured 2026-12-24 on an RTX PRO 4500 (warm): 30 s of audio in 0.3 s, 206 s in 1.3, 317 s in 2.7, 319 s in
#     1.6-5.1, 384 s in up to 10.9; the first call of a 30 s clip 3.4 s; songs in windows: 100 s in 2.2 s, 206 s in 6.9,
#     317 s in 7.0, 384 s in 8.8. The pairs err long for most of them.
#   cpu, measured 2026-12-24 on one desktop processor of 32 threads (warm): 30 s of audio in 4.4-4.7 s, 56 s in 18; a
#     song of 56 s in windows 33-35 s; the start about 2 s. A weaker processor is slower: its own first warm call
#     of 10 s or more corrects it (a cold one gives only the start).
# A backend absent here (metal, vulkan) is unknown until such a warm call: a cold one cannot be split into start and work.
_START_FIGURES: Dict[str, Dict[str, Any]] = {
    "cuda": {"start_s": 3.1, "voice": (0.3, 75.0), "song": (0.5, 35.0)},
    "cpu": {"start_s": 2.0, "voice": (0.5, 3.0), "song": (0.5, 1.6)},
}
# What this process measured, per backend: `start_s`, and the audio seconds heard per second of a warm call by `voice` or
# `song`. Per process, not per provider: the model is the same for every alias, and a reload builds new objects.
_MEASURED: Dict[str, Dict[str, float]] = {}
# A run shorter than this says more of its fixed start than of its speed: it is not recorded.
_MIN_MEASURED_AUDIO_S = 10.0
# ADR-052 L4: the margin a person's door keeps for the transcription itself, `max(10 s, estimate)`.
MIN_MARGIN_S = 10.0

# ADR-052 L12 (slice S3d): the CPU twin of a GPU alias. Its alias is the GPU alias plus this suffix;
# it lives beside its GPU alias, never in `providers.json` nor in the providers manager's list.
CPU_TWIN_SUFFIX = "@cpu"
# The twin's own idle stop (L12, "Residency": short, proposed 60 s; Mike #71). A start value.
TWIN_IDLE_UNLOAD_S = 60.0
# L12, "Enough RAM": a cold CPU route is taken only when available host RAM covers the CPU server plus a margin.
# Measured 2026-12-24: the CPU server's working set peaked at 2168 MiB, for a voice recording and for a song.
_TWIN_RAM_MIB = 2200
_RAM_MARGIN_MIB = 1024
# L12's three settings, `[local_transcription]` (settings.py reads the file first): the code defaults
# when no source is registered (a provider built outside the service). Item 9 (2026-11-23): cpu_max_s
# 600 and the factor 1.0; cpu_max_audio_s 300 (Mike #71).
DEFAULT_CPU_MAX_S = 600.0
DEFAULT_CPU_MAX_AUDIO_S = 300.0
DEFAULT_CPU_CONTENTION_FACTOR = 1.0
_CPU_ROUTE_KEYS = {"cpu_max_s": DEFAULT_CPU_MAX_S, "cpu_max_audio_s": DEFAULT_CPU_MAX_AUDIO_S,
                   "cpu_contention_factor": DEFAULT_CPU_CONTENTION_FACTOR}
# The two caps whose 0 turns the CPU route off (Mike, 2026-11-24, Q3), as `idle_unload_s` 0 is never
# and `queue_wait_s` 0 is do not wait. The factor is a multiplier, not a switch.
_CPU_ROUTE_SWITCHES = ("cpu_max_s", "cpu_max_audio_s")
_cpu_route_source: Optional[Callable[[], Dict[str, Any]]] = None
# ADR-052 L12 point 3 (Mike, 2026-11-24, Q2): the local Whisper transcriptions running on the CPU now
# (a CPU twin's, or any alias whose server runs on the CPU), by call, holding the alias. Each
# is CPU contention for the next choice.
_CPU_RUNS: Dict[int, str] = {}


def loaded_whisper_models() -> List[Dict[str, Any]]:
    """Read-only snapshot of the running audio.cpp Whisper servers, one row per server."""
    models: List[Dict[str, Any]] = []
    for (alias, cpu), slot in list(_AUDIOCPP_SLOTS.items()):
        engine = slot.engine
        pid = getattr(getattr(engine, "_proc", None), "pid", None)
        if engine is None or not engine.alive() or pid is None:
            continue
        backend = getattr(getattr(engine, "config", None), "backend", slot.backend)   # what the running server started on
        models.append(
            {
                "kind": "whisper",
                "name": alias,
                "model": WHISPER_CHECKPOINT,
                "location": "ram" if cpu else ("unified" if backend == "metal" else "vram"),
                "device": "cpu" if cpu else backend or "cuda",
                "in_process": False,
                "ram_mb": None,
                "vram_mib": None,
                "pid": pid,
            }
        )
    return models


def cpu_transcriptions_running() -> List[str]:
    """The aliases of the local Whisper transcriptions running on the CPU now, one per call, in the
    order they began (L12 point 3)."""
    return list(_CPU_RUNS.values())


def set_cpu_route_source(source: Optional[Callable[[], Dict[str, Any]]]) -> None:
    """Where L12 reads `cpu_max_s`, `cpu_max_audio_s` and `cpu_contention_factor` (a dict of them). A
    getter, read on every choice, so a settings change applies without a restart."""
    global _cpu_route_source
    _cpu_route_source = source


def cpu_route_settings() -> Dict[str, float]:
    """L12's three numbers: the registered source's, each one that is not a figure above 0 replaced
    by the code default (logged). `cpu_max_s` or `cpu_max_audio_s` at 0 stays 0: the CPU route off
    (Mike, 2026-11-24)."""
    values = dict(_CPU_ROUTE_KEYS)
    source = _cpu_route_source
    if source is None:
        return values
    try:
        read = source() or {}
    except Exception:
        logger.warning("Whisper: L12's settings are unreadable; using the defaults", exc_info=True)
        return values
    for key, default in _CPU_ROUTE_KEYS.items():
        if key in _CPU_ROUTE_SWITCHES and _a_zero(read.get(key)):
            values[key] = 0.0
            continue
        figure = _a_positive(read.get(key))
        if figure is None:
            if key in read:
                logger.warning("Whisper: [local_transcription] %s %r is not a figure above 0; using %g",
                               key, read.get(key), default)
            continue
        values[key] = figure
    return values


def available_ram_mib() -> Optional[float]:
    """Available host RAM in MiB (`psutil.virtual_memory().available`, the one instrument of L12's
    gate, log and UI), or None when it cannot be read."""
    try:
        import psutil
        return _a_positive(psutil.virtual_memory().available / 2**20)
    except Exception:
        logger.debug("Whisper: the host's available RAM could not be read", exc_info=True)
        return None


def cpu_ram_check() -> tuple:
    """(ok, words): whether available host RAM covers a CPU Whisper (`_TWIN_RAM_MIB`) plus the margin
    (ADR-052 L12, "Enough RAM"). RAM that cannot be read does not cover it: a route that cannot be
    shown to fit is not taken."""
    need = _TWIN_RAM_MIB + _RAM_MARGIN_MIB
    available = available_ram_mib()
    if available is None:
        return False, f"the host's available RAM could not be read ({need} MiB needed)"
    if available < need:
        return False, f"{available:.0f} MiB of host RAM available, {need} MiB needed"
    return True, f"{available:.0f} MiB of host RAM available, {need} MiB needed"


def is_cpu_twin(provider: Any) -> bool:
    """Whether `provider` is a GPU alias's CPU twin (ADR-052 L12): never a default, never preloaded."""
    return getattr(provider, "is_cpu_twin", False) is True


class RoutedToCpu(Exception):
    """L12 sent this call to the GPU alias's CPU twin (ADR-052 3.1, "Selection"). Not a refusal:
    nothing waited and nothing was asked of the card. `transcribe_with_route` catches it and calls
    `twin` with the same arguments. `decision` is what L12 read; `if_it_fails` is set for an agent's
    tool inside its own turn on a local alias (section 3.5), whose twin failure is refused at once."""

    def __init__(self, twin: "LocalWhisperProvider", decision: Dict[str, Any],
                 if_it_fails: Optional[Callable[[str], Exception]] = None):
        super().__init__(f"routed to the CPU twin '{twin.alias}'")
        self.twin = twin
        self.decision = decision
        self.if_it_fails = if_it_fails


class TranslationRefused(RuntimeError):
    """The call asks for a translation, which local Whisper does not do. The settings are at fault, not the engine: no
    door sends the audio on to a cloud or a peer because of it."""


class TwinDidNotLoad(RuntimeError):
    """The CPU twin's server did not start, before any audio was processed."""


async def transcribe_with_route(provider: Any, audio_path: str, release_if_loaded_here: bool = False,
                                **kwargs: Any) -> Dict[str, Any]:
    """The selector every door calls instead of `provider.transcribe` (ADR-052 3.1, L12): the call
    as asked, and when the GPU alias's L12 says CPU (`RoutedToCpu`), the CPU twin with the same
    `language`, `task`, length and `release_if_loaded_here`. The card's own arguments (`purpose`,
    `wait_s`, `expected_s`, `on_wait`) have no use there; `check` runs once before the twin starts, as
    it would at a grant. No switch in mid-flight (Zcode #69), but a twin that did not load has not
    flown (Johnny #63-5): that call goes to the card's line (`cpu_route=False`), or inside an agent's
    own turn (3.5, `if_it_fails`) is refused at once. A failure while transcribing is the call's.

    The door's `wait_s` is a deadline from this call's start (Zcode #88-4): the line gets what is left
    of it after L12's choice and the twin's failed load, never the whole bound again."""
    # Passed only when set, as each door passed it before the selector.
    released = {"release_if_loaded_here": True} if release_if_loaded_here else {}
    bound_s = kwargs.get("wait_s")
    deadline = None if bound_s is None else time.monotonic() + max(0.0, float(bound_s))
    try:
        return await provider.transcribe(audio_path, **released, **kwargs)
    except RoutedToCpu as routed:
        twin = routed.twin
        check = kwargs.get("check")
        if check is not None:
            await check()
        try:
            result = await twin.transcribe(audio_path, release_if_loaded_here,
                                           language=kwargs.get("language"), task=kwargs.get("task"),
                                           audio_s=kwargs.get("audio_s"),
                                           with_detail=bool(kwargs.get("with_detail")))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if routed.if_it_fails is not None:
                raise routed.if_it_fails(str(exc) or type(exc).__name__) from exc
            if not isinstance(exc, TwinDidNotLoad):
                raise
            logger.info("Whisper '%s': the CPU twin did not load (%s); %s goes to the line for the card",
                        getattr(provider, "alias", provider), exc, kwargs.get("purpose") or "the call")
        else:
            return {**(result or {}), "device": "cpu"}
    if deadline is not None:
        kwargs["wait_s"] = max(0.0, deadline - time.monotonic())
    return await provider.transcribe(audio_path, **released, **kwargs, cpu_route=False)


def _a_zero(value: Any) -> bool:
    """Whether `value` is the number 0 (a figure or its text), never a bool."""
    if isinstance(value, bool):
        return False
    try:
        return float(value) == 0
    except (TypeError, ValueError):
        return False


def _a_positive(value: Any) -> Optional[float]:
    """A finite figure above 0, else None (unknown, never 0: ADR-052 L10)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def audio_seconds(audio_path: str) -> Optional[float]:
    """The length of an audio file, or None when it cannot be read (ADR-052 L10: "the duration is
    ffprobe's"). ffprobe when it is on PATH, read as `service.measure_recording_seconds` reads it;
    else soundfile, which reads WAV, FLAC and Ogg but not WebM. 0 is unknown. Blocking."""
    try:
        from pathlib import Path
        from ..music.identity import MediaTools, probe_metadata

        tools = MediaTools.discover()
        if tools.ffprobe:
            seconds = _a_positive(probe_metadata(Path(audio_path), tools).get("duration_s"))
            if seconds is not None:
                return seconds
    except Exception:
        logger.debug("Whisper: ffprobe could not read the length of %s", audio_path, exc_info=True)
    try:
        import soundfile as sf
        return _a_positive(sf.info(audio_path).duration)
    except Exception:
        return None


def card_ask(provider: Any, purpose: str, audio_path: str, *, bound_s: Optional[float] = None,
             caller_left_s: Optional[float] = None, audio_s: Optional[float] = None,
             declared_s: Any = None, song: bool = False) -> Dict[str, Any]:
    """What a door passes to `transcribe` for the card (ADR-052 L4, the S3 row): `purpose`, its
    `wait_s` and the transcription's `expected_s`. Blocking (it may run ffprobe): call it in a thread.

    `expected_s` is the provider's own estimate for this file (`expected_seconds`), None when unknown
    or when the provider keeps no figures. `wait_s` follows L4, "the queue's deadline is never longer
    than its caller's": `min(caller_left_s - margin, bound_s)`, the margin being `max(10 s,
    expected_s)` (10 s when the estimate is unknown). Either side None drops out; both None is no
    deadline (`wait_s=None`, until cancelled). A peer's door passes neither: the lease line gives a
    peer what is left of its 120 s trip (`card_lease.PEER_TRIP_S`, L13).

    Slice S3a builds the ask and the doors pass it; since S3b `transcribe` hands these three to
    `CardLease.use` (`purpose` names the use, `wait_s` bounds the wait in the lease line, `expected_s`
    is what a later waiter's estimate counts for this call).

    The length is `audio_s` when the door has it, else the probe's (`audio_seconds`); when the probe
    reads none (no ffprobe, and soundfile does not read WebM, the recorder's default) it is
    `declared_s`, the recorder's own `duration_seconds` (ADR-052 L10: "ffprobe's, else the
    recorder's declared one"; Johnny #24-3). The probe wins; the declared length is the fallback.

    One length by value (Johnny #30-6): when the length is known (probe or declared), the ask
    carries it as `audio_s`, whether or not the provider keeps an estimator (Ark #44-2), and the call's timeout and
    its recorded speed read that same number. `song`: the call will pass `with_detail`, so the estimate is the one
    for a song heard in windows."""
    if audio_s is None:
        audio_s = audio_seconds(audio_path)
    if _a_positive(audio_s) is None:
        audio_s = _a_positive(declared_s)
    estimate = getattr(provider, "expected_seconds", None)
    expected_s = estimate(audio_s, **({"song": True} if song else {})) if callable(estimate) else None
    wait_s = None if bound_s is None else max(0.0, float(bound_s))
    if caller_left_s is not None:
        margin = max(MIN_MARGIN_S, expected_s or 0.0)
        left = max(0.0, float(caller_left_s) - margin)
        wait_s = left if wait_s is None else min(wait_s, left)
    ask: Dict[str, Any] = {"purpose": purpose, "wait_s": wait_s, "expected_s": expected_s}
    if _a_positive(audio_s) is not None:
        ask["audio_s"] = float(audio_s)
    return ask


def asks_for_the_card(provider: Any) -> bool:
    """Whether a transcription on `provider` would ask this node's card lease (ADR-052 3.1, queueing
    condition 2, slice S3c): a local Whisper whose audio.cpp server does not run on the CPU
    (`LocalWhisperProvider._audiocpp_target`). A cloud provider and a `device: cpu` alias do not.

    One whose target cannot be read counts as the card's, the side a cascade the card has just refused must err on.
    It may ask `nvidia-smi` once per process: blocking, call it in a thread."""
    if (getattr(provider, "config", None) or {}).get("type") != "local_whisper":
        return False
    current = provider._current_owner() if hasattr(provider, "_current_owner") else provider
    target = getattr(current, "_audiocpp_target", None)
    if not callable(target):
        return getattr(current, "device", "auto") != "cpu"
    try:
        return not target()[0]
    except Exception:
        logger.debug("Whisper: where %s runs could not be read; counted as the card's",
                     getattr(current, "alias", current), exc_info=True)
        return True


def card_wait_words(estimate: Optional[Dict[str, Any]]) -> str:
    """A person's line for a transcription waiting for the card (ADR-052 section 4): "transcription
    queued behind audio.cpp (music job J), about 6 min" or "..., time unknown". From the lease's wait
    estimate (L10), which the doors' `on_wait` receives."""
    estimate = estimate or {}
    behind = ", ".join(str(name) for name in estimate.get("behind") or []) or "another job on the card"
    wait_s = _a_positive(estimate.get("wait_s")) if estimate.get("known") else None
    if wait_s is None:
        when = "time unknown"
    elif wait_s < 90:
        when = f"about {max(1, round(wait_s))} s"
    else:
        when = f"about {round(wait_s / 60)} min"
    if wait_s is not None and estimate.get("upper_bound"):
        # An engine's yield is bounded by its stop (never measured): say "at most", as the
        # music engine line does.
        when = f"at most {when}"
    return f"transcription queued behind {behind}, {when}"


def asks_language(call_language: Any) -> bool:
    """True when this call's language is open (None, "", "auto", or the "unknown" an answer without one carries): the
    server detects it."""
    return call_language is None or str(call_language).strip().lower() in ("", "auto", "unknown", "none")


def _work_seconds(place: str, audio_s: Any, song: bool) -> Optional[float]:
    """The seconds a warm call takes for `audio_s` on `place`: the fixed start plus the audio over the speed measured in
    this process, else over the start figure; None when either the length or the speed is unknown."""
    audio = _a_positive(audio_s)
    if audio is None:
        return None
    kind = "song" if song else "voice"
    fixed, ratio = _START_FIGURES.get(place, {}).get(kind, (0.0, None))
    ratio = _MEASURED.get(place, {}).get(kind, ratio)
    from ..managers.card_lease import seconds_from_ratio
    work = seconds_from_ratio(audio, ratio)
    return None if work is None else fixed + work


class WhisperNotDownloaded(ModelNotCachedError):
    """What audio.cpp's Whisper needs and this machine lacks, when DPC can download it: `model_name` is the download's
    name (`model_download_service`), so the doors open its consent dialog as for any model; the text is for a person and
    names no path, as it may reach a peer."""

    def __init__(self, model_name: str, display_name: str, cache_path: str, reason: str):
        super().__init__(model_name=model_name, cache_path=cache_path)
        self.display_name = display_name
        self.args = (reason,)


# -- the audio.cpp servers (Mike's call, DPC Project team chat 936-942, 2026-12-20) ------------------------------
#
# The language is `auto` unless the caller sets one. A voice recording goes whole, with no voice-activity detection; a
# song (`with_detail`) is heard in windows and comes back with the time of each word (`AudioCppTranscriber._hear_a_song`).
_audiocpp_source: Optional[Callable[[], Any]] = None   # `[music]` audio.cpp settings as `audiocpp.AudioCppConfig`
_audiocpp_home: Optional[Any] = None                   # the DPC home the engines' files live under
_AUDIOCPP_SLOTS: Dict[Tuple[str, bool], "_AudioCppSlot"] = {}
# `idle_stop_s` of a server that never idles out (`idle_unload_s` 0).
_NEVER_IDLE_S = 1e9
# The (alias, model) pairs already told that audio.cpp hears them with another model than they name.
_SAID_ANOTHER_MODEL: Set[Tuple[str, str]] = set()
# What an alias may still carry from the transformers Whisper: audio.cpp has no such key. Ignored, never refused.
RETIRED_KEYS = ("temperature", "temperature_fallback", "compression_ratio_threshold", "logprob_threshold",
                "no_speech_threshold", "condition_on_prev_tokens", "batch_size", "chunk_length_s", "compile_model",
                "use_flash_attention", "lazy_loading", "model_child")


class _AudioCppSlot:
    """One alias's audio.cpp server (`cpu` apart, so a GPU alias on a CPU device keeps files of its own) and what the
    call that last used it said of it: the idle seconds and the backend, read by the engine's config source at its start."""

    def __init__(self) -> None:
        self.engine: Any = None
        self.idle_fn: Callable[[], float] = lambda: 0.0
        self.backend: Optional[str] = None
        # A providers reload that no longer wants this server (`_retire_slot`): the task that lets it finish the call it
        # hears and stops it, and whether that task is past the wait and stopping the server.
        self.retiring: Optional["asyncio.Task[None]"] = None
        self.stopping = False
        # The calls on their way to this server or on it, counted from before the first await of the call path
        # (`_audiocpp_engine`) to its end: the engine counts a call as busy only once it holds the card lease, so a call
        # that is checking the package, choosing a route or queued for the lease is seen by this count alone.
        self.pending = 0
        # Why an unload was asked for while a call was on the server: the last call out stops it (`_leave`).
        self.stop_asked: Optional[str] = None
        self.stopper: Optional["asyncio.Task[None]"] = None


def set_audiocpp_source(source: Optional[Callable[[], Any]], dpc_home: Any = None) -> None:
    """Where providers read the audio.cpp settings (`[music] audiocpp_binary`, `audiocpp_models_dir`: a getter returning
    `audiocpp.AudioCppConfig`, read at every start), and the DPC home. Injected by the service; None (a provider built
    outside it) means no audio.cpp, so a call is refused saying so."""
    global _audiocpp_source, _audiocpp_home
    _audiocpp_source = source
    _audiocpp_home = dpc_home


def audiocpp_transcribers() -> List[Any]:
    """The audio.cpp servers built so far, one per alias (and CPU twin)."""
    return [slot.engine for slot in _AUDIOCPP_SLOTS.values() if slot.engine is not None]


def _package_is_here(config: Any) -> bool:
    from ..music.audiocpp import WHISPER_PRECISION, WHISPER_PRECISIONS
    return all((config.models_dir / name).is_file() for name in WHISPER_PRECISIONS[WHISPER_PRECISION].files)


def audiocpp_whisper_is_here() -> bool:
    """Whether audio.cpp's binary and its Whisper package are on disk (stats; blocking): what a caller that downloads
    nothing asks before it calls. The package's pin and ffmpeg are asked at a call (`AudioCppTranscriber.problem`)."""
    if _audiocpp_source is None:
        return False
    try:
        from ..music.audiocpp import server_present
        config = _audiocpp_source()
        return server_present(config) and _package_is_here(config)
    except Exception:
        return False


def _cannot_hear(engine: Any) -> Optional[Exception]:
    """Why `engine` cannot hear a call now, as the error the call fails with; None when it can. `WhisperNotDownloaded`
    where a download DPC offers is the answer (the server, or the Whisper package); else a `RuntimeError` a person can
    act on: no build for this machine, an `audiocpp_binary` that is not there, no ffmpeg. Blocking."""
    why = engine.problem()
    if why is None:
        return None
    from ..managers import audiocpp_fetcher
    from ..managers.music_model_fetcher import AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS as package
    from ..music.audiocpp import server_present
    config = _audiocpp_source()
    if not server_present(config):
        if config.default_binary is not None:   # the person's own binary: DPC's download would not be the one started
            return RuntimeError(f"Local Whisper cannot run: {why}")
        no_build = audiocpp_fetcher.platform_problem()
        if no_build:
            return RuntimeError(f"Local Whisper cannot run: it needs audio.cpp, and {no_build}. Build audio.cpp yourself "
                                "and name its audiocpp_server in the Music Player's engine settings ([music] "
                                "audiocpp_binary), or choose a cloud or a peer's voice provider")
        name = audiocpp_fetcher.display_name_of()
        return WhisperNotDownloaded(audiocpp_fetcher.DOWNLOAD_NAME, name, audiocpp_fetcher.location(),
                                    f"Local Whisper needs {name}, which is not downloaded yet")
    if not _package_is_here(config):
        name = package.display_name_of()
        return WhisperNotDownloaded(package.DOWNLOAD_NAME, name, str(config.models_dir),
                                    f"{name} is not downloaded yet")
    return RuntimeError(f"Local Whisper cannot run: {why}")


def _is_the_model_audiocpp_has(model: Any) -> bool:
    """Whether an alias's `model` names large-v3-turbo: under any owner (`mlx-community/whisper-large-v3-turbo` is the
    same weights), or nothing at all."""
    name = str(model or "").strip().lower().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return name in ("", "whisper-large-v3-turbo", "large-v3-turbo")


def local_whisper_notes(providers: Mapping[str, Any]) -> List[Dict[str, str]]:
    """For the voice settings the person reads: each local Whisper alias whose settings say something other than what
    hears it, as `{alias, why}`: it names another model than the one audio.cpp has, or it asks for a translation, which
    is refused. One note per alias, the refusal first."""
    out: List[Dict[str, str]] = []
    for alias, provider in providers.items():
        if (getattr(provider, "config", None) or {}).get("type") != "local_whisper":
            continue
        model = getattr(provider, "model_name", None)
        if _asks_a_translation(getattr(provider, "task", None)):
            out.append({"alias": alias, "why": "its task is translate, which local Whisper no longer does: its calls are "
                                               "refused until the task is transcribe"})
        elif not _is_the_model_audiocpp_has(model):
            out.append({"alias": alias, "why": f"heard by Whisper large-v3-turbo; the model it names ({model}) is not used"})
    return out


def _asks_a_translation(task: Any) -> bool:
    return str(task or "").strip().lower() == "translate"


# How long a retired server may finish the call it hears before it is stopped anyway.
_RETIRE_WAIT_S = 600.0


async def _stop_for_good(engine: Any) -> None:
    """Stop an audio.cpp server and its timers. One that hears a call is stopped without the unload that would wait for
    the run (a cancel's stop, as for a music job): the call fails, as it does when its server exits."""
    if engine.busy and engine.alive():
        from ..music.audiocpp import CANCEL_STOP
        await engine.stop(CANCEL_STOP)
    await engine.shutdown()


async def shutdown_audiocpp_transcribers() -> None:
    """The backend's shutdown: every audio.cpp server of every alias is stopped, one that hears a call too (the process
    is ending, and a child left running outlives it). Those a providers reload is retiring too (they stay in the slots
    until they stop): the wait for their call is cut short, one already stopping is waited for. Never raises."""
    slots = list(_AUDIOCPP_SLOTS.values())
    _AUDIOCPP_SLOTS.clear()
    for slot in slots:
        task, slot.retiring = slot.retiring, None
        if task is not None:
            if not slot.stopping:
                task.cancel()
            await asyncio.wait([task])
        engine = slot.engine
        if engine is None:
            continue
        try:
            await _stop_for_good(engine)
        except Exception:
            logger.warning("Whisper: stopping an audio.cpp server at shutdown failed", exc_info=True)


def _leave(slot: "_AudioCppSlot") -> None:
    """A call counted in `pending` is over. The last one out carries out an unload asked for meanwhile, in a task of the
    slot's, so that the call's answer does not wait for the stop."""
    slot.pending -= 1
    if slot.pending or slot.stop_asked is None:
        return
    if slot.engine is None or not slot.engine.alive():
        slot.stop_asked = None
    elif slot.retiring is None:   # a retiring server is stopped by its own task
        slot.stopper = asyncio.ensure_future(_stop_after_the_last_call(slot))


async def _stop_after_the_last_call(slot: "_AudioCppSlot") -> None:
    if slot.pending:
        return   # a new call came first: it leaves last
    try:
        await slot.engine.stop("swap", only_if_idle=True)
    except Exception:
        logger.warning("Whisper: stopping audio.cpp after its last call (%s) failed", slot.stop_asked, exc_info=True)
    if not slot.engine.alive():
        slot.stop_asked = None


def _retire_slot(key: Tuple[str, bool], slot: "_AudioCppSlot") -> None:
    """Start retiring `slot`: it stays in the slots (listed as a loaded model, stopped by the shutdown, found again by a
    call of its key) until its call has ended and the server has stopped; then `_slot_retired` drops it. A server that is
    not running, with no call on its way to it, is dropped at once. Without a running loop (a reload outside the
    service) nothing can be stopped from here: the slot stays, so the live server is still listed, and the server's own
    idle stop or the shutdown stops it."""
    if slot.retiring is not None:
        return
    engine = slot.engine
    # busy and not up: a call is starting it; pending: a call that has not reached the engine's lease yet
    if engine is None or not (engine.alive() or engine.busy or slot.pending):
        if _AUDIOCPP_SLOTS.get(key) is slot:
            del _AUDIOCPP_SLOTS[key]
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("Whisper '%s': its audio.cpp server stays up until its idle stop (a providers reload with no "
                       "event loop to stop it on)", key[0])
        return
    task = loop.create_task(_stop_a_retired_server(key[0], slot))
    slot.retiring = task
    task.add_done_callback(lambda done: _slot_retired(key, slot, done))


def _slot_retired(key: Tuple[str, bool], slot: "_AudioCppSlot", task: Any) -> None:
    if slot.retiring is not task:
        return   # taken back by a call of its key, or stopped by the shutdown
    slot.retiring = None
    slot.stopping = False
    if _AUDIOCPP_SLOTS.get(key) is slot:
        del _AUDIOCPP_SLOTS[key]


def _take_back(slot: "_AudioCppSlot") -> bool:
    """A retiring server whose key is wanted again (a second reload brought the alias back, or a call arrived): kept as it
    is, its call undisturbed, unless it has already begun to stop."""
    task = slot.retiring
    if task is None:
        return True
    if slot.stopping:
        return False
    slot.retiring = None
    task.cancel()
    return True


def _runs_on(slot: "_AudioCppSlot", backend: Optional[str]) -> bool:
    """Whether the server of `slot`, if one is up, was started on `backend` (a running server keeps the config it started
    with, so a changed backend word takes effect on a new server only)."""
    engine = slot.engine
    return engine is None or not engine.alive() or getattr(engine.config, "backend", backend) == backend


def _apply_to_running(slot: "_AudioCppSlot") -> None:
    """The idle seconds the alias asks for now, on a server already up: its idle timer reads `config.idle_stop_s` at every
    round, but the config is re-read only at a start."""
    engine = slot.engine
    if engine is None or not engine.alive():
        return
    try:
        idle = slot.idle_fn()
        wanted = _NEVER_IDLE_S if idle <= 0 else idle
        if engine.config.idle_stop_s != wanted:
            engine.config = dataclasses.replace(engine.config, idle_stop_s=wanted)
    except Exception:
        logger.warning("Whisper: applying the idle seconds to a running audio.cpp server failed", exc_info=True)


def retire_audiocpp_slots(providers: Any) -> None:
    """A providers reload: a server whose alias is gone, or whose provider no longer sends its calls there (another
    device word, no `[music]` source), or asks another backend than the one it runs on, is retired (`_retire_slot`): one
    that hears a call is stopped when the call ends (`_RETIRE_WAIT_S` at most). One that stays gets the new provider's
    idle seconds at once; a retiring one whose key is wanted again is taken back."""
    wanted: Dict[Tuple[str, bool], Tuple[Optional[str], Optional[Callable[[], float]]]] = {}
    for provider in providers:
        wants = getattr(provider, "_audiocpp_wants", None)
        if callable(wants):
            wanted.update(wants())
    for key, slot in list(_AUDIOCPP_SLOTS.items()):
        if key not in wanted:
            _retire_slot(key, slot)
            continue
        backend, idle_fn = wanted[key]
        if idle_fn is not None:
            slot.idle_fn = idle_fn
        if not _runs_on(slot, backend):
            _retire_slot(key, slot)
            continue
        slot.backend = backend
        if slot.retiring is not None:
            _take_back(slot)
        _apply_to_running(slot)


async def _stop_a_retired_server(alias: str, slot: "_AudioCppSlot") -> None:
    engine = slot.engine
    deadline = time.monotonic() + _RETIRE_WAIT_S
    while (engine.busy or slot.pending) and time.monotonic() < deadline:
        await asyncio.sleep(0.5)
    slot.stopping = True
    try:
        await _stop_for_good(engine)
    except Exception:
        logger.warning("Whisper '%s': stopping its audio.cpp server after a providers reload failed", alias, exc_info=True)


def _card_seen() -> bool:
    """Whether an NVIDIA card may be here, for a `device: auto` alias on audio.cpp. The C++ server needs no torch, and
    importing torch mid-session would flip the answer (a CPU-only torch on a host with a card says no), so torch is never
    asked: `CUDA_VISIBLE_DEVICES` hiding the cards says no; otherwise an `nvidia-smi` on the PATH says yes. Not cached: a
    stat of the PATH at most."""
    if os.environ.get("CUDA_VISIBLE_DEVICES", None) in ("-1", ""):
        return False
    return shutil.which("nvidia-smi") is not None


def _audiocpp_auto_target() -> Tuple[bool, Optional[str]]:
    """`(cpu, backend)` of a `device: auto` alias: DPC's own pinned build names its backend itself (`_pinned_backend`:
    Metal on Apple Silicon, Vulkan on Linux, the CPU on an Intel Mac or where the card is too old); a binary of the
    person's own is Metal on a Mac, the server's default (cuda) where a card may be, else the CPU, which holds no card.
    audio.cpp's `--backend` default is cuda, which fails to start on a host that has none."""
    import platform
    pinned, backend = _pinned_backend(_card_seen())
    if pinned:
        return backend == "cpu", backend
    if platform.system() == "Darwin":
        return False, "metal"
    if _card_seen():
        return False, None
    return True, "cpu"


def _pinned_backend(card: bool) -> Tuple[bool, Optional[str]]:
    """`(True, backend)` when the server is DPC's pinned build, whose platform decides the backend
    (`audiocpp_fetcher.server_backend`); `(False, None)` for a `[music] audiocpp_binary` of the person's own, or when
    the settings cannot be read."""
    try:
        config = _audiocpp_source() if _audiocpp_source is not None else None
    except Exception:
        config = None
    if config is None or config.default_binary is not None:
        return False, None
    from ..managers.audiocpp_fetcher import server_backend
    return True, server_backend(card)


_idle_unload_source: Optional[Callable[[], float]] = None


def set_idle_unload_source(source: Optional[Callable[[], float]]) -> None:
    """Where providers read `[local_transcription] idle_unload_s` (seconds, 0 = never).
    A getter, read on every schedule, so a settings change applies without a restart."""
    global _idle_unload_source
    _idle_unload_source = source


_unloaded_listener: Optional[Callable[[str, str, str], None]] = None


def set_unloaded_listener(listener: Optional[Callable[[str, str, str], None]]) -> None:
    """Called as `listener(alias, model_name, reason)` after every unload (idle, deferred,
    released after a run, switch, shutdown), so the UI can drop its "model is warm" state.
    Injected by the service; the provider never imports the broadcaster."""
    global _unloaded_listener
    _unloaded_listener = listener


class LocalWhisperProvider(AIProvider):
    """A voice alias of this machine (`type: local_whisper`), heard by Whisper large-v3-turbo on audio.cpp (the module's
    docstring). Its settings: `device` (`auto`, `cuda`, `cpu`; `mps` and `mlx` are Metal), `language` (`auto` or a code),
    `idle_unload_s`, `let_peers_use_cpu_twin` and `cpu_idle_unload_s`. `model` is kept for the lists that match an alias
    by it, and `task` for its refusal of `translate`; `RETIRED_KEYS` are ignored."""

    def __init__(self, alias: str, config: Dict[str, Any]):
        super().__init__(alias, config)
        self.model_name = config.get("model") or WHISPER_CHECKPOINT
        self.device = config.get("device", "auto")
        self.language = config.get("language", "auto")
        self.task = config.get("task", "transcribe")

        # The calls running now, counted on the object that owns the alias; `_drained` is set while there is none and
        # the shutdown waits on it.
        self._active_transcriptions = 0
        self._drained = asyncio.Event()
        self._drained.set()
        self._retired = False  # replaced by a reloaded provider object, or shut down
        # The object that took this one's alias over in a providers reload: a call still running here is ended there.
        self._successor: Optional["LocalWhisperProvider"] = None
        # ADR-052 L12 (S3d): `is_cpu_twin` marks a GPU alias's CPU twin (built by `_the_cpu_twin`, its
        # config naming the GPU alias in `_cpu_twin_of`); `_cpu_twin` is this GPU alias's twin, built
        # on the first call L12 routes there and handed over in a providers reload; `last_route` is
        # L12's last choice for this alias, as logged.
        self.is_cpu_twin = bool(config.get("_cpu_twin_of"))
        self._cpu_twin: Optional["LocalWhisperProvider"] = None
        self.last_route: Optional[Dict[str, Any]] = None
        ignored = [key for key in RETIRED_KEYS if key in config]
        if ignored and not self.is_cpu_twin:
            logger.debug("Whisper '%s': audio.cpp has no %s; ignored", alias, ", ".join(ignored))
        logger.info("LocalWhisperProvider '%s' initialized (device=%s)", alias, self.device)

    def is_model_loaded(self) -> bool:
        """Whether a call would find this alias's audio.cpp server up (`_audiocpp_warm`)."""
        return self._audiocpp_warm()

    # -- how long a call takes (ADR-052 L10: the producer of `expected_s`) --

    def _speed_place(self) -> str:
        """The backend this alias's figures belong to: `cpu`, or the server's `--backend` (cuda when none is passed)."""
        cpu, backend = self._audiocpp_target()
        return "cpu" if cpu else backend or "cuda"

    def expected_seconds(self, audio_s: Any, *, song: bool = False) -> Optional[float]:
        """Wall seconds a transcription of `audio_s` would take on this alias's server, its start included when it is not
        up; None when the length or the backend's speed is not known (L10: unknown, never a guess). `song`: heard in
        windows. The figures are this process's own where it has them (`_note_run`), else `_START_FIGURES`."""
        owner = self._current_owner()
        if owner is not self:
            return owner.expected_seconds(audio_s, song=song)
        place = self._speed_place()
        work = _work_seconds(place, audio_s, song)
        if work is None or self._audiocpp_warm():
            return work
        start = _MEASURED.get(place, {}).get("start_s", _START_FIGURES.get(place, {}).get("start_s"))
        return None if start is None else start + work

    def _note_run(self, audio_s: Any, song: bool, cold: bool, seconds: float) -> None:
        """One call took `seconds` on the server, the wait for the card not counted. A warm one of a length worth
        measuring replaces the speed; one that started the server (`cold`) gives the start: what it took beyond the
        work."""
        audio, wall = _a_positive(audio_s), _a_positive(seconds)
        if audio is None or wall is None:
            return
        place = self._speed_place()
        if cold:
            work = _work_seconds(place, audio, song)
            if work is not None:
                _MEASURED.setdefault(place, {})["start_s"] = max(0.0, wall - work)
            return
        if audio < _MIN_MEASURED_AUDIO_S:
            return
        kind = "song" if song else "voice"
        fixed = _START_FIGURES.get(place, {}).get(kind, (0.0, 0.0))[0]
        _MEASURED.setdefault(place, {})[kind] = audio / (wall - fixed if wall > 2 * fixed else wall)

    # -- this alias's audio.cpp server --

    def _audiocpp_target(self) -> Tuple[bool, Optional[str]]:
        """`(cpu, backend)` this alias's audio.cpp server runs on. A CPU twin or `device: cpu` is the CPU (`--backend cpu`,
        no card); `auto` is read from the host (`_audiocpp_auto_target`). A device named by the person (`cuda`, `mps`,
        `mlx`) is the GPU of DPC's pinned build, whatever its backend is called there, or the CPU where that build can use
        no card here; on a binary of the person's own `mps` and `mlx` are `metal`, and `cuda` is the server's default
        (None). No torch is imported."""
        device = str(self.device).strip().lower()
        if self.is_cpu_twin or device == "cpu":
            return True, "cpu"
        if device == "auto":
            return _audiocpp_auto_target()
        pinned, backend = _pinned_backend(True)
        if pinned:
            return backend == "cpu", backend
        return False, "metal" if device in ("mps", "mlx") else None

    def _audiocpp_wants(self) -> Dict[Tuple[str, bool], Tuple[Optional[str], Optional[Callable[[], float]]]]:
        """The slots this provider's calls may use now, `{(alias, cpu): (backend, idle seconds)}`: its own, and a GPU
        alias's CPU twin (built when L12 routes there, with the alias's settings; no idle seconds while it has no server)
        - nothing when audio.cpp is not configured at all. What a providers reload hands to the running servers."""
        if _audiocpp_source is None or _audiocpp_home is None:
            return {}
        cpu, backend = self._audiocpp_target()
        wants: Dict[Tuple[str, bool], Tuple[Optional[str], Optional[Callable[[], float]]]] = {
            (self.alias, cpu): (backend, self._idle_unload_s)}
        if not cpu:
            key = (f"{self.alias}{CPU_TWIN_SUFFIX}", True)
            twin = self._cpu_twin
            if twin is None and key in _AUDIOCPP_SLOTS:   # a twin's server is up and this object has built no twin yet
                twin = self._new_cpu_twin()
            wants[key] = ("cpu", None if twin is None else twin._idle_unload_s)
        return wants

    def _audiocpp_warm(self) -> bool:
        """Whether this alias's audio.cpp server is up now (its model is the one a call finds loaded). Not for an object a
        reload replaced or the shutdown retired, nor for a server a reload is retiring."""
        if self._retired or _audiocpp_source is None:
            return False
        slot = _AUDIOCPP_SLOTS.get((self.alias, self._audiocpp_target()[0]))
        engine = None if slot is None else slot.engine
        return (slot is not None and slot.retiring is None and engine is not None and engine.alive()
                and engine.state == "running")

    def _audiocpp_slot(self) -> "_AudioCppSlot":
        """This alias's slot (built once; a reloaded provider object of the same alias finds it again), with the idle
        seconds and the backend this alias asks for now, filled in before the server object is built so that its first
        config already carries them."""
        from ..music import audiocpp
        cpu, backend = self._audiocpp_target()
        slot = _AUDIOCPP_SLOTS.get((self.alias, cpu))
        if slot is not None and slot.retiring is not None and _runs_on(slot, backend):
            _take_back(slot)   # its alias is back while the old server still ran: that server, not a second one
        fresh = slot is None
        if fresh:
            slot = _AudioCppSlot()
        slot.idle_fn = self._idle_unload_s
        slot.backend = backend
        if not fresh:
            _apply_to_running(slot)
        if fresh:
            home = _audiocpp_home
            alias = self.alias

            def config_now() -> Any:
                base = _audiocpp_source()
                idle = slot.idle_fn()
                slug = audiocpp.transcriber_slug(alias, cpu)
                return dataclasses.replace(
                    base, port=0, idle_stop_s=_NEVER_IDLE_S if idle <= 0 else idle, backend=slot.backend,
                    log_path=home / "logs" / f"audiocpp-whisper-{slug}.log")

            slot.engine = audiocpp.AudioCppTranscriber(
                config_now(), alias=alias, dpc_home=home, cpu=cpu, config_source=config_now,
                on_change=self._audiocpp_state_listener(alias, slot))
            _AUDIOCPP_SLOTS[(self.alias, cpu)] = slot
        return slot

    async def _audiocpp_settle(self) -> None:
        """A server of this alias's key that a reload is retiring: taken back when it is the one this call wants, else
        waited for until it has stopped, so that no second server (and no second lease of the same name, or a second
        start on the same config and input files) is built beside a dying one. A server up on another backend than the
        alias asks now is retired and waited for likewise. The wait is a loop: what the slot is, and whose it is, is read
        again when it ends (a second reload may have taken the server back, or replaced this object)."""
        while True:
            cpu, backend = self._audiocpp_target()
            key = (self.alias, cpu)
            slot = _AUDIOCPP_SLOTS.get(key)
            if slot is None:
                return
            if slot.retiring is None:
                if _runs_on(slot, backend):
                    return
                _retire_slot(key, slot)
            elif _runs_on(slot, backend) and _take_back(slot):
                return
            task = slot.retiring
            if task is None:
                return
            await asyncio.wait([task])   # a cancel of this call leaves the stop going on
            self._refuse_if_retired()
            if self._current_owner() is not self:
                return   # replaced meanwhile: this object's backend is no longer the alias's (`transcribe` forwards)

    @staticmethod
    def _audiocpp_state_listener(alias: str, slot: "_AudioCppSlot") -> Callable[[Any], None]:
        """The engine's state changes as the provider's unload notice: the UI's "warm" state drops when the server stops.
        The reason is the engine's own word for the stop (`_last_exit`)."""
        seen = {"running": False}

        def on_change(status: Any) -> None:
            running = getattr(status, "state", None) == "running"
            if seen["running"] and not running:
                listener = _unloaded_listener
                if listener is not None:
                    try:
                        why = (getattr(slot.engine, "_last_exit", None) or {}).get("why")
                        listener(alias, WHISPER_CHECKPOINT, why or "stopped")
                    except Exception:
                        logger.debug("whisper unload listener failed", exc_info=True)
            seen["running"] = running

        return on_change

    async def _audiocpp_engine(self) -> Optional["_AudioCppSlot"]:
        """The slot of the audio.cpp server that hears this call, or None when a reload replaced this object while the
        call waited (`transcribe` hands it to the replacement). Raises what a call fails with when the server cannot hear
        it (`_cannot_hear`: the binary, the package, its pin and ffmpeg, asked in a thread). A slot comes back with one
        more call pending on it: the caller lowers it when its call ends, so that no reload or stop takes the server from
        a call on its way to it."""
        if _audiocpp_source is None or _audiocpp_home is None:
            raise RuntimeError("Local Whisper cannot run: audio.cpp is not configured here")
        await self._audiocpp_settle()
        if self._current_owner() is not self:
            return None
        slot = self._audiocpp_slot()
        slot.pending += 1   # before the first await after the slot is found: the check is one
        try:
            cannot = await asyncio.to_thread(_cannot_hear, slot.engine)
            if cannot is not None:
                raise cannot
        except BaseException:
            _leave(slot)
            raise
        return slot

    def _refuse_a_translation(self, task: Optional[str]) -> None:
        if _asks_a_translation(self.task if task is None else task):
            raise TranslationRefused(
                "Local Whisper does not translate: it writes speech down in the language it was spoken in. Ask for "
                "task=transcribe" + (f" (the voice provider '{self.alias}' has task: translate)" if task is None else ""))

    def _say_another_model_hears(self) -> None:
        if self.is_cpu_twin or _is_the_model_audiocpp_has(self.model_name):
            return
        if (self.alias, self.model_name) not in _SAID_ANOTHER_MODEL:
            _SAID_ANOTHER_MODEL.add((self.alias, self.model_name))
            logger.warning("Whisper '%s' names the model %s, which audio.cpp does not have: it is heard by Whisper "
                           "large-v3-turbo", self.alias, self.model_name)

    @on_the_owner_loop
    async def transcribe(self, audio_path: str, release_if_loaded_here: bool = False,
                         language: Optional[str] = None, task: Optional[str] = None, *,
                         purpose: Optional[str] = None, wait_s: Optional[float] = None,
                         expected_s: Optional[float] = None,
                         on_wait: Optional[Callable[[Dict[str, Any]], None]] = None,
                         check: Optional[Callable[[], Awaitable[None]]] = None,
                         audio_s: Optional[float] = None, cpu_route: bool = True,
                         with_detail: bool = False) -> Dict[str, Any]:
        """Transcribe `audio_path` on this alias's audio.cpp server. With `release_if_loaded_here`, a server this very
        call started is stopped as the call ends, unless another call is on it.

        `language` ("auto" = detect) and `task` apply to this call only; None keeps the alias's configured value.
        `task: translate` is refused: audio.cpp's Whisper writes speech down in the language it was spoken in. `purpose`,
        `wait_s` and `expected_s` are the door's ask for the card (`card_ask`): on a GPU the call holds the server's card
        lease (ADR-052 S3b), waiting in the lease line at most `wait_s` (None: until cancelled or `check` raises), and
        `on_wait` is told the wait estimate (L10) whenever who it waits for changes. `check` runs on every round of the
        wait and once more at the grant, before anything loads (a peer that left, L13 point 3). A refusal is a
        `CardQueueRefusal` (L3). On the CPU there is no wait.

        `with_detail` (the music player) hears a song: in windows, with the time of each word (`words`).

        `cpu_route=False` skips L12 and asks the card: `transcribe_with_route` passes it after the CPU twin failed to
        load before any audio was processed (Johnny #63-5, S3e)."""
        # A stale reference to a replaced object forwards to the object that replaced it.
        everything = dict(purpose=purpose, wait_s=wait_s, expected_s=expected_s, on_wait=on_wait, check=check,
                          audio_s=audio_s, cpu_route=cpu_route, with_detail=with_detail)
        current = self._current_owner()
        if current is not self:
            return await current.transcribe(audio_path, release_if_loaded_here, language=language, task=task, **everything)
        self._refuse_if_retired()
        self._refuse_a_translation(task)
        self._say_another_model_hears()
        slot = await self._audiocpp_engine()
        current = self._current_owner()
        if current is not self:   # replaced while it waited for a retiring server: the replacement's call
            if slot is not None:
                _leave(slot)
            return await current.transcribe(audio_path, release_if_loaded_here, language=language, task=task, **everything)
        try:
            return await self._transcribe_on_audiocpp(slot, audio_path, release_if_loaded_here, language, **everything)
        finally:
            _leave(slot)

    async def _transcribe_on_audiocpp(self, slot: "_AudioCppSlot", audio_path: str, release_if_loaded_here: bool,
                                      language: Optional[str], *, purpose: Optional[str], wait_s: Optional[float],
                                      expected_s: Optional[float], on_wait: Optional[Callable[[Dict[str, Any]], None]],
                                      check: Optional[Callable[[], Awaitable[None]]], audio_s: Optional[float],
                                      cpu_route: bool, with_detail: bool) -> Dict[str, Any]:
        """One call on this alias's audio.cpp server (`AudioCppTranscriber.transcribe`): L12 first on a GPU alias (the
        CPU twin may take it, `RoutedToCpu`), then the server's own card lease, the language the caller gave or `auto`.
        A failure to start before any audio is `TwinDidNotLoad` for a CPU twin (its caller goes to the card's line); any
        other failure of audio.cpp is this call's error, and the door goes on to the provider the person configured
        after this one."""
        from pathlib import Path
        from ..music.audiocpp import (
            AUTO_UNSUPPORTED_CODE, MusicEngineError, TranscriberDidNotStart, WHISPER_VRAM_MIB, language_code)
        engine = slot.engine
        what = purpose or "transcription"
        if not engine.cpu and cpu_route:
            routed = await self._choose_route(engine.card_lease, what, expected_s, audio_s, WHISPER_VRAM_MIB,
                                              **({"song": True} if with_detail else {}))
            if routed is not None:
                raise routed
        if self.is_cpu_twin and not engine.alive():
            # L12 may have seen the twin warm and its idle stop come since: the RAM is asked where the server starts.
            room, words = cpu_ram_check()
            if not room:
                raise TwinDidNotLoad(words)
        call_language = self.language if language is None else language
        asked = None if asks_language(call_language) else language_code(call_language)
        length = _a_positive(audio_s) or await asyncio.to_thread(audio_seconds, audio_path)
        owner = self._current_owner()
        run = object()
        was_alive = engine.alive()
        owner._active_transcriptions += 1
        owner._drained.clear()
        if engine.cpu:
            _CPU_RUNS[id(run)] = self.alias   # L12 point 3: CPU contention while it runs
        try:
            async with async_log_operation_resources("transcription", f"{self.alias}:{what}"):
                answer = await engine.transcribe(
                    Path(audio_path), language=asked, audio_s=length, purpose=what, wait_s=wait_s, expected_s=expected_s,
                    on_wait=on_wait, check=check, song=with_detail,
                    on_heard=lambda cold, seconds: self._note_run(length, with_detail, cold, seconds))
            answer.setdefault("model", WHISPER_CHECKPOINT)
            return answer
        except TranscriberDidNotStart as exc:
            if self.is_cpu_twin:
                raise TwinDidNotLoad(exc.message) from exc
            raise RuntimeError(f"Local Whisper transcription failed: {exc.message}") from exc
        except MusicEngineError as exc:
            logger.warning("Whisper '%s': audio.cpp failed at a call (%s): %s", self.alias, exc.code, exc.message)
            if exc.code not in (AUTO_UNSUPPORTED_CODE, "decode_failed"):
                # A server that answered an error or nothing starts afresh for the next call. A language it cannot detect
                # and a file ffmpeg cannot read are no fault of the server's: it stays.
                await self._stop_a_failed_server(slot)
            raise RuntimeError(f"Local Whisper transcription failed: {exc.message}") from exc
        finally:
            _CPU_RUNS.pop(id(run), None)
            owner = self._current_owner()
            if owner._active_transcriptions > 0:
                owner._active_transcriptions -= 1
            if owner._active_transcriptions == 0:
                owner._drained.set()
            if release_if_loaded_here and not was_alive and engine.alive() and slot.pending <= 1:
                # only when no other call is on the server: it is theirs to release, and a stop that is not idle-like
                # would let go of the card under a call at the gate
                try:
                    await engine.stop("swap", only_if_idle=True)
                except Exception:
                    logger.warning("Whisper '%s': releasing audio.cpp after the run failed", self.alias, exc_info=True)

    async def _stop_a_failed_server(self, slot: "_AudioCppSlot") -> None:
        """Stop the server this call failed on, unless another call is on it (the one still pending or in the lease): the
        last call out stops it."""
        engine = slot.engine
        try:
            if slot.pending > 1:   # this call is one of them
                logger.info("Whisper '%s': the failed audio.cpp server is left to the call still on it", self.alias)
                return
            if engine.alive():
                await engine.stop("swap", only_if_idle=True)
            if engine.alive() and slot.pending <= 1 and not engine.busy:
                await engine.shutdown()
        except Exception:
            logger.warning("Whisper '%s': stopping the audio.cpp server that failed did not finish", self.alias,
                           exc_info=True)

    async def _stop_audiocpp(self, why: str, *, force: bool = False) -> None:
        """An unload asked for, or the shutdown: this alias's audio.cpp servers are stopped. An unload of one that is
        hearing a file is done when its last call ends (`_leave`); the shutdown (`force`) stops it anyway, the process is ending and a child left
        running outlives it."""
        for (alias, _cpu), slot in list(_AUDIOCPP_SLOTS.items()):
            engine = slot.engine
            if alias != self.alias or engine is None:
                continue
            if (engine.busy or slot.pending) and not force:   # a server still starting for its call counts too
                slot.stop_asked = why
                logger.info("Whisper '%s': audio.cpp is hearing a file; it stops (%s) when its last call ends",
                            self.alias, why)
                continue
            if not engine.alive():
                continue
            try:
                if force:
                    await _stop_for_good(engine)
                else:
                    await engine.stop("swap")
            except Exception:
                logger.warning("Whisper '%s': stopping audio.cpp (%s) failed", self.alias, why, exc_info=True)

    # -- the CPU twin and L12 (ADR-052 S3d) --

    def _the_cpu_twin(self) -> "LocalWhisperProvider":
        """This GPU alias's CPU twin, built once (ADR-052 3.1, "The CPU route"): a `local_whisper`
        provider `<alias>@cpu`, the same settings on `device: cpu`, its own server and idle stop
        (`cpu_idle_unload_s`, else `TWIN_IDLE_UNLOAD_S`), no lease. Not in the providers manager's list, so nothing
        reads it as a configured alias."""
        if self._cpu_twin is None:
            self._cpu_twin = self._new_cpu_twin()
        return self._cpu_twin

    def _new_cpu_twin(self) -> "LocalWhisperProvider":
        config = {key: value for key, value in self.config.items()
                  if key not in ("idle_unload_s", "let_peers_use_cpu_twin", "cpu_idle_unload_s")}
        config.update(alias=f"{self.alias}{CPU_TWIN_SUFFIX}", device="cpu", _cpu_twin_of=self.alias,
                      idle_unload_s=self.config.get("cpu_idle_unload_s", TWIN_IDLE_UNLOAD_S))
        return LocalWhisperProvider(config["alias"], config)

    def _hand_the_twin_to(self, new: Optional["LocalWhisperProvider"]) -> None:
        """A providers reload: the calls of the old twin are `new`'s twin's from now on. With no `new` (retired), or one
        on the CPU itself (it has no twin), the old twin is retired; its server is the reload's to retire
        (`retire_audiocpp_slots`)."""
        old, self._cpu_twin = self._cpu_twin, None
        if old is None:
            return
        if new is not None and not new._audiocpp_target()[0]:
            old.hand_over_to(new._the_cpu_twin())
            return
        old.retire()

    def _lets_peers_use_the_twin(self) -> bool:
        """The owner's optional `let_peers_use_cpu_twin` on the GPU alias (Mike #71, 6C: off by
        default; S5 puts it beside the device selector)."""
        value = self.config.get("let_peers_use_cpu_twin", False)
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes")
        return value is True or (type(value) is int and value == 1)  # JSON's 1, as the string "1"

    def _note_route(self, decision: Dict[str, Any]) -> None:
        """L12's choice, observable: kept as `last_route` and logged at INFO (DEBUG on a free card)."""
        self.last_route = decision
        where = {"cpu": "CPU twin", "gpu": "GPU"}.get(decision["route"], "line for the card")
        logger.log(logging.DEBUG if decision.get("free") else logging.INFO,
                   "Whisper '%s': L12 sends %s to the %s: %s", self.alias, decision["what"], where,
                   decision["why"])

    async def _choose_route(self, lease: Any, what: str, expected_s: Optional[float],
                            audio_s: Optional[float], vram_mib: Optional[int] = None,
                            song: bool = False) -> Optional[RoutedToCpu]:
        """ADR-052 L12 at the seam before the lease is asked (item 1a): `RoutedToCpu` for the CPU
        twin, None for the card (the GPU at once, or the line). Raises `LeaseWouldWaitOnItself` for an
        agent's tool inside its own turn on a local alias the twin cannot take (section 3.5). Nothing
        here waits, takes a place or asks a holder. The checks run in L12's order."""
        from ..managers.card_lease import PEER_TRIP_S, LeaseWouldWaitOnItself, route_view
        from ..managers.llama_server_supervisor import peer_being_served

        view = await route_view(lease, expected_s=expected_s, vram_mib=vram_mib)
        length = _a_positive(audio_s)
        fit = view.get("fit")
        decision: Dict[str, Any] = {"what": what, "free": view["free"], "audio_s": length,
                                    "behind": view["behind"], "vram_mib": vram_mib,
                                    "l11": None if fit is None else fit["outcome"]}

        def to(route: str, why: str) -> None:
            if fit is not None and fit["outcome"] != "fits":
                why = f"{why} (L11 {fit['outcome']}: {fit['why']})"
            decision.update(route=route, why=why)
            self._note_route(decision)

        if view["free"]:  # L12 point 1
            to("gpu", "the card is free")
            return None
        if fit is not None and fit["outcome"] == "fits":  # L12 point 1, L11's one shared cell (S3e)
            to("gpu", f"L11 fits it beside {', '.join(view['behind'])}: {fit['why']}")
            return None
        settings = cpu_route_settings()
        cap = settings["cpu_max_audio_s"]
        # 0 turns the CPU route off (Mike, 2026-11-24, Q3): every call L12 is asked about goes to the
        # line, and inside an agent's own turn it is refused at once (3.5).
        off = next((key for key in _CPU_ROUTE_SWITCHES if settings[key] == 0), None)
        if view["self_wait"] is not None:  # section 3.5: the cap and the RAM check, no comparison
            alias, engine = view["self_wait"]

            def refused(reason: str) -> Exception:
                refusal = LeaseWouldWaitOnItself(
                    f"Not transcribed: the CPU could not take it ({reason}), and this turn holds the "
                    f"card (the local model '{alias}'), so nothing was queued.", alias, engine)
                logger.info("card: %s refused: %s", what, refusal)
                return refusal

            if off is not None:
                to("line", f"CPU route off: {off} is 0; inside its own turn on '{alias}': refused")
                refusal = LeaseWouldWaitOnItself(
                    f"Not transcribed: this turn runs on the local model '{alias}', which holds the "
                    f"card, and the CPU route is off ([local_transcription] {off} is 0), so nothing "
                    "was queued.", alias, engine)
                logger.info("card: %s refused: %s", what, refusal)
                raise refusal
            if length is None or length > cap:
                too_long = (f"A file over {cap:g} s needs the card" if length is not None else
                            f"The length of this file cannot be read, and a file over {cap:g} s needs the card")
                to("line", f"inside its own turn on '{alias}', {length or 'unknown'} s of audio: refused")
                refusal = LeaseWouldWaitOnItself(
                    f"Not transcribed: this turn runs on the local model '{alias}', which holds the "
                    f"card. {too_long}, so nothing was queued.", alias, engine)
                logger.info("card: %s refused: %s", what, refusal)
                raise refusal
            twin = self._the_cpu_twin()
            if not twin.is_model_loaded():
                room, words = cpu_ram_check()
                if not room:
                    to("line", f"inside its own turn on '{alias}', the twin is cold and {words}: refused")
                    raise refused(words)
            to("cpu", f"inside its own turn on '{alias}', {length:g} s of audio within {cap:g} s")
            return RoutedToCpu(twin, decision, if_it_fails=refused)
        if off is not None:
            to("line", f"CPU route off: {off} is 0")
            return None
        peer = peer_being_served() is not None
        if peer and not self._lets_peers_use_the_twin():
            to("line", "a peer's call takes no CPU route (Mike #71)")
            return None
        if length is None:  # L12 point 2
            to("line", "the length is unknown, so the CPU's time is too")
            return None
        if length > cap:
            to("line", f"{length:g} s of audio is over cpu_max_audio_s {cap:g} s")
            return None
        # Point 3 (Mike, 2026-11-24, Q2): whatever small work computes on the CPU now, each named:
        # a resident child (Strata or llama-server, a claim on the card) that is busy by its own test,
        # the embedding model and GLiNER while they compute on the CPU (`route_view`'s
        # `cpu_contention`, from `card_lease._cpu_contention`), and a local Whisper transcription
        # already running on the CPU (added here). A llama-server kept off the card (`--device none`)
        # is not counted: `_cpu_contention` has no branch for an engine off the card.
        contention = list(view["cpu_contention"])
        contention += [f"a CPU transcription on '{alias}'" for alias in cpu_transcriptions_running()]
        decision["contention"] = contention
        factor = settings["cpu_contention_factor"] if contention else 1.0
        twin = self._the_cpu_twin()
        cpu_s = twin.expected_seconds(length, song=song)
        if cpu_s is None:
            to("line", "the twin's time is unknown")
            return None
        cpu_s *= factor
        # Point 4: the GPU's finish is the wait plus its own work; any unknown part is long.
        gpu_work = _a_positive(expected_s) or self.expected_seconds(length, song=song)
        wait_s = view["wait_s"]
        gpu_s = None if wait_s is None or gpu_work is None else wait_s + gpu_work
        cold = not twin.is_model_loaded()
        decision.update(cpu_s=cpu_s, gpu_s=gpu_s, factor=factor, cold=cold, gpu_compared=gpu_s is not None)
        # Behind an engine that stays (item 1a) nothing of the GPU is estimated: the line must not
        # read as a comparison, nor a factor of 1 as a penalty.
        if view["engine_stays"]:
            gpu_words = "not compared: its wait is not estimated behind a local engine on the card (item 1a)"
        else:
            gpu_words = "long (unknown)" if gpu_s is None else f"≈{gpu_s:.0f} s"
        if not contention:
            busy = ""
        elif factor == 1.0:
            busy = f", {' and '.join(contention)}, cpu_contention_factor 1, no penalty"
        else:
            busy = f", x{factor:g} for {' and '.join(contention)}"
        compared = f"CPU ≈{cpu_s:.0f} s ({'cold' if cold else 'warm'}{busy}) against the GPU {gpu_words}"
        if gpu_s is not None and cpu_s >= gpu_s:
            to("line", f"{compared}: the GPU is sooner")
            return None
        if cpu_s > settings["cpu_max_s"]:
            to("line", f"{compared}: over cpu_max_s {settings['cpu_max_s']:g} s")
            return None
        if peer and cpu_s > PEER_TRIP_S:
            to("line", f"{compared}: over the guest's {PEER_TRIP_S:g} s (L13)")
            return None
        if cold:
            room, words = cpu_ram_check()
            if not room:
                to("line", f"{compared}, but the twin is cold and {words}")
                return None
        to("cpu", compared)
        return RoutedToCpu(twin, decision)

    # -- preload, unload, shutdown --

    async def ensure_model_loaded(self) -> None:
        """The preload: whether a call can be heard here, asked ahead of the first one. Nothing is started (the server
        comes up in a few seconds on the first call) and the card is not asked for; what is missing is raised as a call
        would raise it (`_cannot_hear`), so the person hears of a download before the first voice message."""
        owner = self._current_owner()
        if owner is not self:
            return await owner.ensure_model_loaded()
        self._refuse_if_retired()
        self._refuse_a_translation(None)
        slot = await self._audiocpp_engine()
        if slot is not None:
            _leave(slot)
        elif self._current_owner() is not self:   # replaced while it waited for a retiring server
            await self._current_owner().ensure_model_loaded()

    def has_calls(self) -> bool:
        """Whether a call of this alias runs, or is on its way to the server (checking the package, starting it, queued
        for the card)."""
        return self._active_transcriptions > 0 or any(
            slot.pending for (alias, _cpu), slot in _AUDIOCPP_SLOTS.items() if alias == self.alias)

    async def unload_model_async(self, reason: str = "requested") -> None:
        """Stop this alias's server, never under a call: one that hears a file stops when its last call ends."""
        owner = self._current_owner()
        if owner is not self:
            return await owner.unload_model_async(reason)
        await self._stop_audiocpp(reason)

    async def shutdown_unload(self, timeout: float = SHUTDOWN_DRAIN_S) -> None:
        """Shutdown path: running transcriptions get 80% of `timeout` to finish, then this alias's server and its CPU
        twin's are stopped, so the card and the memory are free before the process exits."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        twin, self._cpu_twin = self._cpu_twin, None
        drain_s = timeout * _SHUTDOWN_DRAIN_FRACTION
        try:
            await asyncio.wait_for(self._drained.wait(), drain_s)
        except asyncio.TimeoutError:
            logger.warning("Whisper '%s': %d transcription(s) still running after %g s at shutdown; "
                           "stopping their server anyway", self.alias, self._active_transcriptions, drain_s)
        self.retire()
        await self._stop_audiocpp("shutdown", force=True)
        if twin is not None:
            await twin.shutdown_unload(timeout=max(0.5, deadline - loop.time()))

    def _idle_unload_s(self) -> float:
        """Seconds of idleness before the server is stopped; 0 = never. The alias's own `idle_unload_s` wins over
        `[local_transcription] idle_unload_s`; 0.0 outside the service."""
        raw = self.config.get("idle_unload_s")
        if raw is not None:
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                logger.warning("Whisper '%s': idle_unload_s %r is not a number; using the setting",
                               self.alias, raw)
        if _idle_unload_source is None:
            return 0.0
        try:
            return max(0.0, float(_idle_unload_source()))
        except Exception:
            logger.warning("Whisper '%s': [local_transcription] idle_unload_s is unreadable; using %g s",
                           self.alias, DEFAULT_IDLE_UNLOAD_S)
            return DEFAULT_IDLE_UNLOAD_S

    # -- providers reload --

    def _current_owner(self) -> "LocalWhisperProvider":
        owner = self
        while owner._successor is not None:
            owner = owner._successor
        return owner

    def _refuse_if_retired(self) -> None:
        """A retired object with no successor (its alias was removed, or the app is
        shutting down) must never transcribe: nothing would track its server."""
        if self._retired and self._successor is None:
            raise RuntimeError(f"Whisper provider '{self.alias}' was removed or shut down")

    def hand_over_to(self, new: "LocalWhisperProvider") -> None:
        """Providers reload: `new` replaces this object. The calls still running here count on `new` from now on, and
        later calls on this object are forwarded to it; the server itself stands in the slots, by its alias."""
        if new is self:
            return
        new._active_transcriptions += self._active_transcriptions
        self._active_transcriptions = 0
        if new._active_transcriptions > 0:
            new._drained.clear()
        self._hand_the_twin_to(new)
        self._successor = new
        self.retire()

    def retire(self) -> None:
        """This object is replaced or shut down. A CPU twin still here (no hand-over took it) is retired with it."""
        self._retired = True
        self._hand_the_twin_to(None)

    async def shutdown(self) -> None:
        self.retire()

    async def generate_response(self, prompt: str, **kwargs) -> str:
        raise NotImplementedError("LocalWhisperProvider does not support text generation")

    def supports_vision(self) -> bool:
        return False
