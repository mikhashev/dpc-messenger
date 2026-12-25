---
adr: 038
title: "Make the group roster signed state, and give it an owner"
status: accepted
date: 2026-08-06
axis: collective
deciders: [Mike]
consulted: [Ark, CC]
informed: []
depends_on: [ADR-036]
related: [ADR-022, ADR-023, ADR-037]
session: S65
---

## Context and Problem Statement

Mike stated the model he expects: **the group creator manages the node roster;
each member node manages its own agents; the creator may remove another node's
agent.** Measured against the code on 2026-08-06, one third of that holds and
the rest is not expressible.

| action | authority check | where |
|---|---|---|
| delete the group | creator only, locally **and** on the wire | `group_manager.py:456`, `group_handler.py:430` |
| add a member | **none** | `group_manager.py:393`, `service.py:5015` |
| remove a member | **none** | `group_manager.py:418`, `service.py:5078` |
| set this node's agents | own node only, correct by construction | `service.py:4463` |
| accept a peer's roster | higher version wins, **whole record replaced** | `group_manager.py:507` |

The only gate that exists is the one added by `3e49b044`: `GROUP_SYNC` is
accepted only from a node already on the local roster. That answers *is this a
stranger*, never *was this node allowed to make this change*.

**The problem is not a missing `if`.** `created_by` is an ordinary field of the
same synced payload (`to_dict` is `asdict(self)`, `from_dict` reads it back at
`:46`), and `apply_sync` replaces the entire record when the remote version is
higher. So the record of who the creator is can be rewritten by exactly the
party a creator check would be defending against. On the current data model
"only the creator" cannot be stated, let alone enforced.

**Derived from the code, not reproduced:** a member sends `GROUP_SYNC` with
`created_by` set to itself and `version = local + 1`; every peer adopts it; the
existing creator-only checks on delete now pass for the new owner. The two gates
that do exist rest on a field the wire can overwrite.

Two further facts frame the work:

- **`specs/dptp_v1.md` does not mention `GROUP_SYNC` at all** — no command, no
  acceptance rules. Group membership travels outside the specified protocol,
  which is why no rule about authority had anywhere to live.
- **ADR-037 already recorded this**, from the other end. Precondition **P1 —
  membership as signed state**: *"A room is an overlay of N chains and the list
  of N must be derivable and signed. Without it, collusion fabricates the room
  rather than the speech."* We reached it from message forgery; Mike reached it
  from roster permissions. Same hole, two directions, and it is why γ is
  deferred rather than built.

## Decision Drivers

- **Authority must survive relaying.** Group traffic is a star: `_relay_to_group`
  forwards syncs on behalf of nodes that cannot reach each other. A rule based on
  the TLS peer identity would reject every relayed change, so the authority has
  to travel with the change, not with the connection.
- **`created_by` must stop being wire-mutable**, or no creator rule means anything.
- **The mechanism already exists.** Node keys, `CommitSigner`, and the TOFU
  certificate store (`~/.dpc/peers/`) landed with ADR-036. This needs no new key
  material.
- **A member manages its own agents.** That part works today and must not
  regress into "ask the creator for everything".
- **P1 for γ should be satisfied by the same work**, not by a second mechanism
  with the same shape.

## Decision

**The roster becomes signed state: `created_by` is pinned at first sight and
never taken from the wire, and every change to group metadata carries a
signature from the node entitled to make it.**

Three parts.

**1. `created_by` is pinned, not synced.** On the first `GROUP_CREATE` or
`GROUP_SYNC` that creates the local copy, `created_by` is recorded and thereafter
treated as immutable: an incoming payload proposing a different creator is
rejected outright and logged, whatever its version. Ownership transfer, if it is
ever wanted, becomes an explicit signed operation rather than a side effect of a
version bump.

**2. Authority is per field, and is checked before the change is applied.**

| field | who may change it |
|---|---|
| `members` | the creator |
| `topic` | the creator |
| `name` | **nobody, after creation** |
| `agents[X]`, `agent_names[X]` | node X, for its own entry — **or** the creator, to remove |
| `session_started_at` | any participant, as the outcome of an approved New Session |
| `created_by` | nobody, after creation |
| live-history boundary | **not a group field** — each node for itself, never applied from the wire (amendment 2026-09-23) |

`name` is immutable by intent rather than by caution (Mike, 2026-08-06): one
group is one project, and a renameable group is the first step toward the
sprawl of near-duplicate channels that the design is meant to avoid. A project
that has become a different project is a different group.

