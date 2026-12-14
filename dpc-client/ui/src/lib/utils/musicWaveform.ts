// The pure parts of the waveform view (MusicWaveform.svelte): time <-> x, the time ruler's
// tick spacing, a drag turned into a region, which comment marker the pointer is on, and
// how the core's peaks become bars. No DOM here, so it all tests without a canvas.

import type { MusicComment } from './musicComments';

/** The core's peaks: one `[min, max]` per bucket, each in -1..1 (`music/peaks.py`). */
export type Peak = [number, number];

/** A region shorter than this is a click, not a region. */
export const MIN_REGION_S = 0.2;
/** A pointer that moved fewer pixels than this between down and up is a click. */
export const DRAG_THRESHOLD_PX = 4;
/** How close (px) the pointer must be to a point marker's line to hit it: a hit area of twice this
 *  (16 px), never under `MARKER_MIN_HIT_PX` for a pointer. */
export const MARKER_HIT_PX = 8;
/** The smallest hit area (px) a comment marker may have, in the waveform and in the strip. */
export const MARKER_MIN_HIT_PX = 12;

const clamp = (v: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, v));

/** The x (px) of time `t`, clamped to 0..width. 0 when the duration or the width is unusable. */
export function timeToX(t: number, duration: number, width: number): number {
    if (!(duration > 0) || !(width > 0) || !Number.isFinite(t)) return 0;
    return clamp((t / duration) * width, 0, width);
}

/** The time (s) at x px, clamped to 0..duration. */
export function xToTime(x: number, duration: number, width: number): number {
    if (!(duration > 0) || !(width > 0) || !Number.isFinite(x)) return 0;
    return clamp((x / width) * duration, 0, duration);
}

/** Whether the static time ruler must be redrawn when the total duration goes from `prev` to
 *  `next`: the ruler cannot draw at 0, so a first real duration (or a changed one) needs a draw. */
export function rulerNeedsRedraw(prev: number, next: number): boolean {
    if (!(next > 0)) return false;
    return !(prev > 0) || Math.abs(next - prev) > 1e-6;
}

export interface TickPlan {
    /** Seconds between labelled (long) ticks. */
    label: number;
    /** Seconds between short ticks. */
    minor: number;
}

// label step -> minor step; a labelled tick is also a minor one.
const TICK_STEPS: TickPlan[] = [
    { label: 1, minor: 0.5 },
    { label: 2, minor: 1 },
    { label: 5, minor: 1 },
    { label: 10, minor: 5 },
    { label: 15, minor: 5 },
    { label: 30, minor: 10 },
    { label: 60, minor: 10 },
    { label: 120, minor: 30 },
    { label: 300, minor: 60 },
    { label: 600, minor: 120 },
    { label: 1800, minor: 300 },
];

// Sub-second steps, only for a zoomed view (labels then carry tenths).
const FINE_TICK_STEPS: TickPlan[] = [
    { label: 0.1, minor: 0.05 },
    { label: 0.2, minor: 0.1 },
    { label: 0.5, minor: 0.1 },
];

/** The smallest step whose labels are at least `minLabelPx` apart at this zoom. `span` is the
 *  seconds shown across `width`; `fine` allows sub-second labels (a zoomed view). */
export function chooseTicks(span: number, width: number, minLabelPx = 64, fine = false): TickPlan {
    if (!(span > 0) || !(width > 0)) return TICK_STEPS[TICK_STEPS.length - 1];
    const pxPerS = width / span;
    const steps = fine ? [...FINE_TICK_STEPS, ...TICK_STEPS] : TICK_STEPS;
    return steps.find(s => s.label * pxPerS >= minLabelPx) ?? TICK_STEPS[TICK_STEPS.length - 1];
}

/** The tick times in 0..duration for a plan: `{t, labelled}`, in order. */
export function tickTimes(duration: number, plan: TickPlan): { t: number; labelled: boolean }[] {
    return tickTimesIn(0, duration, plan);
}

/** The tick times in `start..end` (both inside the track) for a plan, in order. */
export function tickTimesIn(start: number, end: number, plan: TickPlan): { t: number; labelled: boolean }[] {
    const out: { t: number; labelled: boolean }[] = [];
    if (!(end > 0) || !(end > start) || !(plan.minor > 0)) return out;
    const first = Math.max(0, Math.ceil(Math.max(0, start) / plan.minor - 1e-9));
    const last = Math.floor(end / plan.minor + 1e-9);
    for (let i = first; i <= last; i++) {
        const t = Math.round(i * plan.minor * 1000) / 1000 + 0; // never -0
        out.push({ t, labelled: Math.abs(t / plan.label - Math.round(t / plan.label)) < 1e-6 });
    }
    return out;
}

