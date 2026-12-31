// dpc-client/ui/src/lib/types.ts
// Shared TypeScript interfaces for coreService stores.
// All domain services import from here; coreService.ts re-exports for backward compat.

// --- Chat Message Types ---
// Canonical definitions used across +page.svelte, ChatPanel, AgentPanel, ChatMessageList.
// Single source of truth — do not redefine locally in components.

import type { StopNote } from './utils/stopNotes';
import type { UnbackedClaim } from './utils/unbackedClaim';

export type Mention = {
  node_id: string;
  name: string;
  start: number;
  end: number;
};

/** What became of a file this node sent (core: sent_file_status.py). */
export type SentFileStatus = {
  status?: string;             // waiting | sending | delivered | not_delivered; 'completed' on an older record
  reason?: string;             // not_delivered: the FILE_CANCEL word, or a local one
  denial_reason?: string;      // The receiver's own sentence, when it sent one
  transfer_id?: string;
};

export type MessageAttachment = {
  type: 'file' | 'image' | 'voice';
  filename: string;
  file_path?: string;          // Full-size image file path (P2P file transfers)
  size_bytes: number;
  size_mb?: number;
  hash?: string;
  mime_type?: string;
  transfer_id?: string;
  status?: string;
  reason?: string;             // Why a sent file was not delivered (SentFileStatus)
  denial_reason?: string;
  member_status?: Record<string, SentFileStatus>;  // A sent group file, per member node id
  available?: boolean;         // false: the record names a file that is not on this node (synced from another)
  data_url?: string;           // Base64 data URL (used in ChatPanel image preview)
  duration_seconds?: number;   // An audio file's length when the record knows it; else the player measures it
  sha256?: string;             // Hex digest of the kept file's bytes (keep_agent_chat_attachment)
  caption?: string;            // A line the agent posted with the file (chat_post_file)
  // The library track this file is, when the agent posted a music take (ADR-051 D40).
  // "Open in player" shows only when track_id is set.
  music?: { track_id?: string; take_id?: string; job_id?: string };
  thumbnail?: string;          // Base64 thumbnail data URL
  // Image-specific fields (Phase 2.4 / VL descriptions across AI, Agent, and Group chats):
  dimensions?: { width: number; height: number };
  vision_analyzed?: boolean;   // Was vision analysis attached to this image?
  vision_result?: string;      // Per-image vision description text
  vision_verified?: boolean;   // Set by this node's backend when the author's signed description verified on receipt
  vision_error?: string;       // Display-only reason when describe_for_agents (VL) failed
  // Voice-specific fields (v0.13.0):
  voice_metadata?: {
    duration_seconds: number;
    sample_rate: number;
    channels: number;
    codec: string;
    recorded_at: string;
  };
  // Voice transcription (v0.13.2+):
  transcription?: {
    text: string;
    provider: string;
    transcriber_node_id?: string;
    confidence?: number;
    language?: string;
    timestamp?: string;
    remote_provider_node_id?: string;
  };
};

/** Why an agent turn ended without an answer: the closed values of a history
 *  record's `turn_end` (conversation_monitor.TURN_END_VALUES). Absent on an answer. */
export type TurnEnd = 'stopped' | 'killed' | 'failed' | 'refused' | 'guard';

