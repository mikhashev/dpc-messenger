<!-- GroupSettingsDialog.svelte - View/edit group settings and manage members -->
<!--
  A window the viewer can drag by its header and resize by the corner handle, as
  the Agent map is; its box is remembered in localStorage (utils/windowGeometry.ts),
  and the dialog works without it. The content scrolls inside when the box is small.
-->

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { getConversationSettings, setConversationPersistHistory, setGroupAgentChainUnlimited, updateGroupTopic } from '$lib/coreService';
  import GroupKnowledgeList from './GroupKnowledgeList.svelte';
  import GroupAudienceSelect from './GroupAudienceSelect.svelte';
  import { logAction } from '$lib/utils/actionLog';
  import {
    GROUP_SETTINGS_WINDOW,
    clampRect,
    loadWindowState,
    moveRect,
    resizeRect,
    saveWindowState,
    type WindowRect,
  } from '$lib/utils/windowGeometry';

  export let open: boolean = false;
  export let group: {
    group_id: string;
    name: string;
    topic?: string;
    created_by: string;
    members: string[];
    agents?: Record<string, string[]>;
  } | null = null;
  export let selfNodeId: string = '';
  export let connectedPeers: Array<{ node_id: string; name: string }> = [];
  export let peerDisplayNames: Map<string, string> = new Map();
  /** Empty until a status arrived: then nobody is said to be offline. */
  export let offlineMembers: string[] = [];
  export let nodeAgents: Array<{ agent_id: string; name: string; provider_alias: string }> = [];
  export let autoTranscribeEnabled: boolean = true;
  export let whisperModelLoading: boolean = false;

  const dispatch = createEventDispatcher();

  let showAddMember = false;
  let persistHistory: boolean = true;  // Groups default to persisting history
  let agentChainUnlimited: boolean = false;
  let agentChainError = '';
  let settingsLoaded: boolean = false;
  let editingTopic = false;
  let editTopicValue = '';
  let savingTopic = false;

  // Peers that are connected but not yet in the group
  $: availablePeers = connectedPeers.filter(
    p => group && !group.members.includes(p.node_id)
  );

  $: isCreator = group?.created_by === selfNodeId;

  // Load settings when group changes
  $: if (group?.group_id && open) {
    loadSettings();
  }

  async function loadSettings() {
    if (!group?.group_id) return;
    try {
      const result = await getConversationSettings(group.group_id);
      if (result?.status === 'success' && result.settings) {
        persistHistory = result.settings.persist_history ?? true;
        agentChainUnlimited = result.settings.agent_chain_unlimited === true;
        agentChainError = '';
        settingsLoaded = true;
      }
    } catch (e) {
      console.error('Failed to load conversation settings:', e);
    }
  }

  async function togglePersistHistory() {
    if (!group?.group_id) return;
    try {
      const newValue = !persistHistory;
      const result = await setConversationPersistHistory(group.group_id, newValue);
      if (result?.status === 'success') {
        persistHistory = newValue;
        dispatch('settingsChanged', { group_id: group.group_id, persist_history: newValue });
      }
    } catch (e) {
      console.error('Failed to update persistence setting:', e);
    }
  }

  async function toggleAgentChainUnlimited(event: Event) {
    if (!group?.group_id) return;
    const box = event.currentTarget as HTMLInputElement;
    agentChainError = '';
    try {
      const result = await setGroupAgentChainUnlimited(group.group_id, box.checked);
      if (result?.status !== 'success') throw new Error(result?.message || 'the backend did not answer');
      agentChainUnlimited = box.checked;
    } catch (e) {
      box.checked = agentChainUnlimited;
      agentChainError = `Not saved: ${e instanceof Error ? e.message : e}`;
    }
  }

  function getMemberName(nodeId: string): string {
    if (nodeId === selfNodeId) return 'You';
    return peerDisplayNames.get(nodeId) || nodeId.slice(0, 20) + '...';
  }

  function handleAddMember(nodeId: string) {
    dispatch('addMember', { group_id: group?.group_id, node_id: nodeId });
    showAddMember = false;
  }

  function handleRemoveMember(nodeId: string) {
    dispatch('removeMember', { group_id: group?.group_id, node_id: nodeId });
  }

  let localAgentIds: string[] = [];
  let agentsDirty = false;

  $: if (open && group) {
    localAgentIds = [...(group.agents?.[selfNodeId] || [])];
    agentsDirty = false;
  }

  function isAgentEnabled(agentId: string): boolean {
    return localAgentIds.includes(agentId);
  }

  function toggleAgent(agentId: string) {
    if (localAgentIds.includes(agentId)) {
      localAgentIds = localAgentIds.filter(id => id !== agentId);
    } else {
      localAgentIds = [...localAgentIds, agentId];
    }
    const saved = group?.agents?.[selfNodeId] || [];
    agentsDirty = JSON.stringify([...localAgentIds].sort()) !== JSON.stringify([...saved].sort());
  }

  function saveAgents() {
    if (!group) return;
    dispatch('updateAgents', { group_id: group.group_id, agent_ids: localAgentIds });
    agentsDirty = false;
  }

  // --- External agents -----------------------------------------------------
  // An external harness (Claude Code and the like) has no folder under
  // ~/.dpc/agents, so it cannot appear in the list above — it is identified by
  // the tag typed here and stored as `ext:<tag>` in this node's slot of the
  // group. Registering it is what lets one machine be addressed rather than
  // every machine running a bridge under the same name.
  const EXT = 'ext:';
  let newTag = '';
  let tagError = '';

  $: externalTags = localAgentIds
    .filter(id => id.startsWith(EXT))
    .map(id => id.slice(EXT.length));

  // Mention routing parses @(\w+)\b, so a tag is addressable only as far as its
  // first non-word character, and the interface would show the full name and look
  // correct. A pasted tag can also carry a character that renders as nothing, in
  // which case the refusal has to name the code point or it names nothing at all.
  const INVISIBLE = /[\p{Cf}\u200B-\u200D\u2060\uFEFF]/gu;
  const cleanTag = (raw: string) => raw.trim().replace(INVISIBLE, '').trim();

  function validateTag(tag: string): string {
    const t = cleanTag(tag);
    if (!t) return 'Enter a tag';
    if (!/^\w+$/u.test(t)) {
      const bad = [...t].find(c => !/\w/u.test(c)) ?? '';
      const code = 'U+' + (bad.codePointAt(0) ?? 0).toString(16).toUpperCase().padStart(4, '0');
      const named = /\s/u.test(bad) ? 'a space' : '«' + bad + '» (' + code + ')';
      const reach = t.match(/^\w+/u)?.[0];
      return 'Letters, digits and underscore only. Mention routing stops at ' + named
           + ', so ' + (reach
               ? '«' + t + '» would answer to «@' + reach + '» and share it with every '
                 + 'agent whose tag starts the same way'
               : '«' + t + '» would not be reached by any mention at all');
    }
    if (externalTags.some(x => x.toLowerCase() === t.toLowerCase())) return 'Already added';
    return '';
  }

  function addExternalAgent() {
    const t = cleanTag(newTag);
    tagError = validateTag(t);
    if (tagError) return;
    localAgentIds = [...localAgentIds, EXT + t];
    newTag = '';
    const saved = group?.agents?.[selfNodeId] || [];
    agentsDirty = JSON.stringify([...localAgentIds].sort()) !== JSON.stringify([...saved].sort());
  }

  function removeExternalAgent(tag: string) {
    localAgentIds = localAgentIds.filter(id => id !== EXT + tag);
    const saved = group?.agents?.[selfNodeId] || [];
    agentsDirty = JSON.stringify([...localAgentIds].sort()) !== JSON.stringify([...saved].sort());
  }

  function startEditTopic() {
    editTopicValue = group?.topic || '';
    editingTopic = true;
  }

  async function saveTopic() {
    if (!group) return;
    savingTopic = true;
    try {
      const result = await updateGroupTopic(group.group_id, editTopicValue);
      if (result?.status === 'success') {
        group.topic = editTopicValue;
        editingTopic = false;
      }
    } catch (e) {
      console.error('Failed to update topic:', e);
    } finally {
      savingTopic = false;
    }
  }

  // Leave / Delete: the parent asks for confirmation, runs the action and
  // closes this dialog only when it went through.
  function handleLeaveGroup() {
    dispatch('leaveGroup', { group_id: group?.group_id });
  }

  function handleDeleteGroup() {
    dispatch('deleteGroup', { group_id: group?.group_id });
  }

  // The window: its box, and the gesture under the pointer.
  const limits = GROUP_SETTINGS_WINDOW.limits;
  let rect: WindowRect = { x: 0, y: 0, width: 0, height: 0 };
  let placed = false;
  let gesture: { kind: 'move' | 'resize'; px: number; py: number; start: WindowRect } | null = null;

  const viewport = () => ({ width: window.innerWidth, height: window.innerHeight });
  function storage(): Storage | null {
    try {
      return window.localStorage;
    } catch {
      return null;
    }
  }
  const remember = () => saveWindowState(storage(), { rect, minimised: false }, GROUP_SETTINGS_WINDOW);

  // Each opening takes the remembered box, fitted to the viewport as it is now;
  // a change to the group while open leaves the box where the viewer put it.
  $: if (open && group) {
    if (!placed) {
      rect = loadWindowState(storage(), viewport(), GROUP_SETTINGS_WINDOW).rect;
      placed = true;
    }
  } else {
    placed = false;
  }

  function beginGesture(e: PointerEvent, kind: 'move' | 'resize') {
    if (e.button !== 0) return;
    if (kind === 'move' && (e.target as HTMLElement).closest('button')) return;
    gesture = { kind, px: e.clientX, py: e.clientY, start: { ...rect } };
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    e.preventDefault();
  }

  function moveGesture(e: PointerEvent) {
    if (!gesture) return;
    const dx = e.clientX - gesture.px;
    const dy = e.clientY - gesture.py;
    rect = gesture.kind === 'move'
      ? moveRect(gesture.start, dx, dy, viewport(), false, limits)
      : resizeRect(gesture.start, dx, dy, viewport(), limits);
  }

  function endGesture(e: PointerEvent) {
    if (!gesture) return;
    gesture = null;
    const el = e.currentTarget as HTMLElement;
    if (el.hasPointerCapture?.(e.pointerId)) el.releasePointerCapture(e.pointerId);
    remember();
  }

  function refit() {
    if (open) rect = clampRect(rect, viewport(), false, limits);
  }

  function handleClose() {
    showAddMember = false;
    agentsDirty = false;
    editingTopic = false;
    open = false;
  }
