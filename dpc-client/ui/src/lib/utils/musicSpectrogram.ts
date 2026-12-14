// The pure parts of the Spectrogram (S) view under the waveform (MusicWaveform.svelte). The core
// computes the grid (music/spectrogram.py: 256 linear rows of 86 Hz up to 22.05 kHz, a byte per
// cell for -120..0 dBFS, 20 ms columns); this turns it into pixels and frequency labels. No DOM.

/** One answer of `get_music_track_spectrogram`, decoded. `grid` is `cols * rows` bytes, column
 *  after column, the lowest frequency first; `clip` is a clipped sample count per column. */
export interface SpectrogramWindow {
    grid: Uint8Array;
    clip: Uint8Array;
    cols: number;
    rows: number;
    /** The seconds the columns cover (the core widens a request to whole columns). */
    from: number;
    to: number;
    maxHz: number;
    dbFloor: number;
    clippedSamples: number;
    truncated: boolean;
}

/** Base64 to bytes (`atob` is in every webview and in Node). */
export function decodeBase64(s: string): Uint8Array {
    const bin = atob(s || '');
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
}

// Dark to bright, the usual audio-editor ramp: silence is near black, -60 dB purple, loud is
// yellow-white, so a hole, a hard top-end cut or a broadband click stands out.
const STOPS: [number, [number, number, number]][] = [
    [0, [0, 0, 4]],
    [0.25, [40, 11, 84]],
    [0.5, [137, 34, 106]],
    [0.7, [228, 89, 51]],
    [0.85, [249, 166, 10]],
    [1, [252, 255, 164]],
];

/** 256 RGB triples, index = the grid's byte. */
export function paletteLut(): Uint8ClampedArray {
    const lut = new Uint8ClampedArray(256 * 3);
    for (let v = 0; v < 256; v++) {
        const f = v / 255;
        let k = 1;
        while (k < STOPS.length - 1 && STOPS[k][0] < f) k++;
        const [f0, c0] = STOPS[k - 1];
        const [f1, c1] = STOPS[k];
        const u = f1 > f0 ? Math.min(1, Math.max(0, (f - f0) / (f1 - f0))) : 0;
        for (let ch = 0; ch < 3; ch++) lut[v * 3 + ch] = Math.round(c0[ch] + (c1[ch] - c0[ch]) * u);
    }
    return lut;
}

/** RGBA pixels of an image `cols` wide and `rows` tall: column i is the grid's column i, the top
 *  row the highest frequency. */
export function spectrogramRgba(grid: Uint8Array, cols: number, rows: number, lut: Uint8ClampedArray): Uint8ClampedArray {
    const px = new Uint8ClampedArray(Math.max(0, cols * rows * 4));
    if (grid.length < cols * rows) return px;
    for (let c = 0; c < cols; c++) {
        const base = c * rows;
        for (let r = 0; r < rows; r++) {
            const v = grid[base + r];
            const o = ((rows - 1 - r) * cols + c) * 4;
            px[o] = lut[v * 3];
            px[o + 1] = lut[v * 3 + 1];
            px[o + 2] = lut[v * 3 + 2];
            px[o + 3] = 255;
        }
    }
    return px;
}

/** Frequency labels for a view `height` px tall up to `maxHz`: the smallest of 1, 2, 5, 10 kHz
 *  steps whose labels are at least `minPx` apart; `y` is from the top. */
export function freqTicks(maxHz: number, height: number, minPx = 18): { hz: number; y: number; label: string }[] {
    if (!(maxHz > 0) || !(height > 0)) return [];
    const step = [1000, 2000, 5000, 10000].find(s => (s / maxHz) * height >= minPx) ?? 10000;
    const out: { hz: number; y: number; label: string }[] = [];
    for (let hz = step; hz < maxHz; hz += step) out.push({ hz, y: height - (hz / maxHz) * height, label: `${hz / 1000}k` });
    return out;
}

/** The column count to ask for a window `from..to` drawn at `pxPerS`: one column a pixel, within
 *  the core's 50..4000. */
