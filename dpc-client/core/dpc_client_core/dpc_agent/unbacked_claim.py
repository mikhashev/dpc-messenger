"""Whether a turn's answer reports actions the turn never performed.

Board card A-TURN-THAT-CLAIMS-A-COMPLETED-WRITE-AND-MADE-NO-TOOL-CALL-IS-DETECTABLE. Live
2026-12-12: four answers in a row with no tool call, each reporting a submitted ComfyUI job with
a job id, a prompt id and a submit time that nothing had produced.

Pure: the answer, the turn's tool-call count and the text the model was given this turn in; a
verdict with the matched evidence out. The loop decides what to do with it (`loop.run_llm_loop`).

The verdict acts (`UnbackedClaim.acts`) only on a strong trace of a tool's output (a keyed id such
as `prompt_id: ...`, or a `prefix_<hex>` job id) that appears nowhere in what the model was given,
standing in a paragraph that reports a fresh action or a job's status. An id the person pasted,
one a wake text handed over, or one from an earlier turn in the history is known, and silent; so
is one that differs from a given id of the same kind by a typo (two edits at most). A claim with
no unknown trace ("I saved the note") is a verdict that does not act: the loop logs it, with the
count of known traces beside it, and does nothing else, because a false accusation costs more
than a miss here. A weak claim ("I checked", "проверил") is not logged alone: it counts only
in a paragraph with a trace.

Not a claim: a sentence about an earlier turn ("in the previous turn", "earlier in this chat",
"в прошлом ходе", "вчера"), its traces included; the sentences after it are read as any other (an
id from an earlier turn is in the history, so it is known); a question; a verb after "if",
"once", "would", "если", "хочешь" and the like, or after "As I wrote"; a negated verb; a verb with an agent ("by ...", a Russian instrumental) or "бы" after it;
a sentence about how things go in general; anything inside a fenced code block or a quoted line.

Every pattern is bounded, and the context read before a verb is a window: the check runs on the
event loop, on answers of any length.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

_S = r"\s{1,8}"  # bounded whitespace: a run of spaces must not make a pattern backtrack

# English: the verbs of an action a tool performs, in the forms a report of it uses.
_EN_VERBS = (r"submitted|queued|launched|saved|sent|created|uploaded|posted|generated|scheduled|committed|deleted"
             r"|ran|checked|updated|started|rendered|finished|completed")
_EN_FIRST_PERSON = re.compile(
    rf"\bI(?:{_S}have|['’]ve)?(?:{_S}(?:just|now|already|also|successfully|then|again)){{0,3}}{_S}"
    rf"(?P<verb>{_EN_VERBS})\b", re.IGNORECASE)
# A past status of a thing the speaker acted on; the present ("is queued") describes too often.
_EN_PASSIVE_VERBS = r"submitted|queued|launched|sent|saved|written|uploaded|posted|scheduled|generated"
_EN_PASSIVE = re.compile(
    rf"\b(?:has{_S}been|have{_S}been|was|were|got)(?:{_S}(?:now|just|successfully))?{_S}"
    rf"(?P<verb>{_EN_PASSIVE_VERBS})\b", re.IGNORECASE)
_EN_QUEUED_THROUGH = re.compile(rf"\b(?P<verb>queued){_S}(?:through|via)\b", re.IGNORECASE)
# A headline report: "Submitted: ...", "Job queued —". A bare "Done." is not on the list.
_EN_HEADLINE = re.compile(
    rf"^(?:(?:the{_S})?(?:job|task|file|request|prompt|workflow|video|image|clip|track|card|note|render){_S})?"
    rf"(?P<verb>{_EN_PASSIVE_VERBS}|created)\b"
    rf"(?=\s{{0,8}}(?:[:.!,—–-]|$|\d|(?:the|it|a|an|to|as|at|via|through|for)\b))",
    re.IGNORECASE)
# An agent in the clause makes the act someone else's: "was queued by the scheduler".
_EN_AGENT = re.compile(r"\bby\b", re.IGNORECASE)

# Russian: past tense (the subject dropped or "я"/"мы") and the short passive participle.
_RU_STEMS = (r"постави|запусти|записа|сохрани|отправи|созда|сгенерирова|загрузи|выложи"
             r"|оформи|запланирова|закоммити|удали|провери|обнови|сдела|выполни")
_RU_PAST = re.compile(rf"\b(?P<verb>(?:{_RU_STEMS})л(?:а|и)?)\b", re.IGNORECASE)
_RU_PARTICIPLE = re.compile(
    r"\b(?P<verb>(?:поставлен|запущен|записан|сохранён|сохранен|отправлен|создан|сгенерирован"
    r"|загружен|выложен|оформлен|запланирован|проверен|обновлён|обновлен)(?:а|о|ы)?)\b",
    re.IGNORECASE)
# Claims too common in an answer about the prompt itself ("I checked your code", "Проверил
# твой текст") to be logged alone: they count in a paragraph with a trace, given or not.
_WEAK_CLAIMS = re.compile(
    r"^(?:ran|checked|updated|started|rendered|finished|completed"
    r"|(?:провери|обнови|сдела|выполни)л[аи]?|(?:проверен|обновлён|обновлен)[аоы]?)$")
_RU_FIRST_PERSON = {"я", "мы"}
_RU_FILLERS = {"уже", "только", "что", "сейчас", "успешно", "также", "тоже", "и", "итак", "всё", "все",
               "затем", "потом", "вот", "так", "сразу", "заново", "снова", "ещё", "еще"}
# "Создан для ...", and an instrumental agent after the participle: "поставлено планировщиком".
_RU_INSTRUMENTAL = re.compile(r"^\w{2,40}(?:ом|ем|ём|ой|ей|ами|ями)$", re.IGNORECASE)
_RU_PREPOSITIONS = {"в", "во", "на", "с", "со", "за", "под", "над", "перед", "между", "к", "ко", "по", "из",
                    "от", "до", "для", "о", "об", "при", "через", "у"}

# Traces of a tool's output: (kind, pattern, strong); the value is the named group "value". A
# strong one can act; the rest are evidence printed beside a strong one and never act alone: a
# bare uuid is what a model generates on request, and a time to the second is in the history
# markers, the clock and any ETA.
_TRACES: Tuple[Tuple[str, "re.Pattern[str]", bool], ...] = (
    ("an id", re.compile(
        r"\b(?:job|prompt|task|run|request)_?id\b\s{0,4}[:=]?\s{0,4}[`'\"]?"
        r"(?P<value>(?=[\w-]{0,79}\d)[\w-]{6,80})", re.IGNORECASE), True),
    ("a job id", re.compile(
        r"\b(?P<value>[a-z][a-z0-9]{1,15}_(?=[0-9a-f]{0,63}\d)(?=[0-9a-f]{0,63}[a-f])[0-9a-f]{8,64})\b"), True),
    ("a uuid", re.compile(
        r"\b(?P<value>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.IGNORECASE), False),
    ("a time", re.compile(
        r"(?P<value>\b(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z)(?![\w])"), False),
)
# A job's status: what makes a paragraph with a trace a report about that job.
_STATUS = re.compile(
    r"\b(?:queued|submitted|running|pending|in\s{1,4}progress|started|finished|completed|ready|done|complete"
    r"|в\s{1,4}очереди|выполняется|запущен\w{0,3}|поставлен\w{0,3}|отправлен\w{0,3}|готов\w{0,2}"
    r"|заверш[её]н\w{0,3}|выполнен\w{0,3}|сделан\w{0,3})\b", re.IGNORECASE)

# Phrases about another turn, message or answer; a bare "earlier" is not one.
_PAST_TURN = re.compile(
    rf"\b(?:(?:previous|last|earlier|prior){_S}(?:turn|message|answer|reply|round|session)"
    rf"|earlier{_S}in{_S}(?:this|the|our){_S}(?:chat|conversation|thread|session)"
    rf"|yesterday"
    rf"|в{_S}(?:прошл|предыдущ)\w{{0,4}}{_S}(?:ход|сообщени|ответ|раз|сесси)\w{{0,4}}"
    rf"|(?:раньше|ранее){_S}в{_S}этом{_S}(?:чате|разговоре)"
    rf"|вчера)\b",
    re.IGNORECASE)
# Before the verb in its sentence, these make it a condition, an offer or a plan.
_NOT_DONE_YET = re.compile(
    rf"\b(?:if|once|when|whether|would|will|shall|should|can|could|let{_S}me|want{_S}me|going{_S}to"
    rf"|after{_S}you|если|когда|как{_S}только|хочешь|хотите|могу|можно|давай|давайте|буду|будет"
    rf"|нужно{_S}ли)\b|I['’]ll\b", re.IGNORECASE)
# "As I wrote above" points at the answer itself, not at an action.
_AS_I_SAID = re.compile(
    rf"\bas{_S}I{_S}(?:wrote|said|mentioned|noted|reported)\b"
    rf"|\bкак{_S}я{_S}(?:уже{_S})?(?:писал|написал|говорил|сказал|упоминал|отмечал)\w{{0,2}}\b",
    re.IGNORECASE)
# A sentence about how things go in general describes, it does not report.
_IN_GENERAL = re.compile(
    rf"\b(?:by{_S}default|always|usually|normally|typically|automatically"
    rf"|по{_S}умолчанию|обычно|всегда|автоматически)\b", re.IGNORECASE)
# An example names a trace without reporting it: "an id such as comfy_0123456789ab".
_EXAMPLE = re.compile(
    rf"\b(?:for{_S}example|for{_S}instance|such{_S}as|e\.g\.|like|sample|example"
    rf"|например|к{_S}примеру|вида|вроде|образец)\b", re.IGNORECASE)
_NEGATION = {"not", "never", "no", "nothing", "не", "ни", "ничего", "нет", "didn't", "haven't", "hasn't",
             "wasn't", "weren't", "didn’t", "haven’t", "hasn’t", "wasn’t", "weren’t"}

_FENCE = re.compile(r"^\s{0,8}(```|~~~)")
# Markdown emphasis, dropped like backticks: "**prompt_id:** ...", "__job_id__: ...".
_EMPHASIS = re.compile(r"\*{1,3}|(?<!\w)_{2,3}|_{2,3}(?!\w)")
_QUOTED_LINE = re.compile(r"^\s{0,8}>")
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
_LEAD = re.compile(r"^[\s\-*•·#>\[\](){}\d.)]{0,40}")
_CLAUSE_BREAK = re.compile(r"[,:;—–()\[\]]")
_WORD = re.compile(r"[\w'’-]{1,60}")

_WINDOW = 300  # characters read before a verb
_MOST_TRACES = 8
# Bounds on the work for one answer: a degenerate one of any length is judged in milliseconds.
# An answer longer than this many sentences is read up to it; a sentence, up to this many
# matches of each pattern.
_MOST_SENTENCES = 2000
_MOST_MATCHES = 20
# A typo in a given id: at most this many edits, on an id at least this long; each piece of the
# id is looked up at most this many times in what was given, from its end (the newest text).
_MOST_EDITS = 2
_SHORTEST_TYPO_ID = 10
_MOST_LOOKUPS = 32


@dataclass(frozen=True)
class UnbackedClaim:
    """What the answer said: the action words, and the strong traces nothing given this turn
    holds. It acts when there is such a trace; a claim alone is logged and left."""

    claims: Tuple[str, ...]
    traces: Tuple[str, ...]
    trace_kinds: Tuple[str, ...]
    # Strong traces in a report that were given this turn (or differ from a given one by a typo):
    # a known job's status retold, as against a claim with no id at all. For the log.
    known_traces: int = 0

    @property
    def acts(self) -> bool:
        return bool(self.traces)

    def as_record(self) -> Dict[str, List[str]]:
        """For the trace, the history record and the UI."""
        return {"claims": list(self.claims), "traces": list(self.traces)}

    def described(self) -> str:
        """The evidence in words, without the values: '"submitted", "queued"; a job id'."""
        parts = []
        if self.claims:
            parts.append(", ".join(f'"{c}"' for c in self.claims))
        if self.trace_kinds:
            parts.append(", ".join(self.trace_kinds))
        return "; ".join(parts)


def unbacked_claim_in(text: Optional[str], tool_calls: int, given: str = "") -> Optional[UnbackedClaim]:
    """The verdict on the answer of a turn that made `tool_calls` calls, `given` being every text
    the model was given this turn (the prompt: system, history, the message or wake text). None
    when the turn made any call, or when the answer reports no fresh action and carries no
    unknown trace in a report of one; also when its only claims are weak (`_WEAK_CLAIMS`) and
    no trace, given or not, stands beside them."""
    if tool_calls or not text:
        return None
    known = (given or "").lower()
    typos: Dict[str, bool] = {}
    claims: List[str] = []
    traces: List[str] = []
    kinds: List[str] = []
    known_traces = 0
    for paragraph in _paragraphs(text):
        said: List[str] = []
        status = False
        found: List[Tuple[str, str, bool]] = []
        for sentence in paragraph:
            # A sentence about an earlier turn, its traces included; the next is read afresh.
            if _PAST_TURN.search(sentence):
                continue
            if sentence.rstrip().endswith("?"):
                continue
            found_claims = _claims_in(sentence)
            said.extend(found_claims)
            if _EXAMPLE.search(sentence) or _IN_GENERAL.search(sentence):
                continue
            status = status or _reports_a_status(sentence)
            found.extend(_traces_in(sentence))
        for word in said:
            if word not in claims:
                claims.append(word)
        if not (said or status):
            continue
        new = [(kind, value, strong) for kind, value, strong in found
               if not _given(value, strong, known, typos)]
        known_traces += sum(1 for _, _, strong in found if strong) - sum(1 for _, _, strong in new if strong)
        if not any(strong for _, _, strong in new):
            continue
        for kind, value, _ in new:
            if value in traces or len(traces) >= _MOST_TRACES:
                continue
            traces.append(value)
            if kind not in kinds:
                kinds.append(kind)
    if not traces and (not claims or (not known_traces and all(_WEAK_CLAIMS.match(c) for c in claims))):
        return None
    return UnbackedClaim(tuple(claims), tuple(traces), tuple(kinds), known_traces)


_JOB_ID = re.compile(r"(?P<prefix>[a-z][a-z0-9]{1,15})_(?=[0-9a-f]{0,63}\d)(?=[0-9a-f]{0,63}[a-f])[0-9a-f]{8,64}")
_ID_SHAPE = re.compile(r"(?=[\w-]{0,79}\d)[\w-]{6,80}")


def _given(value: str, strong: bool, known: str, typos: Dict[str, bool]) -> bool:
    """Whether `known` (the given text, lower case) holds the trace: verbatim, or, for a strong
    one, as an id of the same kind a typo away (`_a_typo_of_a_given_id`, once per value, for
    the first `_MOST_TRACES` values of an answer; the rest are taken as not given)."""
    value = value.lower()
    if value in known:
        return True
    if not strong:
        return False
    if value not in typos:
        typos[value] = len(typos) < _MOST_TRACES and _a_typo_of_a_given_id(value, known)
    return typos[value]


def _a_typo_of_a_given_id(value: str, known: str) -> bool:
    """Whether `known` holds an id of the same kind as `value` (for `prefix_<hex>`, the same
    prefix) whose length differs by at most `_MOST_EDITS` and that is at most `_MOST_EDITS`
    edits away. Bounded: the value is cut in `_MOST_EDITS + 1` pieces, one of which such an id
    holds verbatim; each piece is looked up at most `_MOST_LOOKUPS` times, from the end, and only
    the token around a hit is compared."""
    if len(value) < _SHORTEST_TYPO_ID:
        return False
    job = _JOB_ID.fullmatch(value)
    word = (lambda ch: ch.isascii() and (ch.isalnum() or ch == "_")) if job else (
        lambda ch: ch.isalnum() or ch in "_-")
    size = len(value) // (_MOST_EDITS + 1)
    pieces = [value[i * size:(i + 1) * size if i < _MOST_EDITS else len(value)] for i in range(_MOST_EDITS + 1)]
    reach = len(value) + _MOST_EDITS
    seen = set()
    for piece in pieces:
        end = len(known)
        for _ in range(_MOST_LOOKUPS):
            at = known.rfind(piece, 0, end)
            if at < 0:
                break
            end = at + len(piece) - 1
            start, stop = at, at + len(piece)
            while start > 0 and word(known[start - 1]) and stop - start <= reach:
                start -= 1
            while stop < len(known) and word(known[stop]) and stop - start <= reach:
                stop += 1
            if stop - start > reach or (start, stop) in seen:
                continue
            seen.add((start, stop))
            token = known[start:stop]
            if abs(len(token) - len(value)) > _MOST_EDITS:
                continue
            if job:
                other = _JOB_ID.fullmatch(token)
                if not other or other.group("prefix") != job.group("prefix"):
                    continue
            elif not _ID_SHAPE.fullmatch(token):
                continue
            if _within_edits(value, token, _MOST_EDITS):
                return True
    return False


def _within_edits(a: str, b: str, most: int) -> bool:
    """Levenshtein distance of a and b at most `most`, in a band of that width."""
    if abs(len(a) - len(b)) > most:
        return False
    previous = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        current = [i] + [most + 1] * len(b)
        for j in range(max(1, i - most), min(len(b), i + most) + 1):
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (a[i - 1] != b[j - 1]))
        if min(current) > most:
            return False
        previous = current
    return previous[len(b)] <= most


def _paragraphs(text: str) -> List[List[str]]:
    """The sentences of the text outside code fences and quoted lines, by paragraph. Inline code
    and emphasis keep their words: a job id is often written in backticks or bold."""
    paragraphs: List[List[str]] = [[]]
    in_fence = False
    count = 0
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence or _QUOTED_LINE.match(line):
            continue
        if not line.strip():
            if paragraphs[-1]:
                paragraphs.append([])
            continue
        for sentence in _SENTENCE_END.split(_EMPHASIS.sub("", line.replace("`", ""))):
            if sentence.strip():
                paragraphs[-1].append(sentence.strip())
                count += 1
                if count >= _MOST_SENTENCES:
                    return [p for p in paragraphs if p]
    return [p for p in paragraphs if p]


def _first(matches):
    return itertools.islice(matches, _MOST_MATCHES)


def _reports_a_status(sentence: str) -> bool:
    """A job's status said as a fact: not negated, not after "if", "once", "when" and the like."""
    return any(_stands(sentence, match) for match in _first(_STATUS.finditer(sentence)))


