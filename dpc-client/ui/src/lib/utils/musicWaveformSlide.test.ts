import { describe, it, expect } from 'vitest';
import {
    holdBack,
    layerNeedsRebuild,
    MAX_EXTRAPOLATE_S,
    mergeBars,
    peakWindowFor,
    playheadAt,
    slideView,
    type Peak,
} from './musicWaveform';

// Follow (Mike, 2026-12-11): the zoomed window slides with the playhead.
describe('slideView', () => {
    const W = 1000;
    it('puts the playhead at the centre of the view', () => {
        const v = slideView({ start: 0, span: 10 }, 100, 300, W);
        expect(v).toEqual({ start: 95, span: 10 });
    });
    it('keeps the span and honours another anchor', () => {
        expect(slideView({ start: 0, span: 10 }, 100, 300, W, 0.25)).toEqual({ start: 97.5, span: 10 });
    });
    it('clamps at the start of the track: the playhead leaves the centre', () => {
        const v = slideView({ start: 50, span: 10 }, 2, 300, W);
        expect(v).toEqual({ start: 0, span: 10 });
    });
    it('clamps at the end of the track', () => {
        const v = slideView({ start: 0, span: 10 }, 299, 300, W);
        expect(v).toEqual({ start: 290, span: 10 });
    });
    it('a track shorter than the view shows the whole track', () => {
        const v = slideView({ start: 0, span: 10 }, 2, 4, W);
        expect(v).toEqual({ start: 0, span: 4 });
    });
    it('a time that is not a number leaves the view as it was', () => {
        const v = { start: 5, span: 10 };
        expect(slideView(v, NaN, 300, W)).toBe(v);
        expect(slideView(v, 10, 0, W)).toBe(v);
    });
});

describe('playheadAt', () => {
    it('runs on from the last update while playing', () => {
        expect(playheadAt(10, 1000, 1100, true)).toBeCloseTo(10.1, 9);
        expect(playheadAt(10, 1000, 1250, true)).toBeCloseTo(10.25, 9);
    });
    it('stands where it was when paused or ended', () => {
        expect(playheadAt(10, 1000, 1500, false)).toBe(10);
    });
    it('a clock that has not moved, or went back, adds nothing', () => {
        expect(playheadAt(10, 1000, 1000, true)).toBe(10);
        expect(playheadAt(10, 1000, 900, true)).toBe(10);
    });
    it('a stale update is not extrapolated for ever', () => {
        expect(playheadAt(10, 0, 60_000, true)).toBeCloseTo(10 + MAX_EXTRAPOLATE_S, 9);
    });
    it('follows the playback rate', () => {
        expect(playheadAt(10, 0, 500, true, 2)).toBeCloseTo(11, 9);
        expect(playheadAt(10, 0, 500, true, 0)).toBeCloseTo(10.5, 9); // a bad rate counts as 1
    });
    it('an unusable position is zero', () => {
        expect(playheadAt(NaN, 0, 100, true)).toBe(0);
    });
});

describe('holdBack', () => {
    it('an update a little behind the shown time waits for it', () => {
        expect(holdBack(10.2, 10.1)).toBe(10.2);
    });
    it('a step back of a quarter second or more is a seek and goes through', () => {
        expect(holdBack(10.2, 9.9)).toBe(9.9);
        expect(holdBack(10.2, 3)).toBe(3);
    });
    it('forward, and the first value, pass', () => {
        expect(holdBack(10, 10.3)).toBe(10.3);
        expect(holdBack(null, 4)).toBe(4);
    });
});

describe('layerNeedsRebuild', () => {
    it('is false while the view has used less than a quarter of a span, either way', () => {
        expect(layerNeedsRebuild(100, 102, 10)).toBe(false);
        expect(layerNeedsRebuild(100, 98, 10)).toBe(false);
    });
    it('is true past it, either way', () => {
        expect(layerNeedsRebuild(100, 103, 10)).toBe(true);
        expect(layerNeedsRebuild(100, 97, 10)).toBe(true);
    });
});

describe('peakWindowFor with a margin (the sliding view)', () => {
    const have = { from: 80, to: 120, span: 10 }; // asked for the view 90..100
    it('without a margin the window in hand covers a view inside it', () => {
        expect(peakWindowFor({ start: 108, span: 10 }, 300, have)).toBeNull();
    });
    it('with a margin it asks once less than that much of a view is left', () => {
        expect(peakWindowFor({ start: 108, span: 10 }, 300, have, 0.75)).toEqual({ from: 98, to: 128 });
        expect(peakWindowFor({ start: 92, span: 10 }, 300, have, 0.75)).toBeNull();
    });
    it('at the track ends the margin does not ask for what is not there', () => {
        const near = { from: 0, to: 25, span: 10 };
        expect(peakWindowFor({ start: 2, span: 10 }, 300, near, 0.75)).toBeNull();
        const tail = { from: 275, to: 300, span: 10 };
        expect(peakWindowFor({ start: 288, span: 10 }, 300, tail, 0.75)).toBeNull();
    });
});

describe('mergeBars', () => {
    const coarse: Peak[] = [[-0.1, 0.1], [-0.1, 0.1], [-0.1, 0.1], [-0.1, 0.1]];
    const fine: Peak[] = [[-0.9, 0.9], [-0.9, 0.9], [-0.9, 0.9], [-0.9, 0.9]];
    const strip = { start: 0, span: 4 };
    it('takes the finer bars where the window covers the whole bar, the coarse ones elsewhere', () => {
        const out = mergeBars(coarse, fine, strip, 1, 3);
        expect(out.map(p => p[1])).toEqual([0.1, 0.9, 0.9, 0.1]);
    });
    it('a window that covers nothing, or bars of another count, leave the coarse ones', () => {
        expect(mergeBars(coarse, fine, strip, 10, 20).every(p => p[1] === 0.1)).toBe(true);
        expect(mergeBars(coarse, fine.slice(0, 2), strip, 0, 4)).toEqual(coarse);
    });
});
