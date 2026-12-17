// ACE Music V1 Flash on audio.cpp in the Create panel (ADR-058 decision 4): an Engine option for a new song
// from text, never the default engine, and the "ACE Music" credit its licence asks for (section 3).
import { describe, it, expect } from 'vitest';
import {
    ACE_MUSIC_ATTRIBUTION,
    DEFAULT_ENGINE_CHOICES,
    ENGINE_CHOICES,
    buildCreateRequest,
    defaultEngineOf,
    emptyFromTextForm,
    engineAttribution,
    formForEngine,
    jobAttribution,
    limitsFrom,
    parseEngineOption,
    remoteEngineSources,
    showsAceMusicCredit,
    validateFromTextForm,
    type MusicCapabilities,
} from './musicCreate';

const NODE = 'dpc-node-' + 'a'.repeat(32);

const caps = (acemusic: Record<string, unknown> | null, extra: Partial<MusicCapabilities> = {}): MusicCapabilities => ({
    default_engine: 'yue2',
    engines: {
        yue2: { state: 'stopped', reason: 'ok', available: true },
        acestep: { state: 'stopped', reason: 'ok', available: true },
        ...(acemusic ? { acemusic: { state: 'stopped', reason: 'ok', available: true, ...acemusic } as any } : {}),
    },
    limits: { generate_from_text: { engines: { acemusic: { duration_s: { min: 10, max: 600, default: 120 } } } } },
    ...extra,
});

describe('the Engine option', () => {
    it('lists ACE Music for a new song from text, but never as the default engine', () => {
        const option = ENGINE_CHOICES.find(c => c.key === 'acemusic');
        expect(option?.label).toBe('ACE Music V1 Flash (audio.cpp)');
        expect(DEFAULT_ENGINE_CHOICES.map(c => c.key)).toEqual(['yue2', 'acestep']);
        expect(defaultEngineOf({ default_engine: 'acemusic' } as MusicCapabilities)).toBe('yue2');
    });

    it('is read back from the select, here and never on another node', () => {
        expect(parseEngineOption('acemusic')).toEqual({ engine: 'acemusic', node: null });
        expect(parseEngineOption('acestep')).toEqual({ engine: 'acestep', node: null });   // the neighbour
        const peer = caps(null, { compute_sources: [{ kind: 'remote_node', node_id: NODE, name: 'n', adapters: [],
            steps: { 'yue2.synth': { status: 'shared' }, 'acestep.generate': { status: 'shared' } } }] });
        expect(remoteEngineSources(peer, 'acemusic')).toEqual([]);
        expect(remoteEngineSources(peer, 'acestep').map(s => s.node_id)).toEqual([NODE]);
    });

    it('takes its own duration limits and the vocal language, as acestep does and yue2 does not', () => {
        const report = caps({});
        expect(limitsFrom(report, 'acemusic').duration_s).toEqual({ min: 10, max: 600, default: 120 });
        const form = { ...formForEngine(emptyFromTextForm(), 'acemusic', report), lyrics: '[verse]\nla la',
                       style: 'piano', vocalLanguage: 'ru' };
        expect(form.duration).toBe(120);   // yue2's default 180 became ACE Music's
        const ok = validateFromTextForm(form, limitsFrom(report, 'acemusic'));
        expect(ok.ok && ok.params).toMatchObject({ engine: 'acemusic', vocal_language: 'ru', duration_s: 120 });
        expect(ok.ok && 'backbone' in ok.params).toBe(false);
        expect(buildCreateRequest(form).form).toMatchObject({ engine: 'acemusic', vocal_language: 'ru' });
        const yue2 = validateFromTextForm({ ...form, engine: 'yue2', duration: 180 });
        expect(yue2.ok && 'vocal_language' in yue2.params).toBe(false);
        const instrumental = validateFromTextForm({ ...form, instrumental: true }, limitsFrom(report, 'acemusic'));
        expect(instrumental.ok && 'vocal_language' in instrumental.params).toBe(false);
    });
});

describe('the ACE Music credit', () => {
    it('is the report\'s link, else the one this build knows, and only for ACE Music', () => {
        const report = caps({ attribution: { text: 'ACE Music', url: 'https://acemusic.ai' } });
        expect(engineAttribution(report, 'acemusic')).toEqual({ text: 'ACE Music', url: 'https://acemusic.ai' });
        expect(engineAttribution(null, 'acemusic')).toEqual(ACE_MUSIC_ATTRIBUTION);
        expect(engineAttribution(caps({ attribution: { text: 'x', url: 'javascript:alert(1)' } }), 'acemusic'))
            .toEqual(ACE_MUSIC_ATTRIBUTION);
        expect(engineAttribution(report, 'acestep')).toBeNull();
        expect(ACE_MUSIC_ATTRIBUTION).toEqual({ text: 'ACE Music', url: 'https://acemusic.ai' });
    });

    it('stays in the form while ACE Music is chosen or this node can run it', () => {
        expect(showsAceMusicCredit(caps(null), 'acemusic')).toBe(true);
        expect(showsAceMusicCredit(caps({ available: true }), 'yue2')).toBe(true);
        expect(showsAceMusicCredit(caps({ available: false, state: 'not_installed' }), 'yue2')).toBe(false);
        expect(showsAceMusicCredit(null, 'acestep')).toBe(false);
    });

    it('goes with the takes of a job made on ACE Music, not with another engine\'s', () => {
        expect(jobAttribution({ params: { engine: 'acemusic' } })).toEqual(ACE_MUSIC_ATTRIBUTION);
        expect(jobAttribution({ params: { engine: 'acestep' } })).toBeNull();
        expect(jobAttribution({ params: {} })).toBeNull();
    });
});
