# Group Chat

D-PC Messenger's group chat enables multi-participant communication with full feature parity to 1:1 P2P chat: text, files, voice messages, screenshots, voice transcription, knowledge commits, and session management.

Since v0.19.0 the model expanded substantially: **agents are first-class participants** (ADR-023), the LLM payload uses **per-reader role derivation** (ADR-031), `@Name`/`@all`/`@CC` mentions route to agents, and history reconciles **cross-node via a hash-based gate**.

![A group with an agent: the owner asks @Guide, the agent answers in the group and its turn line shows rounds, actions and speed](screenshots/group_chats.png)

## Architecture

Group chat is "fan-out the same message to N participants under a `group_id` envelope." Each member keeps its own copy of group metadata and conversation history (eventual consistency via `GROUP_SYNC`).

There are **two participant types**:
- **Humans** — P2P peer nodes.
- **Agents** — local LLM instances. Agents are **per-node**: each node decides which of its own agents participate in a given group. Agent messages are attributed with a display name and, from `dptp-msg-v3`, a signed `sender_type`, which the receiver reads; `is_agent` is the pre-v3 flag.

### Data Model

Group metadata is stored beside the conversation, at
`~/.dpc/conversations/{group_id}-{slug}/metadata.json` (the slug is the group
name; a group with no name gets `{group_id}/`). The older
`~/.dpc/groups/{group_id}.json` is read for migration only — the directory now
holds nothing but `deleted_registry.json`.

```json
{
  "group_id": "group-<uuid4>",
  "name": "Project Planning",
  "topic": "Sprint 5 planning",
  "created_by": "dpc-node-<creator>",
  "created_at": "2026-03-01T10:00:00Z",
  "members": ["dpc-node-self-abc", "dpc-node-alice-123"],
  "agents": {
    "dpc-node-self-abc": ["agent_001", "agent_002"]
  },
  "agent_names": {
    "dpc-node-self-abc": { "agent_001": "Ark", "agent_002": "Warren" }
  },
  "version": 1
}
```

- `group-` prefix distinguishes from `dpc-node-` peer IDs and `local_ai`.
- `members` — human peer node IDs.
- `agents` — `{node_id → [agent_id]}`: which agents each node has assigned to this group (per-node opt-in).
- `agent_names` — `{node_id → {agent_id → display_name}}`: resolved names for UI and `@mention` matching.
- `version` — incremented on metadata changes; drives `GROUP_SYNC` convergence (highest version wins; equal-version divergence broken by a deterministic content-hash tie-break).

## Protocol Messages

