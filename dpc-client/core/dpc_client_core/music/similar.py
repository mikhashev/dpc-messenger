"""Song jobs from a source track: Same style (`generate_similar`), Cover (`cover`) and a new song from a
track's lyrics (`generate_from_lyrics`); SPEC flows 10, 15, 17 and 21, ADR-051 row B5.

Each makes `new_track` takes, like `generate_from_text`: one per variant, registered in the library as
`generated` entries with a lineage back to the source (so they join the Generated list), the source's
versions untouched. The params are `job_schemas.normalize_params_song`; the door refuses what cannot
run (`listen_only_source`, `track_not_ready`, `missing_lyrics`).

**What each engine does** (read in the engines' source, ADR-051 B5):

- `generate_similar` and `generate_from_lyrics` on acestep.cpp: **withdrawn** (Mike's call, 2026-12-21: their quality is
  poor; `job_schemas.ACESTEP_WITHDRAWN_SONG_TYPES`). The door refuses them and `run_song_job` refuses a queued one; the
  code below is not deleted yet. They were text2music, `/lm` then `/synth`, the
  from-text path (`MusicJobRunner._produce`). The caption is the person's (built from the kept
  attributes); a kept BPM, key and time signature go to the LM as its metadata (`bpm`, `keyscale`,
  `timesignature`), which it never overwrites. Lyrics: reuse sends the lines, none `[Instrumental]`, new
  the given lines or "" (the LM writes them, steered by `lyrics_theme` in the caption). Every acestep.cpp
  body, a cover's too, names the `vocal_language` of its lyrics when there is one to name
  (`runner.vocal_language_for`); new lyrics the LM writes take the source track's (`_source_language`). With
  `reference:
  audio` the source is sent to `/synth` as `ref_audio`, acestep.cpp's timbre reference
  (`src/pipeline-synth.cpp` `run_text2music`, `ops_encode_timbre`): whether it steers the style beyond
  timbre is not verified.
- `generate_from_lyrics` on yue2.cpp: one `/synth` per variant with the lines, the from-text path
  (`MusicJobRunner._produce_yue2`).
- `generate_similar` on yue2.cpp, the default (Mike 2026-11-26, option 3 "both"), `_same_style_on_yue2`: while the
  job is queued, the describer (`describe.py`, Music Flamingo by default) listens to the source and its answer
  fills what the person did not type (the style when the caption is empty, each Keep box checked with no value;
  typed values win), written as payload `describe.result.json` and kept by the audio's hash; skipped, with the
  reason recorded, when nothing is asked of it. On the card, yue2.cpp's audio tokenizer (`POST /tokenize`, served
  when the server runs with `--tokenizer`) turns the source into its semantic codes (25 a second), written as
  payload `tokenize.result.json` and kept by the audio's hash. Each variant's `/synth` carries the merged style,
  the lyrics as on the from-text path, the codes as `source_tokens` with the section as `source_start` /
  `source_end` (`params.source_section`, the first 30 s by default), `cot` off (a continuation without a score
  renders without one), `cfg_scale` `SIMILAR_CFG_SCALE` and `duration` = section + the new part (yue2.cpp counts
  the section in the length, src/pipeline.h:378-385). The section opens each take and is rendered in it in the
  model's own sound, so it is cut off before the take is stored, then a `PROMPT_CUT_FADE_MS` fade-in; stage-1 QA
  measures the cut take against the new part's length (a cap, as every yue2 take). Whether the source's sound
  carries into the continuation is not verified (re-rendering a recording's codes comes out in the model's own
  voice: ai-studio research-singing-voice.md).

  **The section's words and the cut at our first line** (Mike's call, DPC Project team chat 410, 2026-12-17, after
  three rounds of measurement on 2026-12-16/17: the model continues a sung section by singing the section's own
  words, so a take sang the job's lyrics in no recognisable language). Each `/synth` carries `cfg_scale` 2.0
  (yue2.cpp's own is 1.01 with `cot` off, ec23c8f src/prompt.h:135). With `section_words_first` (on by default) DPC's
  local Whisper hears the section in windows of at most `SECTION_WINDOW_MAX_S` (one 30 s window heard only the
  first two words), drops its subtitle-credit hallucinations (`lyrics_filter.drop_reason`) and puts the lines it
  heard first in the lyrics sent, under a `[verse]` tag (`_section_words`, payload `section_words.result.json`); no
  words heard, the lyrics go as they are, and the take's `song.section_words` says so. When the job has lyrics,
  every take is heard by Whisper after its section before it is stored (`hear_takes`): it is cut where the job's
  first line begins (`measured_cut`: the first two heard words in a row that are two words in a row of the first
  line, `FIRST_LINE_LEAD_S` before it, a first word more than `FIRST_LINE_MAX_GAP_S` before the next placed that
  far before it), else at the section's length, and `song.prompt_cut` records which; the share of the lyric's
  distinct words heard in the cut take is its QC `lyrics_heard`, and the job's takes are ranked by it
  (`qc.rank_takes`). Whisper runs inside the job's own use of the card (`runner._transcribe_in_the_jobs_use`).
- `generate_similar` on audio.cpp (`_same_style_on_audiocpp`), where audio.cpp can run it (the YuE2 package for the
  backbone and the YuE2 audio tokenizer's package are both here, `runner.yue2_on_audiocpp`; an RS-FTW backbone only
  there): the same describer, section words, cut and hearing, but audio.cpp normalises the codes over the whole file it
  is given, so the section is cut into its own WAV and the YuE2 session tokenizes that alone (`stop_after` `prefix`,
  `semantic_prefix_audio`); the codes are the payload `tokenize.result.json` (the same name and `{"codes": ...}` shape as
  yue2.cpp's, kept across jobs by the section WAV's sha256 and the tokenizer's), and each variant's `/v1/tasks/run`
  carries them as `options.semantic_prefix` with the cot off, `guidance_scale` `SIMILAR_CFG_SCALE`, a floor of the
  section's frames plus the least new music and a cap of the section plus the new part (the forced frames count in both).
- `cover` on acestep.cpp: `task_type: cover`, the source as the `audio` part of one `/synth` with every
  variant, no LM (`run_cover`: the source is VAE-encoded and degraded by an FSQ round trip, the caption
  steers the style); `cover_strength` is `audio_cover_strength`. The take is as long as the source.
- `cover` on acestep.cpp's rival, ACE-Step 1.5 Turbo on audio.cpp, when the server and the package are here (the one rule
  `audiocpp.ace_step_audiocpp_problem`, decided once per run): route `cover` (the FSQ cover tokenizer, no planner), the
  source as the run's 48 kHz stereo WAV (`run_task(source=...)`), the caption as `text`, the lyrics, the language by
  the same rule, `options.audio_cover_strength` (the job's `cover_strength`) and the kept bpm, key and time signature as
  options, one run per variant at seed `seed + i`. The take is as long as the source (QA mode `same`, the same
  tolerance: both engines render whole 1920-sample latent frames).
- `cover` on yue2.cpp, the default (Mike 2026-11-26), Ruach Studio's cover chain (`cover_score.py`):
  the source is heard levelled when it is too loud for the transcriber; SheetSage2 transcribes it to an
  ABC score (`POST /transcribe`, served when the server runs with `--transcriber`; `melody_only` for
  `cot` melody, the default), written as payload `transcribe.result.json`; `vocal_only` keeps the
  score's Vocal voice; the style's tempo and key are made to agree with the score; the lyrics' blocks
  take the score's section tags by the track's line times (Match sections); each variant's `/synth`
  carries the score as `abc`, and the source's length as `duration` plus a semantic `min_tokens` at the
  source's own length (`yue2_cover_length`; Ruach's is a second under it), through the from-text yue2
  path. QA measures every cover against its source's length (mode `same`, `COVER_SAME_TOLERANCE_S`).
- A web track's audio comes through `web_sources.fetch_audio` (the streaming integration's one place),
  which today raises `web_source_pending_integration`; the door says so first.

**One job.** Before the card: the source is looked up in the library (gone, or its audio hash changed
since the proposal: `unsupported` with the reason); a job that sends audio decodes the source with
ffmpeg to a 48 kHz stereo 24-bit WAV (`generated/<job>/source.wav.part`, the edit control's decoder);
payload `song.request.json` (the type, the relation, the source's ids and the decoded audio's sha256,
the caption and lyrics as sent, the seed) is written, then the engine payloads. A resumed job must
decode to the same audio. On the card the job holds the engine's lease like any music job. Takes go
through the runner's shared take path (`_store_take`: FLAC, lossless check, loudness, stage-1 QA,
`mp.qc/1`, provenance, library) dressed by `SongDress`: the title ("Cover of ..."), the library
lineage (SPEC §4: relation, source_track_id, source_name, caption, engine), and the provenance record's
`relation`, `parents` (the source, like an edit's base) and `song` block; the source's licence joins the
take's when its audio or its own stored lyrics (`lyrics_source: stored`) went in. DPC's temp files of a
job (`TEMP_PARTS`) are removed when it ends and swept at runner start (`sweep_temp_parts`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import cover_score as cs
from .capabilities import AUDIOCPP_KEY
from . import describe
from . import job_schemas as js
from . import lyrics_filter
from . import provenance as prov
from . import qc as qc_
from . import rosvot_score as rs
from . import vocal_language
from . import web_sources
from .acestep import MODEL_FILES
from .engine_base import MusicEngineError
from .jobs import MusicJobError

logger = logging.getLogger(__name__)

SONG_PAYLOAD = "song.request.json"
SONG_SCHEMA = "dpc.song-job/1"
TRANSCRIBE_PAYLOAD = "transcribe.result.json"
ROSVOT_PAYLOAD = "rosvot.notes.json"
TOKENIZE_PAYLOAD = "tokenize.result.json"
TOKENS_DIR_NAME = "tokens"
# The cut of a same-style take's opening section: a short fade-in at the cut, so the take does not start mid-wave.
PROMPT_CUT_FADE_MS = 10.0
# The least new music a continuation is asked to write after its section (`semantic_sampling.min_tokens`, which
# yue2.cpp counts after the section and holds under its budget, src/pipeline.h:386-387): the end token right after
# the section would leave nothing once it is cut.
SIMILAR_MIN_NEW_S = 10.0
SIMILAR_UNVERIFIED = ("the source's own codes open the song; whether its sound carries into the continuation is not "
                      "verified (re-rendering a recording's codes comes out in the model's own voice)")
SOURCE_PART = "source.wav.part"
LEVELLED_PART = "transcribe.wav.part"
MULTIPART_PART = "cover.multipart.part"
# DPC's own temp files of a song job in `generated/<job>/`: removed when the job ends, swept at runner start
# (`sweep_temp_parts`) after a crash.
TEMP_PARTS = (SOURCE_PART, LEVELLED_PART, MULTIPART_PART)
# One yue2.cpp `/synth` answer on disk while it is split into its take (`MusicJobRunner._produce_yue2`); a hard kill
# in the middle leaves it, and it is large. Matched by this exact shape only, never by `*.part`.
SYNTH_VARIANT_PART = re.compile(r"synth\.v[0-9]+\.multipart\.part")
# What Whisper hears of a same-style job: a window of the section, the new part of a take (mono WAVs, removed once
# heard). Matched by these exact shapes only.
HEARD_PART = re.compile(r"(section\.w[0-9]+|take\.v[0-9]+)\.heard\.wav\.part")
# One audio.cpp `/v1/tasks/run` answer's WAV while it is written (`MusicJobRunner._produce_ace_music` and the YuE2 and
# repaint runs on audio.cpp); a crash in the middle leaves it. Matched by this exact shape only.
RUN_VARIANT_PART = re.compile(r"run\.v[0-9]+\.wav\.part")
# Same style on yue2.cpp's guidance (Mike's call, DPC Project team chat 410, 2026-12-17): yue2.cpp reads `cfg_scale`
# (ec23c8f src/request.cpp:160) and, without it, guides a `cot` off request by 1.01 (src/prompt.h:135,
# src/pipeline.h:513). 2.0 was in every take Mike liked in the 2026-12-16/17 rounds.
SIMILAR_CFG_SCALE = 2.0
SECTION_WORDS_PAYLOAD = "section_words.result.json"
# Whisper hears the section in equal windows of at most this many seconds: one 30 s window of a sung section heard only
# its first two words, windows of 10-15 s its five lines (2026-12-16).
SECTION_WINDOW_MAX_S = 12.0
# The cut at our first line: this far before the first word of it, and a first word more than `FIRST_LINE_MAX_GAP_S`
# before the next one (Whisper stamps a chunk's first word at the chunk's start, whatever the gap) is placed that far
# before the next word (the round-3 script, 2026-12-17).
FIRST_LINE_LEAD_S = 0.3
FIRST_LINE_MAX_GAP_S = 2.0
# `cut_head` keeps at least a second; a cut at our first line that would keep less falls back to the section's length.
CUT_MIN_LEFT_S = 1.0
SOURCE_FORMAT = "wav, PCM 24-bit, 48 kHz, stereo (DPC's ffmpeg decode of the source)"
INSTRUMENTAL_LYRICS = "[Instrumental]"
TITLE_PREFIX = {js.GENERATE_SIMILAR: "Same style as", js.COVER: "Cover of",
                js.GENERATE_FROM_LYRICS: "From the lyrics of"}
TASK_TYPE = {js.GENERATE_SIMILAR: "text2music", js.COVER: "cover", js.GENERATE_FROM_LYRICS: "text2music"}
ENGINE_IDS = {js.ENGINE_ACESTEP: "acestep.cpp", js.ENGINE_YUE2: "yue2.cpp"}
# acestep.cpp's LM metadata a kept attribute fills (src/request.h: bpm, keyscale, timesignature).
KEEP_TO_LM = {"bpm": "bpm", "key": "keyscale", "timesig": "timesignature"}
# yue2.cpp's semantic preset caps the music at 9000 frames (e646d52 src/sampling.h:47).
YUE2_SEMANTIC_MAX_TOKENS = 9000
# How far a cover may land from its source's length before QA flags it (length mode `same`): acestep.cpp
# renders whole 1920-sample latent frames of the source; yue2.cpp is held between the source's length and a
# second over it (`yue2_cover_length`), so two seconds covers the rounding up of the cap.
COVER_SAME_TOLERANCE_S = {js.ENGINE_ACESTEP: 0.05, js.ENGINE_YUE2: 2.0}
# `/transcribe` is given time that grows with the source, the way `/synth` is (`MusicJobRunner._produce_yue2`: six
# seconds per audio second and five minutes), and never less than a job's flat engine timeout.
TRANSCRIBE_S_PER_SOURCE_S = 6.0
TRANSCRIBE_SLACK_S = 300.0


def transcribe_timeout_s(flat_s: float, source_s: float) -> float:
    """The seconds `/transcribe` may take for a source of `source_s` seconds."""
    return max(float(flat_s), float(source_s) * TRANSCRIBE_S_PER_SOURCE_S + TRANSCRIBE_SLACK_S)


def yue2_cover_length(source_s: float) -> Dict[str, Any]:
    """The yue2.cpp request fields that make a cover as long as its source: `duration` the source's seconds
    rounded up plus one (the cap the semantic stage stops at, src/pipeline.h:538-547, as Ruach Studio's rule for
    a song over a backing sets it, reimplemented here) and `semantic_sampling.min_tokens` the source's
    own frame count rounded up (the end token is banned until then, src/sampling.h:96), with `max_tokens`
    raised past the preset's 9000 only when the source needs it.

    Not Ruach's floor: Ruach bans the end token only until a second under the source, `floor((s - 1) x 25)`,
    and the model ended right there in the live probe (step 3007 of a 121.319 s source, 1.04 s short), so
    that floor set the length. `ceil(s x 25)` lets the take reach the source and stays under the cap of
    `(ceil(s) + 1) x 25` frames, so the semantic budget and the context check are unchanged."""
    floor = max(0, math.ceil(source_s * js.YUE2_FRAME_RATE))
    need = js.yue2_cover_frames(source_s)
    sampling: Dict[str, int] = {"min_tokens": floor}
    if need > YUE2_SEMANTIC_MAX_TOKENS:
        sampling["max_tokens"] = need
    return {"duration": float(math.ceil(source_s) + 1), "semantic_sampling": sampling}


# -- what is sent ------------------------------------------------------------------------------


def lyrics_text(params: Mapping[str, Any]) -> Optional[str]:
    """The kept or given lyrics as one text, or None when the job has none."""
    lines = params.get("lyrics")
    return "\n".join(lines) if lines else None


def caption_sent(params: Mapping[str, Any]) -> str:
    """The caption the engine gets: the person's, plus the theme of agent-free new lyrics."""
    return js.song_caption_sent(params["caption"], params.get("lyrics_theme"))


