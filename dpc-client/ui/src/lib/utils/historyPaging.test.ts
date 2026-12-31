import { describe, it, expect } from 'vitest';
import { get } from 'svelte/store';
import {
    HISTORY_PAGE_LIMIT,
    historyPagers,
    setPager,
    resetPager,
    pageFacts,
    unloadedOlderCount,
    storedMessageCount,
    liveTotalFor,
    recordPageReload,
    loadedCountText,
    oldestRecordId,
    prependOlderPage,
    olderThanPage,
    mergeReloadedPage,
    shouldLoadOlder,
    pickAnchorIndex,
    scrollTopKeepingAnchor,
    readerIsAtBottom,
    boundaryLineText,
    startLineText,
    stopPagerUntilReopen,
    forgetPagerOnReopen,
    placeholdersOnly,
    type HistoryPager,
} from './historyPaging';

const m = (id: string, timestamp: number, extra: Record<string, unknown> = {}) => ({ id, timestamp, ...extra });
const open: HistoryPager = { hasOlder: true, boundary: null, liveCount: null, unloadedCount: null, stopped: false, loading: false };

describe('the page size', () => {
    it('is the backend default, so every caller asks for the same page', () => {
        expect(HISTORY_PAGE_LIMIT).toBe(100);
    });
});

describe('pageFacts', () => {
    it('reads has_older, boundary, and liveCount', () => {
        expect(pageFacts({ has_older: true, live_history_boundary: '2026-10-27T17:31:25+00:00', message_count: 250 }))
            .toEqual({ hasOlder: true, boundary: '2026-10-27T17:31:25+00:00', liveCount: 250 });
        expect(pageFacts({ has_older: false, message_count: 0 }))
            .toEqual({ hasOlder: false, boundary: null, liveCount: 0 });
    });

    it('treats an older backend or invalid message_count cleanly', () => {
        expect(pageFacts({ messages: [] })).toEqual({ hasOlder: false, boundary: null, liveCount: null });
        expect(pageFacts(undefined)).toEqual({ hasOlder: false, boundary: null, liveCount: null });
        expect(pageFacts({ has_older: 'yes', live_history_boundary: '', message_count: -1 })).toEqual({ hasOlder: false, boundary: null, liveCount: null });
        expect(pageFacts({ message_count: 12.5 })).toEqual({ hasOlder: false, boundary: null, liveCount: null });
        expect(pageFacts({ message_count: '42' })).toEqual({ hasOlder: false, boundary: null, liveCount: null });
    });
});

describe('setPager', () => {
    it('merges into the chat\'s state and leaves other chats alone', () => {
        setPager('chat-a', { hasOlder: true });
        setPager('chat-b', { boundary: 'x' });
        setPager('chat-a', { loading: true });
        const map = get(historyPagers);
        expect(map.get('chat-a')).toEqual({ hasOlder: true, boundary: null, liveCount: null, unloadedCount: null, stopped: false, loading: true });
        expect(map.get('chat-b')?.boundary).toBe('x');
    });
});

describe('loadedCountText', () => {
    it('formats N of M when live total is known', () => {
        expect(loadedCountText(100, 250)).toBe('100 of 250');
        expect(loadedCountText(42, 42)).toBe('42 of 42');
        expect(loadedCountText(0, 0)).toBe('0 of 0');
    });

    it('clamps M >= N when live messages arrive after history fetch', () => {
        expect(loadedCountText(45, 42)).toBe('45 of 45');
    });

    it('returns N alone when live total is unknown or invalid', () => {
        expect(loadedCountText(42, null)).toBe('42');
        expect(loadedCountText(42, undefined)).toBe('42');
        expect(loadedCountText(42, -5)).toBe('42');
    });
});

