"""
Agent chat bridge — an external agent (Claude Code or any harness) reads a 1:1
DPC agent chat and sends responses. File name is historical.

- READ: history.json (always on disk, survives End Session / New Session)
- WRITE: WebSocket to localhost:9999 (send_cc_agent_response command)
- ANALYZE: Ark thinking/tools/behavioral patterns

Identity: --as, else [agent_chat] cc_display_name. A 1:1 chat has no Group
Settings registration, so the name given is the name posted under.

Usage:
    python cc_agent_bridge.py                       # poll mode (5s interval)
    python cc_agent_bridge.py --once --last 5       # show last 5 messages
    python cc_agent_bridge.py --mentions             # mentions of this bridge's name
    python cc_agent_bridge.py --send "hello"         # send a response
    python cc_agent_bridge.py --send-attachment fix.patch --send "why"   # send a file
    python cc_agent_bridge.py --as TAG --send "hi"   # send/scan under another name
    python cc_agent_bridge.py --thinking             # show Ark thinking
    python cc_agent_bridge.py --analyze              # Ark behavioral analysis
"""

import json
import os
import sys
import time
import re
import asyncio
import argparse
from pathlib import Path

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Single source of truth for tool names — pulled from the live ToolRegistry
# so this CLI never drifts from the agent's actual registered tool set
# (CORE + RESTRICTED + any other registered tools, ~46 total in S149).
# Bridge lives next to dpc_client_core/, so the import path works when
# invoked as `python cc_agent_bridge.py` from this directory.
sys.path.insert(0, str(Path(__file__).parent))
from dpc_client_core.dpc_agent.tools.registry import ToolRegistry  # noqa: E402
from dpc_client_core.config_file import new_parser, read_text  # noqa: E402

_REGISTERED_TOOL_NAMES: frozenset | None = None


def _get_registered_tool_names() -> frozenset:
    """Lazy-load the full set of registered tool names from ToolRegistry.

    Cached after first call. Used as the fallback substring lexicon for
    extract_tool_calls() when the regex didn't find a tool name.
    """
    global _REGISTERED_TOOL_NAMES
    if _REGISTERED_TOOL_NAMES is None:
        try:
            _REGISTERED_TOOL_NAMES = frozenset(ToolRegistry().available_tools())
        except Exception:
            # Stand-alone fallback: at least the core safe subset
            from dpc_client_core.dpc_agent.tools.registry import (
                CORE_TOOL_NAMES,
                RESTRICTED_TOOL_NAMES,
            )
            _REGISTERED_TOOL_NAMES = CORE_TOOL_NAMES | RESTRICTED_TOOL_NAMES
    return _REGISTERED_TOOL_NAMES

from dpc_protocol.paths import dpc_home, resolve_module_home

_INITIAL_DPC_HOME = dpc_home()
DPC_HOME = _INITIAL_DPC_HOME
_INITIAL_CONFIG_PATH = DPC_HOME / "config.ini"
CONFIG_PATH = _INITIAL_CONFIG_PATH
POLL_INTERVAL = 5


def _dpc_home() -> Path:
    return resolve_module_home(DPC_HOME, _INITIAL_DPC_HOME)


def _read_config():
    """Read config.ini once, return configparser object.

    Through config_file, as Settings reads it: no interpolation (a '%' in a
    display name reads as typed) and UTF-8 with the locale's encoding as the
    fallback, so a legacy file in another encoding reads too.
    """
    config = new_parser()
    cfg_path = CONFIG_PATH if CONFIG_PATH != _INITIAL_CONFIG_PATH else _dpc_home() / "config.ini"
    if cfg_path.exists():
        config.read_string(read_text(cfg_path))
    return config


def _list_agents() -> list:
    """Return [(folder_id, display_name), ...] from ~/.dpc/agents/*/config.json.

    Sorted by folder id. Skips folders without a readable config.json.
    """
    agents = []
    agents_dir = _dpc_home() / "agents"
    if not agents_dir.exists():
        return agents
    for d in sorted(agents_dir.iterdir()):
        config_path = d / "config.json"
        if not (d.is_dir() and config_path.exists()):
            continue
        try:
            with open(config_path, encoding="utf-8") as f:
                cfg = json.load(f)
            name = cfg.get("name") or d.name
            agents.append((d.name, name))
        except (json.JSONDecodeError, OSError):
            continue
    return agents


