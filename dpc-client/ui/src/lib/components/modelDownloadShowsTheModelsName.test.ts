// The consent dialog and the download notices name a music download by its model ("YuE2 3B (Q8_0) for
// audio.cpp"), not by its key (`audiocpp-yue2-stock-models`), and the dialog says where the files come from
// (Mike's call, team chat 742). The key stays what the events, the status and the decline carry.
import { describe, it, expect } from 'vitest';
import dialogRaw from './ModelDownloadDialog.svelte?raw';
import panelRaw from '../panels/ModelDownloadPanel.svelte?raw';
import { completedToastText } from '../utils/strataModelDownload';
import { modelDownloadFailedToast } from '../utils/modelDownloadFailedToast';

const lf = (s: string) => s.replace(/\r\n/g, '\n');
const dialog = lf(dialogRaw), panel = lf(panelRaw);
const KEY = 'audiocpp-yue2-stock-models';
const NAME = 'YuE2 3B (Q8_0) for audio.cpp';

describe('the dialog', () => {
    it('shows the name in place of the key, and the key when no name is stated', () => {
        expect(dialog).toContain("export let displayName: string = '';");
        expect(dialog).toContain('$: shownName = displayName || modelName;');
        expect(dialog).toContain("<h2 id=\"dialog-title\">{downloading ? 'Downloading' : 'Download'} {shownName}</h2>");
    });

    it('the source heads the folded file list, or stands alone when no files are listed', () => {
        expect(dialog).toContain('$: filesLine = filesHeading(missingFiles, source);');
        expect(dialog).toMatch(/\{#if filesLine\}\s*<details class="files" data-download-files>\s*<summary>\{filesLine\}<\/summary>/);
        expect(dialog).toMatch(/\{:else if source\}\s*<p class="caption">From \{source\}<\/p>/);
    });
});

describe('the panel', () => {
    it('passes both fields from the request', () => {
        expect(panel).toContain("displayName={current?.display_name || ''}");
        expect(panel).toContain("source={current?.source || ''}");
    });

    it('names the download in the progress and the not-downloaded notices, from the request or the status', () => {
        expect(panel).toContain('return rememberedInfo[modelName]?.display_name || statusMap[modelName]?.display_name || modelName;');
        expect(panel).toContain('<span class="notice-text"><strong>{shownName(name)}</strong></span>');
        expect(panel).toContain('is off: <strong>{shownName(name)}</strong> not downloaded');
        expect(panel).not.toContain('<strong>{name}</strong>');
    });

    it('names it in the toasts', () => {
        expect(panel).toContain('modelDownloadFailedToast(payload, shownName(payload.model_name))');
        expect(panel).toContain('display_name: shownName(payload.model_name) },');
    });
});

describe('the toasts', () => {
    it('the completed toast names the model, else the key', () => {
        expect(completedToastText({ purpose: 'Making songs', display_name: NAME }, { model_name: KEY }))
            .toBe(`✅ ${NAME} downloaded. Making songs is now available.`);
        expect(completedToastText({ purpose: '', display_name: null }, { model_name: KEY }))
            .toBe(`✅ ${KEY} downloaded. It is now available.`);
        expect(completedToastText({ purpose: 'making songs. It is downloaded once', display_name: NAME }, { model_name: KEY }))
            .toBe(`✅ ${NAME} downloaded. It is now available.`);
        expect(completedToastText(undefined, { model_name: KEY })).toBe(`✅ ${KEY} downloaded. It is now available.`);
    });

    it('the failed toast names the model, else the key', () => {
        expect(modelDownloadFailedToast({ model_name: KEY, error: 'sha256 mismatch' }, NAME).message)
            .toBe(`❌ ${NAME} download failed: sha256 mismatch`);
        expect(modelDownloadFailedToast({ model_name: KEY, error: 'x' }, '').message).toBe(`❌ ${KEY} download failed: x`);
        expect(modelDownloadFailedToast({ model_name: KEY, error: 'x' }).message).toBe(`❌ ${KEY} download failed: x`);
    });
});
