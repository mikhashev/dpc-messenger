import { describe, it, expect } from 'vitest';
import { archiveBefore, archiveTitle, messagesWord, newestFirst, withOlderPage, type SessionArchive } from './sessionArchives';
import chatList from '../components/ChatMessageList.svelte?raw';
import dialog from '../components/SessionArchiveDialog.svelte?raw';
import historyPanel from '../panels/ChatHistorySyncPanel.svelte?raw';
import page from '../../routes/+page.svelte?raw';

const row = (filename: string, extra: Partial<SessionArchive> = {}): SessionArchive => ({
    filename, archived_at: '2026-10-02T10:00:00+00:00', reason: 'reset', message_count: 3, first_message: null, ...extra,
});
const A = row('2026-10-01T10-00-00_reset_session.json');
const B = row('2026-10-02T10-00-00_reset_session.json');
const C = row('2026-11-01T10-00-00_reset_session.json');
const message = (id: string) => ({ id, sender: 'user', text: id, timestamp: 1 }) as any;

describe('archiveBefore', () => {
    it('is the newest session when none is shown, whatever the order of the list', () => {
        expect(archiveBefore([A, B, C], null)).toBe(C);
        expect(archiveBefore([C, A, B], null)).toBe(C);
    });

    it('is the one closed just before the shown one', () => {
        expect(archiveBefore([A, B, C], C.filename)).toBe(B);
        expect(archiveBefore([A, C], B.filename)).toBe(A);  // the shown one was pruned meanwhile
    });

    it('is nothing before the oldest, or in an empty archive', () => {
        expect(archiveBefore([A, B], A.filename)).toBeNull();
        expect(archiveBefore([], null)).toBeNull();
    });
});

describe('the words of a session', () => {
    const iso = (d: Date) => d.toISOString();

    it('names the moment of closing, and late records as what they are', () => {
        expect(archiveTitle(B, iso)).toBe('Session closed 2026-10-02T10:00:00.000Z');
        expect(archiveTitle(row('x', { reason: 'before_boundary' }), iso)).toContain('Late messages of a closed session');
    });

    it('falls back to the file name for an unreadable moment', () => {
        expect(archiveTitle(row('odd_session.json', { archived_at: '' }), iso)).toBe('odd_session.json');
        expect(archiveTitle(row('odd_session.json', { archived_at: 'never' }), iso)).toBe('odd_session.json');
    });

    it('counts one message and several', () => {
        expect(messagesWord(1)).toBe('1 message');
        expect(messagesWord(0)).toBe('0 messages');
    });

    it('lists the newest first and leaves the answer as it was', () => {
        const rows = [A, B, C];
        expect(newestFirst(rows)).toEqual([C, B, A]);
        expect(rows).toEqual([A, B, C]);
    });
});

describe('withOlderPage', () => {
    const shown = { archive: B, messages: [message('m3')], hasOlder: true };

    it('puts the page in front, each message once', () => {
        const next = withOlderPage(shown, { messages: [message('m1'), message('m3')], hasOlder: true });
        expect(next.messages.map((m) => m.id)).toEqual(['m1', 'm3']);
        expect(next.hasOlder).toBe(true);
    });

    it('stops asking when a page brings nothing new', () => {
        expect(withOlderPage(shown, { messages: [message('m3')], hasOlder: true }).hasOlder).toBe(false);
        expect(withOlderPage(shown, { messages: [], hasOlder: false }).hasOlder).toBe(false);
    });
});

// Vitest runs without a DOM here, so the wiring is read from the sources.
describe('an archived session is for viewing only', () => {
    it('never enters the live messages or the ids already seen', () => {
        const start = historyPanel.indexOf('export async function loadArchivePage');
        const body = historyPanel.slice(start, historyPanel.indexOf('export async function refreshPager'));
        expect(start).toBeGreaterThan(0);
        expect(body).not.toMatch(/chatHistories|processedMessageIds\.|setPager/);
    });

    it('is drawn with nothing that asks a peer for a file or sends one', () => {
        expect(chatList).toContain('{@render messageRow(msg, i, true)}');
        const start = chatList.indexOf('{#snippet messageRow(');
        const body = chatList.slice(start, chatList.indexOf('{/snippet}', start));
        for (const call of body.match(/.*\{@render sentFileRow\(.*/g) ?? []) expect(call).toContain('{#if !archived}');
        for (const call of body.match(/missingFileRow\([^)]*\)/g) ?? []) expect(call).toContain('archived');
        expect(body).toContain('{#if !archived && againIndexes(msg).length > 1}');
    });

    it('asks for the next page again after one failed', () => {
        const start = chatList.indexOf('function loadOlderArchived()');
        expect(start).toBeGreaterThan(0);
        expect(chatList.slice(start, chatList.indexOf('void readArchive', start))).not.toContain('archiveError');
    });

    it('leaves Escape to a vote opened over the list', () => {
        expect(dialog).toContain('<svelte:window onkeydowncapture={onKey} />');
        expect(dialog).toContain('if (open[open.length - 1] === dialog) onClose();');
    });

    it('is offered again after a reset under the open window', () => {
        expect(page).toMatch(/resetPager\(convId\);\s*void chatHistorySyncComp\?\.refreshPager\(convId\);/);
    });
});
