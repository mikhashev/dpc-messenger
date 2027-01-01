<!-- dpc-client/ui/src/routes/+page.svelte -->
<!-- FIXED VERSION - Proper URI detection for Direct TLS vs WebRTC -->

<script lang="ts">
  import { onMount, untrack } from "svelte";
  import { chatTextSelection, providerSelection, providerToRemember } from '$lib/utils/rememberedProvider';
  import { DEFAULT_AI_CHAT_NAME, DEFAULT_CHAT_INSTRUCTION_SET } from '$lib/utils/aiChatStore';
  import { voteStatusAppliesTo } from '$lib/utils/voteStatusIdentity';
  import { chatOfProposal, leaveResult, leaveVote, openVotes, resultOnScreen, setVotesOfChat, showResult, showVote, voterName } from '$lib/services/openVotes';
  import { writable, get } from "svelte/store";
  import { chatKindHeading, chatKindLabel, chatKindNote } from '$lib/utils/chatKind';
  import GroupAudienceSelect from '$lib/components/GroupAudienceSelect.svelte';
  import { connectionStatus, nodeStatus, sendCommand, resetReconnection, connectToCoreService, knowledgeCommitProposal, knowledgeVoteStatus, personalContext, tokenWarning, extractionFailure, extractionFallback, availableProviders, peerProviders, unreadMessageCounts, resetUnreadCount, setActiveChat, proposeNewSession, voteNewSession, withdrawNewSession, defaultProviders, providersList, groupChats, listAgents, agentsList, sleepStateChanged, sleepProgress, sleepAgentStates, tokenUsageUpdated, setGroupReasoningEffort, setGroupAudience, updateAgentConfig, blockedNodeIds, loadGroups, noticeToast } from "$lib/coreService";
  import { takePageNotice } from "$lib/utils/pageNotice";
  import ComfyUIFailureToast from "$lib/components/ComfyUIFailureToast.svelte";
  import { loadBlockedNodes, resetBlockedNodesLoad, blockPeer, unblockPeer } from "$lib/services/blockedPeers";
  import { cachedNamesKey, offlineMembersOf, peerDisplayNameMap } from "$lib/utils/peerDisplayNames";
  import type { CachedPeerRow } from "$lib/utils/cachedPeers";
  import { blockConfirmQuestion, blockedNotice, unblockedNotice, groupsWithMember, peerLabel } from "$lib/utils/blockedPeers";
  import { confirmAsync } from "$lib/utils/dialog";
  import { cancelOutcome, requestExtraction, type ConsentDecision } from "$lib/extractionConsent";
  import ExtractionConsentDialog from "$lib/components/ExtractionConsentDialog.svelte";
  import { mapBackendMessage, dedupeMessagesById, formatDedupeDrop } from "$lib/utils/messageMapper";
  import { HISTORY_PAGE_LIMIT, olderThanPage, mergeReloadedPage, historyPagers, recordPageReload, resetPager, liveTotalFor, storedMessageCount } from "$lib/utils/historyPaging";
  import KnowledgeCommitDialog from "$lib/components/KnowledgeCommitDialog.svelte";
  import { chatOfSessionVote, leaveSessionVote, openSessionVotes, sessionVoteOnScreen, setSessionVotesOfChat } from '$lib/services/openSessionVotes';
  import NewSessionDialog from "$lib/components/NewSessionDialog.svelte";
  import VoteResultDialog from "$lib/components/VoteResultDialog.svelte";
  import ModelDownloadPanel from "$lib/panels/ModelDownloadPanel.svelte";
  import ContextViewer from "$lib/components/ContextViewer.svelte";
  import InstructionsEditor from "$lib/components/InstructionsEditor.svelte";
  import FirewallEditor from "$lib/components/FirewallEditor.svelte";
  import ProvidersEditor from "$lib/components/ProvidersEditor.svelte";
  import VoiceSettingsEditor from "$lib/components/VoiceSettingsEditor.svelte";
  import BackgroundModelsSettingsEditor from "$lib/components/BackgroundModelsSettingsEditor.svelte";
  import PrivacyLoggingSettingsEditor from "$lib/components/PrivacyLoggingSettingsEditor.svelte";
  import TelegramDiscordSettingsEditor from "$lib/components/TelegramDiscordSettingsEditor.svelte";
  import NetworkSettingsEditor from "$lib/components/NetworkSettingsEditor.svelte";
  import AgentMap from "$lib/components/AgentMap.svelte";
  import MusicPlayer from "$lib/components/music/MusicPlayer.svelte";
  import VideoPlayer from "$lib/components/video/VideoPlayer.svelte";
  import { musicWindowRequests } from "$lib/services/music";
  import ScheduleApprovalDialog from "$lib/components/ScheduleApprovalDialog.svelte";
  import FileApprovalDialog from "$lib/components/FileApprovalDialog.svelte";
  import ProviderSelector from "$lib/components/ProviderSelector.svelte";
  import { aiChatWindow, chatEffortOptions, selectedModelRow } from "$lib/utils/chatEffort";
  import Toast from "$lib/components/Toast.svelte";
  import ChatMessageList from "$lib/components/ChatMessageList.svelte";
  import SessionControls from "$lib/components/SessionControls.svelte";
  import TelegramStatus from "$lib/components/TelegramStatus.svelte";
  import Sidebar from "$lib/components/Sidebar.svelte";
  import NewGroupDialog from "$lib/components/NewGroupDialog.svelte";
  import GroupSettingsDialog from "$lib/components/GroupSettingsDialog.svelte";
  import { logAction } from "$lib/utils/actionLog";
  import { fitChatPanelHeight, parseChatPanelHeight } from "$lib/utils/chatPanelHeight";
  import ShellApprovalDialog from "$lib/components/ShellApprovalDialog.svelte";
  import ChatPanel from "$lib/panels/ChatPanel.svelte";
  import AgentPanel from "$lib/panels/AgentPanel.svelte";
  import VoicePanel from "$lib/panels/VoicePanel.svelte";
  import GroupPanel from "$lib/panels/GroupPanel.svelte";
  import TelegramPanel from "$lib/panels/TelegramPanel.svelte";
  import MessageRouterPanel from "$lib/panels/MessageRouterPanel.svelte";
  import HistorySyncPanel from "$lib/panels/HistorySyncPanel.svelte";
  import ChatHistorySyncPanel from "$lib/panels/ChatHistorySyncPanel.svelte";
  import AddAIChatPanel from "$lib/panels/AddAIChatPanel.svelte";
  import AgentManagementPanel from "$lib/panels/AgentManagementPanel.svelte";
  import GroupManagementPanel from "$lib/panels/GroupManagementPanel.svelte";
  import SessionEventsPanel from "$lib/panels/SessionEventsPanel.svelte";
  import KnowledgeEventsPanel from "$lib/panels/KnowledgeEventsPanel.svelte";
  import PersistencePanel from "$lib/panels/PersistencePanel.svelte";
  import { estimateConversationUsage } from '$lib/tokenEstimator';
  import type { Message, Mention } from '$lib/types.js';

  // Tauri APIs - will be loaded in onMount if in Tauri environment
  let ask: any = null;
  let open: any = null;

  console.log("Full D-PC Messenger loading...");
  
  // --- STATE ---
  // Message and Mention types imported from $lib/types.ts (canonical definitions)
  const chatHistories = writable<Map<string, Message[]>>(new Map([
    ['local_ai', []]
  ]));
  
  let activeChatId = $state('local_ai');
  const activeMessages = $derived($chatHistories.get(activeChatId) ?? []);
  let chatLoadingStates = $state(new Map<string, boolean>());  // Per-chat loading state
  let chatWindow = $state<HTMLElement>();  // Bound to ChatPanel's chatWindowElement
  let chatPanelRef = $state<any>(null);      // Ref to ChatPanel for mention input delegation
  let groupPanelRef = $state<any>(null);     // Ref to GroupPanel for mention autocomplete
  let addAIChatPanelRef = $state<any>(null);         // Ref to AddAIChatPanel for open/openForAgent/handleDelete
  let agentManagementPanelRef = $state<any>(null);   // Ref to AgentManagementPanel for agent handlers
  let groupManagementPanelRef = $state<any>(null);   // Ref to GroupManagementPanel for group handlers

  // Helper to check if a specific chat is loading
  function isChatLoading(chatId: string): boolean {
    return chatLoadingStates.get(chatId) || false;
  }

  // Helper to set loading state for a specific chat
  function setChatLoading(chatId: string, loading: boolean): void {
    chatLoadingStates = new Map(chatLoadingStates).set(chatId, loading);
  }

  // Computed property - checks if current chat is loading
  let isLoading = $derived(isChatLoading(activeChatId));
  let peerInput = $state("");  // RENAMED from peerUri for clarity
  let selectedComputeHost = $state("local");  // "local" or node_id for remote inference
  let selectedRemoteModel = $state("");  // Selected model when using remote compute host
  // Voice state — owned by VoicePanel (Step 6), bound here for chat header template
  let autoTranscribeEnabled = $state(true);
  let whisperModelLoading = $state(false);
  let whisperModelLoadError = $state<string | null>(null);
  let voicePanelComp: VoicePanel | null = $state(null);

  // DPC Agent progress state — owned by AgentPanel (Step 5), bound here for ChatMessageList
  let agentProgressMessage = $state<string | null>(null);
  let agentProgressTool = $state<string | null>(null);
  let agentProgressRound = $state<number>(0);
  let agentProgressName = $state<string>('');
  let agentProgressAgentId = $state<string>('');
  // Per-round LLM speed from the llama.cpp provider (live counter beside Stop)
  let agentProgressSpeed = $state<Record<string, unknown> | null>(null);
  let agentStreamingText = $state<string>('');
  // Component ref — used to call flushAndCapture() in the AI response handler
  let agentPanelComp: AgentPanel | null = $state(null);
  // Component ref — loadOlderPage() when the reader scrolls a chat to the top
  let chatHistorySyncComp: ChatHistorySyncPanel | null = $state(null);

  // Helper: clear streaming state — delegates to AgentPanel (kept for compatibility)
  function clearAgentStreaming() {
    agentPanelComp?.flushAndCapture(); // discard captured value
  }

  // Dual provider selection (Phase 1: separate text and vision providers)
  // Managed by ProviderSelector component (extracted)
  let selectedTextProvider = $state("");  // Provider for text-only queries
  let selectedVisionProvider = $state("");  // Provider for image queries
  let selectedVoiceProvider = $state("");  // v0.13.0+: Provider for voice transcription

  // Current input text (bound to ChatPanel) — needed for real-time token estimation in SessionControls
  let currentInput = $state('');

  // Resizable chat panel state (ChatPanel manages resize; +page.svelte owns height for outer div style)
  let chatPanelHeight = $state(parseChatPanelHeight(localStorage.getItem('chatPanelHeight')));
  let windowHeight = $state(window.innerHeight);

  // Store provider selection per chat (chatId -> provider alias)
  const chatProviders = writable<Map<string, string>>(new Map());
  // The reasoning level for a chat that has no agent to store one. An agent
  // keeps its level in its own config and that path works; AI Chat (`local_ai`) is
  // an entry in `aiChats` with no agent behind it, so its selector used to write to
  // `updateAgentConfig("local_ai")` and be answered «Agent not found» inside an
  // envelope that says OK. Same shape as `chatProviders` above, on purpose.
  const chatEfforts = writable<Map<string, string>>(new Map());

  // Store AI chat metadata (chatId -> {name: string, provider: string, instruction_set_name?: string})
  const aiChats = writable<Map<string, {name: string, provider: string, instruction_set_name?: string, profile_name?: string, llm_provider?: string, compute_host?: string}>>(
    new Map([['local_ai', {name: DEFAULT_AI_CHAT_NAME, provider: '', instruction_set_name: DEFAULT_CHAT_INSTRUCTION_SET}]])
  );

  // Track which chat each AI command belongs to (commandId -> chatId).
  // Persisted to localStorage so the mapping survives page reloads / Vite HMR /
  // Tauri restarts that happen while a long-running agent query is in flight.
  // Without this, any reload between sendCommand and the response races the
  // routing logic and forces a fallback to activeChatId — see UI-1.
  const COMMAND_CHAT_MAP_KEY = 'dpc-cmd-chat-map';
  let commandToChatMap = new Map<string, string>(
    (() => {
      try {
        const raw = typeof localStorage !== 'undefined' ? localStorage.getItem(COMMAND_CHAT_MAP_KEY) : null;
        return raw ? JSON.parse(raw) as [string, string][] : [];
      } catch {
        return [];
      }
    })()
  );
  function persistCommandToChatMap() {
    try {
      if (typeof localStorage !== 'undefined') {
        localStorage.setItem(COMMAND_CHAT_MAP_KEY, JSON.stringify([...commandToChatMap.entries()]));
      }
    } catch { /* quota / privacy mode — ignore */ }
  }

  let processedMessageIds = new Set<string>();

  // Knowledge Architecture UI state
  let showContextViewer = $state(false);
  let showInstructionsEditor = $state(false);
  let showFirewallEditor = $state(false);
  let showProvidersEditor = $state(false);
  let showVoiceSettingsEditor = $state(false);
  let showBackgroundModelsEditor = $state(false);
  let showPrivacyLoggingEditor = $state(false);
  let showTelegramDiscordEditor = $state(false);
  let showNetworkSettingsEditor = $state(false);
  let showAgentBoard = $state(false);
  let showAgentMap = $state(false);
  // The Music Player window (ADR-051 D1); its audio lives in services/music.ts, so
  // closing or minimising the window, or switching chats, does not stop playback.
  let showMusicPlayer = $state(false);
  let musicPlayerMinimised = $state(false);
  // The Video Player: a stub window until the player is built.
  let showVideoPlayer = $state(false);
  // A chat bubble's "Open in player" (services/music.ts openTrackInPlayer) asks for the window.
  $effect(() => {
    if ($musicWindowRequests > 0) { showMusicPlayer = true; musicPlayerMinimised = false; }
  });
  let showCommitDialog = $state(false);
  let commitVoteError = $state("");
  let extractingChats = $state(new Set<string>());
  let showNewGroupDialog = $state(false);  // v0.19.0: group chat creation
  // showGroupInviteDialog + pendingGroupInvite moved to GroupPanel.svelte (Step 7)
  let showGroupSettingsDialog = $state(false);  // v0.19.0: group settings/members panel
  // Token tracking state (Phase 2)
  let tokenUsageMap = $state(new Map<string, {used: number, limit: number, windowUnknown?: boolean, historyTokens?: number, tokensAfterLastResponse?: number, tokensAfterLastResponseAt?: string | null, contextBreakdown?: Array<{name: string, tokens: number}> | null, contextAgent?: string, contextAgents?: Array<{name: string, tokens: number, limit: number, percent: number}> | null}>());
  let showTokenWarning = $state(false);
  let tokenWarningMessage = $state("");

  // Knowledge extraction failure state (Phase 4)
  let showExtractionFailure = $state(false);
  let extractionFailureMessage = $state("");

  // Knowledge extraction fallback state: peer refused, extraction retried locally
  let showExtractionFallback = $state(false);
  let extractionFallbackMessage = $state("");

  // Knowledge commit result notification state
  let showCommitResultToast = $state(false);
  let commitResultMessage = $state("");
  let commitResultType = $state<"info" | "error" | "warning">("info");
  // The result the toast speaks of; null when it speaks of something else.
  let toastVoteResult = $state<any>(null);

  // Model download dialog state (v0.13.5)
  // Model download state moved to ModelDownloadPanel.svelte (Step 8)

  // Agent operation toast state (v0.19.0+)
  let showAgentToast = $state(false);
  let agentToastMessage = $state("");
  let agentToastType = $state<"info" | "error" | "warning">("info");
  // Set only by a `notice_toast` (how long it stays); null means the per-type default.
  let agentToastDuration = $state<number | null>(null);

  // Add AI Chat dialog state moved to AddAIChatPanel.svelte

  // Map: AI chat ID -> backend agent_id (for agent chats)
  let agentChatToAgentId = $state<Map<string, string>>(new Map());

  // Instruction Sets state
  type InstructionSets = {
    schema_version: string;
    default: string;
    sets: Record<string, {name: string, description: string}>;
  };
  let availableInstructionSets = $state<InstructionSets | null>(null);


  // Markdown rendering toggle (with localStorage persistence)
  let enableMarkdown = $state((() => {
    const saved = localStorage.getItem('enableMarkdown');
    return saved !== null ? saved === 'true' : true; // Default: enabled
  })());

  // Save markdown preference to localStorage when changed
  $effect(() => {
    localStorage.setItem('enableMarkdown', enableMarkdown.toString());
  });

  // Sleep state (ADR-014) — derived from per-agent store, scoped by origin chat.
  // Origin = where sleep was initiated. Backend tags each event with origin
  // (group_id for group sleep, agent_id for 1:1 sleep). UI shows indicator only
  // in the chat that started the sleep, not in every other chat that happens to
  // include the same agent (S136 SLEEP-UI-SCOPE).
  let activeAgentSleep = $derived.by(() => {
    const state = $sleepAgentStates.get(activeChatId);
    if (!state) return undefined;
    return state.origin_chat_id === activeChatId ? state : undefined;
  });
  let isSleeping = $derived(activeAgentSleep?.status === 'sleeping');

  // Group-scoped sleep view — only show agents that are members of the active
  // group AND whose sleep originated from this group (not from a 1:1 chat with
  // the same agent). The global $sleepAgentStates Map is unfiltered; the
  // membership check alone leaks 1:1 sleeps into group headers (S111 +
  // S136 SLEEP-UI-SCOPE).
  let groupSleepAgents = $derived.by(() => {
    if (!activeChatId?.startsWith('group-')) return new Map();
    const group = $groupChats.get(activeChatId);
    if (!group?.agents) return new Map();
    const memberAgentIds = new Set<string>();
    for (const ids of Object.values(group.agents)) {
      for (const id of ids) memberAgentIds.add(id);
    }
    const filtered = new Map();
    for (const state of $sleepAgentStates.values()) {
      if (memberAgentIds.has(state.agent_id) && state.origin_chat_id === activeChatId) {
        filtered.set(state.agent_id, state);
      }
    }
    return filtered;
  });

  async function handleToggleSleep() {
    // A refusal (the agent is in a turn) comes back as a response, not an event;
    // without this the button press would do nothing and say nothing.
    const result: any = await sendCommand('toggle_sleep', { agent_id: activeChatId });
    const refusal = result?.status === 'error' ? result.message : '';
    if (refusal) {
      agentToastMessage = refusal;
      agentToastType = 'warning';
      showAgentToast = true;
      setTimeout(() => { showAgentToast = false; }, 5000);
    }
  }

  async function handleGroupSleep() {
    if (!activeChatId?.startsWith('group-')) return;
    const ok = await confirmAsync(
      'Run sleep for all agents in this group?\n\n' +
      'Old morning briefs will be removed from the chat and replaced with fresh ones. ' +
      'This runs the full sleep cycle for each agent (may take several minutes and tokens).',
      { kind: 'warning' }
    );
    if (!ok) return;
    sendCommand('trigger_group_sleep', { group_id: activeChatId });
  }

  // Reload history when active agent wakes up (side-effect only — isSleeping is derived above)
  $effect(() => {
    const state = $sleepStateChanged;
    const sleepMatchesActive = state && (state.agent_id === activeChatId || state.group_id === activeChatId);
    if (sleepMatchesActive) {
      if (state.status === 'awake') {
        const cmd = sendCommand('get_conversation_history', { conversation_id: state.agent_id, limit: HISTORY_PAGE_LIMIT });
        if (cmd && typeof cmd === 'object' && 'then' in cmd) (cmd as Promise<any>).then((result: any) => {
          if (result?.status === 'success' && result.messages?.length > 0) {
            chatHistories.update(map => {
              const newMap = new Map(map);
              const agentName = $agentsList?.find((a: any) => a.agent_id === state.agent_id)?.name || state.agent_id;
              let previousTimestamp: number | undefined;
              const msgs: Message[] = result.messages.map((msg: any, index: number) => {
                const mapped = mapBackendMessage(msg, {
                  index,
                  totalCount: result.messages.length,
                  identity: { agentSelfId: state.agent_id, agentSelfName: agentName, selfNodeId: $nodeStatus?.node_id || '' },
                  previousTimestamp,
                });
                previousTimestamp = mapped.timestamp;
                return mapped;
              });
              const { kept: dedupedMsgs, droppedCount, conflictCount } = dedupeMessagesById(msgs);
              if (droppedCount > 0) {
                console.warn(`[AgentWake] Dropped ${formatDedupeDrop(droppedCount, conflictCount)} in reloaded history for ${state.agent_id}`);
              }
              // The newest page: older pages and pending placeholders stay.
              newMap.set(state.agent_id, mergeReloadedPage(newMap.get(state.agent_id) || [], dedupedMsgs));
              return newMap;
            });
          }
          if (result?.status === 'success') {
            recordPageReload(state.agent_id, result, storedMessageCount(get(chatHistories).get(state.agent_id) || []));
          }
        });
      }
    }
  });

  // Whisper loading effects moved to VoicePanel.svelte (Step 6)
  // Agent progress and streaming effects moved to AgentPanel.svelte (Step 5)

  // AI chats are listed from the backend by PersistencePanel.svelte

  // Telegram message effects moved to TelegramPanel.svelte (Step 8)

  // Phase 7: Context hash tracking for "Updated" status indicators
  let currentContextHash = $state("");  // Current hash from backend (when context is saved)
  let lastSentContextHash = $state(new Map<string, string>());  // Per-conversation: last hash sent to AI
  let peerContextHashes = $state(new Map<string, string>());  // Per-peer: current hash from backend
  let lastSentPeerHashes = $state(new Map<string, Map<string, string>>());  // Per-conversation, per-peer: last hash sent

  // "Start new session?" confirmation state (#7 fix: confirm BEFORE reset)
  let showNewSessionConfirm = $state(false);
  let pendingNewSessionChatId = $state<string | null>(null);
  // Shown one after another: a second must not take the first off the screen unread.
  let sessionsNotApproved = $state.raw<{ text: string }[]>([]);

  // Connection state (Phase 2: UX improvements)
  let isConnecting = $state(false);
  let connectionError = $state("");
  let showConnectionError = $state(false);

  // UI collapse states
  let modeSectionCollapsed = $state(true);  // Mode section collapsible (collapsed by default)
  let chatHeaderCollapsed = $state(false);  // Chat header collapsible

  // Chat history loading state (prevent infinite loop)
  let loadingHistory = new Set<string>();

  // Initialize window focus tracking and notification permission (runs once on mount)
  onMount(async () => {
    // Detect if running in Tauri (official method for Tauri 2.x)
    const isTauri = typeof window !== 'undefined' && (
      (window as any).isTauri === true ||  // Tauri 2.x official detection
      !!(window as any).__TAURI__           // Fallback for older versions
    );
    console.log(`[Environment] Detected: ${isTauri ? 'Tauri' : 'Browser'} mode`);

    // Load Tauri dialog APIs if in Tauri environment
    if (isTauri) {
      // The shell loaded this page again after its process ended: say so once.
      void takePageNotice().then((notice) => { if (notice) noticeToast.set(notice); });
      try {
        const dialog = await import('@tauri-apps/plugin-dialog');
        ask = dialog.ask;
        open = dialog.open;
        console.log('[Tauri] Dialog API loaded');
      } catch (err) {
        console.error('[Tauri] Failed to load dialog API:', err);
      }
    }

    // Instruction sets load once the WebSocket is connected — see the
    // connection-gated $effect below (avoids the startup race where this
    // fired before the socket opened and logged "WebSocket not connected").

    // AI chats, Telegram chats and AI chat histories come from the backend
    // (PersistencePanel lists them on connect, ChatHistorySyncPanel loads a
    // history when its chat opens). They used to be restored here from
    // localStorage without asking the backend — see aiChatStore.ts.

    // Group chats are loaded by the WebSocket open handler (coreService.ts)
    // on every (re)connect — no eager load here (it raced the socket open).

  });

  // Load instruction sets once the backend WebSocket is connected.
  // Runs on initial connect and any reconnect; guarded so a single
  // 'connected' state doesn't trigger duplicate loads.
  let instructionsLoaded = false;
  $effect(() => {
    if ($connectionStatus === 'connected' && !instructionsLoaded) {
      instructionsLoaded = true;
      (async () => {
        try {
          const result = await sendCommand('get_instructions', {});
          if (result && result.status === 'success') {
            availableInstructionSets = result.instruction_sets;
          }
        } catch (error) {
          console.error('Failed to load instruction sets:', error);
        }
      })();
    } else if ($connectionStatus !== 'connected') {
      instructionsLoaded = false;
    }
  });

  // Reactive: Update active chat in coreService to prevent unread badges on open chats
  $effect(() => {
    setActiveChat(activeChatId);
    if (activeChatId.startsWith('group-')) {
      sendCommand('activate_group_chat', { group_id: activeChatId });
    }
    if (activeChatId.startsWith('agent_') && $connectionStatus === 'connected') {
      const reqAgentId = activeChatId;
      // sendCommand returns `boolean | Promise<any>`; connected branch is always Promise.
      (sendCommand('get_conversation_history', { conversation_id: reqAgentId, limit: HISTORY_PAGE_LIMIT }) as Promise<any>).then((result: any) => {
        if (result?.status === 'success' && result.messages?.length > 0) {
          const agentName = $agentsList?.find((a: any) => a.agent_id === reqAgentId)?.name || reqAgentId;
          chatHistories.update(map => {
            const newMap = new Map(map);
            const localHistory: any[] = newMap.get(reqAgentId) || [];
            const localById = new Map(localHistory.map((m: any) => [m.id, m]));
            let previousTimestamp: number | undefined;
            const msgs: Message[] = result.messages.map((msg: any, index: number) => {
              const local = localById.get(msg.id);
              const mapped = mapBackendMessage(msg, {
                index,
                totalCount: result.messages.length,
                identity: { agentSelfId: reqAgentId, agentSelfName: agentName, selfNodeId: $nodeStatus?.node_id || '' },
                local: local ? { thinking: local.thinking, streamingRaw: local.streamingRaw, tool_calls: local.tool_calls, speed_summary: local.speed_summary, stop_notes: local.stop_notes } : undefined,
                previousTimestamp,
              });
              previousTimestamp = mapped.timestamp;
              return mapped;
            });
            const { kept: dedupedMsgs, droppedCount, conflictCount } = dedupeMessagesById(msgs);
            if (droppedCount > 0) {
              console.warn(`[ActiveChat] Dropped ${formatDedupeDrop(droppedCount, conflictCount)} in reloaded history for ${reqAgentId}`);
            }
            // The newest page: older pages and pending placeholders stay.
            newMap.set(reqAgentId, mergeReloadedPage(localHistory, dedupedMsgs));
            return newMap;
          });
        }
        if (result?.status === 'success') {
          recordPageReload(reqAgentId, result, storedMessageCount(get(chatHistories).get(reqAgentId) || []));
        }
      }).catch(() => {});
    }
  });

  // Remember which provider a person picked, for the chat they picked it in.
  //
  // The effect below restores a selection on every chat switch; it used to have
  // nothing to restore for a chat nobody had written an entry for, and took the
  // `else` branch — silently returning the user to `default_provider`, which on
  // this machine is a paid alias at max effort. Reproduced from the log: three
  // queries on a local free model, a detour into another chat, and the very next
  // query back in the default AI Chat routed to `deepseek_flash` at `effort=max` for
  // «какое сегодня число?». The reverse direction would be harmless; this one is
  // billed.
  //
  // A handler rather than a second `$effect`, deliberately: an effect that read
  // `selectedTextProvider` and wrote `chatProviders` would feed the one below,
  // which reads `chatProviders` and writes `selectedTextProvider`. That shape has
  // already cost this file one `effect_update_depth_exceeded`.
  function rememberTextProvider(uniqueId: string) {
    const chatId = activeChatId;
    // The rule — which selections are worth storing and in what shape — lives in
    // `providerToRemember` with its tests. Which chat it belongs to is the only
    // part that needs this component.
    const entry = providerToRemember(uniqueId, $chatProviders.get(chatId));
    if (!entry) return;
    chatProviders.update(m => new Map(m).set(chatId, entry));
  }

  // Reactive: Sync provider dropdown with chat-specific provider when switching chats
  $effect(() => {
    const chatId = activeChatId;
    const selection = chatTextSelection(
      $chatProviders.get(chatId),
      untrack(() => $aiChats.get(chatId)?.compute_host),
    );
    if (selection) {
      selectedTextProvider = selection;
      // The Text list holds a peer's models only while AI Host names that peer.
      const { nodeId } = providerSelection(selection);
      if (nodeId) selectedComputeHost = nodeId;
    } else if ($availableProviders?.default_provider) {
      // The default now belongs to the one case it describes: a chat that has
      // never been given a provider. `local_ai` is a sentinel rather than an
      // alias, so it still falls here — until the person picks something, which
      // `rememberTextProvider` writes above and this branch then stops seeing.
      selectedTextProvider = `local:${$availableProviders.default_provider}`;
    }
  });

  // Knowledge commit/context/token warning effects moved to KnowledgeEventsPanel.svelte

  // Model download effects moved to ModelDownloadPanel.svelte (Step 8)
  // Session proposal/result/reset effects moved to SessionEventsPanel.svelte



  // Reactive: Check if current peer/group is connected (for enabling/disabling send controls)
  let isPeerConnected = $derived(
    activeChatId.startsWith('ai_') || activeChatId === 'local_ai'
      ? true  // AI chats don't require peer connection
      : activeChatId.startsWith('group-')
        ? true  // Group chats always allow sending — agents respond locally, peers are optional
        : ($nodeStatus?.peer_info?.some((p: any) => p.node_id === activeChatId) ?? false)
  );

  // Reactive: Check if current chat is a Telegram chat (for UI adjustments)
  let isTelegramChat = $derived(activeChatId.startsWith('telegram-'));

  // Reactive: Check if current chat is a P2P chat (not local AI, not AI chat, not Telegram, not group)
  // P2P chats are identified by node IDs like 'dpc-node-xxx'
  let isP2PChat = $derived(
    activeChatId !== 'local_ai' &&
    !activeChatId.startsWith('ai_') &&
    !activeChatId.startsWith('agent_') &&
    activeChatId !== 'default' &&
    !activeChatId.startsWith('telegram-') &&
    !activeChatId.startsWith('group-')
  );

  // Reactive: Check if current chat is an AI chat (excluding Telegram which are stored in aiChats for sidebar)
  // Telegram chats are in $aiChats for sidebar display but are NOT AI chats
  let isActuallyAIChat = $derived($aiChats.has(activeChatId) && !activeChatId.startsWith('telegram-'));
  // 2026-09-18: same test ChatPanel applies — an agent chat's vision model is
  // decided by the backend, so the header states it instead of offering it.
  let isAgentChatHeader = $derived(
    $chatProviders.get(activeChatId) === 'dpc_agent' ||
    (agentChatToAgentId.get(activeChatId) ?? activeChatId).startsWith('agent_')
  );

  // Reactive: Check if current chat is a group chat (v0.19.0)
  let isGroupChat = $derived(activeChatId.startsWith('group-'));

  // Reactive: Get current chat's token usage
  const DEFAULT_TOKEN_LIMIT = 16384; // Default limit for new AI chats (before first message)
  let currentTokenUsage = $derived(tokenUsageMap.get(activeChatId) || {used: 0, limit: 0});

  // The selected Text model of a plain AI chat: its reasoning words and its window.
  let aiChatModelRow = $derived(
    isActuallyAIChat && !isAgentChatHeader
      ? selectedModelRow(selectedTextProvider, $providersList as any[], $peerProviders as any)
      : null
  );
  let aiChatEfforts = $derived(chatEffortOptions(aiChatModelRow, $chatEfforts.get(activeChatId) || ''));
  let aiChatLimit = $derived(aiChatModelRow ? aiChatWindow(aiChatModelRow, currentTokenUsage.limit) : currentTokenUsage.limit);

  // Use effective limit (default if not yet set by backend)
  let effectiveTokenUsage = $derived({
    used: currentTokenUsage.used,
    limit: aiChatLimit > 0 ? aiChatLimit : DEFAULT_TOKEN_LIMIT,
    historyTokens: currentTokenUsage.historyTokens ?? 0,
    tokensAfterLastResponse: currentTokenUsage.tokensAfterLastResponse ?? 0,
    tokensAfterLastResponseAt: currentTokenUsage.tokensAfterLastResponseAt ?? null,
    contextBreakdown: currentTokenUsage.contextBreakdown ?? null,
    contextAgent: currentTokenUsage.contextAgent ?? '',
    contextAgents: currentTokenUsage.contextAgents ?? null,
  });

  // Reactive: Estimate token usage including current input (real-time feedback in SessionControls)
  let estimatedUsage = $derived(
    estimateConversationUsage(effectiveTokenUsage, currentInput)
  );

  // Chat history sync on chat switch moved to ChatHistorySyncPanel.svelte




  // Voice transcription effects moved to VoicePanel.svelte (Step 6)
  // historyRestored + groupHistorySynced effects moved to HistorySyncPanel.svelte (Step 8)

  // Reactive: Reset compute host if selected peer disconnects
  $effect(() => {
    if (selectedComputeHost !== "local" && $nodeStatus?.p2p_peers) {
      const isStillConnected = $nodeStatus.p2p_peers.includes(selectedComputeHost);
      if (!isStillConnected) {
        console.log(`Compute host ${selectedComputeHost} disconnected, resetting to local`);
        selectedComputeHost = "local";
        selectedRemoteModel = "";
      }
    }
  });


  // Helper: Group peers by connection strategy
  function getPeersByStrategy(peerInfo: any[] | undefined) {
    const strategyMap: Record<string, any[]> = {};

    if (!peerInfo) return strategyMap;

    for (const peer of peerInfo) {
      if (peer.strategy_used) {
        if (!strategyMap[peer.strategy_used]) {
          strategyMap[peer.strategy_used] = [];
        }
        strategyMap[peer.strategy_used].push(peer);
      }
    }

    return strategyMap;
  }

  // Helper: Format peer for tooltip display
  function formatPeerForTooltip(peer: any): string {
    let displayName = peer.name || 'Unknown';

    // Trim display name to 20 characters
    if (displayName.length > 20) {
      displayName = displayName.substring(0, 17) + '...';
    }

    // Extract node ID suffix (remove "dpc-node-" prefix)
    const nodeIdSuffix = peer.node_id.replace(/^dpc-node-/, '');

    return `${displayName} (${nodeIdSuffix})`;
  }

  // Reactive statement to compute peer counts
  let peersByStrategy = $derived(getPeersByStrategy($nodeStatus?.peer_info));

  function autoScroll() {
    setTimeout(() => {
      if (chatWindow) {
        chatWindow.scrollTop = chatWindow.scrollHeight;
      }
    }, 100);
  }

  // Scroll to bottom when switching chats (double-rAF ensures DOM is updated)
  $effect(() => {
    void activeChatId;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (chatWindow) chatWindow.scrollTop = chatWindow.scrollHeight;
    }));
  });

  // Show connection error toast when backend becomes unreachable after exhausting reconnects
  $effect(() => {
    if ($connectionStatus === 'error') {
      connectionError = "Backend unreachable — check that the service is running";
      showConnectionError = true;
    }
  });

  // The names of peers that are offline now, from the peer cache; read again when a peer comes, leaves
  // or is renamed. A failed read keeps the names already read: they are a courtesy, not a state.
  let cachedPeerRows = $state.raw<CachedPeerRow[]>([]);
  let cachedPeersKey = $derived($connectionStatus === 'connected' ? cachedNamesKey($nodeStatus) : '');
  $effect(() => {
    if (!cachedPeersKey) return;
    let current = true;
    void (async () => {
      try {
        const answer: any = await sendCommand('list_cached_peers', {});
        if (current && answer?.status === 'success' && Array.isArray(answer.peers)) cachedPeerRows = answer.peers;
      } catch (e) {
        console.warn('The names of offline peers were not read:', e);
      }
    })();
    return () => { current = false; };
  });

  // Reactive derived value that maps peer IDs to display names
  // Returns same reference when content unchanged to prevent reactive loops (FREEZE-1 fix)
  let _prevPeerDisplayNames = new Map<string, string>();
  let peerDisplayNames = $derived.by(() => {
    const names = peerDisplayNameMap({
      selfId: $nodeStatus?.node_id,
      selfName: $personalContext?.profile?.name,
      connected: $nodeStatus?.peer_info,
      cached: cachedPeerRows,
    });

    // Return same reference if content unchanged — prevents Svelte 5 reactive loop
    if (names.size === _prevPeerDisplayNames.size) {
      let same = true;
      for (const [k, v] of names) {
        if (_prevPeerDisplayNames.get(k) !== v) { same = false; break; }
      }
      if (same) return _prevPeerDisplayNames;
    }
    _prevPeerDisplayNames = names;
    return names;
  });

  function getPeerDisplayName(peerId: string): string {
    // The id stands for a node this one has never met, or whose name is not read yet
    return peerDisplayNames.get(peerId) || peerId;
  }

  // handleSendMessage moved to ChatPanel.svelte (Step 4)

  // --- PEER CONNECTION FUNCTIONS ---
  // Connection strategy: Direct TLS (if dpc:// URI) or DHT-first (if node_id)
  async function handleConnectPeer() {
    if (!peerInput.trim()) return;

    const input = peerInput.trim();
    console.log("Connecting to peer:", input);

    // Show connecting state
    isConnecting = true;
    connectionError = "";
    showConnectionError = false;

    try {
      let result;
      // Detect if input is a dpc:// URI (Direct TLS) or just a node_id (DHT-first)
      if (input.startsWith('dpc://')) {
        // Direct TLS connection (manual IP/port)
        console.log("Using Direct TLS connection");
        result = await sendCommand("connect_to_peer", { uri: input });
      } else {
        // DHT-first connection (automatic discovery)
        // Tries: DHT → Peer cache → IPv4/IPv6 direct → Hub WebRTC → Relay → Gossip
        console.log("Using DHT-first discovery strategy");
        result = await sendCommand("connect_via_dht", { node_id: input });
      }

      // Check result
      if (result && result.status === 'error') {
        connectionError = result.message || "Connection failed";
        showConnectionError = true;
      } else {
        // Success - clear input
        peerInput = "";
      }
    } catch (error: any) {
      console.error('Connection error:', error);
      connectionError = error.message || "Connection failed - check backend logs";
      showConnectionError = true;
    } finally {
      isConnecting = false;
    }
  }
  
  function handleDisconnectPeer(nodeId: string) {
    sendCommand("disconnect_from_peer", { node_id: nodeId });
    if (activeChatId === nodeId) {
      activeChatId = 'local_ai';
    }
  }
  
  // The block list is read once per connection; later changes arrive through the
  // firewall_rules_updated broadcast. The load guard lives in loadBlockedNodes, so
  // this effect depends on the connection status alone.
  $effect(() => {
    if ($connectionStatus === 'connected') {
      void loadBlockedNodes(sendCommand);
    } else {
      resetBlockedNodesLoad();
    }
  });

  // A `notice_toast` (a local engine swap): non-blocking, gone after the backend's duration.
  $effect(() => {
    const n = $noticeToast;
    if (!n) return;
    const ms = n.duration && n.duration > 0 ? n.duration : 10000;
    agentToastMessage = n.message;
    agentToastType = n.kind ?? 'info';
    agentToastDuration = ms;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; agentToastDuration = null; }, ms);
  });

  function showBlockToast(message: string, type: 'info' | 'warning' | 'error') {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, type === 'error' ? 6000 : 5000);
  }

  async function handleBlockPeer(nodeId: string) {
    const label = peerLabel(nodeId, peerDisplayNames.get(nodeId));
    const groupCount = groupsWithMember($groupChats.values(), nodeId);
    const ok = await confirmAsync(blockConfirmQuestion(label, groupCount), { kind: 'warning', title: 'Block peer' });
    if (!ok) return;
    try {
      const result: any = await blockPeer(nodeId, sendCommand);
      if (result?.status === 'success') {
        showBlockToast(blockedNotice(label, result), 'info');
        // Group membership changed on the backend; re-read the groups.
        void loadGroups();
      } else {
        showBlockToast(`Could not block ${label}: ${result?.message || 'no answer from the backend'}`, 'error');
      }
    } catch (error: any) {
      showBlockToast(`Could not block ${label}: ${error?.message || error}`, 'error');
    }
  }

  async function handleUnblockPeer(nodeId: string) {
    const label = peerLabel(nodeId, peerDisplayNames.get(nodeId));
    try {
      const result: any = await unblockPeer(nodeId, sendCommand);
      if (result?.status === 'success') {
        showBlockToast(unblockedNotice(label), 'info');
      } else {
        showBlockToast(`Could not unblock ${label}: ${result?.message || 'no answer from the backend'}`, 'error');
      }
    } catch (error: any) {
      showBlockToast(`Could not unblock ${label}: ${error?.message || error}`, 'error');
    }
  }

  function handleReconnect() {
    resetReconnection();
    connectToCoreService();
  }

  // --- Knowledge Architecture Handlers ---

  function loadPersonalContext() {
    sendCommand("get_personal_context");
    showContextViewer = true;
  }

  function openAgentBoard() {
    showAgentBoard = true;
  }

  function openInstructionsEditor() {
    showInstructionsEditor = true;
  }

  function openFirewallEditor() {
    showFirewallEditor = true;
  }

  // loadAIScopes and its 3 effects moved to ChatPanel.svelte (Step 4)

  function openProvidersEditor() {
    showProvidersEditor = true;
  }

  function openVoiceSettings() {
    showVoiceSettingsEditor = true;
  }

  function openBackgroundModels() {
    showBackgroundModelsEditor = true;
  }

  function openPrivacyLogging() {
    showPrivacyLoggingEditor = true;
  }

  function openTelegramDiscord() {
    showTelegramDiscordEditor = true;
  }

  function openNetworkSettings() {
    showNetworkSettingsEditor = true;
  }

  async function handleCommitVote(event: CustomEvent) {
    const { proposal_id, vote, comment, entries, summary } = event.detail;
    // The dialog used to close on click, before the backend answered. When a
    // vote is refused — another node's vote closed the session first — the
    // refusal went nowhere and the click looked accepted.
    if (!proposal_id) {
      commitVoteError = "";
      closeCommitDialog();
      return;
    }
    // The answer may come when another vote is on screen: its dialog shows no error of this one.
    const say = (text: string) => {
      if ($knowledgeCommitProposal?.proposal_id === proposal_id) commitVoteError = text;
    };
    let result: any;
    try {
      result = await sendCommand("vote_knowledge_commit", {
        proposal_id,
        vote,
        comment,
        entries,
        summary
      });
    } catch (err: any) {
      say(err?.message || "Vote could not be cast");
      return;
    }
    if (result === false) {
      say("Not connected to the backend — vote was not sent");
      return;
    }
    // Both keep the dialog open: a held vote is not a cast one either.
    if (result?.status === "pending" || result?.status === "error") {
      say(result.message || "Vote could not be cast");
      return;
    }
    // The last vote closes the proposal at once, and the next one may be on screen already.
    if ($knowledgeCommitProposal?.proposal_id === proposal_id) closeCommitDialog();
  }

  async function handleWithdrawProposal(event: CustomEvent) {
    const { proposal_id } = event.detail;
    const ok = await confirmAsync(
      'Withdraw this proposal? The vote ends for everyone and nothing is saved.',
      { kind: 'warning', title: 'Withdraw the proposal' },
    );
    if (!ok) return;
    let failure = "";
    try {
      const result: any = await sendCommand("withdraw_knowledge_proposal", { proposal_id });
      if (result === false) failure = "Not connected to the backend — the proposal was not withdrawn";
      else if (result?.status === "error") failure = result.message || "The proposal could not be withdrawn";
    } catch (err: any) {
      failure = err?.message || "The proposal could not be withdrawn";
    }
    if (failure && $knowledgeCommitProposal?.proposal_id === proposal_id) commitVoteError = failure;
  }

  // What the backend holds decides: this window may have been reloaded, or the backend
  // restarted, since the votes were announced.
  async function refreshOpenVotes(chatId: string) {
    if (!chatId) return;
    const asked = new Set(get(openVotes).map((v) => v.proposal.proposal_id));
    const askedSessions = new Set(get(openSessionVotes).map((v) => v.proposal.proposal_id));
    try {
      const result: any = await sendCommand("get_open_proposals", { group_id: chatId });
      if (result?.status !== "success") return;
      setVotesOfChat(chatId, selfNodeId, result.proposals ?? [], asked);
      setSessionVotesOfChat(chatId, selfNodeId, result.new_session ?? [], askedSessions);
    } catch (err) {
      console.warn("Could not read the open votes of", chatId, err);
    }
  }

  // Not before this node's id is known: without it a 1:1 vote belongs to no chat.
  const selfNodeId = $derived($nodeStatus?.node_id || '');
  $effect(() => {
    if ($connectionStatus !== 'connected' || !selfNodeId) return;
    const chat = activeChatId;
    untrack(() => { void refreshOpenVotes(chat); });
  });

  // A backend that came back holds none of the votes it had, in any chat.
  $effect(() => {
    if ($connectionStatus !== 'connected' || !selfNodeId) return;
    untrack(() => {
      const chats = new Set([
        ...get(openVotes).map((v) => chatOfProposal(v.proposal, selfNodeId)),
        ...get(openSessionVotes).map((v) => chatOfSessionVote(v.proposal, selfNodeId)),
      ]);
      chats.delete(activeChatId);
      for (const chat of chats) void refreshOpenVotes(chat);
    });
  });

  // The dialog follows the proposal on screen, whoever put it there or took it away.
  // Above the held vote's effect, which writes its text over the cleared one.
  // By the proposal and not its id: a revision keeps the id and starts without the old error.
  let voteOnScreen: unknown = null;
  $effect(() => {
    const proposal = $knowledgeCommitProposal;
    if (proposal === voteOnScreen) return;
    voteOnScreen = proposal;
    commitVoteError = "";
    showCommitDialog = !!proposal;
  });

  $effect(() => {
    const held = $knowledgeVoteStatus;
    if (!held) return;
    // Only about the proposal on screen. Written without this check, a refusal
    // raised in one group stayed up over an unrelated vote in another and told
    // its only member he could not vote in a group he is alone in. The store
    // clears correctly; the text below is a plain variable nothing reconciles,
    // so the identity has to be checked where it is written. ChatPanel gates
    // the same store on conversation_id — this is the same rule, by proposal.
    if (!voteStatusAppliesTo(held, $knowledgeCommitProposal)) return;
    if (held.status === "success") {
      // Said once: left in the store it would close the dialog opened to read it again.
      knowledgeVoteStatus.set(null);
      closeCommitDialog();
    } else {
      commitVoteError = held.message;
    }
  });

  // The vote itself stays open: the chat's notice opens it again.
  function closeCommitDialog() {
    leaveVote();
  }

  // The dialog stays open with the backend's words when an answer was not taken.
  let sessionVoteError = $state("");
  let sessionVoteShown: string | undefined;
  $effect(() => {
    const id = $sessionVoteOnScreen?.proposal.proposal_id;
    if (id === sessionVoteShown) return;
    sessionVoteShown = id;
    sessionVoteError = "";
  });

  async function sendToSessionVote(proposalId: string, send: () => Promise<any>) {
    let failure = "";
    try {
      const result: any = await send();
      if (result === false) failure = "Not connected to the backend — nothing was sent";
      else if (result?.status === "error") failure = result.message || "The backend refused it";
    } catch (err: any) {
      failure = err?.message || "The backend did not answer";
    }
    if ($sessionVoteOnScreen?.proposal.proposal_id !== proposalId) return;
    if (failure) sessionVoteError = failure;
    else leaveSessionVote();
  }

  async function handleSessionVote(event: CustomEvent) {
    const { proposal_id, vote } = event.detail;
    await sendToSessionVote(proposal_id, () => voteNewSession(proposal_id, vote));
  }

  async function handleWithdrawSession(event: CustomEvent) {
    const { proposal_id } = event.detail;
    const ok = await confirmAsync(
      'Withdraw this New Session? The vote ends for everyone and the history stays.',
      { kind: 'warning', title: 'Withdraw the New Session' },
    );
    if (ok) await sendToSessionVote(proposal_id, () => withdrawNewSession(proposal_id));
  }

  // handleCreateGroup, handleLeaveGroup, handleDeleteGroup moved to GroupManagementPanel.svelte
  async function handleCreateGroup(event: CustomEvent) { groupManagementPanelRef?.handleCreateGroup(event); }
  async function handleLeaveGroup(groupId: string): Promise<boolean> { return (await groupManagementPanelRef?.handleLeaveGroup(groupId, activeChatId)) ?? false; }
  async function handleDeleteGroup(groupId: string): Promise<boolean> { return (await groupManagementPanelRef?.handleDeleteGroup(groupId, activeChatId, ask)) ?? false; }

    // Model download dialog handlers (v0.13.5)
  // handleModelDownload + handleModelDownloadCancel moved to ModelDownloadPanel.svelte (Step 8)

  // Every Extract Knowledge button comes here. A model this machine runs gets no
  // dialog; for any other the backend answers consent_required before sending,
  // and only a yes resends the command with consent.
  // The question is a dialog with a box, not a bare confirm: a pending one holds the
  // press until the owner answers. A newer question declines the older one.
  let extractionAsk = $state<{ text: string; rememberLabel: string; conversationId: string; resolve: (d: ConsentDecision) => void } | null>(null);

  function askExtraction(conversationId: string, text: string, rememberLabel: string): Promise<ConsentDecision> {
    extractionAsk?.resolve({ proceed: false, remember: false });
    return new Promise((resolve) => { extractionAsk = { text, rememberLabel, conversationId, resolve }; });
  }

  function answerExtraction(proceed: boolean, remember: boolean) {
    const pending = extractionAsk;
    extractionAsk = null;
    pending?.resolve({ proceed, remember: proceed && remember });
  }

  async function handleEndSession(conversationId: string) {
    extractingChats = new Set(extractingChats).add(conversationId);
    // The response is read, not only the events: the backend answers a refusal
    // under an OK envelope, and a caller that ignores it leaves the button
    // disabled at "Extracting..." with no way back.
    try {
      const outcome = await requestExtraction(
        conversationId, sendCommand,
        (text, label) => askExtraction(conversationId, text, label),
        (nodeId) => getPeerDisplayName(nodeId),
      );
      if (outcome.kind !== "running") stopExtracting(conversationId);
      if (outcome.kind === "failed") {
        // A refusal also arrives as an event with the same sentence; every
        // other way out arrives only here.
        showExtractionFailure = true;
        extractionFailureMessage = outcome.message;
      }
    } catch (e) {
      // A timeout or a transport error produces no event at all.
      stopExtracting(conversationId);
      showExtractionFailure = true;
      extractionFailureMessage = (e as Error).message;
    }
  }

  // The same button while extracting: stop the model before the vote starts. A
  // cancel taken leaves the state to the pressed command, which answers
  // `cancelled` (and the knowledge_extraction_cancelled event follows); no
  // failure dialog either way, and an open vote dialog is not touched.
  async function handleCancelExtraction(conversationId: string) {
    // While the consent question is open nothing runs in the backend yet: Cancel
    // is a no to that question, so a later Yes cannot start an extraction the
    // button no longer shows (the declined press clears the state).
    if (extractionAsk?.conversationId === conversationId) {
      answerExtraction(false, false);
      return;
    }
    try {
      const outcome = cancelOutcome(await sendCommand("cancel_knowledge_extraction", { conversation_id: conversationId }));
      if (outcome.stop) stopExtracting(conversationId);
      if (outcome.message) {
        showExtractionFailure = true;
        extractionFailureMessage = outcome.message;
      }
    } catch (e) {
      showExtractionFailure = true;
      extractionFailureMessage = (e as Error).message;
    }
  }

  // untrack is load-bearing: this is called from an $effect and reads
  // extractingChats, so a tracked read makes the effect its own trigger.
  function stopExtracting(conversationId: string | null) {
    untrack(() => {
      if (!conversationId) {
        if (extractingChats.size === 0) return;
        extractingChats = new Set();
        return;
      }
      if (!extractingChats.has(conversationId)) return;
      const remaining = new Set(extractingChats);
      remaining.delete(conversationId);
      extractingChats = remaining;
    });
  }

  function chatLabel(chatId: string): string {
    if (!chatId) return '';
    if (chatId.startsWith('group-')) {
      return $groupChats?.get(chatId)?.name || 'group chat';
    }
    const agent = $agentsList?.find((a: any) => a.agent_id === chatId);
    if (agent) return agent.name || chatId;
    const aiChat = $aiChats?.get(chatId);
    if (aiChat) return aiChat.name || chatId;
    return getPeerDisplayName(chatId);
  }

  function handleNewChat(chatId: string) {
    // #7 fix: Show confirmation dialog BEFORE sending reset to backend.
    // Previously, proposeNewSession() was called immediately, archiving history
    // before the user could confirm. Now we confirm first.
    pendingNewSessionChatId = chatId;
    showNewSessionConfirm = true;
  }

  async function confirmNewSession() {
    if (pendingNewSessionChatId) {
      const result = await proposeNewSession(pendingNewSessionChatId);
      if (result?.status === 'error') {
        commitResultMessage = result.message || 'Failed to start new session';
        commitResultType = 'error';
        toastVoteResult = null;
        showCommitResultToast = true;
      } else if (result?.proposal_id) {
        // Others vote on it: the chat's notice says so from now on.
        void refreshOpenVotes(pendingNewSessionChatId);
      }
    }
    showNewSessionConfirm = false;
    pendingNewSessionChatId = null;
  }

  function cancelNewSession() {
    showNewSessionConfirm = false;
    pendingNewSessionChatId = null;
  }

  // handleAddAIChat, confirmAddAIChat, cancelAddAIChat, handleAddAgentChat, handleDeleteAIChat
  // moved to AddAIChatPanel.svelte — delegate via addAIChatPanelRef
  async function handleAddAIChat() { addAIChatPanelRef?.open(); }
  async function handleAddAgentChat() { addAIChatPanelRef?.openForAgent(); }
  async function handleDeleteAIChat(chatId: string) {
    const deleted = await addAIChatPanelRef?.handleDeleteAIChat(chatId, ask);
    if (deleted && activeChatId === deleted) activeChatId = 'local_ai';
  }

  // handleSelectAgent, handleDeleteAgent, handleLinkAgentTelegram, handleUnlinkAgentTelegram
  // moved to AgentManagementPanel.svelte — delegate via agentManagementPanelRef
  function handleSelectAgent(agentId: string) {
    agentManagementPanelRef?.handleSelectAgent(agentId, agentChatToAgentId, activeChatId);
  }
  async function handleDeleteAgent(agentId: string) {
    agentManagementPanelRef?.handleDeleteAgent(agentId, ask, activeChatId);
  }
  async function handleLinkAgentTelegram(agentId: string, config: any) {
    return agentManagementPanelRef?.handleLinkAgentTelegram(agentId, config);
  }
  async function handleUnlinkAgentTelegram(agentId: string) {
    agentManagementPanelRef?.handleUnlinkAgentTelegram(agentId);
  }
  async function handleSetAgentTelegramEnabled(agentId: string, enabled: boolean) {
    return agentManagementPanelRef?.handleSetAgentTelegramEnabled(agentId, enabled);
  }


  // execute_ai_query response moved to MessageRouterPanel.svelte (Step 8)

  // P2P, group text/file, and AI vision effects moved to MessageRouterPanel.svelte (Step 8)

  // Group invite/deletion/memberLeft effects moved to GroupPanel.svelte (Step 7)

  // handleGroupAddMember, handleGroupRemoveMember moved to GroupManagementPanel.svelte
  async function handleGroupAddMember(event: CustomEvent<{ group_id: string; node_id: string }>) { groupManagementPanelRef?.handleGroupAddMember(event); }
  async function handleGroupRemoveMember(event: CustomEvent<{ group_id: string; node_id: string }>) { groupManagementPanelRef?.handleGroupRemoveMember(event); }

