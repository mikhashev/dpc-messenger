// A recording or a file sent into a 1:1 agent chat (ADR-051 Phase 0,
// IN-AN-AGENT-CHAT-THE-MICROPHONE-ONLY-DICTATES-SO-A-HUMMED-MELODY-NEVER-REACHES-THE-AGENT-AS-AUDIO).
// The microphone used to dictate only and the paperclip was disabled there, so a
// hummed melody never reached the agent as audio. Now, after recording, the
// person picks Dictate (the words go to the input box, as before) or Send as
// audio, and the paperclip attaches a file. Both travel as `execute_ai_query`'s
// `attachment`; core keeps the file in the chat's files/ folder and the agent
// reads where it is kept. A group is not one of these chats: a group whose only
// node is this one, with agents, sends a recording as its own audio file through
// `send_group_file` instead (groupRecording.ts, ADR-032 Part B amended by Mike
// 2026-11-26), and without agents it still dictates.

import type { MessageAttachment } from '$lib/types.js';
import {
  clearParkedFile,
  clearParkedVoicePreview,
  type ParkedComposerAttachments,
} from './chatDraftInputs';
import { fileNameOf, mimeTypeFromName } from './pendingAttachment';

/** What `execute_ai_query` carries as `attachment` (core: keep_agent_chat_attachment). */
export type AgentChatAttachment =
  | { kind: 'file'; file_path: string }
  | {
      kind: 'voice';
      mime_type: string;
      duration_seconds: number;
      file_path?: string;
      audio_base64?: string;
    };

/**
 * Whether this chat takes a recording as audio and a file from the paperclip
 * for its agent: a 1:1 agent chat (`isAgentChat`, the panel's mirror of core's
 * is_agent_conversation), never a group or a Telegram chat.
 */
export function takesAgentAttachments(chatId: string, isAgentChat: boolean): boolean {
  if (!chatId || !isAgentChat) return false;
  return !chatId.startsWith('group-') && !chatId.startsWith('telegram-');
}

export type FileButtonState = {
  chatId: string;
  isAgentChat: boolean;
  connected: boolean;
  isLoading: boolean;
  isPeerConnected: boolean;
  isTelegramChat: boolean;
  /** An agent asleep: its chat takes no message, so no attachment either. */
  isSleeping?: boolean;
};

function isAiChatWithoutAgent(chatId: string): boolean {
  return chatId === 'local_ai' || chatId.startsWith('ai_') || chatId.startsWith('agent_') || chatId === 'default';
}

/** Whether the paperclip can be pressed in this chat. */
export function fileButtonEnabled(s: FileButtonState): boolean {
  if (!s.connected || s.isLoading) return false;
  if (takesAgentAttachments(s.chatId, s.isAgentChat)) return !s.isSleeping;
  if (isAiChatWithoutAgent(s.chatId)) return false;
  return s.isPeerConnected || s.isTelegramChat;
}

/** The paperclip's tooltip in this chat. */
export function fileButtonTitle(s: FileButtonState): string {
  if (takesAgentAttachments(s.chatId, s.isAgentChat)) return 'Attach a file for the agent';
  if (s.isPeerConnected || s.isTelegramChat || s.chatId.startsWith('agent_') || s.chatId === 'default') return 'Send file';
  return 'Peer disconnected';
}

/** The attachment for a file picked with the paperclip. */
export function pickedFileAttachment(filePath: string): AgentChatAttachment {
  return { kind: 'file', file_path: filePath };
}

/**
 * The attachment for a recording sent as audio. The desktop recorder leaves a
 * WAV in ~/.dpc/temp and names it (`filePath`), and core moves it from there;
 * the browser recorder has only the bytes, sent as base64.
 */
export function recordingAttachment(
  mimeType: string, durationSeconds: number, source: { filePath?: string; audioBase64?: string },
): AgentChatAttachment {
  const base = {
    kind: 'voice' as const,
    mime_type: mimeType || 'audio/webm',
    duration_seconds: Number.isFinite(durationSeconds) && durationSeconds > 0 ? durationSeconds : 0,
  };
  return source.filePath ? { ...base, file_path: source.filePath } : { ...base, audio_base64: source.audioBase64 ?? '' };
}

