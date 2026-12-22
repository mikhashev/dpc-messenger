// The Music Player's Create panel: pure rules (SPEC flow "song from own text", §5, §8,
// §12 decisions 29, 32-37; ADR-051 D30-D33).
//
// The panel (components/music/MusicCreate.svelte, MusicReview.svelte) and its service
// (services/musicJobs.ts) call these; nothing here touches the DOM, the audio element or
// the socket, so every rule is tested in musicCreate.test.ts.
//
// - the form mirrors the core's `normalize_params_from_text` limits (job_schemas.py), so
//   a bad value is named before anything is sent; the core stays the authority and its
//   `field` error is shown on the same input;
// - jobs arrive by `music_job_updated` events and by command answers, in any order: a job
//   never returns to an earlier state, so the copy with more history (then the later
//   `updated_at`) wins;
// - level matching (decision 37: a plain A/B at matched loudness, display gain only): the
//   louder takes are turned down to the quietest one's integrated loudness; nothing is
//   turned up, since `HTMLAudioElement.volume` stops at 1;
// - the A/B switch keeps the position, clamped to the other take's length;
// - a Discard or "None of these" needs a reason: text, a class, or both (decision 35);
// - three engines (decision 40, Mike #198; ADR-058 decision 4): yue2 (the default), acestep and
//   acemusic (ACE Music V1 Flash on audio.cpp, new songs from text only, never the default), each
//   with its own duration limits; for yue2 the duration is a cap, and the form warns when the cap
//   looks short for the lyrics (an estimate: ~10 s per sung line plus a ~20 s intro).

import { missingBytes, missingFilesText } from './downloadProgress';
import { lyricsPrepFor, type LyricsPrepState } from './musicLyricsPrep';
import type { TakeQc } from './musicQc';

// -- records from the core (music/job_schemas.py, capabilities.py) -----------------

export type JobState = 'queued' | 'running' | 'review' | 'accepted' | 'rejected' | 'failed' | 'cancelled' | 'unsupported';

export interface CardHolder {
    alias: string;
    engine: string | null;
}

export interface MusicRequest {
    message_id?: string;
    text?: string;
    title?: string;
    asked?: Record<string, unknown>;
    changes?: (string | Record<string, unknown>)[];
    surface?: string;
    form?: Record<string, unknown>;
}

export interface MusicJob {
    id: string;
    type: string;
    media_kind?: 'audio' | 'image' | 'video' | string | null;
    state: JobState | string;
    state_reason?: string | null;
    progress?: number;
    take_ids?: string[];
    params: Record<string, any>;
    prompt?: string | null;
    request?: MusicRequest | null;
    created_at: string;
    updated_at?: string;
    history?: { state: string; at: string; reason: string | null }[];
    card_wait?: { holders: CardHolder[]; since: string } | null;
    engine_choice?: EngineChoice | null;
    /** An edit job's (ADR-051 row B4): the action, the intent region, the library track it edits. */
    action?: string | null;
    region?: { t_start: number; t_end: number } | null;
    track_id?: string | null;
    /** ADR-054 S2: the node whose engine runs the job; absent for this node's own engines. */
    compute?: JobCompute | null;
}

/** Where a job's engine step runs when not here (core `job_schemas.check_compute`). */
export interface JobCompute {
    kind: 'remote_node';
    node_id: string;
}

/** What a rule chose for a job from what the job is (core `job_schemas`, `engine_choice`):
 *  the engine, the adapters it added, the fallback, and the sentence the job card shows. */
export interface EngineChoice {
    rule: string;
    engine: string;
    adapters: string[];
    fallback: string | null;
    reason: string;
    at?: string;
    fell_back?: { from: string; adapters: string[]; why: string; at: string } | null;
}

/** A take's `loudness` record (core `loudness.py`). */
export interface TakeLoudness {
    lufs_i: number;
    lra: number | null;
    true_peak_dbtp: number | null;
    measured_by: string;
    measured_at: string;
}

/** One stage-1 QA gate of a take's `qa_report` (core `qa.py`). */
export interface TakeQaGate {
    status: 'pass' | 'fail' | 'not_measured' | string;
    detail: string;
}

/** A take's stage-1 QA report: four gates and a verdict. Seams and lyrics WER are advisory and never gate. */
export interface TakeQaReport {
    stage: number;
    verdict: 'passed' | 'failed' | 'not_measured' | string;
    gates: Record<string, TakeQaGate>;
    advisory?: Record<string, { status: string; reason?: string }>;
    measurements?: Record<string, unknown>;
    note?: string | null;
}

export interface MusicTake {
    id: string;
    job_id: string;
    variant: number;
    title: string;
    file: { uri: string; content_hash: string | null; sample_rate?: number | null; channels?: number | null; duration_s?: number | null };
    decision: 'pending' | 'accepted' | 'rejected' | string;
    seed?: number;
    synth_batch_size?: number;
    synth_batch_index?: number;
    duration_requested_s?: number;
    library_track_id?: string | null;
    reason_text?: string | null;
    reason_class?: string | null;
    decided_at?: string | null;
    loudness?: TakeLoudness | null;
    /** The stage-1 `mp.qa/1`, or null when it could not be filled (the report says why). */
    qa?: Record<string, unknown> | null;
    qa_report?: TakeQaReport | null;
    /** The take's `mp.qc/1` (stage-1 summary beside the judge's result), absent on a take made before QC. */
    qc?: TakeQc | null;
    engine?: string | null;
    lm_seed?: number | null;
    stem?: 'vocal' | 'accompaniment' | string | null;
}

export type EngineState = 'not_built' | 'not_installed' | 'stopped' | 'starting' | 'running' | 'error';

/** `EngineStatus.as_dict()` (the event) or `SupervisedEngine.details()` (the command). */
export interface MusicEngine {
    id?: string;
    /** The job-param word: 'yue2', 'acestep' or 'acemusic'. */
    key?: string | null;
    name?: string;
    state: EngineState | string;
    available?: boolean;
    reason: string;
    version?: string | null;
    busy?: boolean;
    /** A start by hand waiting for the card (the core's `card_wait`): what is letting go and for how
     *  long, `text` being the person's line; null when nothing waits. */
    card_wait?: MusicEngineCardWait | null;
}

export interface MusicEngineCardWait {
    text: string;
    behind?: string[];
    wait_s?: number | null;
    known?: boolean;
    /** The figure is the longest the wait can take, not an estimate. */
    upper_bound?: boolean;
}

export interface FailureClass {
    id: string;
    meaning: string;
}

/** A voice or style adapter yue2.cpp can stack (capabilities `engines.yue2.adapters`). */
export interface EngineAdapter {
    name: string;
    file?: string;
    /** 'instrumental' for the adapter an Instrumental job gets by itself (not a voice choice). */
    kind?: 'voice' | 'instrumental' | 'other' | string;
    layout?: 'split' | 'whole' | string | null;
    halves?: string[];
}

/** One engine in the capability report (`engines.<key>`). */
export interface EngineInfo extends MusicEngine {
    default?: boolean;
    configured_default?: boolean;
    licence_key?: string;
    non_commercial?: boolean | null;
    licence_summary?: string;
    limits?: Record<string, any>;
    /** `audiocpp` on `stock`: audio.cpp's 3B package, which runs a stock job when it is here (core
     *  `runner.yue2_on_audiocpp`). */
    backbones?: Record<string, { present: boolean; file?: string; reason?: string | null;
                                 audiocpp?: { present: boolean; reason?: string | null; precision?: string } }>;
    backbone_default?: string;
    adapters?: EngineAdapter[];
    adapter_note?: string;
    /** What the Create panel's install line needs (core `install_info`): whether the engine program
     *  and its model files are here, and the model files' download (`yue2-models`, `acestep-models`). */
    install?: EngineInstall;
    /** The credit the engine's licence asks the player to show (ACE Music: its section 3). */
    attribution?: EngineAttribution;
    /** ACE-Step and YuE2 (core `acestep_runs_on_by_job`, `yue2_runs_on`): where each job type runs now, `audio.cpp`, or
     *  `acestep.cpp` / `yue2.cpp`; `engine` null for a job type ACE-Step no longer makes (same style, a song from a
     *  track's lyrics), `reason` then the withdrawal's words. YuE2's is for the stock backbone and no adapter. An older
     *  core, and a peer's report, has none. */
    runs_on_by_job?: Record<string, RunsOn>;
    /** YuE2 only (core `yue2_runs_on`): where a song from text runs on each backbone, with no adapter. */
    runs_on_by_backbone?: Record<string, RunsOn>;
    /** YuE2 only: where a song from text runs on the stock backbone with an adapter. */
    runs_on_with_adapter?: RunsOn;
}

/** One answer of the report's `runs_on*` fields: the program that does the work, and what makes it so. */
export interface RunsOn {
    engine: string | null;
    reason?: string;
}

export interface EngineAttribution {
    text: string;
    url: string;
}

export interface EngineInstall {
    binary_present: boolean;
    model_files_present: boolean;
    /** null: nothing to download (audio.cpp's own entry when its server is here or cannot be offered). */
    download_name: string | null;
    /** What the audio.cpp server's download fetches (audio.cpp's own entry only). */
    size_bytes?: number | null;
    /** The word `install_music_model_files` takes when it is not the engine's own key: ACE-Step's audio.cpp package
     *  (`ace_step`) while acestep.cpp is not here and audio.cpp is. */
    install_key?: string;
}

/** What the engine card offers for a not-installed engine: the model files' download when only
 *  they are missing, a plain line when the program itself is missing (`engineProgramMissingText`),
 *  else nothing. Read from the live state and the report's `install`. */
export type EngineInstallOffer =
    | { kind: 'model_files'; downloadName: string; installKey?: string }
    | { kind: 'program_missing' }
    | null;

export function engineInstallOffer(engine: MusicEngine | null | undefined,
                                   info: EngineInfo | null | undefined): EngineInstallOffer {
    const install = info?.install;
    if (!engine || engine.state !== 'not_installed' || !install) return null;
    if (!install.binary_present) return { kind: 'program_missing' };
    if (!install.model_files_present) return { kind: 'model_files', downloadName: install.download_name ?? '', installKey: install.install_key };
    return null;
}

/** One precision of an audio.cpp model package (core `AudioCppServer.packages`). */
export interface AudioCppPrecision {
    precision: string;
    label: string;
    size_bytes: number;
    /** The expected peak VRAM in MiB, null when nobody has measured it. */
    vram_mib: number | null;
    vram_note: string;
    present: boolean;
}

/** An audio.cpp model package DPC runs: the `[music]` key that chooses its precision, the chosen one,
 *  whether it is here, and its download through the consent dialog (`install_key` is what
 *  `install_music_model_files` takes). */