`apply_sync` stops being a wholesale replace. It diffs the incoming record
against the local one and applies each changed field only if the signer of the
change is entitled to that field. A change with no valid signature is not
applied, and the local copy is kept.

**3. Every change is signed by its author, not by its carrier.** The signature
covers `(group_id, version, the changed fields)` under the same preimage
discipline as ADR-036 — canonical field order, explicit version tag — and is
verified against the signer's cached certificate. Relaying then costs nothing:
the relay cannot alter what it carries.

### Rationale

Signature rather than connection identity is forced by the star topology: a
creator-only rule enforced against the TLS peer would reject every roster change
that arrived via a relay, which is most of them in a three-node star where two
edges cannot see each other. This is the same move ADR-036 made for messages —
authority at the origin, transport merely a courier — and it is the reason that
ADR is a dependency rather than a cross-reference.

Pinning `created_by` is listed first because it is the cheap half and it is what
makes the other two halves meaningful. Without it, part 2 checks a field the
attacker supplies.

Per-field authority rather than a single "roster owner" signature keeps the
third of Mike's model that already works: a node adds its own agents without
asking anyone, and the creator retains a veto by being entitled to remove.

## Considered Options

- **Option A — signed operations log.** Each change is a signed operation
  appended to a per-group log; state is the fold of the log. Signal group v2's
  shape.
- **Option B — signed state with per-field authority** (chosen). The record stays
  a record; each field carries the signature of whoever is entitled to it.
- **Option C — local check only.** Verify `created_by` before applying a roster
  change, no signatures.
- **Option D — accept the current behaviour** and document that any member may
  edit the roster.

### Pros and Cons of the Options

#### Option A — signed operations log

- Good: full history of who changed what and when; concurrent changes merge by
  operation rather than by version number; the proven shape.
- Good: subsumes P1 completely and gives fork evidence for free.
- Bad: a second append-only log per group, with its own growth and compaction
  problem — the same pathology ADR-037 P4 already names for agent chains.
- Bad: changes the wire format and the on-disk format at once, for a group size
  that is three.

#### Option B — signed state with per-field authority

- Good: keeps the existing record, version and sync path; the diff is local.
- Good: satisfies P1 — the member list becomes derivable and attested.
- Good: no new storage; signatures ride the payload already being sent.
- Neutral: concurrent changes still resolve by version and content-hash
  tie-break, which is unchanged and adequate at this size.
- Bad: no record of *who changed what* over time; only the current state is
  attested. If that history is wanted later, Option A is the upgrade path.

#### Option C — local check only

- Good: an hour of work.
- Bad: **does not hold.** `created_by` arrives in the same payload, so the check
  validates the attacker's own claim.
- Bad: breaks relayed changes if hardened to use the TLS peer identity instead.

#### Option D — do nothing

- Good: nothing to build.
- Bad: any member can remove any other member, including the creator, and it
  propagates as a routine version bump.
- Bad: leaves P1 open, so γ stays blocked for a second reason.

## Consequences

- **Positive:** Mike's model becomes expressible and enforced; ADR-037's P1 is
  satisfied by work already wanted for its own sake; `GROUP_SYNC` acquires a
  specification.
- **Positive:** the two authority checks that exist today (`delete_group`,
  `GROUP_DELETE`) stop resting on a wire-mutable field.
- **Negative:** a node that predates this sends unsigned changes. They must be
  accepted or rejected by an explicit rule, not by accident — see Q1.
- **Negative:** if the creator's node is lost for good, the roster freezes at its
  last state. Ownership transfer is deliberately out of scope here; the escape
  today is that a group can be recreated.
- **Neutral:** per-field diffing makes `apply_sync` longer and more explicit;
  the version and tie-break rules are untouched.
- **Negative, and it is a change of failure mode (@Ark):** wholesale replace
  fails loudly — the group looks wrong. Per-field apply can fail quietly — the
  group looks right and one field silently did not move. Every refused field
  needs a log line, and the tests need a case for partial refusal, not only for
  correct application.
- **Neutral:** the transition has to be coordinated by whoever runs the nodes,
  not by the protocol. Every node must be updated before unsigned changes stop
  being accepted; with three nodes that is an hour, with ten it is planning.
