"""What the music service can do now: the `mp.capabilities/1` report (SPEC §7).

The player renders only what this report says, and `propose_job` answers `unsupported`
for whatever it does not mark `supported` (SPEC §5, §7). So the report must not claim an
engine that does not exist: the engine part comes from a pluggable probe, and the default
probe answers "engine adapter not built".

**The engine probe.** A callable returning `EngineStatus`. The acestep.cpp adapter (the
next step, backlog card DPC-DOES-NOT-START-OR-WATCH-THE-ACESTEP-CPP-SERVER-...) supplies
its own. DPC supervises that engine itself (Mike, 2026-11-20/21; SPEC decision 31 is
being rewritten), so an engine that is installed but stopped is still `available`: DPC
starts it when a job runs. The states:

- `not_built`: no adapter in DPC (today);
- `not_installed`: the adapter exists, but the binary or the weights are missing;
- `stopped`: installed, not running; DPC can start it;
- `starting`, `running`: DPC started it;
- `error`: the probe or the engine failed; `reason` says how.

`available` is true only for `stopped`, `starting` and `running`. Whether the GPU card is
free is not part of availability: a job on an available engine is queued and waits for
the card (SPEC decision 32).

**Song engines** (SPEC §12 decision 40, Mike #198): yue2.cpp, the default, and acestep.cpp; and
for a new song from text also ACE Music V1 Flash on the audio.cpp server (`acemusic`, ADR-058 decision
4), which has no supervisor of its own: its status is audio.cpp's, `not_installed` while the server or
the ACE Music package is missing (`AudioCppServer.ace_music_problem`, the runner's own check).
The report keeps `engine` (the default engine's status, for an older reader) and adds
`engines` (each by its job-param word, `yue2`, `acestep` and `acemusic`, with what its form needs:
backbones, adapters found, limits) and `default_engine`. `generate_from_text` is
`supported` when at least one engine is available; a proposal is checked against the
engine it names (`unsupported_reason(type, params)`), and its YuE2 backbone and adapters
against the files present (`check_params`). A single probe (`MusicCapabilities(probe)`)
answers for every engine: a stand-in for tests and start-up, never what the service builds.

**Engine choice** (Mike, 2026-11-24, group #75/#76: option (c), built general). Before a
proposal is checked, `choose_engine` lets a rule pick the engine and adapters from what the
job is, and the store records why on the job (`engine_choice`, `job_schemas`). One rule
today, `instrumental`: an Instrumental job (lyrics null) on YuE2 gets the instrumental adapter
(`Yue2Server.purpose_adapters`) with acestep.cpp as its fallback, or goes to acestep.cpp when
that adapter is not offered. The report's `engine_choice_rules` says what each rule would
choose now, so the form shows it before the job is sent.

**Statuses** are SPEC §7's `supported | planned | unsupported`. `planned` means on the
roadmap and not built in DPC; `propose_job` answers `unsupported` for it, as SPEC §7 says a
real backend does. `features.lyrics_*` and `features.transcribe` describe what the DPC
lyrics chain already does (`music/lyrics.py`), outside the job store.
"""

from __future__ import annotations

import copy
import logging
import re
import shutil
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from ..firewall import MUSIC_STEPS
from . import job_schemas as js
from . import provenance as mp_provenance
from . import region_edit as re_
from . import web_sources
from .qa import THRESHOLDS as QA_THRESHOLDS

logger = logging.getLogger(__name__)

BACKEND_ID = "music-jobs"
ENGINE_ID = "acestep.cpp"
ENGINE_NAME = "acestep.cpp (ACE-Step 1.5, GGML)"
YUE2_ENGINE_ID = "yue2.cpp"
YUE2_ENGINE_NAME = "yue2.cpp (YuE2 3B, GGML)"
# audio.cpp's engine word (`music/audiocpp.py` KEY, ADR-058): the card lease `music:audiocpp`.
AUDIOCPP_KEY = "audiocpp"

ENGINE_STATES = ("not_built", "not_installed", "stopped", "starting", "running", "error")
AVAILABLE_ENGINE_STATES = frozenset({"stopped", "starting", "running"})

ENGINE_LICENCE_SUMMARIES: Dict[str, str] = {
    js.ENGINE_ACESTEP: "MIT (commercial OK)",
    js.ENGINE_YUE2: "CC BY-NC 4.0 (non-commercial)",
    js.ENGINE_ACEMUSIC: "ACE Music v1 Flash Community License (commercial use conditional, credit required)",
}
ACE_MUSIC_ENGINE_NAME = "ACE Music V1 Flash (audio.cpp)"
ACE_STEP_ENGINE_NAME = "ACE-Step 1.5 Turbo (audio.cpp)"
YUE2_AUDIOCPP_NAME = "YuE2 (audio.cpp)"


def yue2_audiocpp_model_entry(backbone: str, precision: str, file: Optional[str] = None) -> Dict[str, Any]:
    """A YuE2 package's weights on audio.cpp as a record's `models` entry: its name, the file, its source (the
    package in its GGUF repository at the pinned revision), its licence and where that licence is read."""
    from . import audiocpp as ac   # audiocpp imports this module
    return {"name": ac.YUE2_NAMES[backbone], "file": file or ac.YUE2_PRECISIONS[backbone][precision].package.name,
            "source_url": ac.package_source_url(ac.YUE2_FAMILY, precision, backbone),
            "licence_url": ac.package_licence_url(ac.YUE2_FAMILY, backbone),
            "licence": ac.package_licence(ac.YUE2_FAMILY, backbone)}


def ace_music_model_entry(file: Optional[str] = None, precision: Optional[str] = None) -> Dict[str, Any]:
    """ACE Music's weights as a record's `models` entry: its name, source (the package at `precision`, default the
    default one, in its GGUF repository at the pinned revision), licence and the credit the licence asks for
    (`music/audiocpp.py`)."""
    from . import audiocpp as ac   # audiocpp imports this module
    chosen = precision or ac.ACE_MUSIC_DEFAULT_PRECISION
    return {"name": ac.ACE_MUSIC_NAME, "file": file or ac.ACE_MUSIC_PRECISIONS[chosen].package.name,
            "source_url": ac.package_source_url(ac.ACE_MUSIC_FAMILY, chosen),
            "licence_url": ac.package_licence_url(ac.ACE_MUSIC_FAMILY), "licence": ac.ACE_MUSIC_LICENCE,
            "attribution": dict(ac.ACE_MUSIC_ATTRIBUTION)}


def ace_step_model_entry(file: Optional[str] = None, precision: Optional[str] = None) -> Dict[str, Any]:
    """ACE-Step 1.5 Turbo's weights on audio.cpp as a record's `models` entry: its name, the file, its source (the package
    at `precision`, default the default one, in audio.cpp's GGUF repository at the pinned revision) and its licence (MIT,
    which asks for no credit)."""
    from . import audiocpp as ac   # audiocpp imports this module
    chosen = precision or ac.ACE_STEP_DEFAULT_PRECISION
    return {"name": ac.ACE_STEP_NAME, "file": file or ac.ACE_STEP_PRECISIONS[chosen].package.name,
            "source_url": ac.package_source_url(ac.ACE_STEP_FAMILY, chosen),
            "licence_url": ac.package_licence_url(ac.ACE_STEP_FAMILY), "licence": ac.ACE_STEP_LICENCE}


# Vocal separation with `[music] vocal_separator_device = cpu` (Mike's call, 2026-12-17): never on audio.cpp,
# which runs on the card; on the Python venv when it is installed, else refused with this reason.
SEPARATION_ON_CPU = "[music] vocal_separator_device is cpu, and audio.cpp runs on the card"
SEPARATION_ON_CPU_WITHOUT_VENV = (f"{SEPARATION_ON_CPU}; set it to auto, or install the Python vocal separator "
                                  "(tools/music/install_vocal_separator.py)")


def separation_wants_cpu(vocal_separator: Any) -> bool:
    """Whether `[music] vocal_separator_device` is `cpu` (the venv adapter's `uses_gpu` reads it)."""
    uses_gpu = getattr(vocal_separator, "uses_gpu", None)
    if not callable(uses_gpu):
        return False
    try:
        return not uses_gpu()
    except Exception:
        logger.warning("music: reading [music] vocal_separator_device failed", exc_info=True)
        return False


def audiocpp_separation_problem(audiocpp: Any, vocal_separator: Any) -> Optional[str]:
    """Why `separate_vocals` does not run on audio.cpp, without paths, or None when it does: the engine's own
    answer (`AudioCppServer.vocal_separation_problem`), else the device setting (`SEPARATION_ON_CPU`, named
    only where audio.cpp could run it). The runner and the capability report both ask this, so they name the
    same engine. Blocking (a few `stat`s)."""
    ask = getattr(audiocpp, "vocal_separation_problem", None)
    if audiocpp is None or not callable(ask):
        return "audio.cpp is not set up in this DPC"
    problem = ask()
    if problem is None and separation_wants_cpu(vocal_separator):
        return SEPARATION_ON_CPU
    return problem


def _engine_licence_info(key: str) -> Dict[str, Any]:
    """Return `{licence_key, non_commercial, licence_summary}` for engine key `key`, and for `acemusic` the
    `attribution` its licence asks the player to show (`{text, url}`)."""
    engine_id = js.ENGINE_IDS.get(key, key)
    backbone = js.YUE2_BACKBONE_DEFAULT if key == js.ENGINE_YUE2 else None
    models = {"model": ace_music_model_entry()} if key == js.ENGINE_ACEMUSIC else None
    rec = mp_provenance.licence_record(engine_id, backbone=backbone, models=models)
    return {
        "licence_key": rec["key"],
        "non_commercial": rec["non_commercial"],
        "licence_summary": ENGINE_LICENCE_SUMMARIES.get(key, rec["key"]),
        **({"attribution": dict(models["model"]["attribution"])} if models else {}),
    }

SUPPORTED, PLANNED, UNSUPPORTED = "supported", "planned", "unsupported"

# The job types that are not built in DPC, with why (SPEC §7, §7.1; ADR-051 Implementation
# Status). `generate_from_text` and the song types (`job_schemas.SONG_TYPES`) are missing on purpose:
# their status follows the engines (`song_type_status`).
_NOT_BUILT_JOB_TYPES: Dict[str, Dict[str, str]] = {
    "transcribe": {"status": PLANNED, "reason": "transcribe runs as the lyrics command, not as a job yet"},
    "qc": {"status": PLANNED, "reason": "QC is folded into the take (mp.qc/1, qc.py, judge_music_take); no qc child job"},
    "generate_from_melody": {"status": PLANNED, "reason": "musician mode is not built in DPC"},
    "voice_clone": {"status": UNSUPPORTED, "reason": "no voice clone engine is chosen (research card, flow 26)"},
}

# The edit actions whose status does not follow an engine (`action_statuses` adds the three built ones).
_FIXED_EDIT_ACTIONS: Dict[str, Dict[str, str]] = {
    "note": {"status": SUPPORTED, "reason": "timecoded comments, mp.comment/1 (music/comments.py); a note makes no job"},
    "extend_ending": {"status": PLANNED, "reason": "continuation is not built in DPC (whether acestep.cpp continues a "
                                                   "track is not verified)"},
}
_REPAINT_WORDS = ("acestep.cpp repaint (POST /synth, task_type repaint) of the region, spliced back into the track "
                  "with a crossfade, length kept; built, to be checked live on a real track (decision 28)")
_REPAINT_WORDS_AUDIOCPP = ("ACE-Step 1.5 Turbo on audio.cpp, route repaint (POST /v1/tasks/run) of the region, spliced back "
                           "into the track with a crossfade, length kept; built, to be checked live on a real track "
                           "(decision 28)")
_REMOVE_WORDS = "the region faded to silence in DPC, length kept (decision 23); no model, no card"

