<!-- src/lib/panels/MessageRouterPanel.svelte -->
<!-- Incoming message routing panel (Phase 3 Step 8) -->
<!-- Logic-only panel — no markup, no styles. -->
<!-- Manages: $p2pMessages, $groupTextReceived, $groupFileReceived, $aiResponseWithImage,         -->
<!--           $coreMessages (execute_ai_query response) routing effects                          -->

<script lang="ts">
  import type { Writable } from 'svelte/store';
  import { mapBackendMessage, speedSummaryOf, turnEndOf } from '$lib/utils/messageMapper';
  import { stopNotesOf } from '$lib/utils/stopNotes';
  import { unbackedClaimOf } from '$lib/utils/unbackedClaim';
  import { imageAnswerBubble } from '$lib/utils/imageAnswerBubble';
  import { liveBubbleId } from '$lib/utils/liveMessageIdentity';
  import { groupFileAgentFields } from '$lib/utils/musicAttachment';
  import {
    p2pMessages,
    groupTextReceived,
    groupFileReceived,
    groupMessageDeleted,
    aiResponseWithImage,
    coreMessages,
    fileRequestStatus,
    attachmentStatus,
  } from '$lib/coreService';
  import { patchAttachmentsById } from '$lib/utils/attachmentRequest';
  import { applyAttachmentStatus } from '$lib/utils/sentFileStatus';
  import { mergeBundleAttachment, reconcileOwnPendingBubble, tagInitialBundleAttachments } from '$lib/utils/liveBundleMerge';
  import { applyAiQueryResponse, chatForAiQueryResponse, showsAiQueryAnswer } from '$lib/utils/aiQueryResponse';
  import { get } from 'svelte/store';
  import { showNotificationIfBackground } from '$lib/notificationService';

  // ---------------------------------------------------------------------------
  // Props
  // ---------------------------------------------------------------------------
  let {
    activeChatId,
    chatHistories,
    chatWindow,
    processedMessageIds,
    commandToChatMap,
    persistCommandToChatMap,
    currentContextHash,
    aiChats,
    agentChatToAgentId,
    onSetChatLoading,
    onUpdateTokenUsage,
    onUpdateContextBreakdown,
    onMarkContextSent,
    onAgentToast,
    getStreamingText,
  }: {
    activeChatId: string;
    chatHistories: Writable<Map<string, any[]>>;
    chatWindow: HTMLElement | null;
    processedMessageIds: Set<string>;
    commandToChatMap: Map<string, string>;
    persistCommandToChatMap?: () => void;
    currentContextHash: string;
    aiChats: Writable<Map<string, any>>;
    agentChatToAgentId?: Map<string, string>;
    onSetChatLoading: (chatId: string, loading: boolean) => void;
    onUpdateTokenUsage: (chatId: string, usage: { used: number; limit: number; windowUnknown?: boolean; historyTokens?: number; tokensAfterLastResponse?: number; tokensAfterLastResponseAt?: string | null; contextBreakdown?: Array<{name: string, tokens: number}> | null }) => void;
    onUpdateContextBreakdown: (chatId: string, breakdown: Array<{name: string, tokens: number}>) => void;
    onMarkContextSent: (chatId: string, hash: string) => void;
    onAgentToast: (message: string, type: 'info' | 'warning' | 'error') => void;
    getStreamingText: () => string;
  } = $props();

  // ---------------------------------------------------------------------------
  // Internal helpers
  // ---------------------------------------------------------------------------

  function isNearBottom(element: HTMLElement | null, threshold: number = 150): boolean {
    if (!element) return true;
    return element.scrollHeight - element.scrollTop - element.clientHeight < threshold;
  }

  function autoScroll() {
    requestAnimationFrame(() => {
      if (chatWindow) {
        chatWindow.scrollTop = chatWindow.scrollHeight;
      }
    });
  }

  function mergeLiveAttachmentsIntoExisting(chatId: string, msg: any): boolean {
    if (!msg?.message_id || !Array.isArray(msg.attachments) || msg.attachments.length === 0) {
      return false;
    }
    const hist = get(chatHistories).get(chatId);
    if (!hist) return false;
    const at = hist.findIndex((m: any) => m.id === msg.message_id);
    if (at < 0) return false;

    const existing = hist[at];
    const incomingIdx = Number.isInteger(msg.attachment_index) ? Number(msg.attachment_index) : undefined;
    const currentAtts = mergeBundleAttachment(existing.attachments, msg.attachments, incomingIdx);

    const updated = hist.slice();
    updated[at] = {
      ...existing,
      ...(msg.text && !existing.text ? { text: msg.text } : {}),
      ...(msg.msg_index !== undefined && existing.msg_index === undefined ? { msg_index: msg.msg_index } : {}),
      attachments: currentAtts,
      pending: false,
      describing: false,
    };
    chatHistories.update(h => {
      const newMap = new Map(h);
      newMap.set(chatId, updated);
      return newMap;
    });
    return true;
  }

  // A file event for a message already on screen completes that bubble (a file
  // this node requested completes the record it was requested for). True when it
  // did; the caller then appends nothing.
  // `index`: where the attachment is in the record, when core names it
  // (`attachment_index`), so a record with two files of one name completes one.
  function completeBubbleInPlace(chatId: string, id: string | undefined, attachments: any[] | undefined,
                                 index?: number): boolean {
    const hist = get(chatHistories).get(chatId);
    const next = hist ? patchAttachmentsById(hist, id, attachments, index) : null;
    if (!next) return false;
    chatHistories.update(h => {
      const newMap = new Map(h);
      newMap.set(chatId, next);
      return newMap;
    });
    return true;
  }

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // "Request file": the requested file arrived; its record on screen gains the path.
  $effect(() => {
    const evt = $fileRequestStatus;
    if (evt && evt.state === 'received' && evt.attachment) {
      completeBubbleInPlace(evt.conversation_id, evt.message_id, [evt.attachment], evt.attachment_index);
      fileRequestStatus.set(null);
    }
  });

  // What became of a file of a message this node sent
  $effect(() => {
    const evt = $attachmentStatus;
    if (!evt) return;
    attachmentStatus.set(null);
    chatHistories.update(h => {
      const next = applyAttachmentStatus(h.get(evt.conversation_id) ?? [], evt);
      return next ? new Map(h).set(evt.conversation_id, next) : h;
    });
  });

  // P2P text/file message routing
  $effect(() => {
    if ($p2pMessages) {
      const msg = $p2pMessages;
      const messageId = msg.message_id || `${msg.sender_node_id}-${msg.text}`;
      const p2pChatId = msg.sender_node_id === "user" ? (msg.conversation_id || activeChatId) : msg.sender_node_id;
      const mergedLive = msg.sender_node_id !== "user"
        && msg.merge_attachment === true
        && mergeLiveAttachmentsIntoExisting(p2pChatId, msg);
      const completed = !mergedLive && msg.sender_node_id !== "user" && msg.message_id
        && completeBubbleInPlace(msg.sender_node_id, msg.message_id, msg.attachments, msg.attachment_index);

      if (!mergedLive && !completed && !processedMessageIds.has(messageId)) {
        processedMessageIds.add(messageId);

        const wasNearBottom = isNearBottom(chatWindow);

        chatHistories.update(h => {
          const newMap = new Map(h);
          const chatId = p2pChatId;
          const hist = newMap.get(chatId) || [];
          const reconciled = msg.sender_node_id === "user" ? reconcileOwnPendingBubble(hist, msg) : null;
          if (reconciled) {
            newMap.set(chatId, reconciled);
            return newMap;
          }
          if (msg.message_id && hist.some((x: any) => x.id === msg.message_id)) {
            return newMap;
          }

          const taggedAtts = tagInitialBundleAttachments(msg.attachments, msg.attachment_index);
          const messageData: any = {
            // The id the backend gave this message, so the history backfill
            // can recognise the bubble as the same message rather than
            // drawing the conversation a second time.
            id: liveBubbleId(msg),
            ...(msg.msg_index !== undefined ? { msg_index: msg.msg_index } : {}),
            sender: msg.sender_node_id,
            senderName: msg.sender_name,
            text: msg.text,
            timestamp: Date.now()
          };
          if (taggedAtts && taggedAtts.length > 0) {
            messageData.attachments = taggedAtts;
          }
          newMap.set(chatId, [...hist, messageData]);
          return newMap;
        });

        // Only a reader at the bottom is followed; one scrolled up stays put.
        if (wasNearBottom || msg.sender_node_id === "user") {
          autoScroll();
        }

        // Send notification if app is in background
        if (msg.sender_node_id !== "user") {
          (async () => {
            const messagePreview = msg.text.length > 50 ? msg.text.slice(0, 50) + '...' : msg.text;
            const notified = await showNotificationIfBackground({
              title: msg.sender_name || msg.sender_node_id.slice(0, 16),
              body: messagePreview
            });
            console.log(`[Notifications] P2P message notification: ${notified ? 'system' : 'skip'}`);
          })();
        }

        if (processedMessageIds.size > 500) {
          const firstId = processedMessageIds.values().next().value;
          if (firstId) processedMessageIds.delete(firstId);
        }
      }
    }
  });

  // Group text message routing (v0.19.0)
  $effect(() => {
    if ($groupTextReceived) {
      const msg = $groupTextReceived;
      const messageId = msg.message_id || `${msg.group_id}-${msg.sender_node_id}-${Date.now()}`;

      if (!processedMessageIds.has(messageId)) {
        processedMessageIds.add(messageId);

        const wasNearBottom = isNearBottom(chatWindow);

        chatHistories.update(h => {
          const newMap = new Map(h);
          const hist = newMap.get(msg.group_id) || [];
          // Preserve backend message_id as the local id when available — enables
          // group_message_deleted to find this message later (e.g. stale morning
          // brief cleanup on Sleep button).
          const mapped = mapBackendMessage(msg, { fallbackSender: msg.sender_node_id, fallbackSenderName: msg.sender_name });
          mapped.id = msg.message_id || crypto.randomUUID();
          mapped.text = msg.text;
          mapped.timestamp = Date.now();
          newMap.set(msg.group_id, [...hist, mapped]);
          return newMap;
        });

        if (wasNearBottom && activeChatId === msg.group_id) {
          autoScroll();
        }

        if (processedMessageIds.size > 500) {
          const firstId = processedMessageIds.values().next().value;
          if (firstId) processedMessageIds.delete(firstId);
        }
      }
    }
  });

  // Group message deletion routing — backend removes a message from group history
  // (e.g. trigger_group_sleep replaces stale morning briefs). Filter by ID first;
  // fall back to sender + content_prefix match for legacy messages whose backend
  // message_id was never stored on the frontend (added before this change shipped).
  $effect(() => {
    if ($groupMessageDeleted) {
      const evt = $groupMessageDeleted;
      chatHistories.update(h => {
        const hist = h.get(evt.group_id);
        if (!hist) return h;
        const filtered = hist.filter(m => {
          if (m.id === evt.message_id) return false;
          if (evt.content_prefix && evt.sender_name
              && m.senderName === evt.sender_name
              && typeof m.text === 'string'
              && m.text.startsWith(evt.content_prefix)) {
            return false;
          }
          return true;
        });
        if (filtered.length === hist.length) return h;
        const newMap = new Map(h);
        newMap.set(evt.group_id, filtered);
        return newMap;
      });
    }
  });

  // Group file/image/voice message routing (v0.19.0)
  $effect(() => {
    if ($groupFileReceived) {
      const msg = $groupFileReceived;
      const messageId = msg.message_id || `group-file-${msg.group_id}-${Date.now()}`;
      const mergedLive = msg.merge_attachment === true
        && mergeLiveAttachmentsIntoExisting(msg.group_id, msg);
      const completed = !mergedLive && msg.sender_node_id !== 'user' && !!msg.message_id
        && completeBubbleInPlace(msg.group_id, msg.message_id, msg.attachments, msg.attachment_index);

      if (!mergedLive && !completed && !processedMessageIds.has(messageId)) {
        processedMessageIds.add(messageId);

        const wasNearBottom = isNearBottom(chatWindow);

        chatHistories.update(h => {
          const newMap = new Map(h);
          const hist = newMap.get(msg.group_id) || [];
          const reconciled = msg.sender_node_id === 'user' ? reconcileOwnPendingBubble(hist, msg) : null;
          if (reconciled) {
            newMap.set(msg.group_id, reconciled);
            return newMap;
          }
          if (msg.message_id && hist.some((x: any) => x.id === msg.message_id)) {
            return newMap;
          }
          const taggedAtts = tagInitialBundleAttachments(msg.attachments, msg.attachment_index);
          const messageData: any = {
            // The id the backend gave this message, so the history backfill
            // can recognise the bubble as the same message rather than
            // drawing the conversation a second time.
            id: liveBubbleId(msg),
            sender: msg.sender_node_id,
            senderName: msg.sender_name,
            text: msg.text || "",
            // The number the record already carries. Without it an image
            // message showed no index until the page was reloaded and the
            // history came back off disk with one.
            msg_index: msg.msg_index,
            timestamp: Date.now(),
            // A file this node's agent posted (chat_post_file) is drawn as the agent's.
            ...groupFileAgentFields(msg),
          };
          if (taggedAtts && taggedAtts.length > 0) {
            messageData.attachments = taggedAtts;
          }
          newMap.set(msg.group_id, [...hist, messageData]);
          return newMap;
        });

        if (wasNearBottom && activeChatId === msg.group_id) {
          autoScroll();
        }

        if (processedMessageIds.size > 500) {
          const firstId = processedMessageIds.values().next().value;
          if (firstId) processedMessageIds.delete(firstId);
        }
      }
    }
  });

  // AI vision response routing (Phase 2)
  $effect(() => {
    if ($aiResponseWithImage) {
      const response = $aiResponseWithImage;
      onSetChatLoading(response.conversation_id, false);
      const wasNearBottom = isNearBottom(chatWindow);

      chatHistories.update(h => {
        const newMap = new Map(h);
        const hist = newMap.get(response.conversation_id) || [];
        newMap.set(response.conversation_id, [
          ...hist,
          imageAnswerBubble(response, crypto.randomUUID(), Date.now())
        ]);
        return newMap;
      });

      if (response.conversation_id === activeChatId && wasNearBottom) {
        autoScroll();
      }
      aiResponseWithImage.set(null);
    }
  });

  // AI query response handler ($coreMessages execute_ai_query)
  $effect(() => {
    if ($coreMessages?.id) {
      const message = $coreMessages;
      const messageId = message.id;

      if (message.command === 'execute_ai_query') {
        // Guard: Skip if already processed (prevents reactive loops in Svelte 5)
        if (processedMessageIds.has(messageId)) {
          console.log(`[execute_ai_query] Skipping already processed message: ${messageId}`);
          return;
        }
        processedMessageIds.add(messageId);
        // Cleanup old processed IDs to prevent memory leak
        if (processedMessageIds.size > 500) {
          const firstId = processedMessageIds.values().next().value;
          if (firstId) processedMessageIds.delete(firstId);
        }

        // Every UI client receives this answer; one sent from another client is placed by the
        // conversation it names, or not at all, and never into the chat open here. It is only
        // shown: this client's spinner, live stream and toasts belong to its own commands.
        const responseCommandId = message.id;
        const sentHere = commandToChatMap.has(responseCommandId);
        const chatId = chatForAiQueryResponse(
          responseCommandId,
          message.payload?.conversation_id,
          commandToChatMap,
          [...get(chatHistories).keys(), ...get(aiChats).keys()],
          agentChatToAgentId,
        );
        if (!chatId || !showsAiQueryAnswer(sentHere, message.status, message.payload?.provider)) {
          console.warn(`[execute_ai_query] Answer to commandId=${responseCommandId} (conversation=${message.payload?.conversation_id}, status=${message.status}) was not sent here; not shown`);
          return;
        }

        // Flush pending buffer and capture streaming text (AgentPanel owns buffer + state)
        const capturedStreamingText = sentHere && chatId === activeChatId ? getStreamingText() : '';
        const wasNearBottom = isNearBottom(chatWindow);

        // CC pending: @CC mention was broadcast to MCP bridge, response comes later
        // via agent_chat_message — just remove the "Thinking..." placeholder
        if (message.status === 'OK' && message.payload.provider === 'cc_pending') {
          onSetChatLoading(chatId, false);
          // Remove the "Thinking..." placeholder entirely
          chatHistories.update(h => {
            const newMap = new Map(h);
            const hist = newMap.get(chatId) || [];
            newMap.set(chatId, hist.filter((m: any) => m.commandId !== responseCommandId));
            return newMap;
          });
          commandToChatMap.delete(responseCommandId);
          persistCommandToChatMap?.();
          return;
        }

        const newText = message.status === 'OK'
          ? message.payload.content
          : `Error: ${message.payload?.message || 'Unknown error'}`;
        // CC auto-responses use provider="cc" — render as 'cc' sender (not 'ai')
        const newSender = message.status === 'OK'
          ? (message.payload.provider === 'cc' ? 'cc' : 'ai')
          : 'system';
        const modelName = message.status === 'OK' ? message.payload.model : undefined;
        // v1.4+: Extract thinking fields for reasoning models
        const thinkingContent = message.status === 'OK' ? message.payload.thinking : undefined;
        const thinkingTokenCount = message.status === 'OK' ? message.payload.thinking_tokens : undefined;
        const thinkingSource = message.status === 'OK' ? message.payload.thinking_source : undefined;
        const toolCallsData = message.status === 'OK' ? (message.payload.tool_calls || []) : [];
        // The record's own mark, read the way a reload reads it (mapBackendMessage).
        const turnEnd = message.status === 'OK' ? turnEndOf(message.payload.turn_end) : undefined;
        const speedSummary = message.status === 'OK' ? speedSummaryOf(message.payload.speed_summary) : undefined;
        const stopNotes = message.status === 'OK' ? stopNotesOf(message.payload.stop_notes) : undefined;
        const unbackedClaim = message.status === 'OK' ? unbackedClaimOf(message.payload.unbacked_claim) : undefined;

        // Show toast notification for errors (helps remote users see host failures)
        if (message.status !== 'OK') {
          console.error(`[TokenCounter] AI query failed: ${message.payload?.message}`);
          onAgentToast(`⚠️ AI Query Failed: ${message.payload?.message || 'Unknown error'}`, 'error');
        }


        // Clear loading state for the specific chat that received the response
        if (sentHere) {
          onSetChatLoading(chatId, false);
          console.log(`[TokenCounter] Loading cleared for chatId=${chatId}`);
        }

        if (chatId) {
          console.log(`[execute_ai_query] Looking for commandId=${responseCommandId} in chatId=${chatId}`);

          chatHistories.update(h => {
            const newMap = new Map(h);
            const hist = newMap.get(chatId) || [];

            const commandIds = hist.filter((m: any) => m.commandId).map((m: any) => m.commandId);
            console.log(`[execute_ai_query] History commandIds:`, commandIds);

            const found = hist.some((m: any) => m.commandId === responseCommandId);
            console.log(`[execute_ai_query] Found matching message: ${found}`);

            // For CC auto-responses, use 'CC'; for agent chats, use the agent's display name
            const agentSenderName = newSender === 'cc'
              ? 'CC'
              : (chatId?.startsWith('agent_') ? ($aiChats.get(chatId)?.name || undefined) : undefined);

            // MSG-CHAIN-LIVE-LEAK (S111 full scope): backend now echoes
            // msg_index for both the user prompt and the assistant response.
            const userMsgIndex = message.status === 'OK' ? (message.payload.user_msg_index || 0) : 0;
            const assistantMsgIndex = message.status === 'OK' ? (message.payload.assistant_msg_index || 0) : 0;
            const assistantMessageId =
              message.status === 'OK' && typeof message.payload.message_id === 'string' && message.payload.message_id
                ? message.payload.message_id
                : undefined;

            const applied = applyAiQueryResponse(hist, {
              responseCommandId,
              sender: newSender,
              senderName: agentSenderName,
              text: newText,
              model: modelName,
              messageId: assistantMessageId,
              userMsgIndex,
              assistantMsgIndex,
              thinking: thinkingContent,
              thinkingTokens: thinkingTokenCount,
              thinkingSource,
              toolCalls: toolCallsData,
              streamingRaw: capturedStreamingText || undefined,
              turnEnd,
              speedSummary,
              stopNotes,
              unbackedClaim,
            });
            if (applied.matchedExisting) {
              console.log(`[execute_ai_query] Enriched existing record for chatId=${chatId}`);
            } else if (applied.appended) {
              console.log(`[execute_ai_query] Appended response without placeholder for chatId=${chatId}`);
            }
            newMap.set(chatId, applied.messages);
            return newMap;
          });

          // Update token usage map with data from response (Phase 2)
          if (message.status === 'OK' && message.payload.tokens_used !== undefined && message.payload.token_limit !== undefined) {
            onUpdateTokenUsage(chatId, {
              used: message.payload.tokens_used,
              limit: message.payload.token_limit,
              windowUnknown: message.payload.token_limit === 0,
              historyTokens: message.payload.history_tokens ?? 0,
              tokensAfterLastResponse: message.payload.tokens_after_last_response ?? 0,
              tokensAfterLastResponseAt: message.payload.tokens_after_last_response_at ?? null,
              contextBreakdown: message.payload.context_breakdown ?? null,
            });
          }
          // Context breakdown arrives even when tokens_used is absent (agent queries)
          if (message.status === 'OK' && message.payload.context_breakdown) {
            onUpdateContextBreakdown(chatId, message.payload.context_breakdown);
          }

          // Phase 7: Mark context as sent (clears "Updated" status)
          if (message.status === 'OK' && currentContextHash) {
            onMarkContextSent(chatId, currentContextHash);
            console.log(`[Context Sent] Marked context as sent for ${chatId}`);
          }

          // Notify on agent response if app is in background
          if (sentHere && message.status === 'OK' && chatId?.startsWith('agent_') && newSender !== 'cc') {
            const preview = newText.length > 80 ? newText.slice(0, 80) + '...' : newText;
            const notifName = $aiChats.get(chatId)?.name || 'Agent';
            showNotificationIfBackground({
              title: notifName,
              body: preview,
            });
          }

          // Clean up the command mapping
          commandToChatMap.delete(responseCommandId);
          persistCommandToChatMap?.();
        }

        if (chatId === activeChatId && wasNearBottom) {
          autoScroll();
        }
      }
    }
  });
</script>

<!-- No markup — logic-only panel -->
