"""`watch`: messages and files as they come, for a client that must not miss any.

The local API sends an event to the clients connected at that moment and keeps none for the
others. So after every lost connection `watch` reads what it may have missed: the messages
newer than the last ones it knew in each chat, the file offers still open, and how the
transfers it had seen begin have ended. What was read that way carries `missed: true`.

What it cannot recover it says. One-to-one chats live in the backend's memory, so a backend
that restarted has none of their earlier messages; a transfer from before the restart is
`unknown`; a chat that ran past MISSED_LIMIT, or lost its last known message, gets a `gap`.
"""
import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from dpc_client_core.cli_api import (
    Api, CliError, Refused, dump, error_text, message_row, message_text, ok, printable,
)

RECONNECT_DELAYS_S = (1, 2, 5, 10, 30)  # the last one repeats
PAGE = 100
MISSED_LIMIT = 1000   # messages read back in one chat after a lost connection
SEEN_KEPT = 2000      # message ids remembered per chat

MESSAGE_EVENTS = ("new_p2p_message", "group_text_received", "group_file_received")
OFFER_EVENTS = ("file_transfer_offered", "image_offer_received", "voice_offer_received")
ENDED = ("completed", "cancelled", "failed")


async def messages_after(api: Api, chat: str, known: Set[str], limit: int) -> Tuple[List[Dict[str, Any]], bool]:
    """The messages newer than the newest one in `known`, oldest first, and whether it was met.

    Reads pages from the newest back and stops at `limit` messages.
    """
    rows: List[Dict[str, Any]] = []
    before = None
    while True:
        payload: Dict[str, Any] = {"conversation_id": chat, "limit": PAGE}
        if before:
            payload["before_message_id"] = before
        page = await ok(api, "get_conversation_history", payload)
        messages = [message_row(m, chat) for m in page.get("messages") or []]
        for row in reversed(messages):
            if row["message_id"] in known:
                return rows[::-1], True
            if len(rows) >= limit:
                return rows[::-1], False
            rows.append(row)
        before = messages[0]["message_id"] if messages else None
        if not page.get("has_older") or not before:
            return rows[::-1], False


