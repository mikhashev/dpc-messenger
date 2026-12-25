"""
Group chat manager for persistent group metadata.

Handles create, join, leave, delete, and sync operations for group chats.
Group metadata is stored as individual JSON files in ~/.dpc/conversations/{group_id}/.
Legacy location ~/.dpc/groups/ is supported for migration.
"""

import hashlib
import json
import logging
import re
import uuid
import shutil
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone
from dataclasses import dataclass, asdict, field

from dpc_client_core import conversation_paths
from dpc_client_core.action_ledger import record_and_log
from dpc_client_core.agent_profiles import clean_marks
from dpc_client_core.conversation_monitor import BOUNDARY_CLOCK_SKEW, parse_moment

logger = logging.getLogger(__name__)

# The shape `create_group` writes: `group-` and 12 lowercase hex characters.
GROUP_ID_RE = re.compile(r"group-[0-9a-f]{12}")


def is_valid_group_id(value) -> bool:
    """Whether `value` is a group id as `create_group` writes it, and nothing more.

    A group id names the group's folder under `conversations/`, and a peer
    chooses the id it puts in GROUP_CREATE, GROUP_SYNC or a group FILE_OFFER.
    Anything else could name another conversation's folder — `dpc-node-<peer>`,
    `agent_001`, an upper-case copy of a real group's id (Windows and macOS fold
    case, and the store lookup compares case-insensitively everywhere), or a
    prefix that matches `<id>-<slug>` — which GROUP_DELETE from the same peer
    then removed with `shutil.rmtree`; and a relative or absolute id let the
    legacy `groups/<id>.json` clean-up unlink a file outside `groups/`.
    `re.fullmatch`, so a trailing newline does not pass.
    """
    return isinstance(value, str) and GROUP_ID_RE.fullmatch(value) is not None


def _knowledge_files(knowledge: Path) -> List[Path]:
    """The top-level .md files of a group's knowledge folder: what was indexed."""
    try:
        return [f for f in sorted(knowledge.iterdir())
                if f.is_file() and f.suffix.lower() == ".md"]
    except OSError:
        return []


def _note_effort(group_id: str, old: Optional[str], new: Optional[str], source: str) -> None:
    """A transition. Call only where `new` is the value the room ends up holding."""
    if old == new:
        return
    logger.info(
        "Group %s reasoning_effort %s -> %s (%s)",
        group_id, old or "none", new or "none", source,
    )


def _marker_refusal(marker: Any) -> Optional[str]:
    """Why a session marker cannot be taken, or None when it can.

    The same rule a peer's live-history boundary meets: a moment, and not
    further ahead of our clock than BOUNDARY_CLOCK_SKEW. A marker past that
    would sort after every genuine reset and refuse them all.
    """
    moment = parse_moment(marker)
    if moment is None:
        return "it is not a readable moment"
    if moment > datetime.now(timezone.utc) + BOUNDARY_CLOCK_SKEW:
        return "it lies in the future"
    return None


def _marker_counts(marker: Any) -> bool:
    """A stored marker that may outrank another: readable and not in the future."""
    return bool(marker) and _marker_refusal(marker) is None


@dataclass
class GroupMetadata:
    """Metadata for a group chat."""
    group_id: str
    name: str
    topic: str = ""
    created_by: str = ""
    created_at: str = ""
    members: List[str] = field(default_factory=list)
    agents: Dict[str, List[str]] = field(default_factory=dict)
    agent_names: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # node -> agent id -> what the node says of that agent: that it is one, and whether it may be written to directly
    agent_profiles: Dict[str, Dict[str, Dict[str, Any]]] = field(default_factory=dict)
    version: int = 1
    is_discord_bridge: bool = False
    reasoning_effort: Optional[str] = None

    # When the group last agreed to start over, and the votes that agreed it.
    # ADR-038 Q3: a reset used to be a message, and a node that missed the
    # message kept its history and handed it back at the next sync, undoing the
    # reset with nobody noticing. As a field it is a fact about the group — a
    # returning node reads the boundary and clears what predates it.
    #
    # The evidence travels inside the marker rather than beside it, because the
    # votes that authorised the reset live in the history the reset destroys.
    # Anyone can therefore check the marker while holding nothing older than it.
    session_started_at: Optional[str] = None
    session_reset_evidence: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GroupMetadata":
        return cls(
            group_id=data["group_id"],
            name=data["name"],
            topic=data.get("topic", ""),
            created_by=data.get("created_by", ""),
            created_at=data.get("created_at", ""),
            members=data.get("members", []),
            agents=data.get("agents", {}),
            agent_names=data.get("agent_names", {}),
            agent_profiles=clean_marks(data.get("agent_profiles"), data.get("agents")),
            version=data.get("version", 1),
            is_discord_bridge=data.get("is_discord_bridge", False),
            reasoning_effort=data.get("reasoning_effort"),
            session_started_at=data.get("session_started_at"),
            session_reset_evidence=data.get("session_reset_evidence"),
        )


