<!-- MusicCreate.svelte — the Music Player's Create panel: a song from your own text (SPEC flow "song from own text", slice 1). -->
<!--
  Opened from the Create button in the player's controls row; Listen stays the default view. Four parts:

  - the engine line of the engine the form has selected (yue2.cpp, the default since Mike
    #198, or acestep.cpp; both supervised by DPC, one on the card at a time): not installed
    (with the reason), stopped, starting, running or error, live from `music_engine_status`,
    with Start / Stop for that engine;
  - the form: the engine; for YuE2 the backbone and an optional voice adapter (none by
    default; voice adapters are for local listening only, the note says why) with its music
    and sound strengths; lyrics (section tags such as [verse] allowed, sent verbatim), style,
    variants, duration (for YuE2 a cap, with a warning when it looks short for the lyrics:
    an estimate) and an optional seed, checked against the core's limits before sending; a
    core refusal is shown on the field it names. "Prepare lyrics" under the lyrics box opens
    MusicLyricsPrep.svelte: syllables per line, the meter check, the stress marks and the
    stress status of each Russian word, and "Use marked lyrics" (YuE2 only), with Undo here;
    the check is kept as the job's `lyrics_prep` while its text is the text sent. Generate is off, with the reason, while the
    selected engine is not available. With Instrumental ticked on YuE2, a line says what the
    core will choose (`engine_choice_rules`): the instrumental adapter, or acestep.cpp and why;
  - each job row shows its `engine_choice` sentence when a rule chose its engine;
  - the jobs: state and progress live from `music_job_updated` (polled when quiet), Cancel,
    "Waiting for the GPU: X holds it" with a "Stop X" button (the person's press, the
    existing stop_local_engine; nothing is stopped by itself), failures with the reason;
  - the review of a job's takes (MusicReview.svelte).

  The state lives in services/musicJobs.ts, so a job is followed and the draft kept while
  this panel or the window is closed. The shared control styles of the three music
  components are here, under `.mc-root`.
-->

<script lang="ts">
  import { formatSize } from '$lib/utils/downloadProgress';
  import { onDestroy, onMount } from 'svelte';
  import { connectionStatus } from '$lib/coreService';
  import {
    BACKBONE_CHOICES,
    DEFAULT_ENGINE_CHOICES,
    ENGINE_CHOICES,
    engineChoiceDetail,
    VOCAL_LANGUAGES,
    VOCAL_LANGUAGE_AUTO,
    backbonePresent,
    backboneBlocked,
    liveEngineKeyOf,
    runsOnAudioCpp,
    AUDIOCPP_NO_VOICE_TEXT,
    buildCreateRequest,
    cardHolders,
    configuredDefaultEngineOf,
    defaultEngineFallbackNotice,
    defaultEngineOf,
    engineCanStart,
    engineCanStop,
    engineInstallOffer,
    engineKeyOf,
    engineLicenceLabel,
    engineStatusText,
    formFieldOf,
    formForEngine,
    fromTextSupport,
    instrumentalChoiceText,
    isActive,
    jobDurationText,
    jobFullTitle,
    jobStateText,
    jobTitle,
    jobTypeLabel,
    jobVoiceName,
    limitsFrom,
    shortCapWarning,
    validateFromTextForm,
    vocalLanguageLabel,
    yue2Adapters,
    remoteEngineSources,
    engineOptionValue,
    parseEngineOption,
    computeOf,
    remoteAdapters,
    voiceNoteText,
    remoteSupport,
    jobNodeText,
    remoteInstrumentalText,
    programMissingText,
    engineAttribution,
    showsAceMusicCredit,
    takesVocalLanguage,
    audioCppPackageOffer,
    packageStatusText,
    precisionChoiceText,
    precisionShown,
    runsOnText,
    AUDIOCPP_SERVER_MISSING_TEXT,
    type AudioCppPackage,
    type EngineKey,
    type FormErrors,
    type MusicEngine,
    type MusicJob,
  } from '$lib/utils/musicCreate';
  import {
    cancelJob,
    installEngineModelFiles,
    loadMusicJobs,
    loadMusicSettings,
    musicCreateDraft,
    musicJobs,
    musicReviewJobId,
    musicSettings,
    noteDraftEngineChosen,
    proposeFromText,
    loadRemoteMusicSources,
    saveMusicSettingsForm,
    setDefaultEngine,
    startEngine,
    startJobWatch,
    stopCardHolder,
    stopEngine,
  } from '$lib/services/musicJobs';
  import {
    ENGINE_DEVICES,
    VOCAL_SEPARATOR_DEVICES,
    LYRICS_TRANSCRIBERS,
    YUE2_BACKBONES,
    emptyMusicSettings,
    type MusicSettings,
  } from '$lib/utils/musicSettings';
  import MusicReview from './MusicReview.svelte';
  import { editJobLine } from '$lib/utils/musicEdit';
  import MusicLyricsPrep from './MusicLyricsPrep.svelte';
  import { stressMarkNote, undoInsertedMarks, type LyricsPrepState } from '$lib/utils/musicLyricsPrep';

  const JOB_ROWS = 20;

  let jobsState = $derived($musicJobs);
  let caps = $derived(jobsState.capabilities);
  let configuredDefault = $derived<EngineKey>(configuredDefaultEngineOf(caps));
  let fallbackNotice = $derived(defaultEngineFallbackNotice(caps));
  let selectedEngine = $derived<EngineKey>($musicCreateDraft.engine ?? defaultEngineOf(caps));
  let engineChoice = $derived(ENGINE_CHOICES.find(e => e.key === selectedEngine) ?? ENGINE_CHOICES[0]);
  // ACE Music and YuE2 with an RS-FTW backbone have no server of their own: their live state is audio.cpp's, which
  // Start and Stop act on (`liveEngineKeyOf`).
  let liveEngineKey = $derived<string>(liveEngineKeyOf(selectedEngine, $musicCreateDraft.backbone, caps, $musicCreateDraft.voice, $musicCreateDraft.instrumental));
  let engine = $derived<MusicEngine | null>(
    jobsState.engines[liveEngineKey]
      ?? (engineKeyOf(jobsState.engine) === liveEngineKey ? jobsState.engine : null)
      ?? caps?.engines?.[selectedEngine]
      ?? null);
  let aceMusicCredit = $derived(showsAceMusicCredit(caps, selectedEngine) ? engineAttribution(caps, 'acemusic') : null);
  let limits = $derived(limitsFrom(caps, selectedEngine));
  // The install line: the model files' download, or a plain line for a missing program.
  let installOffer = $derived(engineInstallOffer(engine, caps?.engines?.[selectedEngine]));
  // ADR-054 S2: the node whose engine runs the job (null: this node's own).
  let computeNode = $derived<string | null>($musicCreateDraft.computeNode ?? null);
  let support = $derived(computeNode ? remoteSupport(caps, computeNode, selectedEngine) : fromTextSupport(caps, selectedEngine));
  let adapters = $derived(computeNode ? remoteAdapters(caps, computeNode) : yue2Adapters(caps));
  let capWarning = $derived(shortCapWarning($musicCreateDraft, caps));
  let instrumentalNote = $derived(computeNode ? remoteInstrumentalText($musicCreateDraft, caps, computeNode)
                                               : instrumentalChoiceText($musicCreateDraft, caps));
  let classes = $derived(caps?.take_decisions?.failure_classes ?? []);
  let jobs = $derived(jobsState.jobs);
  let showAllJobs = $state(false);
  let shownJobs = $derived(showAllJobs ? jobs : jobs.slice(0, JOB_ROWS));
  let reviewJob = $derived<MusicJob | null>(jobs.find(j => j.id === $musicReviewJobId) ?? null);

  let stopWatch: (() => void) | null = null;
  onMount(() => {
    void loadMusicJobs();
    void loadMusicSettings();
    void loadRemoteMusicSources();
    stopWatch = startJobWatch();
  });
  onDestroy(() => stopWatch?.());

  // A reconnected backend: read again.
  let lastConnection = $connectionStatus;
  $effect(() => {
    const c = $connectionStatus;
    if (c === 'connected' && lastConnection !== 'connected') void loadMusicJobs();
    lastConnection = c;
  });

  // -- the engine ------------------------------------------------------------------

  let engineBusy = $state(false);
  let engineError = $state('');
  let defaultEngineBusy = $state(false);
  let defaultEngineError = $state('');

  async function changeDefaultEngine(value: string) {
    const key: EngineKey = value === 'acestep' ? 'acestep' : 'yue2';
    defaultEngineBusy = true;
    defaultEngineError = '';
    try {
      const a = await setDefaultEngine(key);
      if (!a.ok) defaultEngineError = a.message;
    } finally {
      defaultEngineBusy = false;
    }
  }

  async function engineAction(start: boolean) {
    engineBusy = true;
    engineError = '';
    try {
      const a = start
        ? await startEngine(liveEngineKey, liveEngineKey === 'yue2' ? $musicCreateDraft.backbone : undefined)
        : await stopEngine(liveEngineKey);
      // A start can outlast the call's wait; the status event says how it ends.
      if (!a.ok && !/timed out/i.test(a.message)) engineError = a.message;
    } finally {
      engineBusy = false;
    }
  }

  // "Install model files": the core asks the owner in the model download dialog (size,
  // free space, licence); the engines are read again when the download completes.
  let installBusy = $state(false);

  async function installModelFiles() {
    installBusy = true;
    engineError = '';
    try {
      const a = await installEngineModelFiles(selectedEngine);
      if (!a.ok) engineError = a.message;
    } finally {
      installBusy = false;
    }
  }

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

  // audio.cpp's model packages (ADR-058): each with its precision choice and, when the chosen one is
  // missing, its Download through the same consent dialog (size, free space, licence first).
  let acPackages = $derived<AudioCppPackage[]>(caps?.audiocpp?.packages ?? []);
  let acBinaryPresent = $derived(!!caps?.audiocpp?.install?.binary_present);
  let acDownloadBusy = $state<string | null>(null);
  // The YuE2 rows share one precision setting: one choice cell spans them.
  let firstYue2 = $derived(acPackages.findIndex(p => p.family === 'yue2'));
  let yue2Rows = $derived(acPackages.filter(p => p.family === 'yue2').length);
  let stockPackage = $derived(acPackages.find(p => p.family === 'yue2' && p.backbone === 'stock') ?? null);
  // The line under the backbone: which engine this song runs on, and why not audio.cpp when it could.
  let runsOn = $derived(runsOnText(caps, $musicCreateDraft.backbone, $musicCreateDraft.voice, $musicCreateDraft.computeNode,
                                    stockPackage, $musicCreateDraft.instrumental));
  let acDownloadError = $state('');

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

  // -- the [music] engine settings (config-parity card, order 7) ----------------------
  //
  // Beside the engine line, like the default engine above it: the config.ini keys each
  // engine start reads, the agent job limits, the describer alias and the two live lyrics
  // keys. The draft follows the shared loaded copy (services/musicJobs.ts), and a save
  // sends only the changed keys — a key left alone keeps its stored value.

  let settingsOpen = $state(false);
  let settingsDraft = $state<MusicSettings>(emptyMusicSettings());
  let settingsBusy = $state(false);
  let settingsError = $state('');
  let settingsSaved = $state(false);
  let settingsLoadedRef: MusicSettings | null = null;

  $effect(() => {
    const loaded = $musicSettings;
    if (loaded !== settingsLoadedRef) {
      settingsLoadedRef = loaded;
      settingsDraft = { ...loaded };
      settingsSaved = false;
      settingsError = '';
    }
  });

  // The precision chosen in the form for a package, before Save ('' = the default, which the backend chose).
  function draftPrecision(pkg: AudioCppPackage): string {
    if (!pkg.setting) return '';   // one precision, nothing to choose
    if (pkg.family === 'mel_band_roformer') return settingsDraft.audiocpp_mel_band_roformer_precision ?? '';
    if (pkg.family === 'yue2') return settingsDraft.audiocpp_yue2_precision ?? '';
    if (pkg.family === 'qwen3_asr') return settingsDraft.audiocpp_qwen3_asr_precision ?? '';
    if (pkg.family === 'gigaam_asr') return settingsDraft.audiocpp_gigaam_asr_precision ?? '';
    return settingsDraft.audiocpp_ace_music_precision ?? '';
  }

  async function saveEngineSettings() {
    settingsBusy = true;
    settingsError = '';
    settingsSaved = false;
    try {
      const a = await saveMusicSettingsForm(settingsDraft);
      if (!a.ok) settingsError = a.message;
      else {
        settingsSaved = true;
        // A package precision chosen anew changes what the engines can run and what Download fetches.
        void loadMusicJobs();
      }
    } finally {
      settingsBusy = false;
    }
  }

  // -- the form --------------------------------------------------------------------

  let errors = $state<FormErrors>({});
  let generating = $state(false);
  let generated = $state('');

  function clearError(field: keyof FormErrors) {
    if (errors[field] || errors.form) errors = { ...errors, [field]: undefined, form: undefined };
  }

  function pickEngine(value: string) {
    const { engine: key, node } = parseEngineOption(value);
    noteDraftEngineChosen(true);
    musicCreateDraft.update(f => ({ ...formForEngine(f, key, caps), computeNode: node,
                                    voice: node !== (f.computeNode ?? null) ? '' : f.voice }));
    errors = {};
    engineError = '';
  }

  function newKey(): string {
    try {
      return crypto.randomUUID();
    } catch {
      return `k${Date.now()}${Math.random().toString(16).slice(2)}`;
    }
  }

  async function generate() {
    if (generating) return;
    generated = '';
    const v = validateFromTextForm($musicCreateDraft, limits);
    if (!v.ok) {
      errors = v.errors;
      return;
    }
    errors = {};
    generating = true;
    try {
      const a = await proposeFromText(v.params, newKey(), buildCreateRequest($musicCreateDraft), computeOf($musicCreateDraft));
      if (!a.ok) {
        errors = { [formFieldOf(a.field)]: a.message };
        return;
      }
      generated = a.data.job.state === 'unsupported'
        ? `Not queued: ${a.data.job.state_reason ?? 'unsupported'}`
        : 'Queued. Follow it in Jobs below.';
    } finally {
      generating = false;
    }
  }

  // -- prepare lyrics (MusicLyricsPrep.svelte; core music/lyrics_prep.py) ------------------

  let prepOpen = $state(false);
  /** What "Use marked lyrics" replaced, for Undo: the person's text, their check record, the marked text. */
  let usedMarks = $state<{ lyrics: string; prep: LyricsPrepState | null; marked: string; count: number } | null>(null);
  let canPrepare = $derived(!$musicCreateDraft.instrumental && $musicCreateDraft.lyrics.trim() !== '');
  let markNote = $derived(stressMarkNote($musicCreateDraft.lyrics, selectedEngine));
  // Undo lasts past the person's typing: it takes out only the marks the marking added (undoInsertedMarks).
  let undoable = $derived(usedMarks !== null && !$musicCreateDraft.instrumental
    && undoInsertedMarks(usedMarks.lyrics, usedMarks.marked, $musicCreateDraft.lyrics) !== $musicCreateDraft.lyrics);

  function onPrepared(state: LyricsPrepState) {
    musicCreateDraft.update(f => ({ ...f, lyricsPrep: state }));
  }

  function useMarked(marked: string, state: LyricsPrepState) {
    const before = $musicCreateDraft;
    usedMarks = { lyrics: before.lyrics, prep: before.lyricsPrep ?? null, marked, count: state.record.marks_inserted ?? 0 };
    musicCreateDraft.update(f => ({ ...f, lyrics: marked, lyricsPrep: state }));
    prepOpen = false;
    clearError('lyrics');
  }

  function undoMarks() {
    if (!usedMarks) return;
    const u = usedMarks;
    musicCreateDraft.update(f => {
      const edited = f.lyrics !== u.marked;
      // Edited since: the check record no longer describes the text, so it goes; untouched: the old one is back.
      return { ...f, lyrics: undoInsertedMarks(u.lyrics, u.marked, f.lyrics), lyricsPrep: edited ? null : u.prep };
    });
    usedMarks = null;
  }

  // -- jobs ------------------------------------------------------------------------

  let jobBusy = $state<string | null>(null);
  let jobError = $state('');

  async function cancel(job: MusicJob) {
    jobBusy = `cancel:${job.id}`;
    jobError = '';
    try {
      const a = await cancelJob(job.id);
      if (!a.ok) jobError = a.message;
    } finally {
      jobBusy = null;
    }
  }

  async function stopHolder(alias: string) {
    jobBusy = `stop:${alias}`;
    jobError = '';
    try {
      const a = await stopCardHolder(alias);
      if (!a.ok) jobError = `Stop ${alias}: ${a.message}`;
    } finally {
      jobBusy = null;
    }
  }

  function openReview(job: MusicJob) {
    musicReviewJobId.set(job.id);
  }

  function hasTakes(job: MusicJob): boolean {
    return ['review', 'accepted', 'rejected'].includes(job.state) && (job.take_ids?.length ?? 0) > 0;
  }
</script>

<div class="mc-root" data-music-create>
  {#if jobsState.status === 'unavailable' || jobsState.status === 'error'}
    <div class="banner {jobsState.status === 'error' ? 'error' : 'info'}" role={jobsState.status === 'error' ? 'alert' : 'status'}>
      <span>{jobsState.message}</span>
      <button type="button" class="small-btn" onclick={() => loadMusicJobs()}>Try again</button>
    </div>
  {/if}

  <p class="muted tiny" data-agent-music-howto>
    Your agents can propose songs and edits here too, through their music tools, when you turn
    them on:
    <a
      href="https://github.com/mikhashev/dpc-messenger/blob/main/docs/agent/DPC_AGENT_MUSIC.md"
      target="_blank"
      rel="noopener noreferrer"
    >how agents work with music</a>.
  </p>

  <section class="card" aria-labelledby="mc-engine-label">
    <div class="section-head">
      <span id="mc-engine-label" class="section-label">ENGINE</span>
      <span class="engine-line" class:warn={engine?.state === 'not_installed' || engine?.state === 'error' || engine?.state === 'not_built'} role="status" aria-live="polite">
        {engineStatusText(engine)}
      </span>
      <span class="muted tiny">{engineChoice.label}</span>
      {#if engineCanStop(engine)}
        <button type="button" class="small-btn" onclick={() => engineAction(false)} disabled={engineBusy} aria-label="Stop the {engineChoice.label} engine">{engineBusy ? 'Stopping…' : 'Stop'}</button>
      {:else}
        <button type="button" class="small-btn" onclick={() => engineAction(true)} disabled={engineBusy || !engineCanStart(engine)} aria-label="Start the {engineChoice.label} engine">{engineBusy ? 'Starting…' : 'Start'}</button>
      {/if}
    </div>
    {#if engineError}<p class="field-error" role="alert">{engineError}</p>{/if}
    {#if installOffer?.kind === 'model_files'}
      <div class="form-row" data-install-model-files>
        <button type="button" class="small-btn" onclick={installModelFiles} disabled={installBusy}
          aria-label="Install the {engineChoice.label} model files">{installBusy ? 'Asking…' : 'Install model files'}</button>
        <span class="muted tiny">downloads the {engineChoice.label} model files after you agree; the size, free space and licence are shown first{#if selectedEngine === 'yue2'}. This is enough for songs from text; an instrumental also needs the instrumental adapter, and a cover or same style needs more parts, which this download does not bring yet{/if}</span>
      </div>
    {:else if installOffer?.kind === 'program_missing'}
      <p class="warn-text" role="status" data-engine-program-missing>{programMissingText(engineChoice.label, selectedEngine === 'acemusic' ? 'audio.cpp server' : undefined)}</p>
    {/if}
    <div class="form-row default-engine-row">
      <label class="field-label" for="mc-default-engine">Default engine</label>
      <select
        id="mc-default-engine"
        class="list-select"
        value={configuredDefault}
        onchange={(e) => changeDefaultEngine((e.currentTarget as HTMLSelectElement).value)}
        disabled={defaultEngineBusy || !caps}
        aria-describedby="mc-default-engine-licences mc-default-engine-error"
      >
        {#each DEFAULT_ENGINE_CHOICES as choice (choice.key)}
          <option value={choice.key}>{choice.label} — {engineLicenceLabel(caps, choice.key)}</option>
        {/each}
      </select>
      {#if defaultEngineBusy}<span class="muted tiny">Saving…</span>{/if}
      <span id="mc-default-engine-licences" class="muted tiny">
        {DEFAULT_ENGINE_CHOICES.map(c => `${c.key === 'acestep' ? 'ACE-Step 1.5' : 'YuE2'}: ${engineLicenceLabel(caps, c.key)}`).join(' · ')}
      </span>
    </div>
    {#if fallbackNotice}<p class="warn-text" role="status">{fallbackNotice}</p>{/if}
    <p id="mc-default-engine-error" class="field-error" role="alert">{defaultEngineError}</p>

    <div class="form-row">
      <button type="button" class="small-btn" onclick={() => (settingsOpen = !settingsOpen)} aria-expanded={settingsOpen}
        title="The [music] keys of config.ini the engine line owns">Engine settings…</button>
      <span class="muted tiny">binary, folders, port, idle stop and device of each engine — applied the next time that engine starts; a running engine keeps its current value until it is stopped</span>
    </div>
    {#if settingsOpen}
      <div class="form-row">
        <div class="field">
          <label class="field-label" for="ms-yue2-binary">YuE2 binary</label>
          <input id="ms-yue2-binary" class="text-input" type="text" placeholder="(the build folder's yue-server)" bind:value={settingsDraft.yue2_binary} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-models">YuE2 weights folder</label>
          <input id="ms-yue2-models" class="text-input" type="text" placeholder="(the models folder)" bind:value={settingsDraft.yue2_models_dir} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-backbone">Backbone</label>
          <select id="ms-yue2-backbone" class="list-select" bind:value={settingsDraft.yue2_backbone}>
            {#each YUE2_BACKBONES as b (b)}
              <option value={b}>{b}</option>
            {/each}
          </select>
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-port">Port</label>
          <input id="ms-yue2-port" class="text-input num" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.yue2_port} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-idle">Idle stop (s)</label>
          <input id="ms-yue2-idle" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.yue2_idle_stop_s} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-device">Device</label>
          <select id="ms-yue2-device" class="list-select" bind:value={settingsDraft.yue2_device}>
            {#each ENGINE_DEVICES as d (d)}
              <option value={d}>{d === '' ? '(the engine picks)' : d}</option>
            {/each}
          </select>
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-max-seq">Max sequence</label>
          <input id="ms-yue2-max-seq" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.yue2_max_seq}
            aria-describedby="ms-yue2-max-seq-note" />
          <span id="ms-yue2-max-seq-note" class="muted tiny">0 = the model context (24576); lower trades song length for VRAM</span>
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-adapters">Voice adapters folder</label>
          <input id="ms-yue2-adapters" class="text-input" type="text" placeholder="(the models folder's loras)" bind:value={settingsDraft.yue2_adapters_dir} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-yue2-instrumental">Instrumental adapter</label>
          <input id="ms-yue2-instrumental" class="text-input" type="text" placeholder="(YuE2-instrumental-cot-full-loras)" bind:value={settingsDraft.yue2_instrumental_adapter} />
          <span class="muted tiny">a name in the adapters folders, or none; empty = the default adapter</span>
        </div>
      </div>
      <div class="form-row">
        <div class="field">
          <label class="field-label" for="ms-ace-binary">ACE-Step binary</label>
          <input id="ms-ace-binary" class="text-input" type="text" placeholder="(the build folder's ace-server)" bind:value={settingsDraft.acestep_binary} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ace-models">ACE-Step GGUF folder</label>
          <input id="ms-ace-models" class="text-input" type="text" placeholder="(the models folder)" bind:value={settingsDraft.acestep_models_dir} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ace-port">Port</label>
          <input id="ms-ace-port" class="text-input num" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.acestep_port} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ace-idle">Idle stop (s)</label>
          <input id="ms-ace-idle" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.acestep_idle_stop_s} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ace-device">Device</label>
          <select id="ms-ace-device" class="list-select" bind:value={settingsDraft.acestep_device}>
            {#each ENGINE_DEVICES as d (d)}
              <option value={d}>{d === '' ? '(the engine picks)' : d}</option>
            {/each}
          </select>
        </div>
      </div>
      <div class="form-row">
        <div class="field">
          <label class="field-label" for="ms-ac-binary">audio.cpp server</label>
          <input id="ms-ac-binary" class="text-input" type="text" placeholder="(~/.dpc/engines/audio.cpp/v0.9.8-mr3-acemusic/audiocpp_server)" bind:value={settingsDraft.audiocpp_binary} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ac-port">Port</label>
          <input id="ms-ac-port" class="text-input num" type="number" min="0" max="65535" step="1" bind:value={settingsDraft.audiocpp_port} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ac-idle">Idle stop (s)</label>
          <input id="ms-ac-idle" class="text-input num" type="number" min="0" step="1" bind:value={settingsDraft.audiocpp_idle_stop_s} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-ac-models">audio.cpp model packages folder</label>
          <input id="ms-ac-models" class="text-input" type="text" placeholder="(~/.dpc/models/audio-cpp)" bind:value={settingsDraft.audiocpp_models_dir} />
          <span class="muted tiny">vocal separation, ACE Music and YuE2 run on audio.cpp when their packages are in it</span>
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
                      <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_mel_band_roformer_precision}>
                        {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                      </select>
                    {:else if pkg.family === 'yue2'}
                      <!-- One setting for every YuE2 package: one choice for the rows it spans. -->
                      <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="YuE2 precision" bind:value={settingsDraft.audiocpp_yue2_precision}>
                        <!-- No size here: the choice spans rows whose packages differ in size; each row's Size column says it. -->
                        {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{p.label}</option>{/each}
                      </select>
                      {#if yue2Rows > 1}<div class="muted tiny">one choice for all YuE2</div>{/if}
                    {:else if pkg.family === 'qwen3_asr'}
                      <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_qwen3_asr_precision}>
                        {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                      </select>
                    {:else if pkg.family === 'gigaam_asr'}
                      <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_gigaam_asr_precision}>
                        {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                      </select>
                    {:else if !pkg.setting}
                      <!-- One precision, no `[music]` key: the word, no choice. -->
                      <span data-audiocpp-one-precision>{pkg.precision.toUpperCase()}</span>
                    {:else}
                      <select id="ms-ac-precision-{pkg.install_key}" class="list-select" aria-label="{pkg.name} precision" bind:value={settingsDraft.audiocpp_ace_music_precision}>
                        {#each pkg.precisions as p (p.precision)}<option value={p.precision}>{precisionChoiceText(p)}</option>{/each}
                      </select>
                    {/if}
                  </td>
                {/if}
                <td>{chosen ? formatSize(chosen.size_bytes) : '—'}</td>
                <td>{chosen?.vram_mib ? `${(chosen.vram_mib / 1024).toFixed(2)} GiB` : 'not measured'}</td>
                <td class="pkg-status {status.kind}">{status.text}</td>
                <td>
                  {#if unsaved}
                    <!-- Anti's point (team chat 750): a Download before Save would fetch the saved precision. -->
                    <span class="muted tiny" data-audiocpp-save-first>Save to use {draft.toUpperCase()}</span>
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
        <p class="muted tiny">DPC never picks a lower precision for you: choose, Save, then Download. Download shows the size, free space and licence before anything is fetched.</p>
      {/if}
      {#if acPackages.some(pkg => audioCppPackageOffer(pkg, acBinaryPresent)?.kind === 'server_missing')}
        <p class="muted tiny" data-audiocpp-server-missing>{AUDIOCPP_SERVER_MISSING_TEXT}</p>
      {/if}
      {#if acDownloadError}<p class="field-error" role="alert">{acDownloadError}</p>{/if}
      <div class="form-row">
        <div class="field">
          <label class="field-label" for="ms-vs-python">Vocal separator Python</label>
          <input id="ms-vs-python" class="text-input" type="text" placeholder="(~/.dpc/engines/vocal-separator/.venv/...)" bind:value={settingsDraft.vocal_separator_python} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-vs-models">Vocal separator checkpoint folder</label>
          <input id="ms-vs-models" class="text-input" type="text" placeholder="(~/.dpc/models/music/vocal-separator)" bind:value={settingsDraft.vocal_separator_models_dir} />
        </div>
        <div class="field">
          <label class="field-label" for="ms-vs-device">Vocal separator device</label>
          <select id="ms-vs-device" class="list-select" bind:value={settingsDraft.vocal_separator_device}>
            {#each VOCAL_SEPARATOR_DEVICES as d (d)}
              <option value={d}>{d}</option>
            {/each}
          </select>
          <span class="muted tiny">cpu runs it on the Python venv, never on audio.cpp (no GPU card lease); the others use audio.cpp when its package is here</span>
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
          <input id="ms-agent-queue" class="text-input num" type="number" min="1" step="1" bind:value={settingsDraft.agent_queue_max} />
          <span class="muted tiny">an agent's jobs queued or running at once — applies to the next job</span>
        </div>
        <div class="field">
          <label class="field-label" for="ms-turn-jobs">Jobs per turn max</label>
          <input id="ms-turn-jobs" class="text-input num" type="number" min="1" step="1" bind:value={settingsDraft.turn_jobs_max} />
          <span class="muted tiny">applies to the next job</span>
        </div>
        <div class="field">
          <label class="field-label" for="ms-describe-alias">Describe provider</label>
          <input id="ms-describe-alias" class="text-input" type="text" placeholder="auto" bind:value={settingsDraft.describe_alias} />
          <span class="muted tiny">the alias that describes a same-style song's source: auto, none, or a loaded provider</span>
        </div>
        <div class="field">
          <label class="check">
            <input type="checkbox" bind:checked={settingsDraft.auto_align_lyrics} />
            <span class="small">Auto-align lyrics</span>
          </label>
          <label class="check">
            <input type="checkbox" bind:checked={settingsDraft.lrclib_enabled} />
            <span class="small">LRCLIB lookup</span>
          </label>
          <span class="muted tiny">both apply at once</span>
        </div>
        <div class="field">
          <label class="field-label" for="ms-lyrics-transcriber">Lyrics transcription</label>
          <select id="ms-lyrics-transcriber" class="list-select" bind:value={settingsDraft.lyrics_transcriber}>
            {#each LYRICS_TRANSCRIBERS as option (option.value)}
              <option value={option.value}>{option.label}</option>
            {/each}
          </select>
          <span class="muted tiny">what the player's Transcribe hears the words with; the audio.cpp models separate the vocals first and need audio.cpp and their packages (download them above) — applies at once</span>
        </div>
      </div>
      {#if settingsError}
        <p class="field-error" role="alert">{settingsError}</p>
      {:else if settingsSaved}
        <p class="muted tiny" role="status">Saved. Engine keys apply the next time each engine starts; the job limits to the next job; the lyrics keys at once.</p>
      {/if}
      <div class="form-row">
        <button type="button" class="small-btn primary" onclick={saveEngineSettings} disabled={settingsBusy}>
          {settingsBusy ? 'Saving…' : 'Save engine settings'}
        </button>
      </div>
    {/if}
  </section>

  {#if reviewJob}
    <MusicReview job={reviewJob} {classes} onclose={() => musicReviewJobId.set(null)} />
  {/if}

  <section class="card" aria-labelledby="mc-form-label">
    <div class="section-head">
      <span id="mc-form-label" class="section-label">NEW SONG FROM YOUR TEXT</span>
      <span class="muted tiny">{engineChoiceDetail(engineChoice, caps)}</span>
    </div>

    <div class="form-row">
      <div class="field">
        <label class="field-label" for="mc-engine">Engine</label>
        <select id="mc-engine" class="list-select" value={engineOptionValue(selectedEngine, computeNode)} onchange={(e) => pickEngine((e.currentTarget as HTMLSelectElement).value)}
          aria-invalid={!!errors.engine} aria-describedby="mc-engine-error">
          {#each ENGINE_CHOICES as choice (choice.key)}
            <option value={choice.key}>{choice.label} — {engineLicenceLabel(caps, choice.key)}{choice.key === defaultEngineOf(caps) ? ' (default)' : ''}</option>
          {/each}
          <!-- ADR-054: an engine another node shares; S2 runs YuE2 there, the rest is not built yet. -->
          {#each ENGINE_CHOICES as choice (choice.key)}
            {#each remoteEngineSources(caps, choice.key) as src (src.node_id)}
              <option value={engineOptionValue(choice.key, src.node_id)} disabled={!src.runnable} data-remote-engine={src.node_id}>{choice.label} on node {src.label}{src.status === 'unavailable' ? ` (${src.state ?? 'unavailable'})` : ''}{src.runnable || src.status === 'unavailable' ? '' : ' — not yet'}</option>
            {/each}
          {/each}
        </select>
        <p id="mc-engine-error" class="field-error" role="alert">{errors.engine ?? ''}</p>
        {#if aceMusicCredit}
          <!-- ACE Music's licence, section 3: a visible, clickable credit where music is made (Mike, team chat 459). -->
          <p class="engine-credit" data-ace-music-credit>Songs on ACE Music V1 Flash:
            <a href={aceMusicCredit.url} target="_blank" rel="noopener noreferrer">{aceMusicCredit.text}</a></p>
        {/if}
      </div>
      {#if selectedEngine === 'yue2'}
        <div class="field">
          <label class="field-label" for="mc-backbone">Backbone</label>
          <select id="mc-backbone" class="list-select" bind:value={$musicCreateDraft.backbone} onchange={() => clearError('backbone')}
            aria-invalid={!!errors.backbone} aria-describedby="mc-backbone-error">
            {#each BACKBONE_CHOICES as b (b.key)}
              {@const blocked = backboneBlocked(caps, b.key, computeNode)}
              <option value={b.key} disabled={!!blocked}>{b.label}{blocked ? ` (${blocked})` : ''}</option>
            {/each}
          </select>
          <p id="mc-backbone-error" class="field-error" role="alert">{errors.backbone ?? ''}</p>
          {#if runsOn}<p class="muted tiny" data-runs-on>{runsOn}</p>{/if}
        </div>
        <div class="field">
          <label class="field-label" for="mc-voice">Voice (optional)</label>
          <select id="mc-voice" class="list-select" bind:value={$musicCreateDraft.voice} onchange={() => clearError('voice')}
            disabled={runsOnAudioCpp($musicCreateDraft.backbone)}
            aria-invalid={!!errors.voice} aria-describedby="mc-voice-note mc-voice-error">
            <option value="">None</option>
            {#each adapters as a (a.name)}
              <option value={a.name}>{a.name}</option>
            {/each}
          </select>
          <p id="mc-voice-error" class="field-error" role="alert">{errors.voice ?? ''}</p>
        </div>
      {/if}
    </div>
    {#if selectedEngine === 'yue2'}
      {#if $musicCreateDraft.voice && !runsOnAudioCpp($musicCreateDraft.backbone)}
        <div class="form-row">
          <div class="field">
            <label class="field-label" for="mc-voice-music">Voice strength, music half</label>
            <input id="mc-voice-music" class="text-input num" type="number" min="0" max="2" step="0.05"
              bind:value={$musicCreateDraft.voiceMusic} oninput={() => clearError('voice')} />
          </div>
          <div class="field">
            <label class="field-label" for="mc-voice-sound">Voice strength, sound half</label>
            <input id="mc-voice-sound" class="text-input num" type="number" min="0" max="2" step="0.05"
              bind:value={$musicCreateDraft.voiceSound} oninput={() => clearError('voice')} />
          </div>
        </div>
      {/if}
      <p id="mc-voice-note" class="muted tiny">{runsOnAudioCpp($musicCreateDraft.backbone) ? AUDIOCPP_NO_VOICE_TEXT : voiceNoteText(caps, computeNode, adapters.length)}</p>
    {/if}

    <label class="field-label" for="mc-title">Title (optional)</label>
    <input
      id="mc-title"
      class="text-input"
      type="text"
      placeholder="e.g. Neon Rain (used for the take and library track)"
      bind:value={$musicCreateDraft.title}
    />

    <label class="field-label" for="mc-lyrics">Lyrics</label>
    <textarea
      id="mc-lyrics"
      class="text-input lyrics"
      rows="8"
      placeholder={'[verse]\nFirst line of the song\n\n[chorus]\nThe chorus line'}
      bind:value={$musicCreateDraft.lyrics}
      oninput={() => clearError('lyrics')}
      disabled={$musicCreateDraft.instrumental}
      aria-invalid={!!errors.lyrics}
      aria-describedby="mc-lyrics-help mc-lyrics-error"
    ></textarea>
    <p id="mc-lyrics-help" class="muted tiny">Section tags such as [verse], [chorus], [bridge] are allowed. The text is sent exactly as written (line breaks and stress marks stay).</p>
    <div class="form-row">
      <button type="button" class="small-btn" onclick={() => (prepOpen = !prepOpen)} disabled={!canPrepare && !prepOpen}
        aria-expanded={prepOpen}
        title="Counts syllables per line, checks the meter and the stress marks, and finds the stress of Russian words">Prepare lyrics</button>
      <label class="check">
        <input type="checkbox" bind:checked={$musicCreateDraft.instrumental} onchange={() => { clearError('lyrics'); prepOpen = false; }} />
        <span class="small">Instrumental (no lyrics)</span>
      </label>
    </div>
    {#if usedMarks && undoable}
      <p class="muted tiny" role="status">Marked lyrics are in the box: {usedMarks.count} stress {usedMarks.count === 1 ? 'mark' : 'marks'} added.
        <button type="button" class="small-btn" onclick={undoMarks}>Undo</button></p>
    {/if}
    {#if markNote}<p class="warn-text" role="status">{markNote}</p>{/if}
    {#if prepOpen}
      <MusicLyricsPrep text={$musicCreateDraft.lyrics} engine={selectedEngine} onprepared={onPrepared} onuse={useMarked} onclose={() => (prepOpen = false)} />
    {/if}
    {#if instrumentalNote}<p class="muted tiny" role="status">{instrumentalNote}</p>{/if}
    <p id="mc-lyrics-error" class="field-error" role="alert">{errors.lyrics ?? ''}</p>
    {#if takesVocalLanguage(selectedEngine) && !$musicCreateDraft.instrumental}
      <label class="field-label" for="mc-vocal-language">Vocal language</label>
      <select id="mc-vocal-language" class="list-select" bind:value={$musicCreateDraft.vocalLanguage}
        onchange={() => clearError('vocalLanguage')} aria-invalid={!!errors.vocalLanguage} aria-describedby="mc-vocal-language-error">
        <option value="">{VOCAL_LANGUAGE_AUTO}</option>
        {#each VOCAL_LANGUAGES as code (code)}
          <option value={code}>{vocalLanguageLabel(code)}</option>
        {/each}
      </select>
      <p id="mc-vocal-language-error" class="field-error" role="alert">{errors.vocalLanguage ?? ''}</p>
    {/if}

    <label class="field-label" for="mc-style">Style</label>
    <input
      id="mc-style"
      class="text-input"
      type="text"
      placeholder="e.g. indie rock, warm guitars, female vocal"
      bind:value={$musicCreateDraft.style}
      oninput={() => clearError('style')}
      aria-invalid={!!errors.style}
      aria-describedby="mc-style-error"
    />
    <p id="mc-style-error" class="field-error" role="alert">{errors.style ?? ''}</p>

    <div class="form-row">
      <div class="field">
        <label class="field-label" for="mc-variants">Variants</label>
        <input
          id="mc-variants"
          class="text-input num"
          type="number"
          min={limits.variants.min}
          max={limits.variants.max}
          step="1"
          bind:value={$musicCreateDraft.variants}
          oninput={() => clearError('variants')}
          aria-invalid={!!errors.variants}
          aria-describedby="mc-variants-error"
        />
        <p id="mc-variants-error" class="field-error" role="alert">{errors.variants ?? ''}</p>
      </div>
      <div class="field">
        <label class="field-label" for="mc-duration">{selectedEngine === 'yue2' ? 'Length cap (s)' : 'Duration (s)'}</label>
        <input
          id="mc-duration"
          class="text-input num"
          type="number"
          min={limits.duration_s.min}
          max={limits.duration_s.max}
          step="1"
          bind:value={$musicCreateDraft.duration}
          oninput={() => clearError('duration')}
          aria-invalid={!!errors.duration}
          aria-describedby="mc-duration-error mc-duration-warn"
        />
        <p id="mc-duration-error" class="field-error" role="alert">{errors.duration ?? ''}</p>
      </div>
      <div class="field">
        <label class="field-label" for="mc-seed">Seed (optional)</label>
        <input
          id="mc-seed"
          class="text-input num"
          type="text"
          inputmode="numeric"
          placeholder="random"
          bind:value={$musicCreateDraft.seed}
          oninput={() => clearError('seed')}
          aria-invalid={!!errors.seed}
          aria-describedby="mc-seed-error"
        />
        <p id="mc-seed-error" class="field-error" role="alert">{errors.seed ?? ''}</p>
      </div>
    </div>
    {#if capWarning}<p id="mc-duration-warn" class="warn-text" role="status">{capWarning}</p>{/if}
    <p class="muted tiny">Variants {limits.variants.min}–{limits.variants.max} · {selectedEngine === 'yue2' ? 'length cap' : 'duration'} {limits.duration_s.min}–{limits.duration_s.max} s{selectedEngine === 'yue2' ? ' (the song may end earlier; each variant runs on its own seed, seed + 1, …)' : ''} · an empty seed is drawn by DPC.</p>

    <div class="form-row">
      <button type="button" class="small-btn primary big" onclick={generate} disabled={generating || !support.supported}>
        {generating ? 'Sending…' : 'Generate'}
      </button>
      {#if errors.form}<span class="field-error" role="alert">{errors.form}</span>{/if}
      {#if generated}<span class="muted small" role="status">{generated}</span>{/if}
    </div>
    {#if !support.supported}
      <p class="muted small" role="status">Generate is off: {support.reason}</p>
    {/if}
  </section>

  <section class="card" aria-labelledby="mc-jobs-label">
    <div class="section-head">
      <span id="mc-jobs-label" class="section-label">JOBS {#if jobs.length}<span class="count">{jobs.length}</span>{/if}</span>
      {#if jobsState.status === 'loading'}<span class="muted small">Loading…</span>{/if}
    </div>
    {#if jobError}<p class="field-error" role="alert">{jobError}</p>{/if}
    {#if jobsState.status === 'ready' && !jobs.length}<p class="muted small">No songs made yet.</p>{/if}
    <ol class="rows">
      {#each shownJobs as job (job.id)}
        {@const holders = cardHolders(job)}
        <li class="row job" class:current={job.id === $musicReviewJobId} class:failed={job.state === 'failed' || job.state === 'unsupported'}>
          <div class="job-main">
            <span class="track-title" title={jobFullTitle(job)}>{jobTitle(job)}</span>
            <span class="muted tiny job-state" role="status" aria-live="polite">{jobStateText(job)}</span>
            {#if job.state === 'running'}
              <progress class="job-progress" max="1" value={job.progress ?? 0} aria-label="Progress of {jobTitle(job, 40)}"></progress>
            {/if}
            {#if job.type === 'edit'}
              <span class="muted tiny">{editJobLine(job)} · {new Date(job.created_at).toLocaleString()}</span>
            {:else}
              <span class="muted tiny">{jobTypeLabel(job) ? `${jobTypeLabel(job)} · ` : ''}{job.params?.engine === 'yue2' ? 'YuE2' : 'ACE-Step'}{job.compute ? ` ${jobNodeText(job, caps)}` : ''} · {job.params?.variants ?? '?'} × {jobDurationText(job)}{job.params?.seed != null ? ` · seed ${job.params.seed}` : ''}{jobVoiceName(job) ? ` · voice ${jobVoiceName(job)}` : ''} · {new Date(job.created_at).toLocaleString()}</span>
            {/if}
            {#if job.engine_choice?.reason}<span class="muted tiny">{job.engine_choice.reason}</span>{/if}
          </div>
          <span class="row-actions">
            {#each holders as h (h.alias)}
              <button type="button" class="small-btn danger" onclick={() => stopHolder(h.alias)} disabled={jobBusy === `stop:${h.alias}`}
                aria-label="Stop {h.alias} to free the GPU for this job">{jobBusy === `stop:${h.alias}` ? `Stopping ${h.alias}…` : `Stop ${h.alias}`}</button>
            {/each}
            {#if isActive(job)}
              <button type="button" class="small-btn" onclick={() => cancel(job)} disabled={jobBusy === `cancel:${job.id}`} aria-label="Cancel {jobTitle(job, 40)}">Cancel</button>
            {/if}
            {#if hasTakes(job)}
              <button type="button" class="small-btn primary" onclick={() => openReview(job)} aria-pressed={job.id === $musicReviewJobId}>
                {job.state === 'review' ? 'Review' : 'Open'}
              </button>
            {/if}
          </span>
        </li>
      {/each}
    </ol>
    {#if jobs.length > JOB_ROWS}
      <button type="button" class="small-btn more" onclick={() => (showAllJobs = !showAllJobs)}>
        {showAllJobs ? 'Show fewer' : `Show all (${jobs.length})`}
      </button>
    {/if}
  </section>
</div>

<style>
  /* The tutorial link: the webview's default link blue is unreadable on this dark card. */
  [data-agent-music-howto] a {
    color: #58a6ff;
    text-decoration: underline;
  }
  [data-agent-music-howto] a:hover {
    color: #79b8ff;
  }

  .mc-root { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

  .mc-root :global(.card) {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 12px 14px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
  }
  .mc-root :global(.section-head) { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .mc-root :global(.section-head > .section-label) { margin-right: auto; }
  .mc-root :global(.section-label) { font-size: 12px; font-weight: 700; letter-spacing: 0.06em; color: var(--text-secondary, #a9b0bb); }
  .mc-root :global(.count) { margin-left: 4px; color: #c9d1d9; }
  .mc-root :global(.muted) { color: var(--text-secondary, #a9b0bb); }
  .mc-root :global(.small) { font-size: 13px; }
  .mc-root :global(.tiny) { font-size: 12px; }
  .mc-root :global(p) { margin: 0; }
  .mc-root :global(.field-error) { margin: 0; min-height: 0; font-size: 12px; color: #f5a5a5; }
  .mc-root :global(.field-error:empty) { display: none; }

  .mc-root :global(.banner) { display: flex; align-items: center; gap: 12px; justify-content: space-between; padding: 10px 14px; border-radius: 8px; font-size: 14px; }
  .mc-root :global(.banner.info) { background: #1d2a3d; color: #b6d4ff; }
  .mc-root :global(.banner.error) { background: #3d1d1d; color: #f5a5a5; }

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
  .mc-root :global(.small-btn) {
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
  .mc-root :global(.small-btn:hover:not(:disabled)) { background: #2c3036; color: #ffffff; }
  .mc-root :global(.small-btn:disabled) { opacity: 0.5; cursor: default; }
  .mc-root :global(.small-btn.primary) { border-color: #58a6ff; color: #58a6ff; }
  .mc-root :global(.small-btn.danger) { border-color: #8b3a3a; color: #f5a5a5; }
  .mc-root :global(.small-btn.big) { padding: 6px 18px; font-size: 14px; }
  .mc-root :global(.small-btn.more) { align-self: center; }
  .mc-root :global(button:focus-visible),
  .mc-root :global(input:focus-visible),
  .mc-root :global(select:focus-visible),
  .mc-root :global(textarea:focus-visible) { outline: 2px solid #58a6ff; outline-offset: 1px; }

  .mc-root :global(.text-input), .mc-root :global(.list-select) {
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
  .mc-root :global(.text-input[aria-invalid='true']) { border-color: #8b3a3a; }
  .mc-root :global(.text-input:disabled) { opacity: 0.55; }
  .mc-root :global(.text-input.num) { color-scheme: dark; width: 100%; }

  .field-label { font-size: 13px; color: #c9d1d9; }
  .lyrics { width: 100%; resize: vertical; min-height: 120px; font-family: ui-monospace, 'Cascadia Mono', Consolas, monospace; line-height: 1.45; }
  .check { display: flex; align-items: center; gap: 6px; cursor: pointer; }
  .form-row { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
  .field { display: flex; flex-direction: column; gap: 4px; flex: 1 1 120px; min-width: 0; }
  .engine-line { font-size: 13px; color: #c9d1d9; }
  .engine-credit { font-size: 12px; color: #c9d1d9; margin: 2px 0 0; }
  .engine-credit a { color: #58a6ff; text-decoration: underline; }
  .engine-line.warn { color: #f0c674; }
  .warn-text { font-size: 12px; color: #f0c674; }

  .mc-root :global(.rows) { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; }
  .mc-root :global(.row) {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 6px 8px;
    border-radius: 8px;
    background: #22262c;
    border: 1px solid transparent;
    font-size: 13px;
    min-width: 0;
  }
  .mc-root :global(.row.current) { border-color: #58a6ff; background: #232a35; }
  .mc-root :global(.row-actions) { display: flex; gap: 4px; align-items: center; flex: 0 0 auto; flex-wrap: wrap; justify-content: flex-end; }
  .mc-root :global(.track-title) { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .mc-root :global(.tag) { font-size: 11px; padding: 1px 6px; border-radius: 5px; background: #31353d; color: #c9d1d9; white-space: nowrap; }
  .mc-root :global(.tag.warn) { background: #3d3016; color: #f0c674; }
  .mc-root :global(.tag.ok) { background: #1b3323; color: #9fd8ac; }
  .mc-root :global(.qa-details) { margin: 2px 0 0; padding-left: 18px; color: #f0c674; }
  .job { align-items: flex-start; }
  .job.failed .job-state { color: #f5a5a5; }
  .job-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 3px; }
  .job-progress { width: 100%; max-width: 320px; height: 6px; accent-color: #58a6ff; }

  /* The review (MusicReview.svelte) and the reason box (MusicReasonBox.svelte). */
  .mc-root :global(.ab-bar) { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .mc-root :global(.edit-line) { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 0; }
  .mc-root :global(.ab-btn) {
    min-width: 40px;
    height: 36px;
    border-radius: 8px;
    border: 1px solid #3a3f47;
    background: #22262c;
    color: #e8eaed;
    font: inherit;
    font-size: 16px;
    font-weight: 700;
    cursor: pointer;
  }
  .mc-root :global(.ab-btn.on) { border-color: #58a6ff; background: #1d2a3d; color: #58a6ff; }
  .mc-root :global(.ab-btn.decided) { opacity: 0.7; }
  .mc-root :global(.t-btn) {
    width: 44px;
    height: 44px;
    border-radius: 50%;
    border: 1px solid #58a6ff;
    background: #58a6ff;
    color: #0d1117;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    margin-left: 6px;
  }
  .mc-root :global(.t-btn:disabled) { opacity: 0.5; cursor: default; }
  .mc-root :global(.seek-row) { display: flex; align-items: center; gap: 10px; }
  .mc-root :global(.seek) { flex: 1 1 auto; min-width: 0; }
  .mc-root :global(.seek-col) { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
  .mc-root :global(.seek-col .seek) { width: 100%; }
  .mc-root :global(.time) { font-size: 12px; color: var(--text-secondary, #a9b0bb); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .mc-root :global(.level) { font-size: 13px; color: #9fd29f; }
  .mc-root :global(.level.warn) { color: #f0c674; }
  .mc-root :global(.outcome) { font-size: 13px; color: #c9d1d9; }
  .mc-root :global(.take) {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 8px 10px;
    border-radius: 8px;
    background: #22262c;
    border: 1px solid transparent;
  }
  .mc-root :global(.take.current) { border-color: #58a6ff; }
  .mc-root :global(.take-head) { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .mc-root :global(.take-letter) { font-weight: 700; color: #58a6ff; width: 16px; flex: 0 0 auto; }
  .mc-root :global(.take-actions), .mc-root :global(.reason-row) { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
  .mc-root :global(.reason-box) {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid #3a3f47;
    background: #1a1d22;
  }
  .mc-root :global(.reason-row > .text-input) { flex: 1 1 220px; }
  .mc-root :global(.reason-class) { flex: 0 1 260px; }
  .mc-root :global(.reason-suggestions) { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; }
  .mc-root :global(.chip) {
    padding: 2px 8px;
    border-radius: 12px;
    border: 1px solid #3a3f47;
    background: #22262c;
    color: #c9d1d9;
    font: inherit;
    font-size: 12px;
    cursor: pointer;
  }
  .mc-root :global(.chip:hover) { background: #2c3036; color: #ffffff; }
</style>
