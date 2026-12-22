/**
 * What the sender is told, and where, when a receiver refuses a file.
 *
 * The receiver's firewall puts its sentence in FILE_CANCEL as `denial_reason`
 * (which rule, which size limit, which type). The backend passes it on in the
 * `file_transfer_cancelled` event; a 5-second toast alone loses it, so the same
 * sentence also lands in the chat as a system line.
 */

export interface TransferCancelledEvent {
    transfer_id: string;
    reason: string;
    filename?: string;
    node_id?: string;
    direction?: string;
    group_id?: string;
    denial_reason?: string;
}

function sentenceOf(event: TransferCancelledEvent): string {
    return typeof event.denial_reason === 'string' ? event.denial_reason.trim() : '';
}

/** `reason`, with the receiver's sentence behind it when it sent one. */
export function cancelReasonText(event: TransferCancelledEvent): string {
    const detail = sentenceOf(event);
    return detail ? `${event.reason}: ${detail}` : event.reason;
}

/** FILE_CANCEL `reason` of an offer that expired unanswered: not a refusal, not a failure. */
export const NO_ANSWER_REASON = 'no_answer';

function fileOf(event: TransferCancelledEvent): string {
    return event.filename && event.filename !== 'unknown' ? event.filename : 'the file';
}

function whoOf(event: TransferCancelledEvent, nameOf: (nodeId: string) => string | undefined): string {
    return (event.node_id && nameOf(event.node_id)) || event.node_id || 'the peer';
}

/**
 * The toast and the desktop notification for a cancelled transfer. An offer that
 * expired unanswered is worded as information, and says only what is known: no
 * answer came in time. Whether a person saw the question is not known here, so
 * nobody is told that they, or the other side, did not answer. Anything else as before.
 */
export function cancelNotice(
    event: TransferCancelledEvent,
    nameOf: (nodeId: string) => string | undefined,
): { title: string; body: string; toast: string } {
    const file = fileOf(event);
    if (event.reason === NO_ANSWER_REASON) {
        const who = whoOf(event, nameOf);
        const body = event.direction === 'upload'
            ? `${file} was not sent: the offer to ${who} lapsed with no answer`
            : `The offer of ${file} from ${who} lapsed: it had no answer within 2 minutes`;
        return { title: 'File offer unanswered', body, toast: `ℹ ${body}` };
    }
    const body = `${event.filename} (${cancelReasonText(event)})`;
    return { title: 'Transfer Cancelled', body, toast: `✗ Transfer cancelled: ${body}` };
}

/** The chat line for an offer that expired unanswered, in the chat of the peer or the group. */
export function unansweredNotice(
    event: TransferCancelledEvent,
    nameOf: (nodeId: string) => string | undefined,
): { chatId: string; text: string } | null {
    if (event.reason !== NO_ANSWER_REASON) return null;
    const chatId = event.group_id || event.node_id;
    if (!chatId) return null;
    const who = whoOf(event, nameOf);
    const file = fileOf(event);
    return {
        chatId,
        text: event.direction === 'upload'
            ? `Not sent: the offer of ${file} to ${who} lapsed with no answer`
            : `Offer lapsed: ${file} from ${who} had no answer within 2 minutes. They can send it again.`,
    };
}

/**
 * The chat line for a refusal of an upload, or null when there is nothing to add:
 * only an upload the peer refused with a stated reason gets a line (a local
 * cancel, or a refusal from an older peer that sent no sentence, keeps the toast
 * alone). The line goes to the group chat when the transfer was part of a group
 * send, otherwise to the peer's chat.
 */
export function refusalNotice(
    event: TransferCancelledEvent,
    nameOf: (nodeId: string) => string | undefined,
): { chatId: string; text: string } | null {
    const detail = sentenceOf(event);
    if (event.direction !== 'upload' || !detail) return null;
    const chatId = event.group_id || event.node_id;
    if (!chatId) return null;
    const who = (event.node_id && nameOf(event.node_id)) || event.node_id || 'the peer';
    const file = event.filename && event.filename !== 'unknown' ? event.filename : 'the file';
    return { chatId, text: `Not sent: ${who} refused ${file} (${detail})` };
}

