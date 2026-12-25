/**
 * The UI's wait for a file-sending command, and the chat line for a refusal.
 *
 * A 47 GB file sent to a group ran on the 60 s default timeout, because only
 * `send_file` scaled with size; `send_group_file` and `send_group_image` did not.
 */

import { describe, it, expect, vi } from 'vitest';
import {
    CommandTimeoutError,
    SocketClosedError,
    dataUrlBytes,
    fileSendTimeoutFor,
    fileSendTimeoutMs,
    isCommandTimeoutError,
    isSocketClosedError,
    rejectPendingOnSocketClose,
    type PendingCommandEntry,
} from './fileSendTimeout';
import { cancelReasonText, refusalNotice } from './fileTransferNotice';

const GB = 1024 * 1024 * 1024;

describe('fileSendTimeoutMs', () => {
    it('keeps the formula send_file always had: 60 s + 40 s per GB + 20 s', () => {
        expect(fileSendTimeoutMs(0)).toBe(80_000);
        expect(fileSendTimeoutMs(1 * GB)).toBe(120_000);
        expect(fileSendTimeoutMs(10 * GB)).toBe(480_000);
    });

    it('scales a 47 GB file well past the 60 s default', () => {
        expect(fileSendTimeoutMs(47 * GB)).toBe(80_000 + 47 * 40_000);
    });

    it('treats a missing or nonsense size as zero', () => {
        expect(fileSendTimeoutMs(NaN)).toBe(80_000);
        expect(fileSendTimeoutMs(-5)).toBe(80_000);
    });
});

describe('fileSendTimeoutFor', () => {
    it('scales send_file and send_group_file by file_size_bytes', () => {
        expect(fileSendTimeoutFor('send_file', { file_size_bytes: 5 * GB })).toBe(280_000);
        expect(fileSendTimeoutFor('send_group_file', { file_size_bytes: 5 * GB })).toBe(280_000);
    });

    it('sizes send_group_image from the image it carries', () => {
        const oneMb = 'A'.repeat(Math.ceil((1024 * 1024 * 4) / 3));
        const t = fileSendTimeoutFor('send_group_image', { image_base64: `data:image/png;base64,${oneMb}` });
        expect(t).toBeGreaterThanOrEqual(80_000);
        expect(t).toBeLessThan(81_000);
    });

    it('leaves every other command to its own timeout', () => {
        expect(fileSendTimeoutFor('send_group_message', {})).toBeNull();
        expect(fileSendTimeoutFor('send_p2p_image', {})).toBeNull();
        expect(fileSendTimeoutFor('connect_to_peer', {})).toBeNull();
    });

    it('gives a group file with no measured size the 80 s floor, not the 60 s default', () => {
        expect(fileSendTimeoutFor('send_group_file', { group_id: 'g', file_path: 'x' })).toBe(80_000);
    });

    it('sums sizes across send_group_attachments and send_p2p_attachments', () => {
        const twoMb = 'A'.repeat(Math.ceil((2 * 1024 * 1024 * 4) / 3));
        const multiPayload = {
            attachments: [
                { kind: 'image', image_base64: `data:image/png;base64,${twoMb}`, filename: 'shot1.png' },
                { kind: 'file', file_path: 'big.iso', file_size_bytes: 5 * GB },
            ],
        };
        expect(fileSendTimeoutFor('send_group_attachments', multiPayload)).toBeGreaterThan(280_000);
        expect(fileSendTimeoutFor('send_p2p_attachments', multiPayload)).toBeGreaterThan(280_000);
    });

    it('removes wall-clock VL timeout (Infinity) when describe_for_agents is enabled on group image sends', () => {
        const twoMb = 'A'.repeat(Math.ceil((2 * 1024 * 1024 * 4) / 3));
        const basePayload = {
            attachments: [
                { kind: 'image', image_base64: `data:image/png;base64,${twoMb}`, filename: 'shot1.png' },
                { kind: 'file', file_path: 'notes.txt', file_size_bytes: 1024 },
            ],
            describe_for_agents: false,
        };
        const vlPayload = { ...basePayload, describe_for_agents: true };
        const baseMs = fileSendTimeoutFor('send_group_attachments', basePayload)!;
        expect(Number.isFinite(baseMs)).toBe(true);
        expect(fileSendTimeoutFor('send_group_attachments', vlPayload)).toBe(Infinity);
        expect(fileSendTimeoutFor('send_group_image', { image_base64: `data:image/png;base64,${twoMb}`, describe_for_agents: true })).toBe(Infinity);

        // Files-only bundle with describe_for_agents or P2P keep finite timeout
        expect(Number.isFinite(fileSendTimeoutFor('send_group_attachments', {
            attachments: [{ kind: 'file', file_path: 'notes.txt', file_size_bytes: 1024 }],
            describe_for_agents: true,
        })!)).toBe(true);
        expect(fileSendTimeoutFor('send_p2p_attachments', vlPayload)).toBe(baseMs);
    });

    it('adds bounded pacing slot-wait margin across group online fan-out and P2P > 3 transfers', () => {
        const three = Array.from({ length: 3 }, (_, i) => ({ kind: 'file', file_path: `f${i}.txt`, file_size_bytes: 0 }));
        const seven = Array.from({ length: 7 }, (_, i) => ({ kind: 'file', file_path: `f${i}.txt`, file_size_bytes: 0 }));
        const t3 = fileSendTimeoutFor('send_p2p_attachments', { attachments: three })!;
        const t7 = fileSendTimeoutFor('send_p2p_attachments', { attachments: seven })!;
        expect(t7 - t3).toBe(Math.ceil(7 / 3) * 60_000);

        // Group fan-out scales by onlineMembers (capped at 600 s margin)
        const ten = Array.from({ length: 10 }, (_, i) => ({ kind: 'file', file_path: `f${i}.txt`, file_size_bytes: 0 }));
        const groupFanout = fileSendTimeoutFor('send_group_attachments', { attachments: ten }, { onlineMembers: 5 })!;
        expect(groupFanout - t3).toBe(600_000);
    });
});

