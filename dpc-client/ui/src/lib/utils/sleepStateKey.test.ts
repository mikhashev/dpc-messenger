import { describe, expect, it } from 'vitest';
import { sleepStateKey } from './sleepStateKey';

// One agent can sleep for two groups at once, one running and one queued
// (2026-12-08): keyed by agent alone, the second group's entry replaced the
// first and the first's "awake" removed both.
describe('sleepStateKey', () => {
	it('keys the agent\'s own sleep by its id, so the 1:1 lookup by chat id finds it', () => {
		expect(sleepStateKey('agent_001', 'agent_001')).toBe('agent_001');
		expect(sleepStateKey('agent_001')).toBe('agent_001');
		expect(sleepStateKey('agent_001', '')).toBe('agent_001');
	});

	it('gives the same agent in two groups two keys', () => {
		const a = sleepStateKey('agent_001', 'group-aaa');
		const b = sleepStateKey('agent_001', 'group-bbb');
		expect(a).not.toBe(b);
		expect(a).not.toBe(sleepStateKey('agent_001', 'agent_001'));
	});

	it('gives two agents in one group two keys', () => {
		expect(sleepStateKey('agent_001', 'group-aaa')).not.toBe(sleepStateKey('agent_002', 'group-aaa'));
	});
});
