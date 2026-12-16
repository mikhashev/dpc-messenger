<script lang="ts">
  /**
   * AgentPermissionsPanel - Unified panel for editing agent permissions
   * Works for both global settings (dpc_agent) and individual agent profiles
   */
  import { nodeStatus, sendCommand } from '$lib/coreService';
  import { voiceMemoryNote } from '$lib/utils/voiceMemoryExtra';
  import { MUSIC_TOOL_CATEGORY, categoryOwnerOnly, OWNER_ONLY_BADGE, OWNER_ONLY_HINT, type PermissionCategory } from '$lib/utils/musicToolPermissions';
  import { ownNodeGroupOptions, withOwnNodeGroup, ownNodeGroupLabel, ownNodeGroupDefaultLabel, ownNodeGroupOf } from '$lib/utils/ownNodeGroup';
  import { includeGroupKnowledge, withIncludeGroupKnowledge } from '$lib/utils/groupKnowledge';
  import { openPath } from '@tauri-apps/plugin-opener';
  import { onMount } from 'svelte';
  import { appendPickedPath } from '$lib/utils/pathList';
  import { summaryAgentKey, replyIsForSelectedAgent, summaryIsStale } from '$lib/utils/permissionsSummaryReply';

  export let displaySettings: any = null;  // Settings for display mode
  export let editSettings: any = null;     // Settings for edit mode (bindable)
  export let editMode: boolean = false;
  export let isGlobal: boolean = false;    // True if editing global dpc_agent settings
  export let agentName: string = '';       // Name of the selected agent (for info text)
  export let hasCustomProfile: boolean = false;  // True if agent has its own profile
  export let onResetToGlobal: (() => void) | undefined = undefined;  // Reset button callback
  // Archive status passed from FirewallEditor after get_session_archive_info
  export let archiveInfo: { count: number; max_sessions: number; archive_path: string; sessions: any[] } | null = null;
  export let conversationId: string = '';  // agent_id used as conversation_id for archive commands
  // The firewall's top-level node_groups, for the own_node_group picker (ADR-053 step 7).
  export let nodeGroups: Record<string, string[]> | null = null;
  export let globalMemory: Record<string, unknown> | null = null;  // global dpc_agent.memory, the fallback for an agent profile that does not set a key

  // ADR-056 Decision 5: absent means true, so the box is set from the helper, not bound.
  function setIncludeGroupKnowledge(value: boolean) {
    if (!editSettings) return;
    editSettings.memory = withIncludeGroupKnowledge(editSettings.memory, value);
    editSettings = editSettings;  // Trigger reactivity
  }

  function chooseOwnNodeGroup(name: string) {
    if (!editSettings) return;
    editSettings.memory = withOwnNodeGroup(editSettings.memory, name);
    editSettings = editSettings;  // Trigger reactivity
  }

  // Backend-discovered registry tools (populated on mount via list_all_tools).
  // Lets the panel surface tools that exist in code but aren't in any
  // hardcoded category below — closes the AGENT-TOOL-FIREWALL-DEFAULT-DRIFT
  // gap from S145 backlog (Mike picked Option 2 in S147 chat).
  let allRegisteredTools: Array<{name: string; description: string; default_enabled: boolean; is_restricted: boolean; owner_only?: boolean; owner_approval_for_others?: boolean}> = [];

  // Tool modules the backend could not import. Their tools are absent from the
  // list above and from every agent, and until now the only trace was a line in
  // the log — so the panel showed a shorter list and called it complete.
  let toolLoadFailures: Array<{module: string; error: string}> = [];

  // Tool definitions by category
  const toolCategories: PermissionCategory[] = [
    {
      name: 'File Operations',
      tools: [
        { key: 'read_file', label: 'Read Files', desc: 'Read files from sandbox or absolute extended paths' },
        { key: 'write_file', label: 'Write Files', desc: 'Write files to sandbox or absolute extended paths' },
        { key: 'list_dir', label: 'List Directory', desc: 'List sandbox or absolute extended path contents' },
        { key: 'repo_delete', label: 'Delete Files', desc: 'Delete files/directories in sandbox' },
        { key: 'list_extended_sandbox_paths', label: 'List Extended Paths', desc: 'View configured extended paths' },
      ]
    },
    {
      name: 'Search Tools (grep-like)',
      tools: [
        { key: 'search_files', label: 'Search Files', desc: 'Search for patterns across multiple files' },
        { key: 'search_in_file', label: 'Search in File', desc: 'Search in specific file with context' },
      ]
    },
    {
      name: 'Web Tools',
      tools: [
        { key: 'search_web', label: 'Web Search', desc: 'Search the web (DuckDuckGo, Bing, Brave, Google, Yandex, and more)' },
        { key: 'browse_page', label: 'Browse Page', desc: 'Fetch and parse web pages' },
        { key: 'fetch_json', label: 'Fetch JSON', desc: 'Fetch JSON from APIs' },
        { key: 'extract_links', label: 'Extract Links', desc: 'Extract links from pages' },
        { key: 'check_url', label: 'Check URL', desc: 'Check if URL is accessible' },
        { key: 'list_auth_domains', label: 'Auth Domains', desc: 'List domains where agent has stored credentials' },
      ]
    },
    {
      name: 'Browser Automation (Camoufox interactive)',
      tools: [
        { key: 'browser_snapshot', label: 'Snapshot', desc: 'Take accessibility snapshot of current page' },
        { key: 'browser_navigate', label: 'Navigate', desc: 'Navigate to URL in active browser session' },
        { key: 'browser_scroll', label: 'Scroll', desc: 'Scroll page up/down' },
        { key: 'browser_click', label: 'Click', desc: 'Click element on page' },
        { key: 'browser_fill', label: 'Fill', desc: 'Fill input field with text' },
        { key: 'browser_select', label: 'Select', desc: 'Choose an option of a native <select> dropdown' },
        { key: 'browser_wait_for', label: 'Wait For', desc: 'Wait for element or condition' },
        { key: 'browser_extract', label: 'Extract', desc: 'Extract data from page elements' },
        { key: 'browser_screenshot', label: 'Screenshot', desc: 'Take screenshot of current page' },
        { key: 'browser_switch_tab', label: 'Switch Tab', desc: 'Switch between browser tabs' },
        { key: 'browser_collect', label: 'Collect', desc: 'Collect structured data from page' },
        { key: 'browser_download', label: 'Download', desc: 'Save a file the page downloads into the agent sandbox' },
        { key: 'browser_close', label: 'Close', desc: 'Close browser session' },
      ]
    },
    {
      name: 'Memory & Knowledge',
      tools: [
        { key: 'update_scratchpad', label: 'Update Scratchpad', desc: 'Update agent working memory' },
        { key: 'update_identity', label: 'Update Identity', desc: 'Update agent identity' },
        { key: 'deduplicate_identity', label: 'Deduplicate Identity', desc: 'Clean up duplicate sections in identity' },
        { key: 'chat_history', label: 'Chat History', desc: 'Access chat history' },
        { key: 'knowledge_list', label: 'List Knowledge', desc: 'List knowledge topics' },
        { key: 'memory_search', label: 'Memory Search', desc: 'Search knowledge using hybrid BM25 + semantic search' },
        { key: 'get_task_board', label: 'Progress Board', desc: 'Read task history and learning progress from the shared Agent Progress Board' },
        { key: 'execute_skill', label: 'Execute Skill', desc: 'Load and follow skill strategies (Memento-Skills router — Read phase)' },
        { key: 'list_local_agents', label: 'List Local Agents', desc: 'List all agents registered on this device (read-only)' },
        { key: 'list_agent_skills', label: 'List Agent Skills', desc: 'Browse shareable skills of another local agent (read-only)' },
        { key: 'import_skill_from_agent', label: 'Import Agent Skill', desc: 'Copy a skill from another local agent (requires accept_peer_skills to be enabled)' },
        { key: 'list_my_tools', label: 'List My Tools', desc: 'List own available tools filtered by current permissions (read-only introspection)' },
        { key: 'list_my_skills', label: 'List My Skills', desc: 'List own installed skills from skill store (read-only introspection)' },
        { key: 'get_dpc_context', label: 'Get DPC Context', desc: 'Access DPC personal/device context' },
      ]
    },
    {
      name: 'Git Tools',
      tools: [
        { key: 'git_status', label: 'Git Status', desc: 'Check git status (read-only)' },
        { key: 'git_diff', label: 'Git Diff', desc: 'Show git diff (read-only)' },
        { key: 'git_log', label: 'Git Log', desc: 'Show commit history (read-only)' },
        { key: 'git_branch', label: 'Git Branch', desc: 'List branches (read-only)' },
        { key: 'git_add', label: 'Git Add', desc: 'Stage files for commit' },
        { key: 'git_commit', label: 'Git Commit', desc: 'Create commits (enforces Conventional Commits format)' },
        { key: 'git_init', label: 'Git Init', desc: 'Initialize repo (auto-runs on agent creation)' },
        { key: 'git_checkout', label: 'Git Checkout', desc: 'Switch branches or create new ones' },
        { key: 'git_merge', label: 'Git Merge', desc: 'Merge a branch into current branch' },
        { key: 'git_tag', label: 'Git Tag', desc: 'Create milestone tags' },
        { key: 'git_reset', label: 'Git Reset', desc: 'Rollback files or commits (hard=true is destructive)', isDanger: true },
        { key: 'git_snapshot', label: 'Git Snapshot', desc: 'Quick save: stage all + commit with UTC timestamp' },
        { key: 'git_push', label: 'Git Push', desc: 'Push to remote (not used — local only)', isDanger: true },
      ]
    },
    {
      name: 'Restricted Tools (security sensitive)',
      isDanger: true,
      tools: [
        { key: 'run_shell', label: 'Shell Access', desc: 'Execute shell commands' },
        { key: 'claude_code_edit', label: 'Code Editing', desc: 'Not implemented — placeholder. Code edits currently coordinated via CC (Claude Code) in group chat. See docs/agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md' },
      ]
    },
    {
      name: 'Task Queue Tools (background scheduling)',
      tools: [
        { key: 'schedule_task', label: 'Schedule Task', desc: 'Schedule tasks for future execution' },
        { key: 'get_task_status', label: 'Task Status', desc: 'Check status of scheduled tasks' },
        { key: 'register_task_type', label: 'Register Task Type', desc: 'Register new task type handlers (restricted)' },
        { key: 'list_task_types', label: 'List Task Types', desc: 'List all registered task types' },
        { key: 'unregister_task_type', label: 'Unregister Task Type', desc: 'Remove a registered task type handler (restricted)' },
      ]
    },
    {
      name: 'Messaging Tools (user communication)',
      tools: [
        { key: 'send_user_message', label: 'Send User Message', desc: 'Send Telegram messages to user (agent-initiated)' },
      ]
    },
    {
      name: 'ComfyUI Tools (image/video generation)',
      ownerOnly: true,
      tools: [
        { key: 'comfyui_submit', label: 'Submit Workflow', desc: 'Submit ComfyUI workflow for execution' },
        { key: 'comfyui_check', label: 'Check Status', desc: 'Check status of submitted workflow' },
        { key: 'comfyui_wait', label: 'Wait Complete', desc: 'Wait for workflow to complete (blocking)' },
        { key: 'comfyui_cancel_job', label: 'Cancel Own Job', desc: "Cancel this agent's own queued or running ComfyUI job in its chat (on by default)" },
        { key: 'comfyui_capabilities', label: 'Capabilities', desc: 'Check ComfyUI status, queue, node classes, models, and saved workflows' },
        { key: 'comfyui_progress', label: 'Progress', desc: 'Get real-time progress of running workflow' },
        { key: 'comfyui_convert', label: 'Convert Workflow', desc: 'Convert UI-format workflow to API format' },
      ]
    },
    // The twelve music_* tools and chat_post_file (ADR-051 D42); off by default, ask the owner for others.
    MUSIC_TOOL_CATEGORY,
    {
      name: 'Session Archives (read-only)',
      tools: [
        { key: 'read_session_archive', label: 'Read Archive', desc: 'Read archived session summary' },
        { key: 'read_session_detail', label: 'Read Detail', desc: 'Read full session detail from archive' },
        { key: 'search_session_archives', label: 'Search Archives', desc: 'Search across all archived sessions' },
      ]
    },
    {
      name: 'Audio Tools (local Whisper)',
      tools: [
        { key: 'transcribe_audio_file', label: 'Transcribe Audio', desc: 'Transcribe an audio file to a .txt via local Whisper (GPU, offline)' },
      ]
    },
    {
      name: 'Vision Tools (local VL)',
      tools: [
        { key: 'describe_image', label: 'Describe Image', desc: 'Look at an image file and describe it, or answer a question about it, via the local vision model (GPU, offline)' },
      ]
    },
  ];

  // Set of every tool key already rendered by the hardcoded categories.
  // Anything in allRegisteredTools NOT in this set is shown in a separate
  // "Other Registered Tools" section so new ToolEntry registrations
  // never go invisible (the S145 lesson — see AGENT-TOOL-FIREWALL-DEFAULT-DRIFT).
  const hardcodedToolKeys: Set<string> = new Set(
    toolCategories.flatMap(cat => cat.tools.map((t: { key: string }) => t.key))
  );

  // Derived: tools known to the backend registry but not in any hardcoded category.
  // Reactive — repopulates when allRegisteredTools arrives from list_all_tools.
  $: unmanagedTools = allRegisteredTools.filter(t => !hardcodedToolKeys.has(t.name));

  // Which configured roots are reachable right now. The webview cannot stat the
  // filesystem, so a folder on an external drive looks exactly like one that was
  // deleted — and they are not the same thing. Removing stays the user's action;
  // this only says which are unavailable at the moment.
  let pathExists: Record<string, boolean> = {};

  async function refreshPathExistence(settings: any) {
    const paths = [
      ...(settings?.sandbox_extensions?.read_only || []),
      ...(settings?.sandbox_extensions?.read_write || []),
    ].filter((p: string) => typeof p === 'string' && p.trim());
    if (!paths.length) { pathExists = {}; return; }
    try {
      const result = await sendCommand('check_paths_exist', { paths });
      pathExists = result?.exists || {};
    } catch {
      pathExists = {};  // unknown is not the same as missing: mark nothing
    }
  }

  // Re-checked whenever the shown settings change; `pathExists` is written here and
  // not read above, so this does not re-trigger itself.
  $: refreshPathExistence(displaySettings);

  // Helper to get sandbox extensions safely
  function getSandboxExtensions(settings: any, type: 'read_only' | 'read_write'): string[] {
    return settings?.sandbox_extensions?.[type] || [];
  }

  // Helper to add a path
  function ensureSandboxExtensions() {
    if (!editSettings) return;
    if (!editSettings.sandbox_extensions) {
      editSettings.sandbox_extensions = { read_only: [], read_write: [], extended_read_enabled: true, extended_write_enabled: false };
    }
    if (editSettings.sandbox_extensions.extended_read_enabled === undefined) editSettings.sandbox_extensions.extended_read_enabled = true;
    if (editSettings.sandbox_extensions.extended_write_enabled === undefined) editSettings.sandbox_extensions.extended_write_enabled = false;
  }

  function addPath(type: 'read_only' | 'read_write') {
    if (!editSettings) return;
    pathNote = { type: '', text: '' };
    ensureSandboxExtensions();
    if (!editSettings.sandbox_extensions[type]) {
      editSettings.sandbox_extensions[type] = [];
    }
    editSettings.sandbox_extensions[type] = [...editSettings.sandbox_extensions[type], ''];
    editSettings = editSettings;  // Trigger reactivity
  }

  // Tauri only: the browser dev server has no folder dialog, so no button there.
  $: canBrowse = typeof window !== 'undefined'
    && ((window as any).isTauri === true || !!(window as any).__TAURI__);
  let pathNote: { type: string; text: string } = { type: '', text: '' };
  // The note belongs to one agent's edit: it goes when the agent or the mode changes.
  $: conversationId, editMode, (pathNote = { type: '', text: '' });

  async function pickFolder(type: 'read_only' | 'read_write') {
    if (!editSettings || !canBrowse) return;
    pathNote = { type: '', text: '' };
    try {
      const { open: openDialog } = await import('@tauri-apps/plugin-dialog');
      const picked = await openDialog({ multiple: false, directory: true, title: 'Choose a folder for the agent' });
      // Editing may have been closed while the dialog was open.
      if (!editSettings || !editMode) return;
      ensureSandboxExtensions();
      const r = appendPickedPath(editSettings.sandbox_extensions[type], picked);
      if (r.added) {
        editSettings.sandbox_extensions[type] = r.list;
        editSettings = editSettings;
      } else if (typeof picked === 'string' && picked) {
        pathNote = { type, text: 'That folder is already in this list.' };
      }
    } catch (err) {
      console.error('[AgentPermissionsPanel] folder dialog failed:', err);
    }
  }

  // Ensure sandbox_extensions has extended access fields when entering edit mode
  $: if (editMode && editSettings) { ensureSandboxExtensions(); ensureMemorySettings(); }

  // Helper to remove a path
  function removePath(type: 'read_only' | 'read_write', index: number) {
    if (!editSettings?.sandbox_extensions?.[type]) return;
    editSettings.sandbox_extensions[type] = editSettings.sandbox_extensions[type].filter((_: string, i: number) => i !== index);
    editSettings = editSettings;  // Trigger reactivity
  }

  // Initialize memory object if missing
  function ensureMemorySettings() {
    if (!editSettings) return;
    if (!editSettings.memory) {
      editSettings.memory = {
        enabled: false,
        embedding_model: 'BAAI/bge-m3',
        active_recall: true,
      };
    }
  }

  // Auto-initialize skills when entering edit mode so bind:checked doesn't crash
  $: if (editMode && editSettings && !editSettings.skills) {
    ensureSkillsSettings();
  }

  // Initialize skills object if missing
  function ensureSkillsSettings() {
    if (!editSettings) return;
    if (!editSettings.skills) {
      editSettings.skills = {
        self_modify: true,
        create_new: true,
        rewrite_existing: false,
        accept_peer_skills: false,
        auto_announce_to_dht: false,
      };
    }
  }

  // Auto-initialize history settings when entering edit mode
  $: if (editMode && editSettings && !editSettings.history) {
    ensureHistorySettings();
  }

  // Initialize history object if missing.
  // ARCH-19: max_archived_sessions = 0 means unlimited (keep all archives).
  function ensureHistorySettings() {
    if (!editSettings) return;
    if (!editSettings.history) {
      editSettings.history = {
        preserve_on_reset: true,
        max_archived_sessions: 0,
        archive_include_groups: false,
      };
    }
  }

  // Archive action state
  let clearingArchives = false;
  let clearArchiveMessage = '';

  async function handleClearArchives() {
    if (!conversationId) return;
    clearingArchives = true;
    clearArchiveMessage = '';
    try {
      const result = await sendCommand('clear_session_archives', { conversation_id: conversationId, keep_latest: 0 });
      if (result.status === 'success') {
        clearArchiveMessage = `Deleted ${result.deleted_count} archive(s).`;
        // Update local archiveInfo count
        if (archiveInfo) archiveInfo = { ...archiveInfo, count: result.remaining ?? 0, sessions: [] };
      } else {
        clearArchiveMessage = `Error: ${result.message}`;
      }
    } catch (e) {
      clearArchiveMessage = `Error: ${e}`;
    } finally {
      clearingArchives = false;
    }
  }

  async function handleViewArchive() {
    if (!archiveInfo?.archive_path) return;
    try {
      await openPath(archiveInfo.archive_path);
    } catch (e) {
      console.error('Failed to open archive folder:', e);
    }
  }

  // Stored web cookies (per-agent credential vault).
  interface WebAuthDomain {
    domain: string;
    has_cookies: boolean;
    has_previous?: boolean;
    authenticated_at: string | null;
    last_used_at: string | null;
  }

  let webAuthDomains: WebAuthDomain[] = [];
  let webAuthLoadedFor = '';   // guard: keeps the reactive load from re-firing
  let webAuthLoading = false;
  let webAuthError = '';
  let webAuthMessage = '';
  let forgettingDomain = '';
  let restoringDomain = '';

  async function loadWebAuthDomains(agentId: string) {
    webAuthLoadedFor = agentId;
    webAuthLoading = true;
    webAuthError = '';
    try {
      const result = await sendCommand('web_auth_list_domains', { agent_id: agentId });
      if (result === false) {
        webAuthError = 'Backend not connected.';
        webAuthDomains = [];
      } else if (result.status === 'success') {
        webAuthDomains = result.domains ?? [];
      } else {
        webAuthError = result.message || 'Could not read the vault.';
        webAuthDomains = [];
      }
    } catch (e) {
      webAuthError = `${e}`;
      webAuthDomains = [];
    }
    webAuthLoading = false;
  }

  $: if (!isGlobal && conversationId && conversationId !== webAuthLoadedFor) {
    webAuthMessage = '';   // another agent's outcome is not this one's
    loadWebAuthDomains(conversationId);
  }

  async function handleForgetWebAuth(domain: string) {
    if (!conversationId || forgettingDomain) return;
    const agentLabel = agentName || conversationId;
    // The wording is the point: this deletes our copy of the cookies. Signing
    // out of the account happens on the site, in the visible window.
    if (!confirm(
      `Forget ${agentLabel}'s stored ${domain} cookies?\n\n` +
      `This deletes D-PC's copy, so the agent can no longer send them. ` +
      `It does NOT sign you out of ${domain} — do that on the site itself.`
    )) return;
    forgettingDomain = domain;
    webAuthMessage = '';
    try {
      const result = await sendCommand('web_auth_forget_cookies', {
        agent_id: conversationId,
        domain,
      });
      if (result !== false && result.status === 'success') {
        await loadWebAuthDomains(conversationId);
        // The backend distinguishes a deletion from a no-op; repeat its own
        // sentence rather than announcing work that may not have happened.
        webAuthMessage = result.message;
      } else {
        webAuthMessage = `Error: ${result === false ? 'backend not connected' : result.message}`;
      }
    } catch (e) {
      webAuthMessage = `Error: ${e}`;
    }
    forgettingDomain = '';
  }

  async function handleRestoreWebAuth(domain: string) {
    if (!conversationId || restoringDomain || forgettingDomain) return;
    const agentLabel = agentName || conversationId;
    // Say what it does, not what it is for: it swaps the two sets, so the
    // person can press it again to come straight back.
    if (!confirm(
      `Put back the previous ${domain} cookies for ${agentLabel}?\n\n` +
      `This swaps the stored set with the one kept behind it. Press it again ` +
      `and you are back where you started. Only one earlier set is kept — ` +
      `there is nothing older than the two.`
    )) return;
    restoringDomain = domain;
    webAuthMessage = '';
    try {
      const result = await sendCommand('web_auth_restore_previous_cookies', {
        agent_id: conversationId,
        domain,
      });
      if (result !== false && result.status === 'success') {
        await loadWebAuthDomains(conversationId);
        // The backend distinguishes a swap from "nothing was kept"; repeat
        // its own sentence rather than announcing work that may not have
        // happened.
        webAuthMessage = result.message;
      } else {
        webAuthMessage = `Error: ${result === false ? 'backend not connected' : result.message}`;
      }
    } catch (e) {
      webAuthMessage = `Error: ${e}`;
    }
    restoringDomain = '';
  }

  function webAuthWhen(iso: string | null | undefined): string {
    if (!iso) return 'unknown';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? iso : d.toLocaleString();
  }

  // Permissions summary (loaded on demand for transparency)
  let permissionsSummary: any = null;
  let permissionsLoading = false;
  let permissionsExpanded = false;
  // The agent the held summary was loaded for ('' = the node default), and the one
  // a request is in flight for; a reply for another agent than the selected is dropped.
  let permissionsLoadedFor: string | null = null;
  let permissionsRequestedFor: string | null = null;

  async function loadPermissionsSummary() {
    const requestedFor = summaryAgentKey(conversationId);
    if (permissionsLoading && permissionsRequestedFor === requestedFor) return;
    permissionsLoading = true;
    permissionsRequestedFor = requestedFor;
    permissionsSummary = null;
    try {
      const result = await sendCommand('get_agent_permissions', { agent_id: requestedFor });
      if (replyIsForSelectedAgent(requestedFor, conversationId)) {
        if (result.status === 'ok') {
          permissionsSummary = result;
          permissionsLoadedFor = requestedFor;
        }
      }
    } catch (e) {
      console.error('Failed to load permissions summary:', e);
    }
    if (permissionsRequestedFor === requestedFor) {
      permissionsLoading = false;
    }
  }

  function togglePermissions() {
    permissionsExpanded = !permissionsExpanded;
  }

  // Load when the block opens, and again when another agent is selected while it is open.
  $: if (permissionsExpanded && summaryIsStale(permissionsLoadedFor, conversationId)) {
    loadPermissionsSummary();
  }

  // Derived: near-limit warning threshold.
  // ARCH-19: max_sessions === 0 means unlimited — no limit to approach.
  $: archiveNearLimit = archiveInfo && archiveInfo.max_sessions > 0
    ? archiveInfo.count >= Math.floor(archiveInfo.max_sessions * 0.8)
    : false;
  $: archivePercent = archiveInfo && archiveInfo.max_sessions > 0
    ? Math.round((archiveInfo.count / archiveInfo.max_sessions) * 100)
    : 0;
  $: archiveUnlimited = archiveInfo ? archiveInfo.max_sessions === 0 : false;

  // Per-tool settings (`group_allowed`, `tier1_whitelist`) live in
  // `tool_settings.<tool>.<setting>`, beside `tools` rather than inside it —
  // `tools` is a map of tool name -> allowed and nothing else. The backend
  // migrates the old compound keys (`tools.run_shell_group_allowed`) on load;
  // reading falls back to them so an un-migrated file still displays right.
  function toolSetting(settings: any, tool: string, key: string, fallback: any): any {
    const moved = settings?.tool_settings?.[tool]?.[key];
    if (moved !== undefined) return moved;
    const legacy = settings?.tools?.[`${tool}_${key}`];
    return legacy !== undefined ? legacy : fallback;
  }

  function setToolSetting(settings: any, tool: string, key: string, value: any): void {
    if (!settings) return;
    if (!settings.tool_settings) settings.tool_settings = {};
    if (!settings.tool_settings[tool]) settings.tool_settings[tool] = {};
    settings.tool_settings[tool][key] = value;
    // Drop the pre-migration copy so the two cannot disagree after a save.
    if (settings.tools) delete settings.tools[`${tool}_${key}`];
    editSettings = editSettings;  // trigger Svelte reactivity after nested mutation
  }

  // run_shell is the only tool with settings today; these keep the call sites short.
  const shellSetting = (settings: any, key: string, fallback: any) =>
    toolSetting(settings, 'run_shell', key, fallback);
  const setShellSetting = (settings: any, key: string, value: any) =>
    setToolSetting(settings, 'run_shell', key, value);

  onMount(() => {
    (async () => {
      try {
        const result = sendCommand('list_all_tools', {});
        if (result === false) return;
        const resp = await (result as Promise<any>);
        if (resp?.status === 'success' && Array.isArray(resp.tools)) {
          allRegisteredTools = resp.tools;
          toolLoadFailures = Array.isArray(resp.load_failures) ? resp.load_failures : [];
        }
      } catch (e) {
        console.warn('[AgentPermissionsPanel] list_all_tools failed:', e);
      }
    })();
  });