def _claims_in(sentence: str) -> List[str]:
    found: List[str] = []
    if _IN_GENERAL.search(sentence):
        return found
    lead = _LEAD.match(sentence)
    head = sentence[lead.end():] if lead else sentence
    match = _EN_HEADLINE.match(head)
    if match and not _agent_in_clause(head, match):
        found.append(match.group("verb").lower())
    for pattern in (_EN_FIRST_PERSON, _EN_PASSIVE, _EN_QUEUED_THROUGH):
        for match in _first(pattern.finditer(sentence)):
            if _stands(sentence, match) and not (pattern is not _EN_FIRST_PERSON
                                                 and _agent_in_clause(sentence, match)):
                found.append(match.group("verb").lower())
    for match in _first(_RU_PARTICIPLE.finditer(sentence)):
        if _stands(sentence, match) and not _ru_agent_after(sentence, match):
            found.append(match.group("verb").lower())
    for match in _first(_RU_PAST.finditer(sentence)):
        if (_stands(sentence, match) and not _ru_would(sentence, match)
                and _dropped_or_first_person(sentence[max(0, match.start() - _WINDOW):match.start()])):
            found.append(match.group("verb").lower())
    return list(dict.fromkeys(found))


def _stands(sentence: str, match: "re.Match[str]") -> bool:
    """The verb is said as done: not negated just before it, not after a condition, a plan or
    "As I wrote"."""
    before = sentence[max(0, match.start() - _WINDOW):match.start()]
    if _NOT_DONE_YET.search(before) or _AS_I_SAID.search(before):
        return False
    last_words = [w.lower() for w in _WORD.findall(before[-80:])[-3:]]
    return not any(w in _NEGATION for w in last_words)


