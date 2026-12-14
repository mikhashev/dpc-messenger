"""Waveform peaks of a library track, for the player's waveform view.

The webview never decodes audio (WebKitGTK cannot be relied on for it): ffmpeg decodes the
track to mono, low-rate 16-bit PCM through a pipe and this module reduces it to `n`
buckets of `[min, max]`, each in -1..1.

**The command line** is `ffmpeg -nostdin -hide_banner -loglevel error -i <file> -map 0:a:0
-vn -ac 1 -ar 8000 -f s16le -`. 8 kHz is far above what 2000 buckets of a few minutes need;
a 10 minute track is 9.6 MB of PCM in memory for the length of the run.

**The cache** is `<DPC home>/music/peaks/<content_hash>.json`, keyed by the library entry's
content hash so it survives a rename or a relink::

    {"version": 1, "n": 2000, "duration_s": 183.4, "sample_rate_used": 8000,
     "peaks": [[-0.31, 0.29], ...]}

The core always computes and caches ONE canonical bucket count (`DEFAULT_BUCKETS`). A
request for another `n` is served by resampling the cached canonical peaks (max-pooling
down; asking for more buckets than the canonical gives the canonical array, no invented
detail), so the now-playing card and the A/B review never make a second ffmpeg run for the
same track. The file is written atomically (temp file, then `os.replace`) and read back only
when its version and bucket count are the canonical ones; anything else is recomputed. An entry whose
hash is not known yet is computed but not cached.

**The fine level**, for a zoomed waveform: the same decode also writes
`<content_hash>.fine.bin`, `[min, max]` per 5 ms (`FINE_RATE` buckets a second) as signed
bytes after a one-line JSON header. A request with `start_s`/`end_s` is served from it
(`get_peak_window`): the window's buckets, max-pooled down to `n`. 2000 canonical buckets are
0.12 s each on a 4 minute track, too coarse for a beat; the fine file of that track is 96 KB.

Work is bounded: one ffmpeg at a time (a process-wide lock) with a timeout.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import threading
from array import array
from pathlib import Path
from typing import Any, Dict, List, Optional

from .identity import MediaTools
from .store import music_dir_of

PEAKS_VERSION = 1
PEAKS_DIR_NAME = "peaks"
SAMPLE_RATE = 8000
DEFAULT_BUCKETS = 2000
MIN_BUCKETS = 50
MAX_BUCKETS = 8000
PEAKS_TIMEOUT_S = 120.0
FINE_VERSION = 1
FINE_RATE = 200  # buckets a second: 40 samples at 8 kHz, 5 ms

_lock = threading.Lock()
_SAFE_HASH = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class PeaksError(Exception):
    """The peaks could not be made; `code` is `no_file`, `no_ffmpeg`, `decode_failed`,
    `timeout` or `invalid_params`."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def clamp_buckets(n: Any) -> int:
    if n is None:
        return DEFAULT_BUCKETS
    if isinstance(n, bool) or not isinstance(n, int):
        raise PeaksError("invalid_params", "n must be an integer")
    return max(MIN_BUCKETS, min(MAX_BUCKETS, n))


def reduce_pcm(samples: "array", n: int) -> List[List[float]]:
    """`n` buckets of `[min, max]` (each -1..1, 3 decimals) from signed 16-bit samples.
    Buckets split the samples evenly; fewer samples than buckets give fewer buckets."""
    total = len(samples)
    if total == 0:
        return []
    n = min(n, total)
    out: List[List[float]] = []
    for i in range(n):
        lo, hi = i * total // n, (i + 1) * total // n
        chunk = samples[lo:hi]
        out.append([round(min(chunk) / 32768.0, 3), round(max(chunk) / 32767.0, 3)])
    return out