def engine_lyrics(params: Mapping[str, Any]) -> str:
    """The lyrics field as sent: the lines; acestep's `[Instrumental]` for none; "" for new lyrics
    without lines (acestep.cpp's LM writes them: docs/ARCHITECTURE.md, "Caption only")."""
    text = lyrics_text(params)
    if text is not None:
        return text
    if params["lyrics_mode"] == "none":
        return INSTRUMENTAL_LYRICS if params["engine"] == js.ENGINE_ACESTEP else ""
    return ""


def section_s_of(params: Mapping[str, Any]) -> float:
    """The length of a same-style song's opening section on yue2.cpp (`params.source_section`), 0 for any other."""
    sec = params.get("source_section")
    return round(float(sec["end_s"]) - float(sec["start_s"]), 3) if isinstance(sec, Mapping) else 0.0


def text_view(params: Mapping[str, Any], style: Optional[str] = None) -> Dict[str, Any]:
    """The job's params in the shape the from-text producers read (`style`, `lyrics`, ...). A same-style song on
    yue2.cpp asks for its section and its new part together (`duration_s` is their sum here), with the merged
    `style` when the describer filled it."""
    view: Dict[str, Any] = {"style": style if style is not None else caption_sent(params),
                            "lyrics": lyrics_text(params), "variants": params["variants"],
                            "duration_s": round(params["duration_s"] + section_s_of(params), 3),
                            "seed": params.get("seed"), "lyrics_prep": {}, "engine": params["engine"]}
    if params["engine"] == js.ENGINE_YUE2:
        view.update({"backbone": params.get("backbone") or js.YUE2_BACKBONE_DEFAULT,
                     "cot": params.get("cot") or js.YUE2_COT_DEFAULT, "adapters": []})
    return view


def _keep_metadata(params: Mapping[str, Any]) -> Dict[str, Any]:
    keep = params.get("keep") or {}
    return {lm_key: keep[k] for k, lm_key in KEEP_TO_LM.items() if k in keep}


def build_song_lm_body(params: Mapping[str, Any], seed: int, source_language: Optional[str] = None) -> bytes:
    """acestep.cpp's `/lm` body for a text2music song job: the from-text body with the lyrics as sent
    and the kept metadata."""
    from .runner import build_lm_body, vocal_language_for
    req = json.loads(build_lm_body(text_view(params), seed).decode("utf-8"))
    req["lyrics"] = engine_lyrics(params)
    # Again, against the lyrics this body sends: the text view has none for new lyrics the LM writes.
    req.pop("vocal_language", None)
    language = vocal_language_for(params, req["lyrics"], source_language)
    if language:
        req["vocal_language"] = language
    req.update(_keep_metadata(params))
    return json.dumps(req, ensure_ascii=False).encode("utf-8")


def build_cover_body(params: Mapping[str, Any], seed: int) -> bytes:
    """acestep.cpp's `/synth` request of a cover (the source goes beside it as the `audio` part). A cover runs no
    LM, so the `vocal_language` here is all acestep.cpp is told (else `unknown`, src/pipeline-synth-ops.cpp:417)."""
    from .runner import vocal_language_for
    language = vocal_language_for(params, engine_lyrics(params))
    req: Dict[str, Any] = {
        "task_type": "cover",
        "caption": caption_sent(params),
        "lyrics": lyrics_text(params) or "",
        **({"vocal_language": language} if language else {}),
        "audio_cover_strength": params["cover_strength"],
        **_keep_metadata(params),
        "seed": seed,
        "synth_batch_size": params["variants"],
        "inference_steps": js.FROM_TEXT_INFERENCE_STEPS,
        "output_format": js.ENGINE_OUTPUT_FORMAT,
        "synth_model": MODEL_FILES["dit"],
        "vae": MODEL_FILES["vae"],
    }
    return json.dumps(req, ensure_ascii=False).encode("utf-8")


def build_yue2_song_body(params: Mapping[str, Any], seed: int, abc: Optional[str] = None, *,
                         style: Optional[str] = None, lyrics: Optional[str] = None,
                         source_s: Optional[float] = None, source_tokens: Optional[str] = None) -> bytes:
    """One variant's yue2.cpp `/synth` body: the from-text body; a cover's score as `abc`, its style and lyrics
    as prepared against the score (`_cover_on_yue2`), and its length from the source (`yue2_cover_length`); a
    same-style song's codes as `source_tokens` with its section, the new part's floor and `SIMILAR_CFG_SCALE`, and
    its lyrics with the section's words first when there are some (`_same_style_on_yue2`)."""
    from .runner import build_yue2_body
    req = json.loads(build_yue2_body(text_view(params, style), seed).decode("utf-8"))
    if abc is not None:
        req["abc"] = abc
    if style is not None:
        req["style"] = style
    if lyrics is not None:
        req["lyrics"] = lyrics
    if source_s is not None:
        req.update(yue2_cover_length(source_s))
    if source_tokens is not None:
        sec = params["source_section"]
        req.update({"source_tokens": source_tokens, "source_start": float(sec["start_s"]),
                    "source_end": float(sec["end_s"]), "cot": "off", "cfg_scale": SIMILAR_CFG_SCALE,
                    "semantic_sampling": {"min_tokens": int(min(SIMILAR_MIN_NEW_S, params["duration_s"])
                                                            * js.YUE2_FRAME_RATE)}})
    return json.dumps(req, ensure_ascii=False).encode("utf-8")


# -- the take's dress ----------------------------------------------------------------------------


@dataclass
class SongDress:
    """What makes a song job's take its own on the runner's shared take path (`_store_take`)."""

    job_type: str
    params: Mapping[str, Any]
    parent: Dict[str, Any]
    song: Dict[str, Any]
    song_payload_sha: Optional[str] = None
    inherit_licence: bool = False
    extra_payloads: Dict[str, str] = field(default_factory=dict)
    # A cover's QA terms (`runner._measure_qa`): the source's length, mode `same`, the engine's tolerance.
    qa_override: Optional[Dict[str, Any]] = None
    # A same-style take on yue2.cpp: the seconds of its opening section, cut off before it is stored
    # (`runner._store_take`, `cut_head`), unless `cuts` holds the cut measured for the variant.
    prompt_cut_s: Optional[float] = None
    # variant -> the take's `song.prompt_cut` as measured at our first line (`hear_takes`, `measured_cut`).
    cuts: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    # variant -> the take's QC `lyrics_heard` (`lyrics_heard_entry`), stored once the take is (`record_heard`).
    heard: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    # A same-style job with lyrics: `(runner, job_id, engine, [(variant, multipart, start, end)])` heard before its
    # takes are stored (`runner._produce_yue2` keeps each answer until all are made); None stores each take at once.
    hear_takes: Optional[Callable[..., Any]] = None
    # The style the engine got when it is not the caption (a same-style song's merged style): the take's title,
    # lineage and file tags follow it.
    style_sent: Optional[str] = None
    request_title: Optional[str] = None
    variants: int = 1
    # The engine that made the takes when it is not the one the params name (a YuE2 song that ran on audio.cpp).
    engine_id: Optional[str] = None

    @property
    def relation(self) -> str:
        return js.SONG_RELATIONS[self.job_type]

    def cut_s_for(self, variant: int) -> Optional[float]:
        """The seconds cut off the head of take `variant`: measured at our first line, else the section's length."""
        measured = self.cuts.get(variant)
        if measured and isinstance(measured.get("cut_s"), (int, float)):
            return float(measured["cut_s"])
        return self.prompt_cut_s

    def song_for(self, variant: int) -> Dict[str, Any]:
        """The take's `song` block: the job's, with the take's own `prompt_cut` when it was measured."""
        song = dict(self.song)
        if variant in self.cuts:
            song["prompt_cut"] = {**dict(song.get("prompt_cut") or {}), **self.cuts[variant]}
        return song

    def title(self, variant: int) -> str:
        if self.request_title:
            return self.request_title if self.variants <= 1 else f"{self.request_title} (v{variant})"
        return f"{TITLE_PREFIX[self.job_type]} {self.params['source_title'][:60]} (v{variant})"

    def lineage(self, variant: int) -> Dict[str, Any]:
        return {"relation": self.relation, "variant": variant, "source_track_id": self.params["source_track_id"],
                "source_name": self.params["source_title"],
                "caption": self.style_sent if self.style_sent is not None else caption_sent(self.params),
                "engine": self.engine_id or ENGINE_IDS[self.params["engine"]]}

    def patch(self, rec: Dict[str, Any], variant: int = 1) -> Dict[str, Any]:
        rec["relation"] = self.relation
        rec["parents"] = [dict(self.parent)]
        rec["task_type"] = TASK_TYPE[self.job_type]
        cut_s = self.cut_s_for(variant)
        if cut_s:
            # The file is the new part: the length asked of it is the new part's, and the replay codes are the
            # whole render, its opening section included.
            rec["duration_requested_s"] = self.params["duration_s"]
            what = (f"its {cut_s:g} s opening section (the source's own codes)" if cut_s == self.prompt_cut_s else
                    f"its first {cut_s:g} s (the {self.prompt_cut_s or 0:g} s opening section, the source's own codes, and "
                    "what was sung before the lyrics' first line)")
            rec["record_notes"] = list(rec.get("record_notes") or []) + [
                f"the file is the take with {what} cut off; semantic_tokens replay the whole render, the section "
                "included"]
        rec["song"] = self.song_for(variant)
        payloads = dict(rec.get("payloads") or {})
        if self.song_payload_sha:
            payloads[SONG_PAYLOAD] = self.song_payload_sha
        payloads.update(self.extra_payloads)
        rec["payloads"] = payloads
        if self.inherit_licence and isinstance(rec.get("licence"), Mapping):
            lic = prov._with_parent_licence(dict(rec["licence"]), self.parent.get("licence_key"))
            for c in lic["components"]:
                if c.get("role") == "parent":
                    c["name"] = "the source track"
            rec["licence"] = lic
        return rec

    def apply(self, variant: int, title: Optional[str], lineage: Optional[Dict[str, Any]],
              provenance: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]],
              record: Mapping[str, Any]) -> Tuple[str, Dict[str, Any], Optional[Callable], Dict[str, Any]]:
        make = None if provenance is None else (lambda facts: self.patch(provenance(facts), variant))
        side = {**dict(record), "relation": self.relation, "parents": [dict(self.parent)],
                "task_type": TASK_TYPE[self.job_type], "song": self.song_for(variant)}
        return self.title(variant), self.lineage(variant), make, side


# -- the run ------------------------------------------------------------------------------------


@dataclass
class _Prepared:
    seed: int
    dress: SongDress
    files: List[Tuple[str, Path, str]]
    lm_body: bytes = b""
    source_wav: Optional[Path] = None
    style: Optional[str] = None          # a same-style song's merged style (`describe.merged_style`)


def sweep_temp_parts(generated_root: Path, active: Optional[set] = None) -> List[Path]:
    """Remove song jobs' temp files (`TEMP_PARTS`, a yue2 `synth.v<n>.multipart.part`, an audio.cpp
    `run.v<n>.wav.part` and what Whisper hears, `HEARD_PART`, by name only) left in
    `generated/<job>/` by a crash, except under the jobs in `active`; the removed paths."""
    removed: List[Path] = []
    try:
        folders = [d for d in Path(generated_root).iterdir() if d.is_dir()]
    except OSError:
        return removed
    for folder in folders:
        if active and folder.name in active:
            continue
        try:
            names = [n for n in os.listdir(folder)
                     if n in TEMP_PARTS or SYNTH_VARIANT_PART.fullmatch(n) or HEARD_PART.fullmatch(n)
                     or RUN_VARIANT_PART.fullmatch(n)]
        except OSError:
            continue
        for name in names:
            p = folder / name
            try:
                p.unlink()
                removed.append(p)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("music: could not remove the stale %s", p, exc_info=True)
    return removed


def cover_lease_vram(song_mib: Optional[int], score_mib: Optional[int], *more_mib: Optional[int]) -> Optional[int]:
    """The MiB a cover on audio.cpp asks of the card: the largest of its models' figures when every one is measured
    (SheetSage2 and YuE2; with ROSVOT's notes also Mel-Band RoFormer and ROSVOT), else None (unknown), since an
    unmeasured model is not a model that needs nothing. A same-style song on audio.cpp asks it for YuE2 and the audio
    tokenizer."""
    figures = (song_mib, score_mib, *more_mib)
    return max(figures) if all(f is not None for f in figures) else None


def on_audiocpp(runner: Any, job: Mapping[str, Any]) -> bool:
    """Whether a song job runs on audio.cpp, as `runner.yue2_runs_on_audiocpp` decided at the start of its run (a
    backbone only audio.cpp runs, which the door lets through for `generate_from_lyrics` only, or `stock` from
    lyrics when audio.cpp's 3B package is here)."""
    return bool(runner._yue2_on_audiocpp.get(job["id"]))


def on_ace_step(runner: Any, job: Mapping[str, Any]) -> bool:
    """Whether a song job runs ACE-Step on audio.cpp, as `runner.acestep_runs_on_audiocpp` decided at the start of its
    run (only a cover moves: `audiocpp.ACE_STEP_ON_AUDIOCPP_JOBS`)."""
    return bool(runner._acestep_on_audiocpp.get(job["id"]))


def build_ace_step_cover_body(params: Mapping[str, Any], seed: int) -> bytes:
    """One variant's audio.cpp `/v1/tasks/run` body of a cover, route `cover` (`{model, request}`; the source goes
    beside it as `request.audio` when the run is made): acestep.cpp's own cover request in audio.cpp's fields (the caption
    as `text`, the lyrics as given and none for none, the language by the same rule, the seed and the 8 turbo steps), the
    cover strength as `options.audio_cover_strength` and a kept bpm, key and time signature as the options `bpm`,
    `keyscale` and `timesignature` (a TaskRequest field audio.cpp does not name is not forwarded, api.md). No duration:
    the take is as long as the source."""
    from . import audiocpp as ac
    from .runner import vocal_language_for
    language = vocal_language_for(params, engine_lyrics(params))
    req: Dict[str, Any] = {"text": caption_sent(params), "lyrics": lyrics_text(params) or "",
                           "task_route": ac.ACE_STEP_ROUTE_COVER}
    if language:
        req["language"] = language
    req.update({"seed": seed, "num_inference_steps": js.FROM_TEXT_INFERENCE_STEPS,
                "options": {"audio_cover_strength": params["cover_strength"], **_keep_metadata(params)}})
    return json.dumps({"model": ac.ACE_STEP_MODEL_ID, "request": req}, ensure_ascii=False).encode("utf-8")


