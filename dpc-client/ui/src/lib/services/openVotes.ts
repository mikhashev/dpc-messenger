// src/lib/services/openVotes.ts
// Knowledge votes still open on this node, and which of them the vote dialog shows.
// A vote has no deadline: it stays here until its result, so a person can close the
// dialog and open it again from the chat.

import { derived, get, writable } from 'svelte/store';
import type { KnowledgeCommitProposal, KnowledgeCommitResultEvent } from '$lib/types';
import { knowledgeCommitProposal } from './knowledge';

export interface CountedVote {
    vote: string;
    comment?: string;
}

export interface OpenVote {
    proposal: KnowledgeCommitProposal;
    votes: Record<string, CountedVote>;
    /** The dialog has shown it: only a vote nobody saw opens by itself later. */
    shown: boolean;
}

/** A row of `get_open_proposals`. */
export interface OpenProposalRow {
    proposal: KnowledgeCommitProposal;
    votes?: Record<string, CountedVote>;
}

export const openVotes = writable<OpenVote[]>([]);

/** Results the person has not closed yet, the first one next: no vote opens over it by itself. */
export const voteResults = writable<KnowledgeCommitResultEvent[]>([]);

/** A New Session vote is on screen (openSessionVotes.ts sets it): nothing opens over it by itself. */
export const sessionVoteOpen = writable(false);

/** The person asked for the result, so it may stand over the vote being read. */
const resultAsked = writable(false);

/** What the result dialog shows: a result that came while a vote is read waits for its end. */
export const resultOnScreen = derived(
    [voteResults, knowledgeCommitProposal, sessionVoteOpen, resultAsked],
    ([results, reading, session, asked]) => ((reading || session) && !asked ? null : results[0] ?? null),
);

const idOf = (vote: OpenVote) => vote.proposal.proposal_id;

/** The chat of a proposal on this node: a 1:1 proposal from a peer names it by our id. */
export function chatOfProposal(proposal: KnowledgeCommitProposal, selfNodeId: string): string {
    const chat = proposal.conversation_id ?? '';
    return selfNodeId && chat === selfNodeId ? (proposal.proposed_by ?? chat) : chat;
}

export function voteOfChat(votes: OpenVote[], chatId: string, selfNodeId: string): OpenVote | null {
    return votes.find((v) => !!chatId && chatOfProposal(v.proposal, selfNodeId) === chatId) ?? null;
}

/** The participants whose vote has not been counted here yet. */
export function stillToAnswer(vote: Pick<OpenVote, 'proposal' | 'votes'>): string[] {
    return (vote.proposal.participants ?? []).filter((node) => !vote.votes[node]);
}

export function voteNoticeText(vote: OpenVote, selfNodeId: string): string {
    const next = 'Messages written now go into the next one.';
    if (!vote.votes[selfNodeId]) return `A knowledge commit is waiting for your vote. ${next}`;
    return `You voted on a knowledge commit; still to answer: ${stillToAnswer(vote).length}. ${next}`;
}

/** A change request without a word of explanation tells the author nothing. */
export function lacksExplanation(vote: string, comment: string | null | undefined): boolean {
    return vote === 'request_changes' && !comment?.trim();
}

/** "Bob | dpc-node-…" is the name alone; a node without a name keeps its cut id. */
export function voterName(nodeId: string, selfNodeId: string, nameOf: (id: string) => string): string {
    if (selfNodeId && nodeId === selfNodeId) return 'You';
    const name = nameOf(nodeId).split(' | ')[0].trim();
    if (name && name !== nodeId) return name.slice(0, 40);
    return nodeId.length > 20 ? `${nodeId.slice(0, 20)}…` : nodeId;
}

/** Put a vote on screen: the dialog opens on `knowledgeCommitProposal`. */
export function showVote(proposalId: string): void {
    const vote = get(openVotes).find((v) => idOf(v) === proposalId);
    if (!vote) return;
    openVotes.update((all) => all.map((v) => (idOf(v) === proposalId ? { ...v, shown: true } : v)));
    knowledgeCommitProposal.set(vote.proposal);
}

