<!-- FirewallEditor.svelte -->
<!-- View and manage firewall access control rules -->

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { sendCommand, blockedNodeIds, firewallRulesUpdated, getMusicCapabilities } from '$lib/coreService';
  import { unblockPeer } from '$lib/services/blockedPeers';
  import type { CachedPeerRow } from '$lib/utils/cachedPeers';
  import AgentPermissionsPanel from './AgentPermissionsPanel.svelte';
  import InferenceSharingEditor from './InferenceSharingEditor.svelte';
  import AgentNodeSettings from '$lib/panels/AgentNodeSettings.svelte';
  import type { ComputeRules } from './inferenceSharing';
  import {
    MUSIC_STEP_CHOICES,
    adapterChoices,
    linesToList,
    musicRulesForForm,
    peerWaitProblem,
    toggleListed,
    type MusicRules,
  } from './musicSharing';
  import type { MusicCapabilities } from '$lib/utils/musicCreate';
  import { confirmAsync } from '$lib/utils/dialog';
  import { logAction } from '$lib/utils/actionLog';
  import { PROVED_CONNECTION_ALLOW_VALUES, SEND_LIMIT_DEFAULT_MB, provedConnectionEntry, sendLimitMb, setProvedConnectionRule, setSendLimitMb } from '$lib/fileTransferPermission';
  import { rememberedEntryLine, withCurrentRemembered, type RememberedEntry } from '$lib/extractionConsent';
  import {
    NODE_OWN_NODE_GROUP_HINT,
    copyWithoutOwnNodeGroup,
    nodeOwnNodeGroup,
    ownNodeGroupClearedNotice,
    withNodeOwnNodeGroup,
    withoutRemovedOwnNodeGroup,
  } from '$lib/utils/ownNodeGroup';
  import {
    FIREWALL_WINDOW,
    centredRect,
    clampRect,
    parseWindowState,
    resizeRect,
    saveWindowState,
    type WindowRect,
  } from '$lib/utils/windowGeometry';

  export let open: boolean = false;

  const dispatch = createEventDispatcher();

  type FirewallRules = {
    _comment?: string;
    hub?: Record<string, string>;
    node_groups?: Record<string, string[]>;
    file_groups?: Record<string, string[]>;
    // The block's shape is owned by inferenceSharing.ts, beside the component
    // that edits it, and mirrors firewall.py's `_parse_compute_settings`.
    compute?: ComputeRules;
    transcription?: {
      _comment?: string;
      enabled: boolean;
      allow_nodes: string[];
      allow_groups: string[];
      allowed_models: string[];
      // The other direction: who may receive THIS node's audio. Optional
      // because a rules file written before it existed is still valid.
      send_to_nodes?: string[];
      send_to_groups?: string[];
    };
    // ADR-054: which music steps a peer may run on this node's engines. Absent = off.
    music?: MusicRules;
    dpc_agent?: {
      _comment?: string;
      enabled: boolean;
      personal_context_access: boolean;
      device_context_access: boolean;
      human_knowledge_access: boolean;
      tools: {
        [key: string]: boolean | undefined;
      };
      sandbox_extensions?: {
        _comment?: string;
        read_only?: string[];
        read_write?: string[];
      };
      history?: {
        preserve_on_reset: boolean;
        max_archived_sessions: number;
        archive_include_groups?: boolean;
      };
      // ADR-056: true when absent; the owner's turns read the agent's groups' knowledge.
      memory?: {
        include_group_knowledge?: boolean;
        [key: string]: unknown;
      };
    };
    agent_profiles?: Record<string, {
      _comment?: string;
      enabled: boolean;
      personal_context_access: boolean;
      device_context_access: boolean;
      human_knowledge_access: boolean;
      tools?: {
        [key: string]: boolean | undefined;
      };
      sandbox_extensions?: {
        read_only?: string[];
        read_write?: string[];
      };
      history?: {
        preserve_on_reset: boolean;
        max_archived_sessions: number;
        archive_include_groups?: boolean;
      };
      // ADR-056: true when absent; the owner's turns read the agent's groups' knowledge.
      memory?: {
        include_group_knowledge?: boolean;
        [key: string]: unknown;
      };
    }>;
    file_transfer?: {
      _comment?: string;
      max_size_mb?: number; // what this node sends; the entries below bound what it receives
      proved_connection?: Record<string, any>;
      groups?: Record<string, any>;
      nodes?: Record<string, any>;
    };
    image_transfer?: {
      _comment?: string;
      auto_accept_threshold_mb: number;
      allowed_sources: string[];
      max_size_mb: number;
      save_screenshots_to_disk: boolean;
    };
    notifications?: {
      _comment?: string;
      enabled: boolean;
      events: Record<string, boolean>;
    };
    nodes?: Record<string, Record<string, string>>;
    // Node ids refused at the door; owned by block_peer / unblock_peer, not by Save.
    blocked_nodes?: string[];
    // Extract Knowledge targets the owner chose "Don't ask again" for (backend CONSENT_TARGET_FIELDS).
    knowledge_extraction?: { send_without_asking?: RememberedEntry[] };
    groups?: Record<string, Record<string, string>>;
    ai_scopes?: Record<string, Record<string, string>>;
    device_sharing?: Record<string, Record<string, string>>;
  };

  // Agent management state
  let agents: Array<{ agent_id: string; name: string; provider_alias?: string; profile_name?: string }> = [];
  let selectedAgentId: string = 'default';
  let newProfileName: string = '';

  // CC display name (configurable via [agent_chat] cc_display_name in config.ini)
  let ccDisplayName: string = 'CC';
  let ccDisplayNameSaved: boolean = false;

  // Archive info for selected agent (loaded reactively)
  let archiveInfo: { count: number; max_sessions: number; archive_path: string; sessions: any[] } | null = null;

  $: if (selectedAgentId && selectedAgentId !== 'default' && open) {
    loadArchiveInfo(selectedAgentId);
  } else {
    archiveInfo = null;
  }

  async function loadArchiveInfo(conversationId: string) {
    try {
      const result = await sendCommand('get_session_archive_info', { conversation_id: conversationId });
      if (result.status === 'success') {
        archiveInfo = {
          count: result.count ?? 0,
          max_sessions: result.max_sessions ?? 0,
          archive_path: result.archive_path ?? '',
          sessions: result.sessions ?? [],
        };
      }
    } catch (e) {
      console.error('Failed to load archive info:', e);
    }
  }

  let rules: FirewallRules | null = null;
  let selectedTab: 'hub' | 'groups' | 'file-groups' | 'ai-scopes' | 'device-sharing' | 'compute' | 'file-transfer' | 'image-transfer' | 'notifications' | 'dpc-agent' | 'agent-profiles' | 'peers' | 'blocked' | 'knowledge-extraction' = 'hub';
  let editMode: boolean = false;
  let editedRules: FirewallRules | null = null;
  let isSaving: boolean = false;
  let saveMessage: string = '';
  let saveMessageType: 'success' | 'error' | '' = '';
  // The reasons the backend refused the last save with, one per line, kept
  // apart from the banner so a section can show the ones that concern it.
  let saveErrors: string[] = [];

  // Inline input state — replaces all prompt() calls (blocked on macOS WKWebView)
  // Node Groups tab
  let addingGroupInline: boolean = false;
  let newGroupNameInput: string = '';
  // Shown when deleting a group cleared the node's own node group (ADR-048 Amendment 2).
  let ownNodeGroupNotice: string = '';
  let addingNodeToGroupName: string | null = null;
  let newNodeIdInput: string = '';
  // File Groups tab
  let addingFileGroupInline: boolean = false;
  let newFileGroupNameInput: string = '';
  let addingPatternToFileGroupName: string | null = null;
  let newFilePatternInput: string = '';
  // AI Scopes tab
  let addingAIScopeInline: boolean = false;
  let newAIScopeNameInput: string = '';
  let addingRuleToAIScopeName: string | null = null;
  let newAIScopeRulePathInput: string = '';
  // Device Sharing tab
  let addingDevicePresetInline: boolean = false;
  let newDevicePresetNameInput: string = '';
  let addingRuleToDevicePresetName: string | null = null;
  let newDevicePresetRulePathInput: string = '';
  // File Transfer tab
  let addingFileTransferGroupInline: boolean = false;
  let newFileTransferGroupNameInput: string = '';
  let addingFileTransferNodeInline: boolean = false;
  let newFileTransferNodeIdInput: string = '';
  // Peers tab
  let addingPeerNodeInline: boolean = false;
  let newPeerNodeIdInput: string = '';
  let addingRuleToNodeId: string | null = null;
  let newNodeRulePathInput: string = '';
  let addingPeerGroupInline: boolean = false;
  let newPeerGroupNameInput: string = '';
  let addingRuleToGroupName: string | null = null;
  let newGroupRulePathInput: string = '';

  // Intermediate string variables for textarea editing (transcription sharing)
  let transcriptionAllowNodesText: string = '';
  let transcriptionAllowGroupsText: string = '';
  let transcriptionAllowedModelsText: string = '';
  let transcriptionSendToNodesText: string = '';
  let transcriptionSendToGroupsText: string = '';

  // Music sharing (ADR-054): the same textarea pattern, plus this node's adapter names from the
  // music capability report (null until it is read, or when the core cannot answer).
  let musicAllowNodesText: string = '';
  let musicAllowGroupsText: string = '';
  let musicAdaptersText: string = '';
  let musicCaps: MusicCapabilities | null = null;

  // Blocked tab: names for the blocked ids come from the known-peers cache, the same
  // `list_cached_peers` the sidebar reads. The list itself is the `blockedNodeIds` store.
  let blockedNames: Record<string, string> = {};
  let blockedNamesLoaded: boolean = false;
  let unblockingId: string | null = null;
  let unblockError: string = '';

  $: if (open && (selectedTab === 'blocked' || selectedTab === 'knowledge-extraction') && !blockedNamesLoaded) {
    loadBlockedNames();
  }
  $: if (!open) {
    blockedNamesLoaded = false;
    unblockError = '';
  }

  async function loadBlockedNames() {
    blockedNamesLoaded = true;
    try {
      const result = await sendCommand('list_cached_peers', {});
      if (result?.status === 'success' && Array.isArray(result.peers)) {
        const names: Record<string, string> = {};
        for (const row of result.peers as CachedPeerRow[]) {
          const name = (row.display_name ?? '').trim();
          if (name) names[row.node_id] = name;
        }
        blockedNames = names;
      }
    } catch (error) {
      console.error('Error loading cached peers for the Blocked tab:', error);
    }
  }

  // Knowledge Extraction tab: a remembered yes is removed in the edit session and goes with
  // Save. Save sends the list on disk minus these, so a yes remembered meanwhile survives.
  let removedRemembered: RememberedEntry[] = [];

  function removeRemembered(index: number) {
    const list = editedRules?.knowledge_extraction?.send_without_asking;
    if (!editedRules || !list) return;
    const [gone] = list.splice(index, 1);
    if (gone) removedRemembered = [...removedRemembered, gone];
    editedRules = editedRules; // trigger reactivity
  }

  // Unblock acts at once through unblock_peer; it is not part of Save. The backend
  // answers with a firewall_rules_updated broadcast that updates the store, and the
  // local copies are trimmed too so a later Save does not write the id back.
  async function unblock(nodeId: string) {
    unblockingId = nodeId;
    unblockError = '';
    try {
      const result = await unblockPeer(nodeId, sendCommand);
      if (result?.status === 'success') {
        if (rules?.blocked_nodes) rules.blocked_nodes = rules.blocked_nodes.filter(id => id !== nodeId);
        if (editedRules?.blocked_nodes) editedRules.blocked_nodes = editedRules.blocked_nodes.filter(id => id !== nodeId);
        rules = rules;
      } else {
        unblockError = result?.message || 'Unblock failed';
      }
    } catch (error) {
      unblockError = `Unblock failed: ${error}`;
    }
    unblockingId = null;
  }

  // A block or unblock rewrites the rules file (it deletes the rules that name the
  // node), so the copy shown here is read again unless the user is mid-edit. The guard
  // keeps the store's first value, which arrives before any change, from asking.
  let seenRulesEvent = false;
  $: onRulesEvent($firewallRulesUpdated);

  function onRulesEvent(event: unknown) {
    if (!seenRulesEvent) { seenRulesEvent = true; return; }
    if (event && open && rules && !editMode) loadRules();
  }

  // Load rules when modal opens
  $: if (open && !rules) {
    loadRules();
  }

  // Load agents and CC display name when modal opens and dpc-agent tab is selected
  $: if (open && selectedTab === 'dpc-agent') {
    loadAgents();
    loadCcDisplayName();
  }

  async function loadAgents() {
    try {
      const result = await sendCommand('list_agents', {});
      if (result.status === 'success' && result.agents) {
        agents = result.agents;
      } else {
        console.error('Failed to load agents:', result.message);
      }
    } catch (error) {
      console.error('Error loading agents:', error);
    }
  }

  async function loadCcDisplayName() {
    try {
      const result = await sendCommand('get_cc_config', {});
      if (result?.cc_display_name) {
        ccDisplayName = result.cc_display_name;
      }
    } catch (error) {
      console.error('Error loading CC display name:', error);
    }
  }

  async function saveCcDisplayName() {
    try {
      const result = await sendCommand('set_cc_display_name', { name: ccDisplayName });
      if (result?.status === 'success') {
        ccDisplayNameSaved = true;
        setTimeout(() => { ccDisplayNameSaved = false; }, 2000);
      }
    } catch (error) {
      console.error('Error saving CC display name:', error);
    }
  }

  // Sync transcription string variables with arrays when entering edit mode
  $: if (editMode && editedRules?.transcription) {
    transcriptionAllowNodesText = editedRules.transcription.allow_nodes.join('\n');
    transcriptionAllowGroupsText = editedRules.transcription.allow_groups.join('\n');
    transcriptionAllowedModelsText = editedRules.transcription.allowed_models.join('\n');
    transcriptionSendToNodesText = (editedRules.transcription.send_to_nodes ?? []).join('\n');
    transcriptionSendToGroupsText = (editedRules.transcription.send_to_groups ?? []).join('\n');
  }

  // Sync music string variables with arrays when entering edit mode
  $: if (editMode && editedRules?.music) {
    musicAllowNodesText = editedRules.music.allow_nodes.join('\n');
    musicAllowGroupsText = editedRules.music.allow_groups.join('\n');
    musicAdaptersText = editedRules.music.adapters.join('\n');
  }

  // A rules file without `music` shows as off; editing it starts from the defaults.
  $: musicView = musicRulesForForm(displayRules?.music);
  $: musicAdapters = adapterChoices(musicCaps, musicView.adapters);

  async function loadMusicCaps() {
    try {
      const answer = await getMusicCapabilities();
      musicCaps = answer.ok ? (answer.data.capabilities ?? null) : null;
    } catch {
      musicCaps = null;
    }
  }

  async function loadRules() {
    try {
      const result = await sendCommand('get_firewall_rules', {});
      if (result.status === 'success') {
        rules = result.rules;
      } else {
        console.error('Failed to load firewall rules:', result.message);
      }
    } catch (error) {
      console.error('Error loading firewall rules:', error);
    }
  }

  // Enter edit mode
  function startEditing() {
    if (!rules) return;
    editMode = true;
    removedRemembered = [];
    ownNodeGroupNotice = '';
    // Deep copy the rules for editing
    editedRules = JSON.parse(JSON.stringify(rules));

    // A rules file written before the outgoing permission existed has neither
    // key; without this the textareas below bind to undefined and the section
    // cannot be filled in at all.
    if (editedRules?.transcription) {
      editedRules.transcription.send_to_nodes ??= [];
      editedRules.transcription.send_to_groups ??= [];
    }

    // An absent `music` section starts from its defaults (off); a present one keeps every key.
    if (editedRules) {
      editedRules.music = musicRulesForForm(editedRules.music);
    }
    loadMusicCaps();

    // Initialize agent_profiles if missing (Phase 4)
    if (editedRules && !editedRules.agent_profiles) {
      editedRules.agent_profiles = {
        default: {
          enabled: true,
          // The backend's defaults for a file without these keys: default-deny.
          personal_context_access: false,
          device_context_access: false,
          human_knowledge_access: false,
          tools: {
            read_file: true,
            write_file: false,
            list_dir: true,
            update_scratchpad: true,
            browse_page: true,
            search_web: true,
          },
        },
      };
    }
  }

  // Cancel editing
  function cancelEditing() {
    editMode = false;
    editedRules = null;
    removedRemembered = [];
    ownNodeGroupNotice = '';
    saveMessage = '';
    saveMessageType = '';
    saveErrors = [];
  }

  // Save changes
  async function saveChanges() {
    if (!editedRules) return;

    isSaving = true;
    saveMessage = '';
    saveMessageType = '';
    saveErrors = [];

    // The block list changes through block_peer / unblock_peer; Save must carry the
    // current list, not the copy this edit session started from.
    editedRules.blocked_nodes = [...$blockedNodeIds];

    try {
      // The remembered Extract Knowledge list is written by the question too, so
      // it is read again here and only this session's removals are applied.
      const payload = await withCurrentRemembered(editedRules, removedRemembered, sendCommand);
      if (!payload) {
        saveMessage = 'Could not read the current rules before saving, so nothing was saved. Try again.';
        saveMessageType = 'error';
        return;
      }
      editedRules = payload;

      const result = await sendCommand('save_firewall_rules', {
        rules_dict: payload
      });

      if (result.status === 'success') {
        saveMessage = result.message;
        saveMessageType = 'success';

        // Update the displayed rules
        rules = JSON.parse(JSON.stringify(editedRules));

        // Exit edit mode immediately (so close button works correctly)
        editMode = false;
        editedRules = null;
        removedRemembered = [];
        ownNodeGroupNotice = '';

        // Clear success message after short delay
        setTimeout(() => {
          saveMessage = '';
          saveMessageType = '';
        }, 2000);
      } else {
        saveMessage = result.message;
        if (result.errors && result.errors.length > 0) {
          saveMessage += ':\n' + result.errors.join('\n');
          saveErrors = [...result.errors];
        }
        saveMessageType = 'error';
      }
    } catch (error) {
      console.error('Error saving firewall rules:', error);
      saveMessage = `Error: ${error}`;
      saveMessageType = 'error';
    } finally {
      isSaving = false;
    }
  }

  async function close() {
    if (editMode) {
      const confirmed = await confirmAsync('You have unsaved changes. Discard them and close?', { kind: 'warning' });
      if (!confirmed) return;
    }
    editMode = false;
    editedRules = null;
    rules = null;
    ownNodeGroupNotice = '';
    dispatch('close');
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      if (editMode) {
        cancelEditing();
      } else {
        close();
      }
    }
  }

  // Get the rules to display (edited or original)
  $: displayRules = editMode && editedRules ? editedRules : rules;
  // File Transfer tab: the direct-connection entry, or the default while the file has none
  $: proved = provedConnectionEntry(displayRules);
  $: sendLimit = sendLimitMb(displayRules);

  // Helper functions for editing
  function addNodeGroup() {
    // Show inline input instead of prompt() (prompt is blocked on macOS WKWebView)
    addingGroupInline = true;
    newGroupNameInput = '';
  }

  function confirmAddGroup() {
    if (!editedRules) return;
    const groupName = newGroupNameInput.trim();
    if (!groupName) return;
    if (!editedRules.node_groups) editedRules.node_groups = {};
    if (editedRules.node_groups[groupName]) {
      alert('This group already exists');
      return;
    }
    editedRules.node_groups[groupName] = [];
    editedRules = editedRules; // trigger reactivity
    addingGroupInline = false;
    newGroupNameInput = '';
  }

  function cancelAddGroup() {
    addingGroupInline = false;
    newGroupNameInput = '';
  }

  function handleGroupNameKeydown(e: KeyboardEvent) {
    if (e.key === 'Enter') confirmAddGroup();
    if (e.key === 'Escape') cancelAddGroup();
  }

  function removeNodeGroup(groupName: string) {
    if (!editedRules || !editedRules.node_groups) return;
    delete editedRules.node_groups[groupName];
    // A save must not name a missing group: own_node_group values naming it are cleared.
    const after = withoutRemovedOwnNodeGroup(editedRules, groupName);
    editedRules = after.rules;  // Trigger Svelte reactivity
    const names = after.agents.map((id) => agents.find((a) => a.agent_id === id)?.name || id);
    if (after.cleared || names.length) {
      ownNodeGroupNotice = ownNodeGroupClearedNotice(groupName, after.cleared, names);
    }
  }

  // "These are my own nodes": one group, or none ("").
  function chooseNodeOwnNodeGroup(groupName: string) {
    if (!editedRules) return;
    editedRules = withNodeOwnNodeGroup(editedRules, groupName);
    ownNodeGroupNotice = '';
  }

  function addNodeToGroup(groupName: string) {
    // Show inline input instead of prompt() (prompt is blocked on macOS WKWebView)
    addingNodeToGroupName = groupName;
    newNodeIdInput = '';
  }

  function confirmAddNode(groupName: string) {
    if (!editedRules || !editedRules.node_groups) return;
    const trimmedNodeId = newNodeIdInput.trim();
    if (!trimmedNodeId) return;
    if (!trimmedNodeId.startsWith('dpc-node-')) {
      alert('Node ID must start with "dpc-node-"');
      return;
    }
    if (editedRules.node_groups[groupName].includes(trimmedNodeId)) {
      alert('This node is already in the group');
      return;
    }
    editedRules.node_groups[groupName] = [...editedRules.node_groups[groupName], trimmedNodeId];
    addingNodeToGroupName = null;
    newNodeIdInput = '';
  }

  function cancelAddNode() {
    addingNodeToGroupName = null;
    newNodeIdInput = '';
  }

  function handleNodeIdKeydown(e: KeyboardEvent, groupName: string) {
    if (e.key === 'Enter') confirmAddNode(groupName);
    if (e.key === 'Escape') cancelAddNode();
  }

  function removeNodeFromGroup(groupName: string, nodeId: string) {
    if (!editedRules || !editedRules.node_groups) return;
    editedRules.node_groups[groupName] = editedRules.node_groups[groupName].filter(id => id !== nodeId);
  }

  // Peer Permissions - Node Management Functions
  function addNodePermission() {
    addingPeerNodeInline = true;
    newPeerNodeIdInput = '';
  }

  function confirmAddNodePermission() {
    if (!editedRules) return;
    const trimmedNodeId = newPeerNodeIdInput.trim();
    if (!trimmedNodeId) return;
    if (!trimmedNodeId.startsWith('dpc-node-')) {
      alert('Node ID must start with "dpc-node-"');
      return;
    }
    if (!editedRules.nodes) editedRules.nodes = {};
    if (editedRules.nodes[trimmedNodeId]) {
      alert('This node already has permission rules');
      return;
    }
    editedRules.nodes[trimmedNodeId] = {};
    editedRules = editedRules;
    addingPeerNodeInline = false;
    newPeerNodeIdInput = '';
  }

  function cancelAddNodePermission() {
    addingPeerNodeInline = false;
    newPeerNodeIdInput = '';
  }

  function removeNodePermission(nodeId: string) {
    if (!editedRules || !editedRules.nodes) return;
    delete editedRules.nodes[nodeId];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function addRuleToNode(nodeId: string) {
    addingRuleToNodeId = nodeId;
    newNodeRulePathInput = 'personal.json:profile.*';
  }

  function confirmAddRuleToNode(nodeId: string) {
    if (!editedRules || !editedRules.nodes) return;
    const resourcePath = newNodeRulePathInput.trim();
    if (!resourcePath) return;
    if (editedRules.nodes[nodeId][resourcePath]) {
      alert('This rule already exists for this node');
      return;
    }
    editedRules.nodes[nodeId][resourcePath] = 'allow';
    addingRuleToNodeId = null;
    newNodeRulePathInput = '';
  }

  function cancelAddRuleToNode() {
    addingRuleToNodeId = null;
    newNodeRulePathInput = '';
  }

  function removeRuleFromNode(nodeId: string, path: string) {
    if (!editedRules || !editedRules.nodes) return;
    delete editedRules.nodes[nodeId][path];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  // Peer Permissions - Group Management Functions
  function addGroupPermission() {
    addingPeerGroupInline = true;
    newPeerGroupNameInput = '';
  }

  function confirmAddGroupPermission() {
    if (!editedRules) return;
    const groupName = newPeerGroupNameInput.trim();
    if (!groupName) return;
    if (!editedRules.groups) editedRules.groups = {};
    if (editedRules.groups[groupName]) {
      alert('This group already has permission rules');
      return;
    }
    editedRules.groups[groupName] = {};
    editedRules = editedRules;
    addingPeerGroupInline = false;
    newPeerGroupNameInput = '';
  }

  function cancelAddGroupPermission() {
    addingPeerGroupInline = false;
    newPeerGroupNameInput = '';
  }

  function removeGroupPermission(groupName: string) {
    if (!editedRules || !editedRules.groups) return;
    delete editedRules.groups[groupName];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function addRuleToGroup(groupName: string) {
    addingRuleToGroupName = groupName;
    newGroupRulePathInput = 'personal.json:profile.*';
  }

  function confirmAddRuleToGroup(groupName: string) {
    if (!editedRules || !editedRules.groups) return;
    const resourcePath = newGroupRulePathInput.trim();
    if (!resourcePath) return;
    if (editedRules.groups[groupName][resourcePath]) {
      alert('This rule already exists for this group');
      return;
    }
    editedRules.groups[groupName][resourcePath] = 'allow';
    addingRuleToGroupName = null;
    newGroupRulePathInput = '';
  }

  function cancelAddRuleToGroup() {
    addingRuleToGroupName = null;
    newGroupRulePathInput = '';
  }

  function removeRuleFromGroup(groupName: string, path: string) {
    if (!editedRules || !editedRules.groups) return;
    delete editedRules.groups[groupName][path];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  // Agent Profiles Management Functions
  function addAgentProfile() {
    if (!editedRules) return;
    const profileName = newProfileName.trim();
    if (!profileName) return;

    // Check for duplicates
    if (editedRules.agent_profiles && profileName in editedRules.agent_profiles) {
      alert('A profile with this name already exists');
      return;
    }

    // Initialize agent_profiles if needed
    if (!editedRules.agent_profiles) {
      editedRules.agent_profiles = {};
    }

    // Create new profile with default settings (copy from dpc_agent defaults)
    const defaultSettings = editedRules.dpc_agent || {
      enabled: true,
      personal_context_access: false,
      device_context_access: false,
      human_knowledge_access: false,
      tools: {
        read_file: true,
        write_file: false,
        list_dir: true,
        update_scratchpad: true,
      },
    };

    editedRules.agent_profiles[profileName] = {
      enabled: true,
      personal_context_access: defaultSettings.personal_context_access ?? false,
      device_context_access: defaultSettings.device_context_access ?? false,
      human_knowledge_access: defaultSettings.human_knowledge_access ?? false,
      tools: { ...(defaultSettings.tools || {}) },
      sandbox_extensions: {
        read_only: [],
        read_write: [],
      },
    };

    // Select the new profile
    selectedProfileName = profileName;
    newProfileName = '';
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function deleteAgentProfile(profileName: string) {
    if (!editedRules || !editedRules.agent_profiles) return;
    if (profileName === 'default') {
      alert('Cannot delete the default profile');
      return;
    }

    if (confirm(`Are you sure you want to delete the profile "${profileName}"?`)) {
      delete editedRules.agent_profiles[profileName];
      // Switch to default
      selectedAgentId = 'default';
      editedRules = editedRules;  // Trigger Svelte reactivity
    }
  }

  // Get the profile name for the currently selected agent
  function getSelectedAgentProfile(): string {
    if (selectedAgentId === 'default') return 'default';
    const agent = agents.find(a => a.agent_id === selectedAgentId);
    return agent?.profile_name || 'default';
  }

  // Get computed profile name based on selection
  $: selectedProfileName = getSelectedAgentProfile();

  // Reactive computed profile settings
  // For Global Settings: use dpc_agent
  // For individual agents: use agent_profiles[agent_id] (per-agent profile)
  $: effectiveDisplayProfile = displayRules
    ? (selectedAgentId === 'default'
        ? displayRules.dpc_agent || null
        : displayRules.agent_profiles?.[selectedAgentId] || displayRules.dpc_agent || null)
    : null;

  // An agent with no profile of its own inherits the global one, and the panel binds
  // to whatever this returns. Returning null for that case handed the tool checkboxes
  // a null to write through — one thrown setter per checkbox. Copy-on-write still runs
  // below and replaces this with the agent's own copy before anything is saved.
  $: effectiveEditProfile = editedRules
    ? (selectedAgentId === 'default'
        ? editedRules.dpc_agent || null
        : editedRules.agent_profiles?.[selectedAgentId] || editedRules.dpc_agent || null)
    : null;

  // Track whether current agent uses inherited (global) settings
  // Agent inherits if: (1) No custom profile in privacy_rules.json OR (2) profile_name is "default"
  $: agentUsesInheritedSettings = selectedAgentId !== 'default'
    && editedRules
    && (!editedRules.agent_profiles?.[selectedAgentId] || getSelectedAgentProfile() === 'default');

  // Auto-create per-agent profile (copy-on-write from global) when entering edit mode.
  // This ensures edits never mutate the shared dpc_agent object.
  $: if (editMode && selectedAgentId && selectedAgentId !== 'default' && editedRules) {
    ensureAgentProfileExists();
  }

  // Write one rule without `bind:` to a member expression.
  //
  // `bind:value={obj[key]}` where `key` comes from an `{#each ... as [key, …]}`
  // compiles to a setter carrying an invalidation list, and that list is built
  // across all the like-shaped binds in this file: the generated code for the hub
  // select referenced `scopeName`, `presetName`, `groupName` and `nodeId` — each-block
  // variables from elsewhere in the template, undeclared at that point. The first
  // reactive flush that reached it threw a ReferenceError, which aborted the flush
  // that was creating a new agent's permission profile.
  function setRule(target: any, key: string, value: any): void {
    if (!target) return;
    target[key] = value;
    editedRules = editedRules;
  }

  // Create agent profile as copy of global settings (copy-on-write)
  function ensureAgentProfileExists(): void {
    if (!editedRules || selectedAgentId === 'default') return;
    if (editedRules.agent_profiles?.[selectedAgentId]) return;

    if (!editedRules.agent_profiles) {
      editedRules.agent_profiles = {};
    }

    // Deep copy from dpc_agent, without the node's own node group: the agent keeps taking it.
    editedRules.agent_profiles[selectedAgentId] = copyWithoutOwnNodeGroup(
      editedRules.dpc_agent || {
        enabled: true,
        personal_context_access: false,
        device_context_access: false,
        human_knowledge_access: false,
        tools: { read_file: true, write_file: false, list_dir: true, update_scratchpad: true, browse_page: true, search_web: true },
      }
    );
    editedRules = editedRules;  // Trigger reactivity
  }

  // Reset agent to inherited state
  function resetAgentToGlobal(): void {
    if (!editedRules || selectedAgentId === 'default') return;
    if (editedRules.agent_profiles?.[selectedAgentId]) {
      delete editedRules.agent_profiles[selectedAgentId];
      editedRules = editedRules;
    }
  }

  // File Groups Management Functions
  function addFileGroup() {
    addingFileGroupInline = true;
    newFileGroupNameInput = '';
  }

  function confirmAddFileGroup() {
    if (!editedRules) return;
    const groupName = newFileGroupNameInput.trim();
    if (!groupName) return;
    if (!editedRules.file_groups) editedRules.file_groups = {};
    if (editedRules.file_groups[groupName]) {
      alert('This file group already exists');
      return;
    }
    editedRules.file_groups[groupName] = [];
    editedRules = editedRules;
    addingFileGroupInline = false;
    newFileGroupNameInput = '';
  }

  function cancelAddFileGroup() {
    addingFileGroupInline = false;
    newFileGroupNameInput = '';
  }

  function removeFileGroup(groupName: string) {
    if (!editedRules || !editedRules.file_groups) return;
    delete editedRules.file_groups[groupName];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function addFilePatternToGroup(groupName: string) {
    addingPatternToFileGroupName = groupName;
    newFilePatternInput = '';
  }

  function confirmAddFilePattern(groupName: string) {
    if (!editedRules || !editedRules.file_groups) return;
    const pattern = newFilePatternInput.trim();
    if (!pattern) return;
    if (editedRules.file_groups[groupName].includes(pattern)) {
      alert('This pattern already exists in the group');
      return;
    }
    editedRules.file_groups[groupName] = [...editedRules.file_groups[groupName], pattern];
    addingPatternToFileGroupName = null;
    newFilePatternInput = '';
  }

  function cancelAddFilePattern() {
    addingPatternToFileGroupName = null;
    newFilePatternInput = '';
  }

  function removeFilePatternFromGroup(groupName: string, pattern: string) {
    if (!editedRules || !editedRules.file_groups) return;
    editedRules.file_groups[groupName] = editedRules.file_groups[groupName].filter(p => p !== pattern);
  }

  // AI Scopes Management Functions
  function addAIScope() {
    addingAIScopeInline = true;
    newAIScopeNameInput = '';
  }

  function confirmAddAIScope() {
    if (!editedRules) return;
    const scopeName = newAIScopeNameInput.trim();
    if (!scopeName) return;
    if (!editedRules.ai_scopes) editedRules.ai_scopes = {};
    if (editedRules.ai_scopes[scopeName]) {
      alert('This AI scope already exists');
      return;
    }
    editedRules.ai_scopes[scopeName] = {};
    editedRules = editedRules;
    addingAIScopeInline = false;
    newAIScopeNameInput = '';
  }

  function cancelAddAIScope() {
    addingAIScopeInline = false;
    newAIScopeNameInput = '';
  }

  function removeAIScope(scopeName: string) {
    if (!editedRules || !editedRules.ai_scopes) return;
    delete editedRules.ai_scopes[scopeName];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function addRuleToAIScope(scopeName: string) {
    addingRuleToAIScopeName = scopeName;
    newAIScopeRulePathInput = '@work:*';
  }

  function confirmAddRuleToAIScope(scopeName: string) {
    if (!editedRules || !editedRules.ai_scopes) return;
    const resourcePath = newAIScopeRulePathInput.trim();
    if (!resourcePath) return;
    if (editedRules.ai_scopes[scopeName][resourcePath]) {
      alert('This rule already exists for this AI scope');
      return;
    }
    editedRules.ai_scopes[scopeName][resourcePath] = 'allow';
    addingRuleToAIScopeName = null;
    newAIScopeRulePathInput = '';
  }

  function cancelAddRuleToAIScope() {
    addingRuleToAIScopeName = null;
    newAIScopeRulePathInput = '';
  }

  function removeRuleFromAIScope(scopeName: string, path: string) {
    if (!editedRules || !editedRules.ai_scopes) return;
    delete editedRules.ai_scopes[scopeName][path];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  // Device Sharing Management Functions
  function addDeviceSharingPreset() {
    addingDevicePresetInline = true;
    newDevicePresetNameInput = '';
  }

  function confirmAddDevicePreset() {
    if (!editedRules) return;
    const presetName = newDevicePresetNameInput.trim();
    if (!presetName) return;
    if (!editedRules.device_sharing) editedRules.device_sharing = {};
    if (editedRules.device_sharing[presetName]) {
      alert('This device sharing preset already exists');
      return;
    }
    editedRules.device_sharing[presetName] = {};
    editedRules = editedRules;
    addingDevicePresetInline = false;
    newDevicePresetNameInput = '';
  }

  function cancelAddDevicePreset() {
    addingDevicePresetInline = false;
    newDevicePresetNameInput = '';
  }

  function removeDeviceSharingPreset(presetName: string) {
    if (!editedRules || !editedRules.device_sharing) return;
    delete editedRules.device_sharing[presetName];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function addRuleToDeviceSharingPreset(presetName: string) {
    addingRuleToDevicePresetName = presetName;
    newDevicePresetRulePathInput = 'device_context.json:software.os.*';
  }

  function confirmAddRuleToDevicePreset(presetName: string) {
    if (!editedRules || !editedRules.device_sharing) return;
    const resourcePath = newDevicePresetRulePathInput.trim();
    if (!resourcePath) return;
    if (editedRules.device_sharing[presetName][resourcePath]) {
      alert('This rule already exists for this preset');
      return;
    }
    editedRules.device_sharing[presetName][resourcePath] = 'allow';
    addingRuleToDevicePresetName = null;
    newDevicePresetRulePathInput = '';
  }

  function cancelAddRuleToDevicePreset() {
    addingRuleToDevicePresetName = null;
    newDevicePresetRulePathInput = '';
  }

  function removeRuleFromDeviceSharingPreset(presetName: string, path: string) {
    if (!editedRules || !editedRules.device_sharing) return;
    delete editedRules.device_sharing[presetName][path];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  // File Transfer Management Functions
  function addFileTransferGroup() {
    addingFileTransferGroupInline = true;
    newFileTransferGroupNameInput = '';
  }

  function confirmAddFileTransferGroup() {
    if (!editedRules) return;
    const groupName = newFileTransferGroupNameInput.trim();
    if (!groupName) return;
    if (!editedRules.file_transfer) editedRules.file_transfer = { groups: {}, nodes: {} };
    if (!editedRules.file_transfer.groups) editedRules.file_transfer.groups = {};
    if (editedRules.file_transfer.groups[groupName]) {
      alert('This group already has file transfer settings');
      return;
    }
    editedRules.file_transfer.groups[groupName] = {
      'file_transfer.allow': 'deny',
      'file_transfer.max_size_mb': 100,
      'file_transfer.allowed_mime_types': ['*']
    };
    editedRules = editedRules;
    addingFileTransferGroupInline = false;
    newFileTransferGroupNameInput = '';
  }

  function cancelAddFileTransferGroup() {
    addingFileTransferGroupInline = false;
    newFileTransferGroupNameInput = '';
  }

  function removeFileTransferGroup(groupName: string) {
    if (!editedRules?.file_transfer?.groups) return;
    delete editedRules.file_transfer.groups[groupName];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function addFileTransferNode() {
    addingFileTransferNodeInline = true;
    newFileTransferNodeIdInput = '';
  }

  function confirmAddFileTransferNode() {
    if (!editedRules) return;
    const trimmedNodeId = newFileTransferNodeIdInput.trim();
    if (!trimmedNodeId) return;
    if (!trimmedNodeId.startsWith('dpc-node-')) {
      alert('Node ID must start with "dpc-node-"');
      return;
    }
    if (!editedRules.file_transfer) editedRules.file_transfer = { groups: {}, nodes: {} };
    if (!editedRules.file_transfer.nodes) editedRules.file_transfer.nodes = {};
    if (editedRules.file_transfer.nodes[trimmedNodeId]) {
      alert('This node already has file transfer settings');
      return;
    }
    editedRules.file_transfer.nodes[trimmedNodeId] = {
      'file_transfer.allow': 'deny',
      'file_transfer.max_size_mb': 100,
      'file_transfer.allowed_mime_types': ['*']
    };
    editedRules = editedRules;
    addingFileTransferNodeInline = false;
    newFileTransferNodeIdInput = '';
  }

  function cancelAddFileTransferNode() {
    addingFileTransferNodeInline = false;
    newFileTransferNodeIdInput = '';
  }

  function setProvedRule(key: string, value: any) {
    setProvedConnectionRule(editedRules, key, value);
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function setSendLimit(typed: string) {
    setSendLimitMb(editedRules, typed);
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  function removeFileTransferNode(nodeId: string) {
    if (!editedRules?.file_transfer?.nodes) return;
    delete editedRules.file_transfer.nodes[nodeId];
    editedRules = editedRules;  // Trigger Svelte reactivity
  }

  // The window: it opens centred with the stylesheet's box, and once the person has
  // pulled its corner only the size is remembered, not the place. Until then the box
  // stays null and the stylesheet alone says where the window is.
  const limits = FIREWALL_WINDOW.limits;
  let box: WindowRect | null = null;
  let placed = false;
  let gesture: { px: number; py: number; start: WindowRect } | null = null;
  let modalEl: HTMLDivElement;

  const viewport = () => ({ width: window.innerWidth, height: window.innerHeight });
  function storage(): Storage | null {
    try {
      return window.localStorage;
    } catch {
      return null;
    }
  }

  // Each opening takes the remembered size, centred in the viewport as it is now;
  // nothing remembered leaves the stylesheet's box exactly as it was.
  $: if (open && rules) {
    if (!placed) {
      const stored = parseWindowState(storage()?.getItem(FIREWALL_WINDOW.key));
      box = stored ? centredRect(clampRect(stored.rect, viewport(), false, limits), viewport()) : null;
      placed = true;
    }
  } else {
    placed = false;
  }

  function beginResize(e: PointerEvent) {
    if (e.button !== 0) return;
    const r = modalEl.getBoundingClientRect();
    box = { x: r.left, y: r.top, width: r.width, height: r.height };
    gesture = { px: e.clientX, py: e.clientY, start: box };
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    e.preventDefault();
  }

  function moveResize(e: PointerEvent) {
    if (!gesture) return;
    box = resizeRect(gesture.start, e.clientX - gesture.px, e.clientY - gesture.py, viewport(), limits);
  }

  function endResize(e: PointerEvent) {
    if (!gesture) return;
    gesture = null;
    const el = e.currentTarget as HTMLElement;
    if (el.hasPointerCapture?.(e.pointerId)) el.releasePointerCapture(e.pointerId);
    if (box) saveWindowState(storage(), { rect: box, minimised: false }, FIREWALL_WINDOW);
  }

  function refit() {
    if (open && box) box = clampRect(box, viewport(), false, limits);
  }
</script>

<svelte:window on:resize={refit} />

{#if open && rules}
  <!-- svelte-ignore a11y-no-static-element-interactions -->
  <div class="modal-overlay" on:keydown={handleKeydown} role="presentation">
    <div
      class="modal"
      class:sized={box !== null}
      role="dialog"
      aria-labelledby="firewall-dialog-title"
      tabindex="-1"
      bind:this={modalEl}
      style={box ? `left: ${box.x}px; top: ${box.y}px; width: ${box.width}px; height: ${box.height}px` : ''}
    >
      <div class="modal-header">
        <h2 id="firewall-dialog-title">Firewall Access Control</h2>
        <div class="header-actions">
          <button class="btn btn-edit" class:hidden={editMode} on:click={startEditing}>Edit</button>
          <button class="btn btn-save" class:hidden={!editMode} on:click={saveChanges} disabled={isSaving}>
            {isSaving ? 'Saving...' : 'Save'}
          </button>
          <button class="btn btn-cancel" class:hidden={!editMode} on:click={cancelEditing}>Cancel</button>
        </div>
        <button class="close-btn" on:click={close}>&times;</button>
      </div>

      <!-- Save Message -->
      {#if saveMessage}
        <div class="save-message" class:success={saveMessageType === 'success'} class:error={saveMessageType === 'error'}>
          {saveMessage}
        </div>
      {/if}

      <!-- Tabs -->
      <div class="tabs">
        <button
          class="tab"
          class:active={selectedTab === 'hub'}
          on:click={() => selectedTab = 'hub'}
        >
          Hub Sharing
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'groups'}
          on:click={() => selectedTab = 'groups'}
        >
          Node Groups
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'file-groups'}
          on:click={() => selectedTab = 'file-groups'}
        >
          File Groups
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'ai-scopes'}
          on:click={() => selectedTab = 'ai-scopes'}
        >
          AI Scopes
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'device-sharing'}
          on:click={() => selectedTab = 'device-sharing'}
        >
          Device Sharing
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'compute'}
          on:click={() => selectedTab = 'compute'}
        >
          Inference Sharing
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'file-transfer'}
          on:click={() => selectedTab = 'file-transfer'}
        >
          File Transfer
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'image-transfer'}
          on:click={() => selectedTab = 'image-transfer'}
        >
          Image Transfer
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'notifications'}
          on:click={() => selectedTab = 'notifications'}
        >
          Notifications
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'dpc-agent'}
          on:click={() => selectedTab = 'dpc-agent'}
        >
          Agent Permissions
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'peers'}
          on:click={() => selectedTab = 'peers'}
        >
          Peer Permissions
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'blocked'}
          on:click={() => selectedTab = 'blocked'}
        >
          Blocked
        </button>
        <button
          class="tab"
          class:active={selectedTab === 'knowledge-extraction'}
          on:click={() => selectedTab = 'knowledge-extraction'}
        >
          Knowledge Extraction
        </button>
      </div>

      <div class="modal-body">
        {#if selectedTab === 'hub'}
          <div class="section">
            <h3>Hub Sharing Rules</h3>
            <p class="help-text">Control what information the Hub can see for discovery.</p>

            <div class="info-grid">
              {#if displayRules?.hub}
                {#each Object.entries(displayRules.hub) as [path, action]}
                  {#if !path.startsWith('_')}
                    <div class="rule-item">
                      <strong>{path}:</strong>
                      {#if editMode && editedRules && editedRules.hub}
                        <select id="hub-rule-{path}" name="hub-rule-{path}" value={editedRules.hub[path]} on:change={(e) => setRule(editedRules?.hub, path, e.currentTarget.value)}>
                          <option value="allow">allow</option>
                          <option value="deny">deny</option>
                        </select>
                      {:else}
                        <span class="action-badge" class:allow={action === 'allow'} class:deny={action === 'deny'}>
                          {action}
                        </span>
                      {/if}
                    </div>
                  {/if}
                {/each}
              {:else}
                <p class="empty">No hub sharing rules defined.</p>
              {/if}
            </div>

            {#if !editMode}
              <div class="info-box">
                <strong>Default:</strong> By default, the Hub can see your name and description for discovery. All other access is denied.
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'groups'}
          <div class="section">
            <h3>Node Groups</h3>
            <p class="help-text">Define groups of nodes for easier permission management.</p>

            {#if editMode && editedRules}
              {#if addingGroupInline}
                <div class="inline-input-row">
                  <input
                    type="text"
                    class="inline-input"
                    bind:value={newGroupNameInput}
                    placeholder="Group name"
                    on:keydown={handleGroupNameKeydown}
                  />
                  <button class="btn-small" on:click={confirmAddGroup}>Add</button>
                  <button class="btn-small btn-cancel" on:click={cancelAddGroup}>Cancel</button>
                </div>
              {:else}
                <button class="btn btn-add" on:click={addNodeGroup}>+ Add Group</button>
              {/if}
            {/if}

            <!-- ADR-048 Amendment 2: the node's own node group, dpc_agent.memory.own_node_group. -->
            <div class="own-node-group-choice">
              <label>
                <input
                  type="radio"
                  name="node-own-node-group"
                  checked={!nodeOwnNodeGroup(displayRules)}
                  disabled={!editMode}
                  on:change={() => chooseNodeOwnNodeGroup('')}
                />
                <span>None of these are my own nodes</span>
              </label>
              {#if ownNodeGroupNotice}
                <p class="own-node-group-notice">{ownNodeGroupNotice}</p>
              {/if}
            </div>

            <div class="groups-list">
              {#if displayRules?.node_groups}
                {#each Object.entries(displayRules.node_groups) as [groupName, nodeList]}
                  {#if !groupName.startsWith('_')}
                    <div class="group-card">
                      <div class="group-header">
                        <h4>{groupName}</h4>
                        <button class="btn-icon" class:hidden={!editMode} on:click={() => removeNodeGroup(groupName)}>
                          🗑️
                        </button>
                      </div>
                      <div class="own-node-group-choice">
                        <label>
                          <input
                            type="radio"
                            name="node-own-node-group"
                            checked={nodeOwnNodeGroup(displayRules) === groupName}
                            disabled={!editMode}
                            on:change={() => chooseNodeOwnNodeGroup(groupName)}
                          />
                          <span>These are my own nodes</span>
                        </label>
                        {#if nodeOwnNodeGroup(displayRules) === groupName}
                          <p class="help-text-small">{NODE_OWN_NODE_GROUP_HINT}</p>
                        {/if}
                      </div>

                      <div class="node-list">
                        {#each nodeList as nodeId}
                          <div class="node-item">
                            <code>{nodeId}</code>
                            <button class="btn-icon-small" class:hidden={!editMode} on:click={() => removeNodeFromGroup(groupName, nodeId)}>
                              ×
                            </button>
                          </div>
                        {:else}
                          <p class="empty-small">No nodes in this group</p>
                        {/each}

                        {#if editMode}
                          {#if addingNodeToGroupName === groupName}
                            <div class="inline-input-row">
                              <input
                                type="text"
                                class="inline-input"
                                bind:value={newNodeIdInput}
                                placeholder="dpc-node-..."
                                on:keydown={e => handleNodeIdKeydown(e, groupName)}
                              />
                              <button class="btn-small" on:click={() => confirmAddNode(groupName)}>Add</button>
                              <button class="btn-small btn-cancel" on:click={cancelAddNode}>Cancel</button>
                            </div>
                          {:else}
                            <button class="btn-small" on:click={() => addNodeToGroup(groupName)}>
                              + Add Node
                            </button>
                          {/if}
                        {/if}
                      </div>
                    </div>
                  {/if}
                {:else}
                  <p class="empty">No node groups defined yet.</p>
                {/each}
              {:else}
                <p class="empty">No node groups defined yet.</p>
              {/if}
            </div>
          </div>

        {:else if selectedTab === 'file-groups'}
          <div class="section">
            <h3>File Groups</h3>
            <p class="help-text">Define aliases for groups of context files for easier permission management.</p>

            {#if editMode && editedRules}
              {#if addingFileGroupInline}
                <div class="inline-input-row">
                  <input type="text" class="inline-input" bind:value={newFileGroupNameInput} placeholder="Group name (e.g. work, personal)" on:keydown={e => { if (e.key === 'Enter') confirmAddFileGroup(); if (e.key === 'Escape') cancelAddFileGroup(); }} />
                  <button class="btn-small" on:click={confirmAddFileGroup}>Add</button>
                  <button class="btn-small btn-cancel" on:click={cancelAddFileGroup}>Cancel</button>
                </div>
              {:else}
                <button class="btn btn-add" on:click={addFileGroup}>+ Add File Group</button>
              {/if}
            {/if}

            <div class="groups-list">
              {#if displayRules?.file_groups}
                {#each Object.entries(displayRules.file_groups) as [groupName, patternList]}
                  {#if !groupName.startsWith('_')}
                    <div class="group-card">
                      <div class="group-header">
                        <h4>{groupName}</h4>
                        <button class="btn-icon" class:hidden={!editMode} on:click={() => removeFileGroup(groupName)}>
                          🗑️
                        </button>
                      </div>

                      <div class="node-list">
                        {#each patternList as pattern}
                          <div class="node-item">
                            <code>{pattern}</code>
                            <button class="btn-icon-small" class:hidden={!editMode} on:click={() => removeFilePatternFromGroup(groupName, pattern)}>
                              ×
                            </button>
                          </div>
                        {:else}
                          <p class="empty-small">No file patterns in this group</p>
                        {/each}

                        {#if editMode}
                          {#if addingPatternToFileGroupName === groupName}
                            <div class="inline-input-row">
                              <input type="text" class="inline-input" bind:value={newFilePatternInput} placeholder="e.g. work_*.json" on:keydown={e => { if (e.key === 'Enter') confirmAddFilePattern(groupName); if (e.key === 'Escape') cancelAddFilePattern(); }} />
                              <button class="btn-small" on:click={() => confirmAddFilePattern(groupName)}>Add</button>
                              <button class="btn-small btn-cancel" on:click={cancelAddFilePattern}>Cancel</button>
                            </div>
                          {:else}
                            <button class="btn-small" on:click={() => addFilePatternToGroup(groupName)}>
                              + Add Pattern
                            </button>
                          {/if}
                        {/if}
                      </div>
                    </div>
                  {/if}
                {:else}
                  <p class="empty">No file groups defined yet.</p>
                {/each}
              {:else}
                <p class="empty">No file groups defined yet.</p>
              {/if}
            </div>

            {#if !editMode}
              <div class="info-box">
                <strong>Info:</strong> File groups allow you to reference multiple context files with a single alias (e.g., @work, @personal). Use wildcards like "work_*.json" to match multiple files.
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'compute'}
          <!-- Blocks (1)-(4) of the compute tab live in their own component;
               the edit object is mutated in place, so saveChanges posts it as is.
               draftRules hands down that same editedRules, so the tab's own
               Validate button checks exactly what saveChanges would post. -->
          <InferenceSharingEditor
            displayCompute={displayRules?.compute ?? null}
            editCompute={editMode && editedRules ? (editedRules.compute ?? null) : null}
            {editMode}
            draftRules={editMode && editedRules ? (editedRules as Record<string, unknown>) : null}
            nodeGroups={displayRules?.node_groups ?? null}
            nodeRuleIds={Object.keys(displayRules?.nodes ?? {}).filter((id) => !id.startsWith('_'))}
            {saveErrors}
          />

          <!-- (7) Transcription Sharing: block seven of the same tab, numbered
               and indented like blocks 1-6, which live in the component above.
               Both classes: .subsection draws the block, .section carries the
               heading style its h4s read. -->
          <div class="section subsection">
            <h4>7. Transcription Sharing (Remote Whisper)</h4>
            <p class="help-text">Allow peers to use your local Whisper model for voice transcription.</p>

            {#if displayRules?.transcription}
              <div class="compute-settings">
                <div class="setting-item">
                  <label>
                    {#if editMode && editedRules && editedRules.transcription}
                      <input id="transcription-enabled" name="transcription-enabled" type="checkbox" bind:checked={editedRules.transcription.enabled} />
                    {:else}
                      <input id="transcription-enabled-display" name="transcription-enabled-display" type="checkbox" checked={displayRules.transcription.enabled} disabled />
                    {/if}
                    <strong>Enable Transcription Sharing</strong>
                  </label>
                </div>

                {#if displayRules.transcription.enabled}
                  <div class="subsection">
                    <h4>Allowed Nodes</h4>
                    {#if editMode && editedRules}
                      <textarea
                        id="transcription-allow-nodes"
                        name="transcription-allow-nodes"
                        class="edit-textarea"
                        rows="3"
                        placeholder="Enter node IDs (one per line)"
                        bind:value={transcriptionAllowNodesText}
                        on:blur={() => {
                          if (editedRules?.transcription) {
                            const nodes = transcriptionAllowNodesText.split('\n').map(s => s.trim()).filter(s => s.length > 0);
                            editedRules.transcription.allow_nodes = [...new Set(nodes)];
                            transcriptionAllowNodesText = editedRules.transcription.allow_nodes.join('\n');
                          }
                        }}
                      ></textarea>
                    {:else}
                      <div class="tags">
                        {#each displayRules.transcription.allow_nodes as nodeId}
                          <span class="tag">{nodeId}</span>
                        {:else}
                          <span class="empty-small">No specific nodes allowed</span>
                        {/each}
                      </div>
                    {/if}
                  </div>

                  <div class="subsection">
                    <h4>Allowed Groups</h4>
                    {#if editMode && editedRules}
                      <textarea
                        id="transcription-allow-groups"
                        name="transcription-allow-groups"
                        class="edit-textarea"
                        rows="2"
                        placeholder="Enter group names (one per line)"
                        bind:value={transcriptionAllowGroupsText}
                        on:blur={() => {
                          if (editedRules?.transcription) {
                            const groups = transcriptionAllowGroupsText.split('\n').map(s => s.trim()).filter(s => s.length > 0);
                            editedRules.transcription.allow_groups = [...new Set(groups)];
                            transcriptionAllowGroupsText = editedRules.transcription.allow_groups.join('\n');
                          }
                        }}
                      ></textarea>
                    {:else}
                      <div class="tags">
                        {#each displayRules.transcription.allow_groups as groupName}
                          <span class="tag">{groupName}</span>
                        {:else}
                          <span class="empty-small">No groups allowed</span>
                        {/each}
                      </div>
                    {/if}
                  </div>

                  <div class="subsection">
                    <h4>Allowed Models</h4>
                    <p class="help-text-small">Leave empty to allow all Whisper models.</p>
                    {#if editMode && editedRules}
                      <textarea
                        id="transcription-allowed-models"
                        name="transcription-allowed-models"
                        class="edit-textarea"
                        rows="3"
                        placeholder="Enter model names (one per line, e.g., openai/whisper-large-v3-turbo)"
                        bind:value={transcriptionAllowedModelsText}
                        on:blur={() => {
                          if (editedRules?.transcription) {
                            const models = transcriptionAllowedModelsText.split('\n').map(s => s.trim()).filter(s => s.length > 0);
                            editedRules.transcription.allowed_models = [...new Set(models)];
                            transcriptionAllowedModelsText = editedRules.transcription.allowed_models.join('\n');
                          }
                        }}
                      ></textarea>
                    {:else}
                      <div class="tags">
                        {#each displayRules.transcription.allowed_models as model}
                          <span class="tag">{model}</span>
                        {:else}
                          <span class="empty-small">All models allowed</span>
                        {/each}
                      </div>
                    {/if}
                  </div>
                {/if}

                <!-- The other direction. Deliberately outside the switch above:
                     that one lets peers use our Whisper, and says nothing about
                     whether our own audio may leave this machine. -->
                <div class="subsection">
                  <h4>Send My Audio To</h4>
                  <p class="help-text-small">
                    When local transcription fails and no cloud provider is configured, ask one of
                    these peers instead. Empty means never — the audio stays on this machine and the
                    voice message simply goes untranscribed. Choosing a peer by hand in the recorder
                    is unaffected by this list.
                  </p>

                  <h5>Nodes</h5>
                  {#if editMode && editedRules}
                    <textarea
                      id="transcription-send-to-nodes"
                      name="transcription-send-to-nodes"
                      class="edit-textarea"
                      rows="3"
                      placeholder="Enter node IDs (one per line) — asked in this order"
                      bind:value={transcriptionSendToNodesText}
                      on:blur={() => {
                        if (editedRules?.transcription) {
                          const nodes = transcriptionSendToNodesText.split('\n').map(s => s.trim()).filter(s => s.length > 0);
                          editedRules.transcription.send_to_nodes = [...new Set(nodes)];
                          transcriptionSendToNodesText = editedRules.transcription.send_to_nodes.join('\n');
                        }
                      }}
                    ></textarea>
                  {:else}
                    <div class="tags">
                      {#each displayRules.transcription.send_to_nodes ?? [] as nodeId}
                        <span class="tag">{nodeId}</span>
                      {:else}
                        <span class="empty-small">No peer may receive this node's audio</span>
                      {/each}
                    </div>
                  {/if}

                  <h5>Groups</h5>
                  {#if editMode && editedRules}
                    <textarea
                      id="transcription-send-to-groups"
                      name="transcription-send-to-groups"
                      class="edit-textarea"
                      rows="2"
                      placeholder="Enter group names (one per line)"
                      bind:value={transcriptionSendToGroupsText}
                      on:blur={() => {
                        if (editedRules?.transcription) {
                          const groups = transcriptionSendToGroupsText.split('\n').map(s => s.trim()).filter(s => s.length > 0);
                          editedRules.transcription.send_to_groups = [...new Set(groups)];
                          transcriptionSendToGroupsText = editedRules.transcription.send_to_groups.join('\n');
                        }
                      }}
                    ></textarea>
                  {:else}
                    <div class="tags">
                      {#each displayRules.transcription.send_to_groups ?? [] as groupName}
                        <span class="tag">{groupName}</span>
                      {:else}
                        <span class="empty-small">No group may receive this node's audio</span>
                      {/each}
                    </div>
                  {/if}
                </div>
              </div>
            {:else}
              <p class="empty">Transcription sharing not configured.</p>
            {/if}
          </div>

          <!-- (8) Music Sharing: block eight of the same tab (ADR-054). An absent
               `music` section reads as off; editing writes it with the defaults. -->
          <div class="section subsection">
            <h4>8. Music Sharing (remote music engines)</h4>
            <p class="help-text">Allow peers to run music steps on this node's engines. The lists below are the consent: no question is asked per call. A blocked node is refused whatever they say.</p>

            <div class="compute-settings">
              <div class="setting-item">
                <label>
                  {#if editMode && editedRules && editedRules.music}
                    <input id="music-enabled" name="music-enabled" type="checkbox" bind:checked={editedRules.music.enabled} />
                  {:else}
                    <input id="music-enabled-display" name="music-enabled-display" type="checkbox" checked={musicView.enabled} disabled />
                  {/if}
                  <strong>Enable Music Sharing</strong>
                </label>
              </div>

              {#if musicView.enabled}
                <div class="subsection">
                  <h4>Allowed Nodes</h4>
                  {#if editMode && editedRules && editedRules.music}
                    <textarea
                      id="music-allow-nodes"
                      name="music-allow-nodes"
                      class="edit-textarea"
                      rows="3"
                      placeholder="Enter node IDs (one per line)"
                      bind:value={musicAllowNodesText}
                      on:blur={() => {
                        if (editedRules?.music) {
                          editedRules.music.allow_nodes = linesToList(musicAllowNodesText);
                          musicAllowNodesText = editedRules.music.allow_nodes.join('\n');
                        }
                      }}
                    ></textarea>
                  {:else}
                    <div class="tags">
                      {#each musicView.allow_nodes as nodeId}
                        <span class="tag">{nodeId}</span>
                      {:else}
                        <span class="empty-small">No specific nodes allowed</span>
                      {/each}
                    </div>
                  {/if}
                </div>

                <div class="subsection">
                  <h4>Allowed Groups</h4>
                  {#if editMode && editedRules && editedRules.music}
                    <textarea
                      id="music-allow-groups"
                      name="music-allow-groups"
                      class="edit-textarea"
                      rows="3"
                      placeholder="Enter group names (one per line)"
                      bind:value={musicAllowGroupsText}
                      on:blur={() => {
                        if (editedRules?.music) {
                          editedRules.music.allow_groups = linesToList(musicAllowGroupsText);
                          musicAllowGroupsText = editedRules.music.allow_groups.join('\n');
                        }
                      }}
                    ></textarea>
                  {:else}
                    <div class="tags">
                      {#each musicView.allow_groups as groupName}
                        <span class="tag">{groupName}</span>
                      {:else}
                        <span class="empty-small">No groups allowed</span>
                      {/each}
                    </div>
                  {/if}
                </div>

                <div class="subsection">
                  <h4>Shared Steps</h4>
                  <p class="help-text">Empty means none. Only <code>yue2.synth</code> runs on another node in this version; the others are reported to peers but cannot be called yet.</p>
                  {#each MUSIC_STEP_CHOICES as step (step.name)}
                    <div class="setting-item">
                      <label>
                        <input
                          id={`music-step-${step.name}`}
                          name={`music-step-${step.name}`}
                          type="checkbox"
                          checked={musicView.steps.includes(step.name)}
                          disabled={!(editMode && editedRules && editedRules.music)}
                          on:change={(e) => {
                            if (editedRules?.music) {
                              editedRules.music.steps = toggleListed(editedRules.music.steps, step.name, e.currentTarget.checked);
                            }
                          }}
                        />
                        <code>{step.name}</code> - {step.meaning}{step.remote ? ' (runs on another node now)' : ' (not callable yet)'}
                      </label>
                    </div>
                  {/each}
                </div>

                <div class="subsection">
                  <h4>Shared Adapters</h4>
                  <p class="help-text">YuE2 adapters a peer may use. Empty means none. Voice adapters are for local listening only and stay unshared until ticked here.</p>
                  {#if musicAdapters.reported}
                    <h5>Instrumental adapter</h5>
                    {#each musicAdapters.instrumental as adapter (adapter.name)}
                      <div class="setting-item">
                        <label>
                          <input
                            id={`music-adapter-${adapter.name}`}
                            name={`music-adapter-${adapter.name}`}
                            type="checkbox"
                            checked={adapter.listed}
                            disabled={!(editMode && editedRules && editedRules.music)}
                            on:change={(e) => {
                              if (editedRules?.music) {
                                editedRules.music.adapters = toggleListed(editedRules.music.adapters, adapter.name, e.currentTarget.checked);
                              }
                            }}
                          />
                          {adapter.name}
                        </label>
                      </div>
                    {:else}
                      <span class="empty-small">This node has no instrumental adapter</span>
                    {/each}
                    <h5>Voice adapters (for local listening only)</h5>
                    {#each musicAdapters.voice as adapter (adapter.name)}
                      <div class="setting-item">
                        <label>
                          <input
                            id={`music-adapter-${adapter.name}`}
                            name={`music-adapter-${adapter.name}`}
                            type="checkbox"
                            checked={adapter.listed}
                            disabled={!(editMode && editedRules && editedRules.music)}
                            on:change={(e) => {
                              if (editedRules?.music) {
                                editedRules.music.adapters = toggleListed(editedRules.music.adapters, adapter.name, e.currentTarget.checked);
                              }
                            }}
                          />
                          {adapter.name}
                        </label>
                      </div>
                    {:else}
                      <span class="empty-small">This node has no voice adapters</span>
                    {/each}
                  {:else if editMode && editedRules && editedRules.music}
                    <textarea
                      id="music-adapters"
                      name="music-adapters"
                      class="edit-textarea"
                      rows="3"
                      placeholder="Enter adapter names (one per line); this node's adapter list is not available"
                      bind:value={musicAdaptersText}
                      on:blur={() => {
                        if (editedRules?.music) {
                          editedRules.music.adapters = linesToList(musicAdaptersText);
                          musicAdaptersText = editedRules.music.adapters.join('\n');
                        }
                      }}
                    ></textarea>
                  {:else}
                    <div class="tags">
                      {#each musicView.adapters as name}
                        <span class="tag">{name}</span>
                      {:else}
                        <span class="empty-small">No adapters shared</span>
                      {/each}
                    </div>
                  {/if}
                </div>

                <div class="subsection">
                  <h4>Longest Call</h4>
                  <p class="help-text">Seconds one admitted call may run on this node's engines (default 1800).</p>
                  {#if editMode && editedRules && editedRules.music}
                    <input
                      id="music-peer-wait-s"
                      name="music-peer-wait-s"
                      type="number"
                      min="1"
                      step="1"
                      bind:value={editedRules.music.peer_wait_s}
                    />
                    {#if peerWaitProblem(editedRules.music.peer_wait_s)}
                      <p class="help-text" role="alert">{peerWaitProblem(editedRules.music.peer_wait_s)}</p>
                    {/if}
                  {:else}
                    <span>{musicView.peer_wait_s} s</span>
                  {/if}
                </div>
              {/if}
            </div>
          </div>

        {:else if selectedTab === 'ai-scopes'}
          <div class="section">
            <h3>AI Scopes</h3>
            <p class="help-text">Control what your local AI can access in different modes (e.g., work mode vs personal mode).</p>

            {#if editMode && editedRules}
              {#if addingAIScopeInline}
                <div class="inline-input-row">
                  <input type="text" class="inline-input" bind:value={newAIScopeNameInput} placeholder="Scope name (e.g. work, personal)" on:keydown={e => { if (e.key === 'Enter') confirmAddAIScope(); if (e.key === 'Escape') cancelAddAIScope(); }} />
                  <button class="btn-small" on:click={confirmAddAIScope}>Add</button>
                  <button class="btn-small btn-cancel" on:click={cancelAddAIScope}>Cancel</button>
                </div>
              {:else}
                <button class="btn btn-add" on:click={addAIScope}>+ Add AI Scope</button>
              {/if}
            {/if}

            {#if displayRules?.ai_scopes && Object.keys(displayRules.ai_scopes).length > 0}
              {#each Object.entries(displayRules.ai_scopes) as [scopeName, rules]}
                {#if !scopeName.startsWith('_')}
                  <div class="peer-card">
                    <div class="group-header">
                      <h5>Scope: {scopeName}</h5>
                      <button class="btn-icon" class:hidden={!editMode} on:click={() => removeAIScope(scopeName)} title="Delete scope">
                        🗑️
                      </button>
                    </div>

                    <div class="rule-list">
                      {#each Object.entries(rules) as [path, action]}
                        {#if !path.startsWith('_')}
                          <div class="rule-row">
                            <code class="rule-path">{path}</code>
                            {#if editMode && editedRules && editedRules.ai_scopes && editedRules.ai_scopes[scopeName]}
                              <div style="display: flex; gap: 0.5rem; align-items: center;">
                                <select id="ai-scope-rule-{scopeName}-{path}" name="ai-scope-rule-{scopeName}-{path}" value={editedRules.ai_scopes[scopeName][path]} on:change={(e) => setRule(editedRules?.ai_scopes?.[scopeName], path, e.currentTarget.value)}>
                                  <option value="allow">allow</option>
                                  <option value="deny">deny</option>
                                </select>
                                <button class="btn-icon-small" on:click={() => removeRuleFromAIScope(scopeName, path)} title="Delete rule">
                                  ×
                                </button>
                              </div>
                            {:else}
                              <span class="action-badge" class:allow={action === 'allow'} class:deny={action === 'deny'}>
                                {action}
                              </span>
                            {/if}
                          </div>
                        {/if}
                      {:else}
                        <p class="empty-small">No rules defined for this scope</p>
                      {/each}
                    </div>

                    {#if editMode}
                      {#if addingRuleToAIScopeName === scopeName}
                        <div class="inline-input-row">
                          <input type="text" class="inline-input" bind:value={newAIScopeRulePathInput} placeholder="e.g. @work:*, personal.json:*" on:keydown={e => { if (e.key === 'Enter') confirmAddRuleToAIScope(scopeName); if (e.key === 'Escape') cancelAddRuleToAIScope(); }} />
                          <button class="btn-small" on:click={() => confirmAddRuleToAIScope(scopeName)}>Add</button>
                          <button class="btn-small btn-cancel" on:click={cancelAddRuleToAIScope}>Cancel</button>
                        </div>
                      {:else}
                        <button class="btn-small" on:click={() => addRuleToAIScope(scopeName)} style="margin-top: 0.5rem;">
                          + Add Rule
                        </button>
                      {/if}
                    {/if}
                  </div>
                {/if}
              {/each}
            {:else}
              <p class="empty">No AI scopes defined.</p>
            {/if}

            {#if !editMode}
              <div class="info-box">
                <strong>Info:</strong> AI scopes allow you to restrict what context your local AI can access in different modes. Supports file groups (@work:*, @personal:*) AND field-level filtering (personal.json:profile.name, device_context.json:hardware.gpu.*). NEW in v0.12.1: Device context filtering.
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'device-sharing'}
          <div class="section">
            <h3>Device Sharing Presets</h3>
            <p class="help-text">Define presets for sharing device context information (hardware, software, etc.).</p>

            {#if editMode && editedRules}
              {#if addingDevicePresetInline}
                <div class="inline-input-row">
                  <input type="text" class="inline-input" bind:value={newDevicePresetNameInput} placeholder="Preset name (e.g. basic, compute)" on:keydown={e => { if (e.key === 'Enter') confirmAddDevicePreset(); if (e.key === 'Escape') cancelAddDevicePreset(); }} />
                  <button class="btn-small" on:click={confirmAddDevicePreset}>Add</button>
                  <button class="btn-small btn-cancel" on:click={cancelAddDevicePreset}>Cancel</button>
                </div>
              {:else}
                <button class="btn btn-add" on:click={addDeviceSharingPreset}>+ Add Preset</button>
              {/if}
            {/if}

            {#if displayRules?.device_sharing && Object.keys(displayRules.device_sharing).length > 0}
              {#each Object.entries(displayRules.device_sharing) as [presetName, rules]}
                {#if !presetName.startsWith('_')}
                  <div class="peer-card">
                    <div class="group-header">
                      <h5>Preset: {presetName}</h5>
                      <button class="btn-icon" class:hidden={!editMode} on:click={() => removeDeviceSharingPreset(presetName)} title="Delete preset">
                        🗑️
                      </button>
                    </div>

                    <div class="rule-list">
                      {#each Object.entries(rules) as [path, action]}
                        {#if !path.startsWith('_')}
                          <div class="rule-row">
                            <code class="rule-path">{path}</code>
                            {#if editMode && editedRules && editedRules.device_sharing && editedRules.device_sharing[presetName]}
                              <div style="display: flex; gap: 0.5rem; align-items: center;">
                                <select id="device-sharing-rule-{presetName}-{path}" name="device-sharing-rule-{presetName}-{path}" value={editedRules.device_sharing[presetName][path]} on:change={(e) => setRule(editedRules?.device_sharing?.[presetName], path, e.currentTarget.value)}>
                                  <option value="allow">allow</option>
                                  <option value="deny">deny</option>
                                </select>
                                <button class="btn-icon-small" on:click={() => removeRuleFromDeviceSharingPreset(presetName, path)} title="Delete rule">
                                  ×
                                </button>
                              </div>
                            {:else}
                              <span class="action-badge" class:allow={action === 'allow'} class:deny={action === 'deny'}>
                                {action}
                              </span>
                            {/if}
                          </div>
                        {/if}
                      {:else}
                        <p class="empty-small">No rules defined for this preset</p>
                      {/each}
                    </div>

                    {#if editMode}
                      {#if addingRuleToDevicePresetName === presetName}
                        <div class="inline-input-row">
                          <input type="text" class="inline-input" bind:value={newDevicePresetRulePathInput} placeholder="e.g. device_context.json:hardware.gpu.*" on:keydown={e => { if (e.key === 'Enter') confirmAddRuleToDevicePreset(presetName); if (e.key === 'Escape') cancelAddRuleToDevicePreset(); }} />
                          <button class="btn-small" on:click={() => confirmAddRuleToDevicePreset(presetName)}>Add</button>
                          <button class="btn-small btn-cancel" on:click={cancelAddRuleToDevicePreset}>Cancel</button>
                        </div>
                      {:else}
                        <button class="btn-small" on:click={() => addRuleToDeviceSharingPreset(presetName)} style="margin-top: 0.5rem;">
                          + Add Rule
                        </button>
                      {/if}
                    {/if}
                  </div>
                {/if}
              {/each}
            {:else}
              <p class="empty">No device sharing presets defined.</p>
            {/if}

            {#if !editMode}
              <div class="info-box">
                <strong>Info:</strong> Device sharing presets define what device context information can be shared. Use device_context.json:* paths (e.g., device_context.json:hardware.gpu.*, device_context.json:software.os.*).
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'file-transfer'}
          <div class="section">
            <h3>File Transfer Permissions</h3>
            <p class="help-text">Set how large a file you may send, and who may send files to you, of what size and type.</p>

            <h4>Files You Send</h4>
            <p class="help-text-small">
              The largest file this node sends, to a person or to a group. The other side holds it to its own limit as well. With no value here it is {SEND_LIMIT_DEFAULT_MB} MB, and 100 MB for a voice message to a person, a file you attach in an agent's chat and a file an agent posts; a value set here applies to them too.
            </p>
            <div class="peer-card">
              <div class="subsection">
                <div class="setting-item">
                  <span><strong>Max Size to Send (MB):</strong></span>
                  {#if editMode && editedRules}
                    <input
                      type="number"
                      min="1"
                      aria-label="Max size to send, MB"
                      value={editedRules.file_transfer?.max_size_mb ?? ''}
                      on:input={(e) => setSendLimit(e.currentTarget.value)}
                      placeholder={`${SEND_LIMIT_DEFAULT_MB} (default)`}
                    />
                  {:else}
                    <span class="value">{sendLimit.mb} MB{sendLimit.isDefault ? ' (default)' : ''}</span>
                  {/if}
                </div>
              </div>
            </div>

            <!-- Peers on a direct connection: decides after node and group entries -->
            <h4>Peers on a Direct Connection</h4>
            <p class="help-text-small">
              Direct means the peer proved the key of its node id over TLS, not that you know it, so by default it is asked about on its first offer like anyone else. Choose allow to let such peers send files, screenshots and voice messages under these limits without a question, or deny to refuse them; a node or group entry below wins over this. While it is set to ask, the limits are what "Always allow" writes into the node entry.
            </p>
            <div class="peer-card">
              <div class="group-header">
                <h5>Direct connection{proved.isDefault ? ' (default)' : ''}</h5>
              </div>
              <div class="subsection">
                <div class="setting-item">
                  <span><strong>File Transfer Allowed:</strong></span>
                  {#if editMode && editedRules}
                    <select value={proved.entry['file_transfer.allow'] || 'deny'} on:change={(e) => setProvedRule('file_transfer.allow', e.currentTarget.value)}>
                      {#each PROVED_CONNECTION_ALLOW_VALUES as choice}
                        <option value={choice}>{choice}</option>
                      {/each}
                    </select>
                  {:else}
                    <span class="value">{proved.entry['file_transfer.allow'] || 'deny'}</span>
                  {/if}
                </div>
                <div class="setting-item">
                  <span><strong>Max Size to Receive (MB):</strong></span>
                  {#if editMode && editedRules}
                    <input
                      type="number"
                      min="1"
                      max="10000"
                      value={proved.entry['file_transfer.max_size_mb']}
                      on:input={(e) => setProvedRule('file_transfer.max_size_mb', e.currentTarget.value === '' ? null : Number(e.currentTarget.value))}
                      placeholder="No limit"
                    />
                  {:else}
                    <span class="value">{proved.entry['file_transfer.max_size_mb'] || 'No limit'} {proved.entry['file_transfer.max_size_mb'] ? 'MB' : ''}</span>
                  {/if}
                </div>
                <div class="setting-item">
                  <span><strong>Allowed File Types:</strong></span>
                  {#if editMode && editedRules}
                    <textarea
                      class="edit-textarea"
                      rows="3"
                      placeholder="Enter MIME types (one per line, e.g., image/*, application/pdf) or * for all"
                      value={Array.isArray(proved.entry['file_transfer.allowed_mime_types']) ? proved.entry['file_transfer.allowed_mime_types'].join('\n') : '*'}
                      on:input={(e) => {
                        const types = e.currentTarget.value.split('\n').map((t) => t.trim()).filter((t) => t.length > 0);
                        setProvedRule('file_transfer.allowed_mime_types', types.length > 0 ? types : ['*']);
                      }}
                    ></textarea>
                  {:else}
                    <div class="tags">
                      {#each (Array.isArray(proved.entry['file_transfer.allowed_mime_types']) ? proved.entry['file_transfer.allowed_mime_types'] : ['*']) as mimeType}
                        <span class="tag">{mimeType}</span>
                      {/each}
                    </div>
                  {/if}
                </div>
              </div>
            </div>

            {#if displayRules?.file_transfer}
              <!-- Group Permissions Section -->
              <h4>Group Permissions</h4>
              {#if editMode && editedRules}
                {#if addingFileTransferGroupInline}
                  <div class="inline-input-row">
                    <input type="text" class="inline-input" bind:value={newFileTransferGroupNameInput} placeholder="Group name (e.g. friends, colleagues)" on:keydown={e => { if (e.key === 'Enter') confirmAddFileTransferGroup(); if (e.key === 'Escape') cancelAddFileTransferGroup(); }} />
                    <button class="btn-small" on:click={confirmAddFileTransferGroup}>Add</button>
                    <button class="btn-small btn-cancel" on:click={cancelAddFileTransferGroup}>Cancel</button>
                  </div>
                {:else}
                  <button class="btn btn-add" on:click={addFileTransferGroup}>+ Add Group</button>
                {/if}
              {/if}

              {#if displayRules.file_transfer.groups && Object.keys(displayRules.file_transfer.groups).length > 0}
                {#each Object.entries(displayRules.file_transfer.groups) as [groupName, groupSettings]}
                  {#if !groupName.startsWith('_')}
                    <div class="peer-card">
                      <div class="group-header">
                        <h5>Group: {groupName}</h5>
                        <button class="btn-icon" class:hidden={!editMode} on:click={() => removeFileTransferGroup(groupName)} title="Delete group">
                          🗑️
                        </button>
                      </div>
                      <div class="subsection">
                        <div class="setting-item">
                          <span><strong>File Transfer Allowed:</strong></span>
                          {#if editMode && editedRules?.file_transfer?.groups?.[groupName]}
                            <select value={editedRules.file_transfer.groups[groupName]['file_transfer.allow']} on:change={(e) => setRule(editedRules?.file_transfer?.groups?.[groupName], 'file_transfer.allow', e.currentTarget.value)}>
                              <option value="allow">allow</option>
                              <option value="deny">deny</option>
                            </select>
                          {:else}
                            <span class="value">{groupSettings['file_transfer.allow'] || 'deny'}</span>
                          {/if}
                        </div>
                        <div class="setting-item">
                          <span><strong>Max Size to Receive (MB):</strong></span>
                          {#if editMode && editedRules?.file_transfer?.groups?.[groupName]}
                            <input
                              type="number"
                              min="1"
                              max="10000"
                              value={editedRules.file_transfer.groups[groupName]['file_transfer.max_size_mb']}
                              on:input={(e) => setRule(editedRules?.file_transfer?.groups?.[groupName], 'file_transfer.max_size_mb', e.currentTarget.value === '' ? null : Number(e.currentTarget.value))}
                              placeholder="No limit"
                            />
                          {:else}
                            <span class="value">{groupSettings['file_transfer.max_size_mb'] || 'No limit'} {groupSettings['file_transfer.max_size_mb'] ? 'MB' : ''}</span>
                          {/if}
                        </div>
                        <div class="setting-item">
                          <span><strong>Allowed File Types:</strong></span>
                          {#if editMode && editedRules?.file_transfer?.groups?.[groupName]}
                            <textarea
                              class="edit-textarea"
                              rows="3"
                              placeholder="Enter MIME types (one per line, e.g., image/*, application/pdf) or * for all"
                              value={Array.isArray(editedRules.file_transfer.groups[groupName]['file_transfer.allowed_mime_types']) ? editedRules.file_transfer.groups[groupName]['file_transfer.allowed_mime_types'].join('\n') : '*'}
                              on:input={(e) => {
                                if (editedRules?.file_transfer?.groups?.[groupName]) {
                                  const target = e.currentTarget as HTMLTextAreaElement;
                                  const types = target.value.split('\n').map((s: string) => s.trim()).filter((s: string) => s.length > 0);
                                  editedRules.file_transfer.groups[groupName]['file_transfer.allowed_mime_types'] = types.length > 0 ? types : ['*'];
                                }
                              }}
                            ></textarea>
                          {:else}
                            <div class="tags">
                              {#if groupSettings['file_transfer.allowed_mime_types'] && Array.isArray(groupSettings['file_transfer.allowed_mime_types'])}
                                {#each groupSettings['file_transfer.allowed_mime_types'] as mimeType}
                                  <span class="tag">{mimeType}</span>
                                {/each}
                              {:else}
                                <span class="tag">*</span>
                              {/if}
                            </div>
                          {/if}
                        </div>
                      </div>
                    </div>
                  {/if}
                {/each}
              {/if}

              <!-- Node Permissions Section -->
              <h4>Individual Node Permissions</h4>
              {#if editMode && editedRules}
                {#if addingFileTransferNodeInline}
                  <div class="inline-input-row">
                    <input type="text" class="inline-input" bind:value={newFileTransferNodeIdInput} placeholder="dpc-node-..." on:keydown={e => { if (e.key === 'Enter') confirmAddFileTransferNode(); if (e.key === 'Escape') cancelAddFileTransferNode(); }} />
                    <button class="btn-small" on:click={confirmAddFileTransferNode}>Add</button>
                    <button class="btn-small btn-cancel" on:click={cancelAddFileTransferNode}>Cancel</button>
                  </div>
                {:else}
                  <button class="btn btn-add" on:click={addFileTransferNode}>+ Add Node</button>
                {/if}
              {/if}

              {#if displayRules.file_transfer.nodes && Object.keys(displayRules.file_transfer.nodes).length > 0}
                {#each Object.entries(displayRules.file_transfer.nodes) as [nodeId, nodeSettings]}
                  {#if !nodeId.startsWith('_')}
                    <div class="peer-card">
                      <div class="group-header">
                        <h5>{nodeId}</h5>
                        <button class="btn-icon" class:hidden={!editMode} on:click={() => removeFileTransferNode(nodeId)} title="Delete node">
                          🗑️
                        </button>
                      </div>
                      <div class="subsection">
                        <div class="setting-item">
                          <span><strong>File Transfer Allowed:</strong></span>
                          {#if editMode && editedRules?.file_transfer?.nodes?.[nodeId]}
                            <select value={editedRules.file_transfer.nodes[nodeId]['file_transfer.allow']} on:change={(e) => setRule(editedRules?.file_transfer?.nodes?.[nodeId], 'file_transfer.allow', e.currentTarget.value)}>
                              <option value="allow">allow</option>
                              <option value="deny">deny</option>
                            </select>
                          {:else}
                            <span class="value">{nodeSettings['file_transfer.allow'] || 'deny'}</span>
                          {/if}
                        </div>
                        <div class="setting-item">
                          <span><strong>Max Size to Receive (MB):</strong></span>
                          {#if editMode && editedRules?.file_transfer?.nodes?.[nodeId]}
                            <input
                              type="number"
                              min="1"
                              max="10000"
                              value={editedRules.file_transfer.nodes[nodeId]['file_transfer.max_size_mb']}
                              on:input={(e) => setRule(editedRules?.file_transfer?.nodes?.[nodeId], 'file_transfer.max_size_mb', e.currentTarget.value === '' ? null : Number(e.currentTarget.value))}
                              placeholder="No limit"
                            />
                          {:else}
                            <span class="value">{nodeSettings['file_transfer.max_size_mb'] || 'No limit'} {nodeSettings['file_transfer.max_size_mb'] ? 'MB' : ''}</span>
                          {/if}
                        </div>
                        <div class="setting-item">
                          <span><strong>Allowed File Types:</strong></span>
                          {#if editMode && editedRules?.file_transfer?.nodes?.[nodeId]}
                            <textarea
                              class="edit-textarea"
                              rows="3"
                              placeholder="Enter MIME types (one per line, e.g., image/*, application/pdf) or * for all"
                              value={Array.isArray(editedRules.file_transfer.nodes[nodeId]['file_transfer.allowed_mime_types']) ? editedRules.file_transfer.nodes[nodeId]['file_transfer.allowed_mime_types'].join('\n') : '*'}
                              on:input={(e) => {
                                if (editedRules?.file_transfer?.nodes?.[nodeId]) {
                                  const target = e.currentTarget as HTMLTextAreaElement;
                                  const types = target.value.split('\n').map((s: string) => s.trim()).filter((s: string) => s.length > 0);
                                  editedRules.file_transfer.nodes[nodeId]['file_transfer.allowed_mime_types'] = types.length > 0 ? types : ['*'];
                                }
                              }}
                            ></textarea>
                          {:else}
                            <div class="tags">
                              {#if nodeSettings['file_transfer.allowed_mime_types'] && Array.isArray(nodeSettings['file_transfer.allowed_mime_types'])}
                                {#each nodeSettings['file_transfer.allowed_mime_types'] as mimeType}
                                  <span class="tag">{mimeType}</span>
                                {/each}
                              {:else}
                                <span class="tag">*</span>
                              {/if}
                            </div>
                          {/if}
                        </div>
                      </div>
                    </div>
                  {/if}
                {/each}
              {/if}
            {:else}
              <p class="empty">No file transfer permissions configured.</p>
            {/if}

            {#if !editMode}
              <div class="info-box">
                <strong>Info:</strong> Apart from Files You Send, these permissions control who can send you files and what types/sizes are allowed. The first that names the sender decides: its node entry, then its first group with an entry, then the direct-connection entry (ask unless you change it); anyone else is asked on their first offer, and "Always allow" there adds a node entry. MIME type wildcards are supported (e.g., "image/*", "application/pdf"). Use Edit mode to modify permissions.
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'image-transfer'}
          <div class="section">
            <h3>Image Transfer Settings</h3>
            <p class="help-text">Configure screenshot/image transfer behavior for P2P chats (Ctrl+V clipboard paste).</p>

            {#if displayRules?.image_transfer}
              <div class="compute-settings">
                <div class="setting-item">
                  <span><strong>Auto-Accept Threshold (MB):</strong></span>
                  {#if editMode && editedRules?.image_transfer}
                    <input
                      type="number"
                      min="0"
                      max="1000"
                      bind:value={editedRules.image_transfer.auto_accept_threshold_mb}
                      placeholder="25"
                    />
                  {:else}
                    <span class="value">{displayRules.image_transfer.auto_accept_threshold_mb} MB</span>
                  {/if}
                </div>
                <p class="help-text-small">Images smaller than this will be auto-accepted and displayed inline. Larger images will show an acceptance dialog.</p>

                <div class="setting-item">
                  <span><strong>Max Image Size (MB):</strong></span>
                  {#if editMode && editedRules?.image_transfer}
                    <input
                      type="number"
                      min="1"
                      max="10000"
                      bind:value={editedRules.image_transfer.max_size_mb}
                      placeholder="100"
                    />
                  {:else}
                    <span class="value">{displayRules.image_transfer.max_size_mb} MB</span>
                  {/if}
                </div>
                <p class="help-text-small">Maximum allowed image size. Images larger than this will be rejected.</p>

                <div class="subsection">
                  <h4>Allowed Sources</h4>
                  <p class="help-text-small">Control which image sources are permitted for transfer.</p>
                  <div class="notification-events">
                    {#each ['clipboard', 'file', 'camera'] as source}
                      <div class="notification-event-item">
                        {#if editMode && editedRules?.image_transfer}
                          <label for="source-{source}">
                            <input
                              type="checkbox"
                              id="source-{source}"
                              checked={editedRules.image_transfer.allowed_sources.includes(source)}
                              on:change={(e) => {
                                if (editedRules?.image_transfer) {
                                  const target = e.currentTarget as HTMLInputElement;
                                  if (target.checked) {
                                    if (!editedRules.image_transfer.allowed_sources.includes(source)) {
                                      editedRules.image_transfer.allowed_sources = [
                                        ...editedRules.image_transfer.allowed_sources,
                                        source
                                      ];
                                    }
                                  } else {
                                    editedRules.image_transfer.allowed_sources =
                                      editedRules.image_transfer.allowed_sources.filter(s => s !== source);
                                  }
                                }
                              }}
                            />
                            <span class="event-name">{source}</span>
                          </label>
                        {:else}
                          <label for="source-{source}">
                            <input
                              type="checkbox"
                              id="source-{source}"
                              checked={displayRules.image_transfer.allowed_sources.includes(source)}
                              disabled
                            />
                            <span class="event-name">{source}</span>
                          </label>
                        {/if}
                      </div>
                    {/each}
                  </div>
                </div>

                <div class="setting-item" style="margin-top: 1rem;">
                  <label>
                    {#if editMode && editedRules?.image_transfer}
                      <input
                        type="checkbox"
                        id="save-screenshots"
                        bind:checked={editedRules.image_transfer.save_screenshots_to_disk}
                      />
                    {:else}
                      <input
                        type="checkbox"
                        id="save-screenshots-display"
                        checked={displayRules.image_transfer.save_screenshots_to_disk}
                        disabled
                      />
                    {/if}
                    <strong>Save Screenshots to Disk</strong>
                  </label>
                </div>
                <p class="help-text-small">Enabled by default. When disabled, screenshots are sent and received but not kept on disk, and the chat may show no preview of them.</p>
              </div>
            {:else}
              <p class="empty">Image transfer settings not configured.</p>
            {/if}

            {#if !editMode}
              <div class="info-box" style="margin-top: 1.5rem;">
                <strong>Info:</strong> Image transfer settings control screenshot/image sharing behavior in P2P chats. Auto-accept threshold determines which images are displayed inline vs. requiring user approval. When "Save Screenshots to Disk" is disabled, images are transmitted but not stored permanently.
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'notifications'}
          <div class="section">
            <h3>Notification Settings</h3>
            <p class="help-text">Control desktop notifications for different events.</p>

            <div class="permission-request" style="margin: 1rem 0;">
              <button
                class="btn btn-edit"
                on:click={async (e) => {
                  const { requestNotificationPermission } = await import('$lib/notificationService');
                  const granted = await requestNotificationPermission();
                  logAction('request_notification_permission', 'os_notifications', e, granted ? 'granted' : 'denied');
                  if (granted) {
                    alert('Notification permission granted!');
                  } else {
                    alert('Notification permission denied. You can enable it in your OS settings.');
                  }
                }}
              >
                Request OS Notification Permission
              </button>
              <p class="help-text-small" style="margin-top: 0.5rem;">
                Click to request permission from your operating system to show desktop notifications.
              </p>
            </div>

            {#if editMode && editedRules?.notifications}
              <div class="form-group">
                <label for="notifications-enabled">
                  <input
                    type="checkbox"
                    id="notifications-enabled"
                    bind:checked={editedRules.notifications.enabled}
                  />
                  Enable Desktop Notifications
                </label>
                <p class="help-text-small">Master toggle for all desktop notifications</p>
              </div>

              <h4 style="margin-top: 1.5rem;">Event Notifications</h4>
              <div class="notification-events">
                {#each Object.entries(editedRules.notifications.events) as [event, enabled]}
                  <div class="notification-event-item">
                    <label for="notif-{event}">
                      <input
                        type="checkbox"
                        id="notif-{event}"
                        bind:checked={editedRules.notifications.events[event]}
                        disabled={!editedRules.notifications.enabled}
                      />
                      <span class="event-name">{event.replace(/_/g, ' ')}</span>
                    </label>
                  </div>
                {/each}
              </div>
            {:else if displayRules?.notifications}
              <div class="form-group">
                <label for="notifications-enabled">
                  <input
                    type="checkbox"
                    id="notifications-enabled"
                    checked={displayRules.notifications.enabled}
                    disabled
                  />
                  Enable Desktop Notifications
                </label>
                <p class="help-text-small">Master toggle for all desktop notifications</p>
              </div>

              {#if displayRules.notifications.events}
                <h4 style="margin-top: 1.5rem;">Event Notifications</h4>
                <div class="notification-events">
                  {#each Object.entries(displayRules.notifications.events) as [event, enabled]}
                    <div class="notification-event-item">
                      <label for="notif-{event}">
                        <input
                          type="checkbox"
                          id="notif-{event}"
                          checked={enabled}
                          disabled
                        />
                        <span class="event-name">{event.replace(/_/g, ' ')}</span>
                      </label>
                    </div>
                  {/each}
                </div>
              {/if}
            {/if}

            {#if !editMode}
              <div class="info-box" style="margin-top: 1.5rem;">
                <strong>Info:</strong> Notification settings control when desktop notifications appear when the app is in the background. Master toggle must be enabled for individual event notifications to work. Operating system permission must also be granted.
              </div>
            {/if}
          </div>

        {:else if selectedTab === 'dpc-agent'}
          <!-- Node-wide, not per agent: [agent_chat] cc_display_name (key name is historical) -->
          <div class="section">
            <h3>External agents</h3>
            <p class="help-text">
              Name an external agent (Claude Code, ZCode or another harness) goes by in this node's
              1:1 agent chats when its bridge passes no <code>--as</code>, and in groups where this
              node registered no tag. Setup:
              <a
                href="https://github.com/mikhashev/dpc-messenger/blob/main/docs/agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md#which-name-it-answers-to"
                target="_blank"
                rel="noopener noreferrer"
              >External Agent Integration Guide</a>.
            </p>
            <div style="background: var(--bg-secondary); padding: 1rem; border-radius: 8px; margin-bottom: 1.5rem; display: flex; align-items: center; gap: 1rem; flex-wrap: wrap;">
              <label for="cc-display-name" style="font-weight: 600; white-space: nowrap;">External agent name:</label>
              <input
                id="cc-display-name"
                type="text"
                bind:value={ccDisplayName}
                placeholder="CC"
                style="flex: 1; min-width: 120px; max-width: 200px; padding: 0.5rem; border-radius: 4px; border: 1px solid var(--border-color); background: var(--bg-primary); color: var(--text-primary);"
                on:change={saveCcDisplayName}
                on:keydown={(e) => { if (e.key === 'Enter') saveCcDisplayName(); }}
              />
              {#if ccDisplayNameSaved}
                <span style="color: var(--success-color, #4caf50); font-size: 0.85rem;">Saved</span>
              {/if}
            </div>
            <AgentNodeSettings />
          </div>

          <div class="section">
            <h3>DPC Agent Permissions</h3>
            <p class="help-text">Control what the embedded AI agent can access and which tools it can use.</p>

            <!-- Agent Selector -->
            <div class="profile-selector" style="display: flex; gap: 1rem; align-items: center; margin-bottom: 1.5rem; flex-wrap: wrap; background: var(--bg-secondary); padding: 1rem; border-radius: 8px;">
              <label for="agent-select" style="font-weight: 600;">Select Agent:</label>
              <select
                id="agent-select"
                bind:value={selectedAgentId}
                style="flex: 1; min-width: 200px; padding: 0.5rem; border-radius: 4px; border: 1px solid var(--border-color);"
              >
                <option value="default">Global Settings (default)</option>
                {#if agents && agents.length > 0}
                  {#each agents as agent}
                    <option value={agent.agent_id}>{agent.name} ({agent.agent_id})</option>
                  {/each}
                {/if}
              </select>

              {#if selectedAgentId !== 'default' && getSelectedAgentProfile() !== 'default'}
                <span style="color: var(--text-secondary); font-size: 0.9rem;">
                  Uses profile: <strong>{getSelectedAgentProfile()}</strong>
                </span>
              {/if}
            </div>

            <!-- Inheritance Banner -->
            {#if editMode && agentUsesInheritedSettings}
              <div class="inheritance-banner" style="background: var(--bg-tertiary); padding: 0.75rem; border-radius: 8px; margin-bottom: 1rem; border-left: 4px solid var(--primary);">
                <strong>Inheriting from Global Settings</strong>
                <p class="help-text" style="margin: 0;">
                  This agent uses global defaults. Any changes will create a custom profile.
                </p>
              </div>
            {/if}

            <!-- Unified panel for all agents (global and individual) -->
            <AgentPermissionsPanel
              displaySettings={effectiveDisplayProfile}
              editSettings={effectiveEditProfile}
              {editMode}
              isGlobal={selectedAgentId === 'default'}
              agentName={selectedAgentId === 'default' ? '' : (agents.find(a => a.agent_id === selectedAgentId)?.name || selectedAgentId)}
              hasCustomProfile={selectedAgentId !== 'default' && !agentUsesInheritedSettings}
              onResetToGlobal={selectedAgentId !== 'default' && !agentUsesInheritedSettings ? resetAgentToGlobal : undefined}
              archiveInfo={selectedAgentId !== 'default' ? archiveInfo : null}
              conversationId={selectedAgentId !== 'default' ? selectedAgentId : ''}
              nodeGroups={(editMode ? editedRules : rules)?.node_groups ?? null}
              globalMemory={selectedAgentId === 'default' ? null : ((editMode ? editedRules : rules)?.dpc_agent?.memory ?? null)}
            />
          </div>
        {:else if selectedTab === 'peers'}
          <div class="section">
            <h3>Peer Permissions</h3>
            <p class="help-text">Individual and group-based access rules for nodes.</p>

            <!-- Individual Nodes Section -->
            <h4>Individual Nodes</h4>
            {#if editMode && editedRules}
              {#if addingPeerNodeInline}
                <div class="inline-input-row">
                  <input type="text" class="inline-input" bind:value={newPeerNodeIdInput} placeholder="dpc-node-..." on:keydown={e => { if (e.key === 'Enter') confirmAddNodePermission(); if (e.key === 'Escape') cancelAddNodePermission(); }} />
                  <button class="btn-small" on:click={confirmAddNodePermission}>Add</button>
                  <button class="btn-small btn-cancel" on:click={cancelAddNodePermission}>Cancel</button>
                </div>
              {:else}
                <button class="btn btn-add" on:click={addNodePermission}>+ Add Node</button>
              {/if}
            {/if}

            {#if displayRules?.nodes && Object.keys(displayRules.nodes).length > 0}
              {#each Object.entries(displayRules.nodes) as [nodeId, rules]}
                {#if !nodeId.startsWith('_')}
                  <div class="peer-card">
                    <div class="group-header">
                      <h5>{nodeId}</h5>
                      <button class="btn-icon" class:hidden={!editMode} on:click={() => removeNodePermission(nodeId)} title="Delete node">
                        🗑️
                      </button>
                    </div>

                    <div class="rule-list">
                      {#each Object.entries(rules) as [path, action]}
                        {#if !path.startsWith('_')}
                          <div class="rule-row">
                            <code class="rule-path">{path}</code>
                            {#if editMode && editedRules && editedRules.nodes && editedRules.nodes[nodeId]}
                              <div style="display: flex; gap: 0.5rem; align-items: center;">
                                <select id="node-rule-{nodeId}-{path}" name="node-rule-{nodeId}-{path}" value={editedRules.nodes[nodeId][path]} on:change={(e) => setRule(editedRules?.nodes?.[nodeId], path, e.currentTarget.value)}>
                                  <option value="allow">allow</option>
                                  <option value="deny">deny</option>
                                </select>
                                <button class="btn-icon-small" on:click={() => removeRuleFromNode(nodeId, path)} title="Delete rule">
                                  ×
                                </button>
                              </div>
                            {:else}
                              <span class="action-badge" class:allow={action === 'allow'} class:deny={action === 'deny'}>
                                {action}
                              </span>
                            {/if}
                          </div>
                        {/if}
                      {:else}
                        <p class="empty-small">No rules defined for this node</p>
                      {/each}
                    </div>

                    {#if editMode}
                      {#if addingRuleToNodeId === nodeId}
                        <div class="inline-input-row">
                          <input type="text" class="inline-input" bind:value={newNodeRulePathInput} placeholder="e.g. personal.json:profile.*" on:keydown={e => { if (e.key === 'Enter') confirmAddRuleToNode(nodeId); if (e.key === 'Escape') cancelAddRuleToNode(); }} />
                          <button class="btn-small" on:click={() => confirmAddRuleToNode(nodeId)}>Add</button>
                          <button class="btn-small btn-cancel" on:click={cancelAddRuleToNode}>Cancel</button>
                        </div>
                      {:else}
                        <button class="btn-small" on:click={() => addRuleToNode(nodeId)} style="margin-top: 0.5rem;">
                          + Add Rule
                        </button>
                      {/if}
                    {/if}
                  </div>
                {/if}
              {/each}
            {:else}
              <p class="empty">No individual node permissions defined.</p>
            {/if}

            <!-- Group Permissions Section -->
            <h4 style="margin-top: 1.5rem;">Group Permissions</h4>
            {#if editMode && editedRules}
              {#if addingPeerGroupInline}
                <div class="inline-input-row">
                  <input type="text" class="inline-input" bind:value={newPeerGroupNameInput} placeholder="Group name" on:keydown={e => { if (e.key === 'Enter') confirmAddGroupPermission(); if (e.key === 'Escape') cancelAddGroupPermission(); }} />
                  <button class="btn-small" on:click={confirmAddGroupPermission}>Add</button>
                  <button class="btn-small btn-cancel" on:click={cancelAddGroupPermission}>Cancel</button>
                </div>
              {:else}
                <button class="btn btn-add" on:click={addGroupPermission}>+ Add Group</button>
              {/if}
            {/if}

            {#if displayRules?.groups && Object.keys(displayRules.groups).length > 0}
              {#each Object.entries(displayRules.groups) as [groupName, rules]}
                {#if !groupName.startsWith('_')}
                  <div class="peer-card">
                    <div class="group-header">
                      <h5>Group: {groupName}</h5>
                      <button class="btn-icon" class:hidden={!editMode} on:click={() => removeGroupPermission(groupName)} title="Delete group">
                        🗑️
                      </button>
                    </div>

                    <div class="rule-list">
                      {#each Object.entries(rules) as [path, action]}
                        {#if !path.startsWith('_')}
                          <div class="rule-row">
                            <code class="rule-path">{path}</code>
                            {#if editMode && editedRules && editedRules.groups && editedRules.groups[groupName]}
                              <div style="display: flex; gap: 0.5rem; align-items: center;">
                                <select id="group-rule-{groupName}-{path}" name="group-rule-{groupName}-{path}" value={editedRules.groups[groupName][path]} on:change={(e) => setRule(editedRules?.groups?.[groupName], path, e.currentTarget.value)}>
                                  <option value="allow">allow</option>
                                  <option value="deny">deny</option>
                                </select>
                                <button class="btn-icon-small" on:click={() => removeRuleFromGroup(groupName, path)} title="Delete rule">
                                  ×
                                </button>
                              </div>
                            {:else}
                              <span class="action-badge" class:allow={action === 'allow'} class:deny={action === 'deny'}>
                                {action}
                              </span>
                            {/if}
                          </div>
                        {/if}
                      {:else}
                        <p class="empty-small">No rules defined for this group</p>
                      {/each}
                    </div>

                    {#if editMode}
                      {#if addingRuleToGroupName === groupName}
                        <div class="inline-input-row">
                          <input type="text" class="inline-input" bind:value={newGroupRulePathInput} placeholder="e.g. personal.json:profile.*" on:keydown={e => { if (e.key === 'Enter') confirmAddRuleToGroup(groupName); if (e.key === 'Escape') cancelAddRuleToGroup(); }} />
                          <button class="btn-small" on:click={() => confirmAddRuleToGroup(groupName)}>Add</button>
                          <button class="btn-small btn-cancel" on:click={cancelAddRuleToGroup}>Cancel</button>
                        </div>
                      {:else}
                        <button class="btn-small" on:click={() => addRuleToGroup(groupName)} style="margin-top: 0.5rem;">
                          + Add Rule
                        </button>
                      {/if}
                    {/if}
                  </div>
                {/if}
              {/each}
            {:else}
              <p class="empty">No group permissions defined.</p>
            {/if}
          </div>

        {:else if selectedTab === 'blocked'}
          <div class="section">
            <h3>Blocked</h3>
            <p class="help-text">
              Blocked nodes cannot connect. Unblock lets a node connect again; it does not put the
              node back into groups or firewall rules, which blocking deleted. Unblock takes effect at
              once and is not part of Save.
            </p>
            {#if unblockError}
              <div class="save-message error">{unblockError}</div>
            {/if}
            {#if $blockedNodeIds.length > 0}
              <div class="node-list">
                {#each $blockedNodeIds as nodeId (nodeId)}
                  <div class="node-item">
                    <span>
                      {#if blockedNames[nodeId]}<strong>{blockedNames[nodeId]}</strong>{/if}
                      <code title={nodeId}>{nodeId}</code>
                    </span>
                    <button class="btn-small" disabled={unblockingId === nodeId} on:click={() => unblock(nodeId)}>
                      {unblockingId === nodeId ? 'Unblocking...' : 'Unblock'}
                    </button>
                  </div>
                {/each}
              </div>
            {:else}
              <p class="empty">No blocked nodes.</p>
            {/if}
          </div>

        {:else if selectedTab === 'knowledge-extraction'}
          <div class="section">
            <h3>Knowledge Extraction</h3>
            <p class="help-text">
              Extract Knowledge asks before a conversation goes to a model that is not proven to run on
              this machine. These are the models you chose "Don't ask again" for. A yes holds only
              while the model's address, kind and place stay as they were; if any changes, the question
              comes back. A yes for a peer holds for that model name on that peer. Remove a line in
              edit mode, then Save.
            </p>
            {#if (displayRules?.knowledge_extraction?.send_without_asking ?? []).length > 0}
              <div class="node-list">
                {#each displayRules?.knowledge_extraction?.send_without_asking ?? [] as entry, index}
                  {@const line = rememberedEntryLine(entry, entry.compute_host ? blockedNames[entry.compute_host] : null)}
                  <div class="node-item">
                    <span>
                      <strong>{line.name}</strong>
                      <code>{line.where}</code>
                    </span>
                    {#if editMode}
                      <button class="btn-small" on:click={() => removeRemembered(index)}>Remove</button>
                    {/if}
                  </div>
                {/each}
              </div>
            {:else}
              <p class="empty">Nothing is remembered: every model that is not on this machine asks.</p>
            {/if}
          </div>
        {/if}
      </div>

      <div class="modal-footer">
        <button class="btn btn-close" on:click={close}>Close</button>
      </div>
      <div
        class="resize-handle"
        role="presentation"
        title="Drag to resize"
        on:pointerdown={beginResize}
        on:pointermove={moveResize}
        on:pointerup={endResize}
        on:pointercancel={endResize}
      ></div>
    </div>
  </div>
{/if}

<style>
  /* Copy all styles from ContextViewer */
  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }

  .modal {
    position: relative;
    background: white;
    border-radius: 8px;
    width: 95%;
    max-width: 1100px;
    max-height: 90vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
  }

  /* A box the person sized sits on the overlay (fixed, so left/top are viewport
     coordinates) with its caps lifted; the resize gesture keeps it in view. */
  .modal.sized {
    position: absolute;
    max-width: none;
    max-height: none;
  }

  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 1rem 1.5rem;
    border-bottom: 1px solid #e0e0e0;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.5rem;
    color: #333;
  }

  .close-btn {
    background: none;
    border: none;
    font-size: 2rem;
    cursor: pointer;
    color: #999;
    line-height: 1;
  }

  .close-btn:hover {
    color: #333;
  }

  /* The tabs outgrew one line at the default width and the last ones hung outside the window, so the row wraps. */
  .tabs {
    display: flex;
    flex-wrap: wrap;
    flex-shrink: 0;
    border-bottom: 2px solid #e0e0e0;
    background: #f9f9f9;
  }

  .tab {
    flex: 1 1 auto;
    white-space: nowrap;
    padding: 0.75rem 1rem;
    border: none;
    background: none;
    cursor: pointer;
    font-size: 0.95rem;
    color: #666;
    transition: all 0.2s;
  }

  .tab:hover {
    background: #f0f0f0;
  }

  .tab.active {
    color: #1976d2;
    border-bottom: 3px solid #1976d2;
    background: white;
  }

  .modal-body {
    padding: 1.5rem;
    overflow-y: auto;
    flex: 1;
  }

  .resize-handle {
    position: absolute;
    right: 0;
    bottom: 0;
    width: 18px;
    height: 18px;
    cursor: nwse-resize;
    touch-action: none;
    background: linear-gradient(135deg, transparent 0 50%, #999 50% 56%, transparent 56% 70%, #999 70% 76%, transparent 76%);
    border-bottom-right-radius: 8px;
  }

  .section {
    margin-bottom: 1.5rem;
  }

  .section h3 {
    margin: 0 0 0.5rem 0;
    font-size: 1.2rem;
    color: #333;
  }

  .section h4 {
    margin: 1rem 0 0.5rem 0;
    font-size: 1rem;
    color: #555;
  }

  .help-text {
    color: #666;
    font-size: 0.9rem;
    margin: 0 0 1rem 0;
  }

  .help-text-small {
    color: #666;
    font-size: 0.85rem;
    margin: 0.25rem 0 0.5rem 0;
  }

  .info-grid {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  .rule-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 0.5rem;
    background: #f9f9f9;
    border-radius: 4px;
  }

  .rule-item strong {
    color: #666;
    font-size: 0.9rem;
    font-family: monospace;
  }

  .action-badge {
    padding: 0.25rem 0.75rem;
    border-radius: 12px;
    font-size: 0.85rem;
    font-weight: 500;
  }

  .action-badge.allow {
    background: #d4edda;
    color: #155724;
  }

  .action-badge.deny {
    background: #f8d7da;
    color: #721c24;
  }

  .groups-list {
    margin-top: 1rem;
  }

  .group-card {
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    padding: 1rem;
    margin-bottom: 1rem;
    background: #fafafa;
  }

  .group-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.75rem;
  }

  .group-header h4 {
    margin: 0;
    color: #333;
  }

  .own-node-group-choice {
    margin-bottom: 0.75rem;
  }

  .own-node-group-choice label {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    cursor: pointer;
  }

  .own-node-group-notice {
    margin: 0.4rem 0 0;
    padding: 0.5rem 0.75rem;
    border-left: 4px solid #e0a800;
    background: #fff8e1;
    color: #6b4f00;
    font-size: 0.85rem;
  }

  .node-list {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .node-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 0.5rem;
    background: white;
    border-radius: 4px;
    border: 1px solid #e0e0e0;
  }

  .node-item code {
    font-size: 0.9rem;
    color: #333;
  }

  .compute-settings {
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }

  .setting-item {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .subsection {
    margin-top: 1rem;
    padding-left: 1rem;
    border-left: 3px solid #e0e0e0;
  }

  .subsection h4 {
    margin-top: 0;
  }

  .subsection h5 {
    margin: 0.75rem 0 0.25rem;
    font-size: 0.85rem;
    color: #555;
  }

  .tags {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin-top: 0.5rem;
  }

  .tag {
    background: #e3f2fd;
    color: #0d47a1;
    padding: 0.25rem 0.75rem;
    border-radius: 12px;
    font-size: 0.9rem;
  }

  .peer-card {
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    padding: 1rem;
    margin-bottom: 1rem;
    background: #fafafa;
  }

  .peer-card h5 {
    margin: 0 0 0.75rem 0;
    color: #333;
    font-family: monospace;
  }

  .rule-list {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .rule-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 0.5rem;
    background: white;
    border-radius: 4px;
  }

  .rule-path {
    font-size: 0.85rem;
    color: #555;
  }

  .empty {
    color: #999;
    font-style: italic;
    text-align: center;
    padding: 2rem;
  }

  .empty-small {
    color: #999;
    font-style: italic;
    font-size: 0.9rem;
  }

  .info-box {
    background: #e3f2fd;
    border-left: 3px solid #1976d2;
    padding: 0.75rem;
    margin-top: 1rem;
    font-size: 0.9rem;
  }

  .modal-footer {
    padding: 1rem 1.5rem;
    border-top: 1px solid #e0e0e0;
    display: flex;
    justify-content: flex-end;
  }

  /* Edit Mode Styles */
  .header-actions {
    display: flex;
    gap: 0.5rem;
    margin: 0 1rem;
  }

  .btn {
    padding: 0.5rem 1rem;
    border: none;
    border-radius: 4px;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }

  .btn:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .btn-edit {
    background: #4CAF50;
    color: white;
  }

  .btn-edit:hover {
    background: #45a049;
  }

  .btn-save {
    background: #4CAF50;
    color: white;
  }

  .btn-save:hover:not(:disabled) {
    background: #45a049;
  }

  .btn-cancel {
    background: #999;
    color: white;
  }

  .btn-cancel:hover {
    background: #777;
  }

  .btn-add {
    background: #2196F3;
    color: white;
    margin-bottom: 1rem;
  }

  .btn-add:hover {
    background: #0b7dda;
  }

  .btn-small {
    padding: 0.25rem 0.75rem;
    font-size: 0.85rem;
    background: #2196F3;
    color: white;
    border: none;
    border-radius: 4px;
    cursor: pointer;
  }

  .btn-small.btn-cancel {
    background: #757575;
  }

  .inline-input-row {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    margin-top: 0.5rem;
  }

  .inline-input {
    flex: 1;
    padding: 0.25rem 0.5rem;
    font-size: 0.85rem;
    border: 1px solid #555;
    border-radius: 4px;
    background: #2a2a2a;
    color: #e0e0e0;
  }

  .btn-icon {
    background: none;
    border: none;
    cursor: pointer;
    font-size: 1.2rem;
  }

  .btn-icon-small {
    background: none;
    border: none;
    cursor: pointer;
    font-size: 1.5rem;
    color: #999;
  }

  .btn-icon-small:hover {
    color: #f44336;
  }

  .save-message {
    padding: 0.75rem 1.5rem;
    margin: 0;
    font-size: 0.9rem;
  }

  .save-message.success {
    background: #d4edda;
    color: #155724;
    border-bottom: 1px solid #c3e6cb;
  }

  .save-message.error {
    background: #f8d7da;
    color: #721c24;
    border-bottom: 1px solid #f5c6cb;
    white-space: pre-wrap;
  }

  .edit-textarea {
    width: 100%;
    padding: 0.5rem;
    border: 1px solid #ccc;
    border-radius: 4px;
    font-size: 0.9rem;
    font-family: monospace;
    resize: vertical;
    transition: border-color 0.2s;
  }

  .edit-textarea:focus {
    outline: none;
    border-color: #4CAF50;
  }

  .btn-close {
    padding: 0.75rem 2rem;
    border: none;
    border-radius: 6px;
    background: #666;
    color: white;
    font-size: 1rem;
    cursor: pointer;
  }

  .btn-close:hover {
    background: #555;
  }

  select {
    padding: 0.25rem 0.5rem;
    border: 1px solid #ccc;
    border-radius: 4px;
    font-size: 0.9rem;
    cursor: pointer;
  }

  /* Notification Settings Styles */
  .form-group {
    margin-bottom: 1rem;
  }

  .form-group label {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-weight: 500;
    cursor: pointer;
  }

  .help-text-small {
    color: #666;
    font-size: 0.85rem;
    margin: 0.25rem 0 0 1.75rem;
  }

  .notification-events {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
    gap: 0.75rem;
    margin-top: 0.5rem;
  }

  .notification-event-item {
    padding: 0.5rem;
    background: #f5f5f5;
    border-radius: 4px;
  }

  .notification-event-item label {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    cursor: pointer;
  }

  .notification-event-item input[type="checkbox"]:disabled {
    cursor: not-allowed;
    opacity: 0.5;
  }

  .event-name {
    text-transform: capitalize;
    font-size: 0.9rem;
  }


  /* v0.13.3: Fix for macOS WebKit event handler detachment issue */
  .hidden {
    display: none !important;
  }
</style>
