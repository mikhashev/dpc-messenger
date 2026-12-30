<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { spaceVerdict } from '$lib/utils/downloadSpace';
  import { modelTableSizeText, modelTableSpaceText, strataModelExtrasLine } from '$lib/utils/strataModelDownload';
  import { logAction } from '$lib/utils/actionLog';
  import { licenceText, licenceUrl } from '$lib/utils/downloadLicence';
  import { optionalExtraLine } from '$lib/utils/optionalExtraDownload';
  import { fileHeading, filesHeading, formatSize, stateLine, type MissingFile } from '$lib/utils/downloadProgress';
  import type { DownloadLicence, ModelDownloadProgressEvent } from '$lib/types';

  // Props — generic across any download (Whisper, bge-m3, the Camoufox
  // browser binary, ...), so no text below names one source. No numeric
  // size default: size_bytes null means "unknown", shown as such rather
  // than guessed.
  export let open: boolean = false;
  export let modelName: string = '';
  // What is shown instead of modelName, which stays the key, and where the files come from (a music
  // engine's model files, Mike's call, team chat 742); empty: modelName is shown and no source line.
  export let displayName: string = '';
  export let source: string = '';
  export let purpose: string = '';
  export let consequenceIfDeclined: string = '';
  export let sizeBytes: number | null = null;
  // 'package_max': sizeBytes and installedBytes are upper bounds; 'package': exact.
  // 'model_table': Strata's rounded figure for a Strata model, shown "about".
  export let sizeSource: 'measured' | 'hf_api' | 'package_max' | 'package' | 'model_table' | null = null;
  export let cachePath: string = '';
  // Bytes it occupies once unpacked; null = not stated (never read as 0).
  export let installedBytes: number | null = null;
  // Free bytes on cachePath's volume; null = not checked.
  export let freeBytes: number | null = null;
  // For 'package_max': the smallest variant's figures; null otherwise.
  export let sizeBytesMin: number | null = null;
  export let installedBytesMin: number | null = null;
  export let providerAlias: string | null = null;
  // The weights' licence, shown before the person agrees; null = the download states none,
  // and the dialog shows no licence line.
  export let licence: DownloadLicence | null = null;
  // The files this download brings, with their sizes (a music engine's model files); empty: no list.
  export let missingFiles: MissingFile[] = [];
  export let downloading: boolean = false;
  // The running download can be stopped (the backend says so in model_download_started): Cancel shows.
  export let cancellable: boolean = false;
  // Cancel was pressed and the download has not stopped yet: the button reads "Cancelling…" and is disabled.
  export let cancelling: boolean = false;
  // The latest model_download_progress for it, null until the first one; and its speed in bytes/s.
  export let progress: ModelDownloadProgressEvent | null = null;
  export let rate: number | null = null;

  const dispatch = createEventDispatcher();

  // A size as formatSize writes it, so a 1.4 KB file does not read as ~0.00 GB; '~' unless the size is exact. No
  // size_source means exact: a download module whose size is not states how (model_download_service._OTHER_DOWNLOADS).
  $: exact = sizeSource == null || sizeSource === 'package';
  $: about = (n: number) => `${exact ? '' : '~'}${formatSize(n)}`;
  $: shownName = displayName || modelName;
  $: state = stateLine(progress, rate);
  $: heading = fileHeading(progress);
  $: bytesLine = progress && progress.total_bytes
    ? `${formatSize(progress.bytes_done)} of ${formatSize(progress.total_bytes)}`
    : '';
  $: filesLine = filesHeading(missingFiles, source);

  $: sizeText = sizeBytes == null
    ? 'Size unknown'
    : sizeSource === 'model_table'
      ? modelTableSizeText(sizeBytes)
    : sizeSource === 'package_max'
      ? `up to ~${(sizeBytes / 1e9).toFixed(1)} GB (the exact size depends on this machine's card)`
      : `${about(sizeBytes)}${sizeSource === 'hf_api' ? ' (approximate, from Hugging Face)' : ''}`;

  // The backend's space rule, said first (downloadSpace.ts): with 'package_max'
  // only the smallest variant refuses and the largest warns.
  $: verdict = spaceVerdict(freeBytes, sizeBytes, installedBytes, sizeBytesMin, installedBytesMin);
  $: volume = (cachePath.match(/^[A-Za-z]:/) || [cachePath])[0];
  $: shortOfSpace = verdict === 'short';
  $: upTo = sizeSource === 'package_max' ? 'up to ' : '';
  $: extrasLine = strataModelExtrasLine(modelName);
  // An optional extra installs packages and needs a restart: said beside the size.
  $: extraInstallLine = optionalExtraLine(modelName);
  $: licenceLine = licenceText(licence);
  $: licenceLink = licenceUrl(licence);
  $: spaceText = [
    sizeBytes != null ? (sizeSource === 'model_table' ? modelTableSpaceText(sizeBytes) : `downloads ${upTo}${about(sizeBytes)}`) : null,
    installedBytes != null ? `occupies ${upTo}${about(installedBytes)}` : null,
    freeBytes != null ? `${formatSize(freeBytes)} free on ${volume}` : 'free space not checked'
  ].filter(Boolean).join(', ');

  function handleDownload(event?: Event) {
    logAction('approve', modelName || 'model_download', event);
    dispatch('download', {
      provider_alias: providerAlias
    });
  }

  function handleNotNow(event?: Event) {
    logAction('reject', modelName || 'model_download', event, 'not_now');
    dispatch('decline', { remember: false });
  }

  function handleCancelDownload(event?: Event) {
    logAction('reject', modelName || 'model_download', event, 'cancel_download');
    dispatch('cancel');
  }

  function handleDontRemind(event?: Event) {
    logAction('reject', modelName || 'model_download', event, 'dont_remind');
    dispatch('decline', { remember: true });
  }

  // Esc/X closes the dialog with "not now" semantics, but sends nothing to
  // the backend — silence is already treated as not-persisted (only
  // remember=true is written to config.ini), so there's nothing to tell it.
  function handleClose() {
    dispatch('close');
  }

  // Esc and a click outside hide it as ✕ does (while it downloads, Hide says the same in words).
  function onKeydown(event: KeyboardEvent) {
    if (open && event.key === 'Escape') handleClose();
  }

  function onOverlayClick(event: MouseEvent) {
    if (event.target === event.currentTarget) handleClose();
  }
