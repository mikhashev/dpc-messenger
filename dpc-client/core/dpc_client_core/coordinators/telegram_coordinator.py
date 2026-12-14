"""
Telegram Bridge - Bidirectional Message Translation (v0.14.0+)

This module implements the TelegramBridge coordinator that translates messages
between Telegram and DPC Messenger formats.

Key Features:
- Bidirectional message translation (Telegram ↔ DPC)
- Voice message transcription using LocalWhisperProvider
- Conversation mapping (telegram_chat_id ↔ dpc_conversation_id)
- Message routing to conversation monitors
- Two-way bridge support (forward to P2P peers)

Architecture:
- TelegramBotManager handles low-level Telegram API
- TelegramBridge translates between formats and routes messages
- TelegramIncomingHandler routes Telegram messages to DPC conversations

Message Format Translation:
    Telegram Update → DPC Message:
        {
            "message_id": 123,
            "from": {"id": 123456789, "username": "alice"},
            "text": "Hello from Telegram!"
        }
        ↓
        {
            "sender_node_id": "telegram-bot-123456789",
            "sender_name": "Alice",
            "text": "Hello from Telegram!",
            "timestamp": "2026-01-14T10:00:00Z",
            "source": "telegram",
            "telegram_chat_id": 123456789
        }

    DPC Message → Telegram:
        {
            "sender_name": "Bob",
            "text": "Hi Alice!"
        }
        ↓
        "<b>Bob</b> (DPC):\nHi Alice!"
"""

import asyncio
import logging
from pathlib import Path
from typing import Optional, Dict, Any, TYPE_CHECKING, List
from datetime import datetime, timezone

from ..action_ledger import RepeatCollapser, record_and_log
from ..telegram_format import markdown_to_telegram_html

if TYPE_CHECKING:
    from ..service import CoreService
    from ..managers.telegram_manager import TelegramBotManager

logger = logging.getLogger(__name__)


