<!-- Sidebar.svelte - Extracted sidebar navigation and connection management -->
<!-- Displays connection status, node info, peer list, chat list, and action buttons -->

<script lang="ts">
  import { providerAccounts, getProviderBalances, sendCommand } from '$lib/coreService';
  import {
    cachedPeerLines,
    cachedPeerName,
    cachedPeerSeen,
    cachedPeersRemoveAllQuestion,
    type CachedPeerRow,
  } from '$lib/utils/cachedPeers';
  import { copyText } from '$lib/utils/clipboard';
  import { peerRowLabel } from '$lib/utils/peerRowLabel';
  import { codeLabel, peerCodeTitle, windowCommit, windowMismatch, type RunningCode } from '$lib/utils/runningCode';
  import { buildAgentModelConfigPayload } from '$lib/agentModelConfig';
  import { accountLevel, formatQuotaLine, providerTypeLabel } from './inferenceSharing';
  import { agentTurns } from '$lib/services/agents';
  import { agentHostDisplay, heldModelLabel, missingModelBadge, type HostPeer } from './agentComputeHost';
  import { compactionOffLine, computeHostNote, modelRoute, optionWithRoute, routeForAlias } from './agentModelRoute';
  import { BURST_QUIET_DEFAULT_SECONDS, BURST_QUIET_MAX_SECONDS, burstQuietFromAgent, burstQuietToSend } from '$lib/utils/burstQuiet';
  import { ownerUserIdFromAgent, ownerUserIdToSend } from '$lib/utils/telegramOwner';
  import { agentStatusLine, buttonSummary, chatNamer } from '$lib/utils/agentMap';
  import { musicButtonSummary, musicPlayback } from '$lib/services/music';
  import MarqueeText from './MarqueeText.svelte';
  import { logAction } from '$lib/utils/actionLog';

  // Account balance rows (one per DeepSeek/NeuralDeep/... account, 2026-09-28
  // — was a single hard-coded DeepSeek pill with no provider name). Level
  // colours the left border the same way the old pill did; a subscription
  // account's wallet is not debited, so its level comes from the quota
  // instead (accountLevel), never from the wallet number.
  let balanceRows = $derived.by(() => {
    return $providerAccounts.map((row) => {
      const balance = row.result?.balance;
      const info = balance?.balance_infos?.[0];
      const label = row.label || providerTypeLabel(row.provider_type);
      const quotaLine = balance ? formatQuotaLine(balance) : '';
      return {
        account: row.account,
        label,
        aliases: row.aliases,
        currency: info?.currency ?? null,
        total: info?.total_balance ?? null,
        level: accountLevel(balance),
        quotaLine,
      };
    });
  });

  // State for Telegram linking dialog
  let showTelegramLinkDialog = $state(false);
  let linkingAgentId = $state('');
  let linkErrorMessage = $state('');

  // State for Agent Model Config popup
  let showModelConfigPopup = $state(false);
  let modelConfigAgentId = $state('');
  let modelConfigProviderAlias = $state('');
  let modelConfigSleepProvider = $state('');
  let modelConfigSnapshotProvider = $state('');
  let modelConfigSnapshotThreshold = $state<number>(8000);
  // ResearchLimitGuard's limit for this agent (research_limit_rounds; default 15).
  let modelConfigResearchLimit = $state<number | string>(15);
  let modelConfigCompactionEnabled = $state<boolean>(false);
  let modelConfigCompactionProvider = $state('');
  let modelConfigCompactionThreshold = $state<number>(0.8);
  let modelConfigProvidersList = $state<{alias: string, model: string, type: string, is_remote?: boolean, peer_id?: string, route?: string, provider_kind?: string, host_scope?: string, supports_vision?: boolean, supports_voice?: boolean}[]>([]);
  // The agent's own Voice model ('' = the node's global one), and what the global
  // one is, for the "Default (global)" option to name.
  let modelConfigVoiceProvider = $state('');
  let modelConfigGlobalVoice = $state('');
  // Voice runs on this node: a peer's row is never offered.
  let modelConfigVoiceRows = $derived(modelConfigProvidersList.filter(p => !p.is_remote && p.supports_voice));
  let modelConfigSaving = $state(false);
  let modelConfigError = $state('');
  let modelConfigReasoningEffort = $state('');
  // The words belong to the model picked above, so the sentence follows the dropdown.
  const FLEET_EFFORTS = ['low', 'medium', 'high', 'max'];

  // The words the model picked above will actually take. A level already stored
  // for this agent stays on the list even when the model does not know it, so
  // opening the dialog cannot silently clear a setting.
  let modelConfigEffortOptions = $derived.by(() => {
    const known = modelConfigEffortWords?.words;
    const base = known ?? FLEET_EFFORTS;
    const current = modelConfigReasoningEffort;
    const words = current && current !== 'off' && !base.includes(current)
      ? [...base, current]
      : base;
    return words.map((w) => ({
      value: w,
      label:
        w.charAt(0).toUpperCase() + w.slice(1) +
        (known && w === modelConfigEffortWords?.default ? ' — default for this model' : '') +
        (known && !known.includes(w) ? ' — not in this model' : ''),
    }));
  });

  let modelConfigEffortWords = $derived.by(() => {
    const row: any = modelConfigProvidersList.find(p => p.alias === modelConfigProviderAlias);
    return row?.reasoning_words
      ? { words: row.reasoning_words as string[], default: row.reasoning_default as string | null }
      : null;
  });
  // The node the agent's Main LLM runs on (its stored `compute_host`; '' = this node)
  // and the aliases the dialog opened with. A peer's models are in no list while the
  // peer is offline, so these are what keep the dropdowns from going empty.
  let modelConfigComputeHost = $state('');
  let modelConfigLoaded = $state({ main: '', sleep: '', snapshot: '', compaction: '' });
  // Names of peers that are not connected now, from the peer cache; only read to
  // name a host. Whether a host is connected comes from the status alone.
  let knownPeerRows = $state<HostPeer[]>([]);
  let modelConfigRetrievalVector = $state<'native' | 'grafeo'>('native');
  let modelConfigRetrievalText = $state<'native' | 'grafeo'>('native');

  // All available agent event types (mirrors EVENT_EMOJIS in agent_telegram_bridge.py)
  const ALL_EVENT_TYPES: { key: string; label: string }[] = [
    { key: 'task_started',              label: 'Task Started' },
    { key: 'task_completed',            label: 'Task Completed' },
    { key: 'task_failed',               label: 'Task Failed' },
    { key: 'task_scheduled',            label: 'Task Scheduled' },
    { key: 'agent_message',             label: 'Agent Message' },
    { key: 'agent_started',             label: 'Agent Started' },
    { key: 'agent_stopped',             label: 'Agent Stopped' },
    { key: 'tool_executed',             label: 'Tool Executed' },
    { key: 'budget_warning',            label: 'Budget Warning' },
    { key: 'rate_limit_hit',            label: 'Rate Limit Hit' },
    { key: 'code_modified',             label: 'Code Modified' },
    { key: 'knowledge_updated',         label: 'Knowledge Updated' },
    { key: 'identity_updated',          label: 'Identity Updated' },
    { key: 'scratchpad_updated',        label: 'Scratchpad Updated' },
    { key: 'sleep_state_changed',       label: 'Sleep Events' },
  ];
  const DEFAULT_EVENT_FILTER = 'task_started,task_completed,task_failed,code_modified,budget_warning,rate_limit_hit,agent_message';

  function isEventSelected(key: string): boolean {
    return telegramEventFilter.split(',').map((e: string) => e.trim()).includes(key);
  }

  function toggleEventType(key: string): void {
    const current = new Set(telegramEventFilter.split(',').map((e: string) => e.trim()).filter((e: string) => e));
    if (current.has(key)) {
      current.delete(key);
    } else {
      current.add(key);
    }
    telegramEventFilter = [...current].join(',');
  }

  // Telegram configuration fields
  let telegramBotToken = $state('');
  let telegramAllowedChatIds = $state('');
  let telegramOwnerUserId = $state('');
  let telegramEventFilter = $state(DEFAULT_EVENT_FILTER);
  let telegramMaxEventsPerMinute = $state(20);
  let telegramCooldownSeconds = $state(3.0);
  let telegramBurstQuietSeconds = $state<number | null>(BURST_QUIET_DEFAULT_SECONDS);
  let telegramTranscriptionEnabled = $state(true);
  let telegramUnifiedConversation = $state(false);

  // The peer row's "more actions" menu: one open at a time, closed by an outside
  // click or Escape.
  let openPeerMenu = $state<string | null>(null);

  function closePeerMenuOnOutsideClick(e: MouseEvent) {
    if (openPeerMenu && !(e.target as Element | null)?.closest?.('.row-menu')) openPeerMenu = null;
  }

  function closePeerMenuOnEscape(e: KeyboardEvent) {
    if (e.key !== 'Escape' || !openPeerMenu) return;
    const opener = document.querySelector<HTMLElement>('.row-menu-btn[aria-expanded="true"]');
    openPeerMenu = null;
    opener?.focus();
  }

  // Handle Telegram link button click
  function handleLinkTelegram(agentId: string) {
    const agent = agents.find(a => a.agent_id === agentId);
    linkingAgentId = agentId;

    // Pre-populate with existing config or defaults
    telegramBotToken = agent?.telegram_bot_token || '';
    telegramAllowedChatIds = agent?.telegram_allowed_chat_ids?.join(', ') || '';
    telegramOwnerUserId = ownerUserIdFromAgent(agent?.telegram_owner_user_id);
    telegramEventFilter = agent?.telegram_event_filter?.join(',') || DEFAULT_EVENT_FILTER;
    telegramMaxEventsPerMinute = agent?.telegram_max_events_per_minute || 20;
    telegramCooldownSeconds = agent?.telegram_cooldown_seconds || 3.0;
    telegramBurstQuietSeconds = burstQuietFromAgent(agent?.telegram_burst_quiet_seconds);
    telegramTranscriptionEnabled = agent?.telegram_transcription_enabled !== false;
    telegramUnifiedConversation = agent?.telegram_unified_conversation === true;

    linkErrorMessage = '';
    showTelegramLinkDialog = true;
  }

  // Confirm Telegram link
  async function confirmTelegramLink() {
    if (!telegramBotToken.trim() || !telegramAllowedChatIds.trim()) {
      linkErrorMessage = 'Bot token and at least one chat ID are required';
      return;
    }

    if (onLinkAgentTelegram) {
      try {
        const chatIds = telegramAllowedChatIds.split(',').map(id => id.trim()).filter(id => id);
        const eventFilter = telegramEventFilter.split(',').map(e => e.trim()).filter(e => e);
        const burstQuiet = burstQuietToSend(telegramBurstQuietSeconds);
        if ('error' in burstQuiet) {
          linkErrorMessage = burstQuiet.error;
          return;
        }
        const ownerUserId = ownerUserIdToSend(telegramOwnerUserId);
        if ('error' in ownerUserId) {
          linkErrorMessage = ownerUserId.error;
          return;
        }

        await onLinkAgentTelegram(linkingAgentId, {
          bot_token: telegramBotToken.trim(),
          chat_ids: chatIds,
          owner_user_id: ownerUserId.value,
          event_filter: eventFilter,
          max_events_per_minute: telegramMaxEventsPerMinute,
          cooldown_seconds: telegramCooldownSeconds,
          burst_quiet_seconds: burstQuiet.value,
          transcription_enabled: telegramTranscriptionEnabled,
          unified_conversation: telegramUnifiedConversation,
        });

        showTelegramLinkDialog = false;
        telegramBotToken = '';
        telegramAllowedChatIds = '';
        telegramOwnerUserId = '';
        telegramEventFilter = DEFAULT_EVENT_FILTER;
        telegramMaxEventsPerMinute = 20;
        telegramCooldownSeconds = 3.0;
        telegramBurstQuietSeconds = BURST_QUIET_DEFAULT_SECONDS;
        telegramTranscriptionEnabled = true;
        telegramUnifiedConversation = false;
        linkErrorMessage = '';
      } catch (error: any) {
        linkErrorMessage = error.message || 'Failed to link agent to Telegram';
      }
    }
  }

  // Pause or resume the link from the dialog; the dialog stays open.
  async function handleToggleEnabledFromDialog() {
    if (!onSetAgentTelegramEnabled || !linkingAgentId) return;
    try {
      linkErrorMessage = '';
      await onSetAgentTelegramEnabled(linkingAgentId, !linkingEnabled);
    } catch (error: any) {
      linkErrorMessage = error.message || 'Failed to change the Telegram link state';
    }
  }

  // Unlink agent from Telegram (from dialog)
  async function handleUnlinkFromDialog() {
    if (onUnlinkAgentTelegram && linkingAgentId) {
      try {
        await onUnlinkAgentTelegram(linkingAgentId);
        showTelegramLinkDialog = false;
        telegramBotToken = '';
        telegramAllowedChatIds = '';
        telegramOwnerUserId = '';
        telegramEventFilter = DEFAULT_EVENT_FILTER;
        telegramMaxEventsPerMinute = 20;
        telegramCooldownSeconds = 3.0;
        telegramBurstQuietSeconds = BURST_QUIET_DEFAULT_SECONDS;
        telegramTranscriptionEnabled = true;
        telegramUnifiedConversation = false;
        linkErrorMessage = '';
        linkingAgentId = '';
      } catch (error: any) {
        linkErrorMessage = error.message || 'Failed to unlink agent from Telegram';
      }
    }
  }

  // Cancel Telegram link
  function cancelTelegramLink() {
    showTelegramLinkDialog = false;
    telegramBotToken = '';
    telegramAllowedChatIds = '';
    telegramOwnerUserId = '';
    telegramEventFilter = 'task_completed,task_failed,agent_message';
    telegramMaxEventsPerMinute = 20;
    telegramCooldownSeconds = 3.0;
    telegramBurstQuietSeconds = BURST_QUIET_DEFAULT_SECONDS;
    telegramTranscriptionEnabled = true;
    telegramUnifiedConversation = false;
    linkErrorMessage = '';
    linkingAgentId = '';
  }
  function providerOptionLabel(p: {alias: string, model: string, is_remote?: boolean, peer_id?: string}): string {
    if (!p.is_remote) return `${p.alias} (${p.model})`;
    const peerName = nodeStatus?.peer_info?.find(pi => pi.node_id === p.peer_id)?.name || p.peer_id?.slice(0, 20) || 'peer';
    return `${p.alias} (${p.model}) @ ${peerName}`;
  }

  // Handle model config badge click
  async function handleModelConfig(agentId: string) {
    modelConfigAgentId = agentId;
    modelConfigSaving = false;
    modelConfigError = '';
    try {
      const result = await onGetAgentModelConfig(agentId);
      modelConfigProviderAlias = result.provider_alias || '';
      modelConfigSleepProvider = result.sleep_provider_alias || '';
      modelConfigSnapshotProvider = result.snapshot_summarize_provider || '';
      modelConfigComputeHost = result.compute_host || '';
      modelConfigSnapshotThreshold = Number(result.snapshot_summarize_threshold) > 0
        ? Number(result.snapshot_summarize_threshold)
        : 8000;
      modelConfigCompactionEnabled = result.compaction_enabled === true;
      modelConfigCompactionProvider = result.compaction_provider || '';
      modelConfigResearchLimit = Number(result.research_limit_rounds) > 0
        ? Number(result.research_limit_rounds)
        : 15;
      modelConfigLoaded = {
        main: modelConfigProviderAlias,
        sleep: modelConfigSleepProvider,
        snapshot: modelConfigSnapshotProvider,
        compaction: modelConfigCompactionProvider,
      };
      modelConfigCompactionThreshold = Number(result.compaction_threshold) > 0
        ? Number(result.compaction_threshold)
        : 0.8;
      modelConfigProvidersList = result.providers || [];
      modelConfigReasoningEffort = result.reasoning_effort || '';
      modelConfigVoiceProvider = result.voice_provider_alias || '';
      modelConfigGlobalVoice = result.global_voice_provider || '';
      modelConfigRetrievalVector = (result.retrieval_vector === 'grafeo') ? 'grafeo' : 'native';
      modelConfigRetrievalText = (result.retrieval_text === 'grafeo') ? 'grafeo' : 'native';
      if (hostOffline(modelConfigComputeHost)) await loadKnownPeerNames();
      showModelConfigPopup = true;
    } catch (error) {
      console.error('Failed to load agent model config:', error);
    }
  }

  async function saveModelConfig() {
    modelConfigSaving = true;
    modelConfigError = '';
    try {
      await onSaveAgentModelConfig(modelConfigAgentId, buildAgentModelConfigPayload({
        providerAlias: modelConfigProviderAlias,
        sleepProvider: modelConfigSleepProvider,
        snapshotProvider: modelConfigSnapshotProvider,
        snapshotThreshold: modelConfigSnapshotThreshold,
        compactionEnabled: modelConfigCompactionEnabled,
        compactionProvider: modelConfigCompactionProvider,
        compactionThreshold: modelConfigCompactionThreshold,
        retrievalVector: modelConfigRetrievalVector,
        retrievalText: modelConfigRetrievalText,
        reasoningEffort: modelConfigReasoningEffort,
        voiceProvider: modelConfigVoiceProvider,
        researchLimitRounds: modelConfigResearchLimit,
        loadedProviderAlias: modelConfigLoaded.main,
      }));
      showModelConfigPopup = false;
    } catch (error) {
      console.error('Failed to save agent model config:', error);
      modelConfigError = error instanceof Error ? error.message : String(error);
    } finally {
      modelConfigSaving = false;
    }
  }

  // Type definitions
  type NodeStatus = RunningCode & {
    node_id: string;
    dpc_uris?: Array<{ ip: string; uri: string }>;
    external_uris?: Array<{ ip: string; uri: string }>;
    connected_to_hub?: boolean;
    hub_url?: string;
    hub_status?: string;
    operation_mode?: string;
    connection_status?: string;
    available_features?: Record<string, boolean>;
    peer_info?: Array<{ node_id: string; name?: string; stated_code?: RunningCode }>;
    p2p_peers?: string[];
    cached_peers_count?: number;
    voice_memory_installed?: boolean;
  };

  type ChatInfo = {
    name: string;
    provider?: string;
    instruction_set_name?: string;
    profile_name?: string;
    llm_provider?: string;
  };

  type AgentInfo = {
    agent_id: string;
    name: string;
    provider_alias: string;
    reasoning_effort?: string;
    compute_host?: string;
    // Role names whose alias is absent from this node's providers; [] for an agent on a peer.
    missing_aliases?: string[];
    alias_roles?: Record<string, string>;
    profile_name: string;
    instruction_set_name?: string;
    created_at: string;
    updated_at?: string;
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
    telegram_unified_conversation?: boolean;
    telegram_linked_at?: string;
    // Legacy field (deprecated in favor of telegram_allowed_chat_ids)
    telegram_chat_id?: string;
  };

  // Props (Svelte 5 runes mode)
  let {
    connectionStatus,
    nodeStatus,
    aiChats,
    unreadMessageCounts,
    activeChatId = $bindable(),
    peerDisplayNames,
    peerInput = $bindable(""),
    isConnecting,
    peersByStrategy,
    formatPeerForTooltip,

    // Event handlers
    onReconnect,
    onLoginToHub,
    onViewPersonalContext,
    onOpenInstructionsEditor,
    onOpenFirewallEditor,
    onOpenProvidersEditor,
    onOpenVoiceSettings,
    onOpenBackgroundModels,
    onOpenPrivacyLogging,
    onOpenTelegramDiscord,
    onOpenNetwork,
    onOpenAgentBoard,
    onOpenAgentMap,
    onOpenMusicPlayer,
    onOpenVideoPlayer,
    onConnectPeer,
    onResetUnreadCount,
    onGetPeerDisplayName,
    onAddAIChat,
    onAddAgentChat,
    onDeleteAIChat,
    onDisconnectPeer,
    onBlockPeer,
    groupChats = new Map(),
    onCreateGroup,
    // Agent list (Phase 4)
    agents = [],
    onSelectAgent,
    onDeleteAgent,
    onLinkAgentTelegram,
    onUnlinkAgentTelegram,
    onSetAgentTelegramEnabled,
    onGetAgentModelConfig,
    onSaveAgentModelConfig,
  }: {
    connectionStatus: string;
    nodeStatus: NodeStatus | null;
    aiChats: Map<string, ChatInfo>;
    unreadMessageCounts: Map<string, number>;
    activeChatId?: string;
    peerDisplayNames: Map<string, string>;
    peerInput?: string;
    isConnecting: boolean;
    peersByStrategy: Record<string, any[]>;
    formatPeerForTooltip: (peer: any) => string;
    onReconnect: () => void;
    onLoginToHub: (provider: string) => void;
    onViewPersonalContext: () => void;
    onOpenInstructionsEditor: () => void;
    onOpenFirewallEditor: () => void;
    onOpenProvidersEditor: () => void;
    onOpenVoiceSettings?: () => void;
    onOpenBackgroundModels?: () => void;
    onOpenPrivacyLogging?: () => void;
    onOpenTelegramDiscord?: () => void;
    onOpenNetwork?: () => void;
    onOpenAgentBoard?: () => void;
    onOpenAgentMap?: () => void;
    onOpenMusicPlayer?: () => void;
    onOpenVideoPlayer?: () => void;
    onConnectPeer: () => void;
    onResetUnreadCount: (peerId: string) => void;
    onGetPeerDisplayName: (peerId: string) => string;
    onAddAIChat: () => void;
    onAddAgentChat?: () => void;
    onDeleteAIChat: (chatId: string) => void;
    onDisconnectPeer: (peerId: string) => void;
    onBlockPeer?: (peerId: string) => void;
    groupChats?: Map<string, any>;
    onCreateGroup?: () => void;
    // Agent list (Phase 4)
    agents?: AgentInfo[];
    onSelectAgent?: (agentId: string) => void;
    onDeleteAgent?: (agentId: string) => void;
    onLinkAgentTelegram?: (agentId: string, config: {
      bot_token: string;
      chat_ids: string[];
      owner_user_id?: string | null;
      event_filter?: string[];
      max_events_per_minute?: number;
      cooldown_seconds?: number;
      burst_quiet_seconds?: number;
      transcription_enabled?: boolean;
      unified_conversation?: boolean;
    }) => Promise<void>;
    onUnlinkAgentTelegram?: (agentId: string) => Promise<void>;
    onSetAgentTelegramEnabled?: (agentId: string, enabled: boolean) => Promise<void>;
    onGetAgentModelConfig: (agentId: string) => Promise<any>;
    onSaveAgentModelConfig: (agentId: string, config: { provider_alias: string | null; sleep_provider_alias: string | null; snapshot_summarize_provider?: string | null; snapshot_summarize_threshold?: number | null; compaction_enabled?: boolean; compaction_provider?: string | null; compaction_threshold?: number | null; retrieval_vector?: 'native' | 'grafeo'; retrieval_text?: 'native' | 'grafeo'; voice_provider_alias?: string; research_limit_rounds?: number | null }) => Promise<void>;
  } = $props();

  // The agent whose dialog is open, and the two states it can be in. Being
  // configured is not being enabled: a paused link keeps every field, so the
  // dialog stays an editor and only the verb on the button changes.
  // Unlink nulls all three, so this is false after one and true after a pause.
  // Reading more than telegram_linked_at keeps agents linked before that field
  // existed out of the "never configured" branch.
  const isTelegramConfigured = (a?: AgentInfo) =>
    !!(a?.telegram_linked_at || a?.telegram_bot_token || a?.telegram_enabled);
  const linkingAgent = $derived(agents.find(a => a.agent_id === linkingAgentId));
  const linkingConfigured = $derived(isTelegramConfigured(linkingAgent));
  const linkingEnabled = $derived(!!linkingAgent?.telegram_enabled);

  // The Main LLM's host: what the dialog and the agent rows say when it is offline.
  // Connected peers first, so a cached row never overrides what the status says.
  let hostPeers = $derived<HostPeer[]>([...(nodeStatus?.peer_info ?? []), ...knownPeerRows]);

  // Unknown (no status yet) is not offline.
  function hostOffline(host?: string): boolean {
    return !!host && host !== 'local' && !!nodeStatus && !agentHostDisplay(host, nodeStatus.peer_info).connected;
  }
  function hostName(host: string): string {
    return agentHostDisplay(host, hostPeers).shortName;
  }

  async function loadKnownPeerNames() {
    try {
      const r: any = await sendCommand('list_cached_peers', {});
      if (r?.status === 'success' && Array.isArray(r.peers)) {
        knownPeerRows = r.peers.map((row: any) => ({
          node_id: row.node_id,
          display_name: row.display_name || undefined,
          is_connected: false,
        }));
      }
    } catch (e) {
      // Names are a courtesy; the node id is shown without them.
    }
  }

  // The value the agent has stored stays on the list when no list carries it,
  // the way a reasoning level the model does not know stays on its list.
  function heldOption(alias: string): { value: string; label: string } | null {
    if (!alias || modelConfigProvidersList.some(p => p.alias === alias)) return null;
    return { value: alias, label: heldModelLabel(alias, modelConfigComputeHost, hostPeers) };
  }
  let heldMain = $derived(heldOption(modelConfigLoaded.main));
  let heldSleep = $derived(heldOption(modelConfigLoaded.sleep));
  let heldSnapshot = $derived(heldOption(modelConfigLoaded.snapshot));
  let heldCompaction = $derived(heldOption(modelConfigLoaded.compaction));

  let mainConfigPeerId = $derived(
    modelConfigProvidersList.find(p => p.alias === modelConfigProviderAlias && p.is_remote)?.peer_id
      || (heldMain && modelConfigProviderAlias === heldMain.value ? modelConfigComputeHost : '')
  );

  // Where each role's calls go, from the row the select shows: data leaves this machine for a vendor or a node.
  function routeOf(alias: string) {
    return routeForAlias(alias, modelConfigProvidersList, modelConfigComputeHost, hostPeers);
  }
  function optionText(p: (typeof modelConfigProvidersList)[number]): string {
    return optionWithRoute(providerOptionLabel(p), modelRoute(p, modelConfigComputeHost, hostPeers));
  }
  let routeMain = $derived(routeOf(modelConfigProviderAlias));
  let routeSleep = $derived(routeOf(modelConfigSleepProvider));
  let routeSnapshot = $derived(routeOf(modelConfigSnapshotProvider));
  let routeCompaction = $derived(routeOf(modelConfigCompactionProvider));
  let compactionOffNote = $derived(compactionOffLine(routeCompaction));
  let hostNote = $derived(computeHostNote(modelConfigComputeHost, hostPeers));

  let modelConfigAgentName = $derived(
    agents.find(a => a.agent_id === modelConfigAgentId)?.name || modelConfigAgentId
  );
  // Still on the model the dialog opened with, whose host is not connected.
  let modelConfigHostOffline = $derived(
    hostOffline(modelConfigComputeHost) && modelConfigProviderAlias === modelConfigLoaded.main
  );

  // Name the hosts of agents that are offline, once per change in that set.
  let offlineHostIds = $derived(
    agents.map(a => a.compute_host).filter(h => hostOffline(h)).join(',')
  );
  $effect(() => {
    if (offlineHostIds && connectionStatus === 'connected') loadKnownPeerNames();
  });

  // The "N cached peers" line opens a list of them to copy names and node ids from.
  // The status carries only the count, so the list is read when it is opened.
  let showCachedPeers = $state(false);
  let cachedPeers = $state<CachedPeerRow[]>([]);
  let cachedPeersError = $state('');
  let cachedPeersCopied = $state('');

  // Forgetting a peer. "Remove all" asks inline first: a native confirm() does not
  // block in Tauri's WebView2 (see utils/dialog.ts), so it would remove at once.
  let cachedPeersConfirmingAll = $state(false);
  let cachedPeersActionError = $state('');

  async function openCachedPeers() {
    showCachedPeers = true;
    cachedPeersError = '';
    cachedPeersCopied = '';
    cachedPeersActionError = '';
    cachedPeersConfirmingAll = false;
    await loadCachedPeers();
  }

  async function loadCachedPeers() {
    cachedPeersError = '';
    let result: any;
    try {
      result = await (sendCommand('list_cached_peers', {}) as Promise<any>);
    } catch (e) {
      // A refused command rejects rather than answering, and would otherwise
      // leave the list saying there are no peers.
      cachedPeers = [];
      cachedPeersError = `The cached peers could not be read: ${e instanceof Error ? e.message : e}`;
      return;
    }
    if (result?.status !== 'success' || !Array.isArray(result.peers)) {
      cachedPeers = [];
      cachedPeersError = result?.message || 'The cached peers could not be read.';
      return;
    }
    cachedPeers = result.peers;
  }

  // Runs one of the two removal commands, says why it failed, and re-reads the list
  // either way, so the dialog shows what the cache holds now.
  async function removeFromCache(command: string, payload: Record<string, unknown>): Promise<any> {
    cachedPeersActionError = '';
    cachedPeersCopied = '';
    let result: any = null;
    try {
      result = await (sendCommand(command, payload) as Promise<any>);
      if (result?.status !== 'success') {
        cachedPeersActionError = result?.message || 'The cache could not be changed.';
      }
    } catch (e) {
      cachedPeersActionError = `The cache could not be changed: ${e instanceof Error ? e.message : e}`;
    }
    await loadCachedPeers();
    return result;
  }

  async function forgetCachedPeer(peer: CachedPeerRow) {
    await removeFromCache('remove_cached_peer', { node_id: peer.node_id });
  }

  async function forgetAllCachedPeers() {
    cachedPeersConfirmingAll = false;
    const result = await removeFromCache('clear_peer_cache', {});
    if (result?.status === 'success') {
      const n = Array.isArray(result.removed) ? result.removed.length : 0;
      cachedPeersCopied = `Removed ${n} ${n === 1 ? 'peer' : 'peers'}.`;
    }
  }

  async function copyCachedPeer(what: string, text: string) {
    const ok = await copyText(text);
    cachedPeersCopied = ok ? `${what} copied.` : `Could not copy ${what}; select the text and copy it by hand.`;
  }

  // The AGENTS MAP button's counts come from the live turns; the process count
  // needs list_processes, which only the open map reads.
  const agentMapSummary = $derived(buttonSummary($agentTurns));

  // The line under each agent reads the same turns; its durations need a clock,
  // which runs only while some agent has a turn.
  // A chat is named as the map names it: the turn's own title, else the group's name,
  // "<agent> (1:1)", the peer's name, the id.
  const chatOf = $derived(chatNamer($agentTurns, {
    groups: groupChats,
    agents,
    peers: nodeStatus?.peer_info ?? [],
  }));
  let statusNow = $state(Date.now());
  const anyTurn = $derived(Object.values($agentTurns).some((s) => !!s.turn));
  $effect(() => {
    if (!anyTurn) return;
    statusNow = Date.now();
    const tick = setInterval(() => (statusNow = Date.now()), 1000);
    return () => clearInterval(tick);
  });