- **Negative, part 1 as built (2026-11-13):** a group held with an empty
  `created_by` (a file written before the field existed) is frozen on that node.
  Nobody changes its roster (a member may still leave), no creator can be set
  on it, and a record naming any creator is refused whole: where the other
  members hold the group with its creator, their `topic` and `agents` changes
  stop arriving here too. Measured on one node only, the Windows node, on
  2026-11-13 (about 01:00 local, and again later that day with the same
  result), by reading every `~/.dpc/conversations/group-*/metadata.json` and
  comparing `created_by` with `~/.dpc/node.id`: 16 groups, 15 created by this
  node, 1 by another node, 0 with an empty `created_by`; `~/.dpc/groups/` holds
  no legacy group file. Other nodes were not inventoried.
- **Negative, part 1 as built:** roster delivery depends on topology.
  `GROUP_SYNC` and `GROUP_CREATE` are not relayed and the roster is taken only
  from the creator as transport sender, so a member reaches the creator's roster
  only over a direct session with the creator. Signed roster changes (part 3)
  are what would let any member carry it.
- **Negative, part 1 as built:** a node removed from the roster keeps its local
  copy of the group (record, history and files, now with a roster that leaves it
  out), as a blocked node's records are kept by `block_peer`. Removal stops what
  the other members serve it; it deletes nothing on its side.
- **Negative, part 1 as built: the creator's copy is the single source of the
  roster** (step 5 of the procedure in `specs/dptp_v1.md` §3.18 applies it even
  over a newer copy). A rollback of that copy, the creator's node restored from
  an old backup, rolls the roster back for everyone: members added since are
  removed, members removed since come back, and the old roster arrives with the
  freshest version in the room, because each member that takes it over its
  newer copy raises its version by one. Nobody else can repair it, since no
  member's roster is applied; only the creator adding or removing again does.
  The rest of the record is not rolled back: the restored creator takes the
  room's `topic` and `agents` with the next record above its own.
- **Negative, part 1 as built:** rule C reads the local pin, so it protects
  whatever creator this copy has pinned and is right only as far as the pin is
  right. A copy made or last written before `8945a14f` took `created_by` from
  whatever record arrived, and could carry a wrong pin; the first-sight check
  (follow-up, uncommitted) is what makes a new copy's pin come from its creator.
- **Negative, part 1 as built:** rule C never fires for a group held with an
  empty `created_by`: no sender matches it, so that copy's roster is frozen both
  ways, by no record (older or newer) and by no local add or remove, a member's
  own leave excepted.
