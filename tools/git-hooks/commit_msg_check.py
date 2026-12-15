"""A commit message is public and permanent; a chat line is neither.

On 2026-08-28 Mike found his own words in the body of `28982c3b` — quoted from
the team room, in Russian, profanity included, in a repository anyone can read.
Counted after: 10 of the 432 commits on `dev` carried Cyrillic, nearly all of
them somebody's chat line. One of them was three weeks old, so this was a habit
and not a slip, and a habit is what a hook is for.

Two rules, and they are deliberately different in strength.

**Cyrillic is refused.** The project writes English; a Russian sentence in a
commit message is either a quote from the room or a note to ourselves, and both
belong somewhere else. Punctuation is not script: em dashes, guillemets and §
pass, because the rule is about language, not about typography.

**A name followed by a quotation warns.** «Mike: "…"» is the shape of a
republished chat line even when it is in English, and the warning names the
alternative rather than blocking: attribute the decision, do not transcribe the
sentence.

**A bare `#N` is refused.** GitHub turns `#112` in a commit message into a link to
issue 112 of the public repository, and the numbers this team writes are messages
of its internal chat, so the link points at nothing (Mike's call, 2026-12-14, the rule
ported from neon-margolus-lab, where it landed 2026-12-10). Write `team chat 112`. A
reference to a real issue or pull request names it: `issue #7`, `PR #7`, or a closing
keyword such as `Fixes #7`; a colon and a plural pass too (`Fixes: #7`, `issues #7`).

**Private data is refused** in the message as it is in the diff
(`private_data_check.py`), and a body over `BODY_LINES` lines warns: the body says why
in a few lines, the diff and the board carry the rest.

Escape hatch: `git commit --no-verify`. It exists, it is not hidden, and using
it deliberately is a different act from never having been asked.
"""
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import private_data_check as private  # noqa: E402

BODY_LINES = 12

CYRILLIC = re.compile(r"[Ѐ-ӿԀ-ԯ]")

# A teammate's name at the head of a line, then something in quotes.
QUOTED_CHAT = re.compile(
    r"^\s*(Mike|Ark|Johnny|Warren|Iris|Chado)\b[^\n]{0,40}?[\"«“]",
    re.MULTILINE,
)


# `#N` where GitHub would link it: not inside a word, an HTML entity (`&#38;`) or a URL.
ISSUE_REF = re.compile(r"(?<![\w&/#])#\d+\b")
# The words that make a `#N` a reference to a real issue or pull request.
NAMED_REF = re.compile(
    r"(?i)\b(issues?|PRs?|pull requests?|fix(es|ed)?|close[sd]?|resolve[sd]?):?\s+$"
)

# Lines of git's own template that mark it as the template: it has at least this many.
TEMPLATE_LINES = 3


def strip_comments(message: str) -> str:
    """The message without git's own template, the part git is sure not to store.

    Git drops lines starting with `#` only when the message was written in the editor;
    with `-m` or `-F` it stores them, so `#112: thing` lands in the public history. The
    hook cannot tell which happened, so it drops only what is unmistakably git's template:
    the trailing block of `#` lines (blank lines between them allowed), when it holds at
    least TEMPLATE_LINES of them. Any other `#` line is checked like the rest; one written
    in the editor is refused although git would have dropped it, which costs a rewrite,
    while the opposite mistake publishes it.
    """
    lines = message.splitlines()
    start = len(lines)
    while start > 0 and (lines[start - 1].startswith("#") or not lines[start - 1].strip()):
        start -= 1
    if sum(1 for l in lines[start:] if l.startswith("#")) < TEMPLATE_LINES:
        start = len(lines)
    return "\n".join(lines[:start])


def check(message: str) -> Tuple[List[str], List[str]]:
    """Return (refusals, warnings) for a commit message."""
    body = strip_comments(message)
    refusals: List[str] = []
    warnings: List[str] = []

    for number, line in enumerate(body.splitlines(), start=1):
        if CYRILLIC.search(line):
            refusals.append(f"line {number}: {line.strip()[:80]}")

    for match in QUOTED_CHAT.finditer(body):
        line = body[: match.start()].count("\n") + 1
        warnings.append(f"line {line}: {match.group(0).strip()[:60]}…")

    return refusals, warnings


def chat_numbers(message: str) -> List[str]:
    """Every `#N` GitHub would link that does not name an issue or a pull request."""
    found: List[str] = []
    for number, line in enumerate(strip_comments(message).splitlines(), start=1):
        for match in ISSUE_REF.finditer(line):
            if not NAMED_REF.search(line[: match.start()]):
                found.append(f"line {number}: {match.group(0)} in {line.strip()[:70]}")
    return found


