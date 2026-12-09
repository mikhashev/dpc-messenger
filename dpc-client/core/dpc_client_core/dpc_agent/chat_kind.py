"""The kind of a chat, and the class of a turn in it (ADR-049 Decision 1).

Mike, 2026-12-09 (#82): the owner sees three kinds of chat — a 1:1 chat with an agent, a
personal group (he, his nodes and his agents) and a group with other nodes, where the
firewall's rules decide. A turn's class (ADR-048: owner, other node, stranger) follows from
the kind by one table, so the header that names the kind and the layers a turn may see are
read from the same answer. 1:1 and a personal group are two kinds of one class; that is why
the label is the kind, not the class (Johnny #107, Zcode #110).

A chat group may carry its own mark, `audience` (`private` / `shared`), in that chat's
`settings.json` on this node only: never in the group record, so a `GROUP_SYNC` cannot carry
it (Decision 2). The mark sets the kind of a group that is not a Discord bridge; it is
trust, not security, since peers change the roster the mark was set for.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

# The kinds, code words only (ADR-049 Decision 1's table).
PERSONAL_CHAT = "personal_chat"                    # the owner's doors: ui, telegram_owner, external_agent
PERSONAL_GROUP = "personal_group"                  # every member this node or an own node, or marked private
GROUP_WITH_OTHER_NODES = "group_with_other_nodes"  # anyone else in it, marked shared, or not readable
DISCORD_BRIDGE = "discord_bridge"                  # a group bridged to Discord, whatever its mark
STRANGER_CHAT = "stranger"                         # telegram, discord, no source, anything unknown
CHAT_KINDS = (PERSONAL_CHAT, PERSONAL_GROUP, GROUP_WITH_OTHER_NODES, DISCORD_BRIDGE, STRANGER_CHAT)

AUDIENCE_KEY = "audience"
AUDIENCE_VALUES = ("private", "shared")


def class_of_kind(kind: str) -> str:
    """The turn class (ADR-048) of a chat of this kind; an unknown kind is a stranger's."""
    from .agent import OTHER_NODE_TURN, OWNER_TURN, STRANGER_TURN
    return {
        PERSONAL_CHAT: OWNER_TURN,
        PERSONAL_GROUP: OWNER_TURN,
        GROUP_WITH_OTHER_NODES: OTHER_NODE_TURN,
        DISCORD_BRIDGE: OTHER_NODE_TURN,
    }.get(kind, STRANGER_TURN)


def chat_kind(message_source: Optional[str], group: Optional[Any] = None,
              this_node_id: Optional[str] = None, own_nodes: Optional[Any] = None,
              audience: Optional[str] = None) -> str:
    """The kind of the chat a turn runs in.

    The owner's doors are a personal chat. A group bridged to Discord is a Discord bridge
    whatever its mark. Any other group takes its `audience` mark when it has one; without
    a mark it is personal only when every member is this node or an own node, and a group
    that cannot be found, has no roster or whose node is unknown is a group with other
    nodes (fail closed). Anything else is a stranger's.
    """
    from .agent import is_owner_caller
    if is_owner_caller(message_source):
        return PERSONAL_CHAT
    if message_source != "group":
        return STRANGER_CHAT
    if group is None:
        return GROUP_WITH_OTHER_NODES
    if getattr(group, "is_discord_bridge", False):
        return DISCORD_BRIDGE
    if audience == "private":
        return PERSONAL_GROUP
    if audience == "shared":
        return GROUP_WITH_OTHER_NODES
    members = set(getattr(group, "members", None) or [])
    if not this_node_id or not members:
        return GROUP_WITH_OTHER_NODES
    if members <= {this_node_id} | set(own_nodes or ()):
        return PERSONAL_GROUP
    return GROUP_WITH_OTHER_NODES


def _settings_path(conversation_id: str) -> Optional[Path]:
    from dpc_protocol.paths import dpc_home
    from dpc_client_core import conversation_paths
    try:
        store = conversation_paths.resolve_store_dir(dpc_home() / "conversations", conversation_id)
    except (OSError, ValueError) as exc:
        log.debug("No conversation folder for %s: %s", conversation_id, exc)
        return None
    return store / "settings.json"


def chat_audience(conversation_id: Optional[str]) -> Optional[str]:
    """The chat's `audience` mark from its settings.json, or None (no mark, no file, a
    value that is not `private` or `shared`, an unreadable file)."""
    if not conversation_id:
        return None
    path = _settings_path(conversation_id)
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("The audience of %s could not be read (%s); the roster decides", conversation_id, exc)
        return None
    value = data.get(AUDIENCE_KEY) if isinstance(data, dict) else None
    return value if value in AUDIENCE_VALUES else None


def set_chat_audience(conversation_id: str, audience: Optional[str]) -> None:
    """Write the chat's mark (`private`, `shared`, or None to remove it) into its
    settings.json, keeping every other key; written to a temporary file and moved, so a
    failed write leaves the old file whole. Raises ValueError for any other value."""
    if audience not in AUDIENCE_VALUES and audience is not None:
        raise ValueError(f"audience must be one of {AUDIENCE_VALUES} or empty, not {audience!r}")
    path = _settings_path(conversation_id)
    if path is None:
        raise ValueError(f"no conversation folder for {conversation_id!r}")
    data: dict = {}
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    if audience is None:
        data.pop(AUDIENCE_KEY, None)
    else:
        data[AUDIENCE_KEY] = audience
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    log.info("Chat %s: audience set to %s", conversation_id, audience or "none (the roster decides)")


