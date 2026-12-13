import { describe, it, expect } from 'vitest';
import {
  NODE_OWN_NODE_GROUP_HINT,
  copyWithoutOwnNodeGroup,
  nodeOwnNodeGroup,
  ownNodeGroupClearedNotice,
  ownNodeGroupDefaultLabel,
  ownNodeGroupLabel,
  ownNodeGroupOf,
  withNodeOwnNodeGroup,
  withOwnNodeGroup,
  withoutRemovedOwnNodeGroup,
} from './ownNodeGroup';
import panel from '../components/AgentPermissionsPanel.svelte?raw';
import editor from '../components/FirewallEditor.svelte?raw';

// ADR-048 Amendment 2: one own node group for the node, an agent may name another.

describe("the node's own node group in Node Groups", () => {
  const rules = () => ({
    node_groups: { 'home-boxes': ['dpc-node-b'], 'work-boxes': [] },
    dpc_agent: { enabled: true, memory: { include_group_knowledge: false } },
  });

  it('marking a group writes dpc_agent.memory.own_node_group and keeps the other memory keys', () => {
    const marked = withNodeOwnNodeGroup(rules(), 'home-boxes');
    expect(marked.dpc_agent.memory).toEqual({ include_group_knowledge: false, own_node_group: 'home-boxes' });
    expect(nodeOwnNodeGroup(marked)).toBe('home-boxes');
  });

  it('marking another group moves the mark, and none removes the key', () => {
    const moved = withNodeOwnNodeGroup(withNodeOwnNodeGroup(rules(), 'home-boxes'), 'work-boxes');
    expect(nodeOwnNodeGroup(moved)).toBe('work-boxes');
    const cleared = withNodeOwnNodeGroup(moved, '');
    expect('own_node_group' in (cleared.dpc_agent.memory as object)).toBe(false);
    expect(nodeOwnNodeGroup(cleared)).toBe('');
  });

  it('works on rules with no dpc_agent block, and does not mutate the input', () => {
    const bare: { node_groups: Record<string, string[]>; dpc_agent?: { memory?: Record<string, unknown> } } = { node_groups: {} };
    expect(withNodeOwnNodeGroup(bare, '')).toBe(bare);
    expect(nodeOwnNodeGroup(withNodeOwnNodeGroup(bare, 'home-boxes'))).toBe('home-boxes');
    expect(bare.dpc_agent).toBeUndefined();
    const original = rules();
    withNodeOwnNodeGroup(original, 'home-boxes');
    expect('own_node_group' in original.dpc_agent.memory).toBe(false);
  });

  it('deleting the marked group clears the mark and says so; deleting another keeps it', () => {
    const marked = withNodeOwnNodeGroup(rules(), 'home-boxes');
    const gone = withoutRemovedOwnNodeGroup(marked, 'home-boxes');
    expect(gone.cleared).toBe(true);
    expect(nodeOwnNodeGroup(gone.rules)).toBe('');
    const kept = withoutRemovedOwnNodeGroup(marked, 'work-boxes');
    expect(kept.cleared).toBe(false);
    expect(nodeOwnNodeGroup(kept.rules)).toBe('home-boxes');
    expect(withoutRemovedOwnNodeGroup(rules(), '').cleared).toBe(false);
    expect(ownNodeGroupClearedNotice('home-boxes')).toContain("'home-boxes' held your own nodes");
  });

  it('deleting a group no agent names clears no profile', () => {
    const base = { ...withNodeOwnNodeGroup(rules(), 'home-boxes'),
      agent_profiles: { agent_ark: { memory: { own_node_group: 'work-boxes' } } } };
    const after = withoutRemovedOwnNodeGroup(base, 'home-boxes');
    expect(after.agents).toEqual([]);
    expect(after.rules.agent_profiles.agent_ark.memory).toEqual({ own_node_group: 'work-boxes' });
    expect(ownNodeGroupClearedNotice('home-boxes', true, [])).not.toContain('named');
  });

  it('deleting a group one agent names clears that profile and names the agent', () => {
    const base = { ...rules(), agent_profiles: { agent_ark: { enabled: true, memory: { own_node_group: 'work-boxes', enabled: true } } } };
    const after = withoutRemovedOwnNodeGroup(base, 'work-boxes');
    expect(after.cleared).toBe(false);
    expect(after.agents).toEqual(['agent_ark']);
    expect(after.rules.agent_profiles.agent_ark).toEqual({ enabled: true, memory: { enabled: true } });
    expect(base.agent_profiles.agent_ark.memory.own_node_group).toBe('work-boxes');
    const notice = ownNodeGroupClearedNotice('work-boxes', after.cleared, ['Ark']);
    expect(notice).toBe("Ark named 'work-boxes' as its own node group; it takes the node's group now.");
  });

  it('of two agents only the one naming the deleted group is cleared, and the node mark too', () => {
    const base = { ...withNodeOwnNodeGroup(rules(), 'work-boxes'),
      agent_profiles: {
        agent_ark: { memory: { own_node_group: 'work-boxes' } },
        agent_warren: { memory: { own_node_group: 'home-boxes' } },
      } };
    const after = withoutRemovedOwnNodeGroup(base, 'work-boxes');
    expect(after.cleared).toBe(true);
    expect(after.agents).toEqual(['agent_ark']);
    expect(nodeOwnNodeGroup(after.rules)).toBe('');
    expect('own_node_group' in after.rules.agent_profiles.agent_ark.memory).toBe(false);
    expect(after.rules.agent_profiles.agent_warren.memory).toEqual({ own_node_group: 'home-boxes' });
    const notice = ownNodeGroupClearedNotice('work-boxes', true, ['Ark']);
    expect(notice).toContain("'work-boxes' held your own nodes");
    expect(notice).toContain("Ark named 'work-boxes'");
    expect(ownNodeGroupClearedNotice('x', false, ['Ark', 'Warren', 'Zed']))
      .toBe("Ark, Warren and Zed named 'x' as their own node group; they take the node's group now.");
  });

  it('the notice is reset on close and after a successful save', () => {
    const resets = editor.match(/ownNodeGroupNotice = '';/g) || [];
    expect(resets.length).toBeGreaterThanOrEqual(5);
    const closeBody = editor.slice(editor.indexOf('async function close()'), editor.indexOf("dispatch('close');"));
    expect(closeBody).toContain("ownNodeGroupNotice = '';");
    const saved = editor.slice(editor.indexOf("saveMessageType = 'success';"), editor.indexOf('// Clear success message after short delay'));
    expect(saved).toContain("ownNodeGroupNotice = '';");
  });

  it('a non-string value is not a group', () => {
    expect(ownNodeGroupOf({ own_node_group: 5 })).toBe('');
    expect(ownNodeGroupOf(null)).toBe('');
    expect(nodeOwnNodeGroup({ dpc_agent: { memory: { own_node_group: null } } })).toBe('');
  });

  it('is in the editor: the radios, the hint under the mark and the delete guard', () => {
    expect(editor).toContain('These are my own nodes');
    expect(editor).toContain("on:change={() => chooseNodeOwnNodeGroup('')}");
    expect(editor).toContain('{NODE_OWN_NODE_GROUP_HINT}');
    expect(editor).toContain('withoutRemovedOwnNodeGroup(editedRules, groupName)');
    expect(NODE_OWN_NODE_GROUP_HINT).toContain('every agent without its own value');
    expect(NODE_OWN_NODE_GROUP_HINT).toContain('no approval card');
  });
});

