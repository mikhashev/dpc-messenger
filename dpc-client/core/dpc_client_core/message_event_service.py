"""MessageEventService: what this node does with reactions, read marks, edits and deletions.

The rules for an event are in `message_events`; this is the part that knows the conversations: who
is in one, who wrote a record, who may moderate, and how an event reaches the other side.

A conversation is a group, or a direct chat with one peer. A group is named by its id on both sides.
A direct chat is named by each node by its peer's node id, which differs between the two, so on the
wire it is `dm:` and the two node ids in order: the one name both sides give it.
"""

import json
import logging
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from . import message_events as events

logger = logging.getLogger(__name__)

COMMAND = "MESSAGE_EVENT"
DM_PREFIX = "dm:"
# One frame carries one live event, or a part of the winners a peer that was away needs
MAX_BATCH = 2000
# Long edits fill a frame before their number does; the protocol refuses one past MAX_FRAME_BYTES
MAX_BATCH_BYTES = 4 * 1024 * 1024


def dm_wire_id(node_a: str, node_b: str) -> str:
    """The name of a direct chat that both of its nodes give it."""
    return DM_PREFIX + ":".join(sorted((node_a, node_b)))


def frames_of(winners: List[Dict[str, Any]]) -> Iterator[List[Dict[str, Any]]]:
    """The events in order, in parts of at most MAX_BATCH events and about MAX_BATCH_BYTES."""
    part: List[Dict[str, Any]] = []
    size = 0
    for event in winners:
        length = len(json.dumps(event))
        if part and (len(part) >= MAX_BATCH or size + length > MAX_BATCH_BYTES):
            yield part
            part, size = [], 0
        part.append(event)
        size += length
    if part:
        yield part


class _Scope(NamedTuple):
    local_id: str
    wire_id: str
    members: Set[str]
    #: who may delete a record that is not their own; a direct chat's either side may
    moderators: Set[str]
    #: who an event of this node's own is sent to
    recipients: List[str]
    is_group: bool