def _format_agent_listing(agents: list) -> str:
    """Format an agent list for an error message."""
    return "\n".join(f"  {name}  (folder: {fid})" for fid, name in agents)


def _resolve_conversation_id(value: str) -> str:
    """Resolve a user-supplied --conversation-id to an agent folder id.

    Accepts either the agent's display name (`config.json:name`) or the
    folder id directly. If `value` matches a known agent name, return that
    agent's folder id. Otherwise return `value` unchanged so the caller can
    treat it as a raw folder name (e.g. for non-agent conversations).
    """
    if not value:
        return value
    for folder_id, name in _list_agents():
        if name == value:
            return folder_id
    return value


def _get_default_conversation_id() -> str:
    """Pick the only agent if exactly one exists. Raise otherwise.

    No magic fallback — if there are zero or multiple agents the caller
    must pick explicitly via --conversation-id.
    """
    agents = _list_agents()
    if not agents:
        raise FileNotFoundError(
            "No agents found in ~/.dpc/agents/. "
            "Specify --conversation-id NAME-OR-FOLDER explicitly."
        )
    if len(agents) > 1:
        raise ValueError(
            "Multiple agents found, specify --conversation-id NAME-OR-FOLDER:\n"
            + _format_agent_listing(agents)
        )
    return agents[0][0]


def _get_cc_display_name() -> str:
    """Config fallback: [agent_chat] cc_display_name in config.ini, "CC" when unset."""
    config = _read_config()
    return config.get("agent_chat", "cc_display_name", fallback="CC")


def _configured_display_name() -> str:
    """The name-neutral reader; the key it reads keeps its historical name."""
    return _get_cc_display_name()


def _identity_name(override=None) -> str:
    """The name this bridge posts and scans under: --as, else the configured name."""
    return override or _configured_display_name()


def _own_words(content: str) -> str:
    """`content` with its quoted lines and its code blanked, every place kept: a name in
    a quote or in code calls nobody (service.own_words)."""
    def blank(found):
        return " " * len(found.group())
    unquoted = re.sub(r"^[ \t]*>.*$", blank, content or "", flags=re.MULTILINE)
    return re.sub(r"```[\s\S]*?```|`[^`\n]+`", blank, unquoted)


def _is_mention(content: str, name: str) -> bool:
    """@<name> in content, case-insensitively; Cyrillic @сс only when the name is CC."""
    low = _own_words(content).lower()
    return f"@{name.lower()}" in low or (name.lower() == "cc" and "@сс" in low)


def _mentions_banner(name: str, n: int) -> str:
    """The --mentions header, naming the name scanned for."""
    return f"=== {n} mention(s) of @{name} ==="


def _get_ws_url() -> str:
    """Read WebSocket URL from config.ini, fallback to default."""
    config = _read_config()
    port = config.get("api", "port", fallback="9999")
    return f"ws://127.0.0.1:{port}"


def _get_history_path(conversation_id: str = None) -> Path:
    """Get history.json path for a conversation."""
    if conversation_id is None:
        conversation_id = _get_default_conversation_id()
    return _dpc_home() / "conversations" / conversation_id / "history.json"
WRITE_SETTLE_MS = 200  # wait after mtime change before reading (let backend finish writing)

_last_mtime = 0.0
_last_messages = []


# ─────────────────────────────────────────────────────────────
# READ — history.json (with mtime tracking to avoid race conditions)
# ─────────────────────────────────────────────────────────────

def read_history(last_n: int = 0, conversation_id: str = None) -> list:
    """Read messages from history.json. Always reads fresh from disk.

    Pass conversation_id to read a specific agent's chat; when omitted,
    the bridge falls back to the first agent alphabetically under
    ~/.dpc/agents/ (see _get_default_conversation_id).
    """
    global _last_mtime, _last_messages
    history_path = _get_history_path(conversation_id)
    if not history_path.exists():
        _last_messages = []
        return []
    try:
        # Always read fresh — no mtime cache (caused stale reads in cron mode)
        with open(history_path, encoding="utf-8") as f:
            data = json.load(f)
        _last_messages = data.get("messages", [])
        _last_mtime = history_path.stat().st_mtime
    except (json.JSONDecodeError, IOError):
        # File being written — return previous if available
        if _last_messages:
            return _last_messages[-last_n:] if last_n else _last_messages
        return []
    return _last_messages[-last_n:] if last_n else _last_messages


