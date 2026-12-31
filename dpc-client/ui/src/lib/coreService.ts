// dpc-client/ui/src/lib/coreService.ts
// PRODUCTION VERSION - Clean, no excessive logging

import { get } from 'svelte/store';
import { setLogSender, clearLogSender } from '$lib/logger';

// Import and re-export all shared interfaces from types.ts for backward compatibility
import type {
    ProviderInfo,
    DefaultProvidersResponse,
    ProvidersListResponse,
    AgentInfo,
    AgentConfig,
    FileTransfer,
    GroupChat,
    NodeStatus,
    PeerInfo,
    P2PMessage,
    MessageAttachment,
    KnowledgeCommit,
    KnowledgeCommitProposal,
    KnowledgeEntry,
    VoteTally,
    VoiceTranscription,
    // Event payload types (v0.22+)
    AgentProgressEvent,
    AgentProgressClearEvent,
    AgentTextChunkEvent,
    AgentTelegramLinkedEvent,
    AgentTelegramUnlinkedEvent,
    AgentHistoryUpdatedEvent,
    FileTransferOfferEvent,
    FileTransferProgressEvent,
    FileTransferCompleteEvent,
    FileTransferCancelledEvent,
    FilePreparationStartedEvent,
    FilePreparationProgressEvent,
    FilePreparationCompletedEvent,
    WhisperModelEvent,
    WhisperModelFailedEvent,
    GroupMessageEvent,
    GroupFileEvent,
    GroupMemberLeftEvent,
    GroupDeletedEvent,
    GroupHistorySyncedEvent,
    TelegramStatusEvent,
    TelegramMessageEvent,
    TelegramVoiceEvent,
    TelegramImageEvent,
    TelegramFileEvent,
    HistoryRestoredEvent,
    NewSessionProposalEvent,
    NewSessionResultEvent,
    ConversationEvent,
    ConversationSettingsChangedEvent,
    ContextUpdatedEvent,
    TokenWarningEvent,
    ExtractionFailureEvent,
    KnowledgeExtractionFallbackEvent,
    KnowledgeCommitResultEvent,
    AIResponseWithImageEvent,
} from '$lib/types';

export type {
    ProviderInfo,
    DefaultProvidersResponse,
    ProvidersListResponse,
    AgentInfo,
    AgentConfig,
    FileTransfer,
    GroupChat,
    NodeStatus,
    PeerInfo,
    P2PMessage,
    MessageAttachment,
    KnowledgeCommit,
    KnowledgeCommitProposal,
    KnowledgeEntry,
    VoteTally,
    VoiceTranscription,
    // Event payload types (v0.22+)
    AgentProgressEvent,
    AgentProgressClearEvent,
    AgentTextChunkEvent,
    AgentTelegramLinkedEvent,
    AgentTelegramUnlinkedEvent,
    AgentHistoryUpdatedEvent,
    FileTransferOfferEvent,
    FileTransferProgressEvent,
    FileTransferCompleteEvent,
    FileTransferCancelledEvent,
    FilePreparationStartedEvent,
    FilePreparationProgressEvent,
    FilePreparationCompletedEvent,
    WhisperModelEvent,
    WhisperModelFailedEvent,
    GroupMessageEvent,
    GroupFileEvent,
    GroupMemberLeftEvent,
    GroupDeletedEvent,
    GroupHistorySyncedEvent,
    TelegramStatusEvent,
    TelegramMessageEvent,
    TelegramVoiceEvent,
    TelegramImageEvent,
    TelegramFileEvent,
    HistoryRestoredEvent,
    NewSessionProposalEvent,
    NewSessionResultEvent,
    ConversationEvent,
    ConversationSettingsChangedEvent,
    ContextUpdatedEvent,
    TokenWarningEvent,
    ExtractionFailureEvent,
    KnowledgeExtractionFallbackEvent,
    KnowledgeCommitResultEvent,
    AIResponseWithImageEvent,
};

// --- Service store imports (Step 2c: stores now live in services/) ---
// Imported here for use by the event handler and command functions; re-exported below for
// backward compat (8 components + +page.svelte import from '$lib/coreService').

import { connectionStatus, nodeStatus, coreMessages } from './services/connection';
import { p2pMessages, unreadMessageCounts } from './services/messaging';
import { availableProviders, defaultProviders, providersList, peerProviders, aiResponseWithImage, firewallRulesUpdated, providerBalance, providerBalances, providerAccounts, providerRetries, noticeToast, comfyuiJobFailedQueue, enqueueComfyUIJobFailed, dismissComfyUIJobFailed, type ComfyUIJobFailedEvent, type ComfyUIJobFailedToastItem } from './services/providers';
import { accountRowsFromBalances, accountLevel, balanceErrorText, providerTypeLabel, type AccountRow } from './components/inferenceSharing';
import { blockedNodeIds, loadBlockedNodes } from './services/blockedPeers';
import { blockedIdsFromRules } from './utils/blockedPeers';
import { isBlockedAuthor } from './utils/blockedRuns';
import { integrityFromStatus } from './utils/integrityStatus';
import { mergeGroupEvent } from './utils/groupEvents';
import { kindFieldsOf } from './utils/chatKind';
import { showNotificationIfBackground } from './notificationService';
import {
    CommandTimeoutError,
    SocketClosedError,
    fileSendTimeoutFor,
    getLocalFileSize,
    isCommandTimeoutError,
    isSocketClosedError,
    rejectPendingOnSocketClose,
} from './fileSendTimeout';
export { CommandTimeoutError, SocketClosedError, isCommandTimeoutError, isSocketClosedError };
import { fileSendFields } from './utils/pendingAttachment';
import {
    TURN_COMMAND_CHECK_MS, chatHasTurnOrWaits, isTurnCommand, noteTurnCommandLook, turnCommandTimedOut,
    type TurnCommandWatch,
} from './utils/turnCommandWait';
import {
    fileTransferOffer, fileTransferProgress, fileTransferComplete, fileTransferCancelled,
    activeFileTransfers, filePreparationStarted, filePreparationProgress, filePreparationCompleted,
    filePreparationByChat, recordFilePreparationEvent, clearFilePreparationForChat,
    attachmentRequests, fileRequestStatus, attachmentStatus,
} from './services/fileTransfer';
import { closeFileOffer, noteFileOffer, setFileOffers } from './services/fileOffers';
import { offerOpensDialog } from './fileTransferPermission';
import type { FileOfferAnswer } from './utils/fileOfferCards';
import { applyRequestStatus } from './utils/attachmentRequest';
import { voiceOfferReceived, voiceTranscriptionReceived, voiceTranscriptionComplete, voiceTranscriptionConfig, whisperModelLoadingStarted, whisperModelLoaded, whisperModelLoadingFailed, whisperModelUnloaded } from './services/voice';
import { modelDownloadRequired, modelDownloadStarted, modelDownloadCompleted, modelDownloadFailed, modelDownloadProgress } from './services/modelDownload';
import { groupChats, groupTextReceived, groupFileReceived, groupInviteReceived, groupUpdated, groupMemberLeft, groupDeleted, groupHistorySynced, groupAccessDenied, groupMessageDeleted, tokenUsageUpdated } from './services/groups';
import { rejectedRecords, rejectedRecordsMeta, upsertRejectedRecord, replaceRejectedRecords, loadRejectedRecords } from './services/rejectedRecords';
import { agentsList, agentCreated, agentUpdated, agentDeleted, agentProfiles, agentProgress, agentProgressClear, agentLiveTools, agentLiveAgentIds, agentStopNotes, agentTextChunk, agentChatMessage, userMessageConfirmed, sleepStateChanged, sleepProgress, sleepAgentStates, sleepStateKey, agentTurns, onAgentTurnUpdated, onAgentActivity, forgetAgentTurns } from './services/agents';
import { onCardLeaseUpdated } from './services/cardLease';
import { addStopNote, clearStopNotes, isStopNote } from './utils/stopNotes';
import { telegramEnabled, telegramConnected, telegramStatus, telegramError, telegramLinkedChats, telegramMessages, telegramMessageReceived, telegramVoiceReceived, telegramImageReceived, telegramFileReceived, agentTelegramLinked, agentTelegramUnlinked, agentHistoryUpdated } from './services/telegram';
import { personalContext, contextUpdated, peerContextUpdated, knowledgeCommitProposal, knowledgeCommitResult, knowledgeVoteStatus, extractionFailure, extractionCancelled, extractionFallback, tokenWarning, integrityWarnings, groupKnowledgeChanged } from './services/knowledge';
import { noteProposal, noteResult, noteVote } from './services/openVotes';
import { historyRestored, newSessionProposal, newSessionResult, conversationReset, conversationSettings, conversationSettingsChanged, conversationDeleted } from './services/session';
import type { MusicComment } from './utils/musicComments';
import type { PrepReport } from './utils/musicLyricsPrep';
import type { RawTranscriptAnswer } from './utils/musicLyricsFilter';
import { isMusicModelDownload } from './utils/musicModelDownload';
import { alignLyricsPayload, callMusic, type LibraryEntry, type LyricsAnswer, type MusicAnswer, type MusicFolder, type Playlist } from './utils/musicPlayer';
import type { DiscardReason, MusicCapabilities, MusicEngine, MusicJob, MusicRequest, MusicTake, TakeLoudness } from './utils/musicCreate';
import type { JobQc, TakeQc } from './utils/musicQc';
import type { DeleteExportAnswer, MusicExportInfo, PlaylistExportAnswer, TrackExportAnswer } from './utils/musicExport';

// ADR-052 L4: a dictation may wait in line for the GPU up to the dictation bound
// (`[local_transcription] queue_wait_s`, 600 s by default) and then transcribe; the margin is
// the transcription's own allowance (the former 240 s timeout). A shorter timeout would cut a
// wait the backend still runs. A `queue_wait_s` raised above 600 in config.ini is not seen here.
// The carrier of 600 is the backend's seed table (settings.py `queue_wait_s`); this literal is a
// third copy of it, beside the agent tool's `_DEFAULT_QUEUE_WAIT_S`, pinned equal by
// transcribeTimeout.test.ts and test_a_queued_transcription_outlives_no_caller.py.
const TRANSCRIBE_QUEUE_WAIT_MS = 600_000;
const TRANSCRIBE_WORK_MARGIN_MS = 240_000;

// Re-export all service stores for backward compatibility.
// NOTE: When adding new UI-reactive fields from privacy_rules.json, add the store in
// services/providers.ts and re-export it here. See docs/CONFIGURATION.md "UI integration pattern".
export { connectionStatus, nodeStatus, coreMessages };
export { p2pMessages, unreadMessageCounts };
export { blockedNodeIds };
export { availableProviders, defaultProviders, providersList, peerProviders, aiResponseWithImage, firewallRulesUpdated, providerBalance, providerBalances, providerAccounts, providerRetries, noticeToast, comfyuiJobFailedQueue, enqueueComfyUIJobFailed, dismissComfyUIJobFailed };
export type { ComfyUIJobFailedEvent, ComfyUIJobFailedToastItem };
export { fileTransferOffer, fileTransferProgress, fileTransferComplete, fileTransferCancelled, activeFileTransfers, filePreparationStarted, filePreparationProgress, filePreparationCompleted, filePreparationByChat, clearFilePreparationForChat, attachmentRequests, fileRequestStatus, attachmentStatus };
export { voiceOfferReceived, voiceTranscriptionReceived, voiceTranscriptionComplete, voiceTranscriptionConfig, whisperModelLoadingStarted, whisperModelLoaded, whisperModelLoadingFailed, whisperModelUnloaded };
export { modelDownloadRequired, modelDownloadStarted, modelDownloadCompleted, modelDownloadFailed, modelDownloadProgress };
export { groupChats, groupTextReceived, groupFileReceived, groupInviteReceived, groupUpdated, groupMemberLeft, groupDeleted, groupHistorySynced, groupAccessDenied, groupMessageDeleted, tokenUsageUpdated };
export { rejectedRecords, rejectedRecordsMeta, upsertRejectedRecord, replaceRejectedRecords, loadRejectedRecords };
export { agentsList, agentCreated, agentUpdated, agentDeleted, agentProfiles, agentProgress, agentProgressClear, agentLiveTools, agentLiveAgentIds, agentStopNotes, agentTextChunk, agentChatMessage, userMessageConfirmed, sleepStateChanged, sleepProgress, sleepAgentStates, agentTurns };
export { telegramEnabled, telegramConnected, telegramStatus, telegramError, telegramLinkedChats, telegramMessages, telegramMessageReceived, telegramVoiceReceived, telegramImageReceived, telegramFileReceived, agentTelegramLinked, agentTelegramUnlinked, agentHistoryUpdated };
export { personalContext, contextUpdated, peerContextUpdated, knowledgeCommitProposal, knowledgeCommitResult, knowledgeVoteStatus, extractionFailure, extractionCancelled, extractionFallback, tokenWarning, integrityWarnings, groupKnowledgeChanged };
export { historyRestored, newSessionProposal, newSessionResult, conversationReset, conversationSettings, conversationSettingsChanged, conversationDeleted };

// A group event whose author node (or the node owning the agent that wrote it) is blocked.
function isFromBlockedNode(payload: { sender_node_id?: string; agent_owner?: string | null }): boolean {
    return isBlockedAuthor(new Set(get(blockedNodeIds)), {
        sender: payload?.sender_node_id,
        agentOwner: payload?.agent_owner,
    });
}

// Track currently active chat to prevent unread badges on open chats
let activeChat: string | null = null;

let socket: WebSocket | null = null;
let reconnectTimeout: ReturnType<typeof setTimeout> | null = null;
let reconnectAttempts = 0;
let pollingInterval: ReturnType<typeof setInterval> | null = null;
const MAX_RECONNECT_ATTEMPTS = 5;
const RECONNECT_DELAY = 3000;
// Auth rejections are retried only while the token file keeps changing under
// us, and only a few times: a backend restarting in a loop must not turn into
// a reconnect loop here.
let authRetries = 0;
const MAX_AUTH_RETRIES = 3;
// Served by dpcd the page is not a Tauri window: the bridge on /ws holds the backend's token and has
// authenticated before it passes a frame, so there is no token to read and no auth frame to send.
const BRIDGE_MODE = typeof window !== 'undefined' && !('__TAURI_INTERNALS__' in window);
const API_URL = BRIDGE_MODE
    ? `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`
    : "ws://127.0.0.1:9999";

// Map to track pending command responses
// `turnConversationId` marks a turn command (utils/turnCommandWait.ts): its answer
// may also come as `ai_response_with_image`, which settles it when the reply cannot.
const pendingCommands = new Map<string, { resolve: (value: any) => void; reject: (reason: any) => void; resetTimeout?: () => void; turnConversationId?: string }>();

/** Resolve the oldest turn command waiting on this chat; true if there was one. */
function settleTurnCommand(conversationId: string | undefined): boolean {
    if (!conversationId) return false;
    for (const [id, cmd] of pendingCommands) {
        if (cmd.turnConversationId === conversationId) {
            pendingCommands.delete(id);
            cmd.resolve({ status: 'analyzed', conversation_id: conversationId });
            return true;
        }
    }
    return false;
}

