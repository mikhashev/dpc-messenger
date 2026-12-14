import { describe, it, expect } from 'vitest';
import { summaryAgentKey, replyIsForSelectedAgent, summaryIsStale } from './permissionsSummaryReply';
import panelRaw from '../components/AgentPermissionsPanel.svelte?raw';

const panel = panelRaw.replace(/\r\n/g, '\n');

describe('summaryAgentKey', () => {
  it('keeps the node default as an empty id, never agent_001', () => {
    expect(summaryAgentKey('')).toBe('');
    expect(summaryAgentKey(undefined)).toBe('');
    expect(summaryAgentKey(null)).toBe('');
    expect(summaryAgentKey('agent_kotler_7084ff36')).toBe('agent_kotler_7084ff36');
  });
});

describe('replyIsForSelectedAgent', () => {
  it('accepts the reply for the selected agent', () => {
    expect(replyIsForSelectedAgent('agent_a', 'agent_a')).toBe(true);
    expect(replyIsForSelectedAgent('', '')).toBe(true);
  });
  it('drops a late reply for the previous agent', () => {
    expect(replyIsForSelectedAgent('agent_a', 'agent_b')).toBe(false);
    expect(replyIsForSelectedAgent('agent_a', '')).toBe(false);
    expect(replyIsForSelectedAgent('', 'agent_a')).toBe(false);
  });
});

describe('summaryIsStale', () => {
  it('is stale before any load and when another agent was loaded', () => {
    expect(summaryIsStale(null, 'agent_a')).toBe(true);
    expect(summaryIsStale('agent_a', 'agent_b')).toBe(true);
    expect(summaryIsStale('agent_a', '')).toBe(true);
    expect(summaryIsStale('', 'agent_a')).toBe(true);
  });
  it('is fresh for the same agent, including the node default', () => {
    expect(summaryIsStale('agent_a', 'agent_a')).toBe(false);
    expect(summaryIsStale('', '')).toBe(false);
    expect(summaryIsStale('', undefined)).toBe(false);
  });
});

describe('AgentPermissionsPanel Access & Paths source', () => {
  it('no longer returns early on a cached summary of another agent', () => {
    expect(panel).not.toContain('if (permissionsSummary || permissionsLoading) return;');
    expect(panel).toContain('summaryIsStale(permissionsLoadedFor, conversationId)');
  });
  it('no longer falls back to agent_001', () => {
    expect(panel).not.toContain("conversationId || 'agent_001'");
    expect(panel).not.toContain("'~/.dpc/agents/agent_001'");
  });
  it('ignores a reply for another agent', () => {
    expect(panel).toContain('replyIsForSelectedAgent(requestedFor, conversationId)');
  });
  it('reloads when the selected agent changes while the block is open', () => {
    expect(panel).toMatch(/\$: if \(permissionsExpanded && summaryIsStale\(permissionsLoadedFor, conversationId\)\)/);
  });
});
