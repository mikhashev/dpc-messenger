import { beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import type { KnowledgeCommitProposal, KnowledgeCommitResultEvent, NewSessionProposalEvent, NewSessionResultEvent } from '$lib/types';
import { knowledgeCommitProposal } from './knowledge';
import { leaveVote, noteProposal, noteResult, openVotes, resultOnScreen, showResult, voterName, voteResults } from './openVotes';
import {
    leaveSessionVote, noteSessionProposal, noteSessionResult, noteSessionVote, notAnswered, openSessionVotes,
    sessionResultText, sessionVoteNotice, sessionVoteOfChat, sessionVoteOnScreen, setSessionVotesOfChat, showSessionVote,
} from './openSessionVotes';
import page from '../../routes/+page.svelte?raw';
import chatPanel from '../panels/ChatPanel.svelte?raw';
import eventsPanel from '../panels/SessionEventsPanel.svelte?raw';
import dialog from '../components/NewSessionDialog.svelte?raw';

const ME = 'dpc-node-me';
const BOB = 'dpc-node-bob';
const EVA = 'dpc-node-eva';
const proposal = (id: string, chat = 'group-1', by = BOB): NewSessionProposalEvent =>
    ({ proposal_id: id, conversation_id: chat, initiator_node_id: by, timestamp: 't', participants: [ME, BOB, EVA] });
const result = (id: string, more: Partial<NewSessionResultEvent> = {}): NewSessionResultEvent =>
    ({ proposal_id: id, result: 'rejected', conversation_id: 'group-1', ...more });
const arrive = (id: string, chat?: string, by?: string) => noteSessionProposal(proposal(id, chat, by), ME);
const onScreen = () => get(sessionVoteOnScreen)?.proposal.proposal_id ?? null;
const held = () => get(openSessionVotes).map((v) => v.proposal.proposal_id);
const names = (id: string) => ({ [BOB]: `Bob | ${BOB}`, [EVA]: 'Eva' })[id] ?? id;

beforeEach(() => {
    openVotes.set([]); openSessionVotes.set([]); leaveSessionVote(); voteResults.set([]); knowledgeCommitProposal.set(null);
});

describe('a New Session vote outlives its dialog', () => {
    it('opens by itself, is closed, and is opened again from its chat, also after the own answer', () => {
        arrive('s1');
        expect(onScreen()).toBe('s1');
        leaveSessionVote();
        expect(onScreen()).toBeNull();
        expect(sessionVoteOfChat(get(openSessionVotes), 'group-1', ME)?.proposal.proposal_id).toBe('s1');
        noteSessionVote({ proposal_id: 's1', voter_node_id: ME, vote: true });
        showSessionVote('s1');
        expect(onScreen()).toBe('s1');
        noteSessionResult(result('s1'), ME);
        expect(onScreen()).toBeNull();
        showSessionVote('s1');
        expect(onScreen()).toBeNull();
    });

    it("the author's own vote does not open by itself", () => {
        arrive('s1', 'group-1', ME);
        expect(onScreen()).toBeNull();
        expect(held()).toEqual(['s1']);
    });

    it('two chats: the second follows the first instead of replacing it', () => {
        arrive('s1');
        arrive('s2', 'group-2');
        expect(onScreen()).toBe('s1');
        leaveSessionVote();
        expect(onScreen()).toBe('s2');
    });

    it('waits for a knowledge vote or its result being read', () => {
        knowledgeCommitProposal.set({ proposal_id: 'k' } as unknown as KnowledgeCommitProposal);
        arrive('s1');
        expect(onScreen()).toBeNull();
        voteResults.set([{ proposal_id: 'k' } as unknown as KnowledgeCommitResultEvent]);
        knowledgeCommitProposal.set(null);
        expect(onScreen()).toBeNull();
        voteResults.set([]);
        expect(onScreen()).toBe('s1');
    });
});

describe('a knowledge vote does not open over a New Session vote being read', () => {
    const knowledge = (id: string) => ({ proposal_id: id, conversation_id: 'group-2', proposed_by: BOB }) as unknown as KnowledgeCommitProposal;
    const ended = (id: string) => ({ proposal_id: id, status: 'approved' }) as unknown as KnowledgeCommitResultEvent;
    const knowledgeOnScreen = () => get(knowledgeCommitProposal)?.proposal_id ?? null;

    it('it follows once the dialog is closed, and the next New Session vote waits for it in turn', () => {
        arrive('s1');
        noteProposal(knowledge('k1'));
        arrive('s2', 'group-3');
        expect([onScreen(), knowledgeOnScreen()]).toEqual(['s1', null]);
        leaveSessionVote();
        expect([onScreen(), knowledgeOnScreen()]).toEqual([null, 'k1']);
        leaveVote();
        expect([onScreen(), knowledgeOnScreen()]).toEqual(['s2', null]);
    });

    it('a result waits too, also when the New Session vote ends by itself, unless the person asked for it', () => {
        arrive('s1');
        noteResult(ended('k1'));
        expect(get(resultOnScreen)).toBeNull();
        noteSessionResult(result('s1'), ME);
        expect(get(resultOnScreen)?.proposal_id).toBe('k1');
        voteResults.set([]);
        arrive('s2');
        showResult(ended('k2'));
        expect(get(resultOnScreen)?.proposal_id).toBe('k2');
        expect(dialog).toContain("!$resultOnScreen && e.key === 'Escape'");
    });
});

describe('which votes are open', () => {
    it('a new one of the same author replaces its earlier, of another author stands beside it', () => {
        arrive('s1');
        arrive('s2');
        expect(held()).toEqual(['s2']);
        arrive('s3', 'group-1', EVA);
        expect(held()).toEqual(['s2', 's3']);
    });

    it('an approved one ends every vote of its chat, a refused one only itself', () => {
        arrive('s1');
        arrive('s2', 'group-1', EVA);
        arrive('s3', 'group-2');
        noteSessionResult(result('s1'), ME);
        expect(held()).toEqual(['s2', 's3']);
        arrive('s4');
        noteSessionResult(result('s2', { result: 'approved' }), ME);
        expect(held()).toEqual(['s3']);
    });

    it('a 1:1 vote belongs to the chat with its author, or with the peer it was sent to', () => {
        arrive('s1', ME, BOB);
        arrive('s2', EVA, ME);
        expect(sessionVoteOfChat(get(openSessionVotes), BOB, ME)?.proposal.proposal_id).toBe('s1');
        expect(sessionVoteOfChat(get(openSessionVotes), EVA, ME)?.proposal.proposal_id).toBe('s2');
        expect(sessionVoteOfChat(get(openSessionVotes), '', ME)).toBeNull();
    });

    it("takes the backend's answer for one chat and keeps what came while it travelled", () => {
        arrive('gone');
        arrive('other', 'group-2');
        const asked = new Set(held());
        arrive('new', 'group-1', EVA);
        setSessionVotesOfChat('group-1', ME, [{ proposal: proposal('found', 'group-1', ME), votes: { [ME]: true } }], asked);
        expect(held()).toEqual(['other', 'new', 'found']);
        leaveSessionVote();
        leaveSessionVote();
        expect(onScreen()).toBeNull();
    });
});

describe('what the person is told', () => {
    it('the notice says whose answer is missing', () => {
        arrive('s1');
        const vote = () => get(openSessionVotes)[0];
        expect(notAnswered(vote().proposal.participants, vote().votes)).toEqual([ME, EVA]);
        expect(sessionVoteNotice(vote(), ME)).toContain('waiting for your answer');
        noteSessionVote({ proposal_id: 's1', voter_node_id: ME, vote: false });
        expect(sessionVoteNotice(vote(), ME)).toContain('still to answer: 1');
    });

    it('cuts a long node id and leaves a short one as it is', () => {
        expect(voterName('dpc-node-0123456789ab', '', (id) => id)).toBe('dpc-node-0123456789a…');
        expect(voterName('dpc-node-0123456789a', '', (id) => id)).toBe('dpc-node-0123456789a');
    });

    it('a refusal names who was against', () => {
        const text = sessionResultText(result('s1', {
            participants: [ME, BOB, EVA], votes: { [ME]: true, [BOB]: false, [EVA]: true },
            vote_tally: { approve: 2, reject: 1, total: 3 },
        }), ME, names);
        expect(text).toContain('Against: Bob.');
        expect(text).not.toContain('before');
    });

    it('a vote ended by an older node names who was silent', () => {
        const text = sessionResultText(result('s1', {
            participants: [ME, BOB, EVA], votes: { [ME]: true }, vote_tally: { approve: 1, reject: 0, total: 1 },
        }), ME, names);
        expect(text).toContain('before these answered: Bob, Eva.');
        expect(text).not.toContain('Against');
    });

    it('does not call silent whoever answered another node', () => {
        const text = sessionResultText(result('s1', {
            participants: [ME, BOB], votes: { [ME]: true }, vote_tally: { approve: 1, reject: 1, total: 2 },
        }), ME, names);
        expect(text).toBe('New Session was not approved, so the history stays.');
    });

    it('a withdrawal names its author and is not told to them; an approval is seen by the empty chat', () => {
        expect(sessionResultText(result('s1', { withdrawn: true, initiator_node_id: BOB }), ME, names)).toBe('Bob withdrew the New Session.');
        expect(sessionResultText(result('s1', { withdrawn: true, initiator_node_id: ME }), ME, names)).toBeNull();
        expect(sessionResultText(result('s1', { withdrawn: true }), ME, names)).toBe('Its author withdrew the New Session.');
        expect(sessionResultText(result('s1', { result: 'approved' }), ME, names)).toBeNull();
    });
});

describe('the window is wired to it', () => {
    it('the chat opens the vote again and the dialog promises no time limit', () => {
        expect(chatPanel).toContain('showSessionVote(sessionVote.proposal.proposal_id)');
        expect(page).toContain('vote={$sessionVoteOnScreen}');
        expect(page).toContain('on:close={leaveSessionVote}');
        expect(page).toContain('on:withdraw={handleWithdrawSession}');
        expect(dialog).toContain('There is no time limit');
        expect(dialog).not.toContain('60 second');
    });

    it('a vote that was not approved is said until the person closes it', () => {
        expect(eventsPanel).toContain('onNotApproved(message, ended.conversation_id)');
        const toast = page.slice(page.indexOf('message={sessionsNotApproved[0].text}'));
        expect(toast.slice(0, 120)).toContain('duration={0}');
    });
});
