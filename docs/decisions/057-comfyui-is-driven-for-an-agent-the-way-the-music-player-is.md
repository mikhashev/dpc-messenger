---
adr: 057
title: "Drive ComfyUI for an agent the way the music player is driven"
status: proposed
date: 2026-12-12
axis: reach, honesty
deciders: [Mike]
consulted: [Zcode, CC]
informed: []
depends_on: [ADR-051, ADR-052, ADR-053]
related: [ADR-046, ADR-054]
supersedes: []
session: "DPC Project group chat, 2026-12-12, #159-#185 and CC session of the same day"
---

# ADR-057 — ComfyUI for an agent, the music player's way

> **Proposed, 2026-12-12, for review (Zcode).** Mike's direction (CC session, 2026-12-12):
> the flow and the tools for ComfyUI are the music player's, by the same logic; DPC starts
> ComfyUI itself, on demand, for an agent the firewall allows; the person approves every
> ComfyUI job of an agent, as a music job. Nothing here is built.
>
> **This is the Video Player's groundwork** (Mike, DPC Project #215): the Video Player epic
> (DPC-HAS-A-MUSIC-PLAYER-THAT-ALSO-GENERATES-AND-NO-VIDEO-PLAYER-OF-THE-SAME-KIND) is a player
> that also generates, as the Music Player is, and ComfyUI is its engine. The two players are
> built alike on purpose: one set of words and one flow, two kinds of media (see "One shape
> for both players" below).

## Context and Problem Statement

An agent makes music only through DPC: DPC supervises the engines (ADR-051 D30), the agent
reads what it can do (`music_capabilities`), proposes a job the person approves
(`music_propose_job`, ADR-051 D42-D51), the job runs in DPC's job store behind the card
lease (ADR-052), wakes the agent once, and its take lands in the library with a passport the
person reviews. There is no other way in: the agent never talks to yue2.cpp or acestep.cpp.

ComfyUI, the agents' image and video engine, has none of that (read 2026-12-12):

- **Nobody owns the process.** The agent starts ComfyUI through `run_shell`, at the cost of
  several approvals; as a descendant of an agent command it is a member of the backend's job
  object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (ADR-046, `job_object.py`), so a backend
  restart kills it mid-render (seen 2026-12-12 16:56).
- **The card queue can be bypassed.** `comfyui_submit` puts a job into DPC's card queue, but
  any script can POST to ComfyUI's `/prompt`. Forge did so for 22 video clips and again for 3
  stills on 2026-12-12, reporting it as "not a blocker"; with its own turn holding the card on
  a 35B model, ComfyUI ran beside it with 922 MiB of 32 GB VRAM free. Since 9044c641 DPC sees
  such jobs and names ComfyUI as a card holder, but it cannot stop them.
- **No capabilities.** The agent finds node types, models and workflows through `/object_info`
  and directory listings in `run_shell`.
- **No approval for the owner's own agent.** `comfyui_submit` asks the owner only when someone
  else asked (`owner_approval_for_others`, ADR-053); a music job is always approved.
- **No result record.** Outputs stay in ComfyUI's `output/` folder: no library entry, no
  passport (model, seed, prompt, which node computed it), no keep or discard, and a video
  cannot be posted into the chat at all.

## Decision

- **D1. DPC supervises ComfyUI**, as it supervises Strata and the music engines. The install
  (the Python and `main.py` folder, extra arguments) is a setting in the UI mirrored in
  `config.ini`, no path in code (Mike, #173); the port is the one in `[comfyui] api_url`.
  DPC starts it on demand, on the first ComfyUI call of an agent whose firewall profile gives
  it the ComfyUI tools, stops it after `[comfyui] idle_unload_s` with nothing queued, and
  stops it cleanly at a backend restart (it is a registry subsystem, not an agent command's
  descendant). A ComfyUI already answering at the address that DPC did not start is adopted
  for jobs and never killed. The card lease `external:comfyui-local` stays the one holder.
- **D2. `comfyui_capabilities`**, read-only: the supervised instance's state, the node types
  and model files it has, the workflows the agent may use (its own folder and the shared
  ones), limits. The agent stops reading `/object_info` and model folders through the shell.
- **D3. `comfyui_propose_job` replaces `comfyui_submit` for agents.** One call carries one
  graph or a batch (by value or by workflow file, each with its save prefix); core checks
  every graph before the card (node types present, model files present, input files inside
  the allowed folders, the output prefix), and **the person approves the job or the batch,
  always, as a music job** (Mike, 2026-12-12): one approval card per batch naming each graph.
  Refused: no job is made.
- **D4. The job's life is the music job's.** A persisted job record (queued, running, review,
  failed, cancelled) behind the card lease; one wake for a batch (`check_back`); the self-wait
  rule of `music_wait` for `comfyui_wait`; `comfyui_cancel_job` cancels only the agent's own
  jobs; the turn's Stop cancels its queued jobs (kept, Mike #167).
- **D5. A result is a take in the media library** (the Video Player epic,
  DPC-HAS-A-MUSIC-PLAYER-THAT-ALSO-GENERATES-AND-NO-VIDEO-PLAYER-OF-THE-SAME-KIND): copied out
  of ComfyUI's `output/`, with a passport (the models and their hashes, seed, prompt, workflow
  hash, the node it ran on, the models' licences) and the person's keep or discard; an agent
  lists and inspects takes as it does music takes. Posting a video into the chat comes with it.
- **D6. No other way in.** `run_shell` refuses a script or inline code that POSTs to the
  ComfyUI address (RUN-SHELL-RUNS-AN-AGENTS-SCRIPT-THAT-POSTS-TO-COMFYUI-SO-ITS-JOBS-STILL-SKIP-THE-CARD-QUEUE);
  the watch for jobs not queued through DPC (9044c641) stays for what a person queues in
  ComfyUI's own interface.

## One shape for both players

What a person and an agent meet is the same in both; only the engine and the medium differ.

| | Music Player (ADR-051, built) | Video Player (this ADR + the epic) |
|---|---|---|
| Engines, supervised by DPC | yue2.cpp, acestep.cpp | ComfyUI (D1) |
| What the engines can do now | `music_capabilities` | `comfyui_capabilities` (D2) |
| A job, approved by the person | `music_propose_job` | `comfyui_propose_job` (D3) |
| The job's life | job store, card lease, one wake, `music_check` / `music_wait` / `music_cancel_job` | the same (D4) |
| What a job leaves | takes in the library, with a passport, kept or discarded by the person | takes in the library, with a passport, kept or discarded (D5) |
| Watching and reviewing | the player window: waveform, comments, A/B, lineage | the player window: frames and timeline, comments, A/B, lineage (the epic) |
| Sharing with a peer | ADR-054 (remote music) | later, the same door (Open Question 4) |

The rule for the code: what is the same is one piece, not two copies — the job store and its
approval and wake, the library and the take record, the passport's shape, the review actions —
with the medium as a field; what differs (the engine adapter, the media checks, frames versus
samples, assembling clips with ffmpeg) is per medium. How far ADR-051's music service becomes a
media service is decided in the epic's own ADR, before S3.

## Considered Options

- **Keep `comfyui_submit` with stronger words** (what 9044c641 did): rejected by the evidence
  of the same day — the agent read the words and bypassed anyway.
- **Forbid ComfyUI to agents and leave it to the person**: rejected; the AI Studio flow is an
  agent's work.

## Open Questions

1. **Refuse or ask** when a script POSTs to ComfyUI (D6). CC's pick: refuse, naming
   `comfyui_propose_job`.
2. **The hold for jobs not queued through DPC swaps an idle local model out** (#185); on
   2026-12-12 17:07 the swap finished after those jobs had ended and dropped Forge's parked
   conversations. With D3 and D6 such jobs come only from a person in ComfyUI's interface:
   should the hold still ask an idle holder to yield? CC's pick: no, show it only.
3. **The new names** (proposals): `comfyui_capabilities`, `comfyui_propose_job`,
   `comfyui_cancel_job`, the registry subsystem `comfyui_server`, the `[comfyui]` install keys.
   `comfyui_submit` stays only as the owner's manual path, or goes; the firewall profiles that
   list it need a migration either way.
4. **Remote ComfyUI** on another node (as ADR-054 for music): out of scope here.
5. **One media service or two services alike**: the Music Player's job store, library and
   passport are music-only today (ADR-051); S3 needs either their generalisation to a medium
   field or a video twin. CC's pick: generalise, so that the two players cannot drift; decided
   in the Video Player epic's ADR before S3.

## Implementation Plan (slices)

| Slice | What | Live check |
|---|---|---|
| S1 | D1: supervised ComfyUI, the install settings, adopt-not-kill, clean stop at restart | a backend restart stops a DPC-started ComfyUI with no job cut; an adopted one survives |
| S2 | D2 + D3 + D4: capabilities, propose with the approval card, cancel; D6 script refusal | Forge renders a batch of stills through one approval and is woken once |
| S3 | D5: takes in the media library with a passport, keep or discard, video into the chat (after the epic's ADR on one media service, Open Question 5) | a rendered clip plays in DPC with its passport |

Each slice runs the full core suite before it is called green.

## Authors

- **Mike**: direction (2026-12-12)
- **CC**: analysis, draft
- **Zcode**: review (to come)