/**
 * What the bubble shows until core confirms the record: the name, type and size,
 * no path. The player needs the kept copy under ~/.dpc (the asset scope), and the
 * confirmation brings it.
 */
export function bubbleAttachmentFor(
  attachment: AgentChatAttachment, sizeBytes: number,
): MessageAttachment {
  if (attachment.kind === 'file') {
    const filename = fileNameOf(attachment.file_path);
    return {
      type: 'file', filename, size_bytes: Math.max(0, sizeBytes || 0),
      mime_type: mimeTypeFromName(filename) || undefined, status: 'sending',
    };
  }
  return {
    type: 'file', filename: 'Recording', size_bytes: Math.max(0, sizeBytes || 0),
    mime_type: attachment.mime_type.split(';')[0], status: 'sending',
    ...(attachment.duration_seconds > 0 ? { duration_seconds: attachment.duration_seconds } : {}),
  };
}

/** The kept attachments a confirmation brings, or null when it brings none. */
export function confirmedAttachments(confirmed: unknown): MessageAttachment[] | null {
  const list = (confirmed as { attachments?: unknown } | null | undefined)?.attachments;
  return Array.isArray(list) && list.length > 0 ? (list as MessageAttachment[]) : null;
}

/**
 * A message with an attachment sent into an agent chat, held until core answers:
 * core may refuse it (too long, too large, the wrong format, a missing file), and
 * a refusal must not lose what the person typed and attached. Cleared on
 * `user_message_confirmed` for its command, restored on an ERROR before that.
 */
export type HeldAgentSend<F, R> = {
  chatId: string;
  text: string;
  /** The optimistic bubble drawn at send, removed on a refusal. */
  bubbleId: string;
  file?: F | null;
  recording?: R | null;
};

export type ComposerState<F, R, I = unknown> = {
  activeChatId: string;
  currentInput: string;
  drafts: Map<string, string>;
  pendingFile: F | null;
  pendingImage: I | null;
  voicePreview: R | null;
  parked?: Map<string, ParkedComposerAttachments<I, F, R>>;
};

type ResolvedComposerState<F, R, I = unknown> = ComposerState<F, R, I> & {
  parked: Map<string, ParkedComposerAttachments<I, F, R>>;
};

function joinDraft(held: string, now: string): string {
  if (!held) return now;
  if (!now.trim()) return held;
  return `${held}\n${now}`;
}

/**
 * The composer after core refused a held send. The words go back first in the
 * chat they were typed in (before anything typed since); the file or recording
 * goes back when its attachment place is free — into the live composer when
 * that chat is open, or into its parked slot when the person has switched to
 * another chat.
 */
export function composerAfterRefusal<F, R, I = unknown>(
  c: ComposerState<F, R, I>, held: HeldAgentSend<F, R>,
): ResolvedComposerState<F, R, I> & { attachmentRestored: boolean } {
  const drafts = new Map(c.drafts);
  const parked = new Map(c.parked ?? []);
  if (held.chatId !== c.activeChatId) {
    drafts.set(held.chatId, joinDraft(held.text, drafts.get(held.chatId) ?? ''));
    const slot = parked.get(held.chatId);
    const slotPendingFile = slot?.pendingFile ?? null;
    const slotPendingImage = slot?.pendingImage ?? null;
    const slotVoicePreview = slot?.voicePreview ?? null;
    const slotDescribeForAgents = slot?.describeForAgents ?? false;
    let attachmentRestored = false;
    if (held.file && slotPendingFile === null && slotPendingImage === null) {
      parked.set(held.chatId, {
        pendingImage: slotPendingImage,
        describeForAgents: slotDescribeForAgents,
        pendingFile: held.file,
        voicePreview: slotVoicePreview,
      });
      attachmentRestored = true;
    } else if (held.recording && slotVoicePreview === null) {
      parked.set(held.chatId, {
        pendingImage: slotPendingImage,
        describeForAgents: slotDescribeForAgents,
        pendingFile: slotPendingFile,
        voicePreview: held.recording,
      });
      attachmentRestored = true;
    }
    return { ...c, drafts, parked, attachmentRestored };
  }
  const currentInput = joinDraft(held.text, c.currentInput);
  drafts.set(held.chatId, currentInput);
  let { pendingFile, voicePreview } = c;
  let attachmentRestored = false;
  if (held.file && pendingFile === null && c.pendingImage === null) {
    pendingFile = held.file;
    attachmentRestored = true;
  } else if (held.recording && voicePreview === null) {
    voicePreview = held.recording;
    attachmentRestored = true;
  }
  return { ...c, currentInput, drafts, parked, pendingFile, voicePreview, attachmentRestored };
}

