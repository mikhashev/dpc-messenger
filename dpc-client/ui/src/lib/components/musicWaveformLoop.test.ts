import { describe, it, expect } from 'vitest';
import wave from './music/MusicWaveform.svelte?raw';
import player from './music/MusicPlayer.svelte?raw';
import review from './music/MusicReview.svelte?raw';
import service from '../services/music.ts?raw';

// Mike, DPC Project #48, 2026-12-11 (a musician's review): an explicit "loop the selection" button.
// Checked in the source, like the other music component guards.
describe('the selection can be looped', () => {
    it('the waveform has a Loop toggle with the L key, pressed state, and needs a selection', () => {
        expect(wave).toContain('>Loop selection <kbd>L</kbd></button>');
        expect(wave).toContain('aria-pressed={!!loop}');
        expect(wave).toContain('disabled={!draft && !loop}');
        expect(wave).toContain("{#if onloop}");
        expect(wave).toContain("} else if (!e.shiftKey && k.toLowerCase() === 'l') {");
    });

    it('both players pass the loop and the toggle, and take L when focus is elsewhere', () => {
        for (const src of [player, review]) {
            expect(src).toContain('loop={loopRange}');
            expect(src).toContain('onloop={toggleLoop}');
            expect(src).toContain("'l' && !e.shiftKey");
        }
        expect(player).toContain("setPlaybackLoop('queue', r)");
        expect(review).toContain("setPlaybackLoop('review', r)");
        expect(review).toContain("setPlaybackLoop('review', null);");
    });

    it('L was free: no other key handler of the player or the review used it', () => {
        expect(player.match(/kl === 'l'/g)).toHaveLength(1);
        expect(review.match(/toLowerCase\(\) === 'l'/g)).toHaveLength(1);
    });

    it('the loop ends with the selection (and, in the player, with the window)', () => {
        expect(player).toContain('if (loopOn && (!draftRegion || !open)) loopOn = false;');
        expect(review).toContain('if (loopOn && !draftRegion) loopOn = false;');
    });

    it('the shortcut lines name it', () => {
        expect(player).toContain('R region · L loop selection · S spectrogram');
        expect(review).toContain('R region · L loop selection');
    });

    it('the service wraps on timeupdate and by a timer at the end, and a seek is not a wrap', () => {
        expect(service).toContain('loopShouldWrap(r, loopPrev, t, loopSeeked)');
        expect(service).toContain('loopTimer = setTimeout(loopCheck, wait)');
        expect(service.match(/noteLoopSeek\(\);/g)?.length).toBeGreaterThanOrEqual(2);
        // a selection running to the end wraps on `ended` instead of moving the queue on
        expect(service).toContain('if (sel && loopEndedWraps(sel, a.currentTime)) {');
        // Repeat one does not loop the element by itself under a selection loop
        expect(service).toContain("return get(musicPlayback).repeat === 'one' && !loopRanges.queue;");
    });

    it('Follow: a wrap is not a jump, the slide folds the playhead into the loop and centres a loop that fits', () => {
        expect(wave).toContain('const jumped = Math.abs(at - lastAt) > 1.5 && !isLoopWrapStep(lastAt, at, loop);');
        expect(wave).toContain('loopedPlayhead(playheadAt(anchorPos, anchorAt, performance.now(), playing), anchorPos, loop)');
        expect(wave).toContain('holdBack(slideAt, raw, loopHoldTolerance(loop))');
        expect(wave).toContain('slideFocus(slideAt, loop, committedView.span)');
    });
});
