"""A peer writes to one agent of another node; the agent's node decides, and the turn is a stranger's.

The agent's owner turns direct messages on per agent (off by default). A request for an agent that is absent,
an external agent, or one that takes none gets the same one word, so asking cannot map a node's agents. The
turn runs with no owner door and a foreign asker (ADR-053), the answer goes to the asker alone, and a blocked
node, a repeated id and an oversized text run nothing. A node asks only an agent it shares a group with, and
only so much at a time; one question takes one answer.

The agent is a stub; the handlers, the module and `CoreService.send_agent_dm` are real.
"""

import asyncio
import types

import pytest

from dpc_client_core import agent_dm, agent_profiles
from dpc_client_core.message_handlers.agent_dm_handler import AgentDmHandler, AgentDmReplyHandler
from dpc_client_core.service import CoreService

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
OTHER = "dpc-node-" + "c" * 32


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _P2P:
    node_id = ME

    def __init__(self):
        self.sent = []

    async def send_message_to_peer(self, node_id, message):
        self.sent.append((node_id, message))

    def get_display_name(self):
        return "Me"


class _Manager:
    def __init__(self, answer="the answer"):
        self.calls = []
        self.answer = answer

    async def process_message(self, **kwargs):
        self.calls.append(kwargs)
        return self.answer


class _Provider:
    def __init__(self, manager):
        self.manager = manager

    async def _ensure_manager(self, agent_id):
        return self.manager


class _Registry:
    held = {"agent_001", "agent_002"}

    def get_agent(self, agent_id):
        return {"agent_id": agent_id} if agent_id in self.held else None


class _Firewall:
    def __init__(self, blocked=()):
        self.blocked = set(blocked)

    def is_blocked(self, node_id):
        return node_id in self.blocked


class _Monitor:
    def __init__(self):
        self.messages = []

    async def on_message(self, message):
        self.messages.append(message)

    def save_history(self):
        pass

    def get_last_msg_index(self):
        return len(self.messages) - 1


class _Groups:
    """One room: this node with two agents in it, and the asker."""

    def __init__(self, members=(ME, PEER), agents=("agent_001", "agent_002", "agent_999", "ext:CC")):
        self.room = types.SimpleNamespace(members=list(members), agents={ME: list(agents)})

    def get_groups_for_peer(self, node_id):
        return [self.room] if node_id in self.room.members else []


class _Service:
    def __init__(self, manager=None, blocked=(), groups=None):
        self.group_manager = groups or _Groups()
        self.local_api = _Api()
        self.p2p_manager = _P2P()
        self.firewall = _Firewall(blocked)
        self.manager = manager or _Manager()
        self.llm_manager = type("L", (), {"providers": {"dpc_agent": _Provider(self.manager)}})()
        self._processed_message_ids = set()
        self.monitors = {}

    def _peer_name(self, node_id):
        return "Peer"

    def _get_agent_display_name(self, agent_id):
        return f"Name of {agent_id}"

    def _get_or_create_conversation_monitor(self, conversation_id):
        return self.monitors.setdefault(conversation_id, _Monitor())


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_profiles, "_path", lambda: tmp_path / "agent_profiles.json")
    monkeypatch.setattr(agent_dm, "_path", lambda: tmp_path / "agent_dms.json")
    monkeypatch.setattr("dpc_client_core.dpc_agent.utils.AgentRegistry", _Registry)
    return tmp_path


async def settle():
    others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if others:
        await asyncio.gather(*others)


def ask(agent_id="agent_001", text="hello", message_id="m1" * 8, **extra):
    return {"agent_id": agent_id, "text": text, "message_id": message_id, **extra}


def replies(service):
    return [m["payload"] for node, m in service.p2p_manager.sent if m["command"] == "AGENT_DM_REPLY"]