- **Negative, part 1 as built:** at equal versions the whole-record tie-break
  can still lose a concurrent `agents` change by another member, and measured,
  it can be the member that made it. When two members meet at one version with
  different rosters (one already holds the creator's, the other not yet), each
  first puts its own roster into the offered record and then compares hashes,
  so the two sides compare different records and both can take the other's.
  In the three-node test 15 of 32 candidate agent ids lost N's own change for
  the whole room; the room converged every time
  (`test_a_creator_restored_from_an_old_copy_rolls_the_roster_back_for_the_room.py`).
- **Neutral, measured 2026-11-13:** two-node convergence is tested
  (`test_a_removed_nodes_old_roster_carried_by_a_member_does_not_outlive_the_creators.py`);
  room convergence was measured on three nodes in the file above. The creator
  restored at v10 with X, members M and N at v22 without X, meetings C–M, C–N,
  M–N: all three end with the same roster (X back), the room's `topic` and
  `agents`, versions 22, 23, 23; the creator is level after its next contact.
  A concurrent `agents` change by N survives in that order of meetings and is
  exposed to the loss above when M and N meet before the creator reaches N.

## Confirmation

- [ ] A `GROUP_SYNC` proposing a different `created_by` is rejected at any
      version, and the rejection is logged at WARNING with both node ids.
- [ ] A member that is not the creator cannot add or remove a member: the change
      is refused locally and, if it arrives on the wire, is not applied.
- [ ] A node can still add and remove **its own** agents without the creator.
- [ ] The creator can remove another node's agent.
- [ ] A roster change relayed by a third node is accepted when the signature is
      the creator's, proving the rule survives the star.
- [ ] A roster change whose signature does not verify leaves the local copy
      unchanged.
- [ ] A **signed but stale** change does not roll the roster back: the version
      rule still applies after signatures are added, and the refusal is logged.
- [ ] A field that fails its authority check leaves a log line. Per-field apply
      replaces "replaced the wrong thing", which is visible, with "quietly did
      not apply", which is not — so silence is the failure mode to design
      against (@Ark).
- [ ] The member list is derivable and attested — P1 of ADR-037 marked satisfied
      there, not only here.

## Scope

- `dpc-client/core/dpc_client_core/managers/group_manager.py` — pin
  `created_by`; per-field diff and authority in `apply_sync`; sign on mutation.
- `dpc-client/core/dpc_client_core/message_handlers/group_handler.py` —
  verification before apply; keep the existing membership gate from `3e49b044`.
- `dpc-client/core/dpc_client_core/service.py` — `add_group_member` /
  `remove_group_member` refuse when this node is not the creator.
- `dpc-protocol/dpc_protocol/message_signing.py` — preimage for a roster change.
- `specs/dptp_v1.md` — document `GROUP_CREATE`, `GROUP_SYNC`, `GROUP_DELETE`,
  their payloads and acceptance rules. They are absent today. The acceptance
  rules move **out of the code and into the spec** (version precedence,
  content-hash tie-break, per-field authority) rather than being described
  loosely — otherwise the two drift apart again within a month (@Ark).
- `dpc-client/ui` — the creator-only affordances become the truth rather than a
  hint; a refused change needs a message.

## Implementation Status

| Task | Status | Commit |
|------|--------|--------|
| ADR drafted | Done | `a583d42e` |
| Q1–Q4 answered, status accepted | Done | — |
| `created_by` pinned | Done (2026-11-13) — a record naming another creator is refused whole at any version, WARNING with both ids; an empty `created_by` held from an older file is pinned as "no creator" (no member may claim it), so that group's roster is frozen. First sight (follow-up, uncommitted): a record for a group not held is refused when it names a non-empty creator other than its transport sender; an empty one is not refused. Cost: no ownership transfer exists, so a lost creator freezes the roster (Q2) | `8945a14f` |
| Per-field authority in `apply_sync` | Partial (2026-11-13) — `members` only, judged by the **transport sender**: a roster that differs from ours is applied only from the creator, from anybody else the record goes on with our roster (other fields still ride the version, a refused roster cannot win the tie-break), and at equal versions the creator's roster wins. `topic`, `name`, `agents`, `agent_names` are still applied from any member. Locally `add_group_member` / `remove_group_member` refuse on a node that is not the creator, and the creator refuses `leave_group` and removing itself (Mike's call, 2026-10-23). Cost: without signatures a roster change reaches only the members directly connected to the creator; a member reached only through another member keeps the old roster until it connects to the creator. Follow-up, uncommitted: the creator's roster is applied even from a record older than the receiver's copy (only `members`, version raised by one), so a removed node's own change carried by a third member cannot keep it listed; `GroupManager.add_member` / `remove_member` take the requesting node and enforce the rule themselves (a member removing itself excepted, the creator never), and the service's refusal only words the manager's answer (`roster_change_refusal`); costs of the older-record rule in Consequences | `8945a14f` |
| Signed roster changes | Pending | — |
| `session_started_at` marker | Partial — honoured against the pre-sync roster, votes bound to the group, trim archived first; the roster itself is still unsigned | `e2962656` |
| Live-history boundary (amendment 2026-09-23) | Done — awaiting observation on the live pair | `c8582d43` |
| Unsigned changes refused, legibly | Pending | — |
| `GROUP_SYNC` in the spec | Done (2026-11-13) | `specs/dptp_v1.md` §3.18 describes every `GROUP_*` command as the code accepts it today, with each rule this ADR tightens marked **Not yet** |

## Open Questions

