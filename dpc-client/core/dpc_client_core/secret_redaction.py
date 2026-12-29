"""Unified secret detection and redaction for logs, tool ledgers, and archives.

One definition shared by `local_api.py`, `run_service.py` (`_SecretRedactingFilter`),
`dpc_agent/utils.py`, `dpc_agent/loop.py`, and `conversation_monitor.py` so every
surface answers "what is a secret?" the same way:

- Field names whose lowercased form is or ends with a secret word (`key`, `token`,
  `secret`, `password`, `passwd`, `passphrase`, `credential`, `authorization`, `cookie`),
  recursively across nested dicts and lists (`NOT_SECRET_FIELDS` and valid
  `api_key_env` environment-variable names excepted).
- Secret-shaped values in free text (vendor keys, Telegram/Discord bot tokens, JWTs,
  HTTP Authorization / Cookie / x-api-key headers, URL userinfo passwords), plus
  runtime-registered unprefixed secrets (`.ws_token`, `.gateway_key`, music stream
  tokens).
- Quoted and unquoted secret assignments (`PASSWORD=hunter2`, `token: ...`,
  `--password=...`) and literal secrets extracted from a tool's own invocation
  (e.g. `PASSWORD=hunter2; echo $PASSWORD` echoed back in command output).
"""

from __future__ import annotations

import re
import threading
from typing import Any, FrozenSet, Iterable, List, Optional, Tuple

# What an environment variable's name can be. Anything else in an
# `api_key_env` field is most likely the key itself, pasted into the wrong box.
ENV_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# A field whose lower-cased name is, or ends in, one of these holds a secret
# (api_key, bot_token, openai_api_key, [turn] credential, botToken, ...).
SECRET_FIELD_WORDS: Tuple[str, ...] = (
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "authorization",
    "cookie",
)

# Named like a secret, but an identifier logs legitimately need.
NOT_SECRET_FIELDS: FrozenSet[str] = frozenset({"set_key", "idempotency_key"})

# An sk- word in a text that is about a key (an error detail): short ones count.
SK_VALUE_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{4,}")

REDACTED = "<redacted>"
_PREVIOUS_REDACTED_MARKS = frozenset({REDACTED, "***REDACTED***", "*** REDACTED ***"})

# Secrets recognisable by shape anywhere in text; group `p` is kept in front
# of the mark. Each pattern starts with a literal (or gated before running) so
# scanning ordinary log lines stays in the microsecond range.
SECRET_VALUE_RES: Tuple[re.Pattern[str], ...] = (
    re.compile(r"(?P<p>sk-)(?<![A-Za-z0-9]sk-)[A-Za-z0-9_\-]{20,}"),  # OpenAI, Anthropic, DeepSeek
    re.compile(r"(?P<p>AIza)(?<![A-Za-z0-9]AIza)[0-9A-Za-z_\-]{35}"),  # Gemini
    re.compile(r"(?P<p>hf_)(?<![A-Za-z0-9]hf_)[A-Za-z0-9]{30,}"),  # Hugging Face
    re.compile(r"(?P<p>ghp_)(?<![A-Za-z0-9]ghp_)[A-Za-z0-9]{30,}"),  # GitHub
    re.compile(r"(?P<p>github_pat_)(?<![A-Za-z0-9]github_pat_)[A-Za-z0-9_]{30,}"),
    re.compile(r"(?P<p>gsk_)(?<![A-Za-z0-9]gsk_)[A-Za-z0-9]{30,}"),  # Groq
    # Telegram bot token: the bot's id stays, the part after the colon goes.
    # No boundary before the id, an API URL has /bot<token>, and may write the colon as %3A.
    re.compile(r"(?P<p>:|%3[Aa])(?:(?<=\d{6}:)|(?<=\d{6}%3[Aa]))[A-Za-z0-9_\-]{30,}(?![A-Za-z0-9_\-])"),
    re.compile(r"(?P<p>)eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),  # JWT (Hub)
    # Discord bot token: base64(bot_id).timestamp.hmac
    re.compile(r"(?P<p>)(?<![A-Za-z0-9_\-])[MNO][A-Za-z0-9_\-]{23,28}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,}(?![A-Za-z0-9_\-])"),
    # HTTP Authorization / x-api-key / Cookie / Set-Cookie headers
    re.compile(
        r"(?P<p>(?:Authorization\s*:\s*(?:Bearer|Basic|Bot|Token)\s+|(?<![A-Za-z0-9_])Bearer\s+|x-api-key\s*:\s*))"
        r"(?!<redacted>)[A-Za-z0-9._~+/=\-]{6,}",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?P<p>(?:Set-Cookie|Cookie)\s*:\s*)(?!<redacted>)[^\r\n;]{4,}",
        re.IGNORECASE,
    ),
    # Basic-auth user:password inside http(s) URLs
    re.compile(r"(?P<p>https?://[^/\s:@]+:)(?!<redacted>)[^/\s@]+(?=@)", re.IGNORECASE),
)

