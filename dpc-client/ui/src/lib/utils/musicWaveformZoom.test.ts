// The waveform's zoom (THE-WAVEFORM-CANNOT-BE-ZOOMED...): time <-> x in a view at several zooms
// and scroll offsets, the limits, markers and regions placed under zoom, and the bars of a view.
import { describe, expect, it } from 'vitest';
import {
    chooseTicks,
    clampView,
    clickRegionS,
    dragMinRegionS,
    dragToRegion,
    followPlayhead,
    formatTimeFine,
    fullView,
    hitMarker,
    isZoomed,
    MAX_PX_PER_S,
    MIN_DRAG_REGION_S,
    MIN_REGION_S,
    minSpan,
    needsFinerPeaks,
    panView,
    peaksForView,
    peakWindowFor,
    seekTarget,
    tickTimesIn,
    viewOfRange,
    viewTimeToX,
    viewXToTime,
    zoomView,
    type Peak,
    type View,
} from './musicWaveform';

const W = 1300; // the card's width
const D = 240; // a 4 minute track

describe('time and x in a view', () => {
    it('zoom 1 is the whole track: 240 s over 1300 px', () => {
        const v = fullView(D);
        expect(viewTimeToX(120, v, W)).toBe(650);
        expect(viewXToTime(650, v, W, D)).toBe(120);
        expect(isZoomed(v, D)).toBe(false);
    });
    it('a zoomed and scrolled view maps both ways round-trip at several zooms and offsets', () => {
        for (const span of [120, 30, 6.5]) {
            for (const start of [0, 17.25, D - span]) {
                const v: View = { start, span };
                for (const t of [start, start + span / 3, start + span]) {
                    const x = viewTimeToX(t, v, W);
                    expect(viewXToTime(x, v, W, D)).toBeCloseTo(t, 9);
                }
                expect(viewTimeToX(start, v, W)).toBeCloseTo(0, 9);
                expect(viewTimeToX(start + span, v, W)).toBeCloseTo(W, 9);
            }
        }
    });
    it('a time outside the view falls outside 0..width (not clamped onto the edge)', () => {
        const v = { start: 100, span: 10 };
        expect(viewTimeToX(90, v, W)).toBeLessThan(0);
        expect(viewTimeToX(111, v, W)).toBeGreaterThan(W);
    });
    it('x outside the canvas still gives a time inside the track', () => {
        expect(viewXToTime(-50, { start: 0, span: 10 }, W, D)).toBe(0);
        expect(viewXToTime(W + 999, { start: D - 10, span: 10 }, W, D)).toBe(D);
    });
    it('a click at max zoom lands within 5 ms (the card asks for 50 ms at 1:54.30)', () => {
        const v = zoomView(fullView(D), 1e9, 114.3, D, W);
        expect(v.span).toBeCloseTo(W / MAX_PX_PER_S, 9);
        const x = Math.round(viewTimeToX(114.3, v, W)); // a whole pixel, as the pointer gives
        expect(Math.abs(viewXToTime(x, v, W, D) - 114.3)).toBeLessThanOrEqual(1 / MAX_PX_PER_S);
    });
    it('a zero length track or no width maps everything to 0', () => {
        expect(viewTimeToX(5, fullView(0), W)).toBe(0);
        expect(viewXToTime(5, fullView(0), W, 0)).toBe(0);
        expect(viewTimeToX(5, fullView(D), 0)).toBe(0);
        expect(viewTimeToX(NaN, fullView(D), W)).toBe(0);
    });
});

