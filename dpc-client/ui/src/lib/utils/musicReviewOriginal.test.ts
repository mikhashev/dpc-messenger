import { describe, it, expect } from 'vitest';
import {
    abKeyTarget,
    editReviewSelection,
    jobSourceTrackId,
    levelMatch,
    ORIGINAL_NAME,
    REGION_CONTEXT_S,
    type TakeLoudness,
} from './musicCreate';

// The A/B review's Original (Mike, DPC Project #48, 2026-12-11): the source track of a job is one
// more entry after the takes, level-matched with them, key O.

function loud(lufs: number): TakeLoudness {
    return { lufs_i: lufs, lra: 3, true_peak_dbtp: -1, measured_by: 'ffmpeg ebur128', measured_at: '2026-12-11T10:00:00Z' };
}
const NAMES = ['A', 'B', ORIGINAL_NAME];

describe('level matching with the Original', () => {
    it('the quietest entry wins whoever it is: a take quieter than the Original', () => {
        const m = levelMatch([loud(-12), loud(-14), loud(-10)], NAMES);
        expect(m.matched).toBe(true);
        expect(m.db[0]).toBeCloseTo(-2, 6);
        expect(m.db[1]).toBe(0);
        expect(m.db[2]).toBeCloseTo(-4, 6);
        expect(m.label).toBe('matched: −2.0 dB on A, −4.0 dB on Source');
    });
    it('the Original quieter than every take: every take is turned down to it, it stays', () => {
        const m = levelMatch([loud(-9), loud(-10), loud(-16)], NAMES);
        expect(m.db[2]).toBe(0);
        expect(m.gain[2]).toBe(1);
        expect(m.db[0]).toBeCloseTo(-7, 6);
        expect(m.db[1]).toBeCloseTo(-6, 6);
        expect(m.gain.every(g => g <= 1)).toBe(true);
    });
    it('the Original without a measurement: not level-matched, named, nothing changed', () => {
        for (const missing of [null, undefined]) {
            const m = levelMatch([loud(-12), loud(-14), missing], NAMES);
            expect(m.matched).toBe(false);
            expect(m.label).toBe('not level-matched: the loudness of Source is not measured yet');
            expect(m.gain).toEqual([1, 1, 1]);
        }
    });
    it('a silent Original is named in the label, and without names the letters stay', () => {
        expect(levelMatch([loud(-12), loud(-70)], ['A', ORIGINAL_NAME]).label).toBe('not level-matched: Source is silent or too short to measure');
        expect(levelMatch([loud(-12), loud(-14)]).label).toBe('matched: −2.0 dB on A');
    });
});

describe('the O key picks the Original and flips back', () => {
    // two takes (0, 1) and the Original at 2
    it('O goes to the Original from any take', () => {
        expect(abKeyTarget('o', 2, 0, null, 2)).toBe(2);
        expect(abKeyTarget('O', 2, 1, 0, 2)).toBe(2);
    });
    it('O on the Original flips back to the take before, or stays without one', () => {
        expect(abKeyTarget('o', 2, 2, 1, 2)).toBe(1);
        expect(abKeyTarget('o', 2, 2, null, 2)).toBeNull();
    });
    it('a take letter pressed on its own take flips back to the Original when it was before', () => {
        expect(abKeyTarget('b', 2, 1, 2, 2)).toBe(2);
        expect(abKeyTarget('a', 2, 2, 0, 2)).toBe(0);
    });
    it('without an Original, O is nothing (a job made from the person’s own text)', () => {
        expect(abKeyTarget('o', 2, 0, null)).toBeNull();
        expect(abKeyTarget('o', 2, 0, null, null)).toBeNull();
    });
    it('a letter beyond the takes is nothing, even with an Original after them', () => {
        expect(abKeyTarget('c', 2, 0, null, 2)).toBeNull();
    });
});

describe('jobSourceTrackId', () => {
    it('a region edit, same style, a cover and a song from its lyrics have a source', () => {
        for (const type of ['edit', 'generate_similar', 'cover', 'generate_from_lyrics']) {
            expect(jobSourceTrackId({ type, track_id: 'trk_1', params: {} })).toBe('trk_1');
        }
    });
    it('a song job reads params.source_track_id when track_id is not sent', () => {
        expect(jobSourceTrackId({ type: 'cover', track_id: null, params: { source_track_id: 'trk_2' } })).toBe('trk_2');
    });
    it('a song from the person’s own text has none, and an empty id is none', () => {
        expect(jobSourceTrackId({ type: 'generate_from_text', track_id: null, params: {} })).toBeNull();
        expect(jobSourceTrackId({ type: 'generate_from_text', track_id: 'trk_1', params: {} })).toBeNull();
        expect(jobSourceTrackId({ type: 'cover', track_id: '', params: {} })).toBeNull();
    });
});

describe('editReviewSelection', () => {
    it('is the region with the context on each side', () => {
        expect(editReviewSelection({ type: 'edit', region: { t_start: 30, t_end: 34 } }, 200))
            .toEqual({ start: 30 - REGION_CONTEXT_S, end: 34 + REGION_CONTEXT_S });
    });
    it('stays inside the track at either end', () => {
        expect(editReviewSelection({ type: 'edit', region: { t_start: 1, t_end: 5 } }, 200)).toEqual({ start: 0, end: 7 });
        expect(editReviewSelection({ type: 'edit', region: { t_start: 195, t_end: 199 } }, 200)).toEqual({ start: 193, end: 200 });
        // a length not known yet: no clamp at the end
        expect(editReviewSelection({ type: 'edit', region: { t_start: 195, t_end: 199 } }, null)).toEqual({ start: 193, end: 201 });
    });
    it('is none for a job that is not an edit or a region that is empty', () => {
        expect(editReviewSelection({ type: 'cover', region: { t_start: 1, t_end: 5 } }, 200)).toBeNull();
        expect(editReviewSelection({ type: 'edit', region: null }, 200)).toBeNull();
        expect(editReviewSelection({ type: 'edit', region: { t_start: 5, t_end: 5 } }, 200)).toBeNull();
    });
});
