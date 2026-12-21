// YuE2 on audio.cpp: the engine pickers and the same-style and cover lines say where YuE2 runs from the core's `runs_on_by_job`,
// `runs_on_by_backbone` and `runs_on_with_adapter` (core `yue2_runs_on`, the runner's own rule), not a fixed "yue2.cpp".
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import {
    ENGINE_CHOICES, engineChoiceDetail, engineChoiceLabel, liveEngineKeyOf, yue2ProgramOf,
    type MusicCapabilities,
} from './musicCreate';

type Table = Record<string, string>;
const entries = (t: Table) => Object.fromEntries(Object.entries(t).map(([k, engine]) => [k, { engine, reason: 'r' }]));
const caps = (byJob?: Table, extra: { byBackbone?: Table; withAdapter?: string; precision?: string } = {}) =>
    ({ engines: { yue2: {
        ...(byJob ? { runs_on_by_job: entries(byJob) } : {}),
        ...(extra.byBackbone ? { runs_on_by_backbone: entries(extra.byBackbone) } : {}),
        ...(extra.withAdapter ? { runs_on_with_adapter: { engine: extra.withAdapter, reason: 'r' } } : {}),
        backbones: { stock: { present: false, audiocpp: { present: true, precision: extra.precision ?? 'q8_0' } } },
    } } }) as unknown as MusicCapabilities;
const yue2 = ENGINE_CHOICES.find(c => c.key === 'yue2')!;
const ON_AUDIO = { generate_from_text: 'audio.cpp', cover: 'audio.cpp', generate_similar: 'audio.cpp' };
const BACKBONES = { 'stock': 'audio.cpp', 'rs-ftw-4.6b-v2': 'audio.cpp', 'rs-ftw-4.6b': 'audio.cpp' };

describe('YuE2 on audio.cpp', () => {
    it('names the program the report says for a song from text, yue2.cpp when it says nothing', () => {
        expect(yue2ProgramOf(caps(ON_AUDIO))).toBe('audio.cpp');
        expect(yue2ProgramOf(caps(ON_AUDIO), 'cover')).toBe('audio.cpp');
        expect(yue2ProgramOf(caps({ generate_from_text: 'audio.cpp', cover: 'yue2.cpp' }), 'cover')).toBe('yue2.cpp');
        expect(yue2ProgramOf(caps({ generate_from_text: 'yue2.cpp' }))).toBe('yue2.cpp');
        // neighbours: no table (an older core, a peer), no report, a job type the table lacks
        expect(yue2ProgramOf(caps())).toBe('yue2.cpp');
        expect(yue2ProgramOf(null)).toBe('yue2.cpp');
        expect(yue2ProgramOf(caps({ generate_from_text: 'audio.cpp' }), 'generate_similar')).toBe('yue2.cpp');
    });

    it('the label follows it and no other engine\'s label is touched', () => {
        expect(engineChoiceLabel(yue2, caps(ON_AUDIO))).toBe('YuE2 (audio.cpp)');
        expect(engineChoiceLabel(yue2, caps({ generate_from_text: 'yue2.cpp' }))).toBe('YuE2 (yue2.cpp)');
        expect(engineChoiceLabel(yue2, caps())).toBe('YuE2 (yue2.cpp)');
        expect(engineChoiceLabel(yue2, null)).toBe('YuE2 (yue2.cpp)');
        for (const c of ENGINE_CHOICES.filter(e => e.key === 'acemusic')) expect(engineChoiceLabel(c, caps(ON_AUDIO))).toBe(c.label);
        // ACE-Step's own word moves on its own table, not on YuE2's
        const ace = ENGINE_CHOICES.find(e => e.key === 'acestep')!;
        expect(engineChoiceLabel(ace, caps(ON_AUDIO))).toBe('ACE-Step 1.5 (acestep.cpp)');
    });

    it('the detail names the program, the 3B package\'s precision on audio.cpp, and what runs elsewhere with a backbone or an adapter', () => {
        const here = caps(ON_AUDIO, { byBackbone: BACKBONES, withAdapter: 'yue2.cpp' });
        expect(engineChoiceDetail(yue2, here)).toBe('audio.cpp · YuE2 3B Q8_0 · one run per variant · FLAC · with an adapter: yue2.cpp');
        expect(engineChoiceDetail(yue2, caps(ON_AUDIO, { byBackbone: BACKBONES, withAdapter: 'yue2.cpp', precision: 'bf16' })))
            .toContain('YuE2 3B BF16 ·');
        // yue2.cpp for a stock song: audio.cpp only for the RS-FTW backbones, and the adapter stays where it was
        const cpp = caps({ generate_from_text: 'yue2.cpp' }, {
            byBackbone: { 'stock': 'yue2.cpp', 'rs-ftw-4.6b-v2': 'audio.cpp', 'rs-ftw-4.6b': 'audio.cpp' },
            withAdapter: 'yue2.cpp' });
        expect(engineChoiceDetail(yue2, cpp)).toBe(`${yue2.detail} · with RS-FTW: audio.cpp`);
        // everything on one program: nothing to add
        expect(engineChoiceDetail(yue2, caps({ generate_from_text: 'yue2.cpp' }, {
            byBackbone: { 'stock': 'yue2.cpp' }, withAdapter: 'yue2.cpp' }))).toBe(yue2.detail);
        // neighbours: no table, no report, a table without the backbone fields
        expect(engineChoiceDetail(yue2, caps())).toBe(yue2.detail);
        expect(engineChoiceDetail(yue2, null)).toBe(yue2.detail);
        expect(engineChoiceDetail(yue2, caps(ON_AUDIO))).toBe('audio.cpp · YuE2 3B Q8_0 · one run per variant · FLAC');
        // audio.cpp without the package's precision in the report: the word, not a stale Q8
        const noPrecision = { engines: { yue2: { runs_on_by_job: entries(ON_AUDIO) } } } as unknown as MusicCapabilities;
        expect(engineChoiceDetail(yue2, noPrecision)).toBe('audio.cpp · YuE2 3B Q8 · one run per variant · FLAC');
    });

    it('the live engine is unchanged: it still follows the form (backbone, voice), not the label', () => {
        expect(liveEngineKeyOf('yue2', 'rs-ftw-4.6b-v2', caps(ON_AUDIO))).toBe('audiocpp');
        expect(liveEngineKeyOf('yue2', 'stock', caps(ON_AUDIO))).toBe('audiocpp');
        // Stock without the audio.cpp package falls back to yue2.cpp even when the label says audio.cpp.
        const noPkg = { engines: { yue2: {
            runs_on_by_job: entries(ON_AUDIO),
            backbones: { stock: { present: true, audiocpp: { present: false } } },
        } } } as unknown as MusicCapabilities;
        expect(liveEngineKeyOf('yue2', 'stock', noPkg)).toBe('yue2');
    });

    it('the same-style and cover pickers read the program of their own job type, not a fixed word', () => {
        expect(similar).toContain("yue2ProgramOf(caps, 'generate_similar')");
        expect(similar).toContain("yue2ProgramOf(caps, 'cover')");
        expect(similar).not.toContain('yue2.cpp · continues the track');
        expect(similar).not.toContain('yue2.cpp · SheetSage2 score');
    });
});
