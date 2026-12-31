# dpc-client/core/dpc_client_core/local_api.py

import asyncio
import functools
import json
import logging
import os
import re
import secrets
import stat
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple
import websockets
from websockets.server import WebSocketServerProtocol

if TYPE_CHECKING:
    from .action_ledger import ActionLedger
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


def in_chat_order(handler=None, *, holds_later: bool = True):
    """Keep this command's place among the commands of its chat.

    Beside `@slow_command`, on a send that prepares a file for minutes: it leaves
    the read loop, and the later commands of the same chat that carry this mark
    wait for it. Alone, on a quick command (a text, a membership change): it runs
    inline as before, and as a task only while an earlier one of its chat is still
    at work. Other chats, and commands without the mark (Stop, a cancel, a status
    read), wait for neither. The order is that of one client: a window that connects
    again meanwhile still waits, another client (a bridge) does not.

    `@in_chat_order(holds_later=False)`: it waits for the earlier ones, and the later
    ones do not wait for it. For the end of a session, whose vote takes minutes in
    which the chat goes on.
    """
    if handler is None:
        return functools.partial(in_chat_order, holds_later=holds_later)
    handler.dpc_in_chat_order = True
    handler.dpc_holds_later = holds_later
    return handler


# The payload field that names the chat, in the order to look: a membership change
# carries the group and the node, and its chat is the group.
_CHAT_FIELDS = ("group_id", "conversation_id", "node_id", "target_node_id")


def _chat_of(payload) -> Optional[str]:
    """The chat a command is for: a group id, or the peer's node id in a one-to-one chat."""
    if isinstance(payload, dict):
        for field in _CHAT_FIELDS:
            if isinstance(payload.get(field), str) and payload[field]:
                return payload[field]
    return None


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
    # DPC's own ComfyUI jobs, by the owner from the card queue (cancelled_by: owner)
    "cancel_comfyui_job",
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
    "hide_music_track", "unhide_music_track", "remove_missing_music_tracks", "delete_music_track",
    "set_music_favourite",
    # Music jobs and takes (ADR-051): propose, watch, keep / discard. No agent tool.
    "get_music_capabilities", "get_music_engine_status", "set_music_default_engine",
    # ADR-054 S1: which music steps the connected peers share
    "query_remote_music_capabilities",
    "start_music_engine", "stop_music_engine",
    # An engine's model files through the model download consent dialog (music_model_fetcher.py)
    "install_music_model_files",
    "propose_music_job", "get_music_job", "list_music_jobs", "cancel_music_job",
    "list_music_takes", "keep_music_take", "discard_music_take", "reject_all_music_takes",
    "measure_music_take_loudness",
    # A library track's loudness for the review's Original (music/loudness.py); measure_ is recorded
    "measure_music_track_loudness",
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
    # The player's Spectrogram (S) view (music/spectrogram.py): read-only
    "get_music_track_spectrogram",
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
    # An optional extra (voice-memory, graph-ner) through the model download consent dialog
    # (managers/optional_extra_fetcher.py); refused with the terminal command where DPC cannot run uv
    "install_optional_extra",
    # The process registry (ADR-046 point 8): what runs now, who started it
    "list_processes",
    "get_process_command",
    # A person's Kill of one live process row of the Agent map, through its owner (process_commands.py)
    "kill_process",
    "set_shell_memory_limit",
    # The peer cache by name, for the sidebar's cached-peers list (never the address)
    "list_cached_peers",
    "remove_cached_peer",
    "clear_peer_cache",
    # Personal context & instructions
    "get_personal_context",
    "save_personal_context",
    "check_username",
    "react_to_message",
    "mark_conversation_read",
    "get_message_events",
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
    # The owner's leave for agents to go on calling each other without a person
    "set_group_agent_chain_unlimited",
    # File transfer
    "send_file",
    "send_p2p_attachments",
    "accept_file_transfer",
    "cancel_file_transfer",
    # One answer to the files of a message; the questions still open, for a reloaded UI
    "answer_file_offers",
    "get_file_offers",
    # What a transfer is doing or how it ended, for a client that missed the event
    "get_file_transfer",
    # Offer again what a sent message did not deliver
    "send_attachments_again",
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
    "cancel_model_download",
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
    "get_node_config",
    "save_node_config",
    "get_hf_config",
    "save_hf_config",
    # This node's ComfyUI address and its queue watch (Mike, DPC Project #173, #182)
    "get_comfyui_config",
    "save_comfyui_config",
    "set_conversation_transcription",
    "get_conversation_transcription",
    "transcribe_audio",
    # Session management
    "propose_new_session",
    "vote_new_session",
    "withdraw_new_session",
    # Group chat
    "create_group_chat",
    "set_group_agents",
    "send_group_message",
    "send_group_agent_message",
    "send_group_agent_file",
    "send_group_agent_attachments",
    "send_cc_agent_response",
    "send_group_image",
    "send_group_voice_message",
    "send_group_file",
    "send_group_attachments",
    "add_group_member",
    "remove_group_member",
    "leave_group",
    "delete_group",
    "get_groups",
    "get_group_chat_context",  # the external agent's bridge
    "update_group_topic",
    "update_group_name",
    "set_agent_profile",
    "set_agent_status",
    "set_group_reasoning_effort",
    "get_group_audience",  # ADR-049: the chat's kind and its local audience mark
    "set_group_audience",
    # Knowledge
    "vote_knowledge_commit",
    "withdraw_knowledge_proposal",
    "get_open_proposals",
    # Group knowledge (ADR-056): a member reads its group's approved commits
    "list_group_knowledge",
    "get_group_knowledge_commit",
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
    # What waits for the owner's answer, for a window opened after it was announced
    "get_pending_approvals",
    # Shell approval (ADR-030 v2)
    "resolve_schedule_approval",
    "shell_approve_command",
    "shell_reject_command",
    "shell_add_to_whitelist",
})