export type Message = {
  id: string;
  sender: string;
  senderName?: string;         // Display name for the sender (peer name or model name)
  text: string;
  timestamp: number;
  commandId?: string;
  model?: string;              // AI model name (for AI responses)
  streamingRaw?: string;       // v0.16.0+: Raw streaming text (shown in collapsible)
  thinking?: string;           // Thinking/reasoning content (v1.4+)
  thinkingTokens?: number;     // Tokens used for thinking (v1.4+)
  thinkingSource?: string;     // How thinkingTokens were counted ('engine' | 'estimated' | 'none')
  mentions?: Mention[];        // @-mentions in group chat messages
  attachments?: MessageAttachment[];
  isError?: boolean;           // Error message styling (v0.19.2+)
  turnEnd?: TurnEnd;           // Why an agent turn ended without an answer (history `turn_end`)
  pending?: boolean;           // Optimistic bubble awaiting server confirmation (group image send)
  describing?: boolean;        // Optimistic "Describing… (VL)" indicator while backend runs vision
  isAgent?: boolean;           // Agent message in group chat (v0.25.0+)
  agentOwner?: string | null;
  msg_index?: number;          // Sequential message number (MSG-CHAIN, v0.25.0+)
  tool_calls?: Array<{         // Tool call trace (S185, persisted in history.json)
    tool: string;
    input: string;
    output: string;
    is_error: boolean;
    duration_ms: number;
    round: number;
  }>;
  speed_summary?: SpeedSummary; // The finished turn's strip (history `speed_summary`, beside tool_calls)
  stop_notes?: StopNote[];      // The Stop lines of a stopped turn (history `stop_notes`)
  unbacked_claim?: UnbackedClaim; // The answer reported actions its turn never performed (history `unbacked_claim`)
  verification?: string;        // Signature verdict of the record's author (group records, DPC #111)
};

/** The finished agent turn's strip, made by the backend (loop.py speed_summary_of)
 *  and stored on the message: medians of the rounds' speeds, the last round's
 *  occupancy, the cache counts summed over the rounds that stated both. */
export interface SpeedSummary {
  rounds?: number;
  prefill_tok_s?: number | null;
  decode_tok_s?: number | null;
  total_tok_s?: number | null;
  context_used?: number | null;
  context_window?: number | null;
  context_reserve?: number | null;
  cached_tokens?: number | null;
  prompt_tokens?: number | null;
  round?: number | null;
  model?: string;
  median?: boolean;
}

/** A chat record this node refused because its signature is wrong (DPC #111):
 *  the backend keeps it in a store of its own, never in the history, and the
 *  UI shows it as a red row at the record's own place in time. Every
 *  `claimed_*` field is the record's own say-so — untrusted by definition. */
export type RejectedRecord = {
  key: string;                     // stable id of the row: the UI upserts by it
  conversation_id: string;
  record_id: string | null;        // the refused record's own id
  reason: 'signer_mismatch' | 'content_hash_mismatch' | 'signature_check_failed'
        | 'invalid_signature' | 'unsigned' | 'unknown_preimage' | 'conflict' | 'not_a_member'
        | 'unnamed';
  transport_node_id: string | null;       // the node that handed the record over
  claimed_sender_node_id: string | null;  // who the record says wrote it
  claimed_sender_name: string | null;
  claimed_sender_type: string | null;
  claimed_agent_owner: string | null;
  signer_node_id: string | null;          // who the record says signed it
  claimed_content_hash: string | null;
  computed_content_hash: string | null;
  signature: string | null;
  preimage_version: string | null;
  record_timestamp: string | null;        // the record's own time as it arrived, ISO 8601 (may be absent or garbage)
  first_seen: string;                     // ISO 8601 UTC
  last_seen: string;                      // ISO 8601 UTC
  repeat_count: number;
  live_count: number;                     // how many of the repeats came live...
  sync_count: number;                     // ...and how many by history sync
  repair_count: number;                   // ...and how many the split-folder repair found
  text: string;
  text_truncated: boolean;
  /** false when the chat keeps no history, so the text was not stored with the
   *  refusal; absent on a row written before the field existed (read as kept). */
  text_kept?: boolean;
};

/** What the red rows cannot say by themselves (DPC #111): how many of this
 *  chat's refused records moved to the store's archive — past the caps, kept
 *  on disk, never read back at runtime — and whether the store itself last
 *  failed to read or keep, in which case the rows on screen may be
 *  incomplete. `error` is a fixed sentence, never the raw error text. */
export type RejectedRecordsMeta = {
  archived: number;        // rows of this chat that moved to the archive
  error: string | null;    // set while the store could not be read or kept
};

// --- Provider System ---