@pytest.mark.asyncio
async def test_an_agent_takes_no_direct_message_until_its_owner_says_so_and_then_answers_the_asker_alone(home):
    service = _Service()
    handler = AgentDmHandler(service)

    await handler.handle(PEER, ask())
    await settle()
    assert service.manager.calls == []
    assert replies(service) == [{"agent_id": "agent_001", "in_reply_to": "m1" * 8, "error": agent_dm.NOT_AVAILABLE}]

    agent_profiles.set_dm_available("agent_001", True)
    service.p2p_manager.sent.clear()
    await handler.handle(PEER, ask(message_id="m2" * 8, text="what is 2+2?"))
    await settle()

    (call,) = service.manager.calls
    assert call["message"] == "what is 2+2?"
    assert call["message_source"] == "peer_dm"
    assert call["conversation_id"] == agent_dm.asker_conversation_id(PEER)
    assert call["asker"].is_owner is False and call["asker"].node_id == PEER
    assert call["chat_context"]["person"]["is_owner"] is False
    (sent,) = service.p2p_manager.sent
    assert sent[0] == PEER and sent[1]["command"] == "AGENT_DM_REPLY"
    assert sent[1]["payload"]["text"] == "the answer" and sent[1]["payload"]["in_reply_to"] == "m2" * 8
    assert sent[1]["payload"]["agent_name"] == "Name of agent_001"


@pytest.mark.asyncio
async def test_an_absent_agent_an_external_one_and_one_with_messages_off_are_refused_in_one_word(home):
    agent_profiles.set_dm_available("agent_001", True)  # on, so only the others differ
    service = _Service()
    handler = AgentDmHandler(service)

    for index, agent_id in enumerate(["agent_999", "ext:CC", "agent_002", "../x", "", None, 7]):
        await handler.handle(PEER, ask(agent_id=agent_id, message_id=f"id{index}" * 4))
    await settle()

    assert service.manager.calls == []
    assert {r["error"] for r in replies(service)} == {agent_dm.NOT_AVAILABLE}
    assert len(replies(service)) == 7


@pytest.mark.asyncio
async def test_a_blocked_node_a_repeated_id_and_a_bad_text_run_nothing(home):
    agent_profiles.set_dm_available("agent_001", True)
    service = _Service(blocked=[OTHER])
    handler = AgentDmHandler(service)

    await handler.handle(OTHER, ask())
    await handler.handle(OTHER, ask(text="x" * (agent_dm.MAX_TEXT_CHARS + 1), message_id="big2" * 4))
    assert service.p2p_manager.sent == []  # a blocked node is not even answered, whatever it sent

    await handler.handle(PEER, ask(message_id="same" * 4))
    await handler.handle(PEER, ask(message_id="same" * 4))
    await settle()
    assert len(service.manager.calls) == 1

    service.manager.calls.clear()
    service.p2p_manager.sent.clear()
    for text in ["", "   ", None, 5]:
        await handler.handle(PEER, ask(text=text, message_id="t" * 8 + str(len(service.p2p_manager.sent))))
    await handler.handle(PEER, ask(text="x" * (agent_dm.MAX_TEXT_CHARS + 1), message_id="big" * 4))
    await settle()
    assert service.manager.calls == []
    assert [r["error"] for r in replies(service)] == [agent_dm.FAILED]  # only the oversized one is told


@pytest.mark.asyncio
async def test_an_agent_that_fails_or_says_nothing_tells_the_asker_it_failed(home):
    agent_profiles.set_dm_available("agent_001", True)
    for answer in ("", None):
        service = _Service(manager=_Manager(answer=answer))
        await AgentDmHandler(service).handle(PEER, ask())
        await settle()
        assert [r["error"] for r in replies(service)] == [agent_dm.FAILED]


@pytest.mark.asyncio
async def test_an_answer_is_kept_only_in_a_conversation_this_node_opened(home):
    service = _Service()
    handler = AgentDmReplyHandler(service)
    reply = {"agent_id": "agent_001", "agent_name": "Ark", "in_reply_to": "q" * 8, "message_id": "r" * 8, "text": "hi"}

    await handler.handle(PEER, reply)
    assert service.monitors == {} and service.local_api.events == []  # nothing was asked

    cid = agent_dm.ask(PEER, "agent_001", "q" * 8, "Ark")
    await handler.handle(OTHER, {**reply, "message_id": "s" * 8})  # another node cannot answer for it
    assert service.monitors == {}

    await handler.handle(PEER, reply)
    await handler.handle(PEER, reply)  # repeated
    (message,) = service.monitors[cid].messages
    assert (message.sender_node_id, message.sender_name, message.text, message.reply_to_message_id) == (PEER, "Ark", "hi", "q" * 8)
    (event,) = [e for e in service.local_api.events if e[0] == "agent_dm_message"]
    assert event[1]["conversation_id"] == cid and event[1]["agent_id"] == "agent_001"

    # the question has its answer: a second one, another id or none, is dropped
    for extra in ({"message_id": "t" * 8}, {"message_id": "u" * 8, "in_reply_to": "z" * 8},
                  {"message_id": "v" * 8, "in_reply_to": None}, {"message_id": "w" * 8, "error": "failed"}):
        await handler.handle(PEER, {**reply, **extra})
    assert len(service.monitors[cid].messages) == 1 and len(service.local_api.events) == 1
    assert "waiting" not in agent_dm.listing()[0]


