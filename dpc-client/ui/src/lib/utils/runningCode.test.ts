import { describe, expect, it } from 'vitest';
import sidebar from '../components/Sidebar.svelte?raw';
import { codeLabel, peerCodeTitle, windowMismatch } from './runningCode';

const A = '31f552a4b084c7c530b08ff287bda5e9c39efdb3';
const B = 'dce62a65'.padEnd(40, '0');

describe('codeLabel', () => {
  it('shows the version, a short commit and own changes', () => {
    expect(codeLabel({ version: '0.32.0', commit: A, modified: true })).toBe('0.32.0 · 31f552a4 · modified');
    expect(codeLabel({ version: '0.32.0', commit: A, modified: false })).toBe('0.32.0 · 31f552a4');
  });
  it('shows the version alone, and nothing for an older node', () => {
    expect(codeLabel({ version: '0.32.0' })).toBe('0.32.0');
    expect(codeLabel({})).toBe('');
    expect(codeLabel({ version: 'unknown' })).toBe('');
    expect(codeLabel(undefined)).toBe('');
  });
});

describe('peerCodeTitle', () => {
  it('says whose word it is, or that nothing was said', () => {
    expect(peerCodeTitle('dpc-node-a', { version: '0.32.0' })).toContain('says it runs 0.32.0. Its own word');
    expect(peerCodeTitle('dpc-node-a', {})).toContain('did not say');
  });
});

describe('windowMismatch', () => {
  it('names both commits when they differ', () => {
    expect(windowMismatch(B, { commit: A })).toContain('from dce62a65, the backend from 31f552a4');
  });
  it('is silent when they agree or one is unknown', () => {
    expect(windowMismatch(A, { commit: A })).toBe('');
    expect(windowMismatch('', { commit: A })).toBe('');
    expect(windowMismatch(A, { version: '0.32.0' })).toBe('');
  });
});

describe('the sidebar', () => {
  it('shows the line of the own node, the window mismatch and every peer row', () => {
    expect(sidebar).toContain('codeLabel(nodeStatus)');
    expect(sidebar).toContain('windowMismatch(windowCommit, nodeStatus)');
    expect(sidebar).toContain('title={peerCodeTitle(peerId, peerCode)}');
  });
});