export interface ProviderInfo {
    alias: string;
    model: string;
    type: string;
    supports_vision: boolean;
    supports_voice?: boolean;  // v0.13.0+
    /** Vendor rows only: the currency `compute.vendor_quotas` is counted in for
     *  this alias (`pricing.vendor_ceiling_currency`), or null where the doors
     *  refuse it as unrated. Absent on local rows and from an older backend.
     *  Also the default unit of the alias's tariff (`tariffCurrencyOf`). */
    ceiling_currency?: string | null;
}

export interface DefaultProvidersResponse {
    default_provider: string;
    vision_provider: string;
    voice_provider?: string;   // v0.13.0+
    agent_provider?: string;   // v0.18.0+
}

export interface ProvidersListResponse {
    providers: ProviderInfo[];
    default_provider: string;
    vision_provider: string;
}

// --- Agent System ---

export interface AgentInfo {
    agent_id: string;
    name: string;
    provider_alias: string;
    profile_name: string;
    instruction_set_name: string;
    created_at: string;
    updated_at?: string;
    compute_host?: string;
    reasoning_effort?: string;
    // Role names (main, sleep, snapshot, compaction) whose alias is absent from this
    // node's providers; [] for an agent that runs on a peer.
    missing_aliases?: string[];
    // {role: alias} for every model role of an agent that runs its models here.
    alias_roles?: Record<string, string>;
    // Telegram integration fields (v0.22.0+)
    telegram_enabled?: boolean;
    telegram_bot_token?: string;
    telegram_allowed_chat_ids?: string[];
    telegram_owner_user_id?: string | null;
    telegram_event_filter?: string[];
    telegram_max_events_per_minute?: number;
    telegram_cooldown_seconds?: number;
    telegram_burst_quiet_seconds?: number | null;
    telegram_transcription_enabled?: boolean;
    telegram_linked_at?: string;
    // Legacy field (deprecated in favor of telegram_allowed_chat_ids)
    telegram_chat_id?: string;
}

export interface AgentConfig {
    agent_id: string;
    name: string;
    provider_alias: string;
    profile_name: string;
    instruction_set_name: string;
    created_at: string;
    updated_at?: string;
    budget_usd?: number;
    max_rounds?: number;
    reasoning_effort?: string;
}

// --- File Transfer ---

export interface FileTransfer {
    transfer_id: string;
    node_id: string;
    filename: string;
    direction: 'upload' | 'download';
    progress: number;          // 0-100
    status: 'pending' | 'transferring' | 'complete' | 'cancelled' | 'error';
    size_bytes?: number;
    mime_type?: string;
    bytes_per_second?: number;     // From file_transfer_progress: speed over the last 5 s
    seconds_left?: number | null;  // From file_transfer_progress: null while the speed is not known
    peer_disconnected?: boolean;   // From file_transfer_progress: kept until the peer comes back
    group_id?: string;             // A group file, either direction
    sender_name?: string;          // An incoming offer's name for node_id
    sender_node_id?: string;       // A group file's author as the offer claims it (unsigned); node_id is the hop
}

// --- Group Chat ---

export interface GroupChat {
    group_id: string;
    name: string;
    topic?: string;
    created_by: string;
    members: string[];         // node_ids
    agents?: Record<string, string[]>; // node_id -> agent_ids
    agent_names?: Record<string, Record<string, string>>; // node_id -> {agent_id -> name}
    version?: number;
    reasoning_effort?: string;
    // Local to this node, never synced (ADR-049): the chat's kind as the backend computed it,
    // the group's own audience mark, and the kind without the mark.
    kind?: string;
    audience?: 'private' | 'shared' | null;
    roster_kind?: string;
    node_groups?: string[];  // node groups of the other nodes in the room
    own_nodes?: string[];    // node ids that are own nodes for every agent of this node here
}

// --- Node / Connection Status ---

export interface PeerInfo {
    node_id: string;
    name?: string;             // Short peer name (alias for display_name in some payloads)
    display_name?: string;
    connection_strategy?: string;
    is_connected: boolean;
    /** What the peer says it runs; {} when it did not say. */
    stated_code?: { version?: string; commit?: string; modified?: boolean };
}