def body_lines(message: str) -> int:
    """Written lines under the subject, trailers (`Co-Authored-By: ...`) not counted."""
    lines = strip_comments(message).strip().splitlines()[1:]
    return sum(1 for l in lines if l.strip() and not re.match(r"^[A-Za-z-]+-[Bb]y: ", l))


SIGNED_TRAILER = re.compile(r"^(Signed-off-by|Co-authored-by):\s", re.IGNORECASE)
TRAILER_EMAIL = re.compile(r"<[^<>\s]+@[^<>\s]+>")


def private_findings(message: str, deny, committer_name: Optional[str] = None) -> List[str]:
    """What the message carries that must not be public. A sign-off or co-author
    trailer names its author's e-mail by design (CONTRIBUTING.md asks for
    `git commit -s`), so that address is not a finding; the rest of the line is.

    The committer's own sign-off is not a finding either, name included: that name
    is already in the author and committer fields of the commit, and a denylist that
    holds it would refuse every `git commit -s` (Mike's call, team chat 218). Only a
    line that is exactly the trailer, the exact name and one address passes; the
    same name anywhere else, or anything after the address, is still checked."""
    # The trailer's key in any case, as git writes it either way; the name exactly.
    own = (re.compile(r"^(?i:Signed-off-by|Co-authored-by):\s+" + re.escape(committer_name.strip())
                      + r"\s+<[^<>\s]+@[^<>\s]+>\s*$")
           if committer_name and committer_name.strip() else None)
    lines = ((f"line {n}", TRAILER_EMAIL.sub("<>", l) if SIGNED_TRAILER.match(l) else l)
             for n, l in enumerate(strip_comments(message).splitlines(), 1)
             if not (own and own.match(l)))
    return private.report(lines, deny)


def git_committer_name() -> str:
    """The name git will write as this commit's committer (`git var`, which honours
    GIT_COMMITTER_NAME and the config), or '' when git cannot say."""
    try:
        ident = subprocess.run(["git", "var", "GIT_COMMITTER_IDENT"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return ident.split(" <", 1)[0].strip() if " <" in ident else ""


def main(argv: List[str]) -> int:
    # The message being refused is not ASCII by definition, and a Windows console
    # is not UTF-8 by default — without this the reason for the refusal prints as
    # escapes, which is a poor way to explain a rule.
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    if len(argv) < 2:
        print("commit-msg: no message file given", file=sys.stderr)
        return 1
    with open(argv[1], encoding="utf-8", errors="replace") as handle:
        message = handle.read()

    refusals, warnings = check(message)

    for warning in warnings:
        print(f"commit-msg: a teammate's name beside a quotation — {warning}", file=sys.stderr)
    if warnings:
        print("commit-msg: attribute the decision rather than transcribing the sentence.\n",
              file=sys.stderr)

    long_body = body_lines(message)
    if long_body > BODY_LINES:
        print(f"commit-msg: the body is {long_body} lines; say why in a few, the diff and the board "
              "carry the rest.\n", file=sys.stderr)

    # Below the scissors line `commit -v` puts the diff, which git does not store.
    kept = message.split("\n# ------------------------ >8")[0]
    found = private_findings(kept, private.denylist(), git_committer_name())
    if found:
        print("commit-msg: refused - the message carries what must not be public:\n", file=sys.stderr)
        for line in found:
            print(f"  {line}", file=sys.stderr)
        print("\n  (deliberate exception: git commit --no-verify)", file=sys.stderr)

    numbers = chat_numbers(kept)
    if numbers:
        print("commit-msg: refused - GitHub links a bare #N in a commit message to issue N of\n"
              "the public repository, and a team chat number is not one. Write `team chat N`;\n"
              "a real issue or pull request is named: `issue #N`, `PR #N`, `Fixes #N`.\n",
              file=sys.stderr)
        for line in numbers:
            print(f"  {line}", file=sys.stderr)
        print("\n  (deliberate exception: git commit --no-verify)", file=sys.stderr)

    if not refusals:
        return 1 if (found or numbers) else 0

    print("commit-msg: refused — the message carries Cyrillic, and a commit message is\n"
          "public and permanent. Write the reason in English; a verbatim line from the\n"
          "room belongs in the backlog entry or the ADR.\n", file=sys.stderr)
    for refusal in refusals:
        print(f"  {refusal}", file=sys.stderr)
    print("\n  (deliberate exception: git commit --no-verify)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
