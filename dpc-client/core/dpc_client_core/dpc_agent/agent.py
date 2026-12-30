"""
DPC Agent — Simplified Agent Orchestrator.

A simplified version of Ouroboros's agent for DPC Messenger integration.
Key differences from Ouroboros:
- Single process (no workers/supervisor)
- Uses DPC's LLMManager (not OpenRouter)
- All state in ~/.dpc/agent/
- No Telegram (uses DPC messaging)
- Simplified task handling

The agent:
1. Receives messages from DPC
2. Builds context (memory + DPC context)
3. Runs LLM loop with tools
4. Returns response
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from ..managers.llama_server_supervisor import card_held_for
from .llm_adapter import DpcLlmAdapter, local_alias_of, local_engine_of
from .run_gate import RunGate, hold as hold_run_gate, turn_title
from .tools.registry import ToolRegistry, ToolContext
from .memory import Memory, generate_smart_index
from .memory_config import get_memory_config
from .skill_store import SkillStore
from .skill_reflection import SkillReflector, REFLECTION_ROUNDS_THRESHOLD
from .context import (
    CONTEXT_ROUND_RESERVE_TOKENS, _mark_morning_brief_consumed, build_llm_messages,
    context_reserve_of, recall_off_loop, text_of_messages, _row_predicate,
)
from .sent_annotations import SentAnnotationStore
from .unbacked_claim import unbacked_claim_note
from .loop import (
    DEFAULT_RESEARCH_LIMIT_ROUNDS,
    CallKilled, _chat_unless_killed, note_a_tool_less_turn, run_llm_loop, RECORDED_USAGE_FIELDS, task_cost_fields,
    unmeasured_task_cost,
)
from .utils import (
    get_agent_root, ensure_agent_dirs, utc_now_iso, append_jsonl, load_agent_config
)
from .task_queue import TaskQueue, TaskPriority, Task, queued_text
from .task_types import TaskTypeDefinition, BUILTIN_TASK_TYPES
from .events import EventType, get_event_emitter
from .budget import BillingModel, HybridBudget

if TYPE_CHECKING:
    from ..llm_manager import LLMManager
log = logging.getLogger(__name__)

# The agent bot's turn written by the owner himself: from the user id in the agent's
# `telegram_owner_user_id`, in a private chat with the bot, every message of the burst
# (card A-TELEGRAM-TURN-CANNOT-TELL-THE-OWNER-FROM-ANYONE-IN-AN-ALLOWED-CHAT; the
# per-agent key is Mike's call, 2026-11-07). Any other Telegram turn is "telegram".
# The string is Mike's word, 2026-11-08; it lives here alone, so a rename is this line.
TELEGRAM_OWNER_MESSAGE_SOURCE = "telegram_owner"

# The owner's own doors (Mike's call, 2026-11-07). Bridges count as the owner. A group
# turn is not decided by its source: its members decide (turn_class below).
_OWNER_MESSAGE_SOURCES = frozenset({"ui", "external_agent", TELEGRAM_OWNER_MESSAGE_SOURCE})


def is_owner_caller(message_source: Optional[str]) -> bool:
    """Is this turn from one of the owner's own doors? Telegram (other than the owner's
    own private chat), Discord, a group and an unnamed or unknown source are not: a
    caller that names no source fails closed. A group can still count as the owner,
    by its members (turn_class)."""
    return message_source in _OWNER_MESSAGE_SOURCES


# The audience of each memory layer (ADR-048; Mike's call, 2026-11-08, review by
# Zcode, Johnny, Ark; L6 became private on 2026-11-09, Mike's call, review by Zcode and
# Johnny). Read from agent_profiles.<id>.memory.layer_audience; an absent
# field or key keeps the default. memory/ counts as L5.
MEMORY_LAYERS = ("L5", "L6", "EXT")
ALL_MEMORY_LAYERS = frozenset(MEMORY_LAYERS)
LAYER_AUDIENCE_VALUES = ("private", "shared")
DEFAULT_LAYER_AUDIENCE = {"L5": "private", "L6": "private", "EXT": "private"}

# Who a turn is, for the layers it may see. Code words only.
OWNER_TURN = "owner"            # the owner's doors, or a group of this node and own nodes
OTHER_NODE_TURN = "other_node"  # a group with anyone else, a Discord bridge, an unknown group
STRANGER_TURN = "stranger"      # telegram, discord, no source, anything unknown
_CLASS_NOT_GIVEN = object()     # _get_allowed_tools: classify the turn itself


def turn_class(message_source: Optional[str], group: Optional[Any] = None,
               this_node_id: Optional[str] = None,
               own_nodes: Optional[Any] = None,
               audience: Optional[str] = None) -> str:
    """Whose turn this is: OWNER_TURN, OTHER_NODE_TURN or STRANGER_TURN.

    The class of the chat's kind (ADR-049 Decision 1, `chat_kind`): a group is the
    owner's when its `audience` mark says `private`, or, unmarked, when every member is
    this node or one of its own nodes; never when it is a Discord bridge. Without a mark
    the class comes from the members, not from who wrote the mention: the answer goes to
    all of them. An empty roster or a group that cannot be found is never the owner's.
    """
    from .chat_kind import chat_kind, class_of_kind
    return class_of_kind(chat_kind(message_source, group, this_node_id, own_nodes, audience))


def layer_audience(memory_settings: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """The audience of each layer: the defaults, overridden by valid entries only."""
    audience = dict(DEFAULT_LAYER_AUDIENCE)
    marks = (memory_settings or {}).get("layer_audience")
    if isinstance(marks, dict):
        for layer, value in marks.items():
            if layer in audience and value in LAYER_AUDIENCE_VALUES:
                audience[layer] = value
    return audience


def open_layers(cls: str, audience: Optional[Dict[str, str]] = None) -> frozenset:
    """The memory layers a turn of this class may see."""
    if cls == OWNER_TURN:
        return ALL_MEMORY_LAYERS
    if cls == OTHER_NODE_TURN:
        marks = audience or DEFAULT_LAYER_AUDIENCE
        return frozenset(layer for layer in MEMORY_LAYERS if marks.get(layer) == "shared")
    return frozenset()


# How much of an overdue reminder's text its skip line quotes.
OVERDUE_REMINDER_TEXT_LIMIT = 160

# What DpcAgent.schedule_task raises when its queue has no running processor (Zcode #143).
NO_TASK_PROCESSOR_ERROR = (
    "Not scheduled: this agent has no running task processor, so nothing would run the "
    "task. Nothing was queued.")


# Who asked (ADR-053). The room decides what the agent may say (turn_class above); the
# asker decides what it may do. Code words only.
ASKER_HUMAN = "human"
ASKER_AGENT = "agent"
ASKER_UNKNOWN = "unknown"
ASKER_KINDS = (ASKER_HUMAN, ASKER_AGENT, ASKER_UNKNOWN)


@dataclass(frozen=True)
class Asker:
    """The person or agent whose message started a turn (ADR-053 Decision 2).

    `node_id` is the node it belongs to; `verified` says whether that node is known (a
    peer post whose signature checked out, or anything written on this node) rather than
    claimed. `is_owner` is set where the asker is computed: by the routing for this node's
    own doors and its own posts, and by `DpcAgent.resolve_asker` for the nodes in the
    agent's `own_node_group` (its profile's, else the node's). A claimed node id never
    makes an owner (D-a). `via` names the own agents that relayed the request, oldest
    first (Q2): an agent woken by an own agent's post inherits the asker of the turn that
    wrote the post, and the card reads "Miron via Ark".
    """

    kind: str = ASKER_UNKNOWN
    name: str = ""
    node_id: str = ""
    is_owner: bool = False
    verified: bool = False
    via: tuple = ()

    def relayed_by(self, agent_name: str) -> "Asker":
        """The same asker, one own agent further down the chain (Q2)."""
        name = (agent_name or "").strip()
        if not name or (self.via and self.via[-1] == name):
            return self
        return Asker(self.kind, self.name, self.node_id, self.is_owner, self.verified,
                     tuple(self.via) + (name,))

    def label(self) -> str:
        """"Miron", "Miron (not verified)", "Miron via Ark": the name a card shows."""
        who = self.name or (self.node_id[:16] if self.node_id else "") or "someone unknown"
        if self.node_id and not self.verified and not self.is_owner:
            who += " (not verified)"  # a peer post whose node is only claimed (D-a)
        if self.via:
            who += " via " + " via ".join(self.via)
        return who

    def card_fields(self) -> Dict[str, Any]:
        """What an approval card names (ADR-053 2.4): name, node id, human or agent."""
        return {
            "name": self.name,
            "node_id": self.node_id,
            "kind": self.kind,
            "verified": bool(self.verified),
            "via": list(self.via),
            "label": self.label(),
            "is_owner": bool(self.is_owner),
        }

    def to_record(self) -> Dict[str, Any]:
        """The form a scheduled task stores (Decision 2.9)."""
        return {"kind": self.kind, "name": self.name, "node_id": self.node_id,
                "is_owner": bool(self.is_owner), "verified": bool(self.verified),
                "via": list(self.via)}

    @classmethod
    def from_record(cls, record: Any) -> Optional["Asker"]:
        """An Asker from `to_record`'s dict; None for anything that is not one."""
        if isinstance(record, Asker):
            return record
        if not isinstance(record, dict):
            return None
        kind = record.get("kind")
        if kind not in ASKER_KINDS:
            kind = ASKER_UNKNOWN
        via = record.get("via") or ()
        if not isinstance(via, (list, tuple)):
            via = ()
        return cls(kind=kind, name=str(record.get("name") or ""),
                   node_id=str(record.get("node_id") or ""),
                   is_owner=record.get("is_owner") is True,
                   verified=record.get("verified") is True,
                   via=tuple(str(v) for v in via if v))


def asker_for_source(message_source: Optional[str], name: str = "",
                     node_id: str = "") -> Asker:
    """The asker of a turn from a door other than a group (ADR-053 Decision 2.2, D-f, D-g).

    `ui`, `telegram_owner` and `external_agent` are the owner; a Telegram chat that is not
    the owner's and Discord are a foreign human; a group with no asker computed (an old
    scheduled row, D-g) and no source at all are foreign and of unknown kind.
    """
    if message_source in ("ui", TELEGRAM_OWNER_MESSAGE_SOURCE):
        return Asker(ASKER_HUMAN, name or "the owner", node_id, is_owner=True, verified=True)
    if message_source == "external_agent":
        return Asker(ASKER_AGENT, name or "an external agent on this node", node_id,
                     is_owner=True, verified=True)
    if message_source in ("telegram", "discord"):
        return Asker(ASKER_HUMAN, name, "", is_owner=False, verified=False)
    return Asker(ASKER_UNKNOWN, name, node_id, is_owner=False, verified=False)


def peer_post_asker(sender_node_id: Optional[str], sender_name: str, verification: str,
                    is_agent_post: bool, this_node_id: Optional[str] = None) -> Asker:
    """The asker of a peer's group post (ADR-053 step 1, D-a).

    The node is the author's, as `_authenticate_author` gave it. Only a `verified` post
    names a known node and a known kind (the signed `sender_type`); any other verdict is a
    foreign asker of unknown kind, whatever node it claims. Whether a verified node is one
    of the agent's own nodes is the agent's call (`DpcAgent.resolve_asker`): the own node
    group is per agent.
    """
    verified = verification == "verified"
    if not verified:
        return Asker(ASKER_UNKNOWN, sender_name or "", sender_node_id or "",
                     is_owner=False, verified=False)
    kind = ASKER_AGENT if is_agent_post else ASKER_HUMAN
    own = bool(this_node_id) and sender_node_id == this_node_id
    return Asker(kind, sender_name or "", sender_node_id or "", is_owner=own, verified=True)


