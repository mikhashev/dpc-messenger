<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { spaceVerdict } from '$lib/utils/downloadSpace';
  import { modelTableSizeText, modelTableSpaceText, strataModelExtrasLine } from '$lib/utils/strataModelDownload';
  import { logAction } from '$lib/utils/actionLog';
  import { licenceText, licenceUrl } from '$lib/utils/downloadLicence';
  import { optionalExtraLine } from '$lib/utils/optionalExtraDownload';
  import type { DownloadLicence } from '$lib/types';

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
  export let downloading: boolean = false;
  // From model_download_progress; null until the first report arrives.
  export let progressPercent: number | null = null;
  export let bytesDone: number | null = null;
  export let totalBytes: number | null = null;

  const dispatch = createEventDispatcher();

  const gb = (n: number) => (n / 1e9).toFixed(2);
  $: progressText = bytesDone == null
    ? ''
    : totalBytes
      ? `${gb(bytesDone)} of ${gb(totalBytes)} GB`
      : `${gb(bytesDone)} GB so far`;

  $: sizeText = sizeBytes == null
    ? 'Size unknown'
    : sizeSource === 'model_table'
      ? modelTableSizeText(sizeBytes)
    : sizeSource === 'package_max'
      ? `up to ~${(sizeBytes / 1e9).toFixed(1)} GB (the exact size depends on this machine's card)`
      : `~${(sizeBytes / 1e9).toFixed(1)}GB${sizeSource === 'hf_api' ? ' (approximate, from Hugging Face)' : ''}`;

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
    sizeBytes != null ? (sizeSource === 'model_table' ? modelTableSpaceText(sizeBytes) : `downloads ${upTo}~${gb(sizeBytes)} GB`) : null,
    installedBytes != null ? `occupies ${upTo}~${gb(installedBytes)} GB` : null,
    freeBytes != null ? `${gb(freeBytes)} GB free on ${volume}` : 'free space not checked'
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
</script>

