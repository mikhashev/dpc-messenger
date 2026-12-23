/**
 * The music settings form's shape and its two pure helpers (config-parity card
 * THE-MUSIC-FILE-TRANSFER-VISION-AND-KNOWLEDGE-KEYS-HAVE-NO-CONTROL-IN-THE-UI, order 7):
 * the `[music]` keys the Create panel's engine form and the player's settings form
 * cover, the answer normalised into that shape whatever the command said, and the
 * payload of only the keys a save changed — a key left out keeps its stored value.
 *
 * The defaults and kinds mirror the backend readers, not guesses: the ports are
 * whole numbers 0..65535 (0 = a free port at each start, as the writer accepts), the idle figures numbers of at least 0,
 * `yue2_max_seq` a whole number of at least 0 (0 = the model context), the queue
 * limits at least 1, `yue2_backbone` stock, the devices CUDA0, Vulkan0,
 * MTL0, CPU or empty (the engine picks), and every path empty = its default folder.
 */

/** The `[music]` keys the two music forms cover, as the command answers them. */
export interface MusicSettings {
    // acestep.cpp — read at every start of that engine
    acestep_binary: string;
    acestep_models_dir: string;
    acestep_port: number;
    acestep_idle_stop_s: number;
    acestep_device: string;
    // yue2.cpp — read at every start of that engine
    yue2_binary: string;
    yue2_models_dir: string;
    yue2_backbone: string;
    yue2_port: number;
    yue2_idle_stop_s: number;
    yue2_adapters_dir: string;
    yue2_instrumental_adapter: string;
    yue2_device: string;
    yue2_max_seq: number;
    // audio.cpp (ADR-058) — read at every start of that engine
    audiocpp_binary: string;
    audiocpp_port: number;
    audiocpp_idle_stop_s: number;
    audiocpp_models_dir: string;
    // the precision of each audio.cpp package (audio.cpp's own words) — read at every job
    audiocpp_mel_band_roformer_precision: string;
    audiocpp_ace_music_precision: string;
    /** ACE-Step 1.5 Turbo on audio.cpp (family `ace_step`; acestep.cpp's own key is `acestep`, a different word). */
    audiocpp_ace_step_precision: string;
    audiocpp_qwen3_asr_precision: string;
    audiocpp_gigaam_asr_precision: string;
    /** One precision for every YuE2 package audio.cpp runs (RS-FTW 4.6B v2 and v1). */
    audiocpp_yue2_precision: string;
    // the agent job limits — read at every propose
    agent_queue_max: number;
    turn_jobs_max: number;
    // the describer of a same-style song — read at every describe
    describe_alias: string;
    // live lyrics keys
    auto_align_lyrics: boolean;
    lrclib_enabled: boolean;
    /** Which speech-recognition model the lyrics' Transcribe runs (`LYRICS_TRANSCRIBERS`) — read at every Transcribe. */
    lyrics_transcriber: string;
    // the player's keys
    export_dir: string;
    stream_ranges_linux: boolean;
    stream_port: number;
    poll_interval_s: number;
}

/** The backbones yue2.cpp loads, which a start by hand may name (`music/job_schemas.py` YUE2_CPP_BACKBONES); the
 *  RS-FTW backbones run on audio.cpp and are picked per job in the Create form. */
export const YUE2_BACKBONES: readonly string[] = ['stock'];

/** The `--device` spellings the engines document; '' = the engine picks the best device. */
export const ENGINE_DEVICES: readonly string[] = ['', 'CUDA0', 'Vulkan0', 'MTL0', 'CPU'];

/** The precisions audio.cpp offers for each package DPC runs (core `music/audiocpp.py` *_PRECISIONS). */
export const MEL_BAND_ROFORMER_PRECISIONS: readonly string[] = ['q8_0', 'f16'];
export const ACE_MUSIC_PRECISIONS: readonly string[] = ['q4_0', 'q8_0', 'f16'];
export const ACE_STEP_PRECISIONS: readonly string[] = ['bf16', 'q8_0'];
export const QWEN3_ASR_PRECISIONS: readonly string[] = ['q8_0', 'f16'];
export const GIGAAM_ASR_PRECISIONS: readonly string[] = ['q8_0', 'f16'];
export const YUE2_PRECISIONS: readonly string[] = ['q8_0', 'bf16'];

/** The speech-recognition models the lyrics' Transcribe can run, in audio.cpp's family words (core
 *  `music/lyrics.py` LYRICS_TRANSCRIBERS). `whisper` is the voice provider and the default for now. */
