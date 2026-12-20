import { describe, it, expect } from 'vitest';
import createRaw from './music/MusicSettings.svelte?raw';
import {
    audioCppPackageOffer, packageStatusText, precisionShown, type AudioCppPackage,
} from '../utils/musicCreate';

// A package with one precision has no `[music]` key (core `AudioCppServer.packages`: `setting` null): its row shows the
// word without a choice, and Download offers the package at that precision. SheetSage2 is the first.
const lf = (s: string) => s.replace(/\r\n/g, '\n');
const create = lf(createRaw);

const SIZE = 2708224256;
const sheet = (over: Partial<AudioCppPackage> = {}): AudioCppPackage => ({
    family: 'sheetsage2', backbone: null, name: 'SheetSage2', setting: null, precision: 'orig', present: false,
    download_name: 'audiocpp-sheetsage2-models', install_key: 'sheetsage2',
    precisions: [{ precision: 'orig', label: 'ORIG', size_bytes: SIZE, vram_mib: null, vram_note: 'unmeasured', present: false }],
    missing_files: [{ name: 'sheetsage2-orig.gguf', size_bytes: SIZE }], file_count: 1, ...over,
});

describe('a package with one precision in the engine settings table', () => {
    it('shows the precision as a word, with no select and no setting bound', () => {
        const block = create.slice(create.indexOf('{#each acPackages as pkg, i (pkg.install_key)}'), create.indexOf('id="ms-vs-python"'));
        // the branch ends where the next one begins: ACE Music's own select (MusicSettings no longer has a catch-all select)
        const start = block.indexOf('{:else if !pkg.setting}');
        const one = block.slice(start, block.indexOf('{:else', start + 1));
        expect(one).toContain('data-audiocpp-one-precision');
        expect(one).toContain('pkg.precision.toUpperCase()');
        expect(one).not.toContain('<select');
        expect(one).not.toContain('bind:value');
    });

    it('draws no draft for it, so "Save to use" never shows', () => {
        const at = create.indexOf('function draftPrecision');
        const fn = create.slice(at, at + 800);
        expect(fn).toContain("if (!pkg.setting) return '';");
        // it comes before the ACE Music fall-through, which would read another package's setting
        expect(fn.indexOf("if (!pkg.setting)")).toBeLessThan(fn.indexOf('audiocpp_ace_music_precision'));
    });

    it('keeps the YuE2 rows spanning one shared choice cell', () => {
        expect(create).toContain("{#if pkg.family !== 'yue2' || i === firstYue2}");
        expect(create).toContain("rowspan={pkg.family === 'yue2' ? yue2Rows : 1}");
        expect(create).toContain('bind:value={settingsDraft.audiocpp_yue2_precision}');
    });
});

describe('the Size, Download and status of such a package', () => {
    it('shows its size from the one precision and offers Download through the install key', () => {
        const pkg = sheet();
        expect(precisionShown(pkg, '')?.size_bytes).toBe(SIZE);
        expect(audioCppPackageOffer(pkg, true)).toEqual({
            kind: 'download', installKey: 'sheetsage2', label: 'SheetSage2 ORIG', sizeBytes: SIZE });
        expect(packageStatusText(pkg)).toEqual({ text: 'Not downloaded', kind: 'none' });
    });

    it('offers nothing once it is here, and says the server is missing before offering a download', () => {
        expect(audioCppPackageOffer(sheet({ present: true, missing_files: [] }), true)).toBeNull();
        expect(packageStatusText(sheet({ present: true, missing_files: [] })).kind).toBe('ok');
        expect(audioCppPackageOffer(sheet(), false)).toEqual({ kind: 'server_missing' });
    });
});

describe('the package table rows', () => {
    it('every row has one height, select or not (Mike, 2026-12-19)', async () => {
        const raw = (await import('./music/MusicSettings.svelte?raw')).default.replace(/\r\n/g, '\n');
        expect(raw).toMatch(/\.ac-packages td \{[^}]*height: 42px;/);
    });
});
