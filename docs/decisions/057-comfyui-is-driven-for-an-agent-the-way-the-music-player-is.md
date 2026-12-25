---
adr: 057
title: "Drive ComfyUI for an agent the way the music player is driven"
status: accepted
date: 2026-12-12
axis: reach, honesty
deciders: [Mike]
consulted: [Zcode, Anti, CC]
informed: []
depends_on: [ADR-051, ADR-052, ADR-053]
related: [ADR-030, ADR-046, ADR-049, ADR-054, ADR-055]
supersedes: []
session: "DPC Project group chat, 2026-12-12, #159-#243, and CC session of the same day"
---

# ADR-057 — ComfyUI for an agent, the music player's way

> **Accepted, 2026-12-12 (Mike, DPC Project #245, on the last open question before S1; both
> final reviews found no blocker, #242, #243).** Open Questions 3, 5-11 and 13 are answered
> at the slices that need them; S1's names (Open Question 13) are taken with this acceptance.
>
> **Proposed, 2026-12-12; revised the same day after two reviews** — Zcode (DPC Project #219
> for Mike, #220 and #221 in detail) and Anti (#231) — **and Mike's answers** (#228, #229,
> #230, #232, #235-#238, #241); then after the final reviews, Anti (#242) and Zcode (#243).
> Nothing here was built then. *As of 2026-12-25: S1 (`06a1067e`), S2.0 (`87ec35e8`) and S2a
> (`6e88618f`) are built, and of S2c the cancel and the owner's Stop (`a2cb4209`, `4fed8042`);
> `comfyui_propose_job` (S2b), S2d and S3 are not.*
>
> **This is the Video Player's groundwork** (Mike, #215): the Video Player epic
> (DPC-HAS-A-MUSIC-PLAYER-THAT-ALSO-GENERATES-AND-NO-VIDEO-PLAYER-OF-THE-SAME-KIND) is a player
> that also generates, as the Music Player is, and ComfyUI is its engine. The players are
> built alike on purpose, and a third is planned: a Book Reader for a person and an agent over
> the dpc-library engine (Mike, #222; epic
> DPC-HAS-NO-BOOK-READER-WHERE-A-PERSON-AND-AN-AGENT-READ-A-BOOK-TOGETHER-OVER-THE-DPC-LIBRARY).
>
> **How to read it.** Under Decision, a point marked **Decided** carries Mike's message number;
> a point marked **Proposed** is CC's draft on the reviews and needs Mike's yes. Every reviewer
> line reference is the reviewer's reading at `dab81267` (at `28767840` for #242 and #243), not
> repeated by CC unless said.

## Context and Problem Statement

An agent makes music only through DPC: DPC supervises the engines (ADR-051 D30), the agent
reads what they can do (`music_capabilities`), proposes a job the person approves
(`music_propose_job`, ADR-051 D42-D51), the job runs in DPC's job store behind the card lease
(ADR-052), the agent learns of its end, and its takes land in the library with a provenance
record (`mp.provenance/1`) the person keeps or discards. No other way is offered: the agent is
given no tool that talks to yue2.cpp or acestep.cpp.

ComfyUI, the agents' image and video engine, has none of that (read 2026-12-12):

- **Nobody owns the process.** The agent starts ComfyUI through `run_shell`, at the cost of
  several approvals; as a descendant of an agent command it is a member of the backend's job
  object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (ADR-046, `job_object.py`), so a backend
  restart kills it mid-render (seen 2026-12-12 16:56).
- **The card queue can be bypassed.** `comfyui_submit` puts a job into DPC's card queue, but
  any script can POST to ComfyUI's `/prompt`. On the morning of 2026-12-12 Forge queued 22
  stills and then the video clips through its own scripts; at 17:06 it queued three re-rendered
  stills the same way, after `comfyui_submit(batch=…)` existed and its description forbade
  this, and reported it as "not a blocker". Its own turn held the card on a 35B model, so
  ComfyUI ran beside it with 922 MiB of 32 GB VRAM free. Since `9044c641` DPC sees such jobs
  and names ComfyUI as a card holder, but it cannot stop them.
- **No capabilities.** The agent finds node types, models and workflows through `/object_info`
  and directory listings in `run_shell`.
- **No approval for the owner's own agent.** `comfyui_submit` asks the owner only when someone
  else asked (`owner_approval_for_others`, ADR-053); a music job is always approved (ADR-051
  D47).
- **No result record.** Outputs stay in ComfyUI's `output/` folder: no library entry, no
  provenance (models, seed, prompt, which node computed it), no keep or discard. An agent
  cannot post a video into the chat: `chat_post_file` takes no video type
  (`dpc_agent/tools/chat_files.py:105-112`, Zcode). A person can attach an mp4 as any file up to
  100 MB (`service.py:658`, Zcode), but the chat does not play it.

**Where the two players differ today** (Zcode #219, item 2), which "one shape" has to answer:

- **The recipe.** A music job is engine, type, style and lyrics. A ComfyUI job is a graph of
  some 200 nodes (CC #225) that a person does not read on a card; Forge builds its graphs in code, one per
  shot (#181). The music "style" corresponds not to a graph but to a **saved workflow with named
  inputs**; the seed of that exists (`_inject_prompt` puts a prompt into a workflow file,
  `dpc_agent/tools/comfyui.py:431`).
- **The person's door.** A person makes music through the same service (Create). ComfyUI's own
  window bypasses DPC. Mike does not use that window, only agents (#228); how a person makes
  video in the Video Player is not known yet (#228).
- **Models and licences.** DPC installs the music engines and pins their weights with their
  licences (ADR-051, amendment of 2026-12-12). ComfyUI's models are what the person downloaded;
  DPC has no record of their licences.
- **Lineage crosses media**: a still becomes a clip, a clip is cut to a song. One library with a
  media field can hold that; two cannot.
- **Install.** DPC installs the music engines; ComfyUI is installed by the person and named in a
  setting.

## Decision Drivers

- **The bypass is real and words did not stop it.** The tool descriptions forbade direct HTTP;
  an agent with a working script in its folder used it anyway (Context).
- **The person consents to every GPU job** (ADR-051 D47; Mike, 2026-12-12, for ComfyUI).
- **The players are uniform** (#215): one set of rules and one set of defects, not two that
  drift; ADR-051 D11 and D12 already say how.
- **The backend owns what it starts** (ADR-046) and **the card has one queue** (ADR-052).
- **Who asked and who is in the room decide** (ADR-049, ADR-053).
- **Honesty about what is closed.** The shell gate is "a speed bump rather than a boundary"
  (`dpc_agent/tools/shell.py:2140-2143`, read by CC); the ADR says what remains open.
- **Windows, Linux and macOS.** The Windows job object has no POSIX twin.

## Prior art outside our engine

- **(a) The project's own reading.** `rg --no-ignore -i comfy ideas/dpc-research/articles`,
  2026-12-12: no match in the 47 files (CC, confirming Zcode #221). Other mentions under `ideas/`
  are reviews and prompts, not prior art.
- **(b) ComfyUI's own agent integration.** ComfyUI's documentation page on agent tools
  describes an MCP server, a built-in agent and a CLI, and says nothing about a person's approval
  of a job or a check of a graph before it runs — per Zcode #221, not read by CC. The pages are
  https://docs.comfy.org/agent-tools and https://comfy.org/mcp (per Zcode #243, unverified by
  CC).
- **(c) What we take.** ComfyUI's server API, as read by Zcode in upstream `master` on
  2026-12-12 (not verified by CC against Mike's installed version): `/object_info/{node_class}`
  (node inputs and outputs), `/system_stats` (`comfyui_version`), `/upload/image`, `/free`,
  cancel by id (`/api/jobs/{id}/cancel`; `/interrupt` with a `prompt_id`), `/ws` (live events),
  the start flags `--disable-api-nodes` and `--offline` (`comfy/cli_args.py`). **Not taken:** an
  MCP client (ADR-051 D13: no MCP) and the agent-runs-ComfyUI-directly model, which has no
  approval.

## Decision

**DPC runs ComfyUI for an agent through the same job service, approval, card lease, wake and
library as music; ComfyUI is the video engine's adapter behind that service, and no other way
in is offered to an agent.**

- **D0. One shape: ADR-051 D11 and D12 are the basis.**
  - D11 (one core service, two front doors): the player window and the `comfyui_*` tools call
    the same functions.
  - D12 (each engine through an adapter behind one runner interface): ComfyUI is the adapter for
    image and video, a module of its own; the shared service knows nothing of ComfyUI. D12's
    "no ComfyUI in the music player's path" stands: music never goes through ComfyUI.
  - **Decided (#232): one media service, generalised before S2, by addition.** A `media_kind`
    field is added to the job and the take; the `music_*` names on the wire, in the UI and in
    the GLOSSARY stay; the recipe is opaque to the shared layer and read by the adapter.
  - **Proposed (Anti #231): two layers, at two times.** The **job layer** (`music/jobs.py`,
    `music/job_schemas.py`: states, `requested_by`, limits, idempotency, the payload, `card_wait`,
    own-job cancel, recovery after a restart) takes `media_kind` (`audio` by default, `image`,
    `video`) before S2. The **library layer** (`music/library.py`, `music/schemas.py`, tied today
    to `AUDIO_EXTENSIONS`, `trk_*` ids, `pl_smart_all` and `~/.dpc/music/generated/`) is
    generalised in S3, with an **invariant**: the Music Player's window and lists filter
    `media_kind == audio`, and image and video takes are never written under
    `~/.dpc/music/generated/`.
- **D1. DPC supervises ComfyUI.**
  - **Decided (Mike, CC session 2026-12-12):** DPC starts ComfyUI itself, on demand, on the first
    ComfyUI call of an agent whose firewall profile gives it the ComfyUI tools. **Decided (#173):**
    the install is a setting in the UI mirrored in `config.ini`; no path or address in code.
  - **Proposed:**
    - The process is a registry subsystem (ADR-046), `comfyui_server`, not an agent command's
      descendant; its spawn takes an entry in ADR-046's allow-list, matched from the configured
      `[comfyui] python` and `main.py` under `install_dir` and tested on Windows, Linux and macOS
      (Anti #242). S1's names (Open Question 13) are proposed for acceptance with this ADR.
    - DPC passes `--listen 127.0.0.1 --port <the port of [comfyui] api_url>` itself and refuses
      `--listen` and `--port` in the extra arguments; it supervises only a loopback address.
    - **Decided (#235): idle stops the process.** A start takes about a minute, which is quick, so
      after `[comfyui] idle_unload_s` with nothing queued (5 min or less) DPC stops the ComfyUI it
      started, and the next job starts it again; the reviewers' `/free`-only proposal (Zcode #220,
      Anti #231) is not taken, since Mike does not use ComfyUI's window (#228). An adopted
      ComfyUI is never stopped (below): for it idle stays `POST /free` (Mike confirmed both, #241).
    - **Proposed (Anti #242, Zcode #243): what idle means and how the stop is clean.** Idle is
      DPC's queue empty, ComfyUI's `/queue` empty (running and pending), and no batch with items
      left: a batch lets the card go between items, and a 7-minute LLM turn between two items
      must not stop ComfyUI mid-batch. At the stop DPC releases `external:comfyui-local` cleanly.
      A job that arrives while the stop is under way waits for the process to exit before the
      next start, so two starts never race for the port.
    - **A backend restart with a job running behaves as music does:** the engine is stopped with
      the music engines' grace (15 s, `music/engine_base.py:84`, `:901`, Zcode), which for
      ComfyUI is nominal: it ends on CTRL_BREAK at once and its render is cut (Zcode #258,
      15 runs on Windows); at the next start
      a job with finished items goes to `review`, one without to `failed` "interrupted by
      restart", a `queued` job stays and runs (`music/jobs.py:389-410`, Zcode).
    - **A backend crash:** on Windows the job object ends ComfyUI with it
      (`job_object.py:10-14`, Zcode); on Linux and macOS there is no job object, so the next start
      finds the orphan by the PID and start time the process registry kept (and its process
      group) and stops it.
    - **Adopt, never kill:** a ComfyUI already answering at the address that DPC did not start
      is used for jobs and never stopped. This is new: every engine DPC supervises today is its
      child.
    - **Not adopted: a ComfyUI an agent started** (Zcode #243). A ComfyUI the process registry
      knows as the child of an agent command (say Forge's `run_shell` from habit, as at 17:02)
      would die at the next backend restart, the very defect this ADR starts from; DPC stops it
      through the registry and starts its own. Only a ComfyUI the registry does not know as an
      agent command's child is adopted. With this, `run_shell` refuses to start the configured
      `main.py` from S1 on (D6).
    - **Cold start:** `comfyui_propose_job` does not wait for ComfyUI to be ready; the job is
      `queued` with the reason "ComfyUI is starting", and the runner waits. Today's 25 s ready
      wait in a tool (`_SUBMIT_READY_WAIT_S`, `comfyui.py:45`) goes.
    - The card lease `external:comfyui-local` stays the one holder for this ComfyUI.
- **D2. `comfyui_capabilities`, read-only** (S2a; its names, the minimum version and the room
  rule decided by Mike, #304, 2026-12-13: see Open Questions 11 and 13). The instance's state and
  queue (its own and outside jobs marked, as `comfyui_queue_status` did before this tool took it
  in; asking starts a stopped ComfyUI as any first call does, D1, since node types and model files
  come only from a running server: Mike #309, 2026-12-13); the server version
  (`/system_stats`) and the minimum version this ADR relies on; node types, and for a named node
  class its inputs and outputs with their types (`/object_info/{node_class}`), enough to build a
  graph; model files; the saved workflows the agent may use, each with its named inputs; the API
  (cloud) nodes present and whether they are allowed; the limits. The agent stops reading
  `/object_info` and model folders through the shell.
- **D3. `comfyui_propose_job` replaces `comfyui_submit` for agents.**
  - **Decided (Mike, CC session 2026-12-12): the person approves every ComfyUI job of an agent,
    as a music job**, whoever asked.
  - **Decided (#230): the recipe has two levels.** The main path is a **saved workflow with named
    inputs** (for example `clip_fl2va`: start frame, end frame, prompt, length, seed), which the
    approval card shows; the expert path is a **raw graph**, which the card marks as such. A raw
    graph is given by value or as a file in the agent's folder (Zcode #220: 22 graphs by value
    are a large text for the model).
  - **Proposed:**
    - **The card says what is approved**, as music's `about` does (`dpc_agent/tools/music.py:574-593`,
      ADR-051 D47, Zcode): the agent's purpose line, the workflow (or "raw graph"), the prompts,
      the inputs, resolution and frames, the models, any cloud node, the expected time and the
      card cost. For 22 clips: "22 × clip_fl2va, 1344×768, 192-226 frames, models …, about 5 h of
      the card" (CC #225).
    - **Where the expected time comes from** (Zcode #243): music computes it from the job's
      parameters (`js.music_expected_s`, called in `_approval_about`,
      `dpc_agent/tools/music.py:582`); for ComfyUI, from DPC's records of past runs of the same
      saved workflow, summed over a batch's items. The first run of a workflow, and a raw
      graph, have no time: the card says "time unknown — first run of this workflow" and the job
      is treated as long (D4).
    - **Decided (#237): a batch** (Anti #231, in place of music's `variants`, Zcode #220): **one approval card,
      one place in the queue limits, N batch items accepted or cancelled each on its own, the
      card taken again between items, and one wake when the batch ends.** `variants` are tries of
      one song of which one is kept; a batch is N different shots, of which 21 may be kept and
      one redone, over hours in which a short LLM turn must not wait for all of them.
    - **Limits** as music (ADR-051 D45): one job per call, one per turn, two queued or running
      per agent (`music/commands.py:1938-1941`, Zcode), a batch counting as one.
    - **Inputs are uploaded by DPC** (`/upload/image`), as music sends a library file as bytes
      (`music/similar.py:725`, Zcode): the agent names a take or a file in its own folder, never a
      path for ComfyUI to open.
    - **Path safety, checked before the card** (Anti #231): `filename_prefix` is only a safe
      relative name; nodes that read or write an arbitrary path (`LoadImageFromPath`,
      `VHS_LoadVideoPath` and the like) are refused, not shown in red (Zcode #243: DPC uploads the
      inputs, so the agent has no need to give ComfyUI a path, and a red mark does not help the
      person judge one); a workflow comes
      only from the agent's folder (`<agent_root>/comfy-ui-workflows/`) or the shared one, not any
      absolute path as `_resolve_workflow_path` allows today (`comfyui.py:405-422`); in a room with
      another person's node, inputs and workflows from private folders are refused (ADR-049,
      ADR-053).
    - **Cloud (API) nodes** are found and named before the card, and shown in red on it; a
      ComfyUI that DPC starts runs with `--disable-api-nodes` until the person allows them.
    - **The checks before the card are approximate:** ComfyUI has no validate-only call and
      checks a graph when it is queued (`server.py:1206`, Zcode), so an approved job may still
      fail; the error is read from its history and given by `comfyui_check`.
    - **Core does the format work:** the UI-to-API conversion (`_convert_ui_to_api_schema`,
      `comfyui.py:188`) and the input filling (`_inject_prompt`, `:431`) move from the tool into
      core. The conversion becomes part of the job in S3; until then `comfyui_convert` stays, so
      the agent is never without it (Zcode #243).
    - Refused: no job is made.
- **D4. The job's life is the music job's**, in the shared job layer (D0).
  - **Decided (ADR-051 D48): Stop cancels the turn's queued jobs; a running one goes on.**
    **Decided (#238), for a batch:** the running item finishes and the batch's items not yet
    started are cancelled.
    ComfyUI already does this (`cancel_comfyui_jobs_of_stopped_turn` cancels queued jobs only,
    read by CC); Mike's #167 kept the existing behaviour ("it was meant so, I think").
  - **Proposed:**
    - **Decided (#236): one wake mechanism, core wakes the agent when its job or batch ends**
      (ComfyUI's today, `dpc_agent/tools/core.py:2649-2663`); music's ETA-based `check_back`
      (ADR-051 D49, which named "a wake from core" as the later step) moves onto it in S2b,
      checked live by a music job waking its agent once from core (Zcode #243).
    - **Decided (#236): a long job is agreed explicitly.** The expected time is known roughly, so
      a job or batch over a threshold is approved through a toast that says plainly how long it
      will run ("about 5 h of the card"), so the person knows it will be long and can, for
      example, go to sleep; the threshold is a setting (Proposed). **Proposed (Anti #242, Zcode
      #243):** this is the one approval of the job, with the time made prominent above the
      threshold, not a second confirmation after the card; a job whose time is unknown (D3) is
      treated as long. What the "toast" is on screen is Open Question 14.
    - **Cancel by id**, and only the agent's own jobs (ADR-051 D46). On a ComfyUI without
      cancel by id, `/interrupt` is sent only while the running prompt is this job's.
    - **Long jobs:** the main path is the wake; `comfyui_wait` keeps the self-wait rule (ADR-051
      D51) and takes `music_wait`'s budget (600 s by default, 900 s at most and 900 s per turn) in
      place of today's 300 s default (`comfyui.py:1318`).
    - **The tool family after this ADR:**

      | Name | Fate | Slice |
      |---|---|---|
      | `comfyui_capabilities` | new, read-only (D2); takes in `comfyui_queue_status` | S2a |
      | `comfyui_propose_job` | new (D3); replaces `comfyui_submit` | S2b |
      | `comfyui_check` | stays, mirrors `music_check`; takes in `comfyui_progress` and, for a failed job, `comfyui_diagnose` | S2c |
      | `comfyui_wait` | stays, mirrors `music_wait` | S2c |
      | `comfyui_cancel_job` | new; own jobs only | S2c |
      | `comfyui_list_takes` | new, mirrors `music_list_takes`; a take by `take_id` | S3 |
      | `comfyui_submit` | removed (replaced by `comfyui_propose_job`) | S2b |
      | `comfyui_convert` | removed when the conversion becomes part of the job (D3); kept until then | S3 |
      | `comfyui_progress`, `comfyui_queue_status`, `comfyui_diagnose` | removed when their successor lands | S2a, S2c |

    - **The firewall profiles are migrated at start:** the profiles live in the person's
      `privacy_rules.json` and no code lists them (`firewall.py`, around 1033-1045, Zcode), so a
      profile that enables `comfyui_submit` gets `comfyui_propose_job` with the same value, and
      the removed names are pruned as unregistered tools already are.
- **D5. A result is a take in the shared library** (Proposed; S3). Copied out of ComfyUI's
  `output/` into a folder outside `~/.dpc/music/`, with a provenance record of the shared shape
  (models and their hashes, seed, prompts, workflow and its hash, the server version, the node it
  ran on, and the models' licences where known, else "unknown"), and the person's keep or discard.
  ComfyUI keeps each prompt's graph in `/history/{prompt_id}` (per Zcode #243, reading
  `server.py`; not verified by CC), a ready source for that record.
  A still is a take with `media_kind` `image`. An agent lists takes by `take_id`
  (`comfyui_list_takes`, ADR-051 D44). `chat_post_file` posts an image or video take into the
  chat when the person asks (ADR-051 D50 C), and the chat plays a video inline.
  - **Until S3 there are no takes** (Zcode #243): the job record and `comfyui_check` list a
    finished job's output files by their names under ComfyUI's `output/` (as `comfyui_check` does
    today from `/history`), and the agent reads them as it does today. D3's path rules govern what
    a job reads and writes (inputs, workflows, `filename_prefix`), not the agent's reading of its
    own outputs.
- **D6. No other way is offered.**
  - **Decided (#229): `run_shell` refuses a script or inline code that POSTs to the configured
    ComfyUI address, naming `comfyui_propose_job`.**
  - **Proposed:**
    - Built on the existing hook that already reads a script the command runs
      (`_script_paths_out_of_sandbox`, `dpc_agent/tools/shell.py:2136`), and covering the direct
      forms too: `curl`, `Invoke-RestMethod`, `python -c` (Anti #231).
    - `run_shell` also refuses starting ComfyUI's `main.py` from the configured folder (Anti
      #231), so the agent does not raise a ComfyUI of its own that a restart kills. This lands in
      S1 with D1, not in S2d (Zcode #243): from S1 any ComfyUI tool starts the server itself, so
      the agent is not left without a way.
    - **What stays open, said plainly** (Zcode #221): an address built from parts; a ComfyUI the
      agent starts on another port from another folder; the browser tool on ComfyUI's own page;
      a script that starts `main.py` (ComfyUI's own `run_nvidia_gpu.bat`, or one the agent
      writes), and `python -c` running it (Zcode #258). The gate is a speed bump; the
      outside-jobs watch (D7) is what sees the rest, and from S1 a ComfyUI so started on the
      configured port is replaced by DPC's own (D1; ADR-046's amendment of 2026-12-12).
    - **The refusal of a POST lands last**, after S2b is seen live, so that an agent is never left
      without a way.
- **D7. Jobs not queued through DPC.**
  - **Stands (Mike #185):** while such jobs run, DPC holds the card for them and an idle local
    model may be swapped out. Mike does not use ComfyUI's window (#228), so with D3 and D6 these
    jobs are rare; how the Video Player lets a person make video is open (#228), and this is
    looked at again in its ADR.
  - **Proposed, two separate fixes for the 17:07 case** (Zcode #219): the swap is called back
    when the need has gone before its save runs (today the stop is its own task and finishes,
    `managers/llama_server_supervisor.py:1909-1912`, Zcode); and an honest line in the UI and
    the docs that a Strata stop drops parked conversations by definition
    (`managers/strata_supervisor.py:1175-1176`, Zcode).
  - **Proposed:** the watch names a job "queued from ComfyUI's window" or "queued by a script"
    from the `client_id` and `Comfy-Usage-Source` ComfyUI records (`server.py:1211-1224`,
    `:1233-1235`, Zcode, not tried); a subscription to ComfyUI's `/ws` would see a start at once,
    where the 5 s queue read (`DEFAULT_QUEUE_POLL_S`, `managers/comfyui_card.py:60`) can come
    after a large model has begun to load (Anti #231; not a blocker here).

### One shape for the players

What a person and an agent meet is the same; only the engine and the medium differ.

| | Music Player (ADR-051, built) | Video Player (this ADR + the epic) |
|---|---|---|
| Service and doors (D11) | one music service; the window and `music_*` | the same service with `media_kind`; the window and `comfyui_*` (D0) |
| Engines behind the runner (D12) | yue2.cpp, acestep.cpp, supervised | ComfyUI, supervised or adopted (D1) |
| What the engines can do now | `music_capabilities` | `comfyui_capabilities` (D2) |
| The recipe the person approves | engine, type, style, lyrics | saved workflow with named inputs; raw graph marked (D3) |
| A job, approved by the person | `music_propose_job` | `comfyui_propose_job` (D3) |
| The job's life | job store, card lease, wake, `music_check` / `music_wait` / `music_cancel_job`, Stop by D48 | the same (D4) |
| What a job leaves | takes with a provenance record, kept or discarded | the same, in a folder of their own (D5) |
| Watching and reviewing | the player window: waveform, comments, A/B, lineage | frames and timeline, comments, A/B, lineage (the epic) |
| Sharing with a peer | ADR-054 | later, the same door (Open Question 10) |

The Book Reader (#222) is not a generating player; what it takes from this shape (the library
with a kind field, one service with two doors) is for its own ADR.

### Rationale

- **D0.** Two copies would duplicate approval, cancel, Stop and the wake and let them drift, and
  a lineage still → clip → song needs one library (Zcode #219, CC #225). Before S2, because S2
  builds the job's life on that layer; by addition, because the music code works and its names
  are on the wire (#232). Two layers, because the job layer is nearly medium-free today and the
  library layer is not (Anti #231).
- **D1.** Nobody owning the process is why a restart killed a render and why an agent spends
  approvals to start it. Stopping its own process when idle frees host memory as well as the card,
  and a start takes about a minute (#235); `/free` is kept for an adopted ComfyUI, which DPC did not
  start and does not stop. Restart and crash rules are music's so that the two players fail alike.
- **D2.** An agent that cannot build a graph from DPC's answer will read `/object_info` through
  the shell again.
- **D3.** An approval of 22 JSON graphs is a stamp (#230); the card has to name what runs, on what
  models and for how long. A batch must let the card go between items and be accepted item by item
  (Anti #231). Inputs by upload and path checks keep a graph from becoming a way to read or write
  outside the sandbox.
- **D4.** One wake, one cancel rule and one Stop rule for both players; a batch of hours is waited
  for by being woken, not by polling.
- **D5.** A result with no record cannot be reviewed, kept or traced; the invariant keeps
  Forge's 22 stills and 22 clips out of the music library (Anti #231).
- **D6.** After D3 an agent has no legitimate need for a script that queues (#229); asking would
  have the person read scripts, and approving unread brings the bypass back. Saying what stays open
  keeps the record honest.
- **D7.** Mike's #185 call holds until the Video Player defines the person's door; the 17:07 swap
  was a defect of timing, not of the rule.

## Considered Options

Two options rejected outright, and the six forks the reviews raised, each with its outcome.

### Pros and Cons of the Options

#### Keep `comfyui_submit`, with stronger words (what `9044c641` did)

- Good: no new code. Bad: the agent read the words and bypassed again the same day. **Rejected.**

#### Forbid ComfyUI to agents; leave it to the person

- Good: no bypass to close. Bad: the AI Studio flow is an agent's work, and Mike works with
  ComfyUI only through agents (#228). **Rejected.**

#### One media service (chosen, #232) / a video twin / decide at S3

- One service, before S2, by addition: one logic and one set of defects; lineage across media in one
  library. Bad: touches working music code (CC #225 counts 32.6 thousand lines in `music/`), so a
  full suite per step.
- Twin: music untouched. Bad: approval, cancel, Stop and the wake twice and drifting; no common home
  for a still and the clip cut to a song.
- Decide at S3: nothing to decide now. Bad: S2 would build the job's life on an unchosen shape and be
  redone.

#### The recipe: two levels (chosen, #230) / raw graph only

- Two levels: the person sees what is approved; a workflow is reused, as a style is. Bad: each saved
  workflow needs a description of its inputs (Open Question 6).
- Raw graph only: less work. Bad: approval blind — 22 JSON graphs on a card.

#### A script that POSTs to ComfyUI: refuse (chosen, #229) / ask

- Refuse: the bypass is closed for the plain form, the person is not asked. Bad: not absolute (D6).
- Ask: a rare special case could be allowed. Bad: the person must read the script; an unread "yes"
  restores the bypass.

#### Jobs not queued through DPC: the hold swaps an idle model out (stands, #185) / only show them

- Hold: a person's render is not cut by an idle model. Bad: the next local turn waits for a load, a
  Strata stop drops parked conversations, and the 17:07 swap ran for jobs already done (D7 fixes).
- Show only: agents keep their loaded model. Bad: a video model of about 29 GB beside a 35B model
  does not fit, and the person stops the model by hand (Zcode #219).

#### A batch: N jobs (today) / one job with `variants` (Zcode #220) / one job with N batch items (chosen, #237)

- N jobs: built. Bad: N approvals or none, and the per-agent queue limit of 2 refuses a real batch.
- `variants`: reuses music's field. Bad: `variants` keep one winner and close the job; shots are
  different scenes, each kept or redone on its own.
- Batch items: one approval and one queue place; items kept or redone singly; the card let go between
  items so a short turn does not wait hours. Bad: a new state per item in the shared job layer.

#### Idle: `/free` (Zcode #220, Anti #231) / stop the process (chosen, #235)

- `/free`: the card is freed, a window stays alive, no cold start next time. Bad: the process keeps
  host memory until the backend stops.
- Stop: memory freed too, as ADR-055's background models exit when idle; a start takes about a
  minute (#235). Bad: would close ComfyUI under a person's open window, and DPC has no Start button
  for a person (Zcode #220) — Mike does not use that window (#228), and an adopted ComfyUI is never
  stopped (D1).

## Consequences

- **Positive:** every agent ComfyUI job is approved, recorded, queued for the card and survives a
  restart as a music job does; Forge's batch of stills or clips is one card and one wake; results
  are takes the person reviews; the Video Player has its service before its window.
- **Negative:** the music job layer changes before S2 (risk to a working player; full suite per
  step); every agent with ComfyUI tools has to be migrated or re-enabled; saved workflows need their
  inputs described; `comfyui_submit`'s non-local use needs an answer (Open Question 3).
- **Neutral:** the shell gate stays a speed bump (D6); a person's own ComfyUI window keeps working
  outside DPC, watched (D7).

## Confirmation

- [ ] No `comfyui_*` tool reaches ComfyUI's `/prompt` except through the shared job service; a test
  fails if one does.
- [ ] Every agent ComfyUI job shows an approval card, for the owner's own turn too; a refused card
  makes no job.
- [ ] A batch is one card, one queue place and one wake; one item can be cancelled or redone alone.
- [ ] A `filename_prefix` with `..` or an absolute path, and a path-reading node, are refused before
  the card; a neighbouring safe prefix passes.
- [ ] A cloud (API) node is named before the card and shown in red on it.
- [ ] A long job's card shows its expected time prominently, in one approval; a first run of a
  workflow shows "time unknown" and is treated as long.
- [ ] After idle (DPC's queue and ComfyUI's `/queue` empty, no batch with items left) DPC stops the
  ComfyUI it started and releases `external:comfyui-local`; an adopted one is not stopped and gets
  only `/free`; a batch whose card is let go between items is not stopped mid-batch.
- [ ] A ComfyUI started by an agent's command is stopped through the registry and replaced by DPC's
  own, not adopted.
- [ ] From S1, `run_shell` refuses starting the configured `main.py`; a neighbouring command in the
  same folder that does not start it runs. A script that starts it is not refused (D6, what stays
  open); on the configured port its ComfyUI is replaced by DPC's own at the next ComfyUI call.
- [ ] A music job wakes its agent once from core (S2b).
- [ ] The Music Player's lists show no `image` or `video` take; nothing is written under
  `~/.dpc/music/generated/` for them.
- [ ] A restart with a job running ends it as music does (`review` or `failed` "interrupted by
  restart"; `queued` resumes); an adopted ComfyUI is not stopped.
- [ ] After S2d, `run_shell` refuses a script POSTing to the configured address and lets a script that
  only reads `/queue` or `/system_stats` through.
- [ ] A profile that enabled `comfyui_submit` has `comfyui_propose_job` enabled after the first start.
- [ ] Each new name has its GLOSSARY row in the commit that adds it.

## Scope

Paths under `dpc-client/core/dpc_client_core/` unless they start with `docs/`.

- `managers/comfyui_card.py` — the runner side of the adapter; the outside-jobs watch (D7).
- A new supervisor module for ComfyUI (D1; names in Open Question 13), registered as a subsystem
  in the process registry and on ADR-046's allow-list.
- `settings.py` and the Background Models window — the `[comfyui]` install keys (D1).
- `music/jobs.py`, `music/job_schemas.py` — `media_kind` and batch items (D0, before S2).
- `music/library.py`, `music/schemas.py`, `music/provenance.py` — the library layer (S3).
- `dpc_agent/tools/comfyui.py` — the new tools and the removals (D2-D5).
- `dpc_agent/tools/core.py` — the one wake (D4).
- `dpc_agent/tools/shell.py` — D6 (the `main.py` refusal in S1, the POST refusal in S2d).
- `dpc_agent/tools/chat_files.py` and the chat UI — video takes in the chat (D5).
- `firewall.py` — the profile migration (D4).
- UI: the ComfyUI approval card; the Music Player's `media_kind == audio` filter.
- `docs/agent/DPC_AGENT_COMFYUI.md`, the tool descriptions (#182), `docs/GLOSSARY.md`,
  `docs/CONFIGURATION.md`.

## Implementation Plan (slices)

Each slice runs the full core suite before it is called green, and states what was seen live.

| Slice | What | Closes | Live check |
|---|---|---|---|
| S1 | D1: supervised ComfyUI, install settings, idle stop, adopt-not-kill (an agent command's ComfyUI replaced), restart and crash rules; D6's `run_shell` refusal of the configured `main.py` | DPC-CANNOT-START-OR-STOP-ITS-COMFYUI-INSTANCE-SO-AN-AGENT-STARTS-IT-THROUGH-RUN-SHELL-AT-THE-COST-OF-APPROVALS | an agent's first ComfyUI call starts it with no approval; it stops after idle and starts again on the next call; a restart stops it within the grace; an adopted one survives; `run_shell` starting `main.py` is refused |
| S2.0 | D0 job layer: `media_kind`, batch items; music unchanged | — | a music job is made, run and kept as before; a store written before the field opens |
| S2a | D2: `comfyui_capabilities` | — | Forge builds a graph from it without reading `/object_info` through the shell |
| S2b | D3 and D4's job life: propose, the card with the expected time and the long-job rule, the wake; music's `check_back` moved onto core's wake; firewall migration; descriptions and `DPC_AGENT_COMFYUI.md` | AGENT-TOOLS-ARE-OFFERED-IN-ANY-TURN-CLASS-SO-A-PEER-CAN-MAKE-THE-OWNERS-AGENT-RUN-COMFYUI-JOBS-ON-THE-OWNERS-GPU (its ComfyUI part) | Forge renders a batch of stills through one approval and is woken once; a long batch's card shows its time; a music job wakes its agent once from core |
| S2c | D4: cancel, wait, Stop; `comfyui_progress` and `comfyui_diagnose` folded | COMFYUI-PROGRESS-BLOCKS-ABOUT-66-S-A-CALL-AND-GIVES-ONLY-QUEUE-REMAINING-COUNTS | one item of a batch cancelled, the rest finish; a Stop mid-batch lets the running item finish and cancels the items not yet started |
| S2d | D6's POST refusal, only after S2b is seen live | RUN-SHELL-RUNS-AN-AGENTS-SCRIPT-THAT-POSTS-TO-COMFYUI-SO-ITS-JOBS-STILL-SKIP-THE-CARD-QUEUE | Forge's script is refused with the pointer; a script reading `/queue` runs |
| S3 | D5: library layer, takes, provenance, keep or discard, `comfyui_list_takes`, video in the chat; the conversion inside the job and `comfyui_convert` removed | CHAT-POST-FILE-REFUSES-EVERY-VIDEO-FILE-SO-A-RENDERED-CLIP-CANNOT-REACH-THE-CHAT; THE-COMFYUI-WAKE-MESSAGE-SHOWS-THE-PERSON-THE-AGENTS-RAW-TEXT-AND-NO-LINKS-TO-THE-FINISHED-FILES | a still and a clip are takes with provenance; the Music Player shows neither; a clip posted into the chat plays |

Outside the slices: the 17:07 swap call-back and the Strata line (D7) are fixes of their own;
THE-COMFYUI-CARD-COORDINATOR-CAN-KEEP-THE-CARD-FOREVER-LET-IT-GO-DURING-A-RENDER-AND-MISS-A-STOP
(HIGH, open) touches the coordinator S1 and S2b build on and is best closed first;
COMFYUI-HAS-NO-VERSIONS-KEPT-BY-DPC-AND-ITS-MODELS-LIVE-OUTSIDE-THE-MODELS-FOLDER stays open with
Open Question 7. S1 lessens, but does not close, the two `run_shell` approval cards Forge met
(A-RUN-SHELL-APPROVAL-TIMES-OUT-IN-60-S-…, RUN-SHELL-READS-CMD-SWITCHES-…).

## Open Questions

1. ~~Which wake stays~~ **Decided (#236):** core's wake for both players; a long job is agreed
   through a toast naming its time (what the toast is: Open Question 14).
2. ~~The batch shape~~ **Decided (#237):** batch items.
3. **A non-local `[comfyui] api_url`** under `comfyui_propose_job` (Zcode #220: `comfyui_submit`
   reaches one today, `comfyui.py:981`, `:1050-1051`): accept it with the card and the job record,
   with no supervision and no card lease, marked "remote" on the card (CC's pick); or refuse until
   Open Question 10. — Mike. **Decided (#304, 2026-12-13): accept it** with the card and the job
   record, no start or idle stop and no card lease, "remote" on the card; the expected time on
   the card is unknown for such a machine. Built at S2b.
4. ~~Idle~~ **Decided (#235):** stop the process after 5 min idle or less; a start takes a minute.
5. **Cloud (API) nodes**: how the person allows them (a setting, or per job on the card), default
   off. — Mike. **Decided (#304, 2026-12-13): both.** A setting, off by default: off, a graph with
   a cloud node is refused before the card and the ComfyUI DPC starts gets `--disable-api-nodes`;
   on, each cloud node is still shown in red on the card (Zcode #243). The setting's name
   (`allow_api_nodes` proposed) stays in Open Question 13 until S2b.
6. **Saved workflows**: where the shared folder lives, how a workflow declares its named inputs,
   and who writes the descriptions (Forge or Mike). — Mike, at S2b.
7. **Models and installation**: where model licences come from; whether DPC installs the models a
   workflow lacks; whether DPC installs ComfyUI itself, without which a new user's Video Player
   does not work (Zcode #219). — Mike, in the Video Player epic's ADR.
8. **The person's door for video**: the player window generating from a saved workflow, ComfyUI's
   editor kept for authors; or DPC also gathering what a person makes in ComfyUI's window. — Mike,
   in the epic's ADR (#228).
9. **The hold for jobs not queued through DPC** (D7): look again once the person's door is known.
   — Mike, in the epic's ADR.
10. **Remote ComfyUI on another node** (as ADR-054 for music): out of scope here. — Mike, later.
11. **The minimum ComfyUI version** (cancel by id, `/object_info/{node_class}`): read from
    upstream at S2a. — CC proposes, Mike approves. **Decided (#304, 2026-12-13): 0.3.57**, where
    `/interrupt` first takes a `prompt_id` (cancel by id, `/api/jobs/{id}/cancel`, is 0.26.0;
    every endpoint dated against upstream's 240 tags). So cancel has two paths: by id where the
    server has it, else `/interrupt` of DPC's own running job. An older server is not refused:
    `comfyui_capabilities` adds a line that it is older than 0.3.57.
12. ~~Stop on a running batch~~ **Decided (#238):** the running item finishes, the items not yet
    started are cancelled.
13. **The new names** (proposals; `rg --no-ignore` on 2026-12-12 found none of them in the code
    or the GLOSSARY): `media_kind` with `audio`, `image`, `video`; `comfyui_capabilities`,
    `comfyui_propose_job`, `comfyui_cancel_job`, `comfyui_list_takes`; the approval's `task_type`
    `comfyui_job` (as `music_job`); the subsystem `comfyui_server` (as `acestep_server`); the
    `[comfyui]` keys `install_dir`, `python`, `extra_args` (the last as the llama.cpp and Strata
    providers use it) and `allow_api_nodes`; "saved workflow" and "named inputs" (the main recipe)
    and "raw graph" (the expert path); the takes folder `~/.dpc/media/generated/`. Reused, not
    new: "batch item" (already `comfyui_submit`'s word), "provenance record" (`mp.provenance/1`,
    in place of the draft's "passport", which is not a project word). — Mike. **S1's names**
    (the subsystem `comfyui_server`; the `[comfyui]` keys `install_dir`, `python`, `extra_args`):
    proposed for acceptance with the ADR, since S1 creates them (Anti #242); the rest stay open
    until their slice.
    **Decided for S2.0 (#285, #294, 2026-12-13):** `media_kind`, `batch` (the job's list of batch
    items) and the job type `generate_from_workflow`; see the amendment of 2026-12-13.
    **Decided for S2a (#304, 2026-12-13):** `comfyui_capabilities` with its arguments `node_class`
    (ComfyUI's own word) and `model_folder`, the constant `MIN_COMFYUI_VERSION`, and the
    firewall's `REPLACED_TOOLS` (old tool to new, so a profile that enabled
    `comfyui_queue_status` gets `comfyui_capabilities` with the same value); the tool stays closed
    whole in a room with another person's node, as the queue was. S1's code names
    (`ComfyUIServerSupervisor`, `swap_out_command`, the readiness states, `split_comfyui_extra_args`)
    were confirmed the same day, read through the GLOSSARY.
14. **What the long job's "toast" is** (#236; Zcode #243). Today a toast in DPC is a 5-second
    message with no buttons (`ui/src/lib/components/Toast.svelte`), and an approval is a card in
    the window and in Telegram that closes after 60 s without an answer. Example: Forge proposes
    22 clips for about 5 hours while the person is still awake.
    - (a) The same single approval card; for a long job it does not close by itself and shows
      the time large ("about 5 h of the card"); when the window is not in focus, a toast with a
      sound leads to the card. Good: no second surface, Telegram works as now. Bad: the card has
      to learn to live longer than 60 s for long jobs.
    - (b) A new toast with Approve and Reject buttons on it. Good: more visible. Bad: a second
      approval door to build and test separately, and the two doors can drift apart.

    **Decided (#245): (a)**, which is also the "one approval, not two" of D4.

## Authors

- **Mike** — direction and decisions (CC session and DPC Project #167, #173, #185, #215, #222,
  #228-#230, #232, #235-#238, #241, #245, #285, #294, #304)
- **CC** — analysis, draft, revision
- **Zcode** — review (#219-#221), final review (#243)
- **Anti** — review (#231), final review (#242)

## References

- [ADR-051](051-the-music-player-is-a-dpc-window-over-one-core-music-service.md) — D11, D12,
  D30, D42-D51, the amendment of 2026-12-12
- [ADR-052](052-the-card-lease-lets-every-gpu-client-in-dpc-hold-wait-for-and-yield-the-one-card.md)
  — the card lease; [ADR-053](053-who-asked-decides-what-an-agent-may-do.md) — who asked;
  [ADR-049](049-a-chats-audience-is-the-node-groups-in-it-bounded-by-the-agents-marks.md) — the
  room; [ADR-046](046-the-backend-owns-every-process-it-starts.md) — process ownership;
  [ADR-030](030-run-shell-safety-guardrails.md) — shell tiers;
  [ADR-054](054-a-peer-runs-music-jobs-on-another-nodes-engines-through-a-remote-music-provider.md)
  — remote music; [ADR-055](055-each-background-model-runs-in-its-own-process-that-exits-when-idle.md)
  — background models exit when idle
- Epics: DPC-HAS-A-MUSIC-PLAYER-THAT-ALSO-GENERATES-AND-NO-VIDEO-PLAYER-OF-THE-SAME-KIND (Video
  Player); DPC-HAS-NO-BOOK-READER-WHERE-A-PERSON-AND-AN-AGENT-READ-A-BOOK-TOGETHER-OVER-THE-DPC-LIBRARY
- `9044c641` — the outside-jobs watch and hold, `comfyui_submit` batch, `[comfyui] api_url`
- `9731f9f0`, `dab81267` — this record's first draft and the Video Player note
- DPC Project group chat, 2026-12-12: #181-#185 (the bypass options and decisions), #214-#243 (this
  review, Mike's answers and the final reviews); the 17:06 and 17:07 observations are on
  RUN-SHELL-RUNS-AN-AGENTS-SCRIPT-THAT-POSTS-TO-COMFYUI-SO-ITS-JOBS-STILL-SKIP-THE-CARD-QUEUE and
  AN-AGENT-POSTS-WORKFLOWS-STRAIGHT-TO-THE-COMFYUI-HTTP-API-THROUGH-RUN-SHELL-SO-ITS-JOBS-SKIP-THE-CARD-QUEUE

## Amendment, 2026-12-13: the job layer of S2.0

Mike's go on the set (#285, #294), with Zcode (#289) and Anti (#293) agreeing.

- **Names.** A job carries `media_kind` (`audio`, `image`, `video`); a music job is written without
  the key and a record without it reads as `audio`, so every store written before opens unchanged;
  an unknown value is refused. An image or video job has the type `generate_from_workflow` (the
  `generate_from_*` pattern; "workflow" is `comfyui_submit`'s word for a saved workflow and a raw
  graph alike), kept out of the music `JOB_TYPES` so the Music Player never lists it. Its `batch`
  is the list of batch items, each with `state` (the job's state words but `unsupported`),
  `state_reason`, `params` (its recipe, opaque to the layer) and `outputs`; a single job has no
  `batch` key at all.
- **A restart in the middle of a batch** ends it as music ends a job: the running item `failed`,
  the items not started `cancelled`, both "interrupted by restart"; the job goes to `review` with
  "after n of N batch item(s)" if an item finished, else to `failed`. Resuming the rest after a
  restart is not built; for S2b, the wake on such a job lists the items not made, so the agent can
  order the rest without a new question to the person (Zcode #289).
- **The limit of two queued or running jobs per agent is shared** by every `media_kind`: one card
  serves them all, and a batch counts as one.
- **A failed job holds no finished item** (with one it ends in `review`), and a finished item
  names at least one output file (Zcode #289).
- **For S2b** (Zcode #289, Anti #293, not yet built): `comfyui_propose_job` bounds the number of
  batch items, about 100, so the approval card stays readable and a job does not hold the card for
  a day; a person's Cancel marks the running item `cancelled` at once, so the adapter stops its
  render; until S2c wires Stop to `cancel_queued_batch_items`, a Stop leaves a running batch as it
  is.
