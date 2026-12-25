<!-- AgentMap.svelte — the Agent map: what each agent is doing and what it started. -->
<!--
  ADR-046 point 8. Rooted at the backend: one card per agent (its turn, the
  chats waiting for it, the processes it started), and the backend's own
  system branch (engines, the browser, probes, git helpers), collapsed by
  default. Processes have no push event, so the open map reads list_processes
  on open, every PROCESS_POLL_MS and on each agent_turn_updated; a closed or
  minimised map reads nothing, and restoring it reads at once. Every line is
  built in utils/agentMap.ts. Each live process row carries a Kill (kill_process), armed by a
  first press and done by a second; the backend ends the process through its owner.

  The Card block under the memory bars is the GPU card's queue (ADR-052): who holds it
  since when, and who waits, in order, with the lease's own estimate. It reads
  get_card_lease_status with each list_processes read, and the backend pushes
  card_lease_updated at every change (services/cardLease.ts); its lines are built in
  utils/cardLease.ts. Under the ComfyUI holder row (or on its own when ComfyUI does not hold the
  card) it lists DPC's ComfyUI jobs not yet handed to ComfyUI, each with a Cancel, and a Cancel
  all queued armed by a first press (cancel_comfyui_job).

  A window the viewer can drag by its header, resize by the corner handle and
  minimise to the header bar; its box and the minimised flag are remembered in
  localStorage (utils/windowGeometry.ts), and the map works without it.
-->

