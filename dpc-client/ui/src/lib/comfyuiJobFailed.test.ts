import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { get } from 'svelte/store';
import { compile } from 'svelte/compiler';
import { formatComfyUIJobFailedMessage } from './utils/comfyuiJobFailedMessage';
import { createToastTimerController } from './utils/toastLifecycle';
import {
  MAX_COMFYUI_FAILURE_QUEUE,
  comfyuiJobFailedQueue,
  enqueueComfyUIJobFailed,
  dismissComfyUIJobFailed,
} from './services/providers';
import core from './coreService.ts?raw';
import page from '../routes/+page.svelte?raw';
import comfyuiFailureToastSrc from './components/ComfyUIFailureToast.svelte?raw';
import toastSrc from './components/Toast.svelte?raw';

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

  it('caps the queue at MAX_COMFYUI_FAILURE_QUEUE while preserving active head and newest failures', () => {
    const total = MAX_COMFYUI_FAILURE_QUEUE + 5;
    for (let i = 1; i <= total; i += 1) {
      enqueueComfyUIJobFailed({ job_id: `job-${i}`, error: `Failure ${i}` });
    }
    const q = get(comfyuiJobFailedQueue);
    expect(q.length).toBe(MAX_COMFYUI_FAILURE_QUEUE);
    expect(q[0].event.job_id).toBe('job-1');
    expect(q[q.length - 1].event.job_id).toBe(`job-${total}`);
    expect(q[1].event.job_id).toBe(`job-${total - (MAX_COMFYUI_FAILURE_QUEUE - 2)}`);
  });
});

