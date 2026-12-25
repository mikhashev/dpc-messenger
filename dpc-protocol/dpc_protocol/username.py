"""Username rules: the optional, unique `@handle` of a node, distinct from its display name."""

import re
from typing import Any, Optional

USERNAME_MIN = 5
USERNAME_MAX = 32

# Telegram's shape: a letter first, then letters, digits and single underscores, no trailing underscore.
_USERNAME_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9]|_(?!_)){3,30}[A-Za-z0-9]$")


def normalize_username(username: Any) -> str:
    """The form a username is compared and stored in: no leading `@`, no case. Not text is no username."""
    return username.strip().lstrip("@").lower() if isinstance(username, str) else ""


def username_error(username: Any) -> Optional[str]:
    """Why a username is unusable, or None. An empty one is valid: it removes the username."""
    if username is not None and not isinstance(username, str):
        return "Username must be text"
    name = normalize_username(username)
    if not name:
        return None
    if len(name) < USERNAME_MIN:
        return f"Username must be at least {USERNAME_MIN} characters"
    if len(name) > USERNAME_MAX:
        return f"Username must be at most {USERNAME_MAX} characters"
    if not _USERNAME_RE.match(name):
        return "Username may use letters, digits and single underscores, and must start with a letter"
    return None


def clean_username(username: Any) -> Optional[str]:
    """The form a username is kept and shown in: the typed case, no spaces around, no leading `@`.
    None for an empty or an unusable one."""
    if not isinstance(username, str) or username_error(username):
        return None
    return username.strip().lstrip("@") or None