export function spectrogramCols(from: number, to: number, pxPerS: number): number {
    if (!(to > from) || !(pxPerS > 0)) return 50;
    return Math.max(50, Math.min(4000, Math.round((to - from) * pxPerS)));
}

/** The clipped sample count (abs >= 0.999, the QA gate's level) as a note, with the seconds when
 *  there are many; '' when none. */
export function clippingNote(samples: number, sampleRate = 44100): string {
    if (!(samples > 0)) return '';
    const ms = (samples / sampleRate) * 1000;
    return ms >= 1000 ? `${samples} clipped samples (${(ms / 1000).toFixed(1)} s)` : `${samples} clipped samples`;
}

// -- the clipped places (the "N clipped samples" button) ----------------------------

/** The core's column rate (music/spectrogram.py `COL_RATE`): a column is 20 ms before pooling. */
export const SPECTROGRAM_COL_RATE = 50;

/** The clipped columns of one answer: `clip[i]` counts the clipped samples of column `i`. */
export type ClipColumns = Pick<SpectrogramWindow, 'clip' | 'cols' | 'from' | 'to'>;

/** Where column `i` of an answer starts, in seconds. The core pools `n` 20 ms columns into `cols`
 *  as `floor(i * n / cols)` (spectrogram.py `pool_columns`), so this is exact, not an estimate. */
export function columnStartS(w: ClipColumns, i: number): number {
    const n = Math.max(w.cols, Math.round((w.to - w.from) * SPECTROGRAM_COL_RATE));
    return w.from + Math.floor((i * n) / Math.max(1, w.cols)) / SPECTROGRAM_COL_RATE;
}

/** How many seconds one column of an answer covers: the precision of a jump to a clip. */
export function columnSeconds(w: ClipColumns): number {
    return w.cols > 0 ? (w.to - w.from) / w.cols : 0;
}

/** The start of every run of consecutive clipped columns: one place a run, so a clip held over
 *  several columns is one press, not one per 20 ms. */
export function clipPlaces(w: ClipColumns | null | undefined): number[] {
    const out: number[] = [];
    if (!w || !(w.cols > 0)) return out;
    const n = Math.min(w.cols, w.clip.length);
    for (let i = 0; i < n; i++) {
        if (w.clip[i] > 0 && (i === 0 || !(w.clip[i - 1] > 0))) out.push(columnStartS(w, i));
    }
    return out;
}

/** Whether an answer covers the whole track (the view was not zoomed when it was asked). */
export function coversWholeTrack(w: ClipColumns, total: number): boolean {
    return w.from <= 0.001 && (w.to >= total - 0.05 || !(total > 0));
}

/** The places of the zoomed window `fine` inside its seconds, and those of the whole-track grid
 *  `whole` outside them, in time order. A coarse column that holds a fine place is dropped (one
 *  clip is one place). */
export function clipPlaceList(fine: ClipColumns | null | undefined, whole: ClipColumns | null | undefined): number[] {
    const own = clipPlaces(fine);
    if (!whole) return own;
    const coarse = clipPlaces(whole);
    if (!fine) return coarse;
    const w = columnSeconds(whole);
    const kept = coarse.filter(t => {
        const end = t + w;
        if (t >= fine.from && end <= fine.to) return false; // the window knows these seconds better
        return !own.some(f => f >= t - 1e-6 && f < end);
    });
    return [...own, ...kept].sort((a, b) => a - b);
}

/** The first place strictly after `t` (by more than a millisecond, so a press at a place goes on
 *  to the next one), else the first place (wrap); null when there is none. */
export function nextClipPlace(places: readonly number[], t: number): number | null {
    if (!places.length) return null;
    const from = Number.isFinite(t) ? t : 0;
    for (const p of places) if (p > from + 0.001) return p;
    return places[0];
}

/** Where the search for the next place starts: the last jump's target while the playhead is still
 *  near it (a seek can land a few ms early, which would find the same place again). */
export function clipJumpFrom(position: number, lastJump: number | null, near = 0.25): number {
    if (lastJump != null && Number.isFinite(position) && Math.abs(position - lastJump) < near) return Math.max(position, lastJump);
    return position;
}
