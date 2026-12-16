import { describe, it, expect } from 'vitest';
import { engineInstallOffer, programMissingText, type EngineInfo, type MusicEngine } from './musicCreate';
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
    });
});

describe('the music model downloads the consent panel asks again on each press', () => {
    it('both engines, and nothing else', () => {
        expect([...MUSIC_MODEL_DOWNLOADS]).toEqual(['yue2-models', 'acestep-models', 'vocal-separator-models']);
        expect(isMusicModelDownload('yue2-models')).toBe(true);
        expect(isMusicModelDownload('acestep-models')).toBe(true);
        expect(isMusicModelDownload('vocal-separator-models')).toBe(true);
        expect(isMusicModelDownload('strata-model')).toBe(false);
        expect(isMusicModelDownload('yue2')).toBe(false);
        expect(isMusicModelDownload(null)).toBe(false);
    });
});
