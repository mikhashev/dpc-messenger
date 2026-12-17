import { describe, it, expect } from 'vitest';
import { get } from 'svelte/store';
import {
    CARD_STALE_AFTER_MS,
    COMFYUI_HOLDER,
    cardLeaseView,
    comfyuiCancelRefusal,
    comfyuiJobDetail,
    comfyuiJobIdIn,
    comfyuiJobsOf,
    comfyuiWaitingLines,
    comfyuiWaitingOf,
    type ComfyUIJobRecord,
    type ComfyUIWaitingJob,
    cardStaleWords,
    cardWaitNote,
    clockOfSeconds,
    estimateWords,
    newerSnapshot,
    recentTimeOfSeconds,
    type CardHolder,
    type CardLeaseSnapshot,
    type CardWaiter,
} from './cardLease';
import { buildAgentMap } from './agentMap';
import { applyTurnSnapshot, type AgentTurnStates } from './agentTurnNotice';
import {
    cardLease,
    cardLeaseFreshAt,
    comfyuiJobs,
    comfyuiWaiting,
    forgetCardLease,
    onCardLeaseUpdated,
    onComfyUIWaiting,
} from '../services/cardLease';
import mapSrc from '../components/AgentMap.svelte?raw';
import coreSrc from '../coreService.ts?raw';

const NOW_S = 1_800_000_000;
const NOW = NOW_S * 1000;

function holder(over: Partial<CardHolder> = {}): CardHolder {
    return {
        client: 'whisper:turbo', display: 'Whisper (turbo)', kind: 'transcription', engine: 'whisper',
        state: 'running', busy: true, purpose: 'dictation', agent_id: null, conversation_id: null,
        since: NOW_S - 68, eta_s: null, beside: null, ...over,
    };
}

function waiter(over: Partial<CardWaiter> = {}): CardWaiter {
    return {
        position: 1, client: 'music:yue2', display: 'yue2.cpp', kind: 'music', purpose: 'music job J1',
        agent_id: null, conversation_id: null, since: NOW_S - 41, give_up_at: null, until_cancelled: false,
        wait_s: null, wait_known: false, wait_upper_bound: false, waits_for: ['Whisper (turbo) (dictation)'],
        where: 'busy_holder', for_a_peer: false, ...over,
    };
}

function snap(over: Partial<CardLeaseSnapshot> = {}): CardLeaseSnapshot {
    const h = holder();
    return {
        schema: 'card_lease/1', updated_at: NOW_S, backend_pid: 1, free: false, closed: null, holder: h,
        holders: [h], waiters: [], recent: [], ...over,
    };
}

describe('estimateWords', () => {
    it('is unknown unless the lease knew, and never 0', () => {
        expect(estimateWords({ wait_s: null, wait_known: false, wait_upper_bound: false })).toBe('unknown');
        expect(estimateWords({ wait_s: 0, wait_known: false, wait_upper_bound: false })).toBe('unknown');
        expect(estimateWords({ wait_s: null, wait_known: true, wait_upper_bound: false })).toBe('unknown');
    });
    it('says about for a figure and at most for a declared bound', () => {
        expect(estimateWords({ wait_s: 20, wait_known: true, wait_upper_bound: false })).toBe('about 20 s');
        expect(estimateWords({ wait_s: 125, wait_known: true, wait_upper_bound: true })).toBe('at most 2 min 5 s');
    });
});

