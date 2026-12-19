// What the toast says for a model_download_failed event.
// An event with `extra` is not a failure: an optional extra is not installed,
// so the owner gets a notice with the command that adds it.
import type { ModelDownloadFailedEvent } from '$lib/types';

export interface ModelDownloadFailedToast {
    message: string;
    type: 'info' | 'error';
    // Set for the notice: the toast copies it on click.
    command: string | null;
}

export const OFF_BY_EXTRA: Record<string, string> = {
    'voice-memory': 'Agent memory search and local voice transcription are off',
    'graph-ner': 'Graph entity extraction (GLiNER) is off',
};

// `shownName`: the download's display_name when the panel knows it; else the model_name is shown.
export function modelDownloadFailedToast(payload: ModelDownloadFailedEvent, shownName?: string | null): ModelDownloadFailedToast {
    if (payload.cancelled) {
        // Not an error: the person asked for it, and the next Download continues from the kept part.
        return {
            message: `${shownName || payload.model_name} download cancelled; the next Download continues from what arrived`,
            type: 'info',
            command: null,
        };
    }
    const off = payload.extra ? OFF_BY_EXTRA[payload.extra] : undefined;
    if (!payload.extra || !payload.command || !off) {
        return {
            message: `❌ ${shownName || payload.model_name} download failed: ${payload.error}`,
            type: 'error',
            command: null,
        };
    }
    return {
        message: `${off}: the ${payload.extra} extra is not installed. To add it, from dpc-client/core run: ${payload.command} (click to copy the command)`,
        type: 'info',
        command: payload.command,
    };
}
