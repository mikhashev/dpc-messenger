"""Spectrogram of a library track, for the player's Spectrogram (S) view under the waveform.

Computed in the core for the same reason as the peaks (`peaks.py`): the webview never decodes
audio. ffmpeg decodes the track to mono 16-bit PCM at 44.1 kHz (8 kHz would cut the picture at
4 kHz, and a cut-off top end at 16 kHz is one of the things the view is for), and numpy, already
a core dependency, runs a short-time FFT over it: a 2048-sample Hann window every 20 ms
(`COL_RATE` columns a second), the 1024 bins max-pooled into `ROWS` linear frequency rows of
86 Hz, each a byte for `DB_FLOOR`..0 dBFS (a full-scale sine is 0 dB). Each column also counts
its clipped samples (abs >= 0.999, the SPEC §8 level `qa.CLIP_LEVEL` uses), so clipping shows as
a mark, not only as a smear of harmonics.

**The cache** is `<DPC home>/music/spectrogram/<content_hash>.bin`: one JSON header line, then
zlib of the grid (column after column, the lowest row first) and of the clip counts. A request
names a time window and a column count; the window's columns are max-pooled down to that count,
so a zoomed view gets 20 ms columns and the whole track fits in one canvas width. The last two
grids read stay in memory, so scrolling a zoomed view does not reread the file. Work shares the
peaks' lock: one ffmpeg at a time. Only the first `MAX_ANALYSED_S` seconds are analysed.

**In numbers** (`grid_report`, for the agent tool `music_inspect_track`; Mike, DPC Project #58,
2026-12-11: numbers, not a picture): the same grid read at its own 20 ms columns gives the clipped
places (adjacent clipped columns merged), the top end (`TOP_END_RULE`) and the silent runs
(`QUIET_RULE`); each answer carries its rule, so a reader sees the number that judged.
"""

from __future__ import annotations

import json
import math
import re
import threading
import zlib
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np

from . import peaks
from .identity import MediaTools
from .peaks import PeaksError, write_atomic_bytes
from .store import music_dir_of

SPECTROGRAM_VERSION = 1
SPECTROGRAM_DIR_NAME = "spectrogram"
SAMPLE_RATE = 44100
FFT_SIZE = 2048
COL_RATE = 50                        # columns a second: a hop of 882 samples, 20 ms
HOP = SAMPLE_RATE // COL_RATE
ROWS = 256                           # 1024 bins / 4: 86 Hz a row, 0..22 kHz
DB_FLOOR = -120.0
CLIP_LEVEL = 0.999                   # SPEC §8, as qa.CLIP_LEVEL: a sample at abs >= 0.999 is clipped
_CLIP_INT = math.ceil(CLIP_LEVEL * 32767)
MAX_ANALYSED_S = 1200.0
MIN_COLS, MAX_COLS, DEFAULT_COLS = 50, 4000, 1000
CHUNK_FRAMES = 512                   # frames per FFT batch: ~4 MB of float32 at a time

_SAFE_HASH = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_kept: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_kept_lock = threading.Lock()
_KEEP = 2


