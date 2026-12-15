"""Turn a board entry into a GitHub issue, checked for what must stay inside.

    build.py issue NAME                          # print a draft and every finding in it
    build.py issue NAME --from-file=draft.md     # check a cleaned draft; exit 1 on a finding
    build.py issue NAME --from-file=draft.md --publish --by=CC [--label=a,b]

The board is written for the team: it links other entries, cites chat messages, names
agents and gitignored files. An issue is read by a stranger. So the draft is printed with
its findings, a person rewrites it for that reader, and only a draft with no finding left
can be published. Publishing opens the issue with `gh` and records its address on the entry
through `build.py append`, and an entry that already records one is refused.

Kept out of build.py on purpose: build.py is the stdlib-only board tool other projects use;
this one needs `gh` to publish and reads the private-data check from tools/git-hooks/ when
the repository has it (DPC Project team chat 146-147, 2026-12-15).

Draft file format: the first line `# <title>`, the rest is the body.
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "tools" / "git-hooks"
DEFAULT_LABEL = "good first issue"
RECORD = "GitHub issue:"

ENVELOPE = re.compile(r"\s*\((?:CRITICAL|HIGH|MEDIUM|LOW|RESEARCH|—),[^()]*(?:\([^()]*\)[^()]*)*\)\s*$")
FIELD = re.compile(r"^- \*\*(?P<name>[A-Z][A-Za-z ]+)[.:]\*\*\s*(?P<text>.*)$")
PUBLIC_FIELDS = (("Observed", "What happens"), ("First step", "What to do"),
                 ("Acceptance", "Done when"))

# What a stranger cannot open or should not see. Each is (finding, pattern).
INTERNAL = (
    ("the private board", re.compile(r"\bbacklog(?:_closed)?\.md\b")),
    ("a gitignored folder", re.compile(r"(?<![\w.-])(?:ideas|audit|sprint-logs)/")),
    ("a private repository", re.compile(r"\bdpc-(?:library|research)\b")),
    ("a link to another board entry", re.compile(r"\[\[[^\]]+\]\]")),
    ("a team chat reference", re.compile(r"\b(?:team|group) chat\s+#?\d+|\bDPC Project #?\d+", re.I)),
    ("a session id", re.compile(r"\bS20\d\d-\d\d-\d\d(?:\.\d+)?\b|\bS\d{2,3}\b")),
    ("an absolute path", re.compile(r"(?<![\w])[A-Za-z]:[\\/]|(?<![\w~.])/(?:home|Users)/")),
    ("an agent's folder id", re.compile(r"\bagent_(?:[a-z]+_[0-9a-f]{6,}|\d{3})\b")),
)
# The team's members by the names they post under. A stranger needs the decision, not who said it.
INTERNAL_NAMES = ("Mike", "CC", "Anti", "Ark", "Forge", "Zcode", "Johnny", "Muse", "Giga",
                  "Warren", "Iris", "Chado")
NAME = re.compile(r"\b(" + "|".join(INTERNAL_NAMES) + r")(?:_\w+)?\b")
CYRILLIC = re.compile(r"[Ѐ-ӿ]")
PATHLIKE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|md|ts|svelte|js|json|ya?ml|toml|rs|ini|txt))(?::\d+(?:-\d+)?)?\b")


def _hooks():
    """The repository's private-data and commit-message checks, or (None, None) where this
    project has no tools/git-hooks/."""
    if not (HOOKS / "private_data_check.py").exists():
        return None, None
    sys.path.insert(0, str(HOOKS))
    import commit_msg_check
    import private_data_check
    return private_data_check, commit_msg_check


def find_entry(board: str, name: str) -> Tuple[Optional[str], Optional[str], List[str]]:
    """(heading text, section, body lines) of the entry, or (None, None, []) when absent."""
    section, heading, body = None, None, []
    for line in board.splitlines():
        if heading is not None:
            if line.startswith("### ") or line.startswith("## "):
                break
            body.append(line)
            continue
        if line.startswith("## "):
            section = line[3:].strip()
        elif line.startswith(f"### {name}:") or line.strip() == f"### {name}":
            heading = line[4:].strip()
    return heading, section, body


def fields(body: Sequence[str]) -> dict:
    """The entry's `- **Field.** text` fields, each with its continuation lines."""
    out, current = {}, None
    for line in body:
        m = FIELD.match(line)
        if m:
            current = m.group("name").strip()
            out.setdefault(current, []).append(m.group("text"))
        elif current and line.startswith("  ") and line.strip():
            out[current].append(line.strip())
        elif not line.strip():
            current = None
    return {k: " ".join(v).strip() for k, v in out.items()}


def draft(name: str, heading: str, body: Sequence[str]) -> Tuple[str, str]:
    """(title, body) of the issue drawn from the entry."""
    description = heading.split(":", 1)[1].strip() if ":" in heading else heading
    description = ENVELOPE.sub("", description)
    first = description.split(" ", 1)[0]
    # A path or an identifier keeps its case: "Dpc-client/ui/..." names nothing.
    title = description if re.search(r"[/._`]", first) else description[:1].upper() + description[1:]
    if len(title) > 250:
        title = title[:247].rstrip() + "..."
    got = fields(body)
    parts = [f"## {label}\n\n{got[key]}" for key, label in PUBLIC_FIELDS if got.get(key)]
    return title, "\n\n".join(parts) + "\n"


def tracked_files() -> List[str]:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True,
                             text=True, encoding="utf-8", check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return out.splitlines()