| Command | Purpose |
|---------|---------|
| `GROUP_CREATE` | Share group metadata, invite members |
| `GROUP_TEXT` | Text message in group |
| `GROUP_LEAVE` | Notify departure |
| `GROUP_DELETE` | Creator deletes group (all members remove it) |
| `GROUP_DELETED_STATUS` | Exchange deleted group IDs on connect (notify of deletions that happened while offline) |
| `MESSAGE_EVENT` | Reactions and read marks of group records, as signed events beside the records; a record itself is never edited or deleted ([§3.20](../specs/dptp_v1.md#320-message-events-v127)) |
| `GROUP_SYNC` | Metadata reconciliation on connect — carries the full group dict (incl. `agents`/`agent_names`); version + content-hash tie-break |
| `GROUP_HISTORY_REQUEST` / `GROUP_HISTORY_RESPONSE` | Chat-history reconciliation (hash-based, bidirectional); the request may narrow to `authors` or to individual `content_hashes` |
| `cc_group_mention` *(local event)* | Broadcasts an `@CC` mention to the Claude Code CLI bridge, with the `mention_depth` the bridge's reply carries ([§4.3](../specs/dptp_v1.md#43-agent-mentions-across-nodes)) and the group's `chat_context` ([Group Metadata Injection](#group-metadata-injection)) |

Files, voice, and screenshots use the existing `FILE_OFFER` with an optional `group_id` field; each member runs an independent transfer.

## Agent Participation (ADR-023)

Agents are full group participants. This is the largest change since v0.19.0.

### Per-node agent assignment
Each node configures which of its **local** agents participate in a group (stored in `group.agents[node_id]`, names in `group.agent_names[node_id]`). Assignments propagate to peers via `GROUP_SYNC`. There is no cross-node agent sharing — an agent runs only on the node it belongs to.

### Mention routing
A human message is parsed for mentions (quoted lines, `> `, and code are stripped first: a name in a quote was called in the message it is quoted from, and technical text doesn't trigger agents; the same holds for an agent's aliases):
- `@AgentName` — invokes that specific agent.
- `@all` — fans out to **all** of this node's agents in the group when written on this node. Human-sender only; agents cannot `@all` (anti-cascade). A peer's `@all` wakes no embedded agent here, only this node's registered external agents (or, while none is registered for this node in that group and the room is not known to hold another person's node, the bridge carrying this node's display name, with a warning in the log), and only from a verified human post: one word from another node does not start every agent on this machine (Mike's call, DPC Project #410, 2026-12-14). A peer names an agent to wake it.
- `@CC` — emits a `cc_group_mention` local event to the Claude Code bridge.

A group bridge (`cc_group_chat_bridge.py`) follows the same rules on the history it reads: a human's `@all` outside quotes and code is a `[MENTION]` of its tag, an agent's is not, and `--send`/`--send-file` refuse any text carrying `@all` outside them (quoted lines, inline code and fenced blocks pass), so a bridge can never start a cascade.

A message that answers another is shown to agents with what it answers, `[in answer to #12 Mike: "first words"]`: in an embedded agent's prompt and in its `chat_history`, and on the bridges' history lines. A part of a message chosen to be answered travels as `> ` lines at the top of the text.

An agent's own name is excluded when matching mentions in its own message, preventing self-trigger loops.

Agents of one node may wake each other **five times in a row** in a group (`AGENT_CHAIN_LIMIT`): each agent post that names another of this node's agents, embedded or external, is one step, however many it names. After the fifth, such a post is shown and wakes nobody, and the owner sees one notice. A person's message in the group, written here or arriving verified from a peer, starts the count again; so does a restart of the backend. For work without a person the owner lifts the bound per group in Group Settings, **Let agents go on without me** (`set_group_agent_chain_unlimited`, off by default, kept in this node's `settings.json` of the group). It covers chains asked for on this node; a chain that a peer's post started stays bounded, and Stop works as before. A one-to-one agent chat with an external agent follows the same rule.

An agent's message arriving from another node wakes a named agent here only at `mention_depth` 0, and the reply it starts carries 1, so it wakes nobody on another node (depth 1, [specs/dptp_v1.md §4.3](../specs/dptp_v1.md#43-agent-mentions-across-nodes)). The same code stripping and own-name rules apply on receipt, and a peer's `@AgentName` wakes whichever of this node's listed agents it names (`group_agents_to_wake`, shared with the send path); `@all` from a peer is narrower, as above.

### Per-group serialization
Agents in the same group run **sequentially**: each turn waits in the room's `RunGate` (one per `group_id`, `service._invoke_agent_in_group_serialized`), so concurrent invocations don't clobber each other's progress or pile LLM load on one group. A mention in a peer's post goes through the same door as one written on this node, so a post that names several agents runs them one after another, and a Stop pressed in the room takes the waiting ones out of line. Different groups still run agents in parallel.

### Agent context tracking
The backend tracks each agent's real prompt size per group (prompt tokens, context-window limit, timestamp, display name). The UI token counter shows the worst agent's percentage of its **own** window, attributed by name (see TOKEN-COUNTER-AGENT-ATTRIBUTION).

## Per-Reader Role Derivation (ADR-031)

In a group with multiple agents, the same conversation needs **different role labels per reader**: a message authored by agent A is `assistant` to A but `user` to everyone else.

- Roles are derived **per-reader at payload-build time**, not stored per-message.
- When building the LLM payload for agent A: A's own past messages → `assistant`; all others (humans + other agents) → `user`.
- **Single-writer history:** group agent invocations use `_skip_history=True`; the group handler owns history writes centrally, avoiding the dual-writer races that corrupted roles pre-ADR-031.

See [docs/decisions/031-participant-roles-llm-payload.md](decisions/031-participant-roles-llm-payload.md).

## Cross-Node History Sync

On connect, nodes reconcile group history so all members converge.

- **Hash-based bidirectional gate:** each node advertises `{count, hash}` of its group history (hash = content digest of the message set). Matching hashes → in sync; otherwise both sides exchange missing messages. The old **count-based** gate was removed — two nodes can have the same count but different messages.
- **Disk as source of truth:** history is read from `history.json` on disk (not the in-memory monitor, which may be unloaded), and the disk fast-path exposes a stable `message_id` (normalised via `setdefault`) for dedup.
- **message_id dedup:** both disk- and monitor-paths expose `message_id`; the frontend merges by it, fixing the post-sync double-render (GROUP-HISTORY-UI-DOUBLE-LOAD).
- **GROUP_SYNC tie-break:** metadata convergence uses the version counter; equal versions resolve by deterministic content hash. Topic edits broadcast a `GROUP_SYNC` with an incremented version.
- **Two selectors on `GROUP_HISTORY_REQUEST`:** `authors` narrows the answer to the authors whose per-author digests differ; `content_hashes` asks for individual records by their `content_hash` and takes precedence over `authors`. An empty list means "nothing", never "everything". A request that carries neither is answered with the whole history, which is what a node from before the fields sends. The hash selector exists for a voter missing records of a proposal's extraction window: see *Knowledge Commits* below.
- **Each node keeps its own live-history boundary** (ADR-038, amendment 2026-09-23): "I keep no live history older than T". A node moves it forward when it resets on its own, approves a New Session, or honours a session marker, and it never moves back. It is stored in the conversation's `settings.json` on that node, never in the group record, so `GROUP_SYNC` cannot change it. A node with no boundary, such as a new member, accepts everything; a boundary is never set to the moment a member joined.
- **A pair compares only inside its window** (ADR-037, amendment 2026-09-23). `GROUP_HISTORY_STATUS` carries the sender's `live_history_boundary` and `digest_since`, the window its digest covers. The window of a pair is the later of the two boundaries. The first status can only cover the sender's own boundary, so the receiver answers over the pair's window. When the peer's boundary is the later one, the initiator sends one more status over the pair's window (`is_correction`), and no status answers that one. `GROUP_HISTORY_REQUEST` carries the window as `since`, and the answering side exports nothing older. A boundary a peer advertises more than five minutes ahead of the receiver's clock is ignored and logged.
- **Older arrivals go to the archive, not the live history.** A record older than the receiver's boundary is still checked against its signature, then written to the conversation's archive. A record already archived is not written again. This applies to `merge_history` and to the replacing `import_history`, and a node with a boundary does not ask for the whole history when its own is empty. Two members may therefore show different live histories while every record stays signed by its author and nothing is lost.

## Features

### Text Messaging
- Fan-out via `p2p_manager.send_message_to_peer()` to each connected member.
- Deduplication via `{group_id}:{message_id}` compound key.

### File Transfer / Voice / Screenshots / Voice Transcription
- `FILE_OFFER` carries `group_id`; each member accepts independently.
- A group file also carries its author's `sender_node_id` and `message_id`, the `GROUP_TEXT` words, and every relay copies them unchanged. A member that receives a group file offers it on to the members it is connected to, except the hop it came from and the author, for the star topology; a member already holding that `message_id` (received, receiving, or its own) answers `FILE_CANCEL` `already_received`, which the relaying member takes as quiet success. A full mesh therefore ends with one copy and one record per member. An offer without the fields (an older peer) is judged by `group_id` + `hash`. See [specs/dptp_v1.md §3.11](../specs/dptp_v1.md#file_offer).
- A relayed file is credited by its author's signed record, never by the offer's unsigned `sender_node_id`: the receiver completes that record when history sync has brought it, and otherwise writes its note under the hop, keyed by the author's `message_id`, so the record replaces the note when it arrives. A relaying member writes no "Sent" record for a relay.
- **An agent's file stands under the agent's name on every node** (DPTP 1.28 `file_sender`): the agent's node signs the name with the file and the words sent with it, so they hold through a relay too. A node from before the field, as sender, relay or receiver, leaves the file under the name of the node it came from; history sync then brings the author's record with the agent's name.
- Voice (WAV via Rust backend) and screenshots (Ctrl+V → `send_group_image()`) fan out as file transfers; auto-transcribe works for group voice.
- **A member the fan-out could not offer the file to is named in the answer.** `send_group_file`, `send_group_image` and `send_group_voice_message` answer `success` with the offers made in `transfer_ids`; a *connected* member that got none is a row of `not_offered` (`node_id`, `name`, `reason`: `max_concurrent_transfers` for the upload limit, `send_error` with a `detail` for anything else), and when the limit was the cause `upload_limit` carries `limit`, `open_uploads` (to whom, `pending` or `transferring`) and `sentence`, the same sentence a one-to-one send at the limit raises. The UI shows it as a toast and a system line in the group chat. A member not connected to the sender is not listed: in a star it gets the file by relay. A relaying member past its own limit only logs (Mike's call, 2026-10-25).
- **A group file is kept and recorded on the sender before anyone is offered it** (ADR-032 Part A, phase 3; voice and screenshots already did). `send_group_file` copies the file into the group's `files/` (a name already there gets `_N`), writes the sender's record with a `file` attachment (`filename`, `file_path`, `size_bytes`, `mime_type`) and shows it, then offers that copy to the connected members under the record's `message_id`; a member's `FILE_COMPLETE` leaves the record alone. A group whose only node is the sender (a person and its agents) therefore keeps the file, and its agents read on later turns where it is kept (`file_attachment_markers` in `dpc_agent/context.py`). The answer adds `saved_locally`, `file_path`, `message_id` and `offline_members` (the other member nodes not connected, so not offered); the UI says "Saved in the group" instead of "Sending..." when nobody was offered the file (2026-11-19).
- **A file and the words written with it are one message.** The composer holds picked files and pasted screenshots, up to 10 attachments; Send sends them alone or with the text, as one message (`send_group_attachments`). `send_group_file(text=...)` makes the text the sender's record and broadcast text (empty keeps "Sent file: …"), offers it on FILE_OFFER `text`, which every relay copies, and a member's record of the file carries it instead of "Received file: …"; its @mentions wake the group's agents as a screenshot's caption does. One-to-one `send_file` carries it the same way. A `file` whose `mime_type` is `audio/*` plays in the chat (ADR-051 D19). Mike's call, 2026-11-19.
- **Files that wait for an answer are asked about on one floating card** (`FileApprovalDialog.svelte`, over any chat): one card per message, with the sender, the group, every file with its size and the time left; the person takes all the files, some or none. A group file the rules accept raises no card, only a toast. Which files are asked about: [CONFIGURATION.md](CONFIGURATION.md#who-may-send-this-node-a-file).
- **A sent file says what became of it.** The sender's record keeps, per file and per member, `member_status`: `waiting`, `sending`, `delivered` or `not_delivered` with a `reason` (a one-to-one record keeps the same words on the file itself, in `status`). A member that was not connected is `not_delivered` with `offline`, also when a relay brings it the file later: the author is not told of that. A file still open when the node stops is shown as `not_delivered` (`node_stopped`). The words are the sender's own: history sync does not carry them. "Send again" (`send_attachments_again`) offers the undelivered files from the kept copy (a one-to-one file, which is not copied, from where it was sent), under the same message, to the members connected now. A record from before these words keeps `completed`.
- The first member to transcribe shares the result with all via `VOICE_TRANSCRIPTION` fan-out.

### Knowledge Commits
- "End Session & Save Knowledge" works for groups; a `ConversationMonitor` keyed by `group_id` tracks the conversation, and `consensus_manager` runs multi-party voting (devil's advocate for 3+ participants).
- A proposal names every message its extraction read, by `content_hash`. A voter that does not hold all of them cannot judge the same text, so its vote is **held**: the missing records are requested from the connected participants through `GROUP_HISTORY_REQUEST` with `content_hashes`, and the vote is cast for real once they merge. If the answer arrives without them, or with records that fail their own signature, the vote is dropped and the person is told which of the two happened (`knowledge_vote_deferred` / `knowledge_vote_resolved`). A record refused by signature cannot be rescued this way: its author has to repost, and the new proposal is extracted after that.
- **A refusal is never held.** `reject` and `abstain` reach consensus whatever the voter holds — declining to sign, and saying you cannot judge, need no evidence. `approve` and `request_changes` are judgements about the text and stay held until the window is complete.
- **A change request says what to change.** `request_changes` needs a comment: the dialog leads to the field, and the backend refuses the vote without one (Mike's call, 2027-01-01). One that arrives from another node without a comment is counted all the same, because an older node sends it so and a vote without a deadline would otherwise never end; the result then shows "No explanation given".
- **Approval is counted over the participants**, the roster the proposal names, never over the votes that happen to have arrived; a vote from a node outside the roster is not counted on either side of the fraction. A participant that cannot judge answers `abstain` with a mandatory reason — the held vote turns into one automatically when the records never come — and an abstention stays in the denominator, so with two or three participants it stops the commit. **A vote has no deadline**: it stays open until every participant has answered or its author withdraws it (`withdraw_knowledge_proposal`), so nobody runs out of time to read (Mike's call, 2026-12-31). A proposal from a node before that date carries a ten-minute deadline, set by its author's node; a deadline never approves, it ends the proposal as `timeout`.
- **The vote dialog can be closed and opened again.** While a vote is open its chat shows a notice above the input with **Open the vote**, before and after this node's own vote; the dialog names who has not answered yet and keeps the comment and the place it was read to. How the others voted is shown with the result. The author's dialog has **Withdraw the proposal**: the vote ends for everyone, nothing is saved, and the result says it was withdrawn. Votes live in memory: a restart of the author's node loses the vote, and the other nodes close theirs when that author proposes again in the chat.
- **Everyone who has to vote must be reachable when the vote starts.** In a group of more than one member, `End Session & Save Knowledge` is refused up front while any member is offline, naming who — and refused again if someone drops during the extraction, before the vote is opened. Under a denominator counted over participants an absent member cannot be outvoted, only waited for, with the extraction already paid for. Same rule, same reason as the New Session vote.
- **A participant that was away is offered the proposal again.** A proposal is broadcast once, so a node that was disconnected at that moment holds no session and shows no dialog. On every peer-list change each open proposal is re-sent to the participants that have not answered it and have a new connection since it was last sent to them, together with this node's own vote if it has voted; one still on the same connection is not sent it again, nor is one whose vote arrived, because a node before 2026-12-31 rebuilds its session from a repeated proposal, drops the votes it holds and opens the dialog anew. A node from that date keeps the votes and the dialog when the text is the same, and if it has voted already it sends its vote once more to the node that offered the proposal.
- **An agent node votes through the group bridge.** On a node its owner marked with `[node] agent_node` and `owner_node_id` (Mike's call, 2026-12-26), the external agent reads the open proposals (`get_open_proposals`) and votes (`vote_knowledge_commit`) for the node. The bridge cannot edit the text and cannot vote in another group; the history check above applies to it as to the window. On a person's node both are refused. [Guide](agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md#vote-on-knowledge-proposals).
- **Both sides log who got a proposal.** The proposer logs the members it was sent to, those not connected and those the send failed for; every node logs which of its clients it was shown to, and warns when there was none.
- **A node signs only what it judged.** A commit whose proposal this node abstained on (or never voted on) is still applied — the knowledge is available — but it is not signed, no `COMMIT_SIGNED` goes out, and the stored card carries `verified_by_this_node: false`. A signature is a judgement, not a delivery receipt.
- **The window names only records another node could verify.** A record whose stored `content_hash` does not recompute from its own fields — an agent post signed before its `tool_calls` were stored beside it — is left out of the anchor, exactly as records carrying no hash at all already were. Naming one would hold every other participant's vote on every future proposal, for good, since no honest node can ever produce that hash.
- **Where an approved commit lives, and who reads it** ([ADR-056](decisions/056-a-groups-approved-knowledge-commit-is-kept-beside-its-history.md), **group knowledge**). A commit approved in a group is written to that group's own folder, `conversations/<group folder>/knowledge/<topic>_<commit_id>.md`, beside its history, on every member node that applies it; it does not go to `~/.dpc/knowledge` and adds nothing to `personal.json`, so Personal Context does not list it. Its frontmatter names the chat (`conversation_id`) and the roster (`group`), and it chains to the newest commit of the same folder. The agents the group lists under this node index it as `group/<group_id>/<file>`. A turn in the group reads it when this node is a member and the agent is listed, whatever `layer_audience` says, and never another group's knowledge; the owner's turns read the knowledge of every group the agent is in while `include_group_knowledge` is true (default); a stranger and a Discord bridge read none. Group Settings → **Group knowledge** lists the commits (topic, date, author, who approved, newest first), opens one, and **Show in folder** reveals the file (`list_group_knowledge`, `get_group_knowledge_commit`, for any group this node holds, including one whose creator removed this node). Leaving, deleting, or a creator's `GROUP_DELETE` moves the folder to `conversations/<group folder>.retired-<date>/knowledge` before the group's folder is removed, and the group's rows leave the agents' indexes: the node keeps what its group approved, a person opens it, no agent reads it. Commits a group approved before this change stay where they were written, in `~/.dpc/knowledge` and `personal.json`: nothing in them names their chat. **Update every node of a group before its first knowledge commit:** a node on an older build files a group commit as its own personal knowledge and signs it without naming the group, so the other nodes lose its signature (each says so in a WARNING line).

### Group Sleep & Morning Briefs
- A per-group **Sleep** button triggers sleep consolidation; agents post **morning briefs** into the group chat. `_delete_group_briefs` removes the previous briefs when new ones arrive.

### Group Metadata Injection
- Every agent woken in a group gets the same `chat_context` block on every turn, built by one function (`CoreService._group_chat_context`): an embedded agent on both wake paths — a mention sent from this node and a mention arriving from a peer — and an external agent in the `chat_context` key of its `cc_group_mention` event (the bridge prints it as a `[CHAT_CONTEXT]` line after the `[MENTION]` line; `--chat-context` asks for it through the `get_group_chat_context` command). A plain bridge read prints it too when it changed since that tag last saw it, on the first read of an agent session, or after four hours without one ([guide](agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md)).
- Always present: `chat_type: "group"`, `chat_name`, `chat_id`, `description` (the topic, whole) and `participants` (labels with role and node: User / peer / agent / external agent). Present when the group has a value: `created_by` (`name` and `node_id`), `created_at`, `session_started_at` (the session marker; absent means the history was never reset), `reasoning_effort` (the group's override), `is_discord_bridge`, and from this node's `settings.json` `persist_history` and `live_history_boundary`.
- Not in the block: `version` (a sync counter), `session_reset_evidence` (the signed votes behind the marker) and the raw `members` / `agents` / `agent_names`, which `participants` renders. The topic goes into the prompt verbatim, to a cloud model too, so do not put in it what the group's agents may not send to their provider.

### Session Reset
- "New Session" voting broadcasts to all members via `propose_new_session()`.
- **Every member must vote yes, and every member must be online to be asked.** A majority is not enough and there is no override. `propose_new_session()` refuses up front when anyone is disconnected, naming who, and silence is not consent: an unanswered proposal stays open. A member gone for good makes a reset impossible until it is removed from the group.
- **The vote has no deadline** (Mike's call, 2027-01-01, the same rule as a knowledge commit): it ends when every member has answered or its author withdraws it (`withdraw_new_session`). The dialog can be closed and opened again from the notice above the chat's input; it names who has not answered. Messages written while the vote is open are archived with the rest once it is approved, and the notice says so. A vote that was not approved is said in a message that stays until it is closed, with who was against.
- **An open vote survives a lost connection and a restart of a member, its author included.** Votes live in memory, so on a new connection each member sends the other its open votes with the signed answers it holds; a member that already saw the end answers with those and the result. A member that is offline when a vote is approved learns of it so, or from the session marker. The new session begins at the moment of the last vote on every node, so what was written after it stays in the chat of a member that learns of it later.
- **A proposal is taken only for a chat this node shares with the sender**, with the members this node knows and a readable time; any other opens no vote. If two nodes know different members, the vote waits until they have synced and connect again, or its author withdraws it.
- **A node on a version before 2027-01-01 still ends the vote after 60 seconds**, for everyone: its own timer sends the result `rejected`. The message then names who had not answered.
- **Why unanimity, now that each node keeps a live-history boundary** (Mike's call, 2026-09-23: keep the rule, rewrite its reason). The vote no longer protects anyone's data. A node that resets on its own moves its own boundary and archives what it cleared, and records that later arrive older than that boundary go to its archive (ADR-038, amendment 2026-09-23). What the vote decides is `session_started_at`, the session marker. That field is state of the group: it syncs to every member, and a member that receives it archives what predates it. A statement about the whole group needs the agreement of the whole group, while a node's statement about itself needs none. The earlier reason, that a member who did not take part hands its history straight back at the next sync, stopped holding once the boundary shipped.
- **What this changes for an offline member.** Removing an offline member just to get a reset through no longer destroys anything, because a single-node reset archives. Whether a session can close without a member who is offline is now a question of convenience, not of keeping data; it stays open on `ENDING-A-SESSION-NEEDS-EVERY-MEMBER-ONLINE-SO-THE-WAY-THROUGH-IS-REMOVING-THE-OFFLINE-ONE`.

## Group Management

- **Create** — name + topic + peer checklist via NewGroupDialog.
- **Leave** — member leaves; remaining members notified. The creator cannot leave (no ownership transfer exists, so it deletes the group instead; Mike's call, 2026-10-23).
- **Roster** — the creator's (ADR-038 part 1): only the creator adds or removes members (a member may still remove itself by leaving), a receiver applies `members` only from a record the creator itself sent, at any version, and `created_by` is pinned when the group is first seen, from an invitation its named creator sent. `specs/dptp_v1.md` §3.18 has the rules and their costs.
- **Delete** — creator-only; broadcasts `GROUP_DELETE`; all members clean up, including the on-disk conversation directory (GROUP-DELETE-FOLDER-REMNANT fix), except the group knowledge, which each node keeps in a retired folder (*Knowledge Commits* above). Peers that were offline learn of the deletion via `GROUP_DELETED_STATUS` on next connect.
- **Sync** — `GROUP_SYNC` on connect (version + content-hash tie-break); history reconciliation (hash-based). Adding a member sends it `GROUP_CREATE` and then `GROUP_HISTORY_STATUS`, and the invited node answers `GROUP_CREATE` with its own status even when the version was already applied, so a re-added member that kept its history compares and merges instead of waiting for the next reconnect. No history is pushed.
- **What removal (and leaving) leaves on disk, and what is shown.** `remove_member` drops the node from `members` and nothing else: its `agents` and `agent_names` entries stay in `metadata.json` and travel in `GROUP_SYNC`, so a peer that applies the sync keeps them too. They are kept on purpose (Mike's call, 2026-11-04): the only writer of a node's slot is that node's own Group Settings save (`set_node_agents`), so a prune would lose the node's registered `ext:` tags and agents for good on remove and re-add, and, since both maps feed `_content_hash`, would also have to ship with the version bump. The cost is moved to the readers: wherever another node's agents are **shown or offered**, `members` decides, not the key of the map. That is the participants block every woken agent gets (`_group_participants`, which prints an agent only while its node is in `members`) and the `@` completion in the UI (`mentionableMembers`). A copy whose own node is no longer in `members` (a removed node's copy) offers none of its own agents either. Readers of this node's **own** slot (`group.agents[own node]`: the mention gates, the post-name check, group sleep, the context-window sizing, the bridge's registered tags) are unchanged, and so is delivery, which walks `members`.
- **Remove while offline** — the removal is recorded in `~/.dpc/groups/removal_registry.json`, and the node's next connect starts with a `GROUP_SYNC` carrying the roster that leaves it out, before any other group traffic.
- **Only a member posts.** A receiver refuses a group post (text or agent message, and a pushed group file, image or voice message) whose author is not on its `members`: nothing is stored, shown, relayed or woken, and an author that handed the post over itself is answered `not_a_member`. An `agents` entry, which a removal keeps, is not membership. The senders refuse locally too: a node not on its own copy's `members`, or one whose group's creator has answered `not_a_member` this session, gets an error from `send_group_message`, `send_group_agent_message`, `send_group_file`, `send_group_image` and `send_group_voice_message`, and the bridge prints it and marks such groups in `--list`. History is kept. A file this node requested for a record it holds still comes when that record's author is a former member. A group voice transcription lands only from a member, naming a member as transcriber; one that arrives before its voice record is parked (32 per group, 6 hours) and merged when the record arrives. History sync does not merge as new a record whose author is off the current roster, and wakes nobody for it; records already held stay. With no removal time on the roster, that also withholds a former member's old post this node never got. Only the creator's `GROUP_CREATE` is applied to a group already held ([specs/dptp_v1.md](../specs/dptp_v1.md#group_text)).
- **Block** — removes the node from every group this node created whose roster holds it, through `remove_group_member` (in a group created by another node the roster is not this node's to change: it stays listed there, and the block still holds), so the remaining members and the node itself get the `GROUP_SYNC` (or the removal is recorded for an offline node), and writes it into `blocked_nodes` (Mike's call, 2026-10-31). Unblock puts it back in no group; that is done by hand. This node then refuses to add it (`add_group_member`, `create_group_chat`: "unblock it first"), ignores a `GROUP_CREATE` or `GROUP_SYNC` the blocked node sends, and applies a `GROUP_SYNC` from a third member whose roster lists it as that group's state, with one INFO line: the gates read the block list, never the roster.
- **A blocked author's records are kept.** A post, image, voice message or file whose author (`sender_node_id`, or `agent_owner` for an agent post) is blocked is stored as any other, with its signature and hash untouched, and is still served to other members in history sync so their chains stay whole. On this node it is not relayed onward, routes no mention, emits no `cc_group_mention` and wakes no agent, live or merged by history sync; the UI folds it on display.

## Backend Files

| File | Purpose |
|------|---------|
| `managers/group_manager.py` | GroupManager + GroupMetadata: CRUD, persistence |
| `message_handlers/group_handler.py` | MessageHandler subclasses for group commands (mention routing, agent invocation, sync) |
| `service.py` | Group API, agent invocation + serialization, mention routing, history sync |
| `conversation_monitor.py` | Per-group monitors (lazy-loaded), disk-SSoT history read + `message_id` normalisation |
| `consensus_manager.py` | Multi-party knowledge voting (devil's advocate for 3+ participants) — shared with 1:1 |
| `session_manager.py` | New-session voting (`propose_new_session`) — shared with 1:1 |
| `managers/file_transfer_manager.py` | `group_id` on FileTransfer, group routing |

## Frontend Files

| File | Purpose |
|------|---------|
| `coreService.ts` | Group stores, event handlers, API functions |
| `+page.svelte` | Group routing for all message types, notifications |
| `panels/GroupPanel.svelte` | Group view, @mention autocomplete, toasts |
| `NewGroupDialog.svelte` | Group creation dialog |
| `GroupKnowledgeList.svelte` | The Group knowledge list in Group Settings, with Show in folder |
| `Sidebar.svelte` | Group listing, member count, unread badges, agent assignment |
| `ChatMessageList.svelte` | Sender / agent attribution |
| `FileApprovalDialog.svelte` | The floating card that asks about incoming files, one per message |

## WebSocket Commands

| Command | Parameters | Description |
|---------|-----------|-------------|
| `create_group_chat` | name, topic, member_node_ids | Create new group |
| `send_group_message` | group_id, text, reply_to_message_id | Send text to group, optionally as a reply to a record |
| `send_group_image` | group_id, image_base64, filename, text | Send screenshot |
| `send_group_voice_message` | group_id, audio_base64, duration_seconds, mime_type, reply_to_message_id | Send voice, optionally as a reply to a record |
| `send_group_file` | group_id, file_path | Send file |
| `send_group_attachments` | group_id, attachments, text, describe_for_agents, reply_to_message_id | Send 1 to 10 images and files as one message; each attachment has `kind` `image` (`image_base64`) or `file` (`file_path`) |
| `send_attachments_again` | conversation_id, message_id, attachment_indexes | Offer again the files of this node's message that were not delivered; works in a group and one-to-one |
| `send_group_agent_message` | group_id, agent_name, text | Post a message as a local agent (used by the CC bridge) |
| `send_group_agent_file` | group_id, agent_name, file_path, text, expected_sha256, expected_size | Post a file as a local agent (used by the group bridge, [ADR-049 Amendment 3](decisions/049-a-chats-audience-is-the-node-groups-in-it-bounded-by-the-agents-marks.md#amendment-3--an-external-agent-also-sends-a-file-through-both-bridges-2026-12-29)) |
| `send_group_agent_attachments` | group_id, agent_name, attachments, text | Post 1 to 10 files as one message of a local agent; each attachment is `{kind: "file", file_path, sha256, size_bytes}`, and one refused file refuses the message ([ADR-049 Amendment 4](decisions/049-a-chats-audience-is-the-node-groups-in-it-bounded-by-the-agents-marks.md#amendment-4--several-files-go-in-one-message-2026-12-30)) |
| `update_group_topic` | group_id, topic | Update topic (creator-only; broadcasts `GROUP_SYNC`) |
| `update_group_name` | group_id, name | Rename the group (creator-only, 1 to 128 characters; broadcasts `GROUP_SYNC`) |
| `react_to_message` | conversation_id, message_id, emojis | This node's reactions to a record (at most 3; empty takes them back) |
| `mark_conversation_read` | conversation_id, up_to_msg_index, up_to_message_id | Read mark: this node has read up to a record |
| `get_message_events` | conversation_id | Reactions and read marks as they add up; the local event `message_event_applied` announces each |
| `set_agent_profile` | agent_id, aliases? | The aliases a person's words wake one of this node's agents by without an @ (refused when a name or alias in one of its groups already holds it); tells every group the agent is in (`agent_profiles` in the group metadata) |
| `check_username` | username | Whether this node could take a username |
| `add_group_member` | group_id, node_id | Add member (creator-only); `GROUP_SYNC` to members, `GROUP_CREATE` and `GROUP_HISTORY_STATUS` to the new one |
| `remove_group_member` | group_id, node_id | Remove member (creator-only, not the creator itself); broadcast `GROUP_SYNC`. A member naming itself leaves instead (`GROUP_LEAVE`) |
| `block_peer` | node_id | Block: `blocked_nodes`, removal from every group this node created that lists it (in another node's group it stays listed), every rule naming it deleted, session and transfers ended. Answers `removed_from_groups`, `removed_rules`, `was_connected`; broadcasts `firewall_rules_updated` |
| `unblock_peer` | node_id | Remove the id from `blocked_nodes` and nothing else; broadcasts `firewall_rules_updated` |
| `set_group_agents` | group_id, agent_ids | Choose which of this node's agents take part |
| `set_group_reasoning_effort` | group_id, reasoning_effort | Group-scoped thinking depth for this node's agents; local, not synced |
| `trigger_group_sleep` | group_id | Run sleep consolidation and post the morning briefs |
| `activate_group_chat` | group_id | Called when the group is opened; posts any pending morning briefs |
| `get_groups` | (none) | List all groups |
| `leave_group` | group_id | Leave a group (refused for the creator) |
| `delete_group` | group_id | Delete group (creator-only) |
| `list_group_knowledge` | group_id | The group's approved knowledge commits, newest first: `commit_id`, `topic`, `timestamp`, `author`, `approved_by`, `file_name`, `path`; members only |
| `get_group_knowledge_commit` | group_id, commit_id | One commit's markdown (`content`, frontmatter left out) and `path`; members only |

## Limitations

- **Agent `@all` is human-only** — agents cannot trigger cascading agent invocations.
- **Cross-node agent-to-agent mentions are bounded at depth 1** — an agent post from another node may wake one agent here, and that agent's reply wakes nobody on another node; mentions between agents on the same node stop after five in a row until a person writes ([Mention routing](#mention-routing)).
- **No cross-node agent sharing** — an agent runs only on the node it is assigned to.
- **No offline delivery** — messages reach only connected members (gossip integration deferred).
- **No typing indicators**, **no invite codes** — deferred.