function startPolling() {
    if (pollingInterval) {
        clearInterval(pollingInterval);
    }

    pollingInterval = setInterval(() => {
        if (!socket) {
            if (pollingInterval) {
                clearInterval(pollingInterval);
                pollingInterval = null;
            }
            return;
        }

        // Connection opened: stop polling and let the 'open' event handler
        // do the auth handshake + initial commands. We must NOT sendCommand
        // from here — that would race the auth message and the backend would
        // close us with 1008 (auth required) before we sent the token.
        if (socket.readyState === WebSocket.OPEN) {
            if (pollingInterval) {
                clearInterval(pollingInterval);
                pollingInterval = null;
            }
        }

        // Check if connection closed
        if (socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
            console.log("❌ WebSocket connection closed");
            
            if (pollingInterval) {
                clearInterval(pollingInterval);
                pollingInterval = null;
            }

            const currentStatus = get(connectionStatus);
            if (currentStatus !== 'error') {
                connectionStatus.set('disconnected');
            }
            
            nodeStatus.set(null);
            // No backend, no closing notice: drop the rows rather than leave
            // them claiming waits that no longer exist.
            providerRetries.set(new Map());
            filePreparationByChat.set(new Map());
            rejectPendingOnSocketClose(pendingCommands, undefined, 'Socket polling observed closed state');
            socket = null;

            // Attempt reconnection
            if (reconnectAttempts < MAX_RECONNECT_ATTEMPTS && currentStatus !== 'error') {
                reconnectAttempts++;
                console.log(`Reconnecting... (Attempt ${reconnectAttempts}/${MAX_RECONNECT_ATTEMPTS})`);
                
                reconnectTimeout = setTimeout(() => {
                    connectToCoreService();
                }, RECONNECT_DELAY);
            } else if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
                console.error(`Failed to reconnect after ${MAX_RECONNECT_ATTEMPTS} attempts`);
                connectionStatus.set('error');
            }
        }
    }, 200); // Poll every 200ms
}