async def run_song_job(runner: Any, job: dict) -> None:
    """One song job, from `queued` (module docstring)."""
    from . import audiocpp as ac
    from .runner import _CardWait, _Cancelled, _JobFailure
    job_id, params = job["id"], job["params"]
    key = params["engine"]
    out_dir = runner.generated_root / job_id
    source_wav = out_dir / SOURCE_PART
    if js.acestep_withdrawn(job["type"], key):
        # A job queued before the withdrawal (or one that reached the runner another way): refused with the reason,
        # never run on acestep.cpp or audio.cpp.
        await runner._refuse(job_id, js.ACESTEP_WITHDRAWN_WORDS)
        return
    try:
        if key == js.ENGINE_YUE2:
            await runner.yue2_runs_on_audiocpp(job)
        elif key == js.ENGINE_ACESTEP:
            await runner.acestep_runs_on_audiocpp(job)
        engine = runner.engines.find(ac.KEY if on_audiocpp(runner, job) or on_ace_step(runner, job) else key)
        vram_mib: Optional[int] = None
        if on_ace_step(runner, job):
            ask = getattr(engine, "ace_step_problem", None)
            if engine is None or not callable(ask):
                await runner._refuse(job_id, f"audio.cpp is not set up in this DPC; {ac.ACE_STEP_NAME} runs on it")
                return
            # The precision is read once, here: the card's estimate, the registration and the record all name it.
            problem, precision = await asyncio.to_thread(lambda: (ask(), engine.ace_step_precision()))
            if problem:
                await runner._refuse(job_id, problem)
                return
            runner._song_precision[job_id] = precision
            vram_mib = precision.vram_mib
        if on_audiocpp(runner, job):
            backbone = params["backbone"]
            ask = getattr(engine, "yue2_problem", None)
            if engine is None or not callable(ask):
                await runner._refuse(job_id, f"audio.cpp is not set up in this DPC; YuE2 backbone {backbone} runs on it")
                return
            # The precision is read once, here: the card's estimate, the registration and the record all name it.
            problem, precision = await asyncio.to_thread(lambda: (ask(backbone), engine.yue2_precision(backbone)))
            if problem or precision is None:
                await runner._refuse(job_id, problem or f"audio.cpp has no {backbone} package at the chosen precision")
                return
            runner._song_precision[job_id] = precision
            vram_mib = precision.vram_mib
            if job["type"] == js.COVER:
                # The score comes first, from SheetSage2 on the same server: the lease holds the larger of the two
                # figures, and an unmeasured model makes the lease's figure unknown (never 0).
                sheet = getattr(engine, "sheetsage2_problem", None)
                problem = (await asyncio.to_thread(sheet) if callable(sheet)
                           else "audio.cpp does not report its SheetSage2 package")
                if problem:
                    await runner._refuse(job_id, f"a cover on YuE2 backbone {backbone} runs on audio.cpp, which needs "
                                                 f"SheetSage2 for the score: {problem}")
                    return
                sheet_mib = ac.SHEETSAGE2_PRECISIONS[ac.SHEETSAGE2_PRECISION].vram_mib
                if params.get(js.VOCAL_NOTES_PARAM) == js.VOCAL_NOTES_ROSVOT:
                    # The same rule as the door (`capabilities._cover_problem`): the vocal is separated first and
                    # ROSVOT reads it, all under this one lease.
                    problem = None
                    for needed in ("vocal_separation_problem", "rosvot_problem"):
                        ask_more = getattr(engine, needed, None)
                        problem = problem or (await asyncio.to_thread(ask_more) if callable(ask_more)
                                              else f"audio.cpp does not report {needed}")
                    if problem:
                        await runner._refuse(job_id, f"a cover with vocal notes from ROSVOT runs on audio.cpp, which "
                                                     f"needs Mel-Band RoFormer and ROSVOT: {problem}")
                        return
                    vram_mib = cover_lease_vram(vram_mib, sheet_mib, engine.mel_band_roformer_precision().vram_mib,
                                                ac.ROSVOT_PRECISIONS[ac.ROSVOT_PRECISION].vram_mib)
                else:
                    vram_mib = cover_lease_vram(vram_mib, sheet_mib)
            elif job["type"] == js.GENERATE_SIMILAR:
                # The audio tokenizer (a head on MERT) runs in the YuE2 session before the song, so its package is
                # needed too; its peak is not measured, which makes the lease's figure unknown (`cover_lease_vram`).
                ask_tokenizer = getattr(engine, "audio_tokenizer_problem", None)
                problem = (await asyncio.to_thread(ask_tokenizer) if callable(ask_tokenizer)
                           else "audio.cpp does not report its audio tokenizer package")
                if problem:
                    await runner._refuse(job_id, f"same style on YuE2 backbone {backbone} runs on audio.cpp, which "
                                                 f"needs the audio tokenizer: {problem}")
                    return
                vram_mib = cover_lease_vram(vram_mib, ac.YUE2_AUDIO_TOKENIZER_PRECISIONS[
                    ac.YUE2_AUDIO_TOKENIZER_PRECISION].vram_mib)
        try:
            prepared = await _prepare(runner, job, out_dir, source_wav)
        except (_JobFailure, MusicJobError, MusicEngineError) as exc:
            reason = exc.message if hasattr(exc, "message") else str(exc)
            logger.warning("music: %s job %s cannot run: %s", job["type"], job_id, reason)
            if not await runner._cancelled(job_id):
                await runner._refuse(job_id, reason)
            return
        if engine is None:
            await runner._refuse(job_id, f"{ENGINE_IDS[key]} is not set up in this DPC; install or configure it "
                                         "and propose the job again")
            return
        expected = js.music_expected_s(text_view(params)) if key == js.ENGINE_YUE2 else None
        shown = _CardWait(runner, job_id, engine.card_lease)
        try:
            async with engine.in_use(f"music job {job_id}", wait_s=None, check=runner._card_check(job_id),
                                     on_wait=shown, expected_s=expected,
                                     **({"vram_mib": vram_mib} if on_audiocpp(runner, job) or on_ace_step(runner, job)
                                        else {})):
                await shown.settled()
                await _on_the_card(runner, job, prepared, engine)
                await runner._align_in_the_jobs_use(job_id, engine)
        except _Cancelled:
            await shown.settled()
            runner._clear_deferred_align(job_id)
            logger.info("music: %s job %s cancelled while it waited for the card", job["type"], job_id)
        finally:
            engine.card_lease.release_when_empty("its job ended with no engine running", holds=engine.alive)
        await runner._finalize_deferred(job_id)
    finally:
        runner._clear_deferred_align(job_id)
        runner._song_dress.pop(job_id, None)
        runner._song_precision.pop(job_id, None)
        for p in (out_dir / name for name in TEMP_PARTS):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("music: could not remove %s", p, exc_info=True)


async def _source_language(runner: Any, library: Any, track_id: str, params: Mapping[str, Any]) -> Optional[str]:
    """The source track's language for new lyrics the LM writes (`lyrics_mode` new, no lines, none chosen), else
    None: what its stored lyrics show or record (the runner's lyrics hook; nothing is transcribed for this), else
    the `vocal_language` the track's own DPC record says was sent."""
    if params["lyrics_mode"] != "new" or params.get("lyrics") or params.get("vocal_language"):
        return None
    return await _track_language(runner, library, track_id)


async def _track_language(runner: Any, library: Any, track_id: str) -> Optional[str]:
    """What a track's stored lyrics show or record as their language, else the `vocal_language` its own DPC record
    says was sent, else None."""
    from .runner import _base_record
    record = None
    if runner._lyrics_get is not None:
        try:
            record = await runner._lyrics_get(track_id)
        except Exception:
            logger.warning("music: the stored lyrics of %s could not be read for their language", track_id,
                           exc_info=True)
    found = vocal_language.of_record(record)
    if found:
        return found
    path = library.get_track_path(track_id)
    if path is None:
        return None
    return vocal_language.code_of((await asyncio.to_thread(_base_record, Path(path))).get("vocal_language_sent"))


async def _prepare(runner: Any, job: dict, out_dir: Path, source_wav: Path) -> _Prepared:
    """The source, the decoded audio and the payloads, while the job is still `queued`."""
    from .runner import LM_PAYLOAD, SYNTH_PAYLOAD, _JobFailure, _file_sha256, job_request_title, read_wav_info, \
        variant_seed, yue2_request_name
    job_id, job_type, params = job["id"], job["type"], job["params"]
    track_id = job["track_id"]
    library = await runner._library()
    try:
        entry = library.get_entry(track_id)
    except Exception:
        raise _JobFailure(f"the source track {track_id} is no longer in the library")
    want = params.get("source_content_hash")
    if want and entry.get("content_hash") and entry["content_hash"] != want:
        raise _JobFailure("hash_mismatch: the source track's file changed since the job was proposed; propose it again")
    audio: Optional[Dict[str, Any]] = None
    files: List[Tuple[str, Path, str]] = []
    path: Any = None
    if js.song_needs_audio(job_type, params):
        if (entry.get("source") or {}).get("kind") == "web":
            try:
                path = await asyncio.to_thread(web_sources.fetch_audio, entry, out_dir)
            except web_sources.WebSourceNotAvailable as exc:
                raise _JobFailure(f"{exc.code}: {exc.message}")
        else:
            path = library.get_track_path(track_id)
        if path is None or not Path(path).is_file():
            raise _JobFailure("the source track's file is missing; relink or rescan it and propose the job again")
        # The library's hash can lag the file: the bytes are hashed again now, by the library's own identity
        # function, before anything is decoded or sent (as a region edit's base is, runner._edit_prepare).
        expected = want or entry.get("content_hash")
        if expected and hasattr(library, "content_hash_of"):
            try:
                now = await library.content_hash_of(Path(path))
            except OSError as exc:
                raise _JobFailure(f"the source track's file cannot be read to check its hash: {exc}")
            if now != expected:
                raise _JobFailure("hash_mismatch: the source track's file holds other audio than when the job was "
                                  "proposed (its bytes were hashed again at run start); propose it again")
        out_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(runner._decode_control, Path(path), source_wav)
        try:
            wav = await asyncio.to_thread(read_wav_info, source_wav)
        except ValueError as exc:
            raise _JobFailure(f"the source did not decode to a WAV file: {exc}")
        block = max(1, wav.channels * wav.bits // 8)
        audio = {"format": SOURCE_FORMAT, "frames": wav.data_size // block, "rate": wav.sample_rate,
                 "channels": wav.channels, "sha256": await asyncio.to_thread(_file_sha256, source_wav)}
        # yue2.cpp's same style takes the source through `/tokenize` on the card, not as a part of `/synth`.
        if not (job_type == js.GENERATE_SIMILAR and params["engine"] == js.ENGINE_YUE2):
            files = [("audio" if job_type == js.COVER else "ref_audio", source_wav, "audio/wav")]

    parent_take = await runner._call(runner.store.find_take_by_library_track, track_id)
    parent = {"role": "source", "library_track_id": track_id, "content_hash": entry.get("content_hash"),
              "version_id": job["base_version_id"], "take_id": (parent_take or {}).get("id"),
              "job_id": (parent_take or {}).get("job_id")
              or ((entry.get("source") or {}).get("lineage") or {}).get("job_id"),
              "comment_id": None, "licence_key": (entry.get("provenance") or {}).get("licence_key")}

    have = {p["name"] for p in job.get("payloads") or []}
    if SONG_PAYLOAD in have:
        request = json.loads((await runner._call(runner.store.read_payload, job_id, SONG_PAYLOAD)).decode("utf-8"))
        if (request.get("source_audio") or {}).get("sha256") != (audio or {}).get("sha256"):
            raise _JobFailure("the source decodes to other audio than the one recorded when the job was first "
                              "prepared; propose the job again")
        seed = int(request["seed"])
    else:
        seed = params["seed"] if params.get("seed") is not None else int(runner._draw_seed())
        request = {
            "schema": SONG_SCHEMA, "type": job_type, "relation": js.SONG_RELATIONS[job_type],
            "engine": params["engine"], "task_type": TASK_TYPE[job_type],
            "source": {k: parent[k] for k in ("library_track_id", "content_hash", "version_id", "take_id", "job_id")},
            "source_title": params["source_title"], "source_audio": audio,
            "caption_sent": caption_sent(params), "lyrics_sent": engine_lyrics(params),
            "lyrics_mode": params["lyrics_mode"], "keep": dict(params.get("keep") or {}),
            "reference": params["reference"], "seed": seed,
        }
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        await runner._call(runner.store.write_payload, job_id, SONG_PAYLOAD, body, endpoint=None)
        have.add(SONG_PAYLOAD)

    lm_body = b""
    key = params["engine"]
    if key == js.ENGINE_ACESTEP and job_type != js.COVER:
        if LM_PAYLOAD in have:
            lm_body = await runner._call(runner.store.read_payload, job_id, LM_PAYLOAD)
        else:
            lm_body = build_song_lm_body(params, seed, await _source_language(runner, library, track_id, params))
            await runner._call(runner.store.write_payload, job_id, LM_PAYLOAD, lm_body, endpoint="/lm")
    elif key == js.ENGINE_ACESTEP and on_ace_step(runner, job):
        from .runner import ace_music_request_name
        for index in range(int(params["variants"])):
            name = ace_music_request_name(index + 1)
            if name not in have:
                await runner._call(runner.store.write_payload, job_id, name,
                                   build_ace_step_cover_body(params, variant_seed(seed, index)),
                                   endpoint="/v1/tasks/run")
    elif key == js.ENGINE_ACESTEP and SYNTH_PAYLOAD not in have:
        await runner._call(runner.store.write_payload, job_id, SYNTH_PAYLOAD, build_cover_body(params, seed),
                           endpoint="/synth")
    elif key == js.ENGINE_YUE2 and job_type == js.GENERATE_SIMILAR:
        pass        # its bodies wait for the codes, on the card (`_same_style_on_yue2`)
    elif key == js.ENGINE_YUE2 and job_type == js.COVER and on_audiocpp(runner, job):
        pass        # its bodies wait for the score, on the card (`_cover_on_audiocpp`)
    elif on_audiocpp(runner, job):
        from .runner import ace_music_request_name, build_yue2_audiocpp_body
        check_song_context(params)
        for index in range(int(params["variants"])):
            name = ace_music_request_name(index + 1)
            if name not in have:
                await runner._call(runner.store.write_payload, job_id, name,
                                   build_yue2_audiocpp_body(text_view(params), variant_seed(seed, index)),
                                   endpoint="/v1/tasks/run")
    elif key == js.ENGINE_YUE2 and job_type != js.COVER:
        check_song_context(params)
        for index in range(int(params["variants"])):
            name = yue2_request_name(index + 1)
            if name not in have:
                await runner._call(runner.store.write_payload, job_id, name,
                                   build_yue2_song_body(params, variant_seed(seed, index)), endpoint="/synth")
    runner._emit(await runner._get(job_id))

    now = await runner._get(job_id)
    song_sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == SONG_PAYLOAD), None)
    song = {"type": job_type, "relation": js.SONG_RELATIONS[job_type], "keep": dict(params.get("keep") or {}),
            "lyrics_mode": params["lyrics_mode"], "reference": params["reference"],
            "reference_uri": params.get("reference_uri"), "caption": params["caption"],
            "caption_basis": params.get("caption_basis"), "source_audio": audio}
    for k in ("kept", "melody_source", "cover_strength", "cot", "vocal_only", "lyrics_source", js.VOCAL_NOTES_PARAM):
        if k in params:
            song[k] = params[k]
    if job_type != js.COVER and params["reference"] == "audio" and key == js.ENGINE_ACESTEP:
        song["reference_role"] = "acestep.cpp ref_audio: a timbre reference; style steering not verified"
    style: Optional[str] = None
    if job_type == js.GENERATE_SIMILAR and key == js.ENGINE_YUE2:
        song["reference_role"] = (f"audio.cpp semantic_prefix: {SIMILAR_UNVERIFIED}" if on_audiocpp(runner, job)
                                  else f"yue2.cpp source_tokens: {SIMILAR_UNVERIFIED}")
        for k in ("source_section", "keep_from_source"):
            song[k] = params[k]
        doc = await _describe_for_job(runner, job, have, Path(path), audio, entry)
        style, merged = describe.merged_style(params, doc.get("answer") if doc.get("status") == describe.DONE
                                              else None)
        if not style.strip():
            raise _JobFailure(f"no_style: the style was left to the describer, and {_describe_reason(doc)}; type a "
                              "style description and propose the job again")
        song["describe"] = _describe_said(doc)
        song["style_sent"] = style
        song.update(merged)
        check_song_context(params, style)
    # The source's licence follows its audio, or its own stored lyrics; lines the caller typed under
    # `reuse` are not the source's (Zcode #188, finding 1).
    dress = SongDress(job_type, params, parent, song, song_payload_sha=song_sha,
                      inherit_licence=audio is not None or params.get("lyrics_source") == "stored",
                      request_title=job_request_title(job),
                      variants=int(params.get("variants") or 1),
                      engine_id="audio.cpp" if on_audiocpp(runner, job) or on_ace_step(runner, job) else None)
    if style is not None:
        dress.style_sent = style
        dress.prompt_cut_s = section_s_of(params)
        # The cut take against the new part's length: a cap, as every yue2 take (`runner._measure_qa`).
        dress.qa_override = {"requested_s": float(params["duration_s"]), "length_mode": "cap"}
        now = await runner._get(job_id)
        sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == describe.DESCRIBE_PAYLOAD),
                   None)
        if sha:
            dress.extra_payloads[describe.DESCRIBE_PAYLOAD] = sha
    if job_type == js.COVER and audio is not None:
        dress.qa_override = {"requested_s": audio["frames"] / audio["rate"], "length_mode": "same",
                             "same_tolerance_s": COVER_SAME_TOLERANCE_S[key]}
        # The source's peaks beside the take's (`qa.compare_with_source`): a cover keeps its own verdict.
        peaks = await runner._measure_source(source_wav, job_id, "the source", audio["sha256"])
        if peaks is not None:
            dress.qa_override["source"] = {"relation": "cover", "peaks": peaks}
    return _Prepared(seed=seed, dress=dress, files=files, lm_body=lm_body,
                     source_wav=source_wav if audio is not None else None, style=style)


