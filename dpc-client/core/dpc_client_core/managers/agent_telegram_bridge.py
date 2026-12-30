"""
Agent Telegram Bridge - Two-way communication with DPC Agent via Telegram.

Creates a separate Telegram bot for DPC Agent interaction.
This is distinct from the existing TelegramBotManager which handles
user communication - this is specifically for agent monitoring and control.

Features:
- Receives events from AgentEventEmitter → Telegram notifications
- Receives messages from Telegram → DPC Agent tasks
- Filters events by type
- Formats events as Telegram messages
- Supports multiple chat IDs for notifications
- Rate limiting to avoid spam
- Two-way communication (send tasks to agent)

Setup:
1. Create new bot via @BotFather (different from main DPC bot)
2. Get bot token
3. Get chat_id via @userinfobot
4. Configure in ~/.dpc/config.ini [dpc_agent_telegram] section

Usage (from Telegram):
- Send any message to the bot → Agent will process it
- Use /status to check agent status
- Use /help to see available commands
"""

from __future__ import annotations

import asyncio
import base64
import html
import inspect
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set

from ..action_ledger import RepeatCollapser, approval_caller, record_and_log
from ..dpc_agent.agent import TELEGRAM_OWNER_MESSAGE_SOURCE
from ..dpc_agent.events import AgentEvent, EventType
from ..dpc_agent.run_gate import RunGate, StoppedWhileWaiting, turn_title
from ..dpc_agent.utils import telegram_owner_user_id_from
from ..telegram_format import send_rendered, strip_markdown
from ..telegram_footer import build_footer, select_balance_for_alias

# Bot tokens currently polled by a live bridge in this process. A second bridge on
# the same token would trigger a Telegram getUpdates Conflict.
_ACTIVE_BOT_TOKENS: Set[str] = set()

if TYPE_CHECKING:
    from .agent_manager import DpcAgentManager

log = logging.getLogger(__name__)

# Telegram message limits
TELEGRAM_MESSAGE_MAX_LENGTH = 4096

# Event formatting
EVENT_EMOJIS = {
    "agent_started": "🚀",
    "agent_stopped": "🛑",
    "task_scheduled": "📋",
    "task_started": "▶️",
    "task_completed": "✅",
    "task_failed": "❌",
    "sleep_state_changed": "😴",
    "tool_executed": "🔧",
    "code_modified": "📝",
    "identity_updated": "👤",
    "scratchpad_updated": "📝",
    "knowledge_updated": "📚",
    "budget_warning": "⚠️",
    "rate_limit_hit": "🚫",
    "agent_message": "🤖",
}


def escape_markdown(text: str) -> str:
    """
    Escape special characters for Telegram Markdown v2.

    Characters that need escaping: _ * [ ] ( ) ~ ` > # + - = | { } . !
    """
    special_chars = r"_*[]()~`>#+-=|{}.!"
    return "".join(f"\\{c}" if c in special_chars else c for c in text)


def md_literal(text: str) -> str:
    """A value placed into Markdown that must show as written (ids, paths, errors)."""
    return re.sub(r"([`*_\[\]#|~])", r"\\\1", str(text))


def md_code(text: str) -> str:
    """A value shown as inline code; a backtick inside would end the span."""
    return "`" + str(text).replace("`", "'") + "`"


def get_agent_telegram_bridge(llm_manager, agent_id: str):
    """Return the AgentTelegramBridge for an agent id, or None.

    The bridge hangs off the per-agent manager held by the dpc_agent provider.
    knowledge_service found it by this walk first; it lives here now so a second
    caller cannot drift from a private copy of the same path.
    """
    if not agent_id or not str(agent_id).startswith("agent_"):
        return None
    providers = getattr(llm_manager, "providers", None) or {}
    provider = providers.get("dpc_agent")
    managers = getattr(provider, "_managers", None) or {}
    manager = managers.get(agent_id)
    return getattr(manager, "_telegram_bridge", None) if manager else None


@dataclass
class RateLimitConfig:
    """Configuration for rate limiting."""
    max_events_per_minute: int = 20
    cooldown_seconds: float = 3.0  # Minimum time between same-type events


# Messages a person sends in a row become one agent run, not one run each.
# The run starts once the chat has been quiet this long since the last message.
# This is the default of the per-agent pause (`telegram_burst_quiet_seconds`,
# set in Edit Telegram Configuration): a person typing one sentence in pieces
# leaves gaps of several seconds, so 3 s closed the burst after its first piece.
# Every second of it is added to the answer to a single message too. Messages
# that arrive while the agent is busy elsewhere are gathered until its run gate
# frees, however long that is, and with a pause of 0 that is the only gathering.
BURST_QUIET_SECONDS = 20.0
# A stream that never goes quiet still starts this many pauses after its first
# message: 60 s at the default, 0 with no pause.
BURST_CEILING_PAUSES = 3.0


@dataclass
class _BurstItem:
    """One incoming message, holding its place in the chat's order.

    The slot is taken on arrival and filled when the message is ready: a voice
    message is ready once transcribed, a photo once downloaded.
    """
    kind: str  # "text" | "voice" | "photo"
    update: Any
    context: Any
    sender_name: str
    arrived_at: float
    burst: Optional["_ChatBurst"] = None
    # Sent by the agent's owner himself (`_is_owner_message`), decided on arrival.
    # Not the handler that owns the burst (`_reserve_burst_slot`'s `owner`).
    from_owner: bool = False
    ready: bool = False
    dropped: bool = False
    text: str = ""
    image_base64: Optional[str] = None
    caption: str = ""
    attachment: Optional[Dict[str, Any]] = None


@dataclass
class _ChatBurst:
    """The messages of one chat waiting for their run, in arrival order."""
    items: List[_BurstItem] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    worker: Optional[asyncio.Task] = None
    running: bool = False  # inside the agent's run, past the gate


