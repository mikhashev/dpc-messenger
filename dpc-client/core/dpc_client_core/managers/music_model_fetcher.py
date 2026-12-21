"""
Music Model Fetcher: the model files of the music engines, from Hugging Face, pinned.

Download modules in the sense of `ModelDownloadService` (`_OTHER_DOWNLOADS`): `yue2-models`
(yue2.cpp's YuE2 3B Q8 backbone and its VAE), `acestep-models` (acestep.cpp's four GGUF files),
`vocal-separator-models` (the Python separator's checkpoint), and one per audio.cpp package DPC
runs (ADR-058): `audiocpp-mel-band-roformer-models`, `audiocpp-ace-music-models`, `audiocpp-sheetsage2-models`,
`audiocpp-qwen3-asr-models`, `audiocpp-gigaam-asr-models`, `audiocpp-gigaam-vad-models`, `audiocpp-rosvot-models`,
`audiocpp-whisper-large-v3-turbo-models`, `audiocpp-yue2-audio-tokenizer-models` (the tokenizer head and the MERT
file it reads, `AudioCppPackageSet.COMPANIONS`, for a same-style song on audio.cpp),
`audiocpp-music-flamingo-2601-models`,
`audiocpp-yue2-rs-ftw-4.6b-v2-models`, `audiocpp-yue2-rs-ftw-4.6b-models` and `audiocpp-yue2-stock-models`
(the YuE2 3B main GGUF with its VAE and sidecars, `AudioCppPackageSet.COMPANIONS`). Each file is
pinned by its repository, the revision commit, its sha256 and its size, all read from the
Hugging Face tree listing of that commit; the URL is
`https://huggingface.co/<repo>/resolve/<revision>/<file>`.

**An audio.cpp package has precisions** (ADR-051 amendment of 2026-12-17): every precision
audio.cpp offers for it is pinned (`AudioCppPackageSet.PRECISIONS`), and the one downloaded is
the one `[music] audiocpp_<package>_precision` chooses (`download_config`). The dialog names it,
its size and its expected peak VRAM (`purpose_of`). The audio.cpp server itself is not fetched.

Only the model files: the engine programs are not fetched here (step 2 of the install card);
where a program is missing the Create panel says so and offers nothing.

**Where the files go** is where each engine reads them first: yue2.cpp's `serveurperso/`
subfolder of `[music] yue2_models_dir` (`music/yue2.py` `BACKBONE_FILES["stock"]`,
`VAE_FILES`), acestep.cpp's `[music] acestep_models_dir` itself (`music/acestep.py`
`MODEL_FILES`). The service gets the folder from `download_config(settings)`, read the way
the engine reads it (`read_config`), so a folder the person set is the one filled.

**Present** means the pinned file is at its place with the pinned size, or (yue2.cpp) the
engine finds that role's file at another place it reads; nothing is hashed to say so. A
present file is never downloaded again. The one exception to "nothing is hashed": audio.cpp's YuE2 audio tokenizer
package (the head and MERT) is present when yue2.cpp's copy of each file is on disk (`serveurperso/` or `converted/` of
`[music] yue2_models_dir`) and its size and sha256 match the pin (`yue2_cpp_copy`, hashed once per size and mtime): the
files are used in place, not copied and not downloaded again (Mike's call, team chat 1036).

**Resume.** A file lands in `<name>.part` beside its place. A connection that drops mid-way
is continued from the `.part` with an HTTP Range request, a few times in one download and
again at the next install; a server that ignores the Range (200) is read from the start. The
sha256 covers the whole file (what was in the `.part` is read once to seed it); a mismatch
deletes the `.part` and fails, naming the file. The `.part` becomes the file through
`os.replace`.

**Licence**: each set carries `LICENCE` (`key`, `url`, `note`), which the consent dialog
shows before the person agrees.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import local_engine_pin_fetcher

logger = logging.getLogger(__name__)

# Tests point this at a local server.
HF_BASE = "https://huggingface.co"

_CHUNK = 1 << 20
_TIMEOUT_S = 60
# Tries per file in one download; each continues from what the .part holds.
_ATTEMPTS = 4
# Seconds before the second try, twice that before the third, and so on.
_RETRY_PAUSE_S = 2.0
# Seconds one address gets to accept the connection before the next is tried; the read keeps _TIMEOUT_S.
_CONNECT_TIMEOUT_S = 5.0


# -- the connection -------------------------------------------------------------------------
#
# urllib connects through socket.create_connection, which tries a host's addresses one by one in the resolver's
# order (IPv6 first on the machine it was seen on), each with the whole read timeout: on a machine whose IPv6 route takes the SYN and never answers, every file
# waited minutes before IPv4 (2026-12-18, a 959-byte file took 5.6 min). Here the families alternate, each
# address gets _CONNECT_TIMEOUT_S, and the family that answered a host last goes first next time.

_family_that_answered: Dict[str, int] = {}


def _addresses(host: str, port: int) -> List[Tuple[Any, ...]]:
    """The host's addresses, families alternating, the one that answered it last first."""
    by_family: Dict[int, List[Tuple[Any, ...]]] = {}
    for info in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        by_family.setdefault(info[0], []).append(info)
    queues = sorted(by_family.values(), key=lambda q: q[0][0] != _family_that_answered.get(host, q[0][0]))
    out: List[Tuple[Any, ...]] = []
    while any(queues):
        for queue in queues:
            if queue:
                out.append(queue.pop(0))
    return out


def _connect(address: Tuple[str, int], timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
             source_address: Any = None) -> socket.socket:
    """`socket.create_connection` with a short connect timeout per address and the families alternating."""
    host, port = address
    errors: List[OSError] = []
    for family, kind, proto, _, sockaddr in _addresses(host, port):
        sock = None
        try:
            # Inside the try: a family the system cannot open (IPv6 off in the kernel, EAFNOSUPPORT) moves on.
            sock = socket.socket(family, kind, proto)
            sock.settimeout(_CONNECT_TIMEOUT_S)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
        except OSError as e:
            if sock is not None:
                sock.close()
            errors.append(e)
            continue
        sock.settimeout(None if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout)
        _family_that_answered[host] = family
        return sock
    if errors:
        raise errors[-1]
    raise OSError(f"no address found for {host}")


class _HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


class _HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPSConnection, req, context=self._context)


def urlopen(request: urllib.request.Request, timeout: float) -> Any:
    """`urllib.request.urlopen` through `_connect` (redirects, proxies and TLS as urllib does them). The opener
    is built per call, so it reads the proxy settings of now, not of the import (a VPN turned on later)."""
    return urllib.request.build_opener(_HTTPHandler, _HTTPSHandler).open(request, timeout=timeout)


@dataclass(frozen=True)
class PinnedFile:
    repo: str
    revision: str
    name: str                # the file's name in the repository
    target: str              # where it goes, relative to the engine's models folder
    size: int
    sha256: str
    role: str

    def url(self) -> str:
        return f"{HF_BASE}/{self.repo}/resolve/{self.revision}/{self.name}"


YUE2_AUDIO_TOKENIZER_FAMILY = "yue2_audio_tokenizer"
# The folders of yue2.cpp's models folder whose copies of the audio tokenizer's two files audio.cpp uses in place, in the
# order they are tried: `music/yue2.py` TOKENIZER_FILES' order, the folder itself ("") last.
YUE2_CPP_COPY_FOLDERS: Tuple[str, ...] = ("serveurperso", "converted", "")
# `(path, size, mtime_ns, pinned sha256)` -> whether the file hashed to that pin: a file is hashed once per size and mtime
# for each pin, not at every look.
_COPY_VERDICTS: Dict[Tuple[str, int, int, str], bool] = {}


def absolute_folder(folder: Any) -> Path:
    """`folder` (a setting's path) made absolute against DPC's working folder, without following links: what DPC's own
    checks read, and what a child that resolves a relative path against its own folder must be given."""
    return Path(os.path.abspath(os.path.expanduser(str(folder))))


def yue2_cpp_copy_paths(pinned: PinnedFile, yue2_models_dir: Any) -> List[Path]:
    """Where yue2.cpp's own copy of `pinned` may be, in the order tried (nothing without its folder): the file's name
    under each of `YUE2_CPP_COPY_FOLDERS` in `yue2_models_dir`, made absolute (`absolute_folder`)."""
    if not yue2_models_dir:
        return []
    root = absolute_folder(yue2_models_dir)
    return [root / sub / Path(pinned.target).name if sub else root / Path(pinned.target).name
            for sub in YUE2_CPP_COPY_FOLDERS]


def has_pinned_size(path: Path, pinned: PinnedFile) -> bool:
    """Whether `path` is a file of the pinned size: what counts as in place in a package's own folder (`_present`, and
    audio.cpp's `package_path`, which must agree with it)."""
    try:
        return path.is_file() and path.stat().st_size == pinned.size
    except OSError:
        return False


