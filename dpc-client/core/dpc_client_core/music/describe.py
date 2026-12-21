"""The source's description by an audio model, for a same-style song (Mike 2026-11-26, option 3 "both": Music
Flamingo listens to the source and writes its style tags, and a section of the source's own codes opens the song;
`similar.py`, ADR-051 row B5).

**What it is for.** Describing, never ranking: the 2026-11-26 live probe found Music Flamingo's descriptions of
takes sensible and its scores flat (10 of 10 on every take, ai-studio `measurements/2026-11-26-live-gpu-probe.md`),
so nothing here scores, orders or judges. The answer fills what the person did not type: the style when the caption
is empty, and each Keep box checked with no value (`params.keep_from_source`). A typed value always wins.

**The describer** is what `[music] describe_alias` (`DPC_MUSIC_DESCRIBE_ALIAS`) chooses: `auto` (the default) is
Music Flamingo 2601 on audio.cpp where its server and package are here and usable, else the alias `music_flamingo`
when that is a loaded provider, else none; `audiocpp` is audio.cpp only (never an alias instead); `none` (or `off`)
turns it off; any other word names a provider alias. An alias must be an
audio-capable llama-server alias (`supports_audio`, `generate_with_audio`), the judge's engine (`qc.py`); its first
call starts the child through the card lease like any local engine, so it waits for a card a running engine holds.

**On audio.cpp** (`[music] describe_alias` `auto` where it is usable, or `audiocpp`; ADR-058): the describer is Music Flamingo 2601, the audio.cpp
package `music_flamingo_2601` (`audiocpp.py`), asked through `POST /v1/tasks/run` with a 16 kHz mono WAV and
`options.instruct` (the question) and `options.max_tokens`; it answers `text`. `AudioCppDescriber` quacks as the
provider `describe_audio` reads, so the windows, the two turns, the parse and the cache are the same. What audio.cpp
lacks is a conversation and a grammar: the earlier turn goes into the instruction as text (`audiocpp_instruction`),
and the JSON is asked for in words, held only by `parse_describe_answer` (a code fence is stripped there, the
answer that is not the schema's fails with the reason). Whether the folded turn keeps the 9 of 9 the real earlier turn
had is not measured. The source is heard whole up to the model's 20 minutes (`AUDIOCPP_CONTEXT`), else in windows.

**Two turns, held to a schema.** The first turn is the model card's own free description (`describe_free_prompt`),
the second the fixed prompt (no text of the person's or of the track's goes into either) with `response_format`
holding `describe_schema()`, which llama-server turns into a grammar (the judge's machinery: b12110
tools/server/server-common.cpp:1384-1396). Why two: asked for the JSON alone (2026-11-29) Music Flamingo answered
vocals none for a sung Russian track, so a same-style song was asked for as instrumental; with its own free
description as the conversation's earlier turn (`earlier_turn` on the provider) it answered 9 of 9 right in CC's
probes — the free ask names the singer, the JSON ask keeps it — at about 12.7 s for a whole song against 4.3–4.6 s
for the single ask. The free answer is the model's text about a recording (it may quote lyrics), so it reaches the
second turn and nothing else: not the record, not the stored document, no log. It may end at its ceiling
(`DESCRIBE_FREE_MAX_TOKENS`) and is passed on as it came; a blank one is warned about and the JSON is asked for
alone — the ask that answered vocals none for a sung track — with the record marked `free_answer_blank` and not kept.
The JSON answer is parsed and checked again key for key (`parse_describe_answer`); an answer that does
not parse is a failed description with the reason, never a guess.

**The answer is data.** It is the model's text about a recording anyone could have made, so it is treated like the
person's own caption: every string is cleaned before it is stored or sent (`clean_text`: no control characters, no
line breaks, no brackets of any kind, no marker brackets, white space made single, cut to its bound). It reaches
yue2.cpp only as the `style` line (a tag list, never an instruction), and a judge that later reads the job's style
fences it as data (`qc._quoted`).

**How much audio fits.** Music Flamingo costs about 25 prompt tokens per audio second (measured 2026-11-26: 1915
prompt tokens for a 30 s take, 4157 for 120 s, through the same llama-server b12110 with the alias's 16384-token
context). A source whose tokens, the two prompts and the two answers fit the context is heard whole — about 554 s
on 16384 tokens: the free answer's ceiling sits in the second turn's context too; a longer one is heard in
`MAX_WINDOWS` windows of `WINDOW_S` (its start, middle and end), each window taking both turns, and the answers are
merged (`merge_answers`): the tags in order of first mention, the tempo the median, the rest the most common answer
(the first window's on a tie). The result names the windows.

**Where it is kept.** By the source's audio hash, in `<DPC home>/music/describe/<hash>.json` (written once per
hash, read by the "Describe source" button and by every job on the same audio), and in each job as its write-once
payload `describe.result.json`. The document's schema word is `dpc.music-describe/2`: one stored under `/1` was
made by the single ask that answered vocals none for a sung track, so it is not read — the audio is asked again; a
description asked for alone (`free_answer_blank`) is not kept either, for a reader would take it for a two-turn one.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
import os
import re
import statistics
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import job_schemas as js
from .audiocpp import MUSIC_FLAMINGO_MAX_AUDIO_S, _without_paths
from .store import music_dir_of

logger = logging.getLogger(__name__)

DESCRIBE_SCHEMA = "dpc.music-describe/2"
DESCRIBE_PAYLOAD = "describe.result.json"
DESCRIBE_DIR_NAME = "describe"
DEFAULT_DESCRIBE_ALIAS = "music_flamingo"
DESCRIBE_OFF_WORDS = ("", "none", "off", "false", "0")
DESCRIBE_SCHEMA_NAME = "music_source_description"
DONE, FAILED, SKIPPED = "done", "failed", "skipped"
CAVEAT = ("Music Flamingo describes the source; it does not rank takes (it scored every take 10/10 in the "
          "2026-11-26 probe), and it can confuse a key with its relative major or minor.")

VOCALS = ("none", "male", "female", "mixed", "choir", "unknown")
BPM_MIN, BPM_MAX = 30, 300
TAGS_MAX = 8
TAG_MAX_CHARS = 40
GENRE_MAX_CHARS = 80
KEY_MAX_CHARS = 20
TIMESIG_MAX_CHARS = 8
MOOD_MAX_CHARS = 80
STYLE_MAX_CHARS = 300
DESCRIBE_MAX_TOKENS = 512          # the answer's bounded size (every string and list is bounded by the schema)
DESCRIBE_FREE_MAX_TOKENS = 512     # the free description's ceiling (CC's probes: 463 tokens for a whole song, cut at
                                   # the ceiling on some 60 s excerpts); it sits in the context of the second turn,
                                   # which is why `plan_windows` reserves it
# Measured on 2026-11-26 (module docstring): about 25 prompt tokens per audio second, and ~1165 for the template.
AUDIO_TOKENS_PER_S = 25
PROMPT_RESERVE_TOKENS = 1500
DEFAULT_CONTEXT = 16384
WINDOW_S = 120.0
MAX_WINDOWS = 3
DECODE_RATE = 16000                # what the audio encoder hears (a Whisper-type encoder at 16 kHz mono)
# The describer on audio.cpp (module docstring). `describe_alias audiocpp` names it by this word, and a record's `alias` says it (the report's `alias` is None).
AUDIOCPP_ALIAS = "audiocpp"
# What the package's file is called in a record's `model` (`audiocpp.MUSIC_FLAMINGO_PACKAGE`).
AUDIOCPP_MODEL = "music-flamingo-2601-q8_0"
# The model's audio limit is 20 minutes (`audiocpp.MUSIC_FLAMINGO_MAX_AUDIO_S`, 1200 * 16000 samples) and its text
# context 32768 positions (the checkpoint's `max_position_embeddings`). `plan_windows` hears a source whole while its
# audio, the prompts and the two answers fit the window it is told: the 20 minutes' tokens less `AUDIOCPP_MARGIN_S`
# plus the same reserves, inside 32768. The margin keeps a source that sits on the limit (an MP3 whose decode carries
# encoder padding past its probed length) in windows rather than refused by the server.
AUDIOCPP_MARGIN_S = 1.0
AUDIOCPP_CONTEXT = (int((MUSIC_FLAMINGO_MAX_AUDIO_S - AUDIOCPP_MARGIN_S) * AUDIO_TOKENS_PER_S) + PROMPT_RESERVE_TOKENS
                    + DESCRIBE_FREE_MAX_TOKENS + DESCRIBE_MAX_TOKENS)
# The longest answer text parsed at all: every string and list of the schema is bounded (a few KiB at most), so more
# than this is not an answer of the schema's, and `ast.literal_eval` is not asked to chew it.
ANSWER_MAX_CHARS = 64 * 1024
AUDIOCPP_RUN_TIMEOUT_S = 900.0     # one call's bound: the audio's prefill, the answer, and (first call) the load is added
DECODE_TIMEOUT_S = 300.0

_SAFE_HASH = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_BRACKETS = str.maketrans({c: " " for c in "[](){}<>"})


class DescribeError(Exception):
    """A description that could not be made; `code` names why (`no_describer`, `describer_not_found`, `no_audio`,
    `decode_failed`, `failed`)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# -- the answer ------------------------------------------------------------------------------


