// A YuE2 cover on audio.cpp (Mike's call, team chat 783 and 791, 2026-12-19): the score comes from SheetSage2 on
// audio.cpp, then YuE2 on audio.cpp sings it; it runs there when both packages are here, else on yue2.cpp.
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import { liveEngineKeyOf, runsOnText, sheetsage2Present, stockOnAudioCpp, type MusicCapabilities } from './musicCreate';

const caps = (yue2Package: boolean, sheetsage2?: boolean) =>
    ({
        engines: { yue2: { backbones: { stock: { present: true, audiocpp: { present: yue2Package } } } } },
        audiocpp: { packages: sheetsage2 === undefined ? [] : [{ family: 'sheetsage2', present: sheetsage2 }] },
    }) as unknown as MusicCapabilities;

describe('a cover on audio.cpp', () => {
    it('says audio.cpp when both packages are here', () => {
        expect(runsOnText(caps(true, true), 'stock', null, null, null, false, 'cover')).toBe('Runs on audio.cpp.');
        expect(stockOnAudioCpp(caps(true, true), 'stock', null, false, 'cover')).toBe(true);
        expect(liveEngineKeyOf('yue2', 'stock', caps(true, true), null, false, 'cover')).toBe('audiocpp');
    });

    it('says yue2.cpp and why when SheetSage2 is not downloaded', () => {
        for (const sheet of [false, undefined]) {
            expect(runsOnText(caps(true, sheet), 'stock', null, null, null, false, 'cover'))
                .toBe("Runs on yue2.cpp: audio.cpp's SheetSage2 package is not downloaded.");
            expect(stockOnAudioCpp(caps(true, sheet), 'stock', null, false, 'cover')).toBe(false);
            expect(liveEngineKeyOf('yue2', 'stock', caps(true, sheet), null, false, 'cover')).toBe('yue2');
        }
    });

    it('names the 3B package, not SheetSage2, when the YuE2 package is the one missing', () => {
        expect(runsOnText(caps(false, true), 'stock', null, null, null, false, 'cover'))
            .toBe("Runs on yue2.cpp: audio.cpp's YuE2 3B package is not downloaded.");
        expect(runsOnText(caps(false, false), 'stock', null, null, null, false, 'cover'))
            .toBe("Runs on yue2.cpp: audio.cpp's YuE2 3B package is not downloaded.");
    });

    it('leaves a song from text as it was, whether or not SheetSage2 is here', () => {
        expect(runsOnText(caps(true, false), 'stock', '', null)).toBe('Runs on audio.cpp.');
        expect(runsOnText(caps(true, true), 'stock', 'reader-a', null))
            .toBe('Runs on yue2.cpp: a voice is chosen, and voices work only there for now.');
        expect(runsOnText(caps(true, true), 'stock', '', 'dpc-node-x', null, false, 'cover')).toBe('');   // a peer runs it
    });

    it('reads SheetSage2 from the packages list only', () => {
        expect(sheetsage2Present(caps(true, true))).toBe(true);
        expect(sheetsage2Present(caps(true, false))).toBe(false);
        expect(sheetsage2Present(null)).toBe(false);
    });

    it('shows the line under the cover engine in the song form', () => {
        const form = similar.replace(/\r\n/g, '\n');
        expect(form).toContain('{#if coverRunsOn}<p class="muted tiny" data-runs-on>{coverRunsOn}</p>{/if}');
        expect(form).toContain("'cover')");
    });
});
