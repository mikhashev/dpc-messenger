<!-- AgentNodeSettings.svelte -->
<!-- Who runs this node ([node] agent_node and owner_node_id; Mike's call, 2026-12-26). -->
<!-- FirewallEditor mounts it under External agents, beside the external agent's name. -->
<!-- It has its own save: these keys live in config.ini, not in privacy_rules.json. -->

<script lang="ts">
  import { onMount } from 'svelte';
  import { getNodeConfig, saveNodeConfig, sendCommand } from '$lib/coreService';
  import { ownerNodeLine, type CachedPeerRow } from '$lib/utils/cachedPeers';

  let agentNode = $state(false);
  let ownerNodeId = $state('');
  // Read for display only: a name changes, so the setting holds the id alone.
  let peers = $state<CachedPeerRow[] | null>(null);
  let loaded = $state(false);
  let busy = $state(false);
  let error = $state('');
  let saved = $state(false);

  const ownerMissing = $derived(agentNode && !ownerNodeId.trim());

  onMount(() => {
    void load();
    void loadPeers();
  });

  async function loadPeers(): Promise<void> {
    try {
      const r = await sendCommand('list_cached_peers', {});
      if (r?.status === 'success' && Array.isArray(r.peers)) peers = r.peers;
    } catch (e) {
      console.error('Error loading cached peers for the owner of this node:', e);
    }
  }

  async function load(): Promise<void> {
    try {
      const r = await getNodeConfig();
      if (r?.status === 'success') {
        agentNode = r.agent_node === true;
        ownerNodeId = r.owner_node_id ?? '';
        loaded = true;
      } else {
        error = r?.message || 'Could not read who runs this node';
      }
    } catch (e) {
      error = `Error: ${e}`;
    }
  }

  async function save(): Promise<void> {
    busy = true;
    error = '';
    saved = false;
    try {
      const r = await saveNodeConfig({ agent_node: agentNode, owner_node_id: ownerNodeId.trim() });
      if (r?.status === 'success') {
        saved = true;
      } else {
        error = r?.message || 'Could not save who runs this node';
      }
    } catch (e) {
      error = `Error: ${e}`;
    } finally {
      busy = false;
    }
  }
</script>

<div class="agent-node">
  <label class="agent-node-check">
    <input type="checkbox" bind:checked={agentNode} disabled={!loaded || busy} onchange={() => (saved = false)} />
    <span>This node is run by an agent</span>
  </label>
  <p class="agent-node-note">
    Turn this on only when an agent, not a person, uses this node day to day. Its external agent
    can then read a group's knowledge proposals and vote on them through the group bridge, and
    each vote counts as this node's vote. Leave it off on your own node: you vote in the window.
  </p>
  <label class="agent-node-owner">
    <span>Owner's node id</span>
    <input type="text" bind:value={ownerNodeId} spellcheck="false" disabled={!loaded || busy}
      placeholder="dpc-node-…" oninput={() => (saved = false)} />
  </label>
  {#if ownerNodeLine(ownerNodeId, peers)}
    <p class="agent-node-note">{ownerNodeLine(ownerNodeId, peers)}</p>
  {/if}
  <p class="agent-node-note">
    The node of the person who answers for the agent and its votes. Other nodes do not see this setting yet.
  </p>
  {#if ownerMissing}
    <p class="agent-node-error">Enter the owner's node id before you save.</p>
  {/if}
  {#if error}
    <p class="agent-node-error" role="alert">{error}</p>
  {:else if saved}
    <p class="agent-node-saved" role="status">Saved.</p>
  {/if}
  <button type="button" class="agent-node-save" onclick={save} disabled={!loaded || busy || ownerMissing}>
    {busy ? 'Saving…' : 'Save'}
  </button>
</div>

<style>
  .agent-node {
    background: var(--bg-secondary);
    padding: 1rem;
    border-radius: 8px;
    margin-bottom: 1.5rem;
  }

  .agent-node-check,
  .agent-node-owner {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .agent-node-check {
    cursor: pointer;
    font-weight: 600;
  }

  .agent-node-owner span {
    font-weight: 600;
  }

  .agent-node-owner input {
    flex: 1;
    min-width: 120px;
    max-width: 420px;
    padding: 0.5rem;
    border-radius: 4px;
    border: 1px solid var(--border-color);
    background: var(--bg-primary);
    color: var(--text-primary);
  }

  .agent-node-note {
    margin: 0.4rem 0 0.8rem;
    font-size: 0.85rem;
    line-height: 1.4;
    color: var(--text-secondary);
  }

  .agent-node-error,
  .agent-node-saved {
    margin: 0 0 0.6rem;
    padding: 0.4rem 0.6rem;
    border-radius: 4px;
    font-size: 0.85rem;
  }

  .agent-node-error {
    background: #f8d7da;
    color: #721c24;
    border: 1px solid #f5c6cb;
  }

  .agent-node-saved {
    background: #d4edda;
    color: #155724;
    border: 1px solid #c3e6cb;
  }

  .agent-node-save {
    padding: 0.4rem 0.9rem;
    background: #1976d2;
    color: white;
    border: none;
    border-radius: 4px;
    font-size: 0.85rem;
    cursor: pointer;
  }

  .agent-node-save:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
</style>
