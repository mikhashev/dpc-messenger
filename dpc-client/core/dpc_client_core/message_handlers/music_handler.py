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


class _MusicCallHandler(MessageHandler):
    """One music call command (ADR-054 S2), handed to the coordinator method of the same name."""

    COMMAND = ""
    METHOD = ""

    @property
    def command_name(self) -> str:
        return self.COMMAND

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        await getattr(self.service.p2p_coordinator, self.METHOD)(sender_node_id, payload or {})
        return None


class MusicCallRequestHandler(_MusicCallHandler):
    """MUSIC_CALL_REQUEST: a peer runs one typed step on this node's engines."""
    COMMAND, METHOD = "MUSIC_CALL_REQUEST", "handle_music_call_request"


class MusicCallStatusHandler(_MusicCallHandler):
    """MUSIC_CALL_STATUS: where our call on another node stands."""
    COMMAND, METHOD = "MUSIC_CALL_STATUS", "handle_music_call_status"


class MusicCallResultHandler(_MusicCallHandler):
    """MUSIC_CALL_RESULT: our call's passport and the media its output comes in."""
    COMMAND, METHOD = "MUSIC_CALL_RESULT", "handle_music_call_result"


class MusicMediaChunkHandler(_MusicCallHandler):
    """MUSIC_MEDIA_CHUNK: one piece of our call's output."""
    COMMAND, METHOD = "MUSIC_MEDIA_CHUNK", "handle_music_media_chunk"


class MusicCallAckHandler(_MusicCallHandler):
    """MUSIC_CALL_ACK: the peer has the output of its call here (or refused it)."""
    COMMAND, METHOD = "MUSIC_CALL_ACK", "handle_music_call_ack"


class MusicCallCancelHandler(_MusicCallHandler):
    """MUSIC_CALL_CANCEL: the peer gives up its call here (ADR-054 S3)."""
    COMMAND, METHOD = "MUSIC_CALL_CANCEL", "handle_music_call_cancel"