_SECRET_WORD_ALT = "|".join(SECRET_FIELD_WORDS)

# A quoted pair whose name is secret-like, as JSON or a Python repr prints it,
# also inside an escaped JSON string: "api_key": "...", 'bot_token': '...'.
SECRET_PAIR_RE = re.compile(
    rf"(?P<head>(?P<q>[\"'])(?P<name>[A-Za-z0-9_]*(?:{_SECRET_WORD_ALT}))\\?(?P=q)\s*[:=]\s*"
    r"(?P<q2>\\?[\"']))(?P<value>(?:(?!(?P=q2)).)+)(?P=q2)",
    re.IGNORECASE,
)

# Unquoted secret assignment in shell commands, env dumps, key=value logs:
# PASSWORD=hunter2, DB_PASSWORD='hunter2', api_key: sk-..., token="abc"
# Lookbehind avoids matching quoted JSON keys (already handled by SECRET_PAIR_RE).
UNQUOTED_SECRET_ASSIGN_RE = re.compile(
    rf"(?P<head>(?<![A-Za-z0-9_])(?P<name>[A-Za-z0-9_]*(?:{_SECRET_WORD_ALT}|api_key_env))\s*[:=]\s*)"
    r"(?:(?P<q>[\"'])(?P<qval>(?:(?!(?P=q)).)+)(?P=q)|(?P<uval>[^\s\"'`;,\r\n}]+))",
    re.IGNORECASE,
)

# Explicit CLI secret flags: --password=hunter2, --password hunter2, --api-key secret
CLI_SECRET_FLAG_RE = re.compile(
    r"(?P<head>(?:^|(?<=\s))--?(?:[A-Za-z0-9_-]*?(?:password|passwd|passphrase|secret|token|api[-_]?key|credential|auth))"
    r"\s*(?:=|\s+)\s*)(?:(?P<q>[\"'])(?P<qval>(?:(?!(?P=q)).)+)(?P=q)|(?P<uval>\S+))",
    re.IGNORECASE,
)

# Runtime-registered unprefixed tokens (.ws_token, .gateway_key, music stream token).
_RUNTIME_SECRETS_LOCK = threading.Lock()
_RUNTIME_SECRETS: set[str] = set()
_MIN_RUNTIME_SECRET_LEN = 16


def register_runtime_secret(value: Optional[str]) -> None:
    """Register an unprefixed runtime secret so it is redacted wherever logged."""
    if not isinstance(value, str):
        return
    cleaned = value.strip()
    if len(cleaned) < _MIN_RUNTIME_SECRET_LEN:
        return
    with _RUNTIME_SECRETS_LOCK:
        _RUNTIME_SECRETS.add(cleaned)


def unregister_runtime_secret(value: Optional[str]) -> None:
    """Remove a previously registered runtime secret (mainly for tests)."""
    if not isinstance(value, str):
        return
    cleaned = value.strip()
    if not cleaned:
        return
    with _RUNTIME_SECRETS_LOCK:
        _RUNTIME_SECRETS.discard(cleaned)


def clear_runtime_secrets() -> None:
    """Clear registered runtime secrets (for test isolation)."""
    with _RUNTIME_SECRETS_LOCK:
        _RUNTIME_SECRETS.clear()


def _snapshot_runtime_secrets() -> Tuple[str, ...]:
    with _RUNTIME_SECRETS_LOCK:
        if not _RUNTIME_SECRETS:
            return ()
        return tuple(sorted(_RUNTIME_SECRETS, key=len, reverse=True))


def is_secret_field_name(field: str) -> bool:
    """Whether a key/attribute name denotes a secret field."""
    name = (field or "").lower()
    if not name or name in NOT_SECRET_FIELDS:
        return False
    return name.endswith(SECRET_FIELD_WORDS)


def _should_keep_value(name: str, val: str) -> bool:
    low = name.lower()
    if low in NOT_SECRET_FIELDS:
        return True
    if val in _PREVIOUS_REDACTED_MARKS:
        return True
    if low == "api_key_env" and ENV_VAR_NAME_RE.fullmatch(val.strip()):
        return True
    return False


def _redact_secret_value(m: "re.Match[str]") -> str:
    return m.group("p") + REDACTED


def _redact_secret_pair(m: "re.Match[str]") -> str:
    if _should_keep_value(m.group("name"), m.group("value")):
        return m.group(0)
    return m.group("head") + REDACTED + m.group("q2")


def _redact_unquoted_assign(m: "re.Match[str]") -> str:
    name = m.group("name")
    q = m.group("q") or ""
    val = m.group("qval") if q else m.group("uval")
    if name.lower() == "api_key_env":
        if ENV_VAR_NAME_RE.fullmatch(val.strip()):
            return m.group(0)
    elif _should_keep_value(name, val):
        return m.group(0)
    return m.group("head") + q + REDACTED + q


