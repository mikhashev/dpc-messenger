<!-- src/lib/panels/KnowledgeEventsPanel.svelte -->
<!-- Knowledge/context lifecycle events: commit proposals, results, token warnings, context hash updates -->
<!-- Logic-only panel — no markup, no styles. -->

<script lang="ts">
  import {
    knowledgeCommitProposal,
    knowledgeCommitResult,
    tokenWarning,
    extractionFailure,
    extractionCancelled,
    extractionFallback,
    contextUpdated,
    peerContextUpdated,
    tokenUsageUpdated,
  } from '$lib/coreService';
  import { showNotificationIfBackground } from '$lib/notificationService';
  import { formatExtractionFallbackMessage } from '$lib/utils/extractionFallbackMessage';

  // ---------------------------------------------------------------------------
  // Props
  // ---------------------------------------------------------------------------
  let {
    onOpenCommitDialog,
    onUpdateTokenUsage,
    onShowTokenWarning,
    onShowExtractionFailure,
    onExtractionCancelled,
    onShowExtractionFallback,
    onShowCommitResult,
    onUpdateContextHash,
    onUpdatePeerContextHash,
  }: {
    onOpenCommitDialog: (conversationId: string | null) => void;
    onUpdateTokenUsage: (conversationId: string, usage: { used: number; limit: number; windowUnknown?: boolean; historyTokens?: number; tokensAfterLastResponse?: number; tokensAfterLastResponseAt?: string | null; contextAgent?: string; contextAgents?: Array<{name: string, tokens: number, limit: number, percent: number}> | null }) => void;
    onShowTokenWarning: (message: string) => void;
    onShowExtractionFailure: (message: string, conversationId: string | null) => void;
    onExtractionCancelled: (conversationId: string | null) => void;
    onShowExtractionFallback: (message: string, conversationId: string | null) => void;
    onShowCommitResult: (message: string, type: 'info' | 'error' | 'warning', result: any) => void;
    onUpdateContextHash: (hash: string) => void;
    onUpdatePeerContextHash: (nodeId: string, hash: string) => void;
  } = $props();

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // Open commit dialog when proposal received
  $effect(() => {
    if ($knowledgeCommitProposal) {
      onOpenCommitDialog($knowledgeCommitProposal.conversation_id ?? null);

      (async () => {
        const notified = await showNotificationIfBackground({
          title: 'Vote Requested',
          body: $knowledgeCommitProposal.topic || 'Knowledge commit proposal'
        });
        console.log(`[Notifications] Knowledge proposal notification: ${notified ? 'system' : 'skip'}`);
      })();
    }
  });

  // Handle token warnings (Phase 2)
  $effect(() => {
    if ($tokenWarning) {
      const { conversation_id, tokens_used, token_limit, usage_percent,
              history_tokens, tokens_after_last_response, tokens_after_last_response_at } = $tokenWarning;

      onUpdateTokenUsage(conversation_id, {
        used: tokens_used,
        limit: token_limit,
        historyTokens: history_tokens ?? 0,
        tokensAfterLastResponse: tokens_after_last_response ?? 0,
        tokensAfterLastResponseAt: tokens_after_last_response_at ?? null,
      });

      onShowTokenWarning(
        `Context window ${Math.round(usage_percent * 100)}% full. Consider ending session to save knowledge.`
      );
    }
  });

  // Handle token usage updates (group chat counter)
  $effect(() => {
    const payload = $tokenUsageUpdated;
    if (payload) {
      tokenUsageUpdated.set(null);
      const { conversation_id, tokens_used, token_limit, history_tokens, tokens_after_last_response, tokens_after_last_response_at, context_agent, context_agents } = payload;
      onUpdateTokenUsage(conversation_id, {
        used: tokens_used,
        limit: token_limit,
        windowUnknown: token_limit === 0,
        historyTokens: history_tokens ?? 0,
        tokensAfterLastResponse: tokens_after_last_response ?? 0,
        tokensAfterLastResponseAt: tokens_after_last_response_at ?? null,
        contextAgent: context_agent ?? '',
        contextAgents: context_agents ?? null,
      });
    }
  });

  // Handle knowledge extraction failures (Phase 4)
  $effect(() => {
    if ($extractionFailure) {
      const { conversation_id, reason, message } = $extractionFailure;
      // The backend writes a sentence for a person; `reason` is the machine's
      // half of it and says nothing about what to do next.
      onShowExtractionFailure(
        message || `Knowledge extraction failed for ${conversation_id}: ${reason}`,
        conversation_id ?? null
      );
    }
  });

  // An extraction cancelled before the vote: the button goes back to Extract
  // Knowledge, with no failure dialog and no vote dialog touched.
  $effect(() => {
    const cancelled = $extractionCancelled;
    if (cancelled) {
      extractionCancelled.set(null);
      onExtractionCancelled(cancelled.conversation_id ?? null);
    }
  });

  // Handle knowledge extraction fallback: a peer refused an inference
  // request and extraction retried on the cold local alias instead. The
  // retry succeeded, so this is not a failure toast, but the refusal must
  // still reach the UI (THE-COLD-FALLBACK-HIDES-A-D2-REFUSAL).
  $effect(() => {
    if ($extractionFallback) {
      onShowExtractionFallback(
        formatExtractionFallbackMessage($extractionFallback),
        $extractionFallback.conversation_id ?? null
      );
    }
  });

  // Handle knowledge commit voting results
  $effect(() => {
    if ($knowledgeCommitResult) {
      const { status, topic, vote_tally, withdrawn } = $knowledgeCommitResult;

      let message: string;
      let type: 'info' | 'error' | 'warning';
      if (status === "approved") {
        message = `✅ Knowledge commit approved: ${topic} (${vote_tally.approve}/${vote_tally.total} votes) - Click for details`;
        type = "info";
      } else if (status === "rejected") {
        message = `❌ Knowledge commit rejected: ${topic} (${vote_tally.reject} reject, ${vote_tally.request_changes} change requests) - Click for details`;
        type = "error";
      } else if (status === "revision_needed") {
        message = `📝 Changes requested for: ${topic} (${vote_tally.request_changes}/${vote_tally.total} requested changes) - Click for details`;
        type = "warning";
      } else if (withdrawn) {
        message = `↩️ Vote withdrawn by its author: ${topic} (${vote_tally.total} votes received) - Click for details`;
        type = "warning";
      } else {
        // timeout
        message = `⏱️ Voting timeout for: ${topic} (${vote_tally.total} votes received) - Click for details`;
        type = "warning";
      }

      onShowCommitResult(message, type, $knowledgeCommitResult);

      (async () => {
        const notified = await showNotificationIfBackground({
          title: 'Vote Complete',
          body: `${topic} - ${withdrawn ? 'withdrawn by its author' : status}`
        });
        console.log(`[Notifications] Knowledge commit result notification: ${notified ? 'system' : 'skip'}`);
      })();

      knowledgeCommitResult.set(null);
    }
  });

  // Handle personal context updates (Phase 7 — "Updated" status indicator).
  // Dedup on hash: acting on an unchanged hash feeds the upstream $state write
  // back into the reactive graph (see peer effect below — observed loop).
  let lastContextHash = '';
  $effect(() => {
    if ($contextUpdated) {
      const { context_hash } = $contextUpdated;
      if (context_hash && context_hash !== lastContextHash) {
        lastContextHash = context_hash;
        onUpdateContextHash(context_hash);
      }
    }
  });

  // Handle peer context updates (Phase 7 — "Updated" status indicators).
  // Dedup is load-bearing: onUpdatePeerContextHash reassigns a new Map upstream,
  // which without this guard spun the effect ~3000x/s on a single update.
  const lastPeerContextHash = new Map<string, string>();
  $effect(() => {
    if ($peerContextUpdated) {
      const { node_id, context_hash } = $peerContextUpdated;
      if (node_id && context_hash && lastPeerContextHash.get(node_id) !== context_hash) {
        lastPeerContextHash.set(node_id, context_hash);
        onUpdatePeerContextHash(node_id, context_hash);
      }
    }
  });
</script>

<!-- No markup — logic-only panel -->
