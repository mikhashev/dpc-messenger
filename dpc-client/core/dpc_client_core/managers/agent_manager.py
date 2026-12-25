"""
DPC Agent Manager - Integration layer between DPC and embedded agent.

Manages:
- Agent lifecycle (initialization, shutdown)
- Configuration loading
- Context integration with DPC
- Event forwarding to DPC UI
- Telegram notifications for agent events

This manager bridges the embedded DpcAgent with DPC Messenger's CoreService.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import sys
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from ..dpc_agent.agent import DpcAgent, AgentConfig, TELEGRAM_OWNER_MESSAGE_SOURCE
from ..dpc_agent.loop import research_limit_rounds, stop_note_text, without_tag_calls
from ..dpc_agent.run_gate import RunGate, StoppedWhileWaiting, _RUN_GATES, get_run_gate, hold, turn_title  # noqa: F401
from ..providers.base import ModelNotCachedError
from .llama_server_supervisor import leave_card_queue, runs_on_a_local_engine
from ..dpc_agent.utils import get_agent_root, ensure_agent_dirs, utc_now_iso
from ..dpc_agent.events import get_event_emitter, EventType
from .. import agent_status
from ..agent_dm import PEER_DM_SOURCE
from ..conversation_monitor import ConversationMonitor, TURN_END_VALUES
from ..tool_detail import clip_tool_calls

if TYPE_CHECKING:
    from ..service import CoreService
    from ..llm_manager import LLMManager

log = logging.getLogger(__name__)

# The text a run returns when it only thought; not an answer on its own.
_THINKING_FALLBACK = "(thinking completed - see reasoning for details)"

# The doors of an agent's own 1:1 chat with a person, and the door name the
# agent is told (AN-AGENT-IS-TOLD-THE-CHAT-TYPE-ONLY-IN-A-GROUP-...).
_ONE_TO_ONE_DOORS = {
    "ui": "ui",
    "telegram_owner": "telegram",
    "telegram": "telegram",
    "discord": "discord",
}

# The doors the owner's own typed message comes through, and the kind its record
# then carries: the line the agent reads says a human wrote it
# (A-HISTORY-LINE-DOES-NOT-SAY-WHETHER-ITS-AUTHOR-CAN-DECIDE). Not
# `is_owner_caller`'s set: a bridge ("external_agent") is one of the owner's
# doors for permission, but its post is an agent's, and the bridge's own writer
# stamps that record. Every other source — a Telegram stranger, Discord, no
# source at all — stores no kind: this node cannot know who typed those, and a
# scheduled task's prompt is written by the scheduler, not typed at all.
_HUMAN_PROMPT_SOURCES = frozenset({"ui", TELEGRAM_OWNER_MESSAGE_SOURCE})


def one_to_one_chat_context(
    conversation_id: str,
    message_source: Optional[str],
    sender_name: str,
    agent_name: str,
    owner_name: str,
    owner_node_id: str,
    chat_name: str = "",
    telegram_chat_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The chat block of a turn in the agent's own 1:1 chat with a person.

    The group doors build theirs in service._group_chat_context; a turn from a
    1:1 door had none, so turn_context said only {id, type: chat} and the agent
    had to guess. Same keys as the group block (`chat_type`, `chat_name`,
    `chat_id`, `description`, `participants`), plus `door` and `person`.

    Only what is fixed for the conversation goes in (no time, no counter), so the
    block reads the same on every turn of one chat. None for any other door, and
    for a Telegram group chat (a negative chat id): that is not a 1:1.
    """
    door = _ONE_TO_ONE_DOORS.get(message_source or "")
    if door is None:
        return None
    if door == "telegram" and str(telegram_chat_id or "").startswith("-"):
        return None
    if message_source in ("ui", "telegram_owner"):
        # The owner of this node, whatever name the door gave.
        person = {"name": owner_name or "User", "node_id": owner_node_id, "is_owner": True}
        person_label = f"{person['name']} (User)"
    else:
        name = sender_name if sender_name and sender_name != "User" else "unknown"
        person = {"name": name, "is_owner": False}
        person_label = name if door == "discord" else f"{name} (Telegram)"
    if door == "telegram" and telegram_chat_id:
        person["telegram_chat_id"] = str(telegram_chat_id)
    return {
        "chat_type": "1:1",
        "chat_name": chat_name or conversation_id,
        "chat_id": conversation_id,
        "description": "",
        "participants": [person_label, f"{agent_name} [agent on this node]"],
        "door": door,
        "person": person,
    }


# One run at a time per agent, across every surface that can start one.
#
# Keyed by agent identity rather than held on an object, because neither object
# is unique per agent: the manager builds a second DpcAgent per provider alias
# over the same agent_root, and a second provider instance would build a second
# manager. A gate on either would be two gates over one set of files.
#
# The gate is a `RunGate`, a lock that keeps its waiters (ADR-046 point 8); it
# and the registry `_RUN_GATES` live in `dpc_agent/run_gate.py`, where the
# agent's turn and the chats waiting for it are read from.