export async function connectToCoreService() {
    if (socket && (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN)) {
        return;
    }

    if (reconnectTimeout) {
        clearTimeout(reconnectTimeout);
        reconnectTimeout = null;
    }

    if (pollingInterval) {
        clearInterval(pollingInterval);
        pollingInterval = null;
    }

    connectionStatus.set('connecting');
    console.log(`Connecting to Core Service at ${API_URL}...`);

    // Read the local API auth token BEFORE opening the socket. The backend
    // writes a fresh random token to ~/.dpc/.ws_token on every startup; we
    // present it as the first WebSocket message. We read it up-front (rather
    // than inside the open handler) because any await between socket creation
    // and the auth send opens a race window where polling or the close handler
    // can null `socket` out from under us.
    let authToken: string;
    try {
        if (BRIDGE_MODE) {
            authToken = '';
        } else {
            const { invoke } = await import('@tauri-apps/api/core');
            authToken = await invoke<string>('get_ws_token');
        }
    } catch (e) {
        console.error("❌ Failed to read WS auth token:", e);
        connectionStatus.set('error');
        return;
    }

    try {
        socket = new WebSocket(API_URL);

        // Start polling for state changes
        startPolling();

        // Set up event listeners (belt and suspenders)
        socket.addEventListener('open', () => {
            console.log("✅ WebSocket opened via event");
            // Turn events sent while we were away are lost; list_agents seeds again.
            forgetAgentTurns();

            // Send auth as the FIRST message — synchronously, no awaits.
            // Without this the backend closes us with code 1008 after a 5s timeout.
            // See local_api.py:_authenticate.
            if (BRIDGE_MODE) {
                // The bridge answers no auth frame: the socket opening is the moment it is usable
                socket!.dispatchEvent(new MessageEvent('message', {
                    data: JSON.stringify({ id: 'auth-init', command: 'auth', status: 'OK' }),
                }));
            } else {
                socket!.send(JSON.stringify({ command: 'auth', token: authToken, id: 'auth-init', client: 'ui' }));
            }

            // Nothing else goes out until the backend answers that auth. An open
            // socket used to count as connected and the whole startup batch left
            // immediately: on 2026-08-23 the backend rejected a stale token 0.4s
            // after rewriting it, closed the socket, and get_groups,
            // get_instructions and get_conversation_transcription sat in
            // pendingCommands until their 60s timeouts — after which nobody
            // re-sent them, so the UI stayed without groups and without history.
        });

        socket.addEventListener('message', async (event) => {
            try {
                const message = JSON.parse(event.data);
                coreMessages.set(message);

                // The backend answers the auth frame before anything else
                // (local_api.py:_authenticate). This — not the socket opening —
                // is the moment the connection is usable, and the moment the
                // startup batch may go out.
                if (message.id === 'auth-init' && message.command === 'auth') {
                    if (message.status === 'OK') {
                        connectionStatus.set('connected');
                        reconnectAttempts = 0;
                        authRetries = 0;

                        // Wire the frontend logger to relay messages to ui.log via the backend.
                        setLogSender((level, context, message) => {
                            sendCommand('ui_log', { level, context, message });
                        });

                        sendCommand("get_status");
                        sendCommand("list_providers");
                        sendCommand("get_default_providers");  // Fetch default text/vision providers
                        sendCommand("get_providers_list");     // Fetch full provider list with vision flags
                        sendCommand("get_telegram_status");    // Fetch Telegram status including conversation links
                        loadGroups();                             // Fetch group chats (v0.19.0)
                        loadFileOffers();                         // Questions still open from before this window
                        startBalancePolling();                    // DeepSeek balance poll + low-balance alerts (Phase 2b)

                        // The turns were forgotten when the socket opened and nothing else
                        // seeds them again after the first connect; a turn command that
                        // outlived the old socket judges its chat by them.
                        if ([...pendingCommands.values()].some((c) => c.turnConversationId)) {
                            Promise.resolve(listAgents()).then((r: any) => {
                                if (r?.status === 'success' && r.agents) agentsList.set(r.agents);
                            }).catch(() => { /* the next turn event seeds it */ });
                        }

                        // Stop polling
                        if (pollingInterval) {
                            clearInterval(pollingInterval);
                            pollingInterval = null;
                        }
                    }
                    return;
                }

                // Check if this is a response to a pending command
                if (message.id && pendingCommands.has(message.id)) {
                    const { resolve, reject } = pendingCommands.get(message.id)!;
                    pendingCommands.delete(message.id);

                    // Check for error responses
                    if (message.status === "ERROR") {
                        reject(new Error(message.payload?.message || "Command failed"));
                    } else {
                        resolve(message.payload);
                    }
                }

                if (message.event === "status_update" ||
                    (message.id && message.command === "get_status" && message.status === "OK")) {
                    if (message.event === "status_update" && message.payload.peer_info) {
                        console.log('[StatusUpdate] Received status_update with peer_info:', message.payload.peer_info);
                    }
                    nodeStatus.set({ ...message.payload });
                    integrityWarnings.update((held) => integrityFromStatus(held, message.payload));
                }
                // Handle get_telegram_status response to populate conversation links
                else if (message.id && message.command === "get_telegram_status" && message.status === "OK") {
                    const status = message.payload;
                    console.log("Telegram status loaded:", status);
                    if (status.enabled && status.conversation_links) {
                        // Populate telegramLinkedChats store with conversation_id -> telegram_chat_id mappings
                        telegramLinkedChats.set(new Map(Object.entries(status.conversation_links)));
                        console.log(`[Telegram] Loaded ${Object.keys(status.conversation_links).length} conversation links from backend`);
                    }
                } else if (message.event === "new_p2p_message") {
                    p2pMessages.set(message.payload);

                    // Track unread messages (v0.9.3) - only if this message is not from active chat
                    // Message payload contains: sender_node_id, sender_name, text, message_id
                    const senderId = message.payload.sender_node_id;
                    if (senderId && typeof window !== 'undefined') {
                        // Only increment unread count if this chat is NOT currently active
                        if (senderId !== activeChat) {
                            // Get current unread counts
                            const currentCounts = get(unreadMessageCounts);
                            const currentCount = currentCounts.get(senderId) || 0;
                            // Increment count
                            currentCounts.set(senderId, currentCount + 1);
                            unreadMessageCounts.set(new Map(currentCounts));
                        }
                    }
                } else if (message.event === "connection_status_changed") {
                    // Update node status with new connection status
                    const currentStatus = get(nodeStatus);
                    if (currentStatus) {
                        nodeStatus.set({
                            ...currentStatus,
                            ...message.payload.status
                        });
                    }
                    console.log(`Connection mode changed: ${message.payload.status.mode} - ${message.payload.status.message}`);
                }
                // Knowledge Architecture event handlers
                else if (message.event === "knowledge_commit_proposed") {
                    console.log("Knowledge commit proposal received:", message.payload?.proposal_id, message.payload?.conversation_id);
                    noteProposal(message.payload);
                } else if (message.event === "knowledge_vote_received") {
                    noteVote(message.payload);
                } else if (message.event === "knowledge_commit_approved") {
                    console.log("Knowledge commit approved:", message.payload?.proposal_id, message.payload?.conversation_id);
                    // A group commit lives in the group's folder, not in personal.json (ADR-056):
                    // its list reloads; any other commit refreshes the personal context
                    const approvedIn = message.payload?.conversation_id;
                    if (typeof approvedIn !== "string" || !approvedIn.startsWith("group-")) {
                        sendCommand("get_personal_context");
                    } else {
                        groupKnowledgeChanged.set({ conversation_id: approvedIn, proposal_id: message.payload?.proposal_id });
                    }
                } else if (message.event === "knowledge_vote_deferred") {
                    console.log("Knowledge vote deferred:", message.payload?.proposal_id, message.payload?.conversation_id);
                    knowledgeVoteStatus.set({
                        proposal_id: message.payload?.proposal_id,
                        conversation_id: message.payload?.conversation_id ?? null,
                        status: "pending",
                        message: message.payload?.message ?? "",
                    });
                } else if (message.event === "knowledge_vote_resolved") {
                    console.log("Knowledge vote resolved:", message.payload?.proposal_id, message.payload?.status);
                    knowledgeVoteStatus.set({
                        proposal_id: message.payload?.proposal_id,
                        conversation_id: message.payload?.conversation_id ?? null,
                        status: message.payload?.status === "success" ? "success" : "error",
                        reason: message.payload?.reason,
                        message: message.payload?.message ?? "",
                    });
                } else if (message.event === "knowledge_commit_result") {
                    console.log("Knowledge commit result received:", message.payload?.proposal_id, message.payload?.status);
                    knowledgeCommitResult.set(message.payload);
                    noteResult(message.payload?.proposal_id);
                    if (get(knowledgeVoteStatus)?.proposal_id === message.payload?.proposal_id) {
                        knowledgeVoteStatus.set(null);
                    }
                }
                // New session proposal handlers (v0.11.3)
                else if (message.event === "new_session_proposed") {
                    console.log("New session proposal received:", message.payload);
                    newSessionProposal.set(message.payload);
                } else if (message.event === "new_session_result") {
                    console.log("New session result received:", message.payload);
                    newSessionResult.set(message.payload);

                    // Clear proposal after result
                    newSessionProposal.set(null);

                    // Show toast notification
                    const result = message.payload.result;
                    if (result === "approved") {
                        console.log("✅ New session approved - conversation history cleared");
                    } else if (result === "rejected") {
                        console.log("❌ New session rejected");
                    } else if (result === "timeout") {
                        console.log("⏱️ New session request timed out");
                    }
                }
                // Conversation reset handler (v0.11.3 - for AI chats and approved P2P resets)
                else if (message.event === "conversation_reset") {
                    console.log("Conversation reset received:", message.payload);
                    conversationReset.set(message.payload);
                }
                // Conversation settings changed handler (v0.21.0 - persistence toggle)
                else if (message.event === "conversation_settings_changed") {
                    console.log("Conversation settings changed:", message.payload);
                    conversationSettingsChanged.set(message.payload);
                }
                // Conversation deleted handler (v0.21.0 - full conversation deletion)
                else if (message.event === "conversation_deleted") {
                    console.log("Conversation deleted:", message.payload);
                    conversationDeleted.set(message.payload);
                }
                // Handle token usage update (group chat counter)
                else if (message.event === "token_usage_updated") {
                    tokenUsageUpdated.set(message.payload);
                }
                // A provider is waiting out a backoff (providers/base.py
                // _retry_with_backoff). One event per attempt, keyed by retry_id
                // so two waits cannot clear each other; the finished event below
                // closes the row on recovered, failed or cancelled alike.
                else if (message.event === "provider_retry") {
                    providerRetries.update(m => new Map(m).set(message.payload.retry_id, message.payload));
                }
                else if (message.event === "provider_retry_finished") {
                    providerRetries.update(m => {
                        const next = new Map(m);
                        next.delete(message.payload.retry_id);
                        return next;
                    });
                }
                // Handle token limit warning (Phase 2)
                else if (message.event === "token_limit_warning") {
                    console.log("Token limit warning:", message.payload);
                    tokenWarning.set(message.payload);
                }
                // Handle knowledge extraction failure (Phase 4)
                else if (message.event === "knowledge_extraction_failed") {
                    console.error("Knowledge extraction failed:", message.payload);
                    extractionFailure.set(message.payload);
                }
                // The owner pressed Cancel while the model was working (knowledge_service.py
                // cancel_knowledge_extraction); nothing was proposed.
                else if (message.event === "knowledge_extraction_cancelled") {
                    extractionCancelled.set(message.payload);
                }
                // A peer refused a knowledge-extraction inference request and
                // extraction retried on the cold local alias instead — the
                // retry succeeded, but the refusal must not go silent
                // (knowledge_service.py, THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL).
                else if (message.event === "knowledge_extraction_fallback") {
                    console.warn("Knowledge extraction fell back after a peer refusal:", message.payload);
                    extractionFallback.set(message.payload);
                }
                // Phase 7: Handle personal context update (for status indicators)
                else if (message.event === "personal_context_updated") {
                    console.log("Personal context updated");
                    contextUpdated.set(message.payload);
                }
                // Phase 7: Handle peer context update (for status indicators)
                else if (message.event === "peer_context_updated") {
                    peerContextUpdated.set(message.payload);
                }
                // Knowledge integrity warnings (v0.19.2 - startup tamper/corruption detection)
                else if (message.event === "integrity_warnings") {
                    console.warn("Knowledge integrity issues detected:", message.payload);
                    integrityWarnings.set({ ...message.payload, dismissed: false });
                }
                // Handle get_personal_context response
                else if (message.command === "get_personal_context" && message.status === "OK") {
                    console.log("Personal context loaded:", message.payload?.status);
                    if (message.payload.status === "success") {
                        personalContext.set(message.payload.context);
                    }
                }
                // Handle list_providers response (legacy)
                else if (message.command === "list_providers" && message.status === "OK") {
                    console.log("Available providers loaded:", message.payload);
                    availableProviders.set(message.payload);
                }
                // Handle get_default_providers response
                else if (message.command === "get_default_providers" && message.status === "OK") {
                    console.log("Default providers loaded:", message.payload);
                    defaultProviders.set(message.payload);
                }
                // Handle get_providers_list response
                else if (message.command === "get_providers_list" && message.status === "OK") {
                    console.log("Providers list loaded:", message.payload);
                    providersList.set(message.payload.providers);
                    // Also update defaults in case they changed
                    defaultProviders.set({
                        default_provider: message.payload.default_provider,
                        vision_provider: message.payload.vision_provider
                    });
                }
                // Handle peer_providers_updated event
                else if (message.event === "peer_providers_updated") {
                    const nodeId = message.payload.node_id.slice(0, 16);
                    console.log(`✓ Received ${message.payload.providers.length} providers from ${nodeId}...`);
                    peerProviders.update(map => {
                        const newMap = new Map(map);
                        newMap.set(message.payload.node_id, message.payload.providers);
                        return newMap;
                    });
                }
                // Handle providers_updated event (when user edits their own providers)
                else if (message.event === "providers_updated") {
                    console.log("Providers configuration updated, reloading provider list");
                    sendCommand("get_providers_list");     // Reload full provider list
                    sendCommand("get_default_providers");  // Reload defaults
                    // Each agent row says which of its models this node no longer holds.
                    listAgents().then((r: any) => {
                        if (r?.status === 'success') agentsList.set(r.agents || []);
                    }).catch(() => { /* the next agents event refreshes it */ });
                }
                // Handle default_providers_updated event (v0.13.0+: voice/text/vision default changed)
                else if (message.event === "default_providers_updated") {
                    console.log("Default providers updated, reloading defaults");
                    sendCommand("get_default_providers");  // Reload defaults
                }
                // Handle firewall_rules_updated event
                // NOTE: This event is triggered when user saves firewall rules via FirewallEditor.
                // It allows UI components to reload data from privacy_rules.json without page refresh.
                // Example: AI scopes dropdown reloads when ai_scopes section is modified.
                // If you add more UI-reactive fields (compute settings, node groups, etc.),
                // update the corresponding store here (see pattern in store declarations above).
                else if (message.event === "firewall_rules_updated") {
                    console.log("Firewall rules updated, triggering AI scope and provider list reload");
                    firewallRulesUpdated.set(message.payload);
                    // Node groups decide a room's kind: re-read every held group's.
                    if (get(groupChats).size > 0) void loadGroups();
                    // A broadcast without `blocked_nodes` of its own does not say the list is empty.
                    if (blockedIdsFromRules(message.payload) === null) {
                        void loadBlockedNodes(sendCommand, true);
                    }
                    // Also reload provider list since allowed models may have changed
                    sendCommand("get_providers_list");
                    sendCommand("get_default_providers");
                }
                // Handle AI vision response (Phase 2)
                else if (message.event === "ai_response_with_image") {
                    console.log(
                        "AI vision response received:",
                        message.payload?.conversation_id,
                        `${message.payload?.response?.length ?? 0} chars`
                    );
                    // The answer of a turn command: it settles the command even when the
                    // socket that carried it closed and its reply can no longer come.
                    settleTurnCommand(message.payload?.conversation_id);
                    aiResponseWithImage.set(message.payload);
                }
                // File transfer event handlers (Week 1)
                else if (message.event === "file_transfer_offered") {
                    console.log("File transfer offer received:", message.payload);
                    fileTransferOffer.set(message.payload);
                    if (offerOpensDialog(message.payload)) {
                        // Waits for the person: a question, not a transfer. Its row
                        // comes with file_transfer_started, once it is accepted.
                        noteFileOffer(message.payload);
                    } else {
                        // Accepted by core on arrival (a group file, a requested one)
                        activeFileTransfers.update(map => {
                            const newMap = new Map(map);
                            newMap.set(message.payload.transfer_id, {
                                ...message.payload,
                                status: "transferring",
                                progress: 0
                            });
                            return newMap;
                        });
                    }
                }
                else if (message.event === "file_transfer_started") {
                    console.log("File transfer started:", message.payload);
                    // Taken without its own card's answer ("Always allow" on another one)
                    closeFileOffer(message.payload.transfer_id, 'accepted');
                    // A file the peer accepted from us, or one accepted here
                    activeFileTransfers.update(map => {
                        const newMap = new Map(map);
                        newMap.set(message.payload.transfer_id, {
                            ...message.payload,
                            status: "transferring",
                            progress: message.payload.progress_percent || 0  // Map progress_percent to progress for UI
                        });
                        return newMap;
                    });
                }
                else if (message.event === "file_transfer_progress") {
                    fileTransferProgress.set(message.payload);
                    // Update progress in active transfers
                    activeFileTransfers.update(map => {
                        const newMap = new Map(map);
                        const transfer = newMap.get(message.payload.transfer_id);
                        if (transfer) {
                            newMap.set(message.payload.transfer_id, {
                                ...transfer,
                                ...message.payload,
                                peer_disconnected: message.payload.peer_disconnected === true,  // the next chunk clears it
                                progress: message.payload.progress_percent  // Map progress_percent to progress for UI
                            });
                        }
                        return newMap;
                    });
                }
                else if (message.event === "file_transfer_complete") {
                    console.log("File transfer completed:", message.payload);
                    fileTransferComplete.set(message.payload);
                    // Remove from active transfers after a delay
                    setTimeout(() => {
                        activeFileTransfers.update(map => {
                            const newMap = new Map(map);
                            newMap.delete(message.payload.transfer_id);
                            return newMap;
                        });
                    }, 3000);
                }
                else if (message.event === "file_request_status") {
                    // A "Request file" request: requesting, receiving, received, not_held, ...
                    attachmentRequests.update(map => applyRequestStatus(map, message.payload));
                    fileRequestStatus.set(message.payload);
                }
                else if (message.event === "attachment_status") {
                    attachmentStatus.set(message.payload);
                }
                else if (message.event === "file_transfer_cancelled") {
                    console.log("File transfer cancelled:", message.payload);
                    closeFileOffer(message.payload.transfer_id, message.payload.reason);
                    fileTransferCancelled.set(message.payload);
                    // Remove from active transfers
                    activeFileTransfers.update(map => {
                        const newMap = new Map(map);
                        newMap.delete(message.payload.transfer_id);
                        return newMap;
                    });
                }
                else if (message.event === "image_offer_received") {
                    console.log("Image offer received:", message.payload);

                    // Backend auto-accepts images (v0.13.0+) - no dialog needed
                    // Just add to active transfers for progress tracking
                    activeFileTransfers.update(map => {
                        const newMap = new Map(map);
                        newMap.set(message.payload.transfer_id, {
                            ...message.payload,
                            status: "downloading",
                            progress: 0,
                            auto_accepted: true
                        });
                        return newMap;
                    });

                    console.log(`Auto-downloading image from ${message.payload.sender_name}: ${message.payload.filename}`);
                }
                else if (message.event === "voice_offer_received") {
                    console.log("Voice offer received:", message.payload);

                    // Backend auto-accepts voice messages (v0.13.0+) - no dialog needed
                    // Just add to active transfers for progress tracking
                    activeFileTransfers.update(map => {
                        const newMap = new Map(map);
                        newMap.set(message.payload.transfer_id, {
                            ...message.payload,
                            status: "downloading",
                            progress: 0,
                            auto_accepted: true
                        });
                        return newMap;
                    });

                    console.log(`Auto-downloading voice message from ${message.payload.sender_name}: ${message.payload.filename} (${message.payload.duration_seconds}s)`);
                }
                // Voice transcription events (v0.13.2+ auto-transcription)
                else if (message.event === "voice_transcription_received") {
                    console.log(
                        "Voice transcription received:",
                        message.payload?.conversation_id,
                        message.payload?.transfer_id,
                        `${message.payload?.text?.length ?? 0} chars`
                    );
                    voiceTranscriptionReceived.set(message.payload);
                }
                else if (message.event === "voice_transcription_complete") {
                    console.log(
                        "Voice transcription complete:",
                        message.payload?.conversation_id,
                        message.payload?.transfer_id,
                        `${message.payload?.text?.length ?? 0} chars`
                    );
                    voiceTranscriptionComplete.set(message.payload);
                }
                else if (message.event === "voice_transcription_config_updated") {
                    console.log("Voice transcription config updated:", message.payload);
                    voiceTranscriptionConfig.set(message.payload);
                }
                // Telegram bot integration events (v0.14.0+)
                else if (message.event === "telegram_connected") {
                    console.log("Telegram bot connected");
                    telegramConnected.set(true);
                    telegramEnabled.set(true);
                    // Clear any previous errors on successful connection
                    telegramError.set(null);
                }
                else if (message.event === "telegram_disconnected") {
                    console.log("Telegram bot disconnected");
                    telegramConnected.set(false);
                }
                else if (message.event === "telegram_error") {
                    console.error("Telegram bot error:", message.payload);
                    const { title, message: errorMsg, timestamp } = message.payload;
                    telegramError.set({ title, message: errorMsg, timestamp });

                    // Show error toast using Tauri or fallback
                    if (import.meta.env.VITE_TAURI) {
                        const { invoke } = await import('@tauri-apps/api/core');
                        try {
                            await invoke('show_error', {
                                title: `Telegram: ${title}`,
                                message: errorMsg
                            });
                        } catch (err) {
                            console.error('Failed to show error toast:', err);
                        }
                    } else {
                        // Fallback for browser dev mode
                        console.error(`Telegram Error - ${title}: ${errorMsg}`);
                    }
                }
                else if (message.event === "telegram_message_received") {
                    console.log(
                        "Telegram message received:",
                        message.payload?.conversation_id,
                        message.payload?.telegram_chat_id,
                        `${message.payload?.text?.length ?? 0} chars`
                    );
                    const { conversation_id, telegram_chat_id, sender_name, text, timestamp } = message.payload;

                    // Track unread messages (v0.15.0) - only if this chat is not active
                    if (conversation_id && typeof window !== 'undefined') {
                        if (conversation_id !== activeChat) {
                            const currentCounts = get(unreadMessageCounts);
                            const currentCount = currentCounts.get(conversation_id) || 0;
                            currentCounts.set(conversation_id, currentCount + 1);
                            unreadMessageCounts.set(new Map(currentCounts));
                        }
                    }

                    // Store the mapping: conversation_id -> telegram_chat_id
                    const currentLinkedChats = get(telegramLinkedChats);
                    if (!currentLinkedChats.has(conversation_id)) {
                        telegramLinkedChats.set(new Map(currentLinkedChats).set(conversation_id, telegram_chat_id));
                        console.log(`[Telegram] Stored linked chat: ${conversation_id} -> ${telegram_chat_id}`);
                    }

                    // Add to conversation messages
                    const currentMessages = get(telegramMessages).get(conversation_id) || [];
                    telegramMessages.set(new Map(get(telegramMessages)).set(conversation_id, [
                        ...currentMessages,
                        {
                            id: `telegram-${Date.now()}`,
                            sender: `telegram-${telegram_chat_id}`,
                            senderName: sender_name,
                            text: text,
                            timestamp: Date.now(),
                            source: 'telegram'
                        }
                    ]));

                    // Trigger event for UI
                    telegramMessageReceived.set(message.payload);
                }
                else if (message.event === "telegram_voice_received") {
                    console.log(
                        "Telegram voice received:",
                        message.payload?.conversation_id,
                        message.payload?.filename
                    );

                    // Track unread messages (v0.15.0)
                    const conversationId = message.payload.conversation_id;
                    if (conversationId && typeof window !== 'undefined') {
                        if (conversationId !== activeChat) {
                            const currentCounts = get(unreadMessageCounts);
                            const currentCount = currentCounts.get(conversationId) || 0;
                            currentCounts.set(conversationId, currentCount + 1);
                            unreadMessageCounts.set(new Map(currentCounts));
                        }
                    }

                    telegramVoiceReceived.set(message.payload);
                }
                else if (message.event === "telegram_image_received") {
                    console.log(
                        "Telegram image received:",
                        message.payload?.conversation_id,
                        message.payload?.filename,
                        `caption_len=${message.payload?.caption?.length ?? 0}`
                    );
                    const { conversation_id, telegram_chat_id, sender_name, filename, caption } = message.payload;

                    // Track unread messages (v0.15.0)
                    if (conversation_id && typeof window !== 'undefined') {
                        if (conversation_id !== activeChat) {
                            const currentCounts = get(unreadMessageCounts);
                            const currentCount = currentCounts.get(conversation_id) || 0;
                            currentCounts.set(conversation_id, currentCount + 1);
                            unreadMessageCounts.set(new Map(currentCounts));
                        }
                    }

                    // Add to telegram messages store
                    const currentMessages = get(telegramMessages).get(conversation_id) || [];
                    telegramMessages.set(new Map(get(telegramMessages)).set(conversation_id, [
                        ...currentMessages,
                        {
                            id: `telegram-${Date.now()}`,
                            sender: `telegram-${telegram_chat_id}`,
                            senderName: sender_name,
                            text: caption || "Image",
                            timestamp: Date.now(),
                            attachments: [{
                                type: 'image',
                                filename: filename,
                                file_path: message.payload.file_path
                            }]
                        }
                    ]));

                    // Set telegramImageReceived store for +page.svelte to update chatHistories
                    telegramImageReceived.set(message.payload);
                }
                else if (message.event === "telegram_file_received") {
                    console.log(
                        "Telegram file received:",
                        message.payload?.conversation_id,
                        message.payload?.filename,
                        `caption_len=${message.payload?.caption?.length ?? 0}`
                    );
                    const { conversation_id, telegram_chat_id, sender_name, filename, caption } = message.payload;

                    // Track unread messages (v0.15.0)
                    if (conversation_id && typeof window !== 'undefined') {
                        if (conversation_id !== activeChat) {
                            const currentCounts = get(unreadMessageCounts);
                            const currentCount = currentCounts.get(conversation_id) || 0;
                            currentCounts.set(conversation_id, currentCount + 1);
                            unreadMessageCounts.set(new Map(currentCounts));
                        }
                    }

                    // Add to telegram messages store
                    const currentMessages = get(telegramMessages).get(conversation_id) || [];
                    telegramMessages.set(new Map(get(telegramMessages)).set(conversation_id, [
                        ...currentMessages,
                        {
                            id: `telegram-${Date.now()}`,
                            sender: `telegram-${telegram_chat_id}`,
                            senderName: sender_name,
                            text: caption || filename,
                            timestamp: Date.now(),
                            attachments: [{
                                type: 'file',
                                filename: filename,
                                file_path: message.payload.file_path,
                                mime_type: message.payload.mime_type,
                                size_bytes: message.payload.size_bytes
                            }]
                        }
                    ]));

                    // Set telegramFileReceived store for +page.svelte to update chatHistories
                    telegramFileReceived.set(message.payload);
                }
                // A notice, not an error: the page shows it as a toast, nothing blocks.
                else if (message.event === "notice_toast") {
                    noticeToast.set(message.payload);
                }
                else if (message.event === "comfyui_job_failed") {
                    enqueueComfyUIJobFailed(message.payload);
                }
                // Error toast notifications (v0.14.1+ - VRAM OOM warnings, etc.)
                else if (message.event === "error_toast") {
                    console.log("Error toast:", message.payload);
                    const { title, message: toastMessage, duration } = message.payload;

                    // Show alert for now - can be replaced with proper toast UI component later
                    if (typeof window !== 'undefined') {
                        alert(`${title}\n\n${toastMessage}`);
                    }

                    // Also log to console for debugging
                    console.error(`[ERROR TOAST] ${title}: ${toastMessage}`);
                }

                // Music jobs and the acestep.cpp engine (music/commands.py): the Create
                // panel's live state; it polls get_music_job when these go quiet.
                else if (message.event === "music_job_updated" || message.event === "music_engine_status") {
                    const { noteMusicEvent } = await import("$lib/services/musicJobs");
                    noteMusicEvent(message.event, message.payload);
                }
                // An MP3 export finished (music/export.py): the "mp3" chips are read again.
                else if (message.event === "music_export_done") {
                    const { noteMusicExportDone } = await import("$lib/services/musicExports");
                    noteMusicExportDone(message.payload);
                }
                // What the library lists changed (scan, hide, delete, take kept, export, ...):
                // the open window re-reads once; nothing polls (music/library.py notify_changed).
                else if (message.event === "music_library_changed") {
                    const { noteMusicLibraryChanged } = await import("$lib/services/music");
                    noteMusicLibraryChanged(message.payload);
                    const { noteMusicExportsChanged } = await import("$lib/services/musicExports");
                    noteMusicExportsChanged(message.payload);
                }
                // Another window changed a track's comments (music/comments.py).
                else if (message.event === "music_comments_updated") {
                    const { noteCommentsUpdated } = await import("$lib/services/musicComments");
                    noteCommentsUpdated(message.payload);
                }
                else if (message.event === "schedule_approval_request") {
                    console.log("Schedule approval request:", message.payload?.request_id, message.payload?.agent_id, message.payload?.task_type);
                    const { noteScheduleApproval } = await import("$lib/services/scheduleApproval");
                    noteScheduleApproval(message.payload);
                }
                // Answered on the other surface, or expired. Telegram can now
                // answer the same request, so whichever surface did not has to
                // stop offering a button that resolves to nothing.
                else if (message.event === "schedule_approval_resolved") {
                    const { resolution, outcome, request_id } = message.payload ?? {};
                    console.log(`Schedule approval ${resolution}: ${request_id} — ${outcome ?? ""}`);
                    const { dropScheduleApproval } = await import("$lib/services/scheduleApproval");
                    dropScheduleApproval(request_id);
                }
                // Shell approval events (ADR-030 v2)
                else if (message.event === "shell_approval_request") {
                    console.log("Shell approval request:", message.payload?.request_id, message.payload?.agent_id);
                    const { pendingShellApprovals } = await import("$lib/services/shellApproval");
                    pendingShellApprovals.update((list: any[]) => [...list, message.payload]);
                }
                else if (message.event === "shell_execution_result") {
                    console.log("Shell execution result:", message.payload?.request_id, message.payload?.exit_code);
                    const { pendingShellApprovals, shellExecutionResults } = await import("$lib/services/shellApproval");
                    pendingShellApprovals.update((list: any[]) =>
                        list.filter((r: any) => r.request_id !== message.payload.request_id)
                    );
                    shellExecutionResults.update((list: any[]) => [...list, message.payload]);
                }
                // The truthful one. Its predecessor below says «expired» for
                // every closure — approved, rejected and timed out alike — so
                // ui.log, the only surface a person opens, was wrong about 30
                // of 35 events on 2026-08-25, always in the direction that
                // makes the approval gate look like a wall. Log from here.
                else if (message.event === "shell_approval_resolved") {
                    const { resolution, outcome, request_id, resolved_via } = message.payload ?? {};
                    console.log(`Shell approval ${resolution}: ${request_id} — ${outcome ?? ""}${resolved_via ? ` [${resolved_via}]` : ""}`);
                    const { pendingShellApprovals } = await import("$lib/services/shellApproval");
                    pendingShellApprovals.update((list: any[]) =>
                        list.filter((r: any) => r.request_id !== message.payload.request_id)
                    );
                }
                // Kept so a backend older than shell_approval_resolved still
                // withdraws the card. It makes no claim about the outcome, so
                // it no longer writes one into the log — the line it used to
                // write is what sent an hour of reading in the wrong
                // direction. Delete once no shipped backend sends it alone.
                else if (message.event === "shell_approval_expired") {
                    const { pendingShellApprovals } = await import("$lib/services/shellApproval");
                    pendingShellApprovals.update((list: any[]) =>
                        list.filter((r: any) => r.request_id !== message.payload.request_id)
                    );
                }

                // Whisper model loading events (v0.13.3+ model pre-loading)
                else if (message.event === "whisper_model_loading_started") {
                    console.log("Whisper model loading started:", message.payload);
                    whisperModelLoadingStarted.set(message.payload);
                }
                else if (message.event === "whisper_model_loaded") {
                    console.log("Whisper model loaded successfully:", message.payload);
                    whisperModelLoaded.set(message.payload);
                }
                else if (message.event === "whisper_model_loading_failed") {
                    console.error("Whisper model loading failed:", message.payload);
                    whisperModelLoadingFailed.set(message.payload);
                }
                else if (message.event === "whisper_model_unloaded") {
                    console.log("Whisper model unloaded:", message.payload);
                    whisperModelLoaded.set(null);
                    whisperModelUnloaded.set(message.payload);
                    // Optional: Show toast notification about VRAM freed
                    // console.log(`💾 Voice transcription model unloaded (~${message.payload.vram_freed_gb}GB VRAM freed)`);
                }
                // Generic model download consent flow (2026-09-24) — replaces the
                // old whisper_model_download_* events; covers Whisper, bge-m3, etc.
                else if (message.event === "model_download_required") {
                    console.log("Model download required:", message.payload);
                    modelDownloadRequired.set(message.payload);
                }
                else if (message.event === "model_download_started") {
                    console.log("Model download started:", message.payload);
                    modelDownloadStarted.set(message.payload);
                }
                else if (message.event === "model_download_completed") {
                    console.log("Model download completed:", message.payload);
                    modelDownloadCompleted.set(message.payload);
                    // A music engine's model files: the Create panel reads its engines again.
                    if (isMusicModelDownload(message.payload?.model_name)) {
                        const { noteMusicModelFilesInstalled } = await import("$lib/services/musicJobs");
                        noteMusicModelFilesInstalled();
                    }
                }
                else if (message.event === "model_download_progress") {
                    modelDownloadProgress.set(message.payload);
                }
                else if (message.event === "model_download_failed") {
                    // A cancel the person asked for is no error.
                    if (message.payload?.cancelled) console.info("Model download cancelled:", message.payload);
                    else console.error("Model download failed:", message.payload);
                    modelDownloadFailed.set(message.payload);
                }
                // Agent Telegram linking events (v0.15.0+)
                else if (message.event === "agent_telegram_linked") {
                    console.log("Agent linked to Telegram:", message.payload);
                    agentTelegramLinked.set(message.payload);
                }
                else if (message.event === "agent_telegram_unlinked") {
                    console.log("Agent unlinked from Telegram:", message.payload);
                    agentTelegramUnlinked.set(message.payload);
                }
                else if (message.event === "agent_history_updated") {
                    // Telegram bridge sent a message in unified_conversation mode — silently refresh chat
                    agentHistoryUpdated.set(message.payload);
                }
                // DPC Agent progress events (v0.15.0+ - real-time agent progress in chat)
                else if (message.event === "agent_progress" && isStopNote(message.payload)) {
                    // A status line about a Stop (payload.stop_note): drawn as a line of its
                    // own. It must not reach agentProgress, whose last event names the tool
                    // that is still running.
                    agentStopNotes.update((m) => addStopNote(m, message.payload));
                    onAgentActivity(message.payload?.agent_id || undefined, message.payload?.conversation_id || undefined);
                }
                else if (message.event === "agent_progress") {
                    // Progress update from agent during tool execution
                    // payload: {conversation_id, message, round, tool_name, ts}
                    console.log("[AgentProgress]", message.payload?.tool_name || "thinking", `round ${message.payload?.round || "?"}`);
                    agentProgress.set(message.payload);
                    // Authoritative snapshot: when the backend sends the full tool_calls list
                    // (on tool completion), store it per-conversation so the UI renders the
                    // whole run directly — no lost results, survives chat switches.
                    const _cid = message.payload?.conversation_id;
                    const _snap = message.payload?.tool_calls;
                    if (_cid && Array.isArray(_snap)) {
                        agentLiveTools.update((m) => ({ ...m, [_cid]: _snap }));
                    }
                    const _aid = message.payload?.agent_id;
                    if (_cid && _aid) {
                        agentLiveAgentIds.update((m) => (m[_cid] === _aid ? m : { ...m, [_cid]: _aid }));
                    }
                    onAgentActivity(_aid || undefined, _cid || undefined);
                }
                else if (message.event === "agent_turn_updated") {
                    // Full snapshot {agent_id, turn, waiting, ts}; turn null = idle.
                    onAgentTurnUpdated(message.payload);
                }
                else if (message.event === "card_lease_updated") {
                    // The GPU card's queue: who holds it, who waits, the last grants (card_lease.queue_snapshot).
                    onCardLeaseUpdated(message.payload);
                }
                else if (message.event === "agent_progress_clear") {
                    // Signal to clear progress display (task completed/failed)
                    console.log("[AgentProgress] Clear for conversation:", message.payload?.conversation_id);
                    agentProgressClear.set(message.payload);
                    const _cid = message.payload?.conversation_id;
                    if (_cid) {
                        agentStopNotes.update((m) => clearStopNotes(m, _cid));
                        agentLiveTools.update((m) => { const n = { ...m }; delete n[_cid]; return n; });
                        agentLiveAgentIds.update((m) => { const n = { ...m }; delete n[_cid]; return n; });
                        if (_cid !== activeChat && !_cid.startsWith('group-')) {
                            unreadMessageCounts.update((m) => { const n = new Map(m); n.set(_cid, (m.get(_cid) ?? 0) + 1); return n; });
                        }
                    }
                }
                else if (message.event === "agent_text_chunk") {
                    // Streaming text chunk from agent LLM response
                    // payload: {conversation_id, chunk, ts}
                    agentTextChunk.set(message.payload);
                    if (message.payload?.conversation_id) onAgentActivity(undefined, message.payload.conversation_id);
                }
                else if (message.event === "agent_chat_message") {
                    // CC response injected into agent chat
                    // payload: {conversation_id, message_id, role, content, sender_name, timestamp}
                    console.log("[AgentChatMessage] CC response in", message.payload?.conversation_id);
                    agentChatMessage.set(message.payload);
                    const _ccCid = message.payload?.conversation_id;
                    if (_ccCid && _ccCid !== activeChat) {
                        unreadMessageCounts.update((m) => { const n = new Map(m); n.set(_ccCid, (m.get(_ccCid) ?? 0) + 1); return n; });
                    }
                }
                else if (message.event === "user_message_confirmed") {
                    userMessageConfirmed.set(message.payload);
                }
                // Group chat events (v0.19.0)
                else if (message.event === "group_text_received") {
                    groupTextReceived.set(message.payload);

                    // Track unread messages for group (a blocked node's messages do not count)
                    const groupId = message.payload.group_id;
                    if (groupId && typeof window !== 'undefined' && groupId !== activeChat
                        && !isFromBlockedNode(message.payload)) {
                        const currentCounts = get(unreadMessageCounts);
                        const currentCount = currentCounts.get(groupId) || 0;
                        currentCounts.set(groupId, currentCount + 1);
                        unreadMessageCounts.set(new Map(currentCounts));
                    }
                }
                else if (message.event === "group_file_received") {
                    groupFileReceived.set(message.payload);

                    // Track unread messages for group (a blocked node's messages do not count)
                    const groupId = message.payload.group_id;
                    if (groupId && typeof window !== 'undefined' && groupId !== activeChat
                        && !isFromBlockedNode(message.payload)) {
                        const currentCounts = get(unreadMessageCounts);
                        const currentCount = currentCounts.get(groupId) || 0;
                        currentCounts.set(groupId, currentCount + 1);
                        unreadMessageCounts.set(new Map(currentCounts));
                    }
                }
                else if (message.event === "group_invite_received") {
                    console.log("Group invite received:", message.payload?.group_id);
                    groupInviteReceived.set(message.payload);

                    // Auto-add to groupChats store (can be refined with accept/decline later)
                    groupChats.update(map => mergeGroupEvent(map, message.payload));
                    // A new room has a new kind (ADR-049); the invite may not carry it.
                    if (message.payload?.group_id && !('kind' in message.payload)) {
                        void refreshGroupKind(message.payload.group_id);
                    }
                }
                else if (message.event === "group_updated") {
                    console.log("Group updated:", message.payload?.group_id);
                    groupUpdated.set(message.payload);

                    // Update groupChats store; a partial event about a group not held
                    // adds nothing, so the whole group is asked for instead.
                    groupChats.update(map => mergeGroupEvent(map, message.payload));
                    if (!get(groupChats).has(message.payload.group_id)) void loadGroups();
                    // A roster change can change the chat's kind (ADR-049 Decision 8): an
                    // event that does not carry it asks for it.
                    else if (!('kind' in (message.payload || {}))) void refreshGroupKind(message.payload.group_id);
                }
                else if (message.event === "group_member_left") {
                    console.log("Group member left:", message.payload);
                    groupMemberLeft.set(message.payload);

                    // Update members in groupChats store
                    groupChats.update(map => mergeGroupEvent(map, {
                        group_id: message.payload.group_id,
                        members: message.payload.remaining_members,
                        version: message.payload.version,
                    }));
                    // A node leaving can change the kind (ADR-049 Decision 8).
                    if (message.payload?.group_id) void refreshGroupKind(message.payload.group_id);
                }
                else if (message.event === "group_deleted") {
                    console.log("Group deleted:", message.payload);
                    groupDeleted.set(message.payload);

                    // Remove from groupChats store
                    groupChats.update(map => {
                        const newMap = new Map(map);
                        newMap.delete(message.payload.group_id);
                        return newMap;
                    });
                }
                else if (message.event === "group_history_synced") {
                    console.log("Group history synced:", message.payload?.group_id, `${message.payload?.messages?.length ?? 0} msgs`);
                    groupHistorySynced.set(message.payload);
                }
                else if (message.event === "group_access_denied") {
                    console.warn("Group access refused by peer:", message.payload);
                    groupAccessDenied.set(message.payload);
                }
                else if (message.event === "group_message_deleted") {
                    // Backend removed a message from group history (e.g. stale morning
                    // brief replaced on Sleep). +page.svelte removes from chatHistories.
                    groupMessageDeleted.set(message.payload);
                }
                else if (message.event === "group_record_rejected") {
                    // A record this node refused for a wrong signature (DPC #111): kept
                    // by the backend in its own store, never in the history. It is not a
                    // message — no unread count, nothing sent back — only a row in the
                    // rejectedRecords store, upserted by its stable key.
                    if (message.payload?.conversation_id && message.payload?.key) {
                        upsertRejectedRecord(message.payload);
                    }
                }
                else if (message.event === "file_preparation_progress") {
                    // Reset timeout on progress (keepalive mechanism for large file hash computation)
                    for (const [cmdId, cmd] of pendingCommands.entries()) {
                        if (cmd.resetTimeout) {
                            cmd.resetTimeout();
                        }
                    }

                    // Update store for UI progress indicator (chat-scoped + legacy)
                    filePreparationProgress.set(message.payload);
                    recordFilePreparationEvent('progress', message.payload, activeChat);
                    console.log(`File prep: ${message.payload.filename} - ${message.payload.phase} ${message.payload.percent}%`);
                }
                else if (message.event === "file_preparation_started") {
                    filePreparationStarted.set(message.payload);
                    recordFilePreparationEvent('started', message.payload, activeChat);
                    console.log(`File preparation started: ${message.payload.filename} (${message.payload.size_mb} MB)`);
                }
                else if (message.event === "file_preparation_completed") {
                    filePreparationCompleted.set(message.payload);
                    recordFilePreparationEvent('completed', message.payload, activeChat);
                    console.log(`File preparation completed: ${message.payload.filename} (hash: ${message.payload.hash?.substring(0, 16)}...)`);
                }
                else if (message.event === "history_restored") {
                    // Chat history restored from peer (v0.11.2)
                    historyRestored.set(message.payload);
                    console.log(`Chat history restored: ${message.payload.message_count} messages from ${message.payload.conversation_id}`);
                }
                // DPC Agent events (v0.19.0+ - per-agent isolation)
                else if (message.event === "agent_created") {
                    console.log("Agent created:", message.payload);
                    agentCreated.set(message.payload);
                    // Refresh agents list
                    listAgents().then(result => {
                        if (result.status === 'success') {
                            agentsList.set(result.agents || []);
                        }
                    });
                }
                else if (message.event === "agent_updated") {
                    console.log("Agent updated:", message.payload);
                    agentUpdated.set(message.payload);
                    // Refresh agents list
                    listAgents().then(result => {
                        if (result.status === 'success') {
                            agentsList.set(result.agents || []);
                        }
                    });
                }
                else if (message.event === "agent_deleted") {
                    console.log("Agent deleted:", message.payload);
                    agentDeleted.set(message.payload);
                    // Refresh agents list
                    listAgents().then(result => {
                        if (result.status === 'success') {
                            agentsList.set(result.agents || []);
                        }
                    });
                }
                else if (message.event === "sleep_state_changed") {
                    console.log("[Sleep]", message.payload?.status, message.payload?.agent_id);
                    sleepStateChanged.set(message.payload);
                    const aid = message.payload?.agent_id;
                    const originChatId = message.payload?.group_id || aid;
                    if (aid) {
                        let aName = aid;
                        agentsList.subscribe(list => { const a = list?.find((x: any) => x.agent_id === aid); if (a?.name) aName = a.name; })();
                        const key = sleepStateKey(aid, originChatId);
                        sleepAgentStates.update(m => {
                            const nm = new Map(m);
                            if (message.payload?.status === "awake") {
                                nm.delete(key);
                            } else {
                                nm.set(key, { agent_id: aid, agent_name: aName, origin_chat_id: originChatId, status: message.payload?.status, current: 0, total: 0, phase: '' });
                            }
                            return nm;
                        });
                    }
                    if (message.payload?.status === "awake") {
                        sleepProgress.set(null);
                    }
                }
                else if (message.event === "sleep_progress") {
                    sleepProgress.set(message.payload);
                    const aid = message.payload?.agent_id;
                    const originChatId = message.payload?.group_id || aid;
                    if (aid) {
                        const key = sleepStateKey(aid, originChatId);
                        sleepAgentStates.update(m => {
                            const nm = new Map(m);
                            const existing = nm.get(key);
                            nm.set(key, { ...existing, agent_id: aid, agent_name: existing?.agent_name || aid, origin_chat_id: originChatId, status: 'sleeping', current: message.payload?.current ?? 0, total: message.payload?.total ?? 0, phase: message.payload?.phase ?? '' });
                            return nm;
                        });
                    }
                }
            } catch (error) {
                console.error("Error parsing message:", error);
            }
        });

        socket.addEventListener('error', (error) => {
            clearLogSender();
            console.error("WebSocket error:", error);
            connectionStatus.set('error');
        });

        socket.addEventListener('close', (event) => {
            clearLogSender();
            console.log("WebSocket closed:", event.code, event.reason);
            nodeStatus.set(null);
            // No backend, no closing notice: drop the rows rather than leave
            // them claiming waits that no longer exist.
            providerRetries.set(new Map());
            filePreparationByChat.set(new Map());
            rejectPendingOnSocketClose(pendingCommands, event.code, event.reason);
            socket = null;

            // Code 1008 = policy violation. The backend uses this exclusively for
            // local API auth failures (missing/invalid token, timeout).
            //
            // Giving up here was right for the case it was written for — the same
            // token will keep being rejected — and wrong for the one that happens:
            // the backend rewrites ~/.dpc/.ws_token on every start, and this
            // client reads the file *before* opening the socket, so a restart in
            // that window sends a token that was current when it was read and
            // stale by the time it arrived. Measured 2026-08-23: token written at
            // 16:14:10,388, rejected at 16:14:10,814, and the UI then sat in
            // 'error' with no groups and no history. So: read the file again, and
            // retry only if it now holds something different — if it does not,
            // the original reasoning stands and we stop.
            if (event.code === 1008) {
                console.error(`❌ Local API auth rejected: ${event.reason}`);
                if (authRetries < MAX_AUTH_RETRIES) {
                    import('@tauri-apps/api/core').then(({ invoke }) =>
                        invoke<string>('get_ws_token')
                    ).then((fresh) => {
                        if (fresh && fresh !== authToken) {
                            authRetries++;
                            console.log(`[auth] token on disk changed since we read it — reconnecting (${authRetries}/${MAX_AUTH_RETRIES})`);
                            connectionStatus.set('disconnected');
                            reconnectAttempts = 0;
                            reconnectTimeout = setTimeout(() => connectToCoreService(), 200);
                        } else {
                            console.error('[auth] token on disk is the one we sent — not retrying');
                            connectionStatus.set('error');
                            reconnectAttempts = MAX_RECONNECT_ATTEMPTS;
                        }
                    }).catch((e) => {
                        console.error('[auth] could not re-read the token:', e);
                        connectionStatus.set('error');
                        reconnectAttempts = MAX_RECONNECT_ATTEMPTS;
                    });
                    return;
                }
                connectionStatus.set('error');
                reconnectAttempts = MAX_RECONNECT_ATTEMPTS;
                return;
            }

            // Reconnect unless manually disconnected (disconnectFromCoreService sets reconnectAttempts = MAX)
            if (reconnectAttempts < MAX_RECONNECT_ATTEMPTS) {
                connectionStatus.set('disconnected');
                reconnectAttempts++;
                const delay = Math.min(RECONNECT_DELAY * Math.pow(2, reconnectAttempts - 1), 30000);
                console.log(`Reconnecting in ${delay}ms... (attempt ${reconnectAttempts}/${MAX_RECONNECT_ATTEMPTS})`);
                reconnectTimeout = setTimeout(() => connectToCoreService(), delay);
            } else {
                connectionStatus.set('error');
            }
        });

    } catch (error) {
        console.error("Failed to create WebSocket:", error);
        connectionStatus.set('error');
    }
}

