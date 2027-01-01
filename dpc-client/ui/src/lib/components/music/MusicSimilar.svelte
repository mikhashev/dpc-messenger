<!-- MusicSimilar.svelte — the "Generate similar" dialog of the player (SPEC flows 10 and 17; ADR-051 row B5). -->
<!--
  Opened from "Same style…" / "Cover…" in the track header and "Similar…" in the mini-player, on the
  current track. One dialog with a mode switch:

  - Same style (`generate_similar`): the engine (YuE2, on the program the report names; ACE-Step's same style was
    withdrawn, Mike 2026-12-21, so its choice is shown disabled with the core's reason), Keep checkboxes with the values the person
    types, the style description built from them until edited, lyrics none / new / reuse (the track's stored
    lyrics, the core fills them); under new the person may type their own text and check it with "Prepare lyrics"
    (MusicLyricsPrep.svelte, as in Create); left empty, the song goes without lyrics (YuE2 writes none). On yue2 the opening section of the track (the first 30 s, or the waveform
    selection) is the song's prompt and is cut off each take, a checked Keep box left empty and an empty style
    are filled by the describer, and "Describe source" fills the fields first for the person to edit; on
    acestep, description or the source's audio as a reference (a timbre reference, marked unverified);
  - Cover (`cover`): "kept from the source: melody and lyrics", a required target style, the engine
    (YuE2's score chain by default, after Ruach Studio, with its caveats, the score choice;
    ACE-Step cover, the fallback the report names when yue2 cannot run), the cover strength
    on acestep. A yue2 cover without lyrics offers "Use acestep cover (no lyrics needed)".

  Variants, and a duration for a same-style song (a cover is as long as its source). Create is off, with
  the reason shown, while the capability report says the mode cannot run (a web track's audio waits for the
  Yandex Music / SoundCloud integration, a yue2 cover without the transcriber). The job joins the jobs list;
  its takes are reviewed in Create like any other.
-->

<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import MusicLyricsPrep from './MusicLyricsPrep.svelte';
  import { stressMarkNote, undoInsertedMarks, type LyricsPrepState } from '$lib/utils/musicLyricsPrep';
  import { describeSource, musicJobs, proposeSong, refreshCapabilities } from '$lib/services/musicJobs';
  import {
    ACESTEP_COVER_OFFER,
    DESCRIBE_NOTE,
    KEEP_FROM_SOURCE,
    KEEP_KEYS,
    KEEP_LABELS,
    REFERENCE_NOTE,
    SECTION,
    SECTION_WORDS_FIRST_LABEL,
    SECTION_WORDS_FIRST_NOTE,
    YUE2_COVER_CAVEATS,
    YUE2_SAME_STYLE_NOTE,
    applyDescription,
    buildSimilarRequest,
    captionFromKeep,
    defaultEngine,
    describerOf,
    emptySimilarForm,
    offersAcestepCover,
    sameStyleAcestepProblem,
    sectionFromRegion,
    similarFieldOf,
    songSupport,
    takesVocalLanguage,
    useAcestepCover,
    validateSimilarForm,
    type SimilarErrors,
    type SimilarForm,
    type SongMode,
    type SongSource,
  } from '$lib/utils/musicSimilar';
  import {
    BACKBONE_CHOICES, VOCAL_LANGUAGES, VOCAL_LANGUAGE_AUTO, VOCAL_LANGUAGE_AUTO_SOURCE, acestepProgramOf, backboneBlocked, runsOnText, vocalLanguageLabel, yue2ProgramOf,
  } from '$lib/utils/musicCreate';

  let { source, mode = 'same_style', region = null, initial = null, onclose, oncreate }: {
    source: SongSource;
    mode?: SongMode;
    /** A form to start from ("Open in form" on a cover job); nothing is sent until the person presses Create. */
    initial?: SimilarForm | null;
    /** The waveform selection, if any: it can become the opening section of a same-style song on yue2. */
    region?: { start: number; end: number } | null;
    onclose: () => void;
    oncreate?: () => void;
  } = $props();

  let form = $state<SimilarForm>(untrack(() => initial ?? emptySimilarForm(source, mode)));
  let errors = $state<SimilarErrors>({});
  let refusalCode = $state('');
  let busy = $state(false);
  let done = $state('');
  let caps = $derived($musicJobs.capabilities);
  let support = $derived(songSupport(caps, form));
  let shownCaption = $derived(form.captionEdited || form.mode === 'cover' ? form.caption : captionFromKeep(form));
  let yue2Same = $derived(form.mode === 'same_style' && form.engine === 'yue2');
  // The line under a cover's engine: audio.cpp status for the selected backbone and SheetSage2.
  let coverRunsOn = $derived(form.mode === 'cover' && form.engine === 'yue2'
    ? runsOnText(caps, form.backbone, null, null, caps?.audiocpp?.packages?.find(p => p.family === 'yue2' && p.backbone === form.backbone) ?? null, false, 'cover')
    : '');
  // The line under a same-style song's engine: audio.cpp status for the selected backbone and audio tokenizer.
  let sameStyleRunsOn = $derived(yue2Same
    ? runsOnText(caps, form.backbone, null, null, caps?.audiocpp?.packages?.find(p => p.family === 'yue2' && p.backbone === (form.backbone || 'stock')) ?? null, false, 'same_style')
    : '');
  // ACE-Step makes no same-style song (Mike's call, 2026-12-21): its choice is shown disabled, with the core's reason.
  let acestepSameStyleProblem = $derived(sameStyleAcestepProblem(caps));
  let describer = $derived(describerOf(caps));
  let selection = $derived(sectionFromRegion(region));
  let describing = $state(false);
  let described = $state('');

  onMount(() => { void refreshCapabilities(); });

  // The engine follows the report (yue2, or acestep when yue2 cannot run) until the person picks one, per mode.
  $effect(() => {
    if (caps && !form.engineChosen) {
      const engine = defaultEngine(caps, form.mode);
      if (untrack(() => form.engine) !== engine) form.engine = engine;
    }
  });

  let offerAcestep = $derived(offersAcestepCover(form, errors.form, refusalCode));

  function pickEngine(e: Event) {
    form.engine = (e.currentTarget as HTMLSelectElement).value as SimilarForm['engine'];
    form.engineChosen = true;
    errors = { ...errors, form: undefined };
    refusalCode = '';
  }

  function takeAcestep() {
    form = useAcestepCover(form);
    errors = { ...errors, form: undefined };
    refusalCode = '';
  }

  // Another track or mode asked for while open: start over on it.
  let lastKey = untrack(() => `${source.id}:${mode}`);
  $effect(() => {
    const key = `${source.id}:${mode}`;
    if (key !== lastKey) {
      lastKey = key;
      form = emptySimilarForm(source, mode);
      errors = {};
      done = '';
    }
  });

  function setMode(m: SongMode) {
    form.mode = m;
    form.caption = '';
    form.captionEdited = false;
    form.engineChosen = false;          // each mode starts on the engine the report gives it
    form.vocalNotes = '';               // a cover's vocal notes belong to that cover; the core's default is used again
    if (caps) form.engine = defaultEngine(caps, m);
    errors = {};
    done = '';
    described = '';
  }

  // -- prepare lyrics (MusicLyricsPrep.svelte), for the person's own text -----------------
  // The check is not recorded in the job: a same-style job takes no `lyrics_prep`.

  let prepOpen = $state(false);
  /** What "Use marked lyrics" replaced, for Undo. */
  let usedMarks = $state<{ lyrics: string; marked: string; count: number } | null>(null);
  let ownLyrics = $derived(form.lyricsText.trim() !== '');
  let markNote = $derived(stressMarkNote(form.lyricsText, form.engine));
  // As in Create: Undo takes out only the marks the marking added, past the person's typing.
  let undoable = $derived(usedMarks !== null
    && undoInsertedMarks(usedMarks.lyrics, usedMarks.marked, form.lyricsText) !== form.lyricsText);

  function useMarked(marked: string, state: LyricsPrepState) {
    usedMarks = { lyrics: form.lyricsText, marked, count: state.record.marks_inserted ?? 0 };
    form.lyricsText = marked;
    prepOpen = false;
  }

  function undoMarks() {
    if (!usedMarks) return;
    form.lyricsText = undoInsertedMarks(usedMarks.lyrics, usedMarks.marked, form.lyricsText);
    usedMarks = null;
  }

  function useSelection() {
    if (!selection) return;
    form.sectionStart = selection.start;
    form.sectionEnd = selection.end;
    errors = { ...errors, form: undefined };
  }

  async function describe() {
    if (describing) return;
    describing = true;
    described = '';
    try {
      const a = await describeSource(source.id);
      if (!a.ok) {
        described = `Not described: ${a.message}`;
        return;
      }
      form = applyDescription(form, a.data.suggestion);
      const by = a.data.description.model ?? a.data.description.alias ?? 'the describer';
      described = a.data.description.free_answer_blank
        ? `Filled from ${by}: the model's free answer came back blank, so the JSON was asked alone; this description is not kept — press Describe again.`
        : `Filled from ${by}${a.data.description.cached ? ' (kept description)' : ''}; edit before Create.`;
    } finally {
      describing = false;
    }
  }

  function onCaption(e: Event) {
    form.caption = (e.currentTarget as HTMLInputElement).value;
    form.captionEdited = true;
    errors = { ...errors, caption: undefined };
  }

  function newKey(): string {
    try {
      return crypto.randomUUID();
    } catch {
      return `k${Date.now()}${Math.random().toString(16).slice(2)}`;
    }
  }

  async function create() {
    if (busy) return;
    done = '';
    refusalCode = '';
    const v = validateSimilarForm({ ...form, caption: shownCaption, captionEdited: true });
    if (!v.ok) {
      errors = v.errors;
      return;
    }
    errors = {};
    busy = true;
    try {
      const a = await proposeSong(v.type, v.trackId, v.params, newKey(), buildSimilarRequest(form, v.params));
      if (!a.ok) {
        errors = { [similarFieldOf(a.field)]: a.message };
        refusalCode = a.code;
        return;
      }
      done = a.data.job.state === 'unsupported'
        ? `Not queued: ${a.data.job.state_reason ?? 'unsupported'}`
        : 'Queued. The new tracks appear in Generated; review them in Create.';
      if (a.data.job.state !== 'unsupported') oncreate?.();
    } finally {
      busy = false;
    }
  }
</script>

<section class="card similar" aria-labelledby="similar-label">
  <div class="section-head">
    <span id="similar-label" class="section-label">GENERATE SIMILAR</span>
    <span class="muted small">from “{source.title}”{source.kind === 'web' ? ' (web track)' : ''}</span>
    <button type="button" class="small-btn head-btn" onclick={onclose} aria-label="Close the generate-similar dialog">×</button>
  </div>

  <div class="switch" role="radiogroup" aria-label="Mode">
    <button type="button" role="radio" aria-checked={form.mode === 'same_style'} class:on={form.mode === 'same_style'}
      onclick={() => setMode('same_style')} title="A new song in the style of this one">Same style</button>
    <button type="button" role="radio" aria-checked={form.mode === 'cover'} class:on={form.mode === 'cover'}
      onclick={() => setMode('cover')} title="The same melody and lyrics, a new arrangement">Cover</button>
  </div>

  {#if form.mode === 'same_style'}
    <div class="form-row">
      <label class="field">
        <span class="field-label">Engine</span>
        <select class="list-select" value={form.engine} onchange={pickEngine}>
          <option value="yue2">{yue2ProgramOf(caps, 'generate_similar')} · continues the track's opening</option>
          <option value="acestep" disabled={acestepSameStyleProblem !== null}>{acestepSameStyleProblem !== null ? 'ACE-Step (withdrawn)' : `${acestepProgramOf(caps, 'generate_similar')} · text2music`}</option>
        </select>
      </label>
      {#if yue2Same}
        <label class="field">
          <span class="field-label">Backbone</span>
          <select class="list-select" bind:value={form.backbone}>
            {#each BACKBONE_CHOICES as b (b.key)}
              {@const blocked = backboneBlocked(caps, b.key, null)}
              <option value={b.key} disabled={!!blocked}>{b.label}{blocked ? ` (${blocked})` : ''}</option>
            {/each}
          </select>
        </label>
        <label class="field">
          <span class="field-label">Opening from (s)</span>
          <input class="text-input num" type="text" inputmode="decimal" bind:value={form.sectionStart} />
        </label>
        <label class="field">
          <span class="field-label">to (s)</span>
          <input class="text-input num" type="text" inputmode="decimal" bind:value={form.sectionEnd} />
        </label>
        <button type="button" class="small-btn" onclick={useSelection} disabled={!selection}
          title={selection ? `Use the waveform selection ${selection.start}–${selection.end} s`
                           : `Select ${SECTION.min}–${SECTION.max} s on the waveform to use it`}>Use selection</button>
      {/if}
    </div>
    {#if acestepSameStyleProblem !== null}<p class="muted tiny" data-acestep-withdrawn>ACE-Step: {acestepSameStyleProblem}</p>{/if}
    {#if yue2Same}
      {#if sameStyleRunsOn}<p class="muted tiny" data-runs-on>{sameStyleRunsOn}</p>{/if}
      <p class="muted tiny">{YUE2_SAME_STYLE_NOTE}</p>
      <label class="words-first" title={SECTION_WORDS_FIRST_NOTE}>
        <input type="checkbox" bind:checked={form.sectionWordsFirst} />
        <span class="small">{SECTION_WORDS_FIRST_LABEL}</span>
      </label>
    {/if}
    <div class="form-row">
      <button type="button" class="small-btn" onclick={describe} disabled={describing || !describer.ok}
        title={describer.ok ? `Ask ${describer.alias ?? 'audio.cpp'} to describe this track and fill the fields` : describer.reason}>
        {describing ? 'Describing…' : 'Describe source'}</button>
      <span class="muted tiny" role="status">{described
        || (!describer.ok ? `No describer: ${describer.reason}` : yue2Same ? DESCRIBE_NOTE : 'Fills the empty fields from the track; edit before Create.')}</span>
    </div>
    <fieldset class="keep">
      <legend class="field-label">Keep (type the value to keep{yue2Same && describer.ok ? ', or leave it empty for the describer' : ''})</legend>
      {#each KEEP_KEYS as k (k)}
        <label class="keep-row">
          <input type="checkbox" bind:checked={form.keep[k]} />
          <span class="small keep-name">{KEEP_LABELS[k]}</span>
          {#if k === 'vocals'}
            <select class="list-select" bind:value={form.keepValues.vocals} disabled={!form.keep.vocals} aria-label="Vocals value">
              <option value="">unknown</option>
              <option value="vocals">vocals</option>
              <option value="instrumental">instrumental</option>
            </select>
          {:else}
            <input class="text-input" type="text" bind:value={form.keepValues[k]} disabled={!form.keep[k]}
              aria-label="{KEEP_LABELS[k]} value"
              placeholder={yue2Same && describer.ok && KEEP_FROM_SOURCE.includes(k) ? 'from the description' : k === 'bpm' ? 'e.g. 96' : ''} />
          {/if}
        </label>
      {/each}
      <p class="field-error" role="alert">{errors.keep ?? ''}</p>
    </fieldset>
  {:else}
    <p class="small">Kept from the source: melody{form.coverLyrics === 'reuse' ? ' and lyrics (the stored ones)' : ''}.</p>
  {/if}

  <label class="field-label" for="similar-title">Title (optional)</label>
  <input id="similar-title" class="text-input" type="text" bind:value={form.title}
    placeholder="e.g. {source.title} rework (used for the take and library track)" />

  <label class="field-label" for="similar-caption">{form.mode === 'cover' ? 'Target style' : 'Style description'}</label>
  <input id="similar-caption" class="text-input" type="text" value={shownCaption} oninput={onCaption}
    placeholder={form.mode === 'cover' ? 'e.g. bossa nova, nylon guitar, soft female vocal'
      : yue2Same && describer.ok ? 'empty: the describer writes it' : 'built from the kept values; edit freely'}
    aria-invalid={!!errors.caption} aria-describedby="similar-caption-error" />
  <p id="similar-caption-error" class="field-error" role="alert">{errors.caption ?? ''}</p>
  {#if form.mode === 'same_style' && !form.captionEdited}
    <p class="muted tiny">Built from the kept values; once edited, Keep no longer rewrites it.</p>
  {/if}

  {#if form.mode === 'same_style'}
    <div class="form-row">
      <label class="field">
        <span class="field-label">Lyrics</span>
        <select class="list-select" bind:value={form.lyricsMode}>
          <option value="none">None (instrumental)</option>
          <option value="new">New (your own text)</option>
          <option value="reuse">Reuse this track's lyrics</option>
        </select>
      </label>
      {#if form.lyricsMode === 'new' && !ownLyrics}
        <label class="field">
          <span class="field-label">Theme (optional)</span>
          <input class="text-input" type="text" bind:value={form.lyricsTheme} placeholder="e.g. night roads" />
        </label>
      {/if}
      {#if form.engine === 'acestep'}
        <label class="field">
          <span class="field-label">Reference</span>
          <select class="list-select" bind:value={form.reference}>
            <option value="description">Description only</option>
            <option value="audio">Use audio as reference (unverified)</option>
          </select>
        </label>
      {/if}
    </div>
    {#if form.lyricsMode === 'new'}
      <label class="field-label" for="similar-lyrics">Your lyrics (optional)</label>
      <textarea id="similar-lyrics" class="text-input lyrics" rows="8" bind:value={form.lyricsText}
        placeholder={'empty: the song is sent without lyrics\n\n[verse]\nFirst line of the song'} aria-describedby="similar-lyrics-help"></textarea>
      <p id="similar-lyrics-help" class="muted tiny">Section tags such as [verse], [chorus], [bridge] are allowed. The text is sent as written, stress marks included.</p>
      <div class="form-row">
        <button type="button" class="small-btn" onclick={() => (prepOpen = !prepOpen)} disabled={!ownLyrics && !prepOpen}
          aria-expanded={prepOpen}
          title="Counts syllables per line, checks the meter and the stress marks, and finds the stress of Russian words">Prepare lyrics</button>
      </div>
      {#if usedMarks && undoable}
        <p class="muted tiny" role="status">Marked lyrics are in the box: {usedMarks.count} stress {usedMarks.count === 1 ? 'mark' : 'marks'} added.
          <button type="button" class="small-btn" onclick={undoMarks}>Undo</button></p>
      {/if}
      {#if markNote}<p class="warn-text" role="status">{markNote}</p>{/if}
      {#if prepOpen}
        <div class="prep-host">
          <MusicLyricsPrep text={form.lyricsText} engine={form.engine} onprepared={() => {}} onuse={useMarked} onclose={() => (prepOpen = false)} />
        </div>
      {/if}
    {/if}
    {#if form.engine === 'acestep' && form.reference === 'audio'}<p class="muted tiny">{REFERENCE_NOTE}</p>{/if}
  {:else}
    <div class="form-row">
      <label class="field">
        <span class="field-label">Engine</span>
        <select class="list-select" value={form.engine} onchange={pickEngine}>
          <option value="yue2">{yue2ProgramOf(caps, 'cover')} · SheetSage2 score</option>
          <option value="acestep">{acestepProgramOf(caps, 'cover')} · cover</option>
        </select>
      </label>
      {#if form.engine === 'yue2'}
        <label class="field">
          <span class="field-label">Backbone</span>
          <select class="list-select" bind:value={form.backbone}>
            {#each BACKBONE_CHOICES as b (b.key)}
              {@const blocked = backboneBlocked(caps, b.key, null)}
              <option value={b.key} disabled={!!blocked}>{b.label}{blocked ? ` (${blocked})` : ''}</option>
            {/each}
          </select>
        </label>
        <label class="field">
          <span class="field-label">Score</span>
          <select class="list-select" bind:value={form.coverScore}>
            <option value="melody">Lead melody (voice + instruments)</option>
            <option value="vocal">Vocal melody only</option>
            <option value="full">Melody and chords</option>
          </select>
        </label>
      {/if}
      <label class="field">
        <span class="field-label">Lyrics</span>
        <select class="list-select" bind:value={form.coverLyrics}>
          <option value="reuse">Keep this track's lyrics</option>
          <option value="none">Without lyrics</option>
        </select>
      </label>
      <label class="field">
        <span class="field-label">Seed (optional)</span>
        <input class="text-input num" type="text" inputmode="numeric" placeholder="random" bind:value={form.seed} />
      </label>
      {#if form.engine === 'acestep'}
        <label class="field">
          <span class="field-label">Cover strength</span>
          <input class="text-input num" type="number" min="0" max="1" step="0.05" bind:value={form.coverStrength}
            title="The share of the engine's steps that hear the source: lower is freer" />
        </label>
      {/if}
    </div>
    {#if form.engine === 'yue2'}
      {#if coverRunsOn}<p class="muted tiny" data-runs-on>{coverRunsOn}</p>{/if}
      <p class="muted tiny">{YUE2_COVER_CAVEATS}</p>
    {/if}
    {#if form.engine === 'acestep'}<p class="muted tiny">The cover is as long as the source; it works without lyrics.</p>{/if}
  {/if}

  {#if takesVocalLanguage(form)}
    <div class="form-row">
      <label class="field">
        <span class="field-label">Vocal language</span>
        <select class="list-select" bind:value={form.vocalLanguage}>
          <option value="">{form.mode === 'same_style' && form.lyricsMode === 'new'
            ? VOCAL_LANGUAGE_AUTO_SOURCE : VOCAL_LANGUAGE_AUTO}</option>
          {#each VOCAL_LANGUAGES as code (code)}
            <option value={code}>{vocalLanguageLabel(code)}</option>
          {/each}
        </select>
      </label>
    </div>
  {/if}

  <div class="form-row">
    <label class="field">
      <span class="field-label">Variants</span>
      <input class="text-input num" type="number" min="1" max="4" step="1" bind:value={form.variants} aria-invalid={!!errors.variants} />
    </label>
    {#if form.mode !== 'cover'}
      <label class="field">
        <span class="field-label">{yue2Same ? 'New part (s)' : 'Duration (s)'}</span>
        <input class="text-input num" type="text" inputmode="decimal" bind:value={form.durationS} aria-invalid={!!errors.duration} />
      </label>
    {/if}
  </div>
  <p class="field-error" role="alert">{errors.variants ?? errors.duration ?? ''}</p>
  <p class="field-error" role="alert">{errors.source ?? errors.form ?? ''}</p>
  {#if offerAcestep}
    <div class="form-row">
      <button type="button" class="small-btn" onclick={takeAcestep}>{ACESTEP_COVER_OFFER}</button>
    </div>
  {/if}

  <div class="form-row">
    <button type="button" class="small-btn primary" onclick={create} disabled={busy || !support.ok}
      title={support.ok ? support.reason : `Not available: ${support.reason}`}>{busy ? 'Creating…' : 'Create'}</button>
    {#if !support.ok}<span class="muted tiny" role="status">{support.reason}</span>{/if}
  </div>
  {#if done}<p class="small" role="status">{done}</p>{/if}
</section>

<style>
  .card {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 12px 14px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #2c3036);
    border-radius: 10px;
  }
  .section-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .section-label { font-size: 12px; font-weight: 700; letter-spacing: 0.06em; color: var(--text-secondary, #a9b0bb); }
  .head-btn { margin-left: auto; }
  .muted { color: var(--text-secondary, #a9b0bb); }
  .small { font-size: 13px; margin: 0; }
  .tiny { font-size: 12px; margin: 0; }
  .field-error { margin: 0; color: #f5a5a5; font-size: 12px; }
  .field-error:empty { display: none; }
  .field-label { font-size: 12px; color: var(--text-secondary, #a9b0bb); }
  .switch { display: inline-flex; gap: 0; align-self: flex-start; border: 1px solid #3a3f46; border-radius: 6px; overflow: hidden; }
  .switch button { padding: 4px 14px; background: transparent; color: #c9d1d9; border: 0; cursor: pointer; font-size: 13px; }
  .switch button.on { background: #1f3a5f; color: #ffffff; }
  .keep { display: flex; flex-direction: column; gap: 4px; border: 0; padding: 0; margin: 0; }
  .keep-row { display: grid; grid-template-columns: auto 140px minmax(0, 1fr); align-items: center; gap: 8px; }
  .words-first { display: flex; align-items: center; gap: 8px; }
  .keep-name { white-space: nowrap; }
  .lyrics { width: 100%; box-sizing: border-box; resize: vertical; min-height: 120px; font-family: ui-monospace, 'Cascadia Mono', Consolas, monospace; line-height: 1.45; }
  .warn-text { margin: 0; font-size: 12px; color: #f0c674; }
  /* MusicLyricsPrep takes its look from MusicCreate's root; here these rules give it the same. */
  .prep-host :global(.card) { display: flex; flex-direction: column; gap: 8px; padding: 10px 12px; background: var(--bg-primary, #14161a); border: 1px solid var(--border-color, #2c3036); border-radius: 8px; }
  .prep-host :global(.section-head), .prep-host :global(.form-row) { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .prep-host :global(.section-label) { font-size: 12px; font-weight: 700; letter-spacing: 0.06em; color: var(--text-secondary, #a9b0bb); }
  .prep-host :global(.muted) { color: var(--text-secondary, #a9b0bb); }
  .prep-host :global(.small) { font-size: 13px; }
  .prep-host :global(.tiny) { font-size: 12px; }
  .prep-host :global(p) { margin: 0; }
  .prep-host :global(.field-error) { font-size: 12px; color: #f5a5a5; }
  .prep-host :global(.warn-text) { font-size: 12px; color: #f0c674; }
  .prep-host :global(.small-btn), .prep-host :global(.chip) { padding: 3px 10px; border-radius: 6px; border: 1px solid #3a3f46; background: transparent; color: #c9d1d9; font-size: 12px; cursor: pointer; }
  .prep-host :global(.chip) { border-radius: 12px; padding: 2px 8px; }
  .prep-host :global(.small-btn:hover:not(:disabled)), .prep-host :global(.chip:hover) { background: #2c3036; color: #ffffff; }
  .prep-host :global(.small-btn:disabled) { opacity: 0.5; cursor: default; }
  .prep-host :global(.small-btn.primary) { border-color: #58a6ff; color: #58a6ff; }
  .prep-host :global(.tag) { font-size: 11px; padding: 1px 6px; border-radius: 5px; background: #31353d; color: #c9d1d9; white-space: nowrap; }
  .prep-host :global(.tag.warn) { background: #3d3016; color: #f0c674; }
  .form-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; }
  .field { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
  .text-input, .list-select {
    padding: 4px 8px;
    border-radius: 6px;
    border: 1px solid #3a3f46;
    background: var(--bg-primary, #14161a);
    color: var(--text-primary, #e8eaed);
    font-size: 13px;
    min-width: 0;
  }
  .text-input.num { width: 90px; }
  .text-input[aria-invalid='true'] { border-color: #8b3a3a; }
  .text-input:disabled, .list-select:disabled { opacity: 0.55; }
  .small-btn {
    padding: 3px 10px;
    border-radius: 6px;
    border: 1px solid #3a3f46;
    background: transparent;
    color: #c9d1d9;
    font-size: 13px;
    cursor: pointer;
  }
  .small-btn:hover:not(:disabled) { background: #2c3036; color: #ffffff; }
  .small-btn:disabled { opacity: 0.5; cursor: default; }
  .small-btn.primary { border-color: #58a6ff; color: #58a6ff; }
  button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible { outline: 2px solid #58a6ff; outline-offset: 1px; }
  @media (max-width: 480px) {
    .keep-row { grid-template-columns: auto minmax(0, 1fr); }
    .keep-row .text-input, .keep-row .list-select { grid-column: 1 / -1; }
  }
</style>
