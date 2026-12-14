import { describe, it, expect } from 'vitest';
import { applyAiQueryResponse, chatForAiQueryResponse, showsAiQueryAnswer } from './aiQueryResponse';
import { mergeReloadedPage } from './historyPaging';

describe('applyAiQueryResponse', () => {
    it('delivers the answer once after switching away and reloading the newest page mid-turn', () => {
        const onScreenBeforeSwitch = [
            { id: 'u1', sender: 'user', text: 'prev Q', timestamp: 100, msg_index: 1 },
            { id: 'a1', sender: 'ai', text: 'prev A', timestamp: 110, msg_index: 2 },
            { id: 'u2-local', sender: 'user', text: 'new Q', timestamp: 120 },
            { id: 'ph-2', sender: 'ai', text: 'Thinking...', timestamp: 121, commandId: 'cmd-2' },
        ];
        const backendPage = [
            { id: 'u1', sender: 'user', text: 'prev Q', timestamp: 100, msg_index: 1 },
            { id: 'a1', sender: 'ai', text: 'prev A', timestamp: 110, msg_index: 2 },
            { id: 'u2-stored', sender: 'user', text: 'new Q', timestamp: 120, msg_index: 3 },
        ];

        const afterSwitchBack = mergeReloadedPage(onScreenBeforeSwitch, backendPage);
        expect(afterSwitchBack.map((m) => m.id)).toEqual(['u1', 'a1', 'u2-stored', 'ph-2']);

        const applied = applyAiQueryResponse(afterSwitchBack, {
            responseCommandId: 'cmd-2',
            sender: 'ai',
            senderName: 'Forge',
            text: 'final answer',
            model: 'qwen3.8',
            messageId: 'a2-stored',
            userMsgIndex: 3,
            assistantMsgIndex: 4,
            thinking: 'thought',
        });

        expect(applied.matchedPlaceholder).toBe(true);
        expect(applied.appended).toBe(false);
        expect(applied.messages.map((m) => m.id)).toEqual(['u1', 'a1', 'u2-stored', 'a2-stored']);
        expect(applied.messages[3]).toMatchObject({
            id: 'a2-stored',
            sender: 'ai',
            senderName: 'Forge',
            text: 'final answer',
            msg_index: 4,
            thinking: 'thought',
            commandId: undefined,
        });
    });

    it('replaces the placeholder in place once when no chat switch occurred', () => {
        const hist: Record<string, any>[] = [
            { id: 'u1-local', sender: 'user', text: 'hello', timestamp: 100 },
            { id: 'ph-1', sender: 'ai', text: 'Thinking...', timestamp: 101, commandId: 'cmd-1' },
        ];

        const applied = applyAiQueryResponse(hist, {
            responseCommandId: 'cmd-1',
            sender: 'ai',
            senderName: 'Forge',
            text: 'hi there',
            messageId: 'a1-stored',
            userMsgIndex: 1,
            assistantMsgIndex: 2,
        });

        expect(applied.matchedPlaceholder).toBe(true);
        expect(applied.matchedExisting).toBe(false);
        expect(applied.appended).toBe(false);
        expect(applied.messages).toHaveLength(2);
        expect(applied.messages[0].msg_index).toBe(1);
        expect(applied.messages[1]).toMatchObject({
            id: 'a1-stored',
            text: 'hi there',
            msg_index: 2,
            commandId: undefined,
        });
    });

    it('appends the answer once and tags the last untagged user bubble when the placeholder is missing', () => {
        const hist: Record<string, any>[] = [
            { id: 'u1-local', sender: 'user', text: 'lost placeholder Q', timestamp: 100 },
        ];

        const applied = applyAiQueryResponse(hist, {
            responseCommandId: 'cmd-missing',
            sender: 'ai',
            senderName: 'Forge',
            text: 'recovered answer',
            model: 'qwen3.8',
            messageId: 'a1-stored',
            userMsgIndex: 5,
            assistantMsgIndex: 6,
            now: () => 555,
            newId: () => 'fallback-id',
        });

        expect(applied.matchedPlaceholder).toBe(false);
        expect(applied.matchedExisting).toBe(false);
        expect(applied.appended).toBe(true);
        expect(applied.messages).toHaveLength(2);
        expect(applied.messages[0].msg_index).toBe(5);
        expect(applied.messages[1]).toMatchObject({
            id: 'a1-stored',
            sender: 'ai',
            senderName: 'Forge',
            text: 'recovered answer',
            timestamp: 555,
            msg_index: 6,
        });
    });

    it('enriches an already-loaded record by messageId or msg_index and drops the lingering placeholder without duplicating', () => {
        const byIdHist = [
            { id: 'u1', sender: 'user', text: 'q', timestamp: 100, msg_index: 7 },
            { id: 'a-7', sender: 'ai', text: 'ans', timestamp: 101, msg_index: 8 },
            { id: 'ph-7', sender: 'ai', text: 'Thinking...', timestamp: 102, commandId: 'cmd-7' },
        ];
        const byId = applyAiQueryResponse(byIdHist, {
            responseCommandId: 'cmd-7',
            sender: 'ai',
            senderName: 'Forge',
            text: 'ans',
            model: 'qwen3.8',
            messageId: 'a-7',
            userMsgIndex: 7,
            assistantMsgIndex: 8,
            thinking: 'deep thought',
            toolCalls: [{ name: 'read_file' }],
            streamingRaw: 'raw',
            speedSummary: '40 tok/s',
            stopNotes: ['note'],
            turnEnd: 'answered',
        });
        expect(byId.matchedExisting).toBe(true);
        expect(byId.matchedPlaceholder).toBe(true);
        expect(byId.appended).toBe(false);
        expect(byId.messages.map((m) => m.id)).toEqual(['u1', 'a-7']);
        expect(byId.messages[1]).toMatchObject({
            id: 'a-7',
            thinking: 'deep thought',
            tool_calls: [{ name: 'read_file' }],
            streamingRaw: 'raw',
            speed_summary: '40 tok/s',
            stop_notes: ['note'],
            turnEnd: 'answered',
        });

        const byIndexHist: Record<string, any>[] = [
            { id: 'u1', sender: 'user', text: 'q', timestamp: 100, msg_index: 7 },
            { id: 'loaded-other-id', sender: 'agent_forge', text: 'ans', timestamp: 101, msg_index: 8 },
            { id: 'ph-7', sender: 'ai', text: 'Thinking...', timestamp: 102, commandId: 'cmd-7' },
        ];
        const byIndex = applyAiQueryResponse(byIndexHist, {
            responseCommandId: 'cmd-7',
            sender: 'ai',
            senderName: 'Forge',
            text: 'ans',
            userMsgIndex: 7,
            assistantMsgIndex: 8,
            thinking: 'from-live',
        });
        expect(byIndex.matchedExisting).toBe(true);
        expect(byIndex.messages).toHaveLength(2);
        expect(byIndex.messages[1].thinking).toBe('from-live');
    });

    it('enriches in place without appending twice when the record is already present and the placeholder is gone', () => {
        const hist: Record<string, any>[] = [
            { id: 'u1', sender: 'user', text: 'q', timestamp: 100, msg_index: 1 },
            { id: 'a-2', sender: 'ai', text: 'already pushed', timestamp: 101, msg_index: 2 },
        ];

        const applied = applyAiQueryResponse(hist, {
            responseCommandId: 'cmd-gone',
            sender: 'ai',
            senderName: 'Forge',
            text: 'already pushed',
            messageId: 'a-2',
            userMsgIndex: 1,
            assistantMsgIndex: 2,
            thinking: 'extra',
        });

        expect(applied.matchedExisting).toBe(true);
        expect(applied.matchedPlaceholder).toBe(false);
        expect(applied.appended).toBe(false);
        expect(applied.messages).toHaveLength(2);
        expect(applied.messages[1].thinking).toBe('extra');
    });

    it('appends a system error bubble when the query fails after the placeholder vanished', () => {
        const hist = [{ id: 'u1', sender: 'user', text: 'q', timestamp: 100 }];

        const applied = applyAiQueryResponse(hist, {
            responseCommandId: 'cmd-err',
            sender: 'system',
            text: 'Error: Timeout',
            userMsgIndex: 0,
            assistantMsgIndex: 0,
            now: () => 999,
            newId: () => 'err-id',
        });

        expect(applied.appended).toBe(true);
        expect(applied.messages).toHaveLength(2);
        expect(applied.messages[1]).toEqual(
            expect.objectContaining({
                id: 'err-id',
                sender: 'system',
                text: 'Error: Timeout',
                timestamp: 999,
            }),
        );
    });
});

