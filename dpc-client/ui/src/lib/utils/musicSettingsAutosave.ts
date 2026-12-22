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
    audiocpp_ace_music_precision: 'engines', audiocpp_ace_step_precision: 'engines',
    audiocpp_qwen3_asr_precision: 'engines',
    audiocpp_gigaam_asr_precision: 'engines', audiocpp_yue2_precision: 'engines',
    vocal_separator_python: 'engines', vocal_separator_models_dir: 'engines', vocal_separator_device: 'engines',
    agent_queue_max: 'engines', turn_jobs_max: 'engines',
    auto_align_lyrics: 'lyrics', lrclib_enabled: 'lyrics', lyrics_transcriber: 'lyrics',
    describe_alias: 'describe',
};

/** Shown beside a number field that is empty or not a number; nothing is sent for it. */
export const NUMBER_NEEDED_TEXT = 'Enter a number';

/** Same value, NaN included (`NaN === NaN` is false, which would make a refused NaN look like a new edit for ever). */
const same = (a: unknown, b: unknown): boolean => Object.is(a, b) || a === b;

/** An empty or invalid number input binds null or undefined (or NaN): not a value to send. */
export function isMissingNumber(stored: unknown, value: unknown): boolean {
    return typeof stored === 'number' && (typeof value !== 'number' || !Number.isFinite(value));
}

/**
 * The form after a fresh load: a key the person changed and no save has taken yet (`held`)
 * keeps the form's value, every other key takes the loaded one. A key whose form value differs
 * from `previous` (the copy the form was last merged with) is an edit too, typed but not yet
 * committed, and is kept the same way. A load that lands while a field is being edited, while its
 * save is in flight, or after a refused save, must not put the older value back.
 */
export function mergeLoaded(
    draft: MusicSettings, loaded: MusicSettings, held: ReadonlySet<string>, previous?: MusicSettings,
): MusicSettings {
    const out = { ...loaded } as Record<string, unknown>;
    const d = draft as unknown as Record<string, unknown>;
    const prev = previous as unknown as Record<string, unknown> | undefined;
    for (const key of Object.keys(draft)) {
        if (held.has(key) || (prev && d[key] !== prev[key])) out[key] = d[key];
    }
    return out as unknown as MusicSettings;
}

/**
 * The form after keys were saved: the core stores a value normalised (a path is stripped, a number
 * coerced), so a saved key whose form value is still the one that was sent takes the stored one;
 * a key the person changed again while the save ran keeps their newer value. Without this the form
 * differs from the stored copy for good and a Download that waits on the key never opens.
 */
export function adoptSaved(
    draft: MusicSettings, stored: MusicSettings, sent: Readonly<Record<string, unknown>>, keys: Iterable<string>,
): MusicSettings {
    const out = { ...draft } as unknown as Record<string, unknown>;
    const d = draft as unknown as Record<string, unknown>;
    const s = stored as unknown as Record<string, unknown>;
    for (const k of keys) if (k in sent && d[k] === sent[k] && k in s) out[k] = s[k];
    return out as unknown as MusicSettings;
}

/**
 * The copy the form was last merged with, after keys were saved: those keys now stand at the value that was sent.
 * Without it a key put back to its older value during the save (A, then B sent, then A again, no blur) looks
 * unchanged against the older copy and the load of B overwrites the person's A.
 */
export function markSent(
    previous: MusicSettings, sent: Readonly<Record<string, unknown>>, keys: Iterable<string>,
): MusicSettings {
    const out = { ...previous } as unknown as Record<string, unknown>;
    for (const k of keys) if (k in sent) out[k] = sent[k];
    return out as unknown as MusicSettings;
}

/**
 * Runs `run` one at a time. A request that arrives while a run is going asks for one more run
 * after it, however many arrive: the run reads the form as it is then, so the latest value is
 * the one that is sent last and an older save can never land after a newer one. Every request
 * returns the promise of the whole chain, so a caller can wait until the saves are done.
 */
export function createSerialRunner(run: () => Promise<void>): () => Promise<void> {
    let current: Promise<void> | null = null;
    let again = false;
    return function request(): Promise<void> {
        if (current) {
            again = true;
            return current;
        }
        current = (async () => {
            try {
                do {
                    again = false;
                    await run();
                } while (again);
            } finally {
                current = null;
            }
        })();
        return current;
    };
}

/** The settings to send for `keys`: the stored copy with only those keys taken from the form,
 *  so a key the person did not touch (or whose save was refused) is never in the payload. */
export function draftForKeys(stored: MusicSettings, form: MusicSettings, keys: Iterable<string>): MusicSettings {
    const out = { ...stored } as Record<string, unknown>;
    for (const key of keys) out[key] = (form as unknown as Record<string, unknown>)[key];
    return out as unknown as MusicSettings;
}

/** The `[music]` keys a package's Download depends on: its precision (when it has one), where the
 *  packages live and the server that runs them. */