@pytest.mark.asyncio
async def test_a_node_asks_only_an_agent_registered_in_a_group_both_are_in(home):
    agent_profiles.set_dm_available("agent_001", True)
    for groups in (_Groups(members=(ME, OTHER)), _Groups(agents=("agent_002",)), _Groups(agents=())):
        service = _Service(groups=groups)
        await AgentDmHandler(service).handle(PEER, ask())
        await settle()
        assert service.manager.calls == [] and service.local_api.events == []
        assert [r["error"] for r in replies(service)] == [agent_dm.NOT_AVAILABLE]


@pytest.mark.asyncio
async def test_a_node_has_a_few_turns_at_once_and_so_many_an_hour_and_another_node_its_own(home, monkeypatch):
    agent_profiles.set_dm_available("agent_001", True)
    monkeypatch.setattr(agent_dm, "MAX_TURNS_PER_HOUR", 5)
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr("dpc_client_core.message_handlers.agent_dm_handler.time",
                        types.SimpleNamespace(monotonic=lambda: clock.now, time_ns=lambda: 1))
    gate = asyncio.Event()

    class _Slow(_Manager):
        async def process_message(self, **kwargs):
            self.calls.append(kwargs)
            await gate.wait()
            return "done"

    service = _Service(manager=_Slow(), groups=_Groups(members=(ME, PEER, OTHER)))
    handler = AgentDmHandler(service)
    count = iter(range(1000))

    async def send(node, times):
        for _ in range(times):
            await handler.handle(node, ask(message_id=f"{next(count):016x}"))
        for _ in range(10):
            await asyncio.sleep(0)

    await send(PEER, 10)
    assert len(service.manager.calls) == agent_dm.MAX_OPEN_TURNS
    assert [r["error"] for r in replies(service)] == [agent_dm.FAILED] * 7
    await send(OTHER, 1)
    assert len(service.manager.calls) == agent_dm.MAX_OPEN_TURNS + 1

    gate.set()
    await settle()
    await send(PEER, 10)  # the first three ended: two more fit in the hour
    assert sum(c["sender_node_id"] == PEER for c in service.manager.calls) == 5

    clock.now += 3599
    await send(PEER, 1)
    assert sum(c["sender_node_id"] == PEER for c in service.manager.calls) == 5
    clock.now += 1
    await send(PEER, 1)
    assert sum(c["sender_node_id"] == PEER for c in service.manager.calls) == 6
    await settle()


@pytest.mark.asyncio
async def test_a_question_that_could_not_be_sent_waits_for_nothing_and_leaves_no_conversation(home):
    service = _Service()

    async def fail(node_id, message):
        raise ConnectionError("gone")

    service.p2p_manager.send_message_to_peer = fail
    assert (await CoreService.send_agent_dm(service, PEER, "agent_001", "hello"))["status"] == "error"
    assert agent_dm.listing() == [] and service.monitors == {}

    cid = agent_dm.ask(PEER, "agent_001", "earlier1", "Ark")  # an open conversation stays
    assert (await CoreService.send_agent_dm(service, PEER, "agent_001", "hello"))["status"] == "error"
    assert [e["conversation_id"] for e in agent_dm.listing()] == [cid]
    assert agent_dm.answered(cid, "earlier1") and not agent_dm.answered(cid, "earlier1")


