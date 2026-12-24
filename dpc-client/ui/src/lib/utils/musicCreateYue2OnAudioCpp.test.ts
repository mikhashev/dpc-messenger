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
    it('always reports audio.cpp now that yue2.cpp is retired', () => {
        expect(yue2ProgramOf(caps(ON_AUDIO))).toBe('audio.cpp');
        expect(yue2ProgramOf(caps(ON_AUDIO), 'cover')).toBe('audio.cpp');
        expect(yue2ProgramOf(caps({ generate_from_text: 'audio.cpp', cover: 'yue2.cpp' }), 'cover')).toBe('audio.cpp');
        expect(yue2ProgramOf(caps({ generate_from_text: 'yue2.cpp' }))).toBe('audio.cpp');
        expect(yue2ProgramOf(caps())).toBe('audio.cpp');
        expect(yue2ProgramOf(null)).toBe('audio.cpp');
        expect(yue2ProgramOf(caps({ generate_from_text: 'audio.cpp' }), 'generate_similar')).toBe('audio.cpp');
    });

    it('the label always names audio.cpp and leaves ACE Music untouched', () => {
        expect(engineChoiceLabel(yue2, caps(ON_AUDIO))).toBe('YuE2 (audio.cpp)');
        expect(engineChoiceLabel(yue2, caps({ generate_from_text: 'yue2.cpp' }))).toBe('YuE2 (audio.cpp)');
        expect(engineChoiceLabel(yue2, caps())).toBe('YuE2 (audio.cpp)');
        expect(engineChoiceLabel(yue2, null)).toBe('YuE2 (audio.cpp)');
        for (const c of ENGINE_CHOICES.filter(e => e.key === 'acemusic')) expect(engineChoiceLabel(c, caps(ON_AUDIO))).toBe(c.label);
        const ace = ENGINE_CHOICES.find(e => e.key === 'acestep')!;
        expect(engineChoiceLabel(ace, caps(ON_AUDIO))).toBe('ACE-Step 1.5 (audio.cpp)');
    });

    it('the detail names audio.cpp and the 3B package precision', () => {
        const here = caps(ON_AUDIO, { byBackbone: BACKBONES, withAdapter: 'audio.cpp' });
        expect(engineChoiceDetail(yue2, here)).toBe('audio.cpp · YuE2 3B Q8_0 · one run per variant · FLAC');
        expect(engineChoiceDetail(yue2, caps(ON_AUDIO, { byBackbone: BACKBONES, precision: 'bf16' })))
            .toContain('YuE2 3B BF16 ·');
        expect(engineChoiceDetail(yue2, caps())).toBe('audio.cpp · YuE2 3B Q8_0 · one run per variant · FLAC');
        expect(engineChoiceDetail(yue2, null)).toBe('audio.cpp · YuE2 3B Q8 · one run per variant · FLAC');
        expect(engineChoiceDetail(yue2, caps(ON_AUDIO))).toBe('audio.cpp · YuE2 3B Q8_0 · one run per variant · FLAC');
        const noPrecision = { engines: { yue2: { runs_on_by_job: entries(ON_AUDIO) } } } as unknown as MusicCapabilities;
        expect(engineChoiceDetail(yue2, noPrecision)).toBe('audio.cpp · YuE2 3B Q8 · one run per variant · FLAC');
    });

    it('the live engine is always audio.cpp for YuE2', () => {
        expect(liveEngineKeyOf('yue2', 'rs-ftw-4.6b-v2', caps(ON_AUDIO))).toBe('audiocpp');
        expect(liveEngineKeyOf('yue2', 'stock', caps(ON_AUDIO))).toBe('audiocpp');
        const noPkg = { engines: { yue2: {
            runs_on_by_job: entries(ON_AUDIO),
            backbones: { stock: { present: false, audiocpp: { present: false } } },
        } } } as unknown as MusicCapabilities;
        expect(liveEngineKeyOf('yue2', 'stock', noPkg)).toBe('audiocpp');
    });

    it('the same-style and cover pickers read the program of their own job type, not a fixed word', () => {
        expect(similar).toContain("yue2ProgramOf(caps, 'generate_similar')");
        expect(similar).toContain("yue2ProgramOf(caps, 'cover')");
        expect(similar).not.toContain('yue2.cpp · continues the track');
        expect(similar).not.toContain('yue2.cpp · SheetSage2 score');
    });
});
