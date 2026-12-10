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
    return 'Marked shared: agents here see only what each of them marks shared; '
      + "there is no other node's node group to ask.";
  }
  return '';
}

/**
 * The header's heading: the kind's label, and for a group with other nodes the node groups
 * those nodes belong to ("Group with other nodes: colleagues, friends"). Nothing extra when
 * the list is empty or the kind is another one.
 */
export function chatKindHeading(kind: string | null | undefined, nodeGroups: unknown): string {
  const label = chatKindLabel(kind);
  if (kind !== 'group_with_other_nodes' || !Array.isArray(nodeGroups)) return label;
  const names = nodeGroups.filter((g): g is string => typeof g === 'string' && g.trim() !== '');
  return names.length ? `${label}: ${names.join(', ')}` : label;
}

/** The audience select's state: a Discord bridge ignores the mark, so it cannot be set there. */
export function audienceControlState(kind: string | null | undefined): { disabled: boolean; title: string } {
  if (kind === 'discord_bridge') {
    return { disabled: true, title: 'The audience mark has no effect on a Discord bridge.' };
  }
  return {
    disabled: false,
    title: 'Who this group is for, on this node only. By members: personal when every node is yours, '
      + "otherwise a group with other nodes. Private: your agents see all their memory here, though "
      + "nothing logged in as you is used while another person's node is in the group. Shared: agents "
      + 'see only what the node groups of the other nodes allow.',
  };
}

/** The question asked before marking a group with other nodes private; '' when none is needed. */
export function privateMarkQuestion(rosterKind: string | null | undefined, newValue: string): string {
  if (newValue !== 'private' || rosterKind !== 'group_with_other_nodes') return '';
  return chatKindNote('group_with_other_nodes', rosterKind, 'private') + '\n\nMark this group private?';
}

/** The kind fields of a backend answer, only those it carries (an absent one must not erase). */
export function kindFieldsOf(r: any): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (!r || typeof r !== 'object') return out;
  for (const k of ['kind', 'audience', 'roster_kind', 'node_groups', 'own_nodes']) {
    if (k in r && r[k] !== undefined) out[k] = r[k];
  }
  return out;
}

/** Whether adding a node to this group should first ask about a New Session (Decision 8). */
export function asksNewSessionOnAdd(kind: string | null | undefined): boolean {
  return kind === 'personal_group';
}

/**
 * Whether to ask before adding `nodeId`: only for a personal group, and never for one of
 * this node's own nodes (they already saw everything).
 */
export function decideAddMember(kind: string | null | undefined, ownNodes: unknown,
                                nodeId: string): 'add' | 'ask-new-session' {
  if (!asksNewSessionOnAdd(kind)) return 'add';
  if (Array.isArray(ownNodes) && ownNodes.includes(nodeId)) return 'add';
  return 'ask-new-session';
}

/**
 * What a New Session proposal means for the add: only a success with no vote pending lets the
 * node join (the history was reset). A vote means the history is not reset yet.
 */
export function newSessionOutcome(result: any): { proceed: boolean; message: string } {
  if (!result || typeof result !== 'object') {
    return { proceed: false, message: 'New Session not started (no answer), so the node was not added.' };
  }
  if (result.status !== 'success') {
    return { proceed: false,
      message: `New Session not started, so the node was not added: ${result.message || 'unknown error'}` };
  }
  if (result.proposal_id) {
    return { proceed: false,
      message: "New Session proposed to the group's other nodes; add the node after it is approved." };
  }
  return { proceed: true, message: '' };
}

/** The question asked before a node joins a personal group. */
export const NEW_SESSION_ON_ADD_QUESTION =
  'This is a personal group: its history was written with your agents seeing all their memory.\n\n'
  + 'Start a New Session before the node syncs?\n\n'
  + 'Yes: the current history is archived and the new node starts from the new session. '
  + 'Every current member must be online.\n'
  + 'No: you will be asked once more before the node is added.';

/** The second question, after No: the new node would receive the whole live history. */
export const ADD_WITHOUT_NEW_SESSION_QUESTION =
  'Add without a New Session? The new node receives the whole live history since the last New Session.';
