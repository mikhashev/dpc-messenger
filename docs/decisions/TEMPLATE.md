# ADR Template

> **Source:** Synthesized from MADR 4.0 (github.com/adr/madr), Crocker's RFC 3 philosophy,
> and 26 DPC project ADRs (ADR-001 through ADR-026).
>
> **Principles:**
> - Crocker (RFC 3) — minimum viable ADR = Context + Decision (+ Rationale subsection). Everything else is optional.
> - MADR 4.0 — structured option analysis, Confirmation, machine-readable metadata.
> - DPC project — Authors with P13 workflow roles, Scope for implementation, live Implementation Status.
>
> **Do NOT create separate template files** (full/minimal/bare). One template, optional sections marked `<!-- optional -->`.

---

## YAML Front Matter

Always present, even for lightweight ADRs. Machine-readable metadata for tooling.

```yaml
---
adr: NNN
title: "Title in imperative mood"
status: proposed | rejected | accepted | implemented | deprecated | superseded-by-NNN
date: YYYY-MM-DD
axis: collective | knowledge | network | honesty | reach   # which direction this serves; two allowed
deciders: [Mike]                    # Who makes the final call
consulted: [Ark, CC]                # SMEs who provided input (two-way)
informed: []                        # People to notify post-decision (one-way)
depends_on: [ADR-NNN]               # This ADR requires that one first
related: [ADR-NNN]                  # Cross-references
supersedes: [ADR-NNN]               # If replacing a previous ADR
session: SNN                         # Traceback to source session
<!-- TODO: add `tags` to YAML for tooling-driven conditional validation (e.g. tags: [security] → Confirmation required) -->
---
```

### Status Lifecycle

```
proposed → accepted → implemented → deprecated → superseded-by-NNN
proposed → rejected
```

`implemented` says what `accepted` cannot: the decision is not only agreed but built. It was
already in use in two ADRs before it was written down here, and `build.py --check` validates
against these five words plus `superseded-by-NNN` (2026-08-10).

**Keep the field to one token.** A qualification — "implemented (opt-in per agent, default
off)" — belongs in the body or in Implementation Status; the front-matter field is the
machine-readable one, and the checker warns when it carries more than the word.

### `axis:` — which direction the decision serves

One of `collective` (personal → collective), `knowledge` (passive → collaborative),
`network` (local → networked), `honesty` (that our own numbers mean something) or `reach`
(that somebody outside can find and use this). Two are allowed and sometimes necessary —
ADR-041 is the compute axis and the honesty loop at once. Vocabulary and reasoning:
[BACKLOG_FORMAT.md §4a](../BACKLOG_FORMAT.md).

**A decision whose status is `accepted` or `implemented` must carry one**, and
`build.py --check` refuses it otherwise. This is invariant И1 of Protocol 13 rule 13: a
decision is not accepted until it is reachable from the plan. `proposed` is exempt — that
is the point of the rule, since naming the direction is part of accepting. The escape is
the status the lifecycle already has: a `superseded-by-NNN` decision belongs to no current
direction and is not asked for one — no sixth spelling of the word was invented for it.

Measured the day it landed, 2026-09-01: 41 ADRs, 15 with front matter, 14 of those
`accepted`/`implemented` and every one of them refused for the missing field. None was a
historical orphan, so the check's first run said something true rather than shouting.

---

## Sections

<!-- required -->
## Context and Problem Statement

Why are we making this decision? Background + problem. One paragraph minimum.

> **Crocker minimum:** If you write nothing else, write this + Decision + Rationale.

<!-- optional -->
## Decision Drivers

Explicit list of forces, constraints, and requirements driving this decision.
Making these visible helps reviewers understand the reasoning without digging through Context.

- **Driver 1:** Description
- **Driver 2:** Description

> **Tip:** If drivers are simple and obvious from Context, you may skip this section.
> For complex or controversial decisions, this section is strongly recommended.

<!-- required, for every weight; also for an amendment -->
## Prior art outside our engine

Mike's call, 2026-11-17. Written in the plan, before the ADR or the amendment. It applies
to an amendment as much as to a new record. Why: ADR-044 (KV snapshots) was designed
without a look at LMCache, vLLM or SGLang, although an article under
`ideas/dpc-research/articles` had cited LMCache and CacheBlend since 2026-08-18; ADR-040
ruled those engines out, and their whole ecosystem dropped out of view with them.

- **(a) The project's own reading:** `rg --no-ignore` over `ideas/dpc-research/articles`
  (gitignored, so plain search tools miss it). A contributor outside the core team does not
  have this folder; (b) and (c) are what they owe.
