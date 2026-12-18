// YuE2 3B (stock) on audio.cpp in the Create panel (Mike's call, 2026-12-18, team chat 728): stock stays one
// choice; its job runs on audio.cpp when audio.cpp has the 3B package and no voice is picked, else on yue2.cpp.
import { describe, it, expect } from 'vitest';
import { backboneBlocked, backbonePresent, liveEngineKeyOf, stockOnAudioCpp, type MusicCapabilities } from './musicCreate';
import { MUSIC_MODEL_DOWNLOADS } from './musicModelDownload';

const caps = (cpp: boolean, audiocpp?: boolean) =>
    ({ engines: { yue2: { backbones: { stock: { present: cpp, ...(audiocpp === undefined ? {} : { audiocpp: { present: audiocpp } }) } } } } }) as unknown as MusicCapabilities;

describe('stock on audio.cpp', () => {
    it('runs there only with the 3B package here and no voice', () => {
        expect(stockOnAudioCpp(caps(true, true), 'stock', '')).toBe(true);
        expect(stockOnAudioCpp(caps(true, true), 'stock', null)).toBe(true);
        expect(stockOnAudioCpp(caps(true, true), 'stock', 'reader-a')).toBe(false);   // a voice needs yue2.cpp
        expect(stockOnAudioCpp(caps(true, false), 'stock', '')).toBe(false);
        expect(stockOnAudioCpp(caps(true), 'stock', '')).toBe(false);                   // an older backend
        expect(stockOnAudioCpp(caps(true, true), 'rs-tw', '')).toBe(false);
    });

    it('moves Start and Stop to audio.cpp with it', () => {
        expect(liveEngineKeyOf('yue2', 'stock', caps(true, true), '')).toBe('audiocpp');
        expect(liveEngineKeyOf('yue2', 'stock', caps(true, true), 'reader-a')).toBe('yue2');
        expect(liveEngineKeyOf('yue2', 'stock', caps(true, false))).toBe('yue2');
        expect(liveEngineKeyOf('acestep', 'stock', caps(true, true), '')).toBe('acestep');
    });

    it('counts as installed when either engine has it', () => {
        expect(backbonePresent(caps(false, true), 'stock')).toBe(true);
        expect(backbonePresent(caps(true, false), 'stock')).toBe(true);
        expect(backbonePresent(caps(false, false), 'stock')).toBe(false);
        expect(backboneBlocked(caps(false, true), 'stock', null)).toBeNull();
        expect(backboneBlocked(caps(false, false), 'stock', null)).toBe('not installed');
    });

    it('is downloaded through the consent panel by its own name', () => {
        expect(MUSIC_MODEL_DOWNLOADS).toContain('audiocpp-yue2-stock-models');
    });
});
