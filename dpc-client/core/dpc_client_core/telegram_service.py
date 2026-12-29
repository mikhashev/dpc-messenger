"""
TelegramService — Telegram bot integration lifecycle and messaging glue.

Extracted from service.py as part of the Grand Refactoring (Phase 1c).
See docs/decisions/001-service-split.md for rationale.

Responsibilities:
- TelegramBotManager and TelegramBridge initialization and lifecycle
- DPC ↔ Telegram message forwarding
- Conversation linking/unlinking
- Agent-Telegram bridge management
- Config migration helpers

NOT in scope:
- TelegramBotManager internals (managers/telegram_manager.py — stays as-is)
- TelegramBridge internals (coordinators/telegram_coordinator.py — stays as-is)
- Group chat bridging fix: documented below but deferred to Phase 2 (requires
  group chat infrastructure not yet available).

Group Bridging Limitation (telegram_coordinator.py:1056-1082):
  Current: sends N separate 1:1 messages to each peer (O(n) network cost).
  Future: single DPC group message when Phase 2 multiparty chat is available.
  Tracked in audit/issues — do NOT fix without Phase 2 group infrastructure.

Note: TelegramBotManager and TelegramBridge receive core_service_ref because
they were designed to call back into CoreService. Refactoring those managers
is out of scope for Phase 1c; they are left as-is.
"""

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dpc_protocol.paths import dpc_home, resolve_module_home

from . import ai_chats, conversation_paths

logger = logging.getLogger(__name__)

# What the Bot API takes from a bot (https://core.telegram.org/bots/api#sending-files)
TELEGRAM_FILE_MAX_BYTES = 50 * 1024 * 1024
TELEGRAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024
TELEGRAM_PHOTO_TYPES = ("image/jpeg", "image/png", "image/webp")

_INITIAL_DPC_HOME = dpc_home()
DPC_HOME_DIR = _INITIAL_DPC_HOME


def _dpc_home() -> Path:
    return resolve_module_home(DPC_HOME_DIR, _INITIAL_DPC_HOME)


