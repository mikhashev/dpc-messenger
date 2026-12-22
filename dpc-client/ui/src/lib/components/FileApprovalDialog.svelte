<!-- FileApprovalDialog.svelte -->
<!-- Incoming files waiting for the person, as a floating card in the corner where the -->
<!-- shell and schedule cards appear, over any chat. One card per message: its files, -->
<!-- the ones the sender has yet to offer included, are one question. -->
<script lang="ts">
  import { answerFileOffers, sendCommand } from '$lib/coreService';
  import { alwaysAllowLabel, alwaysAllowLimits, offerQuestion, senderLabel } from '$lib/fileTransferPermission';
  import { closeFileOffer, dropFileOfferCard, openFileOffers } from '$lib/services/fileOffers';
  import { pendingScheduleApprovals } from '$lib/services/scheduleApproval';
  import { pendingShellApprovals } from '$lib/services/shellApproval';
  import { logAction } from '$lib/utils/actionLog';
  import { answerOf, fileOfferCards, timeLeftText, type FileOfferCard } from '$lib/utils/fileOfferCards';
  import { formatMegabytes } from '$lib/utils/pendingAttachment';

  let { nameOf, groupNameOf, onNotice }: {
    nameOf?: (nodeId: string) => string | undefined;
    groupNameOf?: (groupId: string) => string | undefined;
    onNotice?: (message: string, type: 'info' | 'warning' | 'error') => void;
  } = $props();

  // Core closes a lapsed offer itself; this only clears one whose event never came.
  const LAPSED_GRACE_MS = 5000;
  const CLOSED_WORDS: Record<string, string> = { no_answer: 'lapsed', accepted: 'accepted' };

  let cards = $derived(fileOfferCards($openFileOffers));
  // Only the oldest is shown: two of these stacked is a decision no one reads.
  let card = $derived(cards[0] ?? null);
  let cardKey = $derived(card?.key ?? '');
  let question = $derived(card ? offerQuestion(card.offer, nameOf) : null);
  let openRows = $derived(card ? card.rows.filter((r) => !r.closed) : []);
  let otherCardBeside = $derived($pendingShellApprovals.length > 0 || $pendingScheduleApprovals.length > 0);

  let unticked = $state<Set<string>>(new Set());
  let remember = $state(false);
  let rules = $state<any>(null);
  let now = $state(Date.now());

  let takenCount = $derived(openRows.filter((r) => !unticked.has(r.key)).length);
  let acceptLabel = $derived(
    openRows.length < 2 ? 'Accept' : takenCount === openRows.length ? 'Accept all' : `Accept ${takenCount} of ${openRows.length}`,
  );

  $effect(() => {
    void cardKey;
    unticked = new Set();
    remember = false;
  });

  // The rules "Always allow" copies its limits from; the box falls back to the default
  let asksPermission = $derived(!!question);
  $effect(() => {
    if (!asksPermission) return;
    void (async () => {
      try {
        const result = await sendCommand('get_firewall_rules', {});
        rules = result?.status === 'success' ? result.rules : null;
      } catch {
        rules = null;
      }
    })();
  });

  let anyOpen = $derived(cards.length > 0);
  $effect(() => {
    if (!anyOpen) return;
    now = Date.now();
    const timer = setInterval(() => {
      now = Date.now();
      for (const offer of $openFileOffers) {
        if (!offer.closed && offer.expires_at !== undefined && offer.expires_at + LAPSED_GRACE_MS < now) {
          closeFileOffer(offer.transfer_id, 'no_answer');
        }
      }
    }, 1000);
    return () => clearInterval(timer);
  });

  function toggle(key: string) {
    const next = new Set(unticked);
    if (!next.delete(key)) next.add(key);
    unticked = next;
  }

  async function answer(shown: FileOfferCard, refused: ReadonlySet<string>, withRemember: boolean, event: Event) {
    const taken = shown.rows.some((r) => !r.closed && !refused.has(r.key));
    logAction(taken ? 'approve' : 'reject', shown.offer.transfer_id, event);
    dropFileOfferCard(shown);
    try {
      const result = await answerFileOffers(answerOf(shown, refused), withRemember);
      if (!result || result.status !== 'success') throw new Error(result?.message || 'no answer from the backend');
      const lost = [...(result.gone ?? []), ...Object.keys(result.failed ?? {})].length;
      if (lost) onNotice?.(`${lost} of the files could not be answered: the offer had already ended.`, 'warning');
      if (result.remembered === false) {
        onNotice?.(`Accepted, but the sender was not remembered: ${result.remember_error ?? 'save failed'}`, 'warning');
      }
    } catch (error) {
      onNotice?.(`Could not answer the file offer: ${error instanceof Error ? error.message : error}`, 'error');
    }
  }

  const refuseAll = (shown: FileOfferCard) => new Set(shown.rows.map((r) => r.key));