/** Two times (any order, any range) as a region inside 0..duration, or null when it is
 *  shorter than `minLength` (then it is a click). */
export function normalizeRegion(
    a: number,
    b: number,
    duration: number,
    minLength = MIN_REGION_S,
): { start: number; end: number } | null {
    if (!(duration > 0) || !Number.isFinite(a) || !Number.isFinite(b)) return null;
    const start = clamp(Math.min(a, b), 0, duration);
    const end = clamp(Math.max(a, b), 0, duration);
    if (end - start < minLength) return null;
    return { start, end };
}

/** A pointer drag from `x0` to `x1` (px) as a region, or null for a click. */
export function dragToRegion(
    x0: number,
    x1: number,
    duration: number,
    width: number,
    minLength = MIN_REGION_S,
    view?: View,
): { start: number; end: number } | null {
    if (Math.abs(x1 - x0) < DRAG_THRESHOLD_PX) return null;
    const xt = scaleOf(duration, width, view).xt;
    return normalizeRegion(xt(x0), xt(x1), duration, minLength);
}

/** The shortest drag that makes a region from a click. A hand that moves a few pixels while it
 *  clicks to seek made a sub-second region and opened the comment form instead of seeking. */
export const MIN_DRAG_REGION_S = 1;

/** Where a click at `x` px seeks: a point marker's time when it is within reach, a region's start
 *  when the click is on that region's left edge, else the time under the pointer. Inside a region's
 *  band the click seeks where it lands: snapping to the start there made the inside unreachable. */
export function seekTarget(
    x: number,
    comments: Pick<MusicComment, 'id' | 't_start' | 't_end'>[],
    duration: number,
    width: number,
    tolerance = MARKER_HIT_PX,
    view?: View,
): number {
    const { tx, xt } = scaleOf(duration, width, view);
    const at = xt(x);
    if (!(duration > 0) || !(width > 0)) return at;
    const reach = Math.max(tolerance, MARKER_MIN_HIT_PX / 2);
    let best: { t: number; d: number; point: boolean } | null = null;
    for (const c of comments) {
        const d = Math.abs(x - tx(c.t_start));
        if (d > reach) continue;
        const point = c.t_end == null;
        if (!best || (point && !best.point) || (point === best.point && d < best.d)) best = { t: c.t_start, d, point };
    }
    return best ? best.t : at;
}

/** Whether `t` lies outside a draft region (a click there lets the draft go). */
export function outsideDraft(t: number, draft: { start: number; end: number } | null): boolean {
    return !!draft && (t < draft.start || t > draft.end);
}

/** The comment under the pointer at `x` px, or null. A point wins over a region and the
 *  nearer point over a farther one; of several regions the narrowest wins. Every marker is hit
 *  across at least `MARKER_MIN_HIT_PX`: a `tolerance` under half of it is raised to half of it, and
 *  a region narrower than it is hit across that width, centred on the region (follow-up 16,
 *  Zcode #188 finding 11: the minimum was only asserted in a test). */
export function hitMarker(
    x: number,
    comments: Pick<MusicComment, 'id' | 't_start' | 't_end'>[],
    duration: number,
    width: number,
    tolerance = MARKER_HIT_PX,
    view?: View,
): string | null {
    if (!(duration > 0) || !(width > 0)) return null;
    const { tx } = scaleOf(duration, width, view);
    const reach = Math.max(tolerance, MARKER_MIN_HIT_PX / 2);
    let point: { id: string; d: number } | null = null;
    let region: { id: string; w: number } | null = null;
    for (const c of comments) {
        const left = tx(c.t_start);
        if (c.t_end == null) {
            const d = Math.abs(x - left);
            if (d <= reach && (!point || d < point.d)) point = { id: c.id, d };
        } else {
            const right = tx(c.t_end);
            const pad = Math.max(1, (MARKER_MIN_HIT_PX - (right - left)) / 2);
            if (x >= left - pad && x <= right + pad && (!region || right - left < region.w)) {
                region = { id: c.id, w: right - left };
            }
        }
    }
    return point?.id ?? region?.id ?? null;
}

/** How many bars fit in `widthPx` for a bar `barPx` wide with `gapPx` between them. */
export function barCount(widthPx: number, barPx: number, gapPx: number): number {
    if (!(widthPx > 0) || !(barPx > 0)) return 0;
    return Math.max(1, Math.floor((widthPx + gapPx) / (barPx + gapPx)));
}