describe('liveTotalFor and unloadedOlderCount', () => {
    it('tracks unloaded older messages so live messages in a paged chat raise both N and M', () => {
        const facts = pageFacts({ has_older: true, message_count: 200 });
        setPager('paged-live', { ...facts, unloadedCount: unloadedOlderCount(facts, 48) });
        let pager = get(historyPagers).get('paged-live');
        expect(loadedCountText(48, liveTotalFor(48, pager))).toBe('48 of 200');

        // 3 new live messages arrive (e.g. user/agent/peer) while older 152 remain unloaded
        expect(loadedCountText(51, liveTotalFor(51, pager))).toBe('51 of 203');

        // Backfill kept 2 live in-flight messages alongside 48 stored -> 50 loaded out of 202
        expect(loadedCountText(50, liveTotalFor(50, pager))).toBe('50 of 202');

        // Scrolling up loads another page (say 100 more stored, now 148 stored on screen, still hasOlder)
        setPager('paged-live', { unloadedCount: unloadedOlderCount(facts, 148) });
        pager = get(historyPagers).get('paged-live');
        expect(loadedCountText(151, liveTotalFor(151, pager))).toBe('151 of 203');

        // Reaching the top sets has_older=false -> unloadedCount becomes 0
        const topFacts = pageFacts({ has_older: false, message_count: 200 });
        setPager('paged-live', { ...topFacts, unloadedCount: unloadedOlderCount(topFacts, 200) });
        pager = get(historyPagers).get('paged-live');
        expect(pager?.unloadedCount).toBe(0);
        expect(loadedCountText(203, liveTotalFor(203, pager))).toBe('203 of 203');
    });

    it('keeps M equal to N when the full chat was loaded and new live messages arrive', () => {
        const facts = pageFacts({ has_older: false, message_count: 48 });
        setPager('full-live', { ...facts, unloadedCount: unloadedOlderCount(facts, 48) });
        const pager = get(historyPagers).get('full-live');
        expect(loadedCountText(48, liveTotalFor(48, pager))).toBe('48 of 48');
        expect(loadedCountText(51, liveTotalFor(51, pager))).toBe('51 of 51');
    });

    it('drops live total when pager is reset', () => {
        setPager('cleared-live', { hasOlder: true, liveCount: 200, unloadedCount: 152 });
        resetPager('cleared-live');
        expect(liveTotalFor(0, get(historyPagers).get('cleared-live'))).toBeNull();
    });
});

describe('storedMessageCount', () => {
    it('excludes transient command/pending placeholders', () => {
        expect(storedMessageCount([m('a', 1), m('p', 2, { commandId: 'c1' }), m('q', 3, { pending: true }), m('b', 4)])).toBe(2);
    });
});

describe('recordPageReload', () => {
    it('initializes pager with facts and unloadedCount when absent', () => {
        resetPager('reload-new');
        recordPageReload('reload-new', { has_older: true, live_history_boundary: '2026-10-27T17:31:25+00:00', message_count: 180 }, 40);
        expect(get(historyPagers).get('reload-new')).toEqual({
            hasOlder: true,
            boundary: '2026-10-27T17:31:25+00:00',
            liveCount: 180,
            unloadedCount: 140,
            stopped: false,
            loading: false,
        });
    });

    it('preserves existing hasOlder and stopped flags while refreshing liveCount, unloadedCount and boundary', () => {
        setPager('reload-existing', { hasOlder: false, boundary: null, liveCount: 100, unloadedCount: 0, stopped: true, loading: false });
        recordPageReload('reload-existing', { has_older: true, live_history_boundary: '2026-11-01T00:00:00+00:00', message_count: 220 }, 220);
        expect(get(historyPagers).get('reload-existing')).toEqual({
            hasOlder: false,
            boundary: '2026-11-01T00:00:00+00:00',
            liveCount: 220,
            unloadedCount: 0,
            stopped: true,
            loading: false,
        });
    });
});

describe('resetPager', () => {
    it('deletes the target chat pager and leaves other chats intact', () => {
        setPager('reset-target', { hasOlder: true, liveCount: 50 });
        setPager('reset-keep', { hasOlder: false, liveCount: 10 });
        resetPager('reset-target');
        expect(get(historyPagers).has('reset-target')).toBe(false);
        expect(get(historyPagers).get('reset-keep')?.liveCount).toBe(10);
    });
});

