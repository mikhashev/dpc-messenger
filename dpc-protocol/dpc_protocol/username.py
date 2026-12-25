"""Username rules: the optional, unique `@handle` of a node, distinct from its display name."""

import re
from typing import Optional

USERNAME_MIN = 5
USERNAME_MAX = 32

# Telegram's shape: a letter first, then letters, digits and single underscores, no trailing underscore.
_USERNAME_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9]|_(?!_)){3,30}[A-Za-z0-9]$")


def normalize_username(username: Optional[str]) -> str:
    """The form a username is compared and stored in: no leading `@`, no case."""
    return (username or "").strip().lstrip("@").lower()


def username_error(username: Optional[str]) -> Optional[str]:
    """Why a username is unusable, or None. An empty one is valid: it removes the username."""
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
