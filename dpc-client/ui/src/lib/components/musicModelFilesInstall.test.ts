import { describe, it, expect } from 'vitest';
import dialogRaw from './ModelDownloadDialog.svelte?raw';
import panelRaw from '../panels/ModelDownloadPanel.svelte?raw';
import createRaw from './music/MusicCreate.svelte?raw';
import jobsRaw from '../services/musicJobs.ts?raw';
import coreRaw from '../coreService.ts?raw';

// No mount harness: the wiring is checked in the source (as musicCreatePanel.test.ts does); the
// rules are tested in utils/musicEngineInstall.test.ts and utils/downloadLicence.test.ts.
const lf = (s: string) => s.replace(/\r\n/g, '\n');
const dialog = lf(dialogRaw), panel = lf(panelRaw), create = lf(createRaw), jobs = lf(jobsRaw), core = lf(coreRaw);

describe('the consent dialog shows the licence before the person agrees', () => {
    it('a licence prop, null by default, and its line only when one is stated', () => {
        expect(dialog).toContain('export let licence: DownloadLicence | null = null;');
        expect(dialog).toContain('$: licenceLine = licenceText(licence);');
        expect(dialog).toMatch(/\{#if licenceLine\}\s*<p class="licence-line" data-download-licence><strong>Licence:<\/strong> \{licenceLine\}/);
        // the line sits in the body, above the footer with the Download button
        expect(dialog.indexOf('data-download-licence')).toBeLessThan(dialog.indexOf('class="btn-download"'));
        expect(dialog.match(/data-download-licence/g)?.length).toBe(1);
    });

    it('the panel passes the payload\'s licence and asks a music download again on each press', () => {
        expect(panel).toContain('licence={current?.licence ?? null}');
        expect(panel).toContain('if (!isStrataModel && !isMusicModels && !isExtra && seenModels.has(payload.model_name)) return;');
    });
});

describe('the Create panel\'s install line', () => {
    it('the button only for the missing-model-files case; a plain line, no button, for a missing program', () => {
        const block = create.slice(create.indexOf("{#if installOffer?.kind === 'model_files'}"),
                                   create.indexOf('<div class="form-row default-engine-row">'));
        const [files, program] = block.split("{:else if installOffer?.kind === 'program_missing'}");
        expect(files).toContain('onclick={installModelFiles}');
        expect(files).toContain('Install model files');
        expect(program).toContain('{programMissingText(engineChoice.label)}');
        expect(program).not.toContain('<button');
        expect(create).toContain('let installOffer = $derived(engineInstallOffer(engine, caps?.engines?.[selectedEngine]));');
    });

    it('the press sends install_music_model_files; a completed music download reads the engines again', () => {
        expect(core).toContain("callMusic(sendCommand, 'install_music_model_files', { engine })");
        expect(create).toContain('await installEngineModelFiles(selectedEngine)');
        expect(core).toMatch(/model_download_completed[\s\S]{0,400}isMusicModelDownload\(message\.payload\?\.model_name\)[\s\S]{0,200}noteMusicModelFilesInstalled\(\);/);
        expect(jobs).toMatch(/export function noteMusicModelFilesInstalled\(\): void \{\s*if \(get\(musicJobs\)\.status !== 'idle'\) void loadMusicJobs\(\);/);
    });
});
