// ACE-Step on audio.cpp (review 1031, P1-3 and P2): where a job type runs comes from the core's `runs_on_by_job`, and
// the live engine, the picker's labels and the same-style/cover engine lines follow it.
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import createRaw from '../components/music/MusicCreate.svelte?raw';
import {
    acestepProgramOf, acestepRunsOnAudioCpp, engineChoiceDetail, engineChoiceLabel, engineInstallOffer, installModelFilesName,
    liveEngineKeyOf, ENGINE_CHOICES,
    type MusicCapabilities,
} from './musicCreate';

const caps = (byJob?: Record<string, string>) =>
    ({ engines: { acestep: { runs_on_by_job: byJob && Object.fromEntries(Object.entries(byJob).map(([k, engine]) => [k, { engine }])) } } }) as unknown as MusicCapabilities;
const acestep = ENGINE_CHOICES.find(c => c.key === 'acestep')!;

describe('ACE-Step on audio.cpp', () => {
    it('the live engine is audio.cpp\'s for a job type the core runs there, acestep\'s own otherwise', () => {
        const here = caps({ generate_from_text: 'audio.cpp', cover: 'acestep.cpp' });
        expect(liveEngineKeyOf('acestep', null, here)).toBe('audiocpp');
        expect(liveEngineKeyOf('acestep', null, here, null, false, 'generate_from_text')).toBe('audiocpp');
        expect(liveEngineKeyOf('acestep', null, here, null, false, 'cover')).toBe('acestep');
        // neighbours: acestep.cpp's verdict, no table (an older core), no report, and another engine's pick
        expect(liveEngineKeyOf('acestep', null, caps({ generate_from_text: 'acestep.cpp' }))).toBe('acestep');
        expect(liveEngineKeyOf('acestep', null, caps())).toBe('acestep');
        expect(liveEngineKeyOf('acestep', null, null)).toBe('acestep');
        expect(liveEngineKeyOf('yue2', 'stock', here)).toBe('yue2');
    });

    it('names the program the report says, acestep.cpp when it says nothing', () => {
        expect(acestepRunsOnAudioCpp(caps({ generate_from_text: 'audio.cpp' }))).toBe(true);
        expect(acestepProgramOf(caps({ generate_from_text: 'audio.cpp', cover: 'acestep.cpp' }), 'cover')).toBe('acestep.cpp');
        expect(acestepProgramOf(caps())).toBe('acestep.cpp');
        expect(engineChoiceLabel(acestep, caps({ generate_from_text: 'audio.cpp' }))).toBe('ACE-Step 1.5 (audio.cpp)');
        expect(engineChoiceLabel(acestep, caps())).toBe('ACE-Step 1.5 (acestep.cpp)');
        expect(engineChoiceDetail(acestep, caps({ generate_from_text: 'audio.cpp' }))).toMatch(/^audio\.cpp · turbo/);
        expect(engineChoiceDetail(acestep, null)).toMatch(/^acestep\.cpp · turbo/);
        // the other engines' labels are not touched
        for (const c of ENGINE_CHOICES.filter(e => e.key !== 'acestep')) expect(engineChoiceLabel(c, caps({ generate_from_text: 'audio.cpp' }))).toBe(c.label);
    });

    it('the same-style and cover pickers read the program of their own job type, not a fixed word', () => {
        expect(similar).toContain("acestepProgramOf(caps, 'generate_similar')");
        expect(similar).toContain("acestepProgramOf(caps, 'cover')");
        expect(similar).not.toContain('acestep.cpp · text2music');
        expect(similar).not.toContain('acestep.cpp · cover');
    });

    it('the install offer carries the audio.cpp package word the core names, and no word for acestep.cpp\'s own files', () => {
        const dead = { state: 'not_installed', reason: 'x' };
        const info = (install: any) => ({ install }) as any;
        expect(engineInstallOffer(dead, info({ binary_present: true, model_files_present: false, download_name: 'ace-step-models', install_key: 'ace_step' })))
            .toEqual({ kind: 'model_files', downloadName: 'ace-step-models', installKey: 'ace_step' });
        expect(engineInstallOffer(dead, info({ binary_present: true, model_files_present: false, download_name: 'acestep-models' })))
            .toEqual({ kind: 'model_files', downloadName: 'acestep-models', installKey: undefined });
        expect(engineInstallOffer({ state: 'running', reason: '' }, info({ binary_present: true, model_files_present: false, download_name: 'x' }))).toBeNull();
    });

    // Review of c4330b9b..b740a7b9: the detail said "turbo Q8" on audio.cpp, whose default ACE-Step precision is BF16.
    it('the detail names the precision a song from text runs at, from the report\'s limits', () => {
        const withLimits = (byJob: Record<string, string>, limits: Record<string, any>) => {
            const c = caps(byJob) as any;
            c.engines.acestep.limits = limits;
            return c as MusicCapabilities;
        };
        const audio = { generate_from_text: 'audio.cpp' }, cpp = { generate_from_text: 'acestep.cpp' };
        const lim = (dit_quant: string) => ({ dit_model: 'turbo', dit_quant, inference_steps: 8 });
        expect(engineChoiceDetail(acestep, withLimits(audio, lim('BF16')))).toBe('audio.cpp · turbo BF16 · 8 steps · FLAC');
        // neighbours: the other audio.cpp precision, acestep.cpp's own Q8, and no report at all
        expect(engineChoiceDetail(acestep, withLimits(audio, lim('Q8_0')))).toBe('audio.cpp · turbo Q8_0 · 8 steps · FLAC');
        expect(engineChoiceDetail(acestep, withLimits(cpp, lim('Q8')))).toBe('acestep.cpp · turbo Q8 · 8 steps · FLAC');
        expect(engineChoiceDetail(acestep, null)).toBe('acestep.cpp · turbo Q8 · 8 steps · FLAC');
    });

    it('without the limits audio.cpp\'s detail reads the ace_step package entry, else names no precision', () => {
        const withPackage = (precision: string) => {
            const c = caps({ generate_from_text: 'audio.cpp' }) as any;
            c.audiocpp = { packages: [{ family: 'ace_step', name: 'ACE-Step 1.5 Turbo', precision,
                                        precisions: [{ precision: 'bf16', label: 'BF16' }, { precision: 'q8_0', label: 'Q8_0' }] }] };
            return c as MusicCapabilities;
        };
        expect(engineChoiceDetail(acestep, withPackage('bf16'))).toBe('audio.cpp · turbo BF16 · 8 steps · FLAC');
        expect(engineChoiceDetail(acestep, withPackage('q8_0'))).toBe('audio.cpp · turbo Q8_0 · 8 steps · FLAC');
        // an older core that says audio.cpp but neither the limits nor the package: no stale Q8
        const bare = engineChoiceDetail(acestep, caps({ generate_from_text: 'audio.cpp' }));
        expect(bare).toBe('audio.cpp · turbo · 8 steps · FLAC');
        expect(bare).not.toContain('Q8');
    });

    // Review of c4330b9b..b740a7b9 (Anti P3): before audio.cpp's ACE-Step package is here, the report offers that package
    // while runs_on_by_job still says acestep.cpp, and the hint said "downloads the ACE-Step 1.5 (acestep.cpp) model files".
    it('the install line names audio.cpp\'s package when the report offers it in place of acestep.cpp\'s files', () => {
        const label = 'ACE-Step 1.5 (acestep.cpp)';
        const pkgCaps = (precision: string) => ({ audiocpp: { packages: [
            { family: 'ace_music', name: 'ACE Music V1 Flash', precision: 'q8_0', precisions: [{ precision: 'q8_0', label: 'Q8_0' }] },
            { family: 'ace_step', name: 'ACE-Step 1.5 Turbo', precision,
              precisions: [{ precision: 'bf16', label: 'BF16' }, { precision: 'q8_0', label: 'Q8_0' }] },
        ] } }) as unknown as MusicCapabilities;
        const offered = { kind: 'model_files', downloadName: 'ace-step-models', installKey: 'ace_step' } as const;
        expect(installModelFilesName(label, offered, pkgCaps('bf16'))).toBe('audio.cpp ACE-Step 1.5 Turbo BF16 package');
        // neighbours: the other precision, no package list (an older core), and acestep.cpp's own files
        expect(installModelFilesName(label, offered, pkgCaps('q8_0'))).toBe('audio.cpp ACE-Step 1.5 Turbo Q8_0 package');
        expect(installModelFilesName(label, offered, null)).toBe('audio.cpp ace_step package');
        expect(installModelFilesName(label, { kind: 'model_files', downloadName: 'acestep-models' } as const, pkgCaps('bf16')))
            .toBe('ACE-Step 1.5 (acestep.cpp) model files');
        expect(installModelFilesName(label, { kind: 'program_missing' } as const, pkgCaps('bf16'))).toBe('ACE-Step 1.5 (acestep.cpp) model files');
    });

    it('the Create panel\'s install button and hint read that name, not the engine label', () => {
        const create = createRaw.replace(/\r\n/g, '\n');
        expect(create).toContain('let installName = $derived(installModelFilesName(engineLabel, installOffer, caps));');
        expect(create).toContain('aria-label="Install the {installName}"');
        expect(create).toContain('downloads the {installName} after you agree');
        expect(create).not.toContain('downloads the {engineLabel} model files');
        expect(create).toMatch(/\{#if installOffer\.installKey === 'ace_step'\}\. acestep\.cpp is not installed/);
    });
});
