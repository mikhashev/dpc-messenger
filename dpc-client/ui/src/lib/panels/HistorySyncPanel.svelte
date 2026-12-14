<!-- src/lib/panels/HistorySyncPanel.svelte -->
<!-- Chat history restoration effects panel (Phase 3 Step 8) -->
<!-- Logic-only panel — no markup, no styles. -->
<!-- Manages: $historyRestored, $groupHistorySynced effects -->

<script lang="ts">
  import type { Writable } from 'svelte/store';
  import { get } from 'svelte/store';
  import { untrack } from 'svelte';
  import { consumeEvent } from '$lib/utils/consumeEvent';
  import { mapBackendMessage, foreignRecordName, dedupeMessagesById, formatDedupeDrop } from '$lib/utils/messageMapper';
  import { HISTORY_PAGE_LIMIT, readerIsAtBottom, recordPageReload, storedMessageCount } from '$lib/utils/historyPaging';
  import {
    historyRestored,
    groupHistorySynced,
    groupAccessDenied,
    sendCommand,
  } from '$lib/coreService';

  // ---------------------------------------------------------------------------
  // Props
  // ---------------------------------------------------------------------------
  let {
    activeChatId,
    chatHistories,
    chatWindow,
    processedMessageIds,
    getPeerDisplayName,
    onAgentToast,
    selfNodeId = "",
  }: {
    activeChatId: string;
    chatHistories: Writable<Map<string, any[]>>;
    chatWindow: HTMLElement | null;
    processedMessageIds: Set<string>;
    getPeerDisplayName: (id: string) => string;
    onAgentToast: (message: string, type: 'info' | 'warning' | 'error') => void;
    selfNodeId?: string;
  } = $props();

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // A peer says we are not in a group our roster still lists. Removal is never
  // announced to the node being removed, so this refusal is how a person finds
  // out — and the handler that raises it deliberately erases nothing, so saying
  // it is the whole of the user-facing half. Without this the backend stopped
  // asking and nobody was told, which is the shape we keep catching: built,
  // wired to a store, and never read.
  $effect(() => {
    const denial = $groupAccessDenied;
    if (!denial?.group_id) return;
    const name = denial.group_name || denial.group_id;
    onAgentToast(
      `⚠ You are no longer a member of "${name}" — its history is no longer shared with this node`,
      'warning',
    );
  });

  // Handle chat history restored from backend (v0.11.2)
  $effect(() => {
    if ($historyRestored) {
      console.log(`Restoring ${$historyRestored.message_count} messages to chat with ${$historyRestored.conversation_id}`);
      const wasAtBottom = readerIsAtBottom(chatWindow);

      chatHistories.update(map => {
        const newMap = new Map(map);
        const conversationId = $historyRestored.conversation_id;
        const incoming = $historyRestored.messages;
        // The id must be the record's own, or the backfill that follows
        // matches nothing and draws every message a second time. The wire
        // spells it `id` and the backend `message_id`; mapBackendMessage reads
        // both, and carries the sender identity with it. msg_index stays 0
        // until the backfill supplies it — the export omits it deliberately.
        let previousTimestamp: number | undefined;
        const restoredMessages = incoming.map((msg: any, index: number) => {
          const isAgent = msg.sender_type === 'agent' || msg.is_agent || false;
          const isLocalHuman = !isAgent && (msg.sender_node_id
            ? msg.sender_node_id === selfNodeId
            : msg.role === 'user');
          const mapped = mapBackendMessage(msg, {
            fallbackSender: isLocalHuman ? 'user' : (msg.sender_node_id || conversationId),
            fallbackSenderName: isLocalHuman
              ? (msg.sender_name || 'You')
              : foreignRecordName(msg.sender_name, getPeerDisplayName(msg.sender_node_id || conversationId)),
            index,
            totalCount: incoming.length,
            previousTimestamp,
          });
          previousTimestamp = mapped.timestamp;
          return mapped;
        });

        // The backend batch is not trusted to be clean: a repeated id reaches
        // the {#each ... (msg.id)} keyed block and Svelte 5 throws
        // each_key_duplicate in production, with no boundary around this
        // panel to catch it.
        const { kept: dedupedRestoredMessages, droppedCount: restoredDropped, conflictCount: restoredConflicts } =
          dedupeMessagesById(restoredMessages);
        if (restoredDropped > 0) {
          console.warn(`[HistorySync] Dropped ${formatDedupeDrop(restoredDropped, restoredConflicts)} in restored history for ${conversationId}`);
        }

        dedupedRestoredMessages.forEach((m: any) => {
          if (m.id && !m.id.startsWith('msg-')) processedMessageIds.add(m.id);
        });

        // Anything on screen the restore does not carry arrived while it was
        // in flight; replacing outright would drop it.
        const restoredIds = new Set(dedupedRestoredMessages.map((m: any) => m.id).filter(Boolean));
        const frontendOnly = (map.get(conversationId) || [])
          .filter((m: any) => m.id && !restoredIds.has(m.id));
        newMap.set(conversationId, [...dedupedRestoredMessages, ...frontendOnly]
          .sort((a: any, b: any) => a.timestamp - b.timestamp));
        return newMap;
      });

      if (wasAtBottom) {
        setTimeout(() => {
          if (chatWindow) chatWindow.scrollTop = chatWindow.scrollHeight;
        }, 100);
      }

      onAgentToast(`✓ Chat history restored: ${$historyRestored.message_count} messages`, 'info');
    }
  });

  // Handle group history synced via P2P (v0.20.0)
  $effect(() => {
    if ($groupHistorySynced && $groupHistorySynced.group_id) {
      // Copy the event out and clear the store: left set, the stale payload
      // was handled again on every re-run of this effect.
      const synced = consumeEvent(groupHistorySynced);
      if (!synced) return;
      const syncedGroupId = synced.group_id;
      const messageCount = synced.message_count || 0;
      console.log(`[GroupHistorySync] Group ${syncedGroupId} synced with ${messageCount} messages`);

      // The event says this group's stored history changed; the backend holds the
      // truth, so reload it whether or not the group is on screen. Gating on the
      // active chat left a merged message invisible until a restart, and
      // message_count is the *peer's* count, so comparing it with ours skipped
      // reloads whenever the peer held fewer messages than we did.
      // untrack: a chat switch must not re-run this effect.
      const isActive = untrack(() => activeChatId) === syncedGroupId;

      console.log(`[GroupHistorySync] Reloading history for group ${syncedGroupId}`);

      (async () => {
        try {
          // The newest page; messages already on screen and not in it are kept below.
          const response = await sendCommand('get_conversation_history', { conversation_id: syncedGroupId, limit: HISTORY_PAGE_LIMIT });
          if (response.status === 'success' && response.messages?.length > 0) {
            console.log(`[GroupHistorySync] Loaded ${response.messages.length} messages from backend`);
            const wasAtBottom = readerIsAtBottom(chatWindow);

            chatHistories.update(map => {
              const newMap = new Map(map);
              // Carried forward so a record stored without a timestamp keeps
              // its place instead of being dated from the clock and sorting to
              // the end — which it did again on every reload.
              let previousTimestamp: number | undefined;
              const syncedMessages = response.messages.map((msg: any, index: number) => {
                const isAgent = msg.sender_type === 'agent' || msg.is_agent || false;
                const isLocalHuman = !isAgent && (!msg.sender_node_id || msg.sender_node_id === selfNodeId);
                const mapped = mapBackendMessage(msg, {
                  fallbackSender: isLocalHuman ? 'user' : (msg.sender_node_id || msg.node_id || syncedGroupId),
                  fallbackSenderName: isLocalHuman ? 'You' : foreignRecordName(msg.sender_name, getPeerDisplayName(msg.sender_node_id || syncedGroupId)),
                  index,
                  totalCount: response.messages.length,
                  previousTimestamp,
                });
                previousTimestamp = mapped.timestamp;
                mapped.id = msg.message_id || msg.id || `synced-${index}-${Date.now()}`;
                return mapped;
              });

              // Same guard as the 1:1 restore path: a repeated id in the batch
              // would otherwise reach the keyed {#each} and crash the panel.
              const { kept: dedupedSyncedMessages, droppedCount: syncedDropped, conflictCount: syncedConflicts } =
                dedupeMessagesById(syncedMessages);
              if (syncedDropped > 0) {
                console.warn(`[GroupHistorySync] Dropped ${formatDedupeDrop(syncedDropped, syncedConflicts)} in synced history for ${syncedGroupId}`);
              }

              dedupedSyncedMessages.forEach((m: any) => {
                if (m.id && !m.id.startsWith('synced-')) processedMessageIds.add(m.id);
              });

              const backendIds = new Set(dedupedSyncedMessages.map((m: any) => m.id).filter(Boolean));
              const existingMsgs = map.get(syncedGroupId) || [];
              const frontendOnly = existingMsgs.filter((m: any) => m.id && !backendIds.has(m.id));
              const merged = [...dedupedSyncedMessages, ...frontendOnly].sort((a: any, b: any) => a.timestamp - b.timestamp);
              newMap.set(syncedGroupId, merged);
              return newMap;
            });

            recordPageReload(syncedGroupId, response, storedMessageCount(get(chatHistories).get(syncedGroupId) || []));

            if (isActive) {
              onAgentToast(`✓ Group history synced: ${response.messages.length} messages`, 'info');

              if (wasAtBottom) {
                setTimeout(() => {
                  if (chatWindow) chatWindow.scrollTop = chatWindow.scrollHeight;
                }, 100);
              }
            }
          } else if (response?.status === 'success') {
            recordPageReload(syncedGroupId, response, storedMessageCount(get(chatHistories).get(syncedGroupId) || []));
          }
        } catch (err: any) {
          console.error('[GroupHistorySync] Error loading synced history:', err);
        }
      })();
    }
  });
</script>

<!-- No markup — logic-only panel -->
