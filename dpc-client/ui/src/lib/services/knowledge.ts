// src/lib/services/knowledge.ts
// Personal context, knowledge commits, firewall, and integrity stores.

import { writable } from 'svelte/store';
import type {
    KnowledgeCommit,
    KnowledgeCommitProposal,
    KnowledgeCommitResultEvent,
    ContextUpdatedEvent,
    TokenWarningEvent,
    ExtractionFailureEvent,
    KnowledgeExtractionFallbackEvent,
} from '$lib/types';

// Personal context (loaded on connect) — bound to ContextViewer's local PersonalContext type
export const personalContext = writable<any>(null);

// Context update indicators (for "UPDATED" badge in UI)
export const contextUpdated = writable<ContextUpdatedEvent | null>(null);
export const peerContextUpdated = writable<ContextUpdatedEvent | null>(null);

// The knowledge proposal the vote dialog shows, or null; every open one is in openVotes.ts
export const knowledgeCommitProposal = writable<KnowledgeCommitProposal | null>(null);
export const knowledgeCommitResult = writable<KnowledgeCommitResultEvent | null>(null);

// A vote the backend is holding: the proposal was read from messages this node
// does not hold, and they have been requested from the peer.
export const knowledgeVoteStatus = writable<{
    proposal_id: string;
    conversation_id: string | null;
    status: 'pending' | 'success' | 'error';
    reason?: string;
    message: string;
} | null>(null);

// A commit approved in a group (ADR-056): the group's Group knowledge list reloads
// when this names its conversation_id.
export const groupKnowledgeChanged = writable<{ conversation_id: string; proposal_id?: string } | null>(null);

// Knowledge extraction failure (Phase 4)
export const extractionFailure = writable<ExtractionFailureEvent | null>(null);

// An extraction stopped by cancel_knowledge_extraction before the vote: not a
// failure, so it has its own store and closes no vote dialog.
export const extractionCancelled = writable<{ conversation_id: string; message?: string } | null>(null);

// A peer refused a knowledge-extraction inference request and extraction
// retried on the cold local alias instead — the retry succeeded, so this is
// not a failure, but the refusal must still reach the UI (sibling of
// extractionFailure above; see knowledge_extraction_fallback in coreService.ts).
export const extractionFallback = writable<KnowledgeExtractionFallbackEvent | null>(null);

// Token limit warning (Phase 2)
export const tokenWarning = writable<TokenWarningEvent | null>(null);

// Knowledge integrity warnings (v0.19.2 - startup tamper/corruption detection)
// Payload: { count: number, warnings: Array<{file, type, severity, message, ...}>, dismissed: boolean }
export const integrityWarnings = writable<{ count: number; warnings: any[]; dismissed: boolean } | null>(null);
