# DPTP Specification: D-PC Transfer Protocol v1.30

**Version:** 1.30
**Status:** Draft / PoC
**Date:** December 2026
**License:** CC0 1.0 Universal (Public Domain)

## 1. Overview

The **D-PC Transfer Protocol (DPTP)** is a binary-framed, JSON-based messaging protocol designed for peer-to-peer communication in the D-PC Messenger ecosystem. DPTP enables secure, direct exchange of text messages, personal context data, and AI computation requests between cryptographically-identified nodes.

### Design Principles

- **Simplicity**: 10-byte fixed header + JSON payload
- **Extensibility**: JSON allows arbitrary message types and fields
- **Security**: Designed to run over TLS (Direct) or DTLS (WebRTC)
- **Asynchronous**: Built for async I/O with asyncio StreamReader/StreamWriter

### Transport Layers

DPTP messages are transmitted over three encrypted transport mechanisms, part of a 6-tier connection fallback architecture:

1. **Direct TLS** - TCP connections secured with TLS 1.2+
   - **IPv6 Direct**: Internet-wide (40%+ networks, no NAT required)
   - **IPv4 Direct**: Internet-wide with port-forwarding, or local network
   - Uses X.509 certificates for node identity
   - Lowest latency when direct connectivity available

2. **WebRTC Data Channels** - Encrypted with DTLS
   - Hub-assisted NAT traversal via STUN/TURN
   - Internet-wide connections across firewalls
   - Hub provides signaling only (no message routing)

3. **UDP DTLS** - DTLS 1.2 over UDP (v0.10.1+)
   - DHT-coordinated hole punching (no Hub required)
   - 60-70% NAT success rate for cone NAT
   - Volunteer relay fallback for 100% coverage
   - Gossip store-and-forward for disaster scenarios

**Note:** Higher-level connection strategies (relay, gossip) use these base transports for message delivery.

## 2. Message Format

### Binary Frame Structure

All DPTP messages follow a fixed binary framing format:

```
┌──────────────────┬────────────────────────┐
│   10-byte ASCII  │   JSON Payload (UTF-8) │
│   Length Header  │   Variable Length      │
└──────────────────┴────────────────────────┘
```

### Header Format

- **Length**: 10 bytes, ASCII-encoded decimal number
- **Format**: Zero-padded, e.g., `0000000156` for 156-byte payload
- **Encoding**: ASCII (bytes 48-57, characters '0'-'9')

### Payload Format

- **Encoding**: UTF-8 JSON
- **Structure**: Object with `command` or `status` field
- **Maximum Size**: 67 108 864 bytes (64 MiB) per payload — `MAX_FRAME_BYTES` in `dpc_protocol/protocol.py` (v1.7). A header declaring more is refused before any of the payload is read: the receiver logs the declared length and the cap, and closes the connection. A sender refuses to frame a larger payload at all, raising at the origin rather than failing silently at the far end. The cap must clear a whole conversation history in one `CHAT_HISTORY_RESPONSE` (3 885 616 bytes at the largest measured) and a base64-encoded image at `vision.max_image_size_mb`; the measurements behind the number are kept beside the constant, and the two move together. Before the far end has proved its key the cap is 65 536 bytes (64 KiB) — `MAX_HELLO_FRAME_BYTES`, beside the other: the direct-TLS `HELLO_CHALLENGE`, `HELLO` and `HELLO_ACK` are read under it, and refused the same way. A `HELLO` measured 1 675 bytes framed (v1.11); after `HELLO_ACK` the 64 MiB cap applies. The optional `local_addresses` of §3.1 (v1.12) adds at most 119 bytes to a `HELLO` or `HELLO_ACK`

### Example Wire Format

For a HELLO message:
```json
{"command":"HELLO","payload":{"node_id":"dpc-node-[32 hex characters]","name":"Alice"}}
```

Wire representation (example):
```
0000000088{"command":"HELLO","payload":{"node_id":"dpc-node-[32 hex characters]","name":"Alice"}}
```

## 3. Message Types

### 3.1 Connection Establishment

#### HELLO

Identifies the remote peer. What is sent, and how it is answered, differs by tier:

- **Direct TLS** (IPv4/IPv6, `p2p_manager.py`): the listener sends **HELLO_CHALLENGE**
  first; the dialling side answers with an authenticated HELLO that proves it holds the
  private key behind the `node_id` it claims, for this listener; the listener answers
  **HELLO_ACK**. Only the dialler sends HELLO here. The connection is not used for
  anything else before this three-message exchange completes. TLS proves the listener to
  the dialler (its certificate's CN and key hash are checked against the dialled
  `node_id`); the dialler presents no TLS client certificate, so the HELLO signature is
  its only proof.
- **Hub WebRTC**: identity is already established through Hub signalling before the data
  channel opens, so HELLO here is a lighter, unauthenticated, post-connection message
  carrying only `node_id` and `name` — a display-name exchange, read by the router's
  `HelloHandler` (`message_handlers/hello_handler.py`), which reads `name` only. No
  challenge, no certificate, no HELLO_ACK.
- Volunteer relay and gossip store-and-forward carry no HELLO of their own; whatever
  identity a relayed or gossiped frame claims was established by the tier that opened
  the underlying connection, not re-proved per message.

**HELLO_CHALLENGE** (direct TLS only, sent by the listener before it reads a HELLO):
```json
{
  "command": "HELLO_CHALLENGE",
  "payload": {
    "nonce": "base64-encoded 32 random bytes",
    "hello_preimage_version": "dptp-hello-v1"
  }
}
```
- `nonce` (string, required): Base64-encoded random challenge of exactly 32 bytes
  (`HELLO_NONCE_BYTES`, `p2p_manager.py`). A dialler refuses a challenge whose nonce is
  not valid base64 or does not decode to exactly 32 bytes, and sends no HELLO.
- `hello_preimage_version` (string, required, v1.11): `dptp-hello-v1`
  (`HELLO_PREIMAGE_VERSION`), the preimage the dialler is to sign. A dialler refuses a
  challenge without it ("peer may be running an outdated version") and signs nothing.

**The HELLO preimage** (`dpc_protocol/message_signing.py`, `hello_preimage`), in the §4.1
encoding — length-prefixed UTF-8 fields in this fixed order:

| # | Field |
|---|---|
| 1 | `dptp-hello-v1` (constant `HELLO_PREIMAGE_VERSION`) |
| 2 | the challenge `nonce`, base64 (standard alphabet, padded, as on the wire) |
| 3 | the listener's `node_id`: for the dialler, the id it dialled and the TLS certificate proved; for the listener, its own |
| 4 | the dialler's `node_id`, the one HELLO claims |

`hello_content_hash = SHA256(preimage)` as lowercase hex, and `hello_signature` is
`RSA-PSS(SHA256, MGF1-SHA256, MAX_LENGTH salt)` over that hex string's ASCII bytes,
base64-encoded — the same signing call as §4.1 (`CommitSigner.sign_commit`). The dialler
never signs the nonce itself: the nonce is the listener's choice, and the key that signs
HELLO also signs messages, votes, gossip and knowledge commits. The version tag keeps a
HELLO hash from equalling any of theirs, and the two node ids keep a signature made for
one listener from verifying at another, so a node the dialler reached cannot pass a third
node's nonce through and present the dialler's HELLO there.

**Format (direct TLS — answering a HELLO_CHALLENGE):**
```json
{
  "command": "HELLO",
  "payload": {
    "node_id": "dpc-node-[32 hex characters]",
    "name": "Alice",
    "cert_pem": "-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n",
    "hello_preimage_version": "dptp-hello-v1",
    "hello_signature": "base64-encoded RSA-PSS signature over hello_content_hash",
    "local_addresses": ["192.168.1.10:8888"],
    "link_ping": 1,
    "file_bundles": 1,
    "version": "0.32.0",
    "commit": "[40 hex characters]",
    "modified": false
  }
}
```

**Format (Hub WebRTC / relay — no preceding challenge):**
```json
{
  "command": "HELLO",
  "payload": {
    "node_id": "dpc-node-[32 hex characters]",
    "name": "Alice",  // Optional display name
    "file_bundles": 1,
    "reply_expected": true  // Set by relay/UDP diallers so the callee answers once
  }
}
```

**Fields:**
- `node_id` (string, required): Cryptographic node identifier (format: `dpc-node-[32 hex characters]`)
- `name` (string, optional): Human-readable display name
- `cert_pem` (string, required on direct TLS): PEM-encoded X.509 certificate for `node_id`.
- `hello_preimage_version` (string, required on direct TLS, v1.11): `dptp-hello-v1`.
- `hello_signature` (string, required on direct TLS, v1.11): the signature over
  `hello_content_hash` described above, made with the private key behind `cert_pem`.
  Replaces v1.10's `nonce_signature`, which is no longer sent or read.
- `local_addresses` (array of strings, optional, v1.12): the dialler's own LAN addresses;
  see **local_addresses** below.
- `link_ping` (integer, optional, v1.13): `1` — the dialler answers LINK_PING; see
  **LINK_PING and LINK_PONG** below.
- `file_bundles` (integer, optional, v1.22): `1` — sent on direct TLS, WebRTC, and
  relay/UDP `HELLO` connections (reset on each new handshake/reconnect): the peer handles
  multi-attachment `FILE_OFFER` bundles (`bundle_message_id`, `attachment_index`,
  `attachment_count`), so group offers keep `message_id` and signed `file_description` on
  `attachment_index >= 1`.
- `reply_expected` (boolean, optional, v1.22): when `true` on a post-connect relay/UDP `HELLO`,
  the receiver replies once with its own `HELLO` (omitting `reply_expected`) so capability discovery
  is symmetric for both dialler and callee.
- `version`, `commit`, `modified` (optional, v1.26, direct TLS only): the code the dialler says
  it runs; see **version, commit and modified** below.

A direct-TLS HELLO lacking `cert_pem`, `hello_signature` or `hello_preimage_version`
`dptp-hello-v1` is rejected — "sent HELLO without cert_pem, hello_signature or
hello_preimage_version 'dptp-hello-v1' — rejecting (peer may be running an outdated
version)" (`p2p_manager.py`, `_handle_direct_connection`). A HELLO carrying only the
v1.10 `nonce_signature` is refused the same way: there is no fallback in either
direction, because a fallback to the raw-nonce signature hands the relay back. The
listener's `_verify_hello_identity` then checks three things before accepting the
connection: the certificate's CN matches `node_id`; the certificate's public key hashes
to `node_id` (`generate_node_id`); `hello_signature` verifies against the certificate's
public key over the HELLO preimage rebuilt with the listener's own `node_id` as field 3
and the claimed `node_id` as field 4. Any failure closes the connection.

**HELLO_ACK** (direct TLS only — top-level frame, no `payload` wrapper):
```json
{
  "command": "HELLO_ACK",
  "status": "OK",
  "name": "Bob",
  "node_id": "dpc-node-[32 hex characters]",
  "local_addresses": ["10.1.2.3:9001", "192.168.1.20:9001"],
  "link_ping": 1,
  "file_bundles": 1,
  "version": "0.32.0",
  "commit": "[40 hex characters]",
  "modified": false
}
```
- `status` (string, required): `"OK"`
- `name` (string, optional): The listener's own display name
- `node_id` (string, required): The listener's own `node_id`. The dialling side checks it
  against the `node_id` it dialled; a mismatch is treated as a possible MITM and the
  connection is dropped.
- `local_addresses` (array of strings, optional, v1.12): the listener's own LAN
  addresses; see below.
- `link_ping` (integer, optional, v1.13): `1` — the listener answers LINK_PING; see
  **LINK_PING and LINK_PONG** below.
- `file_bundles` (integer, optional, v1.22): `1` — the listener understands multi-attachment
  `FILE_OFFER` bundles (`bundle_message_id`, `attachment_index`, `attachment_count`).
- `version`, `commit`, `modified` (optional, v1.26): the code the listener says it runs; see
  **version, commit and modified** below.

**local_addresses** (direct TLS, HELLO from the dialler and HELLO_ACK from the listener,
v1.12). The sender's own addresses on its local networks, as `"ip:port"` strings — the
format of `IPv4Info.local` in `models/peer_endpoint.py` — with the port its P2P listener
is bound to: private IPv4 only (RFC 1918: 10/8, 172.16/12, 192.168/16), at most 4, in the
sender's order of preference (`own_addresses.lan_addresses`: interfaces that are up, have
a link-layer address and are not tunnels or virtual adapters by name; 192.168/16, then
172.16/12, then 10/8, the default route's address first within its range). A node not
listening sends an empty list. The field is sent only to a peer the sender already knows —
one in a group with it, or one it has dialled successfully before (an address with
direction `out` in its peer cache; an entry written only by inbound connections does not
count), judged on the proven `node_id` before this handshake updates the cache — and is
left out for any other node.

- **Receiver.** The field is ignored when it is not a list (logged at DEBUG). Of a list,
  the first 4 entries are read; an entry is dropped unless it is a string `ip:port` with a
  dotted-decimal RFC 1918 IPv4 address and a decimal port of 1–65535, and dropped when the
  address is one of the receiver's own or repeats an earlier entry. Drops are logged at
  DEBUG by count, never by address. The checked list is kept per peer
  (`peer_cache.json`, `metadata.local_addresses`) and **replaced, not merged**, on every
  HELLO or HELLO_ACK from that peer that carries the field; an empty list clears it, and a
  frame without the field leaves it as it was. It is read only after the identity checks
  of the handshake have passed.
- **An advertised address becomes known only after it answers.** It is never written into
  the peer cache's `addresses`, which means "every address a direct connection worked on".
  A dial from the cache tries the advertised addresses first, each with a budget of 2 s
  (`ADVERTISED_ADDRESS_DIAL_TIMEOUT_S`, `peer_cache.py`: a host on the same LAN answers
  in milliseconds or refuses at once), skipping one whose `ip:port` is already in
  `addresses`, then the answered addresses as before; an address of either kind that answers
  a connect in the subnet of one of the dialler's own interfaces goes before all of them, a
  cable's before Wi-Fi's, and is dialled from that interface's own address
  (`own_addresses.answering_first`). A candidate that answers is recorded
  into `addresses` by the dial's own success path, with direction `out`.
- **The field is unsigned.** It is a hint about where to dial, not a claim of identity:
  every dial over it is a full direct-TLS handshake that proves the peer by its
  certificate and HELLO_ACK `node_id`, so a false address costs at most a few failed
  2-second dials and can never bind an address to the wrong node.
- **Older nodes.** There is no version field on the wire. A v1.11 node ignores the key:
  its listener reads only the named HELLO payload keys (`node_id`, `name`, `cert_pem`,
  `hello_preimage_version`, `hello_signature`) and its dialler only `status`, `node_id`
  and `name` of HELLO_ACK (`p2p_manager.py`, `_handle_direct_connection` and
  `connect_directly`, by `dict.get`). A v1.12 node handles a frame without the field as
  before and stores nothing.

**version, commit and modified** (direct TLS, HELLO from the dialler and HELLO_ACK from the
listener, v1.26). Which code the sender runs, so that a person sees which of two nodes was not
updated.

- `version` (string): the release, 1–32 characters of letters, digits, `.`, `+`, `-`, starting
  with a letter or a digit.
- `commit` (string): the full git commit, 40 or 64 lowercase hex characters; left out when the
  sender does not run from a git checkout. It is needed beside `version`, which every commit
  between two releases shares.
- `modified` (boolean): the backend's own files had uncommitted changes. Sent only with `commit`.
- **Read once, when the process starts**: files updated under a running process do not change
  what it runs.
- **The sender's own word.** Outside the HELLO preimage and proved by nothing: a changed node can
  send any value. A receiver shows it as stated by the peer and allows or refuses nothing by it.
- **Only to a node the sender's rules name** (`privacy_rules.json`: a node group, an allow list, or
  an `allow` of its own), judged on the proven `node_id`. Any node may connect,
  and an old version tells a stranger which holes are still open.
- **Receiver.** A value of another shape is dropped, and `modified` without a usable `commit` too.
  What is left is kept with the connection and ends with it.

**Response:** Hub WebRTC — none, fire-and-forget. Direct TLS — HELLO_CHALLENGE precedes
HELLO and HELLO_ACK follows it; the connection is not usable before HELLO_ACK.

#### LINK_PING and LINK_PONG

Direct TLS only, v1.13: an answer that crosses TLS end to end, so a node learns that a
link is dead when the kernel does not (a VPN or middlebox can keep the TCP side answered
after the far end is gone).

```json
{"command": "LINK_PING", "payload": {"sent_at": 51234.5}}
{"command": "LINK_PONG", "payload": {"sent_at": 51234.5}}
```
- `sent_at` (number): the pinging node's own monotonic clock. The answer echoes the
  ping's `payload` unchanged; the pinging node reads it only to log the round trip at
  DEBUG.

- **Capability.** A node that answers LINK_PING says so with `link_ping: 1` in its HELLO
  payload (dialler) or HELLO_ACK (listener). A receiver treats an integer of 1 or more as
  the capability and anything else, the key's absence included, as none. The key is
  outside the HELLO preimage, like `local_addresses`.
- **Any frame counts.** The silence clock is the time since the last bytes read from the
  connection: it is reset by every frame, a LINK_PONG no more than the rest, and while a
  frame arrives by every slice of up to 64 KiB of it, so a large frame on a slow link is
  not taken for silence. A busy link carries no LINK_PING at all.
- **Sender.** Both ends run the same clock, whoever dialled, and only for a peer that
  advertised the capability. After a third of `[connection] link_silence_timeout`
  (default 90 s, so 30 s) with nothing from the peer, a LINK_PING goes out, and again
  after each further third. At the threshold the node logs one WARNING —
  `No frame from peer <node_id> for <s>s (threshold <t>s) — ending the connection` — and
  one INFO line naming the path (both socket ends, who dialled, when the last frame came,
  whether the peer's address is one of the node's own, whether the local address is still
  on an interface), then aborts the connection. The disconnect that follows is the one
  any lost link takes; the dialler redials as after any loss.
- **Receiver.** A LINK_PING is answered with a LINK_PONG at once, by the connection's
  reader before anything is routed; neither command is handed to the message router.
  A write that does not drain within a third of the threshold is abandoned, never awaited
  further.
- **Older nodes.** A v1.12 node sends no `link_ping`, so a v1.13 node never pings it and
  never ends its link for silence — TCP keepalive stays its only check. A LINK_PING that
  reached a v1.12 node anyway would be logged as an unknown command and ignored, the link
  kept (§7, Extensions).

---

### 3.2 Text Messaging

#### SEND_TEXT

Sends a text message to the peer.

**Format:**
```json
{
  "command": "SEND_TEXT",
  "payload": {
    "text": "Hello, how are you?"
  }
}
```

**Fields:**
- `text` (string, required): Message content

**Response:** None (fire-and-forget)

---

### 3.3 Context Sharing

#### REQUEST_CONTEXT

Requests the peer's personal context data (subject to firewall rules).

**Format:**
```json
{
  "command": "REQUEST_CONTEXT",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "query": "what GPU do you have",
    "requestor_id": "dpc-node-alice-123"
  }
}
```

**Fields:**
- `request_id` (string, required): Correlates the response to this request; the requester
  resolves a pending future by it (`context_coordinator.py`, `request_context`)
- `query` (string, optional): Free-text query the receiver's firewall may use when
  filtering what it shares
- `requestor_id` (string, sent, read by nothing): The requester's own `node_id`. Sent on
  every REQUEST_CONTEXT but not consulted by the handler or the firewall — the
  transport-level sender identity is what is actually used to filter and to reply.

**Response:** CONTEXT_RESPONSE message

---

#### CONTEXT_RESPONSE

Sends personal context data in response to REQUEST_CONTEXT or proactively.

**Format:**
```json
{
  "command": "CONTEXT_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "context": {
      "profile": {
        "name": "Alice",
        "description": "AI researcher",
        "values": ["privacy", "transparency"]
      },
      "knowledge": {
        "topics": [...]
      }
    },
    "query": "what GPU do you have"
  }
}
```

**Fields:**
- `request_id` (string, required): Echoes the request's `request_id`; the requester
  resolves its pending future by this value
- `context` (object, required): Filtered personal context (structure defined by Personal
  Context Model v2.0) — carried under `context`, **not** sent as the payload itself
- `query` (string, optional): Echoes the request's `query`

**Note:** The actual data sent is filtered by the sender's firewall rules (see `~/.dpc/privacy_rules.json`). A payload shaped like the context itself (as shown in earlier revisions of this document) is not what ships: the context is wrapped under `context`, and a peer sending the unwrapped shape fails deserialisation on receipt (`PersonalContext.from_dict` raises on `None`).

---

### 3.4 Remote AI Inference

#### REMOTE_INFERENCE_REQUEST

Requests the peer to execute an AI inference query using their local compute resources.

**Format:**
```json
{
  "command": "REMOTE_INFERENCE_REQUEST",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "prompt": "What is the capital of France?",
    "model": "llama3.1:70b",  // Optional
    "provider": "ollama",     // Optional
    "images": [               // Optional: vision queries (v0.12.0+)
      {
        "base64": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg...",
        "mime_type": "image/png"
      }
    ],
    "reasoning_effort": "low", // Optional: how deeply the guest wants the model to think (v1.7+)
    "messages": [              // Optional: the conversation un-flattened (v1.7+)
      {"role": "user", "content": "What is the capital of France?"}
    ],
    "system": "Answer in one sentence.", // Optional (v1.7+)
    "tools": [                 // Optional: Anthropic tool definitions (v1.7+)
      {"name": "get_weather", "description": "Current weather for a city",
       "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}
    ],
    "stream": false,           // Optional: ask for REMOTE_INFERENCE_CHUNK frames (v1.7+)
    "max_tokens": 16384        // Optional: the longest answer the guest wants (v1.14+)
  }
}
```

**Fields:**
- `request_id` (string, required): UUID for request/response correlation. The requester
  mints it, or passes on the id a door in front of the wire has already shown its own
  client — the gateway's peer route does that, so the id an HTTP client reads on its
  first streamed event is the id both nodes' usage rows are joined on. The requester
  chooses the key the host's own row is written under, so the host refuses an id it is
  already serving for that peer (`invalid_value`), before the call and with no row:
  two calls under one id would cross their chunk streams and collapse two rows into
  one. The id is the peer's again as soon as its answer has been sent, and two peers
  may use the same id at the same time — the pair (peer, id) is what must be unique
- `prompt` (string, required): AI query text
- `model` (string, optional): Specific model to use
- `provider` (string, optional): AI provider (ollama, openai, anthropic)
- `images` (array, optional): Image objects for vision queries (v0.12.0+). Peer must support vision (`supports_vision: true` in PROVIDERS_RESPONSE). Reduced to exactly two fields before it travels (`_image_for_the_wire`, `dpc_protocol/protocol.py`) — a `path` field on the sender's side never reaches the wire, deliberately: it names a location on the sender's own filesystem, unreachable and possibly misleading on the receiver's. The field travels beside the prompt and reaches the host's vision entry point, which takes no tools, so a request carrying it **and** `tools` is refused with the error response (`tools_unsupported`) rather than answered without the tools; images beside tools travel as `image` blocks in `messages` instead.
  - `base64` (string, required): Base64-encoded image data (data URL format)
  - `mime_type` (string, required): MIME type (e.g., image/png, image/jpeg)
- `reasoning_effort` (string, optional, v1.7+): How deeply the guest wants the model to think, one word of the shared scale `off`, `low`, `medium`, `high`, `max`, or one of the words the host's own model named for that alias (`reasoning_words` in PROVIDERS_RESPONSE). A request, not an instruction: the host may lower it to what it is willing to spend, and answers with the word it served in `served_effort`. Absent means the guest did not choose, and the host answers at its own default — which is not the same as `off`, and which `served_effort` names. A word the alias has no rung for is not guessed at and not served silently: the host answers with the error response, listing the words that alias accepts, before it runs anything.
- `messages` (array, optional, v1.7+): The conversation un-flattened, one object per turn: `role` (`user` or `assistant`) and `content`, a string or a list of content blocks in the Anthropic shape. This is what lets a guest have a conversation rather than a single prompt, and it is the only field a host can call tools from. **`prompt` stays required beside it** and carries the same turns flattened by the sender, so a host that has never heard of this field answers the guest anyway — the compatibility rule of the whole v1.7 request half. A sender therefore renders `prompt` from `messages` and `system` and from nothing else; the two must say the same thing, pictures aside, since a prompt carries none.
  A user turn may hold `image` blocks — `{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}`, at their place among the turn's other blocks — and a `tool_result` block may hold them in its own `content`. This is how images travel beside `tools`: in the turns, where the host's tools path reads each picture in the turn it was sent in. A guest sends image blocks beside `tools` only to an alias whose menu row says `serves_images_with_tools: true` (§3.5), and sends no `images` field with them. A host serves them with the tools only where its serving alias has the path that carries both — the same predicate that sets that field on its row — and otherwise answers with the error response (`tools_unsupported`), running nothing. An older host has no such gate and may drop the pictures without a word, which is why a guest reads the field's absence as no. Without `tools`, a sender carries a user turn's images on `images` and leaves those blocks out of `messages`, as before.
- `system` (string or array, optional, v1.7+): The system prompt that goes with `messages`; a string or a list of content blocks. Meaningless without `messages`, and already folded into `prompt` by the sender.
- `tools` (array, optional, v1.7+): Anthropic tool definitions — `name`, `description`, `input_schema` — the model may call. Any calls it makes come back in the response's `tool_calls`; the guest runs them and sends the next request with the results in `messages`. A host whose serving alias has no native tool-calling path answers with the error response rather than answering without the tools: a text answer to a request that asked for tools breaks the caller's loop. `supports_tools` in PROVIDERS_RESPONSE (§3.5) lets a guest see that before it spends a round trip; the host's refusal here is the gate.
- `stream` (boolean, optional, v1.7+, default false): Whether the host should send REMOTE_INFERENCE_CHUNK frames as the answer is made. A host that does not know the field sends none, and the guest receives the whole answer in the response, as it always did.
- `max_tokens` (integer, optional, v1.14+): The longest answer the guest wants, in tokens, reasoning included where the host's provider counts it inside the answer. A request, not an instruction, like `reasoning_effort`: the host lowers it to the ceiling its menu row states for the serving alias (`settings.max_output_tokens`, §3.5) and never serves more than that. Absent means the guest did not choose, and the host answers at its own ceiling, as before the field. Where the row states no ceiling the host sends nothing to its provider and answers at the alias's own; a guest that needs the number reads the row before it calls. The host applies it where the call takes its prompt door — a request carrying no `messages`, or carrying `images` — and a request with `messages` is served at the alias's ceiling. A value that is not a positive whole number is answered with the error response (`invalid_value`) before anything runs. How long the guest waits for the answer is its own and does not travel.

Fields a receiver does not recognise are ignored, never refused: a newer guest must still be answered by an older host.

**Response:** REMOTE_INFERENCE_RESPONSE message, preceded by zero or more REMOTE_INFERENCE_CHUNK messages when `stream` was true

**Security:** Peer may reject request based on firewall rules (`privacy_rules.json` → `compute.enabled`). Peer inference is served only over a connection whose key is proved — direct TLS; other tiers (WebRTC, relay, gossip) receive the error response (ADR-041 D2), because on those the requester's `node_id` is asserted by the signalling path rather than proved by the transport, and it is the name the firewall, the usage row and any quota key on.

---

#### REMOTE_INFERENCE_CHUNK

Carries one piece of an answer that is still being made (v1.7+). Sent only when the request asked for `stream: true`, and only after every gate the host applies to the request has passed — a refused call emits no chunk.

**Format:**
```json
{
  "command": "REMOTE_INFERENCE_CHUNK",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "seq": 0,
    "delta": "The capital of France"
  }
}
```

**Fields:**
- `request_id` (string, required): Matches the request UUID, and the REMOTE_INFERENCE_RESPONSE that ends the stream
- `seq` (integer, required): Zero-based index of this piece within this request's stream. There is no `total_chunks`: the host does not know how long the answer will be, and the response is what ends the stream
- `delta` (string, required): The text made since the previous chunk

**Invariants:**
- **A chunk is transport; the record is the final frame.** No counter is born in a chunk and no usage row is built from deltas. The terminating REMOTE_INFERENCE_RESPONSE still carries the whole `response` and every count, so both nodes' rows are built exactly as they are without streaming
- The deltas of one `request_id`, concatenated in `seq` order, equal that response's `response` field
- A receiver that sees a `seq` out of order, or a `request_id` it is not waiting for, drops the chunk and says so in its log; it does not reorder, buffer or reconstruct
- **On a broken stream the host's row is the record.** The host writes its usage row when the call finishes, whatever reached the guest; the guest's row is a mirror built from the response, so a stream cut before the response leaves the guest with no row at all. The two rows join on `request_id`, and a missing guest row is expected in that case rather than a lost call

**Compatibility:** `stream: true` is a request, not a guarantee. A host sends no chunks when it does not know the field — every pre-v1.7 host — and also when it serves the call by a path that has no chunk channel, which is what a host does for a request carrying `images`, or one carrying no `messages` at all. The guest therefore always builds its text from the response, and a stream of zero chunks is the whole answer arriving at once, as it always did. A guest that never asks for `stream` is sent no chunks by a host that would.

---

#### REMOTE_INFERENCE_RESPONSE

Returns the result of a remote inference request. When the request asked for `stream: true`, this message terminates the stream of REMOTE_INFERENCE_CHUNK frames and still carries the whole answer and all of its counts.

**Success Format:**
```json
{
  "command": "REMOTE_INFERENCE_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "success",
    "response": "The capital of France is Paris.",
    "model": "llama3.1:70b",
    "provider": "ollama",
    "tokens_used": 156,
    "prompt_tokens": 12,
    "response_tokens": 144,
    "model_max_tokens": 128000,
    "thinking": "Let me think about this question...",
    "thinking_tokens": 50,
    "output_includes_thinking": "excludes",
    "thinking_source": "engine",
    "tariff_in": 20.0,
    "tariff_out": 60.0,
    "tariff_currency": "RUB",
    "tariff_at": "2026-09-01",
    "tariff_amount": 0.00346,
    "billing": "pay_per_use",
    "served_effort": "low",
    "tool_calls": [            // Optional: calls the model made (v1.7+)
      {"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Paris"}}
    ],
    "finish_reason": "tool_calls", // Optional: what the model stopped on (v1.7+)
    "speed": {"prefill_tok_s": 9800, "decode_tok_s": 62, "total_tok_s": 5900, "elapsed_s": 9.7}, // Optional (v1.25+)
    "cached_tokens": 8         // Optional: how much of the prompt the cache held (v1.25+)
  }
}
```

**Error Format:**
```json
{
  "command": "REMOTE_INFERENCE_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "error",
    "error": "Model not available",
    "code": "model_not_found"
  }
}
```

**Fields (Success):**
- `request_id` (string, required): Matches request UUID
- `status` (string, required): `"success"`
- `response` (string, required): AI-generated response text
- `model` (string, optional): The model that produced the response — sent since v0.12.0
  (`dpc_protocol/protocol.py`, `create_remote_inference_response`), listed here for the
  first time
- `provider` (string, optional): The provider type that served the response — sent since
  v0.12.0, listed here for the first time; the requester's own usage row copies `model`
  from this field
- `tokens_used` (integer, optional): Total tokens consumed
- `prompt_tokens` (integer, optional): Tokens in prompt, as the host's engine reported them where it reported any — its count is the one the host is billed on and the one that sees the chat template and an image's tokens — and as the host's own count over the prompt text otherwise
- `response_tokens` (integer, optional): Tokens in response, from the same source as `prompt_tokens`; `output_includes_thinking` says what is inside it
- `model_max_tokens` (integer, optional): Context window of the alias that served the call; absent when the host does not know it, which a receiver reads as unknown and never as a size
- `thinking` (string, optional): Thinking/reasoning content from models with extended reasoning (DeepSeek R1, Claude Extended Thinking, OpenAI o1/o3)
- `thinking_tokens` (integer, optional): Tokens used for thinking/reasoning
- `output_includes_thinking` (string, optional, v1.7+): Whether `response_tokens` already has `thinking_tokens` inside it — `includes`, `excludes` or `unknown` — as the node that produced the count knows it, so the requester can check the arithmetic on the numbers beside it rather than assume a convention. Absent from an older host, which the requester reads as `unknown`. Never sent on an error. Under `includes` the reasoning is inside the output count and never larger than it: `thinking_tokens <= response_tokens`. A count that breaks the invariant is an estimate that overflowed the total it sits inside, and a receiver writes the row with `thinking_tokens` clamped to `response_tokens` and `thinking_source` set to `estimated` rather than refusing a record of a call that was made.
- `thinking_source` (string, optional, v1.7+): Where `thinking_tokens` came from — `engine` where the host's vendor reported the reasoning split, `estimated` where the host derived it from the reasoning text, which is what a host whose build reports no split sends. The counts beside it can be exact while the split inside them is a guess, so this is provenance, not arithmetic: `prompt_tokens` and `response_tokens` are unaffected by it, and a tariff is charged on those. Absent means the host said nothing about provenance — an older host, or a call with no reasoning at all — and is not a claim that an engine counted. Never sent on an error.
- `tariff_in`, `tariff_out` (number, optional, v1.7+): The owner's tariff for this call, as **applied values** per 1M prompt and per 1M output tokens — never a reference to a configuration that may have changed by the time the row is read (ADR-041 D3, amendment). Reasoning is billable output at `tariff_out`, and whether `response_tokens` already holds it is what `output_includes_thinking` says. The four tariff fields are sent as one group or not at all; the group's absence means the host declared no tariff (the call is a gift), while zeros mean a tariff was declared and this requester pays nothing of it.
- `tariff_currency` (string, optional, v1.7+): The ISO 4217 unit `tariff_in`, `tariff_out` and `tariff_amount` are in — the host's `compute.currency`, frozen into the message and into both nodes' usage rows, because rows outlive a configuration. The protocol picks no currency; parity between two nodes' units is the pair's own agreement, outside the protocol.
- `tariff_at` (string, optional, v1.7+): The `from` day (`YYYY-MM-DD`) of the dated tariff entry that applied, so a row can name which line of the declaration priced it.
- `tariff_amount` (number, optional, v1.7+): What the tariff came to on this call's own counts, in `tariff_currency`, computed by the host at the moment of the call and never re-derived. Rides only with the group above. Absent beside a present group means the call could not be priced — `output_includes_thinking` is `unknown`, so nothing may be billed from the counts — and is not the same as `0`, which is a price.
- `billing` (string, optional, v1.7+): The billing model the host priced the call under, `pay_per_use` or `subscription`, so the requester's own usage row copies the host's answer instead of guessing one from the model's name. Absent when the host did not say. Never sent on an error.
- `served_effort` (string, optional, v1.7+): The reasoning effort the host actually ran the call at — the rung its provider reports having sent, where the provider reports one, and otherwise the guest's word, or the word the host's own configuration runs that alias at. The provider's word wins because an entry point may run a rung the configuration does not name. This is the guest's only way to check the depth it paid for against the depth it asked for; the host's usage row and the guest's carry the same word under the same `request_id`. Present on every served call the host can name a rung for, whether or not the guest asked; absent means no word describes the call — the alias has no effort channel, or its host could not read its own configured word — and is not the same as `off`. Never sent on an error.

