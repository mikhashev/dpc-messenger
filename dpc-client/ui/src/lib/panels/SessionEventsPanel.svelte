<!-- src/lib/panels/SessionEventsPanel.svelte -->
<!-- Session lifecycle events: proposal, result, conversation reset -->
<!-- Logic-only panel — no markup, no styles. -->

<script lang="ts">
  import type { Writable } from 'svelte/store';
  import {
    newSessionProposal,
    nodeStatus,
    newSessionResult,
    conversationReset,
    loadRejectedRecords,
  } from '$lib/coreService';
  import { showNotificationIfBackground } from '$lib/notificationService';
  import { sessionResultText } from '$lib/services/openSessionVotes';

  // ---------------------------------------------------------------------------
  // Props
  // ---------------------------------------------------------------------------
  let {
    chatHistories,
    getPeerDisplayName,
    onNotApproved,
    onClearStateForConversation,
    onConversationReset,
  }: {
    chatHistories: Writable<Map<string, any[]>>;
    getPeerDisplayName: (id: string) => string;
    /** The vote ended and the history stays: `message` says who was against or silent. */
    onNotApproved: (message: string, conversationId: string) => void;
    onClearStateForConversation: (conversationId: string) => void;
    onConversationReset?: (conversationId: string, clear: () => void) => void;
  } = $props();

  // Track recent New Session approval to suppress duplicate conversationReset dialog
  let recentNewSessionConvId: string | null = $state(null);

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // The dialog opens by itself (openSessionVotes.ts); this tells a person whose window is behind others.
  $effect(() => {
    const proposal = $newSessionProposal;
    if (proposal) {
      newSessionProposal.set(null);
      // This node's own vote, given back after its restart.
      if (proposal.initiator_node_id === $nodeStatus?.node_id) return;

      (async () => {
        const initiatorName = getPeerDisplayName(proposal.initiator_node_id);
        const notified = await showNotificationIfBackground({
          title: 'New Session Requested',
          body: `${initiatorName} wants to start a new session`
        });
        console.log(`[Notifications] New session proposal notification: ${notified ? 'system' : 'skip'}`);
      })();
    }
  });

  $effect(() => {
    const ended = $newSessionResult;
    if (!ended || ended.result === "approved") return;
    newSessionResult.set(null);
    const message = sessionResultText(ended, $nodeStatus?.node_id || '', getPeerDisplayName);
    if (!message) return;
    onNotApproved(message, ended.conversation_id);
    void showNotificationIfBackground({ title: 'New Session not approved', body: message });
  });

  // Clear frontend state when new session approved (v0.11.3)
  $effect(() => {
    if ($newSessionResult && $newSessionResult.result === "approved") {
      // v0.20.0 FIX: Prioritize conversation_id over sender_node_id
      // For group chats, conversation_id is the group_id (correct)
      // sender_node_id is only used as fallback for legacy peer chats
      const conversationId = $newSessionResult.conversation_id || $newSessionResult.sender_node_id || '';

      (async () => {
        const notified = await showNotificationIfBackground({
          title: `Session ${$newSessionResult.result}`,
          body: `New session ${$newSessionResult.result}`
        });
        console.log(`[Notifications] New session result notification: ${notified ? 'system' : 'skip'}`);
      })();

      console.log('[NewSession] Clearing chat for:', conversationId);
      console.log('[NewSession] sender_node_id:', $newSessionResult.sender_node_id);
      console.log('[NewSession] conversation_id:', $newSessionResult.conversation_id);

      chatHistories.update(h => {
        const newMap = new Map(h);
        newMap.set(conversationId, []);
        return newMap;
      });

      onClearStateForConversation(conversationId);
      // The backend moved the chat's red rows to the archive when it cleared
      // the history: ask again, so the chat shows the archive line and not the
      // old rows.
      loadRejectedRecords(conversationId);
      recentNewSessionConvId = conversationId;
      newSessionResult.set(null);
    }
  });

  // Clear chat window on conversation reset (v0.11.3 — AI chats and P2P resets)
  $effect(() => {
    if ($conversationReset) {
      const conversationId = $conversationReset.conversation_id;
      console.log('[ConversationReset] Received for:', conversationId);
      conversationReset.set(null);
      // A reset moves the chat's red rows to the archive on the backend, whether
      // or not the window is cleared below (a confirm dialog may decide that).
      loadRejectedRecords(conversationId);

      // Skip if already handled by New Session approval (avoid double dialog)
      if (recentNewSessionConvId === conversationId) {
        console.log('[ConversationReset] Skipping — already cleared by New Session');
        recentNewSessionConvId = null;
        return;
      }

      const doClear = () => {
        chatHistories.update(h => {
          const newMap = new Map(h);
          newMap.set(conversationId, []);
          return newMap;
        });
        onClearStateForConversation(conversationId);
      };

      if (onConversationReset) {
        // Parent decides whether to clear (shows confirm dialog)
        onConversationReset(conversationId, doClear);
      } else {
        doClear();
      }
    }
  });
</script>

<!-- No markup — logic-only panel -->
