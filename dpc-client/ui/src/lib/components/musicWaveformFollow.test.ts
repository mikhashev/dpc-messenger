import { describe, it, expect } from 'vitest';
import wave from './music/MusicWaveform.svelte?raw';
import player from './music/MusicPlayer.svelte?raw';
import review from './music/MusicReview.svelte?raw';

// Mike, 2026-12-11: "track window" - while zoomed and playing, the window slides with the playhead.
// Checked in the source, like the other music component guards.
describe('the waveform can follow the playhead', () => {
    it('has a Follow toggle, shown only when zoomed, with the label in one place', () => {
        expect(wave).toContain("const FOLLOW_LABEL = 'Follow';");
        expect(wave.match(/\{FOLLOW_LABEL\}/g)).toHaveLength(1);
        expect(wave).toContain('{#if zoomed}<button type="button" class="tool" class:on={slideOn} aria-pressed={slideOn} onclick={toggleSlide}');
    });

    it('remembers it under its own key and starts off', () => {
        expect(wave).toContain("const FOLLOW_KEY = 'dpc.music.waveformFollow';");
        expect(wave).toContain("let slideOn = $state(typeof localStorage !== 'undefined' && localStorage.getItem(FOLLOW_KEY) === '1');");
        expect(wave).toContain("localStorage.setItem(FOLLOW_KEY, slideOn ? '1' : '0')");
    });

    it('slides only while on, playing, zoomed and not paused by the person', () => {
        expect(wave).toContain("if (!(slideOn && playing && zoomed && status === 'ready' && !slidePaused && total > 0 && width > 0)) return;");
        expect(wave).toContain('playing = false,');
    });

    it('a scroll by hand pauses it, a seek resumes it, and the page turn waits while it slides', () => {
        expect(wave).toContain('setView(panView(view, (px / width) * view.span, total, width), true);');
        expect(wave).toContain('if (jumped) slidePaused = false;');
        expect(wave).toContain('if (slideRunning) return;');
    });

    it('is told by both players whether the audio is playing', () => {
        expect(player).toContain('playing={loaded && p.playing}');
        expect(review).toContain('playing={loaded && rv.playing}');
    });

    it('does not rebuild the layers or ask the core on every frame', () => {
        // the effects follow the view the person set, not the sliding one
        expect(wave).toMatch(/void committedView;\n\s+void slideOn;/);
        expect(wave).toContain('const keep = slideRunning && fineTimer != null;');
        expect(wave).toContain('const keep = slideRunning && specTimer != null;');
        expect(wave).toContain('layerNeedsRebuild(layerBuiltStart, view.start, view.span)');
    });
});
