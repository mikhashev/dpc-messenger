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
    createAutosave,
    mergeLoaded,
    type MusicSettingsSection,
  } from '$lib/utils/musicSettingsAutosave';

  let { section = null, jump = 0, onclose }: {
    /** The section to scroll to when `jump` changes (and on the first draw). */
    section?: MusicSettingsSection | null;
    jump?: number;
    onclose?: () => void;
  } = $props();

  const SAVED_SHOWN_MS = 2500;

  let rootEl: HTMLElement | undefined = $state();
  let caps = $derived($musicJobs.capabilities);

  let settingsDraft = $state<MusicSettings>(emptyMusicSettings());
  /** The refusal each key got; a key with one keeps the form's value until it is saved. */
  let errors = $state<Record<string, string>>({});
  /** The keys whose "Saved" is showing. */
  let saved = $state<Record<string, boolean>>({});
  let saving = $state(false);
  const timers = new Map<string, ReturnType<typeof setTimeout>>();

  onMount(() => {
    void loadMusicSettings();
    void loadMusicJobs();
  });
  onDestroy(() => {
    for (const t of timers.values()) clearTimeout(t);
  });

  $effect(() => {
    const loaded = $musicSettings;
    untrack(() => {
      settingsDraft = mergeLoaded(settingsDraft, loaded, new Set([...autosave.pending(), ...Object.keys(errors)]));
    });
  });

  $effect(() => {
    jump;
    const target = section;
    if (!target) return;
    untrack(() => {
      void tick().then(() => {
        rootEl?.querySelector(`[data-settings-section="${target}"]`)?.scrollIntoView?.({ block: 'start' });
      });
    });
  });

  function showSaved(keys: string[]) {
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
    const next = { ...errors };
    for (const k of keys) delete next[k];
    errors = next;
  }

  const autosave = createAutosave({
    stored: () => get(musicSettings),
    form: () => $state.snapshot(settingsDraft) as MusicSettings,
    save: saveMusicSettingsForm,
    onSaving: (on) => (saving = on),
    onSaved: (keys) => {
      showSaved(keys);
      // A package precision chosen anew changes what the engines can run and what Download fetches.
      void loadMusicJobs();
    },
    onRefused: (keys, message) => {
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

  // -- the audio.cpp packages (ADR-058): each with its precision choice and, when the chosen one is
  // missing, its Download through the same consent dialog (size, free space, licence first).
  let acPackages = $derived<AudioCppPackage[]>(caps?.audiocpp?.packages ?? []);
  let acBinaryPresent = $derived(!!caps?.audiocpp?.install?.binary_present);
  let acDownloadBusy = $state<string | null>(null);
  let acDownloadError = $state('');
  // The YuE2 rows share one precision setting: one choice cell spans them.
  let firstYue2 = $derived(acPackages.findIndex(p => p.family === 'yue2'));
  let yue2Rows = $derived(acPackages.filter(p => p.family === 'yue2').length);

  async function downloadAudioCppPackage(installKey: string) {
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
    return settingsDraft.audiocpp_ace_music_precision ?? '';
  }

  // The vocal separator's model files (its own install line, beside its fields).
  let sepInstallBusy = $state(false);
  let sepInstallError = $state('');
  let vsEngine = $derived(caps?.vocal_separator ?? null);
  let vsInstallOffer = $derived(engineInstallOffer(vsEngine, vsEngine));

  async function installSeparatorModelFiles() {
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
  {:else if saved[key]}
    <span class="saved" role="status">Saved</span>
  {/if}
{/snippet}

<section class="ms-root" aria-label="Music settings" bind:this={rootEl} data-music-settings>
  <div class="section-head">
    <span class="section-label">PLAYER</span>
    {#if onclose}
      <button type="button" class="small-btn" onclick={onclose} aria-label="Close the player settings">Close</button>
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
        <input id="ms-ac-binary" class="text-input" type="text" placeholder="(~/.dpc/engines/audio.cpp/v0.9.8-mr3-acemusic/audiocpp_server)" bind:value={settingsDraft.audiocpp_binary} onchange={() => commit('audiocpp_binary')} />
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
    {#if acPackages.length}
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
            {@const unsaved = !!draft && draft !== pkg.precision}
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
                  {:else if !pkg.setting}
                    <!-- One precision, no `[music]` key: the word, no choice. -->
                    <span data-audiocpp-one-precision>{pkg.precision.toUpperCase()}</span>
                  {:else}
                    <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_ace_music_precision} onchange={() => commit('audiocpp_ace_music_precision')}>
                      {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                    </select>
                    {@render note('audiocpp_ace_music_precision')}
                  {/if}
                </td>
              {/if}
              <td>{chosen ? formatSize(chosen.size_bytes) : '—'}</td>
              <td>{chosen?.vram_mib ? `${(chosen.vram_mib / 1024).toFixed(2)} GiB` : 'not measured'}</td>
              <td class="pkg-status {status.kind}">{status.text}</td>
              <td>
                {#if unsaved}
                  <!-- Anti's point (team chat 750): a Download before the choice is stored would fetch the stored precision. -->
                  {#if saving}<span class="muted tiny" data-audiocpp-save-first>Saving…</span>{/if}
                {:else if offer?.kind === 'download'}
                  <button type="button" class="small-btn" data-audiocpp-download={pkg.backbone ?? pkg.family}
                    onclick={() => downloadAudioCppPackage(offer.installKey)} disabled={acDownloadBusy !== null}
                    aria-label="Download the {offer.label} package">{acDownloadBusy === offer.installKey ? 'Asking…' : `Download ${offer.sizeBytes != null ? formatSize(offer.sizeBytes) : ''}`}</button>
                {/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
      <p class="muted tiny">DPC never picks a lower precision for you: choose one, then Download. Download shows the size, free space and licence before anything is fetched.</p>
    {/if}
    {#if acPackages.some(pkg => audioCppPackageOffer(pkg, acBinaryPresent)?.kind === 'server_missing')}
      <p class="muted tiny" data-audiocpp-server-missing>{AUDIOCPP_SERVER_MISSING_TEXT}</p>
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
        <button type="button" class="small-btn" onclick={installSeparatorModelFiles} disabled={sepInstallBusy}>
          {sepInstallBusy ? 'Asking…' : 'Install model files (Vocal separator)'}
        </button>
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
        <span class="muted tiny">what the player's Transcribe hears the words with; the audio.cpp models separate the vocals first and need audio.cpp and their packages (download them under Engines) — applies at once</span>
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
        <span class="muted tiny">the alias that describes a same-style song's source: auto, none, or a loaded provider</span>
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

  .ac-packages { width: 100%; border-collapse: collapse; font-size: 13px; margin: 6px 0 2px; }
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