export interface NodeStatus {
    node_id: string;
    display_name?: string;
    mode: 'online' | 'offline' | 'degraded';
    version?: string;
    /** The commit the backend was started from; absent outside a git checkout. */
    commit?: string;
    modified?: boolean;
    peer_info?: PeerInfo[];
    connected_peers?: string[];
    p2p_peers?: string[];      // Legacy: flat list of connected peer node_ids
    /** False when the optional voice-memory extra is missing; absent on an older backend. */
    voice_memory_installed?: boolean;
}

// --- P2P Messaging ---

export interface P2PMessage {
    message_id: string;
    conversation_id?: string;
    msg_index?: number;
    sender_node_id: string;
    sender_name?: string;
    text: string;
    timestamp?: number;
    attachments?: MessageAttachment[];
    /** A received file that completed a record already here: its place in that record's attachments. */
    attachment_index?: number;
    /** Live multi-attachment bundle arrival that merges into the existing bubble. */
    merge_attachment?: boolean;
}

// --- Knowledge Commit ---

export interface VoteTally {
    approve: number;
    reject: number;
    request_changes?: number;  // Revision-requested votes
    abstain?: number;          // Participants that could not judge the proposal
    total: number;
    participants?: number;     // The denominator: the roster the proposal names
}

export interface KnowledgeCommit {
    proposal_id: string;
    topic: string;
    content: string;
    status?: 'pending' | 'approved' | 'rejected';
    vote_tally?: VoteTally;
    proposed_by?: string;
    entries?: unknown[];
    proposal?: { topic?: string; [key: string]: unknown }; // Nested proposal object (some payloads)
}

export interface KnowledgeEntry {
    content: string;
    tags: string[];
    confidence: number;
    cultural_specific: boolean;
    requires_context: string[];
    alternative_viewpoints: string[];
    edited_by?: string | null;
    edited_at?: string | null;
}

// Full proposal payload (knowledge_commit_proposed event) — superset of KnowledgeCommit.
// Used by KnowledgeCommitDialog.svelte for the commit review/vote UI.
export interface KnowledgeCommitProposal extends KnowledgeCommit {
    conversation_id?: string;
    summary: string;
    entries: KnowledgeEntry[];   // Override base entries?: unknown[]
    participants: string[];
    cultural_perspectives: string[];
    alternatives: string[];
    devil_advocate: string | null;
    avg_confidence: number;
}

// --- Voice Transcription ---

export interface VoiceTranscription {
    transfer_id: string;
    node_id: string;
    // One voice message becomes one transfer per recipient, so the sender's own
    // record carries no transfer id; the file name is minted once and joins them.
    filename?: string;
    // The conversation the backend bound it to (a group id or the peer's node id);
    // the chat window updates that chat only. The record's id, when known.
    conversation_id?: string;
    message_id?: string;
    text: string;
    provider: string;
    confidence?: number;
    language?: string;
    transcriber_node_id?: string;  // Node that performed transcription (v0.13.2+)
    timestamp?: string;            // ISO 8601 timestamp
    remote_provider_node_id?: string; // Remote provider node (if offloaded)
}

// --- Agent Event Payloads ---

export interface AgentProgressEvent {
    conversation_id: string;
    message?: string;
    // Set on a status line about a Stop ('pressed' | 'summary' | 'kill' | 'before_round_1');
    // the line is in `message`. See utils/stopNotes.ts.
    stop_note?: string;
    round?: number;
    tool_name?: string;
    agent_name?: string;
    agent_id?: string;
    ts?: string;
    // Per-round LLM speed from the llama.cpp provider (live counter beside Stop)
    speed?: {
        alias?: string;
        model?: string;
        round?: number;
        prompt_tokens?: number;
        completion_tokens?: number;
        elapsed_s?: number;
        total_tok_s?: number;
        prefill_tok_s?: number;
        decode_tok_s?: number;
        // Window occupancy of the same round (loop.py: round_progress_payload).
        // Present for every provider, since the window comes from the agent,
        // not from the provider that filled the speed fields above.
        context_used?: number;
        context_window?: number;
        context_reserve?: number;
        // The prompt cache of the same round (loop.py: round_progress_payload):
        // what the provider reused of `prompt_tokens`. Absent when the provider
        // stated no split; a stated 0 is 0. The header shows cached / prompt.
        cached_tokens?: number;
        // The turn so far, rounds up to and including this one (loop.py
        // speed_summary_of); absent from an older backend.
        speed_summary?: SpeedSummary;
        // The run's last context cut (loop.py: round_progress_payload); absent
        // before the first. The header shows it after the context part.
        last_context_cut?: {
            round: number;
            reason: 'rounds' | 'pressure' | 'summary';
            freed_tokens: number;
            kept_rounds: number;
        };
    } | null;
}

