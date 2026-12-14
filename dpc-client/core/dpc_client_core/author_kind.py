"""Who wrote a record, as far as this node can tell when the record arrives.

One question, asked once: is this sender an external agent of the group —
registered under an `ext:` tag of the node it runs on? The answer is stored on
the record as its `author_kind` when it is "external agent", and nothing else
needs storing: every other kind (human, agent, node) is read off `sender_type`
when the line is rendered (`dpc_agent/context.py`, `history_prefix`). Stored
once, so that a tag removed later does not relabel old lines, and never read
off the wire: the key is this node's own, unsigned, and a peer must not be
able to plant a label in this node's prompt.

Three places ask, each where the group's registrations are at hand: the live
group path when a member's post arrives (`GroupTextHandler`), the two history
routes when a batch arrives (the merge callback their handlers give the
monitor), and this node's own send path (`CoreService.send_group_agent_message`)
— a bridge posts through the local API, so on the node it runs on its record
is written here first, and it must carry the same fact here that it carries on
every peer.

This module imports nothing from `dpc_client_core` at import time: the handler
modules and the service both import it.
"""

from typing import Any, Dict, Optional

EXTERNAL_AGENT = "external agent"


def external_tags_of(group, node_id) -> set:
    """The lower-cased display parts of the `ext:` tags `node_id` registered in
    `group` (`group.agents[node_id]`): the names an external harness may post
    under there."""
    from dpc_client_core.service import EXTERNAL_AGENT_PREFIX

    tags = (getattr(group, "agents", None) or {}).get(node_id) or []
    return {str(tag)[len(EXTERNAL_AGENT_PREFIX):].lower()
            for tag in tags if isinstance(tag, str) and tag.startswith(EXTERNAL_AGENT_PREFIX)}


def arrival_author_kind(group, sender_node_id, sender_name, sender_type) -> Optional[str]:
    """"external agent" when the group registers the record's sender as an
    `ext:` agent of the author's node, else None.

    The name rule is `external_agents_to_wake`'s (service.py): a sender is an
    external agent when the lower-cased display part of an `ext:` tag matches
    the lower-cased sender name — asked of the tags the AUTHOR's node
    registered (`group.agents[sender_node_id]`), which is where an external
    harness runs. Asked at arrival and answered once: the answer is stored on
    the record as its `author_kind`, and a tag removed later does not relabel
    old lines. Only an agent post can be one — a human's record keeps the kind
    its `sender_type` names even where a display name collides with a tag.
    """
    if sender_type != "agent":
        return None
    if (sender_name or "").lower() in external_tags_of(group, sender_node_id):
        return EXTERNAL_AGENT
    return None


def merge_stamp_for(group) -> Any:
    """The callback a history handler hands `merge_history` (`author_kind_of`):
    one function answering the writer's kind of each arriving record from the
    group's registrations as this node holds them at the batch's arrival. The
    monitor knows what a group is not; the handler does, and this is the seam
    between the two. `group` may be None: then nothing is an external agent."""
    def kind_of(record: Dict[str, Any]) -> Optional[str]:
        return arrival_author_kind(
            group, record.get("sender_node_id"), record.get("sender_name"),
            record.get("sender_type"))
    return kind_of
