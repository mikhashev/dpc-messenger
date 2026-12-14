// An optional extra (voice-memory, graph-ner) installed through the model download consent
// flow (core managers/optional_extra_fetcher.py): the owner's Install press sends
// install_optional_extra, the dialog asks under the extra's own name, and the confirm runs uv.
// The packages turn the features on only after a restart of DPC, which the UI asks for and
// never does by itself.

import type { ModelDownloadFailedEvent } from '$lib/types';
import { OFF_BY_EXTRA } from './modelDownloadFailedToast';

export const OPTIONAL_EXTRA_DOWNLOADS: readonly string[] = ['voice-memory', 'graph-ner'];

export function isOptionalExtraDownload(modelName: string | null | undefined): boolean {
    return !!modelName && OPTIONAL_EXTRA_DOWNLOADS.includes(modelName);
}

// The dialog's line for an extra, beside its size: what the install does and what follows it.
export const OPTIONAL_EXTRA_LINE =
    "Installs Python packages into DPC's own environment with uv (the location above). Restart DPC afterwards to turn it on.";

export function optionalExtraLine(modelName: string): string | null {
    return isOptionalExtraDownload(modelName) ? OPTIONAL_EXTRA_LINE : null;
}

export function restartText(extra: string): string {
    return `The ${extra} extra is installed. Restart DPC to turn it on.`;
}

// What install_optional_extra answers (core service.py).
export interface InstallOptionalExtraAnswer {
    status: 'success' | 'error';
    asked?: boolean;
    installed?: boolean;
    extra?: string;
    command?: string;
    code?: string;
    message?: string;
}

// The notice for a missing extra: what is off, the Install button, the terminal command.
export interface OptionalExtraNotice {
    extra: string;
    command: string;
    text: string;
    // false once DPC said it cannot install here: the notice keeps only the command.
    installable: boolean;
    // the reason DPC gave, shown under the text
    reason: string | null;
}

// The notice a model_download_failed event with `extra` opens; null for a real failure.
export function noticeForMissingExtra(payload: ModelDownloadFailedEvent): OptionalExtraNotice | null {
    const off = payload.extra ? OFF_BY_EXTRA[payload.extra] : undefined;
    if (!payload.extra || !payload.command || !off) return null;
    return {
        extra: payload.extra,
        command: payload.command,
        text: `${off}: the ${payload.extra} extra is not installed.`,
        installable: true,
        reason: null,
    };
}

// The notice a failed install of an extra itself opens (model_name is the extra): Install again,
// uv's reason, and the terminal command the backend sent with it.
export function noticeForFailedExtraInstall(payload: ModelDownloadFailedEvent): OptionalExtraNotice | null {
    if (payload.extra || !isOptionalExtraDownload(payload.model_name)) return null;
    return {
        extra: payload.model_name,
        command: payload.command ?? '',
        text: `Installing the ${payload.model_name} extra did not finish.`,
        installable: true,
        reason: payload.error || null,
    };
}

// The notice any model_download_failed event opens, or null for a failure that stays a toast.
export function noticeForFailedEvent(payload: ModelDownloadFailedEvent): OptionalExtraNotice | null {
    return noticeForMissingExtra(payload) ?? noticeForFailedExtraInstall(payload);
}

export function notInstalledText(extra: string): string {
    return `The ${extra} extra is not installed.`;
}

// The notice an "ask again" press on an extra starts from: the one already on screen for it (its
// text and its terminal command), else a bare one, so a failed Install press still has words.
export function noticeForAskAgain(
    extra: string,
    existing: readonly OptionalExtraNotice[],
): OptionalExtraNotice {
    return (
        existing.find((n) => n.extra === extra) ?? {
            extra,
            command: '',
            text: notInstalledText(extra),
            installable: true,
            reason: null,
        }
    );
}

// What the notice becomes after the Install press: null when the dialog takes over.
export function noticeAfterInstallAnswer(
    notice: OptionalExtraNotice,
    answer: InstallOptionalExtraAnswer | null | undefined,
): OptionalExtraNotice | null {
    if (answer?.status === 'success' && answer.asked) return null;
    if (answer?.status === 'success') {
        return { ...notice, text: answer.message || restartText(notice.extra), installable: false, reason: null };
    }
    return {
        ...notice,
        text: notice.text || notInstalledText(notice.extra),
        command: answer?.command || notice.command,
        installable: false,
        reason: answer?.message || 'DPC could not start the install; add it from a terminal instead.',
    };
}
