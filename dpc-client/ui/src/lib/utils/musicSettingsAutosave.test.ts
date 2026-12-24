import { describe, it, expect } from 'vitest';
import { emptyMusicSettings, musicSettingsPayload, type MusicSettings } from './musicSettings';
import {
    adoptSaved, audioCppDownloadKeys, commitsOnEnter, createAutosave, createSerialRunner, downloadState, draftForKeys,
    fixFirstText, isMissingNumber, markSent, mergeLoaded, NUMBER_NEEDED_TEXT, saveWarnings,
} from './musicSettingsAutosave';
import type { MusicAnswer } from './musicPlayer';
import settingsCard from '../components/music/MusicSettings.svelte?raw';
import player from '../components/music/MusicPlayer.svelte?raw';

// The rules of the autosave under the player's gear (components/music/MusicSettings.svelte).

const ok = (): MusicAnswer<Record<string, any>> => ({ ok: true, data: {} });
const refused = (message: string, field?: string): MusicAnswer<Record<string, any>> =>
    ({ ok: false, unavailable: false, code: 'bad', message, field });

/** A form wired to a fake backend: `sent` records each payload exactly as saveMusicSettingsForm would send it. */
function rig(answer: (payload: Record<string, unknown>) => Promise<MusicAnswer<Record<string, any>>> | MusicAnswer<Record<string, any>> = ok) {
    let stored: MusicSettings = emptyMusicSettings();
    const form: MusicSettings = emptyMusicSettings();
    const sent: Record<string, unknown>[] = [];
    const log: string[] = [];
    const busy: string[] = [];
    const auto = createAutosave({
        stored: () => stored,
        form: () => ({ ...form }),
        save: async (draft) => {
            const payload = musicSettingsPayload(stored, draft);
            sent.push(payload);
            const a = await answer(payload);
            if (a.ok) stored = { ...stored, ...payload } as MusicSettings;
            return a;
        },
        onSaving: (on) => log.push(on ? 'saving' : 'idle'),
        onSaved: (keys) => log.push(`saved:${keys.join(',')}`),
        onRefused: (keys, message) => log.push(`refused:${keys.join(',')}:${message}`),
        onCleared: (keys) => log.push(`cleared:${keys.join(',')}`),
        onBusy: (keys) => busy.push([...keys].sort().join(',')),
    });
    return { auto, form, sent, log, busy, stored: () => stored, setStored: (x: Partial<MusicSettings>) => { stored = { ...stored, ...x }; } };
}

describe('a checkbox or a select saves at once', () => {
    it('one commit sends that key alone and reports it saved', async () => {
        const r = rig();
        r.form.lrclib_enabled = false;
        await r.auto.commit('lrclib_enabled');
        expect(r.sent).toEqual([{ lrclib_enabled: false }]);
        expect(r.log).toContain('saved:lrclib_enabled');
    });

    it('a neighbouring input: a select picks a text value, and a number goes out as a number', async () => {
        const r = rig();
        r.form.lyrics_transcriber = 'gigaam_asr';
        r.form.audiocpp_port = 9000;
        await r.auto.commit('lyrics_transcriber');
        await r.auto.commit('audiocpp_port');
        expect(r.sent).toEqual([{ lyrics_transcriber: 'gigaam_asr' }, { audiocpp_port: 9000 }]);
    });
});

describe('a text field saves only when committed', () => {
    it('typing into the form alone sends nothing; the commit on blur sends the final text', async () => {
        const r = rig();
        r.form.describe_alias = 'a';
        r.form.describe_alias = 'al';
        r.form.describe_alias = 'alias';
        expect(r.sent).toEqual([]);
        await r.auto.commit('describe_alias');
        expect(r.sent).toEqual([{ describe_alias: 'alias' }]);
    });

    it('a change put back to the stored value sends nothing and shows no "Saved"', async () => {
        const r = rig();
        r.form.describe_alias = 'x';
        r.form.describe_alias = 'auto';
        await r.auto.commit('describe_alias');
        expect(r.sent).toEqual([]);
        expect(r.log.some(l => l.startsWith('saved:'))).toBe(false);
    });

    it('an empty text value is a value, not a skip', async () => {
        const r = rig();
        r.form.export_dir = '';
        r.form.audiocpp_binary = '';
        await r.auto.commit('export_dir');
        expect(r.sent).toEqual([]);
    });
});

