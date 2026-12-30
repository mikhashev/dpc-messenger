<!-- src/lib/panels/ModelDownloadPanel.svelte -->
<!-- Generic model download consent panel (2026-09-24) — any model (Whisper, -->
<!-- bge-m3, ...) can ask for download consent; this panel queues requests   -->
<!-- one dialog at a time, keyed by model_name, and offers "ask again" for   -->
<!-- models the user declined or dismissed without deciding.                -->
<!-- Owns: dialog queue/current, toast state, download-status map           -->
<!-- Manages: modelDownloadRequired/Started/Completed/Failed effects        -->

<script lang="ts">
  import {
    modelDownloadRequired,
    modelDownloadStarted,
    modelDownloadCompleted,
    modelDownloadFailed,
    modelDownloadProgress,
    connectionStatus,
    sendCommand,
  } from '$lib/coreService';
  import {
    downloadModel,
    declineModelDownload,
    resetModelDownloadDecline,
    getModelDownloadStatus,
    cancelModelDownload,
    installOptionalExtra,
  } from '$lib/services/modelDownload';
  import type { ModelDownloadRequiredEvent, ModelDownloadStatusEntry, ModelDownloadProgressEvent } from '$lib/types';
  import {
    STRATA_MODEL_DOWNLOAD,
    completedToastText,
    withoutSupersededStrataModel,
  } from '$lib/utils/strataModelDownload';
  import { isMusicModelDownload } from '$lib/utils/musicModelDownload';
  import { copyText } from '$lib/utils/clipboard';
  import { modelDownloadFailedToast } from '$lib/utils/modelDownloadFailedToast';
  import {
    isOptionalExtraDownload,
    noticeForFailedEvent,
    noticeAfterInstallAnswer,
    noticeForAskAgain,
    restartText,
    type OptionalExtraNotice,
  } from '$lib/utils/optionalExtraDownload';
  import { untrack } from 'svelte';
  import { get } from 'svelte/store';
  import { finishedDownloads, formatSize, missingBytes, missingFilesText, rateAfter, stateLine, type RateSample } from '$lib/utils/downloadProgress';
  import ModelDownloadDialog from '$lib/components/ModelDownloadDialog.svelte';
  import Toast from '$lib/components/Toast.svelte';

  // ---------------------------------------------------------------------------
  // State (all owned here — no external bindings needed)
  // ---------------------------------------------------------------------------
  let showModelDownloadDialog = $state(false);
  let current = $state<ModelDownloadRequiredEvent | null>(null);
  let queue = $state<ModelDownloadRequiredEvent[]>([]);
  // Every model_name we've ever queued/shown this session — dedupes repeat
  // `model_download_required` sets on the same store (defensive; the backend
  // itself only emits once per session per model).
  let seenModels = new Set<string>();
  // The last payload taken in, by identity: a Strata model is asked again for every
  // choice (even the same one), so it is not deduped by name, only by being the same event.
  let lastHandled: ModelDownloadRequiredEvent | null = null;
  // Remembered payloads, keyed by model_name — used to build toast text and
  // to re-open the dialog for "ask again" without another round trip.
  let rememberedInfo: Record<string, ModelDownloadRequiredEvent> = {};
  let isDownloadingModel = $state(false);
  // model_name -> latest progress, for every download running now. Kept
  // apart from `current`: the dialog may be closed while the download runs,
  // and the notice below keeps the bar.
  let progressMap = $state<Record<string, ModelDownloadProgressEvent>>({});
  let runningModels = $state<string[]>([]);
  // model_name -> whether the running download can be cancelled (from the started event or the status).
  let cancellableMap = $state<Record<string, boolean>>({});
  // model_name -> Cancel was pressed and the download has not ended yet ("Cancelling…", button disabled).
  let cancellingMap = $state<Record<string, boolean>>({});
  // model_name -> the speed worked out from its progress events (downloadProgress.ts nextRate).
  let rateMap = $state<Record<string, RateSample>>({});

  let showModelDownloadToast = $state(false);
  let modelDownloadToastMessage = $state('');
  let modelDownloadToastType = $state<'info' | 'error' | 'warning'>('info');
  // Set while the toast is the missing-extra notice: a click copies it.
  let modelDownloadToastCommand = $state<string | null>(null);

  // A missing optional extra (voice-memory, graph-ner), by extra: what is off, Install, the command.
  let extraNotices = $state<OptionalExtraNotice[]>([]);
  // Extras whose Install press is waiting for DPC's answer (the buttons stay disabled meanwhile).
  let installingExtras = $state<string[]>([]);
  // Extras installed in this run: their features turn on after a restart of DPC.
  let restartNeeded = $state<string[]>([]);

  // model_name -> status entry, from get_model_download_status
  let statusMap = $state<Record<string, ModelDownloadStatusEntry>>({});
  let lastConnectionState: string | null = null;

  // ---------------------------------------------------------------------------
  // Status refresh
  // ---------------------------------------------------------------------------
  async function refreshStatus() {
    try {
      const result = await getModelDownloadStatus(sendCommand);
      if (result && result.models) {
        statusMap = result.models;
        for (const name of finishedDownloads(runningModels, result.models)) {
          finishRunning(name);
          clearStarted(name);
        }
        // A download that was running before this UI (re)connected.
        for (const [name, entry] of Object.entries(result.models)) {
          // Also for a download the progress event listed first: its Cancel must not vanish after a reconnect.
          if (entry.state === 'downloading' && entry.cancellable && !cancellableMap[name]) {
            cancellableMap = { ...cancellableMap, [name]: true };
          }
          if (entry.state === 'downloading' && !runningModels.includes(name)) {
            runningModels = [...runningModels, name];
            if (entry.bytes_done != null) {
              progressMap = { ...progressMap, [name]: {
                model_name: name,
                bytes_done: entry.bytes_done,
                total_bytes: entry.total_bytes ?? null,
                progress_percent: entry.progress_percent ?? null,
                stage: entry.stage, host: entry.host, attempt: entry.attempt, max_attempts: entry.max_attempts,
                file: entry.file, file_index: entry.file_index, file_count: entry.file_count ?? undefined,
              } };
            }
          }
        }
      }
    } catch (e) {
      console.error('[ModelDownload] Failed to fetch download status:', e);
    }
  }

  // Fetch once on WS connect (guard flag prevents refetching on every
  // reactive tick — see the "UI integration pattern" note in docs/CONFIGURATION.md).
  $effect(() => {
    const state = $connectionStatus;
    if (state === 'connected' && lastConnectionState !== 'connected') {
      refreshStatus();
    }
    lastConnectionState = state;
  });

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // Enqueue newly-required models
  $effect(() => {
    const payload = $modelDownloadRequired;
    if (!payload || payload === lastHandled) return;
    const isStrataModel = payload.model_name === STRATA_MODEL_DOWNLOAD;
    // A music engine's model files are asked for by the owner's own press ("Install model
    // files"), asked again on each press: not deduped by name, only while it is already shown.
    const isMusicModels = isMusicModelDownload(payload.model_name);
    // An optional extra is asked for by the owner's Install press too, again on each press.
    const isExtra = isOptionalExtraDownload(payload.model_name);
    if (!isStrataModel && !isMusicModels && !isExtra && seenModels.has(payload.model_name)) return;
    if ((isMusicModels || isExtra) && (current?.model_name === payload.model_name
        || queue.some((p) => p.model_name === payload.model_name))) {
      lastHandled = payload;
      return;
    }
    console.log('[ModelDownload] Model download required:', payload);
    lastHandled = payload;
    seenModels.add(payload.model_name);
    rememberedInfo[payload.model_name] = payload;
    // The confirm carries no choice: the backend runs the last one asked, so an older
    // Strata model request still waiting for an answer gives way to this one.
    queue = [...withoutSupersededStrataModel(queue, payload), payload];
    if (isStrataModel && current?.model_name === STRATA_MODEL_DOWNLOAD && !isDownloadingModel) {
      current = null;
      showModelDownloadDialog = false;
    }
  });

  // Show one dialog at a time
  $effect(() => {
    if (!current && queue.length > 0) {
      current = queue[0];
      queue = queue.slice(1);
      showModelDownloadDialog = true;
      isDownloadingModel = false;
    }
  });

  // Only the event is tracked: reading runningModels tracked re-ran this with the old event when a finished
  // download left the list, and put it back as a notice stuck on «Starting…» (Anti, team chat 759).
  $effect(() => {
    const payload = $modelDownloadStarted;
    if (payload) untrack(() => recordStarted(payload.model_name, !!payload.cancellable));
  });

  function recordStarted(modelName: string, cancellable: boolean = false) {
    console.log('[ModelDownload] Download started:', modelName);
    cancellableMap = { ...cancellableMap, [modelName]: cancellable };
    // The open dialog turns to its progress only for its own download, not for another one starting.
    if (current?.model_name === modelName) isDownloadingModel = true;
    if (!runningModels.includes(modelName)) {
      runningModels = [...runningModels, modelName];
    }
  }

  // A finished download's started event is done with (get_state reads it as «downloading»).
  function clearStarted(modelName: string) {
    if (get(modelDownloadStarted)?.model_name === modelName) modelDownloadStarted.set(null);
  }

  // Only the event is tracked: the effect writes progressMap and runningModels, and reading them tracked
  // re-ran it on its own write until Svelte stopped it (effect_update_depth_exceeded), so the bar stayed
  // empty (THE-DOWNLOAD-NOTICE-NEVER-SHOWS-A-PERCENT-BECAUSE-ITS-PROGRESS-EFFECT-LOOPS-ON-ITS-OWN-WRITE).
  $effect(() => {
    const payload = $modelDownloadProgress;
    if (payload) untrack(() => recordProgress(payload));
  });

  function recordProgress(payload: ModelDownloadProgressEvent) {
    progressMap = { ...progressMap, [payload.model_name]: payload };
    rateMap = { ...rateMap, [payload.model_name]: rateAfter(rateMap[payload.model_name], Date.now(), payload) };
    if (!runningModels.includes(payload.model_name)) {
      runningModels = [...runningModels, payload.model_name];
    }
  }

  // The name people see for a download: its display_name from the request or the status, else the key.
  function shownName(modelName: string): string {
    return rememberedInfo[modelName]?.display_name || statusMap[modelName]?.display_name || modelName;
  }

  function finishRunning(modelName: string) {
    runningModels = runningModels.filter((n) => n !== modelName);
    const { [modelName]: _done, ...rest } = progressMap;
    progressMap = rest;
    const { [modelName]: _rate, ...rates } = rateMap;
    rateMap = rates;
    // Called from effects: the read and the write stay out of their tracking (see the effects below).
    untrack(() => {
      const { [modelName]: _can, ...cans } = cancellableMap;
      cancellableMap = cans;
      const { [modelName]: _cancelling, ...rest2 } = cancellingMap;
      cancellingMap = rest2;
    });
  }

  // Close dialog and show success toast when download completes
  $effect(() => {
    const payload = $modelDownloadCompleted;
    if (payload) {
      console.log('[ModelDownload] Download completed:', payload);
      const info = rememberedInfo[payload.model_name];
      if (current?.model_name === payload.model_name) isDownloadingModel = false;
      finishRunning(payload.model_name);
      clearStarted(payload.model_name);
      if (current?.model_name === payload.model_name) {
        showModelDownloadDialog = false;
        current = null;
      }
      if (isOptionalExtraDownload(payload.model_name)) {
        // Not a toast: the restart is still to do, so the notice stays until dismissed.
        if (!restartNeeded.includes(payload.model_name)) restartNeeded = [...restartNeeded, payload.model_name];
        extraNotices = extraNotices.filter((n) => n.extra !== payload.model_name);
      } else {
        modelDownloadToastMessage = completedToastText(
          { purpose: info?.purpose ?? '', strata_model: info?.strata_model, display_name: shownName(payload.model_name) },
          payload,
        );
        modelDownloadToastType = 'info';
        modelDownloadToastCommand = null;
        showModelDownloadToast = true;
      }
      modelDownloadCompleted.set(null);
      refreshStatus();
    }
  });

  // Show error toast when download fails (dialog stays open for a retry)
  $effect(() => {
    const payload = $modelDownloadFailed;
    if (payload) {
      if (payload.cancelled) console.log('[ModelDownload] Download cancelled:', payload.model_name);
      else console.error('[ModelDownload] Download failed:', payload);
      if (current?.model_name === payload.model_name) isDownloadingModel = false;
      finishRunning(payload.model_name);
      clearStarted(payload.model_name);
      if (payload.cancelled) {
        // The person stopped it: no notice asks again in this session (its engine settings row still offers
        // Download; Mike, 2026-12-19: the notice after a Cancel hung on).
        untrack(() => { quietModels = [...quietModels.filter((n) => n !== payload.model_name), payload.model_name]; });
        if (current?.model_name === payload.model_name) {
          showModelDownloadDialog = false;
          current = null;
        }
      }
      const notice = noticeForFailedEvent(payload);
      if (notice) {
        // A missing extra, or its own install that failed: a notice that offers Install (again)
        // with the terminal command, kept until acted on.
        extraNotices = [...extraNotices.filter((n) => n.extra !== notice.extra), notice];
      } else {
        const toast = modelDownloadFailedToast(payload, shownName(payload.model_name));
        modelDownloadToastMessage = toast.message;
        modelDownloadToastType = toast.type;
        modelDownloadToastCommand = toast.command;
        showModelDownloadToast = true;
      }
      modelDownloadFailed.set(null);
      refreshStatus();
    }
  });

  // ---------------------------------------------------------------------------
  // Handlers
  // ---------------------------------------------------------------------------

  function handleModelDownload(event: CustomEvent) {
    if (!current) return;
    // Fire-and-forget: the backend downloads in a thread pool; the started/
    // completed/failed effects above drive the UI. No blocking await.
    const providerAlias = event.detail?.provider_alias ?? current.provider_alias ?? undefined;
    isDownloadingModel = true;
    downloadModel(current.model_name, providerAlias, sendCommand);
  }

  // "Not now" (remember=false) or "Don't remind me" (remember=true), both
  // dispatched by the dialog's decline buttons.
  function handleModelDecline(event: CustomEvent) {
    if (!current) return;
    const remember = !!event.detail?.remember;
    declineModelDownload(current.model_name, remember, sendCommand).then(refreshStatus);
    showModelDownloadDialog = false;
    current = null;
  }

  // Esc/X: same as "not now" but sends nothing — the backend already treats
  // silence as not-persisted (only remember=true is ever written to disk),
  // so there is nothing useful to tell it. Next start (or "ask again") asks
  // once more.
  function handleModelClose() {
    console.log(isDownloadingModel
      ? '[ModelDownload] Dialog hidden; the download continues'
      : '[ModelDownload] Dialog dismissed without a decision');
    showModelDownloadDialog = false;
    isDownloadingModel = false;
    current = null;
    refreshStatus();
  }

  // Show on a running download's notice: its dialog again, with the progress (only for a download asked
  // for in this UI session: after a reconnect there is no request to show).
  function showDownload(modelName: string) {
    const payload = rememberedInfo[modelName];
    if (!payload) return;
    current = payload;
    isDownloadingModel = true;
    showModelDownloadDialog = true;
  }

  function clearCancelling(modelName: string) {
    const { [modelName]: _cancelling, ...rest } = cancellingMap;
    cancellingMap = rest;
  }

  // Cancel on the dialog or a running notice: the backend stops the download at its next chunk and
  // answers with model_download_failed (cancelled), which the effect above turns into the closed dialog.
  async function handleCancel(modelName: string) {
    if (cancellingMap[modelName]) return;   // a second press would only be told "nothing to cancel"
    cancellingMap = { ...cancellingMap, [modelName]: true };
    try {
      const answer = await cancelModelDownload(modelName, sendCommand);
      // No answer (the socket was down): nothing was asked, so the button comes back (Anti, team chat 819).
      if (!answer) clearCancelling(modelName);
      else if (answer.cancelled === false) {
        modelDownloadToastMessage = `Not cancelled: ${answer.reason ?? 'nothing to cancel'}`;
        modelDownloadToastType = 'warning';
        modelDownloadToastCommand = null;
        showModelDownloadToast = true;
        refreshStatus();
        clearCancelling(modelName);
      }
    } catch (e) {
      console.error('[ModelDownload] cancel_model_download failed:', e);
      clearCancelling(modelName);
    }
  }

  // "Ask again" — declined or missing, the backend asks again (it clears a decline first), so the dialog
  // carries what is missing now and works after a reload, when this UI holds no request (Anti, team chat 759).
  // The request remembered here is the fallback for a model the backend has no request for.
  async function handleAskAgain(modelName: string) {
    if (isOptionalExtraDownload(modelName)) {
      // Through the Install command, so DPC checks again that it can run uv here.
      // A notice already on screen for it keeps its text and command if the press fails.
      handleInstallExtra(noticeForAskAgain(modelName, extraNotices));
      return;
    }
    seenModels.delete(modelName);
    let reAsked = false;
    try {
      reAsked = !!(await resetModelDownloadDecline(modelName, sendCommand))?.re_asked;
    } catch (e) {
      console.error('[ModelDownload] reset_model_download_decline failed:', e);
    }
    await refreshStatus();
    const payload = rememberedInfo[modelName];
    if (!reAsked && payload && statusMap[modelName]?.state === 'missing'
        && !queue.some((p) => p.model_name === modelName) && current?.model_name !== modelName) {
      queue = [...queue, payload];
    }
  }

  // Install on a missing-extra notice: the consent dialog follows, or the notice keeps the
  // reason DPC gave and the terminal command.
  async function handleInstallExtra(notice: OptionalExtraNotice) {
    // The command runs a dry run and a size read, which take a while: a second press meanwhile
    // would send a second dry run.
    if (installingExtras.includes(notice.extra)) return;
    installingExtras = [...installingExtras, notice.extra];
    seenModels.delete(notice.extra);
    let answer = null;
    try {
      answer = await installOptionalExtra(notice.extra, sendCommand);
    } catch (e) {
      console.error('[ModelDownload] install_optional_extra failed:', e);
    } finally {
      installingExtras = installingExtras.filter((x) => x !== notice.extra);
    }
    const next = noticeAfterInstallAnswer(notice, answer);
    const rest = extraNotices.filter((n) => n.extra !== notice.extra);
    extraNotices = next ? [...rest, next] : rest;
    refreshStatus();
  }

  function dismissExtraNotice(extra: string) {
    extraNotices = extraNotices.filter((n) => n.extra !== extra);
  }

  // copyText falls back to execCommand when the webview refuses the clipboard API.
  async function copyCommand(command: string) {
    if (!command) return;
    const ok = await copyText(command);
    modelDownloadToastMessage = ok ? 'Command copied' : `Copy failed: select the command and copy it: ${command}`;
    modelDownloadToastType = ok ? 'info' : 'warning';
    modelDownloadToastCommand = null;
    showModelDownloadToast = true;
  }

  // Running downloads get a notice with a bar, except the one whose dialog is
  // open and already shows it.
  let visibleRunning = $derived(
    runningModels.filter((n) => !(showModelDownloadDialog && current?.model_name === n))
  );

  // Models worth a compact "ask again" notice: declined or missing, and not
  // already the one being shown or queued.
  // Downloads whose ask-again notice the person closed (✕) or cancelled, for this session.
  let quietModels = $state<string[]>([]);
  let askAgainModels = $derived(
    Object.entries(statusMap).filter(([name, entry]) =>
      (entry.state === 'declined' || entry.state === 'missing') &&
      !quietModels.includes(name) &&
      name !== STRATA_MODEL_DOWNLOAD &&
      current?.model_name !== name &&
      !runningModels.includes(name) &&
      !queue.some((p) => p.model_name === name)
    )
  );
