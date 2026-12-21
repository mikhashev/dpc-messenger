"""The music job runner: runs `generate_from_text` jobs on the DPC-supervised music engines,
one at a time, oldest first (SPEC §5, §6; §12 decisions 31-35, 40; ADR-051 D30-D32, D35).

A job runs on the engine its params name (`job_schemas.engine_of`): yue2.cpp by default
(Mike #198), acestep.cpp, or ACE Music V1 Flash on the audio.cpp server. They share the steps below
except where each engine's own requests and answers differ; "yue2.cpp" and "ACE Music" at the end say
how they differ. Before an engine
starts, the other music engine is made to leave the card (`MusicEngines.exclusive`: an idle
one is stopped, a busy one is waited for).

One asyncio task per backend. It takes the oldest `queued` job, runs it to `review`,
`failed` or `cancelled`, and takes the next; at start it resumes whatever is queued (a job
left `running` by a restart is settled by `MusicJobStore.open`). Each step reports to the
job store, which keeps the state machine; every store call goes through
`asyncio.to_thread`.

**One job**, in order:

1. **The LM payload.** The `/lm` body is built from the params and a seed (the job's, or
   one drawn here) and written as payload `lm.request.json` before anything is sent. A job
   resumed after a restart reuses the bytes already on disk, so its seed does not change.
2. **The card** (decision 32; ADR-052 slice S4, section 3.2). The job holds its engine's card
   lease (`music:<key>`) through `engine.in_use(...)`, one use from before `start_job` to the
   end of the job, waiting in the lease line with no deadline of its own: until the person
   cancels (`check`, read every `card_poll_s` and on every `wake()`). While it waits the job
   stays `queued` with "waiting for the card: X holds it" (`set_waiting_for_card`, the holders
   the lease names, `card_lease.holders_in_the_way`). The lease does what the matrix says for a
   music start (2.1): an idle Whisper or the idle other music engine is asked to let go, a busy
   one is waited for; an idle local LLM engine is swapped out only with `swap_when_idle` on
   (Mike #70), else waited for. The job card's "Stop X" is the person's press, through the
   existing `stop_local_engine` command with the holder's alias. The job's expected time
   (`job_schemas.music_expected_s`) is what the waiters behind it count.
3. `queued -> running`; the server is started when it is not running (`AceStepServer.start`,
   one try; a failure fails the job with the engine's reason and log tail). A child that ended
   under the job's use let the card go (L8): the start asks for it again and the job waits
   `running`, its `card_wait` shown the same way (the runner's second gate: it ends only on a
   real cancel, never on the job's state).
4. **`POST /lm`**, polled through `/job` until done. The answer (the JSON with
   `audio_codes`, the only thing that makes the song repeatable: PROVENANCE §1) is written
   as payload `lm.result.json`.
5. **`POST /synth`, once, with `synth_batch_size` = the job's variants.** This is what the
   trial client did (`run_trial.py`: one request, `synth_batch_size` 2, the variants read
   in wire order). Batch size changes the audio even of variant 0 (measured 2026-11-21), so
   it is part of each take's identity: every take records `synth_batch_size` and its
   `synth_batch_index`, and the engine's seed of variant i is `seed + i` (acestep.cpp
   `synth_worker`). The body is the LM answer with `output_format: wav24`,
   `synth_batch_size`, `seed`, `inference_steps: 8` and the model names set, written as
   payload `synth.request.json` before it is sent.
6. **Files.** The multipart answer is streamed to `<DPC home>/music/generated/<job_id>/
   synth.multipart.part`; each audio part becomes `<slug>_v<n>.wav.part`, is converted to
   `<slug>_v<n>.flac.part` by ffmpeg (FLAC, 24-bit, lossless), checked lossless (the FLAC
   STREAMINFO MD5 must equal the MD5 of the WAV's PCM data) and renamed to
   `<slug>_v<n>.flac`. The WAV is not kept: FLAC holds the same samples bit for bit (that
   check), decision 34 makes FLAC the library format, and a `.wav` beside the `.flac` in
   `generated/<job>/` would be a second file of the same take for a folder scan to find
   (`<DPC home>/music` may be watched) and for a Delete to leave
   behind. Its sha256 and PCM MD5 stay in the sidecar. `.part` is not an audio extension,
   so the library never sees a half-written file.
7. **Record.** Basic Vorbis tags (title, artist, genre, date, comment, `DPC_*` ids) are written by
   ffmpeg. Then the full provenance record `mp.provenance/1` (`provenance.py`, PROVENANCE §2:
   genotype with the `audio_codes` or the YuE2 score and semantic tokens, substrate with the
   weights and binaries by sha256 and the hidden genes batch size and index, phenotype with the
   lengths, loudness and PCM md5, the output chain and the lineage ids) is built from the
   payloads and the engine identity, checked by the privacy guard and the 64 KB limit, and
   written once into the staged FLAC as the Vorbis comment `DPC_PROVENANCE` by `audio_tags.py`,
   with `LYRICS` / `UNSYNCEDLYRICS` when there are lyrics. The audio is copied byte for byte; the
   STREAMINFO MD5 is checked against the engine's PCM again after the write (rule 1). The sidecar
   `<slug>_v<n>.json` (PROVENANCE §3) holds the same record plus the store's `take_id` and
   `library_track_id`. A record the guard refuses or that cannot be built is logged, the file gets
   no record, and the sidecar falls back to the older `dpc.take-sidecar/1` subset: a take is never
   lost to its metadata.
8. **Loudness.** The staged FLAC is measured with ffmpeg `ebur128` (integrated LUFS, LRA, true
   peak; `loudness.py`) before the record is built, for the record and for the review's
   level-matched A/B (decision 37). A failed
   measurement is logged and leaves the take's `loudness` null: it is advisory (decision
   29), never a reason to fail the job, and `measure_music_take_loudness` can retry it.
   Before the WAV is converted, a song take (not a region edit, not a separated stem) is measured
   and brought to one loudness, about -14 LUFS under a -1 dBTP true-peak ceiling, by one gain
   (`take_level.py`); the levelled audio is what the FLAC, the hashes and the library hold, and the
   take's `dpc_postprocess.level` records before, gain and after.
9. **Stage-1 QA** (`qa.py`, SPEC §8 "What gates a take"). The same staged FLAC goes through one
   ffmpeg pass (`astats` for the clipped samples, `silencedetect` for the silence; the loudness
   record above gives the integrated loudness and true peak, so ebur128 is not run twice) and the
   take gets a valid `mp.qa/1` as `qa` and the four gates and a verdict as `qa_report` (length
   against the request, clipping, true peak, silence). It runs off the event loop; a failed run is
   logged and gives a `qa_report` whose verdict is `not_measured` with the reason and `qa` null.
   It never fails the job and never rejects a take: it flags.
10. `register_generated(flac, job_id=...)`, then `add_take(... library_track_id=entry id,
   loudness=..., qa=..., qa_report=...)`.
11. `finish_job` (`review`), or `fail_job` with the reason.
12. **Auto-align** of vocal takes, when Whisper would ask for the card: right after `review`, still
   inside the job's `in_use`. The engine is stopped with the grant kept and Whisper is granted beside
   it (`card_lease.ask_beside`), so nobody waiting for the card gets it before the takes are aligned.
   With another job queued and nobody waiting for the card, the takes are left to that job and the
   engine stays up. What cannot be aligned there is parked until the card is free
   (`_finalize_deferred`); on the CPU or a cloud Whisper it runs after the card is let go.

**Cancel.** The person's Cancel moves the job to `cancelled` in the store; the runner reads
the state between steps and on every engine poll, asks the engine to cancel its job
(`POST /job?id=N&cancel=1`), and stops. Files already written stay (decision 35: files are
never deleted by these actions).

**Progress.** `set_progress` after each step (0.05 started, 0.1 engine up, 0.4 codes, 0.8
audio, then per take). `on_job_change(job)` is called after every change the runner makes;
the service turns it into a `music_job_updated` broadcast.

**ffmpeg** is found on PATH (`MediaTools.discover`) and run through the process registry
(`run_probe`, as the library's probes). Without it a job fails with that reason.

**yue2.cpp** (decision 40). No `/lm` pass: each variant is one `/synth` request at batch 1
(`lm_batch_size` and `synth_batch_size` 1; the CUDA flash-attention mask bug at batch > 1),
with seed and lm_seed `seed + i` (`variant_seed`). Every variant's body is written as
payload `synth.v<n>.request.json` before the card wait, so a resumed job keeps its seeds.
The answer is multipart: the engine's replay request (the score, the semantic codes and
the seeds it consumed; written as payload `synth.v<n>.result.json`, what makes the song
repeatable), the wav24 audio, and the latents. Each take records `synth_batch_size` 1,
index 0, its own seed and lm_seed and engine `yue2.cpp`; the sidecar adds the commit, the
backbone and its sha256, the adapters with the source and both split sha256s and the
strengths, `cot`, and the duration cap beside the received length. Cancel stops between
variants and cancels the engine's job in flight. A job's engine-job limit grows with the
cap (about 3.5x real time on the trial card).

**ACE Music** (`acemusic`, ADR-058 decision 4). Refused before the card when audio.cpp or its package is
missing (`AudioCppServer.ace_music_problem`, what the report says too). Like yue2.cpp, one request per variant
with seed `seed + i`, every body written as payload `run.v<n>.request.json` before the card wait. The job
holds audio.cpp's lease `music:audiocpp` with ACE Music's VRAM estimate; the server starts with the package
registered at the job's precision (family `ace_music`, task `gen`; a server without it restarts), loads it at the
first run and answers each `POST /v1/tasks/run` with a 48 kHz stereo WAV, which goes
the way of every take (FLAC, QA with the duration as an exact length, the record of
`provenance.build_ace_music_record` with the weights' licence and the credit it asks for). The precision is read
once per job; a package whose sha256 differs from its pin fails the job before the start. A cancel drops the
request in flight and stops the server (it has no cancel for a run), so the card is free at once.

**ACE-Step on audio.cpp.** A `generate_from_text` job on the engine `acestep` runs on audio.cpp, family `ace_step`, route
`text2music`, when the server and the ACE-Step 1.5 Turbo package are both here (`ac.ace_step_audiocpp_problem`, the one
rule the capability report and the form's "runs on" words ask too, decided once at the start of the run:
`acestep_runs_on_audiocpp`); else on acestep.cpp as before. The same path as ACE Music: one `POST /v1/tasks/run` per
variant with seed `seed + i` (acestep.cpp's batch gives variant i the same seed), the lease `music:audiocpp`, each body
written as `run.v<n>.request.json` before the card wait, the package's sha256 checked against its pin before the
start. The caption, lyrics (`[Instrumental]` for none, as acestep.cpp sends it), `vocal_language`, duration and the 8
turbo steps are acestep.cpp's own; the planner's and the sampler's settings are the engine's own on both. audio.cpp's
answer holds no audio codes, so the take has no genome id: the request, the seed and the package repeat it. Covers and
region edits run there the same way (`similar.py`, `_edit_on_the_card_audiocpp`).

**YuE2 on audio.cpp** (Mike's call, 2026-12-18). A `yue2` job whose backbone only audio.cpp runs
(`job_schemas.YUE2_AUDIOCPP_BACKBONES`, the RS-FTW 4.6B packages), or a `stock` job audio.cpp's 3B package can take
(`yue2_on_audiocpp`: from text or from lyrics, no adapter, the package here; else yue2.cpp runs it as before, Mike's
call, 2026-12-18, team chat 728), runs there the way ACE Music does: refused before
the card when audio.cpp or the package is missing (`AudioCppServer.yue2_problem`), one `POST /v1/tasks/run` per
variant (`build_yue2_audiocpp_body`: family `yue2`, task `gen`, yue2.cpp's 32 midpoint steps and cot, the cap as
`semantic_max_tokens`, `export_semantic` on), each body written as `run.v<n>.request.json` before the card wait.
What the run gives back besides the audio (the ABC score and the semantic codes) is written as `run.v<n>.result.json`
and goes into the record (`provenance.build_yue2_audiocpp_record`), so the song is repeatable as on yue2.cpp; the
duration is a cap (`job_schemas.duration_is_cap`). `generate_from_lyrics` takes the same path (`similar.py`), and so does
`generate_similar` (same style) when the audio tokenizer's package is here too: the section's codes come from the YuE2
session (`similar._same_style_on_audiocpp`) and each body carries them as `options.semantic_prefix`; a job with lyrics
keeps every WAV until Whisper has heard them (`similar.hear_takes`), as on yue2.cpp.

**Region edits** (`edit` jobs with a built action, `region_edit.py`; ADR-051 row B4). The same queue,
oldest first. Before the card: the base track is looked up in the library (gone, missing, or its audio
hash changed since the proposal: `unsupported` with the reason, SPEC §6 `hash_mismatch`), decoded by
ffmpeg to the **control** (48 kHz stereo 24-bit WAV, `generated/<job>/control.wav.part`), and the
payload `edit.request.json` (the action, the zones, the crossfade, the seed, the base's ids and the
control's sha256 and frames) is written; a resumed job must decode to the same control. The style
caption and lyrics a repaint sends are the params', else the base file's own provenance record's, else
(lyrics only) the track's stored lyrics; a repaint with no caption anywhere is refused, since acestep.cpp
requires one. `regenerate_region` and `fix_seam` then hold acestep.cpp's card like a from-text job, write
`synth.request.json` (the repaint request) and send it with the control as one multipart `/synth`
(`submit_form`); every audio part (wav32) is spliced into the control (`region_edit.splice`). A
`remove_region` needs no engine and no card. Each take is written as a 24-bit WAV and goes the same way
as a from-text take (FLAC, lossless check, loudness, stage-1 QA with the edit zone and the seam numbers,
the `mp.provenance/1` record of `build_edit_record` naming the parent, the library with lineage
`region_edit`, an `edit` take of the job). A take the splice cannot make the control's length is not
kept (`length_mismatch`, decision 23); the job fails only when no take is usable. A `cut_with_shift`
removal re-times the base's stored lyrics onto the take (decision 27).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import inspect
import json
import logging
import math
import mmap
import os
import re
import secrets
import shutil
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from ..resource_snapshot import async_log_operation_resources

from . import job_schemas as js
from . import provenance as prov
from . import region_edit as re_
from . import similar as song_jobs
from . import vocal_language
from . import take_level
from . import audiocpp as ac
from . import vocal_separator as vs
from .acestep import MODEL_FILES
from .audio_tags import AlreadyTagged, TagError, flac_add_comments, flac_read_comments
from .engine_base import MusicEngineError
from .engines import MusicEngines
from .identity import MediaTools, read_flac_streaminfo
from .jobs import MusicJobError, MusicJobStore
from .loudness import LoudnessError, LoudnessMeter, ffmpeg_loudness_meter
from .qa import (EDIT as QA_EDIT, LENGTH_CAP, LENGTH_EXACT, LENGTH_SAME, QaError, QaMeter, SourceMeter,
                 compare_with_source, ffmpeg_qa_meter, ffmpeg_source_meter, not_measured_record)
from .store import atomic_write_text, music_dir_of

logger = logging.getLogger(__name__)

LM_PAYLOAD = "lm.request.json"
LM_RESULT_PAYLOAD = "lm.result.json"
SYNTH_PAYLOAD = "synth.request.json"
REMOTE_CALL_PAYLOAD = "remote_call.request.json"   # a job on another node: the typed call it sends (ADR-054 S2)
EDIT_PAYLOAD = "edit.request.json"
SEPARATION_PAYLOAD = "separate.json"
SOURCE_PEAKS_PAYLOAD = "source.peaks.json"   # the source's one measurement, kept with the job (follow-up 22)
EDIT_SCHEMA = "dpc.region-edit/1"
SIDECAR_SCHEMA = "dpc.take-sidecar/1"
INSTRUMENTAL_LYRICS = "[Instrumental]"   # acestep.cpp's instrumental marker (request.cpp)
CODES_HZ = 5.0                            # audio_codes run at 5 Hz: received length = codes x 0.2 s
FFMPEG_TIMEOUT_S = 600.0
YUE2_BATCH_NOTE = ("batch 1 per variant: the CUDA flash-attention mask bug at batch > 1 is unfixed in ggml "
                   "ef4555b7 (ai-studio engine/yue2-cpp/BUILD.md)")
DEFAULT_CARD_POLL_S = 3.0
# A variant on another node refused as busy is tried again this many times, this far apart, before the
# job fails (ADR-054 Amendment 2 leaves the retry to the peer; Mike's call #84).
REMOTE_BUSY_RETRIES = 3
DEFAULT_REMOTE_BUSY_PAUSE_S = 30.0
DEFAULT_ENGINE_POLL_S = 0.5
DEFAULT_ENGINE_JOB_TIMEOUT_S = 1800.0
MAX_IDLE_ALIGN_JOBS = 64
_COPY_CHUNK = 4 * 1024 * 1024

Converter = Callable[[Path, Path, Mapping[str, str]], None]
ControlDecoder = Callable[[Path, Path], None]
LyricsGet = Callable[[str], Awaitable[Optional[Dict[str, Any]]]]
LyricsSave = Callable[[str, str], Awaitable[Any]]


class _Cancelled(Exception):
    """The person cancelled the job; the runner stops without touching its state."""


class _JobFailure(Exception):
    """A step failed; the message is the job's `failed` reason."""


class _FallBack(Exception):
    """The adapters the job's engine choice picked did not load: the job moves to the choice's
    fallback engine (`MusicJobStore.fall_back_job`). `why` has no paths; `detail` is the engine's
    own message, for the log and for the failure when there is no fallback after all."""

    def __init__(self, why: str, detail: str):
        super().__init__(why)
        self.why = why
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class _CardWait:
    """What a job shows while its engine's card lease waits (ADR-052 section 3.2): the lease's
    `on_wait` (synchronous, on the owner loop) notes the holders in the way, and one task at a time
    writes the latest to the job store (`set_waiting_for_card`, through a thread), so a burst of
    changes ends with the last one written. `settled()` waits for that task and clears what was
    shown, once the grant came."""

    def __init__(self, runner: "MusicJobRunner", job_id: str, lease: Any):
        self.runner, self.job_id, self.lease = runner, job_id, lease
        self.wanted: Optional[List[Dict[str, Any]]] = None
        self.shown: Optional[List[Dict[str, Any]]] = None
        self.task: Optional[asyncio.Future] = None

    def __call__(self, estimate: Dict[str, Any]) -> None:
        from ..managers.card_lease import holders_in_the_way
        holders = holders_in_the_way(self.lease)
        if not holders:
            return
        self.wanted = holders
        if self.task is None or self.task.done():
            self.task = asyncio.ensure_future(self._write())

    async def _write(self) -> None:
        while self.wanted is not None and self.wanted != self.shown:
            holders = self.wanted
            try:
                await self.runner._change(self.runner.store.set_waiting_for_card, self.job_id, holders)
            except MusicJobError as exc:
                # Cancelled meanwhile: the lease's check ends the wait at its next round.
                logger.info("music: job %s: its wait for the card was not shown (%s)", self.job_id, exc.message)
                return
            self.shown = holders
            logger.info("music: job %s waits for the card (%s)", self.job_id,
                        ", ".join(str(h.get("alias")) for h in holders))

    async def settled(self) -> None:
        self.wanted = None
        if self.task is not None:
            with contextlib.suppress(Exception):
                await self.task
        if self.shown is not None:
            self.shown = None
            try:
                await self.runner._change(self.runner.store.clear_waiting_for_card, self.job_id)
            except MusicJobError:
                pass  # the job moved on (cancelled): its wait went with it


_WINDOWS_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                               *(f"lpt{i}" for i in range(1, 10))})


def slug_of(text: str, limit: int = 40) -> str:
    """A file-name stem from the style: Unicode letters and digits joined by '-', lower case.
    Everything else (the characters Windows, macOS and Linux forbid in a name, control
    characters, spaces and punctuation, so also trailing dots and spaces) becomes a separator.
    A reserved Windows device name (CON, NUL, COM1 ...) gets a "take-" prefix; the length is
    capped at `limit` characters; nothing left gives "take"."""
    t = unicodedata.normalize("NFC", text or "").lower()
    t = "".join(ch if (ch.isalnum() or unicodedata.category(ch).startswith("M")) else "-" for ch in t)
    t = re.sub(r"-+", "-", t).strip("-")[:limit].strip("-")
    if not t:
        return "take"
    if t.split(".")[0] in _WINDOWS_RESERVED:
        t = f"take-{t}"
    return t


