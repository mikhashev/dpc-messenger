<!-- MusicSettings.svelte — every music setting, under the Music Player's gear (config-parity card, order 7). -->
<!--
  Four sections: Player (export folder, stream, library check), Engines (each engine's binary, folders,
  port, idle stop and device, the audio.cpp packages with their precisions and Download, the vocal
  separator, the job limits), Lyrics (Lyrics transcription, Auto-align, LRCLIB) and Describe (the
  provider). Nothing is saved by a button: a select or a checkbox saves as it changes, a text or number
  field when it loses focus, and a brief "Saved" appears beside it; a refusal shows beside the field
  and the field keeps what was typed.

  The form and the shared loaded copy are the music jobs service's (`saveMusicSettingsForm` sends only the
  keys that differ from the loaded copy). Each save sends only the keys changed since the last one, one
  save at a time (`createAutosave`), so an older value never lands after a newer one and a refused
  key does not hold the others back. The player opens this card; Create's "Engine settings…" opens it
  at Engines (`section` with a new `jump`).
-->

<script lang="ts">
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { get } from 'svelte/store';
  import { formatSize } from '$lib/utils/downloadProgress';
  import {
    audioCppPackageOffer,
    audioCppServerOffer,
    engineInstallOffer,
    packageStatusText,
    precisionChoiceText,
    precisionShown,
    AUDIOCPP_SERVER_MISSING_TEXT,
    type AudioCppPackage,
  } from '$lib/utils/musicCreate';
  import {
    installEngineModelFiles,
    loadMusicJobs,
    loadMusicSettings,
    musicJobs,
    musicSettings,
    saveMusicSettingsForm,
  } from '$lib/services/musicJobs';
  import {
    ENGINE_DEVICES,
    VOCAL_SEPARATOR_DEVICES,
    LYRICS_TRANSCRIBERS,
    YUE2_BACKBONES,
    emptyMusicSettings,
    type MusicSettings,
  } from '$lib/utils/musicSettings';
  import {
    SEPARATOR_DOWNLOAD_KEYS,
    audioCppDownloadKeys,
    AUDIOCPP_SERVER_DOWNLOAD_KEYS,
    commitsOnEnter,
    createAutosave,
    downloadState,
    fixFirstText,
    markSent,
    mergeLoaded,
    adoptSaved,
    type MusicSettingsSection,
  } from '$lib/utils/musicSettingsAutosave';

  let { section = null, jump = 0, onclose, onjumped }: {
    /** The section to scroll to when `jump` changes (and on the first draw). */
    section?: MusicSettingsSection | null;
    jump?: number;
    onclose?: () => void;
    /** The scroll to `section` is done: the opener may forget it. */
    onjumped?: () => void;
  } = $props();

  const SAVED_SHOWN_MS = 2500;

  let rootEl: HTMLElement | undefined = $state();
  let caps = $derived($musicJobs.capabilities);

  let settingsDraft = $state<MusicSettings>(emptyMusicSettings());
  /** The refusal each key got; a key with one keeps the form's value until it is saved. */
  let errors = $state<Record<string, string>>({});
  /** The keys whose "Saved" is showing. */
  let saved = $state<Record<string, boolean>>({});
  /** The warnings the save of each key answered with (`saveWarnings`): shown until the key is edited again. */
  let warnings = $state<Record<string, string[]>>({});
  /** The keys queued or in flight: a Download that depends on one waits. */
  let busyKeys = $state<string[]>([]);
  /** The keys whose follow-up reload of the jobs is still running (one entry per save; a Download that
   *  depends on one of them waits, an unrelated row does not). */
  let refreshingKeys = $state<string[]>([]);
  /** Refusals so far (Close stays open when one arrives while it saves). */
  let refusals = 0;
  let destroyed = false;
  /** The copy the form was last merged with: a form value that differs from it is an edit. */
  let lastLoaded: MusicSettings = emptyMusicSettings();
  const timers = new Map<string, ReturnType<typeof setTimeout>>();

  onMount(() => {
    void loadMusicSettings();
    void loadMusicJobs();
  });
  onDestroy(() => {
    // A field still focused when the card goes (a collapse, a WebKit Close) never got its change: send it now.
    // Its answer lands after the unmount and touches nothing here.
    destroyed = true;
    void autosave.flush();
    for (const t of timers.values()) clearTimeout(t);
    timers.clear();
  });

  $effect(() => {
    const loaded = $musicSettings;
    untrack(() => {
      settingsDraft = mergeLoaded(settingsDraft, loaded, new Set([...autosave.held(), ...Object.keys(errors)]), lastLoaded);
      lastLoaded = loaded;
    });
  });

  $effect(() => {
    jump;
    const target = section;
    if (!target) return;
    untrack(() => {
      void tick().then(() => {
        if (destroyed) return;
        const el = rootEl?.querySelector(`[data-settings-section="${target}"]`);
        // Scroll to the heading above the section, not to the section under it.
        const head = el?.previousElementSibling;
        (head?.classList.contains('section-head') ? head : el)?.scrollIntoView?.({ block: 'start' });
        onjumped?.();
      });
    });
  });

  function showSaved(keys: string[]) {
    if (destroyed) return;
    const next = { ...saved };
    for (const k of keys) {
      next[k] = true;
      clearTimeout(timers.get(k));
      timers.set(k, setTimeout(() => {
        const { [k]: _gone, ...rest } = saved;
        saved = rest;
        timers.delete(k);
      }, SAVED_SHOWN_MS));
    }
    saved = next;
  }

  function clearErrors(keys: string[]) {
    if (destroyed) return;
    const next = { ...errors };
    for (const k of keys) delete next[k];
    errors = next;
    const warned = { ...warnings };
    for (const k of keys) delete warned[k];
    warnings = warned;
    // A new edit ends the earlier "Saved" beside the key.
    const shown = { ...saved };
    for (const k of keys) {
      delete shown[k];
      clearTimeout(timers.get(k));
      timers.delete(k);
    }
    saved = shown;
  }

  const autosave = createAutosave({
    stored: () => get(musicSettings),
    form: () => $state.snapshot(settingsDraft) as MusicSettings,
    save: saveMusicSettingsForm,
    onSaving: () => {},
    onBusy: (keys) => { if (!destroyed) busyKeys = keys; },
    onSaved: (keys, sent, said) => {
      showSaved(keys);
      // The keys were written; what the core warned about stays beside them until they are edited again.
      if (!destroyed && said.length) {
        const next = { ...warnings };
        for (const k of keys) next[k] = said;
        warnings = next;
      }
      // The keys now stand at what was sent: a value put back before the load lands is an edit, not the old copy.
      lastLoaded = markSent(lastLoaded, sent, keys);
      // The core stores a value normalised (a path stripped): the form takes it, or Download would wait for ever.
      if (!destroyed) settingsDraft = adoptSaved(settingsDraft, get(musicSettings), sent, keys);
      // A package precision chosen anew changes what the engines can run and what Download fetches;
      // Download waits until this reload is done.
      if (destroyed) { void loadMusicJobs(); return; }
      refreshingKeys = [...refreshingKeys, ...keys];
      void loadMusicJobs().finally(() => {
        if (destroyed) return;
        const next = [...refreshingKeys];
        for (const k of keys) { const i = next.indexOf(k); if (i >= 0) next.splice(i, 1); }
        refreshingKeys = next;
      });
    },
    onRefused: (keys, message) => {
      refusals += 1;
      if (destroyed) return;
      const next = { ...errors };
      for (const k of keys) next[k] = message;
      errors = next;
    },
    onCleared: clearErrors,
  });

  /** A field changed: a select or checkbox as it is picked, a text or number field when it loses focus. */
  function commit(key: keyof MusicSettings) {
    void autosave.commit(key);
  }

  // Enter in a text or number field commits it (a field outside a form does not on every webview).
  function onRootKeydown(e: KeyboardEvent) {
    if (commitsOnEnter(e, e.target as HTMLInputElement | null)) (e.target as HTMLInputElement).blur();
  }

  // Close: a focused field's edit is sent first (WebKit does not blur it on a button click); the card stays
  // open when that save is refused, so the message is seen.
  export async function close() {
    const before = refusals;
    const asked = jump;
    await autosave.flush();
    // A refusal keeps the card open; so does a press of "Engine settings…" that came while the save ran.
    if (destroyed || refusals !== before || jump !== asked) return;
    onclose?.();
  }

  /** Whether a Download that depends on `keys` may run now (live, for a click) and what its cell shows. */
  function downloadOf(keys: readonly string[]) {
    return downloadState(keys, { held: new Set(busyKeys), refreshing: false, refreshingKeys, form: settingsDraft, stored: $musicSettings });
  }

  // -- the audio.cpp packages (ADR-058): each with its precision choice and, when the chosen one is
  // missing, its Download through the same consent dialog (size, free space, licence first).
  let acPackages = $derived<AudioCppPackage[]>(caps?.audiocpp?.packages ?? []);
  let acBinaryPresent = $derived(!!caps?.audiocpp?.install?.binary_present);
  // The server itself: its own Download, first, while it is missing (its packages wait for it).
  let acServer = $derived(audioCppServerOffer(caps));
  let acDownloadBusy = $state<string | null>(null);
  let acDownloadError = $state('');
  // The YuE2 rows share one precision setting: one choice cell spans them.
  let firstYue2 = $derived(acPackages.findIndex(p => p.family === 'yue2'));
  let yue2Rows = $derived(acPackages.filter(p => p.family === 'yue2').length);

  async function downloadAudioCppPackage(installKey: string, keys: readonly string[]) {
    if (downloadOf(keys) !== 'ready') return;
    acDownloadBusy = installKey;
    acDownloadError = '';
    try {
      const a = await installEngineModelFiles(installKey);
      if (!a.ok) acDownloadError = a.message;
    } finally {
      acDownloadBusy = null;
    }
  }

  // The precision shown in the form for a package ('' = the default, which the backend chose).
  function draftPrecision(pkg: AudioCppPackage): string {
    if (!pkg.setting) return '';   // one precision, nothing to choose
    if (pkg.family === 'mel_band_roformer') return settingsDraft.audiocpp_mel_band_roformer_precision ?? '';
    if (pkg.family === 'yue2') return settingsDraft.audiocpp_yue2_precision ?? '';
    if (pkg.family === 'qwen3_asr') return settingsDraft.audiocpp_qwen3_asr_precision ?? '';
    if (pkg.family === 'gigaam_asr') return settingsDraft.audiocpp_gigaam_asr_precision ?? '';
    if (pkg.family === 'ace_step') return settingsDraft.audiocpp_ace_step_precision ?? '';
    if (pkg.family === 'ace_music') return settingsDraft.audiocpp_ace_music_precision ?? '';
    return '';   // a family this form does not know has no draft value to read
  }

  // The vocal separator's model files (its own install line, beside its fields).
  let sepInstallBusy = $state(false);
  let sepInstallError = $state('');
  let vsEngine = $derived(caps?.vocal_separator ?? null);
  let vsInstallOffer = $derived(engineInstallOffer(vsEngine, vsEngine));

  async function installSeparatorModelFiles() {
    if (downloadOf(SEPARATOR_DOWNLOAD_KEYS) !== 'ready') return;
    sepInstallBusy = true;
    sepInstallError = '';
    try {
      const a = await installEngineModelFiles('vocal_separator');
      if (!a.ok) sepInstallError = a.message;
    } finally {
      sepInstallBusy = false;
    }
  }
