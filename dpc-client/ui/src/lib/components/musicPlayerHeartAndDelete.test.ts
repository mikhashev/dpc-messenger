import { describe, it, expect } from 'vitest';
import player from './music/MusicPlayer.svelte?raw';
import service from '../services/music.ts?raw';
import core from '../coreService.ts?raw';

// No mount harness: the heart and Delete of the Music Player are checked in the source, like the
// other component guards. The rules are in utils/musicPlayerHide.test.ts and
// services/musicFavouriteAndDelete.test.ts.

const between = (text: string, from: string, to: string) => {
    const a = text.indexOf(from);
    expect(a, `${from} is in the source`).toBeGreaterThanOrEqual(0);
    const b = text.indexOf(to, a + from.length);
    expect(b, `${to} follows ${from}`).toBeGreaterThan(a);
    return text.slice(a, b);
};

describe('the heart', () => {
    it('is one snippet drawn in the full player and in the mini-player bar', () => {
        expect(player).toContain('{#snippet heartButton(small: boolean)}');
        const mini = between(player, '<div class="mini">', '{:else}');
        expect(mini).toContain('{@render heartButton(true)}');
        const full = between(player, '<span class="head-actions">', '</span>');
        expect(full).toContain('{@render heartButton(false)}');
    });

    it('shows its state, names what a click does, and is a toggle button', () => {
        const snippet = between(player, '{#snippet heartButton', '{/snippet}');
        expect(snippet).toContain('aria-pressed={on}');
        expect(snippet).toContain("'Remove from Favourites' : 'Add to Favourites'");
        expect(snippet).toContain('isFavourite($musicLibrary.playlists, cur.id)');
        expect(snippet).toContain('onclick={(e) => toggleHeart(cur, e)}');
    });

    it('sets Favourites through the service and logs the click, not the track', () => {
        const fn = between(player, 'async function toggleHeart', 'function playRow');
        expect(fn).toContain('await setFavourite(entry.id, next)');
        expect(fn).toContain("logAction('music_favourite', next ? 'on' : 'off', e)");
        expect(fn).not.toContain('entry.title');
        expect(service).toContain('export async function setFavourite(');
        expect(service).toContain('putPlaylist(before)'); // refused: the list goes back
        expect(core).toContain("callMusic(sendCommand, 'set_music_favourite', { track_id: trackId, favourite })");
    });

    it('the mini bar does not start a drag or a restore from the heart (buttons are skipped)', () => {
        expect(player).toContain("target.closest('button, input, select')");
    });
});

describe('Delete', () => {
    it('is offered on every row and every hidden row whose file the core says is deletable', () => {
        expect(player).toMatch(/\{#if canDeleteFile\(row\.entry\)\}\s*<button[^>]*onclick=\{\(\) => deleteFileRow\(row\.entry!\)\}/);
        expect(player).toMatch(/\{#if canDeleteFile\(entry\)\}\s*<button[^>]*onclick=\{\(\) => deleteFileRow\(entry\)\}/);
        expect(player).not.toContain('Delete file…');
        expect(player).toContain('title="Move the file to the trash">Delete</button>');
    });

    it('asks no confirmation (Mike, 2026-12-01): the trash is the undo, and says where the file went', () => {
        const fn = between(player, 'async function deleteFileRow', 'let heartBusy');
        expect(fn).not.toContain('confirmAsync');
        expect(fn).toContain('await deleteTrack(entry.id)');
        expect(fn).toContain('Moved "${name}" to the trash.');
        expect(fn).toContain('if (!a.ok) return fail(a.message);');
    });

    it('the service lets the audio element go first and calls the trash command, never the old unlink one', () => {
        const fn = between(service, 'export async function deleteTrack', '/** The heart');
        expect(fn.indexOf('forgetInPlayback([id])')).toBeLessThan(fn.indexOf('deleteMusicTrack(id)'));
        expect(core).toContain("callMusic(sendCommand, 'delete_music_track', { track_id: trackId })");
        expect(core + service + player).not.toContain('delete_generated_music_file');
        expect(core + service + player).not.toContain('deleteGeneratedFile');
    });
});