export interface AgentProgressClearEvent {
    conversation_id: string;
}

export interface AgentTextChunkEvent {
    conversation_id: string;
    chunk: string;
    ts?: string;
    // The text streamed so far in this turn is withdrawn (loop on_stream_discard); no chunk.
    reset?: boolean;
}

export interface AgentTelegramLinkedEvent {
    agent_id: string;
    chat_id: string;
}

export interface AgentTelegramUnlinkedEvent {
    agent_id: string;
}

export interface AgentHistoryUpdatedEvent {
    conversation_id: string;
    messages: Array<{
        role: string;
        content: string;
        timestamp?: string;
        sender_name?: string;
        attachments?: MessageAttachment[];
    }>;
    tokens_used?: number;
    token_limit?: number;
    thinking?: string;
    message_count?: number;
    tokens_after_last_response?: number;
    tokens_after_last_response_at?: string | null;
    context_breakdown?: Array<{name: string, tokens: number}> | null;
}

// --- File Transfer Event Payloads ---

export interface FileTransferOfferEvent {
    transfer_id: string;
    node_id: string;
    filename: string;
    size_bytes: number;
    mime_type?: string;
    hash?: string;
    sender_name?: string;
    group_id?: string;             // Present for group file transfers
    voice_metadata?: MessageAttachment['voice_metadata'];
    awaiting_permission?: boolean; // No rule names the sender: the dialog asks "allow files from X?"
    sender_node_id?: string;       // A group file's author as the offer claims it (unsigned); node_id is the hop
    kind?: 'file' | 'image' | 'voice';  // Sent with awaiting_permission
    text?: string;                 // What the sender wrote with the file
    // An offer that waits for the person:
    answer_seconds_left?: number;
    bundle_message_id?: string;    // The message the file belongs to
    attachment_index?: number;
    attachment_count?: number;
    /** Every file its message is about to offer; absent from a sender before DPTP 1.23. */
    attachment_list?: { attachment_index: number; filename: string; size_bytes: number; mime_type: string }[];
}

export interface FileTransferProgressEvent {
    transfer_id: string;
    progress_percent: number;
    bytes_sent?: number;
    bytes_total?: number;
    bytes_per_second?: number;
    seconds_left?: number | null;
    /** The connection is lost and the transfer waits for the peer. */
    peer_disconnected?: boolean;
}

export interface FileTransferCompleteEvent {
    transfer_id: string;
    filename: string;
    file_path?: string;
    hash?: string;
    node_id?: string;
    direction?: 'upload' | 'download';
}

export interface FileTransferCancelledEvent {
    transfer_id: string;
    reason: string;
    filename?: string;
    node_id?: string;
    direction?: string;
    group_id?: string;
    /** The receiver's own sentence behind `firewall_denied`; absent from an older peer. */
    denial_reason?: string;
    /** The sent message already shows what became of the file. */
    status_noted?: boolean;
}

export interface FilePreparationStartedEvent {
    filename: string;
    size_mb: number;
    transfer_id?: string;
    conversation_id?: string;
}

export interface FilePreparationProgressEvent {
    filename: string;
    phase: string;
    percent: number;
    transfer_id?: string;
    conversation_id?: string;
}

export interface FilePreparationCompletedEvent {
    filename: string;
    hash: string;
    transfer_id?: string;
    conversation_id?: string;
}

