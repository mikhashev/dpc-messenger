// The library row's tooltip (Mike, team chat 786 and 789): a generated take and a track from a folder, with and
// without the job that made it still in the jobs list.
import { describe, it, expect } from 'vitest';
import playerRaw from '../components/music/MusicPlayer.svelte?raw';
import { trackDetailsText, dateText } from './trackDetails';
import type { LibraryEntry } from './musicPlayer';
import type { MusicJob } from './musicCreate';

const take: LibraryEntry = {
    id: 'trk_1', title: 'ballad (v1)', duration_s: 59.999, origin: 'generated', added_at: '2026-12-19T05:43:17.661Z',
    path: 'C:\\music\\generated\\job_6e6\\ballad_v1.flac', artist: 'DPC (YuE2 on audio.cpp)', album: null,
    source: { kind: 'generated', name: 'ballad_v1.flac', uri: 'file:///x', size_bytes: 4106753, mime: 'audio/flac',
              lineage: { relation: 'song_from_own_text', variant: 1, job_id: 'job_6e6' } },
    provenance: { engine: 'audio.cpp', seed: 20261218, licence_key: 'apache-2.0+cc-by-nc-4.0', non_commercial: true },
};
const job = { id: 'job_6e6', type: 'generate_from_text', state: 'review', created_at: '',
              prompt: 'melancholic ballad, soft female vocal',
              params: { engine: 'yue2', backbone: 'stock', variants: 2 } } as MusicJob;

describe('the row tooltip', () => {
    it('a generated take names its job, variant, engine, seed, style and licence', () => {
        const lines = trackDetailsText(take, job, 'Click to play from here').split('\n');
        expect(lines[0]).toBe(`Created ${dateText(take.added_at!)} · 1:00 · FLAC · 4.1 MB`);
        expect(lines[1]).toBe('Song from your text · job_6e6 · variant 1 of 2');
        expect(lines[2]).toBe('YuE2 · stock · audio.cpp · seed 20261218');
        expect(lines[3]).toBe('Style: melancholic ballad, soft female vocal');
        expect(lines[4]).toBe('Licence: apache-2.0+cc-by-nc-4.0 (non-commercial)');
        expect(lines[5]).toBe('File: C:\\music\\generated\\job_6e6\\ballad_v1.flac');
        expect(lines[6]).toBe('Click to play from here');
    });

    it('without its job in the list it still says what the library knows', () => {
        const lines = trackDetailsText(take, null, 'Click to play from here').split('\n');
        expect(lines[1]).toBe('Song from your text · job_6e6 · variant 1');
        expect(lines[2]).toBe('audio.cpp · seed 20261218');
        expect(lines.some((l) => l.startsWith('Style:'))).toBe(false);
    });

    it('a track from a folder says Added, its tags and file, and nothing of a job', () => {
        const local: LibraryEntry = { id: 'trk_2', title: 'Song', duration_s: 201.4, origin: 'folder',
            added_at: '2026-11-02T10:00:00Z', path: 'D:\\Music\\song.mp3', artist: 'Someone', album: 'Album',
            source: { kind: 'local', name: 'song.mp3', uri: 'file:///y', size_bytes: 8_100_000, mime: 'audio/mpeg' } };
        expect(trackDetailsText(local, null, 'Click to play from here')).toBe(
            `Added ${dateText(local.added_at!)} · 3:21 · MP3 · 8.1 MB\nSomeone · Album\nFile: D:\\Music\\song.mp3\nClick to play from here`);
    });

    it('a track with nothing known says only what a click does', () => {
        const bare = { id: 'x', title: 'x', duration_s: null, source: { kind: 'web', name: '', uri: '' } } as LibraryEntry;
        expect(trackDetailsText(bare, null, 'Click to play from here')).toBe('Click to play from here');
        expect(dateText('not a date')).toBe('');
    });

    it('the row puts it on the play button, with the problem in place of the click when there is one', () => {
        const player = playerRaw.replace(/\r\n/g, '\n');
        expect(player).toContain("title={row.entry ? trackDetailsText(row.entry, jobOf(row.entry), problem?.reason ?? 'Click to play from here')");
    });
});