- **(b) The topic, not tied to our engine** (llama.cpp / Strata): how other serving
  systems, papers and projects solve the same problem.
- **(c) One line per finding:** what we take, or why not, with the source address (URL or path).

"Nothing found" must name where it was searched: the path or query, and the date.

<!-- required -->
## Decision

What we decided. Clear one-liner first, then details.

### Rationale

Why this option over alternatives. Required — the core value of an ADR is captured here.

<!-- optional -->
## Considered Options

List of alternatives evaluated. Brief description of each.

- **Option A:** Description
- **Option B:** Description
- **Option C:** Description

<!-- optional -->
### Pros and Cons of the Options

Per-option detailed analysis. Separate from Considered Options to allow lightweight ADRs
(L1 options list + L2 decision) without the heavy per-option breakdown (L3).

#### Option A

- Good: ...
- Neutral: ...
- Bad: ...

#### Option B

- Good: ...
- Neutral: ...
- Bad: ...

<!-- optional -->
## Consequences

What changes as a result of this decision.

- **Positive:** ...
- **Negative:** ...
- **Neutral:** ...

<!-- conditional: REQUIRED if ADR touches security, auth, data integrity, or breaking changes -->
<!-- optional otherwise -->
## Confirmation

How to verify that the decision was implemented correctly.
This is **compliance**, not progress — it answers "is it right?" not "is it done?".

- [ ] Compliance criterion 1
- [ ] Compliance criterion 2

<!-- optional -->
## Scope

Concrete files, modules, or systems affected by this decision.
Serves as implementation checklist.

- `path/to/file.py` — description of change
- `path/to/other.ts` — description of change

<!-- optional -->
## Implementation Status

Live document. Update as work progresses. Not a snapshot — this section evolves.

| Task | Status | Commit |
|------|--------|--------|
| Task 1 | Done | `abc1234` |
| Task 2 | In Progress | — |
| Task 3 | Pending | — |

<!-- optional -->
## Open Questions

Unresolved issues. Include who is responsible for resolving each.

- **Q1:** Description — @who
- **Q2:** Description — @who

<!-- optional, for P13 multi-agent ADRs -->
## Authors

Workflow roles per Protocol 13. Not a replacement for `deciders/consulted/informed` in YAML —
that's stakeholder communication, this is who did what in the process.

- **Mike** — Decision
- **Ark** — Analysis, Draft
- **CC** — Implementation

<!-- optional -->
## References

- `[ADR-NNN](NNN-title.md)` — related decision
- `knowledge/topic.md` — background knowledge
- `abc1234` — relevant commit
- [External link](https://...) — source material

---

## Quick Reference: What to Fill by Decision Weight

| Weight | Context | Drivers | Decision+Rationale | Options | Pros/Cons | Consequences | Confirmation | Scope | Impl Status |
|--------|---------|---------|-------------------|---------|-----------|-------------|-------------|-------|------------|
| **Light** | required | — | required | — | — | — | — | — | — |
| **Medium** | required | recommended | required | recommended | — | recommended | — | — | — |
| **Heavy** | required | required | required | required | required | required | required | recommended | recommended |
| **Security/Critical** | required | required | required | required | required | required | **REQUIRED** | required | required |

---

## Validation

```bash
uv run python tools/backlog/build.py --check
```

The same pass that checks the backlog reads `docs/decisions/` (ADR-039 item 6: one
validator, two formats). It is stdlib-only and structural — not markdownlint, and there is
no pre-commit hook; the maintainer running it is the enforcement point.

What it refuses:

- a filename that is not `NNN-kebab-title.md`, or two files claiming one number;
- front matter absent, **from ADR-027 on** — 001–026 predate this template and only warn,
  the same migration policy the backlog format uses for its own cutoff;
- `adr:` disagreeing with the number in the filename — that one refuses at any number,
  because a citation then lands on neither file;
- a missing `adr` / `title` / `status` / `date`, a `status` outside the five words above,
  a `date` that is not `YYYY-MM-DD`;
- no `## Decision` section — Context + Decision is the Crocker minimum.

What it warns about: `depends_on` / `related` / `supersedes` pointing at a decision that is
not a file, and a `status` carrying a qualifier.

Rules are watched to fire against `tools/backlog/adr_fixture/` — one deliberate violation
per rule plus one clean decision that must produce nothing:

```bash
uv run python tools/backlog/build.py --check tools/backlog/adr_fixture/fixture-backlog.md
```