describe('a refused save', () => {
    it('shows the message on the key, writes nothing, and the form keeps its value', async () => {
        const r = rig(() => refused('port out of range'));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        expect(r.log).toContain('refused:audiocpp_port:port out of range');
        expect(r.form.audiocpp_port).toBe(70000);
        expect(r.stored().audiocpp_port).toBe(emptyMusicSettings().audiocpp_port);
    });

    it('does not hold the next key back: only the changed key is sent, the refused one is not sent again', async () => {
        let refuse = true;
        const r = rig(p => (refuse && 'audiocpp_port' in p ? refused('bad port', 'audiocpp_port') : ok()));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        refuse = false;
        r.form.auto_align_lyrics = false;
        await r.auto.commit('auto_align_lyrics');
        expect(r.sent).toEqual([{ audiocpp_port: 70000 }, { auto_align_lyrics: false }]);
        expect(r.log).toContain('saved:auto_align_lyrics');
    });

    /** A rig whose first save waits at a gate, so the next commits queue into one batch. */
    function gated(answer: (p: Record<string, unknown>) => MusicAnswer<Record<string, any>>) {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        let first = true;
        const r = rig(async (p) => {
            if (first) { first = false; await gate; return ok(); }
            return answer(p);
        });
        r.form.describe_alias = 'one';
        const head = r.auto.commit('describe_alias');   // in flight, at the gate
        return { r, release, head };
    }

    it('when the core names one key of several, that key shows the message and the others are sent again', async () => {
        const { r, release, head } = gated(p => ('audiocpp_port' in p && 'lrclib_enabled' in p ? refused('bad port', 'audiocpp_port') : ok()));
        r.form.audiocpp_port = 70000;
        r.form.lrclib_enabled = false;
        void r.auto.commit('audiocpp_port'); void r.auto.commit('lrclib_enabled');
        release();
        await head;
        expect(r.sent[1]).toEqual({ lrclib_enabled: false, audiocpp_port: 70000 });
        expect(r.log).toContain('refused:audiocpp_port:bad port');
        expect(r.stored().lrclib_enabled).toBe(false);
        expect(r.stored().audiocpp_port).toBe(emptyMusicSettings().audiocpp_port);
    });

    it('a batch of two refused as "config" is retried key by key: the bad one shows the message, the good one is saved', async () => {
        const { r, release, head } = gated(p => (p.audiocpp_port === 70000 ? refused('port out of range', 'config') : ok()));
        r.form.audiocpp_port = 70000;
        r.form.lrclib_enabled = false;
        void r.auto.commit('audiocpp_port'); void r.auto.commit('lrclib_enabled');
        release();
        await head;
        expect(r.sent.slice(1)).toEqual([{ audiocpp_port: 70000, lrclib_enabled: false }, { audiocpp_port: 70000 }, { lrclib_enabled: false }]);
        expect(r.log).toContain('refused:audiocpp_port:port out of range');
        expect(r.log).not.toContain('refused:lrclib_enabled:port out of range');
        expect(r.log).toContain('saved:lrclib_enabled');
        expect(r.stored().lrclib_enabled).toBe(false);
    });

    it('a batch of two that are both bad: each shows its own message', async () => {
        const { r, release, head } = gated(() => refused('no', 'config'));
        r.form.stream_port = 70000;
        r.form.audiocpp_port = 70001;
        void r.auto.commit('stream_port'); void r.auto.commit('audiocpp_port');
        release();
        await head;
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual(['refused:stream_port:no', 'refused:audiocpp_port:no']);
    });

    it('a single key refused as "config" shows the message once and is not retried', async () => {
        const r = rig(() => refused('bad', 'config'));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        expect(r.sent).toEqual([{ audiocpp_port: 70000 }]);
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual(['refused:audiocpp_port:bad']);
    });

    it('editing the key again clears its message before the new try', async () => {
        let refuse = true;
        const r = rig(() => (refuse ? refused('no') : ok()));
        r.form.audiocpp_port = 0;
        await r.auto.commit('audiocpp_port');
        refuse = false;
        r.form.audiocpp_port = 9000;
        await r.auto.commit('audiocpp_port');
        expect(r.log.filter(l => l === 'cleared:audiocpp_port').length).toBe(2);
        expect(r.log[r.log.length - 1]).toBe('idle');
        expect(r.log).toContain('saved:audiocpp_port');
    });
});

