"""Group knowledge: which groups' approved commits a turn may read (ADR-056).

A group's approved knowledge commits live in `conversations/<group folder>/knowledge/`
and are indexed into the agents the group lists under this node, keyed
`group/<group_id>/<file>` (index_keys.group_key). Who reads them is Decision 4, and it
branches on where the turn is, not on its class: ADR-048 classes a group of this node's
own nodes as the owner, and on class alone one such group would read another's.

- A turn in group X (message_source "group") reads X's knowledge when this node is in
  X's members and the agent is listed under this node in X's agents map; never another
  group's. A Discord bridge group reads none.
- The owner's doors (ui, telegram_owner, external_agent) read every group whose agents
  map lists the agent under this node, while include_group_knowledge is true; they do
  not ask for this node in members.
- Any other turn reads none.

Every gate reads this node's own metadata.json, as every group gate does.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

log = logging.getLogger(__name__)

KNOWLEDGE_DIR_NAME = "knowledge"


def conversations_dir() -> Path:
    """`<DPC home>/conversations`, resolved now (tests move the home)."""
    from dpc_protocol.paths import dpc_home
    return dpc_home() / "conversations"


def group_metadata(store_dir: Path) -> Optional[Dict[str, Any]]:
    """The group's metadata.json with a string group_id, else None (missing, broken)."""
    try:
        with open(store_dir / "metadata.json", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or not isinstance(meta.get("group_id"), str) or not meta["group_id"]:
        return None
    return meta


def lists_agent(meta: Dict[str, Any], this_node_id: Optional[str], agent_id: str) -> bool:
    """The group's agents map lists this agent under this node. Fails closed."""
    agents = meta.get("agents")
    if not isinstance(agents, dict) or not agents or not this_node_id or not agent_id:
        return False
    ids = agents.get(this_node_id)
    return isinstance(ids, list) and agent_id in ids


def _canonical(base: Path, folder: Path, group_id: str) -> bool:
    """Is `folder` the one store every reader resolves for this group id?"""
    from dpc_client_core import conversation_paths
    if not conversation_paths.is_store_dir_name(folder.name, group_id):
        return False
    try:
        return conversation_paths.resolve_store_dir(base, group_id).resolve() == folder.resolve()
    except ValueError:
        return False


def iter_groups(base: Optional[Path] = None) -> Iterator[Tuple[str, Path, Dict[str, Any]]]:
    """(group id, store dir, metadata) of every group conversation on this node."""
    base = base if base is not None else conversations_dir()
    try:
        dirs = sorted(d for d in base.iterdir() if d.is_dir())
    except OSError:
        return
    for d in dirs:
        if not d.name.lower().startswith("group-"):
            continue
        meta = group_metadata(d)
        if meta is None or not _canonical(base, d, meta["group_id"]):
            continue
        yield meta["group_id"], d, meta


def groups_listing_agent(this_node_id: Optional[str], agent_id: str,
                         base: Optional[Path] = None) -> List[Tuple[str, Path]]:
    """(group id, knowledge dir) of every group whose agents map lists this agent under
    this node: the groups whose knowledge is indexed into the agent."""
    return [(gid, d / KNOWLEDGE_DIR_NAME) for gid, d, meta in iter_groups(base)
            if lists_agent(meta, this_node_id, agent_id)]


def group_knowledge_files(knowledge_dir: Path) -> List[Path]:
    """The top-level .md files of a group's knowledge folder: what is indexed and read."""
    if not knowledge_dir.is_dir():
        return []
    return [f for f in sorted(knowledge_dir.iterdir())
            if f.is_file() and f.suffix.lower() == ".md"]


def readable_groups(message_source: Optional[str], conversation_id: Optional[str], *,
                    this_node_id: Optional[str], agent_id: str,
                    include_group_knowledge: bool = True,
                    base: Optional[Path] = None) -> frozenset:
    """The group ids whose knowledge this turn may read (Decision 4)."""
    from .agent import is_owner_caller
    base = base if base is not None else conversations_dir()
    if message_source == "group":
        if not isinstance(conversation_id, str) or not conversation_id.startswith("group-"):
            return frozenset()
        from dpc_client_core import conversation_paths
        try:
            store = conversation_paths.resolve_store_dir(base, conversation_id)
        except ValueError:
            return frozenset()
        meta = group_metadata(store)
        if meta is None or meta["group_id"] != conversation_id:
            return frozenset()
        if meta.get("is_discord_bridge"):
            return frozenset()
        members = meta.get("members")
        if not this_node_id or not isinstance(members, list) or this_node_id not in members:
            return frozenset()
        if not lists_agent(meta, this_node_id, agent_id):
            return frozenset()
        return frozenset({conversation_id})
    if is_owner_caller(message_source):
        if not include_group_knowledge:
            return frozenset()
        return frozenset(gid for gid, _ in groups_listing_agent(this_node_id, agent_id, base))
    return frozenset()


def _store_of(resolved: Path, base: Optional[Path] = None) -> Optional[Tuple[Path, Tuple[str, ...]]]:
    """(conversations base, path parts under it) when `resolved` is under a group's
    `knowledge/` folder (or is it), else None. Structural only: no metadata read."""
    base = (base if base is not None else conversations_dir()).resolve()
    try:
        rel = resolved.relative_to(base).parts
    except ValueError:
        return None
    if len(rel) < 2 or not rel[0].lower().startswith("group-") or rel[1].lower() != KNOWLEDGE_DIR_NAME:
        return None
    return base, rel


def in_group_knowledge(resolved: Path, base: Optional[Path] = None) -> bool:
    """Is `resolved` a group's knowledge folder or inside one? Agents never write there
    (Decision 7, C1: a group commit is made by a vote, not by an agent)."""
    return _store_of(resolved, base) is not None


def holds_group_knowledge(resolved: Path, base: Optional[Path] = None) -> bool:
    """Is `resolved` a folder a group's knowledge folder lies under, within the DPC home
    (the home, conversations/, or a group's folder)? A git repository there would write
    into it."""
    base = (base if base is not None else conversations_dir()).resolve()
    if resolved in (base, base.parent):
        return any(True for _ in base.glob(f"group-*/{KNOWLEDGE_DIR_NAME}"))
    if resolved.parent == base and resolved.name.lower().startswith("group-"):
        return (resolved / KNOWLEDGE_DIR_NAME).exists()
    return False


def group_of_knowledge_path(resolved: Path, base: Optional[Path] = None) -> Optional[str]:
    """The group id whose knowledge folder holds `resolved` (any depth), read from the
    folder's metadata.json; None when it is not in one or the folder names no group."""
    found = _store_of(resolved, base)
    if found is None:
        return None
    root, rel = found
    folder = root / rel[0]
    meta = group_metadata(folder)
    if meta is None or not _canonical(root, folder, meta["group_id"]):
        return None
    return meta["group_id"]


def readable_group_file(resolved: Path, open_groups: Optional[frozenset],
                        base: Optional[Path] = None) -> bool:
    """May a turn with these open groups read `resolved` as group knowledge? Only a
    top-level .md of the knowledge folder of an open group, what the indexer admits."""
    if not open_groups:
        return False
    found = _store_of(resolved, base)
    if found is None:
        return False
    _root, rel = found
    if len(rel) != 3 or not rel[2].lower().endswith(".md"):
        return False
    group_id = group_of_knowledge_path(resolved, base)
    return group_id is not None and group_id in open_groups
