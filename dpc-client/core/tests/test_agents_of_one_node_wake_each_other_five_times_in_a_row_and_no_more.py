"""Two agents of one node that name each other in every reply stop after five wakes.

An agent's group post is routed for mentions on its own node, so Ark answering
"@Muse" and Muse answering "@Ark" woke each other until somebody pressed Stop.
The mention router is the real method; the run itself is replaced by
the agent's next post, which names whoever the test tells it to.
"""

import asyncio
from types import SimpleNamespace as NS

import pytest

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.dpc_agent.agent import peer_post_asker
from dpc_client_core.local_api import ALLOWED_COMMANDS, GROUP_BRIDGE_COMMANDS
from dpc_client_core.message_handlers.group_handler import GroupTextHandler
from dpc_client_core.service import AGENT_CHAIN_LIMIT, CoreService, reset_agent_chain

NODE = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
GROUP, OTHER = "group-1", "group-2"
NAMES = {"agent_001": "Ark", "agent_002": "Muse"}


class _Service:
    """Ark and Muse are embedded; CC_mike is a registered external agent."""

    def __init__(self, reply=None):
        self.p2p_manager = NS(node_id=NODE, peers={})
        self.group_manager = self
        self.events = []
        self.local_api = self
        self.woken = []
        self.reply = reply
        self.monitor = NS(agent_chain_unlimited=False, set_agent_chain_unlimited=self._save)

    def _save(self, unlimited):
        self.monitor.agent_chain_unlimited = unlimited
        return True

    def _get_or_create_conversation_monitor(self, group_id):
        return self.monitor

    _agent_chain_unlimited = CoreService._agent_chain_unlimited
    set_group_agent_chain_unlimited = CoreService.set_group_agent_chain_unlimited

    def get_group(self, group_id):
        return NS(group_id=group_id, name="Project room", members=[NODE, PEER],
                  agents={NODE: ["agent_001", "agent_002", "ext:CC_mike"]})

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def _get_agent_display_name(self, agent_id):
        return NAMES[agent_id]

    def get_cc_display_name(self):
        return "CC"

    def _group_chat_context(self, group_id):
        return None

    def _group_token_usage_for_bridge(self, group_id):
        return None

    async def _invoke_agent_in_group_serialized(self, group_id, text, sender_name, agent_id, *a, **kw):
        self.woken.append((group_id, NAMES[agent_id]))
        assert len(self.woken) < 50, "the chain does not stop"
        if self.reply:
            await self.agent_says(NAMES[agent_id], self.reply[NAMES[agent_id]], group_id)

    async def agent_says(self, name, text, group_id=GROUP):
        await CoreService._handle_group_agent_mentions(self, group_id, text, name, is_agent_sender=True)

    async def person_says(self, text, group_id=GROUP):
        await CoreService._handle_group_agent_mentions(self, group_id, text, "Mike")

    def named(self, event):
        return [p for name, p in self.events if name == event]


async def _settle():
    for _ in range(100):
        await asyncio.sleep(0)


PING_PONG = {"Ark": "@Muse your turn", "Muse": "@Ark your turn"}


@pytest.mark.asyncio
async def test_a_ping_pong_stops_and_the_owner_is_told_once():
    service = _Service(PING_PONG)
    await service.person_says("@Ark start")
    await _settle()
    # The person's own wake is not a step of the chain.
    assert len(service.woken) == 1 + AGENT_CHAIN_LIMIT

    await service.agent_says("Ark", "@Muse still there?")
    await _settle()
    assert len(service.woken) == 1 + AGENT_CHAIN_LIMIT
    toasts = service.named("notice_toast")
    assert len(toasts) == 1
    assert "Project room" in toasts[0]["message"]


@pytest.mark.asyncio
async def test_a_persons_message_without_a_mention_gives_a_new_chain():
    service = _Service()
    for _ in range(AGENT_CHAIN_LIMIT + 3):
        await service.agent_says("Ark", "@Muse")
    await _settle()
    assert len(service.woken) == AGENT_CHAIN_LIMIT

    await service.person_says("go on")
    for _ in range(AGENT_CHAIN_LIMIT + 3):
        await service.agent_says("Ark", "@Muse")
    await _settle()
    assert len(service.woken) == 2 * AGENT_CHAIN_LIMIT
    assert len(service.named("notice_toast")) == 2


@pytest.mark.asyncio
async def test_a_post_naming_two_agents_is_one_step_and_an_external_agent_counts():
    service = _Service()
    for _ in range(AGENT_CHAIN_LIMIT + 1):
        await service.agent_says("Ark", "@Muse @CC_mike")
    await _settle()
    assert len(service.woken) == AGENT_CHAIN_LIMIT
    assert len(service.named("cc_group_mention")) == AGENT_CHAIN_LIMIT


