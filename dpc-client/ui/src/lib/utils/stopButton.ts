import type { ActionEventKind } from './actionLog';

export type StopState = 'idle' | 'stopping' | 'killing' | 'miss' | 'error';

export const STOP_DEBOUNCE_MS = 1000;

export const KILL_TITLE =
    'Stop is pending. Kill ends it now, with no summary: the model call, every process '
    + "this turn started and the agent's browser.";

export type StopDecision = 'stop' | 'ignore_repeat' | 'ignore_debounce' | 'ignore';
export type KillDecision = 'kill' | 'ignore_repeat' | 'ignore_debounce' | 'ignore';

/** Whether a round change should reset the Stop/Kill button state back to idle. */
export function shouldResetStopStateOnRoundChange(
    prevRound: number,
    nextRound: number,
    state: StopState,
): boolean {
    if (nextRound < prevRound) return true;
    return nextRound !== prevRound && (state === 'miss' || state === 'error');
}

/** Whether the separate Kill button should be shown beside Stop. */
export function showKillButton(state: StopState): boolean {
    return state === 'stopping' || state === 'killing';
}

export function stopPressDecision(
    state: StopState,
    lastPressedAt: number | null,
    now: number,
    kind: ActionEventKind,
): StopDecision {
    if (kind === 'keyboard repeat') return 'ignore_repeat';
    if (state === 'stopping' || state === 'killing') return 'ignore';
    if (lastPressedAt !== null && now - lastPressedAt < STOP_DEBOUNCE_MS) return 'ignore_debounce';
    return 'stop';
}

export function killPressDecision(
    state: StopState,
    stopPressedAt: number | null,
    now: number,
    kind: ActionEventKind,
): KillDecision {
    if (kind === 'keyboard repeat') return 'ignore_repeat';
    if (state !== 'stopping') return 'ignore';
    if (stopPressedAt !== null && now - stopPressedAt < STOP_DEBOUNCE_MS) return 'ignore_debounce';
    return 'kill';
}

export function stopButtonLabel(state: StopState): string {
    switch (state) {
        case 'stopping':
        case 'killing':
            return 'Stopping…';
        case 'miss':
            return 'No active loop';
        default:
            return 'Stop';
    }
}

export function stopButtonTitle(state: StopState, note: string): string {
    return note || 'Stop agent';
}

export function stopButtonDisabled(state: StopState): boolean {
    return state === 'stopping' || state === 'killing';
}

export function killButtonLabel(state: StopState): string {
    return state === 'killing' ? 'Killing…' : 'Kill';
}

export function killButtonTitle(state: StopState, armed: boolean): string {
    if (state === 'killing') return 'Killing…';
    if (!armed) return 'Wait 1 s after Stop before Kill is enabled';
    return KILL_TITLE;
}

export function killButtonDisabled(state: StopState, armed: boolean): boolean {
    return state !== 'stopping' || !armed;
}