@pytest.mark.asyncio
async def test_an_answer_that_overtakes_the_end_of_the_send_is_kept(home):
    service = _Service()
    handler = AgentDmReplyHandler(service)

    async def answered_at_once(node_id, message):
        asked = message["payload"]
        await handler.handle(node_id, {"agent_id": asked["agent_id"], "in_reply_to": asked["message_id"],
                                       "error": agent_dm.FAILED})

    service.p2p_manager.send_message_to_peer = answered_at_once
    assert (await CoreService.send_agent_dm(service, PEER, "agent_001", "hello"))["status"] == "success"
    assert [name for name, _ in service.local_api.events] == ["agent_dm_refused"]


@pytest.mark.asyncio
async def test_a_refusal_is_told_to_the_ui_as_one_of_two_words_whatever_the_peer_wrote(home):
    service = _Service()
    cid = agent_dm.ask(PEER, "agent_001", "q" * 8)
    agent_dm.ask(PEER, "agent_001", "p" * 8)
    handler = AgentDmReplyHandler(service)

    await handler.handle(PEER, {"agent_id": "agent_001", "in_reply_to": "q" * 8, "error": agent_dm.NOT_AVAILABLE})
    await handler.handle(PEER, {"agent_id": "agent_001", "in_reply_to": "p" * 8, "error": "<script>alert(1)</script>"})

    reasons = [e[1]["reason"] for e in service.local_api.events if e[0] == "agent_dm_refused"]
    assert reasons == [agent_dm.NOT_AVAILABLE, agent_dm.FAILED]
    assert all(e[1]["conversation_id"] == cid for e in service.local_api.events)


@pytest.mark.asyncio
async def test_writing_to_a_peers_agent_keeps_the_conversation_and_refuses_what_it_cannot_send(home):
    service = _Service()
    send = lambda *a, **k: CoreService.send_agent_dm(service, *a, **k)

    result = await send(PEER, "agent_001", "hello", agent_name="Ark")
    assert result["status"] == "success" and result["conversation_id"] == agent_dm.conversation_id(PEER, "agent_001")
    (node, message), = service.p2p_manager.sent
    assert node == PEER and message["command"] == "AGENT_DM"
    assert message["payload"]["agent_id"] == "agent_001" and message["payload"]["text"] == "hello"
    assert [e["name"] for e in agent_dm.listing()] == ["Ark"]
    assert service.monitors[result["conversation_id"]].messages[0].sender_node_id == ME

    for node_id, agent_id, text in [(PEER, "ext:CC", "x"), (PEER, "agent_001", "  "), (PEER, "agent_001", ""),
                                    (ME, "agent_001", "x"), ("a/b", "agent_001", "x"), (PEER, "../a", "x"),
                                    (PEER, "agent_001", "x" * (agent_dm.MAX_TEXT_CHARS + 1))]:
        assert (await send(node_id, agent_id, text))["status"] == "error"
    assert len(service.p2p_manager.sent) == 1


def test_the_conversation_list_forgets_what_is_deleted_and_survives_a_missing_or_broken_file(home):
    assert agent_dm.listing() == []
    (home / "agent_dms.json").write_text("{not json", encoding="utf-8")
    assert agent_dm.listing() == []

    first = agent_dm.note(PEER, "agent_001", "Ark")
    agent_dm.note(OTHER, "agent_002")
    assert [e["conversation_id"] for e in agent_dm.listing()] == sorted([first, agent_dm.conversation_id(OTHER, "agent_002")])
    agent_dm.forget(first)
    agent_dm.forget(first)  # twice is as good as once
    assert [e["agent_id"] for e in agent_dm.listing()] == ["agent_002"]
    assert agent_dm.note(OTHER, "agent_002")  # keeps the name it had when none is given
    assert agent_dm.listing()[0]["name"] == "agent_002"


def test_a_direct_message_turn_is_a_strangers_with_no_memory_layer_open_and_no_owner_door():
    from dpc_client_core.dpc_agent.agent import STRANGER_TURN, is_owner_caller, open_layers, turn_class

    assert is_owner_caller("peer_dm") is False
    # Neither a group nor a group-like source changes it: only the owner's doors and a room's members open memory
    for source in ("peer_dm", "peer_dm ", "PEER_DM", "peer-dm", None, ""):
        assert turn_class(source) == STRANGER_TURN
    assert open_layers(turn_class("peer_dm")) == frozenset()
