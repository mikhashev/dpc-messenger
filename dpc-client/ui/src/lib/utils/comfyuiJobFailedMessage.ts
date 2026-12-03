import type { ComfyUIJobFailedEvent } from '$lib/services/providers';

/** Format a user-facing error message for a `comfyui_job_failed` WebSocket event. */
export function formatComfyUIJobFailedMessage(event: ComfyUIJobFailedEvent): string {
    const jobId = event.job_id?.trim();
    const error = event.error?.trim();

    if (jobId && error) {
        return `ComfyUI job failed (${jobId}): ${error}`;
    }
    if (error) {
        return `ComfyUI job failed: ${error}`;
    }
    if (jobId) {
        return `ComfyUI job failed (${jobId}).`;
    }
    return 'ComfyUI job failed.';
}
