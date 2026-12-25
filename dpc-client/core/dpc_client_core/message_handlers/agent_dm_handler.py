"""Handlers for AGENT_DM (a peer writes to one of this node's agents) and AGENT_DM_REPLY (the answer)."""

import asyncio
import hashlib
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from . import MessageHandler
from .. import agent_dm, agent_profiles
from ..conversation_monitor import Message as ConvMessage
from ..message_events import clean_reply_to


def _is_blocked(service, node_id: str) -> bool:
    from .group_handler import _is_blocked as blocked
    return bool(blocked(service, node_id))


class AgentDmHandler(MessageHandler):
    """A peer asks one of this node's agents something, directly.

    Whether it may is the agent's owner's choice (`agent_profiles`, off by default). The turn is a stranger's
    (`message_source="peer_dm"` is no owner door and no group), and the asker is a foreign human on the node the
    link was authenticated for, so ADR-053 decides what the agent may do for them. The answer goes to the asker
    alone as AGENT_DM_REPLY, and nothing it says is routed anywhere else.
    """

    @property
    def command_name(self) -> str:
        return "AGENT_DM"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        text = payload.get("text")
        agent_id = payload.get("agent_id")
        message_id = clean_reply_to(payload.get("message_id"))
        if not isinstance(text, str) or not text.strip() or not message_id:
            return None
        if not agent_dm.is_id(sender_node_id) or _is_blocked(self.service, sender_node_id):
            return None
        if len(text) > agent_dm.MAX_TEXT_CHARS:
            await self._refuse(sender_node_id, agent_id, message_id, agent_dm.FAILED)
            return None
        if message_id in self.service._processed_message_ids:
            return None
        self.service._processed_message_ids.add(message_id)

        refusal = agent_dm.refusal_for(
            agent_id, self._holds(agent_id), agent_id is not None and agent_profiles.dm_available(str(agent_id)))
        if refusal:
            self.logger.info("Direct message from %s to agent %r refused: %s", sender_node_id, agent_id, refusal)
            await self._refuse(sender_node_id, agent_id, message_id, refusal)
            return None

        sender_name = self.service._peer_name(sender_node_id)
        await self.service.local_api.broadcast_event("agent_dm_received", {
            "agent_id": agent_id,
            "sender_node_id": sender_node_id,
            "sender_name": sender_name,
            "message_id": message_id,
            "text": text,
        })
        # The turn can run for minutes; the router must not wait for it
        asyncio.ensure_future(self._answer(sender_node_id, sender_name, agent_id, message_id, text))
        return None

    def _holds(self, agent_id: Any) -> bool:
        from ..dpc_agent.utils import AgentRegistry
        try:
            return bool(AgentRegistry().get_agent(agent_id))
        except Exception:
            return False

    async def _refuse(self, node_id: str, agent_id: Any, in_reply_to: str, error: str) -> None:
        await self._reply(node_id, {"agent_id": agent_id, "in_reply_to": in_reply_to, "error": error})

    async def _reply(self, node_id: str, payload: Dict[str, Any]) -> None:
        try:
            await self.service.p2p_manager.send_message_to_peer(
                node_id, {"command": "AGENT_DM_REPLY", "payload": payload})
        except Exception as e:
            self.logger.warning("Could not send the answer of agent %r to %s: %s", payload.get("agent_id"), node_id, e)

    async def _answer(self, sender_node_id: str, sender_name: str, agent_id: str, message_id: str, text: str) -> None:
        from ..dpc_agent.agent import peer_post_asker
        own_id = getattr(self.service.p2p_manager, "node_id", None)
        try:
            provider = self.service.llm_manager.providers.get("dpc_agent")
            if not provider:
                raise RuntimeError("the agent provider is not configured")
            manager = await provider._ensure_manager(agent_id)
            agent_name = self.service._get_agent_display_name(agent_id)
            conversation_id = agent_dm.asker_conversation_id(sender_node_id)
            # The link is authenticated to the node, so the asker is a known foreign human: never the owner,
            # since this is no door of the owner's (DpcAgent.resolve_asker)
            asker = peer_post_asker(sender_node_id, sender_name, "verified", False, own_id)
            response = await manager.process_message(
                message=text,
                conversation_id=conversation_id,
                sender_name=sender_name,
                message_source="peer_dm",
                sender_node_id=sender_node_id,
                asker=asker,
                chat_context={
                    "chat_type": "1:1",
                    "chat_name": sender_name,
                    "chat_id": conversation_id,
                    "description": "",
                    "participants": [f"{sender_name} (peer)", f"{agent_name} [agent on this node]"],
                    "door": "peer",
                    "person": {"name": sender_name, "node_id": sender_node_id, "is_owner": False},
                },
            )
            if not response:
                await self._refuse(sender_node_id, agent_id, message_id, agent_dm.FAILED)
                return
            await self._reply(sender_node_id, {
                "agent_id": agent_id,
                "agent_name": agent_name,
                "in_reply_to": message_id,
                "message_id": hashlib.sha256(
                    f"{agent_id}:{message_id}:{time.time_ns()}".encode()).hexdigest()[:32],
                "text": response,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        except Exception as e:
            self.logger.error("Agent %s could not answer %s: %s", agent_id, sender_node_id, e, exc_info=True)
            await self._refuse(sender_node_id, agent_id, message_id, agent_dm.FAILED)


class AgentDmReplyHandler(MessageHandler):
    """The answer of a peer's agent to a message this node sent it, or the word that says it would not."""

    @property
    def command_name(self) -> str:
        return "AGENT_DM_REPLY"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        agent_id = payload.get("agent_id")
        in_reply_to = clean_reply_to(payload.get("in_reply_to"))
        if not agent_dm.is_id(agent_id) or not agent_dm.is_id(sender_node_id):
            return None
        conversation_id = agent_dm.conversation_id(sender_node_id, agent_id)
        # Only a conversation this node opened takes an answer: a node cannot start one in this one's sidebar
        if not any(entry["conversation_id"] == conversation_id for entry in agent_dm.listing()):
            self.logger.debug("An answer from %s's agent %s to nothing asked; dropped", sender_node_id, agent_id)
            return None

        error = payload.get("error")
        text = payload.get("text")
        agent_name = str(payload.get("agent_name") or agent_id)[:80]
        message_id = clean_reply_to(payload.get("message_id")) or hashlib.sha256(
            f"{conversation_id}:{in_reply_to}:{error}".encode()).hexdigest()[:32]
        if message_id in self.service._processed_message_ids:
            return None
        self.service._processed_message_ids.add(message_id)

        if error:
            await self.service.local_api.broadcast_event("agent_dm_refused", {
                "conversation_id": conversation_id,
                "node_id": sender_node_id,
                "agent_id": agent_id,
                "in_reply_to": in_reply_to,
                "reason": error if error in (agent_dm.NOT_AVAILABLE, agent_dm.FAILED) else agent_dm.FAILED,
            })
            return None
        if not isinstance(text, str) or not text:
            return None

        timestamp = datetime.now(timezone.utc).isoformat()
        monitor = self.service._get_or_create_conversation_monitor(conversation_id)
        await monitor.on_message(ConvMessage(
            message_id=message_id,
            conversation_id=conversation_id,
            sender_node_id=sender_node_id,
            sender_name=agent_name,
            text=text,
            timestamp=timestamp,
            reply_to_message_id=in_reply_to,
        ))
        monitor.save_history()
        agent_dm.note(sender_node_id, agent_id, agent_name)
        await self.service.local_api.broadcast_event("agent_dm_message", {
            "conversation_id": conversation_id,
            "node_id": sender_node_id,
            "agent_id": agent_id,
            "agent_name": agent_name,
            "message_id": message_id,
            "text": text,
            "timestamp": timestamp,
            "in_reply_to": in_reply_to,
            "msg_index": monitor.get_last_msg_index(),
        })
        return None