describe('a failed page request', () => {
    it('stops the pager while the chat stays open, and notes it for a reload', () => {
        const reloadOnOpen = new Set<string>();
        setPager('reset-chat', { ...open, loading: true });
        stopPagerUntilReopen('reset-chat', reloadOnOpen);
        const pager = get(historyPagers).get('reset-chat');
        expect(pager).toEqual({ ...open, loading: false, stopped: true });
        // No request loop: a scroll at the top asks for nothing.
        expect(shouldLoadOlder({ pager, scrollTop: 0, movedUp: true, userScrolled: true })).toBe(false);
        expect(reloadOnOpen.has('reset-chat')).toBe(true);
    });

    it('is forgotten when the chat is opened again, so the newest page is asked for', () => {
        const loaded = new Set<string>(['reset-chat', 'other-chat']);
        const reloadOnOpen = new Set<string>();
        setPager('reset-chat', open);
        setPager('other-chat', open);
        stopPagerUntilReopen('reset-chat', reloadOnOpen);

        expect(forgetPagerOnReopen('reset-chat', loaded, reloadOnOpen)).toBe(true);
        expect(loaded.has('reset-chat')).toBe(false);
        expect(get(historyPagers).has('reset-chat')).toBe(false);
        expect(reloadOnOpen.has('reset-chat')).toBe(false);
        // Other chats keep their state.
        expect(loaded.has('other-chat')).toBe(true);
        expect(get(historyPagers).get('other-chat')).toEqual(open);
    });

    it('leaves a chat that never failed alone on reopen, and acts only once', () => {
        const loaded = new Set<string>(['fine-chat', 'reset-chat']);
        const reloadOnOpen = new Set<string>();
        setPager('fine-chat', open);
        expect(forgetPagerOnReopen('fine-chat', loaded, reloadOnOpen)).toBe(false);
        expect(loaded.has('fine-chat')).toBe(true);
        expect(get(historyPagers).get('fine-chat')).toEqual(open);

        stopPagerUntilReopen('reset-chat', reloadOnOpen);
        expect(forgetPagerOnReopen('reset-chat', loaded, reloadOnOpen)).toBe(true);
        loaded.add('reset-chat');
        expect(forgetPagerOnReopen('reset-chat', loaded, reloadOnOpen)).toBe(false);
        expect(loaded.has('reset-chat')).toBe(true);
    });

    it('keeps only bubbles not stored yet when the chat starts again', () => {
        const list = [m('a', 1), m('p', 2, { commandId: 'c1' }), m('b', 3), m('q', 4, { pending: true })];
        expect(placeholdersOnly(list).map((x) => x.id)).toEqual(['p', 'q']);
        expect(placeholdersOnly([])).toEqual([]);
    });
});

describe('oldestRecordId', () => {
    it('is the first stored message, skipping placeholders', () => {
        const list = [m('', 1), m('p', 2, { commandId: 'c1' }), m('q', 3, { pending: true }), m('r1', 4), m('r2', 5)];
        expect(oldestRecordId(list)).toBe('r1');
    });

    it('is null for an empty chat', () => {
        expect(oldestRecordId([])).toBeNull();
    });

    it('skips a user bubble still awaiting confirmation, an id the backend never had', () => {
        // an AI chat with no agent behind it never confirms; neither does a failed save
        const list = [m('minted', 1), m('r1', 2)];
        expect(oldestRecordId(list, new Set(['minted']))).toBe('r1');
        expect(oldestRecordId([m('minted', 1)], new Set(['minted']))).toBeNull();
    });

    it('takes a bubble once it is confirmed', () => {
        const list = [m('stored', 1), m('r1', 2)];
        expect(oldestRecordId(list, new Set(['minted']))).toBe('stored');
    });
});

