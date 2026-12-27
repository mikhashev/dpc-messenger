"""The backend's command-line client: `uv run python -m dpc_client_core.cli ...`.

It is a client of a backend that is already running on this machine, not a second
backend. It reads the local API token from `~/.dpc/.ws_token`, opens the local API
WebSocket, sends `auth` first and then ordinary `{"id", "command", "payload"}` frames,
the way the Tauri UI and `cc_agent_bridge.py` do. Nothing here touches a peer or the
gateway directly; every verb is one or two existing local API commands.

    connect <dpc://host:port?node_id=...>   test_port, connect_to_peer, then which transport
    connect <dpc-node-...>                  connect_via_dht, then which transport
    status                                  this node, its version and its connected peers
    peers                                   connected peers and the ones in the peer cache
    history <chat> [--limit N] [--before ID | --after ID]
    files                                   the file offers waiting for an answer
    files accept | reject <transfer id>...  answer them
    files state <transfer id>               what a transfer is doing or how it ended
    watch [--chat ID]...                    messages and files as they come, and after a lost
                                            connection the ones that came meanwhile
    register-tag <group id> <tag>           let an external agent post under a tag
    doctor                                  whether this node is healthy; exit 1 if it is not
    gateway state [--check] | key | rotate --yes | lines [--model ID]

`--json` on status, peers, history, files, watch, doctor and gateway state prints JSON (watch: one
object a line), and an error there is `{"error": "..."}`. Exit codes: 0 done, 1 an error, a refusal or
a failed check, 2 a malformed command or `gateway rotate` without --yes.

The home is `Path.home() / ".dpc"` because that is where the backend writes
`.ws_token` (local_api.py `WS_TOKEN_PATH`); the API host and port come from
`[api]` in `config.ini` or `DPC_API_HOST` / `DPC_API_PORT`, as `Settings.get` reads them.
"""
import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from dpc_client_core.cli_api import (  # noqa: F401 - api_url is read through this module by its users
    START_COMMAND, Api, CliError, api_url, dpc_home, dump, error_text, message_row, message_text,
    ok, printable, setting,
)
from dpc_client_core.cli_doctor import cmd_doctor
from dpc_client_core.cli_watch import cmd_watch, messages_after
from dpc_client_core.running_code import code_line

PORT_TEST_TIMEOUT_S = 20.0
CONNECT_TIMEOUT_S = 120.0
GATEWAY_KEY_NAME = ".gateway_key"  # gateway.py GATEWAY_KEY_NAME
DIRECT_TLS_STRATEGIES = ("ipv4_direct", "ipv6_direct")
# `get_status` rows carry `peer_proved` (p2p_manager.peer_proof). A backend from before
# 2026-11-01 sends only `strategy_used`; there the two direct strategies are the ones that
# hand back a p2p_manager.PeerConnection, whose type is "direct_tls".


async def _transport_report(api: Api, node_id: str, emit) -> bool:
    """Say which transport the connection to `node_id` uses; True when it is direct TLS."""
    peer = None
    for attempt in range(5):
        response = await api.call("get_status")
        if response.get("status") != "OK":
            raise CliError(f"get_status failed: {error_text(response)}")
        for row in (response.get("payload") or {}).get("peer_info") or []:
            if row.get("node_id") == node_id:
                peer = row
                break
        if peer is not None:
            break
        if attempt < 4:
            await asyncio.sleep(0.5)
    if peer is None:
        raise CliError(f"{node_id} is not in the backend's list of connected peers, "
                       "so there is no transport to report.")
    strategy = peer.get("strategy_used")
    emit(f"transport: {strategy or 'unknown'}"
         + (f" ({peer['connection_type']})" if peer.get("connection_type") else ""))
    proved = peer.get("peer_proved")
    if proved is None:
        proved = strategy in DIRECT_TLS_STRATEGIES
    if proved:
        emit("direct TLS: yes. This is the proved connection the gateway's peer route needs.")
        return True
    emit("direct TLS: no. The gateway's peer route (ADR-041) serves a peer's models only "
         "over a proved direct TLS connection, so inference through this peer will not work.")
    return False


def _check_target(target: str) -> None:
    if target.startswith("dpc://"):
        _parse_uri(target)
    elif not target.startswith("dpc-node-"):
        raise CliError(f"'{target}' is neither a dpc:// URI nor a node id (dpc-node-...).")


