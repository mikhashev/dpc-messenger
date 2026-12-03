import { describe, it, expect, beforeEach } from 'vitest';
import { get } from 'svelte/store';
import { formatComfyUIJobFailedMessage } from './utils/comfyuiJobFailedMessage';
import {
  comfyuiJobFailedQueue,
  enqueueComfyUIJobFailed,
  dismissComfyUIJobFailed,
} from './services/providers';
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

describe('comfyuiJobFailedQueue FIFO and idempotent dismissal', () => {
  beforeEach(() => {
    comfyuiJobFailedQueue.set([]);
  });

  it('preserves rapid failures in FIFO order and dismisses only the matching toast id', () => {
    enqueueComfyUIJobFailed({ job_id: 'job-1', error: 'First failure' });
    enqueueComfyUIJobFailed({ job_id: 'job-2', error: 'Second failure' });
    enqueueComfyUIJobFailed({ job_id: 'job-3', error: 'Third failure' });

    const q1 = get(comfyuiJobFailedQueue);
    expect(q1.map((item) => item.event.job_id)).toEqual(['job-1', 'job-2', 'job-3']);
    const [id1, id2, id3] = q1.map((item) => item.id);
    expect(new Set([id1, id2, id3]).size).toBe(3);

    // Dismissing id1 advances head to job-2; duplicate dismiss(id1) must be a no-op.
    dismissComfyUIJobFailed(id1);
    dismissComfyUIJobFailed(id1);
    expect(get(comfyuiJobFailedQueue).map((item) => item.event.job_id)).toEqual(['job-2', 'job-3']);

    dismissComfyUIJobFailed(id2);
    expect(get(comfyuiJobFailedQueue).map((item) => item.event.job_id)).toEqual(['job-3']);

    dismissComfyUIJobFailed(id3);
    expect(get(comfyuiJobFailedQueue)).toEqual([]);
  });
});

// Source guards: there is no component render here.
describe('comfyui_job_failed WebSocket wiring', () => {
  it('coreService exports comfyuiJobFailedQueue helpers and enqueues comfyui_job_failed events', () => {
    expect(core).toContain('comfyuiJobFailedQueue');
    expect(core).toContain('enqueueComfyUIJobFailed');
    expect(core).toContain('dismissComfyUIJobFailed');
    expect(core).toContain('ComfyUIJobFailedEvent');
    const handler = core.match(/message\.event === "comfyui_job_failed"\) \{([\s\S]*?)\n                \}/);
    expect(handler).not.toBeNull();
    expect(handler![1]).toContain('enqueueComfyUIJobFailed(message.payload)');
  });

  it('+page.svelte renders activeComfyuiFailureToast inside a keyed error Toast with dismiss handler', () => {
    expect(page).toContain('$comfyuiJobFailedQueue[0]');
    expect(page).toContain('activeComfyuiFailureToast');
    expect(page).toContain('{#key activeComfyuiFailureToast.id}');
    expect(page).toContain('formatComfyUIJobFailedMessage(activeComfyuiFailureToast.event)');
    expect(page).toContain('dismissComfyUIJobFailed(activeComfyuiFailureToast.id)');
    expect(page).toMatch(/\{#if activeComfyuiFailureToast\}[\s\S]*?\{#key activeComfyuiFailureToast\.id\}[\s\S]*?<Toast[\s\S]*?type="error"[\s\S]*?message=\{formatComfyUIJobFailedMessage\(activeComfyuiFailureToast\.event\)\}/);
  });
});