</script>

{#if card}
  <div class="file-approval" class:beside={otherCardBeside} role="dialog" aria-label={question ? question.title : 'Incoming files'}>
    <div class="head">
      <strong>{question ? question.title : openRows.length > 1 ? 'Incoming files' : 'Incoming file'}</strong>
      {#if cards.length > 1}<span class="more">+{cards.length - 1} more</span>{/if}
    </div>
    <p class="from">
      From <strong>{senderLabel(card.offer)}</strong>
      {#if card.offer.group_id}in <strong>{groupNameOf?.(card.offer.group_id) || card.offer.group_id}</strong>{/if}
    </p>
    {#if question}<p class="detail">{question.detail}</p>{/if}
    {#if card.offer.text}<p class="words">{card.offer.text}</p>{/if}

    <ul class="files">
      {#each card.rows as row (row.key)}
        <li class:closed={!!row.closed}>
          <label>
            {#if card.rows.length > 1}
              <input type="checkbox" checked={!row.closed && !unticked.has(row.key)} disabled={!!row.closed} onchange={() => toggle(row.key)} />
            {/if}
            <span class="name">{row.filename}</span>
            <span class="size">{row.closed ? (CLOSED_WORDS[row.closed] ?? 'withdrawn') : formatMegabytes(row.sizeBytes)}</span>
          </label>
        </li>
      {/each}
    </ul>
    <p class="summary">
      {#if openRows.length > 1}{openRows.length} files, {formatMegabytes(card.totalBytes)} in all.{/if}
      {#if takenCount < openRows.length && takenCount > 0}Files left unticked are refused.{/if}
      {#if card.announcedCount}The message has {card.announcedCount} files; you are asked about the ones not listed here when they are offered.{/if}
      {#if card.expiresAt !== undefined}Lapses in {timeLeftText(card.expiresAt, now)}.{/if}
    </p>

    {#if question}
      <label class="remember">
        <input type="checkbox" bind:checked={remember} />
        <span>{alwaysAllowLabel(card.offer, alwaysAllowLimits(rules))}</span>
      </label>
    {/if}

    <div class="actions">
      <button class="allow" disabled={takenCount === 0} onclick={(e) => answer(card!, unticked, question ? remember : false, e)}>{acceptLabel}</button>
      <button class="deny" onclick={(e) => answer(card!, refuseAll(card!), false, e)}>{openRows.length > 1 ? 'Reject all' : 'Reject'}</button>
    </div>
  </div>
{/if}

<style>
  .file-approval {
    /* The corner, offset and surface of ScheduleApprovalDialog and ShellApprovalDialog. */
    position: fixed;
    bottom: 80px;
    right: 20px;
    z-index: 1000;
    width: min(420px, calc(100vw - 40px));
    max-height: calc(100vh - 100px);
    overflow-y: auto;
    box-sizing: border-box;
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--bg-secondary, #1e1e2e);
    border: 1px solid var(--border-warning, #ffc107);
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
    color: var(--text-primary, #cdd6f4);
    font-size: 0.9em;
  }
  /* A shell or schedule card is open in the same corner: stand beside it, not on it. */
  @media (min-width: 900px) {
    .file-approval.beside { right: 460px; }
  }
  .head { margin-bottom: 0.4rem; word-break: break-word; }
  .more { margin-left: 0.4rem; opacity: 0.7; font-size: 0.8rem; }
  p { margin: 0 0 0.5rem; word-break: break-word; }
  .detail, .summary { font-size: 0.85rem; opacity: 0.85; }
  .words { max-height: 5.5rem; overflow-y: auto; white-space: pre-wrap; }
  .files { list-style: none; margin: 0 0 0.5rem; padding: 0; max-height: 14rem; overflow-y: auto; }
  .files label { display: flex; align-items: baseline; gap: 0.5rem; padding: 0.15rem 0; }
  .files .name { flex: 1; word-break: break-all; }
  .files .size { flex-shrink: 0; opacity: 0.8; font-size: 0.8rem; }
  .files .closed { opacity: 0.5; }
  .remember { display: flex; align-items: flex-start; gap: 0.5rem; margin-bottom: 0.6rem; font-size: 0.8rem; }
  .actions { display: flex; gap: 0.5rem; }
  button {
    flex: 1;
    padding: 0.45rem 0.6rem;
    border-radius: 6px;
    border: 1px solid transparent;
    cursor: pointer;
    font-size: 0.85rem;
  }
  button:disabled { opacity: 0.5; cursor: default; }
  .allow { background: #2e7d32; color: #fff; }
  .deny { background: transparent; border-color: rgba(255, 255, 255, 0.25); color: inherit; }
</style>
