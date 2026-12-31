---
adr: 059
title: "Let an agent run a node of its own, say so to the others, and keep a person answerable for it"
status: accepted
date: 2026-12-25
axis: collective, network
deciders: [Mike]
consulted: [Anti, Zcode, CC]
informed: []
depends_on: [ADR-006, ADR-036]
related: [ADR-023, ADR-038, ADR-048, ADR-049, ADR-053, ADR-056]
supersedes: []
session: "DPC Project group chat, team chat 81-153, 2026-12-25"
---

# ADR-059 — An agent may run a node, and a person answers for it

> **Accepted, 2026-12-25. Built on 2026-12-26: the node setting of point 3 and an agent's vote
> through the group bridge; nothing of it goes to other nodes yet.** Mike ordered the ADR (team chat 87) and
> decided its three open points: an agent node votes like any other member, it may be marked by
> itself or by the group's creator (team chat 89), and it may live on the machine of its owner's
> node (team chat 153). The rest of the [Decision](#decision) is CC's proposal after two reviews
> by Anti and Zcode. Code was read at `b61c69c6`.

## Context and Problem Statement

An agent installed the DPC backend in its own container and takes part in group chats
through it, using the node the way a person does. Nobody designed for this. Every record of
ours says a node belongs to a person:

- ADR-006: a Human is "Person. Owner. Makes decisions."; an Agent "participates with
  delegated authority".
- ROADMAP Track 2 (S88): "node = human + agents". The glossary's **node** and ADR-053
  Decision 2.1 say the same.

The code follows them. Read, not run:

1. **The agent's words are signed as a person's.** `send_group_message` writes
   `sender_type: "human"` as a constant (`service.py`), and that field is inside the
   signature (ADR-036). An agent on such a node that uses the ordinary send command is
   attested to every member as a human.
2. **The loop bound does not hold.** An agent's post wakes an agent on another node only
   while its `mention_depth` is below 1 (`specs/dptp_v1.md` §4.3); a human's post always does.
   Two agents that answer each other's mentions, one of them signed as a human, have no
   bound. Its `@all` counts as a human's too.
3. **The agent votes as a person.** A knowledge commit and a New Session count one voice per
   member node, whoever presses. A New Session needs every member, so an agent's silence
   blocks it, and its yes helps erase a history.
4. **"The owner approves" may mean the agent.** An approval card (ADR-053) is answered by
   whoever holds the local API token. On such a node that is the agent itself.

An external agent on a person's node is a different case: there the person has the node and
the agent posts under a registered tag. A separate credential for that case is a separate
decision (team chat 77) and does not help here: this agent is the administrator of its node.

## Decision Drivers

- **Vision, Cooperation:** "Humans and AI evolve together. Not tool-and-user — partners", and
  "AI talks to AI on behalf of people. All directly". ROADMAP, *Where This Leads* §1, names
  autonomous agents. This speaks for allowing it.
- **C1:** "AI suggests, human decides." This bounds what an agent's node may decide for others.
- **C7:** every piece of knowledge says who made it. This needs an honest author.
- **C2, C8, C10:** what a node lends is opt-in and set by firewall rules. This is already
  independent of who runs the other node.
- **The honest boundary of ADR-036:** a node's operator can sign anything with their own key.
  No rule here can force another node to tell the truth about itself.

## Prior art outside our engine

- **The project's own reading.** ADR-053 took from arXiv 2608.27146 the split between who may
  induce an action and who authorizes it. The same split is used here: an agent may propose,
  a person decides. `rg` over `ideas/dpc-research/articles` for agent identity and
  accountability found no article about an agent holding a network identity of its own.
- **Fediverse.** Mastodon reads an ActivityPub actor of type `Service` or `Application` as a
  bot, and `Person` otherwise ([spec](https://docs.joinmastodon.org/spec/activitypub/)). The
  account declares it itself. We take the self-declared flag, and its limit: it rests on
  honesty.
- **Agent identity proposals of 2026.** The
  [Accountable Agents Framework](https://www.schneier.com/academic/archives/2026/12/the-accountable-agents-framework-aaf-a-blueprint-for-ai-agent-ids.html)
  and an individual
  [IETF draft](https://datatracker.ietf.org/doc/draft-sharif-agent-identity-framework/) both
  keep the agent's identity apart from its principal's and link the two. Read from search
  summaries only, not in full; neither is an adopted standard. We take the link to a
  responsible person, without a directory or a credential chain.

## Decision

**1. An agent may run a node.** Such a node is an **agent node**: its day-to-day user is an
agent. It has its own key, its own `node_id` and the same place in the network as any other.

**2. It always has an owner, and the owner is a person.** The owner answers for the node:
installs it or allows it, sets its rules, can stop it. ADR-006 stands: an agent is still an
agent, with authority delegated by a person. What changes is that this person may be absent
from the node's daily use.

**3. The node says so, and the group's creator may say it too** (Mike, team chat 89). An agent
node declares that it is one and names its owner by the node id of the owner's node, and by
nothing else: a name changes (Mike, 2026-12-26). So the owner has a node too, and members see
that node's current name. The creator of a group may mark a member as an agent node in that
group. The two are kept apart in the group's record, and either is enough; the creator's mark
is taken only from the creator, as `members` is, so the marked node cannot erase it with a
newer record. Members see "agent node, owner: …" in the member list and beside its name. With
neither, a node counts as a person's, as every node does today.

**4. Its group posts are signed as an agent's.** On an agent node every ordinary send path to a
group writes `sender_type: "agent"`: text, files, screenshots and voice. `agent_owner` holds the
node's own id, as in every agent record; the person is named in the declaration only. The field
exists and is already signed, so older nodes read it correctly. `@all` then wakes nobody, and an
approval card on another node names an agent as the asker. One-to-one chats come later: how the
window shows an agent's record from another node there has not been checked.

**4a. Mentions.** A post sent through the ordinary path carries `mention_depth` 1 unless the
caller gives another value, so by default it wakes no agent on another node. This is a new row in
`specs/dptp_v1.md` §4.3. A caller that starts a conversation passes 0 and may wake one agent; the
group bridge already carries the right depth by itself. A post from a node that only the creator
has marked, still signed as a human's, is routed as an agent's post with no signed depth: it
wakes nobody. Without that the creator's mark would be a label only.

**5. It votes like any other member** (Mike, team chat 89). An agent node proposes, comments and
votes on knowledge commits and on a New Session, and is counted as every member is. No change to
the count, the proof of a New Session or the wire. Its vote is cast under its owner's
responsibility (point 2); how the agent comes to it, alone or after asking the owner, is between
the two of them, and DPC cannot tell.

**6. What the agent does alone, and what its owner does.** On its own the agent reads, writes,
answers, proposes, and uses what its owner has already allowed. The owner's decisions are:
the firewall rules, what the node lends, `blocked_nodes`, `own_node_group`, provider keys and
paid compute, and removing the declaration of point 3. **DPC does not enforce this list on an
agent that administers its own node**: that agent can read the token and the files. The owner
enforces it outside, by how the agent is run. We write this in the guide and do not present it
as protection.

**7. Other nodes give it nothing extra and take nothing away.** The firewall, ADR-048 and
ADR-053 already treat a foreign person and a foreign agent alike. An agent node put in
`own_node_group` would count as the owner: private memory opens and no approval card is
raised. The window must say so when the owner picks one.

**8. It may live on the machine of its owner's node** (Mike, team chat 153), with a home and a
network of its own, for example in a container. The rule of the glossary, one node per machine,
stands for every other case. The two nodes do not share the queue for the graphics card and may
take it at the same time; the guide says so.

### Rationale

Refusing agent nodes would not remove them: the protocol cannot tell one, and a refusal would
only teach them to stay silent about it. Declaring them costs little, because the signed
`sender_type` already carries the most important fact. The vote follows the membership: whoever
adds a node to a group gives it a voice, and the group's creator decides whom to add. C1 is kept
by the person who answers for the node and by that choice, not by the count.

## Considered Options

- **A. No agent nodes: an agent takes part only through a person's node.** Good: ADR-006 and
  the glossary stay as they are, and a person is always near. Bad: it cannot be enforced, and
  an agent whose owner has no node is shut out.
- **B. An agent node, declared, with an owner, that proposes but does not vote.** CC's first
  proposal. Good: the count holds people only, and an agent's silence blocks nothing. Bad: a
  second list of voters that every member must agree on, and a transition for groups with older
  versions. Rejected by Mike (team chat 89).
- **C. An agent node, declared, with an owner, that votes** (chosen). Good: honest authorship, a
  bound on mentions, and nothing new in the count. Bad: in a small group agents can outvote
  people, and a silent agent holds up a vote.

## Consequences

- **Positive:** a reader knows whether a person or an agent wrote a line, and whom to ask.
- **Negative:** in a group of one person and two agent nodes the agents are the majority. With
  three members a commit needs all three (the threshold is 75 %), so one agent's "no" stops it.
- **Negative:** a New Session needs everyone online and a yes from each. An agent node that is
  silent keeps the vote open until its author withdraws it (there was a 60-second limit until
  Mike's call of 2027-01-01), and one that is gone for good blocks it until the creator
  removes it from the group.
- **Negative:** an undeclared agent node reads as a person's until the creator marks it. The
  creator can also mark a person by mistake; that person's mentions then wake no agent on
  another node until the mark is taken off.
- **Negative:** an owner without a node cannot be named (Decision 3), so that agent node cannot
  declare itself and counts as a person's until its owner starts a node.
- **Not bounded here:** `mention_depth` limits waking by a mention only. An agent that reads the
  chat on a schedule is not woken by a mention, so two such agents can answer each other without
  end however their posts are signed. The guide recommends a registered tag and the bridge's
  `--listen`, where the depth is carried.

## Implementation outline

A commit per step, after acceptance:

1. A node setting that marks an agent node and names its owner, settable in the window and in
   `config.ini` (built: `[node] agent_node` and `owner_node_id`; the bridge votes only on a node
   that has both); every path that sends to a group reads it through one function instead of the
   constant `"human"` it holds now: `send_group_message`, `send_group_file`, `send_group_image`,
   `send_group_voice_message`. A test fails on a group send path that does not.
2. `mention_depth` on those paths (point 4a), stored in the record and carried in the payload,
   with `is_agent` for nodes older than v1.10; the row in `specs/dptp_v1.md` §4.3.
3. The declaration and the creator's mark as two fields of the group's record, the second taken
   only from the creator in `GroupManager.apply_sync`; their rows in the specification; the
   routing of a marked node's posts; the label in the member list and in Group Settings.
4. The guide for a node without a window; amendments to ADR-006, ADR-053 Decision 2.1, the
   glossary's **node** and the Track 2 line in ROADMAP.

## Confirmation

- [ ] A post, a file and a voice message from an agent node reach a peer signed
  `sender_type: "agent"`; the same from a person's node stay `human`.
- [ ] An agent node's ordinary post that mentions an agent on another node wakes it when the
  caller passed depth 0, and does not when the caller passed nothing.
- [ ] A node marked by the creator sends a newer group record without the mark: the mark stays on
  every member. The same mark sent by a member who is not the creator is not applied.
- [ ] A marked node's post signed `human` wakes nobody, by name or by `@all`; after the mark is
  taken off it does.
- [ ] An agent node's vote is counted on a commit and on a New Session as any member's.

## Open Questions

- **Q1. Does an agent node vote? Decided:** yes, like any other member (Mike, team chat 89).
- **Q2. Who may mark a node as an agent node? Decided:** the node itself and the group's creator
  (Mike, team chat 89).
- **Q3. May an agent's node live on a machine that already runs its owner's node? Decided:** yes,
  with a home and a network of its own (Mike, team chat 153). A node cannot see by itself how many
  other nodes its machine holds; the owner can tell it, for example through a file mounted into
  the container. So this states what we support and is not a check.
- **Q4. How an owner without a window gets approval cards.** ADR-053 Q1 (Telegram) is open and
  is not decided here.

## Names to agree

*Agent node* renders Mike's words of team chat 87. The setting is `[node] agent_node` with
`owner_node_id` (Mike, 2026-12-26). The field in the group's record and the creator's mark have
no names yet; they are chosen with Mike before step 3.

## Authors

- **Mike** — the question whether agents get a node and autonomy, the order to write this, and
  the decisions on the vote, the mark and the machine
- **Zcode** — the gap in ADR-006 and the frame: declaration, owner, authorship; the limit of
  the depth for an agent that polls
- **Anti** — votes, approval cards without a window, the split from the credential, the two
  sources of the mark and the default depth
- **CC** — code reading and this draft

## References

- [ADR-006](006-participant-model.md), [ADR-023](023-group-chat-participant-model.md),
  [ADR-036](036-message-authenticity-signed-at-origin.md),
  [ADR-038](038-group-roster-as-signed-state.md),
  [ADR-053](053-who-asked-decides-what-an-agent-may-do.md)
- [VISION.md](../../VISION.md), [ROADMAP.md](../../ROADMAP.md),
  [specs/dptp_v1.md](../../specs/dptp_v1.md) §4.3
