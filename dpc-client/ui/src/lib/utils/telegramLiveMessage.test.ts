import { describe, it, expect } from 'vitest';
import { mapBackendMessage } from './messageMapper';
import { mergeBackfillWithLive } from './liveMessageIdentity';
import chatPanelSrc from '../panels/ChatPanel.svelte?raw';
import telegramPanelSrc from '../panels/TelegramPanel.svelte?raw';
import { composerAfterRefusal } from './agentChatAttachment';
import {
    normalizeTranscription,
    sentAttachments,
    takeRecordId,
    telegramBubbleId,
    telegramBubbleTime,
    upsertById,
} from './telegramLiveMessage';

const STORED_ID = 'telegram-voice-77';
const SENT_AT = '2026-09-30T09:36:09+00:00';

/** Shaped like the record the backend stores for a Telegram voice message. */
const stored = {
    message_id: STORED_ID,
    id: STORED_ID,
    role: 'user',
    content: 'hello there',
    timestamp: SENT_AT,
    sender_name: 'Mike',
    attachments: [{ type: 'voice', filename: 'v.ogg', file_path: '/x/v.ogg', transcription: 'hello there' }],
};

/** What TelegramPanel builds from the event. */
const liveBubble = (payload: any) => ({
    id: telegramBubbleId(payload, 'voice'),
    timestamp: telegramBubbleTime(payload),
    text: 'hello there',
    attachments: [{ type: 'voice', transcription: normalizeTranscription(payload.transcription, payload.transcription_provider) }],
});

describe('a Telegram voice event arriving after the stored copy', () => {
    const event = { message_id: STORED_ID, timestamp: SENT_AT, transcription: 'hello there', transcription_provider: 'whisper_local' };

    it('replaces the stored copy: one entry, the backend time', () => {
        const history = [mapBackendMessage(stored, { index: 0, totalCount: 1 })];
        const next = upsertById(history as any[], liveBubble(event) as any);

        expect(next).toHaveLength(1);
        expect(next[0].timestamp).toBe(new Date(SENT_AT).getTime());
        expect(next[0].attachments[0].transcription.text).toBe('hello there');
    });

    it('still appends when the event arrives first and the copy is not there yet', () => {
        expect(upsertById([], liveBubble(event) as any)).toHaveLength(1);
    });

    it('leaves one entry when the history is opened after the event', () => {
        const live = liveBubble(event);
        const loaded = [mapBackendMessage(stored, { index: 0, totalCount: 1 })];
        expect(mergeBackfillWithLive(loaded as any[], [live as any])).toHaveLength(1);
    });

    it('falls back to a clock id only when the event carries none', () => {
        expect(telegramBubbleId({}, 'voice', 5)).toBe('telegram-voice-5');
        expect(telegramBubbleTime({}, 9)).toBe(9);
    });
});

describe('a history entry with a string transcription', () => {
    it('reaches the player as {text, provider}', () => {
        const mapped = mapBackendMessage(stored, { index: 0, totalCount: 1 });
        expect(mapped.attachments[0].transcription).toEqual({ text: 'hello there', provider: 'unknown' });
    });

    it('leaves the object shape alone', () => {
        const obj = { text: 'x', provider: 'p', confidence: 0.9 };
        const mapped = mapBackendMessage({ ...stored, attachments: [{ type: 'voice', transcription: obj }] }, { index: 0, totalCount: 1 });
        expect(mapped.attachments[0].transcription).toBe(obj);
    });

    it('shows no box for an empty string', () => {
        expect(normalizeTranscription('')).toBeUndefined();
    });
});

describe('the bubble of a message sent to Telegram', () => {
    const list = [{ id: 'old', text: 'a' }, { id: 'bubble', text: 'b' }];

    it('takes the id of its record, so a history read later finds it', () => {
        const messages = takeRecordId(list, 'bubble', 'record');
        expect(messages.map(({ id }) => id)).toEqual(['old', 'record']);
        expect(mergeBackfillWithLive([{ id: 'old', text: 'a' }, { id: 'record', text: 'b' }], messages)).toHaveLength(2);
    });

    it('goes where the history was read meanwhile and the record is there', () => {
        expect(takeRecordId([...list, { id: 'record', text: 'b' }], 'bubble', 'record').map(({ id }) => id)).toEqual(['old', 'record']);
    });

    it('stays as it is with a backend that names no record, or where it is no more', () => {
        expect(takeRecordId(list, 'bubble', undefined)).toBe(list);
        expect(takeRecordId(list, 'gone', 'record')).toBe(list);
    });
});

describe('the attachment of a message sent to Telegram', () => {
    const shown = { type: 'voice', filename: 'voice_1.webm', file_path: '', size_bytes: 3 };

    it('is the copy the backend keeps, so it can be opened at once', () => {
        const kept = { type: 'voice', filename: 'voice_2.webm', file_path: '/x/files/voice_2.webm' };
        expect(sentAttachments({ attachments: [kept] }, shown)).toEqual([{ ...kept, size_bytes: 3 }]);
    });

    it.each([[{}], [{ attachments: [] }], [{ attachments: null }], [undefined]])('is what was shown where the backend names none: %j', (result) => {
        expect(sentAttachments(result, shown)).toEqual([shown]);
    });

    it('is taken from the answer for a voice, a picture and a file', () => {
        expect(chatPanelSrc.match(/sentAttachments(<MessageAttachment>)?\(result, /g)).toHaveLength(3);
    });
});

describe('a text Telegram refused', () => {
    const start = chatPanelSrc.indexOf('async function _sendTelegramMessage');
    const send = chatPanelSrc.slice(start, chatPanelSrc.indexOf('// ----', start));
    const [answered, unanswered] = send.split('catch (error)');

    it('takes its bubble away and gives the words back; with no answer the bubble stays', () => {
        expect(answered).toMatch(/result\.status === 'error'\) \{\s*restoreRefusedAgentSend\(\{ chatId, text, bubbleId \}/);
        expect(unanswered).not.toContain('restoreRefusedAgentSend');
    });

    it.each([['telegram-1', 'more', 'hello\nmore', undefined], ['telegram-2', 'more', 'more', 'hello']])(
        'puts the words into the chat they were for, with %s open', (activeChatId, currentInput, input, draft) => {
            const next = composerAfterRefusal(
                { activeChatId, currentInput, drafts: new Map(), pendingFile: null, pendingImage: null, voicePreview: null },
                { chatId: 'telegram-1', text: 'hello', bubbleId: 'b' },
            );
            expect(next.currentInput).toBe(input);
            if (draft) expect(next.drafts.get('telegram-1')).toBe(draft);
        });
});

describe('the time of what comes from Telegram', () => {
    it.each([['not a date'], [''], [null]])('is the clock\'s where the event has none that can be read: %j', (timestamp) => {
        expect(telegramBubbleTime({ timestamp }, 9)).toBe(9);
    });

    it('is read the same way for a text, a voice, a picture and a file', () => {
        expect(telegramPanelSrc.match(/= telegramBubbleTime\(/g)).toHaveLength(4);
        expect(telegramPanelSrc).not.toContain('new Date(timestamp)');
    });
});