// --- Whisper Model Event Payloads ---

export interface WhisperModelEvent {
    model_name: string;
    provider?: string;         // Provider alias (used in loading events)
    provider_alias?: string;
    vram_freed_gb?: number;
    reason?: string;           // Unload events: idle, released, switched_provider, ...
    download_url?: string;
    size_mb?: number;
}

export interface WhisperModelFailedEvent extends WhisperModelEvent {
    error: string | null;      // Always present on failure events
}

// --- Generic Model Download Event Payloads (2026-09-24) ---
// One event family for any model requiring a download (Whisper, the bge-m3
// embedding model, ...) — replaces the old whisper_model_download_* events.

export interface ModelDownloadRequiredEvent {
    model_name: string;
    revision: string | null;
    purpose: string;                       // e.g. "Voice transcription"
    consequence_if_declined: string;
    on_decline: 'degrade' | 'block';
    size_bytes: number | null;
    // 'package_max': an upper bound (Strata's engine package depends on the card);
    // 'package': the exact package the alias's strata_engine_backend names.
    // 'model_table': Strata's own rounded download_gb for a Strata model (0 with files in place).
    size_source: 'measured' | 'hf_api' | 'package_max' | 'package' | 'model_table' | null;
    cache_path: string;
    // Bytes it occupies once unpacked; null = not stated, never 0.
    installed_bytes?: number | null;
    // Free bytes on cache_path's volume; null when unknown or not checked.
    free_bytes?: number | null;
    // With 'package_max': the smallest variant's sizes, which alone may refuse.
    size_bytes_min?: number | null;
    installed_bytes_min?: number | null;
    provider_alias: string | null;
    // 'strata-model' only: the owner's choice, which the confirm does not carry back
    // (the backend keeps the last one asked); gguf_dir is null when absent.
    strata_model?: { family: string; model: string; images: boolean; gguf_dir: string | null } | null;
    // The weights' licence, shown before the person agrees (a music engine's model files);
    // absent for a download that states none.
    licence?: DownloadLicence | null;
    // The name shown instead of model_name, which stays the key, and where the files come from
    // (`<repo> — <file>, <file>`); a music engine's model files only (Mike's call, team chat 742).
    display_name?: string | null;
    source?: string | null;
    // The files still to fetch with their sizes, and how many the download is when whole (a music engine's
    // model files; team chat 751). Fewer missing than the count: a package that lost a file.
    missing_files?: { name: string; size_bytes: number }[] | null;
    file_count?: number | null;
}

export interface DownloadLicence {
    key: string;              // e.g. 'cc-by-nc-4.0', 'mit'
    url?: string | null;      // the licence text
    note?: string | null;     // one line, e.g. 'CC BY-NC 4.0: non-commercial use only'
}

export interface ModelDownloadStartedEvent {
    model_name: string;
    // The download can be stopped (cancel_model_download); false for Hugging Face and other modules.
    cancellable?: boolean;
}

export interface ModelDownloadCompletedEvent {
    model_name: string;
    // 'strata-model' only: the absolute path of the run config setup wrote.
    run_config?: string;
}

export interface ModelDownloadFailedEvent {
    model_name: string;
    error: string;
    // Both set only when nothing failed: an optional extra is not installed.
    extra?: 'voice-memory' | 'graph-ner';
    // Also set alone when an optional extra's own install failed (model_name is the extra).
    command?: string;
    // The person cancelled it: nothing failed, the .part is kept and the next Download continues from it.
    cancelled?: boolean;
}

// At most one per 0.5 s per download (model_download_service.py,
// PROGRESS_MIN_INTERVAL_S); total_bytes / progress_percent are null when the
// size is unknown.
export interface ModelDownloadProgressEvent {
    model_name: string;
    bytes_done: number;
    total_bytes: number | null;
    progress_percent: number | null;
    // What it is doing, when the download says (model_download_service.PROGRESS_DETAIL_KEYS; a music
    // engine's model files, team chat 751); absent otherwise.
    stage?: 'connecting' | 'receiving' | 'retrying' | 'verifying' | 'unpacking';
    host?: string;
    attempt?: number;
    max_attempts?: number;
    file?: string;
    file_index?: number;
    file_count?: number;
}

