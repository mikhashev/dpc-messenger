"""A peer's @mention waits in the room's gate like an own mention.

2026-12-14, review of the commit that let a peer's mention wake every listed agent it
names: the peer path awaited each turn itself (`GroupTextHandler._invoke_agent`), beside
the room's `RunGate` that the own path goes through
(`CoreService._invoke_agent_in_group_serialized`). So `@Giga @CC` from a peer broadcast
`cc_group_mention` only after Giga's whole turn, two named agents (or a peer turn and an
own turn) ran in one room at once, and Stop in the room found nobody waiting. The peer path
now queues each named agent at the same door, and the two paths share the prompt prefix and
the post (`tool_calls`, `speed_summary`).

The handler, the door, the gate and `stop_waiting` are the real ones; the manager, the
group and the post are stubs. The exception is an agent that is turned off: it goes through the
real `DpcAgentProvider._ensure_manager`, the real `DpcAgentManager.start()` (which returns
without an agent) and the real `process_message`; only the firewall it reads is a stand-in
that carries the two switches.
"""

import asyncio
import pathlib
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import run_gate as rg
from dpc_client_core.message_handlers.group_handler import GroupTextHandler
from dpc_client_core.providers.dpc_agent_provider import DpcAgentProvider
from dpc_client_core.service import CoreService

GROUP = "group-abd874a671e3"
OTHER_GROUP = "group-0123456789ab"
THIS = "dpc-node-ubuntu00000000000000000000000"
PEER = "dpc-node-windows0000000000000000000000"
GIGA = "agent_giga_555659ee"
ARK = "agent_ark_0001"
NAMES = {GIGA: "Giga", ARK: "Ark"}
TOOL_CALLS = [{"name": "read_file", "ok": True}]
SPEED = {"tokens_per_second": 42.0}


@pytest.fixture(autouse=True)
def _clean_gates():
    rg._RUN_GATES.clear()
    rg.set_turn_listener(None)
    yield
    rg._RUN_GATES.clear()
    rg.set_turn_listener(None)


class _Service:
    """The receiving node. Each agent's turn blocks until its event in `release` is set."""

    def __init__(self, listed=(GIGA, ARK), external=(), off=None, home=None):
        agents = list(listed) + [f"ext:{t}" for t in external]
        group = SimpleNamespace(agents={THIS: agents}, members=[THIS, PEER], name="Room")
        self.group_manager = SimpleNamespace(get_group=lambda gid: group)
        self.p2p_manager = SimpleNamespace(node_id=THIS)
        self.events = []
        self.local_api = SimpleNamespace(broadcast_event=self._broadcast)
        self._group_agent_locks = {}
        self.started = []          # (agent, group) in the order the turns began
        self.finished = []
        self.prompts = []
        self.turn_kwargs = []
        self.active = 0
        self.max_active = 0
        self.posts = []
        self.release = {}
        self.gate_seen_by_turn = {}
        trace = {"accumulated_tool_calls": TOOL_CALLS, "speed_summary": SPEED}
        self.llm_manager = SimpleNamespace(providers={"dpc_agent": SimpleNamespace(
            _managers={}, _ensure_manager=self._ensure_manager)})
        self._trace = trace
        # agent -> "profile" (its own `enabled` flag is false) or "node" (the node switch is)
        self.off = dict(off or {})
        self._real_provider = None
        self.firewall = SimpleNamespace(
            dpc_agent_enabled="node" not in self.off.values(),
            get_agent_profile_settings=lambda aid: (
                {"enabled": False} if self.off.get(aid) == "profile" else None))

    async def _broadcast(self, name, payload):
        self.events.append((name, payload))

    def event(self, aid, group=GROUP):
        return self.release.setdefault((aid, group), asyncio.Event())

    async def _ensure_manager(self, aid):
        if aid in self.off:
            # The real way to a manager: built, then start()ed, which returns for an agent
            # that is off. The service the manager reads is this one (firewall, no llm_manager use).
            if self._real_provider is None:
                self._real_provider = DpcAgentProvider("dpc_agent", {})
                self._real_provider.set_service(self)
            return await self._real_provider._ensure_manager(aid)

        async def process_message(**kwargs):
            group = kwargs["conversation_id"]
            self.started.append((aid, group))
            self.prompts.append(kwargs["message"])
            self.turn_kwargs.append(kwargs)
            gate = self._group_agent_locks.get(group)
            self.gate_seen_by_turn[(aid, group)] = (
                gate is not None and gate.locked() and (gate.holder or {}).get("agent_id"))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await self.event(aid, group).wait()
            finally:
                self.active -= 1
            self.finished.append((aid, group))
            return f"answer of {aid}"
        return SimpleNamespace(process_message=process_message,
                               _last_used_agent=SimpleNamespace(_last_trace=self._trace))

    _get_default_agent_id = lambda self: ARK  # noqa: E731
    _invoke_agent_in_group_serialized = CoreService._invoke_agent_in_group_serialized
    _invoke_agent_in_group = CoreService._invoke_agent_in_group

    def _get_agent_display_name(self, aid):
        return NAMES.get(aid, aid)

    def get_cc_display_name(self):
        return "CC"

    def _group_chat_context(self, gid):
        return None

    async def send_group_agent_message(self, group_id, agent_name, text, **kwargs):
        self.posts.append((group_id, agent_name, text, kwargs))


