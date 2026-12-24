"""The audio.cpp server, started, watched and stopped by DPC (ADR-058, the first slice of
DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE).

audio.cpp (github.com/0xShug0/audio.cpp) is the one engine DPC's audio models move to. This module
is its supervisor and its calls: one long-lived `audiocpp_server` child for the music engines, on loopback,
under the card lease `music:audiocpp` (a voice provider's `AudioCppTranscriber` runs a second, apart, under its own lease), holding at most one model (`max_loaded_models` 1). Vocal
separation (`separate_vocals`) runs on it when the Mel-Band RoFormer package is in its models folder
(`vocal_separation_problem`; `separate_vocals` is refused otherwise), the `acemusic` song
engine, ACE Music V1 Flash, when its package is (`ace_music_problem`), YuE2 (`yue2_problem`, covering RS-FTW 4.6B and 3B `stock` packages,
including covers with SheetSage2 and same-style songs with the YuE2 audio tokenizer,
`audio_tokenizer_problem`), ACE-Step 1.5 Turbo (`ace_step_problem`), and Music Flamingo 2601
(`music_flamingo_problem`). Legacy `yue2.cpp` and `acestep.cpp` are retired (ADR-058).

**What is shared.** The child, its log file, the process registry, the stop (CTRL_BREAK_EVENT on
Windows, SIGTERM elsewhere, then a kill), the states, the idle stop, `in_use` and the card lease are
`engine_base.SupervisedEngine`. What differs, and why:

- **The start reads `/health`, not `/props`** (`PROPS_PATH`): audio.cpp has no `/props`; `/health`
  names the build (`version`, `git`).
- **The server is started from a config file DPC writes** (`<DPC home>/music/audiocpp_server.json`,
  rewritten at every start) plus flags. Model management is off (`ui_management` false, `ui` false):
  with it on, the server also opens `/v1/ui/...` routes (models folder, directory browsing, package
  install and delete, upload) that take a JSON body without checking its Origin, so any browser tab
  could call them while the server runs (Mike's call, 2026-12-17). Without it `POST /v1/models/load`
  answers 403, so the models are registered in the config's `models` instead (`ModelRegistration`,
  each `lazy`): what the start was asked for (a job's package at the precision captured for the job)
  plus every package present at its chosen precision, so a start by hand works too. The server
  refuses an empty `models` (app/server/config.cpp), so a start with nothing to register is refused
  as `not_installed`. A model loads at its first `POST /v1/tasks/run`. A start asking for a
  registration the running server lacks (another precision, a package downloaded since) restarts
  it; the card stays with the engine across the restart.
  Official release builds, without the native model manager, are enough.
- **Letting go of the card stops the server** (ADR-058 Consequences, "The card is shared"): the
  server holds a lazily loaded model until told to unload (`idle_unload_ms` 0, the default, is
  passed explicitly), and even after `POST /v1/tasks/unload_all_models` it keeps its CUDA context
  (about 256 MiB in the live check of 2026-12-17). So a yield stops the child, unloading the model
  first, and the next job starts it again (under a second). Every stop (Stop, the idle stop, a swap
  for another music engine, the backend's stop) posts the unload first when a model is loaded; the
  idle stop ends the child after `audiocpp_idle_stop_s`, as for the other engines.
- **A job's cancel stops the server** (`cancelled`, Mike's call, 2026-12-17): audio.cpp has no cancel for a
  run, so the runner drops the request and stops the child without the unload (it would wait for the
  abandoned run), and the card is free at once. The input WAV a cancelled run may still hold open is
  removed after the stop; `temp/audio-cpp/input-*.wav` left by a crash is swept at every start.
- **The server may read only DPC's input folder** (`read_folders`, `supports_read_folders`): every file a request names
  is in `inputs_dir` (a source is converted there, `work_dir` is inside it), and the config's `read_folders` says so for a
  build whose `--help` lists `--read-folder`; `request_path_problems` is the same rule on DPC's side (docs/CONFIGURATION.md).

**Settings** (`[music]`, read on every start):

- `audiocpp_binary`: the server binary. Empty means DPC's own pinned build, `<DPC home>/bin/audio.cpp/
  <RELEASE_TAG>/<platform>/audiocpp_server(.exe)`, which the person downloads in the Music Player's engine
  settings through the consent dialog (`managers/audiocpp_fetcher.py`); it counts only with DPC's marker. Any
  other value is logged once as an override, always wins and is never replaced.
- `audiocpp_port`: the loopback port, default 9993. 0 picks a free port at each start.
- `audiocpp_idle_stop_s`: stop the server after this many idle seconds (default 300).
- `audiocpp_models_dir`: the folder of audio.cpp's model packages, one folder per package as the
  packages are published (`Mel-Band-RoFormer-GGUF/mel-band-roformer-f16.gguf`). Empty means
  `<DPC home>/models/audio-cpp`. Each registration names its package by absolute path.
- `audiocpp_mel_band_roformer_precision` (`f16` default, `q8_0`), `audiocpp_ace_music_precision` (`q8_0`
  default, `q4_0`, `f16`), `audiocpp_qwen3_asr_precision` (`q8_0` default, `f16`), `audiocpp_gigaam_asr_precision` (`f16` default, `q8_0`) and `audiocpp_yue2_precision` (`q8_0` default, `bf16`; one for every YuE2 package): the
  precision of each package DPC loads, in audio.cpp's own words (ADR-051 amendment of 2026-12-17: the person
  chooses; DPC never lowers it). A word audio.cpp does not offer is logged and the default used; a word a YuE2
  backbone lacks refuses that backbone with the reason (`yue2_problem`). The packages are downloaded through the consent dialog (`managers/music_model_fetcher.py`,
  pinned per precision).

**Input audio** (ADR-058 Consequences): the release builds take WAV only, at the model's own rate.
`decode_to_wav` converts any input with ffmpeg before a call, and `run_task` uses it when it is
given a source file and the model's rate.

**Calls** (all on the service loop; a caller holds `in_use` around its start and runs, so the
model is on the card only under the lease): `start(models=...)`, `health`, `run_task`
(`POST /v1/tasks/run` with `model` and `request`, a registered id; the first run of a model loads it,
so its timeout grows by the package's load time; the answer's `audio` and `named_audio_outputs`
written to files when asked) and `unload_all_models`. A refusal comes back as `MusicEngineError`:
`engine_busy` for the server's `server_busy`, `insufficient_resources` for `insufficient_memory`,
`engine_refused` for any other error answer (api.md, the `Error` schema), `engine_unreachable` when
the server did not answer.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import glob
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import job_schemas as js
from .capabilities import AUDIOCPP_KEY
from .engine_base import (
    LOOPBACK, START_TIMEOUT_S, MusicEngineError, SettingsReader, SupervisedEngine, exe_name, upload_timeout_s,
)
from .identity import MediaTools, default_runner
from .store import atomic_write_text, music_dir_of
from ..managers import audiocpp_fetcher
from ..managers.audiocpp_fetcher import AUDIOCPP_RELEASE_TAG as RELEASE_TAG   # DPC's own pinned build
from ..managers.local_engine_pin_fetcher import note_start_passed

logger = logging.getLogger(__name__)

KEY = AUDIOCPP_KEY
ENGINE_ID = "audio.cpp"
ENGINE_NAME = "audio.cpp (audiocpp_server, ggml)"
PROCESS_LAUNCHER = "audiocpp_server"
BINARY_NAME = exe_name("audiocpp_server")
DEFAULT_PORT = 9993
DEFAULT_IDLE_STOP_S = 300.0
MAX_LOADED_MODELS = 1
LOG_NAME = "audiocpp-server.log"
IDENTITY_CACHE = "audiocpp_identity_cache.json"
SERVER_CONFIG_NAME = "audiocpp_server.json"
# The pause before the key probe asks again after a 5xx (`_probe_api_key`).
KEY_PROBE_RETRY_S = 0.2
# An unload before a stop or a yield: the server waits for a running inference first (api.md
# "POST /v1/tasks/unload_models"). A yield and the idle stop wait for the job's use to end, and a cancel
# stops without the unload (`_stop_locked`), so no dropped run is left behind it: a bound, not a wait.
UNLOAD_TIMEOUT_S = 30.0
# The stop word of a job's cancel (process_registry.STOP_VALUES).
CANCEL_STOP = "cancelled"
# The input WAVs `run_task` writes, under `<DPC home>/temp/audio-cpp/`.
INPUT_PREFIX = "input-"
INPUT_GLOB = INPUT_PREFIX + "*.wav"
# A caller's scratch folder beside them (`work_dir`), swept the same way when a crash left it.
WORK_PREFIX = "work-"
# ffmpeg's bound for one input, as the runner's decoder has it (runner.FFMPEG_TIMEOUT_S).
DECODE_TIMEOUT_S = 600.0
# A named output becomes `<id>.wav`: only plain names, never a path.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# The server refuses a config with no models while model management is off (app/server/config.cpp).
NOTHING_TO_REGISTER = ("audio.cpp has no model package to run: download one of the packages it runs (Mel-Band "
                       "RoFormer, ACE Music V1 Flash, ACE-Step 1.5 Turbo, a YuE2 package, SheetSage2, Qwen3-ASR, GigaAM, "
                       "ROSVOT or Music Flamingo) with its Download button in the Music Player's engine settings, "
                       "beside the audio.cpp fields")


# The flag that names a build which can limit the files a request reads (the fork's `audiocpp_server --help` lists it;
# app/server/api.md "read folders"). A build without it ignores the config's `read_folders` and lets a request read
# any file, so DPC writes the key only for a build that lists the flag.
READ_FOLDER_FLAG = "--read-folder"
READ_FOLDERS_REFUSAL_TEXT = "names a file outside the folders this server may read"
HELP_TIMEOUT_S = 10.0
# What a request names as a file the server reads (app/cli/request.cpp `build_request_from_json`, app/cli/
# request_read_folders.h `is_path_option`). `semantic_prefix_audio` is also in the fork's server list since 02f6428d;
# DPC mirrors it defensively so a request naming a file outside the input folder is still caught here.
_REQUEST_PATH_FIELDS = ("audio", "audio_path", "file", "source_audio", "target_voice", "prosody_ref", "style_ref",
                        "voice_ref")
_PATH_OPTION_SUFFIXES = ("_file", "_files", "_path", "_paths", "_dir", "_dirs", "_root", "_gguf", "_lora", "_library")
_PATH_OPTION_NAMES = frozenset({
    "source_audio", "target_voice", "prosody_ref", "style_ref", "voice_ref", "reference_audio", "continuation_audio",
    "voice_samples", "speaker_probabilities", "lora", "g2p_dict", "ref_image", "video", "semantic_prefix_audio"})


def is_path_option(key: str) -> bool:
    """Whether a request option is read as a file by the server, as `RequestReadFolders::is_path_option` decides (a
    family prefix such as `yue2.` is ignored), plus `semantic_prefix_audio`."""
    name = str(key).rsplit(".", 1)[-1]
    return name.endswith(_PATH_OPTION_SUFFIXES) or name in _PATH_OPTION_NAMES


def _option_pieces(value: str) -> List[str]:
    """The files one path option can name: the value whole, a JSON array of paths (Ming's `speaker_embedding_file`), or
    its comma-separated pieces (`voice_samples`); the server accepts the value only when every reading stays inside."""
    text = value.strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [str(p) if isinstance(p, str) else "" for p in parsed]
    pieces = [p.strip() for p in value.split(",")]
    return [value] + pieces if len(pieces) > 1 else [value]


def _lies_inside(path: str, folders: Sequence[Path]) -> bool:
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    for folder in folders:
        try:
            if resolved.is_relative_to(Path(folder).resolve()):
                return True
        except (OSError, ValueError, RuntimeError):
            continue
    return False


def request_path_problems(request: Mapping[str, Any], folders: Sequence[Path]) -> List[str]:
    """The fields of a `/v1/tasks/run` `request` that name a file the server may not be asked to read: a path that is
    not absolute (the model that opens it may resolve it against another folder than the server's check does) or lies
    outside every one of `folders`. Names the fields, never the paths (the answer reaches a reason shown on a job).
    `[]` when every path of the request is inside. The rules are the server's own for `--read-folder`."""
    problems: List[str] = []

    def check(field: str, value: Any) -> None:
        if not isinstance(value, str) or not value.strip():
            return   # the server ignores an empty value
        for piece in _option_pieces(value):
            if piece and (not os.path.isabs(piece) or not _lies_inside(piece, folders)):
                problems.append(field)
                return

    for name in _REQUEST_PATH_FIELDS:
        value = request.get(name)
        if isinstance(value, Mapping):   # voice_ref as {"type": "path", "path": ...}
            if value.get("type") == "path":
                check(f"{name}.path", value.get("path"))
        else:
            check(name, value)
    artifacts = request.get("artifacts")
    for index, artifact in enumerate(artifacts if isinstance(artifacts, list) else []):
        if isinstance(artifact, Mapping) and artifact.get("payload") is None and "path" in artifact:
            check(f"artifacts[{index}].path", artifact["path"])
    options = request.get("options")
    for key, value in (options.items() if isinstance(options, Mapping) else []):
        if is_path_option(key):
            for item in (value if isinstance(value, list) else [value]):
                check(f"options.{key}", item)
    return problems



@dataclass(frozen=True)
class PackagePrecision:
    """One precision of a model package, by audio.cpp's own `precision` word (model_specs/<family>.json
    `packages`): its file under `[music] audiocpp_models_dir` and its expected peak VRAM where one was
    measured (`vram_mib` None: unmeasured, and said so; never a guess). The person chooses one per package
    (ADR-051 amendment of 2026-12-17); DPC never picks a lower one on their behalf. The fetcher pins each
    (`managers/music_model_fetcher.py`)."""
    precision: str
    package: Path
    vram_mib: Optional[int] = None
    vram_note: str = "unmeasured"
    # Files needed beside `package`; such a package is registered by its folder (`yue2_registration`).
    companions: Tuple[Path, ...] = ()

    @property
    def label(self) -> str:
        return self.precision.upper()

    @property
    def files(self) -> Tuple[Path, ...]:
        """Every file the package is: `package`, then its companions."""
        return (self.package,) + tuple(self.companions)


@dataclass(frozen=True)
class ModelRegistration:
    """One entry of the server config's `models` (app/server/config.cpp): the id a run names, the package by
    absolute path, its family, task and mode. Registered `lazy`: it loads at its first run."""
    id: str
    path: Path
    family: str
    task: str
    mode: str = "offline"
    # The entry's `session_options` (app/server/config.cpp), `<family>.<option>` keys; empty: none sent.
    session_options: Tuple[Tuple[str, str], ...] = ()

    def as_config(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id, "family": self.family, "path": str(self.path), "task": self.task,
                               "mode": self.mode, "lazy": True}
        if self.session_options:
            out["session_options"] = dict(self.session_options)
        return out


# Mel-Band RoFormer, the vocal separator (audio.cpp docs/audio_tools.md "Mel-Band RoFormer": family
# `mel_band_roformer`, task `sep`, offline, a 44.1 kHz WAV in; src/models/roformer/session.cpp names the
# outputs `vocals` and, for a single-stem vocals package, `instrumental`, the mixture minus the vocals, at
# the input's rate and channels). audio.cpp offers F16 and Q8_0 (model_specs/mel_band_roformer.json); the
# default is F16, the one on the owner's node on 2026-12-17. Its weights are MIT, from
# mlx-community/mel-roformer-mlx (docs/model_licenses.md, the `mel_band_roformer` row). VRAM: 1.75 GiB at F16
# in the trial of 2026-12-17 (ADR-058 Rationale); Q8_0 unmeasured.
MEL_BAND_ROFORMER_MODEL_ID = "mel_band_roformer"
MEL_BAND_ROFORMER_FAMILY = "mel_band_roformer"
MEL_BAND_ROFORMER_TASK = "sep"
MEL_BAND_ROFORMER_PRECISIONS: Dict[str, PackagePrecision] = {
    "q8_0": PackagePrecision("q8_0", Path("Mel-Band-RoFormer-GGUF") / "mel-band-roformer-q8_0.gguf"),
    "f16": PackagePrecision("f16", Path("Mel-Band-RoFormer-GGUF") / "mel-band-roformer-f16.gguf", 1792,
                            "measured at F16 in the trial of 2026-12-17"),
}
MEL_BAND_ROFORMER_DEFAULT_PRECISION = "f16"
MEL_BAND_ROFORMER_PRECISION_SETTING = "audiocpp_mel_band_roformer_precision"
# The default precision's package (what a record names when nothing else is known).
MEL_BAND_ROFORMER_PACKAGE = MEL_BAND_ROFORMER_PRECISIONS[MEL_BAND_ROFORMER_DEFAULT_PRECISION].package
MEL_BAND_ROFORMER_RATE = 44100
MEL_BAND_ROFORMER_CHANNELS = 2
MEL_BAND_ROFORMER_VOCALS = "vocals"
MEL_BAND_ROFORMER_INSTRUMENTAL = "instrumental"
MEL_BAND_ROFORMER_NAME = "Mel-Band RoFormer"
MEL_BAND_ROFORMER_VRAM_MIB = 1792
MEL_BAND_ROFORMER_LICENCE = "mit"
MEL_BAND_ROFORMER_EXPECTED_DURATION_S = 20.0
# On the CPU backend, Mel-Band RoFormer took ~90 s for a 10 s clip (team chat 1179); give generous headroom
# based on the track length instead of the upload-size default (which cuts off a 4-minute song).
MEL_BAND_ROFORMER_CPU_TIMEOUT_BASE_S = 300.0
MEL_BAND_ROFORMER_CPU_TIMEOUT_PER_S = 20.0
MEL_BAND_ROFORMER_CPU_FALLBACK_DURATION_S = 300.0


def mel_band_roformer_cpu_timeout_s(duration_s: Optional[float]) -> float:
    """Timeout in seconds for Mel-Band RoFormer separation on the CPU backend."""
    valid = (isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool)
             and math.isfinite(duration_s) and duration_s > 0)
    dur = float(duration_s) if valid else MEL_BAND_ROFORMER_CPU_FALLBACK_DURATION_S
    return MEL_BAND_ROFORMER_CPU_TIMEOUT_BASE_S + MEL_BAND_ROFORMER_CPU_TIMEOUT_PER_S * dur


def _wav_duration_s(path: Path, *, rate: Optional[int], channels: int) -> Optional[float]:
    """Best-effort WAV duration in seconds for sizing a CPU separation timeout."""
    try:
        with wave.open(str(path), "rb") as wf:
            framerate = wf.getframerate()
            return wf.getnframes() / framerate if framerate > 0 else None
    except (wave.Error, OSError, EOFError, ValueError):
        pass
    if rate and rate > 0 and channels and channels > 0:
        try:
            return max(0, path.stat().st_size - 44) / (rate * channels * 2)
        except OSError:
            return None
    return None

# ACE Music V1 Flash, the `acemusic` song engine (ADR-058 decision 4; audio.cpp docs/models/ace_music.md): task
# `gen` (the session refuses any other), a caption and no audio in, 48 kHz stereo out. Request fields: api.md
# `TaskRequest`. DPC sends the model's own default steps and sampler, so the record says what ran. audio.cpp offers
# Q4_0, Q8_0 and F16 (model_specs/ace_music.json); Q8_0 is the default, the precision the owner chose by ear (ADR-051
# amendment of 2026-12-17). VRAM: 9.3 GiB at Q8_0 for a 60 s song, per the card's brief (not re-measured here);
# Q4_0 and F16 unmeasured. Licence: docs/model_licenses.md `ace_music` row; its section 3 asks for a visible
# "ACE Music" link.
ACE_MUSIC_MODEL_ID = "ace_music"
ACE_MUSIC_FAMILY = "ace_music"
ACE_MUSIC_TASK = "gen"
ACE_MUSIC_NAME = "ACE Music V1 Flash"
ACE_MUSIC_PRECISIONS: Dict[str, PackagePrecision] = {
    "q4_0": PackagePrecision("q4_0", Path("ACE-Music-V1-Flash-GGUF") / "ace-music-v1-flash-q4_0.gguf"),
    "q8_0": PackagePrecision("q8_0", Path("ACE-Music-V1-Flash-GGUF") / "ace-music-v1-flash-q8_0.gguf", 9523,
                             "at Q8_0 for a 60 s song, per the card's brief"),
    "f16": PackagePrecision("f16", Path("ACE-Music-V1-Flash-GGUF") / "ace-music-v1-flash-f16.gguf"),
}
ACE_MUSIC_DEFAULT_PRECISION = "q8_0"
ACE_MUSIC_PRECISION_SETTING = "audiocpp_ace_music_precision"
ACE_MUSIC_PACKAGE = ACE_MUSIC_PRECISIONS[ACE_MUSIC_DEFAULT_PRECISION].package
ACE_MUSIC_INFERENCE_STEPS = 15
ACE_MUSIC_SAMPLER = "ab3"
ACE_MUSIC_VRAM_MIB = 9523
ACE_MUSIC_LICENCE = "ace-music-v1-flash-community"
ACE_MUSIC_ATTRIBUTION = {"text": "ACE Music", "url": "https://acemusic.ai"}

# ACE-Step 1.5 Turbo on audio.cpp (docs/models/ace_step.md; model_specs/ace_step.json: family `ace_step`, task `gen`; the
# route is the request's `route`, `text2music`, `cover` and `repaint` here). One self-contained GGUF holds the DiT, the
# planner LM (1.7B), the text encoder and the VAE; the file name picks the DiT (`turbo`), so no load option is sent
# (src/models/ace_step/loader.cpp:21-29). audio.cpp's spec offers Turbo, Base and the XL variants at BF16 and Q8_0; DPC runs
# the Turbo package, the DiT acestep.cpp runs here (`js.FROM_TEXT_DIT_MODEL`), at `bf16` (audio.cpp's own default package)
# or `q8_0`, which audio.cpp's matrix grades "No (planner sampling can fail)" (docs/gguf.md), so it is offered and not the
# default. Peak VRAM unmeasured at both (the Q8_0 file is 5.8 GiB, the BF16 one 9.4 GiB); the card is asked for none, as for
# every package with no figure. Licence: MIT (docs/model_licenses.md, the `ace_step` row; ACE-Step/Ace-Step1.5). The files
# acestep.cpp runs (separate DiT, LM, text-encoder and VAE GGUFs of another layout) cannot serve it, so this is a
# separate download.
ACE_STEP_MODEL_ID = "ace_step"
ACE_STEP_FAMILY = "ace_step"
ACE_STEP_TASK = "gen"
ACE_STEP_NAME = "ACE-Step 1.5 Turbo"
ACE_STEP_PRECISIONS: Dict[str, PackagePrecision] = {
    "q8_0": PackagePrecision("q8_0", Path("ACE-Step1.5-GGUF") / "turbo" / "ace-step-1.5-turbo-q8_0.gguf", None,
                             "unmeasured; audio.cpp grades its Q8_0 planner as one whose sampling can fail"),
    "bf16": PackagePrecision("bf16", Path("ACE-Step1.5-GGUF") / "turbo" / "ace-step-1.5-turbo-bf16.gguf", 17400,
                             "a 6 s repaint of a 30 s song peaked at 17326 MiB with the server alone on the card on "
                             "2026-12-21 (a 30 s song from text: 12704 MiB); declared as the larger, rounded up"),
}
ACE_STEP_DEFAULT_PRECISION = "bf16"
ACE_STEP_PRECISION_SETTING = "audiocpp_ace_step_precision"
ACE_STEP_PACKAGE = ACE_STEP_PRECISIONS[ACE_STEP_DEFAULT_PRECISION].package
ACE_STEP_LICENCE = "mit"
# The routes DPC sends (`request.route`, model_specs/ace_step.json) and the rate and channels of the source a route reads
# (src/models/ace_step/vae_encoder.cpp and repaint.cpp: stereo 48 kHz; the engine takes a WAV and does not resample).
ACE_STEP_ROUTE_TEXT2MUSIC = "text2music"
ACE_STEP_ROUTE_COVER = "cover"
ACE_STEP_ROUTE_REPAINT = "repaint"
ACE_STEP_RATE = 48000
ACE_STEP_CHANNELS = 2
# audio.cpp's own defaults DPC leaves alone, so both ACE-Step engines run the same sampler where their fields agree: the
# steps (8, the turbo cap) are sent, as acestep.cpp's are (`job_schemas.FROM_TEXT_INFERENCE_STEPS`); the sampler, the
# shift, the guidance and the planner's sampling are the engine's own and are not sent.
# The ACE-Step job types that run on audio.cpp when it can: a new song from text, a cover (the `cover` route, no planner)
# and the region edits regenerate_region and fix_seam (the `repaint` route; remove_region needs no engine). Same style and
# a song from a track's lyrics are not ACE-Step's any more (`js.ACESTEP_WITHDRAWN_SONG_TYPES`, Mike's call, 2026-12-21: their
# quality is poor): they run on no ACE-Step engine, audio.cpp's or acestep.cpp's.
ACE_STEP_ON_AUDIOCPP_JOBS = (js.GENERATE_FROM_TEXT, js.COVER, "edit")
ACE_STEP_WITHDRAWN = js.ACESTEP_WITHDRAWN_WORDS

# SheetSage2, audio to a score (audio.cpp model_specs/sheetsage2.json: family `sheetsage2`, task `midi`, a recording in,
# an ABC score artifact out). One package, in the original precision (`orig`): the spec offers no other and its docs
# say Q8 is not supported, so there is no `[music]` precision setting for it and the settings table shows the word
# without a choice. The session option `attention_tile_rows` 1024 bounds each encoder score tensor below 512 MiB for
# the 300 s window (the spec's own advice). A cover job runs it for the score (`similar._cover_on_audiocpp`, Mike's call,
# team chat 783 and 791, 2026-12-19). Peak VRAM unmeasured. Licence: CC BY-NC 4.0 (the repository card).
SHEETSAGE2_MODEL_ID = "sheetsage2"
SHEETSAGE2_FAMILY = "sheetsage2"
SHEETSAGE2_TASK = "midi"
SHEETSAGE2_NAME = "SheetSage2"
SHEETSAGE2_INPUT_RATE = 48000   # the rate its run takes the source at (measured on the live server, 2026-12-19)
SHEETSAGE2_PRECISION = "orig"
SHEETSAGE2_PRECISIONS: Dict[str, PackagePrecision] = {
    SHEETSAGE2_PRECISION: PackagePrecision(
        SHEETSAGE2_PRECISION, Path("SheetSage2-GGUF") / "sheetsage2-orig.gguf", 4306,
        "a 5:17 source, measured alone on an empty card on 2026-12-19, with session option "
        "sheetsage2.attention_tile_rows 1024"),
}
SHEETSAGE2_PACKAGE = SHEETSAGE2_PRECISIONS[SHEETSAGE2_PRECISION].package
SHEETSAGE2_SESSION_OPTIONS: Tuple[Tuple[str, str], ...] = (("sheetsage2.attention_tile_rows", "1024"),)
SHEETSAGE2_LICENCE = "cc-by-nc-4.0"

# Two speech-recognition packages (audio.cpp model_specs/qwen3_asr.json and gigaam_asr.json: task `asr`, a recording in,
# a transcript out). This slice only downloads and registers them so a lyrics track can be tried on both; no job runs on
# them and Transcribe stays on Whisper (Mike's call, team chat 840, 2026-12-19). Qwen3-ASR 1.7B comes in Q8_0 (the
# default) and F16, so `[music] audiocpp_qwen3_asr_precision` chooses it as the others do; GigaAM v4 (RNN-T head, punctuated
# by default, so no session option) comes in F16 (the default) and Q8_0 (`audiocpp_gigaam_asr_precision`), published in
# amx-community/GigaAM-v4-GGUF because audio.cpp's own repository carries no v4 (docs/models/gigaam_asr.md; Mike's call,
# team chat 842). Peak VRAM unmeasured for both. Licences: Apache-2.0 (Qwen3-ASR) and MIT (GigaAM v4), per the model cards.
QWEN3_ASR_MODEL_ID = "qwen3_asr"
QWEN3_ASR_FAMILY = "qwen3_asr"
QWEN3_ASR_TASK = "asr"
QWEN3_ASR_NAME = "Qwen3-ASR 1.7B"
QWEN3_ASR_PRECISIONS: Dict[str, PackagePrecision] = {
    "q8_0": PackagePrecision("q8_0", Path("Qwen3-ASR-1.7B-GGUF") / "qwen3-asr-1.7b-q8_0.gguf"),
    "f16": PackagePrecision("f16", Path("Qwen3-ASR-1.7B-GGUF") / "qwen3-asr-1.7b-f16.gguf"),
}
QWEN3_ASR_DEFAULT_PRECISION = "q8_0"
QWEN3_ASR_PRECISION_SETTING = "audiocpp_qwen3_asr_precision"
QWEN3_ASR_LICENCE = "apache-2.0"

GIGAAM_ASR_MODEL_ID = "gigaam_asr"
GIGAAM_ASR_FAMILY = "gigaam_asr"
GIGAAM_ASR_TASK = "asr"
GIGAAM_ASR_NAME = "GigaAM v4"
GIGAAM_ASR_PRECISIONS: Dict[str, PackagePrecision] = {
    "q8_0": PackagePrecision("q8_0", Path("GigaAM-ASR-GGUF") / "gigaam-v4-rnnt-q8_0.gguf"),
    "f16": PackagePrecision("f16", Path("GigaAM-ASR-GGUF") / "gigaam-v4-rnnt-f16.gguf"),
}
GIGAAM_ASR_DEFAULT_PRECISION = "f16"
GIGAAM_ASR_PRECISION_SETTING = "audiocpp_gigaam_asr_precision"

# GigaAM VAD (audio.cpp model_specs/gigaam_vad.json: family `gigaam_vad`, task `vad`, experimental), a voice-activity
# detector that finds where speech is, so the silent parts are not transcribed. One package in F32, the file
# docs/models/gigaam_vad.md names (`gigaam-vad-f32.gguf`, not the v4 repository's `gigaam-v4-vad.gguf`), so no `[music]`
# precision setting. No job runs on it yet (Mike's call, team chat 845, 2026-12-19). VRAM unmeasured. Licence: MIT.
GIGAAM_VAD_MODEL_ID = "gigaam_vad"
GIGAAM_VAD_FAMILY = "gigaam_vad"
GIGAAM_VAD_TASK = "vad"
GIGAAM_VAD_NAME = "GigaAM VAD"
GIGAAM_VAD_PRECISION = "f32"
GIGAAM_VAD_PRECISIONS: Dict[str, PackagePrecision] = {
    GIGAAM_VAD_PRECISION: PackagePrecision(GIGAAM_VAD_PRECISION, Path("GigaAM-VAD-GGUF") / "gigaam-vad-f32.gguf"),
}
GIGAAM_VAD_PACKAGE = GIGAAM_VAD_PRECISIONS[GIGAAM_VAD_PRECISION].package

# ROSVOT (audio.cpp model_specs/rosvot.json: family `rosvot`, task `midi`, singing in, notes out; docs/models/rosvot.md), the
# vocal line of a cover in notes: pitch (MIDI, 0 a rest), start and end in seconds, a word index. One package in F32
# (`ROSVOT-GGUF/rosvot-f32.gguf` in audio-cpp/SoulX-Singer-GGUF), so no `[music]` precision setting. A request is limited to
# about 160 s and wants a clean vocal, so a cover cuts the separated stem into chunks (`rosvot_score.py`). The run takes
# `output_format=json`; the notes come back in `custom_schema_output` (`rosvot-notes-v1`) and as the `result` artifact.
# VRAM unmeasured. Licence (audio.cpp docs/model_licenses.md): Apache-2.0 for the distributed checkpoints, MIT for the ROSVOT and RWBD
# code (tests/rosvot/NOTICE), Apache-2.0 for the RMVPE weights it embeds (tests/rosvot/LICENSE.rmvpe).
ROSVOT_MODEL_ID = "rosvot"
ROSVOT_FAMILY = "rosvot"
ROSVOT_TASK = "midi"
ROSVOT_NAME = "ROSVOT"
ROSVOT_INPUT_RATE = 24000        # audio.cpp mixes to mono and resamples to 24 kHz itself; the file is sent at it
ROSVOT_MAX_REQUEST_S = 150.0     # the model takes about 160 s; a chunk stays under it
ROSVOT_PRECISION = "f32"
ROSVOT_PRECISIONS: Dict[str, PackagePrecision] = {
    ROSVOT_PRECISION: PackagePrecision(ROSVOT_PRECISION, Path("ROSVOT-GGUF") / "rosvot-f32.gguf"),
}
ROSVOT_PACKAGE = ROSVOT_PRECISIONS[ROSVOT_PRECISION].package
ROSVOT_LICENCE = "apache-2.0+mit"
GIGAAM_ASR_LICENCE = "mit"

# Whisper large-v3-turbo Q8_0 (audio.cpp family `crisperwhisper`, which runs plain Whisper checkpoints too:
# docs/models/crisperwhisper.md), the model the voice provider `local_whisper` hears with when audio.cpp and this package are
# here (Mike's call, DPC Project team chat 936-942, 2026-12-20; `AudioCppTranscriber`). One package, one precision, so no
# `[music]` key chooses it; it is pinned in `managers/music_model_fetcher.py` (amx-community's conversion of
# openai/whisper-large-v3-turbo, MIT). `WHISPER_PACKAGE_KEY` is the package's word for `precisions_of`, `package_name` and
# the fetcher; the family audio.cpp is told is `crisperwhisper`. VRAM: `WHISPER_VRAM_MIB` below. The folder is written as
# audio.cpp's own spec has it (`model_specs/crisperwhisper.json`, `target_directory` of `whisper_large_v3_turbo_q8_0`),
# lower case: a package its model manager fetched is found on a case-sensitive file system too.
WHISPER_PACKAGE_KEY = "whisper_large_v3_turbo"
WHISPER_MODEL_ID = "whisper_large_v3_turbo"
WHISPER_FAMILY = "crisperwhisper"
WHISPER_TASK = "asr"
WHISPER_NAME = "Whisper large-v3-turbo"
WHISPER_CHECKPOINT = "openai/whisper-large-v3-turbo"   # the provider's `model` this package stands for
WHISPER_INPUT_RATE = 16000                              # the rate Whisper takes; a 16 kHz mono WAV
WHISPER_PRECISION = "q8_0"
# VRAM: measured 2026-12-20 on an RTX PRO 4500 Blackwell (CUDA 13) with the server alone on an otherwise empty card:
# the card's memory.used, which includes the CUDA context, peaked at 1364 MiB, flat across inputs of 6, 21, 45 and 56 s
# (1360 to 1364), and read 0 MiB after the stop. Declared as 1400, rounded up a little. The CPU server holds none.
WHISPER_VRAM_MIB = 1400
WHISPER_PRECISIONS: Dict[str, PackagePrecision] = {
    WHISPER_PRECISION: PackagePrecision(
        WHISPER_PRECISION, Path("whisper-large-v3-turbo-GGUF") / "whisper-large-v3-turbo-q8_0.gguf", WHISPER_VRAM_MIB,
        "the server alone on the card, context included, measured at 1364 MiB, rounded up"),
}
WHISPER_PACKAGE = WHISPER_PRECISIONS[WHISPER_PRECISION].package
WHISPER_LICENCE = "mit"

# Music Flamingo 2601 Q8_0 (audio.cpp family `audio_flamingo`, task `asr`, offline: docs/models/audio_flamingo.md,
# model_specs/audio_flamingo.json, package `music_flamingo_2601_q8_0`), the describer's audio model when `[music]
# describe_alias` is `auto` or `audiocpp` (`music/describe.py`, `MusicCommandsMixin._music_describe_on_audiocpp`). A run takes a
# 16 kHz mono WAV and `options.instruct` (the question) and answers `text`; its audio limit is 20 minutes
# (`processor_config.json` `max_audio_len` 1200, enforced at src/models/audio_flamingo/frontend.cpp:47). audio.cpp
# publishes this checkpoint at Q8_0 only, so no `[music]` key chooses a precision. `MUSIC_FLAMINGO_PACKAGE_KEY` is the
# package's word for `precisions_of`, `package_name` and the fetcher (the family audio.cpp is told is `audio_flamingo`,
# which Audio Flamingo 3 and Next share). VRAM: nobody has measured it here, so it is None and the dialog says
# "unmeasured" (the file is 8.67 GiB; the weights alone are about that, plus the audio context). Licence: the NVIDIA
# OneWay Noncommercial License, non-commercial research use only (audio.cpp docs/model_licenses.md, the
# `audio_flamingo` row; the model card), which the consent dialog says.
MUSIC_FLAMINGO_PACKAGE_KEY = "music_flamingo_2601"
MUSIC_FLAMINGO_MODEL_ID = "music_flamingo_2601"
MUSIC_FLAMINGO_FAMILY = "audio_flamingo"
MUSIC_FLAMINGO_TASK = "asr"
MUSIC_FLAMINGO_NAME = "Music Flamingo 2601"
MUSIC_FLAMINGO_INPUT_RATE = 16000
MUSIC_FLAMINGO_MAX_AUDIO_S = 1200.0
MUSIC_FLAMINGO_PRECISION = "q8_0"
MUSIC_FLAMINGO_PRECISIONS: Dict[str, PackagePrecision] = {
    MUSIC_FLAMINGO_PRECISION: PackagePrecision(
        MUSIC_FLAMINGO_PRECISION, Path("Audio-Flamingo-GGUF") / "music-flamingo-2601-q8_0.gguf", 10500,
        "a 150 s track described whole peaked at 10418 MiB with the server alone on the card on 2026-12-21, rounded up"),
}
MUSIC_FLAMINGO_PACKAGE = MUSIC_FLAMINGO_PRECISIONS[MUSIC_FLAMINGO_PRECISION].package
MUSIC_FLAMINGO_LICENCE = "nvidia-oneway-noncommercial"

# YuE2 on audio.cpp (audio.cpp docs/models/yue2.md: family `yue2`, task `gen`, lyrics and a style in, 48 kHz stereo
# out, the ABC score and, with `export_semantic`, the semantic codes as artifacts). This slice runs the RS-FTW 4.6B
# backbones (goldhub's finetunes of YuE2 3B with 38 layers instead of 28), each one GGUF file that holds the
# backbone, the VAE, the tokenizer and the configuration; the job's `backbone` names the package
# (`job_schemas.YUE2_AUDIOCPP_BACKBONES`, Mike's call, 2026-12-18). The 3B (`stock`) package is a folder: the main
# GGUF, the F16 VAE and four sidecars, loaded by session options (docs/models/yue2.md, "Component Selection");
# Q8_0 and BF16 for all three.
# VRAM: RS-FTW v2 Q8_0 peaked at 5928 and 6488 MiB for two 60 s songs in the live check of 2026-12-18 (32 steps,
# cot full); the rest unmeasured. Licence: CC BY-NC-SA 4.0 for RS-FTW, CC BY-NC 4.0 for the 3B.
YUE2_FAMILY = "yue2"
YUE2_TASK = "gen"
YUE2_RS_FTW_V2 = "rs-ftw-4.6b-v2"
YUE2_RS_FTW_V1 = "rs-ftw-4.6b"
YUE2_STOCK = js.YUE2_STOCK
YUE2_RS_FTW_BACKBONES = (YUE2_RS_FTW_V2, YUE2_RS_FTW_V1)   # only audio.cpp runs these; `stock` runs on either
YUE2_NAMES = {YUE2_RS_FTW_V2: "YuE2 RS-FTW 4.6B v2", YUE2_RS_FTW_V1: "YuE2 RS-FTW 4.6B", YUE2_STOCK: "YuE2 3B"}
_YUE2_DIR = Path("Yue2-3B-GGUF")
YUE2_STOCK_VAE = _YUE2_DIR / "yue2-vae-f16.gguf"
YUE2_STOCK_COMPANIONS: Tuple[Path, ...] = (
    YUE2_STOCK_VAE,
    _YUE2_DIR / "sidecars" / "yue2-model-config.json",
    _YUE2_DIR / "sidecars" / "yue2-generation-config.json",
    _YUE2_DIR / "sidecars" / "yue2-qwen.tiktoken",
    _YUE2_DIR / "sidecars" / "yue2-vae-config.json",
)
YUE2_PRECISIONS: Dict[str, Dict[str, PackagePrecision]] = {
    YUE2_RS_FTW_V2: {
        "q8_0": PackagePrecision("q8_0", _YUE2_DIR / YUE2_RS_FTW_V2 / "yue2-rs-ftw-4.6b-v2-q8_0.gguf", 6488,
                                 "the higher of two 60 s songs at Q8_0 in the live check of 2026-12-18"),
        "bf16": PackagePrecision("bf16", _YUE2_DIR / YUE2_RS_FTW_V2 / "yue2-rs-ftw-4.6b-v2-bf16.gguf"),
    },
    YUE2_RS_FTW_V1: {
        "q8_0": PackagePrecision("q8_0", _YUE2_DIR / YUE2_RS_FTW_V1 / "yue2-rs-ftw-4.6b-q8_0.gguf"),
        "bf16": PackagePrecision("bf16", _YUE2_DIR / YUE2_RS_FTW_V1 / "yue2-rs-ftw-4.6b-bf16.gguf"),
    },
    YUE2_STOCK: {
        "q8_0": PackagePrecision("q8_0", _YUE2_DIR / "yue2-3b-q8_0.gguf", 4852,
                                 "one 60 s song at Q8_0, measured alone on an empty card on 2026-12-19",
                                 companions=YUE2_STOCK_COMPANIONS),
        "bf16": PackagePrecision("bf16", _YUE2_DIR / "yue2-3b-bf16.gguf", companions=YUE2_STOCK_COMPANIONS),
    },
}
# Every precision some YuE2 package offers: what `[music] audiocpp_yue2_precision` may say.
YUE2_PRECISION_WORDS: Dict[str, PackagePrecision] = {w: p for offered in YUE2_PRECISIONS.values()
                                                     for w, p in offered.items()}
YUE2_DEFAULT_PRECISION = "q8_0"
YUE2_PRECISION_SETTING = "audiocpp_yue2_precision"
# The codec's frame rate: `semantic_max_tokens` is the duration cap times this (docs/models/yue2.md).
YUE2_FRAMES_PER_S = 25

# The YuE2 audio tokenizer (docs/models/yue2.md, "Continuing From a Recording"): a head on MERT-v2-FullSong that turns a
# WAV into the semantic codes a same-style song opens on (`semantic_prefix_audio`, with `stop_after` `prefix` the codes
# alone). It is not part of a YuE2 package: the session names the head (`yue2.audio_tokenizer_gguf`) and the MERT file it
# reads (`yue2.mert_gguf`), both in yue2.cpp's GGUF conversion. One precision, Q8_0 (0.9 GB together, released after each
# request by audio.cpp's `yue2.mem_saver`), so no `[music]` precision setting; its peak VRAM is unmeasured. The two files
# share a folder, as the head wants MERT of its own quant beside it. CC BY-NC 4.0.
YUE2_AUDIO_TOKENIZER_FAMILY = "yue2_audio_tokenizer"
YUE2_AUDIO_TOKENIZER_NAME = "YuE2 audio tokenizer"
YUE2_AUDIO_TOKENIZER_PRECISION = "q8_0"
YUE2_AUDIO_TOKENIZER_OPTION = "yue2.audio_tokenizer_gguf"
YUE2_MERT_OPTION = "yue2.mert_gguf"
# YuE2 LoRA session options (src/models/yue2/session.cpp): at most 1 AR + 1 NAR per session.
YUE2_AR_LORA_OPTION = "yue2.ar_lora"
YUE2_AR_LORA_SCALE_OPTION = "yue2.ar_lora_scale"
YUE2_NAR_LORA_OPTION = "yue2.nar_lora"
YUE2_NAR_LORA_SCALE_OPTION = "yue2.nar_lora_scale"
_YUE2_AUDIO_TOKENIZER_DIR = Path("YuE2-Audio-Tokenizer-GGUF")
YUE2_MERT = _YUE2_AUDIO_TOKENIZER_DIR / "MERT-v2-FullSong-Q8_0.gguf"
YUE2_AUDIO_TOKENIZER_PRECISIONS: Dict[str, PackagePrecision] = {
    YUE2_AUDIO_TOKENIZER_PRECISION: PackagePrecision(
        YUE2_AUDIO_TOKENIZER_PRECISION, _YUE2_AUDIO_TOKENIZER_DIR / "yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf",
        5500, "a same-style job (a 30 s section, two 60 s takes on the stock 3B Q8_0, which shares the session) peaked "
              "at 5494 MiB on an empty card on 2026-12-21, rounded up", companions=(YUE2_MERT,)),
}
YUE2_AUDIO_TOKENIZER_HEAD = YUE2_AUDIO_TOKENIZER_PRECISIONS[YUE2_AUDIO_TOKENIZER_PRECISION].package
# The two files of the package: where they may be used in place from yue2.cpp's folder (`AudioCppServer.package_path`).
_YUE2_AUDIO_TOKENIZER_FILES = frozenset({YUE2_AUDIO_TOKENIZER_HEAD, YUE2_MERT})
YUE2_AUDIO_TOKENIZER_LICENCE = "cc-by-nc-4.0"


def yue2_model_id(backbone: str) -> str:
    """The id a YuE2 package is registered and run under: one per backbone, so both can be registered at once."""
    return f"{YUE2_FAMILY}-{backbone}"


def package_source_url(family: str, precision: str, backbone: Optional[str] = None) -> str:
    """Where a package's file came from, for a record's `source_url`: the file in its GGUF repository at the
    pinned revision (`managers/music_model_fetcher.py`, the one source of the pins). `backbone` names a YuE2
    package."""
    from ..managers import music_model_fetcher as mmf   # the fetcher reads this module's catalogue
    pinned = mmf.for_package(family, backbone).PRECISIONS[precision]
    return f"https://huggingface.co/{pinned.repo}/blob/{pinned.revision}/{pinned.name}"


def package_licence_url(family: str, backbone: Optional[str] = None) -> str:
    """A package's licence at the pinned revision, the one the consent dialog shows (`LICENCE["url"]`)."""
    from ..managers import music_model_fetcher as mmf
    return str(mmf.for_package(family, backbone).LICENCE["url"])


def package_licence(family: str, backbone: Optional[str] = None) -> str:
    """A package's licence key, as the consent dialog shows it (`LICENCE["key"]`)."""
    from ..managers import music_model_fetcher as mmf
    return str(mmf.for_package(family, backbone).LICENCE["key"])


def ace_step_audiocpp_problem(job_type: str, engine: Any) -> Optional[str]:
    """Why an ACE-Step job of `job_type` does not run on audio.cpp (`engine`, the audio.cpp server or None), or None when
    it does: the ONE rule the runner, the capability report, the form's "runs on" words and the door all ask, so the
    engine a job runs on, the one the report names and the reason of a refusal never disagree. audio.cpp runs it when the
    job type is one it carries (`ACE_STEP_ON_AUDIOCPP_JOBS`) and both its server and the chosen ACE-Step package are here
    (`AudioCppServer.ace_step_problem`; `acestep.cpp` is retired, ADR-058). A type withdrawn from ACE-Step
    answers `ACE_STEP_WITHDRAWN`: no ACE-Step engine runs it. No path in the words: the report
    reaches peers. Blocking (a few `stat`s)."""
    if job_type not in ACE_STEP_ON_AUDIOCPP_JOBS:
        return ACE_STEP_WITHDRAWN
    ask = getattr(engine, "ace_step_problem", None)
    if engine is None or not callable(ask):
        return "audio.cpp is not set up in this DPC"
    try:
        return ask()
    except Exception:
        logger.warning("audio.cpp: asking whether ACE-Step can run there failed", exc_info=True)
        return "audio.cpp could not be asked whether ACE-Step can run there"


def precisions_of(family: str, backbone: Optional[str] = None) -> Dict[str, PackagePrecision]:
    """The precisions audio.cpp offers for a package: Mel-Band RoFormer's, ACE Music's or a YuE2 backbone's."""
    if family == MEL_BAND_ROFORMER_FAMILY:
        return MEL_BAND_ROFORMER_PRECISIONS
    if family == ACE_MUSIC_FAMILY:
        return ACE_MUSIC_PRECISIONS
    if family == ACE_STEP_FAMILY:
        return ACE_STEP_PRECISIONS
    if family == SHEETSAGE2_FAMILY:
        return SHEETSAGE2_PRECISIONS
    if family == QWEN3_ASR_FAMILY:
        return QWEN3_ASR_PRECISIONS
    if family == GIGAAM_ASR_FAMILY:
        return GIGAAM_ASR_PRECISIONS
    if family == GIGAAM_VAD_FAMILY:
        return GIGAAM_VAD_PRECISIONS
    if family == ROSVOT_FAMILY:
        return ROSVOT_PRECISIONS
    if family == WHISPER_PACKAGE_KEY:
        return WHISPER_PRECISIONS
    if family == YUE2_AUDIO_TOKENIZER_FAMILY:
        return YUE2_AUDIO_TOKENIZER_PRECISIONS
    if family == MUSIC_FLAMINGO_PACKAGE_KEY:
        return MUSIC_FLAMINGO_PRECISIONS
    if family == YUE2_FAMILY and backbone in YUE2_PRECISIONS:
        return YUE2_PRECISIONS[str(backbone)]
    raise KeyError(f"{family} {backbone or ''}".strip())


def package_name(family: str, backbone: Optional[str] = None) -> str:
    """A package's name as people read it."""
    if family == MEL_BAND_ROFORMER_FAMILY:
        return MEL_BAND_ROFORMER_NAME
    if family == ACE_MUSIC_FAMILY:
        return ACE_MUSIC_NAME
    if family == ACE_STEP_FAMILY:
        return ACE_STEP_NAME
    if family == SHEETSAGE2_FAMILY:
        return SHEETSAGE2_NAME
    if family == QWEN3_ASR_FAMILY:
        return QWEN3_ASR_NAME
    if family == GIGAAM_ASR_FAMILY:
        return GIGAAM_ASR_NAME
    if family == GIGAAM_VAD_FAMILY:
        return GIGAAM_VAD_NAME
    if family == ROSVOT_FAMILY:
        return ROSVOT_NAME
    if family == WHISPER_PACKAGE_KEY:
        return WHISPER_NAME
    if family == YUE2_AUDIO_TOKENIZER_FAMILY:
        return YUE2_AUDIO_TOKENIZER_NAME
    if family == MUSIC_FLAMINGO_PACKAGE_KEY:
        return MUSIC_FLAMINGO_NAME
    return YUE2_NAMES[str(backbone)]


# -- settings ----------------------------------------------------------------------


@dataclass(frozen=True)
class AudioCppConfig:
    binary: Path
    # The folder of the model packages; each registration names its package by absolute path.
    models_dir: Path
    port: int = DEFAULT_PORT
    idle_stop_s: float = DEFAULT_IDLE_STOP_S
    log_path: Optional[Path] = None
    start_timeout_s: float = START_TIMEOUT_S
    # The default binary, when `audiocpp_binary` names another one (logged once as an override).
    default_binary: Optional[Path] = None
    # Each package's chosen precision (`[music] audiocpp_mel_band_roformer_precision`, `audiocpp_ace_music_precision`,
    # `audiocpp_qwen3_asr_precision`, `audiocpp_gigaam_asr_precision`, `audiocpp_yue2_precision`, the last one for every YuE2 backbone).
    mel_band_roformer_precision: str = MEL_BAND_ROFORMER_DEFAULT_PRECISION
    ace_music_precision: str = ACE_MUSIC_DEFAULT_PRECISION
    ace_step_precision: str = ACE_STEP_DEFAULT_PRECISION
    qwen3_asr_precision: str = QWEN3_ASR_DEFAULT_PRECISION
    gigaam_asr_precision: str = GIGAAM_ASR_DEFAULT_PRECISION
    yue2_precision: str = YUE2_DEFAULT_PRECISION
    # `--backend` of the server (audio.cpp's own word: `cpu`, `cuda`, `metal`, ...); None passes none, and the server
    # takes its default (cuda). DPC's pinned build gets the word its platform and this host need
    # (`audiocpp_fetcher.server_backend`); an override gets none; a transcriber sets its own (`AudioCppTranscriber`).
    backend: Optional[str] = None
    # yue2.cpp's models folder (`[music] yue2_models_dir`): its copies of the YuE2 audio tokenizer's two files are used in
    # place when audio.cpp's folder has none (`AudioCppServer.package_path`). None looks nowhere.
    yue2_models_dir: Optional[Path] = None
    # YuE2 LoRA adapters folder (`[music] yue2_adapters_dir`) and instrumental adapter name
    # (`[music] yue2_instrumental_adapter`, None when "none").
    yue2_adapters_dir: Optional[Path] = None
    yue2_instrumental_adapter: Optional[str] = "YuE2-instrumental-cot-full-loras"


def default_binary(dpc_home: Path) -> Path:
    """The server of DPC's pinned build under `dpc_home`, installed or not."""
    return audiocpp_fetcher.install_root(dpc_home) / BINARY_NAME


def server_present(config: "AudioCppConfig") -> bool:
    """Whether the server `config` names is here: an override is any file; DPC's own build counts only as
    `audiocpp_fetcher` installed it (its marker names this tag and platform). Blocking: a stat and a small read."""
    if config.default_binary is not None:
        return config.binary.is_file()
    return audiocpp_fetcher.is_installed(config.binary.parent)


def default_models_dir(dpc_home: Path) -> Path:
    return Path(dpc_home) / "models" / "audio-cpp"


def read_config(get: Callable[[str, str, str], Any], dpc_home: Path) -> AudioCppConfig:
    """The `[music]` audiocpp settings through `get(section, key, fallback)` (a `Settings.get`). A value
    that does not parse is logged and replaced by its default."""
    home = Path(dpc_home)
    s = SettingsReader(get)
    default = default_binary(home)
    binary = s.path("audiocpp_binary") or default
    from . import yue2_adapters as _yue2
    y_models = s.path("yue2_models_dir") or home / "models" / "music" / "yue2"
    raw_inst = s.text("yue2_instrumental_adapter")
    inst = None if raw_inst.lower() == "none" else (raw_inst or _yue2.DEFAULT_INSTRUMENTAL_ADAPTER)
    return AudioCppConfig(binary=binary, models_dir=s.path("audiocpp_models_dir") or default_models_dir(home),
                          port=s.port("audiocpp_port", DEFAULT_PORT),
                          idle_stop_s=s.seconds("audiocpp_idle_stop_s", DEFAULT_IDLE_STOP_S),
                          log_path=home / "logs" / LOG_NAME,
                          default_binary=default if binary != default else None,
                          backend=(audiocpp_fetcher.server_backend(audiocpp_fetcher.card_seen())
                                   if binary == default else None),
                          mel_band_roformer_precision=_precision(s, MEL_BAND_ROFORMER_PRECISION_SETTING,
                                                                 MEL_BAND_ROFORMER_PRECISIONS,
                                                                 MEL_BAND_ROFORMER_DEFAULT_PRECISION),
                          ace_music_precision=_precision(s, ACE_MUSIC_PRECISION_SETTING, ACE_MUSIC_PRECISIONS,
                                                         ACE_MUSIC_DEFAULT_PRECISION),
                          ace_step_precision=_precision(s, ACE_STEP_PRECISION_SETTING, ACE_STEP_PRECISIONS,
                                                        ACE_STEP_DEFAULT_PRECISION),
                          qwen3_asr_precision=_precision(s, QWEN3_ASR_PRECISION_SETTING, QWEN3_ASR_PRECISIONS,
                                                         QWEN3_ASR_DEFAULT_PRECISION),
                          gigaam_asr_precision=_precision(s, GIGAAM_ASR_PRECISION_SETTING, GIGAAM_ASR_PRECISIONS,
                                                          GIGAAM_ASR_DEFAULT_PRECISION),
                          yue2_precision=_precision(s, YUE2_PRECISION_SETTING, YUE2_PRECISION_WORDS,
                                                    YUE2_DEFAULT_PRECISION),
                          yue2_models_dir=y_models,
                          yue2_adapters_dir=s.path("yue2_adapters_dir") or (y_models / _yue2.DEFAULT_ADAPTERS_SUBDIR),
                          yue2_instrumental_adapter=inst)


def _precision(s: SettingsReader, key: str, offered: Mapping[str, PackagePrecision], default: str) -> str:
    """A package's precision from `[music] key`, as audio.cpp spells it (`f16`, `q8_0`; case is ignored). Empty
    means the default; a word audio.cpp does not offer for this package is logged and replaced by the default."""
    raw = s.text(key).lower()
    if not raw:
        return default
    if raw not in offered:
        logger.warning("[music] %s %r is not a precision audio.cpp offers for this package (%s); using %s",
                       key, raw, ", ".join(offered), default)
        return default
    return raw


# -- input audio (ADR-058: WAV only, at the model's own rate) -----------------------


_A_FOLDER_PATH = re.compile(r"(?<![\w.\-])(?:[A-Za-z]:)?[\\/](?:[^\s\\/:\"'|]+[\\/])+")


def _without_paths(text: str, *paths: Any) -> str:
    """`text` with the files `paths` (a Path or a string) cut down to the file's name, their folders cut out, and any
    other path in it cut to its tail: an ffmpeg error quotes what it was given, and the message reaches a peer and the log.
    Each path is known as given and resolved, and matched with either slash at each separator, in any case; the
    pattern `_A_FOLDER_PATH` is the last resort."""
    found: Dict[str, Tuple[str, bool]] = {}   # spelled -> (what it becomes, whether it is a folder)
    for given in paths:
        if not given:
            continue
        here = Path(given)
        spellings = {str(here)}
        try:
            spellings.add(str(here.resolve()))
        except (OSError, RuntimeError, ValueError):
            pass
        for full in spellings:
            found.setdefault(full, (Path(full).name, False))
            for folder in Path(full).parents:
                # An anchor alone (`C:\`, `/`, `.`) is no one's folder, nor is a bare relative name (`a`) one to cut
                # out of every sentence.
                if folder.name and any(sep in str(folder) for sep in "\\/"):
                    found.setdefault(str(folder), ("", True))
    for spelled in sorted(found, key=len, reverse=True):
        if not any(sep in spelled for sep in "\\/"):
            continue   # a bare name is left as it stands
        replacement, is_folder = found[spelled]
        pattern = "".join(r"[\\/]" if ch in "\\/" else re.escape(ch) for ch in spelled)
        if is_folder:
            # What follows a folder is another path of the same folder: a lone separator is left in front of it, for the
            # pattern below to cut with the folders after it.
            text = re.sub(pattern + r"(?:([\\/])|(?!\w))", lambda m: "/" if m.group(1) else "", text,
                          flags=re.IGNORECASE)
        else:
            text = re.sub(pattern, lambda _m, r=replacement: r, text, flags=re.IGNORECASE)
    return _A_FOLDER_PATH.sub("", text)


def decode_to_wav(source: Path, dest: Path, *, rate: int, channels: int,
                  tools: Optional[MediaTools] = None) -> None:
    """Any audio ffmpeg reads into a 16-bit PCM WAV at `rate` Hz and `channels` channels, through the
    process registry as the runner's decoder runs it. Blocking: call it through `asyncio.to_thread`."""
    if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
        raise MusicEngineError("invalid_params", f"the input rate must be a whole number of Hz above 0, not {rate!r}")
    if isinstance(channels, bool) or not isinstance(channels, int) or channels <= 0:
        raise MusicEngineError("invalid_params", f"the input channels must be a whole number above 0, not {channels!r}")
    found = tools or MediaTools.discover()
    if not found.ffmpeg:
        raise MusicEngineError("not_installed", "ffmpeg is not on PATH; audio.cpp takes WAV only at the model's own "
                                                "rate, and DPC converts its input with ffmpeg (install ffmpeg)")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # The raw error names the folder; say the file's name and what kind of failure.
        raise MusicEngineError("decode_failed", f"the folder for the WAV of {Path(source).name} could not be made "
                                                f"({exc.__class__.__name__})") from None
    cmd = [found.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
           "-map", "0:a:0", "-vn", "-ac", str(channels), "-ar", str(rate), "-c:a", "pcm_s16le", "-f", "wav",
           str(dest)]
    try:
        result = found.runner(cmd, timeout=DECODE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # The raw exception carries the whole command line, paths included; say the file's name and the bound.
        raise MusicEngineError("decode_failed", f"ffmpeg took longer than {DECODE_TIMEOUT_S:g} s to convert "
                                                f"{Path(source).name} to WAV at {rate} Hz") from None
    except OSError as exc:
        raise MusicEngineError("decode_failed", f"ffmpeg could not be run to convert {Path(source).name} to WAV "
                                                f"({exc.__class__.__name__})") from None
    if result.returncode != 0:
        err = _without_paths((result.stderr or b"").decode("utf-8", errors="replace"), source, dest,
                             found.ffmpeg).strip()[-400:]
        raise MusicEngineError("decode_failed", f"ffmpeg could not convert {Path(source).name} to WAV at "
                                                f"{rate} Hz (rc {result.returncode}): {err}")


# -- the supervisor ----------------------------------------------------------------


class AudioCppServer(SupervisedEngine):
    """The DPC-owned `audiocpp_server` child and its calls. One instance per backend."""

    KEY = KEY
    ENGINE = ENGINE_ID
    DISPLAY = "audio.cpp"
    NAME = ENGINE_NAME
    PROCESS_LAUNCHER = PROCESS_LAUNCHER
    BINARY_NAME = BINARY_NAME
    LOG_NAME = LOG_NAME
    IDENTITY_CACHE = IDENTITY_CACHE
    PORT_SETTING = "audiocpp_port"
    PROPS_PATH = "/health"
    # Unknown: the peak is the model's, which each call names (Whisper Q8_0 1.1-1.3 GiB, Mel-Band
    # RoFormer 1.75 GiB in the trial); a caller passes its own `vram_mib` to `in_use`.
    VRAM_ESTIMATE_MIB = None

    def __init__(self, *a: Any, **kw: Any):
        super().__init__(*a, **kw)
        # Model ids the server holds now, by package file name (no paths), and what the running child registered.
        self._loaded: Dict[str, str] = {}
        # `/v1/tasks/run` requests that have gone out and are not answered (`run_task`): a cancel in that window
        # leaves a run on the server (`request_in_flight`).
        self._runs_in_flight = 0
        self._registered: Dict[str, ModelRegistration] = {}
        # What the start under way was asked to register (`start`).
        self._wanted: Dict[str, ModelRegistration] = {}
        self._starting_lock: Optional[asyncio.Lock] = None
        self._override_logged: Optional[Path] = None
        self._management_logged = False
        self._binary_problem_logged: Optional[tuple] = None
        # The input WAVs a `run_task` of this backend holds now: a sweep leaves them alone.
        self._inputs_in_use: set = set()
        # The API key of the running child (`build_command` makes a fresh one at every start; `server_config` writes it
        # as `api_key`, never on the command line, which is logged and registered), and whether that child enforces it
        # (`_probe_api_key`: True 401, False it answered without a key, None not asked or no answer). Neither is ever
        # logged, put in an error, an identity or a record.
        self._api_key: Optional[str] = None
        self._api_key_enforced: Optional[bool] = None
        self._unenforced_logged: Optional[tuple] = None
        # Whether the binary lists `--read-folder` in its help, by `_binary_key` (`supports_read_folders`), the runner
        # that asks it (a test passes its own), the binary a missing-flag note was logged for, and whether the running
        # child actually enforced `read_folders` when probed after start (`_probe_read_folders`: True/False/None).
        self._read_folders_probe: Optional[Tuple[tuple, bool]] = None
        self._help_runner: Callable[..., Any] = default_runner
        self._read_folders_logged: Optional[tuple] = None
        self._read_folders_enforced: Optional[bool] = None
        self._read_folders_unenforced_logged: Optional[tuple] = None
        self._adapter_split_lock = threading.Lock()
        self.skipped_yue2_adapters: Dict[str, str] = {}

    # -- what a supervisor supplies --------------------------------------------------

    @property
    def server_config_path(self) -> Path:
        return music_dir_of(self.dpc_home) / SERVER_CONFIG_NAME

    def server_config(self, port: int, models: Sequence[ModelRegistration] = (),
                      api_key: Optional[str] = None, read_folders: Optional[Sequence[Path]] = None) -> Dict[str, Any]:
        """The config the server starts from: `models` registered lazily, one resident model, no idle unload of
        its own, no UI and no model management, so no `/v1/ui/...` route and no `/v1/models/load` answers
        (app/server/README.md "Loading and memory", "Choose a server mode"), and `api_key` when there is one: every
        route but `GET /health` then needs `Authorization: Bearer <api_key>` (README "API key"). The key goes in the
        config file only (the command line is logged and in the process registry). `read_folders`, when given, is the
        config's `read_folders`: the only folders a request may name a file in (api.md; each must exist when the server
        starts). A build that does not know the key ignores it, so `build_command` passes it only for a build that lists
        `--read-folder`."""
        config = {"host": LOOPBACK, "port": port, "lazy_load": True, "max_loaded_models": MAX_LOADED_MODELS,
                  "idle_unload_ms": 0, "ui": False, "ui_management": False, "log_request_body": False,
                  "models": [m.as_config() for m in models]}
        if api_key:
            config["api_key"] = api_key
        if read_folders:
            config["read_folders"] = [str(f) for f in read_folders]
        return config

    @staticmethod
    def _restrict_to_owner(path: Path) -> None:
        """The config holds the API key: owner-only where the OS has modes (the temp file it was written through is
        0600 already; this says so). Windows has no such mode, and its folder under the user's home is the user's."""
        if os.name == "nt":
            return
        try:
            os.chmod(path, 0o600)
        except OSError:
            logger.warning("audio.cpp: could not restrict %s to its owner", path.name, exc_info=True)

    def _remove_server_config(self) -> None:
        """The key goes with the child that was given it: the file that holds it is removed once the server has ended
        (the next start writes a new one with a new key)."""
        try:
            self.server_config_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("audio.cpp: could not remove %s after the server ended", self.server_config_path.name,
                           exc_info=True)

    def _sweep_config_temps(self) -> None:
        """Remove the temp files a write of the config left (`atomic_write_text` names them `.<name>-*.tmp` beside it):
        a hard kill between their creation and the replace leaves one holding an old key. Only this engine writes its
        config, and only in its start, under the start lock, so none of them is a write under way. Never raises."""
        path = self.server_config_path
        try:
            found = list(path.parent.glob(f".{glob.escape(path.name)}-*.tmp"))
        except OSError:
            return
        for stale in found:
            try:
                stale.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("audio.cpp: could not remove a leftover %s", stale.name, exc_info=True)

    # -- the files a request may read (api.md "read folders") -------------------------------

    def read_folders(self) -> List[Path]:
        """The folders the server may be asked to read from: this engine's input folder, which holds every file DPC
        sends (`run_task` converts a source into a WAV there, and `work_dir` gives the callers that cut a file of their
        own a folder inside it), and nothing else. Never the DPC home (it holds `node.key`), a person's music folder or a
        conversation folder: a source is decoded into the input folder before the call, whatever folder it came from.
        Absolute; need not exist yet (`_read_folders_for_config` makes it)."""
        return [self.inputs_dir]

    def supports_read_folders(self) -> bool:
        """Whether this binary can limit a request's files: its `--help` lists `--read-folder` (a build without it
        ignores the config's `read_folders` and lets a request read any file). Asked once per binary (`_binary_key`: path,
        size, mtime) and kept; a binary that cannot be asked (it does not run, it is not an audio.cpp, no answer in
        `HELP_TIMEOUT_S`) counts as one without. Blocking (a start of the binary, about 30 ms): `_start_locked` asks it in a
        thread before the config is written."""
        key = self._binary_key()
        if self._read_folders_probe is not None and self._read_folders_probe[0] == key:
            return self._read_folders_probe[1]
        why = ""
        try:
            done = self._help_runner([str(self.config.binary), "--help"], timeout=HELP_TIMEOUT_S)
            said = [o.decode("utf-8", errors="replace") if isinstance(o, bytes) else str(o or "")
                    for o in (done.stdout, done.stderr)]
            listed = any(READ_FOLDER_FLAG in text for text in said)
            if done.returncode != 0:
                listed, why = False, f"exit code {done.returncode}"
        except subprocess.TimeoutExpired:
            listed, why = False, f"no answer in {HELP_TIMEOUT_S:g} s"
        except OSError as exc:
            listed, why = False, exc.__class__.__name__
        self._read_folders_probe = (key, listed)
        if not listed and self._read_folders_logged != key:
            self._read_folders_logged = key
            logger.warning("%s: this audio.cpp build does not list %s%s, so its server may read any file a request "
                           "names; DPC sends only files in its own input folder (%s)", self.DISPLAY, READ_FOLDER_FLAG,
                           f" ({why})" if why else "", self.inputs_dir.name)
        return listed

    def _read_folders_for_config(self) -> Optional[List[Path]]:
        """What the config's `read_folders` carries: `read_folders()`, made first (the server fails to start on a folder
        that is not there), for a build that supports them; None for one that does not. Blocking."""
        if not self.supports_read_folders():
            return None
        folders = self.read_folders()
        for folder in folders:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise MusicEngineError("start_failed", f"the folder {self.DISPLAY}'s server may read from could not be "
                                                       f"made ({exc.__class__.__name__})") from None
        return folders

    @property
    def read_folders_enforced(self) -> Optional[bool]:
        """Whether the running server enforces `read_folders` (True: rejected an outside probe path with the expected
        400; False: build lacks `--read-folder` or did not reject it; None: not yet probed or no answer)."""
        return self._read_folders_enforced

    def build_command(self, port: int) -> List[str]:
        self._log_override_once()
        models = self._models_for_start()
        self._sweep_config_temps()
        # A fresh key for every start: a restart never reuses the last child's.
        self._api_key = secrets.token_urlsafe(32)
        self._api_key_enforced = None
        self._read_folders_enforced = None
        folders = self._read_folders_for_config()
        atomic_write_text(self.server_config_path,
                          json.dumps(self.server_config(port, models, self._api_key, folders), indent=1))
        self._restrict_to_owner(self.server_config_path)
        self._registered = {m.id: m for m in models}
        backend = ["--backend", self.config.backend] if getattr(self.config, "backend", None) else []
        return [str(self.config.binary), "--config", str(self.server_config_path), "--host", LOOPBACK,
                "--port", str(port), "--max-loaded-models", str(MAX_LOADED_MODELS), "--idle-unload-ms", "0",
                *backend, "--log"]

    def _models_for_start(self) -> List[ModelRegistration]:
        """What a start registers: what it was asked for, then every package present at its chosen precision
        whose id is not asked for already. Blocking (a few `stat`s)."""
        out = dict(self._wanted)
        present = [(self.mel_band_roformer_registration(), self.mel_band_roformer_precision()),
                   (self.ace_music_registration(), self.ace_music_precision()),
                   (self.ace_step_registration(), self.ace_step_precision()),
                   (self.sheetsage2_registration(), SHEETSAGE2_PRECISIONS[SHEETSAGE2_PRECISION]),
                   (self.qwen3_asr_registration(), self.qwen3_asr_precision()),
                   (self.gigaam_asr_registration(), self.gigaam_asr_precision()),
                   (self.gigaam_vad_registration(), GIGAAM_VAD_PRECISIONS[GIGAAM_VAD_PRECISION]),
                   (self.rosvot_registration(), ROSVOT_PRECISIONS[ROSVOT_PRECISION]),
                   (self.music_flamingo_registration(), MUSIC_FLAMINGO_PRECISIONS[MUSIC_FLAMINGO_PRECISION])]
        for backbone in YUE2_PRECISIONS:
            chosen = self.yue2_precision(backbone)
            if chosen is not None:
                present.append((self.yue2_registration(backbone, chosen), chosen))
        for reg, precision in present:
            if reg.id not in out and self.package_present(precision):
                out[reg.id] = reg
        return list(out.values())

    def _serves(self, models: Sequence[ModelRegistration]) -> bool:
        return all(self._registered.get(m.id) == m for m in models)

    def _running_as_wanted(self) -> bool:
        return super()._running_as_wanted() and self._serves(list(self._wanted.values()))

    def _start_lock(self) -> asyncio.Lock:
        if self._starting_lock is None:
            self._starting_lock = asyncio.Lock()
        return self._starting_lock

    async def start(self, models: Sequence[ModelRegistration] = ()) -> None:
        """Start the server with `models` registered (and every package present), and wait until it answers.
        A running server that lacks one of `models` (another path, family, task or mode under the id) is
        stopped first (`swap`) and started again; the card stays with the engine across the two children.
        A running server that has them is left as it is.
        The caller checks that no other job uses it (the runner holds it for its own job)."""
        wanted: Dict[str, ModelRegistration] = {}
        for m in models:
            if not isinstance(m, ModelRegistration):
                raise MusicEngineError("invalid_params", f"a model to register must be a ModelRegistration, "
                                                         f"not {type(m).__name__}")
            for name in ("id", "family", "task", "mode"):
                value = getattr(m, name)
                if not isinstance(value, str) or not value.strip():
                    raise MusicEngineError("invalid_params", f"a model's {name} must be a non-empty string")
            # A package is one file, or a folder whose files the session options name (the YuE2 3B package).
            if not (Path(m.path).is_file() or (m.session_options and Path(m.path).is_dir())):
                raise MusicEngineError("not_installed", f"the model package {Path(m.path).name} does not exist")
            wanted[m.id] = ModelRegistration(m.id, Path(m.path), m.family, m.task, m.mode,
                                             tuple(m.session_options))
        if not self.alive():
            self.reload_config()
        # The card before any lock (ADR-052 section 3.2): asked for at once, never waited for.
        await self._card_for_a_start()
        async with self._start_lock():
            # The look at a running server is taken under `_the_lock`, as the base start's is: a stop holds it while it
            # unloads and signals, and a server in that stop is neither one to post to nor one to start on top of.
            async with self._the_lock():
                if self.alive() and self._state == "running" and self._serves(list(wanted.values())):
                    self._consume_previous_unloaded()
                    return
            swapped_previous = False
            try:
                self._wanted = wanted
                if self.alive():
                    lacking = [f"{m.id} ({m.path.name})" for m in wanted.values() if self._registered.get(m.id) != m]
                    logger.info("audio.cpp: restarting to register %s", ", ".join(lacking))
                    # One start, two children: the card stays with the engine, busy (`starting`).
                    self.card_lease.mark_starting()
                    await self.stop("swap", keep_the_card=True)
                    swapped_previous = True
                await self._start_child(previous_unloaded=swapped_previous)
            except BaseException:
                if not self.alive():
                    self._let_go_of_the_card("failed_start")
                raise

    async def _start_locked(self, *, previous_unloaded: bool = False) -> None:
        self.reload_config()
        if self.installed_problem() is None and not await asyncio.to_thread(self._models_for_start):
            raise MusicEngineError("not_installed", NOTHING_TO_REGISTER)
        # No run of this backend is in flight (it would hold its input): what is there was left by a crash.
        await asyncio.to_thread(self.sweep_inputs, "at the start")
        # The binary is asked about `--read-folder` here, off the loop; `build_command` reads the answer kept.
        await asyncio.to_thread(self.supports_read_folders)
        await super()._start_locked(previous_unloaded=previous_unloaded)

    # -- the API key (app/server/README.md "API key", request_guard.h) -------------------

    async def _after_healthy(self) -> None:
        """The base start's hook, run before the state says `running`: a listener of that change reads
        `api_key_enforced` and `read_folders_enforced` already answered, never the `None` of a probe not yet made."""
        await self._probe_api_key()
        await self._probe_read_folders()
        if self.config.default_binary is None:
            # What makes this pin the retained one when a later build moves the tag (`retained_pin`).
            try:
                await asyncio.to_thread(note_start_passed, self.config.binary.parent)
            except OSError as exc:
                logger.warning("%s: could not record the passed start (%s)", self.DISPLAY, type(exc).__name__)

    def _client(self, timeout: float):
        """The shared HTTP client of every call: the key on each request as `Authorization: Bearer <key>` (`/health` needs
        none, and the readiness probes of the start send none)."""
        import httpx
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        return httpx.AsyncClient(timeout=timeout, trust_env=False, headers=headers)

    async def _probe_api_key(self) -> None:
        """Once the server is up: `GET /v1/models` with no key must answer 401. Any other answer (a 200 is a build that
        ignores the field, it predates the key) is one WARNING per binary, the start carries on and every call still
        sends the key. Nothing the probe could say fails the start, and `_api_key_enforced` is True, False (an answer
        that was not 401) or None (no answer at all)."""
        if not self._api_key:
            return
        import httpx
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                status = (await client.get(f"{self.base_url}/v1/models")).status_code
                if status >= 500:
                    # A server error says nothing about the key: asked once more before it is called a build that
                    # ignores the key.
                    await asyncio.sleep(KEY_PROBE_RETRY_S)
                    status = (await client.get(f"{self.base_url}/v1/models")).status_code
        except Exception as exc:
            self._api_key_enforced = None
            logger.info("%s: asking whether the server enforces its API key failed: %s", self.DISPLAY,
                        type(exc).__name__)
            return
        # Any answer but 401 is a server that did not turn the keyless request away: not enforced, said so, and not
        # `None` (which is only "no answer", above).
        self._api_key_enforced = status == 401
        if not self._api_key_enforced:
            stamp = self._binary_key()
            if self._unenforced_logged != stamp:
                self._unenforced_logged = stamp
                what = ("answered without one" if status == 200
                        else f"answered {status}, not 401, without one")
                logger.warning("%s: this audio.cpp build does not enforce the API key (GET /v1/models %s); its routes "
                               "answer any local request, as before the key existed", self.DISPLAY, what)

    async def _probe_read_folders(self) -> None:
        """Once the server is up: for a build whose `--help` lists `--read-folder`, send one `POST /v1/tasks/run`
        naming a nonexistent file beside `inputs_dir` (never inside it) and expect 400 with
        `READ_FOLDERS_REFUSAL_TEXT`. Never probes a build without `--read-folder` so an older binary never loads a
        model. Any other answer is one WARNING per binary, never fails the start, and never echoes the path or key."""
        if not self.supports_read_folders():
            self._read_folders_enforced = False
            return
        model_id = next(iter(self._registered), None)
        if model_id is None:
            self._read_folders_enforced = None
            return
        probe_path = self.inputs_dir.parent / "_dpc_read_folders_probe_missing.wav"
        try:
            async with self._client(timeout=5.0) as client:
                resp = await client.post(
                    f"{self.base_url}/v1/tasks/run",
                    json={"model": model_id, "request": {"audio": str(probe_path)}},
                )
        except Exception as exc:
            self._read_folders_enforced = None
            logger.info("%s: asking whether the server enforces read_folders failed: %s", self.DISPLAY,
                        type(exc).__name__)
            return
        enforced = resp.status_code == 400 and READ_FOLDERS_REFUSAL_TEXT in resp.text
        self._read_folders_enforced = enforced
        if not enforced:
            stamp = self._binary_key()
            if self._read_folders_unenforced_logged != stamp:
                self._read_folders_unenforced_logged = stamp
                logger.warning("%s: this audio.cpp build did not reject a request naming a file outside its "
                               "read_folders (HTTP %s); DPC still sends only files in its own input folder (%s)",
                               self.DISPLAY, resp.status_code, self.inputs_dir.name)

    def _binary_key(self) -> tuple:
        binary = self.config.binary
        try:
            st = binary.stat()
            return (str(binary), st.st_size, st.st_mtime_ns)
        except OSError:
            return (str(binary), None, None)

    def _log_override_once(self) -> None:
        default = self.config.default_binary
        if default is None or self._override_logged == self.config.binary:
            return
        self._override_logged = self.config.binary
        logger.info("audio.cpp: [music] audiocpp_binary overrides the default %s with %s",
                    default, self.config.binary)

    def installed_problem(self) -> Optional[str]:
        # No path in the reason: it reaches the capability report peers receive. The log names it for the owner.
        binary = self.config.binary
        override = self.config.default_binary is not None
        if not server_present(self.config):
            self._log_binary_problem_once(binary, "is missing")
            if override:
                return (f"audio.cpp is not installed: [music] audiocpp_binary names a file that is not there "
                        f"({binary.name}); correct it, or clear it to use the audio.cpp server DPC downloads")
            problem = audiocpp_fetcher.platform_problem()
            if problem:
                return f"audio.cpp is not installed: {problem}"
            return ("audio.cpp is not installed: the person downloads the audio.cpp server (about "
                    f"{audiocpp_fetcher.size_bytes() / 1e9:.2f} GB) with its Download button in the Music Player's "
                    "engine settings, beside the audio.cpp fields")
        if os.name != "nt" and not os.access(binary, os.X_OK):
            self._log_binary_problem_once(binary, "is not executable")
            where = "at [music] audiocpp_binary" if override else "that DPC installed"
            return f"the audio.cpp server binary {binary.name} {where} is not executable"
        return None

    def _log_binary_problem_once(self, binary: Path, what: str) -> None:
        if self._binary_problem_logged != (binary, what):
            self._binary_problem_logged = (binary, what)
            logger.info("audio.cpp: the server binary %s %s", binary, what)

    def model_files_present(self) -> bool:
        """The engine's own line asks for no file: each package has its line (`package_install_info`), and a
        start with no package present is refused (`NOTHING_TO_REGISTER`)."""
        return True

    def install_info(self) -> Dict[str, Any]:
        if not self.alive():
            self.reload_config()
        binary = self.config.binary
        present = server_present(self.config) and (os.name == "nt" or os.access(binary, os.X_OK))
        # The server's own download, while it is what is missing: not for an override that names no file (the pin
        # would not be the one started), nor on a machine DPC has no build for.
        offered = (not present and self.config.default_binary is None
                   and audiocpp_fetcher.platform_problem() is None)
        return {"binary_present": present, "model_files_present": True,
                "download_name": audiocpp_fetcher.DOWNLOAD_NAME if offered else None,
                "size_bytes": audiocpp_fetcher.size_bytes() if offered else None}

    def _check_props(self, props: Any) -> None:
        """`/health` (`PROPS_PATH`): `status` ok. The version shown is `version (git)`. DPC writes
        `ui_management` false; a server that says true anyway is logged once, not refused."""
        super()._check_props(props)
        if props.get("status") != "ok":
            raise MusicEngineError("start_failed", f"/health answered status {props.get('status')!r}")
        if props.get("ui_management") is True and not self._management_logged:
            self._management_logged = True
            logger.warning("audio.cpp: /health says ui_management is on although DPC's config turns it off; its "
                           "/v1/ui model routes are open while the server runs")
        version, git = props.get("version"), props.get("git")
        if isinstance(version, str) and isinstance(git, str) and git:
            props["version"] = f"{version} ({git})"

    def status_models(self) -> Dict[str, str]:
        return dict(self._loaded)

    def server_args(self) -> Dict[str, Any]:
        return {"max_loaded_models": MAX_LOADED_MODELS, "lazy_load": True, "idle_unload_ms": 0}

    def details(self) -> Dict[str, Any]:
        """`get_music_engine_status`'s answer, with `server_args.api_key_enforced` (True: the server answered 401 to a
        request with no key; False: a build that ignores the key; None: no server up or no answer): the status of the
        key, never the key; `server_args.read_folders_enforced` likewise: True when the running server rejected an
        outside probe path with the expected 400, False when the build lacks `--read-folder` or did not reject it,
        None before a probe or when no answer came back. Not in `server_args()` itself, which the records take."""
        out = super().details()
        out["server_args"] = {**(out.get("server_args") or {}), "api_key_enforced": self._api_key_enforced,
                              "read_folders_enforced": self._read_folders_enforced}
        return out

    def identity(self, *, model_sha256: bool = True,
                 packages: Optional[Mapping[str, Path]] = None,
                 adapters: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
        """The engine's identity for a record: binary and ggml libraries by name, size and sha256, the
        build's git commit and backend as `/health` named them, each package in `packages` (role to
        path) by name, size and sha256 through the hash cache, and any YuE2 LoRA `adapters` used by
        name, source and half file name/size/sha256/scale; no paths. Blocking."""
        props = self._props if isinstance(self._props, dict) else {}
        git, backend = props.get("git"), props.get("backend")
        args = {**self.server_args(), **({"device": backend} if isinstance(backend, str) and backend else {})}
        models = {role: self._file_identity(Path(path), with_sha=model_sha256)
                  for role, path in (packages or {}).items()}
        out: Dict[str, Any] = {"engine": ENGINE_ID, "version": self.version,
                               "commit": git if isinstance(git, str) and git else None,
                               "binaries": self._binaries_identity(), "server_args": args, "models": models,
                               **self.build_identity()}
        if adapters:
            out["adapters"] = self.yue2_adapter_identities(adapters)
        return out

    # -- vocal separation (Mel-Band RoFormer) ----------------------------------------------

    def package_path(self, package: Path) -> Path:
        """A model package's file under `[music] audiocpp_models_dir`; for the YuE2 audio tokenizer's two files, when that
        folder has none in place, yue2.cpp's copy that is the pinned file (`music_model_fetcher.yue2_cpp_copy`:
        `serveurperso/`, then `converted/`, then the folder itself, of `[music] yue2_models_dir`), used in place and never
        copied. The folder's own file wins when it has the pinned size, the fetcher's own test (`has_pinned_size`), so a
        same-size differing one is named by `package_pin_problem` as before, and a cut one does not hide a good copy that
        the fetcher counts as present. Both folders are read from the settings of now (`_settings_now`, as `packages`
        reads them) and made absolute: audio.cpp resolves a relative path against its own model root, not DPC's working
        folder. Blocking the first time a copy is seen (it is hashed once per size and mtime)."""
        from ..managers import music_model_fetcher as mmf
        now = self._settings_now()
        own = mmf.absolute_folder(now.models_dir) / package
        if package in _YUE2_AUDIO_TOKENIZER_FILES:
            models = mmf.for_package(YUE2_AUDIO_TOKENIZER_FAMILY)
            pinned = (models.PRECISIONS[YUE2_AUDIO_TOKENIZER_PRECISION] if package == YUE2_AUDIO_TOKENIZER_HEAD
                      else models.COMPANIONS[package.as_posix()])
            if not mmf.has_pinned_size(own, pinned):
                copy = mmf.yue2_cpp_copy(pinned, now.yue2_models_dir)
                if copy is not None:
                    return copy
        return own

    def package_present(self, precision: PackagePrecision) -> bool:
        """Whether every file of a package is under the models folder: its GGUF and its companions. A file of
        another size than the pin is still here: routing goes on and `package_pin_problem` names it for the job;
        what is offered for download is `package_complete`."""
        return all(self.package_path(f).is_file() for f in precision.files)

    def package_complete(self, precision: PackagePrecision) -> bool:
        """`package_present` and every file the size DPC pins for it: the test the download uses to list what is
        missing (`music_model_fetcher`), so the packages table and `missing_files` never disagree."""
        return all(self._file_in_place(self.package_path(f)) for f in precision.files)

    @staticmethod
    def _file_in_place(path: Path) -> bool:
        """A package file is in place when it is a file and, where DPC pins its size, has that size: the same
        test the download uses (`music_model_fetcher`), so a truncated file is neither present nor skipped."""
        from ..managers import music_model_fetcher as mmf
        try:
            if not path.is_file():
                return False
            posix = path.as_posix()
            pinned = next((f.size for models in mmf.AUDIOCPP_PACKAGE_SETS.values()
                           for f in (*models.PRECISIONS.values(), *models.COMPANIONS.values())
                           if posix == f.target or posix.endswith("/" + f.target)), None)
            return pinned is None or path.stat().st_size == pinned
        except OSError:
            return False

    def _settings_now(self) -> AudioCppConfig:
        """The `[music]` settings as they are now. A running server keeps its own config (`reload_config`), but a
        job's package is chosen per job, so its precision is read at every job, running server or not; a start
        asking for a precision the server lacks restarts it (`start`)."""
        if self._config_source is not None and self.alive():
            try:
                return self._config_source()
            except Exception:
                logger.exception("audio.cpp: reading the [music] settings failed; keeping the last ones")
        return self.config

    def mel_band_roformer_precision(self) -> PackagePrecision:
        """The Mel-Band RoFormer precision `[music] audiocpp_mel_band_roformer_precision` chooses."""
        return MEL_BAND_ROFORMER_PRECISIONS[self._settings_now().mel_band_roformer_precision]

    def ace_music_precision(self) -> PackagePrecision:
        """The ACE Music precision `[music] audiocpp_ace_music_precision` chooses."""
        return ACE_MUSIC_PRECISIONS[self._settings_now().ace_music_precision]

    def ace_step_precision(self) -> PackagePrecision:
        """The ACE-Step 1.5 Turbo precision `[music] audiocpp_ace_step_precision` chooses."""
        return ACE_STEP_PRECISIONS[self._settings_now().ace_step_precision]

    def qwen3_asr_precision(self) -> PackagePrecision:
        """The Qwen3-ASR 1.7B precision `[music] audiocpp_qwen3_asr_precision` chooses."""
        return QWEN3_ASR_PRECISIONS[self._settings_now().qwen3_asr_precision]

    def gigaam_asr_precision(self) -> PackagePrecision:
        """The GigaAM v4 precision `[music] audiocpp_gigaam_asr_precision` chooses."""
        return GIGAAM_ASR_PRECISIONS[self._settings_now().gigaam_asr_precision]

    def yue2_precision(self, backbone: str) -> Optional[PackagePrecision]:
        """The precision `[music] audiocpp_yue2_precision` chooses for a YuE2 `backbone`, or None when that backbone's
        package is not offered at it (`yue2_problem` says so; DPC never picks another precision for the person)."""
        return YUE2_PRECISIONS[backbone].get(self._settings_now().yue2_precision)

    def yue2_registration(self, backbone: str, precision: Optional[PackagePrecision] = None, *,
                          audio_tokenizer: bool = False,
                          ar_lora: Optional[Tuple[Path, float]] = None,
                          nar_lora: Optional[Tuple[Path, float]] = None) -> ModelRegistration:
        """A YuE2 backbone's registration at `precision` (default: the chosen one, which must be offered). With
        `audio_tokenizer` the session also names the tokenizer head and its MERT file by absolute path
        (`yue2.audio_tokenizer_gguf`, `yue2.mert_gguf`), which a same-style song needs (`semantic_prefix_audio`); the
        session checks that they exist when it opens, so a registration without them is the one every other job gets
        and a server holding the one is restarted for the other (`start`). With `ar_lora` / `nar_lora` (`(path, scale)`),
        the session merges those adapters at load time (`yue2.ar_lora` / `yue2.nar_lora`)."""
        chosen = precision or self.yue2_precision(backbone)
        if chosen is None:
            raise MusicEngineError("not_installed", self.yue2_problem(backbone) or f"no {backbone} package")
        extras: List[Tuple[str, str]] = []
        if audio_tokenizer:
            head = YUE2_AUDIO_TOKENIZER_PRECISIONS[YUE2_AUDIO_TOKENIZER_PRECISION]
            extras.append((YUE2_AUDIO_TOKENIZER_OPTION, str(self.package_path(head.package))))
            extras.append((YUE2_MERT_OPTION, str(self.package_path(YUE2_MERT))))
        if ar_lora is not None:
            extras.append((YUE2_AR_LORA_OPTION, str(Path(ar_lora[0]).resolve())))
            extras.append((YUE2_AR_LORA_SCALE_OPTION, f"{float(ar_lora[1]):g}"))
        if nar_lora is not None:
            extras.append((YUE2_NAR_LORA_OPTION, str(Path(nar_lora[0]).resolve())))
            extras.append((YUE2_NAR_LORA_SCALE_OPTION, f"{float(nar_lora[1]):g}"))
        extra_opts = tuple(extras)
        if chosen.companions:
            # The session loads the main GGUF and the VAE named relative to the package folder.
            return ModelRegistration(yue2_model_id(backbone), self.package_path(chosen.package.parent), YUE2_FAMILY,
                                     YUE2_TASK, session_options=(("yue2.model_gguf", chosen.package.name),
                                                                 ("yue2.vae_gguf", YUE2_STOCK_VAE.name)) + extra_opts)
        return ModelRegistration(yue2_model_id(backbone), self.package_path(chosen.package), YUE2_FAMILY, YUE2_TASK,
                                 session_options=extra_opts)

    # -- YuE2 LoRA adapters (1 AR + 1 NAR per session) ------------------------------------

    def yue2_adapter_dirs(self) -> List[Path]:
        """The folders YuE2 adapters are read from, in order: `yue2_adapters_dir`, then
        `<yue2_models_dir>/loras` (once, when they are the same folder)."""
        from . import yue2_adapters as _yue2
        now = self._settings_now()
        y_models = now.yue2_models_dir
        primary = now.yue2_adapters_dir
        if primary is None and y_models is not None:
            primary = y_models / _yue2.DEFAULT_ADAPTERS_SUBDIR
        out: List[Path] = []
        seen = set()
        for folder in (primary, (y_models / _yue2.LORAS_SUBDIR) if y_models is not None else None):
            if folder is None:
                continue
            key = os.path.normcase(os.path.abspath(folder))
            if key not in seen:
                seen.add(key)
                out.append(Path(folder))
        return out

    def yue2_adapters(self) -> List[Dict[str, Any]]:
        """Every YuE2 adapter in the source folders, offered or not (`problem`)."""
        from . import yue2_adapters as _yue2
        inst = self._settings_now().yue2_instrumental_adapter
        out: List[Dict[str, Any]] = []
        first: Dict[str, str] = {}
        for folder in self.yue2_adapter_dirs():
            for a in _yue2.scan_adapters(folder):
                if a["name"] in first:
                    a = dict(a, layout=None, halves=[],
                             problem=f"the name is already taken by an adapter in {first[a['name']]}")
                else:
                    first[a["name"]] = folder.name
                if inst and a["name"] == inst:
                    a["kind"] = _yue2.PURPOSE_INSTRUMENTAL
                out.append(a)
        return out

    def yue2_offered_adapters(self) -> List[Dict[str, Any]]:
        return [a for a in self.yue2_adapters() if not a["problem"]]

    def yue2_purpose_adapters(self, all_adapters: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
        """The adapter of each purpose (`instrumental`), matching `Yue2Server.purpose_adapters`."""
        from . import yue2_adapters as _yue2
        name = self._settings_now().yue2_instrumental_adapter
        found = {a["name"]: a for a in (self.yue2_adapters() if all_adapters is None else all_adapters)}
        a = found.get(name) if name else None
        if not name:
            reason = "turned off: [music] yue2_instrumental_adapter is none"
        elif a is None:
            reason = f"{name} is not in the adapters folders ({', '.join(d.name for d in self.yue2_adapter_dirs())})"
        else:
            reason = a["problem"]
        offered = a is not None and not a["problem"]
        state = "offered" if offered else "off" if not name else "missing" if a is None else "unusable"
        return {_yue2.PURPOSE_INSTRUMENTAL: {
            "adapter": name, "offered": offered, "state": state,
            "halves": list(a["halves"]) if offered else [],
            "scale": _yue2.INSTRUMENTAL_ADAPTER_SCALE, "reason": None if offered else reason,
        }}

    def yue2_instrumental_lyrics_for(self, adapters: Sequence[Mapping[str, Any]]) -> Optional[str]:
        """`[instrumental]` when the instrumental adapter is among `adapters`, else None."""
        from . import yue2_adapters as _yue2
        name = self._settings_now().yue2_instrumental_adapter
        if name and any(str(a.get("name")) == name for a in adapters):
            return _yue2.INSTRUMENTAL_LYRICS
        return None

    def yue2_form_info(self) -> Dict[str, Any]:
        """YuE2's adapter fields for the Create form. No local paths:
        this dict feeds `capabilities.report()`."""
        from . import yue2_adapters as _yue2
        all_adapters = self.yue2_adapters()
        return {
            "adapters": [{"name": a["name"], "file": a["path"].name, "kind": a["kind"], "layout": a["layout"],
                          "halves": a["halves"]}
                         for a in all_adapters if not a["problem"]],
            "adapters_skipped": [{"name": a["name"], "reason": a["problem"]} for a in all_adapters if a["problem"]],
            "adapter_note": _yue2.ADAPTER_NOTE,
            "purpose_adapters": self.yue2_purpose_adapters(all_adapters),
        }

    @property
    def yue2_split_dir(self) -> Path:
        """audio.cpp's own derived adapter cache (NAR keys remapped to `model.layers.<L>.nar_<proj>`)."""
        from . import yue2_adapters as _yue2
        y_models = self._settings_now().yue2_models_dir or (self.dpc_home / "models" / "music" / "yue2")
        return y_models / _yue2.LORAS_SUBDIR / _yue2.AUDIOCPP_SPLIT_DIRNAME

    def _yue2_manifest_path(self) -> Path:
        from . import yue2_adapters as _yue2
        return self.yue2_split_dir / _yue2.SPLIT_MANIFEST

    def read_yue2_adapter_manifest(self) -> Dict[str, Any]:
        from . import yue2_adapters as _yue2
        try:
            doc = json.loads(self._yue2_manifest_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = doc.get("adapters") if isinstance(doc, dict) and doc.get("schema") == _yue2.AUDIOCPP_SPLIT_SCHEMA else None
        return entries if isinstance(entries, dict) else {}

    def _yue2_split_file_intact(self, half: Any) -> bool:
        name = half.get("file") if isinstance(half, Mapping) else None
        if not isinstance(name, str) or not name or Path(name).name != name:
            return False
        path = self.yue2_split_dir / name
        if not path.is_file():
            return False
        ident = self._file_identity(path, with_sha=True)
        return ident["bytes"] == half.get("bytes") and ident["sha256"] == half.get("sha256")

    def _remember_yue2_split_hashes(self, halves: Mapping[str, Mapping[str, Any]]) -> None:
        for h in halves.values():
            try:
                path = self.yue2_split_dir / h["file"]
                st = path.stat()
                if st.st_size == h.get("bytes") and h.get("sha256"):
                    self._hashes.store(path, st.st_size, st.st_mtime_ns, h["sha256"])
            except (OSError, KeyError, TypeError):
                logger.debug("audio.cpp: could not cache the hash of a split adapter file", exc_info=True)

    def yue2_adapters_need_refresh(self, adapters: Sequence[Mapping[str, Any]]) -> bool:
        """Whether any adapter in `adapters` is missing or stale in `.split-audiocpp/` (blocking)."""
        if not adapters:
            return False
        offered = {a["name"]: a for a in self.yue2_offered_adapters()}
        old = self.read_yue2_adapter_manifest()
        for a in adapters:
            name = str(a.get("name"))
            src = offered.get(name)
            if src is None:
                continue
            ident = self._file_identity(src["path"], with_sha=True)
            entry = old.get(name)
            fresh = (isinstance(entry, dict) and entry.get("source_sha256") == ident["sha256"]
                     and entry.get("layout", "split") == src["layout"]
                     and entry.get("source_bytes") == ident["bytes"]
                     and all(self._yue2_split_file_intact(h) for h in (entry.get("halves") or {}).values())
                     and sorted((entry.get("halves") or {})) == sorted(src["halves"]))
            if not fresh:
                return True
        return False

    def prepare_yue2_adapters(self) -> Dict[str, Any]:
        """Bring `.split-audiocpp/` up to date with the YuE2 adapter folders, remapping NAR keys
        for audio.cpp (`yue2.remap_audiocpp_nar_key`). Blocking."""
        from . import yue2_adapters as _yue2
        with self._adapter_split_lock:
            offered = self.yue2_offered_adapters()
            old = self.read_yue2_adapter_manifest()
            entries: Dict[str, Any] = {}
            self.skipped_yue2_adapters = {}
            split_dir = self.yue2_split_dir
            for a in offered:
                try:
                    source = a["path"]
                    ident = self._file_identity(source, with_sha=True)
                    entry = old.get(a["name"])
                    fresh = (isinstance(entry, dict) and entry.get("source_sha256") == ident["sha256"]
                             and entry.get("layout", "split") == a["layout"]
                             and entry.get("source_bytes") == ident["bytes"]
                             and all(self._yue2_split_file_intact(h) for h in (entry.get("halves") or {}).values())
                             and sorted((entry.get("halves") or {})) == sorted(a["halves"]))
                    if not fresh:
                        try:
                            if a["layout"] == "whole":
                                logger.info("audio.cpp: copying YuE2 adapter %s whole (%s half)", a["name"], a["halves"][0])
                                halves = _yue2.copy_adapter(source, a["name"], a["halves"][0], split_dir, remap_nar=True)
                            else:
                                logger.info("audio.cpp: splitting YuE2 adapter %s for audio.cpp (%s)",
                                            a["name"], ", ".join(a["halves"]))
                                halves = _yue2.split_adapter(source, a["name"], split_dir, remap_nar=True)
                        except (OSError, ValueError) as exc:
                            logger.warning("audio.cpp: YuE2 adapter %s could not be prepared: %s", a["name"], exc)
                            self.skipped_yue2_adapters[a["name"]] = f"{type(exc).__name__}: {exc}"
                            continue
                        self._remember_yue2_split_hashes(halves)
                        entry = {"source_file": source.name, "source_bytes": ident["bytes"],
                                 "source_sha256": ident["sha256"], "layout": a["layout"], "halves": halves}
                    entries[a["name"]] = entry
                except Exception as exc:
                    reason = f"{type(exc).__name__}: {exc}"
                    logger.warning("audio.cpp: YuE2 adapter %s skipped, it could not be prepared: %s", a["name"], reason)
                    self.skipped_yue2_adapters[a["name"]] = reason
                    continue
            keep = {_yue2.SPLIT_MANIFEST} | {h["file"] for e in entries.values() for h in e["halves"].values()}
            if split_dir.is_dir():
                for f in split_dir.iterdir():
                    if f.is_file() and f.name not in keep and (f.name.endswith(".safetensors") or f.name.endswith(".tmp")):
                        try:
                            f.unlink()
                        except OSError:
                            logger.warning("audio.cpp: could not remove stale YuE2 split %s", f, exc_info=True)
            manifest_path = split_dir / _yue2.SPLIT_MANIFEST
            if entries != old or not manifest_path.is_file():
                split_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_text(manifest_path, json.dumps(
                    {"schema": _yue2.AUDIOCPP_SPLIT_SCHEMA,
                     "note": "derived copies of YuE2 adapters for audio.cpp (NAR keys remapped); same use limits as sources",
                     "adapters": entries}, ensure_ascii=False, indent=1))
            return entries

    def yue2_adapters_fit(self, adapters: Sequence[Mapping[str, Any]],
                          offered: Optional[Mapping[str, Mapping[str, Any]]] = None) -> Tuple[bool, Optional[str]]:
        """Whether `adapters` fit in audio.cpp's session limit (at most 1 AR + 1 NAR).
        A single adapter is always accepted (handles capability probes with a placeholder name)."""
        if not adapters or len(adapters) <= 1:
            return True, None
        found = offered if offered is not None else {a["name"]: a for a in self.yue2_offered_adapters()}
        ar_count = 0
        nar_count = 0
        for a in adapters:
            name = str(a.get("name"))
            info = found.get(name)
            halves = list(info["halves"]) if info is not None else ["music", "sound"]
            if "music" in halves:
                ar_count += 1
            if "sound" in halves:
                nar_count += 1
        if ar_count > 1 or nar_count > 1:
            return False, "audio.cpp takes at most one music (AR) and one sound (NAR) adapter per job"
        return True, None

    def yue2_adapter_slots(self, adapters: Sequence[Mapping[str, Any]]
                           ) -> Tuple[Optional[Tuple[Path, float]], Optional[Tuple[Path, float]]]:
        """Resolve prepared `(ar_lora, nar_lora)` `(path, scale)` tuples for `adapters`.
        Raises `MusicEngineError('invalid_adapter', ...)` when an adapter is missing, skipped, or
        exceeds audio.cpp's `1 AR + 1 NAR` limit."""
        if not adapters:
            return None, None
        offered = {a["name"]: a for a in self.yue2_offered_adapters()}
        fits, why = self.yue2_adapters_fit(adapters, offered)
        if not fits:
            raise MusicEngineError("invalid_adapter", why or "too many adapters for audio.cpp")
        manifest = self.read_yue2_adapter_manifest()
        split_dir = self.yue2_split_dir
        ar_lora: Optional[Tuple[Path, float]] = None
        nar_lora: Optional[Tuple[Path, float]] = None
        for a in adapters:
            name = str(a.get("name"))
            src = offered.get(name)
            if src is None:
                where = ", ".join(str(d) for d in self.yue2_adapter_dirs()) or "the adapters folder"
                raise MusicEngineError("invalid_adapter", f"adapter {name!r} is not in {where} (or cannot be split)")
            entry = manifest.get(name)
            halves = (entry or {}).get("halves") if isinstance(entry, Mapping) else None
            if not isinstance(halves, Mapping):
                reason = self.skipped_yue2_adapters.get(name) or "its split files are missing"
                raise MusicEngineError("invalid_adapter", f"adapter {name!r} could not be prepared: {reason}")
            for half in src["halves"]:
                h_info = halves.get(half)
                if not isinstance(h_info, Mapping) or not h_info.get("file"):
                    raise MusicEngineError("invalid_adapter", f"adapter {name!r} is missing its {half} split file")
                path = split_dir / str(h_info["file"])
                if not path.is_file():
                    raise MusicEngineError("invalid_adapter", f"adapter {name!r} split file {h_info['file']} is missing")
                scale = float(a[half]) if a.get(half) is not None else 1.0
                if half == "music":
                    if ar_lora is not None:
                        raise MusicEngineError("invalid_adapter", "audio.cpp takes at most one music (AR) adapter per job")
                    ar_lora = (path, scale)
                elif half == "sound":
                    if nar_lora is not None:
                        raise MusicEngineError("invalid_adapter", "audio.cpp takes at most one sound (NAR) adapter per job")
                    nar_lora = (path, scale)
        return ar_lora, nar_lora

    def yue2_adapter_identities(self, adapters: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """Provenance identity entries for `adapters` (file names, bytes, sha256, scale; no paths)."""
        manifest = self.read_yue2_adapter_manifest() if adapters else {}
        used: List[Dict[str, Any]] = []
        for a in adapters:
            name = str(a.get("name"))
            entry = manifest.get(name) or {}
            item: Dict[str, Any] = {"name": name, "source": {
                "file": entry.get("source_file"), "bytes": entry.get("source_bytes"),
                "sha256": entry.get("source_sha256")}}
            for half, h in (entry.get("halves") or {}).items():
                item[half] = {"file": h.get("file"), "bytes": h.get("bytes"), "sha256": h.get("sha256"),
                              "scale": a.get(half)}
            used.append(item)
        return used

    def mel_band_roformer_registration(self, precision: Optional[PackagePrecision] = None) -> ModelRegistration:
        """Mel-Band RoFormer's registration at `precision` (default: the chosen one)."""
        chosen = precision or self.mel_band_roformer_precision()
        return ModelRegistration(MEL_BAND_ROFORMER_MODEL_ID, self.package_path(chosen.package),
                                 MEL_BAND_ROFORMER_FAMILY, MEL_BAND_ROFORMER_TASK)

    def ace_music_registration(self, precision: Optional[PackagePrecision] = None) -> ModelRegistration:
        """ACE Music's registration at `precision` (default: the chosen one)."""
        chosen = precision or self.ace_music_precision()
        return ModelRegistration(ACE_MUSIC_MODEL_ID, self.package_path(chosen.package), ACE_MUSIC_FAMILY,
                                 ACE_MUSIC_TASK)

    def ace_step_registration(self, precision: Optional[PackagePrecision] = None) -> ModelRegistration:
        """ACE-Step 1.5 Turbo's registration at `precision` (default: the chosen one): family `ace_step`, task `gen`; the
        route (text2music, cover or repaint) is each run's own."""
        chosen = precision or self.ace_step_precision()
        return ModelRegistration(ACE_STEP_MODEL_ID, self.package_path(chosen.package), ACE_STEP_FAMILY, ACE_STEP_TASK)

    def sheetsage2_registration(self) -> ModelRegistration:
        """SheetSage2's registration: its one package, with the encoder's attention tiled (`SHEETSAGE2_SESSION_OPTIONS`)."""
        return ModelRegistration(SHEETSAGE2_MODEL_ID, self.package_path(SHEETSAGE2_PACKAGE), SHEETSAGE2_FAMILY,
                                 SHEETSAGE2_TASK, session_options=SHEETSAGE2_SESSION_OPTIONS)

    def qwen3_asr_registration(self, precision: Optional[PackagePrecision] = None) -> ModelRegistration:
        """Qwen3-ASR 1.7B's registration at `precision` (default: the chosen one)."""
        chosen = precision or self.qwen3_asr_precision()
        return ModelRegistration(QWEN3_ASR_MODEL_ID, self.package_path(chosen.package), QWEN3_ASR_FAMILY,
                                 QWEN3_ASR_TASK)

    def gigaam_asr_registration(self, precision: Optional[PackagePrecision] = None) -> ModelRegistration:
        """GigaAM v4's registration at `precision` (default: the chosen one)."""
        chosen = precision or self.gigaam_asr_precision()
        return ModelRegistration(GIGAAM_ASR_MODEL_ID, self.package_path(chosen.package), GIGAAM_ASR_FAMILY,
                                 GIGAAM_ASR_TASK)

    def gigaam_vad_registration(self) -> ModelRegistration:
        """GigaAM VAD's registration: its one package."""
        return ModelRegistration(GIGAAM_VAD_MODEL_ID, self.package_path(GIGAAM_VAD_PACKAGE), GIGAAM_VAD_FAMILY,
                                 GIGAAM_VAD_TASK)

    def rosvot_registration(self) -> ModelRegistration:
        """ROSVOT's registration: its one package."""
        return ModelRegistration(ROSVOT_MODEL_ID, self.package_path(ROSVOT_PACKAGE), ROSVOT_FAMILY, ROSVOT_TASK)

    def music_flamingo_registration(self) -> ModelRegistration:
        """Music Flamingo 2601's registration: its one package, family `audio_flamingo`, task `asr`."""
        return ModelRegistration(MUSIC_FLAMINGO_MODEL_ID, self.package_path(MUSIC_FLAMINGO_PACKAGE),
                                 MUSIC_FLAMINGO_FAMILY, MUSIC_FLAMINGO_TASK)

    def music_flamingo_problem(self) -> Optional[str]:
        """Why Music Flamingo 2601 cannot run on audio.cpp here, without paths, or None when it can: the server binary
        and the package are both here. `[music] describe_alias` `auto` and `audiocpp` ask it (the capability report too)."""
        return self._package_problem(lambda: MUSIC_FLAMINGO_PRECISIONS[MUSIC_FLAMINGO_PRECISION],
                                     MUSIC_FLAMINGO_NAME)

    def whisper_registration(self) -> ModelRegistration:
        """Whisper large-v3-turbo's registration: its one package, family `crisperwhisper`, task `asr`."""
        return ModelRegistration(WHISPER_MODEL_ID, self.package_path(WHISPER_PACKAGE), WHISPER_FAMILY, WHISPER_TASK)

    def whisper_problem(self) -> Optional[str]:
        """Why Whisper large-v3-turbo cannot run on audio.cpp here, without paths, or None when it can: the server
        binary and the package are both here. The voice provider asks it (`AudioCppTranscriber.problem`)."""
        return self._package_problem(lambda: WHISPER_PRECISIONS[WHISPER_PRECISION], WHISPER_NAME)

    def vocal_separation_problem(self) -> Optional[str]:
        """Why vocal separation cannot run on audio.cpp, without paths (the capability report reaches
        peers), or None when it can: the server binary and the chosen Mel-Band RoFormer package are both
        here. The runner and the capability report both ask this, so they agree on which engine runs it."""
        return self._package_problem(lambda: self.mel_band_roformer_precision(), MEL_BAND_ROFORMER_NAME)

    def ace_music_problem(self) -> Optional[str]:
        """Why ACE Music V1 Flash cannot run here, without paths (the capability report reaches peers), or None
        when it can: the server binary and the chosen ACE Music package are both here. The runner and the
        capability report both ask this."""
        return self._package_problem(lambda: self.ace_music_precision(), ACE_MUSIC_NAME)

    def ace_step_problem(self) -> Optional[str]:
        """Why ACE-Step 1.5 cannot run on audio.cpp here, without paths (the capability report reaches peers), or None
        when it can: the server binary and the chosen ACE-Step package are both here. The one rule for every job that may
        run there (`runs_on_audiocpp`): the runner, the door and the capability report all ask this."""
        return self._package_problem(lambda: self.ace_step_precision(), ACE_STEP_NAME)

    def sheetsage2_problem(self) -> Optional[str]:
        """Why SheetSage2 cannot run here, without paths (the capability report reaches peers), or None when it can:
        the server binary and the SheetSage2 package are both here. A cover job asks it before taking SheetSage2's score."""
        return self._package_problem(lambda: SHEETSAGE2_PRECISIONS[SHEETSAGE2_PRECISION], SHEETSAGE2_NAME)

    def qwen3_asr_problem(self) -> Optional[str]:
        """Why Qwen3-ASR 1.7B cannot run here, without paths, or None when it can: the server binary and the chosen
        package are both here. The lyrics' Transcribe asks it when `[music] lyrics_transcriber` names this model."""
        return self._package_problem(lambda: self.qwen3_asr_precision(), QWEN3_ASR_NAME)

    def gigaam_asr_problem(self) -> Optional[str]:
        """Why GigaAM v4 cannot run here, without paths, or None when it can: the server binary and the chosen package
        are both here. The lyrics' Transcribe asks it when `[music] lyrics_transcriber` names this model."""
        return self._package_problem(lambda: self.gigaam_asr_precision(), GIGAAM_ASR_NAME)

    def gigaam_vad_problem(self) -> Optional[str]:
        """Why GigaAM VAD cannot run here, without paths, or None when it can: the server binary and the package are
        both here. No job is routed to it yet."""
        return self._package_problem(lambda: GIGAAM_VAD_PRECISIONS[GIGAAM_VAD_PRECISION], GIGAAM_VAD_NAME)

    def rosvot_problem(self) -> Optional[str]:
        """Why ROSVOT cannot run here, without paths, or None when it can: the server binary and the package are both
        here. A cover that takes its vocal notes from it asks this (`capabilities._cover_problem`)."""
        return self._package_problem(lambda: ROSVOT_PRECISIONS[ROSVOT_PRECISION], ROSVOT_NAME)

    def audio_tokenizer_problem(self) -> Optional[str]:
        """Why YuE2's audio tokenizer cannot run on audio.cpp here, without paths, or None when it can: the server
        binary, the tokenizer head and the MERT file beside it are all here. A same-style song asks it, with
        `yue2_problem` for its backbone (`capabilities._same_style_on_audiocpp_problem`)."""
        return self._package_problem(lambda: YUE2_AUDIO_TOKENIZER_PRECISIONS[YUE2_AUDIO_TOKENIZER_PRECISION],
                                     YUE2_AUDIO_TOKENIZER_NAME)

    def yue2_problem(self, backbone: str) -> Optional[str]:
        """Why YuE2 with `backbone` cannot run on audio.cpp, without paths (the capability report reaches peers), or
        None when it can: the backbone is one audio.cpp runs here, the server binary is here, the chosen precision is
        offered for it and its package is here. The runner and the capability report both ask this."""
        if backbone not in YUE2_PRECISIONS:
            return f"the YuE2 backbone {backbone!r} does not run on audio.cpp"
        name = YUE2_NAMES[backbone]
        if not self.alive():
            self.reload_config()
        if self.installed_problem():
            return self._package_problem(lambda: YUE2_PRECISIONS[backbone][YUE2_DEFAULT_PRECISION], name)
        word = self._settings_now().yue2_precision
        if word not in YUE2_PRECISIONS[backbone]:
            return (f"{name} has no {word.upper()} package; set [music] {YUE2_PRECISION_SETTING} to one of "
                    f"{', '.join(YUE2_PRECISIONS[backbone])}")
        return self._package_problem(lambda: YUE2_PRECISIONS[backbone][word], name)

    def yue2_backbones(self, which: Sequence[str] = YUE2_RS_FTW_BACKBONES) -> Dict[str, Dict[str, Any]]:
        """YuE2 backbones audio.cpp runs, for the Create form: `{present, file, reason, runtime,
        precision}`, the reason without a path (`yue2_problem`). By default the RS-FTW ones; `stock`
        is asked for by name."""
        out: Dict[str, Dict[str, Any]] = {}
        for backbone in which:
            problem = self.yue2_problem(backbone)
            chosen = self.yue2_precision(backbone)
            out[backbone] = {"present": problem is None, "file": chosen.package.name if chosen else None,
                             "reason": problem, "runtime": ENGINE_ID,
                             "precision": chosen.precision if chosen else self._settings_now().yue2_precision}
        return out

    def _package_problem(self, chosen: Callable[[], PackagePrecision], name: str) -> Optional[str]:
        if not self.alive():
            self.reload_config()
        problem = self.installed_problem()
        if problem:
            return problem
        package = chosen()
        if not self.package_present(package):
            return _no_package(name, package)
        return None

    def package_pin_problem(self, family: str, precision: PackagePrecision,
                            backbone: Optional[str] = None) -> Optional[str]:
        """Why the package of `family` at `precision` is not the file DPC pins for it, without paths (it becomes
        the job's reason), or None when its sha256 matches the pin (`music_model_fetcher`). A download checks the
        sha256 of what it fetched; a package that came another way is seen by size only until a job hashes it
        here, through the identity's hash cache, so the record's sha256 is this one. Blocking: the file is hashed
        once per size and mtime."""
        from ..managers import music_model_fetcher as mmf
        name = package_name(family, backbone)
        models = mmf.for_package(family, backbone)
        pins = [(precision.package, models.PRECISIONS[precision.precision])]
        pins += [(f, models.COMPANIONS[f.as_posix()]) for f in precision.companions]
        if not self.package_present(precision):
            return _no_package(name, precision)
        for rel, pinned in pins:
            path = self.package_path(rel)
            if self._file_identity(path, with_sha=True).get("sha256") != "sha256:" + pinned.sha256:
                return (f"the {name} package ({precision.label}) differs from the one DPC pins ({path.name}: its "
                        f"sha256 does not match): delete {path.name} from audio.cpp's models folder and download "
                        "it again with its Download button in the Music Player's engine settings, beside the "
                        "audio.cpp fields")
        return None

    def _chosen_precision(self, family: str, backbone: Optional[str] = None) -> Optional[PackagePrecision]:
        if family == MEL_BAND_ROFORMER_FAMILY:
            return self.mel_band_roformer_precision()
        if family == ACE_MUSIC_FAMILY:
            return self.ace_music_precision()
        if family == ACE_STEP_FAMILY:
            return self.ace_step_precision()
        if family == SHEETSAGE2_FAMILY:
            return SHEETSAGE2_PRECISIONS[SHEETSAGE2_PRECISION]
        if family == QWEN3_ASR_FAMILY:
            return self.qwen3_asr_precision()
        if family == GIGAAM_ASR_FAMILY:
            return self.gigaam_asr_precision()
        if family == GIGAAM_VAD_FAMILY:
            return GIGAAM_VAD_PRECISIONS[GIGAAM_VAD_PRECISION]
        if family == ROSVOT_FAMILY:
            return ROSVOT_PRECISIONS[ROSVOT_PRECISION]
        if family == WHISPER_PACKAGE_KEY:
            return WHISPER_PRECISIONS[WHISPER_PRECISION]
        if family == YUE2_AUDIO_TOKENIZER_FAMILY:
            return YUE2_AUDIO_TOKENIZER_PRECISIONS[YUE2_AUDIO_TOKENIZER_PRECISION]
        if family == MUSIC_FLAMINGO_PACKAGE_KEY:
            return MUSIC_FLAMINGO_PRECISIONS[MUSIC_FLAMINGO_PRECISION]
        return self.yue2_precision(str(backbone))

    def package_install_info(self, family: str, backbone: Optional[str] = None) -> Dict[str, Any]:
        """`{binary_present, model_files_present, download_name}` for one package (`mel_band_roformer`, `ace_music`,
        `sheetsage2`, `qwen3_asr`, `gigaam_asr`, `gigaam_vad`, `rosvot`, `whisper_large_v3_turbo`, `music_flamingo_2601`, or `yue2` with its `backbone`): what the Create panel's install line and the engine settings' Download
        button read."""
        from ..managers import music_model_fetcher as mmf   # the fetcher reads this module's catalogue
        models = mmf.for_package(family, backbone)
        if not self.alive():
            self.reload_config()
        chosen = self._chosen_precision(family, backbone)
        return {"binary_present": self.install_info()["binary_present"],
                "model_files_present": chosen is not None and self.package_complete(chosen),
                "download_name": models.DOWNLOAD_NAME}

    def packages(self) -> List[Dict[str, Any]]:
        """Each package DPC runs on audio.cpp, for the engine settings: its name, the `[music]` key that chooses
        its precision (None when it has one precision only) and the chosen one, whether that one is here, its download and licence, and every precision
        offered with its pinned size, expected peak VRAM (None: unmeasured) and presence. No paths."""
        from ..managers import music_model_fetcher as mmf
        if not self.alive():
            self.reload_config()
        out: List[Dict[str, Any]] = []
        word = self._settings_now().yue2_precision
        rows = [(MEL_BAND_ROFORMER_FAMILY, None, MEL_BAND_ROFORMER_PRECISION_SETTING,
                 self.mel_band_roformer_precision().precision),
                (ACE_MUSIC_FAMILY, None, ACE_MUSIC_PRECISION_SETTING, self.ace_music_precision().precision),
                (ACE_STEP_FAMILY, None, ACE_STEP_PRECISION_SETTING, self.ace_step_precision().precision),
                # One precision, so no `[music]` key (`setting` None): the table shows the word without a choice.
                (SHEETSAGE2_FAMILY, None, None, SHEETSAGE2_PRECISION),
                (QWEN3_ASR_FAMILY, None, QWEN3_ASR_PRECISION_SETTING, self.qwen3_asr_precision().precision),
                (GIGAAM_ASR_FAMILY, None, GIGAAM_ASR_PRECISION_SETTING, self.gigaam_asr_precision().precision),
                (GIGAAM_VAD_FAMILY, None, None, GIGAAM_VAD_PRECISION),
                (ROSVOT_FAMILY, None, None, ROSVOT_PRECISION),
                (WHISPER_PACKAGE_KEY, None, None, WHISPER_PRECISION),
                (YUE2_AUDIO_TOKENIZER_FAMILY, None, None, YUE2_AUDIO_TOKENIZER_PRECISION),
                (MUSIC_FLAMINGO_PACKAGE_KEY, None, None, MUSIC_FLAMINGO_PRECISION)]
        rows += [(YUE2_FAMILY, backbone, YUE2_PRECISION_SETTING, word) for backbone in YUE2_PRECISIONS]
        now = self._settings_now()
        # yue2.cpp's folder too: the audio tokenizer's files are used in place from it (`package_path`).
        folder = {"models_dir": str(now.models_dir),
                  "yue2_models_dir": str(now.yue2_models_dir) if now.yue2_models_dir else ""}
        for family, backbone, setting, chosen in rows:
            models = mmf.for_package(family, backbone)
            offered = precisions_of(family, backbone)
            precisions = [{"precision": p.precision, "label": p.label,
                           "size_bytes": models.PRECISIONS[p.precision].size + models.companions_size(),
                           "vram_mib": p.vram_mib, "vram_note": p.vram_note,
                           "present": self.package_complete(p)} for p in offered.values()]
            out.append({"family": family, "backbone": backbone, "name": package_name(family, backbone),
                        "setting": setting, "precision": chosen, "offered": chosen in offered,
                        "present": any(p["present"] for p in precisions if p["precision"] == chosen),
                        "download_name": models.DOWNLOAD_NAME, "install_key": models.ENGINE,
                        "licence": dict(models.LICENCE), "precisions": precisions,
                        # The chosen precision's files not in place, and how many it has: a package missing
                        # one file is shown as such (team chat 751).
                        "missing_files": models.missing_files({**folder, "precision": chosen}),
                        "file_count": models.file_count({**folder, "precision": chosen})})
        return out

    def _end_child(self, proc: Any) -> None:
        super()._end_child(proc)
        self._loaded.clear()
        self._registered.clear()
        self._api_key = None            # the next start makes its own
        self._api_key_enforced = None
        self._remove_server_config()

    # -- letting go of the card -------------------------------------------------------

    async def _yield_card(self, why: str) -> str:
        """The lease's `on_yield`: a job or a start/stop under way refuses; an idle server is stopped, its
        model unloaded first (`_stop_locked`). Stopping rather than keeping it running frees the CUDA
        context too (about 256 MiB the live check saw stay after an unload); a start costs under a second."""
        if not self.alive():
            return "nothing_to_give"
        if self._the_lock().locked() or self.busy:
            return "refused"
        await self.stop("swap")
        return "could_not_let_go" if self.alive() else "let_go"

    async def _stop_locked(self, why: str, *, keep_the_card: bool = False, only_if_idle: bool = False) -> bool:
        if (only_if_idle or why == "idle_unload") and self._idle_stop_blocked():
            return False
        # A cancel's run is still on the server, and the unload would wait for it: the stop alone frees the card.
        if why != CANCEL_STOP and self.alive() and self._state == "running" and self._loaded:
            try:
                await self.unload_all_models(timeout_s=min(UNLOAD_TIMEOUT_S, 10.0))
            except MusicEngineError as exc:
                logger.info("audio.cpp: the unload before the stop (%s) failed: %s", why, exc.message)
        # The unload awaited: a use that came meanwhile is seen again by the base stop (`only_if_idle`).
        stopped = await super()._stop_locked(why, keep_the_card=keep_the_card, only_if_idle=only_if_idle)
        if not self.alive():
            # The child no longer holds a dropped run's input open (Windows refuses its removal until then).
            await asyncio.to_thread(self.sweep_inputs, f"after the stop ({why})")
        return stopped

    # -- calls -------------------------------------------------------------------

    def _error_of(self, path: str, resp: Any) -> MusicEngineError:
        """An error answer as `MusicEngineError`: the `Error` schema's `error.message` and `error.type`. The message
        becomes the job's reason, which reaches a peer: a path in it (the server quotes the files it was given) is cut
        as the describer cuts one (`_without_paths`), before the message is cut to its length."""
        message, kind = resp.text, ""
        try:
            err = resp.json().get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or message)
                kind = str(err.get("type") or "")
        except (ValueError, AttributeError):
            pass
        message = _without_paths(message[:4000])[:300]
        code = {"server_busy": "engine_busy", "insufficient_memory": "insufficient_resources"}.get(kind,
                                                                                                    "engine_refused")
        return MusicEngineError(code, f"POST {path} answered {resp.status_code}"
                                      f"{f' ({kind})' if kind else ''}: {message}")

    async def _post_json(self, path: str, body: Optional[Mapping[str, Any]], timeout_s: float) -> Dict[str, Any]:
        import httpx
        self._last_used = time.monotonic()
        try:
            async with self._client(timeout_s) as client:
                if body is None:
                    resp = await client.post(self.base_url + path)
                else:
                    resp = await client.post(self.base_url + path, content=json.dumps(body).encode("utf-8"),
                                             headers={"Content-Type": "application/json"})
        except httpx.HTTPError as exc:
            raise self._unreachable(exc, f"POST {path}") from exc
        finally:
            self._last_used = time.monotonic()
        if resp.status_code != 200:
            raise self._error_of(path, resp)
        try:
            data = resp.json()
        except ValueError:
            # The text is what the server said, and it quotes the files it was given: the folders go before the cut
            # (as `_error_of` does), because the reason reaches a peer and the log.
            raise MusicEngineError("engine_refused",
                                   f"POST {path} answered no JSON: {_without_paths(resp.text[:4000])[:200]}") from None
        if not isinstance(data, dict):
            raise MusicEngineError("engine_refused", f"POST {path} answered {type(data).__name__}, not an object")
        return data

    async def health(self) -> Dict[str, Any]:
        """`GET /health`: `status`, `backend`, `models`, `ui`, `ui_management`, `version`, `git`."""
        import httpx
        try:
            data = await self._get_json("/health")
        except httpx.HTTPError as exc:
            raise self._unreachable(exc, "GET /health") from exc
        if not isinstance(data, dict):
            raise MusicEngineError("engine_refused", "GET /health answered no object")
        return data

    def _load_timeout_s(self, model_id: str) -> float:
        """The time a run adds when it loads `model_id` first: an upload's for the package's size, as the
        load's own call had it; 0 when the model is resident or not registered."""
        reg = self._registered.get(model_id)
        if reg is None or model_id in self._loaded:
            return 0.0
        try:
            if reg.path.is_dir():
                # A package registered by its folder (YuE2 3B): the files the session loads, not the folder's own size.
                named = [reg.path / str(v) for _k, v in reg.session_options if str(v)]
                size = sum(f.stat().st_size for f in named if f.is_file())
            else:
                size = reg.path.stat().st_size
        except OSError:
            size = 0
        return upload_timeout_s(size)

    @property
    def inputs_dir(self) -> Path:
        return _absolute(Path(self.dpc_home) / "temp" / "audio-cpp")

    def _input_wav(self) -> Path:
        folder = self.inputs_dir
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=INPUT_PREFIX, suffix=".wav", dir=folder)
        os.close(fd)
        self._inputs_in_use.add(Path(name))
        return Path(name)

    def sweep_inputs(self, when: str) -> int:
        """Remove `temp/audio-cpp/input-*.wav` that no run of this backend holds: a run's own `finally` removes
        its input, but not one the server still held open (a cancel on Windows) nor one a crash left (about
        50 MB per 5-minute track). Logged when any was removed; never raises. Blocking."""
        removed = kept = 0
        try:
            found = list(self.inputs_dir.glob(INPUT_GLOB))
        except OSError:
            found = []
        for path in found:
            if path in self._inputs_in_use:
                continue
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                kept += 1
        try:
            folders = [p for p in self.inputs_dir.glob(WORK_PREFIX + "*") if p.is_dir()]
        except OSError:
            folders = []
        for path in folders:
            if path in self._inputs_in_use:
                continue
            shutil.rmtree(path, ignore_errors=True)
            if path.exists():
                kept += 1
            else:
                removed += 1
        if removed or kept:
            logger.info("audio.cpp: removed %d leftover input(s) %s%s", removed, when,
                        f"; {kept} could not be removed" if kept else "")
        return removed

    def work_dir(self) -> Path:
        """A new scratch folder under `temp/audio-cpp/` held as in use until `release_work_dir`; a crash leaves it
        to the next sweep, not to the music folder. Blocking."""
        folder = self.inputs_dir
        folder.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=folder))
        self._inputs_in_use.add(path)
        return path

    def release_work_dir(self, path: Path) -> None:
        """Remove a folder `work_dir` gave, and stop holding it. Blocking; never raises."""
        shutil.rmtree(path, ignore_errors=True)
        self._inputs_in_use.discard(path)

    @property
    def request_in_flight(self) -> bool:
        """Whether a `run_task` request has gone out and is not answered: a caller cancelled now leaves a run on the
        server, which has no cancel (the runner's `_engine_call` stops it)."""
        return self._runs_in_flight > 0

    def runs_on_cpu(self) -> bool:
        """True when the server runs (or is configured to run) on the CPU backend."""
        cfg = self._settings_now()
        if isinstance(cfg.backend, str) and cfg.backend.strip():
            return cfg.backend.strip().lower() == "cpu"
        if getattr(cfg, "default_binary", None) is not None and self.alive() and isinstance(self._props, dict):
            reported = self._props.get("backend")
            return isinstance(reported, str) and reported.strip().lower() == "cpu"
        return False

    def separation_timeout_s(self, duration_s: Optional[float] = None) -> Optional[float]:
        """Timeout for Mel-Band RoFormer separation: duration-based on CPU, None (default) otherwise."""
        if self.runs_on_cpu():
            return mel_band_roformer_cpu_timeout_s(duration_s)
        return None

    async def run_task(self, model_id: str, request: Mapping[str, Any], *, source: Optional[Path] = None,
                       rate: Optional[int] = None, channels: int = 1, dest: Optional[Path] = None,
                       named_dir: Optional[Path] = None, busy_timeout_ms: Optional[int] = None,
                       timeout_s: Optional[float] = None, tools: Optional[MediaTools] = None,
                       on_sent: Optional[Callable[[], None]] = None) -> Dict[str, Any]:
        """`POST /v1/tasks/run` with `{"model": model_id, "request": request}` (api.md, `NestedRunRequest`);
        the `TaskResult` back. With `source`, the file is converted to WAV at `rate` Hz and `channels`
        channels first (`decode_to_wav`) and goes as `request.audio`, a server-local path. With `dest`,
        the result's `audio` (Base64 WAV) is written there and replaced by `audio_file`; with `named_dir`,
        each `named_audio_outputs` entry is written as `<id>.wav` there likewise. Artifacts come back as
        the server sent them. The timeout is an upload's for the input's size unless `timeout_s` says
        more (a long generation passes its own), plus the package's load time when this run loads it. `on_sent`
        is called once the input is converted, right before the request goes out: from there a cancel leaves a run
        on the server (before it, nothing of this call is there)."""
        if not isinstance(model_id, str) or not model_id.strip():
            raise MusicEngineError("invalid_params", "model_id must be a non-empty string")
        body_request = dict(request or {})
        temp: Optional[Path] = None
        try:
            if source is not None:
                if rate is None:
                    raise MusicEngineError("invalid_params", "a source file needs the model's input rate: audio.cpp "
                                                             "takes WAV only at that rate (ADR-058)")
                temp = self._input_wav()
                await asyncio.to_thread(decode_to_wav, Path(source), temp, rate=rate, channels=channels, tools=tools)
                body_request["audio"] = str(temp)
            # Every file the request names is in a folder the server may read (`read_folders`), whether or not this build
            # enforces it: a path DPC sends from anywhere else is a bug, caught here with the field named.
            outside = request_path_problems(body_request, self.read_folders())
            if outside:
                raise MusicEngineError("invalid_params", f"the request names a file outside {self.DISPLAY}'s input "
                                                         f"folder ({', '.join(outside)}); DPC sends only files it has "
                                                         "copied or converted there")
            body: Dict[str, Any] = {"model": model_id, "request": body_request}
            if busy_timeout_ms is not None:
                body["busy_timeout_ms"] = int(busy_timeout_ms)
            size = temp.stat().st_size if temp is not None else len(json.dumps(body))
            if timeout_s is None and model_id == MEL_BAND_ROFORMER_MODEL_ID and self.runs_on_cpu():
                dur = _wav_duration_s(temp, rate=rate, channels=channels) if temp is not None else None
                timeout_s = mel_band_roformer_cpu_timeout_s(dur)
            limit = (timeout_s or upload_timeout_s(size)) + self._load_timeout_s(model_id)
            # The run loads a registered model lazily, and it stays resident even when the run fails
            # (only it, under `max_loaded_models` 1): the status says so before the answer comes.
            reg = self._registered.get(model_id)
            self._loaded = {model_id: reg.path.name if reg is not None else model_id}
            self._runs_in_flight += 1
            try:
                if on_sent is not None:
                    on_sent()
                result = await self._post_json("/v1/tasks/run", body, limit)
            finally:
                self._runs_in_flight -= 1
        finally:
            if temp is not None:
                self._inputs_in_use.discard(temp)
                try:
                    temp.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    # The server may still read it (a dropped run on Windows): the stop's sweep removes it.
                    logger.info("audio.cpp: the input %s is still held; the next stop or start removes it", temp.name)
        if dest is not None and isinstance(result.get("audio"), str):
            _write_b64(result.pop("audio"), Path(dest), "audio")
            result["audio_file"] = str(dest)
        if named_dir is not None:
            for item in result.get("named_audio_outputs") or []:
                if not isinstance(item, dict) or not isinstance(item.get("audio"), str):
                    continue
                name = str(item.get("id") or "")
                if not _PLAIN_NAME.fullmatch(name):
                    raise MusicEngineError("engine_refused", f"a named output's id {name[:80]!r} is not a plain name")
                out = Path(named_dir) / f"{name}.wav"
                _write_b64(item.pop("audio"), out, f"named output {name}")
                item["audio_file"] = str(out)
        return result

    async def unload_all_models(self, *, timeout_s: float = UNLOAD_TIMEOUT_S) -> List[str]:
        """`POST /v1/tasks/unload_all_models` (no body): the ids unloaded (`unloaded`), [] when nothing was
        loaded. The registrations stay; the next run loads again."""
        answer = await self._post_json("/v1/tasks/unload_all_models", None, timeout_s)
        unloaded = answer.get("unloaded")
        self._loaded.clear()
        names = [str(u) for u in unloaded] if isinstance(unloaded, list) else []
        logger.info("audio.cpp: unloaded %s", ", ".join(names) if names else "nothing (no model was loaded)")
        return names


def _absolute(path: Path) -> Path:
    """`path` made absolute against the working folder, with no `..` left: the server resolves a relative path against
    its own folders, not DPC's, and checks a read folder only by its absolute spelling."""
    return Path(os.path.abspath(path))


def _no_package(name: str, package: PackagePrecision) -> str:
    return (f"audio.cpp has no {name} package ({package.label}); download it with its Download button in "
            "the Music Player's engine settings, beside the audio.cpp fields")


def _write_b64(data: str, dest: Path, what: str) -> None:
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MusicEngineError("engine_refused", f"the result's {what} is not Base64: {exc}") from None
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(raw)
    os.replace(tmp, dest)


# -- the voice provider's own server: Whisper on audio.cpp -----------------------------


# What an audio.cpp that has no `language=auto` answers: upstream builds default to `en`, take no `auto`, and the
# tokenizer lookup for the language token fails (src/models/crisperwhisper/assets.cpp "tokenizer does not contain
# <|auto|>"). DPC's own build (branch feat/whisper-language-detect, 5c3dc2aa) detects the language.
AUTO_LANGUAGE_MARK = "<|auto|>"
AUTO_UNSUPPORTED_CODE = "language_auto_unsupported"
AUTO_UNSUPPORTED = ("this audio.cpp build cannot detect the language of speech (it has no language=auto): without a "
                    "language audio.cpp's Whisper hears English and turns other speech into an English translation, so "
                    "DPC does not ask it for one. Use DPC's own audio.cpp build (clear [music] audiocpp_binary in the "
                    "Music Player's engine settings and press Download there), or set a language on the voice provider "
                    "(its `language`, for example ru)")
# The words of a sentence's end; a segment of the answer closes after one, or at the longest span below.
_SENTENCE_END = (".", "?", "!", "\u2026", "\u3002", "\uff1f", "\uff01")
SEGMENT_MAX_S = 30.0


class TranscriberDidNotStart(MusicEngineError):
    """The transcription server did not come up (not installed, port taken, refused by the host, failed start) before
    any audio was processed: the CPU twin's caller goes on to the card's line (`providers/whisper_provider.py`)."""


class NoCard:
    """The lease of a server that holds no card: the transcriber's CPU twin runs `--backend cpu`, takes no place in the
    card queue and is never asked to yield (ADR-052 3.1: a CPU device builds no lease). The surface `SupervisedEngine`
    reads of a lease, all of it a no-op."""

    granted = True
    _grant_unloaded_holder = False
    _starting = False
    _draining = False

    def __init__(self) -> None:
        self._uses: Dict[Any, Any] = {}

    def mark_starting(self) -> None:
        pass

    def mark_running(self) -> None:
        pass

    def release(self, why: str) -> None:
        pass

    def release_when_empty(self, why: str, holds: Optional[Callable[[], bool]] = None) -> None:
        pass

    def consume_grant_unloaded_holder(self) -> bool:
        return False

    async def acquire(self, what: str, **kw: Any) -> None:
        pass

    @contextlib.asynccontextmanager
    async def use(self, what: str, **kw: Any):
        yield


def transcriber_slug(alias: str, cpu: bool = False) -> str:
    """The alias as a file-name word, `-cpu` on a CPU server, so two servers of one alias, or a GPU alias and its CPU
    twin, never share a file. A CPU twin's alias `x@cpu` (`whisper_provider.CPU_TWIN_SUFFIX`) is `x` with `-cpu`, so its
    `@cpu` is not doubled. An alias whose own name ends `-cpu` (a GPU alias, or a CPU alias that is no twin) gets a short
    hash of the alias before any `-cpu`, so it never shares one with another alias's CPU server: `x-cpu` on the GPU is not
    `x`'s twin, and `x-cpu` on the CPU is neither of them."""
    name = str(alias)
    twin = cpu and name.endswith("@cpu")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name[:-len("@cpu")] if twin else name).strip("-.") or "whisper"
    if not twin and slug.endswith("-cpu"):
        # Such an alias would share `x`'s CPU server's files (config, log, inputs folder, and so the other's
        # `sweep_inputs`): a short hash of the alias keeps them apart.
        slug = f"{slug}-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:6]}"
    return slug + ("-cpu" if cpu else "")


def transcriber_lease_name(alias: str) -> str:
    """The holder an alias's transcription server stands in the card queue under."""
    return f"whisper:{alias}:audio.cpp"


def _shares_with_music(holder: Any) -> bool:
    """L11's one cell (decision 6, Mike #68): a Whisper lease may be granted beside a busy music lease,
    never beside another Whisper, an embedder or a supervisor."""
    return getattr(holder, "kind", None) == "music"


_WHISPER_LANGUAGE_CODES = {
    "english": "en", "chinese": "zh", "german": "de", "spanish": "es", "russian": "ru", "korean": "ko",
    "french": "fr", "japanese": "ja", "portuguese": "pt", "turkish": "tr", "polish": "pl", "catalan": "ca",
    "dutch": "nl", "arabic": "ar", "swedish": "sv", "italian": "it", "indonesian": "id", "hindi": "hi",
    "finnish": "fi", "vietnamese": "vi", "hebrew": "he", "ukrainian": "uk", "greek": "el", "malay": "ms",
    "czech": "cs", "romanian": "ro", "danish": "da", "hungarian": "hu", "tamil": "ta", "norwegian": "no",
    "thai": "th", "urdu": "ur", "croatian": "hr", "bulgarian": "bg", "lithuanian": "lt", "latin": "la",
    "maori": "mi", "malayalam": "ml", "welsh": "cy", "slovak": "sk", "telugu": "te", "persian": "fa",
    "latvian": "lv", "bengali": "bn", "serbian": "sr", "azerbaijani": "az", "slovenian": "sl", "kannada": "kn",
    "estonian": "et", "macedonian": "mk", "breton": "br", "basque": "eu", "icelandic": "is", "armenian": "hy",
    "nepali": "ne", "mongolian": "mn", "bosnian": "bs", "kazakh": "kk", "albanian": "sq", "swahili": "sw",
    "galician": "gl", "marathi": "mr", "punjabi": "pa", "sinhala": "si", "khmer": "km", "shona": "sn",
    "yoruba": "yo", "somali": "so", "afrikaans": "af", "occitan": "oc", "georgian": "ka", "belarusian": "be",
    "tajik": "tg", "sindhi": "sd", "gujarati": "gu", "amharic": "am", "yiddish": "yi", "lao": "lo",
    "uzbek": "uz", "faroese": "fo", "haitian creole": "ht", "pashto": "ps", "turkmen": "tk", "nynorsk": "nn",
    "maltese": "mt", "sanskrit": "sa", "luxembourgish": "lb", "myanmar": "my", "tibetan": "bo",
    "tagalog": "tl", "malagasy": "mg", "assamese": "as", "tatar": "tt", "hawaiian": "haw", "lingala": "ln",
    "hausa": "ha", "bashkir": "ba", "javanese": "jw", "sundanese": "su", "cantonese": "yue", "burmese": "my",
    "valencian": "ca", "flemish": "nl", "haitian": "ht", "letzeburgesch": "lb", "pushto": "ps",
    "panjabi": "pa", "moldavian": "ro", "moldovan": "ro", "sinhalese": "si", "castilian": "es",
    "mandarin": "zh",
}


def language_code(value: Any) -> str:
    """The language the way DPC passes it on: Whisper's own full name ("russian") becomes its code ("ru", what
    `music.vocal_language.code_of` reads); a code stays; nothing named is "unknown"."""
    if not isinstance(value, str) or value.strip().lower() in ("", "unknown", "auto", "none"):
        return "unknown"
    name = value.strip().lower()
    return _WHISPER_LANGUAGE_CODES.get(name, name)


# A song's windows (`AudioCppTranscriber._hear_a_song`): Whisper hears 30 s at a time, so a window stays under it, and is
# cut at the quietest `SONG_CUT_S` of its last third, where a word is least likely to be split.
SONG_WINDOW_S = 29.5
SONG_WINDOW_MIN_S = 20.0
SONG_CUT_S = 0.4


def song_windows(samples: Any, rate: int) -> List[Tuple[int, int]]:
    """`(first, last)` sample positions of the windows of a mono song, in order and without a gap; [] for no audio."""
    import numpy as np
    out: List[Tuple[int, int]] = []
    first, total, width = 0, len(samples), max(1, int(SONG_CUT_S * rate))
    while total - first > int(SONG_WINDOW_S * rate):
        low = first + int(SONG_WINDOW_MIN_S * rate)
        power = np.asarray(samples[low:first + int(SONG_WINDOW_S * rate)], dtype=np.float64) ** 2
        summed = np.concatenate([[0.0], np.cumsum(power)])
        cut = low + int(np.argmin(summed[width:] - summed[:-width])) + width // 2
        out.append((first, cut))
        first = cut
    if total > first:
        out.append((first, total))
    return out


def _mono_samples(path: Path) -> Any:
    import numpy as np
    with wave.open(str(path), "rb") as wav:
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)


