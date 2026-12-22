import { describe, it, expect } from 'vitest';
import { cancelNotice, notOfferedNotice, savedOnlyHereNotice, unansweredNotice, type GroupSendResult } from './fileTransferNotice';

const SENTENCE = 'Upload limit reached: 3 uploads are open and the limit is 3 ([file_transfer] max_concurrent_transfers in config.ini, read at start). Open now: a.txt to Ann (waiting for an answer). Each stays open until its receiver answers and the transfer ends.';
const names: Record<string, string> = { 'dpc-node-d': 'Dora' };
const nameOf = (id: string) => names[id];

const capped: GroupSendResult = {
    transfer_ids: ['t1', 't2', 't3'],
    not_offered: [
        { node_id: 'dpc-node-d', name: null, reason: 'max_concurrent_transfers' },
        { node_id: 'dpc-node-e', name: 'Erin', reason: 'max_concurrent_transfers' },
    ],
    upload_limit: { limit: 3, sentence: SENTENCE },
};

describe('notOfferedNotice', () => {
    it('says nothing when everyone connected was offered the file', () => {
        expect(notOfferedNotice({ transfer_ids: ['t1'] }, nameOf)).toBeNull();
        expect(notOfferedNotice({ transfer_ids: [], not_offered: [] }, nameOf)).toBeNull();
        expect(notOfferedNotice(null, nameOf)).toBeNull();
        expect(notOfferedNotice(undefined, nameOf)).toBeNull();
    });

    it('names who was left out, how many of how many, and carries the backend sentence once', () => {
        const notice = notOfferedNotice(capped, nameOf)!;
        expect(notice.text).toBe(`Not offered to 2 of 5 connected members: Dora, Erin. ${SENTENCE}`);
        expect(notice.text.split('max_concurrent_transfers').length - 1).toBe(1);
    });

    it('names a member by the UI name first, then the name the backend knew, then the node id', () => {
        const notice = notOfferedNotice({
            transfer_ids: [],
            not_offered: [
                { node_id: 'dpc-node-d', name: 'Backend', reason: 'send_error', detail: 'x' },
                { node_id: 'dpc-node-e', name: 'Erin', reason: 'send_error', detail: 'x' },
                { node_id: 'dpc-node-f', name: null, reason: 'send_error', detail: 'x' },
            ],
        }, nameOf)!;
        expect(notice.text.startsWith('Not offered to 3 of 3 connected members: Dora, Erin, dpc-node-f.')).toBe(true);
    });

    it('gives another error its own reason beside the limit', () => {
        const notice = notOfferedNotice({
            ...capped,
            not_offered: [
                ...capped.not_offered!,
                { node_id: 'dpc-node-f', name: 'Finn', reason: 'send_error', detail: 'Peer closed the connection' },
            ],
        }, nameOf)!;
        expect(notice.text.endsWith(`${SENTENCE} Finn: Peer closed the connection.`)).toBe(true);
        expect(notice.toast).toBe('Not sent to Dora, Erin, Finn: upload limit of 3 reached; Peer closed the connection. Details in the chat.');
    });

    it('does not show the limit sentence when only another error left a member out', () => {
        const notice = notOfferedNotice({
            transfer_ids: ['t1'],
            not_offered: [{ node_id: 'dpc-node-f', name: 'Finn', reason: 'send_error', detail: 'boom' }],
        }, nameOf)!;
        expect(notice.text).toBe('Not offered to 1 of 2 connected members: Finn. Finn: boom.');
        expect(notice.toast).toBe('Not sent to Finn: boom. Details in the chat.');
    });

    it('keeps the toast short for many members', () => {
        const rows = ['a', 'b', 'c', 'd', 'e'].map((x) => ({ node_id: `dpc-node-${x}`, name: x.toUpperCase(), reason: 'max_concurrent_transfers' }));
        const notice = notOfferedNotice({ transfer_ids: [], not_offered: rows, upload_limit: { limit: 3, sentence: SENTENCE } }, () => undefined)!;
        expect(notice.toast).toBe('Not sent to A, B, C and 2 more: upload limit of 3 reached. Details in the chat.');
    });

    it('still warns if an older backend sends the rows without the limit block', () => {
        const notice = notOfferedNotice({ transfer_ids: [], not_offered: [{ node_id: 'dpc-node-d', reason: 'max_concurrent_transfers' }] }, nameOf)!;
        expect(notice.text).toBe('Not offered to 1 of 1 connected members: Dora. Upload limit reached.');
    });
});

describe('an offer that expired unanswered', () => {
    const upload = { transfer_id: 't1', reason: 'no_answer', filename: 'a.zip', node_id: 'dpc-node-d', direction: 'upload' };
    const download = { ...upload, direction: 'download' };

    it('tells the sender the offer lapsed, blaming nobody', () => {
        const n = cancelNotice(upload, nameOf);
        expect(n.body).toBe('a.zip was not sent: the offer to Dora lapsed with no answer');
        expect(n.toast.startsWith('\u2139 ')).toBe(true);
        expect(n.toast).not.toContain('cancelled');
        expect(n.title).toBe('File offer unanswered');
    });

    it('tells the receiver its offer lapsed', () => {
        expect(cancelNotice(download, nameOf).body).toBe('The offer of a.zip from Dora lapsed: it had no answer within 2 minutes');
    });

    it('puts one line in the chat of the peer, or of the group', () => {
        expect(unansweredNotice(upload, nameOf)).toEqual({ chatId: 'dpc-node-d', text: 'Not sent: the offer of a.zip to Dora lapsed with no answer' });
        expect(unansweredNotice({ ...upload, group_id: 'g' }, nameOf)?.chatId).toBe('g');
        expect(unansweredNotice(download, nameOf)?.text).toBe('Offer lapsed: a.zip from Dora had no answer within 2 minutes. They can send it again.');
    });

    it('leaves every other reason as a cancellation with its own word', () => {
        const refused = { ...upload, reason: 'firewall_denied', denial_reason: 'too big' };
        expect(cancelNotice(refused, nameOf).toast).toBe('\u2717 Transfer cancelled: a.zip (firewall_denied: too big)');
        expect(unansweredNotice(refused, nameOf)).toBeNull();
    });
});

describe('savedOnlyHereNotice', () => {
    it('says the file is kept and there is no other node, for a group of one node', () => {
        expect(savedOnlyHereNotice({ saved_locally: true, transfer_ids: [], offline_members: [] }, nameOf))
            .toBe('Saved in the group. No other node in this group to send it to.');
    });

    it('names the members that were offline when nobody was offered the file', () => {
        expect(savedOnlyHereNotice({ saved_locally: true, transfer_ids: [], offline_members: ['dpc-node-d', 'dpc-node-x'] }, nameOf))
            .toBe('Saved in the group. Not sent: no member is online (Dora, dpc-node-x).');
    });

    it('stays out of the way when somebody was offered the file, or the answer is not a local-first one', () => {
        expect(savedOnlyHereNotice({ saved_locally: true, transfer_ids: ['t1'], offline_members: ['dpc-node-d'] }, nameOf)).toBeNull();
        expect(savedOnlyHereNotice({ saved_locally: true, transfer_ids: [], not_offered: capped.not_offered }, nameOf)).toBeNull();
        expect(savedOnlyHereNotice({ transfer_ids: [] }, nameOf)).toBeNull();
        expect(savedOnlyHereNotice(null, nameOf)).toBeNull();
    });
});
