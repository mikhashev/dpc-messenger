"""The `local_api` front door of the music library (ADR-051 D11).

`MusicCommandsMixin` is mixed into `CoreService`; `local_api` dispatches a command by
`getattr(core_service, command)`, so each `async def` here is one command, and each
must also be in `local_api.ALLOWED_COMMANDS`. The agent door (`music_*` tools) will
call the same `MusicLibrary` methods; the job commands (propose, keep, discard, ...) have no
agent tool (ADR-051 Q1: agents get no keep/discard).

Every answer is `{"status": "ok", ...}` or `{"status": "error", "code", "message"}`.

The mixin needs `self.settings` (a `Settings`); the library lives under
`settings.dpc_home_dir / "music"`. The poll interval is `[music] poll_interval_s`
(`DPC_MUSIC_POLL_INTERVAL_S`), read with a default so `settings.py` is unchanged.
Likewise the LRCLIB lookup of the lyrics chain is `[music] lrclib_enabled`
(`DPC_MUSIC_LRCLIB_ENABLED`, default `true`), read on every lookup; even when on, only
the explicit `lookup_music_lyrics_lrclib` sends a request.

**Transcribe** (`transcribe_music_lyrics`, the person's "Transcribe" click) reaches DPC's
existing transcription the way a voice message does, with the same provider choice:

- the voice provider in `providers.json` (`voice_provider`, `llm_manager.voice_provider`)
  when it names a loaded provider; without one, the first `local_whisper` provider when
  `[local_transcription] enabled` (default on);
- a `local_whisper` provider is called as `provider.transcribe(path, release_if_loaded_here=True)`, the call
  `service.transcribe_audio` and the agent's `transcribe_audio_file` make: the provider
  loads its own model under its own lock, and its result carries Whisper's segment
  timestamps (`return_timestamps=True`, a9e2c8c3). When `[local_transcription] max_duration_seconds`
  is set (> 0), tracks are checked by probed duration instead of file size (0 = unlimited);
  when empty/unset, the legacy `[local_transcription] max_file_size_mb` (default 25) cap
  applies. A model
  that is not downloaded yet raises the same download-consent dialog
  (`model_download_service.maybe_emit_required`) and the click answers
  `model_not_downloaded`. A local failure is reported, not retried elsewhere: the
  voice path's OpenAI and peer fallbacks would send a whole song off this machine
  without the person having picked that provider;
- any other choice (an OpenAI-compatible or `remote:` voice provider, or no local
  Whisper) goes through `service.transcribe_audio(file_path=...)` itself, with its own
  limits (`[voice_messages] max_size_mb`, default 10) and fallbacks. That path answers
  text only, so the lyrics come back unsynced (`synced: false`).

Whisper is an in-process model, not a local engine, so the ADR-044 card queue does not
gate it; the provider's lock and its CUDA out-of-memory message are the gates it has.

**Unload after the run** (Mike, 2026-11-20): the person picks CPU or GPU in the provider's
`device`; whichever it is, a Transcribe run that loaded the model unloads it when the run
ends, with success or an error (`provider.transcribe(..., release_if_loaded_here=True)`,
which decides "loaded here" under its own lock and then calls `unload_if_idle()`: on CUDA the weights go to the
CPU, are dropped and `torch.cuda.empty_cache()` frees the ~3 GB; on CPU the pipeline is
dropped; on MLX mlx_whisper's cached model is dropped). A model that was already loaded
when the run started (voice auto-transcribe keeps it warm; `[local_transcription]
idle_unload_s` frees it later) stays loaded, and so does one
another transcription is using at that moment: the provider counts its running
transcriptions under its load lock and refuses the unload while any is running.

**The lyrics transcriber** (`[music] lyrics_transcriber`, `whisper` by default; Mike's call, team chat 850-858,
2026-12-19): `whisper` is the path above. `qwen3_asr` and `gigaam_asr` run on audio.cpp
(`_music_transcribe_on_audiocpp`): the track's vocals are separated first by Mel-Band RoFormer, as `separate_vocals`
runs it, and the vocal stem is recognised by that model, all in one use of audio.cpp's lease `music:audiocpp`; the
lines take their times from the model's segments (`lyrics.segments_from_audiocpp`). The key is read at every
Transcribe and governs only the player's lyrics. When the server or a package is missing, Transcribe answers
`transcription_unavailable`, naming what is missing and saying where to download it or that Whisper can be chosen;
Whisper never starts behind the person's back. The default becomes `qwen3_asr` when DPC installs the audio.cpp server
itself.

**The track stream** (`get_music_stream_info`, ADR-051 N8 decided as option (i), D28):
`start_music_stream` opens `music/stream.py`'s loopback listener on `[music] stream_port`
(default 9996), which serves a library track's bytes by `track_id` with HTTP `Range`, a
per-process token and an `Origin` allowlist. The command hands the UI `{base_url, token, ranges_linux}`.

**The engines and the runner** (ADR-051 D30, D35; SPEC §12 decisions 31-34, 40): two
supervisors, `music/yue2.py` for yue2.cpp, the default engine (Mike #198; settings
`[music] yue2_binary`, `yue2_models_dir`, `yue2_backbone`, `yue2_port`, `yue2_idle_stop_s`,
`yue2_adapters_dir`, `yue2_device`, `yue2_max_seq`), and `music/acestep.py` for acestep.cpp
(`acestep_binary`, `acestep_models_dir`, `acestep_port`, `acestep_idle_stop_s`,
`acestep_device`), held by `music/engines.py` (`MusicEngines`), which keeps one music engine
on the card at a time. Their `status()` are the job store's engine probes, so the
capabilities report the real state and a `generate_from_text` job is queued only when the
engine it names is installed. `music/runner.py` runs queued jobs one at a time;
`start_music_jobs` starts it at service start (resuming queued jobs) and `stop_music_jobs`
stops it and both servers at shutdown. Each change the runner makes is broadcast as
`music_job_updated` `{job}`, and each engine state change as `music_engine_status`
`{engine}` (with `engine.key`); `get_music_job` answers the same state for a UI that polls.
The engine commands (`get_music_engine_status`, `start_music_engine`, `stop_music_engine`)
take an optional `engine` (`yue2` or `acestep`); without it they act on the default engine,
yue2 (before 2026-11-21 there was only acestep, and a call without `engine` meant it).
The person's own changes (propose, cancel, keep, discard, none of these) are broadcast the
same way, so a second window sees them.

**Lossy export** (`music/export.py`, Mike #210 and #171; the design is CC's proposal [P]); presets
`mp3-v0` (default), `mp3-320` and `opus-160` (Opus 160 kbps in an Ogg `.opus` file for messengers):
`export_music_track {track_id, preset?, limit_true_peak?}`, `export_music_playlist {playlist_id, preset?,
limit_true_peak?}` (`limit_true_peak` defaults to true, the -1 dBTP limit Mike decided to keep; false makes
a separate, unlimited export) and
`get_music_export_info {track_id?}` and `delete_music_export {export_id | path}`. The source file is always the library's own path for the
track id; the UI never sends a path. The root is `[music] export_dir`
(`DPC_MUSIC_EXPORT_DIR`), by default `<DPC home>/exports/music`, outside every watched folder;
`get_music_export_info` says when a chosen root is inside one. A finished single export is
broadcast as `music_export_done {track_id, path}`, a playlist as `{playlist_id, path}` (the
folder). Every change to what the library lists is also broadcast, coalesced to at most one
per `DEFAULT_CHANGE_DELAY_S` window, as `music_library_changed {version, reasons, track_ids,
track_ids_truncated}`; the UI re-reads on it instead of polling. The take's measured true peak (`loudness.true_peak_dbtp`) decides whether the -1 dBTP
limiter runs; its sidecar and stored lyrics go into the file's tags (ID3 in an MP3, Vorbis comments in an Opus).
**For the agent tools** (music tools part 1, 2026-11-24; the tools call these on `CoreService`, they
are not on the UI door, except that `propose_music_job` and `cancel_music_job` take an optional
`requested_by`): `propose_music_job(..., requested_by={kind: "agent", agent_id, conversation_id?,
turn_id?})` records who asked and applies the limits `[music] agent_queue_max` (default 2) and
`turn_jobs_max` (default 1), read on every call with those defaults, so `settings.py` is unchanged;
`cancel_music_job(job_id, requested_by=...)` lets an agent cancel only its own job (`not_your_job`);
`cancel_music_jobs_of_turn(turn_id)` cancels a stopped turn's still-queued jobs; `get_music_take(take_id)`
resolves a take to its file path and facts without the job's request. A caller that sends no
`requested_by` is the person.
"Stop X" on a job waiting for the card is the existing `stop_local_engine` command with the
holder's alias from `job.card_wait.holders`; nothing here stops another engine.

**The describer of a same-style song** (`music/describe.py`, Mike 2026-11-26 option 3 "both"): the audio alias
`[music] describe_alias` names (`DPC_MUSIC_DESCRIBE_ALIAS`; `auto`, the default, runs it on audio.cpp's Music Flamingo
2601 when the server and the package are here and usable, else `music_flamingo` when that alias is a loaded provider,
the report saying why audio.cpp was not used; `none` turns it off; `audiocpp` is strictly audio.cpp: when it cannot run
the describer is off with the reason, no fallback to a llama-server alias behind the person's back; any other word is
that alias) describes a source for Same style. `describe_music_track {track_id, refresh?}` is the
form's "Describe source": it decodes the track's file, asks the describer once (or answers the description kept for
the same audio hash, unless `refresh`), keeps it by the hash and answers `{description, suggestion}` (the style line
and the Keep values the form fills, for the person to edit before Create). A same-style job on yue2.cpp asks the same
function through the runner and reuses that kept description. Never a rank: it describes.

**Lyrics preparation** (`prepare_music_lyrics {text, language?, choices?, engine?}`, music/lyrics_prep.py): read-only,
changes nothing, stores nothing. It answers `{report}`: syllables per line, a meter check per section, the
audit of the author's U+0301 marks, the stress status of every Russian word, the marked text, and the two
`records` the Create form puts in `params.lyrics_prep` (the one for the plain text, the one for the marked text
when the engine takes marks). The Russian stress dictionary is read from
`<model files folder>/lyrics/stress/ru/forms.sqlite` (`[local_engines] model_files_dir`, default `<DPC home>/models`);
without it the answer says `dictionary.state: "missing"` and the meter and audit still work.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import math
import os
import re
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse
from urllib.request import url2pathname

from ..local_api import slow_command
from . import job_schemas as js
from .acestep import AceStepServer, read_config
from . import audiocpp as ac
from .audiocpp import KEY as AUDIOCPP_KEY, AudioCppServer, read_config as read_audiocpp_config
from .comments import ORIGINAL_VERSION_ID, MusicComments
from .capabilities import EngineStatus, MusicCapabilities, merge_peer_reports
from .engine_base import MusicEngineError
from .engines import MusicEngines
from .export import (
    DEFAULT_PRESET, PRESETS, ExportError, ExportSource, MusicExporter, SkippedTrack, default_export_root,
    read_take_sidecar,
)
from .jobs import DEFAULT_AGENT_QUEUE_MAX, DEFAULT_TURN_JOBS_MAX, MusicJobError, MusicJobStore, _now as mp_now
from .library import DEFAULT_POLL_INTERVAL_S, MusicLibrary, MusicLibraryError
from .loudness import LoudnessError, measure_loudness, track_loudness
from .qa import qa_summary
from .lineage import LineageError, build_lineage, write_lineage_files
from .store import music_dir_of
from .lyrics import (
    DEFAULT_LYRICS_TRANSCRIBER, LYRICS_TRANSCRIBERS, MusicLyrics, segments_from_audiocpp, words_from_audiocpp,
)
from . import lyrics_align
from . import lyrics_prep
from . import vocal_language
from . import provenance as mp_provenance
from .peaks import PeaksError, get_peak_window, get_peaks
from .spectrogram import check_window, get_spectrogram, grid_report, load_grid
from .runner import MusicJobRunner
from . import describe as mp_describe
from .stream import DEFAULT_STREAM_PORT, MusicStreamServer
from .vocal_separator import VocalSeparator, read_config as read_vocal_separator_config
from .yue2 import Yue2Server, read_config as read_yue2_config, scan_adapters

LOCAL_WHISPER_TYPE = "local_whisper"
# The rate audio.cpp's speech-recognition models take (docs/models/qwen3_asr.md and gigaam_asr.md: 16 kHz mono WAV).
ASR_RATE = 16000
# The languages GigaAM v4 hears (Russian and English); another one goes to Whisper for Align and same-style.
GIGAAM_LANGUAGES = frozenset({"ru", "en"})
# What a record carries when no language is told (`unknown`, a detector's `auto`, ISO 639's `und`, `mul`, `zxx`, `xx`).
NO_LANGUAGE = frozenset({"unknown", "auto", "und", "mul", "zxx", "xx", "none"})


def _primary_language(language: Any) -> Optional[str]:
    """A language as its lower-case primary code (`ru-RU` and `RU` -> `ru`, `rus` -> `ru`), or None when none is
    named (not a string, empty or blank, or a word that says no language is known: `NO_LANGUAGE`)."""
    if not isinstance(language, str):
        return None
    primary = re.split(r"[-_]", language.strip().lower(), maxsplit=1)[0]
    if primary in NO_LANGUAGE:
        return None
    return vocal_language.code_of(language) or primary or None
DEFAULT_LOCAL_TRANSCRIPTION_MAX_MB = 25


def _positive_finite_seconds(value: Any) -> Optional[float]:
    """Return `value` as a finite float > 0 (never bool), else None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _non_negative_finite_number(value: Any) -> Optional[float]:
    """Return `value` as a finite float >= 0 (never bool), else None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return (0.0 if number == 0 else number) if math.isfinite(number) and number >= 0 else None


def read_local_transcription_max_duration_seconds(settings: Any) -> Optional[float]:
    """Read `[local_transcription] max_duration_seconds` from `settings`, returning None when
    unset, missing, mocked with a non-numeric return value, or invalid."""
    getter = getattr(settings, "get_local_transcription_max_duration_seconds", None)
    if not callable(getter):
        return None
    try:
        raw = getter()
    except Exception:
        logger.warning("transcription: reading max_duration_seconds failed; falling back to max_file_size_mb")
        return None
    if raw is None or not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    return _non_negative_finite_number(raw)


def read_local_transcription_max_file_size_mb(
    settings: Any, default: int = DEFAULT_LOCAL_TRANSCRIPTION_MAX_MB
) -> float:
    """Read the deprecated `[local_transcription] max_file_size_mb` cap from `settings`."""
    getter = getattr(settings, "get_local_transcription_max_file_size_mb", None)
    if callable(getter):
        try:
            raw = getter()
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                parsed = _non_negative_finite_number(raw)
                if parsed is not None:
                    return parsed
        except Exception:
            logger.warning("transcription: reading max_file_size_mb failed; using %s", default)
    return float(default)


def probe_audio_duration_seconds(path: Path) -> Optional[float]:
    """Probe audio duration in seconds without touching `whisper_provider.audio_seconds` more than
    once, falling back to pure-Python FLAC STREAMINFO / WAV headers when ffprobe and soundfile
    cannot read the file."""
    from ..providers import whisper_provider as wp
    from .identity import read_flac_streaminfo

    duration = _positive_finite_seconds(wp.audio_seconds(str(path)))
    if duration is not None:
        return duration
    try:
        flac = read_flac_streaminfo(path)
        if flac is not None:
            duration = _positive_finite_seconds(flac.duration_s)
            if duration is not None:
                return duration
    except Exception:
        pass
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate > 0 and frames > 0:
                    return _positive_finite_seconds(frames / rate)
        except Exception:
            pass
    return None


def evaluate_local_transcription_limit(
    settings: Any,
    path: Path,
    size_mb: float,
    *,
    declared_s: Any = None,
    respect_size_limit: bool = True,
) -> Dict[str, Any]:
    """Decide whether `path` fits the local Whisper limit configured on `settings`.

    When `[local_transcription] max_duration_seconds` is set:
    - `0`: unlimited (no file-size or duration gate).
    - `> 0`: compares probed duration (falling back to `declared_s` if unprobeable) against the
      duration cap; falls back to legacy `max_file_size_mb` only if duration cannot be determined
      and `respect_size_limit` is true.
    When unset/empty/invalid: applies the legacy `max_file_size_mb` (default 25 MB) check unless
    `respect_size_limit` is false (alignment paths bypass the 25 MB cloud-API ceiling while still
    enforcing an explicit positive `max_duration_seconds`)."""
    max_duration_s = read_local_transcription_max_duration_seconds(settings)
    probed_once = False
    probed_s: Optional[float] = None

    if max_duration_s is not None:
        if max_duration_s == 0:
            return {
                "allowed": True,
                "mode": "unlimited",
                "probed_once": False,
                "probed_s": None,
                "duration_s": None,
                "limit": 0.0,
                "code": None,
                "message": None,
            }
        probed_once = True
        probed_s = probe_audio_duration_seconds(path)
        effective_s = probed_s if probed_s is not None else _positive_finite_seconds(declared_s)
        if effective_s is not None:
            if effective_s > max_duration_s:
                return {
                    "allowed": False,
                    "mode": "duration",
                    "probed_once": True,
                    "probed_s": probed_s,
                    "duration_s": effective_s,
                    "limit": max_duration_s,
                    "code": "too_long",
                    "message": (
                        f"the track is {round(effective_s, 1):g} s, over the local transcription "
                        f"limit of {max_duration_s:g} s ([local_transcription] max_duration_seconds)"
                    ),
                }
            return {
                "allowed": True,
                "mode": "duration",
                "probed_once": True,
                "probed_s": probed_s,
                "duration_s": effective_s,
                "limit": max_duration_s,
                "code": None,
                "message": None,
            }
        if not respect_size_limit:
            return {
                "allowed": True,
                "mode": "duration",
                "probed_once": True,
                "probed_s": None,
                "duration_s": None,
                "limit": max_duration_s,
                "code": None,
                "message": None,
            }
        logger.warning(
            "Could not probe audio duration for %s; falling back to [local_transcription] max_file_size_mb",
            path,
        )

    if not respect_size_limit:
        return {
            "allowed": True,
            "mode": "size_limit_bypassed",
            "probed_once": False,
            "probed_s": None,
            "duration_s": None,
            "limit": None,
            "code": None,
            "message": None,
        }

    limit_mb = read_local_transcription_max_file_size_mb(settings)
    if size_mb > limit_mb:
        return {
            "allowed": False,
            "mode": "file_size",
            "probed_once": probed_once,
            "probed_s": probed_s,
            "duration_s": None,
            "limit": limit_mb,
            "code": "too_large",
            "message": (
                f"the file is {size_mb:.1f} MB, over the local transcription limit of {limit_mb:g} MB "
                f"([local_transcription] max_file_size_mb)"
            ),
        }
    return {
        "allowed": True,
        "mode": "file_size",
        "probed_once": probed_once,
        "probed_s": probed_s,
        "duration_s": None,
        "limit": limit_mb,
        "code": None,
        "message": None,
    }

logger = logging.getLogger(__name__)

DEFAULT_LRCLIB_ENABLED = True
# The longest lyrics `prepare_music_lyrics` takes (a long song is a few thousand characters).
MAX_PREP_TEXT_CHARS = 50000
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off", "")


def _error(exc: Exception) -> Dict[str, Any]:
    if isinstance(exc, MusicLibraryError):
        return {"status": "error", "code": exc.code, "message": exc.message}
    if isinstance(exc, MusicJobError):
        return {"status": "error", "code": exc.code, "message": exc.message, "field": exc.field}
    if isinstance(exc, MusicEngineError):
        return {"status": "error", "code": exc.code, "message": exc.message}
    if isinstance(exc, ExportError):
        return {"status": "error", "code": exc.code, "message": exc.message}
    logger.exception("music command failed")
    return {"status": "error", "code": "internal", "message": str(exc)}


def _card_busy_for_a_description(refusal: Exception) -> str:
    """`card_busy`'s words for a description the card was not borrowed for: the refusal, and what to do instead.
    The Music Player's describe waits for the card outside the turn, and the description it keeps is read here at
    once, with no card."""
    return (f"the card was not borrowed from this turn's model for the description: {refusal}. Ask the person to "
            "describe it from the Music Player, which waits for the card, and the description it keeps returns here "
            "at once; or ask for it again in a later turn")


_UNSET: Any = object()


def _bad(code: str, field: str, what: str) -> MusicJobError:
    return MusicJobError(code, f"{field} must be {what}", field=field)


def _need_str(value: Any, field: str, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _bad(code, field, "a non-empty string")
    return value


def _opt_flag(value: Any, field: str, default: bool) -> bool:
    """An optional boolean command parameter (`default` when it is absent or null); anything but a
    JSON boolean is `invalid_params`."""
    if value is None:
        return default
    if not isinstance(value, bool):
        raise MusicLibraryError("invalid_params", f"{field} must be true or false")
    return value


def _opt_str(value: Any, field: str, code: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _bad(code, field, "a string or null")
    return value


def path_of_file_uri(uri: Any) -> Optional[Path]:
    """The local path of a `file:` URI (`Path.as_uri()`'s form on every platform:
    `file:///C:/x/y.flac` on Windows, `file:///home/x/y.flac` elsewhere), or None."""
    if not isinstance(uri, str):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    path = url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
        path = ("//" if os.sep == "/" else "\\\\") + parsed.netloc + path
    return Path(path)


def _opt_str_list(value: Any, field: str, code: str) -> Optional[List[str]]:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _bad(code, field, "a list of strings or null")
    return value


class MusicCommandsMixin:
    """Music library commands for `CoreService`."""

    _music_library_instance: Optional[MusicLibrary] = None
    _music_lyrics_instance: Optional[MusicLyrics] = None
    _music_comments_instance: Optional[MusicComments] = None
    _music_jobs_instance: Optional[MusicJobStore] = None
    _music_jobs_lock: Optional[asyncio.Lock] = None
    _music_engines_instance: Optional[MusicEngines] = None
    _vocal_separator_instance: Optional[VocalSeparator] = None
    _music_runner_instance: Optional[MusicJobRunner] = None

    def _music_positive_int(self, key: str, default: int) -> int:
        """`[music] key` as an integer of at least 1, else `default` with a warning."""
        raw = self._music_config_value(key, str(default))
        try:
            value = int(str(raw).strip())
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
        logger.warning("[music] %s %r is not an integer of at least 1; using %s", key, raw, default)
        return default

    def _music_agent_queue_max(self) -> int:
        """`[music] agent_queue_max` (default 2): an agent's jobs queued or running at once."""
        return self._music_positive_int("agent_queue_max", DEFAULT_AGENT_QUEUE_MAX)

    def _music_turn_jobs_max(self) -> int:
        """`[music] turn_jobs_max` (default 1): an agent's jobs per turn."""
        return self._music_positive_int("turn_jobs_max", DEFAULT_TURN_JOBS_MAX)

    def _music_poll_interval_s(self) -> float:
        raw = self._music_config_value("poll_interval_s", str(DEFAULT_POLL_INTERVAL_S))
        try:
            return float(raw)
        except (TypeError, ValueError):
            logger.warning("[music] poll_interval_s %r is not a number; using %s", raw, DEFAULT_POLL_INTERVAL_S)
            return DEFAULT_POLL_INTERVAL_S

    async def _music(self) -> MusicLibrary:
        if self._music_library_instance is None:
            self._music_library_instance = MusicLibrary(
                self.settings.dpc_home_dir, poll_interval_s=self._music_poll_interval_s())
            # The comments follow an entry the library folds into another.
            comments = MusicComments(self.settings.dpc_home_dir, self._music_library_instance)
            self._music_comments_instance = comments
            self._music_library_instance.on_merged = comments.merge
            self._music_library_instance.on_changed = self._music_library_changed
            # The scan skips the files the MP3 export index lists (export.py).
            self._music_library_instance.exclude_path = self._music_export_excluded
        await self._music_library_instance.start()
        return self._music_library_instance

    def _music_lrclib_enabled(self) -> bool:
        """`[music] lrclib_enabled`: whether the lyrics chain may ask lrclib.net."""
        raw = self._music_config_value("lrclib_enabled", "true" if DEFAULT_LRCLIB_ENABLED else "false")
        text = str(raw).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        logger.warning("[music] lrclib_enabled %r is not a boolean; using %s", raw, DEFAULT_LRCLIB_ENABLED)
        return DEFAULT_LRCLIB_ENABLED

    async def _music_lyrics(self) -> MusicLyrics:
        library = await self._music()
        if self._music_lyrics_instance is None or self._music_lyrics_instance.library is not library:
            self._music_lyrics_instance = MusicLyrics(
                self.settings.dpc_home_dir, library, lrclib_enabled=self._music_lrclib_enabled,
                transcriber=self._music_transcribe_audio)
        return self._music_lyrics_instance

    # -- the transcriber of the lyrics' Transcribe -----------------------------------

    def _music_settings_value(self, getter: str, default: Any) -> Any:
        fn = getattr(self.settings, getter, None)
        if not callable(fn):
            return default
        try:
            return fn()
        except Exception:
            logger.warning("music: reading %s failed; using %r", getter, default)
            return default

    def _music_config_value(self, key: str, default: str) -> Any:
        """`[music] key` from the settings, or `default` when the settings object has no
        `get` (a start-up stand-in) or the read fails."""
        fn = getattr(self.settings, "get", None)
        if not callable(fn):
            return default
        try:
            return fn("music", key, default)
        except Exception:
            logger.warning("music: reading [music] %s failed; using %r", key, default)
            return default

    def _music_pick_transcriber(self) -> tuple:
        """`(whisper provider or None, alias for transcribe_audio or None)`: the voice
        path's choice (see the module docstring)."""
        llm = getattr(self, "llm_manager", None)
        providers = dict(getattr(llm, "providers", None) or {})
        chosen = getattr(llm, "voice_provider", None)
        chosen = chosen.strip() if isinstance(chosen, str) and chosen.strip() else None
        if chosen and chosen.startswith("local:"):
            chosen = chosen[len("local:"):]
        if chosen and chosen.startswith("remote:"):
            return None, chosen
        if chosen and chosen in providers:
            provider = providers[chosen]
            if (getattr(provider, "config", None) or {}).get("type") == LOCAL_WHISPER_TYPE:
                return provider, None
            return None, chosen  # transcribe_audio says whether this type can transcribe
        if self._music_settings_value("get_local_transcription_enabled", True):
            for provider in providers.values():
                if (getattr(provider, "config", None) or {}).get("type") == LOCAL_WHISPER_TYPE:
                    return provider, None
        return None, None

    def _music_lyrics_transcriber(self) -> str:
        """`[music] lyrics_transcriber`: `whisper`, `qwen3_asr` or `gigaam_asr`, case ignored; an unknown or
        unreadable value is `whisper`, with a warning."""
        raw = self._music_config_value("lyrics_transcriber", DEFAULT_LYRICS_TRANSCRIBER)
        text = str(raw if raw is not None else "").strip().lower()
        if not text:
            return DEFAULT_LYRICS_TRANSCRIBER
        if text in LYRICS_TRANSCRIBERS:
            return text
        logger.warning("[music] lyrics_transcriber %r is not one of %s; using %s", raw,
                       ", ".join(LYRICS_TRANSCRIBERS), DEFAULT_LYRICS_TRANSCRIBER)
        return DEFAULT_LYRICS_TRANSCRIBER

    def _music_audiocpp_problem(self, which: str, engine: Any) -> Optional[str]:
        """What keeps `which` (`qwen3_asr` or `gigaam_asr`) from running on `engine` (the vocal separator's and the
        model's missing package, or a package that is not the pinned file), or None. Blocking (`stat`s and hashes)."""
        asr_problem = engine.qwen3_asr_problem if which == "qwen3_asr" else engine.gigaam_asr_problem
        problems: List[str] = []
        for problem in (engine.vocal_separation_problem(), asr_problem()):
            if problem and problem not in problems:
                problems.append(problem)
        if problems:
            return "; ".join(problems)
        sep_precision = engine.mel_band_roformer_precision()
        asr_precision = engine.qwen3_asr_precision() if which == "qwen3_asr" else engine.gigaam_asr_precision()
        family = ac.QWEN3_ASR_FAMILY if which == "qwen3_asr" else ac.GIGAAM_ASR_FAMILY
        for fam, precision in ((ac.MEL_BAND_ROFORMER_FAMILY, sep_precision), (family, asr_precision)):
            mismatch = engine.package_pin_problem(fam, precision)
            if mismatch:
                return mismatch
        return None

    def _music_audiocpp_words_check(self, language: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
        """`(which, why_not)` for Align, Auto-align and same-style's section words: `which` is `gigaam_asr` when it is
        chosen and they are to use audio.cpp, else None (Whisper, as before); `why_not` says why audio.cpp cannot hear
        when `gigaam_asr` is chosen and it cannot (a missing package, a language), else None. `[music] lyrics_transcriber`
        names it, the build has audio.cpp, and the checks Transcribe makes pass. GigaAM v4 hears Russian and English
        only (`GIGAAM_LANGUAGES`): a call that names another language gets None. Qwen3-ASR is never used here (its word
        times need a forced aligner DPC does not register; Transcribe still uses it). Blocking."""
        which = self._music_lyrics_transcriber()
        if which != "gigaam_asr":
            return None, None   # whisper chosen; Qwen3-ASR's word times need a forced aligner DPC does not register
        spoken = _primary_language(language)
        if spoken and spoken not in GIGAAM_LANGUAGES:
            return None, f"GigaAM v4 hears Russian and English only, not {spoken}"
        try:
            engine = self._music_engine_set().find(AUDIOCPP_KEY)
        except Exception:
            engine = None
        if engine is None:
            return None, "audio.cpp is not available in this build"
        try:
            problem = self._music_audiocpp_problem(which, engine)
        except Exception:
            logger.debug("music: checking audio.cpp for %s failed", which, exc_info=True)
            return None, "audio.cpp could not be checked"
        return (None, problem) if problem else (which, None)

    def _music_audiocpp_for_words(self, language: Optional[str] = None) -> Optional[str]:
        """`gigaam_asr` when Align, Auto-align and same-style's section words are to use audio.cpp, else None
        (`_music_audiocpp_words_check`). Blocking."""
        return self._music_audiocpp_words_check(language)[0]

    @staticmethod
    def _music_audiocpp_refusal_tail(why: Optional[str]) -> str:
        """What a refusal for want of a local Whisper adds when audio.cpp was the chosen transcriber and could not hear
        either: its reason (`_music_audiocpp_words_check`'s second item), else an empty string."""
        return f"; audio.cpp could not hear it either: {why}" if why else ""

    def _music_audiocpp_warm_for_asr_only(self, engine: Any) -> bool:
        """A live audio.cpp that nobody uses and that is warm only from hearing the words (separation and GigaAM,
        `[music] lyrics_transcriber` on `gigaam_asr`): what an earlier take of the same batch leaves behind. A
        generator someone may use next (ACE Music, YuE2's rescoring) or a server in the middle of a start, a stop or a
        yield is not. The checks read one state with no `await` between them and the stop's take of the engine's
        lock; the stop (`only_if_idle`) looks again under the lock and after the unload."""
        lease = engine.card_lease
        if self._music_lyrics_transcriber() != "gigaam_asr":
            return False
        loaded = set(engine.status_models())
        if not loaded or not loaded <= {ac.GIGAAM_ASR_MODEL_ID, ac.MEL_BAND_ROFORMER_MODEL_ID}:
            return False
        return not (engine.busy or lease._uses or lease._starting or lease._draining or engine._the_lock().locked())

    async def _music_audiocpp_off_the_card_for_whisper(self, wait_s: Optional[float] = None) -> None:
        """Before a take goes to Whisper after others were heard on audio.cpp: a live audio.cpp is off the card, so
        Whisper does not load on top of it, or this raises `engine_busy` (`card_busy` for a call that never waits)
        when it will not stop. Inside the job's own use of audio.cpp's lease (`card_lease.ask_beside`) its grant
        stays. Anywhere else only a call that never waits or evicts (`wait_s == 0`, Auto-align: a warm engine
        would make Whisper's check answer `card_busy` and end the batch) stops it, and only a server that is warm
        for the words alone (`_music_audiocpp_warm_for_asr_only`), also beside a job on another engine whose own
        stop did not take it off; a waiting call leaves it to the lease, which asks the idle engine to yield."""
        from ..managers import card_lease

        try:
            engine = self._music_engine_set().find(AUDIOCPP_KEY)
        except Exception:
            return
        if engine is None or not engine.alive():
            return
        inside = card_lease.asked_beside() is engine.card_lease
        if not inside and not (wait_s == 0 and self._music_audiocpp_warm_for_asr_only(engine)):
            return
        try:
            # Outside the job's use the stop stands down if a use arrives while it waits or unloads.
            await engine.stop("swap", keep_the_card=inside, only_if_idle=not inside)
        except Exception:
            logger.warning("music: stopping audio.cpp before Whisper failed", exc_info=True)
        if engine.alive():
            raise MusicLibraryError("card_busy" if wait_s == 0 else "engine_busy",
                                    "audio.cpp did not stop, so Whisper is not loaded on top of it")

    async def _music_transcribe_on_audiocpp(self, which: str, path: Path, *, purpose: str = "music Transcribe",
                                            wait_s: Optional[float] = None, words: bool = False) -> Dict[str, Any]:
        """The lyrics' Transcribe on audio.cpp (`which`: `qwen3_asr` or `gigaam_asr`): the track is separated by
        Mel-Band RoFormer (a 44.1 kHz stereo WAV in, the named output `vocals` back, as `runner._separate_on_audiocpp`),
        and that vocal stem goes to the speech-recognition model as a 16 kHz mono WAV, all inside one use of the
        engine's lease. GigaAM v4 gets no language (Russian and English, docs/models/gigaam_asr.md: the language hint
        belongs to Multilingual-v2); both models get `return_timestamps`. GigaAM v4 answers each word's times, and
        the lines are cut from them (`lyrics.lines_from_words`; no voice-activity detector for lyrics, Mike, team
        chat 896); Qwen3-ASR answers `language` and the text, with segments only where the server can give them
        (its timestamps need a forced aligner DPC does not register). A server that refuses the option is asked
        again without it. The refusals (`transcription_unavailable`) name what is missing; Whisper is never
        started here.

        Align, Auto-align and same-style's section words call it with `words=True` (the answer also carries
        `words`, `[{word, start, end}]`, the shape Whisper's gives: `lyrics.words_from_audiocpp`), their own `purpose`
        for the lease line, and `wait_s` for the lease (0: a background call that never waits or evicts, refused as
        `card_busy`). Inside a job's own use of the card (`card_lease.ask_beside`, the job's engine stopped with the
        grant kept) the other music engines are not waited for (the job's own engine is the one that would be waited
        on), and an engine that is not the job's own is stopped when the run ends, so the card goes back to the job
        as Whisper's release does; a job already on audio.cpp opens one more use of its own lease (re-entrant)."""
        if which == "qwen3_asr":
            name, family, model_id = ac.QWEN3_ASR_NAME, ac.QWEN3_ASR_FAMILY, ac.QWEN3_ASR_MODEL_ID
        else:
            name, family, model_id = ac.GIGAAM_ASR_NAME, ac.GIGAAM_ASR_FAMILY, ac.GIGAAM_ASR_MODEL_ID
        label = f"{name} (audio.cpp)"

        def refuse(why: str) -> MusicLibraryError:
            return MusicLibraryError(
                "transcription_unavailable",
                f"Lyrics transcription is set to {label}, which cannot run: {why.rstrip('.')}. Download what is "
                "missing in the Music Player's engine settings, or switch Lyrics transcription to Whisper there.")

        try:
            engine = self._music_engine_set().find(AUDIOCPP_KEY)
        except Exception:
            engine = None
        if engine is None:
            raise refuse("audio.cpp is not available in this build")
        problem = await asyncio.to_thread(self._music_audiocpp_problem, which, engine)
        if problem:
            raise refuse(problem)
        sep_precision = engine.mel_band_roformer_precision()
        asr_precision = engine.qwen3_asr_precision() if which == "qwen3_asr" else engine.gigaam_asr_precision()
        sep_registration = engine.mel_band_roformer_registration(sep_precision)
        asr_registration = (engine.qwen3_asr_registration(asr_precision) if which == "qwen3_asr"
                            else engine.gigaam_asr_registration(asr_precision))
        from ..providers.whisper_provider import card_wait_words
        from .lyrics import show_card_wait

        def on_wait(estimate: Dict[str, Any]) -> None:
            show_card_wait({"text": card_wait_words(estimate), "behind": list(estimate.get("behind") or []),
                            "wait_s": estimate.get("wait_s"), "known": bool(estimate.get("known"))})

        models = [sep_registration, asr_registration]
        used = [sep_precision, asr_precision]
        # ADR-052 L11: the lease names a size only when every model of this run has been measured, else unknown.
        vram_mib = max(p.vram_mib for p in used) if all(p.vram_mib for p in used) else None
        work_dir: Optional[Path] = None
        from ..managers import card_lease
        from ..managers.card_lease import LeaseRefusal

        holder = card_lease.asked_beside()   # the job whose use of the card this call is part of, if any
        # The job's own use, when it is the only one open now: a cancel unwinds the job's `in_use` before this
        # call's `finally` runs, so a count of uses cannot tell whether it is still among them.
        uses = engine.card_lease._uses
        own_use = uses[0] if holder is engine.card_lease and len(uses) == 1 else None
        stop_why = "swap"
        on_the_server = False   # a request of this call is being run by the server: only then does a cancel leave a run

        async def run(model: str, request: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
            nonlocal on_the_server, stop_why

            def request_goes_out() -> None:
                nonlocal on_the_server
                on_the_server = True
            try:
                result = await engine.run_task(model, request, on_sent=request_goes_out, **kw)
            except asyncio.CancelledError:
                raise   # the run may still be there
            except Exception as exc:
                if on_the_server and isinstance(exc, MusicEngineError) and ac._timed_out(exc):
                    # The request gave up waiting and the server runs it on: stopped as a cancel's run is.
                    stop_why = ac.CANCEL_STOP
                    raise
                on_the_server = False   # refused or failed: the server is not running it
                raise
            on_the_server = False
            return result

        try:
            try:
                async with engine.in_use(purpose, wait_s=wait_s, on_wait=on_wait, vram_mib=vram_mib):
                    if holder is not None:
                        await engine.start(models=models)   # the job's engine is stopped; waiting for it is waiting on itself
                    else:
                        async with self._music_engine_set().exclusive(AUDIOCPP_KEY, wait=wait_s != 0):
                            await engine.start(models=models)
                    work_dir = await asyncio.to_thread(engine.work_dir)
                    separated = await run(
                        ac.MEL_BAND_ROFORMER_MODEL_ID, {}, source=path, rate=ac.MEL_BAND_ROFORMER_RATE,
                        channels=ac.MEL_BAND_ROFORMER_CHANNELS, named_dir=work_dir)
                    vocals = next((Path(item["audio_file"]) for item in separated.get("named_audio_outputs") or []
                                   if isinstance(item, dict) and item.get("id") == ac.MEL_BAND_ROFORMER_VOCALS
                                   and isinstance(item.get("audio_file"), str)), None)
                    if vocals is None or not vocals.is_file():
                        raise MusicLibraryError("transcription_failed",
                                                "audio.cpp's vocal separation answered no vocals to transcribe")
                    try:
                        result = await run(model_id, {"return_timestamps": True}, source=vocals,
                                           rate=ASR_RATE, channels=1)
                    except MusicEngineError as exc:
                        if exc.code != "engine_refused":
                            raise
                        logger.info("music: %s refused return_timestamps (%s); asking for the text alone", name,
                                    exc.message)
                        result = await run(model_id, {}, source=vocals, rate=ASR_RATE, channels=1)
            except LeaseRefusal as exc:
                if wait_s != 0:
                    raise
                raise MusicLibraryError("card_busy", f"{label} skipped: {exc}") from exc
            except asyncio.CancelledError:
                stop_why = ac.CANCEL_STOP   # a cancel's run is still on the server: stop without waiting for the unload
                raise
        except MusicEngineError as exc:
            if wait_s == 0 and exc.code in ("card_busy", "engine_busy"):
                raise MusicLibraryError("card_busy", f"{label} skipped: {exc.message}") from exc
            raise MusicLibraryError("transcription_failed", f"{label}: {exc.message}") from exc
        finally:
            # Each step runs though the one before it was cancelled again (the work folder's removal is a thread's
            # and goes on): the stop and the grant's return are what free the card.
            try:
                if work_dir is not None:
                    await asyncio.to_thread(engine.release_work_dir, work_dir)
            finally:
                try:
                    # A cancel again during the stop does not cut it short (`ac.stop_shielded_from_a_cancel`).
                    if holder is not None and holder is not engine.card_lease and engine.alive():
                        # Beside a job on another engine: the card goes back to that job, not to a warm audio.cpp.
                        await ac.stop_shielded_from_a_cancel(engine, stop_why, keep_the_card=False, what=purpose)
                    elif (stop_why == ac.CANCEL_STOP and on_the_server and engine.alive()
                          and not any(use is not own_use for use in uses)):
                        # A run is still on the server (a cancelled call's, or one that timed out; this call's request
                        # reached it) and nothing else uses it (the job's own use does not count, open or already
                        # closed): no orphan inference on the card. The job's grant stays while its use is open; a
                        # grant this call opened goes with the stop.
                        await ac.stop_shielded_from_a_cancel(
                            engine, stop_why, keep_the_card=own_use is not None and own_use in uses,
                            what=f"an abandoned {purpose}")
                finally:
                    # A grant this call opened that brought no server up (refused, or failed before the spawn) goes
                    # back; a running server keeps it for the idle stop, and the job's own open use keeps its grant.
                    engine.card_lease.release_when_empty("music: audio.cpp's run ended with no engine running",
                                                         holds=engine.alive)
        segments = segments_from_audiocpp(result, ASR_RATE)
        text = str(result.get("text") or "").strip() or " ".join(seg["text"] for seg in segments)
        language = result.get("language")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        duration_ms = timing.get("audio_duration_ms")
        answer = {"text": text, "language": language if isinstance(language, str) else None,
                  "duration": duration_ms / 1000.0 if isinstance(duration_ms, (int, float))
                  and not isinstance(duration_ms, bool) else None,
                  "provider": ac.ENGINE_ID, "model": name, "segments": segments}
        if words:
            answer["words"] = words_from_audiocpp(result, ASR_RATE)
        return answer

    def _music_pick_local_whisper(self) -> Any:
        """Pick a configured `local_whisper` provider for alignment: prefer `voice_provider`
        when it names one, otherwise search all configured providers in `llm_manager.providers`.
        Never returns a remote or cloud provider."""
        llm = getattr(self, "llm_manager", None)
        providers = dict(getattr(llm, "providers", None) or {})
        chosen = getattr(llm, "voice_provider", None)
        chosen = chosen.strip() if isinstance(chosen, str) and chosen.strip() else None
        if chosen and chosen.startswith("local:"):
            chosen = chosen[len("local:"):]
        if chosen and not chosen.startswith("remote:") and chosen in providers:
            provider = providers[chosen]
            if (
                (getattr(provider, "config", None) or {}).get("type") == LOCAL_WHISPER_TYPE
                and not getattr(provider, "is_cpu_twin", False)
            ):
                return provider
        for provider in providers.values():
            if (
                (getattr(provider, "config", None) or {}).get("type") == LOCAL_WHISPER_TYPE
                and not getattr(provider, "is_cpu_twin", False)
            ):
                return provider
        return None

    async def _music_transcribe_audio(self, path: Path) -> Dict[str, Any]:
        """One transcription of a track's file, for `MusicLyrics.transcribe`."""
        chosen = self._music_lyrics_transcriber()
        if chosen != DEFAULT_LYRICS_TRANSCRIBER:
            return await self._music_transcribe_on_audiocpp(chosen, path)
        whisper, alias = self._music_pick_transcriber()
        if whisper is not None:
            return await self._music_transcribe_with_whisper(whisper, path)
        transcribe_audio = getattr(self, "transcribe_audio", None)
        if transcribe_audio is None:
            raise MusicLibraryError(
                "transcription_unavailable",
                "no transcription provider: add a local_whisper provider (or an OpenAI-compatible one) "
                "in ~/.dpc/providers.json")
        result = await transcribe_audio(file_path=str(path), provider_alias=alias)
        if not isinstance(result, dict) or result.get("status") != "success":
            message = result.get("error") if isinstance(result, dict) else None
            if isinstance(result, dict) and result.get("model_not_cached"):
                raise MusicLibraryError("model_not_downloaded", str(message or "the model is not downloaded yet"))
            raise MusicLibraryError("transcription_failed", str(message or "the transcription failed"))
        return {"text": result.get("text") or "", "language": result.get("language"),
                "duration": result.get("duration"), "provider": result.get("provider") or alias,
                "model": None, "segments": [], "fallback_reason": result.get("fallback_reason")}

    async def _music_run_local_whisper(
        self,
        provider: Any,
        path: Path,
        *,
        purpose: str = "music Transcribe",
        bound_s: Optional[float] = None,
        trigger_download: bool = True,
        respect_size_limit: bool = True,
        non_evicting: bool = False,
        declared_s: Optional[float] = None,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        alias = getattr(provider, "alias", None) or LOCAL_WHISPER_TYPE
        try:
            size_mb = path.stat().st_size / (1024 * 1024)
        except OSError as exc:
            raise MusicLibraryError("no_file", f"the track's file cannot be read: {exc}") from exc
        decision = await asyncio.to_thread(
            evaluate_local_transcription_limit,
            self.settings,
            path,
            size_mb,
            declared_s=declared_s,
            respect_size_limit=respect_size_limit,
        )
        if not decision["allowed"]:
            raise MusicLibraryError(decision["code"], decision["message"])
        # Reuse the probe from `evaluate_local_transcription_limit` so `audio_seconds` runs at most once.
        ask_audio_s: Optional[float] = (
            (decision["probed_s"] if decision["probed_s"] is not None else 0.0)
            if decision["probed_once"]
            else None
        )
        from ..providers.whisper_provider import (
            LocalWhisperProvider,
            asks_for_the_card,
            card_ask,
            card_wait_words,
            transcribe_with_route,
        )
        from .lyrics import show_card_wait

        if (
            not trigger_download
            and isinstance(provider, LocalWhisperProvider)
            and not getattr(provider, "model_loaded", False)
        ):
            from ..providers.model_sizes import is_model_cached

            if not await asyncio.to_thread(is_model_cached, getattr(provider, "model_name", "")):
                raise MusicLibraryError(
                    "model_not_downloaded",
                    f"Model '{provider.model_name}' is not downloaded yet.",
                )

        if non_evicting:
            from ..managers import card_lease

            # In a music job's own use (`ask_beside`) the card is that job's: the lease alone decides.
            if (card_lease.asked_beside() is None and isinstance(provider, LocalWhisperProvider)
                    and await asyncio.to_thread(asks_for_the_card, provider)):
                snap = card_lease.queue_snapshot()
                self_client = f"whisper:{alias}"
                holders = snap.get("holders") or []
                other_or_busy = any(
                    h.get("client") != self_client or h.get("busy")
                    for h in holders
                )
                if other_or_busy or snap.get("waiters"):
                    raise MusicLibraryError(
                        "card_busy",
                        "the GPU card is held or waited on; skipping background auto-align to avoid evicting warm engines",
                    )
            # Zero wait prevents Lease.use from asking any idle music engine to yield on a race.
            bound_s = 0.0

        # ADR-052 L4: explicit click (`bound_s=None`) waits until cancelled; background auto-align uses zero wait.
        ask = await asyncio.to_thread(
            card_ask, provider, purpose, str(path), bound_s=bound_s, audio_s=ask_audio_s, declared_s=declared_s
        )
        ask["on_wait"] = lambda estimate: show_card_wait({
            "text": card_wait_words(estimate), "behind": list(estimate.get("behind") or []),
            "wait_s": estimate.get("wait_s"), "known": bool(estimate.get("known"))})
        ask["with_detail"] = True  # word timestamps and the backend's hallucination options; see lyrics_filter
        if language:
            ask["language"] = language   # this call only (`transcribe`); None keeps the provider's own
        try:
            # A model this run loads is released when the run ends (decided under the
            # provider's lock); a warm one stays, and the idle timer frees it in time.
            result = await transcribe_with_route(provider, str(path), release_if_loaded_here=True, **ask)
        except Exception as exc:
            from ..providers.base import ModelNotCachedError
            missing = exc if isinstance(exc, ModelNotCachedError) else (
                exc.__cause__ if isinstance(exc.__cause__, ModelNotCachedError) else None)
            if missing is not None:
                if trigger_download:
                    downloads = getattr(self, "model_download_service", None)
                    if downloads is not None:
                        try:
                            await downloads.maybe_emit_required(
                                missing.model_name, revision=missing.revision, purpose="Lyrics transcription",
                                consequence_if_declined="Lyrics will not be transcribed.", provider_alias=alias)
                        except Exception:
                            logger.exception("music: asking for the Whisper download failed")
                raise MusicLibraryError(
                    "model_not_downloaded",
                    f"Model '{missing.model_name}' is not downloaded yet. Confirm the download in the "
                    f"D-PC Messenger app, then press Transcribe again.") from exc
            raise MusicLibraryError("transcription_failed", f"local Whisper ({alias}): {exc}") from exc
        if not isinstance(result, dict):
            raise MusicLibraryError("transcription_failed", f"local Whisper ({alias}) gave no result")
        return {**result, "provider": result.get("provider") or LOCAL_WHISPER_TYPE,
                "model": getattr(provider, "model_name", None) or result.get("model")}

    async def _music_transcribe_with_whisper(self, provider: Any, path: Path) -> Dict[str, Any]:
        return await self._music_run_local_whisper(provider, path)

    async def _music_words_on_audiocpp(self, path: Path, *, purpose: str, language: Optional[str] = None,
                                       wait_s: Optional[float] = None, declared_s: Optional[float] = None,
                                       whisper_here: bool = True,
                                       checked: Optional[Tuple[Optional[str], Optional[str]]] = None
                                       ) -> Optional[Dict[str, Any]]:
        """The words of Align, Auto-align and same-style's section words from audio.cpp, or None when they come from
        Whisper as before: `[music] lyrics_transcriber` is whisper, audio.cpp cannot run the chosen model (the checks
        Transcribe makes), the chosen GigaAM v4 is asked for a language it does not hear (`GIGAAM_LANGUAGES`), or the
        model gave no times at all (Qwen3-ASR without its forced aligner) while a local Whisper is here
        (`whisper_here`). The result is `_music_transcribe_on_audiocpp(..., words=True)`'s: `words`, `segments`,
        `text`, `language`, `duration`, the vocals separated first. An explicit positive `[local_transcription]
        max_duration_seconds` applies here as it does to the Whisper path (the file-size gate does not). `checked` is
        `_music_audiocpp_words_check(language)`'s answer when the caller has it. Every None with a Whisper here first
        takes a live audio.cpp off the card (`_music_audiocpp_off_the_card_for_whisper`): an earlier take of the same
        batch may have left it there."""
        which = (checked if checked is not None else
                 await asyncio.to_thread(self._music_audiocpp_words_check, language))[0]
        if which is None:
            if whisper_here:
                await self._music_audiocpp_off_the_card_for_whisper(wait_s)
            return None
        try:
            size_mb = path.stat().st_size / (1024 * 1024)
        except OSError as exc:
            raise MusicLibraryError("no_file", f"the track's file cannot be read: {exc}") from exc
        decision = await asyncio.to_thread(evaluate_local_transcription_limit, self.settings, path, size_mb,
                                           declared_s=declared_s, respect_size_limit=False)
        if not decision["allowed"]:
            raise MusicLibraryError(decision["code"], decision["message"])
        result = await self._music_transcribe_on_audiocpp(which, path, purpose=purpose, wait_s=wait_s, words=True)
        if result.get("words") or not whisper_here:
            return result
        if not (result.get("segments") or result.get("text")):
            return result   # the model heard no speech: that is the answer (`no_speech`), Whisper is not loaded for it
        logger.info("music: %s gave no word times for %s; Whisper is asked instead", which, purpose)
        await self._music_audiocpp_off_the_card_for_whisper(wait_s)
        return None

    async def _music_transcribe_for_align(self, path: Path, language: Optional[str] = None) -> Dict[str, Any]:
        """Transcription with word times for manual `align_music_lyrics`: with `[music] lyrics_transcriber` on
        audio.cpp and runnable, the vocals are separated and heard there (`_music_words_on_audiocpp`); else
        local-Whisper-only, as before: never uploads to a
        remote or cloud provider, and bypasses the 25 MB cloud-API file size gate while still
        enforcing an explicit positive `[local_transcription] max_duration_seconds`. `language` is the stored
        lyrics' (`align_music_lyrics`), only to keep GigaAM off a language it does not hear."""
        whisper = self._music_pick_local_whisper()
        checked = await asyncio.to_thread(self._music_audiocpp_words_check, language)
        heard = await self._music_words_on_audiocpp(path, purpose="music Align", language=language,
                                                    whisper_here=whisper is not None, checked=checked)
        if heard is not None:
            return heard
        if whisper is None:
            raise MusicLibraryError(
                "transcription_unavailable",
                "alignment requires a local Whisper provider (remote or cloud providers are not used)"
                + self._music_audiocpp_refusal_tail(checked[1]),
            )
        return await self._music_run_local_whisper(
            whisper,
            path,
            purpose="music Align",
            bound_s=None,
            trigger_download=True,
            respect_size_limit=False,
        )

    async def _music_transcribe_for_same_style(self, path: Path, language: Optional[str] = None) -> Dict[str, Any]:
        """The runner's Whisper for a same-style job on yue2.cpp (`similar.py`: the section's windows and each take
        after its section): DPC's local Whisper only, never a remote or cloud provider (the source's audio stays on
        this machine), with word times, the way Transcribe calls it (it loads, holds the card and unloads); a model
        not downloaded yet asks for the download and this call fails, which the job records. Inside the job's own
        use of the card (`runner._transcribe_in_the_jobs_use`). With `[music] lyrics_transcriber` on audio.cpp and
        runnable, the words come from there instead, vocals separated first (`_music_words_on_audiocpp`); a
        `language` GigaAM v4 does not hear (anything but Russian and English) goes to Whisper."""
        whisper = self._music_pick_local_whisper()
        checked = await asyncio.to_thread(self._music_audiocpp_words_check, language)
        heard = await self._music_words_on_audiocpp(path, purpose="music Same style", language=language,
                                                    whisper_here=whisper is not None, checked=checked)
        if heard is not None:
            return heard
        if whisper is None:
            raise MusicLibraryError("transcription_unavailable",
                                    "same style hears its section and takes with a local Whisper provider only"
                                    + self._music_audiocpp_refusal_tail(checked[1]))
        return await self._music_run_local_whisper(whisper, path, purpose="music Same style", bound_s=None,
                                                   trigger_download=True, respect_size_limit=False,
                                                   language=language)

    def _music_transcribe_needs_card(self) -> bool:
        """True when the runner's transcription (`_music_transcribe_for_same_style`) would ask for the GPU card: audio.cpp
        when it is chosen and runnable (the language is not known here: a call that falls back to Whisper then asks
        for the card beside the stopped engine too), else Whisper. Blocking."""
        if self._music_audiocpp_for_words() is not None:
            return True
        whisper = self._music_pick_local_whisper()
        if whisper is None:
            return False
        from ..providers.whisper_provider import LocalWhisperProvider, asks_for_the_card

        return isinstance(whisper, LocalWhisperProvider) and asks_for_the_card(whisper)

    def _music_auto_align_enabled(self) -> bool:
        fn = getattr(self.settings, "get_music_auto_align_lyrics", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                logger.warning("music: reading get_music_auto_align_lyrics failed; defaulting to True")
                return True
        raw = str(self._music_config_value("auto_align_lyrics", "true")).strip().lower()
        return raw not in _FALSE

    def _music_auto_align_needs_card(self) -> bool:
        """True when auto-align is enabled and would require the GPU card lease. Blocking."""
        if not self._music_auto_align_enabled():
            return False
        if self._music_audiocpp_for_words() is not None:
            return True
        whisper = self._music_pick_local_whisper()
        if whisper is None:
            return False
        from ..providers.whisper_provider import LocalWhisperProvider, asks_for_the_card

        if not isinstance(whisper, LocalWhisperProvider):
            return False
        if not getattr(whisper, "model_loaded", False):
            from ..providers.model_sizes import is_model_cached

            if not is_model_cached(getattr(whisper, "model_name", "")):
                return False  # auto-align downloads nothing, so it will not run
        return asks_for_the_card(whisper)

    async def _music_auto_align_take(
        self,
        *,
        track_id: str,
        path: Path,
        lyrics: Any,
        duration_s: Optional[float] = None,
        replay: Optional[Mapping[str, Any]] = None,
        job_id: Optional[str] = None,
    ) -> Optional[bool]:
        """Best-effort forced alignment of a stored vocal take, never failing the take and never evicting
        a warm engine. The runner calls it inside the job's own card use (`card_lease.ask_beside`), or
        after it, where it skips while jobs are queued. False when the card was refused, else None."""
        try:
            if not self._music_auto_align_enabled():
                return
            from ..managers import card_lease

            runner = self._music_runner_instance
            if (card_lease.asked_beside() is None and runner is not None
                    and await asyncio.to_thread(runner.has_pending_jobs, exclude_job_id=job_id)):
                logger.debug("music: auto-align skipped for %s (queued/running music jobs present)", track_id)
                return
            lines = MusicLyrics._known_lines_from_input(lyrics)
            if not lyrics_align.has_alignable_words(lines):
                return
            whisper = self._music_pick_local_whisper()
            # GigaAM v4 hears Russian and English: the lyrics' own language keeps it off any other (none read: it stays)
            language = vocal_language.of_text("\n".join(lines))
            checked = await asyncio.to_thread(self._music_audiocpp_words_check, language)
            on_audiocpp = checked[0] is not None
            if whisper is None and not on_audiocpp:
                logger.debug("music: auto-align skipped for %s (no local Whisper provider)", track_id)
                return
            anchors = lyrics_align.anchors_from_yue2_result(replay) if isinstance(replay, Mapping) else None

            async def _run_whisper(audio_path: Path) -> Dict[str, Any]:
                # audio.cpp when chosen and runnable: no wait and no eviction (`wait_s=0`), as the Whisper call below
                heard = await self._music_words_on_audiocpp(
                    audio_path, purpose="music Auto-align", language=language, wait_s=0.0, declared_s=duration_s,
                    whisper_here=whisper is not None, checked=checked)
                if heard is not None:
                    return heard
                if whisper is None:
                    raise MusicLibraryError("transcription_unavailable", "auto-align has no local Whisper provider")
                return await self._music_run_local_whisper(
                    whisper,
                    audio_path,
                    purpose="music Auto-align",
                    bound_s=0.0,
                    trigger_download=False,
                    respect_size_limit=False,
                    non_evicting=True,
                    declared_s=duration_s,
                )

            lyr = await self._music_lyrics()
            res = await lyr.align(
                track_id,
                lyrics_text=lines,
                section_anchors=anchors,
                duration_s=duration_s,
                transcriber=_run_whisper,
                min_matches_required=True,
            )
            stats = res.get("alignment") or {}
            logger.info(
                "music: auto-aligned generated take %s (%s/%s words matched, sidecar=%s, synced_tag=%s)",
                track_id,
                stats.get("matched_words"),
                stats.get("total_lyric_words"),
                res.get("sidecar_written"),
                res.get("synced_tag_written"),
            )
        except MusicLibraryError as exc:
            logger.info("music: auto-align skipped for %s (%s: %s)", track_id, exc.code, exc.message)
            from ..managers.card_lease import CardQueueRefusal

            if exc.code == "card_busy" or isinstance(exc.__cause__, CardQueueRefusal):
                return False
        except Exception as exc:
            logger.warning("music: auto-align failed for %s (%s); keeping unsynced lyrics", track_id, exc)

    async def start_music_library(self) -> None:
        """Load the library and start watching its folders; called at service start."""
        try:
            await self._music()
        except Exception:
            logger.exception("music: the library did not start")

    async def stop_music_library(self) -> None:
        """Stop polling and hashing and write what is pending; called at shutdown."""
        if self._music_library_instance is not None:
            await self._music_library_instance.stop()

    # -- the track stream (ADR-051 N8, D28) ------------------------------------------

    _music_stream_instance: Optional[MusicStreamServer] = None
    _music_stream_problem: Optional[str] = None

    def _music_stream_port(self) -> int:
        raw = self._music_config_value("stream_port", str(DEFAULT_STREAM_PORT))
        try:
            port = int(str(raw).strip())
            if 0 <= port <= 65535:
                return port
        except (TypeError, ValueError):
            pass
        logger.warning("[music] stream_port %r is not a port; using %d", raw, DEFAULT_STREAM_PORT)
        return DEFAULT_STREAM_PORT

    def _music_stream_ranges_linux(self) -> bool:
        """`[music] stream_ranges_linux`: the Linux UI asks the stream for `Range` when true (the
        default); false asks for `ranges=0`, a plain whole-file 200."""
        raw = self._music_config_value("stream_ranges_linux", "true")
        return str(raw).strip().lower() in ("1", "true", "yes", "on")

    def _music_track_path(self, track_id: str) -> Optional[Path]:
        library = self._music_library_instance
        return library.get_track_path(track_id) if library is not None else None

    async def start_music_stream(self) -> None:
        """Open the loopback track stream (`music/stream.py`); called at service start,
        after the library. A taken port is logged and leaves the stream off: the UI is
        told `stream_unavailable` and falls back. Never raises."""
        if self._music_stream_instance is not None and self._music_stream_instance.is_running:
            return
        port = self._music_stream_port()
        server = MusicStreamServer(self._music_track_path, port=port)
        try:
            await server.start()
        except OSError as exc:
            self._music_stream_problem = (
                f"the music track stream could not listen on 127.0.0.1:{port} ({exc}); "
                f"free the port or set [music] stream_port (the app's CSP media-src must name the same port)")
            logger.error("music: %s", self._music_stream_problem)
            return
        except Exception as exc:
            self._music_stream_problem = f"the music track stream did not start: {exc}"
            logger.exception("music: the track stream did not start")
            return
        self._music_stream_instance = server
        self._music_stream_problem = None

    async def stop_music_stream(self) -> None:
        """Close the track stream; called at shutdown."""
        server, self._music_stream_instance = self._music_stream_instance, None
        if server is not None:
            await server.stop()

    async def get_music_stream_info(self) -> Dict[str, Any]:
        """Where the webview reads a track's bytes: `{base_url, token, ranges_linux}`; a track's URL is
        `{base_url}/music/track/{track_id}?t={token}`. Answered only through this
        authenticated door, so the token never reaches another page. `stream_unavailable`
        when the listener is not running (the UI falls back)."""
        server = self._music_stream_instance
        if server is None or not server.is_running:
            return {"status": "error", "code": "stream_unavailable",
                    "message": self._music_stream_problem or "the music track stream is not running"}
        return {"status": "ok", **server.info(), "ranges_linux": self._music_stream_ranges_linux()}

    # -- folders -----------------------------------------------------------------

    async def list_music_folders(self) -> Dict[str, Any]:
        try:
            return {"status": "ok", "folders": (await self._music()).list_folders()}
        except Exception as exc:
            return _error(exc)

    async def add_music_folder(self, path: str, watch: bool = True) -> Dict[str, Any]:
        """Add a watched folder; its first scan starts in the background."""
        try:
            folder = await (await self._music()).add_folder(path, watch=watch)
            return {"status": "ok", "folder": folder}
        except Exception as exc:
            return _error(exc)

    async def remove_music_folder(self, folder_id: str) -> Dict[str, Any]:
        """Remove a watched folder and its entries; the files are never touched."""
        try:
            removed = await (await self._music()).remove_folder(folder_id)
            return {"status": "ok", "removed_tracks": removed}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def rescan_music_folder(self, folder_id: Optional[str] = None) -> Dict[str, Any]:
        """Rescan one folder, or every folder without `folder_id`. Returns when the walk
        is reconciled; hashing of new or changed files goes on in the background."""
        try:
            library = await self._music()
            if folder_id is None:
                return {"status": "ok", "folders": await library.rescan_all()}
            return {"status": "ok", "folder": await library.rescan_folder(folder_id)}
        except Exception as exc:
            return _error(exc)

    # -- library -----------------------------------------------------------------

    async def list_music_library(self, folder_id: Optional[str] = None, include_missing: bool = True) -> Dict[str, Any]:
        try:
            entries = (await self._music()).list_entries(folder_id=folder_id, include_missing=include_missing)
            return {"status": "ok", "entries": entries}
        except Exception as exc:
            return _error(exc)

    async def hide_music_track(self, track_id: str) -> Dict[str, Any]:
        """Hide a track: reversible, the file is untouched."""
        try:
            return {"status": "ok", "entry": await (await self._music()).set_hidden(track_id, True)}
        except Exception as exc:
            return _error(exc)

    async def unhide_music_track(self, track_id: str) -> Dict[str, Any]:
        try:
            return {"status": "ok", "entry": await (await self._music()).set_hidden(track_id, False)}
        except Exception as exc:
            return _error(exc)

    async def remove_missing_music_tracks(self, track_id: Optional[str] = None) -> Dict[str, Any]:
        """Drop one missing entry (`track_id`), or all of them, from the library and
        the playlists. A present entry is refused."""
        try:
            return {"status": "ok", "removed": await (await self._music()).remove_missing(track_id)}
        except Exception as exc:
            return _error(exc)

    async def delete_music_track(self, track_id: str) -> Dict[str, Any]:
        """Delete a track: its file (and .lrc, and a take's .json) goes to the operating
        system's trash and the entry is dropped. A file outside the music folder and the
        watched folders, or on a volume with no trash, is refused. Not Keep / Discard."""
        try:
            return {"status": "ok", **await (await self._music()).trash_track(track_id)}
        except Exception as exc:
            return _error(exc)

    async def set_music_favourite(self, track_id: str, favourite: bool = True) -> Dict[str, Any]:
        """The heart: put a track into the Favourites playlist (made by the first heart), or
        take it out with `favourite: false`. Answers the playlist as it is now."""
        try:
            flag = _opt_flag(favourite, "favourite", True)
            return {"status": "ok", **await (await self._music()).set_favourite(track_id, flag)}
        except Exception as exc:
            return _error(exc)

    # -- jobs and takes (no agent tool: ADR-051 Q1) ----------------------------------

    def _music_default_engine(self) -> str:
        """Configured `[music] default_engine`, validated against `DEFAULT_ENGINE_CHOICES`."""
        getter = getattr(self.settings, "get_music_default_engine", None)
        if callable(getter):
            try:
                val = getter()
                if val in js.DEFAULT_ENGINE_CHOICES:
                    return val
            except Exception:
                logger.warning("music: reading get_music_default_engine failed; using %s", js.DEFAULT_FROM_TEXT_ENGINE)
                return js.DEFAULT_FROM_TEXT_ENGINE
        raw = str(self._music_config_value("default_engine", js.DEFAULT_FROM_TEXT_ENGINE)).strip().lower()
        if raw in js.DEFAULT_ENGINE_CHOICES:
            return raw
        logger.warning("[music] default_engine %r is unknown; using %s", raw, js.DEFAULT_FROM_TEXT_ENGINE)
        return js.DEFAULT_FROM_TEXT_ENGINE

    async def _resolve_omitted_engine(
        self, store: MusicJobStore, params: Mapping[str, Any]
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """When `engine` is omitted from `params`, resolve the effective default engine via
        `store.capabilities.resolve_default_engine()` so an uninstalled configured engine is
        never silently chosen."""
        if "engine" in params:
            return dict(params), None
        effective, _configured, fallback_reason = await asyncio.to_thread(store.capabilities.resolve_default_engine)
        if fallback_reason:
            logger.info("music: %s", fallback_reason)
        return {**params, "engine": effective}, fallback_reason

    async def _music_jobs(self) -> MusicJobStore:
        """The lazily built job store; two first calls open it once."""
        if self._music_jobs_instance is not None:
            return self._music_jobs_instance
        if self._music_jobs_lock is None:
            self._music_jobs_lock = asyncio.Lock()
        async with self._music_jobs_lock:
            if self._music_jobs_instance is None:
                engines = self._music_engine_set()
                vs = self._music_vocal_separator()
                store = MusicJobStore(self.settings.dpc_home_dir,
                                      capabilities=MusicCapabilities(engines=dict(engines.items()),
                                                                     vocal_separator=vs,
                                                                     default_engine=engines.default,
                                                                     default_engine_source=self._music_default_engine,
                                                                     describer_probe=self._music_describer_status))
                await asyncio.to_thread(store.open)
                self._music_jobs_instance = store
        return self._music_jobs_instance

    # -- the engine and the runner (ADR-051 D30) --------------------------------------

    def _music_engine_set(self) -> MusicEngines:
        """The music engine supervisors, built on first use; each re-reads its settings
        before each start. audio.cpp (ADR-058) is one of them for its start, stop, status and the
        one-engine-on-the-card rule; vocal separation and the `acemusic` song engine run on it."""
        if self._music_engines_instance is None:
            home = self.settings.dpc_home_dir

            def ace_config():
                return read_config(self.settings.get, home)

            def yue2_config():
                return read_yue2_config(self.settings.get, home)

            def audiocpp_config():
                return read_audiocpp_config(self.settings.get, home)
            self._music_engines_instance = MusicEngines({
                js.ENGINE_YUE2: Yue2Server(yue2_config(), dpc_home=home, config_source=yue2_config,
                                           on_change=self._music_engine_changed),
                js.ENGINE_ACESTEP: AceStepServer(ace_config(), dpc_home=home, config_source=ace_config,
                                                 on_change=self._music_engine_changed),
                AUDIOCPP_KEY: AudioCppServer(audiocpp_config(), dpc_home=home, config_source=audiocpp_config,
                                             on_change=self._music_engine_changed),
            }, default=self._music_default_engine())
        return self._music_engines_instance

    def _music_vocal_separator(self) -> VocalSeparator:
        if self._vocal_separator_instance is None:
            home = self.settings.dpc_home_dir

            def vs_config():
                return read_vocal_separator_config(self.settings.get, home)

            self._vocal_separator_instance = VocalSeparator(
                vs_config(),
                dpc_home=home,
                config_source=vs_config,
            )
        return self._vocal_separator_instance

    def _music_engine(self, engine: Any = None) -> Any:
        """One engine's supervisor: `engine` is `yue2`, `acestep` or `audiocpp`, None the default
        (`invalid_engine` for anything else)."""
        if engine is not None and not isinstance(engine, str):
            raise MusicEngineError("invalid_engine", "engine must be a string: yue2, acestep or audiocpp")
        return self._music_engine_set().get(engine)

    def _music_broadcast(self, event: str, payload: Dict[str, Any]) -> None:
        """Send an event to the UI when one is connected; never raises."""
        local_api = getattr(self, "local_api", None)
        broadcast = getattr(local_api, "broadcast_event", None)
        if broadcast is None:
            return
        try:
            asyncio.get_running_loop().create_task(broadcast(event, payload))
        except RuntimeError:
            pass  # no running loop: nobody to tell
        except Exception:
            logger.exception("music: broadcasting %s failed", event)

    def _music_library_changed(self, payload: Dict[str, Any]) -> None:
        self._music_broadcast("music_library_changed", payload)

    def _music_engine_changed(self, status: EngineStatus) -> None:
        self._music_broadcast("music_engine_status", {"engine": status.as_dict()})

    def _music_job_changed(self, job: Dict[str, Any]) -> None:
        self._music_broadcast("music_job_updated", {"job": job})

    def _music_wake_runner(self) -> None:
        if self._music_runner_instance is not None:
            self._music_runner_instance.wake()

    def _music_provenance_node_id(self) -> Optional[str]:
        """This node's public id for a take's provenance record (`node_id`), or None when the person
        turned `[music] provenance_node_id` off. Only the id peers see (`p2p_manager.node_id`), never key
        or token material; the lossy export withholds it (`provenance.withhold_node_id`)."""
        if str(self._music_config_value("provenance_node_id", "true")).strip().lower() in _FALSE:
            return None
        node_id = getattr(getattr(self, "p2p_manager", None), "node_id", None)
        return node_id if isinstance(node_id, str) else None

    async def start_music_jobs(self) -> None:
        """Start the job runner (it resumes queued jobs); called at service start. A
        failure is logged and leaves jobs queued."""
        mp_provenance.set_node_id_source(self._music_provenance_node_id)
        try:
            store = await self._music_jobs()
            if self._music_runner_instance is None:
                self._music_runner_instance = MusicJobRunner(
                    store, self._music_engine_set(), self._music, dpc_home=self.settings.dpc_home_dir,
                    on_job_change=self._music_job_changed, lyrics_get=self._music_stored_lyrics,
                    lyrics_save=self._music_save_take_lyrics, describer=self._music_describe_for_job,
                    auto_align=self._music_auto_align_take,
                    auto_align_needs_card=self._music_auto_align_needs_card,
                    transcribe=self._music_transcribe_for_same_style,
                    transcribe_needs_card=self._music_transcribe_needs_card,
                    remote_engine=self._music_remote_engine,
                    vocal_separator=self._music_vocal_separator())
            self._music_runner_instance.start()
        except Exception:
            logger.exception("music: the job runner did not start")
        # ADR-054 D5, D7: no peer's call is live at a start; one left running is owner_restarted.
        coordinator = getattr(self, "p2p_coordinator", None)
        if coordinator is not None and hasattr(coordinator, "sweep_music_calls"):
            await asyncio.to_thread(coordinator.sweep_music_calls)

    def _music_remote_engine(self, node_id: str) -> Optional[Any]:
        """Node `node_id`'s engines for a job with a `compute` (ADR-054 S2), or None without a coordinator."""
        coordinator = getattr(self, "p2p_coordinator", None)
        if coordinator is None:
            return None
        from .remote_engine import RemoteMusicEngine
        name = (getattr(self, "peer_metadata", {}).get(node_id) or {}).get("name")
        return RemoteMusicEngine(coordinator, node_id, name=name if isinstance(name, str) else None)

    def _music_compute_check(self, compute: Any) -> Optional[Callable[[dict], tuple]]:
        """The store's `compute_check` for a job on another node: that node's kept capability report
        (`peer_music_reports`) decides whether its step and adapters are shared (ADR-054 S2)."""
        if compute is None:
            return None
        from .remote_engine import remote_job_params
        coordinator = getattr(self, "p2p_coordinator", None)
        node_id = compute.get("node_id") if isinstance(compute, dict) else None
        reports = coordinator.peer_music_reports() if coordinator is not None else {}
        report = reports.get(node_id) if isinstance(node_id, str) else None

        def check(params: dict) -> tuple:
            return remote_job_params(params, report, str(node_id), at=mp_now())
        return check

    async def stop_music_jobs(self) -> None:
        """Stop the runner and both engine servers; called at shutdown. A job still
        running is settled by the store's restart rule at the next start."""
        runner = self._music_runner_instance
        if runner is not None:
            await runner.stop()
        if self._music_engines_instance is not None:
            await self._music_engines_instance.shutdown()
        if self._vocal_separator_instance is not None:
            await self._vocal_separator_instance.shutdown()

    def _music_engine_job(self, key: str) -> Optional[str]:
        """The job the runner is running on engine `key`, or None."""
        runner = self._music_runner_instance
        if runner is None or not runner.current_job_id:
            return None
        if runner.current_engine not in (None, key):
            return None
        return runner.current_job_id

    async def _music_job_holds_the_card(self, job_id: str) -> bool:
        """Whether job `job_id` has the card and is using its engine: not while it is still `queued`
        (it waits in the card line, so it holds nothing), and not while a running job asks for the
        card again (its `card_wait` is set). An unreadable job counts as holding it."""
        try:
            store = await self._music_jobs()
            job = await asyncio.to_thread(store.get_job, job_id)
        except Exception:
            return True
        return job.get("state") != js.QUEUED and not job.get("card_wait")

    async def get_music_engine_status(self, engine: Any = None) -> Dict[str, Any]:
        """An engine's state (`engine`: yue2, acestep or audiocpp; the default when omitted), where its
        files are, every engine's state under `engines`, and the job the runner holds. Who
        holds the GPU card is the local-engine status command's (owner-only) answer, and a
        waiting job's `card_wait` names the holder."""
        try:
            engines = self._music_engine_set()
            engines.default = self._music_default_engine()
            chosen = self._music_engine(engine)
            runner = self._music_runner_instance
            return {"status": "ok", "engine": chosen.details(),
                    "engines": {k: e.details() for k, e in engines.items()},
                    "default_engine": engines.default,
                    "runner": {"running": bool(runner and runner.running),
                               "current_job_id": runner.current_job_id if runner else None,
                               "current_engine": runner.current_engine if runner else None}}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def set_music_default_engine(self, engine: Any = None) -> Dict[str, Any]:
        """Set `[music] default_engine` (`'yue2'` or `'acestep'`), persist it to `config.ini`,
        update the live engine registry, and return the refreshed capability report."""
        try:
            if not isinstance(engine, str):
                raise MusicJobError(
                    "invalid_params",
                    f"engine must be one of {', '.join(js.DEFAULT_ENGINE_CHOICES)}",
                    field="engine",
                )
            setter = getattr(self.settings, "set_music_default_engine", None)
            if callable(setter):
                try:
                    chosen = await asyncio.to_thread(setter, engine)
                except ValueError as exc:
                    raise MusicJobError("invalid_params", str(exc), field="engine") from exc
            else:
                chosen = engine.strip().lower()
                if chosen not in js.DEFAULT_ENGINE_CHOICES:
                    raise MusicJobError(
                        "invalid_params",
                        f"engine must be one of {', '.join(js.DEFAULT_ENGINE_CHOICES)}, got {engine!r}",
                        field="engine",
                    )
                if hasattr(self.settings, "set"):
                    await asyncio.to_thread(self.settings.set, "music", "default_engine", chosen)
            if self._music_engines_instance is not None:
                self._music_engines_instance.default = chosen
            store = await self._music_jobs()
            store.capabilities.default_engine = chosen
            report = await asyncio.to_thread(store.capabilities.report)
            return {
                "status": "ok",
                "configured_default_engine": chosen,
                "default_engine": report["default_engine"],
                "default_engine_fallback_reason": report.get("default_engine_fallback_reason"),
                "capabilities": report,
            }
        except Exception as exc:
            return _error(exc)

    # -- the [music] settings of the two music forms (config-parity card ----------------------
    # THE-MUSIC-FILE-TRANSFER-VISION-AND-KNOWLEDGE-KEYS-HAVE-NO-CONTROL-IN-THE-UI): the Create
    # panel's engine-start keys, job limits, describer alias and live lyrics keys, and the
    # player's export/stream/poll keys. `default_engine` keeps its own command above (its
    # answer carries the capability report). Two checks only this layer can do run before the
    # settings writer: `describe_alias` against the loaded providers, and
    # `yue2_instrumental_adapter` against the adapters folders the reader scans.

    def _music_settings_describe_providers(self) -> Dict[str, Any]:
        """The loaded providers, as `_music_describe_alias` reads them ({} when none)."""
        return dict(getattr(getattr(self, "llm_manager", None), "providers", None) or {})

    def _music_settings_check_describe_alias(self, config: Mapping[str, Any]) -> None:
        """Refuse a `describe_alias` no loaded provider answers to. The reader treats an
        unknown alias as "no describer" and Same style skips the description, so the form
        stops the typo here instead; `auto` and the off words pass (they name no alias)."""
        if "describe_alias" not in config:
            return
        text = str(config.get("describe_alias") or "").strip()
        if (text.lower() in mp_describe.DESCRIBE_OFF_WORDS or text.lower() == "auto"
                or text.lower() == mp_describe.AUDIOCPP_ALIAS):
            return
        providers = self._music_settings_describe_providers()
        if text not in providers:
            raise MusicJobError(
                "invalid_params",
                f"music.describe_alias names {text!r}, which is not a loaded provider "
                f"(loaded: {', '.join(sorted(providers)) or 'none'}); use auto, none or audiocpp.",
                field="describe_alias")

    def _music_describe_shadowed_alias(self, word: Any) -> Optional[str]:
        """The loaded provider alias that the reserved describer word `audiocpp` hides, or None. Under `describe_alias`
        `audiocpp` (Music Flamingo on audio.cpp, never a provider alias of that name) and under `auto` (audio.cpp's
        Music Flamingo, else the `music_flamingo` alias) such an alias is never the describer whatever its provider is,
        and the only other way to name it is the reserved word itself; a named alias or `none` hides nothing. `word` is
        the setting's text; None (not set) is `auto`, as `_music_describe_alias` reads it."""
        text = "auto" if word is None else (word.strip().lower() if isinstance(word, str) else None)
        if text not in (mp_describe.AUDIOCPP_ALIAS, "auto"):
            return None
        return next((name for name in self._music_settings_describe_providers()
                     if isinstance(name, str) and name.lower() == mp_describe.AUDIOCPP_ALIAS), None)

    @staticmethod
    def _music_describe_shadow_note(alias: str) -> str:
        return (f"the provider alias {alias!r} is not reachable by the describer: the word "
                f"{mp_describe.AUDIOCPP_ALIAS} is reserved for Music Flamingo on audio.cpp; rename the alias to use it")

    def _music_settings_check_instrumental_adapter(self, config: Mapping[str, Any]) -> None:
        """Refuse a `yue2_instrumental_adapter` the adapters folders do not hold. The reader
        takes any name — an absent one means the engine's `missing` state and Instrumental
        jobs fall back to acestep.cpp — so the form stops a typo here; empty (the default
        adapter) and `none` (no adapter) pass. The folders are read the way
        `Yue2Server.adapter_dirs` reads them (yue2.py): `yue2_adapters_dir`, then the loras
        folder of the models folder."""
        if "yue2_instrumental_adapter" not in config:
            return
        text = str(config.get("yue2_instrumental_adapter") or "").strip()
        if not text or text.lower() == "none":
            return
        home = Path(self.settings.dpc_home_dir)
        models_dir = (self._music_config_value("yue2_models_dir", "") or "").strip()
        models_dir = Path(os.path.expanduser(models_dir)) if models_dir else home / "models" / "music" / "yue2"
        folders = []
        adapters = (self._music_config_value("yue2_adapters_dir", "") or "").strip()
        if adapters:
            folders.append(Path(os.path.expanduser(adapters)))
        loras = models_dir / "loras"
        if loras not in folders:
            folders.append(loras)
        # The pending save's own value of the folders, when it changes them in the same command.
        if "yue2_adapters_dir" in config and str(config.get("yue2_adapters_dir") or "").strip():
            pending = Path(os.path.expanduser(str(config["yue2_adapters_dir"]).strip()))
            if pending not in folders:
                folders.append(pending)
        if "yue2_models_dir" in config and str(config.get("yue2_models_dir") or "").strip():
            pending = Path(os.path.expanduser(str(config["yue2_models_dir"]).strip())) / "loras"
            if pending not in folders:
                folders.append(pending)
        known = {a["name"] for folder in folders for a in scan_adapters(folder)}
        if text not in known:
            where = ", ".join(str(f) for f in folders) or "nowhere"
            raise MusicJobError(
                "invalid_params",
                f"music.yue2_instrumental_adapter names {text!r}, which is not in the adapters "
                f"folders ({where}); use an installed adapter's name, or none.",
                field="yue2_instrumental_adapter")

    @slow_command
    async def get_music_settings(self) -> Dict[str, Any]:
        """The `[music]` settings the Create panel's and the player's settings form show, as
        their readers resolve them now (`settings.get_music_settings` says when each written
        value is in force)."""
        try:
            getter = getattr(self.settings, "get_music_settings", None)
            if not callable(getter):
                raise MusicJobError("unavailable", "the backend build has no music settings form support")
            return {"status": "ok", **await asyncio.to_thread(getter)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def save_music_settings(self, config: Any = None) -> Dict[str, Any]:
        """Write the `[music]` settings the two music forms save: `config` names the keys
        `get_music_settings` answers; a key left out keeps its stored value. A key this form
        does not own, or a value its reader would silently replace, is refused with the key
        named and nothing is written — the two checks this layer can do (`describe_alias`
        against the loaded providers, `yue2_instrumental_adapter` against the adapters
        folders) run before `settings.set_music_settings` validates the rest."""
        try:
            if not isinstance(config, dict):
                raise _bad("invalid_params", "config", "an object of [music] keys")
            getter = getattr(self.settings, "get_music_settings", None)
            if not callable(getter):
                raise MusicJobError("unavailable", "the backend build has no music settings form support")
            unknown = set(config) - set(getter()) - {"status"}
            if unknown:
                raise MusicJobError("invalid_params", f"unknown [music] key(s): {', '.join(sorted(unknown))}",
                                    field="config")
            self._music_settings_check_describe_alias(config)
            # The value in force after the save: the one sent, else the stored one (a key left out keeps it).
            word = (config["describe_alias"] if "describe_alias" in config
                    else self._music_config_value("describe_alias", "auto"))
            shadowed = self._music_describe_shadowed_alias(word)
            await asyncio.to_thread(self._music_settings_check_instrumental_adapter, config)
            try:
                await asyncio.to_thread(
                    self.settings.set_music_settings,
                    **{k: v for k, v in config.items() if k != "status"})
            except (ValueError, TypeError) as exc:
                raise MusicJobError("invalid_params", str(exc), field="config") from exc
            if self._vocal_separator_instance is not None and not self._vocal_separator_instance.alive():
                self._vocal_separator_instance.reload_config()
            warnings = [self._music_describe_shadow_note(shadowed)] if shadowed else []
            for warning in warnings:
                logger.warning("music: describe_alias %s saved, but %s", str(word).strip() or "auto", warning)
            return {"status": "ok", "message": " ".join(["Music settings saved."] + [f"Warning: {w}." for w in warnings]),
                    **({"warnings": warnings} if warnings else {}), **await asyncio.to_thread(getter)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def start_music_engine(self, engine: Any = None, backbone: Any = None) -> Dict[str, Any]:
        """Start an engine by hand (`engine`: yue2, acestep or audiocpp; the default when omitted;
        also the way out of an `error` state). For yue2, `backbone` (`stock`)
        picks the backbone; without it the running one, else `[music] yue2_backbone`. Only
        one music engine is on the card at a time: the other is stopped when idle, and the
        start is refused (`engine_busy`) while it runs a job. Anything idle with no queue behind
        it may be unloaded for the start, on the terms a queued music job gets from the card
        lease (ADR-052 S4, Mike's call 2026-11-24): an idle Whisper model, an idle local LLM
        engine when swapping is on. A busy holder, or one with a queue, refuses it at once,
        named (`card_busy`); the person stops that holder first. A refusal before the grant
        (`engine_busy` from the first check, `card_busy`) stops nothing; once the lease has let an
        idle holder go, a later refusal (the switch lock taken, or the other engine made busy, in
        the short window before `exclusive`) leaves that holder unloaded. Slow: it waits for the
        holders to let go and for /health."""
        try:
            chosen = self._music_engine(engine)
            if backbone is not None and chosen.KEY != js.ENGINE_YUE2:
                raise MusicEngineError("invalid_params", "backbone is a yue2 option")
            busy = self._music_engine_job(chosen.KEY)
            running_backbone = getattr(chosen, "running_backbone", None)
            if busy and backbone is not None and running_backbone and backbone != running_backbone:
                raise MusicEngineError("engine_busy", f"music job {busy} is using {chosen.DISPLAY} with the "
                                                      f"{running_backbone} backbone; cancel it first")
            if getattr(self._music_runner_instance, "aligning_engine", None) == chosen.KEY:
                # The job keeps this engine's grant for Whisper: a start now would load beside it.
                raise MusicEngineError("engine_busy", f"Whisper is hearing a music job's takes on {chosen.DISPLAY}'s "
                                                      "card (lyrics aligned, or a same-style job's words); start it "
                                                      "when that is done")
            engines = self._music_engine_set()
            # The other music engine first, as a check only: a busy one refuses (`engine_busy`); an
            # idle one is left running, and stopped below once the card is granted, so a start refused
            # here or at the card step has stopped nothing. (A refusal from `exclusive` below, in the
            # window after the grant, can follow an idle holder the lease already let go.)
            engines.refuse_while_switching(chosen.KEY)
            # Then the card (ADR-052 section 3.2): asked for before any lock. It is refused at once,
            # naming the holder (`card_busy`), when a holder is busy or has a queue behind it; when
            # every holder is idle with no queue the lease lets them go (an idle Whisper model, the
            # other music engine, a local LLM engine with swapping on) and waits for that, bounded.
            # A grant the runner's job holds on this engine is its own and is granted again.
            await chosen._card_for_a_start("start by hand", yields_idle=True)
            try:
                async with engines.exclusive(chosen.KEY, wait=False):
                    if chosen.KEY == js.ENGINE_YUE2:
                        await chosen.start(backbone=backbone)
                    else:
                        await chosen.start()
            finally:
                # A start by hand that brought no child up keeps no grant.
                chosen.card_lease.release_when_empty("a start by hand that did not start", holds=chosen.alive)
            return {"status": "ok", "engine": chosen.details()}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def stop_music_engine(self, engine: Any = None, force: Any = False) -> Dict[str, Any]:
        """Stop an engine by hand to free the card (`engine`: yue2, acestep or audiocpp; the default
        when omitted). Refused (`engine_busy`) while a job runs on it, unless `force` (the
        job then fails). A job that only waits for the card holds nothing on the engine, so it
        does not block the stop (the idle engine it waits behind is what the person stops)."""
        try:
            chosen = self._music_engine(engine)
            busy = self._music_engine_job(chosen.KEY)
            if busy and force is not True and await self._music_job_holds_the_card(busy):
                return {"status": "error", "code": "engine_busy",
                        "message": f"music job {busy} is using {chosen.DISPLAY}; cancel it first, or pass force"}
            stopped = await chosen.stop("ui_stop")
            return {"status": "ok", "stopped": stopped, "engine": chosen.details()}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def install_music_model_files(self, engine: Any = None) -> Dict[str, Any]:
        """Ask the owner to download an engine's model files (`engine`: yue2, acestep, vocal_separator, or an
        audio.cpp package: `mel_band_roformer`, `acemusic`, `yue2-rs-ftw-4.6b-v2` or `yue2-rs-ftw-4.6b`; the
        default engine when omitted), or the audio.cpp server itself (`audiocpp`, `managers/audiocpp_fetcher.py`): the Create
        panel's "Install model files" and the engine settings' Download buttons. It raises the model download
        consent dialog (`model_download_required` for the set's download name, with the weights' `licence`; an
        audio.cpp package's purpose names the precision `[music] audiocpp_<package>_precision` chooses); the
        confirm (`download_model`) fetches the pinned files with progress, resuming a cut file
        (`managers/music_model_fetcher.py`). The press is the owner's own request, so it is asked again each
        time and clears an earlier "don't remind me" (`reset_decline`). Files already present are answered at
        once with no dialog; a second press while the download runs gets the "already downloading" answer. Of the
        engine programs only the audio.cpp server is downloaded here; yue2.cpp and acestep.cpp are not."""
        from ..managers import music_model_fetcher
        try:
            if engine == AUDIOCPP_KEY:
                return await self._music_install_audiocpp_server()
            if engine == "vocal_separator":
                chosen = self._music_vocal_separator()
                models = music_model_fetcher.for_engine(chosen.KEY)
            elif isinstance(engine, str) and engine in music_model_fetcher.AUDIOCPP_PACKAGE_SETS:
                chosen = self._music_engine("audiocpp")
                models = music_model_fetcher.AUDIOCPP_PACKAGE_SETS[engine]
            else:
                chosen = self._music_engine(engine)
                models = music_model_fetcher.for_engine(chosen.KEY)
            name = models.DOWNLOAD_NAME
            service = self.model_download_service
            if not service.claim(name):
                return {"status": "error", "code": "already_downloading",
                        "message": service.already_downloading(name)["error"], "download_name": name}
            service.release(name)
            if not (await asyncio.to_thread(chosen.install_info)).get("binary_present"):
                # Model files with nothing to run them: the program comes first (Zcode #177, 5).
                on_audiocpp = chosen.KEY == AUDIOCPP_KEY
                return {"status": "error", "code": "program_missing", "download_name": name,
                        "message": (await asyncio.to_thread(chosen.installed_problem) if on_audiocpp else
                                    f"the {chosen.DISPLAY} program is not installed here, so its model "
                                    "files are not offered; DPC cannot install the program yet")}
            config = models.download_config(self.settings)
            if await asyncio.to_thread(models.is_present, config):
                await asyncio.to_thread(models.drop_parts_of_present, config)   # Zcode #195
                return {"status": "ok", "download_name": name, "asked": False,
                        "message": f"the {chosen.DISPLAY} model files are already in {config['models_dir']}"}
            asked = await service.reset_decline(name)
            return {"status": "ok", "download_name": name, "asked": asked}
        except Exception as exc:
            return _error(exc)

    async def _music_install_audiocpp_server(self) -> Dict[str, Any]:
        """Ask the owner to download DPC's pinned audio.cpp server (`install_music_model_files("audiocpp")`).
        Refused with the reason when `[music] audiocpp_binary` names another server (the pin would not be the
        one started) or DPC has no build for this machine."""
        from ..managers import audiocpp_fetcher
        chosen = self._music_engine(AUDIOCPP_KEY)
        name = audiocpp_fetcher.DOWNLOAD_NAME
        service = self.model_download_service
        if not service.claim(name):
            return {"status": "error", "code": "already_downloading",
                    "message": service.already_downloading(name)["error"], "download_name": name}
        service.release(name)
        info = await asyncio.to_thread(chosen.install_info)
        if info["binary_present"]:
            return {"status": "ok", "download_name": name, "asked": False,
                    "message": "the audio.cpp server is already here"}
        if info["download_name"] is None:
            return {"status": "error", "code": "not_offered", "download_name": name,
                    "message": await asyncio.to_thread(chosen.installed_problem)}
        return {"status": "ok", "download_name": name, "asked": await service.reset_decline(name)}

    async def _music_hide_for_discard(self, take: Dict[str, Any]) -> Dict[str, Any]:
        """Decision 35: Discard removes the library entry (hides it); the file stays. A
        failure here never undoes the take's decision."""
        track_id = take.get("library_track_id")
        if not track_id:
            return {"library_hidden": False, "library_reason": "the take has no library entry"}
        try:
            await (await self._music()).set_hidden(track_id, True)
            return {"library_hidden": True}
        except MusicLibraryError as exc:
            return {"library_hidden": False, "library_reason": exc.message}
        except Exception as exc:
            logger.exception("music: hiding the discarded take's library entry failed")
            return {"library_hidden": False, "library_reason": str(exc)}

    @slow_command
    async def get_music_capabilities(self) -> Dict[str, Any]:
        try:
            store = await self._music_jobs()
            # The report probes the engines and reads their files: off the loop.
            report = await asyncio.to_thread(store.capabilities.report)
            # ADR-054 S1: the connected peers' kept reports, as `remote_node` compute sources.
            coordinator = getattr(self, "p2p_coordinator", None)
            peers = coordinator.peer_music_reports() if coordinator is not None else {}
            return {"status": "ok", "capabilities": merge_peer_reports(report, peers)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def query_remote_music_capabilities(self, node_id: Optional[str] = None,
                                              timeout: float = 10.0) -> Dict[str, Any]:
        """Ask one connected peer (`node_id`), or every connected peer, which music steps it
        shares (ADR-054 S1), then answer the merged capability report. A peer that refuses
        or does not answer is dropped from it; `peers` says how each answered."""
        coordinator = getattr(self, "p2p_coordinator", None)
        if coordinator is None:
            return await self.get_music_capabilities()
        targets = [node_id] if node_id else list(self.p2p_manager.peers)
        answers = await asyncio.gather(
            *(coordinator.request_music_capabilities_from_peer(p, timeout=float(timeout)) for p in targets),
            return_exceptions=True)
        peers = {}
        for peer_id, answer in zip(targets, answers):
            if isinstance(answer, BaseException) or answer.get("status") != "success":
                (self.peer_metadata.get(peer_id) or {}).pop("music_capabilities", None)
                peers[peer_id] = {"status": "error", "code": "" if isinstance(answer, BaseException)
                                  else answer.get("code", "")}
            else:
                peers[peer_id] = {"status": "success"}
        merged = await self.get_music_capabilities()
        if merged.get("status") == "ok":
            merged["peers"] = peers
        return merged

    # -- the describer of a same-style song (music/describe.py) -------------------------------

    def _music_describe_alias(self) -> Tuple[Optional[str], str]:
        """`(alias, reason)` of the describer `[music] describe_alias` chooses: `mp_describe.AUDIOCPP_ALIAS` when it is
        Music Flamingo 2601 on audio.cpp, an alias of a loaded provider, or `(None, why)` when there is none.
        `audiocpp` is strict: audio.cpp or nothing, with the reason, never an alias behind the person's back. `auto`
        (the default) is audio.cpp's Music Flamingo 2601 where its server and package are here and usable (Mike's call,
        team chat 1010), else `music_flamingo` when that alias is loaded, with the reason audio.cpp was not used in
        the words. A named alias is that alias."""
        raw = self._music_config_value("describe_alias", "auto")
        text = str(raw).strip() if raw is not None else "auto"
        providers = dict(getattr(getattr(self, "llm_manager", None), "providers", None) or {})
        if text.lower() in mp_describe.DESCRIBE_OFF_WORDS:
            return None, "the describer is turned off ([music] describe_alias none)"
        if text.lower() == mp_describe.AUDIOCPP_ALIAS:
            problem = self._music_describe_audiocpp_problem()
            if problem:
                return None, (f"the describer is set to audio.cpp ([music] describe_alias {mp_describe.AUDIOCPP_ALIAS}), "
                              f"which cannot run: {problem}")
            return mp_describe.AUDIOCPP_ALIAS, (f"{ac.MUSIC_FLAMINGO_NAME} on audio.cpp "
                                                f"([music] describe_alias {mp_describe.AUDIOCPP_ALIAS})")
        if text.lower() == "auto":
            problem = self._music_describe_audiocpp_problem()
            if not problem:
                return mp_describe.AUDIOCPP_ALIAS, (f"{ac.MUSIC_FLAMINGO_NAME} on audio.cpp "
                                                     "([music] describe_alias auto)")
            not_used = f"audio.cpp's {ac.MUSIC_FLAMINGO_NAME} is not used: {problem.rstrip('.')}"
            if mp_describe.DEFAULT_DESCRIBE_ALIAS in providers:
                return mp_describe.DEFAULT_DESCRIBE_ALIAS, f"{mp_describe.DEFAULT_DESCRIBE_ALIAS} (the default); {not_used}"
            return None, (f"no describer: [music] describe_alias is auto and no {mp_describe.DEFAULT_DESCRIBE_ALIAS} "
                          f"provider is loaded; {not_used}")
        if text not in providers:
            return None, f"the describe alias {text!r} is not a loaded provider"
        return text, f"{text} ([music] describe_alias)"

    def _music_describe_is_auto(self) -> bool:
        raw = self._music_config_value("describe_alias", "auto")
        return (str(raw).strip().lower() if raw is not None else "auto") == "auto"

    def _music_describe_audiocpp_problem(self) -> Optional[str]:
        """Why the describer cannot run on audio.cpp here, without paths, or None when the server and Music Flamingo
        2601's package are both here (`AudioCppServer.music_flamingo_problem`), and a run has not refused the package as
        it stands (`_music_describe_audiocpp_refused`: the pinned file's hash is checked at the run, not here, because
        hashing the package would block the capability report)."""
        try:
            engine = self._music_engine_set().find(AUDIOCPP_KEY)
        except Exception:
            engine = None
        if engine is None:
            return "audio.cpp is not available in this build"
        try:
            problem = engine.music_flamingo_problem()
        except Exception:
            logger.debug("music: checking audio.cpp for the describer failed", exc_info=True)
            return "audio.cpp could not be checked"
        if problem:
            return problem
        refused = self.__dict__.get("_music_describe_audiocpp_refused")
        if refused:
            try:
                stat = engine.package_path(ac.MUSIC_FLAMINGO_PRECISIONS[ac.MUSIC_FLAMINGO_PRECISION].package).stat()
                same = (stat.st_size, stat.st_mtime_ns) == refused[1]
            except OSError:
                same = False
            if same:
                return refused[0]
            self.__dict__.pop("_music_describe_audiocpp_refused", None)   # the file changed: ask again
        return None

    def _music_describe_audiocpp_refuse(self, engine: Any, problem: str) -> None:
        """Keep a run's refusal of the package (`problem`) until the file changes, so the next choice and the report say
        it instead of asking the same hash again. No audio.cpp (None) has no package file to remember."""
        if engine is None:
            return
        try:
            stat = engine.package_path(ac.MUSIC_FLAMINGO_PRECISIONS[ac.MUSIC_FLAMINGO_PRECISION].package).stat()
        except OSError:
            return
        self.__dict__["_music_describe_audiocpp_refused"] = (problem.rstrip("."), (stat.st_size, stat.st_mtime_ns))

    def _music_describer(self) -> Tuple[Any, str]:
        """The describer's provider and alias, or `DescribeError` naming why there is none. A describer on audio.cpp is
        no provider: `_music_describe_source` runs it by itself (`_music_describe_on_audiocpp`)."""
        alias, reason = self._music_describe_alias()
        if alias is None:
            raise mp_describe.DescribeError("no_describer", reason)
        if alias == mp_describe.AUDIOCPP_ALIAS:
            raise mp_describe.DescribeError("no_describer", "the describer runs on audio.cpp, not as a provider")
        provider = dict(getattr(getattr(self, "llm_manager", None), "providers", None) or {}).get(alias)
        supports = getattr(provider, "supports_audio", None)
        try:
            ok = bool(callable(supports) and supports())
        except Exception:
            ok = False
        if not ok:
            raise mp_describe.DescribeError("no_audio", f"the describe alias {alias!r} takes no audio (a llama-server "
                                                        "alias with mmproj_kind audio is the describer's engine)")
        return provider, alias

    def _music_describer_status(self) -> Dict[str, Any]:
        """The capability report's `features.describe` (`MusicCapabilities.describer_status`). On audio.cpp `alias` is
        None (it is no provider's alias) and `runs_on` says `audio.cpp`; under `auto` the reason names why audio.cpp is
        not used when an alias describes instead."""
        said = ("describes the source (genre, tags, instruments, vocals, tempo, key, time signature, mood); it never "
                "ranks a take")
        alias, reason = self._music_describe_alias()
        shadowed = self._music_describe_shadowed_alias(self._music_config_value("describe_alias", "auto"))
        shadow = f"; {self._music_describe_shadow_note(shadowed)}" if shadowed else ""
        if alias == mp_describe.AUDIOCPP_ALIAS:
            return {"status": "supported", "alias": None, "runs_on": js.RUNS_ON_AUDIOCPP,
                    "reason": f"{ac.MUSIC_FLAMINGO_NAME} on audio.cpp {said}{shadow}"}
        try:
            _provider, alias = self._music_describer()
        except mp_describe.DescribeError as exc:
            return {"status": "unsupported", "alias": None, "runs_on": None, "reason": exc.message + shadow}
        note = reason.split("; ", 1)[1] if self._music_describe_is_auto() and "; " in reason else ""
        return {"status": "supported", "alias": alias, "runs_on": js.RUNS_ON_LLAMA_SERVER,
                "reason": f"{alias} {said}" + (f"; {note}" if note else "") + shadow}

    async def _music_describe_source(self, path: Path, content_hash: Optional[str], source_s: float, work_dir: Path,
                                     *, refresh: bool = False) -> Dict[str, Any]:
        """A `done` description of the audio at `path` (`describe.describe_audio`): the one kept for its hash unless
        `refresh`, else asked of the describer and kept (a description whose free answer came back blank is not
        kept, `describe.free_answer_blank`). One at a time. `DescribeError` when it cannot be made."""
        home = self.settings.dpc_home_dir
        lock = self.__dict__.setdefault("_music_describe_lock", asyncio.Lock())
        async with lock:
            if not refresh:
                kept = await asyncio.to_thread(mp_describe.read_cached, home, content_hash)
                if kept is not None:
                    return {**kept, "cached": True}
            doc = None
            if self._music_describe_alias()[0] == mp_describe.AUDIOCPP_ALIAS:
                try:
                    doc = await self._music_describe_on_audiocpp(Path(path), content_hash, source_s, work_dir)
                except mp_describe.DescribeError as exc:
                    # Under `auto` a package the run refuses (not the pinned file) is the describer's absence, not the
                    # describer's failure: the alias describes, as it did before audio.cpp could, and the refusal stays
                    # in the report until the file changes. `audiocpp` is strict and raises.
                    if exc.code != "no_describer" or not self._music_describe_is_auto():
                        raise
                    engine = self._music_engine_set().find(AUDIOCPP_KEY)
                    self._music_describe_audiocpp_refuse(engine, exc.message.split("which cannot run: ", 1)[-1])
                    if self._music_describe_alias()[0] in (None, mp_describe.AUDIOCPP_ALIAS):
                        raise
                    logger.warning("music: Describe on audio.cpp was refused under describe_alias auto, "
                                   "describing with %s: %s", self._music_describe_alias()[0], exc.message)
            if doc is None:
                provider, alias = self._music_describer()
                doc = await mp_describe.describe_audio(provider, alias, Path(path), source_s=source_s,
                                                       content_hash=content_hash, work_dir=work_dir)
            if content_hash:
                try:
                    await asyncio.to_thread(mp_describe.write_cached, home, doc)
                except OSError:
                    logger.warning("music: the description of %s was not kept", content_hash, exc_info=True)
            return {**doc, "cached": False}

    async def _music_describe_on_audiocpp(self, path: Path, content_hash: Optional[str], source_s: float,
                                          work_dir: Path) -> Dict[str, Any]:
        """The description of the audio at `path` by Music Flamingo 2601 on audio.cpp (`[music] describe_alias
        audiocpp`): `describe.describe_audio` over an `AudioCppDescriber`, all inside one use of audio.cpp's lease
        `music:audiocpp` and one start of the server, so the model is loaded once for every window and both turns.
        The package's sha256 is checked against its pin first (hashed once per size and mtime). It follows
        `_music_transcribe_on_audiocpp`'s way with the card: a job's own use of it (`card_lease.asked_beside`) is
        joined, another music engine is waited for and stopped, a cancel or a timed-out request stops the server
        without the unload, and beside a job on another engine the server is stopped when the run ends. Inside a turn's
        `a_card_borrow()` the lease borrows the card from the turn's own alias (`card_lease._borrow_for`). `DescribeError`:
        `no_describer` when the server or the package is missing or is not the pinned file, `card_busy` when the card
        was not borrowed (the turn's limit, its deadline, another holder or a request waiting), `failed` for the rest."""
        from ..managers import card_lease

        try:
            engine = self._music_engine_set().find(AUDIOCPP_KEY)
        except Exception:
            engine = None
        if engine is None:
            raise mp_describe.DescribeError("no_describer", "audio.cpp is not available in this build")
        precision = ac.MUSIC_FLAMINGO_PRECISIONS[ac.MUSIC_FLAMINGO_PRECISION]
        problem = await asyncio.to_thread(engine.music_flamingo_problem)
        if not problem:
            problem = await asyncio.to_thread(engine.package_pin_problem, ac.MUSIC_FLAMINGO_PACKAGE_KEY, precision)
        if problem:
            raise mp_describe.DescribeError(
                "no_describer", f"the describer is set to audio.cpp, which cannot run: {problem.rstrip('.')}")
        registration = engine.music_flamingo_registration()
        purpose = "music Describe source"
        holder = card_lease.asked_beside()   # the job whose use of the card this call is part of, if any
        uses = engine.card_lease._uses
        own_use = uses[0] if holder is engine.card_lease and len(uses) == 1 else None
        stop_why = "swap"
        on_the_server = False   # a request of this call is being run by the server: only then does a cancel leave a run

        async def ask(wav: Path, request: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal on_the_server, stop_why

            def request_goes_out() -> None:
                nonlocal on_the_server
                on_the_server = True
            try:
                result = await engine.run_task(
                    ac.MUSIC_FLAMINGO_MODEL_ID, request, source=wav, rate=ac.MUSIC_FLAMINGO_INPUT_RATE, channels=1,
                    timeout_s=mp_describe.AUDIOCPP_RUN_TIMEOUT_S, on_sent=request_goes_out)
            except asyncio.CancelledError:
                raise   # the run may still be there
            except Exception as exc:
                if on_the_server and isinstance(exc, MusicEngineError) and ac._timed_out(exc):
                    stop_why = ac.CANCEL_STOP   # the request gave up waiting and the server runs it on
                    raise
                on_the_server = False
                raise
            on_the_server = False
            return result

        describer = mp_describe.AudioCppDescriber(ask, model=ac.MUSIC_FLAMINGO_PACKAGE.stem)
        mine: Any = None   # this call's own use of the lease, once it is open

        async def stop_before_the_use_ends() -> None:
            # Inside the use, as `AudioCppTranscriber` stops inside its own: a contender waiting in the lease line
            # is granted the card the moment the use ends, and must not find a server still running our abandoned
            # request. The grant stays (`keep_the_card`) until `release_when_empty` below returns it with the stop.
            # A cancel again during the stop does not cut it short (`ac.stop_shielded_from_a_cancel`).
            if holder is not None and holder is not engine.card_lease and engine.alive():
                # Beside a job on another engine: the card goes back to that job, not to a warm audio.cpp.
                await ac.stop_shielded_from_a_cancel(engine, stop_why, keep_the_card=True, what=purpose)
            elif (stop_why == ac.CANCEL_STOP and on_the_server and engine.alive()
                  and not any(use is not own_use and use is not mine for use in uses)):
                await ac.stop_shielded_from_a_cancel(engine, stop_why, keep_the_card=True,
                                                     what=f"an abandoned {purpose}")

        try:
            # The lease names a size only when it was measured (ADR-052 L11); Music Flamingo's is not.
            async with engine.in_use(purpose, vram_mib=precision.vram_mib):
                mine = uses[-1] if uses else None
                try:
                    if holder is not None:
                        await engine.start(models=[registration])   # the job's engine is stopped: waiting for it is waiting on itself
                    else:
                        async with self._music_engine_set().exclusive(AUDIOCPP_KEY):
                            await engine.start(models=[registration])
                    doc = await mp_describe.describe_audio(
                        describer, mp_describe.AUDIOCPP_ALIAS, Path(path), source_s=source_s,
                        content_hash=content_hash, work_dir=work_dir)
                except asyncio.CancelledError:
                    stop_why = ac.CANCEL_STOP   # a cancel's run is still on the server: stop without waiting for the unload
                    raise
                finally:
                    await stop_before_the_use_ends()
        except (card_lease.LeaseWouldWaitOnItself, card_lease.LeaseWaitedTooLong) as exc:
            # A turn's description borrows the card from the turn's own alias (rule 9, `card_lease._borrow_for`);
            # translate to turn-borrow `card_busy` only inside an active turn borrow (`_CARD_BORROW` + live
            # `_CARD_HOLD`). Calls from the Music Player or `_music_describe_for_job` outside a turn let the
            # refusal propagate without turn-borrow wording.
            if card_lease._sup.in_card_borrow():
                raise mp_describe.DescribeError("card_busy", _card_busy_for_a_description(exc)) from exc
            raise
        except MusicEngineError as exc:
            raise mp_describe.DescribeError("failed", f"audio.cpp: {exc.message}") from exc
        finally:
            # A grant this call opened that brought no server up goes back; a running server keeps it for the idle
            # stop, and the job's own open use keeps its grant.
            engine.card_lease.release_when_empty("music: audio.cpp's run ended with no engine running",
                                                 holds=engine.alive)
        return doc

    async def _music_describe_for_job(self, path: Path, content_hash: Optional[str], source_s: float,
                                      work_dir: Path) -> Dict[str, Any]:
        """The runner's describer (`similar._describe_for_job`): a description, or the record of why there is none
        (`skipped` without a describer, `failed` when it ran and failed); never raises."""
        try:
            return await self._music_describe_source(path, content_hash, source_s, work_dir)
        except mp_describe.DescribeError as exc:
            if exc.code in ("no_describer", "no_audio"):
                return mp_describe.skipped(exc.message, content_hash)
            alias, _why = self._music_describe_alias()
            return mp_describe.failed(exc.message, alias, content_hash)

    @staticmethod
    def _describe_suggestion(doc: Mapping[str, Any]) -> Dict[str, Any]:
        """What the Create form fills from a description (`caption` and `keep` values)."""
        answer = doc.get("answer") or {}
        keep = {k: v for k in js.KEEP_FROM_SOURCE_KEYS
                if (v := mp_describe.keep_value(k, answer)) is not None}
        return {"caption": answer.get("style") or "", "keep": keep}

    @slow_command
    async def describe_music_track(self, track_id: Any = None, refresh: Any = False) -> Dict[str, Any]:
        """The form's "Describe source": `{track_id, description, suggestion: {caption, keep}}`, where `description`
        is the describer's record (`describe.py`: `answer`, `alias`, `model`, `windows`, `cached`) and `suggestion`
        what the form fills (the style line, and each Keep value the description gives). Errors: `invalid_params`,
        `invalid_source` (no such track, its file missing), `track_not_ready` (still being hashed),
        `no_describer`, `no_audio`, `decode_failed`, `failed` (the answer was not the schema's), `card_busy` (asked in
        a turn whose card was not borrowed for it)."""
        try:
            tid = _need_str(track_id, "track_id", "invalid_params")
            if not isinstance(refresh, bool):
                raise MusicJobError("invalid_params", "refresh must be true or false", field="refresh")
            library = await self._music()
            try:
                entry = library.get_entry(tid)
            except MusicLibraryError:
                raise MusicJobError("invalid_source", f"no library track {tid!r}", field="track_id")
            path = library.get_track_path(tid)
            if entry.get("missing") or path is None or not Path(path).is_file():
                raise MusicJobError("invalid_source", "the track's file is missing; relink or rescan it first",
                                    field="track_id")
            content_hash = entry.get("content_hash")
            if not content_hash:
                raise MusicJobError("track_not_ready", "the track's audio is still being hashed; describe it again in "
                                                       "a moment", field="track_id")
            source_s = mp_describe.seconds_or_none(entry.get("duration_s"))
            if source_s is None:
                raise MusicJobError("track_not_ready", "the track's length is not known yet", field="track_id")
            work = self.settings.dpc_home_dir / "temp" / "music-describe"
            doc = await self._music_describe_source(Path(path), content_hash, source_s, work, refresh=refresh)
            return {"status": "ok", "track_id": tid, "description": doc,
                    "suggestion": self._describe_suggestion(doc)}
        except mp_describe.DescribeError as exc:
            return _error(MusicJobError(exc.code, exc.message))
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def describe_music_take(self, take_id: Any = None, refresh: Any = False) -> Dict[str, Any]:
        """Agent-facing describer for a generated take (including unpromoted takes):
        `{take_id, description, suggestion: {caption, keep}}`. Not exposed on `MUSIC_COMMANDS`."""
        try:
            tid = _need_str(take_id, "take_id", "invalid_params")
            if not isinstance(refresh, bool):
                raise MusicJobError("invalid_params", "refresh must be true or false", field="refresh")
            store = await self._music_jobs()
            take = await asyncio.to_thread(store.get_take, tid)
            file = take.get("file") or {}
            path = path_of_file_uri(file.get("uri"))
            if path is None or not await asyncio.to_thread(path.is_file):
                raise MusicJobError("invalid_source", "the take's file is missing", field="take_id")
            content_hash = file.get("content_hash")
            if not content_hash:
                raise MusicJobError("track_not_ready", "the take's audio hash is not recorded yet", field="take_id")
            source_s = mp_describe.seconds_or_none(file.get("duration_s"))
            if source_s is None:
                raise MusicJobError("track_not_ready", "the take's length is not known yet", field="take_id")
            work = self.settings.dpc_home_dir / "temp" / "music-describe"
            doc = await self._music_describe_source(Path(path), content_hash, source_s, work, refresh=refresh)
            return {"status": "ok", "take_id": tid, "description": doc,
                    "suggestion": self._describe_suggestion(doc)}
        except mp_describe.DescribeError as exc:
            return _error(MusicJobError(exc.code, exc.message))
        except Exception as exc:
            return _error(exc)

    async def _music_grid_report(self, path: Optional[Path], content_hash: Optional[str], start_s: Any,
                                 end_s: Any) -> Dict[str, Any]:
        """`{grid: grid_report, cached}` from the spectrogram grid, or `{grid_error: {code, message}}`
        when it cannot be read (no file, no ffmpeg, nothing decoded): said, never filled in."""
        tools = (await self._music())._tools
        try:
            doc, cached = await asyncio.to_thread(load_grid, path, content_hash, self.settings.dpc_home_dir, tools)
            return {"grid": grid_report(doc, start_s, end_s), "grid_cached": cached}
        except PeaksError as exc:
            return {"grid_error": {"code": exc.code, "message": exc.message}}

    @staticmethod
    def _inspect_window(start_s: Any, end_s: Any) -> None:
        """The window check before anything is read or measured."""
        try:
            check_window(start_s, end_s)
        except PeaksError as exc:
            raise MusicJobError("invalid_params", exc.message)

    @slow_command
    async def inspect_music_track(self, track_id: Any = None, start_s: Any = None, end_s: Any = None) -> Dict[str, Any]:
        """Agent-facing (`music_inspect_track`): what the spectrogram grid says about a library track
        or its `start_s..end_s` (`spectrogram.grid_report`), and the track's ebur128 loudness, which is
        of the whole track (`loudness_scope: "whole"`; cached by content hash as for the review's
        Source). A grid or a loudness that cannot be had is `grid_error` / `loudness_error`. Not on
        `MUSIC_COMMANDS`. Errors: `invalid_params`, `unknown_track`."""
        try:
            tid = _need_str(track_id, "track_id", "invalid_params")
            self._inspect_window(start_s, end_s)
            library = await self._music()
            entry = library.get_entry(tid)
            path = library.get_track_path(entry["id"])
            out: Dict[str, Any] = {"status": "ok", "track_id": entry["id"], "loudness_scope": "whole",
                                   **await self._music_grid_report(path, entry.get("content_hash"), start_s, end_s)}
            try:
                record, cached = await asyncio.to_thread(
                    track_loudness, path, entry.get("content_hash"), self.settings.dpc_home_dir, library._tools)
                out.update(loudness=record, loudness_source="cached" if cached else "measured")
            except LoudnessError as exc:
                out["loudness_error"] = str(exc)
            return out
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def inspect_music_take(self, take_id: Any = None, start_s: Any = None, end_s: Any = None) -> Dict[str, Any]:
        """Agent-facing (`music_inspect_track`), as `inspect_music_track` for a take (promoted or not):
        the grid of the take's own file, its loudness record (measured and recorded now when it has
        none, as `measure_music_take_loudness` does) and its stage-1 QA summary. Not on
        `MUSIC_COMMANDS`. Errors: `invalid_params`, `not_found`."""
        try:
            tid = _need_str(take_id, "take_id", "invalid_params")
            self._inspect_window(start_s, end_s)
            store = await self._music_jobs()
            take = await asyncio.to_thread(store.get_take, tid)
            file = take.get("file") or {}
            path = path_of_file_uri(file.get("uri"))
            out: Dict[str, Any] = {"status": "ok", "take_id": tid, "loudness_scope": "whole",
                                   "qa_summary": qa_summary(take, await self._lyrics_of_a_capped_take(take)),
                                   **await self._music_grid_report(path, file.get("content_hash"), start_s, end_s)}
            record = take.get("loudness")
            if isinstance(record, dict) and isinstance(record.get("lufs_i"), (int, float)):
                out.update(loudness=record, loudness_source="take record")
            elif path is None:
                out["loudness_error"] = "the take has no local file to measure"
            else:
                try:
                    record = await asyncio.to_thread(measure_loudness, path, (await self._music())._tools)
                    await asyncio.to_thread(store.set_take_loudness, tid, record)
                    out.update(loudness=record, loudness_source="measured")
                except LoudnessError as exc:
                    out["loudness_error"] = str(exc)
            return out
        except Exception as exc:
            return _error(exc)

    async def _music_edit_source(self, track_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """What the job store needs of an edit's track (`MusicJobStore.create_job` `source`): its kind,
        audio hash and length, from the library; None when the id is not a track."""
        if not track_id:
            return None
        library = await self._music()
        try:
            entry = library.get_entry(track_id)
        except MusicLibraryError:
            raise MusicJobError("invalid_source", f"no library track {track_id!r}", field="track_id")
        if entry.get("missing"):
            raise MusicJobError("invalid_source", "the track's file is missing; relink or rescan it first",
                                field="track_id")
        return {"kind": (entry.get("source") or {}).get("kind"), "content_hash": entry.get("content_hash"),
                "duration_s": entry.get("duration_s"), "title": entry.get("title")}

    async def _music_edit_comment(self, strs: Dict[str, Any], region: Any, requested_by: Any) -> None:
        """An edit proposed without a comment (an agent's request, or the UI sending the form) gets
        one: the region comment with the action and the text, on the original version, by the person
        or the agent that asked. `strs` is completed in place (`comment_id`, `base_version_id`,
        `prompt`)."""
        if strs.get("base_version_id") is None:
            strs["base_version_id"] = ORIGINAL_VERSION_ID
        if strs.get("comment_id") is not None or not isinstance(region, dict):
            return
        rb = requested_by if isinstance(requested_by, dict) else {}
        author = ({"kind": "agent", "name": str(rb.get("agent_id") or "agent")[:80]}
                  if rb.get("kind") == js.REQUESTER_AGENT else None)
        text = strs.get("prompt") or f"{strs.get('action')} (proposed without a note)"
        comment = await (await self._music_comments()).add(
            strs["track_id"], region.get("t_start"), region.get("t_end"), text, strs.get("action"), author=author)
        strs["comment_id"] = comment["id"]
        strs["prompt"] = comment["text"]
        self._music_broadcast("music_comments_updated", {"track_id": strs["track_id"]})

    async def _music_stored_lyrics(self, track_id: str) -> Optional[Dict[str, Any]]:
        """The track's stored lyrics (`mp.lyrics/1`) for an edit, or None; never asks the internet."""
        try:
            answer = await (await self._music_lyrics()).get(track_id)
        except Exception:
            return None
        lyrics = answer.get("lyrics") if isinstance(answer, dict) else None
        return lyrics if isinstance(lyrics, dict) else None

    async def _music_song_lyrics(self, track_id: str) -> List[Tuple[str, Optional[float]]]:
        """The track's stored lyrics as `(text, start)` lines, empty lines trimmed at both ends (as the params
        keep them), `[]` when it has none stored. A store that cannot be read is `lyrics_unreadable`, never
        taken for an absence (Zcode #188, finding 4)."""
        try:
            answer = await (await self._music_lyrics()).get(track_id)
        except Exception as exc:
            raise MusicJobError("lyrics_unreadable", f"the track's stored lyrics could not be read: {exc}"[:300],
                                field="lyrics")
        lyrics = answer.get("lyrics") if isinstance(answer, dict) else None
        pairs: List[Tuple[str, Optional[float]]] = []
        for ln in (lyrics or {}).get("lines") or [] if isinstance(lyrics, dict) else []:
            if isinstance(ln, dict):
                t = ln.get("t_start")
                ok = isinstance(t, (int, float)) and not isinstance(t, bool) and t >= 0
                pairs.append((str(ln.get("text") or "").rstrip("\r\n"), float(t) if ok else None))
        while pairs and not pairs[-1][0].strip():
            pairs.pop()
        while pairs and not pairs[0][0].strip():
            pairs.pop(0)
        return pairs

    async def _music_song_params(self, job_type: str, params: Dict[str, Any], track_id: Optional[str]) -> Dict[str, Any]:
        """A song job's params with the track's stored lyrics filled in where they are reused and not
        given (an agent may name `lyrics_mode: reuse` alone). A cover that does not name its lyrics mode
        reuses them when the track has some, else goes without (the core refuses `missing_lyrics` where
        the engine needs them). Lines given under `reuse` must be the stored ones, else
        `reuse_lyrics_differ` (Zcode #188, finding 1: the take inherits the source's licence only for its
        own lyrics); `lyrics_source` and a yue2 cover's `lyrics_times` are this door's to fill."""
        try:
            js.refuse_withdrawn_song(job_type, params)    # first: the engine is the answer, whatever the lyrics are
        except js.ParamsError as exc:
            raise MusicJobError("invalid_params", exc.message, field=exc.field)
        out = dict(params)
        out.pop("lyrics_source", None)
        out.pop("lyrics_times", None)
        mode = out.get("lyrics_mode", js.SONG_DEFAULT_LYRICS_MODE.get(job_type))
        if mode != "reuse" or not track_id:
            return out
        pairs = await self._music_song_lyrics(track_id)
        stored = [text for text, _t in pairs]
        if out.get("lyrics") is not None:
            given = out["lyrics"].splitlines() if isinstance(out["lyrics"], str) else out["lyrics"]
            if isinstance(given, list) and all(isinstance(x, str) for x in given):
                given = [x.rstrip("\r\n") for x in given]
                while given and not given[-1].strip():
                    given.pop()
                while given and not given[0].strip():
                    given.pop(0)
                if given != stored:
                    raise MusicJobError("reuse_lyrics_differ", "lyrics_mode reuse sends the track's own stored lyrics; "
                                        "the lines given differ from them (leave lyrics out to reuse the stored ones)",
                                        field="lyrics")
        if any(t.strip() for t in stored):
            out["lyrics"] = stored
            out["lyrics_source"] = "stored"
            engine = out.get("engine", js.SONG_DEFAULT_ENGINE.get(job_type))
            if job_type == js.COVER and engine == js.ENGINE_YUE2 and any(t is not None for _x, t in pairs):
                out["lyrics_times"] = [t for _x, t in pairs]
        elif job_type == js.COVER and "lyrics_mode" not in out:
            out["lyrics_mode"] = "none"
        return out

    async def _music_save_take_lyrics(self, track_id: str, lrc_text: str) -> None:
        """A cut-with-shift take's re-timed lyrics, stored as its own (decision 27)."""
        await (await self._music_lyrics()).save_manual(track_id, lrc_text)

    @staticmethod
    def _edit_check_job(
        store: MusicJobStore,
        params: Any,
        *,
        track_id: Optional[str],
        base_version_id: Optional[str],
        action: Optional[str],
        region: Optional[Dict[str, Any]],
        prompt: Optional[str],
        idempotency_key: Optional[str],
        requested_by: Any,
        request: Any,
        source: Any,
        agent_queue_max: Optional[int],
        turn_jobs_max: Optional[int],
    ) -> dict:
        """Probe `store.check_job` for an edit proposed without `comment_id`, trying any matching
        prior job's created `comment_id` first so retries in the same turn still match."""
        base = base_version_id or ORIGINAL_VERSION_ID
        clean_prompt = ((prompt or f"{action} (proposed without a note)").strip() if action else None)
        rb = requested_by if isinstance(requested_by, dict) else {"kind": js.REQUESTER_PERSON}
        canon_region = store._canonical_region(region)
        candidates: List[str] = []
        for j in store.list_jobs(job_type="edit"):
            if j.get("track_id") != track_id or j.get("base_version_id") != base or j.get("action") != action:
                continue
            if store._canonical_region(j.get("region")) != canon_region:
                continue
            if idempotency_key is not None and j.get("idempotency_key") != idempotency_key:
                continue
            if idempotency_key is None and rb.get("kind") == js.REQUESTER_AGENT:
                j_rb = js.requested_by_of(j)
                if (j_rb.get("kind") != js.REQUESTER_AGENT
                        or j_rb.get("agent_id") != rb.get("agent_id")
                        or j_rb.get("conversation_id") != rb.get("conversation_id")
                        or j_rb.get("turn_id") != rb.get("turn_id")):
                    continue
            if clean_prompt is not None and j.get("prompt") != clean_prompt:
                continue
            cid = j.get("comment_id")
            if isinstance(cid, str) and cid and cid not in candidates:
                candidates.append(cid)

        last_answer: Optional[dict] = None
        last_limit_exc: Optional[MusicJobError] = None
        for cid in candidates:
            try:
                ans = store.check_job(
                    "edit", params, track_id=track_id, base_version_id=base, comment_id=cid, action=action,
                    region=region, prompt=prompt, idempotency_key=idempotency_key, requested_by=requested_by,
                    request=request, source=source, agent_queue_max=agent_queue_max, turn_jobs_max=turn_jobs_max,
                )
            except MusicJobError as exc:
                if exc.code == "turn_job_limit":
                    last_limit_exc = exc
                    continue
                raise
            if ans.get("repeat"):
                return ans
            last_answer = ans
        if last_answer is not None:
            return last_answer
        if candidates and last_limit_exc is not None:
            raise last_limit_exc
        return store.check_job(
            "edit", params, track_id=track_id, base_version_id=base, comment_id="cmt_" + "0" * 16,
            action=action, region=region, prompt=prompt, idempotency_key=idempotency_key,
            requested_by=requested_by, request=request, source=source,
            agent_queue_max=agent_queue_max, turn_jobs_max=turn_jobs_max,
        )

    @slow_command
    async def propose_music_job(self, type: Any = None, params: Any = None, track_id: Any = None,
                                base_version_id: Any = None, comment_id: Any = None, action: Any = None,
                                region: Any = None, prompt: Any = None,
                                idempotency_key: Any = None, requested_by: Any = None,
                                request: Any = None, compute: Any = None) -> Dict[str, Any]:
        """Propose a job. `compute` (`{kind: "remote_node", node_id}`, ADR-054 S2) runs a
        `generate_from_text` job's engine step on that node. `requested_by` (`{kind: "person"|"agent", agent_id?, conversation_id?,
        turn_id?}`) says who asks; without it the person does (the UI door sends none). An
        agent's request is limited (`requester_queue_full`, `turn_job_limit`: `[music]
        agent_queue_max`, default 2, and `turn_jobs_max`, default 1, read on every call) and,
        with a `turn_id` and no `idempotency_key`, repeats return the same job.

        An `edit` (`track_id`, `action`, `region`, `prompt`) is checked against the library track
        (`listen_only_source`, `track_not_ready`); without a `comment_id` the region comment is made
        first, and `base_version_id` defaults to the original version. A song job (`generate_similar`,
        `cover`, `generate_from_lyrics`: `similar.py`) names its source `track_id`; the library's facts
        and, where they are reused, the stored lyrics fill its params."""
        try:
            job_type = _need_str(type, "type", "invalid_type")
            if not isinstance(params, dict):
                raise _bad("invalid_params", "params", "an object")
            if region is not None and not isinstance(region, dict):
                raise _bad("invalid_params", "region", "an object or null")
            strs = {k: _opt_str(v, k, "invalid_params") for k, v in (
                ("track_id", track_id), ("base_version_id", base_version_id), ("comment_id", comment_id),
                ("action", action), ("prompt", prompt), ("idempotency_key", idempotency_key))}
            if requested_by is not None and not isinstance(requested_by, dict):
                raise _bad("invalid_params", "requested_by", "an object or null")
            if request is not None and not isinstance(request, dict):
                raise _bad("invalid_params", "request", "an object or null")
            store = await self._music_jobs()
            queue_max, turn_max = self._music_agent_queue_max(), self._music_turn_jobs_max()
            source = None
            fallback_reason: Optional[str] = None
            if job_type == "edit":
                source = await self._music_edit_source(strs.get("track_id"))
                if strs.get("comment_id") is None:
                    # Every check that can refuse runs before the comment is made, so a refusal leaves none.
                    checked = await asyncio.to_thread(lambda: self._edit_check_job(
                        store, params, track_id=strs.get("track_id"),
                        base_version_id=strs.get("base_version_id"), action=strs.get("action"),
                        region=region, prompt=strs.get("prompt"),
                        idempotency_key=strs.get("idempotency_key"), requested_by=requested_by,
                        request=request, source=source, agent_queue_max=queue_max, turn_jobs_max=turn_max,
                    ))
                    if checked.get("repeat"):
                        return {"status": "ok", "job": checked["repeat"]}
                await self._music_edit_comment(strs, region, requested_by)
            elif job_type == js.GENERATE_FROM_TEXT and compute is not None:
                params = {"engine": js.ENGINE_YUE2, **params}   # the other node's engine, never this one's default
            elif job_type == js.GENERATE_FROM_TEXT:
                params, fallback_reason = await self._resolve_omitted_engine(store, params)
            elif job_type in js.SONG_TYPES:
                params, fallback_reason = await self._resolve_omitted_engine(store, params)
                source = await self._music_edit_source(strs.get("track_id"))
                strs["base_version_id"] = strs.get("base_version_id") or ORIGINAL_VERSION_ID
                params = await self._music_song_params(job_type, params, strs.get("track_id"))
            elif job_type == js.SEPARATE_VOCALS:
                source = await self._music_edit_source(strs.get("track_id"))
                strs["base_version_id"] = strs.get("base_version_id") or ORIGINAL_VERSION_ID
            remote = {"compute": compute, "compute_check": self._music_compute_check(compute)} if compute is not None else {}
            job = await asyncio.to_thread(lambda: store.create_job(
                job_type, params, region=region, requested_by=requested_by, request=request, source=source,
                agent_queue_max=queue_max, turn_jobs_max=turn_max, **remote, **strs))
            if job.get("state") == "queued":
                self._music_wake_runner()
            self._music_job_changed(job)
            out: Dict[str, Any] = {"status": "ok", "job": job}
            if fallback_reason:
                out["default_engine_fallback_reason"] = fallback_reason
            return out
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def check_music_job(self, type: Any = None, params: Any = None,
                              idempotency_key: Any = None, requested_by: Any = None, track_id: Any = None,
                              action: Any = None, region: Any = None, prompt: Any = None,
                              request: Any = None, compute: Any = None) -> Dict[str, Any]:
        """What `propose_music_job` with these arguments would answer, without making a job, for
        the agent runtime (music tools follow-up 12): `{repeat: job|null, params}`, or the error
        `propose_music_job` would give, and `unsupported` (with the reason) where it would make
        the job `unsupported`. Only a request that passes is put to the person for approval. An
        `edit` names its `track_id`, `action` and `region`; no comment is made by a check."""
        try:
            job_type = _need_str(type, "type", "invalid_type")
            if not isinstance(params, dict):
                raise _bad("invalid_params", "params", "an object")
            key = _opt_str(idempotency_key, "idempotency_key", "invalid_params")
            if requested_by is not None and not isinstance(requested_by, dict):
                raise _bad("invalid_params", "requested_by", "an object or null")
            if request is not None and not isinstance(request, dict):
                raise _bad("invalid_params", "request", "an object or null")
            if region is not None and not isinstance(region, dict):
                raise _bad("invalid_params", "region", "an object or null")
            store = await self._music_jobs()
            queue_max, turn_max = self._music_agent_queue_max(), self._music_turn_jobs_max()
            if job_type == "edit":
                tid = _opt_str(track_id, "track_id", "invalid_params")
                act = _opt_str(action, "action", "invalid_params")
                pr = _opt_str(prompt, "prompt", "invalid_params")
                source = await self._music_edit_source(tid)
                answer = await asyncio.to_thread(lambda: self._edit_check_job(
                    store, params, track_id=tid, base_version_id=ORIGINAL_VERSION_ID, action=act,
                    region=region, prompt=pr, idempotency_key=key, requested_by=requested_by,
                    request=request, source=source, agent_queue_max=queue_max, turn_jobs_max=turn_max,
                ))
                return {"status": "ok", **answer}
            edit: Dict[str, Any] = {}
            fallback_reason: Optional[str] = None
            if job_type == js.GENERATE_FROM_TEXT and compute is not None:
                params = {"engine": js.ENGINE_YUE2, **params}
                edit = {"compute": compute, "compute_check": self._music_compute_check(compute)}
            elif job_type == js.GENERATE_FROM_TEXT:
                params, fallback_reason = await self._resolve_omitted_engine(store, params)
            elif job_type in js.SONG_TYPES:
                params, fallback_reason = await self._resolve_omitted_engine(store, params)
                tid = _opt_str(track_id, "track_id", "invalid_params")
                edit = {"track_id": tid, "base_version_id": ORIGINAL_VERSION_ID,
                        "source": await self._music_edit_source(tid)}
                params = await self._music_song_params(job_type, params, tid)
            elif job_type == js.SEPARATE_VOCALS:
                tid = _opt_str(track_id, "track_id", "invalid_params")
                edit = {"track_id": tid, "base_version_id": ORIGINAL_VERSION_ID,
                        "source": await self._music_edit_source(tid)}
            answer = await asyncio.to_thread(lambda: store.check_job(
                job_type, params, idempotency_key=key, requested_by=requested_by, request=request,
                agent_queue_max=queue_max, turn_jobs_max=turn_max, **edit))
            out: Dict[str, Any] = {"status": "ok", **answer}
            if fallback_reason:
                out["default_engine_fallback_reason"] = fallback_reason
            return out
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def get_music_job(self, job_id: Any = None) -> Dict[str, Any]:
        try:
            jid = _need_str(job_id, "job_id", "invalid_job_id")
            store = await self._music_jobs()
            return {"status": "ok", "job": await asyncio.to_thread(store.get_job, jid)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def list_music_jobs(self, states: Any = None, job_type: Any = None) -> Dict[str, Any]:
        try:
            st = _opt_str_list(states, "states", "invalid_states")
            jt = _opt_str(job_type, "job_type", "invalid_type")
            store = await self._music_jobs()
            jobs = await asyncio.to_thread(lambda: store.list_jobs(states=st, job_type=jt))
            return {"status": "ok", "jobs": jobs}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def cancel_music_job(self, job_id: Any = None, reason: Any = None,
                               requested_by: Any = None) -> Dict[str, Any]:
        """Cancel a job. Without `requested_by` (the UI door) it is the person's Cancel and takes
        any job. With an agent's `requested_by` only a job that agent proposed is cancelled;
        another's is refused `not_your_job`."""
        try:
            jid = _need_str(job_id, "job_id", "invalid_job_id")
            why = _opt_str(reason, "reason", "invalid_reason")
            if requested_by is not None and not isinstance(requested_by, dict):
                raise _bad("invalid_params", "requested_by", "an object or null")
            store = await self._music_jobs()
            job = await asyncio.to_thread(lambda: store.cancel_job(jid, why, requested_by=requested_by))
            self._music_wake_runner()
            self._music_job_changed(job)
            return {"status": "ok", "job": job}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def cancel_music_jobs_of_turn(self, turn_id: Any = None, agent_id: Any = None) -> Dict[str, Any]:
        """Stop of a turn: cancel the jobs agents proposed in `turn_id` (of `agent_id` when given)
        that are still `queued`. A running job is left alone. Answers `{cancelled: [job, ...]}`,
        empty when nothing was queued. For the agent runtime, not the UI door."""
        try:
            tid = _need_str(turn_id, "turn_id", "invalid_params")
            aid = _opt_str(agent_id, "agent_id", "invalid_params")
            store = await self._music_jobs()
            jobs = await asyncio.to_thread(lambda: store.cancel_jobs_of_turn(tid, agent_id=aid))
            for job in jobs:
                self._music_job_changed(job)
            if jobs:
                self._music_wake_runner()
            return {"status": "ok", "turn_id": tid, "cancelled": jobs}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def get_music_take(self, take_id: Any = None) -> Dict[str, Any]:
        """A take by its id, for a caller that has no access to the files (ADR-051 decision D):
        where its file is and what is known about it, and nothing of the request that made it
        (no prompt, lyrics, params or payload; those live in the job). `take`: `take_id`,
        `job_id`, `track_id` (the source track, null for a new-track take), `library_track_id`,
        `kind`, `variant`, `state` (the take's decision: pending, accepted or rejected),
        `job_state`, `library_hidden` (true/false, null without a library entry), `path`
        (absolute, null when the URI is not a local file), `file_exists`,
        `duration_s`, `sample_rate`, `channels`, `content_hash`, `loudness`, `qa` (the stage-1
        `mp.qa/1`, null when not every field could be measured), `qa_report` (its gates, null on a
        take made before QA existed) and `qa_summary` (`{verdict, failed, not_measured, text}`,
        `qa.qa_summary`; read-only). Errors: `not_found`."""
        try:
            tid = _need_str(take_id, "take_id", "invalid_take_id")
            store = await self._music_jobs()

            def read() -> tuple:
                take = store.get_take(tid)
                return take, store.get_job(take["job_id"])["state"]
            take, job_state = await asyncio.to_thread(read)
            file = take.get("file") or {}
            path = path_of_file_uri(file.get("uri"))
            exists = await asyncio.to_thread(lambda: path is not None and path.is_file())
            # Whether the take's library entry is hidden (a Discard hides it, decision 35): true,
            # false, or null when the take has no entry or the library does not know it.
            library_hidden = None
            if take.get("library_track_id"):
                try:
                    entry = (await self._music()).get_entry(take["library_track_id"])
                    library_hidden = bool(entry.get("hidden"))
                except Exception:
                    logger.debug("music: the library entry of take %s was not read", tid, exc_info=True)
                    library_hidden = None
            return {"status": "ok", "take": {
                "take_id": take["id"], "job_id": take["job_id"], "track_id": take.get("track_id"),
                "library_track_id": take.get("library_track_id"), "library_hidden": library_hidden,
                "kind": take["kind"], "stem": take.get("stem"),
                "variant": take.get("variant"), "state": take["decision"], "job_state": job_state,
                "path": str(path) if path is not None else None, "file_exists": exists,
                "duration_s": file.get("duration_s"), "sample_rate": file.get("sample_rate"),
                "channels": file.get("channels"), "content_hash": file.get("content_hash"),
                "loudness": take.get("loudness"), "qa": take.get("qa"), "qa_report": take.get("qa_report"),
                "qa_summary": qa_summary(take, await self._lyrics_of_a_capped_take(take))}}
        except Exception as exc:
            return _error(exc)

    async def _lyrics_of_a_capped_take(self, take: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The stored timed lyrics of a take whose length gate says it reached its cap (`qa.qa_summary` names the
        first line it did not sing from them), else None. Stored only: nothing is requested or transcribed."""
        gate = ((take.get("qa_report") or {}).get("gates") or {}).get("length") or {}
        track_id = take.get("library_track_id")
        if gate.get("cap_reached") is not True or not track_id:
            return None
        try:
            return await (await self._music_lyrics()).load_stored(track_id)
        except Exception:
            logger.debug("music: the stored lyrics of %s were not read for the QA summary", track_id, exc_info=True)
            return None

    @slow_command
    async def list_music_takes(self, job_id: Any = None) -> Dict[str, Any]:
        try:
            jid = _need_str(job_id, "job_id", "invalid_job_id")
            store = await self._music_jobs()
            return {"status": "ok", "takes": await asyncio.to_thread(store.list_takes, jid)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def keep_music_take(self, take_id: Any = None) -> Dict[str, Any]:
        """Keep: the take is the person's. The library is not touched."""
        try:
            tid = _need_str(take_id, "take_id", "invalid_take_id")
            store = await self._music_jobs()
            take = await asyncio.to_thread(store.keep_take, tid)
            job = await asyncio.to_thread(store.get_job, take["job_id"])
            self._music_job_changed(job)
            return {"status": "ok", "take": take, "job": job}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def discard_music_take(self, take_id: Any = None, reason_text: Any = None,
                                 reason_class: Any = None) -> Dict[str, Any]:
        try:
            tid = _need_str(take_id, "take_id", "invalid_take_id")
            text = _opt_str(reason_text, "reason_text", "invalid_reason")
            cls = _opt_str(reason_class, "reason_class", "invalid_reason")
            store = await self._music_jobs()
            take = await asyncio.to_thread(lambda: store.discard_take(tid, reason_text=text, reason_class=cls))
            job = await asyncio.to_thread(store.get_job, take["job_id"])
            hidden = await self._music_hide_for_discard(take)
            self._music_job_changed(job)
            return {"status": "ok", "take": take, "job": job, **hidden}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def reject_all_music_takes(self, job_id: Any = None, reason_text: Any = None,
                                     reason_class: Any = None) -> Dict[str, Any]:
        try:
            jid = _need_str(job_id, "job_id", "invalid_job_id")
            text = _opt_str(reason_text, "reason_text", "invalid_reason")
            cls = _opt_str(reason_class, "reason_class", "invalid_reason")
            store = await self._music_jobs()
            job = await asyncio.to_thread(lambda: store.reject_all_takes(jid, reason_text=text, reason_class=cls))
            takes = await asyncio.to_thread(store.list_takes, jid)
            for take in takes:
                if take.get("decision") == "rejected":
                    take.update(await self._music_hide_for_discard(take))
            self._music_job_changed(job)
            return {"status": "ok", "job": job, "takes": takes}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def measure_music_take_loudness(self, take_id: Any = None, force: Any = False) -> Dict[str, Any]:
        """Measure a take's integrated loudness, LRA and true peak with ffmpeg ebur128
        (`loudness.py`) and record it on the take, for the level-matched A/B. A take that
        has a measurement answers it as it is unless `force`. Slow: ffmpeg reads the
        whole file. Errors: `not_found`, `measure_failed` (no ffmpeg, no file, no summary)."""
        try:
            tid = _need_str(take_id, "take_id", "invalid_take_id")
            store = await self._music_jobs()
            take = await asyncio.to_thread(store.get_take, tid)
            if take.get("loudness") and force is not True:
                return {"status": "ok", "take": take, "measured": False}
            path = path_of_file_uri(take["file"]["uri"])
            if path is None:
                raise MusicJobError("measure_failed", f"take {tid} has no local file ({take['file']['uri']!r})")
            try:
                loudness = await asyncio.to_thread(measure_loudness, path)
            except LoudnessError as exc:
                raise MusicJobError("measure_failed", str(exc))
            take = await asyncio.to_thread(store.set_take_loudness, tid, loudness)
            return {"status": "ok", "take": take, "measured": True}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def measure_music_track_loudness(self, track_id: Any = None, force: Any = False) -> Dict[str, Any]:
        """A library track's integrated loudness, LRA and true peak with ffmpeg ebur128
        (`loudness.py`), for the A/B review's Original: `{status, track_id, loudness, measured}`.
        Cached by content hash (`music/loudness/`); the cached record is answered unless `force`.
        Nothing in the library changes. Slow: ffmpeg reads the whole file. Errors:
        `invalid_params`, `unknown_track`, `measure_failed` (no file, no ffmpeg, no summary)."""
        try:
            tid = _need_str(track_id, "track_id", "invalid_params")
            library = await self._music()
            entry = library.get_entry(tid)
            path = library.get_track_path(entry["id"])
            try:
                record, cached = await asyncio.to_thread(
                    track_loudness, path, entry.get("content_hash"), self.settings.dpc_home_dir,
                    library._tools, force is True)
            except LoudnessError as exc:
                raise MusicJobError("measure_failed", str(exc))
            return {"status": "ok", "track_id": entry["id"], "loudness": record, "measured": not cached}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def list_music_discard_reasons(self, prefix: Any = None, limit: Any = None) -> Dict[str, Any]:
        """The Discard-reason dictionary: what the person typed, most used first."""
        try:
            pre = _opt_str(prefix, "prefix", "invalid_params")
            if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
                raise _bad("invalid_params", "limit", "a positive integer")
            store = await self._music_jobs()
            reasons = await asyncio.to_thread(lambda: store.list_reasons(pre, 50 if limit is None else limit))
            return {"status": "ok", "reasons": reasons}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def set_music_discard_reason_class(self, key: Any = None, reason_class: Any = None) -> Dict[str, Any]:
        """Attach a failure class to a dictionary entry (null clears it)."""
        try:
            k = _need_str(key, "key", "invalid_params")
            cls = _opt_str(reason_class, "reason_class", "invalid_params")
            store = await self._music_jobs()
            reason = await asyncio.to_thread(store.set_reason_class, k, cls)
            return {"status": "ok", "reason": reason}
        except Exception as exc:
            return _error(exc)

    async def _music_lineage(self, track_id: Any, job_id: Any) -> Dict[str, Any]:
        """The `mp.lineage/1` document for a track or job (`lineage.py`); read-only."""
        tid = _opt_str(track_id, "track_id", "invalid_params") or None
        jid = _opt_str(job_id, "job_id", "invalid_params") or None
        if not tid and not jid:
            raise _bad("invalid_params", "track_id", "given, or a job_id")
        store = await self._music_jobs()
        library = await self._music()

        def entry_of(lib_id: str) -> Optional[Dict[str, Any]]:
            try:
                return library.get_entry(lib_id)
            except MusicLibraryError:
                return None

        def build() -> Dict[str, Any]:
            jobs = store.list_jobs()
            takes = [t for j in jobs for t in store.list_takes(j["id"])]
            return build_lineage(
                jobs,
                takes,
                track_id=tid,
                job_id=jid,
                entry_of=entry_of,
                dpc_home_dir=self.settings.dpc_home_dir,
            )
        try:
            doc = await asyncio.to_thread(build)
        except LineageError as exc:
            raise MusicJobError(exc.code, exc.message)
        if tid and not doc["stats"]["jobs"]:
            library.get_entry(tid)   # a track the library does not know: unknown_track
        return doc

    @slow_command
    async def get_music_lineage(self, track_id: Any = None, job_id: Any = None) -> Dict[str, Any]:
        """The song lineage graph (`mp.lineage/1`, `lineage.py`) of the job chain holding a library
        track (`track_id`) or a job (`job_id`): the takes and edit siblings as nodes, what each
        was made from as edges, and the person's Keep / Discard (with the reason) as events. Read-only;
        answers `{lineage}`. A track no job explains is a graph of one source node. Errors:
        `invalid_params`, `not_found` (a job), `unknown_track`."""
        try:
            return {"status": "ok", "lineage": await self._music_lineage(track_id, job_id)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def write_music_lineage_files(self, track_id: Any = None, job_id: Any = None) -> Dict[str, Any]:
        """On demand, write `lineage.json` and a static `lineage.html` for the same graph into the
        generated folder of the job it is asked for (or the track's job): `{lineage, files: {json,
        html}}`. It changes nothing else. Errors as `get_music_lineage`, and `no_job_folder` for a
        track with no job of its own (an imported file)."""
        try:
            doc = await self._music_lineage(track_id, job_id)
            focus = next((n for n in doc["nodes"] if n["id"] == doc["root"]["node_id"]), None)
            folder_job = (focus or {}).get("job_id")
            if not folder_job:
                raise MusicJobError("no_job_folder", "this track has no job folder of its own to write beside")
            folder = music_dir_of(self.settings.dpc_home_dir) / "generated" / folder_job
            files = await asyncio.to_thread(write_lineage_files, doc, folder)
            return {"status": "ok", "lineage": doc, "files": files}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def get_music_track(self, track_id: str) -> Dict[str, Any]:
        """The library entry and its `mp.track/1` (null while the duration is unknown).
        Slow: it waits on ffprobe for the duration, sample rate and channels."""
        try:
            return {"status": "ok", **(await (await self._music()).get_track(track_id))}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def get_music_track_peaks(self, track_id: Any = None, n: Any = None, start_s: Any = None,
                                    end_s: Any = None) -> Dict[str, Any]:
        """The waveform peaks of a library track (`peaks.py`): `{status, peaks, duration_s,
        cached}`. The file is the library's own path for `track_id`; the UI never sends
        one. Slow: the first request decodes the track with ffmpeg, later ones read
        `<DPC home>/music/peaks/<content_hash>.json`. With `start_s` and `end_s` (a zoomed
        view) the peaks cover that window at up to 5 ms a bucket and the answer adds the
        window's own `start_s`/`end_s`. Errors: `unknown_track`, `no_file`,
        `no_ffmpeg`, `decode_failed`, `timeout`, `invalid_params`."""
        try:
            library = await self._music()
            entry = library.get_entry(_need_str(track_id, "track_id", "invalid_params"))
            path = library.get_track_path(entry["id"])
            home, content_hash = self.settings.dpc_home_dir, entry.get("content_hash")
            try:
                if start_s is None and end_s is None:
                    doc = await asyncio.to_thread(get_peaks, path, content_hash, home, n, library._tools)
                else:
                    doc = await asyncio.to_thread(
                        get_peak_window, path, content_hash, home, start_s, end_s, n, library._tools)
            except PeaksError as exc:
                return {"status": "error", "code": exc.code, "message": exc.message}
            answer = {"status": "ok", "peaks": doc["peaks"], "duration_s": doc["duration_s"],
                      "n": doc["n"], "cached": doc["cached"]}
            if "start_s" in doc:
                answer.update(start_s=doc["start_s"], end_s=doc["end_s"])
            return answer
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def get_music_track_spectrogram(self, track_id: Any = None, start_s: Any = None, end_s: Any = None,
                                          cols: Any = None) -> Dict[str, Any]:
        """The spectrogram of a library track (`spectrogram.py`) for `start_s..end_s` (default
        the whole track) in at most `cols` columns: `{status, grid, clip, cols, rows, start_s,
        end_s, duration_s, max_hz, db_floor, clipped_samples, truncated, cached}`. `grid` is
        base64 of `cols * rows` bytes, column after column, the lowest frequency first; `clip`
        is base64 of one full-scale sample count per column. Slow: the first request decodes
        the track. Errors as `get_music_track_peaks`."""
        try:
            library = await self._music()
            entry = library.get_entry(_need_str(track_id, "track_id", "invalid_params"))
            path = library.get_track_path(entry["id"])
            try:
                doc = await asyncio.to_thread(get_spectrogram, path, entry.get("content_hash"),
                                              self.settings.dpc_home_dir, start_s, end_s, cols, library._tools)
            except PeaksError as exc:
                return {"status": "error", "code": exc.code, "message": exc.message}
            return {"status": "ok", **doc, "grid": base64.b64encode(doc["grid"]).decode("ascii"),
                    "clip": base64.b64encode(doc["clip"]).decode("ascii")}
        except Exception as exc:
            return _error(exc)

    # -- playlists ---------------------------------------------------------------

    async def list_music_playlists(self) -> Dict[str, Any]:
        try:
            return {"status": "ok", "playlists": (await self._music()).list_playlists()}
        except Exception as exc:
            return _error(exc)

    async def create_music_playlist(self, name: str, track_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        try:
            return {"status": "ok", "playlist": await (await self._music()).create_playlist(name, track_ids)}
        except Exception as exc:
            return _error(exc)

    async def update_music_playlist(self, playlist_id: str, name: Optional[str] = None,
                                    track_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Rename and/or set the full ordered `track_ids` (a reorder is one call)."""
        try:
            playlist = await (await self._music()).update_playlist(playlist_id, name=name, track_ids=track_ids)
            return {"status": "ok", "playlist": playlist}
        except Exception as exc:
            return _error(exc)

    async def delete_music_playlist(self, playlist_id: str) -> Dict[str, Any]:
        try:
            await (await self._music()).delete_playlist(playlist_id)
            return {"status": "ok", "deleted": playlist_id}
        except Exception as exc:
            return _error(exc)

    # -- lyrics preparation (music/lyrics_prep.py): read-only ------------------------------

    def _music_model_files_dir(self) -> Path:
        """The model files folder: `settings.get_model_files_dir()`, else `<DPC home>/models`."""
        fn = getattr(self.settings, "get_model_files_dir", None)
        if callable(fn):
            try:
                return Path(fn())
            except Exception:
                logger.warning("music: reading the model files folder failed; using <DPC home>/models")
        return Path(self.settings.dpc_home_dir) / "models"

    @slow_command
    async def prepare_music_lyrics(self, text: Any = None, language: Any = None, choices: Any = None,
                                   engine: Any = None) -> Dict[str, Any]:
        """The lyrics preparation report on `text` (module docstring above). The first call
        opens the 120 MB dictionary and reads its sha256, so the work runs in a thread."""
        try:
            if not isinstance(text, str):
                raise _bad("invalid_text", "text", "a string")
            if len(text) > MAX_PREP_TEXT_CHARS:
                raise _bad("text_too_long", "text", f"at most {MAX_PREP_TEXT_CHARS} characters")
            lang = _opt_str(language, "language", "invalid_language") or "auto"
            if choices is not None and not (isinstance(choices, dict)
                                            and all(isinstance(k, str) for k in choices)):
                raise _bad("invalid_choices", "choices", "an object mapping a word key to one of its options")
            eng = _opt_str(engine, "engine", "invalid_engine")
            path = lyrics_prep.default_dictionary_path(self._music_model_files_dir())

            def work() -> Dict[str, Any]:
                dictionary, state, message = lyrics_prep.open_dictionary(path)
                return lyrics_prep.prepare_lyrics(
                    text, lang, dictionary=dictionary, dictionary_state=state, dictionary_message=message,
                    choices=choices, engine=eng)

            return {"status": "ok", "report": await asyncio.to_thread(work)}
        except Exception as exc:
            return _error(exc)

    # -- listening notes: timecoded comments (`mp.comment/1`, music/comments.py) ----------

    async def _music_comments(self) -> MusicComments:
        library = await self._music()
        if self._music_comments_instance is None or self._music_comments_instance.library is not library:
            # A library set from outside (`_music` builds both together otherwise) gets its comments here.
            self._music_comments_instance = MusicComments(self.settings.dpc_home_dir, library)
        return self._music_comments_instance

    @slow_command
    async def list_music_comments(self, track_id: Any = None) -> Dict[str, Any]:
        """The track's comments, by start time. Keyed by the library entry id."""
        try:
            return {"status": "ok", "track_id": track_id, "comments": await (await self._music_comments()).list(track_id)}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def add_music_comment(self, track_id: Any = None, start_s: Any = None, end_s: Any = None,
                                text: Any = None, action: Any = None) -> Dict[str, Any]:
        """Add a point (`end_s` null) or region comment. `action` is `note` (the default);
        the other SPEC actions answer `action_unsupported`. Broadcasts `music_comments_updated`."""
        try:
            comment = await (await self._music_comments()).add(track_id, start_s, end_s, text, action)
        except Exception as exc:
            return _error(exc)
        self._music_broadcast("music_comments_updated", {"track_id": track_id})
        return {"status": "ok", "comment": comment}

    @slow_command
    async def update_music_comment(self, track_id: Any = None, comment_id: Any = None, start_s: Any = _UNSET,
                                   end_s: Any = _UNSET, text: Any = _UNSET, action: Any = _UNSET) -> Dict[str, Any]:
        """Change a comment; a field not passed stays, `end_s: null` makes it a point."""
        fields = {k: v for k, v in (("start_s", start_s), ("end_s", end_s), ("text", text), ("action", action))
                  if v is not _UNSET}
        try:
            comment = await (await self._music_comments()).update(track_id, comment_id, **fields)
        except Exception as exc:
            return _error(exc)
        self._music_broadcast("music_comments_updated", {"track_id": track_id})
        return {"status": "ok", "comment": comment}

    @slow_command
    async def delete_music_comment(self, track_id: Any = None, comment_id: Any = None) -> Dict[str, Any]:
        try:
            await (await self._music_comments()).delete(track_id, comment_id)
        except Exception as exc:
            return _error(exc)
        self._music_broadcast("music_comments_updated", {"track_id": track_id})
        return {"status": "ok", "deleted": comment_id}

    # -- lyrics ------------------------------------------------------------------

    @slow_command
    async def get_music_lyrics(self, track_id: str, refresh: bool = False) -> Dict[str, Any]:
        """The track's lyrics. Stored ones come back as they are; without them (or with
        `refresh`) the chain runs: .lrc sidecar, embedded tags, the local LRCLIB cache.
        It never sends a request (the player calls it on every track change); `chain`
        says what each step found, `lrclib` a cached LRCLIB outcome when there is one,
        `transcribe` the track's last Transcribe run in this process (or null). It never
        transcribes."""
        try:
            return {"status": "ok", **(await (await self._music_lyrics()).get(track_id, refresh=bool(refresh)))}
        except Exception as exc:
            return _error(exc)

    async def get_music_lyrics_transcript_raw(self, track_id: str) -> Dict[str, Any]:
        """Read only: the last Transcribe's kept unfiltered transcript for the track and the
        filter's report over it, including the dropped lines (`MusicLyrics.raw_transcript`),
        so the lyrics panel can show them after the run's own answer is gone. `present` is
        false when no Transcribe has run on this track. Writes and sends nothing."""
        try:
            return {"status": "ok", **(await (await self._music_lyrics()).raw_transcript(track_id))}
        except Exception as exc:
            return _error(exc)

    async def save_music_lyrics(self, track_id: str, lrc_text: str) -> Dict[str, Any]:
        """Store the person's LRC as `source: "manual"` under the DPC home."""
        try:
            return {"status": "ok", **(await (await self._music_lyrics()).save_manual(track_id, lrc_text))}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def lookup_music_lyrics_lrclib(self, track_id: str, artist: Optional[str] = None,
                                         title: Optional[str] = None, album: Optional[str] = None,
                                         replace: bool = False,
                                         overwrite_manual: bool = False) -> Dict[str, Any]:
        """The explicit "Find on LRCLIB", the only command that sends anything to
        lrclib.net (artist, title, album and duration). Stores the result when nothing
        is stored or `replace`; otherwise it comes back as `candidate`. Over manual or
        edited lyrics `replace` answers `overwrite_manual_required` unless
        `overwrite_manual` is passed too (the player asks the person first)."""
        try:
            lyrics = await self._music_lyrics()
            answer = await lyrics.lookup_lrclib(track_id, artist=artist, title=title, album=album,
                                                replace=bool(replace),
                                                overwrite_manual=overwrite_manual is True)
            return {"status": "ok", **answer}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def transcribe_music_lyrics(self, track_id: str, overwrite_manual: bool = False) -> Dict[str, Any]:
        """The explicit "Transcribe": DPC's transcription on the track's file (the voice
        provider choice, see the module docstring), its segments stored as timed lyrics
        with `source: "transcribe"`; text without segments as unsynced lines. Over manual
        or edited lyrics it answers `overwrite_manual_required` unless `overwrite_manual`
        is true (the player asks the person first). `get_music_lyrics` never runs it; it
        reports the run in `transcribe` while it goes on and after it ends."""
        try:
            lyrics = await self._music_lyrics()
            answer = await lyrics.transcribe(track_id, overwrite_manual=overwrite_manual is True)
            return {"status": "ok", **answer}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def align_music_lyrics(self, track_id: str, overwrite_manual: bool = False) -> Dict[str, Any]:
        """Force-align existing known/unsynced lyrics of `track_id` against its audio using local
        Whisper word timestamps, keeping exact verbatim lyric text, storing `source: "aligned"`
        in DPC home, and returning `{status: "ok", lyrics, applied, lrc, alignment}`."""
        try:
            lyrics = await self._music_lyrics()
            use_transcriber = (
                self._music_transcribe_for_align
                if getattr(lyrics.transcriber, "__func__", None) is MusicCommandsMixin._music_transcribe_audio
                else lyrics.transcriber
            )
            if use_transcriber == self._music_transcribe_for_align:
                # the stored lyrics' language (none read: GigaAM stays), so a language it does not hear goes to Whisper
                # (only GigaAM reads it: another transcriber needs no read of the lyrics here)
                language = (vocal_language.of_record(await self._music_lyrics_align_will_use(lyrics, track_id))
                            if self._music_lyrics_transcriber() == "gigaam_asr" else None)
                use_transcriber = functools.partial(self._music_transcribe_for_align, language=language)
            answer = await lyrics.align(
                track_id,
                overwrite_manual=overwrite_manual is True,
                transcriber=use_transcriber,
            )
            return {"status": "ok", **answer}
        except Exception as exc:
            return _error(exc)

    async def _music_lyrics_align_will_use(self, lyrics: Any, track_id: str) -> Optional[dict]:
        """The record `lyrics.align` takes its lines from when none are passed: the stored one, else what the local
        chain finds (the `.lrc` sidecar, the embedded tags, the LRCLIB cache; nothing is sent), else None."""
        stored = await lyrics.load_stored(track_id)
        if stored is not None:
            return stored
        try:
            entry = lyrics.library.get_entry(track_id)
            found, _chain, _lrclib = await lyrics._run_chain(entry, lyrics.lrclib_enabled(), stored=None,
                                                            run=lyrics.transcribe_run(track_id))
            return found
        except Exception:
            logger.debug("music: reading the lyrics Align would use for %s failed", track_id, exc_info=True)
            return None

    # -- MP3 export (music/export.py, Mike #210) -----------------------------------------

    _music_exporter_instance: Optional[MusicExporter] = None

    def _music_export_root(self) -> Path:
        """`[music] export_dir`, or `<DPC home>/exports/music`. Refused (`invalid_export_dir`)
        when it is not absolute or is a filesystem root."""
        raw = str(self._music_config_value("export_dir", "") or "").strip()
        if not raw:
            return default_export_root(self.settings.dpc_home_dir)
        chosen = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not chosen.is_absolute():
            raise ExportError("invalid_export_dir", f"[music] export_dir must be an absolute path: {raw}")
        chosen = Path(os.path.normpath(chosen))
        if chosen.parent == chosen:
            raise ExportError("invalid_export_dir", f"[music] export_dir cannot be a filesystem root: {chosen}")
        return chosen

    def _music_exporter(self) -> MusicExporter:
        root = self._music_export_root()
        current = self._music_exporter_instance
        if current is None or current.root != root:
            self._music_exporter_instance = MusicExporter(root)
        return self._music_exporter_instance

    def _music_export_excluded(self, path: str) -> Optional[str]:
        """The library scan's question: is this walked file an export the index lists?"""
        try:
            return self._music_exporter().is_export_path(path)
        except ExportError:
            return None

    async def _music_take_of(self, entry: Dict[str, Any]) -> tuple:
        """`(take, job)` of a generated library entry, from the job its lineage names, or
        `(None, None)`."""
        lineage = (entry.get("source") or {}).get("lineage") or {}
        job_id = lineage.get("job_id")
        if entry.get("origin") != "generated" or not isinstance(job_id, str) or not job_id:
            return None, None
        try:
            store = await self._music_jobs()
            takes = await asyncio.to_thread(store.list_takes, job_id)
            job = await asyncio.to_thread(store.get_job, job_id)
        except Exception as exc:
            logger.info("music export: the take of %s is not known (%s)", entry.get("id"), exc)
            return None, None
        uri = (entry.get("source") or {}).get("uri")
        take = next((t for t in takes if t.get("library_track_id") == entry["id"]), None)
        if take is None:
            take = next((t for t in takes if (t.get("file") or {}).get("uri") == uri), None)
        return take, job

    async def _music_export_source(self, library: MusicLibrary, entry: Dict[str, Any]) -> ExportSource:
        """What the exporter needs for one entry, resolved from the library by id: its file,
        content hash, names, stored lyrics, and for a generated take its sidecar and
        measured true peak."""
        title = entry.get("title") or entry["id"]
        path = library.get_track_path(entry["id"])
        if path is None:
            raise ExportError("no_file", f"{title!r} has no file now (it is missing)")
        if entry.get("hash_state") != "done" or not entry.get("content_hash"):
            raise ExportError("not_hashed", f"{title!r} is still being identified; try again in a moment")
        lyrics_text: Optional[str] = None
        lyrics_lang: Optional[str] = None
        synced_lines: Optional[List[Dict[str, Any]]] = None
        lyrics_source: Optional[str] = None
        try:
            stored = await (await self._music_lyrics()).load_stored(entry["id"])
        except Exception:
            stored = None
        if stored:
            lines = [str(line.get("text") or "") for line in stored.get("lines") or []]
            lyrics_text = "\n".join(lines).strip() or None
            lyrics_lang = stored.get("language")
            lyrics_source = stored.get("source")
            if stored.get("synced") is not False:
                timed = [ln for ln in (stored.get("lines") or [])
                         if isinstance(ln, dict) and ln.get("t_start") is not None]
                if timed:
                    synced_lines = list(stored.get("lines") or [])
        take, job = await self._music_take_of(entry)
        take_record = await asyncio.to_thread(read_take_sidecar, path) if entry.get("origin") == "generated" else None
        tp = basis = None
        loudness = (take or {}).get("loudness") or {}
        if isinstance(loudness.get("true_peak_dbtp"), (int, float)):
            tp, basis = float(loudness["true_peak_dbtp"]), "the take's ebur128 measurement (loudness.py)"
        if lyrics_text is None and job is not None:
            sent = (job.get("params") or {}).get("lyrics")
            if isinstance(sent, str) and sent.strip() and sent.strip() != "[Instrumental]":
                lyrics_text = sent.strip()
        return ExportSource(
            track_id=entry["id"], path=path, content_hash=entry["content_hash"], title=title,
            artist=entry.get("artist"), album=entry.get("album"), lyrics=lyrics_text, lyrics_language=lyrics_lang,
            true_peak_dbtp=tp, true_peak_basis=basis, take_record=take_record, origin=entry.get("origin"),
            synced_lines=synced_lines, lyrics_source=lyrics_source)

    @staticmethod
    def _music_watched_folder_of(library: MusicLibrary, root: Path) -> Optional[str]:
        """The watched folder that holds `root` (or is it), or None."""
        from .library import _is_inside, path_key
        key = path_key(str(root))
        for folder in library.list_folders():
            if _is_inside(key, path_key(folder["path"])):
                return folder["path"]
        return None

    @slow_command
    async def export_music_track(self, track_id: Any = None, preset: Any = None,
                                 limit_true_peak: Any = None) -> Dict[str, Any]:
        """Export one library track as MP3 or Opus (`music/export.py`): `{status, track_id, path, name,
        already_exported, relinked, preset, limit_true_peak, limited_db, true_peak_out_dbtp}`. The same
        track, preset and `limit_true_peak` again answers the existing file; `limit_true_peak` is true
        unless the person switched it off. Slow: ffmpeg encodes and measures.
        Errors: `unknown_track`, `no_file`, `not_hashed`, `invalid_preset`, `invalid_params`, `no_ffmpeg`,
        `no_mp3_encoder`, `no_opus_encoder`, `encode_failed`, `invalid_export_dir`."""
        try:
            tid = _need_str(track_id, "track_id", "invalid_params")
            chosen = MusicExporter.check_preset(_opt_str(preset, "preset", "invalid_preset"))
            limit = _opt_flag(limit_true_peak, "limit_true_peak", True)
            library = await self._music()
            entry = library.get_entry(tid)
            source = await self._music_export_source(library, entry)
            exporter = self._music_exporter()
            answer = await asyncio.to_thread(exporter.export_track, source, chosen, limit)
        except Exception as exc:
            return _error(exc)
        if not answer["already_exported"] or answer["relinked"]:
            self._music_broadcast("music_export_done", {"track_id": tid, "path": answer["path"]})
            library.notify_changed("export", [tid])
        return {"status": "ok", **answer}

    @slow_command
    async def export_music_playlist(self, playlist_id: Any = None, preset: Any = None,
                                    limit_true_peak: Any = None) -> Dict[str, Any]:
        """Export a playlist as MP3 or Opus into `<root>/<Playlist>/NN - <Artist> - <Title>.<ext>`: each
        track is exported once as a single (or found), then linked or copied in; hidden and
        missing tracks are skipped. `{status, folder, tracks: [{track_id, status, path |
        reason}], removed, kept}`. Errors: `unknown_playlist`, `smart_list`,
        `empty_playlist`, and the single-track ones."""
        try:
            pid = _need_str(playlist_id, "playlist_id", "invalid_params")
            chosen = MusicExporter.check_preset(_opt_str(preset, "preset", "invalid_preset"))
            limit = _opt_flag(limit_true_peak, "limit_true_peak", True)
            library = await self._music()
            playlist = next((p for p in library.list_playlists() if p["id"] == pid), None)
            if playlist is None:
                raise MusicLibraryError("unknown_playlist", f"no playlist {pid}")
            if playlist.get("kind") != "user":
                raise MusicLibraryError("smart_list", "a smart list is not exported; make a playlist of its tracks")
            items: List[Any] = []
            for tid in playlist["track_ids"]:
                try:
                    entry = library.get_entry(tid)
                except MusicLibraryError:
                    items.append(SkippedTrack(tid, None, "not in the library", "unknown_track"))
                    continue
                if entry.get("hidden"):
                    items.append(SkippedTrack(tid, entry.get("title"), "hidden", "hidden"))
                    continue
                try:
                    items.append(await self._music_export_source(library, entry))
                except ExportError as exc:
                    items.append(SkippedTrack(tid, entry.get("title"), exc.message, exc.code))
            exporter = self._music_exporter()
            done: List[Dict[str, Any]] = []
            answer = await asyncio.to_thread(exporter.export_playlist, pid, playlist["name"], items, chosen,
                                             done.append, limit)
        except Exception as exc:
            return _error(exc)
        for single in done:
            if not single["already_exported"] or single["relinked"]:
                self._music_broadcast("music_export_done", {"track_id": single["track_id"], "path": single["path"]})
                library.notify_changed("export", [single["track_id"]])
        self._music_broadcast("music_export_done", {"playlist_id": pid, "path": answer["folder"]})
        return {"status": "ok", "playlist_id": pid, **answer}

    @slow_command
    async def get_music_export_info(self, track_id: Any = None) -> Dict[str, Any]:
        """Where exports go and what exists: `{export_root, default_root, inside_watched_folder,
        watched_folder, presets, default_preset, exports: {track_id: [{preset, path, name,
        exported_at, limited_db, true_peak_out_dbtp}]}}`, for one track with `track_id`, else
        for every track. Only exports whose file is there now are listed; each carries `export_id`
        (what `delete_music_export` takes), `size_bytes` and `playlists`: the playlist-folder files
        of the same song, `[{playlist_id, playlist_name, folder, path, name, how: hardlink|copy}]`."""
        try:
            tid = _opt_str(track_id, "track_id", "invalid_params")
            library = await self._music()
            entries = [library.get_entry(tid)] if tid is not None else library.list_entries()
            hashes: Dict[str, List[str]] = {}
            for e in entries:
                if e.get("content_hash"):
                    hashes.setdefault(e["content_hash"], []).append(e["id"])
            exporter = self._music_exporter()
            exports = await asyncio.to_thread(exporter.exports_for, hashes)
            watched = self._music_watched_folder_of(library, exporter.root)
            return {"status": "ok", "export_root": str(exporter.root),
                    "default_root": str(default_export_root(self.settings.dpc_home_dir)),
                    "inside_watched_folder": watched is not None, "watched_folder": watched,
                    "presets": [{"id": k, "label": v["label"], "format": v["format"]} for k, v in PRESETS.items()],
                    "default_preset": DEFAULT_PRESET, "limit_true_peak_default": True, "exports": exports}
        except Exception as exc:
            return _error(exc)

    @slow_command
    async def delete_music_export(self, export_id: Any = None, path: Any = None) -> Dict[str, Any]:
        """Delete one single MP3 export's file and its index entry: `export_id` (from
        `get_music_export_info`) or `path`, exactly one. Only a file the export index lists and
        that lies inside the export root can go. `{status, export_id, path, name, preset, format,
        deleted, file_missing, playlist_copies}`; `playlist_copies` lists the playlist-folder files
        of the same song, which stay. Errors: `invalid_params`, `unknown_export`,
        `outside_export_root`, `file_in_use` (Windows), `permission_denied`, `delete_failed`."""
        try:
            eid = _opt_str(export_id, "export_id", "invalid_params")
            raw_path = _opt_str(path, "path", "invalid_params")
            exporter = self._music_exporter()
            answer = await asyncio.to_thread(exporter.delete_export, export_id=eid or None, path=raw_path or None)
            library = await self._music()
        except Exception as exc:
            return _error(exc)
        library.notify_changed("export", [answer["track_id"]] if answer.get("track_id") else [])
        return {"status": "ok", **answer}


# The commands the UI door may call (every one is in `local_api.ALLOWED_COMMANDS`). Not listed on
# purpose: `cancel_music_jobs_of_turn`, `get_music_take`, `check_music_job` and `inspect_music_track` /
# `inspect_music_take`, for the agent tools only, which call them on `CoreService` directly and are kept off the
# UI allowlist.
MUSIC_COMMANDS = (
    "list_music_folders",
    "add_music_folder",
    "remove_music_folder",
    "rescan_music_folder",
    "list_music_library",
    "get_music_track",
    "get_music_track_peaks",
    "get_music_track_spectrogram",
    "get_music_lineage",
    "write_music_lineage_files",
    "hide_music_track",
    "unhide_music_track",
    "remove_missing_music_tracks",
    "delete_music_track",
    "set_music_favourite",
    "get_music_capabilities",
    "query_remote_music_capabilities",
    "get_music_engine_status",
    "set_music_default_engine",
    "start_music_engine",
    "stop_music_engine",
    "install_music_model_files",
    "propose_music_job",
    "get_music_job",
    "list_music_jobs",
    "cancel_music_job",
    "list_music_takes",
    "keep_music_take",
    "discard_music_take",
    "reject_all_music_takes",
    "measure_music_take_loudness",
    "measure_music_track_loudness",
    "list_music_discard_reasons",
    "set_music_discard_reason_class",
    "list_music_playlists",
    "create_music_playlist",
    "update_music_playlist",
    "delete_music_playlist",
    "get_music_lyrics",
    "get_music_lyrics_transcript_raw",
    "save_music_lyrics",
    "lookup_music_lyrics_lrclib",
    "transcribe_music_lyrics",
    "align_music_lyrics",
    "get_music_stream_info",
    "list_music_comments",
    "add_music_comment",
    "update_music_comment",
    "delete_music_comment",
    "prepare_music_lyrics",
    "export_music_track",
    "export_music_playlist",
    "get_music_export_info",
    "delete_music_export",
)