export function disconnectFromCoreService() {
    console.log("Disconnecting from Core Service...");
    
    if (reconnectTimeout) {
        clearTimeout(reconnectTimeout);
        reconnectTimeout = null;
    }

    if (pollingInterval) {
        clearInterval(pollingInterval);
        pollingInterval = null;
    }
    
    reconnectAttempts = MAX_RECONNECT_ATTEMPTS;
    
    if (socket) {
        socket.close(1000, "Manual disconnect");
        socket = null;
    }
    
    connectionStatus.set('disconnected');
    nodeStatus.set(null);
    // Same reason as in the close handler: no backend, no closing notice.
    providerRetries.set(new Map());
    filePreparationByChat.set(new Map());
    rejectPendingOnSocketClose(pendingCommands, 1000, 'Manual disconnect', true);
}

export function resetReconnection() {
    reconnectAttempts = 0;
    if (reconnectTimeout) {
        clearTimeout(reconnectTimeout);
        reconnectTimeout = null;
    }
}


export function sendCommand(
    command: string,
    payload: any = {},
    commandId?: string,
    timeoutOverrideMs?: number,
): Promise<any> | boolean {
    if (!socket || socket.readyState !== WebSocket.OPEN) {
        console.error(`Cannot send command '${command}': WebSocket not connected`);
        return false;
    }

    try {
        const id = commandId || crypto.randomUUID();
        const message = {
            id,
            command,
            payload
        };

        // Default = Promise. The backend's local_api dispatcher ALWAYS
        // sends a {status, payload} response after handler completes
        // (local_api.py:328-330), so any command we send is awaitable.
        // The previous design used an `expectsResponse` allowlist with
        // default = boolean — but missing entries silently failed when
        // callers `await`-ed them (the await resolved to `true`, not the
        // backend response, and callers fell into their error branch).
        //
        // Inverted to fail-safe: forgetting to register a new command
        // means the caller correctly gets a Promise. The only commands
        // that opt out are true fire-and-forget logging signals that
        // a caller would never await. Keep this list minimal — when in
        // doubt, leave the command off so it defaults to Promise.
        //
        // Tradeoff accepted: if a caller does NOT `await` a Promise-
        // returning command, the returned Promise is dropped without
        // a handler. The browser may log an unhandled rejection if the
        // command times out (60s) — visible noise rather than silent
        // failure, which matches our preferred debugging stance.
        //
        // Origin: Mike S141 / Bug A — `web_auth_*` commands were missing
        // from the old allowlist and the UI displayed "failed to add /
        // load domains" even though backend was returning success.
        const fireAndForgetCommands = new Set<string>([
            'ui_log',  // logging beacon — no semantic response, drop the await
            // Agent loop response is routed via event stream ($coreMessages →
            // MessageRouterPanel) rather than the pending-command promise.
            // ChatPanel calls sendCommand without await, so the unawaited
            // promise rejected at 60s when popup_fallback waits for user
            // (up to 5min), surfacing as `Uncaught (in promise) Error:
            // Command 'execute_ai_query' timed out` in DevTools.
            'execute_ai_query',
            // Runs in the backend thread pool; progress/completion arrive via
            // model_download_started/completed/failed events, not the await.
            // download_whisper_model is the old alias, kept for an older UI
            // build (see service.py); harmless to keep listed alongside it.
            'download_whisper_model',
            'download_model',
        ]);
        const expectsResponse = !fireAndForgetCommands.has(command);

        if (expectsResponse && isTurnCommand(command, payload)) {
            // An agent turn has no fixed length: no timeout from the send, only from the
            // last look that saw a turn in the chat. No resetTimeout either, so another
            // command's keepalive (file_preparation_progress) never touches this one.
            return new Promise((resolve, reject) => {
                const conversationId: string = payload.conversation_id;
                let watch: TurnCommandWatch = { sentAt: Date.now(), lastTurnSeenAt: null };
                const timer = setInterval(() => {
                    const now = Date.now();
                    watch = noteTurnCommandLook(watch, chatHasTurnOrWaits(get(agentTurns), conversationId), now);
                    const why = turnCommandTimedOut(watch, now);
                    if (why && pendingCommands.has(id)) {
                        pendingCommands.delete(id);
                        clearInterval(timer);
                        reject(new Error(`Command '${command}' got no answer: ${why}`));
                    }
                }, TURN_COMMAND_CHECK_MS);
                pendingCommands.set(id, {
                    resolve: (value) => { clearInterval(timer); resolve(value); },
                    reject: (reason) => { clearInterval(timer); reject(reason); },
                    turnConversationId: conversationId,
                });
                socket!.send(JSON.stringify(message));
            });
        }

        if (expectsResponse) {
            return new Promise((resolve, reject) => {
                // Calculate dynamic timeout for file operations and connections
                let timeout = 60000;  // Default: 60s (increased from 25s in v0.20.0 for slow systems)

                if (command === 'connect_to_peer' || command === 'connect_via_dht') {
                    // Connection timeout: 60s (includes pre-flight check + TLS handshake + HELLO)
                    timeout = 60000;
                } else if (command === 'ai_assisted_instruction_creation_remote') {
                    // AI instruction creation timeout: 60s (remote LLM processing can take time)
                    timeout = 60000;
                } else if (command === 'end_conversation_session') {
                    // 300s: knowledge extraction + consensus exceeds the 60s default on groups
                    // (Mike's call, 2026-11-15; was 180s)
                    timeout = 300000;
                } else if (command === 'transcribe_audio') {
                    timeout = TRANSCRIBE_QUEUE_WAIT_MS + TRANSCRIBE_WORK_MARGIN_MS;
                } else if (command === 'align_music_lyrics' || command === 'transcribe_music_lyrics') {
                    // Same allowance as transcribe_audio: both start Whisper and read the whole
                    // track, and a long one takes minutes on the CPU (246 s on 2026-11-29) while
                    // the 60 s default gave up with the backend still running.
                    timeout = TRANSCRIBE_QUEUE_WAIT_MS + TRANSCRIBE_WORK_MARGIN_MS;
                } else if (command === 'start_music_engine' || command === 'stop_music_engine'
                    || command === 'measure_music_take_loudness' || command === 'measure_music_track_loudness'
                    || command === 'stop_local_engine') {
                    // 180s: an engine start waits up to 60 s for /health (yue2.cpp may first split
                    // its adapters and stop the other engine), a stop drains a running generation,
                    // and ebur128 reads a whole take (up to 10 minutes of audio).
                    timeout = 180000;
                } else if (command === 'judge_music_take' || command === 'backfill_music_qa'
                    || command === 'describe_music_track') {
                    // 600s: the judge and the describer wait for the card a running engine holds and start the
                    // audio model; a backfill runs ffmpeg over each take in turn.
                    timeout = 600000;
                } else if (command === 'export_music_track') {
                    // 600s: an MP3 or Opus encode of a long track, its ebur128 check and, when it overshoots
                    // -1 dBTP, up to three more encodes (music/export.py MAX_ENCODES).
                    timeout = 600000;
                } else if (command === 'export_music_playlist') {
                    // 1800s: every track of the playlist that has no file in this preset yet is encoded in turn.
                    timeout = 1800000;
                } else if (command === 'send_image') {
                    // Image vision analysis timeout: 240s (v0.20.0+), for the plain AI chat;
                    // in an agent chat it is a turn command and waits for the turn instead.
                    timeout = 240000;
                } else if (timeoutOverrideMs !== undefined && (timeoutOverrideMs === Infinity || (typeof timeoutOverrideMs === 'number' && Number.isFinite(timeoutOverrideMs) && timeoutOverrideMs > 0))) {
                    timeout = timeoutOverrideMs;
                } else if (fileSendTimeoutFor(command, payload) !== null) {
                    // send_file / send_group_file / send_group_image: scaled by file size (v0.11.2+)
                    timeout = fileSendTimeoutFor(command, payload) as number;
                    console.log(`File send timeout: ${Number.isFinite(timeout) ? `${Math.round(timeout / 1000)}s` : 'unbounded (VL active)'} for ${command}`);
                }

                const timeoutSeconds = timeout / 1000;
                let timeoutHandle: ReturnType<typeof setTimeout> | undefined;

                // Never pass Infinity to setTimeout: JS coerces it to 0 ms.
                const createTimeout = (): ReturnType<typeof setTimeout> | undefined => {
                    if (!Number.isFinite(timeout)) return undefined;
                    return setTimeout(() => {
                        if (pendingCommands.has(id)) {
                            pendingCommands.delete(id);
                            reject(new CommandTimeoutError(command, timeoutSeconds));
                        }
                    }, timeout);
                };

                timeoutHandle = createTimeout();
                const clearTimer = () => {
                    if (timeoutHandle !== undefined) {
                        clearTimeout(timeoutHandle);
                        timeoutHandle = undefined;
                    }
                };

                pendingCommands.set(id, {
                    resolve: (value) => { clearTimer(); resolve(value); },
                    reject: (reason) => { clearTimer(); reject(reason); },
                    ...(Number.isFinite(timeout) ? {
                        resetTimeout: () => {
                            clearTimer();
                            timeoutHandle = createTimeout();
                            console.log(`Timeout reset for command ${id} (keepalive)`);
                        },
                    } : {}),
                });

                // Send the message
                socket!.send(JSON.stringify(message));
            });
        } else {
            // For commands that don't expect a response, just send
            socket.send(JSON.stringify(message));
            return true;
        }
    } catch (error) {
        console.error(`Error sending command '${command}':`, error);
        return false;
    }
}