def compute(samples: Any) -> Tuple[np.ndarray, np.ndarray]:
    """`(grid, clip)` from mono int16 samples: `grid` is uint8 `[cols, ROWS]`, `clip` uint8
    `[cols]` (clipped samples in the column, capped at 255). Column `k` is centred on
    `(k + 0.5) / COL_RATE` seconds."""
    x = np.asarray(samples, dtype=np.int16)
    cols = -(-len(x) // HOP)
    if cols == 0:
        return np.zeros((0, ROWS), np.uint8), np.zeros(0, np.uint8)
    front = (FFT_SIZE - HOP) // 2
    padded = np.zeros(front + cols * HOP + FFT_SIZE, np.int16)
    padded[front:front + len(x)] = x
    frames = np.lib.stride_tricks.sliding_window_view(padded, FFT_SIZE)[::HOP][:cols]
    window = np.hanning(FFT_SIZE).astype(np.float32)
    ref = float(window.sum()) / 2 * 32768.0  # |X| of a full-scale sine at its bin
    grid = np.empty((cols, ROWS), np.uint8)
    scale = 255.0 / -DB_FLOOR
    for a in range(0, cols, CHUNK_FRAMES):
        block = frames[a:a + CHUNK_FRAMES].astype(np.float32) * window
        mag = np.abs(np.fft.rfft(block, axis=1))[:, :ROWS * 4]
        mag = mag.reshape(len(block), ROWS, 4).max(axis=2)
        db = 20.0 * np.log10(np.maximum(mag / ref, 1e-12))
        grid[a:a + len(block)] = np.clip(np.rint((db - DB_FLOOR) * scale), 0, 255).astype(np.uint8)
    full = (x >= _CLIP_INT) | (x <= -_CLIP_INT)
    counts = np.add.reduceat(full.astype(np.int32), np.arange(0, len(x), HOP))
    return grid, np.minimum(counts, 255).astype(np.uint8)


def pool_columns(grid: np.ndarray, clip: np.ndarray, i0: int, i1: int, cols: int) -> Tuple[np.ndarray, np.ndarray]:
    """Columns `i0..i1` max-pooled down to `cols` (a short artefact stays visible); fewer columns
    than `cols` come back as they are."""
    g, c = grid[i0:i1], clip[i0:i1]
    n = i1 - i0
    if n <= cols or n == 0:
        return g, c
    starts = (np.arange(cols) * n) // cols
    return np.maximum.reduceat(g, starts, axis=0), np.maximum.reduceat(c, starts)


def clamp_cols(n: Any) -> int:
    if n is None:
        return DEFAULT_COLS
    if isinstance(n, bool) or not isinstance(n, int):
        raise PeaksError("invalid_params", "cols must be an integer")
    return max(MIN_COLS, min(MAX_COLS, n))


def cache_path(dpc_home_dir: Path, content_hash: str) -> Path:
    return music_dir_of(dpc_home_dir) / SPECTROGRAM_DIR_NAME / f"{content_hash.replace(':', '-')}.bin"


def _write(path: Path, doc: Dict[str, Any]) -> None:
    head = {k: v for k, v in doc.items() if k not in ("grid", "clip")}
    body = zlib.compress(doc["grid"].tobytes() + doc["clip"].tobytes(), 6)
    write_atomic_bytes(path, json.dumps(head, separators=(",", ":")).encode("utf-8") + b"\n" + body)


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_bytes()
        nl = raw.index(b"\n")
        head = json.loads(raw[:nl].decode("utf-8"))
        body = zlib.decompress(raw[nl + 1:])
    except (OSError, ValueError, zlib.error):
        return None
    if not isinstance(head, dict) or head.get("version") != SPECTROGRAM_VERSION:
        return None
    cols, rows = head.get("cols"), head.get("rows")
    if (rows != ROWS or head.get("col_rate") != COL_RATE or not isinstance(cols, int)
            or len(body) != cols * (rows + 1)):
        return None
    grid = np.frombuffer(body, np.uint8, cols * rows).reshape(cols, rows)
    clip = np.frombuffer(body, np.uint8, cols, cols * rows)
    return {**head, "grid": grid, "clip": clip}


def _bound(v: Any, name: str, default: float) -> float:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise PeaksError("invalid_params", f"{name} must be a number of seconds")
    return float(v)


def serve(doc: Dict[str, Any], start_s: Any, end_s: Any, cols: Any, cached: bool) -> Dict[str, Any]:
    """The window `start_s..end_s` (default: the whole track) as at most `cols` columns, with the
    columns' own time bounds, so the caller draws them where they belong."""
    total = doc["cols"]
    start = _bound(start_s, "start_s", 0.0)
    end = _bound(end_s, "end_s", total / COL_RATE)
    if start < 0 or end <= start:
        raise PeaksError("invalid_params", "the window must be 0 <= start_s < end_s")
    n = clamp_cols(cols)
    i0 = max(0, min(total, int(start * COL_RATE)))
    i1 = max(i0, min(total, math.ceil(end * COL_RATE)))
    grid, clip = pool_columns(doc["grid"], doc["clip"], i0, i1, n)
    return {
        "grid": np.ascontiguousarray(grid).tobytes(), "clip": np.ascontiguousarray(clip).tobytes(),
        "cols": int(grid.shape[0]), "rows": ROWS, "start_s": round(i0 / COL_RATE, 3),
        "end_s": round(i1 / COL_RATE, 3), "duration_s": doc["duration_s"], "max_hz": SAMPLE_RATE / 2,
        "db_floor": DB_FLOOR, "clipped_samples": doc["clipped_samples"], "truncated": doc["truncated"],
        "cached": cached,
    }


def _remember(key: str, doc: Dict[str, Any]) -> None:
    with _kept_lock:
        _kept[key] = doc
        _kept.move_to_end(key)
        while len(_kept) > _KEEP:
            _kept.popitem(last=False)


def _recall(key: str) -> Optional[Dict[str, Any]]:
    with _kept_lock:
        doc = _kept.get(key)
        if doc is not None:
            _kept.move_to_end(key)
        return doc


def get_spectrogram(path: Optional[Path], content_hash: Optional[str], dpc_home_dir: Path, start_s: Any = None,
                    end_s: Any = None, cols: Any = None, tools: Optional[MediaTools] = None) -> Dict[str, Any]:
    """`{grid, clip, cols, rows, start_s, end_s, duration_s, max_hz, db_floor, clipped_samples,
    truncated, cached}`; `grid` and `clip` are bytes. Blocking: call it through
    `asyncio.to_thread`. Raises `PeaksError` (the same codes as the peaks)."""
    clamp_cols(cols)
    check_window(start_s, end_s)  # refused before any decode
    doc, cached = load_grid(path, content_hash, dpc_home_dir, tools)
    return serve(doc, start_s, end_s, cols, cached)


def check_window(start_s: Any, end_s: Any) -> Tuple[float, float]:
    """`(start, end)` of a requested window (`end` inf when not given); `PeaksError` when it is not
    `0 <= start_s < end_s`."""
    start, end = _bound(start_s, "start_s", 0.0), _bound(end_s, "end_s", math.inf)
    if start < 0 or end <= start:
        raise PeaksError("invalid_params", "the window must be 0 <= start_s < end_s")
    return start, end


def load_grid(path: Optional[Path], content_hash: Optional[str], dpc_home_dir: Path,
              tools: Optional[MediaTools] = None) -> Tuple[Dict[str, Any], bool]:
    """`(doc, cached)`: the whole analysed grid at its own 20 ms columns (`grid` uint8 `[cols, ROWS]`,
    `clip` uint8 `[cols]`, with `duration_s`, `clipped_samples`, `truncated`), from memory, the cache
    file, or a fresh decode. Blocking. Raises `PeaksError`."""
    safe = bool(content_hash) and bool(_SAFE_HASH.match(content_hash.replace(":", "-")))
    cache = cache_path(dpc_home_dir, content_hash) if safe else None
    if cache is not None:
        key = str(cache)
    else:
        try:
            st = Path(path).stat() if path is not None else None
        except OSError:
            st = None
        key = f"{path}|{st.st_mtime_ns}|{st.st_size}" if st else ""
    doc = _recall(key) if key else None
    if doc is None and cache is not None:
        doc = _read(cache)
    if doc is not None:
        _remember(key, doc)
        return doc, True
    if path is None or not Path(path).is_file():
        raise PeaksError("no_file", "the track's file is not there")
    found = tools or MediaTools.discover()
    if not found.ffmpeg:
        raise PeaksError("no_ffmpeg", "ffmpeg is not on PATH; the spectrogram is decoded with ffmpeg")
    with peaks._lock:
        doc = _read(cache) if cache is not None else None
        if doc is None:
            samples = peaks._decode(Path(path), found, SAMPLE_RATE, MAX_ANALYSED_S)
            if not len(samples):
                raise PeaksError("decode_failed", "the track has no audio to draw")
            grid, clip = compute(np.frombuffer(samples, dtype=np.int16))
            analysed = len(samples) / SAMPLE_RATE
            doc = {"version": SPECTROGRAM_VERSION, "sample_rate": SAMPLE_RATE, "fft_size": FFT_SIZE,
                   "col_rate": COL_RATE, "rows": ROWS, "cols": int(grid.shape[0]), "db_floor": DB_FLOOR,
                   "duration_s": round(analysed, 3), "truncated": analysed >= MAX_ANALYSED_S - 0.5,
                   "clipped_samples": _clipped_total(samples),
                   "grid": grid, "clip": clip}
            if cache is not None:
                try:
                    _write(cache, doc)
                except OSError:
                    pass  # the answer is still good; it is computed again next time
            cached = False
        else:
            cached = True
    if key:
        _remember(key, doc)
    return doc, cached


def _clipped_total(samples: Any) -> int:
    x = np.frombuffer(samples, dtype=np.int16)
    return int(np.count_nonzero((x >= _CLIP_INT) | (x <= -_CLIP_INT)))


# -- what the grid says, in numbers (the agent tool `music_inspect_track`) ----------------------
#
# The same grid the view draws, read at its own 20 ms columns (never pooled: pooling would make a
# short clip or a quiet stretch look wider or louder than it is).

ROW_HZ = SAMPLE_RATE / 2 / ROWS      # 86.13 Hz a row
QUIET_DB = -70.0                     # a column whose every row is below this is silent
QUIET_MIN_S = 0.5                    # a silence is at least this long (qa.SILENCE_MIN_S)
DROPOUT_MIN_S = 0.06                 # a shorter silent run inside the sound is a dropout from this long
TOP_END_FLOOR_DB = -90.0             # a row "has content" in a column when it reaches this
TOP_END_SHARE = 0.10                 # ... in at least this share of the sounding columns
TOP_END_RULE = (f"the top edge of the highest {ROW_HZ:.0f} Hz band that reaches {TOP_END_FLOOR_DB:g} dBFS in at "
                f"least {TOP_END_SHARE:.0%} of the columns with sound")
QUIET_RULE = f"every {ROW_HZ:.0f} Hz band below {QUIET_DB:g} dBFS"


def _byte_of(db: float) -> float:
    return (db - DB_FLOOR) * 255.0 / -DB_FLOOR


def window_columns(doc: Dict[str, Any], start_s: Any = None, end_s: Any = None) -> Tuple[int, int]:
    """The grid columns `i0..i1` of `start_s..end_s` (default the whole analysed track), as `serve`
    picks them. `PeaksError` for a window that is not `0 <= start_s < end_s`."""
    start, end = check_window(start_s, end_s)
    total = int(doc["cols"])
    i0 = max(0, min(total, int(start * COL_RATE)))
    i1 = max(i0, min(total, math.ceil(min(end, total / COL_RATE) * COL_RATE)))
    return i0, i1


def _runs(mask: np.ndarray) -> list:
    """`[(a, b), ...]` column runs (b exclusive) where `mask` is true."""
    if not len(mask):
        return []
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(np.int8), [0]))))
    return [(int(a), int(b)) for a, b in zip(edges[::2], edges[1::2])]