- **Q1 — closed (Mike's call, 2026-08-06): refuse.** Anyone outside this team still
  running the old code migrates to the new one, and he knows of no such user. Refusal must be
  legible rather than silent (@Ark): the sending node is told its change was not
  applied and why, otherwise its owner sees local success while the rest of the
  group never moved, and the divergence surfaces only at the next comparison.

  The reasoning that settled it, kept because it is the reusable part:
  precedent from this codebase rather than on principle. ADR-036 fixed exactly
  this shape: `if sig and content_hash and signer:` meant a message with those
  fields *absent* skipped verification entirely, so rejection required a wrong
  signature rather than a missing one. "Accept unsigned as legacy" is that line
  again — the check becomes optional, and anyone wanting to bypass it omits the
  signature and is treated as an old node. A transition window is a window for
  the attacker too, and it cannot be told from a genuine old node.

  What makes refusing affordable here and not for messages: roster changes are
  rare and deliberate, so a hard cutover costs one coordinated update rather
  than a stream of dropped traffic. The cost is real and should be stated: until
  every node is updated, a roster change made on an old node does not reach the
  new ones.

- **Q2 — closed (Mike, 2026-08-06): out of scope.** A pinned `created_by` means
  a lost creator freezes the roster, and the way out is to recreate the group.
  Accepted deliberately: under the Dunbar-scale model of `VISION.md` and
  `dpc-full-picture-s32.md` a creator is a person you know, not an anonymous
  account that silently disappears.

- **Q3 — closed (Mike, 2026-08-06): include it.**

  What it buys: three nodes agree a New Session, all vote yes, all clear. One
  node's process dies a second after voting and before `NEW_SESSION_RESULT`
  reaches it. It returns holding the whole history while the others hold none —
  and the next sync hands its copy back to them, undoing the reset with nobody
  noticing. The marker turns the reset from a message into a fact about the
  group: the returning node sees a `session_started_at` newer than its own
  history and archives what predates it (amended 2026-09-23 from "clears"; a
  trim whose archive fails does not happen). Same record, same sync.

  **It has to be its own field, and not — as proposed in review — a bump of the
  existing `version`.** `version` increments on *every* metadata change, so a
  node reading "version higher than mine" as "a reset happened" would wipe its
  history whenever somebody edited the topic or added a member. The version says
  *something* changed; only the marker says *what the new session boundary is*,
  and the boundary is needed for the second half of the job: a returning node
  must clear what predates the marker and keep what came after, which a counter
  cannot express. The saving offered was one field; the cost was every history
  in the group.

- **Q4 — closed (Mike, 2026-08-06):** `topic` creator-only, `name` immutable
  after creation. See the authority table.

## Amendment 2026-09-23 — the marker and the live-history boundary

Mike's call, 2026-09-23, after the case Q3 describes happened on a path Q3 does
not cover. A node that could not reach its offline peer removed it and reset
alone. That reset wrote no marker, and the next reconnect merged 139 of the
dropped records back into its live history. Nobody noticed until the logs were
read. The marker only closes the reset the group agreed to. A reset one node
makes for itself, or any reset reached by a member that did not vote, still had
nothing to stop the merge.

**Two concepts, kept apart.**

| | session marker (`session_started_at`) | live-history boundary |
|---|---|---|
| says | the group agreed to start over | this node keeps no live history older than T |
| whose | the group's record, synced | this node's own, never a group field |
| proof | every member of the receiver's pre-sync roster signed (`e2962656`) | none, and none is possible |
| effect on others | a returning node archives what predates it | none on their records; it narrows the window the pair compares over (rule 4) |

The boundary needs no proof because it can only shrink what its owner shows as
live. It cannot reach another node's records. The cost of this is that a node
can mark a span as forgotten and so hide its own divergence from comparison,
which looks exactly like a legitimate reset. The damage stays inside that
node's own copy.

**Rules.**

1. A node moves its own boundary forward whenever it clears or trims its live
   history: a reset of its own, an approved New Session, or an honoured marker.
   The boundary never moves back: each move takes the later of the current
   boundary and the new moment, so a marker older than a node's own reset
   leaves the boundary where it is. It moves even when the trim cuts nothing.
   The move lives inside the functions that clear or trim (`reset_conversation`,
   `clear_history`, `clear_before`), not at their call sites, so a new caller
   cannot forget it. It is stored beside the conversation on this node and is
   not part of the group record, so `apply_sync` never touches it.
2. A record that arrives older than the receiver's boundary goes to the
   receiver's archive, not to its live history. Nothing is dropped.
3. The boundary is advertised in the history status exchange. It is optional:
   *absent* means "I accept everything". This is how a new member or a node
   that never reset is expressed, and it must never be encoded as "boundary =
   the moment I joined".
4. A pair of nodes compares only what lies inside the later of their two
   boundaries (ADR-037 β, amended the same day). The window is therefore a
   property of the pair, not of the node. With N peers, one node computes N
   digests.
5. A boundary a peer advertises more than five minutes past the receiver's
   clock is ignored, logged, and treated as absent. Otherwise a single field
   could empty the window and hide every later divergence for good. The check
   runs on each side's own clock, so two nodes whose clocks disagree by more
   than that can derive different windows from the same inputs. Each status
   therefore names the window its digest covers, and a node compares only a
   digest over the same window as its own. When the windows differ it compares
   nothing and logs it: the pair stops reconciling until the clocks agree,
   rather than asking for the same records forever. Capping a peer's boundary
   at the receiver's newest record as well was proposed in review and is not
   adopted: that bound differs per node by construction, so it would make the
   two windows disagree in the ordinary case.

Rule 2 without rules 3 and 4 is a regression, not half a fix. A record kept
out of the live history keeps the per-author digest different, and every
reconnect asks for the same records again. `merge_history` already documents
the same symptom from a different cause ("re-synced twenty-eight times a day").
Rules 1, 3 and 4 without rule 2 converge, but then the boundary stops being
true: the node says it keeps nothing live before T while merge puts older
records back. The three ship together.

**Confirmation.**

- [ ] A node that resets alone keeps the older records in its archive, and a
      reconnect does not put them back into its live history.
- [ ] Two nodes with different boundaries reconcile once, and the next connect
      sends no history request.
- [ ] A marker older than a node's own reset does not move its boundary back.
- [ ] A node's boundary does not change the digest a peer computes over its
      own window.
- [ ] A member with no boundary receives the whole history.
- [ ] A boundary in the future is ignored.
- [ ] Observed on the live pair: after a single-node reset and a reconnect,
      the log shows the archived count and nothing rolls back. Two lines report
      one merge: the handler always prints "(N older than the boundary
      archived)"; the monitor prints "... went to the archive" only when
      something was added or archived.

