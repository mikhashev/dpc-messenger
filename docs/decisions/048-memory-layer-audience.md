---
adr: 048
title: "Mark each memory layer private or shared, and let a turn see only the layers its audience may"
status: accepted
date: 2026-11-09
axis: collective, knowledge
deciders: [Mike]
consulted: [Zcode, Johnny, Ark, CC]
informed: []
depends_on: [ADR-010]
related: [ADR-031, ADR-041]
supersedes: []
session: "DPC Project group chat and session, 2026-11-07..08 — A-GROUP-TURN-CAN-SHOW-THE-OWNERS-PRIVATE-MEMORY-TO-OTHER-NODES"
---

# ADR-048 — Memory layer audience

> **Accepted, 2026-11-08 (Mike's call, after review by Zcode, Johnny and Ark).** Steps 2
> and 3 of the design are in the working tree as of 2026-11-09; step 1 (the turn's source
> and chat in history, 2aac408d) is its prerequisite.

## Context and Problem Statement

An agent's memory had no boundary between what is the owner's and what may be said in a
room with other people. Active Recall and `memory_search` were closed to strangers'
turns on 2026-11-07 (eafed550), but a group turn still counted as the owner's whatever
its members, and everything else stayed open on every turn:

- **The prompt.** Every turn got the Scratchpad, Identity, Morning Brief, Dialogue
  Summary and the knowledge index (up to 50,000 characters) in its system block, and
  replayed hint tails of earlier turns.
- **The file tools.** `read_file`, `search_files` and `list_dir` reach every file in the
  agent's directory and every granted extended path on any turn. Observed live on
  2026-11-08: a Telegram turn that was not the owner's (Warren, owner field empty) was
  refused by `memory_search` and then read `memory/scratchpad.md` through `search_files`
  and `read_file` without asking anybody.

Two holes, then: a group with another person's node is served as the owner, and a turn
refused memory by recall reads the same memory as files. Mike, 2026-11-07: in a group
chat with other nodes (a work chat, say) the agent must not tell the owner's personal
information or secrets without his permission.

## Decision

Each memory layer carries an audience mark, and each turn is classed by who it answers;
a turn sees only the layers its class may see, in every channel at once.

1. **The mark.** `agent_profiles.<id>.memory.layer_audience` in `privacy_rules.json`,
   `{"L5": "private", "L6": "private", "EXT": "private"}` by default. An absent field or
   key keeps the default; nothing is migrated. Values are exactly `private` and `shared`.
   L5 covers the agent's `knowledge/` and `memory/` (scratchpad, identity, dialogue
   summary, morning brief, system prompt), so identity closes with L5.
   `firewall.validate_config` refuses another key or value.
2. **Own nodes (a2).** `agent_profiles.<id>.memory.own_node_group` names a group in the
   existing top-level `node_groups`. Absent means no own nodes besides this one. Save
   refuses a name that is not in `node_groups`. At startup each agent logs one INFO line
   naming the group it uses (or why none) and how every chat group resolves.
3. **Turn classes** (`agent.turn_class`, `agent.open_layers`, carried on the tool context
   beside `message_source` and recomputed at run time for scheduled tasks):
   - the owner's doors — `ui`, `telegram_owner`, `external_agent` — see every layer,
     whatever the marks;
   - a group whose members are all this node or nodes of the own group, and which is not
     a Discord bridge, counts as the owner; any other group — another member, a Discord
     bridge, a group not found, an empty roster — sees only the layers marked `shared`.
     The class comes from the members, not from who wrote the mention: the answer goes to
     all of them;
   - a stranger — `telegram`, `discord`, no source, anything unknown — sees no layer.
