// A download DPC fetches itself can be cancelled from the UI (Mike, team chat 795-796): the dialog's footer and the
// running notice show Cancel only when the backend said the download can stop. No mount harness here (vitest runs
// without the Svelte plugin), so the markup is checked in the source and the service call by a stub.
import { describe, it, expect, vi } from 'vitest';
import panelRaw from './ModelDownloadPanel.svelte?raw';
import dialogRaw from '../components/ModelDownloadDialog.svelte?raw';
import { cancelModelDownload } from '../services/modelDownload';
import { modelDownloadFailedToast } from '../utils/modelDownloadFailedToast';

const panel = panelRaw.replace(/\r\n/g, '\n');
const dialog = dialogRaw.replace(/\r\n/g, '\n');

describe('the dialog footer', () => {
    it('shows Cancel left of Hide only while downloading and cancellable', () => {
        const footer = dialog.slice(dialog.indexOf('<div class="modal-footer">'));
        const cancel = footer.indexOf('{#if cancellable}');
        const hide = footer.indexOf('>Hide</button>');
        expect(cancel).toBeGreaterThan(footer.indexOf('{#if downloading}'));
        expect(cancel).toBeLessThan(hide);
        expect(footer).toContain("on:click={handleCancelDownload}>Cancel</button>");
        expect(dialog).toContain("dispatch('cancel');");
        expect(dialog).toContain('export let cancellable: boolean = false;');
    });

    it('a dialog that is not told it is cancellable shows no Cancel (the default is false)', () => {
        expect(dialog).toMatch(/export let cancellable: boolean = false;/);
    });
});

describe('the running notice', () => {
    it('has a Cancel link beside Show only when that download is cancellable', () => {
        expect(panel).toContain('{#if cancellableMap[name]}<button class="notice-link" data-cancel-download onclick={() => handleCancel(name)}>Cancel</button>{/if}');
        expect(panel.indexOf('data-cancel-download')).toBeLessThan(panel.indexOf('showDownload(name)}>Show'));
    });

    it('the dialog gets the flag of the download it shows, and its cancel goes to the same handler', () => {
        expect(panel).toContain('cancellable={current ? !!cancellableMap[current.model_name] : false}');
        expect(panel).toContain('on:cancel={() => current && handleCancel(current.model_name)}');
    });

    it('a cancelled event closes the dialog and the failed effect still refreshes the status', () => {
        const at = panel.indexOf('const payload = $modelDownloadFailed;');
        const body = panel.slice(at, panel.indexOf('\n  });', at));
        expect(body).toContain('if (payload.cancelled && current?.model_name === payload.model_name) {');
        expect(body).toContain('showModelDownloadDialog = false;');
        expect(body).toContain('refreshStatus();');
        expect(body).not.toMatch(/cancellableMap/);
    });
});

describe('cancelModelDownload', () => {
    it('sends cancel_model_download with the model name and returns the answer', async () => {
        const send = vi.fn().mockResolvedValue({ status: 'success', cancelled: true });
        expect(await cancelModelDownload('yue2-models', send)).toEqual({ status: 'success', cancelled: true });
        expect(send).toHaveBeenCalledWith('cancel_model_download', { model_name: 'yue2-models' });
    });

    it('passes a refusal through (nothing running)', async () => {
        const send = vi.fn().mockResolvedValue({ status: 'success', cancelled: false, reason: 'nothing' });
        expect((await cancelModelDownload('other', send)).cancelled).toBe(false);
    });
});

describe('the failed toast for a cancel', () => {
    it('is a calm info line, not an error', () => {
        const toast = modelDownloadFailedToast({ model_name: 'm', error: 'Cancelled by the person', cancelled: true }, 'Music models');
        expect(toast.type).toBe('info');
        expect(toast.message).not.toContain('❌');
        expect(toast.message).toContain('Music models');
    });

    it('a failure beside it is still an error', () => {
        expect(modelDownloadFailedToast({ model_name: 'm', error: 'boom' }, 'M').type).toBe('error');
    });
});