</script>

<svelte:window on:resize={refit} />

{#if open && group}
  <div class="modal-overlay" role="presentation">
    <div
      class="modal"
      role="dialog"
      aria-labelledby="settings-title"
      tabindex="-1"
      style="left: {rect.x}px; top: {rect.y}px; width: {rect.width}px; height: {rect.height}px"
    >
      <div
        class="modal-header"
        role="presentation"
        title="Drag to move"
        on:pointerdown={(e) => beginGesture(e, 'move')}
        on:pointermove={moveGesture}
        on:pointerup={endGesture}
        on:pointercancel={endGesture}
      >
        <h2 id="settings-title">Group Settings</h2>
        <button class="close-btn" on:click={handleClose} title="Close">&times;</button>
      </div>

      <div class="modal-body">
        <!-- Group Info -->
        <div class="section">
          <div class="info-row">
            <span class="label">Name</span>
            <span class="value">{group.name}</span>
          </div>
          <div class="info-row topic-row">
            <span class="label">Topic</span>
            {#if editingTopic}
              <div class="topic-edit">
                <textarea
                  class="topic-textarea"
                  bind:value={editTopicValue}
                  rows="3"
                  maxlength="15000"
                  placeholder="Group topic or description..."
                ></textarea>
                <span class="topic-char-count">{editTopicValue.length}/15000</span>
                <div class="topic-actions">
                  <button class="btn-topic-save" on:click={saveTopic} disabled={savingTopic}>
                    {savingTopic ? '...' : 'Save'}
                  </button>
                  <button class="btn-topic-cancel" on:click={() => editingTopic = false}>Cancel</button>
                </div>
              </div>
            {:else}
              {#if isCreator}
                <span class="value topic-value" on:click={startEditTopic} on:keydown={e => e.key === 'Enter' && startEditTopic()} role="button" tabindex="0" title="Click to edit">
                  {group.topic || '(click to add topic)'}
                </span>
              {:else}
                <span class="value">{group.topic || '(no topic)'}</span>
              {/if}
            {/if}
          </div>
        </div>

        <!-- History Settings (v0.21.0) -->
        <div class="section">
          <div class="section-header">
            <h3>History</h3>
          </div>
          <div class="toggle-row">
            <label class="toggle-label">
              <input
                type="checkbox"
                checked={persistHistory}
                on:change={togglePersistHistory}
              />
              <span class="toggle-text">
                Save conversation history
                {#if !persistHistory}
                  <span class="toggle-hint">(ephemeral - cleared on restart)</span>
                {/if}
              </span>
            </label>
          </div>
        </div>

        <!-- Audience mark (ADR-049 Decision 8): the same control as the chat header -->
        <div class="section">
          <div class="section-header">
            <h3>Audience</h3>
          </div>
          <div class="toggle-row">
            <GroupAudienceSelect groupId={group.group_id} className="audience-select" />
          </div>
        </div>

        <!-- Voice Transcription -->
        <div class="section">
          <div class="section-header">
            <h3>Voice</h3>
          </div>
          <div class="toggle-row">
            <label class="toggle-label">
              <input
                type="checkbox"
                checked={autoTranscribeEnabled}
                on:change={() => dispatch('toggleAutoTranscribe')}
                disabled={whisperModelLoading}
              />
              <span class="toggle-text">
                Auto Transcribe
                {#if whisperModelLoading}
                  <span class="toggle-hint">(loading model...)</span>
                {/if}
              </span>
            </label>
          </div>
        </div>

        <!-- Members -->
        <div class="section">
          <div class="section-header">
            <h3>Members ({group.members?.length || 0})</h3>
            {#if availablePeers.length > 0}
              <button
                class="btn-add"
                on:click={() => showAddMember = !showAddMember}
              >
                {showAddMember ? 'Cancel' : '+ Add'}
              </button>
            {/if}
          </div>

          <!-- Add Member Panel -->
          {#if showAddMember}
            <div class="add-member-panel">
              {#each availablePeers as peer}
                <button
                  class="peer-option"
                  on:click={() => handleAddMember(peer.node_id)}
                  title={peer.node_id}
                >
                  <span class="peer-add-icon">+</span>
                  <span>{peer.name}</span>
                </button>
              {/each}
            </div>
          {/if}

          <!-- Member List -->
          <div class="member-list">
            {#each group.members as memberId}
              <div class="member-row">
                <span class="member-name">
                  {getMemberName(memberId)}
                  {#if memberId === group.created_by}
                    <span class="creator-badge">creator</span>
                  {/if}
                  {#if offlineMembers.includes(memberId)}
                    <span class="offline-note">offline</span>
                  {/if}
                </span>
                {#if isCreator && memberId !== selfNodeId}
                  <button
                    class="btn-remove"
                    on:click={() => handleRemoveMember(memberId)}
                    title="Remove from group"
                  >
                    &times;
                  </button>
                {/if}
              </div>
            {/each}
          </div>
        </div>

        <!-- Agents (ADR-023 Task 08) -->
        {#if nodeAgents.length > 0}
          <div class="section">
            <div class="section-header">
              <h3>Agents</h3>
            </div>
            <div class="member-list">
              {#each nodeAgents as agent}
                <div class="member-row">
                  <label class="toggle-label" style="flex: 1;">
                    <input
                      type="checkbox"
                      checked={isAgentEnabled(agent.agent_id)}
                      on:change={() => toggleAgent(agent.agent_id)}
                    />
                    <span class="toggle-text">
                      {agent.name}
                      <span class="agent-provider-hint">{agent.provider_alias}</span>
                    </span>
                  </label>
                </div>
              {/each}
            </div>
          </div>
        {/if}

        <!-- External agents: a bridge has no folder id, only the tag typed here -->
        <div class="section">
          <div class="section-header">
            <h3>External agents</h3>
          </div>
          <p class="ext-hint">
            A Claude Code bridge or any harness answering over the local API. Registering
            it here is what makes <code>@tag</code> reach this machine and not every
            machine running the same name. Setup for a new agent:
            <a
              href="https://github.com/mikhashev/dpc-messenger/blob/main/docs/agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md"
              target="_blank"
              rel="noopener noreferrer"
            >External Agent Integration Guide</a>.
          </p>

          <div class="member-list">
            {#each externalTags as tag}
              <div class="member-row">
                <span class="toggle-text">@{tag}</span>
                <button
                  class="btn-ext-remove"
                  title="Remove"
                  on:click={() => removeExternalAgent(tag)}
                >×</button>
              </div>
            {:else}
              <p class="ext-empty">
                None registered. This node still answers to its configured display name
                alone — and so does every other node carrying that name.
              </p>
            {/each}
          </div>

          <div class="ext-add">
            <input
              type="text"
              class="ext-input"
              bind:value={newTag}
              placeholder="tag, e.g. CC_win"
              on:input={() => (tagError = '')}
              on:keydown={(e) => { if (e.key === 'Enter') addExternalAgent(); }}
            />
            <button class="btn-ext-add" on:click={addExternalAgent}>Add</button>
          </div>
          {#if tagError}
            <p class="ext-error">{tagError}</p>
          {/if}
        </div>

        <div class="section">
          <div class="section-header">
            <h3>Agents without a person</h3>
          </div>
          <div class="toggle-row">
            <label class="toggle-label">
              <input
                type="checkbox"
                checked={agentChainUnlimited}
                on:change={toggleAgentChainUnlimited}
              />
              <span class="toggle-text">
                Let agents go on without me
                <span class="toggle-hint">
                  Off: agents of this node stop after calling each other 5 times in a row, until a
                  person writes here. On: they go on until you press Stop or turn this off, and
                  every turn spends tokens.
                </span>
              </span>
            </label>
          </div>
          {#if agentChainError}
            <p class="ext-error">{agentChainError}</p>
          {/if}
        </div>

        <!-- Save Button -->
        {#if agentsDirty}
          <div class="save-row">
            <button class="btn-save" on:click={saveAgents}>Save</button>
          </div>
        {/if}

        <!-- Group knowledge: the commits this group approved (ADR-056) -->
        <GroupKnowledgeList groupId={group.group_id} nameOf={getMemberName} />

        <!-- Danger zone: Leave (member) or Delete (creator) -->
        <div class="section danger-zone">
          <div class="section-header">
            <h3>Danger zone</h3>
          </div>
          {#if isCreator}
            <p class="danger-hint">
              Deleting the group removes its messages and data for every member.
              Each member keeps a copy of the group knowledge, moved out of the group's folder.
            </p>
            <button class="btn-danger" on:click={(e) => { logAction('delete', group?.group_id, e); handleDeleteGroup(); }}>Delete group</button>
          {:else}
            <p class="danger-hint">
              Leaving deletes this group's history and received files from this device only.
              Other members keep theirs. The group knowledge is kept, moved out of the group's folder.
            </p>
            <button class="btn-danger" on:click={(e) => { logAction('leave_group', group?.group_id, e); handleLeaveGroup(); }}>Leave group</button>
          {/if}
        </div>
      </div>
      <div
        class="resize-handle"
        role="presentation"
        title="Drag to resize"
        on:pointerdown={(e) => beginGesture(e, 'resize')}
        on:pointermove={moveGesture}
        on:pointerup={endGesture}
        on:pointercancel={endGesture}
      ></div>
    </div>
  </div>
{/if}

<style>
  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.6);
    z-index: 1000;
  }

  .modal {
    position: fixed;
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    background: #1e1e2e;
    border: 1px solid #45475a;
    border-radius: 12px;
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.4);
  }

  .modal-header {
    flex: 0 0 auto;
    padding: 16px 20px;
    border-bottom: 1px solid #45475a;
    display: flex;
    justify-content: space-between;
    align-items: center;
    cursor: move;
    user-select: none;
    touch-action: none;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.1rem;
    color: #cdd6f4;
  }

  .close-btn {
    background: transparent;
    border: none;
    color: #6c7086;
    font-size: 1.4rem;
    cursor: pointer;
    padding: 0 4px;
    line-height: 1;
  }

  .close-btn:hover {
    color: #cdd6f4;
  }

  .modal-body {
    flex: 1 1 auto;
    min-height: 0;
    overflow: auto;
    padding: 16px 20px;
  }

  .resize-handle {
    position: absolute;
    right: 0;
    bottom: 0;
    width: 18px;
    height: 18px;
    cursor: nwse-resize;
    touch-action: none;
    background: linear-gradient(135deg, transparent 0 50%, #6c7086 50% 56%, transparent 56% 70%, #6c7086 70% 76%, transparent 76%);
    border-bottom-right-radius: 12px;
  }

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

  .info-row {
    display: flex;
    gap: 8px;
    align-items: baseline;
    margin-bottom: 6px;
  }

  .label {
    font-size: 0.75rem;
    color: #6c7086;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    min-width: 50px;
    flex-shrink: 0;
  }

  .value {
    font-size: 0.9rem;
    color: #cdd6f4;
  }

  .btn-add {
    padding: 4px 10px;
    border: 1px solid #45475a;
    border-radius: 4px;
    background: transparent;
    color: #89b4fa;
    cursor: pointer;
    font-size: 0.75rem;
    font-weight: 600;
  }

  .btn-add:hover {
    background: #313244;
    border-color: #89b4fa;
  }

  .save-row {
    display: flex;
    justify-content: flex-end;
    padding: 8px 0 0;
  }

  .btn-save {
    padding: 8px 24px;
    border: none;
    border-radius: 6px;
    background: #89b4fa;
    color: #1e1e2e;
    cursor: pointer;
    font-size: 0.85rem;
    font-weight: 600;
  }

  .btn-save:hover {
    background: #74c7ec;
  }

  .add-member-panel {
    display: flex;
    flex-direction: column;
    gap: 4px;
    margin-bottom: 8px;
    padding: 8px;
    background: #313244;
    border-radius: 6px;
    border: 1px solid #45475a;
  }

  .peer-option {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 6px 10px;
    border: 1px solid #45475a;
    border-radius: 4px;
    background: #1e1e2e;
    color: #cdd6f4;
    cursor: pointer;
    font-size: 0.85rem;
    text-align: left;
  }

  .peer-option:hover {
    border-color: #a6e3a1;
    background: #2d3a2d;
  }

  .peer-add-icon {
    color: #a6e3a1;
    font-weight: bold;
  }

  .member-list {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .member-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 10px;
    background: #313244;
    border-radius: 6px;
    border: 1px solid #45475a;
  }

  .ext-hint {
    margin: 0 0 8px;
    font-size: 12px;
    color: #a6adc8;
    line-height: 1.45;
  }

  .ext-hint a {
    color: #0088cc;
    text-decoration: none;
  }

  .ext-hint a:hover {
    text-decoration: underline;
  }

  .ext-empty {
    margin: 0;
    padding: 8px 10px;
    font-size: 12px;
    color: #a6adc8;
    background: #313244;
    border: 1px dashed #45475a;
    border-radius: 6px;
    line-height: 1.45;
  }

  .ext-add {
    display: flex;
    gap: 8px;
    margin-top: 8px;
  }

  .ext-input {
    flex: 1;
    padding: 8px 10px;
    background: #1e1e2e;
    color: #cdd6f4;
    border: 1px solid #45475a;
    border-radius: 6px;
    font-family: inherit;
    font-size: 13px;
  }

  .ext-input:focus {
    outline: none;
    border-color: #89b4fa;
  }

  .btn-ext-add {
    padding: 8px 14px;
    background: #89b4fa;
    color: #1e1e2e;
    border: none;
    border-radius: 6px;
    font-weight: 600;
    font-size: 13px;
    cursor: pointer;
  }

  .btn-ext-add:hover { background: #74a8f7; }

  .btn-ext-remove {
    background: none;
    border: none;
    color: #a6adc8;
    font-size: 18px;
    line-height: 1;
    cursor: pointer;
    padding: 0 4px;
  }

  .btn-ext-remove:hover { color: #f38ba8; }

  .ext-error {
    margin: 8px 0 0;
    font-size: 12px;
    color: #f38ba8;
    line-height: 1.45;
  }

  .member-name {
    font-size: 0.85rem;
    color: #cdd6f4;
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .offline-note {
    font-size: 0.75rem;
    color: #a6adc8;
  }

  .creator-badge {
    font-size: 0.65rem;
    color: #f9e2af;
    background: rgba(249, 226, 175, 0.1);
    padding: 1px 6px;
    border-radius: 3px;
    border: 1px solid rgba(249, 226, 175, 0.3);
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }

  .btn-remove {
    background: transparent;
    border: none;
    color: #6c7086;
    font-size: 1.2rem;
    cursor: pointer;
    padding: 0 4px;
    line-height: 1;
  }

  .btn-remove:hover {
    color: #f38ba8;
  }

  .toggle-row {
    padding: 8px 10px;
    background: #313244;
    border-radius: 6px;
    border: 1px solid #45475a;
  }

  .toggle-label {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    cursor: pointer;
  }

  .toggle-label input[type="checkbox"] {
    margin-top: 3px;
    width: 16px;
    height: 16px;
    cursor: pointer;
    accent-color: #89b4fa;
  }

  .toggle-text {
    font-size: 0.85rem;
    color: #cdd6f4;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .toggle-hint {
    font-size: 0.75rem;
    color: #6c7086;
    font-style: italic;
  }
  .agent-provider-hint {
    font-size: 0.8em;
    color: #888;
    margin-left: 0.5em;
  }
  .topic-row {
    align-items: flex-start;
  }
  .topic-value {
    cursor: pointer;
    border-bottom: 1px dashed #45475a;
    padding-bottom: 2px;
  }
  .topic-value:hover {
    border-bottom-color: #89b4fa;
    color: #89b4fa;
  }
  .topic-edit {
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .topic-textarea {
    width: 100%;
    background: #313244;
    border: 1px solid #45475a;
    border-radius: 6px;
    color: #cdd6f4;
    font-size: 0.85rem;
    padding: 8px;
    resize: vertical;
    font-family: inherit;
  }
  .topic-textarea:focus {
    outline: none;
    border-color: #89b4fa;
  }
  .topic-actions {
    display: flex;
    gap: 6px;
    justify-content: flex-end;
  }
  .btn-topic-save {
    padding: 4px 12px;
    border: none;
    border-radius: 4px;
    background: #89b4fa;
    color: #1e1e2e;
    cursor: pointer;
    font-size: 0.75rem;
    font-weight: 600;
  }
  .btn-topic-save:hover { background: #74c7ec; }
  .btn-topic-save:disabled { opacity: 0.5; cursor: default; }
  .btn-topic-cancel {
    padding: 4px 12px;
    border: 1px solid #45475a;
    border-radius: 4px;
    background: transparent;
    color: #6c7086;
    cursor: pointer;
    font-size: 0.75rem;
  }
  .btn-topic-cancel:hover { color: #cdd6f4; border-color: #6c7086; }
  .danger-zone {
    margin-top: 20px;
    padding-top: 12px;
    border-top: 1px solid #45475a;
  }
  .danger-hint {
    margin: 0 0 8px;
    font-size: 12px;
    color: #a6adc8;
    line-height: 1.45;
  }
  .btn-danger {
    padding: 8px 16px;
    border: 1px solid #f38ba8;
    border-radius: 6px;
    background: transparent;
    color: #f38ba8;
    cursor: pointer;
    font-size: 0.85rem;
    font-weight: 600;
  }
  .btn-danger:hover {
    background: #f38ba8;
    color: #1e1e2e;
  }
  .toggle-row :global(.audience-select) {
    background: #1e1e2e;
    color: #cdd6f4;
    border: 1px solid #45475a;
    border-radius: 4px;
    padding: 4px 8px;
  }
  .topic-char-count {
    font-size: 0.7rem;
    color: #6c7086;
    text-align: right;
  }
</style>
