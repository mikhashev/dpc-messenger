// src/lib/services/fileTransfer.ts
// File transfer stores and command functions.

import { writable } from 'svelte/store';
import type { AttachmentRequest } from '$lib/utils/attachmentRequest';
import type { AttachmentStatusEvent } from '$lib/utils/sentFileStatus';
import type {
    FileTransfer,
    FileTransferOfferEvent,
    FileTransferProgressEvent,
    FileTransferCompleteEvent,
    FileTransferCancelledEvent,
    FilePreparationStartedEvent,
    FilePreparationProgressEvent,
    FilePreparationCompletedEvent,
} from '$lib/types';

// Incoming file offer / transfer lifecycle
export const fileTransferOffer = writable<FileTransferOfferEvent | null>(null);
export const fileTransferProgress = writable<FileTransferProgressEvent | null>(null);
export const fileTransferComplete = writable<FileTransferCompleteEvent | null>(null);
export const fileTransferCancelled = writable<FileTransferCancelledEvent | null>(null);

// Active transfers: transfer_id -> FileTransfer
export const activeFileTransfers = writable<Map<string, FileTransfer>>(new Map());

// Requests for files this node has a record of and not the bytes ("Request file"):
// requestKey(conversation, message, filename) -> state, from `file_request_status`.
export const attachmentRequests = writable<Map<string, AttachmentRequest>>(new Map());
// The last `attachment_status` event: what became of a file of a message this node sent.
export const attachmentStatus = writable<AttachmentStatusEvent | null>(null);
// The last `file_request_status` event, for the panel that completes the bubble.
export const fileRequestStatus = writable<any | null>(null);

// File preparation progress (hashing/chunking before send)
export const filePreparationStarted = writable<FilePreparationStartedEvent | null>(null);
export const filePreparationProgress = writable<FilePreparationProgressEvent | null>(null);
export const filePreparationCompleted = writable<FilePreparationCompletedEvent | null>(null);

export interface FilePreparationState {
    started: FilePreparationStartedEvent | null;
    progress: FilePreparationProgressEvent | null;
    completed: FilePreparationCompletedEvent | null;
}

export function applyFilePreparationEvent(
    current: Map<string, FilePreparationState>,
    kind: 'started' | 'progress' | 'completed',
    payload: any,
    fallbackChatId?: string | null,
): Map<string, FilePreparationState> {
    const chatId = (typeof payload?.conversation_id === 'string' && payload.conversation_id)
        ? payload.conversation_id
        : (fallbackChatId || '');
    if (!chatId) return current;
    const prev = current.get(chatId) ?? { started: null, progress: null, completed: null };
    const nextEntry: FilePreparationState =
        kind === 'started'
            ? { started: payload, progress: null, completed: null }
            : kind === 'progress'
                ? { ...prev, progress: payload }
                : { ...prev, completed: payload };
    const next = new Map(current);
    next.set(chatId, nextEntry);
    return next;
}

export function clearFilePreparationEntry(
    current: Map<string, FilePreparationState>,
    chatId: string | null | undefined,
): Map<string, FilePreparationState> {
    if (!chatId || !current.has(chatId)) return current;
    const next = new Map(current);
    next.delete(chatId);
    return next;
}

export const filePreparationByChat = writable<Map<string, FilePreparationState>>(new Map());

export function recordFilePreparationEvent(
    kind: 'started' | 'progress' | 'completed',
    payload: any,
    fallbackChatId?: string | null,
): void {
    filePreparationByChat.update((m) => applyFilePreparationEvent(m, kind, payload, fallbackChatId));
}

export function clearFilePreparationForChat(chatId: string | null | undefined): void {
    filePreparationByChat.update((m) => clearFilePreparationEntry(m, chatId));
}

// --- Command functions ---
// sendCommand is passed in as a parameter to avoid circular imports.
type SendCommandFn = (command: string, payload?: any) => Promise<any> | boolean;

export async function sendFile(nodeId: string, filePath: string, sendCmd: SendCommandFn): Promise<any> {
    let fileSizeBytes = 0;
    try {
        const { invoke } = await import('@tauri-apps/api/core');
        const metadata = await invoke('get_file_metadata', { path: filePath });
        fileSizeBytes = (metadata as any).size;
    } catch (e) {
        console.warn('Could not get file size for timeout calculation:', e);
    }
    return sendCmd('send_file', {
        node_id: nodeId,
        file_path: filePath,
        file_size_bytes: fileSizeBytes
    });
}

export async function acceptFileTransfer(transferId: string, sendCmd: SendCommandFn, remember: boolean = false): Promise<any> {
    return sendCmd('accept_file_transfer', { transfer_id: transferId, ...(remember ? { remember: true } : {}) });
}

export async function cancelFileTransfer(transferId: string, sendCmd: SendCommandFn, reason: string = 'user_cancelled'): Promise<any> {
    return sendCmd('cancel_file_transfer', { transfer_id: transferId, reason });
}