- `tool_calls` (array, optional, v1.7+): The calls the model made, as Anthropic `tool_use` blocks — `type` (always `tool_use`), `id`, `name`, `input` (an object). Absent or empty means the model called nothing. The guest runs them and sends the results back in the next request's `messages`; nothing on this wire executes a tool.
- `finish_reason` (string, optional, v1.7+): What the host's provider said the model stopped on, in the providers' own vocabulary — `stop`, `length`, `tool_calls`. Absent means the provider said nothing, which is not `stop`: a receiver rendering a shape that must print a word chooses its own constant and knows it is choosing one. A turn that returned a `tool_calls` array stopped on it, whatever else was reported.
- `speed` (object, optional, v1.25+): How fast the host's engine ran this call, so the guest can show it beside its own agent's round. Keys, all optional numbers above zero: `prefill_tok_s` and `decode_tok_s` (tokens per second reading the prompt and writing the answer, sent together or not at all), `total_tok_s` (all tokens over the whole call), `elapsed_s` (the call's length on the host, without the network). Absent means the host did not measure it, which is every vendor alias today and every older host. A measurement, not a promise about the next call. Never sent on an error.
- `cached_tokens` (integer, optional, v1.25+): How many of `prompt_tokens` the host's cache already held and did not read again, as its engine or vendor reported. `0` is a real zero; absent means not stated. Never larger than `prompt_tokens`: a receiver drops a value that is. It does not change the tariff, which is counted on `prompt_tokens`.

What the call cost the *host* is not on the wire. A `cost_usd` field was added here on 2026-09-10 and removed on 2026-09-14, while v1.7 is unreleased: the host's own cost is the host's economy and stays in the host's ledger, and what the guest is asked for is the tariff above (ADR-041 D3, amendment). A requester's usage row therefore carries `cost_usd = null` — it spent nothing of its own — and the tariff fields copied from this message.

**Fields (Error):**
- `request_id` (string, required): Matches request UUID
- `status` (string, required): `"error"`
- `error` (string, required): Human-readable error message
- `code` (string, optional, v1.7+): Why the host refused, in one machine-readable word. It rides beside `error` and does not replace it: the code is what a program reads and the text is what a person reads, and a host sends both. The words:
  - `identity_unproved` — the request did not arrive over a connection whose key is proved, and this host serves peer inference only over one (§3.4 Security, ADR-041 D2)
  - `not_allowed` — the host's firewall does not let this peer ask for inference, or not for what it asked for
  - `model_not_found` — the host serves no alias to this peer, or not the one named: the request is off the menu (§3.5)
  - `onward_sharing_refused` — the alias the host would have served is itself somebody else's model, and what is shared is not shared onward (ADR-041 D7 part 1)
  - `invalid_value` — the request asked for something the host cannot take, refused at a gate before anything ran: a reasoning effort word the alias has no rung for (the text lists the words it accepts), or a `request_id` already in flight from this peer. A failure raised inside the host's own call carries no code, whatever its type: only a gate that names the guest's request sends a word that blames it
  - `tools_unsupported` — the request carried tools and the host's serving alias has no native tool-calling path, which is refused rather than answered without them; or it carried tools beside images on a path that cannot carry both — `image` blocks in `messages` on an alias that cannot see or has no tools path, or the `images` field, whose vision entry point takes no tools. One word for both, because a receiver acts on both the same way: change the request or the alias. Since 2026-09-17
  - `insufficient_quota` — the alias the host serves is a vendor alias and a ceiling on it is spent for this guest. On a metered (pay-per-use) key it is money: the per-caller daily ceiling in `compute.vendor_quotas`, counted from the host's own usage rows, so it is the guest's own spending and not the host's total, and it clears at UTC midnight. On a subscription key, where that money ceiling never trips (its rows are `list_price_reference`, ADR-041 D3's amendment), the same code covers four other causes instead (ADR-041 D5, amendment 2026-09-29): the vendor's own per-guest request window (`vendor_request_quotas`, a fixed session or week grid), the vendor's per-guest token-per-day proxy (`vendor_token_quotas`), the vendor's own `daily_capacity.exhausted` spend gate (binding every caller, guest or owner), and a subscription alias with no `vendor_request_quotas` entry configured for it (refused rather than served unbounded). The text names which of the five applies; `retry_after_sec` carries when it is known
  - `unrated` — the alias the host serves is a vendor alias, and the host has no rate for its model, so what a call spends cannot be counted against the ceiling in `compute.vendor_quotas`: the meter is absent rather than slow, and the alias is refused rather than served against a ceiling that would read zero for ever. The repair is on the host and is a rate, not time — nothing about waiting makes this call succeed
  - `misconfigured` — the host cannot classify its own serving lists, so the class of the alias it would serve is unknown, and an alias whose class is unknown is not served (a paying alias filed under `compute.serving_local` is the state that reaches this gate). The host's own configuration, repaired by editing it; this names no fault of the guest's and nothing the guest can do
  - `provider_unavailable` — the host's local engine behind the alias cannot take a peer now (ADR-044 points 4 and 9): on any local alias, the card is held by the host's other local engine, a request of the host's own is waiting for the card (a new peer's call does not go ahead of it, ADR-044's card queue, since 2026-11-02), or the engine is stopping; on a Strata alias also, it is not running and a peer's request may not start it now, or it was stopped after an engine failure and waits for its owner to reset it. The host owner's own conversations parked in the engine's conversation cache are not a cause since 2026-10-20: a peer's call is sent with checkpointing off and parks nothing, so it is served beside them, queued behind an owner call that is running (ADR-044 point 9, Mike's call). The state ends without the guest changing anything, so the guest may come back later, but no wait of the guest's ends it soon; the host does not queue or retry the call, and sends no `retry_after_sec`, because it does not know when the state ends. A model that is merely loading is not this word but `provider_loading`, below. The word is the guest gateway's own for a listed alias whose provider is not there. Since 2026-10-18
  - `provider_loading` (v1.9+) — the host's local engine behind the alias is loading its model, including a start a peer's request has just begun (ADR-044 point 9). It has its own word because a code is read as an instruction and this one's differs from `provider_unavailable`'s: a load ends by itself, and soon, so a guest may ask again shortly, where a card held by the other engine or a launcher its owner has to reset is not ended by any wait. Like `provider_unavailable` the host does not queue or retry the call and sends no `retry_after_sec`, because it does not know how long the load takes. What a receiver does with it is its own: a guest **agent** in this tree asks again every 10 s for up to 120 s, shows its person that the model is loading, and ends the turn with a notice rather than an error when the wait runs out (Mike's call, 2026-10-20); every other refusal is told once, unretried. A receiver that predates the word reads it as an unknown code, that is as absent, and treats the refusal as any other (below)
  - `insufficient_host_resources` — the host refused to start its local engine because free host RAM, Windows commit, or primed CPU cores fell below the owner's `[local_engines]` pre-start threshold. Like `unrated` and `misconfigured`, retrying does not fix it on its own; 503 without `Retry-After` at the gateway, told once and never retried. To avoid exposing host memory geometry, both peer-facing and gateway-facing error prose omit host RAM/commit figures and threshold setting names (recording them only in the host owner's log)

  The three money-shaped codes (`insufficient_quota`, `unrated`, `misconfigured`) are one cause split into three words on 2026-09-15, while v1.7 is unreleased, because a code is read as an instruction: only `insufficient_quota` refills by itself, and answering the other two with the same word tells a client to retry a state that never changes on its own.

  Absent means the host has no word for this refusal — a failure mid-call rather than a gate, or a host that predates the field — and is never itself a reason. A receiver reads an unknown word exactly as it reads an absent one, because a newer host may name a cause this one has no word for; no receiver refuses a message over its code. Sent on the error form only: a served call carries no code.

  What a receiver does with the word is the receiver's own. The guest in this tree runs an OpenAI- and Anthropic-compatible gateway (ADR-041) and answers its own HTTP clients with the status the cause deserves:

  | code | status | what the client is being told |
  |---|---|---|
  | `invalid_value` | 400 | your request; fix it and send it again |
  | `tools_unsupported` | 400 | your request; this alias takes no tools, or not beside these images |
  | `model_not_found` | 404 | not on that host's menu |
  | `not_allowed` | 403 | that host's door; ask a person |
  | `identity_unproved` | 403 | that host's door; ask a person |
  | `onward_sharing_refused` | 403 | that host's door; ask a person |
  | `insufficient_quota` | 429 | your ceiling on that host, spent for now; `retry_after_sec`/`Retry-After` names when, where the host knows |
  | `unrated` | 503 | that host cannot price this alias; its owner must add a rate |
  | `misconfigured` | 503 | that host cannot read its own serving lists; its owner must fix them |
  | `provider_unavailable` | 503 | that host's engine is off, stopping or failed, or the card is held by its other engine or waited for by its owner; try again later |
  | `provider_loading` | 503 | that host's engine is loading its model; try again shortly |
  | `insufficient_host_resources` | 503 | that host lacks free RAM, commit, or CPU cores under its owner's `[local_engines]` threshold; do not auto-retry |
  | unknown or absent | 502 | refused, and nothing here can say why |

  The 503s carry no `Retry-After`. `unrated` and `misconfigured` do not end with time, and a 429 there would set an auto-retrying client looping against a host only its owner can repair. Before the code every row above was the same 502, and an IDE could not tell a request it should fix from a door it should ask a person about.

