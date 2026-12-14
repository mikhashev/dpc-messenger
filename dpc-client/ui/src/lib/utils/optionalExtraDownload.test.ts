import { describe, it, expect } from 'vitest';
import {
    OPTIONAL_EXTRA_LINE,
    isOptionalExtraDownload,
    noticeAfterInstallAnswer,
    noticeForFailedEvent,
    noticeForFailedExtraInstall,
    noticeForAskAgain,
    noticeForMissingExtra,
    optionalExtraLine,
    restartText,
} from './optionalExtraDownload';
import { completedToastText } from './strataModelDownload';
import panelRaw from '../panels/ModelDownloadPanel.svelte?raw';
import dialogRaw from '../components/ModelDownloadDialog.svelte?raw';
import serviceRaw from '../services/modelDownload.ts?raw';

const VM = 'uv sync --extra voice-memory --inexact';
const NER = 'uv sync --extra graph-ner --inexact';
const lf = (s: string) => s.replace(/\r\n/g, '\n');
const panel = lf(panelRaw), dialog = lf(dialogRaw), service = lf(serviceRaw);

describe('which downloads are optional extras', () => {
    it.each(['voice-memory', 'graph-ner'])('%s is one', (name) => {
        expect(isOptionalExtraDownload(name)).toBe(true);
        expect(optionalExtraLine(name)).toBe(OPTIONAL_EXTRA_LINE);
    });

    it.each(['BAAI/bge-m3', 'yue2-models', 'strata-model', 'browser', '', null, undefined])('%s is not', (name) => {
        expect(isOptionalExtraDownload(name as string)).toBe(false);
        expect(optionalExtraLine((name ?? '') as string)).toBeNull();
    });

    it('the dialog line says it needs a restart', () => {
        expect(OPTIONAL_EXTRA_LINE).toContain('Restart DPC');
    });
});

describe('the notice a missing extra opens', () => {
    it('voice-memory: what is off, Install offered, the command kept', () => {
        const n = noticeForMissingExtra({ model_name: 'BAAI/bge-m3', error: 'x', extra: 'voice-memory', command: VM });
        expect(n).toEqual({
            extra: 'voice-memory', command: VM, installable: true, reason: null,
            text: 'Agent memory search and local voice transcription are off: the voice-memory extra is not installed.',
        });
    });

    it('graph-ner gets its own words and command', () => {
        const n = noticeForMissingExtra({ model_name: 'urchade/gliner_multi-v2.1', error: 'x', extra: 'graph-ner', command: NER });
        expect(n?.extra).toBe('graph-ner');
        expect(n?.command).toBe(NER);
        expect(n?.text).toContain('GLiNER');
    });

    it('a real failure opens no notice', () => {
        expect(noticeForMissingExtra({ model_name: 'BAAI/bge-m3', error: 'HTTP 500' })).toBeNull();
    });

    it('an extra without its command opens no notice', () => {
        expect(noticeForMissingExtra({ model_name: 'BAAI/bge-m3', error: 'x', extra: 'voice-memory' })).toBeNull();
    });
});

describe('the notice after the Install press', () => {
    const notice = noticeForMissingExtra({ model_name: 'BAAI/bge-m3', error: 'x', extra: 'voice-memory', command: VM })!;

    it('goes away when the dialog was raised', () => {
        expect(noticeAfterInstallAnswer(notice, { status: 'success', asked: true, installed: false })).toBeNull();
    });

    it('says restart when the extra is already installed, and offers no second Install', () => {
        const n = noticeAfterInstallAnswer(notice, {
            status: 'success', asked: false, installed: true,
            message: 'the voice-memory extra is installed; if its features are still off, restart DPC to turn them on',
        });
        expect(n?.installable).toBe(false);
        expect(n?.text).toContain('restart DPC');
    });

    it.each([
        ['uv_missing', 'uv is not found (neither UV nor PATH names it), so DPC cannot add the extra itself'],
        ['would_replace', 'adding voice-memory would replace 1 installed package(s) (idna); stop DPC'],
        ['not_this_environment', 'DPC is not running from a source checkout with uv.lock'],
    ])('a refusal (%s) keeps the reason and the terminal command, without Install', (code, message) => {
        const n = noticeAfterInstallAnswer(notice, { status: 'error', code, message, command: VM });
        expect(n).toMatchObject({ installable: false, reason: message, command: VM, text: notice.text });
    });

    it('no answer at all keeps the command and says to use the terminal', () => {
        const n = noticeAfterInstallAnswer(notice, null);
        expect(n?.installable).toBe(false);
        expect(n?.command).toBe(VM);
        expect(n?.reason).toContain('terminal');
    });

    it('no answer keeps the notice text, and a notice with no text gets one', () => {
        expect(noticeAfterInstallAnswer(notice, null)?.text).toBe(notice.text);
        const bare = { extra: 'graph-ner', command: '', text: '', installable: true, reason: null };
        expect(noticeAfterInstallAnswer(bare, null)?.text).toBe('The graph-ner extra is not installed.');
    });
});

