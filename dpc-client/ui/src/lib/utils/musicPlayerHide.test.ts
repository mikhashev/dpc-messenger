import { describe, it, expect } from 'vitest';
import {
    FAVOURITES_ID,
    canDeleteFile,
    hiddenEntries,
    isFavourite,
    missingEntries,
    playableIds,
    queueDrop,
    type LibraryEntry,
    type Playlist,
} from './musicPlayer';

const e = (id: string, extra: Partial<LibraryEntry> = {}): LibraryEntry => ({
    id,
    title: id,
    source: { kind: 'local', name: `${id}.wav`, uri: '' },
    duration_s: 1,
    ...extra,
});

describe('hiding and removing tracks', () => {
    it('leaves hidden tracks out of what can be played, and keeps unknown ids', () => {
        const byId = new Map([e('a'), e('b', { hidden: true }), e('c')].map(x => [x.id, x]));
        expect(playableIds(['a', 'b', 'c', 'zzz'], byId)).toEqual(['a', 'c', 'zzz']);
    });

    it('lists hidden and missing entries', () => {
        const all = [e('a'), e('b', { hidden: true }), e('c', { missing: true }), e('d', { hidden: true, missing: true })];
        expect(hiddenEntries(all).map(x => x.id)).toEqual(['b', 'd']);
        expect(missingEntries(all).map(x => x.id)).toEqual(['c', 'd']);
    });

    it('offers Delete (into the trash) only from the deletable flag the core sets, for any origin', () => {
        const owned = { origin: 'folder', folder_id: 'mf_1', deletable: true };
        expect(canDeleteFile(e('a', owned))).toBe(true);
        expect(canDeleteFile(e('a', { ...owned, missing: true }))).toBe(false);
        expect(canDeleteFile(e('a', { ...owned, deletable: false }))).toBe(false);
        expect(canDeleteFile(e('a'))).toBe(false);
        expect(canDeleteFile(null)).toBe(false);
        // A take, a recording and a file of a watched folder are all offered it: the core decides.
        for (const origin of ['generated', 'recording', 'import', 'folder']) {
            expect(canDeleteFile(e('a', { origin, deletable: true }))).toBe(true);
        }
    });

    it('reads the heart from membership of the Favourites playlist, and from nothing else', () => {
        const pl = (id: string, ids: string[]): Playlist => ({
            id, name: id, track_ids: ids, created_at: '', updated_at: '', kind: 'user',
        });
        const lists = [pl('pl_other', ['a', 'b']), pl(FAVOURITES_ID, ['b'])];
        expect(FAVOURITES_ID).toBe('pl_favourites');
        expect(isFavourite(lists, 'b')).toBe(true);
        expect(isFavourite(lists, 'a')).toBe(false); // in another playlist only
        expect(isFavourite([pl('pl_other', ['a'])], 'a')).toBe(false); // no Favourites yet
        expect(isFavourite([], 'a')).toBe(false);
        expect(isFavourite(lists, null)).toBe(false);
        expect(isFavourite(lists, '')).toBe(false);
        expect(isFavourite([pl(FAVOURITES_ID, ['x', 'b', 'x'])], 'x')).toBe(true); // a repeated id
    });

    it('takes tracks out of the queue and moves the index with them', () => {
        const q = { ids: ['a', 'b', 'c', 'd'], index: 2, context: null };
        expect(queueDrop(q, ['a'])).toEqual({ ids: ['b', 'c', 'd'], index: 1, context: null });
        expect(queueDrop(q, ['d'])).toEqual({ ids: ['a', 'b', 'c'], index: 2, context: null });
        expect(queueDrop(q, ['x'])).toBe(q);
    });

    it('points at the next track when the current one is dropped, and empties cleanly', () => {
        const q = { ids: ['a', 'b', 'c'], index: 1, context: null };
        expect(queueDrop(q, ['b'])).toEqual({ ids: ['a', 'c'], index: 1, context: null });
        expect(queueDrop({ ids: ['a', 'b'], index: 1, context: null }, ['b']).index).toBe(0);
        expect(queueDrop(q, ['a', 'b', 'c'])).toEqual({ ids: [], index: -1, context: null });
    });
});
