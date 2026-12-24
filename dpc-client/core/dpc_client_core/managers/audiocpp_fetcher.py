"""
Audio.cpp Fetcher — DPC's own pinned audio.cpp server, downloaded after consent.

ADR-058: DPC's audio models run on audio.cpp's `audiocpp_server`, from a build DPC publishes
itself until upstream carries its changes (the fork `mikhashev/audio.cpp`). The pin is a tag and,
per platform, the archives with their sha256 and size, both taken from the GitHub release API
(the sha256 is the `SHA256SUMS` line too). It installs into
`<DPC home>/bin/audio.cpp/<tag>/<platform>/`, beside the llama.cpp and Strata pins, through the
steps they share (`local_engine_pin_fetcher`): hashed as it lands, unpacked in a staging folder,
swapped in whole, marked by `.dpc-pin.json`. The download can be cancelled, and the next one continues.

Nothing here runs by itself: the owner presses Download in the Music Player's engine settings and
confirms (`model_download_service.py`); a start only refuses while the pin is missing.
`[music] audiocpp_binary` is an override that always wins and that DPC never replaces
(`music/audiocpp.py` `read_config`).
"""

import functools
import logging
import os
import platform as _platform
import shutil
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import local_engine_pin_fetcher as _base
from .local_engine_pin_fetcher import DPC_HOME, _is_pin, bytes_left, install_resumable

logger = logging.getLogger(__name__)

AUDIOCPP_RELEASE_TAG = "v0.9.8-dpc.1"
AUDIOCPP_RELEASE_BASE = "https://github.com/mikhashev/audio.cpp/releases/download"
_INSTALL_LOCK = threading.Lock()

WINDOWS_X64 = "windows-x64-cuda13.3"
MACOS_ARM64 = "macos-arm64-metal"
MACOS_X64 = "macos-x64-cpu"
LINUX_X64 = "ubuntu-x64-vulkan-portable"

# One key per machine DPC serves: the release's own name for the build. The choice never depends on
# whether a card is seen, so a card added or hidden does not make an installed pin "missing";
# `server_backend` decides that at each start instead.
#
# - Windows x64: the CUDA 13.3 build and its runtime (`cudart`). The server imports `cufft64_12.dll`
#   from `cudart`, so it needs both archives even to run on the CPU. The CUDA backend is a library of
#   its own (`ggml-cuda.dll`) beside CPU libraries for every instruction set, and nothing imports the
#   NVIDIA driver, so the same install serves a machine with no NVIDIA card. GPUs: RTX 20 and newer.
# - macOS arm64: Metal. Cross-built and never run on a real Apple Silicon Mac (the release says so).
# - macOS x64: CPU only, built with the instruction set of the machine that built it.
# - Linux x64: the portable Vulkan build. The release has no general CUDA server for Linux:
#   `cuda12.8-colab` needs NCCL and the CUDA 12.8 runtime at /usr/local/cuda (its RPATH), does not
#   start without an NVIDIA driver, and the release's `cudart` archive has no NCCL. The Vulkan build
#   runs on an NVIDIA card through its driver's Vulkan, and on the CPU anywhere (one CPU library per
#   instruction set; the builds not called "portable" carry the build machine's). Vulkan is slower
#   than CUDA and DPC has not run its models on it. It needs glibc 2.38 (`LINUX_GLIBC`).
PLATFORM_ASSETS: Dict[str, List[Dict[str, Any]]] = {
    WINDOWS_X64: [
        {
            "name": f"audio-{AUDIOCPP_RELEASE_TAG}-bin-windows-x64-cuda13.3.zip",
            "sha256": "f177b6eba48e1a8a72844dd1510c266ce551fb771e952878b9449d1a765710a5",
            "size": 288_587_340,
        },
        {
            "name": f"audio-{AUDIOCPP_RELEASE_TAG}-cudart-windows-x64-cuda13.3.zip",
            "sha256": "822f9a0a784d5be1701d9d6a6bfa1ba33f9e1b0989fbc04bfcfa56f1e9195a65",
            "size": 575_457_454,
        },
    ],
    MACOS_ARM64: [
        {
            "name": f"audio-{AUDIOCPP_RELEASE_TAG}-bin-macos-arm64-metal.tar.gz",
            "sha256": "739de057f60c54811112bc64ecd97073fd4a59df1fe9e8cbef12eaef9faa0480",
            "size": 46_384_642,
        },
    ],
    MACOS_X64: [
        {
            "name": f"audio-{AUDIOCPP_RELEASE_TAG}-bin-macos-x64-cpu.tar.gz",
            "sha256": "2f803925a860a9803b527adf9b121548e731d1a02171643e1256e6bde9b994dd",
            "size": 49_277_729,
        },
    ],
    LINUX_X64: [
        {
            "name": f"audio-{AUDIOCPP_RELEASE_TAG}-bin-ubuntu-x64-vulkan-portable.tar.gz",
            "sha256": "06675d9365fdfe8b9a26ea7f75e009c09d69069d3dacacd52ffd0a54b8c2c7f5",
            "size": 94_819_792,
        },
    ],
}

