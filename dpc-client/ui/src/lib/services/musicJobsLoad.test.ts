import { beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

// Reload and live-event filtering in services/musicJobs.ts: every song job type from the schema
// survives reload (not just generate_from_text and edit), while analysis-only and non-audio jobs
// stay out of Create.

const h = vi.hoisted(() => ({
    jobs: [] as any[],
    capabilities: {
        job_types: {
            edit: { status: 'supported', reason: '' },
            generate_similar: { status: 'supported', reason: '' },
            cover: { status: 'supported', reason: '' },
            generate_from_lyrics: { status: 'supported', reason: '' },
            transcribe: { status: 'planned', reason: '' },
            qc: { status: 'planned', reason: '' },
            generate_from_melody: { status: 'planned', reason: '' },
            voice_clone: { status: 'unsupported', reason: '' },
            generate_from_text: { status: 'supported', reason: '' },
        },
    } as Record<string, any>,
}));

vi.mock('$lib/coreService', () => {
    const unavailable = async () => ({ ok: false, unavailable: true, message: '' });
    return {
        backfillMusicQa: unavailable,
        cancelMusicJob: unavailable,
        describeMusicTrack: unavailable,
        discardMusicTake: unavailable,
        getMusicCapabilities: async () => ({ ok: true, data: { capabilities: h.capabilities } }),
        getMusicEngineStatus: async () => ({ ok: true, data: { engine: null, engines: {} } }),
        getMusicJob: unavailable,
        getMusicJobQc: unavailable,
        getMusicSettings: unavailable,
        installMusicModelFiles: unavailable,
        judgeMusicTake: unavailable,
        keepMusicTake: unavailable,
        listMusicDiscardReasons: unavailable,
        listMusicJobs: async () => ({ ok: true, data: { jobs: h.jobs } }),
        listMusicTakes: unavailable,
        measureMusicTakeLoudness: unavailable,
        measureMusicTrackLoudness: unavailable,
        proposeMusicEdit: unavailable,
        proposeMusicJob: unavailable,
        proposeMusicSong: unavailable,
        queryRemoteMusicCapabilities: unavailable,
        rejectAllMusicTakes: unavailable,
        saveMusicSettings: unavailable,
        setMusicDefaultEngine: unavailable,
        startMusicEngine: unavailable,
        stopLocalEngine: unavailable,
        stopMusicEngine: unavailable,
    };
});

// There is no `$lib` alias under vitest: each `$lib` module the service imports resolves to its real file.
vi.mock('$lib/utils/musicPlayer', () => vi.importActual('../utils/musicPlayer'));
vi.mock('$lib/utils/musicQc', () => vi.importActual('../utils/musicQc'));
vi.mock('$lib/utils/musicCreate', () => vi.importActual('../utils/musicCreate'));
vi.mock('$lib/utils/musicSettings', () => vi.importActual('../utils/musicSettings'));
vi.mock('$lib/services/music', () => ({ loadMusicLibrary: async () => {}, noteTracksHidden: () => {} }));

import { loadMusicJobs, musicJobs, noteMusicEvent } from './musicJobs';

function makeJob(id: string, type: string, extra: Record<string, any> = {}) {
    return {
        id,
        type,
        state: 'review',
        params: { caption: `caption for ${type}`, variants: 2, duration_s: 120 },
        created_at: `2026-12-13T10:00:0${id.slice(-1)}Z`,
        ...extra,
    };
}

describe('loadMusicJobs and noteMusicEvent derive listed song types from capabilities', () => {
    beforeEach(() => {
        h.jobs = [];
        musicJobs.set({ status: 'idle', message: '', jobs: [], engine: null, engines: {}, capabilities: null });
    });

    it('keeps generate_similar, cover and generate_from_lyrics alongside generate_from_text and edit on reload', async () => {
        h.jobs = [
            makeJob('job_1', 'generate_from_text', { params: { style: 'indie rock', variants: 2, duration_s: 180 } }),
            makeJob('job_2', 'edit'),
            makeJob('job_3', 'generate_similar'),
            makeJob('job_4', 'cover', { params: { caption: 'jazz trio', source_duration_s: 195, variants: 2 } }),
            makeJob('job_5', 'generate_from_lyrics'),
            makeJob('job_6', 'transcribe'),
            makeJob('job_7', 'qc'),
            makeJob('job_8', 'generate_from_workflow', { media_kind: 'video' }),
        ];

        await loadMusicJobs();
        const loaded = get(musicJobs);
        expect(loaded.status).toBe('ready');
        expect(loaded.jobs.map(j => j.type).sort()).toEqual([
            'cover',
            'edit',
            'generate_from_lyrics',
            'generate_from_text',
            'generate_similar',
        ]);
    });

    it('admits a new song type reported in capabilities.job_types without changing a hardcoded set', async () => {
        const savedCaps = h.capabilities;
        h.capabilities = {
            job_types: {
                ...savedCaps.job_types,
                remix_stem: { status: 'supported', reason: '' },
            },
        };
        try {
            h.jobs = [makeJob('job_9', 'remix_stem')];
            await loadMusicJobs();
            expect(get(musicJobs).jobs.map(j => j.id)).toEqual(['job_9']);
        } finally {
            h.capabilities = savedCaps;
        }
    });

    it('filters music_job_updated events consistently for song jobs, analysis jobs, and non-audio jobs', () => {
        noteMusicEvent('music_job_updated', { job: makeJob('job_a', 'cover') });
        noteMusicEvent('music_job_updated', { job: makeJob('job_b', 'generate_similar') });
        noteMusicEvent('music_job_updated', { job: makeJob('job_c', 'transcribe') });
        noteMusicEvent('music_job_updated', { job: makeJob('job_d', 'qc') });
        noteMusicEvent('music_job_updated', { job: makeJob('job_e', 'generate_from_workflow', { media_kind: 'video' }) });

        expect(get(musicJobs).jobs.map(j => j.id).sort()).toEqual(['job_a', 'job_b']);
    });
});