</script>

<svelte:window onclick={closePeerMenuOnOutsideClick} onkeydown={closePeerMenuOnEscape} />

<div class="sidebar">
  <!-- Status Bar (only shown when NOT connected) -->
  {#if connectionStatus !== 'connected'}
    <div class="status-bar">
      {#if connectionStatus === 'connecting'}
        <span class="status-connecting">Backend status: connecting...</span>
      {:else if connectionStatus === 'error'}
        <span class="status-error">Backend status: error</span>
        <button class="btn-small" onclick={onReconnect}>Retry</button>
      {:else}
        <span class="status-disconnected">Backend status: disconnected</span>
        <button class="btn-small" onclick={onReconnect}>Connect</button>
      {/if}
    </div>
  {/if}
  {#if connectionStatus === 'connected' && nodeStatus}
    <!-- Node Info -->
    <div class="node-info">
      <p><strong>Your Node ID:</strong></p>
      <div class="node-id-container">
        <code class="node-id">{nodeStatus.node_id}</code>
        <button
          class="copy-btn"
          onclick={() => {
            navigator.clipboard.writeText(nodeStatus.node_id);
            alert('Node ID copied!');
          }}
          title="Copy Node ID"
        >
          📋
        </button>
      </div>
      {#if codeLabel(nodeStatus)}
        <p class="code-line" title="The version and commit the backend was started from">{codeLabel(nodeStatus)}</p>
      {/if}
      {#if windowMismatch(windowCommit, nodeStatus)}
        <p class="code-line code-mismatch" role="status">{windowMismatch(windowCommit, nodeStatus)}</p>
      {/if}

      <!-- Direct TLS Connection URIs (Local Network) -->
      {#if nodeStatus.dpc_uris && nodeStatus.dpc_uris.length > 0}
        <div class="dpc-uris-section">
          <details class="uri-details">
            <summary class="uri-summary">
              <span class="uri-title">Local Network ({nodeStatus.dpc_uris.length})</span>
            </summary>
            <div class="uri-help-text">
              Share with peers on your local network
            </div>
            {#each nodeStatus.dpc_uris as { ip, uri }}
              <div class="uri-card">
                <div class="uri-card-header">
                  <span class="ip-badge">{ip}</span>
                  <button
                    class="copy-btn-icon"
                    onclick={() => {
                      navigator.clipboard.writeText(uri);
                      alert('✓ URI copied!');
                    }}
                    title="Copy URI"
                  >
                    📋
                  </button>
                </div>
                <details class="uri-full-details">
                  <summary class="show-uri-btn">Full URI ▼</summary>
                  <code class="uri-full-text">{uri}</code>
                </details>
              </div>
            {/each}
          </details>
        </div>
      {/if}

      <!-- External URIs (From STUN Servers) -->
      {#if nodeStatus.external_uris && nodeStatus.external_uris.length > 0}
        <div class="dpc-uris-section">
          <details class="uri-details">
            <summary class="uri-summary">
              <span class="uri-title">External (Internet) ({nodeStatus.external_uris.length})</span>
            </summary>
            <div class="uri-help-text">
              Your public IP address(es) discovered via STUN servers
            </div>
            {#each nodeStatus.external_uris as { ip, uri }}
              <div class="uri-card">
                <div class="uri-card-header">
                  <span class="ip-badge external">{ip}</span>
                  <button
                    class="copy-btn-icon"
                    onclick={() => {
                      navigator.clipboard.writeText(uri);
                      alert('✓ External URI copied!');
                    }}
                    title="Copy External URI"
                  >
                    📋
                  </button>
                </div>
                <details class="uri-full-details">
                  <summary class="show-uri-btn">Full URI ▼</summary>
                  <code class="uri-full-text">{uri}</code>
                </details>
              </div>
            {/each}
          </details>
        </div>
      {/if}

      <!-- Hub Mode (separate section) -->
      {#if nodeStatus.operation_mode}
        <div class="dpc-uris-section">
          <details class="uri-details">
            <summary class="uri-summary">
              <span class="uri-title">Hub Mode</span>
            </summary>

            <div class="hub-mode-content">
              <div
                class="mode-badge"
                class:fully-online={nodeStatus.operation_mode === 'fully_online'}
                class:hub-offline={nodeStatus.operation_mode === 'hub_offline'}
                class:fully-offline={nodeStatus.operation_mode === 'fully_offline'}
              >
                {#if nodeStatus.operation_mode === 'fully_online'}
                  🟢 Online
                {:else if nodeStatus.operation_mode === 'hub_offline'}
                  🟡 Hub Offline
                {:else}
                  🔴 Offline
                {/if}
              </div>
              <p class="mode-description">
                {#if nodeStatus.connection_status}
                  {nodeStatus.connection_status}
                {:else}
                  All features available
                {/if}
              </p>

              <!-- OAuth Login (when Hub disconnected) -->
              {#if nodeStatus.hub_status !== 'Connected' && !nodeStatus.connected_to_hub}
                <div class="hub-login-section">
                  <p class="info-text">Connect to Hub for WebRTC signaling</p>
                  <div class="oauth-buttons">
                    <button
                      onclick={() => onLoginToHub('google')}
                      class="btn-oauth btn-google"
                      title="Login with Google"
                    >
                      <span class="oauth-icon">🔵</span>
                      Google
                    </button>
                    <button
                      onclick={() => onLoginToHub('github')}
                      class="btn-oauth btn-github"
                      title="Login with GitHub"
                    >
                      <span class="oauth-icon">⚫</span>
                      GitHub
                    </button>
                  </div>
                </div>
              {/if}
            </div>
          </details>
        </div>
      {/if}
    </div>

    <!-- Personal Context Button (Knowledge Architecture) -->
    <div class="context-section">
      <button class="btn-context" onclick={onViewPersonalContext}>
        View Personal Context
      </button>

      <button class="btn-context" onclick={onOpenInstructionsEditor}>
        AI Instructions
      </button>

      <button class="btn-context" onclick={onOpenFirewallEditor}>
        Firewall and Privacy Rules
      </button>

      {#each balanceRows as row (row.account)}
        <button
          class="balance-pill balance-pill-{row.level}"
          onclick={() => getProviderBalances()}
          title="{row.aliases.join(', ')}{row.quotaLine ? ` — ${row.quotaLine}` : ''} — click to refresh"
        >
          <span class="balance-pill-label">{row.label}</span>
          <span class="balance-pill-amount">
            {#if row.total !== null}{row.currency} {row.total}{:else}—{/if}
          </span>
        </button>
      {/each}

      <button class="btn-context" onclick={onOpenProvidersEditor}>
        AI Providers
      </button>

      {#if onOpenVoiceSettings}
        <button class="btn-context" onclick={onOpenVoiceSettings}
          title="Voice transcription, local transcription and voice message settings">
          Voice and Transcription
        </button>
      {/if}

      {#if onOpenBackgroundModels}
        <button class="btn-context" onclick={onOpenBackgroundModels}
          title="Where the background models run and which graph store they use">
          Background Models
        </button>
      {/if}

      {#if onOpenPrivacyLogging}
        <button class="btn-context" onclick={onOpenPrivacyLogging}
          title="What this node collects about the device it runs on, and its log levels">
          Privacy and Logging
        </button>
      {/if}

      {#if onOpenTelegramDiscord}
        <button class="btn-context" onclick={onOpenTelegramDiscord}
          title="The Telegram and Discord enable switches, their bot tokens and the Discord limits">
          Telegram and Discord
        </button>
      {/if}

      {#if onOpenNetwork}
        <button class="btn-context" onclick={onOpenNetwork}
          title="The network, hub and gateway settings: timeouts, DHT, relay, gossip, hole punching, TURN, STUN, OAuth and the gateway port">
          Network and Gateway
        </button>
      {/if}

      {#if onOpenAgentBoard}
        <button class="btn-context" onclick={onOpenAgentBoard}>
          Agent Progress Board
        </button>
      {/if}

    </div>

    <!-- Connect to Peer -->
    <div class="connect-section">
      <h3>Connect to Peer</h3>
      <input
        id="peer-input"
        name="peer-input"
        type="text"
        bind:value={peerInput}
        placeholder="node_id or dpc://IP:port?node_id=..."
        onkeydown={(e) => e.key === 'Enter' && onConnectPeer()}
      />
      <button
        onclick={onConnectPeer}
        disabled={isConnecting || !peerInput.trim()}
      >
        {isConnecting ? '🔄 Connecting...' : 'Connect'}
      </button>

      <!-- Connection Methods Help (Collapsible) -->
      <details class="connection-methods-details">
        <summary class="connection-methods-summary">
          <span class="uri-icon">ℹ️</span>
          <span class="uri-title">Connection Methods</span>
        </summary>
        <div class="connection-help-content">
          <p class="small">
            🔍 <strong>Auto-Discovery (DHT):</strong> <code>dpc-node-abc123...</code><br/>
            <span class="small-detail">Tries: DHT → Cache → IPv4 → Hub → Relay → Gossip</span>
          </p>
          <p class="small">
            🏠 <strong>Direct TLS (Local):</strong> <code>dpc://192.168.1.100:8888?node_id=...</code>
          </p>
          <p class="small">
            🌍 <strong>Direct TLS (External):</strong> <code>dpc://203.0.113.5:8888?node_id=...</code>
          </p>
        </div>
      </details>

      <!-- Available Features -->
      {#if nodeStatus.available_features}
        <details class="connection-methods-details" style="margin-top: 0.75rem;">
          <summary class="connection-methods-summary">
            <span class="uri-icon">ℹ️</span>
            <span class="uri-title">Available Features</span>
          </summary>
          <div class="connection-help-content">
            <ul class="features-list">
              {#each Object.entries(nodeStatus.available_features) as [feature, available]}
                {@const peerCount = peersByStrategy[feature]?.length || 0}
                {@const tooltip = peersByStrategy[feature]
                  ? peersByStrategy[feature].map(formatPeerForTooltip).join(', ')
                  : ''}
                <li
                  class:feature-available={available}
                  class:feature-unavailable={!available}
                  title={peerCount > 0 ? tooltip : ''}
                >
                  {available ? '✓' : '✗'} {feature.replace(/_/g, ' ')}
                  {#if peerCount > 0}
                    <span class="peer-count">({peerCount})</span>
                  {/if}
                </li>
              {/each}
            </ul>
            {#if nodeStatus.cached_peers_count && nodeStatus.cached_peers_count > 0}
              <button
                type="button"
                class="cached-info cached-info-btn"
                onclick={openCachedPeers}
                title="Show the cached peers: names and node ids, to copy"
              >💾 {nodeStatus.cached_peers_count} cached peer(s)</button>
            {/if}
          </div>
        </details>
      {/if}
    </div>

    <!-- Chat List -->
    <div class="chat-list">
      <div class="chat-list-header">
        <h3>Chats</h3>
        <div class="chat-buttons">
          <button
            class="btn-add-chat"
            onclick={onAddAIChat}
            title="Add a new AI chat with a different provider"
          >
            + AI
          </button>
          {#if onAddAgentChat}
            <button
              class="btn-add-chat btn-add-agent"
              onclick={onAddAgentChat}
              title="Start a new chat with the embedded DPC Agent"
            >
              + Agent
            </button>
          {/if}
        </div>
      </div>
      {#if onOpenAgentMap}
        <button type="button" class="btn-agent-map" onclick={onOpenAgentMap} title="What each agent is doing and the processes it started">
          <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="5" cy="12" r="2.5"></circle><circle cx="19" cy="5" r="2.5"></circle><circle cx="19" cy="12" r="2.5"></circle><circle cx="19" cy="19" r="2.5"></circle><path d="M7.5 12 H16.5 M12 12 V5 H16.5 M12 12 V19 H16.5"></path></svg>
          <span class="agent-map-label">AGENTS MAP</span>
          {#if agentMapSummary}<span class="agent-map-summary">{agentMapSummary}</span>{/if}
        </button>
      {/if}
      {#if onOpenMusicPlayer}
        <button type="button" class="btn-agent-map btn-music-player" onclick={onOpenMusicPlayer} title="Listen to your music library; minimised, it keeps playing across chats">
          <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18V5l12-2v13"></path><circle cx="6" cy="18" r="3"></circle><circle cx="18" cy="16" r="3"></circle></svg>
          <span class="agent-map-label">MUSIC PLAYER</span>
          {#if $musicButtonSummary}<span class="agent-map-summary music-player-summary" title={$musicButtonSummary}><MarqueeText text={$musicButtonSummary} moving={$musicPlayback.playing} /></span>{/if}
        </button>
      {/if}
      {#if onOpenVideoPlayer}
        <button type="button" class="btn-agent-map btn-video-player" onclick={onOpenVideoPlayer} title="The Video Player is planned: the button opens a note about it">
          <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="15" height="14" rx="2"></rect><path d="M17 10l5-3v10l-5-3z"></path></svg>
          <span class="agent-map-label">VIDEO PLAYER</span>
          <span class="agent-map-summary">planned</span>
        </button>
      {/if}
      <ul>
        <!-- Agent List (Phase 4) -->
        {#if agents && agents.length > 0}
          {#each agents as agent (agent.agent_id)}
            {@const status = agentStatusLine($agentTurns[agent.agent_id], statusNow, chatOf)}
            <li class="peer-item">
              <button
                type="button"
                class="chat-button agent-button"
                class:active={activeChatId === agent.agent_id}
                onclick={() => {
                  if (onSelectAgent) {
                    onSelectAgent(agent.agent_id);
                  }
                  onResetUnreadCount(agent.agent_id);
                }}
                title="{agent.name} (Profile: {agent.profile_name}, LLM: {agent.provider_alias})"
              >
                <span class="agent-line">
                  <span class="agent-name">{agent.name}</span>
                  {#if (unreadMessageCounts.get(agent.agent_id) ?? 0) > 0}
                    <span class="unread-badge">{unreadMessageCounts.get(agent.agent_id)}</span>
                  {/if}
                  <span
                    role="button"
                    tabindex="0"
                    class="agent-provider"
                    title="{agent.provider_alias} - click to configure models"
                    onclick={(e) => { e.stopPropagation(); handleModelConfig(agent.agent_id); }}
                    onkeydown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.stopPropagation(); handleModelConfig(agent.agent_id); } }}
                  >{agent.provider_alias}</span>
                  {#if missingModelBadge(agent)}
                    {@const gone = missingModelBadge(agent)}
                    <span
                      role="button"
                      tabindex="0"
                      class="agent-model-missing"
                      title={gone?.title}
                      onclick={(e) => { e.stopPropagation(); handleModelConfig(agent.agent_id); }}
                      onkeydown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.stopPropagation(); handleModelConfig(agent.agent_id); } }}
                    >{gone?.text}</span>
                  {/if}
                  {#if hostOffline(agent.compute_host)}
                    <span
                      role="button"
                      tabindex="0"
                      class="agent-host-offline"
                      title="Runs on {hostName(agent.compute_host ?? '')}, which is offline now. This agent will not answer until that node is back or its model is changed."
                      onclick={(e) => { e.stopPropagation(); handleModelConfig(agent.agent_id); }}
                      onkeydown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.stopPropagation(); handleModelConfig(agent.agent_id); } }}
                    >⚠ offline</span>
                  {/if}
                  <span
                    role="button"
                    tabindex="0"
                    class="agent-effort"
                    title={agent.reasoning_effort
                      ? `Reasoning: ${agent.reasoning_effort} — click to change`
                      : 'Reasoning: not set, the model decides — click to change'}
                    onclick={(e) => { e.stopPropagation(); handleModelConfig(agent.agent_id); }}
                    onkeydown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.stopPropagation(); handleModelConfig(agent.agent_id); } }}
                  >{agent.reasoning_effort || '—'}</span>
                </span>
                <span class="agent-status">
                  <span class="status-dot {status.dot}"></span>
                  <span class="status-line">{status.line}</span>
                  {#if status.waiting}<span class="status-chip">{status.waiting}</span>{/if}
                </span>
              </button>
              <div class="row-actions">
                {#if isTelegramConfigured(agent) || onLinkAgentTelegram}
                  <button
                    type="button"
                    class="telegram-action-btn"
                    class:linked={isTelegramConfigured(agent) && agent.telegram_enabled}
                    class:paused={isTelegramConfigured(agent) && !agent.telegram_enabled}
                    onclick={(e) => { e.stopPropagation(); handleLinkTelegram(agent.agent_id); }}
                    title={!isTelegramConfigured(agent)
                      ? 'Link to Telegram'
                      : agent.telegram_enabled
                        ? 'Linked to Telegram — click to edit settings'
                        : 'Telegram link disabled, settings kept — click to edit or enable'}
                  >{!isTelegramConfigured(agent) ? '📱+' : agent.telegram_enabled ? '✓ 📱' : '⏸ 📱'}</button>
                {/if}
                {#if onDeleteAgent}
                  <button
                    type="button"
                    class="disconnect-btn"
                    onclick={(e) => { e.stopPropagation(); logAction('delete', agent.agent_id, e); onDeleteAgent(agent.agent_id); }}
                    title="Delete agent"
                  >
                    ×
                  </button>
                {/if}
              </div>
            </li>
          {/each}
        {/if}

        <!-- AI Chats (excludes DPC Agents which appear in Agents section above) -->
        {#each Array.from(aiChats.entries()).filter(([_, chatInfo]) => chatInfo.provider !== 'dpc_agent') as [chatId, chatInfo] (chatId)}
          <li class="peer-item">
            <button
              type="button"
              class="chat-button"
              class:active={activeChatId === chatId}
              class:telegram-chat={chatInfo.provider === 'telegram'}
              onclick={() => {
                activeChatId = chatId;
                onResetUnreadCount(chatId);
              }}
              title={chatInfo.provider ? `Provider: ${chatInfo.provider}` : 'Default AI Assistant'}
            >
              <span class="peer-name">{chatInfo.name}</span>
              {#if (unreadMessageCounts.get(chatId) ?? 0) > 0}
                <span class="unread-badge">{unreadMessageCounts.get(chatId)}</span>
              {/if}
            </button>
            {#if chatId !== 'local_ai'}
              <div class="row-actions">
                <button
                  type="button"
                  class="disconnect-btn"
                  onclick={(e) => { e.stopPropagation(); logAction('delete', chatId, e); onDeleteAIChat(chatId); }}
                  title={chatInfo.provider === 'telegram' ? 'Delete Telegram chat' : 'Delete AI chat'}
                >
                  ×
                </button>
              </div>
            {/if}
          </li>
        {/each}

        <!-- P2P Peer Chats -->
        {#if nodeStatus.p2p_peers && nodeStatus.p2p_peers.length > 0}
          {#each nodeStatus.p2p_peers as peerId (`${peerId}-${peerDisplayNames.get(peerId)}`)}
            {@const peerCode = nodeStatus.peer_info?.find((p) => p.node_id === peerId)?.stated_code}
            <li class="peer-item">
              <button
                type="button"
                class="chat-button"
                class:active={activeChatId === peerId}
                onclick={() => {
                  activeChatId = peerId;
                  onResetUnreadCount(peerId);
                }}
                title={peerCodeTitle(peerId, peerCode)}
              >
                <span class="peer-name">
                  👤 {peerRowLabel(onGetPeerDisplayName(peerId))}
                  {#if codeLabel(peerCode)}<span class="peer-code">{codeLabel(peerCode)}</span>{/if}
                </span>
                {#if (unreadMessageCounts.get(peerId) ?? 0) > 0}
                  <span class="unread-badge">{unreadMessageCounts.get(peerId)}</span>
                {/if}
              </button>
              <div class="row-actions row-menu">
                <button
                  type="button"
                  class="row-menu-btn"
                  aria-haspopup="true"
                  aria-expanded={openPeerMenu === peerId}
                  onclick={(e) => { e.stopPropagation(); openPeerMenu = openPeerMenu === peerId ? null : peerId; }}
                  title="More actions"
                >
                  ⋯
                </button>
                {#if openPeerMenu === peerId}
                  <div class="row-menu-list" aria-label="Actions for {peerRowLabel(onGetPeerDisplayName(peerId))}">
                    <button
                      type="button"
                      class="row-menu-item"
                      onclick={(e) => { e.stopPropagation(); openPeerMenu = null; onDisconnectPeer(peerId); }}
                      title="Disconnect from peer"
                    >
                      Disconnect
                    </button>
                    {#if onBlockPeer}
                      <button
                        type="button"
                        class="row-menu-item"
                        onclick={(e) => { e.stopPropagation(); openPeerMenu = null; logAction('block', peerId, e); onBlockPeer(peerId); }}
                        title="Block this peer: ends the connection and stops it from connecting again"
                      >
                        Block
                      </button>
                    {/if}
                  </div>
                {/if}
              </div>
            </li>
          {/each}
        {:else}
          <li class="no-peers">No connected peers</li>
        {/if}

        <!-- Group Chats (v0.19.0) -->
        {#if groupChats.size > 0}
          <li class="section-divider"><span>Group Chats</span></li>
          {#each [...groupChats.values()] as group (group.group_id)}
            <li class="peer-item">
              <button
                type="button"
                class="chat-button"
                class:active={activeChatId === group.group_id}
                onclick={() => {
                  activeChatId = group.group_id;
                  onResetUnreadCount(group.group_id);
                }}
                title="{group.name} ({group.members?.length || 0} members)"
              >
                <span class="peer-name">{group.name}</span>
                <span class="member-count">{group.members?.length || 0}</span>
                {#if (unreadMessageCounts.get(group.group_id) ?? 0) > 0}
                  <span class="unread-badge">{unreadMessageCounts.get(group.group_id)}</span>
                {/if}
              </button>
            </li>
          {/each}
        {/if}

        <!-- + Group Button (always visible, disabled when no peers) -->
        <li class="add-group-item">
          <button
            type="button"
            class="add-group-btn"
            onclick={() => onCreateGroup?.()}
            title="Create new group chat"
          >
            + Group
          </button>
        </li>
      </ul>
    </div>
  {:else if connectionStatus === 'connecting'}
    <div class="connecting">
      <p>🔄 Connecting...</p>
    </div>
  {:else}
    <div class="error">
      <p>⚠️ Not connected to Core Service</p>
      <p class="small">Please ensure the backend is running</p>
    </div>
  {/if}
</div>

<!-- Telegram Link Dialog -->
{#if showModelConfigPopup}
  <div class="telegram-link-dialog-overlay" role="presentation" onkeydown={(e) => e.key === 'Escape' && (showModelConfigPopup = false)}>
    <div class="telegram-link-dialog" role="dialog" aria-modal="true" aria-labelledby="model-config-title">
      <div class="dialog-header">
        <h3 id="model-config-title">Agent {modelConfigAgentName} Configuration</h3>
        <button type="button" class="dialog-close-btn" onclick={() => showModelConfigPopup = false} aria-label="Close dialog">&times;</button>
      </div>
      <div class="dialog-content">
        <div class="existing-link-info">
          <p class="dialog-info">
            Configure LLM providers for this agent. Each agent can use a different model for chat and sleep consolidation.
          </p>
        </div>
        {#if hostNote}
          <p class="dialog-route route-peer" role="note" title={modelConfigComputeHost}>{hostNote}</p>
        {/if}
        <hr class="dialog-divider">

        <label for="main-llm" class="dialog-label">Agent Main LLM:</label>
        <select id="main-llm" class="dialog-input" bind:value={modelConfigProviderAlias}>
          {#if heldMain}<option value={heldMain.value}>{heldMain.label}</option>{/if}
          {#each modelConfigProvidersList as p}
            <option value={p.alias}>{optionText(p)}</option>
          {/each}
        </select>
        {#if routeMain}<p class="dialog-route route-{routeMain.where}">{routeMain.line}</p>{/if}
        <p class="dialog-hint">Primary language model used for agent conversations.</p>
        {#if modelConfigHostOffline}
          <p class="dialog-warning" role="alert" title={modelConfigComputeHost}>
            ⚠ This agent runs on {hostName(modelConfigComputeHost)}, which is offline now, so it will not answer until that node is back or you change the Main LLM.
          </p>
        {/if}

        <label for="agent-reasoning" class="dialog-label">Reasoning effort:</label>
        <select id="agent-reasoning" class="dialog-input" bind:value={modelConfigReasoningEffort}>
          <option value="">Not set — the model decides</option>
          <option value="off">Off</option>
          {#each modelConfigEffortOptions as w}
            <option value={w.value}>{w.label}</option>
          {/each}
        </select>
        <p class="dialog-hint">
          How hard this agent thinks before answering. This is the level a chat header
          means by "Agent config", and the one used when no chat overrides it. Leave it
          unset and nothing is sent — the model applies its own default.
          {#if modelConfigEffortWords}
            The model chosen above accepts <strong>{modelConfigEffortWords.words.join(', ')}</strong>{#if modelConfigEffortWords.default}, defaulting to <strong>{modelConfigEffortWords.default}</strong>{/if} — read from the model itself, and the list offers exactly those. Change the model and the list changes with it; a level this agent already had that the new model does not know stays on the list, marked, until you replace it. Off is not one of the model's words: it is the switch that turns thinking off, and every provider takes it.
          {:else}
            This model names no words of its own, so the list is the shared scale and the provider folds it onto whatever its model can do. Off is the one value all of them accept.
          {/if}
        </p>

        <label for="agent-research-limit" class="dialog-label">Rounds without progress before the agent must answer:</label>
        <input
          id="agent-research-limit"
          class="dialog-input"
          type="number"
          min="5"
          max="60"
          step="1"
          bind:value={modelConfigResearchLimit}
        />
        <p class="dialog-hint">
          How many rounds in a row this agent may call tools without writing any text and
          without getting anything new before it is stopped and asked for its answer. New
          ground resets the count: a page, file part or address not read before in the task,
          or a shell command not run before whose output is new and not an error. From 5 to
          60; default 15. Whatever the number, 60 rounds without any text stop the agent.
          The next turn uses it.
        </p>

        <label for="agent-voice" class="dialog-label">Voice model:</label>
        <select id="agent-voice" class="dialog-input" bind:value={modelConfigVoiceProvider}>
          <option value="">Default (global{modelConfigGlobalVoice ? `: ${modelConfigGlobalVoice}` : ': automatic'})</option>
          {#if modelConfigVoiceProvider && !modelConfigVoiceRows.some(p => p.alias === modelConfigVoiceProvider)}
            <option value={modelConfigVoiceProvider}>{modelConfigVoiceProvider} — not available now</option>
          {/if}
          {#each modelConfigVoiceRows as p}
            <option value={p.alias}>{optionText(p)}</option>
          {/each}
        </select>
        <p class="dialog-hint">
          Who transcribes your voice for this agent: dictation in its chat, voice messages to its Telegram
          bot, and the default of its transcribe_audio_file tool. Runs on this node. "Default" uses the
          global voice provider.
        </p>

        <label for="sleep-llm" class="dialog-label">Sleep feature LLM:</label>
        <select id="sleep-llm" class="dialog-input" bind:value={modelConfigSleepProvider}>
          <option value="">Default (global)</option>
          {#if heldSleep}<option value={heldSleep.value}>{heldSleep.label}</option>{/if}
          {#each modelConfigProvidersList as p}
            <option value={p.alias} disabled={p.is_remote && p.peer_id !== mainConfigPeerId}>{optionText(p)}</option>
          {/each}
        </select>
        {#if routeSleep}<p class="dialog-route route-{routeSleep.where}">{routeSleep.line}</p>{/if}
        <p class="dialog-hint">Model used for sleep consolidation analysis. "Default" uses the global provider. Remote (peer) models are selectable only when the Main LLM runs on that same peer.</p>

        <label for="snapshot-llm" class="dialog-label">Snapshot summarization LLM:</label>
        <select id="snapshot-llm" class="dialog-input" bind:value={modelConfigSnapshotProvider}>
          <option value="">Default (global)</option>
          {#if heldSnapshot}<option value={heldSnapshot.value}>{heldSnapshot.label}</option>{/if}
          {#each modelConfigProvidersList as p}
            <option value={p.alias} disabled={p.is_remote && p.peer_id !== mainConfigPeerId}>{optionText(p)}</option>
          {/each}
        </select>
        {#if routeSnapshot}<p class="dialog-route route-{routeSnapshot.where}">{routeSnapshot.line}</p>{/if}
        <p class="dialog-hint">Model used to extract task-relevant parts from oversized browser snapshots (accessibility-tree). Falls back to line-based truncation when not set or the call fails. Remote (peer) models are selectable only when the Main LLM runs on that same peer.</p>

        <label for="snapshot-threshold" class="dialog-label">Snapshot summarization threshold (chars):</label>
        <input
          id="snapshot-threshold"
          class="dialog-input"
          type="number"
          min="500"
          step="500"
          bind:value={modelConfigSnapshotThreshold}
        />
        <p class="dialog-hint">Snapshots larger than this character count are summarized (LLM if configured, else line-truncated). Default 8000.</p>

        <label class="dialog-label checkbox-label" for="compaction-enabled">
          <input
            id="compaction-enabled"
            type="checkbox"
            bind:checked={modelConfigCompactionEnabled}
          />
          Summarize old tool results with a model
        </label>
        <p class="dialog-hint">Off: as the context fills, old tool results are cut to short notes. On: a model summarizes them instead.</p>

        {#if modelConfigCompactionEnabled}
          <label for="compaction-llm" class="dialog-label">Compaction LLM:</label>
          <select id="compaction-llm" class="dialog-input" bind:value={modelConfigCompactionProvider}>
            <option value="">Default (global)</option>
            {#if heldCompaction}<option value={heldCompaction.value}>{heldCompaction.label}</option>{/if}
            {#each modelConfigProvidersList as p}
              <option value={p.alias} disabled={p.is_remote && p.peer_id !== mainConfigPeerId}>{optionText(p)}</option>
            {/each}
          </select>
          {#if routeCompaction}<p class="dialog-route route-{routeCompaction.where}">{routeCompaction.line}</p>{/if}
          <p class="dialog-hint">Model used to summarize old tool results. A fast, reasoning-disabled model is recommended (reasoning adds latency without helping this task). On failure the agent degrades to deterministic truncation and notifies you.</p>

          <label for="compaction-threshold" class="dialog-label">Compaction threshold (fraction of the agent's Main LLM model context window):</label>
          <input
            id="compaction-threshold"
            class="dialog-input"
            type="number"
            min="0.1"
            max="0.95"
            step="0.05"
            bind:value={modelConfigCompactionThreshold}
          />
          <p class="dialog-hint">Fraction of the agent's main model context window (not the compaction model's). Start compacting once usage crosses it, and keep compacting each round until usage falls back below (fraction − 0.2), then stop (hysteresis). Default 0.8.</p>
        {:else if compactionOffNote}
          <p class="dialog-route route-{routeCompaction?.where}">{compactionOffNote}</p>
        {/if}

        <hr class="dialog-divider">

        <label for="retrieval-vector" class="dialog-label" title="Switching requires backend restart and re-indexing.">Retrieval Vector Backend:</label>
        <select id="retrieval-vector" class="dialog-input" bind:value={modelConfigRetrievalVector}>
          <option value="native">native (FAISS)</option>
          <option value="grafeo">grafeo (HNSW)</option>
        </select>
        <p class="dialog-hint">Vector search backend for memory retrieval. Switching requires backend restart; old index files remain on disk and are not auto-deleted.</p>

        <label for="retrieval-text" class="dialog-label" title="Switching requires backend restart and re-indexing.">Retrieval Text Backend:</label>
        <select id="retrieval-text" class="dialog-input" bind:value={modelConfigRetrievalText}>
          <option value="native">native (BM25)</option>
          <option value="grafeo">grafeo (BM25)</option>
        </select>
        <p class="dialog-hint">Text/keyword search backend. native is the safe default; grafeo is opt-in (parity work in progress).</p>
      </div>
      {#if modelConfigError}
        <p class="dialog-error" role="alert">{modelConfigError}</p>
      {/if}
      <div class="dialog-actions">
        <button type="button" class="btn-cancel" onclick={() => showModelConfigPopup = false}>Cancel</button>
        <button type="button" class="btn-save" onclick={saveModelConfig} disabled={modelConfigSaving}>
          {modelConfigSaving ? 'Saving...' : 'Save'}
        </button>
      </div>
    </div>
  </div>
{/if}

{#if showCachedPeers}
  <div class="telegram-link-dialog-overlay" role="presentation" onkeydown={(e) => e.key === 'Escape' && (showCachedPeers = false)}>
    <div class="telegram-link-dialog cached-peers-dialog" role="dialog" aria-modal="true" aria-labelledby="cached-peers-title">
      <div class="dialog-header">
        <h3 id="cached-peers-title">Cached peers ({cachedPeers.length})</h3>
        <button
          type="button"
          class="dialog-close-btn"
          onclick={() => (showCachedPeers = false)}
          aria-label="Close dialog"
        >
          ×
        </button>
      </div>
      <div class="dialog-content">
        {#if cachedPeersError}
          <p class="dialog-info">{cachedPeersError}</p>
        {:else if cachedPeers.length === 0}
          <p class="dialog-info">No cached peers.</p>
        {:else}
          <p class="dialog-info small">Newest first. Addresses are not shown.</p>
          {#each cachedPeers as peer (peer.node_id)}
            <div class="cached-peer-row">
              <div class="cached-peer-text">
                <span class="cached-peer-name">{cachedPeerName(peer)}</span>
                {#if cachedPeerSeen(peer)}<span class="cached-peer-seen">seen {cachedPeerSeen(peer)}</span>{/if}
                <code class="cached-peer-id">{peer.node_id}</code>
              </div>
              {#if peer.is_connected}
                <span class="cached-peer-connected">connected</span>
              {:else}
                <button
                  type="button"
                  class="cached-peer-forget"
                  title="Forget this peer"
                  aria-label="Forget this peer"
                  onclick={() => forgetCachedPeer(peer)}
                >×</button>
              {/if}
            </div>
          {/each}
          {#if cachedPeersConfirmingAll}
            <p class="dialog-info" role="alert">{cachedPeersRemoveAllQuestion(cachedPeers)}</p>
            <div class="dialog-actions">
              <button
                type="button"
                class="dialog-btn dialog-btn-unlink"
                onclick={forgetAllCachedPeers}
              >Confirm</button>
              <button
                type="button"
                class="dialog-btn dialog-btn-cancel"
                onclick={() => (cachedPeersConfirmingAll = false)}
              >Cancel</button>
            </div>
          {:else}
            <div class="dialog-actions">
              <button
                type="button"
                class="dialog-btn dialog-btn-cancel"
                onclick={() => copyCachedPeer('All peers', cachedPeerLines(cachedPeers))}
              >Copy all</button>
              <button
                type="button"
                class="dialog-btn dialog-btn-cancel"
                disabled={cachedPeersRemoveAllQuestion(cachedPeers) === ''}
                onclick={() => (cachedPeersConfirmingAll = true)}
              >Remove all</button>
            </div>
          {/if}
        {/if}
        {#if cachedPeersActionError}<p class="dialog-info small" role="alert">{cachedPeersActionError}</p>{/if}
        {#if cachedPeersCopied}<p class="dialog-info small" role="status">{cachedPeersCopied}</p>{/if}
      </div>
    </div>
  </div>
{/if}

{#if showTelegramLinkDialog}
  <div class="telegram-link-dialog-overlay" role="presentation" onkeydown={(e) => e.key === 'Escape' && cancelTelegramLink()}>
    <div class="telegram-link-dialog" role="dialog" aria-modal="true" aria-labelledby="telegram-dialog-title">
      <div class="dialog-header">
        <h3 id="telegram-dialog-title">
          {linkingConfigured ? 'Edit Telegram Configuration' : 'Link Agent to Telegram'}
        </h3>
        <button
          type="button"
          class="dialog-close-btn"
          onclick={cancelTelegramLink}
          aria-label="Close dialog"
        >
          ×
        </button>
      </div>
      <div class="dialog-content">
        {#if linkingConfigured}
          <div class="existing-link-info" class:paused={!linkingEnabled}>
            <div class="link-state-row">
              <p class="dialog-info link-state-text">
                {#if linkingEnabled}
                  ✓ Linked and running
                {:else}
                  ⏸ Linked but disabled — every setting below is kept
                {/if}
              </p>
              {#if onSetAgentTelegramEnabled}
                <button
                  type="button"
                  class="dialog-btn dialog-btn-toggle"
                  onclick={handleToggleEnabledFromDialog}
                  title={linkingEnabled
                    ? 'Stop the bot and keep every setting'
                    : 'Start the bot again with the settings it already has'}
                >
                  {linkingEnabled ? 'Disable' : 'Enable'}
                </button>
              {/if}
            </div>
            <p class="dialog-info small">
              Chats: {#if linkingAgent?.telegram_allowed_chat_ids?.length}{#each linkingAgent.telegram_allowed_chat_ids as chatId}<span class="chat-id-chip">{chatId}</span>{/each}{:else}none{/if}
            </p>
            <p class="dialog-info small">
              Linked at: {linkingAgent?.telegram_linked_at || 'Unknown'}
            </p>
          </div>
          <hr class="dialog-divider">
          <p class="dialog-info">
            Update the configuration below, or click "Unlink" to remove Telegram integration
            and its settings.
          </p>
        {:else}
          <p class="dialog-info">
            Configure Telegram integration for this agent. You can find your chat ID by messaging
            <a href="https://t.me/userinfobot" target="_blank" rel="noopener noreferrer">@userinfobot</a>
            on Telegram.
            <br><br>
            Create a bot via <a href="https://t.me/BotFather" target="_blank" rel="noopener noreferrer">@BotFather</a>
            to get a bot token.
          </p>
        {/if}

        <!-- Bot Token -->
        <label for="telegram-bot-token" class="dialog-label">
          Bot Token:
        </label>
        <input
          id="telegram-bot-token"
          type="password"
          bind:value={telegramBotToken}
          placeholder="123456789:ABCdefGHIjklMNOpqrsTUVwxyz"
          onkeydown={(e) => e.key === 'Enter' && confirmTelegramLink()}
          class="dialog-input"
        />

        <!-- Allowed Chat IDs -->
        <label for="telegram-chat-ids" class="dialog-label">
          Allowed Chat IDs (comma-separated):
        </label>
        <input
          id="telegram-chat-ids"
          type="text"
          bind:value={telegramAllowedChatIds}
          placeholder="123456789, 987654321"
          onkeydown={(e) => e.key === 'Enter' && confirmTelegramLink()}
          class="dialog-input"
        />
        <p class="dialog-info small">
          Enter multiple chat IDs separated by commas. Use negative IDs for groups.
        </p>

        <!-- The owner's own Telegram user id (telegram_owner_user_id) -->
        <label for="telegram-owner-user-id" class="dialog-label">
          Your Telegram user ID (owner):
        </label>
        <input
          id="telegram-owner-user-id"
          type="text"
          inputmode="numeric"
          bind:value={telegramOwnerUserId}
          placeholder="123456789"
          onkeydown={(e) => e.key === 'Enter' && confirmTelegramLink()}
          class="dialog-input"
        />
        <p class="dialog-hint">Turns from this user in a private chat with the bot count as yours and get the agent's memory; in a group chat they do not. Empty: every Telegram turn is treated as not yours.</p>

        <!-- Event Filter -->
        <span class="dialog-label">Event Filter:</span>
        <div class="event-filter-grid">
          {#each ALL_EVENT_TYPES as evt}
            <label class="event-filter-item">
              <input
                type="checkbox"
                checked={isEventSelected(evt.key)}
                onchange={() => toggleEventType(evt.key)}
              />
              {evt.label}
            </label>
          {/each}
        </div>

        <!-- Rate Limiting -->
        <div class="form-row">
          <div class="form-col">
            <label for="telegram-max-events" class="dialog-label">
              Max Events/Minute:
            </label>
            <input
              id="telegram-max-events"
              type="number"
              bind:value={telegramMaxEventsPerMinute}
              min="1"
              max="100"
              class="dialog-input"
            />
          </div>
          <div class="form-col">
            <label for="telegram-cooldown" class="dialog-label">
              Cooldown (seconds):
            </label>
            <input
              id="telegram-cooldown"
              type="number"
              bind:value={telegramCooldownSeconds}
              min="0"
              max="60"
              step="0.5"
              class="dialog-input"
            />
          </div>
        </div>

        <!-- Messages sent in a row -->
        <div class="form-row">
          <div class="form-col">
            <label for="telegram-burst-quiet" class="dialog-label">
              Join messages sent within (seconds):
            </label>
            <input
              id="telegram-burst-quiet"
              type="number"
              bind:value={telegramBurstQuietSeconds}
              min="0"
              max={BURST_QUIET_MAX_SECONDS}
              step="1"
              class="dialog-input"
            />
          </div>
        </div>
        <p class="dialog-hint">Messages you send in a row, each within this many seconds of the one before, reach the agent as one request; the agent waits that long after your last message before it starts (default 20, at most 300). A stream that never pauses is cut after three times this long. 0 means no waiting: each message goes at once, and only messages that arrive while the agent is busy are still gathered and sent together when it is free.</p>

        <!-- Transcription -->
        <label class="dialog-label checkbox-label">
          <input
            type="checkbox"
            bind:checked={telegramTranscriptionEnabled}
          />
          Enable voice message transcription
        </label>

        <!-- Unified conversation -->
        <label class="dialog-label checkbox-label">
          <input
            type="checkbox"
            bind:checked={telegramUnifiedConversation}
          />
          Share conversation history with DPC chat UI
        </label>
        <p class="dialog-hint">When enabled, messages sent via this Telegram bot will appear in the DPC chat panel and share the same conversation context.</p>

        {#if linkErrorMessage}
          <p class="dialog-error">{linkErrorMessage}</p>
        {/if}

        <div class="dialog-actions">
          <button
            type="button"
            class="dialog-btn dialog-btn-cancel"
            onclick={cancelTelegramLink}
          >
            Cancel
          </button>
          {#if linkingConfigured}
            <button
              type="button"
              class="dialog-btn dialog-btn-unlink"
              onclick={handleUnlinkFromDialog}
            >
              Unlink
            </button>
          {/if}
          <button
            type="button"
            class="dialog-btn dialog-btn-confirm"
            onclick={confirmTelegramLink}
            disabled={!telegramBotToken.trim() || !telegramAllowedChatIds.trim()}
          >
            {linkingConfigured ? 'Update Configuration' : 'Link Agent'}
          </button>
        </div>
      </div>
    </div>
  </div>
{/if}

<style>
  .sidebar {
    display: flex;
    flex-direction: column;
    gap: 1rem;
    overflow-y: auto;
    max-height: calc(100vh - 8rem);
    padding-right: 0.5rem;
  }

  .sidebar::-webkit-scrollbar {
    width: 6px;
  }

  .sidebar::-webkit-scrollbar-track {
    background: #f1f1f1;
    border-radius: 3px;
  }

  .sidebar::-webkit-scrollbar-thumb {
    background: #888;
    border-radius: 3px;
  }

  .sidebar::-webkit-scrollbar-thumb:hover {
    background: #555;
  }

  .status-bar {
    margin-bottom: 1rem;
    padding: 0.75rem;
    border: 1px solid #ccc;
    border-radius: 6px;
    background: #f9f9f9;
    text-align: center;
    font-size: 0.9rem;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.75rem;
  }

  .status-disconnected, .status-error { color: #dc3545; font-weight: bold; }
  .status-connecting { color: #ffc107; font-weight: bold; }

  .btn-small {
    padding: 0.4rem 0.8rem;
    font-size: 0.9rem;
    border: none;
    border-radius: 6px;
    background: #007bff;
    color: white;
    cursor: pointer;
  }

  .node-info, .connect-section, .context-section, .chat-list {
    background: white;
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    padding: 1rem;
  }

  /* Note: .node-info no longer has max-height restriction to prevent
     unwanted scrollbars on macOS/Ubuntu. Content naturally fits in sidebar. */

  h3 {
    margin: 0 0 0.75rem 0;
    font-size: 1.1rem;
    border-bottom: 1px solid #eee;
    padding-bottom: 0.5rem;
  }

  /* Connection Methods Collapsible Section */
  .connection-methods-details {
    margin-top: 0.75rem;
    background: #ffffff;
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    padding: 0;
    overflow: hidden;
  }

  .connection-methods-details[open] {
    border-color: #007bff;
  }

  .connection-methods-summary {
    padding: 0.75rem 1rem;
    background: linear-gradient(135deg, #f8f9fa 0%, #e9ecef 100%);
    cursor: pointer;
    list-style: none;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-weight: 600;
    color: #333;
    transition: background 0.2s;
  }

  .connection-methods-summary:hover {
    background: linear-gradient(135deg, #e9ecef 0%, #dee2e6 100%);
  }

  .connection-methods-summary::-webkit-details-marker {
    display: none;
  }

  .connection-help-content {
    padding: 1rem;
    background: #ffffff;
  }

  .connection-help-content p {
    margin: 0.5rem 0;
  }

  .node-id {
    font-family: monospace;
    font-size: 0.85rem;
    color: #555;
    word-break: break-all;
    margin: 0;
  }

  .code-line {
    margin: 0.25rem 0 0;
    font-size: 0.75rem;
    color: #555;
  }

  .code-mismatch {
    color: #92400e;
  }

  .peer-code {
    display: block;
    overflow: hidden;
    text-overflow: ellipsis;
    font-size: 0.7rem;
    font-weight: normal;
    color: #555;
  }

  .node-id-container {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
  }

  .copy-btn {
    width: auto;
    min-width: auto;
    padding: 0.3rem 0.5rem;
    font-size: 1rem;
    background: transparent;
    border: 1px solid #ddd;
    cursor: pointer;
    border-radius: 4px;
    transition: all 0.2s;
  }

  .copy-btn:hover {
    background: #f0f0f0;
    border-color: #007bff;
  }

  .small {
    font-size: 0.9rem;
    color: #666;
    margin: 0.5rem 0;
    font-style: italic;
  }

  /* OAuth login buttons */
  .btn-oauth {
    flex: 1;
    min-width: 120px;
    padding: 0.75rem 1rem;
    border: none;
    border-radius: 4px;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.5rem;
  }

  .btn-oauth:hover {
    transform: translateY(-1px);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.15);
  }

  .btn-oauth:active {
    transform: translateY(0);
  }

  .btn-google {
    background: #4285f4;
    color: white;
  }

  .btn-google:hover {
    background: #357ae8;
  }

  .btn-github {
    background: #24292e;
    color: white;
  }

  .btn-github:hover {
    background: #1b1f23;
  }

  .oauth-icon {
    font-size: 1.1rem;
    line-height: 1;
  }

  .oauth-buttons {
    display: flex;
    gap: 0.5rem;
    flex-wrap: wrap;
  }

  /* Knowledge Architecture - Context Button */
  /* DeepSeek balance pill (Phase 2b cut 2) */
  .balance-pill {
    width: 100%;
    padding: 0.5rem 1rem;
    margin-bottom: 0.5rem;
    background: #2d3142;
    color: #fff;
    border: none;
    border-left: 4px solid #4caf50;
    border-radius: 6px;
    font-size: 0.9rem;
    cursor: pointer;
    transition: all 0.2s;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .balance-pill:hover { background: #353a4d; }
  .balance-pill-label { opacity: 0.85; }
  .balance-pill-amount { font-weight: 600; font-variant-numeric: tabular-nums; }
  .balance-pill-low { border-left-color: #ffb300; }
  .balance-pill-low .balance-pill-amount { color: #ffc107; }
  .balance-pill-critical { border-left-color: #e53935; }
  .balance-pill-critical .balance-pill-amount { color: #ff6b6b; }
  /* A subscription wallet is not debited, so it carries no wallet-level
     colour of its own — neutral unless its quota says otherwise. */
  .balance-pill-neutral { border-left-color: #6c7086; }

  .btn-context {
    width: 100%;
    padding: 0.75rem 1rem;
    margin-bottom: 0.5rem;
    background: #5a67d8;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.95rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.5rem;
    box-shadow: 0 2px 8px rgba(90, 103, 216, 0.3);
  }

  .btn-context:hover {
    background: #4c51bf;
    transform: translateY(-2px);
    box-shadow: 0 4px 12px rgba(90, 103, 216, 0.4);
  }

  .btn-context:active {
    transform: translateY(0);
    box-shadow: 0 1px 4px rgba(90, 103, 216, 0.2);
  }

  .chat-list-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.5rem;
  }

  .chat-list-header h3 {
    margin: 0;
    padding: 0;
    border: none;
  }

  .btn-add-chat {
    padding: 0.3rem 0.6rem;
    background: #4CAF50;
    color: white;
    border: none;
    border-radius: 4px;
    cursor: pointer;
    font-size: 0.75rem;
    font-weight: 600;
    transition: all 0.2s;
    box-shadow: 0 2px 4px rgba(76, 175, 80, 0.3);
    white-space: nowrap;
    flex-shrink: 0;
    width: fit-content;
    min-width: auto;
  }

  .btn-add-chat:hover {
    background: #45a049;
    box-shadow: 0 4px 8px rgba(76, 175, 80, 0.4);
    transform: translateY(-1px);
  }

  .btn-add-chat:active {
    transform: translateY(0);
    box-shadow: 0 1px 3px rgba(76, 175, 80, 0.2);
  }

  .chat-buttons {
    display: flex;
    gap: 0.5rem;
  }

  .btn-agent-map {
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    min-height: 44px;
    box-sizing: border-box;
    margin-bottom: 0.5rem;
    padding: 8px 12px;
    border: 2px solid #111827;
    border-radius: 10px;
    background: transparent;
    color: #111827;
    cursor: pointer;
  }

  .btn-agent-map:hover {
    color: #1d4ed8;
    border-color: #1d4ed8;
  }

  .agent-map-label {
    font-size: 14px;
    font-weight: 800;
    letter-spacing: 0.06em;
  }

  .agent-map-summary {
    margin-left: auto;
    font-size: 13px;
    color: #4b5563;
  }

  /* The title is a ticker (MarqueeText) that scrolls only when it overflows; the whole button
     is its hover target, so the line holds still while the pointer is on the button. */
  .music-player-summary {
    min-width: 0;
    overflow: hidden;
  }
  .btn-music-player:hover :global(.marquee.run .marquee-inner),
  .btn-music-player:focus-visible :global(.marquee.run .marquee-inner) {
    animation-play-state: paused;
  }

  .btn-add-agent {
    background: #9333ea;
    box-shadow: 0 2px 4px rgba(147, 51, 234, 0.3);
  }

  .btn-add-agent:hover {
    background: #7c3aed;
    box-shadow: 0 4px 8px rgba(147, 51, 234, 0.4);
  }

  /* No row may widen the panel. `clip` (with `hidden` as the fallback) keeps the
     list from becoming a scroll container, so the peer menu can still hang below it. */
  .chat-list,
  .chat-list ul {
    overflow-x: hidden;
    overflow-x: clip;
  }

  .chat-list ul {
    list-style: none;
    padding: 0;
    margin: 0;
  }

  .chat-list li {
    margin-bottom: 0.5rem;
  }

  .peer-item {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .chat-button {
    display: flex;
    align-items: center;
    text-align: left;
    background: transparent;
    color: #333;
    border: 1px solid transparent;
    padding: 0.6rem;
    transition: all 0.2s;
    flex: 1;
    min-width: 0;
    position: relative;
  }

  .chat-button:hover {
    background: #f0f0f0;
  }

  .chat-button.active {
    background: #e0e7ff;
    border-color: #c7d2fe;
    font-weight: bold;
  }

  /* Telegram chat styling (v0.14.0+) */
  .chat-button.telegram-chat {
    background: linear-gradient(135deg, #e6f3ff 0%, #cce5ff 100%);
    border-color: #99ccff;
    color: #006699;
  }

  .chat-button.telegram-chat:hover {
    background: linear-gradient(135deg, #cce5ff 0%, #b3d9ff 100%);
    border-color: #66b3ff;
  }

  .chat-button.telegram-chat.active {
    background: linear-gradient(135deg, #b3e0ff 0%, #99d6ff 100%);
    border-color: #3399ff;
    font-weight: bold;
  }

  /* Peer name wrapper (v0.9.3) - handles overflow so badge stays visible */
  .peer-name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    flex: 1;
  }

  /* Unread message badge (v0.9.3) */
  .unread-badge {
    display: inline-block;
    background: #dc3545;
    color: white;
    font-size: 0.7rem;
    font-weight: bold;
    padding: 0.15rem 0.4rem;
    border-radius: 10px;
    margin-left: 0.5rem;
    min-width: 1.2rem;
    text-align: center;
    flex: 0 0 auto;
  }

  /* The right-hand column: a fixed box, so the x does not depend on the row's text. */
  .disconnect-btn,
  .row-menu-btn {
    flex: 0 0 28px;
    width: 28px;
    height: 28px;
    padding: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    background: transparent;
    color: #999;
    font-size: 1.25rem;
    line-height: 1;
    border: 1px solid transparent;
  }

  .disconnect-btn:hover:not(:disabled),
  .row-menu-btn:hover:not(:disabled),
  .row-menu-btn[aria-expanded="true"] {
    background: #ffebee;
    color: #dc3545;
  }

  /* The peer row's menu: Disconnect and Block behind one button. */
  .row-menu {
    position: relative;
  }

  .row-menu-list {
    position: absolute;
    top: calc(100% + 2px);
    right: 0;
    z-index: 20;
    min-width: 8rem;
    padding: 0.25rem;
    background: white;
    border: 1px solid #e0e0e0;
    border-radius: 6px;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
  }

  .row-menu-item {
    display: block;
    width: 100%;
    padding: 0.4rem 0.7rem;
    background: transparent;
    color: #333;
    font-size: 0.85rem;
    text-align: left;
    border-radius: 4px;
  }

  .row-menu-item:hover:not(:disabled) {
    background: #ffebee;
    color: #dc3545;
  }

  /* Agent button styles (Phase 4) */
  .agent-button {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 0.2rem;
    width: 100%;
  }

  /* First line: never wraps. The model chip shrinks first, the name keeps a floor. */
  .agent-button .agent-line {
    display: flex;
    flex-wrap: nowrap;
    align-items: center;
    gap: 0.35rem;
    min-width: 0;
  }

  /* The state line under the name: a dot, the map's words, the waiting-chat count. */
  .agent-button .agent-status {
    flex: 0 0 auto;
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    font-size: 0.75rem;
    font-weight: normal;
    color: #4b5563;
  }
  .status-dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 8px; background: #9ca3af; }
  .status-dot.working { background: #16a34a; }
  .status-dot.waiting { background: #d97706; }
  .status-dot.idle { background: #9ca3af; }
  .status-line { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .status-chip {
    flex: 0 0 auto;
    padding: 1px 6px;
    border-radius: 5px;
    background: #fef3c7;
    color: #92400e;
  }

  .agent-button .agent-name {
    flex: 1 1 0;
    min-width: 5ch;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .agent-button .agent-provider {
    font-size: 0.65rem;
    color: #6c7086;
    background: #313244;
    padding: 0.1rem 0.3rem;
    border-radius: 3px;
    cursor: pointer;
    transition: background 0.2s;
    flex: 0 1 auto;
    min-width: 0;
    max-width: 40%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .agent-button .agent-provider:hover {
    background: #45475a;
    color: #cdd6f4;
  }

  .no-peers {
    text-align: center;
    color: #999;
    font-style: italic;
    padding: 1rem;
  }

  .section-divider {
    list-style: none;
    padding: 8px 12px 4px;
    font-size: 0.7rem;
    color: #6c7086;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    font-weight: 600;
  }

  .member-count {
    font-size: 0.7rem;
    color: #6c7086;
    margin-left: 4px;
  }

  .add-group-item {
    list-style: none;
    padding: 2px 8px;
  }

  .add-group-btn {
    width: 100%;
    padding: 6px 12px;
    border: 1px dashed #45475a;
    border-radius: 6px;
    background: transparent;
    color: #6c7086;
    cursor: pointer;
    font-size: 0.8rem;
    transition: all 0.15s;
  }

  .add-group-btn:hover:not(:disabled) {
    border-color: #89b4fa;
    color: #89b4fa;
    background: rgba(137, 180, 250, 0.05);
  }

  .add-group-btn:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .cached-info {
    font-size: 0.8rem;
    color: #666;
    margin-top: 0.5rem;
    padding: 0.4rem;
    background: #f0f0f0;
    border-radius: 4px;
    text-align: center;
  }

  /* The count is a button that opens the list; it keeps the line's look. */
  .cached-info-btn {
    display: block;
    width: 100%;
    border: none;
    cursor: pointer;
    font-family: inherit;
  }

  .cached-info-btn:hover {
    background: #e4e4e4;
    color: #333;
  }

  .cached-peers-dialog {
    max-width: 560px;
  }

  .cached-peer-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.6rem 0;
    border-bottom: 1px solid #eee;
  }

  /* Selectable on purpose: the buttons are the easy way, a hand-made selection the fallback. */
  .cached-peer-text {
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    min-width: 0;
    user-select: text;
    -webkit-user-select: text;
  }

  .cached-peer-name {
    font-weight: 600;
    color: #333;
  }

  .cached-peer-seen {
    font-size: 0.75rem;
    color: #888;
  }

  .cached-peer-forget {
    flex: none;
    width: 1.75rem;
    height: 1.75rem;
    border: none;
    border-radius: 4px;
    background: transparent;
    color: #888;
    font-size: 1.2rem;
    line-height: 1;
    cursor: pointer;
  }

  .cached-peer-forget:hover {
    background: #fdecea;
    color: #d32f2f;
  }

  .cached-peer-connected {
    flex: none;
    font-size: 0.75rem;
    color: #888;
  }

  .cached-peer-id {
    font-size: 0.8rem;
    color: #444;
    word-break: break-all;
    user-select: text;
    -webkit-user-select: text;
  }

  /* DPC URI Styles - Redesigned for better UX */
  .dpc-uris-section {
    margin-top: 1rem;
    margin-bottom: 0.5rem;
  }

  .uri-details {
    background: #ffffff;
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    padding: 0;
    overflow: hidden;
  }

  .uri-details[open] {
    border-color: #007bff;
  }

  .uri-summary {
    padding: 0.75rem 1rem;
    background: linear-gradient(135deg, #f8f9fa 0%, #e9ecef 100%);
    cursor: pointer;
    list-style: none;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-weight: 600;
    color: #495057;
    transition: background 0.2s;
    user-select: none;
  }

  .uri-summary::-webkit-details-marker {
    display: none;
  }

  .uri-summary:hover {
    background: linear-gradient(135deg, #e9ecef 0%, #dee2e6 100%);
  }

  .uri-icon {
    font-size: 1.2rem;
  }

  .uri-title {
    flex: 1;
    font-size: 0.9rem;
  }

  .uri-help-text {
    padding: 0.5rem 1rem 0.75rem;
    font-size: 0.75rem;
    color: #6c757d;
    background: #f8f9fa;
    border-bottom: 1px solid #e9ecef;
  }

  .uri-card {
    padding: 0.75rem 1rem;
    border-bottom: 1px solid #f0f0f0;
    transition: background 0.2s;
  }

  .uri-card:last-of-type {
    border-bottom: none;
  }

  .uri-card:hover {
    background: #f8f9fa;
  }

  .uri-card-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
  }

  .ip-badge {
    flex: 1;
    font-family: 'Courier New', monospace;
    font-size: 0.9rem;
    font-weight: 600;
    color: #0056b3;
    padding: 0.4rem 0.6rem;
    background: #e7f1ff;
    border-radius: 6px;
    border: 1px solid #b3d7ff;
  }

  .ip-badge.external {
    color: #0d6e2b;
    background: #d1f4e0;
    border: 1px solid #7fd99f;
  }

  .copy-btn-icon {
    width: auto;
    min-width: auto;
    padding: 0.3rem 0.5rem;
    font-size: 1rem;
    background: transparent;
    border: 1px solid #ddd;
    cursor: pointer;
    border-radius: 4px;
    transition: all 0.2s;
    flex-shrink: 0;
  }

  .copy-btn-icon:hover {
    background: #f0f0f0;
    border-color: #007bff;
  }

  .copy-btn-icon:active {
    background: #e0e0e0;
  }

  .uri-full-details {
    margin-top: 0.5rem;
  }

  .uri-full-details summary {
    display: none;
  }

  .show-uri-btn {
    display: inline-block !important;
    font-size: 0.75rem;
    color: #007bff;
    cursor: pointer;
    padding: 0.3rem 0.6rem;
    background: #f0f7ff;
    border: 1px solid #cce5ff;
    border-radius: 4px;
    margin-top: 0.4rem;
    transition: all 0.2s;
    user-select: none;
  }

  .show-uri-btn:hover {
    background: #e0f0ff;
    border-color: #99ccff;
  }

  .uri-full-text {
    display: block;
    margin-top: 0.5rem;
    padding: 0.6rem;
    font-family: 'Courier New', monospace;
    font-size: 0.7rem;
    color: #495057;
    background: #f8f9fa;
    border: 1px solid #dee2e6;
    border-radius: 4px;
    word-break: break-all;
    line-height: 1.5;
  }

  .hub-login-section {
    padding: 0.75rem;
    background: #ffffff;
    border-radius: 8px;
  }

  .hub-mode-content {
    padding: 1rem;
  }

  .mode-badge {
    display: inline-block;
    padding: 0.5rem 1rem;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.9rem;
    margin-bottom: 0.75rem;
  }

  .mode-badge.fully-online {
    background: #d4edda;
    color: #155724;
    border: 1px solid #c3e6cb;
  }

  .mode-badge.hub-offline {
    background: #fff3cd;
    color: #856404;
    border: 1px solid #ffeaa7;
  }

  .mode-badge.fully-offline {
    background: #f8d7da;
    color: #721c24;
    border: 1px solid #f5c6cb;
  }

  .mode-description {
    font-size: 0.85rem;
    color: #666;
    margin: 0 0 1rem 0;
    font-style: italic;
  }

  .info-text {
    font-size: 0.85rem;
    color: #666;
    margin: 0.5rem 0;
  }

  .features-list {
    list-style: none;
    padding: 0.5rem 0;
    margin: 0;
  }

  .features-list li {
    padding: 0.5rem 1rem;
    font-size: 0.85rem;
    border-bottom: 1px solid #f0f0f0;
  }

  .features-list li:last-child {
    border-bottom: none;
  }

  .feature-available {
    color: #28a745;
  }

  .feature-unavailable {
    color: #dc3545;
  }

  .peer-count {
    color: #666;
    font-size: 0.75rem;
    margin-left: 0.5rem;
    font-weight: normal;
  }

  .small-detail {
    font-size: 0.75rem;
    color: #999;
    display: block;
    margin-top: 0.2rem;
  }

  button {
    width: 100%;
    padding: 0.75rem;
    border: none;
    border-radius: 6px;
    background: #007bff;
    color: white;
    font-size: 1rem;
    cursor: pointer;
    transition: background 0.2s;
  }

  button:hover:not(:disabled) {
    background: #0056b3;
  }

  button:disabled {
    background: #a0a0a0;
    cursor: not-allowed;
  }

  input {
    width: 100%;
    padding: 0.75rem;
    border: 1px solid #ccc;
    border-radius: 6px;
    font-size: 1rem;
    font-family: inherit;
    box-sizing: border-box;
    margin-bottom: 0.5rem;
  }

  /* Right-hand column of a chat row: controls sit flush right, in fixed-size boxes. */
  .row-actions {
    flex: 0 0 auto;
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 0.25rem;
  }

  /* One Telegram control, one width in all three states (not linked, linked, paused). */
  .telegram-action-btn {
    flex: 0 0 auto;
    width: 2.6rem;
    height: 28px;
    padding: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    white-space: nowrap;
    background: transparent;
    color: #0088cc;
    font-size: 0.75rem;
    border: 1px solid #0088cc;
    min-width: auto;
    border-radius: 4px;
    cursor: pointer;
    transition: all 0.2s;
  }

  .telegram-action-btn.linked {
    background: #0088cc;
    color: white;
  }

  .telegram-action-btn.linked:hover:not(:disabled) {
    background: #0077b6;
  }

  .telegram-action-btn.paused,
  .telegram-action-btn.paused:hover:not(:disabled) {
    background: #8a8a8a;
    border-color: #8a8a8a;
    color: white;
  }

  .telegram-action-btn:hover:not(:disabled) {
    background: #e6f3ff;
    transform: translateY(-1px);
  }

  .telegram-action-btn:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .agent-host-offline {
    font-size: 0.65rem;
    color: #f9e2af;
    background: rgba(249, 226, 175, 0.12);
    border: 1px solid rgba(249, 226, 175, 0.4);
    padding: 0.1rem 0.3rem;
    border-radius: 3px;
    cursor: pointer;
    white-space: nowrap;
    flex: 0 0 auto;
  }

  /* The main model is not among this node's providers: the offline badge's colours,
     but it gives way to the name instead of pushing the row wider. */
  .agent-model-missing {
    font-size: 0.65rem;
    color: #f9e2af;
    background: rgba(249, 226, 175, 0.12);
    border: 1px solid rgba(249, 226, 175, 0.4);
    padding: 0.1rem 0.3rem;
    border-radius: 3px;
    cursor: pointer;
    white-space: nowrap;
    flex: 0 1 auto;
    min-width: 0;
    max-width: 45%;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .agent-effort {
    font-size: 0.68rem;
    padding: 1px 5px;
    border-radius: 3px;
    background: var(--bg-tertiary, #2a2a2a);
    color: var(--text-secondary, #999);
    border: 1px solid var(--border-color, #3a3a3a);
    cursor: pointer;
    white-space: nowrap;
    flex: 0 0 auto;
  }

  /* Telegram Link Dialog */
  .telegram-link-dialog-overlay {
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    bottom: 0;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
    padding: 1rem;
  }

  .telegram-link-dialog {
    background: white;
    border-radius: 8px;
    max-width: 680px;
    width: 100%;
    max-height: calc(100vh - 2rem);
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.15);
  }

  .dialog-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 1rem 1.5rem;
    border-bottom: 1px solid #e0e0e0;
  }

  .dialog-header h3 {
    margin: 0;
    padding: 0;
    border: none;
    font-size: 1.1rem;
  }

  .dialog-close-btn {
    background: transparent;
    border: none;
    font-size: 1.5rem;
    color: #666;
    cursor: pointer;
    padding: 0;
    width: auto;
    min-width: auto;
    line-height: 1;
  }

  .dialog-close-btn:hover {
    background: transparent;
    color: #333;
  }

  .dialog-content {
    padding: 1.5rem;
    overflow-y: auto;
    flex: 1 1 auto;
  }

  .dialog-info {
    font-size: 0.9rem;
    color: #666;
    margin-bottom: 1rem;
    line-height: 1.5;
  }

  .dialog-info a {
    color: #0088cc;
    text-decoration: none;
  }

  .dialog-info a:hover {
    text-decoration: underline;
  }

  .dialog-label {
    display: block;
    font-weight: 600;
    margin-bottom: 0.5rem;
    color: #333;
  }

  .dialog-input {
    width: 100%;
    padding: 0.75rem;
    border: 1px solid #ccc;
    border-radius: 6px;
    font-size: 1rem;
    font-family: inherit;
    box-sizing: border-box;
    margin-bottom: 0.5rem;
  }

  .dialog-error {
    color: #dc3545;
    font-size: 0.85rem;
    margin: -0.25rem 0 0.5rem 0;
  }

  .dialog-warning {
    color: #b8860b;
    background: rgba(255, 193, 7, 0.12);
    border: 1px solid rgba(255, 193, 7, 0.5);
    border-radius: 4px;
    padding: 0.4rem 0.6rem;
    font-size: 0.85rem;
    line-height: 1.4;
    margin: 0 0 0.5rem 0;
  }

  /* Where a chosen model's calls go. The sentence says it; the colour only echoes it. */
  .dialog-route {
    font-size: 0.8rem;
    line-height: 1.4;
    margin: -0.25rem 0 0.35rem 0;
    padding: 0.2rem 0.5rem;
    border-left: 3px solid #888;
    color: #888;
  }
  .dialog-route.route-local { border-left-color: #2e8b57; color: #2e8b57; }
  .dialog-route.route-lan { border-left-color: #4a7fb5; color: #4a7fb5; }
  .dialog-route.route-vendor { border-left-color: #c77700; color: #b8860b; }
  .dialog-route.route-peer { border-left-color: #c77700; color: #b8860b; }
  .dialog-route.route-unknown { border-left-color: #888; color: #888; }

  .dialog-hint {
    color: #888;
    font-size: 0.8rem;
    margin: -0.25rem 0 0.5rem 0;
    line-height: 1.4;
  }

  .event-filter-grid {
    display: flex;
    flex-wrap: wrap;
    margin-bottom: 0.75rem;
    padding: 0.5rem;
    background: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 4px;
  }

  .event-filter-item {
    width: 50%;
    box-sizing: border-box;
    padding: 0.2rem 0.5rem 0.2rem 0;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    font-size: 0.8rem;
    color: #333;
    cursor: pointer;
    white-space: nowrap;
  }

  .event-filter-item input[type="checkbox"] {
    width: auto;
    flex-shrink: 0;
    cursor: pointer;
  }

  .dialog-actions {
    display: flex;
    gap: 0.5rem;
    margin-top: 1rem;
  }

  .dialog-btn {
    flex: 1;
    padding: 0.75rem 1rem;
    border: none;
    border-radius: 6px;
    font-size: 0.95rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }

  .dialog-btn-cancel {
    background: #e0e0e0;
    color: #333;
  }

  .dialog-btn-cancel:hover {
    background: #d0d0d0;
  }

  .dialog-btn-cancel:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .dialog-btn-confirm {
    background: #0088cc;
    color: white;
  }

  .dialog-btn-confirm:hover:not(:disabled) {
    background: #0077b3;
  }

  .dialog-btn-confirm:disabled {
    background: #a0c4e8;
    cursor: not-allowed;
  }

  .dialog-btn-unlink {
    background: #d32f2f;
    color: white;
  }
  .dialog-btn-toggle {
    background: #6d6d6d;
    color: white;
  }
  .dialog-btn-toggle:hover {
    background: #565656;
  }
  .link-state-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem 0.75rem;
    max-width: 100%;
  }
  .link-state-text {
    margin: 0;
    flex: 1 1 auto;
    /* Without this a flex item refuses to shrink below its longest word, which
       is what pushes a sibling out of the box. */
    min-width: 0;
  }
  .link-state-row .dialog-btn-toggle {
    /* width is spelled out because .dialog-btn is flex:1 for the footer row,
       and a grown button here squeezes the sentence into one word per line. */
    flex: 0 0 auto;
    width: auto;
    max-width: 100%;
    padding: 0.3rem 0.9rem;
    font-size: 0.8rem;
    white-space: nowrap;
  }
  .chat-id-chip {
    display: inline-block;
    background: rgba(0, 0, 0, 0.07);
    border-radius: 4px;
    padding: 0.05rem 0.35rem;
    margin-right: 0.3rem;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .existing-link-info.paused {
    background: #f1f1f1;
  }

  .dialog-btn-unlink:hover {
    background: #c62828;
  }

  /* New form elements for expanded Telegram dialog */
  .existing-link-info {
    background: #e8f5e9;
    padding: 0.75rem;
    border-radius: 6px;
    margin-bottom: 1rem;
  }

  .existing-link-info .dialog-info {
    margin: 0;
  }

  .dialog-divider {
    border: none;
    border-top: 1px solid #e0e0e0;
    margin: 1rem 0;
  }

  .form-row {
    display: flex;
    gap: 1rem;
    margin-bottom: 1rem;
  }

  .form-col {
    flex: 1;
  }

  .form-col .dialog-label {
    margin-bottom: 0.25rem;
  }

  .checkbox-label {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-weight: 600;
    margin-bottom: 1rem;
    cursor: pointer;
  }

  .checkbox-label input[type="checkbox"] {
    width: 1.2rem;
    height: 1.2rem;
    cursor: pointer;
  }

  .small {
    font-size: 0.85rem;
    color: #666;
  }

  .dialog-info.small {
    font-size: 0.85rem;
    color: #666;
    margin-top: 0.25rem;
  }
</style>