</script>

{#snippet note(key: string)}
  {#if errors[key]}
    <span class="field-error" role="alert">{errors[key]}</span>
  {:else if warnings[key]?.length}
    <span class="warn-text" role="status" data-save-warning>Saved. {#each warnings[key] as w, i (i)}Warning: {w}. {/each}</span>
  {:else if saved[key]}
    <span class="saved" role="status">Saved</span>
  {/if}
{/snippet}

<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<section class="ms-root" aria-label="Music settings" bind:this={rootEl} data-music-settings onkeydown={onRootKeydown}>
  <div class="section-head">
    <span class="section-label">PLAYER</span>
    {#if onclose}
      <button type="button" class="small-btn" onclick={close} aria-label="Close the player settings">Close</button>
    {/if}
  </div>
  <div class="ms-section ms-player" data-settings-section="player">
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="mps-export-dir">Export folder</label>
        <input id="mps-export-dir" class="text-input" type="text" placeholder="(<DPC home>/exports/music)" bind:value={settingsDraft.export_dir} onchange={() => commit('export_dir')} />
        <span class="muted tiny">Where Export puts its MP3 and Opus copies. A full path, never a drive root; empty means the default folder. Applies at once.</span>
        {@render note('export_dir')}
      </div>
      <div class="field">
        <label class="field-label" for="mps-stream-port">Stream port</label>
        <input id="mps-stream-port" class="text-input" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.stream_port} onchange={() => commit('stream_port')} />
        <span class="muted tiny">The port on this computer the player reads tracks from. Applies after the next backend restart. Keep 9996: another port works only after the app itself is rebuilt.</span>
        {@render note('stream_port')}
      </div>
      <div class="field">
        <label class="field-label" for="mps-poll">Library check (seconds)</label>
        <input id="mps-poll" class="text-input" type="number" min="1" step="1" bind:value={settingsDraft.poll_interval_s} onchange={() => commit('poll_interval_s')} />
        <span class="muted tiny">How often the library looks for new files in its folders. Applies after the next backend restart.</span>
        {@render note('poll_interval_s')}
      </div>
    </div>
    <div class="form-row">
      <label class="check">
        <input type="checkbox" bind:checked={settingsDraft.stream_ranges_linux} onchange={() => commit('stream_ranges_linux')} />
        <span class="small">Track stream: byte ranges on Linux</span>
      </label>
      <span class="muted tiny">Applies at once. On by default. Off sends Linux the whole file in one answer, the older mode, in which a large FLAC may not play. Windows and macOS are not affected.</span>
      {@render note('stream_ranges_linux')}
    </div>
  </div>

  <div class="section-head">
    <span class="section-label">ENGINES</span>
  </div>
  <div class="ms-section" data-settings-section="engines">
    <p class="muted tiny">binary, folders, port, idle stop and device of each engine — applied the next time that engine starts; a running engine keeps its current value until it is stopped</p>
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="ms-yue2-binary">YuE2 binary</label>
        <input id="ms-yue2-binary" class="text-input" type="text" placeholder="(the build folder's yue-server)" bind:value={settingsDraft.yue2_binary} onchange={() => commit('yue2_binary')} />
        {@render note('yue2_binary')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-models">YuE2 weights folder</label>
        <input id="ms-yue2-models" class="text-input" type="text" placeholder="(the models folder)" bind:value={settingsDraft.yue2_models_dir} onchange={() => commit('yue2_models_dir')} />
        {@render note('yue2_models_dir')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-backbone">Backbone</label>
        <select id="ms-yue2-backbone" class="list-select" bind:value={settingsDraft.yue2_backbone} onchange={() => commit('yue2_backbone')}>
          {#each YUE2_BACKBONES as b (b)}
            <option value={b}>{b}</option>
          {/each}
        </select>
        {@render note('yue2_backbone')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-port">Port</label>
        <input id="ms-yue2-port" class="text-input num" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.yue2_port} onchange={() => commit('yue2_port')} />
        {@render note('yue2_port')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-idle">Idle stop (s)</label>
        <input id="ms-yue2-idle" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.yue2_idle_stop_s} onchange={() => commit('yue2_idle_stop_s')} />
        {@render note('yue2_idle_stop_s')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-device">Device</label>
        <select id="ms-yue2-device" class="list-select" bind:value={settingsDraft.yue2_device} onchange={() => commit('yue2_device')}>
          {#each ENGINE_DEVICES as d (d)}
            <option value={d}>{d === '' ? '(the engine picks)' : d}</option>
          {/each}
        </select>
        {@render note('yue2_device')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-max-seq">Max sequence</label>
        <input id="ms-yue2-max-seq" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.yue2_max_seq} onchange={() => commit('yue2_max_seq')}
          aria-describedby="ms-yue2-max-seq-note" />
        <span id="ms-yue2-max-seq-note" class="muted tiny">0 = the model context (24576); lower trades song length for VRAM</span>
        {@render note('yue2_max_seq')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-adapters">Voice adapters folder</label>
        <input id="ms-yue2-adapters" class="text-input" type="text" placeholder="(the models folder's loras)" bind:value={settingsDraft.yue2_adapters_dir} onchange={() => commit('yue2_adapters_dir')} />
        {@render note('yue2_adapters_dir')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-yue2-instrumental">Instrumental adapter</label>
        <input id="ms-yue2-instrumental" class="text-input" type="text" placeholder="(YuE2-instrumental-cot-full-loras)" bind:value={settingsDraft.yue2_instrumental_adapter} onchange={() => commit('yue2_instrumental_adapter')} />
        <span class="muted tiny">a name in the adapters folders, or none; empty = the default adapter</span>
        {@render note('yue2_instrumental_adapter')}
      </div>
    </div>
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="ms-ace-binary">ACE-Step binary</label>
        <input id="ms-ace-binary" class="text-input" type="text" placeholder="(the build folder's ace-server)" bind:value={settingsDraft.acestep_binary} onchange={() => commit('acestep_binary')} />
        {@render note('acestep_binary')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ace-models">ACE-Step GGUF folder</label>
        <input id="ms-ace-models" class="text-input" type="text" placeholder="(the models folder)" bind:value={settingsDraft.acestep_models_dir} onchange={() => commit('acestep_models_dir')} />
        {@render note('acestep_models_dir')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ace-port">Port</label>
        <input id="ms-ace-port" class="text-input num" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.acestep_port} onchange={() => commit('acestep_port')} />
        {@render note('acestep_port')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ace-idle">Idle stop (s)</label>
        <input id="ms-ace-idle" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.acestep_idle_stop_s} onchange={() => commit('acestep_idle_stop_s')} />
        {@render note('acestep_idle_stop_s')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ace-device">Device</label>
        <select id="ms-ace-device" class="list-select" bind:value={settingsDraft.acestep_device} onchange={() => commit('acestep_device')}>
          {#each ENGINE_DEVICES as d (d)}
            <option value={d}>{d === '' ? '(the engine picks)' : d}</option>
          {/each}
        </select>
        {@render note('acestep_device')}
      </div>
    </div>
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="ms-ac-binary">audio.cpp server</label>
        <input id="ms-ac-binary" class="text-input" type="text" placeholder="(the build DPC downloads)" bind:value={settingsDraft.audiocpp_binary} onchange={() => commit('audiocpp_binary')} />
        {@render note('audiocpp_binary')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ac-port">Port</label>
        <input id="ms-ac-port" class="text-input num" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.audiocpp_port} onchange={() => commit('audiocpp_port')} />
        {@render note('audiocpp_port')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ac-idle">Idle stop (s)</label>
        <input id="ms-ac-idle" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.audiocpp_idle_stop_s} onchange={() => commit('audiocpp_idle_stop_s')} />
        {@render note('audiocpp_idle_stop_s')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-ac-models">audio.cpp model packages folder</label>
        <input id="ms-ac-models" class="text-input" type="text" placeholder="(~/.dpc/models/audio-cpp)" bind:value={settingsDraft.audiocpp_models_dir} onchange={() => commit('audiocpp_models_dir')} />
        <span class="muted tiny">vocal separation, ACE Music and YuE2 run on audio.cpp when their packages are in it</span>
        {@render note('audiocpp_models_dir')}
      </div>
    </div>
    {#if acServer?.kind === 'download'}
      {@const dl = downloadOf(AUDIOCPP_SERVER_DOWNLOAD_KEYS)}
      <div class="form-row" data-audiocpp-server-missing>
        {#if dl === 'busy'}
          <span class="muted tiny">Saving…</span>
        {:else if dl === 'unsaved'}
          <span class="muted tiny">{fixFirstText(AUDIOCPP_SERVER_DOWNLOAD_KEYS, settingsDraft, $musicSettings, 'Download', Object.keys(errors))}</span>
        {:else}
          <button type="button" class="small-btn" data-audiocpp-server-download
            onclick={() => downloadAudioCppPackage('audiocpp', AUDIOCPP_SERVER_DOWNLOAD_KEYS)} disabled={acDownloadBusy !== null}
            aria-label="Download the audio.cpp server">{acDownloadBusy === 'audiocpp' ? 'Asking…' : `Download audio.cpp server${acServer.sizeBytes != null ? ` ${formatSize(acServer.sizeBytes)}` : ''}`}</button>
        {/if}
        <span class="muted tiny">{AUDIOCPP_SERVER_MISSING_TEXT}</span>
      </div>
    {:else if acServer}
      <p class="warn-text" role="status" data-audiocpp-server-not-offered>{acServer.reason}</p>
    {/if}
    {#if acPackages.length}
      <div class="ac-wrap">
      <table class="ac-packages" data-audiocpp-packages>
        <thead>
          <tr><th>Model</th><th>Precision</th><th>Size</th><th>Peak VRAM</th><th>On this machine</th><th></th></tr>
        </thead>
        <tbody>
          {#each acPackages as pkg, i (pkg.install_key)}
            {@const offer = audioCppPackageOffer(pkg, acBinaryPresent)}
            {@const draft = draftPrecision(pkg)}
            {@const chosen = precisionShown(pkg, draft)}
            {@const status = packageStatusText(pkg)}
            {@const dl = downloadOf(audioCppDownloadKeys(pkg.family, !!pkg.setting))}
            <tr data-audiocpp-package={pkg.backbone ?? pkg.family}>
              <td>{pkg.name}</td>
              {#if pkg.family !== 'yue2' || i === firstYue2}
                <td rowspan={pkg.family === 'yue2' ? yue2Rows : 1}>
                  {#if pkg.family === 'mel_band_roformer'}
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_mel_band_roformer_precision} onchange={() => commit('audiocpp_mel_band_roformer_precision')}>
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                    </select>
                    {@render note('audiocpp_mel_band_roformer_precision')}
                  {:else if pkg.family === 'yue2'}
                    <!-- One setting for every YuE2 package: one choice for the rows it spans. -->
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="YuE2 precision" bind:value={settingsDraft.audiocpp_yue2_precision} onchange={() => commit('audiocpp_yue2_precision')}>
                      <!-- No size here: the choice spans rows whose packages differ in size; each row's Size column says it. -->
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{p.label}</option>{/each}
                    </select>
                    {@render note('audiocpp_yue2_precision')}
                    {#if yue2Rows > 1}<div class="muted tiny">one choice for all YuE2</div>{/if}
                  {:else if pkg.family === 'qwen3_asr'}
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_qwen3_asr_precision} onchange={() => commit('audiocpp_qwen3_asr_precision')}>
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                    </select>
                    {@render note('audiocpp_qwen3_asr_precision')}
                  {:else if pkg.family === 'gigaam_asr'}
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_gigaam_asr_precision} onchange={() => commit('audiocpp_gigaam_asr_precision')}>
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                    </select>
                    {@render note('audiocpp_gigaam_asr_precision')}
                  {:else if pkg.family === 'ace_step'}
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_ace_step_precision} onchange={() => commit('audiocpp_ace_step_precision')}>
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                    </select>
                    {@render note('audiocpp_ace_step_precision')}
                  {:else if !pkg.setting}
                    <!-- One precision, no `[music]` key: the word, no choice. -->
                    <span data-audiocpp-one-precision>{pkg.precision.toUpperCase()}</span>
                  {:else if pkg.family === 'ace_music'}
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_ace_music_precision} onchange={() => commit('audiocpp_ace_music_precision')}>
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                    </select>
                    {@render note('audiocpp_ace_music_precision')}
                  {:else}
                    <!-- A family with a `[music]` key this form does not know: the chosen word, never another family's setting. -->
                    <span data-audiocpp-unknown-family>{pkg.precision.toUpperCase()}</span>
                  {/if}
                </td>
              {/if}
              <td>{chosen ? formatSize(chosen.size_bytes) : '—'}</td>
              <td>{chosen?.vram_mib ? `${(chosen.vram_mib / 1024).toFixed(2)} GiB` : 'not measured'}</td>
              <td class="pkg-status {status.kind}">{status.text}</td>
              <td>
                {#if dl === 'busy'}
                  <!-- Anti's point (team chat 750): a Download before the choice is stored would fetch the stored precision. -->
                  <span class="muted tiny" data-audiocpp-save-first>Saving…</span>
                {:else if dl === 'ready' && offer?.kind === 'download'}
                  <button type="button" class="small-btn" data-audiocpp-download={pkg.backbone ?? pkg.family}
                    onclick={() => downloadAudioCppPackage(offer.installKey, audioCppDownloadKeys(pkg.family, !!pkg.setting))} disabled={acDownloadBusy !== null}
                    aria-label="Download the {offer.label} package">{acDownloadBusy === offer.installKey ? 'Asking…' : `Download ${offer.sizeBytes != null ? formatSize(offer.sizeBytes) : ''}`}</button>
                {:else if dl === 'unsaved' && offer?.kind === 'download'}
                  <span class="muted tiny" data-audiocpp-fix-first>{fixFirstText(audioCppDownloadKeys(pkg.family, !!pkg.setting), settingsDraft, $musicSettings, 'Download', Object.keys(errors))}</span>
                {/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
      </div>
      <p class="muted tiny">DPC never picks a lower precision for you: choose one, then Download. Download shows the size, free space and licence before anything is fetched.</p>
    {/if}
    {#if acDownloadError}<p class="field-error" role="alert">{acDownloadError}</p>{/if}
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="ms-vs-python">Vocal separator Python</label>
        <input id="ms-vs-python" class="text-input" type="text" placeholder="(~/.dpc/engines/vocal-separator/.venv/...)" bind:value={settingsDraft.vocal_separator_python} onchange={() => commit('vocal_separator_python')} />
        {@render note('vocal_separator_python')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-vs-models">Vocal separator checkpoint folder</label>
        <input id="ms-vs-models" class="text-input" type="text" placeholder="(~/.dpc/models/music/vocal-separator)" bind:value={settingsDraft.vocal_separator_models_dir} onchange={() => commit('vocal_separator_models_dir')} />
        {@render note('vocal_separator_models_dir')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-vs-device">Vocal separator device</label>
        <select id="ms-vs-device" class="list-select" bind:value={settingsDraft.vocal_separator_device} onchange={() => commit('vocal_separator_device')}>
          {#each VOCAL_SEPARATOR_DEVICES as d (d)}
            <option value={d}>{d}</option>
          {/each}
        </select>
        <span class="muted tiny">cpu runs it on the Python venv, never on audio.cpp (no GPU card lease); the others use audio.cpp when its package is here</span>
        {@render note('vocal_separator_device')}
      </div>
    </div>
    {#if vsInstallOffer?.kind === 'model_files'}
      <div class="form-row" data-install-vocal-separator-files>
        {#if downloadOf(SEPARATOR_DOWNLOAD_KEYS) === 'busy'}
          <span class="muted tiny">Saving…</span>
        {:else}
          <button type="button" class="small-btn" onclick={installSeparatorModelFiles}
            disabled={sepInstallBusy || downloadOf(SEPARATOR_DOWNLOAD_KEYS) !== 'ready'}>
            {sepInstallBusy ? 'Asking…' : 'Install model files (Vocal separator)'}
          </button>
          {#if downloadOf(SEPARATOR_DOWNLOAD_KEYS) === 'unsaved'}
            <span class="muted tiny" data-separator-fix-first>{fixFirstText(SEPARATOR_DOWNLOAD_KEYS, settingsDraft, $musicSettings, 'Install model files', Object.keys(errors))}</span>
          {/if}
        {/if}
        <span class="muted tiny">downloads Mel-Band RoFormer weights (~871 MB, MIT) after you agree</span>
      </div>
    {:else if vsInstallOffer?.kind === 'program_missing'}
      <p class="muted tiny">Vocal separator venv missing — run <code>tools/music/install_vocal_separator.py</code> first, then download model files.</p>
    {/if}
    {#if sepInstallError}<p class="field-error" role="alert">{sepInstallError}</p>{/if}
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="ms-agent-queue">Agent queue max</label>
        <input id="ms-agent-queue" class="text-input num" type="number" min="1" step="1" bind:value={settingsDraft.agent_queue_max} onchange={() => commit('agent_queue_max')} />
        <span class="muted tiny">an agent's jobs queued or running at once — applies to the next job</span>
        {@render note('agent_queue_max')}
      </div>
      <div class="field">
        <label class="field-label" for="ms-turn-jobs">Jobs per turn max</label>
        <input id="ms-turn-jobs" class="text-input num" type="number" min="1" step="1" bind:value={settingsDraft.turn_jobs_max} onchange={() => commit('turn_jobs_max')} />
        <span class="muted tiny">applies to the next job</span>
        {@render note('turn_jobs_max')}
      </div>
    </div>
  </div>

  <div class="section-head">
    <span class="section-label">LYRICS</span>
  </div>
  <div class="ms-section" data-settings-section="lyrics">
    <div class="form-row">
      <div class="field">
        <label class="check">
          <input type="checkbox" bind:checked={settingsDraft.auto_align_lyrics} onchange={() => commit('auto_align_lyrics')} />
          <span class="small">Auto-align lyrics</span>
        </label>
        {@render note('auto_align_lyrics')}
        <label class="check">
          <input type="checkbox" bind:checked={settingsDraft.lrclib_enabled} onchange={() => commit('lrclib_enabled')} />
          <span class="small">LRCLIB lookup</span>
        </label>
        {@render note('lrclib_enabled')}
        <span class="muted tiny">both apply at once</span>
      </div>
      <div class="field">
        <label class="field-label" for="ms-lyrics-transcriber">Lyrics transcription</label>
        <select id="ms-lyrics-transcriber" class="list-select" bind:value={settingsDraft.lyrics_transcriber} onchange={() => commit('lyrics_transcriber')}>
          {#each LYRICS_TRANSCRIBERS as option (option.value)}
            <option value={option.value}>{option.label}</option>
          {/each}
        </select>
        <span class="muted tiny">what the player's Transcribe hears the words with, and with GigaAM v4 also Align, Auto-align and same style's section words and takes (Russian and English lyrics; other languages go to Whisper; Qwen3-ASR serves Transcribe only); the audio.cpp models separate the vocals first and need audio.cpp and their packages (download them under Engines) — applies at once</span>
        {@render note('lyrics_transcriber')}
      </div>
    </div>
  </div>

  <div class="section-head">
    <span class="section-label">DESCRIBE</span>
  </div>
  <div class="ms-section" data-settings-section="describe">
    <div class="form-row">
      <div class="field">
        <label class="field-label" for="ms-describe-alias">Describe provider</label>
        <input id="ms-describe-alias" class="text-input" type="text" placeholder="auto" bind:value={settingsDraft.describe_alias} onchange={() => commit('describe_alias')} />
        <span class="muted tiny">the alias that describes a same-style song's source: auto, none, audiocpp (Music Flamingo 2601 on audio.cpp), or a loaded provider</span>
        {@render note('describe_alias')}
      </div>
    </div>
  </div>
</section>

<style>
  .ms-root {
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
    padding: 12px 14px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
  }
  .ms-section { display: flex; flex-direction: column; gap: 8px; min-width: 0; padding-bottom: 8px; }
  .section-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .section-head > .section-label { margin-right: auto; }
  .section-label { font-size: 12px; font-weight: 700; letter-spacing: 0.06em; color: var(--text-secondary, #a9b0bb); }
  .muted { color: var(--text-secondary, #a9b0bb); }
  .small { font-size: 13px; }
  .tiny { font-size: 12px; }
  p { margin: 0; }
  .field-error { margin: 0; font-size: 12px; color: #f5a5a5; }
  .saved { font-size: 12px; color: #3fb68b; }
  .warn-text { font-size: 12px; color: #f0c674; }

  .form-row { display: flex; gap: 12px; align-items: flex-start; flex-wrap: wrap; }
  .field { display: flex; flex-direction: column; gap: 4px; flex: 1 1 200px; min-width: 0; }
  .field-label { font-size: 13px; color: #c9d1d9; }
  .check { display: flex; align-items: center; gap: 6px; cursor: pointer; }

  .text-input, .list-select {
    padding: 4px 8px;
    border-radius: 6px;
    border: 1px solid var(--border-color, #2c3036);
    background: var(--bg-primary, #14161a);
    color: var(--text-primary, #e8eaed);
    font: inherit;
    font-size: 13px;
    min-width: 0;
    box-sizing: border-box;
  }
  .text-input { flex: 0 0 auto; width: 100%; }
  .text-input.num { color-scheme: dark; }
  .ms-player input[type='number'] { width: 9rem; color-scheme: dark; }
  input:focus-visible, select:focus-visible, button:focus-visible { outline: 2px solid #58a6ff; outline-offset: 1px; }

  .small-btn {
    padding: 3px 10px;
    border-radius: 6px;
    border: 1px solid #3a3f47;
    background: #22262c;
    color: #c9d1d9;
    font: inherit;
    font-size: 12px;
    cursor: pointer;
    white-space: nowrap;
  }
  .small-btn:hover:not(:disabled) { background: #2c3036; color: #ffffff; }
  .small-btn:disabled { opacity: 0.5; cursor: default; }

  .ac-wrap { overflow-x: auto; max-width: 100%; }
  .ac-packages { width: 100%; min-width: 520px; border-collapse: collapse; font-size: 13px; margin: 6px 0 2px; }
  .ac-packages th { text-align: left; font-weight: 500; font-size: 12px; color: var(--text-secondary, #a9b0bb);
                    padding: 4px 8px; border-bottom: 1px solid #34373d; }
  /* One height for every row: a row with a precision select was taller than one with a word or none, so the lines
     between rows were spaced unevenly (Mike, 2026-12-19). */
  .ac-packages td { padding: 6px 8px; border-bottom: 1px solid #2b2e33; vertical-align: middle; height: 42px;
                    box-sizing: border-box; }
  .ac-packages tr:last-child td { border-bottom: 0; }
  .ac-packages .list-select { width: auto; min-width: 150px; }
  .pkg-status.ok { color: #3fb68b; }
  .pkg-status.partial { color: #e3b341; }
  .pkg-status.none { color: var(--text-secondary, #a9b0bb); }
</style>
