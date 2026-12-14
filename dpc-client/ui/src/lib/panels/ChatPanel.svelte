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
  import { votingConversationId, knowledgeVoteStatus } from '$lib/services/knowledge';
  import {
    connectionStatus,
    nodeStatus,
    groupChats,
    fileTransferOffer,
    filePreparationStarted,
    filePreparationProgress,
    filePreparationCompleted,
    activeFileTransfers,
    fileTransferComplete,
    fileTransferCancelled,
    integrityWarnings,
    firewallRulesUpdated,
    telegramLinkedChats,
    sendCommand,
    sendFile,
    sendVoiceMessage,
    acceptFileTransfer,
    cancelFileTransfer,
    sendToTelegram,
    sendGroupMessage,
    sendGroupImage,
    sendGroupVoiceMessage,
    sendGroupFile,
    userMessageConfirmed,
    coreMessages,
    agentsList,
    providersList,
    peerProviders,
  } from '$lib/coreService';
  import { aiChatWindow, selectedModelRow } from '$lib/utils/chatEffort';
  import { estimateConversationUsage } from '$lib/tokenEstimator';
  import { showNotificationIfBackground } from '$lib/notificationService';
  import { offerOpensDialog, offerQuestion } from '$lib/fileTransferPermission';
  import { untrack, onDestroy } from 'svelte';
  import { confirmAsync } from '$lib/utils/dialog';
  import {
    appendToChatDraft,
    clearParkedFile,
    clearParkedVoicePreview,
    collectParkedVoicePreviews,
    hasParkedVoicePreview,
    parkImageInChat,
    restoreVoicePreviewToChat,
    switchChatAttachments,
    switchChatDraft,
    type ParkedComposerAttachments,
  } from '$lib/utils/chatDraftInputs';
  import { chatInstructionSet, DEFAULT_AI_CHAT_NAME } from '$lib/utils/aiChatStore';
  import { agentAliasToSend } from '$lib/utils/rememberedProvider';
  import { applyUserMessageConfirmed, unconfirmedUserBubbles } from '$lib/utils/liveMessageIdentity';
  import type { Message, Mention, MessageAttachment } from '$lib/types.js';
  import { getLocalFileSize } from '$lib/fileSendTimeout';
  import { composerHasContent, pendingFileFrom, replacedAttachmentNotice, type PendingFile } from '$lib/utils/pendingAttachment';
  import {
    AGENT_SEND_CONFIRM_TIMEOUT_MS, HeldSendTimers, bubbleAttachmentFor, composerAfterLateConfirmation,
    composerAfterRefusal, composerAfterTimeout, confirmedAttachments, fileButtonEnabled, fileButtonTitle,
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
    onOpenVote?: (() => void) | null;
    /** The page's Extract Knowledge handler, shared with SessionControls. */
    onEndSession: (conversationId: string) => void | Promise<void>;
    /** Whether the active chat is extracting (the page's extractingChats), and its Cancel. */
    isExtracting?: boolean;
    onCancelExtraction?: (conversationId: string) => void | Promise<void>;
  } = $props();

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
  type PendingImage = { dataUrl: string; filename: string; sizeBytes: number };
  let voicePreview = $state<VoicePreview | null>(null);
  let isTranscribing = $state(false);
  const transcribingPreviews = new Set<VoicePreview>();
  let pendingImage = $state<PendingImage | null>(null);
  let describeForAgents = $state(false); // "Describe for agents (VL)" toggle, group image sends only
  let parkedAttachments = $state(
    new Map<string, ParkedComposerAttachments<PendingImage, PendingFile, VoicePreview>>()
  );

  // Resize
  let isResizing = $state(false);
  let resizeStartY = 0;
  let resizeStartHeight = 0;

  // File offer (incoming from peer)
  let showFileOfferDialog = $state(false);
  let currentFileOffer = $state<any>(null);
  let fileOfferRules = $state<any>(null);
  let showFileOfferToast = $state(false);
  let fileOfferToastMessage = $state('');

  // The file picked with the paperclip, held above the input like pendingImage:
  // Send sends it alone or with the words typed, as one message (Mike's call,
  // 2026-11-19). One attachment per message: a file and a pasted image replace
  // each other, and the toast says which went.
  let pendingFile = $state<PendingFile | null>(null);
  // Sends into an agent chat with an attachment that core has not yet confirmed,
  // by command id: a refusal puts the words and the attachment back (HeldAgentSend).
  const heldAgentSends = new Map<string, HeldAgentSend<PendingFile, VoicePreview>>();
  // Neither the confirmation nor an ERROR in time (core accepted and died): the
  // send is given back as a refusal would be, and what was given back is kept
  // here, by command id, until a late confirmation or an answer settles it.
  const heldSendTimers = new HeldSendTimers(AGENT_SEND_CONFIRM_TIMEOUT_MS);
  const unconfirmedAgentSends = new Map<string, UnconfirmedRestore<PendingFile, VoicePreview>>();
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
  let isSendingFile = $state(false);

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
          { parked: parkedAttachments, pendingImage, describeForAgents, pendingFile, voicePreview },
          previousChatId,
          currentChat,
        );
        parkedAttachments = nextAtt.parked;
        pendingImage = nextAtt.pendingImage;
        describeForAgents = nextAtt.describeForAgents;
        pendingFile = nextAtt.pendingFile;
        voicePreview = nextAtt.voicePreview;
      });
      previousChatId = currentChat;
    }
  });

  // File offer received from peer
  $effect(() => {
    if ($fileTransferOffer) {
      const { node_id, filename, size_bytes, transfer_id, sender_name, group_id } = $fileTransferOffer;
      if (!offerOpensDialog($fileTransferOffer)) {
        fileOfferToastMessage = `Receiving file: ${filename} from ${sender_name || 'group member'}`;
        showFileOfferToast = true;
        setTimeout(() => (showFileOfferToast = false), 3000);
        return;
      }
      currentFileOffer = $fileTransferOffer;
      showFileOfferDialog = true;
      if ($fileTransferOffer.awaiting_permission) loadFileOfferRules();
      (async () => {
        await showNotificationIfBackground({
          title: offerQuestion($fileTransferOffer, (id) => peerDisplayNames.get(id))?.title ?? `File from ${sender_name || node_id.slice(0, 16)}`,
          body: `${filename} (${(size_bytes / 1048576).toFixed(2)} MB)`,
        });
      })();
    }
  });

  // The rules "Always allow" copies its limits from, read when a question opens; the box falls back to the default
  async function loadFileOfferRules() {
    try {
      const result = await sendCommand('get_firewall_rules', {});
      fileOfferRules = result?.status === 'success' ? result.rules : null;
    } catch {
      fileOfferRules = null;
    }
  }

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
      const nameOf = (id: string) => peerDisplayNames.get(id);
      const notice = cancelNotice(cancelled, nameOf);
      fileOfferToastMessage = notice.toast;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
      (async () => {
        await showNotificationIfBackground({ title: notice.title, body: notice.body });
      })();
      // An offer that lapsed (or was withdrawn) closes its dialog; untracked, so the toast is not re-raised when a dialog opens
      untrack(() => {
        if (currentFileOffer && currentFileOffer.transfer_id === cancelled.transfer_id) {
          showFileOfferDialog = false;
          currentFileOffer = null;
        }
      });
      // The toast is gone in 5 s; the receiver's sentence stays in the chat. Guarded by
      // transfer id because the effect also re-runs when a prop it reads changes.
      if (cancelled.transfer_id !== lastRefusalNoticeId) {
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
    resizeStartHeight = chatPanelHeight;
    e.preventDefault();
    document.body.classList.add('resizing');
    document.addEventListener('mousemove', handleResize);
    document.addEventListener('mouseup', stopResize);
  }

  function handleResize(e: MouseEvent) {
    if (!isResizing) return;
    chatPanelHeight = Math.max(300, resizeStartHeight + (e.clientY - resizeStartY));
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
    if (pendingImage || pendingFile || currentInput.trim()) {
      logAction('send', activeChatId, event);
    }
    if (pendingImage) {
      await _sendImageMessage();
      return;
    }
    if (pendingFile) {
      await _sendFileMessage();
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
      await _sendTelegramMessage(text);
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
          updated[at] = { ...updated[at], attachments: kept };
        }
      }
      if (updated === hist) return h;
      const m = new Map(h);
      m.set(chatId, updated);
      return m;
    });
  });

  async function _sendImageMessage() {
    const text = currentInput.trim();
    const imageData = pendingImage!;
    const dfa = describeForAgents;
    currentInput = '';
    chatDraftInputs = new Map(chatDraftInputs).set(activeChatId, '');
    pendingImage = null;
    describeForAgents = false;

    if ($aiChats.has(activeChatId) && !activeChatId.startsWith('telegram-')) {
      // AI vision; send_image carries no command id to match the confirmation by
      const bubbleId = crypto.randomUUID();
      unconfirmedUserBubbles.set(bubbleId, null);
      chatHistories.update(h => {
        const m = new Map(h);
        const hist = m.get(activeChatId) || [];
        m.set(activeChatId, [...hist, {
          id: bubbleId, sender: 'user', text: text || '[Image]', timestamp: Date.now(),
          attachments: [{ type: 'image', filename: imageData.filename, thumbnail: imageData.dataUrl, size_bytes: imageData.sizeBytes }],
        }]);
        return m;
      });
      // An agent's answer may take minutes, and the user may switch chats meanwhile.
      const visionChatId = activeChatId;
      try {
        setChatLoading(visionChatId, true);
        const visionProvider = parseProviderSelection(selectedVisionProvider);
        const payload: any = {
          conversation_id: agentChatToAgentId.get(activeChatId) ?? activeChatId,
          image_base64: imageData.dataUrl,
          filename: imageData.filename,
          caption: text,
          provider_alias: visionProvider.alias,
          // An agent chat's image goes to its agent, whatever the map was left holding.
          chat_provider: isAgentChat ? 'dpc_agent' : (get(chatProviders).get(activeChatId) || null),
        };
        if (!isAgentChat && visionProvider.source === 'remote' && visionProvider.nodeId) {
          payload.compute_host = visionProvider.nodeId;
        }
        await sendCommand('send_image', payload);
        autoScroll();
      } catch (error) {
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
      let writtenTempPath: string | null = null;
      try {
        const response = await fetch(imageData.dataUrl);
        const blob = await response.blob();
        const arrayBuffer = await blob.arrayBuffer();
        const uint8Array = new Uint8Array(arrayBuffer);
        if (isTauriEnvironment()) {
          const { writeFile, BaseDirectory, mkdir } = await import('@tauri-apps/plugin-fs');
          const { invoke } = await import('@tauri-apps/api/core');
          const filename = imageData.filename || `screenshot_${Date.now()}.png`;
          const homeDir = await invoke<string>('get_home_directory');
          const fullPath = joinDpcTempPath(homeDir, filename);
          await mkdir('.dpc/temp', { baseDir: BaseDirectory.Home, recursive: true });
          await writeFile(`.dpc/temp/${filename}`, uint8Array, { baseDir: BaseDirectory.Home });
          writtenTempPath = fullPath;
          const result = await sendToTelegram(tgChatId, text || '', [], undefined, undefined, undefined, fullPath);
          if (!result || result.status === 'error') {
            throw new Error(result?.message || 'Failed to send screenshot to Telegram');
          }
          // Keep `fullPath` on success: core's `send_to_telegram` only enqueues `file_path`
          // onto `telegram_manager._outgoing_queue` for asynchronous upload by `_message_sender_loop`,
          // and `chatHistories` references `file_path` directly in `ImageMessage`.
          chatHistories.update(h => {
            const m = new Map(h);
            const hist = m.get(tgChatId) || [];
            m.set(tgChatId, [...hist, {
              id: crypto.randomUUID(), sender: 'user', text: text || '', timestamp: Date.now(),
              attachments: [{ type: 'image', filename, file_path: fullPath, size_bytes: uint8Array.length }],
            }]);
            return m;
          });
        } else {
          throw new Error('Telegram file transfer requires Tauri desktop app');
        }
      } catch (error) {
        if (writtenTempPath) {
          await removeTempFile(writtenTempPath);
        }
        fileOfferToastMessage = `Failed to send screenshot to Telegram: ${error}`;
        showFileOfferToast = true;
        setTimeout(() => (showFileOfferToast = false), 5000);
      }
    } else if (activeChatId.startsWith('group-')) {
      // Group image: caption + "Describe for agents (VL)" are already set on the
      // inline preview, so send directly — no redundant confirmation dialog.
      // Optimistic pending bubble: show the image immediately and, when a VL pass
      // is requested, a "Describing… (VL)" indicator while the backend runs vision.
      // The group_file_received broadcast replaces this bubble (matched by
      // filename) with the real message (caption + VL description).
      const gid = activeChatId;
      const pendingId = crypto.randomUUID();
      chatHistories.update(h => {
        const m = new Map(h);
        const hist = m.get(gid) || [];
        m.set(gid, [...hist, {
          id: pendingId, sender: 'user', senderName: 'You', text, timestamp: Date.now(),
          attachments: [{ type: 'image', filename: imageData.filename, thumbnail: imageData.dataUrl, size_bytes: imageData.sizeBytes }],
          pending: true, describing: dfa,
        }]);
        return m;
      });
      autoScroll();
      try {
        reportNotOffered(gid, await sendGroupImage(gid, imageData.dataUrl, imageData.filename, text, dfa));
      } catch (error) {
        // Drop the optimistic bubble if the send failed.
        chatHistories.update(h => {
          const m = new Map(h);
          m.set(gid, (m.get(gid) || []).filter((x: any) => x.id !== pendingId));
          return m;
        });
        fileOfferToastMessage = `Failed to send image: ${error}`;
        showFileOfferToast = true;
        setTimeout(() => (showFileOfferToast = false), 5000);
      }
    } else {
      // P2P screenshot
      try {
        const imageSizeMB = (imageData.dataUrl.length * 0.75) / (1024 * 1024);
        if (imageSizeMB > 25 && !(await confirmAsync(`This screenshot is ${imageSizeMB.toFixed(1)} MB. Continue?`))) {
          return;
        }
        await sendCommand('send_p2p_image', { node_id: activeChatId, image_base64: imageData.dataUrl, filename: imageData.filename, text });
      } catch (error) {
        fileOfferToastMessage = `Failed to send screenshot: ${error instanceof Error ? error.message : String(error)}`;
        showFileOfferToast = true;
        setTimeout(() => (showFileOfferToast = false), 5000);
      }
    }
  }

  /** Sends the query; the command id, or null when it could not be sent. */
  async function _sendAIQuery(
    text: string,
    bubbleId: string,
    attachment?: AgentChatAttachment,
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
    if (attachment) payload.attachment = attachment;

    // The header's Reasoning control for a chat with no agent behind it. An agent
    // carries its own level in its config and the loop reads it there; this one has
    // nowhere to be stored, so it rides the query. Empty means «Config» — the alias
    // decides, which is what the selector's first option says.
    const chatSpecificEffort = get(chatEfforts).get(targetChatId);
    if (chatSpecificEffort) payload.reasoning_effort = chatSpecificEffort;

    // An agent chat runs on the agent's own configuration (Agent Configuration,
    // 2026-11-25): an alias left in the map by the removed Text selector is not sent.
    const chatSpecificProvider = targetIsAgentChat ? 'dpc_agent' : get(chatProviders).get(targetChatId);
    if (chatSpecificProvider) {
      payload.provider = chatSpecificProvider;
      if (chatMeta?.compute_host) payload.compute_host = chatMeta.compute_host;
      const agentAlias = agentAliasToSend(chatSpecificProvider, chatMeta?.llm_provider, targetIsAgentChat);
      if (agentAlias) payload.agent_llm_provider = agentAlias;
    } else {
      const textProvider = parseProviderSelection(selectedTextProvider);
      if (textProvider.source === 'remote' && textProvider.nodeId) {
        payload.compute_host = textProvider.nodeId;
        payload.provider = textProvider.alias;
      } else if (textProvider.alias) {
        payload.provider = textProvider.alias;
      }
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

  // A file or a recording for the agent, with the words typed, as one message:
  // the bubble at once, then the same query a typed message makes, with the
  // attachment core keeps in the chat's files/ before the agent's turn.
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

  // Core refused a send with an attachment (or it never left): the words and the
  // attachment go back to the composer (or the chat's parked slot if switched away),
  // and the bubble that showed them as sending goes, since nothing was recorded.
  // The error reply stays as the record of why (MessageRouterPanel writes it).
  // The name a give-back toast uses for the chat it went to, when that is not the open one.
  function otherChatName(chatId: string): string | undefined {
    if (chatId === activeChatId) return undefined;
    return get(aiChats).get(chatId)?.name || (chatId === 'local_ai' ? DEFAULT_AI_CHAT_NAME : chatId);
  }

  function restoreRefusedAgentSend(held: HeldAgentSend<PendingFile, VoicePreview>, reason: string) {
    const next = composerAfterRefusal({
      activeChatId, currentInput, drafts: chatDraftInputs, pendingFile, pendingImage, voicePreview,
      parked: parkedAttachments,
    }, held);
    currentInput = next.currentInput;
    chatDraftInputs = next.drafts;
    pendingFile = next.pendingFile;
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
    fileOfferToastMessage = refusalNoticeFor(reason, next.attachmentRestored, !!(held.file || held.recording),
                                             otherChatName(held.chatId));
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), 7000);
  }

  // Core neither confirmed nor refused a held send in time. The words and the
  // attachment go back and the bubble goes, as on a refusal; the "Thinking..."
  // placeholder keeps its command id (a late answer still lands in it) but says
  // what happened, and the chat stops loading. A recording that could not go
  // back keeps its temp file: core may still be moving it.
  function expireHeldAgentSend(commandId: string) {
    const held = heldAgentSends.get(commandId);
    if (!held) return;
    heldAgentSends.delete(commandId);
    const { next, restore } = composerAfterTimeout({
      activeChatId, currentInput, drafts: chatDraftInputs, pendingFile, pendingImage, voicePreview,
      parked: parkedAttachments,
    }, held);
    unconfirmedAgentSends.set(commandId, restore);
    currentInput = next.currentInput;
    chatDraftInputs = next.drafts;
    pendingFile = next.pendingFile;
    voicePreview = next.voicePreview;
    parkedAttachments = next.parked;
    unconfirmedUserBubbles.delete(held.bubbleId);
    setChatLoading(held.chatId, false);
    const notice = unconfirmedNoticeFor(AGENT_SEND_CONFIRM_TIMEOUT_MS, next.attachmentRestored, !!(held.file || held.recording),
                                        otherChatName(held.chatId));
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

  // Core confirmed a send after it had timed out: the record exists. The bubble
  // comes back (the confirmation then numbers it and gives it the kept copy), the
  // placeholder thinks again, and the draft given back is taken out while the
  // person has not touched it (composerAfterLateConfirmation), so nothing is sent twice.
  function reconcileLateConfirmation(commandId: string, late: UnconfirmedRestore<PendingFile, VoicePreview>) {
    const { held } = late;
    const next = composerAfterLateConfirmation({
      activeChatId, currentInput, drafts: chatDraftInputs, pendingFile, pendingImage, voicePreview,
      parked: parkedAttachments,
    }, late);
    currentInput = next.currentInput;
    chatDraftInputs = next.drafts;
    pendingFile = next.pendingFile;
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

  async function _sendTelegramMessage(text: string) {
    try {
      const linkedChatId = $telegramLinkedChats.get(activeChatId);
      if (linkedChatId) await sendToTelegram(activeChatId, text);
    } catch (error) {
      console.error('[Telegram] Failed to send message:', error);
    }
  }

  // ---------------------------------------------------------------------------
  // File send
  // ---------------------------------------------------------------------------
  async function handleSendFile() {
    const isTauriEnv = typeof window !== 'undefined' && ((window as any).isTauri === true || !!(window as any).__TAURI__);
    if (!isTauriEnv) return;
    if (activeChatId.startsWith('telegram-') && !$telegramLinkedChats.get(activeChatId)) return;
    const pickedFor = activeChatId;
    const { open } = await import('@tauri-apps/plugin-dialog');
    const filePath = await open({ multiple: false, title: 'Select file to send' });
    if (!filePath || typeof filePath !== 'string' || activeChatId !== pickedFor) return;

    const picked = pendingFileFrom(filePath, await getLocalFileSize(filePath));
    if (activeChatId !== pickedFor || isSendingFile) return;
    const replaced = pendingImage
      ? { kind: 'image' as const, name: pendingImage.filename }
      : pendingFile ? { kind: 'file' as const, name: pendingFile.fileName } : null;
    if (pendingImage) clearPendingImage();
    pendingFile = picked;
    if (replaced) showReplacedNotice(replaced, picked.fileName);
    document.getElementById('message-input')?.focus();
  }

  function clearPendingFile() { if (!isSendingFile) pendingFile = null; }

  function showReplacedNotice(replaced: { kind: 'image' | 'file'; name: string }, byName: string) {
    fileOfferToastMessage = replacedAttachmentNotice(replaced, byName);
    showFileOfferToast = true;
    setTimeout(() => (showFileOfferToast = false), 5000);
  }

  // The picked file and the words typed with it, one message. The chip and the
  // words stay until core has the file, so a failed send can be sent again; the
  // chip shows the preparation (hashing) meanwhile.
  async function _sendFileMessage() {
    if (!pendingFile || isSendingFile) return;
    const file = pendingFile;
    const chatId = activeChatId;
    const text = currentInput.trim();
    if (agentTakesAttachments) {
      // Core copies it into the chat's files/ and the agent reads where it is kept.
      // A refusal puts the chip and the words back (restoreRefusedAgentSend).
      const sendIsAgentChat = isAgentChat;
      pendingFile = null;
      await _sendAgentAttachment(text, pickedFileAttachment(file.filePath), file.sizeBytes, { file }, chatId, sendIsAgentChat);
      return;
    }
    isSendingFile = true;
    try {
      let groupResult: any = null;
      if (chatId.startsWith('group-')) {
        groupResult = await sendGroupFile(chatId, file.filePath, text);
        if (groupResult?.status === 'error') throw new Error(groupResult.message || 'the group send failed');
      } else {
        // One-to-one, and a Telegram-linked chat through the same command as before
        await sendFile(chatId, file.filePath, text);
      }
      // Sent. The person may have moved to another chat meanwhile: only this
      // chat's chip and words belong to the message.
      if (pendingFile === file) pendingFile = null;
      parkedAttachments = clearParkedFile(parkedAttachments, chatId, file);
      chatDraftInputs = new Map(chatDraftInputs).set(chatId, '');
      if (activeChatId === chatId && currentInput.trim() === text) currentInput = '';
      if (!(groupResult && reportNotOffered(chatId, groupResult))) {
        // A group file offered to nobody is kept here, not "sending".
        const keptOnly = savedOnlyHereNotice(groupResult, (id) => peerDisplayNames.get(id));
        fileOfferToastMessage = keptOnly ?? 'Sending...';
        showFileOfferToast = true;
        setTimeout(() => (showFileOfferToast = false), keptOnly ? 5000 : 3000);
      }
      autoScroll();
    } catch (error) {
      fileOfferToastMessage = `Failed to send: ${error instanceof Error ? error.message : String(error)}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
    } finally {
      isSendingFile = false;
      filePreparationStarted.set(null);
      filePreparationProgress.set(null);
      filePreparationCompleted.set(null);
    }
  }

  async function handleAcceptFile(remember: boolean = false) {
    if (!currentFileOffer) return;
    try {
      const filename = currentFileOffer.filename;
      const result = await acceptFileTransfer(currentFileOffer.transfer_id, remember);
      showFileOfferDialog = false;
      currentFileOffer = null;
      fileOfferToastMessage = remember && result && result.remembered === false
        ? `Downloading: ${filename} (not remembered: ${result.remember_error ?? 'save failed'})`
        : `Downloading: ${filename}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 3000);
    } catch (error) {
      fileOfferToastMessage = `Failed to accept: ${error}`;
      showFileOfferToast = true;
      setTimeout(() => (showFileOfferToast = false), 5000);
    }
  }

  async function handleRejectFile() {
    if (!currentFileOffer) return;
    try {
      await cancelFileTransfer(currentFileOffer.transfer_id, 'user_rejected');
      showFileOfferDialog = false;
      currentFileOffer = null;
    } catch (error) {
      console.error('Error rejecting file:', error);
    }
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
  function clearPendingImage() { pendingImage = null; describeForAgents = false; }

  // A pasted image takes the composer's one attachment place; a file waiting
  // there is dropped, and the toast says so.
  function setPendingImage(image: { dataUrl: string; filename: string; sizeBytes: number }) {
    if (isSendingFile) return;  // the file being sent keeps its place until core has it
    const replaced = pendingFile;
    pendingFile = null;
    pendingImage = image;
    if (replaced) showReplacedNotice({ kind: 'file', name: replaced.fileName }, image.filename);
  }

  async function handlePaste(e: ClipboardEvent) {
    const items = e.clipboardData?.items;
    if (!items) return;
    const pasteChatId = activeChatId;

    for (const item of items) {
      if (item.type.startsWith('image/')) {
        e.preventDefault();
        const blob = item.getAsFile();
        if (!blob) continue;
        const reader = new FileReader();
        reader.onload = (ev) => {
          const dataUrl = ev.target?.result as string;
          const img = { dataUrl, filename: `paste_${Date.now()}.${item.type.split('/')[1] || 'png'}`, sizeBytes: blob.size };
          if (activeChatId === pasteChatId) {
            setPendingImage(img);
          } else if (!isSendingFile) {
            parkedAttachments = parkImageInChat(parkedAttachments, pasteChatId, img);
          }
        };
        reader.readAsDataURL(blob);
        return;
      }
    }

    // Fallback: navigator.clipboard API
    try {
      const clipItems = await navigator.clipboard.read();
      for (const clipItem of clipItems) {
        for (const type of clipItem.types) {
          if (type.startsWith('image/')) {
            e.preventDefault();
            const blob = await clipItem.getType(type);
            const reader = new FileReader();
            reader.onload = (ev) => {
              const dataUrl = ev.target?.result as string;
              const img = { dataUrl, filename: `paste_${Date.now()}.${type.split('/')[1] || 'png'}`, sizeBytes: blob.size };
              if (activeChatId === pasteChatId) {
                setPendingImage(img);
              } else if (!isSendingFile) {
                parkedAttachments = parkImageInChat(parkedAttachments, pasteChatId, img);
              }
            };
            reader.readAsDataURL(blob);
            return;
          }
        }
      }
    } catch { /* not supported or denied */ }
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
        await sendToTelegram(sendChatId, '', [], base64Audio, duration, blob.type || 'audio/webm');
        chatHistories.update(h => {
          const m = new Map(h);
          const hist = m.get(sendChatId) || [];
          m.set(sendChatId, [...hist, {
            id: crypto.randomUUID(), sender: 'user', text: 'Voice message', timestamp: Date.now(),
            attachments: [{ type: 'voice', filename: `voice_${Date.now()}.${(blob.type || 'audio/webm').split('/')[1]}`, file_path: '', size_bytes: blob.size, mime_type: blob.type || 'audio/webm', voice_metadata: { duration_seconds: duration, sample_rate: 48000, channels: 1, codec: 'opus', recorded_at: new Date().toISOString() } }],
          }]);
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
            if (result?.status === 'error') throw new Error(result.message || 'the group send failed');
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
    pendingImage={pendingImage}
    onClearPendingImage={clearPendingImage}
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
    showFileOfferDialog={showFileOfferDialog}
    currentFileOffer={currentFileOffer}
    firewallRules={fileOfferRules}
    nameOf={(id) => peerDisplayNames.get(id)}
    groupNameOf={(id) => $groupChats.get(id)?.name}
    onAcceptFile={handleAcceptFile}
    onRejectFile={handleRejectFile}
    pendingFile={pendingFile}
    onClearPendingFile={clearPendingFile}
    isSendingFile={isSendingFile}
    filePreparationProgress={$filePreparationProgress}
    filePreparationCompleted={$filePreparationCompleted}
    onToggleDescribeForAgents={(v) => describeForAgents = v}
    activeFileTransfers={$activeFileTransfers}
    onCancelTransfer={handleCancelTransfer}
    showFileOfferToast={showFileOfferToast}
    fileOfferToastMessage={fileOfferToastMessage}
    onDismissToast={() => (showFileOfferToast = false)}
  />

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

    {#if $votingConversationId && $votingConversationId === activeChatId}
      <div class="voting-notice" role="status">
        A knowledge commit is being voted on. Messages written now are not part
        of it — they will go into the next one.
        {#if $knowledgeVoteStatus && $knowledgeVoteStatus.conversation_id === activeChatId && $knowledgeVoteStatus.status !== 'success'}
          <div class="vote-held">
            <span>{$knowledgeVoteStatus.message}</span>
            {#if onOpenVote}
              <button type="button" onclick={onOpenVote}>Open the vote</button>
            {/if}
          </div>
        {/if}
      </div>
    {/if}

    <!-- The microphone, the file and Send sit inside the input's frame, which still resizes. -->
    <div class="input-box">
    <textarea
      id="message-input"
      name="message-input"
      bind:value={currentInput}
      placeholder={
        isContextWindowFull ? 'Context window full - Delete text or end session to continue' :
        ($connectionStatus === 'connected' ? (pendingImage || pendingFile ? 'Add a caption (optional)...' : 'Type a message or paste an image... (Enter to send, Shift+Enter for new line)') : 'Connect to Core Service first...')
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
          if ((isPeerConnected || isTelegramChat || activeChatId === 'local_ai' || activeChatId.startsWith('ai_') || activeChatId.startsWith('agent_') || activeChatId === 'default') && !isSendingFile && composerHasContent(currentInput, !!(pendingImage || pendingFile))) {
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
      disabled={$connectionStatus !== 'connected' || isLoading || isSendingFile || !composerHasContent(currentInput, !!(pendingImage || pendingFile)) || isContextWindowFull || (!isPeerConnected && !isTelegramChat && activeChatId !== 'local_ai' && !activeChatId.startsWith('ai_') && !activeChatId.startsWith('agent_') && activeChatId !== 'default')}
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

  .vote-held {
    margin-top: 0.4rem;
    display: flex;
    gap: 0.5rem;
    align-items: baseline;
    flex-wrap: wrap;
  }

  .vote-held button {
    background: none;
    border: 1px solid currentColor;
    border-radius: 4px;
    color: inherit;
    cursor: pointer;
    font: inherit;
    padding: 0.1rem 0.5rem;
  }

  .voting-notice {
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