</script>

<!-- Model Download Dialog (generic, 2026-09-24) -->
<ModelDownloadDialog
  open={showModelDownloadDialog}
  modelName={current?.model_name || ''}
  displayName={current?.display_name || ''}
  source={current?.source || ''}
  purpose={current?.purpose || ''}
  consequenceIfDeclined={current?.consequence_if_declined || ''}
  sizeBytes={current?.size_bytes ?? null}
  sizeSource={current?.size_source ?? null}
  cachePath={current?.cache_path || ''}
  installedBytes={current?.installed_bytes ?? null}
  freeBytes={current?.free_bytes ?? null}
  sizeBytesMin={current?.size_bytes_min ?? null}
  installedBytesMin={current?.installed_bytes_min ?? null}
  providerAlias={current?.provider_alias ?? null}
  licence={current?.licence ?? null}
  missingFiles={current?.missing_files ?? []}
  downloading={isDownloadingModel}
  cancellable={current ? !!cancellableMap[current.model_name] : false}
  cancelling={current ? !!cancellingMap[current.model_name] : false}
  on:cancel={() => current && handleCancel(current.model_name)}
  progress={current ? (progressMap[current.model_name] ?? null) : null}
  rate={current ? (rateMap[current.model_name]?.rate ?? null) : null}
  on:download={handleModelDownload}
  on:decline={handleModelDecline}
  on:close={handleModelClose}
