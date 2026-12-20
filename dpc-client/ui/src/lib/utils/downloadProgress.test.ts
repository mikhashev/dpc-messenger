// The download flow after the mock-up of 2026-12-18 (Mike's call in team chat 751, with Anti's points in 750):
// every stage named, speed and time left, a package that lost a file named as such, where stock runs and why.
import { describe, it, expect } from 'vitest';
import dialogRaw from '../components/ModelDownloadDialog.svelte?raw';
import panelRaw from '../panels/ModelDownloadPanel.svelte?raw';
import createRaw from '../components/music/MusicCreate.svelte?raw';
import settingsRaw from '../components/music/MusicSettings.svelte?raw';
import {
    fileHeading, filesHeading, finishedDownloads, formatSize, formatTimeLeft, missingBytes, missingFilesText, nextRate,
    rateAfter, stateLine,
} from './downloadProgress';
import { audioCppPackageOffer, packageStatusText, runsOnText, type AudioCppPackage, type MusicCapabilities } from './musicCreate';
import type { ModelDownloadProgressEvent } from '$lib/types';

const lf = (s: string) => s.replace(/\r\n/g, '\n');
const dialog = lf(dialogRaw), panel = lf(panelRaw), create = lf(createRaw), settings = lf(settingsRaw);

const ev = (over: Partial<ModelDownloadProgressEvent>): ModelDownloadProgressEvent =>
    ({ model_name: 'm', bytes_done: 0, total_bytes: 4_530_000_000, progress_percent: 0, ...over });

describe('sizes and times', () => {
    it('reads like a person writes them', () => {
        expect(formatSize(959)).toBe('959 B');
        expect(formatSize(1378)).toBe('1.4 KB');
        expect(formatSize(2_561_218)).toBe('2.6 MB');
        expect(formatSize(265_218_656)).toBe('265 MB');
        expect(formatSize(4_264_195_616)).toBe('4.26 GB');
        expect(formatTimeLeft(30)).toBe('under a minute');
        expect(formatTimeLeft(420)).toBe('about 7 min');
        expect(formatTimeLeft(3900)).toBe('about 1 h 5 min');
    });

    it('a speed follows the events and starts over when the count goes back', () => {
        let r = nextRate(undefined, 0, 0);
        expect(r.rate).toBeNull();
        r = nextRate(r, 1000, 10_000_000);
        expect(r.rate).toBe(10_000_000);
        r = nextRate(r, 2000, 14_000_000);          // 4 MB/s now: smoothed, not jumped
        expect(r.rate).toBeGreaterThan(4_000_000);
        expect(r.rate).toBeLessThan(10_000_000);
        expect(nextRate(r, 2000, 20_000_000)).toBe(r);   // no time passed: kept
        expect(nextRate(r, 3000, 0).rate).toBeNull();    // a new download
    });

    it('a speed under 1 KB/s is whole bytes', () => {
        expect(formatSize(423.719)).toBe('424 B');
        expect(formatSize(0)).toBe('0 B');
    });
});