def _node_groups_of(node_id: str, node_groups: Any) -> list:
    """The names of the node groups that list `node_id` (comment keys skipped)."""
    names = []
    for name, ids in (node_groups or {}).items():
        if isinstance(name, str) and not name.startswith("_") and isinstance(ids, (list, tuple, set)):
            if node_id in ids:
                names.append(name)
    return names


def node_open_layers(node_id: str, rules: Any, node_groups: Any) -> frozenset:
    """The agent layers a node may be shown (ADR-049 Decision 3): those every node group
    listing it allows by `"memory_layers:<layer>": "allow"`, less any its own entry in
    `nodes.<id>` denies. A node in no node group may be shown nothing; a node's own entry
    narrows and never widens."""
    from ..firewall import AGENT_LAYER_ENTRY, AGENT_LAYERS
    rules = rules if isinstance(rules, dict) else {}
    names = _node_groups_of(node_id, node_groups)
    if not names:
        return frozenset()
    allowed = set(AGENT_LAYERS)
    for name in names:
        entries = (rules.get("groups") or {}).get(name) or {}
        allowed &= {layer for layer in AGENT_LAYERS
                    if isinstance(entries, dict) and entries.get(f"{AGENT_LAYER_ENTRY}:{layer}") == "allow"}
    own_entries = (rules.get("nodes") or {}).get(node_id) or {}
    if isinstance(own_entries, dict):
        allowed -= {layer for layer in AGENT_LAYERS
                    if own_entries.get(f"{AGENT_LAYER_ENTRY}:{layer}") == "deny"}
    return frozenset(allowed)


def room_open_layers(marked_shared: Any, group: Optional[Any], this_node_id: Optional[str],
                     own_nodes: Any, audience: Optional[str], rules: Any,
                     node_groups: Any) -> frozenset:
    """The layers a turn of a group with other nodes opens (ADR-049 Decision 3, Mike's C):
    the layers the agent marks `shared`, narrowed by every node that is not this node or
    an own node. A Discord bridge, a group that cannot be found and an empty roster open
    nothing; a group of own nodes marked `shared` has no other node to ask, and the
    agent's marks alone decide there."""
    if group is None or getattr(group, "is_discord_bridge", False):
        return frozenset()
    members = set(getattr(group, "members", None) or [])
    if not members:
        return frozenset()
    others = members - {this_node_id} - set(own_nodes or ())
    opened = set(marked_shared or ())
    if not others:
        return frozenset(opened) if audience == "shared" else frozenset()
    for node in others:
        opened &= node_open_layers(node, rules, node_groups)
        if not opened:
            break
    return frozenset(opened)


# What skills a turn may see (ADR-049 Decision 6), code words only.
SKILLS_ALL = "all"              # the owner's class: every skill
SKILLS_SHAREABLE = "shareable"  # a room whose node groups allow it: skills marked shareable
SKILLS_NONE = "none"            # a stranger, or a room whose node groups do not


def node_allows_shareable_skills(node_id: str, rules: Any, node_groups: Any) -> bool:
    """Whether every node group listing the node holds `"skills:shareable": "allow"` and
    its own `nodes.<id>` entry does not deny it; a node in no node group is shown none."""
    from ..firewall import SHAREABLE_SKILLS_ENTRY
    rules = rules if isinstance(rules, dict) else {}
    names = _node_groups_of(node_id, node_groups)
    if not names:
        return False
    for name in names:
        entries = (rules.get("groups") or {}).get(name) or {}
        if not isinstance(entries, dict) or entries.get(SHAREABLE_SKILLS_ENTRY) != "allow":
            return False
    own_entries = (rules.get("nodes") or {}).get(node_id) or {}
    return not (isinstance(own_entries, dict) and own_entries.get(SHAREABLE_SKILLS_ENTRY) == "deny")


def room_skill_visibility(turn_class: str, group: Optional[Any], this_node_id: Optional[str],
                          own_nodes: Any, audience: Optional[str], rules: Any,
                          node_groups: Any) -> str:
    """SKILLS_ALL, SKILLS_SHAREABLE or SKILLS_NONE for a turn (ADR-049 Decision 6, Mike #112:
    by default nobody has access). The other-node class sees the skills marked shareable
    only when every other node in the room allows them; a Discord bridge, an unknown group
    and an empty roster see none; a group of own nodes marked `shared` has no other node to
    ask and sees the shareable ones."""
    from .agent import OWNER_TURN, OTHER_NODE_TURN
    if turn_class == OWNER_TURN:
        return SKILLS_ALL
    if turn_class != OTHER_NODE_TURN or group is None or getattr(group, "is_discord_bridge", False):
        return SKILLS_NONE
    members = set(getattr(group, "members", None) or [])
    if not members:
        return SKILLS_NONE
    others = members - {this_node_id} - set(own_nodes or ())
    if not others:
        return SKILLS_SHAREABLE if audience == "shared" else SKILLS_NONE
    if all(node_allows_shareable_skills(n, rules, node_groups) for n in others):
        return SKILLS_SHAREABLE
    return SKILLS_NONE
