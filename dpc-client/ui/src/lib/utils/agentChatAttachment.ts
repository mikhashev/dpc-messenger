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
  clearParkedAttachments,
  clearParkedFile,
  clearParkedVoicePreview,
  type ParkedComposerAttachments,
} from './chatDraftInputs';
import {
  MAX_COMPOSER_ATTACHMENTS,
  fileNameOf,
  mimeTypeFromName,
} from './pendingAttachment';

/** What `execute_ai_query` carries as `attachment` / `attachments` (core: keep_agent_chat_attachment). */
export type AgentChatAttachment =
  | { kind: 'file'; file_path: string; describe_for_agents?: boolean }
  | {
      kind: 'voice';
      mime_type: string;
      duration_seconds: number;
      file_path?: string;
      audio_base64?: string;
    }
  | {
      kind: 'image';
      filename: string;
      image_base64?: string;
      file_path?: string;
      mime_type?: string;
      size_bytes?: number;
      cleanup_temp?: boolean;
      describe_for_agents?: boolean;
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
  if (attachment.kind === 'image') {
    return {
      type: 'image',
      filename: attachment.filename,
      size_bytes: Math.max(0, attachment.size_bytes ?? sizeBytes ?? 0),
      ...(attachment.image_base64 ? { thumbnail: attachment.image_base64 } : {}),
      ...(attachment.mime_type ? { mime_type: attachment.mime_type } : {}),
      status: 'sending',
    };
  }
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
export type HeldAgentSend<F, R, A = unknown> = {
  chatId: string;
  text: string;
  /** The optimistic bubble drawn at send, removed on a refusal. */
  bubbleId: string;
  file?: F | null;
  recording?: R | null;
  attachments?: A[] | null;
  describeForAgents?: boolean;
  stagedTempPaths?: string[];
};

export type ComposerState<F, R, I = unknown, A = unknown> = {
  activeChatId: string;
  currentInput: string;
  drafts: Map<string, string>;
  pendingFile: F | null;
  pendingImage: I | null;
  voicePreview: R | null;
  pendingAttachments?: A[];
  describeForAgents?: boolean;
  parked?: Map<string, ParkedComposerAttachments<I, F, R, A>>;
};

type ResolvedComposerState<F, R, I = unknown, A = unknown> = ComposerState<F, R, I, A> & {
  parked: Map<string, ParkedComposerAttachments<I, F, R, A>>;
  pendingAttachments: A[];
};

function joinDraft(held: string, now: string): string {
  if (!held) return now;
  if (!now.trim()) return held;
  return `${held}\n${now}`;
}

export function composerAfterRefusal<F, R, I = unknown, A = unknown>(
  c: ComposerState<F, R, I, A>, held: HeldAgentSend<F, R, A>,
): ResolvedComposerState<F, R, I, A> & { attachmentRestored: boolean } {
  const drafts = new Map(c.drafts);
  const parked = new Map(c.parked ?? []);
  const liveAttachments = c.pendingAttachments ?? [];
  if (held.chatId !== c.activeChatId) {
    drafts.set(held.chatId, joinDraft(held.text, drafts.get(held.chatId) ?? ''));
    const slot = parked.get(held.chatId);
    const slotPendingFile = slot?.pendingFile ?? null;
    const slotPendingImage = slot?.pendingImage ?? null;
    const slotVoicePreview = slot?.voicePreview ?? null;
    const slotDescribeForAgents = slot?.describeForAgents ?? false;
    const slotAttachments = slot?.pendingAttachments ?? [];
    let attachmentRestored = false;
    if (held.attachments && held.attachments.length > 0) {
      const room = Math.max(0, MAX_COMPOSER_ATTACHMENTS - slotAttachments.length);
      if (held.attachments.length <= room) {
        parked.set(held.chatId, {
          pendingImage: slotPendingImage,
          describeForAgents: Boolean(slotDescribeForAgents || held.describeForAgents),
          pendingFile: slotPendingFile,
          voicePreview: slotVoicePreview,
          pendingAttachments: [...slotAttachments, ...held.attachments],
        });
        attachmentRestored = true;
      }
    } else if (held.file && slotPendingFile === null && slotPendingImage === null) {
      parked.set(held.chatId, {
        pendingImage: slotPendingImage,
        describeForAgents: slotDescribeForAgents,
        pendingFile: held.file,
        voicePreview: slotVoicePreview,
        ...(slotAttachments.length > 0 ? { pendingAttachments: slotAttachments } : {}),
      });
      attachmentRestored = true;
    } else if (held.recording && slotVoicePreview === null) {
      parked.set(held.chatId, {
        pendingImage: slotPendingImage,
        describeForAgents: slotDescribeForAgents,
        pendingFile: slotPendingFile,
        voicePreview: held.recording,
        ...(slotAttachments.length > 0 ? { pendingAttachments: slotAttachments } : {}),
      });
      attachmentRestored = true;
    }
    return { ...c, pendingAttachments: liveAttachments, drafts, parked, attachmentRestored };
  }
  const currentInput = joinDraft(held.text, c.currentInput);
  drafts.set(held.chatId, currentInput);
  let { pendingFile, voicePreview, describeForAgents } = c;
  let pendingAttachments = liveAttachments;
  let attachmentRestored = false;
  if (held.attachments && held.attachments.length > 0) {
    const room = Math.max(0, MAX_COMPOSER_ATTACHMENTS - pendingAttachments.length);
    if (held.attachments.length <= room) {
      pendingAttachments = [...pendingAttachments, ...held.attachments];
      if (held.describeForAgents) describeForAgents = true;
      attachmentRestored = true;
    }
  } else if (held.file && pendingFile === null && c.pendingImage === null) {
    pendingFile = held.file;
    attachmentRestored = true;
  } else if (held.recording && voicePreview === null) {
    voicePreview = held.recording;
    attachmentRestored = true;
  }
  return {
    ...c,
    currentInput,
    drafts,
    parked,
    pendingFile,
    voicePreview,
    pendingAttachments,
    ...(describeForAgents !== undefined ? { describeForAgents } : {}),
    attachmentRestored,
  };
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
 * Wait indefinitely while an agent attachment batch runs VL before `user_message_confirmed`,
 * matching group VL sends (Mike's decision (a)); socket closure aborts the held send instead.
 */
export function confirmTimeoutForAgentSend(
  describeForAgents: boolean,
  hasDescribableImage: boolean,
): number {
  return describeForAgents && hasDescribableImage ? Infinity : AGENT_SEND_CONFIRM_TIMEOUT_MS;
}

/**
 * One timer per held send, by command id: `arm` starts it, `settle` stops it
 * (a confirmation or an answer came), `clear` stops all (the panel is going).
 * A timer that fires is forgotten before `onExpire` runs. Non-finite waits
 * (`Infinity`, when VL is running) arm no wall-clock timer and settle on socket close.
 */
export class HeldSendTimers {
  private timers = new Map<string, ReturnType<typeof setTimeout>>();

  constructor(private readonly ms: number = AGENT_SEND_CONFIRM_TIMEOUT_MS) {}

  arm(id: string, onExpire: (id: string) => void, timeoutMs: number = this.ms): void {
    this.settle(id);
    if (!Number.isFinite(timeoutMs)) return;
    this.timers.set(id, setTimeout(() => {
      this.timers.delete(id);
      onExpire(id);
    }, timeoutMs));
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
function chatPendingAttachmentsOf<F, R, I, A>(c: ComposerState<F, R, I, A>, chatId: string): ReadonlyArray<A> {
  return chatId === c.activeChatId ? (c.pendingAttachments ?? []) : (c.parked?.get(chatId)?.pendingAttachments ?? []);
}

export type UnconfirmedRestore<F, R, A = unknown> = {
  held: HeldAgentSend<F, R, A>;
  /** The chat's text before and right after the words were given back. */
  textBefore: string;
  textAfter: string;
  /** The attachment put back in the composer (live or parked), or null when it could not be. */
  file: F | null;
  recording: R | null;
  attachments?: A[] | null;
};

/** The composer after a held send timed out: as after a refusal, plus what was given back. */
export function composerAfterTimeout<F, R, I = unknown, A = unknown>(
  c: ComposerState<F, R, I, A>, held: HeldAgentSend<F, R, A>,
): { next: ResolvedComposerState<F, R, I, A> & { attachmentRestored: boolean }; restore: UnconfirmedRestore<F, R, A> } {
  const next = composerAfterRefusal(c, held);
  const beforeSet = new Set(chatPendingAttachmentsOf(c, held.chatId));
  const afterList = chatPendingAttachmentsOf(next, held.chatId);
  const restoredAttachments = next.attachmentRestored && held.attachments?.length
    ? held.attachments.filter((item) => !beforeSet.has(item) && afterList.includes(item))
    : null;
  const restore: UnconfirmedRestore<F, R, A> = {
    held,
    textBefore: chatTextOf(c, held.chatId),
    textAfter: chatTextOf(next, held.chatId),
    file: next.attachmentRestored && held.file && chatPendingFileOf(next, held.chatId) === held.file ? held.file : null,
    recording: next.attachmentRestored && held.recording && chatVoicePreviewOf(next, held.chatId) === held.recording ? held.recording : null,
    ...(restoredAttachments && restoredAttachments.length > 0 ? { attachments: restoredAttachments } : {}),
  };
  return { next, restore };
}

export function composerAfterLateConfirmation<F, R, I = unknown, A = unknown>(
  c: ComposerState<F, R, I, A>, r: UnconfirmedRestore<F, R, A>,
): ResolvedComposerState<F, R, I, A> & { draftCleared: boolean } {
  const chatId = r.held.chatId;
  const open = chatId === c.activeChatId;
  const textUntouched = chatTextOf(c, chatId) === r.textAfter;
  const fileUntouched = r.file === null || chatPendingFileOf(c, chatId) === r.file;
  const recordingUntouched = r.recording === null || chatVoicePreviewOf(c, chatId) === r.recording;
  const liveOrParkedAtts = chatPendingAttachmentsOf(c, chatId);
  const attachmentsUntouched = !r.attachments?.length || r.attachments.every((item) => liveOrParkedAtts.includes(item));
  const parked = new Map(c.parked ?? []);
  if (!textUntouched || !fileUntouched || !recordingUntouched || !attachmentsUntouched) {
    return { ...c, pendingAttachments: c.pendingAttachments ?? [], parked, draftCleared: false };
  }
  const drafts = new Map(c.drafts);
  drafts.set(chatId, r.textBefore);
  if (!open) {
    let nextParked = parked;
    if (r.file !== null) nextParked = clearParkedFile(nextParked, chatId, r.file);
    if (r.recording !== null) nextParked = clearParkedVoicePreview(nextParked, chatId, r.recording);
    if (r.attachments?.length) nextParked = clearParkedAttachments(nextParked, chatId, r.attachments);
    return { ...c, pendingAttachments: c.pendingAttachments ?? [], drafts, parked: nextParked, draftCleared: true };
  }
  let nextPendingAttachments = c.pendingAttachments ?? [];
  if (r.attachments?.length) {
    const removeSet = new Set(r.attachments);
    nextPendingAttachments = nextPendingAttachments.filter((item) => !removeSet.has(item));
  }
  return {
    ...c, drafts, parked, currentInput: r.textBefore,
    pendingFile: r.file !== null ? null : c.pendingFile,
    voicePreview: r.recording !== null ? null : c.voicePreview,
    pendingAttachments: nextPendingAttachments,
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
