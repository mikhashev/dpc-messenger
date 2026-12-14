import { describe, it, expect } from 'vitest';
import wave from './music/MusicWaveform.svelte?raw';

// Mike, DPC Project #48, 2026-12-11: "N clipped samples" jumps to the problem spot.
describe('the clipped-samples note is a button', () => {
    it('is a button that goes to the next clipped place, and says where it lands', () => {
        expect(wave).toContain('{#if clipNote}<button type="button" class="tool clip" onclick={jumpToClip} disabled={clipBusy}');
        expect(wave).toContain('title="Go to the next clipped place after the playhead (wraps to the first); it lands at the start of the spectrogram column holding the clip"');
        expect(wave).not.toContain('<span class="hint clip">');
    });

    it('finds the place in the columns in hand and asks the whole-track grid only once', () => {
        expect(wave).toContain('const places = clipPlaceList(specWin, clipMap);');
        expect(wave).toContain('nextClipPlace(places, clipJumpFrom(headTime(), lastClipJump))');
        expect(wave).toContain('const CLIP_MAP_COLS = 4000;');
        expect(wave).toContain('if (!clipMap && !(specWin && coversWholeTrack(specWin, total))) {');
    });

    it('moves a zoomed view there, zooms in from the whole track, and seeks', () => {
        expect(wave).toContain('const CLIP_VIEW_S = 4;');
        expect(wave).toContain('setView(clampView({ start: at - CLIP_VIEW_S / 4, span: Math.max(CLIP_VIEW_S, minSpan(total, width)) }, total, width));');
        expect(wave).toContain('onseek(at);');
    });
});
