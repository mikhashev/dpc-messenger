# Remote Inference - Share Compute Power with Trusted Peers

**Status:** ✅ MVP Implemented (v0.6.1)
**Feature Type:** Collaborative Computing

## Overview

Remote Inference enables users to **share their AI computational power** with trusted peers over secure P2P connections. A user with a weak device can request AI inference from a peer with a powerful GPU, while keeping all data private within the end-to-end encrypted P2P channel.

This is one of the **dual killer features** of D-PC Messenger, enabling users to pool their computational resources within a trusted network.

## Use Case Example

**Scenario:** Game Dev Team Brainstorming

- **Anna** has a powerful PC with a large AI model (Llama3-70B)
- **Bob** has a laptop with no local AI
- They're both working on a game design document

**With Remote Inference:**
1. Anna enables inference sharing for Bob in her own firewall config (`compute.enabled`,
   Bob's node id in `allow_nodes`, her model's alias in `serving_local`) — the host decides
   what it shares, the requester sets nothing
2. Bob and Anna connect over direct TLS (either may dial; at least one must be reachable
   on 8888/TCP) — peer inference is served over no other connection (ADR-041 D2)
3. Bob asks a complex question about game mechanics
4. Bob selects "Anna" as the compute host in the UI
5. The query runs on Anna's powerful model
6. Bob gets a high-quality response without needing his own GPU

**Result:** Bob contributes his creative knowledge, Anna contributes her computational power. The entire interaction remains private and encrypted.

---

## Architecture

### Protocol Layer

**New Message Types:**
- `REMOTE_INFERENCE_REQUEST` - Request inference from a peer
- `REMOTE_INFERENCE_RESPONSE` - Return inference result or error

**Message Format:**
```json
{
  "command": "REMOTE_INFERENCE_REQUEST",
  "payload": {
    "request_id": "uuid-here",
    "prompt": "What are some creative quest ideas for...",
    "model": "llama3-70b",  // optional
    "provider": "ollama_text"  // optional: the host serves it only if it stands in
                               // the host's own compute.serving_local, and refuses any
                               // other name (ADR-040 D4-0, ADR-041 amendment 2026-09-18);
                               // naming none is served from the first entry
  }
}
```

```json
{
  "command": "REMOTE_INFERENCE_RESPONSE",
  "payload": {
    "request_id": "uuid-here",
    "status": "success",
    "response": "Here are three creative quest ideas..."
  }
}
```

### Firewall Integration

**Inference Sharing Permissions** (`~/.dpc/privacy_rules.json`):
```json
{
  "compute": {
    "enabled": true,
    "allow_groups": ["friends"],
    "allow_nodes": ["dpc-node-alice-123"],
    "allowed_models": ["llama3.1:8b", "llama3-70b"],
    "serving_local": ["ollama_local", "bonsai"]
  }
}
```

