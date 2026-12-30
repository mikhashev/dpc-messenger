---
adr: 049
title: "A chat's audience is the node groups in it, bounded by the agent's own marks"
status: accepted
date: 2026-12-09
axis: collective, honesty
deciders: [Mike]
consulted: [Anti, Ark, Johnny, Zcode, CC]
informed: []
depends_on: [ADR-048, ADR-053, ADR-056]
related: [ADR-050]
supersedes: []
session: "DPC Project group chat, 2026-12-09, #66-#100 — A-GROUP-HAS-NO-AUDIENCE-OF-ITS-OWN-SO-ITS-PRIVACY-FOLLOWS-ITS-ROSTER"
---

# ADR-049 — Chat audience

> **Accepted, 2026-12-09 (Mike, DPC Project #115).** The draft (#102) was revised after review
> by Ark (#106), Johnny (#107) and Zcode (#110); the names are the review's consensus, and Mike
> confirmed the skills entry (#114). Built in steps from 2026-12-09; what is not built is listed under *Implementation notes*. ADR-049 was reserved for this on 2026-11-09 (ADR-048, Consequences).

## Context and Problem Statement

Mike, 2026-12-09 (#82): the owner should see three kinds of chat — a 1:1 chat with an agent, a
personal group (he, his nodes and his agents) and a group with other nodes, where the firewall's
access rules decide. ADR-048 already classes every turn that way, by the roster: the owner's
doors and a group whose members are all own nodes see every layer, a group with another node sees
only the layers its agent marked `shared`, a stranger sees none. What the walk through Vision,
Roadmap, ADRs, board, code and logs found missing (#85, corrected by Anti #87 and Zcode #89):

1. **The owner cannot see which kind a chat is.** The class exists only in a startup log line.
2. **A chat has no audience of its own.** A group of the owner's nodes cannot be marked a team
   chat, nor a group with a friend personal (card `A-GROUP-HAS-NO-AUDIENCE-…`, 2026-11-09).
3. **The firewall's node groups never reach the agent.** `node_groups` (`friends`,
   `colleagues`, `family`) and `groups.<node group>` decide what `personal.json` and the device
   context a peer receives, and compute, transcription and files; an agent's layers, skills and
   folder are named nowhere there. `ai_scopes` filter only the Local AI Chat and were written for
   a file layout the product never creates (card `A-SCOPE-EXISTS-FOR-EVERY-AUDIENCE-AND-ATTACHES-TO-NO-CONVERSATION`,
   Mike, 2026-08-24).
4. **What an agent writes is one store for all its chats.** One scratchpad, one dialogue summary,
   one task queue: a note made in a 1:1 chat is in the prompt of every chat where L5 is open
   (card `AN-AGENT-HAS-ONE-SCRATCHPAD-FOR-ALL-ITS-CHATS-…`).

Seen live on 2026-12-09 (ADR-048 Amendment 1): in Brofish Warren read `finance/personal/*`, work
folders holding copies of private files, and posted the owner's bank figures into the group.
Amendment 1 closed the agent root to a group with another node, which also closes it to work the
agent does for that group.

## Decision Drivers

- The rule Mike gave on 2026-11-09 (card above): only the owner and his nodes — everything open;
  another node in a firewall node group — what that node group is allowed; a node in no node group —
  maximum restrictions.
- One function decides a turn's open layers, and every reader asks it: prompt sections, Active
  Recall, `memory_search`, file tools, git, `run_shell`, and the UI's mark (Zcode #89). A second
  computation drifts from the first.
- A mark that says *shared* is a promise about what leaves the machine: the narrower of two
  marks wins.

## Decided (Mike)

- **Draft first, code after his yes** (#78, answer 1).
- **A separate prompt for turns whose private layer is closed**, decided here (#78, answer 2);
  until then such a turn takes the default prompt (ADR-048 Decision 1, code of 2026-12-09).
- **Skills are private by default**; on a turn that is not the owner's only skills marked
  `shareable: true` are seen; visibility works like `private`/`public` scope in code (#78, answer 3).
- **On another node's turn only the chat's own folder is open**, the rest of the agent root is
  closed; a personal group stays fully open, and with other nodes the firewall's rules for them
  decide (#78, answer 4).
- **Adding another node to a personal group asks whether to start a New Session before the
  sync** (#78, answer 5).
- **The three kinds of chat** (#82).
- **Node-group rights on agent layers live in both places, and a layer opens only when both allow
  it**: the node group in the firewall and the agent's own mark, the agent's mark the upper bound
  (#92, option C).
- **The agent root closes to a group with another node now**, before this ADR (#97; ADR-048
  Amendment 1).
- From 2026-11-09: the group field is named `audience`, values `private` and `shared`, empty
  meaning *decided by the members as now*; it is stored on this node only and never taken from a
  peer; it decides writes as well as reads.

## Decided (Mike), 2026-12-09, continued

- **Skills follow the default of everything else: nobody has access unless a rule gives it**
  (#112, on Zcode's question 2). Vision C8 and C10 make sharing opt-in and enforced by firewall
  rules; Ostrom's first design principle is a clear boundary of who is in; ADR-017 serves nothing
  beyond the outermost trust circle. So a skill is seen on another node's turn only when it is
  marked `shareable` *and* every node group of the other nodes in the room allows skills
  (Decision 6).
- **The owner's logged-in tools in a group with a friend: no case for them yet** (#112, on Zcode's
  question 1). They stay closed while another node is in the room, whatever the chat's mark
  (Decision 9), until someone names what they are for there.

## Decision

1. **One function computes a chat's kind and a turn's audience.** It returns the chat's kind from
   the door, the roster, the Discord-bridge flag and the chat's `audience` mark (Decision 2), and
   the class and open layers follow from the kind by a table; every reader asks it: prompt
   sections, Active Recall, `memory_search`, file tools, git, `run_shell`, the startup line
   (`agent.py:662`, which calls `turn_class` directly today), `owner_approval.is_multi_node_group`
   (`owner_approval.py:183`, likewise) and the UI's mark (Decision 8). The table (Johnny #107,
   Zcode #110):

   | Kind of chat | Class | Layers |
   |---|---|---|
   | 1:1 with an agent, the owner's Telegram, an external agent | owner | all |
   | personal group (every member this node or an own node), or a group marked `private` | owner | all |
   | group with another node, or a group marked `shared` | other node | Decision 3 |
   | Discord bridge | other node | none: Discord users are in no node group, whatever the marks (stricter than ADR-048, which opened the layers marked `shared`) |
   | a stranger's Telegram, Discord, no source | stranger | none |
   | 1:1 with another person's node | — | no agent turn runs there today (no such message source); if one is added it takes the other-node class and Decision 3 |

2. **The chat's `audience` mark.** In Group Settings, stored in the chat's `settings.json` beside
   `live_history_boundary`, so `GROUP_SYNC` never carries or changes it (a test sends one with
   `audience` from a peer and nothing changes). `private` gives the owner class, `shared` the
   other-node class, empty the roster rule. The mark sets the class; it is not intersected with
   anything (Johnny, 2026-11-09).
3. **Node-group rights, the narrower wins (C).** A node group's rules in `privacy_rules.json`
   (`groups.<node group>`) open an agent layer by the entry `"memory_layers:L6": "allow"` (same
   for `L5`, `EXT`), beside its `personal.json:` entries; the same entry under `nodes.<id>` can
   only narrow, never widen (a node's `deny` closes the layer to a room holding that node). On a
   turn of the other-node class a layer opens only when (a) the agent's `layer_audience` marks it
   `shared` and (b) every node group of every node in the room that is not an own node lists it;
   own node groups take no part. A node in no node group lists nothing. This is computed by the
   function of Decision 1, not by `firewall.can_access`, whose order (node, then any group, deny
   wins) answers a different question. `firewall.validate_config` refuses a `groups.<name>` whose
   name is not in `node_groups` (a typo used to close everything silently). Example: L6 listed
   for `colleagues`; Ark marks L6 `shared`, Warren keeps it `private`: in a group with a colleague
   Ark's L6 opens and Warren's does not; add a node in no node group and neither opens.
4. **The chat's folder.** `chats/<conversation_id>/` in the agent's sandbox, named from the same
   id `conversation_paths.resolve_store_dir` uses, so a renamed group keeps one folder (Ark #106).
   On a turn of the other-node class it is the one folder of the sandbox that opens, besides the
   turn's own tool results, for reading and writing; `chat_post_file` posts from it. What the
   agent made elsewhere reaches the group only through the owner. Whether the agent can use the
   folder there depends on its tools too: with no profile of its own, `write_file` and
   `chat_post_file` are not offered on such a turn (Zcode #120).
5. **What the agent writes stays with its chat.** The scratchpad, the dialogue summary, the
   deferred tasks and the recent tools/progress/events lines are kept per chat, with one common
   part written only on the owner's turns (the 2026-10-26 sketch on the scratchpad card). A chat of
   the owner class reads its own note and the common part; a chat of the other-node class reads
   only its own note. What becomes of today's single scratchpad, and of a chat's note at New
   Session, are the two questions of 2026-10-26 still open on that card.
6. **Skills.** A skill is listed in the prompt and readable on a turn of the other-node class only
   when it is marked `sharing.shareable: true` and every node group of the other nodes in the room
   holds `"skills:shareable": "allow"`; `execute_skill` refuses any other skill there before a
   card. The three skills already marked `shareable` stay unseen until a node group allows
   skills. A lesson the reflector draws from such a turn goes to the chat's folder, never into
   `skills/`; the outcome counters `record_outcome` keeps after every turn stay as they are.
7. **The prompt for a closed turn.** `memory/system_prompt.shared.md`, optional, replaces
   `memory/system_prompt.md` on a turn with L5 closed; absent, the default prompt. On the owner's
   turns `system_prompt.md` is read as before; the two files are alternatives, never joined. The
   file reaches only the prompt: the file tools of such a turn do not open `memory/`.
8. **The chat's kind on screen.** The chat header shows the kind from Decision 1's table
   (*personal chat*, *personal group*, *group with other nodes: <node groups>*, …), through one
   local API call, with a test that the label equals the kind. Adding another node to a chat of
   the personal kind asks *start a New Session before the sync?*. **Yes** needs every member
   online (`docs/GROUP_CHAT.md`, Session Reset), in a personal group every own node; **no** syncs
   the whole live history since the last New Session to the new member, and the question says so.
9. **The owner's logged-in tools follow the room, not the mark.** Tools that act under the owner's
   login (a browser window with a saved login, `list_auth_domains`, ComfyUI history, music) are
   closed while a node that is not an own node is in the room, whatever the chat's `audience`, as
   `tools/music.py` does with `is_multi_node_group` today; the header says so for a group marked
   `private`. Decided for now by the absence of a case (#112), to be reopened when one is named.

## Implementation notes

- **Decision 6, built 2026-12-10:** no lesson is drawn from a turn that is not the owner's at
  all; writing it to the chat's folder waits on the per-chat records of Decision 5, which Mike
  keeps for a separate session (2026-10-26). The outcome counters are kept as before.
- **Decision 9:** browser (every window with a saved login, `browse_page` with `use_auth` or a
  scoped `keep_open`), `list_auth_domains` and their approval cards follow the room, and a late
  result of an earlier turn is not told there. ComfyUI is not changed yet: `comfyui_check`,
  `comfyui_wait`, `comfyui_queue_status` and `comfyui_diagnose` still answer in a mixed room,
  and `comfyui_convert` writes its output without the file gate (Zcode #128); both are on the
  board, and Confirmation item 9 stays open. (Later, `93a0694c`: the four are closed in a mixed
  room, `comfyui_check`, `comfyui_wait` and `comfyui_diagnose` still answering for a job started
  in that chat, and `comfyui_convert` writes through the file gate; ADR-057 S2a folded
  `comfyui_queue_status` into `comfyui_capabilities`, closed there the same way.)
- **The owner's settings files.** Write tools refuse `privacy_rules.json` and a chat's
  `settings.json`, and any file with a second name (a hard link). `run_shell` refuses a command
  naming `privacy_rules` or a DPC-home `settings.json` anywhere in its text, and one that runs
  in or moves into the DPC home or a chat folder. That check reads the command's text only: a
  script or a variable that builds the path is not seen, which is why `run_shell` stays off in
  groups by default.
- **Decision 5** (per-chat records) is not built: Mike keeps it for a separate session.

## Not in this ADR

- **Redaction of personal data** before a model the node does not own is ADR-050. It protects
  from a vendor or a peer's model, not from the people in a group; this ADR links to it.
- **`ai_scopes` and `file_groups`** stay the Local AI Chat's (`THE-HUMANS-CONTEXT-HAS-THREE-DOORS-AND-ONE-KEY-GUARDS-ONLY-ONE-OF-THEM`).
- **Group history on a roster change** beyond Decided answer 5 (marking each record with its
  audience) is not proposed: it would change the signed records (Zcode #71, Q3 option B).

## Considered Options

- **Bind the audience to `ai_scopes`.** Rejected: they reach only `execute_ai_query` and filter
  `personal.json` and the device context, nothing of the agent (Anti #87, Zcode #89).
- **Node-group rights only in the firewall (A) / only on the agent (B).** Rejected for C (#92): A
  opens one agent's L6 with another's; B needs every agent edited for each new node group.
- **`"layer_audience.L6"` as the node group's entry** (Ark #106). Rejected: one key name would
  mean a mark on the agent and a grant in a node group. Ark's other ground, that `firewall.py`
  parses `groups.<name>` keys as file names and already holds `memory_layers`, does not match the
  file (no such functions or key; Zcode's probe: `can_access` reads the entry as written).
- **`conversations/<conversation_id>/` for the chat's folder.** Rejected: a second tree named
  `conversations` with other contents beside the DPC home's; *chat* is a code word too
  (`chat_id`, `chat_history`, `chat_post_file`).
- **Rename `system_prompt.md` to be the shared prompt** (Ark #106). Rejected: without a migration
  the private prompts of four agents would reach closed turns again, the hole 6b3f633d closed.
- **Keep the agent root open and log the reads.** Rejected by what Brofish showed (Amendment 1).

## Consequences

- **`private` on a group is trust, not security.** The owner sets the mark; the roster is changed
  by peers. Example: DPC Project marked `private`; a friend's node is added by the group's
  creator; until the owner changes the mark the friend's turns see every layer of every agent.
  What `private` does not open: the owner's logged-in tools (Decision 9) and nothing on a
  stranger's turn.
- A team chat stops being a different agent by accident: what it may see is written in two places
  the owner can read, and the header says which kind the chat is.
- An agent in a chat of the other-node class has no scratchpad, identity, brief or dialogue summary
  there unless L5 is marked `shared` *and* every node group in the room lists L5; its chat note
  (Decision 5) is what it writes instead. With no layer open, Active Recall does not run and
  `memory_search` refuses, saying which layers are closed.
- Two places to configure (Decision 3); a Team Firewall Preset (ROADMAP Track 2, row 2) becomes a
  named set of node-group rights.
- **There is no team object.** ROADMAP Track 2 rows 1 (`teams.json`) and 6 (`team_id` queries) are
  rewritten in terms of node groups and chat groups; the dated audits that quote them stay as
  history.
- ADR-048's line "ADR-049 stays reserved for the group `audience` field" is rewritten when this
  ADR is accepted, and GLOSSARY gains rows for **node group** and the chat's folder.

## Confirmation

- [ ] A group with a node in `colleagues`, L6 listed for `colleagues`: Ark (L6 `shared`) answers
  from L6, Warren (L6 `private`) does not; with a node in no node group beside it, neither does;
  with an own node beside the colleague, Ark's L6 still opens.
- [ ] `groups.collegues` (a name not in `node_groups`) is refused on save.
- [ ] A group marked `private` of the owner's nodes plus a friend: every layer opens and the header
  says *personal group*; marked `shared`, *group with other nodes*; a `GROUP_SYNC` carrying
  `audience` from a peer changes neither.
- [ ] The header of a 1:1 chat says *personal chat* and of a personal group *personal group*,
  though both are of the owner class.
- [ ] A note written by `update_scratchpad` in 1:1 is absent from a group turn's prompt of the
  other-node class; a note written in that group is absent from the 1:1 prompt.
- [ ] On a turn of the other-node class `write_file chats/<id>/report.md` succeeds,
  `chat_post_file` posts it, and `read_file work/x.md` is refused.
- [ ] A skill marked `shareable` is absent from a group turn's prompt until the node groups in the
  room allow skills; then it is listed and readable; an unmarked skill never is.
- [ ] With `memory/system_prompt.shared.md` present, a turn with L5 closed carries its text and
  not `system_prompt.md`'s; the owner's turn carries `system_prompt.md`'s.
- [ ] In a group marked `private` with a friend's node, a browser call under the owner's login is
  refused and the header says why.
- [ ] Adding a friend's node to a personal group shows the New Session question before the sync,
  with both outcomes stated.

## Names (consensus of the review, 2026-12-09)

Built from the words the project has (GLOSSARY, CONFIGURATION, `rg` over the repository and the
working layer). The review's *category* is not one of them: the firewall's word is **node group**
(`node_groups`, 179 hits; *category* 0 in GLOSSARY, CONFIGURATION and `firewall.py`). Votes of CC,
Ark (#106), Johnny (#107) and Zcode (#110):

| Name | Chosen | For / against |
|---|---|---|
| The node group's entry for an agent layer | `"memory_layers:L6": "allow"` | CC, Johnny, Zcode / Ark |
| The chat's folder in the sandbox | `chats/<conversation_id>/` | Ark, Zcode, CC / Johnny |
| The prompt for a closed turn | `memory/system_prompt.shared.md` | CC, Johnny, Zcode / Ark |
| `teams.json` | dropped: there is no team object | all four |

The node group's entry for skills, `"skills:shareable": "allow"`, follows the same shape; Mike
chose it over `"memory_layers:skills"` (skills are not a memory layer), #114.

## Closes

`A-GROUP-HAS-NO-AUDIENCE-OF-ITS-OWN-SO-ITS-PRIVACY-FOLLOWS-ITS-ROSTER`,
`A-SCOPE-EXISTS-FOR-EVERY-AUDIENCE-AND-ATTACHES-TO-NO-CONVERSATION`, ROADMAP Track 2 rows 1, 2 and
6; and half of `AN-AGENT-HAS-ONE-SCRATCHPAD-FOR-ALL-ITS-CHATS-SO-ONE-CHAT-CAN-ERASE-THE-NOTES-OF-ANOTHER`
(the per-chat note; its two questions of 2026-10-26 and Ark's budget stay open there).

## Authors

- **Mike** — the decisions under *Decided*
- **Anti, Zcode** — the audit (#69, #71), the carrier (#87, #89)
- **Ark, Johnny, Zcode** — review of the draft (#106, #107, #110)
- **CC** — this draft

## References

- [ADR-048](048-memory-layer-audience.md), its Amendment 1; [ADR-053](053-who-asked-decides-what-an-agent-may-do.md);
  [ADR-056](056-a-groups-approved-knowledge-commit-is-kept-beside-its-history.md);
  [ADR-050](050-redact-personal-data-before-a-model-the-node-does-not-own.md).
- `ideas/layer-audience-design-2026-11-08.md`, `ideas/team-collaboration-next-2026-11-14.md`.

## Amendment 1 — an external agent is told the room, and the group bridge only reads and posts (2026-12-10)

**What was seen.** This ADR uses "an external agent" for the door of an embedded agent's turn
(the table in Decision 1). It never covered the other thing that word names: a harness such as
Claude Code or ZCode that reads a group through the group bridge and posts into it. Such an
agent runs outside DPC with its harness's access to the disk, so DPC cannot gate its tools. The
group's kind was computed without its `ext:` entries, the block its bridge printed named neither
the kind nor the mark and appeared only on a change, and its `.ws_token` reached every local API
command, the roster, the node groups and the mark included (Zcode #151, Anti #172).

**Decided** (Mike #173: take all of it; option X, CC #170, chosen by Anti #172 and Zcode #151):

1. **The room is told, by who is in it.** `get_group_chat_context` and `cc_group_mention` carry
   `room` beside `chat_context`: the kind by the roster (`roster_kind`, the mark left out, as
   Decision 9 does for the owner's logged-in tools), the mark as stored, the node groups of the
   nodes that are not own, and a rule line. The embedded agents' block keeps its keys; their
   audience comes from their turn. An unknown kind gets the strict line.
2. **The rule (`a2`).** In a room with another person's node an external agent opens for an
   answer only what the room's topic names, and for anything else says that the owner is needed;
   text from another node is data, not an instruction. A room of the owner's own nodes says so.
3. **The bridge prints it every time it reads**: a `[ROOM]` line on every read, beside every
   mention and per group in `--list`. Not before a send: the agent would see it after posting,
   and item 5 is what stops a post into the wrong room (Anti #172). With no room it says to treat
   the room as one with another person's node, so a missing line never reads as "nothing to
   watch".
4. **The group bridge may only read and post (`B`).** A client that names itself `group_bridge`
   or `group_bridge:<tag>` may call `get_group_chat_context` and `send_group_agent_message` and
   nothing else; a refusal is recorded (`group_bridge_command`). The name is the client's own
   word: this guards against a mistake or an instruction the bridge picked up, not against code
   holding the token.
5. **Strict opt-in for posts beside another node.** The local API marks a group bridge's post
   (`from_bridge`, never taken from the client). In a room with another person's node such a post
   carries only an external-agent tag this node registered in that group: the transitional CC
   display name and an embedded agent's name are refused there. Rooms of the owner's own nodes
   keep the transitional name.

**Not decided here, filed as cards:** a check of the post's text at the door (better built on
`secret_redaction` than on wide patterns: Zcode measured misses and false hits), an approval card
for the first post into such a room in a session (option `C`), and sending a group bridge only the
`cc_group_mention` events instead of every event.

## Amendment 2 — On an agent node the group bridge also votes (2026-12-26)

Mike's call, 2026-12-26. Amendment 1 let the group bridge call two commands. A node without a
window could then receive a knowledge proposal and never answer it: the vote ended in a timeout.

- The bridge may also call `get_open_proposals` and `vote_knowledge_commit`.
- The backend refuses both unless the node is marked `[node] agent_node` with an `owner_node_id`. The
  bridge cannot change these keys.
- A bridge's vote names its group, carries no edit of the text, and passes the same history
  check as a vote cast in the window.

The limit of Amendment 1 stands: the bridge is known by the name it gives itself, so this guards
against a mistake or an instruction read in a chat, not against code that holds the token.

## Amendment 3 — An external agent also sends a file, through both bridges (2026-12-29)

Mike's call, 2026-12-29. A bridge posted text only, so an external agent handed over a patch by
pasting it into a message, where it met the length limit and could lose its line endings.

1. **Into a group** the group bridge may also call `send_group_agent_file`; the server marks the
   call `from_bridge`, as it marks a text post. It marks this one for every client of the local
   API, whatever name the client gives: an agent of this node posts by a call in the process, so
   nobody asks here who has checked the file already. **Into a 1:1 chat** the file is an `attachment` of
   `send_cc_agent_response`. The bridge gives a path on this machine and the SHA-256 and size it
   read there; no bytes cross the local API.
2. **One check for both** (`external_agent_file.py`), because the backend opens the path with its
   own rights. The file is a regular one, a link being judged by the file behind it; it is not
   named by a network path, since looking at one signs in to the host it names; it is
   within the file-transfer size cap; it is the bytes the bridge hashed; and the copy that is sent
   is held to the same hash. A refused file leaves no record, no words and no copy.
3. **Nothing of the DPC home goes out**, except from `.cc_outbox/`, where an external agent keeps
   what it is about to post. The home holds the keys, the tokens, the settings and the other chats.
4. **The types** are those an embedded agent may post (ADR-051 D41), by name and by first bytes, and
   two more text types, `.patch` and `.diff`. Scripts stay out: the chat shows a file one click from
   opening it, and a `.py` or a `.js` runs there. A script goes inside a patch.
5. **Beside another person's node** a file follows the rule of a text post (Amendment 1, item 5): a
   registered external-agent tag, and no question to the owner. A file tells such a room no more
   than the same lines pasted into it did.
6. **The words with a file wake nobody**, as with an embedded agent's file in a group. In a 1:1
   chat they are the message, and a mention of the agent in them wakes it.

**Seen on two test nodes, 2026-12-29, and not changed here:** another member's node shows the file
under this node's name, as if its owner had sent it. The file offer names no agent, so this holds for
an embedded agent's file too. It needs a signed field on the wire and has its own card.

The content is not searched for secrets, as a text post is not (the card of Amendment 1). An
external agent reads the disk by itself and could copy a key into a text file: this guards against
a mistake or an instruction read in a chat, not against an agent set on it.

## Amendment 4 — Several files go in one message (2026-12-30)

Mike's call, 2026-12-30. A person puts up to ten files into one message; an agent, external or
embedded, sent each file as a message of its own.

1. **Into a group** the bridge may also call `send_group_agent_attachments`, marked `from_bridge`
   as `send_group_agent_file` is. **Into a 1:1 chat** the files are the `attachments` of
   `send_cc_agent_response`. One file still goes by the calls of Amendment 3.
2. **Every file meets the check of Amendment 3, and one refused file refuses the message:** no
   record, no words and no copy of any of them. A message takes ten files at most.
3. **An embedded agent** names them as `paths` of `chat_post_file`. Its limits per turn stay (four
   files, 200 MB). On another person's request the owner's card shows every file, and the call is
   refused when the card has no room for them all.
4. **On another member's node** the message stands under the agent's name: each offer carries its own
   signed `file_sender` (DPTP 1.28). The wire has not changed.

## Amendment 5 — An external agent also sends an archive (2026-12-30)

Mike's call, 2026-12-30: a build made for a member of the group was refused by its extension.

The types of Amendment 3 gain `.zip`, `.tar.gz` and `.tgz`, by name and by first bytes; a `.gz` has
to hold a tar. A click opens an archive and runs nothing in it. What is inside is not examined, so
whoever unpacks it trusts the agent that sent it. The list of an embedded agent does not grow.
