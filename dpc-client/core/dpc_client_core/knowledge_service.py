"""
KnowledgeService — PCM/consensus lifecycle and conversation knowledge management.

Extracted from service.py as part of the Grand Refactoring (Phase 1b).
See docs/decisions/001-service-split.md for rationale.

Responsibilities:
- PCMCore wrapper (personal context load/save)
- ConsensusManager lifecycle and all consensus callbacks
- Conversation monitor creation and management
- Knowledge commit proposal, voting, and revision flows
- Auto-knowledge-detection toggle
- AI agent voting and proposal evaluation
- Broadcasting commit results and context-updated events to peers

NOT in scope (stays in service.py or other handlers):
- get_conversation_history — mixed concern (voice transcriptions + agent history)
- _resolve_agent_token_limit — generic agent helper
- send_ai_query — top-level inference orchestration (injected as callable)
- _broadcast_to_peers / _broadcast_to_group — general P2P helpers (injected)
- _compute_context_hash — uses CoreService device_context (injected as callable)
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .consensus_manager import (
    ConsensusManager, _instant, find_commit_file, group_knowledge_dir, is_group_commit,
)
from .conversation_monitor import ConversationMonitor, Message as ConvMessage
from .firewall import get_own_node_group
from . import ai_chats, conversation_paths, knowledge_routing
from dpc_protocol.pcm_core import PCMCore

logger = logging.getLogger(__name__)

# A vote carrying an edit to a proposal other participants vote on (GLOSSARY).
EDIT_REFUSED_REASON = "shared_proposal_not_editable"
CHANGES_NEED_A_COMMENT_MESSAGE = (
    "Write in the comment what to change: a change request without one tells the author nothing."
)
EDIT_REFUSED_MESSAGE = (
    "Other participants vote on this text, so it cannot be edited here: "
    "approve it, reject it, or ask for changes with a comment."
)

CONSENT_TARGET_FIELDS = knowledge_routing.CONSENT_TARGET_FIELDS

NODE_KEY = "node.key"

# How long a deferred vote waits for the records it asked for, before the person is told
# nobody answered.
PENDING_VOTE_TIMEOUT_SECONDS = 90


class KnowledgeService:
    """Manages personal knowledge, consensus voting, and conversation monitoring.

    Owns:
    - pcm_core (PCMCore) — personal context model access
    - consensus_manager (ConsensusManager) — multi-party knowledge voting
    - conversation_monitors (shared dict ref) — per-conversation monitor registry


    Injected dependencies:
    - llm_manager, local_api, p2p_manager, settings — shared service references
    - conversation_monitors, peer_metadata — shared dicts (CoreService owns)
    - group_manager, instruction_set — structural references
    - send_ai_query, broadcast_to_peers, broadcast_to_group, compute_context_hash — callables
    """

    def __init__(
        self,
        pcm_core: PCMCore,
        llm_manager,
        local_api,
        p2p_manager,
        settings,
        dpc_home_dir: Path,
        conversation_monitors: Dict,
        peer_metadata: Dict,
        group_manager,
        instruction_set,
        *,
        firewall=None,
        save_firewall_rules: Optional[Callable] = None,
        send_ai_query: Callable,
        broadcast_to_peers: Callable,
        broadcast_to_group: Callable,
        compute_context_hash: Callable,
        history_requests=None,
        username_taken_by: Optional[Callable[[str], Optional[str]]] = None,
    ):
        # Owned state
        self.pcm_core = pcm_core
        self.consensus_manager = ConsensusManager(
            node_id=p2p_manager.node_id,
            pcm_core=self.pcm_core,
        )
        # Shared references (same dict objects as CoreService)
        self.conversation_monitors = conversation_monitors
        self.peer_metadata = peer_metadata

        # Injected dependencies
        self.llm_manager = llm_manager
        self.local_api = local_api
        self.p2p_manager = p2p_manager
        self.settings = settings
        self.dpc_home_dir = dpc_home_dir
        self.group_manager = group_manager
        self.instruction_set = instruction_set
        # Needed to honour human_knowledge_access when a commit is indexed into the
        # agents. Nothing set it before, so the gate below read None and never fired:
        # `L6 reindex skipped` has zero occurrences in any log against 175 reindexes.
        self.firewall = firewall
        # CoreService.save_firewall_rules: the editor's own save, the one the file
        # transfer "always allow" writes through (validation, hot reload, event).
        self._save_firewall_rules = save_firewall_rules
        self._send_ai_query = send_ai_query
        self._broadcast_to_peers_func = broadcast_to_peers
        self._broadcast_to_group_func = broadcast_to_group
        self._compute_context_hash = compute_context_hash
        # The register of history requests this node has made. A response is
        # only merged if it answers one of them, so a vote that asks for the
        # records it is missing has to announce the request through it.
        self.history_requests = history_requests
        # CoreService.username_taken_by: which known peer holds a username
        self._username_taken_by = username_taken_by or (lambda username: None)

        # proposal_id -> a vote that could not be cast because this history
        # does not hold the messages the proposal was extracted from, plus the
        # request sent for exactly those messages. See _defer_vote_for_missing_records.
        self._pending_votes: Dict[str, Dict[str, Any]] = {}

        # proposal_id -> did this node judge the text, or only abstain? Read by
        # the apply path, which signs a commit only for a proposal it judged.
        self._judged_proposals: Dict[str, bool] = {}

        # Results cache for agent store-and-poll (proposal_id → result dict)
        self.pending_results: Dict[str, Dict] = {}

        # Live L6 reindex tasks — see _start_reindex.
        self._reindex_tasks: set = set()

        # conversation_id -> the extraction a press is running — see _running_extractions.
        self._extractions_running: Dict[str, Dict[str, Any]] = {}

        # Register all consensus callbacks on the manager we own
        self.consensus_manager.on_commit_applied = self._on_commit_applied
        self.consensus_manager.on_commit_signed = self._on_commit_signed
        self.consensus_manager.on_commit_ack = self._on_commit_ack
        self.consensus_manager.on_commit_apply_failed = self._on_commit_apply_failed
        self.consensus_manager.on_apply_retransmit = self._on_apply_retransmit
        self.consensus_manager.on_proposal_received = self._on_proposal_received_from_peer
        self.consensus_manager.on_result_broadcast = self._broadcast_commit_result
        self.consensus_manager.on_commit_revision_needed = self._on_commit_revision_needed
        self.consensus_manager.on_vote_received = self._on_vote_received
        self.consensus_manager.on_vote_missing = self._send_own_vote_again
        self.consensus_manager.on_commit_approved = self._on_commit_approved
        self.consensus_manager.on_commit_rejected = self._on_commit_rejected
        self.consensus_manager.peer_proposal_roster = self._local_roster_for_peer_proposal

    # ─────────────────────────────────────────────────────────────
    # Runtime introspection
    # ─────────────────────────────────────────────────────────────

    def get_state(self) -> dict:
        """Agent-readable snapshot of current knowledge service state."""
        active_sessions = len(getattr(self.consensus_manager, 'sessions', {}))
        return {
            "active_consensus_sessions": active_sessions,
            "conversation_monitors": len(self.conversation_monitors),
        }

    # ─────────────────────────────────────────────────────────────
    # P2P broadcast helpers (thin wrappers around injected callables)
    # ─────────────────────────────────────────────────────────────

    async def _broadcast_to_peers(self, message: Dict[str, Any]) -> None:
        await self._broadcast_to_peers_func(message)

    async def _broadcast_to_group(self, group_id: str, message: Dict[str, Any]) -> Any:
        return await self._broadcast_to_group_func(group_id, message)

    async def _broadcast_context_updated_to_peers(self, context_hash: str) -> None:
        """Broadcast CONTEXT_UPDATED to all connected peers after a commit is applied."""
        connected_peers = list(self.p2p_manager.peers.keys())
        if not connected_peers:
            logger.debug("No connected peers to notify of context update")
            return
        logger.info("Broadcasting CONTEXT_UPDATED to %d peer(s)", len(connected_peers))
        for peer_id in connected_peers:
            try:
                message = {
                    "command": "CONTEXT_UPDATED",
                    "payload": {
                        "node_id": self.p2p_manager.node_id,
                        "context_hash": context_hash,
                    },
                }
                await self.p2p_manager.send_message_to_peer(peer_id, message)
                logger.debug("Notified %s of context update", peer_id[:20])
            except Exception as e:
                logger.error("Error notifying %s of context update: %s", peer_id[:20], e, exc_info=True)

    # ─────────────────────────────────────────────────────────────
    # Personal context CRUD
    # ─────────────────────────────────────────────────────────────

    async def get_personal_context(self) -> Dict[str, Any]:
        """Load and return personal context for UI display."""
        try:
            import hashlib
            from dataclasses import asdict
            from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

            context = self.pcm_core.load_context()
            markdown_manager = MarkdownKnowledgeManager()

            for topic_name, topic in context.knowledge.items():
                if topic.markdown_file:
                    filepath = self.dpc_home_dir / topic.markdown_file
                    if filepath.exists():
                        frontmatter, content = markdown_manager.parse_markdown_with_frontmatter(filepath)
                        if 'content_hash' in frontmatter:
                            actual_hash = hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]
                            # str(): a 16-hex-digit hash that happens to contain no
                            # letters is valid YAML for an integer, and the parser
                            # obliges — so two of 265 commits compared str against int
                            # and "mismatched" against their own unchanged content.
                            if actual_hash != str(frontmatter['content_hash']):
                                logger.warning("Content hash mismatch for %s: %s", topic_name, frontmatter['commit_id'])
                        entries = markdown_manager.markdown_to_entries(content)
                        topic.entries = entries
                    else:
                        logger.warning("Markdown file not found: %s", topic.markdown_file)

            return {"status": "success", "context": asdict(context)}
        except Exception as e:
            logger.error("Error loading personal context: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def save_personal_context(self, context_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Save updated personal context from UI editor."""
        try:
            from dpc_protocol.pcm_core import PersonalContext

            from dpc_protocol.username import clean_username

            current = self.pcm_core.load_context()
            if isinstance(current, dict):
                current = PersonalContext.from_dict(current)

            if "username" in (context_dict.get("profile") or {}):
                wanted = context_dict["profile"]["username"]
                refused = self._username_refusal(wanted)
                if refused:
                    return refused
                # Typed case is kept, the leading @ is not part of a username
                context_dict["profile"]["username"] = clean_username(wanted) or ""

            if "profile" in context_dict:
                current.profile.__dict__.update(context_dict["profile"])

            if isinstance(current.metadata, dict):
                current.metadata['last_updated'] = datetime.now(timezone.utc).isoformat()
            else:
                current.metadata.last_updated = datetime.now(timezone.utc).isoformat()

            self.pcm_core.save_context(current)

            if hasattr(self, 'p2p_manager') and self.p2p_manager:
                self.p2p_manager.local_context = current
                await self._announce_profile_names(current.profile)

            new_context_hash = self._compute_context_hash()
            await self.local_api.broadcast_event("personal_context_updated", {
                "message": "Personal context saved successfully",
                "context_hash": new_context_hash
            })

            if hasattr(self, 'p2p_manager') and self.p2p_manager:
                await self._broadcast_context_updated_to_peers(new_context_hash)

            return {"status": "success", "message": "Personal context saved successfully"}
        except Exception as e:
            logger.error("Error saving personal context: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    def _username_refusal(self, username: Any) -> Optional[Dict[str, Any]]:
        """Why this node may not take `username`, as a command's answer, or None."""
        from dpc_protocol.username import username_error

        error = username_error(username)
        if error:
            return {"status": "error", "code": "USERNAME_INVALID", "message": error}
        if self._username_taken_by(username):
            return {"status": "error", "code": "USERNAME_OCCUPIED",
                    "message": "This username is taken by a peer of this node"}
        return None

    async def reload_personal_context(self) -> Dict[str, Any]:
        """Reload personal context from disk. A file edited by hand is checked for its username as saving
        checks it; a refused one leaves the context in use as it was."""
        try:
            from dataclasses import asdict

            context = self.pcm_core.load_context()
            refused = self._username_refusal(getattr(context.profile, "username", None))
            if refused:
                return refused

            if hasattr(self, 'p2p_manager') and self.p2p_manager:
                self.p2p_manager.local_context = context
                await self._announce_profile_names(context.profile)

            await self.local_api.broadcast_event("personal_context_reloaded", {
                "context": asdict(context)
            })

            return {
                "status": "success",
                "message": "Personal context reloaded from disk",
                "context": asdict(context)
            }
        except Exception as e:
            logger.error("Error reloading personal context: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def _announce_profile_names(self, profile) -> None:
        """Take the profile's display name and username into use and tell the connected peers.

        A profile may hold a username and no name: each is announced whether or not the other is set.
        """
        if not profile:
            return
        from dpc_protocol.username import clean_username

        username = clean_username(getattr(profile, "username", None))
        username_changed = username != getattr(self.p2p_manager, "username", None)
        self.p2p_manager.set_username(username)
        if profile.name:
            self.p2p_manager.set_display_name(profile.name)
        if profile.name or username_changed:
            logger.info("Notifying connected peers of name change")
            await self._notify_peers_of_name_change(profile.name or None)

    async def _notify_peers_of_name_change(self, new_name: Optional[str]):
        """Notify all connected peers of name change via HELLO message."""
        from dpc_protocol.protocol import create_hello_message

        connected_peers = list(self.p2p_manager.peers.keys())
        if not connected_peers:
            logger.debug("No connected peers to notify")
            return
        for peer_id in connected_peers:
            try:
                hello_msg = create_hello_message(self.p2p_manager.node_id, new_name, self.p2p_manager.username)
                await self.p2p_manager.send_message_to_peer(peer_id, hello_msg)
                logger.debug("Notified %s of name change: %s", peer_id, new_name)
            except Exception as e:
                logger.error("Error notifying %s of name change: %s", peer_id, e, exc_info=True)

    # ─────────────────────────────────────────────────────────────
    # Telegram bridge helper
    # ─────────────────────────────────────────────────────────────

    def _get_agent_telegram_bridge(self, conversation_id: str):
        """Return the AgentTelegramBridge for an agent conversation, or None."""
        from .managers.agent_telegram_bridge import get_agent_telegram_bridge

        return get_agent_telegram_bridge(self.llm_manager, conversation_id)

    # ─────────────────────────────────────────────────────────────
    # Conversation monitor management
    # ─────────────────────────────────────────────────────────────

    def _build_participants(self, conversation_id: str) -> List[Dict[str, Any]]:
        """Who is in this conversation, as of now.

        Consensus counts votes against this list, so it has to describe the
        conversation at the moment it is asked — not at the moment the monitor
        happened to be constructed.
        """
        if conversation_id == "local_ai" or conversation_id.startswith("ai_"):
            return [
                {"node_id": self.p2p_manager.node_id, "name": "User", "context": "local"},
                {"node_id": conversation_id, "name": "DPC Agent", "context": "ai_agent"},
            ]

        if conversation_id.startswith("group-"):
            group = self.group_manager.get_group(conversation_id)
            if not group:
                return [
                    {"node_id": self.p2p_manager.node_id, "name": "User", "context": "local"}
                ]
            participants = []
            for member_id in group.members:
                if member_id == self.p2p_manager.node_id:
                    participants.append(
                        {"node_id": member_id, "name": "User", "context": "local"}
                    )
                else:
                    participants.append({
                        "node_id": member_id,
                        "name": self.peer_metadata.get(member_id, {}).get("name", member_id),
                        "context": "peer",
                    })
            return participants

        if ai_chats.is_telegram_chat_id(conversation_id):
            # As the Telegram bridge makes it: nobody there has a vote.
            record = ai_chats.read_record(conversation_id) or {}
            chat_id = conversation_id.removeprefix("telegram-")
            return [{"node_id": f"telegram-bot-{chat_id}", "name": record.get("name") or conversation_id}]

        return [
            {"node_id": self.p2p_manager.node_id, "name": "User", "context": "local"},
            {
                "node_id": conversation_id,
                "name": self.peer_metadata.get(conversation_id, {}).get("name", conversation_id),
                "context": "peer",
            },
        ]

    def _local_roster_for_peer_proposal(
        self, conversation_id: str, sender_node_id: str
    ) -> Optional[List[str]]:
        """The voters of a chat a peer's proposal names, from this node's own records.

        None unless this node and the sender share that chat: a group whose
        roster here lists both, or the 1:1 chat with exactly that sender (the
        proposer names it by our node id, as we name it by theirs) when that
        sender is one of the owner's own nodes (ADR-053 point 3). AI, agent,
        Telegram and unknown chats are this node's own and a peer has no say
        in them.
        """
        me = getattr(self.p2p_manager, "node_id", None)
        if not me or not sender_node_id or sender_node_id == me:
            return None
        conversation_id = conversation_id or ""
        if conversation_id.startswith("group-"):
            group = self.group_manager.get_group(conversation_id) if self.group_manager else None
            members = list(getattr(group, "members", None) or ())
            if me in members and sender_node_id in members:
                return members
            return None
        if conversation_id == me:
            # ADR-053 point 3: a 1:1 proposal counts only from one of the owner's own nodes
            # (the node's own node group and the agents' `own_node_group`); any other peer's 1:1
            # chat opens no vote and applies no commit here.
            if sender_node_id in self._own_nodes():
                return [sender_node_id, me]
            logger.info("A 1:1 knowledge proposal or commit from %s is not counted: that node is "
                        "not in the node's or any agent's own_node_group (ADR-053)", sender_node_id[:20])
            return None
        return None

    def _own_nodes(self) -> frozenset:
        """The owner's own nodes, for the node's knowledge: the node's own node group and
        every agent profile's (ADR-053 D-m, ADR-048 Amendment 2), with no profile at all too.
        Read now, so a save applies to the next proposal. None configured, none."""
        firewall = getattr(self, "firewall", None)
        if firewall is None:
            return frozenset()
        try:
            profiles = (getattr(firewall, "rules", None) or {}).get("agent_profiles") or {}
            own = set(get_own_node_group(firewall, None).nodes)
            for profile_name in (profiles if isinstance(profiles, dict) else {}):
                own.update(get_own_node_group(firewall, profile_name).nodes)
            return frozenset(own)
        except Exception:
            logger.warning("Own nodes for knowledge could not be read; none counted", exc_info=True)
            return frozenset()

    def _announce_history_after_repair(self, group_id: str) -> None:
        """Tell connected members that this node's copy of a group just changed.

        Fires only when a consolidation actually recovered messages, so a node
        with nothing to repair stays silent. The peers answer with their own
        status, the existing author-digest comparison runs, and whatever either
        side is missing is fetched — the same path a reconnect would take, just
        without waiting for one.
        """
        monitor = self.conversation_monitors.get(group_id)
        summary = getattr(monitor, "last_consolidation", None) or {}
        if not summary.get("messages_added"):
            return

        group = self.group_manager.get_group(group_id)
        members = [m for m in (group.members if group else []) if m != self.p2p_manager.node_id]
        peers = [m for m in members if m in getattr(self.p2p_manager, "peers", {})]
        if not peers:
            logger.info(
                "Group %s repaired (%d message(s) recovered); no member connected to tell yet",
                group_id, summary["messages_added"],
            )
            return

        from .conversation_monitor import history_status_for
        payload = history_status_for(group_id, monitor)

        async def _send():
            for peer_id in peers:
                try:
                    await self.p2p_manager.send_message_to_peer(peer_id, {
                        "command": "GROUP_HISTORY_STATUS",
                        "payload": payload,
                    })
                except Exception as exc:
                    logger.debug("Could not announce repaired history to %s: %s", peer_id[:20], exc)

        try:
            asyncio.get_running_loop().create_task(_send())
            logger.info(
                "Group %s repaired (%d message(s) recovered); announced to %d connected member(s)",
                group_id, summary["messages_added"], len(peers),
            )
        except RuntimeError:
            # No loop here — the reconnect exchange will carry it instead.
            logger.info(
                "Group %s repaired (%d message(s) recovered); no event loop to announce on",
                group_id, summary["messages_added"],
            )

    def _get_or_create_conversation_monitor(
        self,
        conversation_id: str,
        instruction_set_name: str = None,
    ) -> ConversationMonitor:
        """Get or create a conversation monitor for a conversation/peer.

        Args:
            conversation_id: Identifier for the conversation (peer node_id or "local_ai")
            instruction_set_name: Optional instruction set name (defaults to instruction_set.default)

        Returns:
            ConversationMonitor instance
        """
        if conversation_id in self.conversation_monitors:
            monitor = self.conversation_monitors[conversation_id]
            # A group roster changes after the monitor exists — someone is
            # invited, someone leaves — but the list built at construction is
            # what consensus counts votes against. A monitor born before the
            # second node joined made every proposal claim one participant, so
            # the proposer's own vote was unanimity and the other person's
            # arrived too late to count. Re-read it; it is a dict lookup.
            if conversation_id.startswith("group-"):
                monitor.participants = self._build_participants(conversation_id)
            return monitor

        participants = self._build_participants(conversation_id)
        group = (
            self.group_manager.get_group(conversation_id)
            if conversation_id.startswith("group-")
            else None
        )

        # Determine display_name for readable folder suffix
        if conversation_id.startswith("group-"):
            display_name = group.name if group else None
        elif not conversation_id.startswith(("local_ai", "ai_", "agent-")):
            display_name = self.peer_metadata.get(conversation_id, {}).get("name") or None
        else:
            display_name = None

        self.conversation_monitors[conversation_id] = ConversationMonitor(
            conversation_id=conversation_id,
            participants=participants,
            llm_manager=self.llm_manager,
            knowledge_threshold=0.7,
            settings=self.settings,
            ai_query_func=self._send_ai_query,
            auto_detect=False,
            instruction_set_name=instruction_set_name or self.instruction_set.default,
            display_name=display_name,
            p2p_manager=self.p2p_manager,
        )

        # Load persisted history from disk — group chats and AI chats
        if conversation_id.startswith("group-"):
            if self.conversation_monitors[conversation_id].load_history():
                self.conversation_monitors[conversation_id].rebuild_extraction_buffers_from_history()
                logger.info(
                    "Loaded persisted history for group %s (%d messages, extraction buffers rebuilt)",
                    conversation_id,
                    len(self.conversation_monitors[conversation_id].message_history),
                )
            # Loading may have folded a split store back together. Peers learn
            # about it now rather than at the next reconnect, which on a pair
            # that stays connected for days is the difference between "syncs
            # automatically" and "syncs when something else happens".
            self._announce_history_after_repair(conversation_id)
            # Set token_limit to max context window among agents in the group
            if group and self.llm_manager:
                max_ctx = 0
                node_id = getattr(self.p2p_manager, "node_id", None)
                from .service import EXTERNAL_AGENT_PREFIX
                for aid in group.agents.get(node_id, []):
                    if aid.startswith(EXTERNAL_AGENT_PREFIX):
                        continue
                    try:
                        from .dpc_agent.utils import load_agent_config
                        cfg = load_agent_config(aid) or {}
                        ctx = cfg.get("context_window", 0)
                        if not ctx:
                            pa = cfg.get("provider_alias")
                            if pa and pa in self.llm_manager.providers:
                                ctx = self.llm_manager.alias_context_window(pa) or 0
                        max_ctx = max(max_ctx, ctx)
                    except Exception:
                        pass
                if not max_ctx:
                    max_ctx = self.llm_manager.alias_context_window(self.llm_manager.default_provider) or 0
                # Unknown is 0: the number the history file remembers does not stay in its place.
                self.conversation_monitors[conversation_id].set_token_limit(max_ctx)
                logger.info("Group %s token_limit set to %d (max agent context)", conversation_id, max_ctx)
        elif self.conversation_monitors[conversation_id].persist_history and conversation_id.startswith("ai_"):
            # An AI chat keeps its history in its folder (2026-10-19). A monitor
            # born empty would overwrite that file with the first new message.
            self.conversation_monitors[conversation_id].load_history()
            self._measure_ai_chat_on_its_alias(conversation_id)

        logger.info(
            "Created conversation monitor for %s with %d participant(s) "
            "(instruction_set=%s)",
            conversation_id,
            len(participants),
            instruction_set_name or self.instruction_set.default,
        )

        return self.conversation_monitors[conversation_id]

    def _measure_ai_chat_on_its_alias(self, conversation_id: str) -> None:
        """The limit of an AI chat read back from disk: the window of the local alias its
        record names, not the one its history file remembers. A chat its record sends to a
        peer, or to an alias this node does not have, keeps the file's until a reply says."""
        providers = getattr(self.llm_manager, "providers", None) or {}
        record = ai_chats.read_record(conversation_id) or {}
        alias = record.get("provider")
        if alias in providers and not record.get("compute_host"):
            self.conversation_monitors[conversation_id].set_token_limit(
                self.llm_manager.alias_context_window(alias) or 0)

    # ─────────────────────────────────────────────────────────────
    # Knowledge commit voting flow
    # ─────────────────────────────────────────────────────────────

    def _history_drift(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        """Refuse a vote cast on a different conversation than the proposal read.

        The proposal names every message the extraction read, by `content_hash`.
        A voter that holds all of them is judging the same text; one that is
        missing any of them would be approving knowledge drawn from something
        it has never seen.

        The check used to compare `(msg_index, chain_hash)` and refused every
        remote vote, because `chain_hash` is local by construction (ADR-037):
        it covers `role`, which differs per reader. Measured across the three
        nodes on 2026-08-07 — same messages, three chains, and both peers were
        refused at index 3. A check that exists and always says no is worse
        than none, because it looks like agreement.

        Returns an error payload when messages are missing, None otherwise
        (including when there is nothing to compare, which is not a mismatch).
        """
        session = self.consensus_manager.sessions.get(proposal_id)
        if session is None:
            return None
        window = getattr(session.proposal, "based_on_content_hashes", None)
        if not window:
            return None  # proposer predates the window anchor — nothing to verify

        monitor = self.conversation_monitors.get(session.proposal.conversation_id)
        if monitor is None:
            return None

        held = {
            m.get("content_hash") for m in monitor.message_history if m.get("content_hash")
        }
        missing = [h for h in window if h not in held]
        if not missing:
            return None

        logger.warning(
            "Vote on %s held back: %d of %d messages in the extraction window are "
            "missing from this history (%s%s)",
            proposal_id, len(missing), len(window),
            ", ".join(h[:12] for h in missing[:5]),
            ", ..." if len(missing) > 5 else "",
        )
        return {
            "status": "error",
            "reason": "history_drift",
            "missing_messages": len(missing),
            "missing_hashes": missing,
            "window_size": len(window),
            "message": (
                f"This proposal was extracted from messages you do not have "
                f"({len(missing)} of {len(window)} are missing here). Voting on it "
                f"would approve text you are not looking at."
            ),
        }

    async def vote_knowledge_commit(
        self,
        proposal_id: str,
        vote: str,
        comment: str = None,
        entries: list = None,
        summary: str = None,
        _allow_defer: bool = True,
    ) -> Dict[str, Any]:
        """Cast vote on a knowledge commit proposal.

        UI Integration: Called when user clicks approve/reject/request_changes
        in KnowledgeCommitDialog component.

        If entries/summary differ from the proposal (UI edit mode), the proposal
        is updated before the vote is cast so the commit reflects the edit; a
        proposal with other participants refuses an edit.
        """
        try:
            is_solo = False
            if proposal_id in self.consensus_manager.sessions:
                conversation_id = self.consensus_manager.sessions[proposal_id].proposal.conversation_id
                # Only the owner votes in an AI, agent or Telegram chat (ADR-009), so
                # the vote has nobody to reach. `agent-` is an agent linked to Telegram.
                is_solo = conversation_id == "local_ai" or conversation_id.startswith(
                    ("ai_", "agent_", "agent-", "telegram-")
                )

            broadcast_func = self._broadcast_to_peers
            if is_solo:
                async def _no_op_broadcast(message: Dict[str, Any]) -> None:
                    pass
                broadcast_func = _no_op_broadcast

            # An edit changes the text of this node's copy only, so a second
            # participant would sign a commit with another hash: refused outright.
            if proposal_id in self.consensus_manager.sessions:
                refused = self._apply_vote_edits(
                    self.consensus_manager.sessions[proposal_id], entries, summary
                )
                if refused:
                    return refused

            # Before the vote may be held for missing records. A peer's vote without a
            # comment is still counted: an older node sends it so, and the vote has no
            # deadline that would end it.
            asked = self.consensus_manager.sessions.get(proposal_id)
            if (vote == "request_changes" and not (comment or "").strip()
                    and asked is not None and asked.status == "voting"):
                return {"status": "error", "message": CHANGES_NEED_A_COMMENT_MESSAGE}

            # Only a vote that asserts something about the text needs the text.
            # A refusal is «I do not sign this»; an abstention is «I cannot
            # judge this», which is the very state the guard detects.
            drift = None if vote in ("reject", "abstain") else self._history_drift(proposal_id)
            if drift:
                if _allow_defer:
                    return await self._defer_vote_for_missing_records(
                        proposal_id, drift, vote, comment
                    )
                return drift

            # Read before the vote: the vote that decides closes the session.
            voted_session = self.consensus_manager.sessions.get(proposal_id)
            voted_chat = (getattr(voted_session.proposal, "conversation_id", None)
                          if voted_session is not None else None)
            success = await self.consensus_manager.cast_vote(
                proposal_id=proposal_id,
                vote=vote,
                comment=comment,
                broadcast_func=broadcast_func,
            )

            if success:
                # Whether this node judged the text decides whether it signs the
                # commit later: a signature is a judgement, not a receipt.
                self._judged_proposals[proposal_id] = vote != "abstain"
                # And in which chat: a commit relabelled to another chat is not the one
                # judged here (Anti's review, ADR-056 D8).
                if voted_chat is not None:
                    self._judged_chats()[proposal_id] = voted_chat
                return {"status": "success", "message": f"Vote cast: {vote}"}

            # "Not found or expired" was the answer to three different
            # situations, and the common one — the session closed seconds ago
            # because another node's vote already decided it — is the one a
            # person needs named. Reading "expired" about a proposal that is
            # still on screen explains nothing.
            session = self.consensus_manager.sessions.get(proposal_id)
            if session is None:
                return {"status": "error", "message": "Proposal not found"}
            if session.status != "voting":
                return {
                    "status": "error",
                    "reason": "already_decided",
                    "decided_as": session.status,
                    "message": (
                        f"Voting already closed ({session.status}) — your vote "
                        f"was not counted"
                    ),
                }
            return {"status": "error", "message": "Vote could not be cast"}
        except Exception as e:
            logger.error("Error voting on knowledge commit: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    def _apply_vote_edits(
        self, session, entries: Optional[list], summary: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """Apply the text a vote carries, or refuse it; None means go on voting.

        Text equal to the proposal's own is no edit and touches nothing, so a
        vote that sends the proposal back leaves the commit hash alone. A real
        edit is allowed only when this node is the sole participant.
        """
        from dataclasses import asdict
        from dpc_protocol.knowledge_commit import _rebuild
        from dpc_protocol.pcm_core import KnowledgeEntry, KnowledgeSource

        # A closed vote is answered "already decided" by the caller; an edit
        # check here would hide that or change a proposal nobody can vote on.
        if session.status != "voting":
            return None

        proposal = session.proposal
        rebuilt = None
        if entries is not None:
            rebuilt = []
            for e in entries:
                if not isinstance(e, dict):
                    rebuilt.append(e)
                    continue
                entry = _rebuild(KnowledgeEntry, e)
                src = e.get("source")
                entry.source = _rebuild(KnowledgeSource, src) if isinstance(src, dict) else src
                rebuilt.append(entry)
            if [asdict(x) for x in rebuilt] == [asdict(x) for x in proposal.entries]:
                rebuilt = None
        new_summary = summary if summary is not None and summary != proposal.summary else None
        if rebuilt is None and new_summary is None:
            return None

        me = getattr(self.p2p_manager, "node_id", None)
        if any(p != me for p in (proposal.participants or ())):
            logger.warning(
                "Vote on %s refused: it carries an edit and the proposal has other participants",
                proposal.proposal_id,
            )
            return {
                "status": "error",
                "reason": EDIT_REFUSED_REASON,
                "message": EDIT_REFUSED_MESSAGE,
            }
        if rebuilt is not None:
            proposal.entries = rebuilt
        if new_summary is not None:
            proposal.summary = new_summary
        return None

    # -------------------------------------------------------------
    # A vote held back until the records it judges arrive
    # -------------------------------------------------------------

    async def resend_open_proposals(self, peer_id: str) -> int:
        """Offer a returning participant the proposals it has not answered.

        A proposal is broadcast once. A node that was away when it went out, or
        that dropped and came back, holds no session and shows no dialog — and
        the vote waits for its answer. Re-offering costs one message and gives
        the vote back.

        Skipped for the author, for a participant whose vote already arrived, and
        for one that was sent the proposal over the connection it still has
        (`_offered_proposals`): a node before 2026-12-31 rebuilds its session from
        the proposal, dropping the votes it holds, and opens the dialog again.
        """
        sessions = getattr(self.consensus_manager, "sessions", None) or {}
        open_ids = {
            pid for pid, s in sessions.items() if getattr(s, "status", None) == "voting"
        }
        offered = self._offered_proposals()
        for pair in [pair for pair in offered if pair[1] not in open_ids]:
            del offered[pair]
        link = (getattr(self.p2p_manager, "peers", None) or {}).get(peer_id)

        sent = 0
        for proposal_id in open_ids:
            session = sessions[proposal_id]
            proposal = session.proposal
            if peer_id not in (getattr(proposal, "participants", None) or ()):
                continue
            if peer_id == getattr(proposal, "proposed_by", None):
                continue
            if peer_id in (getattr(session, "votes", None) or {}):
                continue
            if (peer_id, proposal_id) in offered and offered[peer_id, proposal_id] is link:
                continue
            # Before the send: the peer list may change again while it waits.
            offered[peer_id, proposal_id] = link
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, {
                    "command": "PROPOSE_KNOWLEDGE_COMMIT",
                    "payload": proposal.to_dict(),
                })
                # A participant that restarted holds no votes and would wait for this one.
                own_vote = getattr(session, "own_vote_message", None)
                if own_vote:
                    await self.p2p_manager.send_message_to_peer(peer_id, own_vote)
            except Exception as e:
                logger.debug("Could not re-offer %s to %s: %s", proposal_id, peer_id[:20], e)
                offered.pop((peer_id, proposal_id), None)
                continue
            sent += 1
            logger.info(
                "Re-offered open proposal %s to %s — it has not answered yet",
                proposal_id, peer_id[:20],
            )
        return sent

    def _offered_proposals(self) -> Dict[tuple, Any]:
        """(peer, proposal_id) -> the connection the proposal was sent over, tolerating a
        service built without __init__. The connection and not the peer's id: a participant
        that crashed and dials again replaces its entry in `peers` and is never absent there."""
        offered = getattr(self, "_reoffered_proposals", None)
        if offered is None:
            offered = self._reoffered_proposals = {}
        return offered

    def _proposal_sent_to(self, proposal_id: str, peers, links: Dict[str, Any]) -> None:
        """`links`: the connections as they were before the sending."""
        self._offered_proposals().update({(p, proposal_id): links.get(p) for p in peers})

    async def _send_own_vote_again(self, to_node: str, message: Dict[str, Any]) -> None:
        """A node that offers a proposal this node has answered lacks the vote; a relaying
        member passes it on to the author."""
        try:
            await self.p2p_manager.send_message_to_peer(to_node, message)
            logger.info("Sent this node's vote on %s to %s again",
                        message["payload"].get("proposal_id"), to_node[:20])
        except Exception as e:
            logger.warning("Could not send this node's vote to %s again: %s", to_node[:20], e)

    def _drop_held_vote(self, proposal_id: str) -> None:
        held = self._pending_vote_store().pop(proposal_id, None)
        if held and held.get("timeout_task") is not None:
            held["timeout_task"].cancel()

    async def withdraw_knowledge_proposal(self, proposal_id: str) -> Dict[str, Any]:
        """End the vote on a proposal this node made (GLOSSARY withdraw_knowledge_proposal)."""
        session = self.consensus_manager.sessions.get(proposal_id)
        if session is None:
            return {"status": "error", "message": "Proposal not found"}
        if session.received_from is not None:
            return {"status": "error", "reason": "not_the_author",
                    "message": "Only the node that made a proposal can withdraw it"}
        if not await self.consensus_manager.withdraw_proposal(proposal_id):
            return {"status": "error", "reason": "already_decided", "decided_as": session.status,
                    "message": f"Voting already closed ({session.status})"}
        self._drop_held_vote(proposal_id)
        return {"status": "success", "proposal_id": proposal_id}

    def _offline_participants(self, conversation_id: str) -> Dict[str, str]:
        """Members of this group that are not connected right now, by name.

        Empty for anything that is not a group, and for a group of one: a lone
        member is the only voter and is trivially present.
        """
        if not str(conversation_id).startswith("group-"):
            return {}
        group = self.group_manager.get_group(conversation_id) if self.group_manager else None
        if not group:
            return {}
        me = getattr(self.p2p_manager, "node_id", None)
        others = [m for m in (group.members or []) if m != me]
        if not others:
            return {}
        connected = set(getattr(self.p2p_manager, "peers", None) or {})
        return {m: self._offline_name(m) for m in others if m not in connected}

    def _offline_name(self, node_id: str) -> str:
        """What to call a member who is not here.

        `peer_metadata` is filled by a live HELLO, so it is empty for exactly
        the peers this names — all of them, after a restart. The peer cache
        outlives the process and keeps the name the peer introduced itself
        with, so it is asked second. The truncated node id is the last resort.
        """
        name = (self.peer_metadata.get(node_id) or {}).get("name")
        if name:
            return name
        cache = getattr(getattr(self, "p2p_manager", None), "peer_cache", None)
        cached = cache.get_peer(node_id) if cache is not None else None
        return getattr(cached, "display_name", None) or node_id[:20]

    def _describe_target(self, target: Dict[str, Any]) -> str:
        """`knowledge_routing.describe_target` with the peer's name, as the UI says it."""
        host = target.get("compute_host")
        return knowledge_routing.describe_target(
            target, self._offline_name(host) if host else None)

    async def _refuse_extraction(
        self, conversation_id: str, reason: str, message: str
    ) -> Dict[str, Any]:
        """Answer the caller, and tell the UI, which hears events only.

        The response to this command is not read by its caller, and the button
        leaves «Extracting…» only on `knowledge_commit_proposed` or
        `knowledge_extraction_failed` — so a refusal must be an event too.
        """
        api = getattr(self, "local_api", None)
        if api is not None:
            await api.broadcast_event(
                "knowledge_extraction_failed",
                {
                    "conversation_id": conversation_id,
                    "reason": reason,
                    "message": message,
                },
            )
        return {"status": "error", "reason": reason, "message": message}

    def judged_proposal(self, proposal_id: str, conversation_id: Optional[str] = None) -> bool:
        """Did this node judge that proposal's text, rather than abstain?

        A proposal it never voted on counts as unjudged: silence is not a
        reading either. With `conversation_id`, also in that chat: the commit's
        chat is outside its hash, so a peer could relabel it.
        """
        if not bool(getattr(self, "_judged_proposals", {}).get(proposal_id, False)):
            return False
        if conversation_id is None:
            return True
        # A vote succeeds only on a live session, whose chat is recorded with it.
        return self._judged_chats().get(proposal_id) == conversation_id

    def _judged_chats(self) -> Dict[str, Optional[str]]:
        """proposal_id -> the chat its proposal named when this node voted."""
        store = getattr(self, "_judged_in_chat", None)
        if store is None:
            store = {}
            self._judged_in_chat = store
        return store

    def _pending_vote_store(self) -> Dict[str, Dict[str, Any]]:
        """The deferred votes, tolerating a service built without __init__."""
        store = getattr(self, "_pending_votes", None)
        if store is None:
            store = {}
            self._pending_votes = store
        return store

    def _running_extractions(self) -> Dict[str, Dict[str, Any]]:
        """conversation_id -> the extraction a press is running there (its model call
        as `task`; `settled`, set once the press has released the pin;
        `cancel_requested`, set by the cancel command), tolerating a service built
        without __init__. An entry lives from the model call's start
        until it returns; the proposal is announced only after, so an entry here
        means nothing has reached a vote yet."""
        store = getattr(self, "_extractions_running", None)
        if store is None:
            store = {}
            self._extractions_running = store
        return store

    def _voting_session_for(self, conversation_id: str):
        """The consensus session still voting on a proposal of this conversation, if any."""
        return next(
            (
                s for s in self.consensus_manager.sessions.values()
                if s.proposal.conversation_id == conversation_id
                and s.status == "voting"
            ),
            None,
        )

    async def cancel_knowledge_extraction(self, conversation_id: str) -> Dict[str, Any]:
        """Stop the extraction a press is running, while the model is still working.

        GLOSSARY cancel_knowledge_extraction. Only before the vote: once the
        proposal is announced this refuses with `vote_in_progress` (a session is
        voting; its author ends it with withdraw_knowledge_proposal) or `extraction_not_running`
        (nothing runs). The pressed `end_conversation_session` answers
        `cancelled` and broadcasts `knowledge_extraction_cancelled`; this waits
        until that press has released the pin, so a press sent after this
        answer starts a new extraction. A refusal is not broadcast: nothing
        changed, and `knowledge_extraction_failed` would close an open vote.
        """
        running = self._running_extractions().get(conversation_id)
        if running is not None and not running["task"].done():
            running["cancel_requested"] = True
            running["task"].cancel()
            logger.info("Cancelling knowledge extraction for %s", conversation_id)
            try:
                await asyncio.wait_for(running["settled"].wait(), timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning("Extraction for %s has not settled 5 s after its cancel",
                               conversation_id)
            return {
                "status": "success",
                "conversation_id": conversation_id,
                "message": "Knowledge extraction cancelled.",
            }
        session = self._voting_session_for(conversation_id)
        if session is not None:
            return {
                "status": "error",
                "reason": "vote_in_progress",
                "proposal_id": session.proposal.proposal_id,
                "message": "The vote on this knowledge commit has already started; "
                           "it can be voted on, or withdrawn by its author.",
            }
        return {
            "status": "error",
            "reason": "extraction_not_running",
            "message": "No knowledge extraction is running for this conversation.",
        }

    def _peers_to_ask(self, session) -> List[str]:
        """Connected participants of this proposal, ourselves excluded.

        Falls back to every connected peer when the proposal names none we hold
        a connection to: any member of the group may hold the records.
        """
        p2p = getattr(self, "p2p_manager", None)
        if p2p is None:
            return []
        connected = set(getattr(p2p, "peers", None) or {})
        me = getattr(p2p, "node_id", None)
        participants = list(getattr(session.proposal, "participants", None) or [])
        asked = [n for n in participants if n != me and n in connected]
        if asked:
            return asked
        return [n for n in connected if n != me]

    async def _emit_vote_event(self, event: str, payload: Dict[str, Any]) -> None:
        api = getattr(self, "local_api", None)
        if api is None:
            return
        try:
            await api.broadcast_event(event, payload)
        except Exception as e:  # a UI that is not listening must not lose a vote
            logger.debug("Could not broadcast %s: %s", event, e)

    async def _defer_vote_for_missing_records(
        self,
        proposal_id: str,
        drift: Dict[str, Any],
        vote: str,
        comment: Optional[str],
    ) -> Dict[str, Any]:
        """Ask the peers for the messages this vote is missing, and hold it.

        The request names them by `content_hash`, so the answer is the
        extraction window rather than a whole history.
        `GroupHistoryResponseHandler` calls `retry_pending_votes` after every
        answer, including an empty one.

        Returns a `pending` result when the request went out, and the drift
        refusal itself when there is nobody to ask.
        """
        session = self.consensus_manager.sessions.get(proposal_id)
        conversation_id = (
            getattr(session.proposal, "conversation_id", "") if session is not None else ""
        )
        missing = list(drift.get("missing_hashes") or [])
        registry = getattr(self, "history_requests", None)
        peers = self._peers_to_ask(session) if session is not None else []

        if not (missing and peers and registry is not None
                and str(conversation_id).startswith("group-")):
            refused = dict(drift)
            refused["retry"] = "no_peer_to_ask"
            refused["message"] = drift.get("message", "") + (
                " No connected peer could be asked for them."
            )
            return refused

        store = self._pending_vote_store()
        previous = store.get(proposal_id)
        if previous is not None and previous.get("timeout_task") is not None:
            previous["timeout_task"].cancel()

        request_ids: List[str] = []
        asked: List[str] = []
        for peer in peers:
            request_id = uuid.uuid4().hex[:8]
            try:
                registry.note(peer, conversation_id, request_id)
                await self.p2p_manager.send_message_to_peer(peer, {
                    "command": "GROUP_HISTORY_REQUEST",
                    "payload": {
                        "group_id": conversation_id,
                        "content_hashes": missing,
                        "request_id": request_id,
                    },
                })
            except Exception as e:
                logger.warning(
                    "Could not ask %s for %d missing record(s): %s",
                    peer[:20], len(missing), e,
                )
                continue
            request_ids.append(request_id)
            asked.append(peer)

        if not asked:
            refused = dict(drift)
            refused["retry"] = "request_failed"
            return refused

        store[proposal_id] = {
            "proposal_id": proposal_id,
            "conversation_id": conversation_id,
            "vote": vote,
            "comment": comment,
            "missing": missing,
            "asked": asked,
            "request_ids": request_ids,
            "timeout_task": None,
        }
        store[proposal_id]["timeout_task"] = asyncio.create_task(
            self._deferred_vote_timed_out(proposal_id)
        )

        logger.info(
            "Vote %s on %s deferred: asked %d peer(s) for %d missing record(s)",
            vote, proposal_id, len(asked), len(missing),
        )
        held = {
            "proposal_id": proposal_id,
            "conversation_id": conversation_id,
            "vote": vote,
            "missing_messages": len(missing),
            "window_size": drift.get("window_size"),
            "asked_peers": asked,
            "message": (
                f"{len(missing)} of {drift.get('window_size')} messages this proposal "
                f"was read from are missing here. Asked {len(asked)} peer(s) for them; "
                f"your {vote} is cast as soon as they arrive."
            ),
        }
        await self._emit_vote_event("knowledge_vote_deferred", held)
        return dict(held, status="pending", reason="history_drift")

    async def retry_pending_votes(
        self,
        group_id: str,
        rejected: Optional[List[Dict[str, Any]]] = None,
        request_id: Optional[str] = None,
        withheld: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Re-try the votes deferred on this group after a history answer.

        Args:
            group_id: the conversation the answer belonged to
            rejected: records the merge refused, from `last_merge_rejected`. A
                record that arrived and failed its own signature is a different
                verdict from one that never came, and the person is told which.
            request_id: the request the answer echoed, for the log only
            withheld: records that arrived and were not merged because their
                author is off this node's roster; a third verdict, told apart.
        """
        store = self._pending_vote_store()
        waiting = [pid for pid, p in store.items() if p.get("conversation_id") == group_id]
        if not waiting:
            return

        for proposal_id in waiting:
            pending = store.pop(proposal_id, None)
            if pending is None:
                continue
            task = pending.get("timeout_task")
            if task is not None:
                task.cancel()

            drift = self._history_drift(proposal_id)
            if drift is None:
                logger.info(
                    "Records for %s arrived (request %s), casting the held %s",
                    proposal_id, request_id, pending["vote"],
                )
                result = await self.vote_knowledge_commit(
                    proposal_id,
                    pending["vote"],
                    pending.get("comment"),
                    _allow_defer=False,
                )
                await self._emit_vote_event("knowledge_vote_resolved", {
                    "proposal_id": proposal_id,
                    "conversation_id": group_id,
                    "vote": pending["vote"],
                    "status": result.get("status", "error"),
                    "reason": result.get("reason"),
                    "message": result.get("message", ""),
                })
                continue

            still_missing = set(drift.get("missing_hashes") or [])
            unverifiable = [
                r for r in (rejected or [])
                if r.get("content_hash") in still_missing
            ]
            off_roster = {
                r.get("content_hash") for r in (withheld or ())
                if r.get("content_hash") in still_missing
            }
            if unverifiable:
                reason = "unverifiable_record"
                message = (
                    f"{len(unverifiable)} of the missing messages arrived and did not "
                    f"verify, so they were not stored. This proposal cannot be voted on "
                    f"here: it was read from text this node cannot confirm."
                )
            elif off_roster:
                reason = "author_off_the_roster"
                never_came = len(still_missing) - len(off_roster)
                message = (
                    f"{len(off_roster)} of the missing messages arrived from an author not "
                    f"on this group's current roster, so this node does not merge them"
                    + (f"; {never_came} more did not arrive" if never_came else "")
                    + f". Your {pending['vote']} was not cast."
                )
            else:
                reason = "records_not_held"
                message = (
                    f"{len(still_missing)} of the messages this proposal was read from "
                    f"did not arrive from the peer. Your {pending['vote']} was not cast."
                )
            logger.warning(
                "Deferred vote on %s becomes an abstention: %s (%d record(s) still missing)",
                proposal_id, reason, len(still_missing),
            )
            await self._abstain_with_reason(proposal_id, group_id, reason, message, extra={
                "missing_messages": len(still_missing),
                "unverifiable": [r.get("content_hash") for r in unverifiable],
                "withheld": sorted(off_roster),
            })

    async def _abstain_with_reason(
        self,
        proposal_id: str,
        conversation_id: Optional[str],
        reason: str,
        message: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Say «I cannot judge this» in the vote itself, not only in a log line.

        The records never arrived, or arrived and did not verify. Under a
        denominator counted over participants an abstention is what stops the
        commit, and it carries the reason it stopped it.
        """
        payload = {
            "proposal_id": proposal_id,
            "conversation_id": conversation_id,
            "vote": "abstain",
            "status": "error",
            "reason": reason,
            "message": message,
        }
        payload.update(extra or {})

        # The reason goes out before the vote is cast, because casting can end
        # the vote and finalising broadcasts knowledge_commit_result from
        # inside that call — so with the order reversed the outcome arrived 19
        # ms before the explanation of it, and a reader that clears on the
        # result had nothing to clear yet. Third instance of one shape: see
        # the session reset, where the result outran the vote it was made of.
        await self._emit_vote_event("knowledge_vote_resolved", payload)

        result = await self.vote_knowledge_commit(
            proposal_id, "abstain", message, _allow_defer=False
        )
        if result.get("status") != "success":
            logger.warning(
                "Could not record the abstention on %s: %s",
                proposal_id, result.get("message", ""),
            )
            # A correction, not a repeat: the reason above still stands, and
            # this says the abstention itself did not land.
            await self._emit_vote_event(
                "knowledge_vote_resolved",
                {**payload, "abstention_failed": result.get("message", "")},
            )

    async def _deferred_vote_timed_out(self, proposal_id: str) -> None:
        """Nobody answered in time: say so instead of holding the vote forever."""
        try:
            await asyncio.sleep(PENDING_VOTE_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return
        pending = self._pending_vote_store().pop(proposal_id, None)
        if pending is None:
            return
        logger.warning(
            "Deferred vote on %s dropped: no answer from %s within %ds",
            proposal_id, ", ".join(x[:20] for x in pending.get("asked", [])),
            PENDING_VOTE_TIMEOUT_SECONDS,
        )
        await self._abstain_with_reason(
            proposal_id,
            pending.get("conversation_id"),
            "no_answer",
            (
                f"No peer sent the missing messages within "
                f"{PENDING_VOTE_TIMEOUT_SECONDS} seconds, so this node cannot judge "
                f"the proposal and abstains."
            ),
            extra={"missing_messages": len(pending.get("missing") or [])},
        )

    # ─────────────────────────────────────────────────────────────
    # End conversation session + knowledge proposal flow
    # ─────────────────────────────────────────────────────────────

    def _resolve_extraction_target(self, monitor) -> Optional[Dict[str, Any]]:
        """The extraction target, resolved once by the monitor's own chain.

        None when the chain names nothing: that extraction fails as it did
        before, and there is no destination to ask about.
        """
        try:
            compute_host, model, alias = monitor._infer_inference_settings()
        except knowledge_routing.NoKnowledgeProvider:
            return None
        return knowledge_routing.extraction_target(
            getattr(self.llm_manager, "providers", None) or {}, compute_host, alias,
            model=model,
            own_addresses=getattr(getattr(self, "p2p_manager", None), "own_addresses", None),
            peer_metadata=getattr(self, "peer_metadata", None),
        )

    def _remembered_targets(self) -> List[Dict[str, Any]]:
        """The owner's "don't ask again" entries, as the firewall holds them now."""
        firewall = getattr(self, "firewall", None)
        return firewall.remembered_extraction_targets() if firewall is not None else []

    async def _remember_extraction_target(self, target: Dict[str, Any]) -> None:
        """Write `target`'s entry through the editor's own save (the one the file
        transfer "always allow" uses): validated, hot-reloaded, `firewall_rules_updated`.
        A save that fails is logged and the extraction still runs: the owner said yes
        to this one, and the question comes back next time."""
        save = getattr(self, "_save_firewall_rules", None)
        firewall = getattr(self, "firewall", None)
        if save is None or firewall is None:
            logger.warning("Cannot remember %s: no firewall save path", self._describe_target(target))
            return
        rules = firewall.get_rules_as_dict()
        if not knowledge_routing.add_remembered(rules, target):
            return  # already remembered: no second entry
        saved = await save(rules)
        if saved.get("status") != "success":
            logger.warning("Could not remember %s: %s", self._describe_target(target), saved.get("message"))
            return
        logger.info("Extraction to %s is sent without asking from now on (entry written)",
                    self._describe_target(target))

    @staticmethod
    def _has_something_to_send(monitor) -> bool:
        """Read without touching the buffers: the history, as the rebuild reads it."""
        history = getattr(monitor, "message_history", None) or []
        return any(not m.get("turn_end") for m in history if isinstance(m, dict)) or bool(
            getattr(monitor, "message_buffer", None))

    async def end_conversation_session(
        self,
        conversation_id: str,
        initiated_by: str = "user_request",
        extract_consent: Any = False,
        remember: bool = False,
    ) -> Dict[str, Any]:
        """Manually end a conversation session and extract knowledge.

        UI Integration: Called when user clicks "End Session & Save Knowledge" button.
        Also called by agent_telegram_bridge for /extract_knowledge command.

        `extract_consent` (GLOSSARY consent_required) is the target the owner
        was asked about, echoed back: the extraction runs when it names the
        target resolved now, compared as a remembered yes is (a local alias on
        all of `CONSENT_TARGET_FIELDS`, the URL included; a peer on alias and
        peer). A target that is not proven to run on this machine and is
        not named that way gets `consent_required` and nothing starts.
        `True` consents to any target and leaves the fallbacks as they were:
        the Telegram /extract_knowledge command sends it (its /help says so),
        and so can any local API client, which spreads its payload into this
        handler. `False` or absent asks.

        A target the owner chose "don't ask again" for (privacy_rules.json
        `knowledge_extraction.send_without_asking`: a local alias bound to all
        its facts, a peer to alias and peer) is sent to without the question. `remember` is that box on the question's
        resend: the entry is written only when it is true, the echo names the
        target resolved now, and that target asks at all; `extract_consent`
        `True` never writes one.
        """
        try:
            monitor = None
            if conversation_id.startswith("agent_"):
                dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
                if dpc_agent_provider and hasattr(dpc_agent_provider, 'get_manager'):
                    try:
                        agent_manager = dpc_agent_provider.get_manager(conversation_id)
                        monitor = agent_manager._get_or_create_agent_monitor(conversation_id)
                    except Exception as _e:
                        logger.warning("Could not get agent manager for %s: %s", conversation_id, _e)
            if monitor is None:
                monitor = self._get_or_create_conversation_monitor(conversation_id)

            # `_extracting` on the monitor clears when the proposal is built,
            # which is minutes before the vote on it closes. A second extraction
            # started in that window produces two proposals over overlapping
            # history, each anchored to a different position — not a stale
            # proposal but two commits arguing over the same conversation.
            open_session = self._voting_session_for(conversation_id)
            if open_session is not None:
                logger.info(
                    "Refusing extraction for %s — proposal %s is still being voted on",
                    conversation_id, open_session.proposal.proposal_id,
                )
                refused = await self._refuse_extraction(
                    conversation_id, "vote_in_progress",
                    "A knowledge commit for this conversation is still being "
                    "voted on. Finish or withdraw that vote before extracting again.",
                )
                refused["proposal_id"] = open_session.proposal.proposal_id
                return refused

            # Everyone who has to vote must be able to. Under a denominator
            # counted over participants a missing member cannot be outvoted,
            # only waited for, after the extraction had already been paid for.
            offline = self._offline_participants(conversation_id)
            if offline:
                names = ", ".join(offline.values())
                logger.info(
                    "Refusing extraction for %s — %d participant(s) offline: %s",
                    conversation_id, len(offline), names,
                )
                refused = await self._refuse_extraction(
                    conversation_id, "participants_offline",
                    f"All participants must be online to vote on a knowledge "
                    f"commit. Offline: {names}",
                )
                refused["offline"] = list(offline)
                return refused

            # Resolved once, before anything is touched or sent: the question
            # names this target, and the extraction is pinned to it.
            # While one runs, the chain answers from the running extraction's pin
            # and a second press has nothing to ask: the monitor turns it away.
            running_map = self._running_extractions()
            target = (self._resolve_extraction_target(monitor)
                      if self._has_something_to_send(monitor)
                      and not getattr(monitor, "_extracting", False)
                      and conversation_id not in running_map else None)
            remembered = self._remembered_targets()
            if (target is not None and extract_consent is not True
                    and not knowledge_routing.may_send_unasked(target, remembered)
                    and not knowledge_routing.same_target(extract_consent, target)):
                logger.info(
                    "Extraction for %s waits for consent: %s",
                    conversation_id, self._describe_target(target),
                )
                return {
                    "status": "consent_required",
                    "conversation_id": conversation_id,
                    **{k: target[k] for k in CONSENT_TARGET_FIELDS},
                }

            if (remember is True and target is not None
                    and knowledge_routing.same_target(extract_consent, target)
                    and not knowledge_routing.proven_on_this_machine(target)):
                await self._remember_extraction_target(target)

            logger.info("End Session - attempting manual extraction for %s", conversation_id)
            logger.info(
                "Full conversation: %d messages (incremental buffer: %d), Score: %.2f",
                len(monitor.full_conversation),
                len(monitor.message_buffer),
                monitor.knowledge_score,
            )

            # A peer is not pre-injected here. It used to be, because the
            # resolver returned no host for a group; now the group resolves
            # through its own chain, and writing a peer in first would hand it
            # the primary route — and wipe the provenance while doing it. The
            # peer remains where it belongs: the `except` retry in the monitor.

            monitor.full_conversation = []
            monitor.message_buffer = []
            monitor.rebuild_extraction_buffers_from_history()
            logger.info(
                "Re-sourced extraction from history (%d messages) for %s",
                len(monitor.full_conversation),
                conversation_id,
            )

            # A second press while one runs is turned away by the monitor; it
            # must not touch the running extraction's pin. The running entry
            # covers the moment between the first press's task being created
            # and the monitor raising `_extracting` in it.
            owns_pin = (not getattr(monitor, "_extracting", False)
                        and conversation_id not in running_map)
            if owns_pin:
                monitor.extraction_target = target
                monitor.fallbacks_need_consent = extract_consent is not True
                monitor.remembered_targets = remembered
            # The model call runs as its own task, held per conversation, so
            # cancel_knowledge_extraction can stop it while this press answers.
            running = None
            cancelled = False
            try:
                if owns_pin:
                    running = {
                        "task": asyncio.create_task(monitor.generate_commit_proposal(
                            force=True,
                            proposed_by=self.p2p_manager.node_id,
                            initiated_by=initiated_by,
                        )),
                        "settled": asyncio.Event(),
                    }
                    running_map[conversation_id] = running
                    try:
                        proposal = await running["task"]
                    except asyncio.CancelledError:
                        # Only the cancel command's cancel becomes an answer; a
                        # cancel of this press itself (shutdown) goes on up.
                        current = asyncio.current_task()
                        if not running.get("cancel_requested") or (current and current.cancelling()):
                            # The model call goes down with the press, not on alone.
                            running["task"].cancel()
                            raise
                    except Exception:
                        # A layer below that turned the cancel into an error.
                        if not running.get("cancel_requested"):
                            raise
                    # Whatever the model call did with the cancel, a cancelled
                    # press proposes nothing.
                    cancelled = bool(running.get("cancel_requested"))
                    if cancelled:
                        proposal = None
                elif conversation_id in running_map:
                    proposal = "EXTRACTION_IN_PROGRESS"
                else:
                    proposal = await monitor.generate_commit_proposal(
                        force=True,
                        proposed_by=self.p2p_manager.node_id,
                        initiated_by=initiated_by,
                    )
            except knowledge_routing.FallbackNeedsConsent as e:
                logger.info("Extraction for %s not retried: %s", conversation_id, e)
                return await self._refuse_extraction(
                    conversation_id, "fallback_needs_consent",
                    f"Knowledge extraction on {self._describe_target(target or {})} "
                    f"failed ({e.cause}). The retry would send this conversation to "
                    f"{self._describe_target(e.target)}, which you were not "
                    f"asked about, so nothing was sent there.",
                )
            finally:
                if owns_pin:
                    monitor.extraction_target = None
                    monitor.fallbacks_need_consent = False
                    monitor.remembered_targets = []
                if running is not None:
                    if running_map.get(conversation_id) is running:
                        del running_map[conversation_id]
                    running["settled"].set()

            if cancelled:
                logger.info("Knowledge extraction for %s cancelled before the vote", conversation_id)
                message = ("Knowledge extraction was cancelled before the vote; "
                           "nothing was proposed.")
                await self.local_api.broadcast_event(
                    "knowledge_extraction_cancelled",
                    {"conversation_id": conversation_id, "message": message},
                )
                return {"status": "cancelled", "conversation_id": conversation_id,
                        "message": message}

            # The monitor turns a second press away with a sentinel string, not a
            # proposal; it must not reach `proposal.topic` below.
            if proposal == "EXTRACTION_IN_PROGRESS":
                return await self._refuse_extraction(
                    conversation_id, "extraction_in_progress",
                    "Knowledge is already being extracted from this conversation. "
                    "Wait for it to finish.",
                )

            # THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL-BEHIND-A-SUCCESSFUL-EXTRACTION:
            # the monitor's retry is the right call — extraction still ran — but
            # a peer's refusal must reach the UI, not just the extraction's
            # success. Read once and cleared, same pattern as last_consolidation.
            refusal = getattr(monitor, "last_compute_refusal", None)
            monitor.last_compute_refusal = None
            if refusal:
                logger.info(
                    "Knowledge extraction for %s fell back from %s to '%s': %s",
                    conversation_id, refusal.get("node_id"),
                    refusal.get("fallback_alias"), refusal.get("reason"),
                )
                await self.local_api.broadcast_event(
                    "knowledge_extraction_fallback", refusal,
                )

            if proposal:
                logger.info("Knowledge proposal generated for %s", conversation_id)
                logger.info(
                    "Topic: %s, Entries: %d, Confidence: %.2f",
                    proposal.topic, len(proposal.entries), proposal.avg_confidence,
                )

                if len(proposal.entries) == 0:
                    # An extraction that failed comes back as a proposal of this topic, with
                    # what went wrong for its summary.
                    has_failed = proposal.topic == "error" and bool(proposal.summary)
                    logger.warning(
                        "Skipping empty knowledge proposal for %s: %s",
                        conversation_id,
                        proposal.summary if has_failed else "0 entries, likely LLM format mismatch, "
                        "see earlier warning for details",
                    )
                    return await self._refuse_extraction(
                        conversation_id,
                        "extraction_failed" if has_failed else "no_entries",
                        proposal.summary if has_failed else
                        "Knowledge extraction returned 0 entries. Try again or check the AI provider.",
                    )

                # ADR-009: AI, agent and Telegram chats = solo voting (the owner only).
                # Set the roster rather than filter it: a Telegram chat names only its
                # bot, and a filter would leave nobody to vote. It sits above the
                # announcement because participants go into the commit hash.
                if (
                    conversation_id == "local_ai"
                    or conversation_id.startswith(("ai_", "agent_", "agent-", "telegram-"))
                ):
                    proposal.participants = [self.p2p_manager.node_id]

                # Extraction takes a minute or more and a member can drop
                # inside it, so the roster is read again here. This has to
                # stand above the announcement rather than in the group branch
                # below it: an announced proposal cannot be recalled, and the
                # dialog it opens accepts votes on a proposal the consensus
                # manager was never given.
                if conversation_id.startswith("group-"):
                    left_meanwhile = self._offline_participants(conversation_id)
                    if left_meanwhile:
                        names = ", ".join(left_meanwhile.values())
                        logger.warning(
                            "Not opening a vote for %s — %s went offline during the extraction",
                            conversation_id, names,
                        )
                        refused = await self._refuse_extraction(
                            conversation_id, "participants_offline",
                            f"{names} went offline while the knowledge was being "
                            f"extracted, so the vote was not opened. Try again when "
                            f"everyone is back.",
                        )
                        refused["offline"] = list(left_meanwhile)
                        return refused

                await self._show_proposal(proposal)

                if (
                    conversation_id == "local_ai"
                    or conversation_id.startswith(("ai_", "agent_", "agent-", "telegram-"))
                ):
                    logger.info(
                        "%s - private conversation, knowledge will not be shared with peers",
                        conversation_id,
                    )

                    async def _no_op_broadcast(message: Dict[str, Any]) -> None:
                        pass

                    await self.consensus_manager.propose_commit(
                        proposal=proposal,
                        broadcast_func=_no_op_broadcast,
                    )
                elif conversation_id.startswith("group-"):
                    logger.info(
                        "Group Chat - broadcasting knowledge proposal to group %s for consensus",
                        conversation_id,
                    )

                    async def _group_broadcast(message: Dict[str, Any], _gid=conversation_id) -> None:
                        links = dict(getattr(self.p2p_manager, "peers", None) or {})
                        reached = await self._broadcast_to_group(_gid, message)
                        self._log_proposal_sent(proposal.proposal_id, _gid, reached)
                        if isinstance(reached, dict):
                            self._proposal_sent_to(proposal.proposal_id, reached.get("sent") or (), links)

                    await self.consensus_manager.propose_commit(
                        proposal=proposal,
                        broadcast_func=_group_broadcast,
                    )
                else:
                    logger.info("Peer Chat - broadcasting knowledge proposal to peers for consensus")
                    links = dict(getattr(self.p2p_manager, "peers", None) or {})
                    await self.consensus_manager.propose_commit(
                        proposal=proposal,
                        broadcast_func=self._broadcast_to_peers,
                    )
                    self._proposal_sent_to(proposal.proposal_id, links, links)

                return {
                    "status": "success",
                    "message": "Knowledge proposal created",
                    "proposal_id": proposal.proposal_id,
                }
            else:
                logger.info(
                    "No proposal generated - buffer was empty or no knowledge detected"
                )
                return {
                    "status": "success",
                    "message": "No significant knowledge detected in conversation (buffer may be empty)",
                }
        except Exception as e:
            logger.error("Error ending conversation session: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    # ─────────────────────────────────────────────────────────────
    # Consensus callbacks (registered on self.consensus_manager in __init__)
    # ─────────────────────────────────────────────────────────────

    async def _on_proposal_received_from_peer(self, proposal) -> None:
        """Callback when knowledge proposal received from peer. Broadcasts to UI."""
        # The handler relays it to the members connected now, so none needs it again.
        links = getattr(self.p2p_manager, "peers", None) or {}
        self._proposal_sent_to(proposal.proposal_id, links, links)
        # It may have closed an earlier proposal of its author, with a vote held here.
        for held in list(self._pending_vote_store()):
            session = self.consensus_manager.sessions.get(held)
            if session is not None and session.status != "voting":
                self._drop_held_vote(held)
        await self._show_proposal(proposal)

    async def _show_proposal(self, proposal) -> None:
        """Announce a proposal to this node's clients and log who got it: a vote nobody was
        shown ends in a timeout that looks like silence."""
        shown = await self.local_api.broadcast_event("knowledge_commit_proposed", proposal.to_dict())
        if shown:
            logger.info("Proposal %s in %s shown on this node to: %s",
                        proposal.proposal_id, proposal.conversation_id, ", ".join(shown))
        else:
            logger.warning("Proposal %s in %s was shown to nobody on this node: no window and no "
                           "listening bridge is connected",
                           proposal.proposal_id, proposal.conversation_id)

    @staticmethod
    def _log_proposal_sent(proposal_id: str, group_id: str, reached: Any) -> None:
        """One line per proposal: which members it was sent to and which it was not."""
        if not isinstance(reached, dict):
            return
        sent, away, failed = (reached.get(k) or [] for k in ("sent", "not_connected", "failed"))
        log = logger.warning if away or failed else logger.info
        log("Proposal %s in %s sent to %d member(s): %s; not connected: %s; failed: %s",
            proposal_id, group_id, len(sent), *(
                ", ".join(n[:20] for n in nodes) or "none" for nodes in (sent, away, failed)))

    def _open_vote(self, session) -> bool:
        """Still voting and before its deadline, if it has one: a proposal from a node before
        2026-12-31 does, and keeps `voting` here until the result comes."""
        if session.status != "voting":
            return False
        ends = getattr(session.proposal, "vote_deadline", None)
        return not ends or _instant(ends) > datetime.now(timezone.utc)

    def open_proposals(self, group_id: str) -> List[Dict[str, Any]]:
        """The open proposals of this chat, soonest deadline first: the proposal as it
        travels, the votes counted here, this node's own among them, and the seconds left
        (None: no deadline)."""
        me = getattr(self.p2p_manager, "node_id", None)
        now = datetime.now(timezone.utc)
        found = []
        for session in list(self.consensus_manager.sessions.values()):
            proposal = session.proposal
            # A peer names the 1:1 chat by our node id, and its window knows it by the peer's.
            chat = proposal.proposed_by if proposal.conversation_id == me else proposal.conversation_id
            if chat != group_id or not self._open_vote(session):
                continue
            votes = {node: {"vote": v.vote, "comment": v.comment or ""}
                     for node, v in (session.votes or {}).items()}
            ends = proposal.vote_deadline
            held = self._pending_vote_store().get(proposal.proposal_id)
            found.append({
                "proposal": proposal.to_dict(),
                "votes": votes,
                "my_vote": (votes.get(me) or {}).get("vote"),
                # Waiting for the records it judges: not cast yet.
                "held_vote": held.get("vote") if held else None,
                "seconds_left": int((_instant(ends) - now).total_seconds()) if ends else None,
            })
        return sorted(found, key=lambda row: (row["seconds_left"] is None, row["seconds_left"] or 0))

    def proposals_to_vote_on(self) -> List[Dict[str, Any]]:
        """The open proposals of every chat this node takes part in and has neither voted on
        nor holds a vote for."""
        me = getattr(self.p2p_manager, "node_id", None)
        return [
            session.proposal.to_dict()
            for session in list(self.consensus_manager.sessions.values())
            if self._open_vote(session)
            and me in (session.proposal.participants or ())
            and me not in (session.votes or {})
            and session.proposal.proposal_id not in self._pending_vote_store()
        ]

    def bridge_vote_refusal(self, proposal_id: str, group_id: str, edited: bool) -> Optional[Dict[str, Any]]:
        """Why a vote the group bridge sent is refused before it is counted, or None. A closed
        vote is left to `vote_knowledge_commit`, which says how it ended."""
        if edited:
            return {"status": "error", "reason": EDIT_REFUSED_REASON,
                    "message": "the group bridge votes on the text as proposed and cannot edit it"}
        session = self.consensus_manager.sessions.get(proposal_id)
        if session is None or session.proposal.conversation_id != group_id:
            return {"status": "error", "message": f"No proposal {proposal_id} in {group_id}"}
        if session.status == "voting" and not self._open_vote(session):
            return {"status": "error", "reason": "deadline_passed",
                    "message": f"The vote ended at {session.proposal.vote_deadline}; nothing was cast"}
        return None

    async def _on_vote_received(self, vote) -> None:
        """Broadcast a received vote to the UI so the vote panel updates in real time."""
        try:
            await self.local_api.broadcast_event("knowledge_vote_received", {
                "proposal_id": vote.proposal_id,
                "voter_node_id": vote.voter_node_id,
                "voter_name": vote.voter_node_id,
                "vote": vote.vote,
                "comment": vote.comment or "",
                "is_required_dissent": vote.is_required_dissent,
            })
        except Exception as e:
            logger.error("Error in _on_vote_received: %s", e, exc_info=True)

    async def _reindex_commit_into_agents(self, markdown_file: str) -> None:
        """Add an approved commit to the index of each agent allowed the shared layer.

        Lifted out of the approval handler so the gate can be tested. Inline, it sat
        behind everything else that handler does, and the one branch whose whole job is
        to refuse never ran: `L6 reindex skipped` has zero occurrences across every log
        on this machine, against 175 reindexes.

        Async because each agent's mutation now runs on that agent's index writer, and
        this handler runs on the event loop: waiting on the writer here would stop
        every other coroutine for as long as that agent's queue is busy, which can be
        a full rebuild. Awaiting costs the same wall-clock for the commit and nothing
        for anybody else.
        """
        firewall = self.firewall
        commit_path = self.dpc_home_dir / markdown_file
        if not commit_path.exists():
            return
        dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
        if not (dpc_agent_provider and hasattr(dpc_agent_provider, "_managers")):
            return
        for agent_mgr in dpc_agent_provider._managers.values():
            # Fail closed. The previous form was `if firewall and not …`, so a missing
            # firewall disabled the gate instead of the indexing — a permission that
            # silently stops being asked is worse than one that refuses.
            if firewall is None:
                logger.warning("MEM-3.7: L6 reindex skipped for %s — no firewall to ask",
                               agent_mgr.agent_id)
                continue
            if not firewall.can_agent_access_context("knowledge", profile_name=agent_mgr.agent_id):
                logger.info("MEM-3.7: L6 reindex skipped for %s (human_knowledge_access disabled)",
                            agent_mgr.agent_id)
                continue
            agent = agent_mgr._agent
            if not (agent and getattr(agent, "_embedding_provider", None)):
                continue
            index_dir = agent_mgr.agent_root / "state" / "memory_index"
            if not index_dir.exists():
                continue
            from .dpc_agent.index_keys import l6_key
            from .dpc_agent.index_writer import write_index_async
            from .dpc_agent.indexing_pipeline import replace_file_in_index
            # Same key shape as the startup sync, from the same helper, so the replace
            # finds the rows that sync wrote.
            _l6_key = l6_key(commit_path, self.dpc_home_dir / "knowledge")

            def _add_commit(agent_root=agent_mgr.agent_root, provider=agent._embedding_provider):
                return replace_file_in_index(agent_root, commit_path, provider, "L6", _l6_key)

            if await write_index_async(index_dir, _add_commit):
                logger.info("MEM-3.7: reindexed L6 commit %s for agent %s",
                            commit_path.name, agent_mgr.agent_id)
            else:
                logger.warning("MEM-3.7: L6 commit %s not indexed for %s — the index would not load",
                               commit_path.name, agent_mgr.agent_id)

    async def _reindex_group_commit_into_agents(self, group_id: str, commit_path: Path) -> None:
        """Add a group's approved commit to the index of each agent the group lists under
        this node, and no other agent's (ADR-056 Decision 6).

        No human_knowledge_access is asked: who reads a group row is Decision 4, asked at
        read time. Keyed `group/<group_id>/<file>` and labelled `group`, as the startup
        sync collects it, so the replace finds the rows that sync wrote.
        """
        if not commit_path.exists():
            return
        dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
        if not (dpc_agent_provider and hasattr(dpc_agent_provider, "_managers")):
            return
        from .dpc_agent.group_knowledge import group_metadata, lists_agent
        meta = group_metadata(commit_path.parent.parent)
        this_node = getattr(self.p2p_manager, "node_id", None) if self.p2p_manager else None
        if meta is None or meta.get("group_id") != group_id:
            logger.warning("Group commit %s not indexed: %s has no metadata.json naming %s",
                           commit_path.name, commit_path.parent.parent.name, group_id)
            return
        from .dpc_agent.index_keys import GROUP_LAYER, group_key
        from .dpc_agent.index_writer import write_index_async
        from .dpc_agent.indexing_pipeline import replace_file_in_index
        key = group_key(group_id, commit_path.name)
        for agent_mgr in dpc_agent_provider._managers.values():
            agent_root = getattr(agent_mgr, "agent_root", None)
            if agent_root is None or not lists_agent(meta, this_node, agent_root.name):
                continue
            agent = agent_mgr._agent
            if not (agent and getattr(agent, "_embedding_provider", None)):
                continue
            index_dir = agent_root / "state" / "memory_index"
            if not index_dir.exists():
                continue

            def _add_commit(agent_root=agent_root, provider=agent._embedding_provider):
                return replace_file_in_index(agent_root, commit_path, provider, GROUP_LAYER, key)

            if await write_index_async(index_dir, _add_commit):
                logger.info("Indexed group commit %s of %s for agent %s",
                            commit_path.name, group_id, agent_mgr.agent_id)
            else:
                logger.warning("Group commit %s not indexed for %s — the index would not load",
                               commit_path.name, agent_mgr.agent_id)

    def start_group_reindex(self, commit) -> None:
        """Index an applied group commit into its agents, in the background (the approval
        path and APPLY_KNOWLEDGE_COMMIT both call this)."""
        from dpc_protocol.markdown_manager import MarkdownKnowledgeManager
        try:
            folder = group_knowledge_dir(commit.conversation_id)
        except ValueError as e:
            logger.warning("Group commit %s not indexed: %s", commit.commit_id, e)
            return
        # The file as written, found by its id: the name depends on how the writer
        # spelled an empty topic.
        safe_topic = MarkdownKnowledgeManager.sanitize_filename(commit.topic or "knowledge")
        commit_path = (find_commit_file(folder, commit.commit_id)
                       or folder / f"{safe_topic}_{commit.commit_id}.md")
        group_id = commit.conversation_id
        commit_id = commit.commit_id

        async def _run() -> None:
            try:
                await self._reindex_group_commit_into_agents(group_id, commit_path)
            except Exception as e:
                logger.warning("Group commit %s reindex failed: %s", commit_id, e)

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            logger.debug("Group commit reindex not scheduled for %s: no running loop", commit_id)
            return
        self._reindex_tasks.add(task)
        task.add_done_callback(self._reindex_tasks.discard)

    async def _on_commit_approved(self, commit) -> None:
        """Notify the UI that consensus was reached and the commit was approved."""
        is_group = is_group_commit(commit.conversation_id)
        markdown_file = None
        try:
            # Store result for agent store-and-poll (get_proposal_result tool)
            from dpc_protocol.markdown_manager import MarkdownKnowledgeManager
            safe_topic = MarkdownKnowledgeManager.sanitize_filename(commit.topic or "knowledge")
            markdown_file = f"knowledge/{safe_topic}_{commit.commit_id}.md"
            if is_group:
                # ADR-056: the file is in the group's folder, relative to the home.
                folder = group_knowledge_dir(commit.conversation_id)
                found = find_commit_file(folder, commit.commit_id)
                name = found.name if found is not None else f"{safe_topic}_{commit.commit_id}.md"
                markdown_file = f"conversations/{folder.parent.name}/knowledge/{name}"
            self.pending_results[commit.proposal_id] = {
                "status": "approved",
                "commit_id": commit.commit_id,
                "topic": commit.topic,
                "markdown_file": markdown_file,
            }

            await self.local_api.broadcast_event("knowledge_commit_approved", {
                "commit_id": commit.commit_id,
                "topic": commit.topic,
                "summary": commit.summary,
                "approved_by": commit.approved_by,
                "vote_comments": commit.vote_comments,
                # So a group's knowledge list refreshes (ADR-056 Decision 2).
                "conversation_id": commit.conversation_id,
            })
            bridge = self._get_agent_telegram_bridge(commit.conversation_id)
            if bridge:
                await bridge.notify_knowledge_result(
                    proposal_id=commit.commit_id,
                    status="approved",
                    topic=commit.topic,
                    vote_comments=commit.vote_comments,
                )
        except Exception as e:
            logger.error("Error in _on_commit_approved: %s", e, exc_info=True)

        # MEM-3.7 trigger #2: incremental reindex for Active Recall (L6).
        # Off the request. Awaited here it cost 22 s on a 167-document index
        # while the voter's click had no answer and the dialog still offered a
        # live button — which is where the second click came from. Nothing in
        # the reply depends on the index: the commit is already written and
        # applied, and this path only ever logged its failures.
        # A group commit is not an L6 row: it goes into the agents its group lists,
        # under its own key (ADR-056 Decision 6).
        if is_group:
            self.start_group_reindex(commit)
            return
        self._start_reindex(markdown_file, commit.commit_id)

    def _start_reindex(self, markdown_file: str, commit_id: str) -> None:
        """Run the L6 reindex in the background, keeping a reference to it.

        A bare create_task is collectable while it runs, so the set is what
        keeps it alive; the callback discards it when it is done.
        """
        async def _run() -> None:
            try:
                await self._reindex_commit_into_agents(markdown_file)
            except Exception as e:
                logger.warning("MEM-3.7 L6 reindex failed for commit %s: %s", commit_id, e)

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            # No loop — a synchronous caller in a test. Nothing to schedule.
            logger.debug("MEM-3.7 L6 reindex not scheduled for %s: no running loop", commit_id)
            return
        self._reindex_tasks.add(task)
        task.add_done_callback(self._reindex_tasks.discard)

    async def _on_commit_rejected(self, proposal, votes: Dict[str, Any]) -> None:
        """Notify the UI that the proposal was rejected, including rejection reasons."""
        try:
            # Store result for agent store-and-poll
            self.pending_results[proposal.proposal_id] = {
                "status": "rejected",
                "commit_id": None,
                "topic": proposal.topic,
                "markdown_file": None,
            }

            rejection_comments = {
                v.voter_node_id: v.comment
                for v in votes.values()
                if v.vote == "reject" and v.comment
            }
            await self.local_api.broadcast_event("knowledge_commit_rejected", {
                "proposal_id": proposal.proposal_id,
                "topic": proposal.topic,
                "summary": proposal.summary,
                "rejected_by": [v.voter_node_id for v in votes.values() if v.vote == "reject"],
                "rejection_comments": rejection_comments,
            })
            bridge = self._get_agent_telegram_bridge(proposal.conversation_id)
            if bridge:
                await bridge.notify_knowledge_result(
                    proposal_id=proposal.proposal_id,
                    status="rejected",
                    topic=proposal.topic,
                    vote_comments=rejection_comments,
                )
        except Exception as e:
            logger.error("Error in _on_commit_rejected: %s", e, exc_info=True)

    async def _on_commit_applied(self, commit) -> None:
        """Reload local context and notify peers after a knowledge commit is applied."""
        try:
            logger.info(
                "Commit Applied - reloading local context after commit %s",
                commit.commit_id,
            )

            # Clear conversation monitor buffer for this conversation
            if commit.conversation_id:
                monitor = self._get_or_create_conversation_monitor(commit.conversation_id)
                if monitor.message_buffer:
                    # Name the buffer. "Clearing buffer for <conversation>" reads as
                    # "your conversation was cleared", and it is not: message_history,
                    # which the chat shows and syncs, is untouched here.
                    logger.info(
                        "Knowledge auto-detect buffer reset for %s after commit approval "
                        "(%d messages; chat history untouched)",
                        commit.conversation_id, len(monitor.message_buffer),
                    )
                    monitor.message_buffer = []
                    monitor.knowledge_score = 0.0

            # ADR-056 Decision 2: a group commit left personal.json as it was, so
            # there is no new context to reload or announce.
            if is_group_commit(commit.conversation_id):
                return

            # Reload context from disk
            context = self.pcm_core.load_context()

            # Update in P2PManager so context requests return latest data
            if self.p2p_manager:
                self.p2p_manager.local_context = context
                logger.info("Updated p2p_manager.local_context with new knowledge")

            # Compute new context hash (delegates to CoreService — uses device_context)
            new_context_hash = self._compute_context_hash()

            # Broadcast CONTEXT_UPDATED to all connected peers
            await self._broadcast_context_updated_to_peers(new_context_hash)

            # Emit event to UI
            await self.local_api.broadcast_event("personal_context_updated", {
                "message": f"Knowledge commit applied: {commit.topic}",
                "context_hash": new_context_hash,
            })

            # Knowledge extraction does NOT reset the conversation.
            # Chat and history remain — user explicitly starts New Session to clear.
            # Counter resets happen only via New Session (propose_new_session flow).
        except Exception as e:
            logger.error("Error in _on_commit_applied: %s", e, exc_info=True)
            import traceback
            traceback.print_exc()

    async def _on_commit_revision_needed(self, proposal, votes: Dict[str, Any]) -> None:
        """Callback when a knowledge commit proposal receives 'request_changes' votes."""
        try:
            change_requests = [
                {
                    "node_id": v.voter_node_id,
                    "comment": v.comment or "",
                    "is_required_dissent": v.is_required_dissent,
                }
                for v in votes.values()
                if v.vote == "request_changes" and (v.comment or "").strip()
            ]

            logger.info(
                "Revision needed for proposal %s: %d change request(s), %d of them with a comment",
                proposal.proposal_id,
                sum(1 for v in votes.values() if v.vote == "request_changes"),
                len(change_requests),
            )
            for cr in change_requests:
                logger.info(
                    "  %s: revision comment (%d chars)",
                    cr["node_id"][:20],
                    len(cr.get("comment") or ""),
                )

            await self.local_api.broadcast_event("knowledge_commit_revision_needed", {
                "proposal_id": proposal.proposal_id,
                "topic": proposal.topic,
                "summary": proposal.summary,
                "conversation_id": proposal.conversation_id,
                "change_requests": change_requests,
            })

            bridge = self._get_agent_telegram_bridge(proposal.conversation_id)
            if bridge:
                await bridge.notify_knowledge_result(
                    proposal_id=proposal.proposal_id,
                    status="revision_needed",
                    topic=proposal.topic,
                    change_requests=change_requests,
                )

            conv_id = proposal.conversation_id
            if (
                conv_id and conv_id.startswith("agent_")
                and self.consensus_manager.is_own_proposal(proposal.proposal_id)
            ):
                dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
                if dpc_agent_provider and hasattr(dpc_agent_provider, '_managers'):
                    agent_mgr = dpc_agent_provider._managers.get(conv_id)
                    if agent_mgr:
                        asyncio.create_task(
                            self._agent_auto_revise_proposal(agent_mgr, proposal, change_requests)
                        )
        except Exception as e:
            logger.error("Error in _on_commit_revision_needed: %s", e, exc_info=True)

    async def _agent_auto_revise_proposal(
        self, agent_mgr, proposal, change_requests: list
    ) -> None:
        """Ask the originating agent to revise its knowledge proposal based on change requests."""
        try:
            if not change_requests:
                return
            # The comments below go into an owner turn verbatim, so only a
            # proposal this node made may be revised here.
            if not self.consensus_manager.is_own_proposal(proposal.proposal_id):
                logger.warning(
                    "Not revising proposal %s for %s: this node did not propose it",
                    proposal.proposal_id, proposal.conversation_id,
                )
                return

            feedback_lines = "\n".join(
                f"- {cr['node_id']}: {cr['comment']}" for cr in change_requests
            )
            revision_prompt = (
                f"Your knowledge commit proposal for topic '{proposal.topic}' received change requests:\n\n"
                f"{feedback_lines}\n\n"
                f"Please revise the proposal entries to address the feedback. "
                f"Reply ONLY with a JSON object:\n"
                f'{{"summary": "...", "entries": [{{"content": "...", "confidence": 0.9, "tags": []}}]}}'
            )

            logger.info(
                "Asking agent %s to revise proposal %s",
                agent_mgr.agent_id, proposal.proposal_id,
            )
            # _skip_history=True: revision_prompt is a synthetic system message,
            # not real user input. Saving it to history.json would pollute Ark's
            # archive readers (archive.py role:user filter) and corrupt
            # introspection (ARCH-9 / S23). Same rationale as the voting bypass
            # at line 397-399 (#20/#10/#16) — synthetic prompts must not appear
            # as user turns in conversation history.
            # The comments are pasted into the turn verbatim, so whoever wrote them asked for
            # it too (ADR-053, Zcode's review): with a comment from a node that is not one of
            # the owner's own, that node is the turn's asker, and a flagged tool the revision
            # reaches for asks the owner first.
            me = getattr(self.p2p_manager, "node_id", None)
            own = set(self._own_nodes()) | ({me} if me else set())
            foreign = [cr.get("node_id") for cr in change_requests
                       if cr.get("node_id") and cr.get("node_id") not in own]
            revise_asker = None
            if foreign:
                from .dpc_agent.agent import ASKER_UNKNOWN, Asker
                revise_asker = Asker(ASKER_UNKNOWN, str(foreign[0])[:16], str(foreign[0]),
                                     is_owner=False, verified=False)
            response = await agent_mgr.process_message(
                message=revision_prompt,
                conversation_id=proposal.conversation_id,
                include_context=False,
                _skip_history=True,
                message_source="ui",  # the owner's proposal, revised on this node
                **({"asker": revise_asker} if revise_asker is not None else {}),
            )

            if not response:
                logger.warning(
                    "Agent returned empty revision response for %s", proposal.proposal_id
                )
                return

            import re as _re
            json_match = _re.search(r'\{.*\}', response, _re.DOTALL)
            if not json_match:
                logger.warning(
                    "Agent revision response contained no JSON: %s", response[:200]
                )
                return

            revision = json.loads(json_match.group())
            updated_summary = revision.get("summary") or None
            raw_entries = revision.get("entries") or []

            if not raw_entries:
                logger.warning("Agent revision produced 0 entries for %s", proposal.proposal_id)
                return

            from dpc_protocol.pcm_core import KnowledgeEntry, KnowledgeSource
            updated_entries = []
            for raw in raw_entries:
                updated_entries.append(KnowledgeEntry(
                    content=raw.get("content", ""),
                    confidence=float(raw.get("confidence", 0.8)),
                    tags=raw.get("tags", []),
                    source=KnowledgeSource(
                        type="ai_summary",
                        conversation_id=proposal.conversation_id,
                    ),
                ))

            async def _no_op_broadcast(msg):
                pass

            ok = await self.consensus_manager.revise_proposal(
                proposal_id=proposal.proposal_id,
                updated_summary=updated_summary,
                updated_entries=updated_entries,
                broadcast_func=_no_op_broadcast,
            )

            if ok:
                logger.info(
                    "Agent %s resubmitted revised proposal %s",
                    agent_mgr.agent_id, proposal.proposal_id,
                )
                await self.local_api.broadcast_event(
                    "knowledge_commit_proposed", proposal.to_dict()
                )
            else:
                logger.warning(
                    "revise_proposal returned False for %s (wrong state?)",
                    proposal.proposal_id,
                )
        except json.JSONDecodeError as e:
            logger.warning(
                "Agent revision JSON parse error for %s: %s", proposal.proposal_id, e
            )
        except Exception as e:
            logger.error("Error in _agent_auto_revise_proposal: %s", e, exc_info=True)

    async def _on_commit_signed(self, commit) -> None:
        """Sign the commit with our private key and broadcast COMMIT_SIGNED to participants."""
        try:
            from dpc_protocol.commit_integrity import CommitSigner
            from cryptography.hazmat.primitives import serialization as _ser

            key_path = self.dpc_home_dir / NODE_KEY
            if not key_path.exists():
                logger.debug("_on_commit_signed: key file not found, skipping")
                return

            with open(key_path, 'rb') as f:
                private_key = _ser.load_pem_private_key(f.read(), password=None)

            signer = CommitSigner(self.p2p_manager.node_id, private_key)
            signature_b64 = signer.sign_commit(commit.commit_hash)

            payload = {
                "commit_id": commit.commit_id,
                "commit_hash": commit.commit_hash,
                "node_id": self.p2p_manager.node_id,
                "signature": signature_b64,
            }
            # ADR-056 Decision 8: lets the receiver find a group commit in the group's
            # folder after a restart; an older node ignores the key.
            if commit.conversation_id:
                payload["conversation_id"] = commit.conversation_id

            participants = commit.participants or []
            for peer_id in participants:
                if peer_id == self.p2p_manager.node_id:
                    continue
                try:
                    await self.p2p_manager.send_message_to_peer(
                        peer_id, {"command": "COMMIT_SIGNED", "payload": payload}
                    )
                    logger.debug(
                        "Sent COMMIT_SIGNED to %s for commit %s",
                        peer_id[:20], commit.commit_id[:12],
                    )
                except Exception as e:
                    logger.debug("Could not send COMMIT_SIGNED to %s: %s", peer_id[:20], e)
        except Exception as e:
            logger.error("Error in _on_commit_signed: %s", e, exc_info=True)

    async def _on_commit_ack(self, commit) -> None:
        """Broadcast COMMIT_ACK to all participants confirming this node applied the commit."""
        try:
            participants = commit.participants or []
            payload = {
                "commit_id": commit.commit_id,
                "node_id": self.p2p_manager.node_id,
                "participants": participants,
            }

            for peer_id in participants:
                if peer_id == self.p2p_manager.node_id:
                    continue
                try:
                    await self.p2p_manager.send_message_to_peer(
                        peer_id, {"command": "COMMIT_ACK", "payload": payload}
                    )
                    logger.debug(
                        "Sent COMMIT_ACK to %s for commit %s",
                        peer_id[:20], commit.commit_id[:12],
                    )
                except Exception as e:
                    logger.debug("Could not send COMMIT_ACK to %s: %s", peer_id[:20], e)
        except Exception as e:
            logger.error("Error in _on_commit_ack: %s", e, exc_info=True)

    async def _on_apply_retransmit(self, commit, node_ids: List[str]) -> None:
        """Hand the whole commit to participants that never ACKed it.

        The counterpart of `_on_commit_ack`: that one says «I applied it», this one
        answers the silence. A node that failed its own apply cannot ask for the
        commit — it does not know there is one — so the commit has to be pushed.
        """
        from dpc_protocol.knowledge_commit import ApplyKnowledgeCommitMessage

        message = ApplyKnowledgeCommitMessage.create(commit)
        for peer_id in node_ids:
            if peer_id == self.p2p_manager.node_id:
                continue
            try:
                await self.p2p_manager.send_message_to_peer(
                    peer_id, {"command": message.command, "payload": message.payload}
                )
                logger.info(
                    "Retransmitted commit %s to %s (no COMMIT_ACK within the window)",
                    commit.commit_id[:12], peer_id[:20],
                )
            except Exception as e:
                logger.warning(
                    "Could not retransmit commit %s to %s: %s",
                    commit.commit_id[:12], peer_id[:20], e,
                )

    async def _on_commit_apply_failed(self, commit, error_msg: str) -> None:
        """Surface apply failures to the UI."""
        logger.error(
            "Failed to apply knowledge commit %s: %s",
            getattr(commit, 'commit_id', '?'), error_msg,
        )
        await self.local_api.broadcast_event("knowledge_commit_apply_failed", {
            "topic": getattr(commit, 'topic', 'unknown'),
            "commit_id": getattr(commit, 'commit_id', None),
            # Which card it ends, and in which chat.
            "proposal_id": getattr(commit, 'proposal_id', None),
            "conversation_id": getattr(commit, 'conversation_id', None),
            "error": error_msg,
        })

    async def _broadcast_commit_result(
        self, result_payload: dict, participants: List[str]
    ) -> None:
        """Broadcast KNOWLEDGE_COMMIT_RESULT to remote participants and emit UI event.

        Solo-vote conversations (local_ai, ai_*, agent_*, agent-*, telegram-*) set
        participants to [local_node_id] for voting. The local node is never in
        p2p_manager.peers, so iterating it produced a misleading "Broadcasted"
        log with zero recipients. Filter self out before iterating.
        """
        message = {"command": "KNOWLEDGE_COMMIT_RESULT", "payload": result_payload}
        local_node_id = self.p2p_manager.node_id
        remote_participants = [p for p in participants if p != local_node_id]

        for node_id in remote_participants:
            if node_id in self.p2p_manager.peers:
                try:
                    await self.p2p_manager.send_message_to_peer(node_id, message)
                    logger.info("Sent KNOWLEDGE_COMMIT_RESULT to %s", node_id[:20])
                except Exception as e:
                    logger.error(
                        "Failed to send result to %s: %s", node_id[:20], e, exc_info=True
                    )
            else:
                logger.debug(
                    "Participant %s not connected, skipping result broadcast", node_id[:20]
                )

        await self.local_api.broadcast_event("knowledge_commit_result", result_payload)

    # --- Session / Conversation Management ---

    async def reset_conversation(self, conversation_id: str) -> Dict[str, Any]:
        """Reset conversation history (internal, called after approval)."""
        try:
            monitor = self._get_or_create_conversation_monitor(conversation_id)
            monitor.reset_conversation()
            logger.info("Reset Conversation - cleared history for %s", conversation_id)
            await self.local_api.broadcast_event(
                "conversation_reset", {"conversation_id": conversation_id}
            )
            return {"status": "success", "message": "Conversation reset successfully"}
        except Exception as e:
            logger.error("Error resetting conversation: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def get_conversation_settings(self, conversation_id: str) -> Dict[str, Any]:
        """Get per-conversation settings including history persistence."""
        try:
            monitor = self._get_or_create_conversation_monitor(conversation_id)
            # What the chat does, not what its file says: a one-to-one chat is never saved.
            settings = {**monitor._load_conversation_settings(),
                        "persist_history": monitor.persist_history}
            return {"status": "success", "settings": settings}
        except Exception as e:
            logger.error("Error getting conversation settings: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def set_conversation_persist_history(self, conversation_id: str, persist: bool) -> Dict[str, Any]:
        """Set whether to persist history for a conversation. Turning it on is refused for a
        one-to-one chat with a peer: such a chat is ephemeral by decision."""
        if persist and conversation_id.startswith("dpc-node-"):
            return {"status": "error", "reason": "one_to_one_is_ephemeral",
                    "message": ("A one-to-one chat is not saved. To keep a conversation with this "
                                "peer, create a group with it: a group's history is saved. A "
                                "history.json that an older version left in this chat's folder "
                                "stays there until this setting is turned off or the chat is deleted.")}
        try:
            monitor = self._get_or_create_conversation_monitor(conversation_id)
            success = monitor.set_persist_history(persist)
            if not success:
                return {"status": "error", "message": "Failed to save settings"}

            if persist and monitor.message_history:
                monitor.save_history()
            elif not persist:
                monitor.clear_history()

            await self.local_api.broadcast_event(
                "conversation_settings_changed",
                {"conversation_id": conversation_id, "persist_history": persist}
            )
            return {"status": "success", "persist_history": persist}
        except Exception as e:
            logger.error("Error setting conversation persistence: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def delete_conversation(self, conversation_id: str) -> Dict[str, Any]:
        """Delete an entire conversation including history, settings, and files."""
        try:
            if conversation_id.startswith("group-"):
                group = self.group_manager.get_group(conversation_id)
                if group is None:
                    return {"status": "error", "message": f"Group {conversation_id} not found"}
                # Deleting a group's conversation is leaving it, and the creator
                # cannot leave (Mike's call, 2026-10-23): say so, rather than
                # "not found" for a group this node holds.
                if group.created_by and group.created_by == self.group_manager.node_id:
                    return {"status": "error",
                            "message": "This node created the group, and the creator cannot "
                                       "leave it; delete the group instead"}
                success = self.group_manager.leave_group(conversation_id)
                if not success:
                    return {"status": "error", "message": "Group not found or could not be deleted"}
            else:
                # The id comes from the UI: refused here unless it names a folder
                # under ~/.dpc/conversations (no '..', separator or drive).
                if not conversation_paths.is_safe_conversation_id(conversation_id):
                    return {"status": "error", "message": f"Not a conversation id: {conversation_id!r}"}
                if conversation_id in self.conversation_monitors:
                    monitor = self.conversation_monitors[conversation_id]
                    if not monitor.delete_conversation_folder():
                        return {"status": "error",
                                "message": f"Could not delete the folder of {conversation_id}"}
                    del self.conversation_monitors[conversation_id]
                else:
                    import shutil
                    from dpc_protocol.paths import dpc_home
                    base = dpc_home() / "conversations"
                    # Every folder that holds this conversation, a slugged one included.
                    for conv_dir in conversation_paths.existing_store_dirs(base, conversation_id):
                        shutil.rmtree(conv_dir)

            logger.info("Deleted conversation: %s", conversation_id)
            await self.local_api.broadcast_event(
                "conversation_deleted", {"conversation_id": conversation_id}
            )
            return {"status": "success", "message": "Conversation deleted successfully"}
        except Exception as e:
            logger.error("Error deleting conversation: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}
