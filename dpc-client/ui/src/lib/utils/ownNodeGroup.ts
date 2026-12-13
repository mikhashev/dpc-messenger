/**
 * The `own_node_group` choices of the firewall editor (ADR-053 step 7, ADR-048 item 2 and
 * Amendment 2).
 *
 * The node's own nodes are the members of one top-level `node_groups` entry, named in
 * `dpc_agent.memory.own_node_group` (Firewall Rules, Node Groups: "These are my own
 * nodes"). An agent profile's `memory.own_node_group` replaces it for that agent; absent
 * takes the node's. A request from an own node is the owner's (ADR-053 2.2): its flagged
 * tools run without a card. Being in the group grants no file rights by itself. The save
 * goes through the firewall editor's own save, and the backend
 * (`firewall.validate_config`) refuses a name that is not in `node_groups`.
 */

/** What the node's choice gives, shown under it in Node Groups. */
export const NODE_OWN_NODE_GROUP_HINT =
  'Posts from these nodes count as yours for every agent without its own value, with no approval card.';

/** The group names the pickers offer: the keys of `node_groups`, without `_comment`-style keys. */
export function ownNodeGroupOptions(nodeGroups: Record<string, unknown> | null | undefined): string[] {
  if (!nodeGroups || typeof nodeGroups !== 'object') return [];
  return Object.keys(nodeGroups).filter((k) => k && !k.startsWith('_')).sort();
}

/** The `own_node_group` a memory block names, or '' when it names none. */
export function ownNodeGroupOf(memory: Record<string, unknown> | null | undefined): string {
  return memory && typeof memory.own_node_group === 'string' ? memory.own_node_group : '';
}

/**
 * The memory block with the choice applied: a name sets `own_node_group`; "" removes the
 * field, so the agent takes the node's group rather than holding an empty value.
 */
export function withOwnNodeGroup<T extends Record<string, unknown>>(memory: T | null | undefined, name: string): T {
  const next = { ...(memory || {}) } as Record<string, unknown>;
  if (name) next.own_node_group = name;
  else delete next.own_node_group;
  return next as T;
}

/** The per-agent picker's default choice: the node's group, which "" stands for. */
export function ownNodeGroupDefaultLabel(nodeGroupName: string): string {
  return nodeGroupName ? `Node's group (${nodeGroupName})` : "Node's group (none set: only this node is the owner)";
}

/** What the agent panel's display mode shows: the agent's own choice, else the node's. */
export function ownNodeGroupLabel(
  memory: Record<string, unknown> | null | undefined,
  nodeMemory: Record<string, unknown> | null | undefined = null,
): string {
  return ownNodeGroupOf(memory) || ownNodeGroupDefaultLabel(ownNodeGroupOf(nodeMemory));
}

type Memory = Record<string, unknown>;
type Rules = {
  dpc_agent?: { memory?: Memory; [key: string]: unknown };
  agent_profiles?: Record<string, { memory?: Memory; [key: string]: unknown }>;
  [key: string]: unknown;
};

/** The node's own node group: the rules' `dpc_agent.memory.own_node_group`, or ''. */
export function nodeOwnNodeGroup(rules: Rules | null | undefined): string {
  return ownNodeGroupOf(rules?.dpc_agent?.memory);
}

/** The rules with the node's own node group set to `name`; "" removes the key. */
export function withNodeOwnNodeGroup<T extends Rules>(rules: T, name: string): T {
  if (!rules.dpc_agent && !name) return rules;
  const dpcAgent = { ...(rules.dpc_agent || {}) };
  dpcAgent.memory = withOwnNodeGroup(dpcAgent.memory, name);
  return { ...rules, dpc_agent: dpcAgent };
}

/**
 * The rules after node group `removed` is deleted: `own_node_group` is cleared wherever it
 * named that group, the node's and every agent profile's, so a save never names a missing
 * group. `cleared` says whether the node's was; `agents` lists the profiles cleared.
 */
export function withoutRemovedOwnNodeGroup<T extends Rules>(
  rules: T,
  removed: string,
): { rules: T; cleared: boolean; agents: string[] } {
  if (!removed) return { rules, cleared: false, agents: [] };
  const cleared = nodeOwnNodeGroup(rules) === removed;
  let next: T = cleared ? withNodeOwnNodeGroup(rules, '') : rules;
  const profiles = rules.agent_profiles || {};
  const agents = Object.keys(profiles).filter((id) => ownNodeGroupOf(profiles[id]?.memory) === removed).sort();
  if (agents.length) {
    const nextProfiles = { ...profiles };
    for (const id of agents) {
      nextProfiles[id] = { ...nextProfiles[id], memory: withOwnNodeGroup(nextProfiles[id].memory, '') };
    }
    next = { ...next, agent_profiles: nextProfiles };
  }
  return { rules: next, cleared, agents };
}

/**
 * The warning shown when deleting a group cleared `own_node_group`: on the node (`nodeCleared`)
 * and on the agents named in `agentNames`. '' when nothing was cleared.
 */
export function ownNodeGroupClearedNotice(removed: string, nodeCleared = true, agentNames: string[] = []): string {
  const parts: string[] = [];
  if (nodeCleared) {
    parts.push(`'${removed}' held your own nodes, so no group is marked "These are my own nodes" now. `
      + 'Agents without their own value have no own nodes until you mark another group.');
  }
  if (agentNames.length) {
    const who = agentNames.length === 1 ? agentNames[0]
      : `${agentNames.slice(0, -1).join(', ')} and ${agentNames[agentNames.length - 1]}`;
    parts.push(`${who} named '${removed}' as ${agentNames.length === 1 ? 'its' : 'their'} own node group; `
      + `${agentNames.length === 1 ? 'it takes' : 'they take'} the node's group now.`);
  }
  return parts.join(' ');
}

/**
 * A deep copy of the global agent block for a new agent profile, without
 * `memory.own_node_group`: the agent then keeps taking the node's group instead of pinning
 * today's value as its own.
 */
export function copyWithoutOwnNodeGroup<T>(block: T): T {
  const copy = JSON.parse(JSON.stringify(block ?? {}));
  if (copy && typeof copy === 'object' && copy.memory && typeof copy.memory === 'object') {
    copy.memory = withOwnNodeGroup(copy.memory, '');
  }
  return copy as T;
}
