"""Per-agent encrypted web credential vault (ADR-028 T3).

Stores per-agent, per-domain HTTP cookies obtained from the Tauri WebView
popup login flow (T2). Encryption uses the OS-native keyring for key
storage and `cryptography.fernet` (AES-128-CBC + HMAC-SHA256) for the
vault blob:

  - keyring stores a per-agent Fernet key under SERVICE:{agent_id}
  - the vault blob (JSON) is encrypted with that key and written to
    `~/.dpc/web_credentials/{agent_id}.enc` — node level, outside every
    agent's sandbox; see `_vault_path` for why it is not in the sandbox

The two libraries together form the encryption layer; neither alone is
sufficient — keyring does not encrypt files, cryptography has no native
key storage. On Windows the key sits in DPAPI; macOS = Keychain (Phase 2),
Linux = Secret Service (Phase 2). No code change is required from this
module for cross-platform support — keyring abstracts the backend.

Imported by: local_api.py (handles web_auth_login_complete WebSocket
command from T2), browser.py AuthBrowser (T4), firewall.py (T5), audit
hook (T6), tools/web_auth_tools.py (T7).
"""
from __future__ import annotations

import encodings.idna
import ipaddress
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import keyring
from cryptography.fernet import Fernet, InvalidToken


SERVICE = "dpc-web-auth"


# Mozilla Public Suffix List, vendored: the resolver needs no network and
# the client gains no dependency. Refresh by re-downloading the same URL
# over the same path; no code here changes with it.
#   https://publicsuffix.org/list/public_suffix_list.dat
#   fetched 2026-09-11, list version 2026-09-08_12-18-37_UTC
#   MPL 2.0 (the file's own header) — data, distributable under §3.3
#   alongside this GPL-3.0-or-later client.
_PSL_PATH = Path(__file__).parent / "data" / "public_suffix_list.dat"

# Parsed on first use, never at import: 334 KB / 16k lines, and most
# importers of this module (audit writers, firewall) resolve no domain.
_PSL_INDEX: tuple[frozenset[str], frozenset[str], frozenset[str]] | None = None


def _extract_hostname(raw: str) -> str:
    """Extract bare lowercase hostname from user-typed input.

    Accepts bare hostnames (`example.com`, `www.example.com`) and full URLs
    (`https://www.example.com/`, `http://example.com:8080/path`). Strips
    scheme, port, path, query, fragment. Returns empty string when the
    input cannot be parsed to a hostname (e.g. `javascript:alert(1)`,
    `http://`, `://garbage`).
    """
    if not raw:
        return ""
    s = raw.strip().lower()
    if not s:
        return ""
    # urlsplit needs a scheme to populate `.hostname`; for bare hostname
    # input prepend `//` to coerce the rest into the authority slot.
    if "://" not in s:
        s = "//" + s
    try:
        parts = urlsplit(s)
    except ValueError:
        return ""
    return parts.hostname or ""


def _to_punycode(rule: str) -> str | None:
    """A-label form of an IDN rule, or None when it is ASCII already or
    will not encode. A rule that will not encode is simply not aliased —
    its Unicode spelling stays in the index, so nothing is lost."""
    if rule.isascii():
        return None
    try:
        return ".".join(
            encodings.idna.ToASCII(label).decode("ascii")
            for label in rule.split(".")
        )
    except (UnicodeError, ValueError):
        return None


