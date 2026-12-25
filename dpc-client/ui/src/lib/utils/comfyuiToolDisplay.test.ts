import { describe, it, expect } from 'vitest';
import panelRaw from '../components/AgentPermissionsPanel.svelte?raw';
import { getToolArgPreview, getToolCategory, getToolLabel } from './toolDisplay';
import { liveToolArgPreview } from './liveToolArg';

const panel = panelRaw.replace(/\r\n/g, '\n');

describe('ADR-057 S2a UI: comfyui_capabilities replaces comfyui_queue_status in permissions and tool display', () => {
    it('registers comfyui_capabilities under ComfyUI Tools and removes comfyui_queue_status from AgentPermissionsPanel', () => {
        expect(panel).toContain("key: 'comfyui_capabilities'");
        expect(panel).not.toContain('comfyui_queue_status');
        expect(panel).not.toContain("'Queue Status'");
    });

    it('renders comfyui_capabilities label, category, and argument previews for node_class and model_folder', () => {
        expect(getToolLabel('comfyui_capabilities')).toBe('ComfyUI capabilities');
        expect(getToolCategory('comfyui_capabilities')).toBe('comfyui');
        expect(getToolArgPreview('comfyui_capabilities', JSON.stringify({ node_class: 'KSampler, CLIPTextEncode' }))).toBe(
            'KSampler, CLIPTextEncode',
        );
        expect(getToolArgPreview('comfyui_capabilities', JSON.stringify({ model_folder: 'loras' }))).toBe('loras');
        expect(getToolArgPreview('comfyui_capabilities', '{}')).toBe('');
        expect(liveToolArgPreview('comfyui_capabilities', JSON.stringify({ node_class: 'KSampler' }))).toBe('KSampler');
    });

    it('keeps legacy comfyui_queue_status display entry so old chat traces remain readable', () => {
        expect(getToolLabel('comfyui_queue_status')).toBe('ComfyUI queue');
        expect(getToolCategory('comfyui_queue_status')).toBe('comfyui');
    });
});

describe('comfyui_cancel_job in permissions and tool display', () => {
    it('sits in the ComfyUI Tools group and shows the job it names, or all queued', () => {
        const start = panel.indexOf("name: 'ComfyUI Tools");
        const group = panel.slice(start, panel.indexOf(']', start));
        expect(group).toContain("key: 'comfyui_cancel_job'");
        expect(getToolLabel('comfyui_cancel_job')).toBe('ComfyUI cancel job');
        expect(getToolCategory('comfyui_cancel_job')).toBe('comfyui');
        expect(getToolArgPreview('comfyui_cancel_job', JSON.stringify({ prompt_id: 'comfy_aaaaaaaaaaaa' }))).toBe('comfy_aaaaaaaaaaaa');
        expect(getToolArgPreview('comfyui_cancel_job', JSON.stringify({ all_queued: true }))).toBe('all queued');
        expect(getToolArgPreview('comfyui_cancel_job', JSON.stringify({ all_queued: 'true' }))).toBe('all queued');
        expect(getToolArgPreview('comfyui_cancel_job', JSON.stringify({ all_queued: false }))).toBe('');
    });
});