def _parse_uri(uri: str):
    from dpc_protocol.utils import parse_dpc_uri
    try:
        return parse_dpc_uri(uri)
    except Exception as e:
        raise CliError(f"Bad URI: {e} Expected dpc://<host>:<port>?node_id=dpc-node-...")


async def cmd_connect(api: Api, target: str, emit) -> int:
    _check_target(target)
    if target.startswith("dpc://"):
        return await _connect_uri(api, target, emit)
    return await _connect_node_id(api, target, emit)


async def _connect_uri(api: Api, uri: str, emit) -> int:
    host, port, node_id = _parse_uri(uri)

    probe = await api.call("test_port", {"uri": uri}, PORT_TEST_TIMEOUT_S)
    if probe.get("status") == "OK" and isinstance(probe.get("payload"), dict):
        result = probe["payload"]
        ok = bool(result.get("success"))
        emit(f"port check {host}:{port}: {'open' if ok else 'unreachable'} - {result.get('message', '')}")
        if not ok:
            emit("Not connecting: nothing answers at that address. Check the host's address, "
                 "that its backend runs, and that the port is forwarded.")
            return 1
    elif "Unknown or non-async command" in error_text(probe):
        # local_api.ALLOWED_COMMANDS does not list test_port yet; the connect below runs
        # the same preflight inside p2p_manager.connect_directly.
        emit("port check: skipped (this backend does not expose test_port over the local API)")
    else:
        raise CliError(f"test_port failed: {error_text(probe)}")

    emit(f"connecting to {node_id} ...")
    response = await api.call("connect_to_peer", {"uri": uri}, CONNECT_TIMEOUT_S)
    if response.get("status") != "OK":
        emit(f"connect failed: {error_text(response)}")
        return 1
    payload = response.get("payload")
    if isinstance(payload, dict) and payload.get("status") == "error":
        message = str(payload.get("message", ""))
        if "is blocked" in message:
            emit(f"blocked: {message} This peer is blocked; unblock it first "
                 "(the Unblock button, or unblock_peer), then connect again.")
        else:
            emit(f"connect failed: {message}")
        return 1
    emit("connected.")
    await _transport_report(api, node_id, emit)
    return 0


def dht_seeds(home: Path) -> List[str]:
    raw = setting(home, "dht", "seed_nodes", "")
    return [s.strip() for s in raw.split(",") if s.strip()]


async def _connect_node_id(api: Api, node_id: str, emit) -> int:
    seeds = dht_seeds(api.home)
    emit("searching: the DHT, the peer cache, then the other connection tiers "
         f"(DHT seed nodes: {', '.join(seeds) if seeds else 'none'})")
    if not seeds:
        emit("[dht] seed_nodes is empty, so a fresh node has no one to ask. Unless the peer "
             "cache already knows this node, the search will fail: connect with a dpc:// URI "
             "(dpc://<host>:<port>?node_id=<id>) or add a seed to [dht] seed_nodes.")
    response = await api.call("connect_via_dht", {"node_id": node_id}, CONNECT_TIMEOUT_S)
    if response.get("status") != "OK":
        emit(f"connect failed: {error_text(response)}")
        return 1
    payload = response.get("payload") or {}
    if payload.get("status") != "success":
        message = str(payload.get("message", ""))
        if "is blocked" in message:
            emit(f"blocked: {message} This peer is blocked; unblock it first "
                 "(the Unblock button, or unblock_peer), then connect again.")
        else:
            emit(f"connect failed: {message or payload}")
        return 1
    emit(f"connected via {payload.get('method') or 'unknown'}.")
    await _transport_report(api, node_id, emit)
    return 0


async def cmd_status(api: Api, args, emit) -> int:
    status = await ok(api, "get_status")
    # The node's addresses are left out: this output gets pasted into chats.
    result = {
        "node_id": status.get("node_id"),
        "version": status.get("version"),
        "commit": status.get("commit"),
        "modified": status.get("modified"),
        "operation_mode": status.get("operation_mode"),
        "connection_status": status.get("connection_status"),
        "peers": [_peer_row(row) for row in status.get("peer_info") or []],
        "cached_peers_count": status.get("cached_peers_count"),
    }
    if args.json:
        emit(dump(result, indent=2))
        return 0
    emit(f"node id: {result['node_id']}")
    emit(f"version: {code_line(result) if result['version'] else 'unknown'}")
    emit(f"mode: {result['operation_mode']} ({result['connection_status']})")
    emit(f"connected peers: {len(result['peers'])}")
    for peer in result["peers"]:
        emit(_peer_line(peer))
    emit(f"peers in the cache: {result['cached_peers_count']}")
    return 0


