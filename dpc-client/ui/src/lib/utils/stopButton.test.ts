import { describe, it, expect } from 'vitest';
import {
    STOP_DEBOUNCE_MS,
    showKillButton,
    stopPressDecision,
    killPressDecision,
    stopButtonLabel,
    stopButtonTitle,
    stopButtonDisabled,
    killButtonLabel,
    killButtonTitle,
    killButtonDisabled,
    shouldResetStopStateOnRoundChange,
} from './stopButton';

describe('stop and separate kill button state machine', () => {
    it('idle shows Stop only; clicking asks for Stop without morphing to Kill', () => {
        expect(stopButtonLabel('idle')).toBe('Stop');
        expect(stopButtonDisabled('idle')).toBe(false);
        expect(showKillButton('idle')).toBe(false);
        expect(stopPressDecision('idle', null, 5000, 'pointer')).toBe('stop');
    });

    it('once stopping, Stop disables and a separate Kill button appears after 1 s debounce', () => {
        expect(stopButtonLabel('stopping')).toBe('Stopping…');
        expect(stopButtonDisabled('stopping')).toBe(true);
        expect(showKillButton('stopping')).toBe(true);
        expect(killButtonLabel('stopping')).toBe('Kill');
        expect(killButtonDisabled('stopping', false)).toBe(true);
        expect(killButtonDisabled('stopping', true)).toBe(false);
        expect(killButtonTitle('stopping', true)).toMatch(
            /the model call, every process this turn started and the agent's browser/,
        );

        // Within STOP_DEBOUNCE_MS (e.g. 0.45 s), Kill must be ignored; past STOP_DEBOUNCE_MS it triggers kill.
        expect(killPressDecision('stopping', 1000, 1450, 'pointer')).toBe('ignore_debounce');
        expect(killPressDecision('stopping', 1000, 1000 + STOP_DEBOUNCE_MS - 1, 'keyboard')).toBe('ignore_debounce');
        expect(killPressDecision('stopping', 1000, 1000 + STOP_DEBOUNCE_MS, 'pointer')).toBe('kill');
    });

    it('keyboard repeat is always ignored on both Stop and Kill', () => {
        expect(stopPressDecision('idle', null, 5000, 'keyboard repeat')).toBe('ignore_repeat');
        expect(killPressDecision('stopping', 1000, 3000, 'keyboard repeat')).toBe('ignore_repeat');
    });

    it('once killing, Stop and Kill stay disabled and further presses are ignored', () => {
        expect(stopButtonLabel('killing')).toBe('Stopping…');
        expect(killButtonLabel('killing')).toBe('Killing…');
        expect(killButtonDisabled('killing', true)).toBe(true);
        expect(stopPressDecision('killing', 1000, 5000, 'pointer')).toBe('ignore');
        expect(killPressDecision('killing', 1000, 5000, 'pointer')).toBe('ignore');
    });

    it('a miss or error allows pressing Stop again (subject to debounce)', () => {
        expect(stopPressDecision('miss', 1000, 1500, 'pointer')).toBe('ignore_debounce');
        expect(stopPressDecision('miss', 1000, 2100, 'pointer')).toBe('stop');
        expect(stopPressDecision('error', null, 2100, 'keyboard')).toBe('stop');
        expect(stopButtonTitle('idle', '')).toBe('Stop agent');
    });

    it('resets stopping/killing when a new run drops the round number, keeps stopping as rounds advance', () => {
        expect(shouldResetStopStateOnRoundChange(3, 1, 'stopping')).toBe(true);
        expect(shouldResetStopStateOnRoundChange(2, 0, 'killing')).toBe(true);
        expect(shouldResetStopStateOnRoundChange(1, 2, 'stopping')).toBe(false);
        expect(shouldResetStopStateOnRoundChange(1, 2, 'miss')).toBe(true);
        expect(shouldResetStopStateOnRoundChange(1, 2, 'error')).toBe(true);
    });
});
