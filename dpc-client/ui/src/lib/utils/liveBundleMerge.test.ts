import { describe, it, expect } from 'vitest';
import {
    checkSendCommandResult,
    mergeBundleAttachment,
    reconcileOwnPendingBubble,
    setSendingChat,
    settlePendingBubbleByResult,
    stripPerImageVlBlocks,
    tagInitialBundleAttachments,
} from './liveBundleMerge';
import { applyFilePreparationEvent, clearFilePreparationEntry, type FilePreparationState } from '../services/fileTransfer';

describe('liveBundleMerge helpers', () => {
    it('merges in-order and out-of-order arrivals (2, 0, 1 -> 0, 1, 2) without duplicating slots', () => {
        const initial = tagInitialBundleAttachments(
            [{ type: 'file', filename: 'c.txt', size_bytes: 12, hash: 'hc' }],
            2,
        );
        const after0 = mergeBundleAttachment(
            initial,
            [{ type: 'image', filename: 'a.png', size_bytes: 20, hash: 'ha' }],
            0,
        );
        const after1 = mergeBundleAttachment(
            after0,
            [{ type: 'image', filename: 'b.png', size_bytes: 30, hash: 'hb' }],
            1,
        );

        expect(after1.map((a) => a.filename)).toEqual(['a.png', 'b.png', 'c.txt']);
        expect(after1.map((a) => a._bundleIndex)).toEqual([0, 1, 2]);
    });

    it('matches placeholder hash "none" with real hash without creating a duplicate slot', () => {
        const existing = [
            { type: 'file', filename: 'report.pdf', size_bytes: 512, hash: 'none', available: false },
            { type: 'image', filename: 'shot.png', size_bytes: 128, hash: 'realhash', _bundleIndex: 1 },
        ];
        const incoming = [
            { type: 'file', filename: 'report.pdf', size_bytes: 512, hash: 'abc123', file_path: 'report.pdf', status: 'completed' },
        ];

        const merged = mergeBundleAttachment(existing, incoming, 0);
        expect(merged).toHaveLength(2);
        expect(merged[0].hash).toBe('abc123');
        expect(merged[0].available).toBeUndefined();
        expect(merged[1].filename).toBe('shot.png');
    });

    it('reconcileOwnPendingBubble matches user bubbles even across _1 filename collision renames and ignores peers', () => {
        const pendingBubble: any = {
            id: 'pending-1',
            sender: 'user',
            text: '',
            pending: true,
            describing: true,
            attachments: [
                { type: 'image', filename: 'shot.png', status: 'sending' },
                { type: 'file', filename: 'notes.txt', status: 'sending' },
            ],
        };

        // Stranger event with identical filenames/count must NEVER replace the user's pending bubble
        const byStranger = reconcileOwnPendingBubble([pendingBubble], {
            sender_node_id: 'dpc-node-peer',
            message_id: 'peer-msg',
            attachments: [
                { type: 'image', filename: 'shot.png' },
                { type: 'file', filename: 'notes.txt' },
            ],
        });
        expect(byStranger).toBeNull();

        // Own echo with keep_copy_under_a_free_name rename (_1) reconciles in place
        const bySelf = reconcileOwnPendingBubble([pendingBubble], {
            sender_node_id: 'user',
            message_id: 'bundle-42',
            msg_index: 9,
            text: '',
            attachments: [
                { type: 'image', filename: 'shot_1.png', status: 'completed' },
                { type: 'file', filename: 'notes_1.txt', status: 'completed' },
            ],
        });
        expect(bySelf).not.toBeNull();
        expect(bySelf).toHaveLength(1);
        expect(bySelf![0].id).toBe('bundle-42');
        expect(bySelf![0].msg_index).toBe(9);
        expect(bySelf![0].pending).toBe(false);
        expect(bySelf![0].describing).toBe(false);
        expect(bySelf![0].attachments.map((a: any) => a.filename)).toEqual(['shot_1.png', 'notes_1.txt']);

        // Same caption and same attachment count MUST NOT match when attachment filenames differ
        const pendingCaptioned: any = {
            ...pendingBubble,
            id: 'pending-2',
            text: 'same caption',
        };
        const wrongFiles = reconcileOwnPendingBubble([pendingCaptioned], {
            sender_node_id: 'user',
            message_id: 'other-bundle',
            text: 'same caption',
            attachments: [
                { type: 'image', filename: 'completely_different.png' },
                { type: 'file', filename: 'other.pdf' },
            ],
        });
        expect(wrongFiles).toBeNull();
    });

    it('settlePendingBubbleByResult settles optimistic bubble id, msg_index, and attachments immediately', () => {
        const hist: any[] = [{
            id: 'opt-1',
            sender: 'user',
            text: 'hi',
            pending: true,
            describing: true,
            attachments: [{ type: 'image', filename: 'shot.png', status: 'sending' }],
        }];
        const settled = settlePendingBubbleByResult(hist, 'opt-1', {
            message_id: 'real-99',
            msg_index: 12,
            attachments: [{ type: 'image', filename: 'shot.png', status: 'completed', vision_result: 'looks good' }],
        });
        expect(settled).not.toBeNull();
        expect(settled![0].id).toBe('real-99');
        expect(settled![0].msg_index).toBe(12);
        expect(settled![0].pending).toBe(false);
        expect(settled![0].describing).toBe(false);
        expect(settled![0].attachments[0].vision_result).toBe('looks good');
    });

    it('stripPerImageVlBlocks hides only exact rendered VL blocks and keeps captions/user-typed lines intact', () => {
        const vlText = 'First screenshot shows a terminal error.\n\nSecond paragraph of first VL.';
        const fullText = [
            'Check both screenshots please',
            '',
            '[VL] image description (shot1.png):',
            vlText,
            '',
            'User note after VL block should stay visible!',
            '',
            '[VL] image description (shot2.png):',
            'Unrendered image description stays visible.',
        ].join('\n');

        const atts = [
            { type: 'image', filename: 'shot1.png', vision_analyzed: true, vision_result: vlText },
            { type: 'image', filename: 'shot2.png' },
        ];

        const visible = stripPerImageVlBlocks(fullText, atts);
        expect(visible).toContain('Check both screenshots please');
        expect(visible).not.toContain('First screenshot shows a terminal error.');
        expect(visible).not.toContain('Second paragraph of first VL.');
        expect(visible).toContain('User note after VL block should stay visible!');
        expect(visible).toContain('[VL] image description (shot2.png):');
        expect(visible).toContain('Unrendered image description stays visible.');
    });

    it('setSendingChat isolates sending lock per chat without blocking other chats', () => {
        const s1 = setSendingChat(new Set(), 'group-a', true);
        expect(s1.has('group-a')).toBe(true);
        expect(s1.has('group-b')).toBe(false);
        expect(s1.has('dpc-node-peer')).toBe(false);

        const s2 = setSendingChat(s1, 'group-a', false);
        expect(s2.has('group-a')).toBe(false);
    });

    it('checkSendCommandResult rejects false (disconnected socket), null, and backend error status', () => {
        expect(checkSendCommandResult(false, 'group failed')).toBe('Not connected to backend');
        expect(checkSendCommandResult(null, 'group failed')).toBe('group failed');
        expect(checkSendCommandResult({ status: 'error', message: 'Peer offline' }, 'group failed')).toBe('Peer offline');
        expect(checkSendCommandResult({ status: 'success', message_id: 'm1' }, 'group failed')).toBeNull();
        expect(checkSendCommandResult({ status: 'sending', message_id: 'm2' }, 'p2p failed')).toBeNull();
    });

    it('keys filePreparation state by chat so one finishing chat does not clear another concurrent send', () => {
        let state = new Map<string, FilePreparationState>();
        state = applyFilePreparationEvent(state, 'progress', {
            conversation_id: 'group-a',
            filename: 'a.bin',
            phase: 'hashing_file',
            percent: 40,
        });
        state = applyFilePreparationEvent(state, 'progress', {
            conversation_id: 'group-b',
            filename: 'b.bin',
            phase: 'hashing_file',
            percent: 75,
        });

        expect(state.get('group-a')?.progress?.percent).toBe(40);
        expect(state.get('group-b')?.progress?.percent).toBe(75);

        state = clearFilePreparationEntry(state, 'group-a');
        expect(state.has('group-a')).toBe(false);
        expect(state.get('group-b')?.progress?.percent).toBe(75);
        expect(state.get('group-b')?.progress?.filename).toBe('b.bin');
    });
});