class DpcAgentManager:
    """
    Manages the embedded agent within DPC Messenger.

    This is the main integration point between DPC and the autonomous agent.
    It handles:
    - Agent initialization with DPC's LLMManager
    - Configuration from DPC settings
    - Context integration (personal, device context from DPC)
    - Event forwarding to DPC's UI
    - Telegram notifications for agent monitoring
    """

    def __init__(self, service: "CoreService", config: Dict[str, Any], agent_id: Optional[str] = None):
        """
        Initialize the agent manager.

        Args:
            service: DPC CoreService instance
            config: Agent configuration from settings
            agent_id: Optional agent ID for this manager (used for per-agent Telegram config)
        """
        import threading
        self.service = service
        self.config = config
        self.agent_id = agent_id  # Store agent_id for per-agent configuration
        # One run at a time per agent identity, not per manager object: a second
        # provider instance would otherwise hand the same agent a second gate,
        # which is the failure that disqualified putting this on the agent.
        self._run_gate = get_run_gate(agent_id)
        self._agent_display_name: str | None = None  # Cached display name from config.json
        self._stop_event = threading.Event()
        self._interrupt_events: Dict[str, asyncio.Event] = {}
        # Second press: abandon the model call in flight (loop.py _chat_unless_killed).
        self._kill_events: Dict[str, asyncio.Event] = {}
        # The Stop lines of the turn running in each conversation, `{kind, who, ts, text}`, kept
        # for the record of the turn (`take_stop_notes`), and who pressed the Stop that began them.
        self._stop_notes: Dict[str, List[Dict[str, str]]] = {}
        self._stop_who: Dict[str, str] = {}

        # Get firewall reference from CoreService
        self.firewall = getattr(service, "firewall", None)

        # Storage paths
        self.agent_root = get_agent_root(agent_id)
        ensure_agent_dirs(agent_id)

        # Agent instances (Phase 3: per-provider agents)
        # Key: provider_alias, Value: DpcAgent instance
        self._agents: Dict[str, DpcAgent] = {}
        # A chat whose messages name an alias other than the configured one: chat -> alias.
        self._chat_aliases: Dict[str, str] = {}
        # Default agent for backward compatibility
        self._agent: Optional[DpcAgent] = None
        # Last agent that processed a message (for cap_info retrieval)
        self._last_used_agent: Optional[DpcAgent] = None

        # Telegram bridge for notifications
        self._telegram_bridge = None
        # Every start and stop of the bridge takes this. A start builds the bridge and
        # then awaits its login, so two that overlap leave the first polling with no
        # owner and Telegram answers 409 Conflict. Not re-entrant: a locked path
        # calls only the *_unlocked parts.
        self._telegram_bridge_lock = asyncio.Lock()

        self._memory_indexes_initialized = False

        # The start in flight, shared by every caller: `start()` assigns `_agent` before
        # its first await, so `_agent` set does not mean the task processor, the memory
        # indexes and the Telegram bridge are up. Whoever arrives during a start awaits
        # this task instead of reading a half-started manager. `_stop_count` lets a start
        # see that a stop() landed while it was awaiting.
        self._start_task: Optional["asyncio.Task[None]"] = None
        self._stop_count = 0
        self._start_task_stops = 0  # `_stop_count` when `_start_task` was launched

        # Eagerly load display name from config.json
        self._agent_display_name = self._load_display_name()

        # Conversation monitors for agent sessions (reuse existing ConversationMonitor)
        # Key: conversation_id, Value: ConversationMonitor instance
        self._agent_monitors: Dict[str, ConversationMonitor] = {}

        # Per-agent daily quota (ADR-022 Task 07)
        self._daily_tokens_used: int = 0
        self._daily_tokens_date: str = ""

        log.info(f"DpcAgentManager initialized (agent_id={agent_id or 'singleton'}) with storage at {self.agent_root}")

    def _load_display_name(self) -> str:
        """Read agent display name from config.json, fall back to agent_id."""
        if not self.agent_id:
            return "DPC Agent"
        try:
            from dpc_client_core.dpc_agent.utils import load_agent_config
            cfg = load_agent_config(self.agent_id)
            if cfg and cfg.get("name"):
                return cfg["name"]
        except Exception:
            pass
        return self.agent_id

    @property
    def agent(self) -> DpcAgent:
        """Get the default agent instance, initializing if needed."""
        if self._agent is None:
            raise RuntimeError("Agent not initialized. Call start() first.")
        return self._agent

    def _get_or_create_agent_for_provider(self, provider_alias: str) -> DpcAgent:
        """
        Get or create an agent configured with a specific LLM provider.

        Phase 3: Per-agent provider selection - allows different agents to use
        different underlying LLM providers.

        Args:
            provider_alias: The LLM provider alias to configure the agent with

        Returns:
            DpcAgent instance configured with the specified provider
        """
        # Check if we already have an agent for this provider
        if provider_alias in self._agents:
            return self._agents[provider_alias]

        # If no provider specified or same as default, use default agent
        # `_execute_agent_query` passes the conversation id, which is the agent's own,
        # when the chat names no alias.
        if not provider_alias or (self._agent and provider_alias in ("dpc_agent", self.agent_id)):
            if self._agent is None:
                raise RuntimeError("Default agent not initialized. Call start() first.")
            return self._agent

        # Create a new agent with the specified provider
        log.info(f"Creating new agent with provider: {provider_alias}")

        # Get LLMManager from CoreService
        llm_manager = getattr(self.service, "llm_manager", None)
        if llm_manager is None:
            raise RuntimeError("CoreService does not have llm_manager")

        # Build agent config
        agent_config = AgentConfig(
            budget_usd=self.config.get("budget_usd"),
            max_rounds=self.config.get("max_rounds", 200),
            research_limit_rounds=research_limit_rounds(self.config),
            enable_task_queue=False,
            **self._billing_kwargs(),
        )

        # Create agent with specific provider
        new_agent = DpcAgent(
            llm_manager=llm_manager,
            config=agent_config,
            agent_root=self.agent_root,
            firewall=self.firewall,
            provider_alias=provider_alias,   # Phase 3: Use specific provider
            firewall_profile=self.agent_id,  # Per-agent profile key for per-agent permissions
            service=self.service,            # For tools that need service access
            compute_host=self._host_of_alias(provider_alias),  # Remote peer for LLM inference
            run_gate=self._run_gate,          # Same gate as process_message — the queue is the second door
            # The default agent's queue, not a second one over the same file: the
            # default agent's processor is the one that runs it (chat #114).
            task_queue=self._agent.queue if self._agent is not None else None,
        )
        self._wire_alias_agent(new_agent, provider_alias)

        # Cache for reuse
        self._agents[provider_alias] = new_agent
        log.info(f"Created and cached agent for provider: {provider_alias}")

        return new_agent

    def _previous_answer_notes(self) -> Dict[str, str]:
        """The per-conversation lines about an answer that reported actions its turn never
        performed (DpcAgent._previous_answer_notes), one dict for every agent object of this
        agent: a chat switched to another alias reads the line on the next turn, and one
        switched back does not read a line already spent. In memory."""
        return self.__dict__.setdefault("_unbacked_claim_notes", {})

    def _wire_alias_agent(self, agent: DpcAgent, provider_alias: str) -> None:
        """Give a per-alias agent what the default agent has for scheduled tasks:
        the one queue, the alias its tasks wake on, and the run's chat progress,
        Stop and Telegram delivery (the default agent's wiring is in start())."""
        agent._unbacked_claim_notes = self._previous_answer_notes()
        if self._agent is not None:
            agent.queue = self._agent.queue
        agent._wake_alias = provider_alias
        agent._telegram_send_fn = self._deliver_telegram_result
        agent._task_progress_scope = self._task_progress_scope
        agent._task_notice_fn = self._post_task_notice

    def _agent_for_task(self, task: Any) -> Optional[DpcAgent]:
        """The agent object a queued task runs on: the per-alias agent it was
        scheduled through (rebuilt after a restart while the alias is still a
        provider), else the default agent, with a line in the log."""
        alias = ((getattr(task, "data", None) or {}).get("_provider_alias") or "")
        if not alias:
            return self._agent
        if alias in self._agents:
            return self._agents[alias]
        providers = getattr(getattr(self.service, "llm_manager", None), "providers", None) or {}
        if alias in providers:
            try:
                return self._get_or_create_agent_for_provider(alias)
            except Exception as e:
                log.warning("Task %s: agent for alias %r not built (%s); it runs on the default agent",
                            getattr(task, "id", "?"), alias, e)
                return self._agent
        log.warning("Task %s was scheduled on alias %r, which no longer exists; it runs on the "
                    "default agent", getattr(task, "id", "?"), alias)
        return self._agent

    async def _post_task_notice(self, task: Any, text: str) -> None:
        """Put a line about a scheduled task that did not run into the chat it
        would have answered in, where the agent and the person both read it: a
        group gets it as the agent's post, any other chat as the task's prompt
        closed by the line, and a Telegram chat it came from gets it too."""
        data = getattr(task, "data", None) or {}
        conversation_id = data.get("_reply_conversation_id") or ""
        if isinstance(conversation_id, str) and conversation_id.startswith("group-"):
            sender = getattr(self._agent, "display_name", None) or self._agent_display_name or self.agent_id
            try:
                await self.service.send_group_agent_message(
                    group_id=conversation_id, agent_name=sender, text=text,
                )
            except Exception as e:
                log.warning("Notice for task %s not posted to %s: %s",
                            getattr(task, "id", "?"), conversation_id, e)
        elif conversation_id:
            try:
                monitor = self._get_or_create_agent_monitor(conversation_id)
                task_type = getattr(task, "task_type", None) or "chat"
                prompt = str(data.get("text") or data.get("message") or "") or f"({task_type})"
                self._record_prompt(monitor, prompt, f"Scheduled {task_type}", task_type=task_type,
                                    message_source=data.get("_message_source"))
                monitor.add_message(
                    role="assistant",
                    content=text,
                    timestamp=utc_now_iso(),
                    sender_node_id=conversation_id,
                    sender_name=self._agent_display_name or self.agent_id or "DPC Agent",
                    turn_end="guard",
                    message_source=data.get("_message_source"),
                )
                monitor.save_history()
            except Exception as e:
                log.warning("Notice for task %s not recorded in %s: %s",
                            getattr(task, "id", "?"), conversation_id, e)
            await self._broadcast_history_to_ui(conversation_id)
        telegram_chat_id = data.get("_reply_telegram_chat_id")
        if telegram_chat_id:
            await self._deliver_telegram_result(telegram_chat_id, text)

    def is_starting(self) -> bool:
        """True while a start is in flight (the agent object may already exist)."""
        task = self._start_task
        return task is not None and not task.done()

    async def start(self) -> None:
        """Initialize the agent and Telegram bridge; one start at a time.

        A caller arriving while a start runs waits for that start and returns when it
        has finished (or raises what it raised). A start that failed is not kept: the
        next caller starts again. An agent that is switched off returns without one.
        Callers are shielded, so one of them being cancelled does not cancel the start
        the others wait for.
        """
        while True:
            task = self._start_task
            if task is not None and not task.done():
                if self._start_task_stops == self._stop_count:
                    await asyncio.shield(task)
                    return
                # Started before a stop(): it is going to leave the manager stopped.
                # Wait it out (its outcome is not ours), then start afresh below.
                await asyncio.wait({task})
                continue
            if self._agent is not None:
                log.warning("Agent already initialized")
                return
            # No older start is running now, so the stop flag of an earlier stop()
            # can be lowered: this start builds the bridge and runs the loops.
            self._stop_event.clear()
            self._start_task_stops = self._stop_count
            task = asyncio.ensure_future(self._start_once())
            self._start_task = task
            await asyncio.shield(task)
            return

    async def _start_once(self) -> None:
        """The start itself; only `start()` calls it, never two at once."""
        stops_before = self._start_task_stops
        try:
            await self._start_body(stops_before)
        except BaseException:
            # A half-built agent must not pass for a started one on the next call.
            if self._stop_count == stops_before and self._agent is not None:
                try:
                    self._agent.stop_task_processor()
                except Exception:
                    pass
                self._agent = None
            raise
        if self._stop_count != stops_before:
            # stop() landed while this start was awaiting: leave the manager stopped.
            if self._agent is not None:
                self._agent.stop_task_processor()
                self._agent = None
            await self._stop_telegram_bridge()

    async def _start_body(self, stops_before: int) -> None:

        # Check if agent is enabled: per-agent profile overrides global dpc_agent setting
        _per_agent_enabled = (
            self.firewall.get_agent_profile_settings(self.agent_id) if (self.firewall and self.agent_id) else None
        )
        _agent_enabled = (
            _per_agent_enabled.get('enabled', self.firewall.dpc_agent_enabled)
            if _per_agent_enabled is not None
            else (self.firewall.dpc_agent_enabled if self.firewall else True)
        )
        if not _agent_enabled:
            log.warning("DPC Agent is disabled (firewall profile=%s) - not starting", self.agent_id or 'global')
            return

        # Build agent config (tool control is via firewall, not config)
        # Per-agent profile overrides global dpc_agent settings
        _per_agent_profile = (
            self.firewall.get_agent_profile_settings(self.agent_id)
            if (self.firewall and self.agent_id)
            else None
        )

        from dpc_client_core.dpc_agent.memory_config import get_memory_config
        _mem_cfg_for_agent = get_memory_config(_per_agent_profile or self.config)
        agent_config = AgentConfig(
            budget_usd=self.config.get("budget_usd"),
            max_rounds=self.config.get("max_rounds", 200),
            research_limit_rounds=research_limit_rounds(self.config),
            enable_task_queue=self.config.get("enable_task_queue", True),
            **self._billing_kwargs(),
            embedding_model=_mem_cfg_for_agent.embedding_model,
        )

        # Get LLMManager from CoreService
        llm_manager = getattr(self.service, "llm_manager", None)
        if llm_manager is None:
            raise RuntimeError("CoreService does not have llm_manager")

        # Create agent with firewall for tool control
        agent = self._agent = DpcAgent(
            llm_manager=llm_manager,
            config=agent_config,
            agent_root=self.agent_root,
            firewall=self.firewall,           # Firewall controls tool access
            firewall_profile=self.agent_id,  # Per-agent profile key for per-agent permissions
            service=self.service,             # For tools that need firewall access
            provider_alias=self.config.get("provider_alias"),  # Per-agent Main LLM for inference
            compute_host=self.config.get("compute_host", ""),  # Remote peer for LLM inference
            run_gate=self._run_gate,          # Same gate as process_message — the queue is the second door
        )
        # The one processor runs every task of this agent root, each on the agent
        # object it was scheduled through; a per-alias agent built before this
        # start takes this queue now.
        agent._task_agent_for = self._agent_for_task
        agent._task_notice_fn = self._post_task_notice
        agent._unbacked_claim_notes = self._previous_answer_notes()
        for alias, cached in self._agents.items():
            self._wire_alias_agent(cached, alias)

        # Start task processor if enabled
        if agent_config.enable_task_queue:
            await agent.start_task_processor()
            log.info("Task processor started")

        if getattr(self.service, "skip_knowledge_index", False):
            log.info(
                "Memory init deferred for agent %s (--skip-knowledge-index); "
                "first agent prompt will trigger lazy init",
                self.agent_id or "singleton",
            )
        else:
            await self._init_memory_indexes()

        # Initialize Telegram bridge for agent notifications
        await self._start_telegram_bridge()
        if self._stop_count != stops_before:
            return  # stopped meanwhile; _start_once leaves the manager stopped

        # Wire Telegram send-back so scheduled tasks can deliver their results
        agent._telegram_send_fn = self._deliver_telegram_result

        # Wire the same live activity a chat turn shows into scheduled task runs
        agent._task_progress_scope = self._task_progress_scope

        # Check for unconsumed morning brief from sleep pipeline (ADR-014)
        try:
            import json as _json
            from dpc_protocol.paths import dpc_home
            _conv_dir = dpc_home() / "conversations" / self.agent_id
            _brief_path = _conv_dir / "morning_brief.json"
            if _brief_path.exists():
                _brief = _json.loads(_brief_path.read_text(encoding="utf-8"))
                if not _brief.get("consumed", False):
                    from dpc_client_core.service import CoreService
                    chat_text = CoreService._format_morning_brief(_brief)
                    monitor = self._get_or_create_agent_monitor(self.agent_id)
                    if monitor:
                        from datetime import datetime, timezone
                        monitor.add_message(
                            "assistant", chat_text,
                            sender_node_id=self.agent_id,
                            sender_name=self._agent_display_name or self.agent_id,
                            timestamp=datetime.now(timezone.utc).isoformat(),
                        )
                        monitor.save_history()
                        _brief["consumed"] = True
                        _brief_path.write_text(_json.dumps(_brief, ensure_ascii=False, indent=2), encoding="utf-8")
                        log.info("Morning brief posted to chat for %s", self.agent_id)
        except Exception as e:
            log.debug("Morning brief startup check skipped: %s", e)

        log.info("DpcAgent started successfully")

    def _this_node_for_group_knowledge(self) -> Optional[str]:
        """This node's id, as the group gates read it (the agent's own lookup first)."""
        finder = getattr(getattr(self, "_agent", None), "_this_node_id", None)
        if callable(finder):
            try:
                node_id = finder()
            except Exception:
                node_id = None
            if node_id:
                return node_id
        node_id = getattr(getattr(getattr(self, "service", None), "p2p_manager", None),
                          "node_id", None)
        return node_id if isinstance(node_id, str) and node_id else None

    async def _init_memory_indexes(self) -> None:
        """Build FAISS/BM25/extended-paths/knowledge-graph indexes (ADR-010)."""
        if self._memory_indexes_initialized:
            return
        try:
            from dpc_client_core.dpc_agent.memory_config import get_memory_config
            from dpc_client_core.dpc_agent.model_download import is_model_downloaded
            _profile = self.firewall.get_agent_profile_settings(self.agent_id) if (self.firewall and self.agent_id) else {}
            mem_cfg = get_memory_config(_profile or self.config)
            if mem_cfg.enabled:
                if not is_model_downloaded(mem_cfg.embedding_model):
                    log.info("Memory: embedding model not yet downloaded (%s)", mem_cfg.embedding_model)
                    download_service = getattr(self.service, "model_download_service", None)
                    if download_service is not None:
                        await download_service.maybe_emit_required(
                            mem_cfg.embedding_model,
                            purpose="Agent memory search (Active Recall, memory_search)",
                            consequence_if_declined="Memory search stays unavailable until downloaded.",
                        )
                # First-use full rebuild (MEM-3.7 spec)
                import asyncio
                agent_root = self._agent.agent_root if self._agent else None
                # Bind a default before the agent_root gate: the success log at
                # the end of this block references _actual_model unconditionally,
                # so a None agent_root must not leave it unbound (UnboundLocalError).
                _actual_model = mem_cfg.embedding_model
                if agent_root:
                    from dpc_client_core.dpc_agent.memory import EmbeddingProvider
                    _provider_ref = self._agent._embedding_provider if self._agent else None
                    _actual_model = _provider_ref.model_name if _provider_ref else mem_cfg.embedding_model

                    # Once per start, not per message: the counter reads this log on
                    # every user turn and it is the one log with no rotation.
                    try:
                        from dpc_client_core.dpc_agent.active_recall import compact_access_log
                        compact_access_log(agent_root)
                    except Exception:
                        log.debug("access log compaction skipped for %s", self.agent_id, exc_info=True)

                    index_dir = agent_root / "state" / "memory_index"
                    # Model change and key-format change both mean the stored rows
                    # answer to names nothing asks for any more, and neither is
                    # repairable incrementally — an incremental pass only revisits
                    # documents whose hash moved. The decision lives in
                    # indexing_pipeline so it can be tested against the state older
                    # versions actually wrote.
                    from dpc_client_core.dpc_agent.indexing_pipeline import rebuild_decision
                    from dpc_client_core.dpc_agent.retrieval import resolve_backend_id
                    _backend_id = resolve_backend_id(agent_root)
                    _decision = rebuild_decision(index_dir, _actual_model, _backend_id,
                                                 int(mem_cfg.max_tokens))
                    needs_full_rebuild = _decision.needed
                    if _decision.message:
                        log.info("%s", _decision.message)

                    def _sync_index():
                        """Per-file hash incremental indexing in thread executor."""
                        nonlocal needs_full_rebuild
                        try:
                            import numpy as np
                            import hashlib
                            import time
                            from pathlib import Path
                            import os
                            from dpc_client_core.dpc_agent.index_meta import read_meta, write_meta
                            from dpc_client_core.dpc_agent.memory import (
                                EmbeddingCacheCounters, KNOWN_EMBEDDING_DIMENSIONS, get_embedding_provider,
                            )
                            from dpc_client_core.dpc_agent.retrieval import (
                                TextAddItem, VectorAddItem, make_backend_for_agent,
                            )
                            from dpc_client_core.dpc_agent.text_extract import extract_text, is_binary
                            from dpc_client_core.dpc_agent.indexing_pipeline import (
                                document_meta, doc_hash, _BACKFILL_SKIP, read_file_meta, bulk_embedding,
                            )
                            from dpc_client_core.dpc_agent.index_keys import (
                                KEY_FORMAT, build_ext_roots, ext_key, l5_key, l6_key,
                            )
                            provider = get_embedding_provider(
                                model_name=_actual_model,
                                max_tokens=int(mem_cfg.max_tokens),
                                local_files_only=True,
                            ) if _provider_ref is None else _provider_ref
                            # The agent built its provider before this config was read, so
                            # state the window here too — otherwise the setting applies only
                            # on the path where the agent happens not to have one yet.
                            if int(provider.max_tokens) != int(mem_cfg.max_tokens):
                                provider.max_tokens = int(mem_cfg.max_tokens)
                                if provider._model is not None:
                                    provider._apply_token_limit()
                            meta_path = index_dir / "index_meta.json"
                            old_meta = read_meta(meta_path)
                            stored_dim = int((old_meta.get("header") or {}).get("dimensions") or 0)
                            if stored_dim > 0:
                                initial_dims = stored_dim
                            elif getattr(provider, "_model", None) is not None:
                                initial_dims = provider.dimensions
                            else:
                                initial_dims = KNOWN_EMBEDDING_DIMENSIONS.get(_actual_model, 0)
                            backend = make_backend_for_agent(
                                agent_root,
                                model_name=_actual_model,
                                dimensions=initial_dims,
                            )

                            knowledge_dir = agent_root / "knowledge"

                            collected: list = []
                            l5_count = l6_count = ext_count = group_count = 0
                            group_dirs: list = []
                            # A directory can be both an implicit layer source and an
                            # extended path; without this the same file lands in the
                            # index twice under two keys and splits its own ranking.
                            claimed_paths: set = set()

                            def _claim(p) -> None:
                                claimed_paths.add(os.path.normcase(os.path.normpath(str(p))))

                            if knowledge_dir.is_dir():
                                for f in sorted(knowledge_dir.iterdir()):
                                    if self._stop_event.is_set():
                                        return
                                    if not f.is_file() or f.name in _BACKFILL_SKIP or is_binary(f):
                                        continue
                                    text = extract_text(f)
                                    if not text:
                                        continue
                                    file_meta = read_file_meta(knowledge_dir, f.name)
                                    key = l5_key(f, knowledge_dir)
                                    doc_text, meta = document_meta(key, f, text, file_meta.source_layer)
                                    collected.append((key, doc_text, meta, "L5"))
                                    _claim(f)
                                    l5_count += 1

                            if self.firewall and self.firewall.can_agent_access_context('knowledge', profile_name=self.agent_id):
                                from dpc_protocol.paths import dpc_home
                                l6_dir = dpc_home() / "knowledge"
                                if l6_dir.is_dir():
                                    for f in sorted(l6_dir.iterdir()):
                                        if self._stop_event.is_set():
                                            return
                                        if f.suffix != ".md" or not f.is_file():
                                            continue
                                        text = extract_text(f)
                                        if not text:
                                            continue
                                        key = l6_key(f, l6_dir)
                                        doc_text, meta = document_meta(key, f, text, "L6")
                                        collected.append((key, doc_text, meta, "L6"))
                                        _claim(f)
                                        l6_count += 1

                            # Group knowledge (ADR-056 Decision 6): every group whose agents
                            # map lists this agent under this node, outside the
                            # human_knowledge_access check. Required, not optional: a key in
                            # file_hashes this pass does not collect is removed below as a
                            # deleted file, which is also how a group the agent was taken out
                            # of loses its rows.
                            # Did this pass read the groups? When not (no node id yet, an
                            # error), the rows already held are kept below rather than
                            # removed as deleted files until the next pass (Ark's review).
                            groups_collected = False
                            readable_group_ids: set = set()
                            some_group_unreadable = False
                            try:
                                from dpc_client_core.dpc_agent.group_knowledge import (
                                    group_knowledge_files, groups_listing_agent, iter_groups,
                                    unreadable_group_stores,
                                )
                                from dpc_client_core.dpc_agent.index_keys import GROUP_LAYER, group_key
                                _this_node = self._this_node_for_group_knowledge()
                                if not _this_node:
                                    raise RuntimeError("this node's id is not known yet")
                                group_dirs = groups_listing_agent(_this_node, agent_root.name)
                                readable_group_ids = {gid for gid, _d, _m in iter_groups()}
                                some_group_unreadable = unreadable_group_stores()
                                for _gid, _gdir in group_dirs:
                                    for f in group_knowledge_files(_gdir):
                                        if self._stop_event.is_set():
                                            return
                                        text = extract_text(f)
                                        if not text:
                                            continue
                                        key = group_key(_gid, f.name)
                                        doc_text, meta = document_meta(key, f, text, GROUP_LAYER)
                                        collected.append((key, doc_text, meta, GROUP_LAYER))
                                        _claim(f)
                                        group_count += 1
                                groups_collected = True
                            except Exception as e:
                                log.warning("[%s] group knowledge not collected this pass, its "
                                            "rows kept: %s", self.agent_id, e)

                            if self.firewall:
                                try:
                                    from dpc_client_core.dpc_agent.extended_paths_index import collect_extended_files, reconcile_indexed_paths, summarise_repairs, RECALL_EXTENSIONS
                                    ext_paths = self.firewall.get_extended_paths(profile_name=self.agent_id) if hasattr(self.firewall, 'get_extended_paths') else {}
                                    indexed_list = self.firewall._get_profile_or_global(self.agent_id, 'sandbox_extensions', 'indexed_paths', default=[]) if self.agent_id else []
                                    excluded_dirs = self.firewall._get_profile_or_global(self.agent_id, 'sandbox_extensions', 'excluded_dirs', default=None) if self.agent_id else None
                                    # Repair before use: the key below is built relative to one of
                                    # these roots, so a stale entry here costs the key its path and
                                    # collapses it onto a bare filename.
                                    if indexed_list:
                                        _before = len(indexed_list)
                                        indexed_list, repairs = reconcile_indexed_paths(ext_paths, indexed_list)
                                        if repairs:
                                            log.info("[%s] indexed_paths: %s", self.agent_id,
                                                     summarise_repairs(_before, repairs))
                                            for repair in repairs:
                                                log.debug("[%s] indexed_paths: %s", self.agent_id, repair)
                                    ext_files = collect_extended_files(ext_paths, indexed_paths=indexed_list, excluded_dirs=excluded_dirs, allowed_extensions=RECALL_EXTENSIONS, already_indexed=claimed_paths) if indexed_list else []
                                    ext_roots = build_ext_roots(indexed_list)
                                    for f in ext_files:
                                        if self._stop_event.is_set():
                                            return
                                        text = extract_text(f)
                                        if not text:
                                            continue
                                        key = ext_key(f, ext_roots)
                                        doc_text, meta = document_meta(key, f, text, "EXT")
                                        collected.append((key, doc_text, meta, "EXT"))
                                        ext_count += 1
                                    if not ext_files and indexed_list:
                                        log.info("Extended paths: %d paths configured but 0 text files found", len(indexed_list))
                                except Exception as e:
                                    log.debug("Extended paths indexing skipped: %s", e)

                            old_hashes: dict = old_meta.get("file_hashes", {}) if isinstance(old_meta, dict) else {}
                            # An index written before the backend marker existed carries
                            # no opinion about who built it. Stamp it once, without a
                            # rebuild, so the next backend change is detectable — and
                            # make that stamp reason enough to write the file, or a pass
                            # with nothing else to do would never get round to it.
                            _needs_backend_stamp = not (
                                old_meta.get("header", {}) if isinstance(old_meta, dict) else {}
                            ).get("backend")

                            # Legacy pool-hash meta: no per-file map, force clear to avoid duplicates
                            if not old_hashes and ("extra_hash" in old_meta or meta_path.exists()):
                                needs_full_rebuild = True

                            # The staleness map only means anything against the index it
                            # was written for. A backend switch, a state directory removed
                            # by hand, or an index that refuses to load leaves an empty
                            # index behind a map saying every document is present — the
                            # pass then finds nothing to do, and the emptiness is
                            # permanent, because every later start reads the same agreeing
                            # pair. Loaded here rather than after the hash loop so the
                            # answer can still change what that loop decides.
                            if not needs_full_rebuild:
                                from dpc_client_core.dpc_agent.indexing_pipeline import map_outlives_index
                                _loaded = backend.load()
                                if map_outlives_index(_loaded, backend.vector.total_items, len(old_hashes)):
                                    log.warning(
                                        "[%s] memory index is empty but its file map lists %d documents "
                                        "— rebuilding rather than trusting the map",
                                        self.agent_id, len(old_hashes),
                                    )
                                    needs_full_rebuild = True
                                    # Drop the half-loaded state here, where the decision
                                    # is made, rather than leaving it live until the
                                    # clear() further down: the two are separated by the
                                    # whole hash comparison, and anything inserted between
                                    # them would be reading an index we have just declared
                                    # unusable.
                                    backend.vector.clear()
                                    backend.text.clear()

                            new_hashes: dict = {}
                            to_embed: list = []   # (source_file, doc_text, meta)
                            unchanged: list = []
                            for source_file, doc_text, meta, _layer in collected:
                                h = doc_hash(doc_text)
                                # Two files under one key is not a duplicate, it is a
                                # disappearance: the second overwrites the first here and
                                # deletes both from the index on the next remove_by_source.
                                # The scheme is supposed to make this impossible; say so
                                # out loud if it ever stops being.
                                if source_file in new_hashes:
                                    log.warning(
                                        "[%s] index key collision: %s is claimed by more than one file (%s)",
                                        self.agent_id, source_file, meta.get("source_path", "?"),
                                    )
                                new_hashes[source_file] = h
                                if not needs_full_rebuild and old_hashes.get(source_file) == h:
                                    unchanged.append(source_file)
                                else:
                                    to_embed.append((source_file, doc_text, meta))
                            if not needs_full_rebuild and (not groups_collected
                                                           or some_group_unreadable):
                                # Not read this pass: kept. With every group read, a row
                                # goes only when its group is gone or no longer lists the
                                # agent; with one folder's metadata unreadable, a row of a
                                # group not seen this pass may be that folder's, and stays.
                                from dpc_client_core.dpc_agent.index_keys import group_of_key
                                for f, h in old_hashes.items():
                                    gid = group_of_key(f)
                                    if (f not in new_hashes and gid is not None
                                            and (not groups_collected
                                                 or gid not in readable_group_ids)):
                                        new_hashes[f] = h
                            removed_files = [f for f in old_hashes if f not in new_hashes]

                            t_start = time.monotonic()
                            # The pass's own counters and device, for the summary below: the
                            # provider is a process-wide singleton shared with every other
                            # agent's pass, so anything per-pass lives here, never on it.
                            cache_counters = EmbeddingCacheCounters()
                            embed_device = "none"

                            from dpc_client_core.dpc_agent.indexing_pipeline import (
                                IndexRepair, repair_before_embedding,
                            )
                            repair = IndexRepair()
                            text_only_docs: list = []
                            if needs_full_rebuild:
                                backend.vector.clear()
                                backend.text.clear()
                            else:
                                # already loaded above, before the hash comparison.
                                # Removes every row of every key about to be re-added,
                                # ghosts and duplicates included; see the helper.
                                repair, text_only_docs = repair_before_embedding(
                                    backend, index_dir, collected, to_embed,
                                    old_hashes, removed_files, self.agent_id,
                                )
                            if to_embed:
                                actual_dims = (
                                    provider.known_dimensions()
                                    if hasattr(provider, "known_dimensions")
                                    else None
                                )
                                if actual_dims is None:
                                    actual_dims = provider.dimensions
                                embed_device = (
                                    provider.device
                                    if getattr(provider, "_model", None) is not None
                                    or not hasattr(provider, "uncached")
                                    or provider.uncached([t for _, t, _ in to_embed]) > 0
                                    else (getattr(provider, "_device", None) or "cache")
                                )
                                if not needs_full_rebuild and backend.vector.needs_rebuild(
                                    _actual_model,
                                    max_tokens=int(provider.max_tokens),
                                    dimensions=actual_dims,
                                ):
                                    log.info(
                                        "[%s] Memory index dimensions/settings mismatch (target dim=%d), forcing full rebuild",
                                        self.agent_id, actual_dims,
                                    )
                                    needs_full_rebuild = True
                                    backend.vector.clear()
                                    backend.text.clear()
                                    text_only_docs = []
                                    unchanged = []
                                    to_embed = [(sf, dt, m) for sf, dt, m, _layer in collected]
                                if needs_full_rebuild or backend.vector.total_items == 0:
                                    backend.vector.set_dimensions(actual_dims)
                            # Said at the start, not only at the end: a pass killed mid-flight
                            # never reaches the summary, and its scale is what the kill was
                            # about. One embedding per file, so documents are the whole count.
                            # Under the repair, not above it: the repair appends to
                            # `to_embed` (collapsed keys, keys with no vector row left),
                            # and a start that counted fewer documents than the summary
                            # re-embeds would read as the two lines disagreeing.
                            log.info(
                                "[%s] Per-file index update: %d documents to embed this pass",
                                self.agent_id, len(to_embed),
                            )

                            BATCH_SIZE = max(1, int(mem_cfg.batch_size))
                            embedded = 0
                            if to_embed or text_only_docs:
                                if hasattr(backend.text, "begin_batch"):
                                    backend.text.begin_batch()
                                try:
                                    # Text rows only, from the document: no embedding.
                                    if text_only_docs:
                                        backend.text.add([TextAddItem(text=t, meta=m)
                                                          for t, m in text_only_docs])
                                    if to_embed:
                                        # One card lease use for the whole pass on a lease-gated model
                                        # (ADR-052 3.4): the card when it is free, the CPU otherwise.
                                        with bulk_embedding(provider, [t for _, t, _ in to_embed],
                                                            "index rebuild" if needs_full_rebuild else "index update") as stint_device:
                                            # What the stint yields is where this pass's bulk work
                                            # starts — cuda only when the lease was actually
                                            # granted, cpu otherwise. A provider that is not an
                                            # EmbeddingProvider yields nothing and the resolved
                                            # setting stands in.
                                            embed_device = stint_device or embed_device
                                            for batch_start in range(0, len(to_embed), BATCH_SIZE):
                                                if self._stop_event.is_set():
                                                    log.info("Per-file indexing interrupted by shutdown at batch %d/%d", batch_start, len(to_embed))
                                                    break
                                                batch = to_embed[batch_start:batch_start + BATCH_SIZE]
                                                batch_texts = [t for _, t, _ in batch]
                                                batch_metas = [m for _, _, m in batch]
                                                vectors = np.array(provider.embed_batch(batch_texts, counters=cache_counters), dtype=np.float32)
                                                backend.vector.add([
                                                    VectorAddItem(vector=vec.reshape(1, -1), meta=meta)
                                                    for vec, meta in zip(vectors, batch_metas)
                                                ])
                                                backend.text.add([
                                                    TextAddItem(text=t, meta=m)
                                                    for t, m in zip(batch_texts, batch_metas)
                                                ])
                                                embedded += len(batch)
                                finally:
                                    if hasattr(backend.text, "end_batch"):
                                        backend.text.end_batch()

                            # The map may only claim what was actually embedded. The loop
                            # above `break`s on shutdown, and everything below it still
                            # runs — so a pass cut in the middle used to commit a hash for
                            # every document it had *collected*, including the batches it
                            # never reached. The next start then found every hash current,
                            # re-embedded nothing, and the missing documents stayed missing
                            # for good: not the torn file that `load()` refuses, nor the
                            # empty index that `map_outlives_index` rebuilds, but a short
                            # index behind a full map, which nothing was looking for.
                            # Found by both external reviewers, independently, in the same
                            # place.
                            from dpc_client_core.dpc_agent.indexing_pipeline import keep_only_what_landed
                            keep_only_what_landed(new_hashes, to_embed, embedded)
                            if len(to_embed) != embedded:
                                log.warning(
                                    "[%s] indexing stopped after %d of %d documents — "
                                    "the file map keeps the rest stale so the next start re-embeds them",
                                    self.agent_id, embedded, len(to_embed),
                                )

                            # meta save last = commit point for crash safety
                            if to_embed or removed_files or needs_full_rebuild or _needs_backend_stamp or repair.needed:
                                backend.save()
                                try:
                                    # Re-read rather than reuse the snapshot taken at the
                                    # top of this run: backend.save() has just written a
                                    # fresh chunks list into the same file, and writing
                                    # the old picture back over it is what left the native
                                    # agent with 328 vectors and 23 chunks.
                                    _md = read_meta(meta_path)
                                    # header.model_name is read at startup to detect
                                    # model swap → forced full rebuild. Must persist on
                                    # save or every restart trips the mismatch check.
                                    # header.key_format pins the file_hashes key schema.
                                    # Bump KEY_FORMAT in index_keys when the shape changes.
                                    _hdr = _md.setdefault("header", {})
                                    _hdr["model_name"] = _actual_model
                                    _hdr["key_format"] = KEY_FORMAT
                                    _hdr["backend"] = backend.backend_id or _backend_id
                                    # Only a full rebuild may state the window: it cleared
                                    # the index, so every row in it is at this one. An
                                    # older index keeps no value, which reads "unknown".
                                    if needs_full_rebuild:
                                        _hdr["max_tokens"] = int(provider.max_tokens)
                                    _md["file_hashes"] = new_hashes
                                    _md.pop("extra_hash", None)
                                    write_meta(meta_path, _md)
                                except Exception as _e:
                                    log.debug("Failed to save file_hashes meta: %s", _e)

                            elapsed = time.monotonic() - t_start
                            # The counters, not the "Embedding cache:" debug line in
                            # embed_batch, are the source here: that line is printed only
                            # when a batch had hits, so an all-miss pass — the one whose
                            # minutes the card is about — would otherwise log no numbers
                            # at all. Zero hits prints as zero. The device is named as
                            # the stint's, not the pass's: it is where the bulk work
                            # started, and a live veto can move the rest of it to the
                            # CPU without this line knowing — so it claims no more.
                            log.info(
                                "[%s] Per-file index update: %d unchanged, %d modified+new, %d removed → re-embed %d docs "
                                "(%.1fs, stint on %s, cache %d hits / %d misses) [L5:%d L6:%d EXT:%d group:%d]",
                                self.agent_id, len(unchanged), len(to_embed), len(removed_files),
                                embedded, elapsed, embed_device, cache_counters.hits,
                                cache_counters.misses, l5_count, l6_count, ext_count, group_count,
                            )

                            # ADR-024: Build knowledge graph (nodes + structural edges)
                            try:
                                from dpc_client_core.dpc_agent.knowledge_graph import KnowledgeGraph
                                _kg = KnowledgeGraph(agent_root)
                                _kg.bulk_import_knowledge_files(knowledge_dir, source_layer="L5")
                                from dpc_protocol.paths import dpc_home
                                _dpc_home = dpc_home()
                                if self.firewall and self.firewall.can_agent_access_context('knowledge', profile_name=self.agent_id):
                                    _l6_dir = _dpc_home / "knowledge"
                                    _kg.bulk_import_knowledge_files(_l6_dir, source_layer="L6")
                                for _gid, _gdir in group_dirs:
                                    _kg.bulk_import_knowledge_files(_gdir, source_layer="group",
                                                                    group_id=_gid)
                                _archive_dir = _dpc_home / "conversations" / (self.agent_id or "agent_001") / "archive"
                                _kg.extract_structural_edges(knowledge_dir, _archive_dir if _archive_dir.exists() else None)
                                log.info("Knowledge graph built: %d nodes, %d edges", _kg.backend.node_count(), _kg.backend.edge_count())
                                # The other half of the pair: this is what the pass left
                                # behind, by writer. Compared against the same breakdown
                                # logged at the next open, it says whether anything was
                                # actually lost in between and — the part that matters —
                                # whether it was a class that rebuilds itself.
                                try:
                                    log.info("Knowledge graph after pass: edges_by_source=%s wal=%s",
                                             _kg.backend.snapshot().get("edges_by_source"), _kg.backend.wal_info())
                                except Exception as _e:
                                    log.debug("post-pass graph breakdown unavailable: %s", _e)
                            except Exception as e:
                                log.warning("Knowledge graph build failed (non-fatal): %s", e)

                            # Release embedding activations; singleton model stays loaded
                            if embedded > 0 and "torch" in sys.modules:
                                try:
                                    import torch
                                    if torch.cuda.is_available():
                                        torch.cuda.empty_cache()
                                except Exception:
                                    pass

                        except ModelNotCachedError as e:
                            # What the user sees: nothing — index rebuild is skipped
                            # silently; memory_search reports the same reason.
                            log.info(
                                "[%s] memory index rebuild skipped: embedding model %s not cached",
                                self.agent_id, e.model_name,
                            )
                        except Exception as e:
                            log.warning("Background memory indexing failed: %s", e)

                    # On this agent's index writer rather than an arbitrary pool worker:
                    # it is the longest mutation there is, and while it runs the tools,
                    # the L6 reindex and the purge must queue behind it instead of
                    # writing the same files underneath it. Still fire-and-forget —
                    # startup does not wait for the corpus.
                    from dpc_client_core.dpc_agent.index_writer import writer_for
                    _pass = writer_for(index_dir).submit(_sync_index)
                    # Nobody waits for this future, so without a callback a failure lands
                    # on a garbage-collected future and the only line in the log is the
                    # one below saying the pass started. Intention is not outcome.
                    _pass.add_done_callback(lambda f: (
                        f.exception() is not None
                        and log.warning("[%s] memory index pass failed: %s", self.agent_id, f.exception())
                    ))
                    log.info(
                        "Memory: %s index update started on the index writer",
                        "first-use" if needs_full_rebuild else "per-file",
                    )
                log.info("Memory system initialized (model=%s, active_recall=%s)", _actual_model, mem_cfg.active_recall)
        except Exception as e:
            log.warning("Memory system init skipped: %s", e)
        self._memory_indexes_initialized = True

    def sync_firewall_settings(self) -> None:
        """No-op: the agent reads its firewall settings live on each turn."""

    async def ensure_started(self) -> "DpcAgentManager":
        """
        Ensure the agent is started, starting it if necessary.

        This is a convenience method that allows lazy initialization.

        Returns:
            self (for method chaining)
        """
        if self._agent is None or self.is_starting():
            await self.start()
        return self

    async def _start_telegram_bridge(self) -> None:
        """Start the bridge from the agent's configuration, replacing one that runs.

        start() reaches this minutes after it began, behind the memory indexes, and
        TelegramService reaches it whenever a link is enabled or edited. The running
        bridge is stopped and the new one built under one lock, so whichever comes
        second replaces the first instead of leaving it polling. When the registry
        says Telegram is off for the agent, or the manager was stopped, no bridge is
        left running.
        """
        async with self._telegram_bridge_lock:
            await self._stop_telegram_bridge_unlocked()
            if self._stop_event.is_set():
                log.info("Agent %s was stopped; its Telegram bridge is not started",
                         self.agent_id or "singleton")
                return
            await self._start_telegram_bridge_unlocked()

    async def _stop_telegram_bridge(self) -> None:
        """Stop the running bridge, if there is one, after any start in progress."""
        async with self._telegram_bridge_lock:
            await self._stop_telegram_bridge_unlocked()

    async def _stop_telegram_bridge_unlocked(self) -> None:
        """The caller holds _telegram_bridge_lock."""
        bridge, self._telegram_bridge = self._telegram_bridge, None
        if bridge is None:
            return
        try:
            await bridge.stop()
            log.info("Stopped Telegram bridge for agent %s", self.agent_id or "singleton")
        except Exception as e:
            log.error("Error stopping Telegram bridge for agent %s: %s",
                      self.agent_id or "singleton", e, exc_info=True)

    async def _start_telegram_bridge_unlocked(self) -> None:
        """Build and start the bridge from per-agent configuration.

        Reads Telegram config from agent registry (_registry.json) with fallback
        to global [dpc_agent_telegram] config for backwards compatibility.
        The caller holds _telegram_bridge_lock and has stopped any running bridge.
        """
        from ..dpc_agent.utils import AgentRegistry

        # Handle missing agent_id gracefully (skip per-agent config, go directly to global)
        if not self.agent_id:
            log.debug("agent_id not set in DpcAgentManager, skipping per-agent Telegram config (will use global if available)")
            # Initialize variables for global config fallback below
            bot_token = None
            chat_ids = None
            event_filter = None
            max_events_per_minute = 20
            cooldown_seconds = 3.0
            burst_quiet_seconds = None
            owner_user_id = None  # a per-agent key; the global config has none
            transcription_enabled = True
            unified_conversation = False
            footer_enabled = True
            skip_per_agent = True
        else:
            # First try to get per-agent Telegram config from registry
            skip_per_agent = False
            registry = AgentRegistry()
            agent_meta = registry.get_agent(self.agent_id)

            # Special case: local_ai should not use Telegram (built-in conversation)
            if self.agent_id == 'local_ai':
                log.debug(f"Telegram not enabled for local_ai (built-in conversation), skipping Telegram bridge")
                return

            if not agent_meta or not agent_meta.get("telegram_enabled", False):
                log.debug(f"Telegram not enabled for agent {self.agent_id}, skipping Telegram bridge")
                return

            # Read per-agent Telegram config
            bot_token = agent_meta.get("telegram_bot_token", "")
            chat_ids = agent_meta.get("telegram_allowed_chat_ids", [])
            event_filter = agent_meta.get("telegram_event_filter")
            max_events_per_minute = agent_meta.get("telegram_max_events_per_minute", 20)
            cooldown_seconds = agent_meta.get("telegram_cooldown_seconds", 3.0)
            burst_quiet_seconds = agent_meta.get("telegram_burst_quiet_seconds")
            owner_user_id = agent_meta.get("telegram_owner_user_id")
            transcription_enabled = agent_meta.get("telegram_transcription_enabled", True)
            unified_conversation = agent_meta.get("telegram_unified_conversation", False)
            footer_enabled = agent_meta.get("telegram_footer_enabled", True)

        # Backwards compatibility: fall back to global config if per-agent config is incomplete
        if not bot_token or not chat_ids:
            agent_desc = self.agent_id if self.agent_id else "singleton"
            if not skip_per_agent:
                log.info(f"Agent {agent_desc} has incomplete per-agent Telegram config, checking global config")

            settings = getattr(self.service, "settings", None)
            if settings is None:
                log.debug(f"No settings available, skipping Telegram bridge for agent {agent_desc}")
                return

            global_config = settings.get_dpc_agent_telegram_config()

            if not global_config.get("enabled", False):
                log.debug(f"Global Telegram config not enabled, skipping Telegram bridge for agent {agent_desc}")
                return

            # Use global config as fallback
            if not bot_token:
                bot_token = global_config.get("bot_token", "")
            if not chat_ids:
                chat_ids = global_config.get("allowed_chat_ids", [])
            if not event_filter:
                event_filter = global_config.get("event_filter")
            if transcription_enabled is True:  # Only use global default if not set
                transcription_enabled = global_config.get("transcription_enabled", True)

            # Log deprecation warning if using global config
            if not skip_per_agent:
                log.warning(
                    f"DEPRECATED: Agent {agent_desc} is using global [dpc_agent_telegram] config. "
                    f"Please migrate to per-agent Telegram configuration. "
                    f"See docs/DPC_AGENT_TELEGRAM.md for migration guide. "
                    f"Global config will be removed in v0.20.0."
                )

        # Validate required fields
        if not bot_token or not chat_ids:
            agent_desc = self.agent_id if self.agent_id else "singleton"
            log.warning(f"Agent {agent_desc} has telegram_enabled=true but missing bot_token or allowed_chat_ids")
            return

        # Check for token conflict with main TelegramBotManager
        main_telegram = getattr(self.service, "telegram_manager", None)
        if main_telegram and getattr(main_telegram, "bot_token", None) == bot_token:
            agent_desc = self.agent_id if self.agent_id else "singleton"
            log.error(
                f"Agent {agent_desc} Telegram bridge is configured with the same bot token as the main "
                f"TelegramBotManager. This causes a Conflict error (two instances polling the same bot). "
                f"Create a separate bot via @BotFather for the agent bridge. "
                f"See docs/DPC_AGENT_TELEGRAM.md for setup instructions."
            )
            return

        try:
            from .agent_telegram_bridge import AgentTelegramBridge, RateLimitConfig, create_telegram_bridge_callback

            # Create rate limit config
            rate_limit = RateLimitConfig(
                max_events_per_minute=max_events_per_minute,
                cooldown_seconds=cooldown_seconds
            )

            # Create bridge with per-agent config
            bridge = AgentTelegramBridge(
                bot_token=bot_token,
                allowed_chat_ids=chat_ids,
                event_filter=event_filter,
                rate_limit=rate_limit,
                transcription_enabled=transcription_enabled,
                agent_id=self.agent_id or "",
                unified_conversation=unified_conversation,
                footer_enabled=footer_enabled,
                burst_quiet_seconds=burst_quiet_seconds,
                owner_user_id=owner_user_id,
            )
            self._telegram_bridge = bridge

            # Set message handler for two-way communication
            bridge.set_message_handler(
                handler=self.process_message,
                agent_manager=self,
            )

            # Wiring runs when the bot is actually polling, which is not necessarily
            # when start() returns: a start that failed on the network comes up later
            # from the bridge's own retry, and an emitter that was never connected
            # would leave a live bot that reports nothing.
            agent_desc = self.agent_id if self.agent_id else "singleton"

            def _wire_to_emitter():
                emitter = get_event_emitter()
                emitter.add_listener(
                    create_telegram_bridge_callback(bridge, agent_id=self.agent_id))
                log.info(
                    f"Telegram bridge started for agent {agent_desc}, "
                    f"connected to event emitter (filter={len(bridge.event_filter)} events, "
                    f"chat_ids={chat_ids})"
                )

            bridge._on_started = _wire_to_emitter

            # Start bridge
            success = await bridge.start()
            if not success:
                log.warning(f"Failed to start Telegram bridge for agent {agent_desc}")
                if getattr(bridge, "_retry_task", None) is None:
                    self._telegram_bridge = None
                else:
                    log.info(f"Telegram bridge for agent {agent_desc} is retrying in the background")
                return

        except ImportError as e:
            log.warning(f"Telegram bridge not available: {e}")
        except Exception as e:
            agent_desc = self.agent_id if self.agent_id else "singleton"
            log.error(f"Failed to initialize Telegram bridge for agent {agent_desc}: {e}", exc_info=True)

    async def _deliver_telegram_result(self, chat_id: str, text: str) -> None:
        """Send a scheduled task result back to a Telegram chat.

        Called by _execute_task when task.data contains _reply_telegram_chat_id.
        Goes through the bridge's send_markdown, so the result is rendered the
        way every other agent message to Telegram is.
        """
        if not self._telegram_bridge or not text:
            return
        try:
            await self._telegram_bridge.send_markdown(chat_id, text)
            log.info("Delivered task result to Telegram chat %s", chat_id)
        except Exception as e:
            log.warning("Failed to deliver task result to Telegram chat %s: %s", chat_id, e)

    async def stop(self) -> None:
        """Shutdown the agent and Telegram bridge."""
        self._stop_event.set()
        self._stop_count += 1
        # Stop Telegram bridge first; set above, the event keeps a start in progress
        # from building one after this.
        await self._stop_telegram_bridge()

        if self._agent is not None:
            self._agent.stop_task_processor()
            self._agent = None
        log.info("DpcAgent stopped")

    def has_active_loop(self, conversation_id: str) -> bool:
        """True while this agent runs a loop in that conversation."""
        return conversation_id in self._interrupt_events

    def interrupt(self, conversation_id: str, kill: bool = False, who: str = "") -> bool:
        """A person's Stop on this agent (with `kill`, the Kill); `who` names the
        person who pressed it, for the line the panel shows.

        It also drops what the agent's Telegram bot has gathered and not yet
        handed over, in every chat, so the burst does not start a run the
        moment the stopped one ends (Mike's call, 2026-10-30).
        """
        self.drop_telegram_bursts()
        return self._interrupt_loop(conversation_id, kill, who)

    def drop_telegram_bursts(self) -> int:
        """Drop the Telegram bursts not yet handed to this agent; how many messages."""
        bridge = getattr(self, "_telegram_bridge", None)
        if bridge is None:
            return 0
        try:
            return bridge.drop_bursts()
        except Exception as e:  # a Stop must still reach the loop
            log.warning("Stop could not drop the gathered Telegram messages: %s", e)
            return 0

    def _interrupt_loop(self, conversation_id: str, kill: bool = False, who: str = "") -> bool:
        """Signal the active agent loop to stop after the current LLM call/tool finishes.

        With `kill` the model call in flight is cancelled at once instead. The press is
        put in the panel here, the moment it lands, and not when the loop next notices it
        (a local model can spend minutes in one call): "Stop pressed by <who>", or on a
        Kill "Kill pressed by <who>". A repeated press says nothing new.
        """
        ev = self._interrupt_events.get(conversation_id)
        if ev:
            first_press = not ev.is_set()
            if first_press:
                self.__dict__.setdefault("_stop_who", {})[conversation_id] = (who or "").strip()
            ev.set()
            # A turn in the queue for the card makes no model call to finish: it leaves now.
            leave_card_queue(conversation_id)
            killed_now = False
            if kill:
                kev = self._kill_events.get(conversation_id)
                if kev:
                    killed_now = not kev.is_set()
                    kev.set()
                    log.info("Kill signal sent for conversation %s", conversation_id)
            if killed_now:
                self._emit_progress(stop_note_text("kill", who), conversation_id,
                                    stop_note="kill", stop_who=who)
            elif first_press and not kill:
                self._emit_progress(stop_note_text("pressed", who), conversation_id,
                                    stop_note="pressed", stop_who=who)
            log.info("Interrupt signal sent for conversation %s", conversation_id)
            return True
        log.warning("No active agent loop for conversation %s", conversation_id)
        return False

    def _resolve_reasoning_effort(self, conversation_id: Optional[str],
                                  per_call: Optional[str] = None) -> tuple:
        """The effort this call should ask for, and which branch decided it.

        The source is returned rather than logged here because it is the whole
        point: an unresolved effort reaches the provider as None and becomes
        whatever the alias config carries — `high` on both DeepSeek aliases
        since the evening of 2026-08-16, `max` before that, and whatever the
        next edit makes it. Silence is answered by a value nobody chose for this
        call. A room billed at max for twelve minutes while its own metadata read
        high, and the transition log built for that window could not fire — it
        watches the file, and the file never moved. Only this step can say
        whether the room answered, the agent config answered, something raised,
        or nobody answered at all; a conversation id that is not a room never
        consults the first branch, which is why the id is logged beside it.
        """
        if per_call:
            return per_call, "call"
        try:
            if conversation_id and conversation_id.startswith("group-"):
                gm = getattr(self.service, "group_manager", None)
                grp = gm.get_group(conversation_id) if gm else None
                if grp is not None:
                    effort = getattr(grp, "reasoning_effort", None)
                    if effort:
                        return effort, "group"
            if self.agent_id:
                from dpc_client_core.dpc_agent.utils import load_agent_config
                effort = (load_agent_config(self.agent_id) or {}).get("reasoning_effort")
                if effort:
                    return effort, "agent-config"
        except Exception as e:
            log.warning("Reasoning effort could not be resolved: %s", e)
            return None, "exception"
        return None, "none"

    async def process_message(self, *args, **kwargs) -> str:
        """Run a message through the agent, one run at a time for this agent.

        The gate is held across the run *and* the reads that follow it: the
        agent publishes usage, trace and cap info on itself and this method
        reads them after `process` returns, so a second run finishing in that
        window writes its thinking and tool calls into the first one's history.
        Both doors into a run take this same gate — see `DpcAgent._execute_task`
        for the other one. The chat registers at the gate before it waits, and
        a Stop pressed in it while it waits takes it out of line.
        """
        conversation_id = kwargs.get("conversation_id")
        if conversation_id is None and len(args) > 1:
            conversation_id = args[1]
        entry = {
            "conversation_id": conversation_id,
            "conversation_title": turn_title(
                getattr(self, "service", None), conversation_id, kwargs.get("chat_context"),
            ),
        }
        try:
            async with hold(self._run_gate, entry, stoppable=True):
                return await self._process_message_guarded(*args, **kwargs)
        except StoppedWhileWaiting:
            import inspect
            bound = inspect.signature(self._process_message_guarded).bind(*args, **kwargs)
            bound.apply_defaults()
            return self._close_turn_stopped_while_waiting(**bound.arguments)

    def _close_turn_stopped_while_waiting(
        self, message: str, conversation_id: str,
        attachments: Optional[List[Dict[str, Any]]] = None,
        sender_name: str = "User", _skip_history: bool = False,
        telegram_chat_id: Optional[str] = None, message_source: Optional[str] = None,
        sender_node_id: Optional[str] = None,
        **_unused: Any,
    ) -> str:
        """The record of a message the person stopped before its run started.

        The quota branch's shape: the message opened a turn, and a record with
        its reason closes it, so the history never holds two of the person's
        messages in a row. The reason is `stopped`, the person's Stop. Nothing ran, so
        no TASK_STARTED, progress or TASK_COMPLETED was emitted for it, and the
        agent's per-run fields are not touched: a run in another chat holds
        them. A group gets no record and nothing is posted (ADR-031 §3: the
        service is the group's writer; an empty answer posts nothing).
        """
        if conversation_id.startswith("group-"):
            return ""
        notice = "⚠️ Stopped by user while waiting for its turn."
        monitor = self._get_or_create_agent_monitor(conversation_id)
        if not _skip_history:
            monitor.add_message(
                role="user",
                content=message,
                attachments=attachments,
                timestamp=utc_now_iso(),
                sender_node_id=(sender_node_id if message_source == PEER_DM_SOURCE and sender_node_id
                                else getattr(self.service.p2p_manager, "node_id", "local-user")),
                sender_name=sender_name,
                message_source=message_source,
                telegram_chat_id=telegram_chat_id,
                sender_type="human" if message_source in _HUMAN_PROMPT_SOURCES else None,
            )
        monitor.add_message(
            role="assistant",
            content=notice,
            timestamp=utc_now_iso(),
            sender_node_id=conversation_id,
            sender_name=self._agent_display_name or self.agent_id or "DPC Agent",
            turn_end="stopped",
            message_source=message_source,
        )
        monitor.save_history()
        return notice

    def _one_to_one_chat_context(self, conversation_id: str, message_source: Optional[str],
                                 sender_name: str, agent_name: str,
                                 telegram_chat_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """one_to_one_chat_context with this node's owner and the service's chat name."""
        service = getattr(self, "service", None)
        p2p = getattr(service, "p2p_manager", None)
        try:
            owner_name = (p2p.get_display_name() if p2p is not None else "") or ""
        except Exception:
            owner_name = ""
        chat_name = ""
        resolve = getattr(service, "_conversation_display_name", None)
        if resolve is not None:
            try:
                chat_name = resolve(conversation_id) or ""
            except Exception:
                chat_name = ""
        return one_to_one_chat_context(
            conversation_id, message_source, sender_name, agent_name,
            owner_name=owner_name, owner_node_id=getattr(p2p, "node_id", "") or "",
            chat_name=chat_name, telegram_chat_id=telegram_chat_id)

    def _turn_asker(self, asker: Optional[Any], message_source: Optional[str],
                    sender_name: str) -> Optional[Any]:
        """The asker handed to the agent (ADR-053): the routed one, or for a door other
        than a group the door's own, named after the sender. A group with none stays None:
        the agent treats it as foreign (DpcAgent.resolve_asker)."""
        if asker is not None or message_source == "group":
            return asker
        from ..dpc_agent.agent import asker_for_source
        node_id = getattr(getattr(getattr(self, "service", None), "p2p_manager", None), "node_id", "") or ""
        name = sender_name if sender_name and sender_name != "User" else ""
        return asker_for_source(message_source, name=name, node_id=node_id)

    async def _process_message_guarded(
        self,
        message: str,
        conversation_id: str,
        include_context: bool = True,
        on_stream_chunk=None,
        # Image parameters for vision queries
        image_base64: Optional[str] = None,
        image_mime: str = "image/png",
        image_caption: Optional[str] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        # Attachment metadata for the history record (the image itself travels in image_base64/images)
        attachments: Optional[List[Dict[str, Any]]] = None,
        # Phase 3: Per-agent provider selection
        agent_llm_provider: Optional[str] = None,
        # Sender attribution (e.g. "mike (Telegram)" vs "User")
        sender_name: str = "User",
        # When set, injected into ToolContext so schedule_task auto-fills
        # _reply_telegram_chat_id in task data for later result delivery.
        telegram_chat_id: Optional[str] = None,
        # Where the message came from: ui, external_agent, group, telegram, the
        # owner's own Telegram (TELEGRAM_OWNER_MESSAGE_SOURCE) or discord
        # (DpcAgent.process, is_owner_caller). None is nobody's turn.
        message_source: Optional[str] = None,
        # The node that sent a peer's group mention; carried to the agent only.
        sender_node_id: Optional[str] = None,
        # Who asked (dpc_agent.agent.Asker, ADR-053), computed where the message was
        # routed. None outside a group: the door decides, with `sender_name` as the name.
        asker: Optional[Any] = None,
        # Level chosen in a chat header for this call only. The room and the
        # agent's own config are consulted when it is empty.
        reasoning_effort: Optional[str] = None,
        # When True, don't save user message to history (already saved by caller)
        _skip_history: bool = False,
        # Group chat metadata for agent context awareness
        chat_context: Optional[Dict[str, Any]] = None,
        trigger_message_id: Optional[str] = None,
    ) -> str:
        """
        Process a user message through the agent.

        Args:
            message: User's message text
            conversation_id: Unique ID for this conversation
            include_context: Accepted for the UI and service.py; since 2026-09-18
                an agent never gets the context injected, it reads it through
                the get_dpc_context tool when its switches allow.
            on_stream_chunk: Optional async callback for streaming text chunks: await on_stream_chunk(chunk, conversation_id)
            image_base64: Optional base64-encoded image data for vision queries
            image_mime: MIME type of the image (default: image/png)
            image_caption: Optional caption for the image
            agent_llm_provider: Optional underlying LLM provider for this agent (Phase 3: per-agent provider selection)

        Returns:
            Agent's response text
        """
        import uuid

        # A manager can be created without ever being start()-ed — e.g. a
        # caller that takes it from get_manager() and goes straight to
        # process_message(), skipping the local startup path. Without this, the first remote-origin invoke leaves _agent None,
        # so both the memory init below and self.agent later raise "Agent not
        # initialized". ensure_started() is idempotent — a no-op once started.
        await self.ensure_started()

        if not self._memory_indexes_initialized:
            log.info("Lazy memory init triggered by first prompt for agent %s", self.agent_id or "singleton")
            await self._init_memory_indexes()

        # Generate task ID for this request
        task_id = f"chat-{uuid.uuid4().hex[:8]}"
        emitter = get_event_emitter()

        # Emit TASK_STARTED event
        await emitter.emit(EventType.TASK_STARTED, {
            "task_id": task_id,
            "task_type": "chat",
            "conversation_id": conversation_id,
            "message_preview": message[:100] if len(message) > 100 else message,
        })
        await self._say_status(conversation_id, agent_status.DEFAULT_TEXT, by_agent=False)

        # Get or create ConversationMonitor for this agent conversation (reuse existing)
        monitor = self._get_or_create_agent_monitor(conversation_id)

        # ADR-031 §3 single-writer: for group-* the agent-side monitor is a
        # read-only consumer (reload before invoke, never add/save)
        is_group = conversation_id.startswith("group-")
        if is_group:
            monitor.load_history()

        if not _skip_history and not is_group:
            self._record_prompt(monitor, message, sender_name, attachments=attachments,
                                message_source=message_source, telegram_chat_id=telegram_chat_id,
                                sender_type="human" if message_source in _HUMAN_PROMPT_SOURCES else None,
                                sender_node_id=sender_node_id if message_source == PEER_DM_SOURCE else None)

            # tokens_after_last_response is updated after each LLM response
            # (writer below this block) from accurate token counts. No additive
            # increment here — it caused cumulative drift (63% claimed vs 14% actual
            # after 40 messages).

        agent_display_name = self._agent_display_name or self.agent_id or "DPC Agent"
        self._current_agent_display_name = agent_display_name
        if chat_context is None:
            chat_context = self._one_to_one_chat_context(
                conversation_id, message_source, sender_name, agent_display_name,
                telegram_chat_id)

        # Emit early progress so the UI knows which agent is processing
        # BEFORE any streaming text arrives (fixes empty name in collapsible
        # header when agent responds without tool calls).
        self._emit_progress("thinking", conversation_id)

        agent = None
        _posted_copies: List[str] = []
        try:
            # Process through agent with progress callback that includes conversation_id
            def emit_progress_with_context(msg: str, tool: str = None, round: int = None, tool_calls=None, speed=None,
                                           stop_note: str = None):
                self._emit_progress(msg, conversation_id, tool, round, tool_calls, speed, stop_note)

            # Accumulate streaming chunks for persistence to history.json
            _stream_chunks: list = []

            # Create streaming callback that broadcasts text chunks via local_api
            async def emit_stream_chunk(chunk: str, conv_id: str):
                _stream_chunks.append(chunk)
                await self._broadcast_text_chunk(chunk, conv_id)

                # Note: We do NOT call on_stream_chunk here to avoid callback chain issues
                # The broadcast above is sufficient for UI updates

            async def discard_stream(conv_id: str):
                del _stream_chunks[:]
                await self._broadcast_stream_reset(conv_id)

            # Phase 3: Get provider-specific agent if agent_llm_provider is specified
            agent = self._get_or_create_agent_for_provider(agent_llm_provider) if agent_llm_provider else self.agent
            self._apply_media_aliases(agent)
            self._last_used_agent = agent
            self._remember_chat_alias(conversation_id, agent_llm_provider)

            # Get session state for agent context (token usage, context window), measured on
            # the alias just chosen
            session_state = self.get_session_state(conversation_id)

            # ADR-022 Task 07: per-agent daily quota check
            quota_limit = self.config.get("quota_tokens_per_day", 0)
            if quota_limit > 0:
                from datetime import datetime, timezone
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                if self._daily_tokens_date != today:
                    self._daily_tokens_used = 0
                    self._daily_tokens_date = today
                if self._daily_tokens_used >= quota_limit:
                    notice = f"⚠️ Agent quota exceeded ({self._daily_tokens_used:,}/{quota_limit:,} tokens today). Reset at midnight UTC."
                    await self._end_turn_by_guard(agent, monitor, emitter, task_id, conversation_id, notice,
                                                  message_source=message_source)
                    return notice

            # No window, no measure: the guard in agent.py would fall back on a number of
            # its own and call the model against it.
            if session_state.get("window_unknown"):
                notice = f"⚠️ {session_state['window_unknown']}"
                await self._end_turn_by_guard(agent, monitor, emitter, task_id, conversation_id, notice,
                                                  message_source=message_source)
                return notice

            reasoning_effort, effort_source = self._resolve_reasoning_effort(
                conversation_id, reasoning_effort
            )
            log.info(
                "Reasoning effort for %s: %s (source=%s, agent_id=%s)",
                conversation_id, reasoning_effort or "unresolved",
                effort_source, self.agent_id or "unset",
            )

            try:
                interrupt_ev = asyncio.Event()
                self._interrupt_events[conversation_id] = interrupt_ev
                kill_ev = asyncio.Event()
                self._kill_events[conversation_id] = kill_ev
                self._open_stop_notes(conversation_id)
                # The `finally` below and the record after it read these from the
                # agent. process() clears them as it starts; this covers a turn
                # that never reaches that line, so the previous turn's tokens are
                # not added to the quota twice nor its trace saved on this record.
                agent._last_usage = {}
                agent._last_trace = {}
                response = await agent.process(
                    message=message,
                    conversation_id=conversation_id,
                    emit_progress=emit_progress_with_context,
                    on_stream_chunk=emit_stream_chunk,
                    on_stream_discard=discard_stream,
                    session_state=session_state,
                    conversation_monitor=monitor,  # For knowledge extraction tool
                    task_id=task_id,  # Unique per-message ID for event logging
                    # Pass image parameters for vision queries
                    image_base64=image_base64,
                    image_mime=image_mime,
                    image_caption=image_caption,
                    images=images,
                    reply_telegram_chat_id=telegram_chat_id,
                    message_source=message_source,
                    sender_node_id=sender_node_id,
                    asker=self._turn_asker(asker, message_source, sender_name),
                    chat_context=chat_context,
                    stop_event=interrupt_ev,
                    kill_event=kill_ev,
                    reader_identity={
                        "agent_id": self.agent_id or "",
                        "display_name": agent_display_name,
                        "node_id": getattr(self.service.p2p_manager, "node_id", "") or "",
                    },
                    trigger_message_id=trigger_message_id,
                    reasoning_effort=reasoning_effort,
                )
            finally:
                self._interrupt_events.pop(conversation_id, None)
                self._kill_events.pop(conversation_id, None)
                # ADR-022 Task 07: update daily token counter
                last_usage = getattr(agent, '_last_usage', None)
                if last_usage and quota_limit:
                    self._daily_tokens_used += last_usage.get("total_tokens", 0)

            _thinking, _streaming_raw = self._answer_extras(agent, response, _stream_chunks)
            # The files chat_post_file kept in this turn (ADR-051 D40/D41); a group
            # turn posts none (the tool refuses there).
            _posted, _posted_copies = self._take_posted_attachments_and_copies(agent, conversation_id)
            if not response and not (_thinking or _streaming_raw or _posted):
                log.warning("Agent returned empty response after retries — sending toast notification")
                await self.service.local_api.broadcast_event("error_toast", {
                    "title": "Empty Response",
                    "message": f"{agent_display_name} returned an empty response after retries. Try again.",
                    "duration": 5000,
                })
            elif not is_group:
                self._record_answer(monitor, conversation_id, agent, response, _stream_chunks,
                                    message_source=message_source, attachments=_posted)
                _posted_copies = []  # the record on disk holds them now
                if _posted:
                    # The reply the UI is sent carries the text alone: the record
                    # with its files reaches the open chat as its history.
                    await self._broadcast_history_to_ui(conversation_id)

            # Store full context measurement from this request so next request's session_state
            # can expose it. One request stale, but accurate — context grows incrementally.
            # Prefer accurate token count from LLM adapter (first_prompt_tokens = round-1 context
            # before tool results inflate it); fall back to chars/4 estimate from cap_info.
            # Value + timestamp updated atomically so freshness is always derivable.
            new_token_count: Optional[int] = None
            if hasattr(agent, '_last_usage') and agent._last_usage:
                accurate = (agent._last_usage.get("first_prompt_tokens")
                            or agent._last_usage.get("prompt_tokens", 0))
                if accurate:
                    new_token_count = accurate
                elif hasattr(agent, '_last_cap_info') and agent._last_cap_info:
                    new_token_count = agent._last_cap_info.get("estimated_tokens_before", 0)
            elif hasattr(agent, '_last_cap_info') and agent._last_cap_info:
                new_token_count = agent._last_cap_info.get("estimated_tokens_before", 0)

            self._remember_breakdown(conversation_id, agent)

            if new_token_count is not None:
                monitor._tokens_after_last_response = new_token_count
                monitor._tokens_after_last_response_at = utc_now_iso()

            # Update token count in monitor after agent response.
            # Count tokens directly from the conversation history (user + assistant messages)
            # stored in the monitor — the same data that gets sent as input on every new request.
            # This excludes constant overhead (system prompt, tool schemas, agent memory) so the
            # counter reflects only the growing conversation portion, consistent with the intent
            # of the local AI chat token counter.
            # Use accurate tokenizer if available (via agent's LLM adapter).
            _history_text = " ".join(
                msg.get("content", "") or ""
                for msg in monitor.message_history
            )
            _token_counter = getattr(getattr(agent, 'llm_adapter', None), '_token_counter', None)
            _model_name = (getattr(agent.llm_adapter, 'default_model', lambda: None)()
                           if hasattr(agent, 'llm_adapter') else None)
            if _token_counter and _model_name and _history_text:
                conversation_tokens = _token_counter.count_tokens(_history_text, _model_name)
            else:
                conversation_tokens = len(_history_text) // 4
            if conversation_tokens:
                context_window = self._window_of_chat(conversation_id)
                if context_window:
                    monitor.set_token_limit(context_window)
                monitor.set_token_count(conversation_tokens)

            # The group counter shows one row per agent, so each row carries its
            # own window — the shared monitor limit would print the group's
            # largest against every agent's usage.
            agent_token_limit = (
                self._window_of_chat(conversation_id)
                or monitor.get_token_usage().get("token_limit")
                or 0
            )
            if (conversation_id.startswith("group-") and new_token_count
                    and agent_token_limit and self.agent_id and self.service):
                try:
                    self.service.update_group_agent_context(
                        conversation_id, self.agent_id, new_token_count,
                        agent_token_limit, self._agent_display_name or self.agent_id)
                except Exception as e:
                    log.debug("update_group_agent_context failed: %s", e)

            await self._complete_turn(emitter, task_id, conversation_id, response)
            return response

        except Exception as e:
            # A failed turn writes no answer: the files it posted into the chat would stay in
            # files/ with no record showing them (follow-up 12): those taken for a record that
            # was not written, and those not taken yet.
            try:
                from ..dpc_agent.tools.chat_files import remove_posted_copies
                remove_posted_copies(_posted_copies)
                discard = getattr(agent, "discard_posted_attachments", None)
                if discard is not None:
                    discard(conversation_id)
            except Exception:
                log.warning("Posted files of the failed turn in %s not removed", conversation_id,
                            exc_info=True)
            # Emit TASK_FAILED event
            await emitter.emit(EventType.TASK_FAILED, {
                "task_id": task_id,
                "task_type": "chat",
                "conversation_id": conversation_id,
                "error": str(e),
            })
            # Clear progress indicator on failure too
            self._emit_progress_clear(conversation_id)
            raise

    async def _end_turn_by_guard(self, agent: Any, monitor: ConversationMonitor, emitter, task_id: str,
                                 conversation_id: str, notice: str,
                                 message_source: Optional[str] = None) -> None:
        """A turn a guard here refuses before any model call: its notice is the answer."""
        # No run: what the agent holds is the previous turn's, and the caller reads it
        # as this one's. The record closes the turn the message opened.
        agent._last_usage = {}
        agent._last_trace = {"turn_end": "guard"}
        if not conversation_id.startswith("group-"):
            monitor.add_message(
                role="assistant",
                content=notice,
                timestamp=utc_now_iso(),
                sender_node_id=conversation_id,
                sender_name=self._current_agent_display_name,
                turn_end="guard",
                message_source=message_source,
            )
            monitor.save_history()
        # The thinking line went up above; the turn ends the way any other does, or
        # it stays on with no TASK_COMPLETED.
        await self._complete_turn(emitter, task_id, conversation_id, notice)

    def _record_prompt(self, monitor: ConversationMonitor, message: str, sender_name: str,
                       attachments: Optional[List[Dict[str, Any]]] = None,
                       task_type: Optional[str] = None,
                       message_source: Optional[str] = None,
                       telegram_chat_id: Optional[str] = None,
                       sender_type: Optional[str] = None,
                       sender_node_id: Optional[str] = None) -> None:
        """The user-side record a run answers, saved at once, with the turn's source
        and, for a Telegram message, the chat it came from (the reply goes there).
        `sender_type` says who typed the message where the door knows it — the
        owner's own doors pass "human"; a writer that does not know (a scheduled
        task's prompt, a stranger's message) leaves it off, and the line the agent
        reads then names only the node that stored it. `sender_node_id` is the node that
        asked when that is another one; without it the prompt is this node's."""
        monitor.add_message(
            role="user",
            content=message,
            attachments=attachments,
            timestamp=utc_now_iso(),
            sender_node_id=sender_node_id or getattr(self.service.p2p_manager, "node_id", "local-user"),
            sender_name=sender_name,
            task_type=task_type,
            message_source=message_source,
            telegram_chat_id=telegram_chat_id,
            sender_type=sender_type,
        )
        monitor.save_history()

    @staticmethod
    def _answer_extras(agent: Any, response: Optional[str], stream_chunks: List[str]) -> tuple:
        """What a run left beside its text: (thinking, streamed output when it differs)."""
        thinking = agent._last_usage.get("thinking") if agent._last_usage else None
        raw = "".join(stream_chunks) if stream_chunks else None
        # A reply streamed in pieces is no chunk the loop's filter can read: its written call is
        # taken out here, for the record. The live text has shown it by now.
        raw = without_tag_calls(raw) if raw else raw
        streaming_raw = raw if raw and raw.strip() != (response or "").strip() else None
        return thinking, streaming_raw

    def _record_answer(self, monitor: ConversationMonitor, conversation_id: str, agent: Any,
                       response: Optional[str], stream_chunks: List[str],
                       message_source: Optional[str] = None,
                       attachments: Optional[List[Dict[str, Any]]] = None) -> None:
        """The assistant record of a finished run, with its trace, saved at once.

        Kept when there is text, thinking, streamed output or an attachment: the UI
        shows the last three too. `attachments` are the files the run posted into
        this chat (chat_post_file, ADR-051 D40/D41); an answer that is only a file
        is kept with an empty text (Zcode #51 correction 4). A run that ended
        without an answer is kept with why (`turn_end`, named by the loop's exit
        branch, never read from the text), or the prompt stood alone and the next
        one held two user turns.
        """
        # Taken first: a run kept no record of leaves none behind for the next turn.
        stop_notes = self.take_stop_notes(conversation_id)
        thinking, streaming_raw = self._answer_extras(agent, response, stream_chunks)
        has_content = response and response.strip() != _THINKING_FALLBACK
        if not (has_content or thinking or streaming_raw or attachments):
            return
        trace = getattr(agent, '_last_trace', None) or {}
        turn_end = trace.get("turn_end")
        if turn_end is not None and turn_end not in TURN_END_VALUES:
            log.warning("Unknown turn_end %r from the loop; saved as an answer", turn_end)
            turn_end = None
        tool_calls = trace.get("accumulated_tool_calls") or []
        monitor.add_message(
            role="assistant",
            content=response or "",
            timestamp=utc_now_iso(),
            sender_node_id=conversation_id,
            sender_name=self._agent_display_name or self.agent_id or "DPC Agent",
            sender_type="agent",
            thinking=thinking,
            streaming_raw=streaming_raw,
            tool_calls=tool_calls or None,
            turn_end=turn_end,
            message_source=message_source,
            speed_summary=trace.get("speed_summary"),
            stop_notes=stop_notes or None,
            unbacked_claim=trace.get("unbacked_claim"),
            attachments=list(attachments) if attachments else None,
        )
        monitor.save_history()

    @staticmethod
    def _take_posted_attachments(agent: Any, conversation_id: str) -> List[Dict[str, Any]]:
        """The files the agent's last turn in this chat posted (DpcAgent.take_posted_attachments);
        [] for an agent that has no such method."""
        take = getattr(agent, "take_posted_attachments", None)
        if take is None:
            return []
        try:
            return list(take(conversation_id) or [])
        except Exception as e:  # an attachment is never worth losing the answer over
            log.warning("Posted attachments of %s not read: %s", conversation_id, e)
            return []

    @staticmethod
    def _take_posted_attachments_and_copies(agent: Any, conversation_id: str) -> tuple:
        """(attachments, paths copied anew) of the agent's last turn in this chat: the copies are
        removed again should the record not be written. ([], []) for an agent without them."""
        take = getattr(agent, "take_posted_attachments", None)
        if take is None:
            return [], []
        try:
            attachments, copies = take(conversation_id, with_copies=True)
            return list(attachments or []), list(copies or [])
        except TypeError:  # a take without `with_copies` (a test double): no copies to remove
            return DpcAgentManager._take_posted_attachments(agent, conversation_id), []
        except Exception as e:  # an attachment is never worth losing the answer over
            log.warning("Posted attachments of %s not read: %s", conversation_id, e)
            return [], []

    async def _broadcast_text_chunk(self, chunk: str, conversation_id: str) -> None:
        """Broadcast one streamed text chunk to the UI (the agent_text_chunk event)."""
        try:
            local_api = getattr(self.service, "local_api", None)
            if local_api and hasattr(local_api, "broadcast_event"):
                await local_api.broadcast_event("agent_text_chunk", {
                    "conversation_id": conversation_id,
                    "chunk": chunk,
                    "ts": utc_now_iso(),
                })
        except Exception as e:
            log.debug(f"Failed to emit text chunk: {e}")

    async def _broadcast_stream_reset(self, conversation_id: str) -> None:
        """Tell the UI that the text streamed so far in this turn is withdrawn: the
        agent_text_chunk event with `reset` and no chunk (loop `on_stream_discard`)."""
        try:
            local_api = getattr(self.service, "local_api", None)
            if local_api and hasattr(local_api, "broadcast_event"):
                await local_api.broadcast_event("agent_text_chunk", {
                    "conversation_id": conversation_id,
                    "chunk": "",
                    "reset": True,
                    "ts": utc_now_iso(),
                })
        except Exception as e:
            log.debug(f"Failed to emit the stream reset: {e}")

    @contextlib.asynccontextmanager
    async def _task_progress_scope(self, conversation_id: str, run: Optional[Dict[str, Any]] = None):
        """Live activity and full turn context for a scheduled chat or check_back run.

        Binds progress, text chunks, Stop/Kill events, conversation history,
        chat_context, reader_identity, session_state, trigger_message_id and
        resolved reasoning_effort for process(). Group monitors stay read-only
        per ADR-031 §3 (the post is the record).
        """
        agent_display_name = self._agent_display_name or self.agent_id or "DPC Agent"
        self._current_agent_display_name = agent_display_name
        self._emit_progress("thinking", conversation_id)

        run = run if run is not None else {}
        is_group = isinstance(conversation_id, str) and conversation_id.startswith("group-")
        task_type = run.get("task_type") or "chat"
        monitor = None
        record_to_monitor = None
        recorded_prompt_id = None
        chat_context = None
        if run.get("prompt"):
            if not is_group:
                # A record that cannot be written must not cost the run its answer.
                try:
                    monitor = self._get_or_create_agent_monitor(conversation_id)
                    self._record_prompt(
                        monitor, run["prompt"], f"Scheduled {task_type}",
                        task_type=task_type, message_source=run.get("message_source"),
                    )
                    record_to_monitor = monitor
                    try:
                        history = (
                            monitor.get_message_history()
                            if hasattr(monitor, "get_message_history")
                            else getattr(monitor, "message_history", None)
                        )
                        if history and isinstance(history[-1], dict):
                            recorded_prompt_id = history[-1].get("id")
                    except Exception:
                        recorded_prompt_id = None
                except Exception as e:
                    log.warning("Task run in %s: prompt not recorded: %s", conversation_id, e)
                    monitor = None
                    record_to_monitor = None
                await self._broadcast_history_to_ui(conversation_id)
            else:
                # Reuse the group's live monitor from CoreService (same factory as
                # ordinary group turns) without calling load_history() on it, so we
                # never clobber concurrent incoming group messages or drift from
                # the factory's participants/instruction_set/threshold.
                try:
                    getter = getattr(self.service, "_get_or_create_conversation_monitor", None)
                    monitor = getter(conversation_id) if callable(getter) else None
                except Exception as e:
                    log.warning("Task run in %s: group monitor unavailable: %s", conversation_id, e)
                    monitor = None

            try:
                if is_group:
                    builder = getattr(self.service, "_group_chat_context", None)
                    chat_context = builder(conversation_id) if callable(builder) else None
                else:
                    asker = run.get("asker")
                    sender_name = (asker.get("name") if isinstance(asker, dict) else None) or "User"
                    chat_context = self._one_to_one_chat_context(
                        conversation_id,
                        run.get("message_source"),
                        sender_name,
                        agent_display_name,
                        run.get("reply_telegram_chat_id"),
                    )
            except Exception as e:
                log.debug("Task run in %s: chat_context unavailable: %s", conversation_id, e)
                chat_context = None

        reader_identity = {
            "agent_id": self.agent_id or "",
            "display_name": agent_display_name,
            "node_id": getattr(getattr(self.service, "p2p_manager", None), "node_id", "") or "",
        }
        try:
            session_state = self.get_session_state(conversation_id)
        except Exception as e:
            log.debug("Task run in %s: session_state unavailable: %s", conversation_id, e)
            session_state = None

        reasoning_effort, effort_source = self._resolve_reasoning_effort(conversation_id, None)
        log.info(
            "Reasoning effort for %s: %s (source=%s, agent_id=%s)",
            conversation_id, reasoning_effort or "unresolved",
            effort_source, self.agent_id or "unset",
        )

        if not is_group and recorded_prompt_id:
            trigger_message_id = recorded_prompt_id
        elif is_group and run.get("task_id"):
            trigger_message_id = run.get("task_id")
        else:
            trigger_message_id = None

        def emit_progress_with_context(msg: str, tool: str = None, round: int = None, tool_calls=None, speed=None,
                                       stop_note: str = None):
            self._emit_progress(msg, conversation_id, tool, round, tool_calls, speed, stop_note)

        streamed: List[str] = []

        async def emit_stream_chunk(chunk: str, conv_id: str):
            streamed.append(chunk)
            await self._broadcast_text_chunk(chunk, conv_id)

        async def discard_stream(conv_id: str):
            del streamed[:]
            await self._broadcast_stream_reset(conv_id)

        interrupt_ev = asyncio.Event()
        kill_ev = asyncio.Event()
        self._interrupt_events[conversation_id] = interrupt_ev
        self._kill_events[conversation_id] = kill_ev
        self._open_stop_notes(conversation_id)
        try:
            live_kwargs: Dict[str, Any] = {
                "emit_progress": emit_progress_with_context,
                "on_stream_chunk": emit_stream_chunk,
                "on_stream_discard": discard_stream,
                "stop_event": interrupt_ev,
                "kill_event": kill_ev,
                "reasoning_effort": reasoning_effort,
                "reader_identity": reader_identity,
            }
            if monitor is not None:
                live_kwargs["conversation_monitor"] = monitor
            if session_state is not None:
                live_kwargs["session_state"] = session_state
            if chat_context is not None:
                live_kwargs["chat_context"] = chat_context
            if trigger_message_id is not None:
                live_kwargs["trigger_message_id"] = trigger_message_id
            yield live_kwargs
            # The agent object that ran it: a per-alias agent holds its own trace.
            ran_on = run.get("agent") or self._agent
            if record_to_monitor is not None and "answer" in run and ran_on is not None:
                try:
                    self._record_answer(record_to_monitor, conversation_id, ran_on, run["answer"], streamed,
                                        message_source=run.get("message_source"),
                                        attachments=self._take_posted_attachments(ran_on, conversation_id))
                except Exception as e:
                    log.warning("Task run in %s: answer not recorded: %s", conversation_id, e)
                await self._broadcast_history_to_ui(conversation_id)
        finally:
            if self._interrupt_events.get(conversation_id) is interrupt_ev:
                self._interrupt_events.pop(conversation_id, None)
            if self._kill_events.get(conversation_id) is kill_ev:
                self._kill_events.pop(conversation_id, None)
            self._emit_progress_clear(conversation_id)

    async def _broadcast_history_to_ui(self, conversation_id: str) -> None:
        """Push an agent chat's history to the open chat (agent_history_updated),
        in the shape the Telegram bridge's method of this name sends."""
        if not conversation_id.startswith("agent_"):
            return
        try:
            local_api = getattr(self.service, "local_api", None)
            monitor = self._agent_monitors.get(conversation_id)
            if local_api is None or monitor is None:
                return
            messages = monitor.get_message_history()
            last_usage = getattr(self._agent, "_last_usage", None) or {}
            await local_api.broadcast_event("agent_history_updated", {
                "conversation_id": conversation_id,
                "messages": messages,
                "message_count": len(messages),
                "tokens_used": monitor.current_token_count,
                "token_limit": monitor.token_limit,
                "thinking": last_usage.get("thinking"),
                "tokens_after_last_response": monitor._tokens_after_last_response,
                "tokens_after_last_response_at": monitor._tokens_after_last_response_at,
            })
        except Exception as e:
            log.warning("Failed to push agent history for %s: %s", conversation_id, e)

    async def _complete_turn(self, emitter, task_id: str, conversation_id: str, response: str) -> None:
        """How a chat turn that answered ends: TASK_COMPLETED, then the progress line cleared."""
        await emitter.emit(EventType.TASK_COMPLETED, {
            "task_id": task_id,
            "task_type": "chat",
            "conversation_id": conversation_id,
            "response_length": len(response),
            "result": response[:200] if len(response) > 200 else response,
        })
        self._emit_progress_clear(conversation_id)

    def _get_or_create_agent_monitor(self, conversation_id: str) -> ConversationMonitor:
        """
        Get or create a ConversationMonitor for agent conversations.

        Reuses CoreService's existing ConversationMonitor infrastructure
        to track messages and token usage for agent sessions.

        Args:
            conversation_id: Unique ID for this conversation

        Returns:
            ConversationMonitor instance for this conversation
        """
        if conversation_id not in self._agent_monitors:
            # Create participants list for agent conversation
            node_id = getattr(self.service.p2p_manager, "node_id", "local-user")
            participants = [
                {
                    "node_id": node_id,
                    "name": "User",
                    "context": "local"
                },
                {
                    "node_id": self.agent_id or "dpc-agent",
                    "name": self._agent_display_name or self.agent_id or "DPC Agent",
                    "context": "agent"
                }
            ]

            # Get settings and LLM manager from CoreService
            settings = getattr(self.service, "settings", None)
            llm_manager = getattr(self.service, "llm_manager", None)

            # Create monitor with same settings as P2P conversations
            monitor = ConversationMonitor(
                conversation_id=conversation_id,
                participants=participants,
                llm_manager=llm_manager,
                knowledge_threshold=0.7,
                settings=settings,
                ai_query_func=getattr(self.service, "send_ai_query", None),
                auto_detect=False,  # Manual extraction only (agent triggers via tool)
                instruction_set_name="general"
            )

            # Load history from disk immediately so existing messages are preserved
            # when Telegram (or any other caller) sends the first message after a restart.
            # Without this, process_message() would start with an empty monitor and
            # save_history() would overwrite the disk file with only the new messages.
            history_path = monitor._get_history_path()
            if history_path.exists():
                monitor.load_history()
                log.debug(f"Loaded {len(monitor.message_history)} messages from disk for {conversation_id}")
                # Also restore full_conversation/message_buffer for knowledge extraction.
                # load_history() only fills message_history (the dict store); without this
                # rebuild, end_session would only analyze messages from the current
                # in-memory session and miss all historical context.
                monitor.rebuild_extraction_buffers_from_history()

            self._set_monitor_window(conversation_id, monitor)

            self._agent_monitors[conversation_id] = monitor
            log.debug(f"Created ConversationMonitor for agent conversation: {conversation_id}")

        return self._agent_monitors[conversation_id]

    def _resolve_context_window(self, chat_alias: Optional[str] = None) -> Optional[int]:
        """Resolve this agent's context window, on the alias a chat names or else from its current config (override -> peer metadata -> the alias -> the alias the adapter falls back on); None when nobody knows."""
        return self._window_and_gap(chat_alias)[0]

    def _window_and_gap(self, chat_alias: Optional[str] = None) -> tuple:
        """(the window, None), or (None, the sentence saying why it is not known)."""
        llm_manager = getattr(self.service, "llm_manager", None)
        if not llm_manager:
            return None, None
        stored_cw = self.config.get("context_window")
        if stored_cw and not chat_alias:
            return int(stored_cw), None
        provider_alias = chat_alias or self.config.get("provider_alias", "")
        compute_host = "" if chat_alias else self.config.get("compute_host", "")
        # The order the adapter routes in: a host set goes first (`llm_adapter.chat`).
        if compute_host and provider_alias:
            peer_providers = getattr(self.service, "peer_metadata", {}).get(compute_host, {}).get("providers", [])
            for p in peer_providers:
                if p.get("alias") == provider_alias:
                    cw = p.get("context_window")
                    if cw:
                        return int(cw), None
                    window = llm_manager.lookup_context_window(p["model"]) if p.get("model") else None
                    if window:
                        return window, None
                    return None, (f"The context window of '{provider_alias}' is not known: its host "
                                  "states none, so this message was not sent.")
        providers = getattr(llm_manager, "providers", None) or {}
        if provider_alias not in providers:
            fallbacks = (getattr(llm_manager, "agent_provider", None), getattr(llm_manager, "default_provider", None))
            provider_alias = next((alias for alias in fallbacks if alias in providers), None)
        if provider_alias:
            window = llm_manager.alias_context_window(provider_alias)
            if window:
                return window, None
            if runs_on_a_local_engine(providers[provider_alias]):
                return None, (f"The context window of '{provider_alias}' is not known: the alias sets no "
                              "Context Window and its engine has not said, so this message was not sent. "
                              "Set Context Window on the alias, or start its engine once in an AI chat.")
            return None, (f"The context window of '{provider_alias}' is not known: the alias sets no "
                          "Context Window and its model is not one this node has a size for, so this "
                          "message was not sent. Set Context Window on the alias.")
        # No alias at all: nothing to measure on, and the call has nowhere to go either.
        return None, None

    def _chat_alias(self, conversation_id: str) -> Optional[str]:
        return getattr(self, "_chat_aliases", {}).get(conversation_id)

    def _window_of_chat(self, conversation_id: str) -> Optional[int]:
        """This chat's window: on the alias its messages name, or else the configured one."""
        alias = self._chat_alias(conversation_id)
        return self._resolve_context_window(alias) if alias else self._resolve_context_window()

    def _set_monitor_window(self, conversation_id: str, monitor: ConversationMonitor) -> None:
        """The monitor's limit from the chat's window. Unknown is 0, the limit nothing
        measures against; a number a history file remembers is not kept in its place."""
        window = self._window_of_chat(conversation_id)
        if window:
            monitor.set_token_limit(window)
        elif self._window_and_gap(self._chat_alias(conversation_id))[1]:
            monitor.set_token_limit(0)

    def _remember_chat_alias(self, conversation_id: str, requested: Optional[str]) -> None:
        """Note the alias this turn's agent runs on, when it is a provider and not the configured one."""
        providers = getattr(getattr(self.service, "llm_manager", None), "providers", None) or {}
        if requested and requested in providers and requested != self.config.get("provider_alias"):
            self._chat_aliases[conversation_id] = requested
        else:
            getattr(self, "_chat_aliases", {}).pop(conversation_id, None)

    def _apply_media_aliases(self, agent: Any) -> None:
        """The agent's own Voice model (config voice_provider_alias; '' or absent =
        the node's global) onto the agent about to run, read from the config this
        manager holds."""
        config = getattr(self, "config", None) or {}
        try:
            agent.voice_provider_alias = config.get("voice_provider_alias") or None
        except Exception:
            pass

    def _host_of_alias(self, alias: str) -> str:
        """The peer a per-alias agent dials: the agent's own, unless a chat picked a local alias of another name."""
        providers = getattr(getattr(self.service, "llm_manager", None), "providers", None) or {}
        if alias in providers and alias != self.config.get("provider_alias"):
            return ""
        return self.config.get("compute_host", "")

    def apply_model_config(self, new_config: Dict[str, Any]) -> Optional[int]:
        """Apply an updated config to this live manager and re-resolve every active monitor's window so a model switch needs no restart; returns the window."""
        self.config = new_config
        # The configured alias is the one chosen last; a chat's own pick from before it ends.
        getattr(self, "_chat_aliases", {}).clear()
        if self._agent is not None:
            self._agent.set_provider_alias(new_config.get("provider_alias"))
            # The pin travels with the alias. Pushing only the alias is what
            # made a switch away from a peer model unfixable from the UI: the
            # config said «no peer» while the live adapter kept dialling one.
            self._agent.set_compute_host(new_config.get("compute_host", ""))
        for alias, cached in getattr(self, "_agents", {}).items():
            cached.set_compute_host(self._host_of_alias(alias))
        # The limit reaches the next turn of every agent object this manager holds.
        limit = research_limit_rounds(new_config)
        for held in {id(a): a for a in [self._agent, *getattr(self, "_agents", {}).values()]
                     if a is not None}.values():
            if getattr(held, "config", None) is not None:
                held.config.research_limit_rounds = limit
        for conversation_id, monitor in self._agent_monitors.items():
            self._set_monitor_window(conversation_id, monitor)
        return self._resolve_context_window()

    def refresh_context_window(self) -> None:
        """Re-resolve every live monitor's window after the provider list changed, and
        push a change to the chat headers."""
        changed = []
        for conversation_id, monitor in self._agent_monitors.items():
            before = monitor.token_limit
            self._set_monitor_window(conversation_id, monitor)
            if monitor.token_limit != before:
                changed.append(conversation_id)
        if not changed:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.ensure_future(self._push_window_to_ui(changed))

    async def _push_window_to_ui(self, conversation_ids: List[str]) -> None:
        """Tell the chat headers and the group counters the window these chats just moved to."""
        window = self._resolve_context_window()
        if window:
            await self._push_window_to_group_counters(window)
        broadcast = getattr(getattr(self.service, "local_api", None), "broadcast_event", None)
        if broadcast is None:
            return
        for conversation_id in conversation_ids:
            monitor = self._agent_monitors.get(conversation_id)
            if monitor is None or conversation_id.startswith("group-"):
                continue
            await broadcast("token_usage_updated", {
                "conversation_id": conversation_id,
                "tokens_used": monitor.current_token_count,
                "token_limit": monitor.token_limit,
                "history_tokens": monitor.current_token_count,
                "tokens_after_last_response": monitor._tokens_after_last_response,
                "tokens_after_last_response_at": monitor._tokens_after_last_response_at,
            })

    async def apply_model_config_live(self, new_config: Dict[str, Any]) -> Optional[int]:
        """apply_model_config plus an immediate push of the new window to every group counter this agent appears in, so a switch updates 1:1 and group UIs without a restart."""
        window = self.apply_model_config(new_config)
        if window:
            await self._push_window_to_group_counters(window)
        return window

    async def _push_window_to_group_counters(self, window: int) -> None:
        """The new window on every group counter this agent appears in."""
        if not (self.service and self.agent_id):
            return
        ctx = getattr(self.service, "_group_agent_context", {})
        affected = [gid for gid, agents in ctx.items() if self.agent_id in agents]
        broadcast = getattr(self.service, "broadcast_group_token_usage", None)
        for gid in affected:
            prompt_tokens, _old_limit, ts, name = ctx[gid][self.agent_id]
            ctx[gid][self.agent_id] = (prompt_tokens, window, ts, name)
            if broadcast:
                await broadcast(gid)

    def _billing_kwargs(self) -> Dict[str, Any]:
        """billing_model for AgentConfig, and whether the config named it or it is the default."""
        return {
            "billing_model": self.config.get("billing_model", "subscription"),
            "billing_model_explicit": "billing_model" in self.config,
        }

    def _remember_breakdown(self, conversation_id: str, agent: Any) -> None:
        """Keep the context breakdown of the request just made, under the chat it was made in."""
        if not hasattr(self, "_last_breakdowns"):
            self._last_breakdowns = {}
        cap_info = getattr(agent, "_last_cap_info", None) or {}
        self._last_breakdowns[conversation_id] = cap_info.get("context_breakdown")

    def get_session_state(self, conversation_id: str) -> Dict[str, Any]:
        """
        Get session state for an agent conversation.

        Returns token usage, context window, and other session info
        that the agent can use to make decisions about session management.

        Args:
            conversation_id: The conversation to get state for

        Returns:
            Dict with tokens_used, tokens_limit, usage_percent, messages_count
        """
        monitor = self._agent_monitors.get(conversation_id)
        config_cw = int(self.config.get("context_window", 0)) or 0
        # This agent's own window is the authority for this agent's rounds, and
        # it is resolved BEFORE the monitor is consulted. The monitor's
        # token_limit is shared state: a group monitor is set to the LARGEST
        # window among the group's agents, and history.json persists that number
        # for every monitor that later loads the file. Trusting it gave a local
        # 262 144-token agent a 1 000 000-token limit in a group — which is not
        # only a wrong figure on screen: the same number calibrates the overflow
        # guard (agent.py, AGENT-CTX-1) and its reserve, so the guard stopped
        # refusing anything long before the model itself ran out.
        own_window = self._window_of_chat(conversation_id) or 0
        # A window nobody knows is said, and no number stands in for it: 204800 below is
        # a default, and what a monitor holds may be the previous alias's.
        window_unknown = None if own_window else self._window_and_gap(self._chat_alias(conversation_id))[1]
        said = {"window_unknown": window_unknown} if window_unknown else {}
        if not monitor:
            return {
                "tokens_used": 0,
                "tokens_limit": 0 if window_unknown else own_window or config_cw or 204800,
                "usage_percent": 0,
                "messages_count": 0,
                **said,
            }

        usage = monitor.get_token_usage()
        token_limit = 0 if window_unknown else own_window or usage.get("token_limit") or config_cw or 204800
        history_tokens = usage.get("tokens_used", 0)
        tokens_after_last_response = monitor._tokens_after_last_response
        tokens_after_last_response_at = monitor._tokens_after_last_response_at
        if conversation_id.startswith("group-") and self.agent_id and self.service:
            try:
                own = self.service.get_group_agent_context(conversation_id, self.agent_id)
            except Exception:
                own = None
            if own and own[0] > (tokens_after_last_response or 0):
                tokens_after_last_response = own[0]
                tokens_after_last_response_at = own[2]
        # From the last request made in THIS chat; the agent's own _last_cap_info
        # is its last request in any chat.
        context_breakdown = getattr(self, "_last_breakdowns", {}).get(conversation_id)

        # The alias that actually served the last reply in this agent — from
        # the agent instance `process_message` last ran (which, on a
        # per-agent provider override, is not `self.agent`/`self.config`),
        # read off its own LLM adapter rather than the possibly-stale
        # `provider_alias` in config (S148 follow-up, Telegram footer balance
        # line).
        _last_agent = getattr(self, "_last_used_agent", None)
        _get_serving_alias = getattr(_last_agent, "last_serving_provider_alias", None)
        serving_provider_alias = _get_serving_alias() if callable(_get_serving_alias) else None

        return {
            "history_tokens": history_tokens,
            "history_usage_percent": round(history_tokens / token_limit * 100, 2) if token_limit else 0,
            "tokens_after_last_response": tokens_after_last_response,
            "tokens_after_last_response_at": tokens_after_last_response_at,
            # None, not 0, when no prompt was measured in this chat: a group's
            # first turn after a restart has history but no figure.
            "context_usage_percent": round(tokens_after_last_response / token_limit * 100, 2) if token_limit and tokens_after_last_response else None,
            "tokens_limit": token_limit,
            "messages_count": len(monitor.message_history),
            "context_breakdown": context_breakdown,
            "serving_provider_alias": serving_provider_alias,
            **said,
        }

    def reset_conversation(self, conversation_id: str) -> bool:
        """
        Reset conversation history for a specific conversation.

        If the monitor is not in memory (e.g. after backend restart, before
        any message has been sent in this session) but history.json exists
        on disk, hydrates the monitor first so _archive_current_session can
        archive before clearing. Without this, the caller's fallback would
        unlink history.json directly, losing the session.

        Args:
            conversation_id: The conversation to reset (e.g., "telegram-12345")

        Returns:
            True if reset was successful, False if no monitor and no history file
        """
        monitor = self._agent_monitors.get(conversation_id)
        if not monitor:
            from dpc_protocol.paths import dpc_home
            history_path = (
                dpc_home() / "conversations"
                / conversation_id / "history.json"
            )
            if history_path.exists():
                log.info(f"Hydrating monitor from disk for reset: {conversation_id}")
                monitor = self._get_or_create_agent_monitor(conversation_id)
            else:
                log.debug(f"Conversation not found for reset: {conversation_id}")
                return False

        preserve, max_sessions = self._get_history_settings()
        archive_count = monitor.reset_conversation(preserve=preserve, max_sessions=max_sessions)
        log.info(f"Reset conversation: {conversation_id} (preserve={preserve}, archives={archive_count})")
        # Broadcast warning if archive is approaching the retention limit (≥80%).
        # When max_sessions is 0 (unlimited), no limit to approach — skip warning.
        if preserve and max_sessions > 0 and archive_count >= int(max_sessions * 0.8):
            import asyncio
            local_api = getattr(self.service, "local_api", None)
            if local_api:
                asyncio.ensure_future(local_api.broadcast_event("session_archive_warning", {
                    "conversation_id": conversation_id,
                    "archive_count": archive_count,
                    "max_sessions": max_sessions,
                }))
        return True

    def _get_history_settings(self) -> tuple:
        """Return (preserve_on_reset, max_archived_sessions) from firewall config.

        max_archived_sessions: 0 = unlimited (keep all archives), >0 = cap.
        """
        if not self.firewall:
            return True, 0
        return self.firewall.get_history_settings(self.agent_id)

    def _emit_progress(
        self,
        message: str,
        conversation_id: str = None,
        tool_name: str = None,
        round: int = None,
        tool_calls=None,
        speed=None,
        stop_note: str = None,
        stop_who: str = None,
    ) -> None:
        """Emit progress message to DPC UI (if available).

        `stop_note` (one of `loop.STOP_NOTE_KINDS`) marks a status line about a Stop: the
        panel shows it as a line of its own and not as thinking or a tool. It is also kept
        for the turn's record (`take_stop_notes`) and told to the Telegram chat the turn
        serves (`AgentTelegramBridge.notice_for_stop`); `stop_who` names the person who
        pressed it, the Stop's presser when not given."""
        if stop_note:
            self._remember_stop_note(conversation_id, stop_note, message, stop_who)
        try:
            # Try to broadcast via local_api if available
            local_api = getattr(self.service, "local_api", None)
            if local_api and hasattr(local_api, "broadcast_event"):
                import asyncio
                asyncio.create_task(local_api.broadcast_event("agent_progress", {
                    # No length cap — live progress must carry the full reasoning / tool args
                    # so the user sees exactly what the agent is doing each round.
                    "message": message,
                    "conversation_id": conversation_id,
                    "tool_name": tool_name,
                    "round": round,
                    "speed": speed,
                    # Full per-round tool snapshot (set on tool completion) so the UI renders
                    # the authoritative list per-conversation instead of accumulating a lossy
                    # event stream — fixes dropped results + chat-switch gaps.
                    # Outputs clipped to what the tool row shows (tool_detail.py):
                    # the snapshot is re-sent whole on every tool completion.
                    "tool_calls": clip_tool_calls(tool_calls),
                    "agent_name": getattr(self, '_current_agent_display_name', ''),
                    "agent_id": self.agent_id or '',
                    "ts": utc_now_iso(),
                    **({"stop_note": stop_note} if stop_note else {}),
                }))
        except Exception as e:
            log.debug(f"Failed to emit progress: {e}")

    def _open_stop_notes(self, conversation_id: str) -> None:
        """A turn starts: its Stop lines start empty (lines a turn that never reached its
        record left behind are not the next turn's)."""
        self.__dict__.setdefault("_stop_notes", {}).pop(conversation_id, None)
        self.__dict__.setdefault("_stop_who", {}).pop(conversation_id, None)

    def _remember_stop_note(self, conversation_id: str, kind: str, text: str,
                            who: Optional[str] = None) -> None:
        """Keep one Stop line for the record of the turn, and tell Telegram.

        `who` is the person who pressed this line's button; the loop's lines (the summary,
        a stop before the first step) name the person whose Stop began them."""
        presser = (who if who is not None
                   else self.__dict__.setdefault("_stop_who", {}).get(conversation_id, ""))
        presser = (presser or "").strip() or "the user"
        self.__dict__.setdefault("_stop_notes", {}).setdefault(conversation_id, []).append(
            {"kind": kind, "who": presser, "ts": utc_now_iso(), "text": text})
        bridge = getattr(self, "_telegram_bridge", None)
        if bridge is not None:
            try:
                bridge.notice_for_stop(conversation_id, kind, presser)
            except Exception as e:  # a Stop must still reach the loop
                log.debug("Telegram was not told of the %s stop note: %s", kind, e)

    def take_stop_notes(self, conversation_id: str) -> List[Dict[str, str]]:
        """The Stop lines of the turn that just ended in this conversation, in order, taken
        out (a second call gets none). Empty for a turn nobody stopped."""
        return self.__dict__.setdefault("_stop_notes", {}).pop(conversation_id, None) or []

    async def _say_status(self, conversation_id: str, text: str, by_agent: bool = True) -> None:
        """The status line this agent shows in a chat (see `agent_status`); never worth failing a turn over."""
        registry = getattr(self.service, "agent_status", None)
        if registry is None:
            return
        try:
            await registry.set(self.agent_id or "dpc-agent", self._agent_display_name or self.agent_id or "DPC Agent",
                               conversation_id, text, by_agent=by_agent)
        except Exception as e:
            log.debug(f"Failed to set the status of {self.agent_id}: {e}")

    def _emit_progress_clear(self, conversation_id: str) -> None:
        """Emit progress clear event to DPC UI (when task completes/fails)."""
        registry = getattr(self.service, "agent_status", None)
        if registry is not None:
            import asyncio
            asyncio.ensure_future(registry.clear(
                self.agent_id or "dpc-agent", self._agent_display_name or self.agent_id or "DPC Agent", conversation_id))
        try:
            local_api = getattr(self.service, "local_api", None)
            if local_api and hasattr(local_api, "broadcast_event"):
                import asyncio
                asyncio.create_task(local_api.broadcast_event("agent_progress_clear", {
                    "conversation_id": conversation_id,
                }))
        except Exception as e:
            log.debug(f"Failed to emit progress clear: {e}")

    def get_status(self) -> Dict[str, Any]:
        """Get agent status."""
        status = {
            "initialized": self._agent is not None,
            "agent_root": str(self.agent_root),
            "config": {
                "budget_usd": self.config.get("budget_usd"),
                "billing_model": self.config.get("billing_model", "subscription"),
                "max_rounds": self.config.get("max_rounds", 200),
                "tools": self.config.get("tools", []),
            },
        }

        if self._agent is not None:
            status["agent"] = self._agent.get_status()

        return status

    def reset_memory(self) -> None:
        """Reset agent memory to defaults."""
        if self._agent is not None:
            self._agent.reset_memory()
        else:
            # Reset directly via Memory class
            from ..dpc_agent.memory import Memory
            memory = Memory(agent_root=self.agent_root)
            memory.save_scratchpad(memory._default_scratchpad())
            memory.save_identity(memory._default_identity())

    def is_running(self) -> bool:
        """Check if agent is running."""
        return self._agent is not None

