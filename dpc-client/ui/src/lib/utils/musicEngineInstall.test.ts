import { describe, it, expect } from 'vitest';
import {
    AUDIOCPP_SERVER_MISSING_TEXT, audioCppPackageOffer, engineInstallOffer, precisionOptionText, programMissingText,
    type AudioCppPackage, type EngineInfo, type MusicEngine,
} from './musicCreate';
import { MUSIC_MODEL_DOWNLOADS, isMusicModelDownload } from './musicModelDownload';

const notInstalled: MusicEngine = { state: 'not_installed', reason: 'model file(s) missing' };

function info(binary: boolean, files: boolean, name = 'yue2-models'): EngineInfo {
    return { state: 'not_installed', reason: '', install: { binary_present: binary, model_files_present: files, download_name: name } };
}

describe('what the engine card offers for a not-installed engine', () => {
    it('the program here and the model files missing: the model files download', () => {
        expect(engineInstallOffer(notInstalled, info(true, false))).toEqual({ kind: 'model_files', downloadName: 'yue2-models' });
        expect(engineInstallOffer(notInstalled, info(true, false, 'acestep-models')))
            .toEqual({ kind: 'model_files', downloadName: 'acestep-models' });
    });

    it('the program missing: a plain line and no download, whether or not the model files are here', () => {
        expect(engineInstallOffer(notInstalled, info(false, false))).toEqual({ kind: 'program_missing' });
        expect(engineInstallOffer(notInstalled, info(false, true))).toEqual({ kind: 'program_missing' });
    });

    it('nothing for an engine that is installed, or not installed for another reason, or with no report yet', () => {
        expect(engineInstallOffer({ state: 'stopped', reason: '' }, info(true, false))).toBeNull();
        expect(engineInstallOffer({ state: 'running', reason: '' }, info(false, false))).toBeNull();
        expect(engineInstallOffer(notInstalled, info(true, true))).toBeNull();
        expect(engineInstallOffer(notInstalled, { state: 'not_installed', reason: '' })).toBeNull();
        expect(engineInstallOffer(notInstalled, null)).toBeNull();
        expect(engineInstallOffer(null, info(true, false))).toBeNull();
    });

    it('the program line names the engine and offers no download', () => {
        const text = programMissingText('YuE2 (yue2.cpp)');
        expect(text).toContain('The YuE2 (yue2.cpp) program itself is not installed yet');
        expect(text).not.toMatch(/install model files|click|press/i);
        expect(text).toContain('the engine line above says what is missing');
    });

    it('ACE Music names the audio.cpp server, the program it runs on, not a program of its own', () => {
        const text = programMissingText('ACE Music V1 Flash (audio.cpp)', 'audio.cpp server');
        expect(text).toContain('The audio.cpp server itself is not installed yet');
        expect(text).not.toContain('ACE Music V1 Flash (audio.cpp) program');
        expect(programMissingText('YuE2 (yue2.cpp)', undefined)).toContain('The YuE2 (yue2.cpp) program itself');
    });
});

describe('the music model downloads the consent panel asks again on each press', () => {
    it('the engines and audio.cpp\'s two packages, and nothing else', () => {
        expect([...MUSIC_MODEL_DOWNLOADS]).toEqual(['yue2-models', 'acestep-models', 'vocal-separator-models',
                                                    'audiocpp-mel-band-roformer-models', 'audiocpp-ace-music-models',
                                                    'audiocpp-yue2-rs-ftw-4.6b-v2-models',
                                                    'audiocpp-yue2-rs-ftw-4.6b-models',
                                                    'audiocpp-yue2-stock-models']);
        expect(isMusicModelDownload('audiocpp-ace-music-models')).toBe(true);
        expect(isMusicModelDownload('audiocpp-mel-band-roformer-models')).toBe(true);
        expect(isMusicModelDownload('audiocpp')).toBe(false);
        expect(isMusicModelDownload('yue2-models')).toBe(true);
        expect(isMusicModelDownload('acestep-models')).toBe(true);
        expect(isMusicModelDownload('vocal-separator-models')).toBe(true);
        expect(isMusicModelDownload('strata-model')).toBe(false);
        expect(isMusicModelDownload('yue2')).toBe(false);
        expect(isMusicModelDownload(null)).toBe(false);
    });
});

function aceMusic(chosen: string, presentOnes: string[] = []): AudioCppPackage {
    const precisions = [
        { precision: 'q4_0', label: 'Q4_0', size_bytes: 4889680864, vram_mib: null, vram_note: 'unmeasured' },
        { precision: 'q8_0', label: 'Q8_0', size_bytes: 6772988896, vram_mib: 9523, vram_note: 'for 60 s' },
        { precision: 'f16', label: 'F16', size_bytes: 10301631456, vram_mib: null, vram_note: 'unmeasured' },
    ].map(p => ({ ...p, present: presentOnes.includes(p.precision) }));
    return { family: 'ace_music', name: 'ACE Music V1 Flash', setting: 'audiocpp_ace_music_precision',
             precision: chosen, present: presentOnes.includes(chosen), download_name: 'audiocpp-ace-music-models',
             install_key: 'acemusic', precisions };
}

describe('an audio.cpp package in the engine settings', () => {
    it('the chosen precision missing and the server here: its Download, named with the precision', () => {
        expect(audioCppPackageOffer(aceMusic('q8_0'), true))
            .toEqual({ kind: 'download', installKey: 'acemusic', label: 'ACE Music V1 Flash Q8_0', sizeBytes: 6772988896 });
        // another precision chosen: that one is offered, even with Q8_0 on disk
        expect(audioCppPackageOffer(aceMusic('f16', ['q8_0']), true))
            .toEqual({ kind: 'download', installKey: 'acemusic', label: 'ACE Music V1 Flash F16', sizeBytes: 10301631456 });
    });

    it('the chosen precision here: nothing to offer', () => {
        expect(audioCppPackageOffer(aceMusic('q8_0', ['q8_0']), true)).toBeNull();
        expect(audioCppPackageOffer(aceMusic('q8_0', ['q8_0']), false)).toBeNull();
        expect(audioCppPackageOffer(null, true)).toBeNull();
    });

    it('the server missing: no Download, and the line says DPC does not download the server yet', () => {
        expect(audioCppPackageOffer(aceMusic('q8_0'), false)).toEqual({ kind: 'server_missing' });
        expect(audioCppPackageOffer(aceMusic('q8_0'), undefined)).toEqual({ kind: 'server_missing' });
        expect(AUDIOCPP_SERVER_MISSING_TEXT).toContain('DPC does not download the server yet');
        expect(AUDIOCPP_SERVER_MISSING_TEXT).not.toMatch(/[A-Z]:[\\/]|~\//);
    });

    it('each precision with its size and VRAM, "unmeasured" rather than a guess', () => {
        const [q4, q8, f16] = aceMusic('q8_0', ['q8_0']).precisions;
        expect(precisionOptionText(q8)).toBe('Q8_0 — 6.77 GB, peak VRAM 9.30 GiB, downloaded');
        expect(precisionOptionText(q4)).toBe('Q4_0 — 4.89 GB, VRAM unmeasured');
        expect(precisionOptionText(f16)).toBe('F16 — 10.30 GB, VRAM unmeasured');
    });
});
