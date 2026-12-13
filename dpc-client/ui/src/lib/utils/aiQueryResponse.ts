/**
 * Apply an `execute_ai_query` final response into a chat's live message list.
 *
 * Normally the placeholder created at send time (identified by `commandId`) is
 * replaced in place. If a reload or `agent_history_updated` push beat this
 * response and already placed the stored assistant record in `hist`, we enrich
 * that record in place and drop any lingering placeholder instead of creating a
 * duplicate. If the placeholder disappeared while the answer is not yet in
 * `hist`, we append the answer rather than silently dropping it.
 */

export interface AiQueryResponseParams {
    responseCommandId: string;
    sender: string;
    senderName?: string;
    text: string;
    model?: string;
    messageId?: string;
    userMsgIndex: number;
    assistantMsgIndex: number;
    thinking?: string;
    thinkingTokens?: number;
    thinkingSource?: string;
    toolCalls?: any[];
    streamingRaw?: string;
    turnEnd?: any;
    speedSummary?: any;
    stopNotes?: any;
    unbackedClaim?: any;
    now?: () => number;
    newId?: () => string;
}

export interface AiQueryResponseResult<T = any> {
    messages: T[];
    matchedPlaceholder: boolean;
    matchedExisting: boolean;
    appended: boolean;
}

function tagPrecedingUntaggedUser(messages: any[], beforeIdx: number, userMsgIndex: number): void {
    if (!userMsgIndex || beforeIdx <= 0) return;
    const prev = messages[beforeIdx - 1];
    if (prev && prev.sender === 'user' && !prev.msg_index) {
        messages[beforeIdx - 1] = { ...prev, msg_index: userMsgIndex };
    }
}

export function applyAiQueryResponse<T extends Record<string, any>>(
    hist: T[],
    params: AiQueryResponseParams,
): AiQueryResponseResult<T> {
    const {
        responseCommandId,
        sender,
        senderName,
        text,
        model,
        messageId,
        userMsgIndex,
        assistantMsgIndex,
        thinking,
        thinkingTokens,
        thinkingSource,
        toolCalls,
        streamingRaw,
        turnEnd,
        speedSummary,
        stopNotes,
        unbackedClaim,
        now = () => Date.now(),
        newId = () => crypto.randomUUID(),
    } = params;

    const placeholderIdx = hist.findIndex((m) => m.commandId === responseCommandId);
    const existingIdx = hist.findIndex(
        (m) =>
            !m.commandId &&
            ((Boolean(messageId) && m.id === messageId) ||
                (assistantMsgIndex > 0 && m.msg_index === assistantMsgIndex && m.sender !== 'user')),
    );

    if (existingIdx !== -1) {
        const next = hist.map((m, idx) => {
            if (idx !== existingIdx) return m;
            return {
                ...m,
                id: messageId || m.id,
                senderName: senderName ?? m.senderName,
                model: model ?? m.model,
                msg_index: assistantMsgIndex || m.msg_index || 0,
                thinking: thinking ?? m.thinking,
                thinkingTokens: thinkingTokens ?? m.thinkingTokens,
                thinkingSource: thinkingSource ?? m.thinkingSource,
                tool_calls: toolCalls && toolCalls.length > 0 ? toolCalls : m.tool_calls,
                streamingRaw: streamingRaw || m.streamingRaw,
                turnEnd: turnEnd ?? m.turnEnd,
                speed_summary: speedSummary ?? m.speed_summary,
                stop_notes: stopNotes ?? m.stop_notes,
                unbacked_claim: unbackedClaim ?? m.unbacked_claim,
            };
        });
        tagPrecedingUntaggedUser(next, existingIdx, userMsgIndex);
        if (placeholderIdx !== -1 && placeholderIdx !== existingIdx) {
            tagPrecedingUntaggedUser(next, placeholderIdx, userMsgIndex);
        }
        const filtered = placeholderIdx !== -1
            ? next.filter((_, idx) => idx !== placeholderIdx)
            : next;
        return {
            messages: filtered,
            matchedPlaceholder: placeholderIdx !== -1,
            matchedExisting: true,
            appended: false,
        };
    }

    if (placeholderIdx !== -1) {
        const next = hist.map((m, idx) => {
            if (idx !== placeholderIdx) return m;
            return {
                ...m,
                id: messageId || m.id,
                sender,
                senderName,
                text,
                model,
                msg_index: assistantMsgIndex || m.msg_index || 0,
                thinking,
                thinkingTokens,
                thinkingSource,
                tool_calls: toolCalls && toolCalls.length > 0 ? toolCalls : undefined,
                streamingRaw: streamingRaw || undefined,
                turnEnd,
                speed_summary: speedSummary ?? m.speed_summary,
                stop_notes: stopNotes ?? m.stop_notes,
                unbacked_claim: unbackedClaim,
                commandId: undefined,
            };
        });
        tagPrecedingUntaggedUser(next, placeholderIdx, userMsgIndex);
        return {
            messages: next,
            matchedPlaceholder: true,
            matchedExisting: false,
            appended: false,
        };
    }

    const next = [...hist];
    if (userMsgIndex > 0) {
        for (let i = next.length - 1; i >= 0; i--) {
            if (next[i]?.sender === 'user' && !next[i]?.msg_index) {
                next[i] = { ...next[i], msg_index: userMsgIndex };
                break;
            }
        }
    }
    next.push({
        id: messageId || newId(),
        sender,
        senderName,
        text,
        timestamp: now(),
        model,
        msg_index: assistantMsgIndex || 0,
        thinking,
        thinkingTokens,
        thinkingSource,
        tool_calls: toolCalls && toolCalls.length > 0 ? toolCalls : undefined,
        streamingRaw: streamingRaw || undefined,
        turnEnd,
        speed_summary: speedSummary,
        stop_notes: stopNotes,
        unbacked_claim: unbackedClaim,
    } as unknown as T);
    return {
        messages: next,
        matchedPlaceholder: false,
        matchedExisting: false,
        appended: true,
    };
}