describe('prependOlderPage', () => {
    it('puts the older page in front, in its own order', () => {
        const { merged, added } = prependOlderPage([m('c', 3), m('d', 4)], [m('a', 1), m('b', 2)]);
        expect(merged.map((x) => x.id)).toEqual(['a', 'b', 'c', 'd']);
        expect(added).toBe(2);
    });

    it('never draws a message twice', () => {
        const { merged, added } = prependOlderPage([m('b', 2), m('c', 3)], [m('a', 1), m('b', 2)]);
        expect(merged.map((x) => x.id)).toEqual(['a', 'b', 'c']);
        expect(added).toBe(1);
    });

    it('returns the same list when the page brings nothing new', () => {
        const existing = [m('a', 1)];
        const { merged, added } = prependOlderPage(existing, [m('a', 1)]);
        expect(merged).toBe(existing);
        expect(added).toBe(0);
    });
});

describe('olderThanPage', () => {
    it('keeps what a reload of the newest page does not cover', () => {
        const existing = [m('a', 1), m('b', 2), m('c', 3), m('d', 4)];
        const page = [m('c', 3), m('d', 4), m('e', 5)];
        expect(olderThanPage(existing, page).map((x) => x.id)).toEqual(['a', 'b']);
    });

    it('drops placeholders and anything the page carries', () => {
        const existing = [m('a', 1), m('x', 1, { commandId: 'c' }), m('c', 2)];
        const page = [m('c', 2)];
        expect(olderThanPage(existing, page).map((x) => x.id)).toEqual(['a']);
    });

    it('keeps nothing when the page is the whole history or empty', () => {
        const existing = [m('a', 1), m('b', 2)];
        expect(olderThanPage(existing, [m('a', 1), m('b', 2)])).toEqual([]);
        expect(olderThanPage(existing, [])).toEqual([]);
    });
});

describe('mergeReloadedPage', () => {
    it('keeps scrolled older pages, the reloaded newest page, and pending placeholders', () => {
        const existing = [
            m('a', 1),
            m('b', 2),
            m('ph-1', 3, { commandId: 'cmd-1' }),
            m('ph-img', 4, { pending: true }),
        ];
        const page = [m('b', 2), m('c', 2.5)];
        expect(mergeReloadedPage(existing, page).map((x) => x.id)).toEqual([
            'a',
            'b',
            'c',
            'ph-1',
            'ph-img',
        ]);
    });

    it('drops a placeholder when the reloaded page already carries that id', () => {
        const existing = [
            m('a', 1),
            m('msg-done', 2, { commandId: 'cmd-1' }),
        ];
        const page = [m('a', 1), m('msg-done', 2)];
        expect(mergeReloadedPage(existing, page).map((x) => x.id)).toEqual([
            'a',
            'msg-done',
        ]);
    });
});

describe('shouldLoadOlder', () => {
    const base = { pager: open, scrollTop: 10, movedUp: true, userScrolled: true };

    it('loads when the reader scrolls up to the top and more is left', () => {
        expect(shouldLoadOlder(base)).toBe(true);
    });

    it('does not load on opening the chat, before the reader touched it', () => {
        expect(shouldLoadOlder({ ...base, userScrolled: false })).toBe(false);
    });

    it('does not load on a scroll down, or away from the top', () => {
        expect(shouldLoadOlder({ ...base, movedUp: false })).toBe(false);
        expect(shouldLoadOlder({ ...base, scrollTop: 5000 })).toBe(false);
    });

    it('holds one request per chat, and stops on an error or at the end', () => {
        expect(shouldLoadOlder({ ...base, pager: { ...open, loading: true } })).toBe(false);
        expect(shouldLoadOlder({ ...base, pager: { ...open, stopped: true } })).toBe(false);
        expect(shouldLoadOlder({ ...base, pager: { ...open, hasOlder: false } })).toBe(false);
        expect(shouldLoadOlder({ ...base, pager: undefined })).toBe(false);
    });
});

