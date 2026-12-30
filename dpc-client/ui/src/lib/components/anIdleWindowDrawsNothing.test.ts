/**
 * An animation that never ends makes the window draw on every frame, and on Linux that holds the
 * GPU while nobody touches the window (DPC Project, 2026-12-30). So an endless one is allowed only
 * where it stands for work that is running and goes away with it.
 */
import { describe, it, expect } from 'vitest';
import marquee from './MarqueeText.svelte?raw';
import sidebar from './Sidebar.svelte?raw';
import player from './music/MusicPlayer.svelte?raw';
import wave from './music/MusicWaveform.svelte?raw';

const sources = import.meta.glob(['../../**/*.svelte', '../../**/*.css'], { query: '?raw', import: 'default', eager: true }) as Record<string, string>;

/** file -> the endless animations in it. */
const WHILE_WORK_RUNS: Record<string, string[]> = {
    'AgentProgressCollapsible.svelte': ['spin', 'spin'], // the agent's turn
    'ChatMessageList.svelte': ['vl-spin'], // a picture is being described
    'FileTransferUI.svelte': ['spin'], // a transfer or a transcription
    'InstructionsEditor.svelte': ['wizard-spin'], // the wizard waits for the model
    'MarqueeText.svelte': ['marquee-run'], // a title that does not fit, while the track plays
    'ModelDownloadDialog.svelte': ['slide'],
    'ModelDownloadPanel.svelte': ['notice-slide'],
    'MusicPlayer.svelte': ['export-spin'],
    'MusicWaveform.svelte': ['wf-pulse'], // the waveform is being read
    'SessionControls.svelte': ['pulse'], // End Session & Save is extracting
    'VoiceRecorder.svelte': ['pulse'], // a recording is on
};

function endless(source: string): string[] {
    const css = source.replace(/\/\*[\s\S]*?\*\//g, '').replace(/<script[\s\S]*?<\/script>/g, '');
    return Array.from(css.matchAll(/animation(?:-name)?\s*:\s*([\w-]+)[^;}]*\binfinite\b/g), (m) => m[1]);
}

describe('an idle window draws nothing', () => {
    it('has endless animations only where work runs', () => {
        const found: Record<string, string[]> = {};
        for (const [path, source] of Object.entries(sources)) {
            const names = endless(source);
            if (names.length) found[path.split('/').pop()!] = names;
        }
        expect(found).toEqual(WHILE_WORK_RUNS);
    });

    it('the look finds one in either way of writing it, and none in a comment', () => {
        expect(endless('.a { animation: x 2s infinite; }')).toEqual(['x']);
        expect(endless('.a{animation:x 2s ease-in-out infinite alternate}')).toEqual(['x']);
        expect(endless('.a { animation: x 2s; } /* animation: y 1s infinite; */')).toEqual([]);
    });

    it('a title runs only while the track plays', () => {
        expect(marquee).toContain('class:run={moving && overflow > 0}');
        expect(sidebar).toContain('moving={$musicPlayback.playing}');
        expect(player).toContain('moving={p.playing}');
    });

    it('a download bar moves by a transform, not by the layout', () => {
        for (const name of ['ModelDownloadDialog.svelte', 'ModelDownloadPanel.svelte']) {
            const source = Object.entries(sources).find(([p]) => p.endsWith(`/${name}`))![1];
            expect(source.match(/@keyframes [\w-]*slide \{[^@]*?\n  \}/)![0]).not.toContain('margin');
        }
    });

    it('the ruler and the overview keep their surface between frames', () => {
        const draws = wave.slice(wave.indexOf('function drawRuler()'), wave.indexOf('function drawSpectrogram('));
        expect(draws).not.toMatch(/\bc\.(width|height) =/);
        expect(draws.match(/clearedContext\(/g)).toHaveLength(2);
        expect(wave).toContain('if (c.width !== w) c.width = w;');
    });
});
