// Helpers for multi-attachment bundle reconciliation, out-of-order slot merging,
// and hiding duplicate [VL] text blocks when attachment thumbnails already carry vision_result.

import type { MessageAttachment } from '$lib/types.js';
import { isMissingHere, sameFile } from './attachmentRequest.js';

export type TaggedBundleAttachment = Partial<MessageAttachment> & Record<string, any> & {
    _bundleIndex?: number;
};

function mergeSingleAttachment(old: any, arrived: any, slotIndex?: number): TaggedBundleAttachment {
    const merged: TaggedBundleAttachment = { ...old, ...arrived };
    if (typeof slotIndex === 'number' && Number.isInteger(slotIndex) && slotIndex >= 0) {
        merged._bundleIndex = slotIndex;
    }
    if (arrived?.available !== false && arrived?.file_path) {
        delete merged.available;
    }
    return merged;
}

/** Track per-chat active send state without blocking unrelated chats. */
export function setSendingChat(
    sendingChats: ReadonlySet<string>,
    chatId: string,
    active: boolean,
): Set<string> {
    const next = new Set(sendingChats);
    if (active) next.add(chatId);
    else next.delete(chatId);
    return next;
}

/**
 * Tag the initial attachment of a live-arriving bundle message with its protocol
 * `attachment_index` so out-of-order follow-ups (e.g. index 2 before 0, 1) sort cleanly.
 */
export function tagInitialBundleAttachments(
    attachments: any[] | undefined,
    attachmentIndex?: number | null,
): any[] | undefined {
    if (!Array.isArray(attachments)) return attachments;
    if (attachments.length === 1 && typeof attachmentIndex === 'number' && Number.isInteger(attachmentIndex) && attachmentIndex >= 0) {
        return [{ ...attachments[0], _bundleIndex: attachmentIndex }];
    }
    return attachments;
}

/**
 * Merge newly arrived live attachment(s) into an existing bundle message without
 * duplicating slots when placeholder hashes are `'none'` and while keeping final
 * attachment order aligned with `_bundleIndex` (`0, 1, ..., N-1`).
 */
export function mergeBundleAttachment(
    existing: any[] | undefined,
    incoming: any[] | undefined,
    incomingIndex?: number | null,
): TaggedBundleAttachment[] {
    const next: TaggedBundleAttachment[] = Array.isArray(existing) ? existing.map((a) => ({ ...a })) : [];
    const incomingList = Array.isArray(incoming) ? incoming : [];
    const defaultSlot =
        incomingList.length === 1 && typeof incomingIndex === 'number' && Number.isInteger(incomingIndex) && incomingIndex >= 0
            ? incomingIndex
            : undefined;

    for (const rawArrived of incomingList) {
        if (!rawArrived) continue;
        const slotIndex =
            typeof rawArrived._bundleIndex === 'number' && Number.isInteger(rawArrived._bundleIndex) && rawArrived._bundleIndex >= 0
                ? rawArrived._bundleIndex
                : defaultSlot;

        let matchIdx = -1;
        if (slotIndex !== undefined) {
            matchIdx = next.findIndex((a) => a._bundleIndex === slotIndex);
            if (
                matchIdx < 0 &&
                slotIndex < next.length &&
                next[slotIndex]?._bundleIndex === undefined &&
                sameFile(next[slotIndex], rawArrived)
            ) {
                matchIdx = slotIndex;
            }
        }
        if (matchIdx < 0 && slotIndex === undefined) {
            matchIdx = next.findIndex((a) => sameFile(a, rawArrived) && (isMissingHere(a) || a?.status !== 'completed'));
            if (matchIdx < 0) {
                matchIdx = next.findIndex((a) => sameFile(a, rawArrived));
            }
        } else if (matchIdx < 0 && slotIndex !== undefined) {
            // Match an untagged slot with the same file (for example after optimistic send).
            matchIdx = next.findIndex((a) => a._bundleIndex === undefined && sameFile(a, rawArrived));
        }

        if (matchIdx >= 0) {
            next[matchIdx] = mergeSingleAttachment(next[matchIdx], rawArrived, slotIndex);
        } else {
            next.push(
                slotIndex !== undefined
                    ? { ...rawArrived, _bundleIndex: slotIndex }
                    : { ...rawArrived },
            );
        }
    }

    const indexed = next.map((item, pos) => ({
        item,
        order:
            typeof item._bundleIndex === 'number' && Number.isInteger(item._bundleIndex)
                ? item._bundleIndex
                : Number.MAX_SAFE_INTEGER,
        pos,
    }));
    indexed.sort((a, b) => (a.order !== b.order ? a.order - b.order : a.pos - b.pos));
    return indexed.map((entry) => entry.item);
}

function splitStemExt(filename: unknown): { stem: string; ext: string } {
    const raw = typeof filename === 'string' ? filename.trim().toLowerCase() : '';
    const dot = raw.lastIndexOf('.');
    const base = dot > 0 ? raw.slice(0, dot) : raw;
    const ext = dot > 0 ? raw.slice(dot) : '';
    // Strip trailing _1 / _2 collision suffix added by keep_copy_under_a_free_name
    const stem = base.replace(/_\d+$/, '');
    return { stem, ext };
}

