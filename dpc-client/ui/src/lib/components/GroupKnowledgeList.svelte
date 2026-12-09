<!-- GroupKnowledgeList.svelte - the group's approved knowledge commits (ADR-056 Decision 9) -->
<!--
  Topic, date, author and who approved, newest first, from list_group_knowledge. Opening an
  entry shows the commit's text (plain text: the markdown renderer is styled for the light
  chat bubbles, this window is dark). Show in folder reveals the file through the same
  revealInFolder the music player uses. Reloads when a commit is approved in this group.
-->

<script lang="ts">
  import { untrack } from 'svelte';
  import { revealItemInDir } from '@tauri-apps/plugin-opener';
  import { getGroupKnowledgeCommit, groupKnowledgeChanged, listGroupKnowledge } from '$lib/coreService';
  import { revealInFolder } from '$lib/utils/revealInFolder';
  import {
    approvedByLabel,
    commitDateLabel,
    newestFirst,
    refreshesGroup,
    type GroupKnowledgeEntry,
  } from '$lib/utils/groupKnowledge';

  let { groupId, nameOf }: { groupId: string; nameOf: (nodeId: string) => string } = $props();

  let entries = $state<GroupKnowledgeEntry[]>([]);
  let loading = $state(false);
  let listError = $state('');
  let openId = $state<string | null>(null);
  let content = $state('');
  let contentLoading = $state(false);
  let contentError = $state('');
  let revealError = $state<Record<string, string>>({});

  let loadSeq = 0;  // only the newest request may write: a stale answer writes nothing

  async function load(id: string) {
    const seq = ++loadSeq;
    loading = true;
    listError = '';
    try {
      const result = await listGroupKnowledge(id);
      if (seq !== loadSeq || id !== groupId) return;  // another request or group took over
      if (result?.status === 'success') {
        entries = newestFirst(result.commits || []);
      } else {
        entries = [];
        listError = result?.message || 'Could not read the group knowledge';
      }
    } catch (e) {
      if (seq !== loadSeq || id !== groupId) return;
      listError = `Could not read the group knowledge: ${e}`;
    } finally {
      if (seq === loadSeq) loading = false;
    }
  }

  async function toggle(entry: GroupKnowledgeEntry) {
    const key = entry.file_name;
    if (openId === key) {
      openId = null;
      return;
    }
    const forGroup = groupId;
    openId = key;
    content = '';
    contentError = '';
    contentLoading = true;
    try {
      const result = await getGroupKnowledgeCommit(forGroup, entry.commit_id);
      if (openId !== key || groupId !== forGroup) return;
      if (result?.status === 'success') content = result.content || '';
      else contentError = result?.message || 'Could not read the commit';
    } catch (e) {
      if (openId !== key || groupId !== forGroup) return;
      contentError = `Could not read the commit: ${e}`;
    } finally {
      if (openId === key) contentLoading = false;
    }
  }

  async function showInFolder(entry: GroupKnowledgeEntry) {
    const failure = await revealInFolder(entry.path, revealItemInDir);
    revealError = { ...revealError, [entry.file_name]: failure || '' };
  }

  $effect(() => {
    const id = groupId;
    openId = null;
    revealError = {};
    if (id) load(id);
  });

  // React to a NEW store event only: the store keeps the last one, and a group switch must
  // not replay it (the first effect already loads on a switch).
  let lastEvent: unknown = $groupKnowledgeChanged;  // an event already in the store before mount is not new
  $effect(() => {
    const event = $groupKnowledgeChanged;
    if (event === lastEvent) return;
    lastEvent = event;
    const id = untrack(() => groupId);
    if (refreshesGroup(event, id)) load(id);
  });
</script>

<div class="section">
  <div class="section-header">
    <h3>Group knowledge</h3>
    <button class="btn-refresh" onclick={() => load(groupId)} disabled={loading} title="Reload the list">
      {loading ? '...' : 'Reload'}
    </button>
  </div>
  {#if listError}
    <p class="hint error">{listError}</p>
  {:else if !loading && entries.length === 0}
    <p class="hint">No knowledge commit approved in this group yet.</p>
  {/if}
  <ul class="commit-list">
    {#each entries as entry (entry.file_name)}
      <li class="commit">
        <button class="commit-row" onclick={() => toggle(entry)} aria-expanded={openId === entry.file_name}>
          <span class="topic">{entry.topic || entry.file_name}</span>
          <span class="meta">
            {commitDateLabel(entry.timestamp)} · by {entry.author ? nameOf(entry.author) : 'unknown'}
            · approved by {approvedByLabel(entry.approved_by, nameOf)}
          </span>
        </button>
        <div class="commit-actions">
          <button class="btn-reveal" onclick={() => showInFolder(entry)} title={entry.path}>Show in folder</button>
          {#if revealError[entry.file_name]}
            <span class="hint error">{revealError[entry.file_name]}</span>
          {/if}
        </div>
        {#if openId === entry.file_name}
          {#if contentError}
            <p class="hint error">{contentError}</p>
          {:else}
            <pre class="commit-text">{contentLoading ? '...' : content || '(empty)'}</pre>
          {/if}
        {/if}
      </li>
    {/each}
  </ul>
</div>

<style>
  .section {
    margin-bottom: 16px;
  }

  .section-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 8px;
  }

  .section-header h3 {
    margin: 0;
    font-size: 0.9rem;
    color: #a6adc8;
    font-weight: 600;
  }

  .btn-refresh,
  .btn-reveal {
    padding: 3px 8px;
    border: 1px solid #45475a;
    border-radius: 4px;
    background: transparent;
    color: #89b4fa;
    cursor: pointer;
    font-size: 0.72rem;
    font-weight: 600;
  }

  .btn-refresh:hover,
  .btn-reveal:hover {
    background: #313244;
    border-color: #89b4fa;
  }

  .hint {
    margin: 4px 0;
    font-size: 0.75rem;
    color: #6c7086;
  }

  .hint.error {
    color: #f38ba8;
  }

  .commit-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .commit {
    padding: 6px 8px;
    background: #313244;
    border: 1px solid #45475a;
    border-radius: 6px;
  }

  .commit-row {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 2px;
    width: 100%;
    padding: 0;
    border: none;
    background: transparent;
    text-align: left;
    cursor: pointer;
  }

  .topic {
    font-size: 0.85rem;
    color: #cdd6f4;
    font-weight: 600;
  }

  .meta {
    font-size: 0.72rem;
    color: #a6adc8;
    overflow-wrap: anywhere;
  }

  .commit-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 4px;
  }

  .commit-text {
    margin: 6px 0 0;
    padding: 8px;
    max-height: 320px;
    overflow: auto;
    background: #1e1e2e;
    border-radius: 4px;
    color: #cdd6f4;
    font-size: 0.78rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