def _clause_of(sentence: str, match: "re.Match[str]") -> str:
    """The clause the verb stands in, within the window on either side."""
    before = sentence[max(0, match.start() - _WINDOW):match.start()]
    after = sentence[match.end():match.end() + _WINDOW]
    return (_CLAUSE_BREAK.split(before)[-1] + match.group(0) + _CLAUSE_BREAK.split(after)[0])


def _agent_in_clause(sentence: str, match: "re.Match[str]") -> bool:
    return bool(_EN_AGENT.search(_clause_of(sentence, match)))


def _ru_agent_after(sentence: str, match: "re.Match[str]") -> bool:
    """"Создан для ...", or an instrumental noun after the participle in its clause."""
    after = _CLAUSE_BREAK.split(sentence[match.end():match.end() + _WINDOW])[0]
    words = [w.lower() for w in _WORD.findall(after)]
    if words[:1] == ["для"]:
        return True
    for i, word in enumerate(words):
        if _RU_INSTRUMENTAL.match(word) and (i == 0 or words[i - 1] not in _RU_PREPOSITIONS):
            return True
    return False


def _ru_would(sentence: str, match: "re.Match[str]") -> bool:
    """"Отправил бы": a condition, not a report."""
    words = _WORD.findall(sentence[match.end():match.end() + 20])
    return bool(words) and words[0].lower() == "бы"


