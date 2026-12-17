"""The audio.cpp server, started, watched and stopped by DPC (ADR-058, the first slice of
DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE).

audio.cpp (github.com/0xShug0/audio.cpp) is the one engine DPC's audio models move to. This module
is its supervisor and its calls: one long-lived `audiocpp_server` child per backend, on loopback,
under the card lease `music:audiocpp`, holding at most one model (`max_loaded_models` 1). Vocal
separation (`separate_vocals`) runs on it when the Mel-Band RoFormer package is in its models folder
(`vocal_separation_problem`; the runner falls back to the Python venv otherwise), and the `acemusic` song
engine, ACE Music V1 Flash, when its package is (`ace_music_problem`); later slices move YuE2 and speech to
text here.

**What is shared.** The child, its log file, the process registry, the stop (CTRL_BREAK_EVENT on
Windows, SIGTERM elsewhere, then a kill), the states, the idle stop, `in_use` and the card lease are
`engine_base.SupervisedEngine`, as for yue2.cpp and acestep.cpp. What differs, and why:

- **The start reads `/health`, not `/props`** (`PROPS_PATH`): audio.cpp has no `/props`; `/health`
  names the build (`version`, `git`) and whether the server can load a model by path
  (`ui_management`, app/server/api.md "GET /health").
- **The server is started from a config file DPC writes** (`<DPC home>/music/audiocpp_server.json`,
  rewritten at every start) plus flags: the server refuses to start with neither a config, nor a
  model, nor its UI (app/server/main.cpp), and `POST /v1/models/load` answers only with
  `ui_management` on (api.md "POST /v1/models/load": "Requires ui_management"), which needs a build
  with the native model manager. The config has no models: each call names its package by path.
  The UI is off; `models_root` is `<DPC home>/models/audio-cpp`, so the server's model manager never
  creates a folder beside the binary.
- **Letting go of the card stops the server** (ADR-058 Consequences, "The card is shared"): the
  server holds a lazily loaded model until told to unload (`idle_unload_ms` 0, the default, is
  passed explicitly), and even after `POST /v1/tasks/unload_all_models` it keeps its CUDA context
  (about 256 MiB in the live check of 2026-12-17). So a yield stops the child, unloading the model
  first, and the next job starts it again (under a second). Every stop (Stop, the idle stop, a swap
  for another music engine, the backend's stop) posts the unload first when a model is loaded; the
  idle stop ends the child after `audiocpp_idle_stop_s`, as for the other engines.

**Settings** (`[music]`, read on every start):

- `audiocpp_binary`: the server binary. Empty means `<DPC home>/engines/audio.cpp/<RELEASE_TAG>/
  audiocpp_server(.exe)`, the release the trial of 2026-12-17 ran; DPC does not install it yet (a
  later slice pins DPC's own build, ADR-058 amendment of 2026-12-17). Any other value is logged
  once as an override.
- `audiocpp_port`: the loopback port, default 9993. 0 picks a free port at each start.
- `audiocpp_idle_stop_s`: stop the server after this many idle seconds (default 300).
- `audiocpp_models_dir`: the folder of audio.cpp's model packages, one folder per package as the
  packages are published (`Mel-Band-RoFormer-GGUF/mel-band-roformer-f16.gguf`). Empty means
  `<DPC home>/models/audio-cpp`. It is the server's `models_root` too.
- `audiocpp_mel_band_roformer_precision` (`f16` default, `q8_0`) and `audiocpp_ace_music_precision` (`q8_0`
  default, `q4_0`, `f16`): the precision of each package DPC loads, in audio.cpp's own words (ADR-051 amendment
  of 2026-12-17: the person chooses; DPC never lowers it). A word audio.cpp does not offer is logged and the
  default used. The packages are downloaded through the consent dialog (`managers/music_model_fetcher.py`,
  pinned per precision); the server binary is not downloaded yet.

**Input audio** (ADR-058 Consequences): the release builds take WAV only, at the model's own rate.
`decode_to_wav` converts any input with ffmpeg before a call, and `run_task` uses it when it is
given a source file and the model's rate.

**Calls** (all on the service loop; a caller holds `in_use` around a load and its runs, so the
model is on the card only under the lease): `health`, `load_model` (`POST /v1/models/load` with
`id`, `path`, `family`, `task`, `mode`, `load_options`, `session_options`), `run_task`
(`POST /v1/tasks/run` with `model` and `request`; the answer's `audio` and `named_audio_outputs`
written to files when asked) and `unload_all_models`. A refusal comes back as `MusicEngineError`:
`engine_busy` for the server's `server_busy`, `insufficient_resources` for `insufficient_memory`,
`engine_refused` for any other error answer (api.md, the `Error` schema), `engine_unreachable` when
the server did not answer.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from .capabilities import AUDIOCPP_KEY
from .engine_base import (
    LOOPBACK, START_TIMEOUT_S, MusicEngineError, SettingsReader, SupervisedEngine, exe_name, upload_timeout_s,
)
from .identity import MediaTools
from .store import atomic_write_text, music_dir_of

logger = logging.getLogger(__name__)

KEY = AUDIOCPP_KEY
ENGINE_ID = "audio.cpp"
ENGINE_NAME = "audio.cpp (audiocpp_server, ggml)"
PROCESS_LAUNCHER = "audiocpp_server"
BINARY_NAME = exe_name("audiocpp_server")
# The release the trial of 2026-12-17 ran (ADR-058 Rationale); the default binary's folder until a
# later slice pins DPC's own build (ADR-058 amendment of 2026-12-17).
RELEASE_TAG = "v0.9.8-mr3-acemusic"
DEFAULT_PORT = 9993
DEFAULT_IDLE_STOP_S = 300.0
MAX_LOADED_MODELS = 1
LOG_NAME = "audiocpp-server.log"
IDENTITY_CACHE = "audiocpp_identity_cache.json"
SERVER_CONFIG_NAME = "audiocpp_server.json"
# An unload before a stop or a yield: the server waits for a running inference first (api.md
# "POST /v1/tasks/unload_models"), and no job runs then, so this is a bound, not a wait.
UNLOAD_TIMEOUT_S = 30.0
# ffmpeg's bound for one input, as the runner's decoder has it (runner.FFMPEG_TIMEOUT_S).
DECODE_TIMEOUT_S = 600.0
# A named output becomes `<id>.wav`: only plain names, never a path.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")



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

    @property
    def label(self) -> str:
        return self.precision.upper()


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
MEL_BAND_ROFORMER_VRAM_MIB = 1792
MEL_BAND_ROFORMER_LICENCE = "mit"
MEL_BAND_ROFORMER_SOURCE_URL = "https://huggingface.co/mlx-community/mel-roformer-mlx"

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
ACE_MUSIC_LICENCE_URL = "https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/main/LICENSE"
ACE_MUSIC_SOURCE_URL = "https://huggingface.co/audio-cpp/ACE-Music-V1-Flash-GGUF"
ACE_MUSIC_ATTRIBUTION = {"text": "ACE Music", "url": "https://acemusic.ai"}


# -- settings ----------------------------------------------------------------------


@dataclass(frozen=True)
class AudioCppConfig:
    binary: Path
    # The server's `models_root` (its model manager's folder); packages are named by path per call.
    models_dir: Path
    port: int = DEFAULT_PORT
    idle_stop_s: float = DEFAULT_IDLE_STOP_S
    log_path: Optional[Path] = None
    start_timeout_s: float = START_TIMEOUT_S
    # The default binary, when `audiocpp_binary` names another one (logged once as an override).
    default_binary: Optional[Path] = None
    # Each package's chosen precision (`[music] audiocpp_mel_band_roformer_precision`, `audiocpp_ace_music_precision`).
    mel_band_roformer_precision: str = MEL_BAND_ROFORMER_DEFAULT_PRECISION
    ace_music_precision: str = ACE_MUSIC_DEFAULT_PRECISION


def default_binary(dpc_home: Path) -> Path:
    return Path(dpc_home) / "engines" / "audio.cpp" / RELEASE_TAG / BINARY_NAME


def default_models_dir(dpc_home: Path) -> Path:
    return Path(dpc_home) / "models" / "audio-cpp"


def read_config(get: Callable[[str, str, str], Any], dpc_home: Path) -> AudioCppConfig:
    """The `[music]` audiocpp settings through `get(section, key, fallback)` (a `Settings.get`). A value
    that does not parse is logged and replaced by its default."""
    home = Path(dpc_home)
    s = SettingsReader(get)
    default = default_binary(home)
    binary = s.path("audiocpp_binary") or default
    return AudioCppConfig(binary=binary, models_dir=s.path("audiocpp_models_dir") or default_models_dir(home),
                          port=s.port("audiocpp_port", DEFAULT_PORT),
                          idle_stop_s=s.seconds("audiocpp_idle_stop_s", DEFAULT_IDLE_STOP_S),
                          log_path=home / "logs" / LOG_NAME,
                          default_binary=default if binary != default else None,
                          mel_band_roformer_precision=_precision(s, MEL_BAND_ROFORMER_PRECISION_SETTING,
                                                                 MEL_BAND_ROFORMER_PRECISIONS,
                                                                 MEL_BAND_ROFORMER_DEFAULT_PRECISION),
                          ace_music_precision=_precision(s, ACE_MUSIC_PRECISION_SETTING, ACE_MUSIC_PRECISIONS,
                                                         ACE_MUSIC_DEFAULT_PRECISION))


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
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [found.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
           "-map", "0:a:0", "-vn", "-ac", str(channels), "-ar", str(rate), "-c:a", "pcm_s16le", "-f", "wav",
           str(dest)]
    result = found.runner(cmd, timeout=DECODE_TIMEOUT_S)
    if result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-400:]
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
        # Model ids the server may hold, by the package file name they were loaded from (no paths).
        self._loaded: Dict[str, str] = {}
        self._registered: Dict[str, str] = {}
        self._override_logged: Optional[Path] = None

    # -- what a supervisor supplies --------------------------------------------------

    @property
    def server_config_path(self) -> Path:
        return music_dir_of(self.dpc_home) / SERVER_CONFIG_NAME

    def server_config(self, port: int) -> Dict[str, Any]:
        """The config the server starts from: no models (each call names its package), lazy loading, one
        resident model, no idle unload of its own, no UI, and the model manager on so a model loads by
        path (app/server/README.md "Loading and memory", "Choose a server mode")."""
        return {"host": LOOPBACK, "port": port, "lazy_load": True, "max_loaded_models": MAX_LOADED_MODELS,
                "idle_unload_ms": 0, "ui": False, "ui_management": True,
                "models_root": str(self.config.models_dir), "log_request_body": False, "models": []}

    def build_command(self, port: int) -> List[str]:
        self._log_override_once()
        atomic_write_text(self.server_config_path, json.dumps(self.server_config(port), indent=1))
        return [str(self.config.binary), "--config", str(self.server_config_path), "--host", LOOPBACK,
                "--port", str(port), "--max-loaded-models", str(MAX_LOADED_MODELS), "--idle-unload-ms", "0",
                "--log"]

    def _log_override_once(self) -> None:
        default = self.config.default_binary
        if default is None or self._override_logged == self.config.binary:
            return
        self._override_logged = self.config.binary
        logger.info("audio.cpp: [music] audiocpp_binary overrides the default %s with %s",
                    default, self.config.binary)

    def installed_problem(self) -> Optional[str]:
        binary = self.config.binary
        if not binary.is_file():
            return (f"the audio.cpp server binary is missing ({binary} does not exist); DPC does not install "
                    "audio.cpp yet: set [music] audiocpp_binary to an audiocpp_server built with the native "
                    "model manager")
        if os.name != "nt" and not os.access(binary, os.X_OK):
            return f"{binary} is not executable"
        return None

    def model_files_present(self) -> bool:
        """Nothing is needed to start: each call names its model package."""
        return True

    def install_info(self) -> Dict[str, Any]:
        binary = self.config.binary
        return {"binary_present": binary.is_file() and (os.name == "nt" or os.access(binary, os.X_OK)),
                "model_files_present": True, "download_name": None}

    def _check_props(self, props: Any) -> None:
        """`/health` (`PROPS_PATH`): `status` ok, and `ui_management` on, without which no model loads by
        path. The version shown is `version (git)`."""
        super()._check_props(props)
        if props.get("status") != "ok":
            raise MusicEngineError("start_failed", f"/health answered status {props.get('status')!r}")
        if props.get("ui_management") is not True:
            raise MusicEngineError("start_failed", "this audiocpp_server has no model management "
                                                   "(ui_management false), so DPC cannot load a model by path; "
                                                   "use a build with the native model manager")
        version, git = props.get("version"), props.get("git")
        if isinstance(version, str) and isinstance(git, str) and git:
            props["version"] = f"{version} ({git})"

    def status_models(self) -> Dict[str, str]:
        return dict(self._loaded)

    def server_args(self) -> Dict[str, Any]:
        return {"max_loaded_models": MAX_LOADED_MODELS, "lazy_load": True, "idle_unload_ms": 0}

    def identity(self, *, model_sha256: bool = True,
                 packages: Optional[Mapping[str, Path]] = None) -> Dict[str, Any]:
        """The engine's identity for a record: binary and ggml libraries by name, size and sha256, the
        build's git commit and backend as `/health` named them, and each package in `packages` (role to
        path) by name, size and sha256 through the hash cache; no paths. Blocking."""
        props = self._props if isinstance(self._props, dict) else {}
        git, backend = props.get("git"), props.get("backend")
        args = {**self.server_args(), **({"device": backend} if isinstance(backend, str) and backend else {})}
        models = {role: self._file_identity(Path(path), with_sha=model_sha256)
                  for role, path in (packages or {}).items()}
        return {"engine": ENGINE_ID, "version": self.version, "commit": git if isinstance(git, str) and git else None,
                "binaries": self._binaries_identity(), "server_args": args, "models": models,
                **self.build_identity()}

    # -- vocal separation (Mel-Band RoFormer) ----------------------------------------------

    def package_path(self, package: Path) -> Path:
        """A model package's file under `[music] audiocpp_models_dir`."""
        return self.config.models_dir / package

    def _settings_now(self) -> AudioCppConfig:
        """The `[music]` settings as they are now. A running server keeps its own config (`reload_config`), but a
        package is named per call, so its precision is read at every job, running server or not."""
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

    def vocal_separation_problem(self) -> Optional[str]:
        """Why vocal separation cannot run on audio.cpp, without paths (the capability report reaches
        peers), or None when it can: the server binary and the chosen Mel-Band RoFormer package are both
        here. The runner and the capability report both ask this, so they agree on which engine runs it."""
        return self._package_problem(lambda: self.mel_band_roformer_precision(), "Mel-Band RoFormer")

    def ace_music_problem(self) -> Optional[str]:
        """Why ACE Music V1 Flash cannot run here, without paths (the capability report reaches peers), or None
        when it can: the server binary and the chosen ACE Music package are both here. The runner and the
        capability report both ask this."""
        return self._package_problem(lambda: self.ace_music_precision(), ACE_MUSIC_NAME)

    def _package_problem(self, chosen: Callable[[], PackagePrecision], name: str) -> Optional[str]:
        if not self.alive():
            self.reload_config()
        if self.installed_problem():
            # DPC publishes its own build later (DPC-HAS-NO-CI-THAT-BUILDS-AND-PUBLISHES-ITS-OWN-AUDIO-CPP-FOR-
            # THREE-SYSTEMS); until then no download is offered for the server itself.
            return ("audio.cpp is not installed: DPC does not download the audio.cpp server yet (a later DPC "
                    "release publishes its own build); set [music] audiocpp_binary to an audiocpp_server")
        package = chosen()
        if not self.package_path(package.package).is_file():
            return (f"audio.cpp has no {name} package ({package.label}); download it with its Download button in "
                    "the Music Player's engine settings, beside the audio.cpp fields")
        return None

    def package_install_info(self, family: str) -> Dict[str, Any]:
        """`{binary_present, model_files_present, download_name}` for one package (`mel_band_roformer` or
        `ace_music`): what the Create panel's install line and the engine settings' Download button read."""
        from ..managers import music_model_fetcher as mmf   # the fetcher reads this module's catalogue
        models = mmf.for_package(family)
        if not self.alive():
            self.reload_config()
        chosen = self.mel_band_roformer_precision() if family == MEL_BAND_ROFORMER_FAMILY else self.ace_music_precision()
        return {"binary_present": self.install_info()["binary_present"],
                "model_files_present": self.package_path(chosen.package).is_file(),
                "download_name": models.DOWNLOAD_NAME}

    def packages(self) -> List[Dict[str, Any]]:
        """Each package DPC runs on audio.cpp, for the engine settings: its name, the `[music]` key that chooses
        its precision and the chosen one, whether that one is here, its download and licence, and every precision
        offered with its pinned size, expected peak VRAM (None: unmeasured) and presence. No paths."""
        from ..managers import music_model_fetcher as mmf
        if not self.alive():
            self.reload_config()
        out: List[Dict[str, Any]] = []
        for family, name, setting, chosen, offered in (
                (MEL_BAND_ROFORMER_FAMILY, "Mel-Band RoFormer", MEL_BAND_ROFORMER_PRECISION_SETTING,
                 self.mel_band_roformer_precision().precision, MEL_BAND_ROFORMER_PRECISIONS),
                (ACE_MUSIC_FAMILY, ACE_MUSIC_NAME, ACE_MUSIC_PRECISION_SETTING, self.ace_music_precision().precision,
                 ACE_MUSIC_PRECISIONS)):
            models = mmf.for_package(family)
            precisions = [{"precision": p.precision, "label": p.label, "size_bytes": models.PRECISIONS[p.precision].size,
                           "vram_mib": p.vram_mib, "vram_note": p.vram_note,
                           "present": self.package_path(p.package).is_file()} for p in offered.values()]
            out.append({"family": family, "name": name, "setting": setting, "precision": chosen,
                        "present": any(p["present"] for p in precisions if p["precision"] == chosen),
                        "download_name": models.DOWNLOAD_NAME, "install_key": models.ENGINE,
                        "licence": dict(models.LICENCE), "precisions": precisions})
        return out

    def _end_child(self, proc: Any) -> None:
        super()._end_child(proc)
        self._loaded.clear()
        self._registered.clear()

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

    async def _stop_locked(self, why: str, *, keep_the_card: bool = False) -> bool:
        if why == "idle_unload" and self._idle_stop_blocked():
            return False
        if self.alive() and self._state == "running" and self._loaded:
            try:
                await self.unload_all_models(timeout_s=min(UNLOAD_TIMEOUT_S, 10.0))
            except MusicEngineError as exc:
                logger.info("audio.cpp: the unload before the stop (%s) failed: %s", why, exc.message)
        return await super()._stop_locked(why, keep_the_card=keep_the_card)

    # -- calls -------------------------------------------------------------------

    def _error_of(self, path: str, resp: Any) -> MusicEngineError:
        """An error answer as `MusicEngineError`: the `Error` schema's `error.message` and `error.type`."""
        message, kind = resp.text[:300], ""
        try:
            err = resp.json().get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or message)[:300]
                kind = str(err.get("type") or "")
        except (ValueError, AttributeError):
            pass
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
            raise MusicEngineError("engine_refused", f"POST {path} answered no JSON: {resp.text[:200]}") from None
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

    async def load_model(self, model_id: str, path: Path, *, family: str, task: str, mode: str = "offline",
                         load_options: Optional[Mapping[str, Any]] = None,
                         session_options: Optional[Mapping[str, Any]] = None,
                         timeout_s: Optional[float] = None) -> Dict[str, Any]:
        """`POST /v1/models/load` (api.md, `ModelLoad`): register `model_id` for the package at `path`
        and load it; under `max_loaded_models` 1 the model before it is unloaded. The timeout grows with
        the package's size as an upload's does (`upload_timeout_s`)."""
        path = Path(path)
        for name, value in (("model_id", model_id), ("family", family), ("task", task), ("mode", mode)):
            if not isinstance(value, str) or not value.strip():
                raise MusicEngineError("invalid_params", f"{name} must be a non-empty string")
        if not path.exists():
            raise MusicEngineError("not_installed", f"the model package {path} does not exist")
        body: Dict[str, Any] = {"id": model_id, "path": str(path), "family": family, "task": task, "mode": mode}
        if load_options:
            body["load_options"] = dict(load_options)
        if session_options:
            body["session_options"] = dict(session_options)
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        answer = await self._post_json("/v1/models/load", body, timeout_s or upload_timeout_s(size))
        self._registered[model_id] = path.name
        self._loaded = {model_id: path.name}
        return answer

    def _input_wav(self) -> Path:
        folder = Path(self.dpc_home) / "temp" / "audio-cpp"
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="input-", suffix=".wav", dir=folder)
        os.close(fd)
        return Path(name)

    async def run_task(self, model_id: str, request: Mapping[str, Any], *, source: Optional[Path] = None,
                       rate: Optional[int] = None, channels: int = 1, dest: Optional[Path] = None,
                       named_dir: Optional[Path] = None, busy_timeout_ms: Optional[int] = None,
                       timeout_s: Optional[float] = None, tools: Optional[MediaTools] = None) -> Dict[str, Any]:
        """`POST /v1/tasks/run` with `{"model": model_id, "request": request}` (api.md, `NestedRunRequest`);
        the `TaskResult` back. With `source`, the file is converted to WAV at `rate` Hz and `channels`
        channels first (`decode_to_wav`) and goes as `request.audio`, a server-local path. With `dest`,
        the result's `audio` (Base64 WAV) is written there and replaced by `audio_file`; with `named_dir`,
        each `named_audio_outputs` entry is written as `<id>.wav` there likewise. Artifacts come back as
        the server sent them. The timeout is an upload's for the input's size unless `timeout_s` says
        more: a long generation passes its own."""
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
            body: Dict[str, Any] = {"model": model_id, "request": body_request}
            if busy_timeout_ms is not None:
                body["busy_timeout_ms"] = int(busy_timeout_ms)
            size = temp.stat().st_size if temp is not None else len(json.dumps(body))
            # The run loads a registered model lazily, and it stays resident even when the run fails
            # (only it, under `max_loaded_models` 1): the status says so before the answer comes.
            self._loaded = {model_id: self._registered.get(model_id, model_id)}
            result = await self._post_json("/v1/tasks/run", body, timeout_s or upload_timeout_s(size))
        finally:
            if temp is not None:
                try:
                    temp.unlink()
                except OSError:
                    logger.warning("audio.cpp: could not remove the input %s", temp)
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


def _write_b64(data: str, dest: Path, what: str) -> None:
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MusicEngineError("engine_refused", f"the result's {what} is not Base64: {exc}") from None
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(raw)
    os.replace(tmp, dest)