# Commands that reveal credentials, API keys, or bearer tokens in their response:
# kept out of READ_ONLY_COMMANDS so every read leaves an INFO/action-ledger record.
SECRET_READ_COMMANDS: frozenset = frozenset({
    "get_providers_config",
    "get_gateway_client_lines",
    "get_music_stream_info",
})

# Non-secret read-only queries exempt from action-ledger writes. Fail-closed:
# any command not listed here (all mutations, all secret reads, and unknown
# commands) is recorded.
READ_ONLY_COMMANDS: frozenset = frozenset({
    "get_status",
    "test_port",
    "list_providers",
    "get_providers_list",
    "get_default_providers",
    "query_ollama_model_info",
    "query_provider_models",
    "query_remote_providers",
    "get_provider_balance",
    "get_provider_balances",
    "strata_inspect_base_config",
    "local_engine_status",
    "get_card_lease_status",
    "list_model_files",
    "list_strata_models",
    "list_music_folders",
    "list_music_library",
    "get_music_track",
    "get_music_capabilities",
    "query_remote_music_capabilities",
    "get_music_engine_status",
    "get_music_job",
    "list_music_jobs",
    "list_music_takes",
    "get_music_job_qc",
    "list_music_discard_reasons",
    "list_music_playlists",
    "get_music_lyrics",
    "get_music_lyrics_transcript_raw",
    "get_music_track_peaks",
    "get_music_track_spectrogram",
    "get_music_lineage",
    "list_music_comments",
    "prepare_music_lyrics",
    "get_music_export_info",
    "get_music_settings",
    "list_processes",
    "get_process_command",
    "list_cached_peers",
    "get_personal_context",
    "check_username",
    "get_message_events",
    "get_instructions",
    "get_available_templates",
    "get_wizard_template",
    "get_firewall_rules",
    "get_usage_summary",
    "get_inference_usage",
    "validate_firewall_rules",
    "get_gateway_state",
    "get_peer_provider_menu",
    "list_all_tools",
    "get_cc_config",
    "get_conversation_history",
    "get_file_transfer",
    "get_rejected_records",
    "list_ai_chats",
    "get_conversation_settings",
    "get_model_download_status",
    "get_voice_transcription_config",
    "get_local_transcription_config",
    "get_voice_messages_config",
    "get_background_model_config",
    "get_privacy_logging_config",
    "get_telegram_discord_config",
    "get_network_config",
    "get_vision_config",
    "get_knowledge_extraction_config",
    "get_history_sync_config",
    "get_node_config",
    "get_open_proposals",
    "get_pending_approvals",
    "get_hf_config",
    "get_comfyui_config",
    "get_conversation_transcription",
    "get_groups",
    "get_group_audience",  # ADR-049: asked after every roster change
    "get_group_chat_context",
    "list_group_knowledge",
    "get_group_knowledge_commit",
    "get_telegram_status",
    "get_session_archive_info",
    "list_agents",
    "get_agent_config",
    "list_agent_profiles",
    "get_agent_permissions",
    "get_graph_snapshot",
    "get_corpus_stats",
    "check_paths_exist",
    "get_indexed_path_drift",
    "get_agent_model_config",
    "get_agent_tasks",
    "get_agent_learning",
    "get_agent_task_result",
    "ui_log",
    "web_auth_list_domains",
})