describe('CommandTimeoutError, SocketClosedError & rejectPendingOnSocketClose', () => {
    it('distinguishes real local command timeouts from backend errors and socket close errors', () => {
        const timeoutErr = new CommandTimeoutError('send_group_attachments', 120);
        const closedErr = new SocketClosedError('Connection to backend closed', 1006);
        expect(isCommandTimeoutError(timeoutErr)).toBe(true);
        expect(isSocketClosedError(timeoutErr)).toBe(false);
        expect(isSocketClosedError(closedErr)).toBe(true);
        expect(isCommandTimeoutError(closedErr)).toBe(false);
        expect(isCommandTimeoutError(new Error('Connection timed out'))).toBe(false);
        expect(isSocketClosedError(new Error('Connection closed'))).toBe(false);
    });

    it('rejects in-flight file sends immediately with SocketClosedError while preserving agent turn commands on unplanned close', () => {
        const pending = new Map<string, PendingCommandEntry>();
        const groupReject = vi.fn();
        const p2pReject = vi.fn();
        const turnReject = vi.fn();
        pending.set('cmd-group', { resolve: vi.fn(), reject: groupReject });
        pending.set('cmd-p2p', { resolve: vi.fn(), reject: p2pReject });
        pending.set('cmd-turn', { resolve: vi.fn(), reject: turnReject, turnConversationId: 'agent_001' });

        const count = rejectPendingOnSocketClose(pending, 1006, 'Backend restarted');
        expect(count).toBe(2);
        expect(groupReject).toHaveBeenCalledTimes(1);
        expect(p2pReject).toHaveBeenCalledTimes(1);
        expect(isSocketClosedError(groupReject.mock.calls[0][0])).toBe(true);
        expect(isSocketClosedError(p2pReject.mock.calls[0][0])).toBe(true);
        expect(isCommandTimeoutError(groupReject.mock.calls[0][0])).toBe(false);
        expect(turnReject).not.toHaveBeenCalled();
        expect(pending.has('cmd-turn')).toBe(true);

        // Manual disconnect clears turn commands too
        expect(rejectPendingOnSocketClose(pending, 1000, 'Manual', true)).toBe(1);
        expect(turnReject).toHaveBeenCalledTimes(1);
        expect(pending.size).toBe(0);
    });
});

describe('dataUrlBytes', () => {
    it('counts decoded bytes, padding included', () => {
        expect(dataUrlBytes('data:text/plain;base64,aGVsbG8=')).toBe(5);
        expect(dataUrlBytes('aGVsbG8=')).toBe(5);
        expect(dataUrlBytes('data:x;base64,YWJj')).toBe(3);
    });

    it('is zero for anything that is not a string', () => {
        expect(dataUrlBytes(undefined)).toBe(0);
        expect(dataUrlBytes(42)).toBe(0);
    });
});

describe('a refused upload', () => {
    const base = { transfer_id: 't1', reason: 'firewall_denied', filename: 'big.iso', node_id: 'dpc-node-b', direction: 'upload' };
    const names = (id: string) => (id === 'dpc-node-b' ? 'Boris' : undefined);

    it('puts the receiver sentence behind the reason', () => {
        expect(cancelReasonText({ ...base, denial_reason: 'File too large: 900.0 MB exceeds 100 MB limit' }))
            .toBe('firewall_denied: File too large: 900.0 MB exceeds 100 MB limit');
    });

    it('shows the bare reason for an older peer that sent no sentence', () => {
        expect(cancelReasonText(base)).toBe('firewall_denied');
        expect(refusalNotice(base, names)).toBeNull();
    });

    it('lands a chat line in the peer chat, naming the peer and the sentence', () => {
        const n = refusalNotice({ ...base, denial_reason: 'File transfer not permitted by firewall rules' }, names);
        expect(n).toEqual({
            chatId: 'dpc-node-b',
            text: 'Not sent: Boris refused big.iso (File transfer not permitted by firewall rules)',
        });
    });

    it('lands in the group chat when the transfer belonged to a group send', () => {
        const n = refusalNotice({ ...base, group_id: 'group-x', denial_reason: 'nope' }, names);
        expect(n?.chatId).toBe('group-x');
    });

    it('adds nothing for a download or a local cancel', () => {
        expect(refusalNotice({ ...base, direction: 'download', denial_reason: 'x' }, names)).toBeNull();
        expect(refusalNotice({ ...base, reason: 'user_cancelled' }, names)).toBeNull();
    });
});