/**
 * The toast after a refusal: why, and where the message went. `otherChat` is the
 * name of the chat it went back to when the person is looking at another one
 * (Zcode's review of 6f0ec22f): "the composer" would point at the open chat.
 */
export function refusalNoticeFor(
  reason: string, attachmentRestored: boolean, hadAttachment: boolean, otherChat?: string,
): string {
  const why = reason || 'core refused it';
  const composer = otherChat ? `the composer of "${otherChat}"` : 'the composer';
  const draft = otherChat ? `the draft of "${otherChat}"` : 'the draft';
  if (attachmentRestored) return `Not sent: ${why}. Your words and the attachment are back in ${composer}.`;
  if (hadAttachment) return `Not sent: ${why}. Your words are back in ${draft}; attach the file again.`;
  return `Not sent: ${why}. Your words are back in ${draft}.`;
}

// Zcode's review of 3f2c6600: core may accept `execute_ai_query` and then die,
// and then neither `user_message_confirmed` nor an ERROR comes back; the held
// send waited for ever and its bubble stayed "sending". Past this long the send
// is given back as a refusal would be. Core confirms once the person's record is
// written, before the agent runs, but what comes first is not always quick: the
// first prompt to an agent starts its manager (a knowledge index rebuild is
// logged as "~2 min expected" under --skip-knowledge-index), a recording is
// measured with ffprobe (up to 15 s, FFPROBE_TIMEOUT_S), and a picked file is
// copied into the chat's files/ (the firewall cap goes up to 1000 MB). 30 s would
// give back sends core is still recording; three minutes covers all of these.
export const AGENT_SEND_CONFIRM_TIMEOUT_MS = 180_000;

/**
 * One timer per held send, by command id: `arm` starts it, `settle` stops it
 * (a confirmation or an answer came), `clear` stops all (the panel is going).
 * A timer that fires is forgotten before `onExpire` runs.
 */
export class HeldSendTimers {
  private timers = new Map<string, ReturnType<typeof setTimeout>>();

  constructor(private readonly ms: number = AGENT_SEND_CONFIRM_TIMEOUT_MS) {}

  arm(id: string, onExpire: (id: string) => void): void {
    this.settle(id);
    this.timers.set(id, setTimeout(() => {
      this.timers.delete(id);
      onExpire(id);
    }, this.ms));
  }

  settle(id: string): void {
    const t = this.timers.get(id);
    if (t === undefined) return;
    clearTimeout(t);
    this.timers.delete(id);
  }

  clear(): void {
    for (const t of this.timers.values()) clearTimeout(t);
    this.timers.clear();
  }

  get size(): number {
    return this.timers.size;
  }
}

function chatTextOf<F, R, I>(c: ComposerState<F, R, I>, chatId: string): string {
  return chatId === c.activeChatId ? c.currentInput : (c.drafts.get(chatId) ?? '');
}

function chatPendingFileOf<F, R, I>(c: ComposerState<F, R, I>, chatId: string): F | null {
  return chatId === c.activeChatId ? c.pendingFile : (c.parked?.get(chatId)?.pendingFile ?? null);
}

function chatVoicePreviewOf<F, R, I>(c: ComposerState<F, R, I>, chatId: string): R | null {
  return chatId === c.activeChatId ? c.voicePreview : (c.parked?.get(chatId)?.voicePreview ?? null);
}

