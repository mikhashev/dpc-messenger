import { describe, it, expect } from 'vitest';
import src from './BackgroundModelsSettingsEditor.svelte?raw';

describe('ADR-055 background model child controls in BackgroundModelsSettingsEditor', () => {
    it('exposes the model_child toggle with its exact label and effect hint', () => {
        expect(src).toContain('id="bm-model-child"');
        expect(src).toContain('for="bm-model-child">Background models in a separate process (model child)</label>');
        expect(src).toContain('bind:checked={bmDraft.model_child}');
        expect(src).toContain('Takes effect on the next Whisper model load');
    });

    it('exposes the whisper_idle_s input with its exact label and effect hint', () => {
        expect(src).toContain('id="bm-whisper-idle-s"');
        expect(src).toContain('for="bm-whisper-idle-s">Whisper: exit after N s idle (0 = never)</label>');
        expect(src).toContain('bind:value={bmDraft.whisper_idle_s}');
        expect(src).toContain('Takes effect immediately for the');
    });

    it('loads, validates, and saves both keys alongside the existing background model keys', () => {
        expect(src).toContain('model_child: Boolean(bm.model_child)');
        expect(src).toContain("whisper_idle_s: formatWhisperIdleSeconds(bm.whisper_idle_s, '30')");
        expect(src).toContain('parseWhisperIdleSeconds(bmDraft.whisper_idle_s)');
        expect(src).toContain('model_child: bmDraft.model_child');
        expect(src).toContain('whisper_idle_s: parsedIdle.value');
    });
});
