// The music settings save as they change (the settings under the player's gear): the rules the
// form (components/music/MusicSettings.svelte) leans on, kept apart so they are tested without a mount.

import type { MusicSettings } from './musicSettings';
import type { MusicAnswer } from './musicPlayer';

/** The gear's sections, in the order they are drawn. */
export const MUSIC_SETTINGS_SECTIONS = ['player', 'engines', 'lyrics', 'describe'] as const;
export type MusicSettingsSection = (typeof MUSIC_SETTINGS_SECTIONS)[number];

/** Which section holds each `[music]` key. Every key of `MusicSettings` is here once. */
export const SETTINGS_SECTION_OF: Record<keyof MusicSettings, MusicSettingsSection> = {
    export_dir: 'player', stream_port: 'player', poll_interval_s: 'player', stream_ranges_linux: 'player',
    acestep_binary: 'engines', acestep_models_dir: 'engines', acestep_port: 'engines',
    acestep_idle_stop_s: 'engines', acestep_device: 'engines',
    yue2_binary: 'engines', yue2_models_dir: 'engines', yue2_backbone: 'engines', yue2_port: 'engines',
    yue2_idle_stop_s: 'engines', yue2_adapters_dir: 'engines', yue2_instrumental_adapter: 'engines',
    yue2_device: 'engines', yue2_max_seq: 'engines',
    audiocpp_binary: 'engines', audiocpp_port: 'engines', audiocpp_idle_stop_s: 'engines',
    audiocpp_models_dir: 'engines', audiocpp_mel_band_roformer_precision: 'engines',
    audiocpp_ace_music_precision: 'engines', audiocpp_qwen3_asr_precision: 'engines',
    audiocpp_gigaam_asr_precision: 'engines', audiocpp_yue2_precision: 'engines',
    vocal_separator_python: 'engines', vocal_separator_models_dir: 'engines', vocal_separator_device: 'engines',
    agent_queue_max: 'engines', turn_jobs_max: 'engines',
    auto_align_lyrics: 'lyrics', lrclib_enabled: 'lyrics', lyrics_transcriber: 'lyrics',
    describe_alias: 'describe',
};

/**
 * The form after a fresh load: a key the person changed and no save has taken yet (`held`)
 * keeps the form's value, every other key takes the loaded one. A load that lands while a
 * field is being edited, or after a refused save, must not put the older value back.
 */
export function mergeLoaded(draft: MusicSettings, loaded: MusicSettings, held: ReadonlySet<string>): MusicSettings {
    const out = { ...loaded } as Record<string, unknown>;
    for (const key of Object.keys(draft)) {
        if (held.has(key)) out[key] = (draft as unknown as Record<string, unknown>)[key];
    }
    return out as unknown as MusicSettings;
}

/**
 * Runs `run` one at a time. A request that arrives while a run is going asks for one more run
 * after it, however many arrive: the run reads the form as it is then, so the latest value is
 * the one that is sent last and an older save can never land after a newer one.
 */
export function createSerialRunner(run: () => Promise<void>): () => Promise<void> {
    let running = false;
    let again = false;
    return async function request(): Promise<void> {
        if (running) {
            again = true;
            return;
        }
        running = true;
        try {
            do {
                again = false;
                await run();
            } while (again);
        } finally {
            running = false;
        }
    };
}

/** The settings to send for `keys`: the stored copy with only those keys taken from the form,
 *  so a key the person did not touch (or whose save was refused) is never in the payload. */
export function draftForKeys(stored: MusicSettings, form: MusicSettings, keys: Iterable<string>): MusicSettings {
    const out = { ...stored } as Record<string, unknown>;
    for (const key of keys) out[key] = (form as unknown as Record<string, unknown>)[key];
    return out as unknown as MusicSettings;
}

/** What the autosave needs from its form. */
export interface AutosaveDeps {
    /** The loaded copy the next payload is compared with. */
    stored(): MusicSettings;
    /** The form as it is now (read when a save starts, so the latest value is the one sent). */
    form(): MusicSettings;
    /** Sends the settings (only the keys that differ from the stored copy go out). */
    save(draft: MusicSettings): Promise<MusicAnswer<Record<string, any>>>;
    onSaving(on: boolean): void;
    /** These keys were written: "Saved" shows beside them. */
    onSaved(keys: string[]): void;
    /** The core refused: the message shows beside these keys, and their values stay in the form. */
    onRefused(keys: string[], message: string): void;
    /** These keys start a new try: any earlier refusal beside them goes. */
    onCleared(keys: string[]): void;
}

/**
 * Save as the settings change. `commit(key)` is called when a select or a checkbox changes, or a
 * text field loses focus. Only the committed keys are sent, so a key whose save was refused is not
 * sent again with the next change of another key; saves run one at a time.
 */
export function createAutosave(deps: AutosaveDeps) {
    const dirty = new Set<string>();

    async function run(): Promise<void> {
        const keys = [...dirty];
        dirty.clear();
        if (!keys.length) return;
        const stored = deps.stored();
        const form = deps.form();
        // A change put back to the stored value sends nothing and shows nothing.
        const changed = keys.filter(k => (form as any)[k] !== (stored as any)[k]);
        deps.onCleared(keys);
        if (!changed.length) return;
        deps.onSaving(true);
        try {
            const a = await deps.save(draftForKeys(stored, form, changed));
            if (a.ok) {
                deps.onSaved(changed);
            } else if (a.field && changed.includes(a.field)) {
                // The core named the key at fault and wrote nothing: that key shows the refusal, the others go again.
                deps.onRefused([a.field], a.message);
                for (const k of changed) if (k !== a.field) dirty.add(k);
            } else {
                deps.onRefused(changed, a.message);
            }
        } finally {
            deps.onSaving(false);
        }
        // Keys put back in the queue, or changed during the save, go in the runner's next round.
        if (dirty.size) void request();
    }

    const request = createSerialRunner(run);

    return {
        commit(key: string): Promise<void> {
            dirty.add(key);
            return request();
        },
        /** The keys changed and not yet sent. */
        pending: (): ReadonlySet<string> => dirty,
    };
}
