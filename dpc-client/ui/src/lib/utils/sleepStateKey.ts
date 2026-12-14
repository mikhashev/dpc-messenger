// The key of one agent's sleep in sleepAgentStates. One agent can sleep for two
// groups at once, one running and one queued (2026-12-08): keyed by agent alone,
// the second group's entry replaced the first and the first's "awake" removed both.

/** The agent's own sleep is keyed by its id alone; a group's sleep by agent and group. */
export function sleepStateKey(agentId: string, originChatId?: string): string {
    return !originChatId || originChatId === agentId ? agentId : `${agentId}@${originChatId}`;
}
