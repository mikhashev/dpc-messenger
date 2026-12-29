# dpc-client/core/dpc_client_core/agent_service.py
"""
AgentService — DPC Agent lifecycle management (Phase 1d of grand refactor).

Extracted from CoreService. Owns:
- Agent CRUD: create, list, get, update, delete
- Agent task board: get_tasks, get_task_result, schedule_task, cancel_task
- Agent learning progress
- Agent permission profiles
- Token limit resolution

Stays in CoreService (too coupled to inference stack):
- _execute_agent_query
- execute_ai_query
- _agent_auto_revise_proposal (knowledge consensus integration)
"""

import asyncio
import gc
import json
import logging
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)


def _agent_research_limit(config: Dict[str, Any]) -> int:
    """The agent's ResearchLimitGuard limit as its next turn will use it (loop.research_limit_rounds)."""
    from dpc_client_core.dpc_agent.loop import research_limit_rounds
    return research_limit_rounds(config)


# The provider types service.transcribe_audio can transcribe with.
VOICE_PROVIDER_TYPES = ("local_whisper", "openai", "openai_compatible")


def _name_refusal(name):
    """Why this display name cannot be used, or "" if it can.

    A name is how a mention reaches the agent, and mention routing stops at the
    first non-word character — so `Fifth Agent` answers to `@Fifth`, alongside
    anything else whose name starts that way.
    """
    from .service import MENTIONABLE_NAME_RE
    n = (name or "").strip()
    if not n:
        return "An agent needs a name."
    if not MENTIONABLE_NAME_RE.fullmatch(n):
        reachable = MENTIONABLE_NAME_RE.match(n)
        return (
            f"«{n}» cannot be addressed whole: a mention is parsed up to the first "
            f"character outside letters, digits and underscore, so this agent would "
            f"answer to «@{reachable.group(0) if reachable else ''}» and share it with "
            f"anything else starting the same way. Use letters, digits and underscore."
        )
    return ""



def local_voice_alias_refusal(service: Any, voice_alias: Optional[str]) -> Optional[str]:
    """Why a per-agent Voice alias cannot be saved; None when it can.

    The voice is transcribed on this node, so it must be a local provider that
    transcribes. '' and None pass. A module function, not a method: test services
    borrow save_agent_model_config onto plain namespaces that carry no helpers.
    """
    providers = getattr(getattr(service, "llm_manager", None), "providers", None) or {}
    if voice_alias:
        provider = providers.get(voice_alias)
        if provider is None:
            return f"Voice model '{voice_alias}' is not a provider on this node."
        kind = (getattr(provider, "config", None) or {}).get("type", "")
        if kind not in VOICE_PROVIDER_TYPES:
            return f"Voice model '{voice_alias}' does not transcribe (type '{kind}')."
    return None

