"""A peer's @mention wakes the listed agent it names, not only the node's default agent.

2026-12-14, group DPC Research: the owner wrote "@Giga" from his Windows node. Giga is
an embedded agent of his Ubuntu node and listed for that node in the group's `agents`.
The Ubuntu node verified the post and logged the mention, then nothing: the peer path
asked only `_get_default_agent_id()`, the first loaded manager (or `agent_001` before
any had run), so an @mention of any other agent arriving from a peer woke nobody, with
no line saying why. The send path asked every listed agent; both paths now share
`service.group_agents_to_wake`.

The handler, the room's gate door (`_invoke_agent_in_group_serialized`) and
`CoreService._get_default_agent_id` are the real ones; the provider, the group and the post
are stubs.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.message_handlers.group_handler import GroupTextHandler
from dpc_client_core.service import CoreService

GROUP = "group-abd874a671e3"
THIS = "dpc-node-ubuntu00000000000000000000000"
PEER = "dpc-node-windows0000000000000000000000"
GIGA = "agent_giga_555659ee"
ARK = "agent_ark_0001"
NAMES = {GIGA: "Giga", ARK: "Ark"}
HANDLER_LOGGER = "dpc_client_core.message_handlers.GroupTextHandler"


class _Service:
    """The receiving node: `listed` is its entry in the group's `agents`, `loaded` the
    managers already running (their order decides the default agent)."""

    def __init__(self, listed, loaded=()):
        group = SimpleNamespace(agents={THIS: list(listed)}, members=[THIS, PEER])
        self.group_manager = SimpleNamespace(get_group=lambda gid: group)
        self.p2p_manager = SimpleNamespace(node_id=THIS)
        self.events = []
        self.local_api = SimpleNamespace(broadcast_event=self._broadcast)
        self.asked_for = []
        self.turns = []
        self.posts = []
        managers = {aid: self._manager(aid) for aid in loaded}
        self._group_agent_locks = {}
        self.llm_manager = SimpleNamespace(providers={"dpc_agent": SimpleNamespace(
            _managers=managers, _ensure_manager=self._get_manager)})

    async def _broadcast(self, name, payload):
        self.events.append((name, payload))

    def _manager(self, aid):
        async def process_message(**kwargs):
            self.turns.append((aid, kwargs))
            return f"answer of {aid}"
        return SimpleNamespace(process_message=process_message, _last_used_agent=None)

    async def _get_manager(self, aid):
        self.asked_for.append(aid)
        return self._manager(aid)

    _get_default_agent_id = CoreService._get_default_agent_id
    _invoke_agent_in_group_serialized = CoreService._invoke_agent_in_group_serialized
    _invoke_agent_in_group = CoreService._invoke_agent_in_group

    def _get_agent_display_name(self, aid):
        return NAMES.get(aid, aid)

    def get_cc_display_name(self):
        return "CC"

    def _group_chat_context(self, gid):
        return None

    async def send_group_agent_message(self, group_id, agent_name, text, **kwargs):
        self.posts.append((agent_name, text, kwargs))


async def _receive(service, text, sender_name="Mike Windows 11", verification="verified"):
    handler = GroupTextHandler(service)
    await handler._handle_agent_mentions(
        GROUP, {"message_id": "m-1", "sender_type": "human"}, text, sender_name, PEER,
        verification=verification)
    await settle()
    return handler


async def settle():
    """The wakes are queued at the room's gate, not awaited: let them finish."""
    queued = [t for t in asyncio.all_tasks()
              if t.get_coro().__qualname__.endswith("_invoke_agent_in_group_serialized")]
    await asyncio.gather(*queued)


# --- the case seen live, with and without a manager loaded --------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [(), (ARK,)], ids=["no-manager-loaded", "another-default"])
async def test_a_peers_mention_wakes_the_listed_agent_that_is_not_the_default(loaded):
    service = _Service(listed=[GIGA], loaded=loaded)
    assert service._get_default_agent_id() != GIGA, "the stand would not reproduce the bug"

    await _receive(service, "@Giga hello")

    assert service.asked_for == [GIGA], "the named agent was not woken by its own id"
    (aid, turn), = service.turns
    assert aid == GIGA and turn["conversation_id"] == GROUP
    assert turn["sender_node_id"] == PEER and turn["message_source"] == "group"
    assert turn["asker"].name == "Mike Windows 11" and turn["asker"].verified
    assert [p[0] for p in service.posts] == ["Giga"], "the answer was posted under another name"
    assert service.posts[0][2]["mention_depth"] == 0