_TARGET_PAYLOAD_KEYS = (
    "agent_id",
    "group_id",
    "conversation_id",
    "node_id",
    "peer_id",
    "target_node_id",
    "transfer_id",
    "job_id",
    "take_id",
    "track_id",
    "playlist_id",
    "task_id",
    "approval_id",
    "request_id",
    "proposal_id",
    "commit_id",
    "set_key",
    "provider_alias",
    "alias",
    "model",
    "domain",
    "path",
    "folder_path",
    "chat_id",
    "command_prefix",
    "idempotency_key",
)


def is_recorded_command(command: str) -> bool:
    """Whether `command` must leave an INFO/action-ledger record (fail-closed)."""
    return command not in READ_ONLY_COMMANDS


def _peer_addr_str(websocket: Any) -> str:
    peer_addr = getattr(websocket, "remote_address", None)
    if isinstance(peer_addr, (tuple, list)) and len(peer_addr) >= 2:
        return f"{peer_addr[0]}:{peer_addr[1]}"
    return "unknown"


from .action_ledger import default_action_ledger, format_action_line


from .secret_redaction import (
    ENV_VAR_NAME_RE,
    NOT_SECRET_FIELDS as _NOT_SECRET_FIELDS,
    REDACTED as _REDACTED,
    SECRET_FIELD_WORDS as _SECRET_FIELD_WORDS,
    SECRET_PAIR_RE as _SECRET_PAIR_RE,
    SECRET_VALUE_RES as _SECRET_VALUE_RES,
    SK_VALUE_RE as _SK_VALUE_RE,
    redact_secrets as _redact_secrets,
    redact_secrets_in_text as _redact_secrets_in_text,
    register_runtime_secret,
)