// Anti's review, team chat 810: what read badly.
describe('the tooltip on other kinds of track', () => {
    const base = { id: 't', title: 't', duration_s: 120, origin: 'generated', source: { kind: 'generated', name: 'a.flac', uri: '' } };

    it('a cover and a same-style song name their source, or say a track when it is not known', () => {
        const cover = { ...base, source: { ...base.source, lineage: { relation: 'cover of', variant: 1, job_id: 'job_1',
            source_name: 'Night Drive', caption: 'indie rock, warm' } } } as unknown as LibraryEntry;
        const lines = trackDetailsText(cover, null, 'x').split('\n');
        expect(lines[1]).toBe('Cover of Night Drive · job_1 · variant 1');
        expect(lines).toContain('Style: indie rock, warm');
        const same = { ...base, source: { ...base.source, lineage: { relation: 'same style as', variant: 2 } } } as unknown as LibraryEntry;
        expect(trackDetailsText(same, null, 'x').split('\n')[1]).toBe('Same style as a track · variant 2');
    });

    it('a separated stem says which, and not its source title as a style', () => {
        const stem = { ...base, source: { ...base.source, lineage: { relation: 'vocal_separation', variant: 1, stem: 'vocal',
            job_id: 'job_2' } } } as unknown as LibraryEntry;
        const job = { id: 'job_2', type: 'separate_vocals', state: 'review', created_at: '', prompt: 'Some Title', params: {} } as MusicJob;
        const text = trackDetailsText(stem, job, 'x');
        expect(text.split('\n')[1]).toBe('The vocals of a track · job_2 · variant 1');
        expect(text).not.toContain('Style:');
    });

    it('an hour or more reads h:mm:ss, and a length that is not a number is left out', () => {
        expect(trackDetailsText({ ...base, duration_s: 3900 } as LibraryEntry, null, 'x').split('\n')[0]).toContain('1:05:00');
        expect(trackDetailsText({ ...base, duration_s: 59.6 } as LibraryEntry, null, 'x').split('\n')[0]).toContain('1:00');
        expect(trackDetailsText({ ...base, duration_s: Number.NaN } as LibraryEntry, null, 'x')).not.toContain('NaN');
        expect(trackDetailsText({ ...base, duration_s: -5 } as LibraryEntry, null, 'x')).not.toMatch(/-\d/);
    });

    it('a mime with parameters names the format only', () => {
        const opus = { ...base, source: { kind: 'local', name: 'a.opus', uri: '', mime: 'audio/ogg; codecs=opus' } } as LibraryEntry;
        expect(trackDetailsText(opus, null, 'x').split('\n')[0]).toContain('OGG');
        expect(trackDetailsText(opus, null, 'x')).not.toContain('CODECS');
    });

    it('falls back to lineage engine when provenance engine is absent (historical yue2.cpp vs audio.cpp)', () => {
        const legacy = {
            ...base,
            source: { ...base.source, lineage: { relation: 'song_from_own_text', variant: 1, job_id: 'job_old', engine: 'yue2.cpp' } },
            provenance: { seed: 7 },
        } as unknown as LibraryEntry;
        const modern = {
            ...base,
            source: { ...base.source, lineage: { relation: 'song_from_own_text', variant: 1, job_id: 'job_new', engine: 'audio.cpp' } },
            provenance: { engine: 'audio.cpp', seed: 8 },
        } as unknown as LibraryEntry;
        expect(trackDetailsText(legacy, null, 'x').split('\n')[2]).toBe('yue2.cpp · seed 7');
        expect(trackDetailsText(modern, null, 'x').split('\n')[2]).toBe('audio.cpp · seed 8');
    });
});