<script lang="ts">
  import { untrack } from 'svelte';
  import { sendCommand, groupChats, nodeStatus } from '$lib/coreService';
  import { agentTurns, agentsList } from '$lib/services/agents';
  import {
    cardLease,
    cardLeaseFreshAt,
    comfyuiJobs,
    comfyuiWaiting,
    onCardLeaseUpdated,
    onComfyUIWaiting,
  } from '$lib/services/cardLease';
  import {
    COMFYUI_HOLDER,
    cardLeaseView,
    comfyuiCancelRefusal,
    comfyuiWaitingLines,
    type CardHolderLine,
    type CardWaiterLine,
    type ComfyUIJobDetail,
    type ComfyUIWaitingLine,
  } from '$lib/utils/cardLease';
  import { logAction } from '$lib/utils/actionLog';
  import {
    PROCESS_POLL_MS,
    SYSTEM_OPEN_BY_DEFAULT,
    buildAgentMap,
    buttonSummary,
    killOutcome,
    pickSelected,
    plural,
    toggleExpanded,
    turnsKey,
    type MapProcessDetail,
    type ProcessListing,
  } from '$lib/utils/agentMap';
  import { copyText } from '$lib/utils/clipboard';
  import { freeCommitLine } from '$lib/utils/strataFields';
  import {
    memoryLimitInputText,
    memoryLimitView,
    memoryLimitWarning,
    MEMORY_LIMIT_MEASURES,
    parseMemoryLimitInput,
  } from '$lib/utils/shellMemoryLimit';
  import {
    HEADER_HEIGHT,
    clampRect,
    isClick,
    loadWindowState,
    moveRect,
    resizeRect,
    saveWindowState,
    type WindowRect,
  } from '$lib/utils/windowGeometry';

  let { open = $bindable(false) }: { open?: boolean } = $props();

  let listing = $state<ProcessListing | null>(null);
  let error = $state('');
  let now = $state(Date.now());
  let systemOpen = $state(SYSTEM_OPEN_BY_DEFAULT);
  let selectedId = $state<string | null>(null);
  let inFlight = false;

  // Expanded rows, by the entry's pid + start time (or the system item's key), so a
  // poll that rebuilds the rows leaves them open. Picking another agent closes them.
  let expanded = $state<Set<string>>(new Set());
  let copyNote = $state<{ key: string; text: string } | null>(null);

  function toggleRow(key: string) {
    expanded = toggleExpanded(expanded, key);
  }

  // A press that ends a text selection in the row is the selecting, not a toggle.
  function rowClick(key: string) {
    if (window.getSelection()?.toString()) return;
    toggleRow(key);
  }

  function rowKeydown(e: KeyboardEvent, key: string) {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    toggleRow(key);
  }

  function selectAgent(id: string) {
    if (id !== selected?.agent_id) expanded = new Set();
    copyNote = null;
    selectedId = id;
  }

  async function copyCommand(d: MapProcessDetail) {
    const ok = await copyText(d.command);
    copyNote = { key: d.key, text: ok ? 'Copied.' : 'Could not copy; select the text and copy it by hand.' };
  }

  // The full command of a live process, asked of the backend on request (it is read
  // from the OS and stored nowhere), by the entry's key. `text` stays after Hide, so
  // showing it again asks nothing; a refusal keeps no text and the next press asks again.
  type FullCommand = { text: string; shown: boolean; loading: boolean; refusal: string };
  let fullCommands = $state<Record<string, FullCommand>>({});

  async function toggleFullCommand(d: MapProcessDetail) {
    const held = fullCommands[d.key];
    if (held?.loading) return;
    if (held?.text) {
      fullCommands[d.key] = { ...held, shown: !held.shown, refusal: '' };
      return;
    }
    fullCommands[d.key] = { text: '', shown: false, loading: true, refusal: '' };
    try {
      const r: any = await sendCommand('get_process_command', { pid: d.pid, started_at: d.startedAt });
      if (r?.status === 'success' && typeof r.command === 'string') {
        fullCommands[d.key] = { text: r.command, shown: true, loading: false, refusal: '' };
      } else {
        const why = r?.message || (r === false ? 'Not connected to the backend.' : 'The backend gave no command.');
        fullCommands[d.key] = { text: '', shown: false, loading: false, refusal: why };
      }
    } catch (e: any) {
      fullCommands[d.key] = { text: '', shown: false, loading: false, refusal: e?.message || 'The request failed.' };
    }
  }

  async function copyFullCommand(d: MapProcessDetail) {
    const ok = await copyText(fullCommands[d.key]?.text ?? '');
    copyNote = { key: `${d.key}#full`, text: ok ? 'Copied.' : 'Could not copy; select the text and copy it by hand.' };
  }

  // The window: its box, whether it is only the header bar, and the gesture under the pointer.
  let rect = $state<WindowRect>({ x: 0, y: 0, width: 0, height: 0 });
  let minimised = $state(false);
  let gesture: { kind: 'move' | 'resize'; px: number; py: number; start: WindowRect } | null = null;
  let dragged = false;

  const viewport = () => ({ width: window.innerWidth, height: window.innerHeight });
  function storage(): Storage | null {
    try {
      return window.localStorage;
    } catch {
      return null;
    }
  }
  const remember = () => saveWindowState(storage(), { rect, minimised });

  // The card's queue: read with the map's own reads, then kept current by the pushed event. An older
  // backend has no such command, and the block then stays out. A read that fails leaves the block as
  // it was, and after CARD_STALE_AFTER_MS with no snapshot the block says it is stale.
  async function refreshCard() {
    try {
      const r: any = await sendCommand('get_card_lease_status', {});
      if (r?.status === 'success') onCardLeaseUpdated(r);
    } catch {
      /* the block keeps what it has */
    }
  }

  async function refresh() {
    untrack(refreshCard);
    if (inFlight) return;
    inFlight = true;
    try {
      const r: any = await sendCommand('list_processes', {});
      if (r?.status === 'success') {
        listing = {
          processes: r.processes ?? [],
          backend_pid: r.backend_pid ?? null,
          backend_start_time: r.backend_start_time ?? null,
          free_commit: r.free_commit ?? null,
          vram_free_mib: r.vram_free_mib ?? null,
          vram_total_mib: r.vram_total_mib ?? null,
          shell_memory_limit_mb: r.shell_memory_limit_mb ?? null,
          shell_memory_limit_source: r.shell_memory_limit_source ?? null,
        };
        error = '';
      } else if (r && typeof r === 'object') {
        error = r.message || 'list_processes failed';
      }
    } catch (e) {
      error = `list_processes failed: ${e}`;
    } finally {
      inFlight = false;
    }
  }

  // Each opening takes the remembered box, fitted to the viewport as it is now,
  // and opens expanded: a press on AGENTS MAP asks to see the map, not its bar.
  $effect(() => {
    if (!open) return;
    untrack(() => {
      const w = loadWindowState(storage(), viewport());
      rect = clampRect(w.rect, viewport(), false);
      minimised = false;
    });
  });

  // Reading: open and not minimised. Read now, then on the interval, with a clock
  // for the durations. Closed or minimised: nothing runs.
  let active = $derived(open && !minimised);
  $effect(() => {
    if (!active) return;
    untrack(refresh);
    now = Date.now();
    const poll = setInterval(refresh, PROCESS_POLL_MS);
    const tick = setInterval(() => (now = Date.now()), 1000);
    return () => {
      clearInterval(poll);
      clearInterval(tick);
    };
  });

  // A turn that starts, ends or changes is when a process is likely to appear or end.
  let key = $derived(turnsKey($agentTurns));
  let lastKey = '';
  $effect(() => {
    const k = key;
    if (!active) return;
    if (lastKey && k !== lastKey) untrack(refresh);
    lastKey = k;
  });

  let map = $derived(buildAgentMap({
    agents: ($agentsList ?? []) as any[],
    turns: $agentTurns,
    listing,
    names: { groups: $groupChats, peers: ($nodeStatus as any)?.peer_info ?? [] },
    nowMs: now,
    card: $cardLease,
  }));
  function resolveAgentName(id: string): string {
    return (($agentsList ?? []) as any[]).find(a => a.agent_id === id)?.name || id;
  }

  function resolveChatName(id: string): string {
    const group = $groupChats instanceof Map ? $groupChats.get(id) : undefined;
    if (group?.name) return group.name;
    const peer = (($nodeStatus as any)?.peer_info ?? []).find((p: any) => p.node_id === id);
    if (peer?.name) return peer.name;
    if (id.startsWith('agent_')) return resolveAgentName(id);
    return id;
  }

  let card = $derived(cardLeaseView(
    $cardLease,
    now,
    resolveAgentName,
    $cardLeaseFreshAt,
    resolveChatName,
    $comfyuiJobs,
  ));
  let selected = $derived(map.agents.find(a => a.agent_id === pickSelected(map, selectedId)) ?? null);
  let comfyWaiting = $derived(comfyuiWaitingLines($comfyuiWaiting, now, resolveAgentName, resolveChatName));
  let comfyUnderHolder = $derived(!!card?.holders.some((h) => h.client === COMFYUI_HOLDER));

  // CARD QUEUE control state: pending IPC key, armed warning for busy/external holder, and inline error.
  let cardBusyKey = $state<string | null>(null);
  let cardStopArmed = $state<string | null>(null);
  let cardActionError = $state('');
  // Which rows of the card queue are open on a ComfyUI job's record (read-only).
  let openJobRows = $state<Record<string, boolean>>({});
  const toggleJobRow = (key: string) => { openJobRows[key] = !openJobRows[key]; };

  async function runStopHolder(h: CardHolderLine, event?: Event) {
    if (cardBusyKey) return;
    if (h.warnMemory && cardStopArmed !== h.client) {
      logAction('card_stop_holder', h.client, event, h.busy ? 'arm_busy' : 'arm_external');
      cardStopArmed = h.client;
      cardActionError = '';
      return;
    }
    logAction('card_stop_holder', h.client, event, h.stopCommand);
    cardStopArmed = null;
    cardActionError = '';
    cardBusyKey = `holder:${h.client}`;
    try {
      const r: any = h.stopCommand === 'stop_music_engine'
        ? await sendCommand('stop_music_engine', h.musicEngine ? { engine: h.musicEngine, force: h.busy } : { force: h.busy })
        : await sendCommand('stop_local_engine', h.kind === 'external' ? { alias: h.client, force: h.busy } : { alias: h.client });
      if (r && typeof r === 'object' && r.status === 'error') {
        cardActionError = r.message || `${h.stopLabel} failed`;
      } else if (r === false) {
        cardActionError = `${h.stopLabel} failed: not connected to backend.`;
      }
      await refreshCard();
    } catch (e: any) {
      cardActionError = e?.message || `${h.stopLabel} failed`;
    } finally {
      cardBusyKey = null;
    }
  }

  function cancelStopHolder(h: CardHolderLine, event?: Event) {
    logAction('card_stop_holder_cancel', h.client, event);
    if (cardStopArmed === h.client) cardStopArmed = null;
  }

  // A live process row's Kill (kill_process): armed by the first press, done by the second, as the
  // card holder's Stop. The backend ends it through its owner; the row then shows the ended record,
  // and the line under the System branch or the PROCESSES table says what came of it.
  type KillWhere = 'system' | 'agent';
  let killArmed = $state<string | null>(null);
  let killBusy = $state<string | null>(null);
  let killNote = $state<{ where: KillWhere; text: string; failed: boolean } | null>(null);

  async function runKill(d: MapProcessDetail, where: KillWhere, event?: Event) {
    if (killBusy) return;
    if (killArmed !== d.key) {
      logAction('process_kill', String(d.pid), event, 'arm');
      killArmed = d.key;
      killNote = null;
      return;
    }
    logAction('process_kill', String(d.pid), event);
    killArmed = null;
    killBusy = d.key;
    try {
      const r: any = await sendCommand('kill_process', { pid: d.pid, started_at: d.startedAt });
      killNote = { where, ...killOutcome(d.pid, r) };
    } catch (e: any) {
      killNote = { where, ...killOutcome(d.pid, { status: 'error', message: e?.message || String(e) }) };
    } finally {
      killBusy = null;
      untrack(refresh);
    }
  }

  function cancelKill(d: MapProcessDetail, event?: Event) {
    logAction('process_kill_cancel', String(d.pid), event);
    if (killArmed === d.key) killArmed = null;
  }

  // DPC's queued ComfyUI jobs: Cancel one at a press; Cancel all queued is armed by the first press.
  let comfyCancelAllArmed = $state(false);
  // An armed "Cancel all queued" does not outlive the list it was armed for, nor the open map.
  $effect(() => {
    if (!active || comfyWaiting.length === 0) comfyCancelAllArmed = false;
  });

  async function cancelComfyJob(line: ComfyUIWaitingLine | null, event?: Event) {
    if (cardBusyKey) return;
    if (!line && !comfyCancelAllArmed) {
      logAction('card_comfyui_cancel_all', COMFYUI_HOLDER, event, 'arm');
      comfyCancelAllArmed = true;
      cardActionError = '';
      return;
    }
    logAction(line ? 'card_comfyui_cancel' : 'card_comfyui_cancel_all', line ? line.jobId : COMFYUI_HOLDER, event);
    comfyCancelAllArmed = false;
    cardActionError = '';
    cardBusyKey = line ? `comfy:${line.jobId}` : 'comfy:all';
    try {
      const r: any = await sendCommand('cancel_comfyui_job', line ? { job_id: line.jobId } : { all_queued: true });
      if (r?.status === 'success') {
        onComfyUIWaiting(r);
        cardActionError = comfyuiCancelRefusal(r);
        await refreshCard();
      } else {
        cardActionError = r?.message || (r === false ? 'Not connected to backend.' : 'Could not cancel the ComfyUI job.');
      }
    } catch (e: any) {
      cardActionError = e?.message || 'Could not cancel the ComfyUI job.';
    } finally {
      cardBusyKey = null;
    }
  }

  function keepComfyJobs(event?: Event) {
    logAction('card_comfyui_cancel_all_keep', COMFYUI_HOLDER, event);
    comfyCancelAllArmed = false;
  }

  async function takeOutWaiter(w: CardWaiterLine, event?: Event) {
    if (cardBusyKey || w.arrival === null) return;
    logAction('card_take_out', `${w.where}:${w.client}:${w.arrival}`, event);
    cardActionError = '';
    cardBusyKey = w.key;
    try {
      const r: any = await sendCommand('take_out_of_card_queue', {
        where: w.where,
        client: w.client,
        arrival: w.arrival,
      });
      if (r?.status === 'success') {
        if (r.snapshot) onCardLeaseUpdated(r.snapshot);
        else await refreshCard();
        if (r.taken === false) {
          cardActionError = `${w.name} already left the queue.`;
        }
      } else {
        cardActionError = r?.message || (r === false ? 'Not connected to backend.' : 'Could not take waiter out of card queue.');
      }
    } catch (e: any) {
      cardActionError = e?.message || 'Could not take waiter out of card queue.';
    } finally {
      cardBusyKey = null;
    }
  }

  // The memory limit per command: the line, and its inline edit (a number, Save / Cancel).
  let limit = $derived(memoryLimitView(listing));
  let limitEditing = $state(false);
  let limitDraft = $state('');
  let limitError = $state('');
  let limitBusy = $state(false);
  // The warning follows what is typed while editing, else the value in force.
  let limitTyped = $derived(parseMemoryLimitInput(limitDraft));
  let limitWarning = $derived(
    limitEditing ? ('mb' in limitTyped ? memoryLimitWarning(limitTyped.mb) : '') : (limit?.warning ?? ''),
  );

  function editLimit() {
    if (!limit?.editable) return;
    limitDraft = memoryLimitInputText(limit.mb);
    limitError = '';
    limitEditing = true;
  }

  function cancelLimit() {
    limitEditing = false;
    limitError = '';
  }

  async function saveLimit() {
    if (limitBusy) return;
    const typed = parseMemoryLimitInput(limitDraft);
    if ('error' in typed) {
      limitError = typed.error;
      return;
    }
    limitBusy = true;
    limitError = '';
    try {
      const r: any = await sendCommand('set_shell_memory_limit', { mb: typed.mb });
      if (r?.status === 'success') {
        if (listing) {
          listing = {
            ...listing,
            shell_memory_limit_mb: r.shell_memory_limit_mb ?? typed.mb,
            shell_memory_limit_source: r.shell_memory_limit_source ?? 'config',
          };
        }
        limitEditing = false;
        untrack(refresh);
      } else {
        limitError = r?.message || 'Could not set the memory limit';
      }
    } catch (e) {
      limitError = `Could not set the memory limit: ${e}`;
    } finally {
      limitBusy = false;
    }
  }

  function limitKeydown(e: KeyboardEvent) {
    if (e.key === 'Enter') {
      e.preventDefault();
      saveLimit();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      cancelLimit();
    }
  }

  function close() {
    open = false;
  }

  function toggleMinimised() {
    minimised = !minimised;
    rect = clampRect(rect, viewport(), minimised);
    remember();
  }

  function beginGesture(e: PointerEvent, kind: 'move' | 'resize') {
    if (e.button !== 0) return;
    if (kind === 'move' && (e.target as HTMLElement).closest('button')) return;
    gesture = { kind, px: e.clientX, py: e.clientY, start: { ...rect } };
    dragged = false;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    e.preventDefault();
  }

  function moveGesture(e: PointerEvent) {
    if (!gesture) return;
    const dx = e.clientX - gesture.px;
    const dy = e.clientY - gesture.py;
    if (!isClick(dx, dy)) dragged = true;
    rect = gesture.kind === 'move'
      ? moveRect(gesture.start, dx, dy, viewport(), minimised)
      : resizeRect(gesture.start, dx, dy, viewport());
  }

  function endGesture(e: PointerEvent) {
    if (!gesture) return;
    const kind = gesture.kind;
    gesture = null;
    const el = e.currentTarget as HTMLElement;
    if (el.hasPointerCapture?.(e.pointerId)) el.releasePointerCapture(e.pointerId);
    // A press on the minimised bar that did not drag is a click: restore.
    if (kind === 'move' && minimised && !dragged) {
      toggleMinimised();
      return;
    }
    remember();
  }

  function refit() {
    if (open) rect = clampRect(rect, viewport(), minimised);
  }

  function handleKeydown(e: KeyboardEvent) {
    if (open && e.key === 'Escape') close();
  }