/** The peaks resampled to `bars` bars. Several peaks into one bar keep the extremes (the
 *  lowest min, the highest max); fewer peaks than bars repeat the nearest one. */
export function resamplePeaks(peaks: readonly Peak[], bars: number): Peak[] {
    const n = peaks.length;
    if (n === 0 || bars <= 0) return [];
    const out: Peak[] = [];
    for (let i = 0; i < bars; i++) {
        const lo = Math.floor((i * n) / bars);
        const hi = Math.max(lo + 1, Math.floor(((i + 1) * n) / bars));
        let min = 1;
        let max = -1;
        for (let k = lo; k < Math.min(hi, n); k++) {
            if (peaks[k][0] < min) min = peaks[k][0];
            if (peaks[k][1] > max) max = peaks[k][1];
        }
        out.push([min, max]);
    }
    return out;
}

/** A bar's vertical extent on a canvas `height` px tall, the zero line in the middle. A
 *  full-scale peak reaches the edge; a silent bar is still `minBarPx` thick so the line
 *  shows. */
export function barRect(peak: Peak, height: number, minBarPx = 1): { y: number; h: number } {
    const mid = height / 2;
    const amp = Math.max(Math.abs(peak[0]), Math.abs(peak[1]));
    const half = Math.max(minBarPx / 2, clamp(amp, 0, 1) * mid);
    return { y: mid - half, h: half * 2 };
}

/** "0:26.3": minutes, seconds and tenths, for the hover tooltip; `digits` 2 gives hundredths
 *  ("1:54.30"), for a zoomed view. */
export function formatTimeFine(t: number | null | undefined, digits: 1 | 2 = 1): string {
    if (t == null || !Number.isFinite(t) || t < 0) return '–:––';
    const unit = digits === 2 ? 100 : 10;
    const parts = Math.floor(t * unit + 1e-6);
    const s = Math.floor(parts / unit);
    const m = Math.floor(s / 60);
    return `${m}:${String(s % 60).padStart(2, '0')}.${String(parts % unit).padStart(digits, '0')}`;
}

// -- zoom: the seconds shown across the canvas ------------------------------------------------

/** The part of the track the canvas shows: `span` seconds from `start`. The whole track is
 *  `{start: 0, span: duration}`; a zoomed view is narrower and scrolls. */
export interface View {
    start: number;
    span: number;
}

/** The deepest zoom, in px per second: 5 ms a pixel, the core's fine peak bucket
 *  (`peaks.FINE_RATE`), so a point lands well inside the card's 50 ms. */
export const MAX_PX_PER_S = 200;
/** One +/- step and one wheel notch. */
export const ZOOM_STEP = 2;
export const WHEEL_ZOOM_STEP = 1.25;

/** The whole track. */
export function fullView(duration: number): View {
    return { start: 0, span: duration > 0 ? duration : 0 };
}

/** The narrowest span the view may have at this width: never under 5 ms a pixel, never over
 *  the whole track (a track shorter than the canvas cannot be zoomed). */
export function minSpan(duration: number, width: number): number {
    if (!(duration > 0)) return 0;
    if (!(width > 0)) return duration;
    return Math.min(duration, width / MAX_PX_PER_S);
}

/** A view moved and narrowed into the track: `minSpan..duration` wide, inside `0..duration`. */
export function clampView(view: View, duration: number, width: number): View {
    if (!(duration > 0)) return fullView(duration);
    const lo = minSpan(duration, width);
    const span = Number.isFinite(view.span) ? clamp(view.span, lo, duration) : duration;
    const start = Number.isFinite(view.start) ? clamp(view.start, 0, duration - span) : 0;
    return { start, span };
}

/** Whether the view shows less than the whole track. */
export function isZoomed(view: View, duration: number): boolean {
    return duration > 0 && view.span < duration - 1e-9;
}

/** The view zoomed by `factor` (>1 in, <1 out) keeping time `anchor` under the same pixel. */
export function zoomView(view: View, factor: number, anchor: number, duration: number, width: number): View {
    if (!(duration > 0) || !(factor > 0)) return clampView(view, duration, width);
    const at = Number.isFinite(anchor) ? clamp(anchor, view.start, view.start + view.span) : view.start + view.span / 2;
    const frac = view.span > 0 ? (at - view.start) / view.span : 0.5;
    const span = clamp(view.span / factor, minSpan(duration, width), duration);
    return clampView({ start: at - frac * span, span }, duration, width);
}