@pytest.mark.asyncio
async def test_an_external_agent_and_an_embedded_one_stop_too():
    service = _Service()
    for _ in range(AGENT_CHAIN_LIMIT):
        await service.agent_says("CC_mike", "@Ark")
        await service.agent_says("Ark", "@CC_mike")
    await _settle()
    assert len(service.woken) + len(service.named("cc_group_mention")) == AGENT_CHAIN_LIMIT


@pytest.mark.asyncio
async def test_posts_that_wake_nobody_do_not_use_the_chain_up():
    service = _Service()
    for text in ("a report", "I am @Ark", "@all", "`@Muse` in code", "@Nobody") * 3:
        await service.agent_says("Ark", text)
    await service.agent_says("Ark", "@Muse")
    await _settle()
    assert service.woken == [(GROUP, "Muse")]


@pytest.mark.asyncio
async def test_one_group_spent_its_chain_the_other_still_has_its_own():
    service = _Service()
    for _ in range(AGENT_CHAIN_LIMIT + 1):
        await service.agent_says("Ark", "@Muse")
    await service.agent_says("Ark", "@Muse", OTHER)
    await _settle()
    assert service.woken.count((OTHER, "Muse")) == 1


@pytest.mark.parametrize("sender_type, verification, resets", [
    ("human", "verified", True),
    ("human", "unverified", False),
    ("human", "legacy", False),
    ("agent", "verified", False),
])
@pytest.mark.asyncio
async def test_only_a_verified_persons_post_from_a_peer_gives_a_new_chain(sender_type, verification, resets):
    service = _Service()
    for _ in range(AGENT_CHAIN_LIMIT + 1):
        await service.agent_says("Ark", "@Muse")
    await _settle()
    before = len(service.woken)

    handler = GroupTextHandler(service=service)
    payload = {"message_id": "m1", "sender_type": sender_type, "preimage_version": "dptp-msg-v3"}
    await handler._handle_agent_mentions(GROUP, payload, "go on", "Rose", PEER, verification=verification)
    await service.agent_says("Ark", "@Muse")
    await _settle()
    assert len(service.woken) - before == (1 if resets else 0)


@pytest.mark.asyncio
async def test_with_the_owners_leave_the_chain_goes_on_and_stops_again_without_it():
    service = _Service()
    await service.set_group_agent_chain_unlimited(GROUP, True)
    for _ in range(3 * AGENT_CHAIN_LIMIT):
        await service.agent_says("Ark", "@Muse")
    await _settle()
    assert len(service.woken) == 3 * AGENT_CHAIN_LIMIT
    assert service.named("notice_toast") == []

    await service.set_group_agent_chain_unlimited(GROUP, False)
    for _ in range(3 * AGENT_CHAIN_LIMIT):
        await service.agent_says("Ark", "@Muse")
    await _settle()
    assert len(service.woken) == 4 * AGENT_CHAIN_LIMIT


@pytest.mark.asyncio
async def test_the_owners_leave_does_not_cover_a_chain_a_peer_started():
    service = _Service()
    await service.set_group_agent_chain_unlimited(GROUP, True)
    peer = peer_post_asker(PEER, "Rose", "verified", False, NODE)
    for _ in range(3 * AGENT_CHAIN_LIMIT):
        await CoreService._handle_group_agent_mentions(
            service, GROUP, "@Muse", "Ark", is_agent_sender=True, asker=peer)
    await _settle()
    assert len(service.woken) == AGENT_CHAIN_LIMIT


@pytest.mark.parametrize("group_id, unlimited", [(GROUP, "yes"), (GROUP, None), ("no-such-group", True)])
@pytest.mark.asyncio
async def test_a_bad_answer_or_group_changes_nothing(group_id, unlimited):
    service = _Service()
    known = service.get_group
    service.get_group = lambda gid: known(gid) if gid == GROUP else None
    result = await service.set_group_agent_chain_unlimited(group_id, unlimited)
    assert result["status"] == "error"
    assert service.monitor.agent_chain_unlimited is False


def test_the_leave_is_kept_on_disk_beside_the_other_settings(tmp_path, monkeypatch):
    monitor = ConversationMonitor.__new__(ConversationMonitor)
    monitor.conversation_id = GROUP
    monkeypatch.setattr(ConversationMonitor, "_get_conversation_dir", lambda self: tmp_path)
    assert monitor.agent_chain_unlimited is False
    assert monitor.set_persist_history(False) and monitor.set_agent_chain_unlimited(True)
    assert monitor.agent_chain_unlimited is True
    assert monitor.persist_history is False


def test_the_group_bridge_may_not_give_the_leave():
    assert "set_group_agent_chain_unlimited" in ALLOWED_COMMANDS
    assert "set_group_agent_chain_unlimited" not in GROUP_BRIDGE_COMMANDS


def test_a_reset_of_a_chain_that_never_started_is_nothing():
    reset_agent_chain(NS(), GROUP)
