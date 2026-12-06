# dpc-client/core/dpc_client_core/local_api.py

import asyncio
import json
import logging
import os
import re
import secrets
import stat
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Optional
import websockets
from websockets.server import WebSocketServerProtocol

if TYPE_CHECKING:
    from .service import CoreService

logger = logging.getLogger(__name__)
ui_logger = logging.getLogger("dpc_ui")

# Off by default: this logs a line per outbound frame, and the paths it watches
# are the busy ones (agent progress is fire-and-forget, hundreds per second at
# browse_page start). Turn on with DPC_DEBUG_WS=1 when chasing corrupted frames
# — S145 measured 558 of them in 50ms, and the only reason it stayed a guess
# for a day is that broadcast_event said nothing about itself.
_DEBUG_WS = os.environ.get("DPC_DEBUG_WS") == "1"

# Local API authentication: a fresh random token is generated on every backend
# startup and written to ~/.dpc/.ws_token. The frontend reads this file via a
# Tauri command and presents the token as the first message on each WebSocket
# connection. Without this, any local process could connect to ws://127.0.0.1:9999
# and invoke backend commands.
from dpc_protocol.paths import dpc_home, resolve_module_home

_INITIAL_WS_TOKEN_PATH = dpc_home() / ".ws_token"
WS_TOKEN_PATH = _INITIAL_WS_TOKEN_PATH
AUTH_TIMEOUT_SECONDS = 5.0

# The largest message the server reads from the UI (websockets' max_size). A
# larger one closes the socket with 1009 — on 2026-10-28 the UI echoed a whole
# group history back through ui_log, past this limit, and reconnected in a loop.
MAX_INCOMING_MESSAGE_BYTES = 10 * 1024 * 1024

# What a message to the UI should stay under: well below the limit above, which
# a UI echo of it would meet, and below what a webview is known to take. Not
# enforced — a larger message is sent and logged with its name and size.
OUTGOING_MESSAGE_WARN_BYTES = 4 * 1024 * 1024


def _warn_if_oversized(label: str, message: str) -> None:
    """Name a message to the UI that is past OUTGOING_MESSAGE_WARN_BYTES."""
    # json.dumps escapes non-ASCII by default, so characters are bytes here.
    size = len(message)
    if size > OUTGOING_MESSAGE_WARN_BYTES:
        logger.warning(
            "Local API message '%s' is %d bytes, over the %d-byte bound",
            label, size, OUTGOING_MESSAGE_WARN_BYTES,
        )


def _log_closed(e: Exception) -> None:
    """Say why the UI socket closed when the reason is a message too big."""
    # `sent` is 1009 when this server refused the message, `rcvd` when the UI did.
    for side in ("sent", "rcvd"):
        frame = getattr(e, side, None)
        if frame is not None and getattr(frame, "code", None) == 1009:
            logger.warning(
                "UI connection closed with 1009 (%s): a message exceeded a size limit "
                "(this server reads up to %d bytes): %s",
                side, MAX_INCOMING_MESSAGE_BYTES, getattr(frame, "reason", ""),
            )
            return
    logger.debug("UI client connection closed: %s", e)


def sends_own_response(handler):
    """Dispatch as a task; the handler answers the client itself.

    It is handed command_id and _websocket and is responsible for the reply.
    """
    handler.dpc_sends_own_response = True
    return handler


def slow_command(handler):
    """Dispatch as a task and answer normally when it returns.

    The message loop otherwise awaits each handler inline, so one slow command
    holds back every request behind it on the same socket. Mark a handler that
    waits on something outside this process — a model, a peer, a remote API.
    Marking changes ordering: this command may finish after commands sent later,
    so do not mark one whose effect a following command depends on. It also lets
    two of the same command overlap, so a handler that must not overlap with
    itself takes its own lock.
    """
    handler.dpc_slow = True
    return handler

_UI_LOG_LEVELS = {
    "debug": ui_logger.debug,
    "info":  ui_logger.info,
    "warn":  ui_logger.warning,
    "error": ui_logger.error,
}