async def _on_the_card(runner: Any, job: dict, prepared: _Prepared, engine: Any) -> None:
    from .runner import _Cancelled, _JobFailure
    job_id, params, job_type = job["id"], job["params"], job["type"]
    key = params["engine"]
    try:
        await runner._change(runner.store.start_job, job_id)
    except MusicJobError:
        if await runner._cancelled(job_id):
            return
        raise
    runner.current_engine = AUDIOCPP_KEY if on_audiocpp(runner, job) or on_ace_step(runner, job) else key
    runner._song_dress[job_id] = prepared.dress
    engine_job: List[Optional[str]] = [None]
    try:
        if job_type == js.COVER and key == js.ENGINE_ACESTEP and on_ace_step(runner, job):
            await runner._produce_ace_music(job_id, text_view(params), prepared.seed, engine,
                                            runner._song_precision.get(job_id), ace_step=True,
                                            source=prepared.source_wav, task_type=TASK_TYPE[job_type])
        elif job_type == js.COVER and key == js.ENGINE_ACESTEP:
            await _cover_on_acestep(runner, job, prepared, engine, engine_job)
        elif job_type == js.COVER and on_audiocpp(runner, job):
            await _cover_on_audiocpp(runner, job, prepared, engine)
        elif job_type == js.COVER:
            await _cover_on_yue2(runner, job, prepared, engine, engine_job)
        elif job_type == js.GENERATE_SIMILAR and key == js.ENGINE_YUE2 and on_audiocpp(runner, job):
            await _same_style_on_audiocpp(runner, job, prepared, engine)
        elif job_type == js.GENERATE_SIMILAR and key == js.ENGINE_YUE2:
            await _same_style_on_yue2(runner, job, prepared, engine, engine_job)
        elif on_audiocpp(runner, job):
            await runner._produce_yue2_on_audiocpp(job_id, text_view(params), prepared.seed, engine,
                                                   runner._song_precision.get(job_id))
        elif key == js.ENGINE_YUE2:
            await runner._produce_yue2(job_id, text_view(params), prepared.seed, engine, engine_job)
        else:
            await runner._produce(job_id, text_view(params), prepared.lm_body, prepared.seed, engine_job, engine,
                                  synth_files=prepared.files or None)
    except _Cancelled:
        if engine_job[0] is not None and engine.alive():
            await engine.cancel(engine_job[0])
        logger.info("music: %s job %s cancelled", job_type, job_id)
    except (_JobFailure, MusicEngineError, MusicJobError) as exc:
        reason = exc.message if hasattr(exc, "message") else str(exc)
        logger.warning("music: %s job %s failed: %s", job_type, job_id, reason)
        if not await runner._cancelled(job_id):
            await runner._fail(job_id, reason)


async def _cover_on_acestep(runner: Any, job: dict, prepared: _Prepared, engine: Any,
                            engine_job: List[Optional[str]]) -> None:
    """One multipart `/synth` (task cover, the source as `audio`) with every variant in its batch."""
    from .runner import SYNTH_PAYLOAD, _JobFailure, _range_sha256, job_request_title, multipart_boundary, slug_of, \
        split_multipart_file
    job_id, params = job["id"], job["params"]
    variants = int(params["variants"])
    view = text_view(params)
    await runner._progress(job_id, 0.05)
    await runner._start_engine(job_id, js.ENGINE_ACESTEP, engine)
    await runner._progress(job_id, 0.1)
    synth_body = await runner._call(runner.store.read_payload, job_id, SYNTH_PAYLOAD)
    out_dir = runner.generated_root / job_id
    multipart = out_dir / MULTIPART_PART
    ctype, _ = await runner._engine_job(job_id, engine, "/synth", synth_body, engine_job, dest=multipart,
                                        files=prepared.files)
    await runner._check(job_id)
    parts = await asyncio.to_thread(split_multipart_file, multipart, multipart_boundary(ctype))
    audio = [(h, a, b) for h, a, b in parts if "audio/" in h.lower()]
    latents = [(h, a, b) for h, a, b in parts if "audio/" not in h.lower()]
    if len(audio) != variants:
        raise _JobFailure(f"acestep.cpp returned {len(audio)} audio part(s) for a cover of {variants} variants")
    await runner._progress(job_id, 0.8)
    identity = await asyncio.to_thread(engine.identity)
    request = json.loads(synth_body.decode("utf-8"))
    now = await runner._get(job_id)
    source_job = now or job
    payloads = {p["name"]: p["sha256"] for p in source_job.get("payloads") or []
                if p["name"] in (SONG_PAYLOAD, SYNTH_PAYLOAD)}
    seed = prepared.seed
    req_title = job_request_title(source_job)
    slug = slug_of(req_title or f"{params['source_title']}-cover")
    version = identity.get("version") or ""
    for index, (_h, a, b) in enumerate(audio):
        await runner._check(job_id)
        variant = index + 1
        latent_sha = None
        if index < len(latents):
            latent_sha = await asyncio.to_thread(_range_sha256, multipart, latents[index][1], latents[index][2])

        def make_record(facts: Dict[str, Any], index: int = index, variant: int = variant) -> Dict[str, Any]:
            return prov.build_acestep_record(
                job_id=job_id, variant=variant, params=view, identity=identity, lm_request=request, lm_result={},
                synth_request=request, seed=seed, batch_size=variants, batch_index=index, window_s=None,
                payloads=payloads, requested_by=source_job.get("requested_by"),
                job_request=source_job.get("request"), **facts)

        await runner._store_take(
            job_id, view, out_dir, slug, variant, multipart, a, b, latent_sha=latent_sha, provenance=make_record,
            artist="DPC (acestep.cpp)",
            comment=(f"Cover by DPC with acestep.cpp {version} of library track {job['track_id']}; job {job_id}, "
                     f"variant {variant}, seed {seed}, synth batch {index}/{variants}").replace("  ", " "),
            tags={"DPC_SEED": str(seed), "DPC_SYNTH_BATCH_SIZE": str(variants), "DPC_SYNTH_BATCH_INDEX": str(index),
                  "DPC_COVER_OF": str(params.get("source_content_hash") or "")},
            record={"engine": {k: identity.get(k) for k in ("engine", "version", "binaries", "server_args")},
                    "models": identity.get("models"), "payloads": payloads, "seed": seed,
                    "variant_seed": seed + index, "synth_batch_size": variants, "synth_batch_index": index,
                    "inference_steps": js.FROM_TEXT_INFERENCE_STEPS, "synth_model": MODEL_FILES["dit"],
                    "audio_cover_strength": params["cover_strength"]},
            take={"seed": seed, "synth_batch_size": variants, "synth_batch_index": index, "payload": SYNTH_PAYLOAD,
                  "engine": identity.get("engine") or "acestep.cpp", "lm_seed": None})
        await runner._progress(job_id, round(0.8 + 0.2 * variant / variants, 4))
    await runner._check(job_id)
    await runner._complete_generation(job_id)


async def _transcribe(runner: Any, job_id: str, engine: Any, wav: Path, melody_only: bool,
                      engine_job: List[Optional[str]], source_s: float = 0.0) -> bytes:
    """yue2.cpp `POST /transcribe` (the source as the `audio` part, `melody_only` as a field), polled to
    its end like any engine job; the answer's bytes (`{"abc": ...}`). The whole call (the upload, the polling and
    the fetch of the answer) is under one deadline that grows with the source (`transcribe_timeout_s`; follow-up
    20, Zcode #201: the deadline had bounded the polling alone). On expiry the engine job is cancelled
    (`POST /job?id=N&cancel=1`, yue-server.cpp) and the job fails with "did not finish"."""
    from .runner import _JobFailure
    await runner._check(job_id)
    timeout_s = transcribe_timeout_s(runner.engine_job_timeout_s, source_s)
    fields = {"melody_only": "1"} if melody_only else None

    async def call() -> bytes:
        eid = await engine.submit_form("/transcribe", b"{}", [("audio", wav, "audio/wav")], fields=fields)
        engine_job[0] = eid
        while True:
            await runner._check(job_id)
            status = await engine.job_status(eid)
            if status == "done":
                break
            if status in ("failed", "cancelled"):
                raise _JobFailure(engine.failure(f"{engine.DISPLAY} /transcribe job {eid} {status}", eid))
            await asyncio.sleep(runner.engine_poll_s)
        _ctype, raw = await engine.fetch_result(eid, None)
        engine_job[0] = None
        return raw or b""

    try:
        return await asyncio.wait_for(call(), timeout_s)
    except asyncio.TimeoutError:
        eid = engine_job[0]
        if eid:
            await engine.cancel(eid)
        raise _JobFailure(f"{engine.DISPLAY} /transcribe job {eid or '(not yet accepted)'} did not finish within "
                          f"{timeout_s:g} s")


async def _level_for_transcriber(runner: Any, source_wav: Path, out_dir: Path) -> Tuple[Path, Dict[str, Any]]:
    """The file SheetSage2 hears and what was done to it. The loudness is measured on the mono mix, the one
    that is sent (Zcode #195: a stereo reading is up to 6 LU hotter than its mono mix, so one gain from it
    left a fully correlated source 3 LU under target). Too loud for it (the rule of
    `cover_score.transcriber_gain_db`): one gain on that mono mix, written as `transcribe.wav.part`; else the
    source as it is. A reading with no LUFS is leveled on its peak alone; one with nothing in it (or a failed
    measurement) on the mix's own sample peak, which this counts. `said["path"]` names which ran:
    `measured`, `peak_only` (no LUFS), `lufs_sample_peak` (no peak, the sample peak stands in) or
    `sample_peak_only` (nothing was measured), `silent_no_gain` (a loudness but no peak of any kind: the mix is
    digital silence, so it gets no gain); `unreadable` leaves the source as it is."""
    from . import region_edit as re_
    dest = out_dir / LEVELLED_PART

    def downmix() -> Tuple[Any, int, float]:
        pcm = re_.read_pcm(source_wav)
        mono = pcm.data.mean(axis=1, keepdims=True)
        re_.write_wav_s24(dest, [mono], rate=pcm.rate, channels=1)
        peak = float(abs(mono).max()) if mono.size else 0.0
        return mono, pcm.rate, (20.0 * math.log10(peak) if peak > 0 else -math.inf)

    try:
        mono, rate, sample_peak = await asyncio.to_thread(downmix)
    except Exception as exc:
        return source_wav, {"gain_db": None, "measured": False, "path": "unreadable",
                            "reason": f"the source could not be mixed to mono: {exc}"[:200]}
    loud: Dict[str, Any] = {}
    reason = None
    try:
        loud = dict(await asyncio.to_thread(runner._measure, dest))
    except Exception as exc:
        reason = f"not measured: {exc}"[:200]

    def number(v: Any) -> Optional[float]:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None

    lufs, peak = number(loud.get("lufs_i")), number(loud.get("true_peak_dbtp"))
    peak_from = "true_peak" if peak is not None else None
    if peak is None and math.isfinite(sample_peak):          # -inf (digital silence) is no peak: unknown
        peak, peak_from = round(sample_peak, 2), "sample_peak"
    path = ("measured" if lufs is not None and peak_from == "true_peak" else
            "peak_only" if lufs is None and peak_from == "true_peak" else
            "lufs_sample_peak" if lufs is not None and peak is not None else
            "silent_no_gain" if lufs is not None else "sample_peak_only")
    gain = cs.transcriber_gain_db(lufs, peak, mix_peak_db=sample_peak)
    said: Dict[str, Any] = {"measured": lufs is not None or loud.get("true_peak_dbtp") is not None, "path": path,
                            "lufs_i": lufs, "true_peak_dbtp": peak, "peak_from": peak_from, "gain_db": gain,
                            "measured_on": "the mono mix that is sent",
                            "rule": "above -14 LUFS or -1 dBFS peak: one gain to -16 LUFS, peak at most -1.5 dBFS "
                                    "(Ruach Studio); with no LUFS, the peak to -1.5 dBFS"}
    if reason:
        said["reason"] = reason
    if gain is None:
        try:
            dest.unlink()
        except OSError:
            pass
        return source_wav, said

    def write() -> Path:
        re_.write_wav_s24(dest, [mono * mono.dtype.type(10.0 ** (gain / 20.0))], rate=rate, channels=1)
        return dest

    return await asyncio.to_thread(write), said


def _timed_rows(lines: List[str], times: List[Optional[float]]) -> List[Dict[str, Any]]:
    """The sung lines of the lyrics with their start in the source (`cover_score.match_sections` rows)."""
    rows = []
    for line, t in zip(lines, times):
        s = line.strip()
        if s and s[0] not in "([":
            rows.append({"text": s, "start": t})
    return rows


def _lyrics_against_score(params: Mapping[str, Any], abc: str, *,
                          copy_bodies: bool = True) -> Tuple[Optional[str], Dict[str, Any]]:
    """The lyrics as sent with the score (Match sections, `cover_score`), or None to send them as they are; and
    what was done, for the take's `song` block. `copy_bodies` False gives an unsung section its tag alone
    (`cover_score.match_sections`)."""
    lines, times = params.get("lyrics") or [], params.get("lyrics_times")
    if not lines:
        return None, {"status": "not_run", "reason": "no lyrics"}
    if not times or all(t is None for t in times):
        return None, {"status": "not_run", "reason": "the track's lyrics have no line times (not synced)"}
    tagged = cs.pre_tag(lines, times, abc)
    try:
        match = cs.match_sections(abc, tagged or lines, _timed_rows(lines, times), copy_bodies=copy_bodies)
    except ValueError as exc:
        return None, {"status": "not_run", "reason": str(exc)}
    said = {"status": "unchanged" if match["unchanged"] else "applied", "pre_tagged": tagged is not None,
            "blocks": cs.counts_of(match["blocks"]), "sections_added": len(match["filled"]),
            "sections_copied": sum(1 for f in match["filled"] if f.get("copied_from") is not None),
            "by": "Match sections, after Ruach Studio's approach, reimplemented in DPC"}
    # "unchanged" is measured against what was matched: the pre-tagged lines when the lyrics had no tags. Those tags
    # are the point (the score's verse and chorus on the lyrics), so they are sent even when nothing else moved; only
    # lyrics that came tagged and stayed so go as they are. Until 2026-12-19 a cover whose every block landed in its
    # section sent the untagged lines, and YuE2 had no chorus to sing (Mike, team chat 817).
    if match["unchanged"]:
        return (match["lyrics"] if tagged is not None else None), said
    return match["lyrics"], said


def cover_context(params: Mapping[str, Any], source_s: float, style: Optional[str], lyrics: Optional[str],
                  score: str) -> Dict[str, int]:
    """The context numbers of a cover's `/synth`: the text as sent, the score and the semantic budget its body
    carries (`yue2_cover_length`); `left` negative when it does not fit."""
    text = js.song_text_sent(style if style is not None else caption_sent(params),
                             lyrics if lyrics is not None else lyrics_text(params))
    text_bytes, abc_bytes = len(text.encode("utf-8")), len(score.encode("utf-8"))
    budget = js.yue2_semantic_budget(yue2_cover_length(source_s))
    prompt = js.yue2_prompt_tokens(text_bytes, abc_bytes)
    return {"context": js.YUE2_CONTEXT, "prompt_tokens_est": prompt, "budget_tokens": budget,
            "left": js.yue2_context_left(budget, prompt), "text_bytes": text_bytes, "score_bytes": abc_bytes}


def check_cover_context(params: Mapping[str, Any], source_s: float, style: Optional[str], lyrics: Optional[str],
                        score: str) -> Dict[str, int]:
    """The door's context budget again, now that the score is known (follow-up 18, Zcode #195): prefix (the text
    as it will be sent and the score) + the semantic budget the request will carry + the end token must fit
    yue2.cpp's context (src/generate.h:77-83), else the named failure `context_exceeded` with the numbers and no
    `/synth` is sent. The counts are conservative estimates (`job_schemas.yue2_prompt_tokens`); the answer is the
    numbers for the take's `song.length.context`."""
    from .runner import _JobFailure
    numbers = cover_context(params, source_s, style, lyrics, score)
    left, budget, prompt = numbers["left"], numbers["budget_tokens"], numbers["prompt_tokens_est"]
    if left < 0:
        raise _JobFailure(f"context_exceeded: the source is {source_s:g} s, which asks for {budget} music positions "
                          f"({js.YUE2_FRAME_RATE} a second), and the score ({numbers['score_bytes']} bytes) and the text "
                          f"({numbers['text_bytes']} bytes) take about {prompt} more; with the end token that is "
                          f"{prompt + budget + 1} of the {js.YUE2_CONTEXT} yue2.cpp holds, {-left} over. The take would "
                          "stop short of its source; shorten the lyrics, or cover on acestep")
    return numbers


