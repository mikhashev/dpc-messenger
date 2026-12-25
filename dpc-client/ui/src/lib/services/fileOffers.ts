// Incoming file offers waiting for the person: every one of them, until it is
// answered, lapses or is withdrawn. Shown by FileApprovalDialog, one card per message.

import { writable } from 'svelte/store';
import type { FileTransferOfferEvent } from '$lib/types';
import { withOffer, withOfferClosed, type FileOfferCard, type OpenFileOffer } from '../utils/fileOfferCards';

export const openFileOffers = writable<OpenFileOffer[]>([]);

function dated(offer: FileTransferOfferEvent, now: number): OpenFileOffer {
    const left = offer.answer_seconds_left;
    return typeof left === 'number' ? { ...offer, expires_at: now + left * 1000 } : { ...offer };
}

export function noteFileOffer(offer: FileTransferOfferEvent, now: number = Date.now()): void {
    openFileOffers.update((offers) => withOffer(offers, dated(offer, now)));
}

/** The offers core says are open: after a reload or a reconnect, in place of what was known. */
export function setFileOffers(offers: FileTransferOfferEvent[], now: number = Date.now()): void {
    openFileOffers.set(offers.map((offer) => dated(offer, now)));
}

export function closeFileOffer(transferId: string, reason: string): void {
    openFileOffers.update((offers) => withOfferClosed(offers, transferId, reason));
}

/** The person answered: the card goes at once, whatever core still has to do. */
export function dropFileOfferCard(card: FileOfferCard): void {
    const answered = new Set(card.rows.map((row) => row.transferId));
    openFileOffers.update((offers) => offers.filter((o) => !answered.has(o.transfer_id)));
}