// Anti's points in team chat 759: the speed is measured only while bytes arrive.
describe('the speed and the stages', () => {
    it('a resumed .part counted in one step is not a speed of gigabytes a second', () => {
        let r = rateAfter(undefined, 0, ev({ stage: 'verifying', bytes_done: 0 }));
        r = rateAfter(r, 200, ev({ stage: 'verifying', bytes_done: 3_500_000_000 }));   // the .part's bytes at once
        r = rateAfter(r, 300, ev({ stage: 'connecting', bytes_done: 3_500_000_000 }));
        r = rateAfter(r, 900, ev({ stage: 'receiving', bytes_done: 3_500_000_000 }));
        expect(r.rate).toBeNull();
        r = rateAfter(r, 1900, ev({ stage: 'receiving', bytes_done: 3_508_000_000 }));
        expect(r.rate).toBe(8_000_000);
    });

    it('the wait for the first byte does not pull the first speed down', () => {
        let r = rateAfter(undefined, 0, ev({ stage: 'connecting', bytes_done: 0 }));
        r = rateAfter(r, 1000, ev({ stage: 'receiving', bytes_done: 0 }));
        r = rateAfter(r, 1500, ev({ stage: 'receiving', bytes_done: 0 }));       // headers in, no byte yet
        expect(r.rate).toBeNull();
        r = rateAfter(r, 2500, ev({ stage: 'receiving', bytes_done: 5_000_000 }));
        expect(r.rate).toBe(5_000_000);
    });

    it('a retry keeps the last speed and measures again from where it resumes', () => {
        let r = rateAfter(undefined, 0, ev({ stage: 'receiving', bytes_done: 0 }));
        r = rateAfter(r, 1000, ev({ stage: 'receiving', bytes_done: 6_000_000 }));
        r = rateAfter(r, 9000, ev({ stage: 'retrying', bytes_done: 6_000_000 }));
        expect(r.rate).toBe(6_000_000);
        r = rateAfter(r, 9500, ev({ stage: 'receiving', bytes_done: 6_000_000 }));
        r = rateAfter(r, 10_500, ev({ stage: 'receiving', bytes_done: 12_000_000 }));
        expect(r.rate).toBe(6_000_000);                    // the 8 s of the retry are not in it
    });

    it('a download that sends no stage is measured on every event, as before', () => {
        let r = rateAfter(undefined, 0, ev({ bytes_done: 0 }));
        r = rateAfter(r, 1000, ev({ bytes_done: 2_000_000 }));
        expect(r.rate).toBe(2_000_000);
    });

    it('the file heading needs the place as well as the count', () => {
        expect(fileHeading(ev({ file: 'a.gguf', file_count: 6 }))).toBe('a.gguf');
    });
});

describe('a notice whose end was lost on a reconnect', () => {
    it('goes when the status says the download no longer runs', () => {
        const status = { a: { state: 'cached' }, b: { state: 'downloading' }, c: { state: 'failed' } } as any;
        expect(finishedDownloads(['a', 'b', 'c'], status)).toEqual(['a', 'c']);
    });

    it('stays when the status does not list it (read before it started)', () => {
        expect(finishedDownloads(['d'], {})).toEqual([]);
        expect(finishedDownloads([], { a: { state: 'cached' } } as any)).toEqual([]);
    });
});

describe('the state line', () => {
    it('before any byte: connecting, with no length to show', () => {
        const line = stateLine(ev({ stage: 'connecting', host: 'huggingface.co', file: 'a', file_index: 1, file_count: 6 }));
        expect(line).toEqual({ text: 'file 1 of 6 · Connecting to huggingface.co…', tone: 'info', indeterminate: true });
        expect(stateLine(undefined)).toEqual({ text: 'Starting…', tone: 'info', indeterminate: true });
    });

    it('receiving: percent, file, speed and time left', () => {
        const line = stateLine(ev({ stage: 'receiving', bytes_done: 1_130_000_000, progress_percent: 24.9, file_index: 1, file_count: 6 }),
                               7_400_000);
        expect(line.text).toBe('24% · file 1 of 6 · 7.4 MB/s · about 8 min left');
        expect(line.indeterminate).toBe(false);
    });

    it('one file only, or a download that states no stage, reads as a percent', () => {
        expect(stateLine(ev({ stage: 'receiving', bytes_done: 10, progress_percent: 50, file_index: 1, file_count: 1 })).text).toBe('50%');
        expect(stateLine(ev({ bytes_done: 10, progress_percent: 50 })).text).toBe('50%');
        expect(stateLine(ev({ bytes_done: 2_000_000, total_bytes: null, progress_percent: null }))).toEqual(
            { text: '2.0 MB so far', tone: 'info', indeterminate: true });
    });

    it('a retry says so, in the warning colour, with the try', () => {
        const line = stateLine(ev({ stage: 'retrying', bytes_done: 5, progress_percent: 25, attempt: 2, max_attempts: 4 }));
        expect(line).toEqual({ text: '25% · connection lost — trying again (2 of 4)', tone: 'warn', indeterminate: false });
    });

    it('the next file connecting keeps the bar where it is', () => {
        const line = stateLine(ev({ stage: 'connecting', bytes_done: 100, progress_percent: 94, host: 'h', file_index: 3, file_count: 6 }));
        expect(line).toEqual({ text: '94% · file 3 of 6 · Connecting to h…', tone: 'info', indeterminate: false });
    });

    it('a part from before is checked first', () => {
        expect(stateLine(ev({ stage: 'verifying' })).text).toBe('0% · checking what arrived before');
    });

    it('the dialog heading names the file and its place', () => {
        expect(fileHeading(ev({ file: 'yue2-3b-q8_0.gguf', file_index: 1, file_count: 6 }))).toBe('File 1 of 6 · yue2-3b-q8_0.gguf');
        expect(fileHeading(ev({ file: 'a', file_index: 1, file_count: 1 }))).toBe('a');
        expect(fileHeading(ev({}))).toBe('');
    });
});

