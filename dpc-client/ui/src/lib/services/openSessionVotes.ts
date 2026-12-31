// src/lib/services/openSessionVotes.ts
// New Session votes still open on this node, and which of them the dialog shows. A vote has
// no deadline: it stays here until its result, so the dialog can be closed and opened again.

import { derived, get, writable } from 'svelte/store';
import type { NewSessionProposalEvent, NewSessionResultEvent } from '$lib/types';
import { knowledgeCommitProposal } from './knowledge';
import { sessionVoteOpen, voterName, voteResults } from './openVotes';

export interface OpenSessionVote {
    proposal: NewSessionProposalEvent;
    /** node id → its answer; the author's yes comes with the proposal. */
    votes: Record<string, boolean>;
    /** The dialog has shown it, or it is this node's own: it does not open by itself. */
    shown: boolean;
}

/** A row of `new_session` in the answer of `get_open_proposals`. */
export type OpenSessionVoteRow = Pick<OpenSessionVote, 'proposal' | 'votes'>;

const idOf = (vote: OpenSessionVoteRow) => vote.proposal.proposal_id;

export const openSessionVotes = writable<OpenSessionVote[]>([]);
const onScreenId = writable<string | null>(null);

/** What the dialog shows, or null. */
export const sessionVoteOnScreen = derived(
    [openSessionVotes, onScreenId],
    ([votes, id]) => votes.find((v) => idOf(v) === id) ?? null,
);
sessionVoteOnScreen.subscribe((vote) => sessionVoteOpen.set(vote !== null));

/** The chat of a proposal on this node: a 1:1 proposal from a peer names it by our id. */
export function chatOfSessionVote(proposal: NewSessionProposalEvent, selfNodeId: string): string {
    const chat = proposal.conversation_id ?? '';
    return selfNodeId && chat === selfNodeId ? proposal.initiator_node_id : chat;
}

export function sessionVoteOfChat(votes: OpenSessionVote[], chatId: string, selfNodeId: string): OpenSessionVote | null {
    return votes.find((v) => !!chatId && chatOfSessionVote(v.proposal, selfNodeId) === chatId) ?? null;
}

/** The participants whose answer has not arrived here. */
export function notAnswered(participants: string[] | undefined, votes: Record<string, boolean> | undefined): string[] {
    return (participants ?? []).filter((node) => votes?.[node] === undefined);
}

export function sessionVoteNotice(vote: OpenSessionVote, selfNodeId: string): string {
    const until = 'Messages written before it is approved are cleared with the rest of the history.';
    if (vote.votes[selfNodeId] === undefined) return `A New Session is waiting for your answer. ${until}`;
    return `New Session vote; still to answer: ${notAnswered(vote.proposal.participants, vote.votes).length}. ${until}`;
}

/** Why the chat was not cleared, in words; null when it was, or when this person withdrew it. */
export function sessionResultText(
    result: NewSessionResultEvent, selfNodeId: string, nameOf: (nodeId: string) => string,
): string | null {
    if (result.result === 'approved') return null;
    const name = (node: string) => voterName(node, selfNodeId, nameOf);
    const names = (nodes: string[]) => nodes.map(name).join(', ');
    if (result.withdrawn) {
        const author = result.initiator_node_id ?? '';
        return author === selfNodeId ? null : `${author ? name(author) : 'Its author'} withdrew the New Session.`;
    }
    const against = Object.keys(result.votes ?? {}).filter((node) => result.votes?.[node] === false);
    const silent = notAnswered(result.participants, result.votes);
    // The tally counts answers that did not reach this node.
    const everyoneAnswered = (result.vote_tally?.total ?? 0) >= (result.participants?.length ?? 0);
    return [
        'New Session was not approved, so the history stays.',
        against.length ? `Against: ${names(against)}.` : '',
        silent.length && !everyoneAnswered
            ? `The vote was ended before these answered: ${names(silent)}. A node on an older version ends it after a minute.`
            : '',
    ].filter(Boolean).join(' ');
}

export function showSessionVote(proposalId: string): void {
    openSessionVotes.update((all) => all.map((v) => (idOf(v) === proposalId ? { ...v, shown: true } : v)));
    onScreenId.set(proposalId);
}

/** Take the dialog off the screen; the vote goes on. */
export function leaveSessionVote(): void {
    onScreenId.set(null);
    showNext();
}

/** A vote nobody saw opens by itself, but never over something that is being read. */
function showNext(): void {
    if (get(sessionVoteOnScreen) || get(knowledgeCommitProposal) || get(voteResults).length) return;
    const next = get(openSessionVotes).find((v) => !v.shown);
    if (next) showSessionVote(idOf(next));
}
knowledgeCommitProposal.subscribe(showNext);
voteResults.subscribe(showNext);

export function noteSessionProposal(proposal: NewSessionProposalEvent, selfNodeId: string): void {
    const author = proposal.initiator_node_id;
    openSessionVotes.update((all) => [
        // An author has one open vote per chat, so its new proposal replaces the earlier.
        ...all.filter((v) => idOf(v) !== proposal.proposal_id
            && !(v.proposal.conversation_id === proposal.conversation_id && v.proposal.initiator_node_id === author)),
        { proposal, votes: author === selfNodeId ? {} : { [author]: true }, shown: author === selfNodeId },
    ]);
    showNext();
}

export function noteSessionVote(event: { proposal_id: string; voter_node_id: string; vote: boolean }): void {
    openSessionVotes.update((all) => all.map((v) => (idOf(v) === event.proposal_id
        ? { ...v, votes: { ...v.votes, [event.voter_node_id]: event.vote } }
        : v)));
}

/** The vote ended. An approved one ends every other vote of its chat: that session is over. */
export function noteSessionResult(result: NewSessionResultEvent, selfNodeId: string): void {
    const ended = get(openSessionVotes).find((v) => idOf(v) === result.proposal_id);
    const chat = ended ? chatOfSessionVote(ended.proposal, selfNodeId) : result.conversation_id;
    openSessionVotes.update((all) => all.filter((v) => idOf(v) !== result.proposal_id
        && !(result.result === 'approved' && chatOfSessionVote(v.proposal, selfNodeId) === chat)));
    showNext();
}

/** The backend's answer for one chat; `asked` are the ids held when the question was sent. */
export function setSessionVotesOfChat(chatId: string, selfNodeId: string, rows: OpenSessionVoteRow[], asked: Set<string>): void {
    const answered = new Map(rows.map((r) => [idOf(r), r]));
    openSessionVotes.update((all) => [
        ...all
            .filter((v) => answered.has(idOf(v)) || !asked.has(idOf(v)) || chatOfSessionVote(v.proposal, selfNodeId) !== chatId)
            .map((v) => ({ ...v, votes: answered.get(idOf(v))?.votes ?? v.votes })),
        // Found on asking, so the chat's notice shows it and no dialog opens by itself.
        ...rows.filter((r) => !all.some((v) => idOf(v) === idOf(r))).map((r) => ({ ...r, shown: true })),
    ]);
    showNext();
}