/**
 * Fetch a pay-per-use provider's account balance (DeepSeek /user/balance) and
 * publish it to the providerBalance store. Pass an alias to target a specific
 * provider; omit it to use the active agent/default provider. Returns the
 * backend result { status, alias?, balance?, message? }; never throws.
 */
export async function getProviderBalance(alias?: string): Promise<any> {
    const pending = sendCommand('get_provider_balance', alias ? { alias } : {});
    if (pending === false) {
        const r = { status: 'error', message: 'WebSocket not connected' };
        providerBalance.set(r);
        return r;
    }
    try {
        const result = await pending;  // { status, alias, balance } | { status, message }
        providerBalance.set(result);
        return result;
    } catch (e) {
        const r = { status: 'error', message: e instanceof Error ? e.message : String(e) };
        providerBalance.set(r);
        return r;
    }
}

/**
 * Fetch every balance-capable provider's balance (backend `get_provider_balances`)
 * and publish the per-alias map to `providerBalances`. Used by the Inference
 * Sharing tab, which needs each vendor alias's own quota rather than only the
 * default/agent provider `getProviderBalance()` reports. `/v1/limits`-style
 * reads spend no quota, but this still fetches every alias's endpoint, so the
 * caller decides its own refresh cadence rather than this function polling.
 */