def describe_schema() -> Dict[str, Any]:
    """The JSON schema of the describer's answer: every key required, every string and list bounded, no key beyond
    these. The tempo is an integer (a grammar holds an integer's range, not a number's)."""
    def text(n: int) -> Dict[str, Any]:
        return {"type": "string", "maxLength": n}
    return {
        "type": "object",
        "properties": {
            "genre": text(GENRE_MAX_CHARS),
            "tags": {"type": "array", "maxItems": TAGS_MAX, "items": text(TAG_MAX_CHARS)},
            "instruments": {"type": "array", "maxItems": TAGS_MAX, "items": text(TAG_MAX_CHARS)},
            "vocals": {"type": "string", "enum": list(VOCALS)},
            "bpm": {"type": "integer", "minimum": BPM_MIN, "maximum": BPM_MAX},
            "key": text(KEY_MAX_CHARS),
            "time_signature": text(TIMESIG_MAX_CHARS),
            "mood": text(MOOD_MAX_CHARS),
            "style": text(STYLE_MAX_CHARS),
        },
        "required": ["genre", "tags", "instruments", "vocals", "bpm", "key", "time_signature", "mood", "style"],
        "additionalProperties": False,
    }


def describe_response_format() -> Dict[str, Any]:
    """`response_format` for llama-server (the judge's shape, `qc.judge_response_format`)."""
    return {"type": "json_schema",
            "json_schema": {"name": DESCRIBE_SCHEMA_NAME, "strict": True, "schema": describe_schema()}}


