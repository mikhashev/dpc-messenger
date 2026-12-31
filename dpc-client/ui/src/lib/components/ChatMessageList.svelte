<!-- ChatMessageList.svelte - Extracted chat window component -->
<!-- Displays message history with auto-scroll, attachments, and markdown support -->

<script lang="ts">
  import MarkdownMessage from './MarkdownMessage.svelte';
  import ImageMessage from './ImageMessage.svelte';
  import VoicePlayer from './VoicePlayer.svelte';
  import ThinkingBlock from './ThinkingBlock.svelte';
  import { showsThinkingBlock } from '$lib/utils/thinkingVisibility';
  import AgentProgressCollapsible from './AgentProgressCollapsible.svelte';
  import { agentLiveTools, agentLiveAgentIds, agentStopNotes, blockedNodeIds, attachmentRequests, activeFileTransfers, nodeStatus, sendAttachmentsAgain, sendCommand, rejectedRecords, rejectedRecordsMeta } from '$lib/coreService';
  import {
    isMissingHere, showsRequestButton, requestKey, requestStatusText, requestFromAnswer,
  } from '$lib/utils/attachmentRequest';
  import { sentStatusText, showsSendAgain, undeliveredMembers, undeliveredTo } from '$lib/utils/sentFileStatus';
  import { foldBlockedRuns, isBlockedAuthor, blockedRunLabel } from '$lib/utils/blockedRuns';
  import { dedupeMessagesById, formatDedupeDrop } from '$lib/utils/messageMapper';
  import { verdictNote } from '$lib/utils/messageVerdict';
  import { rejectedReasonText, rejectedRecordTime, rejectedRowSlots, rejectedTextNote } from '$lib/utils/rejectedRows';
  import type { Message, Mention, RejectedRecord } from '$lib/types.js';
  import { revealItemInDir } from '@tauri-apps/plugin-opener';
  import { revealInFolder } from '$lib/utils/revealInFolder';
  import {
    playsInline, previewsImageInline, knownDurationSeconds, isAttachmentPlaceholderText,
  } from '$lib/utils/pendingAttachment';
  import { stripPerImageVlBlocks } from '$lib/utils/liveBundleMerge';
  import { imageVlBadge, isForeignMessage, isImageLikeAttachment, showsVisionResult } from '$lib/utils/imageVlStatus';
  import {
    audioMetaParts, attachmentCaption, musicTrackIdOf, showsOpenInPlayer, renderableAttachments,
  } from '$lib/utils/musicAttachment';
  import { openTrackInPlayer } from '$lib/services/music';
  import { tick } from 'svelte';
  import {
    historyPagers, shouldLoadOlder, pickAnchorIndex, scrollTopKeepingAnchor,
    readerIsAtBottom, startLineText, TOP_THRESHOLD_PX,
  } from '$lib/utils/historyPaging';
  import SessionArchiveDialog from './SessionArchiveDialog.svelte';
  import {
    archiveBefore, archiveTitle, messagesWord, withOlderPage,
    type ArchivePage, type SessionArchive, type ShownArchive,
  } from '$lib/utils/sessionArchives';

  // "Show in folder" failures, by the path that failed (file gone, no file manager).
  let revealErrors = $state<Record<string, string>>({});

  async function showInFolder(path: string) {
    const failure = await revealInFolder(path, revealItemInDir);
    const { [path]: _cleared, ...rest } = revealErrors;
    revealErrors = failure ? { ...rest, [path]: failure } : rest;
  }

  // "Request file": an attachment whose file is not on this node (core marks it
  // `available: false`) asks the peers online for it. A file that is here never
  // shows the button or the label (Mike's call, 2026-11-19).
  function requestOf(messageId: string | undefined, attachment: { filename?: string }) {
    if (!messageId) return undefined;
    return $attachmentRequests.get(requestKey(conversationId, messageId, attachment.filename ?? ''));
  }

  function requestPercent(messageId: string | undefined, attachment: { filename?: string }): number | undefined {
    const transferId = requestOf(messageId, attachment)?.transferId;
    const progress = transferId ? ($activeFileTransfers.get(transferId) as any)?.progress : undefined;
    return typeof progress === 'number' ? progress : undefined;
  }

  async function requestFile(messageId: string | undefined, attachment: { filename?: string }) {
    if (!messageId) return;
    const key = requestKey(conversationId, messageId, attachment.filename ?? '');
    const setState = (state: any) => attachmentRequests.update(map => new Map(map).set(key, state));
    setState({ state: 'requesting' });
    let answer: any;
    try {
      const sent = sendCommand('request_attachment', {
        conversation_id: conversationId, message_id: messageId, filename: attachment.filename,
      });
      answer = typeof sent === 'boolean' ? { status: 'error', message: 'Not connected to the backend' } : await sent;
    } catch (e) {
      answer = { status: 'error', message: e instanceof Error ? e.message : String(e) };
    }
    const next = requestFromAnswer(answer);
    // An event may already have moved the request on (receiving): keep that.
    const now = $attachmentRequests.get(key);
    if (next.state !== 'requesting' || !now || now.state === 'requesting') setState({ ...now, ...next });
  }

  // Files of a message this node sent: what became of each, and "Send again".
  let connectedPeers = $derived(new Set($nodeStatus?.p2p_peers ?? []));
  let sendAgainErrors = $state<Record<string, string>>({});

  function sentPercent(attachment: { transfer_id?: string }): number | undefined {
    const row = attachment.transfer_id ? $activeFileTransfers.get(attachment.transfer_id) : undefined;
    return row?.direction === 'upload' ? row.progress : undefined;
  }

  /** The files of the message "Send again" could offer now. */
  function againIndexes(msg: Message): number[] {
    return (msg.attachments ?? []).flatMap((a, i) =>
      a && showsSendAgain(a, conversationId) && undeliveredTo(a, conversationId).some((id) => connectedPeers.has(id)) ? [i] : []);
  }

  async function sendAgain(messageId: string, indexes: number[]) {
    let error = '';
    try {
      const answer = await sendAttachmentsAgain(conversationId, messageId, indexes);
      if (answer?.status !== 'sending') error = answer?.message || 'Could not send again';
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    }
    const next = { ...sendAgainErrors };
    for (const index of indexes) {
      if (error) next[`${messageId}:${index}`] = error;
      else delete next[`${messageId}:${index}`];
    }
    sendAgainErrors = next;
  }

  // Whose agent ran these calls. A tool call carries its input, its full
  // output and the round's reasoning — the owner's data (ADR-042). Records
  // that arrived before the calls stopped travelling are still on disk here;
  // this is what keeps them folded away rather than one click from a reader.
  function ownsToolCalls(msg: any): boolean {
    const owner = msg?.agentOwner;
    if (!owner) return true;            // our own local record, or one predating the field
    return !selfNodeId || owner === selfNodeId;
  }

  // Props (Svelte 5 runes mode)
  let {
    messages,
    conversationId,
    enableMarkdown = $bindable(true),
    chatWindowElement = $bindable(),
    showTranscription = true,  // v0.13.2+: Control transcription display
    agentProgressMessage = null,  // v0.15.0+: Agent progress message
    agentProgressTool = null,  // v0.15.0+: Current tool being executed
    agentProgressRound = 0,  // v0.15.0+: Current round number
    agentProgressName = "",  // S185: Agent display name for live progress
    agentProgressAgentId = "",
    agentProgressSpeed = null,  // S190: Agent ID for Stop button routing
    agentStreamingText = "",  // v0.16.0+: Streaming text from agent
    peerDisplayNames = new Map<string, string>(),  // v0.19.1+: Map of node_id -> display name
    selfNodeId = "",  // v0.19.1+: Current user's node ID
    selfName = "",  // v0.19.1+: Current user's display name
    // Loads the page before the oldest message (ChatHistorySyncPanel.loadOlderPage).
    onLoadOlder = undefined,
    // One page of a closed session (ChatHistorySyncPanel.loadArchivePage).
    onLoadArchivePage = undefined,
  }: {
    messages: Message[];
    conversationId: string;
    enableMarkdown?: boolean;
    chatWindowElement?: HTMLElement;
    showTranscription?: boolean;
    agentProgressMessage?: string | null;
    agentProgressTool?: string | null;
    agentProgressRound?: number;
    agentProgressName?: string;
    agentProgressAgentId?: string;
    agentProgressSpeed?: Record<string, unknown> | null;
    agentStreamingText?: string;
    peerDisplayNames?: Map<string, string>;
    selfNodeId?: string;
    selfName?: string;
    onLoadOlder?: (chatId: string, beforeInsert: () => void) => Promise<number>;
    onLoadArchivePage?: (chatId: string, filename: string, beforeMessageId?: string) => Promise<ArchivePage>;
  } = $props();

  // Last wall before the keyed {#each} below: the seven batch guards upstream
  // (HistorySyncPanel, ChatHistorySyncPanel, +page.svelte, AgentPanel) catch a
  // repeated id in a history batch, but a single append can also repeat one —
  // Telegram ids keyed on Date.now(), an agent tick, a bubble re-keyed to a
  // resp.message_id. Whatever reaches `messages`, this
  // is the list actually rendered, so every index/order-dependent read below
  // uses it too, not the raw prop.
  let deduped = $derived(dedupeMessagesById(messages));
  let displayMessages = $derived(deduped.kept);

  // A blocked node's group messages stay in the history; here a run of them folds into
  // one row. `runAt` maps a message's position in `displayMessages` to its run: the
  // run's key (the id of its first message), its length, and whether this is the first.
  let blockedSet = $derived(new Set($blockedNodeIds));
  let expandedRuns = $state<Record<string, boolean>>({});
  function blockedRunsOf(messages: Message[]) {
    const at = new Map<number, { key: string; count: number; first: boolean }>();
    if (!conversationId.startsWith('group-') || blockedSet.size === 0) return at;
    const rows = foldBlockedRuns(messages, (m) =>
      isBlockedAuthor(blockedSet, { sender: m.sender, agentOwner: m.agentOwner }));
    for (const row of rows) {
      if (row.kind !== 'run') continue;
      const key = row.messages[0].id;
      row.messages.forEach((_, k) => {
        at.set(row.startIndex + k, { key, count: row.messages.length, first: k === 0 });
      });
    }
    return at;
  }
  let runAt = $derived(blockedRunsOf(displayMessages));

  // Records this node refused for a wrong signature (DPC #111), shown as red
  // rows at their own place in time. They are not messages: displayMessages,
  // the paging anchors and the unread counts never see them, and the rows are
  // slotted in front of the message their time precedes (utils/rejectedRows.ts).
  let rejectedRows = $derived($rejectedRecords.get(conversationId) ?? []);
  let rejectedSlots = $derived(rejectedRowSlots(displayMessages, rejectedRows));
  // What the rows cannot say by themselves: how many of this chat's refusals
  // moved to the store's archive (past the caps, never read back), and
  // whether the store last failed to read or keep — the rows above may be
  // incomplete, and this is the only thing that says so.
  let rejectedMeta = $derived($rejectedRecordsMeta.get(conversationId) ?? null);
  // The refused text is folded away until the person opens it, keyed by the
  // row's own key as expandedRuns above is keyed by its run's.
  let expandedRejected = $state<Record<string, boolean>>({});

  // The roster's name for a node, or its full id when the roster does not know
  // it: a rejected row exists because identities did not add up, so an id the
  // roster cannot vouch for is never shortened and never replaced by a name
  // the refused record itself claims.
  function rejectedNodeName(id: string | null): string {
    return (id && peerDisplayNames.get(id)?.split(' | ')[0]) || id || 'unknown';
  }

  function isDpcNodeId(id: string | null): id is string {
    return !!id && id.startsWith('dpc-node-');
  }

  // "seen 1 time, seen 2 times": the count is printed right beside the word,
  // so the plural is chosen here rather than left as a bare " times" on the row.
  function timesWord(count: number): string {
    return count === 1 ? 'time' : 'times';
  }

  // The claimed author: the roster's name for the claimed node when it knows
  // it, else the claimed node's full id; the record's own `claimed_sender_name`
  // is believed only when the record carries no node id to check it against —
  // a look-alike id must not be laundered into a familiar name.
  function rejectedClaimedAuthor(row: RejectedRecord): string {
    if (row.claimed_sender_node_id) {
      return peerDisplayNames.get(row.claimed_sender_node_id)?.split(' | ')[0] || row.claimed_sender_node_id;
    }
    return row.claimed_sender_name || 'unknown';
  }

  let lastWarnedDropped = 0;
  $effect(() => {
    const { droppedCount, conflictCount } = deduped;
    if (droppedCount > 0 && droppedCount !== lastWarnedDropped) {
      console.warn(`[ChatMessageList] Dropped ${formatDedupeDrop(droppedCount, conflictCount)} in messages for ${conversationId}`);
    }
    lastWarnedDropped = droppedCount;
  });

  // A sender counts as "AI" if it's the canonical 'ai' string (direct DPC queries),
  // starts with 'agent_' (Telegram-bridged, history-loaded, or proactively-fetched agent messages),
  // or is 'cc' (Claude Code responses injected via @CC mentions).
  const isAiSender = (sender: string, msg?: any) => sender === 'ai' || sender === 'cc' || sender?.startsWith('agent_') || msg?.isAgent;

  const truncateNodeId = (id: string) => {
    const prefix = 'dpc-node-';
    if (id.startsWith(prefix)) return prefix + id.slice(prefix.length, prefix.length + 8);
    return id;
  };

  // Live tool calls: authoritative snapshot from the backend (agent_progress.tool_calls),
  // keyed per conversation. Renders the full run directly — no lossy accumulation, no
  // dropped results, survives chat switches. The currently-executing tool shows via the
  // live spinner (currentTool); completed tools come from the snapshot with their results.
  let liveToolCalls = $derived($agentLiveTools[conversationId] ?? []);
  // A Stop's status lines keep the live block on screen even before any tool ran.
  let liveStopNotes = $derived($agentStopNotes[conversationId] ?? []);

  // Who runs here, as far as the client knows. Never the first agent in the
  // list: in a group that named an idle agent and Stop missed. Empty lets
  // CoreService.interrupt_agent find the running agent itself.
  let stopAgentId = $derived(
    agentProgressAgentId
      || $agentLiveAgentIds[conversationId]
      || (conversationId.startsWith('agent_') ? conversationId : '')
  );

  // Filter tool_call code blocks from streaming when collapsible is active
  let filteredStreamingText = $derived.by(() => {
    if (!agentStreamingText || liveToolCalls.length === 0) return agentStreamingText || '';
    return agentStreamingText
      .replace(/```tool_call\n[\s\S]*?```\n?/g, '')
      .replace(/[⊙✓✗] \w[\w_]*(?:\.\.\.|: [\s\S]*?\n)/g, '')
      .trim();
  });

  // ---------------------------------------------------------------------------
  // Older pages on scroll-up (historyPaging.ts). Plain lets, not state: the
  // scroll handlers write them and nothing renders from them.
  // ---------------------------------------------------------------------------
  let pager = $derived($historyPagers.get(conversationId));
  let archiveCount = $state<number | null>(null);   // this chat's session archives; null until the backend answered
  let startLine = $derived(startLineText(pager, displayMessages.length > 0, undefined, archiveCount));
  let lastScrollTop = 0;
  let userScrolled = false;   // the reader has touched this chat's scroll since it opened
  let atBottom = true;        // as of the last scroll: live content may follow the reader
  let loadingOlder = false;
  let readerMovedAt = 0;      // performance.now() of the last wheel, pointer, touch or scroll key

  $effect(() => {
    void conversationId;
    lastScrollTop = 0;
    userScrolled = false;
    atBottom = true;
  });

  type Anchor = { node: Element; offset: number };

  function topVisibleMessage(el: HTMLElement): Anchor | null {
    const nodes = Array.from(el.querySelectorAll(':scope > .message, :scope > .archived-session > .message'));
    const top = el.getBoundingClientRect().top;
    const i = pickAnchorIndex(nodes.map((n) => n.getBoundingClientRect()), top);
    return i < 0 ? null : { node: nodes[i], offset: nodes[i].getBoundingClientRect().top - top };
  }

  function jumpTo(el: HTMLElement, top: number) {
    // `scroll-behavior: smooth` on the window would animate this jump.
    const behavior = el.style.scrollBehavior;
    el.style.scrollBehavior = 'auto';
    el.scrollTop = top;
    el.style.scrollBehavior = behavior;
    lastScrollTop = el.scrollTop;
  }

  // Put the anchor back where it was. By hand rather than CSS overflow-anchor,
  // which WebKit (WKWebView, WebKitGTK) cannot be relied on for; measured, so a
  // webview that did anchor by itself gets a correction of zero.
  function keepAnchor(el: HTMLElement, anchor: Anchor) {
    if (!anchor.node.isConnected) return;
    const after = anchor.node.getBoundingClientRect().top - el.getBoundingClientRect().top;
    if (after === anchor.offset) return;
    jumpTo(el, scrollTopKeepingAnchor(el.scrollTop, anchor.offset, after));
  }

  async function loadOlder() {
    const el = chatWindowElement;
    if (loadingOlder || !onLoadOlder || !el) return;
    loadingOlder = true;
    const chatId = conversationId;
    const noted: { anchor: Anchor | null } = { anchor: null };
    try {
      const added = await onLoadOlder(chatId, () => { noted.anchor = topVisibleMessage(el); });
      const a = noted.anchor;
      if (added > 0 && a && chatId === conversationId) {
        await tick();
        keepAnchor(el, a);
        // Once more after layout settles (fonts, markdown blocks).
        requestAnimationFrame(() => keepAnchor(el, a));
      }
    } finally {
      loadingOlder = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Closed sessions above the live messages (sessionArchives.ts), for viewing only.
  // ---------------------------------------------------------------------------
  let shownArchives = $state<ShownArchive[]>([]);      // oldest first, as drawn
  let archiveChoices = $state<SessionArchive[] | null>(null);   // the open list
  let archiveBusy = $state(false);
  let archiveError = $state('');
  let archiveView = 0;    // moves on with the chat and its boundary, so a late answer is dropped
  let boundary = $derived(pager?.boundary ?? null);
  let atLiveStart = $derived(!!pager && !pager.hasOlder);

  async function listArchives(chatId: string, limit?: number): Promise<{ count: number; sessions: SessionArchive[] }> {
    const answer: any = await sendCommand('get_session_archive_info', { conversation_id: chatId, ...(limit ? { limit } : {}) });
    if (answer?.status !== 'success') throw new Error(answer?.message || 'The archive could not be read');
    return { count: answer.count ?? 0, sessions: answer.sessions ?? [] };
  }

  // Another chat, or a new session in this one: what was open stood above other messages.
  $effect(() => {
    void conversationId; void boundary;
    archiveView += 1;
    archiveCount = null;
    shownArchives = [];
    archiveChoices = null;
    archiveBusy = false;
    archiveError = '';
  });

  $effect(() => {
    void boundary;
    if (!atLiveStart) return;
    const chatId = conversationId;
    const view = archiveView;
    listArchives(chatId, 1)
      .then(({ count }) => { if (view === archiveView) archiveCount = count; })
      .catch((e) => console.warn(`[ChatMessageList] Archive of ${chatId} not counted:`, e));
  });

  /** One archive request at a time; an answer for a chat no longer open is dropped. */
  async function readArchive(work: (chatId: string, isCurrent: () => boolean) => Promise<void>) {
    if (archiveBusy) return;
    const view = archiveView;
    const isCurrent = () => view === archiveView;
    archiveBusy = true;
    archiveError = '';
    try {
      await work(conversationId, isCurrent);
    } catch (e) {
      if (isCurrent()) archiveError = e instanceof Error ? e.message : String(e);
    } finally {
      if (isCurrent()) archiveBusy = false;
    }
  }

  /** Draw a session on top of `below`, and bring its last messages into view. */
  async function showArchive(chatId: string, isCurrent: () => boolean, archive: SessionArchive, below: ShownArchive[]) {
    if (!onLoadArchivePage) return;
    const page = await onLoadArchivePage(chatId, archive.filename);
    if (!isCurrent()) return;
    shownArchives = [{ archive, ...page }, ...below];
    await tick();
    const el = chatWindowElement;
    const end = el?.querySelector(':scope > .archived-session');
    if (!el || !end) return;
    // Its end a little above the bottom of the window: what the reader left stays in sight.
    const offset = end.getBoundingClientRect().bottom - el.getBoundingClientRect().top;
    jumpTo(el, el.scrollTop + offset - el.clientHeight * 0.8);
  }

  function showPreviousArchive() {
    return readArchive(async (chatId, isCurrent) => {
      const { count, sessions } = await listArchives(chatId);
      if (!isCurrent()) return;
      archiveCount = count;
      const previous = archiveBefore(sessions, shownArchives[0]?.archive.filename ?? null);
      if (previous) await showArchive(chatId, isCurrent, previous, shownArchives);
      else archiveError = 'No earlier session in the archive';
    });
  }

  function chooseArchive() {
    return readArchive(async (chatId, isCurrent) => {
      const { count, sessions } = await listArchives(chatId);
      if (!isCurrent()) return;
      archiveCount = count;
      archiveChoices = sessions;
    });
  }

  function pickArchive(archive: SessionArchive) {
    archiveChoices = null;
    // Alone: the sessions between it and those already open would be missing without a word.
    return readArchive((chatId, isCurrent) => showArchive(chatId, isCurrent, archive, []));
  }

  function hideArchive(filename: string) {
    // With everything above it, or the sessions left would stand beside ones they did not follow.
    const at = shownArchives.findIndex((s) => s.archive.filename === filename);
    // What stood under it keeps its place, or the view would land further down the chat.
    const el = chatWindowElement;
    const under = el?.querySelectorAll(':scope > .archived-session')[at]?.nextElementSibling;
    const anchor = el && under ? { node: under, offset: under.getBoundingClientRect().top - el.getBoundingClientRect().top } : null;
    shownArchives = shownArchives.slice(at + 1);
    archiveError = '';
    if (el && anchor) void tick().then(() => keepAnchor(el, anchor));
  }

  function loadOlderArchived() {
    const el = chatWindowElement;
    const top = shownArchives[0];
    const cursor = top?.messages[0]?.id;
    if (!el || !top?.hasOlder || !cursor || !onLoadArchivePage) return;
    const load = onLoadArchivePage;
    void readArchive(async (chatId, isCurrent) => {
      const page = await load(chatId, top.archive.filename, cursor);
      if (!isCurrent() || shownArchives[0]?.archive.filename !== top.archive.filename) return;
      const anchor = topVisibleMessage(el);
      shownArchives = [withOlderPage(shownArchives[0], page), ...shownArchives.slice(1)];
      if (!anchor) return;
      await tick();
      keepAnchor(el, anchor);
      requestAnimationFrame(() => keepAnchor(el, anchor));
    });
  }

  function onScroll() {
    const el = chatWindowElement;
    if (!el) return;
    const movedUp = el.scrollTop < lastScrollTop;
    lastScrollTop = el.scrollTop;
    atBottom = readerIsAtBottom(el);
    if (shouldLoadOlder({ pager, scrollTop: el.scrollTop, movedUp, userScrolled })) loadOlder();
    if (movedUp && userScrolled && el.scrollTop <= TOP_THRESHOLD_PX) loadOlderArchived();
  }

  // A wheel up at the very top moves nothing, so no scroll event says so.
  function onWheel(e: WheelEvent) {
    userScrolled = true;
    readerMovedAt = performance.now();
    const el = chatWindowElement;
    if (!el || e.deltaY >= 0) return;
    if (shouldLoadOlder({ pager, scrollTop: el.scrollTop, movedUp: true, userScrolled })) loadOlder();
    if (el.scrollTop <= TOP_THRESHOLD_PX) loadOlderArchived();
  }

  function onReaderInput() {
    userScrolled = true;
    readerMovedAt = performance.now();
  }

  // A drag on the scrollbar or a touch also counts. Listened to directly: the
  // window is not a control, and a handler attribute would make it one to a11y.
  // The wheel too, and passive: Svelte's onwheel is not, which made Chromium
  // hold every wheel scroll for a handler that never cancels it.
  $effect(() => {
    const el = chatWindowElement;
    if (!el) return;
    el.addEventListener('pointerdown', onReaderInput, { passive: true });
    el.addEventListener('touchstart', onReaderInput, { passive: true });
    el.addEventListener('wheel', onWheel, { passive: true });
    return () => {
      el.removeEventListener('pointerdown', onReaderInput);
      el.removeEventListener('touchstart', onReaderInput);
      el.removeEventListener('wheel', onWheel);
    };
  });

  // Keys that scroll the focused window up; the window itself takes no keys.
  function onWindowKey(e: KeyboardEvent) {
    if (e.key === 'PageUp' || e.key === 'Home' || e.key === 'ArrowUp') { userScrolled = true; readerMovedAt = performance.now(); }
  }

  // Follow a live turn for a reader at the bottom: streamed text, and every
  // tool-call snapshot and progress line, since a round of tools streams no text.
  // Instant, not the window's smooth scroll: a smooth jump fires scroll events
  // short of the bottom, which read as the reader leaving it and ended the follow.
  $effect(() => {
    void liveToolCalls; void agentProgressRound; void agentProgressTool; void agentProgressMessage; void liveStopNotes;
    const el = chatWindowElement;
    const live = agentStreamingText || liveToolCalls.length > 0 || agentProgressTool || agentProgressMessage || liveStopNotes.length > 0;
    // A reader's own scroll in progress (a smooth jump to round 1) is not overridden.
    if (!live || !el || !atBottom || performance.now() - readerMovedAt < 1000) return;
    const behavior = el.style.scrollBehavior;
    el.style.scrollBehavior = 'auto';
    el.scrollTop = el.scrollHeight;
    el.style.scrollBehavior = behavior;
    lastScrollTop = el.scrollTop;
  });

  // Escape HTML to prevent XSS
  function escapeHtml(text: string): string {
    return text
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  // Turn [42] message refs into clickable anchors pointing to #msg-42.
  // Input MUST already be HTML-escaped — we don't re-escape the N digits.
  function linkifyMessageRefs(escapedHtml: string): string {
    return escapedHtml.replace(/\[(\d+)\]/g, '<a class="msg-ref" href="#msg-$1">[$1]</a>');
  }

  // Highlight @-mentions in message text
  function highlightMentions(text: string, mentions: Mention[] | undefined): string {
    if (!mentions || mentions.length === 0) {
      return linkifyMessageRefs(escapeHtml(text));
    }

    // Sort mentions by start position
    const sortedMentions = [...mentions].sort((a, b) => a.start - b.start);

    let result = '';
    let lastEnd = 0;

    for (const mention of sortedMentions) {
      // Add text before this mention
      result += linkifyMessageRefs(escapeHtml(text.slice(lastEnd, mention.start)));
      // Add highlighted mention
      result += `<span class="mention" data-node-id="${escapeHtml(mention.node_id)}">@${escapeHtml(mention.name)}</span>`;
      lastEnd = mention.end;
    }

    // Add remaining text after last mention
    result += linkifyMessageRefs(escapeHtml(text.slice(lastEnd)));

    return result;
  }
</script>

<svelte:window onkeydown={onWindowKey} />

<!-- The row under an attachment whose file is not on this node: its state, and
     "Request file" while no request is under way. Never drawn for a file that is here. -->
{#snippet missingFileRow(messageId: string | undefined, attachment: any, archived = false)}
  {@const request = archived ? undefined : requestOf(messageId, attachment)}
  <div class="file-missing-row">
    <span class="file-missing-state" class:file-missing-failed={request && ['not_held', 'no_answer', 'no_peers', 'failed', 'error'].includes(request.state)}>
      {requestStatusText(request, requestPercent(messageId, attachment))}
    </span>
    {#if !archived && showsRequestButton(attachment, request) && messageId}
      <button
        type="button"
        class="file-reveal-btn"
        title="Ask the members online to send this file"
        onclick={() => requestFile(messageId, attachment)}
      >Request file</button>
    {/if}
  </div>
{/snippet}

<!-- Under a file of a message this node sent: the group members who did not get it, and
     "Send again". An image or a voice message has no line of its own for the status
     (`withStatus`), so it is said here, while there is something other than delivered. -->
{#snippet sentFileRow(msg: Message, attachment: any, withStatus = false)}
  {@const missed = undeliveredTo(attachment, conversationId)}
  {@const status = withStatus ? sentStatusText(attachment, sentPercent(attachment)) : ''}
  {@const index = msg.attachments?.indexOf(attachment) ?? -1}
  {#if missed.length > 0 || (status && !['completed', 'delivered'].includes(attachment.status ?? ''))}
    <div class="file-missing-row">
      {#if status}<span class="file-missing-state">{status}</span>{/if}
      {#each undeliveredMembers(attachment, (id) => peerDisplayNames.get(id)?.split(' | ')[0]) as line}
        <span class="file-missing-state">{line}</span>
      {/each}
      {#if index >= 0 && showsSendAgain(attachment, conversationId)}
        {@const reachable = missed.some((id) => connectedPeers.has(id))}
        <button
          type="button"
          class="file-reveal-btn"
          disabled={!reachable}
          title={reachable ? 'Offer this file again to whoever did not get it' : 'Nobody who did not get it is connected now'}
          onclick={() => sendAgain(msg.id, [index])}
        >Send again</button>
      {/if}
      {#if sendAgainErrors[`${msg.id}:${index}`]}
        <span class="file-missing-state file-missing-failed">{sendAgainErrors[`${msg.id}:${index}`]}</span>
      {/if}
    </div>
  {/if}
{/snippet}

<!-- A record this node refused for a wrong signature (DPC #111), at the record's
     own place in time. The refused text is untrusted — it may carry instructions
     for agents — so it is rendered as text only, never through the markdown
     renderer and never as HTML, and it stays folded until the person opens it.
     The row is not a message: no reply, quote, copy or "send to agent" action,
     nothing the UI sends back. -->
{#snippet rejectedRow(row: RejectedRecord)}
  {@const ms = rejectedRecordTime(row)}
  {@const expanded = !!expandedRejected[row.key]}
  <div class="rejected-row">
    <div class="message-header">
      <strong>{row.reason === 'conflict' ? 'conflict' : 'rejected'}</strong>
      <!-- The record's own time, when it parsed; a refused record may carry a
           garbage or absent time, and "Invalid Date" is not a fact about it. -->
      <span class="timestamp">{#if !Number.isNaN(ms)}{new Date(ms).toLocaleTimeString()}{/if}</span>
    </div>
    <div class="rejected-line">
      sent by <b>{rejectedNodeName(row.transport_node_id)}</b>{#if isDpcNodeId(row.transport_node_id)} <span class="node-id-badge" title={row.transport_node_id}>({truncateNodeId(row.transport_node_id)})</span>{/if}
      · claimed author <b>{rejectedClaimedAuthor(row)}</b>{#if isDpcNodeId(row.claimed_sender_node_id)} <span class="node-id-badge" title={row.claimed_sender_node_id}>({truncateNodeId(row.claimed_sender_node_id)})</span>{/if}{#if row.claimed_agent_owner}, agent of {rejectedNodeName(row.claimed_agent_owner)}{/if}{#if isDpcNodeId(row.claimed_agent_owner)} <span class="node-id-badge" title={row.claimed_agent_owner}>({truncateNodeId(row.claimed_agent_owner)})</span>{/if}
      {#if row.signer_node_id && row.signer_node_id !== row.claimed_sender_node_id}
        · signed by <b>{rejectedNodeName(row.signer_node_id)}</b>{#if isDpcNodeId(row.signer_node_id)} <span class="node-id-badge" title={row.signer_node_id}>({truncateNodeId(row.signer_node_id)})</span>{/if}
      {/if}
      · {rejectedReasonText(row.reason)}
      {#if row.live_count > 0}· live ×{row.live_count}{/if}
      {#if row.sync_count > 0}· sync ×{row.sync_count}{/if}
      {#if row.repair_count > 0}· repair ×{row.repair_count}{/if}
      · seen {row.repeat_count} {timesWord(row.repeat_count)}, first {new Date(row.first_seen).toLocaleTimeString()}
      · id {row.record_id ?? 'unknown'}
    </div>
    <!-- A record with no text to unfold offers no toggle at all; the facts
         above are the whole row then. -->
    {#if row.text}
      <button
        type="button"
        class="rejected-toggle"
        aria-expanded={expanded}
        onclick={() => { expandedRejected = { ...expandedRejected, [row.key]: !expanded }; }}
      >{expanded ? '▼' : '▶'} text</button>
      {#if expanded}
        <pre class="rejected-text">{row.text}</pre>
        {#if row.text_truncated}<span class="rejected-truncated">truncated</span>{/if}
      {/if}
    {:else if rejectedTextNote(row)}
      <span class="rejected-truncated rejected-no-text">{rejectedTextNote(row)}</span>
    {/if}
  </div>
{/snippet}

<!-- One message. `archived`: of a closed session shown above the live ones, for viewing
     only — nothing on it asks a peer for a file or sends one again, and it takes no
     #msg-N address, which belongs to the live messages. -->
{#snippet messageRow(msg: Message, i: number, archived = false)}
  {@const verdict = verdictNote(msg.verification)}
  {@const isForeignMsg = isForeignMessage(conversationId, msg, selfNodeId)}
  <div id={archived ? undefined : `msg-${i}`} class="message" class:user={msg.sender === 'user'} class:system={msg.sender === 'system'} class:error={msg.isError || msg.turnEnd === 'failed'} class:muted={!!msg.turnEnd && msg.turnEnd !== 'failed'}>
    <div class="message-header">
      <strong>
        {#if msg.sender === 'user'}
          {#if conversationId.startsWith('group-') && selfName}
            {selfName}
          {:else if conversationId.startsWith('agent_') || conversationId.startsWith('agent-')}
            You
          {:else}
            {msg.senderName || 'You'}
          {/if}
        {:else if msg.sender === 'ai'}
          {msg.senderName || (msg.model ? `AI (${msg.model})` : 'AI Assistant')}
        {:else}
          {#if conversationId.startsWith('group-')}
            {#if msg.isAgent && msg.senderName}
              {msg.senderName} <span class="agent-badge" title={msg.agentOwner || ''}>(agent{#if msg.agentOwner}, {msg.agentOwner.startsWith('dpc-node-') ? truncateNodeId(msg.agentOwner) : msg.agentOwner}{/if})</span>
            {:else}
              {peerDisplayNames.get(msg.sender)?.split(' | ')[0] || msg.senderName || msg.sender}
              {#if msg.sender && msg.sender.startsWith('dpc-node-') && msg.sender !== 'user'}
                <span class="node-id-badge" title={msg.sender}>({truncateNodeId(msg.sender)})</span>
              {/if}
            {/if}
          {:else}
            {msg.senderName || msg.sender}
          {/if}
        {/if}
      </strong>
      <!-- The signature verdict's quiet note (DPC #111): "awaiting certificate"
           when the author's certificate has not arrived on this machine.
           That one kind is all the row draws — 'verified' and an absent
           verdict say nothing (absence on old records is not an alarm),
           'legacy', a record from before signatures existed and most of the
           owner's history, says nothing either: verdictNote keeps its words
           for the step that needs them, but on the row the note would only
           repeat. A verdict this build does not know, and this node's own
           word 'own', draw nothing too: a note is drawn only for a verdict
           whose meaning is known to be "not checked". The note is text, not
           a colour or an icon, so it reads as words. -->
      <span class="timestamp">{#if msg.msg_index}<span class="msg-index">#{msg.msg_index}</span> {/if}{archived ? new Date(msg.timestamp).toLocaleString() : new Date(msg.timestamp).toLocaleTimeString()}{#if verdict.kind === 'awaiting-certificate'} <span class="verdict-note">{verdict.text}</span>{/if}</span>
    </div>
    <!-- Whose reasoning is shown is a property of the surface, not of the
         sender: an agent chat renders rounds and tool calls of its own, and
         the local AI chat has nothing else — while marking its own answers
         `sender: 'ai'`, which is how it fell under a rule written for agents
         and could never draw this block at all. -->
    {#if msg.thinking && showsThinkingBlock(conversationId, isAiSender(msg.sender, msg))}
      <ThinkingBlock thinking={msg.thinking} tokenCount={msg.thinkingTokens} tokenSource={msg.thinkingSource} />
    {/if}

    <!-- Message text (hidden for voice attachments with transcription to avoid duplication, v0.15.1+,
         and when it is only the "Sent file: <name> (<MB> MB)" line the attachment card repeats) -->
    {#if msg.text}
      {@const visibleText = isForeignMsg ? msg.text : stripPerImageVlBlocks(msg.text, msg.attachments)}
      {#if visibleText && visibleText !== '[Image]' && !msg.attachments?.some(a => a.type === 'voice' && a.transcription)
           && !isAttachmentPlaceholderText(visibleText, msg.attachments)}
        {#if enableMarkdown}
          <MarkdownMessage content={visibleText} />
        {:else if msg.mentions && msg.mentions.length > 0}
          <!-- Group chat message with @-mentions -->
          <p>{@html highlightMentions(visibleText, msg.mentions)}</p>
        {:else}
          <p>{@html linkifyMessageRefs(escapeHtml(visibleText))}</p>
        {/if}
      {/if}
    {/if}

    <!-- Tool calls collapsible (ADR-030 v3 / UI-AGENT-ACTIONS-COLLAPSIBLE) -->
    {#if isAiSender(msg.sender, msg) && ((msg.tool_calls && msg.tool_calls.length > 0) || (msg.stop_notes && msg.stop_notes.length > 0) || msg.unbacked_claim) && ownsToolCalls(msg)}
      <AgentProgressCollapsible
        toolCalls={msg.tool_calls ?? []}
        agentName={msg.senderName || ''}
        speed={msg.speed_summary || null}
        savedStopNotes={msg.stop_notes ?? []}
        unbackedClaim={msg.unbacked_claim ?? null}
      />
    {/if}

    <!-- Raw streaming output hidden for all agent messages -->
    {#if !isAiSender(msg.sender, msg) && msg.streamingRaw && msg.streamingRaw.length > 50}
      <details class="streaming-raw-details">
        <summary class="streaming-raw-summary">
          <span class="streaming-raw-icon">📝</span>
          <span>Raw output ({msg.streamingRaw.length} chars)</span>
        </summary>
        <pre class="streaming-raw-content">{msg.streamingRaw}</pre>
      </details>
    {/if}

    <!-- Attachments (Phase 2.5: Images + Files + v0.13.0: Voice). An agent's answer may be
         only a file, with no text (chat_post_file), so the bubble is made of this list alone. -->
    {#if renderableAttachments(msg.attachments).length > 0}
      <div class="message-attachments">
        {#each renderableAttachments(msg.attachments) as attachment}
          {#if attachment.type === 'image' && isMissingHere(attachment)}
            <!-- An image whose file is not here: its thumbnail, if the record has one, and the request -->
            <ImageMessage attachment={{ ...attachment, file_path: undefined }} {conversationId} messageText={msg.text} describing={!!msg.describing} isForeign={isForeignMsg} />
            {@render missingFileRow(msg.id, attachment, archived)}
          {:else if attachment.type === 'image'}
            <!-- Image attachment (Phase 2.5: Screenshot + Vision) -->
            <ImageMessage {attachment} {conversationId} messageText={msg.text} describing={!!msg.describing} isForeign={isForeignMsg} />
            {#if !archived}{@render sentFileRow(msg, attachment, true)}{/if}
          {:else if attachment.type === 'voice' && attachment.voice_metadata}
            <!-- Voice attachment (v0.13.0: Voice Messages) -->
            <div class="voice-attachment">
              {#if isMissingHere(attachment)}
                <div class="voice-pending">
                  <span>Voice message ({attachment.voice_metadata.duration_seconds}s)</span>
                </div>
                {@render missingFileRow(msg.id, attachment, archived)}
              {:else if attachment.file_path}
                {#key attachment.transfer_id || attachment.file_path}
                  <VoicePlayer
                    audioUrl={attachment.file_path}
                    filePath={attachment.file_path}
                    duration={attachment.voice_metadata.duration_seconds}
                    timestamp={attachment.voice_metadata.recorded_at}
                    transcription={showTranscription ? attachment.transcription : undefined}
                    showTranscriberName={false}
                  />
                {/key}
              {:else}
                <div class="voice-pending">
                  <span>Voice message ({attachment.voice_metadata.duration_seconds}s)</span>
                  {#if attachment.status}
                    • {attachment.status}
                  {/if}
                </div>
              {/if}
              {#if !archived}{@render sentFileRow(msg, attachment, true)}{/if}
            </div>
          {:else}
            <!-- Regular file attachment; audio/* plays inline (ADR-051 D19) and image/* previews inline -->
            {@const missingHere = isMissingHere(attachment)}
            {@const imagePreview = !missingHere && previewsImageInline(attachment)}
            <div
              class="file-attachment"
              class:audio-file={!missingHere && playsInline(attachment)}
              class:image-file={imagePreview}
            >
              <div class="file-details">
                <div class="file-name">{attachment.filename}</div>
                <div class="file-meta">
                  {attachment.size_mb ? `${attachment.size_mb} MB` : `${(attachment.size_bytes / (1024 * 1024)).toFixed(2)} MB`}
                  {#if attachment.mime_type}
                    • {attachment.mime_type}
                  {/if}
                  {#each audioMetaParts(attachment) as part}
                    • {part}
                  {/each}
                  {#if !missingHere && sentStatusText(attachment, sentPercent(attachment))}
                    • {sentStatusText(attachment, sentPercent(attachment))}
                  {/if}
                </div>
                {#if attachmentCaption(attachment)}
                  <div class="file-caption">{attachmentCaption(attachment)}</div>
                {/if}
                {#if missingHere}
                  {@render missingFileRow(msg.id, attachment, archived)}
                {:else if playsInline(attachment)}
                  <div class="file-audio-player">
                    {#key attachment.file_path}
                      <VoicePlayer
                        audioUrl={attachment.file_path ?? ''}
                        filePath={attachment.file_path}
                        duration={knownDurationSeconds(attachment)}
                        downloadName={attachment.filename}
                        showDownload={false}
                      />
                    {/key}
                  </div>
                {:else if imagePreview}
                  <div class="file-image-preview">
                    <ImageMessage {attachment} {conversationId} hideInfo={true} messageText={msg.text} describing={!!msg.describing} isForeign={isForeignMsg} />
                  </div>
                {/if}
                {#if !imagePreview && isImageLikeAttachment(attachment)}
                  {@const vlBadge = imageVlBadge(attachment, { conversationId, messageText: msg.text, describing: !!msg.describing, isForeign: isForeignMsg })}
                  {#if vlBadge}
                    <div
                      class="vl-status-badge"
                      class:vl-status-described={vlBadge.state === 'described'}
                      class:vl-status-describing={vlBadge.state === 'describing'}
                      class:vl-status-error={vlBadge.state === 'not_described' && !!vlBadge.reason}
                      class:vl-status-none={vlBadge.state === 'not_described' && !vlBadge.reason}
                    >
                      {vlBadge.label}
                    </div>
                  {/if}
                {/if}
                {#if !imagePreview && showsVisionResult(attachment, isForeignMsg)}
                  <div class="file-vision-result">
                    <div class="file-vision-header">🔍 Vision Analysis:</div>
                    <div class="file-vision-text">{attachment.vision_result}</div>
                  </div>
                {/if}
                {#if !archived}{@render sentFileRow(msg, attachment)}{/if}
                {#if attachment.file_path && revealErrors[attachment.file_path]}
                  <div class="file-reveal-error">{revealErrors[attachment.file_path]}</div>
                {/if}
              </div>
              {#if showsOpenInPlayer(attachment) || (attachment.file_path && !missingHere)}
                <div class="file-actions">
                  {#if showsOpenInPlayer(attachment)}
                    {@const trackId = musicTrackIdOf(attachment) ?? ''}
                    <button
                      type="button"
                      class="file-reveal-btn file-open-player-btn"
                      title="Open this track in the Music Player"
                      onclick={() => openTrackInPlayer(trackId)}
                    >Open in player</button>
                  {/if}
                  {#if attachment.file_path && !missingHere}
                    {@const savedPath = attachment.file_path}
                    <button
                      type="button"
                      class="file-reveal-btn"
                      title={savedPath}
                      onclick={() => showInFolder(savedPath)}
                    >Show in folder</button>
                  {/if}
                </div>
              {/if}
            </div>
          {/if}
        {/each}
        {#if !archived && againIndexes(msg).length > 1}
          <button type="button" class="file-reveal-btn send-all-again" onclick={() => sendAgain(msg.id, againIndexes(msg))}>
            Send all {againIndexes(msg).length} again
          </button>
        {/if}
      </div>
    {/if}

    <!-- Optimistic VL indicator: shown while the backend runs the vision pass
         for a pasted group image opted into "Describe for agents (VL)". -->
    {#if msg.describing}
      <div class="vl-describing">
        <span class="vl-spinner"></span>
        <span>Describing… (VL)</span>
      </div>
    {/if}
  </div>
{/snippet}

<!-- The row that stands for a run of messages from a blocked node -->
{#snippet blockedRunRow(run: { key: string; count: number })}
  <button
    type="button"
    class="blocked-run"
    aria-expanded={!!expandedRuns[run.key]}
    onclick={() => { expandedRuns = { ...expandedRuns, [run.key]: !expandedRuns[run.key] }; }}
  >{expandedRuns[run.key] ? '▼' : '▶'} {blockedRunLabel(run.count)}</button>
{/snippet}

<div
  class="chat-window"
  bind:this={chatWindowElement}
  onscroll={onScroll}
>
  {#if startLine}
    {#if archiveCount}
      <div class="archive-bar">
        {#if !shownArchives[0]?.hasOlder}
          <button type="button" class="file-reveal-btn" disabled={archiveBusy} onclick={showPreviousArchive}>Show previous session</button>
        {/if}
        <button type="button" class="file-reveal-btn" disabled={archiveBusy} onclick={chooseArchive}>Archive…</button>
        {#if archiveError}<span class="archive-error">{archiveError}</span>{/if}
      </div>
    {/if}
    {#each shownArchives as shown (shown.archive.filename)}
      {@const runs = blockedRunsOf(shown.messages)}
      <section class="archived-session" aria-label={archiveTitle(shown.archive)}>
        <div class="archived-header">
          <span><strong>{archiveTitle(shown.archive)}</strong> · {messagesWord(shown.archive.message_count)} · view only, not in context</span>
          <button type="button" class="file-reveal-btn" onclick={() => hideArchive(shown.archive.filename)}>Hide</button>
        </div>
        {#each shown.messages as msg, i (msg.id)}
          {@const run = runs.get(i)}
          {#if run?.first}{@render blockedRunRow(run)}{/if}
          {#if !run || expandedRuns[run.key]}{@render messageRow(msg, i, true)}{/if}
        {/each}
      </section>
    {/each}
    <div class="history-boundary">{startLine}</div>
  {/if}
  {#if displayMessages.length > 0}
    {#each displayMessages as msg, i (msg.id)}
      {@const run = runAt.get(i)}
      {#each rejectedSlots.get(i) ?? [] as row (row.key)}
        {@render rejectedRow(row)}
      {/each}
      {#if run?.first}
        {@render blockedRunRow(run)}
      {/if}
      {#if !run || expandedRuns[run.key]}
        {@render messageRow(msg, i)}
      {/if}
    {/each}
  {:else}
    <div class="empty-chat">
      <p>No messages yet. Start the conversation!</p>
    </div>
  {/if}

  <!-- The last slot: rows after the newest message, and every row of a chat
       that holds no message at all — a refused record needs no message to
       precede, which is why this sits outside the condition above. -->
  {#each rejectedSlots.get(displayMessages.length) ?? [] as row (row.key)}
    {@render rejectedRow(row)}
  {/each}

  <!-- Two quiet lines under the chat's red rows, about the rows themselves.
       The first says how many of this chat's refusals the store's caps moved
       to the archive: kept on disk, never read back, and before this line
       invisible — the live file is a window, not a log. The second, in the
       row's red, says the store failed to read or keep, so the rows above
       may be incomplete. Plain text both: a fact and a warning, no action. -->
  {#if rejectedMeta && rejectedMeta.archived > 0}
    <div class="rejected-archive-note">
      {rejectedMeta.archived} more refused record{rejectedMeta.archived === 1 ? ' of this chat is' : 's of this chat are'} in the archive
    </div>
  {/if}
  {#if rejectedMeta?.error}
    <div class="rejected-store-note">Refused records could not be read or kept. The red rows may be incomplete.</div>
  {/if}

  <!-- Unified agent collapsible: tool calls + streaming text in one block (S187).
       liveToolCalls.length keeps it visible when switching INTO a chat with an active
       run (snapshot present) before the next progress event arrives. -->
  {#if agentProgressTool || agentProgressMessage || filteredStreamingText || liveToolCalls.length > 0 || liveStopNotes.length > 0}
    <AgentProgressCollapsible
      toolCalls={liveToolCalls}
      agentName={agentProgressName}
      isLive={true}
      currentTool={agentProgressTool || ''}
      currentMessage={agentProgressMessage}
      currentRound={agentProgressRound}
      streamingText={filteredStreamingText}
      conversationId={conversationId}
      agentId={stopAgentId}
      speed={agentProgressSpeed}
    />
  {/if}
</div>

{#if archiveChoices}
  <SessionArchiveDialog archives={archiveChoices} onPick={pickArchive} onClose={() => { archiveChoices = null; }} />
{/if}

<style>
  .chat-window {
    flex: 1;
    padding: 1rem;
    overflow-y: auto;
    overflow-x: hidden; /* Prevent horizontal overflow */
    background: #f9f9f9;
    max-width: 100%; /* Constrain to parent width */
    scroll-behavior: smooth; /* Smooth scroll when [N] refs are clicked */
  }

  .history-boundary {
    text-align: center;
    color: #888;
    font-size: 0.8rem;
    margin: 0 0 1rem;
    padding: 0.4rem 0;
    border-bottom: 1px dashed #ddd;
  }

  .archive-bar {
    display: flex;
    align-items: center;
    justify-content: center;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin-bottom: 0.5rem;
  }

  .archive-error {
    color: #b3261e;
    font-size: 0.8rem;
  }

  .archived-session {
    margin-bottom: 1rem;
    padding: 0.5rem;
    border: 1px dashed #ccc;
    border-radius: 8px;
    background: #efefef;
  }

  .archived-session > .message {
    opacity: 0.75;
  }

  /* [N] counts the live messages: from here it would lead to one of them. */
  .archived-session :global(a[href^="#msg-"]) {
    pointer-events: none;
    color: inherit;
  }

  /* Stays in view while the session is read, so its messages are never taken for live ones. */
  .archived-header {
    position: sticky;
    top: -1rem;
    z-index: 1;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    margin-bottom: 0.75rem;
    padding: 0.4rem 0.5rem;
    background: #efefef;
    color: #555;
    font-size: 0.8rem;
  }

  .blocked-run {
    display: block;
    margin: 0 0 1rem;
    padding: 0.4rem 0.75rem;
    border: 1px dashed #bbb;
    border-radius: 12px;
    background: transparent;
    color: #777;
    font-size: 0.85rem;
    cursor: pointer;
    text-align: left;
  }

  .blocked-run:hover {
    background: #f0f0f0;
  }

  .empty-chat {
    display: flex;
    align-items: center;
    justify-content: center;
    height: 100%;
    color: #999;
    font-style: italic;
  }

  .message {
    margin-bottom: 1rem;
    padding: 0.75rem;
    border-radius: 12px;
    max-width: 80%;
    animation: slideIn 0.2s ease-out;
    overflow-wrap: break-word; /* Break long words */
    word-break: break-word; /* Break long unbreakable strings */
  }

  @keyframes slideIn {
    from { opacity: 0; transform: translateY(10px); }
    to { opacity: 1; transform: translateY(0); }
  }

  .message.user {
    background: #dcf8c6;
    margin-left: auto;
    margin-right: 0.5rem; /* Add right margin for spacing from edge */
  }

  .message:not(.user):not(.system) {
    background: white;
    border: 1px solid #eee;
    margin-left: 0.5rem; /* Add left margin for spacing from edge */
  }

  .message.system {
    background: #fff0f0;
    border: 1px solid #ffc0c0;
    font-style: italic;
    margin-left: auto;
    margin-right: auto;
  }

  /* The second selector is as specific as the reply rule above
     (`.message:not(.user):not(.system)`), which an error bubble would
     otherwise lose to and be drawn white like an answer. */
  .message.error,
  .message.error:not(.user):not(.system) {
    background: #fff5f5;
    border: 1px solid #fc8181;
    border-left: 4px solid #e53e3e;
    margin-left: 0.5rem;
  }

  .message.error :global(strong) {
    color: #c53030;
  }

  /* A record this node refused for a wrong signature (DPC #111): the same reds
     an error bubble wears, and the same margin and padding as an ordinary
     reply — but it is not a message, only the report of one that was refused.
     Its content is untrusted, so nothing inside it is ever rendered as markup. */
  .rejected-row {
    margin: 0 0 1rem 0.5rem;
    padding: 0.75rem;
    border-radius: 12px;
    max-width: 80%;
    background: #fff5f5;
    border: 1px solid #fc8181;
    border-left: 4px solid #e53e3e;
    overflow-wrap: break-word;
    word-break: break-word;
  }

  .rejected-row .message-header strong {
    color: #c53030;
  }

  /* The facts of the refusal, as words — who delivered it, who it claims, why
     it was refused — in the header's size, not the bubble's. */
  .rejected-line {
    font-size: 0.85rem;
    color: #555;
  }

  /* The refused text, unfolded by the toggle below: plain text in the
     surrounding font. Not the browser's monospace default — a <pre> that
     suddenly looks like a code block is a look the record never earned. */
  .rejected-text {
    margin: 0.25rem 0 0;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: inherit;
    font-size: inherit;
  }

  .rejected-truncated {
    font-size: 0.7rem;
    color: #999;
    margin-left: 0.5rem;
  }

  /* A quiet text button: opening the refused text is the reader's choice, and
     the only control the row offers. */
  .rejected-toggle {
    background: none;
    border: none;
    cursor: pointer;
    color: #c53030;
    padding: 0;
  }

  /* One quiet line under the red rows: the chat's refusals that moved past
     the live file's caps. Grey and small — a fact about the store, not an
     alarm in the chat. */
  .rejected-archive-note {
    margin: 0 0 1rem 0.5rem;
    font-size: 0.8rem;
    color: #888;
  }

  /* The store's own failure, in the row's red: the rows above may be
     incomplete, and that is the one thing the chat must not whisper. */
  .rejected-store-note {
    margin: 0 0 1rem 0.5rem;
    font-size: 0.8rem;
    color: #c53030;
  }

  /* An agent turn that ended without an answer (stopped, killed, refused,
     ended by a guard): kept in the history, drawn as a note rather than a reply.
     As specific as the reply rule above, which would otherwise win. */
  .message.muted:not(.user):not(.system) {
    color: #777;
    background: #f4f4f4;
    border-style: dashed;
  }

  .message-header {
    display: flex;
    justify-content: space-between;
    margin-bottom: 0.5rem;
    font-size: 0.85rem;
  }

  .message-header strong {
    color: #555;
  }

  .timestamp {
    color: #999;
    font-size: 0.75rem;
  }

  .msg-index {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.7rem;
    color: #aaa;
    margin-right: 0.25rem;
    user-select: all;
  }

  /* Quiet on purpose: an open request or an unknown verdict is information,
     not an alarm — the message stays styled as an ordinary reply. */
  .verdict-note {
    font-size: 0.7rem;
    color: #999;
  }

  :global(.msg-ref) {
    color: #0366d6;
    text-decoration: none;
    font-variant-numeric: tabular-nums;
  }

  :global(.msg-ref:hover) {
    text-decoration: underline;
  }

  /* Brief target highlight when user clicks a [N] ref */
  .message:target {
    background: rgba(3, 102, 214, 0.08);
    transition: background 1.5s ease-out;
  }

  .message p {
    margin: 0;
    white-space: pre-wrap;
    word-wrap: break-word;
    overflow-wrap: break-word; /* Break long words */
    word-break: break-word; /* Break long unbreakable strings */
  }

  :global(.mention) {
    background: rgba(137, 180, 250, 0.2);
    color: #1e88e5;
    padding: 0.1em 0.2em;
    border-radius: 4px;
    font-weight: 500;
    cursor: pointer;
  }

  :global(.mention:hover) {
    background: rgba(137, 180, 250, 0.35);
  }

  .message-attachments {
    margin-top: 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .file-attachment {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 12px;
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 8px;
    margin-top: 8px;
    transition: background 0.2s ease;
  }

  .file-attachment:hover {
    background: rgba(255, 255, 255, 0.08);
  }

  .file-details {
    flex: 1;
    min-width: 0;
  }

  /* The player or preview sits under the name; "Show in folder" stays at the top right. */
  .file-attachment.audio-file,
  .file-attachment.image-file {
    align-items: flex-start;
  }

  .file-audio-player,
  .file-image-preview {
    margin-top: 8px;
  }

  .file-name {
    color: #1a1a1a;
    font-weight: 600;
    font-size: 14px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .file-meta {
    color: #4a4a4a;
    font-size: 12px;
    margin-top: 4px;
  }

  /* The posted caption: a line under the file's name, in the words the agent chose. */
  .file-caption {
    color: #1a1a1a;
    font-size: 13px;
    margin-top: 4px;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .file-vision-result {
    margin-top: 8px;
    padding: 8px 10px;
    background: #e3f2fd;
    border-left: 3px solid #2196f3;
    border-radius: 4px;
    font-size: 13px;
  }

  .file-vision-header {
    font-weight: 600;
    color: #1976d2;
    margin-bottom: 4px;
  }

  .file-vision-text {
    color: #333;
    line-height: 1.4;
    white-space: pre-wrap;
  }

  .vl-status-badge {
    display: inline-block;
    margin-top: 6px;
    font-size: 0.78rem;
    line-height: 1.35;
    padding: 2px 8px;
    border-radius: 4px;
    overflow-wrap: anywhere;
  }

  .vl-status-described {
    background: #e8f5e9;
    color: #2e7d32;
    border: 1px solid #c8e6c9;
  }

  .vl-status-describing {
    background: #f3e5f5;
    color: #6b4fd0;
    border: 1px solid #e1bee7;
  }

  .vl-status-error {
    background: #fdecea;
    color: #b3261e;
    border: 1px solid #f5c2c0;
  }

  .vl-status-none {
    background: #f5f5f5;
    color: #666;
    border: 1px solid #e0e0e0;
  }

  .file-actions {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 6px;
    flex-shrink: 0;
  }

  .file-reveal-btn {
    flex-shrink: 0;
    padding: 4px 10px;
    font-size: 12px;
    color: #1a1a1a;
    background: rgba(255, 255, 255, 0.5);
    border: 1px solid rgba(0, 0, 0, 0.2);
    border-radius: 6px;
    cursor: pointer;
  }

  .file-reveal-btn:hover {
    background: rgba(255, 255, 255, 0.8);
  }

  .file-reveal-error {
    color: #b3261e;
    font-size: 12px;
    margin-top: 4px;
  }

  .file-missing-row {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 4px;
    font-size: 12px;
  }

  .file-reveal-btn:disabled {
    opacity: 0.5;
    cursor: default;
  }

  .send-all-again {
    align-self: flex-start;
    margin-top: 6px;
  }

  .file-missing-state {
    color: #666;
  }

  .file-missing-state.file-missing-failed {
    color: #b3261e;
  }

  .voice-attachment {
    margin-top: 8px;
  }

  .voice-pending {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 8px 12px;
    background: rgba(200, 220, 255, 0.1);
    border: 1px solid rgba(100, 150, 255, 0.2);
    border-radius: 8px;
    color: #555;
    font-size: 13px;
  }

  .vl-describing {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    margin-top: 8px;
    padding: 4px 10px;
    background: rgba(120, 90, 220, 0.1);
    border: 1px solid rgba(120, 90, 220, 0.25);
    border-radius: 8px;
    color: #6b4fd0;
    font-size: 12px;
  }

  .vl-spinner {
    width: 12px;
    height: 12px;
    border: 2px solid rgba(120, 90, 220, 0.3);
    border-top-color: #6b4fd0;
    border-radius: 50%;
    animation: vl-spin 0.7s linear infinite;
  }

  @keyframes vl-spin {
    to { transform: rotate(360deg); }
  }

  /* Collapsible raw streaming output (v0.16.0+) */
  .streaming-raw-details {
    margin-top: 0.75rem;
    border: 1px solid #e0e0e0;
    border-radius: 6px;
    background: #fafafa;
  }

  .streaming-raw-summary {
    padding: 0.5rem 0.75rem;
    cursor: pointer;
    font-size: 0.85rem;
    color: #666;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    user-select: none;
  }

  .streaming-raw-summary:hover {
    background: #f0f0f0;
  }

  .streaming-raw-icon {
    font-size: 0.9rem;
  }

  .streaming-raw-content {
    margin: 0;
    padding: 0.75rem;
    border-top: 1px solid #e0e0e0;
    background: #f5f5f5;
    font-family: 'Courier New', Consolas, Monaco, monospace;
    font-size: 0.8rem;
    line-height: 1.4;
    white-space: pre-wrap;
    word-wrap: break-word;
    max-height: 300px;
    overflow-y: auto;
    color: #555;
  }
  .agent-badge {
    font-size: 0.75em;
    color: #888;
    font-weight: normal;
  }
  .node-id-badge {
    font-size: 0.7em;
    color: #999;
    font-weight: normal;
    margin-left: 4px;
  }
</style>
