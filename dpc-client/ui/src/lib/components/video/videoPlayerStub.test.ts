import { describe, expect, it } from 'vitest';
import sidebar from '../Sidebar.svelte?raw';
import page from '../../../routes/+page.svelte?raw';
import stub from './VideoPlayer.svelte?raw';

// THE-SIDEBAR-HAS-NO-VIDEO-PLAYER-BUTTON-UNDER-MUSIC-PLAYER: a button under MUSIC PLAYER in the same
// style, opening a window that says plainly the player is not built, with no control that does nothing.
describe('the Video Player stub', () => {
    it('sits under MUSIC PLAYER in the sidebar, in the same button style', () => {
        const music = sidebar.indexOf('MUSIC PLAYER</span>');
        const video = sidebar.indexOf('VIDEO PLAYER</span>');
        expect(music).toBeGreaterThan(0);
        expect(video).toBeGreaterThan(music);
        expect(sidebar).toContain('class="btn-agent-map btn-video-player" onclick={onOpenVideoPlayer}');
    });

    it('is opened by the page and drawn beside the Music Player', () => {
        expect(page).toContain('onOpenVideoPlayer={() => (showVideoPlayer = true)}');
        expect(page).toContain('<VideoPlayer bind:open={showVideoPlayer} />');
    });

    it('says the player is not built and offers nothing but closing', () => {
        expect(stub).toContain('The Video Player is planned.');
        expect(sidebar).toContain('<span class="agent-map-summary">planned</span>');
        expect(stub).toContain('Nothing here plays or makes video yet.');
        const markup = stub.slice(stub.indexOf('{#if open}'));
        expect(markup.match(/<button/g)?.length).toBe(1);
        expect(markup).toContain('aria-label="Close the Video Player"');
        expect(markup).not.toMatch(/<input|<select|<video/);
    });

    it('points at the ComfyUI tutorial, since agents already make video there', () => {
        expect(stub).toContain('href="https://github.com/mikhashev/dpc-messenger/blob/main/docs/agent/DPC_AGENT_COMFYUI.md"');
        expect(stub).toContain('target="_blank"');
    });
});