function bundleMatchesPending(pending: any, incoming: any): boolean {
    if (!pending || pending.sender !== 'user' || !pending.pending) return false;
    if (incoming?.sender_node_id !== 'user' && incoming?.sender !== 'user') return false;
    if (incoming?.message_id && pending.id === incoming.message_id) return true;

    const pendingAtts: any[] = Array.isArray(pending.attachments) ? pending.attachments : [];
    const incomingAtts: any[] = Array.isArray(incoming?.attachments) ? incoming.attachments : [];
    if (pendingAtts.length === 0 || pendingAtts.length !== incomingAtts.length) return false;

    const pendingText = (pending.text ?? '').trim();
    const incomingText = (incoming?.text ?? '').trim();
    if (pendingText !== '' && incomingText !== '' && pendingText !== incomingText) return false;

    return pendingAtts.every((pAtt, idx) => {
        const iAtt = incomingAtts[idx];
        const pName = (pAtt?.filename ?? '').trim().toLowerCase();
        const iName = (iAtt?.filename ?? '').trim().toLowerCase();
        if (pName && pName === iName) return true;
        const pParts = splitStemExt(pAtt?.filename);
        const iParts = splitStemExt(iAtt?.filename);
        return Boolean(pParts.stem && pParts.stem === iParts.stem && pParts.ext === iParts.ext);
    });
}

/**
 * Reconcile the sender's own pending optimistic bubble with the arriving
 * `group_file_received` / `new_p2p_message` echo, including `claim_free_name`
 * collision renames (`shot.png` -> `shot_1.png`). Never matches non-`'user'` events.
 */
export function reconcileOwnPendingBubble<T extends Record<string, any>>(
    history: T[],
    incoming: Record<string, any>,
): T[] | null {
    if (!incoming || (incoming.sender_node_id !== 'user' && incoming.sender !== 'user')) {
        return null;
    }
    const idx = history.findIndex((m) => bundleMatchesPending(m, incoming));
    if (idx < 0) return null;
    const current = history[idx];
    const next = history.slice();
    next[idx] = {
        ...current,
        id: incoming.message_id || current.id,
        msg_index: incoming.msg_index ?? current.msg_index,
        text: incoming.text !== undefined ? incoming.text : current.text,
        attachments:
            Array.isArray(incoming.attachments) && incoming.attachments.length > 0
                ? incoming.attachments
                : current.attachments,
        pending: false,
        describing: false,
    };
    return next;
}

/**
 * Settle an optimistic composer bubble immediately when `send_group_attachments`
 * returns `{ message_id, msg_index, attachments }` so late echo events match by `id`.
 */
export function settlePendingBubbleByResult<T extends Record<string, any>>(
    history: T[],
    pendingId: string,
    result: Record<string, any> | null | undefined,
): T[] | null {
    if (!pendingId || !result) return null;
    const idx = history.findIndex((m) => m.id === pendingId);
    if (idx < 0) return null;
    const current = history[idx];
    const next = history.slice();
    next[idx] = {
        ...current,
        id: result.message_id || current.id,
        msg_index: result.msg_index ?? current.msg_index,
        attachments:
            Array.isArray(result.attachments) && result.attachments.length > 0
                ? result.attachments
                : current.attachments,
        pending: false,
        describing: false,
    };
    return next;
}

/**
 * Hide per-image `[VL] image description (<filename>):` sections from the text body
 * when an attachment with that filename already carries `vision_result` (which
 * `ImageMessage` renders under the thumbnail). Keeps captions and unrendered blocks intact.
 */
export function stripPerImageVlBlocks(
    text: string | null | undefined,
    attachments: any[] | null | undefined,
): string {
    if (!text) return '';
    if (!Array.isArray(attachments) || attachments.length === 0) return text;
    const blocks = attachments
        .filter((a) => a && typeof a.filename === 'string' && typeof a.vision_result === 'string' && a.vision_result.trim().length > 0)
        .map((a) => `[VL] image description (${a.filename}):\n${a.vision_result.replace(/\r\n/g, '\n').trim()}`);
    if (blocks.length === 0) return text;

    let out = text.replace(/\r\n/g, '\n');
    let changed = false;
    for (const block of blocks) {
        if (out.includes(block)) {
            out = out.split(block).join('');
            changed = true;
        }
    }
    if (!changed) return text;
    return out.replace(/\n{3,}/g, '\n\n').trim();
}

/**
 * Validate the result returned by `await sendCommand(...)`.
 * `sendCommand` returns `false` synchronously when the WebSocket is not open;
 * return a readable error message for `false`, missing object, or `status: 'error'`,
 * or `null` when the command succeeded.
 */
export function checkSendCommandResult(result: unknown, fallbackError: string): string | null {
    if (result === false) {
        return 'Not connected to backend';
    }
    if (!result || typeof result !== 'object') {
        return fallbackError;
    }
    const r = result as Record<string, any>;
    if (r.status === 'error') {
        return typeof r.message === 'string' && r.message.trim() ? r.message : fallbackError;
    }
    return null;
}
