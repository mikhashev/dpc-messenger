/**
 * What the backend says about an agent's task and its deletion is shown, not replaced.
 *
 * Vitest runs without a DOM here, so the expressions are taken out of the sources and run.
 */
import { describe, expect, it } from 'vitest';
import board from './AgentTaskBoard.svelte?raw';
import management from '../panels/AgentManagementPanel.svelte?raw';

describe('the full result of a task', () => {
    const expression = board.match(/response: (result\?\.[^\n]*?) \},/)![1];
    const shown = new Function('result', `return ${expression}`) as (result: unknown) => string;

    it.each([
        [{ status: 'success', response: 'done' }, 'done'],
        [{ status: 'success', response: '', error: 'Cancelled' }, 'Cancelled'],
        [{ status: 'error', message: 'No result file' }, 'No result file'],
        [{ status: 'success', response: '' }, 'No content'],
        [undefined, 'No content'],
    ])('%j', (result, text) => expect(shown(result)).toBe(text));
});

describe('a deleted agent', () => {
    const statement = management.match(/if \(result\.warnings[\s\S]*?'info'\);/)![0];
    const told = (result: unknown) => {
        const toasts: string[][] = [];
        new Function('result', 'onAgentToast', statement)(result, (...toast: string[]) => toasts.push(toast));
        return toasts;
    };

    it('is said to have left something behind when it did', () => {
        expect(told({ status: 'success', message: 'The agent is deleted, but x', warnings: ['x'] }))
            .toEqual([['The agent is deleted, but x', 'warning']]);
    });

    it.each([[{ status: 'success' }], [{ status: 'success', warnings: [] }]])('is simply deleted otherwise: %j', (result) => {
        expect(told(result)).toEqual([['Agent deleted successfully', 'info']]);
    });
});