describe('two saves in flight', () => {
    it('are serialised: the second starts after the first, and the last value is the last one sent', async () => {
        const order: string[] = [];
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        let first = true;
        const r = rig(async (p) => {
            order.push(`start:${JSON.stringify(p)}`);
            if (first) { first = false; await gate; }
            order.push('end');
            return ok();
        });
        r.form.audiocpp_idle_stop_s = 10;
        const a = r.auto.commit('audiocpp_idle_stop_s');
        r.form.audiocpp_idle_stop_s = 20;
        void r.auto.commit('audiocpp_idle_stop_s');   // while the first is in flight
        await Promise.resolve();
        expect(order).toEqual(['start:{"audiocpp_idle_stop_s":10}']);
        release();
        await a;
        expect(order).toEqual(['start:{"audiocpp_idle_stop_s":10}', 'end', 'start:{"audiocpp_idle_stop_s":20}', 'end']);
        expect(r.stored().audiocpp_idle_stop_s).toBe(20);
    });

    it('a request during a run asks for one more run, however many arrive', async () => {
        let runs = 0;
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        const request = createSerialRunner(async () => { runs += 1; if (runs === 1) await gate; });
        const first = request();
        void request(); void request(); void request();
        release();
        await first;
        expect(runs).toBe(2);
    });
});

describe('a load that lands while the form is held', () => {
    it('keeps the held keys (edited, or refused) and takes the loaded value for every other key', () => {
        const draft = { ...emptyMusicSettings(), audiocpp_port: 70000, describe_alias: 'typed', lrclib_enabled: true };
        const loaded = { ...emptyMusicSettings(), audiocpp_port: 9994, describe_alias: 'auto', lrclib_enabled: false };
        const merged = mergeLoaded(draft, loaded, new Set(['audiocpp_port', 'describe_alias']));
        expect(merged.audiocpp_port).toBe(70000);
        expect(merged.describe_alias).toBe('typed');
        expect(merged.lrclib_enabled).toBe(false);
    });

    it('nothing held: the form is the loaded copy', () => {
        const loaded = { ...emptyMusicSettings(), audiocpp_port: 1234 };
        expect(mergeLoaded(emptyMusicSettings(), loaded, new Set())).toEqual(loaded);
    });
});

describe('draftForKeys', () => {
    it('takes only the named keys from the form and the rest from the stored copy', () => {
        const stored = emptyMusicSettings();
        const form = { ...stored, audiocpp_port: 1, stream_port: 2 };
        const out = draftForKeys(stored, form, ['audiocpp_port']);
        expect(out.audiocpp_port).toBe(1);
        expect(out.stream_port).toBe(stored.stream_port);
    });
});

describe('an emptied number field', () => {
    it('is told "Enter a number" and nothing is sent (null, undefined and NaN alike)', async () => {
        for (const empty of [null, undefined, NaN]) {
            const r = rig();
            (r.form as any).audiocpp_port = empty;
            await r.auto.commit('audiocpp_port');
            expect(r.sent).toEqual([]);
            expect(r.log).toContain(`refused:audiocpp_port:${NUMBER_NEEDED_TEXT}`);
            expect(r.log.some(l => l.startsWith('saved:'))).toBe(false);
        }
    });

    it('a zero is a number and goes out; so does a text field that is emptied', async () => {
        const r = rig();
        r.form.audiocpp_idle_stop_s = 0;
        r.form.export_dir = 'x';
        await r.auto.commit('audiocpp_idle_stop_s');
        await r.auto.commit('export_dir');
        r.form.export_dir = '';
        await r.auto.commit('export_dir');
        expect(r.sent).toEqual([{ audiocpp_idle_stop_s: 0 }, { export_dir: 'x' }, { export_dir: '' }]);
    });

    it('in a batch the empty one is refused and the valid one is still saved', async () => {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        let first = true;
        const r = rig(async () => { if (first) { first = false; await gate; } return ok(); });
        r.form.describe_alias = 'one';
        const head = r.auto.commit('describe_alias');
        (r.form as any).audiocpp_port = null;
        r.form.lrclib_enabled = false;
        void r.auto.commit('audiocpp_port'); void r.auto.commit('lrclib_enabled');
        release();
        await head;
        expect(r.sent).toEqual([{ describe_alias: 'one' }, { lrclib_enabled: false }]);
        expect(r.log).toContain(`refused:audiocpp_port:${NUMBER_NEEDED_TEXT}`);
    });

    it('isMissingNumber: only a number-valued setting can be missing', () => {
        expect(isMissingNumber(9994, null)).toBe(true);
        expect(isMissingNumber(9994, 0)).toBe(false);
        expect(isMissingNumber('', null)).toBe(false);
        expect(isMissingNumber(true, undefined)).toBe(false);
    });
});