</script>
<svelte:window bind:innerHeight={windowHeight} />

<main class="container">
  <div class="grid">
    <!-- Sidebar -->
    <Sidebar
      connectionStatus={$connectionStatus}
      nodeStatus={$nodeStatus}
      aiChats={$aiChats}
      unreadMessageCounts={$unreadMessageCounts}
      bind:activeChatId
      peerDisplayNames={peerDisplayNames}
      bind:peerInput
      isConnecting={isConnecting}
      peersByStrategy={peersByStrategy}
      formatPeerForTooltip={formatPeerForTooltip}
      onReconnect={handleReconnect}
      onLoginToHub={(provider) => sendCommand('login_to_hub', {provider})}
      onViewPersonalContext={loadPersonalContext}
      onOpenInstructionsEditor={openInstructionsEditor}
      onOpenFirewallEditor={openFirewallEditor}
      onOpenProvidersEditor={openProvidersEditor}
      onOpenVoiceSettings={openVoiceSettings}
      onOpenBackgroundModels={openBackgroundModels}
      onOpenPrivacyLogging={openPrivacyLogging}
      onOpenTelegramDiscord={openTelegramDiscord}
      onOpenNetwork={openNetworkSettings}
      onOpenAgentBoard={openAgentBoard}
      onOpenAgentMap={() => showAgentMap = true}
      onOpenMusicPlayer={() => { showMusicPlayer = true; musicPlayerMinimised = false; }}
      onOpenVideoPlayer={() => (showVideoPlayer = true)}
      onConnectPeer={handleConnectPeer}
      onResetUnreadCount={resetUnreadCount}
      onGetPeerDisplayName={getPeerDisplayName}
      onAddAIChat={handleAddAIChat}
      onAddAgentChat={handleAddAgentChat}
      onDeleteAIChat={handleDeleteAIChat}
      onDisconnectPeer={handleDisconnectPeer}
      onBlockPeer={handleBlockPeer}
      groupChats={$groupChats}
      onCreateGroup={() => showNewGroupDialog = true}
      agents={$agentsList}
      onSelectAgent={handleSelectAgent}
      onDeleteAgent={handleDeleteAgent}
      onLinkAgentTelegram={handleLinkAgentTelegram}
      onUnlinkAgentTelegram={handleUnlinkAgentTelegram}
      onSetAgentTelegramEnabled={handleSetAgentTelegramEnabled}
      onGetAgentModelConfig={async (agentId) => await sendCommand('get_agent_model_config', { agent_id: agentId })}
      onSaveAgentModelConfig={async (agentId, config) => { const res = await sendCommand('save_agent_model_config', { agent_id: agentId, ...config }); if (res?.status === 'error') throw new Error(res.message || 'Failed to save the agent model config'); const r = await listAgents(); if (r?.status === 'success' && r.agents) agentsList.set(r.agents); const chosenAlias = config.provider_alias; if (chosenAlias) { aiChats.update(m => { const e = m.get(agentId); if (e) { e.llm_provider = chosenAlias; } return new Map(m); }); chatProviders.update(m => m.has(agentId) ? new Map(m).set(agentId, 'dpc_agent') : m); } if (config.provider_alias) { tokenUsageMap = new Map(tokenUsageMap); const cur = tokenUsageMap.get(agentId); const answered = Number(res?.context_window) || 0; tokenUsageMap.set(agentId, { ...cur, used: cur?.used ?? 0, limit: answered, windowUnknown: answered === 0 }); } }}
    />


    <!-- Chat Panel -->
    <div class="chat-panel" style="height: {fitChatPanelHeight(chatPanelHeight, windowHeight)}px;">
      <div class="chat-header">
        <div class="chat-title-section">
          <div class="chat-title-row">
          <button
            type="button"
            class="chat-header-toggle"
            onclick={() => chatHeaderCollapsed = !chatHeaderCollapsed}
            aria-expanded={!chatHeaderCollapsed}
          >
            <h2>
              <span class="collapse-indicator">{chatHeaderCollapsed ? '▶' : '▼'}</span>
              {#if isGroupChat}
                {$groupChats.get(activeChatId)?.name || 'Group Chat'}
                <span class="group-header-meta">
                  ({$groupChats.get(activeChatId)?.members?.length || 0} members)
                  <!-- svelte-ignore a11y_click_events_have_key_events -->
                  <span
                    class="group-settings-btn"
                    role="button"
                    tabindex="0"
                    title="Group settings"
                    onclick={(e: MouseEvent) => { e.stopPropagation(); showGroupSettingsDialog = true; }}
                  >
                    settings
                  </span>
                </span>
              {:else if isActuallyAIChat}
                {$agentsList.find((a: any) => a.agent_id === activeChatId)?.name || $aiChats.get(activeChatId)?.name || 'AI Assistant'}
              {:else}
                Chat with {getPeerDisplayName(activeChatId)}
              {/if}
            </h2>
          </button>
          </div>

          <!-- Group topic display (v0.19.0) - inside title section for proper positioning -->
          {#if !chatHeaderCollapsed && isGroupChat && $groupChats.get(activeChatId)?.topic}
            <div class="group-topic">{$groupChats.get(activeChatId)?.topic}</div>
          {/if}

          {#if !chatHeaderCollapsed && isGroupChat}
            <div class="group-effort">
              <span class="group-effort-label">Reasoning:</span>
              <select
                class="group-effort-select"
                title="How hard the model reasons before answering — the field is `reasoning_effort` in the code and in DeepSeek's own API, which is why the label says Reasoning rather than Thinking. One scale for a room whose agents sit on different models: each provider maps it onto what its own model can do, so the same word can mean different depths here. Max cannot be sent to a local Ollama model at all and arrives as High. A model that reports no thinking drops every level — Off is the one value all of them accept, and it is a switch rather than an amount. Agent config keeps the room out of it: every agent answers at the level in its own config, which is the only way a room of mixed models can be set per agent."
                value={$groupChats.get(activeChatId)?.reasoning_effort || ''}
                onchange={(e: Event) => setGroupReasoningEffort(activeChatId, (e.currentTarget as HTMLSelectElement).value)}
              >
                <option value="">Agent config</option>
                <option value="off">Off</option>
                <option value="low">Low</option>
                <option value="medium">Medium</option>
                <option value="high">High</option>
                <option value="max">Max</option>
              </select>
            </div>
            <!-- ADR-049 Decision 8: the chat's kind, computed by the backend, and the local mark. -->
            <div class="group-effort" title={chatKindNote($groupChats.get(activeChatId)?.kind, $groupChats.get(activeChatId)?.roster_kind, $groupChats.get(activeChatId)?.audience)}>
              <span class="group-effort-label">{chatKindHeading($groupChats.get(activeChatId)?.kind, $groupChats.get(activeChatId)?.node_groups)}:</span>
              <GroupAudienceSelect groupId={activeChatId} className="group-effort-select" />
            </div>
            {#if chatKindNote($groupChats.get(activeChatId)?.kind, $groupChats.get(activeChatId)?.roster_kind, $groupChats.get(activeChatId)?.audience)}
              <div class="group-topic">{chatKindNote($groupChats.get(activeChatId)?.kind, $groupChats.get(activeChatId)?.roster_kind, $groupChats.get(activeChatId)?.audience)}</div>
            {/if}
          {/if}

          {#if !chatHeaderCollapsed && isActuallyAIChat && !isAgentChatHeader}
            <!-- A plain AI chat: the selected Text model's own levels (chatEffort.ts). -->
            <div class="group-effort">
              <span class="group-effort-label">Reasoning:</span>
              <select
                class="group-effort-select"
                title={aiChatEfforts.fromModel
                  ? `How hard the model reasons before answering. The levels listed are the ones ${aiChatModelRow?.alias ?? 'this model'} accepts, read from the model itself; change the Text model and the list changes with it. Model default sends nothing, so the model applies its own default. Off turns thinking off and every provider takes it. A level this chat already had that the model does not know stays on the list, marked.`
                  : "How hard the model reasons before answering. This model names no levels of its own, so the list is the shared scale and the provider folds it onto what its model can do. Model default sends nothing, so the model applies its own default. Off turns thinking off and every provider takes it."}
                value={$chatEfforts.get(activeChatId) || ''}
                onchange={(e: Event) => {
                  const level = (e.currentTarget as HTMLSelectElement).value;
                  chatEfforts.update(m => new Map(m).set(activeChatId, level));
                }}
              >
                <option value="">{aiChatEfforts.emptyLabel}</option>
                {#each aiChatEfforts.options as option (option.value)}
                  <option value={option.value}>{option.label}</option>
                {/each}
              </select>
            </div>
          {/if}

          {#if !chatHeaderCollapsed && isActuallyAIChat && isAgentChatHeader}
            <div class="group-effort">
              <span class="group-effort-label">{chatKindLabel('personal_chat')}</span>
            </div>
          {/if}

          {#if !chatHeaderCollapsed && isActuallyAIChat && isAgentChatHeader}
            <div class="group-effort">
              <span class="group-effort-label">Reasoning:</span>
              <select
                class="group-effort-select"
                title="How hard the model reasons before answering — the field is `reasoning_effort` in the code and in DeepSeek's own API, which is why the label says Reasoning rather than Thinking. One scale for a room whose agents sit on different models: each provider maps it onto what its own model can do, so the same word can mean different depths here. Max cannot be sent to a local Ollama model at all and arrives as High. A model that reports no thinking drops every level — Off is the one value all of them accept, and it is a switch rather than an amount."
                value={$chatEfforts.get(activeChatId) || ''}
                onchange={(e: Event) => {
                  // A lever over this chat, not the agent's setting: the level the
                  // agent keeps lives in the Agent <name> Configuration dialog, and the empty
                  // option is how a chat hands the choice back to it.
                  const level = (e.currentTarget as HTMLSelectElement).value;
                  chatEfforts.update(m => new Map(m).set(activeChatId, level));
                }}
              >
                <option value="">Agent config</option>
                <option value="off">Off</option>
                <option value="low">Low</option>
                <option value="medium">Medium</option>
                <option value="high">High</option>
                <option value="max">Max</option>
              </select>
            </div>
          {/if}

          <!-- Telegram bot integration status (v0.14.0+) - P2P chats only -->
          {#if isP2PChat && !chatHeaderCollapsed}
            <TelegramStatus conversationId={activeChatId} />
          {/if}
        </div>

        {#if !chatHeaderCollapsed}
          <!-- ProviderSelector: AI chats only (not Telegram) -->
          {#if isActuallyAIChat}
          <ProviderSelector
            bind:selectedComputeHost
            bind:selectedTextProvider
            onTextProviderChange={rememberTextProvider}
            bind:selectedVisionProvider
            bind:selectedVoiceProvider
            showForChatId={activeChatId}
            isAIChat={isActuallyAIChat}
            providersList={$providersList}
            peerProviders={$peerProviders}
            nodeStatus={$nodeStatus}
            defaultProviders={$defaultProviders}
            agentLlmProvider={$aiChats.get(activeChatId)?.llm_provider || ""}
            isAgentChat={isAgentChatHeader}
            agentComputeHost={$aiChats.get(activeChatId)?.compute_host || ""}
          />
          {/if}

          <!-- SessionControls: AI chats, P2P chats, and Telegram chats -->
          <SessionControls
            showForChatId={activeChatId}
            isAIChat={isActuallyAIChat}
            isPeerConnected={isPeerConnected}
            isTelegramChat={isTelegramChat}
            {isP2PChat}
            tokenUsed={effectiveTokenUsage.used}
            tokenLimit={effectiveTokenUsage.limit}
            windowUnknown={currentTokenUsage.windowUnknown ?? false}
            estimatedTokens={estimatedUsage.estimated}
            showEstimation={estimatedUsage.isEstimated}
            historyTokens={effectiveTokenUsage.historyTokens ?? 0}
            tokensAfterLastResponse={effectiveTokenUsage.tokensAfterLastResponse ?? 0}
            tokensAfterLastResponseAt={effectiveTokenUsage.tokensAfterLastResponseAt ?? null}
            contextBreakdown={effectiveTokenUsage.contextBreakdown ?? null}
            contextAgent={effectiveTokenUsage.contextAgent ?? ''}
            contextAgents={effectiveTokenUsage.contextAgents ?? null}
            messageCount={$chatHistories.get(activeChatId)?.length ?? 0}
            liveMessageCount={liveTotalFor($chatHistories.get(activeChatId)?.length ?? 0, $historyPagers.get(activeChatId))}
            bind:enableMarkdown
            isExtracting={extractingChats.has(activeChatId)}
            {isSleeping}
            sleepCurrent={activeAgentSleep?.current ?? 0}
            sleepTotal={activeAgentSleep?.total ?? 0}
            sleepPhase={activeAgentSleep?.phase ?? ''}
            sleepAgents={groupSleepAgents}
            onNewSession={handleNewChat}
            onEndSession={handleEndSession}
            onCancelExtraction={handleCancelExtraction}
            onToggleSleep={handleToggleSleep}
            onGroupSleep={handleGroupSleep}
          >
            <!-- Drawn first in SessionControls' own button row, so a person-to-person
                 header is one row of controls (Block, Auto Transcribe, New Session,
                 Extract Knowledge, Markdown), not a badge stacked over a pill. -->
            {#snippet leadingActions()}
              <!-- Block / Unblock: person-to-person chats only, folded away with the rest of the header -->
              {#if isP2PChat}
                {#if $blockedNodeIds.includes(activeChatId)}
                  <button
                    type="button"
                    class="peer-block-btn"
                    title="Unblock this peer: it may connect again, but groups and firewall rules it was removed from are not restored"
                    onclick={(e) => { logAction('unblock', activeChatId, e); handleUnblockPeer(activeChatId); }}
                  >Unblock</button>
                {:else}
                  <button
                    type="button"
                    class="peer-block-btn"
                    title="Block this peer: ends the connection, removes it from groups and deletes the firewall rules that name it"
                    onclick={(e) => { logAction('block', activeChatId, e); handleBlockPeer(activeChatId); }}
                  >Block</button>
                {/if}
              {/if}
              <!-- Auto Transcribe toggle (P2P and Telegram chats, NOT AI or group chats — groups have it in Settings) -->
              {#if !$aiChats.has(activeChatId) && activeChatId !== 'local_ai' && !activeChatId.startsWith('group-')}
                <label class="auto-transcribe-toggle" title="Automatically transcribe received voice messages">
                  <input
                    type="checkbox"
                    bind:checked={autoTranscribeEnabled}
                    onchange={() => voicePanelComp?.saveAutoTranscribeSetting()}
                    disabled={whisperModelLoading}
                  />
                  <span>Auto Transcribe</span>
                  {#if whisperModelLoading}
                    <span class="whisper-loading-indicator" title="Checking local Whisper...">⏳</span>
                  {/if}
                  {#if whisperModelLoadError}
                    <span class="whisper-error-indicator" title={whisperModelLoadError}>⚠️</span>
                  {/if}
                </label>
              {/if}
            {/snippet}
          </SessionControls>
        {/if}
      </div>

      <ChatMessageList
        messages={activeMessages}
        conversationId={activeChatId}
        bind:enableMarkdown
        bind:chatWindowElement={chatWindow}
        showTranscription={autoTranscribeEnabled}
        agentProgressMessage={agentProgressMessage}
        agentProgressTool={agentProgressTool}
        agentProgressRound={agentProgressRound}
        agentProgressName={agentProgressName}
        agentProgressAgentId={agentProgressAgentId}
        agentProgressSpeed={agentProgressSpeed}
        agentStreamingText={agentStreamingText}
        peerDisplayNames={peerDisplayNames}
        selfNodeId={$nodeStatus?.node_id || ''}
        selfName={$personalContext?.profile?.name || ''}
        onLoadOlder={(chatId, beforeInsert) => chatHistorySyncComp?.loadOlderPage(chatId, beforeInsert) ?? Promise.resolve(0)}
        onLoadArchivePage={(chatId, filename, before) => chatHistorySyncComp?.loadArchivePage(chatId, filename, before) ?? Promise.reject(new Error('Not ready yet'))}
      />

      <ChatPanel
        bind:this={chatPanelRef}
        onOpenVote={showVote}
        {activeChatId}
        {chatHistories}
        {commandToChatMap}
        {persistCommandToChatMap}
        {agentChatToAgentId}
        {aiChats}
        {chatProviders}
        {chatEfforts}
        {selectedTextProvider}
        {selectedVisionProvider}
        {selectedVoiceProvider}
        {clearAgentStreaming}
        {autoScroll}
        {setChatLoading}
        {isLoading}
        {tokenUsageMap}
        {availableInstructionSets}
        {currentContextHash}
        {lastSentContextHash}
        {peerContextHashes}
        {lastSentPeerHashes}
        {peerDisplayNames}
        {autoTranscribeEnabled}
        {whisperModelLoading}
        {groupPanelRef}
        {isSleeping}
        onEndSession={handleEndSession}
        isExtracting={extractingChats.has(activeChatId)}
        onCancelExtraction={handleCancelExtraction}
        bind:chatPanelHeight
        bind:showAgentBoard
        bind:currentInput
      />
    </div>
  </div>
</main>

<!-- AgentPanel: logic-only, manages agent progress/streaming/history effects (Step 5) -->
<AgentPanel
  bind:this={agentPanelComp}
  {activeChatId}
  {agentChatToAgentId}
  {chatHistories}
  {getPeerDisplayName}
  chatWindow={chatWindow ?? null}
  onUpdateTokenUsage={(convId, usage) => {
    tokenUsageMap = new Map(tokenUsageMap);
    tokenUsageMap.set(convId, usage);
  }}
  onAgentToast={(message, type) => {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, 3000);
  }}
  onRefreshAgents={async () => {
    try {
      const result = await listAgents();
      if (result?.status === 'success' && result.agents) {
        agentsList.set(result.agents);
      }
    } catch (error) {
      console.error('Failed to refresh agents list:', error);
    }
  }}
  bind:agentProgressMessage
  bind:agentProgressTool
  bind:agentProgressRound
  bind:agentProgressName
  bind:agentProgressAgentId
  bind:agentProgressSpeed
  bind:agentStreamingText
/>

<!-- VoicePanel: logic-only, manages whisper loading + transcription effects (Step 6) -->
<VoicePanel
  bind:this={voicePanelComp}
  {activeChatId}
  {aiChats}
  {chatHistories}
  bind:autoTranscribeEnabled
  bind:whisperModelLoading
  bind:whisperModelLoadError
/>

<!-- TelegramPanel: logic-only, handles incoming Telegram message events (Step 8) -->
<TelegramPanel {aiChats} {chatHistories} />

<!-- MessageRouterPanel: logic-only, routes P2P/group/vision/AI-query messages to chatHistories (Step 8) -->
<MessageRouterPanel
  {activeChatId}
  {chatHistories}
  chatWindow={chatWindow ?? null}
  {processedMessageIds}
  {commandToChatMap}
  {persistCommandToChatMap}
  {currentContextHash}
  {aiChats}
  {agentChatToAgentId}
  onSetChatLoading={setChatLoading}
  onUpdateTokenUsage={(chatId, usage) => {
    tokenUsageMap = new Map(tokenUsageMap);
    tokenUsageMap.set(chatId, usage);
  }}
  onUpdateContextBreakdown={(chatId, breakdown) => {
    tokenUsageMap = new Map(tokenUsageMap);
    const existing = tokenUsageMap.get(chatId) || { used: 0, limit: 0 };
    tokenUsageMap.set(chatId, { ...existing, contextBreakdown: breakdown });
  }}
  onMarkContextSent={(chatId, hash) => {
    lastSentContextHash = new Map(lastSentContextHash);
    lastSentContextHash.set(chatId, hash);
  }}
  onAgentToast={(message, type) => {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, 7000);
  }}
  getStreamingText={() => agentPanelComp?.flushAndCapture() ?? ''}
/>

<!-- ModelDownloadPanel: model download dialog + effects (Step 8) -->
<ModelDownloadPanel />

<!-- ShellApprovalDialog: ADR-030 v2 — floating approval cards for Tier 1
     shell commands. Subscribes to pendingShellApprovals store fed by
     coreService.ts shell_approval_request WS handler. -->
<ShellApprovalDialog />

<ExtractionConsentDialog question={extractionAsk} onAnswer={answerExtraction} />

<!-- ChatHistorySyncPanel: loads history from backend when switching to peer/agent/group chat (Step 8) -->
<ChatHistorySyncPanel
  bind:this={chatHistorySyncComp}
  {activeChatId}
  {chatHistories}
  {loadingHistory}
  {processedMessageIds}
  chatWindow={chatWindow}
  {getPeerDisplayName}
  selfNodeId={$nodeStatus?.node_id || ''}
  onUpdateTokenUsage={(chatId, usage) => {
    tokenUsageMap = new Map(tokenUsageMap);
    tokenUsageMap.set(chatId, usage);
  }}
  hasTokenUsage={(chatId) => tokenUsageMap.has(chatId)}
/>

<!-- HistorySyncPanel: handles $historyRestored and $groupHistorySynced effects (Step 8) -->
<HistorySyncPanel
  {activeChatId}
  {chatHistories}
  chatWindow={chatWindow ?? null}
  {processedMessageIds}
  {getPeerDisplayName}
  selfNodeId={$nodeStatus?.node_id || ''}
  onAgentToast={(message, type) => {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, 3000);
  }}
/>

<!-- Knowledge Architecture UI Components -->
<ScheduleApprovalDialog />

<!-- FileApprovalDialog: incoming files waiting for an answer, one card per message.
     Subscribes to openFileOffers, fed by coreService.ts. -->
<FileApprovalDialog
  nameOf={(id) => peerDisplayNames.get(id)}
  groupNameOf={(id) => $groupChats.get(id)?.name}
  onNotice={showBlockToast}
/>

<KnowledgeCommitDialog
  bind:open={showCommitDialog}
  proposal={$knowledgeCommitProposal}
  sourceChat={$knowledgeCommitProposal ? chatLabel(chatOfProposal($knowledgeCommitProposal, $nodeStatus?.node_id || '')) : ''}
  votes={$openVotes.find((v) => v.proposal.proposal_id === $knowledgeCommitProposal?.proposal_id)?.votes ?? {}}
  nameOf={getPeerDisplayName}
  voteError={commitVoteError}
  selfNodeId={$nodeStatus?.node_id || ''}
  on:vote={handleCommitVote}
  on:withdraw={handleWithdrawProposal}
  on:close={closeCommitDialog}
/>

<NewSessionDialog
  vote={$sessionVoteOnScreen}
  chat={$sessionVoteOnScreen ? chatLabel(chatOfSessionVote($sessionVoteOnScreen.proposal, selfNodeId)) : ''}
  {selfNodeId}
  nameOf={(id) => voterName(id, '', getPeerDisplayName)}
  error={sessionVoteError}
  on:vote={handleSessionVote}
  on:withdraw={handleWithdrawSession}
  on:close={leaveSessionVote}
/>

<!-- New Group Dialog (v0.19.0) -->
<NewGroupDialog
  bind:open={showNewGroupDialog}
  connectedPeers={($nodeStatus?.peer_info || []).map((p: any) => ({ node_id: p.node_id, name: p.name || p.node_id }))}
  on:create={handleCreateGroup}
  on:cancel={() => showNewGroupDialog = false}
/>

<!-- GroupPanel: group invite/deletion/memberLeft effects + mention autocomplete (Steps 7 & 8) -->
<GroupPanel
  bind:this={groupPanelRef}
  {activeChatId}
  {chatHistories}
  {peerDisplayNames}
  getCurrentInput={() => chatPanelRef?.getInputValue() ?? ''}
  onSetCurrentInput={(val) => chatPanelRef?.setInputValue(val)}
  onSetActiveChatId={(id) => { activeChatId = id; }}
  onAgentToast={(message, type) => {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, 4000);
  }}
/>

<!-- Group Settings Dialog (v0.19.0) -->
<GroupSettingsDialog
  bind:open={showGroupSettingsDialog}
  group={isGroupChat ? $groupChats.get(activeChatId) ?? null : null}
  selfNodeId={$nodeStatus?.node_id || ''}
  connectedPeers={($nodeStatus?.peer_info || []).map((p: any) => ({ node_id: p.node_id, name: p.name || p.node_id }))}
  peerDisplayNames={peerDisplayNames}
  offlineMembers={isGroupChat ? offlineMembersOf($groupChats.get(activeChatId)?.members, $nodeStatus) : []}
  nodeAgents={$agentsList.map((a: any) => ({ agent_id: a.agent_id, name: a.name, provider_alias: a.provider_alias }))}
  {autoTranscribeEnabled}
  {whisperModelLoading}
  on:addMember={handleGroupAddMember}
  on:removeMember={handleGroupRemoveMember}
  on:leaveGroup={async (e) => { if (await handleLeaveGroup(e.detail.group_id)) showGroupSettingsDialog = false; }}
  on:deleteGroup={async (e) => { if (await handleDeleteGroup(e.detail.group_id)) showGroupSettingsDialog = false; }}
  on:toggleAutoTranscribe={() => { autoTranscribeEnabled = !autoTranscribeEnabled; voicePanelComp?.saveAutoTranscribeSetting(); }}
  on:updateAgents={async (e) => {
    // The store learns the change from the group_updated event the command sends,
    // with its agent names and version; a local copy here would carry neither.
    await sendCommand('set_group_agents', { group_id: e.detail.group_id, agent_ids: e.detail.agent_ids });
  }}
/>

<ContextViewer
  bind:open={showContextViewer}
  context={$personalContext}
  on:close={() => showContextViewer = false}
/>


<InstructionsEditor
  bind:open={showInstructionsEditor}
  on:close={() => showInstructionsEditor = false}
/>

<FirewallEditor
  bind:open={showFirewallEditor}
  on:close={() => showFirewallEditor = false}
/>

<ProvidersEditor
  bind:open={showProvidersEditor}
  on:close={() => showProvidersEditor = false}
/>

<VoiceSettingsEditor
  bind:open={showVoiceSettingsEditor}
  on:close={() => showVoiceSettingsEditor = false}
/>

<BackgroundModelsSettingsEditor
  bind:open={showBackgroundModelsEditor}
  on:close={() => showBackgroundModelsEditor = false}
/>

<PrivacyLoggingSettingsEditor
  bind:open={showPrivacyLoggingEditor}
  on:close={() => showPrivacyLoggingEditor = false}
/>

<TelegramDiscordSettingsEditor
  bind:open={showTelegramDiscordEditor}
  on:close={() => showTelegramDiscordEditor = false}
/>

<NetworkSettingsEditor
  bind:open={showNetworkSettingsEditor}
  on:close={() => showNetworkSettingsEditor = false}
/>

<AgentMap bind:open={showAgentMap} />

<MusicPlayer bind:open={showMusicPlayer} bind:minimised={musicPlayerMinimised} />
<VideoPlayer bind:open={showVideoPlayer} />

<!-- Token Warning Toast (Phase 2) -->
{#if showTokenWarning}
  <Toast
    message={tokenWarningMessage}
    type="warning"
    duration={10000}
    dismissible={true}
    onDismiss={() => {
      showTokenWarning = false;
      tokenWarning.set(null);
    }}
  />
{/if}

<!-- Knowledge Extraction Failure Toast (Phase 4) -->
{#if showExtractionFailure}
  <Toast
    message={extractionFailureMessage}
    type="error"
    duration={8000}
    dismissible={true}
    onDismiss={() => {
      showExtractionFailure = false;
      extractionFailure.set(null);
    }}
  />
{/if}

<!-- Knowledge Extraction Fallback Toast (peer refused, retried locally) -->
{#if showExtractionFallback}
  <Toast
    message={extractionFallbackMessage}
    type="warning"
    duration={8000}
    dismissible={true}
    onDismiss={() => {
      showExtractionFallback = false;
      extractionFallback.set(null);
    }}
  />
{/if}

<!-- Knowledge Commit Result Toast -->
{#if showCommitResultToast}
  <Toast
    message={commitResultMessage}
    type={commitResultType}
    duration={6000}
    dismissible={true}
    onDismiss={() => {
      showCommitResultToast = false;
    }}
    onClick={() => {
      if (toastVoteResult) showResult(toastVoteResult);
      showCommitResultToast = false;
    }}
  />
{/if}

<!-- Stays until it is closed: whoever asked may be away when the vote ends. -->
{#key sessionsNotApproved[0]}
  {#if sessionsNotApproved.length}
    <Toast
      message={sessionsNotApproved[0].text}
      type="warning"
      duration={0}
      dismissible={true}
      onDismiss={() => { sessionsNotApproved = sessionsNotApproved.slice(1); }}
    />
  {/if}
{/key}

<!-- Clear messages after knowledge extraction? -->
<!-- Start new session? Confirm BEFORE reset (#7 fix) -->
{#if showNewSessionConfirm}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div class="confirm-overlay" role="dialog" aria-modal="true" aria-label="New session?">
    <div class="confirm-dialog">
      <!-- local_ai and 1:1 peer chats keep no history on disk: nothing to archive. -->
      <p>{pendingNewSessionChatId === 'local_ai' || pendingNewSessionChatId?.startsWith('dpc-node-')
        ? 'Start new session? Current history will be cleared and not saved.'
        : 'Start new session? Current history will be archived.'}</p>
      <div class="confirm-actions">
        <button class="btn-confirm-yes" onclick={(e) => { logAction('confirm_start_session', pendingNewSessionChatId, e); confirmNewSession(); }}>
          Yes, new session
        </button>
        <button class="btn-confirm-no" onclick={(e) => { logAction('cancel_start_session', pendingNewSessionChatId, e); cancelNewSession(); }}>
          Cancel
        </button>
      </div>
    </div>
  </div>
{/if}

<!-- Connection Error Toast -->
{#if showConnectionError}
  <Toast
    message={connectionError}
    type="error"
    duration={8000}
    dismissible={true}
    onDismiss={() => {
      showConnectionError = false;
      connectionError = "";
    }}
  />
{/if}


<!-- Agent Operation Toast (v0.19.0+) -->
{#if showAgentToast}
  <Toast
    message={agentToastMessage}
    type={agentToastType}
    duration={agentToastDuration ?? (agentToastType === 'error' ? 5000 : 3000)}
  />
{/if}

<!-- ComfyUI Job Failed Toast -->
<ComfyUIFailureToast />

<!-- Vote Result Details Dialog -->
<VoteResultDialog
  result={$resultOnScreen as any}
  open={$resultOnScreen !== null}
  nameOf={getPeerDisplayName}
  selfNodeId={$nodeStatus?.node_id || ''}
  on:close={leaveResult}
/>

<!-- AddAIChatPanel: Add AI Chat dialog + handlers (Step 8) -->
<AddAIChatPanel
  bind:this={addAIChatPanelRef}
  {aiChats}
  {chatHistories}
  {chatProviders}
  {availableInstructionSets}
  onSetActiveChatId={(id) => { activeChatId = id; }}
  onSetAgentChatToAgentId={(chatId, agentId) => { agentChatToAgentId.set(chatId, agentId); agentChatToAgentId = new Map(agentChatToAgentId); }}
  onAgentToast={(message, type) => {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, 3000);
  }}
/>

<!-- GroupManagementPanel: group create/leave/delete/member handlers (Step 8) -->
<GroupManagementPanel
  bind:this={groupManagementPanelRef}
  {chatHistories}
  onSetActiveChatId={(id) => { activeChatId = id; }}
  onCloseNewGroupDialog={() => { showNewGroupDialog = false; }}
/>

<!-- PersistencePanel: lists AI chats + Telegram chats from the backend, one-time import of the old localStorage copy -->
<PersistencePanel {aiChats} {chatProviders} />

<!-- KnowledgeEventsPanel: commit/token/extraction/context hash events -->
<KnowledgeEventsPanel
  onOpenCommitDialog={(conversationId) => { stopExtracting(conversationId); }}
  onUpdateTokenUsage={(convId, usage) => {
    tokenUsageMap = new Map(tokenUsageMap);
    tokenUsageMap.set(convId, usage);
  }}
  onShowTokenWarning={(message) => {
    showTokenWarning = true;
    tokenWarningMessage = message;
  }}
  onShowExtractionFailure={(message, conversationId) => {
    showExtractionFailure = true;
    extractionFailureMessage = message;
    stopExtracting(conversationId);
    // A proposal can be announced and then refused a few milliseconds later.
    // A dialog left standing over it takes votes on a proposal no vote was
    // opened for, and the backend answers every one of them "Proposal not found".
    // A press refused because the vote is still open comes here too, so the backend is
    // asked which of the two it was.
    const chat = conversationId || $knowledgeCommitProposal?.conversation_id;
    if (chat) void refreshOpenVotes(chat);
  }}
  onExtractionCancelled={(conversationId) => stopExtracting(conversationId)}
  onShowExtractionFallback={(message, conversationId) => {
    showExtractionFallback = true;
    extractionFallbackMessage = message;
  }}
  onShowCommitResult={(message, type, result) => {
    commitResultMessage = message;
    commitResultType = type;
    // The full Voting Results dialog opens by itself (openVotes.ts): a toast
    // alone loses the result of whoever did not click it in time. While
    // another vote is being read it waits for that dialog to close.
    toastVoteResult = result;
    showCommitResultToast = true;
  }}
  onUpdateContextHash={(hash) => { currentContextHash = hash; }}
  onUpdatePeerContextHash={(nodeId, hash) => {
    peerContextHashes = new Map(peerContextHashes);
    peerContextHashes.set(nodeId, hash);
  }}
/>

<!-- SessionEventsPanel: session proposal/result/reset effects -->
<SessionEventsPanel
  {chatHistories}
  {getPeerDisplayName}
  onNotApproved={(message, conversationId) => { sessionsNotApproved = [...sessionsNotApproved, { text: `${chatLabel(conversationId)}: ${message}` }]; }}
  onConversationReset={(_convId, clear) => {
    // Auto-clear without confirm dialog.
    // User already confirmed via New Session dialog (Dialog 2).
    // Extraction no longer sends conversation_reset (commit c98debc).
    clear();
  }}
  onClearStateForConversation={(convId) => {
    resetPager(convId);
    void chatHistorySyncComp?.refreshPager(convId);
    tokenUsageMap = new Map(tokenUsageMap);
    tokenUsageMap.delete(convId);
    lastSentContextHash = new Map(lastSentContextHash);
    lastSentContextHash.delete(convId);
    lastSentPeerHashes = new Map(lastSentPeerHashes);
    lastSentPeerHashes.delete(convId);
  }}
/>

<!-- AgentManagementPanel: agent select/delete/Telegram-link handlers (Step 8) -->
<AgentManagementPanel
  bind:this={agentManagementPanelRef}
  {aiChats}
  {chatHistories}
  {chatProviders}
  onSetActiveChatId={(id) => { activeChatId = id; }}
  onSetSelectedComputeHost={(host) => { selectedComputeHost = host; }}
  onSetAgentChatToAgentId={(chatId, agentId) => { agentChatToAgentId.set(chatId, agentId); agentChatToAgentId = new Map(agentChatToAgentId); }}
  onAgentToast={(message, type) => {
    agentToastMessage = message;
    agentToastType = type;
    showAgentToast = true;
    setTimeout(() => { showAgentToast = false; }, type === 'error' ? 5000 : 3000);
  }}
/>

<style>
  .confirm-overlay {
    position: fixed;
    inset: 0;
    background: rgba(0,0,0,0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 9000;
  }

  .confirm-dialog {
    background: #1e1e2e;
    border: 1px solid #45475a;
    border-radius: 10px;
    padding: 1.5rem 2rem;
    box-shadow: 0 8px 32px rgba(0,0,0,0.4);
    text-align: center;
    min-width: 280px;
  }

  .confirm-dialog p {
    margin: 0 0 1.25rem;
    color: #cdd6f4;
    font-size: 1rem;
  }

  .confirm-actions {
    display: flex;
    gap: 0.75rem;
    justify-content: center;
  }

  .btn-confirm-yes {
    padding: 0.5rem 1.25rem;
    background: #f44336;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.9rem;
    cursor: pointer;
  }

  .btn-confirm-yes:hover { background: #d32f2f; }

  .btn-confirm-no {
    padding: 0.5rem 1.25rem;
    background: #4caf50;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.9rem;
    cursor: pointer;
  }

  .btn-confirm-no:hover { background: #388e3c; }

  .container {
    padding: 1.5rem;
    width: auto;
    margin: 0 auto;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    overflow-x: hidden; /* Prevent horizontal overflow */
    max-width: 100vw; /* Constrain to viewport width */
    box-sizing: border-box;
  }

  .grid {
    display: grid;
    grid-template-columns: 380px 1fr;
    gap: 1.5rem;
    overflow-x: hidden; /* Prevent horizontal overflow */
    max-width: 100%; /* Constrain to parent width */
  }
  
  @media (max-width: 968px) {
    .grid { grid-template-columns: 1fr; }
  }

  h2 {
    margin: 0 0 0.75rem 0;
    font-size: 1.1rem;
    border-bottom: 1px solid #eee;
    padding-bottom: 0.5rem;
  }

  
  .chat-panel {
    background: white;
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    display: flex;
    flex-direction: column;
    /* Height is set via inline style */
    min-height: 300px;
    overflow-x: hidden; /* Prevent horizontal overflow */
    max-width: 100%; /* Constrain to parent width */
  }
  
  .chat-header {
    display: flex;
    flex-wrap: wrap;  /* Wrap left/right sections when they don't fit */
    justify-content: space-between;
    align-items: center;
    gap: 0.75rem;  /* Add spacing between wrapped items */
    padding: 1rem;
    border-bottom: 1px solid #eee;
  }

  .chat-title-section {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    flex: 1 1 auto;  /* Allow to shrink/grow, wrap when doesn't fit */
    min-width: 0;  /* Allow shrinking below content size */
  }

  .chat-header h2 {
    margin: 0;
    border: none;
    padding: 0;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    /* A peer title carries the full node id: let it break rather than run under the controls. */
    overflow-wrap: anywhere;
  }

  .chat-header-toggle {
    width: 100%;
    text-align: left;
    cursor: pointer;
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    color: inherit;
    transition: opacity 0.2s ease;
  }

  .chat-header-toggle:hover {
    opacity: 0.7;
  }

  .group-header-meta {
    font-size: 0.7em;
    color: #888;
    font-weight: 400;
    margin-left: 0.3em;
  }

  .chat-title-row {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    min-width: 0;
  }

  /* Block and Auto Transcribe sit in SessionControls' .chat-actions row (flex,
     align-items: center, wrap). They take the buttons' metrics (0.9rem text,
     6px radius, 1rem side padding) and stretch to the row's height. Block is a
     button like its neighbours, so their padding less its 1px border gives it
     the same height. Auto Transcribe is a label in the body font, whose
     line-height differs per engine and font, so it keeps less vertical padding
     than the buttons: it never sets the row's height, the buttons do, and the
     stretch brings it up to theirs. */
  .peer-block-btn {
    flex: 0 0 auto;
    align-self: stretch;
    box-sizing: border-box;
    padding: calc(0.6rem - 1px) 1rem;
    background: #fff3cd;
    color: #856404;
    font-size: 0.9rem;
    font-weight: 500;
    white-space: nowrap;
    border: 1px solid #ffc107;
    border-radius: 6px;
    cursor: pointer;
  }

  .peer-block-btn:hover {
    background: #ffebee;
    color: #dc3545;
    border-color: #dc3545;
  }

  .group-settings-btn {
    cursor: pointer;
    color: #89b4fa;
    margin-left: 0.4em;
    text-decoration: underline;
    font-size: 0.95em;
  }

  .group-settings-btn:hover {
    color: #74c7ec;
  }

  .group-topic {
    font-size: 0.85rem;
    color: #aaa;
    padding: 0.2rem 0.8rem;
    font-style: italic;
  }

  .group-effort {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    padding: 0.1rem 0.8rem 0.3rem;
    font-size: 0.8rem;
  }
  .group-effort-label {
    color: #89b4fa;
    font-weight: 600;
  }
  .group-effort-select {
    font-size: 0.8rem;
    color: #ddd;
    border: 1px solid #444;
    border-radius: 3px;
    padding: 1px 4px;
    padding-right: 18px;
    cursor: pointer;
    /* WebKitGTK (Linux) paints its light GTK menulist unless native appearance
       is dropped; background-color, not the shorthand, keeps the arrow image. */
    color-scheme: dark;
    -webkit-appearance: none;
    appearance: none;
    background-color: #2a2a2a;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6'%3E%3Cpath d='M0 0l5 6 5-6z' fill='%23aaa'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 5px center;
  }

  .collapse-indicator {
    font-size: 0.8em;
    color: #666;
    transition: transform 0.2s ease;
    display: inline-block;
    min-width: 1em;
  }

  /* Auto Transcribe Toggle (v0.13.2+) */
  .auto-transcribe-toggle {
    display: flex;
    flex: 0 0 auto;
    align-self: stretch;
    box-sizing: border-box;
    align-items: center;
    gap: 0.5rem;
    font-size: 0.9rem;
    color: #555;
    cursor: pointer;
    padding: 0.3rem 1rem;
    border: 1px solid transparent;
    background: #f5f5f5;
    border-radius: 6px;
    transition: all 0.2s ease;
    user-select: none;
  }

  .auto-transcribe-toggle:hover {
    background: #e8e8e8;
  }

  .auto-transcribe-toggle input[type="checkbox"] {
    cursor: pointer;
    width: 16px;
    height: 16px;
    margin: 0;
  }

  .auto-transcribe-toggle span {
    font-weight: 500;
    white-space: nowrap;
  }

  /* Whisper model loading indicator (v0.13.3+) */
  .whisper-loading-indicator {
    font-size: 14px;
  }

  .whisper-error-indicator {
    font-size: 14px;
    color: #ff9800;
  }

</style>