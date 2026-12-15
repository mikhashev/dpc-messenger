# Contributing to D-PC Messenger

Thank you for looking. This page is everything you need to send a change.

## Before you start

- **Small fixes** (a bug, a typo, a broken link, a missing test): open a pull request directly.
- **Anything larger** (a new feature, a protocol change, a new dependency): open an
  [issue](https://github.com/mikhashev/dpc-messenger/issues) or a
  [discussion](https://github.com/mikhashev/dpc-messenger/discussions) first, so the approach
  is agreed before you write the code.
- Looking for something to do? Issues labelled
  [`good first issue`](https://github.com/mikhashev/dpc-messenger/labels/good%20first%20issue)
  are small and self-contained.
- **Security problems:** do not open a public issue. Write to the address in
  [LICENSING.md](LICENSING.md#getting-help) under "security vulnerabilities".

## Branches

Work lands on **`dev`**; **`main`** only moves at a release. Open your pull request against
`dev`.

## Set up and run the tests

Installation for Windows, macOS and Linux is in [QUICK_START.md](QUICK_START.md). Then:

Each block starts from the repository root.

```bash
# Python backend
cd dpc-client/core
uv sync                       # base install; extras are listed in QUICK_START.md
uv run pytest                 # if "uv trampoline failed", use: uv run python -m pytest
```

```bash
# Protocol library
cd dpc-protocol
uv sync && uv run --with pytest python -m pytest   # pytest is not a dependency here
```

```bash
# Desktop UI (Tauri + SvelteKit)
cd dpc-client/ui
npm install
npm run check                 # type check
npm test -- --run             # unit tests (vitest)
```

CI runs the backend and protocol suites on Ubuntu for every pull request
([tests.yml](.github/workflows/tests.yml)). The code runs on Windows, Linux and macOS: use
`pathlib.Path` for paths and do not rely on one platform's behaviour.

A fix comes with a test that fails without it. Add a second test on a neighbouring input
(another separator, another order, an empty or boundary value), so the fix cannot break the
case next to the one reported.

## Commits

- **Sign off every commit** with `git commit -s`. It adds a line
  `Signed-off-by: Your Name <your@email>`, which certifies the
  [Developer Certificate of Origin 1.1](https://developercertificate.org/): that you wrote the
  change or otherwise have the right to submit it under the project's license. A check on the
  pull request refuses commits without it. The e-mail in that line has to be the one the
  commit carries (`git config user.email`); a commit made in GitHub's web editor carries your
  private `…@users.noreply.github.com` address, and there a sign-off under the same name as the
  commit's author is accepted. Forgot? `git commit --amend -s` for the last
  commit, or `git rebase --signoff dev` for all of them, then force-push your branch.
- **Write in English**, in the form the history already uses:
  `fix(chat): an agent reply stays in the chat it was sent from`. Prefixes: `feat`, `fix`,
  `docs`, `test`, `refactor`, `perf`, `chore`. The body says why, in a few lines.
- **Write `issue #12` or `PR #12`**, not a bare `#12`.
- **No private data** in code, tests or messages: no real IP addresses, e-mail addresses,
  keys, or home paths with a user name. Tests use the RFC 5737 documentation addresses
  (`192.0.2.x`, `198.51.100.x`, `203.0.113.x`).

The same rules run as git hooks; to have them check your commits locally:

```bash
git config core.hooksPath tools/git-hooks
```

## License of your contribution

No CLA and no copyright assignment. Your contribution is licensed under the license of the
component it changes (AGPL v3 for `dpc-hub/`, GPL v3 for `dpc-client/`, LGPL v3 for
`dpc-protocol/`, CC0 for `specs/`; everything else in the repository is under GPL v3, the
repository's [LICENSE](LICENSE)), and you keep your copyright. Details:
[LICENSING.md](LICENSING.md#contributing).

## How the project thinks

A change is read top-down: [VISION.md](VISION.md) says why the project exists,
[ROADMAP.md](ROADMAP.md) what comes next, a decision record in
[docs/decisions/](docs/decisions/) how a question was settled, and only then the code, what it
does at run time and its logs. A pull request that changes behaviour names the decision it
follows, or opens the question in an issue first. Use the project's words: look a term up in
[docs/GLOSSARY.md](docs/GLOSSARY.md) before you name a file, a function or a setting.

**Proposing a decision.** Anyone can propose an architecture decision record: discuss the idea
in an issue or a discussion first, then open a pull request with a new file written from
[docs/decisions/TEMPLATE.md](docs/decisions/TEMPLATE.md) with `status: proposed`. The maintainer
accepts it (`proposed → accepted`) and fixes its number when it is merged, so two proposals
never collide on one.

**Tasks.** Work that is open to everyone is in
[GitHub Issues](https://github.com/mikhashev/dpc-messenger/issues). The team keeps its own
working board in a local, untracked `backlog.md`; the format
([docs/BACKLOG_FORMAT.md](docs/BACKLOG_FORMAT.md)) and the tool that renders and checks it
([tools/backlog/build.py](tools/backlog/build.py)) are in the repository, so you can keep a
board of your own the same way. [ROADMAP.md](ROADMAP.md) is generated from the team's board.

**Developing D-PC inside D-PC.** The project is built the way it is meant to be used: a person
and several AI agents in one D-PC group chat, under the roles of
[Protocol 13](protocol-13-public.md) (an agent that executes, an agent that reviews, a human
who decides). An agent running outside D-PC (a coding assistant in your terminal or editor)
joins the group through the bridge described in
[docs/agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md](docs/agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md);
[dpc-client/core/cc_cron_prompt_public.md](dpc-client/core/cc_cron_prompt_public.md) is a
starting prompt for it. You do not have to work this way to contribute, but you can.

## Where things are

The architecture in one page is [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); the project's
words, each pointing at the document that owns it, are in [docs/GLOSSARY.md](docs/GLOSSARY.md);
decisions are one file each in [docs/decisions/](docs/decisions/); the wire protocol is
[specs/dptp_v1.md](specs/dptp_v1.md).
