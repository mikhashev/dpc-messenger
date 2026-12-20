// A same-style song on audio.cpp (2026-12-20): the section's codes come from YuE2's audio tokenizer on audio.cpp, then
// YuE2 on audio.cpp opens on them; it runs there when the 3B package and the tokenizer's package are here (an RS-FTW
// backbone only there), else on yue2.cpp. The line under the engine says where, by the core's own rule.
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import {
    audioTokenizerPresent, liveEngineKeyOf, runsOnText, sameStyleVerdict, stockOnAudioCpp, type MusicCapabilities,
} from './musicCreate';

const caps = (yue2Package: boolean, tokenizer?: boolean, door?: { status: string; reason?: string }) =>
    ({
        features: door ? { same_style: { same_style_engines: { yue2: door } } } : undefined,
        engines: { yue2: { backbones: { stock: { present: true, audiocpp: { present: yue2Package } } } } },
        audiocpp: { packages: tokenizer === undefined ? [] : [{ family: 'yue2_audio_tokenizer', present: tokenizer }] },
    }) as unknown as MusicCapabilities;

const same = (c: MusicCapabilities, backbone = 'stock') => runsOnText(c, backbone, null, null, null, false, 'same_style');

describe('a same-style song on audio.cpp', () => {
    it('says audio.cpp when the 3B package and the audio tokenizer are here', () => {
        expect(same(caps(true, true))).toBe('Runs on audio.cpp.');
        expect(stockOnAudioCpp(caps(true, true), 'stock', null, false, 'same_style')).toBe(true);
        expect(liveEngineKeyOf('yue2', 'stock', caps(true, true), null, false, 'same_style')).toBe('audiocpp');
    });

    it('says yue2.cpp and why when the audio tokenizer is not downloaded, or its package is not listed', () => {
        for (const tokenizer of [false, undefined]) {
            expect(same(caps(true, tokenizer))).toBe("Runs on yue2.cpp: audio.cpp's YuE2 audio tokenizer package is not downloaded.");
            expect(stockOnAudioCpp(caps(true, tokenizer), 'stock', null, false, 'same_style')).toBe(false);
            expect(liveEngineKeyOf('yue2', 'stock', caps(true, tokenizer), null, false, 'same_style')).toBe('yue2');
        }
    });

    it('names the 3B package, not the tokenizer, when the YuE2 package is the one missing', () => {
        expect(same(caps(false, true))).toBe("Runs on yue2.cpp: audio.cpp's YuE2 3B package is not downloaded.");
        expect(same(caps(false, false))).toBe("Runs on yue2.cpp: audio.cpp's YuE2 3B package is not downloaded.");
    });

    it('follows the door: no "Runs on yue2.cpp" while the report says the song cannot run', () => {
        const refused = { status: 'unsupported', reason: 'yue2.cpp same style: the audio tokenizer is missing' };
        expect(same(caps(true, false, refused))).toBe(refused.reason);
        // Supported by yue2.cpp alone: the line stays, with its reason.
        expect(same(caps(true, false, { status: 'supported' })))
            .toBe("Runs on yue2.cpp: audio.cpp's YuE2 audio tokenizer package is not downloaded.");
        // Both packages here: audio.cpp, whatever the door says of yue2.cpp.
        expect(same(caps(true, true, { status: 'supported' }))).toBe('Runs on audio.cpp.');
    });

    it('leaves a song from text and a cover as they were, whether or not the tokenizer is here', () => {
        expect(runsOnText(caps(true, false), 'stock', '', null)).toBe('Runs on audio.cpp.');
        expect(stockOnAudioCpp(caps(true, false), 'stock', null, false, 'cover')).toBe(false);   // a cover wants SheetSage2
    });

    it('reads the tokenizer from the packages list only', () => {
        expect(audioTokenizerPresent(caps(true, true))).toBe(true);
        expect(audioTokenizerPresent(caps(true, false))).toBe(false);
        expect(audioTokenizerPresent(null)).toBe(false);
    });

    it('shows the line under the same-style engine in the song form', () => {
        const form = similar.replace(/\r\n/g, '\n');
        expect(form).toContain('{#if sameStyleRunsOn}<p class="muted tiny" data-runs-on>{sameStyleRunsOn}</p>{/if}');
        expect(form).toContain("'same_style')");
    });
});

describe('a same-style line from the per-backbone verdict (features.same_style.same_style_by_backbone)', () => {
    const withVerdicts = (v: Record<string, [string, string?]>, tokenizer?: boolean) => {
        const c = caps(true, tokenizer) as any;
        for (const b of ['rs-ftw-4.6b-v2', 'rs-tw']) c.engines.yue2.backbones[b] = { present: true };
        c.features = { same_style: { same_style_by_backbone: Object.fromEntries(
            Object.entries(v).map(([k, [status, reason = '']]) => [k, { status, reason }])) } };
        return c as MusicCapabilities;
    };

    it('RS-FTW: ready runs on audio.cpp, a refusal is the core words, a missing tokenizer says so', () => {
        expect(same(withVerdicts({ 'rs-ftw-4.6b-v2': ['supported'] }, true), 'rs-ftw-4.6b-v2')).toBe('Runs on audio.cpp.');
        expect(same(withVerdicts({ 'rs-ftw-4.6b-v2': ['unsupported', 'ffmpeg is not on PATH'] }, true), 'rs-ftw-4.6b-v2'))
            .toBe('ffmpeg is not on PATH');
        // an older core with no verdict: the packages list is read, the core's refusal has the last word
        const older = caps(true, false) as any;
        older.engines.yue2.backbones['rs-ftw-4.6b-v2'] = { present: true };
        expect(same(older as MusicCapabilities, 'rs-ftw-4.6b-v2')).toBe("audio.cpp's YuE2 audio tokenizer package is not downloaded.");
    });

    it('RS-TW follows its own verdict and is yue2.cpp\'s alone', () => {
        expect(same(withVerdicts({ 'rs-tw': ['unsupported', 'the rs-tw backbone file is not in its models folder'] }), 'rs-tw'))
            .toBe('the rs-tw backbone file is not in its models folder');
        expect(same(withVerdicts({ 'rs-tw': ['supported'] }, true), 'rs-tw')).toBe('Runs on yue2.cpp.');
    });

    it('a backbone that is not installed stays silent, and a cover ignores these verdicts', () => {
        const c = withVerdicts({ 'rs-ftw-4.6b-v2': ['supported'] }, true) as any;
        c.engines.yue2.backbones['rs-ftw-4.6b-v2'] = { present: false };
        expect(same(c as MusicCapabilities, 'rs-ftw-4.6b-v2')).toBe('');
        expect(runsOnText(withVerdicts({ stock: ['unsupported', 'x'] }), 'stock', null, null, null, false, 'cover'))
            .not.toBe('x');
    });

    it('reads the stock verdict from the same place', () => {
        expect(sameStyleVerdict(withVerdicts({ stock: ['unsupported', 'no ffmpeg'] }), 'stock')).toEqual({ status: 'unsupported', reason: 'no ffmpeg' });
        expect(sameStyleVerdict(withVerdicts({ stock: ['supported'] }), undefined)).toEqual({ status: 'supported', reason: '' });
        expect(sameStyleVerdict(caps(true, true), 'stock')).toBeNull();
        expect(same(withVerdicts({ stock: ['unsupported', 'no ffmpeg'] }))).toBe('no ffmpeg');
    });
});
