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
