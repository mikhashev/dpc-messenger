"""The few words an agent says of what it is doing now, shown beside its name while it works.

An agent sets its own status as it goes (`set_status`), and the node says "Thinking" for it from the moment a turn
starts until the agent has said something of its own. The status ends with the turn. In a group it is told to the
other nodes (`AGENT_STATUS`, DPTP §3.21), unsigned and never kept: it is a line for a header, like a typing mark,
and a receiver lets it lapse after `TTL_SECONDS` without a fresh one.
"""

import logging
import re
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

COMMAND = "AGENT_STATUS"
EVENT = "agent_status"

MAX_CHARS = 60
# What a receiver waits for the next word of an agent before it takes the last one down
TTL_SECONDS = 120
DEFAULT_TEXT = "Thinking"

_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]+")


def clean(text: Any) -> str:
    """A status as one short plain line; anything else is nothing."""
    if not isinstance(text, str):
        return ""
    line = " ".join(_CONTROL.sub(" ", text).split())
    return line[:MAX_CHARS].rstrip()


class AgentStatus:
    """Sets and clears the statuses of this node's agents and tells the UI and the group's other nodes."""

    def __init__(self, service):
        self.service = service
        # (agent_id, conversation_id) -> (text, said_by_the_agent)
        self._held: Dict[Tuple[str, str], Tuple[str, bool]] = {}

    def held(self, agent_id: str, conversation_id: str) -> Optional[str]:
        entry = self._held.get((agent_id, conversation_id))
        return entry[0] if entry else None

    async def set(self, agent_id: str, agent_name: str, conversation_id: str, text: Any, by_agent: bool = True) -> str:
        """Say what the agent is doing. Returns the line as it was kept ('' when it cleared the status).

        The node's own "Thinking" never replaces a line the agent chose, and says nothing twice.
        """
        line = clean(text)
        if not line:
            await self.clear(agent_id, agent_name, conversation_id)
            return ""
        key = (agent_id, conversation_id)
        held = self._held.get(key)
        if held and not by_agent and held[1]:
            return held[0]
        if held and held[0] == line and (held[1] or not by_agent):
            return line
        self._held[key] = (line, by_agent)
        await self._tell(agent_id, agent_name, conversation_id, line)
        return line

    async def clear(self, agent_id: str, agent_name: str, conversation_id: str) -> None:
        if self._held.pop((agent_id, conversation_id), None) is None:
            return
        await self._tell(agent_id, agent_name, conversation_id, "")

    async def _tell(self, agent_id: str, agent_name: str, conversation_id: str, line: str) -> None:
        service = self.service
        node_id = getattr(service.p2p_manager, "node_id", "")
        try:
            await service.local_api.broadcast_event(EVENT, {
                "conversation_id": conversation_id,
                "node_id": node_id,
                "agent_id": agent_id,
                "agent_name": agent_name,
                "text": line,
            })
        except Exception as e:  # noqa: BLE001 - a header line is never worth a failed turn
            logger.debug("Could not tell the UI the status of %s: %s", agent_id, e)
        if conversation_id.startswith("group-"):
            try:
                await service._broadcast_to_group(conversation_id, {
                    "command": COMMAND,
                    "payload": {"group_id": conversation_id, "agent_name": agent_name, "text": line},
                })
            except Exception as e:  # noqa: BLE001
                logger.debug("Could not tell group %s the status of %s: %s", conversation_id, agent_name, e)
