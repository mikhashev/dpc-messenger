/** Which agent's Access & Paths summary a request is for, and whether a reply may be shown. */

/** The id sent to the backend: '' (the node default profile) stays '' and is never agent_001. */
export function summaryAgentKey(conversationId: string | null | undefined): string {
  return conversationId ?? '';
}

/** A reply is shown only when it answers the agent now selected. */
export function replyIsForSelectedAgent(requestedFor: string, selectedNow: string | null | undefined): boolean {
  return requestedFor === summaryAgentKey(selectedNow);
}

/** True when the summary held in memory belongs to another agent and must be reloaded. */
export function summaryIsStale(loadedFor: string | null, selectedNow: string | null | undefined): boolean {
  return loadedFor === null || loadedFor !== summaryAgentKey(selectedNow);
}