def _peer_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {"node_id": row.get("node_id"), "name": row.get("name"), "is_connected": True,
            "strategy_used": row.get("strategy_used"),
            "connection_type": row.get("connection_type"), "peer_proved": row.get("peer_proved"),
            "stated_code": row.get("stated_code") or {}}


def _peer_line(peer: Dict[str, Any]) -> str:
    name = " ".join(printable(peer.get("name") or "").split())
    if peer["is_connected"]:
        how = f"connected, {peer.get('strategy_used') or 'unknown transport'}"
        how += ", direct TLS" if peer.get("peer_proved") else ""
        how += f", says it runs {code_line(peer['stated_code'])}" if peer.get("stated_code") else ""
    else:
        how = f"not connected, last seen {peer.get('last_seen') or 'never'}"
    return f"  {peer['node_id']}  {name or '-'}  ({how})"


async def cmd_peers(api: Api, args, emit) -> int:
    status = await ok(api, "get_status")
    cached = await ok(api, "list_cached_peers")
    peers = [_peer_row(row) for row in status.get("peer_info") or []]
    known = {peer["node_id"]: peer for peer in peers}
    for row in cached.get("peers") or []:
        peer = known.get(row.get("node_id"))
        if peer is not None:
            peer["name"] = peer["name"] or row.get("display_name")
            peer["last_seen"] = row.get("last_seen")
        else:
            peers.append({"node_id": row.get("node_id"), "name": row.get("display_name"),
                          "is_connected": False, "last_seen": row.get("last_seen")})
    if args.json:
        emit(dump({"peers": peers}, indent=2))
    elif not peers:
        emit("No peers yet. Connect to one with: connect dpc://<host>:<port>?node_id=dpc-node-...")
    else:
        for peer in peers:
            emit(_peer_line(peer))
    return 0


async def cmd_history(api: Api, args, emit) -> int:
    if args.after:
        rows, found = await messages_after(api, args.chat, {args.after}, args.limit)
        if not found:
            raise CliError(f"Message {args.after} was not found among the newest {args.limit} messages "
                           f"of {args.chat}, so what followed it cannot be told. Raise --limit, or read "
                           "without --after.")
        whole = await ok(api, "get_conversation_history", {"conversation_id": args.chat, "limit": 1})
        result = {"conversation_id": args.chat, "messages": rows,
                  "message_count": whole.get("message_count"), "has_older": True}  # the one it follows
    else:
        payload = {"conversation_id": args.chat, "limit": args.limit}
        if args.before:
            payload["before_message_id"] = args.before
        answer = await ok(api, "get_conversation_history", payload)
        result = {"conversation_id": args.chat,
                  "messages": [message_row(m, args.chat) for m in answer.get("messages") or []],
                  "message_count": answer.get("message_count"), "has_older": answer.get("has_older")}
    if args.json:
        emit(dump(result, indent=2))
        return 0
    for row in result["messages"]:
        emit(message_text(row))
    if not result["messages"]:
        emit("No messages.")
    elif result.get("has_older") and not args.after:
        emit(f"(older messages: add --before {result['messages'][0]['message_id']})")
    return 0


async def cmd_files(api: Api, args, emit) -> int:
    action = args.files_action
    if action == "state":
        transfer = (await ok(api, "get_file_transfer", {"transfer_id": args.transfer_id}))["transfer"]
        if args.json:
            emit(dump(transfer, indent=2))
            return 0
        for key in ("transfer_id", "direction", "node_id", "group_id", "filename", "size_bytes",
                    "status", "reason", "file_path", "ended_at"):
            if transfer.get(key) is not None:
                emit(f"{key}: {printable(transfer[key])}")
        return 0
    if action in ("accept", "reject"):
        answer = await ok(api, "answer_file_offers", {action: args.transfer_ids})
        if args.json:
            emit(dump(answer, indent=2))
        else:
            for word in ("accepted", "rejected"):
                for transfer_id in answer.get(word) or []:
                    emit(f"{word}: {transfer_id}")
            for transfer_id in answer.get("gone") or []:
                emit(f"gone: {transfer_id} (it had already ended; ask the sender to send the file again)")
            for transfer_id, why in (answer.get("failed") or {}).items():
                emit(f"failed: {transfer_id}: {printable(why)}")
        return 1 if answer.get("gone") or answer.get("failed") else 0
    offers = (await ok(api, "get_file_offers")).get("offers") or []
    if args.json:
        emit(dump({"offers": offers}, indent=2))
    elif not offers:
        emit("No file is waiting for an answer.")
    else:
        for offer in offers:
            name = " ".join(printable(offer.get("filename")).split())
            emit(f"{offer.get('transfer_id')}  {name}  {offer.get('size_bytes')} bytes  from "
                 f"{offer.get('node_id')}  {offer.get('answer_seconds_left')} s left")
    return 0