class AgentService:
    """DPC Agent lifecycle management."""

    def __init__(
        self,
        llm_manager,
        local_api,
        firewall,
        peer_metadata: Dict,
        own_addresses_getter=None,
    ):
        self._own_addresses_getter = own_addresses_getter
        self.llm_manager = llm_manager
        self.local_api = local_api
        self.firewall = firewall
        self.peer_metadata = peer_metadata
        self._turn_broadcasts: set = set()
        from .dpc_agent.run_gate import set_turn_listener
        set_turn_listener(self._broadcast_agent_turn)

    def _broadcast_agent_turn(self, snapshot: Dict[str, Any]) -> None:
        """Send one agent's turn snapshot to the UI as `agent_turn_updated`.

        Called on the event loop's thread by the run gate at every change; the
        snapshot is taken at the change, so a send that lands late still says
        what was true then, and `ts` lets the UI keep the newest."""
        import asyncio
        if self.local_api is None or not hasattr(self.local_api, "broadcast_event"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.local_api.broadcast_event("agent_turn_updated", snapshot))
        self._turn_broadcasts.add(task)
        task.add_done_callback(self._turn_broadcasts.discard)

    def get_state(self) -> Dict[str, Any]:
        """Runtime snapshot for debugging/introspection."""
        try:
            dpc_agent_provider = self.llm_manager.providers.get("dpc_agent") if self.llm_manager else None
            active_agents = list(dpc_agent_provider._managers.keys()) if dpc_agent_provider and hasattr(dpc_agent_provider, '_managers') else []
        except Exception:
            active_agents = []
        return {
            "active_agents": active_agents,
            "agent_provider_configured": (
                "dpc_agent" in self.llm_manager.providers if self.llm_manager else False
            ),
        }

    # --- Core Agent CRUD ---

    async def prepare_agent(self) -> Dict[str, Any]:
        """
        Pre-initialize the DPC Agent provider and start the Telegram bridge.

        Called by the UI when the user creates a new AI Agent chat, ensuring
        that the agent (including Telegram bridge) is ready before any queries
        are sent. This moves initialization from lazy to eager.
        """
        if "dpc_agent" not in self.llm_manager.providers:
            return {
                "status": "error",
                "message": "DPC Agent provider is not configured. Add a 'dpc_agent' provider to ~/.dpc/providers.json"
            }

        try:
            provider = self.llm_manager.providers["dpc_agent"]

            from dpc_client_core.llm_manager import DpcAgentProvider

            if not isinstance(provider, DpcAgentProvider):
                return {
                    "status": "error",
                    "message": f"Provider 'dpc_agent' is not a DpcAgentProvider (type: {type(provider).__name__})"
                }

            current_status = provider.get_status()
            if current_status.get("initialized"):
                logger.info("DPC Agent already initialized")
                return {
                    "status": "success",
                    "message": "DPC Agent already initialized",
                    "agent_status": current_status
                }

            logger.info("Pre-initializing DPC Agent...")
            await provider._ensure_manager()

            agent_status = provider.get_status()

            return {
                "status": "success",
                "message": "DPC Agent initialized successfully",
                "agent_status": agent_status
            }

        except Exception as e:
            logger.error("Error preparing agent: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def create_agent(
        self,
        name: str,
        provider_alias: str = "dpc_agent",
        profile_name: str = "",
        instruction_set_name: str = "general",
        budget_usd: float = 50.0,
        max_rounds: int = 200,
        compute_host: str = "",
        retrieval_vector: str = "",
        retrieval_text: str = "",
    ) -> Dict[str, Any]:
        """
        Create a new DPC Agent with isolated storage.

        Args:
            name: Human-readable agent name
            provider_alias: AI provider to use (from providers.json or remote peer)
            profile_name: Permission profile name (defaults to agent_id for per-agent profiles)
            instruction_set_name: Instruction set for the agent
            budget_usd: Budget limit in USD
            max_rounds: Maximum LLM rounds per task
            compute_host: Optional remote peer node_id — routes LLM calls to that peer
        """
        from .dpc_agent.utils import (
            generate_agent_id,
            create_agent_storage,
            AgentRegistry,
        )

        refusal = _name_refusal(name)
        if refusal:
            return {"status": "error", "message": refusal}

        try:
            agent_id = generate_agent_id(name)
            actual_profile_name = profile_name if profile_name else agent_id

            extras = {}
            if compute_host:
                extras["compute_host"] = compute_host
                peer_cw = self._peer_provider_context_window(compute_host, provider_alias)
                if peer_cw:
                    extras["context_window"] = peer_cw
            if retrieval_vector:
                extras["retrieval_vector"] = retrieval_vector
            if retrieval_text:
                extras["retrieval_text"] = retrieval_text
            config = create_agent_storage(
                agent_id=agent_id,
                name=name,
                provider_alias=provider_alias,
                profile_name=actual_profile_name,
                instruction_set_name=instruction_set_name,
                budget_usd=budget_usd,
                max_rounds=max_rounds,
                **extras,
            )

            self.firewall.create_agent_profile(actual_profile_name, copy_from_global=True)

            await self.local_api.broadcast_event("agent_created", {
                "agent_id": agent_id,
                "name": name,
                "provider_alias": provider_alias,
                "profile_name": actual_profile_name,
            })

            return {
                "status": "success",
                "agent_id": agent_id,
                "config": config,
            }

        except Exception as e:
            logger.error("Error creating agent: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e),
            }

    async def list_agents(self) -> Dict[str, Any]:
        """List all registered DPC Agents."""
        from .dpc_agent.utils import AgentRegistry, load_agent_config
        from .dpc_agent.run_gate import agent_turn_fields
        from .dpc_agent.sleep_pipeline import sleeping_for

        try:
            registry = AgentRegistry()
            agents = registry.list_agents()

            # Which model roles of which agent name an alias this node does not
            # hold: the check the providers save reports as warnings, per agent.
            # `alias_roles` is what each agent names, held or not, for the
            # screen that is about to delete a provider.
            missing: Dict[str, Any] = {}
            named: Dict[str, Any] = {}
            llm_manager = getattr(self, "llm_manager", None)
            if llm_manager is not None:
                from . import provider_alias_refs
                home = llm_manager.config_path.parent
                missing = provider_alias_refs.unresolved_agent_roles(
                    list(llm_manager.providers), home)
                named = provider_alias_refs.agent_alias_roles(home)

            for agent in agents:
                agent_id = agent.get("agent_id", "")
                agent["missing_aliases"] = missing.get(agent_id, [])
                agent["alias_roles"] = named.get(agent_id, {})
                # The turn and the waiting chats as they are now; every later
                # change arrives as `agent_turn_updated`.
                agent.update(agent_turn_fields(agent_id) if agent_id
                             else {"turn": None, "waiting": []})
                # The chats it sleeps for now, its own among them by its id; every later
                # change arrives as `sleep_state_changed`.
                agent["sleeping"] = sleeping_for(agent_id)
                if agent_id:
                    cfg = load_agent_config(agent_id) or {}
                    if cfg.get("name"):
                        agent["name"] = cfg["name"]
                    if cfg.get("compute_host"):
                        agent["compute_host"] = cfg["compute_host"]
                    if cfg.get("reasoning_effort"):
                        agent["reasoning_effort"] = cfg["reasoning_effort"]
                    # The agent chat's header states these and its voice input uses
                    # the voice one; absent = the node's global provider.
                    if cfg.get("voice_provider_alias"):
                        agent["voice_provider_alias"] = cfg["voice_provider_alias"]

            return {
                "status": "success",
                "agents": agents,
            }

        except Exception as e:
            logger.error("Error listing agents: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e),
            }

    async def get_agent_config(self, agent_id: str) -> Dict[str, Any]:
        """Get configuration for a specific agent."""
        from .dpc_agent.utils import load_agent_config, AgentRegistry

        try:
            registry = AgentRegistry()
            agent_meta = registry.get_agent(agent_id)
            if not agent_meta:
                return {
                    "status": "error",
                    "message": f"Agent not found: {agent_id}",
                }

            config = load_agent_config(agent_id)

            return {
                "status": "success",
                "config": config,
                "metadata": agent_meta,
            }

        except Exception as e:
            logger.error("Error getting agent config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e),
            }

    async def update_agent_config(
        self,
        agent_id: str,
        updates: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Update configuration for a specific agent."""
        from .dpc_agent.utils import load_agent_config, save_agent_config, AgentRegistry

        try:
            registry = AgentRegistry()

            if not registry.get_agent(agent_id):
                return {
                    "status": "error",
                    "message": f"Agent not found: {agent_id}",
                }

            if "name" in updates:
                refusal = _name_refusal(updates["name"])
                if refusal:
                    return {"status": "error", "message": refusal}

            config = load_agent_config(agent_id)
            config.update(updates)
            config["updated_at"] = self._get_iso_timestamp()
            save_agent_config(agent_id, config)

            registry_updates = {}
            if "name" in updates:
                registry_updates["name"] = updates["name"]
            if "provider_alias" in updates:
                registry_updates["provider_alias"] = updates["provider_alias"]
            if "profile_name" in updates:
                registry_updates["profile_name"] = updates["profile_name"]
            if registry_updates:
                registry.update_agent(agent_id, registry_updates)

            await self.local_api.broadcast_event("agent_updated", {
                "agent_id": agent_id,
                "updates": updates,
            })

            return {
                "status": "success",
                "config": config,
            }

        except Exception as e:
            logger.error("Error updating agent config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e),
            }

    async def _let_go_of(self, agent_id: str) -> None:
        """Close the files a stopped agent holds open."""
        from dpc_protocol.paths import dpc_home
        from .dpc_agent import context, knowledge_graph
        from .dpc_agent.retrieval import grafeo as retrieval
        from .dpc_agent.tools.browser import close_browser_sessions_of

        root = dpc_home() / "agents" / agent_id
        await close_browser_sessions_of(agent_id, why="Agent deleted")
        context.forget_knowledge_graphs(root)
        knowledge_graph.close_databases_under(knowledge_graph._grafeo_instance_cache, root)
        knowledge_graph.close_databases_under(retrieval._grafeo_retrieval_db_cache, root)
        gc.collect()

    async def delete_agent(self, agent_id: str) -> Dict[str, Any]:
        """Delete an agent: its storage, its rules and the cookies held for it.

        Its groups and its chat are the caller's (`CoreService.delete_agent`).
        """
        from . import agent_profiles, web_auth
        from .dpc_agent.utils import delete_agent_storage, is_agent_deleted, mark_agent_deleted, AgentRegistry

        try:
            if agent_id == "default":
                return {
                    "status": "error",
                    "message": "Cannot delete default agent",
                }

            registry = AgentRegistry()

            if not registry.get_agent(agent_id):
                return {
                    "status": "error",
                    "message": f"Agent not found: {agent_id}",
                }

            # A second delete would find the folder gone, fail, and take back the first one's mark
            if is_agent_deleted(agent_id):
                return {"status": "error", "message": "This agent is being deleted already"}

            others_profiles = {a.get("profile_name") for a in registry.list_agents() if a.get("agent_id") != agent_id}
            provider = self.llm_manager.providers.get("dpc_agent") if self.llm_manager else None
            manager = getattr(provider, "_managers", {}).get(agent_id)
            if manager is not None and manager.is_starting():
                # a start builds the memory indexes in the folder, and no stop interrupts that
                return {"status": "error", "message": "This agent is still starting: delete it after that ends"}
            mark_agent_deleted(agent_id)
            success = was_running = False
            try:
                if hasattr(provider, "forget_manager"):
                    was_running = await provider.forget_manager(agent_id)
                await self._let_go_of(agent_id)
                success = await asyncio.to_thread(delete_agent_storage, agent_id)
            finally:
                if not success:
                    mark_agent_deleted(agent_id, False)
                    if was_running:
                        # its scheduled tasks and its Telegram bot go on
                        await provider._ensure_manager(agent_id)

            if success:
                for forget in (web_auth.forget_agent, agent_profiles.forget,
                               *((self.firewall.delete_agent_profile,) if agent_id not in others_profiles else ())):
                    try:
                        forget(agent_id)
                    except Exception as e:
                        logger.error("Agent %s is deleted, but %s failed: %s", agent_id, forget.__qualname__, e)
                await self.local_api.broadcast_event("agent_deleted", {
                    "agent_id": agent_id,
                })
                return {
                    "status": "success",
                    "message": f"Agent {agent_id} deleted",
                }
            else:
                return {
                    "status": "error",
                    "message": "Nothing was deleted: a file of this agent is still in use. Try again in a "
                               "moment, or after the node is restarted",
                }

        except Exception as e:
            logger.error("Error deleting agent: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e),
            }

    async def list_agent_profiles(self) -> Dict[str, Any]:
        """List available agent permission profiles."""
        try:
            profiles = self.firewall.list_agent_profiles() if hasattr(self.firewall, "list_agent_profiles") else ["default"]
            return {
                "status": "success",
                "profiles": profiles,
            }
        except Exception as e:
            logger.error("Error listing agent profiles: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e),
            }

    # --- Agent Task Board Methods (v0.20.0) ---

    @staticmethod
    def _queued_text(task: Dict[str, Any]) -> str:
        """The description a queued task carries, whichever field holds it."""
        from .dpc_agent.task_queue import queued_text

        return queued_text(task.get("data"))

    async def get_agent_tasks(self, agent_id: str = None) -> Dict[str, Any]:
        """Get agent task history for the Task Board panel.

        Reads:
        - state/task_queue.json for pending/scheduled tasks
        - task_results/*.json for completed tasks (primary source)
        - logs/events.jsonl for legacy completed/failed entries without a result file
        """
        try:
            from .dpc_agent.utils import get_agent_root
            agent_root = get_agent_root(agent_id)

            running: list = []
            scheduled: list = []
            completed: list = []
            failed: list = []

            # --- Pending/scheduled tasks from queue file ---
            queue_file = agent_root / "state" / "task_queue.json"
            if queue_file.exists():
                try:
                    queue_data = json.loads(queue_file.read_text(encoding="utf-8"))
                    for t in queue_data.get("tasks", []):
                        entry = {
                            "id": t.get("id", ""),
                            "type": t.get("task_type", "chat"),
                            # `text` is the field the chat handler actually reads
                            # (agent.py `_execute_task`), so a task an agent
                            # deferred for itself had no preview at all — the
                            # board went blank on exactly the tasks it exists to
                            # show. `message` stays first: that is what the UI
                            # scheduling form writes.
                            "preview": self._queued_text(t)[:200],
                            # The whole description, not only the first 200
                            # characters of it. A queued task is the one human
                            # audit point before the work runs, and the board
                            # drew a single nowrap line cut by the pixel width of
                            # the panel — half a sentence, with nothing to open.
                            # Sent inline rather than fetched: there is no result
                            # file to ask for yet, and a task description is small.
                            "full_text": self._queued_text(t),
                            "status": t.get("status", "pending"),
                            "started_at": t.get("started_at"),
                            "completed_at": t.get("completed_at"),
                            "scheduled_at": t.get("scheduled_at"),
                            "result_preview": None,
                        }
                        if t.get("status") == "running":
                            running.append(entry)
                        elif t.get("status") == "pending":
                            scheduled.append(entry)
                except Exception as e:
                    logger.warning("Failed to parse task queue: %s", e)

            # --- Completed/failed from task_results/ (primary source) ---
            results_dir = agent_root / "task_results"
            seen_task_ids: set = set()
            # A queued run leaves two records: its own, and the turn's, whose conversation
            # is the task when it has no chat to answer in. The task's own is shown.
            turns_of: Dict[str, str] = {}
            if results_dir.exists():
                try:
                    result_files = sorted(
                        results_dir.glob("*.json"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    for rf in result_files:
                        try:
                            data = json.loads(rf.read_text(encoding="utf-8"))
                            tid = data.get("task_id", rf.stem)
                            seen_task_ids.add(tid)
                            turns_of[tid] = data.get("conversation_id") or ""
                            is_failed = data.get("status") == "failed"
                            (failed if is_failed else completed).append({
                                "id": tid,
                                "type": data.get("task_type", "chat"),
                                "preview": (data.get("prompt") or "")[:120],
                                "status": "failed" if is_failed else "completed",
                                "started_at": data.get("started_at"),
                                "completed_at": data.get("completed_at"),
                                "scheduled_at": None,
                                "result_preview": (data.get("error") or data.get("response") or "")[:200],
                                "has_full_result": True,
                            })
                        except Exception:
                            continue
                    completed = [e for e in completed
                                 if turns_of[e["id"]] == e["id"] or turns_of[e["id"]] not in seen_task_ids]
                except Exception as e:
                    logger.warning("Failed to read task_results dir: %s", e)

            # --- Legacy fallback: events.jsonl for entries without a result file ---
            events_file = agent_root / "logs" / "events.jsonl"
            if events_file.exists():
                try:
                    lines = events_file.read_text(encoding="utf-8").splitlines()
                    pending_start = None
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        ev_type = ev.get("type", "")
                        if ev_type == "task_start":
                            pending_start = ev
                        elif ev_type == "task_complete" and pending_start:
                            tid = ev.get("task_id", "")
                            if tid not in seen_task_ids:
                                completed.append({
                                    "id": tid,
                                    "type": "chat",
                                    "preview": pending_start.get("text_preview", "")[:120],
                                    "status": "completed",
                                    "started_at": pending_start.get("ts"),
                                    "completed_at": ev.get("ts"),
                                    "scheduled_at": None,
                                    "result_preview": (ev.get("response_preview") or "")[:200],
                                    "has_full_result": False,
                                })
                            pending_start = None
                        elif ev_type == "task_failed" and pending_start:
                            # the event bus's line: what it tells is under `data`
                            told = ev.get("data") or ev
                            tid = told.get("task_id", "")
                            if tid not in seen_task_ids:
                                failed.append({
                                    "id": tid,
                                    "type": told.get("task_type") or "chat",
                                    "preview": pending_start.get("text_preview", "")[:120],
                                    "status": "failed",
                                    "started_at": pending_start.get("ts"),
                                    "completed_at": ev.get("ts") or ev.get("timestamp"),
                                    "scheduled_at": None,
                                    "result_preview": (told.get("error") or "")[:200] or None,
                                    "has_full_result": False,
                                })
                            pending_start = None
                except Exception as e:
                    logger.warning("Failed to parse events log: %s", e)

            def _sort_key(e: dict) -> str:
                return e.get("completed_at") or e.get("started_at") or ""
            completed.sort(key=_sort_key, reverse=True)
            failed.sort(key=_sort_key, reverse=True)

            return {
                "status": "success",
                "agent_id": agent_id,
                "running": running,
                "scheduled": scheduled,
                "completed": completed[:50],
                "failed": failed[:50],
                "total_completed": len(completed),
            }

        except Exception as e:
            logger.error("Error in get_agent_tasks: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def get_agent_task_result(self, agent_id: str = None, task_id: str = "") -> Dict[str, Any]:
        """Get full result for a specific task from task_results/{task_id}.json."""
        try:
            from .dpc_agent.utils import get_agent_root
            agent_root = get_agent_root(agent_id)
            result_file = agent_root / "task_results" / f"{task_id}.json"
            if not result_file.exists():
                return {"status": "error", "message": f"No result file for task {task_id}"}
            data = json.loads(result_file.read_text(encoding="utf-8"))
            # The record of a failed task has a `status` of its own; its reason is under `error`
            return {**data, "status": "success"}
        except Exception as e:
            logger.error("Error in get_agent_task_result: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def get_agent_learning(self, agent_id: str = None) -> Dict[str, Any]:
        """Get agent learning progress from knowledge/llm_learning_schedule.md.

        Parses the '## Progress Tracking' section with standardized format:
            ### Task 1.1: Title
            Status: in_progress
            Last Activity: 2026-03-03
            Session Summary: ...
            Next Step: ...

        Returns stalled status if in_progress and Last Activity > 3 days ago.
        """
        try:
            from .dpc_agent.utils import get_agent_root
            agent_root = get_agent_root(agent_id)

            learning_file = agent_root / "knowledge" / "llm_learning_schedule.md"
            if not learning_file.exists():
                return {
                    "status": "error",
                    "message": f"Learning file not found: {learning_file}",
                }

            content = learning_file.read_text(encoding="utf-8")

            tracking_start = None
            for i, line in enumerate(content.splitlines()):
                if line.strip().startswith("## Progress Tracking"):
                    tracking_start = i + 1
                    break

            if tracking_start is None:
                return {
                    "status": "error",
                    "message": "No '## Progress Tracking' section found in learning file.",
                }

            lines = content.splitlines()
            tracking_lines = []
            for line in lines[tracking_start:]:
                if line.startswith("## ") and tracking_lines:
                    break
                tracking_lines.append(line)

            tracking_text = "\n".join(tracking_lines)
            task_blocks = re.split(r'\n(?=### )', tracking_text.strip())

            tasks_raw = []
            for block in task_blocks:
                block = block.strip()
                if not block.startswith("###"):
                    continue
                first_line = block.splitlines()[0]
                m = re.match(r'^### Task\s+(\d+\.\d+):\s+(.+)$', first_line.strip())
                if not m:
                    continue
                task_num = m.group(1)
                task_title = m.group(2).strip()

                fields: Dict[str, str] = {}
                for line in block.splitlines()[1:]:
                    if ": " in line:
                        key, _, val = line.partition(": ")
                        fields[key.strip()] = val.strip()

                status_raw = fields.get("Status", "pending").lower().strip()
                last_activity_str = fields.get("Last Activity", fields.get("Completed", ""))
                started_str = fields.get("Started", "")
                completed_str = fields.get("Completed", "")

                last_activity_date = None
                for date_str in [last_activity_str, completed_str, started_str]:
                    if date_str:
                        try:
                            last_activity_date = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                            break
                        except ValueError:
                            pass

                days_stalled = None
                status = status_raw
                if status == "in_progress" and last_activity_date:
                    now = datetime.now(timezone.utc)
                    days_since = (now - last_activity_date).days
                    if days_since > 3:
                        status = "stalled"
                        days_stalled = days_since

                tasks_raw.append({
                    "id": f"Task {task_num}",
                    "title": task_title,
                    "status": status,
                    "started_at": started_str or None,
                    "completed_at": completed_str or None,
                    "last_activity": last_activity_str or None,
                    "days_stalled": days_stalled,
                    "session_summary": fields.get("Session Summary") or None,
                    "next_step": fields.get("Next Step") or None,
                })

            phase_map: Dict[str, list] = {}
            for task in tasks_raw:
                major = task["id"].split(".")[0].replace("Task ", "")
                phase_key = f"Phase {major}"
                if phase_key not in phase_map:
                    phase_map[phase_key] = []
                phase_map[phase_key].append(task)

            phases = [{"title": k, "tasks": v} for k, v in sorted(phase_map.items())]

            all_dates = []
            for task in tasks_raw:
                for date_str in [task.get("last_activity"), task.get("completed_at"), task.get("started_at")]:
                    if date_str:
                        try:
                            all_dates.append(datetime.strptime(date_str[:10], "%Y-%m-%d"))
                        except ValueError:
                            pass

            last_session_str = None
            streak_days = 0
            if all_dates:
                last_session_dt = max(all_dates)
                last_session_str = last_session_dt.strftime("%Y-%m-%d")
                now_local = datetime.now()
                days_since = (now_local.date() - last_session_dt.date()).days
                streak_days = 1 if days_since <= 1 else 0

            return {
                "status": "success",
                "agent_id": agent_id,
                "phases": phases,
                "streak_days": streak_days,
                "last_session": last_session_str,
            }

        except Exception as e:
            logger.error("Error in get_agent_learning: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    @staticmethod
    async def _started_manager(provider: Any, agent_id: str) -> Any:
        """The agent's manager, started. After a node restart it is not loaded until its first
        turn, and the board's commands are as good a reason. None for an agent this node does
        not hold: `get_manager` would make one of any name."""
        from .dpc_agent.utils import AgentRegistry

        manager = provider._managers.get(agent_id)
        if manager is None:
            if not agent_id or not AgentRegistry().get_agent(agent_id):
                return None
            manager = provider.get_manager(agent_id)
        await manager.ensure_started()
        return manager

    async def schedule_agent_task(
        self,
        agent_id: str = None,
        task_type: str = "chat",
        data: Dict[str, Any] = None,
        priority: str = "NORMAL",
        delay_seconds: int = 0,
    ) -> Dict[str, Any]:
        """Schedule an agent task from the Task Board UI."""
        try:
            from .dpc_agent.task_queue import TaskPriority

            dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
            if not dpc_agent_provider:
                return {"status": "error", "message": "DPC Agent provider not available"}

            agent_manager = await self._started_manager(dpc_agent_provider, agent_id)
            if agent_manager is None:
                return {"status": "error", "message": f"Agent {agent_id} not found"}

            if not agent_manager._agent:
                return {"status": "error", "message": "The agent did not start: it may be turned off in its rules"}

            try:
                prio = TaskPriority[priority.upper()]
            except KeyError:
                prio = TaskPriority.NORMAL

            # The Task Board is the owner's UI, so its task runs as a UI turn.
            data = {**(data or {}), "_message_source": "ui"}
            task = agent_manager._agent.schedule_task(
                task_type=task_type,
                data=data,
                priority=prio,
                delay_seconds=delay_seconds if delay_seconds > 0 else 0,
            )

            return {
                "status": "success",
                "task_id": task.id,
                "task_type": task_type,
                "scheduled_at": task.scheduled_at,
            }

        except Exception as e:
            logger.error("Error in schedule_agent_task: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def cancel_agent_task(self, agent_id: str = None, task_id: str = "") -> Dict[str, Any]:
        """Cancel a pending or running agent task. An agent that is not running is not started for it."""
        if not task_id:
            return {"status": "error", "message": "task_id required"}
        try:
            dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
            if not dpc_agent_provider or not hasattr(dpc_agent_provider, '_managers'):
                return {"status": "error", "message": "Agent provider not available"}

            manager = dpc_agent_provider._managers.get(agent_id)
            agent = getattr(manager, '_agent', None)
            if agent is None and manager is not None and manager.is_starting():
                # The start is about to read the queue file: a task taken out of the file could still run.
                # Once the agent is there its queue answers, though the start goes on for the indexes.
                await manager.ensure_started()
                agent = manager._agent
            if agent is None:
                # Its queue is the file alone. Started, the agent could run this very task first.
                from .dpc_agent.task_queue import cancel_in_file
                from .dpc_agent.utils import AgentRegistry, get_agent_root

                if not agent_id or not AgentRegistry().get_agent(agent_id):
                    return {"status": "error", "message": f"Agent {agent_id} not found"}
                if cancel_in_file(get_agent_root(agent_id), task_id):
                    logger.info("Cancelled task %s of agent %s, which is not running", task_id, agent_id)
                    return {"status": "success", "message": "Task cancelled"}
                return {"status": "error", "message": "Task not found or already completed"}

            queue = agent.queue

            if queue.cancel(task_id):
                logger.info("Cancelled pending task %s for agent %s", task_id, agent_id)
                return {"status": "success", "message": "Task cancelled"}

            if queue.cancel_running(task_id):
                logger.info("Cancelled running task %s for agent %s", task_id, agent_id)
                return {"status": "success", "message": "Running task cancelled"}

            return {"status": "error", "message": "Task not found or already completed"}

        except Exception as e:
            logger.exception("cancel_agent_task error: %s", e)
            return {"status": "error", "message": str(e)}

    # --- Utility Methods ---

    def _peer_provider_context_window(self, compute_host: str, provider_alias: str) -> Optional[int]:
        """Context window of a peer's provider from the peer_metadata cache, if known."""
        peer_providers = self.peer_metadata.get(compute_host, {}).get("providers", [])
        for p in peer_providers:
            if p.get("alias") == provider_alias:
                cw = p.get("context_window")
                if cw:
                    try:
                        return int(cw)
                    except (ValueError, TypeError):
                        return None
                return None
        return None

    def _resolve_agent_token_limit(self, agent_id: str) -> int:
        """Resolve the context window for an agent using its stored config.

        Priority:
        1. The live manager, which knows an alias a chat picked for itself
        2. config.json context_window (stored at creation time)
        3. peer_metadata cache (for remote-host agents)
        4. The alias, or the alias the adapter falls back on

        0 when nobody knows.
        """
        if not self.llm_manager:
            return 0
        try:
            dpc_provider = self.llm_manager.providers.get("dpc_agent")
            manager = (getattr(dpc_provider, "_managers", None) or {}).get(agent_id)
            if manager is not None:
                return manager._window_of_chat(agent_id) or 0
            from .dpc_agent.utils import load_agent_config
            agent_cfg = load_agent_config(agent_id) or {}
            stored_cw = agent_cfg.get("context_window")
            if stored_cw:
                return int(stored_cw)
            provider_alias = agent_cfg.get("provider_alias", "")
            compute_host = agent_cfg.get("compute_host", "")
            # The order the adapter routes in, as the manager reads it: a host set goes first.
            if compute_host and provider_alias:
                peer_providers = self.peer_metadata.get(compute_host, {}).get("providers", [])
                for p in peer_providers:
                    if p.get("alias") == provider_alias:
                        cw = p.get("context_window")
                        if cw:
                            return int(cw)
                        return (self.llm_manager.lookup_context_window(p["model"]) or 0) if p.get("model") else 0
            for alias in (provider_alias, getattr(self.llm_manager, "agent_provider", None),
                          self.llm_manager.default_provider):
                if alias and alias in self.llm_manager.providers:
                    return self.llm_manager.alias_context_window(alias) or 0
            return 0
        except Exception:
            return 0

    def _get_iso_timestamp(self) -> str:
        """Get current timestamp in ISO format."""
        return datetime.now(timezone.utc).isoformat()

    async def get_agent_model_config(self, agent_id: str, providers_getter,
                                     settings=None) -> Dict[str, Any]:
        """Get per-agent model configuration (Main LLM + Sleep LLM +
        snapshot summarization LLM + threshold + retrieval backends)."""
        try:
            from dpc_client_core.dpc_agent.utils import load_agent_config, AgentRegistry
            registry = AgentRegistry()
            if not registry.get_agent(agent_id):
                return {"status": "error", "message": f"Agent not found: {agent_id}"}
            config = load_agent_config(agent_id)
            providers_data = await providers_getter()
            providers_list = list(providers_data.get("providers", []))
            for peer_id, meta in self.peer_metadata.items():
                for p in meta.get("providers", []):
                    entry = dict(p)
                    entry["is_remote"] = True
                    entry["peer_id"] = peer_id
                    providers_list.append(entry)
            # Where each model's calls go: `route` and `provider_kind`, the
            # words of the runtime budget, so the dialog can say where data goes.
            from dpc_client_core.dpc_agent.provider_facts import provider_row_facts
            try:
                own = self._own_addresses_getter() if self._own_addresses_getter else None
            except Exception:
                own = None
            for entry in providers_list:
                try:
                    entry.update(provider_row_facts(entry, self.llm_manager, self.peer_metadata, own))
                except Exception as e:
                    # Said as unknown on the screen, not left blank.
                    logger.warning("provider_row_facts failed for %s: %s", entry.get("alias"), e)
                    entry["provider_kind"] = "unknown"
            return {
                "status": "ok",
                "agent_id": agent_id,
                "provider_alias": config.get("provider_alias"),
                "compute_host": config.get("compute_host") or "",
                "sleep_provider_alias": config.get("sleep_provider_alias"),
                "snapshot_summarize_provider": config.get("snapshot_summarize_provider"),
                "snapshot_summarize_threshold": config.get("snapshot_summarize_threshold"),
                "research_limit_rounds": _agent_research_limit(config),
                "compaction_enabled": config.get("compaction_enabled", False),
                "compaction_provider": config.get("compaction_provider"),
                "compaction_threshold": config.get("compaction_threshold", 0.8),
                "reasoning_effort": config.get("reasoning_effort", ""),
                "voice_provider_alias": config.get("voice_provider_alias", ""),
                "global_voice_provider": getattr(self.llm_manager, "voice_provider", None) or "",
                "retrieval_vector": config.get("retrieval_vector", "native"),
                "retrieval_text": config.get("retrieval_text", "native"),
                "providers": providers_list,
                "default_provider": providers_data.get("default_provider", ""),
            }
        except Exception as e:
            logger.error("get_agent_model_config failed: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def _refresh_live_agent_manager(self, agent_id: str, config: Dict[str, Any]) -> Optional[int]:
        """Push an updated config into the running agent manager (if any) so a model switch takes effect (1:1 + group counters) without a backend restart; returns the resolved context window."""
        try:
            dpc_provider = self.llm_manager.providers.get("dpc_agent") if self.llm_manager else None
            managers = getattr(dpc_provider, "_managers", {}) if dpc_provider else {}
            manager = managers.get(agent_id)
            if manager is None:
                return None
            return await manager.apply_model_config_live(config)
        except Exception as e:
            logger.warning("Live agent manager refresh failed for %s: %s", agent_id, e)
            return None

    async def save_agent_model_config(
        self, agent_id: str,
        provider_alias: str = None,
        sleep_provider_alias: str = None,
        snapshot_summarize_provider: str = None,
        snapshot_summarize_threshold: int = None,
        compaction_enabled: bool = None,
        compaction_provider: str = None,
        compaction_threshold: float = None,
        retrieval_vector: str = None,
        retrieval_text: str = None,
        reasoning_effort: str = None,
        voice_provider_alias: str = None,
        research_limit_rounds: int = None,
        compute_host: str = None,
        providers_getter=None,
    ) -> Dict[str, Any]:
        """Save per-agent model configuration (Main LLM + Sleep LLM +
        snapshot summarization LLM + threshold + retrieval backend).

        `compute_host` says whose model `provider_alias` is: a peer's id, or '' for this
        node's own. Left out, the alias is looked for here first and then at the peers,
        which cannot tell apart two machines that use the same one.
        """
        try:
            from dpc_client_core.dpc_agent.utils import load_agent_config, save_agent_config, AgentRegistry
            registry = AgentRegistry()
            if not registry.get_agent(agent_id):
                return {"status": "error", "message": f"Agent not found: {agent_id}"}
            config = load_agent_config(agent_id)
            # Voice runs on this node: a name this node does not hold, or one that
            # cannot transcribe, is refused before anything is written.
            refused = local_voice_alias_refusal(self, voice_provider_alias)
            if refused:
                return {"status": "error", "message": refused}
            if research_limit_rounds is not None:
                from dpc_client_core.dpc_agent.loop import RESEARCH_LIMIT_ROUNDS_RANGE
                low, high = RESEARCH_LIMIT_ROUNDS_RANGE
                if (not isinstance(research_limit_rounds, int) or isinstance(research_limit_rounds, bool)
                        or not low <= research_limit_rounds <= high):
                    return {"status": "error", "message": (
                        f"Rounds without progress must be a whole number from {low} to {high}; "
                        f"got {research_limit_rounds!r}. Nothing was saved.")}
            if provider_alias is not None:
                previous_alias = config.get("provider_alias")
                previous_host = config.get("compute_host") or ""
                # Local first. An alias is a bare string and two machines may
                # well use the same one; until 2026-08-31 only `peer_metadata`
                # was consulted here, so a peer advertising our own name took
                # the agent by construction — and `llm_adapter.chat` puts the
                # peer ahead of every local branch, so it never came back.
                local_providers = getattr(getattr(self, "llm_manager", None), "providers", None) or {}
                resolved_peer = None
                served_locally = provider_alias in local_providers and not compute_host
                if compute_host:
                    offered = self.peer_metadata.get(compute_host, {}).get("providers", [])
                    if any(p.get("alias") == provider_alias for p in offered):
                        resolved_peer = compute_host
                elif served_locally:
                    logger.info("Agent %s: '%s' is served locally — not resolving to a peer",
                                agent_id, provider_alias)
                elif compute_host is None:
                    for peer_id, meta in self.peer_metadata.items():
                        if any(p.get("alias") == provider_alias for p in meta.get("providers", [])):
                            resolved_peer = peer_id
                            break
                # Found nowhere: the host peer may simply be offline right now.
                # An alias the agent already holds, with a host on record, is
                # left exactly as it is — clearing the host here would turn a
                # remote agent into a local one naming an alias this node does
                # not have. Any other alias found nowhere is refused, so no
                # dangling config is written (2026-10-31).
                keep_offline_host = (
                    not served_locally and not resolved_peer
                    and provider_alias == previous_alias and bool(previous_host)
                    and compute_host in (None, previous_host)
                )
                if not served_locally and not resolved_peer and not keep_offline_host and (
                        provider_alias != previous_alias or compute_host not in (None, previous_host)):
                    return {
                        "status": "error",
                        "message": (f"Model '{provider_alias}' is served neither locally nor by a "
                                    f"connected peer; the agent's model was not changed."),
                    }
                config["provider_alias"] = provider_alias
                registry.update_agent(agent_id, {"provider_alias": provider_alias})
                if keep_offline_host:
                    logger.info("Agent %s: host %s of '%s' is offline — host and context window kept",
                                agent_id, previous_host, provider_alias)
                elif resolved_peer:
                    config["compute_host"] = resolved_peer
                    cw = self._peer_provider_context_window(resolved_peer, provider_alias)
                    if cw:
                        config["context_window"] = cw
                    else:
                        # The number on record was the previous alias's.
                        config.pop("context_window", None)
                    registry.update_agent(agent_id, {"compute_host": resolved_peer})
                else:
                    config["compute_host"] = ""
                    config.pop("context_window", None)
                    registry.update_agent(agent_id, {"compute_host": ""})
            if sleep_provider_alias is not None:
                config["sleep_provider_alias"] = sleep_provider_alias
            if snapshot_summarize_provider is not None:
                config["snapshot_summarize_provider"] = snapshot_summarize_provider
            if snapshot_summarize_threshold is not None:
                config["snapshot_summarize_threshold"] = snapshot_summarize_threshold
            if research_limit_rounds is not None:
                config["research_limit_rounds"] = research_limit_rounds
            if compaction_enabled is not None:
                config["compaction_enabled"] = bool(compaction_enabled)
            if compaction_provider is not None:
                config["compaction_provider"] = compaction_provider
            if compaction_threshold is not None:
                config["compaction_threshold"] = float(compaction_threshold)
            if retrieval_vector is not None:
                config["retrieval_vector"] = retrieval_vector
            if retrieval_text is not None:
                config["retrieval_text"] = retrieval_text
            # '' is the panel's «Default (global)»; None leaves the field alone.
            if voice_provider_alias is not None:
                config["voice_provider_alias"] = voice_provider_alias
            # '' is the panel's «Default (global)»: drop the agent's own level so
            # the alias decides again. None means the caller left the field alone.
            if reasoning_effort is not None:
                if reasoning_effort:
                    config["reasoning_effort"] = reasoning_effort
                else:
                    config.pop("reasoning_effort", None)
            save_agent_config(agent_id, config)
            # An agent with no live manager has a window too, and the chat header wants it.
            context_window = (await self._refresh_live_agent_manager(agent_id, config)
                              or self._resolve_agent_token_limit(agent_id) or None)
            providers_data = await providers_getter() if providers_getter else {"providers": [], "default_provider": ""}
            return {
                "status": "ok",
                "agent_id": agent_id,
                "provider_alias": config.get("provider_alias"),
                "compute_host": config.get("compute_host") or "",
                "sleep_provider_alias": config.get("sleep_provider_alias"),
                "snapshot_summarize_provider": config.get("snapshot_summarize_provider"),
                "snapshot_summarize_threshold": config.get("snapshot_summarize_threshold"),
                "research_limit_rounds": _agent_research_limit(config),
                "compaction_enabled": config.get("compaction_enabled", False),
                "compaction_provider": config.get("compaction_provider"),
                "compaction_threshold": config.get("compaction_threshold", 0.8),
                "reasoning_effort": config.get("reasoning_effort", ""),
                "voice_provider_alias": config.get("voice_provider_alias", ""),
                "retrieval_vector": config.get("retrieval_vector", "native"),
                "retrieval_text": config.get("retrieval_text", "native"),
                "context_window": context_window,
                "providers": providers_data.get("providers", []),
                "default_provider": providers_data.get("default_provider", ""),
            }
        except Exception as e:
            logger.error("save_agent_model_config failed: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    # ─────────────────────────────────────────────────────────────
    # Session archive management
    # ─────────────────────────────────────────────────────────────

    async def get_session_archive_info(self, conversation_id: str) -> Dict[str, Any]:
        """Return archive metadata for a conversation's session archive folder."""
        try:
            from dpc_protocol.paths import dpc_home
            archive_dir = dpc_home() / "conversations" / conversation_id / "archive"
            if self.firewall:
                _, max_sessions = self.firewall.get_history_settings(conversation_id)
            else:
                max_sessions = 0

            if not archive_dir.exists():
                return {
                    "status": "success",
                    "conversation_id": conversation_id,
                    "count": 0,
                    "max_sessions": max_sessions,
                    "archive_path": str(archive_dir),
                    "sessions": [],
                }

            archives = sorted(archive_dir.rglob("*_session.json"))
            sessions = []
            for p in archives:
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    sessions.append({
                        "filename": p.name,
                        "archived_at": data.get("archived_at", ""),
                        "reason": data.get("session_reason", ""),
                        "message_count": data.get("message_count", 0),
                    })
                except Exception:
                    sessions.append({"filename": p.name, "archived_at": "", "reason": "", "message_count": 0})

            return {
                "status": "success",
                "conversation_id": conversation_id,
                "count": len(archives),
                "max_sessions": max_sessions,
                "archive_path": str(archive_dir),
                "sessions": sessions,
            }
        except Exception as e:
            logger.error("Error getting session archive info: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def clear_session_archives(self, conversation_id: str, keep_latest: int = 0) -> Dict[str, Any]:
        """Delete archived sessions, optionally keeping the most recent N."""
        try:
            from dpc_protocol.paths import dpc_home
            archive_dir = dpc_home() / "conversations" / conversation_id / "archive"

            if not archive_dir.exists():
                return {"status": "success", "deleted_count": 0, "remaining": 0}

            archives = sorted(archive_dir.rglob("*_session.json"))
            keep_latest = max(0, int(keep_latest))
            to_delete = archives[: max(0, len(archives) - keep_latest)]

            deleted = 0
            for p in to_delete:
                try:
                    p.unlink()
                    deleted += 1
                    try:
                        p.parent.rmdir()
                    except OSError:
                        pass
                except Exception as e:
                    logger.warning("Failed to delete archive %s: %s", p.name, e)

            # The search index keeps the text of every session it read, so a deleted
            # session must not outlive itself there; the next search rebuilds it. Queued
            # behind any search still writing it, and not awaited: this runs on the UI
            # socket's read loop.
            from .dpc_agent.tools.archive import INDEX_DIR
            index_dir = archive_dir / INDEX_DIR
            if deleted and index_dir.exists():
                import shutil
                from .dpc_agent.index_writer import writer_for
                writer_for(index_dir).submit(
                    lambda: shutil.rmtree(index_dir, ignore_errors=True))

            remaining = len(archives) - deleted
            logger.info("Cleared %d archives for %s (%d remaining)", deleted, conversation_id, remaining)
            return {"status": "success", "deleted_count": deleted, "remaining": remaining}
        except Exception as e:
            logger.error("Error clearing session archives: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}
