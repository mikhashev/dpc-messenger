/**
 * «при переключении между чатами и возврате в Local AI chat там всегда
 * используется в Text та модель что по дефолту установлена, а не та которую
 * выбирал пользователь в этом чате» — Mike, 2026-08-16.
 *
 * Reproduced from the log rather than from a repro request: three queries on
 * `muse-glimmer:latest` (local, free), a detour into another chat, and the very
 * next query back in the default AI Chat routed to `deepseek_flash` — `default_provider`
 * — at `effort=max`, 487 reasoning tokens for «какое сегодня число?». The silent
 * switch has a direction, and it is towards money.
 */

import { describe, it, expect } from 'vitest';
import { chatTextSelection, providerSelection, providerToRemember, selectionUnderHost } from './rememberedProvider';
import page from '../../routes/+page.svelte?raw';
import panel from '../panels/ChatPanel.svelte?raw';

const PEER = 'dpc-node-abc';

/** What a query names after a pick: the map entry, then the send path's reading of it. */
function sentAfterPick(pick: string, before?: string, recordHost?: string) {
    const entry = providerToRemember(pick, before) ?? before;
    return providerSelection(chatTextSelection(entry, recordHost));
}

describe('a local choice', () => {
    it('is sent as the bare alias the payload expects', () => {
        expect(sentAfterPick('local:muse-glimmer:latest')).toEqual({ alias: 'muse-glimmer:latest' });
    });

    it('including an alias that contains a colon of its own', () => {
        expect(sentAfterPick('local:qwen3.8:27b')).toEqual({ alias: 'qwen3.8:27b' });
    });

    it('stays local in a chat whose record names a peer serving the same alias', () => {
        expect(sentAfterPick('local:llama', 'llama', PEER)).toEqual({ alias: 'llama' });
    });

    it('of the agent stays the bare word the callers compare with', () => {
        expect(providerToRemember('local:dpc_agent', undefined)).toBe('dpc_agent');
    });
});

describe("a peer's model", () => {
    it('replaces the local alias picked before it', () => {
        expect(sentAfterPick(`remote:${PEER}:shared`, 'local:old')).toEqual({ alias: 'shared', nodeId: PEER });
        expect(sentAfterPick(`remote:${PEER}:shared`, 'old')).toEqual({ alias: 'shared', nodeId: PEER });
    });

    it('keeps the colons of its alias', () => {
        expect(sentAfterPick(`remote:${PEER}:qwen3.8:27b`)).toEqual({ alias: 'qwen3.8:27b', nodeId: PEER });
    });

    it('gives way to a local alias picked after it', () => {
        expect(sentAfterPick('local:mine', `remote:${PEER}:shared`)).toEqual({ alias: 'mine' });
    });
});

describe('the selection of a chat', () => {
    it("is on the peer when the chat's record names one", () => {
        expect(chatTextSelection('llama', PEER)).toBe(`remote:${PEER}:llama`);
        expect(chatTextSelection('llama', undefined)).toBe('local:llama');
    });

    it('is the agent itself for an agent pinned to a peer', () => {
        expect(chatTextSelection('dpc_agent', PEER)).toBe('local:dpc_agent');
    });

    it('is absent for a chat nobody chose a model in', () => {
        expect(chatTextSelection(undefined, undefined)).toBeNull();
        expect(chatTextSelection('local_ai', undefined)).toBeNull();
    });
});

describe('another AI Host', () => {
    it("drops a model of the previous peer for this node's default", () => {
        expect(selectionUnderHost(`remote:${PEER}:llama`, 'local', 'mine')).toBe('local:mine');
        expect(selectionUnderHost(`remote:${PEER}:llama`, 'dpc-node-def', 'mine')).toBe('local:mine');
        expect(selectionUnderHost(`remote:${PEER}:llama`, 'local', undefined)).toBe('');
    });

    it('keeps a model that is still in the list', () => {
        expect(selectionUnderHost('local:mine', PEER, 'other')).toBe('local:mine');
        expect(selectionUnderHost(`remote:${PEER}:llama`, PEER, 'mine')).toBe(`remote:${PEER}:llama`);
    });
});

describe('nothing to write', () => {
    it('when the value has not changed', () => {
        expect(providerToRemember('local:deepseek_flash', 'local:deepseek_flash')).toBeNull();
        expect(providerToRemember(`remote:${PEER}:llama`, `remote:${PEER}:llama`)).toBeNull();
    });

    it('when there is no alias after the prefix', () => {
        expect(providerToRemember('local:', undefined)).toBeNull();
        expect(providerToRemember(`remote:${PEER}:`, undefined)).toBeNull();
    });

    it('when the dropdown gave nothing at all', () => {
        expect(providerToRemember('', undefined)).toBeNull();
        expect(providerToRemember(null, undefined)).toBeNull();
        expect(providerToRemember(undefined, undefined)).toBeNull();
    });
});

describe('the window', () => {
    it('shows and sends through the same function', () => {
        expect(page).toContain('chatTextSelection(');
        expect(panel).toContain(
            'chatTextSelection(chatSpecificProvider, chatMeta?.compute_host) ?? selectedTextProvider',
        );
    });
});