def resample_peaks(peaks: List[List[float]], n: int) -> List[List[float]]:
    """`peaks` max-pooled down to `n` buckets (min of the mins, max of the maxes). When `n`
    is not smaller than the count, the peaks come back as they are: no detail is invented."""
    total = len(peaks)
    if n >= total:
        return [list(p) for p in peaks]
    out: List[List[float]] = []
    for i in range(n):
        chunk = peaks[i * total // n:(i + 1) * total // n]
        out.append([min(p[0] for p in chunk), max(p[1] for p in chunk)])
    return out


def _serve(doc: Dict[str, Any], n: int, cached: bool) -> Dict[str, Any]:
    peaks = resample_peaks(doc["peaks"], n)
    return {**doc, "peaks": peaks, "n": len(peaks), "cached": cached}


def _decode(path: Path, tools: MediaTools, rate: int = SAMPLE_RATE, max_s: Optional[float] = None) -> "array":
    """Mono signed 16-bit samples at `rate`, the first `max_s` seconds when given."""
    limit = ["-t", str(max_s)] if max_s else []
    cmd = [tools.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path),
           "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(rate), *limit, "-f", "s16le", "-"]
    try:
        result = tools.runner(cmd, timeout=PEAKS_TIMEOUT_S)
    except Exception as exc:
        if exc.__class__.__name__ == "TimeoutExpired":
            raise PeaksError("timeout", f"decoding {path.name} took longer than {int(PEAKS_TIMEOUT_S)} s")
        raise PeaksError("decode_failed", f"ffmpeg could not be run: {exc}")
    if result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
        raise PeaksError("decode_failed", f"ffmpeg could not decode {path.name} (rc {result.returncode}): {err}")
    data = result.stdout or b""
    data = data[: len(data) - (len(data) % 2)]
    samples = array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def reduce_fine(samples: "array") -> bytes:
    """`[min, max]` per `SAMPLE_RATE // FINE_RATE` samples as interleaved signed bytes (-127..127)."""
    step = SAMPLE_RATE // FINE_RATE
    out = array("b")
    for lo in range(0, len(samples), step):
        chunk = samples[lo:lo + step]
        out.append(max(-127, round(min(chunk) * 127 / 32768)))
        out.append(min(127, round(max(chunk) * 127 / 32767)))
    return out.tobytes()


def cache_path(dpc_home_dir: Path, content_hash: str) -> Path:
    """`<hash>.json`; the hash's `kind:hex` colon becomes `-` (a colon is not a Windows file name)."""
    return music_dir_of(dpc_home_dir) / PEAKS_DIR_NAME / f"{content_hash.replace(':', '-')}.json"


def fine_cache_path(dpc_home_dir: Path, content_hash: str) -> Path:
    return cache_path(dpc_home_dir, content_hash).with_suffix(".fine.bin")


def write_atomic_bytes(path: Path, data: bytes) -> None:
    """Temp file in the same folder, then `os.replace`: a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.stem + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fine_doc(samples: "array") -> Dict[str, Any]:
    data = reduce_fine(samples)
    return {"version": FINE_VERSION, "rate": FINE_RATE, "count": len(data) // 2,
            "duration_s": round(len(samples) / SAMPLE_RATE, 3), "data": data}


def _write_fine(path: Path, doc: Dict[str, Any]) -> None:
    head = {k: v for k, v in doc.items() if k != "data"}
    write_atomic_bytes(path, json.dumps(head, separators=(",", ":")).encode("utf-8") + b"\n" + doc["data"])


def _read_fine(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_bytes()
        nl = raw.index(b"\n")
        head = json.loads(raw[:nl].decode("utf-8"))
    except (OSError, ValueError):
        return None
    data = raw[nl + 1:]
    if (not isinstance(head, dict) or head.get("version") != FINE_VERSION or head.get("rate") != FINE_RATE
            or head.get("count") != len(data) // 2 or len(data) % 2
            or not isinstance(head.get("duration_s"), (int, float))):
        return None
    return {**head, "data": data}


def _read_cache(path: Path, n: int = DEFAULT_BUCKETS) -> Optional[Dict[str, Any]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("version") != PEAKS_VERSION or doc.get("n") != n:
        return None
    if not isinstance(doc.get("peaks"), list) or not isinstance(doc.get("duration_s"), (int, float)):
        return None
    return doc


def _write_cache(path: Path, doc: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.stem + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_peaks(path: Optional[Path], content_hash: Optional[str], dpc_home_dir: Path, n: Any = None,
              tools: Optional[MediaTools] = None) -> Dict[str, Any]:
    """`{peaks, duration_s, n, sample_rate_used, cached}`. Blocking: call it through
    `asyncio.to_thread`. Raises `PeaksError`."""
    n = clamp_buckets(n)
    canonical = DEFAULT_BUCKETS
    cache = cache_path(dpc_home_dir, content_hash) if content_hash and _SAFE_HASH.match(content_hash.replace(":", "-")) else None
    if cache is not None:
        doc = _read_cache(cache, canonical)
        if doc is not None:
            return _serve(doc, n, True)
    if path is None or not Path(path).is_file():
        raise PeaksError("no_file", "the track's file is not there")
    found = tools or MediaTools.discover()
    if not found.ffmpeg:
        raise PeaksError("no_ffmpeg", "ffmpeg is not on PATH; the waveform is decoded with ffmpeg")
    with _lock:
        if cache is not None:  # another request may have made it while this one waited
            doc = _read_cache(cache, canonical)
            if doc is not None:
                return _serve(doc, n, True)
        samples = _decode(Path(path), found)
        if not len(samples):
            raise PeaksError("decode_failed", "the track has no audio to draw")
        doc = {
            "version": PEAKS_VERSION,
            "n": canonical,
            "duration_s": round(len(samples) / SAMPLE_RATE, 3),
            "sample_rate_used": SAMPLE_RATE,
            "peaks": reduce_pcm(samples, canonical),
        }
        if cache is not None:
            try:
                _write_cache(cache, doc)
                _write_fine(fine_cache_path(dpc_home_dir, content_hash), _fine_doc(samples))
            except OSError:
                pass  # the answer is still good; it is computed again next time
    return _serve(doc, n, False)


def _window_bound(v: Any, name: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise PeaksError("invalid_params", f"{name} must be a number of seconds")
    return float(v)


def serve_window(doc: Dict[str, Any], start_s: float, end_s: float, n: int, cached: bool) -> Dict[str, Any]:
    """The fine buckets covering `start_s..end_s` (widened to whole buckets, cut at the end of the
    track), max-pooled to `n`. `start_s`/`end_s` in the answer are the buckets' own bounds."""
    rate, count = doc["rate"], doc["count"]
    i0 = max(0, min(count, int(start_s * rate)))
    i1 = max(i0, min(count, math.ceil(end_s * rate)))
    vals = array("b")
    vals.frombytes(doc["data"][2 * i0:2 * i1])
    raw = [[vals[2 * k], vals[2 * k + 1]] for k in range(i1 - i0)]
    pooled = resample_peaks(raw, n)
    peaks = [[round(lo / 127, 3), round(hi / 127, 3)] for lo, hi in pooled]
    return {"peaks": peaks, "n": len(peaks), "duration_s": doc["duration_s"], "start_s": round(i0 / rate, 3),
            "end_s": round(i1 / rate, 3), "rate": rate, "cached": cached}


def get_peak_window(path: Optional[Path], content_hash: Optional[str], dpc_home_dir: Path, start_s: Any,
                    end_s: Any, n: Any = None, tools: Optional[MediaTools] = None) -> Dict[str, Any]:
    """The waveform of `start_s..end_s` at up to 5 ms a bucket, for a zoomed view: `{peaks, n,
    duration_s, start_s, end_s, rate, cached}`. Blocking: call it through `asyncio.to_thread`."""
    start, end = _window_bound(start_s, "start_s"), _window_bound(end_s, "end_s")
    if start < 0 or end <= start:
        raise PeaksError("invalid_params", "the window must be 0 <= start_s < end_s")
    n = clamp_buckets(n)
    safe = content_hash and _SAFE_HASH.match(content_hash.replace(":", "-"))
    fine = fine_cache_path(dpc_home_dir, content_hash) if safe else None
    if fine is not None:
        doc = _read_fine(fine)
        if doc is not None:
            return serve_window(doc, start, end, n, True)
    if path is None or not Path(path).is_file():
        raise PeaksError("no_file", "the track's file is not there")
    found = tools or MediaTools.discover()
    if not found.ffmpeg:
        raise PeaksError("no_ffmpeg", "ffmpeg is not on PATH; the waveform is decoded with ffmpeg")
    with _lock:
        if fine is not None:
            doc = _read_fine(fine)
            if doc is not None:
                return serve_window(doc, start, end, n, True)
        samples = _decode(Path(path), found)
        if not len(samples):
            raise PeaksError("decode_failed", "the track has no audio to draw")
        doc = _fine_doc(samples)
        if fine is not None:
            try:
                _write_fine(fine, doc)
                cache = cache_path(dpc_home_dir, content_hash)
                if _read_cache(cache) is None:
                    _write_cache(cache, {"version": PEAKS_VERSION, "n": DEFAULT_BUCKETS,
                                         "duration_s": doc["duration_s"], "sample_rate_used": SAMPLE_RATE,
                                         "peaks": reduce_pcm(samples, DEFAULT_BUCKETS)})
            except OSError:
                pass
    return serve_window(doc, start, end, n, False)
