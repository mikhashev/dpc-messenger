import { describe, it, expect } from 'vitest';
import { licenceText, licenceUrl } from './downloadLicence';

describe('the licence line of the model download dialog', () => {
    it('a stated licence reads as its note with its key', () => {
        expect(licenceText({ key: 'cc-by-nc-4.0', note: 'CC BY-NC 4.0: non-commercial use only', url: null }))
            .toBe('CC BY-NC 4.0: non-commercial use only (cc-by-nc-4.0)');
    });

    it('ACE Music\'s custom licence reads with its credit and commercial conditions, linked at the pinned commit', () => {
        // the payload core managers/music_model_fetcher.py AUDIOCPP_ACE_MUSIC_MODELS.LICENCE sends
        const ace = { key: 'ace-music-v1-flash-community',
                      url: 'https://huggingface.co/audio-cpp/ACE-Music-V1-Flash-GGUF/blob/61ee69f3f79198fad2618a53cb94059f6c5697f7/LICENSE',
                      note: 'ACE Music v1 Flash Community License Agreement (TimeDomain, Inc.; custom): use and sharing allowed; ' +
                            'a product others use must show a visible "ACE Music" link to acemusic.ai where music is made or ' +
                            'played (DPC shows it); commercial use is allowed until yearly revenue passes USD 500,000, then a ' +
                            'separate licence is needed, and a service whose main purpose is generating music for others ' +
                            'always needs one; no training other models on it or its output' };
        const line = licenceText(ace)!;
        expect(line.endsWith('(ace-music-v1-flash-community)')).toBe(true);
        expect(line).toContain('"ACE Music" link to acemusic.ai');
        expect(line).toContain('USD 500,000');
        expect(licenceUrl(ace)).toBe(ace.url);
    });

    it('a licence without a note reads as its key alone', () => {
        expect(licenceText({ key: 'mit' })).toBe('mit');
        expect(licenceText({ key: 'mit', note: '   ' })).toBe('mit');
    });

    it('no licence, or one without a key, shows nothing', () => {
        expect(licenceText(null)).toBeNull();
        expect(licenceText(undefined)).toBeNull();
        expect(licenceText({ key: '' , note: 'something' })).toBeNull();
    });

    it('the licence text is linked only when its address is http or https', () => {
        expect(licenceUrl({ key: 'mit', url: 'https://huggingface.co/x/blob/abc/LICENSE' }))
            .toBe('https://huggingface.co/x/blob/abc/LICENSE');
        expect(licenceUrl({ key: 'mit', url: 'HTTP://example.org/l' })).toBe('HTTP://example.org/l');
        expect(licenceUrl({ key: 'mit', url: 'javascript:alert(1)' })).toBeNull();
        expect(licenceUrl({ key: 'mit', url: 'file:///C:/x' })).toBeNull();
        expect(licenceUrl({ key: 'mit' })).toBeNull();
        expect(licenceUrl(null)).toBeNull();
    });
});