/**
 * A group send's answer when some connected members were not offered the file.
 *
 * `send_group_file`, `send_group_image` and `send_group_voice_message` answer
 * success with the offers they made in `transfer_ids`. A connected member the
 * backend could not offer the file to is a row in `not_offered` (`reason` is
 * `max_concurrent_transfers` for the upload limit, `send_error` with its own
 * `detail` for anything else); when the limit was hit, `upload_limit.sentence`
 * says what holds the slots. The sentence is the backend's, the same one a
 * one-to-one send at the limit raises. A send that offered everyone carries
 * none of these.
 */
export interface NotOfferedRow {
    node_id: string;
    name?: string | null;
    reason: string;
    detail?: string;
}

export interface GroupSendResult {
    transfer_ids?: string[];
    not_offered?: NotOfferedRow[];
    upload_limit?: { limit: number; sentence: string };
    /** `send_group_file`: the copy and the sender's record were written before any offer. */
    saved_locally?: boolean;
    /** `send_group_file`: the other member nodes that were not connected, so not offered. */
    offline_members?: string[];
}

const UPLOAD_LIMIT_REASON = 'max_concurrent_transfers';
const TOAST_NAMES = 3;

/**
 * The toast for a group file kept here and offered to nobody, or null when
 * somebody was offered it (or the answer is not `send_group_file`'s).
 *
 * A group whose only node is this one (a person and its agents) has no member
 * to send to; "Sending..." told the person the file was on its way when it went
 * nowhere. The file is in the group's history either way.
 */
export function savedOnlyHereNotice(
    result: GroupSendResult | null | undefined,
    nameOf: (nodeId: string) => string | undefined,
): string | null {
    if (!result?.saved_locally) return null;
    if (Array.isArray(result.transfer_ids) && result.transfer_ids.length > 0) return null;
    if (Array.isArray(result.not_offered) && result.not_offered.length > 0) return null;
    const offline = Array.isArray(result.offline_members) ? result.offline_members : [];
    if (offline.length === 0) {
        return 'Saved in the group. No other node in this group to send it to.';
    }
    const names = offline.map((id) => nameOf(id) || id);
    const shown = names.slice(0, TOAST_NAMES).join(', ') + (names.length > TOAST_NAMES ? ` and ${names.length - TOAST_NAMES} more` : '');
    return `Saved in the group. Not sent: no member is online (${shown}).`;
}

/**
 * The warning for a group send that left members out, or null when it offered
 * everyone connected. `toast` is short; `text` is the whole account and belongs
 * in the chat, where the 5-second toast cannot lose it.
 */
export function notOfferedNotice(
    result: GroupSendResult | null | undefined,
    nameOf: (nodeId: string) => string | undefined,
): { toast: string; text: string } | null {
    const rows = result?.not_offered;
    if (!result || !Array.isArray(rows) || rows.length === 0) return null;

    const who = (row: NotOfferedRow) => nameOf(row.node_id) || row.name || row.node_id;
    const offered = Array.isArray(result.transfer_ids) ? result.transfer_ids.length : 0;
    const names = rows.map(who);
    const limit = result.upload_limit;
    const hitLimit = rows.some((r) => r.reason === UPLOAD_LIMIT_REASON);

    const parts = [`Not offered to ${rows.length} of ${offered + rows.length} connected members: ${names.join(', ')}.`];
    if (hitLimit) {
        parts.push(limit?.sentence || 'Upload limit reached.');
    }
    for (const row of rows) {
        if (row.reason !== UPLOAD_LIMIT_REASON) {
            parts.push(`${who(row)}: ${row.detail || row.reason}.`);
        }
    }

    const shown = names.slice(0, TOAST_NAMES).join(', ') + (names.length > TOAST_NAMES ? ` and ${names.length - TOAST_NAMES} more` : '');
    const reasons = new Set<string>();
    for (const row of rows) {
        reasons.add(row.reason === UPLOAD_LIMIT_REASON
            ? (limit ? `upload limit of ${limit.limit} reached` : 'upload limit reached')
            : (row.detail || row.reason));
    }
    return {
        toast: `Not sent to ${shown}: ${[...reasons].join('; ')}. Details in the chat.`,
        text: parts.join(' '),
    };
}