async def cmd_register_tag(api: Api, args, emit) -> int:
    me = (await ok(api, "get_status")).get("node_id")
    groups = (await ok(api, "get_groups")).get("groups") or []
    group = next((g for g in groups if g.get("group_id") == args.group), None)
    if group is None:
        raise CliError(f"This node has no group {args.group}.")
    agents = list((group.get("agents") or {}).get(me) or [])
    if f"ext:{args.tag}" in agents:
        emit(f"{args.tag} is already registered in {args.group}.")
        return 0
    # The command replaces the whole list, so the ones already there go with it.
    await ok(api, "set_group_agents", {"group_id": args.group, "agent_ids": [*agents, f"ext:{args.tag}"]})
    emit(f"{args.tag} is registered in {args.group}.")
    return 0


async def cmd_gateway(args, home: Path, emit) -> int:
    action = args.gateway_action
    if action == "key":
        # Read only, as gateway.py's _load_or_create_key reads it, but never creating one.
        path = home / GATEWAY_KEY_NAME
        try:
            key = path.read_text(encoding="utf-8").strip()
        except OSError:
            raise CliError(f"No gateway key at {path}. The gateway has not started yet: set "
                           "[gateway] enabled = true in config.ini and start the backend once.")
        if not key:
            raise CliError(f"The gateway key file {path} is empty.")
        emit(key)
        return 0
    if action == "rotate" and not args.yes:
        emit("Refusing to rotate without --yes. Rotating the gateway key makes the old one "
             "401 from the next request on: every IDE or tool configured with it stops working "
             "until you paste the new key. Run again with --yes to rotate.")
        return 2
    async with Api(home) as api:
        if action == "state":
            state = await ok(api, "get_gateway_state")
            if args.json:
                emit(dump(state, indent=2))
            else:
                _print_state(state, emit)
            return 1 if args.check and state.get("enabled") and not state.get("running") else 0
        if action == "rotate":
            result = await ok(api, "rotate_gateway_key")
            emit(f"new gateway key: {result.get('key')}")
            emit(f"key file: {result.get('key_file')}")
            emit("The old key no longer works; update every client that used it.")
            return 0
        payload = {"selected_id": args.model} if args.model else {}
        result = await ok(api, "get_gateway_client_lines", payload)
        emit(f"model: {result.get('selected_id')}")
        for row in result.get("lines") or []:
            emit(f"\n# {row.get('client')}" + (f" - {row['note']}" if row.get("note") else ""))
            emit(row.get("text", ""))
        return 0


def _print_state(state: Dict[str, Any], emit) -> None:
    emit(f"enabled: {state.get('enabled')}  (restart re-reads [gateway] enabled)")
    emit(f"running: {state.get('running')}")
    emit(f"listens on: {state.get('bind')}:{state.get('port')}")
    emit(f"key: {state.get('key_masked') or '(none yet)'}")
    emit(f"key file: {state.get('key_file')}")
    emit(f"serving local: {', '.join(state.get('serving_local') or []) or '-'}")
    emit(f"serving vendor: {', '.join(state.get('serving_vendor') or []) or '-'}")
    if state.get("serving_error"):
        emit(f"serving lists refused: {state['serving_error']}")
    if not state.get("enabled"):
        emit("The gateway is off. Set [gateway] enabled = true in config.ini and restart the backend.")
    elif not state.get("running"):
        emit("The gateway is enabled but no listener holds the port; read the backend's log.")