- `retry_after_sec` (number, optional, v1.8+): rides only on the error form, and only where the host knows when the refusal clears — the vendor's own window reset (`resets_at` minus the read window's length) or seconds to UTC midnight for a daily money gate (ADR-041 D5, amendment 2026-09-29, the per-guest ceiling counted in a subscription vendor's own request and token units). Absent means the host has no such time, which `misconfigured` and `unrated` never do. Additive: a receiver that does not read the field is unaffected, and the gateway's own `Retry-After` header for `insufficient_quota` (429) is set from it when present.

---

### 3.4.1 Remote Audio Transcription

#### REMOTE_TRANSCRIPTION_REQUEST

Requests the peer to transcribe audio using their local Whisper model.

**Format:**
```json
{
  "command": "REMOTE_TRANSCRIPTION_REQUEST",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "audio_base64": "SGVsbG8gV29ybGQh...",
    "mime_type": "audio/webm",
    "model": "openai/whisper-large-v3-turbo",  // Optional
    "provider": "local_whisper",         // Optional
    "language": "auto",                   // Optional
    "task": "transcribe"                  // Optional: "transcribe"; a node on local Whisper refuses "translate"
  }
}
```

**Fields:**
- `request_id` (string, required): UUID for request/response correlation
- `audio_base64` (string, required): Base64-encoded audio data
- `mime_type` (string, required): Audio MIME type (e.g., `audio/webm`, `audio/opus`, `audio/wav`)
- `model` (string, optional): Specific Whisper model to use
- `provider` (string, optional): Transcription provider (e.g., `local_whisper`)
- `language` (string, optional): Language code (`auto` for automatic detection, `en`, `es`, etc.)
- `task` (string, optional): `transcribe` (default) or `translate` (to English); a node on local Whisper refuses `translate`

**Response:** REMOTE_TRANSCRIPTION_RESPONSE message

**Security:** Peer may reject request based on firewall rules (`privacy_rules.json` → `transcription.enabled`)

**Size Limits:** Audio data should be reasonable size (recommended max: 10MB base64-encoded)

---

#### REMOTE_TRANSCRIPTION_RESPONSE

Returns the result of a remote transcription request.

**Success Format:**
```json
{
  "command": "REMOTE_TRANSCRIPTION_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "success",
    "text": "Hello, this is a transcribed message.",
    "language": "en",
    "duration_seconds": 5.2,
    "provider": "local_whisper"
  }
}
```

**Error Format:**
```json
{
  "command": "REMOTE_TRANSCRIPTION_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "error",
    "error": "Transcription not enabled in firewall rules"
  }
}
```

**Fields (Success):**
- `request_id` (string, required): Matches request UUID
- `status` (string, required): `"success"`
- `text` (string, required): Transcribed text
- `language` (string, optional): Detected language code
- `duration_seconds` (number, optional): Audio duration in seconds
- `provider` (string, optional): Provider used for transcription

**Fields (Error):**
- `request_id` (string, required): Matches request UUID
- `status` (string, required): `"error"`
- `error` (string, required): Human-readable error message

**Common Error Codes:**
- `Transcription not enabled in firewall rules` - Peer has disabled remote transcription
- `Model not available` - Requested Whisper model not installed
- `Invalid audio format` - Unsupported MIME type
- `Audio too large` - Exceeds peer's size limits
- `Transcription failed` - Processing error

---

### 3.5 Provider Discovery

#### GET_PROVIDERS

Requests a list of available AI providers/models from the peer.

**Format:**
```json
{
  "command": "GET_PROVIDERS"
}
```

**Response:** PROVIDERS_RESPONSE message

---

#### PROVIDERS_RESPONSE

Returns a list of AI providers available on the peer's system.

**Format:**
```json
{
  "command": "PROVIDERS_RESPONSE",
  "payload": {
    "providers": [
      {
        "alias": "Llama 3.1 70B (Ollama)",
        "model": "llama3.1:70b",
        "type": "ollama",
        "supports_vision": false,
        "supports_voice": false,
        "context_window": 131072
      },
      {
        "alias": "gpt-oss-120b (llama.cpp)",
        "model": "gpt-oss-120b",
        "type": "llamacpp_server",
        "supports_vision": false,
        "supports_voice": false,
        "supports_tools": true,
        "serves_images_with_tools": false,
        "context_window": 131072,
        "reasoning_words": ["xhigh", "medium", "low"],
        "reasoning_default": "xhigh",
        "tariff": {
          "in": 20.0,
          "out": 60.0,
          "currency": "RUB",
          "from": "2026-09-01",
          "unit": "per_1m_tokens",
          "free": false
        },
        "settings": {
          "temperature": 1.0,
          "top_p": 0.95,
          "top_k": 20,
          "max_output_tokens": 8192,
          "variant": "gpt-oss-120b-Q5_K_M.gguf"
        }
      },
      {
        "alias": "GPT-4 Turbo",
        "model": "gpt-4-turbo-preview",
        "type": "openai",
        "supports_vision": true,
        "supports_voice": false,
        "context_window": null
      }
    ]
  }
}
```

**Fields:**
- `providers` (array, required): List of provider objects
  - `alias` (string, required): Human-readable name
  - `model` (string, required): Model identifier
  - `type` (string, required): Provider type (ollama, openai, anthropic, etc.)
  - `supports_vision` (boolean, required): Whether the provider accepts images (v0.12.0+)
  - `supports_voice` (boolean, required): Whether the provider can transcribe audio (v0.13.0+)
  - `supports_tools` (boolean, optional, v1.7+): Whether this alias's provider has a native
    tool-calling path, so a REMOTE_INFERENCE_REQUEST carrying `tools` can be served. Absent
    reads as false. An optimisation, not a permission: it saves the guest a round trip it
    would lose, and the host's refusal on the wire (§3.4) remains the gate
  - `serves_images_with_tools` (boolean, optional, v1.7+): Whether this host serves a
    REMOTE_INFERENCE_REQUEST whose `messages` hold `image` blocks beside `tools` on this
    alias — the pictures in their turns, the tools called. A `serves_*` field says what the
    host's route will serve for a request of that shape, where a `supports_*` field says
    what the provider can do; the two differ, and this one is not computed from
    `supports_vision` and `supports_tools`. The sender sets it from the very predicate its
    own gate asks before such a call, so the row cannot promise a request the host would
    refuse. **Fail-closed**: absent reads as false, unlike `supports_vision` — a host that
    predates the field may take image blocks beside tools to a path that drops the
    pictures without a word, and a guest must not send them there. Like `supports_tools`, an
    optimisation over the host's refusal (§3.4), not a permission
  - `context_window` (integer or null, required): Context window of this alias in tokens;
    `null` when the sender does not know it, which a receiver must distinguish from a real size
  - `reasoning_words` (array of strings, optional): The reasoning-effort words this alias
    accepts — the words its provider can put on the wire, never a table the sender fell
    back to. Present when the sender read them from the model's own chat template, and
    present when the sender's provider serves fewer than the general scale. An **empty
    array** is the alias saying it serves no reasoning effort at all: a receiver must ask
    it for no word, `off` included, since a provider with no effort channel has no way of
    saying no either. Absent — and only absent — means the sender fell back to the general
    scale, which the receiver may then use
  - `reasoning_default` (string or null, optional): The effort the host serves when none
    is sent — the sender's *effective* default for that alias: the word its own
    configuration runs the alias at, resolved onto the alias's ladder, and the default the
    model's template names where nothing is configured. One word of `reasoning_words`, or
    `null` when neither names a rung. The receiver chooses on this field, so it is the same
    resolution the host applies to a REMOTE_INFERENCE_REQUEST that carries no
    `reasoning_effort`, and the same word that comes back in `served_effort`. Sent with
    `reasoning_words` and under the same condition
  - `tariff` (object, optional, v1.7+): What **this recipient** is charged for a call on
    this alias, resolved by the sender the way it prices the call itself, so the menu
    quotes the rate the receipt will carry (§3.4 `tariff_in` / `tariff_out`). Its absence
    means the sender declared no tariff — the call is a gift — and is **not** the same as
    free: a declared zero is a price somebody chose, and a receiver must not read a
    missing object as one. Fields:
    - `in`, `out` (number, required): the rates, in `unit`, for prompt and for output
      tokens. Reasoning is billable output at `out`, on the convention §3.4's
      `output_includes_thinking` states
    - `currency` (string, required): ISO 4217, the unit the sender resolved for this
      alias — its own `compute.tariff_currency` entry, else for a vendor alias the currency
      its provider bills in, else the node default `compute.currency`. The protocol picks
      no currency, and parity between two nodes' units is their agreement
    - `from` (string, required): the `YYYY-MM-DD` day the dated entry that applied begins,
      so a receiver can see which line of the declaration it was quoted
    - `unit` (string, required): the unit of `in` and `out`. `per_1m_tokens` is the only
      value v1.7 defines; a receiver that does not know the word **must not price the row**
      rather than guess a scale
    - `free` (boolean, required): whether this recipient pays nothing — `in` and `out` both
      zero, whether because the sender declared the alias free or because this peer is on
      its free list. Zero rates and `false` cannot occur together
  - `settings` (object, optional, v1.7+): The dials a call on this alias will actually run
    at, so a guest sees what it is choosing before it calls, the settings it cannot change
    included. **Fail-closed**: a key the sender cannot vouch for is absent, and absent means
    «not stated», never «none applies» — a vendor default the sender never chose still
    applies at the vendor. The whole object is absent when the sender states nothing. Keys,
    all optional: `temperature`, `top_p`, `top_k` (number); `max_output_tokens` (integer) —
    the ceiling on one answer, whatever the provider's own name for it is; `variant`
    (string) — the build behind `model` where the sender can read one, such as a GGUF file
    name. `context_window` and `reasoning_default` stay where they are, at the top of the
    row, and are not repeated here
  - `provider_kind` (string, optional, v1.7+): Which of the sender's serving lists the
    alias stands on — `vendor` (a paid API: a call leaves the sender for the vendor named by
    `type`, with the recipient's prompt in it, under the sender's key) or `self_hosted` (a
    model on the sender's own hardware). The sender's statement, which a receiver reads
    over any classification of its own by `type`: an `openai_compatible` alias may be
    either, and only the sender knows which list it filed it under. A receiver shows a
    `vendor` row as a vendor's model before it calls. Present if and only if the alias is on
    one of the sender's serving lists, so a transcription alias listed in
    `compute.serving_local` carries `self_hosted`; absent on a row on neither list and on a
    sender that predates the field — absent is not `self_hosted`
  - `engine_state` (string, optional, v1.24+): The state of the engine the sender runs behind
    this alias, at the moment of sending: `running` (loaded), `starting` (loading), `stopped`
    (not loaded; a request may start it where the sender allows that), `draining` (finishing
    its calls before it stops) or `failed` (it waits for the sender's owner; only an engine whose
    failure the sender keeps says so, and any other one reads `stopped`). Absent for an alias
    without an engine of the sender's own, such as a vendor's model or a server the sender did
    not start, and on an older sender: absent means «not stated», never `running`. A receiver
    treats an unknown word as absent. When a state changes, the sender sends PROVIDERS_RESPONSE
    again, unasked, to the connected peers whose list holds the alias; a receiver should keep
    the time it was told beside the word. It is information, not a permission: a request on a
    `running` alias may still be refused (§3.4)

---

### 3.6 Generic Responses

#### OK Response

Indicates successful processing of a request.

**Format:**
```json
{
  "status": "OK",
  "message": "Request processed successfully"
}
```

---

#### ERROR Response

Indicates an error occurred during processing.

**Format:**
```json
{
  "status": "ERROR",
  "message": "Invalid request format"
}
```

---

### 3.7 Knowledge Commit Messages

#### PROPOSE_KNOWLEDGE_COMMIT

Proposes a new knowledge commit for collaborative knowledge building after multi-party AI discussion.

**Format:**
```json
{
  "command": "PROPOSE_KNOWLEDGE_COMMIT",
  "payload": {
    "proposal_id": "prop-abc123",
    "conversation_id": "conv-xyz789",
    "topic": "game_design",
    "summary": "Environmental storytelling principles",
    "entries": [
      {
        "content": "Environmental storytelling is powerful in games",
        "tags": ["game_design"],
        "confidence": 0.90,
        "cultural_specific": false,
        "requires_context": [],
        "alternative_viewpoints": ["Some games prioritize mechanics over narrative"]
      }
    ],
    "participants": ["dpc-node-alice", "dpc-node-bob", "dpc-node-charlie"],
    "cultural_perspectives": ["Western game design", "Eastern narrative traditions"],
    "alternatives": ["Alternative interpretation: mechanics-first design"],
    "devil_advocate": "Counter-argument: not all games need environmental storytelling",
    "avg_confidence": 0.90,
    "vote_deadline": "2025-12-05T10:30:00Z",
    "required_dissenter": "dpc-node-charlie",
    "extraction_model": "llama3.1:70b",
    "extraction_host": "dpc-node-alice"
  }
}
```

**Fields:**
- `proposal_id` (string, required): Unique proposal identifier
- `conversation_id` (string, required): Source conversation ID
- `topic` (string, required): Knowledge topic name
- `summary` (string, required): Brief description of proposal
- `entries` (array, required): Knowledge entries to commit
- `participants` (array, required): List of participant node_ids
- `cultural_perspectives` (array, optional): Cultural viewpoints considered
- `alternatives` (array, optional): Alternative interpretations
- `devil_advocate` (string, optional): Critical analysis for anti-groupthink
- `avg_confidence` (number, required): Average confidence score (0.0-1.0)
- `vote_deadline` (string or null, optional): ISO 8601 deadline for voting. Null or absent (what a
  node sends since v1.29): the vote stays open until every participant has answered or its author
  withdraws it. The author's node alone runs the deadline; a receiver ends its session on
  KNOWLEDGE_COMMIT_RESULT
- `required_dissenter` (string, optional): Node assigned as devil's advocate
- `extraction_model` (string, optional): AI model used for extraction
- `extraction_host` (string, optional): Node that performed extraction

**Response:** VOTE_KNOWLEDGE_COMMIT messages from each participant

**The same proposal again:** a node holding an open proposal sends it once more to a participant that
has a new connection and has not answered, followed by its own VOTE_KNOWLEDGE_COMMIT if it has voted. A receiver whose session is still voting on the same `summary` and `entries` keeps it
with its votes, shows nothing again, and when it has voted already sends its vote once more to the
node the proposal came from. Another text under the same `proposal_id` is a revision and starts the votes over. A new
proposal of the same author in the same conversation closes the receiver's session of the earlier
one: its author no longer holds it.

**UI Behavior:** Opens voting dialog showing proposal details, bias mitigation info, and voting options (approve/reject/request_changes)

---

#### VOTE_KNOWLEDGE_COMMIT

Casts a vote on a knowledge commit proposal.

**Format:**
```json
{
  "command": "VOTE_KNOWLEDGE_COMMIT",
  "payload": {
    "proposal_id": "prop-abc123",
    "voter_node_id": "dpc-node-alice",
    "vote": "approve",
    "comment": "Looks good, captures our discussion well",
    "timestamp": "2025-12-05T10:15:00Z",
    "is_required_dissent": false,
    "conversation_id": "conv-xyz789",
    "vote_hash": "sha256:...",
    "signature": "base64-encoded RSA-PSS signature",
    "signer_node_id": "dpc-node-alice",
    "vote_preimage_version": "dptp-vote-v1"
  }
}
```

**Fields:**
- `proposal_id` (string, required): Proposal identifier being voted on
- `voter_node_id` (string, required): Node ID of voter
- `vote` (string, required): Vote choice - `"approve"` | `"reject"` | `"request_changes"` | `"abstain"`
- `comment` (string, optional; **required for `"abstain"`**; a sender MUST give it with `"request_changes"`): Comment/feedback. An abstention blocks the commit, so it must say why it could not be judged; a receiver drops an abstention without a comment. A change request without a comment, which a node before 2027 may send, is counted
- `timestamp` (string, required): ISO 8601 timestamp of vote
- `is_required_dissent` (boolean, required): True if voter is assigned devil's advocate
- `conversation_id` (string, sent): The proposal's conversation, carried so a receiver can
  relay or verify the vote without already holding the proposal (`consensus_manager.py`,
  `cast_vote`)
- `vote_hash`, `signature`, `signer_node_id`, `vote_preimage_version` (sent, optional):
  Signature over the vote's content, added by `sign_vote()` (`signing.py`) alongside the
  message signing of §4.1. Absent when this node holds no signing key, in which case the
  receiver treats the vote as unsigned/legacy — see the same rule under VOTE_NEW_SESSION.

**Response:** KNOWLEDGE_COMMIT_RESULT (when all votes are collected, the author withdraws the proposal, or a deadline is reached)

---

#### KNOWLEDGE_COMMIT_RESULT

Notifies all participants of voting outcome after all votes are collected, the author withdraws the proposal, or a deadline is reached.

**Format:**
```json
{
  "command": "KNOWLEDGE_COMMIT_RESULT",
  "payload": {
    "proposal_id": "prop-abc123",
    "topic": "game_design",
    "summary": "Environmental storytelling principles",
    "status": "approved",
    "vote_tally": {
      "approve": 3,
      "reject": 0,
      "request_changes": 1,
      "total": 4,
      "threshold": 0.75,
      "approval_rate": 0.75
    },
    "votes": [
      {
        "node_id": "dpc-node-alice",
        "vote": "approve",
        "comment": "Great!",
        "is_required_dissent": false,
        "timestamp": "2025-12-05T10:15:00Z"
      },
      {
        "node_id": "dpc-node-bob",
        "vote": "approve",
        "comment": null,
        "is_required_dissent": false,
        "timestamp": "2025-12-05T10:16:00Z"
      },
      {
        "node_id": "dpc-node-charlie",
        "vote": "approve",
        "comment": "Good, but we should document exceptions",
        "is_required_dissent": true,
        "timestamp": "2025-12-05T10:17:00Z"
      },
      {
        "node_id": "dpc-node-dave",
        "vote": "request_changes",
        "comment": "Add examples",
        "is_required_dissent": false,
        "timestamp": "2025-12-05T10:18:00Z"
      }
    ],
    "commit_id": "commit-xyz789",
    "timestamp": "2025-12-05T10:18:00Z"
  }
}
```

**Fields:**
- `proposal_id` (string, required): Proposal identifier
- `topic` (string, required): Knowledge topic
- `summary` (string, required): Brief summary of proposal
- `status` (string, required): Voting outcome - `"approved"` | `"rejected"` | `"revision_needed"` | `"timeout"`
- `vote_tally` (object, required): Vote statistics
  - `approve` (integer): Number of approve votes
  - `reject` (integer): Number of reject votes
  - `request_changes` (integer): Number of change requests
  - `abstain` (integer): Number of participants that answered "I cannot judge this"
  - `total` (integer): Votes received from participants (votes from other nodes are not counted)
  - `participants` (integer): Size of the roster the proposal names — the denominator
  - `threshold` (number): Required approval threshold (e.g., 0.75)
  - `approval_rate` (number): Actual approval rate (approve/participants)
- `votes` (array, required): All participant votes with details
  - `node_id` (string): Voter's node ID
  - `vote` (string): Vote choice
  - `comment` (string, nullable): Optional comment
  - `is_required_dissent` (boolean): Devil's advocate flag
  - `timestamp` (string): ISO 8601 vote timestamp
- `commit_id` (string, optional): Commit ID if status is "approved"
- `withdrawn` (boolean, optional, v1.29): `true` beside `status: "timeout"` when the author ended the
  vote. It is not a status of its own, because a receiver before v1.29 drops a result whose status it
  does not know and would keep its vote open
- `timestamp` (string, required): ISO 8601 timestamp of result finalization

**Response:** None (notification message)

**UI Behavior:** Shows toast notification with outcome (✅ approved, ❌ rejected, ⏱️ timeout) and optional detailed vote breakdown dialog

**Voting Rules:**
- **Approval**: Requires ≥75% of **participants** to vote "approve". The denominator is the roster the proposal names, never the votes that happen to have arrived; a vote from a node outside the roster is not counted at all.
- **Rejection**: More "reject" votes than "request_changes"
- **Revision Needed**: More "request_changes" than "reject" votes
- **Abstention**: A participant that cannot judge the proposal — it does not hold the messages the extraction read — answers `"abstain"` with a mandatory `comment` giving the reason. An abstention stays in the denominator, so it cannot approve and it does not pretend to; with two or three participants it is enough to stop the commit on its own.
- **Timeout**: Deadline reached with participants still unanswered. **A timeout never approves**: the proposal ends as `"timeout"` and the knowledge is not written. Otherwise the rule above could be bypassed by waiting, which is how two commits were applied on one voice of two on 2026-09-06 and 2026-09-07.

---

#### COMMIT_SIGNED

A node's signature over a commit it has applied, sent so every copy of the commit
accumulates the participants' signatures (v1.18 documents it; it has been live since the
commit-integrity work of ADR-036).

**Sent by:** each node, after it applied a commit it attests: one it minted from a proposal
it voted on, or a received one whose provenance was `verified` and which it judged
(`knowledge_service.py`, `_on_commit_signed`). Not sent for a commit applied without a
judgement or with an unverified provenance. Sent to every participant except itself.

**Format:**
```json
{
  "command": "COMMIT_SIGNED",
  "payload": {
    "commit_id": "commit-3f2a9c1d0b7e4a65",
    "commit_hash": "3f2a9c1d0b7e4a65…(64 hex characters)",
    "node_id": "dpc-node-alice",
    "signature": "base64-encoded RSA-PSS signature",
    "conversation_id": "group-0a52389f2bb6"
  }
}
```

**Fields:**
- `commit_id` (string, required): The commit the signature covers
- `commit_hash` (string, required): The SHA-256 hash the signature was made over
- `node_id` (string, optional): The signer; the sending node when absent
- `signature` (string, required): Base64 RSA-PSS (SHA-256, MGF1, maximum salt) over the
  UTF-8 bytes of `commit_hash`, as `CommitSigner.sign_commit` makes it
- `conversation_id` (string, optional, v1.18): The commit's chat. A receiver looks for a
  `group-` commit in that group's folder, `conversations/<group folder>/knowledge/`
  (ADR-056); without it the receiver looks in `~/.dpc/knowledge`, so a group commit
  signed by an older node is not recorded on a v1.18 node

**Receiver:**
- A message missing `commit_id`, `commit_hash` or `signature` is dropped.
- The signature is checked against the signer's certificate: one that does not hold is
  refused; one whose certificate is not cached is stored as unverified.
- The commit's file is found by its `commit_id` (see `conversation_id`); none found, nothing
  is stored. A `commit_hash` other than the one in the file's frontmatter is refused.
- The signature is added to the file's `signatures`; the rest of the frontmatter, its
  `conversation_id` and `group` block included, is written back unchanged.
- Relayed once per `(commit_id, signer)` to the members of a group chat for which this node
  holds a voting session naming the sender as a participant.

**Response:** None.

**Additive:** an older receiver ignores `conversation_id`.

---

#### COMMIT_ACK

A node's confirmation that it applied a commit, so the commit's minter can tell which
participants hold it (v1.18 documents it).

**Sent by:** each node after every successful apply (`knowledge_service.py`,
`_on_commit_ack`), to every participant except itself; and by a node that receives an
`APPLY_KNOWLEDGE_COMMIT` for a commit it already holds (v1.18), since the retransmit means
its first ACK did not arrive.

**Format:**
```json
{
  "command": "COMMIT_ACK",
  "payload": {
    "commit_id": "commit-3f2a9c1d0b7e4a65",
    "node_id": "dpc-node-bob",
    "participants": ["dpc-node-alice", "dpc-node-bob"]
  }
}
```

**Fields:**
- `commit_id` (string, required): The commit that was applied
- `node_id` (string, optional): The node that applied it; the sending node when absent
- `participants` (array, optional): The commit's participants, so a receiver can tell when
  every one of them has confirmed

**Receiver:** records the ACK; when every participant has confirmed, logs the convergence.
Relayed once per `(commit_id, node_id)` to the participants this node is connected to,
except itself and the sender. A minter that has not heard from a participant 60 s after its
own apply sends that participant the commit (`APPLY_KNOWLEDGE_COMMIT`).

**Response:** None.

---

#### APPLY_KNOWLEDGE_COMMIT

The whole of an approved commit, sent to a participant that never confirmed it (v1.18
documents it).

**Sent by:** the node that minted a commit from its own proposal, once, to each participant
that sent no `COMMIT_ACK` within 60 s of its apply (`consensus_manager.py`,
`arm_ack_retransmit`). A node that applied a commit it received does not retransmit it.

**Format:** the commit as `KnowledgeCommit.to_dict()` writes it:
```json
{
  "command": "APPLY_KNOWLEDGE_COMMIT",
  "payload": {
    "commit_id": "commit-3f2a9c1d0b7e4a65",
    "parent_commit_id": "commit-0123456789abcdef",
    "proposal_id": "prop-abc123",
    "summary": "Environmental storytelling principles",
    "description": "Approved by 2/2 participants",
    "topic": "game_design",
    "entries": [{"content": "…", "tags": ["game_design"], "source": {"type": "ai_summary"}, "…": "…"}],
    "conversation_id": "group-0a52389f2bb6",
    "participants": ["dpc-node-alice", "dpc-node-bob"],
    "proposed_by": "dpc-node-alice",
    "initiated_by": "user_request",
    "timestamp": "2026-12-08T10:00:00+00:00",
    "consensus_type": "unanimous",
    "approved_by": ["dpc-node-alice", "dpc-node-bob"],
    "rejected_by": [],
    "vote_comments": {},
    "cultural_perspectives_considered": [],
    "confidence_score": 0.9,
    "sources_cited": [],
    "dissenting_opinion": null,
    "extraction_model": "llama3.1:70b",
    "extraction_host": "dpc-node-alice",
    "commit_hash": "3f2a9c1d0b7e4a65…(64 hex characters)",
    "signatures": {"dpc-node-alice": "base64-encoded RSA-PSS signature"}
  }
}
```

**Fields:** those of the commit. The ones a receiver depends on:
- `commit_id` (string, required): `commit-` and the first 16 hex characters of `commit_hash`
- `commit_hash` (string, required): SHA-256 of the canonical JSON of the commit
  (`commit_integrity.compute_canonical_json`: parent, timestamp, topic, summary,
  description, entries, participants, approved_by, rejected_by, cultural perspectives,
  confidence). `conversation_id` is not part of it
- `conversation_id` (string, required): The chat the commit was approved in
- `participants` (array, required): The roster that voted
- `entries` (array, required): Knowledge entries as in PROPOSE_KNOWLEDGE_COMMIT, each with
  its `source`
- `signatures` (object, optional): node id → base64 signature over `commit_hash`

**Receiver** (`message_handlers/knowledge_handler.py`, `ApplyKnowledgeCommitHandler`):
1. Without `commit_id`, dropped.
2. Refused unless the chat is one this node shares with the sender — a group whose roster
   here lists both, or the 1:1 chat with one of the owner's own nodes (ADR-053 point 3) —
   and the commit's `participants` name this node.
3. For a `group-` commit, refused unless its `participants` are that group's roster on this
   node (v1.18, ADR-056 Decision 8): the hash does not cover `conversation_id`, so without
   this a peer in two groups could file one group's commit into the other. The proposal
   path applies the same rule to PROPOSE_KNOWLEDGE_COMMIT.
4. A commit already applied here — for a `group-` commit, a file `*_<commit_id>.md` in the
   group's folder (v1.18); for any other, an entry in the local commit history — is not
   written again and is answered with `COMMIT_ACK` (v1.18).
5. Provenance is checked (ADR-036): a hash that does not match the content, or a signature
   that does not hold, refuses the commit; a signer whose certificate is not cached is
   asked for with CERT_REQUEST.
6. A commit of a proposal this node did not vote on waits for the owner's approval card,
   60 s; no answer or a refusal leaves it unapplied (ADR-053 point 3).
7. Applied with its provenance verdict as `provenance`, signed with this node's key only
   when the verdict is `verified` and this node judged the proposal. A `group-` commit is
   written to `conversations/<group folder>/knowledge/` and leaves `personal.json` as it
   was (v1.18, ADR-056); an unsafe group id writes nothing. Any other commit is written to
   `~/.dpc/knowledge` and recorded in `personal.json`.

**Response:** `COMMIT_ACK` and, when attested, `COMMIT_SIGNED`, as after any apply.

---

### 3.8 Device Context Messages

#### REQUEST_DEVICE_CONTEXT

Requests peer's device/hardware information (GPU, RAM, OS, dev tools).

**Format:**
```json
{
  "command": "REQUEST_DEVICE_CONTEXT",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "requestor_id": "dpc-node-alice-123"
  }
}
```

**Fields:**
- `request_id` (string, required): Correlates the response to this request
- `requestor_id` (string, sent, read by nothing): The requester's own `node_id`, same as
  on REQUEST_CONTEXT — sent but not consulted (`context_coordinator.py`, `request_device_context`)

**Response:** DEVICE_CONTEXT_RESPONSE message

**Use Case:** Enables environment-aware AI assistance and compute-sharing decisions based on peer hardware capabilities.

---

#### DEVICE_CONTEXT_RESPONSE

Returns device context (subject to firewall rules).

**Format:**
```json
{
  "command": "DEVICE_CONTEXT_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "device_context": {
      "hardware": {
        "gpu": {"model": "RTX 3060", "vram_gb": 12},
        "ram_gb": 24
      },
      "software": {
        "os": {"family": "Windows", "version": "10"}
      }
    }
  }
}
```

**Error Format** (sender has no device context to offer):
```json
{
  "command": "DEVICE_CONTEXT_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "device_context": {},
    "error": "Device context not available"
  }
}
```

**Fields:**
- `request_id` (string, required): Echoes the request's `request_id`
- `device_context` (object, required): Filtered device context (structure defined by
  device_context.json schema v1.1), carried under `device_context` — **not** sent as the
  payload itself; `{}` on the error path
- `error` (string, optional): Present only when the sender has no device context to offer

**Note:** Privacy-sensitive. Firewall rules control which hardware/software details are shared.

---

### 3.9 Context Update Notifications

#### CONTEXT_UPDATED

Broadcasts when personal context changes, invalidates peer caches.

**Format:**
```json
{
  "command": "CONTEXT_UPDATED",
  "payload": {
    "node_id": "dpc-node-alice123",
    "context_hash": "a1b2c3d4..."
  }
}
```

**Fields:**
- `node_id` (string, required): Node that updated their context
- `context_hash` (string, required): SHA256 hash of new context for cache invalidation
- `timestamp`: not sent by any implementation in this tree and not read by the handler
  (`knowledge_service.py`, the broadcast; `knowledge_handler.py`, the receiver) — dropped
  from the wire format rather than left as a required field nothing carries

**Use Case:** Phase 7 peer cache invalidation - notifies peers when context changes so they can refresh cached data.

---

### 3.10 Gossip Protocol Messages

#### GOSSIP_SYNC

Anti-entropy synchronization for message reconciliation.

**Format:**
```json
{
  "command": "GOSSIP_SYNC",
  "payload": {
    "vector_clock": {"dpc-node-alice123": 42, "dpc-node-bob456": 17},
    "message_ids": ["msg-abc123...", "msg-def456..."]
  }
}
```

**Fields:**
- `vector_clock` (object, required): Sender's vector clock state (node_id → counter)
- `message_ids` (array, required): Message IDs sender already has

**Behavior:**
1. Receiver compares sender's `message_ids` with own message store
2. Identifies messages receiver has that sender doesn't
3. Sends missing messages via GOSSIP_MESSAGE commands
4. Merges sender's vector clock with own clock

**Use Case:** Periodic sync (5-minute interval) to ensure all nodes eventually receive all messages. Identifies missing messages for forwarding.

---

#### GOSSIP_MESSAGE

Epidemic message routing for store-and-forward delivery with end-to-end encryption.

**Format:**
```json
{
  "command": "GOSSIP_MESSAGE",
  "payload": {
    "gossip_message": {
      "id": "msg-abc123...",
      "source": "dpc-node-alice123",
      "destination": "dpc-node-bob456",
      "payload": {
        "encrypted": "base64-encoded-encrypted-blob"
      },
      "hops": 2,
      "max_hops": 5,
      "ttl": 86400,
      "created_at": 1705329600.0,
      "already_forwarded": ["dpc-node-alice123", "dpc-node-charlie789"],
      "vector_clock": {"dpc-node-alice123": 5},
      "priority": "normal",
      "gossip_preimage_version": "dptp-gossip-v1",
      "cert_pem": "-----BEGIN CERTIFICATE-----\n...",
      "signature": "base64-rsa-pss-signature"
    }
  }
}
```

**Fields:**
- `id` (string, required): Unique message ID (generated by sender)
- `source` (string, required): Original sender node ID
- `destination` (string, required): Target recipient node ID
- `payload` (object, required): Message content
  - `encrypted` (string, required): Base64-encoded hybrid AES-256-GCM + RSA-OAEP encrypted
    payload (E2E encryption) — not pure RSA-OAEP; RSA alone caps the payload at roughly
    190 bytes, which a message this size regularly exceeds
- `hops` (integer, required): Current hop count (increments at each forward)
- `max_hops` (integer, required): Maximum allowed hops (default: 5)
- `ttl` (integer, required): Time-to-live in seconds (default: 86400 = 24 hours)
- `created_at` (float, required): Unix timestamp when message created
- `already_forwarded` (array, required): Node IDs that have forwarded this message
- `vector_clock` (object, required): Causality tracking (node_id → counter)
- `priority` (string, required): Message priority ("normal", "high", "low")
- `gossip_preimage_version` (string, required): `dptp-gossip-v1` — the preimage the
  signature was made over
- `cert_pem` (string, required): the **source's** X.509 certificate, PEM
- `signature` (string, required): RSA-PSS by the source's key, see *Origin signature*

**Origin signature:**

The source signs when it creates the message; relays never re-sign. The preimage
(`dpc_protocol/message_signing.py`, `gossip_preimage`) uses the §4.1 encoding —
length-prefixed UTF-8 fields in this fixed order, structured values as §4.1
canonical JSON:

| # | Field |
|---|---|
| 1 | `dptp-gossip-v1` (constant `GOSSIP_PREIMAGE_VERSION`) |
| 2 | `id` |
| 3 | `source` |
| 4 | `destination` |
| 5 | `payload`, canonical JSON |
| 6 | `max_hops`, canonical JSON |
| 7 | `created_at`, canonical JSON |
| 8 | `ttl`, canonical JSON |
| 9 | `priority` |
| 10 | `vector_clock`, canonical JSON |

`signature = RSA-PSS(SHA256, MAX_LENGTH salt)` over the lowercase hex
`SHA256(preimage)`, as in §4.1. `hops` and `already_forwarded` are **not** covered:
every relay rewrites them. A relay can therefore reset them; how long it can keep
such a message alive is bounded by the signed `created_at` + `ttl`, and a node
acts on one message `id` once.

`already_forwarded` is a routing hint, not a fact: unsigned, a relay that pads it
with names can suppress `_forward_message`'s fanout to those peers but cannot
prevent delivery. `handle_gossip_sync` ignores the list and resends by
`message_ids` alone every `sync_interval` (default 300s), so the ceiling such a
relay can impose is one anti-entropy interval per hop it sits on.

A node running code older than v1.7 rebuilds the message from its own
11-field model when it relays, dropping `signature`, `cert_pem` and
`gossip_preimage_version` — a signed message forwarded through such a node
therefore arrives unsigned and is refused. There is no mixed-version tier: every
node must run v1.7 before signed gossip works across the pair (Mike's call,
2026-09-23). No negative acknowledgement is sent for a refused frame; refusals
are visible only in the receiver's `get_stats()` counters.

The certificate travels with the message so any hop can check it without a DHT or
cache lookup, which can miss or be poisoned. The binding is the node id itself:
`generate_node_id(cert_pem's public key)` (§4) must equal `source`. Encryption to
the destination proves nothing about the author — anyone can encrypt to a public key.

**Behavior:**

Receiver performs these checks in order:

1. **Origin check — before anything else**: drop the message if `signature`,
   `cert_pem` or `gossip_preimage_version` is absent, if the node id derived from
   `cert_pem` is not `source`, or if the signature does not verify over the
   preimage above. A dropped message is not delivered, stored, merged into the
   vector clock or forwarded. There is no acceptance of unsigned messages: a node
   older than this rule is refused
2. **TTL check**: Drop if `current_time - created_at > ttl`
3. **Deduplication**: If message ID seen before → ignore (already processed; also
   keeps a replayed message from being delivered twice)
4. **Destination check**: If `destination == self.node_id` → decrypt and deliver
   locally, attributed to `source`
5. **Hop limit check**: Drop if `hops >= max_hops`
6. **Forward**: Otherwise, forward to N=3 random connected peers not in
   `already_forwarded` (epidemic fanout)

**Security (End-to-End Encryption):**
- Payload encrypted for the recipient with hybrid encryption: a random AES-256 key
  encrypts the payload (AES-GCM, which also authenticates it), and that AES key is then
  encrypted with the recipient's RSA public key (OAEP padding) — `encrypted` carries the
  wrapped key, nonce, ciphertext and authentication tag concatenated into one blob
  (`dpc_protocol/crypto.py`, `encrypt_with_public_key_hybrid`)
- Only sender and recipient can decrypt message content
- Intermediate hops see only: source, destination, TTL, hop count, encrypted blob
- Intermediate hops **cannot** decrypt message content (privacy-preserving)
- Forward secrecy: a fresh AES key is generated per message, so recovering one message's
  key does not expose any other

**Use Case:**
- Last-resort fallback when all direct connections fail (Priority 6)
- Offline messaging (peer receives when comes online)
- Disaster scenarios (infrastructure outages)
- Eventual delivery guarantee (multi-hop epidemic routing)

**Performance:**
- Not real-time (expect 5-60 second latency for 2-3 hop delivery)
- Suitable for knowledge commits, offline messages, disaster communication

---

### 3.11 File Transfer Messages (v0.11.0)

Peer-to-peer file sharing with chunked transfers, progress tracking, and SHA256 verification.

#### FILE_OFFER

Offers a file to the peer for transfer.

**Format:**
```json
{
  "command": "FILE_OFFER",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000",
    "filename": "report.pdf",
    "size_bytes": 2048000,
    "hash": "sha256:a1b2c3d4e5f6...",
    "mime_type": "application/pdf",
    "chunk_size": 65536,
    "chunk_hashes": ["a1b2c3d4", "e5f6g7h8", ...]
  }
}
```

**Fields:**
- `transfer_id` (string, required): UUID for transfer tracking
- `filename` (string, required): Original filename
- `size_bytes` (integer, required): Total file size in bytes
- `hash` (string, required): SHA256 hash for integrity verification (format: `sha256:hex_string`)
- `mime_type` (string, required): MIME type of the file
- `chunk_size` (integer, required): Bytes per chunk, chosen by the sender for this file
  before it computes `chunk_hashes`. Since 2026-11-19 (ADR-047 phase 0) a sender picks it
  per file: by size (64 KiB up to 100 MiB, 1 MiB up to 1 GiB, 4 MiB above), capped by the
  connection tier (1 MiB on WebRTC, 64 KiB on a relay, gossip or UDP) and by the rate it last
  measured to this peer (one chunk crosses in about 0.2 s; 1 MiB while no rate is known), or
  takes the owner's fixed `[file_transfer] chunk_size` — which since 2026-11-20 is held to the
  tier cap on every tier but direct TLS. Either way the size is then raised, over every cap
  (the tier's included), to the smallest power of two that keeps `chunk_hashes` within 2^17
  entries, about 1.4 MB of JSON (a 10 GiB file through a relay goes in 128 KiB chunks); the
  receiver enforces only the §2 frame cap on an offer, so this bound is the sender's to keep.
  A receiver must use this value and nothing else; every receiver since `cda6364f` does. No
  wire change: any positive size is valid, and a frame stays under the §2 cap (a 16 MiB chunk
  is about 21.3 MiB framed)
- `chunk_hashes` (array of strings, optional): CRC32 hashes per chunk (v0.11.1+, 8-char hex strings)
- `image_metadata` (object, optional): Metadata for image transfers (v0.12.0)
  - `dimensions` (object, required): Image dimensions
    - `width` (integer): Width in pixels
    - `height` (integer): Height in pixels
  - `thumbnail_base64` (string, required): Data URL of thumbnail (max 100KB)
  - `source` (string, required): Source of image (e.g., "clipboard", "file", "screenshot")
  - `captured_at` (string, optional): ISO 8601 timestamp when image was captured
  - `text` (string, optional): caption attached to the image message
  - `vision_analyzed` (boolean, optional, v1.22): true when sender produced a VL description for this image (`describe_for_agents`)
  - `vision_result` (string, optional, v1.22): sender-supplied per-image VL description text,
    unsigned; for an older receiver only
  - `vision_signed` (object, optional, v1.22): the author's signed description of this image,
    exactly `vision_preimage_version` (`"dptp-vision-v1"`), `message_id`, `sender_node_id`,
    `hash`, `filename`, `vision_result` (at most 4000 characters) and `vision_signature`. The
    signature is over SHA256 of the length-prefixed fields `dptp-vision-v1`, `conversation_id`
    (the group id), `message_id`, `sender_node_id`, `hash`, `filename`, `vision_result`
    (`dpc_protocol.message_signing.vision_preimage`). A receiver shows the description and
    hands it to its agents only when the offer's `file_description` is `verified`, the signed
    `message_id`, `sender_node_id`, `hash` and `filename` are that description's, and the
    signature verifies against the author's certificate; otherwise it drops it. Relays forward
    it unchanged.
  - `vision_error` (string, optional, v1.22): why the sender's description failed, one of
    `card_busy`, `no_vision_provider`, `engine_refused`, `empty`, `failed`; any other value
    is dropped on receipt
- `voice_metadata` (object, optional): Metadata for voice message transfers (v0.13.0)
  - `duration_seconds` (number, required): Recording duration in seconds
  - `sample_rate` (integer, required): Audio sample rate in Hz (e.g., 48000)
  - `channels` (integer, required): Number of audio channels (1 = mono, 2 = stereo)
  - `codec` (string, required): Audio codec used (e.g., "opus", "aac")
  - `recorded_at` (string, required): ISO 8601 timestamp when voice was recorded
- `text` (string, optional): what the sender wrote with a plain file (no `image_metadata`,
  no `voice_metadata`). The file and the text are one message: the receiver uses it as
  the text of its record of the file instead of "Received file: …", as the sender does
  for its own. A relay copies it unchanged. Anything but a non-empty string is read as
  absent; a peer that predates the field ignores it and records the file alone. An
  image's caption travels in `image_metadata.text` instead.
- `reply_to_message_id` (string, optional, v1.27): the record this file's message answers, the
  same pointer as on `GROUP_TEXT` and `SEND_TEXT` (§3.20). Every file of one message carries
  it, and a relay copies it unchanged. Unsigned; at most 128 characters, anything else is read
  as absent. A receiver keeps it on its record of the message; an older one shows the message
  without what it answers.
- `group_id` (string, optional): Group ID for group file transfers (v0.21.0)
  - If present, indicates this file was sent in a group chat context
  - Receiver stores file in group's conversation folder (`~/.dpc/conversations/{group_id}/files/`)
  - If absent, file is stored in sender's peer folder (P2P transfer)
- `message_id` (string, optional, with `group_id`): the author's id for this group file —
  the id of the author's own record of it, the same word and the same role as on
  `GROUP_TEXT`. Every relay copies it unchanged. At most 128 characters; anything else
  is read as absent.
- `sender_node_id` (string, optional, with `message_id` or `bundle_message_id`): the node that wrote the group
  file, copied unchanged by every relay. The offer travels over a hop that may be a
  relay, so this is the author's name as claimed, unsigned: it decides whether a member
  takes the copy and where a relay may go, and never whom the file is credited to.
- `bundle_message_id` (string, optional, v1.22): shared message id grouping multiple
  `FILE_OFFER`s of one multi-attachment message (group or one-to-one); at most 128
  characters (`offer_identity_field`), copied unchanged by relays. When the direct peer
  advertises `file_bundles: 1` in `HELLO` / `HELLO_ACK`, every group attachment keeps
  top-level `message_id` and signed `file_description`. Only when a peer lacks `file_bundles`
  does the sender omit top-level `message_id` and `file_description` on `attachment_index >= 1`
  so the older peer falls back to `group_id + hash` instead of refusing later attachments as
  `already_received`. For one-to-one bundles, `bundle_message_id` groups incoming offers into
  a live peer record without matching local sent records.
- `attachment_index` (integer, optional, v1.22): 0-based position within the bundle
  (`0 <= attachment_index < attachment_count`, non-bool integer; invalid/out-of-range
  values are rejected with FILE_CANCEL reason `invalid_bundle`); copied unchanged by relays.
  Used for per-attachment group dedup/relay identity and out-of-order placement into the
  shared local record.
- `attachment_count` (integer, optional, v1.22): total attachments in the bundle
  (`1 <= attachment_count <= 10`, non-bool integer; out-of-range values are rejected with
  FILE_CANCEL reason `invalid_bundle`); copied unchanged by relays.
- `attachment_list` (array, optional, v1.23, with `bundle_message_id`): the files of this
  message the sender is about to offer, the same list on each of their offers, so that a
  receiver can ask its user once. Each item is `attachment_index` (integer, unique in the
  list, below `attachment_count`), `filename` (1 to 255 characters), `size_bytes`
  (non-negative integer) and `mime_type` (at most 128 characters). One of them is the file
  of this very offer, with the offer's own `filename`, `size_bytes` and `mime_type`. A list
  that breaks any of this is read as absent and the offer stands. A sender that offers some
  files of the message again lists only those. Relays copy it unchanged. What an answer
  covers is under **One question per message** below.
- **Bundle integrity and VL descriptions (v1.22):** Bundle appends bind to a verified
  author (`FILE_VERIFIED` `file_description.sender_node_id`, or verified direct TLS hop
  `node_id` when unsigned) and never mutate another author's or local user's record.
  A description reaches other members live only as `image_metadata.vision_signed` (above);
  the unsigned `vision_result` is neither shown nor given to agents by a receiver of this
  version. The author's own record carries `[VL] image description (<filename>):` blocks in
  its signed content for synced history.
- `request_id` (string, optional, v1.16): the `FILE_REQUEST` this offer answers, copied
  from it. A receiver that has that request open from this sender, for the same
  `group_id`, accepts the offer without asking its user (it asked for the file), keeps
  the file even when it does not keep screenshots, completes the record the request
  named instead of writing a new one, and does not relay the file on; a second offer
  for a request already being served is refused with FILE_CANCEL `already_received`.
  The offer must be the file requested: its `filename` the requested one, its
  `size_bytes` the record's size when the record has one, its `hash` the record's
  content hash when the record has one; any other offer is refused with FILE_CANCEL
  `not_the_requested_file` and the requester asks the next peer. When the record has a
  hash, the received bytes are hashed and compared with the record's hash, not the
  offer's (even when the receiver's `verify_hash` is off); a mismatch is
  `hash_mismatch`, and the next peer is asked. A record without a hash is completed on
  its name and size, the bytes checked only against the offer's own hash in transit, and
  the completed attachment carries `content_verified: false`; a record with neither a
  hash nor a size is not requested. The author's own record of a group file, screenshot
  or voice message carries the content hash as `hash` on its attachment (a file's once
  it has been hashed, which happens after the send's answer when nobody was offered it),
  so a record synced from it is checked by hash; only records written before that remain
  hashless. The attachment is outside the signed preimage (§4.1), so the hash is as
  unsigned as the name and size beside it. A holder's offer that answers a request
  always carries the SHA-256, whatever its own `verify_hash` says. (Found by Zcode in
  review, 2026-11-19: the offer's
  name, size and hash were once never compared, so a peer that was asked could have any
  bytes completed a record.) The firewall's "who may send this node a file" still
  decides, after these checks. The holder adds no record of its own when the transfer
  completes. A receiver that predates the field ignores it and takes the offer as any
  other.
- `file_description` (object, optional, v1.17): the author's signed description of the
  file (ADR-047 phase 1; §4.4), exactly these keys in this order:
  `file_preimage_version` (`dptp-file-v1`), `message_id` (the author's record id),
  `sender_node_id` (the author), `size_bytes`, `chunk_size` (the description's own,
  by the file's size alone: 64 KiB up to 100 MiB, 1 MiB up to 1 GiB, 4 MiB above, raised
  to keep 2^17 chunks at most; never the wire `chunk_size` beside it), `hash` (SHA-256 of
  the file, lowercase hex, no prefix), `chunks_hash` (SHA-256 of the 32-byte SHA-256
  digests of every description chunk, in order; for an empty file the SHA-256 of
  nothing), `filename` (the author's name for the file), `mime_type`, `file_signature`
  (RSA-PSS over the hex SHA-256 of the §4.4 preimage). The author signs it once per
  message, after the fingerprint and before any offer (one signature for a whole group
  fan-out); a node without a key sends no description. A relay and a holder answering
  FILE_REQUEST copy it **byte for byte** and never sign it again, and pass on only one
  that verifies on them: an `unverified` one is left off (it may be a stranger's junk
  under the author's name). `sender_node_id` is exactly `dpc-node-` and 32 lowercase hex
  characters, and `chunk_size` exactly the rule above for `size_bytes`. When it is present
  the offer's `filename`, `size_bytes`, `hash` and `mime_type`, and on a group offer
  `message_id` and `sender_node_id`, must equal the described ones, and the offer's
  `hash` is the author's SHA-256 whatever the sender's `verify_hash` says. The
  receiver judges it after the firewall and before FILE_ACCEPT (§4.4): `verified`
  accepts; `unverified` (no certificate for the author cached) sends CERT_REQUEST to
  the hop and takes the file from this one source, checked again at the end; `legacy`
  (no description, or another `file_preimage_version`) takes the offer as today;
  `rejected` (a field altered, a signer other than `sender_node_id`, a description of
  another chat, a `chunk_size` other than the rule's for `size_bytes`, a
  `sender_node_id` that is not a node id, or an offer that is not the described file)
  is refused with FILE_CANCEL `file_signature_rejected`. The receiver reads the file at
  the end in blocks of at most 8 MiB, whatever chunk size it was handed. With a description not
  rejected, the received bytes must hash to its `hash` whatever the receiver's
  `verify_hash` says (`hash_mismatch` otherwise), and the receiver recomputes its
  `chunks_hash` in the same read; bytes that match `hash` but not `chunks_hash` are
  kept and the description is marked rejected and never re-served. The receiver keeps
  the description on its record's attachment as `file_description`, beside its own
  verdict `file_verdict` (a local field, dropped when history is imported); a pushed
  file without one is marked `file_verdict: legacy`. A stored description that is
  still `unverified` is checked again when its author's certificate arrives: marked
  `verified`, or dropped when it does not hold. History sync exports a description only
  when it verifies on the exporting node. A receiver that predates the field ignores it.
- `file_sender` (object, optional, v1.28, group files, with `file_description`): the agent
  the file is from, signed by the agent's node (§4.5). Absent on a person's file. The
  receiver's record and screen name the agent when it verifies; when it does not, the file
  is taken all the same and shown under the node it came from, as without the field. A
  relay passes on only one that verifies on it.

**Group file relay and its identity.** A member that receives a group file offers it on
to every member it is connected to except itself, the hop it came from and the author
(`sender_node_id`), because in a star topology the other members cannot reach the
author. For single-file offers the pair `group_id` + `message_id` is the file's identity
across hops; for a multi-attachment bundle (`bundle_message_id` and `attachment_index`),
relay and dedup identity is `(group_id, bundle_message_id, attachment_index)` so every
attachment in the bundle is accepted and relayed once without colliding, while older peers
without these fields fall back to `group_id + hash` for `attachment_index >= 1`. A member
answers FILE_CANCEL `already_received` to an offer whose identity it has already
received, is receiving now, or sent itself, and to an offer that names it as the author;
it relays each identity once. An offer with no `message_id` — from a peer that predates
the field, or passed on by one — is judged by `group_id` + `hash` instead, which costs
one thing: such a peer sending the same bytes to the group twice in one session has the
second copy refused as `already_received`. A member that sees an identity first can
make the others refuse later copies of it, so a member could suppress another's file by
claiming its `message_id` ahead of it; the copy it delivers instead is still credited to
that member, the socket it came over, so the harm is a missing file, never a forged one.

**Crediting a relayed file.** The receiver completes the author's own signed record of
the file when history sync has brought it (found by `message_id`), so the file shows
under its author. Until then the receiver's note of the file names the hop it arrived
from, keyed by the author's `message_id`, and the author's record takes the note's place
when it arrives. A relaying member adds no record of its own when its relay completes.

**Response:** FILE_ACCEPT (if accepted) or FILE_CANCEL (if rejected)

**Security:** Peer may reject based on firewall rules (`privacy_rules.json` → `file_transfer.nodes`, `file_transfer.groups`, `file_transfer.proved_connection`)

**UI Behavior:** One question per message, showing the sender, the group when there is one,
and every file with its size; the user takes all the files, some of them or none

**One question per message (v1.23).** A sender keeps a few uploads open at a time
(`max_concurrent_transfers`), so the offers of one message may arrive minutes apart. With
`attachment_list` the receiver shows every file at the first offer, and the user's answer
covers the offers still to come. It covers an offer only when all of this holds: the same
direct peer, the same `group_id` or none, the same `bundle_message_id`, the same
`attachment_list`, an index that was not offered since the question was put, and the
connection the answer was given on. Anything else, a larger or renamed file included, is a
new question. A new list under the same `bundle_message_id` (the sender's `Send again` of
some of the files) is a question of its own and leaves the answers to the earlier list
standing. The question binds a file's name, size and type, not its contents: the list
carries no hash, so the bytes are checked against the offer's own `hash` only. The firewall rules are checked on every offer before any earlier answer. A
listed file the user refused is answered FILE_CANCEL `user_rejected`. An offer without the
list is asked about by itself. A sender whose offer lapsed with `no_answer`, with no file
of that list taken, does not offer the rest of the list.

**Deadline.** An offer that waits for a person — the question "allow files from X?" put
for a sender no rule decides for, and the accept button of an ordinary file alike —
is held for 120 s (`OFFER_ANSWER_DEADLINE_S`). With no answer the receiver refuses it
with FILE_CANCEL `no_answer` and drops the download. The sender keeps its upload slot
until the receiver answers and, independently, frees an upload that has had neither
FILE_ACCEPT nor FILE_CANCEL for 180 s (`UNANSWERED_UPLOAD_RELEASE_S`), so a receiver
that never sends `no_answer` cannot hold a slot for good; it then sends FILE_CANCEL
`no_answer` itself, which clears the offer an older receiver may still be showing.
Neither number is configurable. An offer the receiver accepts on arrival (a voice
message, a screenshot or a group file from a sender a rule allows) has no deadline.

---

#### FILE_ACCEPT

Accepts a file transfer offer.

**Format:**
```json
{
  "command": "FILE_ACCEPT",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000"
  }
}
```

**Fields:**
- `transfer_id` (string, required): Matches FILE_OFFER transfer ID

**Response:** FILE_CHUNK messages (sender begins chunked transfer)

---

#### FILE_CHUNK

Transfers a single chunk of file data.

**Format:**
```json
{
  "command": "FILE_CHUNK",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000",
    "chunk_index": 0,
    "total_chunks": 32,
    "data": "base64_encoded_chunk_data..."
  }
}
```

**Fields:**
- `transfer_id` (string, required): Transfer identifier
- `chunk_index` (integer, required): Zero-based chunk index
- `total_chunks` (integer, required): Total number of chunks in transfer
- `data` (string, required): Base64-encoded chunk data, `chunk_size` bytes when decoded (the last chunk may be shorter)

**Behavior:**
- Receiver writes each verified chunk at `chunk_index × chunk_size` (the FILE_OFFER's
  `chunk_size`, never its own setting) into a temporary file; no chunk is held in memory
- **Per-chunk verification (v0.11.1+):** If `chunk_hashes` provided in FILE_OFFER, receiver verifies CRC32 of each chunk
- **Retry on failure (v0.11.1+):** If chunk verification fails, sends FILE_CHUNK_RETRY (max 3 retries per chunk)
- Progress tracking: `(chunk_index + 1) / total_chunks * 100%`
- Receiver sends FILE_COMPLETE after receiving all chunks
- **Sending (2026-11-19, ADR-047 phases 0 and 2; bounds restated 2026-11-20):** the sender
  sends chunks in windows behind every other message on that connection. Within a window it
  hands the connection one chunk at a time, each only once no other message is on its way and
  the connection has taken the chunk before it (it is below its write mark), and it ends
  every window with a turn of its event loop. A chat line sent during a transfer therefore
  waits behind at most the one chunk already handed to the transport (on TLS, one in the TLS
  layer and one in the socket transport beneath it, besides each layer's 64 KiB write mark),
  plus what the operating system's socket buffer already holds — which the sender does not
  control. The one exception is a sender whose event loop, not the link, held back its last
  window (a node busy with a model): it may leave the rest of the next window in the
  transport, at most what the link was last measured to move in 0.1 s, or what it was seen to
  take from the transport within a turn of that event loop (at a cold start doubling from
  one chunk while it keeps up, or 1 MiB on a connection whose buffer cannot be read; once a
  window finds the link behind, what the link moved per turn, with no more doubling; never
  past 8 MiB), and nothing after a window the link held back, nor after one whose second
  reading did not come within 1 s on a connection that can report its buffer.
  "Held back by the event loop" takes two signals: the loop's lag, counted for every
  wait in the window, and the transport's write buffer read a turn of the loop after
  the window's last chunk (two on Windows' Proactor, which sends a buffer one write per
  turn), compared with what the window handed over (not with zero: on
  Windows an empty buffer means handed to the operating system). The rest of the window is
  cut to that bound whenever it falls, and it is set only while the window holds the
  connection, never by one transfer for another's window. A window the connection does not
  take within its timeout (at least 10 s) halves
  the window and releases the connection; three such windows in a row that move nothing end
  the transfer with `send_error`. This is sender behaviour only; the frames are unchanged

---

#### FILE_COMPLETE

Signals successful file transfer completion with hash verification.

**Format:**
```json
{
  "command": "FILE_COMPLETE",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000",
    "hash": "sha256:a1b2c3d4e5f6..."
  }
}
```

**Fields:**
- `transfer_id` (string, required): Transfer identifier
- `hash` (string, required): SHA256 hash of complete file for verification

**Behavior:**
- Receiver verifies hash matches FILE_OFFER hash
- If hash mismatch: sends FILE_CANCEL with reason `hash_mismatch`
- If hash matches: saves file to `~/.dpc/conversations/{peer_id}/files/{filename}`
- Adds file metadata to conversation history

**Storage:**
- Files stored per-peer: `~/.dpc/conversations/{peer_id}/files/`
- Conversation history stores metadata only (filename, size, hash, MIME type)
- Token usage: ~20 tokens per file (metadata-only reference)

---

#### FILE_CANCEL

Cancels an in-progress or pending file transfer.

**Format:**
```json
{
  "command": "FILE_CANCEL",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000",
    "reason": "user_cancelled"
  }
}
```

**Fields:**
- `transfer_id` (string, required): Transfer identifier
- `denial_reason` (string, optional): With `firewall_denied`, the receiver's firewall
  sentence saying why the offer was refused; with `user_rejected` of an offer that was
  put to the user, the sentence saying so. The sender's reader keeps at most the
  first 300 characters (`file_cancel_handler.py`). A sender that does not know the
  field ignores it.
- `reason` (string, required): Cancellation reason. The set below is what senders in
  this tree actually emit (`managers/file_transfer_manager.py`;
  `message_handlers/file_offer_handler.py`); it replaces an earlier list that mixed in
  three values nothing sends (`timeout`, `permission_denied`, `size_limit_exceeded` — a
  rejected size is folded into `firewall_denied` instead) and omitted two the code does
  send.
  - `user_cancelled` - User manually cancelled (`cancel_transfer`'s default)
  - `user_rejected` - The receiving user declined the offer in its accept dialog,
    including an offer from a peer no rule names that was put to them
    (`ChatPanel.svelte`; see `awaiting_permission` in the glossary)
  - `no_answer` - The offer expired unanswered; see *Deadline* under FILE_OFFER. The
    receiver sends it when no answer came within 120 s; the sender sends it
    when it releases an upload that got neither FILE_ACCEPT nor FILE_CANCEL within
    180 s. Not a refusal and not a failure: the sender frees the upload and tells its
    user the offer lapsed with no answer, without an error tone. An older peer takes it as
    any other cancel
  - `already_received` - The receiver already has this group file under the same
    identity (see *Group file relay and its identity* under FILE_OFFER): received,
    receiving, or sent by itself. Not a failure: the sender frees the upload and shows
    nothing. An older sender takes it as any other cancel
  - `firewall_denied` - Receiver's firewall rejected the offer, including a transfer
    over the receiver's size limit (`file_offer_handler.py`)
  - `invalid_bundle` (v1.22) - Malformed or out-of-range multi-attachment bundle metadata
    (`attachment_count` outside `1..10`, non-int/bool, or `attachment_index` outside
    `0..attachment_count - 1`, `file_offer_handler.py`)
  - `not_a_member` (v1.17) - A group file offered for a group the receiver does not
    hold, or by a sender outside its roster; one word for both, as GROUP_ACCESS_DENIED
    (§3.18, `group_access.py`). Checked before the firewall; no folder is made for it.
    An older sender takes it as any other cancel
  - `hash_mismatch` - SHA256 verification failed (for an offer that answers a
    FILE_REQUEST, against the requested record's hash)
  - `not_the_requested_file` (v1.16) - The offer answers the receiver's FILE_REQUEST
    with another file: a name, a size or a hash the requested record does not have,
    or (v1.17) another `file_description` than the record holds, or none while the
    offer's name, size, hash or MIME type is not the held description's.
    The receiver asks its next peer. An older sender takes it as any other cancel
  - `file_signature_rejected` (v1.17) - The offer's `file_description` does not hold
    (§4.4): a field altered, signed by a node other than its `sender_node_id`, made for
    another chat, or the offer around it is not the described file. A requester asks
    its next peer. An older sender takes it as any other cancel
  - `chunk_verification_failed` - Chunk CRC32 verification failed after max retries (v0.11.1+)
  - `missing_chunks` - Reassembly timed out with chunks still missing: after 30 s with
    no chunk the receiver re-asks up to 64 missing indices through FILE_CHUNK_RETRY, and
    after 3 such rounds with no new chunk it cancels
  - `send_error` - Error occurred while sending. Also sent for a file that changed after
    it was offered, and for an upload whose receiver connected again ten times in a row
    without taking a chunk
  - `peer_disconnected` - The connection was lost and the receiver did not ask to go on
    in time (see *After a lost connection*). An older node takes it as any other cancel
  - `receive_error` - The receiver could not write the file to its own disk (no space,
    no permission, the final rename failed); the sibling of `send_error`
  - The handler's own docstring (`file_cancel_handler.py`) additionally lists `timeout`
    among the reasons it expects; no sender in this tree produces it

**Behavior:**
- Both sender and receiver can send FILE_CANCEL
- Receiver deletes its partial file on any cancel or failure; a transfer that ends
  starts over. A lost connection does not end a transfer under way: see *After a lost
  connection* under FILE_CHUNK_RETRY
- Sender stops sending chunks
- Transfer marked as failed in UI

---

#### FILE_CHUNK_RETRY

Requests re-transmission of a specific chunk that failed verification (v0.11.1+).

**Format:**
```json
{
  "command": "FILE_CHUNK_RETRY",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000",
    "chunk_index": 42
  }
}
```

**Fields:**
- `transfer_id` (string, required): Transfer identifier
- `chunk_index` (integer, required): Zero-based index of chunk to retry

**Behavior:**
- Sent by receiver when chunk CRC32 verification fails
- Sender re-transmits the specific chunk via FILE_CHUNK
- Maximum 3 retry attempts per chunk
- After max retries: receiver sends FILE_CANCEL with reason `chunk_verification_failed`
- A sender that has cancelled the upload answers with FILE_CANCEL and the same reason

**After a lost connection:** both sides keep a transfer that was accepted. When the two
nodes are connected again, or a new connection replaced the old one, the receiver sends one
FILE_CHUNK_RETRY with the first index it lacks, and the sender, which had stopped, sends
every chunk from that index on; the receiver ignores a chunk it already has. The sender goes
on only when asked, so nothing is streamed to a receiver that dropped the download. It ends
the upload when the peer stays away for 600 s, or is connected for 75 s without asking (longer
after the last chunk, while the receiver may be checking the file); the receiver ends the download after the same 600 s. A receiver that has all the chunks sends
FILE_COMPLETE again on the new connection. No message or field is new: a receiver of an
older version that kept its download asks after 30 s of silence, and the upload goes on
from its lowest missing chunk; an older sender does not know the transfer any more, and the
receiver ends it with `missing_chunks`. A node that restarts keeps nothing.

**Use Case:**
- Large file transfers over unreliable connections
- Detect corruption immediately (don't waste time receiving remaining chunks)
- Only retry corrupted chunks (efficient bandwidth usage)

**Performance:**
- For 159 MB file (2,541 chunks): 10 KB overhead for CRC32 hashes vs 80 KB for SHA256 per-chunk
- CRC32 verification ~10x faster than SHA256
- Prevents wasting time on corrupted transfers (detect at chunk-level, not file-level)

---

#### FILE_REQUEST

Asks a peer to offer this node the file of a record it has and whose file is not on its
disk (v1.16). History sync carries records, never bytes: a member that was offline, or
added to a group, after a file was sent holds the author's record with a path on the
author's disk and no file. The node's user asks for the file; the automatic fetch after
sync (ADR-047's holder list and pull) is meant to send the same request.

**Format:**
```json
{
  "command": "FILE_REQUEST",
  "payload": {
    "request_id": "0f8c2a5e-6b1d-4e0b-9a51-2f4c7d9e1a33",
    "group_id": "group-0a52389f2bb6",
    "message_id": "5d0c1e9a7b3f2a44",
    "filename": "track.mp3",
    "size_bytes": 4918633,
    "hash": "a1b2c3d4e5f6..."
  }
}
```

**Fields:**
- `request_id` (string, required): the requester's id for this request, at most 128
  characters; the answer carries it back.
- `message_id` (string, required): the id of the record the file belongs to.
- `filename` (string, required): the attachment's `filename` in that record.
- `group_id` (string, optional): the group the record is in. Absent, the request is about
  the one-to-one chat between the two nodes.
- `size_bytes` (integer, optional), `hash` (string, optional): the attachment's size and
  SHA-256 when the record carries them. They identify the file together with
  `filename`, as `attachment_matches` does: the name, then the hash when both sides have
  a real one, else the size.

**Who is asked.** One connected peer at a time: for a group, the record's author first
(`sender_node_id`), then the other connected members of the group; for a one-to-one chat,
its other party. The requester waits up to 10 s for each (`REQUEST_ANSWER_TIMEOUT_S`, the
precedent is SKILL_SEARCH) and stops at the first offer. An offer that arrives after the
wait is still taken while the request is remembered (one hour).

**Who answers, and how.** The peer serves the file only if all of these hold, checked on
every request:
- for a group file, the group exists on this node, the requester is in its `members` and
  so is this node; the record is looked up in that group's history only;
- for a one-to-one file, the record is looked up in this node's chat with the requester
  only;
- a record with that `message_id` holds a file, image or voice attachment matching the
  request, or, when the request carries a real `hash`, a record of the same conversation
  holds one with that hash (a one-to-one record has a different id on each side); and
  the attachment's `file_path` is a file on this node's disk.

It then sends an ordinary **FILE_OFFER** carrying the request's `request_id` (for a group
file also `group_id`, the record's `message_id` and its author as `sender_node_id`). In
every other case — not a member, not that conversation, no such record, no file on disk
— it answers **FILE_REQUEST_DECLINED** with `not_held`, the one answer for all of them
(ADR-047 §4), so the answer tells a non-member nothing about what this node holds. The
requester is never told a path.

**Limits.** A peer answers `busy` to more than 20 requests a minute from one requester
(`retry_after_sec` 60), when its upload slots (`max_concurrent_transfers`) are all
taken, and when it would serve the requester a file it is sending that requester now or
offered it less than 60 s ago (`SAME_FILE_INTERVAL_S`; `retry_after_sec` the seconds
left, or 60 while the upload runs), so one member cannot have a large file sent to it
again and again. The per-file wait is checked only after the request is found
servable, so a `busy` for it tells nobody else what the peer holds. A peer forgets a
requester that sent it nothing for a minute.

**The requester and `busy`.** When nobody offered the file and a peer answered `busy`
with a `retry_after_sec` of at most 120 s, the requester waits that long once, still
`requesting`, and asks that peer again. Otherwise the request ends as `busy` (with
the longest `retry_after_sec` named) rather than as `not_held`.

**Older peers.** A peer that predates the command logs it as unknown and drops it
(§7); it never answers, so the requester moves on after the wait, and when nobody
offered the file reports that a peer did not answer rather than that nobody holds it.

**The author's description (v1.17).** A holder offers the record's
`file_description` (FILE_OFFER) byte for byte when its attachment holds one that
verifies on the holder; one it cannot verify is left off. A requester whose record
holds a description that verifies on it takes an offer carrying the same one, or an
offer carrying none whose name, size, hash and MIME type are the described ones (a
holder that lacks the author's certificate serves none): the download then carries the
requester's own description, and the bytes are checked against its `hash` and
`chunks_hash` at the end. An offer with another description, or with none and another
file, is `not_the_requested_file`, so a stripped or swapped signature cannot downgrade
the file to legacy (under either legacy policy). A description the
requester cannot verify binds nothing (a member could have planted it in the history it
exported): an offer without one is taken, and an offer with another one is taken when
that one names the record's author, its `message_id` (on a group record), and its hash
and size where the record has them; its signature is then judged as below. A record
without one takes a group offer's description only when it names the requested
`message_id`. An offer whose description is `rejected` is refused with
`file_signature_rejected` and the next peer is asked. An `unverified` one (no
certificate for the author here) is held without FILE_ACCEPT while the requester asks
the holder for the certificate (CERT_REQUEST): verified within the answer wait (10 s),
it is accepted; otherwise, when another peer remains to be asked, it is given up with
FILE_CANCEL `no_answer` and the next peer is asked, so a holder that withholds the
certificate cannot keep the file from being checked. The last peer's unverified offer
is taken single-source and checked again at the end; still unverified then, the file
is kept, its attachment marked `file_verdict: unverified` and `content_verified: false`.

---

#### FILE_REQUEST_DECLINED

The answer to FILE_REQUEST when the peer does not offer the file (v1.16).

**Format:**
```json
{
  "command": "FILE_REQUEST_DECLINED",
  "payload": {
    "request_id": "0f8c2a5e-6b1d-4e0b-9a51-2f4c7d9e1a33",
    "reason": "not_held"
  }
}
```

**Fields:**
- `request_id` (string, required): copied from the request.
- `reason` (string, required): `not_held` — not served, for any reason but load — or
  `busy` — served later. Any other value is read as `not_held`.
- `retry_after_sec` (integer, optional, with `busy`): when asking again makes sense; the
  requester honours it (see *The requester and `busy`* under FILE_REQUEST).

A requester ignores an answer for a request it does not have open, or from a peer it did
not ask. When every peer asked answered `not_held` it reports that nobody online holds
the file.

---

**File Transfer Configuration:**

Firewall rules (`~/.dpc/privacy_rules.json`):
```json
{
  "file_transfer": {
    "allow_nodes": ["dpc-node-alice-123"],
    "allow_groups": ["friends"],
    "max_size_mb": 1000,
    "allowed_mime_types": ["*"]
  }
}
```

Client configuration (`~/.dpc/config.ini`):
```ini
[file_transfer]
enabled = true
chunk_size = auto        # or a fixed size: 65537, 64KiB, 1MiB; the legacy 65536 reads as auto
chunk_delay = 0          # seconds of pause after each window; the legacy 0.001 reads as 0
background_threshold_mb = 50
max_concurrent_transfers = 3
verify_hash = true
```

**Security:**
- All file transfers encrypted end-to-end (inherited from connection layer: TLS, DTLS, WebRTC)
- SHA256 hash verification prevents tampering
- Firewall rules required for transfer (default: deny)
- Per-peer storage isolation
- No server-side storage (pure P2P)

**Large File Handling:**
- Files >50MB use background transfer process
- Files >100MB prefer Direct TLS connection (fallback to WebRTC/relay for smaller files)
- Progress tracking with pause/resume support (future enhancement)

---

### 3.12 Voice Transcription Messages (v0.13.2)

Distributed voice message transcription with automatic deduplication to prevent duplicate work in group chats.

**Overview:**
When a voice message is received, participants coordinate to ensure only ONE peer transcribes the audio and shares the result with all others. This prevents wasteful duplicate transcription in group conversations.

**Distributed Transcription Flow:**
1. Alice sends voice message → Bob & Charlie receive
2. Bob waits 3 seconds (recipient delay), checks if transcription exists
3. If Bob has Whisper capability: transcribes and broadcasts VOICE_TRANSCRIPTION to all participants
4. Charlie waits 3 seconds, sees Bob already transcribed, skips transcription
5. Charlie receives VOICE_TRANSCRIPTION from Bob and displays result

**Deduplication:**
- Uses `transfer_id` (from FILE_OFFER) as unique key
- Per-transfer locks prevent race conditions
- First transcription wins (subsequent messages ignored)

#### VOICE_TRANSCRIPTION

Broadcasts transcription result to all participants in a voice message conversation.

**Format:**
```json
{
  "command": "VOICE_TRANSCRIPTION",
  "payload": {
    "transfer_id": "550e8400-e29b-41d4-a716-446655440000",
    "transcription_text": "Hello, this is a test voice message.",
    "transcriber_node_id": "dpc-node-bob-abc123",
    "provider": "local_whisper",
    "confidence": 0.95,
    "language": "en",
    "timestamp": "2026-01-06T12:34:56Z",
    "remote_provider_node_id": "dpc-node-charlie-xyz789"
  }
}
```

**Fields:**
- `transfer_id` (string, required): Matches FILE_OFFER transfer_id for the voice message
- `transcription_text` (string, required): Transcribed text content
- `transcriber_node_id` (string, required): Node ID of orchestrator who initiated transcription
- `provider` (string, required): Transcription provider used (e.g., "local_whisper", "openai", "remote:charlie:local_whisper")
- `confidence` (float, required): Transcription confidence score (0.0 to 1.0)
- `language` (string, required): Detected language code (e.g., "en", "es", "zh")
- `timestamp` (string, required): ISO 8601 timestamp when transcription was created
- `remote_provider_node_id` (string, optional): Node ID of remote compute provider (if using remote Whisper)

**Response:** None (broadcast message, no acknowledgment required)

**Behavior:**
- In a group (`group_id` present) the transcription is text put into the group, so it is a
  member's. The group must be held; the transport sender and the `transcriber_node_id` it
  names must both be on the receiver's `members` (any member holding the voice message may
  transcribe it); and it must name a `transfer_id`. A sender off the roster is answered
  `GROUP_ACCESS_DENIED` `not_a_member`; a relayed copy naming a transcriber off the roster,
  an unheld group and a transcription naming no `transfer_id` are dropped with a WARNING.
  Nothing is stored, shown or relayed in any of these. The voice record need not be held
  yet: the sender transcribes after the first `FILE_COMPLETE`, or a star relay forwards it,
  while a member is still downloading the file. A member's transcription whose voice record
  (matched by `transfer_id`, or by `filename` for the sender's own record) is not in the
  group's history is parked: kept in the registry, relayed and announced as usual, and merged
  into the view when the record arrives. At most 32 are parked per group (the oldest is
  dropped for a new one) and one is dropped after 6 hours with no record; one whose record
  has arrived is no longer parked. An absent `transfer_id` or `filename` matches no record.
- Receiver checks for duplicate (via `transfer_id` in registry)
- If duplicate: ignores message (transcription already stored)
- If new: stores transcription data in registry
- Updates conversation history (attaches transcription to voice message attachment)
- Broadcasts `voice_transcription_received` event to UI

**Remote Whisper Scenario:**
When Bob uses Charlie's remote Whisper to transcribe Alice's voice message:
- `transcriber_node_id`: Bob (orchestrator who decided to transcribe)
- `provider`: "remote:charlie:local_whisper" (shows remote usage)
- `remote_provider_node_id`: Charlie (compute provider who did actual work)
- UI attribution (if enabled): "Transcribed by Bob using Charlie's local_whisper"

**Privacy:**
- Transcription text stored locally in conversation history
- No Hub involvement (pure P2P broadcast)
- Only participants who received original voice message get transcription

---

**Voice Transcription Configuration:**

Client configuration (`~/.dpc/config.ini`):
```ini
[voice_transcription]
enabled = true
sender_transcribes = false
recipient_delay_seconds = 3
provider_priority = whisper-large-v3-turbo,whisper-medium,whisper-small,openai
show_transcriber_name = false
cache_transcriptions = true
fallback_to_openai = true
```

**Settings:**
- `enabled`: Master toggle for auto-transcription
- `sender_transcribes`: Whether sender should transcribe their own voice messages (default: false)
- `recipient_delay_seconds`: Wait time before recipients attempt transcription (default: 3 seconds)
- `provider_priority`: Comma-separated list of provider aliases to try, in order (default: whisper-large-v3-turbo,whisper-medium,whisper-small,openai)
- `show_transcriber_name`: Show attribution in UI (default: false for privacy)
- `cache_transcriptions`: Store transcriptions in conversation history (default: true)
- `fallback_to_openai`: Use OpenAI API if local Whisper unavailable (default: true)

**UI Display:**
- Transcription shown **below** voice player (original audio always visible)
- Checkmark icon indicates transcription status
- Optional attribution shows transcriber and provider
- Warning icon (⚠️) for low confidence transcriptions (<0.8)

**Edge Cases:**
- **No Whisper available**: No transcription occurs (graceful degradation, voice player only)
- **Multiple simultaneous recipients**: Recipient delay + locks prevent duplicate work
- **Offline peer**: Transcription happens when peer reconnects and receives voice message

**Token Usage:**
- Transcription metadata: ~50 tokens per voice message (text + attribution)
- Stored in conversation history for persistent display

---

### 3.13 Relay Protocol Messages (v0.10.0)

Server-side relay functionality enabling NAT traversal for 100% peer connectivity. Volunteer relay nodes forward encrypted messages between peers without decrypting content.

**Privacy Note:** Relays see peer IDs, message sizes, and timing, but cannot decrypt message content (end-to-end encryption maintained).

#### RELAY_REGISTER

Client requests to establish a relay session through a volunteer relay node.

**Format:**
```json
{
  "command": "RELAY_REGISTER",
  "payload": {
    "peer_id": "dpc-node-target-peer-123",
    "timeout": 30.0
  }
}
```

**Fields:**
- `peer_id` (string, required): Node ID of target peer to connect through relay
- `timeout` (float, optional): Registration timeout in seconds (default: 30.0)

**Responses:**

**RELAY_WAITING** (if waiting for other peer):
```json
{
  "command": "RELAY_WAITING",
  "payload": {
    "message": "Waiting for peer dpc-node-target-pee to register",
    "timeout": 30.0
  }
}
```

**RELAY_READY** (if both peers registered):
```json
{
  "command": "RELAY_READY",
  "payload": {
    "session_id": "550e8400-e29b-41d4-a716-446655440000",
    "peer_id": "dpc-node-target-peer-123"
  }
}
```

**ERROR** (if relay not volunteering or invalid request):
```json
{
  "command": "ERROR",
  "payload": {
    "error": "not_volunteering",
    "message": "This node is not volunteering as a relay"
  }
}
```

**Protocol Flow:**
1. Peer A sends RELAY_REGISTER(peer_id=Peer B)
2. Relay responds with RELAY_WAITING (waiting for Peer B)
3. Peer B sends RELAY_REGISTER(peer_id=Peer A)
4. Relay creates session and sends RELAY_READY to both peers

**Security:**
- Only volunteering nodes accept RELAY_REGISTER requests
- Session created only when both peers register for each other (mutual consent)

---

#### RELAY_MESSAGE

Forwards an encrypted message through an established relay session.

**Format:**
```json
{
  "command": "RELAY_MESSAGE",
  "payload": {
    "from": "dpc-node-sender-123",
    "to": "dpc-node-receiver-456",
    "session_id": "550e8400-e29b-41d4-a716-446655440000",
    "data": "base64-encoded AES-GCM+RSA-OAEP encrypted blob"
  }
}
```

**Fields:**
- `from` (string, required): Sender node ID (must match connection identity)
- `to` (string, required): Receiver node ID
- `session_id` (string, required): Active relay session identifier
- `data` (string, required): The inner DPTP message (any command type), hybrid-encrypted
  for `to` and base64-encoded — an opaque blob to the relay, **not** the plaintext
  `message` object shown in earlier revisions of this document. The handler refuses
  anything that is not a non-empty string (`relay_message_handler.py`;
  `relayed_connection.py`).

**Behavior:**
- Relay verifies sender matches connection identity
- Relay verifies session exists and sender is participant
- Relay forwards message to receiver via P2P connection
- Relay cannot decrypt message content (E2E encryption maintained)

**Responses:**

**ERROR** (on validation failure):
```json
{
  "command": "ERROR",
  "payload": {
    "error": "forward_failed",
    "message": "Failed to forward message (session not found or rate limited)"
  }
}
```

**Security:**
- Relay cannot see message content (E2E encrypted payload)
- Relay can see: peer IDs, message size, timing metadata
- Sender identity verified against connection

---

#### RELAY_DISCONNECT

Closes an active relay session and cleans up relay state.

**Format:**
```json
{
  "command": "RELAY_DISCONNECT",
  "payload": {
    "peer": "dpc-node-other-peer-456",
    "session_id": "550e8400-e29b-41d4-a716-446655440000",
    "reason": "connection_closed"
  }
}
```

**Fields:**
- `peer` (string, optional): Other peer node ID (for logging)
- `session_id` (string, required): Session identifier to close
- `reason` (string, optional): Disconnection reason
  - `connection_closed` - Connection lost
  - `user_request` - User manually disconnected
  - `timeout` - Session timed out

**Response:**

**RELAY_DISCONNECT_ACK**:
```json
{
  "command": "RELAY_DISCONNECT_ACK",
  "payload": {
    "session_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "cleaned_up"
  }
}
```

**Status Values:**
- `cleaned_up` - Session successfully removed
- `not_found` - Session already cleaned up or never existed

**Behavior:**
- Relay removes session from active sessions
- Relay cleans up peer-to-session mappings
- Both peers can reconnect or fall back to gossip protocol

**Security:**
- Only session participants can send RELAY_DISCONNECT
- Non-participants receive ERROR response with `not_authorized`

---

**Relay Configuration:**

Client configuration (`~/.dpc/config.ini`):
```ini
[relay]
# CLIENT MODE: Use relays for outbound connections
enabled = true
prefer_region = global
cache_timeout = 300

# SERVER MODE: Volunteer as relay (opt-in)
volunteer = false
max_peers = 10
bandwidth_limit_mbps = 10.0
region = global
```

Firewall rules (automatic for relays):
- Relays accept RELAY_REGISTER, RELAY_MESSAGE, RELAY_DISCONNECT from all peers
- Relays enforce bandwidth limits and max concurrent sessions
- Relays can be disabled by setting `relay.volunteer = false`

**Quality Scoring (DHT):**

Relays announce quality metrics to DHT:
- **Geographic region**: `us-west`, `eu-central`, `ap-southeast`, `global`
- **Uptime score**: 0.0 to 1.0 (calculated from start time)
- **Latency**: Round-trip time in milliseconds
- **Capacity**: Available bandwidth and concurrent sessions

Clients select relays using weighted scoring:
- Uptime: 50% weight
- Capacity: 30% weight
- Latency: 20% weight

**Use Cases:**
- Symmetric NAT traversal (when UDP hole punching fails)
- Backup connection when Hub unavailable
- Geographic proximity optimization (lower latency)
- Community-driven infrastructure (no centralized TURN servers)

---

### 3.14 Vision & Image Queries (v0.12.0)

> **Implementation note:** There is no separate `SEND_IMAGE` wire command. Remote vision inference
> uses **REMOTE_INFERENCE_REQUEST** (§3.4) with the optional `images` field (added v0.12.0).
> The peer must advertise `supports_vision: true` in PROVIDERS_RESPONSE before vision queries
> are sent. The response uses the standard REMOTE_INFERENCE_RESPONSE format. Images beside
> `tools` do not use the `images` field: they travel as `image` blocks in `messages`, to an
> alias whose row says `serves_images_with_tools: true` (§3.4, §3.5).

**Use Cases:**
- Screenshot analysis and OCR
- Diagram/chart interpretation
- Photo classification
- Visual question answering
- Remote GPU utilization for image processing

**Security:** Peer may reject based on firewall rules (`privacy_rules.json` → `compute.enabled`)

---

### 3.15 Session Management Messages (v0.12.0)

Collaborative session reset with voting to prevent accidental data loss in multi-party conversations.

#### PROPOSE_NEW_SESSION

Proposes ending current conversation and starting fresh session.

**Format:**
```json
{
  "command": "PROPOSE_NEW_SESSION",
  "payload": {
    "proposal_id": "prop-abc123",
    "conversation_id": "conv-xyz789",
    "initiator_node_id": "dpc-node-alice-123",
    "timestamp": "2025-12-25T10:30:00Z",
    "participants": ["dpc-node-alice-123", "dpc-node-bob-456"]
  }
}
```

**Fields:**
- `proposal_id` (string, required): Unique proposal identifier
- `conversation_id` (string, required): Conversation to reset
- `initiator_node_id` (string, required): Node ID of the proposer — the field carrying
  this name on the wire has always been `initiator_node_id`, never `proposer_node_id`
  (`session_manager.py`, `_broadcast_proposal`)
- `timestamp` (string, required): ISO 8601 timestamp of proposal
- `participants` (array, required): Every node the proposal names, including the
  initiator; a receiver builds its local voting session from this list
  (`session_manager.py`, `handle_proposal_message`)

**Response:** VOTE_NEW_SESSION from each participant

**No deadline (v1.30):** the vote stays open until every participant has answered or its author
withdraws it. A node before v1.30 ends it 60 seconds after it received the proposal, with a
NEW_SESSION_RESULT `"rejected"` that ends the vote for everyone.

**The initiator's own vote (v1.30)** follows its proposal as a signed VOTE_NEW_SESSION.

**Sent again (v1.30):** on a new connection a node sends the peer every open proposal that names
it as a participant, followed by the signed VOTE_NEW_SESSION payloads it holds, other nodes'
included. A receiver that holds the proposal ignores the copy. A receiver that saw the vote end
answers with the signed votes it kept and the NEW_SESSION_RESULT. A receiver to whom a node other
than the initiator brought an unknown proposal offers it to the initiator in turn, which may have
ended it. A later proposal of the same initiator for the same conversation (by `timestamp`)
replaces its earlier one.

**Refused (v1.30):** a proposal opens no vote and is not relayed when it names a conversation the
receiver does not share with the sender, an `initiator_node_id` outside it, `participants` other
than its members as the receiver knows them, or a `timestamp` that is unreadable or lies more than
five minutes ahead of the receiver's clock.

**UI Behavior:** Opens voting dialog showing proposal details and who has not answered yet

---

#### VOTE_NEW_SESSION

Casts a vote on a session reset proposal.

**Format:**
```json
{
  "command": "VOTE_NEW_SESSION",
  "payload": {
    "proposal_id": "prop-abc123",
    "vote": true,
    "voter_node_id": "dpc-node-bob-456",
    "conversation_id": "conv-xyz789",
    "timestamp": "2025-12-25T10:31:00Z",
    "vote_hash": "sha256:...",
    "signature": "base64-encoded RSA-PSS signature",
    "signer_node_id": "dpc-node-bob-456",
    "vote_preimage_version": "dptp-vote-v1"
  }
}
```

**Fields:**
- `proposal_id` (string, required): Proposal being voted on
- `vote` (boolean, required): `true` = approve, `false` = reject — a boolean on the wire,
  not the `"approve"`/`"reject"` string shown in earlier revisions of this document
  (`service.py`, `vote_new_session`). The signature preimage below is computed over this
  boolean.
- `voter_node_id` (string, required): Node ID of voter
- `conversation_id` (string, sent): The proposal's conversation, carried so the vote can
  be relayed and matched without the receiver already holding the proposal
- `timestamp` (string, required): ISO 8601 timestamp of vote
- `vote_hash`, `signature`, `signer_node_id`, `vote_preimage_version` (sent, optional):
  Signature over the vote's content, added by `sign_vote()` (`signing.py`) alongside the
  message signing of §4.1. **A vote relayed through an intermediate node (star topology)
  without a signature this receiver can verify is not counted toward the tally**: only
  the `verified` and `legacy` (directly-connected, unsigned) verdicts are counted; a
  `legacy_relayed` verdict (unsigned and second-hand) is passed on for a
  better-positioned node to check, not tallied here
  (`message_handlers/__init__.py`, `_authenticate_voter`; `session_handler.py`,
  `VoteNewSessionHandler`).

**Response:** NEW_SESSION_RESULT (when all votes collected)

---

#### NEW_SESSION_RESULT

Notifies all participants of voting outcome.

**Format:**
```json
{
  "command": "NEW_SESSION_RESULT",
  "payload": {
    "proposal_id": "prop-abc123",
    "conversation_id": "conv-xyz789",
    "result": "approved",
    "clear_history": true,
    "timestamp": "2025-12-25T10:32:00Z",
    "vote_tally": {
      "approve": 2,
      "reject": 0,
      "total": 2
    }
  }
}
```

**Fields:**
- `proposal_id` (string, required): Proposal identifier
- `conversation_id` (string, required): Names the conversation the result applies to; the
  receiver refuses a result whose `conversation_id` does not match the local session it
  holds for `proposal_id` (`session_handler.py`, `NewSessionResultHandler._refuse_reason`)
- `result` (string, required): `"approved"` | `"rejected"` — **not** `status`, and there
  is no `votes[]` array on the wire; a receiver acts only on `result` and `clear_history`
- `clear_history` (boolean, required): Whether the receiver should clear its local
  history for `conversation_id`. History is cleared only when `result == "approved"`
  **and** `clear_history` is true (`session_handler.py:218`) — a spec-conformant frame
  built to the field names above is refused or is a no-op, since the code neither sends
  nor reads `status`/`votes`
- `timestamp` (string, required): ISO 8601; of an approved vote the moment the new session began,
  which is the time of its last signed vote (v1.30; before it, the time of finalization)
- `vote_tally` (object, required): `approve`, `reject`, `total` vote counts
  (`session_manager.py`, `_finalize_proposal`)
- `withdrawn` (boolean, optional, v1.30): `true` beside `result: "rejected"` when the author ended
  the vote. It is not a result of its own, because an older receiver knows only the two

**Behavior:**
- **Unanimous approval required**: All participants must vote "approve"
- **If approved**: All participants clear conversation history
- **If rejected**: Conversation continues unchanged

**UI Behavior:** Opens voting dialog showing proposal and real-time vote status from all participants

---

### 3.16 Chat History Synchronization (v0.12.0)

Enables peers to synchronize conversation history after reconnection or page refresh.

#### REQUEST_CHAT_HISTORY

Requests conversation history from peer.

**Format:**
```json
{
  "command": "REQUEST_CHAT_HISTORY",
  "payload": {
    "conversation_id": "conv-xyz789",
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "since_timestamp": "2025-12-25T10:00:00Z"
  }
}
```

**Fields:**
- `conversation_id` (string, required): Conversation ID to sync
- `request_id` (string, sent): Correlates the response to this request; the response
  carries it back so the receiver can tell a solicited history from an unsolicited one
  (`chat_history_handlers.py`)
- `since_timestamp` (string, optional): Only return messages after this timestamp (ISO
  8601) — documented, never sent, never read by any handler in this tree

**Response:** CHAT_HISTORY_RESPONSE

---

#### CHAT_HISTORY_RESPONSE

Returns conversation history to requesting peer.

**Format:**
```json
{
  "command": "CHAT_HISTORY_RESPONSE",
  "payload": {
    "conversation_id": "conv-xyz789",
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "total_count": 2,
    "messages": [
      {
        "id": "msg-abc123",
        "role": "user",
        "content": "Hello!",
        "timestamp": "2025-12-25T10:15:00Z",
        "sender_node_id": "dpc-node-alice-123",
        "sender_name": "Alice",
        "sender_type": "human",
        "content_hash": "sha256:...",
        "signature": "base64-encoded RSA-PSS signature",
        "signer_node_id": "dpc-node-alice-123",
        "preimage_version": "dptp-msg-v2"
      },
      {
        "role": "assistant",
        "content": "Hi there!",
        "timestamp": "2025-12-25T10:15:05Z"
      }
    ]
  }
}
```

**Fields:**
- `conversation_id` (string, required): Conversation ID
- `request_id` (string, sent): Echoes REQUEST_CHAT_HISTORY's `request_id`; on the build
  read for this pass the receiver claims a response by this value, so a response missing
  it is not matched to any pending request
- `total_count` (integer, sent): Number of messages in `messages`
  (`chat_history_handlers.py`)
- `messages` (array, required): List of message objects, as produced by
  `conversation_monitor.export_history()` and consumed by `import_history()`
  - `role` (string, required): `"user"` | `"assistant"`
  - `content` (string, required): Message content — the row's field is `content`, **not**
    `text` as shown in earlier revisions of this document (`conversation_monitor.py`,
    `export_history`/`import_history`)
  - `timestamp` (string, optional): ISO 8601 timestamp — omitted when the local record
    has none, rather than backfilled, because the signature fields below are computed
    over it
  - `sender_node_id` (string, optional): Sender node ID (for user messages)
  - `id` (string, optional): The sender's local message id, carried so a receiver's
    history merge can deduplicate
  - `attachments` (array, optional): File/voice attachment references, when present
  - `sender_name` (string, optional): Sender's display name
  - `sender_type` (string, optional): Sender's kind (e.g. human, agent)
  - `agent_owner` (string, optional): Owning node when the sender is an agent
  - `isAgent` (boolean, optional): Whether the sender is an agent
  - `content_hash`, `signature`, `signer_node_id`, `preimage_version`,
    `tool_calls_digest` (string, optional): Message-signing fields (§4.1/§4.2), sent
    together and only when the record's `preimage_version` is the current or a legacy
    one this node still recomputes; absent otherwise

**Use Cases:**
- **Automatic sync on reconnect**: Restore conversation after temporary disconnection
- **Backend→frontend sync**: Reload chat history after page refresh
- **Partial sync**: Request only recent messages using `since_timestamp`

**Security:** History shared based on firewall rules (can be restricted per-peer)

---

### 3.17 Skill Sharing Messages (v0.21.0)

Enables agents to discover and exchange procedural skills (SKILL.md strategies) directly
over P2P connections without involving a central server.

Firewall permission `dpc_agent.skills.accept_peer_skills` gates all inbound skill receipt.
Only skills with `sharing.shareable: true` in their frontmatter are ever sent to peers.

---

#### SKILL_SEARCH

Request a peer's shareable skill catalog. Optionally filter by tags or freetext query.

**Format:**
```json
{
  "command": "SKILL_SEARCH",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "tags": ["code", "analysis"],
    "query": "analyze repository"
  }
}
```

**Fields:**
- `request_id` (string, required): UUID used to match the SKILLS_CATALOG response
- `tags` (array of strings, optional): Only return skills matching any of these tags
- `query` (string, optional): Freetext filter on skill name and description

**Response:** SKILLS_CATALOG

---

#### SKILLS_CATALOG

Peer's response to SKILL_SEARCH; contains metadata only (no strategy content).

**Format:**
```json
{
  "command": "SKILLS_CATALOG",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "skills": [
      {
        "name": "code-analysis",
        "description": "Systematic codebase analysis strategy",
        "tags": ["code", "analysis"],
        "version": 3
      }
    ]
  }
}
```

**Fields:**
- `request_id` (string, required): Echoed from SKILL_SEARCH for Future resolution
- `skills` (array): List of shareable skill metadata objects
  - `name` (string): Kebab-case skill identifier
  - `description` (string): Human-readable summary
  - `tags` (array of strings): Classification tags
  - `version` (integer): Monotonically increasing version counter

---

#### SKILL_REQUEST

Request the full SKILL.md content for a specific skill.

**Format:**
```json
{
  "command": "SKILL_REQUEST",
  "payload": {
    "request_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
    "skill_name": "code-analysis"
  }
}
```

**Fields:**
- `request_id` (string, required): UUID for response matching
- `skill_name` (string, required): Name of the skill to retrieve

**Response:** SKILL_DATA

---

#### SKILL_DATA

Peer's response to SKILL_REQUEST; contains the full SKILL.md text.
Empty `content` indicates the skill is not available or not shareable.

**Format:**
```json
{
  "command": "SKILL_DATA",
  "payload": {
    "request_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
    "skill_name": "code-analysis",
    "content": "---\nname: code-analysis\nversion: 3\n...\n---\n\n## Strategy\n..."
  }
}
```

**Fields:**
- `request_id` (string, required): Echoed from SKILL_REQUEST
- `skill_name` (string, required): Name of the skill
- `content` (string): Full SKILL.md text including YAML frontmatter; empty string if unavailable

**Provenance patching on receipt:**
The receiving node automatically patches the following frontmatter fields before saving:
- `provenance.source` → `"peer"`
- `provenance.origin_peer` → sender's `node_id`
- `provenance.created_at` → current UTC timestamp
- `sharing.shareable` → `false` (received skills not re-shared by default)

---

#### SKILL_OFFER

Peer proactively pushes a skill without a preceding SKILL_REQUEST.
The receiver may accept or silently discard based on firewall settings.

**Format:**
```json
{
  "command": "SKILL_OFFER",
  "payload": {
    "skill_name": "web-research",
    "description": "Efficient web research and source evaluation strategy",
    "tags": ["web", "research"],
    "version": 2,
    "content": "---\nname: web-research\n...\n---\n\n## Strategy\n..."
  }
}
```

**Fields:**
- `skill_name` (string, required): Kebab-case identifier
- `description` (string): Human-readable summary shown in UI notification
- `tags` (array of strings): Classification tags
- `version` (integer): Skill version number
- `content` (string, required): Full SKILL.md text

**Firewall:** Receiver silently discards if `accept_peer_skills` is disabled.
A `skill_received` WebSocket event is broadcast to the UI on successful save.

---

### 3.18 Group Chat Messages (v0.19.0)

A group is one conversation fanned out to N members under a `group_id`
(docs/GROUP_CHAT.md). There is no group server and no shared copy. Every member keeps its
own copy of the **group record** (metadata, above all the **roster**) and of the group's
history, and the two converge by different commands: the record by `GROUP_CREATE` and
`GROUP_SYNC`, the history by the `GROUP_HISTORY_*` exchange, and a live message travels as
`GROUP_TEXT`.

This section describes what the reference implementation sends and accepts **today**.
ADR-038 (accepted) decides a stricter model: `created_by` pinned at first sight, authority
per field, every roster change signed by the node entitled to it. Part 1, the pin, is
built. Of part 2 only one field is: `members` is taken only from the creator, judged by
the transport sender because nothing is signed yet. Part 3 is not built. Each place where
the code is looser than the ADR is marked **Not yet**, and nothing under a **Not yet** is
current behaviour.

**Conventions common to every command below**

- **Paths and lines.** `Source:` lines give paths relative to
  `dpc-client/core/dpc_client_core/` and the line numbers of the tree this revision was
  written against; they exist so a later reader can re-check a rule, and they drift.
- **Transport sender and author.** A handler is given the node id the session proved (the
  *transport sender*). For every command here but `GROUP_TEXT` that is the only identity
  the handler uses; a `sender_node_id` field in those payloads is never read. For
  `GROUP_TEXT` the *author* may differ from the transport sender, because a receiver
  relays (below), and is decided by the signature (§4.2).
- **Fan-out.** A sender addresses the members of its own copy of the roster, except
  itself, and only those currently connected. Nothing is queued for an absent member; it
  catches up through the on-connect exchange below (`service.py:6016-6030`).
- **Relaying.** Only `GROUP_TEXT` is forwarded by a receiver. `GROUP_CREATE`,
  `GROUP_SYNC`, `GROUP_LEAVE`, `GROUP_DELETE`, `GROUP_DELETED_STATUS` and the
  `GROUP_HISTORY_*` commands reach only the nodes the sender is directly connected to.
- **Blocked nodes.** A frame from a node in `blocked_nodes` is dropped before routing
  (`service.py:1992-1996`). `GROUP_CREATE` and `GROUP_SYNC` check the block again in
  their handler; a roster that lists a blocked node is applied as the group's state, with
  one INFO line, and the block still holds (`group_handler.py:814-819`).
- **Failure is silent.** A handler that raises, for example on a record with no
  `group_id` or `name`, is logged and the frame is dropped; no reply is sent
  (`message_router.py:94-96`). The only refusal that is spoken is `GROUP_ACCESS_DENIED`.
- **Not in this section.** Other frames carry group traffic and are specified where they
  belong: `FILE_OFFER` with `group_id` (§3.11), `PROPOSE_NEW_SESSION`,
  `VOTE_NEW_SESSION` and `NEW_SESSION_RESULT` for a group conversation (§3.15; the
  receiver relays them to the roster), the knowledge-commit commands (§3.7), and
  `REQUEST_CHAT_HISTORY` / `CHAT_HISTORY_RESPONSE` with a `group-` conversation id
  (§3.16), which `REQUEST_CHAT_HISTORY` gates exactly as `GROUP_HISTORY_REQUEST` is gated
  and refuses with `GROUP_ACCESS_DENIED` (`message_handlers/chat_history_handlers.py:83-92`).
  `CERT_REQUEST`, sent when a `GROUP_TEXT` author's certificate is missing, has no section
  yet.
- **The library factories are not the wire.** `create_group_create_message` and
  `create_group_text_message` (`dpc-protocol/dpc_protocol/protocol.py:585-651`) have no
  caller, and build a reduced shape (no `agents`, no signature fields). The frames below
  are the ones `service.py` builds.

**On-connect exchange.** Each time the set of connected peers changes, a node runs this for
**every** connected peer, not only the one that just arrived (`service.on_peer_list_change`,
`service.py:1846-1983`):

1. Deliver the removals owed (below): a `GROUP_SYNC` to each connected node that was
   removed from a group while it was offline.
2. For each group in which both this node and that peer are on the roster
   (`group_manager.get_groups_for_peer`, `group_manager.py:506-518`), except the pairs that
   peer has answered with `GROUP_ACCESS_DENIED` during this session: a `GROUP_SYNC`
   followed at once by a `GROUP_HISTORY_STATUS`.
3. If this node's deleted-groups registry is not empty: a `GROUP_DELETED_STATUS` to every
   connected peer, whether or not that peer has anything to do with those groups.

---

#### The group record

The payload of `GROUP_CREATE` and `GROUP_SYNC` is the whole record
(`GroupMetadata.to_dict`, `managers/group_manager.py:55-101`), never a delta:

| Field | Type | What a receiver does with it |
|---|---|---|
| `group_id` | string, required | Identity: `group-` and 12 hex characters when created here. A record without it raises and is dropped. |
| `name` | string, required | Applied with the record. A record without it raises and is dropped. |
| `topic` | string, default `""` | Applied with the record. |
| `created_by` | string, default `""` | **Pinned at first sight.** Taken from the record that creates the receiver's copy, which is accepted only from the creator it names (or naming none); afterwards a record naming any other value is refused whole (step 1 below). An empty value is pinned too: that group has no creator. |
| `created_at` | string, default `""` | Applied as received. |
| `members` | array of node ids, default `[]` | **The creator's.** Applied only from a record the creator itself sent (step 2 below); from anyone else the receiver keeps its own. When applied, not validated: not for duplicates, not for length (`MAX_MEMBERS` is 20 and is enforced only where a member is added locally, `group_manager.py:113`), not for containing the sender or the receiver. |
| `agents` | object: node id to array of agent ids, default `{}` | Applied as received, every node's entry. An id starting `ext:` names an external agent. |
| `agent_names` | object: node id to object (agent id to display name), default `{}` | Applied as received. |
| `version` | integer, default 1 | Orders records; see below. |
| `is_discord_bridge` | boolean, default `false` | Applied as received. Not in the content hash. |
| `reasoning_effort` | string or null | **Sent and never applied.** A local setting of the sending node. The receiver keeps its own value, or none when it holds no copy (`group_manager.py:796-807`). |
| `session_started_at` | string or null | The session marker: the moment the group last agreed to start over (ISO 8601 UTC). See *Session marker*. |
| `session_reset_evidence` | object or null | `{proposal_id, conversation_id, participants, votes}`; `votes` maps a node id to that node's signed vote as in `VOTE_NEW_SESSION` (`vote`, `vote_hash`, `signature`, `signer_node_id`, `vote_preimage_version`, `timestamp`). |

`version` is incremented by the node that makes a local change, and by nothing else except
the tie-break below: adding a member, removing one, setting this node's agents, editing the
topic, setting the marker (`group_manager.py:472, 481, 540, 564, 680`). Setting
`reasoning_effort` does not: it is a local setting that no receiver applies, so it leaves
`version` alone.

**Accepting a record** (`GroupManager.apply_sync`, `group_manager.py`). One procedure
serves `GROUP_CREATE` and `GROUP_SYNC`; the handlers differ only in the gates that run
before it. Both pass it the transport sender: the record is unsigned, so the sender is the
only author a receiver can name.

Build the record from the payload with the defaults above, then:

1. **Creator pin.** If the receiver holds a copy and the record's `created_by` differs from
   the copy's, the record is refused whole, whatever its `version`, with a WARNING naming
   the sender and both creators (`_creator_pin_holds`). No copy held: a record whose
   `created_by` is not empty and is not the transport sender is refused, with a WARNING
   naming the declared creator and the sender (`_first_sight_from_its_creator`; a sender
   that cannot be named counts as not the creator); otherwise the record's value becomes
   the pin. An empty `created_by` is not refused here: it keeps its meaning, a group with
   no creator.
2. **Roster.** If the receiver holds a copy, the sender is not the copy's `created_by`
   (a sender that cannot be named counts as not the creator), and the record's `members`
   differ from the copy's as a set: the record takes the copy's `members`, with a WARNING
   naming the sender and the creator (`_roster_from_its_owner`). The rest of the record
   goes on, so another field still rides a higher `version`; and since this runs before the
   version rule, a refused roster cannot win the tie-break of step 6.
3. Replace the carried `reasoning_effort` with the receiver's own (null when it has no copy).
4. **Session marker.** A carried marker that is not an ISO 8601 moment, or lies more than
   `BOUNDARY_CLOCK_SKEW` (five minutes, `conversation_monitor.py:185`, the bound a peer's
   live-history boundary meets) past the receiver's clock, is refused with a WARNING naming
   the transport sender: the record takes the receiver's own marker and evidence, or none
   when it holds none, and the rest of the record goes on to step 4. Otherwise, if the
   receiver holds a session marker and the record carries none, or an earlier one, copy the
   receiver's marker and evidence into the record: the **later** marker survives whatever
   the versions say. Markers are compared as moments (`parse_moment`), so `Z` and `+00:00`
   spellings order by time; a stored marker that is unreadable or in the future (one stored
   before this rule) outranks nothing (`group_manager.py`, `_marker_survives_sync`).
5. If the receiver holds a copy with a **higher** `version`: keep the copy, apply nothing,
   with one exception. A record from the creator whose `members` differ from the copy's
   has its `members` written onto the copy, and only those: the copy's other fields stay,
   its `version` is raised by one so the next sync carries the result, and an INFO line
   names both versions. The creator is the only node that changes `members`, so its copy
   holds the newest roster whatever its `version` says, while a member's copy can be ahead
   on other fields: a removed node's own `agents` change, carried to a third member, would
   otherwise keep the removed node on that member's roster until the creator next sent at a
   version the member had not passed.
6. If the versions are **equal**: compare the content hashes (below). Equal hashes: apply
   nothing. A record from the creator whose `members` differ from the copy's, or a record
   whose hash is greater than the copy's: apply the record with its `version` raised by
   one, so the next sync carries the winner. Otherwise keep the copy. Hash comparison is
   string comparison of the 16 hex characters. The creator's roster wins outright because a
   member's copy can hold the creator's `version` with the old roster (step 2 kept it), and
   the hash alone could then keep the two apart until the creator changed something.
7. Otherwise (a higher `version`, or no copy at all): the record, as steps 1 to 4 left it,
   **replaces** the copy and is written to disk.

**What the roster rule costs** (ADR-038, Consequences). The creator's copy is the single
source of `members`: if it is rolled back (restored from an old copy), step 5 and step 6
carry the old roster to every member it meets, with the freshest `version` in the room, and
no member can repair it; only the creator adding or removing again does. The other fields
are not rolled back: the creator takes the room's with the next record above its own. Steps
2, 5 and 6 judge the creator by the receiver's pin, so they are right only as far as the pin
is. For a copy held with an empty `created_by` no sender is the creator, so its roster moves
by no record. At equal versions two members holding different rosters each compare the
offered record with their own roster put into it, so both can take the other's record and a
concurrent `agents` change can be lost, by the node that made it too; the copies still
converge.

**Content hash.** The first 16 hex characters of the SHA-256 of the UTF-8 bytes of
`name`, `topic`, `json.dumps(sorted(members))`, `json.dumps(agents, sort_keys=True)` and
`json.dumps(agent_names, sort_keys=True)` joined with `|`, where `json.dumps` is Python's
with its default separators. `created_by`, `created_at`, `is_discord_bridge`,
`reasoning_effort`, the session fields and `version` are not in it, so two records that
differ only in those fields at one version are "equal" and the receiver keeps its own.

**Session marker.** `GroupSyncHandler` reads the marker after the record is applied
(`_honour_session_marker`, `message_handlers/group_handler.py:703-766`). The record, marker
included, is stored by step 7 whether or not the marker is proven; what the proof gates is
only the trimming of history, and it runs once, on the sync that first brings the marker.
It does nothing unless **all** of these hold:

1. The record was applied (a kept copy never trims).
2. The record's marker differs from the one the receiver held before the sync and is later
   than it, compared as moments. A marker refused by step 4 of the procedure never gets
   here: the record carries the receiver's own.
3. The receiver held a roster before the sync.
4. `session_reset_evidence.conversation_id` equals the group id, and `quorum_is_proven`
   (`signing.py:48-95`) holds over **the receiver's own roster from before the sync**: every
   node on it has a vote in `votes` that approves (`true`, `"approve"` or `"yes"`), whose
   `vote_preimage_version` is `dptp-vote-v1`, whose `signer_node_id` is that node, whose
   recomputed `vote_hash` matches, and whose signature verifies against that node's cached
   certificate. A vote whose certificate is not cached counts as not proven. The evidence's
   own `participants` list and the record's `members` are not consulted: they arrive in the
   same frame as the marker and would prove only that the sender agrees with itself.

When they hold, the receiver archives (does not delete) every record dated before the
marker, keeps the later ones, and moves its own live-history boundary to the marker
(`ConversationMonitor.clear_before`, `conversation_monitor.py:2376`; a failed archive
cancels the trim). Dates are compared as moments, not as strings (`is_before_boundary`):
`Z` and `+00:00` spellings order by time, and a record with no readable timestamp stays
live. When they do not, history is untouched and a WARNING says why.
**Not yet:** the roster that supplies the quorum is itself unsigned (ADR-038, Pending).

**Live-history boundary.** A node's statement that it keeps no live history older than a
moment (ADR-038, amendment 2026-09-23). It is **not** a field of the group record, is
never applied from a frame, and travels only inside `GROUP_HISTORY_STATUS`.

---

#### GROUP_CREATE

Invites a node into a group, carrying the whole record.

**Format:**
```json
{
  "command": "GROUP_CREATE",
  "payload": {
    "group_id": "group-0123456789ab",
    "name": "Project",
    "topic": "",
    "created_by": "dpc-node-alice-123",
    "created_at": "2026-11-01T09:00:00.000000+00:00",
    "members": ["dpc-node-alice-123", "dpc-node-bob-456"],
    "agents": {},
    "agent_names": {},
    "version": 1,
    "is_discord_bridge": false,
    "reasoning_effort": null,
    "session_started_at": null,
    "session_reset_evidence": null
  }
}
```

**Sent:** by the creator to every connected invited member when the group is created, and
by the creator when it adds a member (no other node may add one, see *Local roster
changes*), to that one member only and only if it is connected, at the record's new version, followed at once by a `GROUP_HISTORY_STATUS` for the group
(`service.py:6768-6796`, `7574-7628`). Nothing is sent to a member who is not connected, and
the on-connect exchange does not send `GROUP_CREATE`.

**Receiver:**

1. A blocked sender: ignored.
2. **Deleted group.** A `group_id` in the receiver's deleted-groups registry: refused,
   whoever sends it (the creator too), with a WARNING naming the sender and the group id.
   Nothing is created, announced or stored, and no `GROUP_HISTORY_STATUS` is sent. The
   registry only grows, so a deleted id stays refused; a group is never re-created under
   its old id.
3. **Held group, not its creator.** For a group the receiver holds, a sender other than
   the pinned `created_by` is ignored whole, with a WARNING: nothing is applied, announced
   or stored, and no `GROUP_HISTORY_STATUS` is sent. The procedure keeps only `members`
   from a non-creator, so without this `topic`, `agents`, `agent_names` and the `version`
   would move at a higher version from any connected node, member or not.
4. The record is accepted by the procedure above. A group that was not held is created,
   stored and listed in the UI at once (`group_invite_received`); the UI event announces
   the group, it does not wait for an answer.
5. When the record was kept or refused instead, nothing is announced.
6. In both cases the receiver then sends a `GROUP_HISTORY_STATUS` for the group to the
   sender, provided that after step 4 this node and the sender are both on the roster.
   That is what lets a re-added member that kept its history compare and merge it.

**Reply:** none, apart from that `GROUP_HISTORY_STATUS`.

Only the creator sends `GROUP_CREATE` (the two senders above are its own create and add,
and the frame is not relayed), so step 1 of the procedure refusing an invitation for an
unheld group from anyone but the `created_by` it names costs no legitimate path. A node of
an older version that let a non-creator add members could still send one; it is refused.

**Not yet:** for a group the receiver does not hold, nothing checks that the receiver is
among the record's `members`, and a record with an empty `created_by` is accepted from any
connected, unblocked node (it creates a group with no creator, whose roster nobody can
change). For a group the receiver holds, only the creator's `GROUP_CREATE` is applied
(step 3); a member's `GROUP_SYNC` still moves `topic`, `name`, `agents` and `agent_names`
with a higher `version` (ADR-038 part 2, see *The group record*). Invitation and joining
are still one act
(GROUP-CREATE-FABRICATES-GROUP-ROSTER-AND-HISTORY).

**Source:** `message_handlers/group_handler.py:104-166`; sender `service.py:6784-6787`,
`7602-7610`.

---

#### GROUP_SYNC

Carries a node's copy of the record to a node that should converge on it. The payload is the
same object as `GROUP_CREATE` (see *The group record*).

**Sent** (always `group.to_dict()` of the sender's copy):

- On connect, as step 2 of the on-connect exchange (`service.py:1922-1939`).
- To a connected node that was **removed while offline**, first thing on its connect
  (`service._deliver_removals_owed`, `service.py:1823-1845`). The removal is recorded when
  the member is removed while not connected (`~/.dpc/groups/removal_registry.json`,
  `group_manager.py:407-424`); it is forgotten after the frame is sent, and without sending
  when the group has been deleted or the node is back on the roster.
- After a local change, to the connected members: this node's agents set
  (`service.py:6835`), a member added (`7595`, then `GROUP_CREATE` to the new member), a
  member removed (`7651` to the remaining members, and `7664` to the removed node itself
  if it is connected, which is how it learns), the topic edited (`7679`).

**Receiver** (`GroupSyncHandler.handle`, `group_handler.py:768-861`), in this order:

1. A blocked sender: ignored.
2. **Unknown group:** the receiver holds no copy of `group_id` (or the payload has none):
   ignored, WARNING. A sync is not a way into a group; an invitation is `GROUP_CREATE`.
3. **Membership gate:** the sender is not on the receiver's **own** roster for the group:
   ignored, WARNING. No reply is sent, unlike the history commands.
4. The record is accepted by the procedure in *The group record*, with the receiver's
   roster and marker from before the sync kept for step 5.
5. The session marker is honoured as described there.
6. If the record was applied and the receiver's own node id is on the applied roster, the
   standing `GROUP_ACCESS_DENIED` for that `(sender, group)` is cleared.
7. If the record was applied, the UI is told (`group_updated`).
8. If the receiver's history file for the group is missing or empty and it has no
   live-history boundary, it sends the sender a `GROUP_HISTORY_STATUS` (only when both are on
   the roster as it stands now). This runs whether or not the record was applied.

A record that **removes the receiver** from `members` is applied like any other: the
receiver keeps the group, its history and its files, now with a roster that leaves it out.
Nothing is deleted by a sync. That node's next requests to a member that has removed it
are refused with `GROUP_ACCESS_DENIED`.

**Reply:** none.

**Local roster changes** (`service.py`: `add_group_member`, `remove_group_member`,
`leave_group`, `roster_refusal`). A node that is not the group's `created_by` refuses to
add or remove another member, with an error to its UI and nothing sent; a member asked to
remove itself leaves instead (`leave_group`, so the frame is `GROUP_LEAVE`); a group whose
`created_by` is empty has no creator, so nobody changes its roster. The creator refuses to
leave (no ownership transfer exists, so it deletes the group instead; Mike's call,
2026-10-23) and to remove itself; `GroupManager.leave_group` refuses the creator as well,
which also covers deleting a group's conversation (`delete_conversation` answers the
creator that it cannot leave and should delete the group instead). The same rule is held by the module, not
only by the service: `GroupManager.add_member` and `remove_member` take the requesting node
and refuse, with a WARNING, an add or remove asked by anyone but the creator, except a
member removing itself (which is how `GROUP_LEAVE` is applied) and never the creator
removing itself (`roster_change_refusal`). That method is the rule's one owner:
`roster_refusal` only turns its answer into the UI's error.

**Not yet** (ADR-038):

- **The other fields.** A member's record with a higher `version` still moves `topic`,
  `name` and every node's `agents` and `agent_names`. ADR-038 part 2 limits `topic` to the
  creator, makes `name` immutable and lets a node change only its own agent entry (the
  creator may remove one). Enforced by the transport sender, as `members` is, those rules
  would stop a field from crossing the star (a node reached only through another member);
  they wait for part 3.
  The interface hides the topic edit from a node that is not the creator, and
  `update_group_topic` refuses it locally; no receiver does.
- **Unsigned.** The record carries no signature (ADR-038 part 3), so the author of a roster
  change is taken to be the node that sent it. A roster change therefore reaches only the
  members directly connected to the creator: a member that hears the group only from
  another member keeps the old roster until it connects to the creator itself. A signed
  roster would let any node carry the creator's change. The handler forwards nothing.
- **No transfer.** Ownership cannot move. A creator lost for good freezes the roster; the
  way out is a new group (ADR-038 Q2).
- **Refusals are silent to the sender.** ADR-038 Q1 asks that a refused change be reported
  to the node that sent it; no frame does.

**Source:** `message_handlers/group_handler.py:696-861`; `managers/group_manager.py:630-851`.

---

#### GROUP_LEAVE

A member says it is leaving.

**Format:**
```json
{
  "command": "GROUP_LEAVE",
  "payload": { "group_id": "group-0123456789ab" }
}
```

**Sent:** by the leaving node to its connected members, before it deletes its own copy of
the group and its folder (`service.py:7743-7771`).

**Receiver:** removes the **transport sender** from its roster, raises its `version` by one,
writes the record, and tells the UI (`group_member_left`). This is a member removing
itself, not a roster change, so it does not need the creator. A group it does not hold:
nothing (WARNING from the manager). A sender that is not on the roster, any connected node
that names a group the receiver holds: the roster is unchanged, `version` is not raised and
`group_member_left` is not raised: the UI is told only of a node that was removed. The
leaver's `agents` and `agent_names` entries stay in the record. A `GROUP_LEAVE` from the
group's creator is refused (WARNING, roster and `version` unchanged, no UI event): the
creator cannot leave, and its own node refuses to as well (see *Local roster changes*
under `GROUP_SYNC`). The frame names no node to remove; the payload's other fields are not
read, so it cannot remove anyone but its sender. A member that hears of the leave only through
another member's `GROUP_SYNC` keeps the leaver on its roster, because that roster change
does not come from the creator; and when the creator itself never received the leave, its
next `GROUP_SYNC` puts the leaver back on the rosters of the members that did, until the
creator removes it.

**Reply:** none. Not relayed: a member the leaver is not connected to learns from the next
accepted `GROUP_SYNC`.

**Source:** `message_handlers/group_handler.py:597-632`; `managers/group_manager.py:547-567`.

---

#### GROUP_DELETE

The creator deletes the group.

**Format:**
```json
{
  "command": "GROUP_DELETE",
  "payload": { "group_id": "group-0123456789ab" }
}
```

**Sent:** by the node whose id is `created_by` in its own copy, to its connected members,
before it deletes the group locally and writes it into its deleted-groups registry. A node
that is not the creator refuses locally (`service.py:7773-7799`).

**Receiver:**

1. A group it holds, whose `created_by` is not the transport sender: ignored, WARNING.
2. A group it holds, `created_by` the sender: the group's folder (metadata, history, files)
   is removed, the group is written into the receiver's own deleted-groups registry with the
   creator as `deleted_by`, its conversation monitor is dropped, and the UI is told
   (`group_deleted`).
3. A group it does **not** hold: ignored, with a DEBUG line. Nothing is removed and the UI is
   not told, so a node that holds no copy cannot raise `group_deleted` for an id.

**Reply:** none. Not relayed.

The creator check rests on the pinned `created_by`, which no record can rewrite once the
receiver holds the group. **Not yet:** a member that is not directly connected to the
creator receives this frame from nobody, and the `GROUP_DELETED_STATUS` another node later sends it is honoured
only when that node is the creator.

**Source:** `message_handlers/group_handler.py:635-693`; `managers/group_manager.py:569-599,
853-872`.

---

#### GROUP_DELETED_STATUS

A node's list of the groups it knows to be deleted, offered so that deletions made while a
member was offline still arrive.

**Format:**
```json
{
  "command": "GROUP_DELETED_STATUS",
  "payload": { "deleted_groups": ["group-0123456789ab", "group-ba9876543210"] }
}
```

**Fields:**
- `deleted_groups` (array of strings, required to have effect): group ids from the sender's
  deleted-groups registry. The registry has no removal operation; it only grows.

**Sent:** on the on-connect exchange (step 3), to every connected peer, when the registry is
not empty (`service.py:1971-1985`). The list therefore reaches peers that never belonged to
those groups.

**Receiver:** an empty or missing list: nothing. For each id the receiver holds: if its
`created_by` is the transport sender, the group is removed exactly as for `GROUP_DELETE`
(step 2 there); otherwise it is left alone. An id the receiver does not hold is ignored.

**Reply:** none.

**Source:** `message_handlers/group_handler.py:1287-1348`; `managers/group_manager.py:317-375`.

---

#### GROUP_TEXT

A message in a group: a human's, or an agent's.

**Format (a human's post):**
```json
{
  "command": "GROUP_TEXT",
  "payload": {
    "group_id": "group-0123456789ab",
    "text": "Hello @Bob",
    "sender_name": "Alice",
    "sender_type": "human",
    "sender_node_id": "dpc-node-alice-123",
    "agent_owner": null,
    "content_hash": "…",
    "signature": "base64…",
    "signer_node_id": "dpc-node-alice-123",
    "preimage_version": "dptp-msg-v3",
    "mentions": [{"node_id": "dpc-node-bob-456", "name": "Bob", "start": 6, "end": 10}],
    "message_id": "c0ffee00-0000-4000-8000-000000000000",
    "timestamp": "2026-11-12T10:00:00.000000+00:00",
    "msg_index": 17
  }
}
```

**Fields:**
- `group_id` (string, required): the group.
- `text` (string, required): the message.
- `message_id` (string): the author's id for the message; a human's is a UUID, an agent's
  16 hex characters. A receiver that is given none derives one from a hash of group, author,
  text and its own clock, which no other node derives alike.
- `timestamp` (string): ISO 8601, the author's clock. Absent: the receiver's now.
- `sender_node_id` (string): the claimed author. Read only to be checked against
  `signer_node_id`.
- `sender_name` (string): display name; for an agent, the agent's name.
- `sender_type` (string): `"human"` or `"agent"`.
- `agent_owner` (string or null): for an agent's post, the node that runs the agent; null
  for a human's.
- `content_hash`, `signature`, `signer_node_id`, `preimage_version` (strings): the author's
  signature over the preimage of §4.1, with `conversation_id` the `group_id`. All four are
  sent together or not at all.
- `tool_calls_digest` (string, optional): the digest §4.1 covers in v2 and v3, present when
  the post had tool calls. The calls themselves are not sent to a peer; a receiver still
  stores `tool_calls` from a payload that carries them (a v1 sender).
- `mention_depth` (integer, optional): §4.3; written by an agent's post only when 1 or
  more.
- `is_agent` (boolean, agent posts): `true`. Unsigned; §4.3 says when it is read.
- `mentions` (array): who the text names, as the sender resolved them. The receiver passes
  it to its UI and resolves mentions itself.
- `msg_index` (integer): the sender's own position for the message. The receiver assigns
  its own and ignores this one.

**Receiver** (`GroupTextHandler.handle`, `group_handler.py:275-437`), in this order:

1. **Held group.** No `group_id`, or a `group_id` the receiver holds no group for: dropped
   before anything below runs, and counted (`GroupTextHandler.dropped_not_held`, with
   counts per transport sender and per sender and group). Since the drop precedes any
   signature check, its log line is a WARNING only on the first drop for a (sender, group)
   and then on every 100th (`DROP_LOG_EVERY`), carrying the counts; DEBUG otherwise. A
   sender that has had ten groups announced (`DROP_LOG_DISTINCT_GROUPS_PER_SENDER`) gets no more
   first-drop WARNINGs, only one per 100 of its drops. The count tables keep at most 4096
   entries each, dropping the oldest. The group id, chosen by the sender, is cut to its
   first 20 characters as the sender's id is, both in the line and as the count key, so
   ids that share those characters count as one group.
   Nothing is verified, stored, relayed or shown, no folder is created, nobody is woken,
   and nothing is answered. The test is the receiver's own record of the group, not the
   id's spelling: no `group-` prefix is required (the prefix is how this implementation
   makes ids, not a wire rule), and an id that names a 1:1 conversation is dropped like any
   other unheld id. The membership test needs the author, so it is step 2's last part.
2. **Author and verdict** (§4.2). Not all of `content_hash`, `signature`,
   `signer_node_id` present, or a `preimage_version` the receiver cannot recompute:
   `legacy`, and the author is the transport sender — unless the receiver's
   `reject_unsigned` setting is on, in which case both are `rejected` (reasons
   `unsigned` and `unknown_preimage`) and kept as rejected records, like any
   refusal this step makes. `signer_node_id` differing from
   `sender_node_id`, a recomputed hash differing from `content_hash`, or a signature that
   fails or cannot be evaluated: `rejected`. No cached certificate for the signer:
   `unverified`, author as claimed. Otherwise `verified`, author as claimed
   (`_authenticate_author`, `group_handler.py:181-273`). `rejected`: the frame is dropped —
   not stored in the history, not relayed, nothing is answered — and kept as a **rejected
   record**: a red row in the chat at the record's own time with the text folded, and a row in
   this node's rejected-records store (`<dpc home>/state/rejected_records.json`; rows past
   the caps of 100 per delivering node and 1000 in all move to
   `rejected_records.archive.jsonl`, nothing is deleted) naming the node that
   delivered it, the claimed author, the reason, the id and the time. The
   record's text never enters `message_history`, an export or an agent's prompt. Then the **member test**: an
   author (any verdict but `rejected`) that is not on the receiver's `members` is refused
   before steps 3-8: nothing is stored, relayed, shown or woken, and no dedup key is kept.
   When the author is the transport sender it is answered `GROUP_ACCESS_DENIED` with reason
   `not_a_member`; a relayed copy is dropped with a WARNING and the relaying member is told
   nothing, since it is not the node refused. A relayed copy handed over by a member is kept
   as a **rejected record**, reason `not_a_member`, naming the member that relayed it. An
   `agents` entry is not membership: a removal keeps it so a re-add restores it, and nothing
   writes one for a node outside `members`.
   `unverified` where the author is not the transport sender: a `CERT_REQUEST` for the
   author goes to the transport sender.
3. **Blocked author.** When the author or the `agent_owner` is in `blocked_nodes`, the
   message is stored and shown, but not relayed and it wakes nobody.
4. **Duplicate.** A `group_id:message_id` already seen in this session, or already in the
   group's history on disk: dropped without a trace. The session set holds at most 1000
   keys; past that, the oldest half is dropped, in the order the keys were added
   (`processed_message_ids.py`). An id already held with a different content — its text,
   or its `content_hash` when both copies carry one — is not a duplicate: the arriving
   copy is kept as a **rejected record**, reason `conflict`, the held copy is not touched,
   and nothing is answered.
5. **Relay.** Unless the author is blocked, the receiver forwards the
   received payload **unchanged** as `GROUP_TEXT` to each member of its roster that is
   connected, except itself and the author. The transport sender is not excluded;
   a copy that returns is dropped by step 4.
6. **Store.** The record is written to the group's history with the author, the signature
   fields (not for `legacy`), and the `mention_depth` only where the signature covers it
   (a `preimage_version` after v2). The sender's `msg_index` is replaced by the receiver's.
   This happens before the UI event so the event can carry the number.
7. **UI event** `group_text_received`, carrying the `verification` verdict.
8. **Agent mentions** (§4.3), unless the author is blocked.

**Reply:** none.

**Not yet:** the roster the member test reads is unsigned (ADR-037 P1, membership as
signed state, which ADR-038 answers and has not built), so a member whose copy is stale
still stores and relays a removed node's post until the creator's roster reaches it. The
history exchange (`GROUP_HISTORY_RESPONSE`, step 5) does not merge as new a record whose
author is off the receiver's roster: with no removal time on the roster it cannot tell a
former member's post from before its removal from one made after, so both are withheld,
and records already held are kept.

**Source:** `message_handlers/group_handler.py:169-437`; senders `service.py:6914-6996`
(human), `7323-7476` (agent; `tool_calls` and `speed_summary` are removed from the copy
sent to peers).

---

#### GROUP_HISTORY_STATUS

Opens, answers and corrects a comparison of what two nodes hold of one group's history.

**Format:**
```json
{
  "command": "GROUP_HISTORY_STATUS",
  "payload": {
    "group_id": "group-0123456789ab",
    "history_hash": "sha256:1a2b3c4d5e6f7a8b",
    "message_count": 42,
    "history_digest": {
      "authors": {
        "dpc-node-alice-123": {"count": 30, "digest": "sha256:1a2b3c4d5e6f7a8b"},
        "dpc-node-bob-456": {"count": 12, "digest": "sha256:0f1e2d3c4b5a6978"}
      },
      "digest": "sha256:aabbccddeeff0011"
    },
    "live_history_boundary": null,
    "digest_since": null,
    "is_reply": true,
    "is_correction": true
  }
}
```

**Fields** (built by one function, `history_status_for`, `conversation_monitor.py:280-308`):
- `group_id` (string, required).
- `history_hash` (string): `sha256:` and 16 hex characters of the sender's chain tip, or
  `sha256:empty`. It depends on arrival order and on the reader, so two honest nodes seldom
  agree on it; it is compared only when a digest is missing.
- `message_count` (integer): the records in the sender's live history, whatever the window.
  Informational.
- `history_digest` (object): `authors`, a map from author node id to `{count, digest}`,
  where `digest` is `sha256:` and 16 hex characters of the SHA-256 of that author's record
  keys, sorted and joined with `|`; a record's key is its `content_hash`, or `id:<id>` when
  it has none. `digest` is the same over the whole map; no receiver compares it. The digest
  leaves out a record this node wrote about a peer's file, and every record dated before
  the window `digest_since` names; a record with no readable timestamp stays in.
- `live_history_boundary` (string or null): the sender's own boundary. Absent or null
  means "I accept everything", and is never replaced by the moment a member joined.
- `digest_since` (string or null): the window the digest covers, the later of the sender's
  boundary and the peer's boundary when it knew it. A peer that predates the field sends
  none and its digest covers its whole history.
- `is_reply` (boolean, optional): `true` on every status sent in answer to one.
- `is_correction` (boolean, optional): `true` on the one extra reply described below.

**Sent:** unprompted by the initiating node on the on-connect exchange (step 2); by
`add_group_member` to the node just added; by a node that has received `GROUP_CREATE`, or a
`GROUP_SYNC` that left its history empty (both through `send_history_status`, which sends
only while both nodes are on its roster, `group_handler.py:78-101`); and to every connected
member by a node whose group history was just repaired from a split store
(`knowledge_service.py:394`).

**Receiver** (`GroupHistoryStatusHandler`, `group_handler.py:1123-1284`):

1. **Gate.** The group is unknown or the sender is not on the roster: refused with
   `GROUP_ACCESS_DENIED` before anything else is said (so a stranger is never told the
   receiver's count or digest).
2. **Window.** The sender's `live_history_boundary` is used only if it is a readable ISO 8601
   moment not more than five minutes ahead of the receiver's clock; otherwise it is treated
   as absent and a WARNING is written. The pair's window is the later of the receiver's own
   boundary and that one. The receiver recomputes its own status over that window.
3. **Reply.** A status that is not a reply is answered with the receiver's status over the
   window, `is_reply: true`. A status that **is** a reply is answered only if the sender
   named a `digest_since`, was not itself a correction, and the window differs from the
   receiver's own boundary (this node opened the exchange and digested over its own boundary
   alone, and the replier's boundary was the later one): one more status with `is_reply` and
   `is_correction` both true. A correction is never answered.
4. **Comparable?** A status with no `digest_since` key (an older peer) is compared over its
   whole history. Otherwise it is compared only when its `digest_since` is the same moment
   as the window; if not, nothing is compared and the exchange ends here, DEBUG logged.
5. **Differences.** With a digest on both sides, the authors whose `{count, digest}` differ
   (an author present on one side only differs) are collected. None: the histories agree
   and the exchange ends. Authors off the receiver's roster are left out, INFO logged,
   since their records would be withheld on arrival (`GROUP_HISTORY_RESPONSE` step 5) and
   the request would repeat at every status; none left ends the exchange. Some: a
   `GROUP_HISTORY_REQUEST` naming those authors, with `since` the window when there is
   one. With a digest missing on either side, the
   `history_hash` values are compared instead and a difference sends a request with no
   `authors`.
6. A request to the same peer for the same group over the same window that covers the same
   authors and is still waiting for its answer suppresses a second one: two statuses cross
   when both sides open the exchange.

**Reply:** `GROUP_HISTORY_STATUS` (rule 3), then `GROUP_HISTORY_REQUEST` (rules 5 and 6),
or `GROUP_ACCESS_DENIED` (rule 1).

**Source:** `message_handlers/group_handler.py:1123-1284`;
`conversation_monitor.py:183-308, 311-375`.

---

#### GROUP_HISTORY_REQUEST

Asks a member for the records of a group that the asker lacks.

**Format:**
```json
{
  "command": "GROUP_HISTORY_REQUEST",
  "payload": {
    "group_id": "group-0123456789ab",
    "request_id": "1f2e3d4c",
    "authors": ["dpc-node-bob-456"],
    "since": "2026-11-10T08:00:00+00:00"
  }
}
```

**Fields:**
- `group_id` (string, required).
- `request_id` (string, sent): 8 hex characters; echoed in the answer. The asker records
  `(peer, group, request_id)` as outstanding when it sends.
- `authors` (array of node ids, optional): limit the answer to records whose
  `sender_node_id` is in it. Absent: every author. An **empty** array: nothing.
- `content_hashes` (array of strings, optional): exact records by `content_hash`, which
  wins over `authors`. Used by a voter on a knowledge commit that lacks records of the
  proposal's extraction window, which sends it **instead of** `authors` and `since`
  (`knowledge_service.py:912-918`). An empty array: nothing.
- `since` (string, optional): the pair's window. Records dated earlier are not sent. Ignored
  if not a string. Absent from a peer that predates it.

**Receiver** (`group_handler.py:864-944`):

1. **Gate.** The group is unknown or the sender is not on the roster: `GROUP_ACCESS_DENIED`
   (the same words for both cases), and nothing else. The receiver's own membership is not
   asked: a node that has been removed still answers the members that remain.
2. The receiver loads the group's history (from disk if no monitor is loaded) and exports
   it as described under `GROUP_HISTORY_RESPONSE`, filtered by `content_hashes`, else by
   `authors`, then by `since`.

**Reply:** `GROUP_HISTORY_RESPONSE`, always, even with an empty `history`.

**Source:** `message_handlers/group_handler.py:864-944`;
`conversation_monitor.py:2944-3050`.

---

#### GROUP_HISTORY_RESPONSE

The records a `GROUP_HISTORY_REQUEST` asked for.

**Format:**
```json
{
  "command": "GROUP_HISTORY_RESPONSE",
  "payload": {
    "group_id": "group-0123456789ab",
    "request_id": "1f2e3d4c",
    "authors": ["dpc-node-bob-456"],
    "history": [
      {
        "id": "c0ffee00-0000-4000-8000-000000000000",
        "role": "peer",
        "content": "Hello",
        "timestamp": "2026-11-12T10:00:00.000000+00:00",
        "sender_node_id": "dpc-node-bob-456",
        "sender_name": "Bob",
        "sender_type": "human",
        "content_hash": "…",
        "signature": "base64…",
        "signer_node_id": "dpc-node-bob-456",
        "preimage_version": "dptp-msg-v3"
      }
    ]
  }
}
```

**Fields:**
- `group_id` (string, required).
- `history` (array, required): records, oldest first as the sender holds them. Each has
  `id`, `role` and `content`; `timestamp` only when the record has one (a missing value is
  never replaced by "now", because the signature covers it); `attachments` when present;
  `sender_node_id`, `sender_name`, `sender_type`, `agent_owner`, `isAgent`, `mention_depth`
  when present; and, only when the record's `preimage_version` is one the sender can still
  build, `content_hash`, `signature`, `signer_node_id`, `preimage_version`,
  `tool_calls_digest`. Not sent: `tool_calls` (the digest stands for them), `msg_index` and
  `chain_hash` (they describe one node's copy), and any record a node wrote about a peer's
  file, which every receiver would refuse. `role` is the sender's view, differs by reader
  and is not signed.
- `request_id` (string): echoed from the request when it had one.
- `authors` (array): echoed, when the request limited the answer to authors, so a short
  answer can be told from a short history.
- `content_hashes` (array): echoed, when the request carried it.

**Receiver** (`group_handler.py:947-1120`), in this order:

1. **Gate.** The group is unknown or the sender is not on the roster: discarded with a
   WARNING, with no `GROUP_ACCESS_DENIED`, since that would answer a frame nobody asked
   for.
2. **Claim.** The answer must match a question this node asked: with a `request_id`, the
   exact `(sender, group, request_id)`, which is consumed; without one (an older peer), any
   outstanding question to that sender about that group, which is consumed. No match:
   discarded as unsolicited. Outstanding questions are dropped when the peer disconnects.
3. A deferred knowledge-commit vote waiting on records of this group is re-tried after every
   answer that passes step 2, including an empty one.
4. An empty `history` stops here.
5. **Authors off the roster.** A record whose `sender_node_id` is not on the receiver's
   current `members`, and whose `id` the receiver does not already hold, is withheld: not
   merged, not shown, never woken, one WARNING per answer naming the authors. Records
   already held stay; a record naming no author is left to the merge. This also withholds
   a former member's legitimate post from before its removal that the receiver never got,
   because the roster records no removal time (ADR-037 P1). If nothing is left, the
   exchange stops here.
6. **Merge** (`merge_history`, `conversation_monitor.py:4072-4160`), record by record:
   - A record with all three of `content_hash`, `signature`, `signer_node_id` and a known
     `preimage_version` is checked: the hash is recomputed over the **receiver's own** name
     for the group, never one read from the record; `signer_node_id` must equal
     `sender_node_id`; the signature is verified. A mismatch or a bad signature: refused
     (and listed in `last_merge_rejected`). Kept as a **rejected record** too, arrived `sync`.
     No cached certificate: kept as `unverified`.
   - A record without a signature, or signed over a preimage the receiver cannot
     recompute: kept as `legacy`, or refused when the setting `reject_unsigned` is on.
     A refused one is kept as a **rejected record**, reason `unsigned` or `unknown_preimage`.
   - The record's `verification` field, if any, is overwritten. The receiver writes it.
   - A record dated before the receiver's own live-history boundary goes to the receiver's
     archive, not its live history.
   - A record whose `id` the receiver already holds is not added; the first copy stands.
     When the arriving copy's content differs from the one held, it is kept as a
     **rejected record**, reason `conflict`, and the held copy is not touched.
   - A record that matches a note the receiver wrote about the same file replaces the note.
   - Added records are re-chained for this node and the history is put back into time
     order.
7. The UI is told (`group_history_synced`).
8. Each added record that names an agent is routed as a live mention would be (§4.3), once,
   and only within one hour of the record's own timestamp, and only while its author is on
   the roster.

**Reply:** none.

**Source:** `message_handlers/group_handler.py:947-1120`;
`message_handlers/chat_history_handlers.py:8-54` (the registry);
`conversation_monitor.py:3953-4010, 4072-4160`.

---

#### GROUP_ACCESS_DENIED

The one spoken refusal: "I do not hold that group, or you are not in it."

**Format:**
```json
{
  "command": "GROUP_ACCESS_DENIED",
  "payload": { "group_id": "group-0123456789ab", "reason": "not_a_member" }
}
```

**Fields:**
- `group_id` (string): the group the refused request named.
- `reason` (string): always `"not_a_member"`, for an unknown group and for a sender outside
  the roster alike. One answer for both is deliberate: two answers would let a stranger walk
  group ids and learn which this node holds.

**Sent** by a node that receives a `GROUP_HISTORY_REQUEST`, a `GROUP_HISTORY_STATUS`, or a
`REQUEST_CHAT_HISTORY` for a `group-` conversation from a node that fails the roster gate,
once per refused frame (`message_handlers/group_access.py:34-62`). A removed member is not
told it was removed; this refusal is how it finds out. `GROUP_SYNC` and `GROUP_TEXT` are
not answered with it.

**Receiver** (`group_handler.py:1351-1388`): remembers `(sender, group_id)` for the rest of
the session so the on-connect exchange stops asking that peer about that group, and tells the
UI (`group_access_denied`). It erases nothing: a peer cannot delete a group from another
node by saying no. The memory is cleared when the same peer later sends a `GROUP_SYNC` that
applies and lists the receiver. A frame without `group_id` is only logged.

**Reply:** none.

**Source:** `message_handlers/group_access.py:1-62`;
`message_handlers/group_handler.py:1351-1388`; `service.py:6008-6014`.

---

### 3.19 Remote Music (v1.19, v1.20, v1.21)

A peer runs its music jobs on its own node and may call another node's music engines one
step at a time (ADR-054). v1.19 carries the capability probe: which steps the other node
shares with this one. v1.20 adds one call end to end (below); v1.21 lets the peer cancel it,
holds an output the peer did not take, and answers a repeated request from its call. The other
steps are later versions.

#### MUSIC_CAPABILITIES_REQUEST

Asks the peer which music steps it shares with the sender.

**Format:**
```json
{
  "command": "MUSIC_CAPABILITIES_REQUEST",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000"
  }
}
```

**Fields:**
- `request_id` (string, required): minted by the sender, copied into the response.

**Receiver:** answers only a peer whose key is proved on this connection (direct TLS,
ADR-041 D2), before it reads any rule; otherwise `identity_unproved`. Then the
`privacy_rules.json` `music` section: `enabled`, and the sender in `allow_nodes` or in a
group of `allow_groups`; a node in `blocked_nodes` is refused whatever the lists say. A
peer not admitted gets `not_allowed`, with the same text whether the section is off, the
peer is not listed or it is blocked.

**Response:** MUSIC_CAPABILITIES_RESPONSE

---

#### MUSIC_CAPABILITIES_RESPONSE

**Success Format:**
```json
{
  "command": "MUSIC_CAPABILITIES_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "success",
    "steps": {
      "yue2.synth": {"status": "shared", "state": "stopped"},
      "acestep.generate": {"status": "unavailable", "state": "not_installed"},
      "describe": {"status": "not_shared"}
    },
    "adapters": [{"name": "voice-a", "kind": "voice", "note": "..."}]
  }
}
```

**Error Format:**
```json
{
  "command": "MUSIC_CAPABILITIES_RESPONSE",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "error",
    "error": "Access denied: this node does not share music with you",
    "code": "not_allowed"
  }
}
```

**Fields (Success):**
- `steps` (object, required): one entry per step the sender knows, keyed by the call kind:
  `acestep.generate`, `acestep.cover`, `acestep.repaint`, `yue2.synth`, `yue2.transcribe`,
  `yue2.tokenize`, `describe`, `judge`. Each is `{status}`, one of `shared`, `not_shared`
  (the owner does not share it: the same answer whether its model exists or not) and
  `unavailable` (shared, but its model cannot run now), and, for a shared engine step,
  `state`, the engine status word (`not_built`, `not_installed`, `stopped`, `starting`,
  `running`, `error`). Nothing else: no path, port, process id, alias or holder of the GPU.
- `adapters` (array, required): the YuE2 adapters the owner shares and has, each
  `{name, kind}` (`kind` is `voice`, `instrumental` or `other`), and `note` on a voice
  adapter ("for local listening only"). Empty when no YuE2 step is shared.

**Fields (Error):** `request_id`, `status` `"error"`, `error` (text), `code`
(`identity_unproved` or `not_allowed`; absent when the report could not be built).

**Receiver of the response:** keeps it only as the answer to a request it sent to that
peer, takes only the known steps and words (an unknown step is dropped, an unknown status
reads `not_shared`), and drops a kept report on a refusal.

**Older nodes:** a v1.18 node logs the request as an unknown command and does not answer;
the sender gives up after its timeout (10 s by default) and shows no steps for that node.

**Source:** `dpc_protocol/protocol.py` (`create_music_capabilities_*`);
`p2p_coordinator.py` (`handle_music_capabilities_request`, `_response`);
`music/capabilities.py` (`peer_report`, `normalize_peer_report`, `merge_peer_reports`);
`firewall.py` (`can_request_music`).

---

#### One music call (v1.20)

A peer's job runs on the peer; one of its model-backed steps is one call to the owner's node
(ADR-054 S2). v1.20 carries one call end to end, for the step `yue2.synth` only: the request,
its status, the output's passport and media, and the peer's acknowledgement. v1.21 adds the
cancel, the hold and the repeated request (below); the other steps are a later version.

```
peer                                   owner
 | MUSIC_CALL_REQUEST ------------------> |  proof, music section, free card, one call per peer, typed rebuild
 | <------------------- MUSIC_CALL_STATUS |  running (or not_allowed / busy / failed, and the call ends)
 | <------------------- MUSIC_CALL_RESULT |  passport + media {media_id, bytes, sha256, chunks}
 | <-------------- MUSIC_MEDIA_CHUNK x N  |  data lane, never a chat line
 | MUSIC_CALL_ACK ----------------------> |  received: the owner deletes its copy; else it is held (v1.21)
```

#### MUSIC_CALL_REQUEST

```json
{
  "command": "MUSIC_CALL_REQUEST",
  "payload": {
    "request_id": "550e8400-e29b-41d4-a716-446655440000",
    "kind": "yue2.synth",
    "params": {"engine": "yue2", "lyrics": null, "style": "warm lo-fi piano", "duration_s": 60,
               "backbone": "stock", "cot": "full",
               "adapters": [{"name": "YuE2-instrumental-cot-full-loras", "music": 1.0, "sound": 1.0}]},
    "seed": 123456,
    "variant": 1
  }
}
```

**Fields:**
- `request_id` (string, required, at most 128 characters): minted by the peer; every later
  message of the call carries it.
- `kind` (string, required): the call kind, one of the steps of §3.19's report; v1.20 runs
  `yue2.synth`.
- `params` (object, required): the job's typed params, only `engine` (`yue2`), `lyrics` (text,
  or null for an instrumental), `style`, `duration_s`, `backbone`, `cot`, `adapters`
  (`[{name, music, sound}]`). Never an engine body, a model file, a step count or a batch size:
  the owner checks the params with its own rules and builds the engine request itself.
- `seed` (integer, required): the job's seed; `variant` (integer, required, 1-4): the variant
  this call makes. The engine runs on the variant's seed, `seed + variant - 1`.

**Receiver (the owner), in this order:** the key proved on this connection (direct TLS),
before any rule is read, else `not_allowed` with `code` `identity_unproved`; the
`privacy_rules.json` `music` section admits the sender for this step and every named adapter
(`blocked_nodes` wins), else `not_allowed` with `code` `not_allowed`, the same words whatever
the reason; the GPU card free for a guest: no owner's music job queued or running and nothing
of the owner holding or waiting for the card (an idle holder only on the terms a peer may swap
it), else `busy` at once with "the owner's GPU is busy, try again later" (the call never waits
in the card queue); no other call of this sender in flight, else `busy`; then the params,
else `failed` with `class` `invalid_params`. The call runs under the owner's card lease as a
peer's request, bounded by `music.peer_wait_s` (default 1800 s). The owner logs no lyrics, style
or params and keeps no job or take of the call.

**The same `request_id` again (v1.21):** checked after the proof and the `music` section (the
permission is read again every time) and before the free card. The owner keeps each call it
admitted by sender and `request_id` while it runs and, once it ends, for `[music]
peer_result_hold_h` hours (default 24): an output the peer did not take (no ACK, `rejected`, the
send failed, the peer gone) and a `failed` status, with its class and words. A repeated request
for a call still running answers `running` and starts nothing; for a done call the owner sends
MUSIC_CALL_RESULT and the chunks again from the first (the same `media`), with no engine and no
second usage row; for a failed call the same `failed` status. The engine never runs twice for one
`request_id`. A call the owner's restart cut is `failed` with `class` `owner_restarted`, never run
again; a done output survives the restart and is served. A call past its hold, or taken (ACK
`received`) or cancelled, is forgotten: the same `request_id` then is a new call. A peer that
leaves while its call waits for the card drops the call; once the engine runs, the call finishes
and its output is held. **The peer**, when the owner disconnects during a call, waits within its
own bound and, once the owner is back on a proved key, sends the same MUSIC_CALL_REQUEST again
(same `request_id`, `kind`, `params`, `seed`, `variant`), dropping whatever of the output had
arrived: a transfer cut part-way is fetched again from the start.

---

#### MUSIC_CALL_STATUS

```json
{"command": "MUSIC_CALL_STATUS",
 "payload": {"request_id": "550e8400-...", "status": "busy",
             "error": "the owner's GPU is busy, try again later"}}
```

**Fields:** `request_id`; `status`: `running` (admitted; the output follows), or one that ends
the call: `not_allowed` (with `code`: `identity_unproved` or `not_allowed`), `busy`, `failed`
(with `class`: `not_shared`, `invalid_params`, `engine_failed`, `timed_out`, `privacy_check`,
`cancelled_by_owner`: the owner's Stop or the owner's own job took the engine, a retry may pass;
`owner_restarted`: the owner's node shut down under the call, a retry may pass once it is back);
`running` is sent once the owner's card is held for the call, and an engine start the owner's
machine cannot afford now (not enough free memory, the card taken) answers `busy`;
`error` (text, never an engine's own message, path or log tail).

---

#### MUSIC_CALL_RESULT

```json
{"command": "MUSIC_CALL_RESULT",
 "payload": {"request_id": "550e8400-...",
             "passport": {"engine": "audio.cpp", "engine_version": "...", "models": [...],
                          "adapters": [...], "device": {...}, "engine_output": {...},
                          "licence": {"key": "...", "non_commercial": true, "components": [...]},
                          "sent": {...}, "replay": {...}, "lm_seed": 123456, "backbone": "stock"},
             "media": {"media_id": "9f1c...", "format": "wav", "bytes": 5760044,
                       "sha256": "sha256:...", "chunk_bytes": 262144, "chunks": 22}}}
```

**Fields:** `passport`: built from a whitelist (names and hashes, no path, process id, port or
holder) and checked for private data before it is sent; `licence` is the owner's reading by its
own table. `media`: the output as the engine wrote it (`format` `wav`, wav24), its size, the
sha256 of those bytes (the passport's `engine_output.sha256`), and how it is cut.

**Receiver (the peer):** takes it only as the answer to its own call to that node (once per
delivery; a delivery after the peer asked again is taken afresh), refuses a
passport over the provenance size cap or one that fails its own privacy check, and media out of
bounds (over 256 MiB, a chunk count that does not match), answering MUSIC_CALL_ACK `rejected`.
It computes the take's licence from its own table and the names in the passport; the owner's
`licence` is kept beside it as `asserted_by`, never used as the licence.

---

#### MUSIC_MEDIA_CHUNK

```json
{"command": "MUSIC_MEDIA_CHUNK",
 "payload": {"request_id": "550e8400-...", "media_id": "9f1c...", "index": 0, "data": "UklGR..."}}
```

**Fields:** `index` (0-based); `data`: base64 of `chunk_bytes` bytes (the last chunk the rest).
Sent on the data lane behind chat; no chat history line is written on either side. A chunk out
of range, repeated or of the wrong length is ignored or ends the call (`rejected`).

---

#### MUSIC_CALL_ACK

```json
{"command": "MUSIC_CALL_ACK",
 "payload": {"request_id": "550e8400-...", "media_id": "9f1c...", "status": "received",
             "sha256": "sha256:..."}}
```

**Fields:** `status`: `received` (the bytes match `media.sha256`) or `rejected`; `sha256`: what the
peer computed. **Receiver (the owner):** only from a proved key, only for that sender's own call.
On `received` the owner deletes its copy. On `rejected`, when the send fails, or when no ACK
arrives within 120 s, v1.21 holds the output for `peer_result_hold_h` and sends it again to a
repeated request (above); a v1.20 owner deleted it in every case.

**Older nodes:** a v1.19 node logs MUSIC_CALL_REQUEST as an unknown command and does not answer; the
peer's call ends at its own bound.

#### MUSIC_CALL_CANCEL (v1.21)

```json
{"command": "MUSIC_CALL_CANCEL", "payload": {"request_id": "550e8400-..."}}
```

**Sender (the peer):** when it gives up a call the owner has not answered for good: the person
cancelled the job, or the peer's own bound (`peer_wait_s` of its side) passed. Not sent when the
connection is gone. **Receiver (the owner):** only from a proved key, only for that sender's own
call; the engine job is cancelled at the call's next check (about every half second), no status
is sent, an ACK it waits for ends as refused, and its copy is deleted; a cancel for a held call
deletes it. A cancel for another call, or for a call the owner no longer has, is ignored. **Older nodes:** a v1.20 node logs it as an unknown command and the
call runs to its end; its output then waits 120 s for an ACK that does not come.

**Source:** `dpc_protocol/protocol.py` (`create_music_call_*`, `create_music_media_chunk`);
`p2p_coordinator.py` (`handle_music_call_request`, `_serve_music_call`, `handle_music_call_ack`,
`request_music_call`, `handle_music_call_status`, `handle_music_call_result`,
`handle_music_media_chunk`); `music/peer_calls.py` (the rebuild, the run, the door's folder);
`music/remote_engine.py` (the peer's side); `managers/card_lease.py`
(`why_a_peer_may_not_have_the_card`).

### 3.20 Message Events (v1.27)

A group record is signed by its author and is never edited or deleted: no event does either, whoever
sends it. The same holds for a message of a direct chat. A reaction and a read mark are separate
objects, **message events**, signed by whoever made them and laid beside the record by each node that
holds both.

```json
{"command": "MESSAGE_EVENT", "payload": {"conversation_id": "group-... or dm:...", "events": [ { ... } ]}}
```

An event:

| Field | Meaning |
|-------|---------|
| `event_id` | UUID, unique per event |
| `conversation_id` | the group id, or for a direct chat `dm:` and the two node ids joined by `:` in sorted order, the one name both sides give it; covered by the signature, so an event replayed into another conversation is refused |
| `event_type` | `reaction` or `read`; an event of any other type is refused, and the other events of its frame still count |
| `target_message_id` | the record's `message_id`; empty for `read` |
| `actor_node_id` | who made the event |
| `timestamp` | ISO 8601, UTC; refused when more than 5 minutes ahead of the receiver's clock |
| `data` | `reaction`: `{"emojis": [...]}`, at most 3 of at most 32 characters, empty takes them back; `read`: `{"up_to_msg_index": n, "up_to_message_id": "..."}`, the id optional and preferred by a receiver that holds the record, since an index is each node's own count in a direct chat |
| `event_hash`, `signature`, `event_preimage_version` | the actor's signature over the preimage below |

**Preimage** (`dptp-event-v1`, `dpc_protocol.message_signing.event_preimage`): length-prefixed
`event_preimage_version`, `conversation_id`, `event_id`, `event_type`, `target_message_id`,
`actor_node_id`, canonical `timestamp`, canonical JSON of `data`. A separate version tag keeps the
field set from ever being taken for a message's.

**Verdicts** are those of a vote and a file description: `verified` (checked against the actor's
certificate), `unverified` (signed but no certificate cached here yet, or not signed) and
`rejected` (present and wrong, dropped).

**What counts.** An event is counted when its `actor_node_id` is on the receiver's roster (in a direct chat, one of its two nodes) and it
is either handed over by that node or `verified`, so a relay cannot put words in a member's mouth. A direct chat's event is
counted only when its peer hands it over itself.
Per key (actor and record for a reaction, actor for a read mark) the latest `(timestamp, event_id)` wins,
so every node holding the same events shows the same state in any arrival order; a read position only
moves forward.

**What a receiver refuses and keeps.** A group's events are taken only from a node on its roster, and a direct chat goes
by its `dm:` name alone, never by a bare node id. Fields other than those above are dropped. A reaction may come before its
record; at most 500 of one actor's reactions to records not held are kept, counted over a restart too. A group's events are stored beside its history;
a direct chat's stay in memory, as the chat itself does.

**Sync.** A node sends all the events that still win a key to a peer once per connection, oldest
first, in frames of at most 2 000 events (and about 4 MiB) each, so a peer that was away catches up.
A receiver reads the first 2 000 events of a frame.

**A reply** is the optional `reply_to_message_id` of a `GROUP_TEXT` payload and of the stored
record: a pointer to the record answered, kept outside the signing preimage like `verification`.
A relay could rewrite it, so nothing rests on it but the reply arrow and the note of what a message
answers that agents read beside it; it is accepted only as an id of at most 128 characters. It names
the whole record: a part chosen to be answered travels in the text itself, as `> ` lines above the words.

**A username** is the optional `username` of `HELLO` and `HELLO_ACK`, beside `name`: the node's
`@handle`, 5 to 32 characters of letters, digits and single underscores, starting with a letter,
compared without case. There is no registry: a username is unique in each node's own view, the
first peer seen with it keeps it, and a later claimant is shown without one. A mention resolves by
username first and by display name second.

**An agent's mark** is `agent_profiles` in a group's metadata (`GROUP_CREATE`, `GROUP_SYNC`): node id, then agent id, then
`{"kind": "agent", "aliases"?: [str]}`. It says the registered name is an agent, and the **aliases** its owner gave it: up to 5 words of at most 32 characters
each (letters, digits, spaces, `_`, `-`; never `all`) that a *person's* words wake it by on its own node, whole word, any
case, no @ needed. An agent's post wakes nobody by an alias. An alias that another agent's name or alias in the room
already holds is refused when it is set and when its agent joins the room; a node writes only its own slot, and a
registration that drops an agent drops its mark. A receiver takes a slot from its own node; another member's copy of it is
used only where the receiver holds none, and never for the receiver's own slot. The node's own slot is taken from its record
of any version, alone when the rest of the record is not applied. A mark of another shape is dropped. Not part
of the content hash. **Additive:** an older node ignores the field and sends its record without it, which takes no other
node's mark away.

**A group's name** is changed by its creator alone. A `GROUP_SYNC` from anybody else is applied without the name it carries;
the creator's name is taken from a record of any version, as its roster is (ADR-038).

**A mention** is resolved by username first, then by display name, and a display name with spaces is written with
underscores (`@Mike_Windows_11`), as a mention cannot hold a space.

**Direct messages** carry the sender's `message_id` (and `reply_to_message_id`) in `SEND_TEXT`, which the receiver stores
the message under, so a reply or an event can name it; an older sender sends none and the receiver makes its own id,
which no event can name. A message under an id the chat already holds is dropped.

**Additive:** an older node logs `MESSAGE_EVENT` as an unknown command and ignores it, drops the
`username`, `reply_to_message_id` and `message_id` fields, and shows none of this.

**Source:** `dpc_protocol/message_signing.py` (`event_preimage`), `dpc_client_core/message_events.py`
(the rules and the store), `message_event_service.py`, `message_handlers/message_event_handler.py`.

### 3.21 Agent Status (v1.27)

The few words an agent says of what it is doing, shown beside its name while it works in a group.

```
AGENT_STATUS  {"group_id": str, "agent_name": str, "text": str}   # text "" takes the status down
```

An agent sets its own line with the `set_status` tool; its node says "Thinking" from the start of a turn until the
agent has said something of its own, and takes the status down when the turn ends. The line is one plain line of at
most 60 characters. It is **not signed, not stored and not acknowledged**, like a typing mark: a receiver counts it
only from a member of the group, for an agent that member registered in it (`agent_names`), drops it from a blocked
node, and lets it lapse 120 s after the last one. It is sent to a group's other nodes only; in an agent's own chat it
reaches this node's UI alone.

**Additive:** an older node logs the command as unknown and ignores it.

**Source:** `dpc_client_core/agent_status.py`, `message_handlers/agent_status_handler.py`,
`dpc_agent/tools/status.py`.

---

## 4. Node Identity System

### Node ID Format

Node IDs follow the format: `dpc-node-[32 hex characters]`

**Example:** `dpc-node-a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6`

### Identity Generation

1. Generate RSA-2048 key pair
2. Create self-signed X.509 certificate with node_id as Common Name
3. Compute SHA256 hash of public key (PEM format)
4. Take first 32 hex characters of hash (128 bits for Kademlia DHT compatibility)
5. Prepend `dpc-node-` prefix

**Implementation:** See `dpc-protocol/dpc_protocol/crypto.py`

### Certificate Validation

For Direct TLS connections:
- Peer's certificate Common Name (CN) must match their claimed `node_id` in HELLO message
- Certificate must be valid (not expired)
- Certificate signature must be valid

**Security Note:** DPTP uses self-signed certificates (no central Certificate Authority). Trust is established through out-of-band verification of node IDs.

### Identity Storage

Per-node identity files stored in `~/.dpc/`:
- `node.key` - RSA private key (2048-bit, PEM format)
- `node.crt` - X.509 self-signed certificate (PEM format)
- `node.id` - Node identifier (text file)
- `peers/<node_id>.crt` - certificates of peers this node has completed a handshake with (PEM format)

A peer certificate is written only after its public key has been re-hashed and
found to equal the claimed `node_id`. Because `node_id` **is** that hash, a
certificate that passes is that peer's by construction, and a re-issued
certificate for the same key may replace a stored one safely. No certificate
authority participates.

**Implementation:** `P2PManager._persist_peer_certificate`

### 4.1 Message Signing

A message signature covers a **canonical preimage**, never the message dict
and never a locally rebuilt string.

**Version tag:** `dptp-msg-v3` (constant `PREIMAGE_VERSION`, v1.10). `dptp-msg-v2`
and `dptp-msg-v1` remain readable for good — a verifier builds the preimage for
the version the record declares, never for the one it happens to run
(`LEGACY_PREIMAGE_VERSIONS`). A record with no version tag is read as v1.

**Covered fields, in this order — the order is part of the format:**

| # | Field | Empty when |
|---|---|---|
| 1 | `PREIMAGE_VERSION` | never |
| 2 | `conversation_id` (group id or peer conversation) | never |
| 3 | `message_id` | never |
| 4 | `sender_node_id` | never |
| 5 | `sender_name` | no display name known |
| 6 | `sender_type` (`human` / `agent`) | unset |
| 7 | `agent_owner` | not an agent message |
| 8 | `timestamp`, canonicalised | absent |
| 9 | `content` | empty message |
| 10 | **v2, v3:** `sha256` of the canonical JSON of `tool_calls`, hex — **v1:** that JSON itself | no tool calls (all spell it as empty) |
| 11 | **v3 only:** `mention_depth` in decimal (§4.3) | 0 or absent — the two are the same value and hash the same |

v1 and v2 end at field 10; v3 appends field 11 and changes nothing before it.

**Why the digest (ADR-042).** A verifier has to hold every field it checks, so
covering the calls themselves meant shipping them: an agent's tool inputs, full
outputs and round reasoning were replicated to every group member and kept on
their disks. Under v2 only the digest travels — the author still binds what its
agent did, and the record of the doing stays on the node that ran it. A peer that
later needs the content asks for it and checks it against the digest it holds.

`tool_calls` is therefore **not** a wire field of `GROUP_TEXT` in v2; the record
carries `tool_calls_digest` beside `content_hash`, and history export ships the
digest and never the calls.

**Encoding.** Each field is UTF-8 encoded and emitted as
`<byte-length>":"<bytes>`, concatenated in the order above:

```
11:dptp-msg-v3 21:group-b88b65076b85 36:c0ffee00-… …
```
(spaces shown for readability only; the wire form has none)

Length prefixes rather than a separator character: a separator is unambiguous
only while the field count is fixed, so the first optional field would silently
end that property. Length prefixes hold on their own terms, which is what makes
extending the field set safe.

**Canonical timestamp.** Parsed as ISO-8601, converted to UTC and re-emitted as
`%Y-%m-%dT%H:%M:%S.%fZ`. `2026-08-05T10:00:00Z`, `…+00:00` and
`2026-08-05T13:00:00+03:00` are therefore the same instant and the same
preimage — platforms disagree about how to spell UTC, and an honest message
must not reject because it crossed an operating system. An unparseable value is
covered verbatim rather than dropped.

**Canonical JSON.** `sort_keys=True`, separators `(",", ":")`,
`ensure_ascii=False`.

**Signature.** `content_hash = SHA256(preimage)` as lowercase hex;
`signature = RSA-PSS(SHA256, MAX_LENGTH salt)` over that hex string, by the
**author's** key. `signer_node_id` is the author, so `signer_node_id` must
equal `sender_node_id`.

**Extending.** Append only, and a new field set requires a new
`PREIMAGE_VERSION`. The version tag opens the preimage so a signature can never
be read against a field set other than the one it was made over.

**Implementation:** `dpc-protocol/dpc_protocol/message_signing.py`

### 4.2 Verdicts on receipt

§4.1 fixes what a signature is made over. This fixes what a receiver may
conclude, because the format alone does not stop an implementation from
treating "no signature" as "nothing to object to".

Every arriving record leaves verification carrying exactly one verdict:

| Verdict | Meaning |
|---|---|
| `verified` | recomputed hash matches, `signer_node_id == sender_node_id`, signature checks against a cached certificate |
| `unverified` | all of the above except that no certificate for the author is cached yet; kept and re-checked when one arrives |
| `legacy` | no signature this receiver can recompute — fields absent, or a `PREIMAGE_VERSION` it does not implement |
| `rejected` | a signature is present and wrong: hash mismatch, signer ≠ sender, or a failed check |

A `signer_node_id` (or a vote's, a commit's, a file description's author) that is not
exactly `dpc-node-` and 32 lowercase hex characters, the shape `generate_node_id` writes,
is `rejected` before any certificate is looked up (v1.17): the id names the certificate
file, and `dpc-node-<victim>/../dpc-node-<attacker>` or an upper-case copy of an id
would load another node's certificate on Windows and macOS. A CERT_REQUEST for such an
id is not answered.

**Rules that follow, and none of them is optional:**

1. **The verdict is the receiver's.** A `verification` field arriving on the
   wire is ignored and overwritten. A sender that can label its own record
   `verified` has defeated the check by filling it in.
2. **Absence is never acceptance.** A record with no signature is `legacy`, not
   `verified`. An implementation MAY refuse `legacy` outright; it MUST NOT
   store one indistinguishably from a checked record.
3. **A `legacy` record's claimed author is not established.** On a live message
   a receiver SHOULD attribute it to the transport peer instead. On a
   history transfer there is no such fallback — the peer handing over a history
   did not write it — so the claimed author stands with nothing behind it, and
   that is the reason to be able to refuse `legacy` at all.
4. **An unimplementable `PREIMAGE_VERSION` is `legacy`, not `rejected`.** That
   is what a node one version ahead looks like; refusing it is an outage, not a
   security decision. The `reject_unsigned` gate, where the implementation has
   one, refuses it when on all the same — as it refuses a record with no
   signature — and keeps it as a rejected record; the verdict stays `legacy`
   wherever the gate is off.
5. **`conversation_id` is recomputed from the receiver's own state**, never
   read from the message — otherwise a record signed for one room verifies in
   another. In a 1:1 conversation the two sides do not agree on the name: each
   keys the conversation by the *other* node, so a verifier recomputes against
   both its own conversation id and its own node id, both of which are its own.
6. **A transfer that replaces a whole conversation and survives nothing is
   refused whole.** Otherwise a peer empties a conversation by answering a
   history request with records that fail.

**Implementation:** `conversation_monitor._verify_incoming`,
`message_handlers/group_handler._authenticate_author`

### 4.3 Agent mentions across nodes

An `@Name` in a group post wakes the named agent (docs/GROUP_CHAT.md — Mention
routing). Inside one node an agent's post may wake another agent; across nodes
an agent's post may wake one agent on the receiving node, and the post that
agent writes may not wake anyone on another node again — **depth 1** (Mike's
call, 2026-10-20).

**`mention_depth`** (integer, optional, on a `GROUP_TEXT` with
`sender_type: "agent"`): how many cross-node agent mentions stand behind the
post. Absent means 0, and a sender writes it only when it is 1 or more. It is
field 11 of the `dptp-msg-v3` preimage (§4.1), so a relay cannot lower it.

**Counting.**

| The post | Its `mention_depth` |
|---|---|
| a human's post | 0 (never carried) |
| an agent's reply to a run woken by a human's post, local or from a peer | 0 |
| an agent's reply to a run woken by an agent post from **this** node | that post's depth — a hop inside one node does not count |
| an agent's reply to a run woken by an agent post from **another** node | that post's depth + 1 |

**Receiving rule.** On a `GROUP_TEXT` from another node:

1. A human's post routes as before.
2. An agent's post that is `verified` (§4.2) over `dptp-msg-v3` or later is an
   agent's post because its signed `sender_type` says `agent`; the unsigned
   `is_agent` is not read. It may wake an agent on this node only while its
   signed `mention_depth` is below **1** (`CROSS_NODE_MENTION_DEPTH_LIMIT`). A
   `mention_depth` that is not a whole number >= 0 (`0.5`, `"0"`, `true`) wakes
   nobody; it is not rounded.
3. An agent's post signed over v1 or v2, `unverified`, or `legacy` wakes
   nobody — either `is_agent` or `sender_type: "agent"` is enough — which is
   the rule every node followed before v1.10. An older peer's agent therefore
   still reaches no agent across nodes.
4. An agent's post never expands `@all`, and an agent named like the sender is
   not woken by it — the send path's two rules, applied on receipt too.
5. Code is removed before mentions are parsed, fenced and inline alike, as on
   the send path.

**Worked chain.** A human on node 1 asks `@A` (node 1); A's reply, depth 0,
names `@B` (node 2); node 2 wakes B. B's reply carries depth 1 and names `@A`;
node 1 receives an agent post at depth 1 and wakes nobody. A human on node 2
asking `@A` gives the same chain: the human's post wakes A at 0, A's reply wakes
B, B's reply stops.

**External agents.** An external agent (`ext:` tag, the Claude Code bridge)
posts through `send_group_agent_message` and is counted by the same table. The
node's local `cc_group_mention` event carries `mention_depth`: the depth the
woken agent's reply carries, the value an embedded agent woken by the same post
is given. The bridge prints it as `[--mention-depth N]`, and its history
view marks an agent's post with the `N` a reply to it carries — one deeper for
a post from another node even where the node would have woken nobody, the
direction that stops a chain. The bridge carries the number itself: it
remembers, per group and tag, the largest `N` it printed for a mention of its
own tag within the last hour (by the mention's time), the next post it sends
there carries it and consumes it, and `--mention-depth N` overrides it, 0
included. The bound therefore no longer rests on the caller passing the number
on; it is lost only to a send more than an hour after the mention.

**Not bounded here.** A `check_back` result and a morning brief carry 0.
Agent-to-agent mentions inside one node are not on the wire; the reference
client bounds them locally (docs/GROUP_CHAT.md — Mention routing).

**Implementation:** `message_handlers/group_handler.signed_mention_depth`,
`GroupTextHandler._handle_agent_mentions`, `service.send_group_agent_message`,
`cc_group_chat_bridge.py` (`--mention-depth`, `_reply_mention_depth`,
`_remember_reply_depth`, `_depth_for_send`)

### 4.4 File description signing

A file's author binds what the file is to its key (ADR-047 phase 1), so a relay or a
second holder cannot serve other bytes under its name, nor the right bytes under
another name or MIME type. The description travels as `file_description` on
FILE_OFFER (§3.11); the names below are proposals pending Mike.

**Version tag:** `dptp-file-v1` (constant `FILE_PREIMAGE_VERSION`), field 1, for the
reason the HELLO preimage has one: `node.key` signs messages, votes, gossip, commits,
HELLOs and files, and the tag keeps a file signature from standing for any of them.

**Covered fields, in this order, in the §4.1 encoding (`<byte-length>":"<bytes>`):**

| # | Field |
|---|---|
| 1 | `dptp-file-v1` |
| 2 | `conversation_id`: the `group_id`; for a one-to-one file, the recipient's `node_id`. Never on the wire |
| 3 | `message_id`: the author's record id |
| 4 | `sender_node_id`: the author |
| 5 | `size_bytes`, decimal |
| 6 | `chunk_size` of the description, decimal (the frozen table below) |
| 7 | `hash`: SHA-256 of the file, lowercase hex, no `sha256:` prefix |
| 8 | `chunks_hash`: SHA-256 of the 32-byte SHA-256 digests of every `chunk_size` slice, in order |
| 9 | `filename`: the author's name, as carried on the offer, never re-read from a disk |
| 10 | `mime_type` |

**The description chunk size is frozen for `dptp-file-v1`.** `chunk_size` is the
file's size alone run through this table: 64 KiB up to 100 MiB, 1 MiB up to 1 GiB,
4 MiB above, then raised to the smallest power of two that keeps the file within 2^17
chunks. A receiver refuses a description whose `chunk_size` is not the table's for its
`size_bytes`, so the table is part of the acceptance rule: changing it would have
every node built before the change reject every description built after it. A
different table needs a new version tag. The wire `chunk_size` of FILE_OFFER is not
bound by it (§3.11).

`created_at` is not covered: the record's own signed timestamp dates the file, and the
content never changes, so there is no freshness to check; replay into another chat is
blocked by fields 2 and 3 (M1, pending Mike). The preimage is UTF-8, decimal integers
and lowercase hex: no locale and no timestamp, so it is the same bytes on Windows,
Linux and macOS (a macOS NFD name or a trailing dot Windows drops never reaches it,
since the name is the author's string).

**Signature.** `file_content_hash = SHA256(preimage)` as lowercase hex;
`file_signature = RSA-PSS(SHA256, MAX_LENGTH salt)` over that hex string by the
author's key (`CommitSigner.sign_commit`), the §4.1 call.

**Verdicts on receipt** (the §4.2 words, the receiver's own, never read off the wire):

| Verdict | When |
|---|---|
| `verified` | the signature checks against the cached certificate of `sender_node_id`, for the conversation the receiver works out itself, and the offer's name, size, hash, MIME type (and a group offer's identity) are the described ones |
| `unverified` | all of that, except that no certificate for `sender_node_id` is cached: CERT_REQUEST to the hop; checked again when the file is complete |
| `legacy` | no description, or a `file_preimage_version` the receiver does not implement |
| `rejected` | anything else, a `chunk_size` other than the rule's for `size_bytes` and an author that is not a node id included: FILE_CANCEL `file_signature_rejected` |

**The conversation is the receiver's.** A group file is checked against the group the
offer came for. A one-to-one file was signed for its recipient: a node that receives
it from its author checks it against its own `node_id`, and an author that gets its own
file back (FILE_REQUEST) against the other party's; a one-to-one description whose
author is neither party is another chat's and rejected.

**What a verified description gives today.** The bytes are bound to it whatever
`verify_hash` says, and its `chunks_hash` is recomputed at the end. The per-chunk
digests are computed in the same single read as the file's SHA-256, with a rolling
digest, so any wire chunk (a pinned 65537 included) gives the same `chunks_hash`. Later
phases fetch the digest list itself from any holder and check it against
`chunks_hash`; this version does not send the list.

**Storage.** The author's record keeps the description on its attachment as
`file_description`; so does a receiver's, when it is not rejected and names that record
(its author and its `message_id`; in a one-to-one chat, its author). The receiver's
verdict is the local field `file_verdict`, dropped on history import and computed
again on use. History sync ships attachments whole, so a member that synced a record
holds its author's description before it asks for the file; an imported description
that is not the record's, or whose signature fails, is dropped.

**Implementation:** `dpc-protocol/dpc_protocol/message_signing.py` (`file_preimage`,
`file_content_hash`), `dpc_client_core/signing.py` (`sign_file_description`,
`file_description_verdict`, `file_conversation_id`),
`managers/file_transfer_manager.py` (`offer_file_description`, the finalize checks),
`message_handlers/file_offer_handler.py`, `managers/file_request.py`

### 4.5 The agent a group file is from (v1.28)

A group text says who wrote it by `sender_name`, `sender_type` and `agent_owner`. A file
offer named only the node, so other members saw an agent's file, and the words sent with
it, under the name of the node's owner. `file_sender` on FILE_OFFER (§3.11) carries the
same three fields, exactly these keys: `file_sender_preimage_version`
(`dptp-file-sender-v1`), `message_id`, `sender_node_id`, `hash`, `sender_name`,
`sender_type`, `agent_owner`, `file_sender_signature`.

**Covered fields, in this order, in the §4.1 encoding:** the tag `dptp-file-sender-v1`,
`conversation_id` (the `group_id`, not in the object), `message_id`, `sender_node_id`,
`hash`, `sender_name`, `sender_type`, `agent_owner`, and the words sent with the file (the
offer's `text`, empty when there are none; not in the object). The signature is made as in
§4.4, by the key of `sender_node_id`. `hash` is the file's, as described.

**It verifies only when** the offer's `file_description` is `verified` and names the same
`message_id`, `sender_node_id` and `hash`; `sender_type` is `agent`; `agent_owner` is
`sender_node_id` (a node names only its own agents); `sender_name` is 1 to 200 characters
with no space at either end and no control character; the offer carries no
`image_metadata` or `voice_metadata`, whose words are not covered; and the signature holds
for the group and the words. Anything else, an unknown version included, drops the name and
keeps the file: words a relay changed never stand under the agent's name.

**What it credits.** The receiver's own note of the file then carries the agent's name, and
the agent's node even when a relay delivered the file: a signature stands behind it, unlike
the bare `sender_node_id` of the offer. The note gives way to the author's signed record
when that arrives (§3.18), as before.

**A person's file** has no `file_sender`: the words sent with it stay unsigned until the
author's signed record arrives, as before.

**Why not a new version of §4.4.** A node that knows only `dptp-file-v1` would read the
file as `legacy`: it would neither check the bytes against the author's hash nor pass the
description on.

**Implementation:** `dpc-protocol/dpc_protocol/message_signing.py` (`file_sender_preimage`),
`dpc_client_core/signing.py` (`sign_file_sender`, `file_sender_verdict`),
`managers/file_transfer_manager.py` (`verified_file_sender`)

## 5. Connection Flow

### Direct TLS Connection

```
┌─────────┐                              ┌─────────┐
│  Alice  │                              │   Bob   │
└────┬────┘                              └────┬────┘
     │                                        │
     │  1. TCP + TLS Handshake                │
     │  (Verify cert CN matches node_id)      │
     ├───────────────────────────────────────>│
     │<───────────────────────────────────────┤
     │                                        │
     │  2. HELLO                              │
     ├───────────────────────────────────────>│
     │<───────────────────────────────────────┤
     │  3. HELLO                              │
     │                                        │
     │  Connection established                │
     │                                        │
     │  4. SEND_TEXT, GET_CONTEXT, etc.       │
     │<──────────────────────────────────────>│
     │                                        │
```

### WebRTC Connection

```
┌─────────┐         ┌─────────┐          ┌─────────┐
│  Alice  │         │   Hub   │          │   Bob   │
└────┬────┘         └────┬────┘          └────┬────┘
     │                   │                    │
     │  1. WebSocket     │                    │
     │  /ws/signal       │  2. WebSocket      │
     ├──────────────────>│<───────────────────┤
     │                   │                    │
     │  3. offer         │  4. offer          │
     ├──────────────────>├───────────────────>│
     │  5. answer        │  6. answer         │
     │<──────────────────┤<───────────────────┤
     │                   │                    │
     │  7. ICE candidates exchanged           │
     │<──────────────────────────────────────>│
     │        (via Hub signaling)             │
     │                   │                    │
     │  8. Direct DTLS connection established │
     │        (Hub no longer involved)        │
     │<──────────────────────────────────────>│
     │                   │                    │
     │  9. HELLO         │                    │
     ├──────────────────────────────────────->│
     │<───────────────────────────────────────┤
     │  10. HELLO        │                    │
     │                   │                    │
     │  11. DPTP messages over data channel   │
     │<──────────────────────────────────────>│
     │                                        │
```

**Note:** Hub only facilitates signaling (steps 1-7). All DPTP messages flow directly peer-to-peer (steps 9-11).

### UDP Hole Punch Connection (DTLS)

```
┌─────────┐         ┌─────────┐         ┌─────────┐
│  Alice  │         │DHT Peers│         │   Bob   │
└────┬────┘         └────┬────┘         └────┬────┘
     │                   │                   │
     │  1. Query DHT for Bob's node_id       │
     ├──────────────────>│                   │
     │  2. Bob's endpoints                   │
     │<──────────────────┤                   │
     │                   │                   │
     │  3. Send reflexive address to Alice   │
     │<──────────────────┤                   │
     │                   │  4. Query DHT for Alice's node_id
     │                   │<──────────────────┤
     │                   │  5. Alice's endpoints
     │                   ├──────────────────>│
     │                   │  6. Send reflexive address to Bob
     │                   ├──────────────────>│
     │                   │                   │
     │  7. Simultaneous UDP send (hole punch)│
     ├──────────────────────────────────────>│
     │<──────────────────────────────────────┤
     │                   │                   │
     │  8. DTLS 1.2 handshake over UDP       │
     ├──────────────────────────────────────>│
     │<──────────────────────────────────────┤
     │                   │                   │
     │  9. HELLO (over DTLS)                 │
     ├──────────────────────────────────────>│
     │<──────────────────────────────────────┤
     │  10. HELLO                            │
     │                   │                   │
     │  11. DPTP messages over DTLS          │
     │<─────────────────────────────────────>│
     │                                       │
```

**Note:** DHT-coordinated hole punching uses birthday paradox (simultaneous send from both sides). Works for cone NAT (60-70% success rate), gracefully falls back to relay for symmetric NAT. No Hub involvement - completely decentralized.

## 6. Security Considerations

### Encryption

- **Direct TLS**: All traffic encrypted with TLS 1.2+ (AES-256-GCM recommended)
- **WebRTC**: Data channels encrypted with DTLS (derived from SRTP)
- **UDP DTLS**: DHT-coordinated hole punch connections encrypted with DTLS 1.2 (v0.10.1+)

### Authentication

- **Direct TLS**: Nodes authenticate via X.509 certificates
  - Certificate CN must match `node_id` in HELLO message
  - No centralized PKI - trust established out-of-band (TOFU)

- **WebRTC DTLS**: Certificate fingerprints exchanged via Hub signaling
  - Hub verifies node identity before relaying fingerprints
  - DTLS handshake validates certificates match signaled fingerprints

- **UDP DTLS**: X.509 certificate-based authentication (same as Direct TLS)
  - Certificate verification during DTLS handshake
  - Node ID validation against certificate CN

### Privacy & Firewall

- Peers control data sharing via `~/.dpc/privacy_rules.json`
- Firewall rules filter:
  - Personal context fields (e.g., `personal.json:profile.name` → `allow`)
  - Compute sharing (e.g., `compute.enabled` → `false`)
  - Per-peer or per-group permissions

**Example Rule:**
```json
{
  "nodes": {
    "dpc-node-alice-123": {
      "personal.json:*": "allow"
    }
  },
  "compute": {
    "enabled": false
  }
}
```

### Attack Mitigation

- **Message Flooding**: Implementations should rate-limit incoming messages
- **Resource Exhaustion**: Limit maximum payload size, enforce timeouts — §2 states the cap; the reference listener also bounds its TLS handshake and its wait for HELLO after the challenge by one clock (`[connection] hello_timeout`) and counts connections still before `HELLO_ACK` per address (`max_pending_hellos_per_ip`), since a peer that never finishes a HELLO never fails one
- **MITM Attacks**: Certificate pinning on first connection (TOFU - Trust On First Use)
- **Gossip Attacks**:
  - Message replay prevention via vector clocks and message IDs
  - TTL enforcement (24h max) prevents infinite propagation
  - Max hop count (5) limits amplification attacks
- **DHT Security**:
  - Peer verification via X.509 certificates
  - Bootstrap seed configuration prevents malicious DHT injection
  - Rate limiting on DHT queries

## 7. Implementation Notes

### Reference Implementation

The reference implementation is in Python using asyncio:

**Reading messages:**
```python
import asyncio
import json
from dpc_protocol.protocol import read_message

async def handle_connection(reader, writer):
    while True:
        message = await read_message(reader)
        if message is None:
            break  # Connection closed

        if message.get("command") == "HELLO":
            # Handle HELLO message
            pass
```

**Writing messages:**
```python
from dpc_protocol.protocol import write_message, create_hello_message

async def send_hello(writer, node_id, name):
    msg = create_hello_message(node_id, name)
    await write_message(writer, msg)
```

### Error Handling

Implementations must handle:
- **Incomplete reads**: Connection closed mid-message
- **Invalid JSON**: Malformed payload
- **Invalid header**: Non-numeric length field
- **Connection errors**: Network failures, timeouts

See `dpc-protocol/dpc_protocol/protocol.py` lines 83-103 for reference error handling.

### Extensions

DPTP is designed to be extensible. New commands can be added by:
1. Defining new `command` values
2. Documenting payload structure
3. Implementing handlers in client/server code

**Backward Compatibility:** Unknown commands should be logged and ignored (not cause connection termination).

## 8. Related Specifications

- **Hub API v1.0**: WebRTC signaling, OAuth, discovery - [hub_api_v1.md](./hub_api_v1.md)
- **Personal Context Model v2.0**: Structure of context data - See `dpc-protocol/dpc_protocol/pcm_core.py`
- **Device Context Schema v1.1**: Hardware/software context structure - [docs/DEVICE_CONTEXT_SPEC.md](../docs/DEVICE_CONTEXT_SPEC.md)
- **Privacy Rules Format**: Firewall configuration - See `~/.dpc/privacy_rules.json`

## 9. Changelog

### v1.30 (January 2027)
- **§3.15 PROPOSE_NEW_SESSION** — a vote has no deadline: it ends when every participant has answered
  or its author withdraws it (Mike's call, 2027-01-01). An open proposal and the votes held for it
  are sent again on a new connection.
- **§3.15 NEW_SESSION_RESULT `withdrawn`** — the author ended the vote. **Additive:** an older node
  reads it as a rejection, and still ends a vote itself after 60 seconds.

### v1.29 (December 2026)
- **§3.7 PROPOSE_KNOWLEDGE_COMMIT** — a vote has no deadline: `vote_deadline` is null, and the vote
  ends when every participant has answered or its author withdraws it (Mike's call, 2026-12-31).
  A repeated proposal with the same text keeps the receiver's votes.
- **§3.7 KNOWLEDGE_COMMIT_RESULT `withdrawn`** — the author ended the vote. **Additive:** an older
  node accepts a proposal without a deadline, ignores the field and shows the result as a timeout.

### v1.28 (December 2026)
- **§3.11 FILE_OFFER `file_sender`, §4.5** — the agent a group file is from, signed by its node
  and bound to that file and the words sent with it, so that every member sees the agent and not the node's owner.
  **Additive:** an older receiver ignores the field and shows the node; an older relay passes the
  file on without it.

### v1.27 (December 2026)
- **§3.20 MESSAGE_EVENT** — reactions and read marks of group records as signed events beside the
  records, the latest per key winning in any arrival order. A record is never edited or deleted.
  **Additive:** an older node ignores the command.
- **§3.21 AGENT_STATUS** — the short status line an agent shows while it works in a group; unsigned
  and never kept. **Additive:** an older node ignores the command.
- **§3.18 `reply_to_message_id`** of `GROUP_TEXT` — the record a post answers, outside the
  signing preimage; **§3.11** carries the same field on `FILE_OFFER`. **§3.1 `username`** of `HELLO` and `HELLO_ACK`. **Additive:** older nodes drop both.

### v1.26 (December 2026)
- **§3.1 HELLO, HELLO_ACK (direct TLS)** — optional `version`, `commit` and `modified`: the code the
  sender says it runs, sent only to a node its own rules name (Mike's call, 2026-12-26).
  **Additive:** an older receiver ignores the fields; an older sender does not send them.
- **§3.11 FILE_CHUNK_RETRY, *After a lost connection*** — an accepted file transfer outlives a lost
  connection: the receiver asks for the first chunk it lacks and the sender goes on from it
  (Mike's call, 2026-12-27). No message or field is new, and an older node on either side ends the
  transfer or takes the rest as it always did.

### v1.25 (December 2026)
- **§3.4 REMOTE_INFERENCE_RESPONSE** — optional `speed` and `cached_tokens`: the rates of the
  host's engine and the part of the prompt its cache held, so an agent that runs on a peer's
  model shows the same figures as one on a local model (Mike's call, 2026-12-26).
  **Additive:** an older receiver ignores the fields; an older sender does not send them.

### v1.24 (December 2026)
- **§3.5 PROVIDERS_RESPONSE** — optional `engine_state` on a provider row: whether the sender's
  own engine behind the alias is loaded, so a guest sees it before it sends a prompt (Mike's
  call, 2026-12-26). The sender sends the list again when the state changes. It informs and does
  not promise: the host's refusal (§3.4, `provider_loading`, `provider_unavailable`) stays the
  gate. **Additive:** an older receiver ignores the field; an older sender does not send it.

### v1.23 (December 2026)
- **§3.11 FILE_OFFER `attachment_list`** — the files of a multi-attachment message, on each of
  its offers, so the receiver asks its user one question and the answer covers the offers the
  sender has yet to make. **Additive:** an older receiver ignores the field and asks about
  each offer; an offer from an older sender has no list, and is asked about by itself.
- **History sync:** an exported attachment's `file_path` is the file's name alone, no longer
  the path on the exporting node's disk. An older receiver reads it as before: a file it may
  request.

### v1.22 (December 2026)
- **§3.1 / §3.2 `file_bundles: 1` capability, §3.11 FILE_OFFER `bundle_message_id`,
  `attachment_index`, `attachment_count`, and `image_metadata` VL fields** — optional additive
  fields grouping up to 10 attachments sent in one group or one-to-one message under a single
  `bundle_message_id` and ordered by `attachment_index` (`1 <= attachment_count <= 10`,
  `0 <= attachment_index < attachment_count`; malformed bounds cancel with
  `invalid_bundle`). Peers advertising `file_bundles: 1` keep `message_id` and signed
  `file_description` on every group attachment (`0..N-1`); only peers lacking `file_bundles`
  omit `message_id` and `file_description` on `attachment_index >= 1` so older peers fall
  back to `group_id + hash` instead of rejecting subsequent attachments as `already_received`.
  Group VL descriptions are capped at 4000 chars, signed per image in
  `image_metadata.vision_signed` (preimage `dptp-vision-v1`) and in the author's
  `record_content`; an unsigned `vision_result` is not shown or given to agents, and
  `vision_error` carries only a fixed category. **Additive:**
  an older receiver ignores the new fields and records each file individually.

### v1.21 (December 2026)
- **§3.19 MUSIC_CALL_CANCEL** (ADR-054 S3) — the peer gives up its call (a cancelled job, its own
  bound); the owner stops the engine's work for it. `running` is sent once the owner's card is
  held, an engine start the owner cannot afford now answers `busy`, and a call stopped while the
  owner shuts down fails with class `owner_restarted`. **Additive:** an older owner ignores the
  cancel and finishes the call.
- **§3.19 the same `request_id` again** (ADR-054 S3) — the owner keeps each admitted call by sender
  and `request_id`, and holds an output not taken and a failure for `[music] peer_result_hold_h`
  (24 h): a repeated request answers `running`, sends the output again from the first chunk, or
  repeats the failure, and never runs the engine twice; a call cut by the owner's restart is
  `failed` `owner_restarted`. Once the engine runs, a peer that leaves no longer stops the call.
  The peer, when the owner disconnects mid-call, asks again with the same request once the owner
  is back, and fetches the output from the start. **Additive:** a v1.20 owner runs a repeated
  request as a new call (it kept nothing), and a v1.20 peer gives up when the owner disconnects.

### v1.20 (December 2026)
- **§3.19 MUSIC_CALL_REQUEST, MUSIC_CALL_STATUS, MUSIC_CALL_RESULT, MUSIC_MEDIA_CHUNK,
  MUSIC_CALL_ACK** (ADR-054 S2) — one `yue2.synth` call end to end: typed params checked and
  rebuilt by the owner, admitted only onto a free GPU card (else `busy` at once, Amendment 2),
  one call per peer, the WAV and its passport sent in hash-checked chunks on the data lane, the
  owner's copy deleted on the peer's ACK. New `music.peer_wait_s` in `privacy_rules.json`.
  **Additive:** an older node does not answer a call.

### v1.19 (December 2026)
- **§3.19 MUSIC_CAPABILITIES_REQUEST, MUSIC_CAPABILITIES_RESPONSE** (ADR-054 S1) — a peer
  asks another node which music steps it shares: per step `shared`, `not_shared` or
  `unavailable` with the engine status word, and the shared YuE2 adapters. Proof of the
  peer's key first, then the new `music` section of `privacy_rules.json` (off by default,
  node and group allow-lists, `steps`, `adapters`; `blocked_nodes` wins). **Additive:** an
  older node does not answer, and the asker shows no steps for it.

### v1.18 (December 2026)
- **§3.7 COMMIT_SIGNED, COMMIT_ACK, APPLY_KNOWLEDGE_COMMIT** — the three commands were live
  in the code and absent from this spec; written here as the code builds and handles them
  (ADR-056 Decision 11). With them, ADR-056's write path for **group knowledge**: a commit
  approved in a group chat is written to `conversations/<group folder>/knowledge/`, not to
  `~/.dpc/knowledge` or `personal.json`. COMMIT_SIGNED gains an optional `conversation_id`
  so a receiver finds a group commit in its group's folder; APPLY_KNOWLEDGE_COMMIT refuses a
  group commit whose participants are not that group's roster here, and answers a commit it
  already holds with COMMIT_ACK instead of writing it again. **Additive:** an older node
  ignores `conversation_id`; a group commit an older node signs without it is not recorded
  on a v1.18 node.

### v1.17 (November 2026)
- **§4.4 File description signing, §3.11 FILE_OFFER `file_description`, FILE_CANCEL
  `file_signature_rejected`, FILE_REQUEST** (ADR-047 phase 1, 2026-11-20) — the author
  signs a description of each file it sends (`dptp-file-v1`: conversation, message id,
  author, size, description chunk size, SHA-256, `chunks_hash`, name, MIME type), once
  per message; relays and holders re-serve it byte for byte. A receiver checks it after
  the firewall: a description that does not hold, or an offer that is not the described
  file, is refused; one whose author's certificate is missing is fetched with
  CERT_REQUEST, and a requester gives up a holder that withholds it for the next one
  (W2); a verified description binds the bytes whatever `verify_hash` says. A record
  that holds a description takes no offer without it (`not_the_requested_file`).
  `created_at` is not signed (M1) and offers without a description stay accepted
  single-source (M2), both pending Mike, as are the new names. Sender-side signing
  covers plain files, group and one-to-one; screenshots and voice messages are not
  signed yet. **Additive:** an older receiver ignores the field and an older sender
  sends none, which reads as legacy.
- **§3.11, §4.2, §4.4, FILE_REQUEST: review fixes** (2026-11-20, found in review by a
  fresh subagent) — a description's `chunk_size` must be the rule's for its size, and the
  end-of-download read is bounded; a stored description binds a request only when it
  verifies, is re-served, relayed and exported only then, and is checked again when its
  author's certificate arrives; a signer id that is not a node id is `rejected` for every
  signature (messages, votes, commits, file descriptions) and a CERT_REQUEST for one is
  not answered; a pushed file without a description is marked `file_verdict: legacy`.
- **§4.4, FILE_REQUEST: second review fixes** (2026-11-20, found in the second review by
  a fresh subagent) — a `file_verdict` that arrives with a synced record is dropped before
  any merge, a record claiming the receiver's own id included; a requester holding a
  verified description takes an offer without one when it is the described file, and
  keeps its own description for the end-of-download check; the description chunk-size
  table is pinned to `dptp-file-v1`.
- **§3.11 FILE_CANCEL `not_a_member`** (2026-11-20, found in review by Ark) — a group
  FILE_OFFER for a group the receiver does not hold, or from a sender outside its roster,
  is refused with this reason instead of left unanswered, so the sender frees its upload.

### v1.16 (November 2026)
- **§3.11 FILE_OFFER `chunk_size`, FILE_CHUNK sending** (2026-11-20, sender behaviour only,
  no wire change) — the 2^17 bound on `chunk_hashes` wins over the tier cap for an adaptive
  size as it did for a pinned one; the exception that lets a busy sender leave more than one
  chunk in the transport is decided by the loop's lag and the transport's buffer together, is
  bounded by the current budget, and applies to the window that holds the connection only.
  After a second review the same day: a reading that did not come earns nothing (the 1 MiB
  cold start stays with connections that cannot report their buffer), a selector loop reads
  one turn after the window rather than two, and no `TCP_NOTSENT_LOWAT` is set.
- **§3.11 FILE_REQUEST, FILE_REQUEST_DECLINED** and the optional `request_id` on
  FILE_OFFER — a node that holds a record whose file is not on its disk (history sync
  carries records, never bytes) asks the peers online for the file, the author first; a
  holder answers with an ordinary offer that completes the existing record, everyone
  else with `not_held`. Serving is limited to members of the record's group, or to the
  other party of a one-to-one chat (Mike's call, 2026-11-19: show that the file is not on
  the node and let the node request it). The requester takes only the file requested
  (name, the record's size and content hash) and refuses any other offer with the new
  FILE_CANCEL reason `not_the_requested_file`; a holder serves one file to one
  requester at most once a minute (found by Zcode in review, 2026-11-19).
  **Additive:** an older peer drops the request as an unknown command and the requester
  moves on after 10 s; an older receiver ignores `request_id`.

### v1.15 (November 2026)
- **§3.18 Group Chat Messages** — new section for the ten `GROUP_*` commands the code sends
  and handles and the spec never named: `GROUP_CREATE`, `GROUP_SYNC`, `GROUP_LEAVE`,
  `GROUP_DELETE`, `GROUP_DELETED_STATUS`, `GROUP_TEXT`, `GROUP_HISTORY_STATUS`,
  `GROUP_HISTORY_REQUEST`, `GROUP_HISTORY_RESPONSE`, `GROUP_ACCESS_DENIED`. For each: who
  sends it and when, the payload, the receiver's acceptance rules as the code has them
  (the membership gate and the unknown-group drop on `GROUP_SYNC`, version precedence and
  the content-hash tie-break, the fields that stay local, the session marker and the
  live-history boundary, removal delivered on connect, the history exchange's gates and
  verdicts) and, wherever the code is looser than ADR-038, a **Not yet** note. **Documentation
  only:** it describes what v1.14 nodes already do and changes no frame.

### v1.14 (November 2026)
- **§3.4 REMOTE_INFERENCE_REQUEST** — optional `max_tokens`: the longest answer the guest
  wants. The host lowers it to the `max_output_tokens` its menu row states for the serving
  alias, sends nothing where the row states none, and refuses a value that is not a
  positive whole number with `invalid_value`. Until now an agent pinned to a peer's model
  could not say how long an answer it had room for: a sleep synthesis that reserved
  16384 tokens was answered at whatever the host's alias runs at (Mike's call,
  2026-11-06). **Additive:** an older host ignores the field and answers as
  before, and a request without it is byte-identical to a v1.13 request.

### v1.13 (October 2026)
- **§3.1 LINK_PING, LINK_PONG** — an application-level liveness check on direct TLS, and
  the `link_ping` capability key in HELLO and HELLO_ACK. Any frame resets the silence
  clock; after a third of `link_silence_timeout` (default 90 s) of silence a capable peer
  is pinged, at the threshold the link is aborted and logged. **Additive:** a peer that
  did not advertise `link_ping` is never pinged and never cut.

### v1.12 (October 2026)
- **§3.1 HELLO, HELLO_ACK** — optional `local_addresses`: the sender's own LAN
  addresses, `"ip:port"`, RFC 1918 IPv4 only, at most 4. The receiver checks the
  entries, keeps them per peer replaced on every handshake, and dials them first with a
  2 s budget before the addresses that already worked; an advertised address enters the
  peer cache's `addresses` only after a dial over it succeeds (Mike's rule, 2026-10-29).
  Unsigned: a hint where to dial, the dial still proves the peer. **Additive:** a v1.11
  node ignores the key and a v1.12 node handles its frames as before.

### v1.11 (October 2026)
- **§3.1 HELLO** — the direct-TLS HELLO signature covers a domain-separated preimage,
  `dptp-hello-v1`, over the challenge nonce, the listener's `node_id` and the dialler's
  `node_id`, instead of the bare nonce. HELLO_CHALLENGE gains `hello_preimage_version`
  and its nonce must be exactly 32 bytes; HELLO's `nonce_signature` is replaced by
  `hello_preimage_version` + `hello_signature`. Two defects closed. The old signature
  named nobody, so a node the dialler reached could dial a third node, pass that node's
  nonce through and present the dialler's HELLO there, holding the dialler's identity on
  the third node for the rest of the connection. And the dialler signed whatever bytes
  the listener sent, of any length, with the key and the RSA-PSS parameters of §4.1 —
  so a listener could send a content hash as the nonce and get the dialler's valid
  signature over a group message, vote, gossip origin or knowledge commit. **Hard cut,
  not backward compatible by design:** a v1.11 listener refuses a v1.10 HELLO and a v1.11
  dialler refuses a v1.10 challenge, each naming an outdated version; a fallback to the
  raw-nonce signature in either direction would restore the relay. Direct TLS between a
  v1.10 and a v1.11 node does not complete until both update; the Hub WebRTC HELLO is
  unchanged.

### v1.10 (October 2026)
- **§2 Payload Format** — a frame read before the far end has proved its key
  (direct-TLS `HELLO_CHALLENGE`, `HELLO`, `HELLO_ACK`) is capped at 64 KiB,
  `MAX_HELLO_FRAME_BYTES`, rather than 64 MiB; a `HELLO` measures 1 632 bytes.
  The reference listener's TLS handshake is bounded by `hello_timeout` too.
  No wire change: a peer whose handshake frames exceed 64 KiB is refused.
- **§3.11 FILE_CANCEL** — optional `denial_reason` (the receiver's firewall
  sentence, read to 300 characters); reason `receive_error` for a receive that
  cannot be written to disk. Receiving is a behaviour change with no new
  command: chunks are written at their offsets into a temporary file, renamed
  on completion; after 30 s with no chunk the receiver re-asks up to 64
  missing indices, and after 3 rounds with no new chunk it cancels with
  `missing_chunks`.
- **§3.11 FILE_OFFER** — optional `message_id` and `sender_node_id` on a group
  file, the author's identity carried unchanged by every relay; FILE_CANCEL
  reason `already_received` refuses a copy a member already has, so a full mesh
  no longer relays one file for as long as everyone is online (Mike's word,
  2026-10-25). A relay never goes back to the author. An older peer sends
  neither field and is judged by `group_id` + `hash`. `user_rejected`, sent
  since the accept dialog existed, is now listed.
- **§3.11 FILE_CANCEL** — reason `no_answer`: an offer that waited for a person
  and was not answered is refused by the receiver after 120 s, and an upload with
  neither FILE_ACCEPT nor FILE_CANCEL is freed by the sender after 180 s, which
  also sends `no_answer` (Mike's call, 2026-10-25). An older peer takes it as any
  other cancel; an older receiver never sends it, which is what the sender's 180 s
  is for. The receiver's default for a sender on a proved (direct TLS) connection
  that no rule names is now to ask its user, as for any stranger: a proved key says
  the peer holds the key of its node id, not that the user knows it. No wire change.
- **§3.4 REMOTE_INFERENCE_RESPONSE** — `provider_unavailable` no longer
  covers the host owner's parked conversations: a Strata host sends a peer's
  call with checkpointing off, so the call parks nothing and is served beside
  them, queued behind an owner call that is running (ADR-044 point 9, Mike's
  call, 2026-10-20). No wire change.
- **§4.1 Message Signing** — preimage `dptp-msg-v3`: v2's ten fields plus
  `mention_depth` as field 11. v2 and v1 records keep verifying under their own
  field sets.
- **§4.3 Agent mentions across nodes** (new) — an agent post from another node
  may wake an agent here while its signed `mention_depth` is below 1; the woken
  agent's reply carries depth + 1, so it wakes nobody on another node (Mike's
  call, 2026-10-20). On a verified v3 post the guard reads the signed
  `sender_type`, not the unsigned `is_agent`. Not additive for a node running
  v1.9 or older: it reads a v3 signature as `legacy` (§4.2 rule 4), so until it
  updates it attributes a relayed post to the relay, and it still wakes nothing
  from an agent post. An external agent's bridge is counted too: the local
  `cc_group_mention` event hands it the depth its reply carries, and the
  bridge carries it to its next post in that group itself (`--mention-depth`
  overrides).

### v1.9 (October 2026)
- **§3.4 REMOTE_INFERENCE_RESPONSE** — refusal code `provider_loading` (the
  eleventh word): the host's engine is loading its model, including a start a
  peer's request has just begun. It was `provider_unavailable`, which also
  covers a card held by the other engine and the owner's parked conversations,
  and which no wait ends; a code is read as an instruction, so a load that
  does end has its own word. A guest agent waits for it — asks again every
  10 s, up to 120 s, and tells its person the model is loading — where every
  `provider_unavailable` is told once and not retried (Mike's call,
  2026-10-20). The guest gateway answers it 503 without `Retry-After`, as it
  answers `provider_unavailable`. Additive: a receiver that predates the word
  reads it as an unknown code, that is as absent, and treats the refusal as
  any other. The v1.9 draft first carried the load as an
  `engine_state: "starting"` field beside `provider_unavailable`; that field
  was dropped for this word.

### v1.8 (September 2026)
- **§3.4 REMOTE_INFERENCE_RESPONSE** — `retry_after_sec` (number, optional):
  rides only on the error form, and only where the host knows when the
  refusal clears — the vendor's own window reset, or seconds to UTC midnight
  for a daily money gate (ADR-041 D5, amendment 2026-09-29: the per-guest
  ceiling on a subscription vendor key, counted in the vendor's own request
  and token units). Additive: a receiver that does not read the field is
  unaffected, and the guest's own gateway sets it as the `Retry-After` header
  on its 429 for `insufficient_quota`.
- **`insufficient_quota`** now also covers four causes on a subscription
  vendor key, where the money ceiling in `compute.vendor_quotas` never trips
  (its rows are `list_price_reference`): a spent per-guest request window, a
  spent per-guest token-per-day proxy, the vendor's own daily-capacity gate,
  and a subscription alias configured with no per-guest request quota at all.

### v1.7 (September 2026)
- **§3.10 GOSSIP_MESSAGE** — the source now signs at origin: required
  `gossip_preimage_version` (`dptp-gossip-v1`), `cert_pem` and `signature` over
  every field fixed at creation except `hops` and `already_forwarded`. A receiver
  checks it first — the node id derived from `cert_pem` must be `source`, the
  signature must verify — and drops a message that fails, unsigned included,
  before it delivers, stores or forwards it. Before this any connected peer could
  deliver any command as any node id. Not backward compatible by design: a node
  that does not sign is refused. The receiver order is also restated as the code
  runs it (dedup before delivery). A pre-v1.7 relay rebuilds the message from
  its own field set and drops the signature, so there is no mixed-version
  operation for this tier — every node updates before signed gossip works
  across it — and refusals carry no NACK, visible only in `get_stats()`.
  `already_forwarded` is stated as a hint the anti-entropy pull ignores, not a
  guarantee. Added 2026-09-23
- **§3.4 REMOTE_INFERENCE_REQUEST** — optional `messages`, `system`, `tools` and
  `stream`: the conversation un-flattened in the Anthropic shape, its system
  prompt, the tool definitions the model may call, and whether the host should
  stream. `prompt` stays required and carries the same turns flattened, so an
  older host answers a newer guest; all four absent is byte-identical to the
  request every released client sends. Added 2026-09-14 while v1.7 is
  unreleased
- **§3.4 REMOTE_INFERENCE_CHUNK** — a new message: `request_id`, `seq`,
  `delta`. One piece of an answer being made, sent only for a request that
  asked `stream: true` and only after the host's gates have passed. Transport,
  not record: the terminating REMOTE_INFERENCE_RESPONSE still carries the whole
  answer and all counts, and both nodes' usage rows are built from it alone
- **§3.4 REMOTE_INFERENCE_RESPONSE** — optional `tool_calls` (Anthropic
  `tool_use` blocks) and `finish_reason` (the providers' own `stop`, `length`,
  `tool_calls`). Absent from a host that ran no tools or reported no stop word
- **§3.4 REMOTE_INFERENCE_REQUEST `request_id`** — says who mints it: the
  requester, or a door in front of the wire that has already named the call to
  its own client. No wire change; it is what lets a streamed answer carry one
  id from its first chunk to the usage rows of both nodes. Added 2026-09-14
  while v1.7 is unreleased
- **§3.5 PROVIDERS_RESPONSE** — optional `supports_tools` beside
  `supports_vision`: whether the alias's provider has a native tool-calling
  path. Absent reads as false; the host's wire refusal stays the gate
- **Conformance pass, 2026-09-14** — the sections below were rewritten to match what the
  implementation has sent and read all along; none of this is new wire behaviour, all of
  it is documentation catching up (`audit/dptp-conformance-2026-09-13.md`). Sections whose
  drift traces to a dated code change name that commit; the rest is long-standing and
  carries none:
  - **§3.1 HELLO** — documents the direct-TLS handshake as it has always run:
    HELLO_CHALLENGE, `cert_pem` + `nonce_signature` on HELLO, HELLO_ACK; and the lighter,
    unauthenticated HELLO the Hub WebRTC tier sends instead. A HELLO built to the previous
    revision of this section is refused by a direct-TLS listener
  - **§3.3/§3.8 REQUEST_CONTEXT, CONTEXT_RESPONSE, REQUEST_DEVICE_CONTEXT,
    DEVICE_CONTEXT_RESPONSE** — documents the `{request_id, context|device_context, ...}`
    wrapping both responses have always used (a payload shaped like the context itself
    fails deserialisation), and the `requestor_id` field both requests send and no reader
    consults
  - **§3.7 VOTE_KNOWLEDGE_COMMIT, §3.15 PROPOSE_NEW_SESSION / VOTE_NEW_SESSION /
    NEW_SESSION_RESULT** — documents the vote-signing fields (`vote_hash`, `signature`,
    `signer_node_id`, `vote_preimage_version`, `conversation_id`) both vote commands
    carry and the rule that an unsigned relayed vote is not counted; renames
    `proposer_node_id` to the `initiator_node_id` the wire has always used; types
    VOTE_NEW_SESSION's `vote` as the boolean it is, not a string; and replaces
    NEW_SESSION_RESULT's `status`/`votes[]` with the `result`/`clear_history`/
    `vote_tally`/`conversation_id` shape the code sends and the only shape the handler
    acts on
  - **§3.13 RELAY_MESSAGE** — the field is `data`, an opaque base64 string, not the
    `message` object the previous revision of this section named; a spec-conformant
    sender following the old text is refused by the handler
  - **§3.16 REQUEST_CHAT_HISTORY, CHAT_HISTORY_RESPONSE** — the response row field is
    `content`, not `text`; adds the row's `id`, `attachments`, `sender_name`,
    `sender_type`, `agent_owner`, `isAgent` and the message-signing fields
    (`content_hash`, `signature`, `signer_node_id`, `preimage_version`,
    `tool_calls_digest`) that §4.1/§4.2 define but this section never listed; adds
    `request_id` on the request and `request_id`/`total_count` on the response
  - **§3.5 PROVIDERS_RESPONSE** — `reasoning_words`, `reasoning_default`, the
    `context_window: null` semantics and required `supports_voice` were added to the
    spec body in `f5eccf4d` (2026-09-09) and are named in this changelog for the first
    time
  - **§3.7 KNOWLEDGE_COMMIT_RESULT** — the `"abstain"` vote value and `vote_tally.abstain`
    / `.participants` were added to the spec body in `6522de1e` (2026-09-07) and are
    named in this changelog for the first time
  - **§3.4 REMOTE_INFERENCE_REQUEST** — `images[].path` is removed from the request
    example and field list; the sender stopped putting it on the wire in `75d8b851`
    (2026-09-09) and the text was not updated with it
  - **§3.4 REMOTE_INFERENCE_RESPONSE** — `model` and `provider` are added to the success
    field list; both have shipped since v0.12.0 (older than this changelog's per-entry
    granularity) and are named here for the first time. The requester's own usage row
    copies `model` from this field
  - **§3.9 CONTEXT_UPDATED** — `timestamp` is dropped from the format: no implementation
    in this tree has ever sent it, and the handler never reads it
  - **§3.11 FILE_CANCEL** — the `reason` enum is replaced with the set senders in this
    tree actually emit (adds `firewall_denied`, `missing_chunks`, `send_error`; drops
    `timeout`, `permission_denied`, `size_limit_exceeded`, none of which any sender here
    produces)
  - **§3.10 GOSSIP_MESSAGE** — the encryption prose is corrected to hybrid AES-256-GCM +
    RSA-OAEP; the field shape and forwarding behaviour were already correct and are
    unchanged (hybrid encryption has been the implementation since v0.10.2)
- **§3.4 REMOTE_INFERENCE_RESPONSE** — the tariff fields replace `cost_usd`:
  optional `tariff_in`, `tariff_out`, `tariff_currency`, `tariff_at` and
  `tariff_amount`, sent as one group or not at all, carry the owner's price for
  the call; `cost_usd`, added on 2026-09-10, is removed. The host's own cost is
  its economy and stays in its ledger, and the guest's row keeps `cost_usd`
  null (ADR-041 D3, amendment). Changed 2026-09-14 while v1.7 is unreleased, so
  no released client ever read the field. `billing` stays: it names the meter,
  not the sum
- **§3.4 REMOTE_INFERENCE_RESPONSE** — optional `output_includes_thinking`
  (`includes` | `excludes` | `unknown`): whether `response_tokens` already
  contains `thinking_tokens`, stated by the node that counted. Added
  2026-09-13 while v1.7 is unreleased, beside the fields it qualifies
- **§3.4 REMOTE_INFERENCE_REQUEST** — optional `reasoning_effort`: one word of
  the shared scale `off`/`low`/`medium`/`high`/`max`, which the host may lower
  to its own cap; absent means the guest did not choose. Shipped in the
  implementation on 2026-09-08 (`1f240f17`) and listed here only now
- **§3.4 REMOTE_INFERENCE_RESPONSE** — optional `served_effort`: the word the
  host actually ran at after its clamp, so the guest can check the depth it
  paid for; absent means no effort control was applied. Added 2026-09-14
- **§3.4 REMOTE_INFERENCE_REQUEST/RESPONSE** — the host names the rung on every
  served call, the guest's clamped word or its own configured one, and absent
  now means only that no word describes the call; a word the serving alias has
  no rung for is refused with the error response listing the words it accepts,
  instead of being served at the model's default. The request may also carry
  one of the alias's own words, which its menu row advertises. Changed
  2026-09-14 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_RESPONSE** — `prompt_tokens` and `response_tokens` are the
  host engine's own counts where it reported any, and the host's count over the text
  only where it did not. The recount used to replace them: an image call the engine
  counted at 38/2 travelled as 13/0 on 2026-09-14, which is what a tariff would have
  been charged on. Changed 2026-09-14 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_RESPONSE** — `served_effort` is the rung the host's
  provider reports having sent, where it reports one, and only otherwise the word
  the door derived from the request or the configuration. The two disagreed on
  2026-09-14: a vision call on an alias configured `low` ran with thinking off and
  both nodes' rows said `low`. Changed 2026-09-14 while v1.7 is unreleased
- **§3.5 PROVIDERS_RESPONSE** — `reasoning_default` is the effort the host serves
  when none is sent, not the one its model's template names: the configured word
  resolved onto the alias's ladder where one is configured. The two were separate
  sentences and disagreed — a row promising `xhigh` beside a door serving the
  configured `low`, which the guest had no way to see. Changed 2026-09-14 while
  v1.7 is unreleased
- **§3.5 PROVIDERS_RESPONSE** — `reasoning_words` is the words the alias's *provider*
  can send, not only the words its model's template named, and an empty array is the
  alias saying it serves no effort at all — `off` included. Absent keeps its old
  meaning, the general scale. Until now a provider that sends no effort word looked
  the same on the wire as one that speaks the whole scale, and the host answered
  `served_effort` with the word its own configuration carried and nobody read.
  Changed 2026-09-14 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_RESPONSE** — optional `thinking_source` (`engine` |
  `estimated`): where `thinking_tokens` came from, beside the
  `output_includes_thinking` it qualifies, and with it the invariant that under
  `includes` the thinking count never exceeds `response_tokens`. An estimate made
  over the reasoning text is not bounded by the engine's exact total on its own:
  a host reported 24 thinking tokens inside a 22-token completion on 2026-09-14.
  Added 2026-09-14 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_RESPONSE** — optional `code` on the error form: one
  machine-readable word for why a host refused — `identity_unproved`,
  `not_allowed`, `model_not_found`, `onward_sharing_refused`, `invalid_value`,
  `tools_unsupported` — beside the prose `error`, which is unchanged. Absent
  means the host predates it or has no word for this refusal, and an unknown
  word is read like an absent one. Every host refusal used to reach a guest's
  gateway as prose and leave it as the same 502, so an unknown effort word (the
  client's own 400) and a firewall rule (a 403) were one status. Added
  2026-09-14 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_RESPONSE** — `insufficient_quota` joins the code list:
  the peer door now weighs a vendor alias against the same daily per-caller
  ceiling the gateway enforces, read from the node ledger (ADR-041 D5). A guest
  in this tree answers it with 429 — "come back tomorrow" rather than "something
  broke" — since 2026-09-14, the same day the word was added. Added 2026-09-14
  while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_RESPONSE** — `unrated` and `misconfigured` join the
  code list, splitting off `insufficient_quota` what that word was carrying but
  does not mean: a vendor alias the host has no rate for, and serving lists the
  host cannot classify. A code is read as an instruction, and only a spent
  ceiling refills by itself — under one word an auto-retrying client was told to
  come back tomorrow to a host whose state only its owner can change. A guest in
  this tree answers both with 503 and no `Retry-After`; the status table for
  every word is in §3.4. The unclassifiable-lists gate sent no code at all until
  now, so that refusal reached a guest's gateway as the 502 the code was added
  to remove. Added 2026-09-15 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_REQUEST** — the tier the host requires is stated:
  served only over a connection whose key is proved — direct TLS; other tiers
  receive the error response (ADR-041 D2). Added 2026-09-14 with the host-side
  refusal
- **§3.4 REMOTE_INFERENCE_REQUEST** — the `thinking {enabled, budget_tokens}`
  object of v1.4 is removed from the text: never emitted or read by any
  implementation since it was written. `reasoning_effort` is the channel it
  described
- **§2 Payload Format** — the frame cap is stated: 64 MiB per payload, refused
  before it is read rather than allocated, and refused at the sender too
  (ADR-041 D8). Was «Unlimited (implementation may impose limits)»; the
  implementation now does, and says so
- **§3.5 PROVIDERS_RESPONSE** — optional `tariff` and `settings` on a provider
  row: what this recipient is charged for the alias, in rates per 1M tokens
  whose `unit` the row states, and the dials the call will run at. A guest could
  learn a price only from the answer that had already cost it, and could not
  learn the temperature, the output ceiling or the quantisation at all. Both are
  fail-closed — an absent tariff means none is declared, which is not free, and
  an absent setting means the host does not state it, not that none applies.
  Added 2026-09-14 while v1.7 is unreleased
- **§3.4 REMOTE_INFERENCE_REQUEST, §3.5 PROVIDERS_RESPONSE** — images travel beside
  tools. A user turn in `messages` may hold `image` blocks, and a `tool_result` block
  may hold them in its content; a guest sends them beside `tools` only to an alias whose
  row carries the new optional `serves_images_with_tools: true`, and with no `images`
  field. The field is the host's own predicate for that request shape, not a product of
  `supports_vision` and `supports_tools`, and it is fail-closed — absent reads as false,
  because a host that predates it may drop the pictures silently. The `images` field
  beside `tools` is now refused with `tools_unsupported`, which also covers image blocks
  beside tools on an alias that cannot carry both; no new code, because an unknown word
  reads as a mid-call failure. Before, a host answered images and tools together from
  the prompt, the tools and the history gone without a word, and a guest refused the
  combination outright — so Claude Code, which attaches its tools to every request, could
  not show a peer's model a screenshot. Added 2026-09-17 while v1.7 is unreleased
- **§3.5 PROVIDERS_RESPONSE** — optional `provider_kind` on a provider row: `vendor` or
  `self_hosted`, the serving list the sender filed the alias under. A sender now serves its
  vendor aliases to peers as well as its local ones (ADR-041 D5, amendment of 2026-09-28),
  and a guest calling one sends its prompt on to that vendor; the row tells the guest so
  before it calls, in the sender's own words rather than a guess from `type`. The
  `tariff.currency` text is restated for the per-alias unit of the same date. Added
  2026-09-28 while v1.7 is unreleased

### v1.6 (August 2026)
- **§4.1 Message Signing** — the canonical preimage (`dptp-msg-v2`; `v1` still read), added with
  the implementation in `d92f5012` and listed here only now
- **§4.2 Verdicts on receipt (new)** — the four verdicts and the rules that
  follow: the verdict belongs to the receiver, absence of a signature is
  `legacy` rather than acceptance, an unimplementable preimage version is
  `legacy` rather than a forgery, `conversation_id` is recomputed from the
  receiver's own state (and a 1:1 has two such names), and a whole-conversation
  replace that survives nothing is refused whole

### v1.5 (March 2026)
- **New message types: P2P Skill Sharing (v0.21.0 Phase 5a Memento-Skills)**
  - SKILL_SEARCH / SKILLS_CATALOG — discover shareable skills from a connected peer
  - SKILL_REQUEST / SKILL_DATA — retrieve full SKILL.md strategy content from a peer
  - SKILL_OFFER — peer proactively pushes a skill without a preceding request
  - Firewall-gated: `accept_peer_skills` controls all inbound skill receipt
  - Provenance patched on receipt: `source=peer`, `origin_peer=<node_id>`, `shareable=false`
  - UI notification: `skill_received` WebSocket event on successful save

### v1.4 (February 2026)
- **Thinking Mode Support:**
  - Added `thinking` and `thinking_tokens` fields to REMOTE_INFERENCE_RESPONSE
  - Added `thinking` configuration object to REMOTE_INFERENCE_REQUEST
  - Supports reasoning models: DeepSeek R1 (`<think\>` tags), Claude Extended Thinking, OpenAI o1/o3
  - Enables display of model reasoning process in collapsible UI component

### v1.3 (January 2026)
- **FILE_OFFER enhancement:**
  - Added `voice_metadata` field for voice message transfers (v0.13.0)
  - Includes duration_seconds, sample_rate, channels, codec, recorded_at timestamp
  - Enables audio preview with playback controls before accepting transfer
  - Reuses file transfer infrastructure (FILE_OFFER/FILE_CHUNK/FILE_COMPLETE)

### v1.2 (December 2025)
- **Vision & Image Support (v0.12.0)**
  - Added optional `images` field to REMOTE_INFERENCE_REQUEST for vision queries
  - No separate wire command — vision reuses the existing inference request/response pair
  - Enables screenshot analysis, OCR, diagram interpretation, visual Q&A
- **New message types: Session Management (v0.12.0)**
  - PROPOSE_NEW_SESSION, VOTE_NEW_SESSION, NEW_SESSION_RESULT
  - Collaborative session reset with unanimous voting
  - Prevents accidental data loss in multi-party conversations
- **New message types: Chat History Synchronization (v0.12.0)**
  - REQUEST_CHAT_HISTORY, CHAT_HISTORY_RESPONSE
  - Automatic history sync on reconnect
  - Backend→frontend sync for page refresh scenarios
- **FILE_OFFER enhancement:**
  - Added `image_metadata` field for image transfers (v0.12.0)
  - Includes thumbnail, dimensions, source, captured_at timestamp
  - Enables rich image preview before accepting transfer

### v1.1 (December 2025)
- **Node ID format updated**: 32 hex characters (was 16) for DHT compatibility
- **Renamed commands**: GET_CONTEXT → REQUEST_CONTEXT, CONTEXT_DATA → CONTEXT_RESPONSE
- **New message types**: REQUEST_DEVICE_CONTEXT, DEVICE_CONTEXT_RESPONSE (hardware/software context sharing)
- **New message types**: CONTEXT_UPDATED (peer cache invalidation)
- **New message types**: GOSSIP_MESSAGE (epidemic routing), GOSSIP_SYNC (anti-entropy sync)
- **New message types**: FILE_OFFER, FILE_ACCEPT, FILE_CHUNK, FILE_COMPLETE, FILE_CANCEL (peer-to-peer file transfer with chunked delivery, v0.11.0)
- **Transport Layers section updated**: Added UDP DTLS, clarified IPv4 Direct is internet-wide, documented 6-tier fallback architecture
- **Connection Flow section updated**: Added UDP DTLS hole punch connection flow diagram
- **Security Considerations expanded**:
  - Authentication now covers Direct TLS, WebRTC DTLS, and UDP DTLS
  - Attack Mitigation includes Gossip attacks (replay, TTL, hop limits) and DHT security
  - File Transfer security (end-to-end encryption, SHA256 verification, firewall-gated)
- **Related Specifications updated**: Added Device Context Schema v1.1 reference

### v1.0 (November 29, 2025)
- Initial PoC release
- Message types: HELLO, SEND_TEXT, GET_CONTEXT, CONTEXT_DATA
- Remote inference: REMOTE_INFERENCE_REQUEST, REMOTE_INFERENCE_RESPONSE
- Provider discovery: GET_PROVIDERS, PROVIDERS_RESPONSE
- Node identity system documented
- Connection flows for Direct TLS and WebRTC

## 10. License

This specification is released under **CC0 1.0 Universal (Public Domain)**.

You are free to implement DPTP in any programming language, for any purpose, without restrictions.

---

**Maintained by:** The D-PC Messenger Project
**Contact:** https://github.com/mikhashev/dpc-messenger