describe('cardLeaseView', () => {
    it('is null until a snapshot has come', () => {
        expect(cardLeaseView(null, NOW)).toBeNull();
    });

    it('says Free when nobody holds the card', () => {
        const view = cardLeaseView(snap({ free: true, holder: null, holders: [] }), NOW)!;
        expect(view.headline).toBe('Free');
        expect(view.free).toBe(true);
        expect(view.holders).toEqual([]);
    });

    it('names the holder, what it does, for which agent and since when', () => {
        const view = cardLeaseView(snap({ holders: [holder({ agent_id: 'agent_ark' })] }), NOW, (id) => (id === 'agent_ark' ? 'Ark' : id))!;
        expect(view.headline).toBe('Held by Whisper (turbo)');
        expect(view.holders[0]).toMatchObject({
            name: 'Whisper (turbo)', purpose: 'dictation · for Ark', state: 'running', busy: true,
            since: `since ${clockOfSeconds(NOW_S - 68)} · 1 min 8 s`,
        });
    });

    it('calls an idle holder idle and omits since when grant time is null', () => {
        const engine = holder({ client: 'qwen27', display: "llama-server 'qwen27'", kind: 'inference',
            busy: false, purpose: 'idle', since: null });
        const view = cardLeaseView(snap({ holders: [engine] }), NOW)!;
        expect(view.holders[0].purpose).toBe('idle');
        expect(view.holders[0].since).toBe('');
        expect(cardLeaseView(snap({ holders: [holder({ busy: false, purpose: null })] }), NOW)!.holders[0].purpose).toBe('idle');
    });

    it('lists the waiters in the order sent, with position, purpose, estimate and what each waits for', () => {
        const view = cardLeaseView(snap({
            waiters: [
                waiter({ wait_s: 20, wait_known: true }),
                waiter({ position: 2, client: 'qwen27', display: 'qwen27', kind: 'inference', purpose: 'a model call',
                    agent_id: 'agent_x', until_cancelled: true, since: NOW_S - 5,
                    waits_for: ['Whisper (turbo)', 'yue2.cpp'] }),
            ],
        }), NOW, (id) => (id === 'agent_x' ? 'Iris' : id))!;
        expect(view.headline).toBe('Held by Whisper (turbo) · 2 waiting');
        expect(view.waiters.map((w) => [w.position, w.name, w.purpose, w.waited, w.estimate, w.waitsFor, w.note])).toEqual([
            [1, 'yue2.cpp', 'music job J1', 'waiting 41 s', 'about 20 s', 'waits for Whisper (turbo) (dictation)', ''],
            [2, 'qwen27', 'a model call · for Iris', 'waiting 5 s', 'unknown', 'waits for Whisper (turbo), yue2.cpp', 'until cancelled'],
        ]);
    });

    it("marks a peer's request", () => {
        const view = cardLeaseView(snap({ waiters: [waiter({ for_a_peer: true })] }), NOW)!;
        expect(view.waiters[0].note).toBe("a peer's request");
    });

    it('lists the record newest first, in words', () => {
        const view = cardLeaseView(snap({
            recent: [
                { at: NOW_S - 200, event: 'granted', client: 'whisper:turbo', display: 'Whisper (turbo)', purpose: 'dictation', waited_s: 3 },
                { at: NOW_S - 120, event: 'released', client: 'whisper:turbo', display: 'Whisper (turbo)', purpose: 'dictation',
                    why: 'yield for music:yue2', held_s: 80 },
                { at: NOW_S - 90, event: 'left_the_line', client: 'music:yue2', display: 'yue2.cpp', purpose: 'music job J0', why: 'cancelled', waited_s: 30 },
            ],
        }), NOW)!;
        expect(view.recent.map((r) => r.text)).toEqual([
            'yue2.cpp (music job J0) left the line · waited 30 s · cancelled',
            'Whisper (turbo) (dictation) let go · held 1 min 20 s · yield for music:yue2',
            'Whisper (turbo) (dictation) got the card · waited 3 s',
        ]);
    });

    it('carries the backend stopping', () => {
        expect(cardLeaseView(snap({ closed: 'the backend is stopping' }), NOW)!.closed).toBe('the backend is stopping');
    });
});

describe('newerSnapshot', () => {
    it('keeps the newest by its own clock and ignores a payload that is not a snapshot', () => {
        const a = snap({ updated_at: 10 });
        const b = snap({ updated_at: 20 });
        expect(newerSnapshot(a, b)).toBe(b);
        expect(newerSnapshot(b, a)).toBe(b);
        expect(newerSnapshot(a, null)).toBe(a);
        expect(newerSnapshot(a, { nonsense: true })).toBe(a);
        expect(newerSnapshot(null, b)).toBe(b);
    });

    it('the store takes a pushed snapshot and not an older one after it', () => {
        cardLease.set(null);
        onCardLeaseUpdated(snap({ updated_at: 20 }));
        onCardLeaseUpdated(snap({ updated_at: 10, free: true }));
        expect(get(cardLease)!.updated_at).toBe(20);
        cardLease.set(null);
    });
});

