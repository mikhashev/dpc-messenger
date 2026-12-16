/**
 * Dictate in chat A, press "To input box", open chat B before the transcription
 * returns: the words belong to A's draft, and B's draft must not change. The
 * switch-back is part of the case, because A's box is refilled from the parked map.
 */

import { describe, it, expect } from 'vitest';
import chatPanelSrc from '../panels/ChatPanel.svelte?raw';
import {
    appendToChatDraft,
    clearParkedAttachments,
    clearParkedFile,
    clearParkedVoicePreview,
    collectParkedVoicePreviews,
    hasParkedVoicePreview,
    parkImageInChat,
    restoreVoicePreviewToChat,
    switchChatAttachments,
    switchChatDraft,
    type ChatComposerAttachmentsState,
    type ChatDraftState,
    type ParkedComposerAttachments,
} from './chatDraftInputs';

const A = 'dpc-node-aaaa';
const B = 'group-bbbb';

describe('switchChatDraft', () => {
    it('parks the outgoing text and loads the incoming draft', () => {
        const drafts = new Map([[B, 'half a sentence']]);
        const next = switchChatDraft({ drafts, currentInput: 'typed in A' }, A, B);
        expect(next.currentInput).toBe('half a sentence');
        expect(next.drafts.get(A)).toBe('typed in A');
    });

    it('opens a chat with no parked draft empty', () => {
        expect(switchChatDraft({ drafts: new Map(), currentInput: 'typed in A' }, A, B).currentInput).toBe('');
    });
});

describe('appendToChatDraft', () => {
    it('writes into the box when the chat is still the one open, as before', () => {
        const state: ChatDraftState = { drafts: new Map(), currentInput: 'hello' };
        const next = appendToChatDraft(state, A, A, 'world');
        expect(next.currentInput).toBe('hello world');
        expect(next.drafts).toBe(state.drafts);
    });

    it('does not put a space in front of an empty box', () => {
        const next = appendToChatDraft({ drafts: new Map(), currentInput: '' }, A, A, 'words');
        expect(next.currentInput).toBe('words');
    });

    it('lands in the originating chat when the user switched while it was transcribing', () => {
        // In A with a started draft; press the button; open B, which has its own draft.
        let state: ChatDraftState = { drafts: new Map([[B, 'draft of B']]), currentInput: 'draft of A' };
        state = switchChatDraft(state, A, B);
        expect(state.currentInput).toBe('draft of B');

        // The transcription returns while B is open.
        state = appendToChatDraft(state, B, A, 'dictated words');
        expect(state.currentInput).toBe('draft of B');
        expect(state.drafts.get(A)).toBe('draft of A dictated words');

        // B is left with exactly what it had, and going back to A shows the words.
        state = switchChatDraft(state, B, A);
        expect(state.drafts.get(B)).toBe('draft of B');
        expect(state.currentInput).toBe('draft of A dictated words');
    });

    it('creates the parked draft when the originating chat had none', () => {
        const state: ChatDraftState = { drafts: new Map(), currentInput: 'draft of B' };
        const next = appendToChatDraft(state, B, A, 'dictated words');
        expect(next.drafts.get(A)).toBe('dictated words');
        expect(next.currentInput).toBe('draft of B');
    });

    it('changes nothing for an empty transcription', () => {
        const state: ChatDraftState = { drafts: new Map(), currentInput: 'draft of B' };
        expect(appendToChatDraft(state, B, A, '')).toBe(state);
    });
});