# Explicit allowlist of commands the UI is permitted to invoke.
# Any command not listed here is rejected, regardless of whether a method
# with that name exists on CoreService.
ALLOWED_COMMANDS: frozenset = frozenset({
    # Status & connection
    "get_status",
    "connect_to_peer",
    "connect_via_dht",
    "test_port",  # the CLI's check before connect_to_peer
    "disconnect_from_peer",
    # Block / Unblock: blocked_nodes in privacy_rules.json
    "block_peer",
    "unblock_peer",
    # Hub
    "login_to_hub",
    "disconnect_from_hub",
    # Providers
    "list_providers",
    "get_providers_list",
    "get_default_providers",
    "get_providers_config",
    "save_providers_config",
    "query_ollama_model_info",
    "query_provider_models",
    "query_remote_providers",
    "get_provider_balance",
    "get_provider_balances",
    # Local engines (ADR-044): Strata base config, card holder, manual stop and reset
    "strata_inspect_base_config",
    "local_engine_status",
    # The card lease's queue (ADR-052): who holds the GPU card, who waits, the last few grants
    "get_card_lease_status",
    "take_out_of_card_queue",
    "stop_local_engine",
    "strata_reset_failure",
    # The model files folder: where the local engines keep their model files
    "set_model_files_dir",
    # The idle swap of local engines: whether it is on, and how long it waits for a busy holder
    "set_local_engine_swap",
    "list_model_files",
    # The music library (ADR-051 Phase 0): watched folders, tracks, playlists
    "list_music_folders", "add_music_folder", "remove_music_folder", "rescan_music_folder",
    "list_music_library", "get_music_track",
    "hide_music_track", "unhide_music_track", "remove_missing_music_tracks", "delete_generated_music_file",
    # Music jobs and takes (ADR-051): propose, watch, keep / discard. No agent tool.
    "get_music_capabilities", "get_music_engine_status", "set_music_default_engine",
    "start_music_engine", "stop_music_engine",
    "propose_music_job", "get_music_job", "list_music_jobs", "cancel_music_job",
    "list_music_takes", "keep_music_take", "discard_music_take", "reject_all_music_takes",
    "measure_music_take_loudness",
    # QC of a take (music/qc_commands.py): the on-demand audio judge, the QC records and the ranking state
    "judge_music_take", "get_music_job_qc", "backfill_music_qa",
    # The describer of a same-style song (music/describe.py): the form's "Describe source"
    "describe_music_track",
    "list_music_discard_reasons", "set_music_discard_reason_class",
    "list_music_playlists", "create_music_playlist", "update_music_playlist", "delete_music_playlist",
    # The lyrics chain (ADR-051 D6): .lrc sidecar, tags, LRCLIB; transcribe; align; manual edits
    "get_music_lyrics", "save_music_lyrics", "lookup_music_lyrics_lrclib", "transcribe_music_lyrics",
    "align_music_lyrics", "get_music_lyrics_transcript_raw",
    # The track stream (ADR-051 N8): its loopback base URL and token, for the <audio> element
    "get_music_stream_info",
    # Timecoded listening notes on a library track (mp.comment/1)
    "get_music_track_peaks",
    # The song lineage graph (music/lineage.py, mp.lineage/1): read-only, plus an on-demand file write
    "get_music_lineage", "write_music_lineage_files",
    "list_music_comments", "add_music_comment", "update_music_comment", "delete_music_comment",
    # Lyrics preparation (music/lyrics_prep.py): syllables, meter, stress marks; read-only
    "prepare_music_lyrics",
    # MP3 export (music/export.py, Mike #210): one root, an index against duplicates
    "export_music_track", "export_music_playlist", "get_music_export_info", "delete_music_export",
    # The [music] settings the Create panel's and the player's settings form write
    # (config-parity card, order 7): engine-start keys, job limits, describer alias,
    # the live lyrics keys and the export/stream/poll keys
    "get_music_settings", "save_music_settings",
    "list_strata_models",
    "install_strata_model",
    # The process registry (ADR-046 point 8): what runs now, who started it
    "list_processes",
    "get_process_command",
    "set_shell_memory_limit",
    # The peer cache by name, for the sidebar's cached-peers list (never the address)
    "list_cached_peers",
    "remove_cached_peer",
    "clear_peer_cache",
    # Personal context & instructions
    "get_personal_context",
    "save_personal_context",
    "get_instructions",
    "save_instructions",
    "create_instruction_set",
    "delete_instruction_set",
    "set_default_instruction_set",
    "reload_instructions",
    "get_available_templates",
    "import_instruction_template",
    "get_wizard_template",
    "ai_assisted_instruction_creation",
    "ai_assisted_instruction_creation_remote",
    # Firewall
    "get_firewall_rules",
    # Node ledger (A-LEDGER-NOBODY-READS-IS-NOT-YET-AN-INSTRUMENT)
    "get_usage_summary",
    "get_inference_usage",
    "save_firewall_rules",
    "validate_firewall_rules",
    # The IDE door and the guest preview (ADR-041 D1, D5)
    "get_gateway_state",
    "rotate_gateway_key",
    "get_gateway_client_lines",
    "get_peer_provider_menu",
    "list_all_tools",
    "get_cc_config",
    "set_cc_display_name",
    # AI queries
    "execute_ai_query",
    # Conversation history
    "get_conversation_history",
    "delete_conversation",
    # The chat's red rows: refused records this node kept; an agent tool never reads it
    "get_rejected_records",
    # AI chats kept in ~/.dpc rather than in the WebView (2026-10-19)
    "list_ai_chats",
    "save_ai_chat",
    "import_ai_chats",
    "end_conversation_session",
    "cancel_knowledge_extraction",
    "get_conversation_settings",
    "set_conversation_persist_history",
    # File transfer
    "send_file",
    "accept_file_transfer",
    "cancel_file_transfer",
    # Ask the peers online for a file this node has a record of and not the bytes
    "request_attachment",
    # Images
    "send_image",
    "send_p2p_image",
    # P2P messaging
    "send_p2p_message",
    # Voice & transcription
    "send_voice_message",
    "preload_whisper_model",
    "download_whisper_model",
    "download_model",
    "decline_model_download",
    "reset_model_download_decline",
    "get_model_download_status",
    "get_voice_transcription_config",
    "save_voice_transcription_config",
    # The live [local_transcription] and [voice_messages] keys (config-parity card,
    # audit/config_ui_parity_2026-11-27.md) — editable from the voice settings form
    "get_local_transcription_config",
    "save_local_transcription_config",
    "get_voice_messages_config",
    "save_voice_messages_config",
    # The node-level background-model keys, [memory] embedding_device and
    # [knowledge_graph] gliner_device and backend (same audit) — editable from the
    # background models form
    "get_background_model_config",
    "save_background_model_config",
    # The [system] collection switches and the [logging] level keys (same
    # audit) — editable from the privacy and logging form
    "get_privacy_logging_config",
    "save_privacy_logging_config",
    # The [telegram]/[discord] switches and bot tokens, and the live
    # [discord.guardrails]/[discord.conversations] limits (same audit) —
    # editable from the Telegram and Discord form
    "get_telegram_discord_config",
    "save_telegram_discord_config",
    # The network, hub and gateway keys (same audit) — editable from the
    # Network and Gateway form; a stored TURN credential is answered only as
    # credential_set, never as text
    "get_network_config",
    "save_network_config",
    # The config-parity feature keys that belong to their feature views (same card,
    # order 7): the composer's image cap, the Extract Knowledge keys, the synced-
    # history gate, and the HuggingFace offline mode (three states)
    "get_vision_config",
    "save_vision_config",
    "get_knowledge_extraction_config",
    "save_knowledge_extraction_config",
    "get_history_sync_config",
    "save_history_sync_config",
    "get_hf_config",
    "save_hf_config",
    "set_conversation_transcription",
    "get_conversation_transcription",
    "transcribe_audio",
    # Session management
    "propose_new_session",
    "vote_new_session",
    # Group chat
    "create_group_chat",
    "set_group_agents",
    "send_group_message",
    "send_group_agent_message",
    "send_cc_agent_response",
    "send_group_image",
    "send_group_voice_message",
    "send_group_file",
    "add_group_member",
    "remove_group_member",
    "leave_group",
    "delete_group",
    "get_groups",
    "get_group_chat_context",  # the external agent's bridge
    "update_group_topic",
    "set_group_reasoning_effort",
    # Knowledge
    "vote_knowledge_commit",
    # Telegram
    "get_telegram_status",
    "send_to_telegram",
    "link_telegram_chat",
    "delete_telegram_conversation_link",
    "link_agent_telegram",
    "set_agent_telegram_enabled",
    "unlink_agent_telegram",
    # Session archive
    "get_session_archive_info",
    "clear_session_archives",
    # Agents
    "create_agent",
    "list_agents",
    "get_agent_config",
    "update_agent_config",
    "delete_agent",
    "list_agent_profiles",
    "get_agent_permissions",  # Agent permissions transparency (v0.22.0)
    # Graph counts from the process that holds the store — it cannot be read from
    # anywhere else while the backend runs, which is how three analyses came to
    # measure a file from May and call it the live graph.
    "get_graph_snapshot",
    # The whole graph out to a file, for the same reason and from the same handle:
    # the first backup this store has ever had, the only way to move it to the other
    # backend, and the measurement that replaces arithmetic over totals.
    "export_knowledge_graph",
    # What each indexed corpus costs and returns — the evidence the "what belongs in
    # the index" decision waits on, reported rather than argued.
    "get_corpus_stats",
    # Undo what the broken gate wrote: the fix stopped the leak, the rows stayed.
    "purge_denied_shared_knowledge",
    # Path drift in privacy_rules.json: report, and repair only when asked. The repair
    # can drop an entry, and an unmounted disk must not lose its root silently.
    "check_paths_exist",
    "get_indexed_path_drift",
    "repair_indexed_paths",
    "get_agent_model_config",
    "save_agent_model_config",
    # Agent Task Board (v0.20.0)
    "get_agent_tasks",
    "get_agent_learning",
    "get_agent_task_result",
    "schedule_agent_task",
    "cancel_agent_task",
    "interrupt_agent",
    # Stop a provider sitting in a backoff (providers/base.py)
    "cancel_provider_retry",
    # Frontend logging relay
    "ui_log",
    # Sleep Consolidation (ADR-014)
    "toggle_sleep",
    "trigger_group_sleep",
    "activate_group_chat",
    # Reload from disk
    "reload_personal_context",
    "reload_firewall",
    # Web auth vault: see an agent's stored cookies, and delete this
    # machine's copy. The deleting half is here and not in the agent's tool
    # registry on purpose.
    "web_auth_list_domains",
    "web_auth_forget_cookies",
    "web_auth_restore_previous_cookies",
    # Shell approval (ADR-030 v2)
    "resolve_schedule_approval",
    "shell_approve_command",
    "shell_reject_command",
    "shell_add_to_whitelist",
})


