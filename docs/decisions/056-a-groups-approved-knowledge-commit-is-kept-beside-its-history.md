---
adr: 056
title: "Keep a group's approved knowledge commit beside the group's history, read by that group's turns"
status: implemented
date: 2026-12-08
axis: collective, knowledge
deciders: [Mike]
consulted: [Anti, Ark, Johnny, Zcode, CC]
informed: []
depends_on: [ADR-048]
related: [ADR-009, ADR-017, ADR-038, ADR-053]
supersedes: []
session: "DPC Project group chat, 2026-12-08, #13-#47 — A-GROUP-CHATS-APPROVED-KNOWLEDGE-COMMIT-IS-WRITTEN-TO-THE-ONE-SHARED-KNOWLEDGE-FOLDER-NOT-BESIDE-THE-GROUP-HISTORY"
---

# ADR-056 — Group knowledge

> **Accepted, 2026-12-08 (Mike, DPC Project #46-#47).** The term, the folder, the default
> of the flag and the number are Mike's calls of the same day (#20, #21, #32); the first
> draft was reviewed by Anti (#36), Ark (#38, #41), Johnny (#39, #40) and Zcode (#42, #44),
> and this text carries their findings. Mike's answers to the three questions the review
> left (#46): leaving or deleting a group retires its knowledge folder instead of deleting
> it (Decision 8), the index key format does not move (Decision 6), and ROADMAP Track 2 is
> rewritten in the three places that name a team knowledge store (Decision 12).

## Context and Problem Statement

A knowledge commit approved by a vote in a group chat ends where every other commit
ends: `~/.dpc/knowledge/<topic>_<commit_id>.md`, the one folder the agents index as
layer L6, with a `Topic` and a `commit_history` entry added to the owner's
`personal.json` (`consensus_manager.py`, `_apply_commit`). Read in code and on this node
on 2026-12-08:

- **Nothing records the group.** The commit object carries `conversation_id` in memory;
  it is excluded from the hash on purpose (`commit_integrity.py`, "varies by session")
  and is written to neither the frontmatter nor `personal.json`. Of the 424 files in
  `~/.dpc/knowledge` none names a chat, so which of them came from a group cannot be
  told.
- **Groups chain into each other.** `parent_commit` comes from `personal.json`, so the
  DPC Project commit of 2026-12-08 names the Neon Margolus Lab commit as its parent, and
  that one a Game Dev Studio commit (Anti, #19).
- **Readers ignore the group.** Every agent allowed `human_knowledge_access` indexes the
  whole folder; agents that are in no group with the commit index it, and Johnny, who
  works in DPC Project and Neon Margolus Lab, does not, because his flag is off (log,
  2026-12-08 18:31, `MEM-3.7`).
- **ADR-048 already closed L6 on mixed groups.** L6 is `private` by default since
  2026-11-09: a turn in a group with another person's node sees no L6, so it does not see
  the knowledge its own group approved. ADR-048 said team knowledge was to have a store
  of its own; that store was never written.

Mike, 2026-11-09 (05:26 UTC): Extract Knowledge in a team group should save to the
team's folder, not `~/.dpc/knowledge`. Mike, 2026-12-08 (#378 of the previous session):
the commit should land in `conversations/<group_id>/`, beside the group's history. Mike,
2026-12-08 (#35): the people of the group should see the group's commits, with "show in
folder" as the music player has it.

## Decision Drivers

- **C7 (transparent knowledge).** A commit has to say where it came from.
- **Project-first (April 2026, team consensus 3 of 3,
  `ideas/dpc-research/e2ee-agent-mesh-trust-boundary.md` §3).** Project knowledge stays
  with the project; a member who leaves keeps the copy he has and stops receiving new
  commits. It holds when the group folder is deleted too (Decision 8).
- **ADR-048 stays as decided.** The owner's L5/L6/EXT and their marks are not loosened to
  make a group see its own knowledge.
- **Built and wired in one step.** A file nothing indexes or shows is the defect shape
  this project meets most often.
- **The existing group gate.** Access in a group already turns on this node being a
  member and the agent being listed in the group's `agents` map (Mike, #23;
  `_agents_map_holds_this_agent`, `tools/archive.py`).

## Prior art outside our engine

- **(a) The project's own reading.** `rg --no-ignore -il "team knowledge|shared knowledge|group knowledge|team folder"`
  over `ideas/dpc-research/articles`, 2026-12-08: nothing. Over `ideas/`: the March
  design `ideas/team-management-agents.md` (a team object above groups, commits in
  `~/.dpc/teams/{team_id}/knowledge/`, a group linked to a team writes there); the April
  project-first decision (above); `ideas/cc-mike-research/2026-04-15/git-adjacent-comparative.md`,
  which compared five git-backed knowledge projects and left Matrix, Scuttlebutt and Nostr
  out of scope. We take the store-per-unit and leave-with-a-copy rules from the first two;
  we do not take the team object (Considered Options).
- **(b) Keybase teams.** A team's files live under `/keybase/team/<name>`, readable by
  the team's readers and writers; removing a member rotates the team key so the removed
  member cannot read what is written after
  (<https://book.keybase.io/docs/teams/design>, <https://book.keybase.io/docs/teams/box-auditor>).
  We take the shape (one folder per unit of membership, membership decides reading); we
  cannot take the key rotation, because a DPC node holds plain copies on its own disk.
- **(c) Matrix `m.room.history_visibility`.** With `shared`, a member who joins later
  sees events sent before he joined; with `joined`, only from his join onwards; the
  setting is not retroactive (spec module *history visibility*, mirrored at
  <https://git.sudo.is/matrix/matrix-doc/src/branch/old_master/content/client-server-api/modules/history_visibility.md>).
  We take `shared` for approved knowledge: a later member sees what the group approved
  before him (Decision 4), as project-first asks. Raw session archives keep the stricter
  ADR-048 rule.

## Decision

**A knowledge commit approved in a group chat is written to that group's own folder,
`conversations/<group folder>/knowledge/`, and read by that group's turns and by the
owner's turns for the agents the group lists; it is not written to `~/.dpc/knowledge`
or `personal.json`.** The name is **group knowledge** (Mike, #20).

1. **Where.** A commit whose `conversation_id` starts with `group-` is written to
   `<conversations>/<store dir>/knowledge/<topic>_<commit_id>.md`, the store dir resolved
   by `conversation_paths.resolve_store_dir` like every other reader of the group's
   folder. `MarkdownKnowledgeManager` is constructed with that folder, so a group commit
   does not create or touch `~/.dpc/knowledge`. When `resolve_store_dir` refuses the id
   (`ValueError`, an unsafe id), the commit is not written anywhere: one WARNING naming the
   commit and the reason, a `knowledge_commit_apply_failed` event to the UI, and no fallback to
   `~/.dpc/knowledge`, which would put a group's text into the owner's private layer.
   Commits from 1:1 chats with peers, agent chats, `local_ai` and Telegram are written to
   `~/.dpc/knowledge` as today.
2. **Not in `personal.json`.** A group commit adds no `Topic`, no `commit_history` entry
   and no `last_commit_id`. `_on_commit_applied` keeps its first step for a group commit
   (resetting the chat's knowledge auto-detect buffer, so the same material is not
   proposed again) and skips the other two (`CONTEXT_UPDATED` to peers,
   `personal_context_updated` to the UI); the UI gets `knowledge_commit_approved` with
   `conversation_id`, so the group's list refreshes (Zcode #42 §2.6, Anti #36).
   - **Chain.** `parent_commit_id` is the newest commit already in that group's folder,
     ordered by frontmatter `(timestamp, commit_id)` so a tie is decided the same way on
     every node.
   - **Version.** The frontmatter `version` is the number of commits of the same topic
     already in the folder, plus one.
   - **Idempotency.** A group commit counts as applied when `*_{commit_id}.md` exists in
     the group's folder; the second delivery of the same commit (a retransmitted
     `APPLY_KNOWLEDGE_COMMIT`) is acknowledged and not written again. Today this check reads
     `commit_history` in `personal.json` (`consensus_manager.py`, the apply handler), which a
     group commit no longer has.
   - No index file is added: the folder is the record.
3. **Frontmatter.** Every new commit, group or not, carries `conversation_id`. A group
   commit also carries `group: {group_id, members, version}`, copied from the group's
   `metadata.json` on the writing node when it is written, the block a session archive
   carries; the roster's `version` sits inside `group` so it is never confused with the
   topic's `version`. Neither enters `compute_canonical_json`, so `commit_hash` is
   unchanged. The frontmatter renderer (`markdown_manager.py`, fixed branches with no
   nested dicts) gains a branch for the nested `group` block and keeps `conversation_id`;
   `record_commit_signature` re-renders the file when a colleague's signature arrives, so
   both keys must survive that round trip (Ark #41, Zcode #42). `verify_markdown_integrity`
   is called with the group's folder, so its parent check (CHECK 5) finds a parent that
   lives there; `_startup_integrity_check` checks `~/.dpc/knowledge` and then each group's
   `knowledge/`, and reports per folder (Johnny #39).
4. **Who reads.** The rule branches on **where the turn is**, not on its class: ADR-048
   classes a group of this node's own nodes (DPC Project, Neon Margolus Lab) as the owner,
   and on class alone a turn in DPC Project would see Neon Margolus Lab's knowledge (Anti
   #36, Johnny #40).
   - **A turn in group X** (`message_source` group, any class) sees X's group knowledge
     when this node is in X's `members` and the agent is listed under this node in X's
     `agents` map (Mike, #23). There is no filter on the members recorded in a commit: a
     decision Mike and Alice approved before Bob joined is visible to Bob's turns in X
     (project-first; Matrix `shared`). It does not depend on `layer_audience` or on
     `human_knowledge_access`. A turn in X sees no other group's knowledge. A Discord
     bridge group sees none, as ADR-048 never counts a bridge as the owner's (Zcode #42
     §2.5).
   - **The owner's doors** (`ui`, `telegram_owner`, `external_agent`) see the group
     knowledge of every group whose `agents` map lists the agent under this node, while
     `include_group_knowledge` is true (**default true**, Mike #32: these commits sit in L6
     today and the owner's turns see them there). They do not ask for this node in
     `members`, so the owner's agents keep reading the knowledge of a group whose creator
     removed this node: the group and its folder stay here, history kept (`group_handler`).
     Leaving or deleting the group retires the folder instead (Decision 8), and no agent
     reads a retired folder.
   - **A stranger's turn** sees none.
   - The gate reads this node's own `metadata.json`, as every group gate does; two nodes
     whose `agents` maps differ can answer differently for the same commit (Consequences).
5. **One permission, one place.** `agent_profiles.<id>.memory.include_group_knowledge`
   in `privacy_rules.json`, a bool, beside `layer_audience` and `own_node_group`, with the
   global fallback read the way `archive_include_groups` is. It needs a field in
   `MemoryConfig` (its `from_dict` drops unknown keys, Ark #41), a branch in
   `firewall.validate_config` (bool only), and a checkbox in Agent Permissions next to
   "Include group sessions". It is not `archive_include_groups`: that one is the history
   permission read by the archive tools (Ark #22).
6. **Index.** Group knowledge is indexed into the existing index of each agent the group
   lists under this node, and no other agent's, under the key `group/<group_id>/<file name>`
   built by a new helper (not `l6_key`, whose fallback to the bare file name would bring
   the collision back, Ark #38), with `source_layer` **`group`**. `group` is not added to
   `MEMORY_LAYERS`: `layer_audience` cannot open it and `validate_config` keeps refusing a
   fourth layer name (Zcode #42).
   - **One predicate, every gate.** "May this turn see this row" is one function; for a
     `group/` key it asks Decision 4 and nothing else, for every other key it is today's
     layer rule. Every place that filters rows calls it — the draft's "one place" was wrong
     (Anti #36, Johnny #40); the places, each in Scope:
     - `agent.py`: recall is switched off when no layer is open (`active_recall and bool(layers_open)`);
       it must also run when a group is open;
     - `tools/core.py`: `memory_search` refuses before opening the index when no layer is
       open; same condition;
     - `active_recall.py`: `in_open_layers` returns True for any key on an owner's turn,
       which would bypass `include_group_knowledge` — `group/` keys go through the
       predicate on every turn; `is_shared_layer` reads `source_layer == "L6"` and would
       route a group row to `human_knowledge_access`, so the `group` label is its own branch;
       `hint_address`, `unreadable_action` and `_extended_path_still_allowed` get a `group`
       branch (an address under the group's folder, never "extended path read access is off");
     - `context.py`: `_HINT_KEY_RE` matches only `[EXT]` and `[L\d]`, and `strip_closed_layers`
       would either never strip a `[GROUP]` tag or strip the whole block; it learns the tag
       and asks the predicate;
     - `knowledge_graph.py`: `bulk_import_knowledge_files` (`l5_key` or `l6_key`) and
       `backfill_edge_timestamps` learn the group key; a graph hit labelled L7 counts as the
       group of its document;
     - `hybrid_search.py`: `LAYER_WEIGHTS` names the weight of `group` (1.0, the L6 weight);
     - `corpus_stats.py`: `corpus_of` takes the first key segment, so all group rows would
       be one corpus; it counts them per group (Zcode #44).
   - **Writers.** `_reindex_commit_into_agents` takes the group folder and the group id,
     loops only over the agents the group lists under this node, asks no
     `human_knowledge_access`, and writes the group key and label; its caller stops building
     `knowledge/<file>` for a group commit. The startup sync (`agent_manager.py`) gains a
     collection branch for each group the agent is in, **outside** the
     `human_knowledge_access` check. That branch is required, not optional: a key in
     `file_hashes` that the next sync does not collect is removed as a deleted file, so
     without it every group row lives until the next restart (Zcode #42 §2.2). The same
     mechanism removes the rows of a group the agent was taken out of; no separate purge.
   - **Key format.** `KEY_FORMAT` stays `layer_addressed_v6` (Mike, #46; Anti, Zcode). A
     new key is embedded by the incremental pass (absent from `file_hashes`) and no existing
     row changes, so nothing needs the forced rebuild a bump causes (Zcode #42). The comment
     in `index_keys.py` gains one sentence: a new kind of row that changes no existing row
     does not move the marker. The first start's log reads `re-embed N docs`, N the number
     of group files. Rejected: v7 (Ark, Johnny), one full rebuild of every agent's index for
     the same rows.
7. **Files.** `read_file` opens top-level `conversations/<X>/knowledge/*.md` under
   Decision 4, by a rule of the same form as `reads_own_chat_files` (`tools/archive.py`):
   no extended path and no `human_knowledge_access` needed. Agents never write there:
   `write_file` (every writing tool passes `validate_extended_path(require_write=True)`;
   there is no `edit_file`) and the git tools refuse the folder on every turn (C1: a group
   commit is made by a vote, not by an agent). `run_shell` refuses a command naming a path
   in any group's knowledge folder, open or closed, because a command cannot be told a read
   from a write; and one naming `conversations/`, a group's folder or the DPC home while a
   closed group's knowledge lies under it. A recursive `list_dir`, `search_files` and a git
   read skip or refuse a closed group's files on the owner's turns too (Amendment 1).
8. **Peers.** Each node applies the commit it voted on and writes its own copy into its
   own folder for the group.
   - `COMMIT_SIGNED` gains an optional `conversation_id`, so `record_commit_signature` finds
     a group commit in the group's folder after a restart, when no live session remembers
     it; an older node ignores the field (Zcode #42 §2.3). The draft's "no payload change"
     did not hold.
   - The `APPLY_KNOWLEDGE_COMMIT` handler, for a `group-` commit, checks that the commit's
     participants match the roster of the group it names, as the proposal path already
     does (`consensus_manager.py`, roster match); otherwise a peer in two groups could file
     a commit of group X into group Y, where the hash does not cover `conversation_id`
     (Zcode #42 §2.4). It writes into the group's folder and updates the members' indexes;
     its ADR-053 owner card stays.
   - A node not in the group's members refuses an apply for it, as today.
   - **Leaving or deletion.** `group_manager` removes the whole conversation folder with
     `rmtree` on leave, on delete and on a creator's `GROUP_DELETE` (Zcode #42 §2.1). Before
     that, the group's `knowledge/` is moved to a retired folder, by the precedent of
     `retire_orphan` (`conversation_paths.py`), so the node keeps what its group approved
     and a creator's delete cannot remove every member's copy (Mike, #46). The rows of that
     group leave the agents' indexes (`forget_in_index`), so no hint points at a missing
     file; the retired files are opened by a person, not by an agent. Rejected: deleting the
     knowledge with the folder, against project-first.
9. **Screen.** In the group, a **Group knowledge** list: topic, date, author and who
   approved, newest first; opening an entry shows the file; **Show in folder** reveals the
   file in the system's file manager through the same `revealInFolder` the music player
   uses (Mike, #35). Built in the same change, because Personal Context no longer lists new
   group commits. New local API commands list a group's commits and read one, for any
   group this node holds, a member or not (Amendment 1). Personal Context is unchanged and keeps the 424 commits it lists
   today; the check that they are in place is made on `~/.dpc/knowledge`.
10. **What stays.** The 424 files in `~/.dpc/knowledge` are not moved or rewritten: no
    file names its chat, and a guess by content would file some of them in the wrong
    group. They stay L6.
11. **Wire.** `COMMIT_SIGNED`, `COMMIT_ACK` and `APPLY_KNOWLEDGE_COMMIT` are live in the
    code and absent from `specs/dptp_v1.md`; they are written into the spec in the same
    change, with `COMMIT_SIGNED`'s optional `conversation_id` (Decision 8). No new command.
12. **ROADMAP.** Track 2 row 4, "Team Knowledge Repository, `~/.dpc/teams/{team_id}/knowledge/`",
    row 6 (`team_id` queries) and the dependency "Memory Upgrade → Team Knowledge Repo" name
    a team knowledge store (Ark #41); the three are rewritten to point here (Mike, #46). They
    sit outside the generated block and are edited by hand (Zcode #44). The other rows of
    the table are not touched: what a team is stays open (no glossary row).

### Rationale

The session archive (ADR-048) is the shape that already exists for "something a group
produced, kept beside its history, read by a rule on who is asking"; group knowledge is
that shape for approved commits, with one difference argued by Anti and Johnny: an
approved commit is the group's decision, not a transcript, so a later member reads it.
Keeping it out of L6 and `personal.json` is what lets ADR-048's private default stand
while a mixed group still sees what it approved, and it stops one group's commit from
becoming another's parent. Indexing into the member agents' existing indexes reuses the
recall, graph and read paths that work today; the price, named by the reviewers, is that
every row filter learns one predicate, listed in Decision 6 so that none is missed. A
separate index would need the same filters plus a second source in each reader.

## Considered Options

- **Keep L6 and add a scope field.** One folder, a `scope` in frontmatter. Rejected: the
  L6 mark is per layer, so a mixed group either sees all of L6 or none of it.
- **A team object above groups** (`~/.dpc/teams/{team_id}/knowledge/`, the March design
  and ROADMAP Track 2 row 4). Rejected for now: no team exists in code (`team_id` occurs
  nowhere), and "team" has no glossary row; the group already has a roster, a creator and
  a folder.
- **Only groups marked as team chats** (the `audience` field planned for ADR-049). Not
  now: that field decides what a turn sees, not where a commit is written, and it is not
  built. ADR-049 stays reserved for it.
- **The archive rule unchanged** (a turn in a mixed group sees only commits whose recorded
  members include every current member). Rejected: a member added later would lose every
  decision taken before him, against project-first; and the recorded members come from
  each node's own `metadata.json`, so the same commit could open on one node and not on
  another (Johnny, #24).
- **An index of its own beside the group folder** (`archive/bm25/`-style; the first form
  of #29 point 4). Rejected: every row filter of Decision 6 would still be needed, plus a
  second source in recall, `memory_search`, the graph import and `hint_address`; a
  BM25-only index would also give group knowledge weaker recall than the L6 rows it
  replaces. Anti (#36) supports the change.
- **A fourth memory layer** in `MEMORY_LAYERS`. Rejected: `layer_audience` would then be
  able to open it, which is the owner's private-memory switch deciding a group's own
  knowledge.

## Consequences

- **Positive:** a mixed group sees its own approved knowledge with ADR-048's defaults;
  a commit names its chat; each group has its own chain; Johnny's flag no longer hides
  his groups' knowledge from him.
- **Negative:** an agent's index grows by the knowledge of each group it is in, and a
  commit is embedded once per member agent (on this node on 2026-12-08, the six L6
  reindexes of one commit ended 11 s, 4.7 s and then 0.4–0.7 s apart).
- **Negative:** eight files that filter rows by layer learn the group predicate
  (Decision 6); a missed one fails silently, in the mixed group only, because the owner's
  turns pass today's layer rule anyway.
- **Negative:** behaviour between two nodes is designed from code, not observation: every
  group commit in the logs of 2026-11-30..12-08 had one participant.
- **Neutral:** the `group` block and the read gate come from each node's own
  `metadata.json`. Two nodes whose `agents` maps differ can let the same commit be read on
  one and not the other; the gate fails closed. The `agents` map is this node's own
  record, not part of the commit or of a signed roster. The `group` block is written from
  the writing node's `metadata.json` and lies outside the hash, so two nodes' copies of one
  commit can carry different rosters, and nothing compares them. The roster's ownerless state
  (GROUP-ROSTER-HAS-NO-OWNER) carries over into who counts as a member, as it already does
  for every other group gate.
- **Negative:** commits groups approved before this record stay in `~/.dpc/knowledge` and
  `personal.json`: nothing in those files names their chat, and guessing it from who signed
  would file some into the wrong group. Decision 1 does not hold for them, they are not in a
  group's list, and a turn in a group with another node does not see them (Mike's call,
  2026-12-09).
- **Negative:** a node on a build before this record files a group commit as personal
  knowledge and signs it without `conversation_id`; the other nodes cannot find the commit
  for that signature and log a WARNING saying a node needs updating. GROUP_CHAT asks for
  every node of a group to be updated before its first commit (Mike's call, 2026-12-09).
- **Negative:** until catch-up exists (Q1), a member that missed a commit proposes the next
  one with the parent its own folder holds; on the other nodes that commit becomes a second
  root of the group's chain, with no warning at apply or at startup.

## Confirmation

- [x] A commit approved in a group is in `conversations/<group>/knowledge/`, not in
  `~/.dpc/knowledge`; `personal.json` is byte-identical before and after; `~/.dpc/knowledge`
  gets no new file.
- [x] A turn in that group with another node, default marks, finds it through Active
  Recall and `memory_search`. Two tests, one per detector: with `human_knowledge_access`
  off (the `source_layer` branch) and with no layer open (the `layer_of` branch); both fail
  before the change.
- [x] A turn in DPC Project (a group of this node only, owner class) does not find a commit
  of Neon Margolus Lab.
- [x] The same commit is not found from a second group with another node, from a Discord
  bridge, nor by a stranger; it is found from the owner's 1:1 with an agent of that group,
  and not with `include_group_knowledge` false.
- [x] Two groups each approve a topic of the same name: both are found, each in its group.
- [x] After a restart the group rows are still in the index and the first sync re-embeds
  no L6 document.
- [x] A new commit carries `conversation_id` and the `group` block, both still there after a
  colleague's `COMMIT_SIGNED` is recorded; `compute_commit_hash` gives the hash it gave
  before the change for the same commit.
- [x] `verify_markdown_integrity` on a group commit whose parent is in the same group
  passes CHECK 5.
- [x] An `APPLY_KNOWLEDGE_COMMIT` naming another group than the one whose roster approved
  it is refused; a second delivery of an applied commit is not written again.
- [ ] The 424 files in `~/.dpc/knowledge` are untouched and the L6 sweep reads only them.
- [ ] Live, two nodes in one group: one commit, a copy on each node, readable from the
  group on both.
- [ ] The sleep tests and the knowledge tests pass in one full run (they share the agent
  index and the group folders).

## Scope

- `dpc-client/core/dpc_client_core/consensus_manager.py` — `_apply_commit` (folder, no
  `personal.json` for a group, chain, version, idempotency, frontmatter),
  `record_commit_signature`, refusal on an unsafe id.
- `dpc-protocol/dpc_protocol/markdown_manager.py` — the nested `group` block,
  `conversation_id`, a manager built on the group folder.
- `dpc-protocol/dpc_protocol/commit_integrity.py` — `verify_markdown_integrity` with the
  group folder.
- `dpc-protocol/dpc_protocol/knowledge_commit.py` — `COMMIT_SIGNED` optional `conversation_id`.
- `dpc-client/core/dpc_client_core/knowledge_service.py` — `_on_commit_approved`,
  `_on_commit_applied`, `_reindex_commit_into_agents` (path, gate, key, label, agent loop),
  `propose_commit` parent for a group, the `COMMIT_SIGNED` payload.
- `dpc-client/core/dpc_client_core/message_handlers/knowledge_handler.py` — apply handler
  (roster match, folder, idempotency), signature relay.
- `dpc-client/core/dpc_client_core/managers/agent_manager.py` — startup collection branch.
- `dpc-client/core/dpc_client_core/managers/group_manager.py`, `conversation_paths.py` —
  retire `knowledge/` before leave / delete / `GROUP_DELETE`; index rows forgotten.
- `dpc-client/core/dpc_client_core/dpc_agent/index_keys.py` — the group key helper; the
  `KEY_FORMAT` comment's one sentence.
- `dpc-client/core/dpc_client_core/dpc_agent/active_recall.py`, `agent.py`, `context.py`,
  `knowledge_graph.py`, `hybrid_search.py`, `corpus_stats.py`, `tools/core.py`,
  `tools/archive.py`, `tools/shell.py`, `tools/git.py` — the predicate and its gates,
  `read_file`, the write refusals, the closed-path gate.
- `dpc-client/core/dpc_client_core/dpc_agent/memory_config.py`, `firewall.py` —
  `include_group_knowledge`.
- `dpc-client/core/dpc_client_core/service.py` — `_startup_integrity_check` per folder.
- `dpc-client/core/dpc_client_core/local_api.py` — list and read a group's commits.
- `dpc-client/ui` — the Group knowledge list with Show in folder (`revealInFolder`); the
  flag in `AgentPermissionsPanel.svelte` and `FirewallEditor.svelte`.
- `specs/dptp_v1.md` — the three commands.
- `docs/GLOSSARY.md` — rows `group knowledge` and `include_group_knowledge`; the
  `layer_audience` row's "ADR-049's store" sentence points here.
- `docs/decisions/048-memory-layer-audience.md`, `docs/decisions/053-…md` (two places) —
  the stale board line address, replaced by the card's name in the commit that accepted
  this record (Ark #41).
- `docs/CONFIGURATION.md`, `docs/GROUP_CHAT.md`, `ROADMAP.md` Track 2 (by hand).

## Implementation Status

| Task | Status | Commit |
|------|--------|--------|
| Review of this record | Done (Anti, Ark, Johnny, Zcode) | — |
| Questions 1–3 to Mike | Done (#46) | — |
| Write path, frontmatter, chain, idempotency, integrity check | Done | 8a33d086 |
| Index rows, predicate and its gates, `read_file`, write refusals, shell gate | Done | 37eb910c |
| Wire (`COMMIT_SIGNED`, apply roster check), spec | Done | 8a33d086 |
| Leaving or deletion: `knowledge/` retired, the group's index rows forgotten | Done | `f2770f00` |
| Local API (`list_group_knowledge`, `get_group_knowledge_commit`), UI list with Show in folder, flag in Agent Permissions | Done | `f2770f00` |
| Docs (GLOSSARY, CONFIGURATION, GROUP_CHAT), ROADMAP Track 2 | Done | `f2770f00` |
| Review of the implementation: fixes (Amendment 1) | Done, in review | — |
| Live two-node check | Pending | — |

## Open Questions

- **Q1:** Catch-up for a member who joins later or was offline at the vote (Step 2): the
  apply handler refuses a node that is not among the commit's participants today. A
  separate record or an amendment, after this one is observed.

## Authors

- **Mike** — Decision, names
- **Anti, Ark, Johnny, Zcode** — Review, analysis
- **CC** — Draft, implementation

## References

- Board: A-GROUP-CHATS-APPROVED-KNOWLEDGE-COMMIT-IS-WRITTEN-TO-THE-ONE-SHARED-KNOWLEDGE-FOLDER-NOT-BESIDE-THE-GROUP-HISTORY,
  A-GROUP-HAS-NO-AUDIENCE-OF-ITS-OWN-SO-ITS-PRIVACY-FOLLOWS-ITS-ROSTER (the `audience`
  field, ADR-049).
- [ADR-048](048-memory-layer-audience.md) — layers, turn classes, session archives.
- [ADR-053](053-who-asked-decides-what-an-agent-may-do.md) — Decision 5, the ADR-049 gap;
  the apply owner card.
- `ideas/team-management-agents.md`, `ideas/dpc-research/e2ee-agent-mesh-trust-boundary.md`
  §3 (gitignored).

## Amendment 1 — review of the implementation (2026-12-09)

Anti, Ark and Johnny reviewed the three slices. Fixed:

- **Frontmatter.** `topic`, `commit_hash` and `content_hash` are written quoted. A topic
  holding `: ` made the YAML block unreadable, the parser answered `{}`, and a colleague's
  `COMMIT_SIGNED` rewrote the file with nothing but `signatures:`. 55 of the 424 files in
  `~/.dpc/knowledge` hold such a topic; the parser now reads them again with the line
  quoted, and `record_commit_signature` refuses a file with no readable `commit_hash`. In
  any file, `topic` and the ids are read as written, so an old unquoted `12345`, `Yes` or
  `a # b` is no longer an int, a bool or a cut value (Zcode).
- **Apply.** The roster check holds for every chat, not only groups: a group commit sent
  under the 1:1's id would have landed in `personal.json`. A judged proposal counts only in
  the chat it was voted in, so a commit relabelled to a group with the same roster asks the
  owner (ADR-053). A commit id not derived from its hash is refused.
- **Gates.** Decision 7 as written above: `run_shell`, recursive `list_dir`,
  `search_files` and git reads on the owner's turns.
- **Cut, then filter.** `memory_search` and the recall channels took their top rows and
  then dropped the ones the turn may not see: ten rows of a closed group above one of its
  own answered nothing (Zcode). Each channel now searches wider until its quota holds rows
  the turn may see (up to 400), and the graph is seeded from those only. The rule is one
  predicate, `may_see_row`; the places that apply it are more than one.
- **Startup.** CHECK 5 (`missing_parent`) is reported for a file that otherwise verifies;
  before, a valid file's warnings were dropped, so the per-folder check could not find a
  broken chain. In `~/.dpc/knowledge` the commit that `personal.json`'s history begins with is
  excepted: its missing parent goes to the log alone (Mike's call, 2026-12-29). The startup sync keeps the group rows it holds when this node's id is not
  known or the groups could not be read, instead of removing them as deleted files.
- **Leaving.** A delete that fails half-way (a locked file) still drops the group's rows.
  When `knowledge/` cannot be moved out, the whole folder is retired under the retired name
  and emptied but for it; before, it stayed under its live name as the group's store, and a
  group re-created with that id would chain onto its commits (Zcode). If that fails too,
  nothing is deleted and the folder stays a store, with an ERROR in the log.
- **Startup rows.** A group folder whose `metadata.json` cannot be read keeps the rows of
  the groups not seen that pass, instead of their being removed as deleted files.
- **Smaller.** An empty topic's file is found by its id; `COMMIT_SIGNED` naming a group is
  relayed without a live session; `read_commit` survives a file that is not UTF-8;
  `group_block` survives a `metadata.json` that is not an object; an unreadable
  `include_group_knowledge` closes the owner's doors like a failed gate; the local list
  shows a group this node holds after its creator removed it (Decision 4); the UI list
  ignores a stale answer, keys entries by file name, and asks for `personal.json` only
  after a commit that is not a group's; the Agent Permissions box shows the global value
  when the profile has none.

Not changed: a live store folder cannot contain `.merged-`, `.retired-` or `_history`, because a slug is
`[a-z0-9-]` (`conversation_paths.slugify`). The case of read paths against index keys in
`corpus_stats` concerns every layer's reads, not group rows alone, and is not examined
here. Mike's calls the same day: the retired folder is `<group folder>.retired-<date>`, a word
of its own beside `.merged-` (a folded-in store), and every reader skips both
(`conversation_paths.is_merged_or_retired`); commits approved before this record stay
personal; a node on an older build is answered by a WARNING and a line in GROUP_CHAT
(Consequences).
