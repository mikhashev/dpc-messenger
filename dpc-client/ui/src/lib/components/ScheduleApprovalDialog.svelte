<!-- ScheduleApprovalDialog.svelte -->
<!-- An agent asks to queue a deferred wake-up. The person decides BEFORE it -->
<!-- is queued, so what is planned and for when is visible in advance. -->
<!-- A music_job is a request to use the GPU now, not a plan: the card shows -->
<!-- the request and asks Approve or Refuse (utils/scheduleApprovalText.ts). -->
<script lang="ts">
  import { pendingScheduleApprovals, respondToScheduleRequest } from '$lib/services/scheduleApproval';
  import { approvalView } from '$lib/utils/scheduleApprovalText';
  import { logAction } from '$lib/utils/actionLog';

  // Only the oldest is shown: two of these stacked is a decision no one reads.
  $: request = $pendingScheduleApprovals[0] ?? null;
  $: queued = $pendingScheduleApprovals.length;
  $: view = request ? approvalView(request) : null;
</script>

{#if request && view}
  <div class="schedule-approval" role="dialog" aria-label={view.ariaLabel}>
    <div class="head">
      <strong>{request.agent_name}</strong> {view.headText}
      {#if request.conversation_title || request.conversation_id}<span class="origin"
        >in {request.conversation_title || request.conversation_id}</span
      >{/if}
      {#if queued > 1}<span class="more">+{queued - 1} more</span>{/if}
    </div>

    <dl>
      {#each view.rows as row}
        <dt>{row.label}</dt>
        <dd class:about={row.long}>{row.value}</dd>
      {/each}
    </dl>

    <div class="actions">
      <button class="allow" on:click={(e) => { logAction('approve', request.request_id, e); respondToScheduleRequest(request.request_id, true); }}>
        {view.approveLabel}
      </button>
      <button class="deny" on:click={(e) => { logAction('reject', request.request_id, e); respondToScheduleRequest(request.request_id, false); }}>
        {view.refuseLabel}
      </button>
    </div>
  </div>
{/if}

<style>
  .schedule-approval {
    /* Same corner and offset as ShellApprovalDialog: bottom-right, lifted 80px.
       That lift is what clears the composer and the Windows watermark, which
       the OS paints above every window — no z-index reaches it. One approval
       card should not sit somewhere different from the other. */
    position: fixed;
    bottom: 80px;
    right: 20px;
    z-index: 1000;
    max-width: 420px;
    width: min(420px, calc(100vw - 40px));
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--bg-secondary, #1e1e2e);
    border: 1px solid var(--border-warning, #ffc107);
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
    color: var(--text-primary, #cdd6f4);
    font-size: 0.9em;
    /* Bottom-anchored like the shell card, so the card grows upward and
       anything past the ceiling leaves through the top of the window rather
       than being clipped. `.about` is already bounded; this bounds the rest —
       a long chat title in the head, a `when` an agent phrases at length. */
    max-height: calc(100vh - 100px);
    overflow-y: auto;
  }
  .head { margin-bottom: 0.6rem; }
  /* Which chat the request came from — the card named the agent and nothing
     else, and one agent works in several chats. */
  .origin {
    opacity: 0.7;
    font-size: 0.9em;
    margin-left: 0.35em;
  }

  .more {
    margin-left: 0.4rem;
    opacity: 0.7;
    font-size: 0.8rem;
  }
  dl {
    margin: 0 0 0.8rem;
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 0.25rem 0.6rem;
  }
  dt { opacity: 0.8; font-size: 0.8rem; }
  dd { margin: 0; word-break: break-word; }
  .about {
    max-height: 5.5rem;
    overflow-y: auto;
    word-break: break-word;
  }
  .actions { display: flex; gap: 0.5rem; }
  button {
    flex: 1;
    padding: 0.45rem 0.6rem;
    border-radius: 6px;
    border: 1px solid transparent;
    cursor: pointer;
    font-size: 0.85rem;
  }
  .allow { background: #2e7d32; color: #fff; }
  .deny { background: transparent; border-color: rgba(255, 255, 255, 0.25); color: inherit; }
</style>