class GroupManager:
    """
    Manages group chat metadata: create, join, leave, delete, sync, persist.

    Storage (v0.21.0): ~/.dpc/conversations/{group_id}/metadata.json
    Legacy storage: ~/.dpc/groups/{group_id}.json (supported for migration)
    Deleted groups registry: ~/.dpc/groups/deleted_registry.json
    """

    MAX_MEMBERS = 20

    def __init__(self, dpc_home: Path, node_id: str):
        self.dpc_home = dpc_home
        self.node_id = node_id
        self.groups_dir = dpc_home / "groups"  # Legacy, kept for deleted_registry
        self.conversations_dir = dpc_home / "conversations"  # New unified location
        self._groups: Dict[str, GroupMetadata] = {}
        self._deleted_groups: Dict[str, Dict[str, str]] = {}  # group_id -> {deleted_at, deleted_by}
        self._deleted_registry_path = self.groups_dir / "deleted_registry.json"
        # node_id -> group ids it was removed from while offline, owed a GROUP_SYNC
        self._removed_while_offline: Dict[str, List[str]] = {}
        self._removal_registry_path = self.groups_dir / "removal_registry.json"

    @staticmethod
    def _slugify(name: str) -> str:
        """Convert a display name to a filesystem-safe slug.

        Delegates to `conversation_paths`, which is now the only definition —
        this used to be a second copy kept in step by a comment.
        """
        return conversation_paths.slugify(name)

    def _get_conversation_dir(self, group_id: str) -> Path:
        """Get the conversation folder path for a group.

        Uses {group_id}-{slug} format when group has a name,
        matching conversation_monitor._get_conversation_dir().

        Args:
            group_id: Group ID

        Returns:
            Path to ~/.dpc/conversations/{group_id}-{slug}/ or ~/.dpc/conversations/{group_id}/

        The name only decides where a *new* store goes. An existing one wins,
        whatever it is called — this method used to return the slugged path the
        moment a name appeared, and `_save_group` then created that folder,
        which is precisely how one group ended up with its history in a folder
        nothing wrote to again.
        """
        group = self._groups.get(group_id)
        display_name = group.name if group else None
        return conversation_paths.resolve_store_dir(
            self.conversations_dir, group_id, display_name
        )

    def _get_group_metadata_path(self, group_id: str) -> Path:
        """Get path to group metadata file.

        Args:
            group_id: Group ID

        Returns:
            Path to ~/.dpc/conversations/{group_id}/metadata.json
        """
        return self._get_conversation_dir(group_id) / "metadata.json"

    def _get_legacy_group_path(self, group_id: str) -> Path:
        """Get legacy path to group metadata file (for migration).

        Args:
            group_id: Group ID

        Returns:
            Path to ~/.dpc/groups/{group_id}.json
        """
        return self.groups_dir / f"{group_id}.json"

    def load_from_disk(self):
        """Load all group metadata files from disk.

        Loads from new location (~/.dpc/conversations/{group_id}/metadata.json).
        Also checks legacy location (~/.dpc/groups/{group_id}.json) and migrates.
        """
        loaded = 0
        migrated = 0

        # First, check for legacy groups that need migration
        if self.groups_dir.exists():
            for legacy_file in self.groups_dir.glob("*.json"):
                # Skip registry files and standalone history files (migrated alongside metadata)
                if (
                    legacy_file.name in ("deleted_registry.json", "removal_registry.json")
                    or legacy_file.stem.endswith("_history")
                ):
                    continue

                try:
                    # Extract group_id from filename (e.g., "group-abc123.json" -> "group-abc123")
                    group_id = legacy_file.stem
                    if not is_valid_group_id(group_id):
                        logger.warning(
                            "Skipping legacy group file %s: %r is not a valid group id",
                            legacy_file.name,
                            group_id,
                        )
                        continue
                    new_path = self._get_group_metadata_path(group_id)

                    # If new location doesn't exist, migrate
                    if not new_path.exists():
                        logger.info("Migrating group %s from legacy location", group_id)
                        new_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(legacy_file), str(new_path))
                        migrated += 1

                    # Also migrate history file if it exists
                    legacy_history = self.groups_dir / f"{group_id}_history.json"
                    if legacy_history.exists():
                        new_history_path = self._get_conversation_dir(group_id) / "history.json"
                        if not new_history_path.exists():
                            shutil.move(str(legacy_history), str(new_history_path))
                            logger.debug("Migrated history file for group %s", group_id)

                except Exception as e:
                    logger.error("Error migrating group file %s: %s", legacy_file, e)

        # Load from new location
        if self.conversations_dir.exists():
            for conv_dir in self.conversations_dir.iterdir():
                # Only process directories that look like group IDs.
                # Exclude legacy _history-suffixed dirs, merged and retired folders.
                if (
                    not conv_dir.is_dir()
                    or not conv_dir.name.startswith("group-")
                    or conv_dir.name.endswith("_history")
                    or conversation_paths.is_merged_or_retired(conv_dir.name)
                ):
                    continue

                metadata_file = conv_dir / "metadata.json"
                if not metadata_file.exists():
                    continue

                try:
                    with open(metadata_file, "r") as f:
                        data = json.load(f)
                    if "group_id" not in data:
                        logger.warning(
                            "Skipping %s: not a valid group metadata file (missing group_id)",
                            metadata_file
                        )
                        continue
                    group = GroupMetadata.from_dict(data)
                    if not is_valid_group_id(group.group_id):
                        logger.warning(
                            "Skipping %s: %r is not a valid group id",
                            metadata_file,
                            group.group_id,
                        )
                        continue
                    if not conversation_paths.is_store_dir_name(conv_dir.name, group.group_id):
                        logger.warning(
                            "Skipping %s: group_id %r does not match folder %s",
                            metadata_file,
                            group.group_id,
                            conv_dir.name,
                        )
                        continue
                    _note_effort(group.group_id, None, group.reasoning_effort, "read from disk at startup")
                    self._groups[group.group_id] = group
                    loaded += 1
                except Exception as e:
                    logger.error("Error loading group file %s: %s", metadata_file, e)

        if loaded:
            logger.info("Loaded %d groups from disk", loaded)
        if migrated:
            logger.info("Migrated %d groups from legacy location", migrated)

        # Load deleted groups registry (v0.20.0) - kept in groups dir
        self._load_deleted_registry()
        self._load_removal_registry()

    def _save_group(self, group_id: str):
        """Save a single group metadata file to disk.

        Saves to ~/.dpc/conversations/{group_id}/metadata.json
        """
        group = self._groups.get(group_id)
        if not group:
            return

        try:
            metadata_path = self._get_group_metadata_path(group_id)
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            with open(metadata_path, "w") as f:
                json.dump(group.to_dict(), f, indent=2)
            logger.debug("Saved group %s to %s", group_id, metadata_path)
        except Exception as e:
            logger.error("Error saving group %s: %s", group_id, e)

    def _delete_group_file(self, group_id: str):
        """Delete entire conversation folder for a group.

        This removes metadata, history, and all files received in this group.
        """
        # A group held from before `is_valid_group_id` (e.g. a peer node id,
        # `agent_001`, a prefix such as `dpc-node` or `group`, an upper-case
        # alias of a real group id, or a traversal path) must never match
        # another conversation's folder via `existing_store_dirs` or unlink
        # outside `groups/`. Callers still drop it from `_groups`.
        if not is_valid_group_id(group_id):
            logger.warning("Not deleting files for invalid group id %r", group_id)
            return

        try:
            # Every store folder, not just the canonical one: a group split
            # across two by the old name-dependent path would otherwise leave
            # half of itself behind, and that half would become the store again
            # the next time the group was re-created. Merged and retired folders
            # (`….merged-<date>`, `….retired-<date>`) are deliberately left: they
            # are named as backups, not as the group, and they exist to survive
            # exactly this kind of sweep.
            base_resolved = self.conversations_dir.resolve()
            # Read before the folders go: the agents whose indexes hold this
            # group's rows, and the files those rows name (ADR-056 D8).
            agent_ids = self._agents_under_this_node(group_id)
            forgotten: List[str] = []
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
            for conv_dir in conversation_paths.existing_store_dirs(
                self.conversations_dir, group_id
            ):
                if (
                    conv_dir.is_symlink()
                    or (hasattr(conv_dir, "is_junction") and conv_dir.is_junction())
                    or conv_dir.resolve().parent != base_resolved
                ):
                    logger.warning(
                        "Not deleting %s for group %s: symlink or outside conversations dir",
                        conv_dir,
                        group_id,
                    )
                    continue
                agent_ids |= self._agents_in_metadata(conv_dir)
                knowledge = conv_dir / "knowledge"
                try:
                    names = [f.name for f in _knowledge_files(knowledge)]
                    holds_commits = knowledge.is_dir() and any(knowledge.rglob("*.md"))
                except OSError as e:
                    logger.warning("Group %s: knowledge/ in %s not readable: %s",
                                   group_id, conv_dir.name, e)
                    names, holds_commits = [], True  # keep it rather than delete unread
                # Counted before anything is removed: a delete that fails half-way
                # (a locked file on Windows) must still drop the rows (Anti's review).
                forgotten.extend(names)
                try:
                    if holds_commits and conversation_paths.retire_group_knowledge(
                            conv_dir, stamp) is None:
                        # The commits could not be moved out. Retire the whole folder
                        # under the retired name instead and empty it but for them: left
                        # under its live name it would stay the group's store, and a
                        # group re-created with this id would chain onto its commits
                        # (Zcode's review). If even that fails, nothing is deleted.
                        retired = conversation_paths.retire_orphan(
                            conv_dir, stamp, conversation_paths.RETIRED_MARKER)
                        if retired is None:
                            logger.error(
                                "Group %s: knowledge/ could not be retired; %s is kept whole "
                                "and stays a store of the group", group_id, conv_dir.name)
                            continue
                        for child in list(retired.iterdir()):
                            if child.name == "knowledge":
                                continue
                            if child.is_dir() and not child.is_symlink():
                                shutil.rmtree(child)
                            else:
                                child.unlink()
                        logger.warning("Group %s: %s retired whole as %s, its knowledge kept",
                                       group_id, conv_dir.name, retired.name)
                        continue
                    shutil.rmtree(conv_dir)
                except OSError as e:
                    logger.error("Group %s: folder %s not fully deleted: %s",
                                 group_id, conv_dir.name, e)
                    continue
                logger.info(
                    "Deleted conversation folder %s for group %s", conv_dir.name, group_id
                )
            self._forget_group_rows(group_id, agent_ids, forgotten)

            # Also clean up legacy files if they still exist (shouldn't after migration)
            legacy_file = self._get_legacy_group_path(group_id)
            if legacy_file.exists():
                legacy_file.unlink()
                logger.debug("Deleted legacy group file for %s", group_id)

            legacy_history = self.groups_dir / f"{group_id}_history.json"
            if legacy_history.exists():
                legacy_history.unlink()
                logger.debug("Deleted legacy history file for group %s", group_id)

        except Exception as e:
            logger.error("Error deleting group files for %s: %s", group_id, e)

    def _agents_under_this_node(self, group_id: str) -> set:
        """The agent ids the held group lists under this node."""
        group = self._groups.get(group_id)
        ids = (group.agents or {}).get(self.node_id) if group else None
        return {a for a in ids if isinstance(a, str)} if isinstance(ids, list) else set()

    def _agents_in_metadata(self, conv_dir: Path) -> set:
        """The agent ids a store's metadata.json lists under this node: what the
        indexer read when it wrote the group's rows."""
        try:
            with open(conv_dir / "metadata.json", encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            return set()
        agents = meta.get("agents") if isinstance(meta, dict) else None
        ids = agents.get(self.node_id) if isinstance(agents, dict) else None
        return {a for a in ids if isinstance(a, str)} if isinstance(ids, list) else set()

    def _forget_group_rows(self, group_id: str, agent_ids: set, file_names: List[str]) -> None:
        """Drop the group's rows from these agents' indexes (ADR-056 D8), so no hint
        points at a file that has left the group folder.

        Queued on each agent's index writer and not waited for: the callers run on
        the event loop, and a wait there would stop it for as long as that agent's
        queue is busy. Besides the files just retired, any key the index still holds
        under `group/<id>/` goes too (a file deleted earlier by hand).
        """
        from dpc_client_core.dpc_agent.index_keys import GROUP_PREFIX, group_key
        from dpc_client_core.dpc_agent.index_writer import writer_for

        agents_dir = self.dpc_home / "agents"
        named = {group_key(group_id, n) for n in file_names}
        prefix = f"{GROUP_PREFIX}/{group_id}/"
        for agent_id in sorted(agent_ids):
            # An agents map comes from a synced roster: only a plain folder name.
            if not agent_id or Path(agent_id).name != agent_id or agent_id in (".", ".."):
                continue
            agent_root = agents_dir / agent_id
            index_dir = agent_root / "state" / "memory_index"
            if not index_dir.is_dir():
                continue

            def _forget(agent_root=agent_root, index_dir=index_dir) -> int:
                from dpc_client_core.dpc_agent.index_meta import read_meta
                from dpc_client_core.dpc_agent.indexing_pipeline import forget_in_index
                hashes = read_meta(index_dir / "index_meta.json").get("file_hashes")
                held = {k for k in hashes if isinstance(k, str) and k.startswith(prefix)} \
                    if isinstance(hashes, dict) else set()
                keys = sorted(named | held)
                if not keys:
                    return 0
                return forget_in_index(agent_root, keys)

            def _done(future, agent_id=agent_id) -> None:
                try:
                    removed = future.result()
                except Exception as e:
                    logger.warning("Group %s rows not removed from %s's index: %s",
                                   group_id, agent_id, e)
                    return
                if removed:
                    logger.info("Removed %d row(s) of group %s from %s's index",
                                removed, group_id, agent_id)

            writer_for(index_dir).submit(_forget).add_done_callback(_done)

    # --- Deleted Groups Registry (v0.20.0) ---

    def _load_deleted_registry(self):
        """Load deleted groups registry from disk."""
        if not self._deleted_registry_path.exists():
            return

        try:
            with open(self._deleted_registry_path, "r") as f:
                data = json.load(f)
            self._deleted_groups = data.get("deleted_groups", {})
            if self._deleted_groups:
                logger.info("Loaded %d deleted group IDs from registry", len(self._deleted_groups))
        except Exception as e:
            logger.error("Error loading deleted registry: %s", e)

    def _save_deleted_registry(self):
        """Save deleted groups registry to disk."""
        try:
            self.groups_dir.mkdir(parents=True, exist_ok=True)
            with open(self._deleted_registry_path, "w") as f:
                json.dump({
                    "version": 1,
                    "deleted_groups": self._deleted_groups
                }, f, indent=2)
            logger.debug("Saved deleted groups registry (%d entries)", len(self._deleted_groups))
        except Exception as e:
            logger.error("Error saving deleted registry: %s", e)

    def mark_group_deleted(self, group_id: str, deleted_by: str):
        """Add a group to the deleted registry.

        Args:
            group_id: Group that was deleted
            deleted_by: Node ID of the user who deleted it
        """
        self._deleted_groups[group_id] = {
            "deleted_at": datetime.now(timezone.utc).isoformat(),
            "deleted_by": deleted_by
        }
        self._save_deleted_registry()
        logger.info("Marked group %s as deleted by %s", group_id, deleted_by)

    def is_group_deleted(self, group_id: str) -> bool:
        """Check if a group has been deleted.

        Args:
            group_id: Group ID to check

        Returns:
            True if group is in deleted registry
        """
        return group_id in self._deleted_groups

    def get_deleted_group_ids(self) -> List[str]:
        """Get list of all deleted group IDs.

        Returns:
            List of group IDs that have been deleted
        """
        return list(self._deleted_groups.keys())

    # --- Removals a node has not heard of yet ---
    #
    # A node removed while offline learns it only from the next GROUP_SYNC we
    # send it. Kept on disk, so a restart in between does not turn the news
    # back into a refusal (REMOVING-AN-OFFLINE-MEMBER-QUEUES-NOTHING...).

    def _load_removal_registry(self):
        if not self._removal_registry_path.exists():
            return
        try:
            with open(self._removal_registry_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            owed = data.get("removed_while_offline", {})
            self._removed_while_offline = {
                str(node): [str(g) for g in groups]
                for node, groups in owed.items() if isinstance(groups, list)
            }
        except Exception as e:
            logger.error("Error loading removal registry: %s", e)

    def _save_removal_registry(self):
        try:
            self.groups_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._removal_registry_path.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "removed_while_offline": self._removed_while_offline}, f, indent=2)
            tmp.replace(self._removal_registry_path)
        except Exception as e:
            logger.error("Error saving removal registry: %s", e)

    def note_removed_while_offline(self, group_id: str, node_id: str) -> None:
        groups = self._removed_while_offline.setdefault(node_id, [])
        if group_id not in groups:
            groups.append(group_id)
            self._save_removal_registry()

    def removals_owed_to(self, node_id: str) -> List[str]:
        """Groups `node_id` was removed from while offline and has not been told."""
        return list(self._removed_while_offline.get(node_id, []))

    def forget_removal(self, group_id: str, node_id: str) -> None:
        groups = self._removed_while_offline.get(node_id)
        if not groups or group_id not in groups:
            return
        groups.remove(group_id)
        if not groups:
            del self._removed_while_offline[node_id]
        self._save_removal_registry()

    def create_group(self, name: str, topic: str, member_node_ids: List[str]) -> GroupMetadata:
        """
        Create a new group chat.

        Args:
            name: Group display name
            topic: Group topic/description
            member_node_ids: List of member node IDs (creator is auto-included)

        Returns:
            Created GroupMetadata
        """
        group_id = f"group-{uuid.uuid4().hex[:12]}"

        # Ensure creator is in members
        members = list(member_node_ids)
        if self.node_id not in members:
            members.insert(0, self.node_id)

        if len(members) > self.MAX_MEMBERS:
            raise ValueError(f"Group cannot exceed {self.MAX_MEMBERS} members")

        group = GroupMetadata(
            group_id=group_id,
            name=name.strip(),
            topic=topic.strip(),
            created_by=self.node_id,
            created_at=datetime.now(timezone.utc).isoformat(),
            members=members,
            version=1,
        )

        self._groups[group_id] = group
        self._save_group(group_id)
        logger.info("Created group '%s' (%s) with %d members", name, group_id, len(members))
        return group

    def set_node_agents(self, group_id: str, node_id: str, agent_ids: List[str],
                        agent_names: Dict[str, str] = None,
                        agent_profiles: Dict[str, Dict[str, Any]] = None):
        """Set the list of agents a node has in this group."""
        group = self._groups.get(group_id)
        if not group:
            return
        group.agents[node_id] = agent_ids
        if agent_names:
            group.agent_names[node_id] = agent_names
        if agent_profiles is not None:
            group.agent_profiles[node_id] = {aid: p for aid, p in agent_profiles.items() if aid in agent_ids}
        group.version += 1
        self._save_group(group_id)
        record_and_log(
            logger,
            who=node_id or "local",
            surface="p2p",
            action="group_set_node_agents",
            target=group_id,
            outcome="ok",
            meta={"agent_ids": list(agent_ids), "version": group.version},
        )

    def update_topic(self, group_id: str, topic: str) -> Optional[GroupMetadata]:
        """Update a group's topic/description."""
        group = self._groups.get(group_id)
        if not group:
            return None
        group.topic = topic
        group.version += 1
        self._save_group(group_id)
        record_and_log(
            logger,
            who="local",
            surface="p2p",
            action="group_update_topic",
            target=group_id,
            outcome="ok",
            meta={"version": group.version, "topic_len": len(topic or "")},
        )
        return group

    def update_name(self, group_id: str, name: str) -> Optional[GroupMetadata]:
        """Rename a group. The id, which names the folders, stays."""
        group = self._groups.get(group_id)
        if not group:
            return None
        group.name = name
        group.version += 1
        self._save_group(group_id)
        record_and_log(
            logger,
            who="local",
            surface="p2p",
            action="group_update_name",
            target=group_id,
            outcome="ok",
            meta={"version": group.version, "name_len": len(name or "")},
        )
        return group

    def set_group_reasoning_effort(self, group_id: str, effort: Optional[str]) -> Optional[GroupMetadata]:
        """Set (or clear, when effort is None) a group's reasoning_effort override."""
        group = self._groups.get(group_id)
        if not group:
            return None
        _note_effort(group_id, group.reasoning_effort, effort, "set by command")
        group.reasoning_effort = effort
        # No version bump: the effort is a local knob, apply_sync discards the
        # value a peer carries, so a bump would only let an older roster outrank
        # a newer one at the next sync.
        self._save_group(group_id)
        return group

    def get_group(self, group_id: str) -> Optional[GroupMetadata]:
        """Get group metadata by ID."""
        return self._groups.get(group_id)

    def get_all_groups(self) -> List[GroupMetadata]:
        """Get all groups this node belongs to."""
        return list(self._groups.values())

    def get_groups_for_peer(self, node_id: str) -> List[GroupMetadata]:
        """The groups this node and that peer are both in.

        "Both" is the part that was missing, and it is what a removed node needs:
        after it learns the roster that leaves it out, the creator is still in the
        group and the group would still be advertised to it — one refusal per
        reconnect, for ever. Its only caller is the on-connect sync loop, which
        has always meant *shared* rather than *theirs*.
        """
        return [
            g for g in self._groups.values()
            if node_id in g.members and self.node_id in g.members
        ]

    @staticmethod
    def roster_change_refusal(group: GroupMetadata, requester_node_id: str, node_id: str,
                              removing: bool) -> Optional[str]:
        """Why `requester_node_id` may not add or remove `node_id`, or None when it may.

        The roster is the creator's (ADR-038 part 1). One exception: a member
        removing itself, which is what GROUP_LEAVE is, needs nobody's leave,
        except the creator, which cannot leave (Mike's call, 2026-10-23). A group
        with an empty `created_by` has no creator, so nobody else changes it.

        The one owner of this rule: `service.roster_refusal` only words its
        answer for the UI, so the screen and the module cannot disagree.
        """
        if removing and node_id == requester_node_id:
            if node_id == group.created_by:
                return "the creator cannot remove itself; it deletes the group instead"
            return None
        if not group.created_by:
            return "the group has no creator, so nobody changes its roster"
        if requester_node_id != group.created_by:
            return f"only the creator {group.created_by} changes members"
        return None

    def add_member(self, group_id: str, node_id: str,
                   requester_node_id: str) -> Optional[GroupMetadata]:
        """
        Add a member to a group.

        Args:
            requester_node_id: The node asking for the change; only the
                creator may add (ADR-038 part 1).

        Returns:
            Updated GroupMetadata, or None if the group is not found or the
            requester may not change its roster
        """
        group = self._groups.get(group_id)
        if not group:
            logger.warning("Cannot add member: group %s not found", group_id)
            return None
        reason = self.roster_change_refusal(group, requester_node_id, node_id, removing=False)
        if reason:
            logger.warning("Refusing to add %s to group %s for %s: %s",
                           node_id, group_id, requester_node_id, reason)
            return None

        if node_id in group.members:
            logger.debug("Node %s already in group %s", node_id, group_id)
            return group

        if len(group.members) >= self.MAX_MEMBERS:
            raise ValueError(f"Group cannot exceed {self.MAX_MEMBERS} members")

        group.members.append(node_id)
        group.version += 1
        self._save_group(group_id)
        # Back in the roster: the invitation itself carries the news now.
        self.forget_removal(group_id, node_id)
        logger.info("Added %s to group %s (v%d)", node_id, group_id, group.version)
        return group

    def remove_member(self, group_id: str, node_id: str,
                      requester_node_id: str) -> Optional[GroupMetadata]:
        """
        Remove a member from a group.

        Args:
            requester_node_id: The node asking for the change: the creator, or
                the member itself when it leaves (GROUP_LEAVE).

        Returns:
            Updated GroupMetadata, or None if the group is not found or the
            requester may not make this change
        """
        group = self._groups.get(group_id)
        if not group:
            logger.warning("Cannot remove member: group %s not found", group_id)
            return None
        reason = self.roster_change_refusal(group, requester_node_id, node_id, removing=True)
        if reason:
            logger.warning("Refusing to remove %s from group %s for %s: %s",
                           node_id, group_id, requester_node_id, reason)
            return None

        if node_id not in group.members:
            logger.debug("Node %s not in group %s", node_id, group_id)
            return group

        group.members.remove(node_id)
        group.version += 1
        self._save_group(group_id)
        logger.info("Removed %s from group %s (v%d)", node_id, group_id, group.version)
        return group

    def delete_group(self, group_id: str, requester_node_id: str) -> bool:
        """
        Delete a group (creator-only).

        Args:
            group_id: Group to delete
            requester_node_id: Node ID requesting deletion

        Returns:
            True if deleted, False if not found or unauthorized
        """
        group = self._groups.get(group_id)
        if not group:
            logger.warning("Cannot delete: group %s not found", group_id)
            return False

        if group.created_by != requester_node_id:
            logger.warning(
                "Unauthorized delete attempt on %s by %s (creator: %s)",
                group_id, requester_node_id, group.created_by,
            )
            return False

        self._delete_group_file(group_id)
        del self._groups[group_id]

        # v0.20.0: Add to deleted registry for offline member sync
        self.mark_group_deleted(group_id, requester_node_id)

        logger.info("Deleted group %s by creator %s", group_id, requester_node_id)
        return True

    def leave_group(self, group_id: str) -> bool:
        """
        Leave a group (removes self from members, deletes local copy).

        Returns:
            True if left successfully
        """
        group = self._groups.get(group_id)
        if not group:
            return False

        # The creator cannot leave: it would take the roster's only owner with
        # it, and no ownership transfer exists (Mike's call, 2026-10-23). It
        # deletes the group instead.
        if group.created_by == self.node_id:
            logger.warning(
                "Refusing to leave group %s: this node is its creator; delete it instead",
                group_id,
            )
            return False

        if self.node_id in group.members:
            group.members.remove(self.node_id)

        self._delete_group_file(group_id)
        del self._groups[group_id]
        logger.info("Left group %s", group_id)
        return True

    @staticmethod
    def _content_hash(group: GroupMetadata) -> str:
        """Deterministic hash of the sync-relevant metadata fields.

        Used to break equal-version ties in apply_sync: both nodes evaluate
        the same symmetric rule, so exactly one side accepts the other's copy.
        """
        payload = "|".join((
            group.name,
            group.topic,
            json.dumps(sorted(group.members)),
            json.dumps(group.agents, sort_keys=True),
            json.dumps(group.agent_names, sort_keys=True),
        ))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def set_session_marker(
        self, group_id: str, started_at: str, evidence: Optional[Dict[str, Any]] = None
    ) -> Optional[GroupMetadata]:
        """Record that the group agreed to start over at `started_at`.

        Any participant may set it — ADR-038 authority table — because the fact
        is the quorum, not the announcement. That is what closes the liveness
        hole the ADR describes: the initiator can die between the last vote and
        `NEW_SESSION_RESULT`, and any node that saw the quorum still writes the
        same boundary.

        Idempotent, and that is the property doing the work: two nodes writing
        the same reset produce the same marker, so there is nothing to reconcile.
        An older marker never displaces a newer one.
        """
        group = self._groups.get(group_id)
        if not group:
            return None
        reason = _marker_refusal(started_at)
        if reason:
            logger.warning(
                "Refusing session marker %r for %s set by this node: %s",
                started_at, group_id, reason,
            )
            return None
        # Moments, not strings. A stored marker that is unreadable or lies in
        # the future blocks nothing: it is what a poisoned sync left behind.
        if _marker_counts(group.session_started_at) and (
            parse_moment(group.session_started_at) >= parse_moment(started_at)
        ):
            return None

        group.session_started_at = started_at
        group.session_reset_evidence = evidence
        group.version += 1
        self._save_group(group_id)
        logger.info(
            "Session marker for %s set to %s (v%d)", group_id, started_at, group.version
        )
        return group

    def _marker_survives_sync(
        self, local: Optional[GroupMetadata], remote: GroupMetadata,
        sender_node_id: Optional[str] = None,
    ) -> None:
        """Keep whichever session boundary is later, whatever the version says.

        Version ordering answers "who wrote last", which is not the same
        question. A peer that has not heard about the reset syncs a record with
        no marker at all and, on a higher version, would erase ours — and with
        it the only thing telling a returning node what to clear.

        A carried marker that is not a moment, or lies further ahead of our
        clock than BOUNDARY_CLOCK_SKEW, is refused: the record keeps the
        receiver's own marker (none when it has none), so the refusal never
        resets what the receiver already holds.
        """
        carried = remote.session_started_at
        if carried:
            reason = _marker_refusal(carried)
            if reason:
                logger.warning(
                    "Refusing session marker %r for %s from %s: %s",
                    carried, remote.group_id, sender_node_id or "an unnamed sender", reason,
                )
                remote.session_started_at = local.session_started_at if local else None
                remote.session_reset_evidence = local.session_reset_evidence if local else None
                return
        if not local or not _marker_counts(local.session_started_at):
            return
        if carried and parse_moment(carried) >= parse_moment(local.session_started_at):
            return
        remote.session_started_at = local.session_started_at
        remote.session_reset_evidence = local.session_reset_evidence

    def _creator_pin_holds(self, local: Optional[GroupMetadata], remote: GroupMetadata,
                           sender_node_id: Optional[str]) -> bool:
        """ADR-038 part 1: `created_by` is fixed at first sight, never from the wire.

        An empty `created_by` on a copy we hold (a file written before the
        field existed) is pinned like any other value: such a group has no
        creator, so nobody may change its roster, and no record may name one.
        Taking the first non-empty value instead would hand the roster to
        whichever member claimed it first — the very rewrite the pin exists
        to stop.
        """
        if local is None or remote.created_by == local.created_by:
            return True
        logger.warning(
            "Refusing group record for %s from %s: it names creator %s, the creator pinned here is %s",
            remote.group_id, sender_node_id or "an unnamed sender",
            remote.created_by or "(none)", local.created_by or "(none)",
        )
        return False

    def _first_sight_from_its_creator(self, local: Optional[GroupMetadata], remote: GroupMetadata,
                                      sender_node_id: Optional[str]) -> bool:
        """A group this node does not hold is taken only from the creator it names.

        The record that creates our copy also fixes the pin, so it must not come
        from a node naming somebody else as creator: an outsider could otherwise
        enrol us in a group "Alice created", with a roster of its choosing, and
        every later record from Alice would then be judged against it. An empty
        `created_by` keeps its old meaning, a group with no creator, and is not
        refused here (that copy's roster is frozen by the pin instead). A sender
        that cannot be named is not the creator.
        """
        if local is not None or not remote.created_by or remote.created_by == sender_node_id:
            return True
        logger.warning(
            "Refusing group record for %s from %s: this node does not hold the group, and the "
            "record names creator %s, not its sender",
            remote.group_id, sender_node_id or "an unnamed sender", remote.created_by,
        )
        return False

    def _roster_from_its_owner(self, local: Optional[GroupMetadata], remote: GroupMetadata,
                               sender_node_id: Optional[str]) -> None:
        """Keep our `members` unless the record comes from the creator.

        The roster belongs to the creator (ADR-038). Without signatures the
        only author a receiver can name is the node that sent the record, so a
        roster that differs from ours is taken only from the creator itself;
        from anybody else the record goes on with our `members`, and its other
        fields still ride its version. Before the version rule, so a refused
        roster cannot win the equal-version tie-break either.
        """
        if local is None or (sender_node_id and sender_node_id == local.created_by):
            return
        if sorted(remote.members) == sorted(local.members):
            return
        logger.warning(
            "Not applying the roster change for %s from %s: only the creator %s changes members "
            "(kept %d, offered %d)",
            remote.group_id, sender_node_id or "an unnamed sender",
            local.created_by or "(none)", len(local.members), len(remote.members),
        )
        remote.members = list(local.members)

    def _name_from_its_owner(self, local: Optional[GroupMetadata], remote: GroupMetadata,
                             sender_node_id: Optional[str]) -> None:
        """Keep our `name` unless the record comes from the creator, who alone renames
        (`update_group_name`); from anybody else the rest of the record goes on without it."""
        if local is None or remote.name == local.name:
            return
        if sender_node_id and sender_node_id == local.created_by:
            return
        logger.warning(
            "Not renaming %s as %s asks: only the creator %s renames a group",
            remote.group_id, sender_node_id or "an unnamed sender", local.created_by or "(none)",
        )
        remote.name = local.name

    def _agent_marks_from_their_owners(self, local: Optional[GroupMetadata], remote: GroupMetadata,
                                       sender_node_id: Optional[str]) -> None:
        """Take a node's `agent_profiles` slot from that node alone.

        Another node's copy of a slot is used only where we hold none, so a mark still
        reaches a member with no direct link to the agent's node; our own slot is never
        taken from a peer.
        """
        if local is None:
            return
        slots = dict(local.agent_profiles)
        if sender_node_id and sender_node_id != self.node_id:
            slots.pop(sender_node_id, None)
        for node_id, slot in remote.agent_profiles.items():
            if node_id != self.node_id and node_id not in slots:
                slots[node_id] = slot
        remote.agent_profiles = clean_marks(slots, remote.agents)

    def _senders_own_marks(self, local: GroupMetadata, remote: GroupMetadata,
                           sender_node_id: Optional[str]) -> Optional[GroupMetadata]:
        """Take the sender's own `agent_profiles` slot from a record that is otherwise not applied.

        Only its node changes a slot, so its copy is the newest whatever the record's version
        says, as the creator's roster and name are; a member that changed something else at the
        same moment would otherwise keep the old marks. Our copy when that changed it, else None.
        """
        if not sender_node_id:
            return None
        slot = clean_marks(remote.agent_profiles, local.agents).get(sender_node_id, {})
        if slot == local.agent_profiles.get(sender_node_id, {}):
            return None
        local.agent_profiles[sender_node_id] = slot
        local.version += 1
        self._save_group(local.group_id)
        logger.info(
            "Took %s's own agent marks for %s from a record of v%d (bumped to v%d)",
            sender_node_id[:20], local.group_id, remote.version, local.version,
        )
        return local

    def apply_sync(
        self, remote_group: Dict[str, Any], sender_node_id: Optional[str] = None,
    ) -> Optional[GroupMetadata]:
        """
        Apply a GROUP_SYNC from a remote peer. Highest version wins; equal
        versions with divergent content are resolved by content-hash tie-break
        (higher hash wins on both sides, the accepting side bumps the version
        so the next sync propagates the winner).

        Before that: a record for a group not held here is refused when it
        names a creator other than its sender, a record naming another creator
        than the pinned one is refused whole, `members` and `name` are taken
        only from the creator, and a node's `agent_profiles` only from that
        node. At equal versions a roster or a name the creator sends wins
        outright, so its copy and a member's cannot stay split by the hash.
        A node's own marks are taken from its record of any version, alone
        when the rest of that record is not.

        Args:
            remote_group: Group metadata dict from remote peer
            sender_node_id: The transport sender: the only author an unsigned
                record has. None is treated as not the creator.

        Returns:
            Updated GroupMetadata if applied, None if the local copy is kept
        """
        remote = GroupMetadata.from_dict(remote_group)

        local = self._groups.get(remote.group_id)
        if local is None and not is_valid_group_id(remote.group_id):
            # First sight is the only door a peer has into `_groups`; past it the
            # id names folders. A group already held here was checked when it came.
            logger.warning(
                "Refusing a group record from %s: %r is not a group id",
                str(sender_node_id)[:20], remote.group_id,
            )
            return None
        if not self._first_sight_from_its_creator(local, remote, sender_node_id):
            return None
        if not self._creator_pin_holds(local, remote, sender_node_id):
            return None
        self._roster_from_its_owner(local, remote, sender_node_id)
        self._name_from_its_owner(local, remote, sender_node_id)
        self._agent_marks_from_their_owners(local, remote, sender_node_id)
        # Not an arrow. What a sync does here is discard the value it carried and
        # keep the local one, so a transition would name a state the room never
        # entered — the first version of this line did exactly that, and its own
        # test asserted the opposite value two lines further down.
        carried = remote.reasoning_effort
        remote.reasoning_effort = local.reasoning_effort if local else None
        if carried != remote.reasoning_effort:
            logger.info(
                "Group %s: a sync carried reasoning_effort %s, kept %s",
                remote.group_id, carried or "none", remote.reasoning_effort or "none",
            )
        if local is None and remote.reasoning_effort is None:
            logger.info(
                "Group %s arrived by sync with no local copy — reasoning_effort starts empty",
                remote.group_id,
            )
        self._marker_survives_sync(local, remote, sender_node_id)
        if local and local.version > remote.version:
            if (sender_node_id and sender_node_id == local.created_by
                    and (sorted(remote.members) != sorted(local.members)
                         or remote.name != local.name)):
                # The creator is the only node that changes `members` and `name`,
                # so its copy holds the newest of both whatever its version says. A
                # member's copy can outrun it on other fields — a removed node's
                # own agents change, carried by a third member, did exactly that
                # in Ark's three-hop case — and the version rule alone would then
                # keep the removed node here. Only these two are taken; the rest
                # of our newer copy stays, and the bump carries the result on.
                local.members = list(remote.members)
                local.name = remote.name
                if not self._senders_own_marks(local, remote, sender_node_id):
                    local.version += 1
                    self._save_group(local.group_id)
                logger.info(
                    "Applied the creator's roster and name for %s from an older record "
                    "(remote v%d < local v%d, bumped to v%d)",
                    local.group_id, remote.version, local.version - 1, local.version,
                )
                return local
            logger.debug(
                "Ignoring GROUP_SYNC for %s: local v%d > remote v%d",
                remote.group_id, local.version, remote.version,
            )
            return self._senders_own_marks(local, remote, sender_node_id)

        if local and local.version == remote.version:
            local_hash = self._content_hash(local)
            remote_hash = self._content_hash(remote)
            if local_hash == remote_hash:
                return self._senders_own_marks(local, remote, sender_node_id)
            creators_own = (
                bool(sender_node_id) and sender_node_id == local.created_by
                and (sorted(remote.members) != sorted(local.members)
                     or remote.name != local.name)
            )
            if creators_own or remote_hash > local_hash:
                remote.version += 1
                self._groups[remote.group_id] = remote
                self._save_group(remote.group_id)
                logger.info(
                    "Applied GROUP_SYNC tie-break for %s (v%d, %s, bumped to v%d)",
                    remote.group_id, local.version,
                    "the creator's roster or name wins" if creators_own else "remote hash wins",
                    remote.version,
                )
                return remote
            logger.debug(
                "Keeping local copy for %s on v%d tie (local hash wins)",
                remote.group_id, local.version,
            )
            return self._senders_own_marks(local, remote, sender_node_id)

        # Accept remote version
        self._groups[remote.group_id] = remote
        self._save_group(remote.group_id)
        logger.info(
            "Applied GROUP_SYNC for %s (v%d -> v%d)",
            remote.group_id,
            local.version if local else 0,
            remote.version,
        )
        return remote

    def handle_group_deleted(self, group_id: str, deleted_by: str = None):
        """Handle GROUP_DELETE from creator — remove local copy.

        Args:
            group_id: Group that was deleted
            deleted_by: Node ID of the creator who deleted it (optional, for registry)
        """
        if group_id in self._groups:
            # Get creator info before deleting
            if not deleted_by:
                deleted_by = self._groups[group_id].created_by

            self._delete_group_file(group_id)
            del self._groups[group_id]

            # v0.20.0: Add to deleted registry
            if deleted_by:
                self.mark_group_deleted(group_id, deleted_by)

            logger.info("Removed group %s (deleted by creator)", group_id)