# Bytes the pin occupies once unpacked: the file sizes inside the sha256-verified archives, summed.
# Re-measure on every pin move.
INSTALLED_BYTES: Dict[str, int] = {
    WINDOWS_X64: 1_131_725_820,
    MACOS_ARM64: 120_668_538,
    MACOS_X64: 132_970_850,
    LINUX_X64: 247_295_434,
}
INSTALLED_BYTES_MEASURED_ON = "2026-12-22"

# What the Windows build's CUDA backend needs, moved with the tag: the oldest compute capability the
# fork's release.yml builds it for (7.5, the RTX 20 series) and the oldest driver branch NVIDIA lists
# for CUDA 13.
CUDA_COMPUTE_CAPABILITY = (7, 5)
CUDA_DRIVER = 580

# The newest glibc symbol the Linux build asks for (Ubuntu 24.04, Debian 13, Fedora 39 have it).
LINUX_GLIBC = (2, 38)


def _build_for_this_machine() -> Optional[str]:
    machine = _platform.machine().lower()
    x64, arm64 = machine in ("amd64", "x86_64"), machine in ("arm64", "aarch64")
    if sys.platform == "win32":
        return WINDOWS_X64 if x64 else None
    if sys.platform == "darwin":
        return MACOS_ARM64 if arm64 else MACOS_X64 if x64 else None
    if sys.platform.startswith("linux"):
        return LINUX_X64 if x64 else None
    return None


def _glibc() -> Optional[tuple]:
    """This system's glibc as `(major, minor)`; None when it has none (musl) or does not say."""
    try:
        name, version = (os.confstr("CS_GNU_LIBC_VERSION") or "").split()
        major, minor = version.split(".")[:2]
        return (int(major), int(minor)) if name == "glibc" else None
    except (AttributeError, OSError, ValueError):
        return None


def platform_problem() -> Optional[str]:
    """Why DPC's build does not run on this machine, for a person to read; None when it does."""
    build = _build_for_this_machine()
    if build is None:
        return (f"DPC publishes no audio.cpp server for this machine ({sys.platform} {_platform.machine()}): "
                "there are builds for Windows x64, macOS (Apple Silicon and Intel) and Linux x64")
    if build == LINUX_X64:
        have = _glibc()
        if have is None or have < LINUX_GLIBC:
            return (f"DPC's audio.cpp server for Linux needs glibc {'.'.join(map(str, LINUX_GLIBC))} or newer "
                    f"(Ubuntu 24.04, Debian 13, Fedora 39); this system has "
                    f"{'glibc ' + '.'.join(map(str, have)) if have else 'none that DPC can read'}")
    return None


def platform_tag() -> str:
    """The pin's build for this machine; ValueError with the reason when there is none."""
    problem = platform_problem()
    if problem:
        raise ValueError(problem)
    return str(_build_for_this_machine())


def card_seen() -> bool:
    """Whether an NVIDIA card may be here, by the rule Whisper's `device: auto` uses: hidden by
    `CUDA_VISIBLE_DEVICES`, or no `nvidia-smi` on the PATH, is no. torch is never asked."""
    if os.environ.get("CUDA_VISIBLE_DEVICES") in ("-1", ""):
        return False
    return shutil.which("nvidia-smi") is not None