async def _peer_post(service, text, group=GROUP, sender="Mike Windows 11"):
    handler = GroupTextHandler(service)
    # Bounded: a handler that waits for the turns it wakes would hang the test, not fail it.
    await asyncio.wait_for(handler._handle_agent_mentions(
        group, {"message_id": "m-1", "sender_type": "human"}, text, sender, PEER,
        verification="verified"), 1)
    return handler


async def _until(predicate, tries=400):
    for _ in range(tries):
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return False


def _gate(service, group=GROUP):
    """The room's gate, or an empty stand-in before the first wake has made it."""
    return service._group_agent_locks.get(group) or SimpleNamespace(waiters=[], locked=lambda: False)


async def _finish_all(service, tasks_to_wait=None):
    for ev in list(service.release.values()):
        ev.set()
    await _until(lambda: not [t for t in asyncio.all_tasks()
                              if t.get_coro().__qualname__.endswith("_invoke_agent_in_group_serialized")])


# --- the peer-woken turn goes through the room's gate --------------------------

@pytest.mark.asyncio
async def test_a_peer_woken_turn_runs_holding_the_rooms_gate():
    service = _Service()

    await _peer_post(service, "@Giga hello")
    assert await _until(lambda: service.started == [(GIGA, GROUP)])

    assert service.gate_seen_by_turn[(GIGA, GROUP)] == GIGA, "the turn ran outside the room's gate"
    await _finish_all(service)
    assert not _gate(service).locked()


@pytest.mark.asyncio
async def test_the_peer_turn_keeps_the_asker_the_node_id_and_the_own_prompt_prefix():
    service = _Service()

    await _peer_post(service, "@Giga hello")
    assert await _until(lambda: len(service.started) == 1)
    await _finish_all(service)

    kwargs = service.turn_kwargs[0]
    assert kwargs["sender_node_id"] == PEER and kwargs["message_source"] == "group"
    assert kwargs["asker"].name == "Mike Windows 11" and kwargs["asker"].verified
    assert not kwargs["asker"].is_owner
    assert kwargs["trigger_message_id"] == "m-1"
    assert service.prompts == ["[Mike Windows 11]: @Giga hello"]


@pytest.mark.asyncio
async def test_the_peer_reply_carries_tool_calls_and_speed_summary_like_an_own_reply():
    service = _Service()

    await _peer_post(service, "@Giga hello")
    assert await _until(lambda: len(service.started) == 1)
    await _finish_all(service)

    assert await _until(lambda: len(service.posts) == 1)
    _group, name, text, kwargs = service.posts[0]
    assert (name, text) == ("Giga", f"answer of {GIGA}")
    assert kwargs["tool_calls"] == TOOL_CALLS and kwargs["speed_summary"] == SPEED
    assert kwargs["mention_depth"] == 0 and kwargs["asker"].name == "Mike Windows 11"


# --- two named agents from one post: one after another -------------------------

@pytest.mark.asyncio
async def test_two_agents_named_by_one_peer_post_run_one_after_another():
    service = _Service()

    await _peer_post(service, "@Giga first, then @Ark")
    assert await _until(lambda: service.started == [(GIGA, GROUP)])
    assert await _until(lambda: len(_gate(service).waiters) == 1), "the second is in no line"
    assert _gate(service).waiters[0]["agent_id"] == ARK
    assert service.started == [(GIGA, GROUP)], "the second started beside the first"

    service.event(GIGA).set()
    assert await _until(lambda: service.started == [(GIGA, GROUP), (ARK, GROUP)])
    service.event(ARK).set()
    assert await _until(lambda: len(service.finished) == 2)

    assert service.max_active == 1, "two turns ran in one room at once"
    assert service.finished == [(GIGA, GROUP), (ARK, GROUP)]


@pytest.mark.asyncio
async def test_stop_in_the_room_takes_the_waiting_second_agent_out_of_line():
    service = _Service()

    await _peer_post(service, "@Giga first, then @Ark")
    assert await _until(lambda: len(_gate(service).waiters) == 1)

    stopped = rg.stop_waiting(GROUP)

    assert stopped == [ARK], "Stop found nothing waiting"
    assert await _until(lambda: _gate(service).waiters == [])
    service.event(GIGA).set()
    assert await _until(lambda: len(service.finished) == 1)
    await asyncio.sleep(0.05)
    assert service.started == [(GIGA, GROUP)], "the stopped agent ran after all"
    assert [p[1] for p in service.posts] == ["Giga"]


# --- the bridge does not wait for an agent turn ---------------------------------

@pytest.mark.asyncio
async def test_a_mention_of_an_embedded_and_an_external_agent_reaches_the_bridge_at_once():
    service = _Service(listed=(GIGA,), external=("CC",))

    await _peer_post(service, "@Giga @CC look")

    # Giga's turn is still blocked, yet the handler has returned and the bridge has its event.
    assert await _until(lambda: service.started == [(GIGA, GROUP)])
    assert service.finished == []
    assert [p["agent_tag"] for n, p in service.events if n == "cc_group_mention"] == ["cc"]
    await _finish_all(service)