describe('a load landing while a field is held', () => {
    it('during a save in flight: the key being saved keeps the form value', async () => {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        const r = rig(async () => { await gate; return ok(); });
        r.form.describe_alias = 'mine';
        const p = r.auto.commit('describe_alias');
        expect(r.auto.pending().size).toBe(0);                    // queue is empty: it is in flight
        expect([...r.auto.held()]).toEqual(['describe_alias']);
        const loaded = { ...emptyMusicSettings(), describe_alias: 'old', audiocpp_port: 1234 };
        const merged = mergeLoaded(r.form, loaded, r.auto.held());
        expect(merged.describe_alias).toBe('mine');
        expect(merged.audiocpp_port).toBe(1234);
        release();
        await p;
        expect([...r.auto.held()]).toEqual([]);
        expect(r.busy[0]).toBe('describe_alias');
        expect(r.busy[r.busy.length - 1]).toBe('');
    });

    it('during typing (no commit yet): a key that differs from the last merged copy is kept', () => {
        const previous = emptyMusicSettings();
        const draft = { ...previous, describe_alias: 'typ' };
        const loaded = { ...previous, describe_alias: 'auto', lrclib_enabled: false };
        const merged = mergeLoaded(draft, loaded, new Set(), previous);
        expect(merged.describe_alias).toBe('typ');
        expect(merged.lrclib_enabled).toBe(false);
    });

    it('a number being typed is kept, and a typed field put back to the merged value takes the load', () => {
        const previous = emptyMusicSettings();
        const typed = mergeLoaded({ ...previous, audiocpp_port: 77 }, { ...previous, audiocpp_port: 5 }, new Set(), previous);
        expect(typed.audiocpp_port).toBe(77);
        const back = mergeLoaded({ ...previous }, { ...previous, audiocpp_port: 5 }, new Set(), previous);
        expect(back.audiocpp_port).toBe(5);
    });
});

describe('flush on close', () => {
    it('commits a field that never got its change event, and waits for the save', async () => {
        const r = rig();
        r.form.describe_alias = 'typed';
        await r.auto.flush();
        expect(r.sent).toEqual([{ describe_alias: 'typed' }]);
        expect(r.stored().describe_alias).toBe('typed');
    });

    it('waits for a save already in flight and sends the newer value after it', async () => {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        let first = true;
        const r = rig(async () => { if (first) { first = false; await gate; } return ok(); });
        r.form.describe_alias = 'one';
        void r.auto.commit('describe_alias');
        r.form.describe_alias = 'two';
        const done = r.auto.flush();
        release();
        await done;
        expect(r.sent).toEqual([{ describe_alias: 'one' }, { describe_alias: 'two' }]);
    });

    it('does not send a refused value again unless it changed (the neighbour: it changed)', async () => {
        const r = rig(() => refused('no'));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        await r.auto.flush();
        expect(r.sent.length).toBe(1);
        r.form.audiocpp_port = 70001;
        await r.auto.flush();
        expect(r.sent.length).toBe(2);
    });

    it('sends nothing when the form equals the stored copy', async () => {
        const r = rig();
        await r.auto.flush();
        expect(r.sent).toEqual([]);
    });

    /** A rig whose save of the port waits at a gate and then answers `answer`: the person types on while it runs. */
    function slowPort(answer: () => MusicAnswer<Record<string, any>>) {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        const r = rig(async () => { await gate; return answer(); });
        r.form.audiocpp_port = 70000;
        const sending = r.auto.commit('audiocpp_port');
        return { r, sending, release };
    }

    it('Close shows the refusal when the field is back, without a blur, at the value whose refusal came while it was changed (Anti #959)', async () => {
        const { r, sending, release } = slowPort(() => refused('port out of range'));
        r.form.audiocpp_port = 9998;           // typed over it while the save of 70000 runs; no blur
        release();
        await sending;
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual([]);   // the refusal belongs to 70000: nothing shown
        r.form.audiocpp_port = 70000;          // and back, then Close
        await r.auto.flush();
        expect(r.sent.length).toBe(1);     // the refused value is still not sent again
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual(['refused:audiocpp_port:port out of range']);
    });

    it('Close does not repeat a refusal that is on screen (the neighbour: the value stayed as sent)', async () => {
        const { r, sending, release } = slowPort(() => refused('port out of range'));
        release();
        await sending;
        await r.auto.flush();
        await r.auto.flush();
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual(['refused:audiocpp_port:port out of range']);
    });

    it('Close says nothing for a field that was refused and then really changed (the neighbour)', async () => {
        const r = rig(() => refused('port out of range'));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        r.form.audiocpp_port = 9998;
        r.log.length = 0;
        await r.auto.flush();
        expect(r.sent.length).toBe(2);     // the new value is sent
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual(['refused:audiocpp_port:port out of range']);
    });

    it('Close says nothing for a key that was saved after a refusal (the neighbour)', async () => {
        let refuse = true;
        const r = rig(() => (refuse ? refused('no') : ok()));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        refuse = false;
        r.form.audiocpp_port = 9000;
        await r.auto.commit('audiocpp_port');
        r.log.length = 0;
        await r.auto.flush();
        expect(r.log).toEqual([]);
    });
});

