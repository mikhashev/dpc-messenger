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


def unreadable_group_stores(base: Optional[Path] = None) -> bool:
    """Is there a live group folder holding knowledge whose metadata.json cannot be read?
    iter_groups skips it, so the rows of its group would look deleted."""
    from dpc_client_core import conversation_paths
    base = base if base is not None else conversations_dir()
    try:
        dirs = [d for d in base.iterdir() if d.is_dir()]
    except OSError:
        return False
    for d in dirs:
        name = d.name.lower()
        if (name.startswith("group-") and not conversation_paths.is_merged_or_retired(name)
                and (d / KNOWLEDGE_DIR_NAME).is_dir() and group_metadata(d) is None):
            return True
    return False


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


def _frontmatter_text(text: str) -> Tuple[str, str]:
    """(frontmatter, body) of a commit file; ("", text) when it has none."""
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---\n", 4)
    if end == -1:
        return "", text
    return text[4:end], text[end + 5:].lstrip("\n")


def _frontmatter_list(frontmatter: str, key: str) -> List[str]:
    """The `  - item` lines under a top-level `key:` line. The commit_integrity
    parser keeps no list opened by a bare `key:`, so approved_by is read here."""
    items: List[str] = []
    inside = False
    for line in frontmatter.split("\n"):
        if inside:
            if line.startswith("  - "):
                items.append(line[4:].strip().strip('"'))
                continue
            if line.startswith("  ") and line.strip() == "[]":
                continue
            inside = False
        if line.rstrip() == f"{key}:":
            inside = True
    return items


def list_commits(knowledge_dir: Path) -> List[Dict[str, Any]]:
    """The commits of a group's knowledge folder for the Group knowledge list
    (ADR-056 Decision 9): topic, timestamp, author, approved_by, commit_id, path;
    newest first, by (timestamp, commit_id) as the chain orders them."""
    from dpc_protocol.commit_integrity import parse_markdown_with_frontmatter
    from dpc_client_core.consensus_manager import _instant
    found: List[Tuple[Any, str, Dict[str, Any]]] = []
    for path in group_knowledge_files(knowledge_dir):
        try:
            meta, _ = parse_markdown_with_frontmatter(path)
            frontmatter, _ = _frontmatter_text(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("Group knowledge file %s could not be read: %s", path.name, e)
            continue
        commit_id = str(meta.get("commit_id") or "")
        if not commit_id:
            continue
        timestamp = meta.get("timestamp", "")
        found.append((_instant(timestamp), commit_id, {
            "commit_id": commit_id,
            "topic": str(meta.get("topic", "")),
            "timestamp": str(timestamp),
            "author": str(meta.get("author", "")),
            "approved_by": _frontmatter_list(frontmatter, "approved_by"),
            "file_name": path.name,
            "path": str(path),
        }))
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [entry for _, _, entry in found]


def read_commit(knowledge_dir: Path, commit_id: str) -> Optional[Dict[str, Any]]:
    """One commit of a group's knowledge folder: its path and markdown body (the
    frontmatter left out, the list shows it). None when no top-level file of the
    folder carries this commit id, or the file resolves outside the folder."""
    from dpc_client_core.consensus_manager import find_commit_file
    from dpc_client_core.conversation_paths import is_file_inside
    if not isinstance(commit_id, str) or not commit_id.startswith("commit-"):
        return None
    path = find_commit_file(knowledge_dir, commit_id)
    if path is None or path.suffix.lower() != ".md" or not is_file_inside(path, [knowledge_dir]):
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as e:  # ValueError: a file that is not UTF-8
        log.warning("Group knowledge file %s could not be read: %s", path.name, e)
        return None
    _, body = _frontmatter_text(text)
    return {"commit_id": commit_id, "file_name": path.name, "path": str(path), "content": body}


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
    """Is `resolved` a folder a group's knowledge folder lies under, or may come to lie
    under: conversations/, a group's folder, the DPC home or any folder above it? A git
    repository there would write into it. Structural, so a group whose first commit is
    still to come is covered too (Anti's review)."""
    base = (base if base is not None else conversations_dir()).resolve()
    if resolved == base or resolved in base.parents:
        return True
    return resolved.parent == base and resolved.name.lower().startswith("group-")


def holds_closed_group_knowledge(resolved: Path, open_groups: frozenset,
                                 base: Optional[Path] = None, *,
                                 above_home: bool = False) -> bool:
    """Does a walk of `resolved` (a recursive grep, a git read of a repository there)
    reach the knowledge folder of a group not in `open_groups`? conversations/, a
    group's folder and the DPC home count; a folder above the home only with
    `above_home` (a git repository spanning the home), not for a shell command, where
    the user's home is an everyday working directory. A folder the group id cannot be
    read for counts as closed."""
    base = (base if base is not None else conversations_dir()).resolve()
    if resolved in (base, base.parent) or (above_home and resolved in base.parents):
        candidates = list(base.glob(f"group-*/{KNOWLEDGE_DIR_NAME}"))
    elif resolved.parent == base and resolved.name.lower().startswith("group-"):
        candidates = [resolved / KNOWLEDGE_DIR_NAME]
    else:
        return False
    for knowledge in candidates:
        if not knowledge.is_dir():
            continue
        meta = group_metadata(knowledge.parent)
        if meta is None or meta["group_id"] not in open_groups:
            return True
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
    top-level .md of the knowledge folder of an open group, what the indexer admits, and
    that folder itself (a recursive listing names it)."""
    if not open_groups:
        return False
    found = _store_of(resolved, base)
    if found is None:
        return False
    _root, rel = found
    if len(rel) != 2 and (len(rel) != 3 or not rel[2].lower().endswith(".md")):
        return False
    group_id = group_of_knowledge_path(resolved, base)
    return group_id is not None and group_id in open_groups