export const LYRICS_TRANSCRIBERS: readonly { value: string; label: string }[] = [
    { value: 'whisper', label: 'Whisper (voice provider)' },
    { value: 'qwen3_asr', label: 'Qwen3-ASR (audio.cpp)' },
    { value: 'gigaam_asr', label: 'GigaAM v4 (audio.cpp, Russian and English)' },
];

/** The Describe modes offered by the settings select (`auto` / `none`, core `music/describe.py`). */
export const DESCRIBE_MODES: readonly { value: string; label: string }[] = [
    { value: 'auto', label: 'Auto (Music Flamingo 2601 on audio.cpp)' },
    { value: 'none', label: 'Off' },
];

/** Values treated as Off when read from `[music] describe_alias` (core `music/describe.py` DESCRIBE_OFF_WORDS). */
export const DESCRIBE_OFF_WORDS: readonly string[] = ['', 'none', 'off', 'false', '0'];

/** Normalise `[music] describe_alias` for the settings form: `auto` and `audiocpp` map to `'auto'`,
 *  off-words map to `'none'`, and any legacy/custom provider alias is preserved verbatim so it is
 *  never silently rewritten or overwritten when saving unrelated fields. */
export function normaliseDescribeAlias(raw: unknown): string {
    if (typeof raw !== 'string') return 'auto';
    const trimmed = raw.trim();
    const low = trimmed.toLowerCase();
    if (low === 'auto' || low === 'audiocpp') return 'auto';
    if (DESCRIBE_OFF_WORDS.includes(low)) return 'none';
    return trimmed;
}

/** True when `value` holds a retired/custom llama-server provider alias rather than `'auto'` or `'none'`. */
export function isLegacyDescribeAlias(value: string): boolean {
    return value !== 'auto' && value !== 'none';
}

/** Warning shown beside the Describe select when `config.ini` holds a legacy/custom alias. */
export function describeLegacyWarning(alias: string, capsReason?: string | null): string {
    if (!isLegacyDescribeAlias(alias)) return '';
    if (typeof capsReason === 'string' && capsReason.trim()) return capsReason.trim();
    return `config.ini has describe_alias = "${alias}", but the llama-server describer has been retired so Describe is off — pick Auto to use Music Flamingo 2601 on audio.cpp, or Off to leave it disabled.`;
}

/** The reader's own defaults, shown while the form waits for the command's answer. */
export function emptyMusicSettings(): MusicSettings {
    return {
        acestep_binary: '', acestep_models_dir: '', acestep_port: 9995, acestep_idle_stop_s: 300,
        acestep_device: '',
        yue2_binary: '', yue2_models_dir: '', yue2_backbone: 'stock', yue2_port: 9994,
        yue2_idle_stop_s: 300, yue2_adapters_dir: '', yue2_instrumental_adapter: '',
        yue2_device: '', yue2_max_seq: 0,
        audiocpp_binary: '', audiocpp_port: 9993, audiocpp_idle_stop_s: 300, audiocpp_models_dir: '',
        audiocpp_mel_band_roformer_precision: 'f16', audiocpp_ace_music_precision: 'q8_0',
        audiocpp_ace_step_precision: 'bf16',
        audiocpp_qwen3_asr_precision: 'q8_0', audiocpp_gigaam_asr_precision: 'f16',
        audiocpp_yue2_precision: 'q8_0',
        agent_queue_max: 2, turn_jobs_max: 1, describe_alias: 'auto',
        auto_align_lyrics: true, lrclib_enabled: true, lyrics_transcriber: 'whisper',
        export_dir: '', stream_ranges_linux: true, stream_port: 9996, poll_interval_s: 60,
    };
}

/** `value` as a finite number of at least `min`, else `fallback` — a number input must
 *  never hold NaN or a figure the writer would refuse. */
export function numberOr(value: unknown, min: number, fallback: number): number {
    const n = typeof value === 'number' ? value : Number(value);
    return Number.isFinite(n) && n >= min ? n : fallback;
}

/** The command's answer in the form's shape, whatever the backend said (an error path,
 *  an older build): numbers and booleans coerced, text trimmed, enums kept only when
 *  the reader knows them. */
