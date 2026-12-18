// YuE2 RS-FTW 4.6B on audio.cpp in the Create panel (Mike's call, 2026-12-18): two more backbones of the yue2
// engine, picked per job, on this node only and with no voice adapter yet; one precision setting for both packages.
import { describe, it, expect } from 'vitest';
import {
    AUDIOCPP_BACKBONES,
    BACKBONE_CHOICES,
    backboneBlocked,
    buildCreateRequest,
    emptyFromTextForm,
    liveEngineKeyOf,
    runsOnAudioCpp,
    validateFromTextForm,
    type MusicCapabilities,
} from './musicCreate';
import { YUE2_BACKBONES, YUE2_PRECISIONS, normaliseMusicSettings } from './musicSettings';

const caps = (present: Record<string, boolean>) =>
    ({ engines: { yue2: { backbones: Object.fromEntries(Object.entries(present).map(([k, v]) => [k, { present: v }])) } } }) as unknown as MusicCapabilities;

describe('the RS-FTW backbones', () => {
    it('are offered beside stock and rs-tw, and only they run on audio.cpp', () => {
        expect(BACKBONE_CHOICES.map(b => b.key)).toEqual(['stock', 'rs-tw', 'rs-ftw-4.6b-v2', 'rs-ftw-4.6b']);
        expect([...AUDIOCPP_BACKBONES]).toEqual(['rs-ftw-4.6b-v2', 'rs-ftw-4.6b']);
        expect(['stock', 'rs-tw', '', null].map(runsOnAudioCpp)).toEqual([false, false, false, false]);
        // A start of yue2.cpp by hand never names one.
        expect(YUE2_BACKBONES.some(runsOnAudioCpp)).toBe(false);
    });

    it('are blocked on another node, and where their package is missing', () => {
        const here = caps({ 'rs-ftw-4.6b-v2': true, 'rs-ftw-4.6b': false, stock: true });
        expect(backboneBlocked(here, 'rs-ftw-4.6b-v2', null)).toBeNull();
        expect(backboneBlocked(here, 'rs-ftw-4.6b', null)).toBe('not installed');
        expect(backboneBlocked(here, 'rs-ftw-4.6b-v2', 'dpc-node-a')).toBe('not on another node yet');
        expect(backboneBlocked(here, 'stock', 'dpc-node-a')).toBeNull();   // the neighbour runs there as before
        expect(backboneBlocked(null, 'rs-ftw-4.6b-v2', null)).toBeNull();   // no report yet: not blocked
    });

    it('send no voice adapter even when one is still picked', () => {
        const form = { ...emptyFromTextForm(), lyrics: 'la', style: 'pop', engine: 'yue2' as const,
                       backbone: 'rs-ftw-4.6b-v2', voice: 'Reader', voiceMusic: 0.4, voiceSound: 0.3 };
        const out = validateFromTextForm(form);
        expect(out.ok).toBe(true);
        if (out.ok) expect(out.params).toMatchObject({ engine: 'yue2', backbone: 'rs-ftw-4.6b-v2' });
        if (out.ok) expect(out.params.adapters).toBeUndefined();
        expect(buildCreateRequest(form).form).not.toHaveProperty('voice');
        // The neighbour keeps its voice.
        const stock = validateFromTextForm({ ...form, backbone: 'stock' });
        if (stock.ok) expect(stock.params.adapters).toEqual([{ name: 'Reader', music: 0.4, sound: 0.3 }]);
    });
});

describe('the engine the panel starts and stops', () => {
    it('is audio.cpp for an RS-FTW backbone and yue2.cpp for the others', () => {
        expect(liveEngineKeyOf('yue2', 'rs-ftw-4.6b-v2', null)).toBe('audiocpp');
        expect(liveEngineKeyOf('yue2', 'stock', null)).toBe('yue2');
        expect(liveEngineKeyOf('acestep', 'rs-ftw-4.6b-v2', null)).toBe('acestep');   // a backbone left from yue2
        const ace = { engines: { acemusic: { available: true } } } as unknown as MusicCapabilities;
        expect(liveEngineKeyOf('acemusic', undefined, ace)).toBe('audiocpp');
        expect(liveEngineKeyOf('acemusic', undefined, null)).toBe('acemusic');
    });
});

describe('the YuE2 precision setting', () => {
    it('keeps a word audio.cpp offers for YuE2 and falls back otherwise', () => {
        expect([...YUE2_PRECISIONS]).toEqual(['q8_0', 'bf16']);
        expect(normaliseMusicSettings({ audiocpp_yue2_precision: 'BF16' }).audiocpp_yue2_precision).toBe('bf16');
        expect(normaliseMusicSettings({ audiocpp_yue2_precision: 'q4_0' }).audiocpp_yue2_precision).toBe('q8_0');
        expect(normaliseMusicSettings({}).audiocpp_yue2_precision).toBe('q8_0');
    });
});