def clipped_places(clip: np.ndarray, i0: int, i1: int) -> list:
    """`[(start_s, end_s, samples), ...]`: adjacent clipped columns of `i0..i1` merged into one place.
    A column counts at most 255 clipped samples, so a place's count is a lower bound when any of its
    columns is full."""
    part = np.asarray(clip[i0:i1], dtype=np.int64)
    return [((i0 + a) / COL_RATE, (i0 + b) / COL_RATE, int(part[a:b].sum())) for a, b in _runs(part > 0)]


def silent_runs(grid: np.ndarray, i0: int, i1: int, min_s: float = DROPOUT_MIN_S) -> list:
    """`[(start_s, end_s), ...]` of `i0..i1` where every row is below `QUIET_DB`, at least `min_s` long."""
    quiet = np.asarray(grid[i0:i1]).max(axis=1, initial=0) < _byte_of(QUIET_DB)
    need = max(1, math.ceil(min_s * COL_RATE - 1e-9))
    return [((i0 + a) / COL_RATE, (i0 + b) / COL_RATE) for a, b in _runs(quiet) if b - a >= need]


def top_end_hz(grid: np.ndarray, i0: int, i1: int) -> Optional[float]:
    """The frequency above which `i0..i1` is effectively empty (`TOP_END_RULE`): the upper edge of
    the highest row at or above `TOP_END_FLOOR_DB` in at least `TOP_END_SHARE` of the columns that
    have sound (silent columns are left out, so a pause does not lower it). `SAMPLE_RATE / 2` when
    the top row passes (no cut); None when no column has sound."""
    part = np.asarray(grid[i0:i1])
    sounding = part[part.max(axis=1, initial=0) >= _byte_of(QUIET_DB)] if len(part) else part
    if not len(sounding):
        return None
    share = (sounding >= _byte_of(TOP_END_FLOOR_DB)).mean(axis=0)
    rows = np.flatnonzero(share >= TOP_END_SHARE)
    if not len(rows):
        return None
    return round((int(rows[-1]) + 1) * ROW_HZ, 1)