describe('cardWaitNote and the agent NOW line', () => {
    const waiting = snap({
        waiters: [waiter({ position: 2, agent_id: 'agent_ark', waits_for: ['Whisper (turbo) (dictation)'] })],
    });

    it('gives an agent its place and what it stands behind', () => {
        expect(cardWaitNote(waiting, 'agent_ark')).toBe('2nd in line for the card, behind Whisper (turbo) (dictation)');
        expect(cardWaitNote(waiting, 'agent_other')).toBe('');
        expect(cardWaitNote(null, 'agent_ark')).toBe('');
    });

    it('names the holder when the waiter lists nothing it waits for', () => {
        const s = snap({ waiters: [waiter({ agent_id: 'agent_ark', waits_for: [] })] });
        expect(cardWaitNote(s, 'agent_ark')).toBe('1st in line for the card, behind Whisper (turbo)');
    });

    it('is on the NOW detail of a turn that waits for the card, and only then', () => {
        const turn = { conversation_id: 'group-a', conversation_title: 'DPC Project', started_at: new Date(NOW - 60000).toISOString(),
            round: 2, provider_alias: 'qwen27', tool: null };
        const states = (reason: string | null): AgentTurnStates => applyTurnSnapshot({}, {
            agent_id: 'agent_ark', turn: { ...turn, wait_reason: reason } as any, waiting: [], ts: NOW,
        } as any, NOW);
        const build = (reason: string | null, card: CardLeaseSnapshot | null) => buildAgentMap({
            agents: [{ agent_id: 'agent_ark', name: 'Ark' }], turns: states(reason), listing: null,
            names: { groups: new Map(), peers: [] }, nowMs: NOW, card,
        }).agents[0];

        const waitingForCard = build('card_queue', waiting);
        expect(waitingForCard.nowLine).toBe('Waiting for the card in DPC Project');
        expect(waitingForCard.nowDetail).toContain('qwen27 waits in the queue');
        expect(waitingForCard.nowDetail).toContain('2nd in line for the card, behind Whisper (turbo) (dictation)');
        expect(build('card_queue', null).nowDetail).not.toContain('in line for the card');
        expect(build('model_call', waiting).nowDetail).not.toContain('in line for the card');
    });
});

describe('the wiring', () => {
    it('the map reads the command, shows the block under the memory bars and passes the queue to the NOW line', () => {
        expect(mapSrc).toContain("sendCommand('get_card_lease_status'");
        expect(mapSrc).toContain('card: $cardLease');
        expect(mapSrc).toContain('cardLeaseView(');
        expect(mapSrc.indexOf('class="card-block"')).toBeGreaterThan(mapSrc.indexOf('class="memory"'));
        expect(mapSrc.indexOf('class="card-block"')).toBeLessThan(mapSrc.indexOf('class="map-columns"'));
    });

    it('the core service stores the pushed event', () => {
        expect(coreSrc).toContain('message.event === "card_lease_updated"');
        expect(coreSrc).toContain('onCardLeaseUpdated(message.payload)');
    });
});

describe('a stale card block (follow-up 14, Zcode #176)', () => {
    it('says nothing while snapshots keep coming', () => {
        expect(cardStaleWords(NOW - 5_000, NOW)).toBe('');
        expect(cardStaleWords(NOW - CARD_STALE_AFTER_MS, NOW)).toBe('');
        expect(cardLeaseView(snap(), NOW, undefined, NOW - 4_000)?.stale).toBe('');
    });
    it('says stale with the age after 15 s without a fresh snapshot', () => {
        expect(CARD_STALE_AFTER_MS).toBe(15_000);
        expect(cardStaleWords(NOW - 40_000, NOW)).toBe('stale (last update 40 s ago)');
        expect(cardLeaseView(snap(), NOW, undefined, NOW - 16_000)?.stale).toBe('stale (last update 16 s ago)');
    });
    it('says nothing when no arrival time is known', () => {
        expect(cardStaleWords(null, NOW)).toBe('');
        expect(cardLeaseView(snap(), NOW)?.stale).toBe('');
    });
    it('a snapshot read or pushed marks the time; a failed read or a broken payload does not', () => {
        forgetCardLease();
        onCardLeaseUpdated({ status: 'error', message: 'down' }, NOW);
        expect(get(cardLeaseFreshAt)).toBeNull();
        onCardLeaseUpdated(snap({ updated_at: 30 }), NOW - 20_000);
        expect(get(cardLeaseFreshAt)).toBe(NOW - 20_000);
        // An unchanged snapshot is still a fresh one: the backend answered.
        onCardLeaseUpdated(snap({ updated_at: 30 }), NOW);
        expect(get(cardLeaseFreshAt)).toBe(NOW);
        forgetCardLease();
        expect(get(cardLeaseFreshAt)).toBeNull();
    });
});

