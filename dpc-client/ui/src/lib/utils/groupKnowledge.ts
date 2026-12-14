/**
 * Group knowledge (ADR-056): the approved knowledge commits a group keeps beside its
 * history. The group settings window lists them (topic, date, author, who approved,
 * newest first) from `list_group_knowledge` and opens one with
 * `get_group_knowledge_commit`; Agent Permissions carries the owner's switch,
 * `memory.include_group_knowledge`, true unless set to false.
 */

/** One row of `list_group_knowledge`. */
export interface GroupKnowledgeEntry {
  commit_id: string;
  topic: string;
  timestamp: string;
  author: string;
  approved_by: string[];
  file_name: string;
  path: string;
}

/** A frontmatter timestamp as milliseconds; a re-rendered file writes a space for the T. */
function instant(timestamp: string): number {
  const ms = Date.parse(String(timestamp || '').trim().replace(' ', 'T'));
  return Number.isNaN(ms) ? 0 : ms;
}

/** Newest first, ties on the commit id, as the backend orders the chain. */
export function newestFirst(entries: GroupKnowledgeEntry[]): GroupKnowledgeEntry[] {
  return [...entries].sort((a, b) => {
    const diff = instant(b.timestamp) - instant(a.timestamp);
    if (diff !== 0) return diff;
    return a.commit_id < b.commit_id ? 1 : a.commit_id > b.commit_id ? -1 : 0;
  });
}

/** The date the list shows: `YYYY-MM-DD HH:MM` in local time, the raw text if unreadable. */
export function commitDateLabel(timestamp: string): string {
  const ms = instant(timestamp);
  if (!ms) return String(timestamp || '');
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** Who approved, by name where one is known. */
export function approvedByLabel(ids: string[] | null | undefined, nameOf: (nodeId: string) => string): string {
  const names = (ids || []).filter(Boolean).map(nameOf);
  return names.length ? names.join(', ') : 'nobody recorded';
}

/** Does a `knowledge_commit_approved` event change this group's list? */
export function refreshesGroup(event: { conversation_id?: string | null } | null | undefined, groupId: string | null | undefined): boolean {
  return !!event && !!groupId && event.conversation_id === groupId;
}

/**
 * The switch as the panel shows it, resolved as the backend does: the profile's value if it
 * is a boolean, else the global `dpc_agent.memory` value, else true (Mike's call, ADR-056 #32).
 */
export function includeGroupKnowledge(
  memory: Record<string, unknown> | null | undefined,
  globalMemory?: Record<string, unknown> | null,
): boolean {
  const own = memory?.include_group_knowledge;
  if (typeof own === 'boolean') return own;
  const inherited = globalMemory?.include_group_knowledge;
  if (typeof inherited === 'boolean') return inherited;
  return true;
}

/** The memory block with the switch set. */
export function withIncludeGroupKnowledge<T extends Record<string, unknown>>(memory: T | null | undefined, value: boolean): T {
  return { ...(memory || {}), include_group_knowledge: value } as unknown as T;
}