</script>

<svelte:window on:keydown={onKeydown} />

{#if open}
  <!-- svelte-ignore a11y_click_events_have_key_events -->
  <div class="modal-overlay" role="presentation" on:click={onOverlayClick}>
    <div class="modal" role="dialog" aria-modal="true" aria-labelledby="dialog-title" tabindex="-1">
      <div class="modal-header">
        <div>
          <h2 id="dialog-title">{downloading ? 'Downloading' : 'Download'} {shownName}</h2>
          <p class="sub">{sizeText}</p>
        </div>
        <button class="btn-close" on:click={handleClose} aria-label={downloading ? 'Hide (the download continues)' : 'Close'} title={downloading ? 'Hide — the download continues in the background' : 'Close'}>✕</button>
      </div>

      <div class="modal-body">
        {#if purpose}<p class="purpose">Needed for: {purpose}.</p>{/if}
        {#if downloading}
          <div class="progress-section" data-download-progress>
            {#if heading}<div class="progress-line"><span>{heading}</span></div>{/if}
            <div class="progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow={progress?.progress_percent ?? undefined}>
              <div class="progress-fill" class:indeterminate={state.indeterminate} class:warn={state.tone === 'warn'} style="width: {state.indeterminate ? 30 : progress?.progress_percent ?? 0}%"></div>
            </div>
            <div class="progress-line"><span class="muted" class:warn-text={state.tone === 'warn'}>{state.text}</span><span class="muted">{bytesLine}</span></div>
            <p class="caption">It keeps going when this window is hidden; a notice at the bottom left shows it.</p>
          </div>
        {:else}
          {#if consequenceIfDeclined}<p class="consequence">{consequenceIfDeclined}</p>{/if}
        {/if}

        <dl class="facts">
          <dt>Folder</dt><dd><code>{cachePath}</code></dd>
          <dt>Disk</dt><dd class:space-short={shortOfSpace}>{spaceText}{shortOfSpace ? ' — not enough; free some space first' : ''}</dd>
          {#if providerAlias}<dt>Provider</dt><dd>{providerAlias}</dd>{/if}
          {#if licenceLine}
            <dt>Licence</dt><dd class="licence-line" data-download-licence>{licenceLine}{#if licenceLink}&nbsp;— <a href={licenceLink} target="_blank" rel="noopener noreferrer">licence text</a>{/if}</dd>
          {/if}
        </dl>
        {#if extrasLine}<p class="space-warning">{extrasLine}</p>{/if}
        {#if extraInstallLine}<p class="space-warning" data-extra-install-line>{extraInstallLine}</p>{/if}
        {#if verdict === 'may_not_fit'}
          <p class="space-warning">May not fit: depends on the package the updater picks for this machine's card. If it does not, the install stops after its first part has downloaded.</p>
        {/if}
        {#if filesLine}
          <details class="files" data-download-files>
            <summary>{filesLine}</summary>
            <ul>{#each missingFiles as f (f.name)}<li>{f.name} — {formatSize(f.size_bytes)}</li>{/each}</ul>
          </details>
        {:else if source}
          <p class="caption">From {source}</p>
        {/if}
      </div>

      <div class="modal-footer">
        {#if downloading}
          {#if cancellable}
            <button type="button" class="btn-cancel" data-cancel-download disabled={cancelling} on:click={handleCancelDownload}>{cancelling ? 'Cancelling…' : 'Cancel'}</button>
          {/if}
          <button class="btn-download" on:click={handleClose}>Hide</button>
        {:else}
          <button class="btn-remind" on:click={handleDontRemind}>Don't remind me</button>
          <button class="btn-cancel" on:click={handleNotNow}>Not now</button>
          <button class="btn-download" on:click={handleDownload} disabled={shortOfSpace}>Download</button>
        {/if}
      </div>
    </div>
  </div>
{/if}

<style>
  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.7);
    display: flex;
    justify-content: center;
    align-items: center;
    z-index: 1000;
  }

  .modal {
    background: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 8px;
    width: 90%;
    max-width: 600px;
    max-height: 80vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.5);
  }

  .modal-header {
    padding: 16px 20px;
    border-bottom: 1px solid #3c3c3c;
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.15rem;
    color: #e0e0e0;
  }

  .sub {
    margin: 2px 0 0;
    color: #9a9ea6;
    font-size: 0.85rem;
  }

  .purpose {
    margin: 0 0 6px;
    color: #d0d0d0;
  }

  .consequence {
    margin: 0 0 12px;
    color: #9a9ea6;
    font-size: 0.9rem;
  }

  .facts {
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 4px 14px;
    background: #2a2a2a;
    border-radius: 6px;
    padding: 10px 12px;
    margin: 0 0 8px;
    font-size: 0.9rem;
    color: #d0d0d0;
  }

  .facts dt {
    color: #9a9ea6;
  }

  .facts dd {
    margin: 0;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .facts .space-short {
    color: #f48771;
  }

  .facts .licence-line {
    color: #e2c08d;
  }

  .facts a {
    color: #4a9eff;
  }

  .facts code {
    font-family: 'Courier New', monospace;
    font-size: 0.85rem;
    color: #7ec699;
  }

  .space-warning {
    color: #e2c08d;
    font-size: 0.85rem;
    margin: 4px 0;
  }

  .files {
    font-size: 0.85rem;
    color: #9a9ea6;
    margin-top: 6px;
  }

  .files summary {
    cursor: pointer;
  }

  .files ul {
    margin: 6px 0 0;
    padding-left: 18px;
    font-family: 'Courier New', monospace;
    font-size: 0.8rem;
  }

  .caption {
    margin: 6px 0 0;
    color: #9a9ea6;
    font-size: 0.82rem;
  }

  .progress-section {
    margin-bottom: 12px;
  }

  .progress-line {
    display: flex;
    justify-content: space-between;
    gap: 12px;
    font-size: 0.9rem;
    color: #d0d0d0;
  }

  .muted {
    color: #9a9ea6;
  }

  .warn-text {
    color: #e2c08d;
  }

  .btn-close {
    background: transparent;
    border: none;
    color: #b0b0b0;
    font-size: 1rem;
    cursor: pointer;
    padding: 4px 8px;
    border-radius: 4px;
  }

  .btn-close:hover:not(:disabled) {
    background: #2a2a2a;
    color: #e0e0e0;
  }

  .btn-close:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .modal-body {
    padding: 20px;
    overflow-y: auto;
    flex: 1;
  }



















  .progress-bar {
    height: 6px;
    background: #3c3c3c;
    border-radius: 3px;
    overflow: hidden;
    margin: 6px 0;
  }

  .progress-fill {
    height: 100%;
    background: #4a9eff;
    transition: width 0.4s ease;
  }

  .progress-fill.indeterminate {
    animation: slide 1.4s ease-in-out infinite;
  }

  .progress-fill.warn {
    background: #e2c08d;
  }

  /* The bar is 30% wide: moved by its own width, from just left of the box to just right of it.
     A transform needs no new layout on every frame, a margin does. */
  @keyframes slide {
    0% { transform: translateX(-100%); }
    100% { transform: translateX(334%); }
  }

  .modal-footer {
    padding: 16px 20px;
    border-top: 1px solid #3c3c3c;
    display: flex;
    justify-content: flex-end;
    gap: 12px;
  }

  .modal-footer button {
    padding: 8px 20px;
    border: none;
    border-radius: 4px;
    font-size: 0.95rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }

  .modal-footer button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .btn-download {
    background: #28a745;
    color: white;
  }

  .btn-download:hover:not(:disabled) {
    background: #218838;
  }

  .btn-cancel {
    background: #6c757d;
    color: white;
  }

  .btn-cancel:hover:not(:disabled) {
    background: #5a6268;
  }

  .btn-remind {
    background: transparent;
    color: #b0b0b0;
    border: 1px solid #3c3c3c;
  }

  .btn-remind:hover:not(:disabled) {
    background: #2a2a2a;
    color: #e0e0e0;
  }

  .modal-footer button:active:not(:disabled) {
    transform: scale(0.98);
  }
</style>
