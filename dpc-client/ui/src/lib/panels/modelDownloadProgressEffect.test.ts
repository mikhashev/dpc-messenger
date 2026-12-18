// The download notice's progress effect tracks only the progress event: it writes progressMap and runningModels,
// and when it read them tracked the first progress event re-ran it on its own write until Svelte stopped it
// (effect_update_depth_exceeded, seen live 2026-12-18), so the bar never moved. No mount harness here (vitest
// runs without the Svelte plugin), so the shape is checked in the source.
import { describe, it, expect } from 'vitest';
import panelRaw from './ModelDownloadPanel.svelte?raw';

const panel = panelRaw.replace(/\r\n/g, '\n');

function effectOf(store: string): string {
    const at = panel.indexOf(`const payload = ${store};`);
    expect(at).toBeGreaterThan(-1);
    const start = panel.lastIndexOf('$effect(() => {', at);
    return panel.slice(start, panel.indexOf('\n  });', at));
}

describe('the progress effect', () => {
    it('tracks the event and writes the maps untracked', () => {
        const body = effectOf('$modelDownloadProgress');
        expect(body).toContain('if (payload) untrack(() => recordProgress(payload));');
        expect(body).not.toMatch(/progressMap|runningModels/);
    });

    it('the writes it hands over keep the latest event per download and list the download once', () => {
        const fn = panel.slice(panel.indexOf('function recordProgress('), panel.indexOf('\n  }', panel.indexOf('function recordProgress(')));
        expect(fn).toContain('progressMap = { ...progressMap, [payload.model_name]: payload };');
        expect(fn).toContain('if (!runningModels.includes(payload.model_name)) {');
        expect(panel).toContain("import { untrack } from 'svelte';");
    });

    it('no other effect writes progressMap from a tracked read of it', () => {
        // The completed and failed effects clear their store to null, so their re-run stops at once;
        // this one has no such store and must not read what it writes.
        const effects = panel.split('$effect(() => {').slice(1).map(e => e.slice(0, e.indexOf('\n  });')));
        const writers = effects.filter(e => /progressMap = /.test(e));
        expect(writers).toEqual([]);
    });
});