def _matches_pin(path: Path, pinned: PinnedFile) -> bool:
    """Whether `path` is a file of the pinned size whose sha256 is the pinned one (hashed once per size and mtime): a file
    of the right size with other contents is not the pin."""
    try:
        st = path.stat()
    except OSError:
        return False
    if not path.is_file() or st.st_size != pinned.size:
        return False
    key = (str(path), st.st_size, st.st_mtime_ns, pinned.sha256)
    verdict = _COPY_VERDICTS.get(key)
    if verdict is None:
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError:
            return False
        verdict = _COPY_VERDICTS[key] = digest.hexdigest() == pinned.sha256
    return verdict


def yue2_cpp_copy(pinned: PinnedFile, yue2_models_dir: Any) -> Optional[Path]:
    """yue2.cpp's copy of `pinned` that is the pinned file, the first of `yue2_cpp_copy_paths`, else None. Blocking the
    first time a file is seen (it is hashed); the answer is kept per size and mtime."""
    return next((p for p in yue2_cpp_copy_paths(pinned, yue2_models_dir) if _matches_pin(p, pinned)), None)


class DownloadError(RuntimeError):
    """A file did not arrive whole; what is in its .part is kept for the next try."""


def _pause(seconds: float, cancelled: Optional[Callable[[], bool]]) -> None:
    """Sleep `seconds`, in short steps so a cancel ends the wait."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0 or (cancelled is not None and cancelled()):
            return
        time.sleep(min(0.1, left))


class DownloadCancelled(Exception):
    """The person cancelled the download. Not a DownloadError, so it is never retried; the .part is kept."""


def _check_cancelled(cancelled: Optional[Callable[[], bool]]) -> None:
    if cancelled is not None and cancelled():
        raise DownloadCancelled("Cancelled by the person")


class _RangeNotContinued(DownloadError):
    """The server answered the range from another byte: the .part cannot be continued."""


# -- the pins (Hugging Face tree listings of these commits, read 2026-12-12) ----------------

YUE2_REPO = "Serveurperso/YuE2-GGUF"
YUE2_REVISION = "e630f2b8f6aedf8254c3186438633c1b5eeaf80a"
ACESTEP_REPO = "Serveurperso/ACE-Step-1.5-GGUF"
ACESTEP_REVISION = "666ac70204440867d8c01ba4b119cc79c95b370a"
VOCAL_SEPARATOR_REPO = "KimberleyJSN/melbandroformer"
VOCAL_SEPARATOR_REVISION = "ac9b0614ab3cd7f77219e18ba494dfd93956c348"
# audio.cpp's packages, from the repositories its model manager downloads them from
# (model_specs/mel_band_roformer.json and ace_music.json `package_defaults.download.repo`, which say
# `main`; DPC pins the commit). Tree listings and commits read 2026-12-17; the F16 Mel-Band RoFormer and
# the Q8_0 ACE Music matched the owner's files by size and sha256 that day.
AUDIOCPP_GGUF_REPO = "audio-cpp/audio.cpp-gguf"
AUDIOCPP_GGUF_REVISION = "6cfb9fb92f11caa4c99665eff95f9ed44daad818"
ACE_MUSIC_REPO = "audio-cpp/ACE-Music-V1-Flash-GGUF"
ACE_MUSIC_REVISION = "61ee69f3f79198fad2618a53cb94059f6c5697f7"
# YuE2's audio.cpp packages (docs/models/yue2.md), read 2026-12-18; the RS-FTW 4.6B v2 Q8_0 matched the owner's file
# by sha256 that day. Their licence is goldhub's, at the commit of each upstream model repository.
YUE2_GGUF_REPO = "audio-cpp/Yue2-3B-GGUF"
YUE2_GGUF_REVISION = "a27951ca5c137f25b14cdbd153a385d63e0a1a1b"
RS_FTW_V2_REPO = "goldhub/YuE2-RS-FTW-4.6B_v2"
RS_FTW_V2_REVISION = "989cd2a56cdf68c3c4eb0da0831c5e0cdafa1f59"
RS_FTW_V1_REPO = "goldhub/YuE2-RS-FTW-4.6B"
RS_FTW_V1_REVISION = "10499d2518ef77a73deee0a5e161c9993bc62ecf"

YUE2_FILES: Tuple[PinnedFile, ...] = (
    PinnedFile(YUE2_REPO, YUE2_REVISION, "YuE2-3B-Q8_0.gguf", "serveurperso/YuE2-3B-Q8_0.gguf",
               3810232064, "41121ce97786d7795a325bcf123ca196956c03bb252c9e75384cfc1f2fc19e6b", "backbone"),
    PinnedFile(YUE2_REPO, YUE2_REVISION, "YuE2-Vae-F32.gguf", "serveurperso/YuE2-Vae-F32.gguf",
               530497344, "93e49dfb1970e89ad64cacb17cf13b5d05f6bb30ef7ed3adae3050bcb728638a", "vae"),
)

ACESTEP_FILES: Tuple[PinnedFile, ...] = (
    PinnedFile(ACESTEP_REPO, ACESTEP_REVISION, "acestep-5Hz-lm-4B-Q8_0.gguf", "acestep-5Hz-lm-4B-Q8_0.gguf",
               4457323648, "972f91147a167f0c041f1b158d67985a82c0f6a852e68cdf70e46030cf08b1bc", "lm"),
    PinnedFile(ACESTEP_REPO, ACESTEP_REVISION, "acestep-v15-turbo-Q8_0.gguf", "acestep-v15-turbo-Q8_0.gguf",
               2549528000, "288f708a61cfc241013a98a62f98ba331f83fe34d0d3559acdd9b0f6a2f7cd6b", "dit"),
    PinnedFile(ACESTEP_REPO, ACESTEP_REVISION, "Qwen3-Embedding-0.6B-Q8_0.gguf", "Qwen3-Embedding-0.6B-Q8_0.gguf",
               784144960, "972f23255e46adfe744a0eb9a0039f3c63988f65753b0968d776e8b27168c321", "text_encoder"),
    PinnedFile(ACESTEP_REPO, ACESTEP_REVISION, "vae-BF16.gguf", "vae-BF16.gguf",
               337420928, "0599862ac5d15cd308e1d2e368373aea6c02e25ebd1737ad4a4562a0901b0ef8", "vae"),
)

VOCAL_SEPARATOR_FILES: Tuple[PinnedFile, ...] = (
    PinnedFile(
        VOCAL_SEPARATOR_REPO,
        VOCAL_SEPARATOR_REVISION,
        "MelBandRoformer.ckpt",
        "vocals_mel_band_roformer.ckpt",
        913106900,
        "87201f4d31afb5bc79993230fc49446918425574db48c01c405e44f365c7559e",
        "vocal_separator",
    ),
)


# Each precision of an audio.cpp package; `target` is the package path the engine loads
# (`music/audiocpp.py` *_PRECISIONS), `role` the precision word.
MEL_BAND_ROFORMER_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(AUDIOCPP_GGUF_REPO, AUDIOCPP_GGUF_REVISION, "Mel-Band-RoFormer-GGUF/mel-band-roformer-q8_0.gguf",
                       "Mel-Band-RoFormer-GGUF/mel-band-roformer-q8_0.gguf", 251748928,
                       "2dd898ceb0e3812c18d6125dcd60174d35d3da22c94add76b029fbb21fc238fd", "q8_0"),
    "f16": PinnedFile(AUDIOCPP_GGUF_REPO, AUDIOCPP_GGUF_REVISION, "Mel-Band-RoFormer-GGUF/mel-band-roformer-f16.gguf",
                      "Mel-Band-RoFormer-GGUF/mel-band-roformer-f16.gguf", 456514816,
                      "cbdf174dc716615dcd304678f67fc1d2ac6286fbc647e72837b5a6d447a07add", "f16"),
}

ACE_MUSIC_FILES: Dict[str, PinnedFile] = {
    "q4_0": PinnedFile(ACE_MUSIC_REPO, ACE_MUSIC_REVISION, "ace-music-v1-flash-q4_0.gguf",
                       "ACE-Music-V1-Flash-GGUF/ace-music-v1-flash-q4_0.gguf", 4889680864,
                       "f29daa96bcb624b4961ce24b92797cf33638bbb04cc28f921211d90a0b63a942", "q4_0"),
    "q8_0": PinnedFile(ACE_MUSIC_REPO, ACE_MUSIC_REVISION, "ace-music-v1-flash-q8_0.gguf",
                       "ACE-Music-V1-Flash-GGUF/ace-music-v1-flash-q8_0.gguf", 6772988896,
                       "3b4269826d5229b4a7dfa0dabc31fed0a88217a99372372e7e0062f343fba2c6", "q8_0"),
    "f16": PinnedFile(ACE_MUSIC_REPO, ACE_MUSIC_REVISION, "ace-music-v1-flash-f16.gguf",
                      "ACE-Music-V1-Flash-GGUF/ace-music-v1-flash-f16.gguf", 10301631456,
                      "b6cc18103fd0ab6292abfed3390697f4767b4ee9f6d897f8ad54a9d85cccfb92", "f16"),
}

# ACE-Step 1.5 Turbo (audio.cpp model_specs/ace_step.json, `ace_step_turbo_q8_0` and `ace_step_turbo_bf16`: one self-contained
# GGUF each, DiT + planner LM + text encoder + VAE), in audio.cpp's own repository at the commit above. Size and sha256 are
# the `lfs` fields of Hugging Face's tree listing of that commit (`/api/models/audio-cpp/audio.cpp-gguf/tree/<commit>/
# ACE-Step1.5-GGUF?recursive=true`), read 2026-12-20; neither file was downloaded for this pin. The Base and XL packages
# are not pinned: DPC runs the Turbo DiT (8 steps), as acestep.cpp does.
ACE_STEP_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(AUDIOCPP_GGUF_REPO, AUDIOCPP_GGUF_REVISION, "ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-q8_0.gguf",
                       "ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-q8_0.gguf", 6185468096,
                       "1f0015f81c10a1182531e6207c7aeaa060b8cad3470a2f88daa3cb74ed636e63", "q8_0"),
    "bf16": PinnedFile(AUDIOCPP_GGUF_REPO, AUDIOCPP_GGUF_REVISION, "ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-bf16.gguf",
                       "ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-bf16.gguf", 10090406336,
                       "7aa8cc911bb7e47647bba619cf25afc22a42e35c568a102cd9a3b28a54b94013", "bf16"),
}

# SheetSage2's one package (audio.cpp model_specs/sheetsage2.json), read 2026-12-19; no other precision exists.
SHEETSAGE2_REPO = "audio-cpp/SheetSage2-GGUF"
SHEETSAGE2_REVISION = "4e88814450385334524e50df43724af583f74206"
SHEETSAGE2_FILES: Dict[str, PinnedFile] = {
    "orig": PinnedFile(SHEETSAGE2_REPO, SHEETSAGE2_REVISION, "sheetsage2-orig.gguf",
                       "SheetSage2-GGUF/sheetsage2-orig.gguf", 2708224256,
                       "d858bfdf5ac7be16261ac6ee38754d6fca502149131b44a5262b4039fb72876e", "orig"),
}

# Qwen3-ASR 1.7B (audio.cpp model_specs/qwen3_asr.json), read 2026-12-19, in audio.cpp's own repository.
QWEN3_ASR_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(AUDIOCPP_GGUF_REPO, AUDIOCPP_GGUF_REVISION, "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-q8_0.gguf",
                       "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-q8_0.gguf", 2473017600,
                       "3bc2462eca3a3a8f56abcd860d0943ffdc0546547dde55a9d08589607d6f3936", "q8_0"),
    "f16": PinnedFile(AUDIOCPP_GGUF_REPO, AUDIOCPP_GGUF_REVISION, "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-f16.gguf",
                      "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-f16.gguf", 4087660800,
                      "59baf62f2454a1b4d1d9ffed730dbf1d0bce28ed6fec30897de17f9d6d452fc3", "f16"),
}

# GigaAM v4 RNN-T (audio.cpp family gigaam_asr), read 2026-12-19: audio.cpp's repository publishes no v4, so the
# package comes from amx-community's conversion (audio.cpp docs/models/gigaam_asr.md names it). The folder is the one
# the docs place it in. The same repository has gigaam-v4-vad.gguf, a voice-activity model, not downloaded here.
GIGAAM_ASR_REPO = "amx-community/GigaAM-v4-GGUF"
GIGAAM_ASR_REVISION = "02bb829817f9ae563a8ca8c6b91bb42f62e11524"
GIGAAM_ASR_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(GIGAAM_ASR_REPO, GIGAAM_ASR_REVISION, "gigaam-v4-rnnt-q8_0.gguf",
                       "GigaAM-ASR-GGUF/gigaam-v4-rnnt-q8_0.gguf", 270912032,
                       "14ad051b9e61a732aca2b7de8466553a64a6d6749341f2440cc5afa59c4ebe53", "q8_0"),
    "f16": PinnedFile(GIGAAM_ASR_REPO, GIGAAM_ASR_REVISION, "gigaam-v4-rnnt-f16.gguf",
                      "GigaAM-ASR-GGUF/gigaam-v4-rnnt-f16.gguf", 489270432,
                      "e1f68a83d47b28f9964c88706eaff9a5d8fd0725334acaae0b62b19285925a2c", "f16"),
}

# GigaAM VAD (family gigaam_vad), the file audio.cpp docs/models/gigaam_vad.md names, from the same repository; the
# repository's `gigaam-v4-vad.gguf` is another file and is not used.
GIGAAM_VAD_FILES: Dict[str, PinnedFile] = {
    "f32": PinnedFile(GIGAAM_ASR_REPO, GIGAAM_ASR_REVISION, "gigaam-vad-f32.gguf",
                      "GigaAM-VAD-GGUF/gigaam-vad-f32.gguf", 5387648,
                      "e520dc4193fc5f9f15f2a995db6341690368569b97c52b277fd3b8762bfd4cef", "f32"),
}

# Whisper large-v3-turbo Q8_0 (audio.cpp family `crisperwhisper`, which runs plain Whisper checkpoints: docs/models/
# crisperwhisper.md, "Plain Whisper checkpoints"), read 2026-12-20 from the Hugging Face API (the repository's head
# commit and the tree of that commit): amx-community's conversion of openai/whisper-large-v3-turbo, the repository
# audio.cpp's model_specs/crisperwhisper.json names for the package `whisper_large_v3_turbo_q8_0` at this very revision.
# audio.cpp's own repository (audio-cpp/audio.cpp-gguf) holds CrisperWhisper 2.0 only, whose licence is non-commercial,
# so it is not used here. The sha256 is the file's LFS oid; the file on the owner's node hashes to it. The folder is
# written as audio.cpp's own spec has it (model_specs/crisperwhisper.json, `target_directory`), lower case, as the other
# packages' folders are written as their specs have them: a case-sensitive file system finds one name only.
WHISPER_REPO = "amx-community/whisper-large-v3-turbo-GGUF"
WHISPER_REVISION = "f9fa6fb36f38952b8d7fcce6e2272ae7429c78ea"
WHISPER_LARGE_V3_TURBO_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(WHISPER_REPO, WHISPER_REVISION, "whisper-large-v3-turbo-q8_0.gguf",
                       "whisper-large-v3-turbo-GGUF/whisper-large-v3-turbo-q8_0.gguf", 934337536,
                       "434011140e91986a1964ca43bbab8568db40f7d53ffe7928daca94fb651c82b3", "q8_0"),
}

# ROSVOT (family rosvot), read 2026-12-19 from the Hugging Face API (tree of ROSVOT-GGUF and the repository's head
# commit): audio.cpp's standalone SoulX-Singer repository holds the one F32 package docs/models/rosvot.md names.
ROSVOT_REPO = "audio-cpp/SoulX-Singer-GGUF"
ROSVOT_REVISION = "ded36295f789661e590e4bf6ad49a25470cf830d"
ROSVOT_FILES: Dict[str, PinnedFile] = {
    "f32": PinnedFile(ROSVOT_REPO, ROSVOT_REVISION, "ROSVOT-GGUF/rosvot-f32.gguf",
                      "ROSVOT-GGUF/rosvot-f32.gguf", 456486848,
                      "2b034b15126b21bd3f8ba7008f35aca51500f0443e5c36bdc85eba957c02ee38", "f32"),
}

# The YuE2 audio tokenizer (audio.cpp docs/models/yue2.md, "Continuing From a Recording": `semantic_prefix_audio` with the
# session options `yue2.audio_tokenizer_gguf` and `yue2.mert_gguf`), read 2026-12-20 from the Hugging Face API (the
# repository's head commit and the tree of that commit). audio.cpp has no package of its own for it: it reads the GGUFs
# yue2.cpp publishes, so they come from the repository `YUE2_REPO` already pins for yue2.cpp (the same commit). The
# head is Mothersuperior's realaudio tokenizer v4 and MERT is m-a-p/MERT-v2-FullSong, both Q8_0 (the quant audio.cpp's
# doc measured: 0.9 GB together); the head reads the MERT file of the same quant from beside it, so they share a
# folder. The sha256 is the file's LFS oid; the files in the owner's yue2.cpp models folder hash to the same values.
# F32 files exist in the repository (171 MB and 2.5 GB) and are not offered. Every file is CC BY-NC 4.0 (the cards of
# the repository, of the head and of MERT).
YUE2_AUDIO_TOKENIZER_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(YUE2_REPO, YUE2_REVISION, "yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf",
                       "YuE2-Audio-Tokenizer-GGUF/yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf", 46527328,
                       "ab860529c61bcef0350d5e43d4291835b380e76246c48be4f26fa8839fe31ce5", "q8_0"),
}
YUE2_AUDIO_TOKENIZER_COMPANION_FILES: Tuple[PinnedFile, ...] = (
    PinnedFile(YUE2_REPO, YUE2_REVISION, "MERT-v2-FullSong-Q8_0.gguf",
               "YuE2-Audio-Tokenizer-GGUF/MERT-v2-FullSong-Q8_0.gguf", 902283712,
               "35a6032ec7e8123c02becdefc7bfe10a3adb33faa8a1951dc0af864b4494b8ef", "mert"),
)

# Music Flamingo 2601 Q8_0 (audio.cpp family `audio_flamingo`, task `asr`: docs/models/audio_flamingo.md, model_specs/
# audio_flamingo.json package `music_flamingo_2601_q8_0`), read 2026-12-20 from the Hugging Face API (the repository's
# head commit and the tree of that commit; the sha256 is the file's LFS oid). One self-contained GGUF: weights,
# tokenizer, configuration and audio.cpp's model spec. audio.cpp publishes this checkpoint at Q8_0 only. The folder is
# the spec's `target_directory`. The weights are NVIDIA's (nvidia/music-flamingo-2601-hf, read at the revision the GGUF
# repository's card names), under the NVIDIA OneWay Noncommercial License.
MUSIC_FLAMINGO_REPO = "audio-cpp/Audio-Flamingo-GGUF"
MUSIC_FLAMINGO_REVISION = "66729357574c7bbe27667620ce23dc17b0397035"
MUSIC_FLAMINGO_CARD_REPO = "nvidia/music-flamingo-2601-hf"
MUSIC_FLAMINGO_CARD_REVISION = "6b5be086d52f65a1e204cb0faf70bf54e2741ecd"
MUSIC_FLAMINGO_2601_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(MUSIC_FLAMINGO_REPO, MUSIC_FLAMINGO_REVISION, "music-flamingo-2601-q8_0.gguf",
                       "Audio-Flamingo-GGUF/music-flamingo-2601-q8_0.gguf", 9312778080,
                       "a0ed853b8dee8c932d17976f345a3161a887042e4b246f3a542d6bb86c5e2e34", "q8_0"),
}

YUE2_RS_FTW_V2_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "rs-ftw-4.6b-v2/yue2-rs-ftw-4.6b-v2-q8_0.gguf",
                       "Yue2-3B-GGUF/rs-ftw-4.6b-v2/yue2-rs-ftw-4.6b-v2-q8_0.gguf", 5601741024,
                       "e4091c44e0483d77e9925ddbbedfaff0cff9393a5600c116eeba7186341fc4e0", "q8_0"),
    "bf16": PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "rs-ftw-4.6b-v2/yue2-rs-ftw-4.6b-v2-bf16.gguf",
                       "Yue2-3B-GGUF/rs-ftw-4.6b-v2/yue2-rs-ftw-4.6b-v2-bf16.gguf", 9542748384,
                       "02c7b9cf0dcc55df4aba7b5d3085922818fbf2357bb52b53020c939f9de73601", "bf16"),
}

YUE2_RS_FTW_V1_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "rs-ftw-4.6b/yue2-rs-ftw-4.6b-q8_0.gguf",
                       "Yue2-3B-GGUF/rs-ftw-4.6b/yue2-rs-ftw-4.6b-q8_0.gguf", 5601740512,
                       "6971d16500864bd38d88b7dc085e7e38015498caa4d0f9cb1f1439439cf14a8e", "q8_0"),
    "bf16": PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "rs-ftw-4.6b/yue2-rs-ftw-4.6b-bf16.gguf",
                       "Yue2-3B-GGUF/rs-ftw-4.6b/yue2-rs-ftw-4.6b-bf16.gguf", 9542747872,
                       "03e626b9b9745cf72123cbdb1295533462685001f3896e7b8623ec3f6300f35e", "bf16"),
}

YUE2_STOCK_FILES: Dict[str, PinnedFile] = {
    "q8_0": PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "yue2-3b-q8_0.gguf", "Yue2-3B-GGUF/yue2-3b-q8_0.gguf",
                       4264195616, "52be345b5155bf9ef0b2411e7df8d1d2b8e13b6d977a2f70c35612ec69b1f591", "q8_0"),
    "bf16": PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "yue2-3b-bf16.gguf", "Yue2-3B-GGUF/yue2-3b-bf16.gguf",
                       7261484576, "4cf3fdffbaaed2d8e30a3122ac7cd27d0c96f8921805f173da9758c685b3c7d6", "bf16"),
}
# The VAE and the sidecars every precision of the 3B package loads beside its main GGUF (the sidecars are not LFS
# files: their sha256 was read from the files at this revision, 2026-12-18).
YUE2_STOCK_COMPANION_FILES: Tuple[PinnedFile, ...] = (
    PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "yue2-vae-f16.gguf", "Yue2-3B-GGUF/yue2-vae-f16.gguf",
               265218656, "d4f4a05d8f291ae820cd1e43609da3fa91b56465810091a2b08c3350b751719d", "vae"),
    PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "sidecars/yue2-model-config.json",
               "Yue2-3B-GGUF/sidecars/yue2-model-config.json", 959,
               "ad3477bbef890bf98ae196c1e4b44779494a6231c4ab66f32708eabadf265329", "model config"),
    PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "sidecars/yue2-generation-config.json",
               "Yue2-3B-GGUF/sidecars/yue2-generation-config.json", 466,
               "203830cebde6e3644eb291925362990d198e66c3b6006cd11f1aaa21904bcc61", "generation config"),
    PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "sidecars/yue2-qwen.tiktoken",
               "Yue2-3B-GGUF/sidecars/yue2-qwen.tiktoken", 2561218,
               "b2b1b8dfb5cc5f024bafc373121c6aba3f66f9a5a0269e243470a1de16a33186", "tokenizer"),
    PinnedFile(YUE2_GGUF_REPO, YUE2_GGUF_REVISION, "sidecars/yue2-vae-config.json",
               "Yue2-3B-GGUF/sidecars/yue2-vae-config.json", 1378,
               "f0191bb9694009956de44e0c361a6f1334760be4c8f848e599bde242a54a0970", "vae config"),
)


# -- one file -------------------------------------------------------------------------------


def _part_of(dest: Path, pinned: PinnedFile) -> Path:
    """The .part of `dest` for this pin: named by the pin's sha256, so a .part an older pin left is
    never continued into a file that cannot match (Zcode #177, 3)."""
    return dest.with_name(f"{dest.name}.{pinned.sha256[:12]}.part")


def _parts_of(dest: Path) -> List[Path]:
    """Every .part beside `dest`, of any pin, and the unnamed one an earlier version wrote."""
    found = list(dest.parent.glob(f"{dest.name}.*.part")) if dest.parent.is_dir() else []
    bare = dest.with_name(dest.name + ".part")
    return found + ([bare] if bare.is_file() else [])


def _drop_parts(dest: Path, keep: Optional[Path] = None) -> None:
    for part in _parts_of(dest):
        if part != keep:
            logger.info("%s: removing %s, which no download continues", dest.name, part.name)
            part.unlink(missing_ok=True)


def _seed(part: Path, have: int) -> "hashlib._Hash":
    digest = hashlib.sha256()
    if have:
        with open(part, "rb") as src:
            while True:
                chunk = src.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
    return digest


def _range_start(content_range: Optional[str]) -> Optional[int]:
    """The first byte of `bytes <first>-<last>/<total>`, or None when it does not read."""
    if not content_range or not content_range.strip().lower().startswith("bytes "):
        return None
    try:
        return int(content_range.strip()[6:].split("-", 1)[0])
    except ValueError:
        return None


class _Landed:
    """What the .part holds: its byte count and the sha256 of those bytes, kept in step."""

    def __init__(self, part: Path):
        self.have = part.stat().st_size if part.is_file() else 0
        self.digest = _seed(part, self.have) if self.have else hashlib.sha256()

    def restart(self) -> None:
        self.have, self.digest = 0, hashlib.sha256()


def _one_request(pinned: PinnedFile, part: Path, landed: _Landed,
                 progress: Optional[Callable[[int], None]],
                 stage: Optional[Callable[..., None]] = None,
                 cancelled: Optional[Callable[[], bool]] = None) -> None:
    """One GET of the rest of the file into `part`. Raises on a dropped connection, after
    keeping what arrived (`landed` stays in step with the .part)."""
    headers = {"Range": f"bytes={landed.have}-"} if landed.have else {}
    request = urllib.request.Request(pinned.url(), headers=headers)
    with urlopen(request, timeout=_TIMEOUT_S) as resp:
        _check_cancelled(cancelled)   # before anything touches the .part (a 200 would restart it)
        status = getattr(resp, "status", None) or resp.getcode()
        if landed.have and status == 206:
            start = _range_start(resp.headers.get("Content-Range"))
            if start != landed.have:
                raise _RangeNotContinued(f"{pinned.name}: the server answered the range from byte {start}, "
                                         f"not {landed.have}")
            mode = "ab"
        elif status == 200:
            length = resp.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) != pinned.size:
                raise ValueError(f"{pinned.name}: the server offers {int(length)} bytes, the pin says "
                                 f"{pinned.size}; it is not the file we pinned")
            if landed.have:
                logger.info("%s: the server ignored the range; reading it from the start", pinned.name)
            landed.restart()
            mode = "wb"
        else:
            raise DownloadError(f"{pinned.name}: the server answered HTTP {status}")
        if stage:
            stage("receiving")
        with open(part, mode) as out:
            while True:
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                if landed.have + len(chunk) > pinned.size:
                    raise ValueError(f"{pinned.name}: the server sent more than the pinned {pinned.size} bytes")
                out.write(chunk)
                landed.digest.update(chunk)
                landed.have += len(chunk)
                if progress:
                    progress(landed.have)
                if cancelled is not None and cancelled():
                    out.flush()          # what arrived stays in the .part for the next try
                    raise DownloadCancelled("Cancelled by the person")
            # On disk before it can be renamed: "present" is read from the size alone (Zcode #177).
            out.flush()
            os.fsync(out.fileno())


