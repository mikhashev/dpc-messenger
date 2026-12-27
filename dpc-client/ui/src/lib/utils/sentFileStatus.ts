// What became of each file of a message this node sent (core: sent_file_status.py).
//
// `status` is one of four words on a one-to-one message; a group message keeps the
// same words per member in `member_status`. A record from before them says
// `completed`, which claimed nothing about delivery, and is shown as it always was.

import type { MessageAttachment, SentFileStatus } from '$lib/types';

type NameOf = (nodeId: string) => string | undefined;

const SENT_STATUSES = ['waiting', 'sending', 'delivered', 'not_delivered'];

function reasonText(row: SentFileStatus): string {
    const reason = row.reason ?? '';
    switch (reason) {
        case 'user_rejected': return 'refused';
        case 'firewall_denied': return row.denial_reason ? `refused: ${row.denial_reason}` : 'refused by their rules';
        case 'no_answer': return 'no answer in 2 minutes';
        case 'user_cancelled': return 'cancelled';
        case 'peer_disconnected': return 'the connection was lost';
        case 'offline': return 'was not connected';
        case 'not_a_member': return 'not a member of the group any more';
        case 'node_stopped': return 'this app stopped before it was delivered';
        case 'max_concurrent_transfers': return 'no upload slot became free';
        case 'send_error': return 'sending failed';
        case '': return '';
        default: return `the transfer failed (${reason})`;
    }
}

function rowText(row: SentFileStatus, percent?: number): string {
    switch (row.status) {
        case 'waiting': return 'waiting';
        case 'sending':
            return typeof percent === 'number' && Number.isFinite(percent) ? `sending ${Math.round(percent)}%` : 'sending';
        case 'delivered': return 'delivered';
        case 'not_delivered': {
            const why = reasonText(row);
            return why ? `not delivered: ${why}` : 'not delivered';
        }
        default: return row.status ?? '';
    }
}

function memberRows(attachment: Partial<MessageAttachment>): [string, SentFileStatus][] {
    return Object.entries(attachment.member_status ?? {});
}

/** The words after the file's size; '' when there is nothing to say. */
export function sentStatusText(attachment: Partial<MessageAttachment>, percent?: number): string {
    const members = memberRows(attachment);
    if (members.length === 0) {
        return rowText({ status: attachment.status, reason: attachment.reason, denial_reason: attachment.denial_reason }, percent);
    }
    const count = (status: string) => members.filter(([, row]) => row.status === status).length;
    const parts = [`delivered to ${count('delivered')} of ${members.length}`];
    if (count('sending')) parts.push(`sending to ${count('sending')}`);
    if (count('waiting')) parts.push(`waiting for ${count('waiting')}`);
    return parts.join(', ');
}

/** A line per group member who did not get the file. */
export function undeliveredMembers(attachment: Partial<MessageAttachment>, nameOf: NameOf): string[] {
    return memberRows(attachment)
        .filter(([, row]) => row.status === 'not_delivered')
        .map(([id, row]) => `${nameOf(id) || id}: ${reasonText(row) || 'not delivered'}`);
}

/** Who `Send again` would offer the file to; empty when it has nothing to do. */
export function undeliveredTo(attachment: Partial<MessageAttachment>, conversationId: string): string[] {
    if (attachment.member_status) {
        return memberRows(attachment).filter(([, row]) => row.status === 'not_delivered').map(([id]) => id);
    }
    return attachment.status === 'not_delivered' ? [conversationId] : [];
}

/** Whether the row has a `Send again` button: something was not delivered and the kept copy is here. */
export function showsSendAgain(attachment: Partial<MessageAttachment>, conversationId: string): boolean {
    return !!attachment.file_path && attachment.available !== false && undeliveredTo(attachment, conversationId).length > 0;
}

export interface AttachmentStatusEvent extends SentFileStatus {
    conversation_id: string;
    message_id: string;
    attachment_index: number;
    /** The group member the word is about; absent on a one-to-one message. */
    node_id?: string;
}

/** The history with one `attachment_status` event applied; null when it holds no such file. */
export function applyAttachmentStatus<T extends { id?: string | null; attachments?: any[] }>(
    history: T[], event: AttachmentStatusEvent,
): T[] | null {
    const at = history.findIndex((m) => m.id === event.message_id);
    const old = history[at]?.attachments?.[event.attachment_index];
    if (!old || !SENT_STATUSES.includes(event.status ?? '')) return null;
    const row: SentFileStatus = {
        status: event.status, reason: event.reason, denial_reason: event.denial_reason, transfer_id: event.transfer_id,
    };
    const changed = event.node_id
        ? { ...old, member_status: { ...old.member_status, [event.node_id]: row } }
        : { ...old, ...row };
    const attachments = history[at].attachments!.slice();
    attachments[event.attachment_index] = changed;
    const next = history.slice();
    next[at] = { ...history[at], attachments };
    return next;
}
