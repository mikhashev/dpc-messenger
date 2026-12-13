/**
 * The mark under an agent answer that reported actions its turn never performed
 * (history `unbacked_claim`, dpc_agent/unbacked_claim.py): read from the record the
 * same way on the live response and on the reload, and drawn in the answer's header
 * in place of "no actions".
 */

import { describe, it, expect } from 'vitest';
import { UNBACKED_CLAIM_MARK, unbackedClaimOf, unbackedClaimTitle } from './unbackedClaim';
import { mapBackendMessage } from './messageMapper';
import { applyAiQueryResponse } from './aiQueryResponse';
import panel from '../components/AgentProgressCollapsible.svelte?raw';
import list from '../components/ChatMessageList.svelte?raw';
import router from '../panels/MessageRouterPanel.svelte?raw';
import agentPanel from '../panels/AgentPanel.svelte?raw';

const MARK = { claims: ['queued'], traces: ['comfy_bf24684c0c11', 'running=1'] };

describe('the record field is read, or left out', () => {
    it('keeps the claims and the traces', () => {
        expect(unbackedClaimOf(MARK)).toEqual(MARK);
    });

    it('a mark with only traces, or only claims, is still a mark', () => {
        expect(unbackedClaimOf({ traces: ['comfy_bf24684c0c11'] })).toEqual({ claims: [], traces: ['comfy_bf24684c0c11'] });
        expect(unbackedClaimOf({ claims: ['saved'] })).toEqual({ claims: ['saved'], traces: [] });
    });

    it('an old record, an empty mark or a wrong shape draws nothing', () => {
        for (const value of [undefined, null, {}, { claims: [], traces: [] }, [], 'queued', { claims: [1, ''] }]) {
            expect(unbackedClaimOf(value)).toBeUndefined();
        }
    });

    it('the tooltip names what matched', () => {
        const title = unbackedClaimTitle(MARK);
        expect(title).toContain('No tool was called in this turn');
        expect(title).toContain('reported: queued');
        expect(title).toContain('comfy_bf24684c0c11');
    });
});

describe('the reload and the live response carry it alike', () => {
    it('mapBackendMessage reads it off the record', () => {
        const mapped = mapBackendMessage({ id: 'm1', role: 'assistant', content: 'queued', unbacked_claim: MARK });
        expect(mapped.unbacked_claim).toEqual(MARK);
        expect(mapBackendMessage({ id: 'm2', role: 'assistant', content: 'fine' }).unbacked_claim).toBeUndefined();
    });

    it('applyAiQueryResponse puts it on the placeholder it fills', () => {
        const hist: any[] = [{ id: 'p', commandId: 'c1', sender: 'ai', text: '' }];
        const { messages } = applyAiQueryResponse(hist, {
            responseCommandId: 'c1', sender: 'ai', text: 'queued', userMsgIndex: 0, assistantMsgIndex: 2,
            unbackedClaim: MARK,
        });
        expect(messages[0].unbacked_claim).toEqual(MARK);
    });

    it('and on the stored record a reload already placed', () => {
        const hist: any[] = [{ id: 'm1', sender: 'ai', text: 'queued', msg_index: 2 }];
        const { messages } = applyAiQueryResponse(hist, {
            responseCommandId: 'c1', sender: 'ai', text: 'queued', messageId: 'm1', userMsgIndex: 0,
            assistantMsgIndex: 2, unbackedClaim: MARK,
        });
        expect(messages[0].unbacked_claim).toEqual(MARK);
    });

    it('the 1:1 response handler reads the payload field', () => {
        expect(router).toContain('unbackedClaimOf(message.payload.unbacked_claim)');
        expect(router).toMatch(/stopNotes,\s*unbackedClaim,\s*\}\);/);
    });
});

describe('the mark is drawn in the header of a turn with no actions', () => {
    it('the wording', () => {
        expect(UNBACKED_CLAIM_MARK).toBe('0 actions — the answer reports actions that did not happen in this turn');
    });

    it('a finished message with the mark gets the block even with no tool call and no Stop line', () => {
        expect(list).toContain('|| msg.unbacked_claim) && ownsToolCalls(msg)}');
        expect(list).toContain('unbackedClaim={msg.unbacked_claim ?? null}');
        expect(panel).toContain('{#if toolCalls.length > 0 || isLive || stopNotes.length > 0 || unbackedClaim}');
    });

    it('it replaces "no actions", in red, with the tooltip', () => {
        const header = panel.slice(panel.indexOf('<span class="action-count">'));
        const branch = header.slice(0, header.indexOf('no actions'));
        expect(branch).toContain('{#if unbackedClaim && !isLive}');
        expect(branch).toContain('<span class="unbacked-claim" title={unbackedClaimTitle(unbackedClaim)}>{UNBACKED_CLAIM_MARK}</span>');
        expect(branch).toContain('{:else if toolCalls.length === 0 && !isLive}');
        expect(panel).toMatch(/\.unbacked-claim \{\s*color: #c62828;/);
    });

    it('expanded, the block shows what matched, so a turn with no calls opens on a line and not on nothing', () => {
        const expanded = panel.slice(panel.indexOf('{#if expanded}'));
        const list = expanded.slice(expanded.indexOf('<div class="tool-calls-list">'));
        const head = list.slice(0, list.indexOf('{#each groupByRound(toolCalls) as group}'));
        expect(head).toContain('{#if unbackedClaim && !isLive}');
        expect(head).toContain('<div class="unbacked-claim-detail">{unbackedClaimTitle(unbackedClaim)}</div>');
    });
});

describe('a withdrawn answer leaves the live text', () => {
    it('a chunk event with reset clears the streamed text instead of adding to it', () => {
        const effect = agentPanel.slice(agentPanel.indexOf('if ($agentTextChunk) {'));
        const head = effect.slice(0, effect.indexOf('streamingBuffer += chunk;'));
        expect(head).toContain('const { conversation_id, chunk, reset } = $agentTextChunk;');
        expect(head).toContain('if (isActiveChatConv(conversation_id) && reset) {');
        expect(head).toContain('clearAgentStreaming();');
    });
});