def _nvidia_cards() -> List[tuple]:
    """`(driver, compute capability)` of each NVIDIA card as `nvidia-smi` prints them; [] when it does not say.
    The oldest drivers do not know `compute_cap` and refuse the whole query: they are asked for the driver
    alone, and the capability is empty."""
    try:
        from ..music.identity import default_runner   # imported at the call: music imports this module
        for fields in ("driver_version,compute_cap", "driver_version"):
            done = default_runner(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader"], timeout=5.0)
            if done.returncode != 0:
                continue
            text = done.stdout.decode("utf-8", "replace") if isinstance(done.stdout, bytes) else (done.stdout or "")
            rows = [[part.strip() for part in line.split(",")] for line in text.splitlines() if line.strip()]
            return [(row[0], row[1] if len(row) > 1 else "") for row in rows]
        return []
    except Exception as exc:
        logger.info("audio.cpp: nvidia-smi did not say which card is here: %s", type(exc).__name__)
        return []


def _too_old_for_cuda(cards: List[tuple]) -> Optional[str]:
    """Why none of `cards` can run the pinned build's CUDA backend; None when one can, or when an
    answer cannot be read (the start is then tried on the card, as with no answer at all)."""
    seen = []
    for driver, capability in cards:
        try:
            if int(driver.split(".")[0]) < CUDA_DRIVER:
                seen.append(f"driver {driver}")
                continue
            major, minor = (int(part) for part in capability.split("."))
        except ValueError:
            return None
        if (major, minor) >= CUDA_COMPUTE_CAPABILITY:
            return None
        seen.append(f"driver {driver}, compute capability {capability}")
    if not seen:
        return None
    return (f"its CUDA backend needs an RTX 20 series card or newer and NVIDIA driver {CUDA_DRIVER} or newer; "
            f"here: {'; '.join(seen)}")


@functools.lru_cache(maxsize=1)
def cuda_problem() -> Optional[str]:
    """Why the pinned build cannot use the NVIDIA card seen here, said once in the log; None when it can.
    Asked of `nvidia-smi` once per process: a driver changes with a restart of the machine."""
    problem = _too_old_for_cuda(_nvidia_cards())
    if problem:
        logger.warning("audio.cpp runs on the CPU: %s", problem)
    return problem


def server_backend(card: bool) -> Optional[str]:
    """The `--backend` the pinned build is started with, `card` saying whether an NVIDIA card may be
    here. None passes none: the server's own default, cuda, which only the Windows build has; a card or
    driver too old for it (`cuda_problem`) runs on the CPU."""
    build = _build_for_this_machine()
    if build == MACOS_ARM64:
        return "metal"
    if build == LINUX_X64:
        return "vulkan" if card else "cpu"
    if build == WINDOWS_X64 and card and not cuda_problem():
        return None
    return "cpu"


def server_binary_name() -> str:
    return "audiocpp_server.exe" if sys.platform == "win32" else "audiocpp_server"


def pins_dir(home: Optional[Path] = None) -> Path:
    """The folder every audio.cpp pin lives in: <DPC home>/bin/audio.cpp/."""
    if home is None:
        from dpc_protocol.paths import resolve_module_home
        home = resolve_module_home(DPC_HOME, _base._INITIAL_DPC_HOME)
    return Path(home) / "bin" / "audio.cpp"


def install_root(home: Optional[Path] = None) -> Path:
    """Where the pin lives: <DPC home>/bin/audio.cpp/<tag>/<platform>/. A machine with no build gets
    a folder named after it, where nothing is ever installed, so that reading the settings never fails."""
    build = _build_for_this_machine() or f"{sys.platform}-{_platform.machine().lower() or 'unknown'}"
    return pins_dir(home) / AUDIOCPP_RELEASE_TAG / build


def is_installed(root: Path) -> bool:
    """`root` holds this pin: its marker names this tag and this platform's folder, and the server is there."""
    root = Path(root)
    return (root.parent.name == AUDIOCPP_RELEASE_TAG and _is_pin(root)
            and (root / server_binary_name()).is_file())


def _release_url() -> str:
    return f"{AUDIOCPP_RELEASE_BASE}/{AUDIOCPP_RELEASE_TAG}"


def install_pin(progress: Optional[Callable[[int, int], None]] = None) -> Path:
    """Fetch and install the pinned release, one install at a time. A cancelled or dropped download keeps
    what arrived for the next one; no other half state is left behind."""
    with _INSTALL_LOCK:
        plat = platform_tag()
        root = install_root()
        binary = root / server_binary_name()
        if is_installed(root):
            return binary
        assets = PLATFORM_ASSETS[plat]

        def _check(staging: Path) -> None:
            server = staging / server_binary_name()
            if not server.is_file():
                raise ValueError(f"the {plat} archives of audio.cpp {AUDIOCPP_RELEASE_TAG} contain no "
                                 f"{server_binary_name()}")
            if os.name != "nt":
                server.chmod(server.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        install_resumable(
            root,
            assets,
            _release_url(),
            {
                "tag": AUDIOCPP_RELEASE_TAG,
                "platform": plat,
                "assets": {a["name"]: a["sha256"] for a in assets},
            },
            check=_check,
            progress=progress,
        )
        # What a cancelled download of an earlier pin kept: no download continues it.
        for left in pins_dir().glob("*/*.download"):
            shutil.rmtree(left, ignore_errors=True)
        return binary


# --- the pin as a download the owner consents to -----------------------------
# As `llama_server_fetcher`: `ModelDownloadService` offers and runs it through the
# `model_download_*` flow.

DOWNLOAD_NAME = "audio.cpp"
# Its `download` reads the reporter's `cancelled()` and raises `DownloadCancelled`, keeping what arrived.
CANCELLABLE = True
# Read by the dialog as "Needed for: ….".
PURPOSE = ("making songs, separating vocals from music, writing down lyrics, describing music, and turning voice "
           "messages into text. audio.cpp is the program that runs the models for all of these on this computer. "
           "It is downloaded once; each model is a separate download"
           + (f". It is fast on an NVIDIA RTX 20 series card or newer with driver {CUDA_DRIVER} or newer; "
              "without one it runs on the processor, which is much slower" if sys.platform == "win32" else ""))
CONSEQUENCE_IF_DECLINED = (
    "Without it the music models that run on audio.cpp stay unavailable, and this computer does not turn voice "
    "messages into text itself; a cloud or a peer's voice provider still works."
)
LICENCE = {
    "key": "apache-2.0",
    "url": f"https://github.com/mikhashev/audio.cpp/blob/{AUDIOCPP_RELEASE_TAG}/LICENSE",
    "note": "Apache License 2.0; the Windows download also carries NVIDIA's CUDA runtime libraries, "
            "under NVIDIA's CUDA Toolkit licence",
}


def display_name_of() -> str:
    """The name the consent dialog and the download notices show."""
    return f"audio.cpp server {AUDIOCPP_RELEASE_TAG}"


def purpose_of() -> str:
    """What the dialog says it is needed for, whoever asked: the caller's own word names one use of several."""
    return PURPOSE


def source_of() -> str:
    """Where the archives come from, as the dialog shows it."""
    return "github.com/mikhashev/audio.cpp"


def is_present() -> bool:
    """The pin is installed (a configured `[music] audiocpp_binary` is not the pin)."""
    return is_installed(install_root())


def size_bytes() -> int:
    """What is still to fetch: this platform's archives, less what a cancelled or dropped download kept."""
    return bytes_left(install_root(), PLATFORM_ASSETS[platform_tag()], _release_url())


def installed_bytes() -> Optional[int]:
    """Measured: see `INSTALLED_BYTES`."""
    return INSTALLED_BYTES.get(platform_tag())


def location() -> str:
    return str(install_root())


def download(on_progress: Optional[Callable[[int, int], None]] = None) -> str:
    """Install the pin; blocking, run it in a thread. Returns the server's path."""
    return str(install_pin(on_progress))