def findings(text: str, tracked: Optional[Sequence[str]] = None, deny: Sequence[str] = ()) -> List[str]:
    """`line N: what` for everything in `text` an outside reader must not get."""
    private, commit_msg = _hooks()
    tracked = tracked_files() if tracked is None else list(tracked)
    tails = {"/" + t for t in tracked}
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        if CYRILLIC.search(line):
            found.append(f"line {n}: Cyrillic")
        for what, rx in INTERNAL:
            for m in rx.finditer(line):
                found.append(f"line {n}: {what}: {m.group(0)}")
        for m in NAME.finditer(line):
            found.append(f"line {n}: a team member's name: {m.group(0)}")
        for m in PATHLIKE.finditer(line):
            path = m.group(1)
            # A bare file name is often a runtime file (history.json); only a path with a
            # folder claims a place in the repository.
            if "/" not in path:
                continue
            if tracked and path not in tracked and not any(t.endswith("/" + path) for t in tails):
                found.append(f"line {n}: a file not in the repository: {path}")
        if private is not None:
            found += [f"line {n}: {kind}: {private.mask(value)}"
                      for kind, value in private.findings_in(line, deny)]
    if commit_msg is not None:
        # chat_numbers skips lines that start with '#' (git comments); here those are the
        # title and the section headings, so the marks go and the numbering stays.
        plain = "\n".join(re.sub(r"^#{1,6}\s+", "", l) for l in text.splitlines())
        found += [f"a bare issue number, {hit}" for hit in commit_msg.chat_numbers(plain)]
    return found


def entry_problems(section: Optional[str], body: Sequence[str]) -> List[str]:
    problems = []
    if section and section.upper().startswith("DONE"):
        problems.append(f"the entry is in '{section}', not open work")
    if "First step" not in fields(body):
        problems.append("the entry has no First step, so the issue would not say what to do")
    return problems


def read_draft(path: Path) -> Tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    first, _, rest = text.partition("\n")
    if not first.startswith("# ") or not first[2:].strip():
        raise ValueError(f"{path}: the first line must be '# <title>' with a title")
    return first[2:].strip(), rest.lstrip("\n")


def main(argv: Sequence[str], board_path: Path) -> int:
    opts = {a[2:].split("=", 1)[0]: (a.split("=", 1)[1] if "=" in a else True)
            for a in argv if a.startswith("--")}
    names = [a for a in argv if not a.startswith("--") and not a.endswith(".md")]
    if len(names) != 1:
        print("usage: build.py issue NAME [--from-file=draft.md [--publish --by=WHO [--label=a,b]]]")
        return 2
    name = names[0]
    board = board_path.read_text(encoding="utf-8")
    heading, section, body = find_entry(board, name)
    if heading is None:
        print(f"no entry named {name} in {board_path}")
        return 1
    problems = entry_problems(section, body)
    private, _ = _hooks()
    deny = private.denylist() if private is not None else ()
    if private is None:
        print("note: tools/git-hooks/private_data_check.py is not in this repository; "
              "the private-data check did not run")

    if "from-file" not in opts:
        if "publish" in opts:
            print("--publish needs --from-file: a draft drawn straight from the board is never published")
            return 2
        title, text = draft(name, heading, body)
        shown = f"# {title}\n\n{text}"
        print(shown)
        hits = problems + findings(shown, deny=deny)
        print(f"---\n{len(hits)} finding(s) to clean before this can be published "
              f"(line numbers are those of the draft above):")
        for hit in hits:
            print(f"  {hit}")
        print("Write the cleaned draft to a file (first line '# <title>') and run again with "
              "--from-file=<that file>.")
        return 0

    try:
        title, _text = read_draft(Path(opts["from-file"]))
    except (OSError, ValueError) as exc:
        print(exc)
        return 2
    hits = problems + findings(Path(opts["from-file"]).read_text(encoding="utf-8"), deny=deny)
    if hits:
        print(f"{len(hits)} finding(s); nothing was published:")
        for hit in hits:
            print(f"  {hit}")
        return 1
    if "publish" not in opts:
        print("0 findings. Add --publish --by=<who> to open the issue.")
        return 0

    by = opts.get("by")
    if not by or by is True:
        print("--publish needs --by=<who>: the entry records who opened the issue")
        return 2
    if any(RECORD in line for line in body):
        print(f"the entry already records a {RECORD}; refusing to open a second one")
        return 1
    labels = [l.strip() for l in str(opts.get("label") or DEFAULT_LABEL).split(",") if l.strip()]
    with tempfile.TemporaryDirectory() as tmp:
        body_file = Path(tmp) / "body.md"
        body_file.write_text(_text, encoding="utf-8")
        cmd = ["gh", "issue", "create", "--title", title, "--body-file", str(body_file)]
        for label in labels:
            cmd += ["--label", label]
        created = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT))
    if created.returncode != 0:
        print(f"gh issue create failed; nothing was recorded:\n{created.stderr.strip()}")
        return 1
    lines = created.stdout.strip().splitlines()
    if not lines:
        print("gh issue create printed no address; check GitHub and record it on the entry by hand")
        return 1
    url = lines[-1]
    print(f"opened {url}")
    recorded = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("build.py")), "append", name,
         f"--text={RECORD} {url}", f"--by={by}"] + ([str(board_path)] if board_path != ROOT / "backlog.md" else []),
        capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT))
    if recorded.returncode != 0:
        print(f"the issue is open but the entry was not updated; append '{RECORD} {url}' by hand:\n"
              f"{recorded.stdout.strip()}\n{recorded.stderr.strip()}")
        return 1
    print(f"recorded on {name}")
    return 0
