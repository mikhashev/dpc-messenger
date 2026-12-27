"""The local API client the CLI's commands share (`cli.py`, `cli_watch.py`, `cli_doctor.py`).

Its own module because `python -m dpc_client_core.cli` runs that file as `__main__`: a second
module importing `CliError` from `cli` would get another class, and `main` would not catch it.
"""
import asyncio
import collections
import configparser
import itertools
import json
import os
import unicodedata
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from dpc_client_core import config_file

START_COMMAND = "uv run python run_service.py"
AUTH_TIMEOUT_S = 5.0
FAST_TIMEOUT_S = 30.0


class CliError(Exception):
    """An outcome to print plainly and exit non-zero on, never a stack trace."""


class Refused(CliError):
    """The backend answered, and the answer is an error: the connection is still good."""


def dpc_home() -> Path:
    from dpc_protocol.paths import dpc_home as _resolve_dpc_home
    return _resolve_dpc_home()


def setting(home: Path, section: str, key: str, fallback: str) -> str:
    env = os.environ.get(f"DPC_{section.upper()}_{key.upper()}")
    if env is not None:
        return env
    config = config_file.new_parser()
    try:
        config.read_string(config_file.read_text(home / "config.ini"))
        return config.get(section, key)
    except (configparser.Error, OSError, UnicodeDecodeError):
        return fallback


def api_url(home: Path) -> str:
    host = setting(home, "api", "host", "127.0.0.1")
    port = setting(home, "api", "port", "9999")
    return f"ws://{host}:{port}"


class Api:
    """One authenticated local API connection."""

    def __init__(self, home: Path, keep_events: bool = False):
        self.home = home
        # Events that arrived while a command waited for its answer; dropped unless asked for.
        self._events: Optional[Deque[Dict[str, Any]]] = collections.deque() if keep_events else None
        self._ws = None
        self._ids = itertools.count(1)

    async def __aenter__(self) -> "Api":
        import websockets

        token_path = self.home / ".ws_token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError:
            raise CliError(
                f"No local API token at {token_path}. The backend writes it when it starts, "
                f"so it is not running here. Start it from dpc-client/core: {START_COMMAND}"
            )
        url = api_url(self.home)
        try:
            self._ws = await websockets.connect(
                # The backend caps what it reads, not what it sends, and an event over the
                # client's default 1 MiB would close this connection.
                url, open_timeout=AUTH_TIMEOUT_S, max_size=None)
        except (OSError, asyncio.TimeoutError):
            raise CliError(
                f"The backend does not answer at {url}. Start it from dpc-client/core: "
                f"{START_COMMAND} (this command is a client of a running backend)"
            )
        except Exception as e:  # a server that is up but is not the local API
            raise CliError(f"Could not open {url}: {e}")
        try:
            await self._ws.send(json.dumps({"id": "cli-auth", "command": "auth", "token": token, "client": "cli"}))
            answer = json.loads(await asyncio.wait_for(self._ws.recv(), AUTH_TIMEOUT_S))
        except Exception:
            await self._close()
            raise CliError(
                f"The backend at {url} refused the token in {token_path} (stale after a "
                "restart, or from another user's home). Restart the backend and try again."
            )
        if answer.get("status") != "OK":
            await self._close()
            raise CliError(f"The backend at {url} did not accept the token: {answer}")
        return self

    async def __aexit__(self, *exc) -> None:
        await self._close()

    async def _close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def call(self, command: str, payload: Optional[dict] = None,
                   timeout: float = FAST_TIMEOUT_S) -> Dict[str, Any]:
        """Send one command and return its response frame."""
        request_id = f"cli-{next(self._ids)}"

        async def _wait() -> Dict[str, Any]:
            await self._ws.send(json.dumps({"id": request_id, "command": command,
                                            "payload": payload or {}}))
            while True:
                message = json.loads(await self._ws.recv())
                if message.get("id") == request_id:
                    return message
                if self._events is not None and "event" in message:
                    self._events.append(message)

        try:
            return await asyncio.wait_for(_wait(), timeout)
        except asyncio.TimeoutError:
            raise CliError(f"The backend did not answer {command} within {timeout:.0f} s.")
        except Exception as e:
            raise CliError(f"The connection to the backend dropped during {command}: {e}")

    async def next_event(self) -> Dict[str, Any]:
        """The next `{"event", "payload"}` frame, those kept during a command first."""
        if self._events:
            return self._events.popleft()
        while True:
            try:
                message = json.loads(await self._ws.recv())
            except Exception as e:
                raise CliError(f"The connection to the backend dropped: {e}")
            if "event" in message:
                return message


def error_text(response: Dict[str, Any]) -> str:
    payload = response.get("payload")
    if isinstance(payload, dict):
        return str(payload.get("message") or payload.get("error") or payload)
    return str(payload)


async def ok(api: Api, command: str, payload: Optional[dict] = None) -> Dict[str, Any]:
    response = await api.call(command, payload)
    result = response.get("payload")
    if response.get("status") != "OK" or not isinstance(result, dict) \
            or result.get("status") == "error":
        raise Refused(f"{command} failed: {error_text(response)}")
    return result


def dump(value: Any, indent: Optional[int] = None) -> str:
    """JSON for `--json`. The characters some readers split lines on are escaped, so one
    line of `watch --json` stays one line whatever a peer wrote."""
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    for char in ("\x85", "\u2028", "\u2029"):
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text


def printable(text: Any) -> str:
    """A peer's text for a terminal: control characters, which could move the cursor or
    recolour the screen, are shown as `?`; newlines and tabs stay."""
    return "".join(
        c if c in "\n\t" or not unicodedata.category(c) in ("Cc", "Cf") or c == "\u200d" else "?"
        for c in str(text if text is not None else ""))


def message_text(row: Dict[str, Any]) -> str:
    """One message as text. Its lines are indented, so none can pass for the header of
    another message."""
    who = " ".join(printable(row.get("sender_name") or row.get("sender_node_id")
                             or row.get("role") or "?").split())
    lines = [f"{row.get('timestamp') or '-'}  {who}  [{row.get('message_id')}]"]
    lines += ["  " + line for line in printable(row.get("text")).split("\n")] if row.get("text") else []
    for att in row.get("attachments") or []:
        if isinstance(att, dict):
            name = " ".join(printable(att.get("filename") or "?").split())
            lines.append(f"  [{att.get('type') or 'file'}] {name}")
    return "\n".join(lines)


def message_row(record: Dict[str, Any], conversation_id: str) -> Dict[str, Any]:
    """A history record in the shape `history` and `watch` print."""
    return {
        "conversation_id": conversation_id,
        "message_id": record.get("message_id") or record.get("id"),
        "timestamp": record.get("timestamp"),
        "role": record.get("role"),
        "sender_node_id": record.get("sender_node_id"),
        "sender_name": record.get("sender_name"),
        "text": record.get("content") or "",
        "attachments": record.get("attachments") or [],
    }