export function audioCppDownloadKeys(family: string, hasSetting: boolean): string[] {
    const precision: Record<string, string> = {
        mel_band_roformer: 'audiocpp_mel_band_roformer_precision',
        ace_music: 'audiocpp_ace_music_precision',
        ace_step: 'audiocpp_ace_step_precision',
        yue2: 'audiocpp_yue2_precision',
        qwen3_asr: 'audiocpp_qwen3_asr_precision',
        gigaam_asr: 'audiocpp_gigaam_asr_precision',
    };
    // A family without its own key depends on none: never another family's precision.
    const own = hasSetting && precision[family] ? [precision[family]] : [];
    return [...own, 'audiocpp_models_dir', 'audiocpp_binary'];
}

/** The key the audio.cpp server's own Download depends on: a path of the person's own is run instead of it. */
export const AUDIOCPP_SERVER_DOWNLOAD_KEYS: readonly string[] = ['audiocpp_binary'];

/** The keys the vocal separator's "Install model files" depends on. */
export const SEPARATOR_DOWNLOAD_KEYS: readonly string[] = [
    'vocal_separator_python', 'vocal_separator_models_dir', 'vocal_separator_device',
];

/** The names of the fields a Download depends on, as the gear shows them (a precision sits in the package's own row). */
const DOWNLOAD_KEY_NAMES: Record<string, string> = {
    audiocpp_binary: '"audio.cpp server" above',
    audiocpp_models_dir: '"audio.cpp model packages folder" above',
    vocal_separator_python: '"Vocal separator Python" above',
    vocal_separator_models_dir: '"Vocal separator checkpoint folder" above',
    vocal_separator_device: '"Vocal separator device" above',
};

/**
 * What an `unsaved` Download says (Mike, team chat 945: the person must see what to do): the fields among `keys`
 * whose form value is not the stored one, named as on screen, e.g.
 * `Fix "audio.cpp model packages folder" above, then Download.`; '' when none differs. `action` is the button's
 * word ('Install model files' beside the separator's). With `refused` given (the keys the core refused), only those
 * are named: a value still being typed is not told to be fixed. Three or more read "A, B and C".
 */
