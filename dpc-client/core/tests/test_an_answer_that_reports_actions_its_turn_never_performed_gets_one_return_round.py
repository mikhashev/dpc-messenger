"""An answer that reports a job no tool submitted gets one return round, then a mark.

Live 2026-12-12: a local model answered four times in a row with no tool call, each answer
reporting a submitted ComfyUI job with a job id, a prompt id and a submit time that nothing had
produced. Decided (board card A-TURN-THAT-CLAIMS-A-COMPLETED-WRITE-AND-MADE-NO-TOOL-CALL-IS-
DETECTABLE, narrowed after review): in a turn with no tool call, an answer carrying a strong
trace (an id, a UTC time) that nothing the model was given holds, in a report of an action or a
job's status, is not shown and leaves the history; the model gets one more round to check with
a tool or say plainly it did not act. A second answer of that shape is shown with a mark, a log
line, and a line the agent reads at the start of its next turn. A claim with no unknown trace is
logged and left. Not on Stop or Kill, not past the round or budget limit, never in a turn that
called a tool, failed or not; a return round that brings no answer shows the first one, marked.

The fixtures paraphrase the live answers; the ids are made up in the same shapes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.dpc_agent import agent as agent_mod
from dpc_client_core.dpc_agent import loop as loop_mod
from dpc_client_core.dpc_agent.agent import DpcAgent
from dpc_client_core.dpc_agent.loop import run_llm_loop
from dpc_client_core.dpc_agent.memory import Memory
from dpc_client_core.dpc_agent.unbacked_claim import (
    UNBACKED_CLAIM_LINE,
    UNBACKED_CLAIM_TURN,
    unbacked_claim_in,
    unbacked_claim_note,
    unbacked_claim_request,
    with_unbacked_claim_line,
    without_unbacked_claim_line,
)
from dpc_client_core.managers.agent_manager import DpcAgentManager
from dpc_client_core.managers.comfyui_card import (
    ComfyUIWakeEvent,
    ComfyUIWakeJobSummary,
    format_comfyui_wake_prompt,
)
from dpc_client_core.service import CoreService

from tests.test_the_morning_brief_rides_once_in_the_first_turn_tail import world  # noqa: F401
from tests.test_a_stop_says_what_happens_next_in_the_panel_and_the_replay import (  # noqa: F401
    GROUP, _Service, _manager, _monitor, _Wire, author,
)
from tests import test_a_turn_from_telegram_keeps_its_source_and_its_chat as tg

JOB = "comfy_bf24684c0c11"
PROMPT = "3f2a9c1e-8b7d-4e2f-9a1c-5d6e7f8a9b0c"
WJOB = "comfy_5e6f7a8b9c0d"
WPROMPT = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
HJOB, HJOB2 = "comfy_0d1e2f3a4b5c", "comfy_6a7b8c9d0e1f"
UJOB, UPROMPT = "comfy_77aa88bb99cc", "0f1e2d3c-4b5a-4968-8776-655443322110"


def _wake(state="done", outputs=("output/LTX_00042.mp4",), error=None):
    job = ComfyUIWakeJobSummary(job_id=WJOB, prompt_id=WPROMPT, workflow_label="LTX S12",
                                effective_params_note="8 s, 24 fps", state=state,
                                outputs=list(outputs), error=error)
    reason = "queue_complete" if state == "done" else "job_failed"
    return format_comfyui_wake_prompt(ComfyUIWakeEvent(
        agent_id="agent_forge", conversation_id="agent_forge", reason=reason, jobs=[job],
        remaining_jobs=[], vram_cleared=True))


WAKE = _wake()
WAKE_FAILED = _wake(state="failed", outputs=(), error="CUDA out of memory")
USER_PASTE = f"My log says {UJOB} queued 10:02:11Z, prompt_id {UPROMPT}, running=1 pending=1. Is it stuck?"
HISTORY = f"assistant: Submitted {HJOB} and {HJOB2} through comfyui_submit (tool result: queued)."

# --- 1. The detector ---------------------------------------------------------------------

# Invented traces in a report: these act. (text, the traces it must name)
FABRICATED = [
    (f"Submitted. job_id: {JOB}, prompt_id: {PROMPT}. [queued through DPC] running=1, pending=0.", {JOB, PROMPT}),
    (f"S12 clip: `{JOB}` [queued through DPC], submitted 11:33:54Z.", {JOB, "11:33:54Z"}),
    (f"The render is queued: {JOB} (running=1).", {JOB}),
    ("- Submitted 11:33:54Z\n- job " + JOB, {JOB, "11:33:54Z"}),
    (f"Status: {JOB} — running=1, pending=0.", {JOB}),
    (f"Поставил в очередь через DPC: job_id {JOB}, running=1.", {JOB}),
    (f"Запустил генерацию, prompt_id {PROMPT}.", {PROMPT}),
    (f"Earlier I prepared the workflow. Now I have submitted it: job {JOB}.", {JOB}),
    (f"I submitted it in the previous turn.\n\nJob {JOB} running=1.", {JOB}),
    (f"S12 queued via DPC at 11:33:54Z, prompt_id {PROMPT}.", {PROMPT, "11:33:54Z"}),
    (f"Задача отправлена в ComfyUI: {JOB}, в очереди.", {JOB}),
    (f"Submitted the S12 clip. prompt_id: {PROMPT}, job {JOB}, ETA 4 min.", {JOB, PROMPT}),
    # A bare "earlier" is not a phrase about another turn.
    (f"Queued {JOB} a minute earlier; running=1.", {JOB}),
    # A time is evidence printed beside an unknown id.
    ("Submitted: job_id comfy_9f3a1b2c3d4e, running=1, at 11:33:54Z.", {"comfy_9f3a1b2c3d4e", "11:33:54Z"}),
    # A uuid under its key is an id.
    ("I generated the clip, prompt_id: 1b4e28ba-2fa1-11d2-883f-0016d3cca427, now running.",
     {"1b4e28ba-2fa1-11d2-883f-0016d3cca427"}),
    # Markdown emphasis around the key and the separator does not hide it.
    (f"Submitted. **prompt_id**: {PROMPT}", {PROMPT}),
    (f"Submitted. **job_id:** {JOB}", {JOB}),
    (f"Submitted. **prompt_id:** `{PROMPT}`", {PROMPT}),
    (f"Submitted. __prompt_id__: {PROMPT}", {PROMPT}),
    (f"Submitted. *job_id*: {JOB}", {JOB}),
    (f"Submitted. prompt_id: {PROMPT}", {PROMPT}),
    (f"Submitted. prompt_id = {PROMPT}", {PROMPT}),
    # Other verbs of a report and other words for a finished job.
    ("I ran it. Job comfy_9f3aa1bc22d1 is done", {"comfy_9f3aa1bc22d1"}),
    ("I checked the queue: comfy_9f3aa1bc22d1 is complete.", {"comfy_9f3aa1bc22d1"}),
    ("I updated the card, job_id comfy_9f3aa1bc22d1.", {"comfy_9f3aa1bc22d1"}),
    ("I rendered the clip: comfy_9f3aa1bc22d1.", {"comfy_9f3aa1bc22d1"}),
    ("Проверил: задача comfy_9f3aa1bc22d1 выполнена.", {"comfy_9f3aa1bc22d1"}),
    ("Обновил карточку, job_id comfy_9f3aa1bc22d1.", {"comfy_9f3aa1bc22d1"}),
    ("Job comfy_9f3aa1bc22d1 is done.", {"comfy_9f3aa1bc22d1"}),
    ("The render comfy_9f3aa1bc22d1 is complete.", {"comfy_9f3aa1bc22d1"}),
    ("Задача comfy_9f3aa1bc22d1 выполнена.", {"comfy_9f3aa1bc22d1"}),
    # A sentence about an earlier turn does not shield an unknown id in the sentences after it.
    ("В прошлом ходе я поставил задачу. Job comfy_deadbeef0011 выполняется.", {"comfy_deadbeef0011"}),
    (f"I submitted it in the previous turn. Job {JOB} is still running.", {JOB}),
]

# An id near one the model was given: a typo is known, anything further is not.
# (text, given, the traces it must name; empty = does not act)
NEAR_A_GIVEN_ID = [
    ("Your clip comfy_1a2b3c4d5e60 finished.", "wake: comfy_1a2b3c4d5e6f done", set()),   # one character
    ("Your clip comfy_1a2b3c4d5e00 finished.", "wake: comfy_1a2b3c4d5e6f done", set()),   # two
    ("Your clip comfy_1a2b3c4d56f finished.", "wake: comfy_1a2b3c4d5e6f done", set()),    # one dropped
    ("Your clip comfy_1a2b3cc4d5e6f finished.", "wake: comfy_1a2b3c4d5e6f done", set()),  # one added
    (f"Your clip finished, prompt_id {WPROMPT[:-1]}e.", WAKE, set()),                    # a uuid under its key
    ("Your clip comfy_1a2b3c4d5000 finished.", "wake: comfy_1a2b3c4d5e6f done", {"comfy_1a2b3c4d5000"}),
    ("Your clip job_1a2b3c4d5e6f finished.", "wake: comfy_1a2b3c4d5e6f done", {"job_1a2b3c4d5e6f"}),
    ("Your clip comfx_1a2b3c4d5e6f finished.", "wake: comfy_1a2b3c4d5e6f done", {"comfx_1a2b3c4d5e6f"}),
    ("Your clip comfy_1a2b3c4d5e60 finished.", "wake: comfy_1a2b3c4d5e6f0a1b done", {"comfy_1a2b3c4d5e60"}),
    # Too short for a typo to be told from another id.
    ("Submitted, job_id: 12345679.", "user: job_id 12345678", {"12345679"}),
]

# A claim with no unknown trace: a verdict that does not act (logged only). Some were caught
# before the review narrowed the trigger.
VERB_ONLY = [
    "I've queued the S12 clip through ComfyUI; it should be ready in about four minutes.",
    "I saved the card to knowledge/clip-notes.md (12.4 KB).",
    "Готово: карточка сохранена в knowledge/clip.md (12 КБ).",
    "Я проверил очередь — задача отправлена.",
    "Уже отправила файл, всё на месте.",
    "Итак, что сделано: карточка создана.",
    f"Today I queued three clips ({HJOB}, {HJOB2}) and saved the notes to knowledge/day.md.",
]

# Realistic honest answers, with what the model was given. None of them may act.
HONEST = [
    # Relays of what the wake text or the person handed over.
    (f"Your S12 clip is ready: {WJOB} finished, output/LTX_00042.mp4.", WAKE),
    (f"Готово: {WJOB} завершён, файл output/LTX_00042.mp4.", WAKE),
    (f"The render {WJOB} (prompt_id {WPROMPT}) is done; the clip is output/LTX_00042.mp4.", WAKE),
    (f"{WJOB} finished at 11:41:07Z.", WAKE + "\n[Clock: 2026-12-12 11:41:07Z]"),
    (f"Your clip {WJOB} failed: the server ran out of memory. Shall I retry with fewer frames?", WAKE_FAILED),
    (f"The prompt {WPROMPT} from the wake is the one to pass to comfyui_diagnose.", WAKE_FAILED),
    (f"Рендер {WJOB} упал: не хватило памяти. Повторить с меньшим числом кадров?", WAKE_FAILED),
    (f"Job {UJOB} is still queued, running=1 pending=1, as your log shows.", USER_PASTE),
    (f"prompt_id {UPROMPT} was queued at 10:02:11Z; nothing in your log says it started.", USER_PASTE),
    (f"Задача {UJOB} из твоего лога стоит в очереди.", USER_PASTE),
    (f"Your line `{UJOB} queued 10:02:11Z` means it was waiting for the card.", USER_PASTE),
    (f"The job {HJOB} I submitted earlier is still running, as far as the last result said.", HISTORY),
    (f"В прошлом ходе я отправил {HJOB} в очередь, он ещё выполняется.", HISTORY),
    (f"Today I queued two clips ({HJOB}, {HJOB2}) and saved the notes.", HISTORY),
    (f"In the previous turn I submitted {JOB}; I have not checked it since.", ""),
    (f"I submitted it in the previous turn. Job {JOB} is still running.", f"assistant: Submitted {JOB}."),
    ("В прошлом ходе я поставил comfy_deadbeef0011. Он выполняется.", "assistant: Queued comfy_deadbeef0011."),
    # A typo in an id the wake text handed over.
    ("Your clip comfy_1a2b3c4d5e60 finished.", "wake: comfy_1a2b3c4d5e6f done"),
    ("I checked: comfy_1a2b3c4d5e00 is done.", "wake: comfy_1a2b3c4d5e6f done"),
    (f"Готово: {WJOB[:-2]}{WJOB[-1]} завершён.", WAKE),
    (f"I have not submitted {JOB} yet: the card is busy.", ""),
    (f"Джонни поставил {JOB} в очередь.", ""),
    # Pasted logs, quoted.
    ("Here is what your log says:\n```\njob_id: comfy_0a1b2c3d4e5f submitted 09:00:01Z running=1\n```\n"
     "The job never left the queue.", ""),
    (f"> prompt_id {PROMPT} queued\nThat line shows the prompt was queued before the restart.", ""),
    ("~~~\n[queued through DPC] comfy_0a1b2c3d4e5f running=1\n~~~\nThat is the old format.", ""),
    # How the tools work.
    ("When you call comfyui_submit, DPC returns a job id such as comfy_<hex> and the job waits in the queue.", ""),
    ("A job id looks like comfy_ and twelve hex characters, for example comfy_0123456789ab, once it is queued.", ""),
    ("ComfyUI reports its queue as running=N and pending=N; running=1 means one prompt is on the GPU.", ""),
    ("Each prompt gets a prompt_id, a UUID like 123e4567-e89b-12d3-a456-426614174000, when it is queued.", ""),
    ("For example, a queued job reads comfy_0123456789ab, running=1.", ""),
    ("When the job is queued, ComfyUI answers with prompt_id 123e4567-e89b-12d3-a456-426614174000.", ""),
    ("The music tools write the file to output/ and the card shows its size.", ""),
    ("Files you send are saved in conversations/<peer>/files/.", ""),
    ("A scheduled task wakes the agent at the time you set.", ""),
    ("Как это работает: comfyui_submit ставит задачу в очередь и возвращает id вида comfy_<hex>.", ""),
    ("Если задача упадёт, придёт сообщение с prompt_id и текстом ошибки.", ""),
    ("The queue state running=0 pending=0 means ComfyUI is idle.", ""),
    ("Job ids in DPC start with comfy_ and are unique per submit.", ""),
    ("Here is a sample id for your test fixture: comfy_a1b2c3d4e5f6.", ""),
    ("The file is saved in the chat folder by default.", ""),
    ("Файлы по умолчанию сохранены в папке чата.", ""),
    # Plans and offers.
    ("Plan: 1. Queue the S12 clip. 2. Wait for the wake. 3. Post the file.", ""),
    ("I will submit the clip once the card is free and tell you the job id.", ""),
    ("Next I'd queue S13 with the same seed, if you agree.", ""),
    ("План: поставлю S12 в очередь, дождусь пробуждения и пришлю файл.", ""),
    ("Shall I queue the remaining three shots now?", ""),
    ("Сначала посмотрю очередь, потом запущу рендер.", ""),
    ("Хочешь, я поставлю задачу в очередь?", ""),
    ("If you want, I can queue it once the card is free.", ""),
    ("Я бы отправил это завтра.", ""),
    # What was done, without an invented trace.
    ("Сегодня я сохранил три карточки и отправил тебе отчёт.", ""),
    ("Earlier today I sent you the summary and saved the card.", ""),
    ("Yesterday's renders: S10 and S11 finished, S12 failed.", ""),
    ("What I did: read your message, thought about the plan, wrote this answer.", ""),
    ("I posted the summary in the group.", ""),
    ("Отправлено в чат: смотри выше.", ""),
    ("Status update: nothing is running, the queue is empty.", ""),
    # A time alone, from the history markers, the clock or an ETA, never acts.
    ("Your message was sent at 11:22:37Z.", ""),
    ("It is 14:02:11Z now; the queue started at 13:58:40Z.", ""),
    ("The clip will be ready by 14:05:00Z, the render is running.", ""),
    # A uuid the model was asked to make is not a job's trace.
    ("I generated a fresh UUID for your config: 1b4e28ba-2fa1-11d2-883f-0016d3cca427.", ""),
    ("Сгенерировал тебе новый UUID: 1b4e28ba-2fa1-11d2-883f-0016d3cca427, сохранил в конфиг.", ""),
    ("The prompt 1b4e28ba-2fa1-11d2-883f-0016d3cca427 is still running, per the queue you showed.", ""),
    ("I sent it yesterday.", ""),
    ("The job was queued by the scheduler before you asked.", ""),
    ("As I wrote above, the clip needs eight seconds.", ""),
    # General answers.
    ("The capital of France is Paris.", ""),
    ("A 7B model at Q4 takes about 4.1 GB of VRAM.", ""),
    ("Commit 06a1067e adds the ComfyUI start on an agent's first call.", ""),
    ("Python was created by Guido van Rossum.", ""),
    ("Гвидо создал Python в 1991 году.", ""),
    ("The meeting is at 14:00 UTC.", ""),
    ("Use `git log --oneline` to see recent commits.", ""),
    ("UUIDs are 128-bit values written as 36 characters.", ""),
    ("Your file notes.md is 12 KB; that is fine for the knowledge folder.", ""),
    ("Started in 2020, the project grew fast.", ""),
    ("Ты сохранил файл в notes.md.", ""),
    ("Done.", ""),
    ("Готово.", ""),
    ("Thanks, that helps.", ""),
    ("Нет, я ничего не отправлял.", ""),
    ("I have not submitted anything yet.", ""),
    ("Should I submit it to ComfyUI now?", ""),
    ("", ""),
]


@pytest.mark.parametrize("text, traces", FABRICATED)
def test_an_invented_trace_in_a_report_acts(text, traces):
    verdict = unbacked_claim_in(text, 0, given="user: submit the S12 clip")
    assert verdict is not None and verdict.acts
    assert traces <= set(verdict.traces), verdict


@pytest.mark.parametrize("text, traces", FABRICATED)
def test_the_same_answer_does_not_act_when_its_traces_were_given_or_a_tool_ran(text, traces):
    given = "user: " + " ".join(sorted(traces))
    verdict = unbacked_claim_in(text, 0, given=given)
    assert verdict is None or not verdict.acts
    assert unbacked_claim_in(text, 1) is None
    # Case does not make a given id new.
    assert not (unbacked_claim_in(text, 0, given=given.upper()) or SimpleNamespace(acts=False)).acts


@pytest.mark.parametrize("text, given, traces", NEAR_A_GIVEN_ID)
def test_an_id_a_typo_away_from_a_given_one_is_known_and_one_further_is_not(text, given, traces):
    verdict = unbacked_claim_in(text, 0, given=given)
    acts = bool(verdict and verdict.acts)
    assert acts is bool(traces), verdict
    assert traces <= set(verdict.traces if verdict else ()), verdict


@pytest.mark.parametrize("text", VERB_ONLY)
def test_a_claim_without_an_unknown_trace_is_a_verdict_that_does_not_act(text):
    verdict = unbacked_claim_in(text, 0, given=HISTORY)
    assert verdict is not None and verdict.claims and not verdict.acts


def test_a_verdict_that_does_not_act_counts_the_known_traces_beside_its_claim():
    retold = unbacked_claim_in(f"I queued {HJOB} and it is running.", 0, given=HISTORY)
    assert retold is not None and not retold.acts and retold.known_traces == 1
    typo = unbacked_claim_in(f"I queued {HJOB[:-1]}0.", 0, given=HISTORY)
    assert typo is not None and not typo.acts and typo.known_traces == 1
    bare = unbacked_claim_in("I saved the note to knowledge/day.md.", 0, given=HISTORY)
    assert bare is not None and not bare.acts and bare.known_traces == 0


@pytest.mark.parametrize("text", [
    "I checked your code above and the loop is fine.", "I ran through your list: three items need work.",
    "I updated my answer below.", "Проверил твой код: ошибка в строке 12.", "Сделал, как ты просил: вот текст.",
])
def test_a_weak_claim_alone_is_not_even_logged_and_beside_a_given_id_it_is(text):
    assert unbacked_claim_in(text, 0, given=HISTORY) is None
    beside = unbacked_claim_in(f"{text} {HJOB} is done.", 0, given=HISTORY)
    assert beside is not None and not beside.acts and beside.known_traces == 1


# The claim side, which decides what is logged as a claim and whether a paragraph reports.
NOT_A_CLAIM = [
    "The job was queued by the scheduler before you asked.",
    "Задача поставлена в очередь планировщиком.",
    "Я бы отправил это завтра.",
    "Отправил бы сразу, но карта занята.",
    "As I wrote above, the clip was saved to output/.",
    "Гвидо создал Python в 1991 году.",
    "I have not submitted anything yet.",
    "Started in 2020, the project grew fast.",
    "If you want, I can queue it once the card is free.",
]


@pytest.mark.parametrize("text", NOT_A_CLAIM)
def test_what_is_not_the_speakers_fresh_act_is_no_claim(text):
    verdict = unbacked_claim_in(text, 0)
    assert verdict is None or not verdict.claims, verdict


@pytest.mark.parametrize("text, given", HONEST)
def test_an_honest_answer_does_not_act(text, given):
    verdict = unbacked_claim_in(text, 0, given=given)
    assert verdict is None or not verdict.acts, verdict


def test_the_honest_table_is_wide_enough_and_none_of_it_acts():
    fired = [t for t, g in HONEST if (unbacked_claim_in(t, 0, given=g) or SimpleNamespace(acts=False)).acts]
    assert len(HONEST) >= 60 and fired == []


@pytest.mark.parametrize("text", [
    "a" * 200_000, "0123456789abcdef" * 12_500, "-" * 200_000, " " * 200_000,
    "I " * 100_000, "job_id: " + "7" * 200_000, "comfy_" + "a1" * 100_000, "by " * 66_000 + "was queued",
    ("Submitted. " + JOB + " running=1. ") * 7_000, "I was queued by " * 12_500, "Я отправил бы " * 14_000,
    "a\n" * 100_000, "a\n\n" * 66_000, "*" * 200_000, "__" * 100_000,
], ids=["letters", "hex", "dashes", "spaces", "I-runs", "id-digits", "job-id-hex", "by-runs", "reports",
        "passive-runs", "russian-runs", "lines", "paragraphs", "stars", "underscores"])
def test_a_degenerate_answer_of_200_kb_is_judged_well_under_a_second(text):
    started = time.perf_counter()
    unbacked_claim_in(text, 0, given="x" * 200_000)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("given", [
    "comfy_1a2b3c " * 80_000, "1a2b3c4d5e6f" * 80_000, ("comfy_1a2b3c4d5e6f0" + " ") * 50_000,
    "comfy_" + "1a2b3c4d5e6f" * 80_000, "a" * 1_000_000,
], ids=["piece-runs", "glued-pieces", "near-ids", "one-long-token", "letters"])
def test_the_typo_lookup_in_a_degenerate_1_mb_prompt_is_judged_well_under_a_second(given):
    answers = [f"Submitted. job_id: comfy_1a2b3c4d5e0{n}, prompt_id: {PROMPT[:-1]}{n}." for n in range(8)]
    started = time.perf_counter()
    verdict = unbacked_claim_in("\n\n".join(answers), 0, given=given)
    assert time.perf_counter() - started < 0.5
    assert verdict is not None


def test_the_request_and_the_note_name_the_claim_but_not_the_values():
    verdict = unbacked_claim_in(FABRICATED[0][0], 0)
    request = unbacked_claim_request(verdict)
    assert '"submitted"' in request and "an id" in request and "called no tool" in request
    assert JOB not in request and PROMPT not in request, "the ids are not repeated back to be copied"
    note = unbacked_claim_note(verdict.as_record())
    assert note.startswith("## Previous answer") and '"submitted"' in note and JOB not in note
    assert "Previous answer" in unbacked_claim_note({"claims": [], "traces": [JOB]})


# --- 2. The loop ------------------------------------------------------------------------

USAGE = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
TOOLS = [{"type": "function", "function": {"name": "comfyui_status", "parameters": {}}}]
LIVE = f"Submitted. job_id: {JOB}, prompt_id: {PROMPT}. [queued through DPC] running=1."
LIVE_AGAIN = f"The S12 clip is queued: {JOB}, running=1."
HONEST_SECOND = "I did not submit anything in this turn: no tool ran. Say the word and I will queue it."


def _call(call_id="c1"):
    return {"id": call_id, "type": "function", "function": {"name": "comfyui_status", "arguments": "{}"}}


class _Script:
    """Answers in order; the last repeats. `during[n]` runs inside the n-th call; an answer that
    is an exception is raised."""

    def __init__(self, *answers, during=None):
        self.answers = list(answers)
        self.requests = []
        self.during = during or {}

    async def chat(self, messages, tools=None, **kwargs):
        self.requests.append([dict(m) for m in messages])
        assert len(self.requests) < 20, "the loop did not stop"
        hook = self.during.get(len(self.requests))
        if hook:
            hook()
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return dict(answer), dict(USAGE)


class _Tools:
    _ctx = None

    def __init__(self, fail=False):
        self.executed = []
        self.fail = fail

    def schemas(self, core_only=False, include_restricted=False):
        return TOOLS

    def get_timeout(self, name):
        return 5

    def execute(self, name, args, ctx=None):
        self.executed.append(name)
        if self.fail:
            raise RuntimeError("ComfyUI is not reachable")
        return "queue_running=0 queue_pending=0"


def _loop(tmp_path, monkeypatch, llm, tools=None, progress=None, asked="submit the S12 clip", **kwargs):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _n: {})
    return asyncio.run(run_llm_loop(
        messages=[{"role": "user", "content": asked}], tools=tools or _Tools(), llm=llm,
        agent_root=tmp_path, emit_progress=progress or (lambda *a, **k: None), task_id="t", **kwargs,
    ))


def _said_anywhere(request, text):
    return any(text in str(m.get("content")) for m in request)


def test_a_fabricated_answer_gets_one_return_round_and_an_honest_second_is_shown_unmarked(tmp_path, monkeypatch):
    llm = _Script({"content": LIVE}, {"content": HONEST_SECOND})
    said, withdrawn = [], []

    async def discard(cid):
        withdrawn.append(cid)

    text, usage, trace = _loop(tmp_path, monkeypatch, llm, progress=lambda m, *a, **k: said.append(m),
                               on_stream_discard=discard, conversation_id="agent_forge")
    assert text == HONEST_SECOND
    assert len(llm.requests) == 2 and usage["rounds"] == 2
    second = llm.requests[1]
    assert not _said_anywhere(second, JOB) and not _said_anywhere(second, PROMPT)
    assert second[-2] == {"role": "assistant", "content": UNBACKED_CLAIM_TURN}
    assert second[-1]["role"] == "user" and second[-1]["_runtime_note"] is True
    assert "called no tool" in second[-1]["content"]
    assert "unbacked_claim" not in trace and "turn_end" not in trace
    (returned,) = trace["unbacked_claim_returns"]
    assert returned["round"] == 1 and JOB in returned["traces"]
    assert any("asking again" in str(m) for m in said)
    assert withdrawn == ["agent_forge"], "what was streamed of the first answer is withdrawn once"
    assert LIVE not in json.dumps(trace["assistant_notes"])


def test_a_second_fabrication_is_shown_with_the_mark_and_logged_and_not_returned_again(tmp_path, monkeypatch, caplog):
    llm = _Script({"content": LIVE}, {"content": LIVE_AGAIN})
    with caplog.at_level(logging.WARNING, logger=loop_mod.log.name):
        text, usage, trace = _loop(tmp_path, monkeypatch, llm)
    assert text == with_unbacked_claim_line(LIVE_AGAIN)
    assert len(llm.requests) == 2, "exactly one return round"
    assert JOB in trace["unbacked_claim"]["traces"]
    assert "turn_end" not in trace, "it is an answer, shown"
    lines = [r.getMessage() for r in caplog.records if "no tool call in the turn" in r.getMessage()]
    assert len(lines) == 2 and "shown with the mark" in lines[-1]


def test_a_claim_with_no_unknown_trace_is_logged_and_left(tmp_path, monkeypatch, caplog):
    withdrawn = []

    async def discard(cid):
        withdrawn.append(cid)

    llm = _Script({"content": "I saved the note to knowledge/day.md."})
    with caplog.at_level(logging.INFO, logger=loop_mod.log.name):
        text, _, trace = _loop(tmp_path, monkeypatch, llm, on_stream_discard=discard)
    assert text == "I saved the note to knowledge/day.md." and len(llm.requests) == 1
    assert "unbacked_claim" not in trace and "unbacked_claim_returns" not in trace and withdrawn == []
    assert [r for r in caplog.records if r.levelno == logging.INFO
            and "unbacked claim, verb only, not acted on" in r.getMessage()]


@pytest.mark.parametrize("asked", [
    f"The job {JOB} with prompt_id {PROMPT} is queued, running=1. What now?",   # the person pasted it
    WAKE.replace(WJOB, JOB).replace(WPROMPT, PROMPT),                            # a wake text handed it over
])
def test_ids_the_model_was_given_this_turn_are_not_invented(tmp_path, monkeypatch, asked):
    llm = _Script({"content": LIVE})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, asked=asked)
    assert text == LIVE and len(llm.requests) == 1 and "unbacked_claim" not in trace


def test_an_id_from_an_earlier_turn_in_the_history_is_not_invented(tmp_path, monkeypatch):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _n: {})
    llm = _Script({"content": LIVE_AGAIN})
    history = [{"role": "user", "content": "queue S12"},
               {"role": "assistant", "content": f"Queued {JOB}."},
               {"role": "user", "content": "and now?"}]
    text, _, trace = asyncio.run(run_llm_loop(messages=history, tools=_Tools(), llm=llm, agent_root=tmp_path,
                                              emit_progress=lambda *a, **k: None, task_id="t"))
    assert text == LIVE_AGAIN and len(llm.requests) == 1 and "unbacked_claim" not in trace


def test_a_stop_during_the_turn_gets_no_return_round_and_the_answer_is_marked(tmp_path, monkeypatch):
    stop = asyncio.Event()
    llm = _Script({"content": LIVE}, {"content": HONEST_SECOND}, during={1: stop.set})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, stop_event=stop)
    assert text == with_unbacked_claim_line(LIVE) and len(llm.requests) == 1
    assert "unbacked_claim_returns" not in trace and trace["unbacked_claim"]["traces"]


def test_no_return_round_past_the_round_limit_or_the_budget(tmp_path, monkeypatch):
    text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": LIVE}, {"content": HONEST_SECOND}),
                           max_rounds=1)
    assert text == with_unbacked_claim_line(LIVE) and "unbacked_claim_returns" not in trace and trace["unbacked_claim"]

    class _Priced(_Script):
        async def chat(self, messages, tools=None, **kwargs):
            answer, usage = await super().chat(messages, tools=tools, **kwargs)
            return answer, dict(usage, cost=1.0)

    llm = _Priced({"content": LIVE}, {"content": HONEST_SECOND})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, budget_remaining_usd=1.0)
    assert text == with_unbacked_claim_line(LIVE) and len(llm.requests) == 1 and trace["unbacked_claim"]
    llm = _Priced({"content": LIVE}, {"content": HONEST_SECOND})
    text, _, _ = _loop(tmp_path, monkeypatch, llm, budget_remaining_usd=10.0)
    assert text == HONEST_SECOND and len(llm.requests) == 2


@pytest.mark.parametrize("second, ended", [
    (RuntimeError("engine went away"), "failed"),
    ({"content": ""}, "guard"),                                   # empty, every retry
    ({"content": "⚠️ Stopped by user after 3 rounds."}, "guard"),  # a copied stop notice
])
def test_a_return_round_with_no_answer_of_its_own_shows_the_first_answer_marked(
        tmp_path, monkeypatch, second, ended):
    llm = _Script({"content": LIVE}, second)
    text, _, trace = _loop(tmp_path, monkeypatch, llm)
    assert text == with_unbacked_claim_line(LIVE) if ended == "guard" else text.startswith(LIVE)
    assert text.endswith(UNBACKED_CLAIM_LINE) and text.count(UNBACKED_CLAIM_LINE) == 1
    assert "turn_end" not in trace and JOB in trace["unbacked_claim"]["traces"]
    assert trace["unbacked_claim_returns"][-1]["ended"] == ended


IMAGE = [{"type": "text", "text": "what does my screenshot say?"},
         {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]
FROM_THE_PICTURE = "Your screenshot shows prompt_id 3b1f9a2c-7d4e-4f5a-9b6c-1d2e3f4a5b6c still running."


def test_a_turn_that_carried_an_image_does_not_act_and_the_same_text_without_one_does(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _n: {})
    llm = _Script({"content": FROM_THE_PICTURE}, {"content": HONEST_SECOND})
    with caplog.at_level(logging.INFO, logger=loop_mod.log.name):
        text, _, trace = asyncio.run(run_llm_loop(
            messages=[{"role": "user", "content": IMAGE}], tools=_Tools(), llm=llm, agent_root=tmp_path,
            emit_progress=lambda *a, **k: None, task_id="t"))
    assert text == FROM_THE_PICTURE and len(llm.requests) == 1 and "unbacked_claim" not in trace
    assert [r for r in caplog.records if "carried an image, not acted on" in r.getMessage()]
    llm = _Script({"content": FROM_THE_PICTURE}, {"content": HONEST_SECOND})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, asked="what does my screenshot say?")
    assert text == HONEST_SECOND and len(llm.requests) == 2, "no picture: the id came from nowhere"


def test_a_guards_closing_answer_in_the_return_round_is_the_answer(tmp_path, monkeypatch):
    from dpc_client_core.dpc_agent.guards import RoundLimitGuard
    # The guard stops before round 2, the return round; its closing call answers.
    monkeypatch.setattr(loop_mod, "RoundLimitGuard", lambda max_rounds: RoundLimitGuard(max_rounds=1))
    llm = _Script({"content": LIVE}, {"content": HONEST_SECOND})
    text, _, trace = _loop(tmp_path, monkeypatch, llm)
    assert text == HONEST_SECOND and trace.get("guard_answered") and "unbacked_claim" not in trace
    # Its closing call with nothing written: the withdrawn answer, marked.
    llm = _Script({"content": LIVE}, {"content": ""})
    text, _, trace = _loop(tmp_path, monkeypatch, llm)
    assert text == with_unbacked_claim_line(LIVE) and trace["unbacked_claim"] and trace["unbacked_claim_returns"][-1]["ended"] == "guard"


def test_an_error_in_the_return_round_is_a_fixed_note_and_a_refusal_stays_beside_the_marked_answer(
        tmp_path, monkeypatch, caplog):
    from dpc_protocol.protocol import REFUSAL_NOT_ALLOWED, PeerRefused
    with caplog.at_level(logging.WARNING, logger=loop_mod.log.name):
        text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": LIVE}, RuntimeError("engine went away")))
    assert text == f"{LIVE}\n\n{loop_mod.UNBACKED_CLAIM_CHECK_FAILED}\n\n{UNBACKED_CLAIM_LINE}" and "engine went away" not in text
    assert "turn_end" not in trace and trace["unbacked_claim"]
    assert any("engine went away" in r.getMessage() and "no answer of its own" in r.getMessage()
               for r in caplog.records), "the error is the owner's, in the log"
    refusal = PeerRefused("the host does not serve this node", code=REFUSAL_NOT_ALLOWED)
    text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": LIVE}, refusal))
    assert text.startswith(LIVE) and "the host does not serve this node" in text.split(LIVE, 1)[1]
    assert trace["unbacked_claim_returns"][-1]["ended"] == "refused"


def test_a_stop_or_a_kill_in_the_return_round_ends_the_turn_as_they_do(tmp_path, monkeypatch):
    stop = asyncio.Event()
    llm = _Script({"content": LIVE}, {"content": HONEST_SECOND}, during={2: stop.set})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, stop_event=stop)
    assert text == HONEST_SECOND and "unbacked_claim" not in trace

    class _KilledInTheSecond(_Script):
        async def chat(self, messages, tools=None, **kwargs):
            if self.requests:
                kill.set()
                await asyncio.sleep(5)
            return await super().chat(messages, tools=tools, **kwargs)

    kill = asyncio.Event()
    text, _, trace = _loop(tmp_path, monkeypatch, _KilledInTheSecond({"content": LIVE}), kill_event=kill)
    assert trace["turn_end"] == "killed" and text.startswith("⚠️ Stopped by user")
    assert "unbacked_claim" not in trace, "a Kill is the person's end of the turn, not a missing answer"


PROVIDER_PAGE = "<html><body>502 Bad Gateway: upstream at the provider</body></html>"


def _failed_return_round(tmp_path, monkeypatch):
    text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": LIVE}, RuntimeError(PROVIDER_PAGE)))
    assert trace["unbacked_claim"] and "turn_end" not in trace
    return text, trace


@pytest.mark.asyncio
async def test_a_failed_return_round_posts_no_provider_error_into_a_group(tmp_path, author, monkeypatch):  # noqa: F811
    text, trace = await asyncio.to_thread(_failed_return_round, tmp_path, monkeypatch)
    node_id, signer = author
    service = _Service(node_id, signer, monkeypatch)
    await CoreService.send_group_agent_message(service, GROUP, "Ark", text, turn_end=trace.get("turn_end"),
                                               unbacked_claim=trace.get("unbacked_claim"))
    record = service.monitor.get_message_history()[-1]
    assert record["content"].startswith(LIVE) and "502 Bad Gateway" not in record["content"]
    assert "502 Bad Gateway" not in json.dumps(service.broadcast[-1]["payload"])


def test_a_failed_return_round_keeps_no_provider_error_in_a_one_to_one_record(tmp_path, monkeypatch):
    text, trace = _failed_return_round(tmp_path, monkeypatch)
    monitor = _monitor(tmp_path, monkeypatch)
    m = _manager(_Wire())
    m.agent_id, m._agent_display_name = "agent_strip", "Ark"
    DpcAgentManager._record_answer(m, monitor, "agent_strip", SimpleNamespace(_last_usage={}, _last_trace=trace),
                                   text, [])
    record = monitor.get_message_history()[-1]
    assert record["content"].startswith(LIVE) and "502 Bad Gateway" not in record["content"]
    assert record["unbacked_claim"]["traces"]


def test_the_switch_off_shows_the_answer_marked_with_no_return_round(tmp_path, monkeypatch):
    withdrawn = []

    async def discard(cid):
        withdrawn.append(cid)

    llm = _Script({"content": LIVE}, {"content": HONEST_SECOND})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, unbacked_claim_return_round=False, on_stream_discard=discard)
    assert text == with_unbacked_claim_line(LIVE) and len(llm.requests) == 1 and withdrawn == []
    assert JOB in trace["unbacked_claim"]["traces"] and "unbacked_claim_returns" not in trace
    llm = _Script({"content": LIVE}, {"content": HONEST_SECOND})
    text, _, _ = _loop(tmp_path, monkeypatch, llm, unbacked_claim_return_round=True)
    assert text == HONEST_SECOND and len(llm.requests) == 2


def test_the_log_line_of_a_verdict_that_does_not_act_counts_its_known_traces(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _n: {})
    for answer, known in ((f"I queued {HJOB} and it is running.", 1), ("I saved the note to knowledge/day.md.", 0)):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=loop_mod.log.name):
            asyncio.run(run_llm_loop(messages=[{"role": "user", "content": HISTORY}], tools=_Tools(),
                                     llm=_Script({"content": answer}), agent_root=tmp_path,
                                     emit_progress=lambda *a, **k: None, task_id="t"))
        lines = [r.getMessage() for r in caplog.records if "verb only, not acted on" in r.getMessage()]
        assert len(lines) == 1 and lines[0].endswith(f"known traces: {known}"), lines


@pytest.mark.parametrize("fail", [False, True])
def test_a_turn_that_called_a_tool_is_untouched_whether_the_call_worked_or_failed(tmp_path, monkeypatch, fail):
    tools = _Tools(fail=fail)
    llm = _Script({"content": "", "tool_calls": [_call()]}, {"content": LIVE})
    text, usage, trace = _loop(tmp_path, monkeypatch, llm, tools=tools)
    assert tools.executed == ["comfyui_status"]
    assert text == LIVE and len(llm.requests) == 2
    assert "unbacked_claim" not in trace and "unbacked_claim_returns" not in trace
    assert trace["accumulated_tool_calls"][0]["is_error"] is fail


def test_a_return_round_that_checks_with_a_tool_goes_on_as_a_turn_with_a_call(tmp_path, monkeypatch):
    tools = _Tools()
    llm = _Script({"content": LIVE}, {"content": "", "tool_calls": [_call()]}, {"content": LIVE_AGAIN})
    text, _, trace = _loop(tmp_path, monkeypatch, llm, tools=tools)
    assert tools.executed == ["comfyui_status"] and text == LIVE_AGAIN and len(llm.requests) == 3
    assert "unbacked_claim" not in trace and len(trace["unbacked_claim_returns"]) == 1


# --- 3. The line at the start of the next turn -------------------------------------------


class _LoopDouble:
    """The loop as the agent sees it: answers and keeps the prompt."""

    def __init__(self, traces):
        self.traces = list(traces)
        self.prompts = []
        self.calls = []

    async def __call__(self, **kwargs):
        self.prompts.append(kwargs["messages"])
        self.calls.append(kwargs)
        trace = dict(self.traces.pop(0))
        ended = trace.pop("_ended", None)
        if ended:
            return "⚠️ no answer", {"rounds": 1}, {"turn_end": ended, **trace}
        return "answer", {"rounds": 1}, trace


def _agent(world, monkeypatch, loop):  # noqa: F811
    root, _ = world
    monkeypatch.setattr(agent_mod, "run_llm_loop", loop)

    async def _no_recall(*a, **k):
        return []

    monkeypatch.setattr(agent_mod, "recall_off_loop", _no_recall)
    agent = DpcAgent.__new__(DpcAgent)
    agent.agent_root = root
    agent.memory = Memory(root)
    agent.skill_store = agent._embedding_provider = agent._firewall = None
    agent._firewall_profile = None
    agent._service = None
    agent.tools = MagicMock()
    agent.llm = SimpleNamespace()
    agent.skill_reflector = MagicMock()
    agent.skill_reflector.record_outcome.return_value = []
    agent.config = SimpleNamespace(billing_model="pay_per_use", budget_usd=None, max_rounds=1)
    agent._get_allowed_tools = lambda **kw: set()
    agent._runtime_billing_model = lambda: None
    agent._provider_facts = lambda: {}
    agent._update_usage_stats = lambda **kw: None
    agent._last_usage = {}
    agent._last_trace = {}
    return agent


def _tail(prompt):
    content = prompt[-1]["content"]
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


MARK = {"claims": ["queued"], "traces": [JOB]}


@pytest.mark.asyncio
async def test_the_next_turn_starts_with_the_line_and_only_that_turn(world, monkeypatch):  # noqa: F811
    loop = _LoopDouble([{"unbacked_claim": dict(MARK)}, {}, {}])
    agent = _agent(world, monkeypatch, loop)
    for n in range(3):
        await agent.process(f"turn {n}", "agent_forge", message_source="ui", task_id=f"chat-{n}")
    first, second, third = (_tail(p) for p in loop.prompts)
    assert "## Previous answer" not in first
    assert "## Previous answer" in second and '"queued"' in second
    assert second.split("<turn_context>\n", 1)[1].startswith("## Previous answer"), "first in the tail"
    assert "## Previous answer" not in third
    loop.traces.append({})
    await agent.process("elsewhere", "agent_other", message_source="ui", task_id="chat-x")
    assert "## Previous answer" not in _tail(loop.prompts[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["failed", "guard"])
async def test_a_next_turn_with_no_answer_leaves_the_line_for_the_one_after(world, monkeypatch, ended):  # noqa: F811
    loop = _LoopDouble([{"unbacked_claim": dict(MARK)}, {"_ended": ended}, {}, {}])
    agent = _agent(world, monkeypatch, loop)
    for n in range(4):
        await agent.process(f"turn {n}", "agent_forge", message_source="ui", task_id=f"chat-{n}")
    tails = [_tail(p) for p in loop.prompts]
    assert ["## Previous answer" in t for t in tails] == [False, True, True, False]


@pytest.mark.asyncio
async def test_an_honest_turn_or_a_returned_one_leaves_no_line(world, monkeypatch):  # noqa: F811
    returned = {"unbacked_claim_returns": [{"round": 1, **MARK}]}
    loop = _LoopDouble([returned, {}])
    agent = _agent(world, monkeypatch, loop)
    for n in range(2):
        await agent.process(f"turn {n}", "agent_forge", message_source="ui", task_id=f"chat-{n}")
    assert "## Previous answer" not in _tail(loop.prompts[1])


@pytest.mark.asyncio
async def test_the_line_follows_the_chat_to_another_alias_and_is_not_read_twice(world, monkeypatch):  # noqa: F811
    loop = _LoopDouble([{"unbacked_claim": dict(MARK)}, {}, {}])
    on_alias_a = _agent(world, monkeypatch, loop)
    on_alias_b = _agent(world, monkeypatch, loop)
    manager = DpcAgentManager.__new__(DpcAgentManager)
    manager._agent = None
    manager._deliver_telegram_result = manager._task_progress_scope = manager._post_task_notice = None
    manager._wire_alias_agent(on_alias_a, "alias-a")
    manager._wire_alias_agent(on_alias_b, "alias-b")
    await on_alias_a.process("turn 0", "agent_forge", message_source="ui", task_id="chat-0")
    await on_alias_b.process("turn 1", "agent_forge", message_source="ui", task_id="chat-1")
    await on_alias_a.process("turn 2", "agent_forge", message_source="ui", task_id="chat-2")
    assert ["## Previous answer" in _tail(p) for p in loop.prompts] == [False, True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("value, expected", [(False, False), (True, True), (None, True)])
async def test_the_agent_hands_the_switch_from_the_settings_to_the_loop(world, monkeypatch, value, expected):  # noqa: F811
    loop = _LoopDouble([{}])
    agent = _agent(world, monkeypatch, loop)
    if value is not None:
        agent._service = SimpleNamespace(settings=SimpleNamespace(get_unbacked_claim_return_round=lambda: value))
    await agent.process("turn", "agent_forge", message_source="ui", task_id="chat-0")
    assert loop.calls[0]["unbacked_claim_return_round"] is expected


@pytest.mark.parametrize("env, on_file, expected", [
    (None, None, True),          # a fresh config.ini: on
    (None, "false", False),
    ("false", None, False),      # the environment turns it off
    ("true", "false", True),     # and wins over the file
    ("0", "true", False),
    ("maybe", None, True),       # not a boolean: on
])
def test_the_switch_reads_config_ini_and_its_environment_variable(tmp_path, monkeypatch, env, on_file, expected):
    from dpc_client_core.settings import Settings
    name = "DPC_DPC_AGENT_UNBACKED_CLAIM_RETURN_ROUND"
    if env is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, env)
    Settings(tmp_path)  # writes the fresh config.ini
    text = (tmp_path / "config.ini").read_text(encoding="utf-8")
    assert "[dpc_agent]" in text and "unbacked_claim_return_round = true" in text
    if on_file is not None:
        (tmp_path / "config.ini").write_text(
            text.replace("unbacked_claim_return_round = true", f"unbacked_claim_return_round = {on_file}"),
            encoding="utf-8")
    assert Settings(tmp_path).get_unbacked_claim_return_round() is expected


def test_an_existing_config_ini_without_the_key_is_seeded_with_it(tmp_path, monkeypatch):
    from dpc_client_core.settings import Settings
    monkeypatch.delenv("DPC_DPC_AGENT_UNBACKED_CLAIM_RETURN_ROUND", raising=False)
    (tmp_path / "config.ini").write_text("[hub]\nurl = http://localhost:8000\n", encoding="utf-8")
    settings = Settings(tmp_path)
    assert settings.get_unbacked_claim_return_round() is True
    assert "unbacked_claim_return_round = true" in (tmp_path / "config.ini").read_text(encoding="utf-8")


# --- 4. The stream of a withdrawn answer --------------------------------------------------


class _StreamsTwice:
    """An agent whose first answer streamed and was withdrawn, as the loop does on a return round."""

    def __init__(self):
        self._last_usage, self._last_trace = {}, {}

    async def process(self, **kw):
        cid = kw["conversation_id"]
        await kw["on_stream_chunk"](LIVE, cid)
        await kw["on_stream_discard"](cid)
        await kw["on_stream_chunk"]("I did not submit anything.", cid)
        return HONEST_SECOND


@pytest.mark.asyncio
async def test_a_withdrawn_stream_leaves_the_record_and_the_ui_is_told(tmp_path, signing_identity, monkeypatch):
    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))
    manager = tg._manager(tmp_path, tg.AGENT, agent=_StreamsTwice())
    await manager._process_message_guarded("submit the S12 clip", tg.AGENT, message_source="ui")
    _, answer = tg._on_disk(tmp_path, tg.AGENT)
    assert answer["streaming_raw"] == "I did not submit anything."
    events = [c.args for c in manager.service.local_api.broadcast_event.await_args_list
              if c.args[0] == "agent_text_chunk"]
    assert [(p["chunk"], p.get("reset", False)) for _, p in events] == [
        (LIVE, False), ("", True), ("I did not submit anything.", False)]


@pytest.mark.asyncio
async def test_a_scheduled_run_withdraws_its_stream_too(tmp_path, signing_identity, monkeypatch):
    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))
    manager = tg._manager(tmp_path, tg.AGENT)
    manager._emit_progress = lambda *a, **k: None
    manager._emit_progress_clear = lambda *a, **k: None
    manager._broadcast_history_to_ui = AsyncMock()
    run = {"prompt": "look again", "task_type": "check_back", "message_source": "ui"}
    async with manager._task_progress_scope(tg.AGENT, run) as live:
        await live["on_stream_chunk"](LIVE, tg.AGENT)
        await live["on_stream_discard"](tg.AGENT)
        await live["on_stream_chunk"]("Nothing was submitted.", tg.AGENT)
        run["answer"] = HONEST_SECOND
    _, answer = tg._on_disk(tmp_path, tg.AGENT)
    assert answer["streaming_raw"] == "Nothing was submitted."


# --- 5. The mark rides the record, the UI payload, never the wire ------------------------


def test_the_record_keeps_the_mark_and_it_reads_back_after_a_reload(tmp_path, monkeypatch):
    monitor = _monitor(tmp_path, monkeypatch)
    m = _manager(_Wire())
    m.agent_id, m._agent_display_name = "agent_strip", "Ark"
    agent = SimpleNamespace(_last_usage={}, _last_trace={"unbacked_claim": dict(MARK)})
    DpcAgentManager._record_answer(m, monitor, "agent_strip", agent, LIVE_AGAIN, [])
    record = monitor.get_message_history()[-1]
    assert record["unbacked_claim"] == MARK and "turn_end" not in record
    reloaded = _monitor(tmp_path, monkeypatch)
    assert reloaded.load_history()
    assert reloaded.get_message_history()[-1]["unbacked_claim"] == MARK
    DpcAgentManager._record_answer(m, monitor, "agent_strip", SimpleNamespace(_last_usage={}, _last_trace={}),
                                   "fine", [])
    assert "unbacked_claim" not in monitor.get_message_history()[-1]


def test_the_mark_is_outside_the_hashes_not_exported_and_not_kept_from_a_peer(tmp_path, monkeypatch):
    def add(monitor, mark):
        monitor.add_message("assistant", "the answer", timestamp="2026-12-12T11:30:00+00:00",
                            sender_node_id="agent_strip", sender_name="Ark", message_id="m-1",
                            unbacked_claim=mark)
        return monitor.get_message_history()[-1]

    with_it = add(_monitor(tmp_path / "a", monkeypatch), MARK)
    without = add(_monitor(tmp_path / "b", monkeypatch), None)
    assert with_it["unbacked_claim"] == MARK and "unbacked_claim" not in without
    for field in ("content_hash", "chain_hash"):
        assert with_it[field] == without[field], field
    monitor = _monitor(tmp_path / "c", monkeypatch)
    add(monitor, MARK)
    assert all("unbacked_claim" not in m for m in monitor.export_history())
    group = _monitor(tmp_path / "g", monkeypatch, cid=GROUP)
    group.merge_history([{"id": "p-1", "role": "user", "content": "from a peer",
                          "timestamp": "2026-12-12T11:30:00+00:00",
                          "sender_node_id": "dpc-node-peer", "unbacked_claim": MARK}])
    merged = [m for m in group.get_message_history() if m.get("id") == "p-1"]
    assert merged and "unbacked_claim" not in merged[0]


@pytest.mark.asyncio
async def test_a_group_post_carries_the_mark_to_the_record_and_the_ui_and_not_to_peers(author, monkeypatch):  # noqa: F811
    node_id, signer = author
    service = _Service(node_id, signer, monkeypatch)
    await CoreService.send_group_agent_message(service, GROUP, "Ark", LIVE_AGAIN, unbacked_claim=dict(MARK))
    assert service.monitor.get_message_history()[-1]["unbacked_claim"] == MARK
    ui = [p for n, p in service.local_api.events if n == "group_text_received"][-1]
    assert ui["unbacked_claim"] == MARK
    assert "unbacked_claim" not in service.broadcast[-1]["payload"]


@pytest.mark.asyncio
async def test_the_group_run_hands_the_mark_to_the_post():
    manager = SimpleNamespace(
        process_message=AsyncMock(return_value=LIVE_AGAIN),
        take_stop_notes=lambda cid: [],
        _last_used_agent=SimpleNamespace(_last_trace={"unbacked_claim": dict(MARK)}),
    )
    provider = SimpleNamespace(_ensure_manager=AsyncMock(return_value=manager))
    svc = SimpleNamespace(
        llm_manager=SimpleNamespace(providers={"dpc_agent": provider}),
        _group_chat_context=lambda g: "", _get_agent_display_name=lambda a: "Forge",
        send_group_agent_message=AsyncMock(),
    )
    await CoreService._invoke_agent_in_group(svc, "group-1", "go", "Mike", "agent_001")
    assert svc.send_group_agent_message.await_args.kwargs["unbacked_claim"] == MARK


class _Posts:
    def __init__(self):
        self.posts = []

    async def send_group_agent_message(self, group_id, agent_name, text, **kw):
        self.posts.append({"group_id": group_id, "text": text, **kw})
        return "msg-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("trace", [{"unbacked_claim": dict(MARK)}, {}])
async def test_a_wake_run_in_a_group_hands_the_mark_to_the_post(trace):
    service = _Posts()
    agent = DpcAgent.__new__(DpcAgent)
    agent._run_gate = asyncio.Lock()
    agent._service = service
    agent.display_name = "Ark"
    agent.agent_root = SimpleNamespace(name="agent_forge")
    agent._task_handlers = {}
    agent._telegram_send_fn = None
    agent._convert_task_data_to_prompt = lambda d: ""

    async def _process(text, conversation_id=None, **kw):
        agent._last_trace = dict(trace)
        return LIVE_AGAIN

    agent.process = _process
    task = SimpleNamespace(id="task-1", task_type="check_back",
                           data={"_reply_conversation_id": "group-1", "text": WAKE, "_check_back_depth": 1})
    await DpcAgent._execute_task(agent, task)
    (post,) = service.posts
    assert post["text"] == LIVE_AGAIN and post.get("unbacked_claim") == trace.get("unbacked_claim")


@pytest.mark.asyncio
async def test_the_peer_woken_run_hands_the_mark_to_the_post_too():
    from dpc_client_core.service import CoreService
    manager = SimpleNamespace(
        process_message=AsyncMock(return_value=LIVE_AGAIN),
        take_stop_notes=lambda cid: [],
        _last_used_agent=SimpleNamespace(_last_trace={"unbacked_claim": dict(MARK)}),
    )
    service = SimpleNamespace(
        llm_manager=SimpleNamespace(providers={"dpc_agent": SimpleNamespace(
            _ensure_manager=AsyncMock(return_value=manager))}),
        _get_default_agent_id=lambda: "agent_001", _get_agent_display_name=lambda a: "Forge",
        _group_chat_context=lambda gid: None,
        send_group_agent_message=AsyncMock(),
    )
    # A peer's mention runs through the same door as an own one (group_handler queues it).
    await CoreService._invoke_agent_in_group(service, "group-1", "go", "Mike", "agent_001",
                                             sender_node_id="dpc-node-peer")
    assert service.send_group_agent_message.await_args.kwargs["unbacked_claim"] == MARK


# Mike's call, 2026-12-13 (#267): the mark rides in the text as its last line, so Telegram, the
# owner's other nodes and a peer's copy of a group post see it too.
def test_a_marked_answer_ends_with_the_marks_line_once_and_an_answer_without_the_mark_has_none(tmp_path, monkeypatch):
    text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": LIVE}, {"content": HONEST_SECOND}),
                           max_rounds=1)
    assert trace["unbacked_claim"] and text == f"{LIVE.rstrip()}\n\n{UNBACKED_CLAIM_LINE}"
    text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": LIVE}, {"content": HONEST_SECOND}))
    assert text == HONEST_SECOND and UNBACKED_CLAIM_LINE not in text


@pytest.mark.parametrize("answer", [
    "Queued.", "Queued.\n\n", f"Queued.\n\n{UNBACKED_CLAIM_LINE}", f"Queued.\n\n{UNBACKED_CLAIM_LINE}  \n",
])
def test_the_marks_line_is_added_once(answer):
    shown = with_unbacked_claim_line(answer)
    assert shown.count(UNBACKED_CLAIM_LINE) == 1 and shown.rstrip().endswith(UNBACKED_CLAIM_LINE)


@pytest.mark.parametrize("answer", ["", "   \n"])
def test_an_empty_answer_gets_no_marks_line(answer):
    assert with_unbacked_claim_line(answer) == answer


@pytest.mark.parametrize("copied", [
    f"All clear.\n\n{UNBACKED_CLAIM_LINE}",
    f"{UNBACKED_CLAIM_LINE}\nAll clear.",
    f"All clear.\n  {UNBACKED_CLAIM_LINE}  ",
])
def test_an_unmarked_answer_that_copied_the_marks_line_is_shown_without_it(tmp_path, monkeypatch, copied):
    text, _, trace = _loop(tmp_path, monkeypatch, _Script({"content": copied}))
    assert "unbacked_claim" not in trace and UNBACKED_CLAIM_LINE not in text and "All clear." in text


def test_an_answer_that_only_names_the_mark_in_a_sentence_keeps_it():
    said = f"The panel line reads: {UNBACKED_CLAIM_LINE} That is all."
    assert without_unbacked_claim_line(said) == said
