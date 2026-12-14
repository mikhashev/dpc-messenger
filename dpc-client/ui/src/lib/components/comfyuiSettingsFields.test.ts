import { describe, it, expect } from 'vitest';
import src from './BackgroundModelsSettingsEditor.svelte?raw';
import {
    COMFYUI_DEFAULT_API_URL,
    parseComfyuiApiUrl,
    parseComfyuiExtraArgs,
    parseComfyuiInstall,
    parseIdleSeconds,
} from '../utils/backgroundModels';

// Mike, DPC Project #173 and #182: this node's ComfyUI address is set in the UI and mirrored in
// config.ini ([comfyui] api_url), beside how often DPC reads its queue and the idle unload.
describe('the ComfyUI section of the Background Models window', () => {
    it('loads and saves the three [comfyui] keys through their own commands', () => {
        expect(src).toContain("sendCommand('get_comfyui_config', {})");
        expect(src).toContain("sendCommand('save_comfyui_config', {");
        expect(src).toContain('api_url: parsedUrl.value');
        expect(src).toContain('queue_poll_s: parsedPoll.value');
        expect(src).toContain('idle_unload_s: parsedIdleUnload.value');
    });

    it('labels each field and says what it does', () => {
        expect(src).toContain('for="comfyui-api-url">ComfyUI address</label>');
        expect(src).toContain('bind:value={comfyDraft.api_url}');
        expect(src).toContain('DPC_COMFYUI_API_URL overrides it');
        expect(src).toContain("for=\"comfyui-queue-poll-s\">Read ComfyUI's queue every N s (0 = never)</label>");
        expect(src).toContain('instead of\n              through DPC still load onto the card');
        expect(src).toContain("for=\"comfyui-idle-unload-s\">Unload ComfyUI's models after N s idle (0 = never)</label>");
    });

    // ADR-057 D1, slice S1: the ComfyUI DPC starts itself, from this folder with this Python.
    it('loads and saves the three install keys in the same payload', () => {
        expect(src).toContain('install_dir: textOf(comfy.install_dir)');
        expect(src).toContain('python: textOf(comfy.python)');
        expect(src).toContain('extra_args: textOf(comfy.extra_args)');
        expect(src).toContain('install_dir: parsedInstall.install_dir');
        expect(src).toContain('python: parsedInstall.python');
        expect(src).toContain('extra_args: parsedExtraArgs.value');
    });

    it('checks extra_args before sending and stops on its error', () => {
        expect(src).toContain('const parsedExtraArgs = parseComfyuiExtraArgs(comfyDraft.extra_args);');
        expect(src).toContain('comfyError = parsedExtraArgs.error;');
    });

    it('checks that the folder and its Python come together before sending', () => {
        expect(src).toContain('const parsedInstall = parseComfyuiInstall(comfyDraft.install_dir, comfyDraft.python);');
        expect(src).toContain('comfyError = parsedInstall.error;');
    });

    it('labels the install fields in plain words and says the folder and its Python go together', () => {
        expect(src).toContain('for="comfyui-install-dir">ComfyUI folder</label>');
        expect(src).toContain('bind:value={comfyDraft.install_dir}');
        expect(src).toContain('for="comfyui-python">Python for ComfyUI</label>');
        expect(src).toContain('bind:value={comfyDraft.python}');
        expect(src).toContain('for="comfyui-extra-args">Extra start options</label>');
        expect(src).toContain('bind:value={comfyDraft.extra_args}');
        expect(src).toContain('DPC starts it\n              from this folder with the Python below, and stops it after the idle time above.');
        expect(src).toContain('Not --listen or --port: DPC sets both from the address above.');
        expect(src).toContain('Fill in both this and the Python below, or leave both empty');
        expect(src).toContain('Needed together with the ComfyUI folder above.');
        // The Python field alone never says that leaving it empty is a choice of its own.
        expect(src).not.toContain('Empty = DPC does not start ComfyUI.');
    });
});

