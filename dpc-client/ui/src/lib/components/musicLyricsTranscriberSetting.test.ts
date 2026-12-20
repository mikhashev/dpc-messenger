import { describe, it, expect } from 'vitest';
import createRaw from './music/MusicSettings.svelte?raw';

// The Lyrics section of the music settings (under the player's gear) carries the "Lyrics transcription" select, bound to the draft's
// `lyrics_transcriber`, one option per `LYRICS_TRANSCRIBERS` entry (Mike's call, team chat 850-858, 2026-12-19).
const create = createRaw.replace(/\r\n/g, '\n');

describe('the Lyrics transcription select in the music settings', () => {
    const at = create.indexOf('id="ms-lyrics-transcriber"');
    const field = create.slice(create.lastIndexOf('<div class="field">', at), create.indexOf('</div>', at));

    it('is a labelled select bound to the draft and filled from the option list', () => {
        expect(at).toBeGreaterThan(0);
        expect(create).toContain('<label class="field-label" for="ms-lyrics-transcriber">Lyrics transcription</label>');
        expect(field).toContain('<select id="ms-lyrics-transcriber"');
        expect(field).toContain('bind:value={settingsDraft.lyrics_transcriber}');
        expect(field).toContain('{#each LYRICS_TRANSCRIBERS as option (option.value)}');
        expect(field).toContain('{option.label}');
    });

    it('imports the list it renders, and sits beside the other live lyrics keys', () => {
        expect(create).toMatch(/import \{[^}]*\bLYRICS_TRANSCRIBERS\b[^}]*\} from '\$lib\/utils\/musicSettings'/);
        expect(at).toBeGreaterThan(create.indexOf('bind:checked={settingsDraft.lrclib_enabled}'));
    });
});