def check_song_context(params: Mapping[str, Any], style: Optional[str] = None,
                       lyrics: Optional[str] = None) -> Dict[str, int]:
    """The door's context check of a new song on yue2.cpp (`generate_from_lyrics`, `generate_similar`) again
    before its `/synth` bodies are written: the text as the body carries it (`text_view`, with a same-style song's
    merged `style` and, given, the `lyrics` it sends: the section's words first), the frames its `duration_s` cap
    lets run (a same-style song's section with its new part: the section is in the prompt and the rest is the
    budget) and the end token, no score. `context_exceeded` with the numbers otherwise."""
    from .runner import _JobFailure
    view = text_view(params, style)
    sent = len(js.song_text_sent(view["style"], lyrics if lyrics is not None else view["lyrics"]).encode("utf-8"))
    numbers = js.yue2_song_context(sent, float(view["duration_s"]))
    if numbers["left"] < 0:
        raise _JobFailure(f"context_exceeded: the text is {sent} bytes, about {numbers['prompt_tokens_est']} tokens, and "
                          f"the {params['duration_s']:g} s cap asks for {numbers['budget_tokens']} music positions; with "
                          f"the end token that is {-numbers['left']} over the {js.YUE2_CONTEXT} yue2.cpp holds (shorten "
                          "the lyrics or the cap)")
    return numbers


def _fit_without_copies(params: Mapping[str, Any], source_s: float, style: str, score: str,
                        lyrics: Optional[str], matched: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    """The lyrics and their record once more without the section copies when only those make the cover not fit:
    Match sections fills an unsung section with a whole earlier block (a chorus), which the door cannot know
    before the score; their tags stay. Unchanged when it fits as it is, or does not fit even without them."""
    if not matched.get("sections_copied") or cover_context(params, source_s, style, lyrics, score)["left"] >= 0:
        return lyrics, matched
    bare, said = _lyrics_against_score(params, score, copy_bodies=False)
    if cover_context(params, source_s, style, bare, score)["left"] < 0:
        return lyrics, matched
    said["sections_copied"] = 0
    said["copies_dropped"] = {"sections": matched["sections_copied"],
                              "bytes": len((lyrics or "").encode("utf-8")) - len((bare or "").encode("utf-8")),
                              "reason": "with the copied sections the cover did not fit yue2.cpp's context; their "
                                        "tags stay"}
    return bare, said


async def _cover_on_yue2(runner: Any, job: dict, prepared: _Prepared, engine: Any,
                         engine_job: List[Optional[str]]) -> None:
    """SheetSage2's score of the source (heard levelled when it is too loud), the Vocal voice alone when asked,
    the style made to agree with the score and the lyrics matched to its sections, then the from-text yue2 path
    with the score as each variant's `abc` and the source's length asked for (`yue2_cover_length`)."""
    from .runner import _JobFailure, variant_seed, yue2_request_name
    job_id, params = job["id"], job["params"]
    backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
    out_dir = runner.generated_root / job_id
    await runner._progress(job_id, 0.02)
    await runner._start_engine(job_id, js.ENGINE_YUE2, engine, backbone=backbone, adapters=[])
    problem = getattr(engine, "transcriber_problem", lambda: "the supervisor does not report a transcriber")()
    if problem:
        raise _JobFailure(f"yue2.cpp cannot transcribe the source: {problem}. A cover on acestep.cpp runs without "
                          "it (engine acestep)")
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    source_s = prepared.dress.qa_override["requested_s"] if prepared.dress.qa_override else float(params["duration_s"])
    heard, level = await _level_for_transcriber(runner, prepared.source_wav, out_dir)
    if TRANSCRIBE_PAYLOAD in have:
        raw = await runner._call(runner.store.read_payload, job_id, TRANSCRIBE_PAYLOAD)
    else:
        raw = await _transcribe(runner, job_id, engine, heard, params.get("cot") == "melody", engine_job, source_s)
        await runner._call(runner.store.write_payload, job_id, TRANSCRIBE_PAYLOAD, raw, endpoint="/transcribe")
    try:
        abc = json.loads(raw.decode("utf-8")).get("abc")
    except (ValueError, UnicodeDecodeError, AttributeError) as exc:
        raise _JobFailure(f"the /transcribe answer is not the JSON yue2.cpp returns: {exc}")
    if not isinstance(abc, str) or not abc.strip():
        raise _JobFailure("SheetSage2 heard no score in the source; a cover on yue2.cpp needs one (try acestep)")
    score = cs.keep_vocal_voice(abc) if params.get("vocal_only") else abc
    style, style_changes = cs.agree_style(caption_sent(params), score)
    lyrics, matched = _lyrics_against_score(params, score)
    lyrics, matched = _fit_without_copies(params, source_s, style, score, lyrics, matched)
    context = check_cover_context(params, source_s, style, lyrics, score)
    for index in range(int(params["variants"])):
        name = yue2_request_name(index + 1)
        if name not in have:
            body = build_yue2_song_body(params, variant_seed(prepared.seed, index), score, style=style,
                                        lyrics=lyrics, source_s=source_s)
            await runner._call(runner.store.write_payload, job_id, name, body, endpoint="/synth")
    now = await runner._get(job_id)
    sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == TRANSCRIBE_PAYLOAD), None)
    if sha:
        prepared.dress.extra_payloads[TRANSCRIBE_PAYLOAD] = sha
    song = prepared.dress.song
    song["score_abc_sha256"] = prov.text_sha256(abc)
    if score != abc:
        song["score_sent_sha256"] = prov.text_sha256(score)
    song["transcribe_level"] = level
    song["style_sent"] = style
    song["style_changes"] = style_changes
    song["section_match"] = matched
    song["length"] = {"source_s": round(source_s, 3), **yue2_cover_length(source_s),
                      "by": "the cap after Ruach Studio's rule for a song over a backing, reimplemented in DPC; "
                            "the floor at the source's own length, not a second under it",
                      "context": context}
    await runner._progress(job_id, 0.1)
    await runner._produce_yue2(job_id, text_view(params), prepared.seed, engine, engine_job)


def _score_of(raw: bytes, engine_name: str) -> str:
    """The ABC score in a stored `transcribe.result.json` (`{"abc": ...}`); `_JobFailure` when it holds none."""
    from .runner import _JobFailure
    try:
        abc = json.loads(raw.decode("utf-8")).get("abc")
    except (ValueError, UnicodeDecodeError, AttributeError) as exc:
        raise _JobFailure(f"the stored score is not the JSON {engine_name} returns: {exc}")
    if not isinstance(abc, str) or not abc.strip():
        raise _JobFailure("SheetSage2 heard no score in the source; a cover needs one (try acestep)")
    return abc


async def _score_on_audiocpp(runner: Any, job_id: str, engine: Any, heard: Path, source_s: float) -> bytes:
    """SheetSage2 on audio.cpp (`/v1/tasks/run`, the levelled mono source at the model's rate): the `score` artifact's
    text, as the bytes `{"abc": ..., "engine": "audio.cpp"}` the job stores like yue2.cpp's `/transcribe` answer."""
    from . import audiocpp as ac
    from .runner import _artifact_text, _JobFailure
    await runner._check(job_id)
    timeout_s = transcribe_timeout_s(runner.engine_job_timeout_s, source_s)
    result = await runner._engine_call(job_id, engine, engine.run_task(
        ac.SHEETSAGE2_MODEL_ID, {}, source=heard, rate=ac.SHEETSAGE2_INPUT_RATE, channels=1, timeout_s=timeout_s))
    raw = next((a.get("payload") for a in (result.get("artifacts") or [])
                if isinstance(a, Mapping) and a.get("id") == "score"), None)
    # The server sends every artifact as Base64 (`runner._artifact_text`); text that already opens with an ABC header
    # field (`X:`; Base64 has no colon) is taken as it is.
    abc = _artifact_text(raw)
    if abc is None and isinstance(raw, str) and re.match(r"\s*[A-Za-z]:", raw):
        abc = raw
    if not isinstance(abc, str) or not abc.strip():
        raise _JobFailure("SheetSage2 on audio.cpp answered no score for the source; a cover needs one (try acestep)")
    return json.dumps({"abc": abc, "engine": ac.ENGINE_ID}, ensure_ascii=False).encode("utf-8")


async def _rosvot_on_audiocpp(runner: Any, job_id: str, engine: Any, source: Path, source_s: float,
                              separator_precision: Any = None) -> bytes:
    """ROSVOT's notes of the source's vocal, on audio.cpp under the job's lease: Mel-Band RoFormer separates the vocal
    stem (`runner._separate_on_audiocpp`), the stem is cut into requests of at most `rosvot_score.CHUNK_MAX_S` (one
    when it is shorter), each is run with `output_format=json`, and the notes are put back at their place in the stem.
    The bytes of `{"engine", "stem_s", "chunks": [{start_s, end_s, notes}], "notes": [[pitch, start_s, end_s]]}`, the
    payload `rosvot.notes.json`. `separator_precision` is the one pinned at registration (None: read now).
    `_JobFailure` when ROSVOT's answer holds no notes list."""
    from . import audiocpp as ac
    from . import region_edit as re_
    from .runner import _JobFailure
    work = await asyncio.to_thread(engine.work_dir)
    try:
        vocals, _instrumental, identity = await runner._separate_on_audiocpp(
            job_id, engine, source, work, separator_precision)
        # the package's hash comes from the identity's cache (`package_pin_problem` hashed it before the run)
        mine = await asyncio.to_thread(engine.identity, packages={"rosvot": engine.rosvot_registration().path})
        rosvot_sha = mine.get("models", {}).get("rosvot", {}).get("sha256")
        pcm = await asyncio.to_thread(re_.read_pcm, vocals)
        mono = pcm.data.mean(axis=1)
        silent = await asyncio.to_thread(rs.silent_frames, mono, pcm.rate)
        plan = rs.plan_chunks(silent, rs.SILENCE_HOP_S, pcm.frames / pcm.rate)
        chunks: List[Dict[str, Any]] = []
        notes: List[rs.Note] = []
        for number, (start_s, end_s) in enumerate(plan):
            await runner._check(job_id)
            first = int(round(start_s * pcm.rate))
            last = pcm.frames if number == len(plan) - 1 else int(round(end_s * pcm.rate))
            path = vocals
            if len(plan) > 1:
                path = work / f"rosvot-{number}.wav"
                await asyncio.to_thread(re_.write_wav_s24, path, [mono[first:last, None]], rate=pcm.rate, channels=1)
            result = await runner._engine_call(job_id, engine, engine.run_task(
                ac.ROSVOT_MODEL_ID, {"options": {"output_format": "json"}}, source=path, rate=ac.ROSVOT_INPUT_RATE,
                channels=1, timeout_s=transcribe_timeout_s(runner.engine_job_timeout_s, (last - first) / pcm.rate)))
            try:
                heard = rs.notes_of(result)
            except rs.RosvotScoreError as exc:
                raise _JobFailure(f"ROSVOT on audio.cpp: {exc}")
            notes += rs.shift(heard, first / pcm.rate)
            chunks.append({"start_s": round(first / pcm.rate, 3), "end_s": round(last / pcm.rate, 3),
                           "notes": sum(1 for n in heard if n[0] != 0)})   # rests are not notes, as `notes_heard`
    finally:
        await asyncio.to_thread(engine.release_work_dir, work)
    body = {"engine": ac.ENGINE_ID, "stem_s": round(pcm.frames / pcm.rate, 3), "chunks": chunks,
            "separator": {k: identity.get("models", {}).get("separator", {}).get(k) for k in ("name", "sha256")},
            "rosvot": {"name": ac.ROSVOT_NAME, "sha256": rosvot_sha},
            "notes": [[p, round(s, 4), round(e, 4)] for p, s, e in notes]}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _score_with_rosvot(abc: str, raw: bytes) -> Tuple[str, Dict[str, Any]]:
    """`(score, record)`: SheetSage2's `abc` with its Vocal voice written from a stored `rosvot.notes.json`
    (`rosvot_score.replace_vocal`); the record is what the take's `song.vocal_notes_from` says. `_JobFailure` when the
    payload or the score cannot be used."""
    from .runner import _JobFailure
    try:
        doc = json.loads(raw.decode("utf-8"))
        notes = [(int(p), float(s), float(e)) for p, s, e in doc["notes"]]
        score, report = rs.replace_vocal(abc, notes)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise _JobFailure(f"the vocal notes from ROSVOT cannot be written into the score: {exc}")
    return score, {"model": "ROSVOT", "payload": ROSVOT_PAYLOAD, "chunks": doc.get("chunks"),
                   "stem_s": doc.get("stem_s"), "separator": doc.get("separator"), "rosvot": doc.get("rosvot"), **report}


def yue2_cover_tokens(source_s: float) -> Tuple[int, int]:
    """`(semantic_min_tokens, semantic_max_tokens)` of a cover on audio.cpp: the floor is the source's own frame count
    (`yue2_cover_length`), the cap the budget yue2.cpp's request gives (`job_schemas.yue2_semantic_budget`: the
    source's seconds and one more, past the preset's 9000 only when the source needs it), never under the floor."""
    length = yue2_cover_length(source_s)
    floor = int(length["semantic_sampling"]["min_tokens"])
    return floor, max(floor, js.yue2_semantic_budget(length))


async def _cover_on_audiocpp(runner: Any, job: dict, prepared: _Prepared, engine: Any) -> None:
    """The cover of `_cover_on_yue2` with both steps on audio.cpp under the job's one lease: SheetSage2's score of the
    source (heard levelled when it is too loud), then the same preparation of style and lyrics against the score, then
    YuE2 on audio.cpp with the score as each variant's `options.abc` and the source's length as its token floor."""
    from . import audiocpp as ac
    from .runner import ace_music_request_name, build_yue2_audiocpp_body, variant_seed
    job_id, params = job["id"], job["params"]
    backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
    out_dir = runner.generated_root / job_id
    await runner._progress(job_id, 0.02)
    precision = runner._song_precision.get(job_id) or engine.yue2_precision(backbone)
    sheet_precision = ac.SHEETSAGE2_PRECISIONS[ac.SHEETSAGE2_PRECISION]
    use_rosvot = params.get(js.VOCAL_NOTES_PARAM) == js.VOCAL_NOTES_ROSVOT
    # Every package is checked against its pin before the score run, so a bad YuE2 package fails first.
    checked = [(ac.YUE2_FAMILY, precision, backbone), (ac.SHEETSAGE2_FAMILY, sheet_precision, None)]
    registered = [engine.sheetsage2_registration(), engine.yue2_registration(backbone, precision)]
    if use_rosvot:
        mel = engine.mel_band_roformer_precision()
        checked += [(ac.MEL_BAND_ROFORMER_FAMILY, mel, None),
                    (ac.ROSVOT_FAMILY, ac.ROSVOT_PRECISIONS[ac.ROSVOT_PRECISION], None)]
        registered += [engine.mel_band_roformer_registration(mel), engine.rosvot_registration()]
    for family, chosen, which in checked:
        mismatch = await asyncio.to_thread(engine.package_pin_problem, family, chosen, *([which] if which else []))
        if mismatch:
            raise MusicEngineError("not_installed", mismatch)
    # One start registers all of them: the server holds one model at a time and loads each at its first run, so the
    # separation, the notes and the song need no restart between them (`AudioCppServer._serves`).
    await runner._start_engine(job_id, ac.KEY, engine, models=registered)
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    source_s = prepared.dress.qa_override["requested_s"] if prepared.dress.qa_override else float(params["duration_s"])
    heard, level = await _level_for_transcriber(runner, prepared.source_wav, out_dir)
    if TRANSCRIBE_PAYLOAD in have:
        raw = await runner._call(runner.store.read_payload, job_id, TRANSCRIBE_PAYLOAD)
    else:
        raw = await _score_on_audiocpp(runner, job_id, engine, heard, source_s)
        await runner._call(runner.store.write_payload, job_id, TRANSCRIBE_PAYLOAD, raw, endpoint="/v1/tasks/run")
    abc = _score_of(raw, "audio.cpp")
    notes_record: Optional[Dict[str, Any]] = None
    sent = abc                       # SheetSage2's score, with its Vocal voice from ROSVOT when the job asks
    if use_rosvot:
        if ROSVOT_PAYLOAD in have:
            raw_notes = await runner._call(runner.store.read_payload, job_id, ROSVOT_PAYLOAD)
        else:
            raw_notes = await _rosvot_on_audiocpp(runner, job_id, engine, prepared.source_wav, source_s, mel)
            await runner._call(runner.store.write_payload, job_id, ROSVOT_PAYLOAD, raw_notes,
                               endpoint="/v1/tasks/run")
        sent, notes_record = _score_with_rosvot(abc, raw_notes)
    score = cs.keep_vocal_voice(sent) if params.get("vocal_only") else sent
    style, style_changes = cs.agree_style(caption_sent(params), score)
    lyrics, matched = _lyrics_against_score(params, score)
    lyrics, matched = _fit_without_copies(params, source_s, style, score, lyrics, matched)
    context = check_cover_context(params, source_s, style, lyrics, score)
    min_tokens, max_tokens = yue2_cover_tokens(source_s)
    view = text_view(params, style)
    if lyrics is not None:       # as `build_yue2_song_body` sends them: none matched leaves the job's own lines
        view["lyrics"] = lyrics
    for index in range(int(params["variants"])):
        name = ace_music_request_name(index + 1)
        if name not in have:
            body = build_yue2_audiocpp_body(view, variant_seed(prepared.seed, index), abc=score,
                                            min_tokens=min_tokens, max_tokens=max_tokens)
            await runner._call(runner.store.write_payload, job_id, name, body, endpoint="/v1/tasks/run")
    now = await runner._get(job_id)
    sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == TRANSCRIBE_PAYLOAD), None)
    if sha:
        prepared.dress.extra_payloads[TRANSCRIBE_PAYLOAD] = sha
    song = prepared.dress.song
    song["score_abc_sha256"] = prov.text_sha256(abc)
    if score != abc:
        song["score_sent_sha256"] = prov.text_sha256(score)
    if notes_record is not None:
        song["vocal_notes_from"] = notes_record
        notes_sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == ROSVOT_PAYLOAD), None)
        if notes_sha:
            prepared.dress.extra_payloads[ROSVOT_PAYLOAD] = notes_sha
    song["transcribe_level"] = level
    song["style_sent"] = style
    song["style_changes"] = style_changes
    song["section_match"] = matched
    song["length"] = {"source_s": round(source_s, 3), "semantic_min_tokens": min_tokens,
                      "semantic_max_tokens": max_tokens,
                      "by": "the floor at the source's own frame count, the cap after Ruach Studio's rule for a song "
                            "over a backing (yue2_cover_length), sent as audio.cpp's semantic_min_tokens and "
                            "semantic_max_tokens",
                      "context": context}
    await runner._progress(job_id, 0.1)
    await runner._produce_yue2_on_audiocpp(job_id, view, prepared.seed, engine, precision, progress_from=0.1)