describe('parseComfyuiInstall', () => {
    it('takes both set or both empty, trimmed', () => {
        expect(parseComfyuiInstall(' C:\\AI\\ComfyUI ', 'C:\\AI\\ComfyUI\\venv\\Scripts\\python.exe')).toEqual({
            ok: true,
            install_dir: 'C:\\AI\\ComfyUI',
            python: 'C:\\AI\\ComfyUI\\venv\\Scripts\\python.exe',
        });
        expect(parseComfyuiInstall('', '')).toEqual({ ok: true, install_dir: '', python: '' });
        expect(parseComfyuiInstall('  ', undefined)).toEqual({ ok: true, install_dir: '', python: '' });
    });

    it('refuses one without the other, a blank counting as empty', () => {
        for (const [dir, py] of [['/opt/ComfyUI', ''], ['', '/opt/ComfyUI/venv/bin/python'], ['/opt/ComfyUI', '   ']]) {
            const r = parseComfyuiInstall(dir, py);
            expect(r.ok).toBe(false);
            if (!r.ok) expect(r.error).toContain('go together');
        }
    });
});

describe('parseComfyuiExtraArgs', () => {
    it('takes ordinary options, nothing, and quoted Windows paths, trimmed', () => {
        expect(parseComfyuiExtraArgs('  --lowvram --preview-method auto ')).toEqual({
            ok: true, value: '--lowvram --preview-method auto',
        });
        expect(parseComfyuiExtraArgs('')).toEqual({ ok: true, value: '' });
        expect(parseComfyuiExtraArgs(undefined)).toEqual({ ok: true, value: '' });
        expect(parseComfyuiExtraArgs('--output-directory "D:\\AI out\\comfy"')).toEqual({
            ok: true, value: '--output-directory "D:\\AI out\\comfy"',
        });
        // A flag that only starts like one DPC sets is someone else's.
        expect(parseComfyuiExtraArgs('--preview-method auto --listen-x')).toEqual({ ok: true, value: '--preview-method auto --listen-x' });
    });

    it('refuses --listen and --port in every form argparse would read', () => {
        for (const bad of ['--listen', '--port 8189', '--lowvram --port=8189', '--listen=0.0.0.0',
            '--po 8189', '--lis', "'--port' 8189", '--lowvram\t--listen']) {
            const r = parseComfyuiExtraArgs(bad);
            expect(r.ok, bad).toBe(false);
            if (!r.ok) expect(r.error).toContain('DPC sets --listen 127.0.0.1 and the port');
        }
    });

    it('refuses an unclosed quote and a value that is not text', () => {
        expect(parseComfyuiExtraArgs('--output-directory "D:\\out')).toEqual({
            ok: false, error: 'extra_args has a quote that is never closed.',
        });
        expect(parseComfyuiExtraArgs(42)).toEqual({ ok: false, error: 'extra_args must be text.' });
    });
});

describe('parseComfyuiApiUrl', () => {
    it('takes an http or https address with a host, without its trailing slash', () => {
        expect(parseComfyuiApiUrl('http://127.0.0.1:8189/')).toEqual({ ok: true, value: 'http://127.0.0.1:8189' });
        expect(parseComfyuiApiUrl('  https://comfy.local  ')).toEqual({ ok: true, value: 'https://comfy.local' });
        expect(parseComfyuiApiUrl(COMFYUI_DEFAULT_API_URL)).toEqual({ ok: true, value: 'http://127.0.0.1:8188' });
    });

    it('refuses an address with no scheme, another scheme, no host, or nothing', () => {
        for (const bad of ['127.0.0.1:8188', 'ftp://127.0.0.1:8188', 'http://', '', '   ', 42]) {
            const r = parseComfyuiApiUrl(bad);
            expect(r.ok).toBe(false);
        }
    });

    it('checks queue_poll_s like the other idle figures and names the key', () => {
        expect(parseIdleSeconds('0', 'queue_poll_s')).toEqual({ ok: true, value: 0 });
        expect(parseIdleSeconds('-1', 'queue_poll_s')).toEqual({
            ok: false, error: 'queue_poll_s must be a non-negative number (0 = never).',
        });
    });
});