# The song job types (music/similar.py): what each engine does for them, in the words the report gives.
ENGINE_WORDS = {"acestep": "acestep.cpp", "yue2": "yue2.cpp"}
SONG_WORDS = {
    ("generate_similar", "yue2"): "yue2.cpp (the default same-style engine): the describer writes the source's style "
                                  "tags when asked, /tokenize reads the source's codes, then /synth opens on a "
                                  "section of them (the first 30 s by default) and writes on in the style; the "
                                  "section is cut off each take",
    ("generate_from_lyrics", "yue2"): "yue2.cpp text-to-song with the track's lyrics (one /synth per variant)",
    ("cover", "acestep"): "acestep.cpp task cover: the source's audio and the target caption in one /synth, no LM; "
                          "the take is as long as the source",
    ("cover", "yue2"): "yue2.cpp (the default cover engine): SheetSage2 /transcribe makes the source's ABC score "
                       "(levelled first when too loud), then /synth sings it with the lyrics matched to its sections, "
                       "in the target style agreed with the score's tempo and key, as long as the source (Ruach "
                       "Studio's cover chain); on audio.cpp instead when its SheetSage2 and YuE2 packages are "
                       "here (the same steps)",
}
# Where a same-style song runs when audio.cpp can (the report's words; `SONG_WORDS` has yue2.cpp's): the section is cut
# into its own WAV, the audio tokenizer turns it into codes, and YuE2 opens on them.
SAME_STYLE_AUDIOCPP_WORDS = ("audio.cpp (the default same-style engine, YuE2 on audio.cpp): the describer writes the "
                             "source's style tags when asked, the audio tokenizer turns a section of the source (cut "
                             "into its own WAV; the first 30 s by default) into codes, then YuE2 opens on them and "
                             "writes on in the style; the section is cut off each take")

# What the same job says when the rule sends it to audio.cpp (`acestep_status_for`).
SONG_WORDS_AUDIOCPP = {
    ("cover", "acestep"): "ACE-Step 1.5 Turbo on audio.cpp, route cover (the FSQ cover tokenizer, no planner): the source's "
                          "audio and the target caption in one run per variant, seed + variant index; the take is as long "
                          "as the source",
}
# What a yue2 cover's refusal offers instead (Mike 2026-11-26: acestep.cpp cover is the fallback).
_PATH_LIKE = re.compile(r"[A-Za-z]:[\\/]|(?:^|[\s(])/[\w.~-]+/")


def _without_path(reason: str, said: str = "its SheetSage2 transcriber is missing") -> str:
    """An engine's own refusal as the capability report may carry it: one that names a folder on this machine says
    `said` instead (the report reaches peers)."""
    return said if _PATH_LIKE.search(reason) else reason


COVER_FALLBACK_WORDS = "a cover on acestep.cpp runs without it and needs no lyrics (engine acestep)"
SAME_STYLE_UNVERIFIED_WORDS = ("; whether the source's sound carries into the continuation is not verified (its codes "
                               "re-rendered come out in the model's own voice)")

# SPEC §7 / §8: the canonical stage-1 list of mp.qa/1, and the advisory ones (decision 29).
QA_FIELDS = ("integrated_lufs", "true_peak_dbtp", "loudness_delta_lu", "seam_start_jump_db", "seam_end_jump_db",
             "seam_click_score", "clipped_samples", "lyrics_wer")
QA_ADVISORY = ("seam_start_jump_db", "seam_end_jump_db", "seam_click_score", "lyrics_wer")

MEASURED = "measured"
# What produces each field today. `measured` means a producer exists in DPC (loudness.py:
# integrated LUFS, LRA and true peak through ffmpeg ebur128; qa.py: clipped samples through
# ffmpeg astats, in one stage-1 pass on every take the runner makes); `planned` means nothing
# produces it yet, so a UI must not present it as a measurement.
QA_FIELD_STATUS: Dict[str, Dict[str, str]] = {
    "integrated_lufs": {"status": MEASURED, "reason": "loudness.py, ffmpeg ebur128; copied into qa by qa.py"},
    "true_peak_dbtp": {"status": MEASURED, "reason": "loudness.py, ffmpeg ebur128; copied into qa by qa.py"},
    "loudness_delta_lu": {"status": PLANNED, "reason": "nothing produces it yet"},
    "seam_start_jump_db": {"status": MEASURED, "reason": "region_edit.py on region-edit takes (RMS 20 ms before vs after "
                           "the crossfade); null on a new take and a removed region; advisory, never a gate"},
    "seam_end_jump_db": {"status": MEASURED, "reason": "region_edit.py on region-edit takes; null on a new take and a "
                         "removed region; advisory, never a gate"},
    "seam_click_score": {"status": MEASURED, "reason": "region_edit.py on region-edit takes (largest step near the seam "
                         "over the local median step); null on a new take and a removed region; advisory, never a gate"},
    "clipped_samples": {"status": MEASURED, "reason": "qa.py, ffmpeg astats: samples at the peak when the peak is "
                        "0.999 of full scale or more (a lower bound)"},
    "lyrics_wer": {"status": MEASURED, "reason": "qc.py, in mp.qc/1 only (deterministic.lyrics_wer and lyrics_wer), from a stored unedited transcription of the take against the job's lyrics; advisory, never a gate or a rank; take.qa keeps null"},
}

_FEATURES: Dict[str, Dict[str, str]] = {
    "auto_caption": {"status": PLANNED, "reason": "not built in DPC"},
    "transcribe": {"status": SUPPORTED, "reason": "DPC local Whisper through transcribe_music_lyrics; segment timestamps"},
    "lyrics_tags": {"status": SUPPORTED, "reason": "sidecar .lrc and file tags through ffprobe; ID3 SYLT is not read"},
    "lyrics_lrclib": {"status": SUPPORTED, "reason": "lrclib.net from core, on the person's explicit lookup"},
    "word_timings": {"status": SUPPORTED, "reason": "forced line alignment from Whisper word timestamps "
                                                   "(music/lyrics_align.py, align_music_lyrics)"},
    "qc": {"status": SUPPORTED, "reason": "mp.qc/1 on every take with stage 1 (qc.py, take.qc); the stage-2 audio judge runs only on judge_music_take when [music] qc_judge_alias names an audio llama-server alias; ranking by scores.overall is off by default ([music] qc_ranking, decision 26)"},
}


@dataclass(frozen=True)
class EngineStatus:
    """One answer of an engine probe. `available` must agree with `state`."""

    state: str
    reason: str
    engine_id: str = ENGINE_ID
    name: str = ENGINE_NAME
    supervised: bool = False      # true when DPC starts and stops the engine
    version: Optional[str] = None
    models: Mapping[str, str] = field(default_factory=dict)
    key: Optional[str] = None     # the job-param word: "yue2", "acestep"
    # A start by hand waiting for the card (ADR-052 section 3.2): `{text, behind, wait_s, known,
    # upper_bound}`; None when nothing waits. `as_dict` always carries the key, so the UI's merge of
    # a later event clears a finished wait.
    card_wait: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        if self.state not in ENGINE_STATES:
            raise ValueError(f"engine state must be one of {ENGINE_STATES}, got {self.state!r}")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("an engine status needs a reason")

    @property
    def available(self) -> bool:
        return self.state in AVAILABLE_ENGINE_STATES

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.engine_id, "key": self.key, "name": self.name, "state": self.state,
            "available": self.available, "reason": self.reason, "supervised": self.supervised,
            "version": self.version, "models": dict(self.models),
            "card_wait": dict(self.card_wait) if self.card_wait else None,
        }


EngineProbe = Callable[[], EngineStatus]

# -- the report a peer gets (ADR-054 D1, D3) ------------------------------------------------
# Per step: shared, not_shared or unavailable, plus the engine status word of a shared step and
# nothing else. A step the owner does not share reads the same whether its model exists or not.
SHARED, NOT_SHARED, UNAVAILABLE = "shared", "not_shared", "unavailable"
PEER_STEP_STATUSES = (SHARED, NOT_SHARED, UNAVAILABLE)
STEP_ENGINES: Dict[str, str] = {
    "acestep.generate": js.ENGINE_ACESTEP, "acestep.cover": js.ENGINE_ACESTEP, "acestep.repaint": js.ENGINE_ACESTEP,
    "yue2.synth": js.ENGINE_YUE2, "yue2.transcribe": js.ENGINE_YUE2, "yue2.tokenize": js.ENGINE_YUE2,
}
# The step a node's engine generates with, for "engine on node X" in Create.
GENERATE_STEPS: Dict[str, str] = {js.ENGINE_YUE2: "yue2.synth", js.ENGINE_ACESTEP: "acestep.generate"}
REMOTE_NODE = "remote_node"
# This node's own engines, the first entry of `compute_sources` (ADR-054 Scope, the name's condition).
LOCAL = "local"
_ADAPTER_NAME_MAX = 128
_NOTE_MAX = 300


def adapter_not_built_probe() -> EngineStatus:
    """The probe until the acestep.cpp adapter exists."""
    return EngineStatus(state="not_built", reason="engine adapter not built")