describe('the limits of the zoom', () => {
    it('the deepest zoom is 5 ms a pixel', () => {
        expect(minSpan(D, W)).toBeCloseTo(6.5, 9);
        expect(clampView({ start: 10, span: 0.1 }, D, W).span).toBeCloseTo(6.5, 9);
    });
    it('a track shorter than the canvas at 5 ms a pixel cannot be zoomed', () => {
        expect(minSpan(4, W)).toBe(4);
        expect(isZoomed(zoomView(fullView(4), 8, 2, 4, W), 4)).toBe(false);
    });
    it('zero length: no zoom, no crash', () => {
        expect(minSpan(0, W)).toBe(0);
        expect(zoomView(fullView(0), 2, 0, 0, W)).toEqual({ start: 0, span: 0 });
        expect(clampView({ start: 5, span: 5 }, 0, W)).toEqual({ start: 0, span: 0 });
    });
    it('a view is kept inside the track', () => {
        expect(clampView({ start: -5, span: 20 }, D, W)).toEqual({ start: 0, span: 20 });
        expect(clampView({ start: 235, span: 20 }, D, W)).toEqual({ start: 220, span: 20 });
        expect(clampView({ start: 3, span: 999 }, D, W)).toEqual({ start: 0, span: D });
        expect(clampView({ start: NaN, span: NaN }, D, W)).toEqual({ start: 0, span: D });
    });
});

describe('zoom, scroll and follow', () => {
    it('zooming keeps the anchor time under the same pixel', () => {
        const v0: View = { start: 40, span: 80 };
        const anchor = 70;
        const x0 = viewTimeToX(anchor, v0, W);
        const v1 = zoomView(v0, 2, anchor, D, W);
        expect(v1.span).toBe(40);
        expect(viewTimeToX(anchor, v1, W)).toBeCloseTo(x0, 9);
        const v2 = zoomView(v1, 0.5, anchor, D, W);
        expect(v2).toEqual(v0);
    });
    it('zooming out past the whole track gives the whole track', () => {
        expect(zoomView({ start: 100, span: 50 }, 0.01, 120, D, W)).toEqual(fullView(D));
    });
    it('zooming at the end of the track stays inside it', () => {
        const v = zoomView(fullView(D), 4, D, D, W);
        expect(v.start + v.span).toBeCloseTo(D, 9);
    });
    it('scrolling moves by seconds and stops at both ends', () => {
        expect(panView({ start: 50, span: 10 }, 5, D, W)).toEqual({ start: 55, span: 10 });
        expect(panView({ start: 5, span: 10 }, -50, D, W)).toEqual({ start: 0, span: 10 });
        expect(panView({ start: 225, span: 10 }, 50, D, W)).toEqual({ start: 230, span: 10 });
    });
    it('the playhead inside the view leaves it alone; past the right edge it turns the page', () => {
        const v = { start: 60, span: 20 };
        expect(followPlayhead(v, 70, D, W)).toBe(v);
        expect(followPlayhead(v, 80, D, W)).toBe(v);
        expect(followPlayhead(v, 80.02, D, W)).toEqual({ start: 80.02 - 1, span: 20 });
    });
    it('a seek before the view or into the last page brings the view to it, inside the track', () => {
        expect(followPlayhead({ start: 60, span: 20 }, 10, D, W)).toEqual({ start: 9, span: 20 });
        expect(followPlayhead({ start: 60, span: 20 }, 239, D, W)).toEqual({ start: 220, span: 20 });
    });
    it('a region is framed with room on both sides', () => {
        const v = viewOfRange(100, 110, D, W);
        expect(v.start).toBeCloseTo(99, 9);
        expect(v.span).toBeCloseTo(12, 9);
        expect(viewOfRange(110, 100, D, W)).toEqual(v);
        // a region shorter than the deepest zoom is framed at the deepest zoom
        expect(viewOfRange(50, 50.2, D, W).span).toBeCloseTo(6.5, 9);
    });
});