# -- same style on yue2.cpp: the describer, the codes, the section ---------------------------------------


def _describe_reason(doc: Mapping[str, Any]) -> str:
    return str(doc.get("reason") or "the describer gave no answer")


def _describe_said(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """The take's `song.describe`: what the describer was and did, by name and hash (the answer is the payload);
    `free_answer_blank: True` when a window's free answer came back blank, so the JSON was asked for alone and the
    description was not kept (`describe.py`)."""
    out: Dict[str, Any] = {"status": doc.get("status"), "payload": describe.DESCRIBE_PAYLOAD}
    if doc.get("status") == describe.DONE:
        out.update({"alias": doc.get("alias"), "model": doc.get("model"), "answer_sha256": describe.answer_sha256(doc),
                    "whole": doc.get("whole"), "windows": doc.get("windows"), "cached": bool(doc.get("cached")),
                    "role": "describes only; never ranks (it scored every take 10/10 on 2026-11-26)"})
        if doc.get("free_answer_blank"):
            out["free_answer_blank"] = True
    else:
        out["reason"] = _describe_reason(doc)
    return out


async def _describe_for_job(runner: Any, job: dict, have: set, source: Path, audio: Optional[Mapping[str, Any]],
                            entry: Mapping[str, Any]) -> Dict[str, Any]:
    """A same-style job's description (`describe.py`), once per job: the payload when the job already has one, else
    a skipped record when nothing is asked of the describer, else the runner's describer (which reuses one kept by
    the audio's hash). Written as the payload `describe.result.json` before the card; never raises for the
    describer's own failure (the record says why)."""
    job_id, params = job["id"], job["params"]
    if describe.DESCRIBE_PAYLOAD in have:
        raw = await runner._call(runner.store.read_payload, job_id, describe.DESCRIBE_PAYLOAD)
        try:
            doc = json.loads(raw.decode("utf-8"))
            if isinstance(doc, dict):
                return doc
        except (ValueError, UnicodeDecodeError):
            pass
        return describe.failed("the stored description is not JSON", None)
    content_hash = params.get("source_content_hash") or entry.get("content_hash")
    if not describe.needs_describer(params):
        doc = describe.skipped("not asked: the style is typed and no Keep box waits for a value", content_hash)
    elif getattr(runner, "_describer", None) is None:
        doc = describe.skipped("this DPC runs no describer", content_hash)
    else:
        source_s = (audio["frames"] / audio["rate"]) if audio else float(params.get("source_duration_s") or 0)
        try:
            doc = await runner._describer(source, content_hash, source_s, runner.generated_root / job_id)
        except Exception as exc:       # the describer is advice: its failure is recorded, never the job's
            logger.warning("music: job %s: the describer failed", job_id, exc_info=True)
            doc = describe.failed(f"{type(exc).__name__}: {exc}", None, content_hash)
    body = json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8")
    await runner._call(runner.store.write_payload, job_id, describe.DESCRIBE_PAYLOAD, body, endpoint=None)
    have.add(describe.DESCRIBE_PAYLOAD)
    return doc


def cut_head(source: Path, start: int, end: int, dest: Path, cut_s: float, fade_ms: float = PROMPT_CUT_FADE_MS) -> Dict[str, Any]:
    """Write the WAV at `source[start:end]` (one audio part of an engine answer on disk) to `dest` as 24-bit PCM
    without its first `cut_s` seconds: exactly `round(cut_s x rate)` frames go, then the first `fade_ms` of what is
    left rise from silence (a linear fade, so the take does not open mid-wave). Blocking. ValueError when less than
    a second would be left: the model ended with the section and wrote nothing new."""
    from . import region_edit as re_
    import numpy as np
    pcm = re_.read_pcm(source, start, end)
    cut = int(round(float(cut_s) * pcm.rate))
    left = pcm.frames - cut
    if left < pcm.rate:
        raise ValueError(f"the take is {pcm.frames / pcm.rate:.2f} s with its {cut_s:g} s opening section; less than a "
                         "second of new music is left after the cut (the model ended with the section)")
    body = np.array(pcm.data[cut:], dtype=np.float32)
    fade = min(left, int(round(float(fade_ms) * pcm.rate / 1000.0)))
    if fade > 0:
        body[:fade] *= (np.arange(fade, dtype=np.float32) / np.float32(fade))[:, None]
    try:
        re_.write_wav_s24(dest, [body], rate=pcm.rate, channels=pcm.channels)
    except BaseException:
        try:
            Path(dest).unlink()
        except OSError:
            pass
        raise
    return {"frames_cut": cut, "frames_kept": left, "rate": pcm.rate, "fade_frames": fade}


def tokens_cache_path(generated_root: Path, sha256: str) -> Optional[Path]:
    """`<music>/tokens/<sha256 of the decoded source>.json`: the codes of one decoded audio, kept across jobs."""
    name = str(sha256 or "").replace(":", "-")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
        return None
    return Path(generated_root).parent / TOKENS_DIR_NAME / f"{name}.json"


def parse_codes(raw: bytes) -> List[int]:
    """The codes of a `/tokenize` answer (`{"codes": "1,2,3"}`, yue-server.cpp `run_tokenize`); ValueError when it is
    not that."""
    doc = json.loads(raw.decode("utf-8"))
    text = doc.get("codes") if isinstance(doc, dict) else None
    if not isinstance(text, str):
        raise ValueError("the answer has no codes")
    codes = [int(c) for c in re.split(r"[,\s]+", text) if c]
    if not codes or any(c < 0 for c in codes):
        raise ValueError("the codes are empty or negative")
    return codes


async def _tokenize(runner: Any, job_id: str, engine: Any, wav: Path, engine_job: List[Optional[str]],
                    source_s: float) -> bytes:
    """yue2.cpp `POST /tokenize` (the source as the `audio` part), polled to its end under one deadline that grows
    with the source like `/transcribe`'s; the answer's bytes (`{"codes": ...}`)."""
    from .runner import _JobFailure
    await runner._check(job_id)
    timeout_s = transcribe_timeout_s(runner.engine_job_timeout_s, source_s)

    async def call() -> bytes:
        eid = await engine.submit_form("/tokenize", b"{}", [("audio", wav, "audio/wav")])
        engine_job[0] = eid
        while True:
            await runner._check(job_id)
            status = await engine.job_status(eid)
            if status == "done":
                break
            if status in ("failed", "cancelled"):
                raise _JobFailure(engine.failure(f"{engine.DISPLAY} /tokenize job {eid} {status}", eid))
            await asyncio.sleep(runner.engine_poll_s)
        _ctype, raw = await engine.fetch_result(eid, None)
        engine_job[0] = None
        return raw or b""

    try:
        return await asyncio.wait_for(call(), timeout_s)
    except asyncio.TimeoutError:
        eid = engine_job[0]
        if eid:
            await engine.cancel(eid)
        raise _JobFailure(f"{engine.DISPLAY} /tokenize job {eid or '(not yet accepted)'} did not finish within "
                          f"{timeout_s:g} s")


YUE2_CODES_ENGINE = "yue2.cpp"


def _codes_engine(raw: bytes) -> Optional[str]:
    """The engine a `tokenize.result.json` names (`engine`), None for one that names none (made by yue2.cpp before the
    payload said so) or that is not an object."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    word = doc.get("engine") if isinstance(doc, dict) else None
    return word if isinstance(word, str) and word else None


def _with_engine(raw: bytes, engine: str) -> bytes:
    """`raw`, a `/tokenize` answer, with the engine that made it beside the codes; as it is when it is no object."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return raw
    if not isinstance(doc, dict):
        return raw
    return json.dumps({**doc, "engine": engine}, ensure_ascii=False).encode("utf-8")


async def _source_codes(runner: Any, job: dict, prepared: _Prepared, engine: Any,
                        engine_job: List[Optional[str]]) -> Tuple[bytes, bool]:
    """The source's codes for a same-style job: its payload, else the ones kept for the same decoded audio, else
    `/tokenize`; written as the payload `tokenize.result.json` and kept by the audio's sha256. `(raw, cached)`."""
    from .runner import _JobFailure
    job_id = job["id"]
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    if TOKENIZE_PAYLOAD in have:
        stored = await runner._call(runner.store.read_payload, job_id, TOKENIZE_PAYLOAD)
        made_by = _codes_engine(stored)
        if made_by not in (None, YUE2_CODES_ENGINE):
            # A route change between runs of one job (a restart): the codes in the payload are another engine's, and
            # the record would say yue2.cpp made them.
            raise _JobFailure(f"the job's stored codes were made by {made_by}'s audio tokenizer, not yue2.cpp's; "
                              "propose the job again")
        return stored, True
    audio = prepared.dress.song.get("source_audio") or {}
    cache = tokens_cache_path(runner.generated_root, audio.get("sha256") or "")
    raw: Optional[bytes] = None
    cached = False
    if cache is not None:
        try:
            raw = await asyncio.to_thread(cache.read_bytes)
            parse_codes(raw)
            cached = True
        except (OSError, ValueError):
            raw = None
    if raw is None:
        source_s = (audio.get("frames") or 0) / (audio.get("rate") or 1)
        raw = await _tokenize(runner, job_id, engine, prepared.source_wav, engine_job, source_s)
        try:
            parse_codes(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise _JobFailure(f"the /tokenize answer is not the codes yue2.cpp returns: {exc}")
        if cache is not None:
            def keep() -> None:
                cache.parent.mkdir(parents=True, exist_ok=True)
                from .store import atomic_write_text
                atomic_write_text(cache, raw.decode("utf-8"))
            try:
                await asyncio.to_thread(keep)
            except OSError:
                logger.warning("music: the codes of job %s were not kept", job_id, exc_info=True)
    await runner._call(runner.store.write_payload, job_id, TOKENIZE_PAYLOAD, _with_engine(raw, YUE2_CODES_ENGINE),
                       endpoint="/tokenize")
    return raw, cached


async def _words_before_the_engine(runner: Any, job: dict, prepared: _Prepared, engine: Any,
                                   names: set) -> Tuple[Optional[str], Dict[str, Any]]:
    """`_section_words` for a same-style job whose request payloads (`names`) are not all written yet, or that has the
    words' own payload (a kept payload is read again, never heard twice); else `(None, unchanged)`: the job's requests
    were written before this run and carry their words already. Before the engine is up: Whisper is granted the job's
    card while the engine is down."""
    have = {p["name"] for p in (await runner._get(job["id"]) or {}).get("payloads") or []}
    if names - have or SECTION_WORDS_PAYLOAD in have:
        return await _section_words(runner, job, prepared, engine)
    return None, {"status": "unchanged", "reason": "the job's requests were written before this run"}


def _context_with_words(params: Mapping[str, Any], style: str, words_first: Optional[str],
                        words_said: Dict[str, Any]) -> Tuple[Dict[str, int], Optional[str], Dict[str, Any]]:
    """`check_song_context` for the text a same-style song sends, with the section's words first; when only they make it
    overflow, the lyrics go as they are and the take's `song.section_words` says why. `(context, words, said)`;
    `_JobFailure` when the text overflows without them too."""
    from .runner import _JobFailure
    try:
        return check_song_context(params, style, words_first), words_first, words_said
    except _JobFailure:
        if words_first is None:
            raise
        return (check_song_context(params, style), None,
                {**words_said, "status": "dropped",
                 "reason": "with the section's words first the text did not fit yue2.cpp's context; the lyrics "
                           "are sent as they are"})


async def _same_style_on_yue2(runner: Any, job: dict, prepared: _Prepared, engine: Any,
                              engine_job: List[Optional[str]]) -> None:
    """The section's words (`_section_words`, before the engine is up: Whisper is granted the job's card while the
    engine is down), the source's codes (`/tokenize`, once per decoded audio), each variant's `/synth` opening on the
    section with the merged style, then the from-text yue2 path; each take is heard and cut at our first line before
    it is stored (`hear_takes`), its share of our words recorded and the takes ranked by it (`record_heard`), else
    `_store_take` cuts the section off (module docstring)."""
    from .runner import _JobFailure, variant_seed, yue2_request_name
    job_id, params = job["id"], job["params"]
    backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
    await runner._progress(job_id, 0.02)
    names = {yue2_request_name(i + 1) for i in range(int(params["variants"]))}
    words_first, words_said = await _words_before_the_engine(runner, job, prepared, engine, names)
    await runner._start_engine(job_id, js.ENGINE_YUE2, engine, backbone=backbone, adapters=[])
    problem = getattr(engine, "tokenizer_problem", lambda: "the supervisor does not report an audio tokenizer")()
    if problem:
        raise _JobFailure(f"yue2.cpp cannot read the source's codes: {problem}")
    raw, cached = await _source_codes(runner, job, prepared, engine, engine_job)
    try:
        codes = parse_codes(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise _JobFailure(f"the stored codes of the source do not parse: {exc}")
    sec = params["source_section"]
    end_frame = round(float(sec["end_s"]) * js.YUE2_FRAME_RATE)
    if end_frame > len(codes):
        raise _JobFailure(f"the section ends at {sec['end_s']:g} s, past the source's {len(codes)} codes "
                          f"({len(codes) / js.YUE2_FRAME_RATE:g} s at {js.YUE2_FRAME_RATE} a second)")
    tokens = ",".join(str(c) for c in codes)
    style = prepared.style if prepared.style is not None else caption_sent(params)
    context, words_first, words_said = _context_with_words(params, style, words_first, words_said)
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    for index in range(int(params["variants"])):
        name = yue2_request_name(index + 1)
        if name not in have:
            body = build_yue2_song_body(params, variant_seed(prepared.seed, index), style=style,
                                        lyrics=words_first, source_tokens=tokens)
            await runner._call(runner.store.write_payload, job_id, name, body, endpoint="/synth")
    now = await runner._get(job_id)
    sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == TOKENIZE_PAYLOAD), None)
    if sha:
        prepared.dress.extra_payloads[TOKENIZE_PAYLOAD] = sha
    song = prepared.dress.song
    song["codes"] = {"payload": TOKENIZE_PAYLOAD, "count": len(codes), "frame_rate": js.YUE2_FRAME_RATE,
                     "kept_across_jobs": cached, "by": "yue2.cpp POST /tokenize (the audio tokenizer, --tokenizer)"}
    song["prompt_cut"] = {"cut": True, "section_s": section_s_of(params), "fade_in_ms": PROMPT_CUT_FADE_MS,
                          "at": "the section's length x the take's sample rate, in whole samples"}
    song["cfg_scale"] = SIMILAR_CFG_SCALE
    song["section_words"] = words_said
    now = await runner._get(job_id)
    sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == SECTION_WORDS_PAYLOAD), None)
    if sha:
        prepared.dress.extra_payloads[SECTION_WORDS_PAYLOAD] = sha
    if lyric_words(params.get("lyrics")):
        prepared.dress.hear_takes = hear_takes
    else:
        song["prompt_cut"]["why_not_measured"] = "the job has no lyrics, so there is no first line to cut at"
    song["length"] = {"section_s": section_s_of(params), "new_part_s": float(params["duration_s"]),
                      "duration_sent_s": round(float(params["duration_s"]) + section_s_of(params), 3),
                      "context": context}
    await runner._progress(job_id, 0.1)
    await runner._produce_yue2(job_id, text_view(params, style), prepared.seed, engine, engine_job)


