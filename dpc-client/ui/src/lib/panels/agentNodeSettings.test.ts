/**
 * Who runs this node ([node] agent_node and owner_node_id) is set beside the external
 * agent's name. No mount harness here, so the sources are read, as the
 * neighbouring settings guards do.
 */

import { describe, expect, it } from 'vitest';
import core from '../coreService.ts?raw';
import editor from '../components/FirewallEditor.svelte?raw';
import settings from './AgentNodeSettings.svelte?raw';
import { ownerNodeLine } from '../utils/cachedPeers';

describe('the agent node setting', () => {
  it('is mounted once, in the External agents section', () => {
    expect(editor.match(/<AgentNodeSettings \/>/g)).toHaveLength(1);
    const at = editor.indexOf('<AgentNodeSettings />');
    expect(at).toBeGreaterThan(editor.indexOf('<h3>External agents</h3>'));
    expect(at).toBeLessThan(editor.indexOf('<h3>DPC Agent Permissions</h3>'));
  });

  it('reads and saves through its own commands, with both keys', () => {
    expect(core).toContain("sendCommand('get_node_config', {})");
    expect(core).toContain("sendCommand('save_node_config', { config })");
    expect(settings).toContain('saveNodeConfig({ agent_node: agentNode, owner_node_id: ownerNodeId.trim() })');
  });

  it('cannot be saved before it was read, nor with a mark and no owner', () => {
    // An unread form holds the defaults: a save would switch the mark off unasked.
    expect(settings).toContain('disabled={!loaded || busy || ownerMissing}');
    expect(settings).toContain('agentNode && !ownerNodeId.trim()');
  });

  it('uses the agreed words', () => {
    expect(settings).toContain('This node is run by an agent');
    expect(settings).toContain('<span>Owner\'s node id</span>');
  });

  it('shows the current name of the owner\'s node and claims nothing it did not look up', () => {
    const id = `dpc-node-${'b'.repeat(32)}`;
    const rows = [{ node_id: id, display_name: 'Alex' }];
    expect(ownerNodeLine(` ${id} `, rows)).toBe('Now named: Alex');
    expect(ownerNodeLine(id, [{ node_id: id, display_name: null }])).toBe('Now named: (no name)');
    expect(ownerNodeLine(id, [])).toContain('has not met');
    for (const [text, list] of [[id, null], ['', rows], [id.slice(0, -1), rows], ['Alex', rows]] as const) {
      expect(ownerNodeLine(text, list as any)).toBe('');
    }
  });
});