export interface AudioCppPackage {
    family: string;
    /** A YuE2 package's backbone (`rs-ftw-4.6b-v2`, `rs-ftw-4.6b`); null for the others. */
    backbone?: string | null;
    name: string;
    /** The `[music]` key that chooses the precision; null for a package that has one precision only (SheetSage2). */
    setting: string | null;
    precision: string;
    present: boolean;
    download_name: string;
    install_key: string;
    licence?: { key: string; url?: string; note?: string };
    precisions: AudioCppPrecision[];
    /** The chosen precision's files not in place, and how many it has (team chat 751); absent from an
     *  older backend. Fewer missing than the count: a package that lost a file. */
    missing_files?: { name: string; size_bytes: number }[];
    file_count?: number;
}

/** A precision as the settings table's choice lists it: the label and its size (VRAM and presence have
 *  their own columns). */
export function precisionChoiceText(p: AudioCppPrecision): string {
    return `${p.label} — ${(p.size_bytes / 1e9).toFixed(2)} GB`;
}

/** The settings table's «On this machine» cell: Downloaded, «1 of 6 files missing: …», or Not downloaded. */
export function packageStatusText(pkg: AudioCppPackage): { text: string; kind: 'ok' | 'partial' | 'none' } {
    if (pkg.present) return { text: 'Downloaded', kind: 'ok' };
    const partly = missingFilesText(pkg.missing_files, pkg.file_count);
    return partly ? { text: partly, kind: 'partial' } : { text: 'Not downloaded', kind: 'none' };
}

/** The precision a package row's Size and Peak VRAM columns show: the one chosen in the form (`draft`, '' when
 *  nothing is chosen yet), else the saved one; undefined when the package is not offered at it. */
export function precisionShown(pkg: AudioCppPackage, draft?: string | null): AudioCppPrecision | undefined {
    const word = draft || pkg.precision;
    return pkg.precisions.find(p => p.precision === word);
}

/** What the engine settings show beside a package: its Download button when the chosen precision is
 *  missing and the audio.cpp server is here; nothing to press when the server itself is missing (it has a
 *  Download of its own, `audioCppServerOffer`); nothing when the package is here. */
export type AudioCppPackageOffer =
    | { kind: 'download'; installKey: string; label: string; sizeBytes: number | null }
    | { kind: 'server_missing' }
    | null;

export function audioCppPackageOffer(pkg: AudioCppPackage | null | undefined,
                                     binaryPresent: boolean | null | undefined): AudioCppPackageOffer {
    if (!pkg || pkg.present) return null;
    if (!binaryPresent) return { kind: 'server_missing' };
    const chosen = pkg.precisions.find(p => p.precision === pkg.precision);
    // What Download fetches: the missing files when the backend lists them (one lost file is 1.4 KB, not the
    // whole package), else the chosen precision's size.
    const missing = pkg.missing_files?.length ? missingBytes(pkg.missing_files) : null;
    return { kind: 'download', installKey: pkg.install_key,
             label: `${pkg.name} ${chosen?.label ?? pkg.precision.toUpperCase()}`,
             sizeBytes: missing ?? chosen?.size_bytes ?? null };
}

/** The line above the audio.cpp server's Download button. */
export const AUDIOCPP_SERVER_MISSING_TEXT =
    'audio.cpp is the program that runs DPC\'s sound models on this computer: making songs, separating vocals, ' +
    'writing down lyrics and turning voice messages into text. It is not installed yet, so the models below cannot be ' +
    'downloaded or used. Download it first, once for all of them. You confirm the size and the folder before ' +
    'anything is fetched, and can cancel and continue later.';

/** What the engine settings show for the audio.cpp server: its Download while it is missing and DPC has a build
 *  for this machine, else the core's reason (no build here, or the server field names a file that is not there);
 *  nothing when the server is here or the core says nothing of it. */
export type AudioCppServerOffer =
    | { kind: 'download'; sizeBytes: number | null }
    | { kind: 'not_offered'; reason: string }
    | null;

export function audioCppServerOffer(caps: MusicCapabilities | null | undefined): AudioCppServerOffer {
    const install = caps?.audiocpp?.install;
    if (!install || install.binary_present) return null;
    if (install.download_name) return { kind: 'download', sizeBytes: install.size_bytes ?? null };
    return { kind: 'not_offered', reason: caps?.audiocpp?.reason || 'audio.cpp is not installed.' };
}

/** What Create says when nothing here can run `label`: what is missing and where its Download is. A core
 *  without an audio.cpp entry gets the plain line about the engine's own program. */
export function engineProgramMissingText(label: string, caps: MusicCapabilities | null | undefined): string {
    const server = audioCppServerOffer(caps);
    if (server?.kind === 'download') {
        return `Nothing here can run ${label} yet: the audio.cpp server is not installed. Download it in ` +
            "Engine settings… below (beside the audio.cpp fields), then the engine's model package there.";
    }
    if (server?.kind === 'not_offered') return `Nothing here can run ${label} yet: ${server.reason}`;
    if (caps?.audiocpp?.install?.binary_present) {
        return `Nothing here can run ${label} yet: the audio.cpp server is installed, its model package for this ` +
            'engine is not. Download it in Engine settings… below, in the audio.cpp table.';
    }
    return programMissingText(label);
}

/** The plain line when the engine's own program is missing: no download is offered for it. */
export function programMissingText(label: string): string {
    return `The ${label} program itself is not installed yet. DPC cannot download it for you yet; ` +
        'it has to be built by hand (the engine line above says what is missing).';
}

export interface MusicCapabilities {
    engine?: MusicEngine;
    engines?: Record<string, EngineInfo>;
    /** audio.cpp's own entry (ADR-058), with the model packages DPC runs on it. */
    audiocpp?: (EngineInfo & { packages?: AudioCppPackage[] }) | null;
    default_engine?: string;
    configured_default_engine?: string;
    default_engine_fallback_reason?: string | null;
    /** What each rule would choose now (core `MusicCapabilities.engine_choice_rules`). */
    engine_choice_rules?: Record<string, Omit<EngineChoice, 'at' | 'fell_back'> | null>;
    job_types?: Record<string, { status: string; reason: string; uses_card?: boolean }>;
    /** The cover's status per engine for the stock backbone, and `cover_by_backbone` for each YuE2 backbone (core
     *  `MusicCapabilities._cover_problem`; an older core, a peer, has no `cover_by_backbone`). */
    features?: { cover?: { cover_engines?: Record<string, { status: string; reason?: string }>;
                           cover_by_backbone?: Record<string, { status: string; reason?: string }> };
                 /** Same style on yue2: the status per engine, and for each YuE2 backbone (core
                  *  `MusicCapabilities._same_style_problem`, the rule the job's refusal uses too). */
                 same_style?: { same_style_engines?: Record<string, { status: string; reason?: string }>;
                                same_style_by_backbone?: Record<string, { status: string; reason?: string }> };
                 /** The describer's status (core `MusicCapabilities.describer_status`). */
                 describe?: { status: string; alias?: string | null; runs_on?: string | null; reason?: string } };
    /** Each comment / edit action's `{status, reason}` (SPEC §7 `actions`). */
    actions?: Record<string, { status: string; reason: string }>;
    limits?: { generate_from_text?: Partial<FromTextLimits> & Record<string, any>; edit?: Record<string, any> };
    take_decisions?: { failure_classes?: FailureClass[]; max_reason_text?: number };
    /** ADR-054: where a music job can run: this node first (`local`), then each connected peer that
     *  shares a step, as a `remote_node` source. */
    compute_sources?: (ComputeSource | LocalComputeSource)[];
}

/** This node's own engines in `compute_sources` (their details are in `engines`). */
export interface LocalComputeSource {
    kind: 'local';
    engines: string[];
}

/** One step a peer shares (core `peer_report`): `shared`, `not_shared` or `unavailable`, and the
 *  engine status word of a shared engine step. */
export interface PeerStep {
    status: 'shared' | 'not_shared' | 'unavailable';
    state?: string;
}

/** A peer's report, merged by the core (`merge_peer_reports`). */
export interface ComputeSource {
    kind: 'remote_node';
    node_id: string;
    name?: string | null;
    steps: Record<string, PeerStep>;
    adapters: { name: string; kind: string; note?: string }[];
}

/** The step an engine generates with on another node (core `GENERATE_STEPS`). */
const GENERATE_STEPS: Partial<Record<EngineKey, string>> = { yue2: 'yue2.synth', acestep: 'acestep.generate' };

/** The engines Create can run on another node in this version (ADR-054 S2: `yue2.synth` only). */
export const REMOTE_RUNNABLE_ENGINES: readonly EngineKey[] = ['yue2'];

function remoteSource(caps: MusicCapabilities | null | undefined, nodeId: string): ComputeSource | null {
    for (const src of caps?.compute_sources ?? []) {
        if (src?.kind === 'remote_node' && src.node_id === nodeId) return src;
    }
    return null;
}

/** The peers that offer `key` for generation: shared, or shared but unavailable now (with the
 *  engine's word). A step a peer does not share is never offered (ADR-054 D7). `runnable`: Create
 *  can run it now (shared, and an engine this version runs on another node). */
export function remoteEngineSources(caps: MusicCapabilities | null | undefined, key: EngineKey):
        { node_id: string; label: string; status: PeerStep['status']; state?: string; runnable: boolean }[] {
    const out = [];
    for (const src of caps?.compute_sources ?? []) {
        const stepName = GENERATE_STEPS[key];
        if (src?.kind !== 'remote_node' || !stepName) continue;   // no node shares ACE Music
        const step = src.steps?.[stepName];
        if (!step || (step.status !== 'shared' && step.status !== 'unavailable')) continue;
        const name = typeof src.name === 'string' && src.name.trim() ? src.name.trim() : src.node_id.slice(0, 20);
        out.push({ node_id: src.node_id, label: name, status: step.status, state: step.state,
                   runnable: step.status === 'shared' && REMOTE_RUNNABLE_ENGINES.includes(key) });
    }
    return out;
}

/** The Engine select's value: the engine word, or `engine@node` for an engine another node shares. */
export function engineOptionValue(key: EngineKey, nodeId?: string | null): string {
    return nodeId ? `${key}@${nodeId}` : key;
}

/** The engine and the node (null: this node) an Engine select value names. */
export function parseEngineOption(value: string): { engine: EngineKey; node: string | null } {
    const at = value.indexOf('@');
    const word = at < 0 ? value : value.slice(0, at);
    const node = at < 0 ? '' : value.slice(at + 1);
    return { engine: isEngineKey(word) ? word : 'yue2', node: node.startsWith('dpc-node-') ? node : null };
}

/** The job's `compute` for a form whose engine runs on another node, else undefined. */
export function computeOf(form: Pick<FromTextForm, 'computeNode'>): JobCompute | undefined {
    return form.computeNode ? { kind: 'remote_node', node_id: form.computeNode } : undefined;
}

/** The voice adapters another node shares (its report's, the instrumental one left to the core's rule). */
export function remoteAdapters(caps: MusicCapabilities | null | undefined, nodeId: string): EngineAdapter[] {
    const list = (remoteSource(caps, nodeId)?.adapters ?? []).filter(a => a.kind !== 'instrumental');
    return list.map((a): EngineAdapter => ({ name: a.name, kind: a.kind })).sort((a, b) => a.name.localeCompare(b.name));
}