describe('the Download waits for the saves', () => {
    const base = emptyMusicSettings();
    const keys = audioCppDownloadKeys('yue2', true);
    it('a key of the package queued or in flight is busy, an unrelated key is not', () => {
        const ctx = { held: new Set(['audiocpp_yue2_precision']), refreshing: false, form: base, stored: base };
        expect(downloadState(keys, ctx)).toBe('busy');
        expect(downloadState(keys, { ...ctx, held: new Set(['describe_alias']) })).toBe('ready');
    });

    it('the reload after a save keeps it busy (the cell is never left empty), then it is ready', () => {
        const ctx = { held: new Set<string>(), refreshing: true, form: base, stored: base };
        expect(downloadState(keys, ctx)).toBe('busy');
        expect(downloadState(keys, { ...ctx, refreshing: false })).toBe('ready');
    });

    it('a folder edited and not stored is unsaved; the precision and the folders are all keys', () => {
        const form = { ...base, audiocpp_models_dir: 'D:/m' };
        expect(downloadState(keys, { held: new Set(), refreshing: false, form, stored: base })).toBe('unsaved');
        expect(keys).toEqual(expect.arrayContaining(['audiocpp_yue2_precision', 'audiocpp_models_dir', 'audiocpp_binary']));
        expect(audioCppDownloadKeys('x', false)).toEqual(['audiocpp_models_dir', 'audiocpp_binary']);
        expect(audioCppDownloadKeys('mel_band_roformer', true)[0]).toBe('audiocpp_mel_band_roformer_precision');
        // Each family depends on its own key: ACE-Step's download never waits on ACE Music's or YuE2's precision.
        expect(audioCppDownloadKeys('ace_step', true)[0]).toBe('audiocpp_ace_step_precision');
        expect(audioCppDownloadKeys('ace_music', true)[0]).toBe('audiocpp_ace_music_precision');
        // A family with a setting but no key known here waits on no other family's.
        expect(audioCppDownloadKeys('unknown_family', true)).toEqual(['audiocpp_models_dir', 'audiocpp_binary']);
    });

    it('precision flipped q8_0 -> bf16 -> q8_0 during save #1: held stays until both saves are done', async () => {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        let first = true;
        const r = rig(async () => { if (first) { first = false; await gate; } return ok(); });
        r.form.audiocpp_yue2_precision = 'bf16';
        const a = r.auto.commit('audiocpp_yue2_precision');
        r.form.audiocpp_yue2_precision = 'q8_0';              // back to the stored value: form === stored
        void r.auto.commit('audiocpp_yue2_precision');
        const mid = downloadState(keys, { held: r.auto.held(), refreshing: false, form: r.form, stored: r.stored() });
        expect(mid).toBe('busy');
        release();
        await a;
        expect(r.sent).toEqual([{ audiocpp_yue2_precision: 'bf16' }, { audiocpp_yue2_precision: 'q8_0' }]);
        expect(downloadState(keys, { held: r.auto.held(), refreshing: false, form: r.form, stored: r.stored() })).toBe('ready');
    });
});

describe('Enter in a field commits it', () => {
    it('text and number inputs; not a select, a checkbox, another key, or a composing IME', () => {
        expect(commitsOnEnter({ key: 'Enter' }, { tagName: 'INPUT', type: 'text' })).toBe(true);
        expect(commitsOnEnter({ key: 'Enter' }, { tagName: 'INPUT', type: 'number' })).toBe(true);
        expect(commitsOnEnter({ key: 'Enter' }, { tagName: 'INPUT', type: 'checkbox' })).toBe(false);
        expect(commitsOnEnter({ key: 'Enter' }, { tagName: 'SELECT' })).toBe(false);
        expect(commitsOnEnter({ key: 'a' }, { tagName: 'INPUT', type: 'text' })).toBe(false);
        expect(commitsOnEnter({ key: 'Enter', isComposing: true }, { tagName: 'INPUT', type: 'text' })).toBe(false);
        expect(commitsOnEnter({ key: 'Enter' }, null)).toBe(false);
    });
});