describe('ComfyUIFailureToast & Toast compiled component output', () => {
  const usesKeyedRowDismiss = (jsCode: string) =>
    /\$\.each\([\s\S]*?\(item\) => item\.id,[\s\S]*?onDismiss:\s*\(\) => dismissComfyUIJobFailed\(\$\.get\(item\)\.id\)/.test(
      jsCode
    ) && !/get onDismiss\(\)/.test(jsCode);

  for (const dev of [true, false]) {
    it(`compiles ComfyUIFailureToast.svelte cleanly with row-bound keyed dismiss (dev=${dev})`, () => {
      const compiled = compile(comfyuiFailureToastSrc, {
        dev,
        filename: 'ComfyUIFailureToast.svelte',
      });
      expect(compiled.warnings).toEqual([]);
      expect(usesKeyedRowDismiss(compiled.js.code)).toBe(true);
    });

    it(`compiles Toast.svelte cleanly with createToastTimerController cleanup (dev=${dev})`, () => {
      const compiled = compile(toastSrc, {
        dev,
        filename: 'Toast.svelte',
      });
      expect(compiled.warnings).toEqual([]);
      expect(compiled.js.code).toContain('createToastTimerController');
      expect(compiled.js.code).toContain('controller?.destroy()');
    });
  }

  it('defect guard: rejects the old {#if activeToast}{#key} pattern that reads reactive head id', () => {
    const buggy = `<script lang="ts">
      import Toast from './Toast.svelte';
      import { comfyuiJobFailedQueue, dismissComfyUIJobFailed } from '$lib/services/providers';
      import { formatComfyUIJobFailedMessage } from '$lib/utils/comfyuiJobFailedMessage';
      const activeToast = $derived($comfyuiJobFailedQueue[0] ?? null);
    </script>
    {#if activeToast}
      {#key activeToast.id}
        <Toast
          type="error"
          duration={10000}
          dismissible={true}
          message={formatComfyUIJobFailedMessage(activeToast.event)}
          onDismiss={() => dismissComfyUIJobFailed(activeToast.id)}
        />
      {/key}
    {/if}`;
    const compiled = compile(buggy, { dev: false, filename: 'ComfyUIFailureToast.svelte' });
    expect(compiled.js.code).toContain('dismissComfyUIJobFailed($.get(activeToast).id)');
    expect(usesKeyedRowDismiss(compiled.js.code)).toBe(false);
  });
});

describe('Toast timer controller + comfyuiJobFailedQueue click/auto-dismiss races', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    comfyuiJobFailedQueue.set([]);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('#189 repro: double click inside 300ms fade-out dismisses only Toast #1 and shows Toast #2', () => {
    enqueueComfyUIJobFailed({ job_id: 'job-1', error: 'Error 1' });
    enqueueComfyUIJobFailed({ job_id: 'job-2', error: 'Error 2' });
    enqueueComfyUIJobFailed({ job_id: 'job-3', error: 'Error 3' });

    const [item1] = get(comfyuiJobFailedQueue);
    let visible = false;
    const c1 = createToastTimerController({
      duration: 10000,
      onVisibleChange: (v) => {
        visible = v;
      },
      onDismiss: () => dismissComfyUIJobFailed(item1.id),
    });
    c1.start();
    vi.advanceTimersByTime(50);
    expect(visible).toBe(true);

    c1.dismiss();
    expect(visible).toBe(false);
    vi.advanceTimersByTime(50);
    // Second rapid click during the 300ms fade-out window must be ignored.
    c1.dismiss();
    vi.advanceTimersByTime(500);

    expect(get(comfyuiJobFailedQueue).map((i) => i.event.job_id)).toEqual(['job-2', 'job-3']);
    c1.destroy();
  });

  it('neighbors: auto-dismiss race, unmount during fade-out, and full 10000ms for Toast #2', () => {
    enqueueComfyUIJobFailed({ job_id: 'job-1', error: 'Error 1' });
    enqueueComfyUIJobFailed({ job_id: 'job-2', error: 'Error 2' });
    enqueueComfyUIJobFailed({ job_id: 'job-3', error: 'Error 3' });

    // Neighbor (a): manual dismiss at 9950ms racing with 10000ms auto-dismiss only drops job-1.
    const [item1] = get(comfyuiJobFailedQueue);
    const c1 = createToastTimerController({
      duration: 10000,
      onVisibleChange: () => {},
      onDismiss: () => dismissComfyUIJobFailed(item1.id),
    });
    c1.start();
    vi.advanceTimersByTime(9950);
    c1.dismiss();
    vi.advanceTimersByTime(350);
    expect(get(comfyuiJobFailedQueue).map((i) => i.event.job_id)).toEqual(['job-2', 'job-3']);
    c1.destroy();

    // Neighbor (b): unmount/destroy 100ms into fade-out cancels pending onDismiss callback.
    const item2 = get(comfyuiJobFailedQueue)[0];
    const c2Cancelled = createToastTimerController({
      duration: 10000,
      onVisibleChange: () => {},
      onDismiss: () => dismissComfyUIJobFailed(item2.id),
    });
    c2Cancelled.start();
    c2Cancelled.dismiss();
    vi.advanceTimersByTime(100);
    c2Cancelled.destroy();
    vi.advanceTimersByTime(400);
    expect(get(comfyuiJobFailedQueue).map((i) => i.event.job_id)).toEqual(['job-2', 'job-3']);

    // Neighbor (c): freshly mounted Toast #2 gets its full 10000ms before fading out to job-3.
    const c2 = createToastTimerController({
      duration: 10000,
      onVisibleChange: () => {},
      onDismiss: () => dismissComfyUIJobFailed(item2.id),
    });
    c2.start();
    vi.advanceTimersByTime(9900);
    expect(get(comfyuiJobFailedQueue).map((i) => i.event.job_id)).toEqual(['job-2', 'job-3']);
    vi.advanceTimersByTime(500);
    expect(get(comfyuiJobFailedQueue).map((i) => i.event.job_id)).toEqual(['job-3']);
    c2.destroy();
  });
});

// Source guards: verify coreService -> ComfyUIFailureToast -> +page.svelte wiring.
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

  it('+page.svelte imports and mounts <ComfyUIFailureToast />', () => {
    expect(page).toContain('import ComfyUIFailureToast from "$lib/components/ComfyUIFailureToast.svelte"');
    expect(page).toContain('<ComfyUIFailureToast />');
  });
});
