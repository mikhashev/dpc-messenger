"""Two or more whole nodes sending each other messages with files, in one process.

Real CoreService send paths, FileTransferManager, handlers, P2PCoordinator,
firewall and ConversationMonitor; only the wire (`FileNetwork`) and the UI socket
(`node.events`) stand in. The answer clocks (120 s at the receiver, 180 s at the
sender) are held by `AnswerClocks` and fired by hand.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from dpc_client_core import attachment_offers
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.managers import file_transfer_manager as ftm
from dpc_client_core.message_handlers.file_cancel_handler import FileCancelHandler
from dpc_client_core.message_handlers.file_complete_handler import FileCompleteHandler
from dpc_client_core.message_handlers.file_offer_handler import FileOfferHandler
from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.service import CoreService

GROUP = "group-0000000000aa"
ASK = {"file_transfer": {"nodes": {}, "groups": {}}}


def node_id(letter):
    return "dpc-node-" + letter * 32


class AnswerClocks:
    """Stands in for `asyncio.sleep` in the answer clocks: they run out when told to."""

    def __init__(self):
        self.running = []  # (seconds, event)

    async def sleep(self, seconds):
        out = asyncio.Event()
        self.running.append((seconds, out))
        await out.wait()

    def run_out(self, seconds):
        for span, out in self.running:
            if span == seconds:
                out.set()


class FileNetwork:
    def __init__(self):
        self.nodes = {}
        self.in_flight = 0
        self.frames = []  # (to, from, command, payload)
        self.errors = []
        self.change_offer = {}   # sender -> payload -> payload, what that node puts on the wire
        self.refuse_to_send = set()  # (sender, command): the connection fails under it
        self.cut = False             # no connection: a send fails, what is on its way is lost
        self.lose = None             # (sender, command, payload) -> bool: lost without a word
        self.chunks_go = asyncio.Event()  # cleared: a chunk stays with its sender, which is held under way
        self.chunks_go.set()

    async def send(self, me, to, message):
        if message["command"] == "FILE_CHUNK":
            await self.chunks_go.wait()
        if (me, message["command"]) in self.refuse_to_send:
            raise ConnectionError("the connection is gone")
        if self.cut:
            raise OSError(64, "the network name is no longer available")
        # As bytes would be: nothing on one node is an object of the other
        command, payload = message["command"], json.loads(json.dumps(message["payload"]))
        if command == "FILE_OFFER" and me in self.change_offer:
            payload = self.change_offer[me](payload)
        self.in_flight += 1
        asyncio.get_running_loop().create_task(self._deliver(to, me, command, payload))

    async def _deliver(self, to, frm, command, payload):
        try:
            await asyncio.sleep(0)
            if self.cut or (self.lose and self.lose(frm, command, payload)):
                return
            node = self.nodes[to]
            self.frames.append((to, frm, command, payload))
            service, manager = node.service, node.manager
            if command == "FILE_OFFER":
                await FileOfferHandler(service).handle(frm, payload)
            elif command == "FILE_ACCEPT":
                await manager.handle_file_accept(frm, payload["transfer_id"])
            elif command == "FILE_CHUNK":
                await manager.handle_file_chunk(frm, payload)
            elif command == "FILE_CHUNK_RETRY":
                await manager.handle_file_chunk_retry(frm, payload)
            elif command == "FILE_COMPLETE":
                await FileCompleteHandler(service).handle(frm, payload)
            elif command == "FILE_CANCEL":
                await FileCancelHandler(service).handle(frm, payload)
        except Exception as e:  # noqa: BLE001 - reported by `settle`
            self.errors.append(f"{command} to {to[9:10]}: {type(e).__name__}: {e}")
        finally:
            self.in_flight -= 1

    async def until(self, true, what, limit_s=10.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit_s
        while not true():
            assert not self.errors, self.errors
            assert loop.time() < deadline, f"never happened: {what}"
            await asyncio.sleep(0.01)

    async def settle(self, quiet_s=0.25, limit_s=10.0):
        """Wait until nothing has crossed the network for `quiet_s`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit_s
        seen, since = -1, loop.time()
        while True:
            assert loop.time() < deadline, "the network never went quiet"
            await asyncio.sleep(0.02)
            if self.in_flight or len(self.frames) != seen:
                seen, since = len(self.frames), loop.time()
            elif loop.time() - since >= quiet_s:
                assert not self.errors, self.errors
                return

    def sent(self, frm, command):
        return [p for _to, f, c, p in self.frames if f == frm and c == command]

    async def close(self):
        for node in self.nodes.values():
            node.manager.active_transfers.clear()
            for task in list(node.manager.background_tasks):
                task.cancel()
        await asyncio.sleep(0.05)