/** The view moved by `seconds` (negative: earlier). */
export function panView(view: View, seconds: number, duration: number, width: number): View {
    return clampView({ start: view.start + (Number.isFinite(seconds) ? seconds : 0), span: view.span }, duration, width);
}

/** The view that shows `start..end` (a region) with a little room on both sides. */
export function viewOfRange(start: number, end: number, duration: number, width: number, margin = 0.1): View {
    const a = Math.min(start, end);
    const b = Math.max(start, end);
    const span = Math.max(b - a, 0) * (1 + 2 * margin);
    return clampView({ start: a - (span - (b - a)) / 2, span }, duration, width);
}

/** The view a playhead at `t` needs: unchanged while `t` is inside it, else the page that starts
 *  just before `t` (a page turn while playing, a jump after a seek). */
export function followPlayhead(view: View, t: number, duration: number, width: number, lead = 0.05): View {
    if (!Number.isFinite(t) || !(duration > 0)) return view;
    if (t >= view.start && t <= view.start + view.span) return view;
    return clampView({ start: t - view.span * lead, span: view.span }, duration, width);
}

/** The view that slides with the playhead: `t` sits at `anchor` (0.5: the centre) of the view,
 *  kept inside the track, so near either end the playhead leaves the anchor instead. */
export function slideView(view: View, t: number, duration: number, width: number, anchor = 0.5): View {
    if (!Number.isFinite(t) || !(duration > 0)) return view;
    const a = Number.isFinite(anchor) ? clamp(anchor, 0, 1) : 0.5;
    return clampView({ start: t - view.span * a, span: view.span }, duration, width);
}

/** How long a position update may be extrapolated: `timeupdate` comes every 15-250 ms, so a
 *  second of silence means the audio stalled and the playhead must not run on alone. */
export const MAX_EXTRAPOLATE_S = 1;

/** Where the playhead is `nowMs`, from the last reported position `lastPos` that arrived at
 *  `lastAtMs` (performance.now() clock): it runs on at `rate` while playing, stands when paused. */
export function playheadAt(lastPos: number, lastAtMs: number, nowMs: number, playing: boolean, rate = 1): number {
    if (!Number.isFinite(lastPos)) return 0;
    if (!playing) return lastPos;
    const dt = (nowMs - lastAtMs) / 1000;
    if (!(dt > 0)) return lastPos;
    const r = Number.isFinite(rate) && rate > 0 ? rate : 1;
    return lastPos + Math.min(dt, MAX_EXTRAPOLATE_S) * r;
}

/** A fresh update that lands a little behind the extrapolated playhead is not shown moving
 *  backwards: the shown time waits for it. A larger step back (a seek, a loop) goes through. */
export function holdBack(prev: number | null, next: number, tolerance = 0.25): number {
    if (prev != null && next < prev && prev - next < tolerance) return prev;
    return next;
}

/** Whether layers built for a view starting at `builtStart` no longer have room (a quarter of a
 *  view's width) on the side the view has moved to. */
export function layerNeedsRebuild(builtStart: number, viewStart: number, span: number, fraction = 0.25): boolean {
    if (!(span > 0)) return false;
    return Math.abs(viewStart - builtStart) > span * fraction;
}

/** Bars of a wide strip: the finer bars where the fetched window `from..to` covers the whole
 *  bar, else the coarse ones (`coarse` and `fine` are both laid over `strip` bar by bar). */
export function mergeBars(coarse: readonly Peak[], fine: readonly Peak[], strip: View, from: number, to: number): Peak[] {
    const n = coarse.length;
    if (n === 0 || fine.length !== n || !(strip.span > 0)) return coarse.slice();
    const out: Peak[] = [];
    for (let i = 0; i < n; i++) {
        const t0 = strip.start + (i * strip.span) / n;
        const t1 = strip.start + ((i + 1) * strip.span) / n;
        out.push(t0 >= from - 1e-6 && t1 <= to + 1e-6 ? fine[i] : coarse[i]);
    }
    return out;
}

/** The x (px) of `t` in a view: not clamped, so a time outside the view is outside 0..width. */
export function viewTimeToX(t: number, view: View, width: number): number {
    if (!(view.span > 0) || !(width > 0) || !Number.isFinite(t)) return 0;
    return ((t - view.start) / view.span) * width;
}

