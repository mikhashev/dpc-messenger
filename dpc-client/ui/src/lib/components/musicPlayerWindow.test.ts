import { describe, it, expect } from 'vitest';
import player from './music/MusicPlayer.svelte?raw';
import sidebar from './Sidebar.svelte?raw';
import page from '../../routes/+page.svelte?raw';
import service from '../services/music.ts?raw';

// No mount harness: the wiring of the Music Player (ADR-051 D1) is checked in the
// source, the way the other component guards do. Its rules are tested in
// utils/musicPlayer.test.ts.

describe('the Music Player button sits next to AGENTS MAP', () => {
    it('comes right after the AGENTS MAP button, styled like it, behind its own callback', () => {
        const map = sidebar.indexOf('<span class="agent-map-label">AGENTS MAP</span>');
        const music = sidebar.indexOf('<span class="agent-map-label">MUSIC PLAYER</span>');
        expect(map).toBeGreaterThan(0);
        expect(music).toBeGreaterThan(map);
        expect(sidebar).toContain('class="btn-agent-map btn-music-player" onclick={onOpenMusicPlayer}');
        expect(sidebar).toContain('onOpenMusicPlayer?: () => void;');
    });

    it('says what is playing, from the page-level store', () => {
        expect(sidebar).toContain("import { musicButtonSummary, musicPlayback } from '$lib/services/music';");
        expect(sidebar).toContain('<MarqueeText text={$musicButtonSummary} moving={$musicPlayback.playing} />');
    });

    it('shows a long title as a ticker on the button and in the mini bar, not cut off', () => {
        expect(sidebar).toContain("import MarqueeText from './MarqueeText.svelte';");
        expect(player).toContain("import MarqueeText from '../MarqueeText.svelte';");
        expect(player).toMatch(/<span id="music-player-title" class="mini-title"[^>]*>\s*<MarqueeText /);
        expect(sidebar).toContain('.btn-music-player:hover :global(.marquee.run .marquee-inner)');
    });
});

describe('the window is mounted once by the page', () => {
    it('is always in the page, opened and restored by the button', () => {
        expect(page).toContain('<MusicPlayer bind:open={showMusicPlayer} bind:minimised={musicPlayerMinimised} />');
        expect(page).toContain('onOpenMusicPlayer={() => { showMusicPlayer = true; musicPlayerMinimised = false; }}');
        // Not inside a chat branch: it stays mounted while chats switch.
        const mount = page.indexOf('<MusicPlayer ');
        expect(page.indexOf('<AgentMap bind:open={showAgentMap} />')).toBeLessThan(mount);
    });
});

describe('playback outlives the window', () => {
    it('the one audio element is made by the service, never by the window', () => {
        expect(service).toContain('new Audio()');
        expect(player).not.toMatch(/<audio\b/);
        expect(player).not.toContain('new Audio(');
    });

    it('closing the window changes nothing in playback', () => {
        // Review #954: it first lets an open settings card keep a refused edit in view; nothing else but the flag.
        const close = player.match(/function close\(\) \{([\s\S]*?)\n {2}\}/);
        expect(close).not.toBeNull();
        expect(close![1].trim()).toBe('if (!(await settingsClosedFirst())) return;\n    open = false;');
    });
});

