"""A cover's vocal line from ROSVOT's notes instead of SheetSage2's (team chat, 2026-12-19: the owner compares the two).

SheetSage2 still makes the score (its header, its Ins voice, its `% section` lines). ROSVOT (audio.cpp, family `rosvot`,
task `midi`) reads the notes of the separated vocal stem; `replace_vocal` writes them as the score's Vocal voice. Three
steps, each a pure function the runner (`similar._rosvot_on_audiocpp`) calls:

- `plan_chunks`: ROSVOT takes about 160 s a request, so a longer stem is cut into chunks of at most `CHUNK_MAX_S`, each cut
  in the longest silence of the last half of the budget (`silent_frames` says where the stem is quiet).
- `notes_of`: the notes of one server answer, `(pitch, start_s, end_s)` with MIDI pitch 0 a rest.
- `replace_vocal`: the notes written into the Vocal voice.

The grid is the score's own: its `Q:` tempo, its `M:` meter and its `L:` unit length (the default of ABC when absent).
One slot is one `L:` unit; a note starts at the slot nearest its onset and ends at the slot nearest its offset, so a
note is at least a unit long or gone, a note starting before the previous one ended starts where it ended, and every
gap is a rest. The Vocal lines keep their line breaks and bar counts, every chord symbol and inline field (`[K:G]`) at its
place in the bar (a note across one is cut and tied), and the `K:` lines and fields change the key the notes are spelled in, so
`cover_score.score_parts` gives the same sections at the same seconds; only `sung` can change, when ROSVOT hears
nothing in one. A note across a barline is split and tied (`C4-|C4`). A score whose bar is not a whole number of units, or
that changes `L:` inside the Vocal voice, is refused (`RosvotScoreError`), never written approximately.
"""

from __future__ import annotations

import json
import math
import re
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import audiocpp as ac
from . import cover_score as cs

Note = Tuple[int, float, float]          # MIDI pitch, start s, end s

CHUNK_MAX_S = ac.ROSVOT_MAX_REQUEST_S
SEARCH_SHARE = 0.5                       # a cut is looked for in the last half of the budget
SILENCE_HOP_S = 0.05
MIN_CHUNK_S = 0.5                        # a shorter tail is glued to the chunk before it (the server refuses <= 8 ms)
SILENCE_DB = -45.0                       # a frame whose RMS is under this (dBFS) is silent


class RosvotScoreError(ValueError):
    """The notes cannot be written into this score (the message says why)."""


# -- chunks -------------------------------------------------------------------------------------------------


def silent_frames(mono: Any, rate: int, hop_s: float = SILENCE_HOP_S, db: float = SILENCE_DB) -> List[bool]:
    """One flag per `hop_s` of the mono samples: whether that frame's RMS is under `db` dBFS (the last frame is
    zero-padded)."""
    import numpy as np
    hop = max(1, int(round(rate * hop_s)))
    data = np.asarray(mono, dtype=np.float32).reshape(-1)
    pad = (-len(data)) % hop
    if pad:
        data = np.concatenate([data, np.zeros(pad, dtype=np.float32)])
    if not len(data):
        return []
    rms = np.sqrt((data.reshape(-1, hop) ** 2).mean(axis=1))
    return [bool(v) for v in rms < 10.0 ** (db / 20.0)]


def _cut_between(silent: Sequence[bool], hop_s: float, low: float, high: float) -> float:
    """The cut in `[low, high]`: the middle of the longest silent run there (the later one on a tie), else `high`."""
    first = max(0, int(math.ceil(low / hop_s)))
    last = min(len(silent), int(math.floor(high / hop_s)))
    best: Optional[Tuple[int, int]] = None
    i = first
    while i < last:
        if not silent[i]:
            i += 1
            continue
        j = i
        while j < last and silent[j]:
            j += 1
        if best is None or j - i >= best[1] - best[0]:
            best = (i, j)
        i = j
    if best is None:
        return high
    return (best[0] + best[1]) * hop_s / 2.0


