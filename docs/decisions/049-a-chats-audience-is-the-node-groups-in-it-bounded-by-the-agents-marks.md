---
adr: 049
title: "A chat's audience is the node groups in it, bounded by the agent's own marks"
status: proposed
date: 2026-12-09
axis: collective, honesty
deciders: [Mike]
consulted: [Anti, Zcode, CC]
informed: []
depends_on: [ADR-048, ADR-053, ADR-056]
related: [ADR-050]
supersedes: []
session: "DPC Project group chat, 2026-12-09, #66-#100 — A-GROUP-HAS-NO-AUDIENCE-OF-ITS-OWN-SO-ITS-PRIVACY-FOLLOWS-ITS-ROSTER"
---

# ADR-049 — Chat audience

> **Proposed, 2026-12-09.** Mike asked for this draft before any code (#78, answer 1). What is
> under *Decided* is his; everything under *Proposed* is a design for review by Anti and
> Zcode, and four names in it are questions to Mike (*Open questions*). Nothing here is
> built. ADR-049 was reserved for this on 2026-11-09 (ADR-048, Consequences).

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

## Decision (proposed)

1. **One function computes a turn's audience.** `agent.turn_audience` returns the class and the
   open layers from, in order: the chat's `audience` mark (Decision 2), then the roster and the
   firewall node groups (Decision 3). Every reader listed under *Decision Drivers* already reads
   its result; nothing else computes layers.
2. **The chat's `audience` mark.** In Group Settings, beside the reasoning effort, stored in the
   group's local settings. `private` gives the owner class (every layer, as a 1:1 chat);
   `shared` gives the other-node class, its layers by Decision 3; empty keeps the roster rule.
   It is not an intersection: the mark sets the class (Johnny, 2026-11-09). The ADR says plainly
   that `private` on a group is trust, not security: it opens L5 to a chat whose roster a peer
   can change.
3. **Node-group rights, the narrower wins (C).** `groups.<node group>` in `privacy_rules.json` gains
   entries naming agent layers beside its `personal.json:` patterns (the entry's spelling is open
   question 1). On a turn of a group with another node a layer opens only when (a) the agent's
   `layer_audience` marks it `shared` and (b) every node group of every other node in the room
   lists it. A node in no node group lists nothing, so its presence opens nothing. Example: L6
   listed for `colleagues`; Ark marks L6 `shared`, Warren keeps it `private`: in a group with a
   colleague Ark's L6 opens and Warren's does not.
4. **The chat's own folder.** Each chat gets a folder in the agent's directory (open question 2
   names it). On a turn of a group with another node it is the one folder of the agent root that
   opens, for reading and writing; what the agent makes for that group stays there, and what it
   made elsewhere reaches the group only through the owner. Until this lands, ADR-048 Amendment 1
   leaves such a turn only its own tool results.
5. **What the agent writes stays with its chat.** The scratchpad, the dialogue summary, the
   deferred tasks and the recent tools/progress/events lines are kept per chat, with one shared
   part the agent may write only on the owner's turns (the 2026-10-26 sketch on the scratchpad
   card: a note per chat and a common part). A personal chat reads its own note and the common
   part; a group with another node reads only its own note.
6. **Skills.** A skill with `sharing.shareable: true` is listed in the prompt and readable on a
   turn that is not the owner's; any other skill is neither listed nor opened there, and
   `execute_skill` refuses it before any card. The reflector writes a lesson from a group turn
   into that group's chat folder, never into `skills/`.
7. **The prompt for a closed turn.** An optional second prompt file in `memory/` (open question 3
   names it) is used on a turn with L5 closed; absent, the default prompt.
8. **The chat's kind on screen.** The chat header shows *personal chat*, *personal group* or
   *group with other nodes: <node groups>*, computed by Decision 1's function through one local
   API call, with a test that the label equals the class. Adding another node to a group whose
   class is personal asks *start a New Session before the sync?*; the label changes when the
   roster does.
9. **The room decides the owner's logged-in tools too.** On a turn of a group with another node,
   tools that act under the owner's login (browser with a saved login, `list_auth_domains`,
   ComfyUI history) refuse whoever asked, as `tools/music.py` does with `is_multi_node_group`; the
   card (ADR-053) stays for what a foreign asker may still do.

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
- **Keep the agent root open and log the reads.** Rejected by what Brofish showed (Amendment 1).

## Consequences

- A team chat stops being a different agent by accident: what it may see is written in two
  places the owner can read, and the header says which kind the chat is.
- An agent in a group with other nodes still has no scratchpad, identity or brief there unless
  L5 is marked `shared` *and* every node group in the room lists L5; its own chat note (Decision 5)
  is what it writes instead.
- Two places to configure (Decision 3); a Team Firewall Preset (ROADMAP Track 2, row 2) becomes a
  named set of node-group rights.
- `teams.json` (ROADMAP Track 2, row 1) would be a third object beside node groups and chat groups; open
  question 4.

## Confirmation

