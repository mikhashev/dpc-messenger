"""A file being prepared holds the later sends of its own chat, and nothing else.

Seen live on 2026-12-27: a 28 GB file sent to a peer was copied and hashed for over
five minutes, and no other command of the window was read in that time. The
sends stayed on the socket's read loop because a text sent after a file must not
land before it. The order is now kept per chat (`in_chat_order`), off the loop.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from dpc_client_core.local_api import LocalApiServer, in_chat_order, slow_command
from dpc_client_core.service import CoreService

pytestmark = pytest.mark.asyncio

FILE_SENDS = ("send_file", "send_p2p_image", "send_voice_message", "send_p2p_attachments",
              "send_group_file", "send_group_image", "send_group_voice_message",
              "send_group_attachments", "send_to_telegram")
QUICK = ("send_p2p_message", "send_group_message", "send_group_agent_message",
         "send_attachments_again", "propose_new_session", "delete_conversation",
         "add_group_member", "remove_group_member", "leave_group", "delete_group",
         "set_group_agents")


class _Window:
    """The UI's socket: frames go in while the server reads, answers come out."""

    remote_address = ("127.0.0.1", 50000)

    def __init__(self):
        self.frames: asyncio.Queue = asyncio.Queue()
        self.answers = []

    async def recv(self):
        return await self.frames.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        frame = await self.frames.get()
        if frame is None:
            raise StopAsyncIteration
        return frame

    async def send(self, message):
        self.answers.append(json.loads(message))

    async def close(self, code=1000, reason=""):
        pass

    def say(self, command, **payload):
        self.frames.put_nowait(json.dumps({"id": f"{command}-{self.frames.qsize()}",
                                           "command": command, "payload": payload}))

    def answered(self):
        return [a["command"] for a in self.answers if a["command"] != "auth"]


class _Core:
    """Handlers with the marks of the real ones; a file waits until it is let go."""

    def __init__(self):
        self.started, self.done, self.gates = [], [], {}

    async def _file(self, chat, name):
        self.started.append(name)
        gate = self.gates[name] = asyncio.Event()
        await gate.wait()
        if name.startswith("bad"):
            raise RuntimeError("cannot read it")
        self.done.append(name)
        return {"status": "success"}

    @slow_command
    @in_chat_order
    async def send_file(self, node_id, file_path):
        return await self._file(node_id, file_path)

    @slow_command
    @in_chat_order
    async def send_group_file(self, group_id, file_path):
        return await self._file(group_id, file_path)

    @in_chat_order
    async def send_p2p_message(self, target_node_id, text):
        self.done.append(text)

    @in_chat_order
    async def send_group_message(self, group_id, text):
        self.done.append(text)

    @in_chat_order
    async def remove_group_member(self, group_id, node_id):
        self.done.append(f"removed {node_id}")

    @slow_command
    @in_chat_order(holds_later=False)
    async def end_conversation_session(self, conversation_id):
        return await self._file(conversation_id, "vote")

    async def cancel_file_transfer(self, transfer_id):
        self.done.append("cancelled")

    async def get_status(self):
        return {}


async def _settle():
    for _ in range(30):
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def window():
    core = _Core()
    server = LocalApiServer(core, port=0)
    server._auth_token = "tok"
    ws = _Window()
    ws.core = core
    ws.server = server
    ws.frames.put_nowait(json.dumps({"id": "a", "command": "auth", "token": "tok", "client": "ui"}))
    task = asyncio.create_task(server._handler(ws))
    await _settle()
    yield ws
    for gate in core.gates.values():
        gate.set()
    ws.frames.put_nowait(None)
    await asyncio.wait_for(task, 5)
    await _settle()
    assert not server._at_work, "nothing that is done is kept"


async def test_other_commands_are_answered_while_a_file_is_prepared(window):
    window.say("send_file", node_id="peer-a", file_path="big")
    window.say("get_status")
    window.say("cancel_file_transfer", transfer_id="t")
    window.say("send_p2p_message", target_node_id="peer-b", text="to b")
    window.say("send_group_message", group_id="group-1", text="to the group")
    await _settle()
    assert window.answered() == ["get_status", "cancel_file_transfer", "send_p2p_message",
                                 "send_group_message"]
    assert "big" not in window.core.done
    window.core.gates["big"].set()
    await _settle()
    assert window.answered()[-1] == "send_file"


async def test_a_text_sent_after_a_file_lands_after_it_in_the_same_chat(window):
    window.say("send_file", node_id="peer-a", file_path="big")
    window.say("send_p2p_message", target_node_id="peer-a", text="one")
    window.say("send_p2p_message", target_node_id="peer-a", text="two")
    await _settle()
    assert window.core.done == [] and window.answered() == []
    window.core.gates["big"].set()
    await _settle()
    assert window.core.done == ["big", "one", "two"]


