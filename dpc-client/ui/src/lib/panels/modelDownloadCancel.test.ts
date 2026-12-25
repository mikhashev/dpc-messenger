// A download DPC fetches itself can be cancelled from the UI (Mike, team chat 795-796): the dialog's footer and the
// running notice show Cancel only when the backend said the download can stop. No mount harness here (vitest runs
// without the Svelte plugin), so the markup is checked in the source and the service call by a stub.
import { describe, it, expect, vi } from 'vitest';
import panelRaw from './ModelDownloadPanel.svelte?raw';
import coreRaw from '../coreService.ts?raw';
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
        expect(footer).toContain("on:click={handleCancelDownload}>{cancelling ? 'Cancelling…' : 'Cancel'}</button>");
        expect(dialog).toContain("dispatch('cancel');");
        expect(dialog).toContain('export let cancellable: boolean = false;');
    });

    it('a dialog that is not told it is cancellable shows no Cancel (the default is false)', () => {
        expect(dialog).toMatch(/export let cancellable: boolean = false;/);
    });
});

describe('the running notice', () => {
    it('has a Cancel link beside Show only when that download is cancellable', () => {
        expect(panel).toContain('{#if cancellableMap[name]}<button type="button" class="notice-link" data-cancel-download disabled={!!cancellingMap[name]} onclick={() => handleCancel(name)}>{cancellingMap[name] ? \'Cancelling…\' : \'Cancel\'}</button>{/if}');
        expect(panel.indexOf('data-cancel-download')).toBeLessThan(panel.indexOf('showDownload(name)}>Show'));
    });

    it('the dialog gets the flag of the download it shows, and its cancel goes to the same handler', () => {
        expect(panel).toContain('cancellable={current ? !!cancellableMap[current.model_name] : false}');
        expect(panel).toContain('on:cancel={() => current && handleCancel(current.model_name)}');
    });

    it('a cancelled event closes the dialog and the failed effect still refreshes the status', () => {
        const at = panel.indexOf('const payload = $modelDownloadFailed;');
        const body = panel.slice(at, panel.indexOf('\n  });', at));
        expect(body).toMatch(/if \(payload\.cancelled\) \{[\s\S]{0,400}if \(current\?\.model_name === payload\.model_name\) \{/);
        expect(body).toContain('showModelDownloadDialog = false;');
        expect(body).toContain('refreshStatus();');
        expect(body).not.toMatch(/cancellableMap/);
    });
});

describe('Cancel is pressed once', () => {
    it('both buttons are type=button, disabled and read "Cancelling…" from the press', () => {
        expect(dialog).toContain('<button type="button" class="btn-cancel" data-cancel-download disabled={cancelling}');
        expect(panel).toContain('<button type="button" class="notice-link" data-cancel-download disabled={!!cancellingMap[name]}');
        expect(panel).toContain('cancelling={current ? !!cancellingMap[current.model_name] : false}');
    });

    it('a second press is ignored, and a "cancelled: false" answer or an error frees the button', () => {
        const at = panel.indexOf('async function handleCancel');
        const body = panel.slice(at, panel.indexOf('\n  }\n', at));
        expect(body).toContain('if (cancellingMap[modelName]) return;');
        expect(body.indexOf('cancellingMap = {')).toBeLessThan(body.indexOf('await cancelModelDownload'));
        expect(body.match(/clearCancelling\(modelName\)/g)).toHaveLength(3);   // no answer, refusal and error
    });

    it('the end of the download (finishRunning, called by the failed event) clears it too', () => {
        const at = panel.indexOf('function finishRunning');
        expect(panel.slice(at, panel.indexOf('\n  }\n', at))).toContain('cancellingMap = rest2;');
    });
});

describe('Cancel survives a reconnect', () => {
    it('refreshStatus fills cancellableMap for every downloading entry, not only an unlisted one', () => {
        const at = panel.indexOf('async function refreshStatus');
        const body = panel.slice(at, panel.indexOf('} catch', at));
        const fill = body.indexOf("entry.state === 'downloading' && entry.cancellable && !cancellableMap[name]");
        const listed = body.indexOf("entry.state === 'downloading' && !runningModels.includes(name)");
        expect(fill).toBeGreaterThan(-1);
        expect(fill).toBeLessThan(listed);
        // the fill is not inside the unlisted-only branch
        expect(body.slice(listed)).not.toContain('cancellableMap = {');
    });
});

describe('a cancelled failure is logged as info', () => {
    it('coreService does not console.error a failed event with cancelled: true', () => {
        const core = coreRaw.replace(/\r\n/g, '\n');
        const at = core.indexOf('message.event === "model_download_failed"');
        const body = core.slice(at, core.indexOf('modelDownloadFailed.set', at));
        expect(body).toContain('if (message.payload?.cancelled) console.info(');
        expect(body).toContain('else console.error("Model download failed:"');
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

// Anti, team chat 819: with the socket down, sendCommand answers nothing, and the button stayed on «Cancelling…».
describe('a Cancel the backend never heard', () => {
    it('brings the button back when there is no answer, as when the answer is cancelled false', () => {
        const fn = panel.slice(panel.indexOf('async function handleCancel('), panel.indexOf('\n  }\n', panel.indexOf('async function handleCancel(')));
        expect(fn).toContain('if (!answer) clearCancelling(modelName);');
        expect(fn).toMatch(/else if \(answer\.cancelled === false\) \{[\s\S]*clearCancelling\(modelName\);/);
    });
});

// Mike, 2026-12-19: after a Cancel, the ask-again notice of that download hung on with a paragraph of purpose.
describe('the ask-again notice after a Cancel', () => {
    it('a cancelled download goes quiet for the session, and every ask-again notice can be closed', () => {
        expect(panel).toMatch(/if \(payload\.cancelled\) \{[\s\S]{0,400}quietModels = \[/);
        expect(panel).toContain('!quietModels.includes(name) &&');
        expect(panel).toMatch(/onclick=\{\(\) => \{ quietModels = \[\.\.\.quietModels, name\]; \}\}>✕<\/button>/);
    });

    it('a named package says its name and not its purpose paragraph', () => {
        expect(panel).toMatch(/\{:else if entry\.display_name\}[\s\S]{0,200}<strong>\{shownName\(name\)\}<\/strong> not downloaded/);
    });
});