class TelegramService:
    """Manages Telegram bot integration lifecycle and messaging.

    Owns:
    - telegram_manager (TelegramBotManager) — bot lifecycle, whitelist, sending
    - telegram_bridge (TelegramBridge) — message translation and routing

    Injected:
    - core_service_ref — forwarded to TelegramBotManager/TelegramBridge constructors
      (they were designed to call back into CoreService directly)
    - llm_manager — for agent manager access
    - p2p_manager — for display name
    - settings — for config reads
    - dpc_home_dir — for file paths
    """

    def __init__(
        self,
        core_service_ref,
        settings,
        llm_manager,
        p2p_manager,
        dpc_home_dir: Path,
    ):
        self._core = core_service_ref
        self.llm_manager = llm_manager
        self.p2p_manager = p2p_manager
        self.settings = settings
        self.dpc_home_dir = dpc_home_dir

        self.telegram_manager = None
        self.telegram_bridge = None
        self._telegram_task: Optional[asyncio.Task] = None
        # One lock per agent id, made on first use (see _telegram_link_lock).
        self._telegram_link_locks: Dict[str, asyncio.Lock] = {}

        telegram_config = settings.get_telegram_config()
        if telegram_config.get('enabled', False):
            try:
                from .managers.telegram_manager import TelegramBotManager
                from .coordinators.telegram_coordinator import TelegramBridge

                self.telegram_manager = TelegramBotManager(core_service_ref, telegram_config)
                self.telegram_bridge = TelegramBridge(core_service_ref, self.telegram_manager)

                logger.info(
                    "Telegram bot integration initialized (whitelist: %d chat_ids)",
                    len(telegram_config['allowed_chat_ids']),
                )
            except ImportError as e:
                logger.warning(
                    "Failed to import telegram library: %s. Install with: poetry install", e
                )
            except Exception as e:
                logger.error("Failed to initialize Telegram integration: %s", e, exc_info=True)

    # ─────────────────────────────────────────────────────────────
    # Lifecycle
    # ─────────────────────────────────────────────────────────────

    async def start(self) -> Optional[asyncio.Task]:
        """Start Telegram bot manager and agent bridges.

        Returns the background task (so CoreService can add it to _background_tasks),
        or None if Telegram is not enabled.
        """
        if not self.telegram_manager:
            return None

        logger.info("Starting Telegram bot integration...")

        async def _start_with_error_handling():
            try:
                await self.telegram_manager.start()
            except Exception as e:
                logger.error("Telegram bot task failed: %s", e, exc_info=True)

        self._telegram_task = asyncio.create_task(_start_with_error_handling())
        self._telegram_task.set_name("telegram_bot")

        await self._start_agent_telegram_bridges()

        return self._telegram_task

    async def stop(self) -> None:
        """Stop Telegram bot manager."""
        if self.telegram_manager:
            logger.info("Stopping Telegram bot...")
            await self.telegram_manager.stop()
        if self.telegram_bridge and hasattr(self.telegram_bridge, "flush_denial_collapser"):
            self.telegram_bridge.flush_denial_collapser()

    def get_state(self) -> dict:
        """Agent-readable snapshot of Telegram service state."""
        if not self.telegram_manager:
            return {"enabled": False}
        return {
            "enabled": True,
            "connected": getattr(self.telegram_manager, '_running', False),
            "bridge_active": self.telegram_bridge is not None,
            "conversation_links": (
                len(self.telegram_bridge.conversation_map)
                if self.telegram_bridge else 0
            ),
        }

    # ─────────────────────────────────────────────────────────────
    # DPC → Telegram messaging
    # ─────────────────────────────────────────────────────────────

    async def send_to_telegram(
        self,
        conversation_id: str,
        text: str,
        attachments: Optional[List[Dict]] = None,
        voice_audio_base64: Optional[str] = None,
        voice_duration_seconds: Optional[float] = None,
        voice_mime_type: Optional[str] = None,
        file_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send message from DPC to Telegram chat."""
        voice_path, taken = None, False
        try:
            if not self.telegram_bridge:
                return {"status": "error", "message": "Telegram integration not enabled"}

            telegram_chat_id = self.telegram_bridge._get_linked_chat_id(conversation_id)
            refusal = self._send_refusal(telegram_chat_id)
            if refusal:
                return {"status": "error", "message": refusal}

            # Handle file path from UI (send file/image directly to Telegram)
            if file_path:
                return await self._send_file(conversation_id, telegram_chat_id, Path(file_path), text)

            # Handle voice data from UI
            if voice_audio_base64:
                import base64

                try:
                    audio_data = base64.b64decode(voice_audio_base64)
                except Exception as e:
                    return {"status": "error", "message": f"Failed to decode voice audio: {e}"}
                if len(audio_data) > TELEGRAM_FILE_MAX_BYTES:
                    return {"status": "error", "message": self._too_big("The voice message")}

                timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                extension = (voice_mime_type or "audio/webm").split("/")[-1].split(";")[0].strip()
                # it becomes a part of a path, and what the caller names may hold a way out of the folder
                if not re.fullmatch(r"[A-Za-z0-9-]{1,16}", extension):
                    extension = "webm"

                try:
                    voice_path = self._free_path(conversation_id, f"voice_{timestamp}.{extension}")
                    voice_path.write_bytes(audio_data)
                    logger.info(
                        "Saved Telegram voice message: %s (%d bytes, %ss)",
                        voice_path, len(audio_data), voice_duration_seconds,
                    )
                except Exception as e:
                    return {"status": "error", "message": f"Failed to save voice file: {e}"}

                voice_attachment = {
                    "type": "voice",
                    "filename": voice_path.name,
                    "file_path": str(voice_path),
                    "mime_type": voice_mime_type or "audio/webm",
                    "size_bytes": len(audio_data),
                    "voice_metadata": {
                        "duration_seconds": voice_duration_seconds,
                        "sample_rate": int(
                            self.settings.get("voice_messages", "default_sample_rate", "48000")
                        ),
                        "channels": int(
                            self.settings.get("voice_messages", "default_channels", "1")
                        ),
                        "codec": self.settings.get(
                            "voice_messages", "default_codec", "opus"
                        ),
                        "recorded_at": datetime.now(timezone.utc).isoformat(),
                    },
                }

                attachments = [*(attachments or []), voice_attachment]

            if not await self.telegram_bridge.forward_dpc_to_telegram(
                conversation_id=conversation_id,
                sender_name=self._own_name(),
                text=text,
                attachments=attachments or [],
            ):
                return {"status": "error", "message": "The Telegram bot did not take the message"}
            taken = True
            kept = await self._keep_sent(conversation_id, text or "Voice message", attachments)
            return {"status": "success", "message": "Sent to Telegram", **kept}

        except Exception as e:
            logger.error("Failed to send to Telegram: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}
        finally:
            if not taken:
                self._drop(voice_path)

    def _free_path(self, conversation_id: str, filename: str) -> Path:
        """An empty file of its own among the files of a chat, in the folder the chat's history is in.

        It is made here, not only named: two sends at once would be given one name.
        """
        from .managers.file_transfer_manager import claim_free_name
        store = conversation_paths.resolve_store_dir(self.dpc_home_dir / "conversations", conversation_id)
        files_dir = store / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        return claim_free_name(files_dir, filename)

    @staticmethod
    def _drop(path: Optional[Path]) -> None:
        """Remove a chat's file of a message that was not sent."""
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Could not remove %s: %s", path, e)

    @staticmethod
    def _too_big(what: str) -> str:
        return f"{what} is too big: a Telegram bot sends files of up to {TELEGRAM_FILE_MAX_BYTES // (1024 * 1024)} MB"

    def _own_name(self) -> str:
        return self.p2p_manager.get_display_name() or "You"

    def _send_refusal(self, telegram_chat_id: Optional[str]) -> Optional[str]:
        """Why nothing can be sent to this Telegram chat now, if so."""
        if not telegram_chat_id:
            return "No linked Telegram chat for this conversation"
        if not self.telegram_manager._running:
            return "The Telegram bot is not running"
        if not self.telegram_manager.is_allowed(telegram_chat_id):
            return f"Telegram chat {telegram_chat_id} is not in the bot's list of allowed chats"
        return None

    async def _send_file(self, conversation_id: str, telegram_chat_id: str, path: Path, text: str) -> Dict[str, Any]:
        """Send one file, `text` with it: as its caption, or as a message before it where a caption cannot hold it."""
        import mimetypes
        import shutil

        from .managers.telegram_manager import TELEGRAM_CAPTION_MAX_LENGTH
        from .telegram_format import strip_markdown

        if not path.is_file():
            return {"status": "error", "message": f"File not found: {path}"}
        size = path.stat().st_size
        if size > TELEGRAM_FILE_MAX_BYTES:
            return {"status": "error", "message": self._too_big(path.name)}

        name, copy, taken = path.name, None, False
        mime_type, _ = mimetypes.guess_type(name)
        is_image = bool(mime_type and mime_type.startswith("image/"))
        try:
            # The bot reads it later, and the chat shows it for as long as it is there: what was
            # chosen may be a temporary file, so a Telegram chat keeps a copy, as of what comes in.
            # It is made before the words go: they cannot be taken back where it fails.
            if ai_chats.is_telegram_chat_id(conversation_id):
                copy = self._free_path(conversation_id, name)
                await asyncio.to_thread(shutil.copyfile, path, copy)
                path = copy

            caption = strip_markdown(text) if text else None
            if caption and len(caption) > TELEGRAM_CAPTION_MAX_LENGTH:
                if not await self.telegram_bridge.forward_dpc_to_telegram(conversation_id, self._own_name(), text):
                    return {"status": "error", "message": "The Telegram bot did not take the message"}
                caption = None

            if mime_type in TELEGRAM_PHOTO_TYPES and size <= TELEGRAM_PHOTO_MAX_BYTES:
                taken = await self.telegram_manager.send_photo(telegram_chat_id, path, caption=caption)
            else:
                # the copy may have a number in its name, which is this node's own matter
                taken = await self.telegram_manager.send_document(
                    telegram_chat_id, path, caption=caption, filename=name)
            if not taken:
                return {"status": "error", "message": "Failed to send file to Telegram"}
        finally:
            if not taken:
                self._drop(copy)

        kept = await self._keep_sent(conversation_id, text or name, [{
            "type": "image" if is_image else "file",
            "filename": name,
            "file_path": str(path),
            "size_bytes": size,
            "mime_type": mime_type or "application/octet-stream",
        }])
        return {"status": "success", "message": "File sent to Telegram", **kept}

    async def _keep_sent(
        self, conversation_id: str, text: str, attachments: Optional[List[Dict]] = None
    ) -> Dict[str, Any]:
        """Put what was sent into the history of its Telegram chat, as what comes from there is.

        A person's chat that a Telegram chat is linked to keeps the person's messages, not these.
        It is sent by now: a failure to keep it is logged, and does not make it unsent.
        """
        if not ai_chats.is_telegram_chat_id(conversation_id):
            return {}
        try:
            from .conversation_monitor import Message as ConvMessage

            monitor = self._core._get_or_create_conversation_monitor(conversation_id)
            message = ConvMessage(
                message_id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                sender_node_id=self.p2p_manager.node_id,
                sender_name=self._own_name(),
                text=text,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            if attachments:
                message.attachments = attachments
            await monitor.on_message(message)
            monitor.save_history()
            return {
                "message_id": message.message_id,
                "msg_index": monitor.get_last_msg_index(),
                "timestamp": message.timestamp,
                "attachments": attachments or [],
            }
        except Exception as e:
            logger.error("Failed to keep a message sent to Telegram: %s", e, exc_info=True)
            return {}

    # ─────────────────────────────────────────────────────────────
    # Conversation linking
    # ─────────────────────────────────────────────────────────────

    async def link_telegram_chat(
        self, conversation_id: str, telegram_chat_id: str
    ) -> Dict[str, Any]:
        """Link a DPC conversation to a Telegram chat."""
        try:
            if not self.telegram_bridge:
                return {"status": "error", "message": "Telegram integration not enabled"}

            # Validate chat_id is in whitelist
            if str(telegram_chat_id) not in [str(c) for c in self.telegram_manager.allowed_chat_ids]:
                return {
                    "status": "error",
                    "message": f"Chat ID {telegram_chat_id} is not in the whitelist. "
                               f"Add it to allowed_chat_ids in config.ini",
                }

            self.telegram_bridge.link_conversation(telegram_chat_id, conversation_id)
            logger.info("Linked Telegram chat %s to DPC conversation %s", telegram_chat_id, conversation_id)
            return {
                "status": "success",
                "message": f"Linked Telegram chat {telegram_chat_id} to {conversation_id}",
            }
        except Exception as e:
            logger.error("Failed to link Telegram chat: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def get_telegram_status(self) -> Dict[str, Any]:
        """Get Telegram bot integration status."""
        try:
            if not self.telegram_manager:
                return {
                    "status": "success",
                    "enabled": False,
                    "connected": False,
                    "message": "Telegram integration not enabled",
                }

            conversation_links = {}
            if self.telegram_bridge:
                for telegram_chat_id, conversation_id in self.telegram_bridge.conversation_map.items():
                    conversation_links[conversation_id] = telegram_chat_id

            return {
                "status": "success",
                "enabled": True,
                "connected": self.telegram_manager._running,
                "webhook_mode": self.telegram_manager.use_webhook,
                "whitelist_count": len(self.telegram_manager.allowed_chat_ids),
                "transcription_enabled": self.telegram_manager.transcription_enabled,
                "bridge_to_p2p": self.telegram_manager.bridge_to_p2p,
                "conversation_links_count": (
                    len(self.telegram_bridge.conversation_map) if self.telegram_bridge else 0
                ),
                "conversation_links": conversation_links,
            }
        except Exception as e:
            logger.error("Failed to get Telegram status: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def delete_telegram_conversation_link(self, conversation_id: str) -> Dict[str, Any]:
        """Delete a Telegram conversation link and all associated data from the backend.

        With the integration off the chat is still listed, by its link in config.ini, so it
        is deleted then too. A chat with no link is as good as unlinked: that is no error.
        """
        try:
            if not ai_chats.is_telegram_chat_id(conversation_id):
                return {
                    "status": "error",
                    "message": f"Invalid Telegram conversation ID format: {conversation_id}",
                }

            telegram_chat_id = conversation_id.replace("telegram-", "")
            if self.telegram_bridge:
                self.telegram_bridge.remove_conversation_link(telegram_chat_id)
            else:
                self._remove_saved_link(telegram_chat_id)

            # The folder, whatever it is named after, and the messages held in memory:
            # with those left, the next message would bring the old ones back.
            deleted = await self._core.delete_conversation(conversation_id)
            if deleted.get("status") == "error":
                return deleted

            home = _dpc_home()
            history_file = home / "groups" / f"{conversation_id}_history.json"
            if history_file.exists():
                history_file.unlink()
                logger.info("Deleted conversation history file: %s", history_file)

            logger.info("Deleted Telegram conversation: %s", conversation_id)
            return {"status": "success", "message": f"Conversation {conversation_id} deleted"}
        except Exception as e:
            logger.error("Failed to delete Telegram conversation link: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    def _remove_saved_link(self, telegram_chat_id: str) -> None:
        """Take a chat's link out of config.ini, where no bridge holds the links."""
        try:
            links = json.loads(self.settings.get("telegram", "conversation_links", "{}") or "{}")
        except ValueError:
            links = None
        if not isinstance(links, dict):
            # The bridge reads no link out of it either; what a person wrote there is left for them.
            logger.warning("[telegram] conversation_links in config.ini cannot be read: no link of %s taken out",
                           telegram_chat_id)
            return
        if links.pop(telegram_chat_id, None) is None:
            return
        self.settings.remove_telegram_last_update_id(telegram_chat_id)
        self.settings.set("telegram", "conversation_links", json.dumps(links))

    # ─────────────────────────────────────────────────────────────
    # Agent-Telegram bridge management
    # ─────────────────────────────────────────────────────────────

    async def link_agent_telegram(
        self,
        agent_id: str,
        bot_token: str,
        chat_ids: List[str],
        event_filter: Optional[List[str]] = None,
        max_events_per_minute: int = 20,
        cooldown_seconds: float = 3.0,
        transcription_enabled: bool = True,
        unified_conversation: bool = False,
        burst_quiet_seconds: Optional[float] = None,
        owner_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Link an agent to Telegram with full configuration.

        Writes only the keys it is given (`AgentRegistry.update_agent` merges), so
        whatever else the agent's row holds stays.
        """
        try:
            async with self._telegram_link_lock(agent_id):
                from .dpc_agent.utils import AgentRegistry

                registry = AgentRegistry()
                agent = registry.get_agent(agent_id)
                if not agent:
                    return {"status": "error", "message": f"Agent not found: {agent_id}"}

                # Editing a paused link is not resuming it. Linking enables, and on
                # this screen the same button also saves an edit, so the paused
                # state is carried across the write and only Enable lifts it.
                stays_paused = bool(
                    agent.get("telegram_linked_at") or agent.get("telegram_bot_token")
                ) and not agent.get("telegram_enabled", False)

                try:
                    registry.link_agent_to_telegram(
                        agent_id=agent_id,
                        bot_token=bot_token,
                        chat_ids=chat_ids,
                        event_filter=event_filter,
                        max_events_per_minute=max_events_per_minute,
                        cooldown_seconds=cooldown_seconds,
                        transcription_enabled=transcription_enabled,
                        unified_conversation=unified_conversation,
                        burst_quiet_seconds=burst_quiet_seconds,
                        owner_user_id=owner_user_id,
                    )
                except ValueError as e:
                    return {"status": "error", "message": str(e)}

                if stays_paused:
                    registry.set_agent_telegram_enabled(agent_id, False)
                    await self._stop_agent_telegram_bridge(agent_id)
                    return {
                        "status": "success",
                        "message": (
                            f"Agent {agent_id} Telegram configuration updated; "
                            f"the link stays disabled"
                        ),
                        "agent_id": agent_id,
                        "chat_ids": chat_ids,
                        "telegram_enabled": False,
                    }

                dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
                if dpc_agent_provider:
                    if hasattr(dpc_agent_provider, '_managers') and agent_id in dpc_agent_provider._managers:
                        await self._restart_agent_telegram_bridge(agent_id)
                    else:
                        try:
                            await dpc_agent_provider._ensure_manager(agent_id=agent_id)
                            logger.info("Started agent manager and Telegram bridge for %s", agent_id)
                        except Exception as e:
                            logger.warning("Could not start agent manager for %s: %s", agent_id, e)

                return {
                    "status": "success",
                    "message": f"Agent {agent_id} linked to Telegram successfully",
                    "agent_id": agent_id,
                    "chat_ids": chat_ids,
                    "telegram_enabled": True,
                }
        except Exception as e:
            logger.error("Failed to link agent to Telegram: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def _start_agent_telegram_bridges(self) -> None:
        """Auto-start agent Telegram bridges on service startup."""
        try:
            from .dpc_agent.utils import AgentRegistry

            registry = AgentRegistry()
            agents = registry.list_agents()

            dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
            if not dpc_agent_provider:
                return

            for agent in agents:
                agent_id = agent.get("agent_id", "")
                if not agent_id or not agent.get("telegram_enabled", False):
                    continue
                try:
                    manager = await dpc_agent_provider._ensure_manager(agent_id=agent_id)
                    # Read the outcome rather than the attempt. The bridge reports a
                    # failed start by returning False, not by raising, so announcing
                    # success here on the way past printed "Auto-started Telegram
                    # bridge" sixteen milliseconds after the ERROR saying it had not
                    # started — and that INFO line is what anyone reads.
                    bridge = getattr(manager, "_telegram_bridge", None)
                    if bridge is None or not getattr(bridge, "_enabled", False):
                        logger.warning(
                            "Telegram bridge for agent %s did NOT come up on service startup", agent_id)
                    else:
                        logger.info("Auto-started Telegram bridge for agent %s on service startup", agent_id)
                except Exception as e:
                    logger.warning("Failed to auto-start Telegram bridge for agent %s: %s", agent_id, e)
        except Exception as e:
            logger.warning("Failed to auto-start agent Telegram bridges: %s", e)

    def _get_telegram_bridge_for_conversation(self, conversation_id: str):
        """Find the AgentTelegramBridge associated with a conversation, if any."""
        try:
            dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
            if not dpc_agent_provider or not hasattr(dpc_agent_provider, '_managers'):
                return None

            managers = dpc_agent_provider._managers

            if conversation_id in managers:
                mgr = managers[conversation_id]
                bridge = getattr(mgr, '_telegram_bridge', None)
                if bridge and bridge.is_enabled():
                    return bridge

            if conversation_id.startswith("telegram-"):
                chat_id = conversation_id[len("telegram-"):]
                for mgr in managers.values():
                    bridge = getattr(mgr, '_telegram_bridge', None)
                    if bridge and bridge.is_enabled() and chat_id in bridge.allowed_chat_ids:
                        return bridge
        except Exception as e:
            logger.debug("_get_telegram_bridge_for_conversation: %s", e)
        return None

    def _telegram_link_lock(self, agent_id: str) -> asyncio.Lock:
        """The lock that serialises everything starting or stopping this agent's bridge.

        UI commands that touch a link run as tasks and can overlap with themselves
        (local_api.slow_command). A start builds the bridge and then awaits it, so
        two overlapping starts would leave one bridge orphaned and polling, and two
        pollers on one bot token make Telegram answer 409 Conflict. A start that
        overlaps a stop could leave a bridge running for a link marked disabled.
        asyncio.Lock wakes waiters in arrival order, so the last press wins.
        This lock orders the registry writes; the bridge itself is replaced under
        the manager's _telegram_bridge_lock, which the manager's own start() takes
        too.

        Not re-entrant: a path that holds it must call only _restart_agent_telegram_bridge
        and _stop_agent_telegram_bridge, which do not take it, never another path
        that does.
        """
        lock = self._telegram_link_locks.get(agent_id)
        if lock is None:
            lock = self._telegram_link_locks[agent_id] = asyncio.Lock()
        return lock

    async def _restart_agent_telegram_bridge(self, agent_id: str) -> None:
        """Restart Telegram bridge for a running agent with new configuration.

        The caller holds _telegram_link_lock(agent_id).
        """
        dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
        if not dpc_agent_provider or not hasattr(dpc_agent_provider, '_managers'):
            return
        if agent_id not in dpc_agent_provider._managers:
            return

        agent_manager = dpc_agent_provider._managers[agent_id]

        # The manager stops the running bridge and builds the new one under its own
        # lock, which a start() still in progress takes too.
        try:
            await agent_manager._start_telegram_bridge()
            logger.info("Restarted Telegram bridge for agent %s", agent_id)
        except Exception as e:
            logger.error("Error restarting Telegram bridge for agent %s: %s", agent_id, e, exc_info=True)

    async def _stop_agent_telegram_bridge(self, agent_id: str) -> None:
        """Stop this agent's running bridge, if it has one.

        The caller holds _telegram_link_lock(agent_id).
        """
        dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
        if not dpc_agent_provider or not hasattr(dpc_agent_provider, "_managers"):
            return
        agent_manager = dpc_agent_provider._managers.get(agent_id)
        if agent_manager is None:
            return
        try:
            await agent_manager._stop_telegram_bridge()
        except Exception as e:
            logger.error(
                "Error stopping Telegram bridge for agent %s: %s", agent_id, e, exc_info=True
            )

    async def set_agent_telegram_enabled(
        self, agent_id: str, enabled: bool
    ) -> Dict[str, Any]:
        """Pause or resume an agent's Telegram link, keeping its configuration.

        The flag gates the bridge only where the bridge is built, so a live
        bridge is stopped or started here too — otherwise a pause would take
        effect on the next boot and the bot would keep answering until then.
        """
        try:
            async with self._telegram_link_lock(agent_id):
                from .dpc_agent.utils import AgentRegistry

                registry = AgentRegistry()
                if not registry.get_agent(agent_id):
                    return {"status": "error", "message": f"Agent not found: {agent_id}"}

                try:
                    registry.set_agent_telegram_enabled(agent_id, enabled)
                except ValueError as e:
                    return {"status": "error", "message": str(e)}

                if not enabled:
                    await self._stop_agent_telegram_bridge(agent_id)
                else:
                    dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
                    if dpc_agent_provider:
                        if (
                            hasattr(dpc_agent_provider, "_managers")
                            and agent_id in dpc_agent_provider._managers
                        ):
                            await self._restart_agent_telegram_bridge(agent_id)
                        else:
                            try:
                                await dpc_agent_provider._ensure_manager(agent_id=agent_id)
                            except Exception as e:
                                logger.warning(
                                    "Could not start agent manager for %s: %s", agent_id, e
                                )

                logger.info(
                    "Telegram link for agent %s is now %s",
                    agent_id, "enabled" if enabled else "disabled (configuration kept)",
                )
                return {
                    "status": "success",
                    "agent_id": agent_id,
                    "telegram_enabled": bool(enabled),
                    "message": (
                        f"Telegram link enabled for {agent_id}"
                        if enabled
                        else f"Telegram link disabled for {agent_id}; its configuration is kept"
                    ),
                }
        except Exception as e:
            logger.error(
                "Failed to change the Telegram link state for %s: %s", agent_id, e, exc_info=True
            )
            return {"status": "error", "message": str(e)}

    async def unlink_agent_telegram(self, agent_id: str) -> Dict[str, Any]:
        """Unlink an agent from Telegram (removes all Telegram configuration)."""
        try:
            async with self._telegram_link_lock(agent_id):
                from .dpc_agent.utils import AgentRegistry

                registry = AgentRegistry()
                agent = registry.get_agent(agent_id)
                if not agent:
                    return {"status": "error", "message": f"Agent not found: {agent_id}"}

                registry.unlink_agent_from_telegram(agent_id)

                await self._stop_agent_telegram_bridge(agent_id)

                return {
                    "status": "success",
                    "message": f"Agent {agent_id} unlinked from Telegram",
                }
        except Exception as e:
            logger.error("Failed to unlink agent from Telegram: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def migrate_telegram_config(self) -> Dict[str, Any]:
        """Migrate global [dpc_agent_telegram] config to per-agent config."""
        try:
            from .dpc_agent.utils import migrate_global_telegram_to_agents

            result = migrate_global_telegram_to_agents()

            if result.get("status") == "success" and result.get("migrated_count", 0) > 0:
                dpc_agent_provider = self.llm_manager.providers.get("dpc_agent")
                for agent_id in result.get("migrated_agents", []):
                    if (
                        dpc_agent_provider
                        and hasattr(dpc_agent_provider, '_managers')
                        and agent_id in dpc_agent_provider._managers
                    ):
                        async with self._telegram_link_lock(agent_id):
                            await self._restart_agent_telegram_bridge(agent_id)

            return result
        except Exception as e:
            logger.error("Failed to migrate Telegram config: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    async def get_agent_telegram_status(self, agent_id: str) -> Dict[str, Any]:
        """Get Telegram link status for an agent."""
        try:
            from .dpc_agent.utils import AgentRegistry

            registry = AgentRegistry()
            agent = registry.get_agent(agent_id)

            if not agent:
                return {"status": "error", "message": f"Agent {agent_id} not found"}

            linked_chat_id = registry.get_agent_linked_chat(agent_id)

            return {
                "status": "success",
                "agent_id": agent_id,
                "telegram_enabled": agent.get("telegram_enabled", False),
                "telegram_chat_id": linked_chat_id,
                "telegram_linked_at": agent.get("telegram_linked_at"),
            }
        except Exception as e:
            logger.error("Failed to get agent Telegram status: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}