describe('a package that lost a file', () => {
    const one = [{ name: 'sidecars/yue2-vae-config.json', size_bytes: 1378 }];
    const three = [...one, { name: 'b.json', size_bytes: 1 }, { name: 'c.json', size_bytes: 1 }];

    it('is named by the files it lacks, not as never downloaded', () => {
        expect(missingFilesText(one, 6)).toBe('1 of 6 files missing: yue2-vae-config.json');
        expect(missingFilesText(three, 6)).toBe('3 of 6 files missing: yue2-vae-config.json, b.json and 1 more');
        expect(missingFilesText(one, 1)).toBe('');            // all of it missing: not downloaded
        expect(missingFilesText([], 6)).toBe('');
        expect(missingFilesText(undefined, undefined)).toBe('');
        expect(missingBytes(one)).toBe(1378);
    });

    it('the dialog folds the files under their source', () => {
        expect(filesHeading(three, 'audio-cpp/Yue2-3B-GGUF')).toBe('3 files from audio-cpp/Yue2-3B-GGUF');
        expect(filesHeading(one, '')).toBe('1 file');
        expect(filesHeading([], 'x')).toBe('');
    });

    const pkg = (over: Partial<AudioCppPackage>): AudioCppPackage => ({
        family: 'yue2', backbone: 'stock', name: 'YuE2 3B', setting: 'audiocpp_yue2_precision', precision: 'q8_0',
        present: false, download_name: 'audiocpp-yue2-stock-models', install_key: 'yue2-stock',
        precisions: [{ precision: 'q8_0', label: 'Q8_0', size_bytes: 4_530_000_000, vram_mib: null, vram_note: 'unmeasured', present: false }],
        ...over,
    });

    it('the settings row says so and Download offers only what is missing', () => {
        expect(packageStatusText(pkg({ missing_files: one, file_count: 6 }))).toEqual(
            { text: '1 of 6 files missing: yue2-vae-config.json', kind: 'partial' });
        expect(packageStatusText(pkg({ present: true }))).toEqual({ text: 'Downloaded', kind: 'ok' });
        expect(packageStatusText(pkg({}))).toEqual({ text: 'Not downloaded', kind: 'none' });
        expect(audioCppPackageOffer(pkg({ missing_files: one, file_count: 6 }), true)).toMatchObject({ sizeBytes: 1378 });
        // An older backend lists no files: the chosen precision's size.
        expect(audioCppPackageOffer(pkg({}), true)).toMatchObject({ sizeBytes: 4_530_000_000 });
    });
});

describe('where stock runs', () => {
    const caps = (audiocpp?: { present: boolean }) =>
        ({ engines: { yue2: { backbones: { stock: { present: true, ...(audiocpp ? { audiocpp } : {}) } } } } }) as unknown as MusicCapabilities;
    const partial = { missing_files: [{ name: 'x', size_bytes: 1 }], file_count: 6 } as AudioCppPackage;

    it('says the engine and, when not audio.cpp, why', () => {
        expect(runsOnText(caps({ present: true }), 'stock', '', null)).toBe('Runs on audio.cpp.');
        expect(runsOnText(caps({ present: true }), 'stock', 'reader-a', null))
            .toBe('Runs on yue2.cpp: a voice is chosen, and voices work only there for now.');
        expect(runsOnText(caps({ present: false }), 'stock', '', null, partial))
            .toBe("Runs on yue2.cpp: audio.cpp's YuE2 3B package is missing 1 file.");
        expect(runsOnText(caps({ present: false }), 'stock', '', null, null))
            .toBe("Runs on yue2.cpp: audio.cpp's YuE2 3B package is not downloaded.");
        expect(runsOnText(caps(), 'stock', '', null)).toBe('Runs on yue2.cpp.');          // no audio.cpp here
        expect(runsOnText(caps({ present: true }), 'rs-ftw-4.6b-v2', '', null)).toBe('Runs on audio.cpp.');
        expect(runsOnText(caps({ present: true }), 'rs-tw', '', null)).toBe('Runs on yue2.cpp.');
        expect(runsOnText(caps({ present: true }), 'stock', '', 'dpc-node-x')).toBe('');   // a peer runs it
    });

    it('the Create panel shows it under the backbone', () => {
        expect(create).toContain('{#if runsOn}<p class="muted tiny" data-runs-on>{runsOn}</p>{/if}');
    });
});