class MessageEventService:
    def __init__(self, service):
        self.service = service
        self._stores: Dict[str, events.EventStore] = {}
        self._sent_to: Set[Tuple[str, str]] = set()

    # -- what a conversation says about itself -------------------------------

    def _my_id(self) -> str:
        return self.service.p2p_manager.node_id

    def _scope(self, local_id: str) -> _Scope:
        """The conversation this node knows by `local_id` (a group id, or a peer's node id)."""
        group = self.service.group_manager.get_group(local_id)
        if group is not None:
            moderators = {group.created_by} if group.created_by else set()
            return _Scope(local_id, local_id, set(group.members), moderators,
                          [m for m in group.members if m != self._my_id()], True)
        from dpc_protocol.crypto import is_valid_node_id
        if is_valid_node_id(local_id) and local_id != self._my_id():
            both = {self._my_id(), local_id}
            return _Scope(local_id, dm_wire_id(self._my_id(), local_id), both, both, [local_id], False)
        raise events.EventRefused("conversation is not held here")

    def _scope_of_wire(self, wire_id: str, transport_node_id: str) -> _Scope:
        """The conversation a received event names, as this node knows it."""
        if not isinstance(wire_id, str):
            raise events.EventRefused("event names no conversation")
        if wire_id.startswith(DM_PREFIX):
            nodes = wire_id[len(DM_PREFIX):].split(":")
            if len(nodes) != 2 or self._my_id() not in nodes or nodes[0] == nodes[1]:
                raise events.EventRefused("direct chat is not this node's")
            peer = nodes[0] if nodes[1] == self._my_id() else nodes[1]
            # No relay carries a direct chat: it comes from the peer or not at all
            if peer != transport_node_id:
                raise events.EventRefused("direct chat event is not from its peer")
            return self._scope(peer)
        scope = self._scope(wire_id)
        # A direct chat goes by its `dm:` name alone; a bare node id would skip the check above
        if not scope.is_group:
            raise events.EventRefused("a direct chat is named by both of its nodes")
        if transport_node_id not in scope.members:
            raise events.EventRefused("sender is not in the group")
        return scope

    def store(self, scope: _Scope) -> events.EventStore:
        held = self._stores.get(scope.local_id)
        if held is None:
            directory = None
            # A direct chat keeps nothing on disk, so neither do its events
            if scope.is_group:
                monitor = self.service._get_or_create_conversation_monitor(scope.local_id)
                directory = monitor._get_conversation_dir()
            # Keyed by the wire name: that is what its events carry
            held = self._stores[scope.local_id] = events.EventStore(scope.wire_id, directory)
        return held

    def _author_of(self, scope: _Scope) -> Callable[[str], Optional[str]]:
        """Whose each held record is: its author's node, or an agent post's owner's."""
        authors: Dict[str, Optional[str]] = {}
        monitor = self.service._get_or_create_conversation_monitor(scope.local_id)
        for record in monitor.get_message_history():
            author = record.get("agent_owner") or record.get("sender_node_id")
            for message_id in (record.get("id"), record.get("message_id")):
                if message_id:
                    authors[message_id] = author
        return authors.get

    def _apply(self, scope: _Scope, event: Dict[str, Any], author_of: Callable[[str], Optional[str]]) -> str:
        return self.store(scope).apply(
            event,
            is_member=lambda actor: actor in scope.members,
            author_of=author_of,
            can_moderate=lambda actor: actor in scope.moderators,
        )

    # -- events from other nodes -------------------------------------------

    async def receive(self, transport_node_id: str, payload: Dict[str, Any]) -> int:
        """Count the events a peer sent; returns how many were new.

        An event counts when it names its own actor: handed over by that node, or
        carrying a signature that checks out, so a relay cannot put words in a
        member's mouth. A forged or foreign one is dropped with a log line.
        """
        batch = payload.get("events")
        if not isinstance(batch, list):
            return 0
        try:
            scope = self._scope_of_wire(payload.get("conversation_id"), transport_node_id)
        except events.EventRefused as e:
            logger.debug("Dropped events from %s: %s", str(transport_node_id)[:20], e)
            return 0
        applied = 0
        author_of = self._author_of(scope)
        for event in batch[:MAX_BATCH]:
            try:
                # Only the fields an event has go on from here: into the check, the store and the UI
                event = events.check_shape(event, scope.wire_id)
                verdict = events.event_verdict(event)
                if verdict == events.REJECTED:
                    raise events.EventRefused("signature does not check out")
                if event.get("actor_node_id") != transport_node_id and verdict != events.VERIFIED:
                    raise events.EventRefused("event is neither from its actor nor signed by it")
                if self._apply(scope, event, author_of) == events.APPLIED:
                    applied += 1
                    await self.service.local_api.broadcast_event("message_event_applied", {
                        "conversation_id": scope.local_id,
                        "event": event,
                        "verification": verdict,
                    })
            except events.EventRefused as e:
                logger.warning("Dropped an event for %s from %s: %s", scope.local_id, str(transport_node_id)[:20], e)
        return applied

    # -- events this node makes --------------------------------------------

    async def _send(self, scope: _Scope, batch: List[Dict[str, Any]]) -> None:
        message = {"command": COMMAND, "payload": {"conversation_id": scope.wire_id, "events": batch}}
        if scope.is_group:
            await self.service._broadcast_to_group(scope.local_id, message)
        elif scope.local_id in self.service.p2p_manager.peers:
            await self.service.p2p_manager.send_message_to_peer(scope.local_id, message)

    async def make(self, conversation_id: str, event_type: str, target_message_id: str,
                   data: Dict[str, Any]) -> Dict[str, Any]:
        """Sign, count and send one event of this node's own."""
        try:
            scope = self._scope(conversation_id)
            event = events.sign_event(
                conversation_id=scope.wire_id,
                event_type=event_type,
                target_message_id=target_message_id,
                data=data,
                actor_node_id=self._my_id(),
            )
            outcome = self._apply(scope, event, self._author_of(scope))
        except events.EventRefused as e:
            return {"status": "error", "message": str(e)}
        if outcome == events.APPLIED:
            await self._send(scope, [event])
            await self.service.local_api.broadcast_event("message_event_applied", {
                "conversation_id": scope.local_id,
                "event": event,
                "verification": events.event_verdict(event),
            })
        return {"status": "success", "outcome": outcome, "event": event}

    def state(self, conversation_id: str) -> Dict[str, Any]:
        try:
            scope = self._scope(conversation_id)
            return {"status": "success", "conversation_id": conversation_id, **self.store(scope).state()}
        except events.EventRefused as e:
            return {"status": "error", "message": str(e)}

    # -- a peer that was away -----------------------------------------------

    async def send_winners(self, peer_id: str, conversation_id: str) -> None:
        """Hand a connected peer every event that still wins a key, once per link, in as many frames as it takes.

        A frame that fails leaves the pair unmarked: the next connect sends all of them again, and those the
        peer already has count as duplicates there.
        """
        if (peer_id, conversation_id) in self._sent_to:
            return
        try:
            scope = self._scope(conversation_id)
            winners = self.store(scope).all_events()
        except events.EventRefused:
            return
        if not winners:
            return
        self._sent_to.add((peer_id, conversation_id))
        try:
            for part in frames_of(winners):
                await self.service.p2p_manager.send_message_to_peer(peer_id, {
                    "command": COMMAND,
                    "payload": {"conversation_id": scope.wire_id, "events": part},
                })
        except Exception as e:  # noqa: BLE001 - a link that dropped is retried at the next connect
            self._sent_to.discard((peer_id, conversation_id))
            logger.debug("Could not send events of %s to %s: %s", conversation_id, peer_id[:20], e)

    def forget_disconnected(self, connected: Set[str]) -> None:
        """A peer that came back needs the winners again."""
        self._sent_to = {pair for pair in self._sent_to if pair[0] in connected}