def plan_chunks(silent: Sequence[bool], hop_s: float, total_s: float,
                max_s: float = CHUNK_MAX_S) -> List[Tuple[float, float]]:
    """`(start_s, end_s)` of each request: one for a stem of at most `max_s`, else chunks cut in the longest silence
    between `SEARCH_SHARE` of the budget and the budget (the budget itself where the stem never goes quiet there); a
    tail under `MIN_CHUNK_S` is glued to the chunk before it."""
    chunks: List[Tuple[float, float]] = []
    start = 0.0
    while total_s - start > max_s:
        cut = _cut_between(silent, hop_s, start + max_s * SEARCH_SHARE, start + max_s)
        chunks.append((start, cut))
        start = cut
    if chunks and total_s - start < MIN_CHUNK_S:
        # audio.cpp refuses a request of 8 ms or less (src/models/rosvot/runtime.cpp): the tail joins the last chunk,
        # which stays under the 160 s limit (a chunk is cut at 150 s at most)
        return chunks[:-1] + [(chunks[-1][0], total_s)]
    chunks.append((start, total_s))
    return chunks


def shift(notes: Sequence[Note], offset_s: float) -> List[Note]:
    """The notes of a chunk at their place in the stem."""
    return [(p, s + offset_s, e + offset_s) for p, s, e in notes]


# -- the server's answer -------------------------------------------------------------------------------------


def _json_of(text: Optional[str]) -> Any:
    try:
        return json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def notes_of(result: Mapping[str, Any]) -> List[Note]:
    """The notes of a `/v1/tasks/run` answer with `output_format=json`, as `(pitch, start, end)`. audio.cpp sends them
    three ways (src/models/rosvot/session.cpp, app/server/server_protocol.cpp): `custom_schema_output.data`
    (`rosvot-notes-v1`), the Base64 `result` artifact, and `text`; the first one present is read. `RosvotScoreError` when
    none holds a `notes` list; a note without a number for pitch, start or end, or ending before it starts, is skipped."""
    from .runner import _artifact_text
    doc: Any = None
    custom = result.get("custom_schema_output")
    if isinstance(custom, Mapping) and isinstance(custom.get("data"), Mapping):
        doc = custom["data"]
    if doc is None:
        for art in result.get("artifacts") or []:
            if isinstance(art, Mapping) and art.get("id") == "result":
                doc = _json_of(_artifact_text(art.get("payload")))
                break                  # the first `result` is the one
    if doc is None:
        doc = _json_of(result.get("text"))
    raw = doc.get("notes") if isinstance(doc, Mapping) else None
    if not isinstance(raw, list):
        raise RosvotScoreError("ROSVOT's answer holds no notes list")
    out: List[Note] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        pitch, start, end = _number(item.get("pitch")), _number(item.get("start")), _number(item.get("end"))
        if pitch is None or start is None or end is None or end <= start:
            continue
        out.append((int(round(pitch)), start, end))
    return out


# -- the grid ------------------------------------------------------------------------------------------------

