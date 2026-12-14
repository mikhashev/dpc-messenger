import { describe, it, expect } from 'vitest';
import review from './music/MusicReview.svelte?raw';

// Mike, DPC Project #48, 2026-12-11: the original beside the remake at the same loudness.
describe('the A/B review has the Original', () => {
    it('an Original button after the takes, pressed state, key O', () => {
        expect(review).toContain('class="ab-btn original"');
        expect(review).toContain('aria-pressed={onOriginal}');
        expect(review).toContain('title="The source track, level-matched with the takes (key O)"');
        expect(review).toContain('>{ORIGINAL_NAME}</button>');
        expect(review).toContain('abKeyTarget(e.key, takes.length, current, previous, originalIndex)');
        expect(review).toContain("{original ? ' · O source' : ''}");
    });

    it('it is level-matched with the takes and measured like one, from the library', () => {
        expect(review).toContain('levelMatch(entries.slice(0, n).map(e => e.loudness), entries.slice(0, n).map(e => e.name))');
        // an Original that cannot be measured does not hold the takes' matching back, and says so
        expect(review).toContain('const n = original && originalUnmeasured ? takes.length : entries.length;');
        expect(review).toContain('not level-matched, its loudness could not be measured');
        expect(review).toContain('measureTrackLoudness(id)');
        expect(review).toContain('loudness: $musicTrackLoudness[original.id] ?? null');
        expect(review).toContain('await reviewPlay(e.trackId, { at, autoplay, gain: lm.gain[i] ?? 1 });');
    });

    it('Keep and Discard stay on the takes: the rows list takes only', () => {
        expect(review).toContain('{#each takes as t, i (t.id)}\n        {@const qa = takeQaBadge(t)}');
        expect(review).not.toMatch(/Keep \{ORIGINAL_NAME\}|Discard \{ORIGINAL_NAME\}/);
        expect(review).toContain('the source track: no Keep or Discard');
    });

    it('a region edit opens on its region with context, looping; a switch keeps the selection', () => {
        expect(review).toContain('const sel = editReviewSelection(job, sourceEntry?.duration_s ?? null);');
        expect(review).toContain('loopOn = !!sel;');
        expect(review).toContain('if (held !== null && held === item?.id) draftRegion = null;');
        expect(review).toContain('onclose={commentsClosed}');
        expect(review).toContain('ondraftaway={draftAway}');
    });
});
