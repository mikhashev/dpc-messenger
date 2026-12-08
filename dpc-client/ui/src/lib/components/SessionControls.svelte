<!-- SessionControls.svelte - Extracted session management controls -->
<!-- Displays token counter, new session button, end session button, and markdown toggle -->

<script lang="ts">
  import type { Snippet } from 'svelte';
  import { nonDialogTokens, hasComponentBreakdown, nonDialogLabel } from '$lib/utils/nonDialogTokens';
  import { loadedCountText } from '$lib/utils/historyPaging';
  import { logAction } from '$lib/utils/actionLog';

  // Props (Svelte 5 runes mode)
  let {
    showForChatId,
    isAIChat,
    isPeerConnected,
    isTelegramChat = false,
    isP2PChat = false,
    leadingActions,
    tokenUsed = 0,
    tokenLimit = 0,
    windowUnknown = false,
    estimatedTokens = 0,
    showEstimation = false,
    historyTokens = 0,
    tokensAfterLastResponse = 0,
    tokensAfterLastResponseAt = null,
    contextAgent = '',
    contextAgents = null,
    contextBreakdown = null,
    messageCount = 0,
    liveMessageCount = null,
    enableMarkdown = $bindable(true),
    isExtracting = false,
    isSleeping = false,
    sleepCurrent = 0,
    sleepTotal = 0,
    sleepPhase = '',
    sleepAgents = new Map(),
    onNewSession,
    onEndSession,
    onCancelExtraction,
    onToggleSleep,
    onGroupSleep
  }: {
    showForChatId: string;
    isAIChat: boolean;
    isPeerConnected: boolean;
    isTelegramChat?: boolean;
    /** A chat with another person's node (the chat id is that node's id). */
    isP2PChat?: boolean;
    /** Controls the page owns (Block, Auto Transcribe) drawn first in the same
     *  row as the buttons, so a person-to-person header is one row, not two. */
    leadingActions?: Snippet;
    tokenUsed?: number;
    tokenLimit?: number;
    windowUnknown?: boolean;
    estimatedTokens?: number;
    showEstimation?: boolean;
    historyTokens?: number;
    tokensAfterLastResponse?: number;
    tokensAfterLastResponseAt?: string | null;
    contextAgent?: string;
    contextAgents?: Array<{name: string, tokens: number, limit: number, percent: number}> | null;
    contextBreakdown?: Array<{name: string, tokens: number}> | null;
    messageCount?: number;
    liveMessageCount?: number | null;
    enableMarkdown?: boolean;
    isExtracting?: boolean;
    isSleeping?: boolean;
    sleepCurrent?: number;
    sleepTotal?: number;
    sleepPhase?: string;
    sleepAgents?: Map<string, { agent_id: string; agent_name?: string; status: string; current: number; total: number; phase: string }>;
    onNewSession: (chatId: string) => void;
    onEndSession: (chatId: string) => void;
    /** Pressed while extracting: cancel_knowledge_extraction, before the vote starts. */
    onCancelExtraction?: (chatId: string) => void;
    onToggleSleep?: () => void;
    onGroupSleep?: () => void;
  } = $props();

  // Computed properties
  // Use default limit of 16,384 tokens if not yet set (before first message)
  const DEFAULT_TOKEN_LIMIT = 16384;
  let effectiveLimit = $derived(tokenLimit > 0 ? tokenLimit : DEFAULT_TOKEN_LIMIT);
  // Said in words: the default above is for a new chat, not for an alias nobody can measure.
  let limitText = $derived(windowUnknown ? 'window not known' : effectiveLimit.toLocaleString());

  let totalTokens = $derived(
    tokenUsed + (showEstimation ? estimatedTokens : 0)
  );

  let tokenUsagePercent = $derived(
    effectiveLimit > 0 ? (totalTokens / effectiveLimit) : 0
  );

  // Three-metric display (shown when tokensAfterLastResponse is available from backend)
  let showThreeMetrics = $derived(tokensAfterLastResponse > 0);
  // historyTokens is a rough chars÷4 estimate; tokensAfterLastResponse is the actual total from the LLM
  // API. Clamp so the estimate never exceeds the measured total (prevents negative staticMemory).
  let effectiveHistoryTokens = $derived(
    showThreeMetrics ? Math.min(historyTokens, tokensAfterLastResponse) : historyTokens
  );
  // A remainder, not a measurement — `nonDialogTokens.ts` carries what that costs
  // and the zero-floor bias the screen cannot show.
  let staticMemory = $derived(showThreeMetrics ? nonDialogTokens(tokensAfterLastResponse, historyTokens) : 0);
  let dialogAvailable = $derived(showThreeMetrics ? effectiveLimit - staticMemory : effectiveLimit);
  let dialogPercent = $derived(dialogAvailable > 0 ? effectiveHistoryTokens / dialogAvailable : 0);
  let totalContextPercent = $derived(effectiveLimit > 0 ? tokensAfterLastResponse / effectiveLimit : 0);

  let dialogWithInput = $derived(showThreeMetrics && showEstimation && estimatedTokens > 0
    ? effectiveHistoryTokens + estimatedTokens
    : effectiveHistoryTokens);
  let totalWithInput = $derived(showThreeMetrics && showEstimation && estimatedTokens > 0
    ? tokensAfterLastResponse + estimatedTokens
    : tokensAfterLastResponse);
  let dialogPercentWithInput = $derived(dialogAvailable > 0 ? dialogWithInput / dialogAvailable : 0);
  let totalContextPercentWithInput = $derived(effectiveLimit > 0 ? totalWithInput / effectiveLimit : 0);

  let showWarning = $derived(
    !windowUnknown && (showThreeMetrics ? totalContextPercentWithInput >= 0.8 : tokenUsagePercent >= 0.8)
  );

  // End session is disabled only for P2P chats when peer is offline
  // AI chats and Telegram chats can always end session (no peer voting required)
  let endSessionDisabled = $derived(
    !isPeerConnected && !isAIChat && !isTelegramChat
  );

  let endSessionTitle = $derived(
    endSessionDisabled
      ? "Peer must be online to extract knowledge (requires voting)"
      : "Extract reusable knowledge from current conversation"
  );

  // While extracting, the same button cancels; an offline peer blocks starting
  // an extraction (it needs a vote), not stopping one.
  let endSessionButtonDisabled = $derived(endSessionDisabled && !isExtracting);

  let staticTitle = $derived(
    hasComponentBreakdown(contextBreakdown)
      ? contextBreakdown.map((c: {name: string, tokens: number}) => `${c.name}: ~${c.tokens.toLocaleString()}`).join('\n')
      // Without a breakdown there is nothing to name, and the old text named
      // three things — system prompt, contexts, tool schemas — that a chat
      // without an agent does not have. What the number actually is, instead:
      : "Everything in the prompt that is not the dialogue.\nNot a measurement: the API's count of the whole prompt minus a 4-chars-per-token estimate of the dialogue, floored at zero — so in a small chat it is mostly the estimate's error, and 0 means the estimate came out larger than the measurement."
  );

  // The flag is one global choice (the page keeps it in localStorage) and the
  // message list renders by it in every chat; a person-to-person chat needs the
  // switch as much as an AI or group chat does.
  let showMarkdownToggle = $derived(
    isAIChat || showForChatId?.startsWith('group-') || isP2PChat
  );

  let agentsTooltip = $derived(
    contextAgents && contextAgents.length > 0
      ? contextAgents.map((a) => `${a.name}: ${a.tokens.toLocaleString()} / ${a.limit.toLocaleString()} (${a.percent}%)`).join('\n')
      : ""
  );
