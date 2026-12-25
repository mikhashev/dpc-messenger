// Per-image VL ("Describe for agents") status formatting across Group, P2P, and Agent chats.

export interface ImageVlBadge {
  state: 'describing' | 'described' | 'not_described';
  label: string;
  reason?: string;
}

export const VL_ERROR_CATEGORY_LABELS: Record<string, string> = {
  card_busy: 'GPU card busy (30 s wait)',
  no_vision_provider: 'no vision provider configured',
  engine_refused: 'vision engine refused',
  empty: 'vision model returned an empty description',
  failed: 'vision model error',
};

const IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif|bmp)$/i;

export function isPlainAiChat(conversationId: string | null | undefined): boolean {
  if (!conversationId) return false;
  return conversationId === 'local_ai' || conversationId.startsWith('ai_');
}

export function isForeignMessage(
  conversationId: string | null | undefined,
  msg: any,
  selfNodeId?: string | null,
): boolean {
  if (!msg || typeof msg !== 'object') return false;
  if (msg.sender === 'user') return false;
  if (!conversationId || (!conversationId.startsWith('group-') && !conversationId.startsWith('dpc-node-'))) {
    return false;
  }
  const ownHuman = Boolean(
    selfNodeId
    && msg.sender === selfNodeId
    && !msg.isAgent
    && !msg.agentOwner,
  );
  return !ownHuman;
}

/**
 * True when an attachment is an image or a file-kind image (rendered with
 * thumbnail or image metadata) that carries VL status.
 */
export function isImageLikeAttachment(att: any): boolean {
  if (!att || typeof att !== 'object') return false;
  if (att.type === 'image') return true;
  if (att.type === 'file') {
    if (typeof att.mime_type === 'string' && att.mime_type.toLowerCase().startsWith('image/')) {
      return true;
    }
    if (typeof att.filename === 'string' && IMAGE_EXT_RE.test(att.filename)) {
      return true;
    }
  }
  return false;
}

/**
 * Synced foreign group records strip unsigned per-attachment `vision_result`
 * and rely on the signed per-file `[VL] image description (<filename>):` block
 * in the message text. Only exact filename-bound blocks match.
 */
export function hasSignedVlBlockForAttachment(
  messageText: string | null | undefined,
  filename: string | null | undefined,
): boolean {
  if (typeof messageText !== 'string' || !messageText) return false;
  if (typeof filename !== 'string' || !filename.trim()) return false;
  const normalized = messageText.replace(/\r\n/g, '\n');
  const prefix = `[VL] image description (${filename}):\n`;
  const idx = normalized.indexOf(prefix);
  return idx >= 0 && normalized.slice(idx + prefix.length).trim().length > 0;
}

/**
 * Whether the description stored on an attachment may be shown as the image's:
 * always for this node's own message; for another node's only when the backend
 * verified the author's signature over it on receipt (`vision_verified`, never
 * imported, so a peer cannot set it).
 */
export function showsVisionResult(attachment: any, isForeign?: boolean): boolean {
  const hasText = Boolean(
    attachment?.vision_analyzed
    && typeof attachment?.vision_result === 'string'
    && attachment.vision_result.trim().length > 0,
  );
  if (!hasText) return false;
  return !isForeign || attachment?.vision_verified === true;
}

/**
 * Compute the per-image VL badge state and label for Group, Personal (P2P),
 * and Agent chats, or null for plain AI chats where VL-for-agents is not used.
 */
export function imageVlBadge(
  attachment: any,
  opts?: {
    conversationId?: string | null;
    messageText?: string | null;
    describing?: boolean;
    isForeign?: boolean;
  },
): ImageVlBadge | null {
  if (opts?.describing) {
    return { state: 'describing', label: 'Describing for agents…' };
  }

  const hasLocalVl = showsVisionResult(attachment, opts?.isForeign);
  if (hasLocalVl || hasSignedVlBlockForAttachment(opts?.messageText, attachment?.filename)) {
    return { state: 'described', label: 'Described for agents' };
  }

  const rawError = typeof attachment?.vision_error === 'string' ? attachment.vision_error.trim() : '';
  const resolvedError = rawError
    ? (opts?.isForeign
        ? (VL_ERROR_CATEGORY_LABELS[rawError] ?? '')
        : (VL_ERROR_CATEGORY_LABELS[rawError] ?? rawError))
    : '';
  if (resolvedError) {
    return {
      state: 'not_described',
      label: `Not described for agents: ${resolvedError}`,
      reason: resolvedError,
    };
  }

  if (isPlainAiChat(opts?.conversationId)) {
    return null;
  }

  return { state: 'not_described', label: 'Not described for agents' };
}
