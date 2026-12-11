"""Handlers for the remote music commands (ADR-054 S1: the capability probe)."""

from typing import Dict, Any, Optional
from . import MessageHandler


class MusicCapabilitiesRequestHandler(MessageHandler):
    """Handles MUSIC_CAPABILITIES_REQUEST (a peer asks which music steps this node shares)."""

    @property
    def command_name(self) -> str:
        return "MUSIC_CAPABILITIES_REQUEST"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        await self.service.p2p_coordinator.handle_music_capabilities_request(
            sender_node_id, (payload or {}).get("request_id")
        )
        return None


class MusicCapabilitiesResponseHandler(MessageHandler):
    """Handles MUSIC_CAPABILITIES_RESPONSE (a peer's answer to our request)."""

    @property
    def command_name(self) -> str:
        return "MUSIC_CAPABILITIES_RESPONSE"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        await self.service.p2p_coordinator.handle_music_capabilities_response(sender_node_id, payload or {})
        return None