/** Take the vote off the screen; one that arrived meanwhile and was never shown follows. */
export function leaveVote(): void {
    knowledgeCommitProposal.set(null);
    showNextVote();
}

/** The person closed the result dialog. */
export function leaveResult(): void {
    resultAsked.set(false);
    voteResults.update((all) => all.slice(1));
    showNextVote();
}

/** The person clicked the notification of a result, also of one closed before. */
export function showResult(result: KnowledgeCommitResultEvent): void {
    voteResults.update((all) => [result, ...all.filter((r) => r.proposal_id !== result.proposal_id)]);
    resultAsked.set(true);
}

function showNextVote(): void {
    if (get(voteResults).length || get(knowledgeCommitProposal) || get(sessionVoteOpen)) return;
    const next = get(openVotes).find((v) => !v.shown);
    if (next) showVote(idOf(next));
}
sessionVoteOpen.subscribe((open) => { if (!open) showNextVote(); });

/** A proposal arrived, or a revision of one: its votes start from nothing. */
export function noteProposal(proposal: KnowledgeCommitProposal): void {
    openVotes.update((all) => [
        // An author has one open vote per chat, so its new proposal replaces the earlier.
        ...all.filter((v) => idOf(v) !== proposal.proposal_id
            && !(v.proposal.conversation_id === proposal.conversation_id
                && v.proposal.proposed_by === proposal.proposed_by)),
        { proposal, votes: {}, shown: false },
    ]);
    const onScreen = get(knowledgeCommitProposal);
    // Another vote being read is not replaced under the reader's hands.
    if (!onScreen && (get(voteResults).length || get(sessionVoteOpen))) return;
    if (!onScreen || !get(openVotes).some((v) => idOf(v) === onScreen.proposal_id)
        || onScreen.proposal_id === proposal.proposal_id) {
        showVote(proposal.proposal_id);
    }
}

export function noteVote(event: { proposal_id: string; voter_node_id: string; vote: string; comment?: string }): void {
    openVotes.update((all) => all.map((v) => (idOf(v) === event.proposal_id
        ? { ...v, votes: { ...v.votes, [event.voter_node_id]: { vote: event.vote, comment: event.comment } } }
        : v)));
}

/** The vote ended; the vote dialog leaves only if it showed this one. */
export function noteResult(result: KnowledgeCommitResultEvent): void {
    const proposalId = result.proposal_id;
    voteResults.update((all) => [...all.filter((r) => r.proposal_id !== proposalId), result]);
    openVotes.update((all) => all.filter((v) => idOf(v) !== proposalId));
    if (get(knowledgeCommitProposal)?.proposal_id === proposalId) leaveVote();
}

/**
 * What the backend answered for one chat. `asked` are the ids held when the question was
 * sent: a vote that opened while the answer travelled is not in it and stays.
 */
export function setVotesOfChat(chatId: string, selfNodeId: string, rows: OpenProposalRow[], asked: Set<string>): void {
    const held = get(openVotes);
    const answered = new Set(rows.map((r) => r.proposal.proposal_id));
    const gone = held.filter((v) => chatOfProposal(v.proposal, selfNodeId) === chatId
        && asked.has(idOf(v)) && !answered.has(idOf(v)));
    const kept = held.filter((v) => !gone.includes(v)).map((v) => {
        const row = rows.find((r) => r.proposal.proposal_id === idOf(v));
        // The held proposal stays: it may carry an edit the person has not voted with yet.
        return row ? { ...v, votes: row.votes ?? {} } : v;
    });
    const added = rows
        .filter((r) => !held.some((v) => idOf(v) === r.proposal.proposal_id))
        // Found on asking, so the chat's notice shows it and no dialog opens by itself.
        .map((r) => ({ proposal: r.proposal, votes: r.votes ?? {}, shown: true }));
    openVotes.set([...kept, ...added]);
    const onScreen = get(knowledgeCommitProposal)?.proposal_id;
    if (onScreen && gone.some((v) => idOf(v) === onScreen)) leaveVote();
}