- [ ] A group with a node in `colleagues`, L6 listed for `colleagues`: Ark (L6 `shared`) answers
  from L6, Warren (L6 `private`) does not; with a node in no node group beside it, neither does.
- [ ] A group marked `private` of the owner's nodes plus a friend: every layer opens and the
  header says *personal group*; marked `shared`, the header says *group with other nodes*.
- [ ] A note written by `update_scratchpad` in 1:1 is absent from a group turn's prompt; a note
  written in the group is absent from the 1:1 prompt.
- [ ] A skill without `shareable: true` is absent from a group turn's prompt and `read_file`
  refuses it; with the mark it is listed.
- [ ] Adding a friend's node to a personal group shows the New Session question before the sync.

## Open questions (to Mike, each with an example)

Built from the words the project has (GLOSSARY, CONFIGURATION, `rg` over the repository and the
working layer, 2026-12-09). The review's *category* is not one of them: the firewall's word is
**node group** (`node_groups`, 179 hits; *category* 0 in GLOSSARY, CONFIGURATION and
`firewall.py`), so this text uses it, and a GLOSSARY row for it lands with this ADR.

1. **The rule that opens an agent layer to a node group.** Today a node group's rules are
   `"<file>:<path>": "allow"` (`"personal.json:profile.name": "allow"`) or a setting's dotted name
   (`"file_transfer.allow"`). Example: a friend in `colleagues`; Ark marks L6 `shared`.
   - **A. `"memory_layers:L6": "allow"` (CC's pick).** For: *memory layers* is the GLOSSARY
     term, and the `<thing>:<part>` shape is the one `personal.json:` rules already have; the same
     rule works under `nodes.<id>`. Against: a pattern prefix that names no file.
   - **B. `"layer_audience.L6": "allow"`.** For: the agent's own mark has that name, so both halves
     of the rule read alike. Against: one key name then means two things, a mark on the agent and
     a grant in a node group.
2. **The chat's folder in the agent's sandbox.** GLOSSARY: `conversation_id` is the code's word,
   *chat* the screen's. Example: what Warren makes for Game Dev Studio.
   - **A. `conversations/<conversation_id>/` (CC's pick).** For: the code's word, as in
     `~/.dpc/conversations/<conversation folder>`. Against: two folders named `conversations`, one
     in the DPC home and one in each sandbox.
   - **B. `chats/<conversation_id>/`.** For: no clash. Against: the screen's word on a folder the
     code owns, which GLOSSARY keeps apart.
3. **The prompt for a turn with L5 closed.** Example: Warren's `memory/system_prompt.md` says how
   to run the owner's money; for a group with other nodes he gets a prompt without that.
   - **A. `memory/system_prompt.shared.md` (CC's pick).** For: `shared` is the value of
     `layer_audience` for what such a turn may see; beside the file it replaces. Against: it sits
     in `memory/`, which such a turn's file tools cannot open: it reaches the prompt and nowhere
     else, and the ADR says so.
   - **B. Rename: `system_prompt.md` becomes the shared prompt and a new `system_prompt.private.md`
     holds the owner's.** For: the default is the safe one. Against: every agent's existing prompt
     changes meaning at once.
4. **`teams.json`** (ROADMAP Track 2, row 1; *team* has no GLOSSARY row). Example: "team
   Balloonist" = node group `colleagues` + the chat group Game Dev Studio.
   - **A. Drop the row: a team is a node group plus its chat groups (CC's pick).** For: no third
     object to keep in step. Against: no single name for the team on screen.
   - **B. Keep `teams.json` as a name over a node group and its chat groups.** For: one name in
     the UI. Against: a third object that can disagree with the other two.

## Closes

`A-GROUP-HAS-NO-AUDIENCE-OF-ITS-OWN-SO-ITS-PRIVACY-FOLLOWS-ITS-ROSTER`,
`A-SCOPE-EXISTS-FOR-EVERY-AUDIENCE-AND-ATTACHES-TO-NO-CONVERSATION`,
`AN-AGENT-HAS-ONE-SCRATCHPAD-FOR-ALL-ITS-CHATS-SO-ONE-CHAT-CAN-ERASE-THE-NOTES-OF-ANOTHER`,
`LIST-LOCAL-AGENTS-HANDS-EVERY-AGENTS-DESCRIPTION-TO-ANOTHER-NODES-TURN` (agent names are seen
only where their skill rule would let them), and ROADMAP Track 2 row 2 (Team Firewall Presets).

## Authors

- **Mike** — the decisions under *Decided*
- **Anti, Zcode** — the audit (#69, #71), the carrier (#87, #89)
- **CC** — this draft

## References

- [ADR-048](048-memory-layer-audience.md), its Amendment 1; [ADR-053](053-who-asked-decides-what-an-agent-may-do.md);
  [ADR-056](056-a-groups-approved-knowledge-commit-is-kept-beside-its-history.md);
  [ADR-050](050-redact-personal-data-before-a-model-the-node-does-not-own.md).
- `ideas/layer-audience-design-2026-11-08.md`, `ideas/team-collaboration-next-2026-11-14.md`.
