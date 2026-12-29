/**
 * Shared backend→frontend message mapping.
 * Single source of truth for all message field extraction and sender
 * identity resolution (ADR-031 §5: identity fields, not stored role).
 * Used by: AgentPanel (2 paths), MessageRouterPanel (group live),
 * HistorySyncPanel (group sync), +page.svelte (1:1 reloads).
 */

import { normalizeAttachments } from './telegramLiveMessage';
import type { SpeedSummary, TurnEnd } from '$lib/types';
import { stopNotesOf, type StopNote } from './stopNotes';
import { unbackedClaimOf, type UnbackedClaim } from './unbackedClaim';

export interface MappedMessage {
    id: string;
    sender: string;
    senderName: string;
    text: string;
    timestamp: number;
    attachments: any[];
    msg_index: number;
    tool_calls: any[];
    thinking?: string;
    streamingRaw?: string;
    mentions?: any[];
    isAgent?: boolean;
    agentOwner?: string | null;
    turnEnd?: TurnEnd;
    speed_summary?: SpeedSummary;
    stop_notes?: StopNote[];
    unbacked_claim?: UnbackedClaim;
    /** The record's signature verdict (group records, DPC #111), carried so the
     *  row can say what verdictNote tells it to; absent on records without one. */
    verification?: string;
}

export interface SenderIdentityOptions {
    /** Conversation's own agent id (1:1 paths) — own-agent rows collapse to it */
    agentSelfId: string;
    agentSelfName?: string;
    selfNodeId?: string;
    /** The peer's display name, for a record of theirs stored under "You" */
    peerName?: string;
}

interface LocalCachedFields {
    thinking?: string;
    streamingRaw?: string;
    tool_calls?: any[];
    speed_summary?: SpeedSummary;
    stop_notes?: StopNote[];
}

interface MapOptions {
    fallbackSender?: string;
    fallbackSenderName?: string;
    index?: number;
    totalCount?: number;
    identity?: SenderIdentityOptions;
    local?: LocalCachedFields;
    /**
     * Timestamp of the message stored before this one, used only when this one
     * carries none. Records arrive in index order, so the previous message is
     * the closest thing to a true time an undated record has.
     */
    previousTimestamp?: number;
}

/**
 * True when a record of a person's chat (one-to-one or group) came from another node.
 */
export function isForeignNodeRecord(
    chatId: string,
    senderNodeId: string | null | undefined,
    selfNodeId: string | null | undefined,
): boolean {
    // Only a person's chat (one-to-one or group) names its records by node id;
    // an AI or agent chat may carry a non-node id such as 'user' on its own
    // user record, which must stay "You".
    const personsChat = chatId.startsWith('dpc-node-') || chatId.startsWith('group-');
    return personsChat && !!senderNodeId && senderNodeId !== selfNodeId;
}

/**
 * The name a record from ANOTHER node is drawn under. "You" is a word of the
 * node that stored the record (an outgoing one-to-one record is stored as
 * "You"), so once the record has crossed to a peer in a history restore it
 * would label the peer's own words "You". For a foreign record a stored "You"
 * (any case, padded or not) is no name: `fallback` stands in, as it does for an
 * empty one.
 */
export function foreignRecordName(storedName: string | null | undefined, fallback: string): string {
    const name = (storedName || '').trim();
    return !name || name.toLowerCase() === 'you' ? fallback : (storedName as string);
}

/**
 * Resolve sender/senderName/isAgent for 1:1 conversations from identity
 * fields. Stored role === 'assistant' stays as the legacy fallback for old
 * agent-side records that carry no sender_type/agent_owner.
 */
export function resolveSenderIdentity(
    msg: any,
    opts: SenderIdentityOptions,
): { sender: string; senderName: string; isAgent: boolean } {
    const ownAgent =
        msg.role === 'assistant'
        || msg.sender_name === opts.agentSelfId
        || (msg.sender_type === 'agent'
            && (msg.sender_node_id === opts.agentSelfId
                || msg.agent_owner === opts.agentSelfId
                || (!!opts.agentSelfName && msg.sender_name === opts.agentSelfName)));
    if (ownAgent) {
        return {
            sender: opts.agentSelfId,
            senderName: msg.sender_name || opts.agentSelfName || opts.agentSelfId,
            isAgent: true,
        };
    }
    // A scheduled task's prompt carries this node's id, and no person wrote it:
    // drawn as "You" it would read as the owner's own question.
    if (msg.task_type) {
        return {
            sender: msg.sender_node_id || 'unknown',
            senderName: msg.sender_name || msg.task_type,
            isAgent: false,
        };
    }
    if (!msg.sender_node_id || msg.sender_node_id === opts.selfNodeId) {
        return { sender: 'user', senderName: msg.sender_name || 'You', isAgent: false };
    }
    return {
        sender: msg.sender_node_id,
        senderName: foreignRecordName(msg.sender_name, opts.peerName || msg.sender_node_id),
        isAgent: msg.sender_type === 'agent' || !!msg.is_agent,
    };
}

/**
 * Whether a stored record is this node's person's own message, so the chat
 * draws it as "You" on the right. A group record names the person with
 * `sender_type: 'human'` (the group render's default) and this node's id, or
 * no id. A one-to-one record (`dpc-node-` or `telegram-` chat) carries no `sender_type`
 * (that render does not send it): there this node's id and no agent mark is
 * enough, whatever the role. A record restored from the peer carries the
 * peer's role, `assistant` for its note of a file this node sent, and was
 * drawn as an incoming message on its own sender (Mike #357, 2026-12-13).
 */