</script>

{#snippet commandDetail(d: MapProcessDetail)}
  <div class="cmd-block">
    <div class="cmd-bar">
      <span class="section-label">COMMAND</span>
      <button type="button" class="copy-button" onclick={() => copyCommand(d)}>Copy</button>
      {#if copyNote?.key === d.key}<span class="muted tiny" role="status">{copyNote.text}</span>{/if}
    </div>
    <pre class="cmd-full">{d.command}</pre>
    {#if d.commandCut}
      <span class="muted tiny">{d.cutNote}</span>
      {#if d.live}
        {@const full = fullCommands[d.key]}
        <div class="cmd-bar">
          <button type="button" class="copy-button" disabled={full?.loading} onclick={() => toggleFullCommand(d)}>
            {full?.loading ? 'Reading…' : full?.shown ? 'Hide full command' : 'Show full command'}
          </button>
          {#if full?.shown}
            <button type="button" class="copy-button" onclick={() => copyFullCommand(d)}>Copy</button>
            {#if copyNote?.key === `${d.key}#full`}<span class="muted tiny" role="status">{copyNote.text}</span>{/if}
          {/if}
          {#if full?.refusal}<span class="muted tiny" role="status">{full.refusal}</span>{/if}
        </div>
        {#if full?.shown}<pre class="cmd-full">{full.text}</pre>{/if}
      {/if}
    {/if}
    {#if d.fields.length}
      <dl class="fields">
        {#each d.fields as f (f.label)}
          <dt>{f.label}</dt><dd>{f.value}</dd>
        {/each}
      </dl>
    {/if}
  </div>
{/snippet}

{#snippet killControl(d: MapProcessDetail, where: KillWhere)}
  {#if d.killable}
    <div class="kill-line">
      {#if killArmed === d.key}
        <span class="limit-warning small">Kill pid {d.pid}? {d.killWarning}</span>
        <button
          type="button"
          class="limit-button kill-button"
          disabled={killBusy !== null}
          onclick={(e) => runKill(d, where, e)}
        >Confirm kill</button>
        <button type="button" class="limit-button" disabled={killBusy !== null} onclick={(e) => cancelKill(d, e)}>Cancel</button>
      {:else}
        <button
          type="button"
          class="limit-button kill-button"
          disabled={killBusy !== null}
          title="End this process (a second press confirms)"
          onclick={(e) => runKill(d, where, e)}
        >{killBusy === d.key ? 'Killing…' : 'Kill'}</button>
      {/if}
    </div>
  {/if}
{/snippet}

{#snippet killResult(where: KillWhere)}
  {#if killNote?.where === where}
    <div class="small {killNote.failed ? 'limit-error' : 'muted'}" role="status">{killNote.text}</div>
  {/if}
{/snippet}

<svelte:window onkeydown={handleKeydown} onresize={refit} />

{#if open}
  {#if !minimised}<div class="agent-map-backdrop" role="presentation"></div>{/if}
  <div
    class="agent-map"
    class:minimised
    role="dialog"
    aria-modal={!minimised}
    aria-labelledby="agent-map-title"
    style="left: {rect.x}px; top: {rect.y}px; width: {rect.width}px; height: {minimised ? HEADER_HEIGHT : rect.height}px"
  >
    <div
      class="map-head"
      role="presentation"
      title={minimised ? 'Click to restore, drag to move' : 'Drag to move'}
      onpointerdown={(e) => beginGesture(e, 'move')}
      onpointermove={moveGesture}
      onpointerup={endGesture}
      onpointercancel={endGesture}
    >
      <div class="map-title">
        <h1 id="agent-map-title">Agent map</h1>
        <p class="muted">{minimised ? buttonSummary($agentTurns) : map.summaryLine}</p>
      </div>
      <div class="map-buttons">
        <button
          type="button"
          class="map-button"
          onclick={toggleMinimised}
          aria-label={minimised ? 'Restore the agent map' : 'Minimise the agent map'}
          title={minimised ? 'Restore' : 'Minimise'}
        >{minimised ? '▢' : '–'}</button>
        <button type="button" class="map-button" onclick={close} aria-label="Close the agent map" title="Close">×</button>
      </div>
    </div>

    {#if !minimised}
    <div class="map-body">

      {#if error}
        <div class="map-error" role="alert">{error}</div>
      {/if}

      {#if listing}
        <div class="memory" title={freeCommitLine(listing.free_commit)}>
          {#if map.memoryBars.length}
            {#each map.memoryBars as bar (bar.kind)}
              <div class="memory-bar">
                <span>{bar.label}{#if bar.note} <span class="bar-note">· {bar.note}</span>{/if}</span>
                <div class="bar-track"><div class="bar-fill {bar.kind}" style="width: {Math.round(bar.fraction * 100)}%"></div></div>
              </div>
            {/each}
            {#if map.memorySource}<span class="memory-source">{map.memorySource}</span>{/if}
          {:else}
            <span class="muted">{freeCommitLine(listing.free_commit)}</span>
          {/if}
        </div>
      {/if}

      {#snippet jobRecord(details: ComfyUIJobDetail, key: string)}
        <button
          type="button"
          class="limit-button"
          aria-expanded={!!openJobRows[key]}
          onclick={() => toggleJobRow(key)}
        >{openJobRows[key] ? 'Hide details' : 'Details'}</button>
      {/snippet}
      {#snippet jobRows(details: ComfyUIJobDetail)}
        <div class="card-sub" aria-label="The record DPC keeps of ComfyUI job {details.jobId}">
          {#each details.rows as row (row.label)}
            <div class="small"><span class="muted">{row.label}</span> {row.value}</div>
          {/each}
        </div>
      {/snippet}
      {#snippet comfyQueue()}
        <div class="card-sub" aria-label="DPC's ComfyUI jobs not yet handed to ComfyUI">
          <span class="muted small">Queued in DPC · {comfyWaiting.length}</span>
          {#each comfyWaiting as j (j.key)}
            <div class="card-row">
              <span class="card-position">{j.position}.</span>
              <span class="card-name">{j.name}</span>
              {#if j.purpose}<span>{j.purpose}</span>{/if}
              {#if j.waited || j.note}
                <span class="muted small">{j.waited}{#if j.waited && j.note} · {/if}{j.note}</span>
              {/if}
              <button
                type="button"
                class="limit-button"
                disabled={cardBusyKey !== null}
                onclick={(e) => cancelComfyJob(j, e)}
              >
                {cardBusyKey === `comfy:${j.jobId}` ? 'Cancelling…' : 'Cancel'}
              </button>
            </div>
          {/each}
          <div class="card-row">
            {#if comfyCancelAllArmed}
              <button
                type="button"
                class="limit-button card-action-warn"
                disabled={cardBusyKey !== null}
                onclick={(e) => cancelComfyJob(null, e)}
              >
                {cardBusyKey === 'comfy:all' ? 'Cancelling…' : `Confirm Cancel all queued (${comfyWaiting.length})`}
              </button>
              <button type="button" class="limit-button" disabled={cardBusyKey !== null} onclick={(e) => keepComfyJobs(e)}>
                Keep them
              </button>
            {:else}
              <button type="button" class="limit-button" disabled={cardBusyKey !== null} onclick={(e) => cancelComfyJob(null, e)}>
                Cancel all queued
              </button>
            {/if}
          </div>
          {#if comfyCancelAllArmed}
            <div class="limit-warning small">
              Cancels every ComfyUI job still queued in DPC, for every agent; each agent is told once per chat that you cancelled its jobs. A render already running in ComfyUI is left alone (Stop ComfyUI stops it).
            </div>
          {/if}
        </div>
      {/snippet}
      {#if card}
        <div class="card-block" aria-label="GPU card queue">
          <div class="card-head">
            <span class="section-label">CARD QUEUE</span>
            <span class="card-headline" class:free={card.free}>{card.headline}</span>
            {#if card.stale}
              <span class="card-stale" title="No update of the card's queue came from the backend lately: what is shown may be out of date.">{card.stale}</span>
            {/if}
          </div>
          {#if card.closed}
            <span class="muted small">The backend is stopping ({card.closed}): the card is not handed out.</span>
          {/if}
          {#if card.holders.length > 0}
            <span class="muted small">Now</span>
            {#each card.holders as h (h.key)}
              <div class="card-row">
                <span class="dot {h.busy ? 'working' : 'idle'}"></span>
                <span class="card-name">{h.name}</span>
                <span>{h.purpose}</span>
                {#if (h.stateLabel && h.stateLabel !== h.purpose) || h.since}
                  <span class="muted small">
                    {#if h.stateLabel && h.stateLabel !== h.purpose}{h.stateLabel}{/if}{#if h.stateLabel && h.stateLabel !== h.purpose && h.since} · {/if}{#if h.since}{h.since}{/if}
                  </span>
                {/if}
                {#if h.details}{@render jobRecord(h.details, `holder:${h.details.jobId}`)}{/if}
                {#if cardStopArmed === h.client}
                  <button
                    type="button"
                    class="limit-button card-action-warn"
                    disabled={cardBusyKey !== null}
                    onclick={(e) => runStopHolder(h, e)}
                  >
                    {cardBusyKey === `holder:${h.client}` ? 'Stopping…' : `Confirm ${h.stopLabel}`}
                  </button>
                  <button
                    type="button"
                    class="limit-button"
                    disabled={cardBusyKey !== null}
                    onclick={(e) => cancelStopHolder(h, e)}
                  >
                    Cancel
                  </button>
                {:else}
                  <button
                    type="button"
                    class="limit-button"
                    disabled={cardBusyKey !== null}
                    onclick={(e) => runStopHolder(h, e)}
                  >
                    {cardBusyKey === `holder:${h.client}` ? 'Stopping…' : h.stopLabel}
                  </button>
                {/if}
              </div>
              {#if cardStopArmed === h.client}
                <div class="limit-warning small">
                  {h.warnText}
                </div>
              {/if}
              {#if h.details && openJobRows[`holder:${h.details.jobId}`]}{@render jobRows(h.details)}{/if}
              {#if h.client === COMFYUI_HOLDER && comfyWaiting.length > 0}
                {@render comfyQueue()}
              {/if}
            {/each}
          {/if}
          {#if !comfyUnderHolder && comfyWaiting.length > 0}
            <span class="muted small">ComfyUI</span>
            {@render comfyQueue()}
          {/if}
          {#if card.waiters.length > 0}
            <span class="muted small">Waiting · first served first</span>
            {#each card.waiters as w (w.key)}
              <div class="card-row">
                <span class="card-position">{w.position}.</span>
                <span class="card-name">{w.name}</span>
                {#if w.purpose}<span>{w.purpose}</span>{/if}
                <span class="muted small">{w.waited} · wait {w.estimate}{#if w.note} · {w.note}{/if}</span>
                {#if w.waitsFor}<span class="muted small">{w.waitsFor}</span>{/if}
                {#if w.canTakeOut}
                  <button
                    type="button"
                    class="limit-button"
                    disabled={cardBusyKey !== null}
                    onclick={(e) => takeOutWaiter(w, e)}
                  >
                    {cardBusyKey === w.key ? 'Removing…' : 'Take out'}
                  </button>
                {/if}
              </div>
            {/each}
          {:else if card.emptyWaitersLine}
            <span class="muted small">{card.emptyWaitersLine}</span>
          {/if}
          {#if cardActionError}
            <div class="limit-error small">{cardActionError}</div>
          {/if}
          {#if card.recent.length > 0}
            <details class="card-recent">
              <summary class="muted small">Earlier: {card.recent.length}</summary>
              {#each card.recent as r (r.key)}
                <div class="muted small">
                  <span class="card-time">{r.at}</span> {r.text}
                  {#if r.details}{@render jobRecord(r.details, `recent:${r.key}`)}{/if}
                </div>
                {#if r.details && openJobRows[`recent:${r.key}`]}{@render jobRows(r.details)}{/if}
              {/each}
            </details>
          {/if}
        </div>
      {/if}

      <div class="map-columns">
        <div class="tree">
          <div class="root-node">
            <span class="node-title">D-PC backend</span>
            {#if map.backendLine}<span class="muted small">{map.backendLine}</span>{/if}
            {#if limit}
              <div class="limit-line">
                {#if limitEditing}
                  <label class="small" for="memory-limit-input">RAM limit per command:</label>
                  <input
                    id="memory-limit-input"
                    class="limit-input"
                    type="text"
                    inputmode="numeric"
                    placeholder="8192 (default)"
                    bind:value={limitDraft}
                    onkeydown={limitKeydown}
                    disabled={limitBusy}
                  />
                  <span class="small">MiB (0 = no limit, empty = back to the default 8,192 MiB)</span>
                  <button type="button" class="limit-button" onclick={saveLimit} disabled={limitBusy}>Save</button>
                  <button type="button" class="limit-button" onclick={cancelLimit} disabled={limitBusy}>Cancel</button>
                {:else}
                  <span class="small">{limit.line}{#if limit.suffix} <span class="muted">{limit.suffix}</span>{/if}</span>
                  {#if limit.editable}
                    <button type="button" class="limit-button" onclick={editLimit}>Edit</button>
                  {:else}
                    <span class="muted small">{limit.envNote}</span>
                  {/if}
                {/if}
              </div>
              <div class="muted small">{MEMORY_LIMIT_MEASURES}</div>
              {#if limitWarning}<div class="limit-warning small" role="status">{limitWarning}</div>{/if}
              {#if limitError}<div class="limit-error small" role="alert">{limitError}</div>{/if}
            {/if}
          </div>
          <div class="branch">
            {#each map.agents as a (a.agent_id)}
              <div class="twig">
                <div class="twig-line"></div>
                <button
                  type="button"
                  class="agent-card"
                  class:selected={selected?.agent_id === a.agent_id}
                  onclick={() => selectAgent(a.agent_id)}
                >
                  <span class="card-top">
                    <span class="dot {a.dot}"></span>
                    <span class="agent-name">{a.name}</span>
                    <span class="model-line">{[a.model, a.effort].filter(Boolean).join(' · ')}</span>
                  </span>
                  <span class="muted small">{a.stateLine}</span>
                  {#if a.alive > 0 || a.waiting.length > 0}
                    <span class="chips">
                      {#if a.alive > 0}<span class="chip procs">{plural(a.alive, 'process', 'processes')}</span>{/if}
                      {#if a.waiting.length > 0}<span class="chip waits">{plural(a.waiting.length, 'chat waiting', 'chats waiting')}</span>{/if}
                    </span>
                  {/if}
                </button>
              </div>
            {/each}
            <div class="twig">
              <div class="twig-line"></div>
              <button type="button" class="system-card" aria-expanded={systemOpen} onclick={() => (systemOpen = !systemOpen)}>
                <span class="system-text">
                  <span class="system-title">System</span>
                  <span class="muted small">{map.systemSummary}</span>
                </span>
                <span class="toggle-word">{systemOpen ? 'Hide' : 'Show'}</span>
              </button>
            </div>
            {#if systemOpen}
              <div class="system-branch">
                {@render killResult('system')}
                {#each map.system as s}
                  <div class="twig">
                    <div class="twig-line short"></div>
                    <div class="system-item">
                      <div
                        class="expander"
                        role="button"
                        tabindex="0"
                        aria-expanded={expanded.has(s.key)}
                        title="Show the full command"
                        onclick={() => rowClick(s.key)}
                        onkeydown={(e) => rowKeydown(e, s.key)}
                      >
                        <span class="system-name">
                          <span class="chevron" aria-hidden="true">{expanded.has(s.key) ? '▾' : '▸'}</span>
                          <span class="dot {s.alive ? 'working' : 'idle'}"></span>{s.name}
                        </span>
                        <span class="muted tiny">{s.line}</span>
                      </div>
                      {#if s.alive && s.details.length === 1}{@render killControl(s.details[0], 'system')}{/if}
                      {#if expanded.has(s.key)}
                        <div class="system-details">
                          {#each s.details as d (d.key)}
                            {#if s.details.length > 1}<span class="muted tiny">{d.title}</span>{/if}
                            {@render commandDetail(d)}
                          {/each}
                        </div>
                      {/if}
                    </div>
                  </div>
                {/each}
              </div>
            {/if}
          </div>
          <div class="legend">
            <span><span class="dot working"></span>working</span>
            <span><span class="dot waiting"></span>waiting (model or approval)</span>
            <span><span class="dot idle"></span>idle or ended</span>
          </div>
        </div>

        {#if selected}
          <div class="detail">
            <div class="detail-head">
              <span class="dot big {selected.dot}"></span>
              <h2>{selected.name}</h2>
              {#if selected.model}<span class="tag">{selected.model}</span>{/if}
              {#if selected.effort}<span class="tag">{selected.effort}</span>{/if}
            </div>

            <div class="now">
              <span class="section-label">NOW</span>
              <span class="now-line">{selected.nowLine}</span>
              {#if selected.nowDetail}<span class="muted small">{selected.nowDetail}</span>{/if}
            </div>

            <div class="section">
              <span class="section-label">CHATS WAITING FOR {selected.name.toUpperCase()}</span>
              {#if selected.waiting.length === 0}
                <span class="muted">No chat is waiting.</span>
              {/if}
              <!-- Unkeyed: one agent can wait twice in the same room (two messages queued
                   behind another agent's turn), so the chat is not a unique key. -->
              {#each selected.waiting as q}
                <div class="queue-row">
                  <span class="queue-chat">{q.chat}</span>
                  {#if q.place}<span class="muted">{q.place}</span>{/if}
                  <span class="chip waits wait-reason">{q.reason} · {q.wait}</span>
                </div>
              {/each}
            </div>

            <div class="section">
              <span class="section-label">PROCESSES</span>
              {#if listing && selected.processes.length === 0}
                <span class="muted">This agent has started no process in the last hour.</span>
              {/if}
              {#if map.finishedCapNote}
                <span class="muted small">{map.finishedCapNote}</span>
              {/if}
              {@render killResult('agent')}
              {#if selected.processes.length > 0}
                <div class="table-scroll">
                  <div class="proc-table">
                    <div class="proc-row proc-head">
                      <span></span><span></span><span>pid</span><span>command</span><span>chat</span><span>started</span><span>for</span><span>RSS</span><span>commit</span><span>state</span>
                    </div>
                    {#each selected.processes as p (p.key)}
                      <div class="proc-item">
                        <div
                          class="proc-row expander"
                          role="button"
                          tabindex="0"
                          aria-expanded={expanded.has(p.key)}
                          title="Show the full command"
                          onclick={() => rowClick(p.key)}
                          onkeydown={(e) => rowKeydown(e, p.key)}
                        >
                          <span class="chevron" aria-hidden="true">{expanded.has(p.key) ? '▾' : '▸'}</span>
                          <span class="dot {p.alive ? 'working' : 'idle'}"></span>
                          <span>{p.pid}</span>
                          <span class="cmd">{p.command}</span>
                          <span>{p.chat}</span>
                          <span>{p.started}</span>
                          <span>{p.duration}</span>
                          <span>{p.rss}</span>
                          <span>{p.commit}</span>
                          <span class="end {p.endTone}">{p.end}</span>
                        </div>
                        {@render killControl(p.detail, 'agent')}
                        {#if expanded.has(p.key)}
                          <div class="proc-detail">{@render commandDetail(p.detail)}</div>
                        {/if}
                      </div>
                    {/each}
                  </div>
                </div>
              {/if}
            </div>
          </div>
        {/if}
      </div>
    </div>
    <div
      class="resize-handle"
      role="presentation"
      title="Drag to resize"
      onpointerdown={(e) => beginGesture(e, 'resize')}
      onpointermove={moveGesture}
      onpointerup={endGesture}
      onpointercancel={endGesture}
    ></div>
    {/if}
  </div>
{/if}

<style>
  .agent-map-backdrop {
    position: fixed;
    inset: 0;
    z-index: 999;
    background: rgba(0, 0, 0, 0.5);
  }

  .agent-map {
    position: fixed;
    z-index: 1000;
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    background: var(--bg-primary, #15171a);
    color: var(--text-primary, #e8eaed);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.45);
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
  }

  .map-head {
    flex: 0 0 auto;
    box-sizing: border-box;
    height: 56px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 0 8px 0 16px;
    border-bottom: 1px solid var(--border-color, #2c3036);
    cursor: move;
    user-select: none;
    touch-action: none;
  }
  .agent-map.minimised .map-head { border-bottom: 0; cursor: pointer; }

  .map-title { display: flex; align-items: baseline; gap: 14px; min-width: 0; }
  .map-title h1 { margin: 0; font-size: 18px; font-weight: 600; white-space: nowrap; }
  .map-title p {
    margin: 0;
    font-size: 13px;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .map-buttons { display: flex; gap: 2px; flex: 0 0 auto; }
  .map-button {
    width: 40px;
    height: 40px;
    display: flex;
    align-items: center;
    justify-content: center;
    border: 0;
    border-radius: 8px;
    background: transparent;
    color: #c9d1d9;
    font-size: 22px;
    cursor: pointer;
  }
  .map-button:hover { color: #ffffff; background: var(--bg-hover, #22262c); }

  .map-body {
    flex: 1 1 auto;
    min-height: 0;
    overflow: auto;
    box-sizing: border-box;
    padding: 16px 20px 28px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }

  .resize-handle {
    position: absolute;
    right: 0;
    bottom: 0;
    width: 18px;
    height: 18px;
    cursor: nwse-resize;
    touch-action: none;
    background: linear-gradient(135deg, transparent 0 50%, #6e7681 50% 56%, transparent 56% 70%, #6e7681 70% 76%, transparent 76%);
    border-bottom-right-radius: 10px;
  }

  .muted { color: var(--text-secondary, #a9b0bb); }
  .small { font-size: 13px; }
  .tiny { font-size: 12px; }

  .map-error {
    padding: 10px 14px;
    border-radius: 8px;
    background: #3d1d1d;
    color: #f5a5a5;
    font-size: 14px;
  }

  .memory {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px 28px;
    padding: 12px 16px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
    font-size: 14px;
    color: #c9d1d9;
  }
  .memory-bar { display: flex; flex-direction: column; gap: 6px; flex: 1 1 260px; }
  .bar-track { height: 6px; background: #2c3036; border-radius: 3px; }
  .bar-fill { height: 6px; background: #58a6ff; border-radius: 3px; }
  .bar-fill.physical { background: #d29922; }
  .bar-fill.vram { background: #a371f7; }
  .card-block {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 12px 16px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
    font-size: 14px;
    color: #c9d1d9;
  }
  .card-head { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
  .card-headline { font-weight: 600; }
  .card-headline.free { color: #7ee2a0; font-weight: 500; }
  .card-stale { color: #f0c674; font-size: 0.85em; }
  .card-row { display: flex; align-items: center; gap: 4px 10px; flex-wrap: wrap; }
  .card-name { font-weight: 600; }
  .card-position { color: #f0c674; min-width: 1.4em; }
  .card-time { font-variant-numeric: tabular-nums; margin-right: 6px; }
  .card-recent summary { cursor: pointer; }
  .card-sub { display: flex; flex-direction: column; gap: 4px; margin-left: 18px; }
  .memory-source { font-size: 13px; color: var(--text-secondary, #a9b0bb); }
  .bar-note { font-size: 12px; color: var(--text-secondary, #a9b0bb); opacity: 0.8; }

  .map-columns {
    display: flex;
    flex-wrap: wrap;
    gap: 24px;
    align-items: flex-start;
  }

  .tree {
    flex: 1 1 400px;
    max-width: 460px;
    min-width: 0;
    display: flex;
    flex-direction: column;
  }

  .root-node {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 12px 14px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
  }
  .node-title { font-size: 16px; font-weight: 600; }
  .limit-line { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; }
  .limit-input {
    width: 110px;
    padding: 3px 8px;
    border-radius: 6px;
    border: 1px solid var(--border-color, #2c3036);
    background: var(--bg-primary, #14161a);
    color: var(--text-primary, #e8eaed);
    font: inherit;
    font-size: 13px;
  }
  .limit-button {
    padding: 2px 10px;
    border-radius: 6px;
    border: 1px solid var(--border-color, #2c3036);
    background: transparent;
    color: var(--text-primary, #e8eaed);
    font: inherit;
    font-size: 13px;
    cursor: pointer;
  }
  .limit-button:disabled { opacity: 0.5; cursor: default; }
  /* Kill is red, as the agent's Kill is (AgentProgressCollapsible .kill-btn). */
  .limit-button.kill-button { background: #991b1b; color: #fff; border-color: #f87171; }
  .limit-button.kill-button:hover:not(:disabled) { background: #7f1d1d; }
  .card-action-warn { border-color: #d29922; color: #f0c674; }
  .kill-line { display: flex; align-items: center; justify-content: flex-end; gap: 8px; flex-wrap: wrap; padding: 2px 0 0; }
  .limit-warning { color: #d29922; }
  .limit-error { color: #f5a5a5; }

  .branch {
    margin-left: 22px;
    border-left: 1px solid #3a3f47;
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 10px 0;
  }
  .system-branch {
    margin-left: 40px;
    border-left: 1px solid #3a3f47;
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 4px 0;
  }

  .twig { display: flex; align-items: center; }
  .twig-line { width: 18px; height: 1px; background: #3a3f47; flex: 0 0 18px; }
  .twig-line.short { width: 16px; flex-basis: 16px; }

  .agent-card, .system-card {
    flex: 1 1 auto;
    min-width: 0;
    text-align: left;
    padding: 10px 12px;
    border-radius: 10px;
    color: var(--text-primary, #e8eaed);
    font: inherit;
    cursor: pointer;
  }
  .agent-card {
    display: flex;
    flex-direction: column;
    gap: 4px;
    border: 1px solid var(--border-color, #2c3036);
    background: var(--bg-secondary, #1d2025);
  }
  .agent-card.selected { border-color: #58a6ff; background: #232a35; }
  .card-top { display: flex; align-items: center; gap: 8px; width: 100%; }
  .agent-name { font-size: 16px; font-weight: 600; }
  .model-line { margin-left: auto; font-size: 12px; color: var(--text-secondary, #a9b0bb); }

  .chips { display: flex; gap: 6px; flex-wrap: wrap; font-size: 12px; }
  .chip { padding: 1px 7px; border-radius: 5px; }
  .chip.procs { background: #1f3a28; color: #7ee2a0; }
  .chip.waits { background: #3d3016; color: #f0c674; }

  .system-card {
    display: flex;
    align-items: center;
    gap: 8px;
    border: 1px dashed #4a505a;
    background: #181a1e;
  }
  .system-text { display: flex; flex-direction: column; gap: 4px; }
  .system-title { font-size: 15px; font-weight: 600; }
  .toggle-word { margin-left: auto; font-size: 13px; color: #58a6ff; }

  .system-item {
    flex: 1 1 auto;
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: 8px 10px;
    border-radius: 8px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
  }
  .system-name { display: flex; align-items: center; gap: 8px; font-size: 14px; }

  .legend {
    display: flex;
    gap: 14px;
    flex-wrap: wrap;
    font-size: 12px;
    color: var(--text-secondary, #a9b0bb);
    padding-left: 4px;
  }
  .legend > span { display: flex; align-items: center; gap: 6px; }

  .dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 8px; display: inline-block; }
  .dot.big { width: 10px; height: 10px; flex-basis: 10px; }
  .dot.working { background: #3fb950; }
  .dot.waiting { background: #d29922; }
  .dot.idle { background: #6e7681; }

  .detail {
    flex: 999 1 560px;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 16px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 12px;
    padding: 20px;
  }
  .detail-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .detail-head h2 { margin: 0; font-size: 22px; font-weight: 600; }
  .tag { font-size: 13px; padding: 2px 8px; border-radius: 6px; background: #31353d; color: #c9d1d9; }

  .now {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 12px 14px;
    background: #22262c;
    border-radius: 10px;
  }
  .now-line { font-size: 16px; }

  .section { display: flex; flex-direction: column; gap: 8px; font-size: 14px; }
  .section-label { font-size: 12px; font-weight: 700; letter-spacing: 0.06em; color: var(--text-secondary, #a9b0bb); }

  .queue-row {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    padding: 10px 12px;
    border-radius: 8px;
    background: #22262c;
    font-size: 14px;
  }
  .queue-chat { font-weight: 600; }
  .wait-reason { margin-left: auto; }

  .table-scroll { overflow-x: auto; }
  .proc-table { min-width: 880px; display: flex; flex-direction: column; gap: 4px; }
  .proc-item { display: flex; flex-direction: column; }
  .proc-row {
    display: grid;
    grid-template-columns: 10px 14px 64px minmax(220px, 2fr) 120px 76px 72px 76px 84px 110px;
    gap: 10px;
    align-items: center;
    padding: 8px 10px;
    border-radius: 8px;
    background: #22262c;
    font-size: 13px;
    color: #c9d1d9;
    font-variant-numeric: tabular-nums;
  }
  .proc-head { padding: 4px 10px; background: transparent; font-size: 12px; color: var(--text-secondary, #a9b0bb); }
  .cmd {
    font-family: ui-monospace, 'Cascadia Mono', Consolas, monospace;
    color: var(--text-primary, #e8eaed);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .expander { cursor: pointer; }
  .expander:hover { background: #292e36; }
  .expander:focus-visible { outline: 2px solid #58a6ff; outline-offset: -2px; }
  .chevron { color: var(--text-secondary, #a9b0bb); font-size: 12px; }
  .proc-detail, .system-details {
    margin: 2px 0 4px 24px;
    padding: 10px 12px;
    border-radius: 8px;
    background: #1a1d22;
    border: 1px solid var(--border-color, #2c3036);
  }
  .system-details { margin: 6px 0 0; max-height: 360px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }
  .cmd-block { display: flex; flex-direction: column; gap: 8px; }
  .cmd-bar { display: flex; align-items: center; gap: 10px; }
  .copy-button {
    padding: 2px 10px;
    border: 1px solid #3a3f47;
    border-radius: 6px;
    background: #22262c;
    color: #c9d1d9;
    font: inherit;
    font-size: 12px;
    cursor: pointer;
  }
  .copy-button:hover { background: #2c3036; color: #ffffff; }
  .copy-button:disabled { opacity: 0.6; cursor: default; }
  .cmd-full {
    margin: 0;
    padding: 8px 10px;
    border-radius: 6px;
    background: #12141a;
    font-family: ui-monospace, 'Cascadia Mono', Consolas, monospace;
    font-size: 13px;
    color: var(--text-primary, #e8eaed);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    user-select: text;
    cursor: text;
  }
  .fields {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: 2px 14px;
    margin: 0;
    font-size: 12px;
  }
  .fields dt { color: var(--text-secondary, #a9b0bb); font-family: ui-monospace, 'Cascadia Mono', Consolas, monospace; }
  .fields dd { margin: 0; color: #c9d1d9; overflow-wrap: anywhere; user-select: text; }
  .end.alive { color: #3fb950; }
  .end.ended { color: var(--text-secondary, #a9b0bb); }
  .end.warn { color: #f0c674; }
</style>