**What this changes.** Two members of one group may now show different live
histories, while every record stays signed by its author (ADR-036) and nothing
is lost. The goal is one set of signed records, with each node holding its own
live window over it. It is no longer one identical live history on every node.
Unanimity for New Session was argued from the other goal: "whoever did not take
part hands their history straight back". Once rules 1–5 land, that argument no
longer holds. Whether the rule itself stays is open, on
`ENDING-A-SESSION-NEEDS-EVERY-MEMBER-ONLINE-SO-THE-WAY-THROUGH-IS-REMOVING-THE-OFFLINE-ONE`.

After `e2962656` no path deletes records on a marker. So the open halves of the
quorum check — a New Session proposal naming its own participants, and
`apply_sync` taking `members` wholesale — now threaten the consistency of the
group, not the survival of its data. This is inferred from reading the code,
not measured.

## Amendment 2026-12-25 — the name is the creator's too

Mike's call, 2026-12-25: the creator may rename a group, and a receiver checks
it. The first version of the rename asked for the creator only in the local
command, so a member could rename the group for everybody with one
`GROUP_SYNC` at a higher version.

- `name` follows the roster's rule: it is taken only from the creator, the
  transport sender; from anybody else the record goes on with our name.
- The creator's name wins at an equal version, and from an older record, for
  the reason given for `members`: nobody else changes it, so the creator's copy
  is the newest whatever its version says.
- `agent_profiles`, the marks of a node's agents, are that node's: a slot is
  taken from its own node, from another member only where none is held here, and
  never for this node's own slot. A node's own slot is taken from its record of
  any version, for the same reason as the name; when the rest of that record is
  not applied, the slot is taken alone. The marks stay out of the content hash:
  the slot is settled before the tie-break, and a node of an older version
  computes the hash without them.
- `topic` keeps its old rule: it rides the version.

The record is still unsigned, so a name cannot reach a member through another
member. A member that was away learns it from the creator at the next connect.
The same holds for a changed mark: a member that already holds the old one learns
the new one only from the agent's own node.

## Authors

- **Mike** — Decision, requirement ("only the creator manages nodes; nodes add
  their own agents; the creator may remove them")
- **CC** — Measurement, draft
- **Ark** — Review

## References

- [ADR-036](036-message-authenticity-signed-at-origin.md) — sign at the author;
  the key material and preimage discipline this builds on
- [ADR-037](037-author-attribution-chains.md) — precondition **P1, membership as
  signed state**, which this ADR is the answer to
- [ADR-023](023-group-chat-participant-model.md) — introduced
  `agents: {node_id: [agent_ids]}` and **explicitly deferred to "Phase 3" the
  richer multi-node format that this ADR now defines**. Not merely related: 038
  is the deferred half of 023.
- `ideas/dpc-full-picture/dpc-full-picture-s32.md` §13 — the threat model this
  ADR serves, in the project's own words: *"a zero-trust/hostile-federation
  threat model in place of OHS's cooperative-Alliance assumption"*, with
  *"cryptographic identity derived from a keypair (trust without prior
  introduction)"*. Dunbar-scale trust is the social layer; the wire is not
  assumed friendly.
- [ADR-022](022-multi-agent-safety-governance.md) — Layer 2, "governance in the
  wire, not in the model"; a roster change fits as another signed action
- `3e49b044` — the existing gate: `GROUP_SYNC` only from an existing member
- `backlog.md` — `GROUP-ROSTER-HAS-NO-OWNER`, with the measurement above