def tokens_block(usage: Dict[str, Any]) -> Dict[str, Any]:
    """What a finished task cost in tokens, for the record that outlives the log.

    The task result has carried a `tokens` field since it was written and it
    has been `{}` in all 133 files on this machine, because it asks
    `usage.get("tokens", {})` while the loop keeps its counters flat and
    creates no such key. The numbers were one name away the whole time.

    Provider-shaped fields (`RECORDED_USAGE_FIELDS`) are copied only when the
    provider reported them. Absent, not zero: the only reason this field went
    unnoticed for a year is that an empty value reads as a measurement.
    """
    block = {
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "total_tokens": usage.get("total_tokens", 0),
    }
    for field in RECORDED_USAGE_FIELDS:
        value = usage.get(field)
        if value is not None:
            block[field] = value
    return block


def select_prior_history(
    full_history: List[Dict[str, Any]],
    trigger_message_id: Optional[str],
) -> Optional[List[Dict[str, Any]]]:
    """Prior turns without the current trigger. Id-based dedup (ADR-031 T2):
    the positional slice cuts the wrong record when another participant's
    message lands mid-invoke.

    When the trigger carries a msg_index, only records numbered before it are
    prior: the trigger is rendered last, so a message that arrived after it
    (another agent answering first while this one waited on the group lock)
    would stand before it here and after it next turn, and the prompt would
    stop being a prefix of the next one. Later arrivals come back next turn,
    in index order after the trigger and this turn's reply."""
    if trigger_message_id:
        trigger = next((m for m in full_history if m.get("id") == trigger_message_id), None)
        trigger_index = trigger.get("msg_index") if trigger else None
        if isinstance(trigger_index, int) and not isinstance(trigger_index, bool):
            return [m for m in full_history
                    if m.get("id") != trigger_message_id
                    and not (isinstance(m.get("msg_index"), int)
                             and m["msg_index"] >= trigger_index)]
        return [m for m in full_history if m.get("id") != trigger_message_id]
    if len(full_history) > 1:
        return full_history[:-1]
    return None


@dataclass
class AgentConfig:
    """Configuration for the DPC agent."""
    # Dollar budget. None = subscription/unlimited (the default — z.ai is
    # subscription, paid per API access not per token). Set explicitly only
    # for pay_per_use providers where the BudgetLimitGuard must enforce a cap.
    budget_usd: Optional[float] = None
    max_rounds: int = 200
    # ResearchLimitGuard's limit of tool-only rounds without progress; the
    # agent config's research_limit_rounds (agent configuration dialog).
    research_limit_rounds: int = 15
    # Tool control is via firewall (privacy_rules.json), not config
    # Task queue settings
    enable_task_queue: bool = True

    # Budget settings
    billing_model: str = "subscription"  # or "pay_per_use"
    # True only when the agent's config names billing_model. The budget tracker
    # needs a shape either way; the runtime block prints the word only when set.
    billing_model_explicit: bool = False

    # Name of the embedding model, carried here because the agent builds the
    # per-process singleton before the manager's index pass runs — a value that
    # only reached the index pass would apply to nothing on the live path. None
    # means "whatever get_embedding_provider defaults to". The device is not
    # carried: it is the node's ([memory] embedding_device), applied inside
    # get_embedding_provider.
    embedding_model: Optional[str] = None


def _display_name_from(agent_root: pathlib.Path) -> Optional[str]:
    """The `name` in `<agent_root>/config.json`, or None when there is none."""
    try:
        cfg = json.loads((agent_root / "config.json").read_text(encoding="utf-8"))
        return cfg.get("name") or None
    except Exception:
        return None


