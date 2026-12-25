/**
 * The input box holds one chat's draft; every other chat's draft waits in a map.
 *
 * ChatPanel has a single `currentInput` and a `chatDraftInputs` map keyed by chat
 * id. A switch parks the outgoing text in the map and loads the incoming chat's.
 * Anything that writes the draft after an `await` therefore has to say which chat
 * the text is for: writing `currentInput` then puts it into whichever chat is open
 * when the await returns. Dictation did exactly that — recorded in one chat, the
 * words landed in the chat the user had switched to while Whisper was working
 * (DICTATED-TEXT-LANDS-IN-WHICHEVER-CHAT-IS-OPEN-WHEN-THE-BUTTON-IS-PRESSED).
 */

export interface ChatDraftState {
    drafts: Map<string, string>;
    currentInput: string;
}

/**
 * Park the input box's text under the chat being left and load the one being opened.
 *
 * Unchanged behaviour, named so the switch-back can be tested together with a late
 * write: a chat with no parked draft opens empty.
 */
export function switchChatDraft(
    state: ChatDraftState,
    fromChatId: string,
    toChatId: string,
): ChatDraftState {
    const next = new Map(state.drafts).set(fromChatId, state.currentInput);
    const draft = next.get(toChatId);
    return { drafts: next, currentInput: draft !== undefined ? draft : '' };
}

/**
 * Append text to the draft of `targetChatId`, wherever that draft currently lives.
 *
 * `inputOwnerChatId` is the chat whose text the input box holds. When the target is
 * that chat the text goes into the box, as before; otherwise it goes into the parked
 * draft and the box is left alone. Nothing changes for empty text. The map is
 * returned as the same object when it was not touched.
 */
export function appendToChatDraft(
    state: ChatDraftState,
    inputOwnerChatId: string,
    targetChatId: string,
    text: string,
): ChatDraftState {
    if (!text) return state;
    if (targetChatId === inputOwnerChatId) {
        const input = state.currentInput;
        return { drafts: state.drafts, currentInput: input + (input ? ' ' : '') + text };
    }
    const parked = state.drafts.get(targetChatId) ?? '';
    return {
        drafts: new Map(state.drafts).set(targetChatId, parked + (parked ? ' ' : '') + text),
        currentInput: state.currentInput,
    };
}

export interface ParkedComposerAttachments<I = unknown, F = unknown, V = unknown, A = unknown> {
    pendingImage: I | null;
    describeForAgents: boolean;
    pendingFile: F | null;
    voicePreview: V | null;
    pendingAttachments?: A[];
}

export interface ChatComposerAttachmentsState<I = unknown, F = unknown, V = unknown, A = unknown> {
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>;
    pendingImage: I | null;
    describeForAgents: boolean;
    pendingFile: F | null;
    voicePreview: V | null;
    pendingAttachments?: A[];
}

function emptyParkedAttachments<I, F, V, A = unknown>(): ParkedComposerAttachments<I, F, V, A> {
    return {
        pendingImage: null,
        describeForAgents: false,
        pendingFile: null,
        voicePreview: null,
        pendingAttachments: [],
    };
}

/** Whether a parked attachment slot holds anything worth keeping. */
export function hasAnyParkedAttachment<I, F, V, A = unknown>(entry: ParkedComposerAttachments<I, F, V, A>): boolean {
    return (
        entry.pendingImage !== null
        || entry.pendingFile !== null
        || entry.voicePreview !== null
        || entry.describeForAgents
        || (entry.pendingAttachments?.length ?? 0) > 0
    );
}

/**
 * Park the outgoing chat's composer attachments (ordered attachment list, pasted image,
 * picked file, voice preview) and restore the incoming chat's parked ones, removing
 * the restored entry so live state remains the single owner while that chat is active.
 */
export function switchChatAttachments<I, F, V, A = unknown>(
    state: ChatComposerAttachmentsState<I, F, V, A>,
    fromChatId: string,
    toChatId: string,
): ChatComposerAttachmentsState<I, F, V, A> {
    const next = new Map(state.parked);
    const outgoing: ParkedComposerAttachments<I, F, V, A> = {
        pendingImage: state.pendingImage,
        describeForAgents: state.describeForAgents,
        pendingFile: state.pendingFile,
        voicePreview: state.voicePreview,
        ...(state.pendingAttachments && state.pendingAttachments.length > 0
            ? { pendingAttachments: state.pendingAttachments }
            : {}),
    };
    if (hasAnyParkedAttachment(outgoing)) {
        next.set(fromChatId, outgoing);
    } else {
        next.delete(fromChatId);
    }

    const incoming = next.get(toChatId);
    next.delete(toChatId);
    return {
        parked: next,
        pendingImage: incoming?.pendingImage ?? null,
        describeForAgents: incoming?.describeForAgents ?? false,
        pendingFile: incoming?.pendingFile ?? null,
        voicePreview: incoming?.voicePreview ?? null,
        pendingAttachments: incoming?.pendingAttachments ?? [],
    };
}

/**
 * Store a pasted image in a parked chat's slot when an async clipboard read completes
 * after switching away. Clears `pendingFile` and resets `describeForAgents` like `setPendingImage`,
 * while preserving any parked `voicePreview`.
 */
export function parkImageInChat<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
    chatId: string,
    image: I,
): Map<string, ParkedComposerAttachments<I, F, V, A>> {
    const existing = parked.get(chatId) ?? emptyParkedAttachments<I, F, V, A>();
    const next = new Map(parked);
    const { pendingAttachments: _drop, ...rest } = existing;
    next.set(chatId, {
        ...rest,
        pendingImage: image,
        describeForAgents: false,
        pendingFile: null,
    });
    return next;
}