describe('switchChatAttachments', () => {
    type Img = { dataUrl: string; filename: string; sizeBytes: number };
    type FileRef = { filePath: string; fileName: string; sizeBytes: number };
    type VoiceRef = { blob: object; duration: number; filePath?: string };

    const empty = (
        over: Partial<ChatComposerAttachmentsState<Img, FileRef, VoiceRef>> = {},
    ): ChatComposerAttachmentsState<Img, FileRef, VoiceRef> => ({
        parked: new Map(),
        pendingImage: null,
        describeForAgents: false,
        pendingFile: null,
        voicePreview: null,
        ...over,
    });

    it('keeps a pasted screenshot and describeForAgents when switching to another chat and back', () => {
        const imgA: Img = { dataUrl: 'data:image/png;base64,AAA', filename: 'paste_1.png', sizeBytes: 42 };
        let state = empty({ pendingImage: imgA, describeForAgents: true });

        state = switchChatAttachments(state, A, B);
        expect(state.pendingImage).toBeNull();
        expect(state.describeForAgents).toBe(false);
        expect(state.parked.get(A)).toEqual({
            pendingImage: imgA,
            describeForAgents: true,
            pendingFile: null,
            voicePreview: null,
        });

        state = switchChatAttachments(state, B, A);
        expect(state.pendingImage).toBe(imgA);
        expect(state.describeForAgents).toBe(true);
        expect(state.parked.has(A)).toBe(false);
    });

    it('keeps picked files isolated per chat without leaking across chats', () => {
        const fileA: FileRef = { filePath: '/tmp/a.pdf', fileName: 'a.pdf', sizeBytes: 10 };
        const fileB: FileRef = { filePath: '/tmp/b.pdf', fileName: 'b.pdf', sizeBytes: 20 };

        let state = empty({ pendingFile: fileA });
        state = switchChatAttachments(state, A, B);
        expect(state.pendingFile).toBeNull();

        state = { ...state, pendingFile: fileB };
        state = switchChatAttachments(state, B, A);
        expect(state.pendingFile).toBe(fileA);
        expect(state.parked.get(B)?.pendingFile).toBe(fileB);

        state = switchChatAttachments(state, A, B);
        expect(state.pendingFile).toBe(fileB);
        expect(state.parked.get(A)?.pendingFile).toBe(fileA);
    });

    it('keeps a voice preview per chat across switches', () => {
        const voiceA: VoiceRef = { blob: {}, duration: 7.5, filePath: '/tmp/rec_a.wav' };
        let state = empty({ voicePreview: voiceA });

        state = switchChatAttachments(state, A, B);
        expect(state.voicePreview).toBeNull();
        expect(hasParkedVoicePreview(state.parked, A, voiceA)).toBe(true);

        state = switchChatAttachments(state, B, A);
        expect(state.voicePreview).toBe(voiceA);
        expect(hasParkedVoicePreview(state.parked, A, voiceA)).toBe(false);
    });

    it('drops cleared attachments instead of resurrecting them on switch back', () => {
        const imgA: Img = { dataUrl: 'data:image/png;base64,AAA', filename: 'paste_1.png', sizeBytes: 42 };
        let state = empty({ pendingImage: imgA, describeForAgents: true });

        state = switchChatAttachments(state, A, B);
        state = switchChatAttachments(state, B, A);
        expect(state.pendingImage).toBe(imgA);

        // User clears or sends the image in A before switching again.
        state = { ...state, pendingImage: null, describeForAgents: false };
        state = switchChatAttachments(state, A, B);
        expect(state.parked.has(A)).toBe(false);

        state = switchChatAttachments(state, B, A);
        expect(state.pendingImage).toBeNull();
        expect(state.describeForAgents).toBe(false);
    });

    it('parks an async paste into the originating chat, replacing its parked file but keeping voicePreview', () => {
        const fileA: FileRef = { filePath: '/tmp/a.pdf', fileName: 'a.pdf', sizeBytes: 10 };
        const voiceA: VoiceRef = { blob: {}, duration: 5, filePath: '/tmp/rec_a.wav' };
        const imgA: Img = { dataUrl: 'data:image/png;base64,LATE', filename: 'late.png', sizeBytes: 99 };

        let state = empty({ pendingFile: fileA, voicePreview: voiceA });
        state = switchChatAttachments(state, A, B);
        const updatedParked = parkImageInChat(state.parked, A, imgA);

        expect(updatedParked.get(A)).toEqual({
            pendingImage: imgA,
            describeForAgents: false,
            pendingFile: null,
            voicePreview: voiceA,
        });
    });

    it('clears exact parked file/voice references and leaves newer replacements untouched', () => {
        const fileA1: FileRef = { filePath: '/tmp/a1.pdf', fileName: 'a1.pdf', sizeBytes: 10 };
        const fileA2: FileRef = { filePath: '/tmp/a2.pdf', fileName: 'a2.pdf', sizeBytes: 12 };
        const voiceA1: VoiceRef = { blob: {}, duration: 3, filePath: '/tmp/v1.wav' };
        const voiceA2: VoiceRef = { blob: {}, duration: 4, filePath: '/tmp/v2.wav' };

        let parked = new Map<string, ParkedComposerAttachments<Img, FileRef, VoiceRef>>([
            [A, { pendingImage: null, describeForAgents: false, pendingFile: fileA1, voicePreview: voiceA1 }],
            [B, { pendingImage: null, describeForAgents: false, pendingFile: fileA2, voicePreview: voiceA2 }],
        ]);
        expect(collectParkedVoicePreviews(parked)).toEqual([voiceA1, voiceA2]);

        // Clearing an older reference does not touch a different object.
        expect(clearParkedFile(parked, A, fileA2)).toBe(parked);
        expect(clearParkedVoicePreview(parked, A, voiceA2)).toBe(parked);

        parked = clearParkedFile(parked, A, fileA1);
        expect(parked.get(A)?.pendingFile).toBeNull();
        expect(parked.get(A)?.voicePreview).toBe(voiceA1);

        parked = clearParkedVoicePreview(parked, A, voiceA1);
        expect(parked.has(A)).toBe(false);
        expect(collectParkedVoicePreviews(parked)).toEqual([voiceA2]);
    });

    it('ChatPanel wires chat switching through switchChatAttachments without discarding attachments', () => {
        const switchStart = chatPanelSrc.indexOf('// Save / restore draft when chat switches');
        expect(switchStart).toBeGreaterThan(-1);
        const switchBlock = chatPanelSrc.slice(switchStart, switchStart + 700);
        expect(switchBlock).toContain('switchChatAttachments');
        expect(switchBlock).not.toContain('pendingImage = null');
        expect(switchBlock).not.toContain('pendingFile = null');
        expect(switchBlock).not.toContain('discardVoicePreview');
    });

    it('restoreVoicePreviewToChat returns a failed group recording to the active or parked slot only when free', () => {
        const rec1: VoiceRef = { blob: {}, duration: 3, filePath: '/tmp/v1.wav' };
        const rec2: VoiceRef = { blob: {}, duration: 4, filePath: '/tmp/v2.wav' };
        const fileA: FileRef = { filePath: '/tmp/a.pdf', fileName: 'a.pdf', sizeBytes: 10 };

        // Active chat free -> restored into live voicePreview
        const r1 = restoreVoicePreviewToChat(
            { activeChatId: A, voicePreview: null, parked: new Map() },
            A,
            rec1,
        );
        expect(r1.restored).toBe(true);
        expect(r1.voicePreview).toBe(rec1);

        // Active chat occupied -> untouched, restored: false
        const r2 = restoreVoicePreviewToChat(
            { activeChatId: A, voicePreview: rec2, parked: new Map() },
            A,
            rec1,
        );
        expect(r2.restored).toBe(false);
        expect(r2.voicePreview).toBe(rec2);

        // Switched to B -> restored into A's parked slot preserving other parked attachments
        const parkedWithFile = new Map<string, ParkedComposerAttachments<Img, FileRef, VoiceRef>>([
            [A, { pendingImage: null, describeForAgents: false, pendingFile: fileA, voicePreview: null }],
        ]);
        const r3 = restoreVoicePreviewToChat(
            { activeChatId: B, voicePreview: null, parked: parkedWithFile },
            A,
            rec1,
        );
        expect(r3.restored).toBe(true);
        expect(r3.voicePreview).toBeNull();
        expect(r3.parked.get(A)?.voicePreview).toBe(rec1);
        expect(r3.parked.get(A)?.pendingFile).toBe(fileA);
        expect(parkedWithFile.get(A)?.voicePreview).toBeNull();

        // Switched to B with newer recording already parked in A -> kept, restored: false
        const r4 = restoreVoicePreviewToChat(
            {
                activeChatId: B,
                voicePreview: null,
                parked: new Map([[A, { pendingImage: null, describeForAgents: false, pendingFile: null, voicePreview: rec2 }]]),
            },
            A,
            rec1,
        );
        expect(r4.restored).toBe(false);
        expect(r4.parked.get(A)?.voicePreview).toBe(rec2);
    });

    it('ChatPanel wires parked attachments through refusal, timeout, late confirmation, and voice send', () => {
        const refuseStart = chatPanelSrc.indexOf('function restoreRefusedAgentSend');
        const refuseEnd = chatPanelSrc.indexOf('async function _sendTelegramMessage');
        expect(refuseStart).toBeGreaterThan(-1);
        expect(refuseEnd).toBeGreaterThan(refuseStart);
        const agentRestoreBlock = chatPanelSrc.slice(refuseStart, refuseEnd);
        expect(agentRestoreBlock.match(/parked: parkedAttachments/g)?.length).toBe(3);
        expect(agentRestoreBlock.match(/parkedAttachments = next\.parked;/g)?.length).toBe(3);

        const voiceStart = chatPanelSrc.indexOf('async function handleSendVoiceMessage');
        const voiceEnd = chatPanelSrc.indexOf('async function handleTranscribeVoiceMessage');
        expect(voiceStart).toBeGreaterThan(-1);
        expect(voiceEnd).toBeGreaterThan(voiceStart);
        const voiceBlock = chatPanelSrc.slice(voiceStart, voiceEnd);
        expect(voiceBlock).toContain('restoreVoicePreviewToChat');
        expect(voiceBlock).toContain('if (!back.restored)');
        expect(voiceBlock).toContain('sendToTelegram(sendChatId');
        expect(voiceBlock).toContain('sendGroupVoiceMessage(sendChatId');
        expect(voiceBlock).toContain('sendVoiceMessage(sendChatId');

        const transcribeStart = chatPanelSrc.indexOf('async function handleTranscribeVoiceMessage');
        const transcribeBlock = chatPanelSrc.slice(transcribeStart, transcribeStart + 400);
        expect(transcribeBlock).toContain('parks voicePreview');
    });

    it('switches chats with 2 screenshots + 1 file + describeForAgents intact in order', () => {
        const shot1 = { id: 'i1', kind: 'image' as const };
        const shot2 = { id: 'i2', kind: 'image' as const };
        const doc = { id: 'f1', kind: 'file' as const };
        const s1 = switchChatAttachments(
            {
                parked: new Map(),
                pendingImage: null,
                describeForAgents: true,
                pendingFile: null,
                voicePreview: null,
                pendingAttachments: [shot1, shot2, doc],
            },
            A,
            B,
        );
        expect(s1.pendingAttachments).toEqual([]);
        expect(s1.describeForAgents).toBe(false);
        expect(s1.parked.get(A)?.pendingAttachments).toEqual([shot1, shot2, doc]);

        const s2 = switchChatAttachments(s1, B, A);
        expect(s2.pendingAttachments).toEqual([shot1, shot2, doc]);
        expect(s2.describeForAgents).toBe(true);
    });

    it('clearParkedAttachments with resetDescribe clears parked describeForAgents once no image remains', () => {
        const shot = { id: 'i1', kind: 'image' as const };
        const doc = { id: 'f1', kind: 'file' as const };
        const parked = new Map([[A, {
            pendingImage: null,
            describeForAgents: true,
            pendingFile: null,
            voicePreview: null,
            pendingAttachments: [shot, doc],
        }]]);

        const emptied = clearParkedAttachments(parked, A, [shot, doc], true);
        expect(emptied.has(A)).toBe(false);

        const docOnlyLeft = clearParkedAttachments(parked, A, [shot], true);
        expect(docOnlyLeft.get(A)?.pendingAttachments).toEqual([doc]);
        expect(docOnlyLeft.get(A)?.describeForAgents).toBe(false);

        const imgLeft = clearParkedAttachments(parked, A, [doc], true);
        expect(imgLeft.get(A)?.pendingAttachments).toEqual([shot]);
        expect(imgLeft.get(A)?.describeForAgents).toBe(true);

        // PendingFile using .fileName with image extension (.png) is also recognized as describable
        const pngFile = { id: 'f-png', kind: 'file' as const, file: { fileName: 'chart.png', filePath: 'chart.png', sizeBytes: 120 } };
        const parkedWithPng = new Map([[A, {
            pendingImage: null,
            describeForAgents: true,
            pendingFile: null,
            voicePreview: null,
            pendingAttachments: [pngFile, doc],
        }]]);
        const afterDocRemoved = clearParkedAttachments(parkedWithPng, A, [doc], true);
        expect(afterDocRemoved.get(A)?.describeForAgents).toBe(true);
        const afterPngRemoved = clearParkedAttachments(parkedWithPng, A, [pngFile], true);
        expect(afterPngRemoved.get(A)?.describeForAgents).toBe(false);
    });
});