/** The line under the Voice select: this node's adapter note and, with none found, where they would be; for an
 *  engine on another node, that node's name when it shares no voice adapter (this node's note is not its). */
export function voiceNoteText(caps: MusicCapabilities | null | undefined, nodeId: string | null | undefined,
                              adapterCount: number): string {
    if (!nodeId) return `${caps?.engines?.yue2?.adapter_note ?? VOICE_NOTE}${adapterCount ? '' : ' No adapters were found in the adapters folder.'}`;
    if (adapterCount) return VOICE_NOTE;
    const name = remoteSource(caps, nodeId)?.name?.trim() || nodeId.slice(0, 20);
    return `Node ${name} shares no voice adapters.`;
}

/** Whether Generate can run on another node's engine: its step shared now, and an engine this version runs there. */
export function remoteSupport(caps: MusicCapabilities | null | undefined, nodeId: string, key: EngineKey):
        { supported: boolean; reason: string } {
    const src = remoteSource(caps, nodeId);
    const name = src?.name?.trim() || nodeId.slice(0, 20);
    if (!src) return { supported: false, reason: `node ${name} has not said which music steps it shares` };
    if (!REMOTE_RUNNABLE_ENGINES.includes(key)) return { supported: false, reason: `only YuE2 runs on another node in this version` };
    const stepName = GENERATE_STEPS[key];
    const step = stepName ? src.steps?.[stepName] : undefined;
    if (step?.status === 'shared') return { supported: true, reason: '' };
    return { supported: false, reason: step?.status === 'unavailable'
        ? `YuE2 on node ${name} cannot run now (${step.state ?? 'unavailable'})` : `node ${name} does not share YuE2` };
}

/** The line under Instrumental for a job on another node's YuE2 (the core's rule, `remote_engine.remote_job_params`):
 *  its shared instrumental adapter, or why the job would be refused without one. */
export function remoteInstrumentalText(form: Pick<FromTextForm, 'instrumental'>, caps: MusicCapabilities | null | undefined,
                                       nodeId: string): string {
    if (!form.instrumental) return '';
    const src = remoteSource(caps, nodeId);
    const name = src?.name?.trim() || nodeId.slice(0, 20);
    const adapter = (src?.adapters ?? []).find(a => a.kind === 'instrumental');
    return adapter ? `Runs on YuE2 on node ${name} with its instrumental adapter ${adapter.name}.`
        : `Node ${name} does not share its instrumental adapter, so an Instrumental job on its YuE2 is refused.`;
}

/** "on node X" for a job whose engine ran on another node, from the sources' names; '' for a local job. */
export function jobNodeText(job: Pick<MusicJob, 'compute'>, caps: MusicCapabilities | null | undefined): string {
    const node = job.compute?.node_id;
    if (!node) return '';
    const name = remoteSource(caps, node)?.name?.trim();
    return `on node ${name || node.slice(0, 20)}`;
}

export interface DiscardReason {
    text: string;
    key: string;
    uses: number;
    reason_class?: string | null;
}

// -- states ------------------------------------------------------------------------

export const TERMINAL_STATES: readonly string[] = ['accepted', 'rejected', 'failed', 'cancelled', 'unsupported'];
export const ACTIVE_STATES: readonly string[] = ['queued', 'running'];

export function isTerminal(job: Pick<MusicJob, 'state'>): boolean {
    return TERMINAL_STATES.includes(job.state);
}

export function isActive(job: Pick<MusicJob, 'state'>): boolean {
    return ACTIVE_STATES.includes(job.state);
}

/** The GPU card holders a queued job waits for (decision 32), or []. A running job waits too
 *  when its engine stopped under it and its next start asks for the card again (ADR-052 S4). */
export function cardHolders(job: Pick<MusicJob, 'state' | 'card_wait'>): CardHolder[] {
    if ((job.state !== 'queued' && job.state !== 'running') || !job.card_wait) return [];
    return (job.card_wait.holders ?? []).filter(h => typeof h?.alias === 'string' && h.alias);
}

/** "Waiting for the GPU: X holds it" (one holder) or "... X, Y hold it". */
export function cardWaitText(holders: readonly CardHolder[]): string {
    if (!holders.length) return '';
    const names = holders.map(h => h.alias);
    return names.length === 1
        ? `Waiting for the GPU: ${names[0]} holds it`
        : `Waiting for the GPU: ${names.join(', ')} hold it`;
}

/** One line for a job's state, as the jobs list shows it. */
export function jobStateText(job: MusicJob): string {
    const reason = (job.state_reason ?? '').trim();
    switch (job.state) {
        case 'queued': {
            const holders = cardHolders(job);
            return holders.length ? cardWaitText(holders) : 'Queued';
        }
        case 'running': {
            const holders = cardHolders(job);
            if (holders.length) return cardWaitText(holders);
            const running = `Running · ${Math.round(Math.max(0, Math.min(1, job.progress ?? 0)) * 100)}%`;
            // A job on another node asks no card here; its reason is the node's busy answer it tries again.
            return reason && job.compute?.kind === 'remote_node' ? `${running} · ${reason}` : running;
        }
        case 'review': return reason ? `Ready for review (${reason})` : 'Ready for review';
        case 'accepted': return 'Kept';
        case 'rejected': return 'None kept (every take discarded)';
        case 'failed': return `Failed: ${reason || 'no reason given'}`;
        case 'cancelled': return 'Cancelled';
        case 'unsupported': return `Unsupported: ${reason || 'no reason given'}`;
        default: return String(job.state);
    }
}

/** Job types from `job_schemas.JOB_TYPES` that are analysis-only and never listed in Create. */
const NON_CREATE_JOB_TYPES = new Set(['transcribe', 'qc']);
/** Fallback song/edit types (`job_schemas.NEW_TRACK_TYPES` + `'edit'`) while capabilities are unloaded. */
const FALLBACK_LISTED_JOB_TYPES = new Set([
    'generate_from_text',
    'edit',
    'generate_similar',
    'cover',
    'generate_from_lyrics',
    'generate_from_melody',
    'voice_clone',
]);

/** Whether a job belongs in the Music Create jobs list, derived from `caps.job_types` when loaded. */
export function isListedMusicJob(
    job: Pick<MusicJob, 'type' | 'media_kind'>,
    caps?: MusicCapabilities | null,
): boolean {
    if (job.media_kind && job.media_kind !== 'audio') return false;
    if (NON_CREATE_JOB_TYPES.has(job.type)) return false;
    if (caps?.job_types && typeof caps.job_types === 'object' && Object.keys(caps.job_types).length > 0) {
        return Object.prototype.hasOwnProperty.call(caps.job_types, job.type);
    }
    return FALLBACK_LISTED_JOB_TYPES.has(job.type);
}

function cleanText(value: unknown): string {
    return typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : '';
}

function firstText(...values: unknown[]): string {
    for (const v of values) {
        const s = cleanText(v);
        if (s) return s;
    }
    return '';
}

/** Full unclipped title for a music job (used for hover tooltips and clipped by `jobTitle`). */
export function jobFullTitle(job: Pick<MusicJob, 'id' | 'type' | 'prompt' | 'params' | 'request'>): string {
    const title = job.type === 'edit'
        ? firstText(job.request?.title, job.prompt, job.params?.style, job.params?.caption)
        : firstText(
            job.request?.title,
            job.params?.style,
            job.params?.caption,
            job.params?.source_caption,
            job.params?.source_title,
            job.prompt,
        );
    return title || job.id;
}

/** The job's request title, else the style/caption it was made with, cut for a row. */
export function jobTitle(job: MusicJob, limit = 70): string {
    const text = jobFullTitle(job);
    if (text === job.id) return job.id;
    return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

function formatJobSeconds(seconds: unknown): string | null {
    if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) return null;
    return seconds >= 1 ? `${Math.round(seconds)} s` : `${Number(seconds.toFixed(1))} s`;
}

/** Formatted target length for a job row (cover falls back to its source length, never `? s`). */
export function jobDurationText(job: Pick<MusicJob, 'type' | 'params'>): string {
    const d = formatJobSeconds(job.params?.duration_s);
    if (d) return d;
    if (job.type === 'cover') return formatJobSeconds(job.params?.source_duration_s) ?? 'source length';
    return '? s';
}

/** Short label for non-default song job types in a row, or '' for `generate_from_text` and `edit`. */
export function jobTypeLabel(job: Pick<MusicJob, 'type'>): string {
    switch (job.type) {
        case 'generate_similar': return 'Same style';
        case 'cover': return 'Cover';
        case 'generate_from_lyrics': return 'From lyrics';
        case 'generate_from_text':
        case 'edit':
        case '':
            return '';
        default:
            return job.type.replace(/_/g, ' ');
    }
}

// -- the event -> jobs reducer ----------------------------------------------------

/** True when `incoming` is at least as new as `existing`: more history entries (a job
 *  never goes back), then a later or equal `updated_at`. */
export function jobIsNewer(incoming: MusicJob, existing: MusicJob | undefined | null): boolean {
    if (!existing) return true;
    const hi = incoming.history?.length ?? 0;
    const he = existing.history?.length ?? 0;
    if (hi !== he) return hi > he;
    return (incoming.updated_at ?? incoming.created_at ?? '') >= (existing.updated_at ?? existing.created_at ?? '');
}

/** Newest first. */
export function sortJobs(jobs: readonly MusicJob[]): MusicJob[] {
    return [...jobs].sort((a, b) => (a.created_at < b.created_at ? 1 : a.created_at > b.created_at ? -1 : a.id < b.id ? 1 : -1));
}

/** The list with `job` in it, unless the list already holds a newer copy (then the same array). */
export function upsertJob(jobs: readonly MusicJob[], job: MusicJob): MusicJob[] {
    const i = jobs.findIndex(j => j.id === job.id);
    if (i >= 0) {
        if (!jobIsNewer(job, jobs[i])) return jobs as MusicJob[];
        const out = [...jobs];
        out[i] = job;
        return out;
    }
    return sortJobs([...jobs, job]);
}

/** A whole list read from the core, merged with what events already brought. */
export function mergeJobs(jobs: readonly MusicJob[], incoming: readonly MusicJob[]): MusicJob[] {
    let out = [...jobs];
    for (const j of incoming) out = upsertJob(out, j);
    return sortJobs(out);
}

export interface MusicEventState {
    jobs: MusicJob[];
    engine: MusicEngine | null;
    /** Each engine's last status, by its key ('yue2', 'acestep'). */
    engines?: Record<string, MusicEngine>;
}

/** An engine status's key: its `key`, else read from its `id` (`yue2.cpp`, `acestep.cpp`). */
export function engineKeyOf(engine: Pick<MusicEngine, 'key' | 'id'> | null | undefined): string | null {
    if (!engine) return null;
    if (typeof engine.key === 'string' && engine.key) return engine.key;
    if (engine.id === 'yue2.cpp') return 'yue2';
    if (engine.id === 'acestep.cpp') return 'acestep';
    return null;
}