describe('the window follows the Agent map pattern', () => {
    it('remembers its box under its own key through windowGeometry', () => {
        expect(player).toContain('loadSavedWindowState(storage(), vp, MUSIC_PLAYER_WINDOW)');
        expect(player).toContain('saveWindowState(storage(), windowState(), MUSIC_PLAYER_WINDOW)');
        expect(player).toContain('const w: WindowState = { rect, minimised };');
    });

    it('minimised, the bar has its own right-edge handle that resizes the width only', () => {
        const mini = player.slice(player.indexOf('<!-- Outside .mp-head'));
        expect(mini).toContain('class="mini-resize-handle"');
        expect(mini).toContain("onpointerdown={(e) => beginGesture(e, 'mini-resize')}");
        // The handle sits after .mp-head closes, so its press never reaches the bar's restore click.
        expect(player.indexOf('class="mini-resize-handle"')).toBeGreaterThan(player.indexOf('<div class="mp-buttons">'));
        expect(player).toContain("if (kind === 'mini-resize') e.stopPropagation();");
        expect(player).toContain('miniWidth = resizeMiniWidth(s, dx, viewport());');
        expect(player).toContain('mini = { x: s.x, y: s.y };');
        expect(player).toMatch(/\.mini-resize-handle \{[^}]*cursor: ew-resize;[^}]*touch-action: none;/);
    });

    it('minimised, a drag moves only the bar, and the bar is drawn at its own corner', () => {
        expect(player).toContain('else if (minimised) mini = moveMiniPlayer(s, dx, dy, viewport());');
        expect(player).toContain("const start = kind === 'mini-resize' || (kind === 'move' && minimised) ? { ...placed.bar } : { ...placed.window };");
        expect(player).toContain('style="left: {shown.x}px; top: {shown.y}px;');
    });

    it('a small viewport is only drawn into: it never rewrites the saved boxes', () => {
        // The drawn boxes are a view of the saved ones (musicPlayerView), redrawn on a resize.
        expect(player).toContain('let placed = $derived(musicPlayerView(windowState(), vp));');
        expect(player).toContain('if (open) vp = viewport();');
        // Nothing on the open, minimise or resize paths writes a clamped box back or saves one.
        expect(player).not.toContain('fitMusicPlayer');
        expect(player).not.toContain('minimiseMusicPlayer');
        expect(player).not.toContain('restoreMusicPlayer');
        expect(player).not.toContain('loadWindowState(');
        expect(player).toContain('apply({ ...loadSavedWindowState(storage(), vp, MUSIC_PLAYER_WINDOW), minimised });');
        const refit = player.match(/function refit\(\) \{([\s\S]*?)\n {2}\}/);
        expect(refit![1]).not.toContain('apply(');
        expect(refit![1]).not.toContain('remember(');
        // Minimising or restoring saves the flag with the boxes as they were.
        expect(player).toContain('if (open) remember();');
        // A drag of the window moves its place only; the saved size stays.
        expect(player).toContain('rect = { ...rect, x: moved.x, y: moved.y };');
    });

    it('a narrow bar hides k / n, shuffle and repeat but keeps restore and close', () => {
        expect(player).toContain('{#if $musicPosition && miniShows.position}');
        expect(player).toContain('{#if miniShows.modes}{@render modeButtons(true)}{/if}');
        const buttons = player.slice(player.indexOf('<div class="mp-buttons">'), player.indexOf('{#if !minimised}'));
        expect(buttons).not.toContain('{#if');
    });

    it('minimised, the header bar is the mini-player: transport, title, k / n, shuffle and repeat', () => {
        const mini = player.slice(player.indexOf('<div class="mini">'), player.indexOf('{:else}', player.indexOf('<div class="mini">')));
        expect(mini).toContain('{@render transport(true)}');
        expect(mini).toContain('{$musicPosition}');
        expect(mini).toContain('{@render modeButtons(true)}');
        expect(mini).toContain('cur?.title');
    });

    it('takes keys only while focus is inside it, and never while typing', () => {
        expect(player).toContain('if (!a || !rootEl.contains(a)) return;');
        expect(player).toContain("if (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return;");
    });

    it('does not use HTML5 drag and drop, which the webview\'s file drop takes on Windows', () => {
        expect(player).not.toMatch(/draggable=|ondragstart|ondrop/);
    });

    it('shows the unavailable sentence from the library state', () => {
        expect(player).toContain("$musicLibrary.status === 'unavailable'");
        expect(player).toContain('{$musicLibrary.message}');
    });
});

describe('the title bar carries a Create button (owner, 2026-12-21)', () => {
    it('sits just left of the settings gear and calls the same openCreate as the controls row', () => {
        const bar = player.indexOf('class="view-btn create-btn"');
        const gear = player.indexOf('onclick={toggleSettings}');
        expect(bar).toBeGreaterThan(0);
        expect(gear).toBeGreaterThan(bar);
        expect(player.slice(bar, gear).split('</button>').length).toBe(2); // only the Create button lies between
        expect(player).toContain('onclick={openCreate}\n            title="Create a new song');
        expect(player).toContain('onclick={openCreate} title="Make a song from your own text">Create</button>');
        expect(player).toContain("function openCreate() {\n    view = 'create';");
        // The one place that sets view = 'create' from a button is the shared handler; no duplicate inline copy.
        expect(player).not.toContain("onclick={() => (view = 'create')}");
    });

    it('shows only in the full window and not while Create is already open', () => {
        expect(player).toContain("{#if !minimised && view !== 'create'}\n          <button\n            type=\"button\"\n            class=\"view-btn create-btn\"");
    });
});
