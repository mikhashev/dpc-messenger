"""The repository is public: what must not land in it is refused before the commit exists.

Run by `pre-commit` over the lines a commit adds, and by `commit_msg_check.py` over the
message. Refused: a public IP address, an e-mail address, an API or private key, a home
path that carries a user name, and every entry of the private denylist.

The denylist is where names go that no pattern can know: people, places, and the artists
and track titles used in our trials (write what mattered about the input instead, "a sung
Russian track"). It is never tracked, or the hook would publish what it guards: one entry
per line, `#` for comments, matched case-insensitively. Default path
`.claude/gates/personal_data_denylist.txt`; `DPC_COMMIT_DENYLIST` names another.

Only added lines are read, so what is already in the history does not block a commit.
Deliberate exception: `git commit --no-verify`.
"""
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

DENYLIST = Path(__file__).resolve().parents[2] / ".claude" / "gates" / "personal_data_denylist.txt"

IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.]*\d)")
IPV6 = re.compile(r"(?<![\w:])((?:[23][0-9a-f]{3}):(?:[0-9a-f]{0,4}:){2,6}[0-9a-f]{0,4})(?![\w:])", re.I)
EMAIL = re.compile(r"(?<![\w.+-])([\w.+-]+@[\w-]+(?:\.[\w-]+)+)")
HOME_PATH = re.compile(r"(?:[A-Za-z]:[\\/]{1,2}Users[\\/]{1,2}|/home/|/Users/)([A-Za-z0-9._-]+)", re.I)
KEYS = (
    ("API key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}")),
    ("AWS key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

# Not private: documentation ranges, public resolvers, placeholders.
PUBLIC_RESOLVERS = {"8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9", "149.112.112.112"}
DOC_NETS = tuple(ipaddress.ip_network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "100.64.0.0/10", "2001:db8::/32"))
EMAIL_OK_DOMAINS = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net)|localhost|test|invalid|host|hostname|domain|"
    r"users\.noreply\.github\.com|anthropic\.com)$", re.I)
EMAIL_OK_LOCAL = {"git", "noreply", "no-reply", "user", "you", "name", "someone"}
HOME_OK_NAMES = {"runner", "user", "username", "you", "me", "public", "default", "shared", "name",
                 "ubuntu", "admin", "root"}


def denylist() -> List[str]:
    path = Path(os.environ.get("DPC_COMMIT_DENYLIST") or DENYLIST)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []
    return [l.strip() for l in lines if l.strip() and not l.lstrip().startswith("#")]


def mask(value: str) -> str:
    value = value.strip()
    return value[:1] + "***" if len(value) <= 4 else value[:3] + "***" + value[-2:]


def _public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return (ip.is_global and not ip.is_multicast and address not in PUBLIC_RESOLVERS
            and not any(ip.version == net.version and ip in net for net in DOC_NETS))


def findings_in(line: str, deny: Sequence[str]) -> List[Tuple[str, str]]:
    """(kind, value) for everything in `line` that must not be committed."""
    found = [("public IP address", m.group(1)) for rx in (IPV4, IPV6) for m in rx.finditer(line)
             if _public(m.group(1))]
    for m in EMAIL.finditer(line):
        local, _, domain = m.group(1).partition("@")
        if local.lower() not in EMAIL_OK_LOCAL and not EMAIL_OK_DOMAINS.search(domain):
            found.append(("e-mail address", m.group(1)))
    found += [("home path with a user name", m.group(0)) for m in HOME_PATH.finditer(line)
              if m.group(1).lower() not in HOME_OK_NAMES]
    found += [(kind, m.group(0)) for kind, rx in KEYS for m in rx.finditer(line)]
    low = line.lower()
    found += [("denylist entry", entry) for entry in deny if entry.lower() in low]
    return found


def report(lines: Iterable[Tuple[str, str]], deny: Sequence[str]) -> List[str]:
    """One masked line per finding in `(label, text)` pairs."""
    return [f"{label}: {kind} {mask(value)}"
            for label, text in lines for kind, value in findings_in(text, deny)]


def added_lines(diff: str) -> List[Tuple[str, str]]:
    """(path:line, text) for every line a unified diff adds."""
    out, path, number, in_hunk = [], "", 0, False
    for raw in diff.split("\n"):
        if raw.startswith("diff --git "):
            in_hunk = False
        elif not in_hunk and raw.startswith("+++ "):
            path = raw[4:].removeprefix("b/")
        elif raw.startswith("@@"):
            match = re.search(r"\+(\d+)", raw)
            number, in_hunk = (int(match.group(1)) if match else 1), True
        elif in_hunk and raw.startswith("+"):
            out.append((f"{path}:{number}", raw[1:]))
            number += 1
        elif in_hunk and raw.startswith(" "):
            number += 1
    return out


def main() -> int:
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    diff = subprocess.run(["git", "-c", "core.quotepath=off", "diff", "--cached", "-U0", "--no-color",
                           "--no-ext-diff"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout
    found = report(added_lines(diff), denylist())
    if not found:
        return 0
    print("pre-commit: refused - the commit adds what must not be in a public repository:\n", file=sys.stderr)
    for line in found:
        print(f"  {line}", file=sys.stderr)
    print("\n  Use a placeholder (192.0.2.x, C:\\Users\\<user>\\, someone@example.com) or describe the\n"
          "  input by its properties. Deliberate exception: git commit --no-verify", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