/** Apply one backend event. Unknown events and malformed payloads leave the state as it is. */
export function reduceMusicEvent(state: MusicEventState, event: string, payload: any): MusicEventState {
    if (event === 'music_job_updated') {
        const job = payload?.job;
        if (!job || typeof job.id !== 'string' || typeof job.state !== 'string') return state;
        const jobs = upsertJob(state.jobs, job as MusicJob);
        return jobs === state.jobs ? state : { ...state, jobs };
    }
    if (event === 'music_engine_status') {
        const engine = payload?.engine;
        if (!engine || typeof engine.state !== 'string') return state;
        const key = engineKeyOf(engine);
        const engines = { ...(state.engines ?? {}) };
        if (key) engines[key] = { ...(engines[key] ?? {}), ...engine } as MusicEngine;
        return { ...state, engine: { ...(state.engine ?? {}), ...engine } as MusicEngine, engines };
    }
    return state;
}

/** How long an active job may go without an event before the panel asks for it. */
export const JOB_QUIET_MS = 5000;
export const JOB_POLL_TICK_MS = 2500;

/** The active jobs not heard from (event or answer) for `quietMs`: the fallback poll. */
export function jobsToPoll(jobs: readonly MusicJob[], lastSeen: Readonly<Record<string, number>>, now: number, quietMs = JOB_QUIET_MS): string[] {
    return jobs.filter(j => isActive(j) && now - (lastSeen[j.id] ?? 0) >= quietMs).map(j => j.id);
}

// -- the engine ------------------------------------------------------------------

/** The engine status line. */
export function engineStatusText(engine: MusicEngine | null | undefined): string {
    if (!engine) return 'Engine status unknown';
    const reason = (engine.reason ?? '').trim();
    // A start by hand that waits for the card (before the child exists: the state is still `stopped`).
    const wait = (engine.card_wait?.text ?? '').trim();
    if (wait && (engine.state === 'stopped' || engine.state === 'error')) return wait;
    switch (engine.state) {
        case 'not_built': return `Engine not available: ${reason || 'not built in DPC'}`;
        case 'not_installed': return `Engine not installed: ${reason || 'binary or weights missing'}`;
        case 'stopped': return 'Engine stopped (DPC starts it when a job runs)';
        case 'starting': return 'Engine starting…';
        case 'running': return engine.busy ? 'Engine running (busy with a job)' : 'Engine running';
        case 'error': return `Engine error: ${reason || 'the engine failed'}`;
        default: return `Engine: ${engine.state}`;
    }
}

export function engineCanStart(engine: MusicEngine | null | undefined): boolean {
    return !!engine && (engine.state === 'stopped' || engine.state === 'error');
}

export function engineCanStop(engine: MusicEngine | null | undefined): boolean {
    return !!engine && (engine.state === 'starting' || engine.state === 'running');
}

/** `{supported, reason}` of generate_from_text from the capability report, on `engine`
 *  when the report lists engines. Without a report it is not supported (the core is the
 *  authority; the panel waits for it). */
export function fromTextSupport(caps: MusicCapabilities | null | undefined, engine?: string): { supported: boolean; reason: string } {
    const st = caps?.job_types?.generate_from_text;
    if (!st) return { supported: false, reason: 'the capabilities have not been read yet' };
    const info = engine ? caps?.engines?.[engine] : undefined;
    if (info) return { supported: !!info.available, reason: info.available ? '' : (info.reason ?? `${engine} is not available`) };
    return { supported: st.status === 'supported', reason: st.reason ?? '' };
}

// -- engines -------------------------------------------------------------------------

export type EngineKey = 'yue2' | 'acestep' | 'acemusic';
/** Mike #198, 2026-11-21: YuE2 is the default engine. */
export const DEFAULT_ENGINE: EngineKey = 'yue2';
export const ENGINE_CHOICES: readonly { key: EngineKey; label: string; detail: string }[] = [
    { key: 'yue2', label: 'YuE2 (yue2.cpp)', detail: 'yue2.cpp · YuE2 3B Q8 · one run per variant · FLAC' },
    { key: 'acestep', label: 'ACE-Step 1.5 (acestep.cpp)', detail: 'acestep.cpp · turbo Q8 · 8 steps · FLAC' },
    { key: 'acemusic', label: 'ACE Music V1 Flash (audio.cpp)', detail: aceMusicDetail('Q8_0') },
];
/** The engines `[music] default_engine` may name: the song jobs' default too, so not ACE Music, which makes
 *  new songs from text only (core `job_schemas.DEFAULT_ENGINE_CHOICES`). */
export const DEFAULT_ENGINE_CHOICES = ENGINE_CHOICES.filter(c => c.key !== 'acemusic');

function aceMusicDetail(precision: string): string {
    return `audio.cpp · ACE Music V1 Flash ${precision} · 15 steps · one run per variant · FLAC`;
}

/** The ACE Music precision `[music] audiocpp_ace_music_precision` chooses, as the report's package entry
 *  labels it (`caps.audiocpp.packages`, family `ace_music`); the default Q8_0 before the report says. */
export function aceMusicPrecisionLabel(caps: MusicCapabilities | null | undefined): string {
    const pkg = caps?.audiocpp?.packages?.find(p => p.family === 'ace_music');
    if (!pkg?.precision) return 'Q8_0';
    return pkg.precisions?.find(p => p.precision === pkg.precision)?.label ?? pkg.precision.toUpperCase();
}

/** The line beside the form's heading for an engine choice: ACE Music's names the chosen precision, ACE-Step's the
 *  program and the precision a song from text runs at (`aceStepDetail`), YuE2's the program it runs on and what differs
 *  with a backbone or an adapter (`yue2Detail`). */
export function engineChoiceDetail(choice: { key: EngineKey; detail: string },
                                   caps: MusicCapabilities | null | undefined): string {
    if (choice.key === 'acestep') return aceStepDetail(caps);
    if (choice.key === 'yue2') return yue2Detail(choice, caps);
    return choice.key === 'acemusic' ? aceMusicDetail(aceMusicPrecisionLabel(caps)) : choice.detail;
}

/** ACE-Step's line: the program `runs_on_by_job` names for a song from text and the DiT, precision and steps the report's
 *  limits give (core `_engine_limits`: `dit_quant` is audio.cpp's chosen `[music] audiocpp_ace_step_precision` when the
 *  song runs there, acestep.cpp's Q8 otherwise). Without the limits: acestep.cpp's Q8, or on audio.cpp the precision its
 *  `ace_step` package entry names; with neither, no precision rather than a stale one. */
function aceStepDetail(caps: MusicCapabilities | null | undefined): string {
    const program = acestepProgramOf(caps);
    const limits = caps?.engines?.acestep?.limits ?? {};
    const model = typeof limits.dit_model === 'string' && limits.dit_model ? limits.dit_model : 'turbo';
    const steps = Number.isInteger(limits.inference_steps) && limits.inference_steps > 0 ? limits.inference_steps : 8;
    let quant = typeof limits.dit_quant === 'string' && limits.dit_quant ? limits.dit_quant : '';
    if (!quant && program === 'audio.cpp') {
        const pkg = caps?.audiocpp?.packages?.find(p => p.family === 'ace_step');
        quant = pkg?.precision ? (pkg.precisions?.find(p => p.precision === pkg.precision)?.label ?? pkg.precision.toUpperCase()) : '';
    } else if (!quant) {
        quant = 'Q8';
    }
    return `${program} · ${model}${quant ? ` ${quant}` : ''} · ${steps} steps · FLAC`;
}

/** What the Create panel's install line downloads: the engine's own model files, or, when the report offers audio.cpp's
 *  package in their place (`install_key`, ACE-Step's `ace_step` while acestep.cpp is not here), that package by the name
 *  and chosen precision its entry in `caps.audiocpp.packages` gives. */
export function installModelFilesName(engineLabel: string, offer: EngineInstallOffer,
                                      caps: MusicCapabilities | null | undefined): string {
    if (offer?.kind !== 'model_files' || !offer.installKey) return `${engineLabel} model files`;
    const pkg = caps?.audiocpp?.packages?.find(p => p.family === offer.installKey);
    if (!pkg) return `audio.cpp ${offer.installKey} package`;
    const precision = pkg.precisions?.find(p => p.precision === pkg.precision)?.label ?? pkg.precision?.toUpperCase() ?? '';
    return `audio.cpp ${pkg.name}${precision ? ` ${precision}` : ''} package`;
}

/** An engine choice's name in the picker and on the buttons: ACE-Step and YuE2 name the program that runs a song from text
 *  now (`runs_on_by_job`), the rest are as `ENGINE_CHOICES` has them. */
export function engineChoiceLabel(choice: { key: EngineKey; label: string },
                                  caps: MusicCapabilities | null | undefined): string {
    if (choice.key === 'yue2') return choice.label.replace(/\(yue2\.cpp\)$/, `(${yue2ProgramOf(caps)})`);
    return choice.key === 'acestep' ? choice.label.replace(/\(acestep\.cpp\)$/, `(${acestepProgramOf(caps)})`) : choice.label;
}

export function isEngineKey(value: unknown): value is EngineKey {
    return value === 'yue2' || value === 'acestep' || value === 'acemusic';
}

/** The credit ACE Music's licence asks for where music is made or played (its section 3): a visible
 *  "ACE Music" link to acemusic.ai, never on hover only. */
export const ACE_MUSIC_ATTRIBUTION: EngineAttribution = { text: 'ACE Music', url: 'https://acemusic.ai' };

/** The credit an engine's licence asks the player to show, from the report, else the one this build knows;
 *  null for an engine that asks for none. */