def find_mentions(messages: list, since_index: int = 0, name: str = None) -> list:
    """Mentions of `name` (default: the configured display name) after since_index:
    [(index, msg), ...]."""
    name = name or _configured_display_name()
    mentions = []
    for i, msg in enumerate(messages):
        if i < since_index:
            continue
        if msg.get("sender_name", "") == name:
            continue
        if _is_mention(msg.get("content", ""), name):
            mentions.append((i, msg))
    return mentions


def get_new_messages(messages: list, last_count: int) -> list:
    """Get messages added since last_count."""
    if len(messages) > last_count:
        return messages[last_count:]
    return []


class BackendUnreachable(Exception):
    """The local API did not answer as this node's backend; the text says why."""


async def _authenticate(ws, client: str) -> None:
    """Present the token the backend wrote at its start, as the first message."""
    token_path = _dpc_home() / ".ws_token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise BackendUnreachable(f"cannot read the auth token at {token_path}: {e}") from e
    await ws.send(json.dumps({"id": "bridge-auth", "command": "auth", "token": token,
                              "client": client}))
    try:
        answer = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
    except asyncio.TimeoutError:
        raise BackendUnreachable("no answer to the auth token in 5 s") from None
    except Exception:  # a refused token closes the socket
        answer = {}
    if answer.get("status") != "OK":
        raise BackendUnreachable(f"the auth token at {token_path} was refused; does another "
                                 "backend hold this port?")


async def _ask_backend(client: str) -> None:
    """Returns when this node's backend answers on its local API; raises BackendUnreachable."""
    import websockets
    url = _get_ws_url()
    try:
        async with websockets.connect(url, open_timeout=5) as ws:
            await _authenticate(ws, client)
    except BackendUnreachable:
        raise
    except Exception as e:
        raise BackendUnreachable(f"no local API at {url}: {e}") from e


def check_backend_status(conversation_id: str = None) -> dict:
    """Whether this node's backend answers on its local API, and how old history.json is."""
    config = _read_config()
    port = int(config.get("api", "port", fallback="9999"))
    status = {"backend": False, "port": port}
    try:
        asyncio.run(_ask_backend(f"agent_bridge:{_identity_name()}"))
        status["backend"] = True
    except BackendUnreachable as e:
        status["reason"] = str(e)
    # Check if history.json exists
    hp = _get_history_path(conversation_id)
    status["history_exists"] = hp.exists()
    if hp.exists():
        age_seconds = time.time() - hp.stat().st_mtime
        status["history_age_seconds"] = round(age_seconds)
    return status


# ─────────────────────────────────────────────────────────────
# WRITE — WebSocket send
# ─────────────────────────────────────────────────────────────

def _build_send_command(conversation_id: str, text: str, name: str = None,
                        attachments: list = None) -> dict:
    """The send_cc_agent_response command; the backend copies sender_name into the
    record, and stamps cc_display_name when it is absent (no --as)."""
    import uuid
    payload = {"conversation_id": conversation_id}
    # No `text` beside a file: a backend that knows no attachment then refuses the call.
    payload.update({"text": text} if not attachments else {"attachment": attachments[0]}
                   if len(attachments) == 1 else {"attachments": attachments})
    if name:
        payload["sender_name"] = name
    return {
        "id": str(uuid.uuid4())[:8],
        "command": "send_cc_agent_response",
        "payload": payload,
    }


# A file is copied and hashed before the answer comes; a large one takes a while.
FILE_REPLY_WAIT_S = 180


