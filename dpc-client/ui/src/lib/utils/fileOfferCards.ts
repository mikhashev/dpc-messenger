// The questions "take these files?" as the floating card shows them: one per message.
//
// A sender keeps a few uploads open at a time, so the files of one message are
// offered over minutes. Its offers carry the message's id and, from DPTP 1.23, a
// list of every file it is about to offer (`attachment_list`). The card is made of
// that list: a row with an open offer is answered by its transfer id, a row still to
// come by its index, and core applies the answer when the offer arrives.
//
// An older sender sends no list. Its card holds the offers that are open, says how
// many files the message has, and the rest are asked about when they are offered.

import type { FileTransferOfferEvent } from '$lib/types';

/** An offer waiting for the person, with the moment it lapses (ms, this window's clock). */
export type OpenFileOffer = FileTransferOfferEvent & {
    expires_at?: number;
    /** Lapsed, withdrawn or accepted elsewhere while other files of its message are still open. */
    closed?: string;
};

export interface FileOfferRow {
    /** Stable while a listed file becomes an offered one, so a tick stays where it was put. */
    key: string;
    filename: string;
    sizeBytes: number;
    transferId?: string;
    index?: number;
    closed?: string;
}

export interface FileOfferCard {
    key: string;
    /** The first open offer: who sent it, in which group, and why it is asked about. */
    offer: OpenFileOffer;
    rows: FileOfferRow[];
    totalBytes: number;
    /** Files of the message when the card cannot name them all; 0 when it does. */
    announcedCount: number;
    expiresAt?: number;
}

/** What an offer is asked together with: its message, and within it the same list. */
export function offerCardKey(offer: FileTransferOfferEvent): string {
    if (!offer.bundle_message_id) return `offer:${offer.transfer_id}`;
    return JSON.stringify([offer.node_id, offer.group_id ?? '', offer.bundle_message_id, offer.attachment_list ?? null]);
}

function cardOf(key: string, offers: OpenFileOffer[]): FileOfferCard {
    const open = offers.filter((o) => !o.closed);
    const rowKey = (index: number | undefined, id: string) => (typeof index === 'number' ? `file:${index}` : id);
    const offered = new Map(offers.map((o) => [rowKey(o.attachment_index, o.transfer_id), o]));
    const rowOf = (o: OpenFileOffer): FileOfferRow => ({
        key: rowKey(o.attachment_index, o.transfer_id),
        filename: o.filename, sizeBytes: o.size_bytes, transferId: o.transfer_id, index: o.attachment_index,
        ...(o.closed ? { closed: o.closed } : {}),
    });
    const listed = open[0].attachment_list;
    const rows: FileOfferRow[] = listed
        ? listed.map((f) => {
            const offer = offered.get(rowKey(f.attachment_index, ''));
            return offer ? rowOf(offer) : {
                key: rowKey(f.attachment_index, ''), filename: f.filename, sizeBytes: f.size_bytes, index: f.attachment_index,
            };
        })
        : offers.map(rowOf).sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
    const count = open[0].attachment_count ?? 1;
    const deadlines = open.map((o) => o.expires_at).filter((t): t is number => typeof t === 'number');
    return {
        key,
        offer: open[0],
        rows,
        totalBytes: rows.filter((r) => !r.closed).reduce((sum, r) => sum + (r.sizeBytes || 0), 0),
        announcedCount: !listed && count > rows.length ? count : 0,
        ...(deadlines.length ? { expiresAt: Math.min(...deadlines) } : {}),
    };
}

/** The questions, oldest first. */
export function fileOfferCards(offers: OpenFileOffer[]): FileOfferCard[] {
    const byKey = new Map<string, OpenFileOffer[]>();
    for (const offer of offers) {
        const key = offerCardKey(offer);
        byKey.set(key, [...(byKey.get(key) ?? []), offer]);
    }
    return [...byKey.entries()]
        .filter(([, group]) => group.some((o) => !o.closed))
        .map(([key, group]) => cardOf(key, group));
}

/** The offers with `offer` added; one already known is replaced, never doubled. */
export function withOffer(offers: OpenFileOffer[], offer: OpenFileOffer): OpenFileOffer[] {
    return offers.some((o) => o.transfer_id === offer.transfer_id)
        ? offers.map((o) => (o.transfer_id === offer.transfer_id ? offer : o))
        : [...offers, offer];
}

/**
 * The offers once one of them ended without this card's answer. It stays as a
 * closed row while its message has another open offer, and goes with the last one.
 */
export function withOfferClosed(offers: OpenFileOffer[], transferId: string, reason: string): OpenFileOffer[] {
    const ended = offers.find((o) => o.transfer_id === transferId);
    if (!ended) return offers;
    const key = offerCardKey(ended);
    const next = offers.map((o) => (o === ended ? { ...o, closed: reason } : o));
    const stillOpen = next.some((o) => !o.closed && offerCardKey(o) === key);
    return stillOpen ? next : next.filter((o) => offerCardKey(o) !== key);
}

export interface FileOfferAnswer {
    accept: string[];
    reject: string[];
    accept_listed: number[];
    reject_listed: number[];
}

/** The card's answer: the rows left ticked are taken, the others refused. */
export function answerOf(card: FileOfferCard, unticked: ReadonlySet<string>): FileOfferAnswer {
    const answer: FileOfferAnswer = { accept: [], reject: [], accept_listed: [], reject_listed: [] };
    for (const row of card.rows) {
        if (row.closed) continue;
        const taken = !unticked.has(row.key);
        if (row.transferId) (taken ? answer.accept : answer.reject).push(row.transferId);
        else if (typeof row.index === 'number') (taken ? answer.accept_listed : answer.reject_listed).push(row.index);
    }
    return answer;
}

/** `1:43`, or '' when the deadline is not known. */
export function timeLeftText(expiresAt: number | undefined, now: number): string {
    if (typeof expiresAt !== 'number') return '';
    const seconds = Math.max(0, Math.ceil((expiresAt - now) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}