class DpcAgent:
    """
    Simplified agent for DPC Messenger integration.

    Usage:
        agent = DpcAgent(llm_manager, config, firewall)
        response = await agent.process("Hello!", "conv-123")
    """

    def __init__(
        self,
        llm_manager: "LLMManager",
        config: Optional[AgentConfig] = None,
        agent_root: Optional[pathlib.Path] = None,
        firewall: Optional[Any] = None,  # ContextFirewall for tool control
        provider_alias: Optional[str] = None,  # Per-agent provider override (Phase 3)
        firewall_profile: Optional[str] = None,  # Per-agent permission profile (Phase 2)
        service: Optional[Any] = None,  # CoreService reference for commit proposals
        compute_host: str = "",  # Optional remote peer node_id for LLM inference
        run_gate: Optional[Any] = None,  # Per-agent run gate, shared with the manager
        task_queue: Optional[TaskQueue] = None,  # The agent root's one queue, when another agent of it holds it
    ):
        """
        Initialize the agent.

        Args:
            llm_manager: DPC's LLMManager instance
            config: Agent configuration
            agent_root: Storage root (defaults to ~/.dpc/agent/)
            firewall: ContextFirewall instance for tool permissions
            provider_alias: Specific LLM provider to use (overrides agent_provider)
            firewall_profile: Permission profile name from privacy_rules.json
            task_queue: The queue of this agent root that another agent object
                already holds (the manager passes the default agent's to a
                per-alias agent). None builds one from the root's file.
        """
        self.config = config or AgentConfig()
        self.agent_root = agent_root or get_agent_root("default")
        # The name the agent posts under; the folder id is not one a group registers.
        self.display_name = _display_name_from(self.agent_root)
        self._firewall = firewall  # Firewall controls tool access
        self._provider_alias = provider_alias  # Store for LLM adapter
        self._firewall_profile = firewall_profile  # Store for tool permission lookups
        self._service = service  # CoreService — used by tools that need firewall access
        # The queue is the second door into a run. It takes the manager's gate,
        # so a scheduled task cannot land in a conversation mid-chat; a bare
        # agent gets its own, which serialises nothing but keeps the code honest.
        self._run_gate = run_gate if run_gate is not None else RunGate()
        # Note: ensure_agent_dirs() is already called by DpcAgentManager, so we don't call it here

        # Initialize components. The adapter writes a usage row per call and
        # cannot know whose calls they are; the folder id is the agent id.
        self.llm = DpcLlmAdapter(
            llm_manager, provider_alias=provider_alias, compute_host=compute_host,
            caller=self.agent_root.name, caller_kind="agent",
        )
        # The agent's own Voice model (config voice_provider_alias), the default of
        # transcribe_audio_file; None = the first Whisper provider. Set per turn by
        # the agent manager.
        self.voice_provider_alias: Optional[str] = None
        self.tools = ToolRegistry(agent_root=self.agent_root)
        self.memory = Memory(agent_root=self.agent_root)
        generate_smart_index(self.agent_root / "knowledge")
        self.memory.cleanup_old_task_results(max_age_days=30)  # TTL cleanup
        self.skill_store = SkillStore(agent_root=self.agent_root)
        self.skill_store.ensure_starter_skills()  # bootstrap for existing agents on first run
        self.skill_reflector = SkillReflector(
            skill_store=self.skill_store,
            llm=self.llm,
            firewall=firewall,
            firewall_profile=firewall_profile,
        )

        # What the user sees: the agent is created either way. get_embedding_provider
        # only builds the object (lazy load), so the cache is checked directly here
        # rather than by waiting for a load that has not been asked for yet; memory
        # search reports the reason (tools/core.py:memory_search) until the
        # download this emits `required` for is confirmed.
        from .memory import DEFAULT_EMBEDDING_MODEL, get_embedding_provider
        from .model_download import is_model_downloaded
        _embedding_kwargs = {
            "local_files_only": True,
        }
        _embedding_model_name = self.config.embedding_model or DEFAULT_EMBEDDING_MODEL
        _embedding_kwargs["model_name"] = _embedding_model_name
        self._embedding_provider = get_embedding_provider(**_embedding_kwargs)
        # Strong references for fire-and-forget tasks started in this constructor:
        # a bare create_task() result is only weakly held by the loop, so it can be
        # GC'd mid-flight, which is how `maybe_emit_required` below used to log
        # "Task exception was never retrieved" instead of anything actionable.
        self._background_tasks: set = set()
        if not is_model_downloaded(_embedding_model_name):
            log.info("Agent memory search disabled: embedding model %s not cached", _embedding_model_name)
            download_service = getattr(self._service, "model_download_service", None)
            if download_service is not None:
                async def _emit_required() -> None:
                    try:
                        await download_service.maybe_emit_required(
                            _embedding_model_name,
                            purpose="Agent memory search (Active Recall, memory_search)",
                            consequence_if_declined="Memory search stays unavailable until downloaded.",
                        )
                    except Exception:
                        log.warning(
                            "maybe_emit_required failed for embedding model %s",
                            _embedding_model_name, exc_info=True,
                        )

                try:
                    task = asyncio.create_task(_emit_required())
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)
                except RuntimeError:
                    pass  # constructed outside an event loop (e.g. a sync test)

        # Task queue for background execution. One queue object per agent root:
        # two would each hold their own list of the one file, and each save
        # would write its own list over the other's (a per-alias agent's task
        # erased, a finished task brought back).
        self.queue = task_queue if task_queue is not None else TaskQueue(self.agent_root)
        self._queue_enabled = self.config.enable_task_queue
        # Set by the agent manager on a per-alias agent: the alias it is cached
        # under. A task scheduled through this agent records it, so the one
        # processor wakes it on the model it was scheduled on.
        self._wake_alias: Optional[str] = None
        # Set by the agent manager on the agent whose processor runs the queue:
        # given a task, the agent object it runs on (None: this one).
        self._task_agent_for: Optional[Callable[[Task], Any]] = None
        # Set by the agent manager: posts a line about a task that did not run
        # (overdue) into the chat it would have answered in.
        self._task_notice_fn: Optional[Callable[[Task, str], Any]] = None

        # Custom task handlers (extensible)
        self._task_handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {}

        # Task type registry (agent-defined task types)
        self._task_type_registry: Dict[str, TaskTypeDefinition] = {}
        self._load_task_type_registry()  # Load persisted task types

        # Event emitter for notifications (per-agent instance with correct storage)
        from .events import AgentEventEmitter
        self.events = AgentEventEmitter(agent_root=self.agent_root, persist_events=True)

        # Budget tracker
        billing_model = BillingModel.SUBSCRIPTION if self.config.billing_model == "subscription" else BillingModel.PAY_PER_USE
        self.budget = HybridBudget(
            provider=provider_alias or "default",
            billing_model=self.config.billing_model,
            budget_usd=self.config.budget_usd or 0.0,
        )

        # Callback set by agent_manager to deliver scheduled task results to Telegram
        self._telegram_send_fn: Optional[Any] = None

        # Hook the agent manager installs so a chat or check_back task run shows
        # the same live activity a chat turn does: called with the reply
        # conversation id, it returns an async context manager that yields the
        # `emit_progress` / `on_stream_chunk` / `stop_event` / `kill_event`
        # keywords for process() and clears the activity line when the run
        # ends. None means the run is silent and cannot be stopped.
        self._task_progress_scope: Optional[Callable[[str], Any]] = None

        # The loop the agent runs on, so a tool's worker thread can post an event
        # onto it (schedule_task has no running loop there).
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None

        # Track last usage for session state access by agent_manager
        self._last_usage: Optional[Dict[str, Any]] = None
        # Track last full context estimate (from build_llm_messages cap_info)
        self._last_cap_info: Optional[Dict[str, Any]] = None
        # What chat_post_file kept in each conversation's last turn, until the agent
        # manager takes it for the answer record (take_posted_attachments). Keyed by
        # conversation: two chats' turns may finish on one agent at once.
        self._posted_attachments: Dict[str, List[Dict[str, Any]]] = {}

        log.info(f"DpcAgent initialized with storage at {self.agent_root}")
        self._log_own_nodes()

    def _memory_settings(self) -> Dict[str, Any]:
        """This agent's own profile `memory` block, read now; {} without one."""
        if getattr(self, "_firewall", None) is None:
            return {}
        try:
            profile = self._firewall.get_agent_profile_settings(getattr(self, "_firewall_profile", None)) or {}
        except Exception:
            return {}
        mem = profile.get("memory")
        return mem if isinstance(mem, dict) else {}

    def _own_nodes(self):
        """This agent's own node group, read now: its profile's value, else the node's
        (`firewall.get_own_node_group`)."""
        from ..firewall import get_own_node_group
        return get_own_node_group(getattr(self, "_firewall", None),
                                  getattr(self, "_firewall_profile", None))

    def _this_node_id(self) -> Optional[str]:
        gm = getattr(getattr(self, "_service", None), "group_manager", None)
        node_id = getattr(gm, "node_id", None) or getattr(
            getattr(getattr(self, "_service", None), "p2p_manager", None), "node_id", None)
        return node_id if isinstance(node_id, str) and node_id else None

    def turn_audience(self, message_source: Optional[str],
                      conversation_id: Optional[str]) -> tuple:
        """(turn class, open layers) of a turn, from its source, its conversation's
        members and this agent's marks, read now (a save applies to the next turn)."""
        group = None
        audience = None
        if message_source == "group" and conversation_id:
            gm = getattr(getattr(self, "_service", None), "group_manager", None)
            try:
                group = gm.get_group(conversation_id) if gm is not None else None
            except Exception:
                group = None
            from .chat_kind import chat_audience
            audience = chat_audience(conversation_id)
        own = self._own_nodes().nodes
        this_node = self._this_node_id()
        cls = turn_class(message_source, group, this_node, own, audience)
        layers = open_layers(cls, layer_audience(self._memory_settings()))
        if cls == OTHER_NODE_TURN and message_source == "group":
            # The node groups of the other nodes in the room narrow the agent's own
            # marks (ADR-049 Decision 3).
            from .chat_kind import room_open_layers
            firewall = getattr(self, "_firewall", None)
            layers = room_open_layers(layers, group, this_node, own, audience,
                                      getattr(firewall, "rules", None) or {},
                                      getattr(firewall, "node_groups", None) or {})
        return cls, layers

    def turn_skill_visibility(self, message_source: Optional[str],
                              conversation_id: Optional[str], cls: str) -> str:
        """Which skills this turn may see (ADR-049 Decision 6): all on the owner's class,
        the ones marked shareable where every other node's node groups allow them, else
        none."""
        from .chat_kind import SKILLS_ALL, SKILLS_NONE, chat_audience, room_skill_visibility
        if cls == OWNER_TURN:
            return SKILLS_ALL
        if message_source != "group" or not conversation_id:
            return SKILLS_NONE
        gm = getattr(getattr(self, "_service", None), "group_manager", None)
        try:
            group = gm.get_group(conversation_id) if gm is not None else None
        except Exception:
            group = None
        own = self._own_nodes().nodes
        firewall = getattr(self, "_firewall", None)
        return room_skill_visibility(cls, group, self._this_node_id(), own,
                                     chat_audience(conversation_id),
                                     getattr(firewall, "rules", None) or {},
                                     getattr(firewall, "node_groups", None) or {})

    def open_groups(self, message_source: Optional[str],
                    conversation_id: Optional[str]) -> frozenset:
        """The groups whose knowledge this turn may read (ADR-056 Decision 4), from this
        node's metadata.json of each group and this agent's include_group_knowledge,
        read now. Asked once per turn; every row filter gets the same answer."""
        include = True
        firewall = getattr(self, "_firewall", None)
        if firewall is not None and hasattr(firewall, "get_include_group_knowledge"):
            try:
                include = firewall.get_include_group_knowledge(
                    getattr(self, "_firewall_profile", None))
            except Exception:
                # Fail closed, like the gate below: one rule for every failure here
                # (Johnny's review). It closes only the owner doors; a group's own
                # turn ignores the flag.
                log.warning("Agent %s: include_group_knowledge not readable; owner turns "
                            "open no group this turn", self.agent_root.name, exc_info=True)
                include = False
        try:
            from .group_knowledge import readable_groups
            return readable_groups(message_source, conversation_id,
                                   this_node_id=self._this_node_id(),
                                   agent_id=self.agent_root.name,
                                   include_group_knowledge=include)
        except Exception:
            log.warning("Agent %s: group knowledge gate failed; no group opens this turn",
                        self.agent_root.name, exc_info=True)
            return frozenset()

    def resolve_asker(self, asker: Optional[Asker], message_source: Optional[str],
                      sender_node_id: Optional[str] = None) -> Asker:
        """The asker of this turn, with `is_owner` decided (ADR-053 Decision 2.2).

        No asker computed: the door decides (`asker_for_source`); a group turn with only a
        node id (an older caller) is a foreign asker of unknown kind on that node, and one
        with nothing is foreign too (D-g). A verified asker on this node or on a node of
        this agent's `own_node_group`, read now, is the owner. A relayed asker keeps its own
        verdict: the chain does not make its origin the owner.

        `is_owner` is recomputed every time and the given flag is never read (Zcode #154): a
        stored asker (a scheduled task's `_asker`) says `is_owner: true` as it was when the
        task was queued, and the own node group may have changed since, or the row may have
        been written by hand. At the owner's own doors (`ui`, `telegram_owner`,
        `external_agent`, D-f) the door is the owner, unless the asker names a node that is
        neither this node nor an own node; when this node's id is not known, a named node
        that is not an own node is foreign too (fail closed, Zcode #176). Everywhere else
        only a verified node that is this node or an own node is the owner.
        """
        if asker is None:
            if message_source == "group":
                asker = Asker(ASKER_UNKNOWN, "", sender_node_id or "", False, False)
            else:
                this_node = self._this_node_id() or ""
                asker = asker_for_source(message_source, node_id=this_node)
        this_node = self._this_node_id()
        own = self._own_nodes().nodes
        on_own_node = bool(asker.node_id) and (asker.node_id == this_node or asker.node_id in own)
        if is_owner_caller(message_source):
            foreign_node = bool(asker.node_id) and not on_own_node
            is_owner = not foreign_node
        else:
            is_owner = bool(asker.verified) and on_own_node
        if is_owner == asker.is_owner and (asker.verified or not is_owner):
            return asker
        return Asker(asker.kind, asker.name, asker.node_id, is_owner,
                     True if is_owner else asker.verified, asker.via)

    def _log_own_nodes(self) -> None:
        """One line: the own node group this agent uses and how each chat group resolves.

        A typo in the group name means no own nodes, silently; this line is the
        only place that says so (Johnny's review, 2026-11-08). The roster it reads
        has no owner (GROUP-ROSTER-HAS-NO-OWNER).
        """
        try:
            name, own, source, why = self._own_nodes()
            this_node = self._this_node_id()
            origin = {"node": " from the node", "profile": " from its profile"}.get(source, "")
            plural = "" if len(own) == 1 else "s"
            uses = (f"own node group '{name}' ({len(own)} node{plural}){origin}" if not why
                    else f"no own nodes ({why}{';' if origin else ''}{origin})")
            gm = getattr(getattr(self, "_service", None), "group_manager", None)
            groups = list(gm.get_all_groups()) if gm is not None else []
            own_groups, other_groups = [], []
            from .chat_kind import chat_audience
            for g in groups:
                audience = chat_audience(g.group_id)
                cls = turn_class("group", g, this_node, own, audience)
                label = f"{g.group_id} ({getattr(g, 'name', '') or '-'}"
                if cls == OWNER_TURN:
                    own_groups.append(label + (": marked private)" if audience == "private" else
                                               ": every member is this node"
                                               + (f" or in '{name}')" if own else ")")))
                else:
                    if getattr(g, "is_discord_bridge", False):
                        reason = "a Discord bridge"
                    elif audience == "shared":
                        reason = "marked shared"
                    elif not g.members:
                        reason = "no members"
                    elif not this_node:
                        reason = "this node's id is unknown"
                    else:
                        outside = sorted(set(g.members) - {this_node} - set(own))
                        reason = f"{len(outside)} member(s) not own, first {outside[0][:16]}"
                    other_groups.append(f"{label}: {reason})")
            log.info("Agent %s layer audience: %s; chat groups resolved as own: %s; not own: %s",
                     self.agent_root.name, uses, ", ".join(own_groups) or "none",
                     ", ".join(other_groups) or "none")
        except Exception:
            log.warning("Agent %s: could not resolve its own node group", self.agent_root.name,
                        exc_info=True)

    def _runtime_billing_model(self) -> Optional[str]:
        """The configured billing word for the runtime block, or None when nothing configured it."""
        return self.config.billing_model if self.config.billing_model_explicit else None

    def _provider_facts(self) -> Dict[str, Any]:
        """Whose engine answers this agent, what kind of model, who pays — for the runtime block."""
        from .provider_facts import provider_facts_for
        try:
            return provider_facts_for(
                self.llm._llm_manager, self._provider_alias,
                compute_host=getattr(self.llm, "_compute_host", "") or "",
                peer_metadata=getattr(self._service, "peer_metadata", None),
            )
        except Exception:
            log.debug("provider facts unavailable", exc_info=True)
            return {}

    def set_provider_alias(self, provider_alias: Optional[str]) -> None:
        """Switch this agent's inference provider at runtime (Main LLM change) without recreating the agent, so the task processor, memory and Telegram bridge stay intact."""
        self._provider_alias = provider_alias
        self.llm.set_provider_alias(provider_alias)

    def set_compute_host(self, compute_host: Optional[str]) -> None:
        """Attach this agent to a remote peer, or detach it, at runtime — the counterpart of `set_provider_alias`, without which a model switch left the running adapter pinned to the previous peer."""
        self.llm.set_compute_host(compute_host)

    def last_serving_provider_alias(self) -> Optional[str]:
        """The provider alias that actually answered this agent's most recent
        `process()` call — from the LLM adapter's own usage-row bookkeeping,
        not `self._provider_alias`, which is the current configuration and may
        have moved on since (a mid-session Main LLM switch, or a reply served
        by a different per-agent provider override). None before any call."""
        return getattr(self.llm, "_last_serving_alias", None)

    def _extended_path_allowed(self, path: str) -> bool:
        """Does read_file's per-path check let this agent read `path` right now?

        The same ToolContext.validate_extended_path read_file reaches, on the live
        firewall, so recall cannot grant what read_file refuses. The global
        extended-read flag stays with its own parameter.
        """
        ctx = ToolContext(agent_root=self.agent_root, firewall=self._firewall)
        ctx._agent = self  # whose profile the firewall is asked about
        try:
            from ..firewall import suppress_extended_path_denial_log

            with suppress_extended_path_denial_log():
                ctx.validate_extended_path(path)
            return True
        except Exception:
            return False

    def take_posted_attachments(self, conversation_id: str, with_copies: bool = False):
        """The attachments chat_post_file kept in this conversation's last turn, handed
        over once: a second call returns []. With `with_copies`, (attachments, the paths
        of the files the turn copied anew), for a caller that removes them should its
        record not be written (chat_files.remove_posted_copies)."""
        copies = self._posted_copies_by_conversation().pop(conversation_id, None) or []
        attachments = self._posted_by_conversation().pop(conversation_id, None) or []
        return (attachments, copies) if with_copies else attachments

    def discard_posted_attachments(self, conversation_id: str) -> int:
        """The last turn in this conversation will have no answer record (it failed, or nobody
        took its attachments): drop its attachments and remove the files it copied anew into
        the chat's files/, which nothing would show or remove otherwise (follow-up 12)."""
        from .tools.chat_files import remove_posted_copies
        self._posted_by_conversation().pop(conversation_id, None)
        return remove_posted_copies(self._posted_copies_by_conversation().pop(conversation_id, None) or [])

    def _posted_copies_by_conversation(self) -> Dict[str, List[str]]:
        """The per-conversation paths of the files the last turn copied anew (made on first use,
        as _posted_by_conversation)."""
        store = self.__dict__.get("_posted_copies")
        if store is None:
            store = self.__dict__.setdefault("_posted_copies", {})
        return store

    def _owner_only_names_for_prompt(self) -> set:
        """The owner_only tool names the capabilities section lists as withheld on a turn that
        is not the owner's. An agent with no registry (built without __init__, as tests build
        it; __init__ always sets one) has none to name: the prompt is built all the same, and
        withholding stays with _get_allowed_tools and ToolRegistry.execute."""
        names = getattr(getattr(self, "tools", None), "owner_only_names", None)
        return set(names()) if callable(names) else set()

    def _previous_answer_notes(self) -> Dict[str, str]:
        """Per conversation, the line the next turn reads about an answer that reported actions
        its turn never performed (loop trace `unbacked_claim`). In memory: a restart drops it.
        The agent manager hands every agent object of one agent the same dict, so the next turn
        reads it on whichever alias it runs; made on first use otherwise (tests build agents
        without __init__)."""
        return self.__dict__.setdefault("_unbacked_claim_notes", {})

    def _unbacked_claim_return_round(self) -> bool:
        """`[dpc_agent] unbacked_claim_return_round` from the service's settings, read per turn;
        True with no settings to read (an agent built without the service)."""
        settings = getattr(getattr(self, "_service", None), "settings", None)
        read = getattr(settings, "get_unbacked_claim_return_round", None)
        if not callable(read):
            return True
        try:
            return bool(read())
        except Exception:
            log.warning("[dpc_agent] unbacked_claim_return_round could not be read; the return "
                        "round stays on", exc_info=True)
            return True

    def _posted_by_conversation(self) -> Dict[str, List[Dict[str, Any]]]:
        """The per-conversation store of posted attachments, made on first use for an
        agent built without __init__ (tests do)."""
        store = self.__dict__.get("_posted_attachments")
        if store is None:
            store = self.__dict__.setdefault("_posted_attachments", {})
        return store

    async def process(
        self,
        message: str,
        conversation_id: str,
        dpc_context: Optional[Dict[str, Any]] = None,
        system_prompt: Optional[str] = None,
        emit_progress: Optional[Callable[[str], None]] = None,
        on_stream_chunk: Optional[Callable[[str, str], None]] = None,
        session_state: Optional[Dict[str, Any]] = None,
        conversation_monitor: Optional[Any] = None,
        # How many check_back wake-ups deep this run already is. Only the task
        # executor sets it; a default of 0 makes an ordinary turn the first.
        check_back_depth: int = 0,
        # Image parameters for vision queries
        image_base64: Optional[str] = None,
        image_mime: str = "image/png",
        image_caption: Optional[str] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        # Unique per-message task ID (distinct from conversation_id)
        task_id: Optional[str] = None,
        # Reply routing: when set, injected into ToolContext so schedule_task
        # can propagate it into task data for automatic result delivery.
        reply_telegram_chat_id: Optional[str] = None,
        # Where the turn came from (see is_owner_caller); None is nobody's.
        message_source: Optional[str] = None,
        # The node that sent a peer's group mention: read only when no `asker` came with
        # it, as a foreign asker of unknown kind on that node (resolve_asker).
        sender_node_id: Optional[str] = None,
        # Who asked (ADR-053): computed where the message was routed and carried here.
        # Decides which calls of a flagged tool go to the owner (ToolContext.asker).
        asker: Optional[Asker] = None,
        chat_context: Optional[Dict[str, Any]] = None,
        stop_event: Optional[asyncio.Event] = None,
        reader_identity: Optional[Dict[str, str]] = None,
        trigger_message_id: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        kill_event: Optional[asyncio.Event] = None,
        on_stream_discard: Optional[Callable[[str], Any]] = None,
    ) -> str:
        """
        Process a user message and return response.

        Args:
            message: User's message text
            conversation_id: Unique ID for this conversation
            dpc_context: Ignored since 2026-09-18 (see build_llm_messages);
                the agent reads context through get_dpc_context
            system_prompt: Optional custom system prompt
            emit_progress: Optional callback for progress updates
            on_stream_chunk: Optional async callback for streaming: await on_stream_chunk(chunk, conversation_id)
            on_stream_discard: Optional async callback: await on_stream_discard(conversation_id) when
                what was streamed so far in this turn is withdrawn (`run_llm_loop`)
            session_state: Optional session state from ConversationMonitor
                          (tokens_used, tokens_limit, usage_percent, etc.)
            conversation_monitor: Optional ConversationMonitor for knowledge extraction
            image_base64: Optional base64-encoded image data for vision queries
            image_mime: MIME type of the image (default: image/png)
            image_caption: Optional caption for the image

        Returns:
            Agent's response text
        """
        # A turn starts with nothing of the last one. These are written at the
        # turn's end, and a turn that raises or is cancelled before it never
        # writes them: the caller would read the previous turn's tokens (added
        # to the daily quota a second time) and its trace (saved on this record).
        self._last_usage = {}
        self._last_trace = {}
        # Nor the last turn's posted files, should nobody have taken them: no record shows
        # them, so the copies go too.
        self.discard_posted_attachments(conversation_id)

        task = {
            "id": conversation_id,
            "type": "chat",
            "text": message,
            # Image fields for context.py:_build_user_content()
            "image_base64": image_base64,
            "image_mime": image_mime,
            "image_caption": image_caption,
            "images": images,
        }
        if chat_context:
            task["chat_context"] = chat_context

        prior_history = None
        full_history: List[Dict[str, Any]] = []
        if conversation_monitor is not None:
            full_history = conversation_monitor.get_message_history()
            prior_history = select_prior_history(full_history, trigger_message_id)

        # The record this turn answers. Group paths name it; the 1:1 path adds the
        # user message to the monitor just before calling us, so it is the last
        # record. Without an id the tail is still sent, only not remembered — the
        # next turn pays one cold prefill instead of failing.
        current_message_id = trigger_message_id
        if not current_message_id and full_history and prior_history is not None:
            last = full_history[-1]
            if last.get("role") == "user" and last.get("id"):
                current_message_id = str(last["id"])
        if current_message_id:
            for _rec in reversed(full_history):
                if str(_rec.get("id") or "") == current_message_id:
                    task["trigger_record"] = {
                        "id": _rec.get("id"),
                        "msg_index": _rec.get("msg_index"),
                        "timestamp": _rec.get("timestamp"),
                        "sender_name": _rec.get("sender_name"),
                        "content": _rec.get("content"),
                        "attachments": _rec.get("attachments"),
                        # The three parts of the marker the stored record
                        # carries, or the current message renders a different
                        # kind and verdict than the same record replayed as
                        # history next turn — a prefix broken on this very
                        # message.
                        "sender_type": _rec.get("sender_type"),
                        "verification": _rec.get("verification"),
                        "author_kind": _rec.get("author_kind"),
                        # What it answers, for the same reason.
                        "reply_to_message_id": _rec.get("reply_to_message_id"),
                    }
                    break
        annotation_store = SentAnnotationStore(self.agent_root)
        sent_annotations = annotation_store.load(conversation_id) if prior_history else None

        # Who this turn is decides which memory layers it may see (ADR-048) and whether
        # an owner_only tool is offered, asked now, for scheduled tasks too: the class is
        # recomputed from the stored source and the conversation's members at run time.
        audience_class, layers_open = self.turn_audience(message_source, conversation_id)
        # Group knowledge is decided by where the turn is, not by its class (ADR-056).
        groups_open = self.open_groups(message_source, conversation_id)
        # Which skills the room may see (ADR-049 Decision 6).
        skills_visible = self.turn_skill_visibility(message_source, conversation_id, audience_class)
        # Who asked decides what the agent may do (ADR-053), a separate axis from the room.
        turn_asker = self.resolve_asker(Asker.from_record(asker), message_source, sender_node_id)
        if not turn_asker.is_owner:
            log.info("Agent %s turn in %s asked by %s (%s, node %s): not the owner; flagged "
                     "tools ask the owner first", self.agent_root.name,
                     conversation_id or message_source or "unnamed source", turn_asker.label(),
                     turn_asker.kind, (turn_asker.node_id or "-")[:20])

        # Get firewall-controlled tool access (needed for both context and tool registry)
        allowed_tools = self._get_allowed_tools(message_source=message_source,
                                                  conversation_id=conversation_id,
                                                  turn_class=audience_class)
        schedule_return_only = self._schedule_task_music_return_only(
            allowed_tools, message_source, conversation_id)

        # Collect firewall metadata for capabilities section (transparency)
        all_tools_map = None
        sandbox_ro = None
        sandbox_rw = None
        extended_read = True
        shared_knowledge = True
        extended_path_allowed = None
        memory_system = True
        active_recall = True
        max_recall = 3
        if self._firewall is not None:
            all_tools_map = self._firewall.get_agent_tools_map(self._firewall_profile)
            sandbox_ro = self._firewall.get_sandbox_read_only_paths(self._firewall_profile)
            sandbox_rw = self._firewall.get_sandbox_read_write_paths(self._firewall_profile)
            # Read the same gates read_file will apply, so a recall hint either offers
            # an address that works or admits it has none. Both layers outside the
            # sandbox are asked, and asked now: a gate revoked since indexing does not
            # remove the row, so nothing else would notice.
            extended_read = self._firewall.get_extended_read_enabled(self._firewall_profile)
            shared_knowledge = self._firewall.can_agent_access_context(
                "knowledge", profile_name=self._firewall_profile)
            # The global flag is one switch; each external path has its own grant.
            extended_path_allowed = self._extended_path_allowed
            # The memory switches, read now from the agent's own profile so a save
            # applies to the next turn. No own profile means the code defaults (off),
            # not the global dpc_agent block.
            mem_cfg = get_memory_config(
                self._firewall.get_agent_profile_settings(self._firewall_profile) or {})
            memory_system = bool(mem_cfg.enabled)
            active_recall = bool(mem_cfg.active_recall)
            max_recall = mem_cfg.max_recall_results
        # No open layer and no open group, no hints; otherwise the closed rows are
        # dropped below (ADR-056: a group with another node opens its own knowledge).
        active_recall = active_recall and (bool(layers_open) or bool(groups_open))
        if audience_class != OWNER_TURN and not layers_open and not groups_open:
            # The reason line, once per turn: recall is skipped and memory_search refuses.
            closed = ", ".join(f"{l}" for l in MEMORY_LAYERS)
            log.info("Agent %s turn in %s (%s): no memory layer is open (%s marked private "
                     "or not shared with this turn); recall skipped",
                     self.agent_root.name, conversation_id or message_source or "unnamed source",
                     audience_class, closed)

        # Read now, taken only when this turn ends with an answer (an empty or failed turn
        # leaves it for the next one).
        _previous_answer_note = self._previous_answer_notes().get(conversation_id)

        # Searched in a worker thread under a bound: the loop keeps serving guests,
        # the gateway and the UI while the queries are encoded.
        recall_results = await recall_off_loop(
            self.agent_root, task, prior_history, session_state, self._embedding_provider,
            memory_system_enabled=memory_system, active_recall_enabled=active_recall,
            visible=_row_predicate(layers_open, groups_open),
        )

        messages, cap_info = build_llm_messages(
            agent_root=self.agent_root,
            memory=self.memory,
            task=task,
            system_prompt=system_prompt,
            dpc_context=dpc_context,
            session_state=session_state,
            conversation_history=prior_history,
            skill_store=self.skill_store,
            allowed_tools=allowed_tools,
            all_tools=all_tools_map,
            sandbox_read_only=sandbox_ro,
            sandbox_read_write=sandbox_rw,
            embedding_provider=self._embedding_provider,
            billing_model=self._runtime_billing_model(),
            provider_facts=self._provider_facts(),
            reader_identity=reader_identity,
            extended_read_enabled=extended_read,
            shared_knowledge_enabled=shared_knowledge,
            sent_annotations=sent_annotations,
            extended_path_allowed=extended_path_allowed,
            memory_system_enabled=memory_system,
            active_recall_enabled=active_recall,
            max_recall_results=max_recall,
            recall_results=recall_results,
            open_layers=layers_open,
            open_groups=groups_open,
            skill_visibility=skills_visible,
            owner_only_withheld=(self._owner_only_names_for_prompt()
                                 if audience_class != OWNER_TURN else None),
            previous_answer_note=_previous_answer_note,
        )

        # Remember the tail exactly as it went out, keyed by the message it went out
        # on; prune ids the history no longer holds while at it. This is what makes
        # the next prompt a pure append of this one (see sent_annotations.py). The
        # morning brief, when this turn carries it, is part of that tail and is replayed
        # with it (ADR-014 amendment, option A 2026-11-11). Such a tail is recorded once
        # the request has been answered (below), so a turn that never got an answer
        # leaves no replayable brief for the next turn's own offer to double.
        _tail = cap_info.get("turn_context") or ""
        _brief_sent = cap_info.get("morning_brief")

        def _record_tail() -> None:
            if current_message_id and _tail:
                try:
                    annotation_store.record(
                        conversation_id, current_message_id, _tail,
                        live_message_ids=[m.get("id") for m in full_history],
                    )
                except Exception:
                    log.warning("sent_annotations: could not record tail for %s", conversation_id,
                                exc_info=True)
            elif _tail:
                log.debug("sent_annotations: no message id for this turn in %s; tail not recorded",
                          conversation_id)

        if not _brief_sent:
            _record_tail()

        # Store cap_info for agent_manager to include in next request's session_state
        self._last_cap_info = cap_info

        # Log context window usage — warn if approaching limit or sections were trimmed
        _estimated = cap_info.get("estimated_tokens_before", 0)
        _ctx_window = (session_state or {}).get("tokens_limit") or 204800
        # One accepted_request from the pre-turn check to the loop's last round (ADR-044, amendment
        # 2026-11-02, the card queue, rule 1): a count that let go sent the loop behind another
        # alias's waiter, two swaps for a token count. A guard's refusal or a Stop ends it too.
        async with card_held_for(local_alias_of(getattr(self, "llm", None)), "accepted_request",
                                 agent_id=self.agent_root.name, conversation_id=conversation_id):
            # On a local engine the prompt is counted by the engine and the window is the one it
            # reports, not chars/4 against the alias number (ADR-033 amendment, 2026-11-11).
            _engine = local_engine_of(getattr(self, "llm", None))
            if _engine is not None and not (stop_event is not None and stop_event.is_set()):
                _on_engine = await self._measure_on_the_engine(
                    _engine, messages, conversation_id, stop_event, kill_event)
                if _on_engine is not None:
                    _estimated, _ctx_window = _on_engine
            _real_last = (session_state or {}).get("tokens_after_last_response") or 0
            if _real_last > _estimated:
                log.debug(
                    "Context estimate raised to last real prompt count: %d → %d tokens",
                    _estimated, _real_last,
                )
                _estimated = _real_last
            _trimmed = cap_info.get("trimmed_sections", [])
            if _trimmed:
                log.warning(
                    "Context trimmed (approaching limit): %s | estimated: %d / %d tokens (%.0f%%)",
                    _trimmed, _estimated, _ctx_window, _estimated / _ctx_window * 100,
                )
            elif _estimated > _ctx_window * 0.8:
                log.warning(
                    "Context window >80%% full: estimated %d / %d tokens (%.0f%%)",
                    _estimated, _ctx_window, _estimated / _ctx_window * 100,
                )
            else:
                log.debug(
                    "Context size: estimated %d / %d tokens (%.0f%%)",
                    _estimated, _ctx_window, _estimated / _ctx_window * 100,
                )

            # Hard block: refuse to call LLM if context window is nearly full.
            # Without this guard the LLM call hangs silently (AGENT-CTX-1).
            _reserve = context_reserve_of(_ctx_window)
            if _ctx_window - _estimated < _reserve:
                _pct = _estimated / _ctx_window * 100
                log.error(
                    "Context window overflow blocked: %d / %d tokens (%.0f%%)",
                    _estimated, _ctx_window, _pct,
                )
                # No model call, so nothing of the previous turn may stand as this
                # one's: its thinking and tool calls would be saved on this record.
                # The refusal is the context guard's, a turn ended by a guard.
                self._last_usage = {}
                self._last_trace = {"turn_end": "guard"}
                return (
                    f"⚠️ Context window full ({_estimated:,} / {_ctx_window:,} tokens, "
                    f"{_pct:.0f}%). End session to continue."
                )

            ctx = ToolContext(
                agent_root=self.agent_root,
                current_task_id=conversation_id,
                current_task_type="chat",
                check_back_depth=check_back_depth,
                tool_whitelist=allowed_tools,
                # schedule_task brought only by a music tool: a return to an own job only.
                schedule_task_music_return_only=schedule_return_only,
                emit_progress_fn=emit_progress or (lambda msg, tool=None, rnd=None, tool_calls=None, speed=None: None),
                firewall=self._firewall,  # For extended sandbox paths
                conversation_monitor=conversation_monitor,  # For knowledge extraction tool
                reply_telegram_chat_id=reply_telegram_chat_id,
                message_source=message_source,
                # Which memory layers this turn may see (ADR-048); the file tools ask it.
                turn_class=audience_class,
                open_layers=layers_open,
                open_groups=groups_open,
                skill_visibility=skills_visible,
                # Who asked (ADR-053): the gate in ToolRegistry.execute reads it.
                asker=turn_asker,
                # Where this run came from, for anything that has to ask a person
                # something (tier-1 shell approval today). The title is whatever the
                # caller already resolved — group chats carry it in chat_context;
                # for the rest the service names the conversation from its id.
                conversation_id=conversation_id,
                conversation_title=(chat_context or {}).get("chat_name") or None,
                skill_store=self.skill_store,  # For execute_skill tool
                dpc_service=self._service,  # For firewall checks
            )
            # Store main event loop so sync tools running in executor threads can schedule
            # async calls back onto it via asyncio.run_coroutine_threadsafe.
            ctx.agent_event_loop = asyncio.get_event_loop()
            self._event_loop = ctx.agent_event_loop
            ctx._agent = self  # Enable schedule_task and other agent-dependent tools
            self.tools.set_context(ctx)

            # Use provided task_id or generate one; never use conversation_id as task identity
            import uuid as _uuid
            import json as _json
            event_task_id = task_id or f"chat-{_uuid.uuid4().hex[:8]}"
            started_at = utc_now_iso()

            # Log task start
            append_jsonl(self.agent_root / "logs" / "events.jsonl", {
                "ts": started_at,
                "type": "task_start",
                "task_id": event_task_id,
                "conversation_id": conversation_id,
                "text_preview": message[:200] if message else "",
            })

            # The brief this prompt carries is consumed when the first request with it has
            # been answered, not when the prompt was built: a pre-flight refusal, a guard, a
            # provider refusal or a Kill before that leaves it for the next turn.
            def _consume_brief() -> None:
                try:
                    _mark_morning_brief_consumed(self.memory, _brief_sent)
                finally:
                    _record_tail()

            # Run LLM loop under the turn's hold, so its holder is busy between rounds too; the
            # loop moves the hold when a switch lands between rounds. A loop that raises leaves
            # no answer record, so the files chat_post_file copied for it are removed.
            try:
                response, usage, trace = await run_llm_loop(
                    messages=messages,
                    tools=self.tools,
                    llm=self.llm,
                    agent_root=self.agent_root,
                    emit_progress=emit_progress or (lambda msg, tool=None, rnd=None, tool_calls=None, speed=None: None),
                    task_id=conversation_id,
                    budget_remaining_usd=None if self.config.billing_model == "subscription" else self.config.budget_usd,
                    max_rounds=self.config.max_rounds,
                    # A config built by hand (tests, older callers) may not carry it.
                    research_limit_rounds=getattr(self.config, "research_limit_rounds",
                                                  DEFAULT_RESEARCH_LIMIT_ROUNDS),
                    on_stream_chunk=on_stream_chunk,
                    conversation_id=conversation_id,
                    stop_event=stop_event,
                    kill_event=kill_event,
                    reasoning_effort=reasoning_effort,
                    # The live strip carries the same pair this guard has just decided
                    # on: the window every round is measured against, and the headroom
                    # below which the next round is refused. Until now those two numbers
                    # existed only in a DEBUG line nobody watching the agent can see.
                    context_window=_ctx_window,
                    context_reserve=_reserve,
                    after_first_answer=_consume_brief if _brief_sent else None,
                    on_stream_discard=on_stream_discard,
                    unbacked_claim_return_round=self._unbacked_claim_return_round(),
                    message_id=current_message_id or "",
                )
            except BaseException:
                from .tools.chat_files import remove_posted_copies
                remove_posted_copies(ctx.posted_new_copies)
                raise

        # Store last usage and trace for session state access by agent_manager
        self._last_usage = usage
        self._last_trace = trace
        # The line about the previous answer is spent once a turn that carried it answers; an
        # answer shown with the unbacked-claim mark leaves one for the next turn.
        _notes = self._previous_answer_notes()
        if (_previous_answer_note and not (trace or {}).get("turn_end")
                and _notes.get(conversation_id) == _previous_answer_note):
            _notes.pop(conversation_id, None)
        _unbacked = (trace or {}).get("unbacked_claim")
        if _unbacked:
            _notes[conversation_id] = unbacked_claim_note(_unbacked)
        # The files chat_post_file kept in this turn ride on its answer record (ADR-051
        # D40, D41): the agent manager takes them for _record_answer.
        if ctx.posted_attachments:
            self._posted_by_conversation()[conversation_id] = list(ctx.posted_attachments)
            self._posted_copies_by_conversation()[conversation_id] = list(ctx.posted_new_copies)

        # Phase 3: Skill Write phase — record outcomes, optionally reflect
        used_skills = self.skill_reflector.record_outcome(trace, usage)
        # No lesson is drawn from a turn that is not the owner's: skills/ holds what every
        # chat may be shown, and such a turn's material is its room's (ADR-049 Decision 6).
        if (used_skills and usage.get("rounds", 0) >= REFLECTION_ROUNDS_THRESHOLD
                and audience_class == OWNER_TURN):
            asyncio.ensure_future(
                self.skill_reflector.reflect_async(
                    skill_name=used_skills[0],
                    task_text=message,
                    llm_trace=trace,
                    usage=usage,
                )
            )

        completed_at = utc_now_iso()

        # A turn that ended in round 1 with no tool call is logged, and warned about when its answer
        # carries test numbers no tool produced; the answer and the loop are left as they are.
        unbacked_test_numbers = note_a_tool_less_turn(
            response, usage, trace, agent_id=self.agent_root.name, conversation_id=conversation_id)

        # Log task completion
        append_jsonl(self.agent_root / "logs" / "events.jsonl", {
            "ts": completed_at,
            "type": "task_complete",
            "task_id": event_task_id,
            "conversation_id": conversation_id,
            "response_preview": response[:200] if response else "",
            "rounds": usage.get("rounds", 0),
            # The task's own price, per currency and null where nobody priced
            # a call (`loop.task_cost_fields`); the ledger rows are the record.
            **task_cost_fields(usage),
            # The same block as the task result, under the same names: this is
            # the series a burn rate is computed from, and it has carried a
            # cost with no decomposition since it was written.
            "tokens": tokens_block(usage),
            "tokens_estimated_total": cap_info.get("estimated_tokens_before", 0),
            "tokens_context_window": _ctx_window,
            "context_trimmed": bool(_trimmed),
        })

        # Persist full task result to task_results/{task_id}.json
        try:
            results_dir = self.agent_root / "task_results"
            results_dir.mkdir(exist_ok=True)
            result_data = {
                "task_id": event_task_id,
                "conversation_id": conversation_id,
                "task_type": "chat",
                "started_at": started_at,
                "completed_at": completed_at,
                "prompt": message[:2000] if message else "",
                "response": response or "",
                "rounds": usage.get("rounds", 0),
                "tool_calls": len((trace or {}).get("tool_calls") or []),
                "unbacked_test_numbers": unbacked_test_numbers,
                **task_cost_fields(usage),
                "tokens": tokens_block(usage),
            }
            (results_dir / f"{event_task_id}.json").write_text(
                _json.dumps(result_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            log.warning("Failed to save task result file: %s", e)

        # Update usage stats (tokens for subscription, cost for pay_per_use)
        self._update_usage_stats(
            cost=usage.get("cost", 0),
            total_tokens=usage.get("total_tokens", 0),
        )

        return response

    async def _measure_on_the_engine(
        self, engine: Any, messages: List[Dict[str, Any]], conversation_id: Optional[str],
        stop_event: Optional[asyncio.Event], kill_event: Optional[asyncio.Event],
    ) -> Optional[tuple]:
        """(prompt tokens, window) for this turn as the local engine behind it says them, or
        None when it cannot be asked (said in the log, and the caller keeps its estimate: the
        first request will report an engine that is really down in its own words).

        Asking starts the child if it is not up, which is what the first request does next;
        so it is asked under the turn's own hold on the card, taken by `process` around this
        check and the loop together, and a Stop ends the wait. The
        window is capped by the agent's own `context_window` when that is lower. The count
        is the messages' text as one request (chat template included); the tool schemas
        that ride with it are not in it, as they were not in the estimate."""
        async def _ask() -> tuple:
            window = int(await engine.engine_context_window())
            tokens = await engine.engine_token_count(text_of_messages(messages), as_prompt=True)
            return tokens, window

        try:
            tokens, window = await _chat_unless_killed(
                _chat_unless_killed(_ask(), stop_event), kill_event)
        except CallKilled:
            return None  # the Stop is read by the loop's first round
        except Exception as e:
            log.warning("Pre-turn check: the local engine could not be asked for the prompt's "
                        "tokens or its window (%s: %s); using the estimate and the alias window",
                        type(e).__name__, e)
            return None
        try:
            explicit = int(load_agent_config(self.agent_root.name).get("context_window") or 0)
        except Exception:
            explicit = 0
        if explicit > 0:
            window = min(window, explicit)
        log.debug("Pre-turn check on the engine: prompt %d tokens, window %d", tokens, window)
        return tokens, window

    def _update_usage_stats(self, cost: float, total_tokens: int) -> None:
        """Write per-task usage stats to state.json.

        Subscription agents track only `tokens_used_total` (rate/concurrency
        limits live in budget.py — dollar fields are meaningless here).
        Pay-per-use agents track `spent_usd` against `budget_usd` so the
        BudgetLimitGuard can enforce a real cap.

        Auto-migrates old subscription state.json files that still carry
        stale `spent_usd` / `budget_usd` (left over from when cost was
        accidentally accumulated as token count).
        """
        state_path = self.agent_root / "state" / "state.json"
        state: Dict[str, Any] = {}

        if state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                log.debug("Failed to read state file", exc_info=True)

        is_subscription = self.config.billing_model == "subscription"

        if is_subscription:
            # Migration: drop legacy spent_usd / budget_usd keys if present.
            if "spent_usd" in state or "budget_usd" in state:
                legacy_spent = state.pop("spent_usd", None)
                state.pop("budget_usd", None)
                log.info(
                    "Migrated subscription state.json: dropped spent_usd=%s, budget_usd",
                    legacy_spent,
                )
            state["tokens_used_total"] = int(state.get("tokens_used_total", 0)) + int(total_tokens)
        else:
            state["spent_usd"] = state.get("spent_usd", 0) + cost
            state["budget_usd"] = self.config.budget_usd

        state["last_updated"] = utc_now_iso()

        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    EXTERNAL_SOURCE_ALLOWED_TOOLS = frozenset({
        "memory_search", "browse_page", "search_web",
        "read_file", "list_my_tools", "knowledge_list",
    })

    def _get_allowed_tools(self, message_source: Optional[str] = None,
                           conversation_id: Optional[str] = None,
                           turn_class: Any = _CLASS_NOT_GIVEN) -> Optional[set]:
        """
        The firewall's tools (_firewall_allowed_tools) less every owner_only tool
        on a turn that is not the owner's, plus schedule_task wherever a music tool
        is left (with_check_back, ADR-051 D49).

        Since ADR-053 no tool is owner_only: the music tools, ComfyUI and chat_post_file
        carry `owner_approval_for_others` and stay offered on every turn; a call asked for
        by someone who is not the owner goes to the owner as a card (ToolRegistry.execute).
        The owner_only filter stays for a tool that may carry the flag later.

        `turn_class` is the class process() computed; not given, it is asked of
        turn_audience. A class that cannot be determined is not the owner's (fail
        closed). No firewall stays None (no gate): ToolRegistry.schemas and
        ToolRegistry.execute apply owner_only by the context's class then.
        """
        if turn_class is _CLASS_NOT_GIVEN:
            try:
                turn_class = self.turn_audience(message_source, conversation_id)[0]
            except Exception:
                log.warning("Agent %s: turn class unknown for %s; owner_only tools withheld",
                            self.agent_root.name, conversation_id or message_source, exc_info=True)
                turn_class = None
        allowed = self._firewall_allowed_tools(message_source, conversation_id)
        if allowed is not None and turn_class != OWNER_TURN:
            owner_only = allowed & self.tools.owner_only_names()
            if owner_only:
                allowed = allowed - owner_only
                log.info("Turn class %r: %d owner_only tool(s) withheld: %s",
                         turn_class, len(owner_only), sorted(owner_only))
        # Wherever a music tool is still allowed, so is schedule_task: check_back is the way
        # back to a job (ADR-051 D49). After the owner_only filter, so a turn that is not the
        # owner's gets no music tool and so no schedule_task from this rule. A schedule_task
        # this rule alone brings is music-return-only (_schedule_task_music_return_only).
        from .tools.music import with_check_back  # ADR-051 D49
        return with_check_back(allowed)

    def _schedule_task_music_return_only(self, allowed_tools: Optional[set],
                                         message_source: Optional[str],
                                         conversation_id: Optional[str]) -> bool:
        """Whether this turn's schedule_task is there only because a music tool is: in
        `allowed_tools` (what _get_allowed_tools gave) and not granted by the firewall
        itself. Such a schedule_task takes only a check_back to the agent's own music job
        that is still queued or running (ADR-051 D49, Zcode #67 P1). No gate (None) is
        not this mode: every tool is allowed then."""
        if allowed_tools is None or "schedule_task" not in allowed_tools:
            return False
        try:
            granted = self._firewall_allowed_tools(message_source, conversation_id)
        except Exception:
            log.warning("Agent %s: firewall grant of schedule_task unknown; music-return-only",
                        self.agent_root.name, exc_info=True)
            return True
        return granted is not None and "schedule_task" not in granted

    def _firewall_allowed_tools(self, message_source: Optional[str],
                                conversation_id: Optional[str]) -> Optional[set]:
        """
        Get set of allowed tools from firewall, restricted by message source
        and conversation context (group vs 1:1).

        A Discord turn gets a read-only whitelist
        intersected with firewall permissions — new tools blocked by default.

        Group chats restrict tools that have `{tool}_group_allowed: false`
        in the agent's firewall profile (default: false for run_shell).
        """
        if self._firewall is None:
            if message_source == "discord":
                log.warning("No firewall configured — external source %s, using read-only fallback", message_source)
                return set(self.EXTERNAL_SOURCE_ALLOWED_TOOLS)
            log.warning("No firewall configured - all tools allowed")
            return None

        if not self._firewall.dpc_agent_enabled:
            log.info("DPC Agent disabled in firewall")
            return set()

        if self._firewall_profile:
            allowed = self._firewall.get_allowed_agent_tools_for_profile(self._firewall_profile)
            log.debug(f"Firewall allowed tools (profile={self._firewall_profile}): {len(allowed)} tools")
        else:
            allowed = self._firewall.get_allowed_agent_tools()
            log.debug(f"Firewall allowed tools (global): {len(allowed)} tools")

        if message_source == "discord":
            allowed = allowed & self.EXTERNAL_SOURCE_ALLOWED_TOOLS
            log.info("Source %s: restricted to %d read-only tools", message_source, len(allowed))

        is_group = conversation_id and conversation_id.startswith("group-")
        if is_group:
            group_restricted = set()
            for tool_name in allowed:
                # Unset means "not allowed in groups" for run_shell only; every
                # other tool keeps its permission until the setting says no.
                group_allowed = self._firewall.get_tool_setting(
                    tool_name, "group_allowed",
                    profile_name=self._firewall_profile,
                    default=(tool_name != "run_shell"),
                )
                if not group_allowed:
                    group_restricted.add(tool_name)
            if group_restricted:
                allowed = allowed - group_restricted
                log.info("Group context: restricted %d tools: %s", len(group_restricted), group_restricted)

        return allowed

    def get_memory(self) -> Memory:
        """Get the memory instance for direct access."""
        return self.memory

    def get_tools(self) -> ToolRegistry:
        """Get the tool registry for direct access."""
        return self.tools

    def reset_memory(self) -> None:
        """Reset memory to defaults (clear scratchpad, identity)."""
        self.memory.save_scratchpad(self.memory._default_scratchpad())
        self.memory.save_identity(self.memory._default_identity())
        log.info("Agent memory reset to defaults")

    def archive_old_task_results(self, max_age_hours: int = 24) -> int:
        """Archive task_results older than max_age_hours into daily JSONL files.

        Moves individual JSON files from task_results/ into
        task_results/archive/YYYY-MM-DD.jsonl (one JSON object per line).
        Returns number of files archived.
        """
        import json as _json
        from datetime import datetime, timezone, timedelta

        results_dir = self.agent_root / "task_results"
        if not results_dir.exists():
            return 0

        archive_dir = results_dir / "archive"
        archive_dir.mkdir(exist_ok=True)

        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        archived = 0

        for f in sorted(results_dir.glob("*.json")):
            try:
                data = _json.loads(f.read_text(encoding="utf-8"))
                completed = data.get("completed_at") or data.get("started_at", "")
                if not completed:
                    continue
                ts = datetime.fromisoformat(completed.replace("Z", "+00:00"))
                if ts >= cutoff:
                    continue

                # Append to daily archive file
                day_str = ts.strftime("%Y-%m-%d")
                archive_file = archive_dir / f"{day_str}.jsonl"
                with open(archive_file, "a", encoding="utf-8") as af:
                    af.write(_json.dumps(data, ensure_ascii=False) + "\n")

                f.unlink()
                archived += 1
            except Exception as e:
                log.debug("Skipping task result %s: %s", f.name, e)

        if archived:
            log.info("Archived %d old task results (>%dh)", archived, max_age_hours)
        return archived

    # -------------------------------------------------------------------------
    # Task Queue Methods
    # -------------------------------------------------------------------------

    async def start_task_processor(self) -> None:
        """Start background task processor."""
        if not self._queue_enabled:
            log.debug("Task queue not enabled")
            return

        self._event_loop = asyncio.get_running_loop()

        # Archive old task results on startup
        try:
            self.archive_old_task_results(max_age_hours=24)
        except Exception as e:
            log.warning("Task result archival failed: %s", e)

        # Set callbacks
        async def on_task_start(task: Task) -> None:
            await self.events.emit(EventType.TASK_STARTED, {
                "task_id": task.id,
                "task_type": task.task_type,
            })

        def keep_result(task: Task) -> None:
            """The record the board reads (scheduled tasks use task.id directly as task_id)."""
            try:
                import json as _json
                results_dir = self.agent_root / "task_results"
                results_dir.mkdir(exist_ok=True)
                result_data = {
                    "task_id": task.id,
                    "task_type": task.task_type,
                    "started_at": getattr(task, "started_at", None),
                    "completed_at": utc_now_iso(),
                    # In the words it was given, not as the dict that carries them
                    "prompt": (queued_text(task.data) or str(task.data or ""))[:2000],
                    "response": task.result or "",
                    **({"status": "failed", "error": task.error or ""} if task.status != "completed" else {}),
                    "rounds": 0,
                    # Not measured here: this record holds no price, not a zero one,
                    # under the same keys a measured task's record carries.
                    **unmeasured_task_cost(),
                }
                (results_dir / f"{task.id}.json").write_text(
                    _json.dumps(result_data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as e:
                log.warning("Failed to save scheduled task result: %s", e)

        async def on_task_complete(task: Task) -> None:
            await self.events.emit(EventType.TASK_COMPLETED, {
                "task_id": task.id,
                "task_type": task.task_type,
                "result": task.result[:500] if task.result else None,
            })
            keep_result(task)

        async def on_task_failed(task: Task) -> None:
            await self.events.emit(EventType.TASK_FAILED, {
                "task_id": task.id,
                "task_type": task.task_type,
                "error": task.error[:500] if task.error else None,
            })
            keep_result(task)

        async def on_task_skipped(task: Task) -> None:
            await on_task_failed(task)
            await DpcAgent._post_overdue_notice(self, task)

        self.queue.set_callbacks(
            on_task_start=on_task_start,
            on_task_complete=on_task_complete,
            on_task_failed=on_task_failed,
            on_task_skipped=on_task_skipped,
        )

        await self.queue.start_processor(lambda task: DpcAgent._execute_queued_task(self, task))
        log.info("Task processor started")

    async def _execute_queued_task(self, task: Task) -> str:
        """The processor's executor: run `task` on the agent object it was
        scheduled through (a per-alias agent, picked by the manager's hook), or
        on this one."""
        route = getattr(self, "_task_agent_for", None)
        agent = None
        if route is not None:
            try:
                agent = route(task)
            except Exception as e:
                log.warning("Task %s: no agent found for it (%s); it runs on the default agent",
                            task.id, e)
        return await (agent or self)._execute_task(task)

    async def _post_overdue_notice(self, task: Task) -> None:
        """Say in the task's chat that it was skipped as overdue, so the agent and
        the person both see it rather than a silent gap."""
        late_min = int(TaskQueue.overdue_seconds(task) // 60)
        when = task.scheduled_at or ""
        try:
            from datetime import datetime, timezone
            at = datetime.fromisoformat(when.replace("Z", "+00:00"))
            at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
            fmt = "%H:%M" if at.date() == datetime.now(timezone.utc).date() else "%Y-%m-%d %H:%M"
            when = at.strftime(fmt) + " UTC"
        except Exception:
            pass
        line = (f"A {task.task_type} scheduled for {when} was skipped: "
                f"it was {late_min} min overdue.")
        # A reminder is the person's own text, so the chat sees which one did not come
        # (Zcode #143); its first line, bounded. Other types carry the agent's own words.
        if task.task_type == "reminder":
            data = getattr(task, "data", None) or {}
            text = str(data.get("text") or data.get("message") or "").strip()
            first = text.splitlines()[0].strip() if text else ""
            if first:
                if len(first) > OVERDUE_REMINDER_TEXT_LIMIT:
                    first = first[:OVERDUE_REMINDER_TEXT_LIMIT - 1].rstrip() + "…"
                line += f" It said: «{first}»"
        notice_fn = getattr(self, "_task_notice_fn", None)
        if notice_fn is None:
            log.warning("Task %s skipped as overdue and no chat to say so in: %s", task.id, line)
            return
        try:
            await notice_fn(task, line)
        except Exception as e:
            log.warning("Task %s: overdue notice not posted: %s", task.id, e)

    def stop_task_processor(self) -> None:
        """Stop background task processor."""
        self.queue.stop_processor()
        log.info("Task processor stopped")

    def register_task_handler(
        self,
        task_type: str,
        handler: Callable[[Dict[str, Any]], Any],
    ) -> None:
        """
        Register a custom task handler.

        Args:
            task_type: Task type name (e.g., "weather_forecast")
            handler: Async or sync function that takes task data dict and returns result

        Example:
            async def handle_weather(data):
                location = data.get("location")
                return f"Weather for {location}: Sunny"

            agent.register_task_handler("weather_forecast", handle_weather)
        """
        self._task_handlers[task_type] = handler
        log.info(f"Registered task handler for type: {task_type}")

    def unregister_task_handler(self, task_type: str) -> bool:
        """
        Unregister a custom task handler.

        Args:
            task_type: Task type to unregister

        Returns:
            True if handler was removed, False if not found
        """
        if task_type in self._task_handlers:
            del self._task_handlers[task_type]
            log.info(f"Unregistered task handler for type: {task_type}")
            return True
        return False

    # -----------------------------------------------------------------------
    # Task Type Registry Methods
    # -----------------------------------------------------------------------

    def _load_task_type_registry(self) -> None:
        """Load task type registry from disk."""
        registry_path = self.agent_root / "state" / "task_types.json"
        if registry_path.exists():
            try:
                with open(registry_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for task_type, definition_data in data.get("task_types", {}).items():
                    self._task_type_registry[task_type] = TaskTypeDefinition.from_dict(definition_data)
                log.info(f"Loaded {len(self._task_type_registry)} task types from registry")
            except Exception as e:
                log.warning(f"Failed to load task type registry: {e}")

    def _save_task_type_registry(self) -> None:
        """Save task type registry to disk."""
        registry_path = self.agent_root / "state" / "task_types.json"
        try:
            data = {
                "task_types": {
                    tt: definition.to_dict()
                    for tt, definition in self._task_type_registry.items()
                },
                "updated_at": utc_now_iso(),
            }
            registry_path.parent.mkdir(parents=True, exist_ok=True)
            with open(registry_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            log.debug(f"Saved {len(self._task_type_registry)} task types to registry")
        except Exception as e:
            log.error(f"Failed to save task type registry: {e}")

    def register_task_type(
        self,
        task_type: str,
        description: str,
        execution_prompt: str,
        input_schema: Optional[Dict[str, Any]] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
    ) -> TaskTypeDefinition:
        """
        Register a custom task type with execution instructions.

        When a task of this type executes, the agent will follow the
        execution_prompt with task.data variables substituted.

        Args:
            task_type: Unique identifier (e.g., "weather_report")
            description: What this task type does
            execution_prompt: Instructions for the agent to follow. Use {variable}
                             placeholders that will be filled from task.data
            input_schema: JSON schema for validating task.data (optional)
            examples: Example task.data payloads (optional)

        Returns:
            The created TaskTypeDefinition

        Example:
            agent.register_task_type(
                task_type="weather_report",
                description="Fetch weather for a location",
                execution_prompt="Fetch current weather for {location} and summarize it.",
                input_schema={"type": "object", "properties": {"location": {"type": "string"}}},
            )
        """
        definition = TaskTypeDefinition(
            task_type=task_type,
            description=description,
            execution_prompt=execution_prompt,
            input_schema=input_schema or {},
            examples=examples or [],
        )

        # Store in registry
        self._task_type_registry[task_type] = definition

        # Auto-register a handler that runs the agent with the formatted prompt
        self._task_handlers[task_type] = self._create_task_type_handler(definition)

        # Persist to disk
        self._save_task_type_registry()

        log.info(f"Registered task type: {task_type}")
        return definition

    def unregister_task_type(self, task_type: str) -> bool:
        """
        Unregister a custom task type.

        Args:
            task_type: Task type to unregister

        Returns:
            True if type was removed, False if not found
        """
        if task_type in self._task_type_registry:
            del self._task_type_registry[task_type]
            # Also remove the auto-registered handler
            if task_type in self._task_handlers:
                del self._task_handlers[task_type]
            self._save_task_type_registry()
            log.info(f"Unregistered task type: {task_type}")
            return True
        return False

    def get_task_type(self, task_type: str) -> Optional[TaskTypeDefinition]:
        """
        Get a task type definition.

        Args:
            task_type: Task type name

        Returns:
            TaskTypeDefinition if found, None otherwise
        """
        # Check custom registry first
        if task_type in self._task_type_registry:
            return self._task_type_registry[task_type]
        # Then check built-in types
        if task_type in BUILTIN_TASK_TYPES:
            return BUILTIN_TASK_TYPES[task_type]
        return None

    def list_task_types(self) -> Dict[str, TaskTypeDefinition]:
        """
        List all registered task types (custom + built-in).

        Returns:
            Dictionary of task_type -> TaskTypeDefinition
        """
        result = dict(BUILTIN_TASK_TYPES)
        result.update(self._task_type_registry)
        return result

    def _create_task_type_handler(
        self, definition: TaskTypeDefinition
    ) -> Callable[[Dict[str, Any]], Any]:
        """
        Create a handler function for a task type definition.

        The handler formats the execution_prompt with task data and
        runs the agent with that prompt.

        Args:
            definition: TaskTypeDefinition with execution instructions

        Returns:
            Async handler function
        """
        agent = self  # Capture reference

        async def handler(task_data: Dict[str, Any]) -> str:
            # Format the prompt with task data
            prompt = definition.format_prompt(task_data)

            # Run the agent with the formatted prompt, as the turn that scheduled it
            result = await agent.process(
                message=prompt,
                conversation_id=f"task-{definition.task_type}",
                message_source=task_data.get("_message_source"),
                asker=task_data.get("_asker"),  # ADR-053 2.9; absent fails closed (D-g)
            )
            return result

        return handler

    def _convert_task_data_to_prompt(self, task_data: Dict[str, Any]) -> str:
        """
        Convert structured task data to a readable prompt.

        This handles cases where an agent schedules a 'chat' task with
        structured data instead of plain text. The structured data is
        converted to a clear instruction for the agent to follow.

        Args:
            task_data: Structured task data dictionary

        Returns:
            A readable prompt string
        """
        # If task_data has a 'type' field, use it to construct a clear instruction
        task_type = task_data.get("type", "")
        action = task_data.get("action", "")

        if task_type == "weather_request" or "weather" in task_type.lower():
            location = task_data.get("location", "unknown location")
            return f"Execute the scheduled task: Fetch current weather for {location} and provide a summary. If Telegram bridge is available, send the result to the user."

        elif task_type == "reminder":
            message = task_data.get("message", "")
            return f"Execute the scheduled task: Remind the user: {message}"

        elif action:
            # Generic action-based prompt
            return f"Execute the scheduled task: {action}. Task data: {json.dumps(task_data, ensure_ascii=False)}"

        elif task_type:
            # Generic type-based prompt
            return f"Execute the scheduled task of type '{task_type}'. Task data: {json.dumps(task_data, ensure_ascii=False)}"

        else:
            # Fallback: convert entire dict to readable prompt
            return f"Execute the following scheduled task: {json.dumps(task_data, ensure_ascii=False)}"

    async def _execute_task(self, task: Task) -> str:
        """Execute a queued task, one run at a time for this agent.

        This is the second door into a run. A check_back deliberately replies
        into the conversation it came from, so without the gate a scheduled task
        lands its turn in the middle of a live chat. The task registers at the
        gate under the chat it will answer in.
        """
        data = getattr(task, "data", None) or {}
        conversation_id = data.get("_reply_conversation_id") or getattr(task, "id", None)
        entry = {
            "conversation_id": conversation_id,
            "conversation_title": turn_title(getattr(self, "_service", None), conversation_id),
        }
        async with hold_run_gate(self._run_gate, entry):
            scope = getattr(self, "_task_progress_scope", None)
            if scope is None or task.task_type not in ("chat", "check_back"):
                return await self._execute_task_guarded(task)
            if task.task_type in self._task_handlers:  # a custom handler owns the type
                return await self._execute_task_guarded(task)
            # The run shows its activity in the chat it answers in, from the
            # model's first round to the post, and clears it however it ends.
            # A run with a chat to answer in hands the scope its prompt and its
            # answer, which a 1:1 chat records as a chat run's.
            run: Dict[str, Any] = {}
            if data.get("_reply_conversation_id"):
                prompt = data.get("text") or self._convert_task_data_to_prompt(data)
                run = {
                    "prompt": prompt,
                    "task_type": task.task_type,
                    "task_id": task.id,
                    "message_source": data.get("_message_source"),
                    "reply_telegram_chat_id": data.get("_reply_telegram_chat_id"),
                    "asker": data.get("_asker"),
                    "agent": self,  # whose trace the record reads: a per-alias agent's own
                }
            async with scope(conversation_id, run) as live:
                run["answer"] = await self._execute_task_guarded(task, live)
                return run["answer"]

    async def _execute_task_guarded(
        self, task: Task, live: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Execute a queued task.

        Args:
            task: The task to execute
            live: Keywords for process() that carry the run's progress and
                streamed text to the UI and its Stop and Kill events (from
                `_task_progress_scope`); None for a silent run

        Returns:
            Task result string
        """
        self._last_trace = {}
        result, post_text = await DpcAgent._run_task(self, task, live or {})
        return await DpcAgent._publish_task_answer_to_group(self, task, result, post_text)

    async def _publish_task_answer_to_group(
        self, task: Task, result: str, post_text: Optional[str],
    ) -> str:
        """Post a task's answer into the group it was scheduled from, once.

        process() returns the text and does not publish it; in a group nothing
        else does. `post_text` is None for a run with nothing to say. Returns
        the task outcome: `result`, prefixed with a note when the group refused
        the post (a refusal is a returned dict, not an exception) or no longer
        exists (the service returns None).
        """
        group_id = (getattr(task, "data", None) or {}).get("_reply_conversation_id") or ""
        if not post_text or not isinstance(group_id, str) or not group_id.startswith("group-"):
            return result
        service = getattr(self, "_service", None)
        if service is None:
            log.warning("%s task %s finished for %s with no service to publish through",
                        task.task_type, task.id, group_id)
            return result
        sender = getattr(self, "display_name", None) or self.agent_root.name
        turn_end = (getattr(self, "_last_trace", None) or {}).get("turn_end")
        unbacked_claim = (getattr(self, "_last_trace", None) or {}).get("unbacked_claim")
        try:
            # The task's asker goes with the post: an own agent it wakes inherits it (Q2). A
            # row stored before the asker was (D-g): its door's, or foreign for a group.
            data = getattr(task, "data", None) or {}
            relay = Asker.from_record(data.get("_asker"))
            if relay is None:
                source = data.get("_message_source")
                relay = (asker_for_source(source) if source not in (None, "group")
                         else Asker(ASKER_UNKNOWN))
            posted = await service.send_group_agent_message(
                group_id=group_id,
                agent_name=sender,
                text=post_text,
                **({"turn_end": turn_end} if turn_end else {}),
                **({"unbacked_claim": unbacked_claim} if unbacked_claim else {}),
                asker=relay,
            )
        except Exception as e:
            log.warning("Failed to publish %s result to %s: %s", task.task_type, group_id, e)
            return result
        reason = None
        if isinstance(posted, dict) and posted.get("status") == "error":
            reason = posted.get("message") or "refused"
        elif posted is None:
            # The group is gone: the service returns None, not a refusal dict.
            reason = "the group was not found"
        if reason is not None:
            log.warning("%s task %s: post to %s as %r refused: %s",
                        task.task_type, task.id, group_id, sender, reason)
            return f"[not posted to {group_id}: {reason}]\n{result}"
        return result

    async def _run_task(
        self, task: Task, live: Dict[str, Any],
    ) -> "tuple[str, Optional[str]]":
        """Run one task; returns (outcome, text to post into its group or None)."""
        # Check custom handlers first
        if task.task_type in self._task_handlers:
            handler = self._task_handlers[task.task_type]
            try:
                import asyncio
                result = handler(task.data)
                # Support both sync and async handlers
                if asyncio.iscoroutine(result):
                    result = await result
                return str(result), str(result)
            except Exception as e:
                log.error(f"Task handler error for {task.task_type}: {e}")
                return f"Handler error: {e}", None

        # Built-in task types
        if task.task_type == "chat":
            # Get text from task data, or convert structured data to a prompt
            text = task.data.get("text", "")
            if not text:
                # If no 'text' field, convert structured data to a readable prompt
                # This handles cases where agent passes structured data to chat task
                text = self._convert_task_data_to_prompt(task.data)

            # Use the originating conversation_id so streaming progress and the
            # final history update appear in the correct chat (not a dead task.id).
            reply_conversation_id = task.data.get("_reply_conversation_id") or task.id
            reply_telegram_chat_id = task.data.get("_reply_telegram_chat_id")

            # The source of the turn that scheduled it; a row without one runs as nobody.
            result = await self.process(
                text,
                conversation_id=reply_conversation_id,
                reply_telegram_chat_id=reply_telegram_chat_id,
                message_source=task.data.get("_message_source"),
                # Who asked for the turn that scheduled it (ADR-053 2.9; D-g for old rows).
                asker=task.data.get("_asker"),
                **live,
            )

            # Deliver result back to Telegram if the task originated from there
            if reply_telegram_chat_id:
                send_fn = getattr(self, "_telegram_send_fn", None)
                if send_fn:
                    try:
                        await send_fn(reply_telegram_chat_id, result)
                    except Exception as e:
                        log.warning("Failed to deliver task result to Telegram: %s", e)

            return result, result
        elif task.task_type == "check_back":
            # A deferred wake-up: unlike `reminder` this runs the model, so the
            # agent can actually look at what it came back for. The depth rides
            # on the task record — the tool reads it off the context and refuses
            # past the cap, which is why the model is never asked for it.
            text = task.data.get("text") or self._convert_task_data_to_prompt(task.data)
            reply_conversation_id = task.data.get("_reply_conversation_id") or task.id
            depth = int(task.data.get("_check_back_depth") or 0)

            result = await self.process(
                text,
                conversation_id=reply_conversation_id,
                reply_telegram_chat_id=task.data.get("_reply_telegram_chat_id"),
                check_back_depth=depth,
                message_source=task.data.get("_message_source"),
                # Who asked for the turn that scheduled it (ADR-053 2.9; D-g for old rows).
                asker=task.data.get("_asker"),
                **live,
            )

            reply_telegram_chat_id = task.data.get("_reply_telegram_chat_id")
            if reply_telegram_chat_id:
                send_fn = getattr(self, "_telegram_send_fn", None)
                if send_fn:
                    try:
                        await send_fn(reply_telegram_chat_id, result)
                    except Exception as e:
                        log.warning("Failed to deliver check_back result to Telegram: %s", e)
            return result, result
        elif task.task_type == "reminder":
            # Deliver reminder message directly — no LLM call to prevent scheduling loops
            message = task.data.get("message", task.data.get("text", ""))
            if not message:
                return "Reminder task has no message", None

            reply_telegram_chat_id = task.data.get("_reply_telegram_chat_id")
            formatted = f"⏰ Reminder: {message}"

            # Send to Telegram chat if available
            if reply_telegram_chat_id:
                send_fn = getattr(self, "_telegram_send_fn", None)
                if send_fn:
                    try:
                        await send_fn(reply_telegram_chat_id, formatted)
                    except Exception as e:
                        log.warning("Failed to deliver reminder to Telegram: %s", e)

            # Also broadcast via event system (e.g. DPC UI notifications)
            try:
                from .events import emit_agent_message
                await emit_agent_message(formatted, priority="high", agent_id=self.agent_root.name)
            except Exception as e:
                log.warning("Failed to emit reminder event: %s", e)

            log.info("Reminder delivered for task %s: %s", task.id, message[:80])
            return f"Reminder sent: {message}", formatted
        elif task.task_type == "review":
            # Run code review
            review = await self._execute_review(task.data)
            has_target = bool(task.data.get("target", task.data.get("text", "")))
            return review, (review if has_target else None)
        else:
            return (
                f"Unknown task type: {task.task_type}. Register a handler with "
                f"register_task_handler('{task.task_type}', handler)"
            ), None

    async def _execute_review(self, data: Dict[str, Any]) -> str:
        """Execute a code review task — LLM produces the review in its response."""
        target = data.get("target", data.get("text", ""))
        focus = data.get("focus", "")
        reply_conversation_id = data.get("_reply_conversation_id") or "review_task"
        reply_telegram_chat_id = data.get("_reply_telegram_chat_id")

        if not target:
            return "Review task requires a 'target' field (file path, code snippet, or description)"

        focus_clause = f" Focus on: {focus}." if focus else ""
        prompt = (
            f"Please review the following:{focus_clause}\n\n"
            f"{target}\n\n"
            f"Provide a thorough review covering correctness, quality, edge cases, "
            f"and any improvements."
        )

        result = await self.process(
            prompt,
            conversation_id=reply_conversation_id,
            message_source=data.get("_message_source"),
            asker=data.get("_asker"),  # ADR-053 2.9; absent fails closed (D-g)
        )

        if reply_telegram_chat_id:
            send_fn = getattr(self, "_telegram_send_fn", None)
            if send_fn:
                try:
                    await send_fn(reply_telegram_chat_id, result)
                except Exception as e:
                    log.warning("Failed to deliver review result to Telegram: %s", e)

        return result

    def schedule_task(
        self,
        task_type: str,
        data: Dict[str, Any],
        priority: TaskPriority = TaskPriority.NORMAL,
        delay_seconds: int = 0,
    ) -> Task:
        """
        Schedule a task for execution.

        Args:
            task_type: Type of task ('chat', 'improvement', 'review')
            data: Task payload
            priority: Task priority
            delay_seconds: Delay before execution

        Returns:
            Scheduled task
        """
        from datetime import datetime, timedelta, timezone

        # A queue no processor runs would take the task and never run it (chat #114). The
        # schedule_task tool refuses before its card; this refuses every other caller too,
        # the Task Board among them (Zcode #143). A stand-in queue with no is_running is
        # not judged.
        is_running = getattr(self.queue, "is_running", None)
        if callable(is_running) and not is_running():
            raise RuntimeError(NO_TASK_PROCESSOR_ERROR)

        scheduled_at = None
        if delay_seconds > 0:
            scheduled_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)

        # The alias the task wakes on is this agent's, never the payload's.
        data = dict(data or {})
        data.pop("_provider_alias", None)
        wake_alias = getattr(self, "_wake_alias", None)
        if wake_alias:
            data["_provider_alias"] = wake_alias

        task = self.queue.schedule(
            task_type=task_type,
            data=data,
            priority=priority,
            scheduled_at=scheduled_at,
        )

        # Emit event (only if there's a running event loop)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.events.emit(EventType.TASK_SCHEDULED, {
                "task_id": task.id,
                "task_type": task_type,
                "priority": priority.name,
                "delay_seconds": delay_seconds,
            }))
        except RuntimeError:
            # Called from a tool's worker thread: no loop runs here, but the
            # agent's own does. Post the event onto it; with no loop known
            # (a sync caller before the agent ever ran) there is nothing to do.
            agent_loop = getattr(self, "_event_loop", None)
            if agent_loop is not None and agent_loop.is_running():
                asyncio.run_coroutine_threadsafe(self.events.emit(EventType.TASK_SCHEDULED, {
                    "task_id": task.id,
                    "task_type": task_type,
                    "priority": priority.name,
                    "delay_seconds": delay_seconds,
                }), agent_loop)
            else:
                log.debug(f"Task {task.id} scheduled (no event loop for emission)")

        return task

    def get_status(self) -> Dict[str, Any]:
        """Get agent status info."""
        state_path = self.agent_root / "state" / "state.json"
        state = {}
        if state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        status: Dict[str, Any] = {
            "agent_root": str(self.agent_root),
            "billing_model": self.config.billing_model,
            "max_rounds": self.config.max_rounds,
            "tools_available": self.tools.available_tools(),
            "memory_files": {
                "scratchpad": self.memory.scratchpad_path().exists(),
                "identity": self.memory.identity_path().exists(),
                "dialogue_summary": self.memory.dialogue_summary_path().exists(),
            },
            "task_queue": {
                "enabled": self._queue_enabled,
                "running": self.queue.is_running(),
                "stats": self.queue.get_stats(),
            },
        }
        if self.config.billing_model == "subscription":
            status["tokens_used_total"] = int(state.get("tokens_used_total", 0))
        else:
            budget = float(self.config.budget_usd or 0.0)
            spent = float(state.get("spent_usd", 0))
            status["budget_usd"] = budget
            status["spent_usd"] = spent
            status["remaining_usd"] = max(0.0, budget - spent)
        return status