/>

<!-- Running downloads, shown whether or not the dialog is open, and ask-again
     notices for models the user declined or never decided on -->
{#if askAgainModels.length > 0 || visibleRunning.length > 0 || extraNotices.length > 0 || restartNeeded.length > 0}
  <div class="model-download-notices">
    {#each restartNeeded as extra (extra)}
      <div class="model-download-notice restart" data-extra-restart>
        <span class="notice-text">{restartText(extra)}</span>
        <button class="notice-action" onclick={() => { restartNeeded = restartNeeded.filter((x) => x !== extra); }} aria-label="Dismiss">✕</button>
      </div>
    {/each}
    {#each extraNotices as notice (notice.extra)}
      <div class="model-download-notice extra" data-extra-notice>
        <span class="notice-text">
          {notice.text}
          {#if notice.reason}<span class="notice-reason">{notice.reason}</span>{/if}
        </span>
        <span class="notice-buttons">
          {#if notice.installable}
            <button class="notice-action" disabled={installingExtras.includes(notice.extra)} onclick={() => handleInstallExtra(notice)}>{installingExtras.includes(notice.extra) ? 'Checking…' : 'Install…'}</button>
          {/if}
          {#if notice.command}
            <button class="notice-action" title={notice.command} onclick={() => copyCommand(notice.command)}>Copy command</button>
          {/if}
          <button class="notice-action" onclick={() => dismissExtraNotice(notice.extra)} aria-label="Dismiss">✕</button>
        </span>
      </div>
    {/each}
    {#if visibleRunning.length > 0}
      {#each visibleRunning as name (name)}
        {@const p = progressMap[name]}
        {@const line = stateLine(p, rateMap[name]?.rate ?? null)}
        <div class="model-download-notice running" class:warn={line.tone === 'warn'} data-download-notice>
          <div class="notice-top">
            <span class="notice-text"><strong>{shownName(name)}</strong></span>
            <span class="notice-links">
              {#if cancellableMap[name]}<button type="button" class="notice-link" data-cancel-download disabled={!!cancellingMap[name]} onclick={() => handleCancel(name)}>{cancellingMap[name] ? 'Cancelling…' : 'Cancel'}</button>{/if}
              {#if rememberedInfo[name]}<button type="button" class="notice-link" onclick={() => showDownload(name)}>Show</button>{/if}
            </span>
          </div>
          <div class="notice-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow={p?.progress_percent ?? undefined}>
            <div class="notice-fill" class:indeterminate={line.indeterminate} style="width: {line.indeterminate ? 30 : p?.progress_percent ?? 0}%"></div>
          </div>
          <span class="notice-state">{line.text}</span>
        </div>
      {/each}
    {/if}
    {#each askAgainModels as [name, entry] (name)}
      {@const partly = missingFilesText(entry.missing_files, entry.file_count)}
      <div class="model-download-notice" class:incomplete={!!partly}>
        <span class="notice-text">
          {#if partly}
            <strong>{shownName(name)}</strong>: {partly}
          {:else if entry.display_name}
            <!-- A named package: its name says what it is; the purpose with its VRAM note was a paragraph here. -->
            <strong>{shownName(name)}</strong> not downloaded
          {:else}
            {rememberedInfo[name]?.purpose || 'A feature'} is off: <strong>{shownName(name)}</strong> not downloaded
          {/if}
        </span>
        <span class="notice-buttons">
          <button type="button" class="notice-action" disabled={installingExtras.includes(name)} onclick={() => handleAskAgain(name)}>
            {partly ? `Download ${formatSize(missingBytes(entry.missing_files))}` : 'Download…'}
          </button>
          <button type="button" class="notice-action" aria-label="Dismiss" title="Hide this notice for now"
            onclick={() => { quietModels = [...quietModels, name]; }}>✕</button>
        </span>
      </div>
    {/each}
  </div>
{/if}

<!-- Model Download Toast (v0.13.5) -->
{#if showModelDownloadToast}
  <Toast
    message={modelDownloadToastMessage}
    type={modelDownloadToastType}
    duration={modelDownloadToastType === 'error' || modelDownloadToastCommand ? 10000 : 5000}
    dismissible={true}
    onClick={modelDownloadToastCommand
      ? () => { copyCommand(modelDownloadToastCommand ?? ''); }
      : null}
    onDismiss={() => {
      showModelDownloadToast = false;
      modelDownloadToastMessage = '';
    }}
  />
{/if}

<style>
  .model-download-notices {
    position: fixed;
    bottom: 16px;
    left: 16px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    z-index: 900;
    max-width: 360px;
  }

  .model-download-notice {
    background: #2a2a2a;
    border: 1px solid #3c3c3c;
    border-left: 3px solid #ffa500;
    border-radius: 4px;
    padding: 8px 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    font-size: 0.85rem;
    color: #d0d0d0;
  }

  .notice-text strong {
    color: #4a9eff;
  }

  .model-download-notice.running {
    flex-direction: column;
    align-items: stretch;
    border-left-color: #4a9eff;
  }

  .notice-bar {
    height: 6px;
    background: #3c3c3c;
    border-radius: 3px;
    overflow: hidden;
  }

  .notice-fill {
    height: 100%;
    background: #4a9eff;
    transition: width 0.4s ease;
  }

  .notice-fill.indeterminate {
    animation: notice-slide 1.4s ease-in-out infinite;
  }

  /* The bar is 30% wide: moved by its own width, from just left of the box to just right of it.
     A transform needs no new layout on every frame, a margin does. */
  @keyframes notice-slide {
    0% { transform: translateX(-100%); }
    100% { transform: translateX(334%); }
  }

  .model-download-notice.running.warn {
    border-left-color: #e2c08d;
  }

  .model-download-notice.running.warn .notice-fill {
    background: #e2c08d;
  }

  .model-download-notice.incomplete {
    border-left-color: #e2c08d;
  }

  .notice-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
  }

  .notice-state {
    color: #9a9ea6;
    font-size: 0.8rem;
  }

  .notice-links {
    display: flex;
    gap: 10px;
  }

  .notice-link {
    background: transparent;
    border: none;
    color: #4a9eff;
    font-size: 0.8rem;
    cursor: pointer;
    padding: 0;
  }

  .notice-action {
    background: transparent;
    border: 1px solid #4a9eff;
    color: #4a9eff;
    border-radius: 4px;
    padding: 4px 10px;
    font-size: 0.8rem;
    cursor: pointer;
    white-space: nowrap;
  }

  .notice-reason {
    display: block;
    margin-top: 4px;
    color: #b0b0b0;
    font-size: 0.8rem;
  }

  .notice-buttons {
    display: flex;
    gap: 6px;
    flex-shrink: 0;
  }

  .model-download-notice.restart {
    border-left-color: #28a745;
  }

  .notice-action:not(:disabled):hover {
    background: #4a9eff;
    color: white;
  }

  .notice-action:disabled {
    opacity: 0.6;
    cursor: default;
  }
</style>