describe('the dialog and the notice', () => {
    // Seen live 2026-12-19: an exact 1378-byte file read «~1.4 KB», and «(cc-by-nc-4.0)— licence text».
    it('a size is "about" only when the download says it is not exact', () => {
        expect(dialog).toContain("$: exact = sizeSource == null || sizeSource === 'package';");
        expect(dialog).toContain("$: about = (n: number) => `${exact ? '' : '~'}${formatSize(n)}`;");
        expect(dialog).toContain("`${about(sizeBytes)}${sizeSource === 'hf_api' ? ' (approximate, from Hugging Face)' : ''}`");
        expect(dialog).toContain('`downloads ${upTo}${about(sizeBytes)}`');
    });

    it('free space is written as the sizes beside it are (Zcode, team chat 776)', () => {
        expect(dialog).toContain("`${formatSize(freeBytes)} free on ${volume}`");
        expect(dialog).not.toMatch(/GB free on/);
        expect(formatSize(500_000_000)).toBe('500 MB');
        expect(formatSize(134_420_000_000)).toBe('134.42 GB');
    });

    it('the licence link keeps its space after the licence text', () => {
        expect(dialog).toContain('{licenceLine}{#if licenceLink}&nbsp;— <a href={licenceLink}');
    });

    it('while it downloads, Hide in words; Esc and a click outside hide it too', () => {
        expect(dialog).toMatch(/\{#if downloading\}\s*(?:\{#if cancellable\}[^]*?\{\/if\}\s*)?<button class="btn-download" on:click=\{handleClose\}>Hide<\/button>/);
        expect(dialog).toContain("if (open && event.key === 'Escape') handleClose();");
        expect(dialog).toContain('if (event.target === event.currentTarget) handleClose();');
        expect(dialog).toContain('on:click={onOverlayClick}');
        // Not now and Don't remind me are gone while it runs, not greyed out.
        expect(dialog).not.toContain('disabled={downloading}');
    });

    it('the notice names the state and opens the dialog again on Show', () => {
        expect(panel).toContain('{@const line = stateLine(p, rateMap[name]?.rate ?? null)}');
        expect(panel).toContain('<span class="notice-state">{line.text}</span>');
        expect(panel).toContain('onclick={() => showDownload(name)}>Show</button>');
        expect(panel).toContain('rateMap = { ...rateMap, [payload.model_name]: rateAfter(rateMap[payload.model_name], Date.now(), payload) };');
    });

    it('a package that lost a file asks for just that', () => {
        expect(panel).toContain('{@const partly = missingFilesText(entry.missing_files, entry.file_count)}');
        expect(panel).toContain("{partly ? `Download ${formatSize(missingBytes(entry.missing_files))}` : 'Download…'}");
    });

    it('settings: a precision chosen and not yet stored offers no Download (Anti, team chat 750); the save is automatic', () => {
        expect(settings).toContain('{@const dl = downloadOf(audioCppDownloadKeys(pkg.family, !!pkg.setting))}');
        // No "Save to use" prompt any more: nothing to press, so the row says "Saving…" while the save runs, and no Download shows.
        expect(settings).not.toContain('Save to use');
        expect(settings).toMatch(/\{#if dl === 'busy'\}[\s\S]{0,300}Saving…[\s\S]{0,80}\{:else if dl === 'ready' && offer\?\.kind === 'download'\}/);
        expect(settings).toContain('<td rowspan={pkg.family === \'yue2\' ? yue2Rows : 1}>');
    });
});
