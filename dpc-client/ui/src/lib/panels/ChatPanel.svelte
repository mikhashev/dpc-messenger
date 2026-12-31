<!-- src/lib/panels/ChatPanel.svelte -->
<!-- Chat input orchestration panel (Phase 3 Step 4) -->
<!-- Owns: input state, draft, file transfer UI, context toggle, resize handle, mention autocomplete -->

<script lang="ts">
  import type { Writable } from 'svelte/store';
  import { get } from 'svelte/store';
  import FileTransferUI from '$lib/components/FileTransferUI.svelte';
  import { cancelNotice, refusalNotice, unansweredNotice, notOfferedNotice, savedOnlyHereNotice } from '$lib/fileTransferNotice';
  import VoiceRecorder from '$lib/components/VoiceRecorder.svelte';
  import TokenWarningBanner from '$lib/components/TokenWarningBanner.svelte';
  import ProviderRetryBanner from '$lib/components/ProviderRetryBanner.svelte';
  import IntegrityWarningBanner from '$lib/components/IntegrityWarningBanner.svelte';
  import AgentTaskBoard from '$lib/components/AgentTaskBoard.svelte';
  import { fitChatPanelHeight } from '$lib/utils/chatPanelHeight';
  import { sentAttachments, takeRecordId, upsertById } from '$lib/utils/telegramLiveMessage';
  import { knowledgeVoteStatus } from '$lib/services/knowledge';
  import { openVotes, voteNoticeText, voteOfChat } from '$lib/services/openVotes';
  import { openSessionVotes, sessionVoteNotice, sessionVoteOfChat, showSessionVote } from '$lib/services/openSessionVotes';
  import {
    connectionStatus,
    nodeStatus,
    groupChats,
    fileTransferOffer,
    filePreparationByChat,
    clearFilePreparationForChat,
    activeFileTransfers,
    fileTransferComplete,
    fileTransferCancelled,
    integrityWarnings,
    firewallRulesUpdated,
    telegramLinkedChats,
    sendCommand,
    sendFile,
    sendVoiceMessage,
    cancelFileTransfer,
    sendToTelegram,
    sendGroupMessage,
    sendGroupAttachments,
    sendGroupImage,
    sendGroupVoiceMessage,
    sendGroupFile,
    sendP2pAttachments,
    userMessageConfirmed,
    coreMessages,
    agentsList,
    providersList,
    peerProviders,
    isCommandTimeoutError,
    isSocketClosedError,
    type ComposerAttachmentPayload,
  } from '$lib/coreService';
  import { aiChatWindow, selectedModelRow } from '$lib/utils/chatEffort';
  import { estimateConversationUsage } from '$lib/tokenEstimator';
  import { showNotificationIfBackground } from '$lib/notificationService';
  import { offerOpensDialog, offerQuestion } from '$lib/fileTransferPermission';
  import { offerCardKey } from '$lib/utils/fileOfferCards';
  import { untrack, onDestroy } from 'svelte';
  import { confirmAsync } from '$lib/utils/dialog';
  import {
    appendToChatDraft,
    clearParkedAttachments,
    clearParkedFile,
    clearParkedVoicePreview,
    collectParkedVoicePreviews,
    hasParkedVoicePreview,
    parkAttachmentsInChat,
    parkImageInChat,
    restoreVoicePreviewToChat,
    switchChatAttachments,
    switchChatDraft,
    type ParkedComposerAttachments,
  } from '$lib/utils/chatDraftInputs';
  import { chatInstructionSet, DEFAULT_AI_CHAT_NAME } from '$lib/utils/aiChatStore';
  import { agentAliasToSend, chatTextSelection, providerSelection } from '$lib/utils/rememberedProvider';
  import { applyUserMessageConfirmed, unconfirmedUserBubbles } from '$lib/utils/liveMessageIdentity';
  import { checkSendCommandResult, setSendingChat, settlePendingBubbleByResult } from '$lib/utils/liveBundleMerge';
  import type { Message, Mention, MessageAttachment } from '$lib/types.js';
  import { getLocalFileSize } from '$lib/fileSendTimeout';
  import {
    MAX_COMPOSER_ATTACHMENTS,
    appendComposerAttachments,
    composerCapNotice,
    composerHasContent,
    hasDescribableImage,
    pendingFileAttachment,
    pendingFileFrom,
    pendingImageAttachment,
    removeComposerAttachment,
    type PendingComposerAttachment,
    type PendingFile,
    type PendingImage,
  } from '$lib/utils/pendingAttachment';
  import {
    AGENT_SEND_CONFIRM_TIMEOUT_MS, HeldSendTimers, bubbleAttachmentFor, composerAfterLateConfirmation,
    composerAfterRefusal, composerAfterTimeout, confirmTimeoutForAgentSend, confirmedAttachments, fileButtonEnabled, fileButtonTitle,
    lateConfirmationNoticeFor, pickedFileAttachment, recordingAttachment, refusalNoticeFor,
    takesAgentAttachments, unconfirmedNoticeFor,
    type AgentChatAttachment, type HeldAgentSend, type UnconfirmedRestore,
  } from '$lib/utils/agentChatAttachment';
  import { groupRecordingRoute, groupRecordingSentNotice } from '$lib/utils/groupRecording';
  import {
    cleanupTranscribedVoicePreview,
    discardVoicePreview,
    isTauriEnvironment,
    joinDpcTempPath,
    removeTempFile,
    removeVoiceTempFile,
  } from '$lib/utils/voiceCleanup';
  import { logAction } from '$lib/utils/actionLog';

  type AIChatMeta = {
    name: string;
    provider: string;
    instruction_set_name?: string;
    profile_name?: string;
    llm_provider?: string;
    compute_host?: string;
  };

  type TokenUsage = {
    used: number;
    limit: number;
    windowUnknown?: boolean;
    historyTokens?: number;
    tokensAfterLastResponse?: number;
    tokensAfterLastResponseAt?: string | null;
  };

  type InstructionSets = {
    schema_version: string;
    default: string;
    sets: Record<string, { name: string; description: string }>;
  };

  const DEFAULT_TOKEN_LIMIT = 16384;

  // ---------------------------------------------------------------------------
  // Props
  // ---------------------------------------------------------------------------
  let {
    activeChatId,
    chatHistories,
    commandToChatMap,
    persistCommandToChatMap,
    agentChatToAgentId,
    aiChats,
    chatProviders,
    chatEfforts,
    selectedTextProvider,
    selectedVisionProvider,
    selectedVoiceProvider,
    clearAgentStreaming,
    autoScroll,
    setChatLoading,
    isLoading,
    tokenUsageMap,
    availableInstructionSets,
    currentContextHash,
    lastSentContextHash,
    peerContextHashes,
    lastSentPeerHashes,
    peerDisplayNames,
    autoTranscribeEnabled,
    whisperModelLoading,
    groupPanelRef = null,
    chatPanelHeight = $bindable(600),
    showAgentBoard = $bindable(false),
    currentInput = $bindable(''),
    isSleeping = false,
    onOpenVote = null,
    onEndSession,
    isExtracting = false,
    onCancelExtraction,
  }: {
    activeChatId: string;
    chatHistories: Writable<Map<string, Message[]>>;
    commandToChatMap: Map<string, string>;
    persistCommandToChatMap?: () => void;
    agentChatToAgentId: Map<string, string>;
    aiChats: Writable<Map<string, AIChatMeta>>;
    chatProviders: Writable<Map<string, string>>;
    chatEfforts: Writable<Map<string, string>>;
    selectedTextProvider: string;
    selectedVisionProvider: string;
    selectedVoiceProvider: string;
    clearAgentStreaming: () => void;
    autoScroll: () => void;
    setChatLoading: (chatId: string, loading: boolean) => void;
    isLoading: boolean;
    tokenUsageMap: Map<string, TokenUsage>;
    availableInstructionSets: InstructionSets | null;
    currentContextHash: string;
    lastSentContextHash: Map<string, string>;
    peerContextHashes: Map<string, string>;
    lastSentPeerHashes: Map<string, Map<string, string>>;
    peerDisplayNames: Map<string, string>;
    autoTranscribeEnabled: boolean;
    whisperModelLoading: boolean;
    isSleeping?: boolean;
    groupPanelRef?: any;
    chatPanelHeight?: number;
    showAgentBoard?: boolean;
    currentInput?: string;
    onOpenVote?: ((proposalId: string) => void) | null;
    /** The page's Extract Knowledge handler, shared with SessionControls. */
    onEndSession: (conversationId: string) => void | Promise<void>;
    /** Whether the active chat is extracting (the page's extractingChats), and its Cancel. */
    isExtracting?: boolean;
    onCancelExtraction?: (conversationId: string) => void | Promise<void>;
  } = $props();

  const selfNodeId = $derived($nodeStatus?.node_id || '');
  const openVote = $derived(voteOfChat($openVotes, activeChatId, selfNodeId));
  const sessionVote = $derived(sessionVoteOfChat($openSessionVotes, activeChatId, selfNodeId));

  // Where a recording can actually go. An AI or agent chat has no node to
  // send audio to, and a group of one with no agent routes to dictation
  // (ADR-032 Part B) — in both the "Send" button would quietly do the other
  // thing. A group of one with agents keeps the recording as its audio file
  // for them (groupRecordingRoute, Mike 2026-11-26).
  function voiceAudioSinkExists(chatId: string): boolean {
    if (!chatId || chatId === 'local_ai' || chatId.startsWith('ai_') || chatId.startsWith('agent_')) {
      return false;
    }
    if (chatId.startsWith('group-')) {
      return groupRecordingRoute($groupChats.get(chatId)) !== 'dictation';
    }
    return true;
  }

  // Expose input value for GroupPanel's handleMentionSelect
  export function getInputValue(): string { return currentInput; }
  export function setInputValue(val: string) { currentInput = val; }

  // ---------------------------------------------------------------------------
  // State (owned by ChatPanel)
  // ---------------------------------------------------------------------------
  let chatDraftInputs = $state(new Map<string, string>());
  type VoicePreview = { blob: Blob; duration: number; filePath?: string };
  let voicePreview = $state<VoicePreview | null>(null);
  let isTranscribing = $state(false);
  const transcribingPreviews = new Set<VoicePreview>();
  let pendingAttachments = $state<PendingComposerAttachment[]>([]);
  let describeForAgents = $state(false); // "Describe for agents (VL)" toggle for message images
  let parkedAttachments = $state(
    new Map<string, ParkedComposerAttachments<PendingImage, PendingFile, VoicePreview, PendingComposerAttachment>>()
  );

  // Resize
  let isResizing = $state(false);
  let resizeStartY = 0;
  let resizeStartHeight = 0;

  // File offer (incoming from peer)
  let lastNotifiedOffer = '';
  let showFileOfferToast = $state(false);
  let fileOfferToastMessage = $state('');

  // Sends into an agent chat with attachment(s) that core has not yet confirmed,
  // by command id: a refusal puts the words and attachments back (HeldAgentSend).
  const heldAgentSends = new Map<string, HeldAgentSend<PendingFile, VoicePreview, PendingComposerAttachment>>();
  const heldSendTimers = new HeldSendTimers(AGENT_SEND_CONFIRM_TIMEOUT_MS);
  const unconfirmedAgentSends = new Map<string, UnconfirmedRestore<PendingFile, VoicePreview, PendingComposerAttachment>>();
  onDestroy(() => {
    heldSendTimers.clear();
    heldAgentSends.clear();
    unconfirmedAgentSends.clear();
    const previewsToCleanup: VoicePreview[] = [];
    if (voicePreview !== null) previewsToCleanup.push(voicePreview);
    previewsToCleanup.push(...collectParkedVoicePreviews(parkedAttachments));
    parkedAttachments = new Map();
    for (const preview of previewsToCleanup) {
      const keepTempFile = isTranscribing && transcribingPreviews.has(preview);
      void discardVoicePreview(
        preview,
        () => {
          if (voicePreview === preview) voicePreview = null;
        },
        { keepTempFile },
      );
    }
  });
  let sendingChats = $state<Set<string>>(new Set());
  const isSendingFile = $derived(sendingChats.has(activeChatId));
  function markChatSending(targetChatId: string, sending: boolean) {
    sendingChats = setSendingChat(sendingChats, targetChatId, sending);
  }

  // Context toggle
  let contextPanelCollapsed = $state(false);
  let includePersonalContext = $state(false);
  let selectedAIScope = $state('');
  let availableAIScopes = $state<string[]>([]);
  let aiScopesLoaded = $state(false);
  let selectedPeerContexts = $state(new Set<string>());

  // Non-reactive draft tracker
  let previousChatId = '';

  // ---------------------------------------------------------------------------
  // Derived state
  // ---------------------------------------------------------------------------
  // 2026-09-18: mirrors service.py's is_agent_conversation. An agent never gets
  // context injected (nor ai_scope), so the checkbox would promise nothing there.
  let isAgentChat = $derived(
    $chatProviders.get(activeChatId) === 'dpc_agent' ||
    (agentChatToAgentId.get(activeChatId) ?? activeChatId).startsWith('agent_')
  );
  // A 1:1 agent chat: a recording can go to the agent as audio and the paperclip
  // attaches a file for it (ADR-051 Phase 0). Never a group: a group of one with
  // agents takes a recording as its own audio file (sendsAudioToGroup below).
  let agentTakesAttachments = $derived(takesAgentAttachments(activeChatId, isAgentChat));
  // A group whose only node is this one, with agents: "Send as audio" keeps the
  // recording in the group as an audio file for them, beside dictation (Mike 2026-11-26).
  let sendsAudioToGroup = $derived(
    activeChatId.startsWith('group-') && groupRecordingRoute($groupChats.get(activeChatId)) === 'audio_file'
  );
  // The agent's own Voice model (Agent Configuration); '' = the node's automatic choice.
  let agentVoiceAlias = $derived(
    (($agentsList || []).find((a: any) => a.agent_id === (agentChatToAgentId.get(activeChatId) ?? activeChatId)) as any)
      ?.voice_provider_alias || ''
  );
  let currentTokenUsage = $derived(tokenUsageMap.get(activeChatId) || { used: 0, limit: 0 });
  // Same window as the header's counter (+page.svelte aiChatLimit).
  let aiChatLimit = $derived(
    $aiChats.has(activeChatId) && !isAgentChat && !activeChatId.startsWith('telegram-')
      ? aiChatWindow(selectedModelRow(selectedTextProvider, $providersList as any[], $peerProviders as any), currentTokenUsage.limit)
      : currentTokenUsage.limit
  );
  let effectiveTokenUsage = $derived({
    used: currentTokenUsage.used,
    limit: aiChatLimit > 0 ? aiChatLimit : DEFAULT_TOKEN_LIMIT,
    historyTokens: currentTokenUsage.historyTokens ?? 0,
    tokensAfterLastResponse: currentTokenUsage.tokensAfterLastResponse ?? 0,
    tokensAfterLastResponseAt: currentTokenUsage.tokensAfterLastResponseAt ?? null,
  });
  let estimatedUsage = $derived(estimateConversationUsage(effectiveTokenUsage, currentInput));
  let tokenWarningLevel = $derived(
    !$aiChats.has(activeChatId) || currentTokenUsage.windowUnknown
      ? 'none'
      : estimatedUsage.percentage >= 1.0
        ? 'critical'
        : estimatedUsage.percentage >= 0.9
          ? 'warning'
          : 'none'
  );
  let showTokenBanner = $derived(tokenWarningLevel === 'critical' || tokenWarningLevel === 'warning');

  let isPeerConnected = $derived(
    activeChatId.startsWith('ai_') || activeChatId === 'local_ai'
      ? true
      : activeChatId.startsWith('group-')
        ? true  // Group chats always allow sending — agents respond locally, peers optional
        : ($nodeStatus?.peer_info?.some((p: any) => p.node_id === activeChatId) ?? false)
  );

  let isTelegramChat = $derived(activeChatId.startsWith('telegram-'));
  let fileButtonState = $derived({
    chatId: activeChatId, isAgentChat, connected: $connectionStatus === 'connected', isLoading,
    isPeerConnected, isTelegramChat, isSleeping: activeChatId.startsWith('agent_') && !!isSleeping,
  });
  let isActuallyAIChat = $derived($aiChats.has(activeChatId) && !activeChatId.startsWith('telegram-'));
  let isGroupChat = $derived(activeChatId.startsWith('group-'));
  // Measured against the default limit when the window is unknown: nothing to be full of.
  let isContextWindowFull = $derived(isActuallyAIChat && !currentTokenUsage.windowUnknown && estimatedUsage.percentage >= 1.0);

  let localContextUpdated = $derived(
    currentContextHash && lastSentContextHash.get(activeChatId) !== currentContextHash
  );
  let peerContextsUpdated = $derived(new Set(
    Array.from(peerContextHashes.keys()).filter(nodeId => {
      const convPeerHashes = lastSentPeerHashes.get(activeChatId);
      if (!convPeerHashes) return true;
      return convPeerHashes.get(nodeId) !== peerContextHashes.get(nodeId);
    })
  ));

  let selectedInstructionSet = $derived(chatInstructionSet($aiChats.get(activeChatId)));

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // Save / restore draft when chat switches
  $effect(() => {
    const currentChat = activeChatId;
    if (previousChatId === '') {
      previousChatId = currentChat;
      return;
    }
    if (currentChat !== previousChatId) {
      const next = switchChatDraft({ drafts: chatDraftInputs, currentInput }, previousChatId, currentChat);
      chatDraftInputs = next.drafts;
      currentInput = next.currentInput;
      untrack(() => {
        const nextAtt = switchChatAttachments(
          {
            parked: parkedAttachments,
            pendingImage: null,
            describeForAgents,
            pendingFile: null,
            voicePreview,
            pendingAttachments,
          },
          previousChatId,
          currentChat,
        );
        parkedAttachments = nextAtt.parked;
        pendingAttachments = nextAtt.pendingAttachments ?? [];
        describeForAgents = nextAtt.describeForAgents;
        voicePreview = nextAtt.voicePreview;
      });
      previousChatId = currentChat;
    }
  });

  // File offer received from peer
  $effect(() => {
    if ($fileTransferOffer) {
      const { node_id, filename, size_bytes, sender_name } = $fileTransferOffer;
      if (!offerOpensDialog($fileTransferOffer)) {
        fileOfferToastMessage = `Receiving file: ${filename} from ${sender_name || 'group member'}`;
        showFileOfferToast = true;
        setTimeout(() => (showFileOfferToast = false), 3000);
        return;
      }
      // The question itself is FileApprovalDialog's. One notification per card, not per file.
      const cardKey = offerCardKey($fileTransferOffer);
      if (cardKey === lastNotifiedOffer) return;
      lastNotifiedOffer = cardKey;
      const count = $fileTransferOffer.attachment_count ?? 1;
      (async () => {
        await showNotificationIfBackground({
          title: offerQuestion($fileTransferOffer, (id) => peerDisplayNames.get(id))?.title ?? `File from ${sender_name || node_id.slice(0, 16)}`,
          body: count > 1 ? `${count} files, ${filename} first` : `${filename} (${(size_bytes / 1048576).toFixed(2)} MB)`,
        });
      })();
    }
  });

  // File transfer complete toast
  $effect(() => {
    if ($fileTransferComplete) {
      const { filename, direction } = $fileTransferComplete;
      fileOfferToastMessage = direction === 'download' ? `✓ File downloaded: ${filename}` : `✓ File sent: ${filename}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
      (async () => {
        await showNotificationIfBackground({ title: 'File Transfer Complete', body: `${filename} (${direction})` });
      })();
    }
  });

  // A group send that left connected members out: a toast and, because the toast is gone in
  // 10 s, the whole account as a system line in the group chat. True when it warned.
  function reportNotOffered(groupId: string, result: any): boolean {
    const notice = notOfferedNotice(result, (id) => peerDisplayNames.get(id));
    if (!notice) return false;
    fileOfferToastMessage = notice.toast;
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), 10000);
    chatHistories.update(h => {
      const m = new Map(h);
      const hist = m.get(groupId) || [];
      m.set(groupId, [...hist, { id: crypto.randomUUID(), sender: 'system', text: notice.text, timestamp: Date.now() }]);
      return m;
    });
    return true;
  }

  // File transfer cancelled toast (and, for a refusal with a stated reason, a chat line)
  let lastRefusalNoticeId = '';
  $effect(() => {
    if ($fileTransferCancelled) {
      const cancelled = $fileTransferCancelled;
      // The person's own Reject on the card needs no telling back
      if (cancelled.direction === 'download' && cancelled.reason === 'user_rejected') return;
      const nameOf = (id: string) => peerDisplayNames.get(id);
      const notice = cancelNotice(cancelled, nameOf);
      fileOfferToastMessage = notice.toast;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
      (async () => {
        await showNotificationIfBackground({ title: notice.title, body: notice.body });
      })();
      // The toast is gone in 5 s; the receiver's sentence stays in the chat. Guarded by
      // transfer id because the effect also re-runs when a prop it reads changes.
      // A sent message that shows the file's own status needs no second line about it.
      if (cancelled.transfer_id !== lastRefusalNoticeId && !cancelled.status_noted) {
        const line = refusalNotice(cancelled, nameOf) ?? unansweredNotice(cancelled, nameOf);
        if (line) {
          lastRefusalNoticeId = cancelled.transfer_id;
          chatHistories.update(h => {
            const m = new Map(h);
            const hist = m.get(line.chatId) || [];
            m.set(line.chatId, [...hist, { id: crypto.randomUUID(), sender: 'system', text: line.text, timestamp: Date.now() }]);
            return m;
          });
        }
      }
    }
  });

  // Clear disconnected peers from selectedPeerContexts
  $effect(() => {
    if (selectedPeerContexts.size > 0 && $nodeStatus?.p2p_peers) {
      const connectedPeers = new Set($nodeStatus.p2p_peers);
      let needsUpdate = false;
      for (const peerId of selectedPeerContexts) {
        if (!connectedPeers.has(peerId)) {
          selectedPeerContexts.delete(peerId);
          needsUpdate = true;
        }
      }
      if (needsUpdate) selectedPeerContexts = new Set(selectedPeerContexts);
    }
  });

  // Load AI scopes on connect
  $effect(() => {
    if ($connectionStatus === 'connected' && !aiScopesLoaded) {
      loadAIScopes();
    }
  });
  $effect(() => {
    if ($connectionStatus === 'disconnected' || $connectionStatus === 'error') {
      aiScopesLoaded = false;
    }
  });
  $effect(() => {
    if ($firewallRulesUpdated && $connectionStatus === 'connected') {
      aiScopesLoaded = false;
      loadAIScopes();
    }
  });

  // ---------------------------------------------------------------------------
  // Helper: parse provider selection (pure function — no external deps)
  // ---------------------------------------------------------------------------
  function parseProviderSelection(uniqueId: string): { source: 'local' | 'remote'; alias: string; nodeId?: string } {
    if (!uniqueId) return { source: 'local', alias: '' };
    if (uniqueId.startsWith('remote:')) {
      const parts = uniqueId.split(':');
      return { source: 'remote', nodeId: parts[1], alias: parts.slice(2).join(':') };
    }
    return { source: 'local', alias: uniqueId.replace('local:', '') };
  }

  // ---------------------------------------------------------------------------
  // AI Scopes
  // ---------------------------------------------------------------------------
  async function loadAIScopes() {
    try {
      const result = await sendCommand('get_firewall_rules', {});
      if (result.status === 'success' && result.rules?.ai_scopes) {
        availableAIScopes = Object.keys(result.rules.ai_scopes).filter(k => !k.startsWith('_'));
      } else {
        availableAIScopes = [];
      }
    } catch {
      availableAIScopes = [];
    } finally {
      aiScopesLoaded = true;
    }
  }

  // ---------------------------------------------------------------------------
  // Context toggle helpers
  // ---------------------------------------------------------------------------
  function togglePeerContext(peerId: string) {
    if (selectedPeerContexts.has(peerId)) {
      selectedPeerContexts.delete(peerId);
    } else {
      selectedPeerContexts.add(peerId);
    }
    selectedPeerContexts = new Set(selectedPeerContexts);
  }

  function updateInstructionSet(newInstructionSet: string) {
    const chatMeta = get(aiChats).get(activeChatId);
    if (chatMeta) {
      chatMeta.instruction_set_name = newInstructionSet;
      aiChats.update(map => new Map(map));
      // Kept in the chat's record in ~/.dpc, which the sidebar is restored from.
      if (activeChatId.startsWith('ai_')) {
        const sent = sendCommand('save_ai_chat', {
          conversation_id: activeChatId,
          record: { instruction_set_name: newInstructionSet },
        });
        if (sent && typeof sent === 'object') {
          sent.catch((error: unknown) => console.error('[AI Chats] Failed to save the instruction set:', error));
        }
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Resize
  // ---------------------------------------------------------------------------
  function startResize(e: MouseEvent) {
    isResizing = true;
    resizeStartY = e.clientY;
    resizeStartHeight = fitChatPanelHeight(chatPanelHeight, window.innerHeight);
    e.preventDefault();
    document.body.classList.add('resizing');
    document.addEventListener('mousemove', handleResize);
    document.addEventListener('mouseup', stopResize);
  }

  function handleResize(e: MouseEvent) {
    if (!isResizing) return;
    chatPanelHeight = fitChatPanelHeight(resizeStartHeight + (e.clientY - resizeStartY), window.innerHeight);
  }

  function stopResize() {
    isResizing = false;
    document.body.classList.remove('resizing');
    document.removeEventListener('mousemove', handleResize);
    document.removeEventListener('mouseup', stopResize);
    localStorage.setItem('chatPanelHeight', chatPanelHeight.toString());
  }

  // ---------------------------------------------------------------------------
  // Send message
  // ---------------------------------------------------------------------------
  async function handleSendMessage(event?: Event) {
    if (pendingAttachments.length > 0 || currentInput.trim()) {
      logAction('send', activeChatId, event);
    }
    if (pendingAttachments.length > 0) {
      await _sendAttachmentsMessage();
      return;
    }
    if (!currentInput.trim()) return;

    const text = currentInput.trim();
    currentInput = '';
    chatDraftInputs = new Map(chatDraftInputs).set(activeChatId, '');
    clearAgentStreaming();

    const bubbleId = crypto.randomUUID();
    chatHistories.update(h => {
      const m = new Map(h);
      const hist = m.get(activeChatId) || [];
      m.set(activeChatId, [...hist, { id: bubbleId, sender: 'user', text, timestamp: Date.now() }]);
      return m;
    });

    if ($aiChats.has(activeChatId) && !activeChatId.startsWith('telegram-')) {
      await _sendAIQuery(text, bubbleId);
    } else if (activeChatId.startsWith('telegram-')) {
      await _sendTelegramMessage(text, bubbleId);
    } else if (activeChatId.startsWith('group-')) {
      const groupChatId = activeChatId;
      sendGroupMessage(groupChatId, text).then((resp: any) => {
        if (resp?.msg_index) {
          chatHistories.update(h => {
            const m = new Map(h);
            const hist = m.get(groupChatId) || [];
            const lastUserIdx = hist.findLastIndex((msg: any) => msg.sender === 'user' && msg.text === text);
            if (lastUserIdx >= 0) {
              const updated = [...hist];
              updated[lastUserIdx] = { ...updated[lastUserIdx], msg_index: resp.msg_index, id: resp.message_id || updated[lastUserIdx].id };
              m.set(groupChatId, updated);
            }
            return m;
          });
        }
      });
    } else {
      sendCommand('send_p2p_message', { target_node_id: activeChatId, text });
    }

    autoScroll();
  }

  // Give the user message its record's msg_index and id as soon as the backend
  // confirms (before the LLM responds); see applyUserMessageConfirmed.
  $effect(() => {
    const confirmed = $userMessageConfirmed;
    if (!confirmed) return;
    // Core kept the attachment and wrote the record: nothing to put back any more.
    const commandId = confirmed.command_id;
    if (commandId) {
      heldAgentSends.delete(commandId);
      heldSendTimers.settle(commandId);
      const late = unconfirmedAgentSends.get(commandId);
      if (late) {
        unconfirmedAgentSends.delete(commandId);
        untrack(() => reconcileLateConfirmation(commandId, late));
      }
    }
    const { conversation_id, msg_index } = confirmed;
    if (!conversation_id || !msg_index) return;
    chatHistories.update(h => {
      const chatId = Array.from(h.keys()).find(k => k === conversation_id || k.endsWith(conversation_id));
      if (!chatId) return h;
      const hist = h.get(chatId) || [];
      let updated = applyUserMessageConfirmed(hist, confirmed);
      // A file or recording sent to an agent: the bubble was drawn before core
      // kept the file, and takes the kept copy's path (and so its player) here.
      const kept = confirmedAttachments(confirmed);
      if (kept) {
        const at = updated.findIndex((msg: any) => msg.sender === 'user' && msg.msg_index === msg_index);
        if (at >= 0) {
          updated = [...updated];
          updated[at] = { ...updated[at], attachments: kept, describing: false };
        }
      }
      if (updated === hist) return h;
      const m = new Map(h);
      m.set(chatId, updated);
      return m;
    });
  });

  const IMAGE_STAGE_THRESHOLD_BYTES = 6 * 1024 * 1024;

  function showToastNotice(message: string, durationMs: number = 5000) {
    fileOfferToastMessage = message;
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), durationMs);
  }

  async function buildImagePayloads(
    items: ReadonlyArray<PendingComposerAttachment>,
    dfa: boolean,
    stagedTempPaths: string[],
  ): Promise<Map<string, ComposerAttachmentPayload>> {
    const out = new Map<string, ComposerAttachmentPayload>();
    const imageItems = items.filter((it): it is Extract<PendingComposerAttachment, { kind: 'image' }> => it.kind === 'image');
    const totalImageBytes = imageItems.reduce((sum, it) => sum + (it.image.sizeBytes || 0), 0);
    const shouldStage = totalImageBytes > IMAGE_STAGE_THRESHOLD_BYTES && isTauriEnvironment();
    let tauriApis: {
      writeFile: typeof import('@tauri-apps/plugin-fs').writeFile;
      BaseDirectory: typeof import('@tauri-apps/plugin-fs').BaseDirectory;
      mkdir: typeof import('@tauri-apps/plugin-fs').mkdir;
      homeDir: string;
    } | null = null;
    if (shouldStage) {
      const { writeFile, BaseDirectory, mkdir } = await import('@tauri-apps/plugin-fs');
      const { invoke } = await import('@tauri-apps/api/core');
      const homeDir = await invoke<string>('get_home_directory');
      await mkdir('.dpc/temp', { baseDir: BaseDirectory.Home, recursive: true });
      tauriApis = { writeFile, BaseDirectory, mkdir, homeDir };
    }
    for (let i = 0; i < imageItems.length; i++) {
      const item = imageItems[i];
      const safeName = item.image.filename || `screenshot_${Date.now()}_${i}.png`;
      if (tauriApis) {
        const resp = await fetch(item.image.dataUrl);
        const bytes = new Uint8Array(await resp.arrayBuffer());
        const stagedName = `attach_${Date.now()}_${i}_${safeName}`;
        const fullPath = joinDpcTempPath(tauriApis.homeDir, stagedName);
        await tauriApis.writeFile(`.dpc/temp/${stagedName}`, bytes, { baseDir: tauriApis.BaseDirectory.Home });
        stagedTempPaths.push(fullPath);
        out.set(item.id, {
          kind: 'image',
          filename: safeName,
          file_path: fullPath,
          file_size_bytes: bytes.length,
          cleanup_temp: true,
          ...(dfa ? { describe_for_agents: true } : {}),
        });
      } else {
        out.set(item.id, {
          kind: 'image',
          filename: safeName,
          image_base64: item.image.dataUrl,
          file_size_bytes: item.image.sizeBytes,
          ...(dfa ? { describe_for_agents: true } : {}),
        });
      }
    }
    return out;
  }

  function toOptimisticBubbleAttachment(item: PendingComposerAttachment): MessageAttachment {
    if (item.kind === 'image') {
      return {
        type: 'image',
        filename: item.image.filename,
        thumbnail: item.image.dataUrl,
        size_bytes: item.image.sizeBytes,
      };
    }
    return {
      type: 'file',
      filename: item.file.fileName,
      size_bytes: item.file.sizeBytes,
      mime_type: item.file.mimeType || undefined,
      status: 'sending',
    };
  }

  async function _sendAttachmentsMessage() {
    if (pendingAttachments.length === 0 || isSendingFile) return;
    const text = currentInput.trim();
    const items = pendingAttachments.slice();
    const dfa = describeForAgents;
    const chatId = activeChatId;
    const stagedTempPaths: string[] = [];

    if (agentTakesAttachments) {
      const sendIsAgentChat = isAgentChat;
      const sendItems = items.slice();
      if (activeChatId === chatId) {
        pendingAttachments = [];
        describeForAgents = false;
      }
      markChatSending(chatId, true);
      let handedToQuery = false;
      try {
        const imagePayloads = await buildImagePayloads(sendItems, dfa, stagedTempPaths);
        const agentAtts: AgentChatAttachment[] = sendItems.map((it) => {
          if (it.kind === 'file') {
            const picked = pickedFileAttachment(it.file.filePath);
            if (dfa && (it.file.mimeType.startsWith('image/') || /\.(png|jpe?g|webp|gif|bmp)$/i.test(it.file.fileName))) {
              return { ...picked, describe_for_agents: true };
            }
            return picked;
          }
          const p = imagePayloads.get(it.id)!;
          return {
            kind: 'image',
            filename: p.filename || it.image.filename,
            ...(p.file_path ? { file_path: p.file_path, cleanup_temp: true } : { image_base64: it.image.dataUrl }),
            size_bytes: it.image.sizeBytes,
            ...(dfa ? { describe_for_agents: true } : {}),
          };
        });
        handedToQuery = true;
        markChatSending(chatId, false);
        await _sendAgentAttachments(text, agentAtts, sendItems, chatId, sendIsAgentChat, stagedTempPaths, dfa);
      } catch (error) {
        if (!handedToQuery) {
          for (const p of stagedTempPaths) await removeTempFile(p);
          if (activeChatId === chatId) {
            pendingAttachments = [...sendItems, ...pendingAttachments].slice(0, MAX_COMPOSER_ATTACHMENTS);
            if (dfa) describeForAgents = true;
          } else {
            const parkedRes = parkAttachmentsInChat(parkedAttachments, chatId, sendItems, MAX_COMPOSER_ATTACHMENTS);
            parkedAttachments = parkedRes.parked;
            if (dfa) {
              const slot = parkedAttachments.get(chatId);
              if (slot) {
                const nextParked = new Map(parkedAttachments);
                nextParked.set(chatId, { ...slot, describeForAgents: true });
                parkedAttachments = nextParked;
              }
            }
          }
        }
        showToastNotice(`Failed to send attachments: ${error instanceof Error ? error.message : String(error)}`, 5000);
      } finally {
        if (!handedToQuery) markChatSending(chatId, false);
        clearFilePreparationForChat(chatId);
      }
      return;
    }

    if ($aiChats.has(activeChatId) && !activeChatId.startsWith('telegram-')) {
      // Plain AI vision chat: images only (multi-image supported via send_image images=[...])
      const imageItems = items.filter((it): it is Extract<PendingComposerAttachment, { kind: 'image' }> => it.kind === 'image');
      if (imageItems.length === 0) return;
      currentInput = '';
      chatDraftInputs = new Map(chatDraftInputs).set(activeChatId, '');
      pendingAttachments = [];
      describeForAgents = false;

      const visionChatId = activeChatId;
      const visionChatProvider = providerSelection(get(chatProviders).get(visionChatId)).alias || null;
      const bubbleId = crypto.randomUUID();
      unconfirmedUserBubbles.set(bubbleId, null);
      chatHistories.update(h => {
        const m = new Map(h);
        const hist = m.get(visionChatId) || [];
        m.set(visionChatId, [...hist, {
          id: bubbleId, sender: 'user',
          text: text || (imageItems.length === 1 ? '[Image]' : `[${imageItems.length} Images]`),
          timestamp: Date.now(),
          attachments: imageItems.map(toOptimisticBubbleAttachment),
        }]);
        return m;
      });
      try {
        setChatLoading(visionChatId, true);
        const imagePayloads = await buildImagePayloads(imageItems, false, stagedTempPaths);
        const visionProvider = parseProviderSelection(selectedVisionProvider);
        const payload: any = {
          conversation_id: agentChatToAgentId.get(visionChatId) ?? visionChatId,
          caption: text,
          provider_alias: visionProvider.alias,
          chat_provider: visionChatProvider,
        };
        if (imageItems.length === 1) {
          const firstPayload = imagePayloads.get(imageItems[0].id)!;
          if (firstPayload.file_path) {
            payload.images = [{
              filename: firstPayload.filename || imageItems[0].image.filename,
              file_path: firstPayload.file_path,
              cleanup_temp: true,
            }];
          } else {
            payload.image_base64 = firstPayload.image_base64 ?? imageItems[0].image.dataUrl;
            payload.filename = imageItems[0].image.filename;
          }
        } else {
          payload.images = imageItems.map((it) => {
            const p = imagePayloads.get(it.id)!;
            return {
              filename: p.filename || it.image.filename,
              ...(p.file_path ? { file_path: p.file_path, cleanup_temp: true } : { image_base64: it.image.dataUrl }),
            };
          });
        }
        if (visionProvider.source === 'remote' && visionProvider.nodeId) {
          payload.compute_host = visionProvider.nodeId;
        }
        const visionRes = await sendCommand('send_image', payload);
        const visionErr = checkSendCommandResult(visionRes, 'Failed to analyze image');
        if (visionErr) {
          throw new Error(visionErr);
        }
        autoScroll();
      } catch (error) {
        for (const p of stagedTempPaths) await removeTempFile(p);
        const errorStr = String(error);
        let userMessage = 'Failed to analyze image';
        let errorDetails = '';
        if (errorStr.includes('Failed to connect to Ollama')) {
          userMessage = 'Ollama Connection Failed'; errorDetails = 'Ollama is not running.';
        } else if (errorStr.includes('out of memory') || errorStr.includes('VRAM')) {
          userMessage = 'Out of Memory'; errorDetails = 'Not enough GPU memory for vision analysis.';
        } else {
          const match = errorStr.match(/RuntimeError:\s*(.+)/);
          errorDetails = match ? match[1] : errorStr.slice(0, 200);
        }
        chatHistories.update(h => {
          const m = new Map(h);
          const hist = m.get(visionChatId) || [];
          m.set(visionChatId, [...hist, { id: crypto.randomUUID(), sender: 'ai', text: `⚠️ **${userMessage}**\n\n${errorDetails}`, timestamp: Date.now(), isError: true }]);
          return m;
        });
        autoScroll();
        setChatLoading(visionChatId, false);
      }
    } else if (activeChatId.startsWith('telegram-')) {
      // Telegram screenshot
      const tgChatId = activeChatId;
      currentInput = '';
      chatDraftInputs = new Map(chatDraftInputs).set(tgChatId, '');
      pendingAttachments = [];
      describeForAgents = false;
      for (let i = 0; i < items.length; i++) {
        const item = items[i];
        const captionForItem = i === 0 ? (text || '') : '';
        if (item.kind === 'image') {
          let writtenTempPath: string | null = null;
          try {
            const response = await fetch(item.image.dataUrl);
            const blob = await response.blob();
            const arrayBuffer = await blob.arrayBuffer();
            const uint8Array = new Uint8Array(arrayBuffer);
            if (isTauriEnvironment()) {
              const { writeFile, BaseDirectory, mkdir } = await import('@tauri-apps/plugin-fs');
              const { invoke } = await import('@tauri-apps/api/core');
              const filename = item.image.filename || `screenshot_${Date.now()}_${i}.png`;
              const homeDir = await invoke<string>('get_home_directory');
              const fullPath = joinDpcTempPath(homeDir, filename);
              await mkdir('.dpc/temp', { baseDir: BaseDirectory.Home, recursive: true });
              await writeFile(`.dpc/temp/${filename}`, uint8Array, { baseDir: BaseDirectory.Home });
              writtenTempPath = fullPath;
              const result = await sendToTelegram(tgChatId, captionForItem, [], undefined, undefined, undefined, fullPath);
              if (!result || result.status === 'error') {
                throw new Error(result?.message || 'Failed to send screenshot to Telegram');
              }
              // `ImageMessage` opens `file_path`: core's own copy. An older core makes none and puts
              // `fullPath` itself onto `telegram_manager._outgoing_queue`, to be read later: it stays then.
              const [attachment] = sentAttachments<MessageAttachment>(result, { type: 'image', filename, file_path: fullPath, size_bytes: uint8Array.length });
              if (attachment.file_path !== fullPath) void removeTempFile(fullPath);
              chatHistories.update(h => {
                const m = new Map(h);
                const hist = m.get(tgChatId) || [];
                m.set(tgChatId, upsertById(hist, {
                  id: result.message_id || crypto.randomUUID(), sender: 'user', text: captionForItem, timestamp: Date.now(),
                  attachments: [attachment],
                }));
                return m;
              });
            } else {
              throw new Error('Telegram file transfer requires Tauri desktop app');
            }
          } catch (error) {
            if (writtenTempPath) {
              await removeTempFile(writtenTempPath);
            }
            showToastNotice(`Failed to send screenshot to Telegram: ${error}`, 5000);
          }
        } else {
          try {
            const result = await sendToTelegram(tgChatId, captionForItem, [], undefined, undefined, undefined, item.file.filePath);
            if (!result || result.status === 'error') {
              throw new Error(result?.message || 'Failed to send file to Telegram');
            }
            chatHistories.update(h => {
              const m = new Map(h);
              const hist = m.get(tgChatId) || [];
              m.set(tgChatId, upsertById(hist, {
                id: result.message_id || crypto.randomUUID(), sender: 'user', text: captionForItem, timestamp: Date.now(),
                attachments: sentAttachments(result, { ...toOptimisticBubbleAttachment(item), status: undefined }),
              }));
              return m;
            });
          } catch (error) {
            showToastNotice(`Failed to send file to Telegram: ${error}`, 5000);
          }
        }
      }
      autoScroll();
    } else if (activeChatId.startsWith('group-')) {
      const gid = activeChatId;
      const pendingId = crypto.randomUUID();
      const willDescribe = dfa && hasDescribableImage(items);
      chatHistories.update(h => {
        const m = new Map(h);
        const hist = m.get(gid) || [];
        m.set(gid, [...hist, {
          id: pendingId, sender: 'user', senderName: 'You', text, timestamp: Date.now(),
          attachments: items.map(toOptimisticBubbleAttachment),
          pending: true, describing: willDescribe,
        }]);
        return m;
      });
      autoScroll();
      markChatSending(gid, true);
      try {
        const imagePayloads = await buildImagePayloads(items, dfa, stagedTempPaths);
        const payloads: ComposerAttachmentPayload[] = items.map((it) =>
          it.kind === 'image'
            ? imagePayloads.get(it.id)!
            : { kind: 'file', file_path: it.file.filePath, file_size_bytes: it.file.sizeBytes },
        );
        const grp = $groupChats.get(gid);
        const connectedSet = new Set<string>($nodeStatus?.p2p_peers ?? []);
        const myNid = $nodeStatus?.node_id;
        const onlineMemberCount = grp && Array.isArray(grp.members)
          ? grp.members.filter((m: string) => m !== myNid && connectedSet.has(m)).length
          : undefined;
        const groupResult = await sendGroupAttachments(gid, payloads, text, dfa, onlineMemberCount);
        const groupErr = checkSendCommandResult(groupResult, 'the group send failed');
        if (groupErr) {
          throw new Error(groupErr);
        }
        chatHistories.update(h => {
          const hist = h.get(gid);
          if (!hist) return h;
          const settled = settlePendingBubbleByResult(hist, pendingId, groupResult);
          if (!settled) return h;
          const m = new Map(h);
          m.set(gid, settled);
          return m;
        });
        clearSubmittedComposer(gid, items, text);

        if (!(groupResult && reportNotOffered(gid, groupResult))) {
          if (groupResult?.vl_description_status === 'failed' || groupResult?.vl_description_status === 'partial') {
            const warnMsg = Array.isArray(groupResult?.warnings) && groupResult.warnings.length
              ? groupResult.warnings.join('; ')
              : 'VL description unavailable';
            showToastNotice(warnMsg, 6000);
          } else {
            const keptOnly = savedOnlyHereNotice(groupResult, (id) => peerDisplayNames.get(id));
            showToastNotice(keptOnly ?? 'Sending...', keptOnly ? 5000 : 3000);
          }
        }
        autoScroll();
      } catch (error) {
        const socketClosed = isSocketClosedError(error);
        const timedOut = isCommandTimeoutError(error);
        chatHistories.update(h => {
          const m = new Map(h);
          m.set(gid, (m.get(gid) || []).filter((x: any) => x.id !== pendingId));
          return m;
        });
        if (socketClosed) {
          // Backend closed mid-send: keep composer & staged files and report unknown outcome.
          showToastNotice('Connection to backend closed — send outcome is unknown. Check chat history before resending.', 7000);
        } else if (timedOut) {
          clearSubmittedComposer(gid, items, text);
          showToastNotice('Timed out waiting for confirmation — check chat before resending to avoid duplicates.', 6000);
        } else {
          for (const p of stagedTempPaths) await removeTempFile(p);
          showToastNotice(`Failed to send: ${error instanceof Error ? error.message : String(error)}`, 5000);
        }
      } finally {
        markChatSending(gid, false);
        clearFilePreparationForChat(gid);
      }
    } else {
      // P2P multi-attachment bundle (images + files)
      const totalImageMB = items
        .filter((it): it is Extract<PendingComposerAttachment, { kind: 'image' }> => it.kind === 'image')
        .reduce((sum, it) => sum + ((it.image.sizeBytes || 0) / (1024 * 1024)), 0);
      if (totalImageMB > 25 && !(await confirmAsync(`Attached images total ${totalImageMB.toFixed(1)} MB. Continue?`))) {
        return;
      }
      markChatSending(chatId, true);
      try {
        const imagePayloads = await buildImagePayloads(items, false, stagedTempPaths);
        const payloads: ComposerAttachmentPayload[] = items.map((it) =>
          it.kind === 'image'
            ? imagePayloads.get(it.id)!
            : { kind: 'file', file_path: it.file.filePath, file_size_bytes: it.file.sizeBytes },
        );
        const p2pResult = await sendP2pAttachments(chatId, payloads, text);
        const p2pErr = checkSendCommandResult(p2pResult, 'P2P send failed');
        if (p2pErr) {
          throw new Error(p2pErr);
        }
        clearSubmittedComposer(chatId, items, text);
        if (Array.isArray(p2pResult?.warnings) && p2pResult.warnings.length) {
          showToastNotice(`Partially sent: ${p2pResult.warnings.join('; ')}`, 6000);
        } else {
          showToastNotice('Sending...', 3000);
        }
        autoScroll();
      } catch (error) {
        if (isSocketClosedError(error)) {
          showToastNotice('Connection to backend closed — send outcome is unknown. Check chat history before resending.', 7000);
        } else if (isCommandTimeoutError(error)) {
          clearSubmittedComposer(chatId, items, text);
          showToastNotice('Timed out waiting for confirmation — check chat before resending to avoid duplicates.', 6000);
        } else {
          for (const p of stagedTempPaths) await removeTempFile(p);
          showToastNotice(`Failed to send: ${error instanceof Error ? error.message : String(error)}`, 5000);
        }
      } finally {
        markChatSending(chatId, false);
        clearFilePreparationForChat(chatId);
      }
    }
  }

  /** Sends the query; the command id, or null when it could not be sent. */
  async function _sendAIQuery(
    text: string,
    bubbleId: string,
    attachmentOrList?: AgentChatAttachment | AgentChatAttachment[],
    targetChatId: string = activeChatId,
    targetIsAgentChat: boolean = isAgentChat,
  ): Promise<string | null> {
    setChatLoading(targetChatId, true);
    const commandId = crypto.randomUUID();
    commandToChatMap.set(commandId, targetChatId);
    persistCommandToChatMap?.();
    // user_message_confirmed comes back with this command id; it names the bubble
    unconfirmedUserBubbles.set(bubbleId, commandId);

    chatHistories.update(h => {
      const m = new Map(h);
      const hist = m.get(targetChatId) || [];
      m.set(targetChatId, [...hist, { id: crypto.randomUUID(), sender: 'ai', text: 'Thinking...', timestamp: Date.now(), commandId }]);
      return m;
    });

    const chatMeta = get(aiChats).get(targetChatId);
    const backendConvId = agentChatToAgentId.get(targetChatId) ?? targetChatId;
    const payload: any = {
      prompt: text,
      include_context: includePersonalContext,
      conversation_id: backendConvId,
      ai_scope: selectedAIScope || null,
      instruction_set_name: chatInstructionSet(chatMeta),
    };
    if (selectedPeerContexts.size > 0) payload.context_ids = Array.from(selectedPeerContexts);
    if (Array.isArray(attachmentOrList)) {
      if (attachmentOrList.length === 1 && attachmentOrList[0].kind !== 'image') {
        payload.attachment = attachmentOrList[0];
      } else if (attachmentOrList.length > 0) {
        payload.attachments = attachmentOrList;
      }
    } else if (attachmentOrList) {
      payload.attachment = attachmentOrList;
    }

    // The header's Reasoning control for a chat with no agent behind it. An agent
    // carries its own level in its config and the loop reads it there; this one has
    // nowhere to be stored, so it rides the query. Empty means «Config» — the alias
    // decides, which is what the selector's first option says.
    const chatSpecificEffort = get(chatEfforts).get(targetChatId);
    if (chatSpecificEffort) payload.reasoning_effort = chatSpecificEffort;

    // An agent chat runs on the agent's own configuration (Agent Configuration,
    // 2026-11-25): an alias left in the map by the removed Text selector is not sent.
    const chatSpecificProvider = targetIsAgentChat ? 'dpc_agent' : get(chatProviders).get(targetChatId);
    if (chatSpecificProvider === 'dpc_agent') {
      payload.provider = chatSpecificProvider;
      if (chatMeta?.compute_host) payload.compute_host = chatMeta.compute_host;
      const agentAlias = agentAliasToSend(chatSpecificProvider, chatMeta?.llm_provider, targetIsAgentChat);
      if (agentAlias) payload.agent_llm_provider = agentAlias;
    } else {
      // The same function sets the header's Text, so the model shown is the one asked.
      const chosen = providerSelection(
        chatTextSelection(chatSpecificProvider, chatMeta?.compute_host) ?? selectedTextProvider,
      );
      if (chosen.alias) payload.provider = chosen.alias;
      if (chosen.nodeId) payload.compute_host = chosen.nodeId;
    }

    const success = sendCommand('execute_ai_query', payload, commandId);
    if (!success) {
      setChatLoading(targetChatId, false);
      chatHistories.update(h => {
        const m = new Map(h);
        const hist = m.get(targetChatId) || [];
        m.set(targetChatId, hist.map(msg => msg.commandId === commandId ? { ...msg, sender: 'system', text: 'Error: Not connected' } : msg));
        return m;
      });
      commandToChatMap.delete(commandId);
      persistCommandToChatMap?.();
      return null;
    }
    return commandId;
  }

  // Voice recording sent to a 1:1 agent chat
  async function _sendAgentAttachment(
    text: string, attachment: AgentChatAttachment, sizeBytes: number,
    held: { file?: PendingFile; recording?: VoicePreview },
    targetChatId: string = activeChatId,
    targetIsAgentChat: boolean = isAgentChat,
  ) {
    const chatId = targetChatId;
    if (activeChatId === chatId) currentInput = '';
    chatDraftInputs = new Map(chatDraftInputs).set(chatId, '');
    if (activeChatId === chatId) clearAgentStreaming();
    const bubbleId = crypto.randomUUID();
    chatHistories.update(h => {
      const m = new Map(h);
      const hist = m.get(chatId) || [];
      m.set(chatId, [...hist, {
        id: bubbleId, sender: 'user', text, timestamp: Date.now(),
        attachments: [bubbleAttachmentFor(attachment, sizeBytes)],
      }]);
      return m;
    });
    const commandId = await _sendAIQuery(text, bubbleId, attachment, chatId, targetIsAgentChat);
    const send = { chatId, text, bubbleId, ...held };
    if (commandId) {
      heldAgentSends.set(commandId, send);
      heldSendTimers.arm(commandId, expireHeldAgentSend);
    } else restoreRefusedAgentSend(send, 'not connected');
    autoScroll();
  }

  function clearSubmittedComposer(
    targetChatId: string,
    sentItems: PendingComposerAttachment[],
    sentText: string,
  ) {
    const sentSet = new Set(sentItems);
    if (activeChatId === targetChatId) {
      pendingAttachments = pendingAttachments.filter((it) => !sentSet.has(it));
      if (pendingAttachments.length === 0 || !hasDescribableImage(pendingAttachments)) {
        describeForAgents = false;
      }
      if (sentText && currentInput.trim() === sentText) {
        currentInput = '';
      }
    }
    parkedAttachments = clearParkedAttachments(parkedAttachments, targetChatId, sentItems, true);
    if ((chatDraftInputs.get(targetChatId) ?? '').trim() === sentText) {
      chatDraftInputs = new Map(chatDraftInputs).set(targetChatId, '');
    }
  }

  // Ordered composer attachments (images/files/mixed) sent into a 1:1 agent chat
  async function _sendAgentAttachments(
    text: string,
    agentAtts: AgentChatAttachment[],
    composerItems: PendingComposerAttachment[],
    targetChatId: string = activeChatId,
    targetIsAgentChat: boolean = isAgentChat,
    stagedTempPaths: string[] = [],
    describeForAgentsFlag: boolean = false,
  ) {
    const chatId = targetChatId;
    if (activeChatId === chatId) currentInput = '';
    chatDraftInputs = new Map(chatDraftInputs).set(chatId, '');
    if (activeChatId === chatId) clearAgentStreaming();
    const bubbleId = crypto.randomUUID();
    chatHistories.update(h => {
      const m = new Map(h);
      const hist = m.get(chatId) || [];
      m.set(chatId, [...hist, {
        id: bubbleId, sender: 'user', text, timestamp: Date.now(),
        describing: describeForAgentsFlag && hasDescribableImage(composerItems),
        attachments: agentAtts.map((a, idx) =>
          bubbleAttachmentFor(
            a,
            composerItems[idx]?.kind === 'image'
              ? composerItems[idx].image.sizeBytes
              : composerItems[idx]?.kind === 'file'
                ? composerItems[idx].file.sizeBytes
                : 0,
          ),
        ),
      }]);
      return m;
    });
    const commandId = await _sendAIQuery(text, bubbleId, agentAtts, chatId, targetIsAgentChat);
    const send: HeldAgentSend<PendingFile, VoicePreview, PendingComposerAttachment> = {
      chatId,
      text,
      bubbleId,
      attachments: composerItems,
      describeForAgents: describeForAgentsFlag,
      stagedTempPaths,
    };
    if (commandId) {
      heldAgentSends.set(commandId, send);
      heldSendTimers.arm(
        commandId,
        expireHeldAgentSend,
        confirmTimeoutForAgentSend(describeForAgentsFlag, hasDescribableImage(composerItems)),
      );
    } else {
      for (const p of stagedTempPaths) await removeTempFile(p);
      restoreRefusedAgentSend(send, 'not connected');
    }
    autoScroll();
  }

  // Core refused a send with an attachment (or it never left): the words and the
  // attachment go back to the composer (or the chat's parked slot if switched away),
  // and the bubble that showed them as sending goes, since nothing was recorded.
  // The error reply stays as the record of why (MessageRouterPanel writes it).
  // The name a give-back toast uses for the chat it went to, when that is not the open one.
  function otherChatName(chatId: string): string | undefined {
    if (chatId === activeChatId) return undefined;
    return get(aiChats).get(chatId)?.name || (chatId === 'local_ai' ? DEFAULT_AI_CHAT_NAME : chatId);
  }

  function restoreRefusedAgentSend(
    held: HeldAgentSend<PendingFile, VoicePreview, PendingComposerAttachment>,
    reason: string,
  ) {
    for (const p of held.stagedTempPaths ?? []) {
      void removeTempFile(p);
    }
    const next = composerAfterRefusal({
      activeChatId, currentInput, drafts: chatDraftInputs, pendingFile: null, pendingImage: null, voicePreview,
      pendingAttachments, describeForAgents, parked: parkedAttachments,
    }, held);
    currentInput = next.currentInput;
    chatDraftInputs = next.drafts;
    pendingAttachments = next.pendingAttachments;
    if (next.describeForAgents !== undefined) describeForAgents = next.describeForAgents;
    voicePreview = next.voicePreview;
    parkedAttachments = next.parked;
    unconfirmedUserBubbles.delete(held.bubbleId);
    chatHistories.update(h => {
      const hist = h.get(held.chatId);
      if (!hist || !hist.some((msg: any) => msg.id === held.bubbleId)) return h;
      const m = new Map(h);
      m.set(held.chatId, hist.filter((msg: any) => msg.id !== held.bubbleId));
      return m;
    });
    // A recording that could not go back (a newer recording already sits in that chat's active or parked slot) has nowhere to be sent from: drop its temp file.
    if (!next.attachmentRestored && held.recording?.filePath) {
      const lost = held.recording.filePath;
      void removeVoiceTempFile(lost);
    }
    const hadAny = !!(held.file || held.recording || (held.attachments && held.attachments.length > 0));
    fileOfferToastMessage = refusalNoticeFor(reason, next.attachmentRestored, hadAny, otherChatName(held.chatId));
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), 7000);
  }

  // Core neither confirmed nor refused a held send in time, or the socket closed
  // under it: the composer gets the send back, and a confirmation that still
  // comes (the backend lived through the close) is reconciled, not doubled.
  function expireHeldAgentSend(commandId: string, noticeOverride?: string) {
    const held = heldAgentSends.get(commandId);
    if (!held) return;
    heldAgentSends.delete(commandId);
    const { next, restore } = composerAfterTimeout({
      activeChatId, currentInput, drafts: chatDraftInputs, pendingFile: null, pendingImage: null, voicePreview,
      pendingAttachments, describeForAgents, parked: parkedAttachments,
    }, held);
    unconfirmedAgentSends.set(commandId, restore);
    currentInput = next.currentInput;
    chatDraftInputs = next.drafts;
    pendingAttachments = next.pendingAttachments;
    if (next.describeForAgents !== undefined) describeForAgents = next.describeForAgents;
    voicePreview = next.voicePreview;
    parkedAttachments = next.parked;
    unconfirmedUserBubbles.delete(held.bubbleId);
    setChatLoading(held.chatId, false);
    const hadAny = !!(held.file || held.recording || (held.attachments && held.attachments.length > 0));
    const notice = noticeOverride ?? unconfirmedNoticeFor(AGENT_SEND_CONFIRM_TIMEOUT_MS, next.attachmentRestored, hadAny, otherChatName(held.chatId));
    chatHistories.update(h => {
      const hist = h.get(held.chatId);
      if (!hist) return h;
      const m = new Map(h);
      m.set(held.chatId, hist
        .filter((msg: any) => msg.id !== held.bubbleId)
        .map((msg: any) => msg.commandId === commandId ? { ...msg, sender: 'system', text: notice } : msg));
      return m;
    });
    fileOfferToastMessage = notice;
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), 7000);
  }

  // Core confirmed a send after it had timed out: remove untouched restore draft/attachments.
  function reconcileLateConfirmation(commandId: string, late: UnconfirmedRestore<PendingFile, VoicePreview, PendingComposerAttachment>) {
    const { held } = late;
    const next = composerAfterLateConfirmation({
      activeChatId, currentInput, drafts: chatDraftInputs, pendingFile: null, pendingImage: null, voicePreview,
      pendingAttachments, parked: parkedAttachments,
    }, late);
    currentInput = next.currentInput;
    chatDraftInputs = next.drafts;
    pendingAttachments = next.pendingAttachments;
    voicePreview = next.voicePreview;
    parkedAttachments = next.parked;
    unconfirmedUserBubbles.set(held.bubbleId, commandId);
    let thinking = false;
    chatHistories.update(h => {
      const hist = h.get(held.chatId) || [];
      if (hist.some((msg: any) => msg.id === held.bubbleId)) return h;
      const bubble = { id: held.bubbleId, sender: 'user', text: held.text, timestamp: Date.now() };
      const at = hist.findIndex((msg: any) => msg.commandId === commandId);
      thinking = at >= 0;
      const placeholder = { sender: 'ai', text: 'Thinking...' };
      const updated = at >= 0
        ? [...hist.slice(0, at), bubble, { ...hist[at], ...placeholder }, ...hist.slice(at + 1)]
        : [...hist, bubble];
      const m = new Map(h);
      m.set(held.chatId, updated);
      return m;
    });
    if (thinking) setChatLoading(held.chatId, true);
    fileOfferToastMessage = lateConfirmationNoticeFor(next.draftCleared);
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), 7000);
  }

  // An answer to a held send: an ERROR before the confirmation is a refusal.
  $effect(() => {
    const message = $coreMessages;
    if (message?.command !== 'execute_ai_query' || !message.id) return;
    heldSendTimers.settle(message.id);
    // An answer after a timeout: the composer has the draft back already, and
    // MessageRouterPanel writes the answer into the placeholder.
    unconfirmedAgentSends.delete(message.id);
    const held = heldAgentSends.get(message.id);
    if (!held) return;
    heldAgentSends.delete(message.id);
    if (message.status === 'OK') return;
    untrack(() => restoreRefusedAgentSend(held, message.payload?.message || ''));
  });

  // Socket close while a held agent send (e.g. a long VL pass) awaits its
  // confirmation: stop waiting now and give the send back as a timeout does, so
  // a confirmation arriving after the reconnect is reconciled instead of the
  // person sending it twice. Staged files stay: the backend may still read them.
  $effect(() => {
    const status = $connectionStatus;
    if ((status !== 'disconnected' && status !== 'error') || heldAgentSends.size === 0) return;
    const commandIds = [...heldAgentSends.keys()];
    untrack(() => {
      const unknownText = 'Connection to backend closed — send outcome is unknown. Check chat history before resending.';
      for (const cmdId of commandIds) {
        heldSendTimers.settle(cmdId);
        expireHeldAgentSend(cmdId, unknownText);
      }
    });
  });

  async function _sendTelegramMessage(text: string, bubbleId: string) {
    const chatId = activeChatId;
    try {
      const result = await sendToTelegram(chatId, text);
      // Refused, or never left (`false`: no connection): the bubble goes and the words come back.
      if (!result || result.status === 'error') {
        restoreRefusedAgentSend({ chatId, text, bubbleId }, result?.message || 'not connected');
        return;
      }
      chatHistories.update(h => new Map(h).set(chatId, takeRecordId(h.get(chatId) || [], bubbleId, result.message_id)));
    } catch (error) {
      // No answer came, and the bot may have sent it: the bubble stays, so that it is not sent twice.
      console.error('[Telegram] Failed to send message:', error);
      showToastNotice(`It is not known whether this was sent to Telegram: ${error instanceof Error ? error.message : error}`, 5000);
    }
  }

  // ---------------------------------------------------------------------------
  // File send & composer attachment list management
  // ---------------------------------------------------------------------------
  async function handleSendFile() {
    const isTauriEnv = typeof window !== 'undefined' && ((window as any).isTauri === true || !!(window as any).__TAURI__);
    if (!isTauriEnv) return;
    if (activeChatId.startsWith('telegram-') && !$telegramLinkedChats.get(activeChatId)) return;
    const pickedFor = activeChatId;
    const { open } = await import('@tauri-apps/plugin-dialog');
    const selected = await open({ multiple: true, title: 'Select files to send' });
    const paths = Array.isArray(selected) ? selected : (typeof selected === 'string' ? [selected] : []);
    if (paths.length === 0 || activeChatId !== pickedFor) return;

    const pickedItems = await Promise.all(
      paths.map(async (p) => pendingFileAttachment(pendingFileFrom(p, await getLocalFileSize(p)))),
    );
    if (sendingChats.has(pickedFor)) {
      if (activeChatId === pickedFor) {
        showToastNotice('Cannot add files while another upload is preparing.', 4000);
      }
      return;
    }
    if (activeChatId === pickedFor) {
      const appended = appendComposerAttachments(pendingAttachments, pickedItems, MAX_COMPOSER_ATTACHMENTS);
      pendingAttachments = appended.items;
      if (appended.truncated > 0) {
        showToastNotice(composerCapNotice(MAX_COMPOSER_ATTACHMENTS, appended.truncated), 5000);
      }
      document.getElementById('message-input')?.focus();
    } else {
      const parkedRes = parkAttachmentsInChat(parkedAttachments, pickedFor, pickedItems, MAX_COMPOSER_ATTACHMENTS);
      parkedAttachments = parkedRes.parked;
      if (parkedRes.truncated > 0) {
        showToastNotice(composerCapNotice(MAX_COMPOSER_ATTACHMENTS, parkedRes.truncated), 5000);
      }
    }
  }

  function removePendingAttachment(id: string) {
    if (isSendingFile) return;
    pendingAttachments = removeComposerAttachment(pendingAttachments, id);
    if (!hasDescribableImage(pendingAttachments)) {
      describeForAgents = false;
    }
  }

  function clearAllPendingAttachments() {
    if (isSendingFile) return;
    pendingAttachments = [];
    describeForAgents = false;
  }

  async function handleCancelTransfer(transferId: string, filename: string) {
    try {
      await cancelFileTransfer(transferId, 'user_cancelled');
      fileOfferToastMessage = `Cancelled: ${filename}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 3000);
    } catch (error) {
      fileOfferToastMessage = `Failed to cancel: ${error}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
    }
  }

  // ---------------------------------------------------------------------------
  // Paste (images)
  // ---------------------------------------------------------------------------
  function readBlobAsDataUrl(blob: Blob): Promise<string> {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = (ev) => resolve((ev.target?.result as string) || '');
      reader.onerror = () => reject(reader.error ?? new Error('Failed to read pasted image'));
      reader.readAsDataURL(blob);
    });
  }

  function addPastedImages(
    pasteChatId: string,
    newItems: PendingComposerAttachment[],
  ) {
    if (newItems.length === 0) return;
    if (activeChatId === pasteChatId) {
      if (isSendingFile) {
        showToastNotice('Cannot add pasted images while another upload is preparing.', 4000);
        return;
      }
      const appended = appendComposerAttachments(pendingAttachments, newItems, MAX_COMPOSER_ATTACHMENTS);
      pendingAttachments = appended.items;
      if (appended.truncated > 0) {
        showToastNotice(composerCapNotice(MAX_COMPOSER_ATTACHMENTS, appended.truncated), 5000);
      }
    } else if (!sendingChats.has(pasteChatId)) {
      const parkedRes = parkAttachmentsInChat(parkedAttachments, pasteChatId, newItems, MAX_COMPOSER_ATTACHMENTS);
      parkedAttachments = parkedRes.parked;
      if (parkedRes.truncated > 0) {
        showToastNotice(composerCapNotice(MAX_COMPOSER_ATTACHMENTS, parkedRes.truncated), 5000);
      }
    }
  }

  async function handlePaste(e: ClipboardEvent) {
    const items = e.clipboardData?.items;
    if (!items) return;
    const pasteChatId = activeChatId;

    const imageBlobs: Array<{ blob: Blob; ext: string }> = [];
    for (const item of items) {
      if (item.type.startsWith('image/')) {
        const blob = item.getAsFile();
        if (blob) {
          imageBlobs.push({ blob, ext: item.type.split('/')[1] || 'png' });
        }
      }
    }

    if (imageBlobs.length === 0) {
      // Fallback: navigator.clipboard API
      try {
        const clipItems = await navigator.clipboard.read();
        for (const clipItem of clipItems) {
          for (const type of clipItem.types) {
            if (type.startsWith('image/')) {
              const blob = await clipItem.getType(type);
              imageBlobs.push({ blob, ext: type.split('/')[1] || 'png' });
            }
          }
        }
      } catch { /* not supported or denied */ }
    }

    if (imageBlobs.length === 0) return;
    e.preventDefault();

    const stamp = Date.now();
    const prepared = await Promise.all(
      imageBlobs.map(async ({ blob, ext }, idx) => {
        const dataUrl = await readBlobAsDataUrl(blob);
        const filename = imageBlobs.length === 1 ? `paste_${stamp}.${ext}` : `paste_${stamp}_${idx}.${ext}`;
        return pendingImageAttachment({ dataUrl, filename, sizeBytes: blob.size });
      }),
    );
    addPastedImages(pasteChatId, prepared);
  }

  // ---------------------------------------------------------------------------
  // Voice
  // ---------------------------------------------------------------------------
  function handleRecordingComplete(blob: Blob, duration: number, filePath?: string) {
    voicePreview = { blob, duration, filePath };
  }

  async function handleSendVoiceMessage(event?: Event) {
    if (!voicePreview) return;
    const sendChatId = activeChatId;
    const sendIsAgentChat = isAgentChat;
    const sendAgentTakesAttachments = agentTakesAttachments;
    const sendText = currentInput.trim();
    logAction('send_voice', activeChatId, event);
    const preview = voicePreview;
    const blob = preview.blob;
    const duration = preview.duration;

    try {
      if (sendChatId.startsWith('telegram-')) {
        const base64Audio = await _blobToBase64(blob);
        const result = await sendToTelegram(sendChatId, '', [], base64Audio, duration, blob.type || 'audio/webm');
        if (!result || result.status === 'error') throw new Error(result?.message || 'no answer from the backend');
        chatHistories.update(h => {
          const m = new Map(h);
          const hist = m.get(sendChatId) || [];
          m.set(sendChatId, upsertById(hist, {
            id: result.message_id || crypto.randomUUID(), sender: 'user', text: 'Voice message', timestamp: Date.now(),
            attachments: sentAttachments(result, { type: 'voice', filename: `voice_${Date.now()}.${(blob.type || 'audio/webm').split('/')[1]}`, file_path: '', size_bytes: blob.size, mime_type: blob.type || 'audio/webm', voice_metadata: { duration_seconds: duration, sample_rate: 48000, channels: 1, codec: 'opus', recorded_at: new Date().toISOString() } }),
          }));
          return m;
        });
      } else if (sendChatId.startsWith('group-')) {
        const route = groupRecordingRoute(get(groupChats).get(sendChatId));
        if (route === 'dictation') {
          // ≤1 node (agents are node-less) and no agent → dictation into input (ADR-032 Part B)
          await handleTranscribeVoiceMessage();
          return;
        }
        if (route === 'audio_file' && voicePreview.filePath) {
          // Send as audio (Mike 2026-11-26): this node alone with its agents. The
          // recorder's WAV is kept in the group's files/ as an audio file, with the
          // words typed as its text, through the paperclip's command; its @mentions
          // wake the agents, which read the file's marker. Core copies it, so the
          // temp file is removed here once core has answered. The chip goes at
          // once (a second press would send it twice) and comes back on a failure.
          const recorded = voicePreview.filePath;
          const chatId = sendChatId;
          const text = sendText;
          voicePreview = null;
          let result: any;
          try {
            result = await sendGroupFile(chatId, recorded, text);
            const err = checkSendCommandResult(result, 'the group send failed');
            if (err) throw new Error(err);
          } catch (error) {
            const back = restoreVoicePreviewToChat(
              { activeChatId, voicePreview, parked: parkedAttachments },
              chatId,
              preview,
            );
            voicePreview = back.voicePreview;
            parkedAttachments = back.parked;
            // A recording that could not go back (a newer recording already sits in that chat's active or parked slot) has nowhere to be sent from: drop its temp file.
            if (!back.restored) void removeVoiceTempFile(recorded);
            throw error;
          }
          chatDraftInputs = new Map(chatDraftInputs).set(chatId, '');
          if (activeChatId === chatId && currentInput.trim() === text) currentInput = '';
          await removeVoiceTempFile(recorded);
          fileOfferToastMessage = groupRecordingSentNotice(text);
          showFileOfferToast = true;
          setTimeout(() => (showFileOfferToast = false), 6000);
          return;
        } else {
          // More than one node: a voice message to the members, as before. A browser
          // recorder (no file, only the bytes) in a group of one with agents goes the
          // same way: core keeps it in the group's history, where the agents see it.
          const base64Audio = await _blobToBase64(blob);
          reportNotOffered(sendChatId, await sendGroupVoiceMessage(sendChatId, base64Audio, duration, blob.type || 'audio/webm'));
        }
      } else if (sendAgentTakesAttachments) {
        // Send as audio: the recording goes to the agent as a file, with the words
        // typed. Core moves the recorder's temp file into the chat's files/, so it
        // is not deleted here; a refusal leaves it where it was and puts the
        // preview back (restoreRefusedAgentSend).
        const attachment = preview.filePath
          ? recordingAttachment(blob.type || 'audio/wav', duration, { filePath: preview.filePath })
          : recordingAttachment(blob.type || 'audio/webm', duration, { audioBase64: await _blobToBase64(blob) });
        if (voicePreview === preview) voicePreview = null;
        parkedAttachments = clearParkedVoicePreview(parkedAttachments, sendChatId, preview);
        await _sendAgentAttachment(sendText, attachment, blob.size, { recording: preview }, sendChatId, sendIsAgentChat);
        return;
      } else if (sendChatId === 'local_ai' || sendChatId.startsWith('ai_') || sendChatId.startsWith('agent_')) {
        await handleTranscribeVoiceMessage();
        return;
      } else {
        await sendVoiceMessage(sendChatId, blob, duration);
      }

      const wasStillOurs = voicePreview === preview || hasParkedVoicePreview(parkedAttachments, sendChatId, preview);
      if (voicePreview === preview) voicePreview = null;
      parkedAttachments = clearParkedVoicePreview(parkedAttachments, sendChatId, preview);
      if (wasStillOurs && preview.filePath) {
        await removeVoiceTempFile(preview.filePath);
      }
    } catch (error) {
      fileOfferToastMessage = `Failed to send voice: ${error}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
    }
  }

  async function handleTranscribeVoiceMessage() {
    if (!voicePreview) return;
    // The chat and the recording this press belongs to. Switching chats while Whisper
    // runs re-points currentInput and parks voicePreview, so neither is trusted after
    // the await: the words go to the draft of the chat they were recorded in.
    const originChatId = activeChatId;
    const preview = voicePreview;
    let succeeded = false;
    transcribingPreviews.add(preview);
    isTranscribing = true;
    try {
      fileOfferToastMessage = 'Transcribing voice message...';
      showFileOfferToast = true;
      // An agent chat dictates with the agent's own Voice model (Agent Configuration);
      // none set = the node's automatic choice. Other chats use the header's Voice.
      const selectedProviderId = isAgentChat
        ? (agentVoiceAlias || '')
        : (selectedVoiceProvider || selectedTextProvider);
      // duration_seconds: the recorder's length, which the backend uses for the card's estimate
      // only when it cannot read the file's own (ADR-052 L10; a WebM without ffprobe).
      let transcribeArgs: Record<string, string | number>;
      if (preview.filePath) {
        transcribeArgs = { file_path: preview.filePath, mime_type: preview.blob.type || 'audio/wav', provider_alias: selectedProviderId, duration_seconds: preview.duration };
      } else {
        transcribeArgs = { audio_base64: await _blobToBase64(preview.blob), mime_type: preview.blob.type || 'audio/webm', provider_alias: selectedProviderId, duration_seconds: preview.duration };
      }
      const response = await sendCommand('transcribe_audio', transcribeArgs);
      if (!response) throw new Error('Not connected to backend');
      if (response.error) throw new Error(response.error);
      const transcription = response.text || '';
      const inputOwnerChatId = previousChatId || activeChatId;
      const next = appendToChatDraft({ drafts: chatDraftInputs, currentInput }, inputOwnerChatId, originChatId, transcription);
      chatDraftInputs = next.drafts;
      currentInput = next.currentInput;
      succeeded = true;

      if (voicePreview === preview) voicePreview = null;
      parkedAttachments = clearParkedVoicePreview(parkedAttachments, originChatId, preview);

      if (originChatId !== inputOwnerChatId) {
        if (transcription) {
          fileOfferToastMessage = 'Transcription added to the draft of the chat it was recorded in';
          showFileOfferToast = true;
          setTimeout(() => (showFileOfferToast = false), 5000);
        } else {
          showFileOfferToast = false;
        }
        return;
      }
      showFileOfferToast = false;

      const textarea = document.getElementById('message-input') as HTMLTextAreaElement;
      if (textarea) { textarea.focus(); textarea.setSelectionRange(currentInput.length, currentInput.length); }
    } catch (error) {
      fileOfferToastMessage = `Transcription failed: ${error}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
    } finally {
      transcribingPreviews.delete(preview);
      isTranscribing = transcribingPreviews.size > 0;
      await cleanupTranscribedVoicePreview(preview, {
        succeeded,
        isStillActivePreview: voicePreview === preview || hasParkedVoicePreview(parkedAttachments, originChatId, preview),
        clearActivePreview: () => {
          if (voicePreview === preview) voicePreview = null;
          parkedAttachments = clearParkedVoicePreview(parkedAttachments, originChatId, preview);
        },
      });
    }
  }

  function handleCancelVoicePreview() {
    const keepTempFile = isTranscribing && voicePreview !== null && transcribingPreviews.has(voicePreview);
    void discardVoicePreview(
      voicePreview,
      () => {
        voicePreview = null;
      },
      { keepTempFile },
    );
  }

  async function _blobToBase64(blob: Blob): Promise<string> {
    const arrayBuffer = await blob.arrayBuffer();
    const uint8Array = new Uint8Array(arrayBuffer);
    let binaryString = '';
    const chunkSize = 8192;
    for (let i = 0; i < uint8Array.length; i += chunkSize) {
      binaryString += String.fromCharCode(...uint8Array.subarray(i, i + chunkSize));
    }
    return btoa(binaryString);
  }

</script>

<!-- Context toggle + file transfer UI + input row -->
<div class="chat-input">
  {#if $aiChats.has(activeChatId) && !activeChatId.startsWith('telegram-')}
    <div class="context-toggle">
      <button
        type="button"
        class="context-toggle-header"
        onclick={() => (contextPanelCollapsed = !contextPanelCollapsed)}
        aria-expanded={!contextPanelCollapsed}
      >
        <span class="context-toggle-title">{contextPanelCollapsed ? '▶' : '▼'} Context Settings</span>
      </button>

      {#if !contextPanelCollapsed}
        {#if isAgentChat}
          <span class="context-hint">This agent reads your personal and device context itself, as its Context Access switches allow.</span>
        {:else}
        <label class="context-checkbox">
          <input id="include-personal-context" name="include-personal-context" type="checkbox" bind:checked={includePersonalContext} />
          <span>
            Include Personal Context (profile, instructions, device info)
            {#if localContextUpdated}<span class="status-badge updated">Updated</span>{/if}
          </span>
        </label>
        {#if !includePersonalContext}
          <span class="context-hint">⚠️ AI won't know your preferences or device specs</span>
        {/if}
        {/if}

        {#if !isAgentChat && includePersonalContext && availableAIScopes.length > 0}
          <div class="ai-scope-selector">
            <label for="ai-scope-select">AI Context Mode:</label>
            <select id="ai-scope-select" bind:value={selectedAIScope}>
              <option value="">Full Access (no filtering)</option>
              {#each availableAIScopes as scopeName}
                <option value={scopeName}>{scopeName}</option>
              {/each}
            </select>
            <span class="context-hint">
              {#if selectedAIScope}🔒 AI can only access: {selectedAIScope} scope{:else}🔓 AI has full context access{/if}
            </span>
          </div>
        {/if}

        {#if includePersonalContext && (activeChatId === 'local_ai' || activeChatId.startsWith('ai_'))}
          <div class="ai-scope-selector">
            <label for="instruction-set-select">AI Instruction Set:</label>
            <select id="instruction-set-select" value={selectedInstructionSet} onchange={(e) => updateInstructionSet((e.target as HTMLSelectElement).value)}>
              <option value="none">None (No Instructions)</option>
              {#if availableInstructionSets}
                {#each Object.entries(availableInstructionSets.sets) as [key, set]}
                  <option value={key}>{set.name} {availableInstructionSets.default === key ? '⭐' : ''}</option>
                {/each}
              {:else}
                <option value="general">General Purpose</option>
              {/if}
            </select>
            <span class="context-hint">Controls AI behavior and responses</span>
          </div>
        {/if}

        {#if $nodeStatus?.peer_info && $nodeStatus.peer_info.length > 0}
          <div class="peer-context-selector">
            <div class="peer-context-header">
              <span class="peer-context-label">Include Peer Context:</span>
              <span class="peer-context-hint">({selectedPeerContexts.size} selected)</span>
            </div>
            <div class="peer-context-checkboxes">
              {#each $nodeStatus.peer_info as peer}
                {@const displayName = peer.name ? `${peer.name} | ${peer.node_id.slice(0, 15)}...` : `${peer.node_id.slice(0, 20)}...`}
                {@const isPeerContextUpdated = peerContextsUpdated.has(peer.node_id)}
                <label class="peer-context-checkbox">
                  <input
                    id={`peer-context-${peer.node_id}`}
                    name={`peer-context-${peer.node_id}`}
                    type="checkbox"
                    checked={selectedPeerContexts.has(peer.node_id)}
                    onchange={() => togglePeerContext(peer.node_id)}
                  />
                  <span>{displayName}{#if isPeerContextUpdated}<span class="status-badge updated">Updated</span>{/if}</span>
                </label>
              {/each}
            </div>
          </div>
        {/if}
      {/if}
    </div>
  {/if}

  <FileTransferUI
    pendingAttachments={pendingAttachments}
    onRemovePendingAttachment={removePendingAttachment}
    onClearAllPendingAttachments={clearAllPendingAttachments}
    isGroupChat={activeChatId?.startsWith('group-')}
    describeForAgents={describeForAgents}
    voicePreview={voicePreview}
    onClearVoicePreview={handleCancelVoicePreview}
    onSendVoiceMessage={handleSendVoiceMessage}
    onTranscribeVoiceMessage={handleTranscribeVoiceMessage}
    {isTranscribing}
    isLocalAIChat={!agentTakesAttachments && (activeChatId === 'local_ai' || activeChatId.startsWith('ai_')
      || activeChatId.startsWith('agent_'))}
    isAgentChat={agentTakesAttachments}
    {sendsAudioToGroup}
    canSendAudio={agentTakesAttachments || voiceAudioSinkExists(activeChatId)}
    nameOf={(id) => peerDisplayNames.get(id)}
    groupNameOf={(id) => $groupChats.get(id)?.name}
    isSendingFile={isSendingFile}
    filePreparationProgress={$filePreparationByChat.get(activeChatId)?.progress ?? null}
    filePreparationCompleted={$filePreparationByChat.get(activeChatId)?.completed ?? null}
    onToggleDescribeForAgents={(v) => describeForAgents = v}
    activeFileTransfers={$activeFileTransfers}
    onCancelTransfer={handleCancelTransfer}
    showFileOfferToast={showFileOfferToast}
    fileOfferToastMessage={fileOfferToastMessage}
    onDismissToast={() => (showFileOfferToast = false)}
  />

  {#if openVote}
    <!-- Its own line above the input: the chat is deliberately not frozen during a vote -->
    <div class="voting-notice" role="status">
      <span>
        {voteNoticeText(openVote, selfNodeId)}
        {#if $knowledgeVoteStatus && $knowledgeVoteStatus.proposal_id === openVote.proposal.proposal_id && $knowledgeVoteStatus.status !== 'success'}
          {$knowledgeVoteStatus.message}
        {/if}
      </span>
      {#if onOpenVote}
        <button type="button" onclick={() => onOpenVote?.(openVote.proposal.proposal_id)}>Open the vote</button>
      {/if}
    </div>
  {/if}
  {#if sessionVote}
    <div class="voting-notice" role="status">
      <span>{sessionVoteNotice(sessionVote, selfNodeId)}</span>
      <button type="button" onclick={() => showSessionVote(sessionVote.proposal.proposal_id)}>Open the vote</button>
    </div>
  {/if}

  <div class="input-row">
    <!-- A provider waiting out a backoff. Not per-chat: the wait belongs to the
         provider, and whoever is watching is the one sitting at the input. -->
    <ProviderRetryBanner />

    {#if $integrityWarnings && $integrityWarnings.count > 0 && !$integrityWarnings.dismissed}
      <IntegrityWarningBanner
        count={$integrityWarnings.count}
        warnings={$integrityWarnings.warnings}
        onDismiss={() => integrityWarnings.update(w => w ? { ...w, dismissed: true } : w)}
      />
    {/if}

    {#if showTokenBanner}
      <TokenWarningBanner
        severity={tokenWarningLevel === 'critical' ? 'critical' : 'warning'}
        percentage={estimatedUsage.percentage}
        onEndSession={() => onEndSession(activeChatId)}
        {isExtracting}
        onCancelExtraction={() => onCancelExtraction?.(activeChatId)}
        dismissible={tokenWarningLevel !== 'critical'}
      />
    {/if}

    <!-- The microphone, the file and Send sit inside the input's frame, which still resizes. -->
    <div class="input-box">
    <textarea
      id="message-input"
      name="message-input"
      bind:value={currentInput}
      placeholder={
        isContextWindowFull ? 'Context window full - Delete text or end session to continue' :
        ($connectionStatus === 'connected' ? (pendingAttachments.length > 0 ? 'Add a caption (optional)...' : 'Type a message or paste an image... (Enter to send, Shift+Enter for new line)') : 'Connect to Core Service first...')
      }
      disabled={$connectionStatus !== 'connected' || isLoading || (activeChatId.startsWith('agent_') && isSleeping)}
      oninput={(e) => { groupPanelRef?.handleMentionInput(e); }}
      onkeydown={(e) => {
        if (groupPanelRef?.getMentionVisible() && (e.key === 'ArrowUp' || e.key === 'ArrowDown' || e.key === 'Tab' || e.key === 'Enter' || e.key === 'Escape')) {
          if (e.key === 'Enter' || e.key === 'Tab' || e.key === 'Escape') e.preventDefault();
          return;
        }
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          if ((isPeerConnected || isTelegramChat || activeChatId === 'local_ai' || activeChatId.startsWith('ai_') || activeChatId.startsWith('agent_') || activeChatId === 'default') && !isSendingFile && composerHasContent(currentInput, pendingAttachments.length > 0)) {
            handleSendMessage(e);
          }
        }
      }}
      onpaste={handlePaste}
    ></textarea>

    <div class="input-actions">
    <VoiceRecorder
      disabled={$connectionStatus !== 'connected' || isLoading || (autoTranscribeEnabled && whisperModelLoading)}
      maxDuration={300}
      onRecordingComplete={handleRecordingComplete}
    />

    <button
      class="file-button"
      onclick={handleSendFile}
      disabled={!fileButtonEnabled(fileButtonState)}
      title={fileButtonTitle(fileButtonState)}
    >📎</button>

    <button
      class="send-button"
      onclick={(e) => handleSendMessage(e)}
      disabled={$connectionStatus !== 'connected' || isLoading || isSendingFile || !composerHasContent(currentInput, pendingAttachments.length > 0) || isContextWindowFull || (!isPeerConnected && !isTelegramChat && activeChatId !== 'local_ai' && !activeChatId.startsWith('ai_') && !activeChatId.startsWith('agent_') && activeChatId !== 'default')}
      title={!isPeerConnected && !isTelegramChat && activeChatId !== 'local_ai' && !activeChatId.startsWith('ai_') && !activeChatId.startsWith('agent_') && activeChatId !== 'default' ? 'Peer disconnected' : ''}
    >
      {#if isLoading || isSendingFile}Sending...{:else}Send{/if}
    </button>
    </div>
    </div>
  </div>
</div>

<!-- Resize Handle -->
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<div
  class="resize-handle"
  class:resizing={isResizing}
  onmousedown={startResize}
  role="separator"
  aria-orientation="horizontal"
  aria-label="Resize chat panel"
>
  <div class="resize-handle-line"></div>
</div>

<!-- Agent Task Board (needs currentInput + handleSendMessage, so lives in ChatPanel) -->
<AgentTaskBoard
  bind:open={showAgentBoard}
  agentId={activeChatId && agentChatToAgentId.has(activeChatId)
    ? (agentChatToAgentId.get(activeChatId) ?? 'agent_001')
    : 'agent_001'}
  onSendToAgent={(msg) => {
    if (activeChatId && agentChatToAgentId.has(activeChatId)) {
      currentInput = msg;
      handleSendMessage();
    }
  }}
  on:close={() => (showAgentBoard = false)}
/>

<style>
  @import "./panels.css";

  .voting-notice button {
    flex-shrink: 0;
    background: none;
    border: 1px solid currentColor;
    border-radius: 4px;
    color: inherit;
    cursor: pointer;
    font: inherit;
    padding: 0.1rem 0.5rem;
  }

  .voting-notice {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    margin: 0 0 0.5rem;
    padding: 0.5rem 0.75rem;
    border-radius: 6px;
    background: rgba(255, 193, 7, 0.12);
    border: 1px solid rgba(255, 193, 7, 0.4);
    color: #b8860b;
    font-size: 0.85rem;
    line-height: 1.35;
  }
</style>
