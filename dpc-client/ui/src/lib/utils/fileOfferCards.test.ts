/**
 * Incoming files are asked about once per message, and no offer is lost.
 *
 * The window kept one offer (`currentFileOffer`), so of five files in one message
 * only the last to arrive could be answered.
 */
import { beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import type { FileTransferOfferEvent } from '$lib/types';
import { answerOf, fileOfferCards, timeLeftText, withOffer, withOfferClosed, type OpenFileOffer } from './fileOfferCards';
import { closeFileOffer, dropFileOfferCard, noteFileOffer, openFileOffers, setFileOffers } from '../services/fileOffers';

const list = (count: number) => Array.from({ length: count }, (_, i) => ({
    attachment_index: i, filename: `clip${i}.mp4`, size_bytes: 1000 + i, mime_type: 'video/mp4',
}));

function offer(index: number, extra: Partial<FileTransferOfferEvent> = {}): FileTransferOfferEvent {
    return {
        transfer_id: `t${index}`, node_id: 'dora', sender_name: 'Dora', filename: `clip${index}.mp4`,
        size_bytes: 1000 + index, mime_type: 'video/mp4', bundle_message_id: 'm1', attachment_index: index,
        attachment_count: 5, attachment_list: list(5), answer_seconds_left: 120, ...extra,
    } as FileTransferOfferEvent;
}
const cardsNow = () => fileOfferCards(get(openFileOffers));

beforeEach(() => openFileOffers.set([]));

describe('one card per message', () => {
    it('shows all five files of a message while only three are offered', () => {
        [0, 1, 2].forEach((i) => noteFileOffer(offer(i)));
        const [card, ...others] = cardsNow();
        expect(others).toEqual([]);
        expect(card.rows.map((r) => r.filename)).toEqual(list(5).map((f) => f.filename));
        expect(card.rows.map((r) => r.transferId)).toEqual(['t0', 't1', 't2', undefined, undefined]);
        expect(card.totalBytes).toBe(5010);
        expect(card.announcedCount).toBe(0);
    });

    it('accepts all: the open offers by id, the ones to come by index', () => {
        [0, 1, 2].forEach((i) => noteFileOffer(offer(i)));
        expect(answerOf(cardsNow()[0], new Set())).toEqual({
            accept: ['t0', 't1', 't2'], reject: [], accept_listed: [3, 4], reject_listed: [],
        });
    });

    it('takes the ticked files and refuses the others, offered or not', () => {
        [0, 1, 2].forEach((i) => noteFileOffer(offer(i)));
        const [card] = cardsNow();
        const unticked = new Set([card.rows[1].key, card.rows[4].key]);
        expect(answerOf(card, unticked)).toEqual({
            accept: ['t0', 't2'], reject: ['t1'], accept_listed: [3], reject_listed: [4],
        });
    });

    it('keeps a tick where it was put when a listed file becomes an offered one', () => {
        noteFileOffer(offer(0));
        const before = cardsNow()[0];
        noteFileOffer(offer(3));
        const after = cardsNow()[0];
        expect(after.key).toBe(before.key);
        expect(after.rows.map((r) => r.key)).toEqual(before.rows.map((r) => r.key));
    });

    it.each([
        ['another sender', { node_id: 'evan' }],
        ['another message', { bundle_message_id: 'm2' }],
        ['a group', { group_id: 'group-1' }],
        ['another list', { attachment_list: list(4) }],
    ])('asks separately for %s', (_what, extra) => {
        noteFileOffer(offer(0));
        noteFileOffer(offer(1, { transfer_id: 'other', ...extra }));
        expect(cardsNow()).toHaveLength(2);
    });

    it('is one file and one row for a single file', () => {
        noteFileOffer(offer(0, { attachment_count: 1, attachment_list: list(1) }));
        const [card] = cardsNow();
        expect(card.rows).toHaveLength(1);
        expect(answerOf(card, new Set()).accept).toEqual(['t0']);
    });
});

describe('a sender without the list', () => {
    const old = (i: number) => offer(i, { attachment_list: undefined });

    it('keeps every open offer and says how many files the message has', () => {
        [1, 0, 2].forEach((i) => noteFileOffer(old(i)));
        const [card] = cardsNow();
        expect(card.rows.map((r) => r.transferId)).toEqual(['t0', 't1', 't2']);
        expect(card.announcedCount).toBe(5);
    });

    it('says nothing of more files when all of them are here', () => {
        [0, 1, 2, 3, 4].forEach((i) => noteFileOffer(old(i)));
        expect(cardsNow()[0].announcedCount).toBe(0);
    });

    it('is a card per offer when the offers name no message', () => {
        const bare = { bundle_message_id: undefined, attachment_index: undefined, attachment_count: undefined, attachment_list: undefined };
        [0, 1].forEach((i) => noteFileOffer(offer(i, bare)));
        expect(cardsNow().map((c) => c.rows.length)).toEqual([1, 1]);
    });
});

describe('an offer that ends without an answer', () => {
    it('is a closed row while its message has another open offer, and is not answered', () => {
        [0, 1].forEach((i) => noteFileOffer(offer(i, { attachment_count: 2, attachment_list: list(2) })));
        closeFileOffer('t0', 'no_answer');
        const [card] = cardsNow();
        expect(card.rows.map((r) => r.closed)).toEqual(['no_answer', undefined]);
        expect(card.totalBytes).toBe(1001);
        expect(answerOf(card, new Set()).accept).toEqual(['t1']);
    });

    it('takes its card with it when it was the last, and leaves the next message', () => {
        noteFileOffer(offer(0));
        noteFileOffer(offer(0, { transfer_id: 'x', bundle_message_id: 'm2' }));
        closeFileOffer('t0', 'user_cancelled');
        expect(cardsNow().map((c) => c.offer.transfer_id)).toEqual(['x']);
    });

    it('leaves no stale card when the offer was accepted without its own answer', () => {
        noteFileOffer(offer(0, { bundle_message_id: 'm2', attachment_count: 1, attachment_list: list(1) }));
        closeFileOffer('t0', 'accepted');
        expect(cardsNow()).toEqual([]);
    });

    it('changes nothing for a transfer that is no open offer', () => {
        const offers = [offer(0)] as OpenFileOffer[];
        expect(withOfferClosed(offers, 'unknown', 'no_answer')).toBe(offers);
    });
});

describe('the list of open offers', () => {
    it('replaces an offer it already holds', () => {
        expect(withOffer(withOffer([], offer(0)), offer(0))).toHaveLength(1);
    });

    it('dates an offer by the seconds core says it has left', () => {
        noteFileOffer(offer(0, { answer_seconds_left: 90 }), 1_000);
        expect(cardsNow()[0].expiresAt).toBe(91_000);
    });

    it('lapses with the first of its offers', () => {
        noteFileOffer(offer(1, { answer_seconds_left: 100 }), 0);
        noteFileOffer(offer(0, { answer_seconds_left: 40 }), 0);
        expect(cardsNow()[0].expiresAt).toBe(40_000);
    });

    it('is replaced by what core holds after a reload', () => {
        noteFileOffer(offer(0));
        setFileOffers([offer(1), offer(2)]);
        expect(get(openFileOffers).map((o) => o.transfer_id)).toEqual(['t1', 't2']);
    });

    it('drops an answered card whole and keeps the others', () => {
        noteFileOffer(offer(0));
        noteFileOffer(offer(1));
        noteFileOffer(offer(0, { transfer_id: 'x', node_id: 'evan' }));
        dropFileOfferCard(cardsNow()[0]);
        expect(get(openFileOffers).map((o) => o.transfer_id)).toEqual(['x']);
    });
});

describe('the time left', () => {
    it.each([[120_000, '2:00'], [61_000, '1:01'], [500, '0:01'], [0, '0:00'], [-5_000, '0:00']])(
        '%i ms reads %s', (left, text) => expect(timeLeftText(10_000 + left, 10_000)).toBe(text));
    it('is empty when the deadline is not known', () => expect(timeLeftText(undefined, 0)).toBe(''));
});