def describe_prompt(window: Optional[Tuple[float, float]] = None) -> str:
    """The fixed instruction; nothing in it comes from the person or the track (module docstring)."""
    part = ("This is an excerpt of a song, from {:.0f} s to {:.0f} s. ".format(*window) if window else
            "This is a whole song. ")
    return (part + "Describe its musical style as one JSON object with exactly these keys: genre (the main genre), "
            "tags (up to 8 short style tags, each a few words), instruments (up to 8, the ones you hear), vocals "
            "(none, male, female, mixed, choir or unknown), bpm (the tempo, a whole number), key (for example "
            "'E minor'), time_signature (for example '4/4'), mood (a few words), style (one comma-separated line of "
            "tags a music generator would take as its style prompt: genre, mood, instruments, vocals, tempo). "
            "Describe only what you hear; write no lyrics and nothing else.")


def describe_free_prompt() -> str:
    """The model card's own free-description prompt, the first turn of the two (module docstring); as probed, and
    nothing in it comes from the person or the track."""
    return ("Describe this track in full detail - tell me the genre, tempo, and key, then dive into the instruments, "
            "production style, and overall mood it creates.")


def clean_text(value: Any, limit: int) -> str:
    """Model text as data (module docstring): printable characters only, no brackets or marker brackets, white
    space made single, at most `limit` characters."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFC", value)
    text = "".join(ch if unicodedata.category(ch)[0] != "C" else " " for ch in text)
    text = text.replace("<<<", " ").replace(">>>", " ").translate(_BRACKETS)
    text = " ".join(text.split())
    return text[:limit].strip(" ,;")


def _clean_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in value if isinstance(value, list) else []:
        t = clean_text(item, TAG_MAX_CHARS)
        if t and t.lower() not in (x.lower() for x in out):
            out.append(t)
    return out[:TAGS_MAX]


_FENCE = re.compile(r"```(?:(?:json|python|py)\b)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def _whole_object(text: str) -> Any:
    inner = (text or "").strip()
    fence = _FENCE.fullmatch(inner)
    if fence:
        inner = fence.group(1).strip()
    if not inner:
        raise DescribeError("failed", "the describer's answer is empty")
    if len(inner) > ANSWER_MAX_CHARS:
        raise DescribeError("failed", f"the describer's answer is {len(inner)} characters, more than the "
                                      f"{ANSWER_MAX_CHARS} a description of the schema's size takes")
    try:
        return json.loads(inner)
    except (ValueError, RecursionError) as exc:
        # Not only `JSONDecodeError`: a number of more than 4300 digits is a plain ValueError, and a deep nesting a
        # RecursionError, both within the size bound above; every one of them ends in `DescribeError`.
        # A model with no grammar (Music Flamingo on audio.cpp) may answer the object in Python's own spelling
        # (single quotes): read as literals only, never evaluated as code. A literal that is no dict of text keys
        # (`{[]: 1}` is a TypeError, `{1: 2}` has a number for a key) is no answer either.
        try:
            obj = ast.literal_eval(inner)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            obj = None
        if isinstance(obj, dict) and all(isinstance(k, str) for k in obj):
            return obj
        if isinstance(exc, json.JSONDecodeError):
            why = f"{exc.msg} at char {exc.pos}"
        elif isinstance(exc, RecursionError):
            why = "it is nested too deeply"
        else:
            why = "a number in it is too long"
        raise DescribeError("failed", f"the describer's JSON does not parse: {why}") from None


def parse_describe_answer(text: str) -> Dict[str, Any]:
    """The answer checked against `describe_schema` key for key and cleaned (`clean_text`); `DescribeError` for
    anything else (a missing or extra key, a wrong type, a tempo out of range, a vocals word not in the list)."""
    obj = _whole_object(text)
    want = set(describe_schema()["required"])
    if not isinstance(obj, dict) or set(obj) != want:
        got = sorted(map(str, obj)) if isinstance(obj, dict) else type(obj).__name__
        raise DescribeError("failed", f"the describer's answer has keys {got}, not {sorted(want)}")
    for k in ("genre", "key", "time_signature", "mood", "style"):
        if not isinstance(obj[k], str):
            raise DescribeError("failed", f"the describer's {k} is not text")
    for k in ("tags", "instruments"):
        if not isinstance(obj[k], list) or not all(isinstance(x, str) for x in obj[k]):
            raise DescribeError("failed", f"the describer's {k} is not a list of text")
    if obj["vocals"] not in VOCALS:
        raise DescribeError("failed", f"the describer's vocals is {obj['vocals']!r}, not one of {', '.join(VOCALS)}")
    bpm = obj["bpm"]
    if not isinstance(bpm, int) or isinstance(bpm, bool) or not BPM_MIN <= bpm <= BPM_MAX:
        raise DescribeError("failed", f"the describer's bpm is {bpm!r}, not a whole number from {BPM_MIN} to {BPM_MAX}")
    return {"genre": clean_text(obj["genre"], GENRE_MAX_CHARS), "tags": _clean_list(obj["tags"]),
            "instruments": _clean_list(obj["instruments"]), "vocals": obj["vocals"], "bpm": bpm,
            "key": clean_text(obj["key"], KEY_MAX_CHARS),
            "time_signature": clean_text(obj["time_signature"], TIMESIG_MAX_CHARS),
            "mood": clean_text(obj["mood"], MOOD_MAX_CHARS), "style": clean_text(obj["style"], STYLE_MAX_CHARS)}


def _most_common(values: Sequence[str]) -> str:
    seen = [v for v in values if v]
    if not seen:
        return ""
    counts: Dict[str, int] = {}
    for v in seen:
        counts[v.lower()] = counts.get(v.lower(), 0) + 1
    best = max(counts.values())
    return next(v for v in seen if counts[v.lower()] == best)


def merge_answers(answers: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """One description from the windows' answers (module docstring)."""
    if len(answers) == 1:
        return dict(answers[0])

    def union(key: str) -> List[str]:
        out: List[str] = []
        for a in answers:
            for t in a[key]:
                if t.lower() not in (x.lower() for x in out):
                    out.append(t)
        return out[:TAGS_MAX]
    vocals = _most_common([a["vocals"] for a in answers if a["vocals"] != "unknown"]) or "unknown"
    return {"genre": _most_common([a["genre"] for a in answers]), "tags": union("tags"),
            "instruments": union("instruments"), "vocals": vocals,
            "bpm": int(round(statistics.median(a["bpm"] for a in answers))),
            "key": _most_common([a["key"] for a in answers]),
            "time_signature": _most_common([a["time_signature"] for a in answers]),
            "mood": _most_common([a["mood"] for a in answers]), "style": answers[0]["style"]}