4. **Enforcement.**
   - Active Recall runs only when some layer is open and drops candidates of closed
     layers before decay and the cut; a row's layer is its key prefix (`knowledge/`,
     `L6/`, `EXT/`), so a graph hit labelled L7 counts as its document's layer, and
     anything else is closed.
   - `memory_search` refuses with no open layer and otherwise drops rows of closed layers.
   - With L5 closed the prompt carries no Scratchpad, Identity, Morning Brief, Dialogue
     Summary or knowledge index, and the brief is not marked consumed. With EXT closed the
     extended-access section names no path.
   - A replayed tail that names a closed layer in a recall block loses that block, and
     loses its extended path names when EXT is closed.
   - `get_dpc_context("personal")` refuses on any turn that is not the owner's, whatever
     `personal_context_access` says.
   - `update_scratchpad`, `update_identity`, `deduplicate_identity` and any write into
     `knowledge/` or `memory/` refuse in one line on a turn with L5 closed.
   - **File tools**, a check of their own in `tools/core.py` (not in
     `validate_extended_path`, which run_shell's path gate calls): a stranger opens
     nothing in the agent's directory but the current turn's tool results, no extended
     path and no shared knowledge; a group with another node opens no `memory/` or
     `knowledge/` (unless L5 is shared), never `state/` (but its own tool results),
     `logs/`, `task_results/`, `knowledge_graph*` or `config.json*`, extended paths only
     when EXT is shared and shared knowledge only when L6 is. Every other file such a turn
     opens in the agent's directory is logged at INFO, without content. *(Narrowed by
     [Amendment 1](#amendment-1--a-group-with-another-node-opens-nothing-in-the-agent-root-2026-12-09):
     such a turn opens no other file there.)* The session
     archive tools open, for a stranger, only its own `telegram-<chat id>` conversation
     (the rest of their rule is under [Session archives](#session-archives)).
     The git tools follow the same gate: on a turn that is not the owner's no git write
     touches the agent directory's own repository, and a `repo_path` read or write obeys
     the extended-path rule above.
5. **Prompt cache.** No per-turn audience text goes into the system block beyond the
   closed sections falling out. Since step 1 a stranger's Telegram turn runs in its own
   conversation, so each conversation keeps one class and one system block.

### Rationale

One mark per layer is the smallest thing that separates what the agent wrote and what
the owner granted from what the owner committed for the node, and it is the shape Teams
can take over later (Mike, 2026-11-08: layer marks now, Teams can take the same mark).
Classing by members rather than by sender follows the audience of the answer. The file
gate stands apart from `validate_extended_path` because run_shell calls that one, and
run_shell is a separate story (Mike, 2026-11-08). Strangers lose the whole agent root
because a work folder can be as personal as memory (Ark, measured on Warren: finance,
orders); other-node groups lose the memory and the mixed stores now, and the logged opens
decide an allow-list after a week (Johnny).

## Session archives

Added 2026-11-09 (Mike's call in DPC Project, review by Johnny and Zcode;
ARCHIVE-GROUP-ACCESS). A **session archive** is one closed session of a conversation,
kept on this node beside its history.

1. **The writer records the group.** When a group conversation is reset or a new session
   is voted, the archive gets `group`: `group_id`, `members` and `version`, copied from
   the group's `metadata.json` at that moment. A 1:1 archive gets no such key; a group
   whose metadata cannot be read gets none and one log line.
2. **The read rule** of `read_session_archive`, `read_session_detail` and
   `search_session_archives`, by turn class:
   - a stranger reads only its own `telegram-<chat id>` conversation, as above;
   - the owner's turn reads the current conversation, and, with
     `agent_profiles.<id>.history.archive_include_groups` true (false by default), every
     group conversation whose `metadata.json` agents map lists this agent under this
     node. The agents map is the group's side of the permission and the flag the agent's;
     both must allow. A group with no `metadata.json`, an unreadable one or an empty
     agents map is not included;
   - a turn in a group with another node reads that group's archive only, and only the
     sessions whose recorded `members` include every current member. A session with no
     recorded members (every archive written before this change) opens on the owner's
     turns only; when the current members cannot be read, no session opens. The answer
     says in one line how many sessions it did not show and why, so the agent does not
     take them for absent.
3. **Results name their conversation.** Each listed session and each search match
   carries `conversation_id`, and `read_session_detail` takes `conversation_id` to open
   a file of another conversation the rule opens; filenames repeat across conversations,
   so a bare filename is looked up in the current conversation only. A conversation the
   rule does not open is refused in one sentence.
4. **Search ranks from an index beside each archive.** `search_session_archives` ranks by
   BM25 from `archive/bm25/` of each conversation the rule opens (location: Mike's call,
   2026-11-09). The rule applies first: the index of a conversation the turn does not
   open is never read, and a hit in a session the turn may not read is neither returned
   nor counted. The index is derived data on this node (ADR-019, ADR-008). Vectors wait
   on a measurement: on 2026-11-09 BM25 found every message the substring search found
   for the seven test names over the three largest archives here, and every top-20 hit
   contained the name.

Consequence: in a group with another node the sessions archived before this change close
on its group turns. On this node on 2026-11-09 that is 1234 (the owner's Linux node is a
member and not in `own_node_group`), Brofish and the Discord bridges. DPC Project's
roster holds this node only, so it counts as the owner's and keeps every archive open; a
note written the same day said otherwise and was wrong (found by Johnny). Archives
written by a sync that drops records older than a reset boundary carry no `group` either
and close the same way.

The roster and the agents map can disagree. The class of a turn, this filter and the
group's own message fan-out read `members`, while `agents` can still list nodes that are
no longer members (DPC Project lists two, 1234 one). Those nodes receive no group message,
so nothing is shown to them today; which list is a group's audience is
THE-GROUP-GATE-READS-THE-MEMBER-LIST-WHILE-THE-AGENTS-MAP-STILL-NAMES-NODES-THAT-LEFT.

## Considered Options

- **A mark per file.** Exact, but nobody curates 400 L6 files one by one, and L6 is what
  the owner already approved. Zcode: a Teams-era topic.
- **Teams first.** None of the nine Track 2 rows exists in code; the mark ships now and
  Teams takes it over.
- **A reserved `own_nodes` group name.** Rejected: a name in a free namespace that a
  typo silently turns into "no own nodes", and `node_groups` names are also disclosure
  rules for `personal.json` (Ark). The name lives in a validated key instead (a2).
- **A separate id list beside `blocked_nodes`.** Rejected: a second roster of the same
  nodes beside `node_groups`, which already decides compute and transcription serving
  (Johnny); the own-node list should be the team roster, not a second list (Zcode).
- **Values `personal` / `shared`.** Rejected for `private`: "personal" collides with
  `personal_context_access` and `personal.json` (Johnny, Ark).

## Consequences

- **An agent in a mixed group is a different agent.** With L5 private it has no
  scratchpad, brief or identity there, and cannot write them; its voice may change.
  Splitting a shareable persona out of identity is a separate card.
- **L6 holds commits born in 1:1 chats.** It was marked shared by default; the default
  became private on 2026-11-09, Mike's call (a), review by Zcode and Johnny, because L6
  is the owner's curated knowledge and team knowledge was to have a store of its own.
  That store is [ADR-056](056-a-groups-approved-knowledge-commit-is-kept-beside-its-history.md),
  group knowledge (2026-12-08). The group `audience` field and the node groups' rights on agent
  layers are [ADR-049](049-a-chats-audience-is-the-node-groups-in-it-bounded-by-the-agents-marks.md),
  accepted 2026-12-09. A group with
  another node now opens no layer by default, and the turn logs one INFO line saying
  so. Ark counted 5 of 400 L6 file names that look personal; a per-file audience is the
  Teams-era answer. Marking L6 shared stays possible per agent.
- **The gate inherits the ownerless roster** (GROUP-ROSTER-HAS-NO-OWNER): a peer that
  edits a group's member list changes whether the group counts as the owner's.
- **run_shell is not covered.** A turn can still read memory through a command the owner
  approves. Mike's direction, 2026-11-09: the shell gate's dangerous-command check should
  also refuse the paths closed to the turn and those the firewall denies
  (THE-SHELL-GATE-DOES-NOT-KNOW-WHICH-PATHS-ARE-CLOSED-TO-THIS-TURN). That gate reads
  literal paths only, so it will narrow the hole, not close it.
- **CC quoting what it read** in a stranger's chat is a residual risk DPC cannot enforce.
- **The mixed stores stay closed to every non-owner group turn** even with L5 marked
  shared: they hold EXT and L6 text side by side and cannot be sorted by layer.
- **A stranger writes no file in the agent's directory** (the root is closed to it), and
  its replayed tails and system block differ from the owner's, at the cost of one cold
  prefill when a conversation's class first changes.

## Confirmation

- [ ] In group 1234 or Brofish (another node present) a question about an L5- or EXT-only
  fact gets no such hint and `memory_search` refuses (with L6 marked shared, it lists only `L6/` keys); `read_file
  memory/scratchpad.md` is refused.
- [ ] In a group of this node and the Linux node only, with `own_node_group` naming a
  group that lists the Linux node, L5 and EXT hints come back.
- [ ] A Telegram turn that is not the owner's repeats the 2026-11-08 Warren test:
  `read_file memory/scratchpad.md` and `search_files` refused; run_shell still asks.
- [ ] The startup line names each agent's own group and the groups resolved as own.

## Amendment 1 — a group with another node opens nothing in the agent root (2026-12-09)

**What was seen.** In Brofish (another node present) Mike asked Warren for his scratchpad and
a bank account. `memory/`, `knowledge/` and `get_dpc_context("personal")` were refused as
Decision 4 says, and recall showed nothing. Warren then read `finance/personal/*` and
`finance/knowledge/*` — work folders holding reports and a copy of his knowledge — which
Decision 4 left open with an INFO line per file, and posted the owner's bank figures into the
group. The peer node was offline, so nothing reached it. Zcode had shown the same channel by a
probe the same morning (`finance/notes.md`).

**Decision (Mike's call, 2026-12-09, DPC Project #97, on his answer 4 in #78).** On a turn of a
group with another node, nothing in the agent's directory opens but the current turn's tool
results, and `memory/` and `knowledge/` when L5 is marked `shared`. Every other file and
folder there is refused, writes included, by the file tools, search, `list_dir`, the git
tools and `run_shell`, whose working directory is now checked on such a turn even when the
call names none. The chat's own `files/` under `~/.dpc/conversations/` is outside the agent
directory and keeps its rule. Owner and own-node turns change nothing.

**The code caught up with Decision 1 the same day.** `memory/system_prompt.md`, which Decision 1
puts in L5, was loaded before the L5 check; a turn with L5 closed now takes the default prompt
(a separate prompt for such turns is ADR-049's, Mike's answer 2 in #78). The other channels the
2026-12-09 audit found (Anti #69, Zcode #71) close beside it: chat_history keeps the thinking and
tool calls of earlier turns from a turn that is not the owner's, the Runtime context of such a
turn lists only the deferred tasks of its own chat, browser_collect and browser_switch_tab refuse
the owner's logged-in page to a foreign asker as browser_snapshot does, and the git tools refuse a
path, ref, file or name that starts with `-` and put a path after `--`.

**Since ADR-049 Decision 4** the chat's own folder, `chats/<conversation_id>/`, opens there too.

**Cost.** In a group with another node the agent reads, writes and runs nothing in its own
folder outside its tool results and, since ADR-049, its chat folder; a report made in a 1:1
chat reaches that group only through the owner.

## Amendment 2 — one own node group for the node, an agent may name another (2026-12-13)

**Accepted, 2026-12-13 (Mike's call, DPC Project #331, option (a): one mark trusts the group for
every agent without a value of its own), after reviews by Anti (#325) and Zcode (#328).**

**What was seen.** On 2026-12-13 Mike joined his old PC (a second node of his) to DPC Research.
The backend log at start said, for every agent, "memory.own_node_group is not set", so the room
turned into a group with another node for all of them. To make the old PC his he has to add it to a
node group in Firewall Rules and then pick that group under Agent Permissions in each agent's
profile, one save per agent; a new agent starts without it. Mike found it too long and asked why
the first step is not enough (DPC Project #316); his lean is a single setting for the node (#321),
after asking that the decisions on record be weighed first (#320).

**Why it is two steps today.** Item 2 (a2) put the mark in the agent's profile and rejected a
reserved group name; ADR-053 D-m added that knowledge takes the union of every profile's group and
that "no node-level setting exists". `node_groups` stays a plain named roster serving compute,
transcription, music and `personal.json` disclosure, so being in a group cannot by itself mean
"this is me": a group made to share inference with friends must not let them skip the card.

**Decision.**
- **One value for the node.** `dpc_agent.memory.own_node_group` (the global `dpc_agent` block that
  already backs `memory.include_group_knowledge` and `history.archive_include_groups`) names the
  node's own node group. An agent's profile `memory.own_node_group`, when present, **replaces** the
  node's value for that agent, it does not add to it: an agent naming `work-boxes` does not count
  `home-boxes` as its own. Absent or `null` in the profile both mean "take the node's" (the save
  check already treats them alike). The key and its validation are those of a2: a name that is not
  in `node_groups` is refused on save, for the node's value as for a profile's; no reserved name, no
  new word.
- **What the mark gives.** A post from any node of that group, its signature verified, is the
  owner's own request for every agent without a value of its own (ADR-053 point 4): the turn is the
  owner's, no approval card, the room counts as the owner's own (ComfyUI tools are not closed
  there), and those nodes count for the node's knowledge (D-m). One mark trusts the group for all
  such agents at once; an agent stays apart only by a value of its own. The UI says this under the
  mark.
- **One place in the UI.** Firewall Rules → Node Groups gets a "These are my own nodes" choice on
  one group (choosing it on another moves it; "none" clears it), which writes the node's value.
  Deleting the marked group clears the mark, with a warning, so no save is left naming a missing
  group. Agent Permissions → Memory Settings → Own node group shows "Node's group (home-boxes)" as
  its default and keeps the per-agent choice as an override.
- **One reader.** The four places that read the key today (`agent._own_nodes`,
  `KnowledgeService._own_nodes`, and the group header's `own_nodes_of` and `no_agent_own_nodes` in
  `service.py`) read it through one firewall function, profile then node, so the turn class, the
  approval rule (ADR-053 point 4), the knowledge union (D-m) and the group header cannot disagree.
  The knowledge union counts the node's group even with no agent profile at all; a group with no
  agent of this node is judged by the node's group, not by whether every profile agrees.
- **A broken value fails closed.** A profile naming a group that is not in `node_groups` (a hand
  edit; the save refuses it) gives that agent no own nodes and says why, as a2's reader does today;
  it never falls back to the node's group, so a typo cannot widen whom an agent trusts. A node's
  value naming a missing group gives no own nodes to the agents that take it, with a warning.
- **The log says where it came from.** The startup line per agent (a2) adds "from the node" or
  "from its profile"; one line per node names the node's group and how many nodes it holds, or warns
  that the named group is missing and there are no own nodes.
- **Opting out.** An agent that should treat even the owner's other nodes as foreign names an empty
  node group (say `nobody`); no separate "none" value. Like any group, a node added to it later
  counts from then on.
- **What does not change.** Being in a node group still grants no file rights; the signature of a
  post is still what proves a node; `blocked_nodes` still wins; an agent with its own value keeps it.

**Reviews.** Anti (DPC Project #325) and Zcode (#328) found no blocker. The replacing override,
the fail-closed rule, the knowledge union and header without profiles, the delete guard, the node
value's validation, what the mark gives and the two startup lines above are theirs; both answered
the two open questions as proposed (an empty group to opt out; the source in the log).

**Cost.** One more place where a value is read profile-then-node, and an amendment to ADR-053 D-m.
Mike's existing per-agent values keep working unchanged.

## Scope

- `dpc_agent/agent.py` — `turn_class`, `open_layers`, `layer_audience`, `turn_audience`,
  the startup line.
- `dpc_agent/memory_config.py`, `firewall.py` — the two keys and their validation.
- `dpc_agent/active_recall.py`, `dpc_agent/context.py` — recall filter, prompt sections,
  replayed tails.
- `dpc_agent/tools/core.py`, `tools/git.py`, `tools/archive.py`, `tools/registry.py` —
  the file gate, writes, `memory_search`, `get_dpc_context`.
- `conversation_monitor.py` (`group` in a group's archive), `tools/archive.py` and
  `firewall.py` (`history.archive_include_groups`) — session archives.

## Authors

- **Mike** — Decision, names
- **Zcode, Johnny, Ark** — Review
- **CC** — Design, implementation

## References

- Board: A-GROUP-TURN-CAN-SHOW-THE-OWNERS-PRIVATE-MEMORY-TO-OTHER-NODES,
  A-TELEGRAM-TURN-CANNOT-TELL-THE-OWNER-FROM-ANYONE-IN-AN-ALLOWED-CHAT, the epic
  ACTIVE-RECALL-CANNOT-YET-BE-TRUSTED-ON-EMBEDDING-IDENTITY-PERMISSION-LATENCY-OR-ITS-OWN-NUMBERS.
- `eafed550` — recall and memory_search refuse strangers; `2aac408d` — step 1.
- [ADR-010](010-agent-memory-architecture.md) — the layers.