# -- same style on audio.cpp: the section as its own WAV, its codes, the song -------------------------------------


def write_section(source: Path, start_s: float, end_s: float, dest: Path) -> float:
    """The WAV at `source` from `start_s` to `end_s` seconds as its own 24-bit file at `dest` (its channels and rate kept:
    audio.cpp mixes down and resamples itself), and its seconds. audio.cpp normalises the codes over the whole file it
    is given, so the section is cut here rather than named by bounds (docs/models/yue2.md, "Continuing From a
    Recording"). Blocking. ValueError when less than a second is there to cut."""
    from . import region_edit as re_
    pcm = re_.read_pcm(source)
    first = max(0, int(round(float(start_s) * pcm.rate)))
    last = min(pcm.frames, int(round(float(end_s) * pcm.rate)))
    if last - first < pcm.rate:
        raise ValueError(f"the section {start_s:g}-{end_s:g} s holds less than a second of the {pcm.frames / pcm.rate:.2f} "
                         "s source")
    re_.write_wav_s24(dest, [pcm.data[first:last]], rate=pcm.rate, channels=pcm.channels)
    return (last - first) / pcm.rate


def _codes_payload(codes: List[int], extra: Mapping[str, Any]) -> bytes:
    """The payload `tokenize.result.json` of a same-style job on audio.cpp: `{"codes": "1,2,3", ...}` as yue2.cpp's
    `/tokenize` answers (`parse_codes` reads both), with what made them beside."""
    return json.dumps({"codes": ",".join(str(c) for c in codes), **dict(extra)}, ensure_ascii=False).encode("utf-8")


def _written_section_s(raw: bytes, requested_s: float) -> float:
    """The seconds of the section WAV the payload says were written (`section.written_s`), else `requested_s`."""
    try:
        written = json.loads(raw.decode("utf-8"))["section"]["written_s"]
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return requested_s
    return float(written) if isinstance(written, (int, float)) and not isinstance(written, bool) and written > 0 \
        else requested_s


def section_codes_request(style: str, seed: int, wav: Path) -> Dict[str, Any]:
    """The `request` that has the YuE2 session turn `wav`, the section's own WAV, into its codes (`stop_after` `prefix`,
    `semantic_prefix_audio`). `wav` is the one file it names: in the engine's scratch folder (`engine.work_dir`), which
    lies in the folder the server may read from (`AudioCppServer.read_folders`), and absolute."""
    return {"lyrics": "", "seed": int(seed),
            "options": {"style": style, "stop_after": "prefix", "semantic_prefix_audio": str(wav)}}


async def _section_codes_on_audiocpp(runner: Any, job: dict, prepared: _Prepared, engine: Any, style: str,
                                     backbone: str) -> Tuple[bytes, bool]:
    """The codes of the job's section, from its payload `tokenize.result.json`, else from the ones kept for the same
    section WAV and tokenizer, else from audio.cpp: the section is cut into its own WAV (`write_section`, under the
    engine's scratch folder) and the YuE2 session tokenizes it alone (`stop_after` `prefix`, `semantic_prefix_audio`),
    the `semantic` artifact being the codes. Written as the payload and kept by the WAV's sha256 and the tokenizer's.
    `(raw, cached)`. `_JobFailure` when the run gives no codes."""
    from . import audiocpp as ac
    from ..managers import music_model_fetcher as mmf
    from .runner import _file_sha256, _JobFailure, yue2_audiocpp_replay
    job_id, params = job["id"], job["params"]
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    tokenizer = mmf.for_package(ac.YUE2_AUDIO_TOKENIZER_FAMILY).PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
    if TOKENIZE_PAYLOAD in have:
        stored = await runner._call(runner.store.read_payload, job_id, TOKENIZE_PAYLOAD)
        made_by = _codes_engine(stored)
        if made_by != ac.ENGINE_ID:
            raise _JobFailure(f"the job's stored codes were made by {made_by or YUE2_CODES_ENGINE}'s audio tokenizer, "
                              f"not {ac.ENGINE_ID}'s; propose the job again")
        pinned = (json.loads(stored.decode("utf-8")).get("tokenizer") or {}).get("sha256")
        if pinned != "sha256:" + tokenizer.sha256:
            raise _JobFailure("the job's stored codes were made with another audio tokenizer package than the one "
                              "pinned now; propose the job again")
        return stored, True
    sec = params["source_section"]
    work = await asyncio.to_thread(engine.work_dir)
    try:
        wav = work / "section.wav"
        try:
            section_s = await asyncio.to_thread(write_section, prepared.source_wav, float(sec["start_s"]),
                                                float(sec["end_s"]), wav)
        except (OSError, ValueError) as exc:
            raise _JobFailure(f"the section could not be cut for the audio tokenizer: {exc}")
        wav_sha = await asyncio.to_thread(_file_sha256, wav)
        cache = tokens_cache_path(runner.generated_root, f"audiocpp-{wav_sha.split(':')[-1]}-{tokenizer.sha256[:12]}")
        raw: Optional[bytes] = None
        cached = False
        if cache is not None:
            try:
                raw = await asyncio.to_thread(cache.read_bytes)
                parse_codes(raw)
                cached = True
            except (OSError, ValueError):
                raw = None
        if raw is None:
            await runner._check(job_id)
            request = section_codes_request(style, int(prepared.seed), wav)
            result = await runner._engine_call(job_id, engine, engine.run_task(
                ac.yue2_model_id(backbone), request,
                timeout_s=transcribe_timeout_s(runner.engine_job_timeout_s, section_s)))
            codes_text = yue2_audiocpp_replay(result)["semantic_tokens"]
            if not codes_text:
                raise _JobFailure("audio.cpp's audio tokenizer gave no codes for the section")
            try:
                codes = parse_codes(json.dumps({"codes": codes_text}).encode("utf-8"))
            except ValueError as exc:
                raise _JobFailure(f"the codes audio.cpp's audio tokenizer gave are not codes: {exc}")
            raw = _codes_payload(codes, {
                "engine": ac.ENGINE_ID, "section": {"start_s": float(sec["start_s"]), "end_s": float(sec["end_s"]),
                                                    "wav_sha256": wav_sha, "written_s": round(section_s, 6)},
                "tokenizer": {"file": tokenizer.name, "sha256": "sha256:" + tokenizer.sha256}})
            if cache is not None:
                def keep() -> None:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    from .store import atomic_write_text
                    atomic_write_text(cache, raw.decode("utf-8"))
                try:
                    await asyncio.to_thread(keep)
                except OSError:
                    logger.warning("music: the codes of job %s were not kept", job_id, exc_info=True)
    finally:
        await asyncio.to_thread(engine.release_work_dir, work)
    await runner._call(runner.store.write_payload, job_id, TOKENIZE_PAYLOAD, raw, endpoint="/v1/tasks/run")
    return raw, cached


async def _same_style_on_audiocpp(runner: Any, job: dict, prepared: _Prepared, engine: Any) -> None:
    """`_same_style_on_yue2` with both steps on audio.cpp under the job's one lease: the section's words (Whisper, before
    the engine is up), the section cut into its own WAV and turned into codes by the YuE2 audio tokenizer in the session
    (`_section_codes_on_audiocpp`), then each variant's `/v1/tasks/run` opening on those codes (`options.semantic_prefix`,
    the cot off, `guidance_scale` `SIMILAR_CFG_SCALE`; the floor counts the section's frames, as audio.cpp counts the
    whole stream), the takes heard and cut at our first line as on yue2.cpp (`hear_takes`)."""
    from . import audiocpp as ac
    from .runner import _JobFailure, ace_music_request_name, build_yue2_audiocpp_body, variant_seed
    job_id, params = job["id"], job["params"]
    backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
    await runner._progress(job_id, 0.02)
    precision = runner._song_precision.get(job_id) or engine.yue2_precision(backbone)
    tokenizer = ac.YUE2_AUDIO_TOKENIZER_PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
    # Every package is checked against its pin before the run, so a bad one fails the job before the server starts.
    for family, chosen, which in ((ac.YUE2_FAMILY, precision, backbone), (ac.YUE2_AUDIO_TOKENIZER_FAMILY, tokenizer, None)):
        mismatch = await asyncio.to_thread(engine.package_pin_problem, family, chosen, *([which] if which else []))
        if mismatch:
            raise MusicEngineError("not_installed", mismatch)
    names = {ace_music_request_name(i + 1) for i in range(int(params["variants"]))}
    words_first, words_said = await _words_before_the_engine(runner, job, prepared, engine, names)
    registration = engine.yue2_registration(backbone, precision, audio_tokenizer=True)
    await runner._start_engine(job_id, ac.KEY, engine, models=[registration])
    style = prepared.style if prepared.style is not None else caption_sent(params)
    raw, cached = await _section_codes_on_audiocpp(runner, job, prepared, engine, style, backbone)
    try:
        codes = parse_codes(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise _JobFailure(f"the stored codes of the section do not parse: {exc}")
    # The length `write_section` wrote (a source shorter than the section's end gives a shorter WAV), not the requested one.
    written_s = _written_section_s(raw, section_s_of(params))
    section_frames = round(written_s * js.YUE2_FRAME_RATE)
    if abs(len(codes) - section_frames) > 1:
        raise _JobFailure(f"the audio tokenizer gave {len(codes)} codes for the {written_s:g} s section; "
                          f"{section_frames} were expected at {js.YUE2_FRAME_RATE} a second")
    context, words_first, words_said = _context_with_words(params, style, words_first, words_said)
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    view = text_view(params, style)
    if words_first is not None:
        view["lyrics"] = words_first
    # audio.cpp counts the forced frames in both bounds: the floor is the section and the least new music, the cap the
    # section and the new part (`text_view`'s duration), never under the floor.
    floor = len(codes) + int(min(SIMILAR_MIN_NEW_S, float(params["duration_s"])) * js.YUE2_FRAME_RATE)
    cap = max(floor, int(round(float(view["duration_s"]) * js.YUE2_FRAME_RATE)))
    for index in range(int(params["variants"])):
        name = ace_music_request_name(index + 1)
        if name not in have:
            body = build_yue2_audiocpp_body(view, variant_seed(prepared.seed, index), min_tokens=floor, max_tokens=cap,
                                            prefix=codes, guidance_scale=SIMILAR_CFG_SCALE)
            await runner._call(runner.store.write_payload, job_id, name, body, endpoint="/v1/tasks/run")
    now = await runner._get(job_id)
    sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == TOKENIZE_PAYLOAD), None)
    if sha:
        prepared.dress.extra_payloads[TOKENIZE_PAYLOAD] = sha
    song = prepared.dress.song
    song["codes"] = {"payload": TOKENIZE_PAYLOAD, "count": len(codes), "frame_rate": js.YUE2_FRAME_RATE,
                     "kept_across_jobs": cached,
                     "by": "audio.cpp's YuE2 audio tokenizer (stop_after prefix, semantic_prefix_audio) on the section "
                           "cut into its own WAV"}
    song["prompt_cut"] = {"cut": True, "section_s": section_s_of(params), "fade_in_ms": PROMPT_CUT_FADE_MS,
                          "at": "the section's length x the take's sample rate, in whole samples"}
    song["cfg_scale"] = SIMILAR_CFG_SCALE
    song["section_words"] = words_said
    now = await runner._get(job_id)
    sha = next((p["sha256"] for p in (now or {}).get("payloads") or [] if p["name"] == SECTION_WORDS_PAYLOAD), None)
    if sha:
        prepared.dress.extra_payloads[SECTION_WORDS_PAYLOAD] = sha
    if lyric_words(params.get("lyrics")):
        prepared.dress.hear_takes = hear_takes
    else:
        song["prompt_cut"]["why_not_measured"] = "the job has no lyrics, so there is no first line to cut at"
    song["length"] = {"section_s": section_s_of(params), "new_part_s": float(params["duration_s"]),
                      "duration_sent_s": round(float(params["duration_s"]) + section_s_of(params), 3),
                      "semantic_min_tokens": floor, "semantic_max_tokens": cap, "context": context}
    await runner._progress(job_id, 0.1)
    await runner._produce_yue2_on_audiocpp(job_id, view, prepared.seed, engine, precision, progress_from=0.1,
                                           registration=registration)


# -- same style on yue2.cpp: the section's words, the cut at our first line, the words heard -------------------


def section_words_first_of(params: Mapping[str, Any]) -> bool:
    """Whether a same-style job puts the section's words first: its `section_words_first`; a record written before
    the switch has no key and runs as it was proposed, without them."""
    return params.get(js.SECTION_WORDS_FIRST) is True


_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
_TAG_RE = re.compile(r"\[[^\]]*\]")
# The stress marks a lyric may carry (U+0301, U+0300: `lyrics_prep`), taken out before words are read; every other
# mark stays, so a short i (U+0439) is not read as i, as `qc.lyrics_words`' WER does.
_STRESS = dict.fromkeys((0x0301, 0x0300), None)


def words_of(text: str) -> List[str]:
    """The words of a text as the lyrics and Whisper are compared: section tags dropped, stress marks taken out, lower
    case, yo read as ye (U+0451 as U+0435), punctuation gone."""
    text = unicodedata.normalize("NFD", _TAG_RE.sub(" ", str(text or ""))).translate(_STRESS)
    text = unicodedata.normalize("NFC", text).lower().replace("\u0451", "\u0435").replace("+", "")
    return [w.replace("\u2019", "'") for w in _WORD_RE.findall(text)]


def sung_lines(lines: Any) -> List[str]:
    """The lines of a lyric that are sung: not a section tag or a stage note (`_timed_rows`' rule), with a word."""
    out: List[str] = []
    for line in lines or []:
        s = str(line).strip()
        if s and s[0] not in "([" and words_of(s):
            out.append(s)
    return out


def lyric_words(lines: Any) -> List[str]:
    """The distinct words of a lyric's sung lines, in `words_of`' form (case, stress marks, punctuation and yo/ye do
    not count), in order of first use."""
    seen: Dict[str, None] = {}
    for line in sung_lines(lines):
        for w in words_of(line):
            seen.setdefault(w, None)
    return list(seen)


