import { describe, it, expect } from 'vitest';
import create from './music/MusicCreate.svelte?raw';
import similar from './music/MusicSimilar.svelte?raw';
import prep from './music/MusicLyricsPrep.svelte?raw';
import core from '../coreService.ts?raw';

// No mount harness: the wiring of "Prepare lyrics" is checked in the source. Its rules are
// tested in utils/musicLyricsPrep.test.ts; the core side in the Python tests.

describe('Prepare lyrics in the Create panel', () => {
    it('sits under the lyrics box and opens the panel with the selected engine', () => {
        expect(create).toContain("import MusicLyricsPrep from './MusicLyricsPrep.svelte';");
        expect(create).toContain('>Prepare lyrics</button>');
        expect(create).toContain('<MusicLyricsPrep text={$musicCreateDraft.lyrics} engine={selectedEngine}');
        expect(create.indexOf('id="mc-lyrics"')).toBeLessThan(create.indexOf('>Prepare lyrics</button>'));
    });

    it('keeps the check in the draft and offers Undo while the marks it added are still in the box (follow-up 15)', () => {
        expect(create).toContain('lyricsPrep: state');
        expect(create).toContain('undoInsertedMarks(usedMarks.lyrics, usedMarks.marked, $musicCreateDraft.lyrics) !== $musicCreateDraft.lyrics');
        expect(create).toContain('onclick={undoMarks}');
    });

    it('is offered for the person\'s own text of a same-style song too, with Undo, and not in a cover (no text is typed there)', () => {
        expect(similar).toContain("import MusicLyricsPrep from './MusicLyricsPrep.svelte';");
        expect(similar).toContain('<MusicLyricsPrep text={form.lyricsText} engine={form.engine}');
        expect(similar).toContain('undoInsertedMarks(usedMarks.lyrics, usedMarks.marked, form.lyricsText) !== form.lyricsText');
        expect(similar).toContain('onclick={undoMarks}');
        // YuE2, the one same-style engine, writes no lyrics: the form does not promise it
        expect(similar).not.toContain('the engine writes them');
        const box = similar.indexOf('id="similar-lyrics"');
        expect(box).toBeGreaterThan(similar.indexOf("{#if form.lyricsMode === 'new'}"));
        expect(box).toBeLessThan(similar.indexOf('· SheetSage2 score'));
        expect(similar.match(/>Prepare lyrics<\/button>/g)).toHaveLength(1);
    });

    it('reads the report through the read-only core command and never writes the text itself', () => {
        expect(core).toContain("'prepare_music_lyrics'");
        expect(prep).toContain('prepareMusicLyrics(sent,');
        expect(prep).toContain('onuse(report.marked_text, state)');
        // the lyrics are replaced only by the parent, on the press of "Use marked lyrics"
        expect(prep).not.toContain('musicCreateDraft');
        expect(prep).toContain('{useMarkedLabel(report)}');
    });

    it('does not re-check on every keystroke: the engine effect runs the check untracked', () => {
        expect(prep).toContain('untrack(() => void run())');
    });
});