@pytest.mark.asyncio
async def test_the_agent_is_matched_by_its_id_too():
    service = _Service(listed=[GIGA], loaded=(ARK,))

    await _receive(service, f"@{GIGA} hello")

    assert service.asked_for == [GIGA]


# --- neighbours ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_of_two_listed_agents_only_the_named_one_wakes():
    service = _Service(listed=[ARK, GIGA], loaded=(ARK,))

    await _receive(service, "@Giga hello")

    assert service.asked_for == [GIGA]


@pytest.mark.asyncio
async def test_two_named_agents_wake_in_the_order_they_were_written():
    service = _Service(listed=[ARK, GIGA], loaded=(ARK,))

    await _receive(service, "@Giga first, then @Ark")

    assert service.asked_for == [GIGA, ARK]


@pytest.mark.asyncio
async def test_a_named_agent_not_listed_for_this_node_wakes_nobody_and_says_so(caplog):
    caplog.set_level(logging.DEBUG, logger=HANDLER_LOGGER)
    service = _Service(listed=[ARK], loaded=(ARK,))

    await _receive(service, "@Giga hello")

    assert service.asked_for == [] and service.turns == []
    skipped = [r.getMessage() for r in caplog.records
               if r.levelno == logging.DEBUG and r.getMessage().startswith("Skipping @giga")]
    assert len(skipped) == 1, [r.getMessage() for r in caplog.records]
    assert GROUP in skipped[0] and ARK in skipped[0]


@pytest.mark.asyncio
async def test_a_woken_agent_gets_no_skipping_line(caplog):
    caplog.set_level(logging.DEBUG, logger=HANDLER_LOGGER)
    service = _Service(listed=[GIGA])

    await _receive(service, "@Giga hello")

    assert not [r for r in caplog.records if r.getMessage().startswith("Skipping")]
    woke = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any(f"invoking agent {GIGA}" in m and "signature verified" in m for m in woke), woke


@pytest.mark.asyncio
@pytest.mark.parametrize("verification", ["unverified", "legacy"])
async def test_an_unverified_posts_at_all_wakes_no_embedded_agent(verification):
    service = _Service(listed=[ARK, GIGA], loaded=(ARK,))

    await _receive(service, "@all hello", verification=verification)

    assert service.asked_for == []


@pytest.mark.asyncio
async def test_an_unverified_post_may_still_name_an_agent_whose_turn_has_a_foreign_asker():
    """ADR-053 D-a: it does not speak for every agent, but it may name one."""
    service = _Service(listed=[GIGA])

    await _receive(service, "@Giga hello", verification="unverified")

    assert service.asked_for == [GIGA]
    asker = service.turns[0][1]["asker"]
    assert not asker.verified and not asker.is_owner


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_name", ["Giga", "giga"])
async def test_the_sender_is_not_woken_by_its_own_name(sender_name):
    service = _Service(listed=[ARK, GIGA], loaded=(ARK,))

    await _receive(service, "@Giga @Ark noted", sender_name=sender_name)

    assert service.asked_for == [ARK]


@pytest.mark.asyncio
async def test_the_send_path_wakes_the_same_agents_for_the_same_post():
    """One helper on both paths: the same listed agents and text give the same wake list."""
    invoked = []

    async def _invoke(group_id, text, sender_name, aid, *args, **kwargs):
        invoked.append(aid)

    service = _Service(listed=[ARK, GIGA], loaded=(ARK,))
    service.get_cc_display_name = lambda: "CC"
    service._invoke_agent_in_group_serialized = _invoke
    await CoreService._handle_group_agent_mentions(service, GROUP, "@Giga first, then @Ark", "Mike")
    await asyncio.sleep(0)

    peer = _Service(listed=[ARK, GIGA], loaded=(ARK,))
    await _receive(peer, "@Giga first, then @Ark")

    assert invoked == peer.asked_for == [GIGA, ARK]