def _write_mono_wav(path: Path, samples: Any, rate: int) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())


class AudioCppTranscriber(AudioCppServer):
    """An `audiocpp_server` of its own that hears for one `local_whisper` alias (Mike's call, DPC Project team chat
    936-942, 2026-12-20): Whisper large-v3-turbo Q8_0, nothing else registered, so a voice message neither waits for a
    song generation on the music server nor unloads its model. What is its own, so that no sweep, lease or file of the
    music server is touched:

    - **its card lease** `whisper:<alias>:audio.cpp`, kind `transcription`, beside a busy music lease when the
      arithmetic fits (`_shares_with_music`: it declares `WHISPER_VRAM_MIB`, so L11 has a figure to fit). A CPU twin (`cpu=True`, `--backend cpu`) holds no lease
      (`NoCard`);
    - its config (`temp/audiocpp_whisper_<alias>.json`), log (`logs/audiocpp-whisper-<alias>.log`), identity cache and
      input folder (`temp/audio-cpp-whisper-<alias>/`), so `sweep_inputs` at its start and stop removes only its own
      leftovers, never a live WAV of the music server's `temp/audio-cpp/`;
    - a free port (`port` 0), and the idle stop of the provider (`[local_transcription] idle_unload_s`, 0 = never): the
      server is **stopped**, not only unloaded, when it is idle or yields the card, as a CUDA context of about 256 MiB
      stays after an unload.

    The calls are the provider's: `problem` says whether it can serve, `transcribe` runs one file, one at a time on the
    server (a gate), and a cancel stops the server only when that call's own request had reached it."""

    PORT_SETTING = "audiocpp_port"

    def __init__(self, config: Any, *, alias: str, dpc_home: Path, cpu: bool = False,
                 config_source: Optional[Callable[[], Any]] = None,
                 on_change: Optional[Callable[[Any], None]] = None):
        slug = transcriber_slug(alias, cpu)
        self.alias = alias
        self.cpu = bool(cpu)
        self._slug = slug
        # Instance words, set before the base builds its lease and hash cache from them.
        self.KEY = f"whisper-{slug}"
        self.DISPLAY = f"audio.cpp Whisper ({alias})"
        self.NAME = f"{ENGINE_NAME}, {WHISPER_NAME}"
        self.LOG_NAME = f"audiocpp-whisper-{slug}.log"
        self.IDENTITY_CACHE = f"audiocpp_whisper_{slug}_identity_cache.json"
        super().__init__(config, dpc_home=dpc_home, config_source=config_source, on_change=on_change)
        # The binary that refused `language=auto`: asked again, it is not started (the answer would be the same).
        self._auto_refused: Optional[tuple] = None
        # One call on the server at a time (the lease's use is re-entrant, and audio.cpp's own queue would hold a
        # second request up to its busy timeout), and the stop a cancelled run left under way: the next call waits for it.
        self._run_gate: Optional[asyncio.Lock] = None
        self._cancel_stop: Optional["asyncio.Future[None]"] = None
        # The calls holding the card now: `[expected seconds or None, when its run began or None]` (`_card_eta`).
        self._holding: List[List[Optional[float]]] = []

    def _card_eta(self) -> Optional[float]:
        """The lease's `eta_s` (ADR-052 L10): the seconds of work left of the calls holding the card, one after another as
        the gate runs them. None, unknown, when one has no estimate or has outrun it."""
        left = 0.0
        for expected, began in self._holding:
            rest = None if expected is None else expected - (0.0 if began is None else time.monotonic() - began)
            if rest is None or rest <= 0:
                return None
            left += rest
        return left or None

    # -- what is its own ---------------------------------------------------------

    def _new_card_lease(self) -> Any:
        if self.cpu:
            return NoCard()
        from ..managers.card_lease import CardLease
        return CardLease(
            transcriber_lease_name(self.alias), kind="transcription", engine=ENGINE_ID, display=self.DISPLAY,
            vram_mib=WHISPER_VRAM_MIB, yield_cost="engine", on_yield=self._yield_card, waits_for_engines=True,
            shares_with=_shares_with_music, eta_s=self._card_eta, stop_hint="It lets go when idle; Stop stops it now.",
            yield_bound_s=2 * _stop_grace_s())

    @property
    def server_config_path(self) -> Path:
        return Path(self.dpc_home) / "temp" / f"audiocpp_whisper_{self._slug}.json"

    @property
    def inputs_dir(self) -> Path:
        return _absolute(Path(self.dpc_home) / "temp" / f"audio-cpp-whisper-{self._slug}")

    def _models_for_start(self) -> List[ModelRegistration]:
        """Whisper only: nothing of the music packages is registered here."""
        out = dict(self._wanted)
        if WHISPER_MODEL_ID not in out and self.package_present(WHISPER_PRECISIONS[WHISPER_PRECISION]):
            out[WHISPER_MODEL_ID] = self.whisper_registration()
        return list(out.values())

    # -- can it serve ------------------------------------------------------------

    def problem(self) -> Optional[str]:
        """Why this server cannot hear a call now, without paths, or None when it can: the binary and the package are
        here and the package is the one DPC pins, and ffmpeg is on PATH (audio.cpp takes WAV only at the model's rate,
        and DPC converts with ffmpeg). The provider turns a reason into the call's error or a download the person is
        asked about (`providers/whisper_provider.py` `_cannot_hear`). Blocking (a few `stat`s; the package's hash once per size and mtime): call it in a thread."""
        why = self.whisper_problem()
        if why:
            return why
        why = self.package_pin_problem(WHISPER_PACKAGE_KEY, WHISPER_PRECISIONS[WHISPER_PRECISION])
        if why:
            return why
        if not MediaTools.discover().ffmpeg:
            return ("ffmpeg is not on PATH; audio.cpp takes WAV only at the model's own rate, and DPC converts its "
                    "input with ffmpeg (install ffmpeg)")
        return None

    # -- one call ------------------------------------------------------------------

    async def transcribe(self, source: Path, *, language: Optional[str] = None, audio_s: Optional[float] = None,
                         purpose: str = "transcription", wait_s: Optional[float] = None,
                         expected_s: Optional[float] = None,
                         on_wait: Optional[Callable[[Dict[str, Any]], None]] = None,
                         check: Optional[Callable[[], Any]] = None, song: bool = False,
                         on_heard: Optional[Callable[[bool, float], None]] = None) -> Dict[str, Any]:
        """Hear `source`, a voice recording whole, a `song` in windows of its own (`_hear_a_song`). Whole: no voice-activity detection, audio.cpp's Whisper windows it itself, 30 s at a time with
        the previous words as context (docs/models/crisperwhisper.md; Mike's call, team chat 942). The language is
        `auto` unless the caller gave one, which is passed on as a code (`language_code`); a binary that refuses `auto` is explained
        (`AUTO_UNSUPPORTED_CODE`) and **never asked again without a language**: that would be an English translation of
        other speech. Holds the card lease for the call (`in_use`: `wait_s`, `expected_s`, `on_wait` and `check` are
        the lease line's), starts the server if it is not running, and leaves it running for the idle stop.

        The answer is the provider's: `text`, `language` (what the server detected, else the one asked), `duration`,
        `provider`, `segments` (`start`, `end`, `text`, cut from the word times) and `words` (`word`, `start`, `end`
        in seconds; [] when the server gave none), which the music player aligns lyrics by. `check` is asked once more
        at the grant, before the server starts (a peer that left, ADR-052 L13 point 3). `on_heard(cold, seconds)` is told
        how long a call that was heard took once it had the server, the wait for the card left out, and whether it
        started it."""
        lang = language_code(language)
        if lang == "unknown":
            lang = "auto"
            if self._auto_refused is not None and self._auto_refused == self._binary_key():
                raise MusicEngineError(AUTO_UNSUPPORTED_CODE, AUTO_UNSUPPORTED)
        registration = self.whisper_registration()
        timeout = self._run_timeout_s(audio_s)
        sent = False
        held: List[Optional[float]] = [expected_s, None]

        def request_goes_out() -> None:
            nonlocal sent
            sent = True

        try:
            async with self.in_use(purpose, wait_s=wait_s, expected_s=expected_s, on_wait=on_wait, check=check,
                                   vram_mib=WHISPER_VRAM_MIB):
                self._holding.append(held)
                async with self._the_run_gate():
                    held[1] = time.monotonic()
                    try:
                        await self._finish_cancel_stop()
                        if check is not None:
                            await check()
                        cold, began = not self.alive(), time.monotonic()
                        try:
                            await self.start(models=[registration])
                        except MusicEngineError as exc:
                            raise TranscriberDidNotStart(exc.code, exc.message) from exc
                        request: Dict[str, Any] = {"language": lang, "return_timestamps": True}
                        try:
                            if song:
                                def answered() -> None:
                                    nonlocal sent
                                    sent = False
                                answer = await self._hear_a_song(Path(source), lang, audio_s, request_goes_out, answered)
                                if on_heard is not None:
                                    on_heard(cold, time.monotonic() - began)
                                return answer
                            try:
                                result = await self.run_task(WHISPER_MODEL_ID, request, source=Path(source),
                                                             rate=WHISPER_INPUT_RATE, channels=1, timeout_s=timeout,
                                                             on_sent=request_goes_out)
                            except MusicEngineError as exc:
                                if exc.code != "engine_refused" or "return_timestamps" not in exc.message:
                                    raise
                                logger.info("%s: refused return_timestamps (%s); asking for the text alone",
                                            self.DISPLAY, exc.message)
                                request.pop("return_timestamps")
                                sent = False   # the first request was answered: the retry's own send decides
                                result = await self.run_task(WHISPER_MODEL_ID, request, source=Path(source),
                                                             rate=WHISPER_INPUT_RATE, channels=1, timeout_s=timeout,
                                                             on_sent=request_goes_out)
                        except MusicEngineError as exc:
                            if AUTO_LANGUAGE_MARK in exc.message and lang == "auto":
                                self._auto_refused = self._binary_key()
                                raise MusicEngineError(AUTO_UNSUPPORTED_CODE, AUTO_UNSUPPORTED) from exc
                            if sent and _timed_out(exc):
                                # The request gave up waiting and the server runs it on: stop it, as a cancel does,
                                # so the next call does not find a busy server. A call that timed out before its
                                # request went out (the conversion) left nothing there.
                                await self._stop_for_an_abandoned_run()
                            raise
                        if on_heard is not None:
                            on_heard(cold, time.monotonic() - began)
                    except asyncio.CancelledError:
                        # audio.cpp has no cancel for a run: stop the server (as a music job's cancel does) so the card is
                        # free at once, but only when this call's own request reached it; a call cancelled in the lease's
                        # line, at the gate, in the conversion or in the start left nothing there, and the server may be
                        # hearing another call. The stop is awaited under the gate, so no call starts on the dying server.
                        if sent:
                            try:
                                await self._stop_for_an_abandoned_run()
                            except asyncio.CancelledError:
                                pass   # cancelled again: the stop goes on, and the next call waits for it
                        raise
        finally:
            self._holding = [call for call in self._holding if call is not held]
            self.card_lease.release_when_empty("audio.cpp Whisper: the call ended with no server running",
                                               holds=self.alive)
        return self._answer(result, lang, audio_s)

    async def _hear_a_song(self, source: Path, lang: str, audio_s: Optional[float], on_sent: Callable[[], None],
                           answered: Callable[[], None]) -> Dict[str, Any]:
        """A song, cut at its quietest places into windows of at most `SONG_WINDOW_S`, each heard by a request of its
        own. Heard whole, a song with a long instrumental opening is lost: the language is taken from the opening, and
        what Whisper invents there goes into every later window as context (ADR-058, the word-time comparison of
        2026-12-24: 14 of 16 songs aligned whole, 16 of 16 in windows). With `auto` the language is the one most words
        were heard in, and a window heard in another is heard again in it. Under the caller's lease and run gate.

        A song is asked for its word times: an answer with text and no word of it timed is an error (`no_word_times`)."""
        whole = self._input_wav()
        inputs = [whole]
        try:
            piece = self._input_wav()
            inputs.append(piece)
            await asyncio.to_thread(decode_to_wav, source, whole, rate=WHISPER_INPUT_RATE, channels=1, tools=None)
            samples = await asyncio.to_thread(_mono_samples, whole)
            windows = await asyncio.to_thread(song_windows, samples, WHISPER_INPUT_RATE)

            async def hear(window: Tuple[int, int], language: str) -> Dict[str, Any]:
                first, last = window
                await asyncio.to_thread(_write_mono_wav, piece, samples[first:last], WHISPER_INPUT_RATE)
                seconds = (last - first) / WHISPER_INPUT_RATE
                raw = await self.run_task(WHISPER_MODEL_ID, {"language": language, "return_timestamps": True},
                                          source=piece, rate=WHISPER_INPUT_RATE, channels=1,
                                          timeout_s=self._run_timeout_s(seconds), on_sent=on_sent)
                answered()
                return self._answer(raw, language, seconds, ends_at=seconds)

            heard = [await hear(window, lang) for window in windows]
            if lang == "auto":
                votes: Dict[str, int] = {}
                for part in heard:
                    if part["language"] != "unknown":
                        votes[part["language"]] = votes.get(part["language"], 0) + len(part["words"])
                lang = max(votes, key=lambda name: votes[name]) if any(votes.values()) else "unknown"
                if lang != "unknown":
                    for i, part in enumerate(heard):
                        if part["words"] and part["language"] != lang:
                            heard[i] = await hear(windows[i], lang)
        finally:
            for path in inputs:
                self._inputs_in_use.discard(path)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.info("%s: the input %s is still held; the next stop or start removes it", self.DISPLAY,
                                path.name)
        text = " ".join(part["text"] for part in heard if part["text"])
        words: List[Dict[str, Any]] = []
        segments: List[Dict[str, Any]] = []
        for (first, _last), part in zip(windows, heard):
            at = first / WHISPER_INPUT_RATE
            words += [{**w, "start": w["start"] + at, "end": w["end"] + at} for w in part["words"]]
            segments += [{**g, "start": g["start"] + at, "end": g["end"] + at} for g in part["segments"]]
        if text and not words:
            raise MusicEngineError("no_word_times", "audio.cpp's Whisper gave the text without the time of each word; "
                                                    "DPC's own audio.cpp build gives them")
        length = float(audio_s) if isinstance(audio_s, (int, float)) and not isinstance(audio_s, bool) and audio_s > 0 \
            else len(samples) / WHISPER_INPUT_RATE
        return {"text": text, "language": language_code(lang), "duration": length,
                "provider": "local_whisper_audiocpp", "segments": segments, "words": words}

    def _the_run_gate(self) -> asyncio.Lock:
        if self._run_gate is None:
            self._run_gate = asyncio.Lock()
        return self._run_gate

    async def _stop_for_an_abandoned_run(self) -> None:
        """Stop the server without the unload (`CANCEL_STOP`) and wait for it, under the gate; one already under way
        (a call cancelled again, or a timeout's) is the one waited for. A cancel of the caller leaves it running."""
        stop = self._cancel_stop
        if stop is None or stop.done():
            stop = self._cancel_stop = asyncio.ensure_future(self._stop_quietly(CANCEL_STOP))
        await asyncio.shield(stop)

    async def _finish_cancel_stop(self) -> None:
        """A cancelled call's stop still running (it was cancelled again while it waited): the next call starts after it."""
        stop = self._cancel_stop
        if stop is not None and not stop.done():
            await asyncio.shield(stop)

    def _run_timeout_s(self, audio_s: Optional[float]) -> Optional[float]:
        """The most one request may take, from the audio's length; None (the upload's own bound) when it is not known.
        A GPU server hears at 30x real time or better (measured on an RTX PRO 4500); on a CPU it was
        measured at 1.6x to 6x on one desktop processor and a weaker one is slower, so a CPU server gets 6 times the audio
        plus 300 s rather than twice the audio."""
        if not isinstance(audio_s, (int, float)) or isinstance(audio_s, bool) or audio_s <= 0:
            return None
        return 300.0 + 6.0 * float(audio_s) if self.cpu else 120.0 + 2.0 * float(audio_s)

    async def _stop_quietly(self, why: str) -> None:
        try:
            await self.stop(why)
        except Exception:
            logger.warning("%s: stopping it after a cancelled or timed-out call failed", self.DISPLAY, exc_info=True)

    @staticmethod
    def _answer(result: Mapping[str, Any], asked: str, audio_s: Optional[float],
                ends_at: Optional[float] = None) -> Dict[str, Any]:
        """The provider's answer from an `asr` result: the text, the language the server reports (the detected one for
        `auto`; the one asked otherwise), the length, and segments cut from `words` (`{word, start_sample, end_sample}`
        at the 16 kHz the file was sent at). A word whose time is no finite number is dropped from `words`; no time is
        before 0, nor after `ends_at`, the exact length of a song's window (a recording heard whole has only a declared
        length, which may be short, so nothing is cut by it).

        An answer with no `text` string is an error (`engine_refused`), not a transcript of nothing: the server's
        "no speech" is `"text": ""`, and that is the one empty answer that succeeds. `language` is the project's own
        word for it (`language_code`: a code, a full name made a code, "unknown" when nothing is named)."""
        text = result.get("text")
        if not isinstance(text, str):
            raise MusicEngineError("engine_refused", "audio.cpp answered a transcription with no `text` string "
                                                     f"(its fields: {', '.join(sorted(map(str, result))[:8]) or 'none'})")
        text = text.strip()
        language = language_code(result.get("language"))
        if language == "unknown" and asked != "auto":
            language = language_code(asked)
        words: List[Tuple[str, float, float]] = []
        listed = result.get("words")
        for item in listed if isinstance(listed, list) else []:
            if not isinstance(item, dict):
                continue
            word, a, b = str(item.get("word") or "").strip(), item.get("start_sample"), item.get("end_sample")
            if (not word or isinstance(a, bool) or not isinstance(a, (int, float))
                    or isinstance(b, bool) or not isinstance(b, (int, float))):
                continue
            if not (math.isfinite(a) and math.isfinite(b)):
                continue
            a, b = (max(0.0, at / WHISPER_INPUT_RATE) for at in (a, max(a, b)))
            words.append((word, a, b) if ends_at is None else (word, min(a, ends_at), min(b, ends_at)))
        segments: List[Dict[str, Any]] = []
        first = 0
        for i, (word, start, end) in enumerate(words):
            closes = word.endswith(_SENTENCE_END) or i == len(words) - 1 or words[i + 1][1] - words[first][1] > SEGMENT_MAX_S
            if closes:
                segments.append({"start": words[first][1], "end": end,
                                 "text": " ".join(w for w, _a, _b in words[first:i + 1])})
                first = i + 1
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        ms = timing.get("audio_duration_ms")
        duration = (ms / 1000.0 if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0
                    else (float(audio_s) if isinstance(audio_s, (int, float)) and not isinstance(audio_s, bool)
                          and audio_s > 0
                          else (words[-1][2] if words else 0.0)))
        return {"text": text, "language": language, "duration": duration, "provider": "local_whisper_audiocpp",
                "segments": segments,
                "words": [{"word": w, "start": a, "end": b} for w, a, b in words]}


