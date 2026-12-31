/**
 * Reading closed sessions in the chat window (SCROLLING-UP-A-CHAT-STOPS-AT-THE-SESSION-BOUNDARY-…).
 *
 * A chat's live history begins at its last reset; what was before it lies in session
 * archives on this node. The window lists them (`get_session_archive_info`) and draws one
 * above the live messages, a page at a time (`get_conversation_history` with
 * `session_archive`). What is read here is for viewing only: it stays in the window's own
 * state and never enters `chatHistories`, so nothing sends, counts or votes on it.
 */

import type { Message } from '$lib/types.js';

/** One row of `get_session_archive_info`, oldest first in its answer. */
export interface SessionArchive {
    filename: string;
    archived_at: string;
    reason: string;
    message_count: number;
    first_message: { sender_name: string; content: string } | null;
}

/** A session drawn above the live messages. */
export interface ShownArchive {
    archive: SessionArchive;
    messages: Message[];
    hasOlder: boolean;
}

export interface ArchivePage {
    messages: Message[];
    hasOlder: boolean;
}

/** The session closed before `filename`; the newest one when nothing is shown yet. */
export function archiveBefore(archives: SessionArchive[], filename: string | null): SessionArchive | null {
    // File names begin with the moment of closing, so their order is the order in time.
    const older = filename === null ? archives : archives.filter((a) => a.filename < filename);
    return older.reduce<SessionArchive | null>((last, a) => (!last || a.filename > last.filename ? a : last), null);
}

export function newestFirst(archives: SessionArchive[]): SessionArchive[] {
    return [...archives].sort((a, b) => (a.filename < b.filename ? 1 : a.filename > b.filename ? -1 : 0));
}

export function messagesWord(count: number): string {
    return `${count} message${count === 1 ? '' : 's'}`;
}

/** When the session was closed, in words; its file name when the moment is unreadable. */
export function archiveTitle(archive: SessionArchive, format: (d: Date) => string = (d) => d.toLocaleString()): string {
    const when = new Date(archive.archived_at);
    if (!archive.archived_at || Number.isNaN(when.getTime())) return archive.filename;
    // Records that reached this node after their session was closed get a file of their own.
    return archive.reason === 'before_boundary'
        ? `Late messages of a closed session, received ${format(when)}`
        : `Session closed ${format(when)}`;
}

/** An older page in front of the shown session, each message once. */
export function withOlderPage(shown: ShownArchive, page: ArchivePage): ShownArchive {
    const have = new Set(shown.messages.map((m) => m.id));
    const fresh = page.messages.filter((m) => !have.has(m.id));
    // Nothing new and yet more to come would ask for the same page for ever.
    return { ...shown, messages: [...fresh, ...shown.messages], hasOlder: page.hasOlder && fresh.length > 0 };
}