describe('a value the core stores normalised (P1-5)', () => {
    it('the form takes the stored form of a key just saved, so Download is not unsaved for ever', () => {
        const stored = { ...emptyMusicSettings(), audiocpp_models_dir: 'D:/models' };
        const draft = { ...emptyMusicSettings(), audiocpp_models_dir: 'D:/models ' };
        const form = adoptSaved(draft, stored, { audiocpp_models_dir: 'D:/models ' }, ['audiocpp_models_dir']);
        expect(form.audiocpp_models_dir).toBe('D:/models');
        const keys = audioCppDownloadKeys('yue2', true);
        expect(downloadState(keys, { held: new Set(), refreshing: false, form: draft, stored })).toBe('unsaved');
        expect(downloadState(keys, { held: new Set(), refreshing: false, form, stored })).toBe('ready');
    });

    it('a neighbour: a key edited again during the save keeps the newer value; an unsent key is untouched', () => {
        const stored = { ...emptyMusicSettings(), audiocpp_models_dir: 'D:/models', export_dir: 'E:/x' };
        const draft = { ...emptyMusicSettings(), audiocpp_models_dir: 'D:/models2', export_dir: 'E:/y ' };
        const form = adoptSaved(draft, stored, { audiocpp_models_dir: 'D:/models ' }, ['audiocpp_models_dir']);
        expect(form.audiocpp_models_dir).toBe('D:/models2');
        expect(form.export_dir).toBe('E:/y ');
    });

    it('the autosave reports the values it sent', async () => {
        const seen: Record<string, unknown>[] = [];
        const form = { ...emptyMusicSettings(), export_dir: 'D:/a ' };
        const stored = emptyMusicSettings();
        const auto = createAutosave({
            stored: () => stored, form: () => ({ ...form }), save: async () => ok(),
            onSaving: () => {}, onSaved: (_k, sent) => seen.push(sent), onRefused: () => {}, onCleared: () => {},
        });
        await auto.commit('export_dir');
        expect(seen).toEqual([{ export_dir: 'D:/a ' }]);
    });
});

describe('Close right after a blur does not send twice (P2)', () => {
    it('a flush while the same value is in flight sends nothing more; the neighbour: a newer value goes after it', async () => {
        let release: () => void = () => {};
        const gate = new Promise<void>(res => { release = res; });
        const r = rig(async () => { await gate; return refused('no', 'audiocpp_port'); });
        r.form.audiocpp_port = 70000;
        void r.auto.commit('audiocpp_port');          // the blur
        const done = r.auto.flush();               // the click on Close
        release();
        await done;
        expect(r.sent.length).toBe(1);
        r.form.audiocpp_port = 70001;
        await r.auto.flush();
        expect(r.sent.length).toBe(2);
    });
});

describe('Download waits for its own keys\' reload only (P2)', () => {
    const base = emptyMusicSettings();
    const keys = audioCppDownloadKeys('yue2', true);
    const ctx = { held: new Set<string>(), refreshing: false, form: base, stored: base };
    it('a reload after an unrelated key leaves the row ready; after its own key it is busy', () => {
        expect(downloadState(keys, { ...ctx, refreshingKeys: ['lrclib_enabled'] })).toBe('ready');
        expect(downloadState(keys, { ...ctx, refreshingKeys: ['audiocpp_models_dir'] })).toBe('busy');
        expect(downloadState(keys, { ...ctx, refreshingKeys: [] })).toBe('ready');
    });
});

describe('fixFirstText: an unsaved Download names what to fix (Mike, team chat 945)', () => {
    const stored = emptyMusicSettings();
    it('names the folder field above when its value is not the stored one', () => {
        const form = { ...stored, audiocpp_models_dir: 'D:/new' };
        expect(fixFirstText(['audiocpp_gigaam_asr_precision', 'audiocpp_models_dir', 'audiocpp_binary'], form, stored))
            .toBe('Fix "audio.cpp model packages folder" above, then Download.');
    });
    it('names the row\'s precision and a second field together', () => {
        const form = { ...stored, audiocpp_gigaam_asr_precision: 'f32', audiocpp_binary: 'x.exe' } as typeof stored;
        expect(fixFirstText(['audiocpp_gigaam_asr_precision', 'audiocpp_models_dir', 'audiocpp_binary'], form, stored))
            .toBe('Fix the precision in this row and "audio.cpp server" above, then Download.');
    });
    it('says nothing when every field is stored', () => {
        expect(fixFirstText(['audiocpp_models_dir'], { ...stored }, stored)).toBe('');
    });
});