describe('CARD QUEUE controls, plain status, peer/chat attribution, and Earlier date (p. 4)', () => {
    it('shows plain stateLabel without idle + running together and resolves chat + peer names across sections', () => {
        const engine = holder({
            client: 'qwen27', display: "llama-server 'qwen27'", kind: 'inference', state: 'running', busy: false,
            purpose: 'idle', agent_id: 'agent_ark', conversation_id: 'group-1', peer_id: 'peer-42', since: NOW_S - 12,
        });
        const waitingPeer = waiter({
            client: 'whisper:turbo', display: 'Whisper (turbo)', kind: 'transcription', purpose: 'peer transcription',
            agent_id: 'agent_ark', conversation_id: 'group-1', peer_id: 'peer-42', arrival: 77, where: 'lease_line',
            for_a_peer: true,
        });
        const oldAt = NOW_S - 2 * 86400;
        const view = cardLeaseView(
            snap({
                holders: [engine],
                waiters: [waitingPeer],
                recent: [
                    {
                        at: oldAt, event: 'released', client: 'qwen27', display: "llama-server 'qwen27'",
                        purpose: 'chat turn', agent_id: 'agent_ark', conversation_id: 'group-1',
                        peer_id: 'peer-42', why: 'ui_stop', held_s: 45,
                    },
                ],
            }),
            NOW,
            (id) => (id === 'agent_ark' ? 'Ark' : id),
            null,
            (id) => (id === 'group-1' ? 'DPC Project' : id),
        )!;

        expect(view.holders[0]).toMatchObject({
            stateLabel: 'idle',
            stopLabel: 'Stop engine',
            stopCommand: 'stop_local_engine',
        });
        expect(view.holders[0].purpose).toContain('for Ark');
        expect(view.holders[0].purpose).toContain('in DPC Project');
        expect(view.holders[0].purpose).toContain('peer peer-42');

        expect(view.waiters[0]).toMatchObject({
            where: 'lease_line',
            client: 'whisper:turbo',
            arrival: 77,
            canTakeOut: true,
        });
        expect(view.waiters[0].purpose).toContain('for Ark');
        expect(view.waiters[0].purpose).toContain('in DPC Project');
        expect(view.waiters[0].purpose).toContain('peer peer-42');

        expect(view.recent[0].at).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
        expect(view.recent[0].at).toBe(recentTimeOfSeconds(oldAt, NOW));
        expect(view.recent[0].text).toContain('for Ark');
        expect(view.recent[0].text).toContain('in DPC Project');
        expect(view.recent[0].text).toContain('peer peer-42');
    });

    it('routes music holders to stop_music_engine and disables Take out when arrival is absent', () => {
        const musicHolder = holder({
            client: 'music:yue2', display: 'yue2.cpp', kind: 'music', engine: 'yue2.cpp', busy: true,
        });
        const unkeyed = waiter({
            client: 'qwen27', display: 'qwen27', kind: 'inference', where: 'card_queue', arrival: null,
        });
        const view = cardLeaseView(snap({ holders: [musicHolder], waiters: [unkeyed] }), NOW)!;
        expect(view.holders[0]).toMatchObject({
            stopLabel: 'Stop yue2.cpp',
            stopCommand: 'stop_music_engine',
            musicEngine: 'yue2',
            warnMemory: true,
        });
        expect(view.waiters[0].canTakeOut).toBe(false);
    });

    it('wires AgentMap.svelte CARD QUEUE heading, Now/Waiting/Earlier blocks, controls, and logAction', () => {
        expect(mapSrc).toContain('CARD QUEUE');
        expect(mapSrc).toContain('Now');
        expect(mapSrc).toContain('Waiting');
        expect(mapSrc).toContain('Earlier:');
        expect(mapSrc).toContain("sendCommand('stop_local_engine'");
        expect(mapSrc).toContain("sendCommand('stop_music_engine'");
        expect(mapSrc).toContain("sendCommand('take_out_of_card_queue'");
        expect(mapSrc).toContain("logAction('card_stop_holder'");
        expect(mapSrc).toContain("logAction('card_take_out'");
    });
});

