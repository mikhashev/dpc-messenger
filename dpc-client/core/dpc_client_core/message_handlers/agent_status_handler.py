"""Handler for AGENT_STATUS: what an agent of another node says it is doing in a group."""

from typing import Any, Dict, Optional

from . import MessageHandler
from .. import agent_status


class AgentStatusHandler(MessageHandler):
    """Tells this node's UI the status line of a group member's agent.

    It counts only from a member of the group, for an agent that member registered in it, and is
    never kept: the UI lets the line lapse. Nothing is sent back and nothing is woken.
    """

    @property
    def command_name(self) -> str:
        return agent_status.COMMAND

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        group_id = payload.get("group_id")
        agent_name = payload.get("agent_name")
        if not isinstance(group_id, str) or not isinstance(agent_name, str):
            return None
        group = self.service.group_manager.get_group(group_id)
        if group is None or sender_node_id not in group.members:
            return None
        from .group_handler import _is_blocked
        if _is_blocked(self.service, sender_node_id):
            return None
        if agent_name not in (group.agent_names.get(sender_node_id) or {}).values():
            return None
        await self.service.local_api.broadcast_event(agent_status.EVENT, {
            "conversation_id": group_id,
            "node_id": sender_node_id,
            "agent_id": "",
            "agent_name": agent_name,
            "text": agent_status.clean(payload.get("text")),
        })
        return None
