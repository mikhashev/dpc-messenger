import { describe, it, expect, vi, beforeEach } from 'vitest';
import { get } from 'svelte/store';

// The heart and Delete as the service runs them: the list changes at once and is put back when
// the core refuses; Delete lets the audio element go first and then asks the core for the trash.

const h = vi.hoisted(() => {
    (globalThis as any).window = { localStorage: { getItem: () => null, setItem: () => {} } };
    return {
        favourite: null as any,
        deletes: [] as string[],
        deleteAnswer: null as any,
        libraryReads: 0,
    };
});

vi.mock('$lib/coreService', () => {
    const unavailable = async () => ({ ok: false, unavailable: true, message: '' });
    return {
        addMusicFolder: unavailable, createMusicPlaylist: unavailable, deleteMusicPlaylist: unavailable,
        removeMusicFolder: unavailable, rescanMusicFolder: unavailable, updateMusicPlaylist: unavailable,
        listMusicLibrary: async () => { h.libraryReads += 1; return { ok: true, data: { entries: [] } }; },
        listMusicPlaylists: async () => ({ ok: true, data: { playlists: [] } }),
        listMusicFolders: async () => ({ ok: true, data: { folders: [] } }),
        setMusicFavourite: async (id: string, on: boolean) => h.favourite(id, on),
        deleteMusicTrack: async (id: string) => { h.deletes.push(id); return h.deleteAnswer; },
    };
});
vi.mock('$lib/logger', () => ({ log: { debug() {}, info() {}, warn() {}, error() {} } }));
vi.mock('$lib/utils/attachmentSrc', () => ({ detectWindows: () => true }));
vi.mock('$lib/utils/musicPlayer', async () => vi.importActual('../utils/musicPlayer'));
vi.mock('$lib/utils/musicExport', async () => vi.importActual('../utils/musicExport'));

const list = (ids: string[], id = 'pl_favourites') => ({
    schema: 'mp.playlist/1', id, name: id === 'pl_favourites' ? 'Favourites' : id, track_ids: ids,
    created_at: '', updated_at: '', kind: 'user' as const,
});

async function fresh(playlists: any[] = []) {
    vi.resetModules();
    h.deletes = [];
    h.libraryReads = 0;
    const m = await import('./music');
    m.musicLibrary.set({ status: 'ready', message: '', entries: [], playlists, folders: [] });
    return m;
}

const favourites = (m: Awaited<ReturnType<typeof fresh>>) => get(m.musicLibrary).playlists.find(p => p.id === 'pl_favourites');

describe('the heart', () => {
    beforeEach(() => { h.favourite = null; });

    it('creates the list on the first heart and shows it before the core answers', async () => {
        const m = await fresh();
        let seenWhileWaiting: string[] | undefined;
        h.favourite = async (id: string) => {
            seenWhileWaiting = favourites(m)?.track_ids;
            return { ok: true, data: { track_id: id, favourite: true, playlist: list([id]) } };
        };
        const a = await m.setFavourite('trk_a', true);
        expect(a.ok).toBe(true);
        expect(seenWhileWaiting).toEqual(['trk_a']);
        expect(favourites(m)?.track_ids).toEqual(['trk_a']);
    });

    it('adds after the tracks already in the list, and takes one out without moving the others', async () => {
        const m = await fresh([list(['trk_a', 'trk_b']), list(['trk_a'], 'pl_other')]);
        h.favourite = async (id: string, on: boolean) => ({
            ok: true, data: { track_id: id, favourite: on, playlist: list(on ? ['trk_a', 'trk_b', id] : ['trk_a']) },
        });
        await m.setFavourite('trk_c', true);
        expect(favourites(m)?.track_ids).toEqual(['trk_a', 'trk_b', 'trk_c']);
        await m.setFavourite('trk_b', false);
        expect(favourites(m)?.track_ids).toEqual(['trk_a']);
        expect(get(m.musicLibrary).playlists.find(p => p.id === 'pl_other')?.track_ids).toEqual(['trk_a']);
    });

    it('puts the list back when the core refuses, and drops one it only imagined', async () => {
        const refuse = async () => ({ ok: false, unavailable: false, code: 'unknown_track', message: 'no track' });
        const had = await fresh([list(['trk_a'])]);
        h.favourite = refuse;
        const a = await had.setFavourite('trk_b', true);
        expect(a.ok).toBe(false);
        expect(favourites(had)?.track_ids).toEqual(['trk_a']);

        const none = await fresh();
        h.favourite = refuse;
        await none.setFavourite('trk_b', true);
        expect(favourites(none)).toBeUndefined();
        await none.setFavourite('trk_b', false); // taking out of a list that is not there changes nothing
        expect(favourites(none)).toBeUndefined();
    });
});

describe('Delete', () => {
    it('asks the core for the trash, then re-reads the library, and answers what the core said', async () => {
        const m = await fresh();
        h.deleteAnswer = { ok: true, data: { id: 'trk_a', title: 'A', trashed: ['/m/a.mp3'], kept: [], entry_kept: false, other_copy: null } };
        const a = await m.deleteTrack('trk_a');
        expect(h.deletes).toEqual(['trk_a']);
        expect(h.libraryReads).toBeGreaterThan(0);
        expect(a.ok && a.data.trashed).toEqual(['/m/a.mp3']);
    });

    it('answers a refusal as it is (no trash, outside the folders) and still re-reads', async () => {
        const m = await fresh();
        h.deleteAnswer = { ok: false, unavailable: false, code: 'no_trash', message: 'there is no trash for a.mp3' };
        const a = await m.deleteTrack('trk_a');
        expect(a.ok).toBe(false);
        expect(!a.ok && a.code).toBe('no_trash');
        expect(h.libraryReads).toBeGreaterThan(0);
    });
});
