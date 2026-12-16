<!-- ProvidersEditor.svelte -->
<!-- View and manage AI provider configuration -->

<script lang="ts">
  import { createEventDispatcher, onDestroy } from 'svelte';
  import { nodeStatus, sendCommand, peerProviders, providerAccounts, getProviderBalances, modelDownloadCompleted, agentsList } from '$lib/coreService';
  import { get } from 'svelte/store';
  import { agentHostDisplay, deleteProviderPrompt, NOT_AVAILABLE_NOW } from './agentComputeHost';
  import {
    peerChoices, peerDisplayName, peerModelChoices, remotePeerFields, remotePeerModelState,
    REMOTE_PEER_TYPE_LABEL, type PeerModelChoice,
  } from '$lib/utils/remotePeerProvider';
  import { voiceMemoryNote } from '$lib/utils/voiceMemoryExtra';
  import {
    blockedModelLine, formatQuotaLine, formatQuotaLineTitle, quotaHasWarning,
    accountLevel, balanceErrorText, providerTypeLabel, type AccountRow,
  } from './inferenceSharing';
  import { confirmAsync } from '$lib/utils/dialog';
  import { enginePinLines, runsRetainedPin, type EnginePins } from '$lib/utils/enginePins';
  import {
    isUncPath, kvSnapshotBlocks, ttlPlaceholder, KV_SNAPSHOT_DEFAULT_MAX_GIB, KV_SNAPSHOTS_DISK_HINT,
    KV_SNAPSHOTS_FOLDER_LABEL, KV_SNAPSHOTS_HELP, KV_SNAPSHOTS_UNC_WARNING, type KvSnapshotsRow,
  } from '$lib/utils/kvSnapshots';
  import {
    backgroundSkipLines, cardQueueLines, noLocalEngineText, otherCardHolderLines,
    type BackgroundSkipRow, type CardHolderRow, type CardQueueRow,
  } from '$lib/utils/cardQueue';
  import { trackRename } from '$lib/utils/aliasRenames';
  import {
    groupModelFiles, modelFileLabel, mmprojAfterChoosing, projectorsBeside, type ModelFileRow,
  } from '$lib/utils/modelFiles';
  import {
    runConfigOptions, sizeForRunConfig, strataSizeLine, suggestedConversationCacheMib, suggestionMarkText, cacheSuggestionMayNotFit,
    freeCommitMibOf, STRATA_ESTIMATE_LABEL, suggestedResidentBudget, residentSuggestionMarkText, residentSuggestionWhy, residentBudgetError,
    type ResidentSuggestion, type StrataModelFamily, type StrataModelSize,
  } from '$lib/utils/strataInstall';
  import { STRATA_MODEL_DOWNLOAD } from '$lib/utils/strataModelDownload';
  import { groupModels, modelOptionLabel, type ProviderModel } from '$lib/utils/providerModelOptions';
  import { envNameOrUndefined, looksLikeKey } from '$lib/utils/apiKeyEnv';
  import { parseSwapWait, SWAP_WAIT_REFUSAL } from '$lib/utils/swapWait';
  import { isProviderDraftFilled, validateProviderDraftForAdd, suggestProviderAlias } from '$lib/utils/providerDraft';
  import {
    STRATA_MODEL_PARAMS, parseModelParam, modelParamText, basePlaceholder, pleAfterNativeChange,
    versionDiffers, cacheSummaryLine, freeCommitLine, type StrataParamSpec,
    type FreeCommitReading, STRATA_CACHE_ADMISSION, admissionPlaceholder, cacheFlagsLine,
    engineAdmissionLine, ENGINE_BACKEND_HELP, ENGINE_BACKEND_OWN_FOLDER, engineBackendOptions,
    strataWindowHint, draftingSelectValue, draftingFromSelect, draftingHelp, DRAFTING_AUTO_LABEL,
    STRATA_DRAFTING_CHOICES, pictureReaderSelectValue, PICTURE_READER_OPTIONS, pictureReaderHelp,
    engineDraftingLine, SSD_TIER_LABEL, SSD_TIER_HINT, ssdTierExtraArgsNote,
    LOOP_ADAPTER_LABEL, LOOP_ADAPTER_HELP, LOOP_PASSES_LABEL, LOOP_PASSES_HELP, loopExtraArgsNote,
  } from '$lib/utils/strataFields';

  export let open: boolean = false;

  const dispatch = createEventDispatcher();

  // Provider cards fold to their header (alias, badges, type and model). Open cards are kept by
  // index for this sitting, so typing a new alias does not fold the card, and remembered by alias
  // in this browser; storage that throws only loses the memory.
  const EXPANDED_KEY = 'dpc.providersEditor.expanded';
  function readStoredExpanded(): Set<string> {
    try {
      const raw = JSON.parse(localStorage.getItem(EXPANDED_KEY) || '[]');
      return new Set(Array.isArray(raw) ? raw.filter((a) => typeof a === 'string') : []);
    } catch {
      return new Set();
    }
  }
  const storedExpanded: Set<string> = readStoredExpanded();
  let expanded: Record<number, boolean> = {};
  function writeStoredExpanded(): void {
    try {
      localStorage.setItem(EXPANDED_KEY, JSON.stringify([...storedExpanded]));
    } catch {
      // Not remembered; the cards still fold and unfold.
    }
  }
  function isExpanded(i: number, alias: string, open: Record<number, boolean>): boolean {
    return open[i] ?? storedExpanded.has(alias);
  }
  function setExpanded(i: number, alias: string, value: boolean): void {
    expanded = { ...expanded, [i]: value };
    if (value) storedExpanded.add(alias);
    else storedExpanded.delete(alias);
    writeStoredExpanded();
  }
  function setAllExpanded(providers: { alias: string }[], value: boolean): void {
    const next: Record<number, boolean> = {};
    providers.forEach((p, i) => {
      next[i] = value;
      if (value) storedExpanded.add(p.alias);
      else storedExpanded.delete(p.alias);
    });
    expanded = next;
    writeStoredExpanded();
  }

  type ProviderType = 'ollama' | 'openai_compatible' | 'anthropic' | 'zai' | 'deepseek' | 'neuraldeep' | 'llamacpp_server' | 'strata' | 'local_whisper' | 'dpc_agent' | 'gemini' | 'gigachat' | 'remote_peer';

  type Provider = {
    alias: string;
    type: ProviderType;
    model?: string;          // Optional for dpc_agent type
    host?: string;           // Ollama only
    base_url?: string;       // OpenAI only
    api_key?: string;        // Plaintext (local providers only)
    api_key_env?: string;    // Environment variable (cloud providers)
    context_window?: number; // Optional override
    temperature?: number;    // Model creativity (0.0-2.0, default 0.7)
    max_tokens?: number;     // Max output tokens (zai/deepseek/neuraldeep/anthropic/llamacpp_server/strata)
    top_p?: number;          // Nucleus sampling (zai, ollama)
    // Whether the model reasons before answering. Unset is not the same as
    // false: unset lets the capability decide, false says no to a model that
    // can (Ollama only).
    think?: boolean;
    // Ollama sampling params (unset = modelfile default)
    min_p?: number;
    presence_penalty?: number;
    repeat_penalty?: number;
    top_k?: number;
    num_predict?: number;
    // llamacpp_server specific: the model file the DPC-owned llama-server
    // child serves, the per-request thinking cap (ADR-040 route b2), and the
    // supervisor knobs the form exposes doors to
    gguf_path?: string;
    reasoning_effort?: string;
    reasoning_budget_tokens?: number;
    mmproj?: string;         // vision projector; absent = text-only child
    n_ctx?: number;          // KV cells the child allocates (-c); unset = 262144
    cache_type_k?: string;   // KV quant; unset = the auto ladder (q8_0 -> q4_0)
    cache_type_v?: string;
    n_parallel?: number;     // unset = the server's own slot choice
    n_ubatch?: number;       // micro-batch; unset = the build's 512
    n_batch?: number;        // logical batch, the micro-batch's ceiling
    cache_reuse?: number;    // KV-shift reuse chunk; unset = the build's 0 (off)
    image_max_tokens?: number; // image-token cap (--image-max-tokens); unset = the server's own (~4096)
    // The rest of the supervisor's DEFAULTS. They were reachable only by hand-
    // editing providers.json, which is how a measured MTP experiment came to be
    // set on the wrong field: `spec_draft_n_max` had no control, so "n=4" landed
    // on Parallel slots and the run measured nothing.
    binary_path?: string;       // overrides the ADR-040 pin; missing file = a loud refusal
    n_gpu_layers?: number;      // unset = 999, every context fully on the card
    flash_attn?: boolean;       // unset = false
    spec_type?: string;         // unset = draft-mtp
    spec_draft_n_max?: number;  // unset = 3
    ctx_checkpoints?: number;   // unset = the build's 32
    checkpoint_min_step?: number; // unset = the build's 8192
    kv_unified?: boolean;       // unset = true; only meaningful above one slot
    cache_ram_mib?: number;     // host RAM prompt cache, not VRAM
    vram_overhead_mib?: number; // what a loaded context costs beyond weights and KV
    slot_save_path?: string;    // both engines: the folder of KV snapshots (a conversation's engine state, kept at a stop)
    kv_snapshot_ttl_s?: number; // both engines: seconds a KV snapshot is kept; unset = 86400 (24 h)
    kv_snapshot_max_gib?: number; // both engines: GiB the snapshots may take; unset = 32
    jinja?: boolean;            // unset = true
    start_timeout_s?: number;   // unset = 300
    extra_args?: string[];      // raw flags appended last, one token per entry
    // strata specific (ADR-044 point 7): DPC starts Strata's launcher from a
    // base run config and these fields override it; unset keeps the base value.
    strata_install_dir?: string;
    strata_base_config?: string;
    strata_engine_backend?: string; // Strata's --backend word; empty = Strata picks by the card
    strata_loop_adapter?: string;   // --loop-adapter, a .safetensors looped-adapter checkpoint; needs an own engine build
    strata_loop_passes?: number;    // --loop-passes, 2..8; unset = the engine default (2)
    native_gguf?: string;        // --native, the first shard
    ple_gguf?: string;           // --ple-gguf, suggested from the first shard
    pack_dir?: string;           // --pack
    mtp_dir?: string;            // --mtp
    expert_profile?: string;     // --expert-profile
    control_vector_file?: string; // file of --control-vector-scaled <file>:<scale>
    conversation_cache_mib?: number;   // no default: a dated measurement
    conversation_cache_slots?: number;
    // The cache's admission rules: unset writes Strata's default, explicitly.
    conversation_cache_min_free_mib?: number; // --conversation-cache-min-free-mib, physical RAM floor
    conversation_cache_min_tokens?: number;   // --conversation-cache-min-tokens
    conversation_cache_park_gain?: number;    // --conversation-cache-park-gain
    conversation_spill_mib?: number;          // the SSD tier's cap, MiB; unset or 0 = off
    max_context?: number;        // the SERVER window, not context_window
    resident_budget_gib?: number; // --resident-budget-gib, host RAM pinned for experts
    vram_reserve_mib?: number;   // --vram-reserve-mib, VRAM left for other programs
    vision?: boolean;            // unset = the base config decides
    control_vector?: boolean;    // unset = the base config decides
    drafting?: 'mtp' | 'dflash2'; // Strata's drafter; unset = auto, Strata decides (never stored as "auto")
    vision_elastic?: boolean;    // the vision block's `elastic`: true = reader starts with the first picture; unset = auto
    model_params?: Record<string, unknown>; // Strata /config keys (runconfig.py EDITABLE)
    // Local Whisper specific (v0.13.1+)
    device?: string;         // 'cuda', 'cpu', or 'auto'
    compile_model?: boolean; // torch.compile optimization
    use_flash_attention?: boolean; // Flash Attention 2 (optional)
    chunk_length_s?: number; // Chunked transcription
    batch_size?: number;     // Batch size for processing
    language?: string;       // 'auto' or specific language code
    task?: string;           // 'transcribe' or 'translate'
    lazy_loading?: boolean;  // Load model on first use
    // Remote Peer specific (v0.18.0+)
    peer_id?: string;        // Remote peer's node ID (also used by dpc_agent for remote inference)
    provider?: string;       // Remote provider alias (optional)
    timeout?: number;        // Request timeout in seconds
    // DPC Agent remote inference (v0.18.1+ KISS approach)
    remote_model?: string;   // Model preference for remote peer
    remote_provider?: string; // Provider preference for remote peer
    // Thinking/reasoning (v0.15.0+)
    thinking?: {
      enabled?: boolean;
      budget_tokens?: number;
    };
    // GigaChat specific (v0.21.0+)
    scope?: string;        // 'GIGACHAT_API_PERS' | 'GIGACHAT_API_B2B' | 'GIGACHAT_API_CORP'
    verify_ssl?: boolean;
    ca_bundle_file?: string;
  };

  type ProvidersConfig = {
    default_provider: string;
    vision_provider?: string;  // Optional vision provider for image queries
    voice_provider?: string;   // v0.13.0+: Optional voice provider for transcription
    agent_provider?: string;   // v0.18.0+: Optional agent provider for AI agent
    knowledge_provider?: string;  // Provider that extracts knowledge from a conversation
    providers: Provider[];
  };

  let config: ProvidersConfig | null = null;
  let selectedTab: 'list' | 'add' = 'list';
  let editMode: boolean = false;
  let editedConfig: ProvidersConfig | null = null;
  let isSaving: boolean = false;
  let saveMessage: string = '';
  let saveMessageType: 'success' | 'error' | '' = '';

  // Tauri only. The browser dev server has no file dialog, and a Browse button
  // that silently does nothing is worse than no button — so the control is not
  // rendered there at all. Re-checked whenever the modal opens rather than once
  // at init: `window.isTauri` is set during the page's onMount, which can land
  // after this component is constructed.
  $: canBrowse = open
    && typeof window !== 'undefined'
    && ((window as any).isTauri === true || !!(window as any).__TAURI__);

  // Three setters shared by the supervisor-flag controls below. Written once
  // rather than inlined twelve times: an empty control means "unset", and unset
  // has to delete the key, not write 0 / "" / false — the supervisor fills its
  // own DEFAULTS over whatever the alias omits, so a written falsy value is a
  // different instruction from an absent one.
  function setNum(i: number, key: keyof Provider, raw: string, float = false) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i] as any;
    const n = float ? parseFloat(raw) : parseInt(raw);
    if (raw === '' || isNaN(n)) delete p[key];
    else p[key] = n;
    editedConfig = editedConfig;
  }

  function setStr(i: number, key: keyof Provider, raw: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i] as any;
    if (raw === '') delete p[key];
    else p[key] = raw;
    editedConfig = editedConfig;
  }

  /** Tri-state: '' leaves the key out, 'true'/'false' write the boolean.
   *  A checkbox cannot express "unset", and for jinja and kv_unified the
   *  default is true — so an unchecked box would silently mean "off". */
  function setBool(i: number, key: keyof Provider, raw: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i] as any;
    if (raw === '') delete p[key];
    else p[key] = raw === 'true';
    editedConfig = editedConfig;
  }

  /** `extra_args` is a flag array; the textarea holds one token per line so a
   *  path with spaces survives, which a space-split would tear in half. */
  function setExtraArgs(i: number, raw: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i];
    const tokens = raw.split('\n').map((s) => s.trim()).filter((s) => s.length > 0);
    if (tokens.length === 0) delete p.extra_args;
    else p.extra_args = tokens;
    editedConfig = editedConfig;
  }

  /** Same dialog for the server executable, which has its own extension. */
  async function pickBinaryPath(i: number) {
    if (!editedConfig || !canBrowse) return;
    const provider = editedConfig.providers[i];
    const current = provider.binary_path || '';
    const startIn = current ? current.replace(/[\\/][^\\/]*$/, '') : undefined;
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({
        multiple: false,
        directory: false,
        defaultPath: startIn,
        title: 'Select a llama-server executable',
        filters: [
          { name: 'Executable', extensions: ['exe'] },
          { name: 'All files', extensions: ['*'] },
        ],
      });
      if (typeof picked !== 'string' || !picked) return;
      provider.binary_path = picked;
      editedConfig = editedConfig;
    } catch (err) {
      console.error('[ProvidersEditor] binary dialog failed:', err);
    }
  }

  /** The KV snapshots folder of a llama-server alias: a folder dialog, like Strata's. */
  async function pickKvSnapshotsFolder(i: number) {
    if (!editedConfig || !canBrowse) return;
    const p = editedConfig.providers[i];
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({
        multiple: false,
        directory: true,
        defaultPath: p.slot_save_path || undefined,
        title: STRATA_PICK.slot_save_path.title,
      });
      if (typeof picked !== 'string' || !picked) return;
      p.slot_save_path = picked;
      editedConfig = editedConfig;
    } catch (err) {
      console.error('[ProvidersEditor] KV snapshots folder dialog failed:', err);
    }
  }

  /** Fill a model path from a file dialog, starting where the current value points. */
  async function pickModelPath(i: number, field: 'gguf_path' | 'mmproj') {
    if (!editedConfig || !canBrowse) return;
    const provider = editedConfig.providers[i];
    // For mmproj fall back to the GGUF's own folder: a projector almost always
    // ships beside the weights it belongs to.
    const current = provider[field] || provider.gguf_path || '';
    const startIn = current ? current.replace(/[\\/][^\\/]*$/, '') : undefined;
    try {
      // Named to avoid shadowing this component's own `open` prop.
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({
        multiple: false,
        directory: false,
        defaultPath: startIn,
        title: field === 'mmproj'
          ? 'Select the vision projector (mmproj)'
          : 'Select the GGUF model file',
        filters: [
          { name: 'GGUF model', extensions: ['gguf'] },
          { name: 'All files', extensions: ['*'] },
        ],
      });
      if (typeof picked !== 'string' || !picked) return;   // cancelled
      provider[field] = picked;
      editedConfig = editedConfig;
    } catch (err) {
      console.error('[ProvidersEditor] file dialog failed:', err);
    }
  }

  // --- strata (ADR-044 point 7) ---------------------------------------------

  type StrataPathKey = 'strata_install_dir' | 'strata_base_config' | 'native_gguf' | 'ple_gguf'
    | 'pack_dir' | 'mtp_dir' | 'expert_profile' | 'mmproj' | 'control_vector_file' | 'slot_save_path'
    | 'strata_loop_adapter';

  const STRATA_PICK: Record<StrataPathKey, { title: string; directory?: boolean; ext?: string[] }> = {
    strata_install_dir: { title: 'Select the Strata folder (serve/server.py, .venv)', directory: true },
    strata_base_config: { title: 'Select a Strata run config (strata-<model>.json)', ext: ['json'] },
    strata_loop_adapter: { title: 'Select the looped adapter (.safetensors)', ext: ['safetensors'] },
    native_gguf: { title: 'Select the first model shard (…-00001-of-0000N.gguf)', ext: ['gguf'] },
    ple_gguf: { title: 'Select the PLE shard (--ple-gguf)', ext: ['gguf'] },
    pack_dir: { title: 'Select the expert pack folder (--pack)', directory: true },
    mtp_dir: { title: 'Select the MTP folder (--mtp)', directory: true },
    expert_profile: { title: 'Select the expert profile (--expert-profile)', ext: ['bin'] },
    mmproj: { title: 'Select the vision projector (mmproj)', ext: ['gguf'] },
    control_vector_file: { title: 'Select the control vector (.gguf)', ext: ['gguf'] },
    slot_save_path: { title: 'Select the KV snapshots folder (slot_save_path)', directory: true },
  };

  // The model files, each overriding the base config's value (empty = keep it).
  const STRATA_FILE_FIELDS: { key: StrataPathKey; label: string; hint: string }[] = [
    { key: 'native_gguf', label: 'Model, first shard (--native)',
      hint: 'The first shard of the model, …-00001-of-0000N.gguf. For a two-shard set, picking it fills the PLE shard below with the second shard (editable). For more shards the PLE field stays empty and the engine finds the table itself.' },
    { key: 'ple_gguf', label: 'PLE shard (--ple-gguf)',
      hint: 'The shard holding the per-layer embeddings. Empty keeps the base config\'s, except when the first shard above is changed: then the old model\'s PLE shard is not used and the engine finds the table in the new model.' },
    { key: 'pack_dir', label: 'Expert pack folder (--pack)',
      hint: 'The packed experts the engine streams from disk, with the tokenizer inside. Empty keeps the base config\'s.' },
    { key: 'mtp_dir', label: 'MTP folder (--mtp)',
      hint: 'The multi-token-prediction head for speculative decoding. Empty keeps the base config\'s.' },
    { key: 'expert_profile', label: 'Expert profile (--expert-profile)',
      hint: 'Which experts the engine keeps resident, from a profiling run. Empty keeps the base config\'s.' },
  ];

  /** Set a strata path field; the first shard also refreshes the suggested PLE shard. */
  function setStrataPath(i: number, key: StrataPathKey, raw: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i] as any;
    const value = raw.trim();
    if (key === 'native_gguf') {
      const ple = pleAfterNativeChange(p.ple_gguf, p.native_gguf, value);
      if (ple) p.ple_gguf = ple; else delete p.ple_gguf;
    }
    if (value === '') delete p[key]; else p[key] = value;
    editedConfig = editedConfig;
    if (key === 'strata_install_dir' || key === 'strata_base_config') inspectStrataBase(i);
  }

  /** The engine backend select: a value from the backend's list, or empty for Strata's own pick. */
  function setStrataEngineBackend(i: number, value: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i] as any;
    if (value === '') delete p.strata_engine_backend; else p.strata_engine_backend = value;
    editedConfig = editedConfig;
  }

  async function pickStrataPath(i: number, key: StrataPathKey) {
    if (!editedConfig || !canBrowse) return;
    const p = editedConfig.providers[i] as any;
    const spec = STRATA_PICK[key];
    const current: string = p[key] || strataInspect[i]?.values?.[key] || p.strata_install_dir || '';
    const startIn = current ? (spec.directory ? current : current.replace(/[\\/][^\\/]*$/, '')) : undefined;
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({
        multiple: false,
        directory: !!spec.directory,
        defaultPath: startIn,
        title: spec.title,
        filters: spec.directory ? undefined : [
          { name: spec.ext?.join(', ') ?? 'File', extensions: spec.ext ?? ['*'] },
          { name: 'All files', extensions: ['*'] },
        ],
      });
      if (typeof picked !== 'string' || !picked) return;
      setStrataPath(i, key, picked);
    } catch (err) {
      console.error('[ProvidersEditor] strata dialog failed:', err);
    }
  }

  // What each edited strata alias's base config would start with, by form index.
  type StrataInspect = {
    loading: boolean; error: string; path?: string; model_name?: string;
    values?: Record<string, any>; model_params?: Record<string, unknown>;
    control_vector_scale?: string | null; suggested_ple_gguf?: string | null; missing_files?: string[];
  };
  let strataInspect: Record<number, StrataInspect> = {};
  const autoInspected = new Set<number>();

  async function inspectStrataBase(i: number) {
    const p = editedConfig?.providers[i];
    if (!p || p.type !== 'strata') return;
    if (!p.strata_base_config) {
      strataInspect[i] = { loading: false, error: '' };
      return;
    }
    strataInspect[i] = { ...(strataInspect[i] ?? {}), loading: true, error: '' };
    try {
      const r = await sendCommand('strata_inspect_base_config', {
        path: p.strata_base_config, install_dir: p.strata_install_dir || '',
      });
      if (r?.status === 'success') {
        strataInspect[i] = { loading: false, error: '', ...r };
        // The served model name defaults to the base config's, so a new alias saves.
        if (editedConfig && !editedConfig.providers[i].model && r.model_name) {
          editedConfig.providers[i].model = r.model_name;
          editedConfig = editedConfig;
        }
      } else {
        strataInspect[i] = { loading: false, error: r?.message || 'Could not read the base config' };
      }
    } catch (error) {
      strataInspect[i] = { loading: false, error: `Error: ${error}` };
    }
  }

  $: if (open && editMode && editedConfig) {
    editedConfig.providers.forEach((p, i) => {
      if (p.type === 'strata' && !autoInspected.has(i)) {
        autoInspected.add(i);
        inspectStrataBase(i);
      }
    });
  }
  $: if (!editMode) autoInspected.clear();

  function strataBase(inspect: typeof strataInspect, i: number, key: string): unknown {
    return inspect[i]?.values?.[key];
  }

  /** Tri-state for vision / control_vector: '' leaves the base config's choice. */
  function strataTriValue(v: boolean | undefined): string {
    return v === undefined ? '' : v ? 'true' : 'false';
  }

  /** The drafter dropdown: auto stores nothing, so the key is left out of the alias. */
  function setStrataDrafting(i: number, raw: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i];
    const choice = draftingFromSelect(raw);
    if (choice === undefined) delete p.drafting; else p.drafting = choice;
    editedConfig = editedConfig;
  }

  /** The picture reader dropdown: auto ('') leaves the key out, true / false write the boolean. */
  function setStrataPictureReader(i: number, raw: string) {
    setBool(i, 'vision_elastic', raw === 'auto' ? '' : raw);
  }

  let strataParamErrors: Record<string, string> = {};

  function setStrataParam(i: number, spec: StrataParamSpec, raw: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i];
    const parsed = parseModelParam(spec, raw);
    const errKey = `${i}:${spec.key}`;
    if ('error' in parsed) {
      strataParamErrors[errKey] = parsed.error;
      return;
    }
    delete strataParamErrors[errKey];
    strataParamErrors = strataParamErrors;
    const params = { ...(p.model_params ?? {}) };
    if (parsed.value === undefined) delete params[spec.key];
    else params[spec.key] = parsed.value;
    if (Object.keys(params).length) p.model_params = params; else delete p.model_params;
    editedConfig = editedConfig;
  }

  // Keys of STRATA_MODEL_PARAMS that also have a typed alias field in the Strata section. The
  // typed field wins over the model_params copy, so the list below leaves the copy out: a key
  // offered twice shows one of the two values as if it were in force.
  const TYPED_FIELD_PARAMS = new Set(['vram_reserve_mib']);
  const STRATA_PARAMS_LISTED = STRATA_MODEL_PARAMS.filter((spec) => !TYPED_FIELD_PARAMS.has(spec.key));

  /** The VRAM reserve field: an older alias may still carry the model_params copy, which the
   *  typed value replaces, so a typed value drops it rather than leave it to come back. */
  function setStrataVramReserve(i: number, raw: string) {
    setNum(i, 'vram_reserve_mib', raw);
    const p = editedConfig?.providers[i];
    if (!editedConfig || !p?.model_params || !('vram_reserve_mib' in p.model_params)) return;
    const params = { ...p.model_params };
    delete params.vram_reserve_mib;
    if (Object.keys(params).length) p.model_params = params; else delete p.model_params;
    editedConfig = editedConfig;
  }

  /** What the empty VRAM reserve field resolves to at the next start: the alias's older
   *  model_params value if it has one, else the base config's, else Strata's own 700. */
  function strataVramReservePlaceholder(inspect: typeof strataInspect, i: number): string {
    const older = editedConfig?.providers[i]?.model_params?.vram_reserve_mib;
    if (older !== undefined && older !== null && older !== '') {
      return `${modelParamText(older)} (older model_params value, replaced by one typed here)`;
    }
    return basePlaceholder(strataBase(inspect, i, 'vram_reserve_mib'), 'engine default 700');
  }

  // The local engines' state (local_engine_status): the card holder and each
  // strata alias's supervisor. Read only; loading it never starts an engine.
  let engineStatus: {
    card_holder: any; strata: any[]; free_commit: FreeCommitReading | null; engine_backends: string[];
    pins: Record<string, EnginePins> | null; model_files_dir: string;
    swap_when_idle: boolean; swap_wait_s: number;
    card_holders: CardHolderRow[]; card_queue: CardQueueRow[];
    last_background_skip: Record<string, BackgroundSkipRow>;
    kv_snapshots: Record<string, KvSnapshotsRow>;
  } | null = null;
  let engineStatusError = '';
  let engineStatusLoading = false;
  let engineActionBusy = '';

  async function loadEngineStatus() {
    engineStatusLoading = true;
    try {
      const r = await sendCommand('local_engine_status', {});
      if (r?.status === 'success') {
        engineStatus = {
          card_holder: r.card_holder ?? null, strata: r.strata ?? [], free_commit: r.free_commit ?? null,
          engine_backends: r.engine_backends ?? [], pins: r.pins ?? null,
          model_files_dir: r.model_files_dir ?? '',
          swap_when_idle: r.swap_when_idle ?? false, swap_wait_s: r.swap_wait_s ?? 300,
          card_holders: r.card_holders ?? [], card_queue: r.card_queue ?? [],
          last_background_skip: r.last_background_skip ?? {},
          kv_snapshots: r.kv_snapshots ?? {},
        };
        engineStatusError = '';
      } else {
        engineStatusError = r?.message || 'Could not read the local engines';
      }
    } catch (error) {
      engineStatusError = `Error: ${error}`;
    } finally {
      engineStatusLoading = false;
    }
  }

  // The idle swap of local engines (ADR-044, amendment 2026-11-02): both settings come
  // from local_engine_status and a change goes to set_local_engine_swap, which answers
  // a refusal as an error shown inline; the status is read again either way.
  let swapBusy = false;

  async function setLocalEngineSwap(enabled: boolean, waitText: string | number) {
    const wait = parseSwapWait(waitText);
    if (wait === null) {
      engineStatusError = SWAP_WAIT_REFUSAL;
      await loadEngineStatus();
      return;
    }
    swapBusy = true;
    try {
      const r = await sendCommand('set_local_engine_swap', { enabled, wait_s: wait });
      if (r?.status !== 'success') engineStatusError = r?.message || 'Could not set the idle swap';
    } catch (error) {
      engineStatusError = `Error: ${error}`;
    } finally {
      swapBusy = false;
      await loadEngineStatus();
    }
  }

  // The model files folder: the resolved path comes from local_engine_status, a
  // choice goes to set_model_files_dir (which checks and creates it) and the status
  // is read again. An empty path resets to the default, ~/.dpc/models.
  let modelFilesDirBusy = false;

  async function setModelFilesDir(path: string) {
    modelFilesDirBusy = true;
    try {
      const r = await sendCommand('set_model_files_dir', { path });
      if (r?.status !== 'success') engineStatusError = r?.message || 'Could not set the model files folder';
    } catch (error) {
      engineStatusError = `Error: ${error}`;
    } finally {
      modelFilesDirBusy = false;
      await Promise.all([loadEngineStatus(), loadModelFiles()]);
    }
  }

  // The GGUFs in that folder (list_model_files), for the "From the model files
  // folder" selects of the Add Provider and Edit forms. Read only; it creates nothing.
  let modelFiles: ModelFileRow[] = [];
  let modelRunConfigs: string[] = [];   // absolute paths of strata-*.json in <folder>/strata/run-configs
  let modelFilesError = '';
  let modelFilesLoading = false;

  async function loadModelFiles() {
    modelFilesLoading = true;
    try {
      const r = await sendCommand('list_model_files', {});
      if (r?.status === 'success') {
        modelFiles = r.model_files ?? [];
        modelRunConfigs = r.run_configs ?? [];
        modelFilesError = '';
      } else {
        modelFilesError = r?.message || 'Could not list the model files folder';
      }
    } catch (error) {
      modelFilesError = `Error: ${error}`;
    } finally {
      modelFilesLoading = false;
    }
  }

  // Read the folder (and, in Add Provider, the status that carries its path) when a
  // form that picks a local model opens, so a user with no local alias yet sees it.
  let modelFilesLoadedForForm = false;
  $: wantsModelFiles = open && (
    (selectedTab === 'add' && (newProvider.type === 'llamacpp_server' || newProvider.type === 'strata'))
    || (editMode && !!editedConfig?.providers?.some((p) => p.type === 'llamacpp_server'))
  );
  $: if (wantsModelFiles && !modelFilesLoadedForForm) {
    modelFilesLoadedForForm = true;
    loadModelFiles();
    if (!engineStatus && !engineStatusLoading) loadEngineStatus();
  }
  $: if (!wantsModelFiles) modelFilesLoadedForForm = false;

  // A model chosen from the list fills the GGUF path; the one projector in its
  // folder, if exactly one, fills mmproj (see mmprojAfterChoosing).
  function chooseNewModelFile(path: string) {
    if (!path) return;
    newProvider.model = path;
    newProvider.mmproj = mmprojAfterChoosing(modelFiles, path, newProvider.mmproj);
    newProvider = newProvider;
  }

  function chooseEditedModelFile(i: number, path: string) {
    if (!editedConfig || !path) return;
    const provider = editedConfig.providers[i];
    provider.gguf_path = path;
    provider.mmproj = mmprojAfterChoosing(modelFiles, path, provider.mmproj);
    editedConfig = editedConfig;
  }

  // --- Add Provider, type strata: the run config, the install, the cache suggestion ---

  // list_strata_models: Strata's own model_table (families -> sizes). `on_this_pc` is
  // Strata's advice and gates nothing in this form.
  let strataFamilies: StrataModelFamily[] = [];
  let strataModelsError = '';
  let strataModelsLoading = false;

  async function loadStrataModels() {
    if (strataModelsLoading) return;
    strataModelsLoading = true;
    try {
      const r = await sendCommand('list_strata_models', {});
      if (r?.status === 'success') {
        strataFamilies = r.families ?? [];
        strataModelsError = '';
      } else {
        strataModelsError = r?.message || r?.error || 'Could not read the list of Strata models';
      }
    } catch (error) {
      strataModelsError = `Error: ${error}`;
    } finally {
      strataModelsLoading = false;
    }
  }

  let strataModelsLoadedForForm = false;
  $: wantsStrataModels = open && selectedTab === 'add' && newProvider.type === 'strata';
  $: if (wantsStrataModels && !strataModelsLoadedForForm) {
    strataModelsLoadedForForm = true;
    loadStrataModels();
  }
  $: if (!wantsStrataModels) strataModelsLoadedForForm = false;

  // The run configs of the model files folder, for the Add form's select.
  $: newRunConfigs = runConfigOptions(modelRunConfigs);

  // While the cache budget in the Add form holds a suggestion rather than a typed value:
  // the time it was made. The "suggested from free commit memory" mark shows while set.
  let newCacheSuggestedAt: Date | null = null;
  // The suggestion was held up to the floor of 1024: free commit may not fit the model.
  let newCacheMayNotFit = false;

  /** Prefill the empty cache budget (or replace an earlier suggestion, never a typed value)
   *  from the free commit memory read now. No size known or no reading: nothing. */
  async function offerCacheSuggestion(ramNeededGb: number | null | undefined) {
    if (ramNeededGb == null) return;
    const typedByHand = () => newProvider.conversation_cache_mib != null && !newCacheSuggestedAt;
    if (typedByHand()) return;
    await loadEngineStatus();
    if (typedByHand()) return;
    const free = freeCommitMibOf(engineStatus?.free_commit);
    const suggested = suggestedConversationCacheMib(free, ramNeededGb);
    if (suggested == null) return;
    newProvider.conversation_cache_mib = suggested;
    newCacheSuggestedAt = new Date();
    newCacheMayNotFit = cacheSuggestionMayNotFit(free, ramNeededGb);
    newProvider = newProvider;
  }

  function setNewCacheMib(raw: string) {
    const n = parseInt(raw);
    newProvider.conversation_cache_mib = raw === '' || isNaN(n) ? undefined : n;
    newCacheSuggestedAt = null;
    newCacheMayNotFit = false;
    newProvider = newProvider;
  }

  // While the resident budget in the Add form holds a suggestion rather than a typed value:
  // the time it was made. The reading behind it, or behind no suggestion, stays until it is typed over.
  let newResidentSuggestedAt: Date | null = null;
  let newResidentSuggestion: ResidentSuggestion | null = null;
  // The chosen run config's --resident-budget-gib: undefined until read, null when it names none.
  let newStrataBaseResident: unknown = undefined;

  /** Prefill the empty resident budget (or replace an earlier suggestion, never a typed value)
   *  when this size needs more RAM than is free now. A base config naming a budget keeps its own. */
  async function offerResidentSuggestion(path: string, size: StrataModelSize | null) {
    const typedByHand = () => newProvider.resident_budget_gib != null && !newResidentSuggestedAt;
    if (typedByHand()) return;
    await loadEngineStatus();
    if (typedByHand() || newProvider.strata_base_config !== path) return;
    const suggestion = newStrataBaseResident === null
      ? suggestedResidentBudget(engineStatus?.free_commit, size)
      : null;
    newResidentSuggestion = suggestion;
    newProvider.resident_budget_gib = suggestion?.gib ?? undefined;
    newResidentSuggestedAt = suggestion?.gib != null ? new Date() : null;
    newProvider = newProvider;
  }

  function setNewResidentGib(raw: string) {
    const n = parseFloat(raw);
    newProvider.resident_budget_gib = raw === '' || isNaN(n) ? undefined : n;
    newResidentSuggestedAt = null;
    newResidentSuggestion = null;
    newProvider = newProvider;
  }

  // A run config chosen from the select, typed, browsed for, or just installed fills the
  // new alias's strata_base_config; the size it is named for (or the one just asked for)
  // sizes the cache and resident budget suggestions.
  function chooseNewStrataConfig(path: string, fallbackSize?: StrataModelSize | null) {
    const value = path.trim();
    newProvider.strata_base_config = value || undefined;
    newProvider = newProvider;
    newStrataMaxContext = undefined;
    newStrataBaseResident = undefined;
    if (!value) return;
    const size = sizeForRunConfig(strataFamilies, value) ?? fallbackSize ?? null;
    fillModelNameFromRunConfig(value);
    const baseRead = readNewStrataWindow(value);
    baseRead.then(() => offerResidentSuggestion(value, size));
    offerCacheSuggestion(size?.ram_needed_gb ?? null);
  }

  // The Model name the new alias is served under defaults to the run config's model_name
  // (strata_inspect_base_config, as the Edit form reads it), so Add enables without typing.
  // It fills an empty field or one still holding an earlier fill of this kind, never a typed value.
  let newModelFilledFromConfig: string | null = null;

  async function fillModelNameFromRunConfig(path: string) {
    const mayFill = () => !newProvider.model || newProvider.model === newModelFilledFromConfig;
    if (!mayFill()) return;
    try {
      const r = await sendCommand('strata_inspect_base_config', { path, install_dir: '' });
      if (r?.status !== 'success' || !r.model_name) return;
      if (newProvider.strata_base_config !== path || !mayFill()) return;   // moved on while reading
      newProvider.model = r.model_name;
      newModelFilledFromConfig = r.model_name;
      newProvider = newProvider;
    } catch (error) {
      console.error('[ProvidersEditor] reading the run config failed:', error);
    }
  }

  // The chosen run config's --max-context for the note under Context Window: undefined
  // until read, null when it names none.
  let newStrataMaxContext: unknown = undefined;

  async function readNewStrataWindow(path: string) {
    try {
      const r = await sendCommand('strata_inspect_base_config', { path, install_dir: '' });
      if (r?.status !== 'success' || newProvider.strata_base_config !== path) return;
      newStrataMaxContext = r.values?.max_context ?? null;
      newStrataBaseResident = r.values?.resident_budget_gib ?? null;
    } catch (error) {
      console.error('[ProvidersEditor] reading the run config failed:', error);
    }
  }

  async function pickNewStrataConfig() {
    if (!canBrowse) return;
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const current = newProvider.strata_base_config || '';
      const picked = await openDialog({
        multiple: false,
        directory: false,
        defaultPath: current ? current.replace(/[\\/][^\\/]*$/, '') : (engineStatus?.model_files_dir || undefined),
        title: 'Select a Strata run config (strata-<model>.json)',
        filters: [{ name: 'json', extensions: ['json'] }, { name: 'All files', extensions: ['*'] }],
      });
      if (typeof picked !== 'string' || !picked) return;
      chooseNewStrataConfig(picked);
    } catch (err) {
      console.error('[ProvidersEditor] strata run config dialog failed:', err);
    }
  }

  let strataInstallBusy = false;
  let strataInstallError = '';
  let strataInstallNote = '';
  // The size last asked for, for a run config that names no listed size.
  let strataInstallSize: StrataModelSize | null = null;

  /** Ask for a Strata model: the backend raises the consent dialog and the install starts
   *  at the owner's yes. `ggufDir` takes the owner's own catalog files in place. */
  async function installNewStrataModel(family: StrataModelFamily, size: StrataModelSize, ggufDir?: string) {
    strataInstallBusy = true;
    strataInstallError = '';
    strataInstallNote = '';
    strataInstallSize = size;
    try {
      const params: Record<string, unknown> = { family: family.family, model: size.model, images: size.images ?? true };
      if (ggufDir) params.gguf_dir = ggufDir;
      const r = await sendCommand('install_strata_model', params);
      if (r?.status !== 'success') {
        strataInstallError = r?.message || r?.error || 'Could not start the install';
      } else if (r.run_config) {
        strataInstallNote = r.message || 'Already installed.';
        await useInstalledStrataConfig(r.run_config);
      } else {
        strataInstallNote = r.asked
          ? 'Waiting for your answer in the download dialog.'
          : 'Nothing was started: no download dialog was raised.';
        offerCacheSuggestion(size.ram_needed_gb);
      }
    } catch (error) {
      strataInstallError = `Error: ${error}`;
    } finally {
      strataInstallBusy = false;
    }
  }

  async function installNewStrataModelFromMyFiles(family: StrataModelFamily, size: StrataModelSize) {
    if (!canBrowse) return;
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({
        multiple: false,
        directory: true,
        defaultPath: engineStatus?.model_files_dir || undefined,
        title: `Select the folder holding the files of ${family.title || family.family} ${size.model}`,
      });
      if (typeof picked !== 'string' || !picked) return;   // cancelled
      await installNewStrataModel(family, size, picked);
    } catch (err) {
      strataInstallError = `Error: ${err}`;
    }
  }

  // An install ended (model_download_completed for 'strata-model', carrying run_config)
  // while this form is open for strata: read the folder again and take the new run config.
  async function useInstalledStrataConfig(runConfig: string) {
    await loadModelFiles();
    chooseNewStrataConfig(runConfig, strataInstallSize);
    loadStrataModels();   // refreshes the "installed" marks
  }

  async function pickModelFilesDir() {
    if (!canBrowse) return;
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({
        multiple: false,
        directory: true,
        defaultPath: engineStatus?.model_files_dir || undefined,
        title: 'Select the model files folder',
      });
      if (typeof picked !== 'string' || !picked) return;   // cancelled
      await setModelFilesDir(picked);
    } catch (err) {
      console.error('[ProvidersEditor] model files folder dialog failed:', err);
    }
  }

  // Both local engines share one card, so the status loads for either type.
  $: hasLocalEngine = !!config?.providers?.some((p) => p.type === 'strata' || p.type === 'llamacpp_server');
  let engineStatusLoadedForOpen = false;
  $: if (open && hasLocalEngine && !engineStatusLoadedForOpen) {
    engineStatusLoadedForOpen = true;
    loadEngineStatus();
  }
  $: if (!open) engineStatusLoadedForOpen = false;

  // The status is an argument, not read from the closure: this component is in
  // legacy mode, where a template call is untracked and re-runs only when its
  // arguments change — the row stayed at its first, empty read while the card
  // holder beside it updated.
  function strataRow(status: typeof engineStatus, alias: string): any | null {
    return status?.strata?.find((r) => r.alias === alias) ?? null;
  }

  async function engineAction(command: 'stop_local_engine' | 'strata_reset_failure', alias: string) {
    engineActionBusy = `${command}:${alias}`;
    try {
      const r = await sendCommand(command, { alias });
      if (r?.status !== 'success') engineStatusError = r?.message || `${command} failed`;
    } catch (error) {
      engineStatusError = `Error: ${error}`;
    } finally {
      engineActionBusy = '';
      await loadEngineStatus();
    }
  }

  // Save-time draft confirmation (Mike, 2026-09-28: Save used to drop a
  // filled-but-not-added new-provider draft silently)
  let showDraftConfirm: boolean = false;
  let draftConfirmReason: string = '';

  // Model info query state
  let showModelInfo: boolean = false;
  let modelInfoData: any = null;
  let modelInfoLoading: boolean = false;
  let modelInfoError: string = '';
  let queriedProviderAlias: string = '';

  // Remote peer providers state (for dropdown population)
  // Uses the shared peerProviders store from coreService for proper reactivity
  let remotePeerLoading: string = '';  // peer_id being fetched
  let remotePeerError: string = '';

  // The models a NeuralDeep key can use (query_provider_models), per form:
  // 'new' for the Add form, 'edit-<i>' for a provider being edited. The key is
  // resolved by the backend and never comes back here.
  type ModelList = { loading: boolean; error: string; models: ProviderModel[] | null };
  const KEY_IN_ENV_FIELD_HINT = 'This looks like a key, not a variable name — use the API Key field';
  let modelLists: Record<string, ModelList> = {};
  const autoLoadedModelLists = new Set<string>();

  async function loadProviderModels(listKey: string, p: Provider, savedAlias?: string) {
    // A key in the variable-name field is never sent as a name (see apiKeyEnv.ts).
    if (looksLikeKey(p.api_key_env) && !p.api_key) {
      modelLists[listKey] = { loading: false, error: KEY_IN_ENV_FIELD_HINT, models: null };
      return;
    }
    modelLists[listKey] = { loading: true, error: '', models: modelLists[listKey]?.models ?? null };
    try {
      const result = await sendCommand('query_provider_models', {
        provider_type: p.type,
        provider_alias: savedAlias || undefined,
        base_url: p.base_url || undefined,
        api_key_env: envNameOrUndefined(p.api_key_env),
        api_key: p.api_key || undefined,
      });
      if (result && result.status === 'success') {
        modelLists[listKey] = { loading: false, error: '', models: result.models ?? [] };
      } else {
        modelLists[listKey] = { loading: false, error: result?.message || 'Could not load the model list', models: null };
      }
    } catch (error) {
      modelLists[listKey] = { loading: false, error: `Error: ${error}`, models: null };
    }
  }

  // Auto-load once when a form shows a NeuralDeep provider; Load models re-reads.
  $: if (open && selectedTab === 'add') {
    if (newProvider.type === 'neuraldeep' && !autoLoadedModelLists.has('new')) {
      autoLoadedModelLists.add('new');
      loadProviderModels('new', { ...newProvider, base_url: 'https://api.neuraldeep.ru/v1' });
    } else if (newProvider.type !== 'neuraldeep') {
      autoLoadedModelLists.delete('new');
    }
  }
  $: if (open && editMode && editedConfig) {
    editedConfig.providers.forEach((p, i) => {
      const listKey = `edit-${i}`;
      if (p.type === 'neuraldeep' && !autoLoadedModelLists.has(listKey)) {
        autoLoadedModelLists.add(listKey);
        loadProviderModels(listKey, p, originalAliases.get(i));
      }
    });
  }
  $: if (!editMode) {
    for (const k of [...autoLoadedModelLists]) if (k.startsWith('edit-')) autoLoadedModelLists.delete(k);
  }

  // Context window presets
  const CONTEXT_WINDOW_PRESETS = [
    { label: '2K tokens', value: 2048 },
    { label: '4K tokens', value: 4096 },
    { label: '8K tokens', value: 8192 },
    { label: '16K tokens', value: 16384 },
    { label: '32K tokens', value: 32768 },
    { label: '64K tokens', value: 65536 },
    { label: '128K tokens', value: 131072 },
    { label: '256K tokens', value: 262144 },
    { label: '512K tokens', value: 524288 },
    { label: '1M tokens', value: 1000000 },
  ];

  // Temperature presets for model creativity
  const TEMPERATURE_PRESETS = [
    { label: 'Precise (0.2)', value: 0.2, description: 'Deterministic, factual' },
    { label: 'Balanced (0.5)', value: 0.5, description: 'Consistent, focused' },
    { label: 'Default (0.7)', value: 0.7, description: 'Balanced creativity' },
    { label: 'Creative (1.0)', value: 1.0, description: 'More varied output' },
    { label: 'Random (1.5)', value: 1.5, description: 'High variation' },
  ];

  // Mirrors OLLAMA_SAMPLING_PARAMS in ollama_provider.py — unset field = key
  // absent from providers.json = Ollama modelfile default applies.
  const OLLAMA_SAMPLING_PARAMS = [
    { key: 'min_p', step: 0.01, min: 0, max: 1, isInt: false, hint: '0.0–1.0' },
    { key: 'presence_penalty', step: 0.1, min: -2, max: 2, isInt: false, hint: '-2.0–2.0' },
    { key: 'repeat_penalty', step: 0.05, min: 0, max: 2, isInt: false, hint: '0.0–2.0' },
    { key: 'top_k', step: 1, min: 0, max: 200, isInt: true, hint: 'integer' },
    { key: 'top_p', step: 0.05, min: 0, max: 1, isInt: false, hint: '0.0–1.0' },
    { key: 'num_predict', step: 1, min: -2, max: 1000000, isInt: true, hint: 'max tokens' },
  ];

  // The llamacpp_server sampling subset the model card actually prescribes
  // (thinking mode: temperature 1.0, top_p 0.95, top_k 20); temperature has
  // its own generic field above, so these two are the remainder.
  const LLAMA_SAMPLING_PARAMS = [
    { key: 'top_p', step: 0.05, min: 0, max: 1, isInt: false, hint: '0.0–1.0' },
    { key: 'top_k', step: 1, min: 0, max: 200, isInt: true, hint: 'integer' },
  ];

  // Every sampling parameter, each once. The two lists above overlap on `top_k`
  // and `top_p` — they are the same knobs offered to two provider types — so a
  // read-only card that concatenated them printed those two twice.
  const ALL_SAMPLING_PARAMS = [
    ...OLLAMA_SAMPLING_PARAMS,
    ...LLAMA_SAMPLING_PARAMS.filter(
      (p) => !OLLAMA_SAMPLING_PARAMS.some((o) => o.key === p.key)
    ),
  ];

  // Unset temperature means different things per provider type: ollama omits
  // the key (modelfile default applies), deepseek/zai/llama-server fall back to
  // 1.0, the rest send self.temperature = 0.7. Z.AI joined that first group when
  // it moved to the OpenAI-shaped platform API — same 1.0-while-thinking rule the
  // coding endpoint had.
  function temperatureDefaultLabel(type: ProviderType): string {
    if (type === 'ollama' || type === 'neuraldeep') return 'Model default (not sent)';
    if (type === 'deepseek' || type === 'zai' || type === 'llamacpp_server' || type === 'strata') return 'Provider default (1.0)';
    return 'Default (0.7)';
  }

  // DeepSeek accepts the number and ignores it while thinking is on: measured
  // 2026-08-15 -- with thinking off, temperature 0.0 returned the same answer
  // five times out of five; with thinking on it returned four different ones.
  // The backend stops sending it there, so the field must stop looking like a
  // control the operator can use without turning thinking off first.
  function temperatureIsInert(p: { type: ProviderType; thinking?: { enabled?: boolean } }): boolean {
    return p.type === 'deepseek' && p.thinking?.enabled !== false;
  }

  function tempSelectValue(cfg: typeof editedConfig, i: number): string | number {
    const t = cfg?.providers[i]?.temperature;
    if (t != null && !TEMPERATURE_PRESETS.some(p => p.value === t)) return 'custom';
    return t ?? '';
  }

  // Three states, and a checkbox can only hold two. Leaving it out is the
  // third: the daemon reports whether the model can think and that decides.
  // Saying no explicitly is what a checkbox cannot express, and it is the
  // case that matters — a model that spends its whole budget reasoning
  // answers with nothing at all.
  function thinkSelectValue(cfg: typeof editedConfig, i: number): string {
    const t = cfg?.providers[i]?.think;
    return t === undefined ? '' : t ? 'on' : 'off';
  }

  function getSamplingParam(cfg: typeof editedConfig, i: number, key: string): number | '' {
    const v = (cfg?.providers[i] as any)?.[key];
    return v ?? '';
  }

  function setSamplingParam(i: number, key: string, raw: string, isInt: boolean) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i] as any;
    if (raw === '') {
      p[key] = undefined;
    } else {
      const n = isInt ? parseInt(raw) : parseFloat(raw);
      p[key] = isNaN(n) ? undefined : n;
    }
    editedConfig = editedConfig;
  }

  // New provider form
  let newProvider: Provider = {
    alias: '',
    type: 'ollama',
    model: '',
    peer_id: '',  // For dpc_agent remote inference
    think: false, // Reasoning is opt-in on a new provider — see the form's help text
  };

  // Whether the alias field was typed by hand — while false, it is kept in
  // sync with suggestProviderAlias(); clearing it resumes the suggestion.
  let aliasTouched = false;

  $: existingProviderAliases = editedConfig?.providers.map((p) => p.alias) ?? [];

  // Before the validation below: a reactive statement does not re-run for an
  // assignment made by a later one in the same tick, so a model picked from a
  // list (one change, no further keystroke) left the check on the empty alias.
  $: if (!aliasTouched) {
    const suggested = suggestProviderAlias(
      newProvider.model, newProvider.type, existingProviderAliases,
      newProvider.type === 'remote_peer' ? peerDisplayName($nodeStatus?.peer_info, newProvider.peer_id) : undefined,
    );
    if (newProvider.alias !== suggested) newProvider.alias = suggested;
  }
  $: addProviderValidation = validateProviderDraftForAdd(newProvider, existingProviderAliases);

  function onAliasInput() {
    aliasTouched = newProvider.alias.trim() !== '';
  }

  let effortWords: Record<string, { words: string[] | null; default: string | null; error?: string }> = {};

  const FLEET_EFFORTS = ['low', 'medium', 'high', 'max'];

  /** The words this alias may be given: the model's own when they were read
   *  from it, the fleet scale otherwise. A stored value the model does not
   *  know stays on the list so opening the form cannot silently clear it. */
  function effortOptions(allWords: typeof effortWords, alias: string, current?: string) {
    const known = allWords[alias]?.words;
    const base = known ?? FLEET_EFFORTS;
    const words = current && current !== 'off' && !base.includes(current)
      ? [...base, current]
      : base;
    return words.map((w) => ({
      value: w,
      label:
        w.charAt(0).toUpperCase() + w.slice(1) +
        (known && w === allWords[alias]?.default ? ' — default for this model' : '') +
        (known && !known.includes(w) ? ' — not in this model' : ''),
    }));
  }

  // The words a Strata alias's chat template takes, as the backend read them from
  // that template (`effort_words[alias]`, with `error` when it could not). No list
  // is kept here: one written for an earlier model offered `medium` to a model that
  // refuses it (Mike's call, DPC Project team chat 292).

  /** The model's own words, `off` aside; a stored value outside them stays on the list
   *  so opening the form cannot silently clear it. Empty when the words were not read. */
  function strataEffortOptions(allWords: typeof effortWords, alias: string, current?: string) {
    const read = Array.isArray(allWords[alias]?.words);
    const known = (allWords[alias]?.words ?? []).filter((w) => w !== 'off');
    const fallback = allWords[alias]?.default;
    const words = current && current !== 'off' && !known.includes(current)
      ? [...known, current]
      : known;
    return words.map((w) => ({
      value: w,
      label: w + (w === fallback ? ' — default for this model' : '')
        + (known.includes(w) ? ''
          // Unread words judge nothing: the save does not check a word then either.
          : !read ? ' — not checked, the template was not read'
          : (w === 'high' || w === 'max') && known.includes('xhigh') ? ' — sent to the engine as xhigh'
          : ' — not a word of this model, refused on save'),
    }));
  }

  // Load config when modal opens
  $: if (open && !config) {
    loadConfig();
  }

  async function refreshEffortWords() {
    try {
      const result = await sendCommand('get_providers_config', {});
      if (result.status === 'success') effortWords = result.effort_words || {};
    } catch (error) {
      console.error('Error reloading effort words:', error);
    }
  }

  async function loadConfig() {
    try {
      const result = await sendCommand('get_providers_config', {});
      if (result.status === 'success') {
        config = result.config;
        // What each model's own chat template accepts, read from the file.
        // Absent for an alias whose template names no words.
        effortWords = result.effort_words || {};
      } else {
        console.error('Failed to load providers config:', result.message);
      }
    } catch (error) {
      console.error('Error loading providers config:', error);
    }
  }

  // Cancel editing
  function cancelEditing() {
    editMode = false;
    editedConfig = null;
    pendingRenames = {};
    selectedTab = 'list';
    saveMessage = '';
    saveMessageType = '';
    resetNewProviderForm();
  }

  // Save changes — gated on the new-provider draft first (see showDraftConfirm)
  async function saveChanges() {
    if (!editedConfig) return;

    if (isProviderDraftFilled(newProvider)) {
      draftConfirmReason = '';
      showDraftConfirm = true;
      return;
    }

    await doSave();
  }

  /** "Add '<alias>' and save" — reuses addNewProvider()'s own logic, then saves. */
  async function confirmAddDraftAndSave() {
    if (!editedConfig) return;
    const existingAliases = editedConfig.providers.map((p) => p.alias);
    const validation = validateProviderDraftForAdd(newProvider, existingAliases);
    if (!validation.valid) {
      draftConfirmReason = validation.reason ?? 'The new provider cannot be added as filled in.';
      return;
    }
    showDraftConfirm = false;
    draftConfirmReason = '';
    addNewProvider();
    await doSave();
  }

  /** "Discard the draft and save" */
  async function confirmDiscardDraftAndSave() {
    showDraftConfirm = false;
    draftConfirmReason = '';
    resetNewProviderForm();
    await doSave();
  }

  function cancelDraftConfirm() {
    showDraftConfirm = false;
    draftConfirmReason = '';
  }

  async function doSave() {
    if (!editedConfig) return;

    const keyInEnvField = editedConfig.providers.find((p) => looksLikeKey(p.api_key_env));
    if (keyInEnvField) {
      saveMessage = `${keyInEnvField.alias}: ${KEY_IN_ENV_FIELD_HINT}`;
      saveMessageType = 'error';
      return;
    }

    isSaving = true;
    saveMessage = '';
    saveMessageType = '';

    // An emptied number input binds to null; absent is what "unset" means to the backend.
    for (const p of editedConfig.providers) {
      if (p.temperature === null) delete p.temperature;
      if (p.context_window === null) delete p.context_window;
      if (p.max_tokens === null) delete p.max_tokens;
      // A Strata alias saved before the pin carries the hand-raised tested version; the backend
      // ignores both keys, so the save drops them rather than keep a number nothing reads.
      if (p.type === 'strata') {
        delete (p as Record<string, unknown>).tested_version;
        delete (p as Record<string, unknown>).tested_version_date;
      }
    }

    try {
      const result = await sendCommand('save_providers_config', {
        config_dict: editedConfig,
        alias_renames: pendingRenames
      });

      if (result.status === 'success') {
        saveMessage = result.message;
        if (result.warnings && result.warnings.length > 0) {
          saveMessage += '\nStill naming a provider that no longer exists:\n' + result.warnings.join('\n');
          saveMessageType = 'error';
        } else {
          saveMessageType = 'success';
        }

        // Update the displayed config
        config = JSON.parse(JSON.stringify(editedConfig));
        // A saved alias may name another template now (a new alias, a fixed install
        // path): its effort words are read again, not kept from when the window opened.
        void refreshEffortWords();

        // Exit edit mode
        editMode = false;
        editedConfig = null;
        pendingRenames = {};
        selectedTab = 'list';

        // Clear success message after short delay — a warning stays until it is read
        if (saveMessageType === 'success') {
          setTimeout(() => {
            saveMessage = '';
            saveMessageType = '';
          }, 2000);
        }
      } else {
        saveMessage = result.message;
        if (result.errors && result.errors.length > 0) {
          saveMessage += ':\n' + result.errors.join('\n');
        }
        saveMessageType = 'error';
      }
    } catch (error) {
      console.error('Error saving providers config:', error);
      saveMessage = `Error: ${error}`;
      saveMessageType = 'error';
    } finally {
      isSaving = false;
    }
  }

  async function close() {
    if (editMode) {
      const confirmed = await confirmAsync('You have unsaved changes. Discard them and close?', { kind: 'warning' });
      if (!confirmed) return;
    }
    editMode = false;
    editedConfig = null;
    pendingRenames = {};
    config = null;
    selectedTab = 'list';
    resetNewProviderForm();
    dispatch('close');
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      if (editMode) {
        cancelEditing();
      } else {
        close();
      }
    }
  }

  // Get the config to display (edited or original)
  $: displayConfig = editedConfig || config;

  // --- Account balances (pay-per-use / subscription vendor providers) ---
  // 2026-09-28: was a single card for one hard-picked alias with a literal
  // '$' and USD-only thresholds; now one row per account (DeepSeek,
  // NeuralDeep, ... — whichever wallets/keys are configured), each showing
  // its own currency, quota line, blocked-model line, and any provider-side
  // error in place of a bare "insufficient".
  let balanceLoading = false;

  $: payPerUseAliases = (displayConfig?.providers ?? [])
    .filter((p) => p.type === 'deepseek' || p.type === 'neuraldeep')
    .map((p) => p.alias);
  $: hasPayPerUseProvider = payPerUseAliases.length > 0;

  async function refreshBalances() {
    balanceLoading = true;
    try {
      await getProviderBalances();
    } finally {
      balanceLoading = false;
    }
  }

  function aliasModel(cfg: typeof displayConfig, alias: string): string | undefined {
    return (cfg?.providers ?? []).find((p) => p.alias === alias)?.model;
  }

  // Rows to render: the accounts store when it has something (populated by
  // the same background poll the Sidebar reads), else this editor's own
  // aliases with nothing checked yet — so opening the tab before the first
  // poll still shows every configured account, just unchecked.
  $: accountRows = $providerAccounts.length > 0
    ? $providerAccounts
    : payPerUseAliases.map((alias): AccountRow => ({
        account: alias, label: alias, aliases: [alias], result: { status: 'unsupported' },
      }));

  function rowQuotaLine(row: AccountRow): string {
    return row.result?.status === 'success' ? formatQuotaLine(row.result.balance) : '';
  }
  function rowQuotaLineTitle(row: AccountRow): string {
    return row.result?.status === 'success' ? formatQuotaLineTitle(row.result.balance) : '';
  }
  function rowQuotaWarn(row: AccountRow): boolean {
    return row.result?.status === 'success' ? quotaHasWarning(row.result.balance) : false;
  }
  function rowBlockedModelLine(row: AccountRow, cfg: typeof displayConfig): string {
    if (row.result?.status !== 'success') return '';
    // A multi-alias account (e.g. one NeuralDeep key serving several
    // aliases) is checked against each alias's own configured model in turn;
    // the first that matches is shown.
    for (const alias of row.aliases) {
      const line = blockedModelLine(row.result.balance?.quota, aliasModel(cfg, alias));
      if (line) return line;
    }
    return '';
  }
  function rowErrorText(row: AccountRow): string {
    return balanceErrorText(row.result);
  }
  function rowUnsupported(row: AccountRow): boolean {
    return row.result?.status === 'unsupported';
  }
  function rowLevel(row: AccountRow): 'ok' | 'low' | 'critical' | 'neutral' {
    return accountLevel(row.result?.balance);
  }
  function rowCurrency(row: AccountRow): string {
    return row.result?.balance?.balance_infos?.[0]?.currency || '';
  }
  function rowTotal(row: AccountRow): string | null {
    const total = row.result?.balance?.balance_infos?.[0]?.total_balance;
    return total !== undefined ? total : null;
  }
  function rowLabel(row: AccountRow): string {
    return row.label || providerTypeLabel(row.provider_type);
  }

  // Delete provider
  async function deleteProvider(index: number) {
    if (!editedConfig) return;
    const provider = editedConfig.providers[index];
    // Name the agents that use the alias: the list as it is now, the store's copy when it cannot be had.
    let agents: any[] = get(agentsList) as any[];
    try {
      const fresh = await sendCommand('list_agents', {});
      if (fresh?.status === 'success' && Array.isArray(fresh.agents)) agents = fresh.agents;
    } catch (e) {
      // The store's copy stands.
    }
    const confirmed = await confirmAsync(deleteProviderPrompt(provider.alias, agents), { kind: 'warning' });
    if (confirmed) {
      editedConfig.providers.splice(index, 1);
      expanded = {}; // indexes moved; the cards fall back to what is remembered by alias
      storedExpanded.delete(provider.alias);
      writeStoredExpanded();
      // If deleted provider was default, reset default
      if (editedConfig.default_provider === provider.alias) {
        editedConfig.default_provider = editedConfig.providers[0]?.alias || '';
      }
      // If deleted provider was vision default, reset vision default
      if (editedConfig.vision_provider === provider.alias) {
        editedConfig.vision_provider = editedConfig.providers[0]?.alias || '';
      }
      // v0.13.0+: If deleted provider was voice default, reset voice default
      if (editedConfig.voice_provider === provider.alias) {
        editedConfig.voice_provider = editedConfig.providers[0]?.alias || '';
      }
      // v0.18.0+: If deleted provider was agent default, reset agent default
      if (editedConfig.agent_provider === provider.alias) {
        editedConfig.agent_provider = editedConfig.providers[0]?.alias || '';
      }
      // Knowledge extraction clears rather than moving to another provider:
      // unset means «use the model that answered in the conversation», which is
      // a safe answer, and the first provider in the list may be a paid API.
      if (editedConfig.knowledge_provider === provider.alias) {
        editedConfig.knowledge_provider = '';
      }
      editedConfig = editedConfig; // Trigger reactivity
    }
  }

  // No <select bind:value> inside the providers {#each}: Svelte 5.56 legacy mode
  // (not 5.43) adds every name the loop references, the row index i among them,
  // to the invalidation of each editedConfig mutation in this script, where i
  // does not exist (ReferenceError on "Set as Vision Default"). Selects there use
  // value= + on:change through this helper; providersEditorCompiles.test.ts guards it.
  function setProviderField(i: number, key: string, value: string) {
    if (!editedConfig) return;
    (editedConfig.providers[i] as any)[key] = value;
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Set default provider
  function setDefault(alias: string) {
    if (!editedConfig) return;
    editedConfig.default_provider = alias;
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Set vision default provider
  function setVisionDefault(alias: string) {
    if (!editedConfig) return;
    editedConfig.vision_provider = alias;
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Set voice default provider (v0.13.0+)
  function setVoiceDefault(alias: string) {
    if (!editedConfig) return;
    editedConfig.voice_provider = alias;
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Set agent default provider (v0.18.0+)
  function setAgentDefault(alias: string) {
    if (!editedConfig) return;
    editedConfig.agent_provider = alias;
    editedConfig = editedConfig; // Trigger reactivity
  }

  // The provider that extracts knowledge. Clicking the active one clears it,
  // because «not set» is a real choice here: it means the model that answered
  // in the conversation does the extracting.
  function setKnowledgeDefault(alias: string) {
    if (!editedConfig) return;
    editedConfig.knowledge_provider = editedConfig.knowledge_provider === alias ? '' : alias;
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Track original aliases to detect changes on blur
  let originalAliases = new Map<number, string>();

  // Renames to carry into everything else that names the alias — agent configs,
  // the registry, the firewall's serving alias, the voice priority list.
  let pendingRenames: Record<string, string> = {};

  // Handle alias change with auto-update of defaults (triggered on blur)
  function handleAliasBlur(index: number) {
    if (!editedConfig) return;
    const newAlias = editedConfig.providers[index].alias;
    const oldAlias = originalAliases.get(index);

    // Only update if alias actually changed
    if (!oldAlias || newAlias === oldAlias) {
      originalAliases.set(index, newAlias);
      return;
    }

    pendingRenames = trackRename(pendingRenames, oldAlias, newAlias);

    // Auto-update default_provider if this was the default
    if (editedConfig.default_provider === oldAlias) {
      editedConfig.default_provider = newAlias;
    }

    // Auto-update vision_provider if this was the vision default
    if (editedConfig.vision_provider === oldAlias) {
      editedConfig.vision_provider = newAlias;
    }

    // v0.13.0+: Auto-update voice_provider if this was the voice default
    if (editedConfig.voice_provider === oldAlias) {
      editedConfig.voice_provider = newAlias;
    }

    // v0.18.0+: Auto-update agent_provider if this was the agent default
    if (editedConfig.agent_provider === oldAlias) {
      editedConfig.agent_provider = newAlias;
    }

    // The extraction provider follows a rename like every other role.
    if (editedConfig.knowledge_provider === oldAlias) {
      editedConfig.knowledge_provider = newAlias;
    }

    // Update the tracked alias
    originalAliases.set(index, newAlias);
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Initialize original aliases when entering edit mode
  function startEditing() {
    if (!config) return;
    editMode = true;
    editedConfig = JSON.parse(JSON.stringify(config));
    if (!editedConfig) return; // Guard against null
    // Track original aliases
    pendingRenames = {};
    originalAliases.clear();
    editedConfig.providers.forEach((p, i) => {
      originalAliases.set(i, p.alias);
    });
  }

  // API key source switching
  function switchToEnv(index: number) {
    if (!editedConfig) return;
    const provider = editedConfig.providers[index];
    delete provider.api_key;
    provider.api_key_env = provider.api_key_env || '';
    editedConfig = editedConfig; // Trigger reactivity
  }

  function switchToPlaintext(index: number) {
    if (!editedConfig) return;
    const provider = editedConfig.providers[index];
    delete provider.api_key_env;
    provider.api_key = provider.api_key || '';
    editedConfig = editedConfig; // Trigger reactivity
  }

  // Reset new provider form
  function resetNewProviderForm() {
    newProvider = {
      alias: '',
      type: 'ollama',
      model: '',
      peer_id: '',  // For dpc_agent remote inference
      think: false, // Reasoning is opt-in on a new provider — see the form's help text
    };
    aliasTouched = false;
    newCacheSuggestedAt = null;
    newCacheMayNotFit = false;
    newResidentSuggestedAt = null;
    newResidentSuggestion = null;
    newStrataBaseResident = undefined;
    newModelFilledFromConfig = null;
    newStrataMaxContext = undefined;
    strataInstallError = '';
    strataInstallNote = '';
    strataInstallSize = null;
  }

  // An install of a Strata model ends (model_download_completed with run_config): when this
  // Add form is open for strata, take the run config it wrote. The store is read through
  // a subscription, not `$modelDownloadCompleted`: the download panel clears it right after
  // it handles the event, and a subscriber is told at the set, before the clear.
  const stopWatchingStrataInstall = modelDownloadCompleted.subscribe((done) => {
    if (!done || done.model_name !== STRATA_MODEL_DOWNLOAD || !done.run_config) return;
    if (!(open && selectedTab === 'add' && newProvider.type === 'strata')) return;
    useInstalledStrataConfig(done.run_config);
  });
  onDestroy(stopWatchingStrataInstall);

  // Add new provider
  function addNewProvider() {
    if (!editedConfig) return;

    // Add type-specific defaults
    const provider: Provider = {
      alias: newProvider.alias,
      type: newProvider.type,
      model: newProvider.model,
    };

    if (newProvider.type === 'ollama') {
      provider.host = 'http://127.0.0.1:11434';
      // Only when the form says so: leaving the key out means the model decides,
      // and that is a third state rather than a synonym for off.
      if (newProvider.think !== undefined) provider.think = newProvider.think;
    } else if (newProvider.type === 'openai_compatible') {
      provider.base_url = 'https://api.openai.com/v1';
      provider.api_key_env = 'OPENAI_API_KEY';
    } else if (newProvider.type === 'anthropic') {
      provider.api_key_env = 'ANTHROPIC_API_KEY';
    } else if (newProvider.type === 'zai') {
      // The prepaid platform API. This used to fill in api/anthropic, which is a
      // GLM Coding Plan endpoint: the subscription may only be used from the
      // vendor's published list of tools, which does not include this one, and
      // the backend now refuses to construct a provider pointed at it.
      provider.api_key_env = 'ZAI_API_KEY';
      provider.model = newProvider.model || 'glm-4.7';
      provider.base_url = 'https://api.z.ai/api/paas/v4';
      provider.context_window = 200000;
    } else if (newProvider.type === 'deepseek') {
      provider.api_key_env = 'DEEPSEEK_API_KEY';
      provider.model = newProvider.model || 'deepseek-v4-flash';
      provider.base_url = 'https://api.deepseek.com';
      provider.context_window = 1000000;
    } else if (newProvider.type === 'neuraldeep') {
      provider.api_key_env = 'NEURALDEEP_API_KEY';
      provider.model = newProvider.model || 'qwen3.8-27b';
      provider.base_url = 'https://api.neuraldeep.ru/v1';
      provider.context_window = 262144;
    } else if (newProvider.type === 'llamacpp_server') {
      // The form's single Model field carries the GGUF path — that is the one
      // thing this type cannot default. Everything else has a measured default
      // in the supervisor (n_ctx 262144, -ngl 999, MTP draft 3, --jinja).
      provider.gguf_path = newProvider.model || '';
      if (newProvider.mmproj) provider.mmproj = newProvider.mmproj;
      provider.context_window = 262144;
      // The card's thinking-mode sampling, prefilled so the alias is honest
      // from birth; the backend logs an advisory when these are missing.
      provider.temperature = 1.0;
      provider.top_p = 0.95;
      provider.top_k = 20;
    } else if (newProvider.type === 'strata') {
      // Nothing to default: the base config is the one chosen or installed in this
      // form (or later in Edit), and the cache budget is a measurement or the form's
      // marked suggestion, never a default (ADR-044 point 7). Save refuses the alias
      // until both are set; an empty install dir is DPC's own install.
      if (newProvider.strata_base_config) provider.strata_base_config = newProvider.strata_base_config;
      if (newProvider.conversation_cache_mib != null) provider.conversation_cache_mib = newProvider.conversation_cache_mib;
      if (newProvider.resident_budget_gib != null) provider.resident_budget_gib = newProvider.resident_budget_gib;
    } else if (newProvider.type === 'local_whisper') {
      provider.device = 'auto';
      provider.compile_model = true;
      provider.use_flash_attention = false;
      provider.chunk_length_s = 30;
      provider.batch_size = 16;
      provider.language = 'auto';
      provider.task = 'transcribe';
      provider.lazy_loading = true;
    } else if (newProvider.type === 'dpc_agent') {
      // dpc_agent doesn't require model - it uses the default AI provider
      // Optionally can have peer_id for remote inference
      delete provider.model;
    } else if (newProvider.type === 'gemini') {
      provider.api_key_env = 'GEMINI_API_KEY';
      provider.context_window = 1000000;
    } else if (newProvider.type === 'gigachat') {
      provider.api_key_env = 'GIGACHAT_CREDENTIALS';
      provider.scope = 'GIGACHAT_API_PERS';
      provider.verify_ssl = true;
      provider.context_window = 128000;
    } else if (newProvider.type === 'remote_peer') {
      // Both come from the two pickers: peer_id from the connected peers, `provider`
      // and `model` from the row the peer offered. No timeout: the provider's own
      // default (1200 s) is the host's budget plus overhead.
      provider.peer_id = newProvider.peer_id ?? '';
      provider.provider = newProvider.provider || undefined;
      if (newProvider.model) provider.model = newProvider.model;
      else delete provider.model;
    }

    // Carry over user-entered optional settings (override type defaults where set)
    const envName = envNameOrUndefined(newProvider.api_key_env);
    if (envName) provider.api_key_env = envName;
    // The same plaintext alternative the edit form offers for these types.
    if (newProvider.api_key && ['zai', 'deepseek', 'neuraldeep'].includes(newProvider.type)) {
      provider.api_key = newProvider.api_key;
    }
    if (newProvider.context_window !== undefined) provider.context_window = newProvider.context_window;
    if (newProvider.temperature !== undefined) provider.temperature = newProvider.temperature;
    if (newProvider.max_tokens !== undefined) provider.max_tokens = newProvider.max_tokens;
    if (newProvider.top_p !== undefined) provider.top_p = newProvider.top_p;
    if (newProvider.thinking !== undefined) provider.thinking = newProvider.thinking;

    editedConfig.providers.push(provider);
    editedConfig = editedConfig; // Trigger reactivity
    setExpanded(editedConfig.providers.length - 1, provider.alias, true); // a new card opens

    // Reset form and switch to list tab
    resetNewProviderForm();
    selectedTab = 'list';
  }

  // Query Ollama model info
  async function queryModelInfo(providerAlias: string) {
    modelInfoLoading = true;
    modelInfoError = '';
    modelInfoData = null;
    queriedProviderAlias = providerAlias;
    showModelInfo = true;

    try {
      const result = await sendCommand('query_ollama_model_info', {
        provider_alias: providerAlias
      });

      if (result.status === 'success') {
        modelInfoData = result.model_info;
      } else {
        modelInfoError = result.message || 'Failed to query model info';
      }
    } catch (error) {
      modelInfoError = `Error: ${error}`;
    } finally {
      modelInfoLoading = false;
    }
  }

  // Close model info modal
  function closeModelInfo() {
    showModelInfo = false;
    modelInfoData = null;
    modelInfoError = '';
    queriedProviderAlias = '';
  }

  // Use detected context window value
  function useDetectedContextWindow(providerAlias: string, numCtx: number) {
    if (!editedConfig) {
      // Not in edit mode - enter edit mode first
      startEditing();
      // Wait for next tick to ensure editedConfig is set
      setTimeout(() => {
        const index = editedConfig?.providers.findIndex(p => p.alias === providerAlias);
        if (index !== undefined && index !== -1 && editedConfig) {
          editedConfig.providers[index].context_window = numCtx;
          editedConfig = editedConfig; // Trigger reactivity
          closeModelInfo();
        }
      }, 0);
    } else {
      const index = editedConfig.providers.findIndex(p => p.alias === providerAlias);
      if (index !== -1) {
        editedConfig.providers[index].context_window = numCtx;
        editedConfig = editedConfig; // Trigger reactivity
        closeModelInfo();
      }
    }
  }

  // Fetch remote peer's available providers
  // Uses shared peerProviders store from coreService (updated via peer_providers_updated event)
  async function fetchRemotePeerProviders(peerId: string) {
    if (!peerId || peerId.trim() === '') {
      return;
    }

    remotePeerLoading = peerId;
    remotePeerError = '';

    try {
      const result = await sendCommand('query_remote_providers', { peer_id: peerId });

      // Check if sendCommand returned false (WebSocket not connected)
      if (result === false) {
        remotePeerError = 'Backend not connected. Please check the service is running.';
        return;
      }

      if (result && result.status === 'success') {
        // The store is updated automatically via peer_providers_updated event in coreService.ts
      } else {
        remotePeerError = result?.message || 'Failed to fetch providers';
      }
    } catch (error) {
      console.error('Error fetching remote peer providers:', error);
      remotePeerError = `Error: ${error}`;
    } finally {
      remotePeerLoading = '';
    }
  }

  // Get providers for a remote peer (uses shared store)
  function getRemotePeerProviders(byPeer: Map<string, any[]>, peerId: string | undefined): any[] {
    if (!peerId) return [];
    return byPeer.get(peerId) || [];
  }

  // Get unique models from remote peer providers
  function getRemotePeerModels(byPeer: Map<string, any[]>, peerId: string | undefined): string[] {
    const providers = getRemotePeerProviders(byPeer, peerId);
    const models = new Set<string>();
    providers.forEach((p: any) => {
      if (p.model) {
        models.add(p.model);
      }
    });
    return Array.from(models).sort();
  }

  // Check if peer providers are loading
  function isRemotePeerLoading(loading: string, peerId: string | undefined): boolean {
    if (!peerId) return false;
    return loading === peerId;
  }

  // The remote_peer form: what a peer offers, asked once per pick and again on the
  // button. Keyed by peer id; the rows themselves live in the shared peerProviders
  // store, so the dpc_agent block above and this one read one list.
  let remotePeerFetches: Record<string, { loading: boolean; error: string }> = {};

  async function loadRemotePeerModels(peerId: string) {
    if (!peerId) return;
    remotePeerFetches[peerId] = { loading: true, error: '' };
    try {
      const result = await sendCommand('query_remote_providers', { peer_id: peerId });
      if (result === false) {
        remotePeerFetches[peerId] = { loading: false, error: 'Backend not connected. Please check the service is running.' };
      } else if (result && result.status === 'success') {
        // The answer carries the rows even when it came from the cache, which sends
        // no peer_providers_updated event; the store is written here as well.
        if (Array.isArray(result.providers)) {
          peerProviders.update((map) => new Map(map).set(peerId, result.providers));
        }
        remotePeerFetches[peerId] = { loading: false, error: '' };
      } else {
        remotePeerFetches[peerId] = { loading: false, error: result?.message || 'Failed to fetch providers' };
      }
    } catch (error) {
      remotePeerFetches[peerId] = { loading: false, error: `Error: ${error}` };
    }
  }

  // Picking a peer in the Add form: its models are not the previous peer's, so the
  // model and the alias suggestion start again.
  function pickNewRemotePeer(peerId: string) {
    newProvider.peer_id = peerId;
    newProvider.provider = undefined;
    newProvider.model = '';
    newProvider = newProvider;
    if (peerId) loadRemotePeerModels(peerId);
  }

  function pickNewRemoteModel(choice: PeerModelChoice | null) {
    if (!choice) {
      newProvider.provider = undefined;
      newProvider.model = '';
    } else {
      const f = remotePeerFields(newProvider.peer_id ?? '', choice);
      newProvider.provider = f.provider;
      newProvider.model = f.model ?? '';
    }
    newProvider = newProvider;
  }

  function pickEditedRemotePeer(i: number, peerId: string) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i];
    p.peer_id = peerId;
    p.provider = undefined;
    p.model = undefined;
    editedConfig = editedConfig;
    if (peerId) loadRemotePeerModels(peerId);
  }

  function pickEditedRemoteModel(i: number, choice: PeerModelChoice | null) {
    if (!editedConfig) return;
    const p = editedConfig.providers[i];
    if (!choice) {
      p.provider = undefined;
      p.model = undefined;
    } else {
      const f = remotePeerFields(p.peer_id ?? '', choice);
      p.provider = f.provider;
      p.model = f.model;
    }
    editedConfig = editedConfig;
  }

  // An alias opened for editing asks its peer once, like the NeuralDeep list does.
  $: if (open && editMode && editedConfig) {
    editedConfig.providers.forEach((p, i) => {
      const key = `edit-peer-${i}`;
      if (p.type === 'remote_peer' && p.peer_id && !autoLoadedModelLists.has(key)) {
        autoLoadedModelLists.add(key);
        loadRemotePeerModels(p.peer_id);
      }
    });
  }
</script>

<svelte:window on:keydown={handleKeydown} />

<!-- The two pickers of a remote_peer alias: a peer from the connected ones, then a
     model from what that peer offers. The same markup serves the Add form and an
     alias being edited; the callers say where a pick is written. -->
{#snippet remotePeerPickers(
  idPrefix: string,
  peerId: string,
  providerAlias: string,
  onPeer: (id: string) => void,
  onModel: (choice: PeerModelChoice | null) => void,
)}
  {@const peers = peerChoices($nodeStatus?.peer_info, peerId)}
  {@const choices = peerModelChoices($peerProviders.get(peerId))}
  {@const fetchState = remotePeerFetches[peerId]}
  {@const picker = remotePeerModelState(peers, peerId, fetchState, choices)}
  <div class="form-group">
    <label for="{idPrefix}-peer">Peer</label>
    <select
      id="{idPrefix}-peer"
      value={peerId}
      on:change={(e) => onPeer(e.currentTarget.value)}
      disabled={peers.length === 0}
    >
      <option value="">{peers.length ? 'Pick a connected peer' : 'No peer connected'}</option>
      {#each peers as peer}
        <option value={peer.node_id}>{peer.label}</option>
      {/each}
    </select>
  </div>
  <div class="form-group">
    <label for="{idPrefix}-model">Model</label>
    <div class="input-with-button model-picker">
      <select
        id="{idPrefix}-model"
        value={providerAlias}
        on:change={(e) => onModel(choices.find((c) => c.alias === e.currentTarget.value) ?? null)}
        disabled={!choices.length}
      >
        <option value="">{picker.kind === 'loading' ? 'Loading…' : choices.length ? 'Pick a model the peer offers' : 'Nothing to pick'}</option>
        {#if providerAlias && !choices.some((c) => c.alias === providerAlias)}
          <option value={providerAlias}>{providerAlias} ({NOT_AVAILABLE_NOW})</option>
        {/if}
        {#each choices as c}
          <option value={c.alias}>{c.label}</option>
        {/each}
      </select>
      <button
        type="button"
        class="btn-fetch"
        on:click={() => loadRemotePeerModels(peerId)}
        disabled={!peerId || fetchState?.loading || picker.kind === 'peer-offline'}
        title="Ask the peer what it offers again"
      >{fetchState?.loading ? '⏳' : 'Refresh'}</button>
    </div>
    {#if picker.text}
      <p class="help-text" class:warn={picker.kind !== 'loading' && picker.kind !== 'no-peer-picked'}>{picker.text}</p>
    {:else}
      <p class="help-text">What this peer offers this node. The alias on the peer is saved as the provider, its model as the model.</p>
    {/if}
  </div>
{/snippet}

<!-- The read-only state of one strata alias (local_engine_status). -->
{#snippet strataStatus(alias: string)}
  {@const row = strataRow(engineStatus, alias)}
  <div class="strata-status">
    <div class="strata-status-head">
      <strong>Engine status</strong>
      <button type="button" class="btn-fetch" on:click={loadEngineStatus} disabled={engineStatusLoading}
        title="Read the launcher's state again; never starts it">{engineStatusLoading ? '⏳' : 'Refresh'}</button>
    </div>
    {#if engineStatusError}
      <p class="help-text warn">{engineStatusError}</p>
    {/if}
    {#if !row}
      <p class="help-text">Not loaded yet — save the alias, then Refresh.</p>
    {:else}
      <p>
        <strong>State:</strong>
        <span class="strata-state strata-state-{row.state}">{row.state}</span>
        {#if row.port}<span class="help-text"> on :{row.port}</span>{/if}
      </p>
      <p>
        <strong>Engine version:</strong> {row.engine_version ?? 'not read yet'}
        {#if row.pin}
          {#if runsRetainedPin(row)}
            <span class="help-text" title="The pin is not downloaded yet, or failed its first start">
              the retained pin {row.running_pin}, not the pin Strata {row.pin.release_tag} (engine {row.pin.engine_version})
            </span>
          {:else if versionDiffers(row.engine_version, row.pin.engine_version)}
            <span class="strata-badge-warn" title="Starting anyway; this install is not the one DPC was tested against">
              not the pin: Strata {row.pin.release_tag} (engine {row.pin.engine_version})
            </span>
          {:else}
            <span class="help-text">the pin: Strata {row.pin.release_tag} (engine {row.pin.engine_version})</span>
          {/if}
        {/if}
      </p>
      {#if row.failure}
        <p class="help-text warn">
          <strong>Stopped, not restarted until reset:</strong> {row.failure.reason}
          {#if row.failure.at}<br />at {new Date(row.failure.at * 1000).toLocaleString()}{/if}
        </p>
        <button type="button" class="btn-fetch" disabled={!!engineActionBusy}
          on:click={() => engineAction('strata_reset_failure', alias)}
          title="DPC never restarts Strata after an engine death; this lets the next call start it">Reset</button>
      {:else if engineStatus?.pins?.strata?.rolled_back_to}
        <p class="help-text warn">
          Running the retained pin {engineStatus.pins.strata.rolled_back_to.to}: {engineStatus.pins.strata.rolled_back_to.from}
          failed its first start.
        </p>
        <button type="button" class="btn-fetch" disabled={!!engineActionBusy}
          on:click={() => engineAction('strata_reset_failure', alias)}
          title="The next call starts the new pin again instead of the retained one">Reset</button>
      {/if}
      {#if row.vram_released === false}
        <p class="help-text warn">
          The last stop did not give the card back: free VRAM {row.last_stop_vram?.after_mib ?? '?'} MiB against
          {row.last_stop_vram?.before_mib ?? '?'} MiB before the start — a strata.exe may have outlived the launcher.
        </p>
      {/if}
      {#if row.metrics}
        <p><strong>Server window:</strong> {row.metrics.max_context?.toLocaleString?.() ?? '—'} tokens ·
          <strong>Images:</strong> {row.metrics.images ? 'on' : 'off'} ·
          <strong>Free VRAM:</strong> {row.metrics.vram_free_mib != null ? `${row.metrics.vram_free_mib.toLocaleString()} MiB` : '—'}</p>
        <p><strong>Conversation cache:</strong> {cacheSummaryLine(row.metrics.conversation_cache)}</p>
        <p><strong>Drafter, as the engine chose it:</strong> {engineDraftingLine(row.metrics.drafter, row.metrics.drafting_note)}</p>
        <p><strong>Admission, as the engine reports it:</strong> {engineAdmissionLine(row.metrics.cache_admission)}</p>
      {:else if row.metrics_error}
        <p class="help-text warn">/metrics unreadable: {row.metrics_error}</p>
      {/if}
      {#if row.start_cache_flags}
        <p><strong>Cache flags in the start config:</strong> {cacheFlagsLine(row.start_cache_flags)}</p>
      {/if}
      {#if row.start_config}
        <p class="help-text">Start config used: <code>{row.start_config}</code></p>
      {/if}
    {/if}
  </div>
{/snippet}

<!-- What both engines say under the KV snapshots folder, and the two alias fields beside it. -->
{#snippet kvSnapshotExtras(i: number, folder: string | undefined, ttl: number | undefined, maxGib: number | undefined)}
  <p class="help-text">
    {KV_SNAPSHOTS_HELP}
    <span class="kv-hint" title={KV_SNAPSHOTS_DISK_HINT}>Disk speed matters (hover).</span>
    A change of folder restarts the engine.
  </p>
  {#if isUncPath(folder)}
    <p class="help-text warn">{KV_SNAPSHOTS_UNC_WARNING}</p>
  {/if}
  <div class="form-group">
    <label for="kv-ttl-{i}">KV snapshot lifetime, s (kv_snapshot_ttl_s)</label>
    <input id="kv-ttl-{i}" type="number" min="1" step="1" value={ttl ?? ''}
      on:change={(e) => setNum(i, 'kv_snapshot_ttl_s', e.currentTarget.value)}
      placeholder={ttlPlaceholder()} />
  </div>
  <div class="form-group">
    <label for="kv-max-gib-{i}">KV snapshots, most disk, GiB (kv_snapshot_max_gib)</label>
    <input id="kv-max-gib-{i}" type="number" min="0.1" step="any" value={maxGib ?? ''}
      on:change={(e) => setNum(i, 'kv_snapshot_max_gib', e.currentTarget.value, true)}
      placeholder={String(KV_SNAPSHOT_DEFAULT_MAX_GIB)} />
    <p class="help-text">Oldest are deleted first. Neither field restarts the engine; empty = the default.</p>
  </div>
{/snippet}

<!-- The model files folder: shown in the Local engines block and in Add Provider. -->
{#snippet modelFilesFolderRow()}
  <div class="form-group">
    <label for="model-files-dir">Model files folder</label>
    <div class="path-row">
      <input id="model-files-dir" type="text" readonly value={engineStatus?.model_files_dir ?? ''}
        placeholder="not loaded yet — Refresh" />
      {#if canBrowse}
        <button type="button" class="btn btn-browse" disabled={modelFilesDirBusy} on:click={pickModelFilesDir}
          title="Pick the folder where the local engines keep their model files">Browse…</button>
      {/if}
      <button type="button" class="btn btn-browse" disabled={modelFilesDirBusy || !engineStatus}
        on:click={() => setModelFilesDir('')}
        title="Back to the default, ~/.dpc/models">Default</button>
    </div>
    <p class="help-text">
      Where DPC keeps the local engines' model files. Default: <code>~/.dpc/models</code>. Changing it
      moves nothing: files already in another folder stay where they are.
    </p>
  </div>
{/snippet}

<!-- "From the model files folder": the folder's GGUFs that are not projectors, grouped by
     subfolder (list_model_files). Choosing one fills the GGUF path through `choose`. -->
{#snippet modelFilePicker(id: string, current: string, choose: (path: string) => void)}
  {@const groups = groupModelFiles(modelFiles)}
  <div class="model-file-picker">
    <label for={id}>From the model files folder</label>
    <select
      {id}
      value={groups.some((g) => g.rows.some((r) => r.path === current)) ? current : ''}
      on:change={(e) => choose(e.currentTarget.value)}
      disabled={!groups.length}
    >
      <option value="">{modelFilesLoading ? 'Loading…' : groups.length ? 'Pick a model file' : 'No GGUF files in the folder'}</option>
      {#each groups as group}
        <optgroup label={group.label}>
          {#each group.rows as r}
            <option value={r.path}>{modelFileLabel(r)}</option>
          {/each}
        </optgroup>
      {/each}
    </select>
    {#if modelFilesError}
      <p class="help-text warn">{modelFilesError}</p>
    {:else}
      <p class="help-text">
        The GGUF files in the model files folder, one subfolder level deep. A path typed or
        browsed for still works.
      </p>
    {/if}
  </div>
{/snippet}

<!-- The vision projectors found in the chosen model's own folder (header architecture
     "clip", not the file name). Shown only when there is at least one. -->
{#snippet projectorPicker(id: string, modelPath: string, current: string, choose: (path: string) => void)}
  {@const beside = projectorsBeside(modelFiles, modelPath)}
  {#if beside.length}
    <div class="model-file-picker">
      <label for={id}>Vision projector found beside it</label>
      <select {id} value={beside.some((r) => r.path === current) ? current : ''}
        on:change={(e) => choose(e.currentTarget.value)}>
        <option value="">none (text only)</option>
        {#each beside as r}
          <option value={r.path}>{modelFileLabel(r)}</option>
        {/each}
      </select>
      <p class="help-text">
        {beside.length === 1 ? 'The one projector in this folder is taken for you.' : 'Several projectors are in this folder: choose one.'}
      </p>
    </div>
  {/if}
{/snippet}

<!-- Add Provider, type strata: the run config of the new alias. "From the model files
     folder" lists the folder's strata-*.json (list_model_files); a path can be typed or browsed
     for as in Edit. Either way it fills strata_base_config. -->
{#snippet strataRunConfigFields()}
  <div class="form-group">
    <label for="new-strata-base">Base config</label>
    <div class="path-row">
      <input
        id="new-strata-base"
        type="text"
        value={newProvider.strata_base_config ?? ''}
        on:change={(e) => chooseNewStrataConfig(e.currentTarget.value)}
        placeholder="strata-<model>.json (absolute)"
        autocomplete="off"
      />
      {#if canBrowse}
        <button type="button" class="btn btn-browse" on:click={pickNewStrataConfig}
          title="Pick a Strata run config">Browse…</button>
      {/if}
    </div>
    <div class="model-file-picker">
      <label for="new-strata-run-config">From the model files folder</label>
      <select
        id="new-strata-run-config"
        value={newRunConfigs.some((o) => o.path === newProvider.strata_base_config) ? newProvider.strata_base_config : ''}
        on:change={(e) => chooseNewStrataConfig(e.currentTarget.value)}
        disabled={!newRunConfigs.length}
      >
        <option value="">{modelFilesLoading ? 'Loading…' : newRunConfigs.length ? 'Pick a run config' : 'No run configs in the folder'}</option>
        {#each newRunConfigs as o (o.path)}
          <option value={o.path}>{o.label}</option>
        {/each}
      </select>
      <p class="help-text">
        The run configs Strata's setup wrote under <code>strata/run-configs</code> in the model files
        folder. Install a model below to get one.
      </p>
    </div>
  </div>
{/snippet}

<!-- Add Provider, type strata: the Strata models that can be installed (list_strata_models),
     Strata's own table. Its words for this PC are advice only; nothing here is disabled by them. -->
{#snippet strataInstallBlock()}
  <div class="form-group strata-install">
    <h4 class="strata-subhead">Install a Strata model</h4>
    {#if strataModelsLoading}
      <p class="help-text">Reading Strata's model list…</p>
    {:else if strataModelsError}
      <p class="help-text warn">{strataModelsError}</p>
    {:else if !strataFamilies.length}
      <p class="help-text">Strata offers no model to install.</p>
    {/if}
    {#each strataFamilies as family (family.family)}
      <div class="strata-family">
        <strong>{family.title || family.family}</strong>
        {#if family.about}<span class="help-text"> {family.about}</span>{/if}
        {#each family.sizes ?? [] as size (size.model)}
          <div class="strata-size">
            <span class="strata-size-name" title={size.about ?? ''}>{size.model}</span>
            <span class="help-text">{strataSizeLine(size)}</span>
            {#if size.installed}
              <span class="strata-installed">installed</span>
            {:else}
              <button type="button" class="btn btn-browse" disabled={strataInstallBusy}
                on:click={() => installNewStrataModel(family, size)}
                title="Ask to download this model with Strata's own setup">Install</button>
              <button type="button" class="btn btn-browse" disabled={strataInstallBusy || !canBrowse}
                on:click={() => installNewStrataModelFromMyFiles(family, size)}
                title={canBrowse ? 'Take the exact catalog files from a folder of yours, where they are' : 'Needs the desktop app to pick a folder'}>Use my files…</button>
            {/if}
          </div>
        {/each}
      </div>
    {/each}
    {#if strataInstallError}
      <p class="help-text warn">{strataInstallError}</p>
    {:else if strataInstallNote}
      <p class="help-text success">{strataInstallNote}</p>
    {/if}
    <button type="button" class="btn btn-browse" disabled={strataModelsLoading}
      on:click={loadStrataModels} title="Read Strata's model list again">Refresh</button>
    <p class="help-text">
      {STRATA_ESTIMATE_LABEL} is Strata's own verdict for this PC. It is advice: it blocks nothing here.
      Install asks for your consent first; Use my files… takes the model's files from a folder of yours
      where they are.
    </p>
  </div>
{/snippet}

<!-- Add Provider, type strata: the cache budget. Empty until a size or run config is chosen;
     then a suggestion from free commit memory, marked until it is typed over. -->
{#snippet strataCacheBudgetField()}
  <div class="form-group">
    <label for="new-strata-cc-mib">Cache budget, MiB (--conversation-cache-mib)</label>
    <input
      id="new-strata-cc-mib"
      type="number"
      min="1"
      step="1024"
      value={newProvider.conversation_cache_mib ?? ''}
      on:input={(e) => setNewCacheMib(e.currentTarget.value)}
      placeholder="required, no default"
    />
    {#if newCacheSuggestedAt && newProvider.conversation_cache_mib != null}
      <p class="help-text">{suggestionMarkText(newCacheSuggestedAt)}</p>
      {#if newCacheMayNotFit}
        <p class="help-text warn">Free commit memory is short for this model: the rule came out below 1,024 MiB and was raised to it. The model may not fit while other programs run.</p>
      {/if}
    {/if}
    <p class="help-text">
      Host RAM the launcher parks whole conversations in. There is no default: measure it on this
      machine (see the provider's form after adding).
    </p>
  </div>
{/snippet}

<!-- Add Provider, type strata: the resident budget. Empty unless the chosen size needs more RAM
     than is free now; then a suggestion, marked until it is typed over. Nothing else is derived. -->
{#snippet strataResidentBudgetField()}
  <div class="form-group">
    <label for="new-strata-resident-gib">Resident budget, GiB (--resident-budget-gib)</label>
    <input
      id="new-strata-resident-gib"
      type="number"
      min="0.5"
      step="1"
      value={newProvider.resident_budget_gib ?? ''}
      on:input={(e) => setNewResidentGib(e.currentTarget.value)}
      placeholder={basePlaceholder(newStrataBaseResident, 'not in the base config')}
    />
    {#if residentBudgetError(newProvider.resident_budget_gib)}
      <p class="help-text warn">{residentBudgetError(newProvider.resident_budget_gib)}</p>
    {/if}
    {#if newResidentSuggestedAt && newProvider.resident_budget_gib != null}
      <p class="help-text">{residentSuggestionMarkText(newResidentSuggestedAt)}</p>
    {/if}
    {#if newResidentSuggestion}
      <p class="help-text warn">{residentSuggestionWhy(newResidentSuggestion)}</p>
    {/if}
    <p class="help-text">
      Host RAM the engine keeps experts in; the rest are read from the model files. Empty keeps the
      base config's value. --vram-reserve-mib and --kv-resident are other settings you may tune for a
      low-RAM start; this form derives no value for them.
    </p>
  </div>
{/snippet}

<!-- The state of the one card both local engines share (local_engine_status). -->
{#snippet cardStatus()}
  {@const holder = engineStatus?.card_holder}
  <div class="strata-status">
    <div class="strata-status-head">
      <strong>Local engines</strong>
      <button type="button" class="btn-fetch" on:click={loadEngineStatus} disabled={engineStatusLoading}
        title="Read the launcher's state again; never starts it">{engineStatusLoading ? '⏳' : 'Refresh'}</button>
    </div>
    {#if engineStatusError}
      <p class="help-text warn">{engineStatusError}</p>
    {/if}
    {@render modelFilesFolderRow()}
    <div class="form-group">
      <label for="swap-when-idle">
        <input id="swap-when-idle" type="checkbox" checked={engineStatus?.swap_when_idle ?? false}
          disabled={swapBusy || !engineStatus}
          on:change={(e) => setLocalEngineSwap(e.currentTarget.checked, engineStatus?.swap_wait_s ?? 300)} />
        Swap local models when the card holder is idle
      </label>
      <label for="swap-wait-s">Wait for a busy holder, s</label>
      <input id="swap-wait-s" type="number" min="0" step="1" value={engineStatus?.swap_wait_s ?? ''}
        disabled={swapBusy || !engineStatus}
        on:change={async (e) => {
          const field = e.currentTarget;
          await setLocalEngineSwap(engineStatus?.swap_when_idle ?? false, field.value);
          field.value = String(engineStatus?.swap_wait_s ?? '');   // a refused entry does not stay typed
        }} />
      <p class="help-text">
        Starting a local model stops the other engine that holds the card, if it is idle or finishes
        within this many seconds (0 = do not wait). A stopped Strata drops its parked conversations.
        A peer's request never stops anything. Off: you stop the holder yourself with Stop engine.
      </p>
    </div>
    <p>
      <strong>Card holder:</strong>
      {#if !engineStatus}
        not loaded yet — Refresh
      {:else if holder}
        {holder.alias} ({holder.engine}, {holder.state})
        <button type="button" class="btn-fetch" disabled={!!engineActionBusy}
          on:click={() => engineAction('stop_local_engine', holder.alias)}
          title="Drain and stop this engine's child to free the card; its next call starts it again">
          {engineActionBusy === `stop_local_engine:${holder.alias}` ? 'Stopping…' : 'Stop engine'}
        </button>
      {:else}
        {noLocalEngineText(engineStatus?.card_holders)}
      {/if}
    </p>
    {#each otherCardHolderLines(engineStatus?.card_holders) as line}
      <p class="help-text">{line}</p>
    {/each}
    {#if engineStatus?.card_queue?.length}
      <p class="help-text"><strong>Waiting for the card, in order:</strong></p>
      {#each cardQueueLines(engineStatus?.card_queue) as line}
        <p class="help-text">{line}</p>
      {/each}
    {:else if engineStatus?.card_queue}
      <p class="help-text"><strong>Waiting for the card:</strong> nobody (as of the last Refresh)</p>
    {/if}
    {#each backgroundSkipLines(engineStatus?.last_background_skip) as line}
      <p class="help-text">{line}</p>
    {/each}
    {#each enginePinLines(engineStatus?.pins) as line}
      <p class="help-text" class:warn={line.warn}>{line.text}</p>
    {/each}
    {#if engineStatus?.free_commit}
      <p class="help-text">{freeCommitLine(engineStatus.free_commit)}</p>
    {/if}
    {#each kvSnapshotBlocks(engineStatus?.kv_snapshots, Date.now() / 1000) as block (block.alias)}
      {#each block.lines as line, n}
        <p class="help-text" class:warn={line.warn}>{#if n === 0}<strong>{block.alias}</strong> — {/if}{line.text}</p>
      {/each}
    {/each}
  </div>
{/snippet}

{#if open && displayConfig}
  <!-- svelte-ignore a11y-no-static-element-interactions -->
  <div class="modal-overlay" role="presentation">
    <div class="modal" role="dialog" aria-labelledby="modal-title" tabindex="-1">
      <div class="modal-header">
        <h2 id="modal-title">AI Providers Configuration</h2>
        <div class="header-actions">
          {#if !editMode}
            <button class="btn btn-edit" on:click={startEditing}>Edit</button>
          {:else}
            <button class="btn btn-save" on:click={saveChanges} disabled={isSaving}>
              {isSaving ? 'Saving...' : 'Save'}
            </button>
            <button class="btn btn-cancel" on:click={cancelEditing} disabled={isSaving}>Cancel</button>
          {/if}
        </div>
        <button class="close-btn" on:click={close} aria-label="Close">&times;</button>
      </div>

      <!-- Tabs -->
      <div class="tabs">
        <button
          class="tab"
          class:active={selectedTab === 'list'}
          on:click={() => selectedTab = 'list'}
        >
          Providers ({displayConfig.providers.length})
        </button>
        {#if editMode}
          <button
            class="tab"
            class:active={selectedTab === 'add'}
            on:click={() => selectedTab = 'add'}
          >
            Add Provider
          </button>
        {/if}
      </div>

      <div class="modal-body">
        {#if selectedTab === 'list'}
          <!-- Account balances (one row per DeepSeek/NeuralDeep/... account) -->
          {#if hasPayPerUseProvider}
            <div class="balance-accounts">
              <div class="balance-row">
                <span class="balance-label">Account balances</span>
                <button class="btn btn-edit" on:click={refreshBalances} disabled={balanceLoading}>
                  {balanceLoading ? 'Checking…' : 'Check balances'}
                </button>
              </div>
              {#each accountRows as row (row.account)}
                <div class="balance-card balance-{rowLevel(row)}">
                  <div class="balance-row">
                    <span class="balance-label">
                      {rowLabel(row)}
                      {#if row.aliases.length > 0}<span class="balance-muted"> — {row.aliases.join(', ')}</span>{/if}
                    </span>
                  </div>
                  {#if rowErrorText(row)}
                    <div class="balance-value balance-err">⚠ {rowErrorText(row)}</div>
                  {:else if rowUnsupported(row)}
                    <div class="balance-value balance-muted">Not checked yet — click “Check balances”.</div>
                  {:else if rowTotal(row) !== null}
                    <div class="balance-value">
                      {rowCurrency(row)} {rowTotal(row)}
                      {#if rowLevel(row) === 'critical'}<span class="balance-flag">⚠ critical</span>
                      {:else if rowLevel(row) === 'low'}<span class="balance-flag">low</span>{/if}
                    </div>
                  {:else}
                    <div class="balance-value balance-muted">No wallet reported.</div>
                  {/if}
                  {#if rowQuotaLine(row)}
                    <div
                      class="balance-value balance-muted quota-line"
                      class:quota-line-warn={rowQuotaWarn(row)}
                      title={rowQuotaLineTitle(row)}
                    >{rowQuotaLine(row)}</div>
                  {/if}
                  {#if rowBlockedModelLine(row, displayConfig)}
                    <div class="balance-value balance-flag">{rowBlockedModelLine(row, displayConfig)}</div>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}

          {#if displayConfig.providers.some((p) => p.type === 'strata' || p.type === 'llamacpp_server')}
            {@render cardStatus()}
          {/if}

          <!-- Provider Cards -->
          <div class="providers-list">
            {#if editMode}
              <p class="role-hint">
                🧠 <strong>Knowledge extraction</strong> — unset means the model
                that answered in a conversation extracts that conversation; the
                extraction prompt carries the whole transcript.
              </p>
            {/if}
            <div class="fold-all">
              <button type="button" class="btn-fold" on:click={() => setAllExpanded(displayConfig.providers, true)}>Expand all</button>
              <button type="button" class="btn-fold" on:click={() => setAllExpanded(displayConfig.providers, false)}>Collapse all</button>
            </div>
            {#each displayConfig.providers as provider, i (i)}
              {@const cardOpen = isExpanded(i, provider.alias, expanded)}
              <div class="provider-card" class:default={provider.alias === displayConfig.default_provider} class:collapsed={!cardOpen}>
                <div class="provider-header">
                  <button
                    type="button"
                    class="provider-toggle"
                    aria-expanded={cardOpen}
                    title={cardOpen ? 'Collapse' : 'Expand'}
                    on:click={() => setExpanded(i, provider.alias, !cardOpen)}
                  >
                    <span class="chevron" aria-hidden="true">{cardOpen ? '▾' : '▸'}</span>
                  </button>
                  <h3 class="provider-title">
                    <button type="button" class="provider-title-button" on:click={() => setExpanded(i, provider.alias, !cardOpen)}>{provider.alias}</button>
                    {#if provider.alias === displayConfig.default_provider}<span class="default-badge">⭐ Text Default</span>{/if}
                    {#if provider.alias === displayConfig.vision_provider}<span class="default-badge vision-badge">👁️ Vision Default</span>{/if}
                    {#if provider.alias === displayConfig.voice_provider}<span class="default-badge voice-badge">🎤 Voice Default</span>{/if}
                    {#if provider.alias === displayConfig.agent_provider}<span class="default-badge agent-badge">🤖 Agent Default</span>{/if}
                    {#if provider.alias === displayConfig.knowledge_provider}<span class="default-badge">🧠 Knowledge Extraction</span>{/if}
                    <span class="provider-summary">{provider.model ? `${provider.type} · ${provider.model}` : provider.type}</span>
                  </h3>
                  {#if editMode}
                    <button class="btn-delete" on:click={() => deleteProvider(i)}>Delete</button>
                  {/if}
                </div>

                {#if !cardOpen}
                  <!-- Folded: the header alone. -->
                {:else if editMode && editedConfig}
                  <!-- Edit Form -->
                  <div class="provider-form">
                    <div class="form-group">
                      <label for="alias-{i}">Alias</label>
                      <input
                        id="alias-{i}"
                        type="text"
                        bind:value={editedConfig.providers[i].alias}
                        on:blur={() => handleAliasBlur(i)}
                        placeholder="my_provider"
                      />
                      {#if editedConfig.default_provider === provider.alias || editedConfig.vision_provider === provider.alias || editedConfig.voice_provider === provider.alias}
                        <p class="help-text">💡 Renaming will automatically update default settings</p>
                      {/if}
                    </div>

                    <div class="form-group">
                      <label for="type-{i}">Type</label>
                      <select id="type-{i}" value={editedConfig.providers[i].type} on:change={(e) => setProviderField(i, 'type', e.currentTarget.value)}>
                        <option value="ollama">Ollama</option>
                        <option value="openai_compatible">OpenAI Compatible</option>
                        <option value="anthropic">Anthropic</option>
                        <option value="zai">Z.AI</option>
                        <option value="deepseek">DeepSeek</option>
                        <option value="neuraldeep">NeuralDeep</option>
                        <option value="llamacpp_server">llama-server (local, DPC pin)</option>
                        <option value="strata">Strata (local, DPC-supervised)</option>
                        <option value="local_whisper">Local Whisper</option>
                        <option value="dpc_agent">DPC Agent</option>
                        <option value="remote_peer">{REMOTE_PEER_TYPE_LABEL}</option>
                        <option value="gemini">Google Gemini</option>
                        {#if (editedConfig.providers[i].type as string) === 'github_models'}
                          <option value="github_models" disabled>GitHub Models (retired 2026-07-30; remove this alias)</option>
                        {/if}
                        <option value="gigachat">GigaChat (Sberbank)</option>
                      </select>
                    </div>

                    {#if editedConfig.providers[i].type === 'remote_peer'}
                      {@render remotePeerPickers(
                        `peer-edit-${i}`,
                        editedConfig.providers[i].peer_id ?? '',
                        editedConfig.providers[i].provider ?? '',
                        (id) => pickEditedRemotePeer(i, id),
                        (choice) => pickEditedRemoteModel(i, choice),
                      )}
                    {:else if editedConfig.providers[i].type !== 'dpc_agent'}
                      <div class="form-group">
                        <label for="model-{i}">Model</label>
                        <input
                          id="model-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].model}
                          placeholder="llama3.1:8b"
                          autocomplete="off"
                        />
                        {#if editedConfig.providers[i].type === 'neuraldeep'}
                          {@const list = modelLists[`edit-${i}`]}
                          <div class="input-with-button model-picker">
                            <select
                              aria-label="Models available to this key"
                              value={list?.models?.some((m) => m.id === editedConfig?.providers[i].model) ? editedConfig.providers[i].model : ''}
                              on:change={(e) => {
                                const v = e.currentTarget.value;
                                if (editedConfig && v) { editedConfig.providers[i].model = v; editedConfig = editedConfig; }
                              }}
                              disabled={!list?.models?.length}
                            >
                              <option value="">{list?.loading ? 'Loading…' : list?.models?.length ? 'Pick a model this key can use' : 'No list loaded'}</option>
                              {#each groupModels(list?.models) as group}
                                <optgroup label={group.label}>
                                  {#each group.models as m}
                                    <option value={m.id}>{modelOptionLabel(m)}</option>
                                  {/each}
                                </optgroup>
                              {/each}
                            </select>
                            <button
                              type="button"
                              class="btn-fetch"
                              on:click={() => editedConfig && loadProviderModels(`edit-${i}`, editedConfig.providers[i], originalAliases.get(i))}
                              disabled={list?.loading}
                              title="Ask NeuralDeep which models this key can use"
                            >{list?.loading ? '⏳' : 'Load models'}</button>
                          </div>
                          {#if list?.error}
                            <p class="help-text warn">{list.error}</p>
                          {:else}
                            <p class="help-text">From GET /models with this provider's key. A model missing from the list can still be typed above.</p>
                          {/if}
                        {/if}
                      </div>
                    {:else if editedConfig.providers[i].type === 'dpc_agent'}
                      <div class="form-info">
                        <p><strong>DPC Agent</strong> - Embedded autonomous AI agent for task automation.</p>
                        <p>Uses your configured default AI provider. Add peer_id below to use a remote peer's models instead.</p>
                      </div>

                      <!-- Remote Peer Configuration (optional) -->
                      <div class="form-group">
                        <label for="peer-id-{i}">Remote Peer ID (optional)</label>
                        <div class="input-with-button">
                          <input
                            id="peer-id-{i}"
                            type="text"
                            bind:value={editedConfig.providers[i].peer_id}
                            placeholder="Leave empty for local inference"
                          />
                          <button
                            class="btn-fetch"
                            on:click={() => fetchRemotePeerProviders(editedConfig!.providers[i].peer_id || '')}
                            disabled={!editedConfig.providers[i].peer_id || isRemotePeerLoading(remotePeerLoading, editedConfig.providers[i].peer_id)}
                            title="Fetch available providers from this peer"
                          >
                            {isRemotePeerLoading(remotePeerLoading, editedConfig.providers[i].peer_id) ? '⏳' : '🔍'}
                          </button>
                        </div>
                        <p class="help-text">If set, agent uses this peer's models instead of local</p>
                        {#if remotePeerError && remotePeerLoading === editedConfig.providers[i].peer_id}
                          <p class="help-text warn">{remotePeerError}</p>
                        {/if}
                        {#if editedConfig.providers[i].peer_id && getRemotePeerProviders($peerProviders, editedConfig.providers[i].peer_id).length > 0}
                          <p class="help-text success">✓ Found {getRemotePeerProviders($peerProviders, editedConfig.providers[i].peer_id).length} providers</p>
                        {/if}
                      </div>

                      {#if editedConfig.providers[i].peer_id}
                        <!-- Remote Model Selection -->
                        <div class="form-group">
                          <label for="remote-model-{i}">Remote Model</label>
                          {#if getRemotePeerModels($peerProviders, editedConfig.providers[i].peer_id).length > 0}
                            <select
                              id="remote-model-{i}"
                              value={editedConfig.providers[i].remote_model ?? ''}
                              on:change={(e) => setProviderField(i, 'remote_model', e.currentTarget.value)}
                            >
                              <option value="">Any available model</option>
                              {#each getRemotePeerModels($peerProviders, editedConfig.providers[i].peer_id) as model}
                                <option value={model}>{model}</option>
                              {/each}
                            </select>
                            <p class="help-text">Select model from remote peer (fetched)</p>
                          {:else}
                            <input
                              id="remote-model-{i}"
                              type="text"
                              bind:value={editedConfig.providers[i].remote_model}
                              placeholder="llama3:70b"
                            />
                            <p class="help-text">Enter model name manually (or fetch providers first)</p>
                          {/if}
                        </div>

                        <!-- Remote Provider Selection -->
                        <div class="form-group">
                          <label for="remote-provider-{i}">Remote Provider</label>
                          {#if getRemotePeerProviders($peerProviders, editedConfig.providers[i].peer_id).length > 0}
                            <select
                              id="remote-provider-{i}"
                              value={editedConfig.providers[i].remote_provider ?? ''}
                              on:change={(e) => setProviderField(i, 'remote_provider', e.currentTarget.value)}
                            >
                              <option value="">Any available provider</option>
                              {#each getRemotePeerProviders($peerProviders, editedConfig.providers[i].peer_id) as prov}
                                <option value={prov.alias}>{prov.alias} ({prov.type})</option>
                              {/each}
                            </select>
                            <p class="help-text">Select provider from remote peer (fetched)</p>
                          {:else}
                            <input
                              id="remote-provider-{i}"
                              type="text"
                              bind:value={editedConfig.providers[i].remote_provider}
                              placeholder="ollama_text"
                            />
                            <p class="help-text">Enter provider alias manually (or fetch providers first)</p>
                          {/if}
                        </div>

                        <!-- Timeout for remote inference -->
                        <div class="form-group">
                          <label for="timeout-{i}">Timeout (seconds)</label>
                          <input
                            id="timeout-{i}"
                            type="number"
                            bind:value={editedConfig.providers[i].timeout}
                            placeholder="180"
                            min="30"
                            max="600"
                          />
                          <p class="help-text">Timeout for remote inference (default: 180s, max: 600s)</p>
                        </div>
                      {/if}
                    {/if}

                    <!-- Type-specific fields -->
                    {#if editedConfig.providers[i].type === 'ollama'}
                      <div class="form-group">
                        <label for="host-{i}">Host</label>
                        <input
                          id="host-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].host}
                          placeholder="http://127.0.0.1:11434"
                        />
                        <p class="help-text">No API key needed for Ollama</p>
                        {#if voiceMemoryNote($nodeStatus)}
                          <p class="help-text">{voiceMemoryNote($nodeStatus)} Without it, token counts for Ollama models are estimated from characters.</p>
                        {/if}
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'llamacpp_server'}
                      <div class="form-group">
                        <label for="gguf-{i}">GGUF path</label>
                        <div class="path-row">
                          <input
                            id="gguf-{i}"
                            type="text"
                            bind:value={editedConfig.providers[i].gguf_path}
                            placeholder="Absolute path to the .gguf model file"
                          />
                          {#if canBrowse}
                            <button
                              type="button"
                              class="btn btn-browse"
                              on:click={() => pickModelPath(i, 'gguf_path')}
                              title="Pick the model file from disk"
                            >Browse…</button>
                          {/if}
                        </div>
                        <p class="help-text">
                          Absolute path to the model file. DPC starts its own llama-server on it
                          (ADR-040): first call fetch-verifies the pinned binary, then serves —
                          no host, no key.
                        </p>
                        {@render modelFilePicker(`gguf-file-${i}`, editedConfig.providers[i].gguf_path ?? '',
                          (path) => chooseEditedModelFile(i, path))}
                      </div>

                      <div class="form-group">
                        <label for="mmproj-{i}">mmproj (vision projector, optional)</label>
                        <div class="path-row">
                          <input
                            id="mmproj-{i}"
                            type="text"
                            bind:value={editedConfig.providers[i].mmproj}
                            placeholder="Absolute path to the mmproj .gguf (vision only)"
                          />
                          {#if canBrowse}
                            <button
                              type="button"
                              class="btn btn-browse"
                              on:click={() => pickModelPath(i, 'mmproj')}
                              title="Pick the projector file from disk"
                            >Browse…</button>
                          {/if}
                        </div>
                        <p class="help-text">
                          The vision projector file passed to llama-server as --mmproj. With it
                          the server accepts images; without it the alias is text-only. The
                          projector's own VRAM is not counted by the admission arithmetic (see
                          VRAM overhead below), so leave room for it.
                        </p>
                        {@render projectorPicker(`mmproj-file-${i}`, editedConfig.providers[i].gguf_path ?? '',
                          editedConfig.providers[i].mmproj ?? '',
                          (path) => { if (editedConfig) { editedConfig.providers[i].mmproj = path || undefined; editedConfig = editedConfig; } })}
                      </div>

                      <div class="form-group">
                        <label for="image-max-tokens-{i}">Image token cap (optional)</label>
                        <input
                          id="image-max-tokens-{i}"
                          type="number"
                          min="1"
                          step="256"
                          value={editedConfig.providers[i].image_max_tokens ?? ''}
                          placeholder="server default (about 4096)"
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.currentTarget as HTMLInputElement).value;
                            const n = parseInt(raw, 10);
                            editedConfig.providers[i].image_max_tokens = raw === '' || isNaN(n) ? undefined : n;
                          }}
                        />
                        <p class="help-text">
                          The most tokens one image may take (--image-max-tokens). Empty keeps the
                          server's own limit, about 4096 image tokens; larger pages arrive
                          downsized. A higher cap reads small print better, but each image takes
                          longer and uses more VRAM. It only matters when an mmproj is set above.
                          To measure it, send the same page at two caps and compare the time per
                          page and the child's VRAM. Changing it restarts the server child.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="nctx-{i}">KV pool size, n_ctx (optional)</label>
                        <input
                          id="nctx-{i}"
                          type="number"
                          min="4096"
                          step="4096"
                          value={editedConfig.providers[i].n_ctx ?? ''}
                          placeholder="262144 (default)"
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.currentTarget as HTMLInputElement).value;
                            const n = parseInt(raw, 10);
                            editedConfig.providers[i].n_ctx = raw === '' || isNaN(n) ? undefined : n;
                          }}
                        />
                        <p class="help-text">
                          How many KV cells llama-server allocates (-c). Unset = 262 144. This is
                          <strong>one pool shared by every slot</strong> (with Unified KV pool on,
                          the default), not a per-conversation limit — «Context Window» below is
                          what a single conversation may occupy, and nothing derives one from the
                          other. If the conversations running at once add up to more than the
                          pool, the one that is parked loses its cache and is re-read from zero.
                          Costs VRAM in proportion to the pool: per cell it depends on the
                          model's attention layers, head width and the KV type, so measure it —
                          load, read the child's VRAM, change n_ctx, load again, subtract.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="ubatch-{i}">Micro-batch size (optional)</label>
                        <input
                          id="ubatch-{i}"
                          type="number"
                          min="64"
                          step="64"
                          value={editedConfig.providers[i].n_ubatch ?? ''}
                          placeholder="512 (build default)"
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.currentTarget as HTMLInputElement).value;
                            const n = parseInt(raw, 10);
                            editedConfig.providers[i].n_ubatch = raw === '' || isNaN(n) ? undefined : n;
                          }}
                        />
                        <p class="help-text">
                          How many tokens the server reads at once inside a prompt (-ub). A
                          larger step can speed up reading a long prompt, but it does little
                          for short ones, and it costs VRAM for the bigger compute buffers. The
                          gain depends on card, build and model, so measure on your own install
                          before raising it: send the same long prompt at each value and compare
                          the child's <code>prompt processing</code> rate and its VRAM.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="batch-{i}">Batch size (optional)</label>
                        <input
                          id="batch-{i}"
                          type="number"
                          min="64"
                          step="64"
                          value={editedConfig.providers[i].n_batch ?? ''}
                          placeholder="2048 (build default)"
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.currentTarget as HTMLInputElement).value;
                            const n = parseInt(raw, 10);
                            editedConfig.providers[i].n_batch = raw === '' || isNaN(n) ? undefined : n;
                          }}
                        />
                        <p class="help-text">
                          The logical batch (-b) the micro-batch is cut from, so it is the ceiling
                          on the field above: a micro-batch larger than this is silently clamped.
                          On its own it rarely changes speed — it is here so that raising the
                          micro-batch past this value is possible rather than quietly ignored.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="cache-reuse-{i}">Cache reuse chunk (optional)</label>
                        <input
                          id="cache-reuse-{i}"
                          type="number"
                          min="0"
                          step="64"
                          value={editedConfig.providers[i].cache_reuse ?? ''}
                          placeholder="0 — off (build default)"
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.currentTarget as HTMLInputElement).value;
                            const n = parseInt(raw, 10);
                            editedConfig.providers[i].cache_reuse = raw === '' || isNaN(n) ? undefined : n;
                          }}
                        />
                        <p class="help-text">
                          The smallest run of tokens the server will try to keep by shifting the KV
                          cache when a cached prompt diverges in the middle (--cache-reuse). Off by
                          default, and with it off one changed line early in a prompt costs a
                          re-read of everything behind it — which matters if your prompt rebuilds
                          anything ahead of the conversation. <strong>The child ignores it</strong>
                          when an mmproj is loaded, and on models whose KV memory cannot shift
                          (hybrid and recurrent architectures refuse it even without a
                          projector). Check the child's start log for
                          <code>will be disabled</code> before counting on it.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="kv-type-{i}">KV cache type (optional)</label>
                        <select
                          id="kv-type-{i}"
                          value={editedConfig.providers[i].cache_type_k ?? ''}
                          on:change={(e) => {
                            if (!editedConfig) return;
                            const v = (e.target as HTMLSelectElement).value;
                            const p = editedConfig.providers[i];
                            if (v === '') {
                              delete p.cache_type_k;
                              delete p.cache_type_v;
                            } else {
                              p.cache_type_k = v;
                              p.cache_type_v = v;
                            }
                            editedConfig = editedConfig;
                          }}
                        >
                          <!-- The nine types `llama-server --help` accepts for -ctk/-ctv, in
                               cost order. Bits per element rather than GiB: the GiB figure
                               depends on the model's attention layers and head width, so a
                               number baked into a label would be right for one model only.

                               Which ones have a CUDA attention kernel was decided by decoding
                               the flash_attn_ext_vec instantiations in ggml-cuda.dll — the
                               type arguments are Itanium-mangled enum values
                               (L9ggml_type<N>E), so searching for type names finds nothing.
                               b10472 (2026-08-22) and b11146 (2026-09-28) both carry exactly
                               F16, Q4_0, Q8_0 and BF16, twelve instantiations each. Absence is
                               decisive (the type falls to the CPU); presence says only that
                               the path exists, not that it is fast. -->
                          <option value="">Auto (q8_0, else q4_0 — by the card's VRAM arithmetic)</option>
                          <option value="f32">f32 — 32 bit — NO CUDA ATTENTION KERNEL, falls back to CPU</option>
                          <option value="f16">f16 — 16 bit, kernel present (on a full card the OS may page it to system RAM)</option>
                          <option value="bf16">bf16 — 16 bit, kernel present</option>
                          <option value="q8_0">q8_0 — 8.5 bit, kernel present</option>
                          <option value="q5_1">q5_1 — 6 bit — NO CUDA ATTENTION KERNEL, falls back to CPU</option>
                          <option value="q5_0">q5_0 — 5.5 bit — NO CUDA ATTENTION KERNEL, falls back to CPU</option>
                          <option value="q4_1">q4_1 — 5 bit — NO CUDA ATTENTION KERNEL, falls back to CPU</option>
                          <option value="iq4_nl">iq4_nl — 4.5 bit — NO CUDA ATTENTION KERNEL, falls back to CPU</option>
                          <option value="q4_0">q4_0 — 4.5 bit — kernel present, the smallest one that has it</option>
                        </select>
                        <p class="help-text">
                          Auto tries q8_0, then q4_0, admitting a rung when weights + KV +
                          VRAM overhead fit the card's physical VRAM less a 2048 MiB desktop
                          reserve; free VRAM only decides whether a remembered fit is reused.
                          It never picks f16: on a full card Windows pages it into system RAM
                          and prefill collapses instead of failing. An explicit choice is loaded
                          as configured, with a warning in the log when the arithmetic says it
                          does not fit — that check sizes only f16, bf16, q8_0 and q4_0, and
                          reads only the K type.
                          <br />
                          Cost scales with bits per element, so q8_0 is roughly twice q4_0 and
                          f16 roughly four times. <strong>Memory is not the only cost:</strong>
                          the parser accepts all nine, but the CUDA builds we checked have
                          attention kernels for four; the five marked «no kernel» move attention
                          onto the CPU and prefill falls by an order of magnitude. A kernel is not a measurement:
                          after changing the type, send a long prompt and read the child's
                          <code>prompt processing</code> rate.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="n-parallel-{i}">Parallel slots (optional)</label>
                        <input
                          id="n-parallel-{i}"
                          type="number"
                          min="1"
                          value={editedConfig.providers[i].n_parallel ?? ''}
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.target as HTMLInputElement).value;
                            const n = parseInt(raw);
                            const p = editedConfig.providers[i];
                            if (raw === '' || isNaN(n)) {
                              delete p.n_parallel;
                            } else {
                              p.n_parallel = n;
                            }
                            editedConfig = editedConfig;
                          }}
                          placeholder="auto — the build decides"
                        />
                        <p class="help-text">
                          Empty sends nothing, and the build's own default for <code>-np</code>
                          is <code>-1</code>, meaning auto — not a fixed number. The count auto
                          picks depends on the build, so read it from the child's own log
                          (<code>n_slots = …</code>); DPC's start line does not print it.
                          An explicit value is always sent — set 1 to serialize every request
                          through one slot.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="reasoning-effort-{i}">Reasoning effort (optional)</label>
                        <select
                          id="reasoning-effort-{i}"
                          value={editedConfig.providers[i].reasoning_effort ?? ''}
                          on:change={(e) => {
                            if (!editedConfig) return;
                            const v = (e.target as HTMLSelectElement).value;
                            if (v) {
                              editedConfig.providers[i].reasoning_effort = v;
                            } else {
                              delete editedConfig.providers[i].reasoning_effort;
                            }
                            editedConfig = editedConfig;
                          }}
                        >
                          <option value="">Not set — the model decides</option>
                          <option value="off">Off</option>
                          {#each effortOptions(effortWords, editedConfig.providers[i].alias, editedConfig.providers[i].reasoning_effort) as w}
                            <option value={w.value}>{w.label}</option>
                          {/each}
                        </select>
                        {#if effortWords[editedConfig.providers[i].alias]?.words}
                          <p class="help-text">
                            The level this alias asks for when neither the chat nor the agent
                            named one — the last say before the model's own default. Leave it
                            unset and nothing is sent, and the model applies its own default.
                            This model's chat template accepts
                            <code>{effortWords[editedConfig.providers[i].alias].words?.join(', ')}</code>
                            {#if effortWords[editedConfig.providers[i].alias].default}
                              and defaults to
                              <code>{effortWords[editedConfig.providers[i].alias].default}</code>
                            {/if}
                            — read from the model file, and the list above offers exactly
                            those. A level that arrives from somewhere else on the shared
                            scale — a chat header, an agent's own setting — is folded onto
                            the nearest rung this model has, or dropped with a warning when
                            it has none.
                          </p>
                        {:else if effortWords[editedConfig.providers[i].alias]?.error}
                          <p class="help-text warn">
                            The effort words were not read from this model's chat template
                            ({effortWords[editedConfig.providers[i].alias].error}).
                            The list above is the shared scale, and the provider folds it onto
                            whatever its model can do (leave unset and nothing is sent, so the
                            model applies its own default).
                          </p>
                        {:else}
                          <p class="help-text">
                            The effort words are read from this model's chat template once the
                            alias is saved; until then the list above is the shared scale.
                          </p>
                        {/if}
                      </div>

                      <div class="form-group">
                        <label for="reasoning-budget-{i}">Reasoning budget (tokens, optional)</label>
                        <input
                          id="reasoning-budget-{i}"
                          type="number"
                          value={editedConfig.providers[i].reasoning_budget_tokens ?? ''}
                          on:input={(e) => {
                            if (!editedConfig) return;
                            const raw = (e.target as HTMLInputElement).value;
                            const n = parseInt(raw);
                            editedConfig.providers[i].reasoning_budget_tokens = raw === '' || isNaN(n) ? undefined : n;
                            editedConfig = editedConfig;
                          }}
                          placeholder="e.g. 10000"
                        />
                        <p class="help-text">
                          Caps thinking per request. Without it a model whose template defaults
                          to a high effort is unbounded — on deep context it can spend the whole
                          window thinking and answer nothing.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="llama-max-tokens-{i}">Max output tokens (max_tokens)</label>
                        <input
                          id="llama-max-tokens-{i}"
                          type="number"
                          min="1"
                          value={editedConfig.providers[i].max_tokens ?? ''}
                          on:input={(e) => setNum(i, 'max_tokens', (e.target as HTMLInputElement).value)}
                          placeholder="default 8192"
                        />
                        <p class="help-text">
                          The output window each request carries: thinking and answer share it.
                          Empty uses 8192. The reasoning budget above is capped at
                          max_tokens − 2048, so the answer always keeps that much room. Not a
                          flag the child is started with — changing it does not reload the model.
                        </p>
                      </div>

                      <details class="supervisor-flags">
                        <summary>Supervisor flags — the rest of what the child is started with</summary>
                        <p class="help-text">
                          Every field here is optional and every one of them means the same
                          thing when left empty: <strong>the supervisor's own default is
                          used</strong>. Clearing a field removes it from the alias rather than
                          writing a zero — an explicit 0 and an absent key are different
                          instructions to the child.
                        </p>

                        <div class="form-group">
                          <label for="spec-type-{i}">Speculative decoding</label>
                          <select
                            id="spec-type-{i}"
                            value={editedConfig.providers[i].spec_type ?? ''}
                            on:change={(e) => setStr(i, 'spec_type', (e.target as HTMLSelectElement).value)}
                          >
                            <!-- The eleven values `--spec-type` accepts on the pin, with the
                                 same honesty the KV menu above got. A name in the parser's
                                 list is not a working implementation, and every label here says
                                 how far each one has actually been taken on this machine. The
                                 list was read off b10472's own --help on 2026-08-22; the value
                                 list is character-identical on b10809, re-read 2026-09-09, so
                                 the menu still matches the binary. -->
                            <option value="">default (draft-mtp)</option>
                            <option value="none">none — plain decoding</option>
                            <option value="draft-mtp">draft-mtp — head inside the GGUF, needs a model that ships one</option>
                            <option value="draft-dflash">draft-dflash — this is DFlash2; may not work beside an mmproj</option>
                            <option value="draft-eagle3">draft-eagle3 — needs a drafter file</option>
                            <option value="draft-simple">draft-simple — needs a drafter file</option>
                            <option value="draft-dspark">draft-dspark — needs a drafter file</option>
                            <option value="ngram-simple">ngram-simple — no drafter file</option>
                            <option value="ngram-cache">ngram-cache — no drafter file</option>
                            <option value="ngram-map-k">ngram-map-k — no drafter file</option>
                            <option value="ngram-map-k4v">ngram-map-k4v — no drafter file</option>
                            <option value="ngram-mod">ngram-mod — no drafter file</option>
                          </select>
                          <p class="help-text">
                            <code>draft-mtp</code> needs nothing else when the model ships the
                            head inside its GGUF. Everything beginning <code>draft-</code> other
                            than that needs a separate drafter file, named through
                            <code>--spec-draft-model</code> in Extra flags below. A drafter beside
                            an mmproj has been seen to break requests that carry an image on some
                            builds, so try an image request before relying on it.
                            <br />
                            <code>draft-dflash</code> is DFlash2 (upstream never put the 2 in the
                            value name); prefer a text-only alias for it. The parser accepting a
                            value is not evidence that the path works — the same trap the KV menu
                            above documents. Compare speeds by the child's
                            <code>mean len</code> on your own prompts.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="spec-n-max-{i}">Draft tokens per step (spec_draft_n_max)</label>
                          <input
                            id="spec-n-max-{i}"
                            type="number"
                            min="1"
                            value={editedConfig.providers[i].spec_draft_n_max ?? ''}
                            on:input={(e) => setNum(i, 'spec_draft_n_max', (e.target as HTMLInputElement).value)}
                            placeholder="default 3"
                          />
                          <p class="help-text">
                            How many tokens the drafter proposes before the model verifies.
                            Higher is not automatically worse: acceptance <em>ratio</em> falls
                            with it while accepted <em>length</em> — which is what throughput
                            follows — can still rise. Judge it by the child's
                            <code>mean len</code>, not by <code>draft acceptance</code>.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="ngl-{i}">GPU layers (n_gpu_layers)</label>
                          <input
                            id="ngl-{i}"
                            type="number"
                            value={editedConfig.providers[i].n_gpu_layers ?? ''}
                            on:input={(e) => setNum(i, 'n_gpu_layers', (e.target as HTMLInputElement).value)}
                            placeholder="default 999 (all)"
                          />
                          <p class="help-text">
                            999 puts every layer on the card, which is normally the fastest
                            setting for prefill. Lower it only for a card that cannot hold
                            the whole model — a partial split disables fused kernels on the
                            layers that land on the CPU side.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="flash-attn-{i}">Flash attention</label>
                          <select
                            id="flash-attn-{i}"
                            value={editedConfig.providers[i].flash_attn === undefined ? '' : String(editedConfig.providers[i].flash_attn)}
                            on:change={(e) => setBool(i, 'flash_attn', (e.target as HTMLSelectElement).value)}
                          >
                            <option value="">default (auto — the binary decides)</option>
                            <option value="true">on</option>
                            <option value="false">off</option>
                          </select>
                          <p class="help-text">
                            Passed as <code>--flash-attn on|off</code>. The binary's own default
                            is <code>auto</code>, not off, which is what leaving this empty
                            gives you. With a quantised KV type (q8_0, q4_0) auto resolves to on,
                            and «off» makes the server refuse to start. Its kernels exist only
                            for some KV types; with a type they do not cover, attention falls
                            back to the CPU and prefill collapses. Change one thing at a time and
                            read the child's <code>prompt processing</code> rate afterwards.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="kv-unified-{i}">Unified KV pool</label>
                          <select
                            id="kv-unified-{i}"
                            value={editedConfig.providers[i].kv_unified === undefined ? '' : String(editedConfig.providers[i].kv_unified)}
                            on:change={(e) => setBool(i, 'kv_unified', (e.target as HTMLSelectElement).value)}
                          >
                            <option value="">default (on)</option>
                            <option value="true">on — one pool shared by all slots</option>
                            <option value="false">off — the pool is split per slot</option>
                          </select>
                          <p class="help-text">
                            Only changes anything above one slot: at a single slot unified and
                            split are the same pool. Sent as <code>--kv-unified</code> or
                            <code>--no-kv-unified</code>, always — the binary's own default is
                            conditional («enabled if number of slots is auto»), so saying
                            nothing means one thing with <code>-np</code> set and the opposite
                            without it.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="ctx-checkpoints-{i}">Context checkpoints per slot</label>
                          <input
                            id="ctx-checkpoints-{i}"
                            type="number"
                            min="0"
                            value={editedConfig.providers[i].ctx_checkpoints ?? ''}
                            on:input={(e) => setNum(i, 'ctx_checkpoints', (e.target as HTMLInputElement).value)}
                            placeholder="default 32 (the build's)"
                          />
                          <p class="help-text">
                            A checkpoint snapshots the recurrent state, and its size grows with
                            depth (the child's log prints each one's size). So the count decides
                            how many parked conversations fit rather than whether resuming works
                            at all.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="checkpoint-step-{i}">Minimum tokens between checkpoints</label>
                          <input
                            id="checkpoint-step-{i}"
                            type="number"
                            min="0"
                            value={editedConfig.providers[i].checkpoint_min_step ?? ''}
                            on:input={(e) => setNum(i, 'checkpoint_min_step', (e.target as HTMLInputElement).value)}
                            placeholder="default 8192 (the build's)"
                          />
                          <p class="help-text">
                            Read together with the count above: spacing times count is how far
                            back the child can resume from.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="cache-ram-{i}">Host prompt cache, MiB (cache_ram_mib)</label>
                          <input
                            id="cache-ram-{i}"
                            type="number"
                            min="0"
                            value={editedConfig.providers[i].cache_ram_mib ?? ''}
                            on:input={(e) => setNum(i, 'cache_ram_mib', (e.target as HTMLInputElement).value)}
                            placeholder="empty = the build's 8192"
                          />
                          <p class="help-text">
                            System RAM, <strong>not</strong> VRAM — it holds whole conversations
                            outside the card so a returning slot need not re-read its prompt.
                            Raising it costs nothing on the GPU.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="vram-overhead-{i}">VRAM overhead, MiB (vram_overhead_mib)</label>
                          <input
                            id="vram-overhead-{i}"
                            type="number"
                            min="0"
                            value={editedConfig.providers[i].vram_overhead_mib ?? ''}
                            on:input={(e) => setNum(i, 'vram_overhead_mib', (e.target as HTMLInputElement).value)}
                            placeholder="empty — use the measured default"
                          />
                          <p class="help-text">
                            What a loaded context costs on the card <strong>beyond</strong> the
                            weights and the attention KV: compute buffers, a draft context if
                            the model has an MTP head, the recurrent state of hybrid blocks,
                            the CUDA context. The admission arithmetic adds it before deciding
                            whether a KV rung fits, so a wrong figure either refuses a
                            configuration that would have run or admits one that does not.
                            Empty uses a default measured on one model at the default pool —
                            every term in that sum depends on the model, so a different one
                            should carry its own. The arithmetic counts only the GGUF path's weights, so
                            an mmproj and its buffers are not in it — add them here. Measure it:
                            load, read the process's VRAM, subtract weights and KV. The start line prints which figure
                            was used and whether it came from here. It is not a flag the child is
                            started with, so a running server keeps the figure it began
                            with until it next starts.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="slot-save-{i}">{KV_SNAPSHOTS_FOLDER_LABEL}</label>
                          <div class="path-row">
                            <input
                              id="slot-save-{i}"
                              type="text"
                              value={editedConfig.providers[i].slot_save_path ?? ''}
                              on:change={(e) => setStr(i, 'slot_save_path', e.currentTarget.value.trim())}
                              placeholder="off — empty"
                            />
                            {#if canBrowse}
                              <button type="button" class="btn btn-browse" on:click={() => pickKvSnapshotsFolder(i)}
                                title="Pick the KV snapshots folder">Browse…</button>
                            {/if}
                          </div>
                          {@render kvSnapshotExtras(i, editedConfig.providers[i].slot_save_path,
                            editedConfig.providers[i].kv_snapshot_ttl_s, editedConfig.providers[i].kv_snapshot_max_gib)}
                        </div>

                        <div class="form-group">
                          <label for="binary-path-{i}">llama-server binary (overrides the pin)</label>
                          <div class="path-row">
                            <input
                              id="binary-path-{i}"
                              type="text"
                              value={editedConfig.providers[i].binary_path ?? ''}
                              on:input={(e) => setStr(i, 'binary_path', (e.target as HTMLInputElement).value)}
                              placeholder="empty = the ADR-040 pinned build"
                            />
                            {#if canBrowse}
                              <button
                                type="button"
                                class="btn btn-browse"
                                on:click={() => pickBinaryPath(i)}
                                title="Pick a llama-server executable from disk"
                              >Browse…</button>
                            {/if}
                          </div>
                          <p class="help-text warn">
                            Empty is the right answer almost always: the pin is fetched and
                            hash-verified, a hand-picked build is neither. Set it only to test a
                            build the pin does not contain, and set it back afterwards. A path
                            that names no file is refused loudly rather than falling back.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="jinja-{i}">Jinja chat template</label>
                          <select
                            id="jinja-{i}"
                            value={editedConfig.providers[i].jinja === undefined ? '' : String(editedConfig.providers[i].jinja)}
                            on:change={(e) => setBool(i, 'jinja', (e.target as HTMLSelectElement).value)}
                          >
                            <option value="">default (on)</option>
                            <option value="true">on</option>
                            <option value="false">off</option>
                          </select>
                          <p class="help-text">
                            Uses the template baked into the GGUF. Off falls back to the
                            server's built-in formatting, which for most modern models is the
                            wrong one — turn it off only if the model ships no template. Sent as
                            <code>--jinja</code> or <code>--no-jinja</code>, always: the binary
                            ships jinja <em>enabled</em>, so silence would mean on.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="start-timeout-{i}">Start timeout, seconds</label>
                          <input
                            id="start-timeout-{i}"
                            type="number"
                            min="1"
                            value={editedConfig.providers[i].start_timeout_s ?? ''}
                            on:input={(e) => setNum(i, 'start_timeout_s', (e.target as HTMLInputElement).value, true)}
                            placeholder="default 300"
                          />
                          <p class="help-text">
                            How long the supervisor waits for the child to answer /health before
                            giving up with the child's last log lines attached. A very large
                            model on a cold disk can need more than 300 s.
                            <br />
                            One of two fields here (with VRAM overhead) that do <strong>not</strong>
                            restart the child:
                            it is not part of the command line, so a save that changes nothing
                            else keeps the running model loaded. The new value is still recorded
                            and applies to the next start — you simply do not pay a re-load to
                            set it.
                          </p>
                        </div>

                        <div class="form-group">
                          <label for="extra-args-{i}">Extra flags (one token per line)</label>
                          <textarea
                            id="extra-args-{i}"
                            rows="4"
                            value={(editedConfig.providers[i].extra_args ?? []).join('\n')}
                            on:input={(e) => setExtraArgs(i, (e.target as HTMLTextAreaElement).value)}
                            placeholder={'--spec-draft-model\nD:\\models\\drafter.gguf\n--spec-draft-ngl\n999'}
                          ></textarea>
                          <p class="help-text warn">
                            Appended to the command line last, verbatim and unchecked. One token
                            per line — a flag and its value are separate lines, which is what
                            keeps a path containing spaces in one piece. Anything the child
                            rejects makes it exit before becoming healthy, and the supervisor
                            reports that with the child's own last lines. They come after every field
                            above, so a flag that also has its own field reaches the child twice (both
                            copies are in the args); which copy it honours is not measured. Leave this
                            empty and use the field instead of repeating a flag here.
                          </p>
                        </div>
                      </details>
                    {/if}

                    {#if editedConfig.providers[i].type === 'strata'}
                      {@const sp = editedConfig.providers[i]}
                      {@const insp = strataInspect[i]}
                      {#if originalAliases.get(i)}
                        {@render strataStatus(originalAliases.get(i) ?? '')}
                      {/if}

                      <div class="form-group">
                        <label for="strata-install-{i}">Strata folder</label>
                        <div class="path-row">
                          <input
                            id="strata-install-{i}"
                            type="text"
                            value={sp.strata_install_dir ?? ''}
                            on:change={(e) => setStrataPath(i, 'strata_install_dir', e.currentTarget.value)}
                            placeholder="Optional: your own Strata clone (serve/server.py, .venv); empty = DPC's install"
                          />
                          {#if canBrowse}
                            <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, 'strata_install_dir')}
                              title="Pick the Strata folder">Browse…</button>
                          {/if}
                        </div>
                        <p class="help-text">
                          Optional. Empty: DPC fetches the Strata release it is pinned to into
                          <code>~/.dpc/bin/strata/</code> on the first start and runs its launcher; the base
                          config below must then be an absolute path. Set: that checkout wins — it installs and
                          updates through its own START-HERE.bat / UPDATE.bat, and DPC runs the venv's python
                          with <code>serve/server.py --engine strata</code> from it. Either way DPC writes its
                          own start config under <code>~/.dpc/strata/</code>, never into the Strata folder.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="strata-base-{i}">Base config</label>
                        <div class="path-row">
                          <input
                            id="strata-base-{i}"
                            type="text"
                            value={sp.strata_base_config ?? ''}
                            on:change={(e) => setStrataPath(i, 'strata_base_config', e.currentTarget.value)}
                            placeholder="strata-<model>.json (absolute; relative only to a set Strata folder)"
                          />
                          {#if canBrowse}
                            <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, 'strata_base_config')}
                              title="Pick a Strata run config">Browse…</button>
                          {/if}
                        </div>
                        {#if insp?.loading}
                          <p class="help-text">Reading the base config…</p>
                        {:else if insp?.error}
                          <p class="help-text warn">{insp.error}</p>
                        {:else if insp?.path}
                          <p class="help-text success">
                            Read {insp.path}{insp.model_name ? ` — model ${insp.model_name}` : ''}. Its values show
                            as placeholders below; a field left empty keeps them.
                          </p>
                          {#if insp.missing_files?.length}
                            <p class="help-text warn">The base config names files that are not on disk: {insp.missing_files.join(', ')}</p>
                          {/if}
                        {/if}
                        <p class="help-text">
                          An existing Strata run config, the template of every start: the engine, tokenizer and
                          flags come from it, and the fields below override it. Strata's own page edits that file
                          for its own starts; DPC only reads it.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="strata-engine-backend-{i}">Engine backend</label>
                        <select id="strata-engine-backend-{i}" value={sp.strata_engine_backend ?? ''}
                          disabled={!!sp.strata_install_dir}
                          on:change={(e) => setStrataEngineBackend(i, e.currentTarget.value)}>
                          {#each engineBackendOptions(engineStatus?.engine_backends, sp.strata_engine_backend) as o}
                            <option value={o.value}>{o.label}</option>
                          {/each}
                        </select>
                        {#if sp.strata_install_dir}
                          <p class="help-text">{ENGINE_BACKEND_OWN_FOLDER}</p>
                        {:else}
                          <p class="help-text">{ENGINE_BACKEND_HELP}</p>
                        {/if}
                      </div>

                      <div class="form-group">
                        <label for="strata-loop-adapter-{i}">{LOOP_ADAPTER_LABEL}</label>
                        <div class="path-row">
                          <input
                            id="strata-loop-adapter-{i}"
                            type="text"
                            value={sp.strata_loop_adapter ?? ''}
                            on:change={(e) => setStrataPath(i, 'strata_loop_adapter', e.currentTarget.value)}
                            placeholder="looped-adapter.safetensors (empty = none)"
                          />
                          {#if canBrowse}
                            <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, 'strata_loop_adapter')}
                              title="Pick the looped adapter">Browse…</button>
                          {/if}
                        </div>
                        <p class="help-text">{LOOP_ADAPTER_HELP}</p>
                      </div>

                      <div class="form-group">
                        <label for="strata-loop-passes-{i}">{LOOP_PASSES_LABEL}</label>
                        <input
                          id="strata-loop-passes-{i}"
                          type="number"
                          min="2"
                          max="8"
                          step="1"
                          value={sp.strata_loop_passes ?? ''}
                          disabled={!sp.strata_loop_adapter && sp.strata_loop_passes == null}
                          on:input={(e) => setNum(i, 'strata_loop_passes', e.currentTarget.value)}
                          placeholder="default 2"
                        />
                        <p class="help-text">{LOOP_PASSES_HELP}</p>
                        {#if loopExtraArgsNote(sp.extra_args)}
                          <p class="help-text warn">{loopExtraArgsNote(sp.extra_args)}</p>
                        {/if}
                      </div>

                      <h4 class="strata-subhead">Model files (paths chosen directly)</h4>
                      {#each STRATA_FILE_FIELDS as f}
                        <div class="form-group">
                          <label for="strata-{f.key}-{i}">{f.label}</label>
                          <div class="path-row">
                            <input
                              id="strata-{f.key}-{i}"
                              type="text"
                              value={(sp as any)[f.key] ?? ''}
                              on:change={(e) => setStrataPath(i, f.key, e.currentTarget.value)}
                              placeholder={basePlaceholder(strataBase(strataInspect, i, f.key), 'not in the base config')}
                            />
                            {#if canBrowse}
                              <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, f.key)}
                                title="Pick from disk">Browse…</button>
                            {/if}
                          </div>
                          <p class="help-text">{f.hint}</p>
                        </div>
                      {/each}

                      <div class="form-group">
                        <label for="strata-vision-{i}">Vision</label>
                        <select id="strata-vision-{i}" value={strataTriValue(sp.vision)}
                          on:change={(e) => setBool(i, 'vision', e.currentTarget.value)}>
                          <option value="">Base config ({strataBase(strataInspect, i, 'vision') === undefined ? '?' : strataBase(strataInspect, i, 'vision') ? 'on' : 'off'})</option>
                          <option value="true">On</option>
                          <option value="false">Off</option>
                        </select>
                        <div class="path-row">
                          <input
                            id="strata-mmproj-{i}"
                            type="text"
                            value={sp.mmproj ?? ''}
                            on:change={(e) => setStrataPath(i, 'mmproj', e.currentTarget.value)}
                            placeholder={basePlaceholder(strataBase(strataInspect, i, 'mmproj'), 'mmproj .gguf (vision projector)')}
                            aria-label="mmproj (vision projector)"
                          />
                          {#if canBrowse}
                            <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, 'mmproj')}
                              title="Pick the projector file">Browse…</button>
                          {/if}
                        </div>
                        <p class="help-text">
                          The projector goes into the base config's "vision" block, which also names
                          strata-vision.exe; without that block vision cannot be turned on here. Whether this
                          alias takes images is read from the running launcher, not from this field.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="strata-reader-{i}">Picture reader</label>
                        <select id="strata-reader-{i}" value={pictureReaderSelectValue(sp.vision_elastic)}
                          on:change={(e) => setStrataPictureReader(i, e.currentTarget.value)}>
                          {#each PICTURE_READER_OPTIONS as o}
                            <option value={o.value}>{o.label}</option>
                          {/each}
                        </select>
                        <p class="help-text">{pictureReaderHelp(strataBase(strataInspect, i, 'vision_elastic'))}</p>
                      </div>

                      <div class="form-group">
                        <label for="strata-cvec-{i}">Control vector</label>
                        <select id="strata-cvec-{i}" value={strataTriValue(sp.control_vector)}
                          on:change={(e) => setBool(i, 'control_vector', e.currentTarget.value)}>
                          <option value="">Base config ({strataBase(strataInspect, i, 'control_vector') === undefined ? '?' : strataBase(strataInspect, i, 'control_vector') ? 'on' : 'off'})</option>
                          <option value="true">On</option>
                          <option value="false">Off (drops every --control-vector / --cvec flag)</option>
                        </select>
                        <div class="path-row">
                          <input
                            id="strata-cvec-file-{i}"
                            type="text"
                            value={sp.control_vector_file ?? ''}
                            on:change={(e) => setStrataPath(i, 'control_vector_file', e.currentTarget.value)}
                            placeholder={basePlaceholder(strataBase(strataInspect, i, 'control_vector_file'), 'control vector .gguf')}
                            aria-label="Control vector file"
                          />
                          {#if canBrowse}
                            <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, 'control_vector_file')}
                              title="Pick the control vector">Browse…</button>
                          {/if}
                        </div>
                        <p class="help-text">
                          Replaces only the file of <code>--control-vector-scaled &lt;file&gt;:&lt;scale&gt;</code>;
                          the scale{insp?.control_vector_scale ? ` (${insp.control_vector_scale})` : ''}, layer range and
                          mode stay the base config's. Strata applies it in project mode (removes the direction),
                          llama.cpp only adds — the same vector gives different output on the two engines.
                        </p>
                      </div>

                      <h4 class="strata-subhead">Conversation cache and windows</h4>
                      <div class="form-group strata-pair">
                        <div>
                          <label for="strata-cc-mib-{i}">Cache budget, MiB (--conversation-cache-mib)</label>
                          <input
                            id="strata-cc-mib-{i}"
                            type="number"
                            min="1"
                            step="1024"
                            value={sp.conversation_cache_mib ?? ''}
                            on:input={(e) => setNum(i, 'conversation_cache_mib', e.currentTarget.value)}
                            placeholder={strataBase(strataInspect, i, 'conversation_cache_mib') != null
                              ? `required — the base config's ${strataBase(strataInspect, i, 'conversation_cache_mib')} is not used` : 'required, no default'}
                          />
                        </div>
                        <div>
                          <label for="strata-cc-slots-{i}">Conversations (--conversation-cache-slots)</label>
                          <input
                            id="strata-cc-slots-{i}"
                            type="number"
                            min="1"
                            step="1"
                            value={sp.conversation_cache_slots ?? ''}
                            on:input={(e) => setNum(i, 'conversation_cache_slots', e.currentTarget.value)}
                            placeholder={basePlaceholder(strataBase(strataInspect, i, 'conversation_cache_slots'), 'engine default')}
                          />
                        </div>
                      </div>
                      {#if sp.conversation_cache_mib == null}
                        <p class="help-text warn">Required: the provider refuses to start without a budget.</p>
                      {/if}
                      <p class="help-text">
                        Host RAM the launcher parks whole conversations in, so a returning one is restored instead
                        of re-read. The budget is bounded by the <strong>Windows commit limit (RAM + page
                        file)</strong>, not by RAM alone: Strata takes most of it right after load and can exit with
                        an NTSTATUS code and no message when a park pushes past it. More conversations need a
                        larger page file. The pair here is <strong>a measurement on this machine</strong>, not a
                        default — there is none.
                        Re-measure after changing the page file, the model or the server window.
                        <br />Now: {freeCommitLine(engineStatus ? engineStatus.free_commit : undefined)}.
                      </p>

                      <div class="form-group strata-pair">
                        {#each STRATA_CACHE_ADMISSION as spec (spec.key)}
                          <div>
                            <label for="strata-{spec.key}-{i}">{spec.label} ({spec.flag})</label>
                            <input
                              id="strata-{spec.key}-{i}"
                              type="number"
                              min="0"
                              max={spec.max}
                              step="1"
                              value={sp[spec.key] ?? ''}
                              on:input={(e) => setNum(i, spec.key, e.currentTarget.value)}
                              placeholder={admissionPlaceholder(spec, strataBase(strataInspect, i, spec.key))}
                            />
                            <p class="help-text">{spec.help} Strata default {spec.strataDefault}.</p>
                          </div>
                        {/each}
                      </div>
                      <p class="help-text">
                        Which conversations the cache admits. Every start writes all three into its start config —
                        Strata's default when a field is empty — so the value the engine parks by is always named
                        here and in the start log line.
                      </p>

                      <div class="form-group strata-pair">
                        <div>
                          <label for="strata-resident-gib-{i}">Resident budget, GiB (--resident-budget-gib)</label>
                          <input
                            id="strata-resident-gib-{i}"
                            type="number"
                            min="0.5"
                            step="1"
                            value={sp.resident_budget_gib ?? ''}
                            on:input={(e) => setNum(i, 'resident_budget_gib', e.currentTarget.value, true)}
                            placeholder={basePlaceholder(strataBase(strataInspect, i, 'resident_budget_gib'), 'not in the base config')}
                          />
                          {#if residentBudgetError(sp.resident_budget_gib)}
                            <p class="help-text warn">{residentBudgetError(sp.resident_budget_gib)}</p>
                          {/if}
                          <p class="help-text">Host RAM the engine may pin for the experts the card does not hold.</p>
                        </div>
                        <div>
                          <label for="strata-vram-reserve-{i}">VRAM reserve, MiB (--vram-reserve-mib)</label>
                          <input
                            id="strata-vram-reserve-{i}"
                            type="number"
                            min="0"
                            step="256"
                            value={sp.vram_reserve_mib ?? ''}
                            on:input={(e) => setStrataVramReserve(i, e.currentTarget.value)}
                            placeholder={strataVramReservePlaceholder(strataInspect, i)}
                          />
                          <p class="help-text">
                            VRAM left free for the desktop and other programs. Empty: the placeholder is the value
                            the next start sends.
                          </p>
                        </div>
                      </div>

                      <div class="form-group">
                        <label for="strata-spill-mib-{i}">{SSD_TIER_LABEL}</label>
                        <input
                          id="strata-spill-mib-{i}"
                          type="number"
                          min="0"
                          step="1024"
                          value={sp.conversation_spill_mib ?? ''}
                          on:input={(e) => setNum(i, 'conversation_spill_mib', e.currentTarget.value)}
                          placeholder="0 = off"
                        />
                        {#if ssdTierExtraArgsNote(sp.extra_args)}
                          <p class="help-text warn">{ssdTierExtraArgsNote(sp.extra_args)}</p>
                        {/if}
                        <p class="help-text">{SSD_TIER_HINT}</p>
                      </div>

                      <div class="form-group">
                        <label for="strata-maxctx-{i}">Server window, tokens (--max-context)</label>
                        <input
                          id="strata-maxctx-{i}"
                          type="number"
                          min="4096"
                          step="4096"
                          value={sp.max_context ?? ''}
                          on:input={(e) => setNum(i, 'max_context', e.currentTarget.value)}
                          placeholder={basePlaceholder(strataBase(strataInspect, i, 'max_context'), 'engine default')}
                        />
                        <p class="help-text">
                          The most the <strong>server</strong> holds for one conversation. The agent's window is
                          «Context Window» below, a separate field nothing derives from this one.
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="strata-slot-save-{i}">{KV_SNAPSHOTS_FOLDER_LABEL}</label>
                        <div class="path-row">
                          <input
                            id="strata-slot-save-{i}"
                            type="text"
                            value={sp.slot_save_path ?? ''}
                            on:change={(e) => setStrataPath(i, 'slot_save_path', e.currentTarget.value)}
                            placeholder={basePlaceholder(strataBase(strataInspect, i, 'slot_save_path'), 'off — empty')}
                          />
                          {#if canBrowse}
                            <button type="button" class="btn btn-browse" on:click={() => pickStrataPath(i, 'slot_save_path')}
                              title="Pick the KV snapshots folder">Browse…</button>
                          {/if}
                        </div>
                        {@render kvSnapshotExtras(i, sp.slot_save_path,
                          sp.kv_snapshot_ttl_s, sp.kv_snapshot_max_gib)}
                      </div>

                      <div class="form-group">
                        <label for="strata-reasoning-effort-{i}">Reasoning effort (optional)</label>
                        <select
                          id="strata-reasoning-effort-{i}"
                          value={sp.reasoning_effort ?? ''}
                          on:change={(e) => setStr(i, 'reasoning_effort', e.currentTarget.value)}
                        >
                          <option value="">{effortWords[editedConfig.providers[i].alias]?.default
                            ? "Not set — the chat template's default is sent"
                            : 'Not set — no word is sent'}</option>
                          <option value="off">Off</option>
                          {#each strataEffortOptions(effortWords, editedConfig.providers[i].alias, sp.reasoning_effort) as w}
                            <option value={w.value}>{w.label}</option>
                          {/each}
                        </select>
                        {#if effortWords[editedConfig.providers[i].alias]?.words}
                          <p class="help-text">
                            The level this alias asks for when neither the chat nor the agent named one.
                            This model's chat template accepts
                            <code>{effortWords[editedConfig.providers[i].alias].words?.join(', ')}</code>
                            {#if effortWords[editedConfig.providers[i].alias].default}
                              and defaults to <code>{effortWords[editedConfig.providers[i].alias].default}</code>
                            {/if}
                            — read from the template, and the list above offers exactly those.
                            {#if effortWords[editedConfig.providers[i].alias].default}
                              Unset sends the template's default;
                            {:else}
                              The template names no default DPC can read, so unset sends no word and Strata fills
                              the call from its own shared settings;
                            {/if}
                            a word the template refuses is refused on save.
                          </p>
                        {:else if effortWords[editedConfig.providers[i].alias]?.error}
                          <p class="help-text warn">
                            The effort words were not read from this model's chat template
                            ({effortWords[editedConfig.providers[i].alias].error}).
                            No list is offered, and a call that names no word, or one the model refuses, goes
                            out with no word: Strata then fills it from its own shared settings.
                          </p>
                        {:else}
                          <p class="help-text">
                            The effort words are read from this model's chat template once the
                            alias is saved.
                          </p>
                        {/if}
                      </div>

                      <div class="form-group">
                        <label for="strata-max-tokens-{i}">Max output tokens (max_tokens)</label>
                        <input
                          id="strata-max-tokens-{i}"
                          type="number"
                          min="1"
                          value={sp.max_tokens ?? ''}
                          on:input={(e) => setNum(i, 'max_tokens', e.currentTarget.value)}
                          placeholder="default 8192"
                        />
                        <p class="help-text">
                          The output window each request carries: thinking and answer share it. Empty sends
                          8192. Only a plain or image call can name its own ceiling; chat streams and agent rounds
                          always use this one. Not a flag Strata is started with — changing it does not restart
                          the engine.
                        </p>
                      </div>

                      <details class="supervisor-flags">
                        <summary>Model parameters (Strata's own settings page)</summary>
                        <p class="help-text">
                          The keys Strata's page edits, written into DPC's start config and used from the next start.
                          Empty leaves the base config's value, or Strata's default when it has none. DPC's own
                          requests always carry a temperature (Temperature below, 1.0 when unset), so
                          <code>sampling.temperature</code> only reaches requests that send none, such as those from
                          Strata's own page.
                        </p>
                        {#each STRATA_PARAMS_LISTED as spec}
                          {@const current = sp.model_params?.[spec.key]}
                          {@const fromBase = insp?.model_params?.[spec.key]}
                          <div class="form-group">
                            <label for="strata-param-{spec.key}-{i}"><code>{spec.key}</code></label>
                            {#if spec.kind === 'bool' || spec.kind === 'enum'}
                              <select
                                id="strata-param-{spec.key}-{i}"
                                value={modelParamText(current)}
                                on:change={(e) => setStrataParam(i, spec, e.currentTarget.value)}
                              >
                                <option value="">{basePlaceholder(fromBase, 'Strata default')}</option>
                                {#each (spec.kind === 'bool' ? ['true', 'false'] : spec.choices ?? []) as choice}
                                  <option value={choice}>{choice}</option>
                                {/each}
                              </select>
                            {:else}
                              <input
                                id="strata-param-{spec.key}-{i}"
                                type={spec.kind === 'names' ? 'text' : 'number'}
                                min={spec.min}
                                max={spec.max}
                                step={spec.step}
                                value={modelParamText(current)}
                                on:input={(e) => setStrataParam(i, spec, e.currentTarget.value)}
                                placeholder={basePlaceholder(fromBase, 'Strata default')}
                              />
                            {/if}
                            {#if strataParamErrors[`${i}:${spec.key}`]}
                              <p class="help-text warn">{strataParamErrors[`${i}:${spec.key}`]}</p>
                            {/if}
                            <p class="help-text">{spec.help}</p>
                          </div>
                          {#if spec.key === 'mtp'}
                            <div class="form-group">
                              <label for="strata-drafting-{i}">Drafter (<code>drafting</code>)</label>
                              <select id="strata-drafting-{i}" value={draftingSelectValue(sp.drafting)}
                                on:change={(e) => setStrataDrafting(i, e.currentTarget.value)}>
                                {#each STRATA_DRAFTING_CHOICES as choice}
                                  <option value={choice}>{choice === 'auto' ? DRAFTING_AUTO_LABEL : choice}</option>
                                {/each}
                              </select>
                              <p class="help-text">{draftingHelp(strataBase(strataInspect, i, 'drafting'))}</p>
                            </div>
                          {/if}
                        {/each}
                      </details>

                      <details class="supervisor-flags">
                        <summary>Extra flags</summary>
                        <div class="form-group">
                          <label for="strata-extra-{i}">Extra engine flags (one token per line)</label>
                          <textarea
                            id="strata-extra-{i}"
                            rows="4"
                            value={(sp.extra_args ?? []).join('\n')}
                            on:input={(e) => setExtraArgs(i, e.currentTarget.value)}
                            placeholder={'--spec\n4'}
                          ></textarea>
                          <p class="help-text warn">
                            Appended to the start config's engine "args" last, verbatim and unchecked; every flag
                            without a field here goes this way. One token per line. They come after every field
                            above, so a flag that also has its own field reaches the engine twice (both copies
                            are in the args); which copy the engine honours is not measured. Leave this empty
                            and use the field instead of repeating a flag here.
                          </p>
                        </div>
                      </details>
                    {/if}

                    {#if editedConfig.providers[i].type === 'openai_compatible'}
                      <div class="form-group">
                        <label for="base-url-{i}">Base URL</label>
                        <input
                          id="base-url-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].base_url}
                          placeholder="https://api.openai.com/v1"
                        />
                      </div>

                      <div class="form-group">
                        <strong class="form-label">API Key Source</strong>
                        <div class="radio-group">
                          <label>
                            <input
                              type="radio"
                              name="key-{i}"
                              checked={!!editedConfig.providers[i].api_key_env}
                              on:change={() => switchToEnv(i)}
                            />
                            Environment Variable (Recommended)
                          </label>
                          <label>
                            <input
                              type="radio"
                              name="key-{i}"
                              checked={!!editedConfig.providers[i].api_key}
                              on:change={() => switchToPlaintext(i)}
                            />
                            Plaintext (Local providers only)
                          </label>
                        </div>

                        {#if editedConfig.providers[i].api_key_env}
                          <input
                            type="text"
                            bind:value={editedConfig.providers[i].api_key_env}
                            placeholder="OPENAI_API_KEY"
                            autocomplete="off"
                          />
                          {#if looksLikeKey(editedConfig.providers[i].api_key_env)}
                            <p class="help-text warn">{KEY_IN_ENV_FIELD_HINT}</p>
                          {:else}
                            <p class="help-text">Set this environment variable before starting the service</p>
                          {/if}
                        {:else if editedConfig.providers[i].api_key !== undefined}
                          <form on:submit|preventDefault>
                            <input
                              type="password"
                              bind:value={editedConfig.providers[i].api_key}
                              placeholder="sk-..."
                              autocomplete="off"
                            />
                          </form>
                          <p class="help-text warn">⚠️ Stored in plaintext - only use for local providers</p>
                        {/if}
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'anthropic'}
                      <div class="form-group">
                        <label for="api-key-env-{i}">API Key Environment Variable</label>
                        <input
                          id="api-key-env-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].api_key_env}
                          placeholder="ANTHROPIC_API_KEY"
                          autocomplete="off"
                        />
                        {#if looksLikeKey(editedConfig.providers[i].api_key_env)}
                          <p class="help-text warn">{KEY_IN_ENV_FIELD_HINT}</p>
                        {:else}
                          <p class="help-text">Set this environment variable before starting the service</p>
                        {/if}
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'zai'}
                      <div class="form-group">
                        <label for="base-url-{i}">Base URL</label>
                        <input
                          id="base-url-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].base_url}
                          placeholder="https://api.z.ai/api/paas/v4"
                        />
                        <p class="help-text">
                          Prepaid pay-per-token platform endpoint. A GLM Coding Plan URL
                          (api/anthropic, api/coding/paas/v4, api/v1) is refused by the
                          backend: the subscription is licensed only to the vendor's own
                          list of supported tools, and this is not one of them.
                        </p>
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'deepseek'}
                      <div class="form-group">
                        <label for="base-url-{i}">Base URL</label>
                        <input
                          id="base-url-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].base_url}
                          placeholder="https://api.deepseek.com"
                        />
                        <p class="help-text">DeepSeek OpenAI-compatible endpoint</p>
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'neuraldeep'}
                      <div class="form-group">
                        <label for="base-url-{i}">Base URL</label>
                        <input
                          id="base-url-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].base_url}
                          placeholder="https://api.neuraldeep.ru/v1"
                        />
                        <p class="help-text">
                          NeuralDeep OpenAI-compatible gateway, billed in roubles. Prompts leave
                          this machine for the vendor's servers. Thinking off switches the model
                          to its -noreason variant where one exists.
                        </p>
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'zai' || editedConfig.providers[i].type === 'deepseek' || editedConfig.providers[i].type === 'neuraldeep'}
                      <div class="form-group">
                        <label for="api-key-env-{i}">API Key Environment Variable</label>
                        <input
                          id="api-key-env-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].api_key_env}
                          placeholder="ZAI_API_KEY"
                          autocomplete="off"
                        />
                        {#if looksLikeKey(editedConfig.providers[i].api_key_env)}
                          <p class="help-text warn">
                            {KEY_IN_ENV_FIELD_HINT}
                            <button
                              type="button"
                              class="btn-fetch"
                              on:click={() => {
                                const p = editedConfig?.providers[i];
                                if (!p) return;
                                p.api_key = (p.api_key_env || '').trim();
                                p.api_key_env = '';
                                editedConfig = editedConfig;
                              }}
                            >Move it there</button>
                          </p>
                        {:else}
                          <p class="help-text">Recommended: Store API key in environment variable</p>
                        {/if}
                      </div>

                      <div class="form-group">
                        <label for="api-key-{i}">API Key (plaintext, alternative)</label>
                        <form on:submit|preventDefault>
                          <input
                            id="api-key-{i}"
                            type="password"
                            bind:value={editedConfig.providers[i].api_key}
                            placeholder="Leave blank to use environment variable"
                            autocomplete="off"
                          />
                        </form>
                        <p class="help-text warn">⚠️ Not recommended: Stores key in config file</p>
                      </div>

                      <div class="form-group">
                        <label for="zai-max-tokens-{i}">Max Tokens (output)</label>
                        <input
                          id="zai-max-tokens-{i}"
                          type="number"
                          bind:value={editedConfig.providers[i].max_tokens}
                          placeholder="8192"
                        />
                        <p class="help-text">Max output tokens per response (model-dependent; GLM-5.x up to 131072)</p>
                      </div>

                      <div class="form-group">
                        <label for="zai-thinking-{i}">
                          <input
                            id="zai-thinking-{i}"
                            type="checkbox"
                            checked={editedConfig.providers[i].thinking?.enabled ?? false}
                            on:change={(e) => {
                              if (!editedConfig) return;
                              const p = editedConfig.providers[i];
                              if (!p.thinking) p.thinking = {};
                              p.thinking.enabled = (e.target as HTMLInputElement).checked;
                              editedConfig = editedConfig;
                            }}
                          />
                          Enable extended thinking
                        </label>
                      </div>

                      {#if editedConfig.providers[i].thinking?.enabled && editedConfig.providers[i].type !== 'neuraldeep'}
                        <div class="form-group">
                          <label for="zai-thinking-budget-{i}">Thinking Budget (tokens)</label>
                          <input
                            id="zai-thinking-budget-{i}"
                            type="number"
                            value={editedConfig.providers[i].thinking?.budget_tokens ?? ''}
                            on:input={(e) => {
                              if (!editedConfig) return;
                              const p = editedConfig.providers[i];
                              if (!p.thinking) p.thinking = {};
                              const v = (e.target as HTMLInputElement).value;
                              p.thinking.budget_tokens = v === '' ? undefined : parseInt(v);
                              editedConfig = editedConfig;
                            }}
                            placeholder="10000"
                          />
                          <p class="help-text">Reasoning budget; must be less than Max Tokens</p>
                        </div>
                      {/if}

                      <div class="form-group">
                        <label for="zai-top-p-{i}">Top P (optional)</label>
                        <input
                          id="zai-top-p-{i}"
                          type="number"
                          step="0.05"
                          min="0"
                          max="1"
                          bind:value={editedConfig.providers[i].top_p}
                          placeholder="e.g. 0.9"
                        />
                        <p class="help-text">Nucleus sampling; lower reduces language mixing</p>
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'local_whisper'}
                      <div class="form-group">
                        <label for="device-{i}">Device</label>
                        <select id="device-{i}" value={editedConfig.providers[i].device ?? 'auto'} on:change={(e) => setProviderField(i, 'device', e.currentTarget.value)}>
                          <option value="auto">Auto (detect best available)</option>
                          <option value="mlx">MLX (Apple Silicon - M1/M2/M3/M4)</option>
                          <option value="cuda">CUDA (NVIDIA GPU)</option>
                          <option value="mps">MPS (macOS Metal)</option>
                          <option value="cpu">CPU</option>
                        </select>
                        <p class="help-text">GPU recommended for fast transcription (~10-15x real-time)</p>
                      </div>

                      <div class="form-group">
                        <label for="compile-model-{i}">
                          <input
                            id="compile-model-{i}"
                            type="checkbox"
                            bind:checked={editedConfig.providers[i].compile_model}
                          />
                          Enable torch.compile (4.5x speedup)
                        </label>
                        <p class="help-text">First transcription will be slower (model compilation)</p>
                      </div>

                      <div class="form-group">
                        <label for="use-flash-attention-{i}">
                          <input
                            id="use-flash-attention-{i}"
                            type="checkbox"
                            bind:checked={editedConfig.providers[i].use_flash_attention}
                          />
                          Use Flash Attention 2 (20% speedup)
                        </label>
                        <p class="help-text warn">⚠️ Requires flash-attn package (difficult to install on Windows)</p>
                      </div>

                      <div class="form-group">
                        <label for="chunk-length-{i}">Chunk Length (seconds)</label>
                        <input
                          id="chunk-length-{i}"
                          type="number"
                          bind:value={editedConfig.providers[i].chunk_length_s}
                          placeholder="30"
                          min="10"
                          max="60"
                        />
                        <p class="help-text">Smaller = faster but less accurate for long audio</p>
                      </div>

                      <div class="form-group">
                        <label for="batch-size-{i}">Batch Size</label>
                        <input
                          id="batch-size-{i}"
                          type="number"
                          bind:value={editedConfig.providers[i].batch_size}
                          placeholder="16"
                          min="1"
                          max="32"
                        />
                        <p class="help-text">Higher = faster processing (more VRAM required)</p>
                      </div>

                      <div class="form-group">
                        <label for="language-{i}">Language</label>
                        <input
                          id="language-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].language}
                          placeholder="auto"
                        />
                        <p class="help-text">'auto' or language code (e.g., 'en', 'ru', 'fr')</p>
                      </div>

                      <div class="form-group">
                        <label for="task-{i}">Task</label>
                        <select id="task-{i}" value={editedConfig.providers[i].task ?? 'transcribe'} on:change={(e) => setProviderField(i, 'task', e.currentTarget.value)}>
                          <option value="transcribe">Transcribe (same language)</option>
                          <option value="translate">Translate (to English)</option>
                        </select>
                      </div>

                      <div class="form-group">
                        <label for="lazy-loading-{i}">
                          <input
                            id="lazy-loading-{i}"
                            type="checkbox"
                            bind:checked={editedConfig.providers[i].lazy_loading}
                          />
                          Lazy Loading (load on first use)
                        </label>
                        <p class="help-text">Model loads on first transcription (~3GB download)</p>
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'gigachat'}
                      <div class="form-group">
                        <label for="gigachat-scope-{i}">Scope</label>
                        <select id="gigachat-scope-{i}" value={editedConfig.providers[i].scope ?? 'GIGACHAT_API_PERS'} on:change={(e) => setProviderField(i, 'scope', e.currentTarget.value)}>
                          <option value="GIGACHAT_API_PERS">Personal / Free (GIGACHAT_API_PERS)</option>
                          <option value="GIGACHAT_API_B2B">Business (GIGACHAT_API_B2B)</option>
                          <option value="GIGACHAT_API_CORP">Corporate (GIGACHAT_API_CORP)</option>
                        </select>
                        <p class="help-text">Match your Sberbank account type</p>
                      </div>

                      <div class="form-group">
                        <label for="gigachat-verify-ssl-{i}">
                          <input
                            id="gigachat-verify-ssl-{i}"
                            type="checkbox"
                            bind:checked={editedConfig.providers[i].verify_ssl}
                          />
                          Verify SSL (requires Russian CA cert)
                        </label>
                        <p class="help-text">
                          Install cert once: <code>curl -k "https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt" -w "\n" >> $(python -m certifi)</code>
                        </p>
                      </div>

                      <div class="form-group">
                        <label for="gigachat-ca-bundle-{i}">CA Bundle File (optional)</label>
                        <input
                          id="gigachat-ca-bundle-{i}"
                          type="text"
                          bind:value={editedConfig.providers[i].ca_bundle_file}
                          placeholder="/path/to/russian_trusted_root_ca_pem.crt"
                        />
                        <p class="help-text">Alternative to installing cert via certifi</p>
                      </div>
                    {/if}

                    <div class="form-group">
                      <label for="context-window-{i}">Context Window (optional)</label>
                      <select
                        id="context-window-select-{i}"
                        value={editedConfig.providers[i].context_window || ''}
                        on:change={(e) => {
                          if (!editedConfig) return;
                          const val = (e.target as HTMLSelectElement).value;
                          editedConfig.providers[i].context_window = val === '' ? undefined : parseInt(val);
                          editedConfig = editedConfig;
                        }}
                      >
                        <option value="">Auto-detected</option>
                        {#each CONTEXT_WINDOW_PRESETS as preset}
                          <option value={preset.value}>{preset.label}</option>
                        {/each}
                      </select>

                      <input
                        id="context-window-custom-{i}"
                        type="number"
                        bind:value={editedConfig.providers[i].context_window}
                        placeholder="Or enter exact value (tokens)"
                        class="custom-context-input"
                      />
                      {#if editedConfig.providers[i].type === 'strata'}
                        <p class="help-text">
                          The agent's window, not the server's (that is --max-context above). For a Strata alias
                          set it to the conversation size parking was measured at, so a conversation that fits
                          here also fits the cache budget.
                        </p>
                        {#if !editedConfig.providers[i].context_window}
                          <p class="help-text">{strataWindowHint(editedConfig.providers[i].max_context ?? strataBase(strataInspect, i, 'max_context'))}</p>
                        {/if}
                      {/if}
                    </div>

                    <!-- Temperature Setting: a remote_peer alias runs at the host's settings -->
                    {#if editedConfig.providers[i].type !== 'remote_peer'}
                    <div class="form-group">
                      <label for="temperature-{i}">Temperature (optional)</label>
                      <select
                        id="temperature-select-{i}"
                        value={tempSelectValue(editedConfig, i)}
                        on:change={(e) => {
                          if (!editedConfig) return;
                          const val = (e.target as HTMLSelectElement).value;
                          if (val === 'custom') {
                            // No-op: the number input below is always visible now.
                          } else if (val === '') {
                            editedConfig.providers[i].temperature = undefined;
                          } else {
                            editedConfig.providers[i].temperature = parseFloat(val);
                          }
                          editedConfig = editedConfig;
                        }}
                      >
                        <option value="">{temperatureDefaultLabel(editedConfig.providers[i].type)}</option>
                        {#each TEMPERATURE_PRESETS as preset}
                          <option value={preset.value}>{preset.label} - {preset.description}</option>
                        {/each}
                        <option value="custom">Custom...</option>
                      </select>
                      {#if temperatureIsInert(editedConfig.providers[i])}
                        <p class="help-text warn">Not sent while thinking is enabled — DeepSeek ignores it. Turn thinking off for this alias to steer sampling.</p>
                      {:else}
                        <p class="help-text">Controls creativity: 0.2 = deterministic, 1.5 = creative</p>
                      {/if}

                      <input
                        id="temperature-custom-{i}"
                        type="number"
                        bind:value={editedConfig.providers[i].temperature}
                        placeholder="Or enter exact value (0.0 - 2.0)"
                        min="0"
                        max="2"
                        step="0.1"
                        class="custom-context-input"
                      />
                    </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'ollama'}
                      <div class="form-group">
                        <label for="think-{i}">Thinking</label>
                        <select
                          id="think-{i}"
                          value={thinkSelectValue(editedConfig, i)}
                          on:change={(e) => {
                            if (!editedConfig) return;
                            const val = (e.target as HTMLSelectElement).value;
                            editedConfig.providers[i].think =
                              val === '' ? undefined : val === 'on';
                            editedConfig = editedConfig;
                          }}
                        >
                          <option value="">Model default (on if the model can)</option>
                          <option value="on">Always on</option>
                          <option value="off">Always off</option>
                        </select>
                        <p class="help-text">
                          Reasoning before the answer. Turn it off when a model
                          spends its whole output budget thinking and returns
                          nothing — that is a real failure we have seen, not a
                          preference about style.
                        </p>
                      </div>
                    {/if}

                    {#if editedConfig.providers[i].type === 'ollama' || editedConfig.providers[i].type === 'llamacpp_server'}
                      <div class="form-group">
                        <label for="sampling-{i}">Sampling Parameters (optional)</label>
                        <p class="help-text">
                          {editedConfig.providers[i].type === 'llamacpp_server'
                            ? 'Empty = provider default. The model card prescribes top_p 0.95 and top_k 20 for thinking mode.'
                            : 'Empty = model default. Check actual values via the ⓘ Query Info button.'}
                        </p>
                        <div class="sampling-grid" id="sampling-{i}">
                          {#each (editedConfig.providers[i].type === 'llamacpp_server' ? LLAMA_SAMPLING_PARAMS : OLLAMA_SAMPLING_PARAMS) as param}
                            <div class="sampling-field">
                              <label for="sampling-{param.key}-{i}">{param.key}</label>
                              <input
                                id="sampling-{param.key}-{i}"
                                type="number"
                                step={param.step}
                                min={param.min}
                                max={param.max}
                                value={getSamplingParam(editedConfig, i, param.key)}
                                placeholder={param.hint}
                                on:input={(e) => setSamplingParam(i, param.key, (e.target as HTMLInputElement).value, param.isInt)}
                              />
                            </div>
                          {/each}
                        </div>
                      </div>
                    {/if}

                    <div class="default-buttons">
                      <button
                        class="btn-set-default"
                        class:active={provider.alias === displayConfig.default_provider}
                        on:click={() => setDefault(provider.alias)}
                      >
                        {provider.alias === displayConfig.default_provider ? '✓ Text Default' : 'Set as Text Default'}
                      </button>
                      <button
                        class="btn-set-default"
                        class:active={provider.alias === displayConfig.vision_provider}
                        on:click={() => setVisionDefault(provider.alias)}
                      >
                        {provider.alias === displayConfig.vision_provider ? '✓ Vision Default' : 'Set as Vision Default'}
                      </button>
                      <button
                        class="btn-set-default"
                        class:active={provider.alias === displayConfig.voice_provider}
                        on:click={() => setVoiceDefault(provider.alias)}
                      >
                        {provider.alias === displayConfig.voice_provider ? '✓ Voice Default' : 'Set as Voice Default'}
                      </button>
                      <button
                        class="btn-set-default"
                        class:active={provider.alias === displayConfig.agent_provider}
                        on:click={() => setAgentDefault(provider.alias)}
                      >
                        {provider.alias === displayConfig.agent_provider ? '✓ Agent Default' : 'Set as Agent Default'}
                      </button>
                      <button
                        class="btn-set-default"
                        class:active={provider.alias === displayConfig.knowledge_provider}
                        title="Extracts knowledge from a conversation. Unset means the model that answered in that conversation does it."
                        on:click={() => setKnowledgeDefault(provider.alias)}
                      >
                        {provider.alias === displayConfig.knowledge_provider ? '✓ Knowledge Extraction' : 'Set knowledge extraction default'}
                      </button>
                    </div>
                  </div>
                {:else}
                  <!-- Display Mode -->
                  <div class="provider-info">
                    <p><strong>Type:</strong> {provider.type}</p>
                    <p><strong>Model:</strong> {provider.model}</p>

                    {#if provider.type === 'ollama'}
                      <p><strong>Host:</strong> {provider.host}</p>
                    {/if}

                    {#if provider.type === 'openai_compatible'}
                      <p><strong>Base URL:</strong> {provider.base_url}</p>
                      {#if provider.api_key_env}
                        <p><strong>API Key:</strong> ${provider.api_key_env} (env var)</p>
                      {:else if provider.api_key}
                        <p><strong>API Key:</strong> ••••••••</p>
                      {:else}
                        <p class="warn">⚠️ No API key configured</p>
                      {/if}
                    {/if}

                    {#if provider.type === 'anthropic'}
                      {#if provider.api_key_env}
                        <p><strong>API Key:</strong> ${provider.api_key_env} (env var)</p>
                      {:else}
                        <p class="warn">⚠️ No API key configured</p>
                      {/if}
                    {/if}

                    {#if provider.type === 'local_whisper'}
                      <p><strong>Device:</strong> {provider.device || 'auto'}</p>
                      <p><strong>Torch Compile:</strong> {provider.compile_model ? 'Enabled' : 'Disabled'}</p>
                      <p><strong>Flash Attention:</strong> {provider.use_flash_attention ? 'Enabled' : 'Disabled'}</p>
                      {#if provider.chunk_length_s}
                        <p><strong>Chunk Length:</strong> {provider.chunk_length_s}s</p>
                      {/if}
                      {#if provider.batch_size}
                        <p><strong>Batch Size:</strong> {provider.batch_size}</p>
                      {/if}
                      <p><strong>Language:</strong> {provider.language || 'auto'}</p>
                      <p><strong>Task:</strong> {provider.task || 'transcribe'}</p>
                      <p><strong>Lazy Loading:</strong> {provider.lazy_loading !== false ? 'Enabled' : 'Disabled'}</p>
                    {/if}

                    {#if provider.type === 'strata'}
                      <p><strong>Strata folder:</strong> {provider.strata_install_dir || '—'}</p>
                      <p><strong>Base config:</strong> {provider.strata_base_config || '—'}</p>
                      {#if provider.strata_loop_adapter}
                        <p><strong>Looped adapter:</strong> {provider.strata_loop_adapter}{provider.strata_loop_passes != null ? ` (${provider.strata_loop_passes} passes)` : ' (2 passes, engine default)'}</p>
                      {/if}
                      <p><strong>Conversation cache:</strong>
                        {provider.conversation_cache_mib != null ? `${provider.conversation_cache_mib.toLocaleString()} MiB` : 'not set (required)'}
                        {provider.conversation_cache_slots != null ? ` / ${provider.conversation_cache_slots} conversations` : ''}</p>
                      <p><strong>Cache admission:</strong>
                        {STRATA_CACHE_ADMISSION.map((s) => `${s.label} ${(provider[s.key] ?? s.strataDefault).toLocaleString()}${provider[s.key] == null ? ' (Strata default)' : ''}`).join(' · ')}</p>
                      {#if provider.max_context}
                        <p><strong>Server window:</strong> {provider.max_context.toLocaleString()} tokens</p>
                      {/if}
                      {@render strataStatus(provider.alias)}
                    {/if}

                    {#if provider.type === 'remote_peer'}
                      <p><strong>Peer:</strong> {agentHostDisplay(provider.peer_id, $nodeStatus?.peer_info).label}</p>
                      {#if provider.provider}
                        <p><strong>Provider on the peer:</strong> {provider.provider}</p>
                      {/if}
                    {/if}

                    {#if provider.type === 'dpc_agent' && provider.peer_id}
                      <p><strong>Remote Peer ID:</strong> {provider.peer_id}</p>
                      {#if provider.remote_model}
                        <p><strong>Remote Model:</strong> {provider.remote_model}</p>
                      {/if}
                      {#if provider.remote_provider}
                        <p><strong>Remote Provider:</strong> {provider.remote_provider}</p>
                      {/if}
                    {/if}

                    {#if provider.context_window}
                      <p><strong>Context Window:</strong> {provider.context_window.toLocaleString()} tokens</p>
                    {/if}

                    {#if provider.temperature !== undefined}
                      <p><strong>Temperature:</strong> {provider.temperature}</p>
                    {/if}

                    {#if provider.think !== undefined}
                      <p><strong>Thinking:</strong> {provider.think ? 'always on' : 'always off'}</p>
                    {/if}

                    <!-- One entry per parameter. The two lists overlap on `top_k`
                         and `top_p`, so concatenating them printed those twice:
                         a llama-server card read «top_k=20, top_p=0.95,
                         top_p=0.95, top_k=20». -->
                    {#if ALL_SAMPLING_PARAMS.some(p => (provider as any)[p.key] !== undefined)}
                      <p><strong>Sampling:</strong> {ALL_SAMPLING_PARAMS.filter(p => (provider as any)[p.key] !== undefined).map(p => `${p.key}=${(provider as any)[p.key]}`).join(', ')}</p>
                    {/if}

                    {#if provider.type === 'ollama'}
                      <button class="btn-query-info" on:click={() => queryModelInfo(provider.alias)}>
                        🔍 Query Model Info
                      </button>
                    {/if}
                  </div>
                {/if}
              </div>
            {/each}
          </div>
        {:else if selectedTab === 'add'}
          <!-- Add Provider Form -->
          <div class="add-provider-form">
            <h3>Add New Provider</h3>

            <div class="form-group">
              <label for="new-alias">Alias</label>
              <input
                id="new-alias"
                type="text"
                bind:value={newProvider.alias}
                on:input={onAliasInput}
                placeholder="my_provider"
              />
              {#if newProvider.alias && !addProviderValidation.valid && addProviderValidation.reason && /alias/i.test(addProviderValidation.reason)}
                <p class="error-text">{addProviderValidation.reason}</p>
              {/if}
            </div>

            <div class="form-group">
              <label for="new-type">Type</label>
              <select id="new-type" bind:value={newProvider.type}>
                <option value="ollama">Ollama</option>
                <option value="openai_compatible">OpenAI Compatible</option>
                <option value="anthropic">Anthropic</option>
                <option value="zai">Z.AI</option>
                <option value="deepseek">DeepSeek</option>
                <option value="neuraldeep">NeuralDeep</option>
                <option value="llamacpp_server">llama-server (local, DPC pin)</option>
                <option value="strata">Strata (local, DPC-supervised)</option>
                <option value="local_whisper">Local Whisper</option>
                <option value="dpc_agent">DPC Agent</option>
                <option value="remote_peer">{REMOTE_PEER_TYPE_LABEL}</option>
                <option value="gemini">Google Gemini</option>
                <option value="gigachat">GigaChat (Sberbank)</option>
              </select>
            </div>

            {#if newProvider.type === 'llamacpp_server' || newProvider.type === 'strata'}
              {@render modelFilesFolderRow()}
              {#if engineStatusError}
                <p class="help-text warn">{engineStatusError}</p>
              {/if}
            {/if}

            {#if newProvider.type === 'remote_peer'}
              {@render remotePeerPickers(
                'new-remote',
                newProvider.peer_id ?? '',
                newProvider.provider ?? '',
                pickNewRemotePeer,
                pickNewRemoteModel,
              )}
            {:else if newProvider.type !== 'dpc_agent'}
              <div class="form-group">
                <label for="new-model">{newProvider.type === 'llamacpp_server' ? 'GGUF path' : 'Model'}</label>
                <input
                  id="new-model"
                  type="text"
                  bind:value={newProvider.model}
                  placeholder={
                    newProvider.type === 'ollama' ? 'llama3.1:8b' :
                    newProvider.type === 'llamacpp_server' ? 'Absolute path to the .gguf model file' :
                    newProvider.type === 'strata' ? 'qwen3.8-flash-next-iq3_xxs' :
                    newProvider.type === 'openai_compatible' ? 'gpt-4o' :
                    newProvider.type === 'local_whisper' ? 'openai/whisper-large-v3' :
                    newProvider.type === 'zai' ? 'glm-4.7' :
                    newProvider.type === 'deepseek' ? 'deepseek-v4-flash' :
                    newProvider.type === 'neuraldeep' ? 'qwen3.8-27b' :
                    newProvider.type === 'gemini' ? 'gemini-2.0-flash' :
                    newProvider.type === 'gigachat' ? 'GigaChat-2-Pro' :
                    'claude-3-5-sonnet-20240620'
                  }
                  autocomplete="off"
                />
                {#if newProvider.type === 'neuraldeep'}
                  {@const list = modelLists['new']}
                  <div class="input-with-button model-picker">
                    <select
                      aria-label="Models available to this key"
                      value={list?.models?.some((m) => m.id === newProvider.model) ? newProvider.model : ''}
                      on:change={(e) => {
                        const v = e.currentTarget.value;
                        if (v) newProvider.model = v;
                      }}
                      disabled={!list?.models?.length}
                    >
                      <option value="">{list?.loading ? 'Loading…' : list?.models?.length ? 'Pick a model this key can use' : 'No list loaded'}</option>
                      {#each groupModels(list?.models) as group}
                        <optgroup label={group.label}>
                          {#each group.models as m}
                            <option value={m.id}>{modelOptionLabel(m)}</option>
                          {/each}
                        </optgroup>
                      {/each}
                    </select>
                    <button
                      type="button"
                      class="btn-fetch"
                      on:click={() => loadProviderModels('new', { ...newProvider, base_url: 'https://api.neuraldeep.ru/v1' })}
                      disabled={list?.loading}
                      title="Ask NeuralDeep which models this key can use"
                    >{list?.loading ? '⏳' : 'Load models'}</button>
                  </div>
                  {#if list?.error}
                    <p class="help-text warn">{list.error}</p>
                  {:else}
                    <p class="help-text">From GET /models with the key typed below, else the one in the named variable (default NEURALDEEP_API_KEY). A model missing from the list can still be typed above.</p>
                  {/if}
                {/if}
                {#if newProvider.type === 'llamacpp_server'}
                  <p class="help-text">
                    Absolute path to the model file — DPC starts its own llama-server on it
                    (no host, no key). The Ollama blob can be named here directly.
                  </p>
                  {@render modelFilePicker('new-model-file', newProvider.model ?? '', chooseNewModelFile)}
                  {@render projectorPicker('new-mmproj', newProvider.model ?? '', newProvider.mmproj ?? '',
                    (path) => { newProvider.mmproj = path || undefined; newProvider = newProvider; })}
                {/if}
                {#if newProvider.type === 'strata'}
                  <p class="help-text">
                    The model name requests are sent under, e.g. the base config's model_name. After
                    adding, fill the base config and the conversation-cache budget (below, or later in the
                    provider's form): Save refuses a strata alias without them, and there is no default
                    budget (ADR-044). The Strata folder is optional: empty runs DPC's own install of the
                    pinned release.
                  </p>
                  {@render strataRunConfigFields()}
                  {@render strataInstallBlock()}
                  {@render strataCacheBudgetField()}
                  {@render strataResidentBudgetField()}
                {/if}
              </div>
            {/if}

            {#if newProvider.type === 'anthropic' || newProvider.type === 'zai' || newProvider.type === 'deepseek' || newProvider.type === 'neuraldeep' || newProvider.type === 'gemini' || newProvider.type === 'gigachat'}
              <div class="form-group">
                <label for="new-api-key-env">API Key Environment Variable</label>
                <input
                  id="new-api-key-env"
                  type="text"
                  bind:value={newProvider.api_key_env}
                  placeholder={
                    newProvider.type === 'zai' ? 'ZAI_API_KEY' :
                    newProvider.type === 'deepseek' ? 'DEEPSEEK_API_KEY' :
                    newProvider.type === 'neuraldeep' ? 'NEURALDEEP_API_KEY' :
                    newProvider.type === 'anthropic' ? 'ANTHROPIC_API_KEY' :
                    newProvider.type === 'gemini' ? 'GEMINI_API_KEY' :
                    'GIGACHAT_CREDENTIALS'
                  }
                  autocomplete="off"
                />
                {#if looksLikeKey(newProvider.api_key_env)}
                  <p class="help-text warn">
                    {KEY_IN_ENV_FIELD_HINT}
                    {#if newProvider.type === 'zai' || newProvider.type === 'deepseek' || newProvider.type === 'neuraldeep'}
                      <button
                        type="button"
                        class="btn-fetch"
                        on:click={() => { newProvider.api_key = (newProvider.api_key_env || '').trim(); newProvider.api_key_env = ''; }}
                      >Move it there</button>
                    {/if}
                  </p>
                {:else}
                  <p class="help-text">The name of a variable set before the service starts, not the key itself.</p>
                {/if}
              </div>

              {#if newProvider.type === 'zai' || newProvider.type === 'deepseek' || newProvider.type === 'neuraldeep'}
                <div class="form-group">
                  <label for="new-api-key">API Key (plaintext, alternative)</label>
                  <form on:submit|preventDefault>
                    <input
                      id="new-api-key"
                      type="password"
                      bind:value={newProvider.api_key}
                      placeholder="Leave blank to use the environment variable"
                      autocomplete="off"
                    />
                  </form>
                  <p class="help-text warn">⚠️ Not recommended: Stores key in config file</p>
                </div>
              {/if}
            {/if}

            {#if newProvider.type !== 'dpc_agent' && newProvider.type !== 'local_whisper'}
              <div class="form-group">
                <label for="new-context-window-select">Context Window (optional)</label>
                <select
                  id="new-context-window-select"
                  value={newProvider.context_window || ''}
                  on:change={(e) => {
                    const val = (e.target as HTMLSelectElement).value;
                    newProvider.context_window = val === '' ? undefined : parseInt(val);
                  }}
                >
                  <option value="">Auto-detected</option>
                  {#each CONTEXT_WINDOW_PRESETS as preset}
                    <option value={preset.value}>{preset.label}</option>
                  {/each}
                </select>
                <input
                  type="number"
                  bind:value={newProvider.context_window}
                  placeholder="Or enter exact value (tokens)"
                  class="custom-context-input"
                />
                {#if newProvider.type === 'strata' && !newProvider.context_window}
                  <p class="help-text">{strataWindowHint(newStrataMaxContext)}</p>
                {/if}
              </div>
            {/if}

            {#if newProvider.type === 'ollama'}
              <div class="form-group">
                <label for="new-think">Thinking</label>
                <select
                  id="new-think"
                  value={newProvider.think === undefined ? '' : newProvider.think ? 'on' : 'off'}
                  on:change={(e) => {
                    const val = (e.target as HTMLSelectElement).value;
                    newProvider.think = val === '' ? undefined : val === 'on';
                  }}
                >
                  <option value="off">Always off (default)</option>
                  <option value="on">Always on</option>
                  <option value="">Model default (on if the model can)</option>
                </select>
                <p class="help-text">
                  A new provider starts with reasoning off, because that is the
                  setting that cannot fail: a model which spends its whole output
                  budget thinking answers with nothing. Turn it on where the
                  reasoning is what you came for.
                </p>
              </div>
            {/if}

            {#if newProvider.type === 'zai'}
              <div class="form-group">
                <label for="new-max-tokens">Max Tokens (output)</label>
                <input id="new-max-tokens" type="number" bind:value={newProvider.max_tokens} placeholder="8192" />
              </div>

              <div class="form-group">
                <label for="new-thinking">
                  <input
                    id="new-thinking"
                    type="checkbox"
                    checked={newProvider.thinking?.enabled ?? false}
                    on:change={(e) => {
                      if (!newProvider.thinking) newProvider.thinking = {};
                      newProvider.thinking.enabled = (e.target as HTMLInputElement).checked;
                      newProvider = newProvider;
                    }}
                  />
                  Enable extended thinking
                </label>
              </div>

              {#if newProvider.thinking?.enabled}
                <div class="form-group">
                  <label for="new-thinking-budget">Thinking Budget (tokens)</label>
                  <input
                    id="new-thinking-budget"
                    type="number"
                    value={newProvider.thinking?.budget_tokens ?? ''}
                    on:input={(e) => {
                      if (!newProvider.thinking) newProvider.thinking = {};
                      const v = (e.target as HTMLInputElement).value;
                      newProvider.thinking.budget_tokens = v === '' ? undefined : parseInt(v);
                      newProvider = newProvider;
                    }}
                    placeholder="10000"
                  />
                </div>
              {/if}

              <div class="form-group">
                <label for="new-top-p">Top P (optional)</label>
                <input id="new-top-p" type="number" step="0.05" min="0" max="1" bind:value={newProvider.top_p} placeholder="e.g. 0.9" />
              </div>
            {/if}

            {#if newProvider.type !== 'dpc_agent' && newProvider.type !== 'local_whisper' && newProvider.type !== 'remote_peer'}
              <div class="form-group">
                <label for="new-temperature">Temperature (optional)</label>
                <!-- The placeholder used to read 0.7 for every provider type, and an
                     example number in an empty field is an invitation: five Ollama
                     aliases on this machine carried a 0.7 nobody had chosen. It now
                     names what silence actually buys for the type being added. -->
                <input id="new-temperature" type="number" step="0.1" min="0" max="2" bind:value={newProvider.temperature} placeholder={temperatureDefaultLabel(newProvider.type)} />
                {#if temperatureIsInert(newProvider)}
                  <p class="help-text warn">Not sent while thinking is enabled — DeepSeek ignores it.</p>
                {/if}
              </div>
            {/if}

            <div class="form-info">
              <p><strong>Note:</strong> All settings can also be changed later in edit mode.</p>
              {#if newProvider.type === 'ollama'}
                <p>Default host will be: http://127.0.0.1:11434</p>
              {:else if newProvider.type === 'openai_compatible'}
                <p>Default base URL will be: https://api.openai.com/v1</p>
                <p>API key will use environment variable: OPENAI_API_KEY</p>
              {:else if newProvider.type === 'anthropic'}
                <p>API key will use environment variable: ANTHROPIC_API_KEY</p>
              {:else if newProvider.type === 'local_whisper'}
                <p>Device: Auto-detect (CUDA if available)</p>
                <p>Model will download on first use (~3GB)</p>
                <p>GPU acceleration recommended for fast transcription</p>
              {:else if newProvider.type === 'gemini'}
                <p>API key env var: GEMINI_API_KEY</p>
                <p>Get a free key at Google AI Studio (aistudio.google.com)</p>
                <p>All Gemini models support vision natively (1M token context)</p>
              {:else if newProvider.type === 'gigachat'}
                <p>API key env var: GIGACHAT_CREDENTIALS (from developers.sber.ru/studio)</p>
                <p>Scope defaults to GIGACHAT_API_PERS (personal/free tier)</p>
                <p>Install Russian CA cert before use (see edit mode for command)</p>
              {:else if newProvider.type === 'remote_peer'}
                <p>Runs on another node's model, at that node's settings.</p>
                <p>The peer's firewall decides whether it serves this node (Inference Sharing on its side).</p>
                <p>Not offered onward: a Remote Peer alias is never shared with other peers.</p>
              {:else if newProvider.type === 'dpc_agent'}
                <p>Embedded autonomous AI agent for task automation</p>
                <p>Uses your configured default AI provider</p>
                <p>No model or API key configuration required</p>
                <p>Optionally configure peer_id for remote inference</p>
              {/if}
            </div>

            <button
              class="btn btn-primary"
              on:click={addNewProvider}
              disabled={!addProviderValidation.valid}
            >
              Add Provider
            </button>
          </div>
        {/if}
      </div>

      {#if saveMessage}
        <div class="save-message {saveMessageType}">{saveMessage}</div>
      {/if}
    </div>
  </div>
{/if}

<!-- New-provider draft confirmation (Save pressed with a filled but not-added draft) -->
{#if showDraftConfirm}
  <!-- svelte-ignore a11y-no-static-element-interactions -->
  <div class="modal-overlay" role="presentation">
    <div class="modal draft-confirm-modal" role="dialog" aria-labelledby="draft-confirm-title" tabindex="-1">
      <div class="modal-header">
        <h2 id="draft-confirm-title">Unsaved new provider</h2>
        <button class="close-btn" on:click={cancelDraftConfirm} aria-label="Close">×</button>
      </div>
      <div class="modal-body">
        <p>
          {#if newProvider.alias}
            You filled in a new provider ("{newProvider.alias}") but never clicked "Add Provider".
          {:else}
            You filled in part of a new provider but never clicked "Add Provider".
          {/if}
          Saving now would discard it. What should happen to it?
        </p>
        {#if draftConfirmReason}
          <p class="error-text">{draftConfirmReason}</p>
        {/if}
      </div>
      <div class="modal-footer">
        <button class="btn btn-save" on:click={confirmAddDraftAndSave}>
          Add "{newProvider.alias || '(unnamed)'}" and save
        </button>
        <button class="btn btn-cancel" on:click={confirmDiscardDraftAndSave}>Discard the draft and save</button>
        <button class="btn btn-cancel" on:click={cancelDraftConfirm}>Cancel</button>
      </div>
    </div>
  </div>
{/if}

<!-- Model Info Modal -->
{#if showModelInfo}
  <!-- svelte-ignore a11y-no-static-element-interactions -->
  <div class="modal-overlay" role="presentation">
    <div class="modal model-info-modal" role="dialog" aria-labelledby="model-info-title" tabindex="-1">
      <div class="modal-header">
        <h2 id="model-info-title">🔍 Model Information</h2>
        <button class="close-btn" on:click={closeModelInfo} aria-label="Close">×</button>
      </div>

      <div class="modal-body">
        {#if modelInfoLoading}
          <div class="loading-state">
            <p>Querying Ollama for model information...</p>
          </div>
        {:else if modelInfoError}
          <div class="error-state">
            <p class="error-text">❌ {modelInfoError}</p>
          </div>
        {:else if modelInfoData}
          <div class="model-info-content">
            <div class="info-section">
              <h3>Context Window</h3>
              {#if modelInfoData.num_ctx}
                <p class="detected-value">
                  <strong>Detected:</strong> {modelInfoData.num_ctx.toLocaleString()} tokens
                </p>
                <button class="btn-use-detected" on:click={() => useDetectedContextWindow(queriedProviderAlias, modelInfoData.num_ctx)}>
                  Use This Value
                </button>
              {:else}
                {@const providerCw = displayConfig?.providers.find(p => p.alias === queriedProviderAlias)?.context_window}
                {#if providerCw}
                  <div class="info-box ok-box">
                    <p class="info-title">✓ Set by provider config</p>
                    <p class="info-text">
                      The modelfile has no <code>num_ctx</code>, but this provider sends
                      <strong>{providerCw.toLocaleString()} tokens</strong> with every request
                      (Context Window setting), which overrides Ollama's default.
                    </p>
                  </div>
                {:else}
                  <div class="info-box warning-box">
                    <p class="info-title">⚠️ No Custom Context Window Detected</p>
                    <p class="info-text">
                      This model doesn't have a custom <code>num_ctx</code> parameter in its modelfile.
                      It will use Ollama's default context size.
                    </p>
                    <p class="info-text">
                      To increase it, use the dropdown in edit mode to select a larger context window.
                    </p>
                  </div>
                {/if}
              {/if}
            </div>

            {#if modelInfoData.details && Object.keys(modelInfoData.details).length > 0}
              <div class="info-section">
                <h3>Model Details</h3>
                <div class="details-grid">
                  {#if modelInfoData.details.family}
                    <p><strong>Family:</strong> {modelInfoData.details.family}</p>
                  {/if}
                  {#if modelInfoData.details.parameter_size}
                    <p><strong>Parameter Size:</strong> {modelInfoData.details.parameter_size}</p>
                  {/if}
                  {#if modelInfoData.details.quantization_level}
                    <p><strong>Quantization:</strong> {modelInfoData.details.quantization_level}</p>
                  {/if}
                  {#if modelInfoData.details.format}
                    <p><strong>Format:</strong> {modelInfoData.details.format}</p>
                  {/if}
                </div>
              </div>
            {/if}

            {#if modelInfoData.modelfile}
              <details class="modelfile-section">
                <summary><h3>Raw Modelfile</h3></summary>
                <pre class="modelfile-content">{modelInfoData.modelfile}</pre>
              </details>
            {/if}

            {#if modelInfoData.parameters}
              <details class="parameters-section">
                <summary><h3>Parameters</h3></summary>
                <pre class="parameters-content">{modelInfoData.parameters}</pre>
              </details>
            {/if}
          </div>
        {/if}
      </div>
    </div>
  </div>
{/if}

<style>
  /* The colour was inherited and then dimmed by opacity, which fades the text,
     the tint and the rule together — grey on dark navy, unreadable at 0.85em.
     An explicit foreground and a slightly stronger tint instead: opacity is the
     wrong instrument when only one of the three layers should be quiet. */
  .role-hint {
    margin: 0 0 12px;
    padding: 8px 12px;
    border-left: 3px solid #4a9eff;
    background: rgba(74, 158, 255, 0.12);
    color: #d6e4f5;
    font-size: 0.85em;
    line-height: 1.45;
  }

  .role-hint strong {
    color: #fff;
  }

  /* Account balance card (Phase 2b) — dark theme, matches .provider-card */
  .balance-card {
    margin: 0 0 1rem;
    padding: 0.6rem 0.85rem;
    border: 1px solid #333;
    border-radius: 8px;
    background: #252525;
    color: #fff;
  }
  .balance-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
  }
  .balance-label { font-weight: 600; color: #fff; }
  .balance-value { margin-top: 0.4rem; font-size: 1.05rem; color: #fff; font-variant-numeric: tabular-nums; }
  .balance-value.quota-line { font-size: 0.85rem; margin-top: 0.2rem; }
  .balance-value.quota-line.quota-line-warn { color: #856404; font-weight: 600; }
  .balance-flag { margin-left: 0.5rem; font-size: 0.85rem; color: #bbb; }
  .balance-muted { color: #aaa; font-size: 0.9rem; }
  .balance-err { color: #ef9a9a; }
  .balance-ok { border-left: 4px solid #4caf50; }
  .balance-low { border-left: 4px solid #ffb300; }
  .balance-low .balance-value { color: #ffc107; }
  .balance-critical { border-left: 4px solid #e53935; }
  .balance-critical .balance-value { color: #ff6b6b; }
  /* A subscription wallet is a reference price, never debited — no level of
     its own; its row is judged by the quota instead (see accountLevel). */
  .balance-neutral { border-left: 4px solid #6c7086; }
  .balance-accounts { margin-bottom: 1rem; }
  .balance-accounts > .balance-row { margin-bottom: 0.5rem; }
  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }

  .modal {
    background: #1e1e1e;
    /* A dark card on a light page: text without its own colour inherits black. */
    color: #e0e0e0;
    border-radius: 8px;
    width: 90%;
    max-width: 800px;
    max-height: 90vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
  }

  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 20px;
    border-bottom: 1px solid #333;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.5rem;
    color: #fff;
  }

  .header-actions {
    display: flex;
    gap: 10px;
  }

  .close-btn {
    background: none;
    border: none;
    color: #999;
    font-size: 2rem;
    cursor: pointer;
    padding: 0;
    width: 30px;
    height: 30px;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .close-btn:hover {
    color: #fff;
  }

  .btn {
    padding: 8px 16px;
    border-radius: 4px;
    border: none;
    cursor: pointer;
    font-size: 0.9rem;
  }

  .btn-edit {
    background: #007acc;
    color: #fff;
  }

  .btn-edit:hover {
    background: #005a9e;
  }

  .btn-save {
    background: #28a745;
    color: #fff;
  }

  .btn-save:hover:not(:disabled) {
    background: #218838;
  }

  .btn-save:disabled {
    background: #666;
    cursor: not-allowed;
  }

  .btn-cancel {
    background: #6c757d;
    color: #fff;
  }

  .btn-cancel:hover:not(:disabled) {
    background: #5a6268;
  }

  .btn-primary {
    background: #007acc;
    color: #fff;
    padding: 10px 20px;
  }

  .btn-primary:hover:not(:disabled) {
    background: #005a9e;
  }

  .btn-primary:disabled {
    background: #666;
    cursor: not-allowed;
  }

  .tabs {
    display: flex;
    border-bottom: 1px solid #333;
    padding: 0 20px;
  }

  .tab {
    background: none;
    border: none;
    color: #999;
    padding: 12px 20px;
    cursor: pointer;
    font-size: 1rem;
    border-bottom: 2px solid transparent;
  }

  .tab:hover {
    color: #fff;
  }

  .tab.active {
    color: #fff;
    border-bottom-color: #007acc;
  }

  .modal-body {
    padding: 20px;
    overflow-y: auto;
    flex: 1;
  }

  .modal-footer {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    padding: 20px;
    border-top: 1px solid #333;
    justify-content: flex-end;
  }

  .draft-confirm-modal {
    max-width: 500px;
  }

  .providers-list {
    display: flex;
    flex-direction: column;
    gap: 15px;
  }

  .provider-card {
    background: #252525;
    border-radius: 6px;
    padding: 15px;
    border: 1px solid #333;
  }

  .provider-card.default {
    border-color: #007acc;
  }

  .provider-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 10px;
  }

  .provider-header h3 {
    margin: 0;
    color: #fff;
    font-size: 1.1rem;
  }

  .provider-card.collapsed .provider-header {
    margin-bottom: 0;
  }

  .provider-header .provider-title {
    flex: 1;
    min-width: 0;
  }

  .provider-toggle,
  .provider-title-button {
    background: none;
    border: none;
    color: inherit;
    font: inherit;
    padding: 0;
    cursor: pointer;
  }

  .provider-toggle {
    width: 1.6em;
    flex: none;
    color: #aaa;
  }

  .provider-summary {
    margin-left: 10px;
    color: #9aa6ae;
    font-size: 0.85rem;
    font-weight: normal;
    overflow-wrap: anywhere;
  }

  .fold-all {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    margin-bottom: 10px;
  }

  .btn-fold {
    background: #333;
    color: #ddd;
    border: 1px solid #444;
    border-radius: 4px;
    padding: 4px 10px;
    cursor: pointer;
    font-size: 0.85rem;
  }

  .default-badge {
    color: #ffd700;
    margin-left: 8px;
  }

  .vision-badge {
    color: #00bcd4;
    margin-left: 8px;
  }

  .voice-badge {
    color: #9C27B0;
    margin-left: 8px;
  }

  .agent-badge {
    color: #4CAF50;
    margin-left: 8px;
  }

  .btn-delete {
    background: #dc3545;
    color: #fff;
    padding: 6px 12px;
    border-radius: 4px;
    border: none;
    cursor: pointer;
    font-size: 0.85rem;
  }

  .btn-delete:hover {
    background: #c82333;
  }

  .btn-set-default {
    background: #007acc;
    color: #fff;
    padding: 8px 16px;
    border-radius: 4px;
    border: none;
    cursor: pointer;
    margin-top: 10px;
  }

  .btn-set-default:hover {
    background: #005a9e;
  }

  .provider-form {
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .provider-info {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .provider-info p {
    margin: 0;
    color: #ccc;
  }

  .form-group {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .form-group label {
    color: #fff;
    font-size: 0.9rem;
  }

  .form-label {
    display: block;
    color: #fff;
    font-size: 0.9rem;
    font-weight: 600;
    margin-bottom: 0.5rem;
  }

  .form-group form {
    margin: 0;
    padding: 0;
  }

  .form-group input,
  .form-group select {
    background: #2a2a2a;
    border: 1px solid #444;
    color: #fff;
    padding: 8px;
    border-radius: 4px;
    font-size: 0.9rem;
  }

  /* WebKitGTK (Linux) paints its light GTK menulist over an author background
     unless the control drops native appearance; the light text then sits on a
     near-white box. Own the whole control and draw the arrow ourselves.
     background-color, not the shorthand, so the arrow image survives. */
  .form-group select {
    cursor: pointer;
    min-height: 36px;
    color-scheme: dark;
    -webkit-appearance: none;
    appearance: none;
    background-color: #2a2a2a;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6'%3E%3Cpath d='M0 0l5 6 5-6z' fill='%23aaa'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 8px center;
    padding-right: 24px;
  }

  .form-group select option {
    background: #2a2a2a;
    color: #fff;
    padding: 8px;
  }

  .form-group input:focus,
  .form-group select:focus {
    outline: none;
    border-color: #007acc;
  }

  /* A path field and its Browse button on one line. The input keeps the
     .form-group styling above; only the layout changes, and min-width: 0 stops
     a long absolute path from pushing the button off the card. */
  .strata-status {
    border: 1px solid #444;
    border-radius: 6px;
    padding: 8px 12px;
    margin-bottom: 12px;
    font-size: 0.9em;
  }
  .strata-status p {
    margin: 4px 0;
  }
  .strata-status-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .strata-state {
    font-weight: 600;
  }
  .strata-state-running {
    color: #4caf50;
  }
  .strata-state-failed {
    color: #f44336;
  }
  .strata-state-starting,
  .strata-state-draining {
    color: #ff9800;
  }
  .strata-badge-warn {
    background: #5a3d00;
    color: #ffcc80;
    border-radius: 4px;
    padding: 1px 6px;
    margin-left: 6px;
    font-size: 0.85em;
  }
  .strata-subhead {
    margin: 16px 0 8px;
    font-size: 0.95em;
  }
  .strata-pair {
    display: flex;
    gap: 12px;
  }
  .strata-pair > div {
    flex: 1;
    display: flex;
    flex-direction: column;
  }

  .strata-family { margin: 0.5rem 0; }
  .strata-size { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin: 0.25rem 0 0.25rem 1rem; }
  .strata-size-name { font-family: monospace; }
  .strata-installed { font-weight: 600; }
  .path-row {
    display: flex;
    gap: 6px;
    align-items: stretch;
  }

  .path-row input {
    flex: 1 1 auto;
    min-width: 0;
  }

  .btn-browse {
    flex: 0 0 auto;
    background: #3a3a3a;
    color: #fff;
    border: 1px solid #555;
    white-space: nowrap;
  }

  .btn-browse:hover {
    background: #4a4a4a;
    border-color: #007acc;
  }

  /* The twelve knobs that had no door. Folded away by default because most of
     them are rarely touched, but present — the alternative was hand-editing
     providers.json, and that is how a measured experiment came to be set on the
     wrong field. */
  .supervisor-flags {
    border: 1px solid #333;
    border-radius: 6px;
    padding: 8px 12px;
    background: #202020;
  }

  .supervisor-flags > summary {
    cursor: pointer;
    color: #cfcfcf;
    font-size: 0.9rem;
    padding: 2px 0;
  }

  .supervisor-flags > summary:hover {
    color: #fff;
  }

  .supervisor-flags[open] > summary {
    margin-bottom: 10px;
    border-bottom: 1px solid #333;
    padding-bottom: 8px;
  }

  .supervisor-flags .form-group {
    margin-bottom: 14px;
  }

  .supervisor-flags textarea {
    background: #2a2a2a;
    border: 1px solid #444;
    color: #fff;
    padding: 8px;
    border-radius: 4px;
    font-size: 0.85rem;
    font-family: 'Courier New', monospace;
    resize: vertical;
  }

  .supervisor-flags textarea:focus {
    outline: none;
    border-color: #007acc;
  }

  .radio-group {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .radio-group label {
    display: flex;
    align-items: center;
    gap: 8px;
    color: #ccc;
  }

  .help-text {
    margin: 0;
    font-size: 0.85rem;
    color: #999;
  }

  .kv-hint {
    text-decoration: underline dotted;
    cursor: help;
  }

  .help-text.warn {
    color: #ffc107;
  }

  /* Same treatment inline code and emphasis already get in .info-text, so a
     flag name reads as a flag name wherever it appears in this form. */
  .help-text code {
    background: rgba(255, 255, 255, 0.1);
    padding: 1px 5px;
    border-radius: 3px;
    font-family: 'Courier New', monospace;
    color: #90caf9;
  }

  .help-text strong {
    color: #fff;
  }

  .help-text.success {
    color: #28a745;
  }

  .input-with-button {
    display: flex;
    gap: 8px;
    align-items: center;
  }

  .input-with-button input {
    flex: 1;
  }

  .model-picker {
    margin-top: 6px;
  }

  .model-picker select {
    flex: 1;
    min-width: 0;
  }

  .btn-fetch {
    background: #007acc;
    color: #fff;
    border: none;
    border-radius: 4px;
    padding: 8px 12px;
    cursor: pointer;
    font-size: 1rem;
    min-width: 40px;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .btn-fetch:hover:not(:disabled) {
    background: #005a9e;
  }

  .btn-fetch:disabled {
    background: #666;
    cursor: not-allowed;
  }

  .warn {
    color: #ffc107;
  }

  .add-provider-form {
    display: flex;
    flex-direction: column;
    gap: 15px;
    max-width: 500px;
  }

  .add-provider-form h3 {
    margin: 0;
    color: #fff;
  }

  .form-info {
    background: #252525;
    border-radius: 4px;
    padding: 12px;
    border: 1px solid #333;
  }

  .form-info p {
    margin: 0;
    margin-bottom: 8px;
    color: #ccc;
    font-size: 0.9rem;
  }

  .form-info p:last-child {
    margin-bottom: 0;
  }

  .save-message {
    padding: 12px 20px;
    margin: 0 20px 20px;
    border-radius: 4px;
    font-size: 0.9rem;
  }

  .save-message.success {
    background: #28a745;
    color: #fff;
  }

  .save-message.error {
    background: #dc3545;
    color: #fff;
    white-space: pre-line;
  }

  /* Query Model Info Button */
  .btn-query-info {
    background: #007bff;
    color: #fff;
    border: none;
    padding: 8px 16px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 0.9rem;
    margin-top: 10px;
  }

  .btn-query-info:hover {
    background: #0056b3;
  }

  /* Custom Context Window Input */
  .custom-context-input {
    margin-top: 8px;
    width: 100%;
    padding: 8px;
    border: 1px solid #444;
    background: #2a2a2a;
    color: #fff;
    border-radius: 4px;
  }

  .sampling-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
    gap: 8px;
    margin-top: 6px;
  }
  .sampling-field label {
    display: block;
    font-size: 0.8rem;
    color: #aaa;
    margin-bottom: 3px;
    font-family: monospace;
  }
  .sampling-field input {
    width: 100%;
    padding: 6px 8px;
    border: 1px solid #444;
    background: #2a2a2a;
    color: #fff;
    border-radius: 4px;
  }

  /* Model Info Modal */
  .model-info-modal {
    max-width: 700px;
  }

  .model-info-content {
    padding: 0;
  }

  .info-section {
    padding: 20px;
    border-bottom: 1px solid #333;
  }

  .info-section:last-child {
    border-bottom: none;
  }

  .info-section h3 {
    margin: 0 0 15px 0;
    font-size: 1.1rem;
    color: #fff;
  }

  .detected-value {
    font-size: 1.1rem;
    margin: 10px 0;
    padding: 14px;
    background: rgba(0, 123, 255, 0.1);
    border-radius: 6px;
    border-left: 4px solid #007bff;
    color: #e0e0e0;
    line-height: 1.6;
  }

  .detected-value strong {
    color: #90caf9;
  }

  .btn-use-detected {
    background: #28a745;
    color: #fff;
    border: none;
    padding: 10px 20px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 0.9rem;
    margin-top: 10px;
  }

  .btn-use-detected:hover {
    background: #218838;
  }

  .details-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 10px;
  }

  .details-grid p {
    margin: 5px 0;
    padding: 12px;
    background: #2a2a2a;
    border-radius: 4px;
    color: #e0e0e0;
    line-height: 1.5;
  }

  .details-grid p strong {
    color: #90caf9;
  }

  .modelfile-section,
  .parameters-section {
    padding: 15px 20px;
    border-top: 1px solid #333;
  }

  .modelfile-section summary,
  .parameters-section summary {
    cursor: pointer;
    font-weight: bold;
    user-select: none;
    color: #e0e0e0;
  }

  .modelfile-section summary:hover,
  .parameters-section summary:hover {
    color: #90caf9;
  }

  .modelfile-section summary h3,
  .parameters-section summary h3 {
    display: inline;
    font-size: 1rem;
  }

  .modelfile-content,
  .parameters-content {
    background: #1a1a1a;
    padding: 15px;
    border-radius: 4px;
    overflow-x: auto;
    font-size: 0.85rem;
    line-height: 1.6;
    margin-top: 10px;
    white-space: pre-wrap;
    word-wrap: break-word;
    color: #d0d0d0;
    border: 1px solid #333;
  }

  /* Info boxes */
  .info-box {
    padding: 16px;
    border-radius: 6px;
    margin: 10px 0;
    border: 2px solid;
  }

  .warning-box {
    background: rgba(255, 193, 7, 0.1);
    border-color: #ffc107;
  }

  .ok-box {
    background: rgba(76, 175, 80, 0.1);
    border-color: #4caf50;
  }
  .ok-box .info-title {
    color: #4caf50;
  }

  .info-title {
    font-weight: bold;
    font-size: 1rem;
    margin: 0 0 10px 0;
    color: #ffc107;
  }

  .info-text {
    margin: 8px 0;
    line-height: 1.6;
    color: #e0e0e0;
  }

  .info-text code {
    background: rgba(255, 255, 255, 0.1);
    padding: 2px 6px;
    border-radius: 3px;
    font-family: 'Courier New', monospace;
    color: #90caf9;
  }

  .info-text strong {
    color: #fff;
  }

  .loading-state,
  .error-state {
    padding: 40px 20px;
    text-align: center;
  }

  .loading-state p {
    color: #999;
    font-size: 1rem;
  }

  .error-text {
    color: #dc3545;
    font-size: 1rem;
  }
</style>
