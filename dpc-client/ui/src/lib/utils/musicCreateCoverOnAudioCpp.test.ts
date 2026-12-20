// A YuE2 cover on audio.cpp (Mike's call, team chat 783 and 791, 2026-12-19): the score comes from SheetSage2 on
// audio.cpp, then YuE2 on audio.cpp sings it; it runs there when both packages are here, else on yue2.cpp.
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import { liveEngineKeyOf, runsOnText, sheetsage2Present, stockOnAudioCpp, type MusicCapabilities } from './musicCreate';

const caps = (yue2Package: boolean, sheetsage2?: boolean, door?: { status: string; reason?: string }) =>
    ({
        features: door ? { cover: { cover_engines: { yue2: door } } } : undefined,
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

    it('follows the door: no "Runs on yue2.cpp" while the report says the cover cannot run (the decision table)', () => {
        const refused = { status: 'unsupported', reason: 'yue2.cpp cover: a cover on audio.cpp needs SheetSage2 for the score' };
        // yue2.cpp absent, SheetSage2 absent, the 3B package here: the line is the door's reason, not yue2.cpp.
        expect(runsOnText(caps(true, false, refused), 'stock', null, null, null, false, 'cover')).toBe(refused.reason);
        // SheetSage2 here but no 3B package (an RS-FTW package alone): still the door's reason.
        const noStock = { status: 'unsupported', reason: 'yue2.cpp cover: audio.cpp has no YuE2 package for backbone stock' };
        expect(runsOnText(caps(false, true, noStock), 'stock', null, null, null, false, 'cover')).toBe(noStock.reason);
        // Supported by yue2.cpp alone: the old line stays.
        const ok = { status: 'supported' };
        expect(runsOnText(caps(true, false, ok), 'stock', null, null, null, false, 'cover'))
            .toBe("Runs on yue2.cpp: audio.cpp's SheetSage2 package is not downloaded.");
        // Both packages here: audio.cpp whatever the door says about yue2.cpp.
        expect(runsOnText(caps(true, true, ok), 'stock', null, null, null, false, 'cover')).toBe('Runs on audio.cpp.');
        // A song from text is not judged by the cover's door.
        expect(runsOnText(caps(true, false, refused), 'stock', '', null)).toBe('Runs on audio.cpp.');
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

describe('review #954 P1-2: a cover on RS-FTW or RS-TW says only what is true', () => {
    const withBackbones = (sheet: boolean | undefined, ftw: boolean, door?: { status: string; reason?: string }) => {
        const c = caps(true, sheet, door) as any;
        c.engines.yue2.backbones['rs-ftw-4.6b-v2'] = { present: ftw };
        c.engines.yue2.backbones['rs-tw'] = { present: true };
        return c as MusicCapabilities;
    };
    const cover = (c: MusicCapabilities, b: string) => runsOnText(c, b, null, null, null, false, 'cover');

    it('RS-FTW without SheetSage2 gives the reason, not "Runs on audio.cpp."', () => {
        expect(cover(withBackbones(false, true), 'rs-ftw-4.6b-v2')).toBe("audio.cpp's SheetSage2 package is not downloaded.");
        expect(cover(withBackbones(undefined, true), 'rs-ftw-4.6b-v2')).toBe("audio.cpp's SheetSage2 package is not downloaded.");
    });
    it('RS-FTW with SheetSage2 and its package runs on audio.cpp; without its package the line stays silent', () => {
        expect(cover(withBackbones(true, true), 'rs-ftw-4.6b-v2')).toBe('Runs on audio.cpp.');
        expect(cover(withBackbones(true, false), 'rs-ftw-4.6b-v2')).toBe('');
    });
    it('a song (not a cover) on RS-FTW is unchanged', () => {
        expect(runsOnText(withBackbones(false, true), 'rs-ftw-4.6b-v2', null, null)).toBe('Runs on audio.cpp.');
    });
    it('RS-TW cover with the yue2.cpp door shut gives the door reason; with it open it runs on yue2.cpp', () => {
        expect(cover(withBackbones(true, true, { status: 'unsupported', reason: 'yue2.cpp is not here' }), 'rs-tw')).toBe('yue2.cpp is not here');
        expect(cover(withBackbones(true, true, { status: 'supported' }), 'rs-tw')).toBe('Runs on yue2.cpp.');
        expect(cover(withBackbones(true, true), 'rs-tw')).toBe('Runs on yue2.cpp.');
    });
    it('RS-TW cover that is not installed stays silent, the door open or shut; a song on it is unchanged (Anti #959)', () => {
        const notHere = (door?: { status: string; reason?: string }) => {
            const c = withBackbones(true, true, door) as any;
            c.engines.yue2.backbones['rs-tw'] = { present: false };
            return c as MusicCapabilities;
        };
        expect(cover(notHere({ status: 'supported' }), 'rs-tw')).toBe('');
        expect(cover(notHere(), 'rs-tw')).toBe('');
        expect(cover(notHere({ status: 'unsupported', reason: 'yue2.cpp is not here' }), 'rs-tw')).toBe('');
        expect(runsOnText(notHere({ status: 'supported' }), 'rs-tw', null, null)).toBe('Runs on yue2.cpp.');
    });
});

describe('a cover line from the per-backbone verdict (features.cover.cover_by_backbone)', () => {
    const withVerdicts = (v: Record<string, [string, string?]>, door?: { status: string; reason?: string }) => {
        const c = caps(true, true, door) as any;
        for (const b of ['rs-ftw-4.6b-v2', 'rs-tw']) c.engines.yue2.backbones[b] = { present: true };
        c.features = { cover: { ...(c.features?.cover ?? {}), cover_by_backbone: Object.fromEntries(
            Object.entries(v).map(([k, [status, reason = '']]) => [k, { status, reason }])) } };
        return c as MusicCapabilities;
    };
    const cover = (c: MusicCapabilities, b: string) => runsOnText(c, b, null, null, null, false, 'cover');

    it('RS-FTW says its verdict: ready runs on audio.cpp, a refusal is the core words (ffmpeg, not only SheetSage2)', () => {
        expect(cover(withVerdicts({ 'rs-ftw-4.6b-v2': ['supported'] }), 'rs-ftw-4.6b-v2')).toBe('Runs on audio.cpp.');
        expect(cover(withVerdicts({ 'rs-ftw-4.6b-v2': ['unsupported', 'ffmpeg is not on PATH'] }), 'rs-ftw-4.6b-v2'))
            .toBe('ffmpeg is not on PATH');
        expect(cover(withVerdicts({ 'rs-ftw-4.6b-v2': ['unsupported', 'ffmpeg is not on PATH'] }), 'rs-ftw-4.6b-v2'))
            .not.toBe("audio.cpp's SheetSage2 package is not downloaded.");
    });
    it('RS-TW follows its own verdict although the stock door is open', () => {
        const c = withVerdicts({ 'rs-tw': ['unsupported', 'yue2.cpp: transcriber missing'] }, { status: 'supported' });
        expect(cover(c, 'rs-tw')).toBe('yue2.cpp: transcriber missing');
        expect(cover(withVerdicts({ 'rs-tw': ['supported'] }, { status: 'unsupported', reason: 'stock shut' }), 'rs-tw'))
            .toBe('Runs on yue2.cpp.');
    });
    it('stock reads its verdict; a song (not a cover) ignores the verdicts', () => {
        expect(cover(withVerdicts({ stock: ['unsupported', 'no ffmpeg'] }), 'stock')).toBe('no ffmpeg');
        expect(cover(withVerdicts({ stock: ['supported'] }), 'stock')).toBe('Runs on audio.cpp.');
        expect(runsOnText(withVerdicts({ 'rs-tw': ['unsupported', 'x'] }), 'rs-tw', null, null)).toBe('Runs on yue2.cpp.');
    });
    it('a verdict is not asked of a backbone that is not installed: the line stays silent', () => {
        const c = withVerdicts({ 'rs-tw': ['unsupported', 'x'] }) as any;
        c.engines.yue2.backbones['rs-tw'] = { present: false };
        expect(cover(c, 'rs-tw')).toBe('');
    });
});

describe('a stock cover line agrees with the form on an older core (no cover_by_backbone)', () => {
    const shut = { status: 'unsupported', reason: 'yue2.cpp cover: ffmpeg is not on PATH' };
    const cover = (c: MusicCapabilities, b: string | null | undefined) => runsOnText(c, b, null, null, null, false, 'cover');

    it('both audio.cpp packages here but the door shut: the door reason, not "Runs on audio.cpp."', () => {
        expect(cover(caps(true, true, shut), 'stock')).toBe(shut.reason);
        // the neighbours: the door open, and no door in the report, keep the old line
        expect(cover(caps(true, true, { status: 'supported' }), 'stock')).toBe('Runs on audio.cpp.');
        expect(cover(caps(true, true), 'stock')).toBe('Runs on audio.cpp.');
    });
    it('a song (not a cover) is not judged by the cover door', () => {
        expect(runsOnText(caps(true, true, shut), 'stock', '', null)).toBe('Runs on audio.cpp.');
    });
});

describe('an empty backbone is the stock one', () => {
    const shut = { status: 'unsupported', reason: 'no ffmpeg' };
    const cover = (c: MusicCapabilities, b: string | null | undefined) => runsOnText(c, b, null, null, null, false, 'cover');

    it.each(['', null, undefined])('%j reads as stock for a cover, a shut door and a song', (b) => {
        expect(cover(caps(true, true), b)).toBe(cover(caps(true, true), 'stock'));
        expect(cover(caps(true, true), b)).toBe('Runs on audio.cpp.');
        expect(cover(caps(true, true, shut), b)).toBe('no ffmpeg');
        expect(runsOnText(caps(true, true), b, '', null)).toBe('Runs on audio.cpp.');
        expect(runsOnText(caps(true, true), b, 'reader-a', null))
            .toBe('Runs on yue2.cpp: a voice is chosen, and voices work only there for now.');
    });
    it('the neighbour, a named yue2.cpp backbone, is not turned into stock', () => {
        expect(cover(caps(true, true), 'rs-tw')).toBe('Runs on yue2.cpp.');
    });
});