describe('empty Waiting line in CARD QUEUE', () => {
    it('shows Waiting: nobody when the queue is empty and a holder exists', () => {
        const view = cardLeaseView(snap({ holders: [holder()], waiters: [], recent: [] }), NOW)!;
        expect(view.waiters).toHaveLength(0);
        expect(view.emptyWaitersLine).toBe('Waiting: nobody');
    });

    it('shows Waiting: nobody when the card is free but has a recent entry', () => {
        const view = cardLeaseView(snap({
            free: true,
            holder: null,
            holders: [],
            waiters: [],
            recent: [{ at: NOW_S - 60, event: 'released', client: 'whisper:turbo', display: 'Whisper (turbo)', purpose: 'dictation' }],
        }), NOW)!;
        expect(view.waiters).toHaveLength(0);
        expect(view.emptyWaitersLine).toBe('Waiting: nobody');
    });

    it('shows neither line nor waiters on a completely empty unused card', () => {
        const view = cardLeaseView(snap({ free: true, holder: null, holders: [], waiters: [], recent: [] }), NOW)!;
        expect(view.waiters).toHaveLength(0);
        expect(view.emptyWaitersLine).toBe('');
    });

    it('shows the waiters block and not the empty line when someone waits', () => {
        const view = cardLeaseView(snap({ waiters: [waiter()] }), NOW)!;
        expect(view.waiters).toHaveLength(1);
        expect(view.emptyWaitersLine).toBe('');
    });

    it('hides Waiting: nobody when closed, while keeping any draining waiters visible', () => {
        const emptyClosed = cardLeaseView(snap({
            holders: [holder()], waiters: [], closed: 'the backend is stopping',
        }), NOW)!;
        expect(emptyClosed.waiters).toHaveLength(0);
        expect(emptyClosed.emptyWaitersLine).toBe('');

        const waitingClosed = cardLeaseView(snap({
            holders: [holder()], waiters: [waiter()], closed: 'the backend is stopping',
        }), NOW)!;
        expect(waitingClosed.waiters).toHaveLength(1);
        expect(waitingClosed.emptyWaitersLine).toBe('');
    });

    it('wires AgentMap.svelte to keep waiters unchanged and render card.emptyWaitersLine when empty', () => {
        expect(mapSrc).toContain('{#if card.waiters.length > 0}');
        expect(mapSrc).not.toContain('!card.closed && card.waiters.length > 0');
        expect(mapSrc).toContain('{:else if card.emptyWaitersLine}');
        expect(mapSrc).toContain('{card.emptyWaitersLine}');
    });
});

describe('ComfyUI holder stop warning and force option', () => {
    it('warns of lost render progress on a busy external ComfyUI holder while preserving queue notice', () => {
        const busyComfy = holder({
            client: 'external:comfyui-local', display: 'ComfyUI', kind: 'external', engine: 'comfyui', busy: true,
        });
        const outsideComfy = holder({
            client: 'external:comfyui-local', display: 'ComfyUI', kind: 'external', engine: 'comfyui', busy: true,
            purpose: '1 job not queued through DPC', uses: ['1 job not queued through DPC'],
        });
        const outsidePurposeOnly = holder({
            client: 'external:comfyui-local', display: 'ComfyUI', kind: 'external', engine: 'comfyui', busy: true,
            purpose: '2 jobs not queued through DPC',
        });
        const idleComfy = holder({
            client: 'external:comfyui-local', display: 'ComfyUI', kind: 'external', engine: 'comfyui', busy: false,
        });
        const musicBusy = holder({
            client: 'music:yue2', display: 'yue2.cpp', kind: 'music', engine: 'yue2.cpp', busy: true,
        });

        const busyView = cardLeaseView(snap({ holders: [busyComfy] }), NOW)!;
        expect(busyView.holders[0].warnMemory).toBe(true);
        expect(busyView.holders[0].warnText).toContain('interrupts the running ComfyUI render');
        expect(busyView.holders[0].warnText).toContain('work in progress is lost');
        expect(busyView.holders[0].warnText).toContain('queued renders stay queued');
        expect(busyView.holders[0].warnText).toContain('will start next');

        for (const ext of [outsideComfy, outsidePurposeOnly]) {
            const outsideView = cardLeaseView(snap({ holders: [ext] }), NOW)!;
            expect(outsideView.holders[0].warnMemory).toBe(true);
            expect(outsideView.holders[0].warnText).toContain('DPC cannot stop outside renders');
            expect(outsideView.holders[0].warnText).not.toContain('interrupts the running ComfyUI render');
        }

        const idleView = cardLeaseView(snap({ holders: [idleComfy] }), NOW)!;
        expect(idleView.holders[0].warnMemory).toBe(true);
        expect(idleView.holders[0].warnText).toContain('outside DPC');

        const musicView = cardLeaseView(snap({ holders: [musicBusy] }), NOW)!;
        expect(musicView.holders[0].warnText).toContain('busy music jobs will be cancelled');
    });

    it('wires AgentMap.svelte to pass force: h.busy for external holders and render h.warnText', () => {
        expect(mapSrc).toContain("h.kind === 'external' ? { alias: h.client, force: h.busy } : { alias: h.client }");
        expect(mapSrc).toContain('{h.warnText}');
    });
});