def _limit(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 500:
        raise argparse.ArgumentTypeError("must be from 1 to 500")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dpc_client_core.cli",
        description="Command-line client of a D-PC backend that is already running on this "
                    f"machine (start it with: {START_COMMAND}).")
    sub = parser.add_subparsers(dest="command", required=True)
    as_json = argparse.ArgumentParser(add_help=False)
    # SUPPRESS: `files --json` and `files state ID --json` share the word, and a subcommand's
    # default would overwrite what its parent has read.
    as_json.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    parser.set_defaults(json=False)
    sub.add_parser("status", parents=[as_json], help="this node and its connected peers")
    sub.add_parser("peers", parents=[as_json], help="connected and cached peers")
    history = sub.add_parser("history", parents=[as_json], help="the messages of a chat, oldest first")
    history.add_argument("chat", help="a group id (group-...) or a peer's node id (dpc-node-...)")
    history.add_argument("--limit", type=_limit, default=100, help="how many messages at most, 1 to 500 (default 100)")
    where = history.add_mutually_exclusive_group()
    where.add_argument("--before", metavar="ID", help="the messages just before this one")
    where.add_argument("--after", metavar="ID", help="the messages that came after this one")
    files = sub.add_parser("files", parents=[as_json], help="file offers: list, accept, reject, state")
    fsub = files.add_subparsers(dest="files_action")
    for word in ("accept", "reject"):
        answer = fsub.add_parser(word, parents=[as_json], help=f"{word} waiting offers")
        answer.add_argument("transfer_ids", nargs="+", metavar="transfer_id")
    fsub.add_parser("state", parents=[as_json], help="what a transfer is doing or how it ended"
                    ).add_argument("transfer_id")
    watch = sub.add_parser("watch", parents=[as_json], help="print messages and files as they come")
    watch.add_argument("--chat", action="append", metavar="ID", help="only this chat; may be repeated")
    tag = sub.add_parser("register-tag", help="let an external agent post in a group under a tag")
    tag.add_argument("group")
    tag.add_argument("tag", help="letters, digits and underscore")
    sub.add_parser("doctor", parents=[as_json], help="check this node; exit 1 when a check fails")
    connect = sub.add_parser("connect", help="connect to a peer by dpc:// URI or node id")
    connect.add_argument("target", help="dpc://host:port?node_id=dpc-node-... or dpc-node-...")
    gateway = sub.add_parser("gateway", help="the OpenAI- and Anthropic-compatible gateway (IDE door)")
    gsub = gateway.add_subparsers(dest="gateway_action", required=True)
    state = gsub.add_parser("state", parents=[as_json], help="enabled, running, port, masked key")
    state.add_argument("--check", action="store_true",
                       help="exit 1 when the gateway is enabled and does not run")
    gsub.add_parser("key", help="print the gateway key in clear (reads ~/.dpc/.gateway_key)")
    rotate = gsub.add_parser("rotate", help="make a new key; the old one stops working")
    rotate.add_argument("--yes", action="store_true", help="confirm: every client with the old key breaks")
    lines = gsub.add_parser("lines", help="paste-ready client configuration, key in clear")
    lines.add_argument("--model", help="menu id the single-model blocks are written for")
    return parser


API_COMMANDS = {"status": cmd_status, "peers": cmd_peers, "history": cmd_history,
                "files": cmd_files, "register-tag": cmd_register_tag}


async def amain(argv: Sequence[str], home: Optional[Path] = None, emit=print) -> int:
    args = build_parser().parse_args(list(argv))
    home = home or dpc_home()
    try:
        if args.command == "gateway":
            return await cmd_gateway(args, home, emit)
        if args.command == "doctor":
            return await cmd_doctor(args, home, emit)
        if args.command == "watch":
            return await cmd_watch(args, home, emit)
        if args.command == "connect":
            _check_target(args.target)  # a malformed target is named before the backend is asked
        async with Api(home) as api:
            if args.command == "connect":
                return await cmd_connect(api, args.target, emit)
            return await API_COMMANDS[args.command](api, args, emit)
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        if args.json:
            emit(dump({"error": str(e)}))
        return 1


def main(argv: Optional[Sequence[str]] = None, home: Optional[Path] = None) -> int:
    # The masked key carries an ellipsis; a pipe on Windows would otherwise get the
    # locale code page (as cc_group_chat_bridge.py does it).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            # By line: `watch` into a pipe must not wait for a full buffer.
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    try:
        return asyncio.run(amain(sys.argv[1:] if argv is None else argv, home))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
