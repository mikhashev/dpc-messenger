"""Handler for SEND_TEXT command - text messages between peers."""

from typing import Dict, Any, Optional
import hashlib
import time
from datetime import datetime, timezone
from . import MessageHandler
from ..conversation_monitor import Message as ConvMessage
from ..message_events import clean_reply_to


class SendTextHandler(MessageHandler):
    """Handles SEND_TEXT messages (peer-to-peer text messages)."""

    @property
    def command_name(self) -> str:
        return "SEND_TEXT"

    def _already_held(self, sender_node_id: str, message_id: str) -> bool:
        try:
            history = self.service._get_or_create_conversation_monitor(sender_node_id).get_message_history()
        except Exception as e:  # noqa: BLE001 - a store that cannot be read must not cost the message
            self.logger.error("Could not read the chat with %s: %s", sender_node_id, e)
            return False
        return any(message_id in (record.get("id"), record.get("message_id")) for record in history)

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle SEND_TEXT message.

        Features:
        - Message deduplication (prevents duplicate broadcasts)
        - Knowledge extraction (buffers messages for auto-detection)
        - UI notification (broadcasts to frontend)

        Args:
            sender_node_id: Node ID of sender
            payload: Contains "text" field with message content
        """
        text = payload.get("text")

        # The sender's own id when it sent one, so both nodes name the message alike; an older
        # sender sends none, and the message gets an id of this node's making
        message_id = clean_reply_to(payload.get("message_id")) or hashlib.sha256(
            f"{sender_node_id}:{text}:{int(time.time() * 1000)}".encode()
        ).hexdigest()[:16]
        reply_to_message_id = clean_reply_to(payload.get("reply_to_message_id"))

        # Check if already processed
        if message_id in self.service._processed_message_ids:
            self.logger.debug("Duplicate message detected from %s, skipping", sender_node_id)
            return None

        # An id names one record of the chat: a second record under it would make a reply,
        # an edit or a deletion ambiguous, and the peer knows the ids of our own messages
        if self._already_held(sender_node_id, message_id):
            self.logger.warning("Message from %s carries the id of a record already in the chat; dropped",
                                sender_node_id)
            return None

        # Add to processed ids (bounds itself, oldest out first)
        self.service._processed_message_ids.add(message_id)

        sender_name = self.service.peer_metadata.get(sender_node_id, {}).get("name") or sender_node_id
        timestamp = datetime.now(timezone.utc).isoformat()
        monitor = None
        msg_index = None

        # Into the history before the UI hears of it, so the event says the record's own number.
        # Always buffered (even when auto-detection is OFF) to enable manual extraction
        try:
            monitor = self.service._get_or_create_conversation_monitor(sender_node_id)
            monitor.buffer_message(ConvMessage(
                message_id=message_id,
                conversation_id=sender_node_id,
                sender_node_id=sender_node_id,
                sender_name=sender_name,
                text=text,
                timestamp=timestamp,
                reply_to_message_id=reply_to_message_id,
            ))
            history = monitor.get_message_history()
            if history and history[-1].get("id") == message_id:
                msg_index = history[-1].get("msg_index")
        except Exception as e:
            monitor = None
            self.logger.error("Error in conversation monitoring: %s", e, exc_info=True)

        # Shown also when it could not be stored: the peer will not send it again
        await self.service.local_api.broadcast_event("new_p2p_message", {
            "sender_node_id": sender_node_id,
            "sender_name": sender_name,
            "text": text,
            "message_id": message_id,
            "reply_to_message_id": reply_to_message_id,
            "timestamp": timestamp,
            "msg_index": msg_index,
        })

        # Knowledge extraction (Phase 4.2) comes last: it may wait for a model
        if monitor is not None:
            try:
                await monitor.detect_knowledge()
            except Exception as e:
                self.logger.error("Error in conversation monitoring: %s", e, exc_info=True)

        return None