describe("DPC's queued ComfyUI jobs under the ComfyUI holder row", () => {
    function job(over: Partial<ComfyUIWaitingJob> = {}): ComfyUIWaitingJob {
        return {
            position: 1, job_id: 'comfy_aaaaaaaaaaaa', workflow_label: 'v4_S4.json', agent_id: 'agent_forge',
            conversation_id: 'group-1', state_reason: 'waiting for the card: ComfyUI hold it', created_at: NOW_S - 125,
            ...over,
        };
    }
    const agentName = (id: string) => (id === 'agent_forge' ? 'Forge' : id);
    const chatName = (id: string) => (id === 'group-1' ? 'AI Studio' : id);

    it('names a job by its workflow label, keeps its id, says for whom, where, since when and why', () => {
        const [line] = comfyuiWaitingLines([job()], NOW, agentName, chatName);
        expect(line).toMatchObject({
            jobId: 'comfy_aaaaaaaaaaaa', position: 1, name: 'v4_S4.json',
            purpose: 'comfy_aaaaaaaaaaaa · for Forge · in AI Studio',
            waited: 'queued 2 min 5 s', note: 'waiting for the card: ComfyUI hold it',
        });
    });

    it('falls back to the job id with no label, and says nothing it does not know', () => {
        for (const label of ['', '   ']) {
            const [line] = comfyuiWaitingLines(
                [job({ workflow_label: label, agent_id: null, conversation_id: null, state_reason: null })], NOW);
            expect(line.name).toBe('comfy_aaaaaaaaaaaa');
            expect(line.purpose).toBe('');
            expect(line.note).toBe('');
        }
        const [noTime] = comfyuiWaitingLines([job({ created_at: Number.NaN })], NOW);
        expect(noTime.waited).toBe('');
        expect(comfyuiWaitingLines(null, NOW)).toEqual([]);
    });

    it('keys two rows of one id apart and keeps the order sent', () => {
        const lines = comfyuiWaitingLines([job({ position: 1 }), job({ position: 2, job_id: 'comfy_bbbbbbbbbbbb' })], NOW);
        expect(lines.map((l) => l.position)).toEqual([1, 2]);
        expect(new Set(lines.map((l) => l.key)).size).toBe(2);
    });

    it('takes the list from a read or a cancel answer and never from a pushed snapshot', () => {
        forgetCardLease();
        expect(comfyuiWaitingOf(snap())).toBeNull();
        expect(comfyuiWaitingOf({ comfyui_waiting: [job(), { nope: 1 }, null] })).toEqual([job()]);
        onCardLeaseUpdated({ status: 'success', ...snap({ updated_at: 10 }), comfyui_waiting: [job()] }, NOW);
        expect(get(comfyuiWaiting)).toEqual([job()]);
        onCardLeaseUpdated(snap({ updated_at: 20 }), NOW);
        expect(get(comfyuiWaiting)).toEqual([job()]);
        onComfyUIWaiting({ status: 'success', cancelled: [{ job_id: 'comfy_aaaaaaaaaaaa' }], comfyui_waiting: [] });
        expect(get(comfyuiWaiting)).toEqual([]);
        onComfyUIWaiting({ status: 'error', message: 'down' });
        expect(get(comfyuiWaiting)).toEqual([]);
        forgetCardLease();
    });

    it('says which jobs a cancel did not take out, and why', () => {
        expect(comfyuiCancelRefusal({ status: 'success', cancelled: [{ job_id: 'x' }], not_cancelled: [] })).toBe('');
        expect(comfyuiCancelRefusal(null)).toBe('');
        expect(comfyuiCancelRefusal({ not_cancelled: [
            { job_id: 'comfy_a', reason: 'finished' },
            { job_id: 'comfy_b', reason: 'cannot_stop', message: 'ComfyUI 0.3.50 is too old' },
        ] })).toBe('comfy_a was not cancelled: it had already finished. comfy_b was not cancelled: ComfyUI 0.3.50 is too old.');
    });

    it('wires AgentMap.svelte: the list under the ComfyUI holder, a Cancel per job, Cancel all queued armed first', () => {
        expect(COMFYUI_HOLDER).toBe('external:comfyui-local');
        expect(mapSrc).toContain("sendCommand('cancel_comfyui_job', line ? { job_id: line.jobId } : { all_queued: true })");
        expect(mapSrc).toContain('{#if h.client === COMFYUI_HOLDER && comfyWaiting.length > 0}');
        expect(mapSrc).toContain('{#if !comfyUnderHolder && comfyWaiting.length > 0}');
        expect(mapSrc).toContain('Cancel all queued');
        expect(mapSrc).toContain('Confirm Cancel all queued');
        expect(mapSrc).toContain("logAction(line ? 'card_comfyui_cancel' : 'card_comfyui_cancel_all'");
        expect(mapSrc).toContain("logAction('card_comfyui_cancel_all', COMFYUI_HOLDER, event, 'arm')");
        expect(mapSrc).toContain('onComfyUIWaiting(r)');
        expect(mapSrc.indexOf('{#snippet comfyQueue()}')).toBeLessThan(mapSrc.indexOf('class="card-block"'));
    });
});

