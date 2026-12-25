"""
DPC Agent — status tool.

- set_status: say in a few words what the turn is doing, for the chat to show beside the agent's name.

The line is shown in the header of the chat the turn runs in, and in a group to the other nodes too. It is
not a message and is kept nowhere: it ends with the turn (`agent_status`, DPTP §3.21).
"""

from __future__ import annotations

import logging
from typing import List

from .registry import ToolEntry, ToolContext, agent_display_name

log = logging.getLogger(__name__)


async def set_status(ctx: ToolContext, text: str = "") -> str:
    """Set the status line of this turn; an empty text takes it down."""
    service = getattr(ctx, "dpc_service", None)
    registry = getattr(service, "agent_status", None)
    conversation_id = getattr(ctx, "conversation_id", None) or ""
    if registry is None or not conversation_id:
        return "No chat shows a status for this run; nothing was set."
    agent_id = getattr(getattr(ctx, "agent_root", None), "name", "") or "unknown"
    line = await registry.set(agent_id, agent_display_name(ctx), conversation_id, text)
    return f"Status set: {line}" if line else "Status cleared."


def get_tools() -> List[ToolEntry]:
    return [
        ToolEntry(
            name="set_status",
            schema={
                "name": "set_status",
                "description": (
                    "Set a short status line that the chat shows beside your name while you work, the way a "
                    "terminal shows what a tool is doing. Say what you are doing now in a few words (at most "
                    "about six): 'Reading the logs', 'Running the tests', 'Writing the reply'. Call it when you "
                    "start something and again when the step changes, not on every call; it ends by itself when "
                    "you answer. It is not a message: nobody is asked anything and nothing is kept."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "What you are doing now, in a few words. Empty takes the status down."
                        }
                    },
                    "required": ["text"]
                }
            },
            handler=set_status,
            is_code_tool=False,
            timeout_sec=10,
            is_core=False,
            default_enabled=True,
        ),
    ]
