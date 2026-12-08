import { describe, it, expect, afterEach } from 'vitest';
import { setLogSender, clearLogSender, logAction, formatActionLine } from '../logger';

const componentSources = import.meta.glob('/src/lib/components/**/*.svelte', {
    query: '?raw',
    import: 'default',
    eager: true,
}) as Record<string, string>;

function sourceOf(suffix: string): string {
    const match = Object.entries(componentSources).find(([path]) => path.endsWith(suffix));
    if (!match) {
        throw new Error(`Missing component source for suffix: ${suffix}`);
    }
    return match[1];
}

describe('local-only UI state controls logAction audit', () => {
    afterEach(() => clearLogSender());

    it('wires logAction to markdown toggle, notification permission, music preferences, and voice recording', () => {
        const sessionControls = sourceOf('/SessionControls.svelte');
        expect(sessionControls).toContain("logAction('toggle_markdown'");

        const firewallEditor = sourceOf('/FirewallEditor.svelte');
        expect(firewallEditor).toContain("logAction('request_notification_permission'");

        const musicPlayer = sourceOf('/music/MusicPlayer.svelte');
        expect(musicPlayer).toContain("logAction('music_shuffle'");
        expect(musicPlayer).toContain("logAction('music_repeat'");
        expect(musicPlayer).toContain("logAction('music_volume'");

        // Neighbor: continuous volume slider drag handler must NOT emit logAction lines
        const onVolStart = musicPlayer.indexOf('function onVolume(');
        const onVolEnd = musicPlayer.indexOf('function onVolumeEnd(');
        expect(onVolStart).toBeGreaterThan(-1);
        expect(onVolEnd).toBeGreaterThan(onVolStart);
        expect(musicPlayer.slice(onVolStart, onVolEnd)).not.toContain('logAction');

        const voiceRecorder = sourceOf('/VoiceRecorder.svelte');
        expect(voiceRecorder).toContain("logAction('voice_record_start'");
        expect(voiceRecorder).toContain("logAction('voice_record_stop'");
        expect(voiceRecorder).toContain("logAction('voice_record_cancel'");
    });

    it('formats pointer, keyboard, and programmatic UIAction lines cleanly under UIAction context', () => {
        const entries: Array<{ level: string; context: string; message: string }> = [];
        setLogSender((level, context, message) => entries.push({ level, context, message }));

        logAction('toggle_markdown', 'enabled', 'pointer');
        logAction('music_repeat', 'all', 'keyboard');
        logAction('voice_record_stop', 'browser\nmax', 'programmatic', 'max_duration');

        expect(entries).toHaveLength(3);
        expect(entries.every((e) => e.level === 'info' && e.context === 'UIAction')).toBe(true);
        expect(entries[0].message).toContain('control=toggle_markdown target=enabled event=pointer');
        expect(entries[1].message).toContain('control=music_repeat target=all event=keyboard');
        expect(entries[2].message).toContain('control=voice_record_stop target=browser_max event=programmatic');
        expect(entries[2].message).toContain('note=max_duration');

        const formatted = formatActionLine('req\nperm', 'os notifications', 'pointer', 'granted');
        expect(formatted).not.toContain('\n');
        expect(formatted).toContain('control=req_perm target=os_notifications event=pointer');
        expect(formatted).toContain('note=granted');
    });
});