describe('an armed "Cancel all queued" (Anti\'s review)', () => {
  it('is disarmed when the list empties or the map closes, so a later list needs two presses again', () => {
    const effect = mapSrc.match(/\$effect\(\(\) => \{\s*if \(([^)]*\)?[^)]*)\) comfyCancelAllArmed = false;/);
    expect(effect, 'the disarming effect is in AgentMap.svelte').not.toBeNull();
    expect(effect![1]).toContain('!active');
    expect(effect![1]).toContain('comfyWaiting.length === 0');
  });
});

describe("a ComfyUI job's row in the card queue: who, where, and its record", () => {
    const agentName = (id: string) => (id === 'agent_forge' ? 'Forge' : id);
    const chatName = (id: string) => (id === 'group-1' ? 'AI Studio' : id);
    const ID = 'comfy_aaaaaaaaaaaa';

    function record(over: Partial<ComfyUIJobRecord> = {}): ComfyUIJobRecord {
        return {
            job_id: ID, workflow_label: 'v4_S4.json', state: 'running', state_reason: null,
            agent_id: 'agent_forge', conversation_id: 'group-1', prompt_id: 'pid-1',
            created_at: NOW_S - 300, started_at: NOW_S - 120, finished_at: null, duration_s: null,
            failed_node_id: null, failed_node_type: null, exception_type: null, exception_message: null,
            error: null, progress: null, ...over,
        };
    }
    function comfy(over: Partial<CardHolder> = {}): CardHolder {
        const purpose = `comfyui job ${ID} · v4_S4.json`;
        return holder({ client: COMFYUI_HOLDER, display: 'ComfyUI', kind: 'external', engine: 'comfyui',
            purpose, uses: [purpose], agent_id: 'agent_forge', conversation_id: 'group-1', ...over });
    }

    it('reads "for <agent> in <chat>" after the job and its workflow', () => {
        const view = cardLeaseView(snap({ holders: [comfy()] }), NOW, agentName, null, chatName, [record()])!;
        expect(view.holders[0].purpose).toBe(`comfyui job ${ID} · v4_S4.json · for Forge · in AI Studio`);
        expect(view.holders[0].details?.jobId).toBe(ID);
    });

    it('names no agent for a job with none, and keeps the workflow', () => {
        const view = cardLeaseView(snap({ holders: [comfy({ agent_id: null, conversation_id: null })] }), NOW,
            agentName, null, chatName, [record({ agent_id: null, conversation_id: null })])!;
        expect(view.holders[0].purpose).toBe(`comfyui job ${ID} · v4_S4.json`);
        // Neighbour: a holder that is no ComfyUI job of DPC's is not called anyone's job.
        const other = cardLeaseView(snap({ holders: [holder()] }), NOW)!;
        expect(other.holders[0].purpose).toBe('dictation');
        expect(other.holders[0].details).toBeNull();
        const outside = comfy({ purpose: '2 ComfyUI jobs not queued through DPC', uses: ['2 ComfyUI jobs not queued through DPC'],
            agent_id: null, conversation_id: null });
        const o = cardLeaseView(snap({ holders: [outside] }), NOW)!;
        expect(o.holders[0].purpose).toBe('2 ComfyUI jobs not queued through DPC');
    });

    it('opens an Earlier entry onto the job record, and says who started it', () => {
        const entry = { at: NOW_S - 10, event: 'released', client: COMFYUI_HOLDER, display: 'ComfyUI',
            purpose: `comfyui job ${ID} · v4_S4.json`, agent_id: 'agent_forge', conversation_id: 'group-1', held_s: 20 };
        const view = cardLeaseView(snap({ recent: [entry] }), NOW, agentName, null, chatName,
            [record({ state: 'done', finished_at: NOW_S - 10, duration_s: 20 })])!;
        expect(view.recent[0].text).toContain('for Forge · in AI Studio');
        expect(view.recent[0].details?.rows.find((r) => r.label === 'Duration')?.value).toBe('20 s');
        // The record is gone (DPC keeps the last few): the entry reads as before, with no details.
        const gone = cardLeaseView(snap({ recent: [{ ...entry, agent_id: undefined, conversation_id: undefined }] }), NOW,
            agentName, null, chatName, [])!;
        expect(gone.recent[0].details).toBeNull();
        expect(gone.recent[0].text).not.toContain('for ');
    });

    it('keeps the key of an Earlier entry when a newer one arrives, and keeps same-second entries apart', () => {
        const mk = (at: number, event: string) => ({ at, event, client: COMFYUI_HOLDER, display: 'ComfyUI',
            purpose: `comfyui job ${ID} · v4_S4.json` });
        const old = [mk(NOW_S - 30, 'granted'), mk(NOW_S - 20, 'released'), mk(NOW_S - 20, 'released')];
        const before = cardLeaseView(snap({ recent: old }), NOW)!.recent.map((r) => r.key);
        expect(new Set(before).size).toBe(3);
        const after = cardLeaseView(snap({ recent: [...old, mk(NOW_S - 5, 'granted')] }), NOW)!.recent.map((r) => r.key);
        expect(new Set(after).size).toBe(4);
        // Newest first: the three older entries keep their keys, one place further down.
        expect(after.slice(1)).toEqual(before);
        // Neighbour: two entries that differ only in the event stay apart too.
        const apart = cardLeaseView(snap({ recent: [mk(NOW_S - 9, 'granted'), mk(NOW_S - 9, 'released')] }), NOW)!
            .recent.map((r) => r.key);
        expect(new Set(apart).size).toBe(2);
    });

    it('formats a running job with no progress yet, and with progress', () => {
        const none = comfyuiJobDetail(record(), NOW);
        expect(none.rows.map((r) => r.label)).toEqual(
            ['Workflow', 'Job', 'State', 'ComfyUI prompt', 'Queued', 'Started', 'Last progress an agent read']);
        expect(none.rows.find((r) => r.label === 'Last progress an agent read')?.value).toBe('none read yet');
        expect(none.rows.find((r) => r.label === 'Started')?.value).toBe(recentTimeOfSeconds(NOW_S - 120, NOW));
        const some = comfyuiJobDetail(record({ progress: { step: 7, max: 30 } }), NOW);
        expect(some.rows.find((r) => r.label === 'Last progress an agent read')?.value).toBe('step 7/30');
        const unknownMax = comfyuiJobDetail(record({ progress: { step: 7, max: 0 } }), NOW);
        expect(unknownMax.rows.find((r) => r.label === 'Last progress an agent read')?.value).toBe('step 7');
    });

    it('formats a failed job with duration, failed node and error; a job not started says so', () => {
        const failed = comfyuiJobDetail(record({
            state: 'failed', finished_at: NOW_S - 5, duration_s: 12.5, failed_node_id: '7', failed_node_type: 'KSampler',
            exception_type: 'OutOfMemoryError', exception_message: 'CUDA out of memory' }), NOW);
        const by = Object.fromEntries(failed.rows.map((r) => [r.label, r.value]));
        expect(by['Duration']).toBe('12 s');
        expect(by['Failed node']).toBe('7 (KSampler)');
        expect(by['Error']).toBe('OutOfMemoryError: CUDA out of memory');
        expect(by['Last progress an agent read']).toBeUndefined();
        const cancelled = comfyuiJobDetail(record({
            state: 'cancelled', started_at: null, prompt_id: null, finished_at: NOW_S - 1, error: 'Cancelled by the owner.' }), NOW);
        const c = Object.fromEntries(cancelled.rows.map((r) => [r.label, r.value]));
        expect(c['Started']).toBe('not started');
        expect(c['ComfyUI prompt']).toBe('not assigned yet');
        expect(c['Error']).toBe('Cancelled by the owner.');
        expect(c['Duration']).toBeUndefined();
        expect(c['Failed node']).toBeUndefined();
    });

    it('finds the job id in a lease purpose and nowhere else', () => {
        expect(comfyuiJobIdIn(`comfyui job ${ID} · x.json`)).toBe(ID);
        expect(comfyuiJobIdIn(`comfyui job ${ID}`)).toBe(ID);
        expect(comfyuiJobIdIn('music job J1')).toBeNull();
        expect(comfyuiJobIdIn(null)).toBeNull();
    });

    it('takes the records from a read only, and wires AgentMap.svelte to open them', () => {
        forgetCardLease();
        expect(comfyuiJobsOf(snap())).toBeNull();
        expect(comfyuiJobsOf({ comfyui_jobs: [record(), { nope: 1 }] })).toEqual([record()]);
        onCardLeaseUpdated({ status: 'success', ...snap({ updated_at: 10 }), comfyui_jobs: [record()] }, NOW);
        expect(get(comfyuiJobs)).toEqual([record()]);
        onCardLeaseUpdated(snap({ updated_at: 20 }), NOW);
        expect(get(comfyuiJobs)).toEqual([record()]);
        forgetCardLease();
        expect(get(comfyuiJobs)).toEqual([]);
        expect(mapSrc).toContain('$comfyuiJobs');
        expect(mapSrc).toContain('{#if h.details}');
        expect(mapSrc).toContain('{#if r.details}');
    });
});
