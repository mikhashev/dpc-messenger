"""One loudness for every generated take (Mike, DPC Project team chat 876, 2026-12-19: "about -14 LUFS").

Engines hand back takes at very different levels: audio.cpp from -10.6 to -28.7 LUFS integrated
(one YuE2 cover take at -28.7 LUFS with its peak at -13.5 dBFS), yue2.cpp around -13 to -15 (its request
carries `peak_clip`, audio.cpp has none). The runner brings a song take to `TARGET_LUFS` before the file is
hashed and registered, so the library, the provenance hashes and QA all see the levelled audio.

**The rule** is one gain for the whole take, no dynamics: the gain that lands on `TARGET_LUFS`, held to the
largest gain that keeps the true peak at or under `TRUE_PEAK_CEILING_DBTP` (the same -1 dBTP as stage-1 QA's
`true_peak` gate and Export's limit). A quiet take with a hot peak may therefore end below the target; the
record says so (`limited_by: "ceiling"`). The ebur128 summary prints the peak to 0.1 dB, so the ceiling is kept
with `READING_MARGIN_DB` to spare, and the gain is rounded down to 0.01 dB. A gain under `MIN_GAIN_DB` is not
applied. A take with no measurement, no true peak, or the ebur128 floor (-70 LUFS: silent, or shorter than one
gating block) is left as it is, with the reason in the record.

**Not levelled**: a region edit (it keeps the base track's level) and a separated stem (`EXEMPT_RELATIONS`).

**The record** is `level` inside the take's `dpc_postprocess`:
`{applied, target_lufs, ceiling_dbtp, before: {lufs_i, true_peak_dbtp}, gain_db, limited_by, after: {lufs_i,
true_peak_dbtp}}`, or `{applied: false, reason, ...}`. `after` is the measurement of the final FLAC, the same
numbers as the take's `loudness`. The engine's own bytes stay named by `engine_output` (their sha256 and PCM
md5); `output.pcm_md5` is the levelled audio.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional

from .loudness import LUFS_FLOOR
from .qa import TRUE_PEAK_MAX_DBTP

TARGET_LUFS = -14.0                                  # Mike, team chat 876, 2026-12-19: "about -14 LUFS"
TRUE_PEAK_CEILING_DBTP = TRUE_PEAK_MAX_DBTP          # -1 dBTP: qa.py's gate, Export's limit
READING_MARGIN_DB = 0.05                             # the ebur128 summary prints the peak to 0.1 dB
MIN_GAIN_DB = 0.1                                    # a smaller gain is not worth a rewrite
EXEMPT_RELATIONS = ("region_edit", "vocal_separation")
_CHUNK_FRAMES = 1 << 18


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def is_exempt(lineage: Optional[Mapping[str, Any]]) -> bool:
    """True for a take that keeps its source's level (a region edit, a separated stem)."""
    return bool(lineage) and lineage.get("relation") in EXEMPT_RELATIONS


def plan(before: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The `level` record for a take measured as `before` (a loudness record, or None): `applied` says
    whether `gain_db` is to be applied."""
    said: Dict[str, Any] = {"applied": False, "target_lufs": TARGET_LUFS, "ceiling_dbtp": TRUE_PEAK_CEILING_DBTP,
                            "before": None, "gain_db": 0.0, "limited_by": None, "after": None}
    if not isinstance(before, Mapping):
        said["reason"] = "not_measured"
        return said
    lufs, peak = _number(before.get("lufs_i")), _number(before.get("true_peak_dbtp"))
    said["before"] = {"lufs_i": lufs, "true_peak_dbtp": peak}
    if lufs is None or lufs <= LUFS_FLOOR:
        said["reason"] = "silent_or_too_short"
        return said
    if peak is None:
        said["reason"] = "no_true_peak"
        return said
    want = TARGET_LUFS - lufs
    room = TRUE_PEAK_CEILING_DBTP - READING_MARGIN_DB - peak
    gain, said["limited_by"] = (room, "ceiling") if room < want else (want, None)
    gain = math.floor(gain * 100.0) / 100.0
    if abs(gain) < MIN_GAIN_DB:
        said["reason"] = "at_target" if said["limited_by"] is None else "no_room_under_the_ceiling"
        return said
    said["applied"], said["gain_db"] = True, gain
    return said


def _scaled(data: Any, gain_db: float) -> Iterator[Any]:
    import numpy as np
    factor = np.float32(10.0 ** (gain_db / 20.0))
    for i in range(0, data.shape[0], _CHUNK_FRAMES):
        yield data[i:i + _CHUNK_FRAMES] * factor


def apply_gain(src: Path, dest: Path, gain_db: float) -> None:
    """Write the WAV at `src` to `dest` as 24-bit PCM, every sample scaled by `gain_db` (blocking)."""
    from . import region_edit as re_
    pcm = re_.read_pcm(src)
    re_.write_wav_s24(dest, _scaled(pcm.data, gain_db), rate=pcm.rate, channels=pcm.channels)