export function normaliseMusicSettings(data: any): MusicSettings {
    const base = emptyMusicSettings();
    const text = (key: string, fallback: string): string =>
        typeof data?.[key] === 'string' ? data[key].trim() : fallback;
    const figure = (key: string, fallback: number, min: number): number =>
        numberOr(data?.[key], min, fallback);
    const flag = (key: string, fallback: boolean): boolean =>
        typeof data?.[key] === 'boolean' ? data[key] : fallback;
    const choice = (key: string, offered: readonly string[], fallback: string): string => {
        const value = text(key, fallback).toLowerCase();
        return offered.includes(value) ? value : fallback;
    };
    const backbone = text('yue2_backbone', base.yue2_backbone);
    return {
        acestep_binary: text('acestep_binary', base.acestep_binary),
        acestep_models_dir: text('acestep_models_dir', base.acestep_models_dir),
        acestep_port: figure('acestep_port', base.acestep_port, 0),
        acestep_idle_stop_s: figure('acestep_idle_stop_s', base.acestep_idle_stop_s, 0),
        acestep_device: ENGINE_DEVICES.includes(text('acestep_device', '')) ? text('acestep_device', '') : '',
        yue2_binary: text('yue2_binary', base.yue2_binary),
        yue2_models_dir: text('yue2_models_dir', base.yue2_models_dir),
        yue2_backbone: YUE2_BACKBONES.includes(backbone) ? backbone : base.yue2_backbone,
        yue2_port: figure('yue2_port', base.yue2_port, 0),
        yue2_idle_stop_s: figure('yue2_idle_stop_s', base.yue2_idle_stop_s, 0),
        yue2_adapters_dir: text('yue2_adapters_dir', base.yue2_adapters_dir),
        yue2_instrumental_adapter: text('yue2_instrumental_adapter', base.yue2_instrumental_adapter),
        yue2_device: ENGINE_DEVICES.includes(text('yue2_device', '')) ? text('yue2_device', '') : '',
        yue2_max_seq: figure('yue2_max_seq', base.yue2_max_seq, 0),
        audiocpp_binary: text('audiocpp_binary', base.audiocpp_binary),
        audiocpp_port: figure('audiocpp_port', base.audiocpp_port, 0),
        audiocpp_idle_stop_s: figure('audiocpp_idle_stop_s', base.audiocpp_idle_stop_s, 0),
        audiocpp_models_dir: text('audiocpp_models_dir', base.audiocpp_models_dir),
        audiocpp_mel_band_roformer_precision: choice('audiocpp_mel_band_roformer_precision', MEL_BAND_ROFORMER_PRECISIONS,
                                                     base.audiocpp_mel_band_roformer_precision),
        audiocpp_ace_music_precision: choice('audiocpp_ace_music_precision', ACE_MUSIC_PRECISIONS,
                                             base.audiocpp_ace_music_precision),
        audiocpp_ace_step_precision: choice('audiocpp_ace_step_precision', ACE_STEP_PRECISIONS,
                                            base.audiocpp_ace_step_precision),
        audiocpp_qwen3_asr_precision: choice('audiocpp_qwen3_asr_precision', QWEN3_ASR_PRECISIONS,
                                             base.audiocpp_qwen3_asr_precision),
        audiocpp_gigaam_asr_precision: choice('audiocpp_gigaam_asr_precision', GIGAAM_ASR_PRECISIONS,
                                              base.audiocpp_gigaam_asr_precision),
        audiocpp_yue2_precision: choice('audiocpp_yue2_precision', YUE2_PRECISIONS, base.audiocpp_yue2_precision),
        agent_queue_max: figure('agent_queue_max', base.agent_queue_max, 1),
        turn_jobs_max: figure('turn_jobs_max', base.turn_jobs_max, 1),
        describe_alias: normaliseDescribeAlias(data?.describe_alias),
        auto_align_lyrics: flag('auto_align_lyrics', base.auto_align_lyrics),
        lrclib_enabled: flag('lrclib_enabled', base.lrclib_enabled),
        lyrics_transcriber: choice('lyrics_transcriber', LYRICS_TRANSCRIBERS.map((t) => t.value), base.lyrics_transcriber),
        export_dir: text('export_dir', base.export_dir),
        stream_ranges_linux: flag('stream_ranges_linux', base.stream_ranges_linux),
        stream_port: figure('stream_port', base.stream_port, 0),
        poll_interval_s: figure('poll_interval_s', base.poll_interval_s, 0.1),
    };
}

/** Only the keys whose draft differs from what was loaded — a save leaves every other
 *  key's stored value alone, so two forms never rewrite each other's keys. */
export function musicSettingsPayload(loaded: MusicSettings, draft: MusicSettings): Record<string, unknown> {
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(draft) as (keyof MusicSettings)[]) {
        if (loaded[key] !== draft[key]) out[key] = draft[key];
    }
    return out;
}