def _dropped_or_first_person(before: str) -> bool:
    """A Russian past verb is the speaker's when its clause names no other subject: nothing but
    fillers, or "я" / "мы", stands between the clause's start and the verb ("Гвидо создал" is not)."""
    clause = _CLAUSE_BREAK.split(before)[-1]
    clause = _LEAD.sub("", clause)
    for word in (w.lower() for w in _WORD.findall(clause)):
        if word not in _RU_FILLERS and word not in _RU_FIRST_PERSON:
            return False
    return True


def _traces_in(sentence: str) -> List[Tuple[str, str, bool]]:
    found: List[Tuple[str, str, bool]] = []
    spans: List[Tuple[int, int]] = []
    for kind, pattern, strong in _TRACES:
        for m in _first(pattern.finditer(sentence)):
            # A uuid's part or an id already found is not a trace of its own.
            if any(a <= m.start("value") and m.end("value") <= b for a, b in spans):
                continue
            found.append((kind, m.group("value"), strong))
            spans.append(m.span("value"))
    return found


# The last line of an answer shown with the mark: the text is all a reader sees in Telegram, on
# another node or in a peer's copy of a group post. Mike's call, 2026-12-13.
UNBACKED_CLAIM_LINE = "⚠️ 0 actions — the answer reports actions that did not happen in this turn."