async def stop_shielded_from_a_cancel(engine: Any, why: str, *, keep_the_card: bool, what: str) -> None:
    """`engine.stop(why, keep_the_card=...)` that a cancel of the caller does not cut short, as the transcriber's
    `_stop_for_an_abandoned_run` is guarded: a stop cancelled while it waits for the engine's lock would never run, and
    leave the abandoned run on the card. The stop is its own task, shielded; a cancel of the caller goes on at once and
    the stop runs to its end. When it ends, a grant that no use holds and no server fills goes back
    (`release_when_empty`): the caller's own release may have run while the server was still up. A failure of the stop is
    logged (`what` names the call), never raised."""
    stop = asyncio.ensure_future(engine.stop(why, keep_the_card=keep_the_card))

    def ended(task: "asyncio.Future[Any]") -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("audio.cpp: stopping it after %s failed", what, exc_info=task.exception())
        lease, alive = getattr(engine, "card_lease", None), getattr(engine, "alive", None)
        if lease is not None and callable(alive):
            lease.release_when_empty(f"audio.cpp: the stop after {what} ended", holds=alive)
    stop.add_done_callback(ended)
    try:
        await asyncio.shield(stop)
    except asyncio.CancelledError:
        raise   # the caller's cancel: the stop goes on, and `ended` logs and releases
    except Exception:
        pass    # logged by `ended`


def _timed_out(exc: MusicEngineError) -> bool:
    """Whether `exc` is a request that gave up waiting for the answer (`_post_json` wraps httpx's timeout as
    `engine_unreachable`): not a refusal, not a server that died, not the conversion's own timeout (`decode_failed`)."""
    import httpx
    return exc.code == "engine_unreachable" and isinstance(exc.__cause__, httpx.TimeoutException)


def _stop_grace_s() -> float:
    from .engine_base import STOP_GRACE_S
    return STOP_GRACE_S
