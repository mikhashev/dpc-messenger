// What a download is doing, in words, for the consent dialog and the notice under the player (the mock-up of
// 2026-12-18, Mike's call in team chat 751 with Anti's points in 750). The backend sends the stage, the host,
// the try and the file beside the counts (model_download_progress); a download that sends none of them still
// reads as a percent. Speed and time left are worked out here from successive events.

import type { ModelDownloadProgressEvent, ModelDownloadStatusEntry } from '$lib/types';

export interface MissingFile {
    name: string;
    size_bytes: number;
}

export function formatSize(bytes: number): string {
    if (bytes < 1000) return `${Math.round(bytes)} B`;
    if (bytes < 1e6) return `${(bytes / 1e3).toFixed(1)} KB`;
    if (bytes < 1e9) return `${(bytes / 1e6).toFixed(bytes < 1e8 ? 1 : 0)} MB`;
    return `${(bytes / 1e9).toFixed(2)} GB`;
}

export function formatTimeLeft(seconds: number): string {
    if (seconds < 60) return 'under a minute';
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `about ${minutes} min`;
    const hours = Math.floor(minutes / 60);
    return `about ${hours} h ${minutes % 60} min`;
}

// A speed that follows the last few seconds and does not jump with every event.
export interface RateSample {
    at: number;       // ms
    bytes: number;
    rate: number | null;   // bytes per second
    // Set while the download is not receiving: the next point starts a measurement and is not compared with this.
    anchor?: boolean;
}

const RATE_WEIGHT = 0.3;

export function nextRate(prev: RateSample | undefined, at: number, bytes: number): RateSample {
    if (!prev || bytes < prev.bytes) return { at, bytes, rate: null };
    // Nothing arrived since the first point: no speed yet, the wait for the first byte is not one.
    if (prev.rate == null && bytes === prev.bytes) return { at, bytes, rate: null };
    const seconds = (at - prev.at) / 1000;
    if (seconds <= 0) return prev;
    const now = (bytes - prev.bytes) / seconds;
    return { at, bytes, rate: prev.rate == null ? now : prev.rate + RATE_WEIGHT * (now - prev.rate) };
}

// The speed from a progress event: measured only while bytes arrive. Connecting, a retry or checking a .part
// moves the starting point and keeps the last speed, so the bytes of a resumed .part, counted in one step, are
// not read as gigabytes a second and the wait before the first byte does not pull the speed down (Anti, team
// chat 759). A download that sends no stage is measured on every event.
export function rateAfter(prev: RateSample | undefined, at: number, p: ModelDownloadProgressEvent): RateSample {
    const receiving = !p.stage || p.stage === 'receiving';
    if (!receiving) return { at, bytes: p.bytes_done, rate: prev?.rate ?? null, anchor: true };
    if (prev?.anchor) return { at, bytes: p.bytes_done, rate: prev.rate };
    return nextRate(prev, at, p.bytes_done);
}

export interface StateLine {
    text: string;
    tone: 'info' | 'warn';
    // The bar has no length to show yet (nothing arrived, or no total).
    indeterminate: boolean;
}

function fileText(p: ModelDownloadProgressEvent): string {
    return p.file_index && p.file_count && p.file_count > 1 ? `file ${p.file_index} of ${p.file_count}` : '';
}

const join = (parts: (string | null | false | undefined)[]) => parts.filter(Boolean).join(' · ');

export function stateLine(p: ModelDownloadProgressEvent | null | undefined, rate: number | null = null): StateLine {
    if (!p) return { text: 'Starting…', tone: 'info', indeterminate: true };
    const pct = p.progress_percent != null ? `${Math.floor(p.progress_percent)}%` : null;
    const host = p.host || 'the server';
    const started = (p.bytes_done ?? 0) > 0;
    switch (p.stage) {
        case 'connecting':
            return { text: join([started && pct, fileText(p), `Connecting to ${host}…`]), tone: 'info',
                     indeterminate: !started };
        case 'retrying':
            return { text: join([pct, fileText(p),
                                 `connection lost — trying again (${p.attempt ?? '?'} of ${p.max_attempts ?? '?'})`]),
                     tone: 'warn', indeterminate: !started };
        case 'verifying':
            return { text: join([pct, fileText(p), 'checking what arrived before']), tone: 'info',
                     indeterminate: !started };
        case 'unpacking':
            return { text: 'Downloaded · unpacking and installing…', tone: 'info', indeterminate: true };
        default: {
            const left = rate && p.total_bytes ? (p.total_bytes - p.bytes_done) / rate : null;
            return { text: join([pct ?? `${formatSize(p.bytes_done)} so far`, fileText(p),
                                 rate ? `${formatSize(rate)}/s` : null,
                                 left != null && left > 0 ? `${formatTimeLeft(left)} left` : null]),
                     tone: 'info', indeterminate: p.progress_percent == null };
        }
    }
}

// The dialog's progress heading: which file, out of how many.
export function fileHeading(p: ModelDownloadProgressEvent | null | undefined): string {
    if (!p?.file) return '';
    const place = p.file_index && p.file_count && p.file_count > 1 ? `File ${p.file_index} of ${p.file_count} · ` : '';
    return `${place}${p.file}`;
}

export function missingBytes(missing: MissingFile[] | null | undefined): number {
    return (missing ?? []).reduce((sum, f) => sum + f.size_bytes, 0);
}

// «1 of 6 files missing: yue2-vae-config.json», naming at most two; '' when nothing or everything is missing.
export function missingFilesText(missing: MissingFile[] | null | undefined, fileCount: number | null | undefined): string {
    const n = missing?.length ?? 0;
    if (!n || !fileCount || n >= fileCount) return '';
    const base = (name: string) => name.split('/').pop() ?? name;
    const named = missing!.slice(0, 2).map(f => base(f.name)).join(', ');
    const more = n > 2 ? ` and ${n - 2} more` : '';
    return `${n} of ${fileCount} files missing: ${named}${more}`;
}

// The dialog's folded file list heading: «6 files from audio-cpp/Yue2-3B-GGUF».
export function filesHeading(missing: MissingFile[] | null | undefined, source: string | null | undefined): string {
    const n = missing?.length ?? 0;
    if (!n) return '';
    return `${n} ${n === 1 ? 'file' : 'files'}${source ? ` from ${source}` : ''}`;
}

// The downloads a notice still shows that the backend's status says no longer run: their completed or failed
// event was lost on a reconnect, and the notice would stay until a reload (Anti, team chat 759). A name the
// status does not list is kept: the status may have been read before that download started.
export function finishedDownloads(running: string[], status: Record<string, ModelDownloadStatusEntry>): string[] {
    return running.filter((name) => status[name] != null && status[name].state !== 'downloading');
}