def plan_windows(source_s: float, context: Optional[int]) -> List[Tuple[float, float]]:
    """The whole source when its audio, the two prompts and the two answers fit `context`, else `MAX_WINDOWS`
    windows of `WINDOW_S` at its start, middle and end (fewer when they would overlap)."""
    ctx = int(context) if isinstance(context, int) and context > 0 else DEFAULT_CONTEXT
    room_s = (ctx - PROMPT_RESERVE_TOKENS - DESCRIBE_FREE_MAX_TOKENS - DESCRIBE_MAX_TOKENS) / AUDIO_TOKENS_PER_S
    if source_s <= room_s:
        return [(0.0, round(source_s, 3))]
    w = min(WINDOW_S, max(10.0, room_s))
    starts = [0.0, max(0.0, source_s / 2 - w / 2), max(0.0, source_s - w)]
    out: List[Tuple[float, float]] = []
    for s in starts[:MAX_WINDOWS]:
        if not out or s >= out[-1][1]:
            out.append((round(s, 3), round(min(source_s, s + w), 3)))
    return out


# -- what the description fills ------------------------------------------------------------------

_VOCALS_WORDS = {"none": "instrumental", "male": "male vocals", "female": "female vocals", "mixed": "mixed vocals",
                 "choir": "choir"}
_BPM_MENTION = re.compile(r"\b(\d{1,3}(?:\.\d+)?)\s*bpm\b", re.IGNORECASE)
_KEY_TAG = re.compile(r"^([A-G])([#b♯♭]?)\s*((?i:major|minor|maj|min)|m)$")
_TIMESIG_TAG = re.compile(r"^(?:(\d+/\d+)(?:\s+time)?|(\d+)\s+time)$", re.IGNORECASE)
_VOCALS_POS_TAG = re.compile(r"^(?:(?:male|female|mixed|with|lead|backing)\s+)?vocals?$|^choir$", re.IGNORECASE)
_VOCALS_NEG_TAG = re.compile(r"^(?:instrumental|no\s+vocals?|without\s+vocals?)$", re.IGNORECASE)
_VOCALS_POS_IN_TEXT = re.compile(
    r"\b(?:(?:male|female|mixed|with|lead|backing)\s+)?(?<!\bno\s)(?<!\bwithout\s)(?:vocals?|choir)\b",
    re.IGNORECASE,
)
_VOCALS_NEG_IN_TEXT = re.compile(r"\b(?:instrumental|no\s+vocals?|without\s+vocals?)\b", re.IGNORECASE)


def keep_value(key: str, answer: Mapping[str, Any]) -> Any:
    """The value the description gives a kept attribute (`job_schemas.KEEP_FROM_SOURCE_KEYS`), in `keep`'s own
    shape (bpm an integer, vocals `vocals` or `instrumental`), or None when it gives none."""
    if key == "genre":
        return answer.get("genre") or None
    if key == "bpm":
        return answer.get("bpm")
    if key == "key":
        return answer.get("key") or None
    if key == "timesig":
        return answer.get("time_signature") or None
    if key == "mood":
        return answer.get("mood") or None
    if key == "vocals":
        v = answer.get("vocals")
        return None if v in (None, "unknown") else ("instrumental" if v == "none" else "vocals")
    return None


def _keep_words(key: str, value: Any, answer: Optional[Mapping[str, Any]] = None) -> str:
    """A kept value as the style words the form builds from Keep (musicSimilar.ts `captionFromKeep`)."""
    if key == "bpm":
        return f"{value} BPM"
    if key in ("timesig", "timesignature"):
        text = str(value).strip()
        return text if re.search(r"\btime$", text, re.IGNORECASE) else f"{text} time"
    if key == "vocals":
        if answer is not None:
            return _VOCALS_WORDS.get(str(answer.get("vocals")), "with vocals")
        return "instrumental" if str(value).strip().lower() == "instrumental" else (
            "with vocals" if str(value).strip().lower() == "vocals" else str(value)
        )
    return str(value)


def _typed_keep_value(key: str, raw: Any) -> Any:
    """Clean one typed `params.keep` value, or None if empty/invalid."""
    if raw is None or isinstance(raw, bool):
        return None
    if key == "bpm":
        if isinstance(raw, int):
            return raw if raw > 0 else None
        if isinstance(raw, str) and raw.strip().isdigit():
            n = int(raw.strip())
            return n if n > 0 else None
        return None
    text = " ".join(str(raw).split()).strip(" ,;")
    return text or None


def _normalize_key_tag(text: str) -> Optional[Tuple[str, str]]:
    """Normalized `(tonic, 'major'|'minor')` for a standalone key tag, or None."""
    m = _KEY_TAG.fullmatch(text.strip())
    if not m:
        return None
    accidental = {"♯": "#", "♭": "b"}.get(m.group(2), m.group(2))
    mode = "minor" if m.group(3).lower() in ("m", "min", "minor") else "major"
    return m.group(1) + accidental, mode