class Node:
    def __init__(self, net, root: Path, letter, peers, rules=None, max_uploads=3):
        self.net, self.me, self.root = net, node_id(letter), root / letter
        self.root.mkdir(parents=True, exist_ok=True)
        self.rules = rules or ASK
        self.peers = [node_id(p) for p in peers]
        self.max_uploads = max_uploads
        self.start()

    def start(self):
        """A run of the node: what it holds in memory is new, its histories are read off disk."""
        self.events, self.monitors = [], {}
        rules_path = self.root / "privacy_rules.json"
        if not rules_path.exists():
            rules_path.write_text(json.dumps(self.rules), encoding="utf-8")
        s = self.service = CoreService.__new__(CoreService)
        s.settings = MagicMock()
        s.settings.get = lambda section, key, default=None: (
            str(self.max_uploads) if key == "max_concurrent_transfers" else default)
        s.settings.get_vision_max_image_size_mb = lambda: 10.0
        s.firewall = ContextFirewall(rules_path)

        async def send(to, message):
            await self.net.send(self.me, to, message)

        async def broadcast(name, payload):
            self.events.append((name, json.loads(json.dumps(payload))))

        s.p2p_manager = SimpleNamespace(
            node_id=self.me, peers={p: SimpleNamespace(node_id=p, connection_type="webrtc") for p in self.peers},
            send_message_to_peer=send, get_display_name=lambda: self.me[9:10])
        s.local_api = SimpleNamespace(broadcast_event=broadcast)
        self.manager = s.file_transfer_manager = ftm.FileTransferManager(
            p2p_manager=s.p2p_manager, firewall=s.firewall, settings=s.settings,
            storage_base_path=self.root, service=s, local_api=s.local_api)
        s.peer_metadata = {}
        s.hub_client = None
        s.llm_manager = MagicMock(providers={})
        s.group_manager = SimpleNamespace(
            _get_conversation_dir=self.conversation_dir,
            get_group=lambda g: SimpleNamespace(group_id=g, members=[self.me, *self.peers], name="team"))
        s._processed_message_ids, s._max_processed_ids = set(), 10000
        s._upload_semaphore = asyncio.Semaphore(3)
        s._handle_group_agent_mentions = AsyncMock()
        s._check_agent_cc_mention = AsyncMock()
        s._maybe_transcribe_voice_message = AsyncMock()
        s.reset_cc_agent_chain = MagicMock()
        s._notify_peers_of_provider_changes = AsyncMock()
        s._get_or_create_conversation_monitor = self.monitor
        s.conversation_monitors = self.monitors
        self.connected = list(self.peers)
        self.coordinator = s.p2p_coordinator = P2PCoordinator(s)
        self.coordinator.get_connected_peers = lambda: list(self.connected)
        self.net.nodes[self.me] = self

    def conversation_dir(self, conversation_id):
        return self.root / "conversations" / conversation_id

    def monitor(self, conversation_id, *_a, **_kw):
        if conversation_id not in self.monitors:
            monitor = ConversationMonitor(
                conversation_id=conversation_id, participants=[], llm_manager=MagicMock())
            folder = self.conversation_dir(conversation_id)
            folder.mkdir(parents=True, exist_ok=True)
            monitor._get_conversation_dir = lambda: folder
            monitor.load_history()
            self.monitors[conversation_id] = monitor
        return self.monitors[conversation_id]

    def named(self, name):
        return [p for n, p in self.events if n == name]

    def questions(self):
        return self.named("file_transfer_offered")

    def attachments(self, conversation_id):
        """The files of the newest message, as the record holds them."""
        return self.monitor(conversation_id).message_history[-1]["attachments"]

    def statuses(self, conversation_id):
        return [a.get("status") for a in self.attachments(conversation_id)]

    def received(self, conversation_id):
        folder = self.conversation_dir(conversation_id) / "files"
        return sorted(p.name for p in folder.glob("*") if p.is_file()) if folder.exists() else []

    def outbox(self, count, size=1000):
        folder = self.root / "outbox"
        folder.mkdir(exist_ok=True)
        paths = [folder / f"clip{i}.mp4" for i in range(count)]
        for i, path in enumerate(paths):
            path.write_bytes(bytes([65 + i]) * (size + i))
        return [{"kind": "file", "file_path": str(p)} for p in paths]


def hold_the_clocks(monkeypatch):
    clocks = AnswerClocks()
    monkeypatch.setattr(ftm, "_answer_sleep", clocks.sleep)
    monkeypatch.setattr(attachment_offers, "HELD_BACK_POLL_S", 0.01)
    return clocks