REPORT_LIST_MAX = 10                 # places and runs listed; the rest are counted


def grid_report(doc: Dict[str, Any], start_s: Any = None, end_s: Any = None) -> Dict[str, Any]:
    """What the grid says about `start_s..end_s` (default the whole analysed track), in numbers:
    the window it read, the clipped places, the top end and the silent runs, each with its rule.
    Lists keep the first `REPORT_LIST_MAX` and count the rest. `PeaksError` for a bad window."""
    i0, i1 = window_columns(doc, start_s, end_s)
    total = int(doc["cols"])
    whole = i0 == 0 and i1 == total
    clip_part = np.asarray(doc["clip"][i0:i1])
    places = clipped_places(doc["clip"], i0, i1)
    # The whole track has its exact count; a window sums its columns, each capped at 255.
    samples = int(doc["clipped_samples"]) if whole else int(clip_part.astype(np.int64).sum())
    silences, dropouts = [], []
    for a, b in silent_runs(doc["grid"], i0, i1):
        at_start, at_end = round(a * COL_RATE) == 0, round(b * COL_RATE) >= total
        where = "whole" if at_start and at_end else "start" if at_start else "end" if at_end else "inside"
        if b - a >= QUIET_MIN_S - 1e-9:
            silences.append([round(a, 2), round(b, 2), where])
        elif where == "inside":
            dropouts.append([round(a, 2), round(b, 2)])
    top = top_end_hz(doc["grid"], i0, i1)
    return {
        "start_s": round(i0 / COL_RATE, 2), "end_s": round(i1 / COL_RATE, 2), "whole": whole, "empty": i1 == i0,
        "duration_s": doc["duration_s"], "truncated": bool(doc.get("truncated")),
        # `capped`: a column holds at most 255, so a place's count (and a window's total) is a lower bound.
        "clipped": {"samples": samples, "lower_bound": (not whole) and bool((clip_part >= 255).any()),
                    "capped": bool((clip_part >= 255).any()),
                    "places": [[round(a, 2), round(b, 2), n] for a, b, n in places[:REPORT_LIST_MAX]],
                    "places_total": len(places)},
        "top_end": {"hz": top, "no_cut": top is not None and top >= SAMPLE_RATE / 2, "max_hz": SAMPLE_RATE / 2,
                    "rule": TOP_END_RULE},
        "silences": {"runs": silences[:REPORT_LIST_MAX], "total": len(silences),
                     "rule": f"{QUIET_RULE} for at least {QUIET_MIN_S:g} s"},
        "dropouts": {"runs": dropouts[:REPORT_LIST_MAX], "total": len(dropouts),
                     "rule": f"{QUIET_RULE} for {DROPOUT_MIN_S * 1000:.0f} ms to {QUIET_MIN_S:g} s inside the sound"},
    }
