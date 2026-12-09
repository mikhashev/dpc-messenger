import { describe, expect, it } from 'vitest';
import {
  approvedByLabel,
  commitDateLabel,
  includeGroupKnowledge,
  newestFirst,
  refreshesGroup,
  withIncludeGroupKnowledge,
  type GroupKnowledgeEntry,
} from './groupKnowledge';
import list from '../components/GroupKnowledgeList.svelte?raw';
import dialog from '../components/GroupSettingsDialog.svelte?raw';
import panel from '../components/AgentPermissionsPanel.svelte?raw';
import editor from '../components/FirewallEditor.svelte?raw';

function entry(commit_id: string, timestamp: string): GroupKnowledgeEntry {
  return { commit_id, timestamp, topic: 't', author: 'a', approved_by: [], file_name: `t_${commit_id}.md`, path: `/k/t_${commit_id}.md` };
}

describe('the Group knowledge list (ADR-056 Decision 9)', () => {
  it('orders newest first, with a re-rendered timestamp (space for T) in its place', () => {
    const out = newestFirst([
      entry('commit-1', '2026-12-07T09:00:00+00:00'),
      entry('commit-2', '2026-12-08T09:00:00+00:00'),
      entry('commit-3', '2026-12-07 21:00:00+00:00'),
    ]);
    expect(out.map((e) => e.commit_id)).toEqual(['commit-2', 'commit-3', 'commit-1']);
  });

  it('breaks a tie on the commit id, and puts an unreadable timestamp last', () => {
    const out = newestFirst([
      entry('commit-a', '2026-12-08T09:00:00+00:00'),
      entry('commit-x', 'not a date'),
      entry('commit-b', '2026-12-08T09:00:00+00:00'),
    ]);
    expect(out.map((e) => e.commit_id)).toEqual(['commit-b', 'commit-a', 'commit-x']);
  });

  it('shows a date to the minute, or the text it got when it cannot read one', () => {
    expect(commitDateLabel('2026-12-08T09:05:00')).toBe('2026-12-08 09:05');
    expect(commitDateLabel('2026-12-08 09:05:00')).toBe('2026-12-08 09:05');
    expect(commitDateLabel('soon')).toBe('soon');
    expect(commitDateLabel('')).toBe('');
  });

  it('names who approved, and says so when nobody is recorded', () => {
    const names: Record<string, string> = { n1: 'You', n2: 'Alice' };
    expect(approvedByLabel(['n1', 'n2', 'n3'], (id) => names[id] ?? id)).toBe('You, Alice, n3');
    expect(approvedByLabel([], (id) => id)).toBe('nobody recorded');
    expect(approvedByLabel(undefined, (id) => id)).toBe('nobody recorded');
  });

  it('refreshes on an approval in this group only', () => {
    expect(refreshesGroup({ conversation_id: 'group-a' }, 'group-a')).toBe(true);
    expect(refreshesGroup({ conversation_id: 'group-b' }, 'group-a')).toBe(false);
    expect(refreshesGroup({ conversation_id: null }, 'group-a')).toBe(false);
    expect(refreshesGroup({}, '')).toBe(false);
    expect(refreshesGroup(null, 'group-a')).toBe(false);
  });

  it('is in the group settings window, with Show in folder through revealInFolder', () => {
    expect(dialog).toContain('<GroupKnowledgeList');
    expect(list).toContain('<h3>Group knowledge</h3>');
    expect(list).toContain('Show in folder');
    expect(list).toContain('await revealInFolder(entry.path, revealItemInDir)');
    expect(list).toContain('refreshesGroup(event, id)');
  });
});

describe('include_group_knowledge in Agent Permissions (ADR-056 Decision 5)', () => {
  it('is checked when the field is absent or true, unchecked only when false', () => {
    expect(includeGroupKnowledge(undefined)).toBe(true);
    expect(includeGroupKnowledge({})).toBe(true);
    expect(includeGroupKnowledge({ include_group_knowledge: true })).toBe(true);
    expect(includeGroupKnowledge({ include_group_knowledge: false })).toBe(false);
  });

  it('resolves the profile value, else the global one, else true', () => {
    const on = { include_group_knowledge: true };
    const off = { include_group_knowledge: false };
    expect(includeGroupKnowledge({}, undefined)).toBe(true);
    expect(includeGroupKnowledge({}, {})).toBe(true);
    expect(includeGroupKnowledge({}, off)).toBe(false);
    expect(includeGroupKnowledge(undefined, off)).toBe(false);
    expect(includeGroupKnowledge({}, on)).toBe(true);
    expect(includeGroupKnowledge(on, off)).toBe(true);
    expect(includeGroupKnowledge(off, on)).toBe(false);
    expect(includeGroupKnowledge(off, {})).toBe(false);
    expect(includeGroupKnowledge(off, null)).toBe(false);
    expect(includeGroupKnowledge(on, null)).toBe(true);
    expect(includeGroupKnowledge({ include_group_knowledge: 'no' }, off)).toBe(false);
  });

  it('writes the bool into the memory block and keeps the other keys', () => {
    expect(withIncludeGroupKnowledge({ enabled: true }, false)).toEqual({ enabled: true, include_group_knowledge: false });
    expect(withIncludeGroupKnowledge(null, true)).toEqual({ include_group_knowledge: true });
  });

  it('sits next to Include group sessions, and the firewall editor types it', () => {
    const sessions = panel.indexOf('<span>Include group sessions</span>');
    const knowledge = panel.indexOf('<span>Include group knowledge</span>');
    expect(sessions).toBeGreaterThan(0);
    expect(knowledge).toBeGreaterThan(sessions);
    expect(editor).toContain('include_group_knowledge?: boolean;');
  });
});