def opening_words(lines: Any) -> List[str]:
    """The words our first line is found by in a take: the first sung line's, with the next lines' while there are
    fewer than two (a line of one word has no pair to find)."""
    words: List[str] = []
    for line in sung_lines(lines):
        words += words_of(line)
        if len(words) >= 2:
            break
    return words


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def heard_words(result: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
    """The words Whisper heard (`result` as DPC's local Whisper answers with word times), each `{word, start}` in
    `words_of`' form (one heard token may give two), without those inside a segment `lyrics_filter.drop_reason`
    drops (subtitle credits, sign-offs, loops) and, in a segment with sung words before an appended credit, without the
    credit's words (`lyrics_filter.trim_credit`); and how many segments were dropped whole."""
    raw: List[Dict[str, Any]] = []
    for w in result.get("words") or []:
        if not isinstance(w, Mapping):
            continue
        start = _finite(w.get("start"))
        end = _finite(w.get("end"))
        text = str(w.get("word") or "").strip()
        if text and start is not None and (not raw or start >= raw[-1]["start"]):
            raw.append({"word": text, "start": start, "end": end if end is not None and end >= start else start})
    segments = [s for s in result.get("segments") or [] if isinstance(s, Mapping)]
    if not segments and raw:
        segments = lyrics_filter.segments_from_words(raw)
    spans: List[Tuple[float, float]] = []
    dropped = 0
    for seg in segments:
        a, b = _finite(seg.get("start")), _finite(seg.get("end"))
        reason = lyrics_filter.drop_reason(dict(seg))
        if reason is None:
            continue
        cut = lyrics_filter.trim_credit(dict(seg)) if reason == "phrase" else None
        trimmed_end = _finite(cut.get("end")) if cut is not None and lyrics_filter.drop_reason(cut) is None else None
        if trimmed_end is not None and a is not None:
            # A credit appended to sung words: only the words from the credit on go.
            spans.append((trimmed_end, (b if b is not None and b > a else a) + 0.05))
            continue
        dropped += 1
        if a is not None:
            spans.append((a - 0.05, (b if b is not None and b > a else a) + 0.05))
    out: List[Dict[str, Any]] = []
    for w in raw:
        if any(a <= w["start"] < b for a, b in spans):
            continue
        out.extend({"word": token, "start": w["start"]} for token in words_of(w["word"]))
    return out, dropped


def first_line_at(words: List[Mapping[str, Any]], opening: List[str]) -> Tuple[Optional[float], Dict[str, Any]]:
    """Where our first line begins among `words` (`heard_words`), in their seconds, or None: the first two heard words
    in a row that are two words in a row of `opening`, stepped back to where the line's first word should be when the
    pair is a later one of the line, and a first word more than `FIRST_LINE_MAX_GAP_S` before the next one placed that
    far before it. With what was heard there."""
    pairs: Dict[Tuple[str, str], int] = {}
    for k in range(len(opening) - 1):
        pairs.setdefault((opening[k], opening[k + 1]), k)
    for i in range(len(words) - 1):
        k = pairs.get((words[i]["word"], words[i + 1]["word"]))
        if k is None:
            continue
        s = max(i - k, 0)
        t = float(words[s]["start"])
        said: Dict[str, Any] = {"words_heard": [w["word"] for w in words[max(0, s - 3):i + 4]],
                                "pair": [words[i]["word"], words[i + 1]["word"]], "stepped_back_words": i - s}
        after = float(words[s + 1]["start"])
        if after - t > FIRST_LINE_MAX_GAP_S:
            said["first_word_heard_at_s"] = round(t, 3)
            t = after - FIRST_LINE_MAX_GAP_S
        return t, said
    return None, {"words_heard": [w["word"] for w in words[:8]]}


def measured_cut(section_s: float, new_s: float, words: List[Mapping[str, Any]],
                 opening: List[str]) -> Dict[str, Any]:
    """A take's `song.prompt_cut` measured on the `new_s` seconds after its `section_s` section, where Whisper heard
    `words` (their times from the section's end): cut `FIRST_LINE_LEAD_S` before our first line (`first_line_at`), else
    at the section's length, said with `fell_back` and the reason. `from_s` is where the counted words start."""
    base = {"cut": True, "section_s": section_s, "fade_in_ms": PROMPT_CUT_FADE_MS}
    t, said = first_line_at(words, opening)
    if t is None:
        return {**base, "cut_s": section_s, "fell_back": True, "from_s": 0.0, "heard": said,
                "at": "the section's length: the lyrics' first line was not heard in the take",
                "by": "Whisper word times on the take after its section"}
    rel = max(0.0, t - FIRST_LINE_LEAD_S)
    if new_s - rel < CUT_MIN_LEFT_S:
        return {**base, "cut_s": section_s, "fell_back": True, "from_s": 0.0, "heard": said,
                "first_line_at_s": round(section_s + t, 3),
                "at": "the section's length: a cut at the lyrics' first line would leave less than a second",
                "by": "Whisper word times on the take after its section"}
    return {**base, "cut_s": round(section_s + rel, 3), "fell_back": False, "from_s": round(rel, 3), "heard": said,
            "first_line_at_s": round(section_s + t, 3), "lead_s": FIRST_LINE_LEAD_S,
            "at": f"{FIRST_LINE_LEAD_S:g} s before the lyrics' first line",
            "by": "Whisper word times on the take after its section"}


def lyrics_heard_entry(words: List[Mapping[str, Any]], lyric: List[str], from_s: float,
                       transcription: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The take's QC `lyrics_heard`: the share of the lyric's distinct words (`lyric_words`) among the words heard at
    or after `from_s` (the cut), measured; never a gate."""
    wanted = set(lyric)
    heard = {w["word"] for w in words if float(w["start"]) >= from_s - 1e-6} & wanted
    entry: Dict[str, Any] = {"status": "measured", "value": round(len(heard) / len(wanted), 4) if wanted else 0.0,
                             "heard": len(heard), "total": len(wanted), "advisory": True,
                             "reason": "the share of the lyrics' distinct words Whisper heard in the cut take; the "
                                       "job's takes are ranked by it, never gated"}
    if transcription:
        entry["transcription"] = dict(transcription)
    return entry


def lyrics_heard_not_measured(reason: str) -> Dict[str, Any]:
    return {"status": js.GATE_NOT_MEASURED, "value": None, "reason": reason, "advisory": True}


def section_windows(section_s: float) -> List[Tuple[float, float]]:
    """The section in equal windows of at most `SECTION_WINDOW_MAX_S`, in seconds from its start."""
    n = max(1, math.ceil(float(section_s) / SECTION_WINDOW_MAX_S - 1e-9))
    step = float(section_s) / n
    return [(round(i * step, 3), round((i + 1) * step if i < n - 1 else float(section_s), 3)) for i in range(n)]


def section_lines(results: List[Any]) -> Tuple[List[str], int]:
    """The lines Whisper heard in the section's windows (each a result, or an exception for a window that failed), as
    lyric lines: `lyrics_filter.clean_transcript`'s segments, a window whose every segment is a hallucination giving
    none, brackets taken out (yue2.cpp reads them as tags); and how many segments were dropped."""
    lines: List[str] = []
    dropped = 0
    for result in results:
        if not isinstance(result, Mapping):
            continue
        cleaned, report = lyrics_filter.clean_transcript(dict(result))
        segments = [s for s in cleaned.get("segments") or [] if isinstance(s, Mapping)]
        if report.get("kept_raw"):
            dropped += len(segments)
            continue
        dropped += int(report.get("dropped") or 0)
        texts = [str(s.get("text") or "") for s in segments]
        if not segments and not lyrics_filter.is_hallucination_text(str(cleaned.get("text") or "")):
            texts = [str(cleaned.get("text") or "")]
        for text in texts:
            text = " ".join(text.replace("[", " ").replace("]", " ").split())
            if text and words_of(text):
                lines.append(text)
    return lines, dropped


def words_first_lyrics(lines: List[str], lyrics: str) -> str:
    """The lyrics sent with the section's own words first: a `[verse]` of the lines heard, then the job's lyrics."""
    return "[verse]\n" + "\n".join(lines) + "\n\n" + lyrics


def _write_mono(source: Path, start: int, end: Optional[int], pieces: List[Tuple[Path, float, Optional[float]]]) -> List[float]:
    """Each `(dest, from_s, to_s)` of the WAV at `source[start:end]` as a mono 24-bit WAV; their seconds. Blocking."""
    from . import region_edit as re_
    pcm = re_.read_pcm(source, start, end)
    out: List[float] = []
    for dest, a_s, b_s in pieces:
        a = max(0, min(pcm.frames, int(round(a_s * pcm.rate))))
        b = pcm.frames if b_s is None else max(a, min(pcm.frames, int(round(b_s * pcm.rate))))
        mono = pcm.data[a:b].mean(axis=1, keepdims=True)
        re_.write_wav_s24(dest, [mono], rate=pcm.rate, channels=1)
        out.append((b - a) / pcm.rate)
    return out


def _unlink(paths: List[Path]) -> None:
    for p in paths:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("music: could not remove %s", p, exc_info=True)


def _transcription_of(results: List[Any]) -> Optional[Dict[str, Any]]:
    for r in results:
        if isinstance(r, Mapping):
            return {"provider": r.get("provider"), "model": r.get("model"), "language": r.get("language")}
    return None


def _failures_of(results: Optional[List[Any]]) -> List[str]:
    return [f"{type(r).__name__}: {getattr(r, 'message', None) or r}"[:300] for r in results or []
            if isinstance(r, BaseException)]


async def _section_words(runner: Any, job: dict, prepared: _Prepared, engine: Any) -> Tuple[Optional[str], Dict[str, Any]]:
    """The lyrics a same-style job sends with the section's own words first, or None to send its lyrics as they are;
    and the take's `song.section_words`. Whisper hears the section once per job (payload `section_words.result.json`,
    read again by a resumed job); no words heard, no Whisper, or a failure: the lyrics go as they are, said why."""
    job_id, params = job["id"], job["params"]
    if not section_words_first_of(params):
        return None, {"status": "off", "reason": "section_words_first is off: the lyrics are sent as they are"}
    if not lyric_words(params.get("lyrics")):
        return None, {"status": "skipped", "reason": "the job has no lyrics to put the section's words before"}
    have = {p["name"] for p in (await runner._get(job_id) or {}).get("payloads") or []}
    if SECTION_WORDS_PAYLOAD in have:
        try:
            doc = json.loads((await runner._call(runner.store.read_payload, job_id, SECTION_WORDS_PAYLOAD))
                             .decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            doc = {"status": "failed", "reason": "the stored section words are not JSON", "lines": []}
    else:
        doc = await _hear_section(runner, job_id, params, prepared, engine)
        body = json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8")
        await runner._call(runner.store.write_payload, job_id, SECTION_WORDS_PAYLOAD, body, endpoint=None)
    lines = [str(x) for x in doc.get("lines") or [] if isinstance(x, str) and x.strip()]
    said = {k: doc[k] for k in ("status", "reason", "windows_s", "dropped", "transcription") if k in doc}
    said["payload"] = SECTION_WORDS_PAYLOAD
    if doc.get("status") != "done" or not lines:
        said["status"] = doc.get("status") if doc.get("status") != "done" else "none_heard"
        said.setdefault("reason", "Whisper heard no words in the section")
        said["reason"] = f"{said['reason']}; the lyrics are sent as they are"
        return None, said
    said["lines"] = len(lines)
    return words_first_lyrics(lines, lyrics_text(params) or ""), said


async def _hear_section(runner: Any, job_id: str, params: Mapping[str, Any], prepared: _Prepared,
                        engine: Any) -> Dict[str, Any]:
    """Whisper on the section in windows (`section_windows`): the payload `section_words.result.json`."""
    if prepared.source_wav is None or getattr(runner, "_transcribe", None) is None:
        return {"status": "skipped", "lines": [], "reason": "this DPC has no local Whisper to hear the section"}
    sec = params["source_section"]
    start_s = float(sec["start_s"])
    windows = section_windows(section_s_of(params))
    out_dir = runner.generated_root / job_id
    paths = [out_dir / f"section.w{i + 1}.heard.wav.part" for i in range(len(windows))]
    try:
        await asyncio.to_thread(_write_mono, prepared.source_wav, 0, None,
                                [(p, start_s + a, start_s + b) for p, (a, b) in zip(paths, windows)])
        # The source track's language, so a language GigaAM v4 does not hear is not sent to it (none known: it stays).
        try:
            language = await _track_language(runner, await runner._library(), (await runner._get(job_id))["track_id"])
        except Exception:
            logger.debug("music: the language of job %s's source could not be read", job_id, exc_info=True)
            language = None
        results = await runner._transcribe_in_the_jobs_use(job_id, engine, paths, language)
    except (OSError, ValueError) as exc:
        return {"status": "failed", "lines": [], "reason": f"the section could not be written for Whisper: {exc}"[:300]}
    finally:
        await asyncio.to_thread(_unlink, paths)
    if results is None:
        return {"status": "skipped", "lines": [], "reason": "this DPC has no local Whisper to hear the section"}
    lines, dropped = section_lines(results)
    doc: Dict[str, Any] = {"status": "done", "lines": lines, "dropped": dropped,
                           "windows_s": [[round(start_s + a, 3), round(start_s + b, 3)] for a, b in windows],
                           "texts": [str(r.get("text") or "").strip() if isinstance(r, Mapping) else None
                                     for r in results],
                           "by": f"DPC's local Whisper, windows of at most {SECTION_WINDOW_MAX_S:g} s, the subtitle "
                                 "credits and sign-offs dropped (lyrics_filter)"}
    transcription = _transcription_of(results)
    if transcription:
        doc["transcription"] = transcription
    failures = _failures_of(results)
    if failures:
        doc["failures"] = failures
        if len(failures) == len(results):
            doc["status"] = "failed"
            doc["reason"] = f"Whisper failed on the section: {failures[0]}"
    if doc["status"] == "done" and not lines:
        doc["reason"] = "Whisper heard no words in the section"
    return doc


async def hear_takes(runner: Any, job_id: str, engine: Any, items: List[Tuple[int, Path, int, int]]) -> None:
    """Each take of a same-style job heard by Whisper after its section, before it is stored: its cut at our first line
    (`measured_cut`, into `dress.cuts`) and the share of our words heard after the cut (`lyrics_heard_entry`, into
    `dress.heard`). Without Whisper, or when a take cannot be heard, the take is cut at the section's length and its
    share is not measured, said why."""
    dress = runner._song_dress.get(job_id)
    if dress is None:
        return
    params = dress.params
    section_s = float(dress.prompt_cut_s or 0.0)
    lyric = lyric_words(params.get("lyrics"))
    opening = opening_words(params.get("lyrics"))
    language = vocal_language.of_text(lyrics_text(params) or "")
    out_dir = runner.generated_root / job_id
    paths = [out_dir / f"take.v{variant}.heard.wav.part" for variant, *_ in items]
    lengths: List[Optional[float]] = []
    try:
        for (variant, multipart, start, end), path in zip(items, paths):
            try:
                lengths.append((await asyncio.to_thread(_write_mono, multipart, start, end,
                                                        [(path, section_s, None)]))[0])
            except (OSError, ValueError) as exc:
                logger.warning("music: take %s of job %s could not be written for Whisper: %s", variant, job_id, exc)
                lengths.append(None)
        heard = [p for p, n in zip(paths, lengths) if n is not None]
        results = await runner._transcribe_in_the_jobs_use(job_id, engine, heard, language) if heard else []
    finally:
        await asyncio.to_thread(_unlink, paths)
    answers = iter(results or [])
    for (variant, *_rest), new_s in zip(items, lengths):
        result = next(answers, None) if new_s is not None and results is not None else None
        if not isinstance(result, Mapping):
            why = ("this DPC has no local Whisper" if results is None else
                   "the take could not be written for Whisper" if new_s is None else
                   f"Whisper failed on the take: {_failures_of([result])[0] if result is not None else 'no answer'}")
            dress.cuts[variant] = {"cut": True, "section_s": section_s, "cut_s": section_s, "fell_back": True,
                                   "fade_in_ms": PROMPT_CUT_FADE_MS, "at": f"the section's length: {why}"}
            dress.heard[variant] = lyrics_heard_not_measured(why)
            continue
        words, dropped = heard_words(result)
        cut = measured_cut(section_s, float(new_s), words, opening)
        if dropped:
            cut["segments_dropped"] = dropped
        if language:
            cut["language"] = language
        dress.cuts[variant] = cut
        dress.heard[variant] = lyrics_heard_entry(words, lyric, float(cut["from_s"]),
                                                  {"provider": result.get("provider"), "model": result.get("model")})


async def record_heard(runner: Any, job_id: str) -> None:
    """Each stored take's QC `lyrics_heard` (`dress.heard`), the job's takes then ranked by it (`qc.rank_takes`). A QC
    that cannot be written is logged; the take stays."""
    dress = runner._song_dress.get(job_id)
    if dress is None or not dress.heard:
        return
    job = await runner._get(job_id)
    takes = await runner._call(runner.store.list_takes, job_id)
    for take in takes:
        entry = dress.heard.get(take.get("variant"))
        if entry is None:
            continue
        try:
            record = qc_.assemble(take, job, lyrics_heard=entry)
            await runner._call(runner.store.set_take_qc, take["id"], record)
        except Exception:
            logger.warning("music: the words heard in take %s of job %s were not recorded", take.get("id"), job_id,
                           exc_info=True)
    runner._emit(await runner._get(job_id))