export async function getProviderBalances(): Promise<Record<string, any>> {
    const pending = sendCommand('get_provider_balances', {});
    if (pending === false) {
        providerBalances.set({});
        providerAccounts.set([]);
        return {};
    }
    try {
        const result = await pending;  // { status, balances: {...}, accounts?: [...] } | { status, message }
        const ok = result && result.status === 'success';
        const balances = ok && result.balances ? result.balances : {};
        providerBalances.set(balances);
        const types = new Map<string, string>(
            (get(providersList) || []).map((p: any) => [p.alias, p.type] as [string, string]));
        providerAccounts.set(ok ? accountRowsFromBalances(result, (alias) => types.get(alias)) : []);
        return balances;
    } catch (e) {
        providerBalances.set({});
        providerAccounts.set([]);
        return {};
    }
}

// --- Provider account balance polling + low-balance alerts ---
// Originally DeepSeek-only (Phase 2b cut 2); widened 2026-09-28 to every
// balance-capable account (DeepSeek, NeuralDeep, ...) so the Sidebar's one
// pill-per-account and its background alerts stay in sync — same interval,
// no faster: no documented rate limit on these reads, but polling harder buys
// nothing since a wallet only moves on spend.
const BALANCE_POLL_MS = 5 * 60 * 1000;
let balancePollTimer: ReturnType<typeof setInterval> | null = null;
// One remembered level per account id, so a crossing is only announced once —
// the same "notify on crossing, not on every poll" rule the old single-account
// version used, kept per account instead of in one shared slot.
const lastAccountLevel = new Map<string, 'ok' | 'low' | 'critical' | 'neutral'>();

async function pollBalanceOnce() {
    if (get(connectionStatus) !== 'connected') return;
    const list: any[] = get(providersList) || [];
    // Only poll when a balance-capable provider exists (pay-per-use or
    // subscription vendor types); local-only setups have nothing to check.
    if (!list.some((p) => p && (p.type === 'deepseek' || p.type === 'neuraldeep'))) return;
    await getProviderBalances();
    const accounts: AccountRow[] = get(providerAccounts);
    for (const row of accounts) {
        const level = accountLevel(row.result?.balance);
        const errorText = balanceErrorText(row.result);
        const prev = lastAccountLevel.get(row.account);
        // Notify once per crossing into low/critical, or into a hard error;
        // the colored row covers the foreground case, this covers backgrounded
        // windows. A subscription account's "neutral" wallet never alerts —
        // only its quota-driven level does, and that already flows through
        // accountLevel.
        if (((level === 'low' || level === 'critical') || errorText) && level !== prev) {
            const label = row.label || providerTypeLabel(row.provider_type);
            const info = row.result?.balance?.balance_infos?.[0];
            const amount = info ? `${info.currency || ''} ${info.total_balance}`.trim() : '';
            const body = errorText
                ? errorText
                : `Balance ${amount} — ${level === 'critical' ? 'critical' : 'low'}. Top up to keep agents running.`;
            showNotificationIfBackground({
                title: `${label} balance ${level === 'critical' ? 'critical' : 'low'}`,
                body,
            });
        }
        lastAccountLevel.set(row.account, level);
    }
}

/** Start periodic provider-account balance polling. Idempotent — safe to call on each (re)connect. */
export function startBalancePolling() {
    if (balancePollTimer) return;
    pollBalanceOnce();  // initial check shortly after connect
    balancePollTimer = setInterval(pollBalanceOnce, BALANCE_POLL_MS);
}

// Helper function to set the currently active chat (prevents unread badges on open chats)
export function setActiveChat(chatId: string | null) {
    activeChat = chatId;
}

export interface ComposerAttachmentPayload {
    kind: 'image' | 'file';
    filename?: string;
    image_base64?: string;
    file_path?: string;
    file_size_bytes?: number;
    cleanup_temp?: boolean;
    describe_for_agents?: boolean;
}

export async function sendP2pAttachments(
    nodeId: string,
    attachments: ComposerAttachmentPayload[],
    text: string = '',
): Promise<any> {
    return sendCommand('send_p2p_attachments', {
        node_id: nodeId,
        attachments,
        text,
    });
}

// File transfer helper functions (Week 1)
/** `text`: what the person wrote with the file; file and words are one message. */
export async function sendFile(nodeId: string, filePath: string, text: string = ''): Promise<any> {
    // Get file size for timeout calculation (v0.11.2+); 0 makes the backend wait the default
    const fileSizeBytes = await getLocalFileSize(filePath);

    return sendCommand('send_file', {
        node_id: nodeId,
        ...fileSendFields(filePath, fileSizeBytes, text),
    });
}

/** `remember` (an offer that was put to the user): also allow this sender's files from now on. */
export async function acceptFileTransfer(transferId: string, remember: boolean = false): Promise<any> {
    return sendCommand('accept_file_transfer', {
        transfer_id: transferId,
        ...(remember ? { remember: true } : {})
    });
}

async function loadFileOffers(): Promise<void> {
    try {
        const answer = await sendCommand('get_file_offers', {});
        if (answer?.status === 'success' && Array.isArray(answer.offers)) setFileOffers(answer.offers);
    } catch (error) {
        console.warn('Could not load the open file offers:', error);
    }
}

/** One answer to the files of a message; `remember` also allows this sender's files from now on. */
export async function answerFileOffers(answer: FileOfferAnswer, remember: boolean = false): Promise<any> {
    return sendCommand('answer_file_offers', { ...answer, ...(remember ? { remember: true } : {}) });
}

/** Offer again the files of a sent message that were not delivered. */
export async function sendAttachmentsAgain(conversationId: string, messageId: string, attachmentIndexes: number[]): Promise<any> {
    return sendCommand('send_attachments_again', {
        conversation_id: conversationId, message_id: messageId, attachment_indexes: attachmentIndexes,
    });
}

export async function cancelFileTransfer(transferId: string, reason: string = "user_cancelled"): Promise<any> {
    return sendCommand('cancel_file_transfer', {
        transfer_id: transferId,
        reason: reason
    });
}

// Voice message function (v0.13.0 - Voice Messages)
export async function sendVoiceMessage(
    nodeId: string,
    audioBlob: Blob,
    durationSeconds: number
): Promise<any> {
    // Convert blob to base64
    const arrayBuffer = await audioBlob.arrayBuffer();
    const base64 = btoa(
        new Uint8Array(arrayBuffer).reduce(
            (data, byte) => data + String.fromCharCode(byte),
            ''
        )
    );

    return sendCommand('send_voice_message', {
        node_id: nodeId,
        audio_base64: base64,
        duration_seconds: durationSeconds,
        mime_type: audioBlob.type || 'audio/webm'
    });
}

// Helper function to reset unread count when chat becomes active (v0.9.3)
export function resetUnreadCount(peerId: string) {
    const currentCounts = get(unreadMessageCounts);
    if (currentCounts.has(peerId)) {
        currentCounts.delete(peerId);
        unreadMessageCounts.set(new Map(currentCounts));
    }
}

// New session proposal helpers (v0.11.3)
export async function proposeNewSession(conversationId: string): Promise<any> {
    return sendCommand('propose_new_session', {
        conversation_id: conversationId
    });
}

export async function voteNewSession(proposalId: string, vote: boolean): Promise<any> {
    return sendCommand('vote_new_session', {
        proposal_id: proposalId,
        vote: vote
    });
}

// Voice transcription config commands (v0.13.2+)
export async function getVoiceTranscriptionConfig(): Promise<any> {
    return sendCommand('get_voice_transcription_config', {});
}

export async function saveVoiceTranscriptionConfig(config: any): Promise<any> {
    return sendCommand('save_voice_transcription_config', { config });
}

// Local transcription and voice message config commands (the live config.ini keys,
// editable from the voice settings form)
export async function getLocalTranscriptionConfig(): Promise<any> {
    return sendCommand('get_local_transcription_config', {});
}

export async function saveLocalTranscriptionConfig(config: any): Promise<any> {
    return sendCommand('save_local_transcription_config', { config });
}

export async function getVoiceMessagesConfig(): Promise<any> {
    return sendCommand('get_voice_messages_config', {});
}

export async function saveVoiceMessagesConfig(config: any): Promise<any> {
    return sendCommand('save_voice_messages_config', { config });
}

// Background model config commands (the node-level device and backend keys,
// editable from the background models form)
export async function getBackgroundModelConfig(): Promise<any> {
    return sendCommand('get_background_model_config', {});
}

export async function saveBackgroundModelConfig(config: any): Promise<any> {
    return sendCommand('save_background_model_config', { config });
}

// Privacy/logging config commands (the [system] collection switches and the
// [logging] level keys, editable from the privacy and logging form)
export async function getPrivacyLoggingConfig(): Promise<any> {
    return sendCommand('get_privacy_logging_config', {});
}

export async function savePrivacyLoggingConfig(config: any): Promise<any> {
    return sendCommand('save_privacy_logging_config', { config });
}

// Telegram/Discord config commands (the [telegram]/[discord] enable switches
// and bot tokens, and the live Discord guardrail and conversation limits,
// editable from the Telegram and Discord form; a stored token is answered
// only as token_set, never as text)
export async function getTelegramDiscordConfig(): Promise<any> {
    return sendCommand('get_telegram_discord_config', {});
}

export async function saveTelegramDiscordConfig(config: any): Promise<any> {
    return sendCommand('save_telegram_discord_config', { config });
}

// Network config commands (the network, hub and gateway keys, editable from
// the Network and Gateway form; a stored TURN credential is answered only as
// credential_set, never as text)
export async function getNetworkConfig(): Promise<any> {
    return sendCommand('get_network_config', {});
}

export async function saveNetworkConfig(config: any): Promise<any> {
    return sendCommand('save_network_config', { config });
}

// The config-parity feature keys that belong to their feature views, not to a
// settings form (card order 7): the composer's image cap, the Extract Knowledge
// keys, the history gate (live or synced), and the HuggingFace offline mode (auto/on/off)
export async function getVisionConfig(): Promise<any> {
    return sendCommand('get_vision_config', {});
}

export async function saveVisionConfig(config: any): Promise<any> {
    return sendCommand('save_vision_config', { config });
}

export async function getKnowledgeExtractionConfig(): Promise<any> {
    return sendCommand('get_knowledge_extraction_config', {});
}

export async function saveKnowledgeExtractionConfig(config: any): Promise<any> {
    return sendCommand('save_knowledge_extraction_config', { config });
}

export async function getHistorySyncConfig(): Promise<any> {
    return sendCommand('get_history_sync_config', {});
}

export async function saveHistorySyncConfig(config: any): Promise<any> {
    return sendCommand('save_history_sync_config', { config });
}

export async function getNodeConfig(): Promise<any> {
    return sendCommand('get_node_config', {});
}

export async function saveNodeConfig(config: any): Promise<any> {
    return sendCommand('save_node_config', { config });
}

export async function getHfConfig(): Promise<any> {
    return sendCommand('get_hf_config', {});
}

export async function saveHfConfig(config: any): Promise<any> {
    return sendCommand('save_hf_config', { config });
}

// Per-conversation transcription control (v0.13.2+ checkbox)
export async function setConversationTranscription(nodeId: string, enabled: boolean): Promise<any> {
    return sendCommand('set_conversation_transcription', { node_id: nodeId, enabled });
}

export async function getConversationTranscription(nodeId: string): Promise<any> {
    return sendCommand('get_conversation_transcription', { node_id: nodeId });
}

// Whisper model pre-loading (v0.13.3+ - load model before first transcription)
export async function preloadWhisperModel(providerAlias?: string): Promise<any> {
    return sendCommand('preload_whisper_model', {
        provider_alias: providerAlias  // Optional: specify provider, or use first local_whisper
    });
}

// Telegram bot integration (v0.14.0+)
export async function sendToTelegram(
    conversationId: string,
    text: string,
    attachments?: any[],
    voiceAudioBase64?: string,
    voiceDurationSeconds?: number,
    voiceMimeType?: string,
    filePath?: string  // NEW: For sending files/images to Telegram
): Promise<any> {
    const payload: any = {
        conversation_id: conversationId,
        text: text,
        attachments: attachments || []
    };

    // Add voice parameters if provided
    if (voiceAudioBase64 !== undefined) {
        payload.voice_audio_base64 = voiceAudioBase64;
    }
    if (voiceDurationSeconds !== undefined) {
        payload.voice_duration_seconds = voiceDurationSeconds;
    }
    if (voiceMimeType !== undefined) {
        payload.voice_mime_type = voiceMimeType;
    }
    // Add file path if provided (for sending files/images to Telegram)
    if (filePath !== undefined) {
        payload.file_path = filePath;
    }

    return sendCommand('send_to_telegram', payload);
}

export async function linkTelegramChat(conversationId: string, telegramChatId: string): Promise<any> {
    return sendCommand('link_telegram_chat', {
        conversation_id: conversationId,
        telegram_chat_id: telegramChatId
    });
}

export async function getTelegramStatus(): Promise<any> {
    return sendCommand('get_telegram_status', {});
}

// Group Chat API functions (v0.19.0)

export async function createGroupChat(name: string, topic: string = "", memberNodeIds: string[] = []): Promise<any> {
    return sendCommand('create_group_chat', {
        name,
        topic,
        member_node_ids: memberNodeIds
    });
}

export async function sendGroupMessage(groupId: string, text: string): Promise<any> {
    return sendCommand('send_group_message', {
        group_id: groupId,
        text
    });
}

