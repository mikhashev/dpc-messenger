import { describe, it, expect } from 'vitest';
import { formatComfyUIJobFailedMessage } from './utils/comfyuiJobFailedMessage';
import core from './coreService.ts?raw';
import page from '../routes/+page.svelte?raw';

describe('formatComfyUIJobFailedMessage', () => {
  it('formats both job_id and error', () => {
    expect(formatComfyUIJobFailedMessage({ job_id: 'job-123', error: 'CUDA out of memory' })).toBe(
      'ComfyUI job failed (job-123): CUDA out of memory'
    );
  });

  it('formats error only when job_id is missing or blank', () => {
    expect(formatComfyUIJobFailedMessage({ error: 'Connection refused' })).toBe(
      'ComfyUI job failed: Connection refused'
    );
    expect(formatComfyUIJobFailedMessage({ job_id: '   ', error: 'Timeout' })).toBe(
      'ComfyUI job failed: Timeout'
    );
  });

  it('formats job_id only when error is missing or blank', () => {
    expect(formatComfyUIJobFailedMessage({ job_id: 'job-456' })).toBe(
      'ComfyUI job failed (job-456).'
    );
    expect(formatComfyUIJobFailedMessage({ job_id: 'job-456', error: '' })).toBe(
      'ComfyUI job failed (job-456).'
    );
  });

  it('falls back to a generic message when event is empty', () => {
    expect(formatComfyUIJobFailedMessage({})).toBe('ComfyUI job failed.');
  });
});

// Source guards: there is no component render here.
describe('comfyui_job_failed WebSocket wiring', () => {
  it('coreService exports comfyuiJobFailed and routes comfyui_job_failed events to it', () => {
    expect(core).toContain('comfyuiJobFailed');
    expect(core).toContain('ComfyUIJobFailedEvent');
    const handler = core.match(/message\.event === "comfyui_job_failed"\) \{([\s\S]*?)\n                \}/);
    expect(handler).not.toBeNull();
    expect(handler![1]).toContain('comfyuiJobFailed.set(message.payload)');
  });

  it('+page.svelte consumes comfyuiJobFailed with formatComfyUIJobFailedMessage and mounts an error Toast', () => {
    expect(page).toContain('$comfyuiJobFailed');
    expect(page).toContain('consumeEvent(comfyuiJobFailed)');
    expect(page).toContain('formatComfyUIJobFailedMessage(');
    expect(page).toContain('comfyuiFailureToastMessage');
    expect(page).toMatch(/\{#if comfyuiFailureToastMessage\}[\s\S]*?<Toast[\s\S]*?type="error"[\s\S]*?message=\{comfyuiFailureToastMessage\}/);
  });
});
