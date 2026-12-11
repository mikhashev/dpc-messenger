import { describe, it, expect } from 'vitest';
import wave from './music/MusicWaveform.svelte?raw';

// Mike, 2026-12-11: the waveform card can be expanded "to see more". Checked in the source,
// like the other music component guards.
describe('the waveform can be expanded', () => {
    it('has an Expand / Collapse toggle that is remembered', () => {
        expect(wave).toContain("onclick={toggleTall}");
        expect(wave).toContain("{tall ? 'Collapse' : 'Expand'}");
        expect(wave).toContain("aria-pressed={tall}");
        expect(wave).toContain("const TALL_KEY = 'dpc.music.waveformTall';");
    });

    it('grows the waveform and the spectrogram together', () => {
        expect(wave).toContain('let HEIGHT = $derived(tall ? 160 : 72);');
        expect(wave).toContain('let SPEC_HEIGHT = $derived(tall ? 288 : 96);');
        expect(wave).not.toContain('const HEIGHT = 72;');
    });
});
