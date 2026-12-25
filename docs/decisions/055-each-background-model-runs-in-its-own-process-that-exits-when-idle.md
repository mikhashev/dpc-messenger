---
adr: 055
title: "Run each background model in its own process that exits when idle"
status: accepted
date: 2026-12-03
axis: honesty
deciders: [Mike]
consulted: [Anti]
informed: []
depends_on: [ADR-046, ADR-052]
related: [ADR-018, ADR-021, ADR-040, ADR-044, ADR-053, ADR-054]
supersedes: []
session: "DPC Project group chat, 2026-12-03"
---

# ADR-055: Each background model runs in its own process

> **Accepted by the owner, 2026-12-03. Drafted by CC, reviewed by Anti.** Paths are under
> `dpc-client/core/dpc_client_core/` unless they start with `docs/`, read at `bc2ed884` or
> later on `dev`. "Assumption" marks what nobody has read or measured. Numbers marked "Anti"
> were not repeated by CC.

## Context and Problem Statement

The backend loads three models inside its own process: Whisper (speech to text), bge-m3
(text to vectors) and GLiNER (names in a text). On Windows the backend grew from 3.7 GB to
14 GB of commit in six hours. Commit is the memory Windows has promised to programs; when it
runs out, programs fail. Free commit on that machine fell to about 6 GB of 137.

The backend log (`[RESOURCE]` lines, 2026-12-02) shows where it went:

| Time | Event | Backend commit, MB |
|---|---|---|
| 13:56 | after start | 3736 |
| 14:21 | before / after the first GLiNER pass | 4804 / 6877 |
| 17:07 | bge-m3 loaded, other work in between | 10474 |
| 19:40 | bge-m3 unloaded | 10628 |
| 19:41 | one dictation by Whisper on the card | 14022 |
| 19:41 | Whisper unloaded | 13821 |

**Unloading a model does not give the memory back.** Anti measured this in fresh processes on
the CPU (not repeated by CC). After unloading no tensor was left, yet these amounts stayed
committed above the import: bge-m3 1709 MB, GLiNER 472 MB, Whisper 3755 MB (fp32). On the
card (fp16) one process peaked at 8065 MB and kept 5196 MB after unloading. Asking Windows to shrink the heaps changed nothing. Loading
bge-m3 three times did not grow further, so the memory is reused and not leaked without end.

GLiNER has no idle unload at all.

A process that exits gives everything back. That is the idea of this ADR.

## Decision

**Whisper, bge-m3 and GLiNER each run in a child process of the backend. The child starts on
the first call that really needs the model and exits after a time without calls. The card
lease, permissions, settings, caches and downloads' consent stay in the backend.**

### D1. What is a child

- One child per loaded model object: bge-m3, GLiNER, each Whisper alias. The Whisper CPU twin
  is a child of its own, because today it is a separate provider with its own weights
  (`providers/whisper_provider.py:1146`).
- A child holds one model and nothing else: no settings file, no group data, no network duty.
- Its code lives in a new package that imports neither `providers` nor `dpc_agent`. Importing
  those loads the AI SDKs: 1.4 s and about 2040 modules (measured once by the research agent).
- The child inherits the environment, so thread limits, `HF_HUB_OFFLINE` and `DPC_HOME` hold.

### D2. When it starts and when it exits

- It starts on the first call that needs the model, never earlier.
- **A cheap call must not start it.** Today `embed` loads bge-m3 before it looks in the disk
  cache (`dpc_agent/memory.py:1074`), and opening a retrieval store without a known vector size
  loads it too (`dpc_agent/retrieval/factory.py:132`). Both are fixed first: the known size answers.
- **It exits after 30 s without calls** (owner). The pause lets calls in a row, such as two
  dictated phrases, share one start. The time is a setting per model; the old 300 s no longer
  applies.
- An idle child does not wait out the pause when the card is asked for: it exits at once. It
  also exits on a settings change that replaces it, and at shutdown.
- **A cancelled transcription kills its child.** Today the work goes on in a thread after the
  cancel. This is the first real cancel.

### D3. How the two talk

- A private pair of pipes. **Libraries print to stdout and would break replies.** So the first
  thing the child does, before any import, is to copy its stdin and stdout to private
  descriptors and point descriptors 1 and 2 at its log file. This works the same on all three
  systems; `pass_fds` does not exist on Windows. The process registry watches the log.
- Each message: a short length header with an upper limit, JSON, then optional raw bytes. Vectors travel as raw
  float32 (4 KiB each), not as text. Whisper gets a file path and returns text and times.
- Every request has an id and a time limit. One reader thread in the backend hands replies to
  the callers, because callers are asyncio code and plain threads at once (Active Recall, the
  index writer, the memory tool, the music tools).