def _timesig_of_tag(text: str) -> Optional[str]:
    """Normalized meter token (`3/4`, `4`) for a standalone time-signature tag, or None."""
    m = _TIMESIG_TAG.fullmatch(text.strip())
    return (m.group(1) or m.group(2)).lower() if m else None


def _has_token(text: str, words: str) -> bool:
    """Case-insensitive match for `words` not bounded by word, slash, or hyphen characters."""
    if not text or not words:
        return False
    return re.search(rf"(?<![\w/-]){re.escape(words)}(?![\w/-])", text, re.IGNORECASE) is not None


def _replace_comma_tag(text: str, predicate: Callable[[str], bool], replacement: str) -> Tuple[str, bool]:
    """Replace the first comma-separated tag matching `predicate` with `replacement` and drop duplicates."""
    tags = [t.strip() for t in text.split(",") if t.strip()]
    out: List[str] = []
    replaced = False
    for tag in tags:
        if predicate(tag):
            if not replaced:
                out.append(replacement)
                replaced = True
        else:
            out.append(tag)
    return ", ".join(out), replaced


def _apply_tag_keep(caption_text: str, parts: List[str], words: str,
                    parse_tag: Callable[[str], Any], want: Any) -> str:
    """Update a matching comma tag in `caption_text` or append `words` when absent."""
    tags = [t.strip() for t in caption_text.split(",") if t.strip()]
    if want is not None and any(parse_tag(t) == want for t in tags):
        return caption_text
    if any(parse_tag(t) is not None for t in tags):
        updated, _ = _replace_comma_tag(caption_text, lambda t: parse_tag(t) is not None, words)
        return updated
    if not _has_token(caption_text, words) and not _has_token(", ".join(parts), words):
        parts.append(words)
    return caption_text


def _apply_typed_keep(caption_text: str, parts: List[str], key: str, value: Any) -> str:
    """Apply one typed `params.keep` attribute to `caption_text` / `parts`, overriding conflicts."""
    words = _keep_words(key, value)
    if key == "bpm":
        matches = list(_BPM_MENTION.finditer(caption_text))
        if matches:
            if all(abs(float(m.group(1)) - float(value)) < 1e-6 for m in matches):
                return caption_text
            return _BPM_MENTION.sub(words, caption_text)
        if not _has_token(", ".join(parts), words):
            parts.append(words)
        return caption_text
    if key in ("key", "keyscale"):
        return _apply_tag_keep(caption_text, parts, words, _normalize_key_tag, _normalize_key_tag(words))
    if key in ("timesig", "timesignature"):
        norm = re.sub(r"\s+time$", "", str(value).strip(), flags=re.IGNORECASE).lower()
        return _apply_tag_keep(caption_text, parts, words, _timesig_of_tag, norm)
    if key == "vocals":
        low = str(value).strip().lower()
        if low == "instrumental":
            if _VOCALS_NEG_IN_TEXT.search(caption_text):
                return caption_text
            caption_text, replaced = _replace_comma_tag(
                caption_text, lambda t: _VOCALS_POS_TAG.fullmatch(t) is not None, "instrumental"
            )
            if not replaced and not _has_token(", ".join(parts), "instrumental"):
                parts.append("instrumental")
            return caption_text
        if low == "vocals":
            if _VOCALS_POS_IN_TEXT.search(caption_text):
                return caption_text
            caption_text, replaced = _replace_comma_tag(
                caption_text, lambda t: _VOCALS_NEG_TAG.fullmatch(t) is not None, "with vocals"
            )
            if not replaced and not _has_token(", ".join(parts), "with vocals"):
                parts.append("with vocals")
            return caption_text
    if not _has_token(caption_text, words) and not _has_token(", ".join(parts), words):
        parts.append(words)
    return caption_text


def _already_mentioned(caption_text: str, parts: Sequence[str], key: str, value: Any,
                       answer: Mapping[str, Any]) -> bool:
    """Whether `caption_text` or `parts` already names the describer-filled attribute."""
    joined_parts = ", ".join(parts)
    words = _keep_words(key, value, answer)
    if key == "bpm":
        return bool(_BPM_MENTION.search(caption_text) or _BPM_MENTION.search(joined_parts))
    if key == "key":
        if _has_token(caption_text, words) or _has_token(joined_parts, words):
            return True
        return any(_normalize_key_tag(t) is not None for t in caption_text.split(",") if t.strip())
    if key == "timesig":
        norm = str(value).strip().lower()
        if _has_token(caption_text, words) or _has_token(joined_parts, words):
            return True
        return any(_timesig_of_tag(t) == norm for t in caption_text.split(",") if t.strip())
    if key == "vocals":
        return bool(_VOCALS_POS_IN_TEXT.search(caption_text) or _VOCALS_NEG_IN_TEXT.search(caption_text)
                    or _has_token(joined_parts, words))
    return _has_token(caption_text, words) or _has_token(joined_parts, words)