class TelegramBridge:
    """
    Bidirectional message bridge between Telegram and DPC Messenger.

    This coordinator handles:
    - Converting Telegram updates to DPC message format
    - Routing messages to conversation monitors
    - Triggering voice transcription
    - Forwarding DPC messages to Telegram
    - Managing conversation mappings

    Attributes:
        service: CoreService instance
        telegram_manager: TelegramBotManager for API access
        conversation_map: Maps telegram_chat_id → dpc_conversation_id

    Example:
        >>> bridge = TelegramBridge(service, telegram_manager)
        >>> await bridge.handle_text_message(update)  # From Telegram
        >>> await bridge.forward_dpc_to_telegram(conversation_id, "Bob", "Hello!")
    """

    def __init__(self, service: "CoreService", telegram_manager: "TelegramBotManager"):
        """
        Initialize Telegram Bridge.

        Args:
            service: CoreService instance
            telegram_manager: TelegramBotManager instance
        """
        self.service = service
        self.telegram = telegram_manager

        # Map telegram_chat_id → dpc_conversation_id
        self.conversation_map: Dict[str, str] = {}

        # Track users who have received unknown user info (rate limiting - v0.15.0)
        self._notified_unknown_users = set()
        self._denial_collapser = RepeatCollapser()

        # Load saved conversation links from settings
        self._load_conversation_links()

        logger.info("TelegramBridge initialized")

    def _get_denial_collapser(self) -> RepeatCollapser:
        collapser = self.__dict__.get("_denial_collapser")
        if collapser is None:
            collapser = RepeatCollapser()
            self._denial_collapser = collapser
        return collapser

    def flush_denial_collapser(self) -> List[Dict[str, Any]]:
        """Flush buffered repeated denial rows on shutdown."""
        return self._get_denial_collapser().flush_all()

    @staticmethod
    def _tg_caller_who(from_user: Any, chat_id: str) -> str:
        uid = getattr(from_user, "id", None) if from_user is not None else None
        return f"tg:{uid}" if uid is not None else f"tg_chat:{chat_id}"

    @staticmethod
    def _user_meta(
        from_user: Any, extra: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        meta: Dict[str, Any] = {}
        username = getattr(from_user, "username", None) if from_user is not None else None
        if isinstance(username, str) and username.strip():
            meta["username"] = username.strip()
        if extra:
            for k, v in extra.items():
                if v is not None:
                    meta[k] = v
        return meta or None

    def _record_denied(
        self,
        *,
        action: str,
        chat_id: str,
        from_user: Any = None,
        reason: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Record an unauthorized inbound message on the owner Telegram bot."""
        self._get_denial_collapser().record_and_log(
            logger,
            level=logging.WARNING,
            who=self._tg_caller_who(from_user, chat_id),
            surface="telegram",
            action=action,
            target=f"chat:{chat_id}",
            outcome="denied",
            reason=reason,
            meta=self._user_meta(from_user, meta),
        )

    def _record_action(
        self,
        *,
        action: str,
        chat_id: str,
        from_user: Any = None,
        outcome: str = "ok",
        reason: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        level: int = logging.INFO,
    ) -> None:
        """Record an allowed or errored inbound message on the owner Telegram bot."""
        record_and_log(
            logger,
            level=level,
            who=self._tg_caller_who(from_user, chat_id),
            surface="telegram",
            action=action,
            target=f"chat:{chat_id}",
            outcome=outcome,
            reason=reason,
            meta=self._user_meta(from_user, meta),
        )

    def _load_conversation_links(self):
        """Load saved conversation links from settings."""
        try:
            links_str = self.service.settings.get("telegram", "conversation_links", fallback="{}")
            if links_str:
                import json
                self.conversation_map = json.loads(links_str)
                logger.info(f"Loaded {len(self.conversation_map)} conversation links")
        except Exception as e:
            logger.warning(f"Failed to load conversation links: {e}")

    def _save_conversation_links(self):
        """Save conversation links to settings."""
        try:
            import json
            links_str = json.dumps(self.conversation_map)
            self.service.settings.set("telegram", "conversation_links", links_str)
            logger.debug(f"Saved {len(self.conversation_map)} conversation links")
        except Exception as e:
            logger.error(f"Failed to save conversation links: {e}")

    def _get_agent_for_chat(self, chat_id: str) -> Optional[str]:
        """
        Check if a Telegram chat is linked to an agent.

        Args:
            chat_id: Telegram chat ID

        Returns:
            Agent ID if linked, None otherwise
        """
        try:
            from ..dpc_agent.utils import AgentRegistry

            registry = AgentRegistry()
            # Check all agents to see if any have this chat_id linked
            for agent in registry.list_agents():
                if agent.get("telegram_enabled") and agent.get("telegram_chat_id") == chat_id:
                    return agent.get("agent_id")

            return None
        except Exception as e:
            logger.error(f"Failed to get agent for chat {chat_id}: {e}", exc_info=True)
            return None

    def _get_or_create_conversation_id(self, telegram_chat_id: str, agent_id: Optional[str] = None) -> str:
        """
        Get or create DPC conversation ID for a Telegram chat.

        This method is agent-aware: if the chat_id is linked to an agent,
        it returns an agent-specific conversation ID (agent-{agent_id}).
        Otherwise, it returns a standard Telegram conversation ID (telegram-{chat_id}).

        Args:
            telegram_chat_id: Telegram chat ID
            agent_id: Optional agent ID (for explicit agent routing)

        Returns:
            DPC conversation ID (format: agent-{agent_id} or telegram-{chat_id})
        """
        # Check if we have a mapping
        if telegram_chat_id in self.conversation_map:
            return self.conversation_map[telegram_chat_id]

        # Check if this chat is linked to an agent
        linked_agent_id = agent_id or self._get_agent_for_chat(telegram_chat_id)

        if linked_agent_id:
            # Use agent-specific conversation ID
            conversation_id = f"agent-{linked_agent_id}"
            logger.info(f"Using agent conversation ID: {telegram_chat_id} → {conversation_id} (agent: {linked_agent_id})")
        else:
            # Use standard Telegram conversation ID
            conversation_id = f"telegram-{telegram_chat_id}"
            logger.info(f"Using telegram conversation ID: {telegram_chat_id} → {conversation_id}")

        self.conversation_map[telegram_chat_id] = conversation_id
        self._save_conversation_links()

        return conversation_id

    def _get_linked_chat_id(self, conversation_id: str) -> Optional[str]:
        """
        Get Telegram chat_id for a DPC conversation.

        Args:
            conversation_id: DPC conversation ID

        Returns:
            Telegram chat_id if linked, None otherwise
        """
        # Check if this is a telegram-prefixed conversation
        if conversation_id.startswith("telegram-"):
            return conversation_id.replace("telegram-", "")

        # Check map for custom links
        for chat_id, conv_id in self.conversation_map.items():
            if conv_id == conversation_id:
                return chat_id

        return None

    def remove_conversation_link(self, telegram_chat_id: str) -> bool:
        """
        Remove a conversation link from the backend conversation_map.

        Called when user deletes a Telegram chat in the UI to prevent
        the chat from reappearing on restart.

        Args:
            telegram_chat_id: Telegram chat ID to remove

        Returns:
            True if removed, False if not found
        """
        if telegram_chat_id not in self.conversation_map:
            logger.warning(f"Conversation link {telegram_chat_id} not found, cannot remove")
            return False

        del self.conversation_map[telegram_chat_id]

        # Clean up last_update_id to prevent stale entries in config.ini
        self.service.settings.remove_telegram_last_update_id(telegram_chat_id)

        self._save_conversation_links()

        logger.info(f"Removed conversation link: {telegram_chat_id}")
        return True

    def _load_agent_context(self, agent_id: str) -> Dict[str, Any]:
        """
        Load agent's memory and context files.

        Args:
            agent_id: Agent ID

        Returns:
            Dict with agent context (identity, scratchpad, etc.)
        """
        try:
            from ..dpc_agent.utils import get_agent_root
            from ..dpc_agent.memory import Memory

            agent_root = get_agent_root(agent_id)
            memory = Memory(agent_root=agent_root)

            # Load agent's memory files
            context = {
                "agent_id": agent_id,
                "identity": memory.read_file("memory/identity.md") or "",
                "scratchpad": memory.read_file("memory/scratchpad.md") or "",
                "dialogue_summary": memory.read_file("memory/dialogue_summary.md") or "",
            }

            logger.debug(f"Loaded context for agent {agent_id}")
            return context

        except Exception as e:
            logger.error(f"Failed to load agent context for {agent_id}: {e}", exc_info=True)
            return {}

    async def _send_unknown_user_info(self, chat_id: str, from_user):
        """Send helpful message to unknown user with their chat_id (v0.15.0)."""
        sender_name = from_user.full_name or from_user.username or f"User_{chat_id}"
        username = from_user.username if from_user.username else "N/A"

        # Get bot owner contact from settings
        owner_contact = self.service.settings.get_telegram_owner_contact()

        # Check for custom access denied message
        custom_message = self.service.settings.get_telegram_access_denied_message()
        if custom_message:
            # Use custom message with placeholders
            message = custom_message.format(
                user_name=sender_name,
                user_id=chat_id,
                username=username,
                owner_contact=owner_contact or "the bot owner"
            )
        else:
            # Use default message
            if owner_contact:
                # Enhanced message with owner contact info
                message = (
                    f"⚠️ <b>Access Denied</b>\n\n"
                    f"Hello {sender_name}!\n\n"
                    f"Your Telegram User ID is: <code>{chat_id}</code>\n"
                    f"Username: @{username}\n\n"
                    f"This is a private bot. To request access:\n"
                    f"<b>Contact the bot owner:</b>\n{owner_contact}\n\n"
                    f"Please send your User ID above to request access."
                )
            else:
                # Default message without owner contact
                message = (
                    f"⚠️ <b>Access Denied</b>\n\n"
                    f"Hello {sender_name}!\n\n"
                    f"Your Telegram User ID is: <code>{chat_id}</code>\n"
                    f"Username: @{username}\n\n"
                    f"This is a private bot. To be granted access:\n"
                    f"1. Send your User ID (above) to the bot owner\n"
                    f"2. Wait for the bot owner to add you to the whitelist\n"
                    f"3. Try sending your message again"
                )

        await self.telegram.send_message(
            chat_id,
            message,
            parse_mode='HTML',
            skip_whitelist_check=True  # Bypass whitelist for system messages to unknown users
        )

    async def handle_text_message(self, update, context):
        """
        Handle incoming text message from Telegram.

        This is called by the TelegramBotManager when a text message is received.

        Args:
            update: Telegram Update object
            context: Telegram Context object
        """
        chat_id = "unknown"
        from_user = None
        try:
            # Extract message data
            message = update.message
            chat_id = str(message.chat_id)
            text = message.text
            message_id = message.message_id
            from_user = message.from_user

            # Whitelist check — silent drop for unauthorized users (no reply, no confirmation bot is alive)
            if not self.telegram.is_allowed(chat_id):
                self._record_denied(
                    action="owner_message_text",
                    chat_id=chat_id,
                    from_user=from_user,
                    reason="chat_not_allowed",
                )
                return

            # Get sender info
            sender_name = from_user.full_name or from_user.username or f"User_{chat_id}"

            # Get or create conversation (agent-aware)
            conversation_id = self._get_or_create_conversation_id(chat_id)

            # Check if this is an agent conversation
            agent_context = None
            if conversation_id.startswith("agent-"):
                agent_id = conversation_id.replace("agent-", "")
                agent_context = self._load_agent_context(agent_id)
                logger.info(f"Routing message to agent {agent_id} with context")

            # Convert to DPC message format
            dpc_message = {
                "sender_node_id": f"telegram-bot-{chat_id}",
                "sender_name": sender_name,
                "text": text,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "source": "telegram",
                "telegram_chat_id": chat_id,
                "telegram_message_id": message_id
            }

            # Add agent context if available
            if agent_context:
                dpc_message["agent_context"] = agent_context

            # Get or create conversation monitor
            from ..conversation_monitor import ConversationMonitor, Message as ConvMessage

            monitor = self.service.conversation_monitors.get(conversation_id)
            if not monitor:
                monitor = ConversationMonitor(
                    conversation_id=conversation_id,
                    participants=[{"node_id": f"telegram-bot-{chat_id}", "name": sender_name}],  # Single participant for Telegram chats
                    llm_manager=self.service.llm_manager,
                    knowledge_threshold=0.7,
                    settings=self.service.settings,
                    ai_query_func=self.service.send_ai_query,
                    auto_detect=False,
                    instruction_set_name=self.service.instruction_set.default,
                    display_name=sender_name,
                )
                self.service.conversation_monitors[conversation_id] = monitor

            # Create Message object
            # Use original Telegram message date for timestamp (v0.15.3)
            # message.date is already a datetime.datetime object from Telegram Bot API
            # Convert to ISO string for JSON serialization
            msg_timestamp = message.date.replace(tzinfo=timezone.utc).isoformat()
            conv_message = ConvMessage(
                message_id=f"telegram-{message_id}",
                conversation_id=conversation_id,
                sender_node_id=dpc_message["sender_node_id"],
                sender_name=sender_name,
                text=text,
                timestamp=msg_timestamp
            )

            # Add to monitor buffer
            await monitor.on_message(conv_message)

            # Broadcast to UI
            await self.service.local_api.broadcast_event("telegram_message_received", {
                "conversation_id": conversation_id,
                "telegram_chat_id": chat_id,
                "sender_name": sender_name,
                "text": text,
                "timestamp": dpc_message["timestamp"]
            })

            # Forward to P2P peers if enabled
            if self.telegram.bridge_to_p2p:
                await self._forward_to_p2p_peers(conversation_id, dpc_message)

            # If this conversation is linked to a DPC agent, process the message
            # through the agent and send the response back to Telegram.
            if conversation_id.startswith("agent-"):
                agent_id = conversation_id[len("agent-"):]  # e.g. "agent_001"
                try:
                    dpc_agent_provider = self.service.llm_manager.providers.get("dpc_agent")
                    if dpc_agent_provider:
                        await dpc_agent_provider._ensure_manager(agent_id=agent_id)
                        agent_manager = dpc_agent_provider.get_manager(agent_id)
                        if agent_manager:
                            logger.info(f"Forwarding Telegram message to agent {agent_id}")
                            # A person wrote: a new CC<->agent chain for this conversation.
                            self.service.reset_cc_agent_chain(agent_id)
                            # Never the owner's turn from this bot: the owner's own is
                            # told apart only by an agent's telegram_owner_user_id, on
                            # its own bot (agent_telegram_bridge); this one runs on the
                            # global [telegram] config and has no such key, which
                            # follows from the per-agent key (Mike's call, 2026-11-07).
                            response = await agent_manager.process_message(
                                message=text,
                                conversation_id=agent_id,
                                include_context=True,
                                message_source="telegram",
                            )
                            if response:
                                # The agent writes Markdown; the main bot sends HTML.
                                await self.telegram.send_message(
                                    chat_id, markdown_to_telegram_html(response))
                            # Broadcast updated history to UI so the chat panel reflects
                            # the Telegram exchange in real time (mirrors agent_telegram_bridge._broadcast_history_to_ui)
                            try:
                                history_result = await self.service.get_conversation_history(agent_id)
                                messages = history_result.get("messages", [])
                                monitor = agent_manager._agent_monitors.get(agent_id)
                                tokens_used = monitor.current_token_count if monitor else 0
                                token_limit = monitor.token_limit if monitor else 0
                                # messages is the newest page; message_count stays the
                                # whole live history's, as in the answer it came from.
                                await self.service.local_api.broadcast_event("agent_history_updated", {
                                    "conversation_id": agent_id,
                                    "messages": messages,
                                    "message_count": history_result.get("message_count", len(messages)),
                                    "tokens_used": tokens_used,
                                    "token_limit": token_limit,
                                    "thinking": None,
                                })
                                logger.debug(f"Broadcast {len(messages)} messages to UI for agent {agent_id}")
                            except Exception as broadcast_err:
                                logger.warning(f"Failed to broadcast agent history to UI for {agent_id}: {broadcast_err}")
                        else:
                            logger.warning(f"Agent manager not available for {agent_id}")
                    else:
                        logger.warning("dpc_agent provider not configured — cannot route to agent")
                except Exception as agent_err:
                    logger.error(f"Error forwarding Telegram message to agent {agent_id}: {agent_err}", exc_info=True)
                    await self.telegram.send_message(chat_id, f"⚠️ Agent error: {agent_err}")

            logger.info("Processed Telegram text message from %s (%d chars)", chat_id, len(text or ""))
            self._record_action(
                action="owner_message_text",
                chat_id=chat_id,
                from_user=from_user,
                outcome="ok",
                meta={
                    "conversation_id": conversation_id,
                    "telegram_message_id": message_id,
                    "chars": len(text or ""),
                },
            )

            # Track update_id for history recovery
            update_id_to_track = update.update_id if hasattr(update, 'update_id') else message_id
            self.service.settings.set_telegram_last_update_id(chat_id, update_id_to_track)

        except Exception as e:
            self._record_action(
                action="owner_message_text",
                chat_id=chat_id,
                from_user=from_user,
                outcome="error",
                reason=type(e).__name__,
                level=logging.WARNING,
            )
            logger.error(f"Error handling Telegram text message: {e}", exc_info=True)

    async def _transcribe_voice_and_notify(
        self, chat_id: str, voice_path: Path, voice_provider_alias: Optional[str]
    ) -> tuple:
        """Transcribe a downloaded voice file and notify Telegram on failure.

        Split out of `handle_voice_message` so the model-not-cached branch is
        unit-testable without the rest of the handler's conversation-monitor
        plumbing. It reads the structural `model_not_cached` field
        `transcribe_audio` returns, not the message text (finding D,
        2026-09-24) — a reworded sentence must not change which branch fires.

        Returns `(transcription_text, transcription_provider)`, both None when
        transcription is not configured or failed (the failure was already
        sent to the chat).
        """
        if not voice_provider_alias:
            logger.warning("No voice provider configured, skipping transcription")
            return None, None

        try:
            # Read file and encode as base64
            import base64
            with open(voice_path, "rb") as f:
                audio_data = f.read()
                audio_base64 = base64.b64encode(audio_data).decode("utf-8")

            # Transcribe using service method (handles provider selection)
            # v0.15.4: Pass provider_alias to respect voice_provider setting from providers.json
            transcription_result = await self.service.transcribe_audio(
                audio_base64=audio_base64,
                mime_type="audio/ogg",
                provider_alias=voice_provider_alias
            )

            if transcription_result.get("status") == "error":
                # transcribe_audio already turned a ModelNotCachedError into
                # a plain sentence naming the app, not a UI dialog Telegram
                # has none of — pass it through as-is. The dict's
                # `model_not_cached` field (not the wording) is what the
                # except block below branches on.
                not_cached_error = RuntimeError(
                    transcription_result.get("error", "transcription failed")
                )
                not_cached_error.model_not_cached = transcription_result.get("model_not_cached")
                raise not_cached_error

            transcription_text = transcription_result.get("text", "")
            transcription_provider = transcription_result.get("provider", "unknown")

            logger.info(f"Transcribed voice message ({len(transcription_text)} chars, provider: {transcription_provider})")

            # Send transcription back to Telegram (v0.15.0 - re-enabled)
            await self.telegram.send_message(
                chat_id,
                f"📝 Transcription:\n{transcription_text}"
            )
            return transcription_text, transcription_provider

        except Exception as e:
            logger.error(f"Failed to transcribe voice message: {e}", exc_info=True)

            # v0.15.4: Notify Telegram user of transcription failure
            try:
                error_msg = str(e)
                if "VRAM" in error_msg or "memory" in error_msg.lower() or "CUDA" in error_msg:
                    await self.telegram.send_message(
                        chat_id,
                        "⚠️ Transcription failed: GPU memory error. Try a shorter voice message."
                    )
                elif getattr(e, "model_not_cached", None):
                    # The model-not-cached sentence from transcribe_audio; short
                    # and self-contained, sent whole rather than cut at 100 chars.
                    await self.telegram.send_message(chat_id, f"⚠️ {error_msg}")
                else:
                    # Cap unknown errors so a verbose traceback string doesn't
                    # flood the chat, but cut at a word boundary.
                    display_error = error_msg if len(error_msg) <= 100 else error_msg[:100].rsplit(" ", 1)[0] + "…"
                    await self.telegram.send_message(
                        chat_id,
                        f"⚠️ Transcription failed: {display_error}"
                    )
            except Exception as notify_error:
                logger.error(f"Failed to notify Telegram user of transcription error: {notify_error}")
            return None, None

    async def handle_voice_message(self, update, context):
        """
        Handle incoming voice message from Telegram with transcription.

        Flow:
        1. Download voice file from Telegram
        2. Save to ~/.dpc/conversations/telegram-{chat_id}/files/
        3. Transcribe using LocalWhisperProvider
        4. Send transcription back to Telegram
        5. Create voice attachment in DPC

        Args:
            update: Telegram Update object
            context: Telegram Context object
        """
        chat_id = "unknown"
        from_user = None
        try:
            message = update.message
            voice = message.voice
            chat_id = str(message.chat_id)
            from_user = message.from_user

            # Whitelist check — silent drop
            if not self.telegram.is_allowed(chat_id):
                self._record_denied(
                    action="owner_message_voice",
                    chat_id=chat_id,
                    from_user=from_user,
                    reason="chat_not_allowed",
                )
                return

            # Get voice metadata
            duration = voice.duration
            file_size = voice.file_size
            file_id = voice.file_id

            logger.info(f"Received voice message from {chat_id} (duration: {duration}s, size: {file_size} bytes)")

            # Get or create conversation
            conversation_id = self._get_or_create_conversation_id(chat_id)

            # Download voice file
            voice_filename = f"telegram_voice_{message.message_id}.ogg"
            from dpc_protocol.paths import dpc_home
            voice_dir = dpc_home() / "conversations" / conversation_id / "files"
            voice_dir.mkdir(parents=True, exist_ok=True)
            voice_path = voice_dir / voice_filename

            # Download from Telegram
            from telegram import Bot
            bot: Bot = self.telegram.application.bot
            file = await self._fetch_voice_with_retry(bot, file_id, voice_path, message)
            if file is None:
                self._record_action(
                    action="owner_message_voice",
                    chat_id=chat_id,
                    from_user=from_user,
                    outcome="error",
                    reason="download_failed",
                    meta={
                        "conversation_id": conversation_id,
                        "telegram_message_id": message.message_id,
                        "duration": duration,
                        "file_size": file_size,
                    },
                    level=logging.WARNING,
                )
                return
            logger.info(f"Downloaded voice file to {voice_path}")

            # Transcribe if enabled
            transcription_text = None
            transcription_provider = None

            if self.telegram.transcription_enabled:
                voice_provider_alias = self.service.llm_manager.voice_provider
                transcription_text, transcription_provider = await self._transcribe_voice_and_notify(
                    chat_id, voice_path, voice_provider_alias
                )

            # Create voice attachment
            from ..conversation_monitor import Message as ConvMessage

            sender_name = message.from_user.full_name or message.from_user.username or f"User_{chat_id}"

            voice_attachment = {
                "type": "voice",
                "filename": voice_filename,
                "file_path": str(voice_path),
                "size_bytes": file_size,
                "voice_metadata": {
                    "duration_seconds": duration,
                    "sample_rate": 48000,  # Telegram default
                    "channels": 1,
                    "codec": "opus",
                    "recorded_at": datetime.now(timezone.utc).isoformat()
                },
                # Same {text, provider} shape the player reads for a DPC 1:1
                # voice message; a plain string rendered as an empty box.
                "transcription": (
                    {"text": transcription_text, "provider": transcription_provider or "unknown"}
                    if transcription_text else None
                ),
                "transcription_provider": transcription_provider,
                "source": "telegram",
                "telegram_message_id": message.message_id
            }

            # Get or create conversation monitor
            monitor = self.service.conversation_monitors.get(conversation_id)
            if not monitor:
                from ..conversation_monitor import ConversationMonitor
                monitor = ConversationMonitor(
                    conversation_id=conversation_id,
                    participants=[{"node_id": f"telegram-bot-{chat_id}", "name": sender_name}],  # Single participant for Telegram chats
                    llm_manager=self.service.llm_manager,
                    knowledge_threshold=0.7,
                    settings=self.service.settings,
                    ai_query_func=self.service.send_ai_query,
                    auto_detect=False,
                    instruction_set_name=self.service.instruction_set.default,
                    display_name=sender_name,
                )
                self.service.conversation_monitors[conversation_id] = monitor

            # Create message with voice attachment
            # NOTE: Include transcription in message text for knowledge extraction (v0.15.1+)
            # Transcription is also shown in VoicePlayer attachment for UI
            message_text = transcription_text if transcription_text else "Voice message"
            # Use original Telegram message date for timestamp (v0.15.3)
            # message.date is already a datetime.datetime object from Telegram Bot API
            # Convert to ISO string for JSON serialization
            msg_timestamp = message.date.replace(tzinfo=timezone.utc).isoformat()
            conv_message = ConvMessage(
                message_id=f"telegram-voice-{message.message_id}",
                conversation_id=conversation_id,
                sender_node_id=f"telegram-bot-{chat_id}",
                sender_name=sender_name,
                text=message_text,
                timestamp=msg_timestamp
            )
            conv_message.attachment_transfer_id = f"telegram-{message.message_id}"
            conv_message.attachments = [voice_attachment]

            # Add to monitor
            await monitor.on_message(conv_message)

            # Broadcast to UI
            await self.service.local_api.broadcast_event("telegram_voice_received", {
                "conversation_id": conversation_id,
                "telegram_chat_id": chat_id,
                "sender_name": sender_name,
                # The id and time of the stored copy, so the UI replaces it
                # instead of drawing a second entry beside it.
                "message_id": conv_message.message_id,
                "timestamp": msg_timestamp,
                "filename": voice_filename,
                "file_path": str(voice_path),  # Include actual file path for playback
                "duration_seconds": duration,
                "transcription": transcription_text,
                "transcription_provider": transcription_provider
            })

            logger.info(f"Processed Telegram voice message from {chat_id}")
            self._record_action(
                action="owner_message_voice",
                chat_id=chat_id,
                from_user=from_user,
                outcome="ok",
                meta={
                    "conversation_id": conversation_id,
                    "telegram_message_id": message.message_id,
                    "duration": duration,
                    "file_size": file_size,
                },
            )

            # Track update_id for history recovery
            update_id_to_track = update.update_id if hasattr(update, 'update_id') else message.message_id
            self.service.settings.set_telegram_last_update_id(chat_id, update_id_to_track)

        except Exception as e:
            self._record_action(
                action="owner_message_voice",
                chat_id=chat_id,
                from_user=from_user,
                outcome="error",
                reason=type(e).__name__,
                level=logging.WARNING,
            )
            logger.error(f"Error handling Telegram voice message: {e}", exc_info=True)


    # python-telegram-bot defaults to a 5 s connect timeout and 5 s read. A
    # voice message arrived at 22:46:07 on 2026-08-24 and `get_file` gave up at
    # 22:46:13 with a TLS handshake that never completed — six seconds, one
    # failed connection, nothing else wrong on the wire that minute: the
    # getUpdates poll had delivered the message seconds earlier and no other
    # request failed in the whole window. The box was pinned at the time. Five
    # seconds is simply not enough headroom on a busy machine, and the person
    # who recorded the voice got silence.
    VOICE_FETCH_TIMEOUT = 30.0
    VOICE_FETCH_ATTEMPTS = 3

    async def _fetch_voice_with_retry(self, bot, file_id, voice_path, message):
        """Get the voice file, with headroom and a retry — and tell the sender if not.

        Returns the telegram File on success and None when it gave up, having
        already said so in the chat. Silence was the old behaviour: the failure
        went to a log line nobody was reading and the sender waited for a
        transcription that was never coming.
        """
        import asyncio as _asyncio

        last_error = None
        for attempt in range(1, self.VOICE_FETCH_ATTEMPTS + 1):
            try:
                file = await bot.get_file(
                    file_id,
                    read_timeout=self.VOICE_FETCH_TIMEOUT,
                    connect_timeout=self.VOICE_FETCH_TIMEOUT,
                )
                await file.download_to_drive(
                    voice_path,
                    read_timeout=self.VOICE_FETCH_TIMEOUT,
                    connect_timeout=self.VOICE_FETCH_TIMEOUT,
                )
                if attempt > 1:
                    logger.info("Voice file fetched on attempt %d", attempt)
                return file
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Voice fetch attempt %d of %d failed: %s: %s",
                    attempt, self.VOICE_FETCH_ATTEMPTS, type(exc).__name__, exc,
                )
                if attempt < self.VOICE_FETCH_ATTEMPTS:
                    await _asyncio.sleep(2 * attempt)

        logger.error(
            "Could not fetch the voice file after %d attempts: %s",
            self.VOICE_FETCH_ATTEMPTS, last_error,
        )
        try:
            await message.reply_text(
                "Не смог забрать голосовое из Telegram — соединение не установилось. "
                "Отправь ещё раз, пожалуйста."
            )
        except Exception as reply_error:
            logger.warning("Could not tell the sender the fetch failed: %s", reply_error)
        return None

    async def handle_photo_message(self, update, context):
        """
        Handle incoming photo message from Telegram.

        Downloads the photo and creates an image attachment in the DPC conversation.
        """
        chat_id = "unknown"
        from_user = None
        try:
            message = update.message
            photo = message.photo[-1]  # Get largest size
            chat_id = str(message.chat_id)
            from_user = message.from_user

            # Whitelist check — silent drop
            if not self.telegram.is_allowed(chat_id):
                self._record_denied(
                    action="owner_message_photo",
                    chat_id=chat_id,
                    from_user=from_user,
                    reason="chat_not_allowed",
                )
                return

            # Get or create conversation
            conversation_id = self._get_or_create_conversation_id(chat_id)

            # Download photo
            photo_filename = f"telegram_photo_{message.message_id}.jpg"
            from dpc_protocol.paths import dpc_home
            photo_dir = dpc_home() / "conversations" / conversation_id / "files"
            photo_dir.mkdir(parents=True, exist_ok=True)
            photo_path = photo_dir / photo_filename

            from telegram import Bot
            bot: Bot = self.telegram.application.bot
            file = await bot.get_file(photo.file_id)
            await file.download_to_drive(photo_path)

            logger.info(f"Downloaded photo to {photo_path}")

            # Create image attachment
            sender_name = message.from_user.full_name or message.from_user.username or f"User_{chat_id}"
            file_size = photo.file_size or photo_path.stat().st_size

            image_attachment = {
                "type": "image",
                "filename": photo_filename,
                "file_path": str(photo_path),
                "size_bytes": file_size,
                "mime_type": "image/jpeg",
                "source": "telegram",
                "telegram_message_id": message.message_id
            }

            # Get or create monitor
            from ..conversation_monitor import ConversationMonitor, Message as ConvMessage
            monitor = self.service.conversation_monitors.get(conversation_id)
            if not monitor:
                monitor = ConversationMonitor(
                    conversation_id=conversation_id,
                    participants=[{"node_id": f"telegram-bot-{chat_id}", "name": sender_name}],
                    llm_manager=self.service.llm_manager,
                    knowledge_threshold=0.7,
                    settings=self.service.settings,
                    ai_query_func=self.service.send_ai_query,
                    auto_detect=False,
                    instruction_set_name=self.service.instruction_set.default,
                    display_name=sender_name,
                )
                self.service.conversation_monitors[conversation_id] = monitor

            # Create message
            caption = message.caption or "Image"
            # Use original Telegram message date for timestamp (v0.15.3)
            # message.date is already a datetime.datetime object from Telegram Bot API
            # Convert to ISO string for JSON serialization
            msg_timestamp = message.date.replace(tzinfo=timezone.utc).isoformat()
            conv_message = ConvMessage(
                message_id=f"telegram-photo-{message.message_id}",
                conversation_id=conversation_id,
                sender_node_id=f"telegram-bot-{chat_id}",
                sender_name=sender_name,
                text=caption,
                timestamp=msg_timestamp
            )
            conv_message.attachments = [image_attachment]

            # Add to monitor
            await monitor.on_message(conv_message)

            # Broadcast to UI
            await self.service.local_api.broadcast_event("telegram_image_received", {
                "conversation_id": conversation_id,
                "telegram_chat_id": chat_id,
                "sender_name": sender_name,
                "message_id": conv_message.message_id,
                "timestamp": msg_timestamp,
                "filename": photo_filename,
                "file_path": str(photo_path),
                "caption": caption
            })

            logger.info(f"Processed Telegram photo from {chat_id}")
            self._record_action(
                action="owner_message_photo",
                chat_id=chat_id,
                from_user=from_user,
                outcome="ok",
                meta={
                    "conversation_id": conversation_id,
                    "telegram_message_id": message.message_id,
                    "file_size": file_size,
                    "has_caption": bool(message.caption),
                },
            )

            # Track update_id for history recovery
            update_id_to_track = update.update_id if hasattr(update, 'update_id') else message.message_id
            self.service.settings.set_telegram_last_update_id(chat_id, update_id_to_track)

        except Exception as e:
            self._record_action(
                action="owner_message_photo",
                chat_id=chat_id,
                from_user=from_user,
                outcome="error",
                reason=type(e).__name__,
                level=logging.WARNING,
            )
            logger.error(f"Error handling Telegram photo: {e}", exc_info=True)

    async def handle_document_message(self, update, context):
        """
        Handle incoming document/file message from Telegram.

        Downloads the file and creates a file attachment in the DPC conversation.
        """
        chat_id = "unknown"
        from_user = None
        try:
            message = update.message
            document = message.document
            chat_id = str(message.chat_id)
            from_user = message.from_user

            # Whitelist check — silent drop
            if not self.telegram.is_allowed(chat_id):
                self._record_denied(
                    action="owner_message_document",
                    chat_id=chat_id,
                    from_user=from_user,
                    reason="chat_not_allowed",
                )
                return

            # Get or create conversation
            conversation_id = self._get_or_create_conversation_id(chat_id)

            # Get file extension from mime type or filename
            import mimetypes
            filename = document.file_name or f"telegram_document_{message.message_id}"
            mime_type = document.mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

            # Download document
            from dpc_protocol.paths import dpc_home
            file_dir = dpc_home() / "conversations" / conversation_id / "files"
            file_dir.mkdir(parents=True, exist_ok=True)
            file_path = file_dir / filename

            from telegram import Bot
            bot: Bot = self.telegram.application.bot
            file = await bot.get_file(document.file_id)
            await file.download_to_drive(file_path)

            logger.info(f"Downloaded document to {file_path}")

            # Create file attachment
            sender_name = message.from_user.full_name or message.from_user.username or f"User_{chat_id}"
            file_size = document.file_size or file_path.stat().st_size

            file_attachment = {
                "type": "file",
                "filename": filename,
                "file_path": str(file_path),
                "size_bytes": file_size,
                "mime_type": mime_type,
                "source": "telegram",
                "telegram_message_id": message.message_id
            }

            # Get or create monitor
            from ..conversation_monitor import ConversationMonitor, Message as ConvMessage
            monitor = self.service.conversation_monitors.get(conversation_id)
            if not monitor:
                monitor = ConversationMonitor(
                    conversation_id=conversation_id,
                    participants=[{"node_id": f"telegram-bot-{chat_id}", "name": sender_name}],
                    llm_manager=self.service.llm_manager,
                    knowledge_threshold=0.7,
                    settings=self.service.settings,
                    ai_query_func=self.service.send_ai_query,
                    auto_detect=False,
                    instruction_set_name=self.service.instruction_set.default,
                    display_name=sender_name,
                )
                self.service.conversation_monitors[conversation_id] = monitor

            # Create message
            caption = message.caption or filename
            # Use original Telegram message date for timestamp (v0.15.3)
            # message.date is already a datetime.datetime object from Telegram Bot API
            # Convert to ISO string for JSON serialization
            msg_timestamp = message.date.replace(tzinfo=timezone.utc).isoformat()
            conv_message = ConvMessage(
                message_id=f"telegram-document-{message.message_id}",
                conversation_id=conversation_id,
                sender_node_id=f"telegram-bot-{chat_id}",
                sender_name=sender_name,
                text=caption,
                timestamp=msg_timestamp
            )
            conv_message.attachments = [file_attachment]

            # Add to monitor
            await monitor.on_message(conv_message)

            # Broadcast to UI
            await self.service.local_api.broadcast_event("telegram_file_received", {
                "conversation_id": conversation_id,
                "telegram_chat_id": chat_id,
                "sender_name": sender_name,
                "message_id": conv_message.message_id,
                "timestamp": msg_timestamp,
                "filename": filename,
                "file_path": str(file_path),
                "caption": caption,
                "mime_type": mime_type,
                "size_bytes": file_size
            })

            logger.info(f"Processed Telegram document from {chat_id}")
            self._record_action(
                action="owner_message_document",
                chat_id=chat_id,
                from_user=from_user,
                outcome="ok",
                meta={
                    "conversation_id": conversation_id,
                    "telegram_message_id": message.message_id,
                    "filename": filename,
                    "file_size": file_size,
                },
            )

            # Track update_id for history recovery
            update_id_to_track = update.update_id if hasattr(update, 'update_id') else message.message_id
            self.service.settings.set_telegram_last_update_id(chat_id, update_id_to_track)

        except Exception as e:
            self._record_action(
                action="owner_message_document",
                chat_id=chat_id,
                from_user=from_user,
                outcome="error",
                reason=type(e).__name__,
                level=logging.WARNING,
            )
            logger.error(f"Error handling Telegram document: {e}", exc_info=True)

    async def handle_video_message(self, update, context):
        """
        Handle incoming video message from Telegram.

        Downloads the video and creates a file attachment in the DPC conversation.
        """
        chat_id = "unknown"
        from_user = None
        try:
            message = update.message
            video = message.video
            chat_id = str(message.chat_id)
            from_user = message.from_user

            # Whitelist check — silent drop
            if not self.telegram.is_allowed(chat_id):
                self._record_denied(
                    action="owner_message_video",
                    chat_id=chat_id,
                    from_user=from_user,
                    reason="chat_not_allowed",
                )
                return

            # Get or create conversation
            conversation_id = self._get_or_create_conversation_id(chat_id)

            # Get file info
            filename = video.file_name or f"telegram_video_{message.message_id}.{self._get_video_extension(video.mime_type)}"
            mime_type = video.mime_type or "video/mp4"

            # Download video
            from dpc_protocol.paths import dpc_home
            file_dir = dpc_home() / "conversations" / conversation_id / "files"
            file_dir.mkdir(parents=True, exist_ok=True)
            file_path = file_dir / filename

            from telegram import Bot
            bot: Bot = self.telegram.application.bot
            file = await bot.get_file(video.file_id)
            await file.download_to_drive(file_path)

            logger.info(f"Downloaded video to {file_path}")

            # Create file attachment
            sender_name = message.from_user.full_name or message.from_user.username or f"User_{chat_id}"
            file_size = video.file_size or file_path.stat().st_size

            video_attachment = {
                "type": "file",
                "filename": filename,
                "file_path": str(file_path),
                "size_bytes": file_size,
                "mime_type": mime_type,
                "source": "telegram",
                "telegram_message_id": message.message_id
            }

            # Get or create monitor
            from ..conversation_monitor import ConversationMonitor, Message as ConvMessage
            monitor = self.service.conversation_monitors.get(conversation_id)
            if not monitor:
                monitor = ConversationMonitor(
                    conversation_id=conversation_id,
                    participants=[{"node_id": f"telegram-bot-{chat_id}", "name": sender_name}],
                    llm_manager=self.service.llm_manager,
                    knowledge_threshold=0.7,
                    settings=self.service.settings,
                    ai_query_func=self.service.send_ai_query,
                    auto_detect=False,
                    instruction_set_name=self.service.instruction_set.default,
                    display_name=sender_name,
                )
                self.service.conversation_monitors[conversation_id] = monitor

            # Create message
            caption = message.caption or f"Video ({video.duration}s)"
            # Use original Telegram message date for timestamp (v0.15.3)
            # message.date is already a datetime.datetime object from Telegram Bot API
            # Convert to ISO string for JSON serialization
            msg_timestamp = message.date.replace(tzinfo=timezone.utc).isoformat()
            conv_message = ConvMessage(
                message_id=f"telegram-video-{message.message_id}",
                conversation_id=conversation_id,
                sender_node_id=f"telegram-bot-{chat_id}",
                sender_name=sender_name,
                text=caption,
                timestamp=msg_timestamp
            )
            conv_message.attachments = [video_attachment]

            # Add to monitor
            await monitor.on_message(conv_message)

            # Broadcast to UI
            await self.service.local_api.broadcast_event("telegram_file_received", {
                "conversation_id": conversation_id,
                "telegram_chat_id": chat_id,
                "sender_name": sender_name,
                "message_id": conv_message.message_id,
                "timestamp": msg_timestamp,
                "filename": filename,
                "file_path": str(file_path),
                "caption": caption,
                "mime_type": mime_type,
                "size_bytes": file_size
            })

            logger.info(f"Processed Telegram video from {chat_id}")
            self._record_action(
                action="owner_message_video",
                chat_id=chat_id,
                from_user=from_user,
                outcome="ok",
                meta={
                    "conversation_id": conversation_id,
                    "telegram_message_id": message.message_id,
                    "filename": filename,
                    "file_size": file_size,
                },
            )

            # Track update_id for history recovery
            update_id_to_track = update.update_id if hasattr(update, 'update_id') else message.message_id
            self.service.settings.set_telegram_last_update_id(chat_id, update_id_to_track)

        except Exception as e:
            self._record_action(
                action="owner_message_video",
                chat_id=chat_id,
                from_user=from_user,
                outcome="error",
                reason=type(e).__name__,
                level=logging.WARNING,
            )
            logger.error(f"Error handling Telegram video: {e}", exc_info=True)

    def _get_video_extension(self, mime_type: Optional[str]) -> str:
        """Get file extension from video mime type."""
        extensions = {
            "video/mp4": "mp4",
            "video/quicktime": "mov",
            "video/x-msvideo": "avi",
            "video/x-matroska": "mkv",
            "video/webm": "webm"
        }
        return extensions.get(mime_type, "mp4")

    async def forward_dpc_to_telegram(
        self,
        conversation_id: str,
        sender_name: str,
        text: str,
        attachments: Optional[List[Dict]] = None
    ):
        """
        Forward DPC message to linked Telegram chat.

        Args:
            conversation_id: DPC conversation ID
            sender_name: Sender's display name
            text: Message text
            attachments: Optional list of attachments (voice, images, etc.)
        """
        try:
            # Get linked Telegram chat
            telegram_chat_id = self._get_linked_chat_id(conversation_id)
            if not telegram_chat_id:
                logger.debug(f"No Telegram chat linked for conversation {conversation_id}")
                return

            # Format message for Telegram
            message = f"👤 <b>{sender_name}</b> (DPC):\n{text}"

            # Send text message
            await self.telegram.send_message(telegram_chat_id, message)

            # Handle attachments
            if attachments:
                for attachment in attachments:
                    if attachment.get("type") == "voice":
                        # Send voice file
                        file_path = Path(attachment.get("file_path", ""))
                        if file_path.exists():
                            caption = f"🎤 Voice from {sender_name}"
                            duration = attachment.get("voice_metadata", {}).get("duration_seconds")
                            await self.telegram.send_voice(
                                telegram_chat_id,
                                file_path,
                                caption=caption,
                                duration=duration
                            )

            logger.info(f"Forwarded DPC message to Telegram chat {telegram_chat_id}")

        except Exception as e:
            logger.error(f"Error forwarding to Telegram: {e}", exc_info=True)

    async def _forward_to_p2p_peers(self, conversation_id: str, message: Dict[str, Any]):
        """
        Forward Telegram message to P2P peers (if bridge_to_p2p enabled).

        CURRENT LIMITATION (v0.15.0):
        This implementation sends N separate 1:1 messages to each peer, creating
        individual conversations instead of a group chat. This means:
        - Each peer gets their own separate thread
        - No cross-peer visibility (Peer A can't see Peer B received the message)
        - Responses go to the bridge owner, not the group
        - Inefficient: O(n) network cost instead of O(1)

        FUTURE ENHANCEMENT (Group Chat Phase):
        When DPC implements multiparty conversations (see session_manager.py),
        this should be refactored to:
        - Send to a DPC group chat instead of individual peers
        - Use a dedicated TELEGRAM_FORWARD DPTP command with metadata
        - Include original Telegram sender attribution
        - Single message with O(1) network cost
        - Proper threading and reply handling

        Configuration needed for groups:
        [telegram]
        bridge_to_p2p = true
        bridge_target_type = group  # or "all_peers" for current behavior
        bridge_target_group_id = my-team-group

        Args:
            conversation_id: DPC conversation ID
            message: DPC message dict
        """
        try:
            # Get connected peers
            connected_peers = self.service.p2p_manager.get_connected_peers()

            if not connected_peers:
                logger.debug("No connected P2P peers to forward to")
                return

            # FIXME: Group Chat Support (Next Phase)
            # Current: Sends N separate 1:1 messages (creates individual conversations)
            # Future: Send 1 message to a DPC group chat (single threaded conversation)
            #
            # Pseudo-code for group chat implementation:
            # if self.telegram.bridge_target_type == "group":
            #     await self.service.send_group_message(
            #         group_id=self.telegram.bridge_target_group_id,
            #         text=message["text"],
            #         attachments=[],
            #         metadata={
            #             "source": "telegram",
            #             "original_chat_id": telegram_chat_id,
            #             "sender_name": sender_name
            #         }
            #     )
            #     return

            # Forward to each peer individually (current behavior)
            for peer_id in connected_peers:
                try:
                    # Send as text message (for now)
                    # In future, could use a TELEGRAM_FORWARD command with metadata
                    await self.service.send_p2p_message(
                        node_id=peer_id,
                        text=message["text"],
                        attachments=[]
                    )
                    logger.debug(f"Forwarded Telegram message to peer {peer_id}")
                except Exception as e:
                    logger.error(f"Failed to forward to peer {peer_id}: {e}")

        except Exception as e:
            logger.error(f"Error forwarding to P2P peers: {e}", exc_info=True)