def _redact_cli_flag(m: "re.Match[str]") -> str:
    q = m.group("q") or ""
    val = m.group("qval") if q else m.group("uval")
    if val in _PREVIOUS_REDACTED_MARKS:
        return m.group(0)
    return m.group("head") + q + REDACTED + q


def extract_secret_literals(text: str) -> List[str]:
    """Extract literal secret values assigned or passed on CLI/shell text.

    Used to pass secret values from a tool call (e.g. `PASSWORD=hunter2; echo $PASSWORD`)
    into result sanitization so echoed values are also redacted in logs/ledgers.
    """
    if not text or not isinstance(text, str):
        return []
    found: List[str] = []
    seen: set[str] = set()
    candidates = []
    if ":" in text or "=" in text:
        candidates.extend((m.group("name"), m.group("value")) for m in SECRET_PAIR_RE.finditer(text))
        candidates.extend(
            (m.group("name"), m.group("qval") if m.group("q") else m.group("uval"))
            for m in UNQUOTED_SECRET_ASSIGN_RE.finditer(text)
        )
    if "-" in text:
        candidates.extend(
            ("", m.group("qval") if m.group("q") else m.group("uval"))
            for m in CLI_SECRET_FLAG_RE.finditer(text)
        )
    for name, val in candidates:
        cleaned = (val or "").strip()
        if len(cleaned) < 4 or cleaned in _PREVIOUS_REDACTED_MARKS:
            continue
        if name and _should_keep_value(name, cleaned):
            continue
        # Pure env-var references ($VAR, ${VAR}, %VAR%) are names, not literal secrets.
        if re.fullmatch(r"\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)|%[A-Za-z_][A-Za-z0-9_]*%", cleaned):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    return found


def redact_secrets_in_text(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """`text` with secret pairs, CLI flags, runtime secrets, and secret shapes redacted."""
    if not text or not isinstance(text, str):
        return text

    # 1. Exact runtime tokens + caller-provided literal secrets (longest first).
    literals: List[str] = list(_snapshot_runtime_secrets())
    if extra_secrets:
        for item in extra_secrets:
            if isinstance(item, str) and len(item) >= 4 and item not in literals:
                literals.append(item)
    if literals:
        literals.sort(key=len, reverse=True)
        for lit in literals:
            if lit in text:
                text = text.replace(lit, REDACTED)

    # 2. Quoted key/value pairs first.
    if ":" in text or "=" in text:
        text = SECRET_PAIR_RE.sub(_redact_secret_pair, text)

    # 3. Shape patterns & structured headers (HTTP Auth/Bearer/Cookie, URL creds, vendor prefixes)
    # BEFORE unquoted key=value so `Authorization: Bearer <tok>` hides `<tok>` rather than `Bearer`.
    for idx, pattern in enumerate(SECRET_VALUE_RES):
        if idx == 8 and "." not in text:
            continue
        if idx in (9, 10, 11) and ":" not in text and "bearer " not in text.lower() and "http" not in text.lower():
            continue
        text = pattern.sub(_redact_secret_value, text)

    # 4. Unquoted key/value assignments and CLI flags.
    if ":" in text or "=" in text:
        text = UNQUOTED_SECRET_ASSIGN_RE.sub(_redact_unquoted_assign, text)
    if "-" in text:
        text = CLI_SECRET_FLAG_RE.sub(_redact_cli_flag, text)

    return text


def redact_secrets(
    value: Any,
    field: str = "",
    *,
    extra_secret_fields: Optional[FrozenSet[str]] = None,
    extra_secrets: Optional[Iterable[str]] = None,
    max_depth: int = 12,
    _depth: int = 0,
) -> Any:
    """A copy of `value` with secrets replaced, at any depth.

    Redacted: any non-empty string under a field whose name is or ends in a
    `SECRET_FIELD_WORDS` word (`NOT_SECRET_FIELDS` excepted) or in
    `extra_secret_fields` — with `api_key_env` preserving valid env-var names —
    and in every other string, whatever `redact_secrets_in_text` finds.
    """
    if _depth > max_depth:
        return {"_depth_limit": True} if isinstance(value, dict) else REDACTED
    if isinstance(value, dict):
        return {
            k: redact_secrets(
                v,
                str(k),
                extra_secret_fields=extra_secret_fields,
                extra_secrets=extra_secrets,
                max_depth=max_depth,
                _depth=_depth + 1,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            redact_secrets(
                v,
                field,
                extra_secret_fields=extra_secret_fields,
                extra_secrets=extra_secrets,
                max_depth=max_depth,
                _depth=_depth + 1,
            )
            for v in value
        ]
    if not isinstance(value, str) or not value:
        return value
    name = field.lower()
    if extra_secret_fields and name in extra_secret_fields:
        return REDACTED
    if name == "api_key_env":
        if not ENV_VAR_NAME_RE.fullmatch(value.strip()):
            return REDACTED
        return value
    if is_secret_field_name(name):
        return REDACTED
    return redact_secrets_in_text(value, extra_secrets=extra_secrets)