/** Append composer attachments into a parked chat's slot up to `cap`, returning skipped count. */
export function parkAttachmentsInChat<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
    chatId: string,
    incoming: ReadonlyArray<A>,
    cap: number = 10,
): { parked: Map<string, ParkedComposerAttachments<I, F, V, A>>; added: number; truncated: number } {
    const existing = parked.get(chatId) ?? emptyParkedAttachments<I, F, V, A>();
    const prevList = existing.pendingAttachments ?? [];
    const room = Math.max(0, cap - prevList.length);
    const toAdd = incoming.slice(0, room);
    const truncated = Math.max(0, incoming.length - toAdd.length);
    if (toAdd.length === 0) {
        return { parked, added: 0, truncated };
    }
    const next = new Map(parked);
    next.set(chatId, {
        ...existing,
        pendingAttachments: [...prevList, ...toAdd],
    });
    return { parked: next, added: toAdd.length, truncated };
}

/** Remove exact object references from a parked chat's `pendingAttachments` list. */
export function clearParkedAttachments<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
    chatId: string,
    items: ReadonlyArray<A>,
    resetDescribe: boolean = false,
): Map<string, ParkedComposerAttachments<I, F, V, A>> {
    const existing = parked.get(chatId);
    const prev = existing?.pendingAttachments;
    if (!existing || !prev?.length || !items.length) return parked;
    const itemSet = new Set(items);
    const remaining = prev.filter((item) => !itemSet.has(item));
    if (remaining.length === prev.length) return parked;
    const updated: ParkedComposerAttachments<I, F, V, A> = {
        ...existing,
        pendingAttachments: remaining,
        ...(resetDescribe && !remaining.some((it: any) =>
            it?.kind === 'image' || /\.(png|jpe?g|webp|gif|bmp)$/i.test(String(it?.file?.fileName ?? it?.file?.filename ?? ''))
        ) ? { describeForAgents: false } : {}),
    };
    const next = new Map(parked);
    if (hasAnyParkedAttachment(updated)) {
        next.set(chatId, updated);
    } else {
        next.delete(chatId);
    }
    return next;
}

/** Clear `file` from a parked chat's slot only if that exact object is still held there. */
export function clearParkedFile<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
    chatId: string,
    file: F,
): Map<string, ParkedComposerAttachments<I, F, V, A>> {
    const existing = parked.get(chatId);
    if (!existing || existing.pendingFile !== file) return parked;
    const updated: ParkedComposerAttachments<I, F, V, A> = { ...existing, pendingFile: null };
    const next = new Map(parked);
    if (hasAnyParkedAttachment(updated)) {
        next.set(chatId, updated);
    } else {
        next.delete(chatId);
    }
    return next;
}

/** Whether `preview` is currently parked under `chatId`. */
export function hasParkedVoicePreview<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
    chatId: string,
    preview: V,
): boolean {
    return parked.get(chatId)?.voicePreview === preview;
}

/** Clear `preview` from a parked chat's slot only if that exact object is still held there. */
export function clearParkedVoicePreview<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
    chatId: string,
    preview: V,
): Map<string, ParkedComposerAttachments<I, F, V, A>> {
    const existing = parked.get(chatId);
    if (!existing || existing.voicePreview !== preview) return parked;
    const updated: ParkedComposerAttachments<I, F, V, A> = { ...existing, voicePreview: null };
    const next = new Map(parked);
    if (hasAnyParkedAttachment(updated)) {
        next.set(chatId, updated);
    } else {
        next.delete(chatId);
    }
    return next;
}

/** Collect every parked voice preview across all chats (for cleanup on destroy). */
export function collectParkedVoicePreviews<I, F, V, A = unknown>(
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>,
): V[] {
    const previews: V[] = [];
    for (const entry of parked.values()) {
        if (entry.voicePreview !== null) {
            previews.push(entry.voicePreview);
        }
    }
    return previews;
}

/**
 * Restore a voice preview to `chatId` (active composer if `chatId === activeChatId`,
 * otherwise `chatId`'s parked slot) when that chat's voice slot is free.
 * Returns `restored: false` without mutating state when a newer recording already
 * sits in that chat's slot.
 */
export function restoreVoicePreviewToChat<I, F, V, A = unknown>(
    state: {
        activeChatId: string;
        voicePreview: V | null;
        parked: Map<string, ParkedComposerAttachments<I, F, V, A>>;
    },
    chatId: string,
    preview: V,
): {
    voicePreview: V | null;
    parked: Map<string, ParkedComposerAttachments<I, F, V, A>>;
    restored: boolean;
} {
    if (chatId === state.activeChatId) {
        if (state.voicePreview !== null) {
            return { voicePreview: state.voicePreview, parked: state.parked, restored: false };
        }
        return { voicePreview: preview, parked: state.parked, restored: true };
    }
    const existing = state.parked.get(chatId);
    if (existing && existing.voicePreview !== null) {
        return { voicePreview: state.voicePreview, parked: state.parked, restored: false };
    }
    const next = new Map(state.parked);
    next.set(chatId, {
        ...(existing ?? emptyParkedAttachments<I, F, V, A>()),
        voicePreview: preview,
    });
    return { voicePreview: state.voicePreview, parked: next, restored: true };
}