def _attachment_of(file_path: str, caption: str = "") -> dict:
    """The attachment of a send_cc_agent_response: the backend reads the path, and refuses the
    file when it is not the one with this hash and size. Raises OSError when it cannot be read."""
    from dpc_client_core.dpc_agent.tools.chat_files import file_digest
    path = Path(os.path.abspath(Path(file_path).expanduser())) if file_path.strip() else Path()
    # As it was typed: the backend judges what is behind a link or a mapped drive.
    if str(path).replace("\\", "/").startswith("//"):
        raise OSError(f"a network or device path: copy the file to a local folder: {file_path}")
    if not path.is_file():
        raise OSError(f"not a file: {file_path!r}")
    sha256, size, _head = file_digest(path)
    return {"kind": "file", "file_path": str(path), "caption": caption or "",
            "sha256": sha256, "size_bytes": size}


async def _reply_to(ws, command_id: str) -> dict:
    """The answer to `command_id`: the backend tells every client its events too, and the post's
    own agent_chat_message comes before the answer to the post."""
    while True:
        frame = json.loads(await ws.recv())
        if isinstance(frame, dict) and "event" not in frame and frame.get("id") == command_id:
            return frame


def _refusal_in(reply: dict) -> str:
    """Why the backend did not post, or "" when it did: the handler's own error comes under an
    OK envelope."""
    inner = reply.get("payload")
    inner = inner if isinstance(inner, dict) else {}
    if reply.get("status") == "OK" and str(inner.get("status", "")).lower() != "error":
        return ""
    return str(inner.get("message") or reply.get("message") or "the backend gave no reason")


async def send_response(text: str, conversation_id: str = None, name: str = None,
                        attachments: list = None) -> dict:
    """Send a response to the 1:1 agent chat via WebSocket, as `name` (--as);
    without one the backend stamps the configured display name. With `attachments`
    (`_attachment_of`) files are sent, and the first one's caption stands for the text."""
    if conversation_id is None:
        conversation_id = _get_default_conversation_id()
    try:
        import websockets
    except ImportError:
        print("[ERROR] websockets not installed. Run: pip install websockets")
        return {"status": "error", "message": "websockets not installed"}

    effective_name = _identity_name(name)
    if name and name != _configured_display_name():
        print(f"[INFO] posting as {name}")
    command = _build_send_command(conversation_id, text, name, attachments)
    what = ", ".join(f"file {Path(a['file_path']).name} ({a['size_bytes']} bytes, sha256 "
                     f"{a['sha256'][:16]})" for a in attachments or ()) or f"{len(text)} chars"
    asked = False

    try:
        async with websockets.connect(_get_ws_url()) as ws:
            try:
                await _authenticate(ws, f"agent_bridge:{effective_name}")
            except BackendUnreachable as e:
                print(f"[ERROR] {e}")
                return {"status": "error", "message": str(e)}

            asked = True  # before the send: a line that breaks in it may have carried the command
            await ws.send(json.dumps(command))
            # Wait for response (with timeout)
            try:
                result = await asyncio.wait_for(_reply_to(ws, command["id"]),
                                                timeout=FILE_REPLY_WAIT_S if attachments else 10)
                refused = _refusal_in(result)
                print(f"[{'NOT SENT' if refused else 'SENT'}] {what} → {conversation_id}: " + (f"ERROR {refused}" if refused else "OK"))
                return {**result, "status": "error", "message": refused} if refused else result
            except asyncio.TimeoutError:
                if attachments:
                    print(f"[UNKNOWN] {what}: no answer in {FILE_REPLY_WAIT_S} s; it may still be "
                          f"posted. Read the chat before sending it again")
                else:
                    print(f"[SENT] {what} → {conversation_id} (no response, timeout)")
                return {"status": "sent", "message": "timeout waiting for response"}
    except ConnectionRefusedError:
        print("[ERROR] Cannot connect to backend (ws://127.0.0.1:9999). Is it running?")
        return {"status": "error", "message": "connection refused"}
    except Exception as e:
        if asked:  # the connection broke after the command went out
            print(f"[UNKNOWN] {what}: no answer from the backend ({e}). Read the chat before "
                  f"sending it again")
            return {"status": "sent", "message": str(e)}
        print(f"[ERROR] WebSocket send failed: {e}")
        return {"status": "error", "message": str(e)}


def send_response_sync(text: str, conversation_id: str = None, name: str = None,
                       attachments: list = None) -> dict:
    """Synchronous wrapper for send_response."""
    return asyncio.run(send_response(text, conversation_id, name, attachments))