def job_request_title(job: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Return normalized `request.title` from `job`, or None when absent/blank."""
    if not isinstance(job, Mapping):
        return None
    req = job.get("request")
    if not isinstance(req, Mapping):
        return None
    raw = req.get("title")
    if not isinstance(raw, str):
        return None
    clean = " ".join(raw.split())
    return clean or None


def take_title_of(job: Optional[Mapping[str, Any]], variant: int, total_variants: int, fallback: str) -> str:
    """Title for a generated take and its library entry: prefer `request.title`, else `fallback`."""
    req_title = job_request_title(job)
    if not req_title:
        return fallback
    return req_title if total_variants <= 1 else f"{req_title} (v{variant})"


# -- the request bodies --------------------------------------------------------------


def vocal_language_for(params: Mapping[str, Any], lyrics: str,
                       source_language: Optional[str] = None,
                       recorded: Optional[str] = None) -> Optional[str]:
    """The `vocal_language` an acestep.cpp request sends with `lyrics` (the lyrics field as sent), or None to send
    none. `[Instrumental]` is `unknown` (what acestep.cpp makes of it itself, src/request.cpp:224-227). Else the
    person's choice (`params.vocal_language`, then `lyrics_prep.vocal_language`); else `recorded`, the language
    already sent with these very lyrics; else what the lyrics themselves
    show (`vocal_language.of_text`); else, only where there is no text to read (new lyrics the LM writes, a repaint
    with no known lyrics), `source_language`, the source track's."""
    if lyrics == INSTRUMENTAL_LYRICS:
        return js.VOCAL_LANGUAGE_UNKNOWN
    prep = params.get("lyrics_prep")
    for chosen in (params.get("vocal_language"), prep.get("vocal_language") if isinstance(prep, Mapping) else None):
        if isinstance(chosen, str) and chosen.strip():
            return chosen.strip()
    if recorded:
        return recorded
    return vocal_language.of_text(lyrics) if lyrics.strip() else source_language


def build_lm_body(params: Mapping[str, Any], seed: int) -> bytes:
    """The `/lm` body, in the shape of the trial's `request_lm.json`, plus the model
    names (the server's folder holds more than one DiT)."""
    lyrics = params.get("lyrics")
    req: Dict[str, Any] = {
        "caption": params["style"],
        "lyrics": lyrics if lyrics is not None else INSTRUMENTAL_LYRICS,
        "duration": params["duration_s"],
    }
    language = vocal_language_for(params, req["lyrics"])
    if language:
        req["vocal_language"] = language
    req.update({
        "seed": seed,
        "inference_steps": js.FROM_TEXT_INFERENCE_STEPS,
        "output_format": js.ENGINE_OUTPUT_FORMAT,
        "synth_batch_size": params["variants"],
        "lm_model": MODEL_FILES["lm"],
        "synth_model": MODEL_FILES["dit"],
        "vae": MODEL_FILES["vae"],
    })
    return json.dumps(req, ensure_ascii=False).encode("utf-8")


def ace_music_request_name(variant: int) -> str:
    return f"run.v{variant}.request.json"


def build_ace_music_body(params: Mapping[str, Any], seed: int) -> bytes:
    """One variant's audio.cpp `/v1/tasks/run` body for ACE Music, `{model, request}` (app/server/api.md
    `NestedRunRequest`; the request's fields are `TaskRequest`'s): the style as `text`, the lyrics as written
    (none for an instrumental: the model then sings none), `duration_sec`, `seed`, the steps and, in `options`,
    the sampler; `language` is the vocal language when one is known (`vocal_language_for`), else left to the
    model's plan and its classifier."""
    lyrics = params.get("lyrics")
    req: Dict[str, Any] = {"text": params["style"]}
    if lyrics is not None:
        req["lyrics"] = lyrics
        language = vocal_language_for(params, lyrics)
        if language and language != js.VOCAL_LANGUAGE_UNKNOWN:
            req["language"] = language
    req.update({"duration_sec": float(params["duration_s"]), "seed": seed,
                "num_inference_steps": ac.ACE_MUSIC_INFERENCE_STEPS,
                "options": {"sampler_mode": ac.ACE_MUSIC_SAMPLER}})
    return json.dumps({"model": ac.ACE_MUSIC_MODEL_ID, "request": req}, ensure_ascii=False).encode("utf-8")


def _ace_step_language(params: Mapping[str, Any], lyrics: str, source_language: Optional[str] = None,
                       recorded: Optional[str] = None) -> Optional[str]:
    """The `language` an ACE-Step run on audio.cpp is told, by acestep.cpp's own rule (`vocal_language_for`): `unknown`
    for `[Instrumental]`, else the person's choice, what the lyrics show, or the source's."""
    return vocal_language_for(params, lyrics, source_language, recorded)


def build_ace_step_body(params: Mapping[str, Any], seed: int) -> bytes:
    """One variant's audio.cpp `/v1/tasks/run` body for ACE-Step 1.5, route `text2music` (`{model, request}`; app/server/
    api.md `TaskRequest`, audio.cpp src/models/ace_step/request_parser.cpp:120-298): the style as `text` (acestep.cpp's
    caption), the lyrics as written and `[Instrumental]` for none (the marker acestep.cpp sends), `language` by the same
    rule (`unknown` for an instrumental), `duration_sec`, `seed` and the 8 turbo steps; `task_route` is named even though
    text2music is the default, so the stored body says which route it is. Nothing else is sent: the planner's sampling and
    the sampler are the engine's own, as they are acestep.cpp's."""
    lyrics = params.get("lyrics")
    sent = lyrics if lyrics is not None else INSTRUMENTAL_LYRICS
    req: Dict[str, Any] = {"text": params["style"], "lyrics": sent, "task_route": ac.ACE_STEP_ROUTE_TEXT2MUSIC}
    language = _ace_step_language(params, sent)
    if language:
        req["language"] = language
    req.update({"duration_sec": float(params["duration_s"]), "seed": seed,
                "num_inference_steps": js.FROM_TEXT_INFERENCE_STEPS})
    return json.dumps({"model": ac.ACE_STEP_MODEL_ID, "request": req}, ensure_ascii=False).encode("utf-8")


def build_ace_step_repaint_body(*, caption: str, lyrics: str, window: Any, seed: int,
                                vocal_language: Optional[str] = None) -> bytes:
    """One take's audio.cpp `/v1/tasks/run` body for a region edit, route `repaint` (`{model, request}`; the source goes
    beside it as `request.audio` when the run is made, `AudioCppServer.run_task(source=...)`): the style as `text`, the
    lyrics, the engine window as `repaint_start` and `repaint_end` (the server forwards them as `repainting_start` and
    `repainting_end`, app/cli/request.cpp:497-502; the same 25 Hz grid and nudge `region_edit.engine_window` gives
    acestep.cpp, whose latent span audio.cpp floors the same way, src/models/ace_step/pre_dit.cpp:330-333), the take's
    seed and the 8 turbo steps. The repaint's blend (`repaint_mode`, `repaint_strength`) is the engine's own, as it is
    acestep.cpp's."""
    req: Dict[str, Any] = {"text": caption, "lyrics": lyrics, "task_route": ac.ACE_STEP_ROUTE_REPAINT,
                           "repaint_start": window.sent_start_s, "repaint_end": window.sent_end_s}
    if vocal_language:
        req["language"] = vocal_language
    req.update({"seed": int(seed), "num_inference_steps": js.FROM_TEXT_INFERENCE_STEPS})
    return json.dumps({"model": ac.ACE_STEP_MODEL_ID, "request": req}, ensure_ascii=False).encode("utf-8")


def ace_step_on_audiocpp(job_type: str, params: Mapping[str, Any], engine: Any) -> bool:
    """Whether an ACE-Step job runs on audio.cpp (`engine`, the audio.cpp server or None): the job names the engine
    `acestep` and `ac.ace_step_audiocpp_problem` finds no reason it cannot. Blocking (a few `stat`s)."""
    return js.engine_of(params) == js.ENGINE_ACESTEP and ac.ace_step_audiocpp_problem(job_type, engine) is None


def yue2_on_audiocpp(job_type: str, params: Mapping[str, Any], engine: Any) -> bool:
    """Whether a YuE2 job runs on audio.cpp (`engine`, the audio.cpp server or None): always for a backbone only
    audio.cpp runs and for a cover with `vocal_notes` ROSVOT (yue2.cpp has no ROSVOT; a missing package is
    refused); for `stock` when the job is from text, from lyrics, a cover (which also needs SheetSage2's package:
    `sheetsage2_problem`) or same style (which also needs the audio tokenizer's package: `audio_tokenizer_problem`),
    any adapters fit in audio.cpp's session limit (at most 1 AR + 1 NAR), and audio.cpp can run the 3B package now
    (`yue2_problem`). Blocking (a few `stat`s)."""
    if js.engine_of(params) != js.ENGINE_YUE2:
        return False
    backbone = params.get("backbone", js.YUE2_BACKBONE_DEFAULT)
    if backbone in js.YUE2_AUDIOCPP_BACKBONES:
        return True
    if job_type == js.COVER and params.get(js.VOCAL_NOTES_PARAM) == js.VOCAL_NOTES_ROSVOT:
        return True       # ROSVOT runs on audio.cpp alone: a missing package is refused there, never sung without it
    if backbone != ac.YUE2_STOCK:
        return False
    adapters = params.get("adapters") or []
    if adapters:
        fit = getattr(engine, "yue2_adapters_fit", None)
        if callable(fit):
            ok, _why = fit(adapters)
            if not ok:
                return False
        elif len(adapters) > 1:
            return False
    ask = getattr(engine, "yue2_problem", None)
    if job_type == js.COVER:
        # A cover also needs the score from SheetSage2 on audio.cpp (`similar._cover_on_audiocpp`).
        sheet = getattr(engine, "sheetsage2_problem", None)
        return callable(ask) and callable(sheet) and ask(ac.YUE2_STOCK) is None and sheet() is None
    if job_type == js.GENERATE_SIMILAR:
        # Same style also needs the audio tokenizer, which turns its section into the codes the song opens on.
        tokenizer = getattr(engine, "audio_tokenizer_problem", None)
        return callable(ask) and callable(tokenizer) and ask(ac.YUE2_STOCK) is None and tokenizer() is None
    if job_type not in (js.GENERATE_FROM_TEXT, js.GENERATE_FROM_LYRICS):
        return False
    return callable(ask) and ask(ac.YUE2_STOCK) is None


def build_yue2_audiocpp_body(params: Mapping[str, Any], seed: int, *, abc: Optional[str] = None,
                             min_tokens: Optional[int] = None, max_tokens: Optional[int] = None,
                             prefix: Optional[List[int]] = None, guidance_scale: Optional[float] = None,
                             instrumental_lyrics: Optional[str] = None) -> bytes:
    """One variant's audio.cpp `/v1/tasks/run` body for YuE2 (docs/models/yue2.md), `{model, request}`: the lyrics as
    written (the instrumental adapter's bare tag when `instrumental_lyrics` is set, else empty), the seed, yue2.cpp's
    midpoint steps (`num_inference_steps` is the same ODE step count yue2.cpp calls `steps`) and, in `options`, the
    style, the cot, the duration cap as `semantic_max_tokens` (25 codes a second) and `export_semantic`, so the codes
    come back. A cover (`similar._cover_on_audiocpp`) adds its score as `options.abc` and its length as
    `semantic_min_tokens` and `semantic_max_tokens`, as the source's seconds give them. A same-style song
    (`similar._same_style_on_audiocpp`) opens on `prefix`, the codes of its section (`options.semantic_prefix`, forced
    frames that count in both token bounds), with the cot off and `guidance_scale` (yue2.cpp's `cfg_scale`)."""
    backbone = params["backbone"]
    cap_tokens = int(round(float(params["duration_s"]) * ac.YUE2_FRAMES_PER_S))
    lyrics = params.get("lyrics")
    req: Dict[str, Any] = {
        "lyrics": lyrics if lyrics is not None else (instrumental_lyrics or ""),
        "seed": seed,
        "num_inference_steps": js.YUE2_STEPS,
        "options": {"style": params["style"], "cot": params.get("cot") or js.YUE2_COT_DEFAULT,
                    "semantic_max_tokens": cap_tokens, "export_semantic": True},
    }
    if abc is not None:
        req["options"]["abc"] = abc
    if min_tokens is not None:
        req["options"]["semantic_min_tokens"] = int(min_tokens)
    if max_tokens is not None:
        req["options"]["semantic_max_tokens"] = int(max_tokens)
    if prefix is not None:
        req["options"]["semantic_prefix"] = [int(c) for c in prefix]
    if guidance_scale is not None:
        req["guidance_scale"] = float(guidance_scale)
    return json.dumps({"model": ac.yue2_model_id(backbone), "request": req}, ensure_ascii=False).encode("utf-8")


def yue2_audiocpp_result_name(variant: int) -> str:
    return f"run.v{variant}.result.json"


def _artifact_text(payload: Any) -> Optional[str]:
    """An artifact's payload as text: audio.cpp sends the bytes as Base64 (app/server/api.md, `artifacts`; a
    `data:...;base64,` URI is accepted too); None when it is not Base64 of UTF-8 text."""
    if not isinstance(payload, str):
        return None
    raw = payload
    if payload.startswith("data:"):
        header, _, raw = payload.partition(",")
        if not raw or ";base64" not in header.lower():
            return None   # a data URI that is not Base64 (percent-encoded text) is not decoded as if it were
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return None


def yue2_audiocpp_replay(result: Mapping[str, Any]) -> Dict[str, Any]:
    """What a YuE2 run on audio.cpp gave back besides the audio, as a replay: the generated ABC score (`score`
    artifact) and the semantic codes as yue2.cpp writes them (comma-separated), with their frame count and whether
    the cap stopped them (`semantic` artifact), and the server's timing. A payload that is not Base64 text is left
    out, and the record then says the codes are missing."""
    out: Dict[str, Any] = {"abc": "", "semantic_tokens": "", "semantic_frames": 0, "semantic_truncated": None}
    for art in result.get("artifacts") or []:
        if not isinstance(art, Mapping):
            continue
        meta = art.get("meta") if isinstance(art.get("meta"), Mapping) else {}
        payload = _artifact_text(art.get("payload"))
        if art.get("id") == "score" and payload is not None:
            out["abc"] = payload
        elif art.get("id") == "semantic" and payload is not None:
            try:
                codes = json.loads(payload)
            except ValueError:
                codes = None
            if isinstance(codes, list) and all(isinstance(c, int) and not isinstance(c, bool) for c in codes):
                out["semantic_tokens"] = ",".join(str(c) for c in codes)
                out["semantic_frames"] = len(codes)
            truncated = meta.get("truncated")
            out["semantic_truncated"] = truncated in (True, "true") if truncated is not None else None
    if isinstance(result.get("timing"), Mapping):
        out["timing"] = dict(result["timing"])
    return out


def yue2_request_name(variant: int) -> str:
    return f"synth.v{variant}.request.json"


def yue2_result_name(variant: int) -> str:
    return f"synth.v{variant}.result.json"


def variant_seed(seed: int, index: int) -> int:
    """The seed of variant `index` (0-based): `(seed + index) % (SEED_MAX + 1)`, kept in the
    seed range."""
    return (seed + index) % (js.SEED_MAX + 1)


def build_yue2_body(params: Mapping[str, Any], seed: int, adapters: Optional[List[Dict[str, Any]]] = None,
                    instrumental_lyrics: Optional[str] = None) -> bytes:
    """One variant's yue2.cpp `/synth` body, in the shape of the trial's requests
    (`engine/yue2-cpp/scripts/mkreq.py`): batch 1, the token and noise seeds both `seed`,
    wav24. `adapters` is the request form, one entry per split half
    (`Yue2Server.request_adapters`). An instrumental sends `instrumental_lyrics` (the
    instrumental adapter's tag, `Yue2Server.instrumental_lyrics_for`), else empty lyrics: the
    model then composes on its own (ARCHITECTURE.md, `lyrics`)."""
    lyrics = params.get("lyrics")
    req: Dict[str, Any] = {
        "style": params["style"],
        "lyrics": lyrics if lyrics is not None else (instrumental_lyrics or ""),
        "cot": params.get("cot") or js.YUE2_COT_DEFAULT,
        "duration": float(params["duration_s"]),
        "lm_seed": seed,
        "seed": seed,
        "steps": js.YUE2_STEPS,
        "lm_batch_size": 1,
        "synth_batch_size": 1,
        "output_format": js.ENGINE_OUTPUT_FORMAT,
        "peak_clip": js.YUE2_PEAK_CLIP,
    }
    if adapters:
        req["adapters"] = [{"name": a["name"], "scale": a["scale"]} for a in adapters]
    return json.dumps(req, ensure_ascii=False).encode("utf-8")


def build_synth_body(lm_answer: Dict[str, Any], *, seed: int, batch_size: int) -> bytes:
    """The `/synth` body: the LM's answer with the trial's overrides (`run_trial.py`). The answer carries the
    `vocal_language` the `/lm` body named; an instrumental's is set to `unknown` here too, whatever the LM wrote
    over it (it fills an `unknown` with its own guess, 973517b src/metadata-fsm.h:656, which `/synth` discards)."""
    r0 = dict(lm_answer)
    if r0.get("lyrics") == INSTRUMENTAL_LYRICS:
        r0["vocal_language"] = js.VOCAL_LANGUAGE_UNKNOWN
    r0["output_format"] = js.ENGINE_OUTPUT_FORMAT
    r0["synth_batch_size"] = batch_size
    r0["seed"] = seed
    r0["inference_steps"] = js.FROM_TEXT_INFERENCE_STEPS
    r0["synth_model"] = MODEL_FILES["dit"]
    r0["vae"] = MODEL_FILES["vae"]
    return json.dumps(r0, ensure_ascii=False).encode("utf-8")


# -- WAV, multipart, FLAC --------------------------------------------------------------


@dataclass
class WavInfo:
    format_tag: int
    channels: int
    sample_rate: int
    bits: int
    data_offset: int
    data_size: int

    @property
    def duration_s(self) -> Optional[float]:
        frame = self.channels * ((self.bits + 7) // 8)
        if not frame or not self.sample_rate:
            return None
        return self.data_size / frame / self.sample_rate


def read_wav_info(path: Path) -> WavInfo:
    """The `fmt ` and `data` chunks of a RIFF/WAVE file (PCM or WAVE_FORMAT_EXTENSIBLE)."""
    with open(path, "rb") as f:
        head = f.read(12)
        if len(head) != 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise ValueError("not a RIFF/WAVE file")
        fmt = None
        while True:
            ch = f.read(8)
            if len(ch) < 8:
                break
            cid, size = ch[:4], int.from_bytes(ch[4:8], "little")
            if cid == b"fmt ":
                body = f.read(size)
                tag = int.from_bytes(body[0:2], "little")
                if tag == 0xFFFE and len(body) >= 26:
                    tag = int.from_bytes(body[24:26], "little")  # the sub-format GUID's first bytes
                fmt = (tag, int.from_bytes(body[2:4], "little"), int.from_bytes(body[4:8], "little"),
                       int.from_bytes(body[14:16], "little"))
                if size % 2:
                    f.seek(1, os.SEEK_CUR)
            elif cid == b"data":
                if fmt is None:
                    raise ValueError("data chunk before fmt chunk")
                offset = f.tell()
                end = f.seek(0, os.SEEK_END)
                data_size = min(size, end - offset)
                return WavInfo(fmt[0], fmt[1], fmt[2], fmt[3], offset, data_size)
            else:
                f.seek(size + (size % 2), os.SEEK_CUR)
    raise ValueError("no data chunk")


def pcm_md5_and_sha256(path: Path, info: WavInfo) -> Tuple[str, str]:
    """(MD5 of the PCM data, sha256 of the whole file): the first is what a FLAC encoder
    stores in STREAMINFO for the same samples."""
    md5, sha = hashlib.md5(), hashlib.sha256()
    with open(path, "rb") as f:
        pos = 0
        while True:
            chunk = f.read(_COPY_CHUNK)
            if not chunk:
                break
            sha.update(chunk)
            lo, hi = max(pos, info.data_offset), min(pos + len(chunk), info.data_offset + info.data_size)
            if lo < hi:
                md5.update(chunk[lo - pos:hi - pos])
            pos += len(chunk)
    return md5.hexdigest(), "sha256:" + sha.hexdigest()


def multipart_boundary(content_type: str) -> str:
    m = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not m:
        raise _JobFailure(f"the synth answer is not multipart (Content-Type {content_type!r})")
    return m.group(1)


def split_multipart_file(path: Path, boundary: str) -> List[Tuple[str, int, int]]:
    """`(headers, start, end)` of each part of a multipart body on disk, read through mmap
    so a body of hundreds of MB is never held in memory."""
    delim = b"--" + boundary.encode("latin-1")
    parts: List[Tuple[str, int, int]] = []
    if path.stat().st_size == 0:
        return parts
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        pos = m.find(delim)
        while pos != -1:
            after = pos + len(delim)
            if m[after:after + 2] == b"--":
                break
            hstart = after + 2 if m[after:after + 2] == b"\r\n" else after
            hend = m.find(b"\r\n\r\n", hstart)
            if hend == -1:
                raise _JobFailure("the synth answer has a part without a header end")
            start = hend + 4
            nxt = m.find(b"\r\n" + delim, start)
            if nxt == -1:
                raise _JobFailure("the synth answer ends inside a part")
            parts.append((m[hstart:hend].decode("latin-1"), start, nxt))
            pos = nxt + 2
    return parts


def copy_range(src: Path, start: int, end: int, dest: Path) -> None:
    with open(src, "rb") as fi, open(dest, "wb") as fo:
        fi.seek(start)
        left = end - start
        while left > 0:
            chunk = fi.read(min(_COPY_CHUNK, left))
            if not chunk:
                raise _JobFailure("the synth answer is shorter than its parts say")
            fo.write(chunk)
            left -= len(chunk)
        fo.flush()
        os.fsync(fo.fileno())


def ffmpeg_converter(tools: Optional[MediaTools] = None) -> Converter:
    """A converter running ffmpeg through the process registry: WAV in, 24-bit FLAC out
    (ffmpeg keeps the input's 24 bits), with the given Vorbis tags."""
    def convert(wav: Path, flac: Path, tags: Mapping[str, str]) -> None:
        found = tools or MediaTools.discover()
        if not found.ffmpeg:
            raise _JobFailure("ffmpeg is not on PATH; DPC converts the engine's wav24 to FLAC with it "
                              "(install ffmpeg and run the job again)")
        cmd = prov.flac_command(found.ffmpeg, str(wav), str(flac), tags)
        result = found.runner(cmd, timeout=FFMPEG_TIMEOUT_S)
        if result.returncode != 0:
            err = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-400:]
            raise _JobFailure(f"ffmpeg could not convert {wav.name} to FLAC (rc {result.returncode}): {err}")
    return convert


def ffmpeg_control_decoder(tools: Optional[MediaTools] = None) -> ControlDecoder:
    """A decoder running ffmpeg through the process registry: any audio in, the control out (48 kHz,
    stereo, 24-bit PCM WAV, the rate acestep.cpp works at)."""
    def decode(source: Path, dest: Path) -> None:
        found = tools or MediaTools.discover()
        if not found.ffmpeg:
            raise _JobFailure("ffmpeg is not on PATH; an edit decodes the track with it (install ffmpeg)")
        cmd = [found.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
               "-map", "0:a:0", "-ac", str(re_.CHANNELS), "-ar", str(re_.RATE), "-c:a", "pcm_s24le", "-f", "wav",
               str(dest)]
        result = found.runner(cmd, timeout=FFMPEG_TIMEOUT_S)
        if result.returncode != 0:
            err = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-400:]
            raise _JobFailure(f"ffmpeg could not decode the track (rc {result.returncode}): {err}")
    return decode


def _base_record(path: Path) -> Dict[str, Any]:
    """The base file's own `mp.provenance/1` (a DPC take's FLAC), or {}: read as untrusted text."""
    if Path(path).suffix.lower() != ".flac":
        return {}
    try:
        raw = flac_read_comments(Path(path), max_block_bytes=2 * 1024 * 1024).get(prov.TAG)
    except Exception:
        return {}
    rec, _problem = prov.parse_embedded(raw) if raw else (None, None)
    return rec or {}


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_COPY_CHUNK), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _lines_text(lyrics: Optional[Mapping[str, Any]]) -> str:
    lines = (lyrics or {}).get("lines") if isinstance(lyrics, Mapping) else None
    return "\n".join(str(l.get("text") or "") for l in lines or [] if isinstance(l, Mapping)).strip()


# -- the runner ----------------------------------------------------------------------