describe('the anchor', () => {
    it('is the first message still showing below the top edge', () => {
        const rects = [{ top: -300, bottom: -100 }, { top: -100, bottom: 40 }, { top: 40, bottom: 200 }];
        expect(pickAnchorIndex(rects, 0)).toBe(1);
        expect(pickAnchorIndex([], 0)).toBe(-1);
    });

    it('stays where it was after older messages are inserted above it', () => {
        // Anchor 60 px above the top edge; 1200 px of older messages pushed it down.
        const before = -60;
        const after = before + 1200;
        expect(scrollTopKeepingAnchor(15, before, after)).toBe(1215);
    });

    it('needs no correction when the webview already kept it in place', () => {
        expect(scrollTopKeepingAnchor(1215, -60, -60)).toBe(1215);
    });
});

describe('readerIsAtBottom', () => {
    it('is true near the bottom and false when scrolled up', () => {
        expect(readerIsAtBottom({ scrollHeight: 5000, scrollTop: 4400, clientHeight: 500 })).toBe(true);
        expect(readerIsAtBottom({ scrollHeight: 5000, scrollTop: 1000, clientHeight: 500 })).toBe(false);
        expect(readerIsAtBottom(null)).toBe(true);
    });
});

describe('boundaryLineText', () => {
    it('says when the session started and where the rest is', () => {
        expect(boundaryLineText('2026-10-27T17:31:25+00:00', (d) => d.toISOString()))
            .toBe('Session started 2026-10-27T17:31:25.000Z — earlier messages are in the archive');
    });

    it('is nothing for a chat never reset, or an unreadable moment', () => {
        expect(boundaryLineText(null)).toBeNull();
        expect(boundaryLineText('not a date')).toBeNull();
    });
});

describe('startLineText', () => {
    const iso = (d: Date) => d.toISOString();
    const NO_OLDER = 'No older messages on this node';

    it('is nothing while older pages may still come, or before any page landed', () => {
        expect(startLineText(open, true)).toBeNull();
        expect(startLineText({ ...open, loading: true }, true)).toBeNull();
        expect(startLineText(undefined, true)).toBeNull();
    });

    it('says nothing older is kept on this node once the pager reaches the start', () => {
        expect(startLineText({ ...open, hasOlder: false }, true)).toBe(NO_OLDER);
    });

    it('says nothing when a page was refused: older pages may still exist', () => {
        expect(startLineText({ ...open, stopped: true }, true)).toBeNull();
    });

    it('is the boundary line instead in a chat that was reset, so one line shows, not two', () => {
        const reset = { ...open, hasOlder: false, boundary: '2026-10-27T17:31:25+00:00' };
        expect(startLineText(reset, true, iso))
            .toBe('Session started 2026-10-27T17:31:25.000Z — earlier messages are in the archive');
        // An empty live history right after a reset still shows its boundary.
        expect(startLineText(reset, false, iso)).toContain('Session started');
    });

    it('does not send the reader to an archive that holds nothing', () => {
        const reset = { ...open, hasOlder: false, boundary: '2026-10-27T17:31:25+00:00' };
        expect(startLineText(reset, true, iso, 0))
            .toBe('Session started 2026-10-27T17:31:25.000Z — no earlier messages are kept on this node');
        expect(startLineText(reset, true, iso, 3)).toContain('earlier messages are in the archive');
    });

    it('does not say "no older messages" in a chat with archives and no boundary', () => {
        expect(startLineText({ ...open, hasOlder: false }, true, iso, 2)).toBe('Earlier messages are in the archive');
        expect(startLineText({ ...open, hasOlder: false }, true, iso, 0)).toBe(NO_OLDER);
        expect(startLineText(open, true, iso, 2)).toBeNull();
    });

    it('is nothing above an empty chat that was never reset', () => {
        expect(startLineText({ ...open, hasOlder: false }, false)).toBeNull();
    });
});