export function engineAttribution(caps: MusicCapabilities | null | undefined, key: string | null | undefined): EngineAttribution | null {
    if (!key) return null;
    const fromCaps = caps?.engines?.[key]?.attribution;
    if (fromCaps && typeof fromCaps.text === 'string' && /^https:\/\//.test(fromCaps.url ?? '')) return fromCaps;
    return key === 'acemusic' ? ACE_MUSIC_ATTRIBUTION : null;
}

/** Whether the Create form shows ACE Music's credit: while it is chosen, and while this node can run it. */
export function showsAceMusicCredit(caps: MusicCapabilities | null | undefined, selected: string | null | undefined): boolean {
    return selected === 'acemusic' || !!caps?.engines?.acemusic?.available;
}

/** The credit a take's job asks for: ACE Music's for a job made on it, else null. */
export function jobAttribution(job: Pick<MusicJob, 'params'> | null | undefined): EngineAttribution | null {
    return job?.params?.engine === 'acemusic' ? ACE_MUSIC_ATTRIBUTION : null;
}
export const BACKBONE_CHOICES: readonly { key: string; label: string }[] = [
    { key: 'stock', label: 'Stock (m-a-p YuE2 3B)' },
    { key: 'rs-ftw-4.6b-v2', label: 'RS-FTW 4.6B v2 (audio.cpp)' },
    { key: 'rs-ftw-4.6b', label: 'RS-FTW 4.6B (audio.cpp)' },
];

/** The backbones audio.cpp runs (core `job_schemas.YUE2_AUDIOCPP_BACKBONES`): from text only, on this node, with no
 *  voice adapter yet. */
export const AUDIOCPP_BACKBONES: readonly string[] = ['rs-ftw-4.6b-v2', 'rs-ftw-4.6b'];

export function runsOnAudioCpp(backbone: string | null | undefined): boolean {
    return !!backbone && AUDIOCPP_BACKBONES.includes(backbone);
}

/** The report's verdict on a YuE2 cover for `backbone` (`features.cover.cover_by_backbone`), or null when this core
 *  does not report it (an older one): the caller then reads what the report does say. */
export function coverVerdict(caps: MusicCapabilities | null | undefined,
                             backbone: string | null | undefined): { status: string; reason?: string } | null {
    return caps?.features?.cover?.cover_by_backbone?.[backbone || 'stock'] ?? null;
}

/** The report's verdict on a YuE2 same-style song for `backbone` (`features.same_style.same_style_by_backbone`), or null
 *  when this core does not report it (an older one): the caller then reads what the report does say. */
export function sameStyleVerdict(caps: MusicCapabilities | null | undefined,
                                 backbone: string | null | undefined): { status: string; reason?: string } | null {
    return caps?.features?.same_style?.same_style_by_backbone?.[backbone || 'stock'] ?? null;
}

/** Whether audio.cpp has its YuE2 audio tokenizer package (core `AudioCppServer.audio_tokenizer_problem`): what a
 *  same-style song needs beside the backbone's package, to turn its section into codes. */
export function audioTokenizerPresent(caps: MusicCapabilities | null | undefined): boolean {
    return !!caps?.audiocpp?.packages?.some(p => p.family === 'yue2_audio_tokenizer' && p.present);
}

/** Why a backbone cannot be picked in the form, or null: an audio.cpp one on another node, or a file not here. */
export function backboneBlocked(caps: MusicCapabilities | null | undefined, backbone: string,
                                computeNode: string | null | undefined): string | null {
    if (computeNode) return runsOnAudioCpp(backbone) ? 'not on another node yet' : null;
    return backbonePresent(caps, backbone) ? null : 'not installed';
}

/** True when an Instrumental song gets yue2.cpp's instrumental adapter (core `choose_engine`: `engine_choice_rules`
 *  names YuE2 with an adapter), and an adapter job runs on yue2.cpp (`runner.yue2_on_audiocpp`). */
/** Whether audio.cpp has its SheetSage2 package (the score of a cover, core `AudioCppServer.sheetsage2_problem`). */
export function sheetsage2Present(caps: MusicCapabilities | null | undefined): boolean {
    return !!caps?.audiocpp?.packages?.some(p => p.family === 'sheetsage2' && p.present);
}

/** Whether a stock job runs on audio.cpp: its 3B package is here (core `runner.yue2_on_audiocpp`).
 *  audio.cpp takes at most one AR + one NAR adapter per session (single voice or instrumental adapter).
 *  A cover (`jobType` 'cover') also needs audio.cpp's SheetSage2 package; a same-style song (`jobType` 'same_style')
 *  needs its YuE2 audio tokenizer package. */
export function stockOnAudioCpp(caps: MusicCapabilities | null | undefined, backbone: string | null | undefined,
                                _voice?: string | null, _instrumental?: boolean | null, jobType?: string | null): boolean {
    if (backbone !== 'stock' || !caps?.engines?.yue2?.backbones?.stock?.audiocpp?.present) return false;
    if (jobType === 'cover') return sheetsage2Present(caps);
    if (jobType === 'same_style') return audioTokenizerPresent(caps);
    return true;
}

/** The line under the backbone: which engine a song from this form runs on, and why not audio.cpp when it
 *  could (the mock-up of 2026-12-18, team chat 751). `stockPackage` is audio.cpp's 3B package from the
 *  engine settings; empty for a song made on another node, which runs there. `jobType` 'cover' asks for a
 *  cover, which also needs audio.cpp's SheetSage2 package (team chat 783, 2026-12-19). */
export function runsOnText(caps: MusicCapabilities | null | undefined, backbone: string | null | undefined,
                           voice: string | null | undefined, computeNode: string | null | undefined,
                           stockPackage?: AudioCppPackage | null, instrumental?: boolean | null,
                           jobType?: string | null): string {
    if (computeNode) return '';
    backbone = backbone || 'stock';   // the core's default, as `coverVerdict` reads it
    // A cover on a backbone: the report's verdict for it (core `_cover_problem`, the door's own rule), when it has one.
    const verdict = jobType === 'cover' ? coverVerdict(caps, backbone)
        : jobType === 'same_style' ? sameStyleVerdict(caps, backbone) : null;
    if (runsOnAudioCpp(backbone)) {
        // An RS-FTW cover has no other engine: without SheetSage2 or its own package it runs nowhere, so the line
        // gives the reason Create gives (or nothing when the backbone picker already says "not installed").
        if (jobType === 'cover') {
            if (backbonePresent(caps, backbone!) === false) return '';
            if (verdict) return verdict.status === 'supported' ? 'Runs on audio.cpp.' : verdict.reason || 'A cover cannot run here.';
            if (!sheetsage2Present(caps)) return "audio.cpp's SheetSage2 package is not downloaded.";
        }
        // The same for a same-style song, which needs the audio tokenizer's package instead of SheetSage2's.
        if (jobType === 'same_style') {
            if (backbonePresent(caps, backbone!) === false) return '';
            if (verdict) return verdict.status === 'supported' ? 'Runs on audio.cpp.' : verdict.reason || 'A same-style song cannot run here.';
            if (!audioTokenizerPresent(caps)) return "audio.cpp's YuE2 audio tokenizer package is not downloaded.";
        }
        return 'Runs on audio.cpp.';
    }
    if (jobType === 'cover') {
        // One rule with the door (core `_cover_problem`), first: a shut door says why, audio.cpp's packages or not.
        const door = verdict ?? caps?.features?.cover?.cover_engines?.yue2;
        if (door && door.status !== 'supported') return door.reason || 'A cover cannot run here.';
    }
    if (jobType === 'same_style') {
        // The same rule as the door (core `_same_style_problem`), first.
        const door = verdict ?? caps?.features?.same_style?.same_style_engines?.yue2;
        if (door && door.status !== 'supported') return door.reason || 'A same-style song cannot run here.';
    }
    if (stockOnAudioCpp(caps, backbone, voice, instrumental, jobType)) return 'Runs on audio.cpp.';
    const onAudioCpp = caps?.engines?.yue2?.backbones?.stock?.audiocpp;
    if (!onAudioCpp) return 'Runs on yue2.cpp.';
    if (jobType === 'cover') {
        if (onAudioCpp.present) return "Runs on yue2.cpp: audio.cpp's SheetSage2 package is not downloaded.";
    } else if (jobType === 'same_style') {
        if (onAudioCpp.present) return "Runs on yue2.cpp: audio.cpp's YuE2 audio tokenizer package is not downloaded.";
    }
    if (caps?.audiocpp?.install?.binary_present === false) return 'Runs on yue2.cpp: the audio.cpp server is not installed.';
    const partly = stockPackage ? missingFilesText(stockPackage.missing_files, stockPackage.file_count) : '';
    if (partly) {
        const n = stockPackage!.missing_files!.length;
        return `Runs on yue2.cpp: audio.cpp's YuE2 3B package is missing ${n} ${n === 1 ? 'file' : 'files'}.`;
    }
    return "Runs on yue2.cpp: audio.cpp's YuE2 3B package is not downloaded.";
}

/** The job type the Create panel makes (a song from text), the one `acestepRunsOnAudioCpp` reads when none is named. */
const TEXT_JOB_TYPE = 'generate_from_text';

/** Whether the core's `runs_on_by_job` puts ACE-Step's `jobType` on audio.cpp (not acestep.cpp). A report without
 *  the table (an older core) says acestep.cpp, the engine it always was. */
export function acestepRunsOnAudioCpp(caps: MusicCapabilities | null | undefined, jobType?: string | null): boolean {
    return caps?.engines?.acestep?.runs_on_by_job?.[jobType || TEXT_JOB_TYPE]?.engine === 'audio.cpp';
}

/** The engine program ACE-Step's `jobType` runs on, as a person reads it: `audio.cpp` or `acestep.cpp`. */
export function acestepProgramOf(caps: MusicCapabilities | null | undefined, jobType?: string | null): string {
    return acestepRunsOnAudioCpp(caps, jobType) ? 'audio.cpp' : 'acestep.cpp';
}

/** The engine program YuE2's `jobType` (a song from text when none is named) runs on with the stock backbone and no
 *  adapter, as the core's `runs_on_by_job` says: `audio.cpp` or `yue2.cpp`. A report without the table (an older core, a
 *  peer's) says yue2.cpp, the engine it always was. */
export function yue2ProgramOf(caps: MusicCapabilities | null | undefined, jobType?: string | null): string {
    return caps?.engines?.yue2?.runs_on_by_job?.[jobType || TEXT_JOB_TYPE]?.engine === 'audio.cpp' ? 'audio.cpp' : 'yue2.cpp';
}

/** Why ACE-Step makes no `jobType` any more, in the core's words (`runs_on_by_job[jobType]` with a null `engine`), or
 *  null when the report does not withdraw it (an older core, a type ACE-Step still makes). */
export function acestepWithdrawnReason(caps: MusicCapabilities | null | undefined, jobType: string): string | null {
    const entry = caps?.engines?.acestep?.runs_on_by_job?.[jobType];
    return entry && entry.engine === null ? (entry.reason || 'ACE-Step no longer makes this') : null;
}

/** The detail line's tail when the answer depends on the backbone or an adapter: what runs on the other program than a song
 *  from text with the stock backbone does (`runs_on_by_backbone`, `runs_on_with_adapter`), e.g. ` · with RS-FTW: audio.cpp`;
 *  empty when everything runs on `program` or the report has no such fields. */
function yue2OtherwiseText(caps: MusicCapabilities | null | undefined, program: string): string {
    const info = caps?.engines?.yue2;
    const other = new Map<string, string[]>();
    const add = (engine: string | null | undefined, name: string) => {
        if (!engine || engine === program) return;
        const names = other.get(engine) ?? [];
        if (!names.includes(name)) names.push(name);
        other.set(engine, names);
    };
    for (const [backbone, answer] of Object.entries(info?.runs_on_by_backbone ?? {})) {
        add(answer?.engine, backbone.startsWith('rs-ftw') ? 'RS-FTW' : backbone === 'stock' ? 'the stock backbone' : backbone);
    }
    add(info?.runs_on_with_adapter?.engine, 'an adapter');
    return [...other].map(([engine, names]) => ` · with ${names.join(' or ')}: ${engine}`).join('');
}

/** YuE2's line: the program `runs_on_by_job` names for a song from text, the 3B backbone and, on audio.cpp, the
 *  precision of its package (`backbones.stock.audiocpp.precision`), then what runs on the other program (`yue2OtherwiseText`). */
function yue2Detail(choice: { detail: string }, caps: MusicCapabilities | null | undefined): string {
    const program = yue2ProgramOf(caps);
    const precision = caps?.engines?.yue2?.backbones?.stock?.audiocpp?.precision;
    const quant = program === 'audio.cpp' && precision ? precision.toUpperCase() : 'Q8';
    const own = program === 'yue2.cpp' ? choice.detail : `${program} · YuE2 3B ${quant} · one run per variant · FLAC`;
    return own + yue2OtherwiseText(caps, program);
}

/** The engine whose live state the Create panel shows and whose Start and Stop it presses: audio.cpp's for ACE Music
 *  once it is available, for YuE2 with an RS-FTW backbone, and for stock with no voice while audio.cpp has its
 *  package; else the selected engine's own. */
export function liveEngineKeyOf(selected: string, backbone: string | null | undefined,
                                caps: MusicCapabilities | null | undefined, voice?: string | null,
                                instrumental?: boolean | null, jobType?: string | null): string {
    if (selected === 'acemusic' && caps?.engines?.acemusic?.available) return 'audiocpp';
    if (selected === 'acestep' && acestepRunsOnAudioCpp(caps, jobType)) return 'audiocpp';
    if (selected === 'yue2' && (runsOnAudioCpp(backbone) || stockOnAudioCpp(caps, backbone, voice, instrumental, jobType))) return 'audiocpp';
    return selected;
}

/** The note under the voice choice while an audio.cpp backbone is picked. */
export const AUDIOCPP_NO_VOICE_TEXT = 'RS-FTW runs on audio.cpp, which takes no voice adapter yet: pick Stock for a voice.';
export const ADAPTER_MUSIC_DEFAULT = 0.45;
export const ADAPTER_SOUND_DEFAULT = 0.35;
export const VOICE_NOTE = "Voice adapters are trained on real readers' voices without stated consent: for local listening only.";

export const ENGINE_LICENCES: Record<EngineKey, string> = {
    yue2: 'CC BY-NC 4.0 (non-commercial)',
    acestep: 'MIT (commercial OK)',
    acemusic: 'ACE Music v1 Flash Community License (commercial use conditional, credit required)',
};

/** The engine the panel starts on: the report's effective default, else yue2. */
export function defaultEngineOf(caps: MusicCapabilities | null | undefined): EngineKey {
    const d = caps?.default_engine;
    return d === 'acestep' || d === 'yue2' ? d : DEFAULT_ENGINE;
}

/** The configured default engine from the capability report, falling back to `defaultEngineOf(caps)`. */
export function configuredDefaultEngineOf(caps: MusicCapabilities | null | undefined): EngineKey {
    const c = caps?.configured_default_engine;
    if (c === 'acestep' || c === 'yue2') return c;
    return defaultEngineOf(caps);
}

/** Human-readable licence summary for `key`, preferring the capability report's metadata. */
export function engineLicenceLabel(caps: MusicCapabilities | null | undefined, key: EngineKey): string {
    const fromCaps = caps?.engines?.[key]?.licence_summary;
    if (typeof fromCaps === 'string' && fromCaps.trim()) return fromCaps.trim();
    return ENGINE_LICENCES[key];
}

/** Explicit notice when the configured default engine is not installed and fell back to another engine, or ''. */
export function defaultEngineFallbackNotice(caps: MusicCapabilities | null | undefined): string {
    const reason = caps?.default_engine_fallback_reason;
    return typeof reason === 'string' && reason.trim() ? reason.trim() : '';
}

/** Sync an untouched draft's engine and default duration to the capability report's effective default. */
export function syncDraftDefaultEngine(
    form: FromTextForm,
    caps: MusicCapabilities | null | undefined,
    userPickedEngine: boolean,
): FromTextForm {
    if (userPickedEngine || !caps) return form;
    const nextEngine = defaultEngineOf(caps);
    if ((form.engine ?? DEFAULT_ENGINE) === nextEngine) return form;
    return formForEngine(form, nextEngine, caps);
}

/** The adapters the person can pick in the Voice select, voices first: what yue2.cpp offers
 *  minus the instrumental adapter, which an Instrumental job gets by itself. */
export function yue2Adapters(caps: MusicCapabilities | null | undefined): EngineAdapter[] {
    const list = (caps?.engines?.yue2?.adapters ?? []).filter(a => a.kind !== 'instrumental');
    return [...list].sort((a, b) => (a.kind === 'voice' ? 0 : 1) - (b.kind === 'voice' ? 0 : 1) || a.name.localeCompare(b.name));
}

/** The line under Instrumental: which engine and adapter the job will use, from the core's
 *  `engine_choice_rules` (it decides; the form only shows it). '' when the box is not ticked,
 *  the engine is not YuE2, or the core names no rule (then nothing is claimed). */
export function instrumentalChoiceText(form: Pick<FromTextForm, 'engine' | 'instrumental'>,
    caps: MusicCapabilities | null | undefined): string {
    if (!form.instrumental || (form.engine ?? DEFAULT_ENGINE) !== 'yue2') return '';
    const rule = caps?.engine_choice_rules?.instrumental;
    if (!rule) return '';
    if (rule.engine === 'yue2') {
        const name = rule.adapters?.[0] ?? 'the instrumental adapter';
        return `Runs on YuE2 with the instrumental adapter ${name}${rule.fallback === 'acestep' ? '; if it does not load, acestep.cpp makes it instead' : ''}.`;
    }
    return `Runs on acestep.cpp instead of YuE2: ${rule.reason.replace(/^[^:]*:\s*acestep\.cpp,\s*because\s*/i, '')}.`;
}

/** The voice adapter a job names, leaving out the adapters its engine choice added. */
export function jobVoiceName(job: Pick<MusicJob, 'params' | 'engine_choice'>): string | null {
    const added = new Set(job.engine_choice?.adapters ?? []);
    const voice = (job.params?.adapters ?? []).find((a: any) => a && typeof a.name === 'string' && !added.has(a.name));
    return voice ? voice.name : null;
}

/** Whether a backbone's file is present (true when the report does not say). */
export function backbonePresent(caps: MusicCapabilities | null | undefined, backbone: string): boolean {
    const b = caps?.engines?.yue2?.backbones?.[backbone];
    return b ? !!b.present || !!b.audiocpp?.present : true;
}

// -- the short-cap warning (yue2) ---------------------------------------------------

export const YUE2_SECONDS_PER_LINE = 8;
export const YUE2_INTRO_S = 25;

/** About how long YuE2 needs to sing these lyrics: an intro plus a few seconds per sung
 *  line (section tags such as [verse] and blank lines do not count). The core's
 *  `estimate_yue2_seconds`; an estimate, never a limit. */
export function estimateYue2Seconds(lyrics: string | null | undefined, perLine = YUE2_SECONDS_PER_LINE, intro = YUE2_INTRO_S): number {
    if (!lyrics) return intro;
    const sung = lyrics.split(/\r?\n/).map(l => l.trim()).filter(l => l && !(l.startsWith('[') && l.endsWith(']')));
    return intro + perLine * sung.length;
}

/** The warning under the duration when a YuE2 cap looks too short for the lyrics, or ''. */
export function shortCapWarning(form: Pick<FromTextForm, 'engine' | 'lyrics' | 'instrumental' | 'duration'>,
    caps?: MusicCapabilities | null): string {
    if ((form.engine ?? DEFAULT_ENGINE) !== 'yue2' || form.instrumental) return '';
    const cap = asNumber(form.duration);
    if (!Number.isFinite(cap)) return '';
    const est = caps?.limits?.generate_from_text?.engines?.yue2?.short_cap_estimate ?? {};
    const need = estimateYue2Seconds(form.lyrics, est.seconds_per_line ?? YUE2_SECONDS_PER_LINE, est.intro_s ?? YUE2_INTRO_S);
    if (cap >= need) return '';
    return `The cap of ${Math.round(cap)} s looks short for these lyrics (estimate: about ${Math.round(need)} s). `
        + 'YuE2 stops at the cap, so the song may end before the vocals do.';
}

// -- the form ----------------------------------------------------------------------

export interface FromTextLimits {
    variants: { min: number; max: number; default: number };
    duration_s: { min: number; max: number; default: number };
    seed: { min: number; max: number };
}

/** The core's `job_schemas.py` duration limits per engine (yue2: a cap, decision 40;
 *  acestep: SPEC §12 decision 34). */
export const ENGINE_DURATION_LIMITS: Record<EngineKey, { min: number; max: number; default: number }> = {
    yue2: { min: 30, max: 360, default: 180 },
    acestep: { min: 10, max: 600, default: 120 },
    acemusic: { min: 10, max: 600, default: 120 },
};

/** The default engine's limits. */
export const DEFAULT_FROM_TEXT_LIMITS: FromTextLimits = {
    variants: { min: 1, max: 4, default: 2 },
    duration_s: ENGINE_DURATION_LIMITS[DEFAULT_ENGINE],
    seed: { min: 0, max: 2 ** 32 - 1 },
};

/** The limits the capability report gives for `engine` (the default engine when omitted),
 *  with the defaults for what it leaves out. */
export function limitsFrom(caps: MusicCapabilities | null | undefined, engine?: string): FromTextLimits {
    const l = caps?.limits?.generate_from_text ?? {};
    const key: EngineKey = isEngineKey(engine) ? engine : defaultEngineOf(caps);
    const pick = <T extends object>(given: any, fallback: T): T =>
        given && typeof given === 'object' ? { ...fallback, ...given } : fallback;
    const perEngine = l.engines?.[key]?.duration_s;
    const fallbackDuration = ENGINE_DURATION_LIMITS[key];
    return {
        variants: pick(l.variants, DEFAULT_FROM_TEXT_LIMITS.variants),
        duration_s: perEngine ? pick(perEngine, fallbackDuration)
            : (engine ? fallbackDuration : pick(l.duration_s, fallbackDuration)),
        seed: pick(l.seed, DEFAULT_FROM_TEXT_LIMITS.seed),
    };
}

export interface FromTextForm {
    title?: string;
    lyrics: string;
    instrumental: boolean;
    style: string;
    variants: string | number | null;
    duration: string | number | null;
    /** Empty: the runner draws one. */
    seed: string | number | null;
    /** 'yue2' (the default), 'acestep' or 'acemusic'; a form without it is yue2. */
    engine?: EngineKey;
    /** yue2 only: 'stock', or an audio.cpp backbone (`AUDIOCPP_BACKBONES`). */
    backbone?: string;
    /** yue2 only: an adapter name, or '' for none (the default). */
    voice?: string;
    voiceMusic?: string | number | null;
    voiceSound?: string | number | null;
    /** The Prepare lyrics check (music/lyrics_prep.py) and the exact text and engine it describes;
     *  it becomes the job's `lyrics_prep` only while those still match (`lyricsPrepFor`). */
    lyricsPrep?: LyricsPrepState | null;
    /** acestep and acemusic, sung lyrics: the job's `vocal_language`; '' leaves it to the core (read from the
     *  lyrics, else none). */
    vocalLanguage?: string;
    /** ADR-054 S2: the node whose engine runs the job, or null/absent for this node's own. */
    computeNode?: string | null;
}

/** The values of acestep.cpp's `vocal_language` a person can name (core job_schemas.ACESTEP_VOCAL_LANGUAGES
 *  without 'unknown'); ACE Music takes the same list. yue2.cpp takes no language. */
export const VOCAL_LANGUAGES: readonly string[] = [
    'ar', 'az', 'bg', 'bn', 'ca', 'cs', 'da', 'de', 'el', 'en', 'es', 'fa', 'fi', 'fr', 'he', 'hi', 'hr', 'ht', 'hu',
    'id', 'is', 'it', 'ja', 'ko', 'la', 'lt', 'ms', 'ne', 'nl', 'no', 'pa', 'pl', 'pt', 'ro', 'ru', 'sa', 'sk', 'sr',
    'sv', 'sw', 'ta', 'te', 'th', 'tl', 'tr', 'uk', 'ur', 'vi', 'yue', 'zh',
];
export const VOCAL_LANGUAGE_AUTO = 'Auto (read from the lyrics)';
/** The empty choice where the engine writes the lyrics, so there is no text to read yet. */
export const VOCAL_LANGUAGE_AUTO_SOURCE = "Auto (the source track's language, if DPC knows it)";

/** "Russian (ru)" in the interface's English, or the code where the runtime has no name for it. */
/** Whether an engine takes the person's vocal language (core `check_vocal_language`). */
export function takesVocalLanguage(engine: string | null | undefined): boolean {
    return engine === 'acestep' || engine === 'acemusic';
}

export function vocalLanguageLabel(code: string): string {
    try {
        const name = new Intl.DisplayNames(['en'], { type: 'language' }).of(code);
        return name && name !== code ? `${name} (${code})` : code;
    } catch {
        return code;
    }
}

export type FormField = 'lyrics' | 'style' | 'variants' | 'duration' | 'seed' | 'engine' | 'backbone' | 'voice' | 'vocalLanguage' | 'form';
export type FormErrors = Partial<Record<FormField, string>>;

export function emptyFromTextForm(limits: FromTextLimits = DEFAULT_FROM_TEXT_LIMITS, engine: EngineKey = DEFAULT_ENGINE): FromTextForm {
    return {
        title: '', lyrics: '', instrumental: false, style: '', variants: limits.variants.default, duration: limits.duration_s.default, seed: '',
        engine, backbone: 'stock', voice: '', voiceMusic: ADAPTER_MUSIC_DEFAULT, voiceSound: ADAPTER_SOUND_DEFAULT,
        vocalLanguage: '',
    };
}

/** Player request metadata attached to a Create job (`job.request`). */
export function buildCreateRequest(form: FromTextForm): MusicRequest {
    const engine: EngineKey = form.engine ?? DEFAULT_ENGINE;
    const cleanTitle = (form.title ?? '').replace(/\s+/g, ' ').trim();
    const payloadForm: Record<string, unknown> = {
        engine,
        style: form.style.trim(),
        instrumental: !!form.instrumental,
    };
    if (engine === 'yue2') {
        payloadForm.backbone = form.backbone || 'stock';
        if (form.voice && !runsOnAudioCpp(form.backbone)) {
            payloadForm.voice = form.voice;
            const vm = asNumber(form.voiceMusic);
            const vs = asNumber(form.voiceSound);
            if (Number.isFinite(vm)) payloadForm.voice_music = vm;
            if (Number.isFinite(vs)) payloadForm.voice_sound = vs;
        }
    }
    if (takesVocalLanguage(engine) && !form.instrumental && form.vocalLanguage) payloadForm.vocal_language = form.vocalLanguage;
    const variants = asNumber(form.variants);
    if (Number.isInteger(variants)) payloadForm.variants = variants;
    const duration = asNumber(form.duration);
    if (Number.isFinite(duration)) payloadForm.duration_s = duration;
    const seedText = form.seed == null ? '' : typeof form.seed === 'number' ? String(form.seed) : form.seed.trim();
    if (seedText !== '' && /^\d+$/.test(seedText)) {
        const seed = Number(seedText);
        if (Number.isSafeInteger(seed)) payloadForm.seed = seed;
    }
    return {
        surface: 'player',
        ...(cleanTitle ? { title: cleanTitle } : {}),
        form: payloadForm,
    };
}

/** The form after the engine select changed: a duration still at the old engine's default
 *  takes the new engine's default; anything the person typed stays. */
export function formForEngine(form: FromTextForm, engine: EngineKey, caps?: MusicCapabilities | null): FromTextForm {
    const before = limitsFrom(caps, form.engine ?? DEFAULT_ENGINE).duration_s.default;
    const after = limitsFrom(caps, engine).duration_s.default;
    const d = asNumber(form.duration);
    return { ...form, engine, duration: !Number.isFinite(d) || d === before ? after : form.duration };
}

function asNumber(v: string | number | null | undefined): number {
    if (v == null) return NaN;
    if (typeof v === 'number') return v;
    const t = v.trim();
    return t === '' ? NaN : Number(t);
}

/** The `params` of `propose_music_job {type: generate_from_text}`, or the errors by
 *  field. The rules are the core's (`normalize_params_from_text`); the lyrics are sent
 *  verbatim (line breaks, section tags and U+0301 stress marks stay). */
export function validateFromTextForm(form: FromTextForm, limits: FromTextLimits = DEFAULT_FROM_TEXT_LIMITS):
    { ok: true; params: Record<string, any> } | { ok: false; errors: FormErrors } {
    const errors: FormErrors = {};
    let lyrics: string | null = null;
    if (!form.instrumental) {
        if (!form.lyrics.trim()) errors.lyrics = 'The lyrics are empty: write the text, or tick Instrumental.';
        else lyrics = form.lyrics;
    }
    if (!form.style.trim()) errors.style = 'Style is required: describe the sound (genre, instruments, voice).';

    const v = asNumber(form.variants);
    const { min: vmin, max: vmax } = limits.variants;
    if (!Number.isInteger(v) || v < vmin || v > vmax) errors.variants = `Variants must be a whole number from ${vmin} to ${vmax}.`;

    const d = asNumber(form.duration);
    const { min: dmin, max: dmax } = limits.duration_s;
    if (!Number.isFinite(d) || d < dmin || d > dmax) errors.duration = `Duration must be from ${dmin} to ${dmax} seconds.`;

    let seed: number | null = null;
    const seedText = form.seed == null ? '' : typeof form.seed === 'number' ? String(form.seed) : form.seed.trim();
    if (seedText !== '') {
        const s = Number(seedText);
        const { min: smin, max: smax } = limits.seed;
        if (!/^\d+$/.test(seedText) || !Number.isSafeInteger(s) || s < smin || s > smax) {
            errors.seed = `Seed must be a whole number from ${smin} to ${smax}, or empty to draw one.`;
        } else seed = s;
    }
    const engine: EngineKey = form.engine ?? DEFAULT_ENGINE;
    const extra: Record<string, any> = {};
    if (engine === 'yue2') {
        extra.backbone = form.backbone || 'stock';
        if (form.voice && !runsOnAudioCpp(form.backbone)) {
            const music = asNumber(form.voiceMusic);
            const sound = asNumber(form.voiceSound);
            if (![music, sound].every(x => Number.isFinite(x) && x >= 0 && x <= 2)) {
                errors.voice = 'The voice strengths must be numbers from 0 to 2.';
            } else extra.adapters = [{ name: form.voice, music, sound }];
        }
    }
    if (takesVocalLanguage(engine) && !form.instrumental && form.vocalLanguage) extra.vocal_language = form.vocalLanguage;
    if (Object.keys(errors).length) return { ok: false, errors };
    const prep = lyricsPrepFor(form.lyricsPrep, lyrics, engine);
    if (Object.keys(prep).length) extra.lyrics_prep = prep;
    return { ok: true, params: { lyrics, style: form.style, variants: v, duration_s: d, seed, engine, ...extra } };
}

/** The form field a core `field` names (`ParamsError.field`), else 'form'. */
export function formFieldOf(coreField: string | null | undefined): FormField {
    switch (coreField) {
        case 'lyrics': return 'lyrics';
        case 'style': return 'style';
        case 'variants': return 'variants';
        case 'duration_s': return 'duration';
        case 'seed': return 'seed';
        case 'engine': return 'engine';
        case 'backbone': return 'backbone';
        case 'adapters': return 'voice';
        case 'vocal_language': return 'vocalLanguage';
        default: return 'form';
    }
}

// -- level matching (decision 37) ------------------------------------------------

/** ffmpeg's ebur128 never reads below this; a take at the floor is silent or shorter
 *  than one gating block, and is not matched against. */
export const LUFS_FLOOR = -70;

/** A take within this many dB of the quietest one is played as it is (no gain, "equal loudness"). */
export const LEVEL_MATCH_EPSILON_DB = 0.05;

export function dbToGain(db: number): number {
    return Math.pow(10, db / 20);
}

/** "−1.5" with a real minus sign; "0.0" for zero. */
export function formatDb(db: number, digits = 1): string {
    const r = Number(db.toFixed(digits));
    if (r === 0) return (0).toFixed(digits);
    return `${r < 0 ? '−' : '+'}${Math.abs(r).toFixed(digits)}`;
}

export function takeLetter(index: number): string {
    return String.fromCharCode(65 + index);
}

export interface LevelMatch {
    /** True only when every take has a usable measurement. */
    matched: boolean;
    /** Per take, in order: the dB applied (0 or negative) and its linear gain (<= 1). */
    db: number[];
    gain: number[];
    /** "matched: −1.5 dB on A", or "not level-matched: ...". */
    label: string;
}

/** Ask again once when a call fails (an answer that is not ok, or a throw), after `delayMs`; the
 *  second answer is returned whatever it is. `null` (a call already in flight) and an `unavailable`
 *  answer (the core is not there) are not retried. For a
 *  loudness measurement that failed on a file still being written or a busy ffmpeg: without it the
 *  take stays "not level-matched" until the review is opened again. */
export async function askAgain<T extends { ok: boolean; unavailable?: boolean } | null>(
    call: () => Promise<T>,
    delayMs: number,
    sleep: (ms: number) => Promise<void> = ms => new Promise(r => setTimeout(r, ms)),
): Promise<T> {
    let first: T | undefined;
    try {
        first = await call();
        if (first === null || first.ok || first.unavailable) return first;
    } catch {
        first = undefined;
    }
    await sleep(delayMs);
    return call();
}

/** The display gains that play every take at the quietest one's integrated loudness:
 *  the louder ones are turned down, nothing is turned up (`volume` stops at 1). Without
 *  a usable measurement for every take nothing is changed and the label says so. `names`
 *  names the entries in the label (default the take letters; the review adds the Original). */
export function levelMatch(loudness: readonly (TakeLoudness | null | undefined)[], names?: readonly string[]): LevelMatch {
    const n = loudness.length;
    const nameOf = (i: number) => names?.[i] ?? takeLetter(i);
    const flat = (label: string): LevelMatch => ({ matched: false, db: Array(n).fill(0), gain: Array(n).fill(1), label });
    if (!n) return flat('not level-matched: no takes');
    const missing = loudness.map((l, i) => (l && Number.isFinite(l.lufs_i) ? null : nameOf(i))).filter(Boolean) as string[];
    if (missing.length) {
        return flat(`not level-matched: the loudness of ${missing.join(', ')} is not measured yet`);
    }
    const lufs = loudness.map(l => l!.lufs_i);
    const floor = lufs.map((v, i) => (v <= LUFS_FLOOR + 0.05 ? nameOf(i) : null)).filter(Boolean) as string[];
    if (floor.length) return flat(`not level-matched: ${floor.join(', ')} is silent or too short to measure`);
    const target = Math.min(...lufs);
    // A difference under LEVEL_MATCH_EPSILON_DB is not turned down at all, so the label "equal
    // loudness, no change" is true of the gain actually applied (it used to apply the tiny gain and
    // still say "no change").
    const db = lufs.map(v => {
        const d = Math.min(0, target - v);
        return d > -LEVEL_MATCH_EPSILON_DB ? 0 : d;
    });
    const gain = db.map(dbToGain);
    const turned = db.map((d, i) => (d < 0 ? `${formatDb(d)} dB on ${nameOf(i)}` : null)).filter(Boolean);
    const label = turned.length ? `matched: ${turned.join(', ')}` : 'matched: equal loudness, no change';
    return { matched: true, db, gain, label };
}

// -- the A/B position --------------------------------------------------------------

/** Stay this far before the end, so a switch at the very end does not land on `ended`. */
export const AB_END_GUARD_S = 0.05;

/** Where the other take starts when A/B switches at `t`: the same time, clamped to the
 *  other take's length (takes can differ by a frame or more). */
export function abSwitchPosition(t: number, otherDuration: number | null | undefined): number {
    const pos = Number.isFinite(t) && t > 0 ? t : 0;
    if (typeof otherDuration !== 'number' || !Number.isFinite(otherDuration) || otherDuration <= 0) return pos;
    return Math.min(pos, Math.max(0, otherDuration - AB_END_GUARD_S));
}

/** The take a key selects: 'a'..'d' by letter; pressing the letter of the take already
 *  playing toggles back to the one before (so `B`, SPEC §9's A/B key, flips A and B).
 *  `original` is the index of the Original entry (after the takes), picked by O the same way. */
export function abKeyTarget(key: string, count: number, current: number, previous: number | null, original: number | null = null): number | null {
    const k = key.toLowerCase();
    if (k.length !== 1 || k < 'a' || k > 'z') return null;
    const valid = (j: number | null): j is number => j !== null && j !== current && (j < count || j === original);
    if (k === ORIGINAL_KEY && original !== null) {
        if (current !== original) return original;
        return valid(previous) ? previous : null;
    }
    const i = k.charCodeAt(0) - 97;
    if (i >= count) return null;
    if (i === current) {
        if (valid(previous)) return previous;
        if (count === 2) return 1 - current;
        return null;
    }
    return i;
}

// -- the Original in the A/B (Mike, DPC Project #48, 2026-12-11) -------------------

/** The key and the name of the source track's entry in the A/B review. */
export const ORIGINAL_KEY = 'o';
// Screen word "Source" (Mike, DPC Project #53/#56: GLOSSARY term `source track`); the key stays O.
export const ORIGINAL_NAME = 'Source';

/** Job types whose takes were made from a library track (core job_schemas: `track_id`, for a song
 *  job also `params.source_track_id`): a region edit, same style, a cover, a song from its lyrics. */
const SOURCE_JOB_TYPES = new Set(['edit', 'generate_similar', 'cover', 'generate_from_lyrics']);

/** The library track a job's takes were made from, or null (a song from the person's own text). */
export function jobSourceTrackId(job: Pick<MusicJob, 'type' | 'track_id' | 'params'>): string | null {
    if (!SOURCE_JOB_TYPES.has(job.type)) return null;
    const id = job.track_id ?? job.params?.source_track_id;
    return typeof id === 'string' && id ? id : null;
}

/** The seconds of context on each side of a region edit's region: "Play region" starts this far
 *  before it, and the review's selection reaches this far beyond it. */
export const REGION_CONTEXT_S = 2;

/** The selection a region edit's review opens on (looping, so A/B hears the same seconds of the
 *  original and each take): the region with REGION_CONTEXT_S on each side, inside the track. */
export function editReviewSelection(
    job: Pick<MusicJob, 'type' | 'region'>,
    duration?: number | null,
): { start: number; end: number } | null {
    const r = job.type === 'edit' ? job.region : null;
    if (!r || !Number.isFinite(r.t_start) || !Number.isFinite(r.t_end) || !(r.t_end > r.t_start)) return null;
    const start = Math.max(0, r.t_start - REGION_CONTEXT_S);
    let end = r.t_end + REGION_CONTEXT_S;
    if (typeof duration === 'number' && Number.isFinite(duration) && duration > 0) end = Math.min(duration, end);
    return end > start ? { start, end } : null;
}

// -- the reason box (decision 35) -------------------------------------------------

export const MAX_REASON_TEXT = 2000;

/** Whether a Discard / None of these reason can be sent: text, a class, or both, the
 *  text within the core's limit. */
export function reasonCheck(text: string, reasonClass: string | null | undefined, max = MAX_REASON_TEXT): { ok: boolean; message: string } {
    const t = (text ?? '').trim();
    if (!t && !reasonClass) return { ok: false, message: 'Say why: type a reason, pick a class, or both.' };
    if (t.length > max) return { ok: false, message: `The reason is longer than ${max} characters.` };
    return { ok: true, message: '' };
}

/** The reason part of `discard_music_take` / `reject_all_music_takes`. */
export function reasonPayload(text: string, reasonClass: string | null | undefined): { reason_text?: string; reason_class?: string } {
    const out: { reason_text?: string; reason_class?: string } = {};
    const t = (text ?? '').trim();
    if (t) out.reason_text = t;
    if (reasonClass) out.reason_class = reasonClass;
    return out;
}

/** The dictionary entries offered under the input: the core's answer for the prefix,
 *  without the one already typed in full. */
export function reasonSuggestions(reasons: readonly DiscardReason[], typed: string, limit = 8): DiscardReason[] {
    const key = typed.split(/\s+/).filter(Boolean).join(' ').toLowerCase();
    return reasons.filter(r => r.key !== key).slice(0, limit);
}

// -- take info ---------------------------------------------------------------------

function clock(seconds: number): string {
    const s = Math.round(seconds);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** "yue2.cpp · seed 42 · lm_seed 42 · variant 1 · batch 1, index 0 · 0:30 · −14.0 LUFS / −1.0 dBTP". */
export function takeInfo(take: MusicTake): string {
    const parts: string[] = [];
    if (take.engine) parts.push(take.engine);
    if (take.stem) parts.push(take.stem);
    if (typeof take.seed === 'number') parts.push(`seed ${take.seed}`);
    if (typeof take.lm_seed === 'number' && take.lm_seed !== take.seed) parts.push(`lm_seed ${take.lm_seed}`);
    parts.push(`variant ${take.variant}`);
    if (typeof take.synth_batch_size === 'number') parts.push(`batch ${take.synth_batch_size}, index ${take.synth_batch_index ?? '?'}`);
    const d = take.file?.duration_s;
    if (typeof d === 'number' && Number.isFinite(d)) parts.push(clock(d));
    const l = take.loudness;
    if (l && Number.isFinite(l.lufs_i)) {
        const tp = typeof l.true_peak_dbtp === 'number' ? ` / ${formatDb(l.true_peak_dbtp)} dBTP` : '';
        parts.push(`${formatDb(l.lufs_i)} LUFS${tp}`);
    } else parts.push('loudness not measured');
    return parts.join(' · ');
}

/** The gate names in the order the review shows them, with their plain words. */
const QA_GATE_WORDS: Record<string, string> = {
    length: 'length',
    clipping: 'clipping',
    true_peak: 'true peak',
    silence: 'silence',
};

export interface TakeQaBadge {
    kind: 'passed' | 'failed' | 'unknown';
    /** "QA passed", "QA failed: clipping, silence" or "QA not measured". */
    label: string;
    /** One line per gate that failed or was not measured, for the hover text. */
    details: string[];
}

/**
 * The badge beside a take: passed, the failed gates by name, or not measured. A take with no
 * report (made before stage-1 QA) and a gate that could not be measured are never shown as a pass.
 * QA flags a take; it never rejects it, so a failure is amber text, not a block.
 */
export function takeQaBadge(take: MusicTake): TakeQaBadge {
    const report = take.qa_report;
    if (!report || typeof report !== 'object' || !report.gates) {
        return { kind: 'unknown', label: 'QA not measured', details: ['No stage-1 QA record on this take.'] };
    }
    const names = Object.keys(QA_GATE_WORDS);
    const failed = names.filter(n => report.gates[n]?.status === 'fail');
    const unknown = names.filter(n => report.gates[n]?.status !== 'pass' && report.gates[n]?.status !== 'fail');
    const line = (n: string) => `${QA_GATE_WORDS[n]}: ${report.gates[n]?.detail ?? 'not measured'}`;
    if (failed.length) {
        return { kind: 'failed', label: `QA failed: ${failed.map(n => QA_GATE_WORDS[n]).join(', ')}`, details: [...failed, ...unknown].map(line) };
    }
    if (unknown.length || report.verdict !== 'passed') {
        return { kind: 'unknown', label: 'QA not measured', details: unknown.map(line).concat(report.note ? [report.note] : []) };
    }
    return { kind: 'passed', label: 'QA passed', details: names.map(line) };
}

/** "Kept", "Discarded: muddy mix (struct)", or '' while pending. */
export function takeDecisionText(take: MusicTake): string {
    if (take.decision === 'accepted') return 'Kept';
    if (take.decision === 'rejected') {
        const why = [take.reason_text, take.reason_class ? `(${take.reason_class})` : ''].filter(Boolean).join(' ');
        return why ? `Discarded: ${why}` : 'Discarded';
    }
    return '';
}

/** Keep and Discard are offered for a pending take of a job in review (or already
 *  accepted: another take may still be kept or discarded); None of these only in review. */
export function takeDecidable(job: Pick<MusicJob, 'state'>, take: Pick<MusicTake, 'decision'>): boolean {
    return (job.state === 'review' || job.state === 'accepted') && take.decision === 'pending';
}