describe("the agent's own node group defaults to the node's", () => {
  it("names the node's group as the default", () => {
    expect(ownNodeGroupDefaultLabel('home-boxes')).toBe("Node's group (home-boxes)");
    expect(ownNodeGroupDefaultLabel('')).toBe("Node's group (none set: only this node is the owner)");
  });

  it("shows the agent's own choice over the node's, and the node's without one", () => {
    const node = { own_node_group: 'home-boxes' };
    expect(ownNodeGroupLabel({ own_node_group: 'work-boxes' }, node)).toBe('work-boxes');
    expect(ownNodeGroupLabel({}, node)).toBe("Node's group (home-boxes)");
    expect(ownNodeGroupLabel(null, null)).toBe("Node's group (none set: only this node is the owner)");
  });

  it('choosing the default removes the profile key', () => {
    const next = withOwnNodeGroup({ enabled: true, own_node_group: 'work-boxes' }, '');
    expect(next).toEqual({ enabled: true });
  });

  it("a new agent profile copied from the node's block does not pin the node's group", () => {
    const block = { enabled: true, memory: { own_node_group: 'home-boxes', include_group_knowledge: false } };
    const copy = copyWithoutOwnNodeGroup(block);
    expect(copy.memory).toEqual({ include_group_knowledge: false });
    expect(block.memory.own_node_group).toBe('home-boxes');
    expect(copyWithoutOwnNodeGroup({ enabled: true })).toEqual({ enabled: true });
    expect(editor).toContain('copyWithoutOwnNodeGroup(');
  });

  it('is in the panel: the default option reads the node value', () => {
    expect(panel).toContain('ownNodeGroupDefaultLabel(ownNodeGroupOf(globalMemory))');
  });
});