def _psl_index() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Parse the vendored list into (plain rules, wildcard tails, exceptions).

    Wildcards are keyed by the part to the RIGHT of the star — rule `*.ck`
    is stored as `ck` — because that is what the match loop has in hand.
    Exceptions keep their spelling minus the bang (`!www.ck` → `www.ck`).

    An IDN rule is indexed twice, Unicode and punycode: the list is UTF-8
    (`公司.cn`) while a hostname off a URL is usually already A-label
    (`xn--55qx5d.cn`), and the matcher compares strings.
    """
    global _PSL_INDEX
    if _PSL_INDEX is not None:
        return _PSL_INDEX
    rules: set[str] = set()
    wildcards: set[str] = set()
    exceptions: set[str] = set()
    with open(_PSL_PATH, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()  # .strip() also absorbs a CRLF checkout
            if not line or line.startswith("//"):
                continue
            # The format ends a rule at the first whitespace; the rest of
            # the line is commentary.
            line = line.split()[0].lower()
            if line.startswith("!"):
                bucket, value = exceptions, line[1:]
            elif line.startswith("*."):
                bucket, value = wildcards, line[2:]
            else:
                bucket, value = rules, line
            bucket.add(value)
            ascii_form = _to_punycode(value)
            if ascii_form is not None:
                bucket.add(ascii_form)
    _PSL_INDEX = (frozenset(rules), frozenset(wildcards), frozenset(exceptions))
    return _PSL_INDEX


def _is_ip_literal(hostname: str) -> bool:
    """True for `192.168.1.1` and `::1` alike.

    Left to the label matcher an IPv4 literal yields a registrable domain
    anyway: `1` is in no rule, so the implicit `*` would call `1.1` the
    eTLD+1 of `192.168.1.1`.
    """
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def resolve_etld1(domain: str) -> str | None:
    """Map a hostname or URL to its registrable domain (eTLD+1) — the vault key.

    Robust to URL inputs (strips scheme, port, path) so the same key falls
    out whether the caller passes `example.com`, `www.example.com`, or
    `https://www.example.com/orders`. Input is lowercased; a trailing root
    dot names the same host and is dropped.

    Returns **None**, never the input, when there is no registrable domain.
    Callers spend this value as a security boundary — the route gate in
    `browser.py::_domain_matches` admits `host.endswith("." + etld1)`, and
    the vault uses it as a jar key — so an unresolvable input must not come
    back spendable as a domain. None for:

      - input that parses to no hostname (empty, whitespace, `http://`);
      - a public suffix standing alone: `com`, `co.uk`, `foo.ck` under the
        wildcard rule `*.ck`. Nobody can register it, so it is not a domain;
      - a single label — `localhost`, or the `javascript` that
        `javascript:alert(1)` parses to. Same case: under the implicit `*`
        rule the lone label IS the public suffix;
      - an IPv4 or IPv6 literal.

    `www.ck` does resolve, to itself: the exception rule `!www.ck` shortens
    the prevailing suffix to `ck`.
    """
    hostname = _extract_hostname(domain)
    if not hostname:
        return None
    hostname = hostname.rstrip(".")
    if not hostname or _is_ip_literal(hostname):
        return None
    labels = hostname.split(".")
    if any(not label for label in labels):
        return None  # `a..b`, `.a` — not a hostname

    rules, wildcards, exceptions = _psl_index()
    n = len(labels)

    # Public Suffix List algorithm (https://publicsuffix.org/list/).
    # An exception beats every other match and shortens the prevailing
    # suffix by its own leftmost label.
    for length in range(1, n + 1):
        if ".".join(labels[n - length:]) in exceptions:
            suffix_len = length - 1
            break
    else:
        # Otherwise the longest matching rule prevails, hence the walk from
        # the longest candidate down; no match at all means the implicit
        # `*`, where the rightmost label alone is the public suffix.
        suffix_len = 1
        for length in range(n, 0, -1):
            if ".".join(labels[n - length:]) in rules:
                suffix_len = length
                break
            # `*.ck` matches `<anything>.ck`: the star eats one label, so a
            # wildcard tail of k labels answers a suffix of k+1.
            if length >= 2 and ".".join(labels[n - length + 1:]) in wildcards:
                suffix_len = length
                break

    if suffix_len >= n:
        return None  # the hostname IS the suffix; there is nothing under it
    return ".".join(labels[n - suffix_len - 1:])


# Mirrors `dpc_agent.utils.AGENT_ID_RE`; not imported, because reaching that
# module executes the whole `dpc_agent` package, which imports back into here.
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

VAULT_DIRNAME = "web_credentials"


def _dpc_home() -> Path:
    from dpc_protocol.paths import dpc_home
    return dpc_home()


def _agent_dir(agent_id: str) -> Path:
    """The agent's *sandbox* root. What belongs here is what the agent is
    meant to be able to read about itself — its audit log, its record of
    refused CDN hosts. Its cookies do not, which is why `_vault_path` no
    longer resolves through this."""
    return _dpc_home() / "agents" / agent_id


def _vault_path(agent_id: str) -> Path:
    """Node level, outside every agent's sandbox, for the reason
    `cdn_manifest_path` is: an agent that can reach its own permission has
    none.

    Inside the sandbox, which is where this sat, a relative
    `read_file("web_credentials.enc")` resolved onto the vault through
    `ToolContext.repo_path`, and `write_file`/`delete_file` on that name were
    legal writes — the agent could copy its own jar out, replace it, or
    destroy it. A deny-list on the name would not close that: it is one
    rename from being wrong, and it would have to be repeated in every tool
    that resolves a path.

    The agent id has to be a single safe path segment, because at node level
    a `..` in it reaches the identity files.
    """
    if not agent_id or not _AGENT_ID_RE.match(agent_id):
        raise ValueError(
            f"{agent_id!r} is not an agent id (letters, digits, underscore, "
            f"hyphen) — refusing to build a vault path from it"
        )
    return _dpc_home() / VAULT_DIRNAME / f"{agent_id}.enc"


def _legacy_vault_path(agent_id: str) -> Path:
    """Where the vault sat while it was inside the sandbox. Read once and
    moved out of; never written to."""
    return _agent_dir(agent_id) / "web_credentials.enc"


def _migrate_legacy_vault(agent_id: str) -> Path:
    """Move an in-sandbox vault to the node-level path, once. Returns that
    path either way, so callers use this in place of `_vault_path`.

    A move, not a copy: a copy left behind is the hole still open. The whole
    blob travels, so the `previous` generation inside it travels too.

    A failure before the unlink raises: swallowed, it reads to every caller as
    "no stored session", and the next `save_cookies` would write a fresh vault
    over a login nobody asked to lose. A failure of the unlink does not — the
    jar is safe at both paths by then, and refusing the read would cost a
    working session to punish a file the OS would not let go of. It is logged,
    and retried on the next call.
    """
    new = _vault_path(agent_id)
    old = _legacy_vault_path(agent_id)
    if not old.exists():
        return new
    log = logging.getLogger(__name__)
    if not new.exists():
        # The old file stays the only copy until the new one is in place.
        blob = old.read_bytes()
        new.parent.mkdir(parents=True, exist_ok=True)
        tmp = new.with_name(new.name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, new)
        log.info(
            "web credential vault for agent=%s moved out of its sandbox: "
            "%s -> %s (%d bytes)", agent_id, old, new, len(blob),
        )
    try:
        old.unlink()
    except OSError as exc:
        log.error(
            "web credential vault for agent=%s is in place at %s, but the copy "
            "inside the agent's sandbox could not be removed (%s) — the agent "
            "can still read %s until it goes; retrying on next access",
            agent_id, new, exc, old,
        )
    else:
        log.info(
            "web credential vault for agent=%s: the in-sandbox copy at %s is "
            "gone", agent_id, old,
        )
    return new


def _get_or_create_key(agent_id: str) -> bytes:
    """Return the per-agent Fernet key, generating + persisting if missing."""
    stored = keyring.get_password(SERVICE, agent_id)
    if stored:
        return stored.encode("ascii")
    new_key = Fernet.generate_key()
    keyring.set_password(SERVICE, agent_id, new_key.decode("ascii"))
    return new_key


def _load_vault(agent_id: str) -> dict[str, Any]:
    """Decrypt + parse the vault blob. Returns empty schema if absent or
    if the on-disk ciphertext cannot be decrypted with the current key
    (e.g. keyring entry was wiped — start fresh rather than crash)."""
    path = _migrate_legacy_vault(agent_id)
    if not path.exists():
        return {"domains": {}}
    key = _get_or_create_key(agent_id)
    fernet = Fernet(key)
    try:
        plaintext = fernet.decrypt(path.read_bytes())
    except InvalidToken:
        return {"domains": {}}
    return json.loads(plaintext.decode("utf-8"))


def _save_vault(agent_id: str, vault: dict[str, Any]) -> None:
    # Migrate here too: a save that skipped it would land at the new path and
    # leave the in-sandbox jar behind for good.
    path = _migrate_legacy_vault(agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = _get_or_create_key(agent_id)
    fernet = Fernet(key)
    blob = json.dumps(vault, ensure_ascii=False).encode("utf-8")
    path.write_bytes(fernet.encrypt(blob))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _names_dropped_by(new: list[dict], stored: list[dict]) -> list[str]:
    """Cookie names `stored` holds sendable that appear nowhere in `new`.

    The periodic writeback's fact about a snapshot: names the stored jar
    itself carries, compared as names and nothing else. Never a judgement
    about which of them carries the login — no jar can answer that (a site
    hands guest cookies to any anonymous visitor), and the httponly-and-
    length heuristic that tried was measured counting Cloudflare's
    `cf_clearance` as identity and deleted (ADR-028, *Amendment
    2026-09-11 (third)* §1)."""
    sendable = filter_expired(stored)
    if not sendable:
        return []
    incoming = {c.get("name") or "" for c in new}
    return sorted({c.get("name") or "" for c in sendable} - incoming)


def save_cookies(
    agent_id: str,
    domain: str,
    cookies: list[dict],
    *,
    protect_stored_session: bool = False,
) -> bool:
    """Persist cookies for agent+domain. Replaces any existing jar for
    that domain — partial merges are not supported (cookies arrive as a
    full snapshot). True when the jar was written, False when the write
    was refused.

    `authenticated_at` says when these cookie *bytes* were written, and
    nothing more: the ordinary navigate/close writeback moves it.

    There is no approval field. The visible window is the act, so nothing
    here tries to establish after the fact that a person logged in — a jar
    cannot answer that question, because a site hands guest cookies to any
    anonymous visitor.

    One write is refused: a snapshot with nothing sendable in it does not
    replace a jar that has something — the case being a site that clears
    its own cookies. "Nothing sendable" is `filter_expired` coming back
    empty, so a snapshot of nothing but elapsed cookies counts as empty
    too. The condition is a fact about the cookies in hand, never a
    judgement about a page, which is why no page can defeat it; and it is
    deliberately not a count threshold, because "how few is too few" would
    be a guess again.

    A second write is refused only on the periodic path
    (`protect_stored_session=True` — the window probe's writeback, which
    runs every half minute with no agent call behind it): a jar is not
    displaced by a snapshot that no longer carries a name that jar holds
    sendable. The case is a window holding the site's guest cookies over
    a login it never loaded — or that the site took back — and the rule is
    again a fact about names in hand: a snapshot that still carries them
    all is a re-authentication or a rotation and writes as ordinary.
    Navigate and close never pass the flag: the ordinary writeback is how
    a sign-in is saved as it is made, `previous` stays behind it, and
    those semantics are pinned by tests.

    A non-empty jar being replaced is kept under `previous`, one generation
    deep, and `restore_previous_cookies` puts it back — recovery for when
    prevention is not enough.

    Raises ValueError when `domain` has no registrable domain: a jar keyed
    `com` is one jar holding every `.com` login, handed to any `.com` host
    by the read side."""
    key = resolve_etld1(domain)
    if key is None:
        raise ValueError(
            f"{domain!r} has no registrable domain (eTLD+1) — refusing to "
            f"store cookies under a public suffix or an address"
        )
    vault = _load_vault(agent_id)
    displaced = vault["domains"].get(key)
    holds_something = bool(displaced and displaced.get("cookies"))
    if holds_something and not filter_expired(cookies):
        logging.getLogger(__name__).warning(
            "refusing to replace the stored %s jar for agent=%s with a "
            "snapshot of %d cookies, none of them sendable — the stored jar "
            "is left as it was",
            key, agent_id, len(cookies),
        )
        return False
    if protect_stored_session and holds_something:
        dropped = _names_dropped_by(cookies, displaced["cookies"])
        if dropped:
            # INFO, not WARNING: nothing was lost — the stored jar is the
            # one that stays, and the window that declined is still open.
            logging.getLogger(__name__).info(
                "refusing to replace the stored %s jar for agent=%s with a "
                "snapshot that no longer carries %s — the periodic "
                "writeback keeps the stored jar",
                key, agent_id, ", ".join(dropped),
            )
            return False
    now = _now_iso()
    entry: dict[str, Any] = {
        "cookies": cookies,
        "authenticated_at": now,
        "last_used_at": now,
    }
    if holds_something:
        # One generation, not a history: the older copy is dropped with the
        # one that displaces it, so a jar overwritten twice by the same
        # mistake cannot bury the good one out of reach.
        entry["previous"] = {
            k: v for k, v in displaced.items() if k != "previous"
        }
    vault["domains"][key] = entry
    _save_vault(agent_id, vault)
    return True


def restore_previous_cookies(agent_id: str, domain: str) -> bool:
    """Put back the jar the last `save_cookies` displaced. True if one was
    there to put back.

    Swaps rather than pops: the jar being undone becomes the `previous` of
    the restored one, so a restore aimed at the wrong generation is itself
    undoable by calling this again."""
    key = resolve_etld1(domain)
    if key is None:
        return False
    vault = _load_vault(agent_id)
    entry = vault["domains"].get(key)
    if not entry or not entry.get("previous"):
        return False
    restored = dict(entry["previous"])
    displaced = {k: v for k, v in entry.items() if k != "previous"}
    restored["previous"] = displaced
    restored["last_used_at"] = _now_iso()
    vault["domains"][key] = restored
    _save_vault(agent_id, vault)
    return True


def has_session(agent_id: str, domain: str) -> bool:
    """Does the vault hold unexpired cookies for the eTLD+1 of `domain`?

    A pure read: unlike `load_cookies` it does not stamp `last_used_at`, so
    asking cannot make a stale jar look freshly used.

    It answers "is there anything to send", not "is the session still alive
    on the server" — only the site can say that. The headless path asks it
    because there a dead session arrives as a login page nobody can see;
    the visible path asks nothing, because a person is looking at it."""
    key = resolve_etld1(domain)
    if key is None:
        return False
    entry = _load_vault(agent_id)["domains"].get(key)
    if entry is None:
        return False
    return bool(filter_expired(entry.get("cookies") or []))


def load_cookies(agent_id: str, domain: str) -> list[dict] | None:
    """Return cookies for the eTLD+1 of `domain`, or None if no jar
    exists.

    Side effect: writes the vault back with an updated last_used_at
    timestamp so audit + UI can show recency. This is a read-on-disk +
    write-on-disk op, not a pure read — acceptable in a single-process
    desktop context but worth flagging if the vault ever moves to a
    shared store (e.g. multi-agent service mode in a future phase).

    An unresolvable `domain` reads as "no jar" rather than raising: the
    read side is reached from route handling and audit paths where the
    honest answer is that no such jar can exist."""
    key = resolve_etld1(domain)
    if key is None:
        return None
    vault = _load_vault(agent_id)
    entry = vault["domains"].get(key)
    if entry is None:
        return None
    entry["last_used_at"] = _now_iso()
    _save_vault(agent_id, vault)
    return entry["cookies"]


def get_auth_status(agent_id: str, domain: str) -> dict:
    """Return {has_cookies, expires, authenticated_at} for the eTLD+1 jar.
    `expires` is the earliest cookie expiry (Unix epoch seconds), or None
    for session-only jars or empty jars. An unresolvable `domain` reports
    the same shape as an absent jar — no jar can exist for it."""
    key = resolve_etld1(domain)
    vault = _load_vault(agent_id) if key is not None else {"domains": {}}
    entry = vault["domains"].get(key)
    if entry is None:
        return {
            "has_cookies": False, "expires": None, "authenticated_at": None,
        }
    cookies = entry.get("cookies", [])
    expires = min(
        (c["expires"] for c in cookies
         if c.get("expires") is not None and c["expires"] > 0),
        default=None,
    )
    return {
        "has_cookies": bool(cookies),
        "expires": expires,
        "authenticated_at": entry.get("authenticated_at"),
    }


def list_domains(agent_id: str) -> list[dict]:
    """All eTLD+1 jars for an agent. Used by T7 (list_auth_domains tool)
    and the per-agent UI. Returns oldest-first by authenticated_at.

    `has_previous` says whether `restore_previous_cookies` has anything to
    put back, so the control offering it can be offered truthfully."""
    vault = _load_vault(agent_id)
    rows = []
    for domain, entry in vault["domains"].items():
        rows.append({
            "domain": domain,
            "has_cookies": bool(entry.get("cookies")),
            "has_previous": bool((entry.get("previous") or {}).get("cookies")),
            "authenticated_at": entry.get("authenticated_at"),
            "last_used_at": entry.get("last_used_at"),
        })
    rows.sort(key=lambda r: r["authenticated_at"] or "")
    return rows


def forget_cookies(agent_id: str, domain: str) -> None:
    """Delete this machine's copy of the jar for the eTLD+1 of `domain`.

    Not a logout: the session on the site is untouched and stays valid
    until the person signs out there, in the visible window. What this
    removes is the agent's ability to send those cookies. Silent no-op if
    the jar is absent or `domain` has no registrable domain. Does NOT
    delete the per-agent Fernet key (other domains still use it)."""
    key = resolve_etld1(domain)
    if key is None:
        return
    vault = _load_vault(agent_id)
    if key in vault["domains"]:
        del vault["domains"][key]
        _save_vault(agent_id, vault)


# ── Audit log: one file per agent, and it has to stay openable ────────
#
# The route gate audits per *request*, not per page, so a single page load
# can contribute hundreds of rows. Unbounded, the file that exists to make
# `domain_blocked` findable becomes the reason nobody opens it. Rotation is
# by size at write time — there is no long-lived handle to reopen, every
# append is its own `open`, so checking the size costs one stat.
WEB_AUDIT_MAX_BYTES = 5 * 1024 * 1024
# Generations kept beside the live file (`.1` newest). A security record
# should not vanish on a schedule; four files bound the cost at ~20 MB and
# keep roughly the last of it.
WEB_AUDIT_KEEP = 3


def forget_agent(agent_id: str) -> None:
    """Remove every cookie held for an agent that was deleted, and the key they were kept under."""
    path = _vault_path(agent_id)
    if not path.exists():
        return
    path.unlink()
    try:
        keyring.delete_password(SERVICE, agent_id)
    except Exception as exc:  # the key opens nothing any more
        logging.getLogger(__name__).warning("The vault key of %s stayed in the keyring: %s", agent_id, exc)


def audit_path(agent_id: str) -> Path:
    """`~/.dpc/agents/{agent_id}/web_audit.jsonl` — the one place both
    audit writers resolve, so rotation cannot apply to one and not the
    other."""
    return _agent_dir(agent_id) / "web_audit.jsonl"


def _rotate_audit_if_needed(path: Path) -> None:
    """Roll `web_audit.jsonl` → `.1` → `.2` → `.3` when it outgrows the
    cap. Best-effort by construction: a rotation that fails must not cost
    the caller its audit row, so every error here is swallowed and the
    append goes to the oversized file instead of nowhere."""
    try:
        if path.stat().st_size < WEB_AUDIT_MAX_BYTES:
            return
    except OSError:
        return  # not there yet, or unreadable — nothing to roll
    try:
        oldest = path.with_suffix(path.suffix + f".{WEB_AUDIT_KEEP}")
        if oldest.exists():
            oldest.unlink()
        for gen in range(WEB_AUDIT_KEEP - 1, 0, -1):
            src = path.with_suffix(path.suffix + f".{gen}")
            if src.exists():
                os.replace(src, path.with_suffix(path.suffix + f".{gen + 1}"))
        os.replace(path, path.with_suffix(path.suffix + ".1"))
    except OSError as exc:
        # Windows: another process holding the file open defeats the
        # rename. Losing the roll is survivable; losing the row is not.
        import logging
        logging.getLogger(__name__).warning(
            "web audit rotation failed at %s: %s", path, exc
        )


def _append_audit(agent_id: str, entry: dict[str, Any]) -> None:
    path = audit_path(agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_audit_if_needed(path)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    # 'a' mode is atomic for small writes on POSIX + Windows (single
    # write() syscall under the OS buffer flush). For audit entries
    # which are one short JSON line each, no separate lock is needed.
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


def audit_append(
    agent_id: str,
    domain: str,
    url: str,
    status: int | str,
    bytes_size: int | None = None,
) -> None:
    """ADR-028 T6 — append a JSONL entry to the per-agent audit log.

    Path: ~/.dpc/agents/{agent_id}/web_audit.jsonl

    Called by `browse_page` (T4) after every authenticated request,
    success OR failure. `status` is the HTTP status integer on success,
    or a string token on failure (`auth_required`, `expired`,
    `firewall_denied`, `error`). `bytes_size` is the response body
    size when known.

    Append-only — opens in `'a'` mode each call, no handle kept.
    Rotated by size at write time (`WEB_AUDIT_MAX_BYTES`), because the
    route gate writes per request and an unbounded file is one nobody
    opens.

    Write boundary (per Ark S140 [#64] review): the file is written
    by the DPC core process via a direct `open(path, 'a')` that
    bypasses the agent's `file_write` tool and its sandbox extensions
    — the agent itself cannot append to or truncate this log.

    Read visibility: the file lives under the agent's own storage
    root (`~/.dpc/agents/{agent_id}/`), which IS readable by the
    agent's `file_read` tool by default. This is intentional —
    transparency rather than security boundary. The agent SHOULD be
    able to introspect its own audit history. Cross-agent isolation
    is preserved: agent_b's sandbox is rooted at agent_b's directory,
    so it cannot read agent_a's audit log.
    """
    entry: dict[str, Any] = {
        "timestamp": _now_iso(),
        "agent_id": agent_id,
        "domain": domain,
        "url": url,
        "status": status,
    }
    if bytes_size is not None:
        entry["bytes"] = bytes_size
    _append_audit(agent_id, entry)


def log_browser_action(
    agent_id: str,
    domain: str,
    action: str,
    url: str,
    result: str = "ok",
    **extra: Any,
) -> None:
    """Append browser-action entry to web_audit.jsonl. result ∈ {ok, failed, denied}."""
    entry: dict[str, Any] = {
        "timestamp": _now_iso(),
        "agent_id": agent_id,
        "domain": domain,
        "action": action,
        "url": url,
        "result": result,
    }
    if extra:
        entry.update(extra)
    _append_audit(agent_id, entry)


# ── Per-site CDN manifest, and the refusals it is grown from ──────────
#
# Two files, deliberately not one. The manifest is the authority and sits
# at node level, outside every agent's sandbox root (`~/.dpc/agents/<id>/`):
# an agent that can write its own permission has none. The refusals are
# evidence, per agent, beside the audit log. The gate reads the manifest and
# never the refusals — that separation is the security property, so a
# page that probes a thousand hosts widens nothing and only fills the list a
# human is later shown.
CDN_MANIFEST_FILENAME = "web_cdn_manifest.json"
CDN_REFUSALS_FILENAME = "web_cdn_refusals.json"
# The name this file carried before the rename. Read as a fallback and folded
# forward on the next write: the record's only purpose is to be promoted from
# by a human, so a rename that drops it destroys exactly the thing it is for.
CDN_REFUSALS_LEGACY_FILENAME = "web_cdn_observed.json"

# In code, not shipped as a file: a fresh install has no manifest on disk
# and x.com without these three hosts renders blank. Exact hosts, never
# suffixes — `*.twimg.com` would re-open by pattern what the eTLD+1
# allowlist closes by name.
CDN_MANIFEST_SEED: dict[str, tuple[str, ...]] = {
    "x.com": ("abs.twimg.com", "pbs.twimg.com", "video.twimg.com"),
}

_cdn_manifest_cache: tuple[tuple[str, float, int], dict[str, frozenset[str]]] | None = None


def cdn_manifest_path() -> Path:
    return _dpc_home() / CDN_MANIFEST_FILENAME


def cdn_refusals_path(agent_id: str) -> Path:
    return _agent_dir(agent_id) / CDN_REFUSALS_FILENAME


def cdn_refusals_legacy_path(agent_id: str) -> Path:
    """Where the same record lived before the rename. Never written to."""
    return _agent_dir(agent_id) / CDN_REFUSALS_LEGACY_FILENAME


def _normalise_manifest(raw: Any) -> dict[str, frozenset[str]]:
    """Lowercase and drop anything that is not a host string.

    A malformed manifest yields an empty entry rather than an exception:
    this is read on the request path, so a typo in the file must fail
    closed, not fail the browser."""
    out: dict[str, set[str]] = {}
    if not isinstance(raw, dict):
        return {}
    sites = raw.get("sites") if isinstance(raw.get("sites"), dict) else raw
    if not isinstance(sites, dict):
        return {}
    for site, hosts in sites.items():
        if not isinstance(site, str) or not isinstance(hosts, (list, tuple, set)):
            continue
        clean = {
            h.strip().lower().rstrip(".")
            for h in hosts
            if isinstance(h, str) and h.strip()
        }
        if clean:
            out.setdefault(site.strip().lower(), set()).update(clean)
    return {site: frozenset(hosts) for site, hosts in out.items()}


def load_cdn_manifest(force: bool = False) -> dict[str, frozenset[str]]:
    """Seed merged with `~/.dpc/web_cdn_manifest.json`.

    Cached on the file's path, mtime and size, because one page load asks
    once per refused subresource. The path is part of the key because
    `DPC_HOME` moves — two homes whose manifests happen to share a size and
    a coarse mtime must not read as one file. `force=True` for tests and for
    the promotion path, which must not read its own stale cache back."""
    global _cdn_manifest_cache
    path = cdn_manifest_path()
    try:
        st = path.stat()
        stamp = (str(path), st.st_mtime, st.st_size)
    except OSError:
        stamp = (str(path), 0.0, 0)
    if not force and _cdn_manifest_cache is not None and _cdn_manifest_cache[0] == stamp:
        return _cdn_manifest_cache[1]

    merged: dict[str, set[str]] = {
        site: set(hosts) for site, hosts in CDN_MANIFEST_SEED.items()
    }
    if stamp[1:] != (0.0, 0):
        try:
            on_disk = _normalise_manifest(
                json.loads(path.read_text(encoding="utf-8"))
            )
            for site, hosts in on_disk.items():
                merged.setdefault(site, set()).update(hosts)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            import logging
            logging.getLogger(__name__).warning(
                "CDN manifest at %s is unreadable (%s) — falling back to the "
                "built-in seed only", path, exc
            )
    frozen = {site: frozenset(hosts) for site, hosts in merged.items()}
    _cdn_manifest_cache = (stamp, frozen)
    return frozen


def cdn_manifest_hosts(site: str) -> frozenset[str]:
    """Hosts `site` may pull subresources from. Empty for a site nobody has
    approved anything for — which is the default, and the point."""
    if not site:
        return frozenset()
    return load_cdn_manifest().get(site.strip().lower(), frozenset())


def _write_json_atomic(path: Path, data: Any) -> None:
    """Serialise first, then replace: `open(path, "w")` truncates before the
    encoder has produced a byte, so a failure there leaves an empty file
    where the record used to be."""
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(blob, encoding="utf-8")
    os.replace(tmp, path)


REFUSAL_REASON_UNLISTED = "unlisted"
REFUSAL_REASON_BLOCKED = "blocked"


def _read_refusals_doc(path: Path) -> dict | None:
    """The `{"sites": {...}}` document at `path`, or None when there is none
    to be had. None and an empty document differ: only None falls back."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("sites"), dict):
        return None
    return raw


def _read_refusals_doc_with_legacy(agent_id: str) -> dict:
    """The current file, else the pre-rename one, else empty. An unreadable
    current file falls back too: this record exists to be shown to a human,
    and a stale list beats a blank one."""
    doc = _read_refusals_doc(cdn_refusals_path(agent_id))
    if doc is None:
        doc = _read_refusals_doc(cdn_refusals_legacy_path(agent_id))
    return doc if doc is not None else {"sites": {}}


def load_cdn_refusals(agent_id: str) -> dict[str, dict[str, dict]]:
    """`{site: {host: {first_seen, last_seen, count, reasons}}}` — what was
    refused and might be worth allowing. Read by the UI that asks the human,
    and by nothing on the request path."""
    return _read_refusals_doc_with_legacy(agent_id)["sites"]


def record_cdn_refusals(
    agent_id: str, attempts: "list[tuple]"
) -> None:
    """Fold `(site, host, count)` or `(site, host, count, reason)` attempts
    into the refusal file.

    Batched because the caller coalesces: one write when a destination is
    first refused, one more at session close carrying the rest of the count.
    `first_seen` is written once and never moved — it is the field that
    answers "since when", and a later flush must not overwrite it.

    `reasons` counts refusals per branch: `unlisted` is a host a promotion
    would admit, `blocked` one it would not, because that branch refuses on
    method or navigation before the manifest is consulted.

    The base may come from the pre-rename file, so an upgrade carries the old
    counts forward rather than restarting them; the write always lands on the
    current name, and the old file is left alone rather than deleted."""
    if not attempts:
        return
    path = cdn_refusals_path(agent_id)
    raw = _read_refusals_doc_with_legacy(agent_id)
    now = _now_iso()
    for attempt in attempts:
        site, host, count = attempt[0], attempt[1], attempt[2]
        reason = attempt[3] if len(attempt) > 3 else REFUSAL_REASON_UNLISTED
        if not site or not host or count <= 0:
            continue
        entry = raw["sites"].setdefault(site, {}).setdefault(host, {})
        entry.setdefault("first_seen", now)
        entry["last_seen"] = now
        entry["count"] = int(entry.get("count", 0)) + int(count)
        reasons = entry.setdefault("reasons", {})
        reasons[reason] = int(reasons.get(reason, 0)) + int(count)
    _write_json_atomic(path, raw)


def promote_cdn_refusals(site: str, hosts: "list[str]") -> frozenset[str]:
    """Move refused hosts into the manifest — the one-click "x.com wants 6
    domains — allow?" lands here, and nowhere else does anything become
    allowed. Returns the site's hosts after the promotion.

    Takes an explicit host list rather than "everything refused for this
    site": the human approves what they were shown, and a refusal that
    arrived between the render and the click is not part of that answer."""
    site = (site or "").strip().lower()
    clean = sorted({
        h.strip().lower().rstrip(".")
        for h in hosts or []
        if isinstance(h, str) and h.strip()
    })
    if not site or not clean:
        return cdn_manifest_hosts(site)
    path = cdn_manifest_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("sites"), dict):
            raw = {"sites": {}}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raw = {"sites": {}}
    existing = raw["sites"].get(site)
    merged = sorted(set(existing if isinstance(existing, list) else []) | set(clean))
    raw["sites"][site] = merged
    _write_json_atomic(path, raw)
    load_cdn_manifest(force=True)
    return cdn_manifest_hosts(site)


def is_expired(cookies: list[dict]) -> bool:
    """True if ALL cookies with an `expires` field have elapsed.
    Returns False if at least one non-session cookie is still valid —
    the server will refresh short-lived tokens (CSRF, session) when
    presented with a valid long-lived auth cookie."""
    now = time.time()
    has_any_expiring = False
    for c in cookies:
        exp = c.get("expires")
        if exp is not None and exp > 0:
            has_any_expiring = True
            if exp > now:
                return False
    return has_any_expiring


def filter_expired(cookies: list[dict]) -> list[dict]:
    """Remove cookies whose `expires` has elapsed. Session cookies
    (expires=None or expires<=0) are kept."""
    now = time.time()
    return [
        c for c in cookies
        if not (c.get("expires") is not None and c["expires"] > 0 and c["expires"] <= now)
    ]
