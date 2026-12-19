// A music model download is recognised by name, so the Create panel and the settings table notice its end.
// SheetSage2's package was missing from the list; the audio.cpp pattern now covers a package nobody listed.
import { describe, it, expect } from 'vitest';
import { MUSIC_MODEL_DOWNLOADS, isMusicModelDownload } from './musicModelDownload';

describe('isMusicModelDownload', () => {
    it('knows the SheetSage2 package (the reported name)', () => {
        expect(isMusicModelDownload('audiocpp-sheetsage2-models')).toBe(true);
        expect(MUSIC_MODEL_DOWNLOADS).toContain('audiocpp-sheetsage2-models');
    });

    it('knows an audio.cpp package that is in no list (a neighbour: a package added later)', () => {
        expect(isMusicModelDownload('audiocpp-some-new-package-models')).toBe(true);
        expect(isMusicModelDownload('audiocpp-yue2-rs-ftw-4.6b-v3-models')).toBe(true);
    });

    it('does not take the engine pin, a model of another kind, or an empty name', () => {
        for (const name of ['audiocpp', 'audiocpp-models', 'audiocpp-sheetsage2', 'BAAI/bge-m3', 'strata', '', null, undefined]) {
            expect(isMusicModelDownload(name as string | null | undefined)).toBe(false);
        }
    });
});
