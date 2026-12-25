"""Handler for MESSAGE_EVENT: reactions, read marks, edits and deletions of group records."""

from typing import Any, Dict, Optional

from . import MessageHandler


class MessageEventHandler(MessageHandler):
    """Counts the events a group member sends; the rules are in `message_events`."""

    @property
    def command_name(self) -> str:
        return "MESSAGE_EVENT"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        service = self.service.message_events
        applied = await service.receive(sender_node_id, payload or {})
        if applied:
            self.logger.debug("Counted %d event(s) from %s", applied, sender_node_id[:20])
        return None