def send_attachment(file_paths: list, caption: str, conversation_id: str, name: str = None) -> int:
    """--send-attachment, one file or several in one message. Exit code: 0 posted; 1 refused or failed, nothing posted; 3 no answer
    in time, so it may still have been posted."""
    try:
        attachments = [_attachment_of(path, caption if i == 0 else "")
                       for i, path in enumerate(file_paths)]
    except OSError as e:
        print(f"[ERROR] Cannot read --send-attachment: {e}", file=sys.stderr)
        return 1
    status = send_response_sync("", conversation_id, name, attachments).get("status")
    return {"error": 1, "sent": 3}.get(status, 0)


# ─────────────────────────────────────────────────────────────
# ANALYZE — Ark behavior
# ─────────────────────────────────────────────────────────────

def extract_thinking(msg: dict) -> str:
    """Extract thinking content from a message."""
    return msg.get("thinking", "")


def extract_tool_calls(msg: dict) -> list:
    """Extract tool calls from streaming_raw output."""
    raw = msg.get("streaming_raw", "")
    if not raw:
        return []
    tools = re.findall(r'(?:calling|using|tool[_\s]call)[:\s]+(\w+)', raw, re.IGNORECASE)
    if not tools:
        # Fallback: substring-scan against the live ToolRegistry — keeps
        # this CLI in sync with every registered tool (core + restricted +
        # any extras) without drift.
        for tool in _get_registered_tool_names():
            if tool in raw:
                tools.append(tool)
    return tools


def analyze_ark(messages: list, last_n: int = 20) -> dict:
    """Analyze Ark's behavioral patterns. Returns analysis dict."""
    ark_msgs = [
        (i, m) for i, m in enumerate(messages)
        if m.get("sender_name", "").startswith("agent_")
    ][-last_n:]

    if not ark_msgs:
        return {"count": 0}

    total_thinking = 0
    tool_counts = {}
    long_thinking = []
    content_lengths = []

    for i, msg in ark_msgs:
        thinking = extract_thinking(msg)
        if thinking:
            total_thinking += 1
            if len(thinking) > 500:
                long_thinking.append((i, len(thinking)))

        tools = extract_tool_calls(msg)
        for t in tools:
            tool_counts[t] = tool_counts.get(t, 0) + 1

        content_lengths.append(len(msg.get("content", "")))

    avg_len = sum(content_lengths) / len(content_lengths) if content_lengths else 0

    return {
        "count": len(ark_msgs),
        "thinking_count": total_thinking,
        "total_tools": sum(tool_counts.values()),
        "tool_frequency": dict(sorted(tool_counts.items(), key=lambda x: -x[1])),
        "long_thinking": len(long_thinking),
        "avg_response_length": round(avg_len),
    }


# ─────────────────────────────────────────────────────────────
# FORMAT — display helpers
# ─────────────────────────────────────────────────────────────

def _records_by_id(messages: list) -> dict:
    from dpc_client_core.dpc_agent.context import records_by_id
    return records_by_id(messages)


def format_message(i: int, msg: dict, show_thinking: bool = False, show_tools: bool = False, full: bool = False,
                   by_id: dict = None) -> str:
    """Format a message for display; a reply names the one of `by_id` it answers."""
    from dpc_client_core.dpc_agent.context import answered_marker
    sender = msg.get("sender_name", "?")
    ts = msg.get("timestamp", "")[:19]
    content = msg.get("content", "")
    if full:
        preview = content.replace("\n", "\n       ")
    else:
        preview = content[:500].replace("\n", " ")
        if len(content) > 500:
            preview += "..."

    answers = answered_marker(msg, by_id or {})
    line = f"  [{i + 1}] {ts} {sender}{' ' + answers if answers else ''}: {preview}"

    if show_thinking:
        thinking = extract_thinking(msg)
        if thinking:
            line += f"\n       [THINKING] {thinking[:300].replace(chr(10), ' ')}..."

    if show_tools:
        tools = extract_tool_calls(msg)
        if tools:
            line += f"\n       [TOOLS] {', '.join(tools)}"

    return line


# ─────────────────────────────────────────────────────────────
# POLL — main loop
# ─────────────────────────────────────────────────────────────