export async function sendGroupImage(groupId: string, imageBase64: string, filename?: string, text: string = "", describeForAgents: boolean = false): Promise<any> {
    return sendCommand('send_group_image', {
        group_id: groupId,
        image_base64: imageBase64,
        filename,
        text,
        describe_for_agents: describeForAgents
    });
}

export async function sendGroupAttachments(
    groupId: string,
    attachments: ComposerAttachmentPayload[],
    text: string = "",
    describeForAgents: boolean = false,
    onlineMembers?: number,
): Promise<any> {
    const payload = {
        group_id: groupId,
        attachments,
        text,
        describe_for_agents: describeForAgents,
    };
    const timeoutMs = fileSendTimeoutFor(
        'send_group_attachments',
        payload,
        onlineMembers !== undefined ? { onlineMembers } : undefined,
    ) ?? undefined;
    return sendCommand('send_group_attachments', payload, undefined, timeoutMs);
}

export async function sendGroupVoiceMessage(groupId: string, audioBase64: string, durationSeconds: number, mimeType: string = "audio/webm"): Promise<any> {
    return sendCommand('send_group_voice_message', {
        group_id: groupId,
        audio_base64: audioBase64,
        duration_seconds: durationSeconds,
        mime_type: mimeType
    });
}

/** `text`: what the person wrote with the file; file and words are one message. */
export async function sendGroupFile(groupId: string, filePath: string, text: string = ''): Promise<any> {
    return sendCommand('send_group_file', {
        group_id: groupId,
        ...fileSendFields(filePath, await getLocalFileSize(filePath), text),
    });
}

export async function addGroupMember(groupId: string, nodeId: string): Promise<any> {
    return sendCommand('add_group_member', {
        group_id: groupId,
        node_id: nodeId
    });
}

export async function removeGroupMember(groupId: string, nodeId: string): Promise<any> {
    return sendCommand('remove_group_member', {
        group_id: groupId,
        node_id: nodeId
    });
}

export async function leaveGroup(groupId: string): Promise<any> {
    return sendCommand('leave_group', {
        group_id: groupId
    });
}

export async function deleteGroup(groupId: string): Promise<any> {
    return sendCommand('delete_group', {
        group_id: groupId
    });
}

// A burst of group events about groups not held asks once more, not once per event:
// a call while a load is in flight joins it and marks one more round after it.
let groupsLoad: Promise<void> | null = null;
let groupsLoadAgain = false;

export function loadGroups(): Promise<void> {
    if (groupsLoad) {
        groupsLoadAgain = true;
        return groupsLoad;
    }
    groupsLoad = (async () => {
        do {
            groupsLoadAgain = false;
            await loadGroupsOnce();
        } while (groupsLoadAgain);
        groupsLoad = null;
    })();
    return groupsLoad;
}

async function loadGroupsOnce(): Promise<void> {
    try {
        const result = await sendCommand('get_groups', {});
        if (result && result.status === "success" && result.groups) {
            const groupMap = new Map<string, any>();
            for (const group of result.groups) {
                groupMap.set(group.group_id, group);
            }
            groupChats.set(groupMap);
        }
    } catch (e) {
        console.error("Failed to load groups:", e);
    }
}

// Conversation settings (v0.21.0 - per-conversation persistence)
// Group knowledge (ADR-056): a member's read of its group's approved commits
export async function listGroupKnowledge(groupId: string): Promise<any> {
    return sendCommand('list_group_knowledge', { group_id: groupId });
}

export async function getGroupKnowledgeCommit(groupId: string, commitId: string): Promise<any> {
    return sendCommand('get_group_knowledge_commit', { group_id: groupId, commit_id: commitId });
}

export async function getConversationSettings(conversationId: string): Promise<any> {
    return sendCommand('get_conversation_settings', {
        conversation_id: conversationId
    });
}

export async function setConversationPersistHistory(conversationId: string, persist: boolean): Promise<any> {
    return sendCommand('set_conversation_persist_history', {
        conversation_id: conversationId,
        persist: persist
    });
}

export async function setGroupAgentChainUnlimited(groupId: string, unlimited: boolean): Promise<any> {
    return sendCommand('set_group_agent_chain_unlimited', { group_id: groupId, unlimited });
}

export async function updateGroupTopic(groupId: string, topic: string): Promise<any> {
    return sendCommand('update_group_topic', { group_id: groupId, topic });
}

export async function setGroupReasoningEffort(groupId: string, effort: string): Promise<any> {
    return sendCommand('set_group_reasoning_effort', { group_id: groupId, reasoning_effort: effort });
}

// One counter per group: every kind request and every audience set takes the next number,
// and an answer that is not the latest of its group is dropped, so a slow read cannot
// overwrite the result of a set made after it.
const groupKindSeq = new Map<string, number>();
const nextKindSeq = (groupId: string): number => {
    const n = (groupKindSeq.get(groupId) ?? 0) + 1;
    groupKindSeq.set(groupId, n);
    return n;
};

/** Ask the backend for a group's kind and merge it into groupChats (ADR-049). */
export async function refreshGroupKind(groupId: string): Promise<void> {
    const seq = nextKindSeq(groupId);
    try {
        const r = await sendCommand('get_group_audience', { group_id: groupId });
        if (groupKindSeq.get(groupId) !== seq) return;
        if (r && r.status === 'success') {
            groupChats.update(map => mergeGroupEvent(map, { group_id: groupId, ...kindFieldsOf(r) } as any));
        }
    } catch (e) {
        console.warn('Could not read the kind of group', groupId, e);
    }
}

/** The group's kind and its local audience mark (ADR-049): {kind, audience, roster_kind, node_groups, own_nodes}. */
export async function getGroupAudience(groupId: string): Promise<any> {
    return sendCommand('get_group_audience', { group_id: groupId });
}

/** Set the group's audience mark on this node only: 'private', 'shared', or '' for the roster.
 *  A success is merged into groupChats here; an older read still in flight is dropped. */
export async function setGroupAudience(groupId: string, audience: string): Promise<any> {
    const seq = nextKindSeq(groupId);
    const r = await sendCommand('set_group_audience', { group_id: groupId, audience });
    if (groupKindSeq.get(groupId) === seq) {
        nextKindSeq(groupId);  // reads that began while the set was in flight are older than its answer
        if (r && r.status === 'success') {
            groupChats.update(map => mergeGroupEvent(map, { group_id: groupId, ...kindFieldsOf(r) } as any));
        }
    }
    return r;
}

export async function deleteConversation(conversationId: string): Promise<any> {
    return sendCommand('delete_conversation', {
        conversation_id: conversationId
    });
}

// --- DPC Agent Management (v0.19.0+) ---
// AgentInfo and AgentConfig interfaces are in src/lib/types.ts
// Agent stores (agentsList, agentCreated, agentUpdated, agentDeleted, agentProfiles) are in
// services/agents.ts and re-exported above.

/**
 * Create a new DPC Agent with isolated storage. The backend reads an agent's window from
 * its alias or its host's provider list; the payload carries no window of its own.
 */
export async function createAgent(
    name: string,
    providerAlias: string = "dpc_agent",
    profileName: string = "default",
    instructionSetName: string = "general",
    budgetUsd: number = 50.0,
    maxRounds: number = 200,
    computeHost?: string,
    retrievalVector?: string,
    retrievalText?: string,
): Promise<any> {
    return sendCommand('create_agent', {
        name,
        provider_alias: providerAlias,
        profile_name: profileName,
        instruction_set_name: instructionSetName,
        budget_usd: budgetUsd,
        max_rounds: maxRounds,
        ...(computeHost ? { compute_host: computeHost } : {}),
        ...(retrievalVector ? { retrieval_vector: retrievalVector } : {}),
        ...(retrievalText ? { retrieval_text: retrievalText } : {}),
    });
}

/**
 * List all registered DPC Agents.
 */
export async function listAgents(): Promise<any> {
    return sendCommand('list_agents', {});
}

/**
 * Get configuration for a specific agent.
 */
export async function getAgentConfig(agentId: string): Promise<any> {
    return sendCommand('get_agent_config', {
        agent_id: agentId
    });
}

/**
 * Update configuration for a specific agent.
 */
export async function updateAgentConfig(agentId: string, updates: Record<string, any>): Promise<any> {
    return sendCommand('update_agent_config', {
        agent_id: agentId,
        updates
    });
}

/**
 * Delete a DPC Agent and its storage.
 */
export async function deleteAgent(agentId: string): Promise<any> {
    return sendCommand('delete_agent', {
        agent_id: agentId
    });
}

/**
 * List available agent permission profiles.
 */
export async function listAgentProfiles(): Promise<any> {
    return sendCommand('list_agent_profiles', {});
}

// --- Music library (ADR-051 D11; dpc_client_core/music/commands.py) ---
// Each answers a MusicAnswer and never throws: `{ok: true, data}` for the core's
// `{status: "ok", ...}`, or `{ok: false, unavailable, code, message}`. `unavailable`
// is true while the backend does not have the music commands yet (not wired into
// local_api), so the Music Player can say so instead of failing.

// Timecoded listening notes (`mp.comment/1`); times are `t_start` / `t_end` in the answers,
// `start_s` / `end_s` in the requests. `end_s: null` makes a point.
export function listMusicComments(trackId: string): Promise<MusicAnswer<{ track_id: string; comments: MusicComment[] }>> {
    return callMusic(sendCommand, 'list_music_comments', { track_id: trackId });
}

export function addMusicComment(
    trackId: string,
    c: { start_s: number; end_s: number | null; text: string; action?: string },
): Promise<MusicAnswer<{ comment: MusicComment }>> {
    return callMusic(sendCommand, 'add_music_comment', { track_id: trackId, ...c });
}

export function updateMusicComment(
    trackId: string,
    commentId: string,
    c: { start_s?: number; end_s?: number | null; text?: string; action?: string },
): Promise<MusicAnswer<{ comment: MusicComment }>> {
    return callMusic(sendCommand, 'update_music_comment', { track_id: trackId, comment_id: commentId, ...c });
}

export function deleteMusicComment(trackId: string, commentId: string): Promise<MusicAnswer<{ deleted: string }>> {
    return callMusic(sendCommand, 'delete_music_comment', { track_id: trackId, comment_id: commentId });
}

export function listMusicFolders(): Promise<MusicAnswer<{ folders: MusicFolder[] }>> {
    return callMusic(sendCommand, 'list_music_folders', {});
}

/** Add a watched folder; its first scan runs in the background on the core. */
export function addMusicFolder(path: string, watch = true): Promise<MusicAnswer<{ folder: MusicFolder }>> {
    return callMusic(sendCommand, 'add_music_folder', { path, watch });
}

/** Remove a watched folder and its entries; the files are never touched. */
export function removeMusicFolder(folderId: string): Promise<MusicAnswer<{ removed_tracks: number }>> {
    return callMusic(sendCommand, 'remove_music_folder', { folder_id: folderId });
}

/** Rescan one folder, or every folder without an id. */
export function rescanMusicFolder(folderId?: string): Promise<MusicAnswer<{ folder?: MusicFolder; folders?: MusicFolder[] }>> {
    return callMusic(sendCommand, 'rescan_music_folder', folderId ? { folder_id: folderId } : {});
}

export function listMusicLibrary(folderId?: string, includeMissing = true): Promise<MusicAnswer<{ entries: LibraryEntry[] }>> {
    return callMusic(sendCommand, 'list_music_library', folderId ? { folder_id: folderId, include_missing: includeMissing } : { include_missing: includeMissing });
}

/** The library entry and its `mp.track/1` (null while the duration is unknown). */
export function getMusicTrack(trackId: string): Promise<MusicAnswer<{ entry: LibraryEntry; track: Record<string, any> | null }>> {
    return callMusic(sendCommand, 'get_music_track', { track_id: trackId });
}

/** Waveform peaks of a library track: one [min, max] per bucket, each in -1..1. The core decodes with ffmpeg on the first request and caches by content hash. */
export function getMusicTrackPeaks(trackId: string, n?: number): Promise<MusicAnswer<{ peaks: [number, number][]; duration_s: number; n: number; cached: boolean }>> {
    return callMusic(sendCommand, 'get_music_track_peaks', n ? { track_id: trackId, n } : { track_id: trackId });
}

/** The peaks of `startS..endS` at up to 5 ms a bucket, for a zoomed waveform; `start_s`/`end_s` in the answer are the buckets' own bounds. */
export function getMusicTrackPeakWindow(trackId: string, startS: number, endS: number, n: number): Promise<MusicAnswer<{ peaks: [number, number][]; duration_s: number; n: number; start_s: number; end_s: number; cached: boolean }>> {
    return callMusic(sendCommand, 'get_music_track_peaks', { track_id: trackId, start_s: startS, end_s: endS, n });
}

/** The spectrogram of `startS..endS` (core music/spectrogram.py) in at most `cols` columns; `grid` and `clip` are base64. */
export function getMusicTrackSpectrogram(trackId: string, startS: number, endS: number, cols: number): Promise<MusicAnswer<{
    grid: string; clip: string; cols: number; rows: number; start_s: number; end_s: number; duration_s: number;
    max_hz: number; db_floor: number; clipped_samples: number; truncated: boolean; cached: boolean;
}>> {
    return callMusic(sendCommand, 'get_music_track_spectrogram', { track_id: trackId, start_s: startS, end_s: endS, cols });
}

/** Lyrics preparation (core music/lyrics_prep.py): syllables, meter, the audit of the stress marks, the stress of each Russian word and the marked text. Read-only: nothing is stored. `choices` maps a word key to the option the person picked for an ambiguous word. */
export function prepareMusicLyrics(
    text: string, language = 'auto', choices: Record<string, string> = {}, engine?: string,
): Promise<MusicAnswer<{ report: PrepReport }>> {
    return callMusic(sendCommand, 'prepare_music_lyrics', {
        text, language, choices, ...(engine ? { engine } : {}),
    });
}

/** The smart lists (All tracks, Generated), then the person's playlists. */
export function listMusicPlaylists(): Promise<MusicAnswer<{ playlists: Playlist[] }>> {
    return callMusic(sendCommand, 'list_music_playlists', {});
}

export function createMusicPlaylist(name: string, trackIds: string[] = []): Promise<MusicAnswer<{ playlist: Playlist }>> {
    return callMusic(sendCommand, 'create_music_playlist', { name, track_ids: trackIds });
}

/** Rename and/or set the whole ordered `track_ids` (a reorder is one call). */
export function updateMusicPlaylist(
    playlistId: string, changes: { name?: string; track_ids?: string[] },
): Promise<MusicAnswer<{ playlist: Playlist }>> {
    return callMusic(sendCommand, 'update_music_playlist', { playlist_id: playlistId, ...changes });
}

export function deleteMusicPlaylist(playlistId: string): Promise<MusicAnswer<{ deleted: string }>> {
    return callMusic(sendCommand, 'delete_music_playlist', { playlist_id: playlistId });
}

/** Hide a track (reversible; the file is untouched). */
export function hideMusicTrack(trackId: string): Promise<MusicAnswer<{ entry: LibraryEntry }>> {
    return callMusic(sendCommand, 'hide_music_track', { track_id: trackId });
}

export function unhideMusicTrack(trackId: string): Promise<MusicAnswer<{ entry: LibraryEntry }>> {
    return callMusic(sendCommand, 'unhide_music_track', { track_id: trackId });
}