# A dropped or stalled connection: the next try continues from the .part.
_DROPPED = (ConnectionError, TimeoutError, socket.timeout, http.client.HTTPException, DownloadError)


def fetch_file(pinned: PinnedFile, dest: Path, progress: Optional[Callable[[int], None]] = None,
               attempts: int = _ATTEMPTS, stage: Optional[Callable[..., None]] = None,
               cancelled: Optional[Callable[[], bool]] = None) -> None:
    """Bring `pinned` to `dest`, continuing a `.part` beside it; blocking. `progress(bytes)` gets
    the bytes of this file on disk so far; `stage(name, **detail)` what it is doing (`verifying` a .part
    it continues, `connecting` / `retrying` with `host`, `attempt`, `max_attempts`, then `receiving`).
    ValueError on a sha256 or size the pin does not match (the .part is deleted); DownloadError when
    the file did not arrive whole (kept). `cancelled()` is read before each try and after each chunk;
    true raises DownloadCancelled with the .part kept."""
    _check_cancelled(cancelled)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = _part_of(dest, pinned)
    _drop_parts(dest, keep=part)
    if part.is_file() and part.stat().st_size > pinned.size:
        logger.warning("%s: %s holds more than the pinned size; starting again", pinned.name, part)
        part.unlink()
    if stage and part.is_file():
        stage("verifying")   # the .part's bytes are hashed before the rest is asked for
    landed = _Landed(part)
    if landed.have and progress:
        progress(landed.have)
    last_error: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        if landed.have >= pinned.size:
            break
        _check_cancelled(cancelled)
        if stage:
            stage("connecting" if attempt == 1 else "retrying", host=urllib.parse.urlsplit(pinned.url()).hostname,
                  attempt=attempt, max_attempts=attempts)
        if attempt > 1 and _RETRY_PAUSE_S:
            _pause(_RETRY_PAUSE_S * (attempt - 1), cancelled)
            _check_cancelled(cancelled)
        try:
            _one_request(pinned, part, landed, progress, stage, cancelled)
        except _RangeNotContinued as e:
            logger.warning("%s: %s; starting again", pinned.name, e)
            part.unlink(missing_ok=True)
            landed.restart()
            last_error = e
            continue
        except urllib.error.HTTPError as e:
            if e.code == 416 and landed.have:
                # The server cannot give this range: the .part is not a start of this file.
                logger.warning("%s: range from %d refused (416); starting again", pinned.name, landed.have)
                part.unlink(missing_ok=True)
                landed.restart()
                last_error = e
                continue
            raise DownloadError(f"{pinned.name}: HTTP {e.code} from {pinned.url()}") from e
        except ValueError:
            part.unlink(missing_ok=True)
            raise
        except (urllib.error.URLError, *_DROPPED) as e:
            last_error = e
        if landed.have < pinned.size:
            logger.info("%s: %d of %d bytes after try %d (%s); continuing", pinned.name, landed.have,
                        pinned.size, attempt, last_error or "the connection ended early")
    if landed.have < pinned.size:
        _check_cancelled(cancelled)   # a cancel that met a network error is still a cancel
        raise DownloadError(
            f"{pinned.name}: the download stopped at {landed.have} of {pinned.size} bytes "
            f"({last_error or 'the connection ended early'}); install again to continue from there")
    actual = landed.digest.hexdigest()
    if actual != pinned.sha256:
        part.unlink(missing_ok=True)
        raise ValueError(f"{pinned.name}: sha256 mismatch, expected {pinned.sha256}, got {actual}; "
                         "the download is not the file we pinned and was deleted")
    os.replace(part, dest)


