"""The owner's view of a conversation's session archives, for the chat window.

A session archive is one closed session, `archive/YYYY/MM/<timestamp>_<reason>_session.json`
under the conversation's store. This module finds and describes them for
`get_session_archive_info` and reads one for `get_conversation_history`
(`session_archive`). It only reads: nothing here puts a record back into a live
history. The agents' own readers, with their access rule, are `dpc_agent/tools/archive.py`.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dpc_protocol.paths import dpc_home

from . import conversation_paths

# An archive can be tens of MiB and a chat can have hundreds, so a list reads the
# start of each: the message count and the first messages are there.
HEAD_BYTES = 64 * 1024
FIRST_MESSAGE_CHARS = 200

_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})_(.+)_session\.json$")
_COUNT = re.compile(r'"message_count":\s*(\d+)')
_MESSAGES = re.compile(r'"messages":\s*\[')


def archive_dir_of(conversation_id: str) -> Path:
    """The conversation's archive folder, slugged store included; ValueError for an unsafe id."""
    return conversation_paths.resolve_store_dir(
        dpc_home() / "conversations", conversation_id) / "archive"


def archive_files(archive_dir: Path) -> List[Path]:
    """Every session archive, oldest first: by name, so the flat layout of old files sorts too."""
    return sorted(archive_dir.rglob("*_session.json"), key=lambda p: p.name)


def _first_message(messages: Any) -> Optional[Dict[str, str]]:
    for msg in messages if isinstance(messages, list) else []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str) and content.strip():
            return {"sender_name": str(msg.get("sender_name") or ""),
                    "content": " ".join(content[:4 * FIRST_MESSAGE_CHARS].split())[:FIRST_MESSAGE_CHARS]}
    return None


def _messages_in(head: str, start: int) -> List[Any]:
    """The whole messages that fit in `head`, from the position after the opening bracket."""
    decoder, found, pos = json.JSONDecoder(), [], start
    while True:
        while pos < len(head) and head[pos] in " \t\r\n,":
            pos += 1
        try:
            msg, pos = decoder.raw_decode(head, pos)
        except ValueError:
            return found
        found.append(msg)


def describe(path: Path) -> Dict[str, Any]:
    """One row of the list. A file that cannot be read keeps its name and says nothing else."""
    row = {"filename": path.name, "archived_at": "", "reason": "", "message_count": 0,
           "first_message": None}
    named = _NAME.match(path.name)
    if named:
        try:
            row["archived_at"] = datetime.strptime(
                named[1], "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            pass
        row["reason"] = named[2]
    try:
        with open(path, "rb") as f:
            raw = f.read(HEAD_BYTES + 1)
        head = raw[:HEAD_BYTES].decode("utf-8", errors="ignore")
        opening = _MESSAGES.search(head)
        count = _COUNT.search(head, 0, opening.start()) if opening else None
        if len(raw) > HEAD_BYTES and named and count:
            row["message_count"] = int(count[1])
            row["first_message"] = _first_message(_messages_in(head, opening.end()))
            return row
        data = json.loads(path.read_text(encoding="utf-8"))
        row.update(archived_at=data.get("archived_at") or row["archived_at"],
                   reason=data.get("session_reason") or row["reason"],
                   message_count=data.get("message_count", 0),
                   first_message=_first_message(data.get("messages")))
    except (OSError, ValueError, AttributeError):
        pass
    return row


def read(conversation_id: str, filename: Any) -> Dict[str, Any]:
    """The archive named `filename` of this conversation, whole.

    The name is looked up among the archives that exist and never joined to a
    path, so it cannot name a file outside the folder. ValueError when there is none.
    """
    path = next((p for p in archive_files(archive_dir_of(conversation_id))
                 if p.name == filename), None)
    if path is None:
        raise ValueError(f"session_archive {filename!r} is not in this conversation's archive")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"session_archive {filename!r} cannot be read: {e}")
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list):
        raise ValueError(f"session_archive {filename!r} holds no messages")
    return {**data, "messages": [m for m in messages if isinstance(m, dict)]}
