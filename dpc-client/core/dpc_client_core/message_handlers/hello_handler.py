"""Handler for HELLO command - peer name exchange."""

from typing import Dict, Any, Optional
from . import MessageHandler


class HelloHandler(MessageHandler):
    """Handles HELLO messages for peer name exchange."""

    @property
    def command_name(self) -> str:
        return "HELLO"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle HELLO message (name exchange).

        Mainly for WebRTC connections that don't have initial handshake.

        Args:
            sender_node_id: Node ID of sender
            payload: Contains "name" field with peer's display name
        """
        from ..p2p_manager import _advertises_file_bundles

        supports_bundles = _advertises_file_bundles(payload)
        self.service.set_peer_metadata(sender_node_id, file_bundles=supports_bundles)
        p2p_mgr = getattr(self.service, "p2p_manager", None)
        peers = getattr(p2p_mgr, "peers", None)
        pending_webrtc = getattr(p2p_mgr, "_pending_webrtc", None)
        relay_mgr = getattr(self.service, "relay_manager", None)
        active_relays = getattr(relay_mgr, "_active_relay_connections", None)
        for registry in (peers, pending_webrtc, active_relays):
            if isinstance(registry, dict) and sender_node_id in registry:
                conn = registry[sender_node_id]
                conn.supports_file_bundles = supports_bundles
                conn._hello_capabilities_seen = True

        if payload.get("reply_expected") and p2p_mgr is not None:
            from dpc_protocol.protocol import create_hello_message

            reply_msg = create_hello_message(
                getattr(p2p_mgr, "node_id", None),
                getattr(p2p_mgr, "display_name", None),
                getattr(p2p_mgr, "username", None),
            )
            try:
                if isinstance(peers, dict) and sender_node_id in peers:
                    await p2p_mgr.send_message_to_peer(sender_node_id, reply_msg)
                elif isinstance(active_relays, dict) and sender_node_id in active_relays:
                    await active_relays[sender_node_id].send_message(reply_msg)
            except Exception as e:  # noqa: BLE001
                self.logger.debug("Post-connect HELLO reply skipped for %s: %s", sender_node_id[:20], e)

        metadata = self.service.peer_metadata
        held = metadata.get(sender_node_id, {}).get("username")
        self.service.set_peer_username(sender_node_id, payload.get("username"))
        changed = metadata.get(sender_node_id, {}).get("username") != held
        peer_name = payload.get("name")
        if peer_name:
            self.logger.debug("Received name from %s: %s", sender_node_id, peer_name)
            self.service.set_peer_metadata(sender_node_id, name=peer_name)
        if peer_name or changed:
            # Notify UI of peer list change so names update; a username may change with no name beside it
            await self.service.on_peer_list_change()

        return None