export function isLocalHumanRecord(msg: any, selfNodeId: string, chatId: string): boolean {
    if (msg.sender_type === 'human' && (!msg.sender_node_id || msg.sender_node_id === selfNodeId)) {
        return true;
    }
    return (chatId.startsWith('dpc-node-') || chatId.startsWith('telegram-'))
        && !!selfNodeId
        && msg.sender_node_id === selfNodeId
        && (msg.sender_type === undefined || msg.sender_type === null || msg.sender_type === 'human')
        && !msg.agent_owner
        && !msg.is_agent
        && !msg.isAgent;
}

export interface DedupedMessages<T> {
    kept: T[];
    droppedCount: number;
    /** Subset of droppedCount: rows whose text differs from the kept row for that id. */
    conflictCount: number;
}

/**
 * Collapse a batch to one row per id, keeping the FIRST occurrence and the
 * original order. An id-less message is never collapsed against another.
 * conflictCount counts, among the dropped rows, the ones whose `text` also
 * differs — msg_index and timestamps are not compared, since two copies of
 * the same message can differ there without being a real conflict.
 *
 * An old server-side dedup bug left one node's `history.json` with repeated
 * ids (38 rows / 21 unique); Svelte 5's `{#each msg (msg.id)}` throws
 * `each_key_duplicate` on a repeated key, and this panel has no boundary.
 */
export function dedupeMessagesById<T extends { id?: string | null; text?: string }>(messages: T[]): DedupedMessages<T> {
    const seen = new Map<string, T>();
    const kept: T[] = [];
    let droppedCount = 0;
    let conflictCount = 0;
    for (const msg of messages) {
        const id = msg?.id;
        if (typeof id === 'string' && id.length > 0) {
            const first = seen.get(id);
            if (first) {
                droppedCount++;
                if (first.text !== msg?.text) conflictCount++;
                continue;
            }
            seen.set(id, msg);
        }
        kept.push(msg);
    }
    return { kept, droppedCount, conflictCount };
}

/** Shared wording for the dedupe warn lines across call sites. */
export function formatDedupeDrop(droppedCount: number, conflictCount: number): string {
    return conflictCount > 0
        ? `${droppedCount} duplicate id(s) (${conflictCount} with different content)`
        : `${droppedCount} duplicate id(s)`;
}

const TURN_END_VALUES: readonly TurnEnd[] = ['stopped', 'killed', 'failed', 'refused', 'guard'];

/** A record's `turn_end` when it is one of the closed values, else undefined —
 *  an answer, or a value this UI does not know, renders as an answer. Shared by
 *  the live response and the reload so the two render one record alike. */
export function turnEndOf(value: unknown): TurnEnd | undefined {
    return TURN_END_VALUES.includes(value as TurnEnd) ? (value as TurnEnd) : undefined;
}

export function mapBackendMessage(msg: any, opts: MapOptions = {}): MappedMessage {
    // An undated record borrows the time of the one before it. Deriving it from
    // the clock instead put it later than every real message in an old history,
    // so it sorted to the bottom — and to a different place on every reload,
    // which is what a group history "breaking" on sync actually looked like.
    // The clock is kept only for the first message, where there is no
    // neighbour and no stable order to preserve.
    const ts = msg.timestamp
        ? new Date(msg.timestamp).getTime()
        : (opts.previousTimestamp
            ?? Date.now() - ((opts.totalCount || 1) - (opts.index || 0)) * 1000);
    const id = msg.message_id || msg.id || `msg-${ts}-${opts.index || 0}`;
    const resolved = opts.identity ? resolveSenderIdentity(msg, opts.identity) : null;

    return {
        id,
        sender: resolved?.sender || opts.fallbackSender || msg.sender_node_id || msg.sender || 'unknown',
        senderName: resolved?.senderName || opts.fallbackSenderName || msg.sender_name || '',
        text: msg.content || msg.text || '',
        timestamp: ts,
        attachments: normalizeAttachments(msg.attachments),
        msg_index: msg.msg_index || 0,
        tool_calls: msg.tool_calls || opts.local?.tool_calls || [],
        thinking: msg.thinking ?? opts.local?.thinking,
        streamingRaw: msg.streaming_raw ?? opts.local?.streamingRaw,
        mentions: msg.mentions || [],
        isAgent: resolved
            ? resolved.isAgent
            : (msg.sender_type === 'agent' || !!msg.agent_owner || msg.is_agent || msg.role === 'assistant' || false),
        agentOwner: msg.agent_owner || null,
        turnEnd: turnEndOf(msg.turn_end),
        speed_summary: speedSummaryOf(msg.speed_summary) ?? opts.local?.speed_summary,
        stop_notes: stopNotesOf(msg.stop_notes) ?? opts.local?.stop_notes,
        unbacked_claim: unbackedClaimOf(msg.unbacked_claim),
        verification: typeof msg.verification === 'string' && msg.verification ? msg.verification : undefined,
    };
}

/** A record's finished-turn strip (history `speed_summary`, written by the
 *  backend beside `tool_calls`) when it is an object, else undefined — an old
 *  record has none and renders no strip. Shared by the live response and the
 *  reload. */
export function speedSummaryOf(value: unknown): SpeedSummary | undefined {
    return value && typeof value === 'object' && !Array.isArray(value)
        ? (value as SpeedSummary)
        : undefined;
}
