import { beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import type { KnowledgeCommitProposal, KnowledgeCommitResultEvent } from '$lib/types';
import { knowledgeCommitProposal } from './knowledge';
import {
    lacksExplanation, leaveResult, leaveVote, noteProposal, noteResult, noteVote, openVotes, resultOnScreen, setVotesOfChat, showResult,
    showVote, stillToAnswer, voteNoticeText, voteOfChat, voterName, voteResults,
} from './openVotes';
import page from '../../routes/+page.svelte?raw';
import panel from '../panels/ChatPanel.svelte?raw';
import dialog from '../components/KnowledgeCommitDialog.svelte?raw';
import resultDialog from '../components/VoteResultDialog.svelte?raw';

const ME = 'dpc-node-me';
const BOB = 'dpc-node-bob';
const proposal = (id: string, chat = 'group-1', by = BOB, summary = 's') => ({
    proposal_id: id, conversation_id: chat, proposed_by: by, participants: [ME, BOB], summary, entries: [],
}) as unknown as KnowledgeCommitProposal;
const onScreen = () => get(knowledgeCommitProposal)?.proposal_id ?? null;
const result = (id: string) => ({ proposal_id: id, status: 'approved', topic: id }) as unknown as KnowledgeCommitResultEvent;
const shownResult = () => get(resultOnScreen)?.proposal_id ?? null;
const held = () => get(openVotes).map((v) => v.proposal.proposal_id);
const vote = (id: string, node: string) => noteVote({ proposal_id: id, voter_node_id: node, vote: 'approve' });

beforeEach(() => { openVotes.set([]); voteResults.set([]); knowledgeCommitProposal.set(null); });

describe('a vote outlives its dialog', () => {
    it('is opened again after the dialog was closed, before and after the own vote', () => {
        noteProposal(proposal('p1'));
        expect(onScreen()).toBe('p1');
        leaveVote();
        expect(onScreen()).toBeNull();
        showVote('p1');
        expect(onScreen()).toBe('p1');
        vote('p1', ME);
        leaveVote();
        showVote('p1');
        expect(onScreen()).toBe('p1');
    });

    it('a vote already ended cannot be put on screen', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p1'));
        showVote('p1');
        expect(onScreen()).toBeNull();
    });
});

describe('two chats vote at once', () => {
    it('the second does not replace the one being read and follows once it is closed', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('p2', 'group-2'));
        expect(onScreen()).toBe('p1');
        leaveVote();
        expect(onScreen()).toBe('p2');
        leaveVote();
        expect(onScreen()).toBeNull();
    });

    it('the result of one leaves the other on screen and in its chat', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('p2', 'group-2'));
        noteResult(result('p2'));
        expect(onScreen()).toBe('p1');
        expect(voteOfChat(get(openVotes), 'group-1', ME)?.proposal.proposal_id).toBe('p1');
        expect(voteOfChat(get(openVotes), 'group-2', ME)).toBeNull();
    });
});

describe('a result is on screen', () => {
    it('the vote waiting in another chat opens after the result is closed, not over it', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('p2', 'group-2'));
        noteResult(result('p1'));
        expect(onScreen()).toBeNull();
        leaveResult();
        expect(onScreen()).toBe('p2');
    });

    it('a proposal arriving meanwhile waits too', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p1'));
        noteProposal(proposal('p2'));
        expect(onScreen()).toBeNull();
        leaveResult();
        expect(onScreen()).toBe('p2');
    });

    it('closing it leaves a vote being read alone', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p9'));
        showResult(result('p9'));
        noteProposal(proposal('p2', 'group-2'));
        expect(shownResult()).toBe('p9');
        leaveResult();
        expect(shownResult()).toBeNull();
        expect(onScreen()).toBe('p1');
    });
});

describe('a result comes while another vote is being read', () => {
    it('waits until that vote is closed, and the next vote waits for the result', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('p2', 'group-2'));
        noteResult(result('p9'));
        expect(shownResult()).toBeNull();
        leaveVote();
        expect([shownResult(), onScreen()]).toEqual(['p9', null]);
        leaveResult();
        expect([shownResult(), onScreen()]).toEqual([null, 'p2']);
    });

    it('two of them are shown one after the other, none is lost', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p8'));
        noteResult(result('p9'));
        leaveVote();
        expect(shownResult()).toBe('p8');
        leaveResult();
        expect(shownResult()).toBe('p9');
        leaveResult();
        expect(shownResult()).toBeNull();
    });

    it('a click on the notification shows it at once, also again after it was closed', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p9'));
        showResult(result('p9'));
        expect([shownResult(), onScreen()]).toEqual(['p9', 'p1']);
        leaveResult();
        showResult(result('p9'));
        expect(shownResult()).toBe('p9');
        leaveResult();
        expect([shownResult(), onScreen()]).toEqual([null, 'p1']);
    });

    it('a new proposal of the author still replaces the one being read', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p9'));
        noteProposal(proposal('p2'));
        expect(onScreen()).toBe('p2');
    });

    it('the result of the vote being read opens at once', () => {
        noteProposal(proposal('p1'));
        noteResult(result('p1'));
        expect([shownResult(), onScreen()]).toEqual(['p1', null]);
    });
});

