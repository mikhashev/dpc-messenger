import { describe, it, expect } from 'vitest';
import src from './BackgroundModelsSettingsEditor.svelte?raw';

describe('ADR-055 background model child controls in BackgroundModelsSettingsEditor', () => {
    it('exposes the model_child toggle with its exact label and effect hint', () => {
        expect(src).toContain('id="bm-model-child"');
        expect(src).toContain('for="bm-model-child">Background models in a separate process (model child)</label>');
        expect(src).toContain('bind:checked={bmDraft.model_child}');
        expect(src).toContain('Runs local Whisper and GLiNER (entity extraction)');
        expect(src).toContain('Whisper takes it on its next model load');
        expect(src).toContain('GLiNER on its next extraction pass');
    });

    it('exposes the whisper_idle_s input with its exact label and effect hint', () => {
        expect(src).toContain('id="bm-whisper-idle-s"');
        expect(src).toContain('for="bm-whisper-idle-s">Whisper: exit after N s idle (0 = never)</label>');
        expect(src).toContain('bind:value={bmDraft.whisper_idle_s}');
        expect(src).toContain('Takes effect immediately for the');
    });

    it('exposes the gliner_idle_s input with its exact label and effect hint', () => {
        expect(src).toContain('id="bm-gliner-idle-s"');
        expect(src).toContain('for="bm-gliner-idle-s">GLiNER: exit after N s idle (0 = never)</label>');
        expect(src).toContain('bind:value={bmDraft.gliner_idle_s}');
        expect(src).toContain('The card child exits when its stint ends');
    });

    it('loads, validates, and saves both keys alongside the existing background model keys', () => {
        expect(src).toContain('model_child: Boolean(bm.model_child)');
        expect(src).toContain("whisper_idle_s: formatWhisperIdleSeconds(bm.whisper_idle_s, '30')");
        expect(src).toContain('parseWhisperIdleSeconds(bmDraft.whisper_idle_s)');
        expect(src).toContain('model_child: bmDraft.model_child');
        expect(src).toContain('whisper_idle_s: parsedIdle.value');
        expect(src).toContain("gliner_idle_s: formatWhisperIdleSeconds(bm.gliner_idle_s, '30')");
        expect(src).toContain("parseIdleSeconds(bmDraft.gliner_idle_s, 'gliner_idle_s')");
        expect(src).toContain('gliner_idle_s: parsedGlinerIdle.value');
    });
});