describe('markers and regions follow the zoom', () => {
    // a view of 10 s from 100 s: 130 px a second
    const v: View = { start: 100, span: 10 };
    const cs = [
        { id: 'p', t_start: 104, t_end: null },
        { id: 'r', t_start: 106, t_end: 108 },
        { id: 'away', t_start: 30, t_end: null },
    ];
    it('a point marker is hit where the zoom draws it, not where the whole track would', () => {
        expect(hitMarker(520, cs, D, W, undefined, v)).toBe('p');
        expect(hitMarker(520 + 20, cs, D, W, undefined, v)).toBeNull();
        expect(hitMarker(910, cs, D, W, undefined, v)).toBe('r');
        // without the view, x 520 is 96 s on the whole track: nothing there
        expect(hitMarker(520, cs, D, W)).toBeNull();
    });
    it('a marker outside the view is never hit, even at the canvas edge', () => {
        const left = [{ id: 'edge', t_start: 99.5, t_end: null }];
        expect(hitMarker(0, left, D, W, undefined, v)).toBeNull();
        expect(hitMarker(0, left, D, W)).toBeNull(); // whole track: 99.5 s is far from x 0
    });
    it('a click seeks to the time under it in the view, snapping to a point within reach', () => {
        expect(seekTarget(650, cs, D, W, undefined, v)).toBeCloseTo(105, 9);
        expect(seekTarget(523, cs, D, W, undefined, v)).toBe(104);
        expect(seekTarget(1105, cs, D, W, undefined, v)).toBeCloseTo(108.5, 9);
    });
    it('a drag makes the region of its times in the view', () => {
        expect(dragToRegion(130, 390, D, W, MIN_REGION_S, v)).toEqual({ start: 101, end: 103 });
    });
    it('zoomed in, a short drag over a word makes a region; at zoom 1 the same pixels stay a click', () => {
        const deep: View = { start: 100, span: 6.5 }; // 200 px a second
        const min = dragMinRegionS(deep, D, W);
        expect(min).toBe(MIN_REGION_S);
        const r = dragToRegion(200, 290, D, W, min, deep); // 90 px = 0.45 s
        expect(r?.start).toBeCloseTo(101, 9);
        expect(r?.end).toBeCloseTo(101.45, 9);
        expect(dragMinRegionS(fullView(D), D, W)).toBe(MIN_DRAG_REGION_S);
        expect(dragToRegion(200, 205, D, W, MIN_DRAG_REGION_S)).toBeNull(); // 5 px = 0.92 s
    });
    it('a click region fits a zoomed view and keeps its length on the whole track', () => {
        expect(clickRegionS(4, fullView(D), D)).toBe(4);
        expect(clickRegionS(4, { start: 0, span: 8 }, D)).toBe(2);
        expect(clickRegionS(4, { start: 0, span: 0.4 }, D)).toBe(MIN_REGION_S);
    });
});

describe('bars of a view', () => {
    // 10 peaks over 0..10 s, each peak's max is its index / 10
    const peaks: Peak[] = Array.from({ length: 10 }, (_, i) => [-i / 10, i / 10] as Peak);
    it('the whole track at as many bars as peaks gives the peaks', () => {
        expect(peaksForView(peaks, 0, 10, { start: 0, span: 10 }, 10)).toEqual(peaks);
    });
    it('a zoomed view takes the peaks under its own seconds', () => {
        const bars = peaksForView(peaks, 0, 10, { start: 4, span: 2 }, 2);
        expect(bars).toEqual([peaks[4], peaks[5]]);
    });
    it('fewer peaks than bars repeat the peak under each bar (no invented detail)', () => {
        const bars = peaksForView(peaks, 0, 10, { start: 4, span: 1 }, 4);
        expect(bars).toEqual([peaks[4], peaks[4], peaks[4], peaks[4]]);
    });
    it('a fetched window is placed by its own seconds; bars outside it are silent', () => {
        const win: Peak[] = [[-0.5, 0.5], [-0.9, 0.9]]; // covers 20..21 s
        const bars = peaksForView(win, 20, 21, { start: 19, span: 3 }, 6);
        expect(bars).toEqual([[0, 0], [0, 0], [-0.5, 0.5], [-0.9, 0.9], [0, 0], [0, 0]]);
    });
    it('several peaks into one bar keep the extremes', () => {
        expect(peaksForView(peaks, 0, 10, { start: 0, span: 10 }, 2)).toEqual([[-0.4, 0.4], [-0.9, 0.9]]);
    });
    it('no peaks, no span or no bars give silence or nothing', () => {
        expect(peaksForView([], 0, 10, { start: 0, span: 10 }, 3)).toEqual([[0, 0], [0, 0], [0, 0]]);
        expect(peaksForView(peaks, 0, 10, { start: 0, span: 0 }, 2)).toEqual([[0, 0], [0, 0]]);
        expect(peaksForView(peaks, 0, 10, { start: 0, span: 10 }, 0)).toEqual([]);
    });
});

