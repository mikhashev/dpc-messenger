// Loop the selection (Mike, DPC Project #48, 2026-12-11, from a musician's review of the player):
// the region selected on the waveform plays in a loop until Loop is turned off or the selection
// goes. The pure rules; services/music.ts applies them to the one audio element, and
// MusicWaveform.svelte keeps Follow and the page turn coherent with them. No DOM.
//
// When the playhead wraps: it crossed the selection's end by playing, never by a seek. A seek
// (the person's, a key, a comment click) places the playhead where it was put: before the
// selection it plays into it and loops, after it it plays on, as a DAW's loop does. `timeupdate`
// comes only every 15-250 ms, so near the end a timer is set for the moment the end is reached;
// a hidden webview throttles timers, and then the wrap lands on the next `timeupdate`.

export interface LoopRange {
    start: number;
    end: number;
    /** The library track the selection was made on; null: whatever the element holds (the A/B
     *  review, where the same seconds of every take are compared). */
    trackId?: string | null;
}

/** A selection shorter than this does not loop. */
export const LOOP_MIN_S = 0.05;
/** The wrap may come this much before the end (a timer fires a little early). */
export const LOOP_END_EARLY_S = 0.01;
/** Within this much of the end a timer is set for the end itself. */
export const LOOP_TIMER_WINDOW_S = 0.6;
/** A selection ending this close to the track's end may reach `ended`: that wraps too. */
export const LOOP_END_SLACK_S = 0.3;
/** A step back that lands this close after the selection's start is a wrap, not a jump. */
export const LOOP_WRAP_NEAR_S = 0.3;

/** The loop range of a selection, or null when there is none or it is too short to loop. */
export function loopRangeOf(
    sel: { start: number; end: number } | null | undefined,
    trackId: string | null = null,
): LoopRange | null {
    if (!sel || !Number.isFinite(sel.start) || !Number.isFinite(sel.end)) return null;
    const start = Math.max(0, Math.min(sel.start, sel.end));
    const end = Math.max(sel.start, sel.end);
    if (end - start < LOOP_MIN_S) return null;
    return { start, end, trackId };
}

/** Whether the playhead, at `prev` on the last look and at `t` now, has played across the end and
 *  goes back to the start. A seek in between (`seeked`) never wraps; nor does a first look
 *  (`prev` null: the loop was just turned on, or a new source loaded). One step may jump the
 *  whole selection (shorter than a `timeupdate` step): crossing the end is what counts. */
export function loopShouldWrap(r: LoopRange | null, prev: number | null, t: number, seeked: boolean): boolean {
    if (!r || seeked || prev == null || !Number.isFinite(prev) || !Number.isFinite(t)) return false;
    const edge = r.end - LOOP_END_EARLY_S;
    return prev < edge && t >= edge;
}

/** How long until the end, in ms, when it is near (within LOOP_TIMER_WINDOW_S of `t`, at the
 *  element's `rate`); null when it is far, behind, or `t` is unknown. */
export function loopWaitMs(r: LoopRange | null, t: number, rate = 1): number | null {
    if (!r || !Number.isFinite(t)) return null;
    const left = r.end - LOOP_END_EARLY_S - t;
    if (!(left > 0) || left > LOOP_TIMER_WINDOW_S) return null;
    const k = Number.isFinite(rate) && rate > 0 ? rate : 1;
    return Math.max(4, Math.round((left / k) * 1000));
}

/** Whether an `ended` belongs to the loop (the selection runs to the track's end) and goes back
 *  to the start instead of moving the queue on. */
export function loopEndedWraps(r: LoopRange | null, duration: number): boolean {
    if (!r) return false;
    if (!(duration > 0)) return true;
    return r.end >= duration - LOOP_END_SLACK_S;
}

/** Turning Loop on with the playhead outside the selection moves it to the start (the person
 *  asked to hear the selection); inside, it stays. Null: stay. */
export function loopStartFor(r: LoopRange | null, t: number): number | null {
    if (!r) return null;
    if (Number.isFinite(t) && t >= r.start && t < r.end) return null;
    return r.start;
}

/** Whether a step back from `prev` to `at` is a wrap of the loop (not the person's jump): it
 *  lands just after the start, from inside the selection. */
export function isLoopWrapStep(prev: number, at: number, r: LoopRange | null): boolean {
    if (!r || !Number.isFinite(prev) || !Number.isFinite(at) || !(at < prev)) return false;
    return prev >= r.start && prev <= r.end + LOOP_WRAP_NEAR_S && at >= r.start - 0.05 && at <= r.start + LOOP_WRAP_NEAR_S;
}

/** The extrapolated playhead `t` (Follow runs it on between updates) folded back into the loop
 *  when the last reported position `anchor` was inside it: it never draws past the end. */
export function loopedPlayhead(t: number, anchor: number, r: LoopRange | null): number {
    if (!r || !Number.isFinite(t) || !Number.isFinite(anchor)) return t;
    const span = r.end - r.start;
    if (!(span > 0) || anchor < r.start || anchor >= r.end || t < r.end) return t;
    return r.start + ((t - r.start) % span);
}

/** The time Follow keeps at the centre of a view `span` wide: the loop's middle while the loop
 *  fits in the view and the playhead wraps inside it (the window stands still), else the playhead. */
export function slideFocus(t: number, r: LoopRange | null, span: number): number {
    if (!r || !(span > 0) || !Number.isFinite(t)) return t;
    const inside = t >= r.start && t <= r.end;
    return inside && r.end - r.start <= span * 0.9 ? (r.start + r.end) / 2 : t;
}

/** The hold-back tolerance of a sliding playhead: a loop shorter than twice the default is not held. */
export function loopHoldTolerance(r: LoopRange | null, tolerance = 0.25): number {
    if (!r) return tolerance;
    return Math.min(tolerance, (r.end - r.start) / 2);
}
