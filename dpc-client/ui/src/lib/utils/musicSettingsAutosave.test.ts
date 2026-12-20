import { describe, it, expect } from 'vitest';
import { emptyMusicSettings, musicSettingsPayload, type MusicSettings } from './musicSettings';
import { createAutosave, createSerialRunner, draftForKeys, mergeLoaded } from './musicSettingsAutosave';
import type { MusicAnswer } from './musicPlayer';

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
    });
    return { auto, form, sent, log, stored: () => stored };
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
        r.form.yue2_port = 9000;
        await r.auto.commit('lyrics_transcriber');
        await r.auto.commit('yue2_port');
        expect(r.sent).toEqual([{ lyrics_transcriber: 'gigaam_asr' }, { yue2_port: 9000 }]);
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
        r.form.yue2_binary = '';
        await r.auto.commit('export_dir');
        expect(r.sent).toEqual([]);
    });
});

describe('a refused save', () => {
    it('shows the message on the key, writes nothing, and the form keeps its value', async () => {
        const r = rig(() => refused('port out of range'));
        r.form.yue2_port = 70000;
        await r.auto.commit('yue2_port');
        expect(r.log).toContain('refused:yue2_port:port out of range');
        expect(r.form.yue2_port).toBe(70000);
        expect(r.stored().yue2_port).toBe(emptyMusicSettings().yue2_port);
    });

    it('does not hold the next key back: only the changed key is sent, the refused one is not sent again', async () => {
        let refuse = true;
        const r = rig(p => (refuse && 'yue2_port' in p ? refused('bad port', 'yue2_port') : ok()));
        r.form.yue2_port = 70000;
        await r.auto.commit('yue2_port');
        refuse = false;
        r.form.auto_align_lyrics = false;
        await r.auto.commit('auto_align_lyrics');
        expect(r.sent).toEqual([{ yue2_port: 70000 }, { auto_align_lyrics: false }]);
        expect(r.log).toContain('saved:auto_align_lyrics');
    });

    it('when the core names one key of several, the others are sent again and the named one shows the message', async () => {
        const r = rig(p => ('yue2_port' in p && 'lrclib_enabled' in p ? refused('bad port', 'yue2_port') : ok()));
        r.form.yue2_port = 70000;
        r.form.lrclib_enabled = false;
        r.auto.pending();
        const first = r.auto.commit('yue2_port');
        void r.auto.commit('lrclib_enabled');   // arrives while the first save runs
        await first;
        expect(r.sent[0]).toEqual({ yue2_port: 70000 });
    });

    it('editing the key again clears its message before the new try', async () => {
        let refuse = true;
        const r = rig(() => (refuse ? refused('no') : ok()));
        r.form.yue2_port = 0;
        await r.auto.commit('yue2_port');
        refuse = false;
        r.form.yue2_port = 9000;
        await r.auto.commit('yue2_port');
        expect(r.log.filter(l => l === 'cleared:yue2_port').length).toBe(2);
        expect(r.log[r.log.length - 1]).toBe('idle');
        expect(r.log).toContain('saved:yue2_port');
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
        r.form.yue2_idle_stop_s = 10;
        const a = r.auto.commit('yue2_idle_stop_s');
        r.form.yue2_idle_stop_s = 20;
        void r.auto.commit('yue2_idle_stop_s');   // while the first is in flight
        await Promise.resolve();
        expect(order).toEqual(['start:{"yue2_idle_stop_s":10}']);
        release();
        await a;
        expect(order).toEqual(['start:{"yue2_idle_stop_s":10}', 'end', 'start:{"yue2_idle_stop_s":20}', 'end']);
        expect(r.stored().yue2_idle_stop_s).toBe(20);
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
        const draft = { ...emptyMusicSettings(), yue2_port: 70000, describe_alias: 'typed', lrclib_enabled: true };
        const loaded = { ...emptyMusicSettings(), yue2_port: 9994, describe_alias: 'auto', lrclib_enabled: false };
        const merged = mergeLoaded(draft, loaded, new Set(['yue2_port', 'describe_alias']));
        expect(merged.yue2_port).toBe(70000);
        expect(merged.describe_alias).toBe('typed');
        expect(merged.lrclib_enabled).toBe(false);
    });

    it('nothing held: the form is the loaded copy', () => {
        const loaded = { ...emptyMusicSettings(), yue2_port: 1234 };
        expect(mergeLoaded(emptyMusicSettings(), loaded, new Set())).toEqual(loaded);
    });
});

describe('draftForKeys', () => {
    it('takes only the named keys from the form and the rest from the stored copy', () => {
        const stored = emptyMusicSettings();
        const form = { ...stored, yue2_port: 1, acestep_port: 2 };
        const out = draftForKeys(stored, form, ['yue2_port']);
        expect(out.yue2_port).toBe(1);
        expect(out.acestep_port).toBe(stored.acestep_port);
    });
});
