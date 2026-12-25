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

// The started effect had the same shape: it read runningModels tracked and wrote it, so the end of a download
// (finishRunning) re-ran it with the old event and put the download back as a notice stuck on «Starting…», and
// a failed one turned its dialog back to «Downloading» with no Retry (Anti, team chat 759).
describe('the started effect', () => {
    it('tracks the event and hands the writes over untracked', () => {
        const body = effectOf('$modelDownloadStarted');
        expect(body).toContain('if (payload) untrack(() => recordStarted(payload.model_name, !!payload.cancellable));');
        expect(body).not.toMatch(/runningModels|isDownloadingModel/);
    });

    it('turns the open dialog to its progress only for its own download', () => {
        const fn = panel.slice(panel.indexOf('function recordStarted('), panel.indexOf('\n  }', panel.indexOf('function recordStarted(')));
        expect(fn).toContain('if (current?.model_name === modelName) isDownloadingModel = true;');
    });

    it('the end of a download clears its started event, so nothing replays it', () => {
        for (const store of ['$modelDownloadCompleted', '$modelDownloadFailed']) {
            const body = effectOf(store);
            expect(body).toContain('clearStarted(payload.model_name);');
            expect(body).toContain('if (current?.model_name === payload.model_name) isDownloadingModel = false;');
        }
    });

    it('no effect writes runningModels from a tracked read of it', () => {
        const effects = panel.split('$effect(() => {').slice(1).map(e => e.slice(0, e.indexOf('\n  });')));
        expect(effects.filter(e => /runningModels = /.test(e))).toEqual([]);
    });
});

// Download on an ask-again notice used the request this UI remembered, so after a reload it did nothing, and
// in the same session it offered the size of before (Anti, team chat 759): the backend asks again instead.
describe('Download on an ask-again notice', () => {
    const fn = () => panel.slice(panel.indexOf('async function handleAskAgain('), panel.indexOf('\n  }\n', panel.indexOf('async function handleAskAgain(')));

    it('asks the backend for a missing model as for a declined one', () => {
        expect(fn()).toContain('await resetModelDownloadDecline(modelName, sendCommand)');
        expect(fn()).not.toContain("state === 'declined'");
        expect(panel).toContain('onclick={() => handleAskAgain(name)}>');
    });

    it('falls back to the remembered request only when the backend asked nothing and it is still missing', () => {
        expect(fn()).toMatch(/if \(!reAsked && payload && statusMap\[modelName\]\?\.state === 'missing'/);
    });
});