- A query goes ahead of the next bulk batch. A bulk pass asks batch by batch, so a chat turn
  does not wait for a whole index.
- When the pipe closes, every waiting caller is told at once.
- No port, no token, no HTTP.

### D4. Errors keep their meaning

Callers tell errors apart today, so the child names them in a closed list and the backend
raises the same classes as now: model not cached (opens the download consent), out of memory
(halves a batch, or the user message), did not load, missing extra, cancelled. "The child
died" is new; it is logged at WARNING with the last lines of its log. GLiNER's callers hide
errors at DEBUG today; a dead child must not be hidden.

A child that dies is started again on the next call. After three deaths within ten minutes it
is not started for ten minutes, and the owner sees a notice.

### D5. The card

- The lease stays in the backend and keeps its names (`whisper:<alias>`; the stints of
  `managers/background_model_lease.py`). Other clients see no change.
- **Whisper on the card:** the backend takes the lease, then starts the child. To let go, it
  stops the child and waits for its exit. Exit is the proof the card is free.
- **A child that has touched the card exits when it leaves the card.** Measured by Anti: after
  the model is unloaded, the process still holds about 1.4 GB of video memory until it exits.
  So moving a model back to the CPU inside one child is not enough.
- **bge-m3 and GLiNER** keep both ways they work today. Small work runs in a CPU child that
  never sees the card. A large pass (a stint) starts a card child, which exits when the stint
  ends or the card is asked for. The rule "a stint is worth it above 10 s of CPU work" must
  count the start of the card child.
- Whisper is not moved to the CPU before its child exits. That move cost a peak of 1765 MB of
  commit and gave nothing (per Anti).
- A child that dies on the card releases the lease (ADR-052 L8), as engines do in
  `music/engine_base.py`.
- A child that must stay on the CPU starts with the card hidden (`CUDA_VISIBLE_DEVICES=-1`).
- Choosing the route, the RAM check, peer rules and the 120 s peer limit stay in the backend.

### D6. Owning the process (ADR-046)

- Registered as `launcher_kind="subsystem"` with one launcher word for all three,
  `model_child`. The entry names the model.
- **Windows:** the backend's job object kills it if the backend dies. No console window.
- **Linux and macOS:** the child exits when its pipe from the backend closes. The sweep at the
  next start is the second guard. `PR_SET_PDEATHSIG` is **not** used: ADR-046 rejected it,
  because it fires when the thread that started the child ends.
- Stop: ask to exit, wait 5 s, then kill the whole tree. On Windows the venv's `python.exe`
  may be a shim with the real Python as its child, so the pid alone is not enough.
- The registry samples video memory only for `ENGINES`, so `model_child` is added to that sampling
  (it is not an engine). `STOP_VALUES` gains one word for a cancelled call; a settings change uses
  `swap`.
- A packaged build starts the same binary with a switch that is read before any import.
- Memory is sampled by the registry, so the Agent Map and the `[RESOURCE]` lines show each
  model with its true size. A model is listed once.

### D7. What the backend must stop importing

The gain is smaller if the backend still loads torch (about 1.6 GB, per Anti). Four places
import it today and must change in this order:

1. Counting tokens imports `transformers`, which loads torch
   (`managers/token_count_manager.py:249, 301, 348`). Use the `tokenizers` package instead.
2. Finding the device (`providers/whisper_provider.py:721`, `dpc_agent/memory.py:703, 766`,
   `dpc_agent/knowledge_graph.py:186`). Ask a short-lived probe child once and keep the answer.
3. Downloads load the whole model in the backend (`providers/whisper_provider.py:1906`,
   `managers/model_download_service.py:652`). Download files only.
4. Librosa decoding for Whisper moves into the child.

A test then checks that a running backend has not imported torch.

## Order of work

Each step ships alone, is measured, and can be switched off.

| Step | What | Passes when |
|---|---|---|
| S0 | Fixes that need no child: cheap calls (D2), GLiNER idle unload, downloads without loading | a cached query and a forget load nothing |
| S1 | The child base, pipes and registry, with a fake model | kill, hang, noise on stdout, full log, closed pipe on three systems |
| S2 | Whisper | commit after a dictation and idle exit is within 300 MB of before it |
| S3 | GLiNER | same, after a sleep run |
| S4 | bge-m3 | same; Active Recall still answers within its 10 s |
| S5 | No torch in the backend (D7) | backend at rest below 2.5 GB of commit |

A new setting, name open (`[background_models] separate_process` is a proposal), keeps the old
way for one release; it is on by default after S4. The numbers 300 MB and 2.5 GB are proposals, not measurements.