describe('review #954: a refusal belongs to the value that was sent', () => {
    it('P1-1: a value corrected while the refused save ran is still saved on close, and the old message stays off it', async () => {
        let release!: () => void;
        const gate = new Promise<void>(res => { release = res; });
        const r = rig(async p => { if (p.audiocpp_port === 70000) { await gate; return refused('port out of range'); } return ok(); });
        r.form.audiocpp_port = 70000;
        const first = r.auto.commit('audiocpp_port');
        await Promise.resolve();
        r.form.audiocpp_port = 9998;                       // corrected while the save of 70000 is in flight
        release();
        await first;
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual([]);   // no message beside 9998
        await r.auto.flush();
        expect(r.sent.at(-1)).toEqual({ audiocpp_port: 9998 });
        expect(r.stored().audiocpp_port).toBe(9998);
    });

    it('P1-1 neighbour: a value left as sent keeps its message and is not sent again by flush', async () => {
        const r = rig(() => refused('port out of range'));
        r.form.audiocpp_port = 70000;
        await r.auto.commit('audiocpp_port');
        expect(r.log).toContain('refused:audiocpp_port:port out of range');
        const n = r.sent.length;
        await r.auto.flush();
        expect(r.sent.length).toBe(n);
    });

    it('P2-3: a NaN number is refused once and flush does not resend it for ever', async () => {
        const r = rig();
        (r.form as any).audiocpp_port = NaN;
        await r.auto.commit('audiocpp_port');
        expect(r.log.filter(l => l.startsWith('refused:'))).toEqual([`refused:audiocpp_port:${NUMBER_NEEDED_TEXT}`]);
        await r.auto.flush();
        await r.auto.flush();
        expect(r.log.filter(l => l.startsWith('refused:')).length).toBe(1);
        expect(r.sent).toEqual([]);
        // neighbour: a number typed after the NaN is sent
        r.form.audiocpp_port = 9000;
        await r.auto.flush();
        expect(r.sent).toEqual([{ audiocpp_port: 9000 }]);
    });

    it('P2-1: a value put back to its older one while a save ran survives the load of the saved one', () => {
        const a = { ...emptyMusicSettings(), export_dir: 'A' };
        const b = { ...a, export_dir: 'B' };
        // lastLoaded was A; B was sent and saved; the form went back to A without a blur; the store now holds B.
        const prev = markSent(a, { export_dir: 'B' }, ['export_dir']);
        expect(mergeLoaded(a, b, new Set(), prev).export_dir).toBe('A');
        // without markSent the older copy made A look unchanged and B won
        expect(mergeLoaded(a, b, new Set(), a).export_dir).toBe('B');
    });

    it('P2-1 neighbour: a key that stayed at what was sent takes the stored one, and other keys are untouched', () => {
        const a = { ...emptyMusicSettings(), export_dir: 'A', stream_port: 1 };
        const prev = markSent(a, { export_dir: 'B' }, ['export_dir']);
        expect(prev.stream_port).toBe(1);
        const stored = { ...a, export_dir: 'B', stream_port: 2 };
        const merged = mergeLoaded({ ...a, export_dir: 'B' }, stored, new Set(), prev);
        expect(merged.export_dir).toBe('B');
        expect(merged.stream_port).toBe(2);
    });
});

describe('review #954: fixFirstText wording and when it speaks', () => {
    const stored = emptyMusicSettings();
    const keys = ['audiocpp_gigaam_asr_precision', 'audiocpp_models_dir', 'audiocpp_binary'];
    it('P2-2: three fields read "A, B and C"', () => {
        const form = { ...stored, audiocpp_gigaam_asr_precision: 'f32', audiocpp_models_dir: 'D:/x', audiocpp_binary: 'x.exe' } as typeof stored;
        expect(fixFirstText(keys, form, stored))
            .toBe('Fix the precision in this row, "audio.cpp model packages folder" above and "audio.cpp server" above, then Download.');
    });
    it('P2-2: the action label can be customised', () => {
        const form = { ...stored, audiocpp_binary: 'x.exe' };
        expect(fixFirstText(['audiocpp_binary'], form, stored, 'Install server'))
            .toBe('Fix "audio.cpp server" above, then Install server.');
    });
    it('P2-2: with the refused keys given, a value still being typed is not told to be fixed', () => {
        const form = { ...stored, audiocpp_models_dir: 'D:/x', audiocpp_binary: 'x.exe' };
        expect(fixFirstText(keys, form, stored, 'Download', [])).toBe('');
        expect(fixFirstText(keys, form, stored, 'Download', ['audiocpp_binary'])).toBe('Fix "audio.cpp server" above, then Download.');
    });
});

