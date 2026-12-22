import { describe, it, expect } from 'vitest';
import {
    AUDIOCPP_SERVER_MISSING_TEXT, audioCppPackageOffer, audioCppServerOffer, engineInstallOffer, engineProgramMissingText,
    programMissingText,
    type AudioCppPackage, type EngineInfo, type MusicCapabilities, type MusicEngine,
} from './musicCreate';
import { MUSIC_MODEL_DOWNLOADS, isMusicModelDownload } from './musicModelDownload';

const notInstalled: MusicEngine = { state: 'not_installed', reason: 'model file(s) missing' };

function info(binary: boolean, files: boolean, name = 'yue2-models'): EngineInfo {
    return { state: 'not_installed', reason: '', install: { binary_present: binary, model_files_present: files, download_name: name } };
}

function server(install: { binary_present: boolean; download_name: string | null; size_bytes?: number }, reason = ''): MusicCapabilities {
    return { audiocpp: { state: install.binary_present ? 'stopped' : 'not_installed', reason, install: { model_files_present: true, ...install } } };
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

    it('Create says what is missing: the audio.cpp server and where its Download is, else the package, else the reason', () => {
        const label = 'ACE Music V1 Flash (audio.cpp)';
        const missing = engineProgramMissingText(label, server({ binary_present: false, download_name: 'audio.cpp', size_bytes: 864044794 }));
        expect(missing).toContain('the audio.cpp server is not installed');
        expect(missing).toContain('Engine settings…');
        // the neighbours: the server here and a package missing; a machine with no build; a core with no audio.cpp entry
        expect(engineProgramMissingText('YuE2 (yue2.cpp)', server({ binary_present: true, download_name: null })))
            .toContain('its model package for this engine is not');
        expect(engineProgramMissingText(label, server({ binary_present: false, download_name: null }, 'no build for this machine')))
            .toContain('no build for this machine');
        expect(engineProgramMissingText('YuE2 (yue2.cpp)', {})).toBe(programMissingText('YuE2 (yue2.cpp)'));
        expect(engineProgramMissingText('YuE2 (yue2.cpp)', null)).toBe(programMissingText('YuE2 (yue2.cpp)'));
    });
});

describe('the music model downloads the consent panel asks again on each press', () => {
    it('the engines and audio.cpp\'s packages, and nothing else', () => {
        expect([...MUSIC_MODEL_DOWNLOADS]).toEqual(['yue2-models', 'acestep-models', 'vocal-separator-models',
                                                    'audio.cpp',
                                                    'audiocpp-mel-band-roformer-models', 'audiocpp-ace-music-models',
                                                    'audiocpp-yue2-rs-ftw-4.6b-v2-models',
                                                    'audiocpp-yue2-rs-ftw-4.6b-models',
                                                    'audiocpp-yue2-stock-models', 'audiocpp-sheetsage2-models']);
        expect(isMusicModelDownload('audiocpp-ace-music-models')).toBe(true);
        expect(isMusicModelDownload('audio.cpp')).toBe(true);
        expect(isMusicModelDownload('llama.cpp')).toBe(false);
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

    it('the server missing: no Download for a package, and the line says the server comes first', () => {
        expect(audioCppPackageOffer(aceMusic('q8_0'), false)).toEqual({ kind: 'server_missing' });
        expect(audioCppPackageOffer(aceMusic('q8_0'), undefined)).toEqual({ kind: 'server_missing' });
        expect(AUDIOCPP_SERVER_MISSING_TEXT).toContain('Download it first');
        // what it is and what it is for, before the button (Mike, team chat 1165)
        expect(AUDIOCPP_SERVER_MISSING_TEXT).toMatch(/is the program that runs .*making songs.*voice messages into text/);
        expect(AUDIOCPP_SERVER_MISSING_TEXT).not.toMatch(/[A-Z]:[\\/]|~\//);
    });

    it('the server itself: its Download with the size, the reason when none is offered, nothing when it is here', () => {
        expect(audioCppServerOffer(server({ binary_present: false, download_name: 'audio.cpp', size_bytes: 864044794 })))
            .toEqual({ kind: 'download', sizeBytes: 864044794 });
        expect(audioCppServerOffer(server({ binary_present: false, download_name: 'audio.cpp' })))
            .toEqual({ kind: 'download', sizeBytes: null });
        expect(audioCppServerOffer(server({ binary_present: false, download_name: null }, 'needs glibc 2.38')))
            .toEqual({ kind: 'not_offered', reason: 'needs glibc 2.38' });
        expect(audioCppServerOffer(server({ binary_present: true, download_name: null }))).toBeNull();
        expect(audioCppServerOffer({})).toBeNull();
        expect(audioCppServerOffer(null)).toBeNull();
    });
});