class MusicJobRunner:
    """One worker task running queued `generate_from_text` jobs in FIFO order, each on the
    engine its params name."""

    def __init__(
        self,
        store: MusicJobStore,
        engines: Any,
        library: Callable[[], Awaitable[Any]],
        *,
        dpc_home: Path,
        converter: Optional[Converter] = None,
        on_job_change: Optional[Callable[[dict], Any]] = None,
        card_poll_s: float = DEFAULT_CARD_POLL_S,
        engine_poll_s: float = DEFAULT_ENGINE_POLL_S,
        engine_job_timeout_s: float = DEFAULT_ENGINE_JOB_TIMEOUT_S,
        draw_seed: Optional[Callable[[], int]] = None,
        loudness_meter: Optional[LoudnessMeter] = None,
        qa_meter: Optional[QaMeter] = None,
        source_meter: Optional[SourceMeter] = None,
        device_probe: Optional[Callable[[], Dict[str, Any]]] = None,
        control_decoder: Optional[ControlDecoder] = None,
        lyrics_get: Optional[LyricsGet] = None,
        lyrics_save: Optional[LyricsSave] = None,
        describer: Optional[Callable[[Path, Optional[str], float, Path], Awaitable[Dict[str, Any]]]] = None,
        auto_align: Optional[Callable[..., Awaitable[Any]]] = None,
        auto_align_needs_card: Optional[Callable[[], Any]] = None,
        transcribe: Optional[Callable[[Path, Optional[str]], Awaitable[Dict[str, Any]]]] = None,
        transcribe_needs_card: Optional[Callable[[], Any]] = None,
        remote_engine: Optional[Callable[[str], Any]] = None,
        remote_busy_pause_s: float = DEFAULT_REMOTE_BUSY_PAUSE_S,
        vocal_separator: Optional[Any] = None,
    ):
        self.store = store
        self.remote_busy_pause_s = remote_busy_pause_s
        # Another node's engine by node id (`remote_engine.RemoteMusicEngine`), for a job with a
        # `compute` (ADR-054 S2); None: such a job is refused.
        self._remote_engine = remote_engine
        # A `MusicEngines`, a mapping of engine word to supervisor, or one supervisor.
        self.engines = MusicEngines.of(engines)
        self._vocal_separator = vocal_separator
        self._library = library
        self.generated_root = music_dir_of(dpc_home) / "generated"
        self._convert = converter or ffmpeg_converter()
        self._measure = loudness_meter or ffmpeg_loudness_meter()
        self._qa_measure = qa_meter or ffmpeg_qa_meter()
        # The peaks of an edit's control or a cover's source, measured once per job (`qa.compare_with_source`).
        # A stand-in take meter with no stand-in source meter makes no comparison: both are measured one way.
        self._source_measure: Optional[SourceMeter] = (
            source_meter if source_meter is not None else (ffmpeg_source_meter() if qa_meter is None else None))
        self._device_probe = device_probe or prov.device_identity
        self._decode_control = control_decoder or ffmpeg_control_decoder()
        self._lyrics_get = lyrics_get
        self._lyrics_save = lyrics_save
        self._auto_align = auto_align
        self._auto_align_needs_card = auto_align_needs_card
        # DPC's local Whisper on one file, `(path, language or None)` to its result with word times
        # (`MusicCommandsMixin._music_transcribe_for_same_style`): what a same-style job hears of its section and its
        # takes (`similar.py`, `_transcribe_in_the_jobs_use`); None: nothing is heard, and the record says so.
        self._transcribe = transcribe
        self._transcribe_needs_card = transcribe_needs_card
        # A same-style song's describer (`similar._describe_for_job`, `describe.py`): `(source, content hash, seconds,
        # work dir)` to a description record; None runs none (the record says so).
        self._describer = describer
        self._ffmpeg_version: Optional[str] = None
        self._ffmpeg_version_known = False
        self.on_job_change = on_job_change
        # How often a job waiting for the card reads whether it was cancelled (a `wake()` reads at once).
        self.card_poll_s = card_poll_s
        self.engine_poll_s = engine_poll_s
        self.engine_job_timeout_s = engine_job_timeout_s
        self._draw_seed = draw_seed or (lambda: secrets.randbelow(js.SEED_MAX + 1 - js.VARIANTS_MAX))
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._skipped: Dict[str, str] = {}
        self._wakes = 0
        self.current_job_id: Optional[str] = None
        self.current_engine: Optional[str] = None
        # job id -> `similar.SongDress` while a song job's takes are made (`_store_take` wears it)
        self._song_dress: Dict[str, Any] = {}
        # A song job's YuE2 package on audio.cpp, as the job captured it before the card (`similar.run_song_job`).
        self._song_precision: Dict[str, Any] = {}
        # job id -> whether its YuE2 run is on audio.cpp, decided once per run (`yue2_runs_on_audiocpp`).
        self._yue2_on_audiocpp: Dict[str, bool] = {}
        # job id -> whether its ACE-Step run is on audio.cpp, decided once per run (`acestep_runs_on_audiocpp`).
        self._acestep_on_audiocpp: Dict[str, bool] = {}
        self._pending_align: Dict[str, List[Dict[str, Any]]] = {}
        self._idle_align: List[Tuple[str, List[Dict[str, Any]]]] = []
        self._card_listener: Optional[Callable[[], None]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._bg_align_tasks: set[asyncio.Task] = set()
        self._bg_align_lock: Optional[asyncio.Lock] = None
        self._stopping = False
        # The engine whose card Whisper uses now, stopped under the job's grant; None otherwise.
        self.aligning_engine: Optional[str] = None

    @property
    def engine(self) -> Any:
        """The default engine's supervisor (the only one when the runner was given one)."""
        return self.engines.get()

    # -- the worker ---------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._bg_align_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._ensure_card_listener()
        self._task = asyncio.ensure_future(self._work())

    def wake(self) -> None:
        """A job was proposed or cancelled, or the card may be free: look again now."""
        self._skipped.clear()  # an engine may be installed or started since a job was skipped
        self._wakes += 1  # a job waiting for the card reads its state now (a cancel)
        if self._wake is not None:
            self._wake.set()

    async def stop(self) -> None:
        self._stopping = True
        self._remove_card_listener()
        self._pending_align.clear()
        self._idle_align.clear()
        self._bg_align_lock = None
        self._loop = None
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        bg = list(self._bg_align_tasks)
        self._bg_align_tasks.clear()
        for t in bg:
            if not t.done():
                t.cancel()
        if bg:
            timeout = max(0.0, float(getattr(self, "bg_align_stop_timeout_s", 2.0)))
            done, pending = await asyncio.wait(bg, timeout=timeout)
            for t in done:
                if not t.cancelled():
                    try:
                        t.exception()
                    except Exception:
                        pass
            if pending:
                logger.warning(
                    "music: %d background auto-align task(s) did not stop within %.2f s; continuing shutdown",
                    len(pending),
                    timeout,
                )

                def _consume_bg_align(done_task: asyncio.Task) -> None:
                    if not done_task.cancelled():
                        try:
                            done_task.exception()
                        except Exception:
                            pass

                for t in pending:
                    t.add_done_callback(_consume_bg_align)

    async def wait_auto_align(self, timeout_s: float = 5.0) -> None:
        """Await any pending, idle-deferred, or in-flight detached background auto-align tasks (primarily for tests)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout_s))
        while True:
            pending = [t for t in self._bg_align_tasks if not t.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                continue
            if (self._pending_align or self._idle_align) and not self._stopping and loop.time() < deadline:
                await asyncio.sleep(0.01)
                continue
            return

    def has_pending_jobs(self, *, exclude_job_id: Optional[str] = None) -> bool:
        """True when another runnable music job is queued or currently running on the runner."""
        if self.current_job_id is not None and self.current_job_id != exclude_job_id:
            return True
        for job in self.store.list_jobs(states=[js.QUEUED, js.RUNNING]):
            jid = job.get("id")
            if jid != exclude_job_id and self.runs(job) and jid not in self._skipped:
                return True
        return False

    def has_pending_card_jobs(self) -> bool:
        """True when a job of this node's own GPU engines is queued or running."""
        def local_card(job: Optional[Mapping[str, Any]]) -> bool:
            if job is None or job.get("compute"):
                return False
            if job.get("type") == js.SEPARATE_VOCALS:
                if self._audiocpp_for_separation()[0] is not None:
                    return True
                return self._vocal_separator is not None and bool(self._vocal_separator.uses_gpu())
            return True
        if self.current_job_id is not None:
            try:
                if local_card(self.store.get_job(self.current_job_id)):
                    return True
            except MusicJobError:
                pass
        return any(local_card(job) and self.runs(job) and job.get("id") not in self._skipped
                   for job in self.store.list_jobs(states=[js.QUEUED, js.RUNNING]))

    @staticmethod
    def runs(job: Mapping[str, Any]) -> bool:
        """Whether this runner runs a job of this kind: `generate_from_text`, the song types
        (`job_schemas.SONG_TYPES`, `similar.py`), `separate_vocals`, and an `edit` with a built action
        (`region_edit.BUILT_ACTIONS`)."""
        return job.get("type") in (js.GENERATE_FROM_TEXT, js.SEPARATE_VOCALS) + js.SONG_TYPES or (
            job.get("type") == "edit" and job.get("action") in re_.BUILT_ACTIONS)

    def _next_queued(self) -> Optional[str]:
        for job in self.store.list_jobs(states=[js.QUEUED]):
            if self.runs(job) and job["id"] not in self._skipped:
                return job["id"]
        return None

    async def _work(self) -> None:
        assert self._wake is not None
        # A crash mid-job leaves a song job's decoded source behind; nothing runs yet, so every one is stale.
        from .similar import sweep_temp_parts
        try:
            gone = await asyncio.to_thread(sweep_temp_parts, self.generated_root)
            if gone:
                logger.info("music: removed %d stale song-job temp file(s) left by an earlier run", len(gone))
        except Exception:
            logger.warning("music: sweeping stale song-job temp files failed", exc_info=True)
        while True:
            job_id = await asyncio.to_thread(self._next_queued)
            if job_id is None:
                self._wake.clear()
                if await asyncio.to_thread(self._next_queued) is None:
                    await self._wake.wait()
                continue
            self.current_job_id = job_id
            try:
                await self.run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("music: the runner failed on job %s", job_id)
                await self._fail(job_id, f"internal error in the runner: {type(exc).__name__}: {exc}")
            finally:
                self._clear_deferred_align(job_id)
                self.current_job_id = None
                self.current_engine = None
            job = await self._get(job_id)
            if job is not None and job["state"] == js.QUEUED:
                # Still queued after a run: something refused before the start. Skip it in
                # this process, or the loop would spin on it; a restart tries it again.
                self._skipped[job_id] = job.get("state_reason") or "the runner could not start it"
                logger.error("music: job %s stays queued and is skipped until a restart", job_id)

    # -- store calls ----------------------------------------------------------------

    async def _call(self, fn, *args, **kwargs):
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    async def _get(self, job_id: str) -> Optional[dict]:
        try:
            return await self._call(self.store.get_job, job_id)
        except MusicJobError:
            return None

    def _emit(self, job: Optional[dict]) -> None:
        if job is None or self.on_job_change is None:
            return
        try:
            result = self.on_job_change(job)
            if asyncio.iscoroutine(result):
                asyncio.ensure_future(result)
        except Exception:
            logger.exception("music: the job listener failed")

    async def _change(self, fn, *args, **kwargs) -> dict:
        job = await self._call(fn, *args, **kwargs)
        self._emit(job)
        return job

    async def _cancelled(self, job_id: str) -> bool:
        job = await self._get(job_id)
        return job is None or job["state"] == js.CANCELLED

    async def _check(self, job_id: str) -> None:
        if await self._cancelled(job_id):
            raise _Cancelled()

    async def _progress(self, job_id: str, value: float) -> None:
        try:
            await self._change(self.store.set_progress, job_id, value)
        except MusicJobError:
            await self._check(job_id)
            raise

    async def _running_reason(self, job_id: str, reason: Optional[str]) -> None:
        """The job card's line beside the progress; a job that left `running` meanwhile is not told."""
        try:
            await self._change(self.store.set_running_reason, job_id, reason)
        except MusicJobError:
            await self._check(job_id)

    async def _refuse(self, job_id: str, reason: str) -> None:
        """`queued -> unsupported` with the reason, so the card shows why and the job does
        not sit in `queued` for ever."""
        try:
            await self._change(self.store.refuse_job, job_id, reason[:2000])
        except MusicJobError:
            logger.warning("music: could not refuse job %s: %s", job_id, reason)

    async def _fail(self, job_id: str, reason: str) -> None:
        job = await self._get(job_id)
        if job is None or job["state"] != js.RUNNING:
            return
        try:
            await self._change(self.store.fail_job, job_id, reason[:2000])
        except MusicJobError:
            logger.warning("music: could not fail job %s: %s", job_id, reason)

    # -- one job ----------------------------------------------------------------------

    async def run_job(self, job_id: str) -> None:
        try:
            await self._run_job(job_id)
        finally:
            self._yue2_on_audiocpp.pop(job_id, None)
            self._acestep_on_audiocpp.pop(job_id, None)

    async def _run_job(self, job_id: str) -> None:
        job = await self._get(job_id)
        if job is None or job["state"] != js.QUEUED or not self.runs(job):
            return
        async with async_log_operation_resources("music_job", f"{job_id}:{job['type']}"):
            if job["type"] == "edit":
                await self._run_edit(job)
                return
            if job["type"] == js.SEPARATE_VOCALS:
                await self._run_separate_vocals(job)
                return
            if job["type"] in js.SONG_TYPES:
                await song_jobs.run_song_job(self, job)
                return
            if job.get("compute"):
                await self._run_remote(job)
                return
            if js.engine_of(job["params"]) == js.ENGINE_ACEMUSIC:
                await self._run_ace_music(job)
                return
            if js.engine_of(job["params"]) == js.ENGINE_ACESTEP and await self.acestep_runs_on_audiocpp(job):
                await self._run_ace_music(job, ace_step=True)
                return
            started = False
            if js.engine_of(job["params"]) == js.ENGINE_YUE2 and await self.yue2_runs_on_audiocpp(job):
                moved = await self._run_yue2_on_audiocpp(job)
                if moved is None:
                    return
                job, started = moved
            try:
                while True:
                    fell: Optional[_FallBack] = None
                    key = js.engine_of(job["params"])
                    if key == js.ENGINE_ACESTEP and await self.acestep_runs_on_audiocpp(job):
                        # A job that fell back to ACE-Step (from YuE2 with no adapter room) is decided again for the
                        # engine it now names: audio.cpp's server runs it as for a job that began here, the job
                        # already `running` (`started`), so `start_job` is not called twice.
                        await self._run_ace_music(job, ace_step=True, started=started)
                        return
                    engine = self.engines.find(key)
                    if engine is None:
                        logger.error("music: job %s names engine %s, which this DPC has not set up", job_id, key)
                        reason = f"engine {key!r} is not set up in this DPC; install or configure it and propose the job again"
                        await (self._fail(job_id, reason) if started else self._refuse(job_id, reason))
                        return
                    if key == js.ENGINE_YUE2:
                        try:
                            seed = await self._yue2_payloads(job)
                        except (MusicEngineError, MusicJobError) as exc:
                            # The adapter went missing between the proposal and the run, or a payload
                            # cannot be written (too large, or an unrecorded earlier file that differs).
                            why = self._fall_back_why(job, exc, "is no longer offered by the adapters folders")
                            moved = await self._fall_back(job_id, why, exc.message) if why else None
                            if moved is None:
                                await self._refuse(job_id, exc.message)
                                return
                            job = moved
                            continue
                        lm_body = b""
                    else:
                        try:
                            lm_body, seed = await self._lm_payload(job)
                        except MusicJobError as exc:
                            await (self._fail(job_id, exc.message) if started else self._refuse(job_id, exc.message))
                            return
                    shown = _CardWait(self, job_id, engine.card_lease)
                    try:
                        # The card first (ADR-052 section 3.2): one lease use for the whole job, asked for while
                        # the job is queued; no deadline of its own, only the person's cancel ends the wait.
                        async with engine.in_use(f"music job {job_id}", wait_s=None, check=self._card_check(job_id),
                                                 on_wait=shown, expected_s=js.music_expected_s(job["params"])):
                            await shown.settled()
                            await self._run_on_the_card(job_id, job, key, engine, lm_body, seed, started=started)
                            await self._align_in_the_jobs_use(job_id, engine)
                    except _Cancelled:
                        # Cancelled while it waited in the lease line: the wait left the line (`_leaves`).
                        await shown.settled()
                        self._clear_deferred_align(job_id)
                        logger.info("music: job %s cancelled while it waited for the card", job_id)
                    except _FallBack as exc:
                        self._clear_deferred_align(job_id)
                        fell = exc   # handled once this engine's lease use has ended
                    finally:
                        # A grant with nothing on the card (the job ended before its engine came up) goes back.
                        engine.card_lease.release_when_empty("its job ended with no engine running", holds=engine.alive)
                    if fell is None:
                        await self._finalize_deferred(job_id)
                        return
                    # The running job moves to the fallback engine, which asks for the card through its own
                    # lease use; the idle engine left behind is let go by the usual exclusive start.
                    moved = None if await self._cancelled(job_id) else await self._fall_back(job_id, fell.why, fell.detail)
                    if moved is None:
                        if not await self._cancelled(job_id):
                            await self._fail(job_id, fell.detail)
                        return
                    job, started = moved, True
            finally:
                self._clear_deferred_align(job_id)

    @staticmethod
    def _adapter_mentioned(name: str, message: str) -> bool:
        """Whether `name` or either of its split filenames appears in `message`."""
        from .yue2 import split_name as yue2_split_name

        if name in message:
            return True
        for half in ("music", "sound"):
            cand = yue2_split_name(name, half)
            if cand and re.search(rf"(?<![A-Za-z0-9._-]){re.escape(cand)}(?![A-Za-z0-9._-])", message):
                return True
        return False

    @staticmethod
    def _fall_back_why(job: Mapping[str, Any], exc: Exception, what: str) -> Optional[str]:
        """The path-free reason a job falls back, when `exc` says that an adapter its engine choice
        picked is missing or did not load and the choice has a fallback; else None."""
        choice = job.get("engine_choice") or {}
        if not isinstance(exc, MusicEngineError) or exc.code != "invalid_adapter" or not choice.get("fallback"):
            return None
        hit = [n for n in choice.get("adapters") or [] if MusicJobRunner._adapter_mentioned(n, exc.message)]
        if not hit:
            return None
        return f"the {choice['rule']} adapter {', '.join(hit)} {what}"

    async def _fall_back(self, job_id: str, why: str, detail: str) -> Optional[dict]:
        """`MusicJobStore.fall_back_job`, logged; None when the store refuses it."""
        try:
            job = await self._change(self.store.fall_back_job, job_id, why)
        except MusicJobError as exc:
            logger.warning("music: job %s could not fall back (%s): %s", job_id, exc.message, detail)
            return None
        logger.warning("music: job %s falls back to %s: %s (%s)", job_id, js.engine_of(job["params"]), why, detail)
        return job

    def _card_check(self, job_id: str) -> Callable[[], Awaitable[None]]:
        """The lease's `check` for a job waiting for the card: the store is read every `card_poll_s`
        and after every `wake()` (the person's cancel wakes the runner), not on every round of the
        line; `_Cancelled` ends the wait."""
        loop = asyncio.get_running_loop()
        state = {"next_at": 0.0, "wakes": self._wakes}

        async def check() -> None:
            now = loop.time()
            if now < state["next_at"] and self._wakes == state["wakes"]:
                return
            state["next_at"], state["wakes"] = now + self.card_poll_s, self._wakes
            await self._check(job_id)
        return check

    async def _run_on_the_card(self, job_id: str, job: dict, key: str, engine: Any, lm_body: bytes,
                               seed: int, *, started: bool = False, precision: Optional[Any] = None) -> None:
        """Run the job on its engine; `started` when it is already `running` (it fell back to this
        engine from another); `precision`, ACE Music's package as the job captured it. Raises `_FallBack`
        when the adapters its engine choice picked do not load."""
        if not started:
            try:
                await self._change(self.store.start_job, job_id)
            except MusicJobError:
                if await self._cancelled(job_id):
                    return
                raise
        on_audiocpp = key == js.ENGINE_YUE2 and self._yue2_on_audiocpp.get(job_id, False)
        on_ace_step = key == js.ENGINE_ACESTEP and self._acestep_on_audiocpp.get(job_id, False)
        self.current_engine = ac.KEY if key == js.ENGINE_ACEMUSIC or on_audiocpp or on_ace_step else key
        engine_job: List[Optional[str]] = [None]
        try:
            if key == js.ENGINE_ACEMUSIC or on_ace_step:
                await self._produce_ace_music(job_id, job["params"], seed, engine, precision, ace_step=on_ace_step)
            elif on_audiocpp:
                try:
                    await self._produce_yue2_on_audiocpp(job_id, job["params"], seed, engine, precision)
                except MusicEngineError as exc:
                    why = self._fall_back_why(job, exc, "did not load in audio.cpp")
                    if why is None:
                        raise
                    raise _FallBack(why, exc.message) from exc
            elif key == js.ENGINE_YUE2:
                try:
                    await self._produce_yue2(job_id, job["params"], seed, engine, engine_job)
                except MusicEngineError as exc:
                    why = self._fall_back_why(job, exc, "did not load in yue2.cpp")
                    if why is None:
                        raise
                    raise _FallBack(why, exc.message) from exc
            else:
                await self._produce(job_id, job["params"], lm_body, seed, engine_job, engine)
        except _Cancelled:
            if engine_job[0] is not None and engine.alive():
                await engine.cancel(engine_job[0])
            logger.info("music: job %s cancelled", job_id)
        except (_JobFailure, MusicEngineError, MusicJobError) as exc:
            # A MusicJobError here is the store refusing a write of this run (a payload over the limit
            # or an earlier file that differs): a named failure, not "internal error".
            reason = exc.message if isinstance(exc, (MusicEngineError, MusicJobError)) else str(exc)
            logger.warning("music: job %s failed: %s", job_id, reason)
            if await self._cancelled(job_id):
                return
            await self._fail(job_id, reason)

    async def _lm_payload(self, job: dict) -> Tuple[bytes, int]:
        """The acestep `/lm` body on disk, written now or reused from an earlier start."""
        job_id = job["id"]
        if any(p["name"] == LM_PAYLOAD for p in job.get("payloads") or []):
            body = await self._call(self.store.read_payload, job_id, LM_PAYLOAD)
            return body, int(json.loads(body.decode("utf-8"))["seed"])
        params = job["params"]
        seed = params["seed"] if params.get("seed") is not None else int(self._draw_seed())
        body = build_lm_body(params, seed)
        await self._call(self.store.write_payload, job_id, LM_PAYLOAD, body, endpoint="/lm")
        self._emit(await self._get(job_id))
        return body, seed

    async def _read_stored_yue2_body(self, job_id: str, name: str) -> Dict[str, Any]:
        """Read and validate a stored yue2.cpp `/synth` body on resume, raising a named
        `MusicJobError('invalid_payload', ...)` when missing or corrupt."""
        try:
            raw = await self._call(self.store.read_payload, job_id, name)
        except OSError as exc:
            raise MusicJobError(
                "invalid_payload",
                f"invalid_payload: stored payload {name!r} could not be read: {exc}",
            ) from exc
        try:
            stored = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise MusicJobError(
                "invalid_payload",
                f"invalid_payload: stored payload {name!r} is not valid UTF-8 JSON: {exc}",
            ) from exc
        if not isinstance(stored, dict):
            raise MusicJobError(
                "invalid_payload",
                f"invalid_payload: stored payload {name!r} must be a JSON object",
            )
        style = stored.get("style")
        if style is not None and not isinstance(style, str):
            raise MusicJobError(
                "invalid_payload",
                f"invalid_payload: stored payload {name!r} has non-string style",
            )
        lyrics = stored.get("lyrics")
        if lyrics is not None and not isinstance(lyrics, str):
            raise MusicJobError(
                "invalid_payload",
                f"invalid_payload: stored payload {name!r} has non-string lyrics",
            )
        duration = stored.get("duration")
        if duration is not None:
            if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(float(duration)) or float(duration) <= 0):
                raise MusicJobError(
                    "invalid_payload",
                    f"invalid_payload: stored payload {name!r} has invalid duration",
                )
        return stored

    async def _yue2_payloads(self, job: dict) -> int:
        """Every variant's yue2.cpp `/synth` body on disk before anything is sent (one per
        variant, batch 1, seed and lm_seed `seed + i`), written now or reused from an
        earlier start so the seeds do not change. Returns the job's seed."""
        job_id, params = job["id"], job["params"]
        names = [yue2_request_name(v) for v in range(1, int(params["variants"]) + 1)]
        have = {p["name"] for p in job.get("payloads") or []}
        stored_bodies: Dict[str, Dict[str, Any]] = {}
        for name in names:
            if name in have:
                stored_bodies[name] = await self._read_stored_yue2_body(job_id, name)
        if names[0] in stored_bodies:
            raw_seed = stored_bodies[names[0]].get("seed")
            if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
                raise MusicJobError(
                    "invalid_payload",
                    f"invalid_payload: stored payload {names[0]!r} has invalid seed",
                )
            seed = raw_seed
        else:
            seed = params["seed"] if params.get("seed") is not None else int(self._draw_seed())
        engine = self.engines.get(js.ENGINE_YUE2)
        request_adapters = engine.request_adapters(params.get("adapters") or [])
        instrumental_lyrics = engine.instrumental_lyrics_for(params.get("adapters") or [])
        # Bodies written before the ceiling existed (or changed on disk) are read back and counted the way the
        # check below counts a new one: the style and lyrics the stored body carries, its own duration. The
        # stored payloads are write-once and stay as they are; the job is refused before anything is sent
        # (follow-up 23, Zcode #214; corrupt/missing bodies refused cleanly, follow-up 24, Zcode #217).
        for stored in stored_bodies.values():
            why = js.yue2_text_overflow(stored.get("style") or "", stored.get("lyrics"),
                                        float(stored.get("duration") or params["duration_s"]))
            if why is not None:
                raise MusicJobError("context_exceeded", f"context_exceeded: {why}")
        if any(name not in have for name in names):
            # The door's context ceiling again, on the lyrics the body will carry (an instrumental's is the
            # adapter's tag), before any body is written (follow-up 22).
            lyrics = params.get("lyrics")
            why = js.yue2_text_overflow(params["style"], lyrics if lyrics is not None else (instrumental_lyrics or ""),
                                        float(params["duration_s"]))
            if why is not None:
                raise MusicJobError("context_exceeded", f"context_exceeded: {why}")
        wrote = False
        for index, name in enumerate(names):
            if name in have:
                continue
            body = build_yue2_body(params, variant_seed(seed, index), request_adapters, instrumental_lyrics)
            await self._call(self.store.write_payload, job_id, name, body, endpoint="/synth")
            wrote = True
        if wrote:
            self._emit(await self._get(job_id))
        return seed

    async def _start_engine(self, job_id: str, key: str, engine: Any, **start_kw) -> None:
        """Start the job's engine on the job's grant, with the card free of the other music engine:
        an idle one is stopped, a busy one is waited for (`MusicEngines.exclusive`, which agrees
        with the leases: the other engine's lease is let go with its stop).

        A grant the job no longer has (its engine's child ended under the job's use and let the
        card go, ADR-052 L8) is asked for again here, before any lock, with a fresh arrival, while
        the job is `running` (section 3.2, test 29): the job shows its `card_wait`, and the wait
        ends only when the card comes or the person cancels (`_Cancelled`), never on the job's
        state."""
        if not engine.card_lease.granted:
            shown = _CardWait(self, job_id, engine.card_lease)
            try:
                await engine.card_lease.acquire(f"music job {job_id}", wait_s=None, check=self._card_check(job_id),
                                                on_wait=shown)
            finally:
                await shown.settled()

        async def check() -> None:
            await self._check(job_id)
        async with self.engines.exclusive(key, check=check):
            await engine.start(**start_kw)

    async def _engine_job(self, job_id: str, engine: Any, path: str, body: bytes,
                          engine_job: List[Optional[str]], dest: Optional[Path] = None,
                          timeout_s: Optional[float] = None,
                          files: Optional[List[Tuple[str, Path, str]]] = None) -> Tuple[str, Optional[bytes]]:
        """POST a body (with `files`, a multipart form whose `request` part is the body), poll `/job`
        until it ends (watching for the person's Cancel), and fetch the result."""
        await self._check(job_id)
        eid = await (engine.submit_form(path, body, files) if files else engine.submit(path, body))
        engine_job[0] = eid
        limit = timeout_s if timeout_s is not None else self.engine_job_timeout_s
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while True:
            await self._check(job_id)
            status = await engine.job_status(eid)
            if status == "done":
                break
            if status in ("failed", "cancelled"):
                raise _JobFailure(engine.failure(f"{engine.DISPLAY} {path} job {eid} {status}", eid))
            if loop.time() > deadline:
                await engine.cancel(eid)
                raise _JobFailure(f"{engine.DISPLAY} {path} job {eid} did not finish within {limit:g} s")
            await asyncio.sleep(self.engine_poll_s)
        result = await engine.fetch_result(eid, dest)
        engine_job[0] = None
        return result

    # -- acestep.cpp: one /lm, then one /synth with every variant -------------------------

    async def _produce(self, job_id: str, params: Mapping[str, Any], lm_body: bytes, seed: int,
                       engine_job: List[Optional[str]], engine: Any,
                       synth_files: Optional[List[Tuple[str, Path, str]]] = None) -> None:
        variants = int(params["variants"])
        await self._progress(job_id, 0.05)
        await self._check(job_id)
        await self._start_engine(job_id, js.ENGINE_ACESTEP, engine)
        await self._progress(job_id, 0.1)

        # LM: codes.
        _ctype, lm_raw = await self._engine_job(job_id, engine, "/lm", lm_body, engine_job)
        assert lm_raw is not None
        await self._check(job_id)
        await self._call(self.store.write_payload, job_id, LM_RESULT_PAYLOAD, lm_raw, endpoint="/lm")
        try:
            lm_answer = json.loads(lm_raw.decode("utf-8"))
            lm0 = lm_answer[0] if isinstance(lm_answer, list) else lm_answer
            if not isinstance(lm0, dict):
                raise ValueError("not an object")
        except (ValueError, IndexError, UnicodeDecodeError) as exc:
            raise _JobFailure(f"the /lm answer is not the request JSON acestep.cpp returns: {exc}")
        codes = str(lm0.get("audio_codes") or "")
        if not codes.strip():
            raise _JobFailure("the /lm answer has no audio_codes")
        await self._progress(job_id, 0.4)

        # Synth: one batch of all variants.
        synth_body = build_synth_body(lm0, seed=seed, batch_size=variants)
        await self._check(job_id)
        await self._call(self.store.write_payload, job_id, SYNTH_PAYLOAD, synth_body, endpoint="/synth")
        out_dir = self.generated_root / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        multipart = out_dir / "synth.multipart.part"
        try:
            ctype, _ = await self._engine_job(job_id, engine, "/synth", synth_body, engine_job, dest=multipart,
                                              files=synth_files)
            await self._check(job_id)
            parts = await asyncio.to_thread(split_multipart_file, multipart, multipart_boundary(ctype))
            audio = [(h, s, e) for h, s, e in parts if "audio/" in h.lower()]
            latents = [(h, s, e) for h, s, e in parts if "audio/" not in h.lower()]
            if len(audio) != variants:
                raise _JobFailure(f"acestep.cpp returned {len(audio)} audio part(s) for synth_batch_size {variants}; "
                                  "without all of them the batch index of each cannot be told")
            await self._progress(job_id, 0.8)
            job = await self._get(job_id)
            # Only the requests and the answer acestep.cpp took part in: a job that fell back from YuE2
            # holds `synth.vN.request.json` files that were written and never sent (Zcode, follow-up 10
            # review, P2), and a record names only what was sent.
            sent_here = (LM_PAYLOAD, LM_RESULT_PAYLOAD, SYNTH_PAYLOAD)
            payloads = {p["name"]: p["sha256"] for p in (job or {}).get("payloads") or []
                        if p["name"] in sent_here}
            identity = await asyncio.to_thread(engine.identity)
            req_title = job_request_title(job)
            slug = slug_of(req_title or params.get("style") or "")
            for index, (_h, start, end) in enumerate(audio):
                await self._check(job_id)
                latent_sha = None
                if index < len(latents):
                    latent_sha = await asyncio.to_thread(_range_sha256, multipart, latents[index][1], latents[index][2])
                await self._one_take(job_id, params, out_dir, slug, multipart, start, end, index, variants, seed,
                                     lm0, codes, payloads, identity, latent_sha, lm_body, synth_body,
                                     engine_choice=(job or {}).get("engine_choice"),
                                     title=take_title_of(job, index + 1, variants, "") or None,
                                     requested_by=(job or {}).get("requested_by"),
                                     job_request=(job or {}).get("request"))
                await self._progress(job_id, round(0.8 + 0.2 * (index + 1) / variants, 4))
        finally:
            try:
                multipart.unlink()
            except OSError:
                pass
        await self._check(job_id)
        await self._complete_generation(job_id)

    async def _one_take(self, job_id: str, params: Mapping[str, Any], out_dir: Path, slug: str, multipart: Path,
                        start: int, end: int, index: int, batch_size: int, seed: int, lm0: Mapping[str, Any],
                        codes: str, payloads: Dict[str, str], identity: Dict[str, Any],
                        latent_sha: Optional[str], lm_body: bytes, synth_body: bytes,
                        engine_choice: Optional[Mapping[str, Any]] = None,
                        title: Optional[str] = None,
                        requested_by: Optional[Mapping[str, Any]] = None,
                        job_request: Optional[Mapping[str, Any]] = None) -> None:
        variant = index + 1
        lm_request = json.loads(lm_body.decode("utf-8"))
        synth_request = json.loads(synth_body.decode("utf-8"))
        version = identity.get("version") or ""
        lm_seed = lm0.get("lm_seed")
        codes_count = len([c for c in codes.split(",") if c.strip()])
        window = round(codes_count * (1.0 / CODES_HZ), 3)
        def make_record(facts: Dict[str, Any]) -> Dict[str, Any]:
            return prov.build_acestep_record(
                job_id=job_id, variant=variant, params=params, identity=identity, lm_request=lm_request,
                lm_result=lm0, synth_request=synth_request, seed=seed, batch_size=batch_size, batch_index=index,
                window_s=window, payloads=payloads, engine_choice=engine_choice,
                requested_by=requested_by, job_request=job_request, **facts)

        await self._store_take(
            job_id, params, out_dir, slug, variant, multipart, start, end, latent_sha=latent_sha,
            window_s=window, provenance=make_record, title=title,
            artist="DPC (acestep.cpp)",
            comment=(f"Generated by DPC with acestep.cpp {version}; job {job_id}, variant {variant}, seed {seed}, "
                     f"synth batch {index}/{batch_size}").replace("  ", " "),
            tags={"DPC_SEED": str(seed), "DPC_SYNTH_BATCH_SIZE": str(batch_size),
                  "DPC_SYNTH_BATCH_INDEX": str(index)},
            record={
                "task_type": lm0.get("task_type") or "text2music",
                "engine": {k: identity.get(k) for k in ("engine", "version", "binaries", "server_args")},
                "models": identity.get("models"),
                "engine_choice": engine_choice,
                "payloads": payloads,
                "seed": seed,
                "variant_seed": variant_seed(seed, index),
                "synth_batch_size": batch_size,
                "synth_batch_index": index,
                "inference_steps": lm0.get("inference_steps", js.FROM_TEXT_INFERENCE_STEPS),
                "synth_model": MODEL_FILES["dit"],
                "lm_model": MODEL_FILES["lm"],
                "solver": lm0.get("solver"),
                "lm_seed": lm_seed,
                "audio_codes_sha256": "sha256:" + hashlib.sha256(codes.encode("utf-8")).hexdigest(),
                "codes_count": codes_count,
            },
            take={"seed": seed, "synth_batch_size": batch_size, "synth_batch_index": index, "payload": SYNTH_PAYLOAD,
                  "engine": identity.get("engine") or "acestep.cpp",
                  "lm_seed": lm_seed if isinstance(lm_seed, int) and not isinstance(lm_seed, bool)
                  and 0 <= lm_seed <= js.LM_SEED_MAX else None})

    # -- ACE Music on audio.cpp: one /v1/tasks/run per variant -------------------------------------

    async def _run_ace_music(self, job: dict, *, ace_step: bool = False, started: bool = False) -> None:
        """A `generate_from_text` job on ACE Music, or with `ace_step` on ACE-Step 1.5 (both on the audio.cpp server;
        module docstring): the checks and the payloads before the card, then one use of audio.cpp's lease for the whole
        job, as `run_job` holds a song engine's. `started`: the job is already `running` (it fell back here from YuE2),
        so it is failed, not refused, and `start_job` is not called again."""
        job_id = job["id"]
        problem_ends = self._fail if started else self._refuse
        engine = self.engines.find(ac.KEY)
        name = ac.ACE_STEP_NAME if ace_step else ac.ACE_MUSIC_NAME
        ask = getattr(engine, "ace_step_problem" if ace_step else "ace_music_problem", None)
        if engine is None or not callable(ask):
            await problem_ends(job_id, f"audio.cpp is not set up in this DPC; {name} runs on it")
            return
        # The precision is read once, here: the card's estimate, the registration and the record all name it,
        # whatever the setting says by the time the card comes.
        chosen = engine.ace_step_precision if ace_step else engine.ace_music_precision
        problem, precision = await asyncio.to_thread(lambda: (ask(), chosen()))
        if problem:
            await problem_ends(job_id, problem)
            return
        try:
            seed = await self._ace_music_payloads(job, build_ace_step_body if ace_step else build_ace_music_body)
        except MusicJobError as exc:
            await problem_ends(job_id, exc.message)
            return
        shown = _CardWait(self, job_id, engine.card_lease)
        try:
            try:
                async with engine.in_use(f"music job {job_id}", wait_s=None, check=self._card_check(job_id),
                                         on_wait=shown, expected_s=js.music_expected_s(job["params"]),
                                         vram_mib=precision.vram_mib):
                    await shown.settled()
                    await self._run_on_the_card(job_id, job, js.ENGINE_ACESTEP if ace_step else js.ENGINE_ACEMUSIC,
                                                engine, b"", seed, started=started, precision=precision)
                    await self._align_in_the_jobs_use(job_id, engine)
            except _Cancelled:
                await shown.settled()
                self._clear_deferred_align(job_id)
                logger.info("music: job %s cancelled while it waited for the card", job_id)
            finally:
                # A grant with nothing on the card goes back; a running server keeps it until a contender's yield.
                engine.card_lease.release_when_empty("its job ended with no engine running", holds=engine.alive)
            await self._finalize_deferred(job_id)
        finally:
            self._clear_deferred_align(job_id)

    async def _ace_music_payloads(self, job: dict,
                                  build: Callable[[Mapping[str, Any], int], bytes] = build_ace_music_body) -> int:
        """Every variant's `/v1/tasks/run` body on disk before the card wait (seed `seed + i`), written now or
        reused from an earlier start so the seeds do not change; `build` makes one (ACE Music's, or YuE2's on
        audio.cpp). Returns the job's seed."""
        job_id, params = job["id"], job["params"]
        names = [ace_music_request_name(v) for v in range(1, int(params["variants"]) + 1)]
        have = {p["name"] for p in job.get("payloads") or []}
        if names[0] in have:
            raw = await self._call(self.store.read_payload, job_id, names[0])
            try:
                seed = json.loads(raw.decode("utf-8"))["request"]["seed"]
            except (ValueError, UnicodeDecodeError, KeyError, TypeError):
                seed = None
            if isinstance(seed, bool) or not isinstance(seed, int):
                raise MusicJobError("invalid_payload", f"invalid_payload: stored payload {names[0]!r} has invalid seed")
        else:
            seed = params["seed"] if params.get("seed") is not None else int(self._draw_seed())
        wrote = False
        for index, name in enumerate(names):
            if name not in have:
                await self._call(self.store.write_payload, job_id, name,
                                 build(params, variant_seed(seed, index)), endpoint="/v1/tasks/run")
                wrote = True
        if wrote:
            self._emit(await self._get(job_id))
        return seed

    async def acestep_runs_on_audiocpp(self, job: Mapping[str, Any]) -> bool:
        """`ace_step_on_audiocpp` for a job, decided at the start of its run and kept for the rest of it, so its
        payloads, its card, its record and its refusal all name one engine. A region edit asks it for its action's
        job type (`edit`)."""
        if job["id"] not in self._acestep_on_audiocpp:
            self._acestep_on_audiocpp[job["id"]] = await asyncio.to_thread(
                ace_step_on_audiocpp, job["type"], job["params"], self.engines.find(ac.KEY))
        return self._acestep_on_audiocpp[job["id"]]

    async def yue2_runs_on_audiocpp(self, job: Mapping[str, Any]) -> bool:
        """`yue2_on_audiocpp` for a job, decided at the start of its run and kept for the rest of it, so its
        payloads, its card and its record all name one engine."""
        if job["id"] not in self._yue2_on_audiocpp:
            self._yue2_on_audiocpp[job["id"]] = await asyncio.to_thread(
                yue2_on_audiocpp, job["type"], job["params"], self.engines.find(ac.KEY))
        return self._yue2_on_audiocpp[job["id"]]

    async def _run_yue2_on_audiocpp(self, job: dict) -> Optional[Tuple[dict, bool]]:
        """A `generate_from_text` job on YuE2 with a backbone audio.cpp runs (module docstring): the checks and the
        payloads before the card, then one use of audio.cpp's lease for the whole job, as `_run_ace_music` holds it.
        Returns `(fallback_job, started)` when an instrumental adapter is missing or fails to load and the job
        falls back to ACE-Step; else None."""
        job_id, params = job["id"], job["params"]
        backbone = params["backbone"]
        engine = self.engines.find(ac.KEY)
        ask = getattr(engine, "yue2_problem", None)
        if engine is None or not callable(ask):
            await self._refuse(job_id, f"audio.cpp is not set up in this DPC; YuE2 backbone {backbone} runs on it")
            return None
        # The precision is read once, here: the card's estimate, the registration and the record all name it.
        problem, precision = await asyncio.to_thread(lambda: (ask(backbone), engine.yue2_precision(backbone)))
        if problem or precision is None:
            await self._refuse(job_id, problem or f"audio.cpp has no {backbone} package at the chosen precision")
            return None
        adapters = params.get("adapters") or []
        inst_lyrics_fn = getattr(engine, "yue2_instrumental_lyrics_for", None)
        instrumental_lyrics = inst_lyrics_fn(adapters) if (adapters and callable(inst_lyrics_fn)) else None
        try:
            if adapters:
                slots_fn = getattr(engine, "yue2_adapter_slots", None)
                fit_fn = getattr(engine, "yue2_adapters_fit", None)
                if callable(fit_fn):
                    ok, fit_why = await asyncio.to_thread(fit_fn, adapters)
                    if not ok:
                        raise MusicEngineError("invalid_adapter", fit_why or "too many adapters for audio.cpp")
                if callable(slots_fn):
                    offered_fn = getattr(engine, "yue2_offered_adapters", None)
                    if callable(offered_fn):
                        offered = {a["name"]: a for a in await asyncio.to_thread(offered_fn)}
                        for a in adapters:
                            if str(a.get("name")) not in offered:
                                raise MusicEngineError("invalid_adapter", f"adapter {a.get('name')!r} is not in the adapters folder")
            lyrics = params.get("lyrics")
            why = js.yue2_text_overflow(params["style"], lyrics if lyrics is not None else (instrumental_lyrics or ""),
                                        float(params["duration_s"]))
            if why is not None:
                raise MusicJobError("context_exceeded", f"context_exceeded: {why}")
            build = (lambda p, s: build_yue2_audiocpp_body(p, s, instrumental_lyrics=instrumental_lyrics))
            seed = await self._ace_music_payloads(job, build)
        except (MusicEngineError, MusicJobError) as exc:
            why = self._fall_back_why(job, exc, "is no longer offered by the adapters folders")
            moved = await self._fall_back(job_id, why, exc.message) if why else None
            if moved is not None:
                return moved, False
            await self._refuse(job_id, exc.message)
            return None
        shown = _CardWait(self, job_id, engine.card_lease)
        fell: Optional[_FallBack] = None
        try:
            try:
                async with engine.in_use(f"music job {job_id}", wait_s=None, check=self._card_check(job_id),
                                         on_wait=shown, expected_s=js.music_expected_s(params),
                                         vram_mib=precision.vram_mib):
                    await shown.settled()
                    await self._run_on_the_card(job_id, job, js.ENGINE_YUE2, engine, b"", seed, precision=precision)
                    await self._align_in_the_jobs_use(job_id, engine)
            except _Cancelled:
                await shown.settled()
                self._clear_deferred_align(job_id)
                logger.info("music: job %s cancelled while it waited for the card", job_id)
            except _FallBack as exc:
                self._clear_deferred_align(job_id)
                fell = exc
            finally:
                engine.card_lease.release_when_empty("its job ended with no engine running", holds=engine.alive)
            if fell is None:
                await self._finalize_deferred(job_id)
                return None
            moved = None if await self._cancelled(job_id) else await self._fall_back(job_id, fell.why, fell.detail)
            if moved is None:
                if not await self._cancelled(job_id):
                    await self._fail(job_id, fell.detail)
                return None
            return moved, True
        finally:
            self._clear_deferred_align(job_id)

    async def _engine_call(self, job_id: str, engine: Any, call: Awaitable[Any]) -> Any:
        """Await an audio.cpp call while reading the person's cancel every `engine_poll_s`. A cancel drops the
        request and stops the server at once (`cancelled`, Mike's call, 2026-12-17): it has no cancel for a run,
        and would finish the dropped one with the model on the card. The next job starts it again. A stop that
        fails is logged; the cancel goes on. The same stop ends a request that gave up waiting (`ac._timed_out`:
        the run goes on at the server with the card), and a cancel of this task itself (`CancelledError`) when its
        request had gone out (`request_in_flight`): a cancel that came in the conversion left nothing there. The job's
        own grant of the card stays with its use, which gives it back (`keep_the_card`)."""
        run = asyncio.ensure_future(call)
        try:
            while not run.done():
                await asyncio.wait({run}, timeout=self.engine_poll_s)
                if not run.done():
                    await self._check(job_id)
        except BaseException as exc:
            dropped = not run.done()
            # The request may have timed out in the same tick as the cancel came (during `_check`): done, but its run
            # goes on at the server as a dropped one does.
            timed_out = (not dropped and not run.cancelled() and isinstance(run.exception(), MusicEngineError)
                         and ac._timed_out(run.exception()))
            reached = bool(getattr(engine, "request_in_flight", False))   # read before the cancel below clears it
            run.cancel()
            with contextlib.suppress(BaseException):
                await run
            if timed_out or (dropped and (isinstance(exc, Exception) or reached)):
                await self._stop_after_abandoned_run(job_id, engine, "the cancel")
            raise
        try:
            return run.result()
        except MusicEngineError as exc:
            if ac._timed_out(exc):
                await self._stop_after_abandoned_run(job_id, engine, "the request's timeout")
            raise

    async def _stop_after_abandoned_run(self, job_id: str, engine: Any, after: str) -> None:
        """Stop audio.cpp without the unload (`ac.CANCEL_STOP`), keeping the job's own grant of the card; a failure
        is logged. A cancel of the job's task again during the stop does not cut it short
        (`ac.stop_shielded_from_a_cancel`)."""
        await ac.stop_shielded_from_a_cancel(engine, ac.CANCEL_STOP, keep_the_card=True,
                                             what=f"{after} of job {job_id}")

    async def _produce_ace_music(self, job_id: str, params: Mapping[str, Any], seed: int, engine: Any,
                                 precision: Optional[Any] = None, *, ace_step: bool = False,
                                 source: Optional[Path] = None, task_type: str = "text2music") -> None:
        """Start the server with the package registered at the precision the job captured (`precision`, else read
        now; ACE Music's, or with `ace_step` ACE-Step 1.5 Turbo's), once its sha256 matches the pin, run each variant's
        stored body (the first run loads the package) and store its WAV as a take. A cover passes its `source` (the
        track decoded to 48 kHz stereo: each run's `audio`) and `task_type` `cover`; the song job's dress
        (`similar.SongDress`) titles it and makes its record the source's."""
        from .capabilities import ace_music_model_entry, ace_step_model_entry
        variants = int(params["variants"])
        await self._progress(job_id, 0.05)
        await self._check(job_id)
        name_of = ac.ACE_STEP_NAME if ace_step else ac.ACE_MUSIC_NAME
        family = ac.ACE_STEP_FAMILY if ace_step else ac.ACE_MUSIC_FAMILY
        precision = precision or (engine.ace_step_precision() if ace_step else engine.ace_music_precision())
        mismatch = await asyncio.to_thread(engine.package_pin_problem, family, precision)
        if mismatch:
            raise MusicEngineError("not_installed", mismatch)
        await self._check(job_id)
        registration = (engine.ace_step_registration(precision) if ace_step
                        else engine.ace_music_registration(precision))
        await self._start_engine(job_id, ac.KEY, engine, models=[registration])
        package = registration.path
        identity = await asyncio.to_thread(engine.identity, packages={"model": package})
        model = identity["models"]["model"]
        entry = ace_step_model_entry if ace_step else ace_music_model_entry
        model.update({**entry(model.get("file"), precision.precision), "size_bytes": model.get("bytes")})
        await self._check(job_id)
        await self._progress(job_id, 0.1)
        out_dir = self.generated_root / job_id
        await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
        first = await self._get(job_id) or {}
        slug = slug_of(job_request_title(first) or (f"{first['params']['source_title']}-cover" if source is not None
                                                    else params.get("style") or ""))
        # A safety net for a stuck server, not an estimate (as for yue2.cpp).
        timeout_s = max(self.engine_job_timeout_s, float(params["duration_s"]) * 6 + 300)
        version = identity.get("version") or ""
        # ACE Music's licence asks for a visible credit (its section 3); ACE-Step's weights are MIT and ask for none.
        credit = "" if ace_step else f" ({ac.ACE_MUSIC_ATTRIBUTION['url']})"
        for index in range(variants):
            variant = index + 1
            await self._check(job_id)
            name = ace_music_request_name(variant)
            sent = json.loads((await self._call(self.store.read_payload, job_id, name)).decode("utf-8"))
            v_seed = int(sent["request"]["seed"])
            wav = out_dir / f"run.v{variant}.wav.part"
            try:
                source_kw = ({"source": source, "rate": ac.ACE_STEP_RATE, "channels": ac.ACE_STEP_CHANNELS}
                             if source is not None else {})
                await self._engine_call(job_id, engine, engine.run_task(sent["model"], sent["request"], dest=wav,
                                                                        timeout_s=timeout_s, **source_kw))
                if not wav.is_file():
                    raise MusicEngineError("engine_refused", f"audio.cpp's {name_of} run answered no audio "
                                                             f"(variant {variant})")
                await self._check(job_id)
                job = await self._get(job_id) or {}
                payloads = {p["name"]: p["sha256"] for p in job.get("payloads") or []}

                def make_record(facts: Dict[str, Any], *, _sent=sent, _v=variant, _vs=v_seed,
                                _job=job, _payloads=payloads) -> Dict[str, Any]:
                    return prov.build_ace_music_record(
                        job_id=job_id, variant=_v, params=params, identity=identity, sent=_sent, seed=seed,
                        variant_seed=_vs, payloads=_payloads, engine_choice=_job.get("engine_choice"),
                        requested_by=_job.get("requested_by"), job_request=_job.get("request"),
                        task_type=task_type, **facts)

                await self._store_take(
                    job_id, params, out_dir, slug, variant, wav, 0, wav.stat().st_size, latent_sha=None,
                    provenance=make_record, title=take_title_of(job, variant, variants, "") or None,
                    artist="DPC (ACE-Step on audio.cpp)" if ace_step else "DPC (ACE Music on audio.cpp)",
                    comment=((f"Cover by DPC with {name_of} on audio.cpp {version} of library track "
                              f"{job['track_id']}; job {job_id}, variant {variant}, seed {v_seed}")
                             if source is not None else
                             f"Generated by DPC with {name_of}{credit} on "
                             f"audio.cpp {version}; job {job_id}, variant {variant}, seed {v_seed}").replace("  ", " "),
                    tags={"DPC_ENGINE": ac.ENGINE_ID, "DPC_MODEL": name_of, "DPC_SEED": str(v_seed),
                          "DPC_SYNTH_BATCH_SIZE": "1", "DPC_SYNTH_BATCH_INDEX": "0",
                          **({"DPC_COVER_OF": str((job.get("params") or {}).get("source_content_hash") or "")}
                             if source is not None else {})},
                    record={
                        "task_type": task_type,
                        "engine": {k: identity.get(k) for k in ("engine", "version", "commit", "binaries",
                                                                "server_args")},
                        "models": identity.get("models"),
                        "engine_choice": job.get("engine_choice"),
                        "payloads": payloads,
                        "seed": seed,
                        "variant_seed": v_seed,
                        "synth_batch_size": 1,
                        "synth_batch_index": 0,
                        "request": sent["request"],
                    },
                    take={"seed": v_seed, "synth_batch_size": 1, "synth_batch_index": 0, "payload": name,
                          "engine": ac.ENGINE_ID, "lm_seed": None})
            finally:
                try:
                    wav.unlink()
                except OSError:
                    pass
            await self._progress(job_id, round(0.1 + 0.9 * variant / variants, 4))
        await self._check(job_id)
        await self._complete_generation(job_id)

    # -- YuE2 on audio.cpp: one /v1/tasks/run per variant -------------------------------------

    async def _produce_yue2_on_audiocpp(self, job_id: str, params: Mapping[str, Any], seed: int, engine: Any,
                                        precision: Optional[Any] = None, progress_from: float = 0.05,
                                        registration: Optional[Any] = None) -> None:
        """Start the server with the job's YuE2 package registered at the precision the job captured (`precision`,
        else read now; `registration` when the job has its own, a same-style song's with the audio tokenizer named),
        once its sha256 matches the pin, run each variant's stored body (the first run loads the package) and store its
        WAV as a take, with the score and the codes the run gave back. A same-style job with lyrics keeps every WAV
        until the last is made, has Whisper hear them (`similar.hear_takes`) and then stores them."""
        from .capabilities import yue2_audiocpp_model_entry
        backbone = params["backbone"]
        variants = int(params["variants"])
        await self._progress(job_id, progress_from)     # a cover's score is done by then: progress never goes back
        await self._check(job_id)
        precision = precision or engine.yue2_precision(backbone)
        if precision is None:
            raise MusicEngineError("not_installed", engine.yue2_problem(backbone) or f"no {backbone} package")
        mismatch = await asyncio.to_thread(engine.package_pin_problem, ac.YUE2_FAMILY, precision, backbone)
        if mismatch:
            raise MusicEngineError("not_installed", mismatch)
        await self._check(job_id)
        adapters = params.get("adapters") or []
        if adapters:
            refresh_fn = getattr(engine, "yue2_adapters_need_refresh", None)
            if engine.alive() and callable(refresh_fn) and await asyncio.to_thread(refresh_fn, adapters):
                engine.card_lease.mark_starting()
                await engine.stop("swap", keep_the_card=True)
            prepare_fn = getattr(engine, "prepare_yue2_adapters", None)
            if callable(prepare_fn):
                await asyncio.to_thread(prepare_fn)
            ar_lora, nar_lora = await asyncio.to_thread(engine.yue2_adapter_slots, adapters)
            has_tok = registration is not None and any(
                k == ac.YUE2_AUDIO_TOKENIZER_OPTION for k, _ in (registration.session_options or ()))
            registration = engine.yue2_registration(
                backbone, precision, audio_tokenizer=has_tok, ar_lora=ar_lora, nar_lora=nar_lora)
        else:
            registration = registration or engine.yue2_registration(backbone, precision)
        await self._start_engine(job_id, ac.KEY, engine, models=[registration])
        # The main GGUF by name, size and sha256; a package folder's VAE beside it (the 3B package); with the audio
        # tokenizer in the session, its head and its MERT file.
        files = {"model": engine.package_path(precision.package)}
        files.update({"vae": engine.package_path(f) for f in precision.companions if f == ac.YUE2_STOCK_VAE})
        with_tokenizer = any(k == ac.YUE2_AUDIO_TOKENIZER_OPTION for k, _v in registration.session_options)
        if with_tokenizer:
            tokenizer = ac.YUE2_AUDIO_TOKENIZER_PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
            files.update({"audio_tokenizer": engine.package_path(tokenizer.package),
                          "mert": engine.package_path(ac.YUE2_MERT)})
        identity = await asyncio.to_thread(engine.identity, packages=files, adapters=adapters)
        model = identity["models"]["model"]
        model.update({**yue2_audiocpp_model_entry(backbone, precision.precision, model.get("file")),
                      "size_bytes": model.get("bytes")})
        if "vae" in identity["models"]:
            from ..managers import music_model_fetcher as mmf
            pinned = mmf.for_package(ac.YUE2_FAMILY, backbone).COMPANIONS[ac.YUE2_STOCK_VAE.as_posix()]
            vae = identity["models"]["vae"]
            vae.update({"name": "YuE2 VAE", "size_bytes": vae.get("bytes"),
                        "source_url": f"https://huggingface.co/{pinned.repo}/blob/{pinned.revision}/{pinned.name}",
                        "licence_url": ac.package_licence_url(ac.YUE2_FAMILY, backbone),
                        "licence": ac.package_licence(ac.YUE2_FAMILY, backbone)})
        if with_tokenizer:
            from ..managers import music_model_fetcher as mmf
            models = mmf.for_package(ac.YUE2_AUDIO_TOKENIZER_FAMILY)
            for role, name, pinned in (
                    ("audio_tokenizer", ac.YUE2_AUDIO_TOKENIZER_NAME, models.PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]),
                    ("mert", "MERT-v2-FullSong", models.COMPANIONS[ac.YUE2_MERT.as_posix()])):
                identity["models"][role].update({
                    "name": name, "size_bytes": identity["models"][role].get("bytes"),
                    "source_url": f"https://huggingface.co/{pinned.repo}/blob/{pinned.revision}/{pinned.name}",
                    "licence_url": ac.package_licence_url(ac.YUE2_AUDIO_TOKENIZER_FAMILY),
                    "licence": ac.package_licence(ac.YUE2_AUDIO_TOKENIZER_FAMILY)})
        await self._check(job_id)
        await self._progress(job_id, 0.1)
        out_dir = self.generated_root / job_id
        await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
        slug = slug_of(job_request_title(await self._get(job_id)) or params.get("style") or "")
        # A safety net for a stuck server, not an estimate (as for yue2.cpp).
        timeout_s = max(self.engine_job_timeout_s, float(params["duration_s"]) * 6 + 300)
        version = identity.get("version") or ""
        name_of = ac.YUE2_NAMES[backbone]
        dress = self._song_dress.get(job_id)
        hear = getattr(dress, "hear_takes", None) if dress is not None else None
        kept: List[Tuple[int, Path, int, Dict[str, Any]]] = []     # (variant, WAV, bytes, `_audiocpp_yue2_take` arguments)

        async def store(variant: int, wav: Path, size: int, args: Dict[str, Any]) -> None:
            await self._audiocpp_yue2_take(wav=wav, size=size, **args)
            await self._progress(job_id, round(0.1 + 0.9 * variant / variants, 4))

        try:
            for index in range(variants):
                variant = index + 1
                await self._check(job_id)
                name = ace_music_request_name(variant)
                sent = json.loads((await self._call(self.store.read_payload, job_id, name)).decode("utf-8"))
                wav = out_dir / f"run.v{variant}.wav.part"
                keep = False
                try:
                    try:
                        result = await self._engine_call(job_id, engine, engine.run_task(
                            sent["model"], sent["request"], dest=wav, timeout_s=timeout_s))
                    except MusicEngineError as exc:
                        if adapters and variant == 1 and exc.code == "engine_refused":
                            msg = exc.message or ""
                            hit = [str(a.get("name")) for a in adapters
                                   if a.get("name") and self._adapter_mentioned(str(a.get("name")), msg)]
                            if hit or ac.YUE2_AR_LORA_OPTION in msg or ac.YUE2_NAR_LORA_OPTION in msg:
                                label = ", ".join(hit or [str(a.get("name")) for a in adapters if a.get("name")])
                                raise MusicEngineError("invalid_adapter", f"{msg} (adapter: {label})") from exc
                        raise
                    if not wav.is_file():
                        raise MusicEngineError("engine_refused", f"audio.cpp's YuE2 run answered no audio (variant {variant})")
                    await self._check(job_id)
                    replay = yue2_audiocpp_replay(result)
                    replay_raw = json.dumps(replay, ensure_ascii=False).encode("utf-8")
                    await self._call(self.store.write_payload, job_id, yue2_audiocpp_result_name(variant), replay_raw,
                                     endpoint="/v1/tasks/run")
                    job = await self._get(job_id) or {}
                    args = dict(job_id=job_id, params=params, out_dir=out_dir, slug=slug, variant=variant,
                                variants=variants, seed=seed, sent=sent, replay=replay, replay_raw=replay_raw,
                                job=job, identity=identity, precision=precision, backbone=backbone, name=name,
                                name_of=name_of, version=version)
                    if hear is not None:
                        kept.append((variant, wav, wav.stat().st_size, args))
                        keep = True
                    else:
                        await store(variant, wav, wav.stat().st_size, args)
                finally:
                    if not keep:
                        try:
                            wav.unlink()
                        except OSError:
                            pass
            if hear is not None and kept:
                await self._check(job_id)
                await hear(self, job_id, engine, [(v, w, 0, size) for v, w, size, _ in kept])
                for variant, wav, size, args in kept:
                    await self._check(job_id)
                    await store(variant, wav, size, args)
                await song_jobs.record_heard(self, job_id)
        finally:
            for _v, wav, _size, _args in kept:
                try:
                    wav.unlink()
                except OSError:
                    pass
        await self._check(job_id)
        await self._complete_generation(job_id)

    async def _audiocpp_yue2_take(self, *, job_id: str, params: Mapping[str, Any], out_dir: Path, slug: str,
                                  variant: int, variants: int, seed: int, sent: Mapping[str, Any],
                                  replay: Mapping[str, Any], replay_raw: bytes, job: Mapping[str, Any],
                                  identity: Dict[str, Any], precision: Any, backbone: str, name: str, name_of: str,
                                  version: str, wav: Path, size: int,
                                  remote: Optional[Mapping[str, Any]] = None) -> None:
        """One YuE2 take made on audio.cpp (`wav`, `size` bytes) with its record."""
        v_seed = int(sent["request"]["seed"])
        payloads = {p["name"]: p["sha256"] for p in job.get("payloads") or []}

        def make_record(facts: Dict[str, Any]) -> Dict[str, Any]:
            if remote is not None:
                facts = {**facts, "device": remote["device"]}
            rec = prov.build_yue2_audiocpp_record(
                job_id=job_id, variant=variant, params=params, identity=identity, sent=sent, replay=replay,
                seed=seed, variant_seed=v_seed, backbone=backbone, payloads=payloads,
                engine_choice=job.get("engine_choice"), requested_by=job.get("requested_by"),
                job_request=job.get("request"), **facts)
            if remote is not None:
                rec["computed_on"] = dict(remote["computed_on"])
                rec["asserted_by"] = dict(remote["asserted_by"])
            return rec

        tokens = replay["semantic_tokens"]
        abc = replay["abc"]
        used_adapters = identity.get("adapters") or []
        adapter_note = (f", adapters {', '.join(str(a.get('name')) for a in used_adapters)}"
                        if used_adapters else "")
        await self._store_take(
            job_id, params, out_dir, slug, variant, wav, 0, size, latent_sha=None,
            provenance=make_record, title=take_title_of(job, variant, variants, "") or None,
            artist="DPC (YuE2 on audio.cpp)",
            comment=(f"Generated by DPC with {name_of} on audio.cpp {version}; job {job_id}, variant "
                     f"{variant}, seed {v_seed}, backbone {backbone} {precision.label}{adapter_note}").replace("  ", " "),
            tags={"DPC_ENGINE": ac.ENGINE_ID, "DPC_MODEL": name_of, "DPC_SEED": str(v_seed),
                  "DPC_BACKBONE": backbone, "DPC_SYNTH_BATCH_SIZE": "1", "DPC_SYNTH_BATCH_INDEX": "0"},
            record={
                "task_type": "text2music",
                "engine": {k: identity.get(k) for k in ("engine", "version", "commit", "binaries", "server_args")},
                "models": identity.get("models"),
                "backbone": backbone,
                "adapters": used_adapters,
                "precision": precision.precision,
                "engine_choice": job.get("engine_choice"),
                "payloads": payloads,
                "seed": seed,
                "variant_seed": v_seed,
                "synth_batch_size": 1,
                "synth_batch_index": 0,
                "steps": sent["request"].get("num_inference_steps"),
                "cot": (sent["request"].get("options") or {}).get("cot"),
                "duration_cap_s": params.get("duration_s"),
                "request": sent["request"],
                "replay": {"payload": yue2_audiocpp_result_name(variant),
                           "sha256": "sha256:" + hashlib.sha256(replay_raw).hexdigest(),
                           "semantic_tokens_count": replay["semantic_frames"],
                           "semantic_truncated": replay["semantic_truncated"],
                           "abc_sha256": ("sha256:" + hashlib.sha256(abc.encode("utf-8")).hexdigest())
                           if abc else None},
            },
            take={"seed": v_seed, "synth_batch_size": 1, "synth_batch_index": 0, "payload": name,
                  "engine": ac.ENGINE_ID, "lm_seed": None},
            align_replay={"abc": abc, "semantic_tokens": tokens} if (abc or tokens) else None)

    # -- yue2.cpp: one /synth per variant, batch 1 ----------------------------------------

    async def _produce_yue2(self, job_id: str, params: Mapping[str, Any], seed: int, engine: Any,
                            engine_job: List[Optional[str]]) -> None:
        variants = int(params["variants"])
        backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
        await self._progress(job_id, 0.05)
        await self._check(job_id)
        await self._start_engine(job_id, js.ENGINE_YUE2, engine, backbone=backbone,
                                 adapters=params.get("adapters") or [])
        await self._progress(job_id, 0.1)
        out_dir = self.generated_root / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        identity = await asyncio.to_thread(lambda: engine.identity(backbone=backbone,
                                                                   adapters=params.get("adapters") or []))
        job_now = await self._get(job_id)
        req_title = job_request_title(job_now)
        slug = slug_of(req_title or params.get("style") or "")
        # A deliberately generous safety net, not an estimate: six seconds per audio second plus five
        # minutes, far above what the trial card measured, so it only ever catches a stuck engine. It is
        # independent of the ETA the queue shows (`job_schemas.yue2_wall_s`); do not tighten it to that.
        timeout_s = max(self.engine_job_timeout_s, float(params["duration_s"]) * 6 + 300)
        # A same-style job with lyrics hears its takes before it stores them (`similar.hear_takes`): every answer is
        # kept on disk until the last is made, then Whisper hears them on the job's card and each is stored.
        dress = self._song_dress.get(job_id)
        hear = getattr(dress, "hear_takes", None) if dress is not None else None
        kept: List[Tuple[int, Path, int, int, Dict[str, Any]]] = []
        try:
            for index in range(variants):
                await self._yue2_variant(job_id, params, out_dir, slug, index, variants, seed, engine, engine_job,
                                         identity, timeout_s, kept if hear is not None else None)
            if hear is not None and kept:
                await self._check(job_id)
                await hear(self, job_id, engine, [(v, mp, a, b) for v, mp, a, b, _ in kept])
                for variant, _mp, _a, _b, take_args in kept:
                    await self._check(job_id)
                    await self._yue2_take(**take_args)
                await song_jobs.record_heard(self, job_id)
        finally:
            for _v, mp, _a, _b, _args in kept:
                try:
                    mp.unlink()
                except OSError:
                    pass
        await self._check(job_id)
        await self._complete_generation(job_id)

    async def _yue2_variant(self, job_id: str, params: Mapping[str, Any], out_dir: Path, slug: str, index: int,
                            variants: int, seed: int, engine: Any, engine_job: List[Optional[str]],
                            identity: Dict[str, Any], timeout_s: float,
                            kept: Optional[List[Tuple[int, Path, int, int, Dict[str, Any]]]]) -> None:
        """One variant's `/synth` and its take; with `kept`, the answer stays on disk and the take's arguments are
        added to it, to be stored once every take is heard (`_produce_yue2`)."""
        variant = index + 1
        await self._check(job_id)
        name = yue2_request_name(variant)
        body = await self._call(self.store.read_payload, job_id, name)
        multipart = out_dir / f"synth.v{variant}.multipart.part"
        keep = False
        try:
            ctype, _ = await self._engine_job(job_id, engine, "/synth", body, engine_job, dest=multipart,
                                              timeout_s=timeout_s)
            await self._check(job_id)
            parts = await asyncio.to_thread(split_multipart_file, multipart, multipart_boundary(ctype))
            replays = [(h, s, e) for h, s, e in parts if "application/json" in h.lower()]
            audio = [(h, s, e) for h, s, e in parts if "audio/" in h.lower()]
            latents = [(h, s, e) for h, s, e in parts if "application/octet-stream" in h.lower()]
            if len(audio) != 1:
                raise _JobFailure(f"yue2.cpp returned {len(audio)} audio part(s) for one song at batch 1 "
                                  f"(variant {variant})")
            replay_raw = b""
            replay: Dict[str, Any] = {}
            if replays:
                replay_raw = await asyncio.to_thread(_read_range, multipart, replays[0][1], replays[0][2])
                try:
                    loaded = json.loads(replay_raw.decode("utf-8"))
                    replay = loaded if isinstance(loaded, dict) else {}
                except (ValueError, UnicodeDecodeError):
                    logger.warning("music: the replay request of variant %s of job %s is not JSON",
                                   variant, job_id)
                await self._call(self.store.write_payload, job_id, yue2_result_name(variant), replay_raw,
                                 endpoint="/synth")
            latent_sha = None
            if latents:
                latent_sha = await asyncio.to_thread(_range_sha256, multipart, latents[0][1], latents[0][2])
            job = await self._get(job_id)
            payloads = {p["name"]: p["sha256"] for p in (job or {}).get("payloads") or []}
            sent = json.loads(body.decode("utf-8"))
            take_args = dict(job_id=job_id, params=params, out_dir=out_dir, slug=slug, multipart=multipart,
                             start=audio[0][1], end=audio[0][2], variant=variant, seed=seed, sent=sent,
                             replay=replay, replay_raw=replay_raw, payloads=payloads, identity=identity,
                             latent_sha=latent_sha, engine_choice=(job or {}).get("engine_choice"),
                             title=take_title_of(job, variant, variants, "") or None,
                             requested_by=(job or {}).get("requested_by"), job_request=(job or {}).get("request"))
            if kept is not None:
                kept.append((variant, multipart, audio[0][1], audio[0][2], take_args))
                keep = True
            else:
                await self._yue2_take(**take_args)
        finally:
            if not keep:
                try:
                    multipart.unlink()
                except OSError:
                    pass
        await self._progress(job_id, round(0.1 + 0.9 * variant / variants, 4))

    async def _yue2_take(self, job_id: str, params: Mapping[str, Any], out_dir: Path, slug: str, multipart: Path,
                         start: int, end: int, variant: int, seed: int, sent: Mapping[str, Any],
                         replay: Mapping[str, Any], replay_raw: bytes, payloads: Dict[str, str],
                         identity: Dict[str, Any], latent_sha: Optional[str],
                         engine_choice: Optional[Mapping[str, Any]] = None,
                         title: Optional[str] = None,
                         requested_by: Optional[Mapping[str, Any]] = None,
                         job_request: Optional[Mapping[str, Any]] = None,
                         remote: Optional[Mapping[str, Any]] = None) -> None:
        # The engine's replay request carries the seeds it consumed; ours were explicit, so
        # they agree, but the record keeps what the engine says it used. `remote` is a take made on
        # another node (`remote_engine.remote_take_facts`): its device, backbone and the two facts it adds.
        v_seed = _int_or(replay.get("seed"), sent["seed"])
        v_lm_seed = _int_or(replay.get("lm_seed"), sent["lm_seed"])
        if (v_seed, v_lm_seed) != (sent["seed"], sent["lm_seed"]):
            logger.warning("music: yue2.cpp used seeds %s/%s for variant %s of job %s, not the sent %s/%s",
                           v_lm_seed, v_seed, variant, job_id, sent["lm_seed"], sent["seed"])
        tokens = str(replay.get("semantic_tokens") or "")
        abc = str(replay.get("abc") or "")
        version = identity.get("version") or ""
        backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
        if remote is not None:
            backbone = remote["backbone"]   # what the node says it ran: the licence is read from it
        adapters = identity.get("adapters") or []
        adapter_text = ", ".join(f"{a.get('name')} music {(a.get('music') or {}).get('scale')} "
                                 f"sound {(a.get('sound') or {}).get('scale')}" for a in adapters) or "none"
        def make_record(facts: Dict[str, Any]) -> Dict[str, Any]:
            if remote is not None:
                facts = {**facts, "device": remote["device"]}
            rec = prov.build_yue2_record(
                job_id=job_id, variant=variant, params=params, identity=identity, sent=sent, replay=replay,
                seed=seed, variant_seed=v_seed, lm_seed=v_lm_seed, backbone=backbone, payloads=payloads,
                engine_choice=engine_choice, requested_by=requested_by, job_request=job_request, **facts)
            if remote is not None:
                rec["computed_on"] = dict(remote["computed_on"])
                rec["asserted_by"] = dict(remote["asserted_by"])
            return rec

        await self._store_take(
            job_id, params, out_dir, slug, variant, multipart, start, end, latent_sha=latent_sha,
            provenance=make_record, title=title,
            artist="DPC (yue2.cpp)",
            comment=(f"Generated by DPC with yue2.cpp {version}; job {job_id}, variant {variant}, seed {v_seed}, "
                     f"lm_seed {v_lm_seed}, backbone {backbone}, adapters {adapter_text}, batch 1").replace("  ", " "),
            tags={"DPC_ENGINE": "yue2.cpp", "DPC_SEED": str(v_seed), "DPC_LM_SEED": str(v_lm_seed),
                  "DPC_BACKBONE": backbone, "DPC_SYNTH_BATCH_SIZE": "1", "DPC_SYNTH_BATCH_INDEX": "0"},
            record={
                "task_type": "text2music",
                "engine": {k: identity.get(k) for k in ("engine", "version", "commit", "binaries", "server_args")},
                "models": identity.get("models"),
                "backbone": backbone,
                "adapters": adapters,
                "engine_choice": engine_choice,
                "payloads": payloads,
                "seed": seed,
                "variant_seed": v_seed,
                "lm_seed": v_lm_seed,
                "lm_batch_size": 1,
                "synth_batch_size": 1,
                "synth_batch_index": 0,
                "batch_note": YUE2_BATCH_NOTE,
                "cot": sent.get("cot"),
                "steps": sent.get("steps"),
                "duration_cap_s": params.get("duration_s"),
                "replay": {"payload": yue2_result_name(variant) if replay_raw else None,
                           "sha256": ("sha256:" + hashlib.sha256(replay_raw).hexdigest()) if replay_raw else None,
                           "semantic_tokens_count": len([c for c in tokens.split(",") if c.strip()]),
                           "abc_sha256": ("sha256:" + hashlib.sha256(abc.encode("utf-8")).hexdigest()) if abc else None},
            },
            take={"seed": v_seed, "synth_batch_size": 1, "synth_batch_index": 0, "payload": yue2_request_name(variant),
                  "engine": identity.get("engine") or "yue2.cpp",
                  "lm_seed": v_lm_seed if 0 <= v_lm_seed <= js.LM_SEED_MAX else None},
            align_replay=replay or None)

    # -- another node's engine (ADR-054 S2): one typed call per variant --------------------------------

    async def _run_remote(self, job: dict) -> None:
        """A `generate_from_text` job whose yue2.cpp step runs on the node its `compute` names: no card
        of this node is asked for; each variant is one call (`RemoteMusicEngine.yue2_synth`), and its
        WAV becomes a take here like a local one, its record carrying `computed_on` and `asserted_by`."""
        from .remote_engine import RemoteCallFailed, remote_take_facts

        job_id, params = job["id"], job["params"]
        node_id = job["compute"]["node_id"]
        remote = self._remote_engine(node_id) if self._remote_engine is not None else None
        if remote is None:
            await self._refuse(job_id, "this DPC has no remote music provider, so a job on another node cannot run")
            return
        from .peer_calls import YUE2_SYNTH, call_params_of
        seed = params["seed"] if params.get("seed") is not None else int(self._draw_seed())
        # What every call of the job sends, kept before the run starts as a local job keeps its bodies.
        call = {"kind": YUE2_SYNTH, "node_id": node_id, "params": call_params_of(params), "seed": seed}
        try:
            await self._call(self.store.write_payload, job_id, REMOTE_CALL_PAYLOAD,
                             json.dumps(call, ensure_ascii=False).encode("utf-8"), endpoint=None)
            await self._change(self.store.start_job, job_id)
        except MusicJobError as exc:
            if await self._cancelled(job_id):
                return
            await self._refuse(job_id, exc.message)
            return
        self.current_engine = js.ENGINE_YUE2
        variants = int(params["variants"])
        out_dir = self.generated_root / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            await self._progress(job_id, 0.05)
            for variant in range(1, variants + 1):
                await self._check(job_id)
                part = out_dir / f"synth.v{variant}.remote.part"
                try:
                    answer = await self._remote_variant(job_id, node_id, remote, params, seed, variant, part,
                                                        job.get("requested_by"))
                    facts = remote_take_facts(node_id, answer["passport"])
                    sent, replay = facts["sent"], facts["replay"]
                    # The request the node ran and its replay, kept with the job as a local run keeps them.
                    replay_raw = json.dumps(replay, ensure_ascii=False).encode("utf-8") if replay else b""
                    if facts.get("engine") == ac.ENGINE_ID:
                        from types import SimpleNamespace
                        req_name = ace_music_request_name(variant)
                        await self._call(self.store.write_payload, job_id, req_name,
                                         json.dumps(sent, ensure_ascii=False).encode("utf-8"), endpoint="/v1/tasks/run")
                        if replay_raw:
                            await self._call(self.store.write_payload, job_id, yue2_audiocpp_result_name(variant),
                                             replay_raw, endpoint="/v1/tasks/run")
                        current = await self._get(job_id)
                        backbone = facts["backbone"]
                        prec_key = facts.get("precision") or ac.YUE2_DEFAULT_PRECISION
                        precs = ac.YUE2_PRECISIONS.get(backbone) or {}
                        prec_obj = precs.get(prec_key) or SimpleNamespace(precision=prec_key, label=prec_key.upper())
                        model_name = (facts["identity"].get("models") or {}).get("model", {}).get("name") or ac.YUE2_NAMES.get(backbone, backbone)
                        await self._audiocpp_yue2_take(
                            job_id=job_id, params=params, out_dir=out_dir,
                            slug=slug_of(job_request_title(current) or params.get("style") or ""),
                            variant=variant, variants=variants, seed=seed, sent=sent, replay=replay,
                            replay_raw=replay_raw, job=current or job, identity=facts["identity"],
                            precision=prec_obj, backbone=backbone, name=req_name, name_of=model_name,
                            version=str(facts["identity"].get("version") or ""), wav=part, size=part.stat().st_size,
                            remote=facts)
                    else:
                        await self._call(self.store.write_payload, job_id, yue2_request_name(variant),
                                         json.dumps(sent, ensure_ascii=False).encode("utf-8"), endpoint="/synth")
                        if replay_raw:
                            await self._call(self.store.write_payload, job_id, yue2_result_name(variant), replay_raw,
                                             endpoint="/synth")
                        current = await self._get(job_id)
                        payloads = {p["name"]: p["sha256"] for p in (current or {}).get("payloads") or []}
                        await self._yue2_take(job_id, params, out_dir, slug_of(job_request_title(current)
                                                                               or params.get("style") or ""),
                                              part, 0, part.stat().st_size, variant, seed, sent, replay, replay_raw,
                                              payloads, facts["identity"], facts["latent_sha256"],
                                              engine_choice=(current or {}).get("engine_choice"),
                                              title=take_title_of(current, variant, variants, "") or None,
                                              requested_by=(current or {}).get("requested_by"),
                                              job_request=(current or {}).get("request"), remote=facts)
                finally:
                    part.unlink(missing_ok=True)
                await self._progress(job_id, round(0.05 + 0.95 * variant / variants, 4))
            await self._check(job_id)
            await self._complete_generation(job_id)
        except _Cancelled:
            logger.info("music: job %s on %s cancelled", job_id, node_id)
        except (RemoteCallFailed, _JobFailure, MusicJobError) as exc:
            reason = exc.message if isinstance(exc, (RemoteCallFailed, MusicJobError)) else str(exc)
            logger.warning("music: job %s on %s failed: %s", job_id, node_id, reason)
            if not await self._cancelled(job_id):
                await self._fail(job_id, reason)

    async def _remote_variant(self, job_id: str, node_id: str, remote: Any, params: dict, seed: int,
                              variant: int, part: Path, requested_by: Any) -> Dict[str, Any]:
        """One variant's call; a busy refusal is tried again `REMOTE_BUSY_RETRIES` times,
        `remote_busy_pause_s` apart, the job's cancel read while it waits. Any other failure, and the
        last busy one, goes to the caller."""
        from .remote_engine import RemoteCallFailed

        for attempt in range(REMOTE_BUSY_RETRIES + 1):
            try:
                return await remote.yue2_synth(params, seed=seed, variant=variant, dest=part,
                                               check=lambda: self._check(job_id), requested_by=requested_by)
            except RemoteCallFailed as exc:
                if not exc.busy or attempt == REMOTE_BUSY_RETRIES:
                    raise
                logger.info("music: job %s variant %d on %s: %s; trying again in %g s (%d of %d)", job_id,
                            variant, node_id, exc.message, self.remote_busy_pause_s, attempt + 1,
                            REMOTE_BUSY_RETRIES)
                part.unlink(missing_ok=True)
                await self._running_reason(job_id, f"{exc.message}; trying again in {self.remote_busy_pause_s:g} s "
                                                   f"({attempt + 1} of {REMOTE_BUSY_RETRIES})")
                loop = asyncio.get_running_loop()
                until = loop.time() + self.remote_busy_pause_s
                while loop.time() < until:
                    await self._check(job_id)
                    await asyncio.sleep(min(1.0, max(0.0, until - loop.time())))
                await self._check(job_id)
                await self._running_reason(job_id, None)
        raise AssertionError("unreachable")

    # -- region edits: regenerate_region, fix_seam (acestep.cpp repaint), remove_region ---------------

    async def _run_edit(self, job: dict) -> None:
        """One edit job, from `queued` (module docstring, "Region edits"). A repaint runs on audio.cpp's ACE-Step
        when it can (`acestep_runs_on_audiocpp`, decided here and kept), else on acestep.cpp."""
        job_id, action = job["id"], job["action"]
        out_dir = self.generated_root / job_id
        control = out_dir / "control.wav.part"
        try:
            on_audiocpp = action in re_.REPAINT_ACTIONS and await self.acestep_runs_on_audiocpp(job)
            audiocpp = self.engines.find(ac.KEY) if on_audiocpp else None
            precision: Optional[Any] = None
            if on_audiocpp:
                # The precision is read once, here: the card's estimate, the bodies, the registration and the record
                # all name it, whatever the setting says by the time the card comes (as for a song).
                problem, precision = await asyncio.to_thread(
                    lambda: (audiocpp.ace_step_problem(), audiocpp.ace_step_precision()))
                if problem:
                    await self._refuse(job_id, problem)
                    return
            try:
                prepared = await self._edit_prepare(job, out_dir, control, on_audiocpp=on_audiocpp)
            except (_JobFailure, re_.EditError, MusicJobError, MusicEngineError) as exc:
                reason = exc.message if hasattr(exc, "message") else str(exc)
                logger.warning("music: edit job %s cannot run: %s", job_id, reason)
                if not await self._cancelled(job_id):
                    await self._refuse(job_id, reason)
                return
            if action == re_.REMOVE_REGION:
                await self._edit_on_its_own(job, prepared)
                return
            engine = audiocpp if on_audiocpp else self.engines.find(js.ENGINE_ACESTEP)
            if engine is None:
                await self._refuse(job_id, "acestep.cpp is not set up in this DPC; a repaint needs it")
                return
            shown = _CardWait(self, job_id, engine.card_lease)
            try:
                async with engine.in_use(f"music job {job_id}", wait_s=None, check=self._card_check(job_id),
                                         on_wait=shown, expected_s=None,
                                         **({"vram_mib": precision.vram_mib} if on_audiocpp else {})):
                    await shown.settled()
                    if on_audiocpp:
                        await self._edit_on_the_card_audiocpp(job, prepared, engine, precision)
                    else:
                        await self._edit_on_the_card(job, prepared, engine)
            except _Cancelled:
                await shown.settled()
                logger.info("music: edit job %s cancelled while it waited for the card", job_id)
            finally:
                engine.card_lease.release_when_empty("its job ended with no engine running", holds=engine.alive)
        finally:
            for p in (control, out_dir / "repaint.multipart.part"):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("music: could not remove %s", p, exc_info=True)

    async def _edit_prepare(self, job: dict, out_dir: Path, control: Path, *,
                            on_audiocpp: bool = False) -> Dict[str, Any]:
        """The base track, the control and the payloads, while the job is still `queued`. On audio.cpp a repaint's
        payloads are one `run.v<n>.request.json` per take (seed + i); on acestep.cpp the one `/synth` body."""
        job_id, action, params = job["id"], job["action"], job["params"]
        library = await self._library()
        try:
            entry = library.get_entry(job["track_id"])
        except Exception:
            raise _JobFailure(f"the track {job['track_id']} is no longer in the library")
        path = library.get_track_path(job["track_id"])
        if path is None or not Path(path).is_file():
            raise _JobFailure("the track's file is missing; relink or rescan it and propose the edit again")
        want = params.get("source_content_hash")
        if want and entry.get("content_hash") and entry["content_hash"] != want:
            raise _JobFailure("hash_mismatch: the track's file changed since the edit was proposed; propose it again")
        # The library's hash can lag the file (a rewrite it has not polled yet): the bytes are hashed again now,
        # by the library's own identity function, before anything is decoded.
        expected = want or entry.get("content_hash")
        if expected and hasattr(library, "content_hash_of"):
            try:
                now = await library.content_hash_of(Path(path))
            except OSError as exc:
                raise _JobFailure(f"the track's file cannot be read to check its hash: {exc}")
            if now != expected:
                raise _JobFailure("hash_mismatch: the track's file holds other audio than when the edit was proposed "
                                  "(its bytes were hashed again at run start); propose it again")
        out_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._decode_control, Path(path), control)
        pcm = await asyncio.to_thread(re_.read_pcm, control)
        if pcm.rate != re_.RATE or pcm.channels != re_.CHANNELS:
            raise _JobFailure(f"the control is {pcm.rate} Hz x {pcm.channels}, not {re_.RATE} Hz x {re_.CHANNELS}")
        control_sha = await asyncio.to_thread(_file_sha256, control)
        zones = re_.zones_of(job["region"], params)
        if action == re_.REMOVE_REGION and bool(params.get("cut_with_shift")):
            r0, r1 = re_.remove_frame_bounds(pcm.frames, pcm.rate, zones["intent"])
            if pcm.frames - (r1 - r0) < 2:
                raise re_.EditError("whole_track_removal: cut_with_shift cannot remove the entire track "
                                    "(no audio would remain)", "region")
        base_rec = await asyncio.to_thread(_base_record, Path(path))
        parent_take = await self._call(self.store.find_take_by_library_track, job["track_id"])
        parent = {"role": "base", "library_track_id": job["track_id"], "content_hash": entry.get("content_hash"),
                  "version_id": job["base_version_id"], "take_id": (parent_take or {}).get("id"),
                  "job_id": (parent_take or {}).get("job_id") or ((entry.get("source") or {}).get("lineage") or {}).get("job_id"),
                  "comment_id": job.get("comment_id"),
                  "licence_key": (entry.get("provenance") or {}).get("licence_key")}
        have = {p["name"] for p in job.get("payloads") or []}
        wrote = False
        if EDIT_PAYLOAD in have:
            try:
                body = await self._call(self.store.read_payload, job_id, EDIT_PAYLOAD)
                request = json.loads(body.decode("utf-8"))
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                raise MusicJobError("invalid_payload",
                                    f"invalid_payload: stored payload {EDIT_PAYLOAD!r} is unreadable: {exc}") from exc
            if not isinstance(request, dict):
                raise MusicJobError("invalid_payload",
                                    f"invalid_payload: stored payload {EDIT_PAYLOAD!r} must be a JSON object")
            if (request.get("control") or {}).get("sha256") != control_sha:
                raise _JobFailure("the track decodes to another control than the one recorded when the job was "
                                  "first prepared; propose the edit again")
        else:
            request = {
                "schema": EDIT_SCHEMA, "action": action, "region": dict(job["region"]),
                "zones": {k: {"t_start": v[0], "t_end": v[1]} for k, v in zones.items()},
                "crossfade_ms": params["crossfade_ms"], "cut_with_shift": bool(params.get("cut_with_shift")),
                "takes": params["takes"], "engine": params["engine"],
                "base": {k: parent[k] for k in ("library_track_id", "content_hash", "version_id", "take_id")},
                "control": {"format": re_.CONTROL_FORMAT, "frames": pcm.frames, "rate": pcm.rate,
                            "channels": pcm.channels, "sha256": control_sha},
            }
            if action in re_.REPAINT_ACTIONS:
                caption, cap_from = params.get("caption"), "params"
                if not caption:
                    caption, cap_from = base_rec.get("caption_sent") or base_rec.get("caption_chosen"), "the base's record"
                if not isinstance(caption, str) or not caption.strip():
                    raise _JobFailure("no style caption for the repaint: the track carries no DPC record of its style; "
                                      "propose the edit with params.caption (the track's style)")
                lyrics, lyr_from = params.get("lyrics"), "params"
                if lyrics is None:
                    if isinstance(base_rec.get("lyrics"), str):
                        lyrics, lyr_from = base_rec["lyrics"], "the base's record"
                    elif base_rec.get("instrumental") is True:
                        lyrics, lyr_from = INSTRUMENTAL_LYRICS, "the base's record (instrumental)"
                    elif self._lyrics_get is not None:
                        try:
                            text = _lines_text(await self._lyrics_get(job["track_id"]))
                        except Exception:
                            text = ""
                        if text:
                            lyrics, lyr_from = text, "the track's stored lyrics"
                if lyrics is None:
                    lyrics, lyr_from = "", "none: the track has no known lyrics"
                seed = params["seed"] if params.get("seed") is not None else int(self._draw_seed())
                window = re_.engine_window(zones["allowed"], pcm.frames, pcm.rate)
                request.update({"seed": seed, "caption": caption.strip(), "caption_from": cap_from,
                                "lyrics": lyrics, "lyrics_from": lyr_from, "engine_window": window.as_dict()})
                base_language = vocal_language.code_of(base_rec.get("vocal_language_sent"))
                # The base's own words again: the language it was sung with stays (a choice the text cannot show).
                same_words = lyrics != INSTRUMENTAL_LYRICS and lyrics == base_rec.get("lyrics")
                language = vocal_language_for(params, lyrics, base_language,
                                              recorded=base_language if same_words else None)
                if language:
                    request["vocal_language"] = language
            body = json.dumps(request, ensure_ascii=False).encode("utf-8")
            await self._call(self.store.write_payload, job_id, EDIT_PAYLOAD, body, endpoint=None)
            wrote = True
        if action in re_.REPAINT_ACTIONS and on_audiocpp:
            wrote = await self._edit_audiocpp_payloads(job, request, have) or wrote
        elif action in re_.REPAINT_ACTIONS:
            if SYNTH_PAYLOAD in have:
                if not await self._call(self.store.verify_payload, job_id, SYNTH_PAYLOAD):
                    raise MusicJobError("invalid_payload",
                                        f"invalid_payload: stored payload {SYNTH_PAYLOAD!r} is missing or corrupt")
                try:
                    raw_synth = await self._call(self.store.read_payload, job_id, SYNTH_PAYLOAD)
                    parsed_synth = json.loads(raw_synth.decode("utf-8"))
                except (OSError, ValueError, UnicodeDecodeError) as exc:
                    raise MusicJobError("invalid_payload",
                                        f"invalid_payload: stored payload {SYNTH_PAYLOAD!r} is unreadable: {exc}") from exc
                if not isinstance(parsed_synth, dict):
                    raise MusicJobError("invalid_payload",
                                        f"invalid_payload: stored payload {SYNTH_PAYLOAD!r} must be a JSON object")
            else:
                caption = request.get("caption")
                lyrics = request.get("lyrics")
                seed = request.get("seed")
                raw_window = request.get("engine_window")
                if (not isinstance(caption, str) or not caption.strip()
                        or not isinstance(lyrics, str)
                        or isinstance(seed, bool) or not isinstance(seed, int)
                        or not isinstance(raw_window, Mapping)):
                    raise MusicJobError("invalid_payload",
                                        f"invalid_payload: stored payload {EDIT_PAYLOAD!r} lacks repaint fields")
                try:
                    window = re_.EngineWindow.from_dict(raw_window)
                except (KeyError, TypeError, ValueError) as exc:
                    raise MusicJobError("invalid_payload",
                                        f"invalid_payload: stored payload {EDIT_PAYLOAD!r} has invalid engine_window: {exc}") from exc
                synth = re_.build_repaint_request(
                    caption=caption.strip(), lyrics=lyrics, window=window, seed=seed,
                    takes=params["takes"], inference_steps=js.FROM_TEXT_INFERENCE_STEPS,
                    synth_model=MODEL_FILES["dit"], vae=MODEL_FILES["vae"],
                    vocal_language=request.get("vocal_language"))
                await self._call(self.store.write_payload, job_id, SYNTH_PAYLOAD, synth, endpoint="/synth")
                wrote = True
        if wrote:
            self._emit(await self._get(job_id))
        return {"entry": entry, "path": Path(path), "control": control, "pcm": pcm, "control_sha": control_sha,
                "zones": zones, "request": request, "parent": parent,
                "source_peaks": await self._measure_source(control, job_id, "the control", control_sha)}

    async def _edit_audiocpp_payloads(self, job: dict, request: Mapping[str, Any], have: set) -> bool:
        """A repaint's `run.v<n>.request.json` for every take on audio.cpp (seed `seed + i`), written now or, when
        already on disk, verified and kept so a resumed job keeps its seeds; True when one was written. The fields come
        from the edit request, which holds what acestep.cpp's `/synth` body would (`_edit_prepare`)."""
        job_id, params = job["id"], job["params"]
        caption, lyrics, seed = request.get("caption"), request.get("lyrics"), request.get("seed")
        raw_window = request.get("engine_window")
        if (not isinstance(caption, str) or not caption.strip() or not isinstance(lyrics, str)
                or isinstance(seed, bool) or not isinstance(seed, int) or not isinstance(raw_window, Mapping)):
            raise MusicJobError("invalid_payload",
                                f"invalid_payload: stored payload {EDIT_PAYLOAD!r} lacks repaint fields")
        try:
            window = re_.EngineWindow.from_dict(raw_window)
        except (KeyError, TypeError, ValueError) as exc:
            raise MusicJobError("invalid_payload", f"invalid_payload: stored payload {EDIT_PAYLOAD!r} has invalid "
                                                   f"engine_window: {exc}") from exc
        wrote = False
        for index in range(int(params["takes"])):
            name = ace_music_request_name(index + 1)
            if name in have:
                if not await self._call(self.store.verify_payload, job_id, name):
                    raise MusicJobError("invalid_payload", f"invalid_payload: stored payload {name!r} is missing or corrupt")
                try:
                    stored = json.loads((await self._call(self.store.read_payload, job_id, name)).decode("utf-8"))
                    stored_seed = stored["request"]["seed"]
                except (OSError, ValueError, UnicodeDecodeError, KeyError, TypeError) as exc:
                    raise MusicJobError("invalid_payload",
                                        f"invalid_payload: stored payload {name!r} is unreadable: {exc}") from exc
                if isinstance(stored_seed, bool) or not isinstance(stored_seed, int):
                    raise MusicJobError("invalid_payload", f"invalid_payload: stored payload {name!r} has invalid seed")
                continue
            body = build_ace_step_repaint_body(caption=caption.strip(), lyrics=lyrics, window=window,
                                               seed=variant_seed(seed, index),
                                               vocal_language=request.get("vocal_language"))
            await self._call(self.store.write_payload, job_id, name, body, endpoint="/v1/tasks/run")
            wrote = True
        return wrote

    async def _edit_on_the_card_audiocpp(self, job: dict, prepared: Dict[str, Any], engine: Any,
                                         precision: Any) -> None:
        """regenerate_region / fix_seam on audio.cpp: the control as the run's source (a 48 kHz stereo WAV,
        `run_task(source=...)`), one `POST /v1/tasks/run` per take with route `repaint`, each answer spliced into the
        control as acestep.cpp's are (`region_edit.splice`). The server starts with the package registered at the
        precision the job captured, once its sha256 matches the pin."""
        from .capabilities import ace_step_model_entry
        job_id, params = job["id"], job["params"]
        if not await self._edit_start(job_id):
            return
        self.current_engine = ac.KEY
        out_dir = self.generated_root / job_id
        takes = int(params["takes"])
        try:
            await self._progress(job_id, 0.05)
            mismatch = await asyncio.to_thread(engine.package_pin_problem, ac.ACE_STEP_FAMILY, precision)
            if mismatch:
                raise MusicEngineError("not_installed", mismatch)
            await self._check(job_id)
            registration = engine.ace_step_registration(precision)
            await self._start_engine(job_id, ac.KEY, engine, models=[registration])
            identity = await asyncio.to_thread(engine.identity, packages={"model": registration.path})
            model = identity["models"]["model"]
            model.update({**ace_step_model_entry(model.get("file"), precision.precision),
                          "size_bytes": model.get("bytes")})
            await self._progress(job_id, 0.1)
            raw_window = prepared["request"].get("engine_window")
            window = re_.EngineWindow.from_dict(raw_window) if isinstance(raw_window, Mapping) else None
            # A safety net for a stuck server, not an estimate (as for a song).
            timeout_s = max(self.engine_job_timeout_s, prepared["pcm"].frames / prepared["pcm"].rate * 6 + 300)
            rejected: List[str] = []
            for index in range(takes):
                variant = index + 1
                await self._check(job_id)
                name = ace_music_request_name(variant)
                sent = json.loads((await self._call(self.store.read_payload, job_id, name)).decode("utf-8"))
                wav = out_dir / f"run.v{variant}.wav.part"
                try:
                    await self._engine_call(job_id, engine, engine.run_task(
                        sent["model"], sent["request"], source=prepared["control"], rate=ac.ACE_STEP_RATE,
                        channels=ac.ACE_STEP_CHANNELS, dest=wav, timeout_s=timeout_s))
                    if not wav.is_file():
                        raise MusicEngineError("engine_refused", f"audio.cpp's {ac.ACE_STEP_NAME} repaint answered no "
                                                                 f"audio (take {variant})")
                    await self._check(job_id)
                    try:
                        engine_pcm = await asyncio.to_thread(re_.read_pcm, wav)
                        result = await asyncio.to_thread(
                            re_.splice, prepared["pcm"], engine_pcm, prepared["zones"]["splice"],
                            params["crossfade_ms"], window=window, source_duration_s=params.get("source_duration_s"))
                    except re_.EditError as exc:
                        logger.warning("music: variant %s of edit job %s is not kept: %s", variant, job_id, exc.message)
                        rejected.append(f"variant {variant} rejected: {exc.message}")
                        continue
                    raw_sha = await asyncio.to_thread(_file_sha256, wav)
                    sent_request = sent["request"]
                    view = {"caption": sent_request["text"], "lyrics": sent_request["lyrics"],
                            "vocal_language": sent_request.get("language"),
                            "inference_steps": sent_request["num_inference_steps"],
                            "seed": prepared["request"]["seed"], "task_route": sent_request["task_route"],
                            "synth_model": registration.path.name}
                    await self._edit_take(
                        job, prepared, variant, result, rejected, identity=identity, request=view,
                        run={"payload": name, "seed": int(sent_request["seed"])},
                        engine_raw={"format": "wav", "bits": 16, "sha256": raw_sha, "frames": engine_pcm.frames})
                finally:
                    try:
                        wav.unlink()
                    except OSError:
                        pass
                await self._progress(job_id, round(0.1 + 0.9 * variant / takes, 4))
            await self._edit_finish(job_id, rejected)
        except _Cancelled:
            logger.info("music: edit job %s cancelled", job_id)
        except (_JobFailure, re_.EditError, MusicEngineError, MusicJobError) as exc:
            await self._edit_failed(job_id, exc)

    async def _edit_start(self, job_id: str) -> bool:
        try:
            await self._change(self.store.start_job, job_id)
        except MusicJobError:
            if await self._cancelled(job_id):
                return False
            raise
        return True

    async def _edit_on_its_own(self, job: dict, prepared: Dict[str, Any]) -> None:
        """remove_region: no engine, no card."""
        job_id = job["id"]
        if not await self._edit_start(job_id):
            return
        try:
            await self._progress(job_id, 0.3)
            params = job["params"]
            zones = prepared["zones"]
            result = re_.remove(prepared["pcm"], zones["intent"], params["crossfade_ms"],
                                cut_with_shift=bool(params.get("cut_with_shift")))
            await self._check(job_id)
            rejected: List[str] = []
            await self._edit_take(job, prepared, 1, result, rejected, identity={"engine": prov.EDIT_ENGINE_LOCAL})
            await self._edit_finish(job_id, rejected)
        except _Cancelled:
            logger.info("music: edit job %s cancelled", job_id)
        except (_JobFailure, re_.EditError, MusicEngineError, MusicJobError) as exc:
            await self._edit_failed(job_id, exc)

    async def _edit_on_the_card(self, job: dict, prepared: Dict[str, Any], engine: Any) -> None:
        """regenerate_region / fix_seam: one multipart `/synth` repaint with every take in its batch."""
        job_id, params = job["id"], job["params"]
        if not await self._edit_start(job_id):
            return
        self.current_engine = js.ENGINE_ACESTEP
        engine_job: List[Optional[str]] = [None]
        out_dir = self.generated_root / job_id
        multipart = out_dir / "repaint.multipart.part"
        try:
            await self._progress(job_id, 0.05)
            await self._start_engine(job_id, js.ENGINE_ACESTEP, engine)
            await self._progress(job_id, 0.1)
            synth_body = await self._call(self.store.read_payload, job_id, SYNTH_PAYLOAD)
            ctype, _ = await self._engine_job(job_id, engine, "/synth", synth_body, engine_job, dest=multipart,
                                              files=[("audio", prepared["control"], "audio/wav")])
            await self._check(job_id)
            parts = await asyncio.to_thread(split_multipart_file, multipart, multipart_boundary(ctype))
            audio = [(h, a, b) for h, a, b in parts if "audio/" in h.lower()]
            takes = int(params["takes"])
            if len(audio) != takes:
                raise _JobFailure(f"acestep.cpp returned {len(audio)} audio part(s) for a repaint of {takes} takes")
            await self._progress(job_id, 0.8)
            identity = await asyncio.to_thread(engine.identity)
            request = json.loads(synth_body.decode("utf-8"))
            raw_window = prepared["request"].get("engine_window")
            window = re_.EngineWindow.from_dict(raw_window) if isinstance(raw_window, Mapping) else None
            rejected: List[str] = []
            for index, (_h, a, b) in enumerate(audio):
                await self._check(job_id)
                variant = index + 1
                try:
                    engine_pcm = await asyncio.to_thread(re_.read_pcm, multipart, a, b)
                    result = await asyncio.to_thread(
                        re_.splice, prepared["pcm"], engine_pcm, prepared["zones"]["splice"],
                        params["crossfade_ms"], window=window, source_duration_s=params.get("source_duration_s"))
                except re_.EditError as exc:
                    logger.warning("music: variant %s of edit job %s is not kept: %s", variant, job_id, exc.message)
                    rejected.append(f"variant {variant} rejected: {exc.message}")
                    continue
                raw_sha = await asyncio.to_thread(_range_sha256, multipart, a, b)
                await self._edit_take(job, prepared, variant, result, rejected, identity=identity, request=request,
                                      batch=(takes, index), engine_raw={"format": re_.ENGINE_OUTPUT_FORMAT,
                                                                        "sha256": raw_sha,
                                                                        "frames": engine_pcm.frames})
                await self._progress(job_id, round(0.8 + 0.2 * variant / takes, 4))
            await self._edit_finish(job_id, rejected)
        except _Cancelled:
            if engine_job[0] is not None and engine.alive():
                await engine.cancel(engine_job[0])
            logger.info("music: edit job %s cancelled", job_id)
        except (_JobFailure, re_.EditError, MusicEngineError, MusicJobError) as exc:
            await self._edit_failed(job_id, exc)

    async def _edit_failed(self, job_id: str, exc: Exception) -> None:
        reason = exc.message if hasattr(exc, "message") else str(exc)
        logger.warning("music: edit job %s failed: %s", job_id, reason)
        if not await self._cancelled(job_id):
            await self._fail(job_id, reason)

    async def _edit_finish(self, job_id: str, rejected: List[str]) -> None:
        await self._check(job_id)
        job = await self._get(job_id)
        if not (job or {}).get("take_ids"):
            raise _JobFailure("no take is usable: " + ("; ".join(rejected) or "none was made"))
        await self._change(self.store.finish_job, job_id, "; ".join(rejected) or None)

    async def _edit_take(self, job: dict, prepared: Dict[str, Any], variant: int, result: "re_.SpliceResult",
                         rejected: List[str], *, identity: Dict[str, Any], request: Optional[Dict[str, Any]] = None,
                         batch: Optional[Tuple[int, int]] = None, engine_raw: Optional[Dict[str, Any]] = None,
                         run: Optional[Mapping[str, Any]] = None) -> None:
        """One edit take: the spliced samples to a 24-bit WAV, the seam numbers, then the shared take path. A take
        made by its own run on audio.cpp passes `run` (`{payload, seed}`: its body and its seed, `seed + i`) instead of
        a batch: it is a batch of one."""
        job_id, action, params = job["id"], job["action"], job["params"]
        pcm, zones, entry = prepared["pcm"], prepared["zones"], prepared["entry"]
        out_dir = self.generated_root / job_id
        spliced = out_dir / f"take_v{variant}.splice.part"
        cut = bool(params.get("cut_with_shift"))
        expected = pcm.frames - ((result.splice_frames[1] - result.splice_frames[0]) if cut else 0)
        if expected <= 0 or result.frames <= 0:
            raise _JobFailure("whole_track_removal: cut_with_shift cannot remove the entire track "
                              "(no audio would remain)")
        try:
            frames = await asyncio.to_thread(re_.write_wav_s24, spliced, result.pieces, rate=pcm.rate,
                                             channels=pcm.channels)
            if frames != expected or result.frames != expected:
                rejected.append(f"variant {variant} rejected: length_mismatch ({frames} frames, the control "
                                f"{'minus the cut ' if cut else ''}is {expected})")
                logger.warning("music: %s (job %s)", rejected[-1], job_id)
                return
            window = None
            if request is not None and isinstance(prepared["request"].get("engine_window"), Mapping):
                window = re_.EngineWindow.from_dict(prepared["request"]["engine_window"])
            seams = await asyncio.to_thread(re_.seams_entry, action, result, pcm.rate,
                                            crossfade_ms=params["crossfade_ms"], window=window)
            control_s = round(expected / pcm.rate, 6)
            effective_zone = (
                zones["intent"] if action == re_.REMOVE_REGION
                else re_.effective_splice(zones["splice"], pcm.frames, pcm.rate, window=window,
                                          source_duration_s=params.get("source_duration_s"))
            )
            zone = None if cut else effective_zone
            qa_override = {"requested_s": control_s, "length_mode": LENGTH_SAME,
                           "edit": {"action": action, "zone": zone, "expects_silence": action == re_.REMOVE_REGION,
                                    "seams": seams}}
            if prepared.get("source_peaks") is not None:
                qa_override["source"] = {"relation": QA_EDIT, "peaks": prepared["source_peaks"]}
            job_now = await self._get(job_id)
            source_job = job_now or job
            base_title = " ".join(str(entry.get("title") or "track").split())[:60]
            words = re_.region_words(action, job["region"])
            req_title = job_request_title(source_job)
            title = take_title_of(source_job, variant, int(params.get("takes") or 1), f"{base_title} ({words}, v{variant})")
            slug = slug_of(req_title or f"{base_title}-{action}")
            seed = (request or {}).get("seed")
            edit_zones = {**zones, "splice": effective_zone} if action in re_.REPAINT_ACTIONS else zones
            edit_rec = {
                "action": action, "region": dict(job["region"]),
                "zones": {k: {"t_start": v[0], "t_end": v[1]} for k, v in edit_zones.items()},
                "engine_window": prepared["request"].get("engine_window"),
                "crossfade_ms": params["crossfade_ms"], "cut_with_shift": cut,
                "seams": [s.as_dict(pcm.rate) for s in result.seams], "notes": list(result.notes),
                "coherence_linear_min": re_.COHERENCE_LINEAR_MIN,
                "control": dict(prepared["request"]["control"]),
                "caption_from": prepared["request"].get("caption_from"),
                "lyrics_from": prepared["request"].get("lyrics_from"),
                "engine_raw_output": engine_raw,
                "length_rule": ("cut with shift: control minus the region (decision 27)" if cut
                                else "the control's length (decision 23)"),
            }
            payloads = {p["name"]: p["sha256"] for p in source_job.get("payloads") or []}

            def make_record(facts: Dict[str, Any]) -> Dict[str, Any]:
                return prov.build_edit_record(
                    job_id=job_id, variant=variant, action=action,
                    task_type="repaint" if action in re_.REPAINT_ACTIONS else action,
                    identity=identity, parent=prepared["parent"], edit=edit_rec, duration_requested_s=control_s,
                    request=request, seed=seed, batch_size=1 if run else (batch[0] if batch else None),
                    batch_index=0 if run else (batch[1] if batch else None), payloads=payloads,
                    variant_seed=int(run["seed"]) if run else None,
                    requested_by=source_job.get("requested_by"), job_request=source_job.get("request"),
                    **{k: facts[k] for k in ("created_at", "duration_received_s", "loudness", "device",
                                             "engine_output", "postprocess", "output")})

            after = None
            if cut and self._lyrics_get is not None and self._lyrics_save is not None:
                after = self._retime_lyrics_after(job["track_id"], zones["intent"])
            elif cut:
                after = _lyrics_not_retimed
            await self._store_take(
                job_id, {"style": request.get("caption") if request else base_title, "duration_s": control_s},
                out_dir, slug, variant, spliced, 0, spliced.stat().st_size, latent_sha=None,
                provenance=make_record, artist="DPC (region edit)",
                comment=(f"Region edit by DPC ({words}) of library track {job['track_id']}; job {job_id}, "
                         f"variant {variant}" + (f", seed {seed}" if seed is not None else "")),
                tags={"DPC_EDIT_ACTION": action, "DPC_EDIT_OF": str(entry.get("content_hash") or ""),
                      "DPC_EDIT_REGION": f"{job['region']['t_start']}-{job['region']['t_end']}",
                      **({"DPC_SEED": str(seed)} if seed is not None else {})},
                record={"task_type": "repaint" if action in re_.REPAINT_ACTIONS else action,
                        "relation": "region_edit", "parent": prepared["parent"], "edit": edit_rec,
                        "payloads": payloads, "seed": seed},
                take={"seed": (int(run["seed"]) if run else variant_seed(seed, batch[1])
                               if seed is not None and batch else None),
                      "synth_batch_size": 1 if run else (batch[0] if batch else None),
                      "synth_batch_index": 0 if run else (batch[1] if batch else None),
                      "payload": (run["payload"] if run else SYNTH_PAYLOAD if request is not None else EDIT_PAYLOAD),
                      "engine": identity.get("engine") or prov.EDIT_ENGINE_LOCAL,
                      "duration_requested_s": control_s},
                title=title,
                lineage={"relation": "region_edit", "variant": variant, "action": action,
                         "base_track_id": job["track_id"], "region": dict(job["region"])},
                qa_override=qa_override, after_register=after)
        finally:
            try:
                spliced.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("music: could not remove %s", spliced, exc_info=True)

    # -- vocal separation (Mel-Band RoFormer: audio.cpp, else the isolated Python worker) ----------

    def _audiocpp_for_separation(self) -> Tuple[Optional[Any], str]:
        """`(the audio.cpp engine, "")` when `separate_vocals` runs on it (ADR-058), else `(None, why not)`:
        `capabilities.audiocpp_separation_problem`, the answer the capability report gives (`[music]
        vocal_separator_device` cpu keeps it off audio.cpp). Blocking (a few `stat`s)."""
        from .capabilities import audiocpp_separation_problem
        engine = self.engines.find(ac.KEY)
        problem = audiocpp_separation_problem(engine, self._vocal_separator)
        return (engine, "") if problem is None else (None, problem)

    def _separation_engine_and_precision(self) -> Tuple[Optional[Any], str, Optional[Any]]:
        """`_audiocpp_for_separation` and, on audio.cpp, the Mel-Band RoFormer precision chosen now. Blocking."""
        engine, why = self._audiocpp_for_separation()
        return engine, why, (engine.mel_band_roformer_precision() if engine is not None else None)

    async def _run_separate_vocals(self, job: dict) -> None:
        """Two takes, the vocal and the accompaniment, from one library track. On audio.cpp when it can
        run it (the binary and the Mel-Band RoFormer package are here, and `[music] vocal_separator_device`
        is not cpu), under its lease `music:audiocpp`; else on the Python venv as before (its lease, its
        `device`), the reason logged. The venv path is removed by
        THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM."""
        from .capabilities import SEPARATION_ON_CPU, SEPARATION_ON_CPU_WITHOUT_VENV
        job_id, params = job["id"], job["params"]
        sep = self._vocal_separator
        # The precision is read once, with the engine: the payload, the card's estimate and the run name it.
        audiocpp, not_on_audiocpp, precision = await asyncio.to_thread(self._separation_engine_and_precision)
        if audiocpp is None:
            if sep is None:
                await self._refuse(job_id, f"vocal separator is not set up in this DPC; and {not_on_audiocpp}")
                return
            problem = await asyncio.to_thread(sep.installed_problem)
            if problem:
                await self._refuse(job_id, SEPARATION_ON_CPU_WITHOUT_VENV if not_on_audiocpp == SEPARATION_ON_CPU
                                   else f"{problem}; and {not_on_audiocpp}")
                return
            logger.info("music: separate_vocals job %s runs on the Python venv: %s", job_id, not_on_audiocpp)

        library = await self._library()
        try:
            entry = library.get_entry(job["track_id"])
        except Exception:
            await self._refuse(job_id, f"the track {job['track_id']} is no longer in the library")
            return
        if (entry.get("source") or {}).get("kind") == "web":
            await self._refuse(job_id, "a web track's file cannot be separated (no local audio file)")
            return
        path = library.get_track_path(job["track_id"])
        if path is None or not Path(path).is_file():
            await self._refuse(job_id, "the track's file is missing; relink or rescan it and propose again")
            return
        want = params.get("source_content_hash")
        if want and entry.get("content_hash") and entry["content_hash"] != want:
            await self._refuse(job_id, "hash_mismatch: the track's file changed since the job was proposed")
            return
        expected_hash = want or entry.get("content_hash")
        if expected_hash and hasattr(library, "content_hash_of"):
            try:
                actual_hash = await library.content_hash_of(Path(path))
            except OSError as exc:
                await self._refuse(job_id, f"the track's file cannot be read to check its hash: {exc}")
                return
            if actual_hash != expected_hash:
                await self._refuse(job_id, "hash_mismatch: the track's file holds other audio than when proposed")
                return

        if not any(p["name"] == SEPARATION_PAYLOAD for p in job.get("payloads") or []):
            if audiocpp is not None:
                payload_obj = {
                    "source_track_id": job["track_id"],
                    "engine": ac.ENGINE_ID,
                    "model": precision.package.name,
                    "family": ac.MEL_BAND_ROFORMER_FAMILY,
                    "task": ac.MEL_BAND_ROFORMER_TASK,
                    "input": {"sample_rate": ac.MEL_BAND_ROFORMER_RATE, "channels": ac.MEL_BAND_ROFORMER_CHANNELS},
                }
            else:
                payload_obj = {
                    "source_track_id": job["track_id"],
                    "model": vs.MODEL_FILENAME,
                    "device": sep.config.device,
                }
            payload_bytes = json.dumps(payload_obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
            await self._call(self.store.write_payload, job_id, SEPARATION_PAYLOAD, payload_bytes, endpoint=None)
            self._emit(await self._get(job_id))

        parent_take = await self._call(self.store.find_take_by_library_track, job["track_id"])
        parent = {
            "library_track_id": job["track_id"],
            "content_hash": entry.get("content_hash"),
            "parent_file_sha256": entry.get("content_hash"),
            "version_id": job.get("base_version_id"),
            "take_id": (parent_take or {}).get("id"),
            "job_id": (parent_take or {}).get("job_id") or ((entry.get("source") or {}).get("lineage") or {}).get("job_id"),
            "licence_key": (entry.get("provenance") or {}).get("licence_key"),
        }

        out_dir = self.generated_root / job_id
        work_dir = out_dir / "stems.part"
        if audiocpp is not None:
            # audio.cpp's lease, not the venv's: the server runs on the card (`vocal_separator_device` cpu keeps
            # the job off audio.cpp, `_audiocpp_for_separation`).
            lease, uses_card = audiocpp.card_lease, True
        else:
            lease, uses_card = sep.card_lease, sep.uses_gpu()
        shown = _CardWait(self, job_id, lease) if uses_card else None
        if audiocpp is not None:
            use = audiocpp.in_use(f"music job {job_id}", wait_s=None, check=self._card_check(job_id), on_wait=shown,
                                  expected_s=vs.EXPECTED_DURATION_S,
                                  vram_mib=precision.vram_mib)
        else:
            use = sep.in_use(f"music job {job_id}", wait_s=None, check=self._card_check(job_id), on_wait=shown,
                             expected_s=vs.EXPECTED_DURATION_S)
        try:
            async with use:
                if shown is not None:
                    await shown.settled()
                if not await self._edit_start(job_id):
                    return
                self.current_engine = ac.KEY if audiocpp is not None else vs.ENGINE_ID
                try:
                    await self._progress(job_id, 0.1)
                    if audiocpp is not None:
                        vocal_wav, accompaniment_wav, identity = await self._separate_on_audiocpp(
                            job_id, audiocpp, Path(path), work_dir, precision)
                    else:
                        res = await sep.separate(Path(path), work_dir, check=lambda: self._check(job_id))
                        vocal_wav, accompaniment_wav = res.vocal_wav, res.accompaniment_wav
                        identity = {
                            "engine": vs.ENGINE_ID,
                            "version": res.engine_version,
                            "server_args": {"device": res.device_used},
                            "models": {
                                "separator": {
                                    "file": res.model_file,
                                    "sha256": res.model_sha256,
                                    "bytes": res.model_bytes,
                                    "size_bytes": res.model_bytes,
                                    "source_url": vs.MODEL_SOURCE_URL,
                                    "licence_url": vs.MODEL_LICENCE_URL,
                                    "licence": vs.MODEL_LICENCE,
                                },
                            },
                            "build_note": "isolated Python venv (audio-separator + PyTorch), no C++ build.json",
                        }
                    await self._progress(job_id, 0.7)

                    source_job = await self._get(job_id) or job
                    payloads = {p["name"]: p["sha256"] for p in source_job.get("payloads") or []}
                    base_title = " ".join(str(entry.get("title") or params.get("source_title") or "track").split())[:60]
                    src_dur = params.get("source_duration_s") or entry.get("duration_s")
                    slug = slug_of(f"{base_title}-stems")
                    qa_override = (
                        {"requested_s": float(src_dur), "length_mode": LENGTH_SAME}
                        if isinstance(src_dur, (int, float)) and not isinstance(src_dur, bool) and src_dur > 0
                        else None
                    )
                    stems = (
                        (1, js.STEM_VOCAL, vocal_wav),
                        (2, js.STEM_ACCOMPANIMENT, accompaniment_wav),
                    )
                    for variant, stem_name, wav_path in stems:
                        await self._check(job_id)

                        def make_record(facts: Dict[str, Any], *, _v: int = variant, _s: str = stem_name) -> Dict[str, Any]:
                            return prov.build_vocal_separation_record(
                                job_id=job_id,
                                variant=_v,
                                stem=_s,
                                identity=identity,
                                parent=parent,
                                payloads=payloads,
                                requested_by=source_job.get("requested_by"),
                                job_request=source_job.get("request"),
                                **{
                                    k: facts[k]
                                    for k in (
                                        "created_at",
                                        "duration_received_s",
                                        "loudness",
                                        "device",
                                        "engine_output",
                                        "postprocess",
                                        "output",
                                    )
                                },
                            )

                        take_title = f"{base_title} ({stem_name})"
                        await self._store_take(
                            job_id,
                            {"style": base_title, "duration_s": src_dur},
                            out_dir,
                            slug,
                            variant,
                            wav_path,
                            0,
                            wav_path.stat().st_size,
                            latent_sha=None,
                            provenance=make_record,
                            artist="DPC (vocal separation)",
                            comment=f"Vocal separation ({stem_name}) of library track {job['track_id']}; job {job_id}",
                            tags={
                                "DPC_STEM": stem_name,
                                "DPC_DERIVED_FROM": str(entry.get("content_hash") or ""),
                            },
                            record={
                                "task_type": "separate_vocals",
                                "relation": "vocal_separation",
                                "stem": stem_name,
                                "parent": parent,
                                "payloads": payloads,
                            },
                            take={
                                "seed": None,
                                "synth_batch_size": None,
                                "synth_batch_index": None,
                                "payload": SEPARATION_PAYLOAD,
                                "engine": identity["engine"],
                                "duration_requested_s": src_dur,
                                "stem": stem_name,
                            },
                            title=take_title,
                            lineage={
                                "relation": "vocal_separation",
                                "variant": variant,
                                "stem": stem_name,
                                "source_track_id": job["track_id"],
                            },
                            qa_override=qa_override,
                        )
                        await self._progress(job_id, 0.7 + 0.15 * variant)
                    await self._check(job_id)
                    await self._change(self.store.finish_job, job_id, None)
                except _Cancelled:
                    logger.info("music: separate_vocals job %s cancelled", job_id)
                except (_JobFailure, MusicEngineError, MusicJobError) as exc:
                    reason = exc.message if hasattr(exc, "message") else str(exc)
                    logger.warning("music: separate_vocals job %s failed: %s", job_id, reason)
                    if not await self._cancelled(job_id):
                        await self._fail(job_id, reason)
        except _Cancelled:
            if shown is not None:
                await shown.settled()
            logger.info("music: separate_vocals job %s cancelled while waiting for the card", job_id)
        finally:
            if shown is not None:
                await shown.settled()
            if audiocpp is not None:
                # A grant with nothing on the card (the job ended before the server came up) goes back; a running
                # server keeps it until a contender's yield unloads and stops it (`AudioCppServer._yield_card`).
                audiocpp.card_lease.release_when_empty("its job ended with no engine running", holds=audiocpp.alive)
            if work_dir.exists():
                await asyncio.to_thread(shutil.rmtree, work_dir, True)

    async def _separate_on_audiocpp(self, job_id: str, engine: Any, source: Path, work_dir: Path,
                                    precision: Optional[Any] = None) -> Tuple[Path, Path, Dict[str, Any]]:
        """Mel-Band RoFormer on audio.cpp, inside the job's use of its lease: once the package at the precision
        the job captured (`precision`, else read now) matches its pin, start the server with it registered
        (family `mel_band_roformer`, task `sep`; the other music engines let go of the card first,
        `_start_engine`), run it, which loads it, on the source converted to a 44.1 kHz stereo WAV (ADR-058:
        WAV only, at the model's rate), and write the named outputs `vocals` and `instrumental` into
        `work_dir`. `(vocals.wav, instrumental.wav, identity)`. The person's cancel is read while the run
        waits; it drops the request and stops the server (`_engine_call`)."""
        precision = precision or engine.mel_band_roformer_precision()
        mismatch = await asyncio.to_thread(engine.package_pin_problem, ac.MEL_BAND_ROFORMER_FAMILY, precision)
        if mismatch:
            raise MusicEngineError("not_installed", mismatch)
        await self._check(job_id)
        registration = engine.mel_band_roformer_registration(precision)
        await self._start_engine(job_id, ac.KEY, engine, models=[registration])
        package = registration.path
        identity = await asyncio.to_thread(engine.identity, packages={"separator": package})
        identity["models"]["separator"].update({
            "name": ac.MEL_BAND_ROFORMER_NAME, "size_bytes": identity["models"]["separator"].get("bytes"),
            "source_url": ac.package_source_url(ac.MEL_BAND_ROFORMER_FAMILY, precision.precision),
            "licence_url": ac.package_licence_url(ac.MEL_BAND_ROFORMER_FAMILY),
            "licence": ac.MEL_BAND_ROFORMER_LICENCE})
        await self._check(job_id)
        await asyncio.to_thread(work_dir.mkdir, parents=True, exist_ok=True)
        result = await self._engine_call(job_id, engine, engine.run_task(
            ac.MEL_BAND_ROFORMER_MODEL_ID, {}, source=source, rate=ac.MEL_BAND_ROFORMER_RATE,
            channels=ac.MEL_BAND_ROFORMER_CHANNELS, named_dir=work_dir))
        outputs = {str(item.get("id")): item for item in result.get("named_audio_outputs") or []
                   if isinstance(item, dict)}
        found = []
        for name in (ac.MEL_BAND_ROFORMER_VOCALS, ac.MEL_BAND_ROFORMER_INSTRUMENTAL):
            item = outputs.get(name) or {}
            wav = Path(item["audio_file"]) if isinstance(item.get("audio_file"), str) else None
            if wav is None or not wav.is_file():
                raise MusicEngineError("engine_refused", f"audio.cpp's separation answered no {name!r} output "
                                                         f"(outputs: {', '.join(sorted(outputs)) or 'none'})")
            found.append(wav)
        return found[0], found[1], identity

    def _retime_lyrics_after(self, base_track_id: str, region_s: Tuple[float, float]):
        """The hook that gives a cut-with-shift take the base's lyrics re-timed (decision 27)."""
        async def hook(library_id: Optional[str]) -> Dict[str, Any]:
            if not library_id:
                return {"lyrics_retimed": {"saved": False, "reason": "the take has no library entry"}}
            answer = await self._lyrics_get(base_track_id)
            lyrics = answer if isinstance(answer, Mapping) else None
            lines = list((lyrics or {}).get("lines") or [])
            if not lines:
                return {"lyrics_retimed": {"saved": False, "reason": "the edited track has no stored lyrics"}}
            moved = re_.retime_lines(lines, region_s)
            from .lyrics import format_lrc
            try:
                await self._lyrics_save(library_id, format_lrc({**lyrics, "lines": moved}))
            except Exception as exc:
                logger.warning("music: the re-timed lyrics of %s were not saved: %s", library_id, exc)
                return {"lyrics_retimed": {"saved": False, "reason": f"saving the re-timed lyrics failed: {exc}"}}
            return {"lyrics_retimed": {"saved": True, "lines_before": len(lines), "lines_after": len(moved),
                                       "cut_s": [region_s[0], region_s[1]]}}
        return hook

    def _clear_deferred_align(self, job_id: str) -> None:
        self._pending_align.pop(job_id, None)

    def _card_listener_fn(self) -> None:
        """Schedule idle-align drain on the runner loop when a card lease changes."""
        if self._stopping or not self._idle_align:
            return
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is loop:
            loop.call_soon(self._drain_idle_align)
        else:
            try:
                loop.call_soon_threadsafe(self._drain_idle_align)
            except RuntimeError:
                pass

    def _ensure_card_listener(self) -> None:
        if self._card_listener is not None:
            return
        from ..managers import card_lease

        self._card_listener = self._card_listener_fn
        card_lease.add_change_listener(self._card_listener)

    def _remove_card_listener(self) -> None:
        listener, self._card_listener = self._card_listener, None
        if listener is not None:
            from ..managers import card_lease

            card_lease.remove_change_listener(listener)

    async def _check_auto_align_needs_card(self) -> bool:
        """True when background auto-align requires the GPU card lease."""
        probe = self._auto_align_needs_card
        if probe is None and self._auto_align is not None:
            probe = getattr(getattr(self._auto_align, "__self__", None), "_music_auto_align_needs_card", None)
        if not callable(probe):
            return False
        try:
            if inspect.iscoroutinefunction(probe):
                return bool(await probe())
            res = await asyncio.to_thread(probe)
            if inspect.isawaitable(res):
                return bool(await res)
            return bool(res)
        except Exception:
            logger.debug("music: checking whether auto-align needs the card failed", exc_info=True)
            return False

    def _card_and_engines_idle(self) -> bool:
        """True when no supervised music engine is alive and the card lease has no holders or waiters."""
        from ..managers import card_lease

        if any(e.alive() for _k, e in self.engines.items()):
            return False
        snap = card_lease.queue_snapshot()
        return bool(snap.get("free")) and not snap.get("waiters")

    def _park_idle_align(self, job_id: str, pending: List[Dict[str, Any]]) -> None:
        """Park vocal takes until the warm engine idle-stops and frees the card lease."""
        if self._stopping or not pending:
            return
        self._loop = asyncio.get_running_loop()
        self._ensure_card_listener()
        for existing_id, existing_items in self._idle_align:
            if existing_id == job_id:
                existing_items.extend(pending)
                return
        self._idle_align.append((job_id, list(pending)))
        if len(self._idle_align) > MAX_IDLE_ALIGN_JOBS:
            del self._idle_align[: len(self._idle_align) - MAX_IDLE_ALIGN_JOBS]

    def _spawn_background_align(self, job_id: str, pending: List[Dict[str, Any]]) -> None:
        if self._stopping or self._auto_align is None or not pending:
            return
        task = asyncio.get_running_loop().create_task(self._run_background_align(job_id, pending))
        self._bg_align_tasks.add(task)
        task.add_done_callback(self._bg_align_tasks.discard)

    def _drain_idle_align(self) -> None:
        """Start parked background auto-alignment once engines have stopped and the card is free."""
        if self._stopping or self._auto_align is None or not self._idle_align:
            return
        if self.current_job_id is not None or not self._card_and_engines_idle():
            return
        items = list(self._idle_align)
        self._idle_align.clear()
        for job_id, pending in items:
            self._spawn_background_align(job_id, pending)

    @staticmethod
    def _auto_align_accepts_job_id(fn: Any) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        if "job_id" in params:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    async def _complete_generation(self, job_id: str) -> None:
        """Move `job_id` to `review` immediately once takes are stored (never blocked on auto-align)."""
        await self._change(self.store.finish_job, job_id)

    async def _align_in_the_jobs_use(self, job_id: str, engine: Any) -> None:
        """Align this job's takes, and the parked ones, while the card is still the job's: called inside
        its `in_use`, after `_complete_generation`. Never fails the job; a take not aligned here stays
        pending or parked."""
        own = self._pending_align.get(job_id) or []
        if self._auto_align is None or self._stopping or not (own or self._idle_align):
            return
        try:
            job = await self._get(job_id)
            if job is None or job["state"] != js.REVIEW or not await self._check_auto_align_needs_card():
                return
            if await self._the_next_job_will_align(job_id):
                return
            lease = engine.card_lease
            if self._stopping or not lease.granted:
                return
            from ..managers import card_lease

            self.aligning_engine = engine.KEY
            await engine.stop("swap", keep_the_card=True)
            if engine.alive():
                return
            with card_lease.ask_beside(lease):
                # A task of its own, so `stop()` can bound its wait for a transcription's thread.
                task = asyncio.get_running_loop().create_task(
                    self._align_in_turn([(job_id, own), *self._idle_align]))
                self._bg_align_tasks.add(task)
                task.add_done_callback(self._bg_align_tasks.discard)
                try:
                    await asyncio.wait([task])
                except asyncio.CancelledError:
                    task.cancel()
                    raise
            if not task.cancelled():
                task.result()
        except Exception:
            logger.warning("music: auto-align on the card of job %s failed", job_id, exc_info=True)
        finally:
            self.aligning_engine = None
            self._idle_align = [(jid, items) for jid, items in self._idle_align if items]

    async def _transcribe_in_the_jobs_use(self, job_id: str, engine: Any, paths: List[Path],
                                          language: Optional[str] = None) -> Optional[List[Any]]:
        """DPC's local Whisper (`transcribe`) on each of `paths`, while the card is still the job's: when Whisper asks
        for the card, the engine is stopped with the grant kept and Whisper is granted beside it
        (`card_lease.ask_beside`), as `_align_in_the_jobs_use` does, and the next `_start_engine` loads the engine
        again. One answer per path, the result or the exception it raised; None when this runner has no Whisper. A
        cancel between files stops it."""
        if self._transcribe is None:
            return None
        probe = self._transcribe_needs_card
        needs = False
        if callable(probe):
            try:
                res = await asyncio.to_thread(probe)
                needs = bool(await res) if inspect.isawaitable(res) else bool(res)
            except Exception:
                logger.debug("music: checking whether Whisper needs the card failed", exc_info=True)
                needs = True
        from ..managers import card_lease

        lease = getattr(engine, "card_lease", None)
        out: List[Any] = []
        try:
            beside = contextlib.nullcontext()
            if needs and lease is not None:
                self.aligning_engine = engine.KEY
                if engine.alive():
                    await engine.stop("swap", keep_the_card=True)
                if engine.alive():
                    failure = MusicEngineError("engine_busy", f"{engine.DISPLAY} did not stop for Whisper")
                    return [failure for _ in paths]
                if lease.granted:
                    beside = card_lease.ask_beside(lease)
            with beside:
                for path in paths:
                    await self._check(job_id)
                    try:
                        out.append(await self._transcribe(path, language))
                    except (asyncio.CancelledError, _Cancelled):
                        raise
                    except Exception as exc:
                        logger.warning("music: Whisper on %s of job %s failed: %s", path.name, job_id, exc)
                        out.append(exc)
        finally:
            self.aligning_engine = None
        return out

    async def _the_next_job_will_align(self, job_id: str) -> bool:
        """True when nobody waits for the card and a queued job will come to `_align_in_the_jobs_use`:
        the takes are left to it, and the engine is not stopped between the two jobs."""
        from ..managers import card_lease

        if card_lease.queue_snapshot().get("waiters"):
            return False
        queued = await self._call(self.store.list_jobs, states=[js.QUEUED])
        return any(job.get("id") != job_id and job.get("type") != "edit" and self.runs(job)
                   and job.get("id") not in self._skipped for job in queued)

    async def _align_in_turn(self, batches: List[Tuple[str, List[Dict[str, Any]]]]) -> None:
        """Align each batch's takes, removing each from its list; a refused card ends the round."""
        for job_id, items in batches:
            while items and not self._stopping and self._auto_align is not None:
                if not await self._align_take(job_id, items[0]):
                    return
                del items[0]

    async def _align_take(self, job_id: str, item: Dict[str, Any]) -> bool:
        """One take through `auto_align`; False when it says the card was refused. A failure is logged."""
        fn = self._auto_align
        kwargs = {**item, "job_id": job_id} if self._auto_align_accepts_job_id(fn) else dict(item)
        try:
            return await fn(**kwargs) is not False
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("music: auto-align failed for track %s of job %s; keeping unsynced lyrics",
                           item.get("track_id"), job_id, exc_info=True)
            return True

    async def _finalize_deferred(self, job_id: str) -> None:
        """Spawn or idle-defer the auto-alignment `_align_in_the_jobs_use` did not do, after the lease use."""
        if job_id not in self._pending_align or self._auto_align is None or self._stopping:
            self._pending_align.pop(job_id, None)
            return
        try:
            job = await self._get(job_id)
            if job is None or job["state"] != js.REVIEW or self._auto_align is None or self._stopping:
                return
            if not self._pending_align.get(job_id):
                return
            if await self._check_auto_align_needs_card():
                try:
                    busy = await asyncio.to_thread(self.has_pending_jobs, exclude_job_id=job_id)
                except Exception:
                    busy = False
                if busy or not self._card_and_engines_idle():
                    pending = self._pending_align.pop(job_id, None)
                    if pending:
                        self._park_idle_align(job_id, pending)
                        if not busy and self._card_and_engines_idle():
                            asyncio.get_running_loop().call_soon(self._drain_idle_align)
                    return
            if self._auto_align is None or self._stopping:
                return
            pending = self._pending_align.pop(job_id, None)
            if pending:
                self._spawn_background_align(job_id, pending)
        finally:
            self._pending_align.pop(job_id, None)

    async def _run_background_align(self, job_id: str, pending: List[Dict[str, Any]]) -> None:
        if self._bg_align_lock is None:
            self._bg_align_lock = asyncio.Lock()
        async with self._bg_align_lock:
            for idx, item in enumerate(pending):
                if self._stopping or self._auto_align is None:
                    return
                try:
                    busy = await asyncio.to_thread(self.has_pending_jobs, exclude_job_id=job_id)
                except Exception:
                    busy = False
                if busy:
                    logger.info("music: skipping background auto-align for job %s (queued/running jobs present)", job_id)
                    if await self._check_auto_align_needs_card():
                        self._park_idle_align(job_id, pending[idx:])
                    return
                await self._align_take(job_id, item)

    # -- a take, whichever engine made it ---------------------------------------------------

    async def _store_take(self, job_id: str, params: Mapping[str, Any], out_dir: Path, slug: str, variant: int,
                          source: Path, start: int, end: int, *, latent_sha: Optional[str], artist: str,
                          comment: str, tags: Mapping[str, str], record: Mapping[str, Any],
                          take: Mapping[str, Any], window_s: Optional[float] = None,
                          provenance: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
                          title: Optional[str] = None, lineage: Optional[Dict[str, Any]] = None,
                          qa_override: Optional[Dict[str, Any]] = None,
                          after_register: Optional[Callable[[Optional[str]], Awaitable[Dict[str, Any]]]] = None,
                          align_replay: Optional[Mapping[str, Any]] = None) -> None:
        """The engine's WAV bytes (`source[start:end]`) to a verified FLAC, a sidecar, a
        loudness measurement, a library entry and a take. An edit take passes its `title`, its
        library `lineage`, its QA terms (`qa_override`: `requested_s`, `length_mode`, `edit`) and a
        hook run once the library entry exists, whose answer joins the sidecar."""
        dress = self._song_dress.get(job_id)
        if dress is not None:   # a song job's take (`similar.SongDress`): its title, lineage and record
            title, lineage, provenance, record = dress.apply(variant, title, lineage, provenance, record)
            if qa_override is None and getattr(dress, "qa_override", None):
                qa_override = dict(dress.qa_override)   # a cover: the source's length, mode `same`
        stem = f"{slug}_v{variant}"
        wav_part = out_dir / f"{stem}.wav.part"
        flac_part = out_dir / f"{stem}.flac.part"
        flac = out_dir / f"{stem}.flac"
        sidecar = out_dir / f"{stem}.json"
        style = " ".join(str(params.get("style") or "").split())
        if title is None:
            title = f"{style[:60]} (v{variant})" if style else f"Generated take v{variant}"

        length_take: Dict[str, Any] = {}
        cut_s = dress.cut_s_for(variant) if dress is not None and hasattr(dress, "cut_s_for") else None
        if cut_s:
            # A same-style take on yue2.cpp opens with the source's section, rendered: cut off before anything is
            # measured or stored (`similar.cut_head`).
            from .similar import PROMPT_CUT_FADE_MS, cut_head
            try:
                await asyncio.to_thread(cut_head, source, start, end, wav_part, cut_s, PROMPT_CUT_FADE_MS)
            except ValueError as exc:
                raise _JobFailure(f"variant {variant}: {exc}")
        else:
            await asyncio.to_thread(copy_range, source, start, end, wav_part)
        wrote_flac = False
        wrote_sidecar = False
        library: Any = None
        library_id: Optional[str] = None
        library_added = False
        added_alt_path: Optional[str] = None
        recorded_take = False
        level_part = out_dir / f"{stem}.level.wav.part"
        source_track_id = (lineage or {}).get("base_track_id") or (lineage or {}).get("source_track_id")
        try:
            try:
                wav = await asyncio.to_thread(read_wav_info, wav_part)
            except ValueError as exc:
                raise _JobFailure(f"variant {variant}: the engine's audio is not a WAV file: {exc}")
            wav_md5, wav_sha = await asyncio.to_thread(pcm_md5_and_sha256, wav_part, wav)
            # One loudness for every generated take (take_level.py): the engine's bytes stay named by wav_md5 and
            # wav_sha (engine_output); the audio that is converted, hashed and registered is the levelled one.
            level: Optional[Dict[str, Any]] = None
            before: Optional[Dict[str, Any]] = None
            audio_md5 = wav_md5
            if not take_level.is_exempt(lineage):
                before = await self._measure_loudness(wav_part, job_id, variant)
                level = take_level.plan(before)
                if level["applied"]:
                    await asyncio.to_thread(take_level.apply_gain, wav_part, level_part, level["gain_db"])
                    os.replace(level_part, wav_part)
                    audio_md5, _sha = await asyncio.to_thread(
                        lambda: pcm_md5_and_sha256(wav_part, read_wav_info(wav_part)))
            all_tags = {
                "TITLE": title,
                "ARTIST": artist,
                "GENRE": style[:120],
                "DATE": _now()[:10],
                "COMMENT": comment,
                "DPC_JOB_ID": job_id,
                "DPC_VARIANT": str(variant),
                **tags,
            }
            await asyncio.to_thread(self._convert, wav_part, flac_part, all_tags)
            info = await asyncio.to_thread(read_flac_streaminfo, flac_part)
            if info is None:
                raise _JobFailure(f"variant {variant}: the converter did not write a FLAC file")
            if info.md5 != audio_md5:
                raise _JobFailure(f"variant {variant}: the FLAC's decoded audio (md5 {info.md5}) is not the PCM it was "
                                  f"made from (md5 {audio_md5}); the conversion was not lossless")
            # Advisory only (decision 29): the received length against what the engine's codes
            # promise. Never fails the job.
            if window_s is not None and info.duration_s is not None:
                length_take = length_check_of(window_s, info.duration_s)
                if length_take["length_check"] == "mismatch":
                    logger.warning("music: variant %s of job %s is %.2f s long, its codes promise %.2f s",
                                   variant, job_id, info.duration_s, window_s)
            # Loudness of the staged FLAC: advisory (decision 29), and the provenance record holds it.
            # A take left unlevelled holds the PCM measured before, so that reading stands (Anti, team chat 887).
            unchanged = level is not None and not level["applied"] and before is not None
            loudness = before if unchanged else await self._measure_loudness(flac_part, job_id, variant)
            if level is not None and level["applied"]:
                level["after"] = ({"lufs_i": loudness.get("lufs_i"), "true_peak_dbtp": loudness.get("true_peak_dbtp")}
                                  if loudness else None)
            qa_record = await self._measure_qa(flac_part, job_id, variant, params, take, info.duration_s, loudness,
                                               override=qa_override)
            created_at = _now()
            record_obj, record_text = await self._take_record(
                provenance, job_id, variant, flac_part, wav_part, all_tags, loudness, created_at, wav, wav_md5,
                wav_sha, latent_sha, info, length_take, level)
            embedded = await asyncio.to_thread(self._embed, flac_part, record_obj, record_text, audio_md5, job_id,
                                               variant)
            os.replace(flac_part, flac)
            wrote_flac = True
        finally:
            for p in (wav_part, flac_part, level_part):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("music: could not remove %s", p, exc_info=True)

        try:
            if record_obj is not None:
                # The same record the file carries (PROVENANCE §3), plus the ids the store assigns once
                # the file exists (the file's own copy is immutable and cannot hold them).
                sidecar_record: Dict[str, Any] = {**record_obj, "take_id": None, "library_track_id": None,
                                                  "embedded_in_file": embedded}
            else:
                job_snap = await self._get(job_id)
                sidecar_record = {
                    "schema": SIDECAR_SCHEMA,
                    "note": "the mp.provenance/1 record could not be built for this take (see the log); this is the "
                            "older subset",
                    "job_id": job_id,
                    "take_id": None,
                    "library_track_id": None,
                    "variant": variant,
                    "created_at": created_at,
                    **({"requested_by": job_snap["requested_by"]} if isinstance((job_snap or {}).get("requested_by"), Mapping) else {}),
                    **({"request": job_snap["request"]} if isinstance((job_snap or {}).get("request"), Mapping) else {}),
                    **record,
                    **({"engine_window_s": window_s, **length_take} if length_take else {}),
                    "duration_requested_s": params.get("duration_s"),
                    "duration_received_s": info.duration_s,
                    "engine_output": {"format": js.ENGINE_OUTPUT_FORMAT, "sha256": wav_sha, "pcm_md5": wav_md5,
                                      "sample_rate": wav.sample_rate, "channels": wav.channels, "bits": wav.bits,
                                      "latent_sha256": latent_sha, "kept": False},
                    "dpc_postprocess": {"tool": "ffmpeg", "codec": "flac",
                                        "lossless_check": "flac streaminfo md5 == wav pcm md5",
                                        **({"level": level} if level is not None else {})},
                    "output": {"container": js.LIBRARY_FORMAT, "file": flac.name, "pcm_md5": info.md5,
                               "sample_rate": info.sample_rate, "channels": info.channels,
                               "bits": info.bits_per_sample},
                }
            await asyncio.to_thread(atomic_write_text, sidecar, json.dumps(sidecar_record, ensure_ascii=False, indent=1))
            wrote_sidecar = True

            content_hash = f"md5:{info.md5}"
            try:
                library = await self._library()
                prior_ids = set(library._entries) if hasattr(library, "_entries") else (
                    {e["id"] for e in library.list_entries()} if hasattr(library, "list_entries") else set()
                )
                entry = await library.register_generated(
                    str(flac), job_id=job_id, lineage=lineage or {"relation": "song_from_own_text", "variant": variant},
                    title=title)
                library_id = entry.get("id")
                library_added = bool(library_id and library_id not in prior_ids)
                if not library_added and library_id and hasattr(library, "_entries"):
                    norm_flac = str(Path(os.path.normpath(str(flac))))
                    existing_entry = library._entries.get(library_id)
                    if existing_entry and norm_flac in (existing_entry.get("alt_paths") or []):
                        added_alt_path = norm_flac
                content_hash = entry.get("content_hash") or content_hash
            except Exception as exc:
                logger.warning("music: variant %s of job %s is not in the library: %s", variant, job_id, exc)

            await self._check(job_id)
            try:
                added = await self._call(
                    self.store.add_take, job_id, variant=variant, file_uri=flac.as_uri(), content_hash=content_hash,
                    title=title, sample_rate=info.sample_rate or None, channels=info.channels or None,
                    duration_s=info.duration_s, library_track_id=library_id, loudness=loudness,
                    qa=qa_record["qa"], qa_report=qa_record["qa_report"],
                    **({"engine_window_s": window_s, **length_take} if length_take else {}), **dict(take))
            except MusicJobError:
                await self._check(job_id)
                raise
            recorded_take = True
        finally:
            if not recorded_take:
                await self._rollback_unrecorded_take(
                    flac=flac if wrote_flac else None,
                    sidecar=sidecar if wrote_sidecar else None,
                    lrc=flac.with_suffix(".lrc") if wrote_flac else None,
                    library=library,
                    library_id=library_id,
                    library_added=library_added,
                    added_alt_path=added_alt_path,
                    source_track_id=source_track_id,
                )
        self._emit(await self._get(job_id))
        sidecar_record["take_id"], sidecar_record["library_track_id"] = added["id"], library_id
        if after_register is not None:
            try:
                sidecar_record.update(await after_register(library_id))
            except Exception:
                logger.exception("music: the after-take step of variant %s of job %s failed", variant, job_id)
        elif (self._auto_align is not None and library_id
              and (lineage or {}).get("relation") != "region_edit"):
            raw_lyrics = params.get("lyrics")
            from . import lyrics_align
            if raw_lyrics is not None and lyrics_align.has_alignable_words(raw_lyrics):
                self._pending_align.setdefault(job_id, []).append({
                    "track_id": library_id,
                    "path": flac,
                    "lyrics": raw_lyrics,
                    "duration_s": info.duration_s,
                    "replay": None if cut_s else align_replay,
                })
        await asyncio.to_thread(atomic_write_text, sidecar, json.dumps(sidecar_record, ensure_ascii=False, indent=1))

    async def _rollback_unrecorded_take(
        self,
        *,
        flac: Optional[Path],
        sidecar: Optional[Path],
        lrc: Optional[Path],
        library: Any,
        library_id: Optional[str],
        library_added: bool,
        added_alt_path: Optional[str],
        source_track_id: Optional[str] = None,
    ) -> None:
        """Remove a take's newly written generated files and library entry if the take was never recorded."""
        gen_root = self.generated_root.resolve()

        async def drop_library_entry() -> None:
            if not hasattr(library, "_delete_entry"):
                return
            library._delete_entry(library_id)
            if hasattr(library, "notify_changed"):
                library.notify_changed("track", [library_id])
            if hasattr(library, "flush"):
                await library.flush()

        if library is not None and library_id and library_added and library_id != source_track_id and flac is not None:
            same_file = False
            try:
                entry = library.get_entry(library_id) if hasattr(library, "get_entry") else (
                    library._entries.get(library_id) if hasattr(library, "_entries") else None
                )
                entry_path = entry.get("path") if isinstance(entry, Mapping) else None
                same_file = isinstance(entry_path, str) and Path(entry_path).resolve() == flac.resolve()
                if same_file:
                    if hasattr(library, "delete_generated_file"):
                        await library.delete_generated_file(library_id)
                    else:
                        await drop_library_entry()
            except Exception as exc:
                logger.warning("music: could not remove unrecorded library entry %s: %s", library_id, exc)
                if same_file:
                    try:
                        await drop_library_entry()
                    except Exception:
                        logger.warning("music: fallback cleanup of library entry %s failed", library_id, exc_info=True)
        elif library is not None and library_id and added_alt_path and hasattr(library, "_entries"):
            try:
                existing = library._entries.get(library_id)
                alts = existing.get("alt_paths") if isinstance(existing, dict) else None
                if isinstance(alts, list) and added_alt_path in alts:
                    alts.remove(added_alt_path)
                    if hasattr(library, "notify_changed"):
                        library.notify_changed("track", [library_id])
                    if hasattr(library, "flush"):
                        await library.flush()
            except Exception:
                logger.warning("music: could not drop alt_path %s from %s", added_alt_path, library_id, exc_info=True)

        for path in (flac, sidecar, lrc):
            if path is None:
                continue
            try:
                resolved = path.resolve()
                if resolved != gen_root and resolved.is_relative_to(gen_root):
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("music: could not remove unrecorded take file %s", path, exc_info=True)


    async def _measure_loudness(self, path: Path, job_id: str, variant: int) -> Optional[Dict[str, Any]]:
        """The take's ebur128 loudness, or None: advisory (decision 29), never a reason to fail."""
        try:
            loudness = dict(await asyncio.to_thread(self._measure, path))
            js.check_loudness(loudness)
            return loudness
        except LoudnessError as exc:
            logger.warning("music: variant %s of job %s has no loudness measurement: %s", variant, job_id, exc)
        except Exception:
            logger.exception("music: measuring the loudness of variant %s of job %s failed", variant, job_id)
        return None

    async def _measure_qa(self, path: Path, job_id: str, variant: int, params: Mapping[str, Any],
                          take: Mapping[str, Any], duration_s: Optional[float],
                          loudness: Optional[Dict[str, Any]],
                          override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """`{qa, qa_report}` of the take, never an exception: stage-1 QA flags, it does not fail
        the job. A measurement that cannot run gives `not_measured`, never a pass. YuE2's
        `duration_s` is a cap (the model ends the song itself), acestep's is the length asked for;
        an edit take passes its own terms (`override`: the control's length, mode `same`, `edit`)."""
        requested = params.get("duration_s")
        requested = float(requested) if isinstance(requested, (int, float)) and not isinstance(requested, bool) else None
        mode = LENGTH_CAP if js.duration_is_cap(take, params) else LENGTH_EXACT
        extra: Dict[str, Any] = {}
        if override:
            requested, mode = override.get("requested_s", requested), override.get("length_mode", mode)
            if override.get("edit") is not None:
                extra["edit"] = override["edit"]
            if override.get("same_tolerance_s") is not None:
                extra["same_tolerance_s"] = override["same_tolerance_s"]
        try:
            version = await self._ffmpeg_version_text()
            record = await asyncio.to_thread(
                self._qa_measure, path, requested_s=requested, length_mode=mode, duration_s=duration_s,
                loudness=loudness, tool_version=version, **extra)
            source = (override or {}).get("source")
            if source is not None:
                record = compare_with_source(record, source["peaks"], source["relation"])
            js.check_qa_report(record["qa_report"])
            if record["qa"] is not None:
                js.check_qa(record["qa"])
            if record["qa"] is None:
                logger.info("music: variant %s of job %s has no mp.qa/1 (not every required number was measured)",
                            variant, job_id)
            return {"qa": record["qa"], "qa_report": record["qa_report"]}
        except Exception as exc:
            if isinstance(exc, QaError):
                logger.warning("music: variant %s of job %s has no QA record: %s", variant, job_id, exc)
            else:
                logger.exception("music: measuring the QA of variant %s of job %s failed", variant, job_id)
            return not_measured_record(f"stage-1 QA could not run: {exc}"[:300], requested_s=requested,
                                       length_mode=mode)

    async def _measure_source(self, path: Path, job_id: str, what: str,
                              sha256: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The source's peaks for `qa.compare_with_source`, never an exception: `{measured: False, reason}`
        when they cannot be measured, None when this runner makes no comparison (a stand-in take meter).

        Measured once per job (follow-up 22, Zcode #211): a measurement is kept with the job as the payload
        `source.peaks.json`, with the `sha256` of the audio it was taken from, and a resumed job reuses it
        instead of running the ebur128 + astats pass again. A kept measurement of other audio (the hash
        changed) is not used; the file is measured again, and the kept record stays as it was (a payload is
        written once). A failed measurement is not kept."""
        if self._source_measure is None:
            return None
        if sha256:
            kept = await self._kept_source_peaks(job_id, sha256)
            if kept is not None:
                return kept
        try:
            peaks = dict(await asyncio.to_thread(self._source_measure, Path(path)))
        except Exception as exc:
            logger.warning("music: the peaks of %s of job %s could not be measured: %s", what, job_id, exc)
            return {"measured": False, "reason": f"{what} could not be measured: {exc}"[:300]}
        if sha256 and peaks.get("measured") is True:
            body = json.dumps({"sha256": sha256, "peaks": peaks}, ensure_ascii=False, sort_keys=True).encode("utf-8")
            try:
                await self._call(self.store.write_payload, job_id, SOURCE_PEAKS_PAYLOAD, body, endpoint=None)
            except MusicJobError as exc:
                logger.warning("music: the peaks of %s of job %s were not kept: %s", what, job_id, exc.message)
        return peaks

    async def _kept_source_peaks(self, job_id: str, sha256: str) -> Optional[Dict[str, Any]]:
        """The measurement kept with the job for the audio `sha256`, or None."""
        job = await self._get(job_id)
        if not any(p["name"] == SOURCE_PEAKS_PAYLOAD for p in (job or {}).get("payloads") or []):
            return None
        try:
            record = json.loads((await self._call(self.store.read_payload, job_id, SOURCE_PEAKS_PAYLOAD)).decode("utf-8"))
        except (MusicJobError, OSError, ValueError):
            return None
        peaks = record.get("peaks") if isinstance(record, dict) else None
        if not isinstance(peaks, dict) or record.get("sha256") != sha256 or peaks.get("measured") is not True:
            return None
        return peaks

    async def _ffmpeg_version_text(self) -> Optional[str]:
        """ffmpeg's version line for the record's post step; asked once, None when it cannot be read."""
        if not self._ffmpeg_version_known:
            self._ffmpeg_version_known = True

            def ask() -> Optional[str]:
                tools = MediaTools.discover()
                if not tools.ffmpeg:
                    return None
                done = tools.runner([tools.ffmpeg, "-version"], timeout=15.0)
                text = done.stdout.decode("utf-8", "replace") if isinstance(done.stdout, bytes) else (done.stdout or "")
                first = (text.splitlines() or [""])[0]
                return first.split(" Copyright")[0].strip() or None
            try:
                self._ffmpeg_version = await asyncio.to_thread(ask)
            except Exception:
                self._ffmpeg_version = None
        return self._ffmpeg_version

    async def _take_record(self, make: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]], job_id: str,
                           variant: int, flac_part: Path, wav_part: Path, tags: Mapping[str, str],
                           loudness: Optional[Dict[str, Any]], created_at: str, wav: WavInfo, wav_md5: str,
                           wav_sha: str, latent_sha: Optional[str], info: Any,
                           length_take: Mapping[str, Any],
                           level: Optional[Mapping[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """`(record, compact JSON)` of the take's `mp.provenance/1`, or `(None, None)` when it cannot
        be built or the privacy guard refuses it: the take is kept either way, with the older
        sidecar, and the reason is logged."""
        if make is None:
            return None, None
        try:
            device = await asyncio.to_thread(self._device_probe)
            version = await self._ffmpeg_version_text()
            cmd = prov.flac_command("ffmpeg", wav_part.name, flac_part.name, tags)
            facts = {
                "created_at": created_at,
                "duration_received_s": info.duration_s,
                "loudness": loudness,
                "device": device,
                "engine_output": {"format": js.ENGINE_OUTPUT_FORMAT, "sha256": wav_sha, "pcm_md5": wav_md5,
                                  "sample_rate": wav.sample_rate, "channels": wav.channels, "bits": wav.bits,
                                  "latent_sha256": latent_sha, "kept": False},
                "postprocess": {"step": "wav24_to_flac", "tool": "ffmpeg", "tool_version": version or prov.NOT_STORED,
                                "codec": "flac", "cmd_as_sent": cmd,
                                "cmd_paths": "exact argv; the engine file and the output are file names, ffmpeg is "
                                             "its bare name (PROVENANCE rule 3)",
                                "lossless_check": "flac streaminfo md5 == wav pcm md5",
                                "tags_written_by_dpc_after": [prov.TAG, "LYRICS", "UNSYNCEDLYRICS"],
                                **({"level": dict(level)} if level is not None else {})},
                "output": {"container": js.LIBRARY_FORMAT, "pcm_md5": info.md5, "sample_rate": info.sample_rate,
                           "channels": info.channels, "bits": info.bits_per_sample},
            }
            record = make(facts)
            record.update(length_take)   # length_check, length_delta_s (advisory, decision 29)
            record, text = prov.finalize(record)
            return record, text
        except prov.ProvenanceError as exc:
            logger.warning("music: variant %s of job %s gets no provenance record: %s", variant, job_id, exc)
        except Exception:
            logger.exception("music: building the provenance record of variant %s of job %s failed", variant, job_id)
        return None, None

    def _embed(self, flac_part: Path, record: Optional[Dict[str, Any]], text: Optional[str], wav_md5: str,
               job_id: str, variant: int) -> bool:
        """Write `DPC_PROVENANCE` (and the lyrics tags) into the staged FLAC, once, and prove the
        decoded audio did not change. A failure to tag is logged and leaves the file as it was: the
        sidecar still holds the record (`embedded_in_file` says which). True when it is in the file."""
        if record is None or text is None:
            return False
        comments = {prov.TAG: text}
        lyrics = record.get("lyrics")
        if isinstance(lyrics, str) and lyrics.strip() and not record.get("instrumental"):
            comments["LYRICS"] = lyrics
            comments["UNSYNCEDLYRICS"] = lyrics
        try:
            flac_add_comments(flac_part, comments)
        except (AlreadyTagged, TagError, OSError) as exc:
            logger.warning("music: variant %s of job %s: the provenance record is not in the file: %s",
                           variant, job_id, exc)
            return False
        after = read_flac_streaminfo(flac_part)
        if after is None or after.md5 != wav_md5:
            raise _JobFailure(f"variant {variant}: tagging changed the FLAC's decoded audio (rule 1); the take is not kept")
        return True


LENGTH_TOLERANCE_S = 0.5


async def _lyrics_not_retimed(library_id: Optional[str]) -> Dict[str, Any]:
    """A cut-with-shift take made by a runner with no lyrics store wired: the skip is recorded, not silent."""
    return {"lyrics_retimed": {"saved": False, "reason": "lyrics_hooks_not_wired: this runner has no lyrics store, "
                                                         "so the base's lyrics were not re-timed for the cut"}}


def length_check_of(window_s: float, received_s: float) -> Dict[str, Any]:
    """`{length_check: ok | mismatch, length_delta_s}`: received length minus the window the
    codes promise (`codes x 0.2 s`). Advisory."""
    delta = round(float(received_s) - float(window_s), 3)
    return {"length_check": "ok" if abs(delta) <= LENGTH_TOLERANCE_S else "mismatch", "length_delta_s": delta}


def _int_or(value: Any, fallback: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else fallback


def _read_range(path: Path, start: int, end: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(start)
        return f.read(end - start)


def _range_sha256(path: Path, start: int, end: int) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        f.seek(start)
        left = end - start
        while left > 0:
            chunk = f.read(min(_COPY_CHUNK, left))
            if not chunk:
                break
            h.update(chunk)
            left -= len(chunk)
    return "sha256:" + h.hexdigest()
