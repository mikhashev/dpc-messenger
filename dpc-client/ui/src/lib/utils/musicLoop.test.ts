import { describe, it, expect } from 'vitest';
import {
    LOOP_END_EARLY_S,
    LOOP_MIN_S,
    LOOP_TIMER_WINDOW_S,
    isLoopWrapStep,
    loopEndedWraps,
    loopHoldTolerance,
    loopRangeOf,
    loopShouldWrap,
    loopStartFor,
    loopWaitMs,
    loopedPlayhead,
    slideFocus,
} from './musicLoop';

// Loop the selection (Mike, DPC Project #48, 2026-12-11).
const R = { start: 10, end: 14, trackId: null };

describe('loopRangeOf', () => {
    it('orders the ends, keeps the track and refuses no selection', () => {
        expect(loopRangeOf({ start: 14, end: 10 }, 't1')).toEqual({ start: 10, end: 14, trackId: 't1' });
        expect(loopRangeOf(null)).toBeNull();
        expect(loopRangeOf(undefined)).toBeNull();
    });
    it('refuses a selection shorter than the minimum, accepts one at it', () => {
        expect(loopRangeOf({ start: 0, end: LOOP_MIN_S / 2 })).toBeNull();
        expect(loopRangeOf({ start: 0, end: LOOP_MIN_S })).not.toBeNull();
        expect(loopRangeOf({ start: 5, end: 5.5 })).not.toBeNull();
    });
    it('clamps a start before zero and refuses a non-number', () => {
        expect(loopRangeOf({ start: -1, end: 2 })).toEqual({ start: 0, end: 2, trackId: null });
        expect(loopRangeOf({ start: NaN, end: 2 })).toBeNull();
    });
});

describe('loopShouldWrap', () => {
    it('wraps when playing crosses the end', () => {
        expect(loopShouldWrap(R, 13.8, 14.05, false)).toBe(true);
        expect(loopShouldWrap(R, 13.8, 14 - LOOP_END_EARLY_S, false)).toBe(true);
    });
    it('does not wrap before the end', () => {
        expect(loopShouldWrap(R, 13.5, 13.9, false)).toBe(false);
    });
    it('wraps a selection shorter than one timeupdate step: one step jumps it whole', () => {
        const tiny = { start: 10, end: 10.1 };
        // after a wrap the playhead is at the start; the next update is already past the end
        expect(loopShouldWrap(tiny, 10, 10.25, false)).toBe(true);
        // played into it from before, also in one step
        expect(loopShouldWrap(tiny, 9.9, 10.15, false)).toBe(true);
    });
    it('never wraps after a seek: beyond the end it plays on, before the start it plays in', () => {
        expect(loopShouldWrap(R, 12, 30, true)).toBe(false); // seek outside, past the end
        expect(loopShouldWrap(R, 30, 30.25, false)).toBe(false); // then plays on out there
        expect(loopShouldWrap(R, 12, 5, true)).toBe(false); // seek before the start
        expect(loopShouldWrap(R, 13.9, 14.1, false)).toBe(true); // played back into it: wraps again
    });
    it('does not wrap on a first look or with no loop', () => {
        expect(loopShouldWrap(R, null, 20, false)).toBe(false);
        expect(loopShouldWrap(null, 13.9, 14.1, false)).toBe(false);
    });
});

describe('loopWaitMs', () => {
    it('sets a timer for the end when it is near', () => {
        expect(loopWaitMs(R, 13.5)).toBe(Math.round((14 - LOOP_END_EARLY_S - 13.5) * 1000));
        expect(loopWaitMs(R, 13.5, 2)).toBe(Math.round(((14 - LOOP_END_EARLY_S - 13.5) / 2) * 1000));
    });
    it('sets none when the end is far, passed, or the time unknown', () => {
        expect(loopWaitMs(R, 14 - LOOP_END_EARLY_S - LOOP_TIMER_WINDOW_S - 0.01)).toBeNull();
        expect(loopWaitMs(R, 14.2)).toBeNull();
        expect(loopWaitMs(R, NaN)).toBeNull();
        expect(loopWaitMs(null, 13.9)).toBeNull();
    });
    it('never sets a zero timer right at the edge', () => {
        expect(loopWaitMs(R, 14 - LOOP_END_EARLY_S - 0.0001)).toBe(4);
    });
});

describe('loopEndedWraps', () => {
    it('wraps on ended only when the selection runs to the track end', () => {
        expect(loopEndedWraps({ start: 50, end: 59.9 }, 60)).toBe(true);
        expect(loopEndedWraps({ start: 10, end: 20 }, 60)).toBe(false);
        expect(loopEndedWraps(null, 60)).toBe(false);
    });
});

describe('loopStartFor', () => {
    it('moves a playhead outside the selection to its start, leaves one inside', () => {
        expect(loopStartFor(R, 5)).toBe(10);
        expect(loopStartFor(R, 20)).toBe(10);
        expect(loopStartFor(R, 14)).toBe(10); // the end is outside
        expect(loopStartFor(R, 12)).toBeNull();
        expect(loopStartFor(R, 10)).toBeNull();
    });
});

describe('isLoopWrapStep (a wrap is not the person’s jump)', () => {
    it('is a wrap when it steps back from inside to just after the start', () => {
        expect(isLoopWrapStep(13.8, 10.02, R)).toBe(true);
        expect(isLoopWrapStep(14.1, 10, R)).toBe(true);
    });
    it('is not a wrap forwards, far from the start, from outside, or with no loop', () => {
        expect(isLoopWrapStep(10.02, 13.8, R)).toBe(false);
        expect(isLoopWrapStep(13.8, 11, R)).toBe(false);
        expect(isLoopWrapStep(40, 10, R)).toBe(false);
        expect(isLoopWrapStep(13.8, 10, null)).toBe(false);
    });
});

describe('loopedPlayhead (Follow runs the playhead on between updates)', () => {
    it('folds an extrapolation past the end back to the start', () => {
        expect(loopedPlayhead(14.5, 13.8, R)).toBeCloseTo(10.5);
    });
    it('leaves it alone before the end, outside the loop, or with no loop', () => {
        expect(loopedPlayhead(13.9, 13.8, R)).toBe(13.9);
        expect(loopedPlayhead(30.5, 30, R)).toBe(30.5); // played on beyond, after a seek
        expect(loopedPlayhead(14.5, 13.8, null)).toBe(14.5);
    });
});

describe('slideFocus', () => {
    it('keeps the loop centred while it fits the view and the playhead wraps in it', () => {
        expect(slideFocus(11, R, 10)).toBe(12);
    });
    it('follows the playhead when the loop is wider than the view or the playhead is outside', () => {
        expect(slideFocus(11, R, 4)).toBe(11);
        expect(slideFocus(30, R, 10)).toBe(30);
        expect(slideFocus(11, null, 10)).toBe(11);
    });
});

describe('loopHoldTolerance', () => {
    it('lets a short loop\u2019s wrap through the hold-back', () => {
        expect(loopHoldTolerance({ start: 0, end: 0.2 })).toBeCloseTo(0.1);
        expect(loopHoldTolerance(R)).toBe(0.25);
        expect(loopHoldTolerance(null)).toBe(0.25);
    });
});