def merged_style(params: Mapping[str, Any], answer: Optional[Mapping[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """The style a same-style song on yue2.cpp sends, and what was done: the person's caption when typed, else
    the description's style line; then typed `params.keep` values (winning over the describer and
    `keep_from_source`, updating conflicting tags and avoiding duplicates); then each remaining
    `keep_from_source` value the description gives, as the form's Keep words, unless the style already names it.
    The caption as sent (`job_schemas.song_caption_sent`, the theme of new lyrics with it) stays first and whole.
    When the style is the description's own line, its genre and mood are already in it in other words (the live
    probe: "Acoustic folk, singer-songwriter, ..." then "Acoustic Folk / Singer-Songwriter" again), so only the
    tempo, key, time signature and vocals are added from `keep_from_source`. `said` records the filled values
    and what had none."""
    raw_caption = params.get("caption") or ""
    from_describer = not raw_caption.strip()
    filled: Dict[str, Any] = {}
    missing: List[str] = []
    parts: List[str] = []
    line = ""
    if from_describer:
        line = (answer or {}).get("style") or ""
        if not line and answer:
            line = ", ".join(x for x in [answer.get("genre") or "", *(answer.get("tags") or [])] if x)
        caption_text = " ".join(line.split())
    else:
        caption_text = " ".join(str(raw_caption).split())

    raw_keep = params.get("keep") if isinstance(params.get("keep"), Mapping) else {}
    ordered_keys = (*js.KEEP_KEYS, *(k for k in raw_keep if k not in js.KEEP_KEYS))
    typed_keep: Dict[str, Any] = {}
    for key in ordered_keys:
        if key not in raw_keep:
            continue
        cleaned = _typed_keep_value(key, raw_keep[key])
        if cleaned is None:
            continue
        typed_keep[key] = cleaned
        caption_text = _apply_typed_keep(caption_text, parts, key, cleaned)

    for key in params.get("keep_from_source") or []:
        if key in typed_keep:
            continue
        value = keep_value(key, answer or {})
        if value is None:
            missing.append(key)
            continue
        filled[key] = value
        if line and key in ("genre", "mood"):
            continue
        if not _already_mentioned(caption_text, parts, key, value, answer or {}):
            parts.append(_keep_words(key, value, answer or {}))

    base = js.song_caption_sent(caption_text, params.get("lyrics_theme")) if caption_text else (
        js.song_caption_sent("", params.get("lyrics_theme")) if params.get("lyrics_theme") else ""
    )
    style = ", ".join(x for x in [base.strip(" ,"), *parts] if x)
    said = {"style_from": "describer" if from_describer else "typed", "keep_filled": filled,
            "keep_without_value": missing}
    return style, said


def needs_describer(params: Mapping[str, Any]) -> bool:
    """Whether a same-style job asks anything of the describer: an empty caption or a Keep box with no value."""
    return not (params.get("caption") or "").strip() or bool(params.get("keep_from_source"))


# -- the cache by audio hash ------------------------------------------------------------------


def cache_path(dpc_home: Path, content_hash: str) -> Optional[Path]:
    """`<music>/describe/<hash>.json` (the hash's colon a dash), or None for a hash that is not a safe name."""
    name = str(content_hash or "").replace(":", "-")
    if not _SAFE_HASH.match(name):
        return None
    return music_dir_of(dpc_home) / DESCRIBE_DIR_NAME / f"{name}.json"


def read_cached(dpc_home: Path, content_hash: Optional[str]) -> Optional[Dict[str, Any]]:
    """A kept `done` description of this audio, or None. A description asked for alone (`free_answer_blank`) counts as
    not kept: nothing writes one any more, and the read stays safe if one is ever found."""
    path = cache_path(dpc_home, content_hash) if content_hash else None
    if path is None:
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(doc, dict) or doc.get("schema") != DESCRIBE_SCHEMA or doc.get("status") != DONE
            or doc.get("source_content_hash") != content_hash or not isinstance(doc.get("answer"), dict)
            or doc.get("free_answer_blank")):
        return None
    return doc


def write_cached(dpc_home: Path, doc: Mapping[str, Any]) -> None:
    """Keep a `done` description by its audio hash (atomically; an existing one is replaced only by `refresh`).
    A description whose JSON was asked for alone (`free_answer_blank`) is not kept: a reader would take it for a
    two-turn one, for `read_cached` compares the schema word only."""
    path = cache_path(dpc_home, doc.get("source_content_hash") or "")
    if path is None or doc.get("status") != DONE or doc.get("free_answer_blank"):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.stem + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def answer_sha256(doc: Mapping[str, Any]) -> str:
    """The hash of a description's answer as stored (the take's provenance names it)."""
    raw = json.dumps(doc.get("answer") or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


# -- the call ------------------------------------------------------------------------------------

Decoder = Callable[[Path, Path, Optional[float], Optional[float]], None]


def ffmpeg_window_decoder(ffmpeg: Optional[str] = None) -> Decoder:
    """Decode `src` (or `[start, start + length)` of it) to a 16 kHz mono 16-bit WAV at `dest` with ffmpeg: what the
    audio encoder hears, a small upload. Blocking; `DescribeError("decode_failed")` on a failure. The child goes
    through `run_probe`, so the process registry sees it (ADR-046 point 5) and it gets the console, ceiling and
    bounded waits every child gets."""
    import shutil
    import subprocess

    from ..dpc_agent.tools.process import run_probe

    def decode(src: Path, dest: Path, start: Optional[float], length: Optional[float]) -> None:
        exe = ffmpeg or shutil.which("ffmpeg")
        if not exe:
            raise DescribeError("decode_failed", "ffmpeg is not on PATH; the source is decoded with it for the "
                                                 "describer (install ffmpeg)")
        cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        if start:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(src)]
        if length:
            cmd += ["-t", f"{length:.3f}"]
        cmd += ["-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(DECODE_RATE), "-c:a", "pcm_s16le", "-f", "wav",
                str(dest)]
        try:
            result = run_probe(cmd, launcher="device_probe", timeout=DECODE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise DescribeError("decode_failed", f"decoding the source took longer than {DECODE_TIMEOUT_S:g} s")
        except OSError as exc:
            # The error names the executable and may name the files: cleaned as the stderr is.
            raise DescribeError("decode_failed", "ffmpeg could not be run: "
                                                 + _without_paths(f"{type(exc).__name__}: {exc}", src, dest, exe))
        if result.returncode != 0 or not dest.is_file():
            # Cleaned whole, then cut: a cut first could leave the tail of a path the cleaning no longer knows.
            err = _without_paths((result.stderr or b"").decode("utf-8", errors="replace"), src, dest,
                                 exe).strip()[-300:]
            raise DescribeError("decode_failed", f"ffmpeg could not decode the source (rc {result.returncode}): {err}")
    return decode


def _model_of(provider: Any, alias: str) -> str:
    model = getattr(provider, "model", None)
    if isinstance(model, str) and model:
        return model
    gguf = (getattr(provider, "config", None) or {}).get("gguf_path")
    return Path(gguf).stem if gguf else alias


def _context_of(provider: Any) -> Optional[int]:
    ask = getattr(provider, "server_window", None)
    try:
        n = ask() if callable(ask) else None
    except Exception:
        n = None
    return n if isinstance(n, int) and n > 0 else None


def _usage(provider: Any) -> Dict[str, Any]:
    get = getattr(provider, "get_last_usage", None)
    try:
        usage = get() if callable(get) else None
    except Exception:
        usage = None
    if not isinstance(usage, Mapping):
        return {}
    keep = ("prompt_tokens", "completion_tokens", "finish_reason", "elapsed_s")
    return {k: usage.get(k) for k in keep if k in usage}


async def describe_audio(provider: Any, alias: str, source: Path, *, source_s: float, content_hash: Optional[str],
                         work_dir: Path, decode: Optional[Decoder] = None,
                         to_thread: Optional[Callable[..., Awaitable[Any]]] = None) -> Dict[str, Any]:
    """Describe the audio file `source` (`source_s` seconds long) with `provider` and answer the record (module
    docstring): `{schema, status: done, source_content_hash, alias, model, described_at, whole, windows, usage,
    answer, caveat}`, and `free_answer_blank: True` when a window's free answer was blank (the JSON was asked for alone;
    warned about, and the description is not kept). Each window is asked twice, the free description then the JSON
    under the schema, so `usage` has one entry per window with both calls (`free`, `json`); the free answer itself
    is kept nowhere but the conversation (module docstring). `DescribeError` for a provider that takes no audio, a
    decode that failed, or an answer that is not the schema's (with the reason)."""
    import asyncio
    run = to_thread or asyncio.to_thread
    supports = getattr(provider, "supports_audio", None)
    generate = getattr(provider, "generate_with_audio", None)
    if not callable(supports) or not callable(generate) or not supports():
        raise DescribeError("no_audio", f"alias {alias!r} takes no audio (a llama-server alias with mmproj_kind audio "
                                        "is the describer's engine)")
    decode = decode or ffmpeg_window_decoder()
    windows = plan_windows(float(source_s), _context_of(provider))
    whole = len(windows) == 1 and windows[0][0] == 0.0
    work_dir.mkdir(parents=True, exist_ok=True)
    answers: List[Dict[str, Any]] = []
    usage: List[Dict[str, Any]] = []
    free_answer_blank = False
    for i, (start, end) in enumerate(windows):
        wav = work_dir / f"describe.w{i}.wav.part"
        json_prompt = describe_prompt(None if whole else (start, end))
        try:
            await run(decode, source, wav, None if whole else start, None if whole else round(end - start, 3))
            try:
                free_prompt = describe_free_prompt()
                first = await generate(free_prompt, wav, max_tokens=DESCRIBE_FREE_MAX_TOKENS, temperature=0.0)
                free_usage = _usage(provider)                    # read now: the next call resets it
                earlier = {"prompt": free_prompt, "answer": (first or "").strip()}
                if earlier["answer"]:
                    extra = {"earlier_turn": earlier}
                else:
                    # The single ask is the one that mishears a sung track (module docstring): said, and not kept.
                    extra = {}
                    free_answer_blank = True
                    logger.warning("music: the describer's free answer for %s, window [%s, %s), was blank, so the "
                                   "JSON was asked for alone (the single ask that answered vocals none for a sung "
                                   "track); the description is not kept",
                                   content_hash if content_hash is not None else f"a {source_s:g} s source",
                                   start, end)
                text = await generate(json_prompt, wav, max_tokens=DESCRIBE_MAX_TOKENS, temperature=0.0,
                                      response_format=describe_response_format(), **extra)
            except Exception as exc:
                # The reason reaches a peer and the log: an engine's or ffmpeg's message may quote the files it was given.
                raise DescribeError("failed", _without_paths(f"{type(exc).__name__}: {exc}", source, wav, work_dir)[:500]) from exc
        finally:
            try:
                wav.unlink()
            except OSError:
                pass
        try:
            answers.append(parse_describe_answer(text))
        except DescribeError as exc:
            cut = _usage(provider).get("finish_reason") == "length"
            raise DescribeError("failed", ("the answer was cut at the token ceiling; " if cut else "") + exc.message)
        usage.append({"free": free_usage, "json": _usage(provider)})
    record = {"schema": DESCRIBE_SCHEMA, "status": DONE, "source_content_hash": content_hash, "alias": alias,
              "model": _model_of(provider, alias), "described_at": _now(), "whole": whole,
              "windows": [{"start_s": s, "end_s": e} for s, e in windows], "source_s": round(float(source_s), 3),
              "usage": usage, "answer": merge_answers(answers), "caveat": CAVEAT}
    if free_answer_blank:
        record["free_answer_blank"] = True
    return record


# -- the describer on audio.cpp -------------------------------------------------------------------


def audiocpp_instruction(prompt: str, *, response_format: Optional[Mapping[str, Any]] = None,
                         earlier_turn: Optional[Mapping[str, Any]] = None) -> str:
    """The one instruction audio.cpp's Music Flamingo takes (`options.instruct`) for what the llama-server provider
    takes as a conversation: the earlier turn (the free description and the question it answered) is written into the
    instruction, and a `response_format` becomes words, for audio.cpp has no grammar (module docstring). Nothing here
    comes from the person or the track but the model's own earlier answer."""
    text = prompt
    if earlier_turn and str(earlier_turn.get("answer") or "").strip():
        text = (f"Earlier you were asked: {earlier_turn.get('prompt') or ''}\nYou described this recording like "
                f"this:\n{str(earlier_turn['answer']).strip()}\n\nNow, about the same recording. {prompt}")
    if response_format:
        text += (" Answer with the JSON object only: no code fence, and no text before or after it, with double quotes"
                 " as JSON has them. " + _schema_in_words())
    return text


def _schema_in_words() -> str:
    """`describe_schema` as words, for a model with no grammar: the keys, what each holds, and the one closed list."""
    schema = describe_schema()
    parts = []
    for key in schema["required"]:
        spec = schema["properties"][key]
        if "enum" in spec:
            parts.append(f"{key} (exactly one of: {', '.join(spec['enum'])})")
        elif spec["type"] == "array":
            parts.append(f"{key} (a list of short texts)")
        elif spec["type"] == "integer":
            parts.append(f"{key} (a whole number from {spec['minimum']} to {spec['maximum']})")
        else:
            parts.append(f"{key} (text)")
    return "Its keys, all of them and no others: " + "; ".join(parts) + "."


def audiocpp_request(prompt: str, *, max_tokens: int, temperature: float = 0.0,
                     response_format: Optional[Mapping[str, Any]] = None,
                     earlier_turn: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The `request` of `POST /v1/tasks/run` (app/cli/request.cpp `build_request_from_json`) for one call: the
    instruction and the answer's ceiling as `options` (audio.cpp's `instruct` and `max_tokens`,
    src/models/audio_flamingo/session.cpp). Greedy decoding is the model's default (`do_sample` false), so a
    temperature of 0 sends none; above 0 it samples at that temperature (audio.cpp refuses one it cannot use)."""
    options: Dict[str, Any] = {"instruct": audiocpp_instruction(prompt, response_format=response_format,
                                                                earlier_turn=earlier_turn),
                               "max_tokens": int(max_tokens)}
    if temperature and temperature > 0:
        options["do_sample"] = True
        options["temperature"] = float(temperature)
    return {"options": options}


class AudioCppDescriber:
    """Music Flamingo 2601 on audio.cpp, as `describe_audio` reads a provider (`supports_audio`,
    `generate_with_audio`, `server_window`, `get_last_usage`, `model`). `ask(wav, request)` runs one request on the
    server, already started and under the card (`MusicCommandsMixin._music_describe_on_audiocpp` holds both for the
    whole description), and answers the server's result."""

    def __init__(self, ask: Callable[[Path, Dict[str, Any]], Awaitable[Mapping[str, Any]]],
                 model: str = AUDIOCPP_MODEL):
        self._ask = ask
        self.model = model
        self._usage: Dict[str, Any] = {}

    def supports_audio(self) -> bool:
        return True

    def server_window(self) -> int:
        return AUDIOCPP_CONTEXT

    def get_last_usage(self) -> Dict[str, Any]:
        return dict(self._usage)

    async def generate_with_audio(self, prompt: str, audio: Path, *, max_tokens: int = DESCRIBE_MAX_TOKENS,
                                  temperature: float = 0.0, response_format: Optional[Mapping[str, Any]] = None,
                                  earlier_turn: Optional[Mapping[str, Any]] = None) -> str:
        self._usage = {}
        result = await self._ask(Path(audio), audiocpp_request(
            prompt, max_tokens=max_tokens, temperature=temperature, response_format=response_format,
            earlier_turn=earlier_turn))
        text = result.get("text")
        if not isinstance(text, str):
            raise ValueError("audio.cpp's answer has no text")
        timing = result.get("timing")
        wall = timing.get("wall_ms") if isinstance(timing, Mapping) else None
        if isinstance(wall, (int, float)) and not isinstance(wall, bool) and wall >= 0:
            self._usage = {"elapsed_s": round(wall / 1000.0, 3)}     # the server counts no tokens
        return text


def skipped(reason: str, content_hash: Optional[str] = None) -> Dict[str, Any]:
    """The record of a description that did not run, with why (shown on the job and kept in its payload)."""
    return {"schema": DESCRIBE_SCHEMA, "status": SKIPPED, "source_content_hash": content_hash, "reason": reason,
            "answer": None, "described_at": _now()}


def failed(reason: str, alias: Optional[str], content_hash: Optional[str] = None) -> Dict[str, Any]:
    """The record of a description that ran and failed (never cached)."""
    return {"schema": DESCRIBE_SCHEMA, "status": FAILED, "source_content_hash": content_hash, "alias": alias,
            "reason": reason[:500], "answer": None, "described_at": _now()}


def seconds_or_none(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) \
        and value > 0 else None
