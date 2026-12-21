// ACE-Step makes no same-style song and no song from a track's lyrics (Mike's call, 2026-12-21): the core reports `engine: null`
// with the reason in `engines.acestep.runs_on_by_job`, the same-style panel shows ACE-Step disabled with those words, and the
// form never sends it. A cover, a song from text and the region edits keep ACE-Step.
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import { acestepProgramOf, acestepWithdrawnReason, type MusicCapabilities } from './musicCreate';
import {
    ACESTEP_SAME_STYLE_WITHDRAWN, defaultEngine, defaultSameStyleEngine, emptySimilarForm, sameStyleAcestepProblem,
    songSupport, validateSimilarForm, type SongSource,
} from './musicSimilar';

const local: SongSource = { id: 'trk_1', title: 'Night Drive', kind: 'local', durationS: 212.4, hashState: 'done' };
const WORDS = 'ACE-Step no longer makes a same-style song (the core says so)';
const caps = (byJob?: Record<string, { engine: string | null; reason?: string }>) =>
    ({ engines: { acestep: { runs_on_by_job: byJob } } }) as unknown as MusicCapabilities;
const REPORT = caps({
    generate_similar: { engine: null, reason: WORDS }, generate_from_lyrics: { engine: null, reason: WORDS },
    generate_from_text: { engine: 'audio.cpp', reason: 'r' }, cover: { engine: 'acestep.cpp', reason: 'r' },
});

describe('ACE-Step\'s withdrawn job types', () => {
    it('reads the core\'s reason for a type with no engine, and nothing for the types ACE-Step still makes', () => {
        expect(acestepWithdrawnReason(REPORT, 'generate_similar')).toBe(WORDS);
        expect(acestepWithdrawnReason(REPORT, 'generate_from_lyrics')).toBe(WORDS);
        expect(acestepWithdrawnReason(REPORT, 'cover')).toBeNull();
        expect(acestepWithdrawnReason(REPORT, 'generate_from_text')).toBeNull();
        expect(acestepWithdrawnReason(REPORT, 'edit')).toBeNull();
        // neighbours: a null engine with no reason still says something, and an older core, or none, withdraws nothing
        expect(acestepWithdrawnReason(caps({ generate_similar: { engine: null } }), 'generate_similar')).toMatch(/no longer makes/);
        expect(acestepWithdrawnReason(caps(), 'generate_similar')).toBeNull();
        expect(acestepWithdrawnReason(null, 'generate_similar')).toBeNull();
        expect(acestepWithdrawnReason(caps({ generate_similar: { engine: 'acestep.cpp', reason: 'r' } }), 'generate_similar')).toBeNull();
    });

    it('a withdrawn type has no program, and the program words of the others are unchanged', () => {
        expect(acestepProgramOf(REPORT, 'cover')).toBe('acestep.cpp');
        expect(acestepProgramOf(REPORT)).toBe('audio.cpp');
        expect(acestepProgramOf(REPORT, 'generate_similar')).toBe('acestep.cpp');      // never shown: the choice is disabled
        expect(sameStyleAcestepProblem(REPORT)).toBe(WORDS);
        expect(sameStyleAcestepProblem(caps())).toBeNull();
    });

    it('the same-style form starts on yue2 and refuses acestep with the core\'s words, then with ours', () => {
        expect(defaultEngine(REPORT, 'same_style')).toBe('yue2');
        expect(defaultSameStyleEngine(REPORT)).toBe('yue2');
        const ace = { ...emptySimilarForm(local), engine: 'acestep' as const, caption: 'lo-fi', captionEdited: true };
        expect(songSupport(REPORT, ace)).toEqual({ ok: false, reason: WORDS });
        expect(songSupport(caps(), ace)).toEqual({ ok: false, reason: ACESTEP_SAME_STYLE_WITHDRAWN });
        const sent = validateSimilarForm(ace);
        expect(sent.ok).toBe(false);
        // the cover keeps ACE-Step: the same engine on the cover form is a request
        const cover = { ...emptySimilarForm(local, 'cover'), engine: 'acestep' as const, caption: 'bossa', captionEdited: true };
        expect(validateSimilarForm(cover).ok).toBe(true);
    });

    it('the panel shows the ACE-Step choice disabled with the reason, never offering it while the report withdraws it', () => {
        expect(similar).toContain('disabled={acestepSameStyleProblem !== null}');
        expect(similar).toContain('data-acestep-withdrawn');
        expect(similar).toContain('sameStyleAcestepProblem(caps)');
        // the cover's ACE-Step option is not disabled
        expect(similar).toContain("{acestepProgramOf(caps, 'cover')} · cover");
    });
});
