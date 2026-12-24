import { describe, expect, it } from 'vitest';
import { isTheWhisperAudioCppHas, localWhisperNote } from './localWhisper';

describe('the provider form says what hears a local Whisper alias', () => {
    it('takes large-v3-turbo under any owner, and no name at all', () => {
        for (const model of ['openai/whisper-large-v3-turbo', 'mlx-community/whisper-large-v3-turbo',
            ' Whisper-Large-V3-Turbo/ ', 'large-v3-turbo', '', undefined, null]) {
            expect(isTheWhisperAudioCppHas(model)).toBe(true);
        }
    });

    it('names a neighbouring model as not used', () => {
        for (const model of ['openai/whisper-large-v3', 'openai/whisper-medium', 'whisper-large-v3-turbo-q8']) {
            expect(localWhisperNote({ model })).toContain(`(${model}) is not used`);
        }
    });

    it('says a translation is refused, before the model', () => {
        expect(localWhisperNote({ model: 'openai/whisper-medium', task: ' Translate ' })).toContain('no longer translates');
    });

    it('says nothing for an alias heard as it says', () => {
        expect(localWhisperNote({ model: 'openai/whisper-large-v3-turbo', task: 'transcribe' })).toBe('');
        expect(localWhisperNote({ model: 'openai/whisper-large-v3-turbo' })).toBe('');
        expect(localWhisperNote(undefined)).toBe('');
    });
});