</script>

{#if displaySettings}
  <div class="compute-settings">
    <!-- Master Enable Toggle -->
    <div class="setting-item">
      <label>
        {#if editMode && editSettings}
          <input
            type="checkbox"
            id="agent-enabled"
            bind:checked={editSettings.enabled}
          />
        {:else}
          <input
            type="checkbox"
            id="agent-enabled-display"
            checked={displaySettings.enabled}
            disabled
          />
        {/if}
        <strong>Enable DPC Agent</strong>
      </label>
      <p class="help-text-small">Master toggle for the embedded autonomous AI agent</p>
    </div>

    {#if displaySettings.enabled}
      <!-- Permissions Summary (transparency) -->
      <div class="subsection">
        <button
          class="section-toggle"
          on:click={togglePermissions}
        >
          {permissionsExpanded ? '▼' : '▶'} Access & Paths
        </button>
        {#if permissionsExpanded}
          {#if permissionsLoading}
            <p class="help-text-small">Loading...</p>
          {:else if permissionsSummary}
            <div class="permissions-summary">
              {#if permissionsSummary.reason === 'dpc_agent_disabled'}
                <p class="perm-deny">The node's "Enable DPC Agent" is off: no agent gets a tool or a path until it is on.</p>
              {/if}
              <div class="perm-group">
                {#if permissionsSummary.sandbox_paths?.agent_root}
                  <strong>Agent Root:</strong>
                  <code class="perm-path">{permissionsSummary.sandbox_paths.agent_root}</code>
                {:else}
                  <strong>Node default profile</strong>
                  <span class="help-text-small">no agent folder; the settings every agent without its own inherits</span>
                {/if}
              </div>

              {#if permissionsSummary.sandbox_paths?.read_only?.length > 0}
                <div class="perm-group">
                  <strong>Extended Read-Only Paths:</strong>
                  {#each permissionsSummary.sandbox_paths.read_only as path}
                    <code class="perm-path">{path}</code>
                  {/each}
                </div>
              {/if}

              {#if permissionsSummary.sandbox_paths?.read_write?.length > 0}
                <div class="perm-group">
                  <strong>Extended Read-Write Paths:</strong>
                  {#each permissionsSummary.sandbox_paths.read_write as path}
                    <code class="perm-path">{path}</code>
                  {/each}
                </div>
              {/if}

              <div class="perm-group">
                <strong>Tools:</strong>
                <span>{permissionsSummary.tools?.core_enabled?.length || 0} core</span>
                {#if permissionsSummary.tools?.restricted_enabled?.length > 0}
                  <span class="perm-warn"> + {permissionsSummary.tools.restricted_enabled.length} restricted ({permissionsSummary.tools.restricted_enabled.join(', ')})</span>
                {/if}
              </div>

              <div class="perm-group">
                <strong>Archive Access:</strong>
                <span class={permissionsSummary.archive_access ? 'perm-ok' : 'perm-deny'}>
                  {permissionsSummary.archive_access ? 'Enabled' : 'Disabled'}
                </span>
              </div>
            </div>
          {:else}
            <p class="help-text-small">Unable to load permissions</p>
          {/if}
        {/if}
      </div>

      <!-- Context Access Section -->
      <div class="subsection">
        <h4>Context Access</h4>
        <p class="help-text-small">Control which DPC context the agent can read</p>

        <div class="setting-item">
          <label>
            {#if editMode && editSettings}
              <input
                type="checkbox"
                id="agent-personal"
                bind:checked={editSettings.personal_context_access}
              />
            {:else}
              <input
                type="checkbox"
                checked={displaySettings.personal_context_access}
                disabled
              />
            {/if}
            <span>Personal Context Access</span>
          </label>
        </div>

        <div class="setting-item">
          <label>
            {#if editMode && editSettings}
              <input
                type="checkbox"
                id="agent-device"
                bind:checked={editSettings.device_context_access}
              />
            {:else}
              <input
                type="checkbox"
                checked={displaySettings.device_context_access}
                disabled
              />
            {/if}
            <span>Device Context Access</span>
          </label>
        </div>

        <div class="setting-item">
          <label>
            {#if editMode && editSettings}
              <input type="checkbox" bind:checked={editSettings.human_knowledge_access} />
            {:else}
              <input type="checkbox" checked={displaySettings.human_knowledge_access} disabled />
            {/if}
            <span>Human Knowledge Access</span>
          </label>
        </div>
      </div>

      {#if !isGlobal}
        <!-- Memory Settings Section (ADR-010) -->
        <div class="subsection">
          <h4>Memory Settings</h4>
          <p class="help-text-small">Configure agent memory system (hybrid search, Active Recall)</p>

          <div class="setting-item">
            <label>
              {#if editMode && editSettings?.memory}
                <input
                  type="checkbox"
                  id="agent-memory-enabled"
                  bind:checked={editSettings.memory.enabled}
                />
              {:else}
                <input
                  type="checkbox"
                  id="agent-memory-enabled-display"
                  checked={displaySettings.memory?.enabled || false}
                  disabled
                />
              {/if}
              <span>Enable Memory System</span>
            </label>
            <p class="help-text-small">Enables memory search (the memory_search tool) and Active Recall hints</p>
            {#if voiceMemoryNote($nodeStatus)}
              <p class="help-text-small">{voiceMemoryNote($nodeStatus)}</p>
            {/if}
          </div>

          <div class="setting-item" style="margin-left: 1.5rem;">
            <label>
              {#if editMode && editSettings?.memory}
                <!-- Active Recall works only while the memory system is on -->
                <input
                  type="checkbox"
                  id="agent-memory-active-recall"
                  bind:checked={editSettings.memory.active_recall}
                  disabled={!editSettings.memory.enabled}
                />
              {:else}
                <input
                  type="checkbox"
                  id="agent-memory-active-recall-display"
                  checked={displaySettings.memory?.active_recall || false}
                  disabled
                />
              {/if}
              <span>Active Recall</span>
            </label>
            <p class="help-text-small">Inject relevant memory hints into agent context automatically</p>
          </div>

          <!-- ADR-053 step 7, ADR-048 Amendment 2: the node's own node group unless this agent names another. -->
          <div class="setting-item">
            <label for="agent-own-node-group">
              <span>Own node group</span>
            </label>
            {#if editMode && editSettings?.memory}
              <select
                id="agent-own-node-group"
                value={editSettings.memory.own_node_group || ''}
                on:change={(e) => chooseOwnNodeGroup(e.currentTarget.value)}
              >
                <option value="">{ownNodeGroupDefaultLabel(ownNodeGroupOf(globalMemory))}</option>
                {#each ownNodeGroupOptions(nodeGroups) as groupName}
                  <option value={groupName}>{groupName}</option>
                {/each}
              </select>
            {:else}
              <span class="help-text-small">{ownNodeGroupLabel(displaySettings?.memory === globalMemory ? null : displaySettings?.memory, globalMemory)}</span>
            {/if}
            <p class="help-text-small">
              Requests from the nodes in this group count as yours: their tool calls run without an approval card.
              Anyone else's request asks you first. A group with only these nodes also counts as private for memory.
              The group grants no file rights by itself. Groups are listed under Firewall Rules, Node Groups.
              The default is the group marked there as your own nodes; another group here applies to this agent only,
              and an empty group makes this agent treat even your other nodes as foreign.
            </p>
          </div>
        </div>
      {/if}

      {#if !isGlobal}
        <!-- Skills Settings Section (per-agent) -->
        <div class="subsection">
          <h4>Skills Settings</h4>
          <p class="help-text-small">Configure Memento-Skills self-modification behavior (write phase)</p>

          {#each [
            { key: 'self_modify', label: 'Self-Modify Skills', desc: 'Allow agent to append improvements to its skill files after tasks' },
            { key: 'create_new', label: 'Create New Skills', desc: 'Allow agent to create new skill strategies it discovers' },
            { key: 'rewrite_existing', label: 'Rewrite Existing Skills', desc: 'Allow full skill rewrites (not just appends) — higher risk', isDanger: true },
            { key: 'accept_peer_skills', label: 'Accept Peer Skills', desc: 'Allow receiving skill files shared from connected peers', isDanger: true },
            { key: 'auto_announce_to_dht', label: 'Auto-Announce to DHT', desc: 'Automatically announce shareable skills to the DHT network (requires accept_peer_skills)', isDanger: true },
          ] as skillPerm}
            <div class="setting-item">
              <label>
                {#if editMode && editSettings}
                  <input
                    type="checkbox"
                    id="agent-skills-{skillPerm.key}"
                    bind:checked={editSettings.skills[skillPerm.key]}
                  />
                {:else}
                  <input
                    type="checkbox"
                    checked={displaySettings.skills?.[skillPerm.key] || false}
                    disabled
                  />
                {/if}
                <span style={skillPerm.isDanger ? 'color: var(--danger);' : ''}>{skillPerm.label}</span>
              </label>
              <p class="help-text-small">{skillPerm.desc}</p>
            </div>
          {/each}

          {#if !editMode}
            <div class="info-box" style="margin-top: 0.75rem; padding: 0.5rem;">
              <strong>Skills</strong> are markdown strategy files the agent learns to use better over time.
              Self-modify allows appending "Lessons Learned" sections after tasks with ≥5 LLM rounds.
              Peer skills require explicit opt-in and are sandboxed to the agent's storage.
            </div>
          {/if}
        </div>
      {/if}

      {#if !isGlobal}
        <!-- Session History Section (per-agent) -->
        <div class="subsection">
          <h4>Session History</h4>
          <p class="help-text-small">Control whether sessions are preserved when a conversation is reset.</p>

          <div class="setting-item">
            <label>
              {#if editMode && editSettings}
                <input
                  type="checkbox"
                  id="agent-history-preserve"
                  bind:checked={editSettings.history.preserve_on_reset}
                />
              {:else}
                <input
                  type="checkbox"
                  checked={displaySettings.history?.preserve_on_reset ?? true}
                  disabled
                />
              {/if}
              <span>Preserve session history on reset</span>
            </label>
            <p class="help-text-small">Archive the conversation before clearing it so you can review old sessions.</p>
          </div>

          <div class="setting-item">
            <label>
              {#if editMode && editSettings}
                <input
                  type="checkbox"
                  id="agent-history-include-groups"
                  bind:checked={editSettings.history.archive_include_groups}
                />
              {:else}
                <input
                  type="checkbox"
                  checked={displaySettings.history?.archive_include_groups ?? false}
                  disabled
                />
              {/if}
              <span>Include group sessions</span>
            </label>
            <p class="help-text-small">On your own turns the archive tools also read the sessions of group chats this agent is in. In a group with another person's node the agent reads only that group's sessions every current member was in.</p>
          </div>

          <div class="setting-item">
            <label>
              {#if editMode && editSettings}
                <input
                  type="checkbox"
                  id="agent-memory-include-group-knowledge"
                  checked={includeGroupKnowledge(editSettings.memory, globalMemory)}
                  on:change={(e) => setIncludeGroupKnowledge(e.currentTarget.checked)}
                />
              {:else}
                <input
                  type="checkbox"
                  checked={includeGroupKnowledge(displaySettings.memory, globalMemory)}
                  disabled
                />
              {/if}
              <span>Include group knowledge</span>
            </label>
            <p class="help-text-small">On your own turns the agent also reads the knowledge commits approved in the group chats it is in. A turn in a group reads that group's knowledge whatever this box says, and never another group's.</p>
          </div>

          {#if (editMode ? editSettings?.history?.preserve_on_reset : (displaySettings.history?.preserve_on_reset ?? true))}
            <div class="setting-item" style="margin-top: 0.75rem;">
              <span><strong>Max archived sessions:</strong></span>
              {#if editMode && editSettings?.history}
                <input
                  type="number"
                  id="agent-history-max"
                  min="0"
                  bind:value={editSettings.history.max_archived_sessions}
                  style="width: 70px; padding: 0.25rem 0.5rem; border: 1px solid #ccc; border-radius: 4px;"
                />
              {:else}
                <span class="value">
                  {#if (displaySettings.history?.max_archived_sessions ?? 0) === 0}
                    Unlimited
                  {:else}
                    {displaySettings.history?.max_archived_sessions}
                  {/if}
                </span>
              {/if}
              <span class="help-text-small" style="margin-left: 0.5rem;">0 = unlimited (keep all archives); any positive value caps retention</span>
            </div>

            {#if archiveInfo && !editMode}
              <!-- Archive status display -->
              <div class="archive-status" style="margin-top: 1rem;">
                <div class="archive-count-row">
                  <span>Archived sessions:</span>
                  <strong style="color: {archiveNearLimit ? 'var(--warning, #f59e0b)' : 'var(--text-primary)'}">
                    {#if archiveUnlimited}
                      {archiveInfo.count} &nbsp;(unlimited retention)
                    {:else}
                      {archiveInfo.count}/{archiveInfo.max_sessions}
                      {#if archiveNearLimit} &nbsp;⚠ approaching limit{/if}
                    {/if}
                  </strong>
                </div>

                {#if !archiveUnlimited}
                  <!-- Progress bar (hidden when retention is unlimited) -->
                  <div class="archive-progress-track" title="{archivePercent}% of limit used">
                    <div
                      class="archive-progress-fill"
                      style="width: {Math.min(archivePercent, 100)}%; background: {archiveNearLimit ? 'var(--warning, #f59e0b)' : 'var(--primary, #2196F3)'};"
                    ></div>
                  </div>
                {/if}

                {#if clearArchiveMessage}
                  <p class="help-text-small" style="margin-top: 0.25rem; color: var(--text-secondary);">{clearArchiveMessage}</p>
                {/if}

                <!-- Action buttons -->
                <div class="archive-actions">
                  <button
                    type="button"
                    class="btn-archive-action"
                    on:click={handleViewArchive}
                    title="Open archive folder in file manager"
                  >View archive</button>
                  <button
                    type="button"
                    class="btn-archive-action btn-archive-danger"
                    on:click={handleClearArchives}
                    disabled={clearingArchives || archiveInfo.count === 0}
                    title="Delete all archived sessions"
                  >{clearingArchives ? 'Clearing…' : 'Clear all archives'}</button>
                </div>
              </div>
            {:else if !editMode}
              <p class="help-text-small" style="font-style: italic; margin-top: 0.5rem;">No archive data — select an individual agent to view stats.</p>
            {/if}
          {/if}
        </div>
      {/if}

      {#if !isGlobal && conversationId && !editMode}
        <!-- Stored web cookies (per-agent credential vault, ADR-028).
             Actions only, like the archive controls: forgetting hits the vault
             at once and has nothing to do with the unsaved firewall edit. -->
        <div class="subsection">
          <h4>Stored Web Cookies</h4>
          <p class="help-text-small">
            Sites this agent holds cookies for, saved from a visible browser window.
            <strong>Forget</strong> deletes D-PC's copy so the agent can no longer send them —
            it does not sign you out of the account. To do that, sign out on the site itself
            in the visible window.
            <strong>Restore previous</strong> swaps the stored cookies with the one set kept
            behind them, so pressing it twice returns you where you started. Only that one
            earlier set is kept — there is nothing older than the two.
          </p>

          {#if webAuthLoading}
            <p class="help-text-small">Reading the vault…</p>
          {:else if webAuthError}
            <p class="help-text-small" style="color: var(--danger);">{webAuthError}</p>
          {:else if webAuthDomains.length === 0}
            <p class="help-text-small" style="font-style: italic;">
              No stored cookies. Ask the agent to open the site with
              <code>keep_open=true</code>: a window appears on screen, you sign in there by
              hand, and what you sign into is stored as you do it.
            </p>
          {:else}
            <div class="web-auth-list">
              {#each webAuthDomains as row (row.domain)}
                <div class="web-auth-row">
                  <div class="web-auth-facts">
                    <span class="web-auth-domain">{row.domain}</span>
                    <p class="help-text-small" style="margin: 0;">
                      {row.has_cookies ? 'Cookies stored' : 'No cookies stored'}
                      · saved {webAuthWhen(row.authenticated_at)}
                      · last read {webAuthWhen(row.last_used_at)}
                    </p>
                  </div>
                  <div class="web-auth-actions">
                    <button
                      type="button"
                      class="btn-archive-action"
                      on:click={() => handleRestoreWebAuth(row.domain)}
                      disabled={restoringDomain !== '' || forgettingDomain !== '' || row.has_previous === false}
                      title={row.has_previous === false
                        ? `No earlier set of ${row.domain} cookies is kept — there is nothing to put back.`
                        : `Swap the stored ${row.domain} cookies with the one set kept behind them. Press it twice and you are back where you started.`}
                    >{restoringDomain === row.domain ? 'Restoring…' : 'Restore previous'}</button>
                    <button
                      type="button"
                      class="btn-archive-action btn-archive-danger"
                      on:click={() => handleForgetWebAuth(row.domain)}
                      disabled={forgettingDomain !== '' || restoringDomain !== ''}
                      title="Delete D-PC's copy of the {row.domain} cookies. You stay signed in on {row.domain} itself."
                    >{forgettingDomain === row.domain ? 'Forgetting…' : 'Forget'}</button>
                  </div>
                </div>
              {/each}
            </div>
          {/if}

          {#if webAuthMessage}
            <p class="help-text-small" style="margin-top: 0.5rem; color: var(--text-secondary);">{webAuthMessage}</p>
          {/if}
        </div>
      {/if}

      <!-- Tool Permissions Section -->
      <div class="subsection">
        <h4>Tool Permissions</h4>
        <p class="help-text-small">Control which tools the agent can use (enable/disable individually)</p>

        {#if toolLoadFailures.length > 0}
          <div class="tool-load-failure">
            <strong>⚠️ {toolLoadFailures.length} tool module(s) failed to load</strong>
            <p class="help-text-small">
              Their tools are missing from this list and unavailable to every agent.
              Restart the backend after fixing the import; check the log for the traceback.
            </p>
            <ul>
              {#each toolLoadFailures as failure}
                <li><code>{failure.module}</code> — {failure.error}</li>
              {/each}
            </ul>
          </div>
        {/if}

        {#each toolCategories as category}
          <h5 style="margin-top: 1rem; margin-bottom: 0.5rem; color: {category.isDanger ? 'var(--danger)' : 'var(--text-secondary)'};">
            {category.name}
            {#if categoryOwnerOnly(category, allRegisteredTools)}
              <span class="owner-only-badge" title={OWNER_ONLY_HINT}>{OWNER_ONLY_BADGE}</span>
            {/if}
          </h5>
          <div class="notification-events">
            {#each category.tools as tool}
              <div class="notification-event-item">
                {#if editMode && editSettings?.tools}
                  <label for="agent-tool-{tool.key}">
                    <input
                      type="checkbox"
                      id="agent-tool-{tool.key}"
                      bind:checked={editSettings.tools[tool.key]}
                    />
                    <div>
                      <span class="event-name" style={'isDanger' in tool && tool.isDanger ? 'color: var(--danger);' : ''}>{tool.label}</span>
                      <p class="help-text-small" style="margin: 0;">{tool.desc}</p>
                    </div>
                  </label>
                  {#if tool.key === 'run_shell' && editSettings.tools[tool.key]}
                    <p class="help-text-small" style="margin: 4px 0 6px 28px; color: var(--warning, #e6a700);">&#9888; Shell access allows agents to bypass firewall restrictions — including file access, network access, process control, and more. All commands outside auto-approved patterns require your approval.</p>
                    <label for="agent-tool-run_shell_group_allowed" class="sub-checkbox">
                      <input
                        type="checkbox"
                        id="agent-tool-run_shell_group_allowed"
                        checked={shellSetting(editSettings, 'group_allowed', false)}
                        on:change={(e) => setShellSetting(editSettings, 'group_allowed', (e.currentTarget as HTMLInputElement).checked)}
                      />
                      <div>
                        <span class="event-name">Allow in group chats</span>
                        <p class="help-text-small" style="margin: 0;">By default run_shell is restricted to 1:1 chats only</p>
                      </div>
                    </label>
                    <!-- ADR-030 v2: Tier 1 whitelist management -->
                    <div class="whitelist-section">
                      <span class="event-name" style="font-size: 0.85em;">Command Whitelist (auto-approved)</span>
                      <div class="whitelist-entries">
                        {#each shellSetting(editSettings, 'tier1_whitelist', []) as entry, i}
                          <div class="whitelist-entry">
                            <code>{entry}</code>
                            <button class="btn-remove-wl" on:click={() => {
                              const wl: string[] = shellSetting(editSettings, 'tier1_whitelist', []);
                              setShellSetting(editSettings, 'tier1_whitelist', wl.filter((_entry: string, idx: number) => idx !== i));
                            }}>×</button>
                          </div>
                        {/each}
                      </div>
                      <div class="whitelist-add">
                        <input
                          type="text"
                          placeholder="e.g. pip install"
                          class="wl-input"
                          on:keydown={(e) => {
                            const target = e.target as HTMLInputElement;
                            if (e.key === 'Enter' && target.value.trim()) {
                              const val = target.value.trim();
                              const tier2warn = ['rm', 'rmdir', 'del', 'format', 'mkfs', 'shutdown', 'reboot', 'docker', 'wsl'];
                              if (tier2warn.some(t => val.toLowerCase().startsWith(t))) {
                                alert(`Warning: "${val}" matches a Tier 2 (blocked) command. Adding to whitelist will NOT override Tier 2 blocks.`);
                              }
                              const wl: string[] = shellSetting(editSettings, 'tier1_whitelist', []);
                              if (!wl.includes(val)) {
                                setShellSetting(editSettings, 'tier1_whitelist', [...wl, val]);
                              }
                              target.value = '';
                            }
                          }}
                        />
                      </div>
                    </div>
                  {/if}
                {:else}
                  <label for="agent-tool-{tool.key}">
                    <input
                      type="checkbox"
                      id="agent-tool-{tool.key}"
                      checked={displaySettings.tools?.[tool.key]}
                      disabled
                    />
                    <div>
                      <span class="event-name" style={'isDanger' in tool && tool.isDanger ? 'color: var(--danger);' : ''}>{tool.label}</span>
                      <p class="help-text-small" style="margin: 0;">{tool.desc}</p>
                    </div>
                  </label>
                  {#if tool.key === 'run_shell' && displaySettings.tools?.[tool.key]}
                    <p class="help-text-small" style="margin: 4px 0 6px 28px; color: var(--warning, #e6a700);">&#9888; Shell access allows agents to bypass firewall restrictions — including file access, network access, process control, and more. All commands outside auto-approved patterns require your approval.</p>
                    <label for="agent-tool-run_shell_group_allowed-ro" class="sub-checkbox">
                      <input
                        type="checkbox"
                        id="agent-tool-run_shell_group_allowed-ro"
                        checked={shellSetting(displaySettings, 'group_allowed', false)}
                        disabled
                      />
                      <div>
                        <span class="event-name">Allow in group chats</span>
                        <p class="help-text-small" style="margin: 0;">By default run_shell is restricted to 1:1 chats only</p>
                      </div>
                    </label>
                    {#if shellSetting(displaySettings, 'tier1_whitelist', []).length > 0}
                      <div class="whitelist-section" style="opacity: 0.7;">
                        <span class="event-name" style="font-size: 0.85em;">Whitelisted commands:</span>
                        <div class="whitelist-entries">
                          {#each shellSetting(displaySettings, 'tier1_whitelist', []) as entry}
                            <div class="whitelist-entry"><code>{entry}</code></div>
                          {/each}
                        </div>
                      </div>
                    {/if}
                  {/if}
                {/if}
              </div>
            {/each}
          </div>
        {/each}

        <!--
          Unmanaged tools — anything in the ToolRegistry not covered by
          the hardcoded categories above. New ToolEntry registrations
          land here automatically after backend restart so they're never
          invisible. Toggling them writes to privacy_rules.json via the
          same editSettings.tools path; on next save they're "managed".
          Backlog: AGENT-TOOL-FIREWALL-DEFAULT-DRIFT.
        -->
        {#if unmanagedTools.length > 0}
          <h5 style="margin-top: 1rem; margin-bottom: 0.5rem; color: var(--text-secondary);">
            Other Registered Tools
            <span class="help-text-small" style="font-weight: normal;">
              ({unmanagedTools.length} discovered from backend registry, not in categories above)
            </span>
          </h5>
          <div class="notification-events">
            {#each unmanagedTools as tool}
              <div class="notification-event-item">
                {#if editMode && editSettings?.tools}
                  <label for="agent-tool-{tool.name}">
                    <input
                      type="checkbox"
                      id="agent-tool-{tool.name}"
                      bind:checked={editSettings.tools[tool.name]}
                    />
                    <div>
                      <span class="event-name" style={tool.is_restricted ? 'color: var(--danger);' : ''}>
                        {tool.name}
                        {#if tool.default_enabled}
                          <span class="help-text-small" style="font-weight: normal; margin-left: 0.5rem;">(recommended: on)</span>
                        {/if}
                        {#if !(tool.name in (editSettings?.tools ?? {}))}
                          <span class="help-text-small" style="font-weight: normal; margin-left: 0.5rem; color: var(--text-secondary);" title="Not in privacy_rules.json yet — toggle to persist">⚠ unmanaged</span>
                        {/if}
                      </span>
                      <p class="help-text-small" style="margin: 0;">{tool.description || 'No description'}</p>
                    </div>
                  </label>
                {:else}
                  <label for="agent-tool-{tool.name}">
                    <input
                      type="checkbox"
                      id="agent-tool-{tool.name}"
                      checked={displaySettings?.tools?.[tool.name] ?? false}
                      disabled
                    />
                    <div>
                      <span class="event-name" style={tool.is_restricted ? 'color: var(--danger);' : ''}>
                        {tool.name}
                        {#if tool.default_enabled}
                          <span class="help-text-small" style="font-weight: normal; margin-left: 0.5rem;">(recommended: on)</span>
                        {/if}
                        {#if !(tool.name in (displaySettings?.tools ?? {}))}
                          <span class="help-text-small" style="font-weight: normal; margin-left: 0.5rem; color: var(--text-secondary);" title="Not in privacy_rules.json yet — toggle to persist">⚠ unmanaged</span>
                        {/if}
                      </span>
                      <p class="help-text-small" style="margin: 0;">{tool.description || 'No description'}</p>
                    </div>
                  </label>
                {/if}
              </div>
            {/each}
          </div>
        {/if}

          <!-- Shown for the global view too. The value lives in `dpc_agent`, and every agent
               without a profile of its own inherits it — hiding the section here made those
               paths inheritable but neither visible nor removable except through some
               individual agent. -->
          <h5 style="margin-top: 1rem; margin-bottom: 0.5rem; color: var(--text-secondary);">Configure Extended Paths</h5>
          <p class="help-text-small" style="margin-bottom: 0.5rem;">
            {isGlobal
              ? 'Directories every agent without its own profile inherits'
              : 'Add directories outside the default sandbox that the agent can access'}
          </p>

          <!-- Extended path access gates (S31) -->
          <div class="extended-access-gates" style="display: flex; gap: 1.5rem; margin-bottom: 0.75rem;">
            <label style="display: flex; align-items: center; gap: 0.4rem; cursor: pointer;">
              {#if editMode && editSettings}
                <input type="checkbox" bind:checked={editSettings.sandbox_extensions.extended_read_enabled} />
              {:else}
                <input type="checkbox" checked={displaySettings?.sandbox_extensions?.extended_read_enabled ?? true} disabled />
              {/if}
              <span>Enable extended path reading</span>
            </label>
            <label style="display: flex; align-items: center; gap: 0.4rem; cursor: pointer;">
              {#if editMode && editSettings}
                <input type="checkbox" bind:checked={editSettings.sandbox_extensions.extended_write_enabled} />
              {:else}
                <input type="checkbox" checked={displaySettings?.sandbox_extensions?.extended_write_enabled ?? false} disabled />
              {/if}
              <span>Enable extended path writing</span>
            </label>
          </div>

          {#if editMode && editSettings}
            <div class="sandbox-paths-config">
              <!-- Read-Only Paths -->
              <div class="path-group-card">
                <div class="path-group-header">
                  <span class="path-label">📖 Read-Only Paths</span>
                </div>
                <p class="help-text-small">Agent can read but not modify files in these directories</p>

                <div class="path-list-edit">
                  {#each getSandboxExtensions(editSettings, 'read_only') as path, i}
                    <div class="path-entry">
                      <input
                        type="text"
                        class="path-input"
                        bind:value={editSettings.sandbox_extensions.read_only[i]}
                        placeholder="Absolute path to a folder the agent may read"
                      />
                      <label class="index-toggle" title="Index this path for agent memory search">
                        <input
                          type="checkbox"
                          checked={(editSettings.sandbox_extensions.indexed_paths || []).includes(editSettings.sandbox_extensions.read_only[i])}
                          on:change={(e) => {
                            if (!editSettings.sandbox_extensions.indexed_paths) editSettings.sandbox_extensions.indexed_paths = [];
                            const p = editSettings.sandbox_extensions.read_only[i];
                            const checked = (e.target as HTMLInputElement).checked;
                            if (checked) {
                              if (!editSettings.sandbox_extensions.indexed_paths.includes(p)) editSettings.sandbox_extensions.indexed_paths = [...editSettings.sandbox_extensions.indexed_paths, p];
                            } else {
                              editSettings.sandbox_extensions.indexed_paths = editSettings.sandbox_extensions.indexed_paths.filter((x: string) => x !== p);
                            }
                          }}
                        />
                        <span class="index-label">Index</span>
                      </label>
                      <button
                        type="button"
                        class="btn-path-remove"
                        on:click={() => removePath('read_only', i)}
                        title="Remove path"
                      >×</button>
                    </div>
                  {:else}
                    <p class="empty-small">No paths configured</p>
                  {/each}
                </div>
                <div class="path-add-row">
                  <button type="button" class="btn-path-add" on:click={() => addPath('read_only')}>+ Add Path</button>
                  {#if canBrowse}
                    <button type="button" class="btn-path-add" on:click={() => pickFolder('read_only')}>Choose folder…</button>
                  {/if}
                </div>
                {#if pathNote.type === 'read_only'}<p class="help-text-small">{pathNote.text}</p>{/if}
              </div>

              <!-- Excluded Directories for Indexing -->
              {#if (editSettings.sandbox_extensions.indexed_paths || []).length > 0}
              <div class="path-group-card">
                <div class="path-group-header">
                  <span class="path-label">🚫 Excluded Directories</span>
                </div>
                <p class="help-text-small">Directories skipped during indexing (one per line). Defaults: node_modules, .git, __pycache__, etc.</p>
                <textarea
                  class="excluded-dirs-input"
                  placeholder="node_modules&#10;.git&#10;__pycache__&#10;dist&#10;build"
                  value={(editSettings.sandbox_extensions.excluded_dirs || []).join('\n')}
                  on:input={(e) => {
                    const val = (e.target as HTMLTextAreaElement).value;
                    editSettings.sandbox_extensions.excluded_dirs = val.trim() ? val.split('\n').map((s: string) => s.trim()).filter((s: string) => s) : undefined;
                  }}
                  rows="4"
                ></textarea>
                <p class="help-text-small" style="margin-top: 4px; opacity: 0.6;">Leave empty to use defaults. Custom list replaces defaults entirely.</p>
              </div>
              {/if}

              <!-- Read-Write Paths -->
              <div class="path-group-card">
                <div class="path-group-header">
                  <span class="path-label">✏️ Read-Write Paths</span>
                </div>
                <p class="help-text-small">Agent can read and modify files in these directories</p>

                <div class="path-list-edit">
                  {#each getSandboxExtensions(editSettings, 'read_write') as path, i}
                    <div class="path-entry">
                      <input
                        type="text"
                        class="path-input"
                        bind:value={editSettings.sandbox_extensions.read_write[i]}
                        placeholder="Absolute path to a folder the agent may read and write"
                      />
                      <button
                        type="button"
                        class="btn-path-remove"
                        on:click={() => removePath('read_write', i)}
                        title="Remove path"
                      >×</button>
                    </div>
                  {:else}
                    <p class="empty-small">No paths configured</p>
                  {/each}
                </div>
                <div class="path-add-row">
                  <button type="button" class="btn-path-add" on:click={() => addPath('read_write')}>+ Add Path</button>
                  {#if canBrowse}
                    <button type="button" class="btn-path-add" on:click={() => pickFolder('read_write')}>Choose folder…</button>
                  {/if}
                </div>
                {#if pathNote.type === 'read_write'}<p class="help-text-small">{pathNote.text}</p>{/if}
              </div>
            </div>
          {:else if displaySettings?.sandbox_extensions}
            <div class="sandbox-paths-display">
              {#if (displaySettings.sandbox_extensions.read_only?.length ?? 0) > 0}
                <div class="path-section">
                  <span class="path-label">📖 Read-Only Paths</span>
                  <ul class="path-list">
                    {#each displaySettings.sandbox_extensions.read_only || [] as path}
                      <li>{path} {#if (displaySettings.sandbox_extensions.indexed_paths || []).includes(path)}<span class="indexed-badge">📇 Indexed</span>{/if}{#if pathExists[path] === false}<span class="unavailable-badge" title="Configured, but not reachable right now — an external or network drive looks like this too. Remove it here if it is gone for good.">⚠️ not available now</span>{/if}</li>
                    {/each}
                  </ul>
                </div>
              {/if}
              {#if (displaySettings.sandbox_extensions.excluded_dirs?.length ?? 0) > 0}
                <div class="path-section">
                  <span class="path-label">🚫 Excluded Directories</span>
                  <ul class="path-list">
                    {#each displaySettings.sandbox_extensions.excluded_dirs || [] as dir}
                      <li>{dir}</li>
                    {/each}
                  </ul>
                </div>
              {/if}
              {#if (displaySettings.sandbox_extensions.read_write?.length ?? 0) > 0}
                <div class="path-section">
                  <span class="path-label">✏️ Read-Write Paths</span>
                  <ul class="path-list">
                    {#each displaySettings.sandbox_extensions.read_write || [] as path}
                      <li>{path}{#if pathExists[path] === false}<span class="unavailable-badge" title="Configured, but not reachable right now — an external or network drive looks like this too. Remove it here if it is gone for good.">⚠️ not available now</span>{/if}</li>
                    {/each}
                  </ul>
                </div>
              {/if}
              {#if !displaySettings.sandbox_extensions.read_only?.length && !displaySettings.sandbox_extensions.read_write?.length}
                <p class="help-text-small" style="font-style: italic;">No extended paths configured</p>
              {/if}
            </div>
          {:else}
            <p class="help-text-small" style="font-style: italic;">No extended paths configured</p>
          {/if}
      </div>
    {/if}
  </div>
{:else}
  <p class="empty">Agent settings not found.</p>
{/if}

{#if !editMode}
  <div class="info-box" style="margin-top: 1.5rem">
    {#if isGlobal}
      <strong>Info:</strong> These are the <strong>global default settings</strong> for all DPC agents.
      Individual agents can override these settings with their own profiles.
      File operations are always sandboxed to ~/.dpc/agents/AGENT_ID/.
      Shell access and code editing are disabled by default for security.
    {:else if hasCustomProfile}
      <strong>Info:</strong> These are <strong>custom settings</strong> for agent <strong>{agentName || 'this agent'}</strong>.
      This agent overrides the global defaults with its own profile.
      Sandbox paths are configured individually for this agent.
      File operations are always sandboxed to ~/.dpc/agents/AGENT_ID/
    {:else}
      <strong>Info:</strong> Agent <strong>{agentName || 'this agent'}</strong> is <strong>inheriting global settings</strong>.
      Any edits will create a custom profile for this agent.
      File operations are always sandboxed to ~/.dpc/agents/AGENT_ID/
    {/if}
  </div>
{/if}

{#if !isGlobal && hasCustomProfile && onResetToGlobal && !editMode}
  <div class="reset-section" style="margin-top: 0.5rem; padding: 0.75rem; background: var(--bg-secondary); border-radius: 8px; border-left: 4px solid var(--warning)">
    <button
      type="button"
      class="btn-reset"
      on:click={onResetToGlobal}
      style="padding: 0.5rem 1rem; background: var(--warning); color: white; border: none; border-radius: 4px; cursor: pointer; font-weight: 500;"
    >
      Reset to Global Settings
    </button>
    <p class="help-text-small" style="margin-top: 0.5rem;">
      Remove custom profile and inherit from global defaults
    </p>
  </div>
{/if}

<style>
  .section-toggle {
    background: none;
    border: none;
    color: inherit;
    font-size: 1em;
    font-weight: bold;
    cursor: pointer;
    padding: 0;
    text-align: left;
  }
  .permissions-summary {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    padding: 0.5rem;
    background: var(--bg-secondary, #f5f5f5);
    border-radius: 4px;
    font-size: 0.85em;
  }
  .perm-group {
    display: flex;
    flex-wrap: wrap;
    gap: 0.3rem;
    align-items: center;
  }
  .perm-path {
    display: block;
    padding: 2px 6px;
    background: var(--bg-tertiary, #e8e8e8);
    border-radius: 3px;
    font-size: 0.85em;
    word-break: break-all;
  }
  .perm-ok { color: #4caf50; }
  .perm-deny { color: #f44336; }
  .perm-warn { color: #ff9800; }

  /* A category whose tools only run in the owner's turns (the registry's owner_only). */
  .owner-only-badge {
    margin-left: 0.5rem;
    padding: 1px 6px;
    border: 1px solid currentColor;
    border-radius: 4px;
    font-size: 0.75em;
    font-weight: normal;
    opacity: 0.85;
    cursor: help;
  }

  .compute-settings {
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }

  .subsection {
    margin-top: 1rem;
    padding-left: 1rem;
    border-left: 3px solid var(--border-color);
  }

  .subsection h4 {
    margin-bottom: 0.5rem;
  }

  .setting-item {
    margin-bottom: 0.75rem;
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .setting-item label {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    cursor: pointer;
  }

  .help-text-small {
    font-size: 0.85rem;
    color: var(--text-secondary);
    margin: 0;
  }

  .notification-events {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .notification-event-item {
    padding: 0.5rem;
    background: var(--bg-primary);
    border-radius: 4px;
    border: 1px solid var(--border-color);
  }

  .notification-event-item label {
    display: flex;
    align-items: flex-start;
    gap: 0.75rem;
    cursor: pointer;
  }

  .notification-event-item label.sub-checkbox {
    margin-left: 2rem;
    margin-top: 0.4rem;
    opacity: 0.85;
  }

  .event-name {
    font-weight: 500;
  }

  .info-box {
    background: var(--bg-tertiary);
    padding: 1rem;
    border-radius: 8px;
    border-left: 4px solid var(--primary);
    font-size: 0.9rem;
  }

  .empty {
    color: var(--text-secondary);
    font-style: italic;
    text-align: center;
    padding: 2rem;
  }

  .value {
    font-weight: 500;
    padding: 0.25rem 0.5rem;
    background: var(--bg-tertiary);
    border-radius: 4px;
  }

  /* Sandbox path styles — mirrors FirewallEditor Node Groups pattern */
  .sandbox-paths-config {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
    margin-top: 0.5rem;
  }

  .path-group-card {
    border: 1px solid var(--border-color);
    border-radius: 8px;
    padding: 0.75rem 1rem;
    background: var(--bg-primary);
  }

  .path-group-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.25rem;
  }

  .path-add-row {
    display: flex;
    gap: 0.5rem;
    margin-top: 0.5rem;
  }

  .path-label {
    font-weight: 600;
  }

  .path-list-edit {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    margin-top: 0.5rem;
  }

  .path-entry {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 0.4rem;
    padding: 0.4rem 0.5rem;
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    border-radius: 4px;
  }

  .path-input {
    flex: 1;
    background: transparent;
    border: none;
    outline: none;
    font-family: monospace;
    font-size: 0.85rem;
    color: var(--text-primary);
    min-width: 0;
  }

  .excluded-dirs-input {
    width: 100%;
    background: var(--bg-secondary, #fff);
    border: 1px solid var(--border-color, #ccc);
    border-radius: 4px;
    padding: 0.4rem;
    font-family: monospace;
    font-size: 0.82rem;
    color: var(--text-primary);
    resize: vertical;
  }

  .btn-path-add {
    padding: 0.2rem 0.6rem;
    font-size: 0.82rem;
    background: var(--primary, #2196F3);
    color: white;
    border: none;
    border-radius: 4px;
    cursor: pointer;
    white-space: nowrap;
  }

  .btn-path-add:hover {
    opacity: 0.85;
  }

  .btn-path-remove {
    background: none;
    border: none;
    cursor: pointer;
    font-size: 1.3rem;
    line-height: 1;
    color: var(--text-secondary, #999);
    padding: 0 0.2rem;
    flex-shrink: 0;
  }

  .btn-path-remove:hover {
    color: var(--danger, #f44336);
  }

  .empty-small {
    font-size: 0.82rem;
    color: var(--text-secondary);
    font-style: italic;
    margin: 0.25rem 0 0 0;
  }

  .sandbox-paths-display {
    background: var(--bg-primary);
    padding: 0.75rem;
    border-radius: 8px;
    border: 1px solid var(--border-color);
    margin-top: 0.5rem;
  }

  .path-list {
    list-style: none;
    margin: 0.25rem 0 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
  }

  .path-list li {
    font-family: monospace;
    font-size: 0.8rem;
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    border-radius: 3px;
    padding: 0.2rem 0.5rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Configured but not reachable right now. Deliberately not styled as an error:
     an external drive that is currently unplugged looks exactly like this, and the
     path is still a valid setting. */
  .tool-load-failure {
    margin: 0.75rem 0;
    padding: 0.75rem;
    border-radius: 8px;
    border-left: 4px solid var(--danger, #c0392b);
    background: var(--warning-bg, #fff4e5);
    color: var(--warning-text, #8a5300);
    font-size: 0.9rem;
  }

  .tool-load-failure ul {
    margin: 0.5rem 0 0;
    padding-left: 1.2rem;
    word-break: break-word;
  }

  .unavailable-badge {
    font-family: inherit;
    font-size: 0.75rem;
    margin-left: 0.5rem;
    padding: 0 0.35rem;
    border-radius: 3px;
    background: var(--warning-bg, #fff4e5);
    color: var(--warning-text, #8a5300);
    white-space: nowrap;
  }

  /* Session History archive status */
  .archive-status {
    background: var(--bg-primary);
    border: 1px solid var(--border-color);
    border-radius: 8px;
    padding: 0.75rem 1rem;
  }

  .archive-count-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.5rem;
    font-size: 0.9rem;
  }

  .archive-progress-track {
    height: 6px;
    background: var(--bg-tertiary, #e5e7eb);
    border-radius: 3px;
    overflow: hidden;
    margin-bottom: 0.75rem;
  }

  .archive-progress-fill {
    height: 100%;
    border-radius: 3px;
    transition: width 0.3s ease;
  }

  .archive-actions {
    display: flex;
    gap: 0.5rem;
    flex-wrap: wrap;
  }

  .btn-archive-action {
    padding: 0.3rem 0.8rem;
    font-size: 0.82rem;
    background: var(--primary, #2196F3);
    color: white;
    border: none;
    border-radius: 4px;
    cursor: pointer;
  }

  .btn-archive-action:hover:not(:disabled) {
    opacity: 0.85;
  }

  .btn-archive-action:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }

  .btn-archive-danger {
    background: var(--danger, #ef4444);
  }

  .web-auth-list {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    margin-top: 0.6rem;
  }

  .web-auth-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.5rem 0.6rem;
    border: 1px solid var(--border, #ccc);
    border-radius: 4px;
  }

  .web-auth-actions {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    flex-shrink: 0;
  }

  .web-auth-facts {
    display: flex;
    flex-direction: column;
    gap: 0.1rem;
    min-width: 0;
  }

  .web-auth-domain {
    font-weight: 600;
    word-break: break-all;
  }

  .whitelist-section {
    margin: 8px 0 4px 28px;
    padding: 8px;
    border-left: 2px solid var(--border, #ccc);
  }

  .whitelist-entries {
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    margin: 4px 0;
  }

  .whitelist-entry {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    background: var(--bg-tertiary, #e8e8e8);
    color: var(--text-primary, #1a1a2e);
    padding: 2px 8px;
    border-radius: 4px;
    font-size: 0.85em;
  }

  .btn-remove-wl {
    background: none;
    border: none;
    color: var(--danger, #ef4444);
    cursor: pointer;
    font-size: 1em;
    padding: 0 2px;
    opacity: 0.6;
  }
  .btn-remove-wl:hover { opacity: 1; }

  .wl-input {
    margin-top: 4px;
    padding: 4px 8px;
    border: 1px solid var(--border, #ccc);
    border-radius: 4px;
    background: var(--bg-tertiary, #fff);
    color: var(--text-primary, #222);
    font-size: 0.85em;
    width: 200px;
  }
</style>