class AgentTelegramBridge:
    """
    Two-way bridge between DPC Agent and Telegram.

    Features:
    - Forwards agent events to Telegram (notifications)
    - Receives messages from Telegram and forwards to agent (tasks)
    - Supports commands: /status, /help

    Example:
        >>> bridge = AgentTelegramBridge(bot_token, chat_ids, event_filter)
        >>> bridge.set_message_handler(agent_manager.process_message)
        >>> await bridge.start()
        >>> # Events are forwarded to Telegram, messages are sent to agent
        >>> await bridge.stop()
    """

    def __init__(
        self,
        bot_token: str,
        allowed_chat_ids: List[str],
        event_filter: Optional[List[str]] = None,
        rate_limit: Optional[RateLimitConfig] = None,
        transcription_enabled: bool = True,
        agent_id: str = "",
        unified_conversation: bool = False,
        footer_enabled: bool = True,
        burst_quiet_seconds: Optional[float] = None,
        owner_user_id: Optional[str] = None,
    ):
        """
        Initialize agent Telegram bridge.

        Args:
            bot_token: Telegram bot token
            allowed_chat_ids: Chat IDs to send notifications to
            event_filter: List of event types to forward (None = all important events)
            rate_limit: Rate limiting configuration
            transcription_enabled: Enable voice message transcription (default: True)
            agent_id: Agent ID this bridge belongs to (used for unified conversation)
            unified_conversation: When True, Telegram messages share conversation history
                                  with the DPC chat UI (conversation_id = agent_id)
            footer_enabled: Append the context-window/balance footer after an
                            agent reply (default: True)
            burst_quiet_seconds: How long a chat must be quiet before the messages
                            gathered from it go to the agent as one run (None =
                            BURST_QUIET_SECONDS; 0 = no pause). Read here, once:
                            a changed value takes a bridge restart, which saving
                            the Telegram configuration does.
            owner_user_id: The owner's own Telegram user id (the agent's
                            `telegram_owner_user_id`, digits). A message from it in
                            a private chat with the bot is the owner's turn; None,
                            empty or not digits = no message is. Read here, once,
                            like the pause.
        """
        self.bot_token = bot_token
        self.allowed_chat_ids = [str(cid) for cid in allowed_chat_ids]  # Ensure strings
        self.event_filter = set(event_filter) if event_filter else self._default_event_filter()
        self.rate_limit = rate_limit or RateLimitConfig()
        self.transcription_enabled = transcription_enabled
        self._agent_id = agent_id
        self._unified_conversation = unified_conversation
        self.footer_enabled = footer_enabled
        self._burst_quiet_seconds = (
            BURST_QUIET_SECONDS if burst_quiet_seconds is None else float(burst_quiet_seconds)
        )
        self._burst_ceiling_seconds = BURST_CEILING_PAUSES * self._burst_quiet_seconds
        self._owner_user_id = self._owner_id_of(owner_user_id)

        self._bot = None
        self._application = None  # telegram.ext.Application
        self._enabled = False
        self._conflict_logged = False
        self._bot_username: Optional[str] = None
        self._session = None
        self._retry_task = None  # background reconnect after a network failure at start
        # Called once the bot is actually polling. The owner wires the event emitter to
        # the bridge here rather than after start() returns, because a start that
        # succeeds on a background retry has no return value anyone is waiting on.
        self._on_started: Optional[Callable] = None

        # Rate limiting state
        self._event_times: Dict[str, List[float]] = {}  # event_type -> list of timestamps
        self._last_event_time: Dict[str, float] = {}  # event_type -> last timestamp
        self._denial_collapser = RepeatCollapser()

        # Message handler callback (set by agent_manager)
        self._message_handler: Optional[Callable] = None
        self._agent_manager: Optional["DpcAgentManager"] = None

        # Pending knowledge commit proposals awaiting Telegram approval
        # Maps proposal_id -> chat_id so vote callbacks can identify who to respond to
        self._pending_proposals: Dict[str, str] = {}

        # Tier-1 shell approvals shown here: request_id -> [(chat_id, message_id), ...].
        # The desktop can answer the same request, so the messages have to be findable
        # again to take their buttons away.
        self._pending_shell: Dict[str, List[tuple]] = {}

        # Queue approvals shown here, same shape and for the same reason. Until
        # 2026-08-29 this map did not exist and neither did the message: a
        # check_back asked for from Telegram was decided by a desktop card, so
        # the gate could only end in the sixty-second timeout that reads like a
        # refusal.
        self._pending_schedule: Dict[str, List[tuple]] = {}

        # Semaphore to limit concurrent Telegram API calls (prevents pool exhaustion)
        self._send_semaphore = asyncio.Semaphore(3)  # Max 3 concurrent sends

        # Consecutive network error counter for log suppression
        self._network_error_count = 0

        # Messages gathered per chat until their run starts (the burst pause).
        self._bursts: Dict[str, _ChatBurst] = {}
        # A desktop Stop's one line to each chat it dropped a burst in; held so
        # the send is not collected half-way.
        self._burst_notice_tasks: Set[asyncio.Task] = set()
        # The chat a run of this bridge answers, by conversation: the Stop lines of that turn
        # go to it (`notice_for_stop`). Set around the agent call of one burst batch.
        self._serving: Dict[str, str] = {}
        # A /stop in flight, by conversation: its own reply says the press, so the line that
        # would say it again is handed to the reply instead of being sent.
        self._stop_replies: Dict[str, List[str]] = {}

        log.info(f"AgentTelegramBridge initialized for {len(allowed_chat_ids)} chat(s), "
                f"filter={len(self.event_filter)} event types, transcription={transcription_enabled}")

    def _default_event_filter(self) -> Set[str]:
        """Get default event filter - important events only."""
        return {
            # Tasks
            EventType.TASK_STARTED.value,
            EventType.TASK_COMPLETED.value,
            EventType.TASK_FAILED.value,
            EventType.CODE_MODIFIED.value,
            # Budget warnings
            EventType.BUDGET_WARNING.value,
            EventType.RATE_LIMIT_HIT.value,
            # Agent-initiated messages
            EventType.AGENT_MESSAGE.value,
        }

    def set_message_handler(self, handler: Callable, agent_manager: "DpcAgentManager" = None):
        """
        Set the callback for handling incoming Telegram messages.

        Args:
            handler: Async function(message: str, chat_id: str) -> str
            agent_manager: Optional agent manager reference for status commands
        """
        self._message_handler = handler
        self._agent_manager = agent_manager
        log.info("Message handler set for incoming Telegram messages")

    async def start(self) -> bool:
        """
        Start the Telegram bot with polling for incoming messages.

        A network failure here is retried in the background rather than given up on.
        The failure this guards against is not exotic: a machine that has just woken
        up runs the service before its network is back, and one attempt at that moment
        cost this bridge a whole session — 2026-08-14, down from 12:56 to 16:46, with
        the operator finding out by writing to a bot nobody was listening to. The
        conversation-level bot survived the same outage because it retries with
        backoff (`telegram_manager.py`); this is the same policy, off the startup path
        so a dead network delays nothing else.

        Returns:
            True if started successfully, False otherwise — False with a retry pending
            is the normal outcome of a network failure, not a final answer.
        """
        if self._enabled:
            log.warning("AgentTelegramBridge already running")
            return True

        if not self.bot_token:
            log.warning("No bot token configured, Telegram bridge disabled")
            return False

        if self.bot_token in _ACTIVE_BOT_TOKENS:
            log.error(
                "A Telegram bridge is already polling this bot token in this process — "
                "refusing to start a second poller (would cause getUpdates Conflict)."
            )
            return False

        if not self.allowed_chat_ids:
            log.warning("No chat IDs configured, Telegram bridge disabled")
            return False

        try:
            from telegram.error import NetworkError
        except ImportError:
            log.error("python-telegram-bot not installed. Install with: pip install python-telegram-bot")
            return False

        try:
            return await self._start_once()
        except NetworkError as e:
            log.warning(
                "Agent Telegram bridge could not reach Telegram at startup (%s) — "
                "retrying in the background", e,
            )
            if self._retry_task is None or self._retry_task.done():
                self._retry_task = asyncio.create_task(self._retry_start_until_up())
            return False

    async def _retry_start_until_up(self) -> None:
        """Keep trying to start after a network failure, with the sibling's backoff."""
        from telegram.error import NetworkError

        base_delay, max_delay, attempt = 10, 1800, 0
        while not self._enabled:
            delay = min(base_delay * (2 ** attempt), max_delay)
            if delay >= max_delay:
                log.error(
                    "Agent Telegram bridge giving up after backoff reached %ds — "
                    "the channel stays down until the next restart", max_delay,
                )
                return
            await asyncio.sleep(delay)
            attempt += 1
            try:
                if await self._start_once():
                    log.info("Agent Telegram bridge recovered on background attempt %d", attempt)
                    return
                log.warning("Agent Telegram bridge attempt %d refused to start; not retrying", attempt)
                return
            except NetworkError as e:
                log.warning("Agent Telegram bridge attempt %d failed (%s), retrying", attempt, e)
            except Exception as e:
                log.error("Agent Telegram bridge attempt %d failed permanently: %s", attempt, e)
                return

    async def _start_once(self) -> bool:
        """One start attempt. Raises NetworkError so the caller can decide to retry."""
        try:
            from telegram.error import InvalidToken, NetworkError
        except ImportError:
            log.error("python-telegram-bot not installed. Install with: pip install python-telegram-bot")
            return False

        try:
            # Import telegram library
            from telegram import Bot
            from telegram.ext import Application, MessageHandler, filters, CommandHandler, CallbackQueryHandler
            from telegram.request import HTTPXRequest

            # Create session with timeout
            request = HTTPXRequest(
                connection_pool_size=10,  # Increased from 5 to prevent pool exhaustion
                read_timeout=30,
                write_timeout=30,
                connect_timeout=30,
                pool_timeout=60,  # Add explicit pool timeout
            )

            # Create application for polling (this manages the bot instance)
            self._application = Application.builder().token(self.bot_token).request(request).build()

            self._register_handlers(self._application)

            async def _on_error(update, context):
                from telegram.error import Conflict
                if isinstance(context.error, Conflict):
                    if not self._conflict_logged:
                        self._conflict_logged = True
                        log.error(
                            "Telegram getUpdates Conflict for @%s — another poller holds this token; "
                            "stopping this bridge to avoid an infinite retry loop.",
                            self._bot_username or "?",
                        )
                    asyncio.create_task(self.stop())
                    return
                raise context.error
            self._application.add_error_handler(_on_error)

            # Initialize application (creates bot instance internally)
            await self._application.initialize()

            # Use the Application's bot instance (not a separate one)
            # This ensures proper event loop integration
            self._bot = self._application.bot

            # Verify bot is valid
            me = await self._bot.get_me()
            self._bot_username = me.username
            log.info(f"Agent Telegram bridge started: @{me.username}")

            # Start polling
            await self._application.start()
            from ._telegram_conflict import make_polling_error_callback
            await self._application.updater.start_polling(
                drop_pending_updates=True,
                error_callback=make_polling_error_callback(
                    lambda: self._bot_username, f"agent bridge for {self._agent_id or '?'}"
                ),
            )

            self._enabled = True
            _ACTIVE_BOT_TOKENS.add(self.bot_token)
            log.info("Agent Telegram bridge polling started (two-way communication enabled)")
            if self._on_started is not None:
                try:
                    result = self._on_started()
                    if inspect.isawaitable(result):
                        await result
                except Exception as e:
                    log.error("Telegram bridge started but its owner failed to wire it up: %s", e)
            return True

        except ImportError:
            log.error("python-telegram-bot not installed. Install with: pip install python-telegram-bot")
            return False
        except NetworkError:
            # Telegram is unreachable, which says nothing about this bridge being
            # misconfigured. Hand it up so start() can schedule the retry; a partially
            # built Application is dropped here rather than left holding its pool.
            await self._discard_partial_application()
            raise
        except InvalidToken:
            log.error("Failed to start agent Telegram bridge: invalid bot token")
            return False
        except Exception as e:
            from ..secret_redaction import redact_secrets_in_text
            log.error("Failed to start agent Telegram bridge: %s", redact_secrets_in_text(str(e)))
            return False

    async def _discard_partial_application(self) -> None:
        """Throw away an Application that failed mid-start, so a retry builds a fresh one."""
        app, self._application = self._application, None
        self._bot = None
        if app is None:
            return
        try:
            await app.shutdown()
        except Exception as e:
            log.debug("Discarding partially started Telegram application: %s", e)

    async def stop(self) -> None:
        """Stop the bridge and polling."""
        self._enabled = False
        _ACTIVE_BOT_TOKENS.discard(self.bot_token)

        # A reconnect still waiting on its backoff must not outlive the bridge, or it
        # comes back up minutes after someone asked for it to be down.
        if self._retry_task is not None and not self._retry_task.done():
            self._retry_task.cancel()
        self._retry_task = None

        # Gathered messages die with the bridge; a run already started is the
        # agent's and ends on its own.
        current = asyncio.current_task()
        for burst in list(self._bursts.values()):
            for item in burst.items:
                item.dropped = True
            burst.items.clear()
            burst.changed.set()
            worker = burst.worker
            if (worker is not None and worker is not current and not worker.done()
                    and not burst.running):
                worker.cancel()
        self._bursts.clear()

        # Stop the application and updater
        if self._application:
            try:
                if self._application.updater and self._application.updater.running:
                    await self._application.updater.stop()
                await self._application.stop()
                await self._application.shutdown()
            except Exception as e:
                log.debug(f"Error stopping application: {e}")
            self._application = None

        if self._session:
            try:
                await self._session.shutdown()
            except Exception:
                pass
            self._session = None

        self._get_denial_collapser().flush_all()
        self._bot = None
        log.info("Agent Telegram bridge stopped")

    async def _handle_start_command(self, update, context):
        """Handle /start command."""
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_start",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        self._record_action(
            action="command_start",
            chat_id=chat_id,
            user_id=user_id,
            meta=self._user_meta(user),
        )

        welcome = """🤖 *DPC Agent Bot*

Welcome\\! You can send messages to the DPC Agent\\.

*Commands:*
/help \\- Show available commands
/status \\- Check agent status
/stop \\- Stop the running turn, drop messages not yet sent to the agent
/newsession \\- Start fresh conversation \\(current history archived\\)
/extract\\_knowledge \\- Extract knowledge from conversation
/sleep \\- Start sleep consolidation

*Usage:*
Just send any message and the agent will process it\\.
You can also send voice messages for transcription\\.

Configure event types in `~/.dpc/config.ini` \\[dpc\\_agent\\_telegram\\] section\\.
"""
        await update.message.reply_text(welcome, parse_mode="MarkdownV2")

    async def _handle_help_command(self, update, context):
        """Handle /help command."""
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_help",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        self._record_action(
            action="command_help",
            chat_id=chat_id,
            user_id=user_id,
            meta=self._user_meta(user),
        )

        help_text = """🤖 *DPC Agent Bot \\- Help*

*Commands:*
/start \\- Initialize bot
/help \\- Show this help
/status \\- Check agent status
/stop \\- Stop the running turn, drop messages not yet sent to the agent
/newsession \\- Start fresh conversation \\(current history archived\\)
/extract\\_knowledge \\- Extract knowledge from conversation
/sleep \\- Start sleep consolidation

*Sending Tasks:*
Just type a message and the agent will process it\\.
You can also send voice messages for transcription\\.

*Examples:*
• "Show me the weather forecast"
• "Check my recent git commits"
• "What files are in memory/?"
• "Schedule a task to review code in 5 minutes"

*Voice Messages:*
Send a voice message and it will be transcribed and processed\\.

*Session Management:*
• /stop — stop the running turn and drop messages not yet sent to the agent
• /newsession — start fresh conversation \\(current history archived\\)
• /extract\\_knowledge — extracts knowledge, shows inline approve/reject buttons
• /extract\\_knowledge sends this conversation to the configured knowledge\\-extraction model without asking, even when that model is a cloud service\\.
• /sleep — starts sleep consolidation \\(requires empty chat\\)
• You can approve or reject the knowledge proposal directly here

*Tips:*
• Be specific in your requests
• The agent has access to configured tools
• Check firewall rules if tools seem unavailable
"""
        await update.message.reply_text(help_text, parse_mode="MarkdownV2")

    async def _handle_status_command(self, update, context):
        """Handle /status command."""
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_status",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        self._record_action(
            action="command_status",
            chat_id=chat_id,
            user_id=user_id,
            meta=self._user_meta(user, {"connected": bool(self._agent_manager)}),
        )

        status_lines = ["🤖 *DPC Agent Status*"]

        # Get agent manager status if available
        if self._agent_manager:
            try:
                status = self._agent_manager.get_status()
                status_lines.append(f"📊 Initialized: `{status.get('initialized', False)}`")
                if "agent" in status:
                    agent_status = status["agent"]
                    status_lines.append(f"📋 Task Queue: `{agent_status.get('queue_enabled', False)}`")
            except Exception as e:
                status_lines.append(f"❌ Error getting status: {escape_markdown(str(e))}")
        else:
            status_lines.append("⚠️ Agent manager not connected")

        # Bridge status
        status_lines.append(f"\n📡 Bridge: `{'Online' if self._enabled else 'Offline'}`")
        status_lines.append(f"💬 Allowed chats: `{len(self.allowed_chat_ids)}`")

        await update.message.reply_text("\n".join(status_lines), parse_mode="MarkdownV2")

    async def _handle_newsession_command(self, update, context):
        """Handle /newsession command — clear history and start a fresh session."""
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_newsession",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        conversation_id = self._conversation_id_for(chat_id, self._is_owner_message(update))
        service = getattr(self._agent_manager, 'service', None) if self._agent_manager else None

        if not service:
            self._record_action(
                action="command_newsession",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="service_unavailable",
                meta=self._user_meta(user, {"conversation_id": conversation_id}),
                level=logging.WARNING,
            )
            await update.message.reply_text("⚠️ Service not available\\.", parse_mode="MarkdownV2")
            return

        # What the chat gathered belongs to the session being closed; left in,
        # it would open the fresh one.
        dropped = self._drop_chat_burst(chat_id)
        dropped_line = (f"\n{escape_markdown(self._dropped_messages(dropped).capitalize())}\\."
                        if dropped else "")
        try:
            result = await service.propose_new_session(conversation_id)
            if result.get("status") == "success":
                self._record_action(
                    action="command_newsession",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="ok",
                    meta=self._user_meta(
                        user,
                        {"conversation_id": conversation_id, "dropped_messages": dropped},
                    ),
                )
                await update.message.reply_text(
                    "🔄 *New Session Started*\n\n"
                    "Current history archived\\. "
                    "Start fresh\\!" + dropped_line,
                    parse_mode="MarkdownV2"
                )
                # Push empty history to DPC chat UI if unified
                if self._unified_conversation and conversation_id == self._agent_id:
                    await self._broadcast_history_to_ui(conversation_id)
            else:
                msg_raw = result.get("message", "Unknown error")
                self._record_action(
                    action="command_newsession",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="error",
                    reason=str(msg_raw)[:120],
                    meta=self._user_meta(
                        user,
                        {"conversation_id": conversation_id, "dropped_messages": dropped},
                    ),
                    level=logging.WARNING,
                )
                msg = escape_markdown(msg_raw)
                await update.message.reply_text(
                    f"❌ Failed to start new session: {msg}{dropped_line}", parse_mode="MarkdownV2")
        except Exception as e:
            self._record_action(
                action="command_newsession",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                meta=self._user_meta(
                    user,
                    {"conversation_id": conversation_id, "dropped_messages": dropped},
                ),
                level=logging.WARNING,
            )
            await update.message.reply_text(
                f"❌ Error: {escape_markdown(str(e)[:200])}{dropped_line}", parse_mode="MarkdownV2")

    @staticmethod
    def _stop_presser_name(update) -> str:
        """Who sent /stop, for the line the desktop panel shows ("Stop pressed by Mike (Telegram)")."""
        user = getattr(update, "effective_user", None)
        name = (getattr(user, "full_name", None) or getattr(user, "username", None) or "").strip()
        return f"{name} (Telegram)" if name else "a Telegram user"

    @staticmethod
    def stop_notice_text(kind: str, who: str = "") -> Optional[str]:
        """What the Telegram user is told when Stop or Kill lands on the turn that answers
        them; None for the kinds the panel alone says (the summary starts after "Stop pressed")."""
        who = (who or "").strip() or "the user"
        if kind == "pressed":
            return f"⏹ Stop pressed by {who} — writing a summary of where it stopped"
        if kind == "kill":
            return f"⏹ Kill pressed by {who} — ended at once, no summary"
        if kind == "before_round_1":
            return "⏹ Stopped before the first step — nothing was done"
        return None

    def notice_for_stop(self, conversation_id: str, kind: str, who: str = "") -> bool:
        """A Stop line of the turn running in `conversation_id` (`DpcAgentManager._emit_progress`
        calls this for every one): one short message to the chat that turn answers.

        The manager emits each kind once per turn (a repeated press is silent there), and a
        kind is told once per turn here too. Nothing is sent for a turn this bridge is not
        serving (a desktop turn in a shared conversation, a scheduled run), under the
        events' rate limit, through the bridge's own send path. Returns True when a message
        was sent or handed to a /stop reply."""
        text = self.stop_notice_text(kind, who)
        chat_id = self._serving.get(conversation_id)
        if not text or not chat_id:
            return False
        held = self._stop_replies.get(conversation_id)
        if held is not None and kind == "pressed":
            held.append(text)  # the /stop reply says it, in the chat that sent /stop
            return True
        if not self._check_rate_limit(f"stop_{kind}"):
            log.info("Stop notice %s for chat %s not sent: rate limited", kind, chat_id)
            return False
        try:
            task = asyncio.get_running_loop().create_task(self._send_burst_notice(chat_id, md_literal(text)))
        except RuntimeError:  # no loop: nothing to send with
            return False
        self._burst_notice_tasks.add(task)
        task.add_done_callback(self._burst_notice_tasks.discard)
        return True

    async def _handle_stop_command(self, update, context):
        """Handle /stop: the desktop Stop for the turn that answers this chat.

        Drops the chat's gathered messages first, then interrupts the agent's
        loop in this chat's conversation or, when none runs, takes its waiting
        turns out of line (`interrupt_agent` in the service, for one chat).
        """
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_stop",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        conversation_id = self._conversation_id_for(chat_id, self._is_owner_message(update))
        burst = self._bursts.get(chat_id)
        worker = burst.worker if burst is not None else None
        dropped = self._drop_chat_burst(chat_id)
        # A worker cancelled out of the gate's line leaves it on its next step;
        # until then stop_waiting below would count it as a turn this stopped.
        if worker is not None and worker is not asyncio.current_task() and worker.cancelling():
            await asyncio.wait([worker], timeout=1.0)

        stopped = None
        manager = self._agent_manager
        interrupt_loop = getattr(manager, "_interrupt_loop", None) if manager else None
        has_loop = getattr(manager, "has_active_loop", None) if manager else None
        pressed_line = None
        if callable(has_loop) and callable(interrupt_loop) and has_loop(conversation_id):
            held: List[str] = []
            self._stop_replies[conversation_id] = held
            try:
                if interrupt_loop(conversation_id, who=self._stop_presser_name(update)):
                    stopped = "running"
            finally:
                self._stop_replies.pop(conversation_id, None)
            # A first press: the line the turn's chat is told, said here, once. A repeated
            # press has none, and the reply is the plain one.
            pressed_line = held[0] if held else None
        if stopped is None:
            from ..dpc_agent.run_gate import stop_waiting
            if stop_waiting(conversation_id):
                stopped = "waiting"
        log.info("Telegram /stop by user %s in chat %s (%s): stopped=%s, dropped %d gathered message(s)",
                 user_id, chat_id, conversation_id, stopped, dropped)
        self._record_action(
            action="command_stop",
            chat_id=chat_id,
            user_id=user_id,
            outcome="ok",
            meta=self._user_meta(
                user,
                {
                    "conversation_id": conversation_id,
                    "stopped": stopped or "none",
                    "dropped_messages": dropped,
                },
            ),
        )

        head = pressed_line or {
            "running": "⏹ Stopped the agent's running turn",
            "waiting": "⏹ Stopped the turn waiting for the agent",
        }.get(stopped, "⏹ Nothing was running")
        tail = f"; {self._dropped_messages(dropped)}." if dropped else "; no messages were waiting to be sent."
        await update.message.reply_text(head + tail)

    def _build_proposal_message(self, proposal_id: str, proposal) -> tuple:
        """Build Telegram message text and keyboard for a knowledge proposal.

        Returns (text, InlineKeyboardMarkup) so both /endsession and
        notify_knowledge_proposal use identical formatting.
        """
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        # Build entries preview
        entries = getattr(proposal, 'entries', []) or []
        entries_lines = []
        for i, entry in enumerate(entries, 1):
            content = getattr(entry, 'content', str(entry))
            confidence = getattr(entry, 'confidence', 1.0)
            tags = getattr(entry, 'tags', [])
            tag_str = f" \\[{escape_markdown(', '.join(tags))}\\]" if tags else ""
            entries_lines.append(
                f"{i}\\. {escape_markdown(content[:120])} _{confidence:.0%} confidence_{tag_str}"
            )

        topic = escape_markdown(getattr(proposal, 'topic', 'Unknown') or 'Unknown')
        summary = escape_markdown(getattr(proposal, 'summary', '') or '')
        avg_conf = getattr(proposal, 'avg_confidence', 1.0)
        entries_text = "\n".join(entries_lines) if entries_lines else "_No entries_"

        text = (
            f"📚 *Knowledge Proposal*\n\n"
            f"*Topic:* {topic}\n"
            f"*Summary:* {summary}\n"
            f"*Confidence:* {avg_conf:.0%} \\| *Entries:* {len(entries)}\n\n"
            f"*Entries:*\n{entries_text}\n\n"
            f"Review and vote:"
        )

        # An agent chat votes solo, and a button carries no comment for the
        # agent to revise by: Request Changes only ended in revision_needed.
        # Mike's call, 2026-11-16: approve or reject.
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Approve", callback_data=f"vote:{proposal_id}:approve"),
                InlineKeyboardButton("❌ Reject", callback_data=f"vote:{proposal_id}:reject"),
            ]
        ])
        return text, keyboard

    async def _handle_extract_knowledge_command(self, update, context):
        """Handle /extract_knowledge command — trigger knowledge extraction."""
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_extract_knowledge",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        conversation_id = self._conversation_id_for(chat_id, self._is_owner_message(update))
        service = getattr(self._agent_manager, 'service', None) if self._agent_manager else None

        if not service:
            self._record_action(
                action="command_extract_knowledge",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="service_unavailable",
                meta=self._user_meta(user, {"conversation_id": conversation_id}),
                level=logging.WARNING,
            )
            await update.message.reply_text("⚠️ Service not available\\.", parse_mode="MarkdownV2")
            return

        await update.message.reply_text(
            "🧠 *Extracting Knowledge\\.\\.\\.*\n\nAnalyzing conversation\\.\\.\\.",
            parse_mode="MarkdownV2"
        )

        try:
            # The command asks no question about where the conversation goes;
            # /help says so (the "sends this conversation ... without asking" line).
            result = await service.end_conversation_session(
                conversation_id,
                initiated_by="telegram",
                extract_consent=True,
            )
            status = result.get("status", "unknown")

            if status == "success":
                proposal_id = result.get("proposal_id")
                self._record_action(
                    action="command_extract_knowledge",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="ok",
                    correlation_id=proposal_id,
                    meta=self._user_meta(
                        user,
                        {"conversation_id": conversation_id, "proposal_id": proposal_id},
                    ),
                )
                if proposal_id:
                    # Fetch the proposal object so we can show its content
                    proposal = None
                    if (hasattr(service, 'consensus_manager')
                            and proposal_id in service.consensus_manager.sessions):
                        proposal = service.consensus_manager.sessions[proposal_id].proposal

                    self._pending_proposals[proposal_id] = chat_id

                    if proposal:
                        text, keyboard = self._build_proposal_message(proposal_id, proposal)
                    else:
                        # Fallback: no proposal object available
                        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
                        text = "📚 *Knowledge proposal created\\!*\n\nReview and vote:"
                        keyboard = InlineKeyboardMarkup([[
                            InlineKeyboardButton("✅ Approve", callback_data=f"vote:{proposal_id}:approve"),
                            InlineKeyboardButton("❌ Reject", callback_data=f"vote:{proposal_id}:reject"),
                        ]])

                    await update.message.reply_text(
                        f"✅ *Knowledge Extracted*\n\n{text}",
                        parse_mode="MarkdownV2",
                        reply_markup=keyboard,
                    )
                else:
                    await update.message.reply_text(
                        "✅ *Knowledge Extraction Complete*\n\n"
                        "No new knowledge found in this conversation\\.",
                        parse_mode="MarkdownV2"
                    )
            else:
                msg_raw = result.get("message", "Unknown error")
                self._record_action(
                    action="command_extract_knowledge",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="error",
                    reason=str(msg_raw)[:120],
                    meta=self._user_meta(user, {"conversation_id": conversation_id}),
                    level=logging.WARNING,
                )
                msg = escape_markdown(msg_raw)
                await update.message.reply_text(f"❌ Failed to extract knowledge: {msg}", parse_mode="MarkdownV2")
        except Exception as e:
            self._record_action(
                action="command_extract_knowledge",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                meta=self._user_meta(user, {"conversation_id": conversation_id}),
                level=logging.WARNING,
            )
            await update.message.reply_text(f"❌ Error: {escape_markdown(str(e)[:200])}", parse_mode="MarkdownV2")

    async def _handle_sleep_command(self, update, context):
        """Handle /sleep command — trigger sleep consolidation."""
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="command_sleep",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        service = getattr(self._agent_manager, 'service', None) if self._agent_manager else None
        if not service:
            self._record_action(
                action="command_sleep",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="service_unavailable",
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await update.message.reply_text("⚠️ Service not available\\.", parse_mode="MarkdownV2")
            return

        agent_id = self._agent_id or self._agent_manager.agent_id
        try:
            result = await service.toggle_sleep(agent_id)
            status = result.get("status", "unknown")
            if status in ("sleeping", "already_sleeping"):
                self._record_action(
                    action="command_sleep",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="ok",
                    meta=self._user_meta(user, {"sleep_status": status}),
                )
            else:
                self._record_action(
                    action="command_sleep",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="error",
                    reason=str(result.get("message", status))[:120],
                    meta=self._user_meta(user, {"sleep_status": status}),
                    level=logging.WARNING,
                )
            if status == "sleeping":
                await update.message.reply_text(
                    "😴 *Sleep Consolidation Started*\n\n"
                    "Analyzing session archives\\.\\.\\. "
                    "You'll get a notification when it's done\\.",
                    parse_mode="MarkdownV2"
                )
            elif status == "already_sleeping":
                await update.message.reply_text("😴 Already sleeping\\.", parse_mode="MarkdownV2")
            else:
                msg = escape_markdown(result.get("message", status))
                await update.message.reply_text(f"⚠️ {msg}", parse_mode="MarkdownV2")
        except Exception as e:
            self._record_action(
                action="command_sleep",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await update.message.reply_text(f"❌ Error: {escape_markdown(str(e)[:200])}", parse_mode="MarkdownV2")

    async def _handle_vote_callback(self, update, context):
        """
        Handle inline keyboard vote callback for knowledge commit proposals.

        Callback data format: "vote:{proposal_id}:{approve|reject}"
        """
        query = update.callback_query
        chat_id = str(query.message.chat.id)
        user = getattr(query, "from_user", None)
        user_id = getattr(user, "id", None)
        allowed = chat_id in self.allowed_chat_ids
        if allowed and not self._is_owner_press(query):
            await self._refuse_press(query, "vote")
            return
        await query.answer()  # Acknowledge the callback to stop the loading spinner

        if not allowed:
            self._record_denied(
                action="callback_vote",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            await query.edit_message_text("⛔ Unauthorized.")
            return

        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            self._record_action(
                action="callback_vote",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="invalid_callback_data",
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await query.edit_message_text("❌ Invalid vote data.")
            return

        _, proposal_id, vote = parts
        service = getattr(self._agent_manager, 'service', None) if self._agent_manager else None
        if not service:
            self._record_action(
                action="callback_vote",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="service_unavailable",
                correlation_id=proposal_id,
                meta=self._user_meta(user, {"proposal_id": proposal_id, "vote": vote}),
                level=logging.WARNING,
            )
            await query.edit_message_text("⚠️ Service not available.")
            return

        try:
            result = await service.vote_knowledge_commit(proposal_id, vote)
            status = result.get("status", "unknown")

            if status in ("success", "pending"):
                self._record_action(
                    action="callback_vote",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="ok",
                    correlation_id=proposal_id,
                    meta=self._user_meta(
                        user,
                        {"proposal_id": proposal_id, "vote": vote, "vote_status": status},
                    ),
                )
            else:
                self._record_action(
                    action="callback_vote",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="error",
                    reason=str(result.get("message", "Unknown error"))[:120],
                    correlation_id=proposal_id,
                    meta=self._user_meta(
                        user,
                        {"proposal_id": proposal_id, "vote": vote, "vote_status": status},
                    ),
                    level=logging.WARNING,
                )

            if status == "success":
                vote_labels = {
                    "approve": "✅ Vote recorded — waiting for agent review\\.",
                    "reject": "❌ Vote recorded — waiting for agent review\\.",
                    "request_changes": "🔄 Vote recorded — agent will be asked to revise\\.",
                }
                label = vote_labels.get(vote, "Vote recorded\\.")
                # Edit the proposal message to show vote was cast; final result
                # will arrive via notify_knowledge_result once all votes are in.
                await query.edit_message_text(label, parse_mode="MarkdownV2")
            elif status == "pending":
                # Held, not failed: the records the proposal was read from are
                # on their way, and the vote is cast when they arrive.
                msg = escape_markdown(result.get("message", "Waiting for the missing messages"))
                await query.edit_message_text(
                    f"⏳ *Vote held:* {msg}",
                    parse_mode="MarkdownV2",
                )
            else:
                msg = escape_markdown(result.get("message", "Unknown error"))
                await query.edit_message_text(
                    f"❌ *Vote failed:* {msg}",
                    parse_mode="MarkdownV2",
                )
                self._pending_proposals.pop(proposal_id, None)

        except Exception as e:
            self._record_action(
                action="callback_vote",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                correlation_id=proposal_id,
                meta=self._user_meta(user, {"proposal_id": proposal_id, "vote": vote}),
                level=logging.WARNING,
            )
            log.error(f"Error handling vote callback: {e}", exc_info=True)
            await query.edit_message_text(f"❌ Error: {escape_markdown(str(e)[:200])}", parse_mode="MarkdownV2")

    def _register_handlers(self, application) -> None:
        """Attach every handler this bridge answers to.

        Separate from start() so what the bot listens for can be checked without
        a network round trip — an unregistered handler is otherwise invisible
        until someone presses the button in production.
        """
        from telegram.ext import MessageHandler, filters, CommandHandler, CallbackQueryHandler

        application.add_handler(CommandHandler("start", self._handle_start_command))
        application.add_handler(CommandHandler("help", self._handle_help_command))
        application.add_handler(CommandHandler("status", self._handle_status_command))
        application.add_handler(CommandHandler("stop", self._handle_stop_command))
        application.add_handler(CommandHandler("newsession", self._handle_newsession_command))
        application.add_handler(CommandHandler("extract_knowledge", self._handle_extract_knowledge_command))
        application.add_handler(CommandHandler("sleep", self._handle_sleep_command))

        application.add_handler(CallbackQueryHandler(self._handle_vote_callback, pattern=r"^vote:"))
        application.add_handler(CallbackQueryHandler(self._handle_shell_callback, pattern=r"^shell:"))
        application.add_handler(CallbackQueryHandler(self._handle_schedule_callback, pattern=r"^schedule:"))

        # block=False on the three handlers that await a whole agent run.
        # Telegram gives this Application one update at a time; a handler that
        # holds that slot for the length of a run is what left a shell approval
        # unanswerable from the phone that raised it. Serialisation of the runs
        # themselves now lives on the agent's run gate, not on this queue.
        # Messages sent in a row are gathered into one run (_run_bursts);
        # commands and buttons above never enter that gathering.
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_message, block=False))
        application.add_handler(MessageHandler(filters.VOICE, self._handle_voice_message, block=False))
        application.add_handler(MessageHandler(filters.PHOTO, self._handle_photo_message, block=False))

    async def _handle_shell_callback(self, update, context):
        """Handle the Yes/No buttons on a tier-1 shell approval.

        Callback data format: "shell:{request_id}:{approve|reject}"
        """
        query = update.callback_query
        chat_id = str(query.message.chat.id)
        user = getattr(query, "from_user", None)
        user_id = getattr(user, "id", None)
        allowed = chat_id in self.allowed_chat_ids
        if allowed and not self._is_owner_press(query):
            await self._refuse_press(query, "shell")
            return
        try:
            await query.answer()
        except Exception as e:
            # A query Telegram considers too old still carries the decision, and
            # the message can still be edited — losing the whole handler here is
            # how a press ends up looking like nothing happened at all.
            log.info("Could not acknowledge shell approval press: %s", e)

        if not allowed:
            self._record_denied(
                action="callback_shell",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            await query.edit_message_text("⛔ Unauthorized.")
            return

        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            self._record_action(
                action="callback_shell",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="invalid_callback_data",
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await query.edit_message_text("❌ Invalid approval data.")
            return

        _, request_id, decision = parts
        service = getattr(self._agent_manager, "service", None) if self._agent_manager else None
        if not service:
            self._record_action(
                action="callback_shell",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="service_unavailable",
                correlation_id=request_id,
                meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                level=logging.WARNING,
            )
            await query.edit_message_text("⚠️ Service not available.")
            return

        # Forget the message before answering: the service withdraws the request
        # from the other surfaces, and this one is about to write its own outcome.
        self._pending_shell.pop(request_id, None)

        try:
            # Not the public commands: those are the desktop's and say so.
            with approval_caller(self._tg_caller_who(user_id, chat_id), resolved_via="telegram"):
                result = await service.resolve_shell_approval(
                    request_id, approved=(decision == "approve"), resolved_via="telegram",
                )

            if result.get("status") == "ok":
                self._record_action(
                    action="callback_shell",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="approved" if decision == "approve" else "rejected",
                    correlation_id=request_id,
                    meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                )
                label = "✅ Approved — running." if decision == "approve" else "❌ Rejected."
            else:
                # Either the desktop answered first or the 60s window closed.
                self._record_action(
                    action="callback_shell",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="expired",
                    reason=str(result.get("message", "already_closed"))[:120],
                    correlation_id=request_id,
                    meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                )
                label = "⌛ This request is already closed."
            await query.edit_message_text(label)
        except Exception as e:
            self._record_action(
                action="callback_shell",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                correlation_id=request_id,
                meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                level=logging.WARNING,
            )
            log.error(f"Error handling shell approval callback: {e}", exc_info=True)
            await query.edit_message_text(f"❌ Error: {str(e)[:200]}")

    async def _handle_schedule_callback(self, update, context):
        """Handle the Yes/No buttons on a queue approval.

        Callback data format: "schedule:{request_id}:{approve|reject}" — the
        shell shape, because a person answering both should not have to learn
        two of anything.
        """
        query = update.callback_query
        chat_id = str(query.message.chat.id)
        user = getattr(query, "from_user", None)
        user_id = getattr(user, "id", None)
        allowed = chat_id in self.allowed_chat_ids
        if allowed and not self._is_owner_press(query):
            await self._refuse_press(query, "schedule")
            return
        try:
            await query.answer()
        except Exception as e:
            log.info("Could not acknowledge schedule approval press: %s", e)

        if not allowed:
            self._record_denied(
                action="callback_schedule",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            await query.edit_message_text("⛔ Unauthorized.")
            return

        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            self._record_action(
                action="callback_schedule",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="invalid_callback_data",
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await query.edit_message_text("❌ Invalid approval data.")
            return

        _, request_id, decision = parts
        service = getattr(self._agent_manager, "service", None) if self._agent_manager else None
        if not service:
            self._record_action(
                action="callback_schedule",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="service_unavailable",
                correlation_id=request_id,
                meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                level=logging.WARNING,
            )
            await query.edit_message_text("⚠️ Service not available.")
            return

        # Forget the message before answering, for the reason the shell twin
        # gives: the service withdraws the request from the other surfaces and
        # this one writes its own outcome.
        self._pending_schedule.pop(request_id, None)

        # What the request asked, read before the answer consumes it: a music job's outcome is
        # worded for a music job (ADR-051 D47), not as a schedule.
        from ..dpc_agent.tools.core import pending_schedule_task_type, schedule_approval_words
        words = schedule_approval_words(pending_schedule_task_type(request_id))

        try:
            with approval_caller(self._tg_caller_who(user_id, chat_id), resolved_via="telegram"):
                result = await service.resolve_schedule_approval(request_id, decision == "approve")
            # Two sibling APIs, two words for the same outcome: the shell
            # command answers "ok" and this one "success". Accept both rather
            # than change a shipped contract on the way past.
            if result.get("status") in ("ok", "success"):
                self._record_action(
                    action="callback_schedule",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="approved" if decision == "approve" else "rejected",
                    correlation_id=request_id,
                    meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                )
                label = words["approved_outcome"] if decision == "approve" else words["refused_outcome"]
            else:
                self._record_action(
                    action="callback_schedule",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="expired",
                    reason=str(result.get("message", "already_closed"))[:120],
                    correlation_id=request_id,
                    meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                )
                label = "⌛ This request is already closed."
            await query.edit_message_text(label)
        except Exception as e:
            self._record_action(
                action="callback_schedule",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                correlation_id=request_id,
                meta=self._user_meta(user, {"request_id": request_id, "decision": decision}),
                level=logging.WARNING,
            )
            log.error(f"Error handling schedule approval callback: {e}", exc_info=True)
            await query.edit_message_text(f"❌ Error: {str(e)[:200]}")

    async def notify_schedule_approval(
        self,
        request_id: str,
        task_type: str = "",
        when: str = "",
        about: str = "",
        agent_name: str = "",
        timeout_seconds: int = 0,
        chat_id: str = "",
    ) -> None:
        """Show a queue request in the ONE chat the run came from, with buttons.

        Same rule as the shell twin: the approval appears where the conversation
        is happening and nowhere else, because the callback handler accepts a
        press from any allowed chat and a fan-out would widen who can authorise.

        Plain text — `about` is the agent's own sentence and MarkdownV2 would
        have to escape it into something a reader has to decode before deciding.
        """
        if not self._enabled or not self._bot:
            return

        target = str(chat_id or "")
        if not target:
            log.debug(
                "Schedule approval %s not offered on Telegram: the run did not come from there",
                request_id,
            )
            return
        if target not in self.allowed_chat_ids:
            log.warning(
                "Schedule approval %s not offered to chat %s: not an allowed chat",
                request_id, target,
            )
            return

        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        from ..dpc_agent.tools.core import schedule_approval_words

        # A music job (task_type "music_job", ADR-051 D47) asks to run a job on the GPU now: its
        # card says so and its buttons are Approve / Refuse. Anything else asks to come back later.
        words = schedule_approval_words(task_type)
        if task_type == "music_job":
            lines = [f"🎵 {agent_name or 'Agent'} {words['heading']}:", ""]
        else:
            head = f"🕒 {agent_name or 'Agent'} wants to come back to this"
            lines = [f"{head} {when}:" if when else f"{head}:", ""]
        lines.append(about or task_type or "(no description)")
        if timeout_seconds:
            lines += ["", f"Expires in {timeout_seconds}s — {words['expiry_note']}."]

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"✅ {words['approve_label']}", callback_data=f"schedule:{request_id}:approve"),
            InlineKeyboardButton(f"❌ {words['refuse_label']}", callback_data=f"schedule:{request_id}:reject"),
        ]])

        try:
            sent = await self._bot.send_message(
                chat_id=target,
                text="\n".join(lines),
                reply_markup=keyboard,
            )
        except Exception as e:
            log.warning(f"Failed to send schedule approval to chat {target}: {e}")
            return

        self._pending_schedule[request_id] = [(target, getattr(sent, "message_id", None))]

    async def close_schedule_approval(self, request_id: str, outcome: str) -> int:
        """Take the buttons off a queue request answered elsewhere or expired."""
        delivered = self._pending_schedule.pop(request_id, None)
        if not delivered or not self._bot:
            return 0
        closed = 0
        for chat_id, message_id in delivered:
            if message_id is None:
                continue
            try:
                await self._bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=outcome,
                )
                closed += 1
            except Exception as e:
                log.debug(f"Could not close schedule approval message in {chat_id}: {e}")
        return closed

    async def notify_shell_approval(
        self,
        request_id: str,
        command: str,
        reason: str = "",
        agent_name: str = "",
        timeout_seconds: int = 0,
        chat_id: str = "",
    ) -> None:
        """Show a tier-1 shell command in ONE chat with Yes/No buttons.

        `chat_id` is the chat the run came from; without it nothing is sent.
        This used to loop over every allowed chat, and on this machine that
        meant a prompt to run an arbitrary command *outside the sandbox*
        reached four chats while the agent was working in the desktop group
        chat and nobody had written to it on Telegram at all. Three of those
        chats had no relation to the agent — and since the callback handler
        accepts a press from any allowed chat, the fan-out was widening who
        could authorise execution rather than merely making noise.

        The rule is the one the ordinary reply path already follows
        (`agent.py`, `reply_telegram_chat_id`): the approval appears where the
        conversation is happening, and nowhere else.

        Sent as plain text: the command is arbitrary shell and MarkdownV2 would
        have to escape it back into something the reader has to decode before
        deciding.
        """
        if not self._enabled or not self._bot:
            return

        target = str(chat_id or "")
        if not target:
            log.debug(
                "Shell approval %s not offered on Telegram: the run did not come from there",
                request_id,
            )
            return
        if target not in self.allowed_chat_ids:
            # Offering a button whose press would then be rejected is worse
            # than not offering it.
            log.warning(
                "Shell approval %s not offered to chat %s: not an allowed chat",
                request_id, target,
            )
            return

        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        lines = [f"🔧 {agent_name or 'Agent'} wants to run a shell command:", "", command]
        if reason:
            lines += ["", reason]
        if timeout_seconds:
            lines += ["", f"Expires in {timeout_seconds}s — after that the agent gives up on it."]

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes", callback_data=f"shell:{request_id}:approve"),
            InlineKeyboardButton("❌ No", callback_data=f"shell:{request_id}:reject"),
        ]])

        try:
            sent = await self._bot.send_message(
                chat_id=target,
                text="\n".join(lines),
                reply_markup=keyboard,
            )
        except Exception as e:
            log.warning(f"Failed to send shell approval to chat {target}: {e}")
            return

        # Still a list: close_shell_approval withdraws whatever was delivered,
        # and one delivery is the shape that list now has.
        self._pending_shell[request_id] = [(target, getattr(sent, "message_id", None))]

    async def close_shell_approval(self, request_id: str, outcome: str) -> int:
        """Take the buttons off a request answered elsewhere or expired.

        Returns how many messages were actually rewritten, so the caller can
        log what happened instead of what it attempted: this is a no-op
        whenever the press came from here, and used to be logged as a
        withdrawal anyway.
        """
        delivered = self._pending_shell.pop(request_id, None)
        if not delivered or not self._bot:
            return 0
        closed = 0
        for chat_id, message_id in delivered:
            if message_id is None:
                continue
            try:
                await self._bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=outcome,
                )
                closed += 1
            except Exception as e:
                log.debug(f"Could not close shell approval message in {chat_id}: {e}")
        return closed

    async def notify_knowledge_proposal(
        self,
        proposal_id: str,
        proposal=None,
        chat_ids: Optional[List[str]] = None,
    ) -> None:
        """Send a Telegram notification for an auto-detected knowledge commit proposal.

        Args:
            proposal_id: The proposal ID from consensus_manager
            proposal: KnowledgeCommitProposal object (for showing entries/summary)
            chat_ids: Optional list of chat IDs to notify (defaults to all allowed_chat_ids)
        """
        if not self._enabled or not self._bot:
            return

        targets = [str(c) for c in chat_ids] if chat_ids else self.allowed_chat_ids

        try:
            if proposal:
                text, keyboard = self._build_proposal_message(proposal_id, proposal)
            else:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup
                text = "📚 *Knowledge Proposal*\n\nReview and vote:"
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Approve", callback_data=f"vote:{proposal_id}:approve"),
                    InlineKeyboardButton("❌ Reject", callback_data=f"vote:{proposal_id}:reject"),
                ]])

            for chat_id in targets:
                if chat_id in self.allowed_chat_ids:
                    self._pending_proposals[proposal_id] = chat_id
                    try:
                        await self._bot.send_message(
                            chat_id=chat_id,
                            text=text,
                            parse_mode="MarkdownV2",
                            reply_markup=keyboard,
                        )
                    except Exception as e:
                        log.warning(f"Failed to notify chat {chat_id} of knowledge proposal: {e}")
        except Exception as e:
            log.error(f"notify_knowledge_proposal error: {e}", exc_info=True)

    async def notify_knowledge_result(
        self,
        proposal_id: str,
        status: str,
        topic: str,
        vote_comments: Optional[Dict[str, str]] = None,
        change_requests: Optional[list] = None,
    ) -> None:
        """Send the final voting result back to Telegram after all votes are in.

        Called by service.py callbacks (_on_commit_approved, _on_commit_rejected,
        _on_commit_revision_needed) so the user learns the actual outcome rather
        than just "vote recorded".

        Args:
            proposal_id: The proposal that was finalized
            status: "approved", "rejected", or "revision_needed"
            topic: Topic name for context
            vote_comments: Dict of node_id → comment from all voters
            change_requests: List of {node_id, comment} for revision_needed case
        """
        if not self._enabled or not self._bot:
            return

        chat_id = self._pending_proposals.pop(proposal_id, None)
        if not chat_id:
            return  # Not a Telegram-originated proposal

        try:
            topic_esc = escape_markdown(topic or "")
            if status == "approved":
                text = f"✅ *Knowledge Saved*\n\n*Topic:* {topic_esc}\n\nThe agent approved and the knowledge has been added to your personal context\\."
            elif status == "rejected":
                reasons = ""
                if vote_comments:
                    lines = [f"• {escape_markdown(c)}" for c in vote_comments.values() if c]
                    if lines:
                        reasons = "\n\n*Reasons:*\n" + "\n".join(lines)
                text = f"❌ *Knowledge Rejected*\n\n*Topic:* {topic_esc}{reasons}"
            elif status == "revision_needed":
                changes = ""
                if change_requests:
                    lines = [f"• {escape_markdown(cr.get('comment', ''))}" for cr in change_requests if cr.get('comment')]
                    if lines:
                        changes = "\n\n*Requested changes:*\n" + "\n".join(lines)
                text = f"🔄 *Revision Requested*\n\n*Topic:* {topic_esc}{changes}\n\nThe agent will revise and resubmit for voting\\."
            else:
                text = f"⏱ *Voting timed out*\n\n*Topic:* {topic_esc}"

            await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="MarkdownV2",
            )
        except Exception as e:
            log.error(f"notify_knowledge_result error: {e}", exc_info=True)

    async def _show_chat_action(self, context, chat_id: str, action: str) -> None:
        """Show a Telegram activity indicator, and never let it cost the message.

        These calls are decoration — "typing…", "uploading voice". Three of the
        four sites had one sitting outside any try, so an httpx timeout on the
        indicator aborted the handler and the user's message was dropped with
        nothing in the log to say so; the fourth threw away a transcription
        that had already been computed. Best-effort by construction, so a new
        call site cannot reintroduce it.
        """
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=action)
        except Exception as e:
            log.debug(f"send_chat_action({action}) failed, continuing: {e}")

    async def _reply_markdown(self, update, text: str, conversation_id: Optional[str] = None) -> None:
        """Answer the sender with the agent's Markdown rendered (see telegram_format).

        A chunk Telegram cannot parse is resent as plain text inside
        send_rendered; anything else that goes wrong still leaves the words
        delivered, markers stripped, rather than the reply lost.

        When `conversation_id` is given, the context-window/balance footer
        is sent as one more message right after every part of the reply —
        so it always lands after the reply text and, when the reply was
        split, after its last part too.
        """
        async def post(body: str, parse_mode):
            return await update.message.reply_text(body, parse_mode=parse_mode)

        try:
            await send_rendered(post, text or "")
        except Exception as send_err:
            log.warning(f"Rendered reply failed, falling back to plain text: {send_err}")
            await update.message.reply_text(strip_markdown(text or "")[:TELEGRAM_MESSAGE_MAX_LENGTH])

        if conversation_id:
            await self._send_stats_footer(post, conversation_id)

    async def _build_footer_text(self, conversation_id: str) -> Optional[str]:
        """The footer text for one reply in `conversation_id`, or None when
        there is nothing to show yet. Balance lookup is best-effort and
        capped at 3s; any failure or timeout drops the balance line, never
        the footer's stats rows, and never the reply itself."""
        agent_manager = self._agent_manager
        if not agent_manager:
            return None
        session_state = agent_manager.get_session_state(conversation_id)
        if not session_state:
            return None

        balance_label, balance = None, None
        service = getattr(agent_manager, "service", None)
        # The alias that actually served this reply, not the agent's
        # configured default — a mid-session Main LLM switch, or a reply
        # served via a per-agent provider override, means those two can
        # differ, and showing the configured one's wallet mislabels whose
        # balance the reply spent. When the serving alias cannot be
        # determined, the balance line is omitted rather than guessed.
        provider_alias = session_state.get("serving_provider_alias")
        if service and provider_alias:
            try:
                payload = await asyncio.wait_for(service.get_provider_balances(), timeout=3.0)
                pair = select_balance_for_alias(payload, provider_alias)
                if pair:
                    balance_label, balance = pair
            except Exception as e:
                log.debug("Telegram footer: balance lookup failed/timed out (%s)", e)

        return build_footer(
            session_state,
            context_agent=session_state.get("context_agent") or "",
            balance_label=balance_label,
            balance=balance,
        )

    async def _send_stats_footer(self, post, conversation_id: str) -> None:
        """Send the footer built by `_build_footer_text`, if any. Any error
        here is logged at debug and swallowed — the reply above it has
        already been delivered."""
        if not self.footer_enabled:
            return
        try:
            footer = await self._build_footer_text(conversation_id)
        except Exception as e:
            log.debug("Telegram footer: build failed, omitting (%s)", e)
            return
        if not footer:
            return
        try:
            await post(f"<pre>{html.escape(footer)}</pre>", "HTML")
        except Exception as e:
            log.debug("Telegram footer: send failed (%s)", e)

    def _start_new_cc_chain(self, conversation_id: str) -> None:
        """A human wrote from Telegram: this conversation gets a fresh CC<->agent chain.

        The UI resets the depth in _execute_agent_query, which Telegram never
        reaches; without this a Telegram-only user whose chain hit the cap
        would never get CC and the agent talking again.
        """
        service = getattr(self._agent_manager, "service", None)
        reset = getattr(service, "reset_cc_agent_chain", None)
        if callable(reset):
            reset(conversation_id)

    def _conversation_id_for(self, chat_id: str, from_owner: bool = False) -> str:
        """The conversation a Telegram turn writes into and runs in.

        In unified mode only the owner's own turn joins the agent's 1:1 conversation
        with him: any other turn there would read his whole history, recent tools and
        archives. Every other turn keeps the chat's own conversation, as without
        unified mode. Mike's call, 2026-11-08 (review by Zcode, Johnny, Ark).
        """
        if self._unified_conversation and self._agent_id and from_owner:
            return self._agent_id
        return f"telegram-{chat_id}"

    @staticmethod
    def _sender_name_of(update) -> str:
        """Sender attribution for history (shown in DPC chat UI)."""
        tg_user = update.effective_user
        tg_display_name = (tg_user.first_name or tg_user.username or "Telegram User") if tg_user else "Telegram User"
        return f"{tg_display_name} (Telegram)"

    @staticmethod
    def _owner_id_of(value: Any) -> Optional[int]:
        """The configured `telegram_owner_user_id` as a number, or None.

        The save path refuses anything but digits; a row edited by hand is not
        checked there, so here a bad value means no owner, not a bot that will
        not start.
        """
        try:
            owner = telegram_owner_user_id_from(value)
        except ValueError as e:
            log.warning("Ignoring telegram_owner_user_id: %s; no Telegram turn is the owner's", e)
            return None
        return int(owner) if owner is not None else None

    def _is_owner_message(self, update) -> bool:
        """Did the owner himself send this: from `telegram_owner_user_id`, in a
        private chat with the bot? A group with the owner in it is not; with no
        id configured nobody is.

        A chat id says only where a message was written, so the user id decides,
        and only in a private chat, whose id is that user's.
        """
        if self._owner_user_id is None:
            return False
        user_id = getattr(getattr(update, "effective_user", None), "id", None)
        chat = getattr(update, "effective_chat", None)
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return False
        return (user_id == self._owner_user_id
                and getattr(chat, "type", None) == "private"
                and str(getattr(chat, "id", None)) == str(user_id))

    def _is_owner_press(self, query) -> bool:
        """May this button press decide for the owner? The vote and approval buttons
        act as this node, so who pressed matters, not where. With an owner id
        configured only that user counts, in any allowed chat (a group included); with
        none, only a private chat with the presser, which is where a lone owner always
        pressed. Mike's call, 2026-11-08.
        """
        user_id = getattr(getattr(query, "from_user", None), "id", None)
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return False
        if self._owner_user_id is not None:
            return user_id == self._owner_user_id
        chat = getattr(getattr(query, "message", None), "chat", None)
        return (getattr(chat, "type", None) == "private"
                and str(getattr(chat, "id", None)) == str(user_id))

    @staticmethod
    def _tg_caller_who(user_id: Any, chat_id: str) -> str:
        return f"tg:{user_id}" if user_id is not None else f"tg_chat:{chat_id}"

    @staticmethod
    def _user_meta(
        user: Any, extra: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        meta: Dict[str, Any] = {}
        username = getattr(user, "username", None) if user is not None else None
        if isinstance(username, str) and username.strip():
            meta["username"] = username.strip()
        if extra:
            for k, v in extra.items():
                if v is not None:
                    meta[k] = v
        return meta or None

    def _record_action(
        self,
        *,
        action: str,
        chat_id: str,
        user_id: Any = None,
        outcome: str = "ok",
        reason: Optional[str] = None,
        correlation_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        level: int = logging.INFO,
    ) -> None:
        """Record an allowed or errored Telegram command, callback, or message."""
        record_and_log(
            log,
            level=level,
            who=self._tg_caller_who(user_id, chat_id),
            surface="telegram",
            action=action,
            target=f"chat:{chat_id}",
            correlation_id=correlation_id,
            outcome=outcome,
            agent_id=getattr(self, "_agent_id", None) or None,
            reason=reason,
            meta=meta,
        )

    def _get_denial_collapser(self) -> RepeatCollapser:
        collapser = self.__dict__.get("_denial_collapser")
        if collapser is None:
            collapser = RepeatCollapser()
            self._denial_collapser = collapser
        return collapser

    def _record_denied(
        self,
        *,
        action: str,
        chat_id: str,
        user_id: Any = None,
        reason: str,
        correlation_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Record an unauthorized Telegram bridge command, message, or button refusal."""
        self._get_denial_collapser().record_and_log(
            log,
            level=logging.WARNING,
            who=self._tg_caller_who(user_id, chat_id),
            surface="telegram",
            action=action,
            target=f"chat:{chat_id}",
            correlation_id=correlation_id,
            outcome="denied",
            agent_id=getattr(self, "_agent_id", None) or None,
            reason=reason,
            meta=meta,
        )

    async def _refuse_press(self, query, handler: str) -> None:
        """Tell the presser it is not theirs to answer; leave the message and the
        pending request untouched so the owner can still press the same buttons."""
        user_id = getattr(getattr(query, "from_user", None), "id", None)
        chat_id = str(getattr(getattr(getattr(query, "message", None), "chat", None), "id", None) or "")
        log.info("Refused a %s button press from user %s in chat %s: not the owner",
                 handler, user_id, chat_id)
        self._record_denied(
            action=f"callback_{handler}",
            chat_id=chat_id,
            user_id=user_id,
            reason="not_owner",
        )
        try:
            await query.answer("Only the owner can answer this.", show_alert=True)
        except Exception as e:
            log.info("Could not answer a refused %s press: %s", handler, e)

    async def _handle_message(self, update, context):
        """Handle incoming text message: it joins the chat's burst."""
        chat_id = str(update.effective_chat.id)
        message_text = update.message.text
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        # Check authorization — silent drop
        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="message_text",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        # Check if we have a message handler
        if not self._message_handler:
            self._record_action(
                action="message_text",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="no_message_handler",
                meta=self._user_meta(user, {"chars": len(message_text or "")}),
                level=logging.WARNING,
            )
            await update.message.reply_text("⚠️ Message handler not configured. Cannot process message.")
            return

        await self._show_chat_action(context, chat_id, "typing")

        sender_name = self._sender_name_of(update)

        log.info(
            "Processing Telegram message from chat %s (%s, %d chars)",
            chat_id, sender_name, len(message_text or ""),
        )

        from_owner = self._is_owner_message(update)
        conversation_id = self._conversation_id_for(chat_id, from_owner)
        try:
            self._start_new_cc_chain(conversation_id)

            # Pattern D: Check if message is @CC-only (no @Ark) — skip Ark processing,
            # save to history and broadcast cc_agent_mention for real CC to pick up
            # By the rule _check_agent_cc_mention wakes CC by: a name in a quote or in code
            # skipped Ark here and woke nobody there.
            from dpc_client_core.service import mentions_in
            _tg_mentions = mentions_in(message_text)
            if "cc" in _tg_mentions and "ark" not in _tg_mentions:
                log.info(f"@CC-only Telegram message in {conversation_id} — skipping Ark, broadcasting for CC")
                # Save to history so CC can see it
                if self._agent_manager:
                    monitor = self._agent_manager._get_or_create_agent_monitor(conversation_id)
                    from dpc_client_core.dpc_agent.utils import utc_now_iso
                    monitor.add_message(
                        role="user",
                        content=message_text,
                        timestamp=utc_now_iso(),
                        sender_node_id=getattr(self._agent_manager.service.p2p_manager, "node_id", "telegram"),
                        sender_name=sender_name,
                        source="telegram",
                        message_source=TELEGRAM_OWNER_MESSAGE_SOURCE if from_owner else "telegram",
                        telegram_chat_id=chat_id,
                        sender_type="human" if from_owner else None,
                    )
                    monitor.save_history()
                    # Broadcast cc_agent_mention for CC's MCP bridge
                    service = getattr(self._agent_manager, 'service', None)
                    if service:
                        await service._check_agent_cc_mention(
                            conversation_id, message_text, "", self._agent_manager
                        )
                        # Push updated history to DPC UI
                        if self._unified_conversation and conversation_id == self._agent_id:
                            await self._broadcast_history_to_ui(conversation_id)
                self._record_action(
                    action="message_text",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="ok",
                    meta=self._user_meta(
                        user,
                        {
                            "conversation_id": conversation_id,
                            "from_owner": from_owner,
                            "chars": len(message_text or ""),
                            "cc_only": True,
                        },
                    ),
                )
                return  # Skip Ark's process_message
        except Exception as e:
            self._record_action(
                action="message_text",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                meta=self._user_meta(user, {"conversation_id": conversation_id}),
                level=logging.WARNING,
            )
            log.error(f"Error processing Telegram message: {e}", exc_info=True)
            await update.message.reply_text(f"❌ Error processing message: {escape_markdown(str(e)[:200])}", parse_mode="MarkdownV2")
            return

        self._record_action(
            action="message_text",
            chat_id=chat_id,
            user_id=user_id,
            outcome="ok",
            meta=self._user_meta(
                user,
                {
                    "conversation_id": conversation_id,
                    "from_owner": from_owner,
                    "chars": len(message_text or ""),
                },
            ),
        )
        item, owner = self._reserve_burst_slot(chat_id, "text", update, context, sender_name)
        self._fill_burst_slot(item, text=message_text)
        if owner:
            await self._run_bursts(chat_id, item.burst)

    async def _handle_voice_message(self, update, context):
        """
        Handle incoming voice message from Telegram with transcription.

        Downloads the voice file, transcribes it using Whisper, and puts the
        transcribed text into the chat's burst at the place the voice arrived.

        Args:
            update: Telegram Update object
            context: Telegram Context object
        """
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        # Check authorization — silent drop
        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="message_voice",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        # Check if we have a message handler
        if not self._message_handler:
            self._record_action(
                action="message_voice",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="no_message_handler",
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await update.message.reply_text("⚠️ Message handler not configured. Cannot process voice message.")
            return

        voice = getattr(update.message, "voice", None)
        voice_meta = self._user_meta(
            user,
            {
                "duration": getattr(voice, "duration", None),
                "file_size": getattr(voice, "file_size", None),
            },
        )
        item, owner = self._reserve_burst_slot(
            chat_id, "voice", update, context, self._sender_name_of(update))
        transcription_text = None
        try:
            transcription_text = await self._transcribe_voice(update, context, chat_id)
        finally:
            if transcription_text:
                self._record_action(
                    action="message_voice",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="ok",
                    meta=voice_meta,
                )
                self._fill_burst_slot(item, text=transcription_text)
            else:
                self._record_action(
                    action="message_voice",
                    chat_id=chat_id,
                    user_id=user_id,
                    outcome="error",
                    reason="transcription_failed",
                    meta=voice_meta,
                    level=logging.WARNING,
                )
                self._drop_burst_slot(item)
        if owner:
            await self._run_bursts(chat_id, item.burst)

    async def _transcribe_voice(self, update, context, chat_id: str) -> Optional[str]:
        """The voice message's transcript, or None after telling the sender why not."""
        voice = update.message.voice

        # Get voice metadata
        duration = voice.duration
        file_size = voice.file_size
        file_id = voice.file_id

        log.info(f"Processing voice message from chat {chat_id} (duration: {duration}s, size: {file_size} bytes)")

        await self._show_chat_action(context, chat_id, "upload_voice")

        import tempfile

        voice_path = None
        try:
            # Download voice file to temp directory (not agent storage)
            with tempfile.NamedTemporaryFile(suffix=".ogg", prefix="tg_voice_", delete=False) as tmp:
                voice_path = Path(tmp.name)

            file = await self._bot.get_file(file_id)
            await file.download_to_drive(voice_path)
            log.info(f"Downloaded voice file to temp: {voice_path}")

            # Transcribe if enabled
            if not self.transcription_enabled:
                await update.message.reply_text("⚠️ Voice transcription is disabled.")
                return None

            service = getattr(self._agent_manager, 'service', None)
            if not service or not hasattr(service, 'transcribe_audio'):
                await update.message.reply_text("⚠️ Transcription service not available.")
                return None

            with open(voice_path, "rb") as f:
                audio_base64 = base64.b64encode(f.read()).decode("utf-8")

            # The agent's own Voice model (Agent Configuration); none = the node's
            # automatic choice, as before.
            own_voice = (getattr(self._agent_manager, "config", None) or {}).get("voice_provider_alias")
            transcription_result = await service.transcribe_audio(
                audio_base64=audio_base64,
                mime_type="audio/ogg",
                **({"provider_alias": own_voice} if own_voice else {}),
            )

            transcription_text = transcription_result.get("text", "")
            provider = transcription_result.get("provider", "unknown")
            log.info(f"Transcribed voice message ({len(transcription_text)} chars, provider: {provider})")

            if not transcription_text:
                await update.message.reply_text("⚠️ No speech detected in voice message.")
                return None

            await update.message.reply_text(
                f"📝 *Transcription:*\n{escape_markdown(transcription_text)}",
                parse_mode="MarkdownV2"
            )
            await self._show_chat_action(context, chat_id, "typing")
            return transcription_text

        except Exception as e:
            log.error(f"Error processing voice message: {e}", exc_info=True)
            await update.message.reply_text(f"❌ Error processing voice message: {str(e)[:200]}")
            return None
        finally:
            if voice_path:
                try:
                    voice_path.unlink(missing_ok=True)
                except Exception:
                    pass

    async def _handle_photo_message(self, update, context):
        """
        Handle incoming photo message from Telegram.

        Downloads the highest-resolution photo, encodes it as base64, and puts
        it into the chat's burst. A run carries one image (`process_message`
        takes one `image_base64`), so a photo is its own run, after the text
        gathered before it. The agent's llm_adapter puts the image in the
        turn's tools call where its provider serves images beside tools, or
        injects a description of it as text (`DpcLlmAdapter._chat`).
        """
        chat_id = str(update.effective_chat.id)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)

        # Check authorization — silent drop
        if chat_id not in self.allowed_chat_ids:
            self._record_denied(
                action="message_photo",
                chat_id=chat_id,
                user_id=user_id,
                reason="chat_not_allowed",
            )
            return

        if not self._message_handler:
            self._record_action(
                action="message_photo",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason="no_message_handler",
                meta=self._user_meta(user),
                level=logging.WARNING,
            )
            await update.message.reply_text("⚠️ Message handler not configured. Cannot process photo.")
            return

        # Telegram sends multiple sizes; pick the largest (last in the list)
        photo = update.message.photo[-1]
        caption = update.message.caption or ""
        photo_meta = self._user_meta(
            user,
            {"has_caption": bool(caption), "caption_len": len(caption)},
        )

        log.info(
            "Processing photo from chat %s (file_id=%s, caption_len=%d)",
            chat_id, photo.file_id, len(caption),
        )
        await self._show_chat_action(context, chat_id, "typing")

        item, owner = self._reserve_burst_slot(
            chat_id, "photo", update, context, self._sender_name_of(update))
        try:
            # Download photo from Telegram
            file = await self._bot.get_file(photo.file_id)
            photo_bytes = await file.download_as_bytearray()
            image_base64 = base64.b64encode(bytes(photo_bytes)).decode("utf-8")

            conversation_id = self._conversation_id_for(chat_id, item.from_owner)
            attachment = self._keep_incoming_photo(
                conversation_id, bytes(photo_bytes), update.message.message_id
            )
            self._fill_burst_slot(
                item,
                # Use caption as message text; fall back to a generic prompt
                text=caption if caption else "Please analyze this image.",
                image_base64=image_base64,
                caption=caption,
                attachment=attachment,
            )
            self._record_action(
                action="message_photo",
                chat_id=chat_id,
                user_id=user_id,
                outcome="ok",
                meta=self._user_meta(
                    user,
                    {
                        "conversation_id": conversation_id,
                        "has_caption": bool(caption),
                        "caption_len": len(caption),
                    },
                ),
            )
        except Exception as e:
            self._record_action(
                action="message_photo",
                chat_id=chat_id,
                user_id=user_id,
                outcome="error",
                reason=type(e).__name__,
                meta=photo_meta,
                level=logging.WARNING,
            )
            self._drop_burst_slot(item)
            log.error(f"Error processing photo message: {e}", exc_info=True)
            await update.message.reply_text(f"❌ Error processing photo: {str(e)[:200]}")
        if owner:
            await self._run_bursts(chat_id, item.burst)

    # -- a burst: messages sent in a row become one run ------------------------

    def _reserve_burst_slot(self, chat_id: str, kind: str, update, context,
                            sender_name: str) -> tuple:
        """Take the message's place in its chat's order, on arrival.

        Returns the slot and whether this handler owns the burst, that is,
        opened it and so runs it (`_run_bursts`) once its own message is ready.
        """
        burst = self._bursts.get(chat_id)
        owner = burst is None
        if owner:
            burst = self._bursts[chat_id] = _ChatBurst()
        item = _BurstItem(kind=kind, update=update, context=context,
                          sender_name=sender_name, arrived_at=time.monotonic(), burst=burst,
                          from_owner=self._is_owner_message(update))
        burst.items.append(item)
        burst.changed.set()
        return item, owner

    @staticmethod
    def _fill_burst_slot(item: _BurstItem, **fields: Any) -> None:
        """The message is ready to go into a run; a dropped slot stays dropped."""
        if item.dropped:
            return
        for key, value in fields.items():
            setattr(item, key, value)
        item.ready = True
        if item.burst is not None:
            item.burst.changed.set()

    def _drop_chat_burst(self, chat_id: str) -> int:
        """Drop what the chat has gathered and not yet handed to the agent.

        Returns how many messages went. A worker waiting for quiet or at the
        run gate is cancelled, so its place in line goes too; a run already
        started is the agent's, and its Stop is the loop's own. A burst a Stop
        already took out of the gate's line is left to `_close_stopped_burst`,
        which records it and tells the chat itself.
        """
        burst = self._bursts.get(chat_id)
        if burst is None:
            return 0
        worker = burst.worker
        waiting = worker is not None and not worker.done() and not burst.running
        if waiting and worker.cancelling():
            return 0
        items = list(burst.items)
        burst.items.clear()
        for item in items:
            item.dropped = True
        burst.changed.set()
        # A message after this opens a burst of its own.
        del self._bursts[chat_id]
        if waiting and worker is not asyncio.current_task():
            worker.cancel()
        if items:
            log.info("Dropped %d gathered Telegram message(s) in chat %s", len(items), chat_id)
        return len(items)

    def drop_bursts(self) -> int:
        """A Stop on the agent: drop every chat's burst, tell each chat once.

        Returns how many messages went in all. The line goes out on its own
        task: the Stop that calls this is not async.
        """
        total = 0
        for chat_id in list(self._bursts):
            dropped = self._drop_chat_burst(chat_id)
            if not dropped:
                continue
            total += dropped
            text = f"⏹ Stopped from the desktop; {self._dropped_messages(dropped)}."
            try:
                task = asyncio.get_running_loop().create_task(self._send_burst_notice(chat_id, text))
            except RuntimeError:  # no loop: nothing to send with
                continue
            self._burst_notice_tasks.add(task)
            task.add_done_callback(self._burst_notice_tasks.discard)
        return total

    async def _send_burst_notice(self, chat_id: str, text: str) -> None:
        try:
            await self.send_markdown(chat_id, text)
        except Exception as e:
            log.warning("Could not tell Telegram chat %s its messages were dropped: %s", chat_id, e)

    @staticmethod
    def _dropped_messages(count: int) -> str:
        return f"dropped {count} message{'' if count == 1 else 's'} not yet sent to the agent"

    @staticmethod
    def _drop_burst_slot(item: _BurstItem) -> None:
        """The message will not reach the agent (no speech, failed download)."""
        item.dropped = True
        burst = item.burst
        if burst is not None:
            burst.items[:] = [i for i in burst.items if i is not item]
            burst.changed.set()

    async def _run_bursts(self, chat_id: str, burst: Optional[_ChatBurst] = None) -> None:
        """Run the chat's burst until nothing is left in it.

        Each round waits for the chat to go quiet, then starts one run with
        everything gathered by the moment the run actually starts. What arrives
        during the run is the next round's.

        `burst` is the one its owner opened: a burst dropped (`_drop_chat_burst`)
        while its owner still prepared its message is not run, and neither is
        the next one the chat opened since, which has an owner of its own.
        """
        if burst is None:
            burst = self._bursts.get(chat_id)
        if burst is None or self._bursts.get(chat_id) is not burst:
            return
        burst.worker = asyncio.current_task()
        try:
            while burst.items:
                await self._wait_for_burst_quiet(burst)
                if not burst.items:
                    break
                try:
                    await self._start_burst_run(chat_id, burst)
                except Exception as e:
                    # Never seen; without this a fault before the drain would
                    # spin the loop on the same messages.
                    log.error("Telegram burst for chat %s failed, %d message(s) not delivered: %s",
                              chat_id, len(burst.items), e, exc_info=True)
                    break
        finally:
            if self._bursts.get(chat_id) is burst:
                del self._bursts[chat_id]

    async def _wait_for_burst_quiet(self, burst: _ChatBurst) -> None:
        """Until the burst may start: quiet and every message ready, or the ceiling.

        The ceiling starts the run only once its first message is ready; a
        voice message still being transcribed keeps its place at the front.
        """
        while burst.items:
            now = time.monotonic()
            items = burst.items
            settled = all(i.ready for i in items)
            quiet_at = items[-1].arrived_at + self._burst_quiet_seconds
            ceiling_at = items[0].arrived_at + self._burst_ceiling_seconds
            if settled and now >= quiet_at:
                return
            if items[0].ready and now >= ceiling_at:
                return
            deadlines = [ceiling_at] if items[0].ready else []
            if settled:
                deadlines.append(quiet_at)
            timeout = max(0.0, min(deadlines) - now) if deadlines else None
            burst.changed.clear()
            try:
                await asyncio.wait_for(burst.changed.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def _take_burst_batch(burst: _ChatBurst) -> List[_BurstItem]:
        """What one run carries, taken out of the burst at the run's start.

        The ready messages from the front, in order, up to a photo or a message
        still being prepared; a photo at the front goes alone.
        """
        items = burst.items
        if not items or not items[0].ready:
            return []
        if items[0].kind == "photo":
            batch = [items[0]]
        else:
            batch = []
            for item in items:
                if not item.ready or item.kind == "photo":
                    break
                batch.append(item)
        del items[:len(batch)]
        return batch

    async def _start_burst_run(self, chat_id: str, burst: _ChatBurst) -> None:
        """Wait at the agent's run gate, drain the burst once through, run.

        The bridge takes the gate itself, registered and stoppable the way
        `process_message` registers, so a chat gathering behind a busy agent
        shows as waiting and a Stop in it drops what was gathered. The
        `process_message` called inside passes through the gate this task holds.
        """
        # Where the chat waits; the batch taken at the gate decides where it runs
        # (`_conversation_id_for`): the owner's only if he sent every message in it.
        conversation_id = self._conversation_id_for(
            chat_id, bool(burst.items) and all(i.from_owner for i in burst.items))
        gate = getattr(self._agent_manager, "_run_gate", None) if self._agent_manager else None
        outcome = None
        if isinstance(gate, RunGate):
            entry = {
                "conversation_id": conversation_id,
                "conversation_title": turn_title(
                    getattr(self._agent_manager, "service", None), conversation_id),
            }
            try:
                async with gate.hold(entry, stoppable=True):
                    batch = self._take_burst_batch(burst)
                    if batch:
                        conversation_id = self._conversation_id_for(
                            chat_id, all(i.from_owner for i in batch))
                        outcome = await self._run_burst_batch(chat_id, conversation_id, batch, burst)
            except StoppedWhileWaiting:
                await self._close_stopped_burst(conversation_id, burst)
                return
        else:
            batch = self._take_burst_batch(burst)
            if batch:
                conversation_id = self._conversation_id_for(
                    chat_id, all(i.from_owner for i in batch))
                outcome = await self._run_burst_batch(chat_id, conversation_id, batch, burst)
        if outcome is not None:
            await self._answer_burst(conversation_id, *outcome)

    @staticmethod
    def _burst_message(batch: List[_BurstItem]) -> str:
        """The request one run carries: a single message as it was written,
        several under a line that says how many, each its own paragraph."""
        if len(batch) == 1:
            return batch[0].text
        senders = {i.sender_name for i in batch}
        parts = [f"[{len(batch)} messages sent in a row]"]
        for item in batch:
            parts.append(f"{item.sender_name}: {item.text}" if len(senders) > 1 else item.text)
        return "\n\n".join(parts)

    async def _run_burst_batch(self, chat_id: str, conversation_id: str,
                               batch: List[_BurstItem], burst: _ChatBurst) -> tuple:
        """Hand one batch to the agent; returns (batch, response, error)."""
        last = batch[-1]
        # The owner's turn only if he sent every message it carries; decided before
        # the record, which says which turn it was.
        from_owner = bool(batch) and all(item.from_owner for item in batch)
        # Set before the first await: the batch is out of the burst already, so
        # a drop from here on must leave this run alone (`_drop_chat_burst`).
        burst.running = True
        self._serving[conversation_id] = chat_id
        try:
            await self._show_chat_action(last.context, chat_id, "typing")
            self._start_new_cc_chain(conversation_id)
            if batch[0].kind == "photo":
                photo = batch[0]
                kwargs = dict(
                    message=photo.text,
                    image_base64=photo.image_base64,
                    image_mime="image/jpeg",
                    image_caption=photo.caption or None,
                    attachments=[photo.attachment] if photo.attachment else None,
                )
            else:
                message = self._burst_message(batch)
                # B1a: Save user message to monitor and broadcast to UI BEFORE agent
                # processing, so the message appears in DPC UI immediately (not after response).
                # B1b: Prefix sender_name so Ark sees message source (Telegram vs DPC UI).
                if (self._agent_manager and self._unified_conversation
                        and conversation_id == self._agent_id):
                    monitor = self._agent_manager._get_or_create_agent_monitor(conversation_id)
                    from dpc_client_core.dpc_agent.utils import utc_now_iso
                    monitor.add_message(
                        role="user",
                        content=message,
                        timestamp=utc_now_iso(),
                        sender_node_id=getattr(self._agent_manager.service.p2p_manager, "node_id", "telegram"),
                        sender_name=last.sender_name,
                        source="telegram",
                        message_source=TELEGRAM_OWNER_MESSAGE_SOURCE if from_owner else "telegram",
                        telegram_chat_id=chat_id,
                        sender_type="human" if from_owner else None,
                    )
                    monitor.save_history()
                    await self._broadcast_history_to_ui(conversation_id)
                    skip_history = True
                else:
                    skip_history = False
                kwargs = dict(message=message, _skip_history=skip_history)

            # Call the message handler (agent_manager.process_message)
            response = await self._message_handler(
                conversation_id=conversation_id,
                include_context=True,
                sender_name=last.sender_name,
                telegram_chat_id=chat_id,  # Enables reply routing for scheduled tasks
                message_source=TELEGRAM_OWNER_MESSAGE_SOURCE if from_owner else "telegram",
                **kwargs,
            )
            return batch, response, None
        except Exception as e:
            return batch, None, e
        finally:
            burst.running = False
            if self._serving.get(conversation_id) == chat_id:
                del self._serving[conversation_id]

    async def _answer_burst(self, conversation_id: str, batch: List[_BurstItem],
                            response: Optional[str], error: Optional[Exception]) -> None:
        """One answer per run, as a reply to the last message it carried."""
        update = batch[-1].update
        if error is None:
            # Send response (Markdown rendered as Telegram HTML, split if needed)
            try:
                await self._reply_markdown(update, response, conversation_id=conversation_id)
            except Exception as e:
                log.error(f"Error sending Telegram reply: {e}", exc_info=True)
            finally:
                # Always push updated history to DPC chat UI in unified_conversation mode
                if (self._unified_conversation and self._agent_manager
                        and conversation_id == self._agent_id):
                    await self._broadcast_history_to_ui(conversation_id)
            return

        error_str = str(error)
        try:
            if batch[0].kind == "photo":
                log.error(f"Error processing photo message: {error}", exc_info=error)
                await update.message.reply_text(f"❌ Error processing photo: {error_str[:200]}")
                return
            log.error(f"Error processing Telegram message: {error}", exc_info=error)
            # Check for context limit errors
            if "too large" in error_str.lower() or "context" in error_str.lower() and "token" in error_str.lower():
                await update.message.reply_text(
                    "⚠️ *Context Limit Reached*\n\n"
                    "The conversation has reached its token limit\\.\n\n"
                    "Use `/newsession` to start a fresh conversation\\.",
                    parse_mode="MarkdownV2"
                )
            else:
                await update.message.reply_text(f"❌ Error processing message: {escape_markdown(error_str[:200])}", parse_mode="MarkdownV2")
        except Exception as e:
            log.error(f"Error sending Telegram error reply: {e}", exc_info=True)

    async def _close_stopped_burst(self, conversation_id: str, burst: _ChatBurst) -> None:
        """A Stop reached the chat while its burst waited at the gate: drop it all.

        What `process_message` does for one message stopped in line, for the
        whole burst: one record of what was sent, closed as stopped, and the
        same notice as the answer. Messages still being prepared are dropped
        with the rest.
        """
        items = list(burst.items)
        burst.items.clear()
        for item in items:
            item.dropped = True
        ready = [i for i in items if i.ready]
        log.info("Stop dropped %d gathered Telegram message(s) in %s", len(items), conversation_id)
        if not ready:
            return
        closer = getattr(self._agent_manager, "_close_turn_stopped_while_waiting", None)
        if not callable(closer):
            return
        attachments = [i.attachment for i in ready if i.kind == "photo" and i.attachment]
        from_owner = all(i.from_owner for i in ready)
        try:
            notice = closer(
                message=self._burst_message(ready),
                conversation_id=conversation_id,
                attachments=attachments or None,
                sender_name=ready[-1].sender_name,
                message_source=TELEGRAM_OWNER_MESSAGE_SOURCE if from_owner else "telegram",
                telegram_chat_id=str(ready[-1].update.effective_chat.id),
            )
            await self._reply_markdown(ready[-1].update, notice, conversation_id=conversation_id)
        except Exception as e:
            log.error(f"Error closing a stopped Telegram burst: {e}", exc_info=True)
        finally:
            if (self._unified_conversation and self._agent_manager
                    and conversation_id == self._agent_id):
                await self._broadcast_history_to_ui(conversation_id)

    def _keep_incoming_photo(
        self, conversation_id: str, photo_bytes: bytes, message_id: int
    ) -> Optional[Dict[str, Any]]:
        """Write the photo beside its conversation and describe it as an attachment.

        Location and shape are the conversation-level bridge's, not a second
        convention invented here: `telegram_coordinator._handle_photo` already
        saves into `<conversation>/files/telegram_photo_<id>.jpg` and hangs a
        dict of the same keys on the message, which `add_message` persists and
        the interface already renders.

        Without it the record of the turn is the caption alone. The picture
        still reaches the model — it travels separately as base64 — so the
        conversation keeps a question about a screenshot with no screenshot,
        and the vision description that answered it is not kept either.

        A failure here must not cost the message: the model still receives the
        image, so this logs and returns None rather than raising.
        """
        try:
            from dpc_protocol.paths import dpc_home
            files_dir = dpc_home() / "conversations" / conversation_id / "files"
            files_dir.mkdir(parents=True, exist_ok=True)
            filename = f"telegram_photo_{message_id}.jpg"
            path = files_dir / filename
            path.write_bytes(photo_bytes)
            return {
                "type": "image",
                "filename": filename,
                "file_path": str(path),
                "size_bytes": len(photo_bytes),
                "mime_type": "image/jpeg",
                "source": "telegram",
                "telegram_message_id": message_id,
            }
        except OSError as e:
            log.warning(
                "Could not keep the incoming photo for %s: %s — the model still sees it, the record will not",
                conversation_id, e,
            )
            return None

    async def _broadcast_history_to_ui(self, conversation_id: str) -> None:
        """
        Broadcast updated conversation history to the DPC chat UI via WebSocket.

        Called after processing a Telegram message in unified_conversation mode so
        the DPC chat panel reflects the Telegram exchange in real time.
        """
        try:
            service = getattr(self._agent_manager, 'service', None)
            if not service:
                return

            # Read history from agent's ConversationMonitor (the actual source of truth),
            # NOT from service.get_conversation_history() which looks up P2P conversations
            # and returns empty for agent conversations — causing UI to go blank (B1 fix).
            monitor = self._agent_manager._agent_monitors.get(conversation_id)
            messages = monitor.get_message_history() if monitor else []
            tokens_used = monitor.current_token_count if monitor else 0
            token_limit = monitor.token_limit if monitor else 0

            # Token warning — same threshold check as UI-triggered agent queries
            if monitor and token_limit > 0 and monitor.should_suggest_extraction():
                usage_percent = tokens_used / token_limit
                await service.local_api.broadcast_event("token_limit_warning", {
                    "conversation_id": conversation_id,
                    "tokens_used": tokens_used,
                    "token_limit": token_limit,
                    "usage_percent": usage_percent,
                    "history_tokens": tokens_used,  # for agent, current_token_count = history_tokens
                    "tokens_after_last_response": monitor._tokens_after_last_response,
                    "tokens_after_last_response_at": monitor._tokens_after_last_response_at,
                })
                log.warning(f"[_broadcast_history_to_ui] Token Warning - {conversation_id}: "
                            f"{usage_percent * 100:.1f}% of context window used ({tokens_used}/{token_limit})")

            # Include thinking content from the last LLM response so the UI can show
            # the "Thoughts" collapsible (same as execute_ai_query direct path).
            # thinking lives in agent._last_usage["thinking"] after process() returns.
            thinking = None
            try:
                agent = self._agent_manager.agent
                last_usage = getattr(agent, '_last_usage', {}) or {}
                thinking = last_usage.get('thinking')
            except Exception:
                pass

            await service.local_api.broadcast_event("agent_history_updated", {
                "conversation_id": conversation_id,
                "messages": messages,
                "message_count": len(messages),
                "tokens_used": tokens_used,
                "token_limit": token_limit,
                "thinking": thinking,
                "tokens_after_last_response": monitor._tokens_after_last_response,
                "tokens_after_last_response_at": monitor._tokens_after_last_response_at,
            })
            log.debug(f"[_broadcast_history_to_ui] Pushed {len(messages)} messages for {conversation_id}")
        except Exception as e:
            log.warning(f"[_broadcast_history_to_ui] Failed to push history: {e}")

    def is_enabled(self) -> bool:
        """Check if bridge is enabled."""
        return self._enabled and self._bot is not None

    async def handle_event(self, event: AgentEvent) -> bool:
        """
        Handle an agent event and forward to Telegram.

        This is the callback for AgentEventEmitter.

        Args:
            event: The agent event

        Returns:
            True if sent successfully, False otherwise
        """
        log.debug(f"[handle_event] Received: {event.type.value}, enabled={self._enabled}, bot={self._bot is not None}")

        if not self._enabled or not self._bot:
            log.warning(f"[handle_event] Bridge not ready (enabled={self._enabled}, bot={self._bot is not None})")
            return False

        # Filter events
        if event.type.value not in self.event_filter:
            log.debug(f"Event filtered out: {event.type.value} not in {self.event_filter}")
            return False

        # Rate limit check
        if not self._check_rate_limit(event.type.value):
            log.warning(f"Rate limited event: {event.type.value}")
            return False

        # Second line of defence, and the one that holds for events this bridge
        # does not own: forward only what came from a conversation Telegram is
        # actually bound to. A group has no binding, so its content has no
        # business in a private chat.
        origin = str((event.data or {}).get("conversation_id") or "")
        if origin.startswith("group-"):
            log.debug(
                "Not forwarding %s from group %s — group chats have no Telegram binding",
                event.type.value, origin,
            )
            return False

        log.debug(f"Sending Telegram notification for event: {event.type.value}")

        # Format message
        try:
            message = self._format_event(event)
        except Exception as e:
            log.error(f"[handle_event] Failed to format event: {e}", exc_info=True)
            return False

        if not message:
            log.warning(f"[handle_event] Empty message for event {event.type.value}")
            return False

        # Send to all allowed chats
        try:
            from telegram.error import NetworkError, TimedOut
            _network_exc = (NetworkError, TimedOut)
        except ImportError:
            _network_exc = (Exception,)  # type: ignore[assignment]

        success = True
        for chat_id in self.allowed_chat_ids:
            try:
                log.debug(f"[handle_event] Calling _send_message for chat_id={chat_id}")
                await self._send_message(chat_id, message)
                log.debug(f"[handle_event] _send_message completed for chat_id={chat_id}")
            except _network_exc:
                # Already logged as WARNING inside _send_single_message — no need to repeat
                success = False
            except Exception as e:
                log.error(f"[handle_event] Failed to send Telegram message to {chat_id}: {e}", exc_info=True)
                success = False

        log.debug(f"[handle_event] Completed with success={success}")
        return success

    def _check_rate_limit(self, event_type: str) -> bool:
        """
        Check if event should be rate limited.

        Args:
            event_type: Type of event

        Returns:
            True if should send, False if rate limited
        """
        now = time.time()

        # Check cooldown for same event type
        last_time = self._last_event_time.get(event_type, 0)
        if now - last_time < self.rate_limit.cooldown_seconds:
            return False

        # Check per-minute limit (global)
        minute_ago = now - 60
        recent_events = [
            t for t in self._event_times.get("global", [])
            if t > minute_ago
        ]

        if len(recent_events) >= self.rate_limit.max_events_per_minute:
            return False

        # Update tracking
        self._last_event_time[event_type] = now
        self._event_times.setdefault("global", []).append(now)

        # Clean old entries
        self._event_times["global"] = [t for t in self._event_times["global"] if t > minute_ago]

        return True

    async def send_chain_response(self, text: str, chat_id: Optional[str] = None) -> None:
        """Forward a chain-triggered agent response to the Telegram chat the turn came from.

        Used by service.py `_invoke_agent_in_agent_chat()` when the last user
        message in the conversation came from Telegram (origin tracking).
        `chat_id` is the `telegram_chat_id` recorded on that message. With none
        recorded, or a chat no longer allowed, nothing is sent: never the first
        allowed chat, which may be somebody else's (Mike's call, 2026-11-08).
        """
        if not self._enabled or not self._bot:
            log.warning("Chain response not delivered to Telegram (bridge disabled)")
            return
        chat = str(chat_id) if chat_id else ""
        if not chat:
            log.info("Chain response not sent to Telegram: the message that woke it recorded no chat")
            return
        if chat not in self.allowed_chat_ids:
            log.info("Chain response not sent to Telegram: chat %s is not an allowed chat", chat)
            return
        await self.send_markdown(chat, text)

    async def _send_message(self, chat_id: str, text: str) -> None:
        """Send Markdown to a chat, rendered; the one door handle_event uses."""
        await self.send_markdown(chat_id, text)

    async def send_markdown(self, chat_id: str, text: str) -> None:
        """Send the agent's Markdown rendered as Telegram HTML.

        Splitting, part labels and the plain-text fallback for a chunk
        Telegram cannot parse live in telegram_format.send_rendered.
        """
        async def post(body: str, parse_mode):
            return await self._post(chat_id, body, parse_mode)

        await send_rendered(post, text)

    async def _post(self, chat_id: str, text: str, parse_mode) -> Any:
        """One sendMessage call under the concurrency cap.

        BadRequest is a NetworkError subclass in python-telegram-bot, so it is
        let through first: it means Telegram refused the text, which
        send_rendered answers with a plain resend, not an outage.
        """
        async with self._send_semaphore:
            try:
                from telegram.error import BadRequest, NetworkError, TimedOut
            except ImportError:  # pragma: no cover
                BadRequest = NetworkError = TimedOut = ()  # type: ignore[assignment,misc]

            try:
                result = await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=parse_mode,
                    disable_notification=False,
                )
                self._network_error_count = 0
                return result
            except BadRequest:
                raise
            except (NetworkError, TimedOut) as e:
                self._network_error_count += 1
                if self._network_error_count <= 3 or self._network_error_count % 50 == 0:
                    log.warning(
                        "[_post] Telegram unreachable (error #%d): %s",
                        self._network_error_count, e,
                    )
                raise

    def _format_event(self, event: AgentEvent) -> str:
        """
        Format event for Telegram message.

        Args:
            event: The agent event

        Returns:
            Markdown; agent-written text (messages, the morning brief) is kept as
            the agent wrote it, data values are escaped to show as written
        """
        emoji = EVENT_EMOJIS.get(event.type.value, "📍")
        timestamp = event.timestamp[11:19] if event.timestamp else "?"  # Just time

        # Event type as title (escape for Markdown)
        title = md_literal(event.type.value.replace("_", " ").title())

        lines = [
            f"{emoji} **{title}**",
            f"⏰ {md_code(timestamp)}",
        ]

        # Add event-specific details
        data = event.data

        # Task events
        if "task_id" in data:
            lines.append(f"📋 Task: {md_code(data['task_id'])}")
        if "task_type" in data:
            lines.append(f"📁 Type: {md_literal(data['task_type'])}")
        if "message_preview" in data:
            preview = md_literal(str(data["message_preview"])[:150])
            lines.append(f"💬 Preview: {preview}")
        if "conversation_id" in data:
            lines.append(f"🔗 Conv: {md_code(str(data['conversation_id'])[:30])}")

        # Tool events
        if "tool" in data:
            lines.append(f"🔧 Tool: {md_code(data['tool'])}")

        # Sleep events — custom formatting
        if event.type == EventType.SLEEP_STATE_CHANGED:
            status = data.get("status", "unknown")
            agent_id = data.get("agent_id", "Agent")
            if status == "sleeping":
                lines = [f"😴 **{md_literal(agent_id)} went to sleep**"]
            elif status == "awake" and data.get("result") == "completed":
                n = data.get("sessions_analyzed", 0)
                lines = [f"☀️ **{md_literal(agent_id)} woke up** — {n} sessions analyzed"]
                brief = data.get("morning_brief", {})
                if brief:
                    summary = brief.get("summary", "")
                    if summary:
                        lines.append("")
                        lines.append(str(summary))
                    last = brief.get("last_session")
                    if last:
                        lines.append("")
                        lines.append("**Where we left off:**")
                        for item in last.get("what_was_done", [])[:5]:
                            lines.append(f"• {item}")
                        stopped = last.get("where_stopped", "")
                        if stopped:
                            lines.append(f"_Stopped:_ {stopped}")
                        pending = last.get("pending_items", [])
                        if pending:
                            lines.append("")
                            lines.append("**Pending:**")
                            for p in pending[:5]:
                                lines.append(f"• {p}")
                    decisions = brief.get("key_decisions", [])
                    if decisions:
                        lines.append("")
                        lines.append("**Key decisions:**")
                        for d in decisions[:5]:
                            text = d.get("decision", d) if isinstance(d, dict) else d
                            lines.append(f"• {text}")
                    unresolved = brief.get("unresolved", [])
                    if unresolved:
                        lines.append("")
                        lines.append("**Unresolved:**")
                        for u in unresolved[:5]:
                            text = u.get("topic", u) if isinstance(u, dict) else u
                            lines.append(f"• {text}")
            elif status == "awake" and data.get("result") == "error":
                err = md_literal(str(data.get("error", "unknown"))[:200])
                lines = [f"❌ **{md_literal(agent_id)} sleep error:** {err}"]
            else:
                lines = [f"😴 **{md_literal(agent_id)}** — {md_literal(status)}"]
            return "\n".join(lines)

        if "files_modified" in data:
            lines.append(f"📄 Files: {data['files_modified']}")
        if "changes_applied" in data:
            lines.append(f"✏️ Changes: {data['changes_applied']}")

        # Code modified
        if "path" in data:
            lines.append(f"📄 Path: {md_code(data['path'])}")

        # Description/result - escape these as they contain free-form text
        if "description" in data:
            desc = md_literal(str(data["description"])[:500])  # Increased from 200
            lines.append(f"📝 {desc}")
        # Note: result is intentionally not included in the task_completed notification.
        # The full response is already sent directly via reply_text before this notification,
        # so including a truncated copy here would be confusing and redundant.

        # Error
        if "error" in data:
            error = md_literal(str(data["error"])[:500])  # Increased from 200
            lines.append(f"❌ Error: {error}")

        # Agent-initiated message (special formatting)
        if event.type == EventType.AGENT_MESSAGE:
            priority = data.get("priority", "normal")
            priority_emojis = {"urgent": "🔴", "high": "🟠", "normal": "🟡", "low": "🟢"}
            priority_emoji = priority_emojis.get(priority, "📍")

            # Rebuild lines for AGENT_MESSAGE with priority
            lines = [f"{priority_emoji} **Message from Agent** ({priority})"]

            if "message" in data:
                # The agent's own Markdown, rendered on send; no truncation,
                # send_rendered splits under the limit.
                msg = str(data["message"])
                lines.append(f"\n{msg}")

        return "\n".join(lines)

    async def send_test_message(self) -> bool:
        """
        Send a test message to verify bridge is working.

        Returns:
            True if sent successfully
        """
        if not self._enabled or not self._bot:
            return False

        test_message = """🤖 *DPC Agent Telegram Bridge*

✅ Connection successful!

You will receive notifications for agent events:
• Task completions and failures
• Code modifications
• Budget warnings

Configure event types in `~/.dpc/config.ini` [dpc_agent_telegram] section.
"""

        for chat_id in self.allowed_chat_ids:
            try:
                await self._send_message(chat_id, test_message)
            except Exception as e:
                log.error(f"Failed to send test message to {chat_id}: {e}")
                return False

        return True

    def get_status(self) -> Dict[str, Any]:
        """Get bridge status."""
        return {
            "enabled": self._enabled,
            "bot_connected": self._bot is not None,
            "chat_count": len(self.allowed_chat_ids),
            "event_filter": list(self.event_filter),
            "transcription_enabled": self.transcription_enabled,
            "unified_conversation": self._unified_conversation,
            "rate_limit": {
                "max_per_minute": self.rate_limit.max_events_per_minute,
                "cooldown_seconds": self.rate_limit.cooldown_seconds,
            },
        }


def create_telegram_bridge_callback(bridge: AgentTelegramBridge, agent_id: Optional[str] = None):
    """
    Create a callback function for AgentEventEmitter.

    Usage:
        bridge = AgentTelegramBridge(bot_token, chat_ids)
        await bridge.start()
        emitter.add_listener(create_telegram_bridge_callback(bridge, agent_id="agent_001"))

    Args:
        bridge: The AgentTelegramBridge instance
        agent_id: If set, only handle events whose conversation_id matches this agent.
                  Events without a conversation_id (e.g. lifecycle) are always handled.

    Returns:
        Callback function suitable for add_listener()
    """
    async def callback(event: AgentEvent) -> None:
        # Filter out events that belong to a different agent conversation
        if agent_id is not None:
            event_conv_id = event.data.get("conversation_id")
            event_agent_id = event.data.get("agent_id")
            if event_conv_id is not None and event_conv_id != agent_id:
                log.debug(
                    f"[TelegramBridge Callback] Skipping event {event.type.value} "
                    f"for conversation '{event_conv_id}' (bridge owns '{agent_id}')"
                )
                return
            if event_agent_id is not None and event_agent_id != agent_id:
                log.debug(
                    f"[TelegramBridge Callback] Skipping event {event.type.value} "
                    f"from agent '{event_agent_id}' (bridge owns '{agent_id}')"
                )
                return

        log.debug(f"[TelegramBridge Callback] Received event: {event.type.value}, bridge_enabled={bridge._enabled}")
        try:
            result = await bridge.handle_event(event)
            log.debug(f"[TelegramBridge Callback] Event handled, result={result}")
        except Exception as e:
            log.error(f"[TelegramBridge Callback] Error handling event: {e}", exc_info=True)

    callback.__name__ = "telegram_bridge_callback"
    return callback