**Permission Checks:**
- `can_request_inference(node_id, model, provider)` - Check if peer can request inference.
  An empty `allowed_models` means *all* models, as the UI says; `serving_local` is the opposite —
  empty means nothing is served, and a `provider` naming an alias off that list is refused.
  Every alias on the list is served over P2P (Mike's call, 2026-09-18).
- `get_available_models_for_peer(node_id)` - List models peer can use

### Service Layer

**New Methods in CoreService:**
- `send_ai_query(prompt, compute_host, model, provider)` - Public API for AI queries
- `_request_inference_from_peer(peer_id, prompt, ...)` - Request remote inference
- `_handle_inference_request(peer_id, request_id, ...)` - Handle incoming requests
- `execute_ai_query(...)` - Updated to support compute_host parameter

**Request-Response Pattern:**
- Uses `asyncio.Future` for async request matching
- Tracks pending requests in `_pending_inference_requests` dict
- Timeout for inference operations: 1200 s at every door (below)

### UI Layer

**Compute Host Selector:**
- Dropdown in AI chat shows "Local" + all connected peers
- Only visible in `local_ai` chat mode
- Automatically populates from `peer_info` in node status
- Persists selection across messages
- An agent chat's header shows that chat's own `compute_host` (this node or a peer) read-only; the dropdown does not change it

---

## Configuration

### Enabling Inference Sharing

Edit `~/.dpc/privacy_rules.json` to enable inference sharing:

```json
{
  "_comment": "Firewall access control configuration",
  "compute": {
    "_comment": "Inference sharing settings (Remote Inference)",
    "enabled": true,
    "allow_groups": ["friends", "colleagues"],
    "allow_nodes": ["dpc-node-alice-abc123"],
    "allowed_models": ["llama3.1:8b", "llama3-70b"],
    "_serving_local": "Which provider aliases peers are served from; every one of them is served. Empty = share nothing.",
    "serving_local": ["ollama_local"]
  },
  "node_groups": {
    "friends": ["dpc-node-alice-abc123", "dpc-node-bob-def456"],
    "colleagues": ["dpc-node-charlie-ghi789"]
  }
}
```

### Security Considerations

**Access Control:**
- Inference sharing is **disabled by default**
- Must explicitly enable and specify allowed peers
- Can restrict which models peers can use
- All requests go through firewall permission checks

**Privacy:**
- All prompts are sent over encrypted P2P connections
- No data passes through the Hub
- Compute host only sees the final assembled prompt (not raw context data)

**Resource Management:**
- Inference timeout: **1200 seconds** at all three doors, configurable via
  `[connection] remote_inference_timeout` (UI door), and the `timeout` key of the
  `remote_peer` / `dpc_agent` provider aliases. There was never a single 60 s value:
  the doors were 240 s (UI), 180 s (`dpc_agent`) and 60 s (`remote_peer`), all below the
  host's own 900 s budget — so work that outlived the requester was abandoned while the
  host kept generating and paying for it (ADR-040 D4-0)
- Failed requests return clear error messages
- No automatic retries (user must retry manually), with one exception: a guest agent whose
  host answers `provider_loading` waits and re-asks every 10 s, up to 120 s in all
  (`PEER_LOADING_RETRY_EVERY_S`, `PEER_LOADING_WAIT_CAP_S` in `dpc_agent/llm_adapter.py`)

---

## Usage

### From the UI

1. **Enable Inference Sharing** (Host Side):
   - Edit `~/.dpc/privacy_rules.json`
   - Set the `"compute"` section: `enabled`, then `allow_nodes` (or `allow_groups`) with
     the requester's node id, then `serving_local` with the aliases to share
   - Restart the client

2. **Connect to Peer**:
   - Use Direct TLS (`dpc://host:8888?node_id=...`), dialled from either side. A peer
     reached over WebRTC, a relay, hole punching or gossip is connected but **not served**:
     the host refuses it with `identity_unproved` (ADR-041 D2)
   - Ensure peer appears in "Connected Peers" list

3. **Select Compute Host**:
   - Click on "🤖 Local AI Assistant" chat
   - Use dropdown: "🖥️ Compute Host"
   - Select peer from list

4. **Send Query**:
   - Type your question
   - Press Enter or click "Send"
   - Query runs on selected peer's hardware

### What a guest sees before it calls

A peer's menu row (`PROVIDERS_RESPONSE`, [DPTP §3.5](../specs/dptp_v1.md)) carries the
host's `tariff` and `settings` beside the capabilities, and the Text dropdown shows them
for a `remote:` alias: one summary line — `<alias> · <price> · ctx <n> · effort <default>`
— that opens into a panel. Both fields are read fail-closed, the way the wire writes them.

**The price has three states, and the first two are not the same thing:**

| On the row | The guest reads | Why |
|---|---|---|
| no `tariff` key | "no price declared (a gift)" | The host declared nothing. The word *free* is never used here — it would report a decision the host never made |
| `free: true`, or rates of `0` | "free for you" | A declared zero is a price somebody chose, for this recipient (`free_nodes` / `free_groups`) |
| rates > 0 | "₽20 / ₽60 per 1M tokens in / out, from 2026-09-01" | The rate the receipt will carry, formatted for the reader's locale from the ISO 4217 code — a code `Intl` refuses is printed as the bare code, never as a guessed symbol |

A `unit` other than `per_1m_tokens` is shown as raw numbers and priced at nothing: §3.5
says a receiver that does not know the word must not price the row, and this one does not
guess a scale.

**The settings block** is titled "Runs at the host's settings" and lists `temperature`,
`top_p`, `top_k`, `max_output_tokens`, `variant`, then `context_window` and
`reasoning_default`. A key the host did not state reads **"not stated by the host"** —
never "default" or "none", because a vendor default the host never chose still applies at
the vendor. The host's settings are what the guest gets; the one dial the guest owns is
the header's Reasoning control: the host's own level is only the default.

The reading itself is `dpc-client/ui/src/lib/components/peerMenu.ts` (`priceLine`,
`settingsLines`, `menuSummary`), with no DOM in it, and the panel is in
`ProviderSelector.svelte`.

### From Python API

```python
# Local inference
result = await core_service.send_ai_query(
    prompt="What is the capital of France?"
)

# Remote inference
result = await core_service.send_ai_query(
    prompt="Generate three creative quest ideas...",
    compute_host="dpc-node-alice-abc123",
    model="llama3-70b"
)
```

---

## Error Handling

**Common Errors:**

1. **Access Denied**
   - Error: "Access denied: You are not authorized to request inference"
   - Solution: Host must add your node_id to `allow_nodes` or `allow_groups`

2. **Peer Not Connected**
   - Error: "Peer dpc-node-xxx is not connected"
   - Solution: Establish P2P connection first

3. **Timeout**
   - Error: "Inference request to <peer> timed out after 1200.0s"
   - Solution: Check if peer's AI model is running and responsive

4. **Model Not Available**
   - Error: "Model 'llama3-70b' not found"
   - Solution: Peer must have the specified model installed

5. **Connection Not Proved**
   - Error: "This node serves peer inference only over a connection whose key is
     proved..." (refusal code `identity_unproved`)
   - Solution: Reconnect over Direct TLS (`dpc://host:8888?node_id=...`); WebRTC, relay and
     gossip are never served (ADR-041 D2)

---

## Performance

**Latency:**
- Direct TLS (LAN): ~50-200ms overhead
- Direct TLS (Internet, through a port forward, a public IPv6 address or an overlay
  network such as Tailscale): depends on the route
- Inference time: Depends on model and prompt complexity

**Bandwidth:**
- Request: ~1-10 KB (prompt + metadata)
- Response: ~1-50 KB (depends on response length)

**Comparison:**
- **Local inference**: 0ms network overhead
- **Remote inference**: Small network overhead, but access to powerful models
- **Cloud API**: Higher cost, privacy concerns, vendor lock-in

---

## Implementation Status

### ✅ Completed (v0.6.1)

- [x] Protocol message types (`REMOTE_INFERENCE_REQUEST/RESPONSE`)
- [x] Firewall compute permissions (`[compute]` section)
- [x] Service layer handlers and request/response matching
- [x] Public API (`send_ai_query`, `execute_ai_query`)
- [x] UI compute host dropdown selector
- [x] Error handling and timeout management

### 🔲 Future Enhancements (v0.7+)

- [ ] Hub-advertised compute resources (model discovery)
- [ ] Model capability negotiation (which models peer has)
- [ ] Streaming responses (for long-form generation)
- [ ] Usage tracking and rate limiting
- [ ] Cost-sharing mechanisms (for commercial deployments)
- [ ] Multi-hop inference (chain multiple peers)
- [ ] Inference result caching

### ⚠️ Current Limitation: the chat UI does not ask for the stream the wire can carry

DPTP v1.7 carries a stream: a request that sets `stream: true` is answered with
REMOTE_INFERENCE_CHUNK frames as the host makes the answer, terminated by the
REMOTE_INFERENCE_RESPONSE that still holds the whole text and every count (spec §3.4).
The gateway's peer route (`remote:<node>:<alias>`) uses it. **The chat UI path does
not**: it calls `_request_inference_from_peer` with no chunk callback, so nothing is
asked for and nothing is sent. That means, on that path:

- The requestor waits for the full response before displaying it
- Long-running queries (e.g., thinking models like GLM-4.7) may take several minutes
- Users see a loading indicator instead of real-time token streaming

**What is left to do:** hand `_request_inference_from_peer` an `on_chunk` from the UI
door and forward each delta over the local WebSocket API as the chat already forwards a
local model's chunks. Nothing in the protocol or the host is missing.

**Workaround:** the default is now 1200 s on every door, which is the host's own budget plus
overhead; a shorter one can still be set per alias via `timeout`. (The former advice — «up to
600 seconds» — described a ceiling that no longer exists.)

---

## Testing

### Manual Testing

**Test 1: Basic Remote Inference**
```bash
# Terminal 1: Start Host (powerful PC)
cd dpc-client/core
# Edit ~/.dpc/privacy_rules.json to enable inference sharing
uv run python run_service.py

# Terminal 2: Start Requestor (weak laptop)
cd dpc-client/core
uv run python run_service.py

# UI:
# 1. Connect both clients to each other over Direct TLS (dpc://host:8888?node_id=...)
# 2. In requestor's UI, select host from compute dropdown
# 3. Send a query - should run on host's hardware
```

**Test 2: Access Denied**
```json
// Host: Disable inference sharing in ~/.dpc/privacy_rules.json
{
  "compute": {
    "enabled": false
  }
}

// Requestor: Try to request inference
// Expected: Error "Access denied: You are not authorized..."
```

**Test 3: Timeout Handling**
```bash
# Host: Stop LLM service (e.g., stop Ollama)
# Requestor: Try to request inference
# Expected: Error "Inference request to <peer> timed out after 1200.0s"
```

### Automated Testing

```bash
# Run remote inference tests
cd dpc-client/core
uv run pytest tests/test_remote_inference.py -v
```

---

## Troubleshooting

### "Access denied" errors

**Check firewall config on host:**
```bash
cat ~/.dpc/privacy_rules.json
# Ensure "compute" section exists and enabled = true
# Ensure requestor is in allow_nodes or allow_groups
```

### Requests timeout

**Check host's LLM service:**
```bash
# For Ollama:
ollama list  # List available models
ollama serve  # Ensure service is running
```

### Peer not in dropdown

**Check P2P connection:**
- Verify peer appears in "Connected Peers" sidebar
- Check connection type: it must be Direct TLS. A peer connected over WebRTC, relay or
  gossip is refused by the host with `identity_unproved` (ADR-041 D2); reconnect it
  directly with its `dpc://` URI
- Try reconnecting if connection was dropped

---

## Security Best Practices

1. **Only enable inference sharing for trusted peers**
   - Remote inference exposes your GPU/CPU to peer's prompts
   - Use `allow_nodes` or tight `allow_groups` restrictions

2. **Monitor resource usage**
   - Check CPU/GPU usage when providing compute to peers
   - Set up resource limits at OS level if needed

3. **Review allowed models**
   - Restrict expensive models to close collaborators
   - Use `allowed_models` to limit which models peers can access

4. **Regular firewall audits**
   - Review `privacy_rules.json` periodically
   - Remove nodes that are no longer trusted

---

## Feedback

External pull requests are not being accepted yet — see the root
[README](../README.md) §Community & Support, which is the one place that states
the project's position. What is welcome:

- **Feature requests:** [GitHub Issues](https://github.com/mikhashev/dpc-messenger/issues)
- **Bug reports:** [GitHub Issues](https://github.com/mikhashev/dpc-messenger/issues) — include logs from both host and requestor

---

## References

- **Firewall Guide:** [CONFIGURATION.md](./CONFIGURATION.md) - Complete firewall configuration
- **Protocol Spec:** [specs/dptp_v1.md](../specs/dptp_v1.md) - Message protocol details
- **Architecture:** [README_WEBRTC_INTEGRATION.md](./README_WEBRTC_INTEGRATION.md) - P2P architecture

---

**Made with ❤️ by the D-PC Community**

*Remote Inference: Your friend's GPU is your GPU (with permission).*