/** Drop one missing entry, or every missing one without an id, from the library and the playlists. */
export function removeMissingMusic(trackId?: string): Promise<MusicAnswer<{ removed: string[] }>> {
    return callMusic(sendCommand, 'remove_missing_music_tracks', trackId ? { track_id: trackId } : {});
}

/** Delete a track: its file and sidecars go to the operating system's trash and the entry is
 *  dropped; refused when there is no trash for the file. `entry_kept` is true when the same audio
 *  also lies at `other_copy`, so the track stays on that copy. */
export function deleteMusicTrack(trackId: string): Promise<MusicAnswer<{
    id: string; title: string; trashed: string[]; kept: string[]; entry_kept: boolean; other_copy: string | null;
}>> {
    return callMusic(sendCommand, 'delete_music_track', { track_id: trackId });
}

/** The heart: put a track into the Favourites playlist (made by the first heart) or take it out. */
export function setMusicFavourite(
    trackId: string, favourite: boolean,
): Promise<MusicAnswer<{ track_id: string; favourite: boolean; playlist: Playlist | null }>> {
    return callMusic(sendCommand, 'set_music_favourite', { track_id: trackId, favourite });
}

// --- MP3 and Opus export (Mike #210, #171; dpc_client_core/music/export.py) ---
// The core resolves the file from the library by id and decides the name, the folder and
// whether the export already exists; the UI sends only ids, a preset and, only when the person
// switched the true-peak limit off, `limit_true_peak: false` (the core's default is on).

/** Export one track as MP3 or Opus; the same track, preset and limit again answers the existing file. */
export function exportMusicTrack(trackId: string, preset?: string, limitTruePeak = true): Promise<MusicAnswer<TrackExportAnswer>> {
    return callMusic(sendCommand, 'export_music_track', {
        track_id: trackId,
        ...(preset ? { preset } : {}),
        ...(limitTruePeak ? {} : { limit_true_peak: false }),
    });
}

/** Export a playlist into one folder of numbered files; tracks already exported are linked, not encoded again. */
export function exportMusicPlaylist(playlistId: string, preset?: string, limitTruePeak = true): Promise<MusicAnswer<PlaylistExportAnswer>> {
    return callMusic(sendCommand, 'export_music_playlist', {
        playlist_id: playlistId,
        ...(preset ? { preset } : {}),
        ...(limitTruePeak ? {} : { limit_true_peak: false }),
    });
}

/** Delete one single export's file and its index entry; the core refuses anything outside the export folder. */
export function deleteMusicExport(exportId: string): Promise<MusicAnswer<DeleteExportAnswer>> {
    return callMusic(sendCommand, 'delete_music_export', { export_id: exportId });
}

/** Where exports go, the presets, and the exports that exist (for one track, or every track). */
export function getMusicExportInfo(trackId?: string): Promise<MusicAnswer<MusicExportInfo>> {
    return callMusic(sendCommand, 'get_music_export_info', trackId ? { track_id: trackId } : {});
}

// --- Lyrics (ADR-051 D6; dpc_client_core/music/lyrics.py) ---

/** The track's lyrics: stored ones, or (none stored, or `refresh`) the chain's result:
 *  .lrc sidecar, embedded tags, then LRCLIB when online lookup is on. */
export function getMusicLyrics(trackId: string, refresh = false): Promise<MusicAnswer<LyricsAnswer>> {
    return callMusic(sendCommand, 'get_music_lyrics', { track_id: trackId, refresh });
}

/** Read only: the last Transcribe's kept raw transcript and the filter report over it, with the
 *  dropped lines (`present: false` when none was kept). */
export function getMusicLyricsTranscriptRaw(trackId: string): Promise<MusicAnswer<RawTranscriptAnswer>> {
    return callMusic(sendCommand, 'get_music_lyrics_transcript_raw', { track_id: trackId });
}

/** Save the person's LRC as `source: manual` (refused while a line has no stamp). */
export function saveMusicLyrics(trackId: string, lrcText: string): Promise<MusicAnswer<LyricsAnswer>> {
    return callMusic(sendCommand, 'save_music_lyrics', { track_id: trackId, lrc_text: lrcText });
}

/** Force-align known/unsynced lyrics of `trackId` against audio using Whisper word timestamps. */
export function alignMusicLyrics(
    trackId: string,
    opts: { overwriteManual?: boolean } = {},
): Promise<MusicAnswer<LyricsAnswer>> {
    return callMusic<LyricsAnswer>(sendCommand, 'align_music_lyrics', alignLyricsPayload(trackId, opts));
}

// --- Music jobs, takes and the engine (ADR-051 D30-D33; music/commands.py) ---
// No agent tool calls these: Keep / Discard / None of these are the person's (ADR-051 Q1).

export function getMusicCapabilities(): Promise<MusicAnswer<{ capabilities: MusicCapabilities }>> {
    return callMusic(sendCommand, 'get_music_capabilities', {});
}

/** ADR-054 S1: ask the connected peers (or one) which music steps they share; the answer is the
 *  capability report with their `compute_sources` merged in. */
export function queryRemoteMusicCapabilities(nodeId?: string): Promise<MusicAnswer<{ capabilities: MusicCapabilities }>> {
    return callMusic(sendCommand, 'query_remote_music_capabilities', nodeId ? { node_id: nodeId } : {});
}

/** Set `[music] default_engine` ('yue2' or 'acestep') and return the refreshed capability report. */
export function setMusicDefaultEngine(engine: string): Promise<MusicAnswer<{
    configured_default_engine: string;
    default_engine: string;
    default_engine_fallback_reason?: string | null;
    capabilities: MusicCapabilities;
}>> {
    return callMusic(sendCommand, 'set_music_default_engine', { engine });
}

/** The `[music]` settings the Create panel's engine form and the player's settings form show
 *  (config-parity card, order 7): every key as its reader resolves it now. */
export function getMusicSettings(): Promise<MusicAnswer<Record<string, any>>> {
    return callMusic(sendCommand, 'get_music_settings', {});
}

/** Save the `[music]` settings: `config` names the keys `getMusicSettings` answers; a key left
 *  out keeps its stored value, and a value its reader would replace is refused with its reason. */
export function saveMusicSettings(config: Record<string, unknown>): Promise<MusicAnswer<Record<string, any>>> {
    return callMusic(sendCommand, 'save_music_settings', { config });
}

/** Queue a job (`queued`), or get it back `unsupported` with the reason. */
export function proposeMusicJob(type: string, params: Record<string, any>, idempotencyKey?: string, request?: MusicRequest,
                                compute?: { kind: 'remote_node'; node_id: string }):
        Promise<MusicAnswer<{ job: MusicJob }>> {
    const args: Record<string, unknown> = { type, params };
    if (idempotencyKey) args.idempotency_key = idempotencyKey;
    if (request) args.request = request;
    // ADR-054 S2: the job's engine step runs on that node.
    if (compute) args.compute = compute;
    return callMusic(sendCommand, 'propose_music_job', args);
}

/** Propose a region edit of a library track (`type: "edit"`, ADR-051 row B4). Without `comment_id` the
 *  core makes the region comment from `region`, `action` and `prompt`. */
export function proposeMusicEdit(args: {
    track_id: string; action: string; region: { t_start: number; t_end: number }; prompt: string;
    params: Record<string, unknown>; comment_id?: string; idempotency_key?: string; request?: MusicRequest;
}): Promise<MusicAnswer<{ job: MusicJob }>> {
    return callMusic(sendCommand, 'propose_music_job', { type: 'edit', ...args });
}

/** The describer's answer for a library track (core music/describe.py, the Same style form's "Describe source"):
 *  the description (kept by the audio's hash; `refresh` asks again) and the style line and Keep values to fill. */
export interface TrackDescription {
    answer: { genre: string; tags: string[]; instruments: string[]; vocals: string; bpm: number; key: string;
              time_signature: string; mood: string; style: string } | null;
    alias?: string; model?: string; cached?: boolean; whole?: boolean; windows?: { start_s: number; end_s: number }[];
    free_answer_blank?: boolean;
    caveat?: string;
}
export function describeMusicTrack(trackId: string, refresh = false): Promise<MusicAnswer<{
        track_id: string; description: TrackDescription; suggestion: { caption: string; keep: Record<string, string | number> } }>> {
    return callMusic(sendCommand, 'describe_music_track', refresh ? { track_id: trackId, refresh: true } : { track_id: trackId });
}

/** Propose a song from a library track (`generate_similar`, `cover`, `generate_from_lyrics`; ADR-051 row B5, music/similar.py):
 *  the core fills the source's facts and, where they are reused, the stored lyrics. */
export function proposeMusicSong(type: string, trackId: string, params: Record<string, unknown>, idempotencyKey?: string,
                                 request?: MusicRequest):
        Promise<MusicAnswer<{ job: MusicJob }>> {
    const args: Record<string, unknown> = { type, track_id: trackId, params };
    if (idempotencyKey) args.idempotency_key = idempotencyKey;
    if (request) args.request = request;
    return callMusic(sendCommand, 'propose_music_job', args);
}

export function getMusicJob(jobId: string): Promise<MusicAnswer<{ job: MusicJob }>> {
    return callMusic(sendCommand, 'get_music_job', { job_id: jobId });
}

export function listMusicJobs(jobType?: string): Promise<MusicAnswer<{ jobs: MusicJob[] }>> {
    return callMusic(sendCommand, 'list_music_jobs', jobType ? { job_type: jobType } : {});
}

export function cancelMusicJob(jobId: string): Promise<MusicAnswer<{ job: MusicJob }>> {
    return callMusic(sendCommand, 'cancel_music_job', { job_id: jobId });
}

export function listMusicTakes(jobId: string): Promise<MusicAnswer<{ takes: MusicTake[] }>> {
    return callMusic(sendCommand, 'list_music_takes', { job_id: jobId });
}

export function keepMusicTake(takeId: string): Promise<MusicAnswer<{ take: MusicTake; job: MusicJob }>> {
    return callMusic(sendCommand, 'keep_music_take', { take_id: takeId });
}

/** Discard: a reason is required (text, class or both); the core hides the library entry. */
export function discardMusicTake(takeId: string, reason: { reason_text?: string; reason_class?: string }):
    Promise<MusicAnswer<{ take: MusicTake; job: MusicJob; library_hidden: boolean; library_reason?: string }>> {
    return callMusic(sendCommand, 'discard_music_take', { take_id: takeId, ...reason });
}

/** None of these: every pending take rejected with one reason. */
export function rejectAllMusicTakes(jobId: string, reason: { reason_text?: string; reason_class?: string }):
    Promise<MusicAnswer<{ job: MusicJob; takes: (MusicTake & { library_hidden?: boolean })[] }>> {
    return callMusic(sendCommand, 'reject_all_music_takes', { job_id: jobId, ...reason });
}

/** The Discard-reason dictionary (grown from typed reasons), most used first. */
export function listMusicDiscardReasons(prefix?: string, limit = 8): Promise<MusicAnswer<{ reasons: DiscardReason[] }>> {
    return callMusic(sendCommand, 'list_music_discard_reasons', prefix ? { prefix, limit } : { limit });
}

/** Measure a library track's loudness with ffmpeg ebur128, for the A/B review's Original (the core
 *  caches it by content hash and answers the cached one unless `force`). */
export function measureMusicTrackLoudness(trackId: string, force = false): Promise<MusicAnswer<{ track_id: string; loudness: TakeLoudness; measured: boolean }>> {
    return callMusic(sendCommand, 'measure_music_track_loudness', force ? { track_id: trackId, force: true } : { track_id: trackId });
}

/** Measure a take's loudness with ffmpeg ebur128 (answered as stored unless `force`). */
export function measureMusicTakeLoudness(takeId: string, force = false): Promise<MusicAnswer<{ take: MusicTake; measured: boolean }>> {
    return callMusic(sendCommand, 'measure_music_take_loudness', force ? { take_id: takeId, force: true } : { take_id: takeId });
}

/** The on-demand audio judge for one take (core music/qc_commands.py); the answer holds its new `qc` and the ranking state. */
export function judgeMusicTake(takeId: string): Promise<MusicAnswer<{ take_id: string; qc: TakeQc; ranking: JobQc['ranking'] }>> {
    return callMusic(sendCommand, 'judge_music_take', { take_id: takeId });
}

/** Each take's QC record, the ranking state, the configured judge alias and the display order. */
export function getMusicJobQc(jobId: string): Promise<MusicAnswer<JobQc & { job_id: string; takes: { take_id: string; variant: number; qc: TakeQc | null }[] }>> {
    return callMusic(sendCommand, 'get_music_job_qc', { job_id: jobId });
}

/** Measure stage-1 QA for takes that have none (one take, one job, or all of them; `force` measures again). */
export function backfillMusicQa(args: { take_id?: string; job_id?: string; force?: boolean }): Promise<MusicAnswer<{
    counts: Record<string, number>;
    takes: { take_id: string; job_id: string; variant?: number; outcome: string; verdict?: string; error?: string }[] }>> {
    return callMusic(sendCommand, 'backfill_music_qa', args);
}

/** An engine's status (`engine`: 'yue2' or 'acestep'; the default engine, yue2, when
 *  omitted) and every engine's under `engines`. */
export function getMusicEngineStatus(engine?: string): Promise<MusicAnswer<{
    engine: MusicEngine; engines?: Record<string, MusicEngine>; default_engine?: string;
    runner?: { running: boolean; current_job_id: string | null; current_engine?: string | null } }>> {
    return callMusic(sendCommand, 'get_music_engine_status', engine ? { engine } : {});
}

/** Start an engine by hand; the other music engine is stopped when idle (one on the card). */
export function startMusicEngine(engine?: string, backbone?: string): Promise<MusicAnswer<{ engine: MusicEngine }>> {
    const payload: Record<string, string> = {};
    if (engine) payload.engine = engine;
    if (backbone) payload.backbone = backbone;
    return callMusic(sendCommand, 'start_music_engine', payload);
}

/** "Install model files": the core raises the model download consent dialog for the engine's
 *  model files (`yue2-models`, `acestep-models`); nothing downloads before the owner agrees.
 *  `asked: false` when they are already present. */
export function installMusicModelFiles(engine: string): Promise<MusicAnswer<{
    download_name: string; asked: boolean; message?: string }>> {
    return callMusic(sendCommand, 'install_music_model_files', { engine });
}

export function stopMusicEngine(engine?: string): Promise<MusicAnswer<{ engine: MusicEngine; stopped: boolean }>> {
    return callMusic(sendCommand, 'stop_music_engine', engine ? { engine } : {});
}

/** "Stop X" for the engine holding the GPU card (the existing stop_local_engine, which
 *  answers `success` rather than `ok`). The person's press; nothing calls it by itself. */
export async function stopLocalEngine(alias: string): Promise<MusicAnswer<{ alias: string }>> {
    const pending = sendCommand('stop_local_engine', { alias });
    if (pending === false || pending === true) return { ok: false, unavailable: false, code: 'not_connected', message: 'Not connected to the backend.' };
    try {
        const r: any = await pending;
        if (r?.status === 'success') return { ok: true, data: { alias: r.alias ?? alias } };
        return { ok: false, unavailable: false, code: 'error', message: r?.message || 'stop_local_engine failed' };
    } catch (e) {
        return { ok: false, unavailable: false, code: 'failed', message: e instanceof Error ? e.message : String(e) };
    }
}
