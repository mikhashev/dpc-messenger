import { describe, it, expect } from 'vitest';
import dialogRaw from './ModelDownloadDialog.svelte?raw';
import panelRaw from '../panels/ModelDownloadPanel.svelte?raw';
import createRaw from './music/MusicCreate.svelte?raw';
import settingsRaw from './music/MusicSettings.svelte?raw';
import jobsRaw from '../services/musicJobs.ts?raw';
import coreRaw from '../coreService.ts?raw';

// No mount harness: the wiring is checked in the source (as musicCreatePanel.test.ts does); the
// rules are tested in utils/musicEngineInstall.test.ts and utils/downloadLicence.test.ts.
const lf = (s: string) => s.replace(/\r\n/g, '\n');
const dialog = lf(dialogRaw), panel = lf(panelRaw), create = lf(createRaw), settings = lf(settingsRaw), jobs = lf(jobsRaw), core = lf(coreRaw);

describe('the consent dialog shows the licence before the person agrees', () => {
    it('a licence prop, null by default, and its line only when one is stated', () => {
        expect(dialog).toContain('export let licence: DownloadLicence | null = null;');
        expect(dialog).toContain('$: licenceLine = licenceText(licence);');
        expect(dialog).toMatch(/\{#if licenceLine\}\s*<dt>Licence<\/dt><dd class="licence-line" data-download-licence>\{licenceLine\}/);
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
        expect(program).toContain("{engineProgramMissingText(engineLabel, caps)}");
        expect(program).not.toContain('<button');
        expect(create).toContain('let installOffer = $derived(engineInstallOffer(engine, caps?.engines?.[selectedEngine]));');
    });

    it('the press sends install_music_model_files; a completed music download reads the engines again', () => {
        expect(core).toContain("callMusic(sendCommand, 'install_music_model_files', { engine })");
        expect(create).toContain('await installEngineModelFiles(installKey)');
        expect(core).toMatch(/model_download_completed[\s\S]{0,400}isMusicModelDownload\(message\.payload\?\.model_name\)[\s\S]{0,200}noteMusicModelFilesInstalled\(\);/);
        expect(jobs).toMatch(/export function noteMusicModelFilesInstalled\(\): void \{\s*if \(get\(musicJobs\)\.status !== 'idle'\) void loadMusicJobs\(\);/);
    });
});

describe('the music settings\' audio.cpp packages', () => {
    it('one precision choice and one Download per package, beside the audio.cpp fields, through the same dialog', () => {
        const fields = settings.indexOf('id="ms-ac-models"');
        // Keyed by the install key: the two YuE2 packages share their family.
        const block = settings.slice(settings.indexOf('{#each acPackages as pkg, i (pkg.install_key)}'), settings.indexOf('id="ms-vs-python"'));
        expect(settings.indexOf('{#each acPackages as pkg, i (pkg.install_key)}')).toBeGreaterThan(fields);
        expect(block).toContain('bind:value={settingsDraft.audiocpp_mel_band_roformer_precision}');
        expect(block).toContain('bind:value={settingsDraft.audiocpp_ace_music_precision}');
        expect(block).toContain('bind:value={settingsDraft.audiocpp_yue2_precision}');
        expect(block).toContain('{precisionChoiceText(p)}');
        // The YuE2 choice spans rows of different sizes: its options carry the precision only, the Size column the size.
        const yue2Select = block.slice(block.indexOf('aria-label="YuE2 precision"'), block.indexOf('one choice for all YuE2'));
        expect(yue2Select).toContain('{p.label}');
        expect(yue2Select).not.toContain('precisionChoiceText');
        expect(block).toContain('precisionShown(pkg, draft)');
        expect(block).toMatch(/\{:else if dl === 'ready' && offer\?\.kind === 'download'\}[\s\S]*onclick=\{\(\) => downloadAudioCppPackage\(offer\.installKey, audioCppDownloadKeys\(pkg\.family, !!pkg\.setting\)\)\}/);
        // The button says what it fetches: the missing files' size, not the package's (team chat 751).
        expect(block).toContain("`Download ${offer.sizeBytes != null ? formatSize(offer.sizeBytes) : ''}`");
        // the press is the same command as Install model files: the core raises the consent dialog
        expect(settings).toMatch(/async function downloadAudioCppPackage\(installKey: string, keys: readonly string\[\]\) \{[\s\S]{0,300}await installEngineModelFiles\(installKey\)/);
        expect(block).not.toContain('ModelDownloadDialog');
    });

    it('the server has its own Download before the packages, through the same command, and a reason when it has none', () => {
        const block = settings.slice(settings.indexOf("{#if acServer?.kind === 'download'}"), settings.indexOf('{#if acPackages.length}'));
        expect(settings.indexOf("{#if acServer?.kind === 'download'}")).toBeGreaterThan(settings.indexOf('id="ms-ac-models"'));
        expect(block).toContain("onclick={() => downloadAudioCppPackage('audiocpp', AUDIOCPP_SERVER_DOWNLOAD_KEYS)}");
        expect(block).toContain('{AUDIOCPP_SERVER_MISSING_TEXT}');
        expect(block).toMatch(/\{:else if acServer\}[\s\S]*\{acServer\.reason\}/);
    });

    it('a save reads the engines again, so the package line follows a precision chosen anew', () => {
        // the autosave sends through saveMusicSettingsForm; its saved handler reads the engines again
        expect(settings).toMatch(/save: saveMusicSettingsForm,[\s\S]{0,400}onSaved: \(keys, sent, said\) => \{[\s\S]{0,1100}void loadMusicJobs\(\);/);
    });
});

describe('the audio.cpp precision cell of a family the form does not know (review 1031, P2)', () => {
    it('binds ACE Music\'s setting only for the ace_music family, and shows the chosen word for any other', () => {
        expect(settings).toContain("{:else if pkg.family === 'ace_music'}");
        expect(settings).toContain('data-audiocpp-unknown-family');
        // the neighbours keep their own branches
        expect(settings).toContain("{:else if pkg.family === 'ace_step'}");
        // the draft reads it the same way: no other family falls through to ACE Music's key
        expect(settings).toContain("if (pkg.family === 'ace_music') return settingsDraft.audiocpp_ace_music_precision ?? '';");
        expect(settings).toContain("return '';   // a family this form does not know");
    });
});