describe('when to ask the core for finer peaks', () => {
    it('2000 peaks are enough for 433 bars of the whole track and for zoom 4, not for zoom 8', () => {
        expect(needsFinerPeaks(2000, D, fullView(D), 433)).toBe(false);
        expect(needsFinerPeaks(2000, D, { start: 0, span: D / 4 }, 433)).toBe(false);
        expect(needsFinerPeaks(2000, D, { start: 0, span: D / 8 }, 433)).toBe(true);
    });
    it('the window asked is the view and one view on each side, inside the track', () => {
        expect(peakWindowFor({ start: 100, span: 10 }, D, null)).toEqual({ from: 90, to: 120 });
        expect(peakWindowFor({ start: 0, span: 10 }, D, null)).toEqual({ from: 0, to: 20 });
        expect(peakWindowFor({ start: 230, span: 10 }, D, null)).toEqual({ from: 220, to: 240 });
    });
    it('a held window that covers the view at a near zoom needs no new request', () => {
        const have = { from: 90, to: 120, span: 10 };
        expect(peakWindowFor({ start: 95, span: 10 }, D, have)).toBeNull();
        expect(peakWindowFor({ start: 112, span: 10 }, D, have)).toEqual({ from: 102, to: 132 });
        expect(peakWindowFor({ start: 100, span: 4 }, D, have)).toEqual({ from: 96, to: 108 }); // zoomed in 2.5x
    });
    it('zero length asks nothing', () => {
        expect(peakWindowFor(fullView(0), 0, null)).toBeNull();
        expect(needsFinerPeaks(2000, 0, fullView(0), 400)).toBe(false);
    });
});

describe('the ruler and the tooltip at zoom', () => {
    it('a zoomed view gets sub-second labels; the whole track keeps its steps', () => {
        expect(chooseTicks(6.5, W, 64, true)).toEqual({ label: 0.5, minor: 0.1 });
        expect(chooseTicks(1.5, W, 64, true)).toEqual({ label: 0.1, minor: 0.05 });
        expect(chooseTicks(6.5, W)).toEqual({ label: 1, minor: 0.5 });
        expect(chooseTicks(D, W, 64, true)).toEqual(chooseTicks(D, W));
    });
    it('ticks of a scrolled window start at the first step inside it', () => {
        const ticks = tickTimesIn(100.05, 101, { label: 0.5, minor: 0.1 });
        expect(ticks[0].t).toBe(100.1);
        expect(ticks.at(-1)?.t).toBe(101);
        expect(ticks.filter(t => t.labelled).map(t => t.t)).toEqual([100.5, 101]);
        expect(tickTimesIn(5, 5, { label: 1, minor: 0.5 })).toEqual([]);
    });
    it('hundredths for a zoomed tooltip, tenths by default', () => {
        expect(formatTimeFine(114.3, 2)).toBe('1:54.30');
        expect(formatTimeFine(114.307, 2)).toBe('1:54.30');
        expect(formatTimeFine(5.05, 2)).toBe('0:05.05');
        expect(formatTimeFine(114.3)).toBe('1:54.3');
    });
});