# -- one engine's set -----------------------------------------------------------------------


class MusicModelSet:
    """One engine's model files as a download module (`DOWNLOAD_NAME`, `PURPOSE`,
    `CONSEQUENCE_IF_DECLINED`, `LICENCE`, `is_present`, `size_bytes`, `location`, `download`)."""

    # Its `download` reads the reporter's `cancelled()` and raises `DownloadCancelled`, keeping the .part.
    CANCELLABLE = True

    def __init__(self, *, engine: str, download_name: str, purpose: str, consequence: str,
                 licence: Dict[str, str], files: Sequence[PinnedFile], models_subdir: Tuple[str, ...],
                 name: Optional[str] = None):
        self.ENGINE = engine
        self.DOWNLOAD_NAME = download_name
        self._name = name
        self.PURPOSE = purpose
        self.CONSEQUENCE_IF_DECLINED = consequence
        self.LICENCE = dict(licence)
        self.FILES: Tuple[PinnedFile, ...] = tuple(files)
        self._models_subdir = models_subdir

    def __repr__(self) -> str:
        return f"<MusicModelSet {self.DOWNLOAD_NAME}>"

    # -- what people see ---------------------------------------------------------------

    @property
    def NAME(self) -> Optional[str]:
        return self._name

    def display_name_of(self, config: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """The name the consent dialog and the download notices show; `DOWNLOAD_NAME` stays the key
        (Mike's call, team chat 742, 2026-12-18). None: the key is shown."""
        return self.NAME

    def source_of(self, config: Optional[Dict[str, Any]] = None) -> str:
        """Where the files come from, as the dialog shows it: the repositories, in file order (the files
        themselves go as `missing_files`, with their sizes; Anti's point, team chat 750)."""
        return ", ".join(dict.fromkeys(f.repo for f in self.files(config)))

    def file_count(self, config: Optional[Dict[str, Any]] = None) -> int:
        """How many files this download is when whole."""
        return len(self.files(config))

    def missing_files(self, config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """`[{name, size_bytes}]` of the files not in place, in download order: what Download fetches."""
        return [{"name": f.name, "size_bytes": f.size} for f in self.missing(config)]

    # -- the folder --------------------------------------------------------------------

    def download_config(self, settings: Any) -> Dict[str, Any]:
        """`{"models_dir": ...}` as the engine reads it from `[music]` (its `read_config`)."""
        home = Path(settings.dpc_home_dir)
        if self.ENGINE == "yue2":
            from ..music.yue2 import read_config
        elif self.ENGINE == "vocal_separator":
            from ..music.vocal_separator import read_config
        else:
            from ..music.acestep import read_config
        return {"models_dir": str(read_config(settings.get, home).models_dir)}

    def models_dir(self, config: Optional[Dict[str, Any]] = None) -> Path:
        raw = (config or {}).get("models_dir")
        if raw:
            return Path(raw)
        return local_engine_pin_fetcher.current_dpc_home().joinpath("models", "music", *self._models_subdir)

    def _elsewhere(self, role: str, config: Optional[Dict[str, Any]] = None,
                   pinned: Optional[PinnedFile] = None) -> Sequence[str]:
        """The other places the engine reads `role`'s file from, beside the target: relative to the models folder, or
        absolute where the file is another engine's own (audio.cpp's YuE2 audio tokenizer reads yue2.cpp's copy of
        its two files, `yue2_cpp_copy_paths`, and `_present` hashes those against the pin)."""
        if self.ENGINE == "yue2":
            from ..music import yue2
            return {"backbone": tuple(yue2.BACKBONE_FILES["stock"]), "vae": tuple(yue2.VAE_FILES)}.get(role, ())
        if getattr(self, "FAMILY", None) == YUE2_AUDIO_TOKENIZER_FAMILY and pinned is not None:
            return tuple(str(p) for p in yue2_cpp_copy_paths(pinned, (config or {}).get("yue2_models_dir")))
        return ()

    # -- the reads ---------------------------------------------------------------------

    def _present(self, pinned: PinnedFile, folder: Path, config: Optional[Dict[str, Any]] = None) -> bool:
        if has_pinned_size(folder / pinned.target, pinned):
            return True
        for rel in self._elsewhere(pinned.role, config, pinned):
            if rel == pinned.target:
                continue
            if Path(rel).is_absolute():
                # Another engine's own copy: used in place, so only a file that is the pinned one counts.
                if _matches_pin(Path(rel), pinned):
                    return True
            elif (folder / rel).is_file():
                return True
        return False

    def files(self, config: Optional[Dict[str, Any]] = None) -> Tuple[PinnedFile, ...]:
        """The files this download brings: all of `FILES` (an audio.cpp package: the chosen precision's)."""
        return self.FILES

    def missing(self, config: Optional[Dict[str, Any]] = None) -> List[PinnedFile]:
        folder = self.models_dir(config)
        return [f for f in self.files(config) if not self._present(f, folder, config)]

    def is_present(self, config: Optional[Dict[str, Any]] = None) -> bool:
        return not self.missing(config)

    def size_bytes(self, config: Optional[Dict[str, Any]] = None) -> int:
        """The bytes still to fetch: the pinned sizes of the files not present, less what a .part of
        the same pin already holds (the dialog's size and the free-space check, Zcode #177, 1)."""
        folder = self.models_dir(config)
        left = 0
        for f in self.missing(config):
            part = _part_of(folder / f.target, f)
            try:
                have = part.stat().st_size if part.is_file() else 0
            except OSError:
                have = 0
            left += f.size - min(have, f.size)
        return left

    def location(self, config: Optional[Dict[str, Any]] = None) -> str:
        return str(self.models_dir(config))

    def drop_parts_of_present(self, config: Optional[Dict[str, Any]] = None,
                              missing: Optional[List[PinnedFile]] = None) -> None:
        """Remove the .part of every file already in place: it came another way, nothing
        continues it (Zcode #177, 4; #195, also when nothing is left to download)."""
        folder = self.models_dir(config)
        todo = self.missing(config) if missing is None else missing
        for pinned in self.files(config):
            if pinned not in todo:
                _drop_parts(folder / pinned.target)

    # -- the download ------------------------------------------------------------------

    def download(self, on_progress: Optional[Callable[[int, int], None]] = None,
                 config: Optional[Dict[str, Any]] = None) -> None:
        """Fetch every missing file, one bar across them; blocking, run it in a thread. A reporter with a
        `detail(bytes_done, total_bytes, **detail)` (`ModelDownloadService.progress_reporter`) also gets
        the file, its place among those fetched now and the stage (`fetch_file`)."""
        folder = self.models_dir(config)
        todo = self.missing(config)
        self.drop_parts_of_present(config, todo)
        total = sum(f.size for f in todo)
        detail = getattr(on_progress, "detail", None)
        cancelled = getattr(on_progress, "cancelled", None)   # the service's reporter; None elsewhere
        seen = [0]
        done = 0
        for index, pinned in enumerate(todo, 1):
            dest = folder / pinned.target
            logger.info("Fetching %s %s (%d bytes) into %s", pinned.repo, pinned.name, pinned.size, dest)

            def _report(got: int, base: int = done) -> None:
                seen[0] = base + got
                if on_progress:
                    on_progress(base + got, total)

            def _stage(name: str, pinned: PinnedFile = pinned, index: int = index, **extra: Any) -> None:
                if detail:
                    detail(seen[0], total, stage=name, file=pinned.name, file_index=index, file_count=len(todo),
                           **extra)

            fetch_file(pinned, dest, _report, stage=_stage, cancelled=cancelled)
            done += pinned.size
            seen[0] = done
        if on_progress and total:
            on_progress(total, total)


YUE2_MODELS = MusicModelSet(
    engine="yue2",
    download_name="yue2-models",
    name="YuE2 3B (Q8_0) for yue2.cpp",
    purpose="Making songs with yue2.cpp in the Music Player's Create panel (the YuE2 3B Q8 backbone and its VAE)",
    consequence="yue2.cpp stays not installed in the Create panel until its model files are downloaded.",
    licence={"key": "cc-by-nc-4.0",
             "url": f"https://huggingface.co/{YUE2_REPO}/blob/{YUE2_REVISION}/LICENSE",
             "note": "CC BY-NC 4.0: non-commercial use only"},
    files=YUE2_FILES,
    models_subdir=("yue2",),
)

ACESTEP_MODELS = MusicModelSet(
    engine="acestep",
    download_name="acestep-models",
    name="ACE-Step 1.5 for acestep.cpp",
    purpose=("Making songs with acestep.cpp in the Music Player's Create panel (the ACE-Step 1.5 4B LM, "
             "turbo DiT, text encoder and VAE)"),
    consequence="acestep.cpp stays not installed in the Create panel until its model files are downloaded.",
    licence={"key": "mit",
             "url": f"https://huggingface.co/{ACESTEP_REPO}/blob/{ACESTEP_REVISION}/LICENSE",
             "note": "MIT: commercial use allowed"},
    files=ACESTEP_FILES,
    models_subdir=("ace-step",),
)

VOCAL_SEPARATOR_MODELS = MusicModelSet(
    engine="vocal_separator",
    download_name="vocal-separator-models",
    name="Mel-Band RoFormer for audio-separator",
    purpose="Separating a track into vocal and accompaniment stems with Mel-Band RoFormer",
    consequence="Separate vocals stays not installed in the Music Player until the Mel-Band RoFormer checkpoint is downloaded.",
    licence={"key": "mit",
             "url": f"https://huggingface.co/{VOCAL_SEPARATOR_REPO}/blob/{VOCAL_SEPARATOR_REVISION}/README.md",
             "note": "MIT: commercial use allowed"},
    files=VOCAL_SEPARATOR_FILES,
    models_subdir=("vocal-separator",),
)



class AudioCppPackageSet(MusicModelSet):
    """One audio.cpp model package (ADR-058) as a download module: every precision audio.cpp offers is pinned
    (`PRECISIONS`), and the download brings the one `[music] <SETTING>` chooses, into `[music]
    audiocpp_models_dir` (`download_config`). `ENGINE` is the word `install_music_model_files` takes."""

    def __init__(self, *, engine: str, family: str, setting: str, default_precision: str,
                 precisions: Dict[str, PinnedFile], backbone: Optional[str] = None,
                 companions: Sequence[PinnedFile] = (), **kw: Any):
        super().__init__(engine=engine, files=tuple(precisions.values()) + tuple(companions), models_subdir=(), **kw)
        # Files every precision needs beside its own (`music/audiocpp.py` PackagePrecision.companions), by target.
        self.COMPANIONS: Dict[str, PinnedFile] = {f.target: f for f in companions}
        self.FAMILY = family
        # The YuE2 backbone a `yue2` package is (`music/audiocpp.py` YUE2_PRECISIONS); None for the others.
        self.BACKBONE = backbone
        self.SETTING = setting
        self.DEFAULT_PRECISION = default_precision
        self.PRECISIONS: Dict[str, PinnedFile] = dict(precisions)

    def precision_of(self, config: Optional[Dict[str, Any]] = None) -> str:
        chosen = (config or {}).get("precision")
        return chosen if chosen in self.PRECISIONS else self.DEFAULT_PRECISION

    def files(self, config: Optional[Dict[str, Any]] = None) -> Tuple[PinnedFile, ...]:
        return (self.PRECISIONS[self.precision_of(config)],) + tuple(self.COMPANIONS.values())

    @property
    def NAME(self) -> str:
        """The package's name, the one the audio.cpp engine gives it (`music/audiocpp.py` package_name)."""
        from ..music.audiocpp import package_name
        return package_name(self.FAMILY, self.BACKBONE)

    def display_name_of(self, config: Optional[Dict[str, Any]] = None) -> str:
        if len(self.PRECISIONS) == 1:   # one precision: nothing to tell apart (SheetSage2)
            return f"{self.NAME} for audio.cpp"
        return f"{self.NAME} ({self.precision_of(config).upper()}) for audio.cpp"

    def companions_size(self) -> int:
        """The bytes of the companion files, which every precision downloads too."""
        return sum(f.size for f in self.COMPANIONS.values())

    def download_config(self, settings: Any) -> Dict[str, Any]:
        """`{"models_dir", "precision"}` as the audio.cpp engine reads them (`music/audiocpp.py` `read_config`)."""
        from ..music.audiocpp import read_config
        config = read_config(settings.get, Path(settings.dpc_home_dir))
        if len(self.PRECISIONS) == 1:   # no `[music]` key chooses it
            out = {"models_dir": str(config.models_dir), "precision": next(iter(self.PRECISIONS))}
            if self.FAMILY == YUE2_AUDIO_TOKENIZER_FAMILY:
                out["yue2_models_dir"] = str(config.yue2_models_dir)   # where yue2.cpp's copies are looked for
            return out
        precision = {"mel_band_roformer": config.mel_band_roformer_precision,
                     "ace_music": config.ace_music_precision,
                     "ace_step": config.ace_step_precision,
                     "qwen3_asr": config.qwen3_asr_precision,
                     "gigaam_asr": config.gigaam_asr_precision,
                     "yue2": config.yue2_precision}.get(self.FAMILY, self.DEFAULT_PRECISION)   # never another family's
        return {"models_dir": str(config.models_dir), "precision": precision}

    def models_dir(self, config: Optional[Dict[str, Any]] = None) -> Path:
        raw = (config or {}).get("models_dir")
        if raw:
            return Path(raw)
        return local_engine_pin_fetcher.current_dpc_home().joinpath("models", "audio-cpp")

    def purpose_of(self, config: Optional[Dict[str, Any]] = None) -> str:
        """The dialog's purpose, naming the chosen precision, its size and its expected peak VRAM."""
        from ..music import audiocpp
        precision = self.precision_of(config)
        offered = audiocpp.precisions_of(self.FAMILY, self.BACKBONE)[precision]
        vram = (f"expected peak VRAM {offered.vram_mib / 1024:.2f} GiB ({offered.vram_note})" if offered.vram_mib
                else "expected peak VRAM unmeasured")
        if len(self.PRECISIONS) == 1:   # nothing else to choose in the engine settings
            return f"{self.PURPOSE} ({vram})"
        return f"{self.PURPOSE} ({vram}; another precision in the engine settings)"


AUDIOCPP_MEL_BAND_ROFORMER_MODELS = AudioCppPackageSet(
    engine="mel_band_roformer",
    family="mel_band_roformer",
    setting="audiocpp_mel_band_roformer_precision",
    default_precision="f16",
    precisions=MEL_BAND_ROFORMER_FILES,
    download_name="audiocpp-mel-band-roformer-models",
    purpose="Separating a track into vocal and accompaniment stems with Mel-Band RoFormer on audio.cpp",
    consequence=("Separate vocals stays on the Python venv, where it is installed, until the Mel-Band RoFormer "
                 "package for audio.cpp is downloaded."),
    licence={"key": "mit",
             "url": f"https://huggingface.co/{AUDIOCPP_GGUF_REPO}/blob/{AUDIOCPP_GGUF_REVISION}/README.md",
             "note": "MIT (the original weights, mlx-community/mel-roformer-mlx): commercial use allowed"},
)

AUDIOCPP_ACE_MUSIC_MODELS = AudioCppPackageSet(
    engine="acemusic",
    family="ace_music",
    setting="audiocpp_ace_music_precision",
    default_precision="q8_0",
    precisions=ACE_MUSIC_FILES,
    download_name="audiocpp-ace-music-models",
    purpose="Making new songs from text with ACE Music V1 Flash on audio.cpp",
    consequence="ACE Music V1 Flash stays not installed in the Create panel until its package is downloaded.",
    licence={"key": "ace-music-v1-flash-community",
             "url": f"https://huggingface.co/{ACE_MUSIC_REPO}/blob/{ACE_MUSIC_REVISION}/LICENSE",
             "note": ("ACE Music v1 Flash Community License Agreement (TimeDomain, Inc.; custom): use and sharing "
                      "allowed; a product others use must show a visible \"ACE Music\" link to acemusic.ai where "
                      "music is made or played (DPC shows it); commercial use is allowed until yearly revenue passes "
                      "USD 500,000, then a separate licence is needed, and a service whose main purpose is "
                      "generating music for others always needs one; no training other models on it or its "
                      "output")},
)

AUDIOCPP_ACE_STEP_MODELS = AudioCppPackageSet(
    engine="ace_step",
    family="ace_step",
    setting="audiocpp_ace_step_precision",
    default_precision="bf16",
    precisions=ACE_STEP_FILES,
    download_name="audiocpp-ace-step-models",
    purpose="Making songs, covers and region edits with ACE-Step 1.5 Turbo on audio.cpp instead of acestep.cpp",
    consequence="ACE-Step 1.5 keeps running on acestep.cpp until its audio.cpp package is downloaded.",
    licence={"key": "mit",
             "url": f"https://huggingface.co/{AUDIOCPP_GGUF_REPO}/blob/{AUDIOCPP_GGUF_REVISION}/README.md",
             "note": "MIT (the original weights, ACE-Step/Ace-Step1.5): commercial use allowed"},
)

_RS_FTW_NOTE = ("CC BY-NC-SA 4.0 (goldhub's finetune of YuE2 3B): non-commercial use only; what is shared from it "
                "is shared under the same licence")

AUDIOCPP_SHEETSAGE2_MODELS = AudioCppPackageSet(
    engine="sheetsage2",
    family="sheetsage2",
    setting="",
    default_precision="orig",
    precisions=SHEETSAGE2_FILES,
    download_name="audiocpp-sheetsage2-models",
    purpose="Reading a recording into a score with SheetSage2 on audio.cpp",
    consequence="SheetSage2 stays not installed on audio.cpp until its package is downloaded.",
    licence={"key": "cc-by-nc-4.0",
             "url": f"https://huggingface.co/{SHEETSAGE2_REPO}/blob/{SHEETSAGE2_REVISION}/README.md",
             "note": "CC BY-NC 4.0: non-commercial use only"},
)

QWEN3_ASR_REVISION_CARD = "7278e1e70fe206f11671096ffdd38061171dd6e5"   # Qwen/Qwen3-ASR-1.7B at the day it was read

AUDIOCPP_QWEN3_ASR_MODELS = AudioCppPackageSet(
    engine="qwen3_asr",
    family="qwen3_asr",
    setting="audiocpp_qwen3_asr_precision",
    default_precision="q8_0",
    precisions=QWEN3_ASR_FILES,
    download_name="audiocpp-qwen3-asr-models",
    purpose="Recognising speech and sung words with Qwen3-ASR 1.7B on audio.cpp",
    consequence="Qwen3-ASR 1.7B stays not installed on audio.cpp until its package is downloaded.",
    licence={"key": "apache-2.0",
             "url": f"https://huggingface.co/Qwen/Qwen3-ASR-1.7B/blob/{QWEN3_ASR_REVISION_CARD}/README.md",
             "note": "Apache-2.0 (the original weights, Qwen/Qwen3-ASR-1.7B): commercial use allowed"},
)

AUDIOCPP_GIGAAM_ASR_MODELS = AudioCppPackageSet(
    engine="gigaam_asr",
    family="gigaam_asr",
    setting="audiocpp_gigaam_asr_precision",
    default_precision="f16",
    precisions=GIGAAM_ASR_FILES,
    download_name="audiocpp-gigaam-asr-models",
    purpose="Recognising speech and sung words with GigaAM v4 on audio.cpp",
    consequence="GigaAM v4 stays not installed on audio.cpp until its package is downloaded.",
    licence={"key": "mit",
             "url": f"https://huggingface.co/{GIGAAM_ASR_REPO}/blob/{GIGAAM_ASR_REVISION}/README.md",
             "note": "MIT (the original weights, ai-sage/GigaAM-v4): commercial use allowed"},
)

AUDIOCPP_GIGAAM_VAD_MODELS = AudioCppPackageSet(
    engine="gigaam_vad",
    family="gigaam_vad",
    setting="",
    default_precision="f32",
    precisions=GIGAAM_VAD_FILES,
    download_name="audiocpp-gigaam-vad-models",
    purpose=("Finding where speech is in a recording with GigaAM VAD on audio.cpp, so the silent parts are not "
             "transcribed"),
    consequence="GigaAM VAD stays not installed on audio.cpp until its package is downloaded.",
    licence={"key": "mit",
             "url": f"https://huggingface.co/{GIGAAM_ASR_REPO}/blob/{GIGAAM_ASR_REVISION}/README.md",
             "note": "MIT (the original weights, ai-sage/GigaAM-v4): commercial use allowed"},
)

AUDIOCPP_ROSVOT_MODELS = AudioCppPackageSet(
    engine="rosvot",
    family="rosvot",
    setting="",
    default_precision="f32",
    precisions=ROSVOT_FILES,
    download_name="audiocpp-rosvot-models",
    purpose="Reading the sung notes of a vocal line with ROSVOT on audio.cpp, for a cover's melody",
    consequence="ROSVOT stays not installed on audio.cpp until its package is downloaded.",
    licence={"key": "apache-2.0+mit",
             "url": f"https://huggingface.co/{ROSVOT_REPO}/blob/{ROSVOT_REVISION}/README.md",
             "note": ("Apache-2.0 for the distributed checkpoints (the repository declares it), MIT for the ROSVOT and "
                      "RWBD code (Copyright (c) 2024 Ruiqi Li); the package embeds RMVPE weights under Apache-2.0 "
                      "(audio.cpp docs/model_licenses.md, tests/rosvot/NOTICE): commercial use allowed, keep the notices")},
)

AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS = AudioCppPackageSet(
    engine="whisper_large_v3_turbo",
    family="whisper_large_v3_turbo",
    setting="",
    default_precision="q8_0",
    precisions=WHISPER_LARGE_V3_TURBO_FILES,
    download_name="audiocpp-whisper-large-v3-turbo-models",
    purpose="Hearing voice messages and transcribing audio with Whisper large-v3-turbo on audio.cpp",
    consequence=("Voice messages and transcription stay on the transformers Whisper until its package is "
                 "downloaded."),
    licence={"key": "mit",
             "url": f"https://huggingface.co/{WHISPER_REPO}/blob/{WHISPER_REVISION}/LICENSE",
             "note": "MIT (the original weights, openai/whisper-large-v3-turbo): commercial use allowed"},
)

AUDIOCPP_YUE2_AUDIO_TOKENIZER_MODELS = AudioCppPackageSet(
    engine="yue2_audio_tokenizer",
    family="yue2_audio_tokenizer",
    setting="",
    default_precision="q8_0",
    precisions=YUE2_AUDIO_TOKENIZER_FILES,
    companions=YUE2_AUDIO_TOKENIZER_COMPANION_FILES,
    download_name="audiocpp-yue2-audio-tokenizer-models",
    purpose=("Turning a section of a track into the codes a same-style song opens on, with YuE2's audio tokenizer "
             "(a head on MERT) on audio.cpp"),
    consequence="Same style on YuE2 keeps running on yue2.cpp until the audio tokenizer package for audio.cpp is downloaded.",
    licence={"key": "cc-by-nc-4.0",
             "url": f"https://huggingface.co/{YUE2_REPO}/blob/{YUE2_REVISION}/LICENSE",
             "note": ("CC BY-NC 4.0: non-commercial use only (Mothersuperior's realaudio tokenizer v4 head and "
                      "m-a-p/MERT-v2-FullSong, in yue2.cpp's GGUF conversion)")},
)

AUDIOCPP_MUSIC_FLAMINGO_2601_MODELS = AudioCppPackageSet(
    engine="music_flamingo_2601",
    family="music_flamingo_2601",
    setting="",
    default_precision="q8_0",
    precisions=MUSIC_FLAMINGO_2601_FILES,
    download_name="audiocpp-music-flamingo-2601-models",
    purpose=("Describing a track's style, instruments, tempo and mood with Music Flamingo 2601 on audio.cpp, for Describe "
             "source and same style"),
    consequence=("Describe source and same style keep describing with the llama-server alias, where one is set up, "
                 "until its package is downloaded."),
    licence={"key": "nvidia-oneway-noncommercial",
             "url": (f"https://huggingface.co/{MUSIC_FLAMINGO_CARD_REPO}/blob/{MUSIC_FLAMINGO_CARD_REVISION}/"
                     "README.md"),
             "note": ("NVIDIA OneWay Noncommercial License (the original weights, nvidia/music-flamingo-2601-hf): "
                      "non-commercial research use only; the model card adds that parts of its dataset generation "
                      "are subject to the Qwen Research License and OpenAI's Terms of Use")},
)

AUDIOCPP_YUE2_RS_FTW_V2_MODELS = AudioCppPackageSet(
    engine="yue2-rs-ftw-4.6b-v2",
    family="yue2",
    backbone="rs-ftw-4.6b-v2",
    setting="audiocpp_yue2_precision",
    default_precision="q8_0",
    precisions=YUE2_RS_FTW_V2_FILES,
    download_name="audiocpp-yue2-rs-ftw-4.6b-v2-models",
    purpose="Making songs with YuE2 RS-FTW 4.6B v2 on audio.cpp (backbone rs-ftw-4.6b-v2)",
    consequence="The YuE2 backbone rs-ftw-4.6b-v2 stays not installed in the Create panel until its package is downloaded.",
    licence={"key": "cc-by-nc-sa-4.0",
             "url": f"https://huggingface.co/{RS_FTW_V2_REPO}/blob/{RS_FTW_V2_REVISION}/LICENSE",
             "note": _RS_FTW_NOTE},
)

AUDIOCPP_YUE2_RS_FTW_V1_MODELS = AudioCppPackageSet(
    engine="yue2-rs-ftw-4.6b",
    family="yue2",
    backbone="rs-ftw-4.6b",
    setting="audiocpp_yue2_precision",
    default_precision="q8_0",
    precisions=YUE2_RS_FTW_V1_FILES,
    download_name="audiocpp-yue2-rs-ftw-4.6b-models",
    purpose="Making songs with YuE2 RS-FTW 4.6B on audio.cpp (backbone rs-ftw-4.6b)",
    consequence="The YuE2 backbone rs-ftw-4.6b stays not installed in the Create panel until its package is downloaded.",
    licence={"key": "cc-by-nc-sa-4.0",
             "url": f"https://huggingface.co/{RS_FTW_V1_REPO}/blob/{RS_FTW_V1_REVISION}/LICENSE",
             "note": _RS_FTW_NOTE},
)

AUDIOCPP_YUE2_STOCK_MODELS = AudioCppPackageSet(
    engine="yue2-stock",
    family="yue2",
    backbone="stock",
    setting="audiocpp_yue2_precision",
    default_precision="q8_0",
    precisions=YUE2_STOCK_FILES,
    companions=YUE2_STOCK_COMPANION_FILES,
    download_name="audiocpp-yue2-stock-models",
    purpose="Making songs with YuE2 3B on audio.cpp (backbone stock) instead of yue2.cpp",
    consequence="The YuE2 backbone stock keeps running on yue2.cpp until its audio.cpp package is downloaded.",
    licence={"key": "cc-by-nc-4.0",
             "url": f"https://huggingface.co/{YUE2_GGUF_REPO}/blob/{YUE2_GGUF_REVISION}/README.md",
             "note": "CC BY-NC 4.0: non-commercial use only"},
)

SETS: Dict[str, MusicModelSet] = {
    "yue2": YUE2_MODELS,
    "acestep": ACESTEP_MODELS,
    "vocal_separator": VOCAL_SEPARATOR_MODELS,
    "mel_band_roformer": AUDIOCPP_MEL_BAND_ROFORMER_MODELS,
    "acemusic": AUDIOCPP_ACE_MUSIC_MODELS,
    "ace_step": AUDIOCPP_ACE_STEP_MODELS,
    "sheetsage2": AUDIOCPP_SHEETSAGE2_MODELS,
    "qwen3_asr": AUDIOCPP_QWEN3_ASR_MODELS,
    "gigaam_asr": AUDIOCPP_GIGAAM_ASR_MODELS,
    "gigaam_vad": AUDIOCPP_GIGAAM_VAD_MODELS,
    "rosvot": AUDIOCPP_ROSVOT_MODELS,
    "whisper_large_v3_turbo": AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS,
    "yue2_audio_tokenizer": AUDIOCPP_YUE2_AUDIO_TOKENIZER_MODELS,
    "music_flamingo_2601": AUDIOCPP_MUSIC_FLAMINGO_2601_MODELS,
    "yue2-rs-ftw-4.6b-v2": AUDIOCPP_YUE2_RS_FTW_V2_MODELS,
    "yue2-rs-ftw-4.6b": AUDIOCPP_YUE2_RS_FTW_V1_MODELS,
    "yue2-stock": AUDIOCPP_YUE2_STOCK_MODELS,
}

# The audio.cpp packages by the word `install_music_model_files` takes, and by audio.cpp's family.
AUDIOCPP_PACKAGE_SETS: Dict[str, AudioCppPackageSet] = {
    "mel_band_roformer": AUDIOCPP_MEL_BAND_ROFORMER_MODELS,
    "acemusic": AUDIOCPP_ACE_MUSIC_MODELS,
    "ace_step": AUDIOCPP_ACE_STEP_MODELS,
    "sheetsage2": AUDIOCPP_SHEETSAGE2_MODELS,
    "qwen3_asr": AUDIOCPP_QWEN3_ASR_MODELS,
    "gigaam_asr": AUDIOCPP_GIGAAM_ASR_MODELS,
    "gigaam_vad": AUDIOCPP_GIGAAM_VAD_MODELS,
    "rosvot": AUDIOCPP_ROSVOT_MODELS,
    "whisper_large_v3_turbo": AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS,
    "yue2_audio_tokenizer": AUDIOCPP_YUE2_AUDIO_TOKENIZER_MODELS,
    "music_flamingo_2601": AUDIOCPP_MUSIC_FLAMINGO_2601_MODELS,
    "yue2-rs-ftw-4.6b-v2": AUDIOCPP_YUE2_RS_FTW_V2_MODELS,
    "yue2-rs-ftw-4.6b": AUDIOCPP_YUE2_RS_FTW_V1_MODELS,
    "yue2-stock": AUDIOCPP_YUE2_STOCK_MODELS,
}


def for_engine(engine: str) -> MusicModelSet:
    """The model set of `yue2`, `acestep`, `vocal_separator`, or of an audio.cpp package: `mel_band_roformer`,
    `acemusic`, `yue2-rs-ftw-4.6b-v2`, `yue2-rs-ftw-4.6b`, `yue2-stock`; KeyError for anything else."""
    return SETS[engine]


def for_package(family: str, backbone: Optional[str] = None) -> AudioCppPackageSet:
    """The audio.cpp package set of family `mel_band_roformer` or `ace_music`, or of family `yue2` with its
    `backbone`; KeyError for anything else."""
    for models in AUDIOCPP_PACKAGE_SETS.values():
        if models.FAMILY == family and models.BACKBONE == backbone:
            return models
    raise KeyError(f"{family} {backbone or ''}".strip())