_FIFTHS = {"F": -1, "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5}
_MODE_SHIFT = (("maj", 0), ("ion", 0), ("mix", -1), ("dor", -2), ("min", -3), ("aeo", -3), ("phr", -4), ("lyd", 1),
               ("loc", -5), ("m", -3))
_SHARP_ORDER, _FLAT_ORDER = "FCGDAEB", "BEADGCF"
_NATURAL = {0: "C", 2: "D", 4: "E", 5: "F", 7: "G", 9: "A", 11: "B"}
_SHARPED = {1: "C", 3: "D", 6: "F", 8: "G", 10: "A"}
_FLATTED = {1: "D", 3: "E", 6: "G", 8: "A", 10: "B"}
_ACCIDENTAL = {1: "^", 0: "=", -1: "_"}


def _signature(key: Optional[str]) -> int:
    """Sharps (positive) or flats (negative) of a `K:` value; 0 for C, `none` or a key it cannot read."""
    m = re.match(r"\s*([A-G])([#b]?)\s*(\S*)", key or "")
    if not m:
        return 0
    fifths = _FIFTHS[m.group(1)] + 7 * {"#": 1, "b": -1, "": 0}[m.group(2)]
    rest = m.group(3).lower()
    shift_by = next((s for word, s in _MODE_SHIFT if (rest == "m" if word == "m" else rest.startswith(word))), 0)
    return fifths + shift_by


def _key_offsets(signature: int) -> Dict[str, int]:
    out = {letter: 0 for letter in "ABCDEFG"}
    for letter in (_SHARP_ORDER[:signature] if signature > 0 else _FLAT_ORDER[:-signature] if signature < 0 else ""):
        out[letter] = 1 if signature > 0 else -1
    return out


def _fraction(text: Optional[str]) -> Optional[Fraction]:
    value = (text or "").strip()
    if value in ("C", "C|"):
        return Fraction(1)
    m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", value)
    return Fraction(int(m.group(1)), int(m.group(2))) if m and int(m.group(2)) else None


def _pitch_token(pitch: int, offsets: Mapping[str, int], flats: bool, altered: set) -> str:
    """One MIDI pitch as ABC (middle C is `C`), with an accidental where the key signature, or an accidental earlier
    in the bar on that letter, would otherwise give another pitch."""
    pc, octave = pitch % 12, pitch // 12 - 1
    offset = 0
    if pc in _NATURAL:
        letter = _NATURAL[pc]
    else:
        letter, offset = (_FLATTED[pc], -1) if flats else (_SHARPED[pc], 1)
    accidental = ""
    if offset != offsets[letter] or letter in altered:
        accidental = _ACCIDENTAL[offset]
        altered.add(letter)
    if octave >= 5:
        return accidental + letter.lower() + "'" * (octave - 5)
    return accidental + letter + "," * (4 - octave)


def _length(slots: int) -> str:
    return "" if slots == 1 else str(slots)


_TOKEN = re.compile(r'"[^"\n]*"|\[[A-Za-z]:[^\]\n]*\]|\||[^"\[|]+|["\[]')
_INLINE = re.compile(r"\[[A-Za-z]:[^\]\n]*\]")
_DECORATED = re.compile(r"![^!\n]*!")
_ELEMENT = re.compile(r"[_=^]*[A-Ga-g][,']*(\d*(?:/\d*)?)|[zx](\d*(?:/\d*)?)")
_IGNORED = re.compile(r"[\s\-().~]+")

Item = Tuple[int, str]                   # slot in the bar, the chord symbol (with its quotes) or inline field text


def _length_of(text: str) -> Fraction:
    if not text:
        return Fraction(1)
    num, _slash, den = text.partition("/")
    return Fraction(int(num) if num else 1, int(den) if den else 2) if _slash else Fraction(int(num))


def _measure(text: str) -> Optional[Fraction]:
    """The units a stretch of plain notes and rests adds up to, or None when it holds anything else (a tuplet, a chord
    group, broken rhythm...)."""
    total, at = Fraction(0), 0
    text = _DECORATED.sub("", text)
    while at < len(text):
        skip = _IGNORED.match(text, at)
        if skip:
            at = skip.end()
            continue
        m = _ELEMENT.match(text, at)
        if not m:
            return None
        try:
            total += _length_of(m.group(1) if m.group(1) is not None else m.group(2) or "")
        except ZeroDivisionError:
            return None
        at = m.end()
    return total


def _is_mark(token: str) -> bool:
    return token.startswith('"') or _INLINE.fullmatch(token) is not None


def _vocal_bars(trimmed: str, size: int) -> Tuple[List[List[Item]], List[Item]]:
    """`(bars, trailing)`: for each bar of a Vocal music line, as `cover_score` counts them, the chord symbols and inline
    fields in it, each at its slot of the bar (`size` units; a bar that cannot be measured spreads them evenly). A field
    between bars opens the next bar; those after the last bar are `trailing`. A chord with no bar to stand in is dropped."""
    tokens = [m.group(0) for m in _TOKEN.finditer(trimmed)]
    trailing: List[Item] = []
    while tokens and (tokens[-1].strip() == "" or _is_mark(tokens[-1])):
        last = tokens.pop()
        if last.startswith("["):
            trailing.insert(0, (0, last))
    if tokens[-2:] == ["|", "]"]:
        tokens = tokens[:-2]
    elif tokens[-1:] == ["|"]:
        tokens = tokens[:-1]
    pieces: List[List[str]] = [[]]
    for token in tokens:
        if token == "|":
            pieces.append([])
        else:
            pieces[-1].append(token)
    bars: List[List[Item]] = []
    pending: List[Item] = []
    for piece in pieces:
        plain = "".join(t for t in piece if not _is_mark(t)).strip().strip(":[]").strip()
        if not plain:
            pending += [(0, t) for t in piece if t.startswith("[") and _is_mark(t)]
            continue
        rest = cs._MULTI_REST.fullmatch(plain)
        count = (int(rest.group(1)) if rest.group(1) else 1) if rest else 1
        marks: List[Tuple[Optional[Fraction], str]] = []
        elapsed: Optional[Fraction] = Fraction(0)
        for token in piece:
            if _is_mark(token):
                marks.append((elapsed, token))
                continue
            measured = _measure(token)
            elapsed = elapsed + measured if elapsed is not None and measured is not None else None
        slots = [None if at is None else int(round(at)) for at, _t in marks]
        if any(slot is None or slot >= size for slot in slots):
            slots = [size * k // len(marks) for k in range(len(marks))]
        items = pending + [(slot, text) for slot, (_at, text) in zip(slots, marks)]
        pending = []
        bars.append(sorted(items, key=lambda it: it[0]))
        bars += [[] for _ in range(count - 1)]
    return bars, pending + trailing


def replace_vocal(abc: str, notes: Sequence[Note]) -> Tuple[str, Dict[str, Any]]:
    """`(score, report)`: SheetSage2's `abc` with its Vocal voice written from `notes` (module docstring). `report` has
    `unit` (the `L:` used), `slot_s`, `bars`, `notes_heard`, `notes_written` (after the grid: a note shorter than half a
    unit, or past the last Vocal bar, is not written; a split note counts once). `RosvotScoreError` when the score
    cannot take them or none is written."""
    lines = cs._lines_of(abc)
    end = cs._key_line_index(lines)
    head = cs.score_head(abc)
    if end is None or not head["bpm"]:
        raise RosvotScoreError("the score has no K: line or no tempo")
    meter = _fraction(cs._first_field(lines, "M")) or Fraction(1)
    unit = _fraction(cs._first_field(lines[:end], "L")) or (Fraction(1, 8) if meter >= Fraction(3, 4) else Fraction(1, 16))
    slot_s = float(unit) * 240.0 / head["bpm"]
    # the Vocal bars, in the order `cover_score.score_parts` walks them: (line index, the key a K: line set before it
    # or None, [the chords and inline fields of each bar], bar slots)
    voice: Optional[str] = None
    walked: List[Tuple[int, Optional[str], List[List[Item]], List[int], List[str]]] = []
    key_line: Optional[str] = None
    for index in range(end + 1, len(lines)):
        trimmed = lines[index].strip()
        if not trimmed or cs._section_name(trimmed) is not None:
            continue
        switch, named = cs._voice_switch(trimmed)
        if switch:
            voice = named
            continue
        if voice != "Vocal":
            continue
        if trimmed.startswith("L:"):
            raise RosvotScoreError("the Vocal voice changes the unit length (L:) inside the score")
        if trimmed.startswith("M:"):
            meter = _fraction(trimmed[2:]) or meter
            continue
        if trimmed.startswith("K:") or (trimmed.startswith("[K:") and _INLINE.fullmatch(trimmed)):
            key_line = trimmed[2:] if trimmed.startswith("K:") else trimmed[3:-1]
            continue
        if cs._is_music_line(trimmed):
            size = meter / unit
            if size.denominator != 1:
                raise RosvotScoreError(f"a bar of {meter} is not a whole number of {unit} units")
            if any(f[1:3] in ("L:", "M:") for f in _INLINE.findall(trimmed)):
                raise RosvotScoreError("the Vocal voice changes the unit length or meter inside a line")
            chords, after = _vocal_bars(trimmed, int(size))
            if len(chords) != cs._bars_in(trimmed):
                raise RosvotScoreError(f"line {index + 1} of the score holds bars this writer cannot count")
            walked.append((index, key_line, chords, [int(size)] * len(chords), [t for _s, t in after]))
            # a key field after the last bar line stays there and holds for the lines that follow
            key_line = next((t[3:-1] for _s, t in reversed(after) if t.startswith("[K:")), None)
    if not walked:
        raise RosvotScoreError("the score has no Vocal voice")
    total = sum(sum(sizes) for _i, _k, _c, sizes, _a in walked)
    # onsets and offsets on the grid, one voice: a note starts no earlier than the one before ended
    events: List[Tuple[int, int, int]] = []
    cursor = 0
    for pitch, start, stop in sorted(notes, key=lambda n: (n[1], n[2], n[0])):
        if not 0 < pitch < 128:
            continue
        on = max(int(math.floor(start / slot_s + 0.5)), cursor)
        off = min(int(math.floor(stop / slot_s + 0.5)), total)
        if off <= on:
            continue
        events.append((on, off, pitch))
        cursor = off
    if not events:
        raise RosvotScoreError("none of ROSVOT's notes falls inside the score's Vocal bars")
    signature = _signature(cs._first_field(lines[:end + 1], "K"))
    out = list(lines)
    bar_start, at = 0, 0
    for index, key_line, chords, sizes, after in walked:
        if key_line is not None:
            signature = _signature(key_line)
        bars: List[str] = []
        for items, size in zip(chords, sizes):
            low, high = bar_start, bar_start + size
            while at < len(events) and events[at][1] <= low:
                at += 1
            tokens, position, altered = [], low, set()
            # the bar is cut where a chord or an inline field stands, a note across the cut is tied
            cuts = sorted({slot for slot, _t in items} | {0})
            for number, cut in enumerate(cuts):
                seg_low = low + cut
                seg_high = low + cuts[number + 1] if number + 1 < len(cuts) else high
                for slot, text in items:
                    if slot == cut:
                        tokens.append(text)
                        if text.startswith("[K:"):
                            signature = _signature(text[3:-1])
                position = seg_low
                offsets, flats = _key_offsets(signature), signature < 0
                while at < len(events) and events[at][1] <= seg_low:
                    at += 1
                i = at
                while i < len(events) and events[i][0] < seg_high:
                    on, off, pitch = events[i]
                    first, last = max(on, seg_low), min(off, seg_high)
                    if first > position:
                        tokens.append("z" + _length(first - position))
                    tokens.append(_pitch_token(pitch, offsets, flats, altered) + _length(last - first)
                                  + ("-" if off > seg_high else ""))
                    position = last
                    i += 1
                if position < seg_high:
                    tokens.append("z" + _length(seg_high - position))
            bars.append("".join(tokens))
            bar_start = high
        raw = lines[index]
        lead = raw[:len(raw) - len(raw.lstrip())]
        tail = raw[len(raw.rstrip()):]
        closing = "|]" if raw.strip().endswith("|]") else "|"
        # inline fields after the last bar line (`C|[K:G]|`) stay there
        out[index] = lead + "|".join(bars) + ("|" + "".join(after) if after else "") + closing + tail
    report = {"unit": f"{unit.numerator}/{unit.denominator}", "slot_s": round(slot_s, 4),
              "bars": sum(len(c) for _i, _k, c, _s, _a in walked), "notes_heard": sum(1 for n in notes if n[0] != 0),
              "notes_written": len(events)}
    return "\n".join(out), report
