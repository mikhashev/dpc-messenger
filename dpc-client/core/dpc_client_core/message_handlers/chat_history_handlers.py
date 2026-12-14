"""Handlers for chat history synchronization commands."""

from typing import Dict, Any, Optional, Set, Tuple
from . import MessageHandler
from .group_access import may_share_group, refuse_group_access
from .. import rejected_records
from ..author_kind import merge_stamp_for


class HistoryRequestRegistry:
    """The questions we asked, so an answer can be told from an assertion.

    A CHAT_HISTORY_RESPONSE replaces the entire local history of a
    conversation. Without a record of what was asked, of whom, that authority
    belongs to every connected peer at any moment — including for a
    conversation it has no part in.

    A claim consumes: one question earns one answer, so a peer cannot keep
    rewriting a history by replaying the request id we handed it.
    """

    def __init__(self):
        self._outstanding: Set[Tuple[str, str, str]] = set()

    def note(self, peer_node_id: str, conversation_id: str, request_id: str) -> None:
        self._outstanding.add((peer_node_id, conversation_id, request_id))

    def claim(self, peer_node_id: str, conversation_id: str, request_id: str) -> bool:
        key = (peer_node_id, conversation_id, request_id)
        if key not in self._outstanding:
            return False
        self._outstanding.discard(key)
        return True

    def is_outstanding(self, peer_node_id: str, conversation_id: str, request_id: str) -> bool:
        """Whether this question is still waiting for its answer. Consumes nothing."""
        return (peer_node_id, conversation_id, request_id) in self._outstanding

    def claim_any(self, peer_node_id: str, conversation_id: str) -> bool:
        """Consume any outstanding question to this peer about this conversation.

        The group path gained request ids after the 1:1 path did, so a peer on
        the older build answers without echoing one. Refusing those outright
        would break sync across a mixed pair for no gain: what has to hold is
        «we asked this peer about this conversation», and that is exactly what
        this consumes. A peer we never asked is still refused.
        """
        for key in tuple(self._outstanding):
            if key[0] == peer_node_id and key[1] == conversation_id:
                self._outstanding.discard(key)
                return True
        return False

    def forget_peer(self, peer_node_id: str) -> None:
        """Drop a disconnected peer's outstanding questions."""
        self._outstanding = {k for k in self._outstanding if k[0] != peer_node_id}


