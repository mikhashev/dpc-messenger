import { describe, it, expect } from 'vitest';
import src from './BackgroundModelsSettingsEditor.svelte?raw';
import { COMFYUI_DEFAULT_API_URL, parseComfyuiApiUrl, parseIdleSeconds } from '../utils/backgroundModels';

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
