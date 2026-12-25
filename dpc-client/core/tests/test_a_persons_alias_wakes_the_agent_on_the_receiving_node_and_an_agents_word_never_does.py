"""A peer's message that says an agent's alias wakes that agent, when a person wrote it.

The owner of the agent chose the alias, and no @ is needed. An agent's own post wakes nobody by an alias, only by an
@name under the depth bound as before: agents name each other in their reports, and without this rule they would
wake each other all day. Nothing is woken for an alias nobody set.

The handler and the room's gate door are the real ones; the group, the managers and the post are stubs, as in the
test of a peer's mention.
"""

import asyncio
from types import SimpleNamespace

import pytest

from dpc_client_core import agent_profiles
from dpc_client_core.message_handlers.group_handler import GroupTextHandler
from dpc_client_core.service import CoreService

GROUP = "group-abd874a671e3"
THIS = "dpc-node-ubuntu00000000000000000000000"
PEER = "dpc-node-windows0000000000000000000000"
GIGA = "agent_giga_555659ee"
ARK = "agent_ark_0001"
NAMES = {GIGA: "Giga", ARK: "Ark"}


class _Service:
    def __init__(self, listed):
        group = SimpleNamespace(agents={THIS: list(listed)}, members=[THIS, PEER])
        self.group_manager = SimpleNamespace(get_group=lambda gid: group)
        self.p2p_manager = SimpleNamespace(node_id=THIS)
        self.local_api = SimpleNamespace(broadcast_event=self._broadcast)
        self.turns = []
        self._group_agent_locks = {}
        self.llm_manager = SimpleNamespace(providers={"dpc_agent": SimpleNamespace(_ensure_manager=self._manager)})

    async def _broadcast(self, name, payload):
        pass

    async def _manager(self, aid):
        async def process_message(**kwargs):
            self.turns.append(aid)
            return ""
        return SimpleNamespace(process_message=process_message, _last_used_agent=None)

    _get_default_agent_id = CoreService._get_default_agent_id
    _invoke_agent_in_group_serialized = CoreService._invoke_agent_in_group_serialized
    _invoke_agent_in_group = CoreService._invoke_agent_in_group

    def _get_agent_display_name(self, aid):
        return NAMES.get(aid, aid)

    def get_cc_display_name(self):
        return "CC"

    def _group_chat_context(self, gid):
        return None

    async def send_group_agent_message(self, *a, **kw):
        pass


async def receive(service, text, payload=None):
    handler = GroupTextHandler(service)
    await handler._handle_agent_mentions(
        GROUP, {"message_id": "m-1", "sender_type": "human", **(payload or {})}, text, "Mike", PEER,
        verification="verified")
    queued = [t for t in asyncio.all_tasks() if t.get_coro().__qualname__.endswith("_invoke_agent_in_group_serialized")]
    await asyncio.gather(*queued)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_profiles, "_path", lambda: tmp_path / "agent_profiles.json")
    agent_profiles.set_aliases(GIGA, ["гига", "Giga Two"])


@pytest.mark.asyncio
async def test_a_person_saying_an_alias_without_an_at_wakes_that_agent_only():
    service = _Service([GIGA, ARK])

    await receive(service, "гига, посмотри логи")
    assert service.turns == [GIGA]

    service.turns.clear()
    await receive(service, "Hey GIGA TWO, ping")
    assert service.turns == [GIGA]


@pytest.mark.asyncio
async def test_an_alias_is_not_the_at_and_the_at_still_works_beside_it():
    service = _Service([GIGA, ARK])

    await receive(service, "@Ark and гига")
    assert sorted(service.turns) == sorted([ARK, GIGA])

    service.turns.clear()
    await receive(service, "@Giga")                       # by name, as always
    assert service.turns == [GIGA]


@pytest.mark.asyncio
async def test_a_word_that_is_no_ones_alias_and_a_longer_word_wake_nobody():
    service = _Service([GIGA, ARK])

    for text in ("гигант пришёл", "нет таких", "посмотри логи", "gigabyte"):
        await receive(service, text)

    assert service.turns == []


@pytest.mark.asyncio
async def test_an_agents_post_wakes_nobody_by_an_alias_but_still_by_an_at_name():
    service = _Service([GIGA])
    agent_post = {"sender_type": "agent", "mention_depth": 0}

    await receive(service, "отчёт: гига закончил, giga two проверил", agent_post)
    assert service.turns == []

    await receive(service, "@Giga please look", agent_post)
    assert service.turns == [GIGA]


@pytest.mark.asyncio
async def test_an_agent_of_this_node_not_listed_in_the_group_is_not_woken_by_its_alias():
    service = _Service([ARK])

    await receive(service, "гига, посмотри")

    assert service.turns == []
