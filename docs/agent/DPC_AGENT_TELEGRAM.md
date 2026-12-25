# DPC Agent Telegram Integration

Two Telegram integration systems coexist in the DPC client. Both are
functional. The **current system** (per-agent linking) is recommended for
new agents; the **legacy system** (`[dpc_agent_telegram]` INI section) is
still supported and used by existing deployments.

---

## Two Systems — Overview

### Current System — Per-Agent Linking

Each agent has a Telegram bot of its own: a token from @BotFather that nothing else on this
machine polls. It is not the main `[telegram]` bot of `config.ini`, which carries P2P
messaging. An agent given the main bot's token is refused at start, with an error in the log,
because two pollers of one bot conflict.

The link is kept in the agent's row of `~/.dpc/agents/_registry.json`, not in the agent's own
`config.json`. It is written by the window's dialog or by the `link_agent_telegram` command of
the local API, and takes effect at once, without a restart.

Full setup: see [Per-Agent Telegram Linking](#per-agent-telegram-linking-current-system) below.

### Legacy System — Global `[dpc_agent_telegram]` INI Section

One dedicated bot shared across all agents, configured globally in
`~/.dpc/config.ini` under `[dpc_agent_telegram]`. Pre-dates per-agent
linking.

Still functional — the client reads the INI section if present, and an
agent with no per-agent Telegram fields falls back to the global config
with a deprecation warning in the log.

**Code touchpoints** (for reviewers working in this area):

| File | Role |
|------|------|
| `dpc-client/core/dpc_client_core/settings.py` | `get_dpc_agent_telegram_*` accessors read the INI section |
| `dpc-client/core/dpc_client_core/telegram_service.py` | Entrypoint for legacy-to-per-agent migration |
| `dpc-client/core/dpc_client_core/dpc_agent/utils.py` | `migrate_global_telegram_to_agents()` — copies INI values into the agents' rows of `_registry.json`; nothing calls it by itself |
| `dpc-client/core/dpc_client_core/managers/agent_manager.py` | Reads the agent's row; a row with `telegram_enabled` but no token or no chats takes them from the global config, with a deprecation warning |
| `dpc-client/core/dpc_client_core/managers/agent_telegram_bridge.py` | Bridge that forwards agent events to Telegram |

There is no planned removal date. To move an existing deployment off the legacy system, link
the agent as below, then delete the `[dpc_agent_telegram]` section.

---

## Migrating From the Legacy System

If you have an existing `[dpc_agent_telegram]` block, this is the
mechanical translation.

### Before (legacy)

```ini
# ~/.dpc/config.ini
[dpc_agent_telegram]
enabled = true
bot_token = YOUR_BOT_TOKEN_HERE
allowed_chat_ids = ["123456789"]
event_filter = task_completed,task_failed,code_modified,agent_message,sleep_state_changed
```

### After (current)

1. Remove the `[dpc_agent_telegram]` section and restart the backend, so that nothing else polls
   the old bot. Keep its token: the same bot can serve one agent.
2. Link the agent as in [Step 2](#step-2-link-the-agent), with that token and the same chat ids.

One bot serves one agent. For a second agent create a second bot.

---

## Per-Agent Telegram Linking (Current System)

### Overview

Each agent can be individually linked to Telegram for **two-way messaging**:

### Features

1. **Two-Way Messaging** - Send messages to agent and receive responses
2. **Voice Messages** - Send voice messages, agent transcribes and responds
3. **Agent-Initiated Messages** - Agent can proactively send you messages
4. **Per-Agent Control** - Each agent has independent Telegram configuration

### Architecture

```
Agent A  <->  its own bridge  <->  bot A  <->  your chat
Agent B  <->  its own bridge  <->  bot B  <->  your chat
P2P chat <->  [telegram] manager  <->  main bot (config.ini)
```

### Configuration

#### Step 1: Create the bot and find your id

1. In Telegram write to **@BotFather**, send `/newbot` and keep the token. Do not reuse the token
   of the main `[telegram]` bot.
2. Write to **@userinfobot**: the number it shows is your user id. In a private chat with a bot
   the chat id is the same number.
3. Send `/start` to your new bot. A bot cannot write to you first.

#### Step 2: Link the agent

**In the window:** click the phone button ("Link to Telegram") in the agent's row in the sidebar,
fill in **Bot Token**, **Allowed Chat IDs** and **Your Telegram user ID (owner)**, and click
**Link Agent**.

**On a node without a window:** run this script from `dpc-client/core` while the backend runs,
as the user the backend runs under. It asks for the token without showing it, so the token stays
out of the shell's history.

```python
import asyncio, getpass, sys
from dpc_client_core.cli import Api, dpc_home

async def main(agent_id):
    token = getpass.getpass("Bot token (not shown): ").strip()
    me = input("Your Telegram user id: ").strip()
    async with Api(dpc_home()) as api:
        answer = await api.call("link_agent_telegram", {
            "agent_id": agent_id, "bot_token": token,
            "chat_ids": [me], "owner_user_id": me}, timeout=90)
        print(answer["payload"].get("message"))

asyncio.run(main(*sys.argv[1:]))
```

```bash
uv run python /path/to/link_telegram.py agent_helper_1a2b3c4d
```

The agent's id is the name of its folder in `~/.dpc/agents/`.

#### Step 3: Try it

Write to the bot. No restart is needed. The log says `Telegram bridge started for agent …`.

### Configuration Options

The keys of the agent's row in `_registry.json`. Change them in the dialog or with the command
above; a hand edit is read at the next start of the bridge.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `telegram_enabled` | bool | Yes | Whether the agent's bot runs. Disable in the dialog clears it and keeps every other setting |
| `telegram_bot_token` | string | Yes | Token of the agent's own bot. Stored in clear, so do not share this file |
| `telegram_allowed_chat_ids` | list of strings | Yes | Chats the bot answers in; negative ids are groups |
| `telegram_linked_at` | string | No | When the link was made; written for you |
| `telegram_burst_quiet_seconds` | number | No | How long the chat must stay quiet before messages you sent in a row reach the agent as one request (0 to 300, default 20; 0 sends each message at once). Set in the Telegram configuration dialog as "Join messages sent within (seconds)"; a changed value applies when the dialog is saved |
| `telegram_owner_user_id` | string | No | Your own Telegram user id, digits only (the number @userinfobot shows). Your messages to the bot in a private chat with it count as yours and get the agent's memory (Active Recall and `memory_search`); in a group chat, and from anyone else, they do not. Empty: no Telegram turn gets the memory. Set in the dialog as "Your Telegram user ID (owner)"; Unlink clears it |

### Using the Telegram Bot

#### Sending Messages to Agent

Simply send any text message to the bot. The agent will process it and respond.

Messages you send in a row are gathered into one request (a **burst**): the agent
waits until the chat has been quiet for the agent's pause (20 seconds by default,
set per agent in the Telegram configuration dialog) and answers them together, or
at most three pauses after your first message if you never stop. A photo is always
its own request. With the pause set to 0 each message goes at once, and only
messages that arrive while the agent is busy are still sent together when it is free.

**Examples:**
- "What's the weather forecast?"
- "Check my recent git commits"
- "What files are in the memory directory?"
- "Schedule a task to review code in 5 minutes"

#### Voice Messages

The bot supports voice messages with automatic transcription:

1. Record a voice message in Telegram
2. Send it to the bot
3. The bot transcribes it using Whisper
4. The transcribed text is processed by the agent
5. You receive both the transcription and the agent's response

**Example flow:**
```
User: [Voice message: "Check the status of my git repository"]
Bot: 📝 Transcription: Check the status of my git repository
Bot: I'll check your git repository status...
     [Agent response with git status information]
```

### Agent-Initiated Messages

The agent can proactively send messages using the `send_user_message` tool.

**Example:**
```python
# Agent can use this tool to send messages
await send_user_message(
    message="I found an interesting pattern in the codebase...",
    priority="normal"
)
```

**Priority levels:**
| Priority | Emoji | Use Case |
|----------|-------|----------|
| `urgent` | 🔴 | Critical notifications |
| `high` | 🟠 | Important updates |
| `normal` | 🟡 | Standard messages |
| `low` | 🟢 | Informational messages |

### Troubleshooting

#### Bot Not Responding

1. Look in the log for `same bot token as the main`: the agent needs a bot of its own
2. Look for `missing bot_token or allowed_chat_ids`: the link is not complete
3. Check that the dialog says "Linked and running", not "Linked but disabled"
4. Make sure you sent `/start` to this bot, and that your chat id is in **Allowed Chat IDs**

#### Agent Not Responding to Messages

1. Verify agent is running and not at budget limit
2. Check that `telegram_allowed_chat_ids` holds your chat ID
3. Ensure agent has access to necessary tools
4. Check firewall rules in `~/.dpc/privacy_rules.json`

#### Voice Transcription Not Working

1. Check that transcription is on in the agent's Telegram dialog
2. Ensure a Whisper provider is configured in `~/.dpc/providers.json`
3. Verify the voice provider alias is set in providers config
4. Check service logs for transcription errors

### Security Notes

- Each agent uses its own bot; the main `[telegram]` bot is separate
- Only chat IDs in the agent's `telegram_allowed_chat_ids` can interact with it
- A chat ID says where a message was written, not who wrote it: anyone in an allowed
  group writes under that group's ID. So the agent's memory answers a Telegram turn only
  when every message in it came from `telegram_owner_user_id` in a private chat with the
  bot; with no owner ID set, no Telegram turn gets it
- The same goes for the inline buttons (knowledge vote, shell approval, queue approval):
  they count only when `telegram_owner_user_id` presses them, in any allowed chat; with
  no owner ID set, only a private chat with the presser counts, never a group. Anyone
  else gets an alert and the message stays as it was (Mike's call, 2026-11-08)
- With unified conversation on, only the owner's own turns (from `telegram_owner_user_id`
  in a private chat) join the agent's conversation with the owner; any other Telegram turn
  runs in that chat's own `telegram-<chat_id>` conversation and never sees the owner's
  history. With no owner ID set, every Telegram turn goes there, the owner's too
- A reply CC or a CC chain sends to Telegram goes to the chat the waking message came from
  (recorded on it as `telegram_chat_id`), never to the first allowed chat; with no chat
  recorded nothing is sent (Mike's call, 2026-11-08)
- Each agent must have explicit `telegram_enabled = true`
- Agent can only send to chats in its `telegram_allowed_chat_ids`
- Messages are sent over Telegram's encrypted connection

### Advanced: Multiple Agents

Create one bot per agent and link each as in [Step 2](#step-2-link-the-agent). Your user id and
chat id may be the same for all of them: the bots are what tells the agents apart.

### Comparison: Legacy vs Current System

| Feature | Legacy System | Current System |
|---------|---------------|----------------|
| **Config location** | `config.ini` (global) | `agents/_registry.json` (a row per agent) |
| **Bot** | One bot for all agents | One bot per agent |
| **Scope** | All agents | Per-agent |
| **Granularity** | Global on/off | Per-agent on/off |
| **Two-way messaging** | ✅ Yes | ✅ Yes |
| **Voice messages** | ✅ Yes | ✅ Yes |
| **Agent-initiated messages** | ✅ Yes | ✅ Yes |
| **Multiple chats** | ❌ One for all agents | ✅ Each agent can have own chat |
| **Status** | Functional, no planned removal | Recommended for new agents |

## Related Documentation

- [DPC Agent Guide](DPC_AGENT_GUIDE.md) - General agent usage
- [Telegram Setup Guide](../TELEGRAM_SETUP.md) - Main Telegram bot configuration
- [Configuration](../CONFIGURATION.md) - Full configuration reference
- [CLAUDE.md](../../CLAUDE.md) - Project development guide