describe('a change request says what to change', () => {
    it('lacks an explanation when empty or blank; other answers need none', () => {
        for (const comment of ['', '  \n', null, undefined]) {
            expect(lacksExplanation('request_changes', comment)).toBe(true);
            expect(lacksExplanation('approve', comment)).toBe(false);
            expect(lacksExplanation('reject', comment)).toBe(false);
        }
        expect(lacksExplanation('request_changes', 'name the source')).toBe(false);
    });

    it('the dialog leads to the field before anything is sent', () => {
        const handler = dialog.slice(dialog.indexOf('function handleVote'), dialog.indexOf('function withdraw'));
        const check = handler.indexOf('lacksExplanation(vote, voteComment)');
        expect(check).toBeGreaterThan(0);
        expect(handler.indexOf('commentField?.focus()')).toBeGreaterThan(check);
        expect(handler.indexOf("dispatch('vote'")).toBeGreaterThan(handler.indexOf('return;', check));
    });

    it('the result says when nothing was explained and names the voter', () => {
        expect(resultDialog).toContain('No explanation given');
        const names = (id: string) => ({ [BOB]: `Bob | ${BOB}`, anna: 'Anna' })[id] ?? id;
        expect(voterName(BOB, ME, names)).toBe('Bob');
        expect(voterName('anna', '', names)).toBe('Anna');
        expect(voterName(ME, ME, names)).toBe('You');
        expect(voterName('dpc-node-0123456789abcdef', ME, names)).toBe('dpc-node-0123456789a…');
    });
});

describe('who is still awaited', () => {
    it('counts the participants without a vote', () => {
        noteProposal(proposal('p1'));
        expect(voteNoticeText(get(openVotes)[0], ME)).toContain('waiting for your vote');
        vote('p1', ME);
        expect(stillToAnswer(get(openVotes)[0])).toEqual([BOB]);
        expect(voteNoticeText(get(openVotes)[0], ME)).toContain('still to answer: 1');
    });

    it('a revision under the same id starts from no votes and shows the new text', () => {
        noteProposal(proposal('p1'));
        vote('p1', ME);
        noteProposal(proposal('p1', 'group-1', BOB, 'revised'));
        expect(stillToAnswer(get(openVotes)[0])).toEqual([ME, BOB]);
        expect(get(knowledgeCommitProposal)?.summary).toBe('revised');
    });
});

describe('a new proposal of the same author in the chat', () => {
    it('replaces the earlier one, another author\'s stays', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('mine', 'group-1', ME));
        noteProposal(proposal('p2'));
        expect(held()).toEqual(['mine', 'p2']);
    });

    it('takes the screen from the one it replaces', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('p2'));
        expect(onScreen()).toBe('p2');
    });
});

describe('what the backend holds', () => {
    it('a reloaded window finds the vote and opens no dialog by itself', () => {
        setVotesOfChat('group-1', ME, [{ proposal: proposal('p1'), votes: { [ME]: { vote: 'approve' } } }], new Set());
        expect(onScreen()).toBeNull();
        expect(stillToAnswer(voteOfChat(get(openVotes), 'group-1', ME)!)).toEqual([BOB]);
    });

    it('a vote the backend lost leaves the chat and the screen, other chats keep theirs', () => {
        noteProposal(proposal('p1'));
        noteProposal(proposal('p2', 'group-2'));
        setVotesOfChat('group-1', ME, [], new Set(['p1', 'p2']));
        expect(held()).toEqual(['p2']);
        expect(onScreen()).toBe('p2');
    });

    it('a vote opened while the answer travelled stays', () => {
        const asked = new Set<string>();
        noteProposal(proposal('p1'));
        setVotesOfChat('group-1', ME, [], asked);
        expect(held()).toEqual(['p1']);
    });

    it('an edit not voted with yet survives the refresh', () => {
        noteProposal(proposal('p1'));
        get(openVotes)[0].proposal.summary = 'edited';
        setVotesOfChat('group-1', ME, [{ proposal: proposal('p1'), votes: {} }], new Set(['p1']));
        expect(get(openVotes)[0].proposal.summary).toBe('edited');
    });
});

it('a 1:1 proposal, which names the chat by our id, is found in the chat with its author', () => {
    noteProposal(proposal('p1', ME));
    expect(voteOfChat(get(openVotes), BOB, ME)?.proposal.proposal_id).toBe('p1');
    expect(voteOfChat(get(openVotes), 'group-1', ME)).toBeNull();
});

describe('the window around it', () => {
    it('the notice stands on its own line above the input, always with the button', () => {
        const notice = panel.indexOf('class="voting-notice"');
        expect(notice).toBeGreaterThan(0);
        expect(notice).toBeLessThan(panel.indexOf('<div class="input-row">'));
        expect(panel.slice(notice, panel.indexOf('<div class="input-row">'))).toContain('Open the vote');
        expect(page).toContain('onOpenVote={showVote}');
    });

    it('only the author is offered to withdraw, and is asked first', () => {
        expect(dialog).toMatch(/canWithdraw = [^;]*proposed_by === selfNodeId/);
        const handler = page.slice(page.indexOf('async function handleWithdrawProposal'));
        expect(handler.indexOf('confirmAsync')).toBeLessThan(handler.indexOf('withdraw_knowledge_proposal'));
    });

    it('a closed dialog keeps the comment and the place for the same proposal', () => {
        expect(dialog).toContain('$: if (proposal && proposal !== editedFor)');
        expect(dialog).toContain('use:keepPlace');
    });
});
