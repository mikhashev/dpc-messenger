// The waveform peaks of the tracks the player shows, one request per library track id.
// The core decodes (ffmpeg) and caches them on disk by content hash (music/peaks.py); this
// keeps the answer in memory so the card and the A/B review do not ask twice. A failure is
// not kept: the next ask tries again.

import { getMusicTrackPeaks, getMusicTrackPeakWindow, getMusicTrackSpectrogram } from '$lib/coreService';
import { decodeBase64, type SpectrogramWindow } from '$lib/utils/musicSpectrogram';
import type { Peak } from '$lib/utils/musicWaveform';

export interface TrackPeaks {
    peaks: Peak[];
    duration: number;
}

const MAX_KEPT = 24;
const kept = new Map<string, Promise<TrackPeaks>>();

export class PeaksUnavailable extends Error {}

/** The peaks of a track; rejects with `PeaksUnavailable` and the reason to show. */
export function loadPeaks(trackId: string): Promise<TrackPeaks> {
    const hit = kept.get(trackId);
    if (hit) return hit;
    const pending = (async (): Promise<TrackPeaks> => {
        const a = await getMusicTrackPeaks(trackId);
        if (!a.ok) throw new PeaksUnavailable(a.unavailable ? 'the backend does not have it yet' : a.message);
        if (!a.data.peaks.length) throw new PeaksUnavailable('the track has no audio to draw');
        return { peaks: a.data.peaks, duration: a.data.duration_s };
    })();
    kept.set(trackId, pending);
    if (kept.size > MAX_KEPT) kept.delete(kept.keys().next().value as string);
    pending.catch(() => {
        if (kept.get(trackId) === pending) kept.delete(trackId);
    });
    return pending;
}

/** Peaks of `from..to` seconds at up to 5 ms a bucket (a zoomed view). Not kept: the view asks
 *  again only when it scrolls out of the window it holds. */
export interface PeakWindow {
    peaks: Peak[];
    from: number;
    to: number;
}

export async function loadPeakWindow(trackId: string, from: number, to: number, n: number): Promise<PeakWindow> {
    const a = await getMusicTrackPeakWindow(trackId, from, to, n);
    if (!a.ok) throw new PeaksUnavailable(a.unavailable ? 'the backend does not have it yet' : a.message);
    return { peaks: a.data.peaks, from: a.data.start_s, to: a.data.end_s };
}

/** The spectrogram of `from..to` seconds in at most `cols` columns (core music/spectrogram.py). */
export async function loadSpectrogram(trackId: string, from: number, to: number, cols: number): Promise<SpectrogramWindow> {
    const a = await getMusicTrackSpectrogram(trackId, from, to, cols);
    if (!a.ok) throw new PeaksUnavailable(a.unavailable ? 'the backend does not have it yet' : a.message);
    const d = a.data;
    return {
        grid: decodeBase64(d.grid), clip: decodeBase64(d.clip), cols: d.cols, rows: d.rows, from: d.start_s, to: d.end_s,
        maxHz: d.max_hz, dbFloor: d.db_floor, clippedSamples: d.clipped_samples, truncated: d.truncated,
    };
}