async def test_two_files_of_one_chat_go_one_after_the_other_and_of_two_chats_together(window):
    window.say("send_group_file", group_id="group-1", file_path="first")
    window.say("send_group_file", group_id="group-1", file_path="second")
    window.say("send_file", node_id="peer-a", file_path="elsewhere")
    await _settle()
    assert window.core.started == ["first", "elsewhere"]
    window.core.gates["first"].set()
    await _settle()
    assert window.core.started == ["first", "elsewhere", "second"]


async def test_a_failed_file_lets_the_next_send_of_its_chat_go(window):
    window.say("send_file", node_id="peer-a", file_path="bad")
    window.say("send_p2p_message", target_node_id="peer-a", text="after")
    await _settle()
    window.core.gates["bad"].set()
    await _settle()
    assert window.core.done == ["after"]
    assert [a["status"] for a in window.answers if a["command"] == "send_file"] == ["ERROR"]


async def test_a_member_is_removed_after_the_file_already_being_sent_to_the_group(window):
    """The offer goes to the members as they were when the file was sent: `group_id`
    names the chat although the command carries a node id too."""
    window.say("send_group_file", group_id="group-1", file_path="big")
    window.say("remove_group_member", group_id="group-1", node_id="peer-b")
    await _settle()
    assert window.core.done == []
    window.core.gates["big"].set()
    await _settle()
    assert window.core.done == ["big", "removed peer-b"]


async def test_a_text_in_a_quiet_chat_stays_on_the_read_loop(window):
    """Inline, so a read sent right after it sees the text, also once a file has gone."""
    window.say("send_file", node_id="peer-a", file_path="big")
    await _settle()
    window.core.gates["big"].set()
    await _settle()
    ran_in = []

    async def note(**payload):
        ran_in.append(asyncio.current_task())
    note.dpc_in_chat_order = True
    window.core.send_p2p_message = note
    before = asyncio.all_tasks()
    window.say("send_p2p_message", target_node_id="peer-a", text="quick")
    await _settle()
    assert ran_in and ran_in[0] in before


async def test_a_send_waiting_its_turn_goes_out_after_the_window_closed(window):
    window.say("send_file", node_id="peer-a", file_path="big")
    window.say("send_p2p_message", target_node_id="peer-a", text="after")
    await _settle()
    window.frames.put_nowait(None)
    await _settle()
    window.core.gates["big"].set()
    await _settle()
    assert window.core.done == ["big", "after"]


async def _another(window, client):
    ws = _Window()
    ws.frames.put_nowait(json.dumps({"id": "a", "command": "auth", "token": "tok", "client": client}))
    return ws, asyncio.create_task(window.server._handler(ws))


@pytest.mark.parametrize("client, waits", [("ui", True), ("group_bridge:CC", False)])
async def test_the_order_outlives_a_window_that_connects_again_and_is_not_a_bridges(window, client, waits):
    window.say("send_group_file", group_id="group-1", file_path="big")
    await _settle()
    again, task = await _another(window, client)
    # Both may call it: the bridge posts through the agent's command
    command = "send_group_message" if client == "ui" else "send_group_agent_message"

    @in_chat_order
    async def agent_message(group_id, text, **_from_bridge):
        window.core.done.append(text)

    window.core.send_group_agent_message = agent_message
    again.say(command, group_id="group-1", text="after")
    await _settle()
    assert ("after" in window.core.done) != waits
    window.core.gates["big"].set()
    await _settle()
    assert "after" in window.core.done
    again.frames.put_nowait(None)
    await asyncio.wait_for(task, 5)


async def test_the_end_of_a_session_waits_for_the_file_and_holds_nothing(window):
    window.say("send_group_file", group_id="group-1", file_path="big")
    window.say("end_conversation_session", conversation_id="group-1")
    window.say("send_group_message", group_id="group-1", text="before the vote ends")
    await _settle()
    assert window.core.started == ["big"] and window.core.done == []
    window.core.gates["big"].set()
    await _settle()
    assert window.core.started == ["big", "vote"]
    assert window.core.done == ["big", "before the vote ends"]
    window.say("send_group_message", group_id="group-1", text="and later")
    await _settle()
    assert window.core.done[-1] == "and later"


async def test_the_real_end_of_a_session_holds_no_later_send():
    handler = CoreService.end_conversation_session
    assert handler.dpc_slow and handler.dpc_in_chat_order and not handler.dpc_holds_later


async def test_the_real_handlers_carry_the_marks():
    for name in FILE_SENDS:
        handler = getattr(CoreService, name)
        assert handler.dpc_slow and handler.dpc_in_chat_order, name
    for name in QUICK:
        handler = getattr(CoreService, name)
        assert handler.dpc_in_chat_order and not getattr(handler, "dpc_slow", False), name


async def test_every_command_marked_for_order_names_its_chat():
    """A payload field the dispatcher does not know would leave the command unordered."""
    import inspect
    from dpc_client_core.local_api import _CHAT_FIELDS

    for name in FILE_SENDS + QUICK:
        assert set(_CHAT_FIELDS) & set(inspect.signature(getattr(CoreService, name)).parameters), name