export function fixFirstText(
    keys: readonly string[], form: MusicSettings, stored: MusicSettings, action = 'Download', refused?: Iterable<string>,
): string {
    const f = form as unknown as Record<string, unknown>;
    const s = stored as unknown as Record<string, unknown>;
    const only = refused ? new Set(refused) : null;
    const names = [...new Set(
        keys.filter(k => !same(f[k], s[k]) && (!only || only.has(k))).map(k => DOWNLOAD_KEY_NAMES[k] ?? 'the precision in this row'),
    )];
    if (!names.length) return '';
    const list = names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}` : names[0];
    return `Fix ${list}, then ${action}.`;
}

/**
 * Whether a Download may run: `busy` while a save for one of `keys` is queued or in flight, or the
 * follow-up reload of the jobs is running; `unsaved` when the form differs from the stored copy
 * (a refused value); else `ready`.
 */
export function downloadState(
    keys: readonly string[],
    ctx: {
        held: ReadonlySet<string>; refreshing: boolean; form: MusicSettings; stored: MusicSettings;
        /** The keys whose follow-up reload is running: when given, only a Download that depends on one waits for it
         *  (`refreshing` is then ignored), so editing an unrelated field does not flash "Saving…" on every row. */
        refreshingKeys?: readonly string[];
    },
): 'busy' | 'unsaved' | 'ready' {
    const reloading = ctx.refreshingKeys ? keys.some(k => ctx.refreshingKeys!.includes(k)) : ctx.refreshing;
    if (reloading || keys.some(k => ctx.held.has(k))) return 'busy';
    const f = ctx.form as unknown as Record<string, unknown>;
    const s = ctx.stored as unknown as Record<string, unknown>;
    return keys.some(k => f[k] !== s[k]) ? 'unsaved' : 'ready';
}

/** The warnings a written save carries (core `save_music_settings`: `warnings`, e.g. a provider alias the reserved
 *  describer word `audiocpp` hides): the non-empty strings, [] when the answer has none. The keys were still saved. */
export function saveWarnings(data: unknown): string[] {
    const list = (data as { warnings?: unknown } | null | undefined)?.warnings;
    if (!Array.isArray(list)) return [];
    return list.filter((w): w is string => typeof w === 'string' && w.trim() !== '').map(w => w.trim());
}

/** Enter in a text or number field commits it (a composing IME's Enter does not). */
export function commitsOnEnter(e: { key: string; isComposing?: boolean }, el: { tagName?: string; type?: string } | null): boolean {
    if (e.key !== 'Enter' || e.isComposing) return false;
    return el?.tagName === 'INPUT' && (el.type === 'text' || el.type === 'number');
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
    /** These keys were written: "Saved" shows beside them, with the save answer's `warnings` (`saveWarnings`). */
    onSaved(keys: string[], sent: Readonly<Record<string, unknown>>, warnings: string[]): void;
    /** The core refused: the message shows beside these keys, and their values stay in the form. */
    onRefused(keys: string[], message: string): void;
    /** These keys start a new try: any earlier refusal or "Saved" beside them goes. */
    onCleared(keys: string[]): void;
    /** The keys queued or in flight changed (a Download that depends on them waits). */
    onBusy?(keys: string[]): void;
}

/**
 * Save as the settings change. `commit(key)` is called when a select or a checkbox changes, or a
 * text field loses focus. Only the committed keys are sent, so a key whose save was refused is not
 * sent again with the next change of another key; saves run one at a time. A refusal of several
 * keys that names none of them is retried one key at a time, so the bad one is told apart.
 */
export function createAutosave(deps: AutosaveDeps) {
    const dirty = new Set<string>();
    const inFlight = new Set<string>();
    /** The value each refused key had when it was refused: a flush does not send it again. */
    const refusedAt = new Map<string, unknown>();
    /** What the core said about each refused key, to say it again when Close finds the field back at that value. */
    const refusedWith = new Map<string, string>();
    /** The refused keys whose message is on screen now (a new try clears it). */
    const showing = new Set<string>();
    /** The value each key in flight is being saved with: a flush does not send it again while it runs. */
    const sentAt = new Map<string, unknown>();
    const asRecord = (x: MusicSettings) => x as unknown as Record<string, unknown>;

    function held(): ReadonlySet<string> {
        return new Set([...dirty, ...inFlight]);
    }
    function notify() {
        deps.onBusy?.([...held()]);
    }
    /** `sent` is the form as the attempt read it: a refusal belongs to the value that was sent, not to what the
     *  field holds by now. A key already changed since is remembered at the sent value and shows no message. */
    function refuse(keys: string[], message: string, sent: MusicSettings) {
        const now = asRecord(deps.form());
        const was = asRecord(sent);
        for (const k of keys) { refusedAt.set(k, was[k]); refusedWith.set(k, message); }
        const show = keys.filter(k => same(now[k], was[k]));
        for (const k of show) showing.add(k);
        if (show.length) deps.onRefused(show, message);
    }

    /** Send `keys` as they stand now; a refusal that cannot be pinned to one key is retried per key. */
    async function attempt(keys: string[]): Promise<void> {
        const stored = deps.stored();
        const form = deps.form();
        // A change put back to the stored value sends nothing and shows nothing.
        const changed = keys.filter(k => !same(asRecord(form)[k], asRecord(stored)[k]));
        const bad = changed.filter(k => isMissingNumber(asRecord(stored)[k], asRecord(form)[k]));
        if (bad.length) refuse(bad, NUMBER_NEEDED_TEXT, form);
        const send = changed.filter(k => !bad.includes(k));
        if (!send.length) return;
        for (const k of send) { inFlight.add(k); sentAt.set(k, asRecord(form)[k]); }
        notify();
        try {
            const a = await deps.save(draftForKeys(stored, form, send));
            if (a.ok) {
                for (const k of send) refusedAt.delete(k);
                deps.onSaved(send, Object.fromEntries(send.map(k => [k, asRecord(form)[k]])), saveWarnings(a.data));
            } else if (a.field && send.includes(a.field)) {
                // The core named the key at fault and wrote nothing: that key shows the refusal, the others go again.
                refuse([a.field], a.message, form);
                for (const k of send) if (k !== a.field) dirty.add(k);
            } else if (send.length > 1) {
                // The core refused the batch without naming a key (field "config"): find the bad one alone.
                for (const k of send) await attempt([k]);
            } else {
                refuse(send, a.message, form);
            }
        } finally {
            for (const k of send) { inFlight.delete(k); sentAt.delete(k); }
            notify();
        }
    }

    async function run(): Promise<void> {
        const keys = [...dirty];
        dirty.clear();
        if (!keys.length) return;
        deps.onCleared(keys);
        for (const k of keys) { refusedAt.delete(k); showing.delete(k); }
        deps.onSaving(true);
        try {
            await attempt(keys);
        } finally {
            deps.onSaving(false);
            notify();
        }
        // Keys put back in the queue, or changed during the save, go in the runner's next round.
        if (dirty.size) void request();
    }

    const request = createSerialRunner(run);

    return {
        commit(key: string): Promise<void> {
            dirty.add(key);
            notify();
            return request();
        },
        /** Commit every key whose form value differs from the stored one (a field that never got its
         *  `change`, as on close), except a refused value that has not changed since. Resolves when the saves are done. */
        flush(): Promise<void> {
            const stored = asRecord(deps.stored());
            const form = asRecord(deps.form());
            for (const k of Object.keys(form)) {
                if (same(form[k], stored[k])) continue;
                if (refusedAt.has(k) && same(refusedAt.get(k), form[k])) {
                    // Not sent again. A refusal that came while the field was being changed showed nothing (it belongs
                    // to the value sent); the field back at that value would let Close shut the card on it unsaid.
                    if (!showing.has(k)) {
                        showing.add(k);
                        deps.onRefused([k], refusedWith.get(k) ?? '');
                    }
                    continue;
                }
                if (sentAt.has(k) && same(sentAt.get(k), form[k])) continue;
                dirty.add(k);
            }
            notify();
            return request();
        },
        /** The keys changed and not yet sent. */
        pending: (): ReadonlySet<string> => dirty,
        /** The keys queued or in flight: a load must not put an older value over these. */
        held,
    };
}
