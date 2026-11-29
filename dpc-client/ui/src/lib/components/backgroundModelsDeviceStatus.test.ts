import { describe, it, expect } from 'vitest';
import src from './BackgroundModelsSettingsEditor.svelte?raw';

// The editor has no component-mount harness (vitest runs in node with no DOM),
// so this reads the markup the way the other source guards do. What is guarded:
// the status line under the embedding-device select — where the model runs right
// now, or that it is not loaded yet — its gate, and the field's hint, word for
// word (THE-AGENT-PROFILE-COPIES-OF-EMBEDDING-DEVICE-STILL-DECIDE-WHILE-THE-FORM-
// SAYS-AUTO: one node-level setting; a profile's copy no longer decides).

const HINT =
    'The embedding model (indexing, Active Recall) for every agent. auto = cuda, then mps, then cpu; ' +
    'any other value is used as is. One setting for the whole node: a profile\'s copy no longer decides. ' +
    'Takes effect at the next backend start — the model loads once per run.';

// The embedding device's own form row: from its select to the next field's.
const row = (() => {
    const start = src.indexOf('id="bm-embedding-device"');
    expect(start).toBeGreaterThan(0);
    return src.slice(start, src.indexOf('id="bm-gliner-device"'));
})();

function spanText(chunk: string, classAttr: string): string {
    const m = chunk.match(new RegExp(`<span class="${classAttr}">([\\s\\S]*?)</span>`));
    expect(m).not.toBeNull();
    return (m![1] as string).replace(/\s+/g, ' ').trim();
}

describe('the embedding device status line', () => {
    it('says where the model runs when the backend knows it', () => {
        expect(row).toContain('Embedding model runs on: {embeddingDeviceInUse}');
    });

    it('says the model is not loaded yet, otherwise', () => {
        const elseBranch = row.slice(row.indexOf('{:else}'));
        expect(spanText(elseBranch, 'field-status')).toBe(
            'Embedding model is not loaded yet; it takes this setting at first use.');
    });

    it('is gated on what the load answered, not on the draft', () => {
        const gate = row.match(/\{#if embeddingDeviceInUse\}[\s\S]*?\{:else\}[\s\S]*?\{\/if\}/);
        expect(gate).not.toBeNull();
        expect(gate![0]).toContain('Embedding model runs on: {embeddingDeviceInUse}');
        expect(gate![0]).toContain('Embedding model is not loaded yet');
        expect(gate![0]).not.toContain('bmDraft');
    });

    it('the load takes the field from the command answer', () => {
        expect(src).toMatch(
            /embeddingDeviceInUse = typeof bm\.embedding_device_in_use === 'string'\s*\?\s*bm\.embedding_device_in_use\s*:\s*null;/);
    });
});

describe('the embedding device hint', () => {
    it('is the card wording, word for word', () => {
        expect(spanText(row, 'field-hint')).toBe(HINT);
    });
});