def poll(show_thinking: bool = False, show_tools: bool = False, conversation_id: str = None,
         name: str = None):
    """Poll loop: watch for new messages and mentions of this bridge's name."""
    messages = read_history(conversation_id=conversation_id)
    last_count = len(messages)
    name = name or _configured_display_name()
    print(f"[Agent Bridge] Started as {name}. History: {last_count} msgs. Poll every {POLL_INTERVAL}s.")
    print(f"[Agent Bridge] Path: {_get_history_path(conversation_id)}")
    print(f"[Agent Bridge] Ctrl+C to stop.\n")

    try:
        while True:
            time.sleep(POLL_INTERVAL)
            messages = read_history(conversation_id=conversation_id)
            current_count = len(messages)

            if current_count > last_count:
                new_msgs = messages[last_count:]
                by_id = _records_by_id(messages)
                for i, msg in enumerate(new_msgs, last_count):
                    sender = msg.get("sender_name", "?")
                    is_mention = _is_mention(msg.get("content", ""), name) and sender != name
                    prefix = f">>> @{name} MENTION" if is_mention else "    NEW"
                    print(f"{prefix} {format_message(i, msg, show_thinking, show_tools, by_id=by_id)}")
                last_count = current_count
            elif current_count < last_count:
                print(f"[Agent Bridge] History reset: {last_count} -> {current_count}")
                last_count = current_count
    except KeyboardInterrupt:
        print("\n[Agent Bridge] Stopped.")


# ─────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    """The CLI; factored out so tests can read its help."""
    parser = argparse.ArgumentParser(
        prog="cc_agent_bridge.py",
        description="Agent chat bridge for an external agent: read a 1:1 agent chat, "
                    "scan for mentions of this bridge's name, send responses")
    parser.add_argument("--once", action="store_true", help="Single check, exit")
    parser.add_argument("--thinking", action="store_true", help="Show Ark thinking")
    parser.add_argument("--tools", action="store_true", help="Show tool calls")
    parser.add_argument("--last", type=int, default=5, help="Last N messages")
    parser.add_argument("--mentions", action="store_true",
                        help="Show mentions of this bridge's name")
    parser.add_argument("--analyze", action="store_true", help="Ark behavioral analysis")
    parser.add_argument("--send", type=str, help="Send a response as this bridge's name")
    parser.add_argument("--send-file", type=str, metavar="PATH",
                        dest="send_file",
                        help="Send a response read from a UTF-8 file. "
                             "Prefer this over --send when the message contains "
                             "backticks, code blocks, or other shell-special "
                             "characters — file I/O avoids bash command "
                             "substitution (rule #44 class).")
    parser.add_argument("--send-attachment", type=str, metavar="PATH", dest="send_attachment",
                        action="append",
                        help="Send a file; repeat the flag to put up to 10 files into one message; --send or --send-file beside it gives the words that "
                             "stand with it. Audio, images, pdf, txt, md, json, csv, patch, diff, zip, tar.gz, tgz; "
                             "no file of the DPC home but those in .cc_outbox. Exit 0: posted; "
                             "1: refused; 3: no answer, so look before sending it again")
    parser.add_argument("--status", action="store_true", help="Check backend/frontend status")
    parser.add_argument("--check", type=int, metavar="SINCE",
                        help="Scan full content for mentions of this bridge's name "
                             "since message index")
    parser.add_argument("--full", action="store_true", help="Show full message content without truncation")
    parser.add_argument("--as", type=str, dest="as_name", metavar="TAG",
                        help="Post/scan as this name (default: the configured "
                             "display name, [agent_chat] cc_display_name)")
    parser.add_argument("--conversation-id", type=str, default=None,
                        help="Target a specific agent chat by display name "
                             "(e.g. 'Ark') or folder id (e.g. 'agent_001'). "
                             "If omitted, the bridge uses the only agent when "
                             "exactly one exists; with multiple agents you "
                             "must specify which one.")
    return parser


