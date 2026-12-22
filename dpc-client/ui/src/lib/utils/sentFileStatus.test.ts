/** The sender's message says per file whether it was delivered, and in a group to whom. */
import { describe, expect, it } from 'vitest';
import type { MessageAttachment } from '$lib/types';
import { applyAttachmentStatus, sentStatusText, showsSendAgain, undeliveredMembers, undeliveredTo } from './sentFileStatus';

const file = (extra: Partial<MessageAttachment>): Partial<MessageAttachment> => ({
    type: 'file', filename: 'clip.mp4', file_path: 'files/clip.mp4', ...extra,
});
const group = file({
    member_status: {
        dora: { status: 'delivered' }, evan: { status: 'not_delivered', reason: 'offline' }, finn: { status: 'waiting' },
    },
});

describe('the words after a sent file', () => {
    it.each([
        [{ status: 'waiting' }, 'waiting'],
        [{ status: 'delivered' }, 'delivered'],
        [{ status: 'not_delivered', reason: 'user_rejected' }, 'not delivered: refused'],
        [{ status: 'not_delivered', reason: 'no_answer' }, 'not delivered: the offer lapsed with no answer'],
        [{ status: 'not_delivered', reason: 'node_stopped' }, 'not delivered: this app stopped before it was delivered'],
        [{ status: 'not_delivered', reason: 'firewall_denied', denial_reason: 'too large' }, 'not delivered: refused: too large'],
        [{ status: 'not_delivered', reason: 'a_later_word' }, 'not delivered: the transfer failed (a_later_word)'],
        [{ status: 'not_delivered' }, 'not delivered'],
        [{ status: 'completed' }, 'completed'],
        [{}, ''],
    ])('%o reads "%s"', (extra, text) => expect(sentStatusText(file(extra))).toBe(text));

    it('shows how far a file has got, when that is known', () => {
        expect(sentStatusText(file({ status: 'sending' }), 41.6)).toBe('sending 42%');
        expect(sentStatusText(file({ status: 'sending' }))).toBe('sending');
    });

    it('counts the members of a group and names who did not get it', () => {
        expect(sentStatusText(group)).toBe('delivered to 1 of 3, waiting for 1');
        expect(undeliveredMembers(group, (id) => (id === 'evan' ? 'Evan' : undefined))).toEqual(['Evan: was not connected']);
        expect(undeliveredMembers(group, () => undefined)).toEqual(['evan: was not connected']);
    });
});

describe('Send again', () => {
    it.each([
        ['a file not delivered', { status: 'not_delivered' }, true],
        ['a file still waiting', { status: 'waiting' }, false],
        ['a delivered file', { status: 'delivered' }, false],
        ['an older record', { status: 'completed' }, false],
        ['a copy that is gone', { status: 'not_delivered', available: false }, false],
        ['a copy that was not kept', { status: 'not_delivered', file_path: undefined }, false],
    ])('%s', (_what, extra, shown) => expect(showsSendAgain(file(extra), 'dora')).toBe(shown));

    it('is for the group members who did not get the file', () => {
        expect(undeliveredTo(group, 'group-1')).toEqual(['evan']);
        expect(showsSendAgain(group, 'group-1')).toBe(true);
    });
});

describe('a status event', () => {
    const history = [{ id: 'm0' }, { id: 'm1', attachments: [file({ status: 'waiting' }), file({ status: 'waiting' })] }];
    const event = { conversation_id: 'dora', message_id: 'm1', attachment_index: 1 };

    it('changes the one file it names and copies what it changes', () => {
        const next = applyAttachmentStatus(history, { ...event, status: 'not_delivered', reason: 'no_answer' })!;
        expect(next[1].attachments!.map((a) => a.status)).toEqual(['waiting', 'not_delivered']);
        expect(history[1].attachments![1].status).toBe('waiting');
    });

    it('clears an earlier reason when the file is sent again', () => {
        const failed = applyAttachmentStatus(history, { ...event, status: 'not_delivered', reason: 'no_answer' })!;
        const again = applyAttachmentStatus(failed, { ...event, status: 'waiting' })!;
        expect(sentStatusText(again[1].attachments![1])).toBe('waiting');
    });

    it('writes one member of a group and leaves the others', () => {
        const next = applyAttachmentStatus([{ id: 'm1', attachments: [group] }],
            { ...event, attachment_index: 0, node_id: 'finn', status: 'delivered' })!;
        expect(sentStatusText(next[0].attachments![0])).toBe('delivered to 2 of 3');
    });

    it.each([
        ['a message not loaded', { message_id: 'gone' }], ['a file it has not', { attachment_index: 7 }],
        ['a word it does not know', { status: 'vanished' }],
    ])('is ignored for %s', (_what, extra) => {
        expect(applyAttachmentStatus(history, { ...event, status: 'delivered', ...extra })).toBeNull();
    });
});
