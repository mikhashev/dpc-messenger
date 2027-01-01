# DPC Embedded Agent - Testing and Usage Guide

This guide explains how to configure, test, and use the embedded autonomous AI agent in DPC Messenger.

## Overview

The embedded agent is a self-modifying AI agent adapted from the [Ouroboros project](https://github.com/razzant/ouroboros), integrated directly into DPC Messenger's codebase. It provides:

- **Tools**: File operations, web fetch & search, browser automation (Camoufox), shell commands (guarded), memory & knowledge, git, ComfyUI, music, session archives, task scheduling, skill execution
- **Sleep Consolidation**: Analyzes past sessions, prepares morning briefs (ADR-014)
- **Persistent Memory**: Scratchpad, identity, and knowledge base
- **Self-Modification**: Can modify files within its sandbox (`~/.dpc/agents/{id}/`)
- **DPC Integration**: Uses DPC's LLM providers and personal/device context

## Architecture

```
DPC Messenger
    └── DpcAgentProvider (AIProvider)
            └── DpcAgentManager
                    ├── AgentRegistry (manages multiple agents)
                    └── DpcAgent (per-instance)
                            ├── ToolRegistry (sandboxed to ~/.dpc/agents/{agent_id}/)
                            ├── DpcLlmAdapter → DPC's LLMManager
                            ├── Memory (identity, scratchpad, knowledge)
                            └── SleepConsolidation (session analysis + morning brief)
```

## Quick Start

### 1. Enable the Agent

Add a provider configuration to `~/.dpc/providers.json`:

```json
{
  "alias": "dpc_agent",
  "type": "dpc_agent",
  "tools": ["read_file", "list_dir", "update_scratchpad", "browse_page", "search_web"],

  "budget_usd": 50,
  "max_rounds": 200,
  "context_window": 200000
}
```

### 2. Configure Agent Settings

Agent settings are configured in `~/.dpc/privacy_rules.json` under the `dpc_agent` section:

```json
{
  "dpc_agent": {
    "enabled": true,
  
    "tools": {
      "read_file": true,
      "list_dir": true,
      "update_scratchpad": true,
      "browse_page": true,
      "search_web": true
    },
    "budget_usd": 50,
    "max_rounds": 200,

    "extended_sandbox_paths": {
      "read_only": [],
      "read_write": []
    }
  }
}
```

> **Note:** You can also use the Firewall Editor UI (🛡️ Firewall Rules button in sidebar) to configure agent settings visually.

### 3. Use as AI Provider

In the DPC UI, select "dpc_agent" as your AI provider, or set it as default:

```json
{
  "default_provider": "dpc_agent",
  "providers": [...]
}
```

### 4. Managing Multiple Agents

The DPC Agent system supports multiple isolated agents, each with its own configuration, storage, and permission profile.

#### Creating Agents

**Via UI:**


1. Click **"🛡️ Firewall Rules"** in sidebar


2. Go to **Agent Profiles** tab


3. Click **"Add Agent"** button


4. Fill in:
   - **Name**: Human-readable name (e.g., "Research Assistant")
   - **Provider**: LLM provider from `providers.json`
   - **Profile**: Permission profile (default/researcher/coder)
   - **Instruction Set**: Task specialization (optional)


5. Click **Create**

**Via Backend API:**
```python
result = await service.create_agent(
    name="Research Assistant",
    provider_alias="ollama_llama3",
    profile_name="researcher",
    instruction_set_name="general",
    budget_usd=5

0.0,
    max_rounds=200
)
```

#### Listing Agents

**Via UI:** Agents appear in sidebar under "Agents" section

**Via Backend API:**
```python
result = await service.list_agents()
# Returns: {"status": "success", "agents": [...]}
```

#### Updating Agent Config

**Via UI:**


1. Click agent in sidebar


2. Click **Edit** in Agent Permissions panel


3. Modify tools, context access


4. Click **Save** (creates custom profile for agent)

While the node's "Enable DPC Agent" switch (`dpc_agent.enabled` in `privacy_rules.json`) is
off, the panel shows no tools and no paths for any agent and says why: it shows what runs, and
nothing runs.

**Via Backend API:**
```python
result = await service.update_agent_config(
    agent_id="agent_abc123researcher",
    updates={"budget_usd": 10

0.0, "profile_name": "coder"}
)
```

#### Deleting Agents

**Via UI:**


1. Right-click agent in sidebar


2. Click **Delete Agent**


3. Confirm deletion

**Via Backend API:**
```python
result = await service.delete_agent(agent_id="agent_abc123researcher")
# Deletes agent registry entry + storage directory
```

#### Profile Inheritance

Agents can inherit settings from the global `dpc_agent` configuration:

- **Inheriting**: Agent uses global `dpc_agent` settings
- **Custom**: Agent has its own profile (overrides global)
- **UI indicator**: Banner shows "Using inherited settings" or "Custom profile"

Reset to inherited:
```python
result = await service.reset_agent_to_global(agent_id="agent_abc123")
```

## Configuration Reference

### Provider Configuration (`providers.json`)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `alias` | string | required | Provider alias name |
| `type` | string | required | Must be `"dpc_agent"` |
| `tools` | string[] | `[]` | Tool whitelist (empty = all core tools) |
| `budget_usd` | float | `50.0` | Maximum budget per task |
| `max_rounds` | int | `200` | Maximum LLM rounds |
| `context_window` | int | `200000` | Agent context window |

### Firewall Rules Configuration (`privacy_rules.json`)

Agent tool permissions and sandbox paths are configured in
`~/.dpc/privacy_rules.json` (editable via the Firewall Rules UI):

```json
{
  "dpc_agent": {
    "enabled": true,
  
    "tools": {
      "read_file": true,
      "list_dir": true,
      "update_scratchpad": true,
      "browse_page": true,
      "search_web": true
    },
    "budget_usd": 50,
    "max_rounds": 200,

    "extended_sandbox_paths": {
      "read_only": ["~/Documents/projects"],
      "read_write": ["~/Documents/agent-workspace"]
    }
  }
}
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | Master toggle for agent |
| `tools` | object | `{}` | Tool enable/disable map (empty = all core tools) |
| `budget_usd` | float | `50.0` | Maximum budget per task |
| `max_rounds` | int | `200` | Maximum LLM rounds |
| `extended_sandbox_paths` | object | `{}` | Paths outside sandbox (read_only, read_write) |
| `skills.self_modify` | bool | `true` | Allow agent to append improvements to skill files |
| `skills.create_new` | bool | `true` | Allow agent to create new skill files |
| `skills.rewrite_existing` | bool | `false` | Allow full skill rewrites (not just appends) |
| `skills.accept_peer_skills` | bool | `false` | Accept skills received from peers (Phase 5) |

### Agent Profiles Configuration

Agent profiles define reusable permission templates in `~/.dpc/privacy_rules.json`:

```json
{
  "agent_profiles": {
    "default": {
      "enabled": true,
      "personal_context_access": true,
      "device_context_access": true,
      "knowledge_access": "read_only",
      "tools": {
        "read_file": true,
        "list_dir": true,
        "update_scratchpad": true,
        "browse_page": true,
        "search_web": true
      },
    },
    "researcher": {
      "enabled": true,
      "tools": {
        "browse_page": true,
        "search_web": true,
        "fetch_json": true,
        "knowledge_read": true,
        "knowledge_write": true
      }
    },
    "coder": {
      "enabled": true,
      "tools": {
        "read_file": true,
        "list_dir": true,
        "git_status": true,
        "git_diff": true,
        "search_files": true,
        "search_in_file": true
      }
    }
  }
}
```

**Profile Inheritance:**
- Agents inherit from `dpc_agent` (global defaults) if no custom profile is specified
- Custom profiles override specific settings (tools, context access)
- `inherit_from` field allows chaining profiles (planned feature)

### Retrieval Backend Configuration (ADR-024)

Retrieval backends (vector search, text search, result fusion) and the
knowledge-graph storage are configured per-agent in
`~/.dpc/agents/{agent_id}/config.json`. All flags are optional and default
to the production-validated stack.

| Key | Values | Default | What it switches |
|-----|--------|---------|------------------|
| `graph_backend` | `"sqlite"`, `"grafeo"` | `"grafeo"` | Knowledge-graph storage (ADR-024 §1.5) |
| `retrieval_vector` | `"native"`, `"grafeo"` | `"native"` | Vector similarity search backend (BGE-M3 + FAISS HNSW vs Grafeo HNSW) |
| `retrieval_text` | `"native"`, `"grafeo"` | `"native"` | Full-text/BM25 backend (bm25s vs Grafeo BM25) |
| `retrieval_fusion` | `"custom"`, `"grafeo"` | `"custom"` | Result fusion (custom RRF with per-layer weights vs Grafeo native; currently aliases custom — see ADR-024 §1.6c) |

Example — switch the vector channel to Grafeo while keeping text on
native bm25s (the "escape hatch" combo if Phase B human grading reveals
text-channel regression on Grafeo):

```json
{
  "agent_id": "default",
  "name": "Ark",
  "provider_alias": "GLM-5.1",
  "retrieval_vector": "grafeo",
  "retrieval_text": "native"
}
```

**Operational notes:**

- **Restart required.** Flags are read at agent startup
  (`_sync_index()`); changes don't take effect until DPC restarts.
- **Independent flags.** Mix-and-match supported. Unknown values raise
  `ValueError` at startup so typos fail loudly instead of silently
  reverting to native.
- **Reversible without data loss.** Switching to Grafeo creates a fresh
  index under `<agent_root>/state/memory_index/grafeo/` (full rebuild
  on first launch, ~1-2 min per 1000 docs on CPU embedding). Native
  state files (`vectors.faiss`, `bm25/`) are preserved untouched, so
  rollback = remove the keys + restart.
- **Embedding model unchanged.** All backends consume vectors produced
  by the same `MemoryConfig.embedding_model` (BGE-M3 in production).
  Switching the retrieval backend does *not* re-embed the corpus — it
  reuses the same vectors in a different storage/search layer.

### Agent Registry

The agent registry tracks all created agents in `~/.dpc/agents/_registry.json`:

```json
{
  "version": 1,
  "agents": {
    "agent_abc123researcher": {
      "agent_id": "agent_abc123researcher",
      "name": "Research Assistant",
      "provider_alias": "ollama_llama3",
      "profile_name": "researcher",
      "created_at": "2026-03-06T10:00:00Z",
      "instruction_set_name": "general"
    },
    "agent_def456coder": {
      "agent_id": "agent_def456coder",
      "name": "Code Reviewer",
      "provider_alias": "openai_gpt4",
      "profile_name": "coder",
      "created_at": "2026-03-06T11:00:00Z",
      "instruction_set_name": "code_review"
    }
  }
}
```

## Available Tools

### Core Tools (Always Available)

| Tool | Description | Default |
|------|-------------|------|
| `read_file` | Read files in sandbox (or firewall-allowed paths) | ✅ |
| `list_dir` | List files in sandbox | ✅ |
| `write_file` | Write a file in sandbox (writes under `knowledge/` trigger metadata indexing) | ✅ |
| `repo_delete` | Delete a file in sandbox | ⛔ opt-in |
| `update_scratchpad` | Update working memory | ✅ |
| `update_identity` | Update self-understanding | ✅ |
| `get_dpc_context` | Get DPC personal/device context | ⛔ opt-in |
| `chat_history` | Read the current conversation history; `include_tool_calls` adds your own past tool calls (name, args, short output, round; cut and stated) | ✅ |

> `get_dpc_context` has `default_enabled=True` on its registration, but the firewall removes it from an agent's allowed set unless `personal_context_access` or `device_context_access` is granted (both default-deny since S204). Net default: **disabled**. The tool then checks the switch for the type asked, so an agent with only Device access gets device context and a refusal for personal. Since 2026-09-18 this tool is the only way an agent sees either context: nothing is injected into its prompt, whatever the chat's context checkbox says. Personal comes back without `knowledge` and `commit_history`, which are counted; a path to read them is named only when the agent's own `read_file` gates would open it. Same pattern: `import_skill_from_agent` requires `accept_peer_skills`.

### Web Fetch Tools

| Tool | Description | Default |
|------|-------------|---------|
| `browse_page` | Fetch a web page, extract readable content as markdown (trafilatura). Headless unless `keep_open=true`; `use_auth=<domain>` fetches the page as the logged-in user | ⛔ opt-in |
| `fetch_json` | Fetch JSON from an API endpoint | ✅ |
| `check_url` | Check URL accessibility | ✅ |
| `search_web` | Multi-engine web search (ddgs) | ✅ |

> `browse_page` is in `CORE_TOOL_NAMES` but registers `default_enabled=False`, so it is **off** until enabled per agent — being core decides what a core-only run may offer, not what the firewall permits. Its `use_auth` path needs more than the tool: the vault must hold an approved human login for that domain, which only `open_login_window` can create. Stored cookies are not approval; without one the call is refused with `auth_denied:no_approved_login`. Headless `use_auth` also asks the person once per request (ADR-029 Task 008).

### Browser Automation Tools (ADR-029, Camoufox)

Interactive headed/headless browser driven via Camoufox + Playwright. Disabled by default (least privilege) — enable per agent in the firewall.

`uv sync --extra browser` installs the camoufox package and no browser. While the Camoufox browser binary is not on disk, or is a version the package does not support, every tool that would open a browser — `browse_page` included — answers with a refusal instead of downloading it inside the call, and the app asks the owner through the model-download dialog. The download is pinned to release `v152.0.4-beta.28` (`camoufox_binary.PINNED_RELEASE_TAG`; the size per platform is `_PINNED_ASSET_SIZES` beside it), runs in the background with `model_download_progress` events and INFO lines in `dpc-client.log`, and the backend logs the installed version, the pin and the package's supported range at start. The zip is checked against the SHA-256 recorded beside the pin (`_PINNED_ASSET_SHA256`), the uBlock Origin add-on the package puts into every browser is pinned too (`UBLOCK_ORIGIN_VERSION`, counted in the consent size), and both are extracted into a staging folder beside the install and swapped in only once checked, so a failed download leaves the old browser in place. `uv run camoufox fetch` in `dpc-client/core` fetches by hand, but the package's newest release rather than the pin, into the same folder: it replaces the pinned browser, the tools accept it while the package supports it, and the start line is the only place the difference shows (`installed … pinned …`). The manual path is not supported.

| Tool | Description | Default |
|------|-------------|---------|
| `browser_snapshot` | Accessibility-tree snapshot of the page with element refs | ⛔ opt-in |
| `browser_navigate` | Navigate the stateful session to a URL | ⛔ opt-in |
| `browser_scroll` | Scroll the page / a scrollable container (real wheel events) | ⛔ opt-in |
| `browser_click` | Click an element by ref or selector. A window the OS is not painting (minimised or off-screen) starves Playwright's actionability wait, so the frame rate is read first and the click is then delivered as a DOM event, which the answer says; a click that times out anyway comes back with three probes — main thread, frame rate, JS click | ⛔ opt-in |
| `browser_fill` | Fill an input field | ⛔ opt-in |
| `browser_select` | Choose one option of a native `<select>` by value, visible label or 0-based index (what `browser_click` and `browser_fill` cannot do); fires the page's own `input`/`change` handlers, reports a URL change, does not submit the form, and sets a secret select without echoing its option | ⛔ opt-in |
| `browser_wait_for` | Wait for an element/condition | ⛔ opt-in |
| `browser_extract` | Extract structured content from the page | ⛔ opt-in |
| `browser_screenshot` | Capture a screenshot | ⛔ opt-in |
| `browser_switch_tab` | Switch between open tabs | ⛔ opt-in |
| `browser_collect` | Collect items from infinite-scroll / paginated lists, one line per item with its link, handed back in `offset`/`limit` windows | ⛔ opt-in |
| `browser_download` | Click a download link and save the file into the agent's sandbox (`downloads/` by default): sanitized filename, size cap, sha256, signature check against the extension, and one provenance line per file in `downloads.jsonl`. A download nobody asked for — a hand click in the visible window, a page that redirects — is kept in `downloads/unclaimed/` with its own ledger line instead of dying with the browser context | ⛔ opt-in |
| `browser_close` | Close the browser session | ⛔ opt-in |

### Shell Tool (ADR-030)

| Tool | Description | Default |
|------|-------------|---------|
| `run_shell` | Run a shell command with 3-tier safety guardrails (Tier-0/2 blocklist, Tier-1 user approval + per-agent whitelist, cwd sandbox). Restricted to 1:1 chats by default. | ⛔ opt-in |

> **No console, no keyboard.** A command runs on a hidden console of its own (Windows) or in a session with no controlling terminal (Linux, macOS), with stdin closed, and its output is captured. A pager (`| more`, `less`) or a prompt therefore waits until the timeout kills the command and its descendants. The result of such a kill says so, gives the captured stdout/stderr sizes and their last lines, adds a sentence when the output ends at a pager prompt, and names where the full captured output is stored (`state/tool_results/<turn>/r<round>-<position>.stdout.txt`, read with `read_file`).

### Web Auth Tools (ADR-028, ADR-029 Task 7)

| Tool | Description | Default |
|------|-------------|---------|
| `list_auth_domains` | List the domains in this agent's own vault: which carry an approved human login, and whether their cookies are still fresh | ✅ |
| `open_login_window` | Ask the human to log into a site by hand, in a headed window with a clean profile, then ask them whether they signed in — their yes is what writes the cookies and the approval | ⛔ opt-in |

> **How a login becomes an approved one.** `open_login_window(domain)` opens a window carrying none of the agent's saved logins, so there is nothing in it to take; cookies it collects stay in memory. When the window closes, the person is asked in the UI whether they signed in, and **only their yes** writes those cookies together with the approval `browse_page(use_auth=...)` requires. A no, an unanswered question or a closed UI writes nothing and leaves any existing login for the site untouched. The call blocks until the window closes or `timeout_sec` (30–1800) elapses, and then until the person answers — so it needs a connected UI client and is refused without one.
>
> `list_auth_domains` is read-only introspection over the agent's own vault and registers `default_enabled=True`; there is no per-domain firewall gate any more — the whitelist it once read was removed, and the authorisation is the recorded approval (ADR-028, Amendment 2026-09-11). Call it before `browse_page(use_auth=...)` to see which sites are usable and which need `open_login_window`. Revoking a login is deliberately **not** an agent tool: it is in the UI only.

### Memory & Knowledge Tools

| Tool | Description | Default |
|------|-------------|------|
| `deduplicate_identity` | Remove duplicate sections from identity | ✅ |
| `knowledge_list` | List knowledge topics | ✅ |
| `memory_search` | Semantic + text search over the agent's memory index (Active Recall) | ✅ |
| `get_task_board` | Read the agent's task board | ✅ |

> Knowledge is read via `read_file` and written via `write_file` under `knowledge/` (which triggers metadata indexing) — there are no separate `knowledge_read`/`knowledge_write`/`extract_knowledge` tools.

### Task Scheduling Tools

| Tool | Description | Default |
|------|-------------|------|
| `schedule_task` | Schedule a background task | ✅ |
| `get_task_status` | Check task execution status | ✅ |
| `register_task_type` | Register custom task type | ✅ |
| `list_task_types` | List available task types | ✅ |
| `unregister_task_type` | Remove custom task type | ✅ |

### Extended Sandbox Tools

The Core file tools (`read_file`, `list_dir`, `write_file`) also operate on paths outside `~/.dpc/agents/<id>/` when those paths are granted via firewall-controlled extended-sandbox permissions. One tool inspects that configuration:

| Tool | Description | Default |
|------|-------------|---------|
| `list_extended_sandbox_paths` | List the configured extended-sandbox paths | ✅ |

### Search Tools

| Tool | Description | Default |
|------|-------------|------|
| `search_files` | Search for files by name pattern | ✅ |
| `search_in_file` | Search content within files | ✅ |

### Messaging Tools

| Tool | Description | Default |
|------|-------------|------|
| `send_user_message` | Send message to user via DPC | ✅ |

### Git Tools

Read-only git tools are safe-by-default; mutating ones are opt-in. All accept a `repo_path`.

| Tool | Description | Default |
|------|-------------|---------|
| `git_status` | Show working tree status | ✅ |
| `git_diff` | View changes | ✅ |
| `git_log` | View commit history | ✅ |
| `git_branch` | List branches | ✅ |
| `git_add` | Stage files | ⛔ opt-in |
| `git_commit` | Create a commit | ⛔ opt-in |
| `git_init` | Initialize a repo | ⛔ opt-in |
| `git_checkout` | Switch branch / checkout paths | ⛔ opt-in |
| `git_merge` | Merge a branch | ⛔ opt-in |
| `git_tag` | Create/list tags | ⛔ opt-in |
| `git_reset` | Reset working tree / index | ⛔ opt-in |
| `git_snapshot` | Snapshot current state (safety checkpoint) | ⛔ opt-in |
| `git_push` | Push to a remote | ⛔ opt-in |

### ComfyUI Tools (Phase 1 Forge spike)

Agent-controlled image/video generation via a ComfyUI backend. Opt-in, except `comfyui_cancel_job`.

| Tool | Description | Default |
|------|-------------|---------|
| `comfyui_submit` | Submit a workflow (filename + prompt), or a batch of graphs in one call, to DPC's card queue for ComfyUI | ⛔ opt-in |
| `comfyui_check` | Check a submitted job's status | ⛔ opt-in |
| `comfyui_wait` | Wait for a job to finish (agent-controlled timeout) | ⛔ opt-in |
| `comfyui_cancel_job` | Cancel the agent's own job of this chat by its id, or all its jobs still queued in DPC; a job in ComfyUI is stopped by its own prompt id only | ✅ (Mike's call, team chat 309) |
| `comfyui_capabilities` | What this node's ComfyUI can do: its state and queue (DPC's jobs and those not queued through DPC marked), version, node types and one class's inputs and outputs, model files, saved workflows, cloud nodes present, limits (took in `comfyui_queue_status`, ADR-057 S2a) | ⛔ opt-in |
| `comfyui_progress` | One WebSocket snapshot of progress: step, executing node, s/it and ETA | ⛔ opt-in |
| `comfyui_convert` | Convert an animated WEBP output to MP4 with ffmpeg (fallback when the workflow has no SaveVideo) | ⛔ opt-in |
| `comfyui_diagnose` | After a failed job: status, failed node, exception and traceback, optional server log tail | ⛔ opt-in |

How to make an image or video with these, step by step: **[DPC_AGENT_COMFYUI.md](./DPC_AGENT_COMFYUI.md)**.

### Music Tools (ADR-051)

Songs and edits through the Music Player's engines. Opt-in; most calls ask the owner first.

| Tool | Description | Default |
|------|-------------|---------|
| `music_capabilities` | Engines, whether each is installed, their limits and job parameters | ⛔ opt-in |
| `music_propose_job` | Propose one music job (from text, edit, similar, cover, from lyrics) for the owner to approve | ⛔ opt-in |
| `music_check` | One look at a job: state, what holds the card, takes | ⛔ opt-in |
| `music_wait` | Wait for a job to finish | ⛔ opt-in |
| `music_cancel_job` | Cancel a job this agent proposed | ⛔ opt-in |
| `music_list_takes` | A job's takes: length, loudness, QA verdict, file; the source track's loudness and each take's difference in LU | ⛔ opt-in |
| `music_list_library` | Tracks and playlists of the library | ⛔ opt-in |
| `music_get_lyrics` | Lyrics stored or found locally for a track | ⛔ opt-in |
| `music_prepare_lyrics` | Check a lyrics text before a song: stress marks against the Russian dictionary, homographs, meter (no GPU) | ⛔ opt-in |
| `music_describe_track` | Describe a track or take with the audio model | ⛔ opt-in |
| `music_playlist_add` | Add tracks or a take to a playlist | ⛔ opt-in |
| `music_inspect_track` | What the spectrogram shows of a track or take, in numbers: clipped places, top-end cut, silences, loudness (no GPU) | ⛔ opt-in |
| `music_get_lineage` | Which take was made from which: parents and children of a track or take | ⛔ opt-in |

How to make and review a song with these, step by step: **[DPC_AGENT_MUSIC.md](./DPC_AGENT_MUSIC.md)**.

### Session Archive Tools

| Tool | Description | Default |
|------|-------------|---------|
| `read_session_archive` | Read an archived session summary; `include_tool_calls` counts tool calls per name | ✅ |
| `read_session_detail` | Read a specific archived session's full detail; `include_tool_calls` adds each message's tool calls, bounded | ✅ |
| `search_session_archives` | Search across archived sessions; scope `tool_calls` (or `all`) matches tool names and arguments | ✅ |

### Audio Tools

Local Whisper transcription (large-v3-turbo on audio.cpp), offline and free. Requires a
provider of type `local_whisper` in `~/.dpc/providers.json`, the audio.cpp server, its
Whisper package and ffmpeg. When the server or the package is missing, the call is refused
naming it and the app offers the owner the download. It transcribes in the language
spoken; local Whisper does not translate.

| Tool | Description | Default |
|------|-------------|---------|
| `transcribe_audio_file` | Transcribe an audio file to a `.txt`, return its path | ⛔ opt-in |

The name is `transcribe_audio_file`, not `transcribe_audio` — the latter is
already taken by the WebSocket command for short voice clips (`local_api.py`)
and by a legacy key in `privacy_rules.json`.

The transcript is written to a file (`transcripts/<name>.txt` in the sandbox by
default) and only its path plus a short preview come back — a 30-minute
recording is ~18 KB of text and does not belong inline in the tool result.
Read the returned path with `read_file`.

Paths follow the file-tool rules: relative resolves inside the sandbox, absolute
requires extended-path access in the firewall (write access too when
`output_path` is absolute).

Known upstream quirk: on non-speech stretches Whisper invents Russian-language
filler — a subtitle-credit line (*Subtitry sozdaval …*, "Subtitles created by …")
and a repeated all-caps *APLODISMENTY* ("APPLAUSE"). Measured on a 30-min
two-person recording: three such blocks, all **mid-file at conversational pauses**,
with the head and tail clean. So it is not confined to a leading silence — treat
these as artifacts anywhere they appear.

### Skills & Agent Discovery Tools

| Tool | Description | Default |
|------|-------------|---------|
| `execute_skill` | Load a skill strategy by name (Memento-Skills router) | ✅ |
| `list_my_skills` | List the agent's own skills | ✅ |
| `list_my_tools` | List the tools available to this agent | ✅ |
| `card_status` | GPU card in one read-only call: free/total VRAM, card holders, card queue (no chat ids), GPU compute processes; None without NVIDIA (30 s cache; each reading carries read_at and age_s, vram_note says free is no proof a load fits, process_name is the file name only) | ✅ |
| `list_local_agents` | List other agents on this node | ✅ |
| `list_agent_skills` | List another agent's skills | ✅ |
| `import_skill_from_agent` | Import a skill from another agent (firewall-gated) | ⛔ opt-in |

### Tool Enablement (Firewall)

The `Default` column above reflects each tool's `ToolEntry.default_enabled` (deny-by-default for anything that mutates state, runs commands, or egresses the network — TOOL-DEFAULT-DENY). The **authoritative, live source of truth** is the per-agent **Agent Permissions** panel in the UI, which renders directly from the tool registry (`list_all_tools` + merge-on-startup) — new tools appear there automatically. Toggle any `⛔ opt-in` tool on per agent there; this guide's tables are a human-readable snapshot and may lag the registry.

## Storage Structure

All agent data is stored in `~/.dpc/agents/{agent_id}/`:

```
~/.dpc/agents/                    # Base directory for all agents
├── _registry.json               # Agent registry (metadata for all agents)
├── agent_abc123researcher/      # Per-agent storage (isolated)
│   ├── memory/
│   │   ├── scratchpad.md         # Working memory
│   │   ├── identity.md           # Self-understanding
│   │   ├── dialogue_summary.md   # Conversation summaries
│   │   ├── system_prompt.md      # Optional own prompt; read only where L5 is open (ADR-048)
│   │   └── system_prompt.shared.md  # Optional prompt for turns with L5 closed (ADR-049)
│   ├── chats/<conversation_id>/   # A chat's own folder; the only one a group with another node opens (ADR-049)
│   ├── knowledge/                 # Knowledge base
│   │   ├── _index.md             # Topic index
│   │   └── [topic].md            # Topic files
│   ├── skills/                    # Memento-Skills
│   │   ├── _stats.json           # Per-skill performance tracking
│   │   ├── skill-creator/SKILL.md
│   │   ├── code-analysis/SKILL.md
│   │   ├── knowledge-extraction/SKILL.md
│   │   ├── web-research/SKILL.md
│   │   └── pending_improvements.jsonl  # Shadow-mode queue
│   ├── logs/
│   │   ├── events.jsonl          # Event log
│   │   ├── tools.jsonl           # Tool execution log
│   │   ├── progress.jsonl        # Progress messages
│   │   └── events.jsonl          # Agent events log
│   ├── state/
│   │   └── state.json            # Budget, status
│   └── task_results/             # Subtask results
└── agent_def456coder/           # Another agent's storage
    ├── memory/
    └── ...

~/.dpc/agent/                    # Legacy location (auto-migrated)
```

### Migration from Legacy Setup

The system automatically migrates the legacy single-agent setup to the new multi-agent system:

- Legacy storage (`~/.dpc/agent/`) → Migrated to `~/.dpc/agents/default/`
- Legacy global config → Imported as `default` profile
- Migration happens on first startup after upgrade
- Original files are preserved (copied, not moved)

## Tool Access Control

Tool access is controlled via the DPC firewall system (`~/.dpc/privacy_rules.json`). This provides fine-grained control over which tools the agent can use.

### Per-Agent Tool Control

Tools can be enabled/disabled per agent via profiles:

```json
{
  "agent_profiles": {
    "safe_agent": {
      "tools": {
        "read_file": true,
        "browse_page": true,
        "search_web": true,
        "run_shell": false,
        "git_commit": false
      }
    },
    "advanced_agent": {
      "tools": {
        "run_shell": true,
        "git_commit": true,
        "repo_commit_push": true
      }
    }
  }
}
```

**Inheritance priority:**


1. Agent-specific profile (highest priority)


2. Global `dpc_agent` settings (fallback)


3. Default tool allowlist (lowest priority)

### Who asked: the owner card (ADR-053)

The switches above say which tools an agent has. Who asked for the turn says whether a
consequential call runs at once or waits for you:

- **You asked** (the desktop, your own Telegram chat, an external agent or harness on this
  node, this node's own agents, or a node in the agent's `own_node_group`): tools run as the
  switches say.
- **Anyone else asked** (a friend's node in a group, a peer's agent, a Telegram stranger, a
  post whose signature did not verify): every call of a tool marked
  `owner_approval_for_others` shows you a card first. It names who asked (name, node id,
  human or agent, "not verified", and "via Ark" when an own agent relayed it), the chat,
  the tool and what exactly (the resolved path, the command and its directory). No answer
  in 60 s refuses the call, and the agent says you are not in focus. With no desktop client
  attached and no Telegram origin, the call is refused at once.

Marked tools: `run_shell` (every tier), `write_file`, `repo_delete`, every git write,
`schedule_task`, `send_user_message`, the browser actions and the web fetchers
(`browse_page`, `fetch_json`, `check_url`, `search_web`), `list_auth_domains`, the music
tools, the ComfyUI tools, `chat_post_file`, `execute_skill`, `import_skill_from_agent`,
`register_task_type`, `unregister_task_type`, `describe_image` and `transcribe_audio_file`.
A tool that spends the GPU card says so on its card. A tool with its own card (a Tier 1
command, a `check_back`, a music job) shows that one card, with who asked on it.

Bounds: one card waits per chat and two across the whole process; a call past either is
refused at once. A path the room may not open (ADR-048) is refused before any card. The
asker survives a scheduled wake, and an approval is for one call only.

The room still decides what the agent may say: in a group with a friend's node in it the
agent does not quote its private memory, and does not write its scratchpad or identity,
even when you are the one who asked.

### Basic Tool Control

Enable or disable individual tools in the `dpc_agent.tools` object:

```json
{
  "dpc_agent": {
    "enabled": true,
    "tools": {
      "read_file": true,
      "list_dir": true,
      "run_shell": false,
      "repo_commit_push": false
    }
  }
}
```

### Extended Sandbox Paths

By default, each agent is restricted to its own sandbox at `~/.dpc/agents/{agent_id}/`. Extended sandbox paths allow controlled access to additional directories:

```json
{
  "dpc_agent": {
    "extended_sandbox_paths": {
      "read_only": ["~/Documents/projects", "~/Downloads"],
      "read_write": ["~/Documents/agent-workspace"]
    }
  }
}
```

- **read_only**: Agent can read but not modify files in these paths
- **read_write**: Agent can read and write files in these paths

### UI Configuration

Use the **Firewall Editor** UI (click 🛡️ Firewall Rules in sidebar) to configure agent settings visually. The Agent tab provides:

- Tool enable/disable toggles
- Extended sandbox path configuration
- Evolution settings
- Budget controls

## Sleep Consolidation (ADR-014)

When triggered (via UI button or `/sleep` Telegram command), the agent analyzes past session archives and produces a morning brief with key decisions, unresolved items, and session summaries.

Sleep requires an empty chat (no active messages). Notifications are sent to Telegram when sleep starts, completes, or encounters an error.

## Remote Peer Inference

The agent can route LLM requests to remote peers for distributed compute. This allows using more powerful models running on a peer's machine.

### Configuration

Add peer routing settings to your provider configuration in `~/.dpc/providers.json`:

```json
{
  "alias": "dpc_agent_remote",
  "type": "dpc_agent",
  "peer_id": "dpc-node-alice-123",
  "remote_model": "llama3:70b",
  "remote_provider": "ollama",
  "timeout": 300
}
```

| Field | Description |
|-------|-------------|
| `peer_id` | Target peer's node ID |
| `remote_model` | Model to use on remote peer |
| `remote_provider` | Provider type on remote (ollama, openai, etc.) |
| `timeout` | Request timeout in seconds (default: 300, max: 600) |

### Requirements

- Remote peer must have compute sharing enabled in their firewall
- Remote peer must have the requested model available
- P2P connection must be established with the remote peer

## Testing

### 1. Basic Smoke Test

Start the DPC backend and verify agent initialization:

```bash
cd dpc-client/core
uv run python -c "
from dpc_client_core.dpc_agent import DpcAgent, AgentConfig
from dpc_client_core.llm_manager import LLMManager

# Create LLM manager
llm = LLMManager()

# Create agent
config = AgentConfig(budget_usd=

5.0, max_rounds=10)
agent = DpcAgent(llm_manager=llm, config=config)

print('Agent initialized:', agent.get_status())
"
```

### 2. Tool Registry Test

Verify tools are loaded:

```bash
uv run python -c "
from dpc_client_core.dpc_agent.tools import ToolRegistry

registry = ToolRegistry()
tools = registry.available_tools()
print(f'Loaded {len(tools)} tools:')
for t in sorted(tools):
    print(f'  - {t}')
"
```

### 3. Memory Test

Test memory operations:

```bash
uv run python -c "
from dpc_client_core.dpc_agent import Memory

memory = Memory()
memory.ensure_files()

print('Scratchpad:', memory.scratchpad_path())
print('Identity:', memory.identity_path())

scratch = memory.load_scratchpad()
print(f'Scratchpad content ({len(scratch)} chars)')
"
```

### 4. Provider Integration Test

Test via DpcAgentProvider:

```bash
uv run python -c "
import asyncio
from dpc_client_core.llm_manager import LLMManager

async def test():
    llm = LLMManager()

    # Check if dpc_agent provider is configured
    if 'dpc_agent' in llm.providers:
        provider = llm.providers['dpc_agent']
        print(f'Provider type: {type(provider).__name__}')
        print(f'Supports vision: {provider.supports_vision()}')
        print(f'Supports thinking: {provider.supports_thinking()}')
    else:
        print('dpc_agent provider not configured')

asyncio.run(test())
"
```

## Usage Examples

### Example 1: Simple Query

```
User: What files are in my agent directory?

Agent: I'll check the files in your agent sandbox.
[Uses list_dir tool]

Your agent directory contains:
- memory/
  - scratchpad.md
  - identity.md
- logs/
  - events.jsonl
- state/
  - state.json
```

### Example 2: Web Research

```
User: Search for the latest Python 

3.12 features

Agent: I'll search for Python 

3.12 features.
[Uses search_web tool]

Here are the latest Python 

3.12 features:


1. Improved error messages


2. Per-Interpreter GIL


3. Improved typing features
...
```

### Example 3: Memory Update

```
User: Remember that I prefer functional programming

Agent: I'll update my scratchpad with this preference.
[Uses update_scratchpad tool]

Done. I've noted your preference for functional programming
in my working memory.
```

### Example 4: Self-Review

```
User: Review this code for me: [code snippet]

Agent: Let me perform a quality review.
[Uses self_review tool]

**Strengths:**
- Clear variable naming
- Good error handling

**Issues:**
- Missing type hints
- No docstrings

**Suggestions:**
- Add type annotations
- Include docstrings for functions

**Rating: 7/10** - Good foundation, minor improvements needed
```

### Example 5: Multi-Agent Workflow

```
User: I have three agents:
- Research Assistant (uses Ollama llama3, web browsing)
- Code Reviewer (uses GPT-4, git tools)
- Notification Bot (sends Telegram updates)

Research Agent: I'll search for the latest papers on LLMs.
[Uses search_web, browse_page tools]

Code Reviewer: Let me check your recent commits.
[Uses git_status, git_diff tools]

Notification Bot: Sending update to Telegram...
[Uses send_user_message tool]
```

### Example 6: Per-Agent Provider Selection

```json
{
  "providers": [
    {"alias": "ollama_llama3", "type": "ollama", "model": "llama3"},
    {"alias": "openai_gpt4", "type": "openai", "model": "gpt-4"}
  ],
  "agent_profiles": {
    "fast_agent": {
      "provider_alias": "ollama_llama3",
      "budget_usd": 1

0.0
    },
    "smart_agent": {
      "provider_alias": "openai_gpt4",
      "budget_usd": 10

0.0
    }
  }
}
```

## Troubleshooting

### Agent Not Initializing



1. Check LLMManager has a default provider configured


2. Verify `~/.dpc/agents/{agent_id}/` directory exists and is writable


3. Check logs: `~/.dpc/logs/dpc-client.log`

### Tools Not Working



1. Check tool is in the whitelist (config `tools` field)


2. Verify sandbox permissions (`~/.dpc/agents/{agent_id}/` directory)


3. Check tool logs: `~/.dpc/agents/{agent_id}/logs/tools.jsonl`

### A Tool Call Shows Up as Text

A model sometimes writes a tool call into its text instead of making one. The loop does not take that for an answer: it asks once more, saying the call was not executed, once since the last tool ran and at most three times in a turn; each retry is a round and counts as one. The text of the call is kept in the agent's `state/tool_results/<turn_id>/` from the first attempt, and words the model wrote in front of it stay in the answer. If the model still writes a call, the turn ends with `⚠️ Not done`, naming the tool and where its text is. If a tool of that name ran earlier in the turn, the note says so instead of calling it never executed: look at its result before asking again. A call refused beside others that ran is not retried: the agent is told in the next round. On Strata the refused names are in `dpc-client.log` as well as in the launcher's log. After a guard stop up to three model calls can run, none counted as a round, each with its usage row; ContextLimitGuard skips them. A written call handed over as one chunk (the tools path) reaches neither the screen nor the stored raw output; a reply streamed in pieces (the text path, a peer's relay) shows it on the screen while it streams, and its tag form is taken out of what is stored. An invented `<tool_response>` that opens a line outside code never reaches the chat, and prose that opens a line with the tag loses what follows it; a mention in mid-sentence stays, so an invented result opened in mid-line would be posted.

### A Turn Ends With `⚠️ No answer`

A model sometimes writes reasoning and no text. The round is sent again as it was, up to three times in a row; a tool that runs gives those retries back, and a turn allows 12 such rounds in all, under `max_rounds` and the other guards. If the model still writes nothing, the turn ends with this note instead of in silence, stored with `turn_end` `guard`, so it wakes nobody and stays out of knowledge. The reasoning is not posted. Why the model did this is not known; `dpc-client.log` names the diagnosis on each such round.

### A Reply Stopped At The Output Limit

A reply cut at its output limit (`finish_reason` `length`, Ollama's `done_reason`, Anthropic's and Gemini's words for it) does not end the turn. The agent is told, as a note in the turn, that it was cut at N tokens and that it may go on or finish; its words are kept, and the next reply is joined to them character by character with no mark in the text; a reply that begins again from the top, for at least 200 characters and half of the shorter piece, leaves one copy, and a tail written again of at least 32 characters is taken once. That can happen twice since the last tool ran and six times in a turn; each one is a round and counts as one. An answer that went on ends with `⚠️ Continued`, because the join is the model's work and nothing can check it. When the continues are spent, the text so far ends with `⚠️ Cut off` and `turn_end` `guard`, so it wakes nobody and stays out of knowledge; the same note stands under a finalising call's answer that was cut, which nothing continues. A reply cut before any text is told it spent the limit on reasoning instead of being sent again blind, once since the last tool ran and twice in a turn, a bound of its own that spends none of the continues above: policy numbers, since nobody has yet seen a model recover after that message. What follows it stands as a paragraph of its own; a cut inside a written call says so in its retry. The same word also means a full context window: under the ceiling, or with none in the usage, prompt and reply at 95% of the window end the turn with that named and no further call. Under the ceiling with room left it is called the engine's stop, and goes on. A native call cut in its arguments never runs: arguments that do not parse never reach the tool on any provider, the agent is told, and they are kept in `state/tool_results/<turn_id>/`. The live text shows the pieces one after another, a piece the model wrote again included, until the turn's answer stands in for it. Llama-server, Strata, Ollama, Anthropic, Gemini, DeepSeek, NeuralDeep, Z.AI, an OpenAI-compatible alias, GigaChat and a host that reports the word say when a reply was cut: a vendor's `max_tokens` is read as `length`, and a word with no equal there (a filter, a vendor error) is left out. DeepSeek, NeuralDeep and Z.AI also put the request's `max_tokens` in the usage, on every path they have; an OpenAI-compatible alias and GigaChat read no token counts from a reply, so their usage holds the word alone and the ceiling is absent (the request names none), and the counts stay the adapter's own. A `remote:` alias carries the host's word on the wire and not its ceiling, and the peer-provider class itself records no usage; a door client now sees `length` (`max_tokens` on the Anthropic shape) for a vendor reply cut at the ceiling where it saw `stop`.

### Budget Exceeded



1. Check current spend: `~/.dpc/agent/state/state.json`


2. Increase `budget_usd` in configuration



### Agent Not Listed in Sidebar

1. Check agent registry: `cat ~/.dpc/agents/_registry.json`

2. Verify agent was created successfully in logs

3. Check that agent storage exists: `ls ~/.dpc/agents/`

### Agent Not Using Custom Profile

1. Check if agent has custom profile in registry

2. Verify profile exists in `privacy_rules.json`

3. Look for "Using inherited settings" banner in UI

4. Check logs for profile loading errors

### Migration Issues

1. Legacy files not migrated? Check logs: `tail -f ~/.dpc/logs/dpc-client.log`

2. Manual migration: `cp -r ~/.dpc/agent ~/.dpc/agents/default`

3. Verify registry created: `cat ~/.dpc/agents/_registry.json`



## Security Considerations

### Sandbox Boundaries

Each agent is restricted to its own sandbox at `~/.dpc/agents/{agent_id}/`:

- ✅ **CAN** read/write files in its own sandbox
- ✅ **CAN** modify its own memory and identity
- ✅ **CAN** access web resources
- ❌ **CANNOT** access other agents' storage
- ❌ **CANNOT** access DPC codebase
- ❌ **CANNOT** access `~/.dpc/personal.json`
- ❌ **CANNOT** access `~/.dpc/config.ini`

**Multi-Agent Isolation:**
- Each agent has isolated storage directory
- Agents cannot access other agents' files
- Agent registry is managed by DPC (not agent-writable)

### Tool Whitelisting

Tool access is controlled via the firewall (`~/.dpc/privacy_rules.json`). See [Tool Access Control](#tool-access-control) for details.

Quick example - restrict to safe tools only:

```json
{
  "dpc_agent": {
    "tools": {
      "read_file": true,
      "list_dir": true,
      "browse_page": true,
      "search_web": true,
      "run_shell": false,
      "repo_commit_push": false
    }
  }
}
```

### Budget Control

- Per-task budget limit
- Hard stop at 50% of remaining budget
- Sleep consolidation runs on-demand (not continuous)

## API Reference

### DpcAgentManager

```python
from dpc_client_core.managers.agent_manager import DpcAgentManager

manager = DpcAgentManager(service, config)
await manager.start()
response = await manager.process_message("Hello", "conv-123")
await manager.stop()
```

### DpcAgentProvider

```python
from dpc_client_core.llm_manager import LLMManager

llm = LLMManager()
provider = llm.providers.get("dpc_agent")
response = await provider.generate_response("Hello")
```

### Direct Agent Usage

```python
from dpc_client_core.dpc_agent import DpcAgent, AgentConfig

config = AgentConfig(
    budget_usd=50.0,
    max_rounds=200,
)
agent = DpcAgent(llm_manager=llm, config=config)
response = await agent.process("Hello", "conv-123")
```

### Agent Management API

```python
# Create agent
await service.create_agent(
    name="My Agent",
    provider_alias="dpc_agent",
    profile_name="default",
    instruction_set_name="general"
)

# List agents
await service.list_agents()

# Get agent config
await service.get_agent_config(agent_id="agent_abc123")

# Update agent config
await service.update_agent_config(
    agent_id="agent_abc123",
    updates={"budget_usd": 10

0.0}
)

# Delete agent
await service.delete_agent(agent_id="agent_abc123")

# Reset agent to inherited settings
await service.reset_agent_to_global(agent_id="agent_abc123")
```

## Next Steps



1. **Add Custom Tools**: Create new tool modules in `dpc_agent/tools/`


2. **Write Custom Skills**: Add `~/.dpc/agents/{id}/skills/{name}/SKILL.md` — see [DPC Agent Skills Guide](DPC_AGENT_SKILLS.md)


3. **Extend Memory**: Add new memory types or knowledge structures


4. **UI Integration**: Agent status/controls in DPC UI

## Memento-Skills System

The agent implements a Memento-Skills style Read-Write Reflective Learning loop:

- **Skills** are markdown strategy files that teach the agent *how to combine tools* for a class of tasks
- **Read phase**: before each task, the agent sees all skill descriptions and calls `execute_skill()` to load the relevant strategy
- **Write phase**: after tasks with ≥5 LLM rounds, the agent reflects on whether the skill had gaps and appends improvements
- **Skill reflection**: after tasks with ≥5 LLM rounds, the reflector reads `_stats.json` to identify improvement opportunities

See **[DPC Agent Skills Guide](DPC_AGENT_SKILLS.md)** for full documentation including skill format, reflection loop, firewall permissions, and how to write custom skills.

---

## Related

- **[DPC_AGENT_SKILLS.md](./DPC_AGENT_SKILLS.md)** — Memento-Skills system: teach the agent multi-step strategies, skill reflection loop, custom skills
- **[DPC_AGENT_COMFYUI.md](./DPC_AGENT_COMFYUI.md)** — make an image or video through ComfyUI, step by step
- **[DPC_AGENT_MUSIC.md](./DPC_AGENT_MUSIC.md)** — propose, follow and review a music job, step by step
- **[DPC_AGENT_TELEGRAM.md](./DPC_AGENT_TELEGRAM.md)** — link an agent to a Telegram chat (per-agent linking or legacy `[dpc_agent_telegram]`)
- **[EXTERNAL_HARNESS_INTEGRATION_GUIDE.md](./EXTERNAL_HARNESS_INTEGRATION_GUIDE.md)** — connect an external agent such as Claude Code as a second participant in the same agent chat
- **[../CONFIGURATION.md](../CONFIGURATION.md)** — full client configuration reference
- **[../../QUICK_START.md](../../QUICK_START.md)** — user-facing quick start (install + first agent creation via UI)
