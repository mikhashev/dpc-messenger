import { describe, it, expect } from 'vitest';
import { licenceText, licenceUrl } from './downloadLicence';

describe('the licence line of the model download dialog', () => {
    it('a stated licence reads as its note with its key', () => {
        expect(licenceText({ key: 'cc-by-nc-4.0', note: 'CC BY-NC 4.0: non-commercial use only', url: null }))
            .toBe('CC BY-NC 4.0: non-commercial use only (cc-by-nc-4.0)');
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