describe('review #954: the card and the player are wired to those rules (source guards)', () => {
    it('P2-1: the card marks saved keys on the copy it merges with', () => {
        expect(settingsCard).toMatch(/lastLoaded = markSent\(lastLoaded, sent, keys\)/);
    });
    it('P2-2: both fix-first cells pass their button word and the refused keys', () => {
        expect(settingsCard).toMatch(/settingsDraft, \$musicSettings, 'Download', Object\.keys\(errors\)/);
        expect(settingsCard).toMatch(/AUDIOCPP_SERVER_DOWNLOAD_KEYS, settingsDraft, \$musicSettings, 'Download', Object\.keys\(errors\)/);
    });
    it('P3: Close stays open when the gear was pressed again while it saved', () => {
        expect(settingsCard).toMatch(/const asked = jump;[\s\S]*jump !== asked\) return;/);
    });
    it('P3: minimising and closing the player go through the card\'s Close first', () => {
        expect(player).toMatch(/async function close\(\) \{\s*if \(!\(await settingsClosedFirst\(\)\)\) return;/);
        expect(player).toMatch(/if \(!minimised && !\(await settingsClosedFirst\(\)\)\) return;/);
    });
});

// Generic autosave warning support (core `save_music_settings` may return `warnings`).
describe('a save answered with warnings', () => {
    const NOTE = "the provider alias 'audiocpp' is not the describer: the word audiocpp is reserved for Music Flamingo on audio.cpp; rename the alias to use it";

    it('saveWarnings reads the answer\'s list, and nothing from an answer without one', () => {
        expect(saveWarnings({ status: 'ok', warnings: [NOTE] })).toEqual([NOTE]);
        // neighbours: no key, an empty list, a non-list, blanks and non-strings, no answer
        expect(saveWarnings({ status: 'ok' })).toEqual([]);
        expect(saveWarnings({ warnings: [] })).toEqual([]);
        expect(saveWarnings({ warnings: NOTE })).toEqual([]);
        expect(saveWarnings({ warnings: ['  ', 3, null, ` ${NOTE} `] })).toEqual([NOTE]);
        expect(saveWarnings(undefined)).toEqual([]);
    });

    it('onSaved gets the save\'s warnings with the saved keys; a save without them gets []', async () => {
        const seen: [string[], string[]][] = [];
        let answer: Record<string, any> = { status: 'ok', warnings: [NOTE] };
        let stored = emptyMusicSettings();
        const form = emptyMusicSettings();
        const auto = createAutosave({
            stored: () => stored, form: () => ({ ...form }),
            save: async (draft) => { stored = { ...stored, ...musicSettingsPayload(stored, draft) } as MusicSettings; return { ok: true, data: answer }; },
            onSaving: () => {}, onSaved: (keys, _sent, warnings) => seen.push([keys, warnings]), onRefused: () => {}, onCleared: () => {},
        });
        form.describe_alias = 'audiocpp';
        await auto.commit('describe_alias');
        answer = { status: 'ok' };
        form.describe_alias = 'auto';
        await auto.commit('describe_alias');
        expect(seen).toEqual([[['describe_alias'], [NOTE]], [['describe_alias'], []]]);
    });

    it('the card shows the warnings beside the saved field until it is edited again (source guards)', () => {
        const card = settingsCard.replace(/\r\n/g, '\n');
        expect(card).toMatch(/onSaved: \(keys, sent, said\) => \{[\s\S]*?for \(const k of keys\) next\[k\] = said;\s*warnings = next;/);
        expect(card).toMatch(/\{:else if warnings\[key\]\?\.length\}\s*<span class="warn-text" role="status" data-save-warning>Saved\. \{#each warnings\[key\] as w, i \(i\)\}Warning: \{w\}\. \{\/each\}<\/span>/);
        expect(card).toMatch(/function clearErrors[\s\S]*?const warned = \{ \.\.\.warnings \};\s*for \(const k of keys\) delete warned\[k\];\s*warnings = warned;/);
        // the describe field renders that note
        expect(card).toMatch(/commit\('describe_alias'\)[\s\S]*?\{@render note\('describe_alias'\)\}/);
    });

    it('the describe control is an Auto / Off select that displays legacy aliases with a warning (source guards)', () => {
        const card = settingsCard.replace(/\r\n/g, '\n');
        expect(card).toMatch(/<select id="ms-describe-alias"/);
        expect(card).not.toMatch(/<input id="ms-describe-alias"/);
        expect(card).toMatch(/DESCRIBE_MODES/);
        expect(card).toMatch(/isLegacyDescribeAlias\(settingsDraft\.describe_alias\)/);
        expect(card).toMatch(/disabled>\{settingsDraft\.describe_alias\} \(retired\)<\/option>/);
        expect(card).toMatch(/data-describe-legacy-warning/);
    });
});