{#if open}
  <div class="modal-overlay" role="presentation">
    <div class="modal" role="dialog" aria-labelledby="dialog-title" tabindex="-1">
      <div class="modal-header">
        <h2 id="dialog-title">📥 Download Required</h2>
        <button class="btn-close" on:click={handleClose} aria-label={downloading ? 'Hide (the download continues)' : 'Close'} title={downloading ? 'Hide — the download continues in the background' : 'Close'}>✕</button>
      </div>

      <div class="modal-body">
        <!-- Model Info -->
        <div class="section">
          <p class="model-message">
            <strong>{displayName || modelName}</strong> is not on this machine yet.
          </p>
          {#if purpose}
            <p class="model-details">
              It is required for: {purpose}. Would you like to download it now?
            </p>
          {/if}
          {#if consequenceIfDeclined}
            <p class="model-details">{consequenceIfDeclined}</p>
          {/if}
        </div>

        <!-- Download Size Info -->
        <div class="section info-box">
          {#if source}
            <p><strong>Source:</strong> {source}</p>
          {/if}
          <p><strong>Download Size:</strong> {sizeText}</p>
          {#if extrasLine}
            <p class="space-warning">{extrasLine}</p>
          {/if}
          {#if extraInstallLine}
            <p class="space-warning" data-extra-install-line>{extraInstallLine}</p>
          {/if}
          <p><strong>Cache Location:</strong> <code>{cachePath}</code></p>
          <p class:space-short={shortOfSpace}><strong>Disk Space:</strong> {spaceText}{shortOfSpace ? ' — not enough; free some space first' : ''}</p>
          {#if verdict === 'may_not_fit'}
            <p class="space-warning">May not fit: depends on the package the updater picks for this machine's card. If it does not, the install stops after its first part has downloaded.</p>
          {/if}
          {#if providerAlias}
            <p><strong>Provider:</strong> {providerAlias}</p>
          {/if}
          {#if licenceLine}
            <p class="licence-line" data-download-licence><strong>Licence:</strong> {licenceLine}{#if licenceLink} — <a href={licenceLink} target="_blank" rel="noopener noreferrer">licence text</a>{/if}</p>
          {/if}
        </div>

        <!-- Instructions -->
        <div class="section instructions">
          <p><strong>What happens next:</strong></p>
          <ul>
            <li>It will be downloaded to the location above (may take a few minutes)</li>
            <li>After download, it is kept there for offline use</li>
            <li>You only need to download once</li>
          </ul>
        </div>

        <!-- Download Progress (if downloading) -->
        {#if downloading}
          <div class="section progress-section">
            <p class="downloading-text">⏳ Downloading{progressPercent != null ? ` — ${progressPercent.toFixed(0)}%` : '...'}</p>
            <div class="progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow={progressPercent ?? undefined}>
              <div class="progress-fill" class:indeterminate={progressPercent == null} style="width: {progressPercent ?? 100}%"></div>
            </div>
            {#if progressText}<p class="downloading-note">{progressText}</p>{/if}
            <p class="downloading-note">It runs in the background: you can close this window and keep working.</p>
          </div>
        {/if}
      </div>

      <div class="modal-footer">
        <button
          class="btn-remind"
          on:click={handleDontRemind}
          disabled={downloading}
        >
          Don't remind me
        </button>
        <button
          class="btn-cancel"
          on:click={handleNotNow}
          disabled={downloading}
        >
          Not now
        </button>
        <button
          class="btn-download"
          on:click={handleDownload}
          disabled={downloading || shortOfSpace}
        >
          {downloading ? '⏳ Downloading...' : '📥 Download'}
        </button>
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
    align-items: center;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.25rem;
    color: #e0e0e0;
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

  .section {
    margin-bottom: 16px;
  }

  .model-message {
    font-size: 1.1rem;
    color: #e0e0e0;
    margin-bottom: 8px;
  }

  .model-message strong {
    color: #4a9eff;
  }

  .model-details {
    color: #b0b0b0;
    font-size: 0.95rem;
    margin: 0 0 6px 0;
  }

  .info-box {
    background: #2a2a2a;
    border: 1px solid #3c3c3c;
    border-radius: 4px;
    padding: 12px;
  }

  .info-box p {
    margin: 6px 0;
    color: #d0d0d0;
    font-size: 0.9rem;
  }

  .info-box .space-short {
    color: #f48771;
  }

  .info-box .space-warning {
    color: #e2c08d;
  }

  .info-box .licence-line {
    color: #e2c08d;
  }

  .info-box .licence-line a {
    color: #4a9eff;
  }

  .info-box code {
    background: #1a1a1a;
    padding: 2px 6px;
    border-radius: 3px;
    font-family: 'Courier New', monospace;
    font-size: 0.85rem;
    color: #7ec699;
  }

  .instructions {
    background: #2a2a2a;
    border-left: 3px solid #4a9eff;
    padding: 12px;
    border-radius: 4px;
  }

  .instructions p {
    margin: 0 0 8px 0;
    color: #d0d0d0;
    font-size: 0.9rem;
  }

  .instructions ul {
    margin: 8px 0 0 0;
    padding-left: 20px;
    color: #b0b0b0;
    font-size: 0.9rem;
  }

  .instructions li {
    margin-bottom: 6px;
  }

  .progress-section {
    background: #2a2a2a;
    border-left: 3px solid #ffa500;
    padding: 12px;
    border-radius: 4px;
    text-align: center;
  }

  .downloading-text {
    margin: 0 0 8px 0;
    color: #ffa500;
    font-size: 1rem;
    font-weight: 500;
  }

  .downloading-note {
    margin: 0;
    color: #b0b0b0;
    font-size: 0.85rem;
  }

  .progress-bar {
    height: 8px;
    background: #3c3c3c;
    border-radius: 4px;
    overflow: hidden;
    margin: 0 0 8px 0;
  }

  .progress-fill {
    height: 100%;
    background: #4a9eff;
    transition: width 0.4s ease;
  }

  .progress-fill.indeterminate {
    opacity: 0.35;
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