</script>

{#if isAIChat || showForChatId.startsWith('group-')}
  <div class="token-counter" class:token-counter--detailed={showThreeMetrics}>
    {#if showThreeMetrics}
      <div class="token-row">
        <span class="token-label">Dialog</span>
        <span class="token-value">{historyTokens.toLocaleString()}{#if showEstimation && estimatedTokens > 0} + ~{estimatedTokens.toLocaleString()}{/if}{#if !windowUnknown} / {dialogAvailable.toLocaleString()}{/if}</span>
        <span class="token-percentage" class:warning={!windowUnknown && dialogPercentWithInput >= 0.8}>{#if !windowUnknown}({Math.round(dialogPercentWithInput * 100)}%){/if}</span>
      </div>
      <div class="token-row" title={agentsTooltip}>
        <span class="token-label">Total</span>
        <span class="token-value">{tokensAfterLastResponse.toLocaleString()}{#if showEstimation && estimatedTokens > 0} + ~{estimatedTokens.toLocaleString()}{/if} / {limitText}{#if contextAgent} — {contextAgent}{/if}</span>
        <span class="token-percentage" class:warning={!windowUnknown && totalContextPercentWithInput >= 0.8}>{#if !windowUnknown}({Math.round(totalContextPercentWithInput * 100)}%){/if}</span>
      </div>
      <div class="token-row token-row--muted" title={staticTitle}>
        <span class="token-label">{nonDialogLabel(contextAgent, contextBreakdown)}</span>
        <span class="token-value">≈{staticMemory.toLocaleString()}</span>
        <span class="token-percentage"></span>
      </div>
      <!-- Loaded messages on screen vs. total live history since last reset (archive excluded; older pages load on scroll-up via historyPaging.ts). -->
      <div
        class="token-row token-row--muted"
        title="Messages loaded on screen out of the chat's live history since the last reset (excluding archived sessions). Scroll up to load older pages."
      >
        <span class="token-label">Loaded</span>
        <span class="token-value">{loadedCountText(messageCount, liveMessageCount)}</span>
        <span class="token-percentage"></span>
      </div>
    {:else}
      <span
        class="token-value"
        title={showEstimation && estimatedTokens > 0
          ? "Estimate includes current input (4 chars ≈ 1 token, excludes contexts)"
          : ""}
      >
        {#if windowUnknown}
          {tokenUsed.toLocaleString()} tokens · window not known
        {:else if showEstimation && estimatedTokens > 0}
          {tokenUsed.toLocaleString()} + ~{estimatedTokens.toLocaleString()} / {effectiveLimit.toLocaleString()} tokens
        {:else}
          {tokenUsed.toLocaleString()} / {effectiveLimit.toLocaleString()} tokens
        {/if}
      </span>
      {#if !windowUnknown}
        <span class="token-percentage" class:warning={showWarning}>
          ({Math.round(tokenUsagePercent * 100)}%)
        </span>
      {/if}
    {/if}
    {#if showWarning}
      <span class="warning-label">
        ⚠️ Approaching limit
      </span>
    {/if}
  </div>
{/if}

<div class="chat-actions">
  {@render leadingActions?.()}
  <button class="btn-new-chat" onclick={(e) => { logAction('start_session', showForChatId, e); onNewSession(showForChatId); }} title="Start fresh conversation (current history archived)">
    New Session
  </button>
  <button
    class="btn-end-session"
    class:extracting={isExtracting}
    onclick={(e) => {
      logAction(isExtracting ? 'cancel_extraction' : 'end_session', showForChatId, e);
      isExtracting ? onCancelExtraction?.(showForChatId) : onEndSession(showForChatId);
    }}
    disabled={endSessionButtonDisabled}
    title={isExtracting ? "Stop the extraction before the vote starts" : endSessionTitle}
  >
    {#if isExtracting}
      Cancel
    {:else}
      Extract Knowledge
    {/if}
  </button>
  {#if showMarkdownToggle}
    <button
      class="btn-markdown-toggle"
      class:active={enableMarkdown}
      onclick={(e) => { enableMarkdown = !enableMarkdown; logAction('toggle_markdown', enableMarkdown ? 'enabled' : 'disabled', e); }}
      title={enableMarkdown ? 'Disable markdown rendering in chat messages' : 'Enable markdown rendering in chat messages'}
    >
      {enableMarkdown ? 'Markdown' : 'Text'}
    </button>
  {/if}
  {#if showForChatId?.startsWith('agent_') && onToggleSleep}
    <button
      class="btn-sleep-toggle"
      class:active={isSleeping}
      onclick={() => onToggleSleep?.()}
      disabled={messageCount > 0 && !isSleeping}
      title={isSleeping ? 'Wake up agent' : messageCount > 0 ? 'End session first' : 'Analyze past sessions, prepare morning brief'}
    >
      {#if isSleeping && sleepTotal > 0}
        ☀️ {sleepCurrent}/{sleepTotal} {sleepPhase === 'synthesizing' ? 'Synthesis' : 'Wakeup'}
      {:else if isSleeping}
        ☀️ Wakeup
      {:else}
        🌙 Sleep
      {/if}
    </button>
  {:else if showForChatId?.startsWith('group-') && onGroupSleep}
    {#if sleepAgents.size > 0}
      <span class="btn-sleep-toggle active" title="Agents are consolidating session data">
        {#each [...sleepAgents.values()] as sa}
          <span class="sleep-agent-entry">☀️ {sa.agent_name || sa.agent_id}: {sa.total > 0 ? `${sa.current}/${sa.total}` : ''} {sa.phase === 'synthesizing' ? 'Synthesis' : sa.phase === 'queued' ? 'Queued' : 'Wakeup'}</span>
        {/each}
      </span>
    {:else}
      <button
        class="btn-sleep-toggle"
        onclick={() => onGroupSleep?.()}
        title="Re-run sleep for all agents in this group. Old morning briefs in the chat will be removed and replaced with fresh ones."
      >
        🌙 Sleep
      </button>
    {/if}
  {/if}
</div>

<style>
  .token-counter {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    font-size: 0.85rem;
    padding: 0.4rem 0.8rem;
    background: #f8f9fa;
    border-radius: 6px;
    border: 1px solid #e0e0e0;
  }

  .token-counter--detailed {
    flex-direction: column;
    align-items: stretch;
    gap: 0.2rem;
  }

  .token-row {
    display: flex;
    align-items: center;
    gap: 0.4rem;
  }

  .token-label {
    font-family: 'Courier New', monospace;
    color: #888;
    font-size: 0.75rem;
    font-weight: 500;
    min-width: 3.2rem;
    text-transform: uppercase;
    letter-spacing: 0.03em;
  }

  .token-row--muted .token-value {
    color: #aaa;
  }

  .token-row--muted .token-label {
    color: #bbb;
  }

  .token-value {
    font-family: 'Courier New', monospace;
    color: #333;
    font-weight: 600;
  }

  .token-percentage {
    color: #4CAF50;
    font-weight: 500;
  }

  .token-percentage.warning {
    color: #ff9800;
    font-weight: 600;
  }

  .warning-label {
    color: #ff9800;
    font-weight: 600;
    font-size: 0.8rem;
    animation: pulse 2s ease-in-out infinite;
  }

  @keyframes pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.6; }
  }

  .chat-actions {
    display: flex;
    flex-wrap: wrap;  /* Wrap buttons naturally when they don't fit */
    gap: 0.75rem;
    align-items: center;
    justify-content: flex-end;  /* Keep buttons right-aligned */
    flex: 0 1 auto;  /* Don't grow, but allow shrinking */
    min-width: 0;  /* Allow shrinking below content size */
  }

  .btn-new-chat {
    padding: 0.6rem 1rem;
    background: #6c757d;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
    white-space: nowrap;
    box-shadow: 0 2px 8px rgba(108, 117, 125, 0.3);
  }

  .btn-new-chat:hover {
    background: #5a6268;
    transform: translateY(-2px);
    box-shadow: 0 4px 12px rgba(108, 117, 125, 0.4);
  }

  .btn-new-chat:active {
    transform: translateY(0);
    box-shadow: 0 1px 4px rgba(108, 117, 125, 0.2);
  }

  .btn-end-session {
    padding: 0.6rem 1rem;
    background: #28a745;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
    white-space: nowrap;
    box-shadow: 0 2px 8px rgba(40, 167, 69, 0.3);
  }

  .btn-end-session:hover {
    background: #20c997;
    transform: translateY(-2px);
    box-shadow: 0 4px 12px rgba(40, 167, 69, 0.4);
  }

  .btn-end-session:active {
    transform: translateY(0);
    box-shadow: 0 1px 4px rgba(40, 167, 69, 0.2);
  }

  .btn-end-session:disabled {
    background: #6c757d;
    cursor: not-allowed;
    opacity: 0.6;
    transform: none;
    box-shadow: 0 2px 4px rgba(108, 117, 125, 0.2);
  }

  .btn-end-session.extracting {
    background: #f0ad4e;
    animation: pulse 1.5s ease-in-out infinite;
  }

  @keyframes pulse {
    0%, 100% { opacity: 0.7; }
    50% { opacity: 1; }
  }

  .btn-markdown-toggle {
    padding: 0.6rem 1rem;
    background: #6c757d;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
    white-space: nowrap;
    opacity: 0.7;
    box-shadow: 0 2px 8px rgba(108, 117, 125, 0.3);
  }

  .btn-markdown-toggle.active {
    background: #17a2b8;
    opacity: 1;
    box-shadow: 0 2px 8px rgba(23, 162, 184, 0.3);
  }

  .btn-markdown-toggle:hover {
    background: #5a6268;
    transform: translateY(-2px);
    box-shadow: 0 4px 12px rgba(108, 117, 125, 0.4);
    opacity: 1;
  }

  .btn-markdown-toggle.active:hover {
    background: #138496;
    box-shadow: 0 4px 12px rgba(23, 162, 184, 0.4);
  }

  .btn-markdown-toggle:active {
    transform: translateY(0);
    box-shadow: 0 1px 4px rgba(108, 117, 125, 0.2);
  }

  .btn-sleep-toggle {
    padding: 0.6rem 1rem;
    background: #6c5ce7;
    color: white;
    border: none;
    border-radius: 6px;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
    white-space: nowrap;
    box-shadow: 0 2px 8px rgba(108, 92, 231, 0.3);
  }

  .btn-sleep-toggle.active {
    background: #fdcb6e;
    color: #2d3436;
    box-shadow: 0 2px 8px rgba(253, 203, 110, 0.4);
  }

  .btn-sleep-toggle:hover:not(:disabled) {
    transform: translateY(-2px);
    box-shadow: 0 4px 12px rgba(108, 92, 231, 0.4);
  }

  .btn-sleep-toggle:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .sleep-agent-entry {
    display: block;
    font-size: 0.75rem;
    white-space: nowrap;
  }
</style>