export type ModelDownloadStatusState = 'cached' | 'missing' | 'downloading' | 'failed' | 'declined';

export interface ModelDownloadStatusEntry {
    state: ModelDownloadStatusState;
    error?: string;
    // While state is 'downloading': whether cancel_model_download can stop it.
    cancellable?: boolean;
    // Present while state is 'downloading' and a progress report has arrived.
    bytes_done?: number;
    total_bytes?: number | null;
    progress_percent?: number | null;
    // As on ModelDownloadRequiredEvent: so a notice drawn from the status alone shows the name and a package
    // that lost a file reads as such; while downloading, the progress event's fields as well.
    display_name?: string | null;
    missing_files?: { name: string; size_bytes: number }[] | null;
    file_count?: number | null;
    stage?: ModelDownloadProgressEvent['stage'];
    host?: string;
    attempt?: number;
    max_attempts?: number;
    file?: string;
    file_index?: number;
}

// --- Group Chat Event Payloads ---

export interface GroupMessageEvent {
    group_id: string;
    message_id?: string;
    sender_node_id: string;
    sender_name?: string;
    text: string;
    timestamp?: number;
    attachments?: MessageAttachment[];
    mentions?: Mention[];
  is_agent?: boolean;
  sender_type?: string;
  agent_owner?: string | null;
  msg_index?: number;
  /** The signature verdict of the record's author (DPC #111): 'verified',
   *  'unverified', 'legacy' — a 'rejected' record never reaches the UI. Absent
   *  on records stored before verdicts existed and on this node's own records. */
  verification?: string;
}

export interface GroupFileEvent {
    group_id: string;
    message_id?: string;
    /** Position of this message in the conversation, assigned when it was stored. */
    msg_index?: number;
    sender_node_id?: string;
    sender_name?: string;
    /** "agent" for a file an agent of this node posted into the group (chat_post_file, ADR-051 D50 G). */
    sender_type?: string;
    agent_owner?: string;
    filename: string;
    transfer_id?: string;
    size_bytes?: number;
    mime_type?: string;
    text?: string;
    attachments?: MessageAttachment[];
    /** A received file that completed a record already here: its place in that record's attachments. */
    attachment_index?: number;
    /** Live multi-attachment bundle arrival that merges into the existing bubble. */
    merge_attachment?: boolean;
}

/** `group_invite_received`: the whole group record after `apply_sync`, plus the creator's name. */
export interface GroupInviteReceivedEvent extends GroupChat {
    creator_name: string;
    created_at?: string;
    is_discord_bridge?: boolean;
    session_started_at?: string | null;
    session_reset_evidence?: unknown;
}

/** `group_updated`: the fields one local action or one accepted GROUP_SYNC changed, with the version after it. */
export interface GroupUpdatedEvent extends Partial<GroupChat> {
    group_id: string;
    version: number;
}

export interface GroupMemberLeftEvent {
    group_id: string;
    node_id: string;
    member_name?: string;
    remaining_members: string[];
    version: number;
}

export interface GroupDeletedEvent {
    group_id: string;
    group_name?: string;
}

export interface GroupHistorySyncedEvent {
    group_id: string;
    messages: unknown[];
    message_count?: number;
}

// --- Telegram Event Payloads ---

export interface TelegramStatusEvent {
    enabled: boolean;
    connected: boolean;
    conversation_links?: Record<string, string>;
    bot_username?: string;
    error?: string;
}

export interface TelegramMessageEvent {
    conversation_id: string;
    telegram_chat_id: string;
    sender_name: string;
    /** the stored copy's id and time, as on the other Telegram events */
    message_id?: string;
    text: string;
    timestamp: string;
}