/** The time at `x` px in a view, clamped to 0..duration. */
export function viewXToTime(x: number, view: View, width: number, duration: number): number {
    if (!(view.span > 0) || !(width > 0) || !(duration > 0) || !Number.isFinite(x)) return 0;
    return clamp(view.start + (x / width) * view.span, 0, duration);
}

/** The two mappings of a drawing: the whole track (the old clamped ones) or a view. */
function scaleOf(duration: number, width: number, view?: View) {
    if (!view) {
        return { tx: (t: number) => timeToX(t, duration, width), xt: (x: number) => xToTime(x, duration, width) };
    }
    return { tx: (t: number) => viewTimeToX(t, view, width), xt: (x: number) => viewXToTime(x, view, width, duration) };
}

/** The shortest drag that makes a region at this zoom. The whole track keeps `MIN_DRAG_REGION_S`
 *  (a hand that moves a few pixels while it clicks must still seek); zoomed in, the guard is the
 *  same few pixels, so a word or a beat (0.2 s) can be dragged. */
export const DRAG_REGION_MIN_PX = 8;
export function dragMinRegionS(view: View, duration: number, width: number): number {
    if (!isZoomed(view, duration) || !(width > 0)) return MIN_DRAG_REGION_S;
    return Math.max(MIN_REGION_S, Math.min(MIN_DRAG_REGION_S, (DRAG_REGION_MIN_PX * view.span) / width));
}

/** The length of the region a click makes in Region mode: `full` seconds, but at most a quarter
 *  of a zoomed view (a 4 s region would not fit in 6 s on screen), never under `MIN_REGION_S`. */
export function clickRegionS(full: number, view: View, duration: number): number {
    if (!isZoomed(view, duration)) return full;
    return Math.max(MIN_REGION_S, Math.min(full, view.span / 4));
}

/** The bars of a view from peaks that cover `from..to` seconds (the whole track's or a fetched
 *  window's): bar i covers `start + i*span/bars ..` and keeps the extremes of the peaks under it.
 *  A bar outside the peaks' cover is silent. */
export function peaksForView(peaks: readonly Peak[], from: number, to: number, view: View, bars: number): Peak[] {
    const n = peaks.length;
    if (bars <= 0) return [];
    const out: Peak[] = [];
    if (n === 0 || !(to > from) || !(view.span > 0)) {
        for (let i = 0; i < bars; i++) out.push([0, 0]);
        return out;
    }
    const perS = n / (to - from);
    for (let i = 0; i < bars; i++) {
        const t0 = view.start + (i * view.span) / bars;
        const t1 = view.start + ((i + 1) * view.span) / bars;
        const lo = Math.max(0, Math.floor((t0 - from) * perS));
        const hi = Math.min(n, Math.max(lo + 1, Math.ceil((t1 - from) * perS - 1e-9)));
        if (t1 <= from || t0 >= to || lo >= n) {
            out.push([0, 0]);
            continue;
        }
        let min = 1;
        let max = -1;
        for (let k = lo; k < hi; k++) {
            if (peaks[k][0] < min) min = peaks[k][0];
            if (peaks[k][1] > max) max = peaks[k][1];
        }
        out.push([min, max]);
    }
    return out;
}

/** Whether the whole track's `count` peaks are too coarse for `bars` bars across `view`, so a
 *  finer window must be asked of the core. */
export function needsFinerPeaks(count: number, duration: number, view: View, bars: number): boolean {
    if (!(duration > 0) || !(view.span > 0) || bars <= 0) return false;
    return (count * view.span) / duration < bars;
}

/** The window to ask the core for: the view and one view's width on each side, so a scroll of
 *  less than a page needs no new request; null when `have` (a fetched window) already covers the
 *  view at this zoom (its resolution is within a factor of two of the view's). */
export function peakWindowFor(
    view: View,
    duration: number,
    have: { from: number; to: number; span: number } | null,
    margin = 0,
): { from: number; to: number } | null {
    if (!(duration > 0) || !(view.span > 0)) return null;
    // `margin` (in views): a sliding view asks again once less than that much of a view is left
    // beyond its edges, so the next window arrives before the bars run out.
    const lo = Math.max(0, view.start - margin * view.span);
    const hi = Math.min(duration, view.start + view.span * (1 + margin));
    if (have && have.from <= lo + 1e-6 && have.to >= hi - 1e-6
        && have.span <= view.span * 2 + 1e-9 && have.span >= view.span / 2 - 1e-9) return null;
    return { from: Math.max(0, view.start - view.span), to: Math.min(duration, view.start + 2 * view.span) };
}