## Consequences

**Better:** memory really returns. A crash in a model no longer takes every agent with it. A
transcription can be cancelled. Each model's memory is visible on its own.

**Worse:**

- **A cold start is slower**, on every first call after an idle exit. Whisper on the card takes 8.8
  to 9.3 s from process start to the first text (Anti, two runs, turbo fp16, 2 s of sound). All
  figures below are Anti's, two fresh processes each, files already on disk, Windows:

  | Model | Start to first answer | Next answer | Peak commit |
  |---|---|---|---|
  | Whisper, card | 8.8-9.3 s | 0.15 s | 8.1 GB when unloaded the old way |
  | bge-m3, CPU | 5.3-5.6 s | 0.04 s | 6.0 GB |
  | bge-m3, card | 5.9-6.0 s | 0.03 s | 6.3 GB |
  | GLiNER, CPU | 7.9-8.1 s | 0.08 s | 6.1 GB |
  | GLiNER, card | 8.4-9.5 s | 0.15-0.31 s | 6.4 GB |

  About 4 s of each start is importing torch and transformers. bge-m3 on the card was measured
  in fp16; the code uses bf16 or fp32.
  Whisper's wait estimate assumes imports are already paid (`load_first_s` 12.8, `imported`
  2.2, `reload` 0.8); after this only the first figure is true.
- **Active Recall waits at most 10 s** (`dpc_agent/context.py:50`). bge-m3 fits at 5.3 to 5.6 s,
  but the first turn after a pause waits that long. A busy machine or cold disk was not measured.
- **Several live children cost more at that moment** than one process: each pays its own
  import of 1.6 to 2.5 GB (per Anti). Until S5 the backend pays it too. The promise is about
  rest, not about the peak.
- More code: pipes, time limits, restarts. About 45 test files pin the old way; a stable
  proxy in `tests/_whisper_lease_helpers.py` saves most of Whisper's.

## Considered Options

- **A. One child per model (chosen by the owner).** Memory returns as soon as that model is
  idle. Cost: each child imports torch.
- **B. One child for all models.** One import. Memory returns only when all three are idle,
  and a Whisper crash takes the search model with it.
- **C. Unload harder in the same process.** Measured: garbage collection and heap compaction
  return nothing.
- **D. Restart the backend once a day.** Free today, and what the owner does until S2. It
  breaks running turns and hides the fault.
- **E. Engines without torch** (whisper.cpp, ONNX). May be better later and would fit behind
  the same proxy. It changes results and needs its own decision (ADR-021 made PyTorch the one
  framework).

## Decisions this amends

- **ADR-052**, Rationale: the in-process lease was chosen partly because these models "have no
  child process to supervise". That reason ends. The lease itself stays where it is, and
  option (a) of ADR-052 (a worker that owns the card) is still not taken.
- **ADR-046**, points 3 and 5: one more subsystem word and one more entry in the list of
  allowed spawns.

## Decided by the owner, 2026-12-03

1. **The name** is **model child**; the launcher word is `model_child`.
2. **GLiNER asks before it downloads**, with the same consent as Whisper and bge-m3, in S0.
3. **The same design on Windows, Linux and macOS.** The gain outside Windows is measured when a
   node is free.
4. **A model child exits after 30 s without calls**, at once if the card is asked for.
5. **The switch** is `[background_models] model_child = true` (Mike's call, 2026-12-05).

## Not verified

Starts on a busy machine or with a cold disk, anything on Linux or macOS, the packaged
build's `sys.executable`, and whether the agent tool runs its transcription on a loop of its
own. Anti's measurements were not repeated by CC.

## Amendment 1, 2026-12-10: a turn waits up to 120 s for Active Recall

Observed live on 2026-12-10: a cold bge-m3 child on the CPU answered Active Recall in 9.5 to
9.8 s, not the 5.3 to 5.6 s above, and one of two turns lost its hints at the 10 s bound. The
bound (`_RECALL_WAIT_SEC` in `dpc_agent/context.py`) is now 120 s, the child's own query limit:
waiting a minute or more for vector results beats going without them, and the child still
exits 30 s after it answers (Mike's call, 2026-12-10). The S4 criterion reads "within its
bound".

## Amendment 2, 2026-12-24: Whisper has no model child any more

S2 is removed with the transformers Whisper (ADR-058, the retirement amendment). Local Whisper runs in an
`audiocpp_server` process of its own whatever `[background_models] model_child` says, and that process is stopped when
idle, so D1's purpose holds for it without a child. `[background_models] whisper_idle_s` is gone. The switch, the
supervisor and the worker stay for GLiNER (S3) and bge-m3 (S4).