export interface TelegramVoiceEvent {
    conversation_id: string;
    telegram_chat_id: string;
    sender_name: string;
    filename?: string;
    file_path?: string;
    transfer_id?: string;
    duration_seconds?: number;
    /** The wire carries the bare text; the panel wraps it as {text, provider}. */
    transcription?: string;
    transcription_provider?: string;
    /** Id and time of the stored copy (`telegram-voice-<id>`, Telegram's send time). */
    message_id?: string;
    timestamp?: string;
}

export interface TelegramImageEvent {
    conversation_id: string;
    telegram_chat_id: string;
    sender_name: string;
    message_id?: string;
    timestamp?: string;
    filename: string;
    caption?: string;
    file_path?: string;
    size_bytes?: number;
}

export interface TelegramFileEvent {
    conversation_id: string;
    telegram_chat_id: string;
    sender_name: string;
    message_id?: string;
    timestamp?: string;
    filename: string;
    caption?: string;
    file_path?: string;
    mime_type?: string;
    size_bytes?: number;
}

// --- Session Event Payloads ---

export interface HistoryRestoredEvent {
    conversation_id: string;
    message_count: number;
    messages: unknown[];
}

export interface NewSessionProposalEvent {
    proposal_id: string;
    initiator_node_id: string;
    conversation_id: string;
    timestamp: string;
    participants: string[];
}

export interface NewSessionResultEvent {
    proposal_id: string;
    result: 'approved' | 'rejected';
    conversation_id: string;
    sender_node_id?: string;     // Only when another node said how the vote ended
    withdrawn?: boolean;         // Beside "rejected": the author ended the vote
    initiator_node_id?: string;
    participants?: string[];
    votes?: Record<string, boolean>;   // The answers this node counted
    vote_tally?: { approve: number; reject: number; total: number };
}

export interface ConversationEvent {
    conversation_id: string;
}

export interface ConversationSettingsChangedEvent {
    conversation_id: string;
    persist_history: boolean;
}

// --- Knowledge Event Payloads ---

export interface ContextUpdatedEvent {
    node_id: string;
    context_hash: string;
}

export interface TokenWarningEvent {
    conversation_id: string;
    usage_percent: number;
    tokens_used: number;
    token_limit: number;
    estimated_tokens?: number;
    history_tokens?: number;                // Conversation history token count
    tokens_after_last_response?: number;    // Full LLM context measured after previous response (one request stale)
    tokens_after_last_response_at?: string | null;  // ISO 8601 timestamp of last measurement
}

export interface ExtractionFailureEvent {
    conversation_id: string;
    reason: string;              // machine-readable: participants_offline, no_entries, ...
    message?: string;            // the sentence written for a person; prefer it on screen
    error?: string;              // legacy; no emitter in knowledge_service.py sends it
}

// Emitted when a peer refused a knowledge-extraction inference request (D2)
// and the extraction was retried on the node's own cold local alias instead.
// dpc-client/core/dpc_client_core/knowledge_service.py ~:1391, payload is
// ConversationMonitor.last_compute_refusal (conversation_monitor.py
// _note_compute_fallback). Sibling of ExtractionFailureEvent above, but this
// one is a fallback that *succeeded* — the peer's refusal must not go silent
// just because extraction still ran (THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL).
export interface KnowledgeExtractionFallbackEvent {
    conversation_id: string | null;
    node_id: string | null;         // the peer that refused, if known
    requested_alias: string | null; // provider/alias that was asked for
    reason: string;                 // free-text error from the refusal (str(primary_error))
    fallback_alias: string;         // local alias extraction actually ran on
}

export interface KnowledgeCommitResultEvent {
    proposal_id: string;
    status: 'approved' | 'rejected' | 'revision_needed' | 'timeout';
    vote_tally: VoteTally;       // Always present in result events
    topic?: string;
    withdrawn?: boolean;         // Beside "timeout": the author ended the vote
}

// --- Provider Event Payloads ---

export interface AIResponseWithImageEvent {
    conversation_id: string;
    response: string;
    /** An agent's name, as its stored answer carries it; absent for an AI chat. */
    sender_name?: string;
    provider?: string;
    model?: string;
}
