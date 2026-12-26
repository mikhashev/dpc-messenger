"""`watch`: the local API sends an event to the clients connected at that moment, so after a
lost connection the command reads what came meanwhile, and says what it cannot know."""

import asyncio
import json

import pytest
import pytest_asyncio
from websockets.asyncio.server import serve

from dpc_client_core import cli_watch

ME, PEER = "dpc-node-" + "1" * 32, "dpc-node-" + "2" * 32
GROUP = "group-abc"


class Backend:
    """A local API with chats, transfers and offers that can go away and come back."""

    def __init__(self):
        self.chats = {GROUP: ["g1"], PEER: ["p1"]}
        self.offers, self.transfers, self.broken = [], {}, set()
        self.clients, self.server, self.port = [], None, 0

    def answer(self, command, p):
        if command == "get_groups":
            return {"groups": [{"group_id": c} for c in self.chats if c.startswith("group-")]}
        if command == "get_status":
            return {"p2p_peers": [c for c in self.chats if c.startswith("dpc-node-")]}
        if command == "list_cached_peers":
            return {"peers": [{"node_id": PEER}]}
        if command == "get_file_offers":
            return {"offers": self.offers}
        if command == "get_file_transfer":
            row = self.transfers.get(p["transfer_id"])
            return {"transfer": row} if row else {"status": "error", "reason": "unknown_transfer"}
        assert command == "get_conversation_history", command
        if p["conversation_id"] in self.broken:
            return {"status": "error", "message": "unreadable"}
        ids = self.chats.get(p["conversation_id"], [])
        end = ids.index(p["before_message_id"]) if p.get("before_message_id") else len(ids)
        start = max(0, end - p["limit"])
        return {"messages": [{"message_id": i, "content": i, "role": "peer"} for i in ids[start:end]],
                "has_older": start > 0}

    async def handle(self, ws):
        async for raw in ws:
            m = json.loads(raw)
            payload = {} if m["command"] == "auth" else self.answer(m["command"], m["payload"])
            await ws.send(json.dumps({"id": m["id"], "status": "OK", "payload": {"status": "success", **payload}}))
            if m["command"] == "auth":
                self.clients.append(ws)

    async def up(self):
        self.server = await serve(self.handle, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def down(self):
        self.clients.clear()
        self.server.close()
        await self.server.wait_closed()

    async def push(self, event, **payload):
        for ws in self.clients:
            await ws.send(json.dumps({"event": event, "payload": payload}))


@pytest_asyncio.fixture
async def watched(tmp_path, monkeypatch):
    """Starts a watch and gives (backend, printed, start)."""
    monkeypatch.setattr(cli_watch, "RECONNECT_DELAYS_S", (0.05,))
    (tmp_path / ".ws_token").write_text("t", encoding="utf-8")
    backend, printed, tasks = Backend(), [], []
    await backend.up()
    monkeypatch.delenv("DPC_API_HOST", raising=False)
    monkeypatch.setenv("DPC_API_PORT", str(backend.port))

    async def start(**kw):
        watch = cli_watch.Watch(lambda line: printed.append(json.loads(line)), True, **kw)
        tasks.append(asyncio.create_task(watch.run(tmp_path)))
        await until(lambda: connections(printed) == 1)

    yield backend, printed, start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await backend.down()


def connections(printed):
    return len([r for r in printed if r.get("state") == "connected"])


async def until(true, limit_s=10):
    async with asyncio.timeout(limit_s):
        while not true():
            await asyncio.sleep(0.01)


async def away(backend, printed, meanwhile):
    """The backend's connection drops, `meanwhile` happens, and the watch is back."""
    before = connections(printed)
    await backend.down()
    await until(lambda: printed[-1].get("state") == "disconnected")
    meanwhile()
    await backend.up()
    await until(lambda: connections(printed) == before + 1)


def rows(printed, kind):
    return [r for r in printed if r["kind"] == kind]


@pytest.mark.asyncio
async def test_messages_are_printed_as_they_come_and_the_old_ones_are_not(watched):
    backend, printed, start = watched
    await start()
    await backend.push("group_text_received", group_id=GROUP, sender_node_id=PEER, text="hi", message_id="g2")
    await backend.push("new_p2p_message", sender_node_id=PEER, text="yo", message_id="p2")
    await until(lambda: len(rows(printed, "message")) == 2)
    assert [(m["conversation_id"], m["text"], m["missed"]) for m in rows(printed, "message")] == [
        (GROUP, "hi", False), (PEER, "yo", False)]


@pytest.mark.asyncio
async def test_what_came_while_it_was_away_is_printed_once_and_marked(watched):
    backend, printed, start = watched
    await start()
    await backend.push("new_p2p_message", sender_node_id=PEER, text="p2", message_id="p2")
    await until(lambda: rows(printed, "message"))
    await away(backend, printed, lambda: (backend.chats[PEER].extend(["p2", "p3", "p4"]),
                                          backend.chats[GROUP].append("g2")))
    # The event of a message the history already told of is not printed again.
    await backend.push("new_p2p_message", sender_node_id=PEER, text="p4", message_id="p4")
    await backend.push("new_p2p_message", sender_node_id=PEER, text="p5", message_id="p5")
    await until(lambda: rows(printed, "message")[-1]["message_id"] == "p5")
    got = [(m["message_id"], m["missed"]) for m in rows(printed, "message")]
    assert sorted(got) == [("g2", True), ("p2", False), ("p3", True), ("p4", True), ("p5", False)]
    assert not rows(printed, "gap")


@pytest.mark.asyncio
async def test_a_chat_that_began_while_it_was_away_is_read_from_its_start(watched):
    backend, printed, start = watched
    await start()
    await away(backend, printed, lambda: backend.chats.update({"group-new": ["n1", "n2"]}))
    assert [m["message_id"] for m in rows(printed, "message")] == ["n1", "n2"]
    assert not rows(printed, "gap")


@pytest.mark.asyncio
async def test_a_history_without_the_last_known_message_is_said_to_have_a_gap(watched):
    """A one-to-one chat after a restart of the backend: its earlier messages are gone."""
    backend, printed, start = watched
    await start()
    await away(backend, printed, lambda: backend.chats.update({PEER: ["p8", "p9"]}))
    assert [g["conversation_id"] for g in rows(printed, "gap")] == [PEER]
    assert [m["message_id"] for m in rows(printed, "message")] == ["p8", "p9"]


@pytest.mark.parametrize("came,gap", [(3, False), (4, True)])
@pytest.mark.asyncio
async def test_more_than_the_limit_is_a_gap_and_the_newest_are_kept(watched, monkeypatch, came, gap):
    monkeypatch.setattr(cli_watch, "MISSED_LIMIT", 3)
    backend, printed, start = watched
    await start()
    await away(backend, printed, lambda: backend.chats[GROUP].extend(f"m{i}" for i in range(came)))
    assert bool(rows(printed, "gap")) is gap
    assert [m["message_id"] for m in rows(printed, "message")] == [f"m{i}" for i in range(came)][-3:]


@pytest.mark.asyncio
async def test_the_ends_of_transfers_and_the_open_offers_are_caught_up(watched):
    backend, printed, start = watched
    await start()
    for name in ("done", "going", "lost"):
        await backend.push("file_transfer_offered", transfer_id=name, node_id=PEER, filename=name,
                           answer_seconds_left=120)
    await until(lambda: len(rows(printed, "file_offer")) == 3)

    def meanwhile():
        backend.transfers = {
            "done": {"transfer_id": "done", "status": "completed", "file_path": "/x/done", "node_id": PEER},
            "going": {"transfer_id": "going", "status": "transferring"}}
        backend.offers = [{"transfer_id": "new", "node_id": PEER, "filename": "new", "answer_seconds_left": 60}]

    await away(backend, printed, meanwhile)
    ends = {t["transfer_id"]: (t["status"], t["file_path"], t["filename"]) for t in rows(printed, "file_transfer")}
    assert ends == {"done": ("completed", "/x/done", "done"), "lost": ("unknown", None, "lost")}
    assert (rows(printed, "file_offer")[-1]["transfer_id"], rows(printed, "file_offer")[-1]["missed"]) == ("new", True)
    await backend.push("file_transfer_complete", transfer_id="going", node_id=PEER, status="completed",
                       file_path="/x/going")
    await until(lambda: len(rows(printed, "file_transfer")) == 3)
    assert rows(printed, "file_transfer")[-1]["missed"] is False


@pytest.mark.asyncio
async def test_an_offer_already_open_at_the_start_was_not_missed(watched):
    backend, printed, start = watched
    backend.offers = [{"transfer_id": "old", "node_id": PEER, "filename": "old", "answer_seconds_left": 60}]
    backend.transfers = {"old": {"transfer_id": "old", "status": "pending"}}
    await start()
    assert [(o["transfer_id"], o["missed"]) for o in rows(printed, "file_offer")] == [("old", False)]
    await away(backend, printed, lambda: None)
    assert len(rows(printed, "file_offer")) == 1


@pytest.mark.asyncio
async def test_two_files_of_one_message_are_both_printed(watched):
    backend, printed, start = watched
    await start()
    for name in ("a", "b"):
        await backend.push("new_p2p_message", sender_node_id=PEER, text="", message_id="m",
                           attachments=[{"type": "file", "filename": name}])
    await until(lambda: len(rows(printed, "message")) == 2)


@pytest.mark.asyncio
async def test_only_the_chats_asked_for(watched):
    backend, printed, start = watched
    await start(chats=[GROUP])
    await backend.push("new_p2p_message", sender_node_id=PEER, text="x", message_id="p2")
    await backend.push("group_text_received", group_id=GROUP, sender_node_id=PEER, text="y", message_id="g2")
    await until(lambda: rows(printed, "message"))
    await away(backend, printed, lambda: (backend.chats[PEER].append("p3"), backend.chats[GROUP].extend(["g2", "g3"])))
    assert [m["message_id"] for m in rows(printed, "message")] == ["g2", "g3"]


@pytest.mark.asyncio
async def test_one_unreadable_chat_does_not_end_the_watch(watched):
    backend, printed, start = watched
    backend.broken.add(GROUP)
    await start()
    assert [g["conversation_id"] for g in rows(printed, "gap")] == [GROUP]
    await backend.push("new_p2p_message", sender_node_id=PEER, text="x", message_id="p2")
    await until(lambda: rows(printed, "message"))


@pytest.mark.asyncio
async def test_a_watch_with_no_backend_ends_with_an_error(tmp_path):
    with pytest.raises(cli_watch.CliError, match="not running"):
        await cli_watch.Watch(print, True).run(tmp_path)


def test_a_separator_some_readers_split_on_does_not_break_a_line():
    line = cli_watch.dump({"text": "a\u2028b\x85c\u2029d\ne"})
    assert len(line.splitlines()) == 1 and json.loads(line)["text"] == "a\u2028b\x85c\u2029d\ne"