def main():
    args = _build_parser().parse_args()
    conv_id = _resolve_conversation_id(args.conversation_id) if args.conversation_id else None

    # If --conversation-id was supplied but resolved to itself, the value
    # matched neither a display name nor any known agent folder. Warn the
    # user (don't exit — a non-agent conversation id is also legal here).
    if args.conversation_id and conv_id == args.conversation_id:
        known = _list_agents()
        if not any(fid == conv_id for fid, _ in known):
            print(
                f"[WARN] --conversation-id={conv_id!r} did not match any known agent.",
                file=sys.stderr,
            )
            if known:
                print("Known agents:", file=sys.stderr)
                print(_format_agent_listing(known), file=sys.stderr)

    # If no --conversation-id, eagerly resolve the default so we surface a
    # clean error (single bridge call, single message) instead of letting
    # the traceback bubble up from deep inside read_history()/check_status().
    if conv_id is None:
        try:
            conv_id = _get_default_conversation_id()
        except (FileNotFoundError, ValueError) as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(2)

    if args.status:
        status = check_backend_status(conv_id)
        print(f"Backend (port {status['port']}): "
              + ("UP" if status["backend"] else f"DOWN ({status['reason']})"))
        print(f"History: {'exists' if status.get('history_exists') else 'missing'}", end="")
        if 'history_age_seconds' in status:
            print(f" (last update {status['history_age_seconds']}s ago)")
        else:
            print()
        return

    name = _identity_name(args.as_name)

    if args.send_attachment is not None:
        words = args.send or ""
        if args.send_file:
            if args.send:
                print("Error: the words of a file come from --send or from --send-file, not both",
                      file=sys.stderr)
                sys.exit(2)
            try:
                words = Path(args.send_file).read_text(encoding="utf-8")
            except OSError as e:
                print(f"[ERROR] Cannot read --send-file at {args.send_file}: {e}", file=sys.stderr)
                sys.exit(1)
        sys.exit(send_attachment(args.send_attachment, words, conv_id, args.as_name))

    if args.send:
        send_response_sync(args.send, conversation_id=conv_id, name=args.as_name)
        return

    if args.send_file:
        try:
            text = Path(args.send_file).read_text(encoding="utf-8")
        except OSError as e:
            print(f"[ERROR] Cannot read --send-file at {args.send_file}: {e}",
                  file=sys.stderr)
            sys.exit(1)
        send_response_sync(text, conversation_id=conv_id, name=args.as_name)
        return

    if args.check is not None:
        from dpc_client_core.dpc_agent.context import answered_marker
        # Force fresh read — bypass any mtime cache
        global _last_mtime
        _last_mtime = 0.0
        messages = read_history(conversation_id=conv_id)
        count = len(messages)
        print(f"TOTAL: {count}")
        mentions = find_mentions(messages, since_index=args.check, name=name)
        needle = "@" + name.lower()
        by_id = _records_by_id(messages) if mentions else {}
        for i, msg in mentions:
            sender = msg.get("sender_name", "?")
            content = msg.get("content", "")
            idx = _own_words(content).lower().find(needle)
            if idx >= 0:
                ctx = content[max(0, idx - 20):idx + 100]
            else:
                ctx = content[:100]
            answers = answered_marker(msg, by_id)
            print(f"MENTION [{i}] {sender}{' ' + answers if answers else ''}: {ctx}")
        if not mentions:
            print("NO_MENTIONS")
        return

    messages = read_history(conversation_id=conv_id)
    print(f"[Agent Bridge] {len(messages)} messages in history.json\n")

    if args.analyze:
        print("=== Ark Behavioral Analysis ===")
        analysis = analyze_ark(messages)
        for k, v in analysis.items():
            print(f"  {k}: {v}")
        return

    if args.mentions:
        mentions = find_mentions(messages, name=name)
        print(_mentions_banner(name, len(mentions)))
        by_id = _records_by_id(messages)
        for i, msg in mentions:
            print(format_message(i, msg, args.thinking, args.tools, args.full, by_id))
        return

    if args.once:
        print(f"=== Last {args.last} messages ===")
        by_id = _records_by_id(messages)
        for i, msg in enumerate(messages[-args.last:], max(0, len(messages) - args.last)):
            print(format_message(i, msg, args.thinking, args.tools, args.full, by_id))
        return

    poll(show_thinking=args.thinking, show_tools=args.tools, conversation_id=conv_id, name=name)


if __name__ == "__main__":
    main()
