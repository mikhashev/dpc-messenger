// The GPU card's queue for the Agent map (ADR-052; Mike, 2026-11-25): who holds the card since
// when, who waits in order with the lease's own estimate, and what just happened. The snapshot is
// the backend's `card_lease.queue_snapshot()`, read with `get_card_lease_status` and pushed as
// `card_lease_updated`; every word on the screen is built here.

import { formatWait, ordinal } from './agentTurnNotice';

export interface CardHolder {
    /** The holder key (`whisper:turbo`, `music:yue2`, a llama-server alias). */
    client: string;
    /** For people: `Whisper (turbo)`. */
    display: string;
    /** A lease's kind (`transcription`, `music`, ...) or `inference` for a supervised engine. */
    kind: string;
    engine: string;
    state: string;
    busy: boolean;
    purpose: string | null;
    uses?: string[];
    agent_id: string | null;
    conversation_id: string | null;
    peer_id?: string | null;
    /** Epoch seconds the grant was made; null when unavailable. */
    since: number | null;
    eta_s: number | null;
    beside: string | null;
}

export interface CardWaiter {
    position: number;
    client: string;
    display: string;
    kind: string;
    purpose: string | null;
    agent_id: string | null;
    conversation_id: string | null;
    peer_id?: string | null;
    /** Shared card-clock arrival for `(where, client, arrival)` key; null when absent. */
    arrival?: number | null;
    /** Epoch seconds the request took its place. */
    since: number;
    give_up_at: number | null;
    until_cancelled: boolean;
    /** The lease's own estimate; unknown is `wait_known: false` and `wait_s: null`, never 0. */
    wait_s: number | null;
    wait_known: boolean;
    wait_upper_bound: boolean;
    waits_for: string[];
    where: string;
    for_a_peer: boolean;
}

export interface CardRecent {
    at: number;
    event: 'granted' | 'released' | 'left_the_line' | string;
    client: string;
    display: string;
    purpose: string | null;
    agent_id?: string | null;
    conversation_id?: string | null;
    peer_id?: string | null;
    why?: string;
    held_s?: number;
    waited_s?: number;
}

export interface CardLeaseSnapshot {
    schema: string;
    updated_at: number;
    backend_pid: number;
    free: boolean;
    closed: string | null;
    holder: CardHolder | null;
    holders: CardHolder[];
    waiters: CardWaiter[];
    recent: CardRecent[];
}

/** Whether `next` is a snapshot to show: the newest by its own clock wins, so a read that lands after
 *  a later push does not put the older queue back. */
/** Is `payload` a snapshot of the queue at all (holders and waiters lists)? */
export function isCardLeaseSnapshot(payload: unknown): payload is CardLeaseSnapshot {
    const snap = payload as CardLeaseSnapshot | null;
    return !!snap && typeof snap === 'object' && Array.isArray(snap.holders) && Array.isArray(snap.waiters);
}

export function newerSnapshot(current: CardLeaseSnapshot | null, next: unknown): CardLeaseSnapshot | null {
    if (!isCardLeaseSnapshot(next)) return current;
    const snap = next;
    if (current && typeof current.updated_at === 'number' && snap.updated_at < current.updated_at) return current;
    return snap;
}

const pad = (n: number) => String(n).padStart(2, '0');

