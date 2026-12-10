// src/lib/services/providers.ts
// AI provider management: stores and reload triggers.

import { writable } from 'svelte/store';
import type { ProviderInfo, DefaultProvidersResponse, AIResponseWithImageEvent } from '$lib/types';
import type { MenuRow } from '$lib/components/peerMenu';

// Legacy providers list (kept for backward compat) — used with $store.property access, needs any
export const availableProviders = writable<any>(null);

// Dual provider system (text + vision)
export const defaultProviders = writable<DefaultProvidersResponse | null>(null);
export const providersList = writable<ProviderInfo[]>([]);

// Peer node providers: node_id -> the rows that peer's PROVIDERS_RESPONSE
// carried, stored as they arrived. `MenuRow` is the wire shape of one row
// (DPTP §3.5) rather than `ProviderInfo`, because since `ec686608` a peer's row
// also carries `tariff` — what this node is charged for the alias — and
// `settings`, the dials the call will run at. The guest reads both before it
// calls (peerMenu.ts); typing the store to the narrower shape would have made
// that read look like an accident.
export const peerProviders = writable<Map<string, MenuRow[]>>(new Map());

// AI vision response
export const aiResponseWithImage = writable<AIResponseWithImageEvent | null>(null);

// Firewall rules update store — triggers provider list reload in UI.
// Free-form JSON (full privacy_rules.json object).
// See docs/CONFIGURATION.md "UI integration pattern for new firewall fields" for usage pattern.
export const firewallRulesUpdated = writable<Record<string, any> | null>(null);

// Pay-per-use provider account balance (DeepSeek /user/balance), populated by
// getProviderBalance() in coreService. Free-form: the backend result dict
// { status: 'success'|'unsupported'|'error', alias?, balance?, message? } where
// balance = { is_available, balance_infos: [{currency, total_balance, ...}] }.
export const providerBalance = writable<any>(null);

// Every balance-capable provider's balance, by alias, populated by
// getProviderBalances() in coreService (A-VENDOR-KEYS-QUOTA-WINDOWS-ARE-READ-
// AND-NEVER-SHOWN). Separate from `providerBalance` (the single default/agent
// provider the Sidebar pill and its poll read) because a host serving several
// vendor aliases needs to see each key's own quota at once, in the Inference
// Sharing tab. Shape: { [alias]: { status, alias, balance?, message? } }.
export const providerBalances = writable<Record<string, any>>({});

// One row per provider account (wallet/key), grouped from `get_provider_balances()`
// (the backend's own `accounts` array, or a client-derived one-row-per-alias
// fallback on an older backend — see `accountRowsFromBalances` in
// `components/inferenceSharing.ts`). This is what the Sidebar's balance rows
// and the ProvidersEditor account list both read; `providerBalances` above
// stays for any caller keyed on alias alone.
export const providerAccounts = writable<import('$lib/components/inferenceSharing').AccountRow[]>([]);

// The provider calls currently waiting out a backoff, by `retry_id`. A map
// rather than one slot because an agent and a chat can be waiting at the same
// time, and a single slot would let either one's closing notice clear the
// other's row. Entries arrive on `provider_retry` and leave on
// `provider_retry_finished`, so a strip bound to this empties itself.
export interface ProviderRetry {
    retry_id: string;        // the handle a cancel is sent with
    provider: string;        // "DeepSeek", "Z.AI", "llama-server"
    alias: string;
    attempt: number;
    waiting_seconds: number;
    elapsed_seconds: number;
    budget_seconds: number;
    error: string;
    unreachable: boolean;    // the connection never opened, vs the service said no
}

export const providerRetries = writable<Map<string, ProviderRetry>>(new Map());

/** The last `notice_toast`: a notice that is not an error (a local engine swap). The page
 *  shows it as a toast that goes away by itself; `error_toast` stays a blocking alert. */
export type NoticeToast = { title: string; message: string; duration?: number; kind?: 'info' | 'warning' | 'error' };
export const noticeToast = writable<NoticeToast | null>(null);

/** Payload for `comfyui_job_failed` when an async ComfyUI generation job fails. */
export interface ComfyUIJobFailedEvent {
    job_id?: string;
    prompt_id?: string | null;
    api_url?: string;
    error?: string;
    agent_id?: string;
    conversation_id?: string;
}

/** Queue item for `comfyui_job_failed` toasts so rapid failures display sequentially in FIFO order. */
export interface ComfyUIJobFailedToastItem {
    id: number;
    event: ComfyUIJobFailedEvent;
}

export const MAX_COMFYUI_FAILURE_QUEUE = 20;

export const comfyuiJobFailedQueue = writable<ComfyUIJobFailedToastItem[]>([]);

let _nextComfyuiFailureToastId = 1;

/** Append a `comfyui_job_failed` event to the toast queue with a unique id (capped at MAX_COMFYUI_FAILURE_QUEUE). */
export function enqueueComfyUIJobFailed(event: ComfyUIJobFailedEvent): void {
    const id = _nextComfyuiFailureToastId++;
    comfyuiJobFailedQueue.update((queue) => {
        if (queue.length < MAX_COMFYUI_FAILURE_QUEUE) {
            return [...queue, { id, event }];
        }
        // Keep queue[0] (the currently displayed toast) and retain the newest waiting entries.
        const keepTail = MAX_COMFYUI_FAILURE_QUEUE - 2;
        return [queue[0], ...queue.slice(queue.length - keepTail), { id, event }];
    });
}

/** Remove a dismissed toast by id (idempotent so duplicate dismiss callbacks cannot drop the next toast). */
export function dismissComfyUIJobFailed(id: number): void {
    comfyuiJobFailedQueue.update((queue) => queue.filter((item) => item.id !== id));
}
