"""
DPC Agent — music tools for the owner's agent (ADR-051 D42-D51; ADR-052 section 3.5).

Thirteen tools over the core music service: `music_capabilities`, `music_propose_job`,
`music_check`, `music_wait`, `music_cancel_job`, `music_list_takes`, `music_list_library`,
`music_get_lyrics`, `music_prepare_lyrics`, `music_describe_track`, `music_playlist_add`,
`music_inspect_track`, `music_get_lineage` (`chat_post_file`, the fourteenth name, is its own module). Each is off by default. They were `owner_only` (D43); since ADR-053 each asks the
owner when someone other than the owner asked for the turn (`owner_approval_for_others`, the
registry's gate), and each checks again, per call, as a second line (`_not_owner`).

Every call goes to the CoreService command on the service loop (`ctx.agent_event_loop`), so
broadcasts, the job store's lock and the card lease stay in one place. The tools return text,
never bytes; a take is named by its `take_id` and reached through `get_music_take`, which
gives the take's own file and nothing of the job's request (D44).

- `music_propose_job` makes one job per call (D45), records who asked (`requested_by` with the
  agent, chat and turn, D46) and asks the person first through the approval machinery of
  `schedule_task` (D47). A refusal makes no job. A repeat in the same turn returns the turn's
  job and asks nothing. Type `generate_from_text`, or `edit` (ADR-051 row B4: `track_id`, `action`
  regenerate_region / fix_seam / remove_region, `region`, `text` in params; core makes the
  region comment); the card names the action and the region. An agent cannot ask for a
  `cut_with_shift` removal (the person's word only, decision 27). A song from a library track
  (ADR-051 row B5: `generate_similar`, `cover`, `generate_from_lyrics`) names its `track_id` in
  params beside the song params; the card names the source, the mode and the engine.
- `music_wait` polls every `POLL_INTERVAL_S` and follows the self-wait rule (D51): when this
  turn holds a live card hold on a local alias and the job is `queued`, or the job's `card_wait`
  names that alias among its holders (a running job whose engine ended and waits for the card
  again), it answers at once, since the job cannot move before this turn ends. Otherwise it
  reports the job's real state.
  It reads the turn's Stop and Kill between polls (`turn_stop_event`, `turn_kill_event`, set on
  the context by the loop), and a turn has `TURN_WAIT_BUDGET_S` of waiting in all.
- `music_inspect_track` gives in numbers what the player's spectrogram shows of a library track or a
  take, or of a range of it (clipped places, the top end, silences and dropouts, from the same cached
  grid), with the ebur128 loudness of the whole file and a take's stage-1 QA summary; no GPU (Mike,
  DPC Project #58). `music_list_takes` adds the job's source track's loudness and each take's
  difference from it (#59). `music_get_lineage` gives the parents and children of one track or take
  from the Evolution view's builder (`music/lineage.py`, #60); in a chat-scoped turn a node of
  another chat is named without its id.
- `music_prepare_lyrics` checks a lyrics text the agent is about to send (`prepare_music_lyrics`): the
  stress marks that contradict the Russian dictionary, the homographs with their readings, the words the
  dictionary lacks, and the text with the sure marks added. It reads nothing of the library.
- No output carries elapsed seconds: they would make every poll look new to the loop guard
  (`guards._OUTPUT_KEYED_TOOLS` holds `music_wait` and `music_check`).

`check_back` is the way back to a job (D49): `schedule_task` with task_type `check_back` and
`music_job_id` in its task data asks no approval when that job is this agent's, made in this
chat, and still queued or running (`own_music_job_to_return_to`); core then sets its delay
(`check_back_delay_s`) and its wake text (`music_return_text`). `with_check_back` is the
allowed-tools rule that keeps `schedule_task` available wherever a music tool is; a
`schedule_task` only that rule brings takes nothing but such a return
(`ToolContext.schedule_task_music_return_only`). `cancel_jobs_of_stopped_turn` is what the
loop calls when the person stops a turn (D48).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from typing import Any, Dict, Iterable, List, Optional

from ...managers.llama_server_supervisor import MAX_CARD_BORROWS_PER_TURN, current_card_hold
from ...music import job_schemas as js
from ...music import region_edit as re_
from ...music.lyrics_align import is_section_header, trailing_unsung_lines
from ...process_registry import SPAWN_ORIGIN, get_registry
from .registry import ToolContext, ToolEntry

log = logging.getLogger(__name__)

MUSIC_TOOL_NAMES = frozenset({
    "music_capabilities", "music_propose_job", "music_check", "music_wait", "music_cancel_job",
    "music_list_takes", "music_list_library", "music_get_lyrics", "music_prepare_lyrics",
    "music_describe_track", "music_playlist_add", "music_inspect_track", "music_get_lineage",
})

# music_wait (D42): poll every 2 s; `timeout` 600 s by default, 900 s at most; the tool's own
# timeout is the longest wait plus 15 s.
POLL_INTERVAL_S = 2.0
WAIT_DEFAULT_S = 600
WAIT_MAX_S = 900
WAIT_MARGIN_S = 15
# How often a wait looks at the turn's Stop and Kill inside one poll interval.
STOP_CHECK_S = 0.1
# The whole turn's music_wait time (D51): a turn waits at most this long in all, then music_wait
# is refused for the rest of the turn.
TURN_WAIT_BUDGET_S = 900.0

# One service call from a tool thread; under every tool's own timeout.
SERVICE_CALL_TIMEOUT_S = 20.0
# The timeout of each tool that makes one or two service calls.
ONE_CALL_TOOL_TIMEOUT_S = 30
# music_propose_job waits for the person (the schedule approval's 60 s) and makes a few calls.
PROPOSE_TOOL_TIMEOUT_S = 100
# music_describe_track decodes audio and runs Music Flamingo on a cache miss (up to 290 s service call).
DESCRIBE_TOOL_TIMEOUT_S = 300
DESCRIBE_SERVICE_CALL_TIMEOUT_S = 290.0
# music_inspect_track decodes the file and runs ebur128 on a cache miss (CPU only); a long file takes a while.
INSPECT_TOOL_TIMEOUT_S = 120
INSPECT_SERVICE_CALL_TIMEOUT_S = 110.0
# music_list_takes waits this long for the source track's loudness; a longer first measurement goes on
# in core and is cached, so the next call has it.
SOURCE_LOUDNESS_CALL_TIMEOUT_S = 15.0

# check_back's delay: the job's expected time plus Strata's cold start after it (about 23 s,
# ADR-052 section 3.5), rounded up. A job whose time is not known (acestep.cpp) counts this.
CHECK_BACK_COLD_START_S = 25
UNKNOWN_ETA_S = 180

LIBRARY_LIMIT_DEFAULT = 50
LIBRARY_LIMIT_MAX = 200

# music_prepare_lyrics names at most this many words of each kind; the counts are always whole.
PREPARED_WORDS_MAX = 60

_FINISHED = frozenset({js.REVIEW}) | js.TERMINAL_STATES
_UNFINISHED = frozenset({js.QUEUED, js.RUNNING})


class _Unavailable(Exception):
    """The music service cannot be reached from this context."""


# ---------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------

def _not_owner(ctx: ToolContext, name: str) -> Optional[str]:
    """The second line (ADR-051 D43 as ADR-053 changed it): the registry's gate asks the owner
    first when someone else asked for the turn; this lets the call run only when the owner
    asked, or approved this very call, or the call is on its way to the tool's own card.
    Per call: an approval is never carried to the next call."""
    from ..owner_approval import may_run_owner_tool, turn_asker
    if may_run_owner_tool(ctx):
        return None
    return (f"⚠️ {name} runs on a request of {turn_asker(ctx).label()}, who is not the owner, "
            f"only after the owner approves it. Nothing was run.")


def _service_call(ctx: ToolContext, method: str, *, timeout: float = SERVICE_CALL_TIMEOUT_S, **kwargs: Any) -> Dict[str, Any]:
    """Run the CoreService command `method` on the service loop and return its answer."""
    service = getattr(ctx, "dpc_service", None)
    loop = getattr(ctx, "agent_event_loop", None)
    fn = getattr(service, method, None) if service is not None else None
    if fn is None or loop is None or loop.is_closed():
        raise _Unavailable("the music service is not available in this context")
    future = asyncio.run_coroutine_threadsafe(fn(**kwargs), loop)
    try:
        return future.result(timeout=timeout)
    except BaseException:
        future.cancel()
        raise


def _error_text(answer: Dict[str, Any], doing: str) -> Optional[str]:
    """The refusal text of a service answer, or None when it is ok."""
    if isinstance(answer, dict) and answer.get("status") == "ok":
        return None
    code = (answer or {}).get("code", "error") if isinstance(answer, dict) else "error"
    message = (answer or {}).get("message", "") if isinstance(answer, dict) else str(answer)
    return f"⚠️ {doing} failed: {code}: {message}"


def _agent_id(ctx: ToolContext) -> str:
    origin = SPAWN_ORIGIN.get()
    return (getattr(getattr(ctx, "agent_root", None), "name", "") or
            (origin.agent_id if origin is not None else "") or "")


def _turn_id() -> str:
    origin = SPAWN_ORIGIN.get()
    return (origin.turn_id if origin is not None else "") or ""


def _message_id() -> str:
    origin = SPAWN_ORIGIN.get()
    return (getattr(origin, "message_id", "") if origin is not None else "") or ""


def _conversation_id(ctx: ToolContext) -> str:
    """The chat this call runs in: the context's, else the spawn origin's; empty when neither."""
    origin = SPAWN_ORIGIN.get()
    return (getattr(ctx, "conversation_id", None) or (origin.conversation_id if origin else "") or "")


def _requested_by(ctx: ToolContext) -> Dict[str, Any]:
    """`requested_by` for this call: the agent, its chat and its turn (D46)."""
    who: Dict[str, Any] = {"kind": js.REQUESTER_AGENT, "agent_id": _agent_id(ctx)}
    conversation = _conversation_id(ctx)
    if conversation:
        who["conversation_id"] = conversation
    turn = _turn_id()
    if turn:
        who["turn_id"] = turn
    return who


def _ours_in_this_chat(ctx: ToolContext, job: Dict[str, Any]) -> bool:
    """Whether this agent proposed `job` in this very chat: the agent and the conversation both
    match (backlog P2-5, P2-6: the same agent serves several chats, and a job of one chat is
    nothing to another). A job that records no conversation (made before D46 recorded it, or
    from a context with none) is not, and neither is any job when this call knows no chat:
    fail closed."""
    rb = js.requested_by_of(job)
    agent_id, conversation = _agent_id(ctx), _conversation_id(ctx)
    return (bool(agent_id) and bool(conversation) and rb.get("kind") == js.REQUESTER_AGENT
            and rb.get("agent_id") == agent_id and rb.get("conversation_id") == conversation)


def _owner_asked(ctx: ToolContext) -> bool:
    """Whether the owner asked for this turn (ADR-053 2.2); any doubt is False."""
    from ..owner_approval import asker_is_owner
    try:
        return bool(asker_is_owner(ctx))
    except Exception:
        return False


def _chat_scoped_music(ctx: ToolContext) -> bool:
    """Whether music read/take/library/playlist tools must stay within this chat only
    (Mike #19): True when someone other than the owner asked, or in any multi-node group
    even on the owner's own request. False in 1:1 owner chats and one-node groups when the
    owner asked."""
    from ..owner_approval import is_multi_node_group
    return not _owner_asked(ctx) or is_multi_node_group(ctx)


def _not_your_job_refusal(doing: str, job_id: str) -> str:
    """Neutral refusal when a job is outside this chat's scope: reveals no status, path,
    lyrics, or originating chat."""
    return (f"⚠️ {doing} failed: not_your_job: job {job_id} was not proposed by this agent "
            f"in this chat.")


def _not_your_track_refusal(doing: str, track_id: str) -> str:
    """Neutral refusal when a library track is outside this chat's scope."""
    return (f"⚠️ {doing} failed: not_your_job: track {track_id} was not generated by a job "
            f"of this agent in this chat.")


def _not_your_take_refusal(doing: str, take_id: str) -> str:
    """Neutral refusal when a take is outside this chat's scope."""
    return (f"⚠️ {doing} failed: not_your_job: take {take_id} was not produced by a job "
            f"of this agent in this chat.")


def _not_your_playlist_refusal(doing: str, playlist_id: str) -> str:
    """Neutral refusal when a playlist is outside this chat's scope: user playlists belong
    to the owner's personal library and carry no chat scope."""
    return (f"⚠️ {doing} failed: not_your_job: playlist {playlist_id} is not accessible from "
            f"this chat.")


def _entry_job_id(entry: Dict[str, Any]) -> Optional[str]:
    """The originating job id of a generated library entry, or None for local/folder/web tracks."""
    if not isinstance(entry, dict) or entry.get("origin") != "generated":
        return None
    lineage = (entry.get("source") or {}).get("lineage") or {}
    jid = lineage.get("job_id")
    return jid if isinstance(jid, str) and jid else None


def _allowed_chat_job_ids(ctx: ToolContext, doing: str) -> tuple:
    """`(set of job ids proposed by this agent in this chat, None)` or `(None, refusal text)`."""
    listed = _service_call(ctx, "list_music_jobs")
    refused = _error_text(listed, doing)
    if refused:
        return None, refused
    return {j["id"] for j in listed.get("jobs") or []
            if isinstance(j, dict) and j.get("id") and _ours_in_this_chat(ctx, j)}, None


def _verify_track_in_this_chat(ctx: ToolContext, track_id: str, doing: str) -> Optional[str]:
    """Return None when `track_id` was generated by a job of this agent in this chat, else a
    neutral refusal that reveals nothing about personal library tracks or other chats."""
    listed = _service_call(ctx, "list_music_library")
    refused = _error_text(listed, doing)
    if refused:
        return refused
    entry = next((e for e in listed.get("entries") or [] if e.get("id") == track_id), None)
    job_id = _entry_job_id(entry) if entry is not None else None
    if not job_id:
        return _not_your_track_refusal(doing, track_id)
    job_answer = _service_call(ctx, "get_music_job", job_id=job_id)
    if (not isinstance(job_answer, dict) or job_answer.get("status") != "ok"
            or not _ours_in_this_chat(ctx, job_answer["job"])):
        return _not_your_track_refusal(doing, track_id)
    return None


def _verify_take_in_this_chat(ctx: ToolContext, take_id: str, doing: str) -> tuple:
    """`(take, None)` when `take_id` belongs to a job of this agent in this chat, else
    `(None, neutral refusal)`."""
    answer = _service_call(ctx, "get_music_take", take_id=take_id)
    if not isinstance(answer, dict) or answer.get("status") != "ok":
        code = answer.get("code", "error") if isinstance(answer, dict) else "error"
        if code == "not_found":
            return None, _not_your_take_refusal(doing, take_id)
        return None, _error_text(answer, doing)
    take = answer["take"]
    job_id = take.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        return None, _not_your_take_refusal(doing, take_id)
    job_answer = _service_call(ctx, "get_music_job", job_id=job_id)
    if (not isinstance(job_answer, dict) or job_answer.get("status") != "ok"
            or not _ours_in_this_chat(ctx, job_answer["job"])):
        return None, _not_your_take_refusal(doing, take_id)
    return take, None


# What music_propose_job answers about a job that is not this agent's in this chat (P2-6): no
# id, state, holders or result, so a key or a repeat tells nothing of another chat's job.
KEY_NOT_YOURS_REFUSAL = ("⚠️ music_propose_job: this idempotency_key cannot be used here; give another "
                         "one or leave it out. No job was made and nothing was asked.")
REPEAT_NOT_YOURS_REFUSAL = ("⚠️ music_propose_job: this request cannot be proposed here as it is; change "
                            "it or leave out the idempotency_key. No job was made and nothing was asked.")


def _mine(ctx: ToolContext, job: Dict[str, Any], who: Dict[str, Any]) -> bool:
    """Whether `job`, which core answered with, is this agent's in this chat, or was asked for by
    exactly this call's requester (this very turn, also in a context that knows no chat)."""
    return _ours_in_this_chat(ctx, job) or js.requested_by_of(job) == who


# Neutral refusal returned to chat-scoped turns (foreign requesters and multi-node groups)
# when a music_propose_job request is refused before the card or on a cross-chat limit/conflict,
# so nothing of the owner's library, engines/adapters, or other chats' jobs/queue is revealed.
PRE_CARD_REFUSAL_FOR_OTHERS = ("⚠️ music_propose_job: this request cannot be proposed from this chat "
                               "right now. No job was made.")


def _ctx_dict(ctx: ToolContext, name: str) -> Dict[str, Any]:
    """A per-context record the music tools keep (the turn's wait spent, its proposals)."""
    value = getattr(ctx, name, None)
    if not isinstance(value, dict):
        value = {}
        setattr(ctx, name, value)
    return value


def _turn_stopped(ctx: ToolContext) -> bool:
    """Whether the person pressed Stop (or Kill) on this turn; the loop puts both events on
    the context. Reading an asyncio.Event's flag from a tool thread is safe. A Kill is also
    read from the process registry, which records the turn before it releases anything."""
    for name in ("turn_stop_event", "turn_kill_event"):
        event = getattr(ctx, name, None)
        try:
            if event is not None and event.is_set():
                return True
        except Exception:
            continue
    turn_id = _turn_id()
    if turn_id:
        try:
            return bool(get_registry().turn_was_killed(turn_id))
        except Exception:
            return False
    return False


def _local_alias_held() -> Optional[str]:
    """The local alias this turn stands on, or None. A hold on a cloud model stands on no alias
    (`alias` None), and a hold whose turn has ended is not live: neither makes a self-wait."""
    hold = current_card_hold()
    if hold is None or not getattr(hold, "live", False):
        return None
    alias = getattr(hold, "alias", None)
    return alias if isinstance(alias, str) and alias else None


def _eta_s(job: Dict[str, Any]) -> Optional[float]:
    try:
        return js.music_expected_s(job.get("params"))
    except Exception:
        return None


def check_back_delay_s(job: Dict[str, Any]) -> int:
    """When to come back to `job`: its expected time on the card plus the cold start after it."""
    eta = _eta_s(job)
    return int(round((eta if eta is not None else UNKNOWN_ETA_S) + CHECK_BACK_COLD_START_S))


def _job_lines(job: Dict[str, Any]) -> List[str]:
    """The job's state in words, with no clock in it (no elapsed seconds)."""
    lines = [f"job {job.get('id')}: {job.get('state')}"]
    reason = job.get("state_reason")
    if reason:
        lines.append(f"reason: {reason}")
    if job.get("state") == js.RUNNING:
        try:
            lines.append(f"progress: {int(round(float(job.get('progress') or 0) * 100))}%")
        except (TypeError, ValueError):
            pass
    card_wait = job.get("card_wait") or {}
    holders = card_wait.get("holders") if isinstance(card_wait, dict) else None
    if holders:
        named = ", ".join(f"{h.get('alias')}" + (f" ({h['engine']})" if h.get("engine") else "")
                          for h in holders if isinstance(h, dict))
        lines.append(f"waiting for the card, held by: {named}")
    if job.get("result_text"):
        lines.append(f"result: {job['result_text']}")
    return lines


def _take_line(take: Dict[str, Any], source_lufs: Optional[float] = None) -> str:
    """One take in words; with `source_lufs` (the job's source track) also its difference from it in LU."""
    from ...music.loudness import LUFS_FLOOR
    parts = [f"take {take.get('take_id')}"]
    if take.get("variant") is not None:
        parts.append(f"variant {take['variant']}")
    if take.get("stem"):
        parts.append(f"stem {take['stem']}")
    if take.get("duration_s") is not None:
        parts.append(f"{float(take['duration_s']):.1f} s of audio")
    loud = take.get("loudness") or {}
    if isinstance(loud, dict) and loud.get("lufs_i") is not None:
        parts.append(f"{loud['lufs_i']} LUFS")
        lufs = loud["lufs_i"]
        if (source_lufs is not None and isinstance(lufs, (int, float)) and not isinstance(lufs, bool)
                and lufs > LUFS_FLOOR):
            parts.append(f"{lufs - source_lufs:+.1f} LU vs the source")
    summary = take.get("qa_summary")
    if isinstance(summary, dict) and summary.get("text"):
        parts.append(str(summary["text"]))
    if take.get("library_track_id"):
        parts.append(f"library track {take['library_track_id']}")
    parts.append(f"decision {take.get('state')}")
    path = take.get("path")
    parts.append(f"file {path}" if path and take.get("file_exists") else "file not present")
    return ", ".join(parts)


def _takes_lines(ctx: ToolContext, take_ids: Iterable[str], source_lufs: Optional[float] = None) -> List[str]:
    """Each take by its id, through core (D44): its own file and metadata, nothing of the request."""
    lines = []
    for take_id in take_ids:
        answer = _service_call(ctx, "get_music_take", take_id=take_id)
        refused = _error_text(answer, f"reading take {take_id}")
        lines.append(refused if refused else _take_line(answer["take"], source_lufs))
    return lines


# The job types whose takes were made from a library track: the A/B review's "Source" (the UI's
# `jobSourceTrackId`, musicCreate.ts).
_SOURCE_JOB_TYPES = frozenset({"edit", js.SEPARATE_VOCALS, *js.SONG_TYPES})


def _source_track_id(job: Dict[str, Any]) -> Optional[str]:
    """The job's source track: `track_id`, else `params.source_track_id`; None for a song from text."""
    if job.get("type") not in _SOURCE_JOB_TYPES:
        return None
    tid = job.get("track_id") or (job.get("params") or {}).get("source_track_id")
    return tid if isinstance(tid, str) and tid else None


def _db_text(value: Any, unit: str) -> str:
    return f"{value} {unit}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "not measured"


def _source_loudness(ctx: ToolContext, track_id: str) -> tuple:
    """`(line, source LUFS or None)`: the source track's ebur128 loudness, measured or cached by core
    (`measure_music_track_loudness`, the review's level match). A loudness that cannot be had is said;
    the takes are then not compared."""
    from ...music.loudness import LUFS_FLOOR
    head = f"source track {track_id}"
    if _chat_scoped_music(ctx) and _verify_track_in_this_chat(ctx, track_id, f"reading {head}"):
        return f"{head}: its loudness is not shown in this chat.", None
    try:
        answer = _service_call(ctx, "measure_music_track_loudness", timeout=SOURCE_LOUDNESS_CALL_TIMEOUT_S,
                               track_id=track_id)
    except TimeoutError:
        return (f"{head}: loudness not measured within {int(SOURCE_LOUDNESS_CALL_TIMEOUT_S)} s (the measurement "
                "goes on and is kept; list the takes again for it).", None)
    if not isinstance(answer, dict) or answer.get("status") != "ok":
        code = answer.get("code", "error") if isinstance(answer, dict) else "error"
        message = answer.get("message", "") if isinstance(answer, dict) else str(answer)
        return f"{head}: loudness not measured: {code}: {message}", None
    record = answer.get("loudness") or {}
    lufs = record.get("lufs_i")
    how = "measured now" if answer.get("measured") else "cached"
    if not isinstance(lufs, (int, float)) or isinstance(lufs, bool):
        return f"{head}: loudness not measured ({how} record has no integrated loudness).", None
    measured = f"{head}: {lufs} LUFS integrated, true peak {_db_text(record.get('true_peak_dbtp'), 'dBTP')} ({how})"
    if lufs <= LUFS_FLOOR:
        return (f"{measured}; at ebur128's {LUFS_FLOOR:g} LUFS floor (silent or under 0.4 s), so the takes are not "
                "compared with it.", None)
    return f"{measured}; \"LU vs the source\" below is a take's LUFS minus this (+ is louder).", float(lufs)


def _job_report(ctx: ToolContext, job: Dict[str, Any]) -> str:
    lines = _job_lines(job)
    if job.get("state") in _FINISHED and job.get("take_ids"):
        lines.append("takes:")
        lines.extend(_takes_lines(ctx, job["take_ids"]))
    return "\n".join(lines)


def _get_job(ctx: ToolContext, job_id: str, doing: Optional[str] = None) -> tuple:
    """(job, None) or (None, refusal text). When `_chat_scoped_music(ctx)` is True (foreign
    asker or multi-node group even on owner request), only jobs proposed by this agent in this
    chat are readable, and `not_found` collapses into the same neutral `not_your_job` refusal."""
    label = doing or f"reading job {job_id}"
    scoped = _chat_scoped_music(ctx)
    answer = _service_call(ctx, "get_music_job", job_id=job_id)
    refused = _error_text(answer, label)
    if refused:
        if scoped and isinstance(answer, dict) and answer.get("code") == "not_found":
            return (None, _not_your_job_refusal(label, job_id))
        return (None, refused)
    job = answer["job"]
    if scoped and not _ours_in_this_chat(ctx, job):
        return (None, _not_your_job_refusal(label, job_id))
    return (job, None)


def _guarded(name: str, *, timeout_s: float = SERVICE_CALL_TIMEOUT_S):
    """Owner check, then the body; a service that cannot be reached is said in words."""
    def wrap(fn):
        def run(ctx: ToolContext, *args: Any, **kwargs: Any) -> str:
            refused = _not_owner(ctx, name)
            if refused:
                return refused
            try:
                return fn(ctx, *args, **kwargs)
            except _Unavailable as exc:
                return f"⚠️ {name}: {exc}."
            except TimeoutError:
                return f"⚠️ {name}: the music service did not answer within {int(timeout_s)} s."
        run.__name__ = fn.__name__
        run.__doc__ = fn.__doc__
        run.__wrapped__ = fn  # the registry's alias resolver reads the real signature
        return run
    return wrap


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@_guarded("music_capabilities")
def music_capabilities(ctx: ToolContext) -> str:
    """What the music service can do now: engines, their state and limits, the job params."""
    answer = _service_call(ctx, "get_music_capabilities")
    refused = _error_text(answer, "reading the music capabilities")
    if refused:
        return refused
    report = answer.get("capabilities") or {}
    limits = (report.get("limits") or {}).get("generate_from_text")
    view = {
        "default_engine": report.get("default_engine"),
        "engines": report.get("engines"),
        "generate_from_text": (report.get("job_types") or {}).get(js.GENERATE_FROM_TEXT),
        "params_limits": limits,
        "engine_choice_rules": report.get("engine_choice_rules"),
        "edit": (report.get("job_types") or {}).get(EDIT),
        "edit_actions": report.get("actions"),
        "edit_limits": (report.get("limits") or {}).get("edit"),
        "song_jobs": {t: (report.get("job_types") or {}).get(t) for t in js.SONG_TYPES},
        "song_limits": (report.get("limits") or {}).get("song"),
        "separate_vocals": (report.get("job_types") or {}).get(js.SEPARATE_VOCALS),
    }
    return json.dumps(view, ensure_ascii=False, default=str)


# The style as the approval card quotes it; the card's whole line stays short enough to read.
APPROVAL_STYLE_CHARS = 80


def _eta_is_upper_bound(params: Dict[str, Any]) -> bool:
    """Whether the job's expected time is a cap-based estimate, read by the person as "up to":
    YuE2's is (`music_expected_s` never exceeds the duration cap)."""
    try:
        return js.engine_of(params) == js.ENGINE_YUE2
    except Exception:
        return False


def _short_cap_card_text(job_type: str, params: Dict[str, Any]) -> str:
    """The short form of the agent's cut-song warning (`_short_cap_text`), for the approval card, or "": the
    person sees it before the job is made and can refuse a song that will be cut off. Same figures
    (`job_schemas.yue2_cap_warning`)."""
    try:
        warn = js.yue2_cap_warning(job_type, params)
    except Exception:
        return ""
    if not warn:
        return ""
    fits = warn["cap_that_fits_s"]
    hold = f"; a cap of {fits:g} s would hold it" if fits is not None else ""
    return (f"The lyrics are longer than the cap: {warn['sung_lines']} sung lines need about "
            f"{warn['estimate_s']:g} s by DPC's estimate and the cap is {warn['cap_s']:g} s, so the song will be "
            f"cut off and its end not sung{hold}.")


def _approval_about(job_type: str, params: Dict[str, Any]) -> str:
    """What the approval card asks (D47), in the person's terms: run one job on the GPU, its type,
    style, number of takes, sung or instrumental, engine, and about how long it takes on the card."""
    style = " ".join(str(params.get("style") or "").split())
    if len(style) > APPROVAL_STYLE_CHARS:
        style = style[:APPROVAL_STYLE_CHARS - 1].rstrip() + "…"
    variants = params.get("variants") or js.VARIANTS_DEFAULT
    takes = f"{variants} take" + ("" if variants == 1 else "s")
    sung = "instrumental" if not str(params.get("lyrics") or "").strip() else "with lyrics"
    duration = _duration_s(params)
    long = f", {duration:g} s long" if duration else ""
    engine = params.get("engine") or "default engine"
    if engine == js.ENGINE_ACEMUSIC:   # its licence asks for the credit wherever music is made (section 3)
        engine = "ACE Music V1 Flash on audio.cpp (ACE Music: https://acemusic.ai)"
    try:
        eta = js.music_expected_s(params)
    except Exception:
        eta = None
    # YuE2's time is a cap-based estimate (the song cannot outrun its duration cap), so the card
    # reads it as an upper bound; no other engine has an estimate (follow-up 13, Zcode P3).
    on_card = (f"up to {int(round(eta))} s on the GPU" if eta and _eta_is_upper_bound(params)
               else f"about {int(round(eta))} s on the GPU" if eta else "time on the GPU not known")
    line = (f"Run a music job on the GPU: {job_type}, \"{style or '(no style)'}\", {takes}, {sung}{long}, "
            f"{engine}, {on_card}")
    short = _short_cap_card_text(job_type, params)
    return f"{line}. {short}" if short else line


# The lyrics as the approval card quotes them: their start, so the person sees what is sung.
APPROVAL_LYRICS_CHARS = 120


def _duration_s(params: Dict[str, Any]) -> Optional[float]:
    try:
        value = params.get("duration_s")
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


EDIT = "edit"
_EDIT_TOP_KEYS = ("track_id", "action", "region", "text")


def _split_edit(params: Dict[str, Any]) -> tuple:
    """`(edit args for the service, the edit's own params, refusal or None)` of an `edit` request whose
    params carry `track_id`, `action`, `region` and `text` beside the edit params."""
    args = {"track_id": params.get("track_id"), "action": params.get("action"), "region": params.get("region"),
            "prompt": params.get("text")}
    rest = {k: v for k, v in params.items() if k not in _EDIT_TOP_KEYS}
    if not isinstance(args["track_id"], str) or not args["track_id"]:
        return args, rest, "params.track_id (a library track id, see music_list_library) is required"
    if args["action"] not in re_.BUILT_ACTIONS:
        return args, rest, f"params.action must be one of {', '.join(re_.BUILT_ACTIONS)}"
    if not isinstance(args["region"], dict):
        return args, rest, "params.region {t_start, t_end} in seconds is required"
    if args["prompt"] is not None and not isinstance(args["prompt"], str):
        return args, rest, "params.text must be text"
    return args, rest, None


def _edit_about(args: Dict[str, Any], params: Dict[str, Any]) -> str:
    words = re_.region_words(args["action"], args["region"])
    takes = re_.takes_for(args["action"])
    gpu = "on the GPU (ACE-Step 1.5 repaint on audio.cpp)" if args["action"] in re_.REPAINT_ACTIONS else "no GPU (DPC fades it out)"
    return f"Edit library track {args['track_id']}: {words}, {takes} take{'s' if takes != 1 else ''}, {gpu}"


def _edit_parts(args: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """The card's parts of an edit: the action and the region (in seconds and as text), the track, the takes."""
    region = args["region"]
    return {"type": EDIT, "action": args["action"], "track_id": args["track_id"],
            "region": {"t_start": region.get("t_start"), "t_end": region.get("t_end")},
            "region_text": re_.region_words(args["action"], region), "variants": re_.takes_for(args["action"]),
            "uses_gpu": args["action"] in re_.REPAINT_ACTIONS, "text": args.get("prompt") or None,
            "style": " ".join(str(params.get("caption") or "").split()) or None}


SONG_MODE_WORDS = {js.GENERATE_SIMILAR: "a new song in the same style as",
                   js.COVER: "a cover (same melody, new arrangement) of",
                   js.GENERATE_FROM_LYRICS: "a new song from the lyrics of"}
_ENGINE_WORDS = {js.ENGINE_ACESTEP: "ACE-Step 1.5 (audio.cpp)", js.ENGINE_YUE2: "YuE2 (audio.cpp)"}


def _song_split(params: Dict[str, Any]) -> tuple:
    """`(service args, the song's own params, refusal or None)` of a song request whose params carry
    `track_id` beside the song params."""
    rest = {k: v for k, v in params.items() if k != "track_id"}
    tid = params.get("track_id")
    if not isinstance(tid, str) or not tid:
        return {}, rest, "params.track_id (the source: a library track id, see music_list_library) is required"
    return {"track_id": tid}, rest, None


def _separate_split(params: Dict[str, Any]) -> tuple:
    if "variants" in params:
        return {}, dict(params), "separate_vocals takes no variants (it always outputs vocal and accompaniment stems)"
    rest = {k: v for k, v in params.items() if k != "track_id"}
    tid = params.get("track_id")
    if not isinstance(tid, str) or not tid:
        return {}, rest, "params.track_id (a local library track id, see music_list_library) is required"
    return {"track_id": tid}, rest, None


def _separate_about(params: Dict[str, Any], *, on_gpu: bool = True) -> str:
    title = params.get("source_title") or params.get("source_track_id")
    tid = params.get("source_track_id")
    where = "on the GPU" if on_gpu else "on the CPU (no GPU card lease)"
    return (f"Run vocal separation {where}: separate \"{title}\" (library track {tid}) into "
            "2 lossless FLAC takes (vocal + accompaniment, Mel-Band RoFormer, MIT)")


def _separate_parts(params: Dict[str, Any], *, on_gpu: bool = True,
                    engine: str = "audio.cpp") -> Dict[str, Any]:
    return {
        "type": js.SEPARATE_VOCALS,
        "source_track_id": params.get("source_track_id"),
        "source_title": params.get("source_title"),
        "variants": 2,
        "stems": list(js.STEMS),
        "engine": engine,
        "uses_gpu": on_gpu,
    }


def _song_about(job_type: str, params: Dict[str, Any]) -> str:
    """The card's line for a song job: the mode, the source by title and id, what of the source goes
    in, the caption, the takes and the engine."""
    style = " ".join(str(params.get("caption") or "").split())
    if len(style) > APPROVAL_STYLE_CHARS:
        style = style[:APPROVAL_STYLE_CHARS - 1].rstrip() + "…"
    variants = params.get("variants") or js.VARIANTS_DEFAULT
    uses = []
    if job_type == js.COVER:
        uses.append("its audio (melody" + (" and lyrics" if params.get("lyrics_mode") == "reuse" else "") + ")")
    elif job_type == js.GENERATE_SIMILAR and params.get("engine") == js.ENGINE_YUE2:
        sec = params.get("source_section") or {}
        uses.append(f"its audio codes from {sec.get('start_s', 0):g} to {sec.get('end_s', 0):g} s as the opening "
                    "(cut off each take)")
        if params.get(js.SECTION_WORDS_FIRST) is True and params.get("lyrics"):
            uses.append("the words Whisper hears in that opening, sung before the lyrics")
        if not (params.get("caption") or "").strip() or params.get("keep_from_source"):
            uses.append("a description of it by the audio describer")
    elif params.get("reference") == "audio":
        uses.append("its audio as a timbre reference")
    if job_type != js.COVER and params.get("lyrics_mode") == "reuse":
        uses.append("its lyrics")
    used = f", using {' and '.join(uses)}" if uses else ""
    engine = _ENGINE_WORDS.get(params.get("engine"), params.get("engine") or "default engine")
    line = (f"Run a music job on the GPU: {SONG_MODE_WORDS.get(job_type, job_type)} \"{params.get('source_title')}\" "
            f"(library track {params.get('source_track_id')}){used}; style \"{style or '(none)'}\", "
            f"{variants} take{'' if variants == 1 else 's'}, {engine}")
    short = _short_cap_card_text(job_type, params)
    return f"{line}. {short}" if short else line


def _song_parts(job_type: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """The same request in parts for the interface's card: the from-text parts plus the source and mode."""
    lyrics = params.get("lyrics") or []
    parts = _approval_parts(job_type, {**params, "style": params.get("caption"),
                                       "lyrics": "\n".join(lyrics) if lyrics else None})
    parts.update({"source_track_id": params.get("source_track_id"), "source_title": params.get("source_title"),
                  "mode": job_type, "relation": js.SONG_RELATIONS.get(job_type),
                  "lyrics_mode": params.get("lyrics_mode"), "reference": params.get("reference")})
    return parts


def _approval_parts(job_type: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """The same request in parts, for the interface's card (`music` on schedule_approval_request):
    type, style, variants, instrumental and its twin has_lyrics, engine, duration_s, eta_seconds,
    eta_is_upper_bound (YuE2: the time is a cap-based estimate, "up to"), short_cap_warning (one sentence, only
    when a YuE2 song's lyrics need more than its cap: the person can refuse a song that will be cut off) and
    lyrics_excerpt (the lyrics' first APPROVAL_LYRICS_CHARS characters, only when there are
    lyrics)."""
    try:
        eta = js.music_expected_s(params)
    except Exception:
        eta = None
    lyrics = " ".join(str(params.get("lyrics") or "").split())
    parts = {
        "type": job_type,
        "style": " ".join(str(params.get("style") or "").split()),
        "variants": params.get("variants") or js.VARIANTS_DEFAULT,
        "instrumental": not lyrics,
        "has_lyrics": bool(lyrics),
        "engine": params.get("engine") or None,
        "duration_s": _duration_s(params),
        "eta_seconds": int(round(eta)) if eta else None,
        # YuE2's time is an upper bound (cap-based), the card says "up to" (follow-up 13).
        "eta_is_upper_bound": bool(eta) and _eta_is_upper_bound(params),
    }
    if lyrics:
        parts["lyrics_excerpt"] = (lyrics if len(lyrics) <= APPROVAL_LYRICS_CHARS
                                   else lyrics[:APPROVAL_LYRICS_CHARS - 1].rstrip() + "…")
    short = _short_cap_card_text(job_type, params)
    if short:
        parts["short_cap_warning"] = short
    return parts


def _turn_jobs(jobs: List[Dict[str, Any]], agent_id: str, turn_id: str) -> List[Dict[str, Any]]:
    out = []
    for job in jobs:
        rb = js.requested_by_of(job)
        # An `unsupported` job counts as well (follow-up 12): core's turn cap counts it too.
        if (rb.get("kind") == js.REQUESTER_AGENT and rb.get("agent_id") == agent_id
                and rb.get("turn_id") == turn_id):
            out.append(job)
    return out


def _active_jobs(jobs: List[Dict[str, Any]], agent_id: str) -> List[Dict[str, Any]]:
    return [j for j in jobs if j.get("state") in _UNFINISHED
            and js.requested_by_of(j).get("kind") == js.REQUESTER_AGENT
            and js.requested_by_of(j).get("agent_id") == agent_id]


def _limit_of(ctx: ToolContext, method: str) -> Optional[int]:
    fn = getattr(getattr(ctx, "dpc_service", None), method, None)
    try:
        return int(fn()) if fn is not None else None
    except Exception:
        return None


def _after_propose_hint(job: Dict[str, Any]) -> str:
    delay = check_back_delay_s(job)
    alias = _local_alias_held()
    if job.get("state") != js.QUEUED:
        return ""
    if alias:
        return (f"This turn runs on the local model '{alias}' and holds the card, so the job starts "
                f"after this turn ends, and not before: music_wait and music_check would only say queued. "
                f"End this turn now. A check_back is how you see the job: schedule one "
                f"(schedule_task, task_type check_back, task_data with \"music_job_id\": "
                f"\"{job.get('id')}\") in about {delay} s, then end the turn.")
    return (f"Use music_wait to wait for it, or schedule a check_back (task_data with "
            f"\"music_job_id\": \"{job.get('id')}\") in about {delay} s.")


def _short_cap_text(job: Dict[str, Any]) -> str:
    """The warning an agent reads when the job's lyrics need more than its `duration_s` cap, or "".
    YuE2 sings until the text ends or the cap comes, whichever is first, so the lines past the cap
    are never sung (a take that stops at the cap with the last chorus unsung). Said in the propose
    answer, at the moment the agent decides; the figures are `job_schemas.yue2_cap_warning`'s."""
    warn = js.yue2_cap_warning(job.get("type") or js.GENERATE_FROM_TEXT, job.get("params"))
    if not warn:
        return ""
    fits = warn["cap_that_fits_s"]
    if fits is not None:
        advice = f"A duration_s of {fits:g} would fit the text."
    else:
        advice = (f"Even the longest cap, {js.YUE2_DURATION_MAX_S:g} s, is below the estimate, which runs long on "
                  f"short lines: ask for {js.YUE2_DURATION_MAX_S:g} s and read the take's QC line (it says when the "
                  "cap was reached), or shorten the lyrics or split the song into two jobs.")
    return (f"⚠️ The lyrics are longer than the cap. {warn['sung_lines']} sung lines are about "
            f"{warn['estimate_s']:g} s by DPC's estimate ({js.YUE2_INTRO_S:g} s intro plus "
            f"{js.YUE2_SECONDS_PER_LINE:g} s a line; it may run long), and this job's duration_s cap is "
            f"{warn['cap_s']:g} s. YuE2 stops at the cap, so the lines past it are not sung: the song is cut "
            f"off, and its ending is lost. {advice} A higher cap costs nothing when the text is shorter: "
            f"YuE2 ends the song when the text ends. To change it, cancel this job (music_cancel_job "
            f"{job.get('id')}) and propose it again in your next turn (a turn proposes one job) with the new "
            "duration_s.")


@_guarded("music_propose_job")
def music_propose_job(ctx: ToolContext, type: Optional[str] = None, params: Any = None,
                      idempotency_key: Optional[str] = None, request: Any = None,
                      title: Optional[str] = None, compute: Any = None) -> str:
    """Propose one music job, after the person approves it. `type` is required: a call that leaves it
    out is refused, not read as generate_from_text. `compute` runs it on an engine another
    node shares (a `compute_sources` entry, ADR-054 Amendment 1): the same card asks the person."""
    kinds = ', '.join((js.GENERATE_FROM_TEXT, EDIT, js.SEPARATE_VOCALS) + js.SONG_TYPES)
    # A `type` written inside params is the common slip (the schema shows `type` beside params): said
    # in those words, whether or not the right one is also given.
    peek = params
    if isinstance(peek, str):
        try:
            peek = json.loads(peek)
        except ValueError:
            peek = None
    if isinstance(peek, dict) and "type" in peek:
        return (f"⚠️ music_propose_job: type is an argument beside params, not inside it: call it with "
                f"type (one of {kinds}) and params as two arguments. Nothing was proposed.")
    if type is None:
        return (f"⚠️ music_propose_job: type is required, an argument beside params: one of {kinds}. "
                "Nothing was proposed.")
    if type not in (js.GENERATE_FROM_TEXT, EDIT, js.SEPARATE_VOCALS) + js.SONG_TYPES:
        return f"⚠️ music_propose_job: type must be one of {kinds}; nothing was proposed."
    if isinstance(compute, str):
        try:
            compute = json.loads(compute)
        except ValueError:
            return "⚠️ music_propose_job: compute must be {kind, node_id}; nothing was proposed."
    if compute is not None:
        if type != js.GENERATE_FROM_TEXT:
            return ("⚠️ music_propose_job: only a generate_from_text job runs on another node's engine; "
                    "nothing was proposed.")
        try:
            compute = js.check_compute(compute)
        except js.ParamsError as exc:
            return f"⚠️ music_propose_job: {exc.message}; nothing was proposed."
    on_node = {"compute": compute} if compute is not None else {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            return "⚠️ music_propose_job: params must be an object; nothing was proposed."
    if not isinstance(params, dict):
        return "⚠️ music_propose_job: params must be an object; nothing was proposed."
    owner_asked = _owner_asked(ctx)
    req_data: Optional[Dict[str, Any]] = None
    if request is not None:
        if isinstance(request, str):
            try:
                request = json.loads(request)
            except ValueError:
                return (PRE_CARD_REFUSAL_FOR_OTHERS if not owner_asked else
                        "⚠️ music_propose_job: request must be an object; nothing was proposed.")
        if not isinstance(request, dict):
            return (PRE_CARD_REFUSAL_FOR_OTHERS if not owner_asked else
                    "⚠️ music_propose_job: request must be an object; nothing was proposed.")
        req_data = dict(request)
    if isinstance(title, str) and title.strip():
        req_data = dict(req_data or {})
        if not isinstance(req_data.get("title"), str) or not req_data["title"].strip():
            req_data["title"] = title
    msg_id = str(_message_id()).strip()
    if msg_id:
        req_data = dict(req_data or {})
        req_data["message_id"] = msg_id
    elif req_data is not None:
        req_data.pop("message_id", None)
    if req_data is not None:
        try:
            req_data = js.check_request(req_data)
        except js.ParamsError as exc:
            if not owner_asked:
                return PRE_CARD_REFUSAL_FOR_OTHERS
            return f"⚠️ music_propose_job: {exc.message}; nothing was proposed."
    edit_args: Dict[str, Any] = {}
    if type == EDIT:
        edit_args, params, problem = _split_edit(params)
        if problem:
            return f"⚠️ music_propose_job: {problem}; nothing was proposed."
    elif type in js.SONG_TYPES:
        edit_args, params, problem = _song_split(params)
        if problem:
            return f"⚠️ music_propose_job: {problem}; nothing was proposed."
    elif type == js.SEPARATE_VOCALS:
        edit_args, params, problem = _separate_split(params)
        if problem:
            return f"⚠️ music_propose_job: {problem}; nothing was proposed."
    who = _requested_by(ctx)
    turn_id = who.get("turn_id")
    if not who.get("agent_id") or not turn_id:
        return "⚠️ music_propose_job runs only inside an agent turn; nothing was proposed."
    scoped = _chat_scoped_music(ctx)
    effective_lyrics_mode = params.get("lyrics_mode") or js.SONG_DEFAULT_LYRICS_MODE.get(type)
    if (type in js.SONG_TYPES and scoped and effective_lyrics_mode == "reuse"
            and params.get("lyrics") is not None):
        # Lines given under `reuse` are compared with the track's stored lyrics (core's
        # `reuse_lyrics_differ`): an answer either way would tell someone other than the owner
        # what the owner's lyrics say (P2-6). Check before idempotency_key so a guessed key
        # paired with lyrics cannot distinguish a taken key from a free one.
        return ("⚠️ music_propose_job: with lyrics_mode reuse from this chat, leave lyrics out: "
                "the track's stored lyrics are used. Nothing was asked or proposed.")

    # A repeat in this turn, or a cap already reached, is answered before anyone is asked:
    # a question whose "yes" cannot make a job is not put to the person (D45, D47).
    listed = _service_call(ctx, "list_music_jobs")
    refused = _error_text(listed, "reading the music jobs")
    if refused:
        return refused
    jobs = listed.get("jobs") or []
    keyed = [j for j in jobs if j.get("idempotency_key") == idempotency_key] if idempotency_key else []
    same = [j for j in keyed if _mine(ctx, j, who)]
    if same:
        return ("This idempotency_key already names a job; no new job was made and nothing was asked.\n"
                + "\n".join(_job_lines(same[0])))
    in_turn = [j for j in _turn_jobs(jobs, who["agent_id"], turn_id) if _mine(ctx, j, who)]
    turn_max = _limit_of(ctx, "_music_turn_jobs_max")
    if turn_max is not None and len(in_turn) >= turn_max:
        latest = in_turn[-1]
        return (f"This turn already proposed {len(in_turn)} music job(s), at most {turn_max} per turn; "
                f"no new job was made and nothing was asked. The turn's job:\n"
                + "\n".join(_job_lines(latest)) + "\n" + _after_propose_hint(latest)).rstrip()
    if keyed:
        # The key is looked up in jobs that belong to this agent in this chat (or this exact
        # chatless turn) only (P2-6). Core's key space is one for all chats, so a key another
        # chat, another agent, the person, or a legacy job without conversation_id already used
        # is refused without leaking that job; a chat-scoped turn (foreign or multi-node group)
        # gets the same pre-card refusal as any other refusal so a guessed key cannot probe
        # other chats with 0 cards.
        # Checked after `turn_max` so a turn that already proposed its limit cannot distinguish
        # a taken other-chat key from a free key with 0 cards.
        return KEY_NOT_YOURS_REFUSAL if not scoped else PRE_CARD_REFUSAL_FOR_OTHERS
    queue_max = _limit_of(ctx, "_music_agent_queue_max")
    active = _active_jobs(jobs, who["agent_id"])
    if queue_max is not None and len(active) >= queue_max:
        if scoped:
            return PRE_CARD_REFUSAL_FOR_OTHERS
        return (f"⚠️ music_propose_job refused: requester_queue_full: {len(active)} of this agent's music "
                f"job(s) are queued or running, at most {queue_max} at once. Nothing was asked or proposed.")

    # Everything core would refuse, and a job core would make `unsupported`, is answered before
    # anyone is asked (follow-up 12, Zcode #68 P2): core's own checks, with no job made.
    checked = _service_call(ctx, "check_music_job", type=type, params=params,
                            idempotency_key=idempotency_key or None, requested_by=who,
                            request=req_data, **edit_args, **on_node)
    refused = _error_text(checked, "music_propose_job")
    if refused:
        if not owner_asked:
            # Before the job card nothing of the owner's library, engines, adapters/paths, or
            # job list reaches a turn someone else asked for (P2-6).
            return PRE_CARD_REFUSAL_FOR_OTHERS
        code = checked.get("code") if isinstance(checked, dict) else None
        if code == "idempotency_conflict":
            # The key names a job made elsewhere with other params; its id is not this chat's to see.
            return KEY_NOT_YOURS_REFUSAL if not scoped else PRE_CARD_REFUSAL_FOR_OTHERS
        if scoped and code == "requester_queue_full":
            return PRE_CARD_REFUSAL_FOR_OTHERS
        return refused + " Nothing was asked or proposed."
    if checked.get("repeat"):
        repeat = checked["repeat"]
        if not _mine(ctx, repeat, who):
            return REPEAT_NOT_YOURS_REFUSAL if not scoped else PRE_CARD_REFUSAL_FOR_OTHERS
        return ("This request repeats a job already made; no new job was made and nothing was asked.\n"
                + "\n".join(_job_lines(repeat)))
    final = checked.get("params") if isinstance(checked.get("params"), dict) else params

    # The person's consent first, through schedule_task's machinery (D47). Stop while the card
    # is up withdraws it: a "yes" after Stop makes no job (follow-up 12, Zcode #68 P3).
    from .core import _await_schedule_approval
    from ..owner_approval import GPU_CARD_COST_LINE
    if type == EDIT:
        about, parts = _edit_about(edit_args, final), _edit_parts(edit_args, final)
        card = {"cost": GPU_CARD_COST_LINE} if edit_args["action"] in re_.REPAINT_ACTIONS else {}
    elif type in js.SONG_TYPES:
        about, parts, card = _song_about(type, final), _song_parts(type, final), {"cost": GPU_CARD_COST_LINE}
    elif type == js.SEPARATE_VOCALS:
        # Vocal separation runs on audio.cpp (Mel-Band RoFormer, ADR-058): on the card when a usable GPU is
        # present, or on the CPU otherwise (reported as `uses_card`).
        caps = _service_call(ctx, "get_music_capabilities")
        report = (caps.get("capabilities") if isinstance(caps, dict) else None) or {}
        sv = (report.get("job_types") or {}).get(js.SEPARATE_VOCALS) if isinstance(report, dict) else None
        on_gpu = bool(sv.get("uses_card", True)) if isinstance(sv, dict) else True
        about = _separate_about(final, on_gpu=on_gpu)
        parts = _separate_parts(final, on_gpu=on_gpu, engine="audio.cpp")
        card = {"cost": GPU_CARD_COST_LINE} if on_gpu else {}
    else:
        about, parts, card = _approval_about(type, final), _approval_parts(type, final), {"cost": GPU_CARD_COST_LINE}
    if compute is not None:
        # The card names the other node, whose GPU the job uses (Amendment 1: the same card as a local job).
        about = about.replace("Run a music job on the GPU:", f"Run a music job on the GPU of node {compute['node_id']}:", 1)
        parts = {**parts, "compute": dict(compute)}
    approved, reason = _await_schedule_approval(
        ctx, task_type="music_job", when="now", about=about,
        music=parts, void_on_stop=True,
        card=card)  # ADR-053 2.6: the card states the cost
    if not approved:
        return f"⚠️ The music job was not proposed: {reason}. No job was made."
    # Stop or Kill pressed after the "yes" (while the answer was on its way, or in the moment
    # since) makes no job either (follow-up 13, Zcode P3).
    if _turn_stopped(ctx):
        return "⚠️ The music job was not proposed: the turn was stopped. No job was made."

    # What the loop's Stop reads (D48), written before the job exists: a Stop landing during
    # the call below still finds the job it made.
    _ctx_dict(ctx, "_music_turns")[turn_id] = who["agent_id"]
    answer = _service_call(ctx, "propose_music_job", type=type, params=params,
                           idempotency_key=idempotency_key or None, requested_by=who,
                           request=req_data, **edit_args, **on_node)
    refused = _error_text(answer, "music_propose_job")
    if refused:
        if isinstance(answer, dict):
            code = answer.get("code")
            if code == "idempotency_conflict":
                return KEY_NOT_YOURS_REFUSAL if not scoped else PRE_CARD_REFUSAL_FOR_OTHERS
            if scoped and code == "requester_queue_full":
                return PRE_CARD_REFUSAL_FOR_OTHERS
        return refused + " No job was made."
    job = answer["job"]
    if not _mine(ctx, job, who):
        # A key another chat took between the check and now: core answered with that job.
        return REPEAT_NOT_YOURS_REFUSAL
    if _turn_stopped(ctx):
        # The Stop came during the call itself: take the job back at once, not only when the
        # loop ends the turn (this tool may outlive the loop's own cancel).
        try:
            _service_call(ctx, "cancel_music_job", job_id=job.get("id"),
                          reason="the turn was stopped while the job was being made", requested_by=who)
        except Exception:
            log.warning("music_propose_job: cancelling job %s of a stopped turn failed", job.get("id"),
                        exc_info=True)
        return ("⚠️ The turn was stopped while the music job was being made; the job was cancelled "
                f"({job.get('id')}).")
    lines = ["Proposed (approved by the person).", *_job_lines(job)]
    eta = _eta_s(job)
    if eta is not None:
        bound = "up to" if _eta_is_upper_bound(job.get("params") or {}) else "about"
        lines.append(f"expected time on the card: {bound} {int(round(eta))} s once it starts")
    short = _short_cap_text(job)
    if short:
        lines.append(short)
    hint = _after_propose_hint(job)
    if hint:
        lines.append(hint)
    return "\n".join(lines)


@_guarded("music_check")
def music_check(ctx: ToolContext, job_id: str) -> str:
    """One look at a job: its state, what holds the card it waits for, its takes when done."""
    job, refused = _get_job(ctx, job_id)
    return refused if refused else _job_report(ctx, job)


def _waits_behind_this_turn(job: Dict[str, Any], alias: str) -> bool:
    """Whether the job's `card_wait` names this turn's local alias among its holders: a running job
    whose engine child ended waits for the card again (ADR-052 S4) behind the holder of `alias`,
    which this turn holds until it ends. The runner names holders by alias (`holders_in_the_way`)."""
    if job.get("state") not in _UNFINISHED:
        return False
    card_wait = job.get("card_wait")
    holders = card_wait.get("holders") if isinstance(card_wait, dict) else None
    return any(isinstance(h, dict) and h.get("alias") == alias for h in holders or ())


def _self_wait_answer(job: Dict[str, Any], alias: Optional[str]) -> Optional[str]:
    """The self-wait rule (D51, ADR-052 3.5): with a live hold on the local alias `alias`, a job that
    cannot move before this turn ends is answered at once instead of waited for: a queued job, or
    a job of any unfinished state whose `card_wait` names this turn's alias. Else None."""
    if not alias:
        return None
    back = (f"Use check_back in about {check_back_delay_s(job)} s (schedule_task, task_type check_back, "
            f"task_data with \"music_job_id\": \"{job.get('id')}\").")
    if _waits_behind_this_turn(job, alias):
        return (f"job {job.get('id')}: {job.get('state')}; it waits for the card behind this turn (this turn "
                f"runs on the local model '{alias}' and holds the card), so check back after this turn "
                f"ends. {back}")
    if job.get("state") == js.QUEUED:
        return (f"job {job.get('id')}: queued; it starts after this turn ends (this turn runs on the local "
                f"model '{alias}' and holds the card). {back}")
    return None


def _sleep_watching(ctx: ToolContext, seconds: float) -> bool:
    """Sleep up to `seconds`, looking at Stop every STOP_CHECK_S; True when stopped."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if _turn_stopped(ctx):
            return True
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(STOP_CHECK_S, left))


@_guarded("music_wait")
def music_wait(ctx: ToolContext, job_id: str, timeout: int = WAIT_DEFAULT_S) -> str:
    """Wait for a job to finish, by the self-wait rule and within the turn's wait budget."""
    try:
        timeout_s = float(timeout)
    except (TypeError, ValueError):
        timeout_s = float(WAIT_DEFAULT_S)
    timeout_s = max(1.0, min(timeout_s, float(WAIT_MAX_S)))
    spent = _ctx_dict(ctx, "_music_wait_spent")
    turn = _turn_id()
    left = TURN_WAIT_BUDGET_S - spent.get(turn, 0.0)
    if left <= 0:
        return (f"⚠️ music_wait refused: this turn has used its wait budget ({int(TURN_WAIT_BUDGET_S)} s of "
                f"music_wait in all). Use music_check for the state, or schedule a check_back.")

    job, refused = _get_job(ctx, job_id)
    if refused:
        return refused
    # The self-wait rule (D51, ADR-052 3.5): a live hold on a local alias AND a queued job, or a
    # job whose card_wait names that alias, whatever its state.
    answer = _self_wait_answer(job, _local_alias_held())
    if answer:
        return answer

    limit = min(timeout_s, left)
    started = time.monotonic()
    try:
        while True:
            if job.get("state") in _FINISHED:
                return _job_report(ctx, job)
            if _turn_stopped(ctx):
                return "\n".join(_job_lines(job) + ["The wait ended: the turn was stopped."])
            remaining = limit - (time.monotonic() - started)
            if remaining <= 0:
                break
            if _sleep_watching(ctx, min(POLL_INTERVAL_S, remaining)):
                return "\n".join(_job_lines(job) + ["The wait ended: the turn was stopped."])
            job, refused = _get_job(ctx, job_id)
            if refused:
                return refused
            answer = _self_wait_answer(job, _local_alias_held())
            if answer:
                return answer
    finally:
        spent[turn] = spent.get(turn, 0.0) + (time.monotonic() - started)
    lines = _job_lines(job)
    if TURN_WAIT_BUDGET_S - spent.get(turn, 0.0) <= 0:
        lines.append("Still not finished, and this turn's wait budget is now spent: music_wait is refused "
                     f"for the rest of the turn. Schedule a check_back in about {check_back_delay_s(job)} s.")
    else:
        lines.append(f"Still not finished at the end of this wait. Call music_wait again, or schedule a "
                     f"check_back in about {check_back_delay_s(job)} s.")
    return "\n".join(lines)


@_guarded("music_cancel_job")
def music_cancel_job(ctx: ToolContext, job_id: str, reason: Optional[str] = None) -> str:
    """Cancel a job this agent proposed; another's is refused (D46)."""
    doing = f"cancelling job {job_id}"
    scoped = _chat_scoped_music(ctx)
    if scoped:
        _job, refused = _get_job(ctx, job_id, doing=doing)
        if refused:
            return refused
    answer = _service_call(ctx, "cancel_music_job", job_id=job_id, reason=reason or None,
                           requested_by=_requested_by(ctx))
    refused = _error_text(answer, doing)
    if refused:
        if scoped and isinstance(answer, dict) and answer.get("code") in ("not_found", "not_your_job"):
            return _not_your_job_refusal(doing, job_id)
        return refused
    return "\n".join(_job_lines(answer["job"]))


@_guarded("music_list_takes")
def music_list_takes(ctx: ToolContext, job_id: str) -> str:
    """A job's takes by take_id, each with its own file and metadata (D44)."""
    job, refused = _get_job(ctx, job_id, doing=f"listing the takes of job {job_id}")
    if refused:
        return refused
    answer = _service_call(ctx, "list_music_takes", job_id=job_id)
    refused = _error_text(answer, f"listing the takes of job {job_id}")
    if refused:
        return refused
    ids = [t.get("id") for t in answer.get("takes") or [] if t.get("id")]
    if not ids:
        return f"job {job_id} has no takes."
    source = _source_track_id(job)
    if not source:
        return "\n".join(_takes_lines(ctx, ids))
    head, source_lufs = _source_loudness(ctx, source)
    return "\n".join([head, *_takes_lines(ctx, ids, source_lufs)])


@_guarded("music_list_library")
def music_list_library(ctx: ToolContext, query: Optional[str] = None,
                       limit: int = LIBRARY_LIMIT_DEFAULT) -> str:
    """The library's tracks (id, title, artist, album, length, origin) and the person's playlists."""
    try:
        limit = max(1, min(int(limit), LIBRARY_LIMIT_MAX))
    except (TypeError, ValueError):
        limit = LIBRARY_LIMIT_DEFAULT
    scoped = _chat_scoped_music(ctx)
    allowed_jobs: Optional[set] = None
    if scoped:
        allowed_jobs, refused = _allowed_chat_job_ids(ctx, "listing the music library")
        if refused:
            return refused
    answer = _service_call(ctx, "list_music_library")
    refused = _error_text(answer, "listing the music library")
    if refused:
        return refused
    needle = (query or "").strip().lower()
    tracks = []
    for e in answer.get("entries") or []:
        if e.get("hidden"):
            continue
        if scoped and _entry_job_id(e) not in allowed_jobs:
            continue
        row = {k: e.get(k) for k in ("id", "title", "artist", "album", "duration_s", "origin", "missing")
               if e.get(k) is not None}
        if needle and needle not in " ".join(str(row.get(k, "")) for k in ("title", "artist", "album")).lower():
            continue
        tracks.append(row)
    shown = tracks[:limit]
    playlists = []
    if not scoped:
        listed = _service_call(ctx, "list_music_playlists")
        if _error_text(listed, "") is None:
            playlists = [{"id": p.get("id"), "name": p.get("name"), "tracks": len(p.get("track_ids") or [])}
                         for p in listed.get("playlists") or [] if p.get("kind") == "user"]
    return json.dumps({"tracks": shown, "tracks_total": len(tracks), "playlists": playlists},
                      ensure_ascii=False, default=str)


@_guarded("music_get_lyrics")
def music_get_lyrics(ctx: ToolContext, track_id: str) -> str:
    """A library track's stored or local lyrics (no LRCLIB request, D50); synced lines come with their
    `[mm:ss]` start, and the lines squeezed together at the very end are flagged as not sung."""
    if _chat_scoped_music(ctx):
        refused = _verify_track_in_this_chat(ctx, track_id, f"reading the lyrics of {track_id}")
        if refused:
            return refused
    answer = _service_call(ctx, "get_music_lyrics", track_id=track_id)
    refused = _error_text(answer, f"reading the lyrics of {track_id}")
    if refused:
        return refused
    lyrics = answer.get("lyrics")
    if not lyrics:
        return f"track {track_id} has no lyrics."
    stored = [line for line in lyrics.get("lines") or [] if isinstance(line, dict)]
    head = f"lyrics of {track_id} (source {lyrics.get('source')}"
    if lyrics.get("language"):
        head += f", language {lyrics['language']}"
    # Synced lines come with the second each one starts at; the lines squeezed together at the very end
    # are the ones the take never sang (`trailing_unsung_lines`, the rule the QC line uses too).
    unsung = set(trailing_unsung_lines(stored))
    shown = []
    for i, line in enumerate(stored):
        text = str(line.get("text", ""))
        start = line.get("t_start")
        if isinstance(start, (int, float)) and not isinstance(start, bool):
            minutes, seconds = divmod(int(max(0.0, start)), 60)
            text = f"[{minutes:02d}:{seconds:02d}] {text}" + ("  <- not sung" if i in unsung else "")
        shown.append(text)
    body = head + "):\n" + "\n".join(shown)
    if unsung:
        first = stored[min(unsung)]
        count = len([i for i in unsung if not is_section_header(str(stored[i].get("text", "")))])
        body += (f"\n⚠️ {count} line(s) from \"{first.get('text', '')}\" on start within the last second of the "
                 "take: the take ended before them, so they were not sung (or only their first words were).")
    return body


def _prepare_lyrics_args(lyrics: Any, engine: Any) -> Optional[str]:
    """Why these arguments of `music_prepare_lyrics` cannot be checked, or None."""
    if not isinstance(lyrics, str) or not lyrics.strip():
        return "⚠️ music_prepare_lyrics: lyrics is required: the text to check, with its [verse]/[chorus] tags."
    if engine not in js.FROM_TEXT_ENGINES:
        return f"⚠️ music_prepare_lyrics: engine must be one of {', '.join(js.FROM_TEXT_ENGINES)}, got {engine!r}."
    return None


def _prepared_words(rows: Iterable[tuple]) -> Dict[str, Any]:
    """`(line, word, extra)` rows grouped by word and extra, each with the lines it stands on, in order."""
    groups: Dict[tuple, Dict[str, Any]] = {}
    for line, word, extra in rows:
        key = (word.lower(), json.dumps(extra, ensure_ascii=False, sort_keys=True))
        entry = groups.setdefault(key, {"word": word, **extra, "lines": []})
        if line not in entry["lines"]:
            entry["lines"].append(line)
    listed = list(groups.values())
    out: Dict[str, Any] = {"words": listed[:PREPARED_WORDS_MAX]}
    if len(listed) > PREPARED_WORDS_MAX:
        out["not_shown"] = len(listed) - PREPARED_WORDS_MAX
    return out


@_guarded("music_prepare_lyrics")
def music_prepare_lyrics(ctx: ToolContext, lyrics: str, engine: str = js.ENGINE_YUE2) -> str:
    """Check a lyrics text before it is proposed: its stress marks against the Russian dictionary, the
    homographs, the words the dictionary lacks, the meter, and the text with the sure marks added."""
    bad = _prepare_lyrics_args(lyrics, engine)
    if bad:
        return bad
    answer = _service_call(ctx, "prepare_music_lyrics", text=lyrics, language="auto", engine=engine)
    refused = _error_text(answer, "checking the lyrics")
    if refused:
        return refused
    report = answer["report"]
    summary, dictionary = report["summary"], report["dictionary"]
    lines = [ln for ln in report["lines"] if ln["kind"] == "lyric"]
    out: Dict[str, Any] = {
        "dictionary": {k: dictionary.get(k) for k in ("state", "message") if dictionary.get(k)},
        "engine": {"key": engine, "reads_stress_marks": report["engine"]["accepts_marks"]},
        "counts": summary["counts"],
    }
    issues = report["issues"]
    against = [(i["line"], i["word"], {"dictionary_has": i.get("options") or []})
               for i in issues if i["kind"] == "contradicts_dictionary"]
    unusable = [(i["line"], i["word"], {"problem": i["message"]})
                for i in issues if i["kind"] != "contradicts_dictionary"]
    words = [(ln["n"], w) for ln in lines for w in ln["words"]]
    found = {
        "marks_against_the_dictionary": against,
        "unusable_marks": unusable,
        "ambiguous": [(n, w["text"], {"readings": w["options"]}) for n, w in words if w["status"] == "ambiguous"],
    }
    # Without the dictionary every word is unknown: the state above says it once.
    if dictionary["state"] == "ok":
        found["not_in_dictionary"] = [(n, w["text"], {}) for n, w in words if w["status"] == "unknown"]
    for name, rows in found.items():
        if rows:
            out[name] = _prepared_words(rows)
    typical = {s["index"]: s["typical"] for s in report["sections"]}
    off = [{"line": ln["n"], "syllables": ln["syllables"], "section_typical": typical.get(ln["section"])}
           for ln in lines if ln["meter"]["flag"]]
    if off:
        out["lines_off_the_meter"] = off[:PREPARED_WORDS_MAX]
        if len(off) > PREPARED_WORDS_MAX:
            out["lines_off_the_meter_not_shown"] = len(off) - PREPARED_WORDS_MAX
    added = summary["marks_insertable"] if report["engine"]["accepts_marks"] else 0
    out["marks_added"] = added
    if added:
        out["marked_lyrics"] = report["marked_text"]
    return json.dumps(out, ensure_ascii=False)


_DESCRIBE_BATCH_MAX = 20


def _describe_targets_validate(
    track_id: Any = None,
    take_id: Any = None,
    track_ids: Any = None,
    take_ids: Any = None,
    refresh: Any = False,
) -> tuple:
    """Validate single or batch arguments for `music_describe_track`.

    Returns `(targets, refresh_bool, is_batch, None)` on success where `targets` is an ordered
    deduplicated list of `(kind, target_id)` pairs, or `(None, False, False, error_message)` on
    invalid arguments.
    """
    if not isinstance(refresh, bool):
        return None, False, False, "⚠️ music_describe_track: refresh must be true or false."
    if track_id is not None and not isinstance(track_id, str):
        return None, False, False, "⚠️ music_describe_track: track_id must be a string."
    if take_id is not None and not isinstance(take_id, str):
        return None, False, False, "⚠️ music_describe_track: take_id must be a string."
    tid = track_id.strip() if isinstance(track_id, str) else ""
    kid = take_id.strip() if isinstance(take_id, str) else ""
    if tid and kid:
        return None, False, False, "⚠️ music_describe_track: give either track_id or take_id, not both."
    if track_id is not None and track_ids is not None:
        return None, False, False, "⚠️ music_describe_track: give either track_id or track_ids, not both."
    if take_id is not None and take_ids is not None:
        return None, False, False, "⚠️ music_describe_track: give either take_id or take_ids, not both."

    def _clean_list(raw: Any, field: str) -> tuple:
        if raw is None:
            return [], None
        if not isinstance(raw, list):
            return None, f"⚠️ music_describe_track: {field} must be a list of strings."
        out: List[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                return None, f"⚠️ music_describe_track: every entry in {field} must be a non-empty string."
            out.append(item.strip())
        return out, None

    tids_list, err = _clean_list(track_ids, "track_ids")
    if err:
        return None, False, False, err
    kids_list, err = _clean_list(take_ids, "take_ids")
    if err:
        return None, False, False, err

    targets: List[tuple] = []
    seen: set = set()
    raw_pairs = (
        ([("track", tid)] if tid else [])
        + ([("take", kid)] if kid else [])
        + [("track", t) for t in tids_list]
        + [("take", k) for k in kids_list]
    )
    for pair in raw_pairs:
        if pair not in seen:
            seen.add(pair)
            targets.append(pair)

    if not targets:
        if track_ids is not None or take_ids is not None:
            return None, False, False, "⚠️ music_describe_track: give track_id, take_id, track_ids, or take_ids."
        return None, False, False, "⚠️ music_describe_track: give track_id or take_id."
    if len(targets) > _DESCRIBE_BATCH_MAX:
        return (
            None,
            False,
            False,
            f"⚠️ music_describe_track: at most {_DESCRIBE_BATCH_MAX} items can be described in one call "
            f"(got {len(targets)}).",
        )
    is_batch = track_ids is not None or take_ids is not None or len(targets) > 1
    return targets, refresh, is_batch, None


def _describe_track_validate(track_id: Any = None, take_id: Any = None, refresh: Any = False) -> tuple:
    """Validate single-target arguments for `music_describe_track`."""
    targets, do_refresh, _is_batch, err = _describe_targets_validate(
        track_id=track_id, take_id=take_id, refresh=refresh,
    )
    if err:
        return None, None, False, err
    kind, tid = targets[0]
    return kind, tid, do_refresh, None


def _format_description(target_label: str, answer: Dict[str, Any]) -> str:
    """Format a Music Flamingo description record as clean, deterministic text."""
    doc = answer.get("description") or {}
    desc = doc.get("answer") or {}
    cached = "yes" if doc.get("cached") else "no"
    model = doc.get("model") or ""
    alias = doc.get("alias") or ""
    model_part = f"{model} ({alias})" if model and alias and model != alias else (model or alias or "unknown")
    if doc.get("whole"):
        coverage = "whole"
    else:
        wins = doc.get("windows") or []
        spans = ", ".join(
            f"{w.get('start_s')}–{w.get('end_s')} s"
            for w in wins if isinstance(w, dict)
        )
        coverage = f"windows: {spans}" if spans else "windows: unknown"
    lines = [
        f"{target_label} (cached: {cached}, model: {model_part}, coverage: {coverage})",
    ]
    for key, label in (
        ("vocals", "vocals"),
        ("genre", "genre"),
        ("mood", "mood"),
        ("bpm", "bpm"),
        ("key", "key"),
        ("time_signature", "time_signature"),
    ):
        val = desc.get(key)
        if val is not None and val != "":
            lines.append(f"{label}: {val}")
    for key in ("instruments", "tags"):
        items = desc.get(key)
        if isinstance(items, list) and items:
            lines.append(f"{key}: {', '.join(str(x) for x in items)}")
    if desc.get("style"):
        lines.append(f"style: {desc['style']}")
    if doc.get("caveat"):
        lines.append(f"caveat: {doc['caveat']}")
    return "\n".join(lines)


@_guarded("music_describe_track", timeout_s=DESCRIBE_SERVICE_CALL_TIMEOUT_S)
def music_describe_track(ctx: ToolContext, track_id: Optional[str] = None,
                         take_id: Optional[str] = None, refresh: bool = False,
                         track_ids: Optional[List[str]] = None,
                         take_ids: Optional[List[str]] = None) -> str:
    """Hear what library tracks or generated takes sound like via Music Flamingo (description only)."""
    targets, do_refresh, is_batch, err = _describe_targets_validate(
        track_id=track_id, take_id=take_id, track_ids=track_ids, take_ids=take_ids, refresh=refresh,
    )
    if err:
        return err
    if _chat_scoped_music(ctx):
        for kind, tid in targets:
            doing = f"describing {kind} {tid}"
            if kind == "track":
                refused = _verify_track_in_this_chat(ctx, tid, doing)
            else:
                _take, refused = _verify_take_in_this_chat(ctx, tid, doing)
            if refused:
                return refused

    from ...managers.llama_server_supervisor import a_card_borrow, waiting_for_the_card_at_most

    if not is_batch and len(targets) == 1:
        kind, tid = targets[0]
        target_label = f"{kind} {tid}"
        doing = f"describing {target_label}"
        method = "describe_music_track" if kind == "track" else "describe_music_take"
        key = "track_id" if kind == "track" else "take_id"
        with a_card_borrow(), waiting_for_the_card_at_most(DESCRIBE_TOOL_TIMEOUT_S, "the tool's own timeout"):
            answer = _service_call(
                ctx, method,
                timeout=DESCRIBE_SERVICE_CALL_TIMEOUT_S,
                **{key: tid, "refresh": do_refresh},
            )
        refused = _error_text(answer, doing)
        if refused:
            return refused
        return _format_description(target_label, answer)

    parts: List[str] = []
    deadline = time.monotonic() + DESCRIBE_SERVICE_CALL_TIMEOUT_S
    total = len(targets)
    with a_card_borrow(), waiting_for_the_card_at_most(DESCRIBE_TOOL_TIMEOUT_S, "the tool's own timeout"):
        for idx, (kind, tid) in enumerate(targets, 1):
            hold = current_card_hold()
            if _turn_stopped(ctx) or (hold is not None and hold.taken_out):
                parts.append(f"Stopped by user — skipped remaining {total - idx + 1} item(s).")
                break
            rem = deadline - time.monotonic()
            if rem <= 1.0:
                parts.append(
                    f"⚠️ music_describe_track: time budget exhausted — skipped remaining {total - idx + 1} item(s)."
                )
                break
            ctx.emit_progress(f"Describing {kind} {tid} ({idx}/{total})...")
            method = "describe_music_track" if kind == "track" else "describe_music_take"
            key = "track_id" if kind == "track" else "take_id"
            answer = _service_call(ctx, method, timeout=rem, **{key: tid, "refresh": do_refresh})
            target_label = f"{kind} {tid}"
            refused = _error_text(answer, f"describing {target_label}")
            parts.append(refused if refused else _format_description(target_label, answer))
            hold = current_card_hold()
            if idx < total and (_turn_stopped(ctx) or (hold is not None and hold.taken_out)):
                parts.append(f"Stopped by user — skipped remaining {total - idx} item(s).")
                break
    return "\n\n---\n\n".join(parts)


@_guarded("music_playlist_add")
def music_playlist_add(ctx: ToolContext, playlist_id: str, track_ids: Optional[List[str]] = None,
                       take_id: Optional[str] = None) -> str:
    """Add library tracks, or a take's library track, to the end of one of the person's playlists."""
    scoped = _chat_scoped_music(ctx)
    wanted = [t for t in (track_ids or []) if isinstance(t, str) and t]
    take_id = take_id.strip() if isinstance(take_id, str) else take_id
    if not wanted and not take_id:
        return "⚠️ music_playlist_add: give track_ids or take_id; nothing was added."
    pid = str(playlist_id or "").strip() or "(unknown)"
    if scoped:
        # User playlists belong to the owner's personal library (no conversation_id field),
        # so chat-scoped turns cannot read, probe, or mutate any playlist.
        return _not_your_playlist_refusal(f"adding to playlist {pid}", pid)
    if take_id:
        answer = _service_call(ctx, "get_music_take", take_id=take_id)
        refused = _error_text(answer, f"reading take {take_id}")
        if refused:
            return refused
        take = answer["take"]
        lib_id = take.get("library_track_id")
        if not lib_id:
            return f"⚠️ take {take_id} is not in the library yet; nothing was added."
        wanted.append(lib_id)
    listed = _service_call(ctx, "list_music_playlists")
    refused = _error_text(listed, "reading the playlists")
    if refused:
        return refused
    playlist = next((p for p in listed.get("playlists") or [] if p.get("id") == pid), None)
    if playlist is None or playlist.get("kind") != "user":
        return f"⚠️ {pid} is not one of the person's playlists; nothing was added."
    current = list(playlist.get("track_ids") or [])
    added = [t for t in dict.fromkeys(wanted) if t not in current]
    if not added:
        return f"playlist {pid} already has those tracks."
    answer = _service_call(ctx, "update_music_playlist", playlist_id=pid, track_ids=current + added)
    refused = _error_text(answer, f"adding to playlist {pid}")
    if refused:
        return refused
    return f"added {len(added)} track(s) to playlist '{answer['playlist'].get('name')}' ({pid})."


def _one_target(name: str, track_id: Any, take_id: Any) -> tuple:
    """`(kind, id, None)` for exactly one of `track_id` / `take_id`, else `(None, None, refusal)`."""
    tid = track_id.strip() if isinstance(track_id, str) else track_id
    kid = take_id.strip() if isinstance(take_id, str) else take_id
    if (tid is not None and not isinstance(tid, str)) or (kid is not None and not isinstance(kid, str)):
        return None, None, f"⚠️ {name}: track_id and take_id must be strings."
    if tid and kid:
        return None, None, f"⚠️ {name}: give either track_id or take_id, not both."
    if not tid and not kid:
        return None, None, f"⚠️ {name}: give track_id or take_id."
    return ("track", tid, None) if tid else ("take", kid, None)


def _verify_target_in_this_chat(ctx: ToolContext, kind: str, target: str, doing: str) -> Optional[str]:
    """None when the track or take is this agent's in this chat, else the neutral refusal."""
    if kind == "track":
        return _verify_track_in_this_chat(ctx, target, doing)
    _take, refused = _verify_take_in_this_chat(ctx, target, doing)
    return refused


def _seconds_arg(name: str, field: str, value: Any) -> tuple:
    """`(seconds or None, None)`, or `(None, refusal)` for a value that is not a number."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    try:
        number = float(value) if not isinstance(value, bool) else math.nan
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):
        return None, f"⚠️ {name}: {field} must be a number of seconds."
    return number, None


def _span(a: float, b: float) -> str:
    return f"{a:.2f}–{b:.2f} s"


def _listed(items: List[str], total: int) -> str:
    more = total - len(items)
    return ", ".join(items) + (f", and {more} more" if more > 0 else "")


def _inspection_text(kind: str, target: str, answer: Dict[str, Any], range_asked: bool) -> str:
    """`inspect_music_track` / `inspect_music_take` in plain lines: each number with the rule behind it,
    and what could not be read said as such."""
    label = f"library track {target}" if kind == "track" else f"take {target}"
    grid = answer.get("grid") if isinstance(answer.get("grid"), dict) else None
    lines = []
    if grid is None:
        lines.append(label)
    elif grid.get("whole"):
        lines.append(f"{label}, whole file ({_span(grid['start_s'], grid['end_s'])}; spectrogram cached: "
                     f"{'yes' if answer.get('grid_cached') else 'no'})")
    else:
        lines.append(f"{label}, range {_span(grid['start_s'], grid['end_s'])} of {float(grid['duration_s']):.2f} s "
                     f"(spectrogram cached: {'yes' if answer.get('grid_cached') else 'no'})")
    ranged = (not grid.get("whole")) if grid is not None else range_asked
    loud = answer.get("loudness")
    if isinstance(loud, dict):
        scope = f"of the whole {kind}" + (", not of the range" if ranged else "")
        lines.append(f"loudness (ebur128, {scope}): {_db_text(loud.get('lufs_i'), 'LUFS')} integrated, true peak "
                     f"{_db_text(loud.get('true_peak_dbtp'), 'dBTP')}, LRA {_db_text(loud.get('lra'), 'LU')} "
                     f"({answer.get('loudness_source') or 'record'})")
    else:
        lines.append(f"loudness: not measured: {answer.get('loudness_error') or 'no record'}")
    qa = answer.get("qa_summary")
    if isinstance(qa, dict) and qa.get("text"):
        lines.append(f"stage-1 QA (whole take): {qa['text']}")
    if grid is None:
        err = answer.get("grid_error") or {}
        lines.append(f"spectrogram not read: {err.get('code', 'error')}: {err.get('message', '')}; no clipped "
                     "places, top end, silences or dropouts can be given.")
        return "\n".join(lines)
    if grid.get("empty"):
        lines.append(f"the range lies past the end of the analysed audio ({float(grid['duration_s']):.2f} s); "
                     "nothing to read in it.")
        return "\n".join(lines)
    clipped = grid.get("clipped") or {}
    if not clipped.get("places_total"):
        lines.append("clipped: none (no sample at 0.999 of full scale or above)")
    else:
        count = f"{'at least ' if clipped.get('lower_bound') else ''}{clipped.get('samples')}"
        places = [f"{_span(a, b)} ({n})" for a, b, n in clipped.get("places") or []]
        capped = " (at most 255 counted per 20 ms, so a place's count is a lower bound)" if clipped.get("capped") else ""
        lines.append(f"clipped: {count} samples at 0.999 of full scale or above, in {clipped['places_total']} "
                     f"place(s) (span, samples): {_listed(places, clipped['places_total'])}{capped}")
    top = grid.get("top_end") or {}
    if top.get("hz") is None:
        lines.append("top end: not measured: no column in it has sound")
    elif top.get("no_cut"):
        lines.append(f"top end: content reaches {float(top['max_hz']) / 1000:.2f} kHz, the top of the analysed "
                     f"band: no cut (rule: {top.get('rule')})")
    else:
        lines.append(f"top end: the spectrum is effectively empty above {float(top['hz']) / 1000:.1f} kHz "
                     f"(rule: {top.get('rule')})")
    for name in ("silences", "dropouts"):
        found = grid.get(name) or {}
        runs = [f"{_span(r[0], r[1])}" + (f" ({r[2]})" if len(r) > 2 else "") for r in found.get("runs") or []]
        lines.append(f"{name} ({found.get('rule')}): {_listed(runs, found.get('total') or 0) if runs else 'none'}")
    if grid.get("truncated"):
        lines.append("note: only the first part of a very long file is analysed; the end of it is not read.")
    return "\n".join(lines)


@_guarded("music_inspect_track", timeout_s=INSPECT_SERVICE_CALL_TIMEOUT_S)
def music_inspect_track(ctx: ToolContext, track_id: Optional[str] = None, take_id: Optional[str] = None,
                        start_s: Any = None, end_s: Any = None) -> str:
    """In numbers, what the spectrogram and the loudness meter show of a track or a take, or a range of it."""
    kind, target, err = _one_target("music_inspect_track", track_id, take_id)
    if err:
        return err
    start, err = _seconds_arg("music_inspect_track", "start_s", start_s)
    if err:
        return err
    end, err = _seconds_arg("music_inspect_track", "end_s", end_s)
    if err:
        return err
    doing = f"inspecting {kind} {target}"
    if _chat_scoped_music(ctx):
        refused = _verify_target_in_this_chat(ctx, kind, target, doing)
        if refused:
            return refused
    method = "inspect_music_track" if kind == "track" else "inspect_music_take"
    answer = _service_call(ctx, method, timeout=INSPECT_SERVICE_CALL_TIMEOUT_S,
                           **{f"{kind}_id": target, "start_s": start, "end_s": end})
    refused = _error_text(answer, doing)
    if refused:
        return refused
    return _inspection_text(kind, target, answer, start is not None or end is not None)


def _when(value: Any) -> str:
    return value[:16].replace("T", " ") if isinstance(value, str) and value else "date unknown"


def _region_text(region: Any) -> str:
    if not isinstance(region, dict):
        return ""
    a, b = region.get("t_start"), region.get("t_end")
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return f" {a:g}–{b:g} s"
    return ""


def _lineage_text(kind: str, target: str, doc: Dict[str, Any], focus: Optional[str],
                  allowed_jobs: Optional[set]) -> str:
    """The parents and children of the node `focus` of an `mp.lineage/1` document, with each job's type
    and date. An intent node (a job's request) is stepped over: a take's parent is what its job started
    from. With `allowed_jobs` (a chat-scoped turn) a node of another chat, or an imported track, is
    named without its id, and no discard reason or graph count is given."""
    nodes = {n["id"]: n for n in doc.get("nodes") or [] if isinstance(n, dict) and n.get("id")}
    jobs = {j["id"]: j for j in doc.get("jobs") or [] if isinstance(j, dict) and j.get("id")}
    into: Dict[str, List[Dict[str, Any]]] = {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for e in doc.get("edges") or []:
        if e.get("from") in nodes and e.get("to") in nodes:
            into.setdefault(e["to"], []).append(e)
            out.setdefault(e["from"], []).append(e)
    scoped = allowed_jobs is not None
    label = f"library track {target}" if kind == "track" else f"take {target}"

    def visible_job(job_id: Any) -> bool:
        return not scoped or job_id in allowed_jobs

    def job_words(job_id: Any) -> str:
        if not visible_job(job_id):
            return "a job outside this chat"
        j = jobs.get(job_id) or {}
        what = ", ".join(str(x) for x in (j.get("type"), j.get("action")) if x)
        return f"job {job_id} ({what or 'type unknown'}, {_when(j.get('created_at'))})"

    def node_words(node: Dict[str, Any]) -> str:
        if node.get("kind") == "source":
            if scoped:
                return "a library track not shown in this chat"
            title = f" \"{node['title']}\"" if node.get("title") and node.get("title") != node.get("library_track_id") else ""
            return f"library track {node.get('library_track_id')}{title} (not made by a music job here)"
        if not visible_job(node.get("job_id")):
            return "a take outside this chat"
        parts = [f"take {node['id']}"]
        if node.get("title"):
            parts.append(f"\"{node['title']}\"")
        if node.get("library_track_id"):
            parts.append(f"library track {node['library_track_id']}")
        decision = f"decision {node.get('decision')}"
        reason = node.get("reason") or {}
        if not scoped and node.get("decision") == "discard" and reason.get("text"):
            decision += f" (reason: {reason['text']})"
        parts.append(decision)
        qa = (node.get("qa") or {}).get("text")
        if qa:
            parts.append(str(qa))
        return ", ".join(parts)

    focus_node = nodes.get(focus) if focus else None
    if focus_node is None:
        return f"{label} has no lineage: no music job made it or was made from it."
    if kind == "track" and focus_node.get("kind") == "take":
        lines = [f"library track {target} is {node_words(focus_node)}"]
    else:
        lines = [f"lineage of {node_words(focus_node)}"]

    parents: List[str] = []
    for e in into.get(focus_node["id"], []):
        p = nodes[e["from"]]
        if p.get("kind") == "intent":
            derived = into.get(p["id"], [])
            if not derived:
                parents.append(f"none: made from text by {job_words(p.get('job_id'))}")
            for d in derived:
                parents.append(f"{node_words(nodes[d['from']])}; made by {job_words(p.get('job_id'))}: {d.get('op')}")
        else:
            parents.append(f"{node_words(p)}; made by {job_words(e.get('job_id'))}: {e.get('op')}"
                           f"{_region_text(e.get('region'))}")
    lines.append("parents:")
    if not parents:
        parents.append("none (a root)")
    lines.extend(f"- {item}" for item in parents)

    children: List[str] = []
    for e in out.get(focus_node["id"], []):
        c = nodes[e["to"]]
        if c.get("kind") == "intent":
            made = out.get(c["id"], [])
            for g in made:
                children.append(f"{node_words(nodes[g['to']])}; made by {job_words(c.get('job_id'))}: {e.get('op')}")
            if not made:
                state = c.get("job_state") if visible_job(c.get("job_id")) else None
                children.append(f"no take yet; {job_words(c.get('job_id'))}: {e.get('op')}"
                                + (f", {state}" if state else ""))
        else:
            children.append(f"{node_words(c)}; made by {job_words(e.get('job_id'))}: {e.get('op')}"
                            f"{_region_text(e.get('region'))}")
    lines.append("children:")
    if not children:
        children.append("none")
    lines.extend(f"- {item}" for item in children)

    stats = doc.get("stats") or {}
    if not scoped and stats:
        lines.append(f"the whole graph: {stats.get('jobs')} job(s), {stats.get('takes')} take(s) "
                     f"({stats.get('kept')} kept, {stats.get('discarded')} discarded, {stats.get('pending')} pending)")
    return "\n".join(lines)


@_guarded("music_get_lineage")
def music_get_lineage(ctx: ToolContext, track_id: Optional[str] = None, take_id: Optional[str] = None) -> str:
    """The parents and children of one track or take, from the Evolution view's lineage graph."""
    kind, target, err = _one_target("music_get_lineage", track_id, take_id)
    if err:
        return err
    doing = f"reading the lineage of {kind} {target}"
    allowed: Optional[set] = None
    if _chat_scoped_music(ctx):
        refused = _verify_target_in_this_chat(ctx, kind, target, doing)
        if refused:
            return refused
        allowed, refused = _allowed_chat_job_ids(ctx, doing)
        if refused:
            return refused
    if kind == "take":
        taken = _service_call(ctx, "get_music_take", take_id=target)
        refused = _error_text(taken, doing)
        if refused:
            return refused
        answer = _service_call(ctx, "get_music_lineage", job_id=taken["take"].get("job_id"))
        focus: Optional[str] = target
    else:
        answer = _service_call(ctx, "get_music_lineage", track_id=target)
        focus = None
    refused = _error_text(answer, doing)
    if refused:
        return refused
    doc = answer.get("lineage") or {}
    if focus is None:
        focus = (doc.get("root") or {}).get("node_id")
    return _lineage_text(kind, target, doc, focus, allowed)


# ---------------------------------------------------------------------------
# For schedule_task, the allowed tools and the loop's Stop
# ---------------------------------------------------------------------------

# A job id as it appears inside a sentence (job_schemas.JOB_ID_RE, unanchored).
_JOB_ID_IN_TEXT_RE = re.compile(r"(?<![0-9A-Za-z_])job_[0-9a-f]{16}(?![0-9A-Za-z_])")


def _own_unfinished_job(ctx: ToolContext, job_id: str) -> Optional[Dict[str, Any]]:
    """The job `job_id` when this agent proposed it in this chat and it is still queued or
    running, else None. Any doubt is None. The chat counts (backlog P2-5): the same agent serves
    several chats, and a return to another chat's job would skip the owner's card, tell this
    chat that job and its time, and wake here. A job that records no chat is not this chat's."""
    try:
        job, refused = _get_job(ctx, job_id)
    except Exception:
        log.debug("check_back: music job %s could not be read", job_id, exc_info=True)
        return None
    if refused or job is None:
        return None
    if _ours_in_this_chat(ctx, job) and job.get("state") in _UNFINISHED:
        return job
    return None


def own_music_job_to_return_to(ctx: ToolContext, data: Any) -> Optional[Dict[str, Any]]:
    """The music job a check_back's task data names when this agent proposed it in this chat and
    it is still queued or running (D49), else None. Any doubt is None.

    The job is named by `music_job_id`. Without that field, a job id written in the task's
    text fields counts when exactly one such id there is a job of this agent's, made in this
    chat, that is still queued or running (an agent wrote «check job_… at 04:26» and core did
    not know its own job, so it asked for an approval). The own-in-this-chat-and-unfinished
    check is the same either way (backlog P2-5: a job of another chat named in the text is not
    a return). A `music_job_id` that fails the check is not rescued by the text."""
    if not isinstance(data, dict):
        return None
    if "music_job_id" in data:
        job_id = data.get("music_job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            return None
        return _own_unfinished_job(ctx, job_id)
    named: List[str] = []
    for value in data.values():
        if isinstance(value, str):
            named.extend(m for m in _JOB_ID_IN_TEXT_RE.findall(value) if m not in named)
    found = [job for job in (_own_unfinished_job(ctx, job_id) for job_id in named) if job]
    return found[0] if len(found) == 1 else None


def is_return_to_own_music_job(ctx: ToolContext, data: Any) -> bool:
    """Whether a check_back's task data names a music job this agent proposed in this chat that
    is still queued or running (D49): such a return asks no approval. Anything else, or any doubt,
    is False, and the ordinary approval applies."""
    return own_music_job_to_return_to(ctx, data) is not None


def music_return_text(job: Dict[str, Any]) -> str:
    """The wake text of an approval-free return to `job` (D49): core's words, never the agent's.
    It names the job and the two tools that read it."""
    job_id = job.get("id")
    return (f"Check back on music job {job_id}, which you proposed: call music_check with job_id "
            f"\"{job_id}\" for its state, and music_list_takes with that job_id once it is done.")


# What a music-return-only schedule_task answers to anything but a return to the agent's own
# unfinished music job (D49, Zcode #67 P1). It guides the model to the one call it may make.
SCHEDULE_RETURN_ONLY_REFUSAL = (
    "⚠️ schedule_task is not enabled for this agent; only a return to your own music job is: "
    "task_type \"check_back\" with task_data {\"music_job_id\": \"<a job you proposed in this chat that "
    "is still queued or running>\"}. Core sets its time and its text. Nothing was scheduled.")


def with_check_back(allowed: Optional[set]) -> Optional[set]:
    """The allowed tools with `schedule_task` added wherever a music or ComfyUI-card tool is
    allowed (D49): check_back is the only way back to a job. None (no gate) stays None."""
    from .comfyui import COMFYUI_CARD_TOOL_NAMES
    if allowed is None or not (allowed & (MUSIC_TOOL_NAMES | COMFYUI_CARD_TOOL_NAMES)):
        return allowed
    return allowed | {"schedule_task"}


_stop_tasks: set = set()


def cancel_jobs_of_stopped_turn(ctx: Optional[ToolContext], turn_id: str) -> Optional[asyncio.Task]:
    """The person stopped turn `turn_id` (D48): cancel the jobs this context proposed in it that
    are still queued. Called on the loop thread at the turn's end; returns the task, or None when
    this turn proposed nothing (the store is not opened for a turn that never used music)."""
    turns = getattr(ctx, "_music_turns", None) if ctx is not None else None
    if not turn_id or not isinstance(turns, dict) or turn_id not in turns:
        return None
    service = getattr(ctx, "dpc_service", None)
    cancel = getattr(service, "cancel_music_jobs_of_turn", None)
    if cancel is None:
        return None
    agent_id = turns[turn_id]

    async def run() -> None:
        try:
            answer = await cancel(turn_id=turn_id, agent_id=agent_id)
            done = (answer or {}).get("cancelled") or []
            if done:
                log.info("Stop of turn %s: cancelled %d queued music job(s): %s", turn_id, len(done),
                         ", ".join(j.get("id", "?") for j in done))
            elif (answer or {}).get("status") != "ok":
                log.warning("Stop of turn %s: cancelling its queued music jobs failed: %s", turn_id, answer)
        except Exception:
            log.warning("Stop of turn %s: cancelling its queued music jobs failed", turn_id, exc_info=True)

    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        return None
    _stop_tasks.add(task)
    task.add_done_callback(_stop_tasks.discard)
    return task


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _entry(name: str, description: str, properties: Dict[str, Any], required: List[str], handler,
           timeout_sec: int = ONE_CALL_TOOL_TIMEOUT_S) -> ToolEntry:
    return ToolEntry(
        name=name,
        schema={"name": name, "description": description,
                "parameters": {"type": "object", "properties": properties, "required": required}},
        handler=handler,
        is_code_tool=False,
        timeout_sec=timeout_sec,
        is_core=False,
        default_enabled=False,
        owner_approval_for_others=True,  # ADR-053: was owner_only (ADR-051 D43)
    )


_JOB_ID = {"type": "string", "description": "The job id music_propose_job returned."}

# The music-return-only mode (ADR-051 D49): said in the music tools' own descriptions, so a model
# that was given music tools and not schedule_task learns the one call that is open to it.
CHECK_BACK_ONLY_LINE = (
    " If schedule_task is not granted to you, the only schedule_task call open to you is a return "
    "to your own music job that is still queued or running: task_type \"check_back\" with task_data "
    "{\"music_job_id\": ...}; it asks no approval, and core sets its delay and its text."
)


def get_tools() -> List[ToolEntry]:
    return [
        _entry("music_capabilities",
               "What DPC's music service can do now: the engines, whether each is installed, their "
               "limits, and the params a generate_from_text job takes.",
               {}, [], music_capabilities),
        _entry("music_propose_job",
               "Propose ONE music job: a new song (type generate_from_text), a region edit of a library "
               "track (type edit), vocal/accompaniment stem separation of a local library track (type "
               "separate_vocals), or a new song from a library track: same style (generate_similar), a "
               "cover (cover) or a song from its lyrics (generate_from_lyrics). The person is asked to "
               "approve it first; refused, no job is made. One job per turn: a repeat in the same turn "
               "returns the turn's job. On a local model the job starts only after this turn ends: do "
               "not wait for it, schedule a check_back with task_data {\"music_job_id\": ...}." + CHECK_BACK_ONLY_LINE
               + " How-to: docs/agent/DPC_AGENT_MUSIC.md.",
               {"type": {"type": "string", "enum": [js.GENERATE_FROM_TEXT, EDIT, js.SEPARATE_VOCALS, *js.SONG_TYPES],
                         "description": "generate_from_text (a new song), edit (a region of a library track), "
                                        "separate_vocals (split a local library track into vocal and accompaniment FLAC stems), "
                                        "generate_similar, cover or generate_from_lyrics (a new song from a "
                                        "library track)."},
                "params": {"type": "object",
                           "description": "generate_from_text: style (text, required), lyrics (text with "
                                          "[verse]/[chorus] tags; null for an instrumental; check Russian lyrics for "
                                          "yue2 with music_prepare_lyrics first), variants (1-4), "
                                          "duration_s, engine (yue2, acestep, or acemusic: ACE Music V1 Flash on audio.cpp, new songs "
                                          "from text only; see music_capabilities), seed, vocal_language (below); on yue2 also "
                                          "backbone (stock by default, or another one music_capabilities "
                                          "lists under engines.yue2.backbones as present; rs-ftw-4.6b-v2 and "
                                          "rs-ftw-4.6b take no adapters; every backbone runs on audio.cpp, where a cover "
                                          "also needs the SheetSage2 package and a same-style song the YuE2 audio "
                                          "tokenizer package), "
                                          "cot (full, melody "
                                          "or off) and adapters (stock only: [{name, music, sound}], at most 2: 1 with a music half and "
                                          "1 with a sound half, names from "
                                          "engines.yue2.adapters; a voice adapter is for local listening only). "
                                          "edit: track_id "
                                          "(from music_list_library), action (regenerate_region, fix_seam or "
                                          "remove_region), region {t_start, t_end} in seconds (at most 30 s), "
                                          "text (what is wrong there); for a repaint optionally caption (the "
                                          "track's style; needed when the track is not a DPC take), lyrics, "
                                          "vocal_language, seed, allowed_zone, splice_bounds, crossfade_ms. A repaint makes 2 "
                                          "takes, a removal 1, each a new file; the track is never changed. "
                                          "generate_similar / cover / generate_from_lyrics: track_id (the "
                                          "source), caption (the style; for a cover the target style, "
                                          "required), keep {genre, bpm, key, timesig, mood, structure, vocals} "
                                          "(the kept attributes with their values), lyrics_mode (none, new, "
                                          "reuse; reuse fills the track's stored lyrics), lyrics_theme, "
                                          "reference (leave it out: a same-style song always opens on "
                                          "the source's own audio, a song from lyrics takes no reference "
                                          "audio), engine (yue2; a cover may "
                                          "name acestep, see music_capabilities song_jobs; ACE-Step makes "
                                          "no same-style song and no song from a track's lyrics, their "
                                          "quality is poor, and the core refuses them), variants, "
                                          "duration_s, seed, vocal_language; same "
                                          "style runs on yue2: a section of the source's own codes "
                                          "opens the song (source_section {start_s, end_s}, 10-60 s, the first "
                                          "30 s by default) and is cut off each take, duration_s is the new "
                                          "part, an empty caption leaves the style to the audio describer and "
                                          "keep_from_source [genre, bpm, key, timesig, mood, vocals] asks it "
                                          "for those values; section_words_first (true by default; false sends "
                                          "the lyrics as they are) puts the words DPC's Whisper hears in the "
                                          "section before the lyrics, and each take is cut where the lyrics' "
                                          "first line begins and ranked by how many of their words are heard; "
                                          "a cover "
                                          "runs on yue2 by default (it needs the lyrics; acestep needs none), "
                                          "is as long as its source, and takes cover_strength (acestep, 0-1) or "
                                          "cot (melody, the default, or full) and vocal_only (yue2). "
                                          "vocal_language (acestep and acemusic, sung lyrics and repaints; refused on yue2 "
                                          "and on an instrumental): the language sung, a code such as en or ru; "
                                          "left out, DPC reads it from the lyrics text and names none when it "
                                          "cannot tell. When there is no text to read it from (lyrics_mode new "
                                          "with no lyrics: the engine writes them) and the person did not say a "
                                          "language, ask them which one before proposing; left out there, DPC "
                                          "takes the source track's language if it knows it. "
                                          "separate_vocals: track_id (required, a local library track id); takes no "
                                          "variants (always outputs vocal and accompaniment FLAC stems via Mel-Band RoFormer). "
                                          "Params core would refuse are refused before the person is asked."},
                "idempotency_key": {"type": "string",
                                    "description": "Optional; the default comes from the turn."},
                "request": {
                    "type": "object",
                    "description": "Optional trace of the request this job came from: title (short song title "
                                   "for the take and library entry), text (clipped excerpt from the requester's "
                                   "message), asked (concise structured summary/paraphrase of what was "
                                   "requested, not verbatim message quotes), and changes (concise summary list "
                                   "of what you changed from the request, not verbatim message quotes).",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "Short song title for the take and library entry.",
                        },
                        "text": {
                            "type": "string",
                            "description": "Clipped excerpt from the requester's message (kept local, withheld on export).",
                        },
                        "asked": {
                            "type": "object",
                            "description": "Concise structured summary/paraphrase of what the user asked for "
                                           "(not verbatim message quotes; kept in exported metadata).",
                        },
                        "changes": {
                            "type": "array",
                            "description": "Concise summary list of strings or objects describing what you "
                                           "changed or adapted from the request (not verbatim message quotes; "
                                           "kept in exported metadata).",
                        },
                    },
                },
                "compute": {
                    "type": "object",
                    "description": "Optional, generate_from_text on YuE2 only: run the job on an engine another node "
                                   "shares, {kind: \"remote_node\", node_id} from music_capabilities "
                                   "compute_sources (a source whose steps show yue2.synth shared). The person "
                                   "approves it as a local job; the other node may refuse at once while its own "
                                   "GPU is busy.",
                    "properties": {"kind": {"type": "string", "enum": [js.COMPUTE_REMOTE_NODE]},
                                   "node_id": {"type": "string"}},
                }},
               ["type", "params"], music_propose_job, timeout_sec=PROPOSE_TOOL_TIMEOUT_S),
        _entry("music_check",
               "One look at a music job: its state, what holds the GPU it waits for, and its takes "
               "(take_id, file) when it is done. To come back to a job later, use check_back." + CHECK_BACK_ONLY_LINE,
               {"job_id": _JOB_ID}, ["job_id"], music_check),
        _entry("music_wait",
               "Wait for a music job to finish (polls every 2 s). Returns the takes when done. If this "
               "turn holds the GPU on a local model and the job is queued, it answers at once: the job "
               "starts after this turn; use check_back. A turn has 900 s of waiting in all." + CHECK_BACK_ONLY_LINE,
               {"job_id": _JOB_ID,
                "timeout": {"type": "integer",
                            "description": f"Seconds to wait (default {WAIT_DEFAULT_S}, at most {WAIT_MAX_S})."}},
               ["job_id"], music_wait, timeout_sec=WAIT_MAX_S + WAIT_MARGIN_S),
        _entry("music_cancel_job",
               "Cancel a music job this agent proposed. Another's job is refused. A running job's "
               "engine stays on the GPU until its idle stop.",
               {"job_id": _JOB_ID, "reason": {"type": "string", "description": "Optional reason."}},
               ["job_id"], music_cancel_job),
        _entry("music_list_takes",
               "A music job's takes: take_id, variant, length, loudness, QA verdict (passed, failed gates or not measured), library track and the take's file. "
               "For a job made from a library track (an edit, same style, a cover, a song from its lyrics) also the "
               "source track's integrated loudness and true peak, and each take's difference from it in LU.",
               {"job_id": _JOB_ID}, ["job_id"], music_list_takes),
        _entry("music_list_library",
               "The music library's tracks (id, title, artist, album, length, origin) and the person's "
               "playlists (id, name). Hidden tracks are left out.",
               {"query": {"type": "string", "description": "Optional text to match in title, artist or album."},
                "limit": {"type": "integer",
                          "description": f"At most this many tracks (default {LIBRARY_LIMIT_DEFAULT}, "
                                         f"at most {LIBRARY_LIMIT_MAX})."}},
               [], music_list_library),
        _entry("music_get_lyrics",
               "A library track's lyrics, from what DPC has stored or found locally. Never asks the internet. "
               "Synced lyrics come with the [mm:ss] each line starts at, and lines squeezed into the "
               "take's last second are flagged as not sung (a take cut at its duration cap).",
               {"track_id": {"type": "string", "description": "A library track id."}},
               ["track_id"], music_get_lyrics),
        _entry("music_prepare_lyrics",
               "Check a lyrics text before you propose a song with it. For Russian it names the stress marks "
               "(U+0301 after the vowel) that contradict the dictionary, the words with several readings "
               "(write the mark of the one that is meant), the words the dictionary lacks, and returns "
               "marked_lyrics: your text with a mark (or ё) added where the dictionary has one reading. Use it "
               "instead of marking by hand, before every Russian vocal job on yue2. Your own marks are kept as "
               "written, so correct a wrong one yourself and check again; the dictionary can lack a right form, "
               "such as утра́ after a numeral. Also names the lines off their section's meter. Reads and changes "
               "nothing else; no GPU.",
               {"lyrics": {"type": "string", "description": "The whole text, with its [verse]/[chorus] tags."},
                "engine": {"type": "string", "enum": list(js.FROM_TEXT_ENGINES), "default": js.ENGINE_YUE2,
                           "description": "The engine that will sing it; only yue2 reads stress marks."}},
               ["lyrics"], music_prepare_lyrics),
        _entry("music_describe_track",
               "Describe what library tracks (track_id or track_ids) or generated takes (take_id or "
               "take_ids, including unpromoted takes) sound like using Music Flamingo: vocals, genre, "
               "instruments, mood, BPM, key, time signature, and style. Description only — never a quality "
               "score or ranking. Prefer passing a list (track_ids / take_ids) when inspecting several "
               "items so they run in a single GPU swap. On a cache miss this borrows the GPU (~9.5 GB VRAM) "
               "from your turn's local model, which stops for the description and comes back for your next "
               "step (cached descriptions return immediately without using the GPU). A turn borrows at most "
               f"{MAX_CARD_BORROWS_PER_TURN} times. When the card cannot be borrowed (that limit, the turn's "
               "time for the card, or another request on the card) the answer is card_busy: ask the person to "
               "describe it from the Music Player, whose kept description then returns here at once, or ask "
               "again in a later turn.",
               {"track_id": {"type": "string",
                             "description": "A single library track id (give track_id or take_id, not both)."},
                "take_id": {"type": "string",
                            "description": "A single music take id, including unpromoted takes (give "
                                           "track_id or take_id, not both)."},
                "track_ids": {"type": "array", "items": {"type": "string"},
                              "description": "List of library track ids to describe in one GPU borrow "
                                             "(at most 20)."},
                "take_ids": {"type": "array", "items": {"type": "string"},
                             "description": "List of music take ids to describe in one GPU borrow "
                                            "(at most 20)."},
                "refresh": {"type": "boolean", "default": False,
                            "description": "Re-run Music Flamingo instead of reading the cached description."}},
               [], music_describe_track, timeout_sec=DESCRIBE_TOOL_TIMEOUT_S),
        _entry("music_playlist_add",
               "Add library tracks (track_ids) or a take (take_id, once it is in the library) to the end "
               "of one of the person's playlists (ids from music_list_library).",
               {"playlist_id": {"type": "string", "description": "The playlist id."},
                "track_ids": {"type": "array", "items": {"type": "string"},
                              "description": "Library track ids to add."},
                "take_id": {"type": "string", "description": "A take whose library track to add."}},
               ["playlist_id"], music_playlist_add),
        _entry("music_inspect_track",
               "What the player's spectrogram and loudness meter show of a library track (track_id) or a take "
               "(take_id, including unpromoted takes), in numbers: the clipped places in seconds, the frequency "
               "above which the spectrum is effectively empty (a top-end cut), silences and dropouts, integrated "
               "loudness (LUFS) and true peak, and a take's stage-1 QA verdict. The whole file, or a range "
               "(start_s, end_s); the loudness is always of the whole file. CPU only, no GPU; the first call on a "
               "file decodes it, later ones read the cache.",
               {"track_id": {"type": "string",
                             "description": "A library track id (give track_id or take_id, not both)."},
                "take_id": {"type": "string",
                            "description": "A music take id, including unpromoted takes (give track_id or "
                                           "take_id, not both)."},
                "start_s": {"type": "number", "description": "Optional start of the range, in seconds."},
                "end_s": {"type": "number", "description": "Optional end of the range, in seconds."}},
               [], music_inspect_track, timeout_sec=INSPECT_TOOL_TIMEOUT_S),
        _entry("music_get_lineage",
               "Which take was made from which: the parents and children of one library track (track_id) or "
               "take (take_id), each with its job's type and date, its decision and QA verdict, from the same "
               "graph as the player's Evolution view.",
               {"track_id": {"type": "string",
                             "description": "A library track id (give track_id or take_id, not both)."},
                "take_id": {"type": "string",
                            "description": "A music take id (give track_id or take_id, not both)."}},
               [], music_get_lineage),
    ]


# ADR-053: the music tools ask the owner when someone else asked for the turn (they were
# owner_only, ADR-051 D43). music_propose_job asks on its own card, which names the asker
# and states the cost; its budget already holds the card's 60 s (D-b, D-c).
def _music_propose_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import ToolAsks
    return ToolAsks()


def _chat_label(ctx: ToolContext, owning: Optional[str] = None) -> str:
    from .registry import conversation_origin
    cid, title = conversation_origin(ctx)
    target = owning or cid
    if title and target and title != target and target == cid:
        return f"'{title}' ({target})"
    return target or "this chat"


def _job_read_approval(action_words: str):
    """For foreign requests, verify the job belongs to this chat before raising an owner
    card (Refuse neutrally otherwise), and name the owning chat on the card."""
    def check(ctx: ToolContext, args: Dict[str, Any]):
        from ..owner_approval import Ask, Refuse
        job_id = args.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            return Refuse(f"⚠️ {action_words}: job_id is required.")
        try:
            job, refused = _get_job(ctx, job_id)
        except _Unavailable as exc:
            return Refuse(f"⚠️ {action_words}: {exc}.")
        except TimeoutError:
            return Refuse(f"⚠️ {action_words}: the music service did not answer within "
                          f"{int(SERVICE_CALL_TIMEOUT_S)} s.")
        if refused:
            return Refuse(refused)
        owning = js.requested_by_of(job).get("conversation_id")
        return Ask(f"{action_words} {job_id} (chat {_chat_label(ctx, owning)})")
    return check


def _library_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import Ask
    query = str(args.get("query") or "").strip()
    extra = f" matching {query!r}" if query else ""
    return Ask(f"list music tracks of chat {_chat_label(ctx)}{extra}")


def _lyrics_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import Ask, Refuse
    track_id = args.get("track_id")
    if not isinstance(track_id, str) or not track_id.strip():
        return Refuse("⚠️ music_get_lyrics: track_id is required.")
    try:
        refused = _verify_track_in_this_chat(ctx, track_id, f"reading the lyrics of {track_id}")
    except _Unavailable as exc:
        return Refuse(f"⚠️ music_get_lyrics: {exc}.")
    except TimeoutError:
        return Refuse(f"⚠️ music_get_lyrics: the music service did not answer within "
                      f"{int(SERVICE_CALL_TIMEOUT_S)} s.")
    if refused:
        return Refuse(refused)
    return Ask(f"read lyrics of track {track_id} (chat {_chat_label(ctx)})")


def _prepare_lyrics_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import Ask, Refuse
    lyrics = args.get("lyrics")
    bad = _prepare_lyrics_args(lyrics, args.get("engine", js.ENGINE_YUE2))
    if bad:
        return Refuse(bad)
    return Ask(f"check the stress marks and meter of a lyrics text of {len(lyrics)} characters "
               f"(chat {_chat_label(ctx)})")


def _describe_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import Ask, GPU_CARD_COST_LINE, Refuse
    targets, do_refresh, _is_batch, err = _describe_targets_validate(
        track_id=args.get("track_id"),
        take_id=args.get("take_id"),
        track_ids=args.get("track_ids"),
        take_ids=args.get("take_ids"),
        refresh=args.get("refresh", False),
    )
    if err:
        return Refuse(err)
    try:
        for kind, tid in targets:
            doing = f"describing {kind} {tid}"
            if kind == "track":
                refused = _verify_track_in_this_chat(ctx, tid, doing)
            else:
                _take, refused = _verify_take_in_this_chat(ctx, tid, doing)
            if refused:
                return Refuse(refused)
    except _Unavailable as exc:
        return Refuse(f"⚠️ music_describe_track: {exc}.")
    except TimeoutError:
        return Refuse(f"⚠️ music_describe_track: the music service did not answer within "
                      f"{int(SERVICE_CALL_TIMEOUT_S)} s.")
    suffix = " [refresh]" if do_refresh else ""
    if len(targets) == 1:
        kind, tid = targets[0]
        return Ask(f"describe music {kind} {tid} (chat {_chat_label(ctx)}){suffix}",
                   cost=GPU_CARD_COST_LINE)
    listed = ", ".join(f"{k} {t}" for k, t in targets)
    return Ask(f"describe {len(targets)} music items ({listed}) (chat {_chat_label(ctx)}){suffix}",
               cost=GPU_CARD_COST_LINE)


def _playlist_add_approval(ctx: ToolContext, args: Dict[str, Any]):
    from ..owner_approval import Refuse
    track_ids = [t for t in (args.get("track_ids") or []) if isinstance(t, str) and t]
    take_id = args.get("take_id")
    take_id = take_id.strip() if isinstance(take_id, str) else take_id
    if not track_ids and not take_id:
        return Refuse("⚠️ music_playlist_add: give track_ids or take_id; nothing was added.")
    pid = str(args.get("playlist_id") or "").strip() or "(unknown)"
    # open_gate only invokes approval checks when not owner_asked, so _chat_scoped_music(ctx)
    # is always True here and personal playlists are inaccessible from this turn.
    return Refuse(_not_your_playlist_refusal(f"adding to playlist {pid}", pid))


def _track_or_take_approval(tool: str, doing_words: str, action_words: str):
    """For a foreign request (a read of one library track or take, like `_lyrics_approval`): refuse
    neutrally before any card when the track or take is not this agent's in this chat, else ask the
    owner on a card that names the item and the chat."""
    def check(ctx: ToolContext, args: Dict[str, Any]):
        from ..owner_approval import Ask, Refuse
        kind, target, err = _one_target(tool, args.get("track_id"), args.get("take_id"))
        if err:
            return Refuse(err)
        try:
            refused = _verify_target_in_this_chat(ctx, kind, target, f"{doing_words} {kind} {target}")
        except _Unavailable as exc:
            return Refuse(f"⚠️ {tool}: {exc}.")
        except TimeoutError:
            return Refuse(f"⚠️ {tool}: the music service did not answer within {int(SERVICE_CALL_TIMEOUT_S)} s.")
        if refused:
            return Refuse(refused)
        return Ask(f"{action_words} {kind} {target} (chat {_chat_label(ctx)})")
    return check


_get_music_tools_unflagged = get_tools


def get_tools() -> List[ToolEntry]:  # noqa: F811
    from .registry import mark_owner_approval
    checks: Dict[str, Any] = {
        "music_capabilities": None,
        "music_propose_job": _music_propose_approval,
        "music_check": _job_read_approval("check status of music job"),
        "music_wait": _job_read_approval("wait for music job"),
        "music_cancel_job": _job_read_approval("cancel music job"),
        "music_list_takes": _job_read_approval("list takes of music job"),
        "music_list_library": _library_approval,
        "music_get_lyrics": _lyrics_approval,
        "music_prepare_lyrics": _prepare_lyrics_approval,
        "music_describe_track": _describe_approval,
        "music_playlist_add": _playlist_add_approval,
        "music_inspect_track": _track_or_take_approval("music_inspect_track", "inspecting",
                                                       "inspect (spectrogram numbers and loudness) music"),
        "music_get_lineage": _track_or_take_approval("music_get_lineage", "reading the lineage of",
                                                     "read the lineage of music"),
    }
    if set(checks) != MUSIC_TOOL_NAMES:
        raise ValueError(
            f"music approval checks mismatch MUSIC_TOOL_NAMES: {sorted(set(checks) ^ MUSIC_TOOL_NAMES)}"
        )
    entries = _get_music_tools_unflagged()
    if {e.name for e in entries} != MUSIC_TOOL_NAMES:
        raise ValueError(
            f"music tools mismatch MUSIC_TOOL_NAMES: {sorted({e.name for e in entries} ^ MUSIC_TOOL_NAMES)}"
        )
    return mark_owner_approval(entries, checks,
                               budget_holds_approval=("music_propose_job",))