/** Local wall-clock time of epoch seconds: `14:02`. */
export function clockOfSeconds(seconds: number | null | undefined): string {
    if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '—';
    const d = new Date(seconds * 1000);
    return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** Local timestamp for Earlier rows: `14:02` today, `YYYY-MM-DD 14:02` on earlier dates. */
export function recentTimeOfSeconds(seconds: number | null | undefined, nowMs: number): string {
    if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '—';
    const d = new Date(seconds * 1000);
    const n = new Date(nowMs);
    const sameDay =
        d.getFullYear() === n.getFullYear()
        && d.getMonth() === n.getMonth()
        && d.getDate() === n.getDate();
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (sameDay) return hm;
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
}

/** A wait the lease estimated: `about 20 s`, `at most 2 min 0 s` (a declared bound), else `unknown`. */
export function estimateWords(w: Pick<CardWaiter, 'wait_s' | 'wait_known' | 'wait_upper_bound'>): string {
    if (!w.wait_known || typeof w.wait_s !== 'number' || !Number.isFinite(w.wait_s)) return 'unknown';
    return `${w.wait_upper_bound ? 'at most' : 'about'} ${formatWait(w.wait_s)}`;
}

export interface CardHolderLine {
    key: string;
    client: string;
    kind: string;
    name: string;
    /** What it is doing, with who and which chat: `dictation · for Ark · in DPC Project`, or `idle`. */
    purpose: string;
    /** `since 14:02 · 1 min 8 s`; empty when the holder keeps no grant time. */
    since: string;
    /** Raw state (`running`, `starting`, `draining`...); `idle` / `busy` for display is `stateLabel`. */
    state: string;
    /** Plain-English status without `idle` + `running` side-by-side. */
    stateLabel: string;
    busy: boolean;
    stopLabel: string;
    stopCommand: 'stop_local_engine' | 'stop_music_engine';
    musicEngine: string | null;
    /** Show a warning before stopping a busy holder or external render that may keep VRAM. */
    warnMemory: boolean;
    /** Warning text displayed while stop confirmation is armed. */
    warnText: string;
    /** The record DPC keeps of the ComfyUI job this row is for (the row opens it); null for any other row. */
    details: ComfyUIJobDetail | null;
}

export interface CardWaiterLine {
    key: string;
    where: string;
    client: string;
    arrival: number | null;
    canTakeOut: boolean;
    position: number;
    name: string;
    purpose: string;
    waited: string;
    estimate: string;
    waitsFor: string;
    note: string;
}

export interface CardRecentLine {
    key: string;
    at: string;
    text: string;
    /** As on a holder row; null when the entry is no ComfyUI job's or DPC no longer keeps the job. */
    details: ComfyUIJobDetail | null;
}

export interface CardView {
    free: boolean;
    /** `Free` or `Held by Whisper (turbo)`, plus `· 2 waiting`. */
    headline: string;
    holders: CardHolderLine[];
    waiters: CardWaiterLine[];
    /** `'Waiting: nobody'` when `waiters` is empty, the backend is open, and a holder or recent entry exists; else `''`. */
    emptyWaitersLine: string;
    recent: CardRecentLine[];
    /** The backend is stopping and hands the card out no more. */
    closed: string;
    /** `stale (last update 40 s ago)` when no snapshot came for CARD_STALE_AFTER_MS, else ''. */
    stale: string;
}

/** After this long without a snapshot (a failed read, a lost connection) the block says it is stale
 * (follow-up 14, Zcode #176): the map reads every 5 s, so three missed reads. */
export const CARD_STALE_AFTER_MS = 15_000;

/** `stale (last update N s ago)` when the last snapshot came more than CARD_STALE_AFTER_MS ago;
 * '' when it is recent or when no time is known. */
export function cardStaleWords(freshAtMs: number | null | undefined, nowMs: number): string {
    if (typeof freshAtMs !== 'number' || !Number.isFinite(freshAtMs)) return '';
    const age = nowMs - freshAtMs;
    if (age <= CARD_STALE_AFTER_MS) return '';
    return `stale (last update ${Math.round(age / 1000)} s ago)`;
}

type AgentName = (agentId: string) => string;
type ChatName = (conversationId: string) => string;

function attributionParts(
    row: { agent_id?: string | null; conversation_id?: string | null; peer_id?: string | null; purpose?: string | null },
    agentName: AgentName,
    chatName: ChatName,
): string[] {
    const out: string[] = [];
    if (row.agent_id) out.push(`for ${agentName(row.agent_id)}`);
    if (row.peer_id && !(row.purpose && row.purpose.includes(`peer ${row.peer_id}`))) {
        out.push(`peer ${row.peer_id}`);
    }
    if (row.conversation_id) out.push(`in ${chatName(row.conversation_id)}`);
    return out;
}

/** A DPC ComfyUI job's lease use is named `comfyui job comfy_<hex>[ · workflow]`. */
export function comfyuiJobIdIn(text: string | null | undefined): string | null {
    const found = /^comfyui job (comfy_[0-9a-f]+)/.exec(text ?? '');
    return found ? found[1] : null;
}

function detailsOf(texts: Array<string | null | undefined>, jobs: ComfyUIJobRecord[], nowMs: number): ComfyUIJobDetail | null {
    for (const text of texts) {
        const id = comfyuiJobIdIn(text);
        const record = id ? jobs.find((j) => j.job_id === id) : undefined;
        if (record) return comfyuiJobDetail(record, nowMs);
    }
    return null;
}

function holderStateLabel(h: Pick<CardHolder, 'state' | 'busy'>): string {
    if (h.state === 'running') return h.busy ? 'busy' : 'idle';
    return h.state || (h.busy ? 'busy' : 'idle');
}

const join = (...parts: Array<string | null | undefined>) => parts.filter(Boolean).join(' · ');

/** The block's lines from a snapshot. `agentName` turns an agent id into the name the map shows,
 *  and `chatName` resolves a conversation id. */
export function cardLeaseView(snap: CardLeaseSnapshot | null, nowMs: number,
                              agentName: AgentName = (id) => id,
                              freshAtMs: number | null = null,
                              chatName: ChatName = (id) => id,
                              comfyJobs: ComfyUIJobRecord[] = []): CardView | null {
    if (!snap) return null;
    const secondsSince = (at: number) => (nowMs - at * 1000) / 1000;
    const holders = snap.holders.map((h): CardHolderLine => {
        const name = h.display || h.client;
        const isMusic = h.kind === 'music';
        const uses = Array.isArray(h.uses) && h.uses.length > 0
            ? h.uses
            : (h.purpose ? [h.purpose] : []);
        const hasOutsideUse = uses.some((u) => /not queued through dpc/i.test(u));
        return {
            key: h.client,
            client: h.client,
            kind: h.kind,
            name,
            purpose: join(
                h.purpose || (h.busy ? 'busy' : 'idle'),
                ...attributionParts(h, agentName, chatName),
                h.beside ? `beside ${h.beside}` : '',
            ),
            since: typeof h.since === 'number' ? join(`since ${clockOfSeconds(h.since)}`, formatWait(secondsSince(h.since))) : '',
            state: h.state,
            stateLabel: holderStateLabel(h),
            busy: h.busy,
            stopLabel: h.kind === 'inference' ? 'Stop engine' : `Stop ${name}`,
            stopCommand: isMusic ? 'stop_music_engine' : 'stop_local_engine',
            musicEngine: isMusic ? h.client.replace(/^music:/, '') : null,
            details: detailsOf(uses, comfyJobs, nowMs),
            warnMemory: h.busy || h.kind === 'external',
            warnText: h.kind === 'external' && h.busy && hasOutsideUse
                ? "ComfyUI is running a render started outside DPC (in ComfyUI's own UI). DPC cannot stop outside renders; stop it in ComfyUI's UI or wait for it to finish."
                : h.kind === 'external' && h.busy
                    ? 'Confirming interrupts the running ComfyUI render — work in progress is lost — and frees the card; queued renders stay queued and will start next if nothing else waits for the card.'
                    : h.kind === 'external'
                        ? "Unloads ComfyUI models from GPU memory; any render started outside DPC in ComfyUI's own UI cannot be stopped here."
                        : 'A running render or job may still hold GPU memory until it stops or finishes (and busy music jobs will be cancelled).',
        };
    });
    const waiters = snap.waiters.map((w, i): CardWaiterLine => {
        const arrival = typeof w.arrival === 'number' && Number.isFinite(w.arrival) ? w.arrival : null;
        return {
            key: arrival !== null ? `${w.where}:${w.client}:${arrival}#${i}` : `${w.client}#${i}`,
            where: w.where,
            client: w.client,
            arrival,
            canTakeOut: arrival !== null,
            position: w.position,
            name: w.display || w.client,
            purpose: join(w.purpose || '', ...attributionParts(w, agentName, chatName)),
            waited: `waiting ${formatWait(secondsSince(w.since))}`,
            estimate: estimateWords(w),
            waitsFor: w.waits_for.length ? `waits for ${w.waits_for.join(', ')}` : '',
            note: join(w.until_cancelled ? 'until cancelled' : '', w.for_a_peer ? "a peer's request" : ''),
        };
    });
    // A key that a newer entry does not shift: what the entry says, plus how many identical ones are
    // older than it (counted from the oldest end), so two same-second entries stay apart.
    const olderSame = new Map<string, number>();
    const recentKeys = snap.recent.map((r) => {
        const base = `${r.at}|${r.event}|${r.client}|${r.purpose ?? ''}`;
        const n = olderSame.get(base) ?? 0;
        olderSame.set(base, n + 1);
        return `${base}#${n}`;
    });
    const recent = snap.recent.map((r, i): [typeof r, string] => [r, recentKeys[i]]).reverse().map(([r, key]): CardRecentLine => {
        const verb = r.event === 'granted' ? 'got the card' : r.event === 'released' ? 'let go'
            : r.event === 'left_the_line' ? 'left the line' : r.event;
        const extra = join(
            ...attributionParts(r, agentName, chatName),
            typeof r.waited_s === 'number' ? `waited ${formatWait(r.waited_s)}` : '',
            typeof r.held_s === 'number' ? `held ${formatWait(r.held_s)}` : '',
            r.why ?? '',
        );
        return { key, at: recentTimeOfSeconds(r.at, nowMs),
                 text: `${r.display || r.client}${r.purpose ? ` (${r.purpose})` : ''} ${verb}${extra ? ` · ${extra}` : ''}`,
                 details: detailsOf([r.purpose], comfyJobs, nowMs) };
    });
    const headline = join(
        snap.free ? 'Free' : `Held by ${holders.map((h) => h.name).join(' + ')}`,
        snap.waiters.length ? `${snap.waiters.length} waiting` : '',
    );
    const emptyWaitersLine =
        !snap.closed && waiters.length === 0 && (holders.length > 0 || recent.length > 0)
            ? 'Waiting: nobody'
            : '';
    return { free: snap.free, headline, holders, waiters, emptyWaitersLine, recent, closed: snap.closed ?? '',
             stale: cardStaleWords(freshAtMs, nowMs) };
}

/** The card lease DPC's own ComfyUI jobs run under (`ComfyUICardCoordinator`). */
export const COMFYUI_HOLDER = 'external:comfyui-local';

/** One of DPC's ComfyUI jobs not yet handed to ComfyUI: `comfyui_waiting` in the answers of
 *  `get_card_lease_status` and `cancel_comfyui_job` (`ComfyUICardCoordinator.waiting_jobs_view`). */
export interface ComfyUIWaitingJob {
    position: number;
    job_id: string;
    workflow_label: string;
    agent_id: string | null;
    conversation_id: string | null;
    state_reason: string | null;
    /** Epoch seconds the job was queued. */
    created_at: number;
}

export interface ComfyUIWaitingLine {
    key: string;
    jobId: string;
    position: number;
    /** The workflow label when the job has one, else its job id. */
    name: string;
    /** `comfy_… · for Forge · in DPC Project`: the job id stays when the label is the name. */
    purpose: string;
    /** `queued 2 min 3 s`. */
    waited: string;
    /** Why it waits, as the backend says it (`waiting for the card: …`); '' when it says nothing. */
    note: string;
}

/** The `comfyui_waiting` list of an answer, or null when the answer carries none (a pushed
 *  `card_lease_updated` never does, an older backend neither). */
export function comfyuiWaitingOf(payload: unknown): ComfyUIWaitingJob[] | null {
    const list = (payload as { comfyui_waiting?: unknown } | null)?.comfyui_waiting;
    if (!Array.isArray(list)) return null;
    return list.filter((row): row is ComfyUIWaitingJob =>
        !!row && typeof row === 'object' && typeof (row as ComfyUIWaitingJob).job_id === 'string');
}

/** The ComfyUI holder row's list of DPC's queued jobs, each with its own Cancel. */
export function comfyuiWaitingLines(rows: ComfyUIWaitingJob[] | null | undefined, nowMs: number,
                                    agentName: AgentName = (id) => id,
                                    chatName: ChatName = (id) => id): ComfyUIWaitingLine[] {
    return (rows ?? []).map((row, i): ComfyUIWaitingLine => {
        const label = (row.workflow_label || '').trim();
        return {
            key: `${row.job_id}#${i}`,
            jobId: row.job_id,
            position: typeof row.position === 'number' ? row.position : i + 1,
            name: label || row.job_id,
            purpose: join(label ? row.job_id : '', ...attributionParts(row, agentName, chatName)),
            waited: typeof row.created_at === 'number' && Number.isFinite(row.created_at)
                ? `queued ${formatWait((nowMs - row.created_at * 1000) / 1000)}` : '',
            note: row.state_reason || '',
        };
    });
}

/** The record DPC keeps of one of its ComfyUI jobs past the queue: `comfyui_jobs` in the answer of
 *  `get_card_lease_status` (`ComfyUICardCoordinator.job_details_view`). */
export interface ComfyUIJobRecord {
    job_id: string;
    workflow_label: string;
    state: string;
    state_reason: string | null;
    agent_id: string | null;
    conversation_id: string | null;
    prompt_id: string | null;
    created_at: number | null;
    started_at: number | null;
    finished_at: number | null;
    duration_s: number | null;
    failed_node_id: string | null;
    failed_node_type: string | null;
    exception_type: string | null;
    exception_message: string | null;
    error: string | null;
    /** The last step an agent's `comfyui_progress` read for this job's prompt; null when none did. */
    progress: { step: number; max: number } | null;
}

export interface ComfyUIJobDetail {
    jobId: string;
    rows: Array<{ label: string; value: string }>;
}

/** The `comfyui_jobs` list of an answer, or null when the answer carries none. */
export function comfyuiJobsOf(payload: unknown): ComfyUIJobRecord[] | null {
    const list = (payload as { comfyui_jobs?: unknown } | null)?.comfyui_jobs;
    if (!Array.isArray(list)) return null;
    return list.filter((row): row is ComfyUIJobRecord =>
        !!row && typeof row === 'object' && typeof (row as ComfyUIJobRecord).job_id === 'string');
}

const ENDED = ['done', 'failed', 'cancelled'];

/** What a row opens to: the job's record, one labelled line each, saying "not yet" where DPC has
 *  nothing (no prompt id, no progress) and nothing where a field does not apply. */
export function comfyuiJobDetail(job: ComfyUIJobRecord, nowMs: number): ComfyUIJobDetail {
    const rows: Array<{ label: string; value: string }> = [];
    const add = (label: string, value: string | null | undefined) => { if (value) rows.push({ label, value }); };
    const ended = ENDED.includes(job.state);
    const at = (s: number | null | undefined) => typeof s === 'number' && Number.isFinite(s)
        ? recentTimeOfSeconds(s, nowMs) : '';
    add('Workflow', (job.workflow_label || '').trim());
    add('Job', job.job_id);
    add('State', job.state_reason && !ended ? `${job.state} · ${job.state_reason}` : job.state);
    add('ComfyUI prompt', job.prompt_id || 'not assigned yet');
    add('Queued', at(job.created_at));
    add('Started', at(job.started_at) || 'not started');
    if (!ended) {
        const p = job.progress;
        // DPC does not watch ComfyUI's progress: only the last step an agent's comfyui_progress read is known.
        add('Last progress an agent read', p && Number.isFinite(p.step) ? `step ${p.step}${p.max > 0 ? `/${p.max}` : ''}` : 'none read yet');
    } else {
        add('Finished', at(job.finished_at));
        if (typeof job.duration_s === 'number' && Number.isFinite(job.duration_s)) add('Duration', formatWait(job.duration_s));
        if (job.failed_node_id || job.failed_node_type) {
            add('Failed node', `${job.failed_node_id || '?'} (${job.failed_node_type || '?'})`);
        }
        const what = job.exception_message
            ? (job.exception_type ? `${job.exception_type}: ${job.exception_message}` : job.exception_message)
            : job.error;
        add('Error', what);
    }
    return { jobId: job.job_id, rows };
}

interface ComfyUICancelRow { job_id?: string; reason?: string; message?: string }

/** What the card queue says after `cancel_comfyui_job` about the jobs it did not cancel; '' when
 *  every job named was cancelled. */
export function comfyuiCancelRefusal(answer: unknown): string {
    const rows = (answer as { not_cancelled?: ComfyUICancelRow[] } | null)?.not_cancelled;
    if (!Array.isArray(rows) || rows.length === 0) return '';
    const words = (r: ComfyUICancelRow): string => {
        switch (r.reason) {
            case 'finished': return 'it had already finished';
            case 'stopping': return 'the stop was sent and ComfyUI has not ended it yet';
            case 'cannot_stop': return r.message || 'ComfyUI cannot stop only this render';
            case 'unknown': return 'DPC no longer has this job';
            case 'in_comfyui': return 'it is already in ComfyUI; Stop ComfyUI stops it';
            default: return r.reason || 'not cancelled';
        }
    };
    return rows.map((r) => `${r.job_id || 'A job'} was not cancelled: ${words(r)}.`).join(' ');
}

/** What an agent's NOW line adds when its turn waits for the card: its place in the line and what it
 *  stands behind; empty when the snapshot has no request of that agent (an older backend, or the
 *  wait ended since the turn's last update). */
export function cardWaitNote(snap: CardLeaseSnapshot | null | undefined, agentId: string): string {
    const mine = snap?.waiters.find((w) => w.agent_id === agentId);
    if (!snap || !mine) return '';
    const behind = mine.waits_for[0] ?? snap.holders[0]?.display ?? '';
    return `${ordinal(mine.position)} in line for the card${behind ? `, behind ${behind}` : ''}`;
}
