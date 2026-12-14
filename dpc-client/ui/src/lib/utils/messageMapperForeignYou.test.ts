/**
 * A record of ANOTHER node stored under "You".
 *
 * An outgoing one-to-one record is stored as "You" on the node that sent it;
 * a history restore hands it to the peer unchanged, and the peer drew its own
 * words from the other side labelled "You". "You" is the viewer's word and
 * only this node's own records may carry it.
 */
import { describe, it, expect } from 'vitest';
import { foreignRecordName, isForeignNodeRecord, resolveSenderIdentity } from './messageMapper';

const SELF = 'dpc-node-' + 'a'.repeat(32);
const PEER = 'dpc-node-' + 'b'.repeat(32);
const opts = { agentSelfId: 'agent-1', selfNodeId: SELF };

describe('resolveSenderIdentity: a peer record named "You"', () => {
    it('falls back to the node id, or to the peer name when the caller has one', () => {
        const msg = { sender_node_id: PEER, sender_name: 'You', role: 'user' };
        expect(resolveSenderIdentity(msg, opts).senderName).toBe(PEER);
        expect(resolveSenderIdentity(msg, { ...opts, peerName: 'Bob' }))
            .toMatchObject({ sender: PEER, senderName: 'Bob' });
    });

    it('treats a differently cased or padded "You" the same way', () => {
        expect(resolveSenderIdentity({ sender_node_id: PEER, sender_name: ' you ' }, opts).senderName).toBe(PEER);
    });

    it('names an empty-named peer record by its node id', () => {
        expect(resolveSenderIdentity({ sender_node_id: PEER, sender_name: '' }, opts).senderName).toBe(PEER);
        expect(resolveSenderIdentity({ sender_node_id: PEER }, opts).senderName).toBe(PEER);
    });

    it('keeps a real peer name', () => {
        expect(resolveSenderIdentity({ sender_node_id: PEER, sender_name: 'Bob' }, opts).senderName).toBe('Bob');
        expect(resolveSenderIdentity({ sender_node_id: PEER, sender_name: 'Youssef' }, opts).senderName).toBe('Youssef');
    });

    it('leaves this node\'s own record as "You"', () => {
        expect(resolveSenderIdentity({ sender_node_id: SELF, sender_name: 'You' }, opts))
            .toMatchObject({ sender: 'user', senderName: 'You' });
        expect(resolveSenderIdentity({ sender_name: 'You' }, opts).senderName).toBe('You');
    });
});

describe('foreignRecordName', () => {
    it('replaces only an empty or "You" name', () => {
        expect(foreignRecordName('You', 'Bob')).toBe('Bob');
        expect(foreignRecordName('', 'Bob')).toBe('Bob');
        expect(foreignRecordName(undefined, 'Bob')).toBe('Bob');
        expect(foreignRecordName('Bob2', 'Bob')).toBe('Bob2');
    });
});

describe('isForeignNodeRecord: which chats rename a foreign "You"', () => {
    const GROUP = 'group-' + 'c'.repeat(12);
    const name = (chatId: string, msg: any) =>
        isForeignNodeRecord(chatId, msg.sender_node_id, SELF)
            ? foreignRecordName(msg.sender_name, 'Bob') : msg.sender_name;

    it('a group record from another node named "You" is the peer\'s', () => {
        expect(name(GROUP, { sender_node_id: PEER, sender_name: 'You' })).toBe('Bob');
        expect(name(PEER, { sender_node_id: PEER, sender_name: 'You' })).toBe('Bob');
    });

    it('an agent or AI chat user record named "You" stays "You"', () => {
        expect(name('agent_giga_0001', { sender_node_id: 'user', sender_name: 'You' })).toBe('You');
        expect(name('local_ai', { sender_node_id: 'user', sender_name: 'You' })).toBe('You');
        expect(name('ai_chat_1', { sender_node_id: PEER, sender_name: 'You' })).toBe('You');
    });

    it('this node\'s own group record, and a record with no node id, stay as stored', () => {
        expect(name(GROUP, { sender_node_id: SELF, sender_name: 'You' })).toBe('You');
        expect(name(GROUP, { sender_name: 'You' })).toBe('You');
    });
});
