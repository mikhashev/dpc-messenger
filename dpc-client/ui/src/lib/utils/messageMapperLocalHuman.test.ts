/**
 * Which stored record the chat draws as this node's own ("You", on the right).
 *
 * Seen live on 2026-12-13 (Mike #357): a one-to-one file this node sent came
 * back in a history restore as the peer's note of it (`role: 'assistant'`,
 * this node's id, no `sender_type`) and was drawn as an incoming message on its
 * own sender. The one-to-one render sends no `sender_type`, and the page loader
 * asked for `sender_type: 'human'`, the group render's default.
 */
import { describe, it, expect } from 'vitest';
import { isLocalHumanRecord } from './messageMapper';

const SELF = 'dpc-node-' + 'a'.repeat(32);
const PEER = 'dpc-node-' + 'b'.repeat(32);
const GROUP = 'group-0000000000aa';

describe('isLocalHumanRecord', () => {
    it('takes this node\'s one-to-one record as its own, the peer\'s role and no sender_type included', () => {
        expect(isLocalHumanRecord({ role: 'assistant', sender_node_id: SELF }, SELF, PEER)).toBe(true);
        expect(isLocalHumanRecord({ role: 'user', sender_node_id: SELF }, SELF, PEER)).toBe(true);
    });

    it('leaves the peer\'s record, and this node\'s agent\'s, to the other side', () => {
        expect(isLocalHumanRecord({ role: 'user', sender_node_id: PEER }, SELF, PEER)).toBe(false);
        expect(isLocalHumanRecord({ role: 'assistant', sender_node_id: SELF, sender_type: 'agent' }, SELF, PEER)).toBe(false);
        expect(isLocalHumanRecord({ role: 'assistant', sender_node_id: SELF, agent_owner: SELF }, SELF, PEER)).toBe(false);
    });

    it('takes what this node sent to a Telegram chat as its own, and not what came from there', () => {
        const CHAT = 'telegram-429727247';
        expect(isLocalHumanRecord({ role: 'user', sender_node_id: SELF }, SELF, CHAT)).toBe(true);
        expect(isLocalHumanRecord({ role: 'user', sender_node_id: 'telegram-bot-429727247' }, SELF, CHAT)).toBe(false);
    });

    it('does not guess without this node\'s id', () => {
        expect(isLocalHumanRecord({ role: 'assistant', sender_node_id: SELF }, '', PEER)).toBe(false);
    });

    it('keeps the group rule: a person\'s record by sender_type, this node\'s id or none', () => {
        expect(isLocalHumanRecord({ sender_type: 'human', sender_node_id: SELF }, SELF, GROUP)).toBe(true);
        expect(isLocalHumanRecord({ sender_type: 'human' }, SELF, GROUP)).toBe(true);
        expect(isLocalHumanRecord({ sender_type: 'human', sender_node_id: PEER }, SELF, GROUP)).toBe(false);
        // A group record always carries sender_type from its render; without it nothing is assumed.
        expect(isLocalHumanRecord({ role: 'assistant', sender_node_id: SELF }, SELF, GROUP)).toBe(false);
    });
});