/**
 * What a timed-out send gave back, kept so a late confirmation can take it
 * back again while the person has not touched it.
 */
export type UnconfirmedRestore<F, R> = {
  held: HeldAgentSend<F, R>;
  /** The chat's text before and right after the words were given back. */
  textBefore: string;
  textAfter: string;
  /** The attachment put back in the composer (live or parked), or null when it could not be. */
  file: F | null;
  recording: R | null;
};

/** The composer after a held send timed out: as after a refusal, plus what was given back. */
export function composerAfterTimeout<F, R, I = unknown>(
  c: ComposerState<F, R, I>, held: HeldAgentSend<F, R>,
): { next: ResolvedComposerState<F, R, I> & { attachmentRestored: boolean }; restore: UnconfirmedRestore<F, R> } {
  const next = composerAfterRefusal(c, held);
  const restore: UnconfirmedRestore<F, R> = {
    held,
    textBefore: chatTextOf(c, held.chatId),
    textAfter: chatTextOf(next, held.chatId),
    file: next.attachmentRestored && held.file && chatPendingFileOf(next, held.chatId) === held.file ? held.file : null,
    recording: next.attachmentRestored && held.recording && chatVoicePreviewOf(next, held.chatId) === held.recording ? held.recording : null,
  };
  return { next, restore };
}

/**
 * The composer when core confirms a send after it had timed out: the record
 * exists, so what was given back would send it twice. While the person has not
 * touched it (the chat's text is what the give-back left, and the attachment
 * given back is still in the live composer or that chat's parked slot) it is
 * taken back out; once they have edited it, it stays theirs and the chat shows
 * the recorded message.
 */
export function composerAfterLateConfirmation<F, R, I = unknown>(
  c: ComposerState<F, R, I>, r: UnconfirmedRestore<F, R>,
): ResolvedComposerState<F, R, I> & { draftCleared: boolean } {
  const chatId = r.held.chatId;
  const open = chatId === c.activeChatId;
  const textUntouched = chatTextOf(c, chatId) === r.textAfter;
  const fileUntouched = r.file === null || chatPendingFileOf(c, chatId) === r.file;
  const recordingUntouched = r.recording === null || chatVoicePreviewOf(c, chatId) === r.recording;
  const parked = new Map(c.parked ?? []);
  if (!textUntouched || !fileUntouched || !recordingUntouched) {
    return { ...c, parked, draftCleared: false };
  }
  const drafts = new Map(c.drafts);
  drafts.set(chatId, r.textBefore);
  if (!open) {
    let nextParked = parked;
    if (r.file !== null) nextParked = clearParkedFile(nextParked, chatId, r.file);
    if (r.recording !== null) nextParked = clearParkedVoicePreview(nextParked, chatId, r.recording);
    return { ...c, drafts, parked: nextParked, draftCleared: true };
  }
  return {
    ...c, drafts, parked, currentInput: r.textBefore,
    pendingFile: r.file !== null ? null : c.pendingFile,
    voicePreview: r.recording !== null ? null : c.voicePreview,
    draftCleared: true,
  };
}

/** The toast when core did not confirm a held send in time. */
export function unconfirmedNoticeFor(
  timeoutMs: number, attachmentRestored: boolean, hadAttachment: boolean, otherChat?: string,
): string {
  const where = otherChat ? ` in "${otherChat}"` : '';
  const lead = `Core did not confirm the message within ${Math.round(timeoutMs / 1000)} s; your draft is back${where}`;
  if (attachmentRestored) return `${lead}, with the attachment.`;
  if (hadAttachment) return `${lead}; attach the file again.`;
  return `${lead}.`;
}

/** The toast when core confirms a send after it had timed out. */
export function lateConfirmationNoticeFor(draftCleared: boolean): string {
  return draftCleared
    ? 'Core recorded the message after all; the draft it gave back is cleared.'
    : 'Core recorded the message after all; it is in the chat, and your edited draft stays.';
}