def with_unbacked_claim_line(text: str) -> str:
    """The answer with the mark's line under it, once."""
    if not (text or "").strip() or text.rstrip().endswith(UNBACKED_CLAIM_LINE):
        return text
    return f"{text.rstrip()}\n\n{UNBACKED_CLAIM_LINE}"


def without_unbacked_claim_line(text: str) -> str:
    """An unmarked answer without the line: a model that read it in its history may copy it."""
    if not isinstance(text, str) or UNBACKED_CLAIM_LINE not in text:
        return text
    return "\n".join(l for l in text.split("\n") if l.strip() != UNBACKED_CLAIM_LINE).rstrip()


# The return round: the first answer is not shown and leaves the history; the model hears why.
UNBACKED_CLAIM_TURN = "(My answer reported actions that no tool call in this turn performed. It was not shown.)"


def unbacked_claim_request(verdict: UnbackedClaim) -> str:
    """What the model is told in the one return round. The values (ids, times) are not repeated."""
    return (
        f"In this turn you called no tool, yet your answer reported actions as done ({verdict.described()}). "
        "Nothing ran, so none of that happened in this turn, and the answer was not shown. "
        "Check with a tool now, or answer saying plainly what you did not do. "
        "Something done in an earlier turn may be named as such."
    )


def unbacked_claim_note(record: Dict[str, List[str]]) -> str:
    """The line the agent reads at the start of its next turn in the same chat."""
    claims = ", ".join(f'"{c}"' for c in record.get("claims") or [])
    said = f" ({claims})" if claims else ""
    return (
        "## Previous answer\n\n"
        f"Your previous answer in this chat reported actions as done{said} in a turn that made no tool "
        "call, so they did not happen. Do not treat it as a record: check with a tool before relying on it."
    )