class MusicCapabilities:
    """The capability report, with the engine part read from the probes on every call
    (SPEC §7: re-read on connect and before each send).

    `engines` maps an engine word (`yue2`, `acestep`) to its supervisor, or to anything with
    a `status()`; a supervisor that has `form_info()` (`Yue2Server`) adds what the form
    needs (backbones present, adapters found). `engine_probe` alone answers for every
    engine (see the module docstring)."""

    def __init__(self, engine_probe: Optional[EngineProbe] = None, *,
                 engines: Optional[Mapping[str, Any]] = None,
                 vocal_separator: Optional[Any] = None,
                 default_engine: str = js.DEFAULT_FROM_TEXT_ENGINE,
                 default_engine_source: Optional[Callable[[], str]] = None,
                 ffmpeg_probe: Optional[Callable[[], bool]] = None,
                 describer_probe: Optional[Callable[[], Mapping[str, Any]]] = None):
        self._probe: EngineProbe = engine_probe or adapter_not_built_probe
        # The describer of a same-style song (`describe.py`): `{status, alias, reason}`; none without a probe.
        self._describer_probe = describer_probe
        self._engines: Dict[str, Any] = dict(engines or {})
        self._vocal_separator = vocal_separator
        self._configured_default_engine = (
            default_engine if default_engine in js.DEFAULT_ENGINE_CHOICES else js.DEFAULT_FROM_TEXT_ENGINE
        )
        self._default_engine_source = default_engine_source
        # Every edit decodes the track with ffmpeg (the control, region_edit.py).
        self._ffmpeg_probe = ffmpeg_probe or (lambda: bool(shutil.which("ffmpeg")))

    @property
    def configured_default_engine(self) -> str:
        """Configured default engine (`'yue2'` or `'acestep'`), read live from `default_engine_source` when set."""
        if self._default_engine_source is not None:
            try:
                value = self._default_engine_source()
                if value in js.DEFAULT_ENGINE_CHOICES:
                    return value
            except Exception:
                logger.warning("music: reading default_engine_source failed", exc_info=True)
        return self._configured_default_engine

    @property
    def default_engine(self) -> str:
        return self.configured_default_engine

    @default_engine.setter
    def default_engine(self, value: str) -> None:
        if value in js.DEFAULT_ENGINE_CHOICES:
            self._configured_default_engine = value

    def resolve_default_engine(
        self, statuses: Optional[Mapping[str, EngineStatus]] = None
    ) -> Tuple[str, str, Optional[str]]:
        """Return `(effective_default, configured_default, fallback_reason)`.

        An engine that is not installed is never silently chosen: if the configured
        default is not available, fall back to the next installed engine in
        `DEFAULT_ENGINE_CHOICES` (an engine the song jobs run on too) and return a clear reason explaining why.
        """
        configured = self.configured_default_engine
        st_map = dict(statuses) if statuses is not None else self.engine_statuses()
        cfg_status = st_map.get(configured)
        if cfg_status is not None and cfg_status.available:
            return configured, configured, None
        for candidate in js.DEFAULT_ENGINE_CHOICES:
            if candidate == configured:
                continue
            cand_status = st_map.get(candidate)
            if cand_status is not None and cand_status.available:
                why = cfg_status.reason if cfg_status is not None else "not available"
                reason = (
                    f"Configured default engine '{configured}' is not available ({why}); "
                    f"falling back to installed engine '{candidate}'."
                )
                return candidate, configured, reason
        return configured, configured, None

    # -- probes ------------------------------------------------------------------

    @staticmethod
    def _safe(probe: Callable[[], Any], key: Optional[str]) -> EngineStatus:
        """A probe's answer; a probe that raises or answers the wrong type reports an
        `error` engine, never an available one."""
        try:
            status = probe()
        except Exception as exc:
            logger.warning("music: the engine probe failed", exc_info=True)
            return EngineStatus(state="error", reason=f"engine probe failed: {exc}", key=key)
        if not isinstance(status, EngineStatus):
            return EngineStatus(state="error", reason=f"engine probe answered {type(status).__name__}", key=key)
        return status

    def _probe_of(self, key: str) -> Callable[[], Any]:
        engine = self._engines.get(key)
        if engine is None:
            return self._probe
        return engine.status if hasattr(engine, "status") else engine

    def engine_status(self, key: Optional[str] = None) -> EngineStatus:
        """The status of one engine (the default when `key` is None)."""
        key = key or self.default_engine
        if key == js.ENGINE_ACEMUSIC and self._engines:
            return self._ace_music_status()
        if key == js.ENGINE_ACESTEP and self._engines:
            return self.acestep_status_for(js.GENERATE_FROM_TEXT)
        if self._engines and key not in self._engines:
            return EngineStatus(state="not_built", reason=f"no {key} engine in this DPC", key=key)
        status = self._safe(self._probe_of(key), key)
        if key == js.ENGINE_YUE2 and self._engines and not status.available:
            return self._yue2_on_audiocpp_status(status)
        return status

    def _yue2_audiocpp_backbones(self, *which: str) -> Dict[str, Dict[str, Any]]:
        """YuE2 backbones audio.cpp runs, each `{present, file, reason, runtime, precision}`
        (`AudioCppServer.yue2_backbones`): the ones only it runs, or those named in `which`; nothing without
        audio.cpp."""
        ask = getattr(self._engines.get(AUDIOCPP_KEY), "yue2_backbones", None)
        if not callable(ask):
            return {}
        try:
            return dict(ask(which) if which else ask())
        except Exception:
            logger.warning("music: asking audio.cpp for its YuE2 backbones failed", exc_info=True)
            return {}

    def _yue2_on_audiocpp_status(self, cpp: EngineStatus) -> EngineStatus:
        """YuE2's status when yue2.cpp is not available (`cpp`): audio.cpp's, under YuE2's key, while a YuE2 backbone
        is ready there; else `cpp` itself. A job then names that backbone (`check_params`); a cover runs here when
        SheetSage2's package is too, and same style when the audio tokenizer's is."""
        ready = [b for b, info in {**self._yue2_audiocpp_backbones(),
                                   **self._yue2_audiocpp_backbones(js.YUE2_STOCK)}.items() if info.get("present")]
        engine = self._engines.get(AUDIOCPP_KEY)
        if not ready or engine is None:
            return cpp
        st = self._safe(engine.status if hasattr(engine, "status") else engine, js.ENGINE_YUE2)
        if not st.available:
            return cpp
        return EngineStatus(state=st.state, key=js.ENGINE_YUE2, supervised=True, version=st.version, models=st.models,
                            card_wait=st.card_wait, engine_id="audio.cpp", name=YUE2_AUDIOCPP_NAME,
                            reason=f"backbone {', '.join(ready)} on audio.cpp; yue2.cpp: {cpp.reason}")

    def acestep_cpp_status(self) -> EngineStatus:
        """acestep.cpp's own status, whatever audio.cpp can run: what a job type that stays on it, and a peer's step,
        run on."""
        return self._safe(self._probe_of(js.ENGINE_ACESTEP), js.ENGINE_ACESTEP)

    def acestep_audiocpp_problem(self, job_type: str) -> Optional[str]:
        """Why ACE-Step jobs of `job_type` do not run on audio.cpp here, or None when they do: the one rule
        (`audiocpp.ace_step_audiocpp_problem`) the runner asks too. Without audio.cpp among the engines (a single test
        probe) nothing runs there."""
        from . import audiocpp as ac   # audiocpp imports this module
        if not self._engines:
            return "audio.cpp is not set up in this DPC"
        return ac.ace_step_audiocpp_problem(job_type, self._engines.get(AUDIOCPP_KEY))

    def acestep_status_for(self, job_type: str) -> EngineStatus:
        """ACE-Step's status for `job_type`, by the rule the runner follows (`acestep_audiocpp_problem`): audio.cpp's,
        under ACE-Step's key, when the job runs there; else acestep.cpp's own, and when that is not available either,
        with audio.cpp's reason beside it for the job types audio.cpp carries."""
        cpp = self.acestep_cpp_status()
        problem = self.acestep_audiocpp_problem(job_type)
        engine = self._engines.get(AUDIOCPP_KEY)
        if problem is not None:
            from . import audiocpp as ac
            if cpp.available or job_type not in ac.ACE_STEP_ON_AUDIOCPP_JOBS:
                return cpp
            return EngineStatus(state=cpp.state, reason=f"{cpp.reason}; audio.cpp: {problem}", engine_id=cpp.engine_id,
                                name=cpp.name, supervised=cpp.supervised, version=cpp.version, models=cpp.models,
                                key=js.ENGINE_ACESTEP, card_wait=cpp.card_wait)
        st = self._safe(engine.status if hasattr(engine, "status") else engine, js.ENGINE_ACESTEP)
        chosen = getattr(engine, "ace_step_precision", None)
        label = chosen().label if callable(chosen) else ""
        return EngineStatus(state=st.state, key=js.ENGINE_ACESTEP, supervised=True, version=st.version,
                            models=st.models, card_wait=st.card_wait, engine_id="audio.cpp",
                            name=ACE_STEP_ENGINE_NAME,
                            reason=f"{ACE_STEP_ENGINE_NAME}{f' ({label})' if label else ''}; acestep.cpp: {cpp.reason}")

    def acestep_runs_on_by_job(self) -> Dict[str, Dict[str, Any]]:
        """Where each ACE-Step job type runs now, for the form's "runs on" words: `{job_type: {engine, reason}}`,
        `engine` `audio.cpp` or `acestep.cpp` (`js.RUNS_ON_ENGINES`'s words; None for a type withdrawn from ACE-Step,
        `js.ACESTEP_WITHDRAWN_SONG_TYPES`), `reason` what makes it so (the package is here, or what keeps the job on
        acestep.cpp, or the withdrawal). Built from the one rule (`acestep_audiocpp_problem`), so the report, the runner and a refusal agree."""
        out: Dict[str, Dict[str, Any]] = {}
        for job_type in (js.GENERATE_FROM_TEXT, js.COVER, "edit", js.GENERATE_SIMILAR, js.GENERATE_FROM_LYRICS):
            if job_type in js.ACESTEP_WITHDRAWN_SONG_TYPES:
                out[job_type] = {"engine": None, "reason": js.ACESTEP_WITHDRAWN_WORDS}    # runs nowhere: withdrawn
                continue
            problem = self.acestep_audiocpp_problem(job_type)
            out[job_type] = ({"engine": js.RUNS_ON_AUDIOCPP,
                              "reason": f"{ACE_STEP_ENGINE_NAME}: the server and the package are here"}
                             if problem is None else {"engine": js.RUNS_ON_ACESTEP_CPP, "reason": _without_path(problem)})
        return out

    def yue2_runs_on(self) -> Dict[str, Any]:
        """Where YuE2 runs now, in ACE-Step's shape and words (`acestep_runs_on_by_job`): `{runs_on_by_job,
        runs_on_by_backbone, runs_on_with_adapter}`, each entry `{engine, reason}` with `engine` `audio.cpp` or `yue2.cpp`
        (`js.RUNS_ON_ENGINES`'s words). The answer depends on the job's backbone and adapters, so it is given for each:
        `runs_on_by_job` for a job of that type with the stock backbone and no adapter (what the forms send), `runs_on_by_backbone`
        for a song from text on that backbone with no adapter, `runs_on_with_adapter` for a song from text on the stock
        backbone with an adapter. The engine is the runner's own rule (`runner.yue2_on_audiocpp`) asked once per case, not a
        copy of it; the reason says what makes it so, from the same problems the door reads. No path: the report
        reaches peers."""
        from . import runner   # runner imports this module
        audiocpp = self._engines.get(AUDIOCPP_KEY)

        def entry(job_type: str, params: Mapping[str, Any], why_not: Callable[[], Optional[str]],
                  here: str) -> Dict[str, Any]:
            case = {"engine": js.ENGINE_YUE2, **params}
            try:
                on_audiocpp = runner.yue2_on_audiocpp(job_type, case, audiocpp)
            except Exception:
                logger.warning("music: asking whether YuE2 runs on audio.cpp failed", exc_info=True)
                on_audiocpp = False
            if on_audiocpp:
                return {"engine": js.RUNS_ON_AUDIOCPP, "reason": here}
            try:
                problem = why_not()
            except Exception:
                logger.warning("music: asking why YuE2 does not run on audio.cpp failed", exc_info=True)
                problem = None
            return {"engine": js.RUNS_ON_YUE2_CPP, "reason": _without_path(problem or "audio.cpp does not run it")}

        stock = {"backbone": js.YUE2_STOCK}
        by_job = {
            js.GENERATE_FROM_TEXT: entry(js.GENERATE_FROM_TEXT, stock, lambda: self._text_on_audiocpp_problem(js.YUE2_STOCK),
                                         f"{YUE2_AUDIOCPP_NAME}: the server and the package are here"),
            js.GENERATE_FROM_LYRICS: entry(js.GENERATE_FROM_LYRICS, stock,
                                           lambda: self._text_on_audiocpp_problem(js.YUE2_STOCK),
                                           f"{YUE2_AUDIOCPP_NAME}: the server and the package are here"),
            js.COVER: entry(js.COVER, stock, lambda: self._cover_on_audiocpp_problem(js.YUE2_STOCK),
                            f"{YUE2_AUDIOCPP_NAME}: the server, SheetSage2's package and the package are here"),
            js.GENERATE_SIMILAR: entry(js.GENERATE_SIMILAR, stock,
                                       lambda: self._same_style_on_audiocpp_problem(js.YUE2_STOCK),
                                       f"{YUE2_AUDIOCPP_NAME}: the server, the audio tokenizer's package and the package "
                                       "are here"),
        }
        by_backbone = {
            b: entry(js.GENERATE_FROM_TEXT, {"backbone": b},
                     (lambda b=b: self._text_on_audiocpp_problem(b)) if b in js.YUE2_AUDIOCPP_BACKBONES
                     else (lambda b=b: f"the {b} backbone is yue2.cpp's own; audio.cpp has no package for it"),
                     f"{YUE2_AUDIOCPP_NAME}: the {b} backbone runs on audio.cpp only")
            for b in js.YUE2_BACKBONES
        }
        with_adapter = entry(js.GENERATE_FROM_TEXT, {**stock, "adapters": [{"name": "adapter"}]},
                             lambda: self._text_on_audiocpp_problem(js.YUE2_STOCK),
                             f"{YUE2_AUDIOCPP_NAME}: with an adapter (at most 1 AR + 1 NAR)")
        return {"runs_on_by_job": by_job, "runs_on_by_backbone": by_backbone, "runs_on_with_adapter": with_adapter}

    def _text_on_audiocpp_problem(self, backbone: str) -> Optional[str]:
        """Why a YuE2 song from text (or from lyrics) with `backbone` cannot run on audio.cpp: the server, or that
        backbone's package (`AudioCppServer.yue2_problem`), as `runner.yue2_on_audiocpp` asks it. None when it can."""
        engine = self._engines.get(AUDIOCPP_KEY)
        if engine is None:
            return "audio.cpp is not set up in this DPC"
        ask = getattr(engine, "yue2_problem", None)
        if not callable(ask):
            return "audio.cpp does not report its YuE2 package"
        return ask(backbone)

    def _ace_music_status(self) -> EngineStatus:
        """ACE Music's status: audio.cpp's, under ACE Music's name and key, or `not_installed` with the reason
        (no path: the report reaches peers) while the server or the package is missing."""
        key = js.ENGINE_ACEMUSIC
        named = {"engine_id": js.ENGINE_IDS[key], "name": ACE_MUSIC_ENGINE_NAME, "key": key, "supervised": True}
        engine = self._engines.get(AUDIOCPP_KEY)
        ask = getattr(engine, "ace_music_problem", None)
        if engine is None or not callable(ask):
            return EngineStatus(state="not_built", reason="audio.cpp is not set up in this DPC", **named)
        try:
            problem = ask()
        except Exception as exc:
            logger.warning("music: asking audio.cpp whether it can run ACE Music failed", exc_info=True)
            return EngineStatus(state="error", reason=f"audio.cpp could not be asked ({type(exc).__name__})", **named)
        if problem:
            return EngineStatus(state="not_installed", reason=problem, **named)
        st = self._safe(engine.status if hasattr(engine, "status") else engine, key)
        return EngineStatus(state=st.state, reason=st.reason, version=st.version, models=st.models,
                            card_wait=st.card_wait, **named)

    def engine_statuses(self) -> Dict[str, EngineStatus]:
        """Every engine's status; a single probe is read once for all of them."""
        if not self._engines:
            status = self._safe(self._probe, None)
            return {k: status for k in js.FROM_TEXT_ENGINES}
        return {k: self.engine_status(k) for k in js.FROM_TEXT_ENGINES}

    def _install_info(self, key: str) -> Dict[str, Any]:
        """`{"install": {binary_present, model_files_present, download_name}}` from a supervisor
        that has `install_info()`; nothing for a probe without it. ACE Music's is audio.cpp's for its
        package (`AudioCppServer.package_install_info`), so the Create panel offers that download."""
        engine = self._engines.get(key)
        info = getattr(engine, "install_info", None)
        if key == js.ENGINE_ACEMUSIC:
            package_info = getattr(self._engines.get(AUDIOCPP_KEY), "package_install_info", None)
            info = (lambda: package_info("ace_music")) if callable(package_info) else None
        if key == js.ENGINE_ACESTEP:
            offered = self._acestep_package_install()
            if offered is not None:
                return {"install": offered}
        if not callable(info):
            return {}
        try:
            return {"install": dict(info())}
        except Exception:
            logger.warning("music: reading the %s install info failed", key, exc_info=True)
            return {}

    def _acestep_package_install(self) -> Optional[Dict[str, Any]]:
        """ACE-Step's install line when audio.cpp is the engine to offer: acestep.cpp's program is not here and
        audio.cpp's is, so the model files offered are audio.cpp's ACE-Step package (`install_key` `ace_step`, the word
        `install_music_model_files` takes), not acestep.cpp's `acestep-models`. None leaves acestep.cpp's own line."""
        from . import audiocpp as ac   # audiocpp imports this module
        package_info = getattr(self._engines.get(AUDIOCPP_KEY), "package_install_info", None)
        if not callable(package_info):
            return None
        own = getattr(self._engines.get(js.ENGINE_ACESTEP), "install_info", None)
        try:
            if callable(own) and dict(own()).get("binary_present"):
                return None
            package = dict(package_info(ac.ACE_STEP_FAMILY))
        except Exception:
            logger.warning("music: reading the ACE-Step install info failed", exc_info=True)
            return None
        return {**package, "install_key": ac.ACE_STEP_FAMILY} if package.get("binary_present") else None

    @staticmethod
    def _audiocpp_packages(engine: Any) -> Dict[str, Any]:
        """`{"packages": [...]}`: each audio.cpp package with its precisions, sizes, expected VRAM and download
        (`AudioCppServer.packages`), for the engine settings' choice and Download buttons; nothing without it."""
        read = getattr(engine, "packages", None)
        if not callable(read):
            return {}
        try:
            return {"packages": read()}
        except Exception:
            logger.warning("music: reading audio.cpp's packages failed", exc_info=True)
            return {}

    def _form_info(self, key: str) -> Dict[str, Any]:
        """What the Create form needs from an engine (`form_info()`); for YuE2, the backbones audio.cpp runs are added
        beside yue2.cpp's (`_yue2_audiocpp_backbones`)."""
        engine = self._engines.get(key)
        info = getattr(engine, "form_info", None)
        out: Dict[str, Any] = {}
        if callable(info):
            try:
                out = dict(info())
            except Exception:
                logger.warning("music: reading the %s form info failed", key, exc_info=True)
                out = {}
        if key == js.ENGINE_YUE2:
            audiocpp = self._engines.get(AUDIOCPP_KEY)
            if not out.get("adapters") and "purpose_adapters" not in out:
                y_info = getattr(audiocpp, "yue2_form_info", None)
                if callable(y_info):
                    try:
                        ac_adapters = y_info()
                        for k_name, val in ac_adapters.items():
                            out.setdefault(k_name, val)
                            if k_name in ("adapters", "adapters_skipped", "purpose_adapters") and not out.get(k_name):
                                out[k_name] = val
                    except Exception:
                        logger.warning("music: reading YuE2 adapter info from audio.cpp failed", exc_info=True)
            extra = self._yue2_audiocpp_backbones()
            if extra:
                out["backbones"] = {**dict(out.get("backbones") or {}), **extra}
            stock = self._yue2_audiocpp_backbones(js.YUE2_STOCK).get(js.YUE2_STOCK)
            if stock:
                # `stock` is yue2.cpp's entry; audio.cpp's 3B package rides beside it (`runner.yue2_on_audiocpp`).
                backbones = dict(out.get("backbones") or {})
                backbones[js.YUE2_STOCK] = {**dict(backbones.get(js.YUE2_STOCK) or {"present": False}), "audiocpp": stock}
                out["backbones"] = backbones
        return out

    # -- job types -------------------------------------------------------------------

    @staticmethod
    def _from_text_status(engine: EngineStatus) -> Dict[str, str]:
        if engine.available:
            return {"status": SUPPORTED, "reason": f"{engine.name}: {engine.reason}"}
        return {"status": UNSUPPORTED, "reason": engine.reason}

    def _from_text_any(self, statuses: Mapping[str, EngineStatus], *,
                       default_key: Optional[str] = None) -> Dict[str, str]:
        """Supported when an engine is available (the default one first in the reason)."""
        if not self._engines:  # one probe answers for every engine: its own words
            return self._from_text_status(next(iter(statuses.values())))
        first = default_key or self.default_engine
        order = [first] + [k for k in statuses if k != first]
        for k in order:
            if k in statuses and statuses[k].available:
                return self._from_text_status(statuses[k])
        reasons = "; ".join(f"{k}: {statuses[k].reason}" for k in order if k in statuses)
        return {"status": UNSUPPORTED, "reason": reasons or "no music engine"}

    def _ffmpeg(self) -> bool:
        try:
            return bool(self._ffmpeg_probe())
        except Exception:
            return False

    def action_statuses(self, acestep: Optional[EngineStatus] = None) -> Dict[str, Dict[str, str]]:
        """`{status, reason}` of each edit action (SPEC §7 `actions`): the repaint pair follows
        acestep.cpp, the removal needs ffmpeg only, and every built edit needs ffmpeg for the control."""
        out = copy.deepcopy(_FIXED_EDIT_ACTIONS)
        ffmpeg = self._ffmpeg()
        no_ffmpeg = "ffmpeg is not on PATH; an edit decodes the track with it (install ffmpeg)"
        ace = acestep or (self.acestep_status_for("edit") if self._engines else self.engine_status(js.ENGINE_ACESTEP))
        on_audiocpp = ace.engine_id == "audio.cpp"
        for action in re_.REPAINT_ACTIONS:
            if not ffmpeg:
                out[action] = {"status": UNSUPPORTED, "reason": no_ffmpeg}
            elif ace.available and on_audiocpp:
                out[action] = {"status": SUPPORTED, "reason": _REPAINT_WORDS_AUDIOCPP}
            elif ace.available:
                out[action] = {"status": SUPPORTED, "reason": _REPAINT_WORDS}
            else:
                out[action] = {"status": UNSUPPORTED, "reason": f"needs acestep.cpp or audio.cpp's ACE-Step: {ace.reason}"
                               if self._engines else f"needs acestep.cpp: {ace.reason}"}
        out[re_.REMOVE_REGION] = ({"status": SUPPORTED, "reason": _REMOVE_WORDS} if ffmpeg
                                  else {"status": UNSUPPORTED, "reason": no_ffmpeg})
        return {a: out[a] for a in js.EDIT_ACTIONS}

    def _edit_status(self, action: Optional[str], actions: Optional[Mapping[str, Dict[str, str]]] = None) -> Dict[str, str]:
        actions = actions or self.action_statuses()
        if action is not None:
            if action == "note":
                return {"status": UNSUPPORTED, "reason": "a note is a comment; it makes no job"}
            return dict(actions.get(action) or {"status": UNSUPPORTED, "reason": f"{action!r} is not an edit action"})
        built = [a for a in re_.BUILT_ACTIONS if actions[a]["status"] == SUPPORTED]
        if built:
            return {"status": SUPPORTED, "reason": f"region edits: {', '.join(built)} (see actions)"}
        return {"status": UNSUPPORTED, "reason": "; ".join(f"{a}: {actions[a]['reason']}" for a in re_.BUILT_ACTIONS)}

    # -- song jobs from a source track (music/similar.py) ---------------------------------------

    def _yue2_transcriber_problem(self) -> Optional[str]:
        """Why yue2.cpp cannot transcribe a source to a score (`--transcriber`), or None: the binary is not available
        here, or its SheetSage2 transcriber is missing. A stand-in engine that does not say (a single test probe)
        cannot."""
        own = self._safe(self._probe_of(js.ENGINE_YUE2), js.ENGINE_YUE2)
        if not own.available:
            return f"yue2.cpp is not available here ({own.state})"
        engine = self._engines.get(js.ENGINE_YUE2)
        ask = getattr(engine, "transcriber_problem", None)
        if not callable(ask):
            return "this yue2.cpp supervisor does not report the SheetSage2 transcriber"
        try:
            return ask()
        except Exception as exc:
            return f"checking the SheetSage2 transcriber failed: {exc}"

    def _yue2_cpp_backbone_problem(self, backbone: str) -> Optional[str]:
        """Why yue2.cpp has no file for `backbone` (its own file, not audio.cpp's package), or None. No path: the report
        reaches peers. A stand-in that does not report its files (a test probe) is not asked, as `check_params` does."""
        ask = getattr(self._engines.get(js.ENGINE_YUE2), "form_info", None)
        if not callable(ask):
            return None
        try:
            entry = (dict(ask()).get("backbones") or {}).get(backbone)
        except Exception:
            logger.warning("music: asking yue2.cpp for its backbones failed", exc_info=True)
            return f"asking yue2.cpp whether its {backbone} backbone is here failed"
        if entry is None or entry.get("present"):
            return None
        return f"the {backbone} backbone file is not in its models folder"

    def _yue2_cpp_cover_problem(self, backbone: str) -> Optional[str]:
        """Why yue2.cpp cannot sing a cover on `backbone`, or None: its binary, its transcriber and the backbone's own
        file, each as yue2.cpp itself reports it. No path."""
        problem = self._yue2_transcriber_problem()
        if problem:
            return _without_path(problem)
        return self._yue2_cpp_backbone_problem(backbone)

    def _cover_on_audiocpp_problem(self, backbone: str, adapters: Any = False,
                                   vocal_notes: str = js.VOCAL_NOTES_DEFAULT) -> Optional[str]:
        """Why a YuE2 cover with `backbone` cannot run on audio.cpp (`runner.yue2_on_audiocpp`: the server, SheetSage2's
        package for the score, that backbone's package, and adapters fitting audio.cpp's 1 AR + 1 NAR limit; with
        `vocal_notes` ROSVOT also the Mel-Band RoFormer package that separates the vocal and ROSVOT's own), or None.
        No path: the report reaches peers."""
        engine = self._engines.get(AUDIOCPP_KEY)
        if engine is None:
            return "audio.cpp is not set up in this DPC"
        if adapters and not isinstance(adapters, bool):
            fit_fn = getattr(engine, "yue2_adapters_fit", None)
            if callable(fit_fn):
                ok, fit_why = fit_fn(adapters)
                if not ok:
                    return fit_why or "audio.cpp takes at most one music (AR) and one sound (NAR) adapter per job"
            elif len(adapters) > 1:
                return "audio.cpp takes at most one music (AR) and one sound (NAR) adapter per job"
        sheet = getattr(engine, "sheetsage2_problem", None)
        if not callable(sheet):
            return "audio.cpp does not report its SheetSage2 package"
        try:
            problem = sheet()
        except Exception:
            logger.warning("music: asking audio.cpp whether SheetSage2 is here failed", exc_info=True)
            return "asking audio.cpp whether SheetSage2 is here failed"
        if problem:
            return f"a cover on audio.cpp needs SheetSage2 for the score: {problem}"
        if vocal_notes == js.VOCAL_NOTES_ROSVOT:
            for needed, why in (("vocal_separation_problem", "separating the vocal"), ("rosvot_problem", "the vocal notes")):
                ask = getattr(engine, needed, None)
                if not callable(ask):
                    return f"audio.cpp does not report its package for {why}"
                try:
                    problem = ask()
                except Exception:
                    logger.warning("music: asking audio.cpp about %s failed", needed, exc_info=True)
                    return f"asking audio.cpp whether it can run {why} failed"
                if problem:
                    return f"vocal notes from ROSVOT need audio.cpp for {why}: {problem}"
        info = self._yue2_audiocpp_backbones(backbone).get(backbone)
        if not info or not info.get("present"):
            return str((info or {}).get("reason") or f"audio.cpp has no YuE2 package for backbone {backbone}")
        return None

    def _cover_problem(self, backbone: str = js.YUE2_STOCK, adapters: bool = False,
                       vocal_notes: str = js.VOCAL_NOTES_DEFAULT) -> Optional[str]:
        """The one rule for a YuE2 cover with `backbone`, or None when it is supported: audio.cpp runs it
        (`_cover_on_audiocpp_problem`), or yue2.cpp can (`_yue2_cpp_cover_problem`: its binary, its transcriber and that
        backbone's own file; `stock` or `rs-tw`). Else what is missing; the door, `check_params` and the form all say
        it from here. Vocal notes from ROSVOT run on audio.cpp alone, so yue2.cpp never stands in for it."""
        if vocal_notes == js.VOCAL_NOTES_ROSVOT:
            return self._cover_on_audiocpp_problem(backbone, adapters, vocal_notes)
        if backbone in js.YUE2_AUDIOCPP_BACKBONES:
            return self._cover_on_audiocpp_problem(backbone, adapters)   # only audio.cpp runs an RS-FTW backbone
        cpp = self._yue2_cpp_cover_problem(backbone)
        if backbone != js.YUE2_STOCK:
            # A yue2.cpp-only backbone (rs-tw): only yue2.cpp sings it (Anti, team chat 819: it was refused as if
            # audio.cpp had to).
            return None if cpp is None else f"yue2.cpp: {cpp}"
        audio = self._cover_on_audiocpp_problem(backbone, adapters)
        if audio is None or cpp is None:
            return None
        return f"{audio}; yue2.cpp: {cpp}"

    def _same_style_on_audiocpp_problem(self, backbone: str) -> Optional[str]:
        """Why a same-style song with `backbone` cannot run on audio.cpp (`runner.yue2_on_audiocpp`: the server, the
        audio tokenizer's package for the section's codes and that backbone's package), or None. No path: the report
        reaches peers."""
        engine = self._engines.get(AUDIOCPP_KEY)
        if engine is None:
            return "audio.cpp is not set up in this DPC"
        ask = getattr(engine, "audio_tokenizer_problem", None)
        if not callable(ask):
            return "audio.cpp does not report its audio tokenizer package"
        try:
            problem = ask()
        except Exception:
            logger.warning("music: asking audio.cpp whether its audio tokenizer is here failed", exc_info=True)
            return "asking audio.cpp whether its audio tokenizer is here failed"
        if problem:
            return f"same style on audio.cpp needs the audio tokenizer: {problem}"
        info = self._yue2_audiocpp_backbones(backbone).get(backbone)
        if not info or not info.get("present"):
            return str((info or {}).get("reason") or f"audio.cpp has no YuE2 package for backbone {backbone}")
        return None

    def _yue2_cpp_same_style_problem(self, backbone: str) -> Optional[str]:
        """Why yue2.cpp cannot make a same-style song on `backbone`, or None: its audio tokenizer (`--tokenizer`) and the
        backbone's own file, each as yue2.cpp itself reports it. No path."""
        problem = self._yue2_tokenizer_problem()
        if problem:
            return _without_path(problem, "its audio tokenizer is missing")
        return self._yue2_cpp_backbone_problem(backbone)

    def _same_style_problem(self, backbone: str = js.YUE2_STOCK) -> Optional[str]:
        """The one rule for a same-style song with `backbone`, or None when it is supported: audio.cpp runs it
        (`_same_style_on_audiocpp_problem`), or yue2.cpp can (`_yue2_cpp_same_style_problem`; `stock` or `rs-tw`; an
        RS-FTW backbone only audio.cpp sings). Else what is missing; the door, the report and the form all say it from
        here, and the runner takes the same road (`runner.yue2_on_audiocpp`)."""
        if backbone in js.YUE2_AUDIOCPP_BACKBONES:
            return self._same_style_on_audiocpp_problem(backbone)
        cpp = self._yue2_cpp_same_style_problem(backbone)
        if backbone != js.YUE2_STOCK or self._engines.get(AUDIOCPP_KEY) is None:
            return cpp      # yue2.cpp alone: rs-tw is its own backbone, and without audio.cpp there is nothing to add
        audio = self._same_style_on_audiocpp_problem(backbone)
        if audio is None or cpp is None:
            return None
        return f"{audio}; yue2.cpp: {cpp}"

    def _yue2_tokenizer_problem(self) -> Optional[str]:
        """Why yue2.cpp cannot read a source's codes (`--tokenizer`), or None: the binary is not available here, or its
        audio tokenizer is missing. A stand-in engine that does not say (a single test probe) cannot. The binary comes
        first: YuE2's own status is audio.cpp's while a backbone is ready there, which says nothing of yue2.cpp."""
        own = self._safe(self._probe_of(js.ENGINE_YUE2), js.ENGINE_YUE2)
        if not own.available:
            return f"yue2.cpp is not available here ({own.state})"
        engine = self._engines.get(js.ENGINE_YUE2)
        ask = getattr(engine, "tokenizer_problem", None)
        if not callable(ask):
            return "this yue2.cpp supervisor does not report the audio tokenizer"
        try:
            return ask()
        except Exception as exc:
            return f"checking the audio tokenizer failed: {exc}"

    def describer_status(self) -> Dict[str, Any]:
        """`{status, alias, runs_on, reason}` of the describer (`describe.py`): `supported` when an audio alias is set
        up or audio.cpp's Music Flamingo is chosen and here; `runs_on` says where it runs (`js.RUNS_ON_LLAMA_SERVER` or
        `js.RUNS_ON_AUDIOCPP`, None when it does not); `alias` is the provider's alias, None on audio.cpp, where
        `reason` names the model. It is advice, so a same-style song runs without it, from what the person
        types."""
        if self._describer_probe is None:
            return {"status": UNSUPPORTED, "alias": None, "runs_on": None, "reason": "no describer is set up in this DPC"}
        try:
            st = dict(self._describer_probe())
        except Exception as exc:
            return {"status": UNSUPPORTED, "alias": None, "runs_on": None,
                    "reason": f"checking the describer failed: {exc}"}
        runs_on = st.get("runs_on")
        return {"status": st.get("status") if st.get("status") in (SUPPORTED, UNSUPPORTED) else UNSUPPORTED,
                "alias": st.get("alias"), "runs_on": runs_on if runs_on in js.RUNS_ON_ENGINES else None,
                "reason": str(st.get("reason") or "")}

    def song_engine_status(self, job_type: str, key: str, *, needs_audio: bool,
                           statuses: Optional[Mapping[str, EngineStatus]] = None,
                           params: Optional[Mapping[str, Any]] = None) -> Dict[str, str]:
        """`{status, reason}` of one song job type on one engine (`job_schemas.SONG_ENGINES`); a YuE2 cover with
        `params` is judged for the backbone they name. ACE-Step is `unsupported` for the types withdrawn from it
        (`job_schemas.ACESTEP_WITHDRAWN_WORDS`), whatever is installed."""
        if js.acestep_withdrawn(job_type, key):
            return {"status": UNSUPPORTED, "reason": js.ACESTEP_WITHDRAWN_WORDS}
        if key == js.ENGINE_ACESTEP and self._engines:
            engine = self.acestep_status_for(job_type)   # audio.cpp's or acestep.cpp's, by the runner's own rule
        else:
            engine = (statuses or {}).get(key) or self.engine_status(key)
        same_style_yue2 = job_type == js.GENERATE_SIMILAR and key == js.ENGINE_YUE2
        needs_audio = needs_audio or same_style_yue2       # it always reads the source's codes
        if not engine.available:
            said = _without_path(engine.reason, f"not available here ({engine.state})")
            return {"status": UNSUPPORTED, "reason": f"{ENGINE_WORDS.get(key, key)}: {said}"}
        if needs_audio and not self._ffmpeg():
            return {"status": UNSUPPORTED, "reason": "ffmpeg is not on PATH; the source is decoded with it for the "
                                                     "engine (install ffmpeg)"}
        if job_type == js.COVER and key == js.ENGINE_YUE2:
            # The form sends the stock backbone, so a report without params judges that one.
            problem = self._cover_problem((params or {}).get("backbone") or js.YUE2_STOCK,
                                          (params or {}).get("adapters") or False,
                                          (params or {}).get(js.VOCAL_NOTES_PARAM) or js.VOCAL_NOTES_DEFAULT)
            if problem:
                return {"status": UNSUPPORTED, "reason": f"yue2.cpp cover: {problem}; {COVER_FALLBACK_WORDS}"}
        if same_style_yue2:
            # The backbone the job names (the form sends none: the stock one), judged by the one rule the runner uses.
            backbone = (params or {}).get("backbone") or js.YUE2_STOCK
            problem = self._same_style_problem(backbone)
            if problem:
                return {"status": UNSUPPORTED, "reason": f"yue2.cpp same style: {problem}"}
            d = self.describer_status()
            told = (f"; describer {d['alias'] or d['runs_on']}"
                    + (f" on {d['runs_on']}" if d["runs_on"] and d["alias"] else "")
                    if d["status"] == SUPPORTED else
                    f"; no describer ({d['reason']}): the style comes from what is typed")
            on_audiocpp = backbone in js.YUE2_AUDIOCPP_BACKBONES or (
                backbone == js.YUE2_STOCK and self._same_style_on_audiocpp_problem(backbone) is None)
            words = SAME_STYLE_AUDIOCPP_WORDS if on_audiocpp else SONG_WORDS[(job_type, key)]
            return {"status": SUPPORTED, "reason": words + told + SAME_STYLE_UNVERIFIED_WORDS, "verified": False}
        words = (SONG_WORDS_AUDIOCPP.get((job_type, key)) if engine.engine_id == "audio.cpp" and key == js.ENGINE_ACESTEP
                 else None) or SONG_WORDS[(job_type, key)]
        return {"status": SUPPORTED, "reason": words}

    def song_type_status(self, job_type: str, params: Optional[Mapping[str, Any]] = None,
                         statuses: Optional[Mapping[str, EngineStatus]] = None) -> Dict[str, str]:
        """`{status, reason}` of a song job type: with `params`, on the engine they name (and its
        reference); without, supported when one of its engines is."""
        if params and js.acestep_withdrawn(job_type, params.get("engine")):
            return {"status": UNSUPPORTED, "reason": js.ACESTEP_WITHDRAWN_WORDS}
        offered = js.song_engines_offered(job_type)
        keys = [params["engine"]] if params and params.get("engine") in offered else list(offered)
        needs_audio = job_type == js.COVER or bool(params and params.get("reference") == "audio")
        reasons = []
        for key in keys:
            st = self.song_engine_status(job_type, key, needs_audio=needs_audio, statuses=statuses, params=params)
            if st["status"] == SUPPORTED:
                return st
            reasons.append(st["reason"])
        return {"status": UNSUPPORTED, "reason": "; ".join(reasons)}

    def song_features(self, statuses: Optional[Mapping[str, EngineStatus]] = None, *,
                      default_engine: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """`features.audio_reference` (a same-style song with the source as acestep.cpp's timbre reference:
        `unsupported`, with the withdrawal's reason, `job_schemas.ACESTEP_WITHDRAWN_WORDS`), `features.cover`, per
        engine for the cover (`cover_engines`, the default and the fallback engine with why; `cover_by_backbone`: the
        yue2 verdict per backbone), `features.same_style` in the same shape (`same_style_engines`: yue2 needs the audio
        tokenizer, on audio.cpp or yue2.cpp, and says whether a describer is set up; `same_style_by_backbone`: the yue2
        verdict per backbone), `features.describe` (the describer, `describe.py`)
        and `features.web_source_audio` (planned: the streaming integration)."""
        configured = default_engine or self.configured_default_engine
        ref = self.song_engine_status(js.GENERATE_SIMILAR, js.ENGINE_ACESTEP, needs_audio=True, statuses=statuses)
        cover = {k: self.song_engine_status(js.COVER, k, needs_audio=True, statuses=statuses)
                 for k in js.SONG_ENGINES[js.COVER]}
        # The same verdict per YuE2 backbone, from the same rule (`_cover_problem`); stock is the one `cover_engines` gives.
        by_backbone = {b: (dict(cover[js.ENGINE_YUE2]) if b == js.YUE2_STOCK else
                           self.song_engine_status(js.COVER, js.ENGINE_YUE2, needs_audio=True, statuses=statuses,
                                                   params={"backbone": b}))
                       for b in js.YUE2_BACKBONES}
        any_cover = next((v for v in cover.values() if v["status"] == SUPPORTED), None)
        default = configured if configured in js.SONG_ENGINES[js.COVER] else js.SONG_DEFAULT_ENGINE[js.COVER]
        fallback = None
        if cover[default]["status"] != SUPPORTED:
            fallback = next((k for k in js.SONG_ENGINES[js.COVER] if k != default
                             and cover[k]["status"] == SUPPORTED), None)
        same_offered = js.song_engines_offered(js.GENERATE_SIMILAR)
        same = {k: self.song_engine_status(js.GENERATE_SIMILAR, k, needs_audio=False, statuses=statuses)
                for k in same_offered}
        any_same = next((v for v in same.values() if v["status"] == SUPPORTED), None)
        same_default = (configured if configured in same_offered else js.SONG_DEFAULT_ENGINE[js.GENERATE_SIMILAR])
        same_fallback = None
        if same[same_default]["status"] != SUPPORTED:
            same_fallback = next((k for k in same_offered if k != same_default
                                  and same[k]["status"] == SUPPORTED), None)
        # The same verdict per YuE2 backbone, from the same rule (`_same_style_problem`); stock is the one `same_style_engines` gives.
        same_by_backbone = {b: (dict(same[js.ENGINE_YUE2]) if b == js.YUE2_STOCK else
                                self.song_engine_status(js.GENERATE_SIMILAR, js.ENGINE_YUE2, needs_audio=False,
                                                        statuses=statuses, params={"backbone": b}))
                            for b in js.YUE2_BACKBONES}
        return {
            "audio_reference": ref,
            "cover": {**(any_cover or {"status": UNSUPPORTED,
                                       "reason": "; ".join(v["reason"] for v in cover.values())}),
                      "cover_engines": cover, "cover_by_backbone": by_backbone, "default_engine": default,
                      "fallback_engine": fallback,
                      "fallback_reason": cover[default]["reason"] if fallback else None},
            # Same style per engine, the same shape as cover: YuE2 alone since ACE-Step's was withdrawn (2026-12-21).
            "same_style": {**(any_same or {"status": UNSUPPORTED,
                                           "reason": "; ".join(v["reason"] for v in same.values())}),
                           "same_style_engines": same, "same_style_by_backbone": same_by_backbone,
                           "default_engine": same_default,
                           "fallback_engine": same_fallback,
                           "fallback_reason": same[same_default]["reason"] if same_fallback else None,
                           "section_s": {"min": js.SIMILAR_SECTION_MIN_S, "max": js.SIMILAR_SECTION_MAX_S,
                                         "default": js.SIMILAR_SECTION_DEFAULT_S},
                           "max_total_s": js.SIMILAR_YUE2_MAX_TOTAL_S,
                           "keep_from_source": list(js.KEEP_FROM_SOURCE_KEYS),
                           # yue2 only: the words Whisper hears in the section sung before the lyrics (similar.py)
                           "section_words_first_default": js.SECTION_WORDS_FIRST_DEFAULT},
            # The describer (`describe.py`): it describes the source, never ranks a take.
            "describe": self.describer_status(),
            # A web track's audio (a cover, an audio reference): the streaming integration (music/web_sources.py).
            "web_source_audio": web_sources.integration_status(),
        }

    def _vocal_separator_status(self) -> EngineStatus:
        if self._vocal_separator is None:
            return EngineStatus(state="not_built", reason="vocal separator adapter not built", key="vocal_separator")
        probe = self._vocal_separator.status if hasattr(self._vocal_separator, "status") else self._vocal_separator
        return self._safe(probe, "vocal_separator")

    def separation_on_audiocpp_problem(self) -> Optional[str]:
        """Why `separate_vocals` cannot run on audio.cpp (ADR-058), or None when it runs there:
        `audiocpp_separation_problem`, which the runner asks too."""
        try:
            return audiocpp_separation_problem(self._engines.get(AUDIOCPP_KEY), self._vocal_separator)
        except Exception as exc:
            logger.warning("music: asking audio.cpp whether it can separate vocals failed", exc_info=True)
            return f"audio.cpp could not be asked ({type(exc).__name__})"

    def separate_vocals_status(self) -> Dict[str, Any]:
        """`{status, reason, engine, uses_card}`: audio.cpp runs it when it can and `[music]
        vocal_separator_device` is not `cpu` (on the card, under its lease `music:audiocpp`); else the Python
        venv runs it, and the reason says why audio.cpp does not; else it is unsupported, naming both (with
        `cpu`, only `SEPARATION_ON_CPU_WITHOUT_VENV`)."""
        if not self._ffmpeg():
            return {"status": UNSUPPORTED, "reason": "ffmpeg is not installed", "engine": None, "uses_card": False}
        problem = self.separation_on_audiocpp_problem()
        if problem is None:
            return {"status": SUPPORTED, "engine": AUDIOCPP_KEY, "uses_card": True,
                    "reason": "audio.cpp: Mel-Band RoFormer on the audio.cpp server, on the card "
                              "([music] vocal_separator_device cpu moves it to the Python venv)"}
        st = self._vocal_separator_status()
        if not st.available:
            return {"status": UNSUPPORTED, "engine": None, "uses_card": False,
                    "reason": (SEPARATION_ON_CPU_WITHOUT_VENV if problem == SEPARATION_ON_CPU
                               else f"{st.reason}; and {problem}")}
        uses_gpu = getattr(self._vocal_separator, "uses_gpu", None)
        try:
            on_card = bool(uses_gpu()) if callable(uses_gpu) else True
        except Exception:
            on_card = True
        return {"status": SUPPORTED, "engine": "vocal_separator", "uses_card": on_card,
                "reason": f"Python venv ({problem}): {st.name}: {st.reason}"}

    def job_type_status(self, job_type: str, engine: Optional[EngineStatus] = None,
                        params: Optional[Mapping[str, Any]] = None, action: Optional[str] = None) -> Dict[str, str]:
        """`{status, reason}` of one job type; for `generate_from_text` with `params`, of
        the engine they name; for `edit` with `action`, of that action."""
        if job_type == "edit":
            return self._edit_status(action)
        if job_type == js.SEPARATE_VOCALS:
            return self.separate_vocals_status()
        if job_type == js.GENERATE_FROM_TEXT:
            if engine is not None:
                return self._from_text_status(engine)
            if params is not None:
                return self._from_text_status(self.engine_status(js.engine_of(params)))
            return self._from_text_any(self.engine_statuses())
        if job_type in js.SONG_TYPES:
            return self.song_type_status(job_type, params)
        if job_type in _NOT_BUILT_JOB_TYPES:
            return dict(_NOT_BUILT_JOB_TYPES[job_type])
        return {"status": UNSUPPORTED, "reason": f"{job_type!r} is not a job type"}

    def unsupported_reason(self, job_type: str, params: Optional[Mapping[str, Any]] = None,
                           action: Optional[str] = None) -> Optional[str]:
        """Why a job of this type (with these params, or this edit action) cannot run now, or None
        when it can be queued."""
        st = self.job_type_status(job_type, params=params, action=action)
        if st["status"] == SUPPORTED:
            return None
        if st["status"] == PLANNED:
            return f"planned, not built: {st['reason']}"
        return st["reason"]

    def choose_engine(self, job_type: str, params: Mapping[str, Any], *, at: str,
                      yue2_status: Optional[EngineStatus] = None) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """`(params, engine_choice)` for normalized params: what a rule chooses from what the job
        is (module docstring, "engine choice"), or the params unchanged and None when no rule
        applies. Nothing is chosen while YuE2 is not available (the job is `unsupported` with its
        reason) or without a supervisor that reports its purpose adapters (a test stand-in).
        `ParamsError` when the instrumental adapter would be a fifth adapter. `yue2_status` is
        YuE2's status when the caller has read it already (the report reads each probe once)."""
        out = copy.deepcopy(dict(params))
        if job_type != js.GENERATE_FROM_TEXT or js.engine_of(out) != js.ENGINE_YUE2 or out.get("lyrics") is not None:
            return out, None
        if out.get("backbone") in js.YUE2_AUDIOCPP_BACKBONES:
            return out, None   # audio.cpp takes no adapter here (`job_schemas.check_audiocpp_backbone`)
        status = yue2_status or self.engine_status(js.ENGINE_YUE2)
        if not status.available:
            return out, None
        purpose = (self._form_info(js.ENGINE_YUE2).get("purpose_adapters") or {}).get("instrumental")
        if not isinstance(purpose, Mapping):
            return out, None
        name = purpose.get("adapter")
        if purpose.get("offered") and name:
            adapters = list(out.get("adapters") or [])
            if not any(a.get("name") == name for a in adapters):
                if len(adapters) >= js.YUE2_ADAPTERS_MAX:
                    raise js.ParamsError("adapters", f"an Instrumental job on YuE2 runs with the instrumental adapter "
                                                     f"{name}, and {js.YUE2_ADAPTERS_MAX} adapters are already named")
                scale = purpose.get("scale", 1.0)
                adapters.append({"name": name, "music": scale, "sound": scale})
            out["adapters"] = adapters
            return out, {"rule": "instrumental", "engine": js.ENGINE_YUE2, "adapters": [name],
                         "fallback": js.ENGINE_ACESTEP, "at": at, "fell_back": None,
                         "reason": f"Instrumental: YuE2 with the instrumental adapter {name}; "
                                   "acestep.cpp if the adapter does not load"}
        # No path in the reason: it goes into the take's provenance record.
        why = {"off": "is turned off", "unusable": f"{name} cannot be used"}.get(
            str(purpose.get("state")), f"{name} is not installed" if name else "is not installed")
        dropped = [a.get("name") for a in out.get("adapters") or []]
        moved = js.fallback_params_from_text(out, js.ENGINE_ACESTEP)
        reason = f"Instrumental: acestep.cpp, because the YuE2 instrumental adapter {why}"
        if dropped:
            reason += f"; adapter(s) {', '.join(dropped)} left out with YuE2"
        return moved, {"rule": "instrumental", "engine": js.ENGINE_ACESTEP, "adapters": [], "fallback": None,
                       "at": at, "fell_back": None, "reason": reason}

    def engine_choice_rules(self, yue2_status: Optional[EngineStatus] = None) -> Dict[str, Optional[Dict[str, Any]]]:
        """What each rule would choose now (`choose_engine` on a bare YuE2 job of that kind), for
        the form: `{instrumental: {rule, engine, adapters, fallback, reason} or None}`."""
        try:
            _params, choice = self.choose_engine(
                js.GENERATE_FROM_TEXT, js.normalize_params_from_text({"lyrics": None, "style": "-"}), at="",
                yue2_status=yue2_status)
        except js.ParamsError:
            choice = None
        if choice is not None:
            choice = {k: choice[k] for k in ("rule", "engine", "adapters", "fallback", "reason")}
        return {"instrumental": choice}

    def check_params(self, job_type: str, params: Mapping[str, Any]) -> None:
        """Raise `job_schemas.ParamsError` when normalized `generate_from_text` params name a
        YuE2 backbone whose file is missing or an adapter the adapters folder does not hold, or a YuE2 `cover`
        names a backbone nothing here can sing it on (`_cover_problem`), or a YuE2 same-style song names a backbone nothing
        here can continue on (`_same_style_problem`).
        Without a supervisor that reports them (a test stand-in), or while the engine is not
        installed, nothing is checked."""
        if job_type == js.COVER and js.engine_of(params) == js.ENGINE_YUE2:
            # A cover names the backbone it sings on; the same rule as the door (`_cover_problem`).
            problem = self._cover_problem(params.get("backbone") or js.YUE2_STOCK, params.get("adapters") or False,
                                          params.get(js.VOCAL_NOTES_PARAM) or js.VOCAL_NOTES_DEFAULT)
            if problem:
                # the backbone alone could sing it: what is missing is ROSVOT's side, so the field is vocal_notes
                notes_only = (params.get(js.VOCAL_NOTES_PARAM) == js.VOCAL_NOTES_ROSVOT
                              and self._cover_problem(params.get("backbone") or js.YUE2_STOCK,
                                                      params.get("adapters") or False) is None)
                raise js.ParamsError(js.VOCAL_NOTES_PARAM if notes_only else "backbone",
                                     f"a cover on backbone {params.get('backbone') or js.YUE2_STOCK!r} "
                                     f"cannot run here: {problem}")
            return
        if job_type == js.GENERATE_SIMILAR and js.engine_of(params) == js.ENGINE_YUE2:
            # A same-style song names the backbone it continues on, as a cover does; the same rule as the door.
            if not self._engines:
                return          # a single test probe reports nothing of audio.cpp or yue2.cpp's tokenizer
            backbone = params.get("backbone") or js.YUE2_STOCK
            problem = self._same_style_problem(backbone)
            if problem:
                raise js.ParamsError("backbone", f"a same-style song on backbone {backbone!r} cannot run here: {problem}")
            return
        if job_type != js.GENERATE_FROM_TEXT or js.engine_of(params) != js.ENGINE_YUE2:
            return
        if not self.engine_status(js.ENGINE_YUE2).available:
            return  # the job is `unsupported` with the engine's own reason
        info = self._form_info(js.ENGINE_YUE2)
        if not info:
            return
        backbones = info.get("backbones") or {}
        choice = params.get("backbone")
        on_audiocpp = choice == js.YUE2_STOCK and (backbones.get(js.YUE2_STOCK, {}).get("audiocpp") or {}).get("present")
        if choice in backbones and not backbones[choice].get("present") and not on_audiocpp:
            raise js.ParamsError("backbone", f"backbone {choice!r}: {backbones[choice].get('reason') or 'its file is missing'}")
        if choice in js.YUE2_AUDIOCPP_BACKBONES:
            return  # no adapter on audio.cpp RS-FTW (`job_schemas.check_audiocpp_backbone`)
        found = {a.get("name") for a in info.get("adapters") or []}
        for a in params.get("adapters") or []:
            if a.get("name") not in found:
                where = info.get("adapters_dir") or "the adapters folder"
                raise js.ParamsError("adapters", f"adapter {a.get('name')!r} is not in {where}"
                                                 + ("" if found else " (no adapters found there)"))
        if on_audiocpp and not backbones[choice].get("present") and params.get("adapters"):
            audiocpp = self._engines.get(AUDIOCPP_KEY)
            fit_fn = getattr(audiocpp, "yue2_adapters_fit", None)
            if callable(fit_fn):
                offered = {a["name"]: a for a in (info.get("adapters") or []) if a.get("name")}
                ok, fit_why = fit_fn(params.get("adapters") or [], offered=offered)
                if not ok:
                    raise js.ParamsError("adapters", fit_why or "audio.cpp takes at most one AR and one NAR adapter")

    # -- the report a peer gets (ADR-054 S1) ---------------------------------------------------

    def _step_state(self, step: str, statuses: Mapping[str, EngineStatus],
                    judge_configured: bool) -> Tuple[bool, Optional[str]]:
        """`(available, engine state word or None)` of one shared step on this node."""
        key = STEP_ENGINES.get(step)
        if key is not None:
            st = statuses.get(key) or self.engine_status(key)
            if key == js.ENGINE_ACESTEP and st.engine_id == "audio.cpp":
                # ACE-Step peer steps run on acestep.cpp only.
                st = self._safe(self._probe_of(key), key)
            ok = st.available
            if ok and key == js.ENGINE_YUE2 and st.engine_id == "audio.cpp":
                if step == "yue2.transcribe":
                    ok = self._cover_on_audiocpp_problem(js.YUE2_STOCK) is None
                elif step == "yue2.tokenize":
                    ok = self._same_style_on_audiocpp_problem(js.YUE2_STOCK) is None
            elif ok and step == "yue2.transcribe":
                ok = self._yue2_transcriber_problem() is None
            elif ok and step == "yue2.tokenize":
                ok = self._yue2_tokenizer_problem() is None
            return ok, st.state
        if step == "describe":
            return self.describer_status()["status"] == SUPPORTED, None
        if step == "judge":
            return bool(judge_configured), None
        return False, None

    def peer_report(self, steps: Any, adapters: Any = (), *, judge_configured: bool = False) -> Dict[str, Any]:
        """What a peer may see of this node's music (ADR-054 D1, D3), built from a whitelist:
        `{steps: {step: {status, state?}}, adapters: [{name, kind, note?}]}`. `steps` and
        `adapters` are the owner's shared lists (firewall `music`). No path, PID, port, alias or
        card holder: `form_info()` and `status()` never go into it whole."""
        shared = {s for s in (steps or ()) if s in MUSIC_STEPS}
        statuses = self.engine_statuses()
        out_steps: Dict[str, Dict[str, Any]] = {}
        for step in MUSIC_STEPS:
            if step not in shared:
                out_steps[step] = {"status": NOT_SHARED}
                continue
            ok, state = self._step_state(step, statuses, judge_configured)
            entry: Dict[str, Any] = {"status": SHARED if ok else UNAVAILABLE}
            if state in ENGINE_STATES:
                entry["state"] = state
            out_steps[step] = entry
        out_adapters = []
        if any(out_steps[s]["status"] == SHARED for s, k in STEP_ENGINES.items() if k == js.ENGINE_YUE2):
            granted = {a for a in (adapters or ()) if isinstance(a, str)}
            info = self._form_info(js.ENGINE_YUE2)
            note = info.get("adapter_note")
            # Only an adapter both granted and found: a missing one reads as an unshared one.
            for a in info.get("adapters") or []:
                name = a.get("name") if isinstance(a, Mapping) else None
                if name in granted and _plain_name(name):
                    item = {"name": name, "kind": str(a.get("kind") or "other")}
                    if item["kind"] == "voice" and isinstance(note, str):
                        item["note"] = note
                    out_adapters.append(item)
        return {"steps": out_steps, "adapters": out_adapters}

    # -- the report --------------------------------------------------------------------

    def _engine_limits(self, key: str) -> Dict[str, Any]:
        dmin, dmax, ddefault = js.DURATION_LIMITS[key]
        out: Dict[str, Any] = {"duration_s": {"min": dmin, "max": dmax, "default": ddefault}}
        if key == js.ENGINE_ACESTEP:
            out.update({"dit_model": js.FROM_TEXT_DIT_MODEL, "dit_quant": js.FROM_TEXT_DIT_QUANT,
                        "inference_steps": js.FROM_TEXT_INFERENCE_STEPS, "synth_batch": "variants in one request"})
            # A song from text that audio.cpp runs (`acestep_runs_on_by_job`) is run by that server at the package's
            # chosen precision, one variant per request: the limits say what this node does, not acestep.cpp's.
            chosen = getattr(self._engines.get(AUDIOCPP_KEY), "ace_step_precision", None)
            if self._engines and callable(chosen) and self.acestep_audiocpp_problem(js.GENERATE_FROM_TEXT) is None:
                try:
                    out["dit_quant"] = chosen().precision.upper()
                    out["synth_batch"] = "1 per variant, seed + variant index"
                except Exception:
                    logger.warning("music: reading audio.cpp's ACE-Step precision for the limits failed", exc_info=True)
        elif key == js.ENGINE_ACEMUSIC:
            from . import audiocpp as ac   # audiocpp imports this module
            chosen = getattr(self._engines.get(AUDIOCPP_KEY), "ace_music_precision", None)
            package = chosen().package if callable(chosen) else ac.ACE_MUSIC_PACKAGE
            out.update({"model": ac.ACE_MUSIC_NAME, "package": package.as_posix(),
                        "inference_steps": ac.ACE_MUSIC_INFERENCE_STEPS, "sampler": ac.ACE_MUSIC_SAMPLER,
                        "synth_batch": "1 per variant, seed + variant index", "job_types": [js.GENERATE_FROM_TEXT]})
        else:
            out.update({
                "duration_is_cap": True,
                "backbones": list(js.YUE2_BACKBONES), "backbone_default": js.YUE2_BACKBONE_DEFAULT,
                "audiocpp_backbones": list(js.YUE2_AUDIOCPP_BACKBONES),
                "cot": list(js.YUE2_COT_MODES), "cot_default": js.YUE2_COT_DEFAULT,
                "steps": js.YUE2_STEPS,
                "adapters_max": js.YUE2_ADAPTERS_MAX,
                "adapter_scale": {"min": js.YUE2_ADAPTER_SCALE_MIN, "max": js.YUE2_ADAPTER_SCALE_MAX,
                                  "music_default": js.YUE2_ADAPTER_MUSIC_DEFAULT,
                                  "sound_default": js.YUE2_ADAPTER_SOUND_DEFAULT},
                "synth_batch": "1 per variant, seed and lm_seed + variant index",
                "short_cap_estimate": {"seconds_per_line": js.YUE2_SECONDS_PER_LINE, "intro_s": js.YUE2_INTRO_S},
                "meaning": (
                    "duration_s is a cap, not a length: YuE2 sings until the text ends or the cap comes, "
                    "whichever is first. When the cap comes first the song is cut off and the lines past it are "
                    "never sung. short_cap_estimate is how long the text needs: intro_s plus seconds_per_line for "
                    "each sung line (not the section tags), a figure that may run long. Use it to pick a cap "
                    "that is NOT below the text: a text of 16 sung lines needs about intro_s + 16 x "
                    "seconds_per_line, and a duration_s under that loses the end. It is no minimum number of "
                    "lines. A cap above what the text needs costs nothing, the song ends with the text. "
                    "music_propose_job warns when the lyrics need more than the cap."),
            })
        return out

    def report(self) -> Dict[str, Any]:
        """The `mp.capabilities/1` report."""
        statuses = self.engine_statuses()
        effective_default, configured_default, fallback_reason = self.resolve_default_engine(statuses)
        default = statuses.get(effective_default) or self.engine_status(effective_default)
        from_text = self._from_text_any(statuses, default_key=effective_default)
        features = copy.deepcopy(_FEATURES)
        features["text2music"] = dict(from_text)
        features.update(self.song_features(statuses, default_engine=configured_default))
        engines: Dict[str, Any] = {}
        for k, st in statuses.items():
            engines[k] = {
                **st.as_dict(),
                "key": k,
                "default": k == effective_default,
                "configured_default": k == configured_default,
                "limits": self._engine_limits(k),
                **_engine_licence_info(k),
                **self._form_info(k),
                **self._install_info(k),
                **({"runs_on_by_job": self.acestep_runs_on_by_job()} if k == js.ENGINE_ACESTEP and self._engines else {}),
                **(self.yue2_runs_on() if k == js.ENGINE_YUE2 and self._engines else {}),
            }
        vocal_separator_entry: Optional[Dict[str, Any]] = None
        if self._vocal_separator is not None:
            vs_st = self._vocal_separator_status()
            vs_info: Dict[str, Any] = {}
            info_fn = getattr(self._vocal_separator, "install_info", None)
            if callable(info_fn):
                try:
                    vs_info = {"install": dict(info_fn())}
                except Exception:
                    logger.warning("music: reading the vocal_separator install info failed", exc_info=True)
            vocal_separator_entry = {
                **vs_st.as_dict(),
                "key": "vocal_separator",
                "default": False,
                "configured_default": False,
                "licence": {"key": "mit", "non_commercial": False},
                **vs_info,
            }
        # audio.cpp (ADR-058): its state beside the song engines; `engines` keeps the engines a job can name
        # (`acemusic` runs on audio.cpp). `separate_vocals` runs on it when it can (`job_types.separate_vocals.engine`).
        audiocpp_entry: Optional[Dict[str, Any]] = None
        audiocpp = self._engines.get(AUDIOCPP_KEY)
        if audiocpp is not None:
            ac_st = self._safe(audiocpp.status if hasattr(audiocpp, "status") else audiocpp, AUDIOCPP_KEY)
            audiocpp_entry = {**ac_st.as_dict(), "key": AUDIOCPP_KEY, "default": False, "configured_default": False,
                              "licence": {"key": "apache-2.0", "non_commercial": False},
                              **self._install_info(AUDIOCPP_KEY), **self._audiocpp_packages(audiocpp)}
        dmin, dmax, ddefault = js.DURATION_LIMITS[effective_default]
        actions = self.action_statuses(self.acestep_status_for("edit") if self._engines else statuses.get(js.ENGINE_ACESTEP))
        job_types = {t: dict(from_text) if t == js.GENERATE_FROM_TEXT
                     else self._edit_status(None, actions) if t == "edit"
                     else self.song_type_status(t, statuses=statuses) if t in js.SONG_TYPES else self.job_type_status(t)
                     for t in js.JOB_TYPES}
        return {
            "schema": js.CAPABILITIES,
            "backend": {"id": BACKEND_ID, "connected": True, "simulated": False},
            "engine": default.as_dict(),
            "engines": engines,
            **({"vocal_separator": vocal_separator_entry} if vocal_separator_entry is not None else {}),
            **({AUDIOCPP_KEY: audiocpp_entry} if audiocpp_entry is not None else {}),
            "default_engine": effective_default,
            "configured_default_engine": configured_default,
            "default_engine_fallback_reason": fallback_reason,
            "engine_choice_rules": self.engine_choice_rules(statuses.get(js.ENGINE_YUE2)),
            "job_types": job_types,
            "actions": actions,
            "limits": {
                "max_region_s": re_.MAX_REGION_S,
                "max_track_s": max(js.DURATION_MAX_S, js.YUE2_DURATION_MAX_S),
                "takes_per_job": re_.TAKES_PER_JOB,
                "edit": {
                    "actions": list(re_.BUILT_ACTIONS),
                    "takes": {a: re_.takes_for(a) for a in re_.BUILT_ACTIONS},
                    "max_region_s": re_.MAX_REGION_S, "max_allowed_s": re_.MAX_ALLOWED_S,
                    "fix_seam_window_s": re_.FIX_SEAM_WINDOW_S,
                    "crossfade_ms": {"min": re_.CROSSFADE_MS_MIN, "max": re_.CROSSFADE_MS_MAX,
                                     "default": re_.CROSSFADE_MS_DEFAULT, "chosen": False},
                    "coherence_linear_min": re_.COHERENCE_LINEAR_MIN,
                    "cut_with_shift_near_end_s": re_.NEAR_END_S,
                    "engine_grid_hz": re_.GRID_HZ,
                    "zones": "region = intent; allowed_zone (what the engine may rework, null = region; fix_seam: at "
                             f"least {re_.FIX_SEAM_WINDOW_S:g} s); splice_bounds (where the take joins, null = allowed)",
                },
                "generate_from_text": {
                    "variants": {"min": js.VARIANTS_MIN, "max": js.VARIANTS_MAX, "default": js.VARIANTS_DEFAULT},
                    "duration_s": {"min": dmin, "max": dmax, "default": ddefault},
                    "seed": {"min": js.SEED_MIN, "max": js.SEED_MAX, "null": "the runner draws one"},
                    "engine": effective_default,
                    "engine_choices": list(js.FROM_TEXT_ENGINES),
                    "engines": {k: self._engine_limits(k) for k in js.FROM_TEXT_ENGINES},
                    "engine_output": js.ENGINE_OUTPUT_FORMAT,
                    "library_format": js.LIBRARY_FORMAT,
                },
                "song": {
                    "engines": {t: list(js.song_engines_offered(t)) for t in js.SONG_TYPES},
                    # A type ACE-Step was withdrawn from keeps YuE2 as its default whatever the setting says.
                    "default_engine": {t: (effective_default if effective_default in js.song_engines_offered(t)
                                           else js.SONG_DEFAULT_ENGINE[t]) for t in js.SONG_TYPES},
                    "lyrics_modes": {t: list(js.SONG_LYRICS_MODES[t]) for t in js.SONG_TYPES},
                    "relations": dict(js.SONG_RELATIONS),
                    "keep": list(js.KEEP_KEYS),
                    "variants": {"min": js.VARIANTS_MIN, "max": js.VARIANTS_MAX, "default": js.VARIANTS_DEFAULT},
                    "duration_s": {k: {"min": v[0], "max": v[1]} for k, v in js.DURATION_LIMITS.items()},
                    "cover_strength": {"min": 0.0, "max": 1.0, "default": js.COVER_STRENGTH_DEFAULT},
                    "cover_length": "the source's length on both engines: acestep.cpp takes it from the source, "
                                    "yue2.cpp is asked for it (duration and semantic min_tokens); QA mode same",
                    "cover_source_s": {js.ENGINE_ACESTEP: {"min": js.ACESTEP_COVER_MIN_S, "max": js.DURATION_MAX_S},
                                       js.ENGINE_YUE2: {"min": js.YUE2_COVER_MIN_S, "max": js.yue2_cover_door_max_s(0),
                                                        "note": "with no text; the context is shared with the score "
                                                                "and the lyrics, so a long text shortens it"}},
                    "reference_audio_max_s": js.REFERENCE_AUDIO_MAX_S,
                    "cover_cot_default": js.COVER_COT_DEFAULT,
                },
            },
            "qa": {"tool": "ffmpeg", "fields": list(QA_FIELDS),
                   "field_status": {k: dict(v) for k, v in QA_FIELD_STATUS.items()}, "advisory": list(QA_ADVISORY),
                   "status": SUPPORTED,
                   "reason": "stage 1 is built for takes the runner makes (qa.py): one ffmpeg pass fills qa (mp.qa/1) and "
                             "qa_report; the seam fields are measured on region-edit takes (advisory); loudness delta is planned "
                             "and null; lyrics WER is not in take.qa (null there) but is measured in mp.qc/1 (qc.py), "
                             "advisory; QA flags a take and never rejects it",
                   "gates": {"names": ["length", "clipping", "true_peak", "silence"], "thresholds": dict(QA_THRESHOLDS),
                             "advisory_only": ["seams", "lyrics_wer"]}},
            "features": features,
            "take_decisions": {
                "actions": ["keep", "discard", "none_of_these"],
                "discard_needs_reason": True,
                "failure_classes": [{"id": c, "meaning": js.FAILURE_CLASS_MEANINGS[c]} for c in js.FAILURE_CLASSES],
                "max_reason_text": js.MAX_REASON_TEXT,
            },
        }


def _plain_name(name: Any) -> bool:
    """An adapter name fit for the wire: a short string with no path separator."""
    return (isinstance(name, str) and 0 < len(name) <= _ADAPTER_NAME_MAX
            and "/" not in name and "\\" not in name and ":" not in name)


def normalize_peer_report(payload: Any) -> Dict[str, Any]:
    """A peer's `peer_report` as this node keeps it: known steps and words only, so whatever
    else the owner's node sent never reaches the UI. A step missing or unreadable is
    `not_shared`; a newer node's unknown step is dropped."""
    payload = payload if isinstance(payload, Mapping) else {}
    raw_steps = payload.get("steps") if isinstance(payload.get("steps"), Mapping) else {}
    steps: Dict[str, Dict[str, Any]] = {}
    for step in MUSIC_STEPS:
        raw = raw_steps.get(step)
        status = raw.get("status") if isinstance(raw, Mapping) else None
        if status not in PEER_STEP_STATUSES:
            status = NOT_SHARED
        entry: Dict[str, Any] = {"status": status}
        if status != NOT_SHARED and raw.get("state") in ENGINE_STATES:
            entry["state"] = raw["state"]
        steps[step] = entry
    adapters = []
    raw_adapters = payload.get("adapters") if isinstance(payload.get("adapters"), list) else []
    for a in raw_adapters:
        if not isinstance(a, Mapping) or not _plain_name(a.get("name")):
            continue
        item = {"name": a["name"], "kind": a.get("kind") if a.get("kind") in ("voice", "instrumental", "other")
                else "other"}
        if isinstance(a.get("note"), str) and a["note"].strip():
            item["note"] = a["note"][:_NOTE_MAX]
        adapters.append(item)
    return {"steps": steps, "adapters": adapters}


def merge_peer_reports(report: Mapping[str, Any], peers: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """The local report with its `compute_sources`: this node's own engines first (`local`, the
    engine keys its report shows available; their details stay in `engines`), then each peer's kept
    report as a `remote_node` source (ADR-054 D1: the job's `compute: {kind: "remote_node", node_id}`),
    sorted by node id. `peers` maps a node id to its normalized report, with the peer's `name` when known."""
    out = dict(report)
    engines = report.get("engines") if isinstance(report.get("engines"), Mapping) else {}
    sources: list = [{"kind": LOCAL, "engines": sorted(k for k, e in engines.items()
                                                       if isinstance(e, Mapping) and e.get("available"))}]
    for node_id in sorted(peers):
        peer = normalize_peer_report(peers[node_id])
        name = peers[node_id].get("name") if isinstance(peers[node_id], Mapping) else None
        sources.append({"kind": REMOTE_NODE, "node_id": node_id,
                        "name": name if isinstance(name, str) and name.strip() else None, **peer})
    out["compute_sources"] = sources
    return out
