"""Every commit of a pull request carries a Signed-off-by line from its author.

Developer Certificate of Origin 1.1 (https://developercertificate.org/), which
CONTRIBUTING.md asks for instead of a CLA. Run by .github/workflows/dco.yml on
pull requests only, so commits pushed straight to `dev` are not judged.

Usage: python3 tools/dco_check.py BASE_SHA HEAD_SHA
"""
import re
import subprocess
import sys
from typing import List, Optional

SIGNOFF = re.compile(r"^Signed-off-by:\s*(.+?)\s*<([^<>\s]+@[^<>\s]+)>\s*$", re.MULTILINE)
BOT_SUFFIX = "[bot]@users.noreply.github.com"
NOREPLY_SUFFIX = "@users.noreply.github.com"


def refusal(author_email: str, message: str, committer_email: str = "",
            author_name: str = "") -> Optional[str]:
    """Why this commit fails the check, or None when it passes.

    The sign-off has to name the commit's author or committer e-mail: a line
    copied from someone else's commit certifies nothing about this one, and
    DCO 1.1 (b)/(c) lets the one who passes a change on sign it. A commit made
    in GitHub's web editor carries the account's private noreply address as its
    author while its author writes their real address in the sign-off; there the
    sign-off passes when its name is the author's name. Bots (Dependabot) are
    not people and certify nothing, so they are not asked.
    """
    author = (author_email or "").strip().lower()
    committer = (committer_email or "").strip().lower()
    if author.endswith(BOT_SUFFIX):
        return None
    signoffs = [(m.group(1).strip().lower(), m.group(2).lower())
                for m in SIGNOFF.finditer(message or "")]
    if not signoffs:
        return "no Signed-off-by line"
    emails = [email for _, email in signoffs]
    if author in emails or (committer and committer in emails):
        return None
    name = " ".join((author_name or "").split()).lower()
    if author.endswith(NOREPLY_SUFFIX) and name and any(
            " ".join(n.split()) == name for n, _ in signoffs):
        return None
    return f"Signed-off-by does not name the author e-mail <{author_email}>"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True,
                          text=True, encoding="utf-8", errors="replace").stdout


def main(argv: List[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    base, head = argv[1], argv[2]
    shas = _git("rev-list", "--no-merges", f"{base}..{head}").split()
    failed = []
    for sha in shas:
        email, committer, name = _git("log", "-1", "--format=%ae%n%ce%n%an", sha).splitlines()[:3]
        body = _git("log", "-1", "--format=%B", sha)
        why = refusal(email, body, committer, name)
        if why:
            subject = body.splitlines()[0] if body else ""
            failed.append(f"  {sha[:10]} {subject[:60]}: {why}")
    if failed:
        print(f"{len(failed)} of {len(shas)} commit(s) are not signed off:")
        print("\n".join(failed))
        print("\nSign off with `git commit -s` (last commit: `git commit --amend -s`; "
              "all of them: `git rebase --signoff <base>`), then force-push the branch. "
              "See CONTRIBUTING.md#commits.")
        return 1
    print(f"All {len(shas)} commit(s) are signed off.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