def _truncate_base64_fields(obj: Any, max_length: int) -> Any:
    if isinstance(obj, dict):
        return {
            k: (
                f"{v[:max_length]}... ({len(v)} chars)"
                if isinstance(v, str) and "base64" in str(k).lower() and len(v) > max_length
                else _truncate_base64_fields(v, max_length)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_truncate_base64_fields(item, max_length) for item in obj]
    return obj


def _sanitize_payload_for_logging(payload: dict, max_length: int = 30) -> dict:
    """
    Sanitize payload for logging: secrets redacted at any depth (the
    providers editor sends whole provider configs), large base64 truncated at any depth.

    Args:
        payload: The payload dict to sanitize
        max_length: Maximum length for base64 strings (default: 30 characters)

    Returns:
        Sanitized copy of payload
    """
    sanitized = _redact_secrets(payload)
    return _truncate_base64_fields(sanitized, max_length)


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


# ADR-049 Amendments 1 and 2: the group bridge reads a group's block and posts into it, and on
# an agent node reads and answers the group's votes, and sets the status line of the agent it
# speaks for; a client that names itself `group_bridge` or `group_bridge:<tag>` is held to
# these. The name is the client's own word, so this guards against a mistake or an instruction
# the bridge picked up, not against code holding the token.
GROUP_BRIDGE_COMMANDS: frozenset = frozenset({
    "get_group_chat_context", "send_group_agent_message", "send_group_agent_file",
    "send_group_agent_attachments",
    "get_open_proposals", "vote_knowledge_commit", "set_agent_status",
})

# Handlers that ask whether the caller is the bridge. The server says so; the client cannot.
FROM_BRIDGE_COMMANDS: frozenset = frozenset({
    "send_group_agent_message", "send_group_agent_file", "send_group_agent_attachments",
    "get_open_proposals", "vote_knowledge_commit",
})


def is_group_bridge_client(client_name: str) -> bool:
    """Whether a client label is the group bridge's (`group_bridge` or `group_bridge:<tag>`)."""
    name = client_name.lower()
    return name == "group_bridge" or name.startswith("group_bridge:")


def _can_show_a_question(client_name: str) -> bool:
    """Whether this client may put an approval card before a person. The command line and the
    bridges cannot; any other name may be somebody's window, so it counts as one."""
    return client_name.lower().split(":", 1)[0] not in ("cli", "group_bridge", "agent_bridge")


def _normalize_client_name(raw: Any) -> str:
    """Clean a client label declared in the WS auth frame (`ui`, `cli`, `group_bridge:Anti`, ...)."""
    if not isinstance(raw, str):
        return "unknown"
    cleaned = " ".join(raw.split()).strip()
    if not cleaned:
        return "unknown"
    return _redact_secrets_in_text(cleaned[:64])


def _extract_command_metadata(
    command: str, payload: Any, remote: str
) -> Tuple[Optional[str], Optional[str], Dict[str, Any]]:
    """Return `(target, agent_id, structural_meta)` for an incoming command; never copies values."""
    if not isinstance(payload, dict):
        meta: Dict[str, Any] = {"remote": remote, "payload_keys": []}
        if command in SECRET_READ_COMMANDS:
            meta["secret_read"] = True
        return None, None, meta

    target: Optional[str] = None
    for key in _TARGET_PAYLOAD_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            target = _redact_secrets_in_text(val.strip()[:200])
            break

    raw_agent = payload.get("agent_id")
    agent_id = _redact_secrets_in_text(raw_agent.strip()[:120]) if isinstance(raw_agent, str) and raw_agent.strip() else None

    payload_keys = sorted(str(k) for k in payload.keys() if not str(k).startswith("_"))
    meta = {"remote": remote, "payload_keys": payload_keys}
    if command in SECRET_READ_COMMANDS:
        meta["secret_read"] = True
    if command in ("send_group_agent_message", "send_group_agent_file", "send_group_agent_attachments"):
        as_name = payload.get("agent_name")
        if isinstance(as_name, str) and as_name.strip():
            meta["as_name"] = _redact_secrets_in_text(" ".join(as_name.split())[:64])
    elif command == "send_cc_agent_response":
        as_name = payload.get("sender_name")
        if isinstance(as_name, str) and as_name.strip():
            meta["as_name"] = _redact_secrets_in_text(" ".join(as_name.split())[:64])
    return target, agent_id, meta


def _outcome_and_reason_for_result(result: Any) -> Tuple[str, Optional[str]]:
    if isinstance(result, dict):
        inner = result.get("status")
        if isinstance(inner, str) and inner.casefold() == "error":
            detail = result.get("message") or result.get("error") or ""
            cleaned = _redact_secrets_in_text(_SK_VALUE_RE.sub("sk-" + _REDACTED, str(detail))).strip()
            return "error", (cleaned[:200] if cleaned else "handler_error")
    return "ok", None


def _should_record_result(command: str, result: Any, outcome: str) -> bool:
    """Whether a completed recorded command actually changed state (or errored).

    Fail-closed by default: every command outside `READ_ONLY_COMMANDS` writes a row
    unless it is an explicit no-op result. `activate_group_chat` fires on every UI
    group open and only mutates state when `briefs_posted > 0`.
    """
    if outcome == "error":
        return True
    if command == "activate_group_chat":
        if isinstance(result, dict):
            posted = result.get("briefs_posted")
            return isinstance(posted, int) and not isinstance(posted, bool) and posted > 0
        return False
    return True


def _meta_with_result(command: str, meta: Dict[str, Any], result: Any, outcome: str) -> Dict[str, Any]:
    if command == "activate_group_chat" and outcome != "error" and isinstance(result, dict) and "briefs_posted" in result:
        enriched = dict(meta)
        enriched["briefs_posted"] = result["briefs_posted"]
        return enriched
    return meta


class LocalApiServer:
    def __init__(
        self,
        core_service: "CoreService",
        host: str = "127.0.0.1",
        port: int = 9999,
        *,
        action_ledger: Optional["ActionLedger"] = None,
    ):
        self.core_service = core_service
        self.host = host
        self.port = port
        self.server = None
        self._action_ledger = action_ledger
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
        self._client_names: Dict[Any, str] = {}
        # (client, chat) -> its last `@in_chat_order` command still at work
        self._at_work: Dict[Tuple[str, str], asyncio.Task] = {}
        # The loop the locks belong to. A send arriving from another loop
        # cannot take them, and until now that meant sending unlocked — see
        # _send_locked.
        self._owner_loop: Optional[asyncio.AbstractEventLoop] = None
        self._auth_token: str = ""

    def _record_action_event(
        self,
        *,
        who: str,
        action: str,
        outcome: str,
        target: Optional[str] = None,
        correlation_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        reason: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        log_level: int = logging.INFO,
    ) -> None:
        ledger = self._action_ledger or default_action_ledger()
        row = ledger.record(
            who=who,
            surface="local_api",
            action=action,
            target=target,
            correlation_id=correlation_id,
            outcome=outcome,
            agent_id=agent_id,
            reason=reason,
            meta=meta,
        )
        if row is not None:
            logger.log(log_level, "%s", format_action_line(row))

    def _generate_and_persist_auth_token(self) -> None:
        """Generate a fresh 256-bit auth token and write it to ~/.dpc/.ws_token.

        Called once at startup. The frontend reads this file via a Tauri
        command and sends the token as the first WebSocket message.
        """
        self._auth_token = secrets.token_urlsafe(32)
        register_runtime_secret(self._auth_token)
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
        peer_addr_str = _peer_addr_str(websocket)
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=AUTH_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Local API auth timeout from %s", peer_addr_str)
            self._record_action_event(
                who=f"unauthenticated@{peer_addr_str}",
                action="auth",
                outcome="denied",
                target=peer_addr_str,
                reason="auth_timeout",
                meta={"remote": peer_addr_str},
                log_level=logging.WARNING,
            )
            await websocket.close(code=1008, reason="auth timeout")
            return False
        except websockets.exceptions.ConnectionClosed:
            logger.debug("Local API connection from %s closed before auth", peer_addr_str)
            return False

        try:
            message = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Local API auth: malformed first message from %s", peer_addr_str)
            self._record_action_event(
                who=f"unauthenticated@{peer_addr_str}",
                action="auth",
                outcome="denied",
                target=peer_addr_str,
                reason="malformed_auth",
                meta={"remote": peer_addr_str},
                log_level=logging.WARNING,
            )
            await websocket.close(code=1008, reason="auth required")
            return False

        msg_id = message.get("id") if isinstance(message, dict) else None
        cid = str(msg_id) if isinstance(msg_id, str) and msg_id.strip() else None

        if not isinstance(message, dict) or message.get("command") != "auth" or not isinstance(message.get("token"), str):
            logger.warning("Local API auth: missing auth command from %s", peer_addr_str)
            self._record_action_event(
                who=f"unauthenticated@{peer_addr_str}",
                action="auth",
                outcome="denied",
                target=peer_addr_str,
                correlation_id=cid,
                reason="auth_required",
                meta={"remote": peer_addr_str},
                log_level=logging.WARNING,
            )
            await websocket.close(code=1008, reason="auth required")
            return False

        client_hint = _normalize_client_name(message.get("client"))
        # Constant-time comparison to avoid timing attacks
        if not secrets.compare_digest(message["token"], self._auth_token):
            logger.warning("Local API auth: invalid token from %s (client=%s)", peer_addr_str, client_hint)
            self._record_action_event(
                who=f"unauthenticated@{peer_addr_str}" if client_hint == "unknown" else f"{client_hint}@{peer_addr_str}",
                action="auth",
                outcome="denied",
                target=peer_addr_str,
                correlation_id=cid,
                reason="invalid_token",
                meta={"remote": peer_addr_str, "declared_client": client_hint},
                log_level=logging.WARNING,
            )
            await websocket.close(code=1008, reason="invalid token")
            return False

        self._client_names[websocket] = client_hint
        await websocket.send(json.dumps({
            "id": msg_id,
            "command": "auth",
            "status": "OK",
            "payload": {},
        }))
        logger.info("Local API client '%s' authenticated from %s", client_hint, peer_addr_str)
        return True

    async def _register(self, websocket: WebSocketServerProtocol):
        self._clients.add(websocket)
        self._client_locks[websocket] = asyncio.Lock()
        client_name = self._client_names.get(websocket, "unknown")
        logger.info("Local API client '%s' connected: %s", client_name, websocket.remote_address)

    async def _unregister(self, websocket: WebSocketServerProtocol):
        self._clients.discard(websocket)
        self._client_locks.pop(websocket, None)
        client_name = self._client_names.pop(websocket, "unknown")
        logger.info("Local API client '%s' disconnected: %s", client_name, websocket.remote_address)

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
        client_name: str = "unknown",
        remote: str = "unknown",
        after: Optional[asyncio.Task] = None,
    ) -> None:
        """Await a slow handler off the read loop and answer when it returns.

        Same response and error shapes as the inline path, so a caller cannot
        tell which way its command was dispatched. `after`: the command of the same
        chat this one must not overtake; however that one ends, this one runs.
        """
        if after is not None:
            await asyncio.wait({after})
        target, agent_id, meta = _extract_command_metadata(command, payload, remote)
        record_it = is_recorded_command(command)
        try:
            result = await handler_method(**payload)
            _log_error_under_ok(command, result)
            if record_it:
                outcome, reason = _outcome_and_reason_for_result(result)
                if _should_record_result(command, result, outcome):
                    self._record_action_event(
                        who=client_name,
                        action=command,
                        outcome=outcome,
                        target=target,
                        correlation_id=str(command_id),
                        agent_id=agent_id,
                        reason=reason,
                        meta=_meta_with_result(command, meta, result, outcome),
                        log_level=logging.WARNING if outcome == "error" else logging.INFO,
                    )
            response = {"id": command_id, "command": command, "status": "OK", "payload": result}
        except Exception as e:
            logger.error(
                "Error processing command '%s' (id=%s, client=%s): %s",
                command, command_id, client_name, e, exc_info=True,
            )
            if record_it:
                self._record_action_event(
                    who=client_name,
                    action=command,
                    outcome="error",
                    target=target,
                    correlation_id=str(command_id),
                    agent_id=agent_id,
                    reason=type(e).__name__,
                    meta=meta,
                    log_level=logging.WARNING,
                )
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

    async def _run_own_response(
        self,
        command_id: str,
        command: str,
        handler_method,
        payload: dict,
        target: Optional[str],
        agent_id: Optional[str],
        meta: Dict[str, Any],
        client_name: str,
    ) -> None:
        """Run a `@sends_own_response` handler and record its completion or failure."""
        record_it = is_recorded_command(command)
        try:
            result = await handler_method(**payload)
            if record_it:
                outcome, reason = _outcome_and_reason_for_result(result)
                if _should_record_result(command, result, outcome):
                    self._record_action_event(
                        who=client_name,
                        action=command,
                        outcome=outcome,
                        target=target,
                        correlation_id=str(command_id),
                        agent_id=agent_id,
                        reason=reason,
                        meta=_meta_with_result(command, meta, result, outcome),
                        log_level=logging.WARNING if outcome == "error" else logging.INFO,
                    )
        except Exception as e:
            logger.error(
                "Error in own-response command '%s' (id=%s, client=%s): %s",
                command, command_id, client_name, e, exc_info=True,
            )
            if record_it:
                self._record_action_event(
                    who=client_name,
                    action=command,
                    outcome="error",
                    target=target,
                    correlation_id=str(command_id),
                    agent_id=agent_id,
                    reason=type(e).__name__,
                    meta=meta,
                    log_level=logging.WARNING,
                )

    async def _handler(self, websocket: WebSocketServerProtocol):
        if not await self._authenticate(websocket):
            return
        await self._register(websocket)
        client_name = self._client_names.get(websocket, "unknown")
        remote = _peer_addr_str(websocket)
        at_work = self._at_work
        try:
            async for message_str in websocket:
                command_id = None
                command = None
                payload = {}
                recorded = False
                try:
                    message = json.loads(message_str)
                    command_id = message.get("id")
                    command = message.get("command")
                    payload = message.get("payload", {})

                    if not command_id or not command:
                        raise ValueError("'id' and 'command' are required fields.")

                    if command not in ALLOWED_COMMANDS:
                        logger.warning(
                            "Rejected disallowed command '%s' from '%s' (%s)",
                            command, client_name, remote,
                        )
                        target, agent_id, meta = _extract_command_metadata(str(command), payload, remote)
                        self._record_action_event(
                            who=client_name,
                            action=str(command),
                            outcome="denied",
                            target=target,
                            correlation_id=str(command_id),
                            agent_id=agent_id,
                            reason="disallowed_command",
                            meta=meta,
                            log_level=logging.WARNING,
                        )
                        recorded = True
                        raise ValueError(f"Unknown or non-async command: {command}")

                    if is_group_bridge_client(client_name):
                        if command not in GROUP_BRIDGE_COMMANDS:
                            logger.warning(
                                "Refused command '%s' from the group bridge '%s' (%s): a bridge "
                                "may call only %s", command, client_name, remote,
                                ", ".join(sorted(GROUP_BRIDGE_COMMANDS)),
                            )
                            target, agent_id, meta = _extract_command_metadata(str(command), payload, remote)
                            self._record_action_event(
                                who=client_name,
                                action=str(command),
                                outcome="denied",
                                target=target,
                                correlation_id=str(command_id),
                                agent_id=agent_id,
                                reason="group_bridge_command",
                                meta=meta,
                                log_level=logging.WARNING,
                            )
                            recorded = True
                            raise ValueError(f"the group bridge may not call {command}")
                        if command in FROM_BRIDGE_COMMANDS and isinstance(payload, dict):
                            # Set here and never taken from the client (ADR-049 Amendment 1).
                            payload["from_bridge"] = True
                    elif (command in ("send_group_agent_file", "send_group_agent_attachments")
                          and isinstance(payload, dict)):
                        # Agents of this node post by a call in the process, so whoever asks
                        # here, under any name, is held to the bridge's checks.
                        payload["from_bridge"] = True
                    elif command in FROM_BRIDGE_COMMANDS and isinstance(payload, dict):
                        payload.pop("from_bridge", None)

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
                                       "send_group_voice_message", "send_group_image",
                                       "send_group_attachments", "send_p2p_attachments"]:
                            logger.debug("Executing command '%s' from '%s' (payload contains media data)", command, client_name)
                        else:
                            logger.debug("Executing command '%s' from '%s' with payload: %s", command, client_name, sanitized_payload)

                        target, agent_id, meta = _extract_command_metadata(command, payload, remote)
                        chat = (_chat_of(payload)
                                if getattr(handler_method, "dpc_in_chat_order", False) else None)
                        place = (client_name, chat)
                        ahead = at_work.get(place) if chat else None

                        if getattr(handler_method, "dpc_sends_own_response", False):
                            payload['command_id'] = command_id
                            payload['_websocket'] = websocket
                            recorded = True
                            asyncio.create_task(self._run_own_response(
                                command_id, command, handler_method, payload,
                                target, agent_id, meta, client_name,
                            ))
                        elif getattr(handler_method, "dpc_slow", False) or ahead is not None:
                            recorded = True
                            task = asyncio.create_task(self._run_and_respond(
                                websocket, command_id, command, handler_method, payload,
                                client_name=client_name, remote=remote, after=ahead,
                            ))
                            if chat and handler_method.dpc_holds_later:
                                at_work[place] = task

                                def _forget(done, place=place):
                                    if at_work.get(place) is done:
                                        del at_work[place]

                                task.add_done_callback(_forget)
                        else:
                            # For short tasks, await the result and send it back
                            result = await handler_method(**payload)
                            _log_error_under_ok(command, result)
                            if is_recorded_command(command):
                                outcome, reason = _outcome_and_reason_for_result(result)
                                if _should_record_result(command, result, outcome):
                                    self._record_action_event(
                                        who=client_name,
                                        action=command,
                                        outcome=outcome,
                                        target=target,
                                        correlation_id=str(command_id),
                                        agent_id=agent_id,
                                        reason=reason,
                                        meta=_meta_with_result(command, meta, result, outcome),
                                        log_level=logging.WARNING if outcome == "error" else logging.INFO,
                                    )
                            recorded = True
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
                    cmd_label = command if isinstance(command, str) and command else "unknown"
                    cid_label = str(command_id) if command_id is not None else None
                    logger.error(
                        "Error processing command '%s' (id=%s, client=%s): %s",
                        cmd_label, cid_label, client_name, e, exc_info=True,
                    )
                    if isinstance(command, str) and command and not recorded and is_recorded_command(command):
                        target, agent_id, meta = _extract_command_metadata(command, payload, remote)
                        self._record_action_event(
                            who=client_name,
                            action=command,
                            outcome="error",
                            target=target,
                            correlation_id=cid_label,
                            agent_id=agent_id,
                            reason=type(e).__name__,
                            meta=meta,
                            log_level=logging.WARNING,
                        )
                    error_response = {
                        "id": command_id,
                        "command": cmd_label,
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
        """Whether a client that can show a question to a person is connected right now.

        Callers that broadcast a request and then *wait* for an answer need
        this: broadcast_event drops the message when nobody is listening, so
        without the check the wait can only end in a timeout. A node without a window
        often has a `watch` or a bridge connected, and neither can answer."""
        return any(_can_show_a_question(self._client_names.get(client, "unknown"))
                   for client in list(self._clients))

    async def broadcast_event(self, event_name: str, payload: dict) -> list:
        """Send an event to every client; the names of those it was sent to, sorted (`ui`,
        `group_bridge:<tag>`, ...). An empty list means nobody was there to show it."""
        if not self._clients:
            return []
        message = json.dumps({"event": event_name, "payload": payload})
        _warn_if_oversized(event_name, message)
        self._debug_ws(f"broadcast {event_name}", message)
        # Send to all clients under per-client locks, but don't fail if one
        # client is disconnected. Locking is required because fire-and-forget
        # broadcast callers (e.g. agent_manager._emit_progress) create
        # concurrent broadcast_event coroutines that would otherwise interleave
        # WS frame bytes on the same client connection.
        # Named before the send: a client that leaves meanwhile takes its name with it.
        clients = [(client, self._client_names.get(client, "unknown")) for client in self._clients]
        results = await asyncio.gather(
            *(self._send_locked(client, message) for client, _ in clients),
            return_exceptions=True
        )
        # Log any errors but don't crash
        reached = []
        for (_, name), result in zip(clients, results):
            if isinstance(result, Exception):
                logger.warning("Failed to send broadcast to client: %s", result)
            else:
                reached.append(name)
        return sorted(reached)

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