class Watch:
    def __init__(self, emit, as_json: bool, chats: Optional[List[str]] = None):
        self._emit, self._as_json = emit, as_json
        self._only = set(chats or [])
        self._seen: Dict[str, Dict[str, None]] = {}   # chat -> message ids, oldest first
        self._transfers: Dict[str, Dict[str, Any]] = {}  # begun and not ended, as far as was heard
        self._offers: Set[str] = set()                # offers already printed
        self._begun = False

    # --- what is printed ----------------------------------------------------

    def _print(self, kind: str, row: Dict[str, Any], missed: bool = False) -> None:
        item = {"kind": kind, "missed": missed, **row}
        if self._as_json:
            self._emit(dump(item))
        elif kind == "message":
            self._emit(f"{row['conversation_id']}  " + message_text(row) + ("  (missed)" if missed else ""))
        else:
            words = [f"{k}={' '.join(printable(v).split())}" for k, v in row.items() if v not in (None, "")]
            self._emit(f"{kind}  " + "  ".join(words) + ("  (missed)" if missed else ""))

    def _wanted(self, chat: Optional[str]) -> bool:
        return not self._only or chat in self._only

    def _remember(self, chat: str, message_id: Optional[str]) -> None:
        if message_id:
            seen = self._seen.setdefault(chat, {})
            seen[message_id] = None
            while len(seen) > SEEN_KEPT:
                del seen[next(iter(seen))]

    # --- events ----------------------------------------------------------------

    def event(self, name: str, payload: Dict[str, Any]) -> None:
        if name in MESSAGE_EVENTS:
            self._message(payload)
        elif name in OFFER_EVENTS:
            self._offer(payload)
        elif name == "file_transfer_started":
            self._track(payload)
        elif name in ("file_transfer_complete", "file_transfer_cancelled"):
            self._ended(payload)

    def _message(self, payload: Dict[str, Any]) -> None:
        sender = payload.get("sender_node_id")
        chat = payload.get("group_id") or payload.get("conversation_id") or sender
        if chat == "user":
            return  # this node's own sent file, echoed without its chat; the transfer's end is printed
        message_id, attachments = payload.get("message_id"), payload.get("attachments") or []
        # Several files of one message come under one id, so only plain text is a repeat.
        repeat = message_id in self._seen.get(chat, {}) and not attachments
        self._remember(chat, message_id)
        if repeat or not self._wanted(chat):
            return
        self._print("message", {
            "conversation_id": chat, "message_id": message_id, "timestamp": payload.get("timestamp"),
            "role": "user" if sender == "user" else None, "sender_node_id": sender,
            "sender_name": payload.get("sender_name"), "text": payload.get("text") or "",
            "attachments": attachments,
        })

    def _track(self, payload: Dict[str, Any]) -> None:
        self._transfers[payload.get("transfer_id")] = {
            "node_id": payload.get("node_id"), "group_id": payload.get("group_id"),
            "filename": payload.get("filename")}

    def _offer(self, payload: Dict[str, Any], missed: bool = False) -> None:
        transfer_id = payload.get("transfer_id")
        if transfer_id in self._offers:
            return
        self._offers.add(transfer_id)
        self._track(payload)
        if self._wanted(payload.get("group_id") or payload.get("node_id")):
            row = {key: payload.get(key) for key in (
                "transfer_id", "node_id", "sender_name", "group_id", "filename", "size_bytes",
                "mime_type", "answer_seconds_left")}
            # Without a deadline a rule of this node has already answered.
            row["needs_answer"] = payload.get("answer_seconds_left") is not None
            self._print("file_offer", row, missed)

    def _ended(self, payload: Dict[str, Any], missed: bool = False) -> None:
        transfer_id = payload.get("transfer_id")
        known = self._transfers.pop(transfer_id, {})
        self._offers.discard(transfer_id)
        row = {key: payload.get(key) if payload.get(key) is not None else known.get(key) for key in (
            "transfer_id", "node_id", "group_id", "direction", "filename", "status", "reason", "file_path")}
        if self._wanted(row["group_id"] or row["node_id"]):
            self._print("file_transfer", row, missed)

    # --- what came while nobody listened ------------------------------------------

    async def _chats(self, api: Api) -> List[str]:
        if self._only:
            return sorted(self._only)
        groups = (await ok(api, "get_groups")).get("groups") or []
        peers = (await ok(api, "get_status")).get("p2p_peers") or []
        cached = (await ok(api, "list_cached_peers")).get("peers") or []
        return list(dict.fromkeys([*(g["group_id"] for g in groups), *peers,
                                   *(p["node_id"] for p in cached), *self._seen]))

    async def catch_up(self, api: Api) -> None:
        """At the start: note where every chat stands. Later: print what is newer than that."""
        was_away = self._begun
        for chat in await self._chats(api):
            try:
                await (self._missed_messages if was_away else self._note)(api, chat)
            except Refused as e:  # one unreadable chat must not end the watch of the others
                self._print("gap", {"conversation_id": chat, "reason": str(e)}, missed=was_away)
        self._begun = True
        for transfer_id in list(self._transfers):
            await self._missed_end(api, transfer_id)
        for offer in (await ok(api, "get_file_offers")).get("offers") or []:
            self._offer(offer, missed=was_away)

    async def _note(self, api: Api, chat: str) -> None:
        answer = await ok(api, "get_conversation_history", {"conversation_id": chat, "limit": PAGE})
        self._seen.setdefault(chat, {})
        for record in answer.get("messages") or []:
            self._remember(chat, record.get("message_id") or record.get("id"))

    async def _missed_messages(self, api: Api, chat: str) -> None:
        known = set(self._seen.get(chat, {}))
        rows, met = await messages_after(api, chat, known, MISSED_LIMIT)
        if not met and (known or len(rows) >= MISSED_LIMIT):
            self._print("gap", {"conversation_id": chat, "reason":
                                "the last known message is not among those the backend still has, or "
                                f"more than {MISSED_LIMIT} came; earlier ones may be missing here"}, missed=True)
        self._seen.setdefault(chat, {})
        for row in rows:
            self._remember(chat, row["message_id"])
            self._print("message", row, missed=True)

    async def _missed_end(self, api: Api, transfer_id: str) -> None:
        response = await api.call("get_file_transfer", {"transfer_id": transfer_id})
        payload = response.get("payload") or {}
        transfer = payload.get("transfer")
        if transfer is None:
            why = payload.get("reason") or error_text(response)
            self._ended({"transfer_id": transfer_id, "status": "unknown", "reason": why}, missed=True)
        elif transfer.get("status") in ENDED:
            self._ended(transfer, missed=True)

    # --- the loop --------------------------------------------------------------------

    async def run(self, home: Path) -> int:
        failures = 0
        while True:
            try:
                async with Api(home, keep_events=True) as api:
                    await self.catch_up(api)
                    failures = 0
                    self._print("connection", {"state": "connected"})
                    while True:
                        frame = await api.next_event()
                        self.event(frame["event"], frame.get("payload") or {})
            except CliError as e:
                if not self._begun:
                    raise  # never connected: say so and end, as every other command does
                if failures == 0:
                    self._print("connection", {"state": "disconnected", "reason": str(e)})
            await asyncio.sleep(RECONNECT_DELAYS_S[min(failures, len(RECONNECT_DELAYS_S) - 1)])
            failures += 1


async def cmd_watch(args, home: Path, emit) -> int:
    return await Watch(emit, args.json, args.chat).run(home)