# What an environment variable's name can be. Anything else in an
# `api_key_env` field is most likely the key itself, pasted into the wrong box.
ENV_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A field whose lower-cased name is, or ends in, one of these holds a secret
# (api_key, bot_token, [turn] credential, botToken, ...).
_SECRET_FIELD_WORDS = ("key", "token", "secret", "password", "credential")
# Named like a secret, but an identifier the log needs: an instruction set's name.
_NOT_SECRET_FIELDS = frozenset({"set_key"})
# An sk- word in a text that is about a key (an error detail): short ones count.
_SK_VALUE_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{4,}")
# Secrets recognisable by shape anywhere in a text; group `p` is kept in front
# of the mark. Each starts with a literal and checks the character before it
# afterwards, which lets re skip ahead: one alternation was 25x slower on 2 KB.
_SECRET_VALUE_RES = (
    re.compile(r"(?P<p>sk-)(?<![A-Za-z0-9]sk-)[A-Za-z0-9_\-]{20,}"),  # OpenAI, Anthropic, DeepSeek
    re.compile(r"(?P<p>AIza)(?<![A-Za-z0-9]AIza)[0-9A-Za-z_\-]{35}"),  # Gemini
    re.compile(r"(?P<p>hf_)(?<![A-Za-z0-9]hf_)[A-Za-z0-9]{30,}"),  # Hugging Face
    re.compile(r"(?P<p>ghp_)(?<![A-Za-z0-9]ghp_)[A-Za-z0-9]{30,}"),  # GitHub
    re.compile(r"(?P<p>github_pat_)(?<![A-Za-z0-9]github_pat_)[A-Za-z0-9_]{30,}"),
    # Telegram bot token: the bot's id stays, the part after the colon goes.
    # No boundary before the id, an API URL has /bot<token>.
    re.compile(r"(?P<p>:)(?<=\d{6}:)[A-Za-z0-9_\-]{30,}(?![A-Za-z0-9_\-])"),
    re.compile(r"(?P<p>)eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),  # JWT (Hub)
)
# A quoted pair whose name is secret-like, as JSON or a Python repr prints it,
# also inside an escaped JSON string: "api_key": "...", 'bot_token': '...'.
_SECRET_PAIR_RE = re.compile(
    r"(?P<head>(?P<q>[\"'])(?P<name>[A-Za-z0-9_]*(?:"
    + "|".join(_SECRET_FIELD_WORDS)
    + r"))\\?(?P=q)\s*[:=]\s*(?P<q2>\\?[\"']))(?P<value>(?:(?!(?P=q2)).)+)(?P=q2)",
    re.IGNORECASE,
)
_REDACTED = "<redacted>"


def _redact_secret_value(m: "re.Match") -> str:
    return m.group("p") + _REDACTED


def _redact_secret_pair(m: "re.Match") -> str:
    if m.group("name").lower() in _NOT_SECRET_FIELDS:
        return m.group(0)
    return m.group("head") + _REDACTED + m.group("q2")


def _redact_secrets_in_text(text: str) -> str:
    """`text` with secret-named quoted pairs and secret-shaped values replaced."""
    if not text:
        return text
    text = _SECRET_PAIR_RE.sub(_redact_secret_pair, text)
    for pattern in _SECRET_VALUE_RES:
        text = pattern.sub(_redact_secret_value, text)
    return text


def _redact_secrets(value, field: str = ""):
    """A copy of `value` with secrets replaced, at any depth.

    Redacted: any non-empty string under a field whose name is or ends in a
    _SECRET_FIELD_WORDS word (_NOT_SECRET_FIELDS excepted), but an
    `api_key_env` holding a valid variable name stays; and in every other
    string, whatever _redact_secrets_in_text finds by shape.
    """
    if isinstance(value, dict):
        return {k: _redact_secrets(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_secrets(v, field) for v in value]
    if not isinstance(value, str) or not value:
        return value
    name = field.lower()
    if name == "api_key_env":
        if not ENV_VAR_NAME_RE.fullmatch(value.strip()):
            return _REDACTED
    elif name not in _NOT_SECRET_FIELDS and name.endswith(_SECRET_FIELD_WORDS):
        return _REDACTED
    return _redact_secrets_in_text(value)


def _sanitize_payload_for_logging(payload: dict, max_length: int = 30) -> dict:
    """
    Sanitize payload for logging: secrets redacted at any depth (the
    providers editor sends whole provider configs), large base64 truncated.

    Args:
        payload: The payload dict to sanitize
        max_length: Maximum length for base64 strings (default: 30 characters)

    Returns:
        Sanitized copy of payload
    """
    sanitized = _redact_secrets(payload)

    # Truncate image_base64 field if present
    if 'image_base64' in sanitized and isinstance(sanitized['image_base64'], str):
        original = sanitized['image_base64']
        if len(original) > max_length:
            sanitized['image_base64'] = f"{original[:max_length]}... ({len(original)} chars)"

    # Truncate any *audio_base64 or *voice*base64 field if present
    for key in list(sanitized.keys()):
        if 'base64' in key and isinstance(sanitized[key], str) and len(sanitized[key]) > max_length:
            original = sanitized[key]
            sanitized[key] = f"{original[:max_length]}... ({len(original)} chars)"

    return sanitized


def _log_error_under_ok(command: str, result, envelope: str = "OK") -> None:
    """H2 Step 0 — the envelope is left as it is; only the silence becomes audible."""
    if envelope != "OK" or not isinstance(result, dict):
        return
    inner = result.get("status")
    if not isinstance(inner, str) or inner.casefold() != "error":
        return
    detail = result.get("message") or result.get("error") or ""
    logger.warning(
        "Command '%s' answered an error under an OK envelope: %s",
        command,
        _redact_secrets_in_text(_SK_VALUE_RE.sub("sk-" + _REDACTED, str(detail)))[:300]
        or "(no message given)",
    )


class LocalApiServer:
    def __init__(self, core_service: "CoreService", host: str = "127.0.0.1", port: int = 9999):
        self.core_service = core_service
        self.host = host
        self.port = port
        self.server = None
        self._clients = set()
        # Per-client send lock — serializes concurrent client.send() calls
        # on the same WebSocket connection. Prevents WS frame interleaving
        # when broadcast_event / send_response_to_all / inline _handler sends
        # overlap (S145: agent_progress fire-and-forget create_task pattern
        # produced 558 corrupted frames in 50ms during browse_page start,
        # eating web_auth_popup_request → T10 modal never appeared).
        # WeakKeyDictionary so abnormal disconnects (where _unregister
        # doesn't run) don't leak Lock objects — entries vanish as soon as
        # the WebSocketServerProtocol is garbage-collected.
        self._client_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        # The loop the locks belong to. A send arriving from another loop
        # cannot take them, and until now that meant sending unlocked — see
        # _send_locked.
        self._owner_loop: Optional[asyncio.AbstractEventLoop] = None
        self._auth_token: str = ""

    def _generate_and_persist_auth_token(self) -> None:
        """Generate a fresh 256-bit auth token and write it to ~/.dpc/.ws_token.

        Called once at startup. The frontend reads this file via a Tauri
        command and sends the token as the first WebSocket message.
        """
        self._auth_token = secrets.token_urlsafe(32)
        token_path = resolve_module_home(WS_TOKEN_PATH, _INITIAL_WS_TOKEN_PATH, child=".ws_token")
        try:
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(self._auth_token, encoding="utf-8")
            # Restrict to user-only read/write. On Linux/macOS this prevents
            # other local users from reading the token. On Windows the mode
            # bits are largely advisory; NTFS ACLs inherited from the user's
            # home directory already restrict access to the same user.
            try:
                os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)  # 0o600
            except OSError as chmod_err:
                logger.debug("chmod 0o600 on %s skipped: %s", token_path, chmod_err)
            logger.info("Local API auth token written to %s", token_path)
        except OSError as e:
            logger.error("Failed to write auth token to %s: %s", token_path, e)
            raise

    async def _authenticate(self, websocket: WebSocketServerProtocol) -> bool:
        """Validate the first message on a new WebSocket connection.

        Expects {"command": "auth", "token": "<token>"} within AUTH_TIMEOUT_SECONDS.
        On success: sends an OK response and returns True.
        On failure: closes the connection with code 1008 (policy violation),
        logs the rejection with peer address, and returns False.
        """
        peer_addr = websocket.remote_address
        peer_addr_str = f"{peer_addr[0]}:{peer_addr[1]}" if peer_addr else "unknown"
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=AUTH_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Local API auth timeout from %s", peer_addr_str)
            await websocket.close(code=1008, reason="auth timeout")
            return False
        except websockets.exceptions.ConnectionClosed:
            logger.debug("Local API connection from %s closed before auth", peer_addr_str)
            return False

        try:
            message = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Local API auth: malformed first message from %s", peer_addr_str)
            await websocket.close(code=1008, reason="auth required")
            return False

        if message.get("command") != "auth" or not isinstance(message.get("token"), str):
            logger.warning("Local API auth: missing auth command from %s", peer_addr_str)
            await websocket.close(code=1008, reason="auth required")
            return False

        # Constant-time comparison to avoid timing attacks
        if not secrets.compare_digest(message["token"], self._auth_token):
            logger.warning("Local API auth: invalid token from %s", peer_addr_str)
            await websocket.close(code=1008, reason="invalid token")
            return False

        await websocket.send(json.dumps({
            "id": message.get("id"),
            "command": "auth",
            "status": "OK",
            "payload": {},
        }))
        logger.info("Local API client authenticated from %s", peer_addr_str)
        return True

    async def _register(self, websocket: WebSocketServerProtocol):
        self._clients.add(websocket)
        self._client_locks[websocket] = asyncio.Lock()
        logger.info("UI client connected: %s", websocket.remote_address)

    async def _unregister(self, websocket: WebSocketServerProtocol):
        self._clients.remove(websocket)
        self._client_locks.pop(websocket, None)
        logger.info("UI client disconnected: %s", websocket.remote_address)

    async def _send_locked(self, client: WebSocketServerProtocol, message: str) -> None:
        """Send a message to a registered client under its per-client lock.

        Acquiring the lock before send() serializes concurrent send paths
        (multiple broadcast_event coroutines, inline command responses)
        so two frames never interleave their bytes on the wire.
        """
        lock = self._client_locks.get(client)
        if lock is None:
            await client.send(message)
            return

        # An asyncio.Lock does not police which loop takes it: a free one is
        # acquired from any loop silently, and a held one blocks the foreign
        # waiter instead of raising. So cross-loop use neither serializes
        # reliably nor announces itself — it has to be caught by comparing
        # loops, not by waiting for an error that only some paths produce.
        owner = self._owner_loop
        if owner is not None and owner.is_running():
            try:
                here = asyncio.get_running_loop()
            except RuntimeError:
                here = None
            if here is not owner:
                self._debug_ws("rerouted from a foreign loop", message)
                future = asyncio.run_coroutine_threadsafe(
                    self._send_on_owner_loop(client, message), owner
                )
                await asyncio.wrap_future(future)
                return

        try:
            async with lock:
                await client.send(message)
        except RuntimeError as e:
            if "bound to a different event loop" not in str(e):
                raise
            # Sending unlocked here reopened the very hole the lock closed:
            # S145 measured 558 corrupted frames in 50ms during browse_page
            # start, and the corruption ate web_auth_popup_request so the
            # modal never appeared. Agent tools run on a per-call loop, so
            # this branch is reachable from every tool that broadcasts —
            # and it was silent, which is why the flood looked causeless.
            owner = self._owner_loop
            if owner is not None and owner.is_running():
                logger.warning(
                    "Send arrived from a foreign event loop; routing it back to "
                    "the server loop instead of sending unlocked"
                )
                future = asyncio.run_coroutine_threadsafe(
                    self._send_on_owner_loop(client, message), owner
                )
                await asyncio.wrap_future(future)
                return
            logger.warning(
                "Send arrived from a foreign event loop and the server loop is "
                "gone — sending unlocked, frames may interleave"
            )
            await client.send(message)

    def _debug_ws(self, what: str, message: str) -> None:
        """Name an outbound frame: how long it is and which loop wrote it.

        Corruption shows up as two frames overlapping, so the useful facts are
        size and origin loop — a frame written from a per-call tool loop is the
        one worth suspecting.
        """
        if not _DEBUG_WS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        logger.debug(
            "WS %s: %d bytes, loop=%s%s, clients=%d, head=%s",
            what, len(message), id(loop) if loop else None,
            "" if loop is self._owner_loop else " (FOREIGN)",
            len(self._clients), message[:60],
        )

    async def _send_on_owner_loop(self, client: WebSocketServerProtocol, message: str) -> None:
        """Take the lock on the loop that owns it, then send."""
        lock = self._client_locks.get(client)
        if lock is None:
            await client.send(message)
            return
        async with lock:
            await client.send(message)

    async def _run_and_respond(
        self,
        websocket: WebSocketServerProtocol,
        command_id: str,
        command: str,
        handler_method,
        payload: dict,
    ) -> None:
        """Await a slow handler off the read loop and answer when it returns.

        Same response and error shapes as the inline path, so a caller cannot
        tell which way its command was dispatched.
        """
        try:
            result = await handler_method(**payload)
            _log_error_under_ok(command, result)
            response = {"id": command_id, "command": command, "status": "OK", "payload": result}
        except Exception as e:
            logger.error("Error processing command: %s", e, exc_info=True)
            response = {
                "id": command_id,
                "command": command,
                "status": "ERROR",
                "payload": {"message": str(e)},
            }
        try:
            message = json.dumps(response)
            _warn_if_oversized(command, message)
            await self._send_locked(websocket, message)
            logger.debug("Response sent for '%s' (id=%s)", command, command_id)
        except Exception:
            logger.debug("Client gone before '%s' (id=%s) could answer", command, command_id)

    async def _handler(self, websocket: WebSocketServerProtocol):
        if not await self._authenticate(websocket):
            return
        await self._register(websocket)
        try:
            async for message_str in websocket:
                try:
                    message = json.loads(message_str)
                    command_id = message.get("id")
                    command = message.get("command")
                    payload = message.get("payload", {})

                    if not command_id or not command:
                        raise ValueError("'id' and 'command' are required fields.")

                    if command not in ALLOWED_COMMANDS:
                        logger.warning("Rejected disallowed command: '%s'", command)
                        raise ValueError(f"Unknown or non-async command: {command}")

                    # ui_log is handled directly here — never dispatched to CoreService
                    if command == "ui_log":
                        level = payload.get("level", "info").lower()
                        context = payload.get("context", "ui")
                        msg = payload.get("message", "")
                        log_fn = _UI_LOG_LEVELS.get(level, ui_logger.info)
                        # Sanitize surrogates — emojis from JS UTF-16 can produce lone surrogates
                        safe_msg = msg.encode("utf-8", errors="replace").decode("utf-8")
                        # The UI mirrors every console line, configs and form state included.
                        log_fn("[%s] %s", _redact_secrets_in_text(str(context)),
                               _redact_secrets_in_text(safe_msg))
                        await self._send_locked(websocket, json.dumps({"id": command_id, "command": command, "status": "OK", "payload": {}}))
                        continue

                    handler_method = getattr(self.core_service, command, None)

                    if handler_method and asyncio.iscoroutinefunction(handler_method):
                        # Sanitize payload for logging (truncate large base64 strings)
                        sanitized_payload = _sanitize_payload_for_logging(payload)
                        # Special logging for image/voice commands
                        if command in ["send_image", "send_p2p_image", "send_voice_message", "transcribe_audio",
                                       "send_group_voice_message", "send_group_image"]:
                            logger.debug("Executing command '%s' (payload contains media data)", command)
                        else:
                            logger.debug("Executing command '%s' with payload: %s", command, sanitized_payload)

                        if getattr(handler_method, "dpc_sends_own_response", False):
                            payload['command_id'] = command_id
                            payload['_websocket'] = websocket
                            asyncio.create_task(handler_method(**payload))
                        elif getattr(handler_method, "dpc_slow", False):
                            asyncio.create_task(self._run_and_respond(
                                websocket, command_id, command, handler_method, payload
                            ))
                        else:
                            # For short tasks, await the result and send it back
                            result = await handler_method(**payload)
                            _log_error_under_ok(command, result)
                            response = {"id": command_id, "command": command, "status": "OK", "payload": result}
                            message = json.dumps(response)
                            _warn_if_oversized(command, message)
                            await self._send_locked(websocket, message)
                            # Mike S141: pair every "Executing command" with a
                            # "Response sent" so the request → response chain
                            # is greppable. Past Bug A class (sendCommand
                            # fire-and-forget instead of Promise) hid silent
                            # backend success behind UI error toasts; with
                            # this pair anyone diagnosing "command sent but
                            # UI shows error" can confirm in one grep whether
                            # backend actually answered.
                            logger.debug("Response sent for '%s' (id=%s)", command, command_id)

                    else:
                        raise ValueError(f"Unknown or non-async command: {command}")

                except websockets.exceptions.ConnectionClosed as e:
                    _log_closed(e)
                    break
                except Exception as e:
                    logger.error("Error processing command: %s", e, exc_info=True)
                    error_response = {
                        "id": command_id if 'command_id' in locals() else None,
                        "command": command if 'command' in locals() else 'unknown',
                        "status": "ERROR",
                        "payload": {"message": str(e)}
                    }
                    try:
                        await self._send_locked(websocket, json.dumps(error_response))
                    except:
                        pass
        except websockets.exceptions.ConnectionClosed as e:
            _log_closed(e)
        except Exception as e:
            logger.error("Handler error: %s", e, exc_info=True)
        finally:
            await self._unregister(websocket)

    async def start(self):
        # Remembered here rather than at __init__: the locks are created on
        # whichever loop serves the connections, and that is this one.
        self._owner_loop = asyncio.get_running_loop()
        self._generate_and_persist_auth_token()
        logger.info("Starting Local API Server on ws://%s:%d", self.host, self.port)

        # Configure WebSocket server with more lenient timeouts
        self.server = await websockets.serve(
            self._handler,
            self.host,
            self.port,
            ping_interval=20,      # Send ping every 20 seconds (default is 20)
            ping_timeout=60,       # Wait 60 seconds for pong (default is 20) - INCREASED
            close_timeout=10,      # Wait 10 seconds when closing (default is 10)
            max_size=MAX_INCOMING_MESSAGE_BYTES,
        )
        logger.info("Local API Server is running")

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            logger.info("Local API Server stopped")

    @property
    def has_clients(self) -> bool:
        """Whether any UI client is connected right now.

        Callers that broadcast a request and then *wait* for an answer need
        this: broadcast_event drops the message when nobody is listening, so
        without the check the wait can only end in a timeout."""
        return bool(self._clients)

    async def broadcast_event(self, event_name: str, payload: dict):
        if not self._clients:
            return
        message = json.dumps({"event": event_name, "payload": payload})
        _warn_if_oversized(event_name, message)
        self._debug_ws(f"broadcast {event_name}", message)
        # Send to all clients under per-client locks, but don't fail if one
        # client is disconnected. Locking is required because fire-and-forget
        # broadcast callers (e.g. agent_manager._emit_progress) create
        # concurrent broadcast_event coroutines that would otherwise interleave
        # WS frame bytes on the same client connection.
        results = await asyncio.gather(
            *(self._send_locked(client, message) for client in self._clients),
            return_exceptions=True
        )
        # Log any errors but don't crash
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.warning("Failed to send broadcast to client: %s", result)

    async def send_response_to_all(self, command_id: str, command: str, status: str, payload: dict):
        """Helper to send a response to all connected UI clients."""
        if not self._clients:
            return
        # The third dispatch branch: a handler decorated @sends_own_response builds its
        # own envelope, so the two sites above never see it. execute_ai_query is here,
        # and that is the default AI Chat path the next two records are built on.
        _log_error_under_ok(command, payload, status)
        response = {"id": command_id, "command": command, "status": status, "payload": payload}
        message = json.dumps(response)
        _warn_if_oversized(command, message)
        # Per-client locks (see broadcast_event for rationale).
        results = await asyncio.gather(
            *(self._send_locked(client, message) for client in self._clients),
            return_exceptions=True
        )
        # Log any errors but don't crash
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.warning("Failed to send response to client: %s", result)