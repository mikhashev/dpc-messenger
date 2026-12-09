/**
 * The words the chat header uses for a chat's kind (ADR-049 Decision 8).
 *
 * The backend computes the kind (`dpc_agent/chat_kind.py`) as the narrowest among this
 * node's agents in the group (Mike #123); the header only names it, so the label and the
 * layers an agent may see there come from one answer. `roster_kind` is the kind without
 * the group's own `audience` mark: the owner's logged-in tools follow it (Decision 9).
 */

export type ChatKind =
  | 'personal_chat'
  | 'personal_group'
  | 'group_with_other_nodes'
  | 'discord_bridge'
  | 'stranger';

export type Audience = 'private' | 'shared' | null | undefined;

const LABELS: Record<ChatKind, string> = {
  personal_chat: 'Personal chat',
  personal_group: 'Personal group',
  group_with_other_nodes: 'Group with other nodes',
  discord_bridge: 'Discord bridge',
  stranger: 'Stranger',
};

/** The header's label for a kind; an unknown or missing kind says so rather than guess. */
export function chatKindLabel(kind: string | null | undefined): string {
  return (kind && (LABELS as Record<string, string>)[kind]) || 'Kind not known';
}

/** What the header adds under the label, or '' when the label says it all. */
export function chatKindNote(kind: string | null | undefined, rosterKind: string | null | undefined,
                             audience: Audience): string {
  if (audience === 'private' && rosterKind === 'group_with_other_nodes') {
    return "Marked private: agents here see all their memory, though another person's node is in "
      + 'the group. Nothing logged in as you (browser, saved sites) is used here.';
  }
  if (audience === 'shared' && kind === 'group_with_other_nodes' && rosterKind === 'personal_group') {
    return 'Marked shared: agents here see only what the node groups allow, though every node is yours.';
  }
  return '';
}

/** Whether adding a node to this group should first ask about a New Session (Decision 8). */
export function asksNewSessionOnAdd(kind: string | null | undefined): boolean {
  return kind === 'personal_group';
}

/** The question asked before a node joins a personal group, with both outcomes. */
export const NEW_SESSION_ON_ADD_QUESTION =
  'This is a personal group: its history was written with your agents seeing all their memory.\n\n'
  + 'Start a New Session before the new node syncs?\n\n'
  + 'Yes: the current history is archived and the new node starts from the new session. '
  + 'Every current member must be online.\n'
  + 'No: the new node receives the whole live history since the last New Session.';