describe('an ask-again press keeps what the screen already says', () => {
    const shown = noticeForMissingExtra({ model_name: 'BAAI/bge-m3', error: 'x', extra: 'voice-memory', command: VM })!;

    it('starts from the notice on screen for that extra, text and command', () => {
        expect(noticeForAskAgain('voice-memory', [shown])).toBe(shown);
        const n = noticeAfterInstallAnswer(noticeForAskAgain('voice-memory', [shown]), null);
        expect(n).toMatchObject({ text: shown.text, command: VM });
    });

    it('a notice for another extra is not borrowed', () => {
        const n = noticeForAskAgain('graph-ner', [shown]);
        expect(n.extra).toBe('graph-ner');
        expect(n.command).toBe('');
        expect(n.text).toBe('The graph-ner extra is not installed.');
    });

    it('with no notice at all the text is still there when the press fails', () => {
        expect(noticeAfterInstallAnswer(noticeForAskAgain('voice-memory', []), null)?.text)
            .toBe('The voice-memory extra is not installed.');
    });
});

describe('a failed install of an extra offers it again', () => {
    const failed = {
        model_name: 'voice-memory',
        error: `uv did not install voice-memory (exit 2): error: network unreachable; install again, or from dpc-client/core run: ${VM}`,
        command: VM,
    };

    it('opens a notice with Install again, uv\'s reason and the command', () => {
        expect(noticeForFailedExtraInstall(failed)).toEqual({
            extra: 'voice-memory', command: VM, installable: true, reason: failed.error,
            text: 'Installing the voice-memory extra did not finish.',
        });
    });

    it('graph-ner too, with its own command', () => {
        const n = noticeForFailedExtraInstall({ model_name: 'graph-ner', error: 'not enough free disk space', command: NER });
        expect(n?.command).toBe(NER);
        expect(n?.installable).toBe(true);
    });

    it('a failure without a command still offers Install, with no Copy command', () => {
        expect(noticeForFailedExtraInstall({ model_name: 'graph-ner', error: 'x' })?.command).toBe('');
    });

    it('a model download failure stays a toast', () => {
        expect(noticeForFailedExtraInstall({ model_name: 'BAAI/bge-m3', error: 'HTTP 500' })).toBeNull();
        expect(noticeForFailedEvent({ model_name: 'BAAI/bge-m3', error: 'HTTP 500' })).toBeNull();
    });

    it('the whole path: missing, Install pressed, dialog, failed, offered again, pressed, refused', () => {
        const missing = noticeForFailedEvent({ model_name: 'BAAI/bge-m3', error: 'x', extra: 'voice-memory', command: VM })!;
        expect(missing.installable).toBe(true);
        expect(noticeAfterInstallAnswer(missing, { status: 'success', asked: true })).toBeNull();
        const again = noticeForFailedEvent(failed)!;
        expect(again).toMatchObject({ extra: 'voice-memory', installable: true, command: VM });
        const refused = noticeAfterInstallAnswer(again, {
            status: 'error', code: 'would_replace', message: 'adding voice-memory would replace 1 installed package(s)',
            command: VM,
        });
        expect(refused).toMatchObject({ installable: false, command: VM });
    });
});

describe('the end of an extra install asks for a restart', () => {
    it.each(['voice-memory', 'graph-ner'])('%s', (name) => {
        expect(restartText(name)).toBe(`The ${name} extra is installed. Restart DPC to turn it on.`);
        expect(completedToastText(undefined, { model_name: name })).toContain('Restart DPC');
    });

    it('a model download still says downloaded', () => {
        expect(completedToastText({ purpose: 'Memory search' }, { model_name: 'BAAI/bge-m3' }))
            .toBe('✅ BAAI/bge-m3 downloaded. Memory search is now available.');
    });
});

describe('the wiring (checked in the source; no mount harness)', () => {
    it('the service sends install_optional_extra with the extra', () => {
        expect(service).toContain("sendCmd('install_optional_extra', { extra })");
    });

    it('the panel opens the notice from a failed event, Installs through the command and keeps a restart notice', () => {
        expect(panel).toContain('const notice = noticeForFailedEvent(payload);');
        expect(panel).toContain('extraNotices = [...extraNotices.filter((n) => n.extra !== notice.extra), notice];');
        expect(panel).toContain('answer = await installOptionalExtra(notice.extra, sendCommand);');
        expect(panel).toContain('onclick={() => handleInstallExtra(notice)}>');
        // one press at a time: the button is disabled and a second call returns at once
        expect(panel).toContain('disabled={installingExtras.includes(notice.extra)}');
        expect(panel).toContain('if (installingExtras.includes(notice.extra)) return;');
        expect(panel).toContain('handleInstallExtra(noticeForAskAgain(modelName, extraNotices));');
        expect(panel).toMatch(/\{#each restartNeeded as extra \(extra\)\}[\s\S]*\{restartText\(extra\)\}/);
        expect(panel).not.toContain('uv sync --extra');
    });

    it('the dialog shows the install line for an extra', () => {
        expect(dialog).toContain('$: extraInstallLine = optionalExtraLine(modelName);');
        expect(dialog).toMatch(/\{#if extraInstallLine\}\s*<p class="space-warning" data-extra-install-line>\{extraInstallLine\}<\/p>/);
    });
});