class RequestChatHistoryHandler(MessageHandler):
    """Handles REQUEST_CHAT_HISTORY command - peer requesting conversation history."""

    @property
    def command_name(self) -> str:
        return "REQUEST_CHAT_HISTORY"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle REQUEST_CHAT_HISTORY message.

        Peer is requesting chat history (e.g., after reconnecting and losing local history).
        We export our conversation history and send it back.

        Args:
            sender_node_id: Node ID of requesting peer
            payload: Contains conversation_id, request_id

        Returns:
            None (sends CHAT_HISTORY_RESPONSE to peer)
        """
        conversation_id = payload.get("conversation_id")
        request_id = payload.get("request_id")

        self.logger.info(f"Chat history request from {sender_node_id} for {conversation_id} (request_id: {request_id})")

        # A group's history has a roster; a 1:1 conversation's other end is the
        # sender by construction. Only the first needs asking. Same predicate as
        # the three GROUP_HISTORY_* doors — this one exports the very same file.
        if conversation_id and conversation_id.startswith("group-"):
            if not may_share_group(self.service.group_manager, conversation_id, sender_node_id):
                await refuse_group_access(
                    self.service.p2p_manager, sender_node_id, conversation_id,
                    "REQUEST_CHAT_HISTORY", self.logger,
                )
                return None

        # For group chats, use conversation_id; for 1:1, use sender_node_id
        monitor_key = conversation_id if conversation_id and conversation_id.startswith("group-") else sender_node_id
        conversation_monitor = self.service.conversation_monitors.get(monitor_key)

        if not conversation_monitor and monitor_key.startswith("group-"):
            if hasattr(self.service, 'knowledge_service') and self.service.knowledge_service:
                conversation_monitor = self.service.knowledge_service._get_or_create_conversation_monitor(monitor_key)

        if not conversation_monitor:
            self.logger.warning(f"No conversation monitor found for {monitor_key}")
            # Send empty response
            await self.service.p2p_manager.send_message_to_peer(sender_node_id, {
                "command": "CHAT_HISTORY_RESPONSE",
                "payload": {
                    "conversation_id": conversation_id,
                    "request_id": request_id,
                    "messages": [],
                    "total_count": 0
                }
            })
            return None

        # Export conversation history
        messages = conversation_monitor.export_history()

        self.logger.info(f"Sending {len(messages)} messages to {sender_node_id}")

        # Send history response
        await self.service.p2p_manager.send_message_to_peer(sender_node_id, {
            "command": "CHAT_HISTORY_RESPONSE",
            "payload": {
                "conversation_id": conversation_id,
                "request_id": request_id,
                "messages": messages,
                "total_count": len(messages)
            }
        })

        return None


class ChatHistoryResponseHandler(MessageHandler):
    """Handles CHAT_HISTORY_RESPONSE command - receiving conversation history from peer."""

    @property
    def command_name(self) -> str:
        return "CHAT_HISTORY_RESPONSE"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle CHAT_HISTORY_RESPONSE message.

        Receive conversation history from peer and restore it locally.

        Args:
            sender_node_id: Node ID of peer sending history
            payload: Contains conversation_id, request_id, messages, total_count

        Returns:
            None (broadcasts history_restored event to UI)
        """
        conversation_id = payload.get("conversation_id")
        request_id = payload.get("request_id")
        messages = payload.get("messages", [])
        total_count = payload.get("total_count")

        # `total_count` is set by RequestChatHistoryHandler's export path but
        # not by the new-member history push (service.py), so logging that
        # field prints "Received 0 messages" for a 45-record push. The real
        # length of `messages` is always accurate; total_count is appended
        # only when the sender provided it and it disagrees, since that
        # disagreement is itself worth knowing.
        if total_count is not None and total_count != len(messages):
            self.logger.info(
                f"Received {len(messages)} messages from {sender_node_id} for {conversation_id} "
                f"(total_count {total_count}) (request_id: {request_id})"
            )
        else:
            self.logger.info(f"Received {len(messages)} messages from {sender_node_id} for {conversation_id} (request_id: {request_id})")

        # A group answer reaches this handler only by claiming a question this
        # node put as a GROUP_HISTORY_REQUEST (group_handler.py notes those in
        # the same registry; REQUEST_CHAT_HISTORY is only ever sent for a 1:1
        # chat), so the sender was a member when asked and may have left the
        # roster since. Same rule and same order as GROUP_HISTORY_RESPONSE:
        # checked before the claim and before any monitor or folder exists,
        # and dropped rather than refused out loud, since it is an answer.
        is_group = bool(conversation_id) and conversation_id.startswith("group-")
        if is_group and not may_share_group(self.service.group_manager, conversation_id,
                                            sender_node_id):
            self.logger.warning(
                "Discarding chat history from %s for group %s: "
                "unknown group or sender is not a member",
                sender_node_id[:20], conversation_id,
            )
            return None

        # This handler replaces the whole local history, so an answer is only
        # worth that much if we asked the question. Unclaimed, it lets any
        # connected peer overwrite a conversation it was never part of.
        if not self.service.history_requests.claim(sender_node_id, conversation_id, request_id):
            self.logger.warning(
                "Discarding unsolicited chat history from %s for %s (request_id %s)",
                sender_node_id[:20], conversation_id, request_id
            )
            return None

        # For group chats, use conversation_id from payload; for 1:1, use sender_node_id
        monitor_key = conversation_id if conversation_id and conversation_id.startswith("group-") else sender_node_id
        conversation_monitor = self.service.conversation_monitors.get(monitor_key)

        if not conversation_monitor and monitor_key.startswith("group-"):
            if hasattr(self.service, 'knowledge_service') and self.service.knowledge_service:
                conversation_monitor = self.service.knowledge_service._get_or_create_conversation_monitor(monitor_key)

        if not conversation_monitor:
            self.logger.warning(f"No conversation monitor found for {monitor_key} - cannot import history")
            return None

        # A group history is shared by several authors, so an answer adds to
        # ours; replacing it would erase whatever the answering node lacks.
        if monitor_key.startswith("group-") and hasattr(conversation_monitor, "merge_history"):
            # The sender is a member and the one that handed the batch over:
            # a refusal kept on this route names it, as the group route does.
            # And a bridge's post is stamped with its writer's kind here too,
            # from the group's registrations: without the callback it read
            # "agent" on this route and "external agent" on the other.
            group = self.service.group_manager.get_group(monitor_key)
            added = conversation_monitor.merge_history(
                messages, transport_node_id=sender_node_id,
                author_kind_of=merge_stamp_for(group))
            self.logger.info(f"Merged {added} new messages into {monitor_key} from {len(messages)} received")
            # The chat's red rows, one event per record this merge refused and
            # kept, exactly as GroupHistoryResponseHandler sends them.
            for entry in getattr(conversation_monitor, "last_merge_recorded", None) or []:
                await self.service.local_api.broadcast_event(rejected_records.UI_EVENT, entry)
        else:
            # The sender is the other end of the 1:1 by construction, and it is
            # the node that handed the batch over: a refusal kept on this route
            # names it, as the group routes do. The event name stays
            # `group_record_rejected`: it is the wire name the UI listens for.
            conversation_monitor.import_history(messages, transport_node_id=sender_node_id)
            # The chat's red rows, one event per record this import refused and
            # kept, exactly as the group branch sends them.
            for entry in getattr(conversation_monitor, "last_import_recorded", None) or []:
                await self.service.local_api.broadcast_event(rejected_records.UI_EVENT, entry)

        # Broadcast to UI for display
        await self.service.local_api.broadcast_event("history_restored", {
            "conversation_id": monitor_key,
            "message_count": len(messages),
            "messages": messages
        })

        self.logger.info(f"Chat history restored: {len(messages)} messages for {monitor_key}")

        return None