# --- neighbours --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_single_named_agent_still_answers_once():
    service = _Service()

    await _peer_post(service, "@Ark hi")
    assert await _until(lambda: service.started == [(ARK, GROUP)])
    await _finish_all(service)

    assert await _until(lambda: [p[1] for p in service.posts] == ["Ark"])
    assert _gate(service).waiters == []


@pytest.mark.asyncio
async def test_a_peer_post_waits_behind_an_own_turn_running_in_the_same_room():
    service = _Service()
    own = asyncio.ensure_future(service._invoke_agent_in_group_serialized(
        GROUP, "@Ark mine", "Mike", ARK, "m-own"))
    assert await _until(lambda: service.started == [(ARK, GROUP)])

    await _peer_post(service, "@Giga from the peer")

    assert await _until(lambda: len(_gate(service).waiters) == 1)
    assert _gate(service).waiters[0]["agent_id"] == GIGA
    assert service.started == [(ARK, GROUP)], "the peer turn ran beside the own one"
    service.event(ARK).set()
    assert await _until(lambda: service.started == [(ARK, GROUP), (GIGA, GROUP)])
    service.event(GIGA).set()
    await own
    assert await _until(lambda: len(service.finished) == 2)
    assert service.max_active == 1


@pytest.mark.asyncio
async def test_another_group_is_not_blocked_by_a_turn_in_this_one():
    service = _Service()
    await _peer_post(service, "@Giga here", group=GROUP)
    assert await _until(lambda: service.started == [(GIGA, GROUP)])

    await _peer_post(service, "@Ark there", group=OTHER_GROUP)

    assert await _until(lambda: (ARK, OTHER_GROUP) in service.started), \
        "a turn in one room held up another room"
    assert service.active == 2
    await _finish_all(service)


# --- an agent that is turned off, named by a peer ----------------------------------

OFF_MODES = ["profile", "node"]


@pytest.fixture
def _home(tmp_path, monkeypatch):
    """Nothing reaches the real ~/.dpc: the off agent's manager makes its folders here."""
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


async def _off_turn_is_over(service, caplog):
    """The off agent's turn has failed, at the door, and left the gate."""
    return await _until(lambda: "Agent not initialized" in caplog.text
                        and not _gate(service).locked())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", OFF_MODES)
async def test_a_peer_naming_an_agent_that_is_off_gets_no_turn_no_post_and_a_free_gate(
        mode, _home, caplog):
    service = _Service(off={GIGA: mode})

    await _peer_post(service, "@Giga hello")

    assert await _off_turn_is_over(service, caplog), "the off agent's turn did not fail at the door"
    manager = service._real_provider._managers[GIGA]
    assert manager._agent is None, "an agent that is off was started"
    assert service.started == [] and service.posts == []
    assert _gate(service).waiters == [] and not _gate(service).locked()

    # The gate is free: the next post's agent runs and answers.
    await _peer_post(service, "@Ark are you there")
    assert await _until(lambda: service.started == [(ARK, GROUP)])
    assert service.gate_seen_by_turn[(ARK, GROUP)] == ARK
    await _finish_all(service)
    assert await _until(lambda: [p[1] for p in service.posts] == ["Ark"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", OFF_MODES)
async def test_an_agent_that_is_on_still_answers_after_the_off_one_named_before_it_fails(
        mode, _home, caplog):
    service = _Service(off={GIGA: mode})

    await _peer_post(service, "@Giga first, then @Ark")

    assert await _until(lambda: service.started == [(ARK, GROUP)]), \
        "the agent behind the failed one never ran: the gate stayed held"
    assert "Agent not initialized" in caplog.text
    assert GIGA not in [a for a, _g in service.started]
    await _finish_all(service)
    assert await _until(lambda: [p[1] for p in service.posts] == ["Ark"])
    assert not _gate(service).locked()


@pytest.mark.asyncio
async def test_the_same_agent_on_answers_so_the_off_cases_are_not_vacuous(_home, caplog):
    service = _Service(off={})

    await _peer_post(service, "@Giga hello")
    assert await _until(lambda: service.started == [(GIGA, GROUP)])
    await _finish_all(service)

    assert await _until(lambda: [p[1] for p in service.posts] == ["Giga"])
    assert "Agent not initialized" not in caplog.text
    assert service._real_provider is None


@pytest.mark.asyncio
async def test_the_order_does_not_matter_an_off_agent_named_after_an_on_one_fails_alone(
        _home, caplog):
    service = _Service(off={GIGA: "profile"})

    await _peer_post(service, "@Ark first, then @Giga")

    assert await _until(lambda: service.started == [(ARK, GROUP)])
    service.event(ARK).set()
    assert await _until(lambda: "Agent not initialized" in caplog.text
                        and not _gate(service).locked())
    assert [p[1] for p in service.posts] == ["Ark"]
    assert service.started == [(ARK, GROUP)]
