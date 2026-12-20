// ACE-Step on audio.cpp (review 1031, P1-3 and P2): where a job type runs comes from the core's `runs_on_by_job`, and
// the live engine, the picker's labels and the same-style/cover engine lines follow it.
import { describe, it, expect } from 'vitest';
import similar from '../components/music/MusicSimilar.svelte?raw';
import {
    acestepProgramOf, acestepRunsOnAudioCpp, engineChoiceDetail, engineChoiceLabel, engineInstallOffer, liveEngineKeyOf, ENGINE_CHOICES,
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
});