describe('chatForAiQueryResponse', () => {
    // A-SECOND-UI-CLIENTS-AGENT-REPLY-LANDS-IN-THE-CHAT-OPEN-IN-THE-FIRST: an answer to another
    // client's command was put into whatever chat was open here.
    const known = ['group-research', 'agent_guide_1', 'local_ai'];

    it('places an answer to a command sent here in the chat it was sent from', () => {
        const sent = new Map([['cmd-1', 'agent_guide_1']]);
        expect(chatForAiQueryResponse('cmd-1', 'agent_guide_1', sent, known)).toBe('agent_guide_1');
    });

    it('trusts its own command map over the conversation the answer names', () => {
        const sent = new Map([['cmd-1', 'local_ai']]);
        expect(chatForAiQueryResponse('cmd-1', 'agent_guide_1', sent, known)).toBe('local_ai');
    });

    it("places another client's answer in the chat its conversation names", () => {
        expect(chatForAiQueryResponse('cmd-x', 'agent_guide_1', new Map(), known)).toBe('agent_guide_1');
    });

    it("finds an agent chat whose id differs from the agent's", () => {
        const agentChats = new Map([['chat-guide', 'agent_guide_1']]);
        expect(chatForAiQueryResponse('cmd-x', 'agent_guide_1', new Map(), ['chat-guide'], agentChats)).toBe('chat-guide');
    });

    it('does not place an answer in an agent chat deleted since the map learned it', () => {
        const agentChats = new Map([['chat-gone', 'agent_guide_1']]);
        expect(chatForAiQueryResponse('cmd-x', 'agent_guide_1', new Map(), ['local_ai'], agentChats)).toBeNull();
    });

    it('shows nowhere an answer whose conversation is not on this client', () => {
        expect(chatForAiQueryResponse('cmd-x', 'agent_other_9', new Map(), known)).toBeNull();
    });

    it('shows nowhere an answer that names no conversation, as an older backend sends it', () => {
        expect(chatForAiQueryResponse('cmd-x', undefined, new Map(), known)).toBeNull();
        expect(chatForAiQueryResponse('cmd-x', '', new Map(), known)).toBeNull();
    });
});

describe('showsAiQueryAnswer', () => {
    it('shows every answer to a command sent here, an error included', () => {
        expect(showsAiQueryAnswer(true, 'OK', 'dpc_agent')).toBe(true);
        expect(showsAiQueryAnswer(true, 'ERROR', undefined)).toBe(true);
        expect(showsAiQueryAnswer(true, 'OK', 'cc_pending')).toBe(true);
    });

    it("shows another client's finished reply", () => {
        expect(showsAiQueryAnswer(false, 'OK', 'dpc_agent')).toBe(true);
    });

    it("keeps another client's error and CC hand-off off this client", () => {
        expect(showsAiQueryAnswer(false, 'ERROR', undefined)).toBe(false);
        expect(showsAiQueryAnswer(false, 'OK', 'cc_pending')).toBe(false);
    });
});
